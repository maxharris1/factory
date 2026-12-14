from __future__ import annotations

import gc
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import pytest

from lib import knowledge_store
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    KnowledgeClaim,
    SourceKind,
    UnauthorizedScopeError,
    claim_id,
)
from lib.knowledge_retrieval import (
    EvalCase,
    FactPacket,
    KnowledgeIndexFormatError,
    KnowledgeIndexMissingError,
    RetrievalRequest,
    Role,
    evaluate,
    rebuild_index,
    render_fact,
    render_packet,
    retrieve,
    write_index,
)
from lib.knowledge_sources import GuidanceEntry, GuidanceIndex
from lib.knowledge_store import KnowledgeStore
from lib.project_identity import ProjectIdentityRegistry, default_repo_key, project_id

BASE_TIME = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
REPO_A = "acme/alpha"
REPO_B = "acme/beta"
PROJECT_A = project_id("alpha")
PROJECT_B = project_id("beta")
REPO_KEY_A = default_repo_key(REPO_A)
REPO_KEY_B = default_repo_key(REPO_B)
SHA_A_CURRENT = "a" * 40
SHA_A_OLD = "0" * 40
SHA_B_CURRENT = "b" * 40


def _registry() -> ProjectIdentityRegistry:
    registry = ProjectIdentityRegistry.empty().register_project(PROJECT_A)
    registry = registry.bind_repo(PROJECT_A, REPO_A, trusted_ref="main")
    registry = registry.register_project(PROJECT_B)
    registry = registry.bind_repo(PROJECT_B, REPO_B, trusted_ref="main")
    return registry


def _open_store(tmp_path: Path, name: str = "orch.db") -> KnowledgeStore:
    db_path = tmp_path / name
    with closing(sqlite3.connect(db_path)) as conn:
        knowledge_store.upgrade(conn)
    return KnowledgeStore(db_path)


def _make_claim(
    cid: str,
    *,
    scope: ClaimScope,
    claim_key: str,
    statement: str,
    source_kind: SourceKind = "code_observation",
    authority: ClaimAuthority = ClaimAuthority.CODE_OBSERVATION,
    evidence: tuple[ClaimEvidence, ...] | None = None,
    recorded_at: datetime = BASE_TIME,
    url: str | None = None,
    state: ClaimState = ClaimState.ACTIVE,
    expires_at: datetime | None = None,
    supersedes: tuple[str, ...] = (),
) -> KnowledgeClaim:
    ev = evidence or (
        ClaimEvidence(
            kind="file_span",
            locator=f"lib/{cid}.py#L1-L10",
            summary=f"evidence for {cid}",
            observed_at=recorded_at,
        ),
    )
    return KnowledgeClaim(
        claim_id=claim_id(cid),
        scope=scope,
        claim_key=claim_key,
        statement=statement,
        source=ClaimSource(
            kind=source_kind,
            actor="alice",
            ref=f"ref/{cid}",
            recorded_at=recorded_at,
            url=url,
        ),
        authority=authority,
        revision=ClaimRevision(version=1, git_sha=SHA_A_CURRENT, ref="main"),
        evidence=ev,
        state=state,
        expires_at=expires_at,
        supersedes=tuple(claim_id(item) for item in supersedes),
    )


def _make_guidance(
    *,
    repo: str = REPO_A,
    scope: ClaimScope | None = None,
    path: str = "POLICY.md",
    line: int = 10,
    headings: tuple[str, ...] = ("Locking",),
    text: str = "SQLite WAL locking must stay under 500ms.",
    git_sha: str = SHA_A_CURRENT,
) -> GuidanceEntry:
    effective_scope = scope or ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A)
    digest = "sha256:" + sha256(text.encode("utf-8")).hexdigest()
    return GuidanceEntry(
        repo=repo,
        scope=effective_scope,
        path=path,
        line=line,
        headings=headings,
        text=text,
        revision=ClaimRevision(version=1, git_sha=git_sha, ref="main", content_hash=digest),
    )


def test_builder_gets_relevant_current_facts_with_source_links(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    url_claim = _make_claim(
        "c-url",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="sqlite.wal_locking",
        statement="Enable SQLite WAL locking for concurrent readers.",
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
        url="https://github.com/acme/alpha/pull/12#issuecomment-1",
    )
    locator_claim = _make_claim(
        "c-locator",
        scope=ClaimScope.for_subsystem(PROJECT_A, "lib/storage", repo_key=REPO_KEY_A),
        claim_key="sqlite.busy_timeout",
        statement="SQLite busy timeout is configured to two seconds in storage.",
        source_kind="code_observation",
        authority=ClaimAuthority.CODE_OBSERVATION,
        evidence=(
            ClaimEvidence(
                kind="file_span",
                locator="lib/storage/db.py#L40-L55",
                summary="busy_timeout constant",
            ),
        ),
        url=None,
    )
    unrelated_topic_claim = _make_claim(
        "c-unrelated-topic",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="ui.theme",
        statement="Dashboard uses dark theme palette.",
    )
    guidance = _make_guidance(
        path="lib/storage/POLICY.md",
        line=14,
        scope=ClaimScope.for_subsystem(PROJECT_A, "lib/storage", repo_key=REPO_KEY_A),
        headings=("Storage", "SQLite"),
        text="Always open SQLite readers in read-only URI mode.",
    )

    for claim in (url_claim, locator_claim, unrelated_topic_claim):
        store.record(claim)
    write_index(index_path, claims=(url_claim, locator_claim, unrelated_topic_claim), guidance=GuidanceIndex((guidance,), ()))

    packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A, subsystems=("lib/storage/sqlite",)),
            role="builder",
            text="SQLite WAL locking busy timeout readers",
            budget_chars=2000,
            trusted_revisions={REPO_A: SHA_A_CURRENT},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )

    assert packet.omitted == 0
    by_ref = {fact.ref_id: fact for fact in packet.facts}
    assert set(by_ref) == {"c-url", "c-locator", guidance.anchor}
    assert by_ref["c-url"].kind == "claim"
    assert by_ref["c-url"].links == ("https://github.com/acme/alpha/pull/12#issuecomment-1",)
    assert by_ref["c-locator"].kind == "claim"
    assert by_ref["c-locator"].links == ("lib/storage/db.py#L40-L55",)
    assert by_ref[guidance.anchor].kind == "guidance"
    assert by_ref[guidance.anchor].links == (guidance.anchor,)
    assert all(fact.links for fact in packet.facts)
    assert len(render_packet(packet)) <= 2000


