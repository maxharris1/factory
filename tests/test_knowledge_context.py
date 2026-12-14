from __future__ import annotations

import json
from dataclasses import replace

import pytest

from lib import role_context
from lib.knowledge_claims import ClaimAuthority, ClaimResolutionQuery, ClaimScope
from lib.knowledge_retrieval import write_index
from lib.role_context import KnowledgeContext, build_role_context, inject_knowledge, select_knowledge
from tests.test_knowledge_retrieval import (
    BASE_TIME,
    PROJECT_A,
    REPO_A,
    REPO_KEY_A,
    SHA_A_CURRENT,
    SHA_A_OLD,
    _make_claim,
    _make_guidance,
    _open_store,
    _registry,
)
from tests.test_role_context import facts  # noqa: F401

QUERY = ClaimResolutionQuery(requester_repo=REPO_A, subsystems=("lib/storage",))
TEXT = "SQLite WAL locking readers"
SCOPE = ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A)
REQUIRED = _make_guidance(line=1, headings=("Risk",), text="Schema migrations need human review.")
TRUSTED = _make_guidance(line=20, headings=("Locking",), text="SQLite WAL locking must stay under 500ms.")
PROOF = _make_claim(
    "c-proof", scope=SCOPE, claim_key="sqlite.wal", statement="SQLite WAL locking test reproduces the stall.",
    source_kind="test_proof", authority=ClaimAuthority.VERIFIED_FACT, url="https://example.test/run/1",
)
VERDICT = _make_claim(
    "c-verdict", scope=SCOPE, claim_key="sqlite.verdict", statement="SQLite WAL locking readers fix is done.",
    source_kind="agent_inference", authority=ClaimAuthority.INFERRED_PREFERENCE,
)


@pytest.fixture
def knowledge(tmp_path):
    store = _open_store(tmp_path)
    for claim in (PROOF, VERDICT):
        store.record(claim)
    index = tmp_path / "retrieval.sqlite"
    write_index(index, claims=(PROOF, VERDICT), guidance=(REQUIRED, TRUSTED))
    return dict(
        query=QUERY, text=TEXT, index_path=index, store=store, registry=_registry(),
        trusted=(TRUSTED,), required=(REQUIRED,), trusted_revisions={REPO_A: SHA_A_CURRENT}, now=BASE_TIME,
    )


def ids(knowledge: KnowledgeContext) -> dict[str, str]:
    return {fact.ref_id: fact.reason for fact in knowledge.facts}


def test_same_task_gives_every_harness_the_same_permitted_facts(facts, knowledge):  # noqa: F811
    packets = [
        role_context.to_record(inject_knowledge(build_role_context("build", facts), **knowledge)) for _ in range(2)
    ]
    assert packets[0] == packets[1]
    remote = role_context.read_record(json.loads(json.dumps(packets[0])))
    assert remote.knowledge == inject_knowledge(build_role_context("build", facts), **knowledge).knowledge
    assert ids(remote.knowledge) == {
        REQUIRED.anchor: "required-policy",
        TRUSTED.anchor: "retrieved",
        "c-proof": "retrieved",
        "c-verdict": "retrieved",
    }
    assert remote.knowledge.bytes == sum(fact.bytes for fact in remote.knowledge.facts) > 0
    for fact in remote.knowledge.facts:
        assert fact.bytes == len(f"{fact.snippet} ({', '.join(fact.links)})".encode())


@pytest.mark.parametrize("role", ["review", "qa"])
def test_verifiers_get_targets_and_reproductions_without_builder_verdict(facts, knowledge, role):  # noqa: F811
    selected = select_knowledge(role, **knowledge)
    assert "c-proof" in ids(selected) and "c-verdict" not in ids(selected)
    assert selected.withheld == 1
    if role == "review":
        review = inject_knowledge(build_role_context("review", facts), **knowledge)
        assert review.review_target == facts.review_target
        assert facts.builder_conclusion not in json.dumps(role_context.to_record(review))
        assert "fix is done" not in json.dumps(role_context.to_record(review))


def test_missing_index_falls_back_to_trusted_sources(knowledge, tmp_path):
    selected = select_knowledge("build", **dict(knowledge, index_path=tmp_path / "missing.sqlite"))
    assert selected.fallback == "no-index"
    assert ids(selected) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}


def test_stale_index_falls_back_to_trusted_sources(knowledge, tmp_path):
    stale = tmp_path / "stale.sqlite"
    old = replace(TRUSTED, revision=replace(TRUSTED.revision, git_sha=SHA_A_OLD))
    write_index(stale, claims=(PROOF, VERDICT), guidance=(old,))
    selected = select_knowledge("build", **dict(knowledge, index_path=stale))
    assert selected.fallback == "stale-index"
    assert ids(selected) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}


def test_corrupt_index_counts_as_stale(knowledge, tmp_path):
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not a database")
    assert select_knowledge("build", **dict(knowledge, index_path=corrupt)).fallback == "stale-index"


def test_budget_overflow_falls_back_and_keeps_required_policy(knowledge):
    floor = select_knowledge("build", **knowledge, max_bytes=0)
    assert floor.fallback == "budget-overflow"
    assert ids(floor) == {REQUIRED.anchor: "required-policy"}
    assert floor.facts[0].snippet == REQUIRED.text
    assert floor.omitted == 1

    roomy = len(role_context._encoded(floor)) + 260
    tight = select_knowledge("build", **knowledge, max_bytes=roomy)
    assert tight.fallback == "budget-overflow"
    assert ids(tight) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}


def test_required_policy_must_come_from_a_trusted_revision(knowledge):
    old = replace(REQUIRED, revision=replace(REQUIRED.revision, git_sha=SHA_A_OLD))
    with pytest.raises(ValueError, match="trusted revision"):
        select_knowledge("build", **dict(knowledge, required=(old,)))


def test_untrusted_fallback_sources_are_never_injected(knowledge, tmp_path):
    old = replace(TRUSTED, revision=replace(TRUSTED.revision, git_sha=SHA_A_OLD))
    selected = select_knowledge("build", **dict(knowledge, trusted=(old,), index_path=tmp_path / "missing.sqlite"))
    assert ids(selected) == {REQUIRED.anchor: "required-policy"}


def test_knowledge_never_displaces_required_context(facts, knowledge):  # noqa: F811
    base = build_role_context("fix", facts)
    budget = len(role_context._encoded(base)) + 40
    fix = inject_knowledge(base, **knowledge, max_bytes=budget)
    assert fix.fix_delta == base.fix_delta and fix.intent == base.intent
    assert ids(fix.knowledge) == {REQUIRED.anchor: "required-policy"}

    later = role_context.attach_evidence(
        replace(base, knowledge=select_knowledge("fix", **knowledge)), max_bytes=budget
    )
    assert ids(later.knowledge) == {REQUIRED.anchor: "required-policy"}
    assert "knowledge" in later.omissions and later.knowledge.omitted == 3
    assert later.fix_delta == base.fix_delta


def test_old_packets_without_knowledge_still_read(facts):  # noqa: F811
    record = role_context.to_record(build_role_context("review", facts))
    del record["knowledge"]
    assert role_context.read_record(record).knowledge is None


def test_inconsistent_knowledge_bytes_are_rejected(facts, knowledge):  # noqa: F811
    record = role_context.to_record(inject_knowledge(build_role_context("build", facts), **knowledge))
    record["knowledge"]["bytes"] += 1
    with pytest.raises(ValueError, match="knowledge bytes"):
        role_context.read_record(record)
