from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.dashboard import PAGES, collect_snapshot, snapshot_text, tickets_json
from lib.dispatch.decisions import Decision
from lib.cli import main as orch_main
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    KnowledgeClaim,
    claim_from_ticket_decision,
    claim_id,
    supersede_claim,
)
from lib.knowledge_store import KnowledgeStore
from lib.knowledge_store import upgrade as knowledge_upgrade
from lib.orch_yml import OrchConfig, Project
from lib.project_identity import ProjectIdentityRegistry, RepoBinding, default_project_id
from lib.role_context import KnowledgeContext, KnowledgeFact, knowledge_record
from tests.test_dashboard import NOW, add_job, add_ticket, make_db, seeded

REPO = "maxharris1/cleffy"
SIBLING_REPO = "maxharris1/cleffy-api"
FOREIGN_REPO = "acme/other"
SHA = "0123456789abcdef0123456789abcdef01234567"
SECRET_TOKEN = "gh" + "p_" + "K9m2N4p6Q8" * 4


def _fact(
    ref_id: str,
    snippet: str,
    links: tuple[str, ...] | None = None,
    *,
    reason: str = "retrieved",
) -> KnowledgeFact:
    resolved_links = (ref_id,) if links is None else links
    size = len(f"{snippet} ({', '.join(resolved_links)})".encode())
    return KnowledgeFact(ref_id=ref_id, reason=reason, snippet=snippet, links=resolved_links, bytes=size)


def _packet(
    facts: tuple[KnowledgeFact, ...],
    *,
    fallback: str | None = None,
    omitted: int = 0,
    withheld: int = 0,
) -> dict[str, object]:
    ctx = KnowledgeContext(
        facts=facts,
        fallback=fallback,
        omitted=omitted,
        withheld=withheld,
        bytes=sum(item.bytes for item in facts),
    )
    return knowledge_record(ctx)


def _role_detail(knowledge: dict[str, object] | None) -> str:
    return json.dumps({"role_context": {"version": 1, "knowledge": knowledge}})


def _qa_detail(knowledge: dict[str, object] | None) -> str:
    return json.dumps({"run_id": "a" * 32, "knowledge": knowledge})


def _tickets(db: Path, log: Path, **kwargs) -> dict[str, dict]:
    snapshot = collect_snapshot(db, log, now=NOW, **kwargs)
    return json.loads(tickets_json(snapshot))["tickets"]


def _base_db(tmp_path: Path) -> tuple[Path, Path]:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, REPO, "12", state="building")
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return db, log