def test_packet_never_exceeds_budget_and_counts_omissions(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    claims = [
        _make_claim(
            "c-top",
            scope=ClaimScope.for_ticket(PROJECT_A, "ticket-9", repo_key=REPO_KEY_A),
            claim_key="deploy.rollback.top",
            statement="Rollback queue drains pending worker leases before restarting deployment.",
            source_kind="ticket_decision",
            authority=ClaimAuthority.TICKET_DECISION,
            url="https://example.com/top",
        ),
        _make_claim(
            "c-mid",
            scope=ClaimScope.for_subsystem(PROJECT_A, "deploy", repo_key=REPO_KEY_A),
            claim_key="deploy.rollback.mid",
            statement="Deployment rollback verifies migration version matches prior release.",
            source_kind="test_proof",
            authority=ClaimAuthority.VERIFIED_FACT,
            url="https://example.com/mid",
        ),
        _make_claim(
            "c-low",
            scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
            claim_key="deploy.rollback.low",
            statement=("Deployment rollback checklist " + "detail " * 80).strip(),
            source_kind="code_observation",
            authority=ClaimAuthority.CODE_OBSERVATION,
            url="https://example.com/low",
        ),
    ]
    for claim in claims:
        store.record(claim)
    write_index(index_path, claims=claims, guidance=())

    full = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(
                requester_repo=REPO_A,
                subsystems=("deploy/runner",),
                ticket_id="ticket-9",
            ),
            role="builder",
            text="deployment rollback",
            budget_chars=5000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert len(full.facts) == 3
    assert full.omitted == 0
    assert full.facts[0].ref_id == "c-top"
    long_fact = next(f for f in full.facts if f.ref_id == "c-low")
    assert long_fact.snippet.endswith("…")

    first_size = len(render_fact(full.facts[0]))
    two_size = len(render_fact(full.facts[0])) + 1 + len(render_fact(full.facts[1]))

    for budget in (0, 20, first_size, first_size + 5, two_size, two_size + 10, 5000):
        packet = retrieve(
            RetrievalRequest(
                query=ClaimResolutionQuery(
                    requester_repo=REPO_A,
                    subsystems=("deploy/runner",),
                    ticket_id="ticket-9",
                ),
                role="builder",
                text="deployment rollback",
                budget_chars=budget,
            ),
            index_path=index_path,
            store=store,
            registry=registry,
            now=BASE_TIME + timedelta(hours=1),
        )
        assert len(render_packet(packet)) <= budget
        assert len(packet.facts) + packet.omitted == 3
        if budget >= first_size:
            assert packet.facts[0].ref_id == "c-top"
        if budget == first_size:
            assert len(packet.facts) == 1
            assert packet.omitted == 2
        if budget == 0:
            assert packet == FactPacket(facts=(), omitted=3)


def test_unrelated_project_with_matching_terms_returns_nothing(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    secret_claim = _make_claim(
        "c-alpha-secret",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="billing.webhook",
        statement="Alpha billing webhook rotates signing secret every Tuesday.",
        url="https://github.com/acme/alpha/issues/99",
    )
    secret_guidance = _make_guidance(
        repo=REPO_A,
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        path="docs/billing.md",
        line=5,
        headings=("Billing Webhook",),
        text="Alpha billing webhook requires strict HMAC verification.",
        git_sha=SHA_A_CURRENT,
    )
    store.record(secret_claim)
    write_index(index_path, claims=(secret_claim,), guidance=(secret_guidance,))

    packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_B, include_global=False),
            role="builder",
            text="billing webhook signing secret HMAC",
            budget_chars=2000,
            trusted_revisions={REPO_A: SHA_A_CURRENT, REPO_B: SHA_B_CURRENT},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )

    assert packet == FactPacket(facts=(), omitted=0)


def test_cross_project_request_rejected_before_opening_index(tmp_path: Path) -> None:
    registry = _registry()
    index_opened = False
    store_opened = False

    def fail_index_connect() -> sqlite3.Connection:
        nonlocal index_opened
        index_opened = True
        raise AssertionError("index connect hook must not be called")

    def fail_store_connect() -> sqlite3.Connection:
        nonlocal store_opened
        store_opened = True
        raise AssertionError("store connect hook must not be called")

    store = KnowledgeStore(tmp_path / "missing.db", connect=fail_store_connect)

    with pytest.raises(UnauthorizedScopeError):
        retrieve(
            RetrievalRequest(
                query=ClaimResolutionQuery(requester_repo=REPO_A, project_id=PROJECT_B),
                role="builder",
                text="anything",
                budget_chars=500,
            ),
            index_path=tmp_path / "missing.sqlite",
            store=store,
            registry=registry,
            now=BASE_TIME,
            connect=fail_index_connect,
        )

    assert not index_opened
    assert not store_opened


