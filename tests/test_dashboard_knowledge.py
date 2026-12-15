from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from lib.dashboard import PAGES, collect_snapshot, snapshot_text, tickets_json
from lib.orch_yml import OrchConfig, Project
from lib.project_identity import ProjectIdentityRegistry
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