def test_job_without_recorded_knowledge_is_unavailable(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    anchor = f"{REPO}@{SHA}:factory.md#L70"
    qa_packet = _packet((_fact(anchor, "QA policy rule", reason="required-policy"),))
    bad_packet = {**_packet((_fact(anchor, "Mismatched bytes"),)), "bytes": 999999}

    with sqlite3.connect(db) as connection:
        add_job(connection, "j1-norec", ticket_id="12", created_at=NOW - 400, detail='{"round":"1/3"}')
        add_job(connection, "j2-badjs", ticket_id="12", created_at=NOW - 350, detail="{not-json")
        add_job(connection, "j3-badpk", ticket_id="12", created_at=NOW - 300, detail=_role_detail(bad_packet))
        add_job(connection, "j4-nullk", ticket_id="12", created_at=NOW - 200, detail=_role_detail(None))
        add_job(connection, "j5-qajob", action="qa", recipient="qa", ticket_id="12", created_at=NOW - 100,
                detail=_qa_detail(qa_packet))

    knowledge = _tickets(db, log)[f"{REPO}#12"]["knowledge"]
    assert knowledge["more"] == 0
    by_job = {item["job"]: item for item in knowledge["jobs"]}
    assert [item["job"] for item in knowledge["jobs"]] == [
        "j5-qajob", "j4-nullk", "j3-badpk", "j2-badjs", "j1-norec",
    ]

    assert by_job["j1-norec"]["state"] == "unavailable"
    assert by_job["j1-norec"]["reason"] == "not-recorded"
    assert by_job["j1-norec"]["facts"] == []

    assert by_job["j2-badjs"]["state"] == "unavailable"
    assert by_job["j2-badjs"]["reason"] == "not-recorded"

    assert by_job["j3-badpk"]["state"] == "unavailable"
    assert by_job["j3-badpk"]["reason"] == "unreadable"

    assert by_job["j4-nullk"]["state"] == "none"
    assert by_job["j4-nullk"]["reason"] is None
    assert by_job["j4-nullk"]["facts"] == []

    qa_entry = by_job["j5-qajob"]
    assert qa_entry["state"] == "available"
    assert qa_entry["reason"] is None
    assert qa_entry["action"] == "qa"
    assert len(qa_entry["facts"]) == 1
    assert qa_entry["facts"][0]["reason"] == "required-policy"
    assert qa_entry["facts"][0]["ref"] == {
        "repo": REPO,
        "sha": [SHA[:16], SHA[16:32], SHA[32:]],
        "path": "factory.md",
        "line": 70,
    }


def test_snapshot_scrubs_secrets_in_supplied_facts(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    anchor = f"{REPO}@{SHA}:docs/rules.md#L15"
    claim_id = "claim_opaque_9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d"
    same_url = f"https://user:{SECRET_TOKEN}@github.com/{REPO}/pull/12?token={SECRET_TOKEN}"
    path_secret_url = f"https://github.com/{REPO}/blob/main/{SECRET_TOKEN}"
    other_url = f"https://hooks.example.invalid/secret/{SECRET_TOKEN}"
    packet = _packet(
        (
            _fact(
                anchor,
                f"Never leak {SECRET_TOKEN} from build context",
                links=(anchor, same_url, path_secret_url, other_url),
                reason="trusted-fallback",
            ),
            _fact(
                claim_id,
                f"Claim using {SECRET_TOKEN}",
                links=(f"claim:{claim_id}",),
                reason="retrieved",
            ),
        ),
        fallback="no-index",
        omitted=2,
        withheld=1,
    )
    with sqlite3.connect(db) as connection:
        add_job(connection, "j-secret", ticket_id="12", created_at=NOW - 100, detail=_role_detail(packet))

    snapshot = collect_snapshot(db, log, now=NOW)
    raw = tickets_json(snapshot)
    assert SECRET_TOKEN not in raw
    assert claim_id not in raw

    entry = json.loads(raw)["tickets"][f"{REPO}#12"]["knowledge"]["jobs"][0]
    assert entry["state"] == "available"
    assert entry["fallback"] == "no-index"
    assert entry["omitted"] == 2
    assert entry["withheld"] == 1

    anchor_fact, claim_fact = entry["facts"]
    assert anchor_fact["ref"] == {
        "repo": REPO,
        "sha": [SHA[:16], SHA[16:32], SHA[32:]],
        "path": "docs/rules.md",
        "line": 15,
    }
    assert "[redacted-token]" in anchor_fact["snippet"]
    assert anchor_fact["links"] == [
        {
            "repo": REPO,
            "sha": [SHA[:16], SHA[16:32], SHA[32:]],
            "path": "docs/rules.md",
            "line": 15,
        },
        {"repo": REPO, "path": "pull/12"},
        {"repo": REPO, "path": "blob/main/[redacted-token]"},
        "[redacted-url]",
    ]
    expected_hash = hashlib.sha256(claim_id.encode("utf-8")).hexdigest()[:16]
    assert claim_fact["ref"] == {"kind": "claim", "id_hash": expected_hash}
    assert claim_fact["links"] == [{"kind": "claim", "id_hash": expected_hash}]


def test_snapshot_drops_cross_project_references(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    own_anchor = f"{REPO}@{SHA}:factory.md#L10"
    sibling_anchor = f"{SIBLING_REPO}@{SHA}:api.md#L22"
    foreign_anchor = f"{FOREIGN_REPO}@{SHA}:secret.md#L5"
    packet = _packet(
        (
            _fact(foreign_anchor, "Secret foreign rule"),
            _fact(
                own_anchor,
                f"See {FOREIGN_REPO}#42 and github.com/{FOREIGN_REPO}/pull/9 and "
                f"{FOREIGN_REPO}@{SHA}:secret.md#L5; keep {REPO}#12 and github.com/{REPO}.",
                links=(
                    own_anchor,
                    foreign_anchor,
                    f"https://github.com/{FOREIGN_REPO}/issues/42",
                    f"https://github.com/{REPO}/issues/12",
                ),
            ),
            _fact(sibling_anchor, f"Sibling ref {SIBLING_REPO}#7"),
        )
    )
    with sqlite3.connect(db) as connection:
        add_job(connection, "j-xscope", ticket_id="12", created_at=NOW - 100, detail=_role_detail(packet))

    unconfigured_orch = OrchConfig(poll_seconds=60, projects=(Project(repo="other/configured"),))
    single = _tickets(db, log, orch=unconfigured_orch)[f"{REPO}#12"]["knowledge"]["jobs"][0]
    assert single["foreign"] == 2
    assert len(single["facts"]) == 1
    assert FOREIGN_REPO not in json.dumps(single)
    assert SIBLING_REPO not in json.dumps(single)
    assert "[other project]" in single["facts"][0]["snippet"]
    assert f"{REPO}#12" in single["facts"][0]["snippet"]
    assert f"github.com/{REPO}." in single["facts"][0]["snippet"]
    assert single["facts"][0]["links"] == [
        {
            "repo": REPO,
            "sha": [SHA[:16], SHA[16:32], SHA[32:]],
            "path": "factory.md",
            "line": 10,
        },
        {"repo": REPO, "path": "issues/12"},
    ]

    registry = (
        ProjectIdentityRegistry.empty()
        .register_project("proj-cleffy")
        .bind_repo("proj-cleffy", REPO, trusted_ref="main", repo_id="gh-1")
        .bind_repo("proj-cleffy", SIBLING_REPO, trusted_ref="main", repo_id="gh-2")
    )
    orch = OrchConfig(poll_seconds=60, projects=(Project(repo=REPO), Project(repo=SIBLING_REPO)))
    multi = _tickets(db, log, orch=orch, project_registry=registry)[f"{REPO}#12"]["knowledge"]["jobs"][0]
    assert multi["foreign"] == 1
    assert len(multi["facts"]) == 2
    assert FOREIGN_REPO not in json.dumps(multi)
    assert multi["facts"][1]["ref"]["repo"] == SIBLING_REPO
    assert f"{SIBLING_REPO}#7" in multi["facts"][1]["snippet"]


def test_snapshot_read_does_no_dispatch_work(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    anchor = f"{REPO}@{SHA}:factory.md#L70"
    packet = _packet((_fact(anchor, "Read-only invariant"),))
    with sqlite3.connect(db) as connection:
        add_job(connection, "j-rotest", ticket_id="12", created_at=NOW - 50, detail=_role_detail(packet))
        counts_before = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("jobs", "job_events", "followup_wakes", "skipped_wakes", "driver_inbox")
        }
    sha_before = hashlib.sha256(db.read_bytes()).hexdigest()

    snapshot = collect_snapshot(db, log, now=NOW)
    assert snapshot["ticket_records"][f"{REPO}#12"]["knowledge"]["jobs"][0]["state"] == "available"

    sha_after = hashlib.sha256(db.read_bytes()).hexdigest()
    with sqlite3.connect(db) as connection:
        counts_after = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("jobs", "job_events", "followup_wakes", "skipped_wakes", "driver_inbox")
        }
    assert sha_after == sha_before
    assert counts_after == counts_before


def test_snapshot_knowledge_is_bounded(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    long_snippet = "x" * 400
    many_links = tuple(f"https://github.com/{REPO}/issues/{i}" for i in range(1, 7))
    facts = tuple(
        _fact(
            f"{REPO}@{SHA}:doc{i}.md#L{i}",
            long_snippet if i == 1 else f"Fact {i}",
            links=many_links if i == 1 else (f"{REPO}@{SHA}:doc{i}.md#L{i}",),
        )
        for i in range(1, 16)
    )
    packet = _packet(facts)
    with sqlite3.connect(db) as connection:
        for i in range(12):
            add_job(
                connection,
                f"j-cap-{i:02d}",
                ticket_id="12",
                created_at=NOW - 1200 + i * 10,
                detail=_role_detail(packet),
            )

    knowledge = _tickets(db, log)[f"{REPO}#12"]["knowledge"]
    assert len(knowledge["jobs"]) == 10
    assert knowledge["more"] == 2
    assert knowledge["jobs"][0]["job"] == "j-cap-11"
    assert knowledge["jobs"][-1]["job"] == "j-cap-02"

    newest = knowledge["jobs"][0]
    assert len(newest["facts"]) == 12
    assert newest["more"] == 3
    assert len(newest["facts"][0]["snippet"]) == 300
    assert newest["facts"][0]["snippet"].endswith("…")
    assert len(newest["facts"][0]["links"]) == 4
    assert newest["facts"][0]["more_links"] == 2


def test_rendered_screens_unchanged(tmp_path: Path) -> None:
    db_plain, log_plain = seeded(tmp_path / "plain")
    db_rich, log_rich = seeded(tmp_path / "rich")
    anchor = f"{REPO}@{SHA}:factory.md#L70"
    packet = _packet((_fact(anchor, "Keep screens identical", reason="required-policy"),))
    with sqlite3.connect(db_rich) as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = 'd-claude-build-1'",
            (_role_detail(packet),),
        )

    snap_plain = collect_snapshot(db_plain, log_plain, now=NOW)
    snap_rich = collect_snapshot(db_rich, log_rich, now=NOW)

    for name in ("status.json", *PAGES):
        assert snapshot_text(snap_rich, name) == snapshot_text(snap_plain, name), name


UNREADABLE_LINK = "[unreadable link]"
CLAIM_T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
PROJECT_ID = default_project_id(REPO)
CALLER = "<caller>"


def _claim(cid: str, scope: ClaimScope, **overrides: object) -> KnowledgeClaim:
    values: dict[str, object] = {
        "claim_id": claim_id(cid),
        "scope": scope,
        "claim_key": "policy.redaction.tickets",
        "statement": "Tickets snapshots stay scrubbed.",
        "source": ClaimSource(
            kind="approved_doc", actor="maxharris1", ref=f"{REPO}#12", recorded_at=CLAIM_T0,
            url=f"https://github.com/{REPO}/pull/12",
        ),
        "authority": ClaimAuthority.APPROVED_INTENT,
        "revision": ClaimRevision(version=2, git_sha=SHA, ref="main", content_hash="sha256:" + "ab" * 32),
        "evidence": (ClaimEvidence(kind="document_section", locator="factory.md#risk", summary="rule"),),
    }
    values.update(overrides)
    return KnowledgeClaim(**values)  # type: ignore[arg-type]


def _record_claims(db: Path, *claims: KnowledgeClaim) -> None:
    with sqlite3.connect(db) as connection:
        knowledge_upgrade(connection)
    store = KnowledgeStore(db)
    for claim in claims:
        store.record(claim)


def _claim_facts(db: Path, log: Path, *cids: str) -> list[dict]:
    packet = _packet(tuple(_fact(cid, f"Supplied {cid[-6:]}", links=(f"claim:{cid}",)) for cid in cids))
    with sqlite3.connect(db) as connection:
        add_job(connection, "j-claims", ticket_id="12", created_at=NOW - 100, detail=_role_detail(packet))
    return _tickets(db, log)[f"{REPO}#12"]["knowledge"]["jobs"][0]


def _inspect_cmd(*flags: str) -> list[str]:
    return ["orch", "knowledge", "inspect", "--caller", CALLER, *flags]


def test_snapshot_explains_supplied_claim(tmp_path: Path, capsys) -> None:
    db, log = _base_db(tmp_path)
    cid = "tm-" + "5f" * 16
    knowledge_locator = "knowledge:tm-" + "6e" * 16 + "@v1"
    claim = _claim(
        cid,
        ClaimScope(kind="project", project_id=PROJECT_ID),
        statement=f"Never publish {SECRET_TOKEN}.",
        evidence=(
            ClaimEvidence(kind="pr_comment", locator=f"https://github.com/{REPO}/pull/12", summary="same"),
            ClaimEvidence(kind="pr_comment", locator=f"https://github.com/{FOREIGN_REPO}/pull/9", summary="x"),
            ClaimEvidence(kind="decision_record", locator=knowledge_locator, summary="prior"),
        ),
    )
    _record_claims(db, claim)

    entry = _claim_facts(db, log, cid)
    raw = json.dumps(entry)
    assert cid not in raw
    assert SECRET_TOKEN not in raw
    assert FOREIGN_REPO not in raw
    assert entry["foreign"] == 0
    (fact,) = entry["facts"]
    assert fact["ref"] == {"kind": "claim", "id_hash": hashlib.sha256(cid.encode()).hexdigest()[:16]}
    assert fact["kind"] == "claim"
    assert fact["status"] == "current"
    assert fact["superseded_by"] is None
    assert fact["reason"] == "retrieved"
    assert fact["provenance"] == {
        "kind": "claim",
        "claim_key": "policy.redaction.tickets",
        "scope": "project",
        "authority": "approved_intent",
        "source": {"kind": "approved_doc", "ref": f"{REPO}#12", "recorded_at": CLAIM_T0.isoformat()},
        "revision": {"version": 2, "git_sha": [SHA[:16], SHA[16:32], SHA[32:]], "ref": "main"},
        "evidence": [
            {"kind": "pr_comment", "locator": {"repo": REPO, "path": "pull/12"}},
            {
                "kind": "decision_record",
                "locator": {
                    "kind": "claim",
                    "id_hash": hashlib.sha256(("tm-" + "6e" * 16).encode()).hexdigest()[:16],
                    "version": 1,
                },
            },
        ],
        "more_evidence": 0,
    }
    assert fact["correct"] == {
        "via": "orch knowledge",
        "inspect": _inspect_cmd("--repo", REPO, "--include-global", "--claim-key", "policy.redaction.tickets"),
        "then": ["challenge", "supersede"],
    }

    (inspected,) = _inspect(fact, tmp_path, db, capsys)
    assert (inspected["claim_id"], inspected["status"]) == (cid, "current")


def test_correction_path_matches_claim_scope(tmp_path: Path, capsys) -> None:
    db, log = _base_db(tmp_path)
    claims = {
        "c-global": _claim("c-global", ClaimScope(kind="global"), claim_key="global.rule"),
        "c-ticket": _claim("c-ticket", ClaimScope(kind="ticket", project_id=PROJECT_ID, ticket_id="12")),
        "c-subsys": _claim("c-subsys", ClaimScope(kind="subsystem", project_id=PROJECT_ID, subsystem="dashboard")),
        "c-initiv": _claim("c-initiv", ClaimScope(kind="initiative", project_id=PROJECT_ID, initiative_id="p07")),
        "c-opaque": _claim(
            "c-opaque", ClaimScope(kind="project", project_id=PROJECT_ID), claim_key="fact." + "5f" * 16
        ),
    }
    _record_claims(db, *claims.values())

    facts = _claim_facts(db, log, *claims)["facts"]
    key = "policy.redaction.tickets"
    assert [fact["correct"]["inspect"] for fact in facts] == [
        _inspect_cmd("--repo", REPO, "--include-global", "--claim-key", "global.rule"),
        _inspect_cmd("--repo", REPO, "--ticket", "12", "--include-global", "--claim-key", key),
        _inspect_cmd("--repo", REPO, "--subsystem", "dashboard", "--include-global", "--claim-key", key),
        _inspect_cmd("--repo", REPO, "--initiative", "p07", "--include-global", "--claim-key", key),
        _inspect_cmd("--repo", REPO, "--include-global"),
    ]
    for cid, fact in zip(claims, facts):
        assert cid in [item["claim_id"] for item in _inspect(fact, tmp_path, db, capsys)]
    assert facts[-1]["provenance"]["claim_key"] == "fact.[redacted]"
    assert [fact["provenance"]["scope"] for fact in facts] == ["global", "ticket", "subsystem", "initiative", "project"]


def test_snapshot_explains_supplied_guidance(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    anchor = f"{REPO}@{SHA}:factory.md#L70"
    packet = _packet((_fact(anchor, "PRs target main", reason="trusted-fallback"),))
    with sqlite3.connect(db) as connection:
        add_job(connection, "j-guide", ticket_id="12", created_at=NOW - 100, detail=_role_detail(packet))

    (fact,) = _tickets(db, log)[f"{REPO}#12"]["knowledge"]["jobs"][0]["facts"]
    assert fact["kind"] == "guidance"
    assert fact["status"] == "current"
    assert fact["superseded_by"] is None
    assert fact["reason"] == "trusted-fallback"
    assert fact["provenance"] == {"kind": "guidance", **fact["ref"]}
    assert fact["correct"] == {"via": "pull-request", "repo": REPO, "path": "factory.md", "line": 70}


def test_superseded_claim_is_historical(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    scope = ClaimScope(kind="project", project_id=PROJECT_ID)
    old_id = "tm-" + "1a" * 16
    new_id = "supersede:" + "2b" * 16
    claims = [
        _claim(old_id, scope, state=ClaimState.SUPERSEDED, superseded_by=claim_id(new_id)),
        _claim(new_id, scope, claim_key="policy.new", supersedes=(claim_id(old_id),)),
        _claim("c-expired", scope, state=ClaimState.EXPIRED),
        _claim("c-lapsed", scope, expires_at=datetime.fromtimestamp(NOW - 1, tz=timezone.utc)),
        _claim("c-later", scope, expires_at=datetime.fromtimestamp(NOW + 3600, tz=timezone.utc)),
        _claim("c-revoked", scope, state=ClaimState.REVOKED),
        _claim("c-conflict", scope, state=ClaimState.CONFLICTING),
    ]
    _record_claims(db, *claims)

    entry = _claim_facts(db, log, old_id, *(claim.claim_id for claim in claims[2:]), "c-missing")
    assert old_id not in json.dumps(entry)
    assert new_id not in json.dumps(entry)
    historical, *others = entry["facts"]
    assert historical["status"] == "historical"
    assert historical["superseded_by"] == {"kind": "claim", "id_hash": hashlib.sha256(new_id.encode()).hexdigest()[:16]}
    assert historical["snippet"] == f"Supplied {old_id[-6:]}"
    assert historical["provenance"]["claim_key"] == "policy.redaction.tickets"
    assert historical["correct"] is None
    assert [(fact["status"], fact["correct"]) for fact in others] == [
        ("expired", None),
        ("expired", None),
        ("current", others[2]["correct"]),
        ("revoked", None),
        ("conflicting", None),
        ("unknown", None),
    ]
    assert others[2]["correct"] is not None
    missing = others[-1]
    assert missing["kind"] == "claim"
    assert missing["provenance"] is None
    assert missing["superseded_by"] is None


def test_snapshot_drops_foreign_and_personal_claims_and_bounds_evidence(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    evidence = tuple(
        ClaimEvidence(kind="commit", locator=f"https://github.com/{REPO}/commit/{i}", summary=f"e{i}")
        for i in range(6)
    )
    claims = [
        _claim("c-foreign", ClaimScope(kind="project", project_id=default_project_id(FOREIGN_REPO))),
        _claim("c-personal", ClaimScope(kind="personal", owner_id="maxharris1")),
        _claim("c-mine-personal", ClaimScope(kind="personal", project_id=PROJECT_ID, owner_id="maxharris1")),
        _claim("c-bounded", ClaimScope(kind="project", project_id=PROJECT_ID), evidence=evidence),
    ]
    _record_claims(db, *claims)
    packet = _packet(tuple(_fact(claim.claim_id, f"Supplied {claim.claim_id}") for claim in claims))
    with sqlite3.connect(db) as connection:
        add_job(connection, "j-claims", ticket_id="12", created_at=NOW - 100, detail=_role_detail(packet))
        master_before = connection.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall()
    sha_before = hashlib.sha256(db.read_bytes()).hexdigest()

    entry = _tickets(db, log)[f"{REPO}#12"]["knowledge"]["jobs"][0]

    assert hashlib.sha256(db.read_bytes()).hexdigest() == sha_before
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall() == master_before
    assert entry["foreign"] == 3
    (fact,) = entry["facts"]
    assert fact["snippet"] == "Supplied c-bounded"
    assert [item["locator"] for item in fact["provenance"]["evidence"]] == [
        {"repo": REPO, "path": f"commit/{i}"} for i in range(4)
    ]
    assert fact["provenance"]["more_evidence"] == 2


def test_corrupt_claim_row_is_unknown(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    _record_claims(db, _claim("c-corrupt", ClaimScope(kind="project", project_id=PROJECT_ID)))
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE knowledge_claims SET evidence_json = '{not-json'")

    (fact,) = _claim_facts(db, log, "c-corrupt")["facts"]
    assert (fact["status"], fact["provenance"], fact["correct"]) == ("unknown", None, None)


def _decision_claims(registry: ProjectIdentityRegistry) -> tuple[KnowledgeClaim, KnowledgeClaim]:
    def decide(answer_id: str, choice: str, at: float) -> Decision:
        return Decision(
            question="Keep the legacy flag?", options=("Yes", "No"), choice=choice, answerer="maxharris1",
            answered_at=at, url=f"https://github.com/{REPO}/pull/12#issuecomment-{answer_id}",
            answer_id=answer_id, position=0,
        )

    kept = claim_from_ticket_decision(
        decide("201", "Keep flag", CLAIM_T0.timestamp()), registry=registry, repo=REPO, ticket_id="12",
        claim_key="decision.legacy-flag",
    )
    dropped = claim_from_ticket_decision(
        decide("202", "Drop flag", CLAIM_T0.timestamp() + 60), registry=registry, repo=REPO, ticket_id="12",
        claim_key="decision.legacy-flag",
    )
    return kept, replace(dropped, supersedes=(kept.claim_id,))


def _inspect(fact: dict, tmp_path: Path, db: Path, capsys) -> list[dict]:
    orch_yml = tmp_path / "orch.yml"
    orch_yml.write_text(
        f"poll_seconds: 30\nprojects:\n  - repo: {REPO}\ntrusted_logins:\n  maxharris1: [claude-bot]\n",
        encoding="utf-8",
    )
    argv = [part.replace(CALLER, "maxharris1") for part in fact["correct"]["inspect"][1:]]
    assert orch_main([*argv, "--orch", str(orch_yml), "--db", str(db), "--json"]) == 0
    return json.loads(capsys.readouterr().out)["claims"]


def test_repo_bound_claim_correction_finds_the_claim(tmp_path: Path, capsys) -> None:
    db, log = _base_db(tmp_path)
    registry = ProjectIdentityRegistry.from_bindings([RepoBinding(project_id=PROJECT_ID, repo=REPO)])
    kept, _dropped = _decision_claims(registry)
    _record_claims(db, kept)

    (fact,) = _claim_facts(db, log, kept.claim_id)["facts"]
    assert fact["status"] == "current"
    assert fact["correct"]["inspect"] == _inspect_cmd(
        "--repo", REPO, "--ticket", "12", "--include-global", "--claim-key", "decision.legacy-flag"
    )
    (inspected,) = _inspect(fact, tmp_path, db, capsys)
    assert (inspected["claim_id"], inspected["status"]) == (kept.claim_id, "current")
    assert inspected["fingerprint"]


def test_claim_superseded_by_incoming_link_is_historical(tmp_path: Path, capsys) -> None:
    db, log = _base_db(tmp_path)
    registry = ProjectIdentityRegistry.from_bindings([RepoBinding(project_id=PROJECT_ID, repo=REPO)])
    kept, dropped = _decision_claims(registry)
    _record_claims(db, kept, dropped)

    old, new = _claim_facts(db, log, kept.claim_id, dropped.claim_id)["facts"]
    assert old["status"] == "historical"
    assert old["superseded_by"] == {
        "kind": "claim", "id_hash": hashlib.sha256(dropped.claim_id.encode()).hexdigest()[:16]
    }
    assert old["correct"] is None
    assert (new["status"], new["superseded_by"]) == ("current", None)
    (inspected,) = _inspect(new, tmp_path, db, capsys)
    assert inspected["claim_id"] == dropped.claim_id


@pytest.mark.parametrize("store_superseded_row", [False, True])
def test_claim_superseded_by_global_successor_matches_dispatch(tmp_path: Path, store_superseded_row: bool) -> None:
    db, log = _base_db(tmp_path)
    registry = ProjectIdentityRegistry.from_bindings([RepoBinding(project_id=PROJECT_ID, repo=REPO)])
    kept, _dropped = _decision_claims(registry)
    superseded, successor = supersede_claim(
        kept,
        _claim("global-v1", ClaimScope.for_global(), claim_key=kept.claim_key, statement="Drop flag"),
    )
    _record_claims(db, *((superseded, successor) if store_superseded_row else (kept, successor)))
    dispatch_view = KnowledgeStore(db).read(
        ClaimResolutionQuery(requester_repo=REPO, ticket_id="12"),
        registry=registry,
        now=datetime.fromtimestamp(NOW, tz=timezone.utc),
    )
    assert [claim.claim_id for claim in dispatch_view.active] == [successor.claim_id]

    (fact,) = _claim_facts(db, log, kept.claim_id)["facts"]
    assert fact["status"] == "historical"
    assert fact["superseded_by"] == {
        "kind": "claim", "id_hash": hashlib.sha256(successor.claim_id.encode()).hexdigest()[:16]
    }
    assert fact["correct"] is None


def test_disagreeing_equal_authority_claims_are_conflicting(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    scope = ClaimScope(kind="project", project_id=PROJECT_ID)
    _record_claims(db, _claim("c-yes", scope, statement="Ship it."), _claim("c-no", scope, statement="Hold it."))

    facts = _claim_facts(db, log, "c-yes", "c-no")["facts"]
    assert [(fact["status"], fact["correct"]) for fact in facts] == [("conflicting", None), ("conflicting", None)]


def test_malformed_locator_does_not_abort_snapshot(tmp_path: Path) -> None:
    db, log = _base_db(tmp_path)
    bad = "https://[host]/docs"
    claim = _claim(
        "c-bad-ref",
        ClaimScope(kind="project", project_id=PROJECT_ID),
        source=ClaimSource(
            kind="human_decision", actor="maxharris1", ref=bad, recorded_at=CLAIM_T0,
            url=f"https://github.com/{REPO}/pull/12",
        ),
        evidence=(ClaimEvidence(kind="pr_comment", locator=bad, summary="bad"),),
    )
    _record_claims(db, claim)
    packet = _packet((_fact("c-bad-ref", "Supplied", links=(bad, f"https://github.com/{REPO}/pull/12")),))
    with sqlite3.connect(db) as connection:
        add_job(connection, "j-claims", ticket_id="12", created_at=NOW - 100, detail=_role_detail(packet))

    (fact,) = _tickets(db, log)[f"{REPO}#12"]["knowledge"]["jobs"][0]["facts"]
    assert "[host]" not in json.dumps(fact)
    assert fact["links"] == [UNREADABLE_LINK, {"repo": REPO, "path": "pull/12"}]
    assert fact["provenance"]["source"]["ref"] == UNREADABLE_LINK
    assert fact["provenance"]["evidence"] == [{"kind": "pr_comment", "locator": UNREADABLE_LINK}]
    assert fact["status"] == "current"