def test_missing_index_raises_without_creating_file_and_bad_version_raises(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    missing_path = tmp_path / "does-not-exist.sqlite"

    with pytest.raises(KnowledgeIndexMissingError):
        retrieve(
            RetrievalRequest(
                query=ClaimResolutionQuery(requester_repo=REPO_A),
                role="builder",
                text="sqlite",
                budget_chars=500,
            ),
            index_path=missing_path,
            store=store,
            registry=registry,
            now=BASE_TIME,
        )
    assert not missing_path.exists()

    bad_version_path = tmp_path / "bad-version.sqlite"
    write_index(bad_version_path, claims=(), guidance=())
    with closing(sqlite3.connect(bad_version_path)) as conn:
        conn.execute("UPDATE index_meta SET format_version = 999")
        conn.commit()

    with pytest.raises(KnowledgeIndexFormatError):
        retrieve(
            RetrievalRequest(
                query=ClaimResolutionQuery(requester_repo=REPO_A),
                role="builder",
                text="sqlite",
                budget_chars=500,
            ),
            index_path=bad_version_path,
            store=store,
            registry=registry,
            now=BASE_TIME,
        )


def test_personal_claims_only_for_their_owner(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    alice_project_claim = _make_claim(
        "c-alice-proj",
        scope=ClaimScope.for_personal("alice", project_id=PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="prefs.editor.alice",
        statement="Alice prefers compact pytest traceback output.",
        source_kind="agent_inference",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
    )
    alice_global_claim = _make_claim(
        "c-alice-unscoped",
        scope=ClaimScope.for_personal("alice"),
        claim_key="prefs.shell.alice",
        statement="Alice prefers verbose pytest summary lines.",
        source_kind="agent_inference",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
    )
    bob_claim = _make_claim(
        "c-bob-proj",
        scope=ClaimScope.for_personal("bob", project_id=PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="prefs.editor.bob",
        statement="Bob prefers quiet pytest traceback output.",
        source_kind="agent_inference",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
    )
    alice_other_project = _make_claim(
        "c-alice-beta",
        scope=ClaimScope.for_personal("alice", project_id=PROJECT_B, repo_key=REPO_KEY_B),
        claim_key="prefs.beta.alice",
        statement="Alice prefers pytest xdist in beta project.",
        source_kind="agent_inference",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
    )

    for claim in (alice_project_claim, alice_global_claim, bob_claim, alice_other_project):
        store.record(claim)
    write_index(index_path, claims=(alice_project_claim, alice_global_claim, bob_claim, alice_other_project))

    no_owner = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A, include_global=False),
            role="builder",
            text="pytest traceback summary",
            budget_chars=2000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert no_owner == FactPacket(facts=(), omitted=0)

    alice_packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A, owner_id="alice", include_global=False),
            role="builder",
            text="pytest traceback summary xdist",
            budget_chars=2000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert {f.ref_id for f in alice_packet.facts} == {"c-alice-proj", "c-alice-unscoped"}

    bob_packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A, owner_id="bob", include_global=False),
            role="builder",
            text="pytest traceback summary",
            budget_chars=2000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert {f.ref_id for f in bob_packet.facts} == {"c-bob-proj"}


def test_superseded_expired_revoked_and_old_revision_hits_are_dropped(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    current_claim = _make_claim(
        "c-current",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="cache.current",
        statement="Cache uses bounded LRU eviction for session tokens.",
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
    )
    to_supersede = _make_claim(
        "c-old-superseded",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="cache.eviction",
        statement="Cache uses unbounded FIFO eviction for session tokens.",
        source_kind="code_observation",
        authority=ClaimAuthority.CODE_OBSERVATION,
    )
    expiring = _make_claim(
        "c-expiring",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="cache.temp_flag",
        statement="Cache temporary session token bypass flag is enabled.",
        expires_at=BASE_TIME + timedelta(hours=2),
    )
    to_revoke = _make_claim(
        "c-revoked",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="cache.revoked",
        statement="Cache stores plaintext session tokens on disk.",
    )
    stale_guidance = _make_guidance(
        path="POLICY.md",
        line=3,
        headings=("Cache",),
        text="Legacy cache eviction policy for session tokens.",
        git_sha=SHA_A_OLD,
    )
    fresh_guidance = _make_guidance(
        path="POLICY.md",
        line=20,
        headings=("Cache",),
        text="Current cache eviction policy for session tokens.",
        git_sha=SHA_A_CURRENT,
    )

    for claim in (current_claim, to_supersede, expiring, to_revoke):
        store.record(claim)
    write_index(
        index_path,
        claims=(current_claim, to_supersede, expiring, to_revoke),
        guidance=(stale_guidance, fresh_guidance),
    )

    replacement = _make_claim(
        "c-replacement",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="cache.eviction",
        statement="Cache uses bounded LFU eviction for session tokens.",
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
        recorded_at=BASE_TIME + timedelta(minutes=10),
        supersedes=("c-old-superseded",),
    )
    store.record(replacement)
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute("UPDATE knowledge_claims SET state = 'revoked' WHERE claim_id = 'c-revoked'")
        conn.commit()

    packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A),
            role="builder",
            text="cache eviction session tokens",
            budget_chars=2000,
            trusted_revisions={REPO_A: SHA_A_CURRENT},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=3),
    )

    assert {fact.ref_id for fact in packet.facts} == {"c-current", fresh_guidance.anchor}
    assert packet.omitted == 0


def test_ranking_prefers_scope_subsystem_role_freshness_and_evidence(tmp_path: Path) -> None:
    registry = _registry()

    def rank_pair(
        claim_a: KnowledgeClaim,
        claim_b: KnowledgeClaim,
        *,
        role: Role = "builder",
        query: ClaimResolutionQuery | None = None,
        now: datetime = BASE_TIME + timedelta(days=1),
        name: str,
    ) -> list[str]:
        store = _open_store(tmp_path, name=f"{name}.db")
        index_path = tmp_path / f"{name}.sqlite"
        store.record(claim_a)
        store.record(claim_b)
        write_index(index_path, claims=(claim_a, claim_b))
        q = query or ClaimResolutionQuery(
            requester_repo=REPO_A,
            subsystems=("lib/dispatch/queue",),
            initiative_id="init-1",
            ticket_id="ticket-1",
            include_global=True,
        )
        packet = retrieve(
            RetrievalRequest(
                query=q,
                role=role,
                text="scheduler lock invariant",
                budget_chars=2000,
            ),
            index_path=index_path,
            store=store,
            registry=registry,
            now=now,
        )
        return [fact.ref_id for fact in packet.facts]

    stmt = "Scheduler lock invariant keeps dispatch deterministic."

    scope_claims = [
        _make_claim(
            "s-global",
            scope=ClaimScope.for_global(),
            claim_key="k.global",
            statement=stmt,
        ),
        _make_claim(
            "s-project",
            scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
            claim_key="k.project",
            statement=stmt,
        ),
        _make_claim(
            "s-sub-shallow",
            scope=ClaimScope.for_subsystem(PROJECT_A, "lib", repo_key=REPO_KEY_A),
            claim_key="k.sub.shallow",
            statement=stmt,
        ),
        _make_claim(
            "s-sub-deep",
            scope=ClaimScope.for_subsystem(PROJECT_A, "lib/dispatch", repo_key=REPO_KEY_A),
            claim_key="k.sub.deep",
            statement=stmt,
        ),
        _make_claim(
            "s-initiative",
            scope=ClaimScope.for_initiative(PROJECT_A, "init-1", repo_key=REPO_KEY_A),
            claim_key="k.initiative",
            statement=stmt,
        ),
        _make_claim(
            "s-ticket",
            scope=ClaimScope.for_ticket(PROJECT_A, "ticket-1", repo_key=REPO_KEY_A),
            claim_key="k.ticket",
            statement=stmt,
        ),
    ]
    store = _open_store(tmp_path, name="scope_order.db")
    index_path = tmp_path / "scope_order.sqlite"
    for c in scope_claims:
        store.record(c)
    write_index(index_path, claims=scope_claims)
    scope_packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(
                requester_repo=REPO_A,
                subsystems=("lib/dispatch/queue",),
                initiative_id="init-1",
                ticket_id="ticket-1",
                include_global=True,
            ),
            role="builder",
            text="scheduler lock invariant",
            budget_chars=5000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(days=1),
    )
    assert [f.ref_id for f in scope_packet.facts] == [
        "s-ticket",
        "s-initiative",
        "s-sub-deep",
        "s-sub-shallow",
        "s-project",
        "s-global",
    ]

    test_claim = _make_claim(
        "r-test",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.role.test",
        statement=stmt,
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
        evidence=(ClaimEvidence(kind="test_run", locator="pytest::test_lock", summary="unit proof"),),
    )
    qa_claim = _make_claim(
        "r-qa",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.role.qa",
        statement=stmt,
        source_kind="qa_evidence",
        authority=ClaimAuthority.VERIFIED_FACT,
        evidence=(ClaimEvidence(kind="qa_artifact", locator="qa/run-1.log", summary="qa proof"),),
    )
    assert rank_pair(test_claim, qa_claim, role="builder", name="role_builder") == ["r-test", "r-qa"]
    assert rank_pair(test_claim, qa_claim, role="qa", name="role_qa") == ["r-qa", "r-test"]

    older = _make_claim(
        "f-older",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.fresh.old",
        statement=stmt,
        recorded_at=BASE_TIME - timedelta(days=90),
    )
    newer = _make_claim(
        "f-newer",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.fresh.new",
        statement=stmt,
        recorded_at=BASE_TIME,
    )
    assert rank_pair(older, newer, name="freshness") == ["f-newer", "f-older"]

    indirect = _make_claim(
        "e-indirect",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.ev.indirect",
        statement=stmt,
        source_kind="human_decision",
        authority=ClaimAuthority.VERIFIED_FACT,
        evidence=(ClaimEvidence(kind="pr_comment", locator="pr#1#c1", summary="discussion"),),
    )
    direct = _make_claim(
        "e-direct",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.ev.direct",
        statement=stmt,
        source_kind="human_decision",
        authority=ClaimAuthority.VERIFIED_FACT,
        evidence=(
            ClaimEvidence(kind="commit", locator="commit:abc1234", summary="merged commit"),
            ClaimEvidence(kind="test_run", locator="ci#42", summary="green run"),
        ),
    )
    assert rank_pair(indirect, direct, name="direct_evidence") == ["e-direct", "e-indirect"]


def test_query_text_with_fts_operators_is_literal(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    wal_claim = _make_claim(
        "c-wal",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="db.wal",
        statement="SQLite WAL mode avoids reader starvation.",
    )
    walrus_claim = _make_claim(
        "c-walrus",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="animals.walrus",
        statement="Walrus operator requires Python 3.8 or newer.",
    )
    store.record(wal_claim)
    store.record(walrus_claim)
    write_index(index_path, claims=(wal_claim, walrus_claim))

    for query_text in (
        'NOT sqlite AND "unclosed',
        "headings:wal NEAR/2 (starvation)",
        "nonexistent_col:wal ^start -wal",
    ):
        packet = retrieve(
            RetrievalRequest(
                query=ClaimResolutionQuery(requester_repo=REPO_A),
                role="builder",
                text=query_text,
                budget_chars=2000,
            ),
            index_path=index_path,
            store=store,
            registry=registry,
            now=BASE_TIME + timedelta(hours=1),
        )
        assert any(fact.ref_id == "c-wal" for fact in packet.facts)

    wildcard_packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A),
            role="builder",
            text="wal*",
            budget_chars=2000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert [fact.ref_id for fact in wildcard_packet.facts] == ["c-wal"]

    punct_packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A),
            role="builder",
            text='*** "" () ::: ---',
            budget_chars=2000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert punct_packet == FactPacket(facts=(), omitted=0)


def test_unrelated_project_with_zero_budget_and_tampered_index_returns_nothing(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    alpha_claim = _make_claim(
        "c-alpha-only",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="secret.token",
        statement="Alpha payment signing key rotates nightly.",
    )
    alpha_guidance = _make_guidance(
        repo=REPO_A,
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        path="docs/payments.md",
        line=7,
        headings=("Payments",),
        text="Alpha payment signing key lives in HSM.",
        git_sha=SHA_A_CURRENT,
    )
    store.record(alpha_claim)
    write_index(index_path, claims=(alpha_claim,), guidance=(alpha_guidance,))

    zero_budget = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_B, include_global=False),
            role="builder",
            text="payment signing key",
            budget_chars=0,
            trusted_revisions={REPO_B: SHA_B_CURRENT},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert zero_budget == FactPacket(facts=(), omitted=0)

    with closing(sqlite3.connect(index_path)) as conn:
        conn.execute(
            "UPDATE docs SET project_id = ?, repo_key = ? WHERE ref_id IN (?, ?)",
            (PROJECT_B, REPO_KEY_B, alpha_claim.claim_id, alpha_guidance.anchor),
        )
        conn.commit()

    after_tamper = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_B, include_global=False),
            role="builder",
            text="payment signing key",
            budget_chars=2000,
            trusted_revisions={REPO_B: SHA_B_CURRENT},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert after_tamper == FactPacket(facts=(), omitted=0, stale=2)


def test_stale_hits_are_not_counted_in_omitted_and_ties_break_by_doc_id(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    c1 = _make_claim(
        "tie-1",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.same.a",
        statement="Worker heartbeat uses exponential backoff.",
        url="https://example.com/1",
    )
    c2 = _make_claim(
        "tie-2",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.same.b",
        statement="Worker heartbeat uses exponential backoff.",
        url="https://example.com/2",
    )
    expired = _make_claim(
        "tie-expired",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="k.same.c",
        statement="Worker heartbeat uses exponential backoff.",
        expires_at=BASE_TIME + timedelta(minutes=30),
        url="https://example.com/3",
    )
    for c in (c2, c1, expired):
        store.record(c)
    write_index(index_path, claims=(c2, expired, c1))

    full = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A),
            role="builder",
            text="worker heartbeat backoff",
            budget_chars=2000,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert [f.ref_id for f in full.facts] == ["tie-1", "tie-2"]
    assert full.omitted == 0

    one_budget = len(render_fact(full.facts[0]))
    tight = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A),
            role="builder",
            text="worker heartbeat backoff",
            budget_chars=one_budget,
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert [f.ref_id for f in tight.facts] == ["tie-1"]
    assert tight.omitted == 1


def test_multi_repo_isolation_headings_global_and_atomic_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_api = "acme/alpha-api"
    repo_key_api = default_repo_key(repo_api)
    registry = _registry().bind_repo(PROJECT_A, repo_api, trusted_ref="main")
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"

    api_only = _make_claim(
        "c-api-only",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=repo_key_api),
        claim_key="canary.api",
        statement="Canary promotion waits ten minutes.",
    )
    project_wide = _make_claim(
        "c-proj-wide",
        scope=ClaimScope.for_project(PROJECT_A),
        claim_key="canary.project",
        statement="Canary promotion checks error rate.",
    )
    global_claim = _make_claim(
        "c-global",
        scope=ClaimScope.for_global(),
        claim_key="canary.global",
        statement="Canary promotion requires green CI.",
    )
    heading_guidance = _make_guidance(
        repo=REPO_A,
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        path="docs/release.md",
        line=12,
        headings=("Release", "Canary"),
        text="Wait five minutes before promoting traffic.",
    )

    for c in (api_only, project_wide, global_claim):
        store.record(c)
    write_index(index_path, claims=(api_only, project_wide, global_claim), guidance=(heading_guidance,))

    with_global = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A, include_global=True),
            role="reviewer",
            text="canary",
            budget_chars=2000,
            trusted_revisions={REPO_A.upper(): SHA_A_CURRENT.upper()},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert {f.ref_id for f in with_global.facts} == {"c-proj-wide", "c-global", heading_guidance.anchor}

    no_global = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A, include_global=False),
            role="reviewer",
            text="canary",
            budget_chars=2000,
            trusted_revisions={REPO_A: SHA_A_CURRENT},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert {f.ref_id for f in no_global.facts} == {"c-proj-wide", heading_guidance.anchor}

    def fail_replace(src: object, dst: object) -> None:
        raise OSError("simulated crash during replace")

    monkeypatch.setattr("lib.knowledge_retrieval.os.replace", fail_replace)
    with pytest.raises(OSError, match="simulated crash"):
        write_index(index_path, claims=(), guidance=())

    assert not list(tmp_path.glob("*.tmp"))
    after_failed_write = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A, include_global=False),
            role="reviewer",
            text="canary",
            budget_chars=2000,
            trusted_revisions={REPO_A: SHA_A_CURRENT},
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert {f.ref_id for f in after_failed_write.facts} == {"c-proj-wide", heading_guidance.anchor}


def _bulk_record(store: KnowledgeStore, claims: list[KnowledgeClaim]) -> None:
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.executemany(
            knowledge_store._INSERT_CLAIM_SQL,
            [knowledge_store._claim_columns(claim) for claim in claims],
        )


def test_lost_index_is_rebuilt_from_store_and_guidance(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"
    current = _make_claim(
        "c-current",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="queue.retry",
        statement="Queue retries back off exponentially up to five minutes.",
        url="https://github.com/acme/alpha/pull/7",
    )
    old = _make_claim(
        "c-old",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="queue.retry_old",
        statement="Queue retries back off linearly.",
    )
    replacement = _make_claim(
        "c-new",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="queue.retry_old",
        statement="Queue retries back off with jitter.",
        recorded_at=BASE_TIME + timedelta(minutes=5),
        supersedes=("c-old",),
    )
    foreign = _make_claim(
        "c-foreign",
        scope=ClaimScope.for_project(PROJECT_B, repo_key=REPO_KEY_B),
        claim_key="queue.retry",
        statement="Queue retries back off forever.",
    )
    guidance = _make_guidance(headings=("Queue",), text="Queue retries must be idempotent.")
    for claim in (current, old, replacement, foreign):
        store.record(claim)
    rebuild_index(index_path, store=store, guidance=(guidance,))

    request = RetrievalRequest(
        query=ClaimResolutionQuery(requester_repo=REPO_A),
        role="builder",
        text="queue retries back off",
        budget_chars=2000,
        trusted_revisions={REPO_A: SHA_A_CURRENT},
    )

    def run() -> FactPacket:
        return retrieve(request, index_path=index_path, store=store, registry=registry, now=BASE_TIME + timedelta(hours=1))

    before = run()
    assert {fact.ref_id for fact in before.facts} == {"c-current", "c-new", guidance.anchor}

    index_path.unlink()
    with pytest.raises(KnowledgeIndexMissingError):
        run()
    assert not index_path.exists()

    stats = rebuild_index(index_path, store=store, guidance=(guidance,))
    assert (stats.claim_count, stats.guidance_count) == (4, 1)
    assert run() == before


def test_rebuild_cli_reads_state_db_without_writing_it(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    for n in range(3):
        store.record(
            _make_claim(
                f"c-{n}",
                scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
                claim_key=f"cli.{n}",
                statement=f"Claim number {n} for the rebuild command.",
            )
        )
    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY)")
        conn.commit()
    db_before = store.path.read_bytes()
    index_path = tmp_path / "derived" / "retrieval.sqlite"

    result = subprocess.run(
        [sys.executable, "-m", "lib.knowledge_retrieval", "rebuild", "--db", str(store.path), "--index", str(index_path)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"rebuilt {index_path}: 3 claims, 0 guidance sections"
    assert store.path.read_bytes() == db_before
    with closing(sqlite3.connect(index_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM docs WHERE kind = 'claim'").fetchone()[0] == 3

    missing = subprocess.run(
        [sys.executable, "-m", "lib.knowledge_retrieval", "rebuild", "--db", str(tmp_path / "nope.db"), "--index", str(index_path)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 1
    assert not (tmp_path / "nope.db").exists()


def test_failed_rebuild_keeps_the_previous_index(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"
    claim = _make_claim(
        "c-keep",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="keep.me",
        statement="Rollback keeps the previous index.",
    )
    store.record(claim)
    rebuild_index(index_path, store=store)
    before = index_path.read_bytes()

    with closing(sqlite3.connect(store.path)) as conn:
        knowledge_store.downgrade(conn, to_version=0)
    with pytest.raises(knowledge_store.KnowledgeMigrationError):
        rebuild_index(index_path, store=store)

    assert index_path.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


_TOPICS = (
    "heartbeat", "quarantine", "checkpoint", "rollback", "throttle",
    "watermark", "lease", "snapshot", "backpressure", "tombstone",
)
_FILLER_WORDS = (
    "worker", "queue", "poller", "dispatch", "review", "branch", "merge", "budget",
    "harness", "ticket", "label", "token", "cache", "index", "proof", "deploy",
)


def _evaluation_corpus(store: KnowledgeStore) -> tuple[list[EvalCase], list[GuidanceEntry]]:
    import random

    rng = random.Random(5183)
    scope_a = ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A)
    scope_b = ClaimScope.for_project(PROJECT_B, repo_key=REPO_KEY_B)
    claims: list[KnowledgeClaim] = []
    guidance: list[GuidanceEntry] = []
    cases: list[EvalCase] = []
    for topic in _TOPICS:
        current = _make_claim(
            f"{topic}-current", scope=scope_a, claim_key=f"{topic}.rule",
            statement=f"The worker {topic} rule is enforced by the poller.",
            recorded_at=BASE_TIME + timedelta(minutes=5),
            supersedes=(f"{topic}-superseded",),
        )
        superseded = _make_claim(
            f"{topic}-superseded", scope=scope_a, claim_key=f"{topic}.rule",
            statement=f"The worker {topic} rule was disabled in the poller.",
        )
        expired = _make_claim(
            f"{topic}-expired", scope=scope_a, claim_key=f"{topic}.temporary",
            statement=f"Temporary worker {topic} override for the poller.",
            expires_at=BASE_TIME + timedelta(minutes=30),
        )
        foreign = _make_claim(
            f"{topic}-foreign", scope=scope_b, claim_key=f"{topic}.rule",
            statement=f"The worker {topic} rule in another project.",
        )
        claims.extend((current, superseded, expired, foreign))
        fresh_doc = _make_guidance(
            path=f"docs/{topic}.md", line=1, headings=(topic.title(),),
            text=f"Operators tune the worker {topic} rule here.",
        )
        old_doc = _make_guidance(
            path=f"docs/{topic}.md", line=40, headings=(topic.title(),),
            text=f"Legacy worker {topic} rule notes.", git_sha=SHA_A_OLD,
        )
        guidance.extend((fresh_doc, old_doc))
        cases.append(
            EvalCase(
                name=topic,
                request=RetrievalRequest(
                    query=ClaimResolutionQuery(requester_repo=REPO_A),
                    role="builder",
                    text=f"worker {topic} rule",
                    budget_chars=1200,
                    trusted_revisions={REPO_A: SHA_A_CURRENT},
                ),
                expected_ids=frozenset({f"{topic}-current", fresh_doc.anchor}),
                stale_ids=frozenset({f"{topic}-superseded", f"{topic}-expired", old_doc.anchor}),
            )
        )
    for n in range(1950):
        words = " ".join(rng.choice(_FILLER_WORDS) for _ in range(8))
        claims.append(
            _make_claim(
                f"filler-{n}", scope=scope_a if n % 2 else scope_b, claim_key=f"filler.{n}",
                statement=f"Filler {n}: {words}.",
            )
        )
    _bulk_record(store, claims)
    return cases, guidance


def test_evaluation_on_fixed_queries(tmp_path: Path) -> None:
    subprocess.run(
        [sys.executable, "-E", "-m", "tests.test_knowledge_retrieval", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )


def _evaluate_fixed_queries(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"
    cases, guidance = _evaluation_corpus(store)
    stats = rebuild_index(index_path, store=store, guidance=guidance)
    assert stats.claim_count + stats.guidance_count == 2010

    gc.collect()
    report = evaluate(
        cases,
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
        clock=time.process_time,
    )
    print(report)

    assert len(report.cases) == len(_TOPICS)
    assert report.recall == 1.0
    assert report.stale_hits == 0
    assert report.empty_ok
    assert report.p95_ms < 250.0


def test_evaluation_empty_case(tmp_path: Path) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"
    rebuild_index(index_path, store=store)

    def case(name: str, text: str) -> EvalCase:
        return EvalCase(
            name=name,
            request=RetrievalRequest(query=ClaimResolutionQuery(requester_repo=REPO_A), role="qa", text=text, budget_chars=500),
            expected_ids=frozenset(),
        )

    empty = evaluate(
        (case("empty-store", "worker heartbeat"), case("no-terms", "?! --")),
        index_path=index_path, store=store, registry=registry, now=BASE_TIME,
    )
    assert (empty.recall, empty.stale_hits, empty.empty_ok) == (1.0, 0, True)

    store.record(
        _make_claim(
            "c-heartbeat",
            scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
            claim_key="hb",
            statement="Worker heartbeat every minute.",
        )
    )
    rebuild_index(index_path, store=store)
    leaked = evaluate((case("should-be-empty", "worker heartbeat"),), index_path=index_path, store=store, registry=registry, now=BASE_TIME)
    assert leaked.empty_ok is False
    assert leaked.cases[0].returned_ids == ("c-heartbeat",)

    assert evaluate((), index_path=index_path, store=store, registry=registry, now=BASE_TIME).recall == 1.0


def test_candidate_scoped_resolution_preserves_unmatched_lineage_conflicts_and_mutation_checks(
    tmp_path: Path,
) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"
    scope = ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A)
    query_token = "xylophone"

    c_superseded = _make_claim(
        "c-superseded",
        scope=scope,
        claim_key="k.sup",
        statement=f"Old {query_token} rule.",
    )
    c_unmatched_replacement = _make_claim(
        "c-unmatched-replacement",
        scope=scope,
        claim_key="k.sup.next",
        statement="Unrelated wording replaces old rule.",
        recorded_at=BASE_TIME + timedelta(minutes=5),
        supersedes=("c-superseded",),
    )

    c_saved = _make_claim(
        "c-saved",
        scope=scope,
        claim_key="k.saved",
        statement=f"Active {query_token} rule with \"quotes\" and unicode — ok.",
        url="https://example.com/saved",
        expires_at=BASE_TIME + timedelta(days=2),
        evidence=(
            ClaimEvidence(
                kind="file_span",
                locator="lib/saved.py#L1-L2",
                summary="saved evidence",
                digest="sha256:" + ("1" * 64),
                observed_at=BASE_TIME,
            ),
        ),
    )
    c_high_anchor = _make_claim(
        "c-high-anchor",
        scope=scope,
        claim_key="k.anchor",
        statement="Approved policy anchor without query term.",
        source_kind="approved_doc",
        authority=ClaimAuthority.APPROVED_INTENT,
    )
    c_invalid_superseder = _make_claim(
        "c-invalid-superseder",
        scope=scope,
        claim_key="k.invalid",
        statement="Low authority attempt without query term.",
        supersedes=("c-saved", "c-high-anchor"),
    )

    c_blocked_by_cycle = _make_claim(
        "c-blocked-by-cycle",
        scope=scope,
        claim_key="k.cycle",
        statement=f"Lower authority {query_token} claim blocked by cycle.",
    )
    c_cycle_a = _make_claim(
        "c-cycle-a",
        scope=scope,
        claim_key="k.cycle",
        statement="First unmatched cycle node.",
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
        supersedes=("c-cycle-b",),
    )
    c_cycle_b = _make_claim(
        "c-cycle-b",
        scope=scope,
        claim_key="k.cycle.other",
        statement="Second unmatched cycle node.",
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
        supersedes=("c-cycle-a",),
    )

    c_overridden = _make_claim(
        "c-overridden",
        scope=scope,
        claim_key="k.override",
        statement=f"Low authority {query_token} statement.",
    )
    c_higher_unmatched = _make_claim(
        "c-higher-unmatched",
        scope=scope,
        claim_key="k.override",
        statement="Higher authority statement without query term.",
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
    )

    c_unblocked = _make_claim(
        "c-unblocked",
        scope=scope,
        claim_key="k.unblocked",
        statement=f"Low authority {query_token} claim unblocked when peer is superseded.",
    )
    c_peer_superseded = _make_claim(
        "c-peer-superseded",
        scope=scope,
        claim_key="k.unblocked",
        statement="Higher authority peer without query term.",
        source_kind="test_proof",
        authority=ClaimAuthority.VERIFIED_FACT,
    )
    c_peer_killer = _make_claim(
        "c-peer-killer",
        scope=scope,
        claim_key="k.killer",
        statement="Supersedes the higher authority peer without query term.",
        source_kind="approved_doc",
        authority=ClaimAuthority.APPROVED_INTENT,
        supersedes=("c-peer-superseded",),
    )

    c_mutated = _make_claim(
        "c-mutated",
        scope=scope,
        claim_key="k.mutated",
        statement=f"Original {query_token} text before direct DB edit.",
    )
    c_reformatted_json = _make_claim(
        "c-reformatted-json",
        scope=scope,
        claim_key="k.reformatted",
        statement=f"Semantically identical {query_token} claim.",
    )

    all_claims = [
        c_superseded,
        c_unmatched_replacement,
        c_saved,
        c_high_anchor,
        c_invalid_superseder,
        c_blocked_by_cycle,
        c_cycle_a,
        c_cycle_b,
        c_overridden,
        c_higher_unmatched,
        c_unblocked,
        c_peer_superseded,
        c_peer_killer,
        c_mutated,
        c_reformatted_json,
    ]
    for claim in all_claims:
        store.record(claim)
    rebuild_index(index_path, store=store)

    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute(
            "UPDATE knowledge_claims SET statement = ? WHERE claim_id = 'c-mutated'",
            (f"Tampered {query_token} text without fingerprint update.",),
        )
        raw_source = conn.execute(
            "SELECT source_json FROM knowledge_claims WHERE claim_id = 'c-reformatted-json'"
        ).fetchone()[0]
        conn.execute(
            "UPDATE knowledge_claims SET source_json = ? WHERE claim_id = 'c-reformatted-json'",
            (json.dumps(json.loads(raw_source), indent=2),),
        )
        conn.commit()

    query = ClaimResolutionQuery(requester_repo=REPO_A)
    eval_at = BASE_TIME + timedelta(hours=1)
    packet = retrieve(
        RetrievalRequest(query=query, role="builder", text=query_token, budget_chars=5000),
        index_path=index_path,
        store=store,
        registry=registry,
        now=eval_at,
    )

    full_active = {c.claim_id for c in store.read(query, registry=registry, now=eval_at).active}
    matched_ids = {
        "c-superseded",
        "c-saved",
        "c-blocked-by-cycle",
        "c-overridden",
        "c-unblocked",
        "c-mutated",
        "c-reformatted-json",
    }
    expected = (full_active & matched_ids) - {"c-mutated"}
    assert expected == {"c-saved", "c-unblocked", "c-reformatted-json"}
    assert {fact.ref_id for fact in packet.facts} == expected
    assert packet.omitted == 0


def test_evaluate_clock_defaults_to_perf_counter_and_supports_custom_clock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"
    claim = _make_claim(
        "c-clock",
        scope=ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A),
        claim_key="clock.rule",
        statement="Worker clock rule is deterministic.",
    )
    store.record(claim)
    rebuild_index(index_path, store=store)
    eval_cases = (
        EvalCase(
            name="clock-1",
            request=RetrievalRequest(
                query=ClaimResolutionQuery(requester_repo=REPO_A),
                role="builder",
                text="worker clock rule",
                budget_chars=500,
            ),
            expected_ids=frozenset({"c-clock"}),
        ),
        EvalCase(
            name="clock-2",
            request=RetrievalRequest(
                query=ClaimResolutionQuery(requester_repo=REPO_A),
                role="builder",
                text="worker clock rule",
                budget_chars=500,
            ),
            expected_ids=frozenset({"c-clock"}),
        ),
    )

    perf_ticks = iter([10.0, 10.125, 20.0, 20.300])
    monkeypatch.setattr("lib.knowledge_retrieval.time.perf_counter", lambda: next(perf_ticks))
    default_report = evaluate(eval_cases, index_path=index_path, store=store, registry=registry, now=BASE_TIME)
    assert default_report.recall == 1.0
    assert default_report.p95_ms == pytest.approx(300.0)

    custom_ticks = iter([5.0, 5.010, 6.0, 6.020])
    custom_report = evaluate(
        eval_cases,
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME,
        clock=lambda: next(custom_ticks),
    )
    assert custom_report.recall == 1.0
    assert custom_report.p95_ms == pytest.approx(20.0)


def test_candidate_fast_path_rejects_tampered_store_and_ignores_tampered_index_fields(
    tmp_path: Path,
) -> None:
    registry = _registry()
    store = _open_store(tmp_path)
    index_path = tmp_path / "retrieval.sqlite"
    scope = ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A)
    token = "quartz"

    c_live = _make_claim(
        "c-live",
        scope=scope,
        claim_key="k.live",
        statement=f"Live   {token}   statement.",
        url="https://example.com/live",
    )
    c_tampered_ev = _make_claim(
        "c-tampered-ev",
        scope=scope,
        claim_key="k.ev",
        statement=f"Claim {token} with tampered evidence.",
    )
    c_tampered_rev = _make_claim(
        "c-tampered-rev",
        scope=scope,
        claim_key="k.rev",
        statement=f"Claim {token} with tampered revision.",
    )
    for claim in (c_live, c_tampered_ev, c_tampered_rev):
        store.record(claim)
    rebuild_index(index_path, store=store)

    with closing(sqlite3.connect(store.path)) as conn:
        conn.execute(
            "UPDATE knowledge_claims SET evidence_json = ? WHERE claim_id = 'c-tampered-ev'",
            (json.dumps([{"digest": None, "kind": "file_span", "locator": "lib/tampered.py#L1", "observed_at": None, "summary": "tampered"}]),),
        )
        conn.execute(
            "UPDATE knowledge_claims SET revision_json = ? WHERE claim_id = 'c-tampered-rev'",
            (json.dumps({"content_hash": None, "git_sha": "f" * 40, "ref": "main", "version": 2}),),
        )
        conn.commit()

    with closing(sqlite3.connect(index_path)) as conn:
        conn.execute(
            "UPDATE docs SET text = ?, links_json = ?, source_kind = ? WHERE ref_id = 'c-live'",
            ("Tampered index snippet", json.dumps(["https://evil.example/link"]), "agent_inference"),
        )
        conn.commit()

    # Exact budget after collapsing spaces: "Live quartz statement. (https://example.com/live)" -> 49 chars
    expected_rendered = "Live quartz statement. (https://example.com/live)"
    packet = retrieve(
        RetrievalRequest(
            query=ClaimResolutionQuery(requester_repo=REPO_A),
            role="builder",
            text=token,
            budget_chars=len(expected_rendered),
        ),
        index_path=index_path,
        store=store,
        registry=registry,
        now=BASE_TIME + timedelta(hours=1),
    )
    assert [fact.ref_id for fact in packet.facts] == ["c-live"]
    assert packet.facts[0].snippet == "Live quartz statement."
    assert packet.facts[0].links == ("https://example.com/live",)
    assert packet.omitted == 0
    assert packet.rendered_chars == len(expected_rendered)


if __name__ == "__main__":
    _evaluate_fixed_queries(Path(sys.argv[1]))
