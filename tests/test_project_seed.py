from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lib import knowledge_store
from lib.knowledge_claims import ClaimAuthority, ClaimResolutionQuery, ClaimScope
from lib.knowledge_retrieval import rebuild_index
from lib.orch_yml import Project
from lib.project_identity import ProjectIdentityRegistry, project_id
from lib.project_manifest import TrustedSettings, validate_manifest
from lib.project_seed import (
    OnboardingApproval,
    OnboardingRecord,
    SeedError,
    SourceRevision,
    onboarding_digest,
    plan_seed,
    seed_project,
    source_revision_from_checkout,
    validate,
)
from lib.role_context import select_knowledge

PID = project_id("club")
REPO = "acme/books"
REV = SourceRevision(REPO, "main", "a1" * 20)
REGISTRY = (
    ProjectIdentityRegistry.empty()
    .register_project(PID).bind_repo(PID, REPO, trusted_ref="main")
    .register_project("other").bind_repo("other", "acme/other", trusted_ref="main")
)
TRUSTED = TrustedSettings(
    registrations=(Project(repo=REPO, factory_ref="main"),),
    reviewers=frozenset({"Alice"}),
    journeys=frozenset({"vote"}),
    registry=REGISTRY,
)
QUERY = ClaimResolutionQuery(project_id=PID, include_global=False)
WHEN = datetime(2026, 12, 1, tzinfo=timezone.utc)
TEXT = """Vision: intent: Members vote monthly.
Users: intent: Invited readers only.
Exclusions: intent: No payments.
## Proof journeys
- intent: Cast one vote.
- behavior: The form allows two votes.
## Open decisions
Who breaks ties?
"""


@pytest.fixture
def record():
    result = validate_manifest({
        "version": 1,
        "project": {"id": PID},
        "trusted_ref": "main",
        "repos": [{"repo": REPO}],
        "product_source": {"kind": "doc", "location": "vision.md"},
        "tracker": {"kind": "github"},
        "review": {"owners": ["alice"]},
        "verification": {"profile": "none", "journeys": ["vote"]},
    }, TRUSTED)
    assert result.manifest is not None, result.findings
    return OnboardingRecord(1, result.manifest, TEXT, (REV,))


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "orch.db"
    with closing(sqlite3.connect(path)) as conn:
        knowledge_store.upgrade(conn)
    return knowledge_store.KnowledgeStore(path)


def approve(record):
    return OnboardingApproval("alice", WHEN, onboarding_digest(record))


def test_approved_fixture_seeds_all_categories_for_selected_project(store, record):
    api = SourceRevision("acme/api", "main", "b" * 40)
    registry = REGISTRY.bind_repo(PID, api.repo, trusted_ref=api.ref)
    record = replace(record, source_revisions=(REV, api))
    result = seed_project(store, record, approve(record), replace(TRUSTED, registry=registry))
    active = store.read(QUERY, registry=registry).active
    assert result.project_id == PID
    assert {c.claim_id for c in active} == set(result.recorded)
    assert all(c.scope == ClaimScope.for_project(PID) for c in active)
    assert all(c.source.recorded_at == WHEN and c.revision.git_sha == REV.git_sha for c in active)
    constraints = [c for c in active if c.authority == ClaimAuthority.APPROVED_INTENT]
    assert all(c.claim_key.startswith("onboarding.constraint.") for c in constraints)
    assert {c.statement for c in constraints} == {
        "Members vote monthly.", "Invited readers only.", "No payments.",
    }
    facts = {c.claim_key: c for c in active if c.authority == ClaimAuthority.VERIFIED_FACT}
    assert "vote" in facts["onboarding.journey.vote"].statement
    assert any(k.startswith("onboarding.journey.intent.") and c.statement == "Cast one vote." for k, c in facts.items())
    assert any(k.startswith("onboarding.question.") and c.statement == "Who breaks ties?" for k, c in facts.items())
    assert facts["onboarding.source_revision.acme.books"].evidence[0].locator == f"{REPO}@{REV.git_sha}"
    assert facts["onboarding.source_revision.acme.api"].evidence[0].locator == f"{api.repo}@{api.git_sha}"
    assert all(c.source.kind == "human_decision" for c in facts.values())


def test_repeat_import_does_not_duplicate(store, record):
    first = seed_project(store, record, approve(record), TRUSTED)
    rows = store.all_claims()
    active = store.read(QUERY, registry=REGISTRY).active
    again = seed_project(store, record, approve(record), TRUSTED)
    assert len(rows) == len(first.recorded) == 8
    assert first.skipped == again.recorded == ()
    assert again.skipped == first.recorded
    assert store.all_claims() == rows
    assert store.read(QUERY, registry=REGISTRY).active == active


def test_provisional_observations_stay_separate(store, record):
    text = TEXT.replace("Users:", "behavior: Voting is weekly.\nUsers:")
    record = replace(record, record_text=text + "behavior: Ties currently fail.\n")
    plan = plan_seed(record, approve(record), TRUSTED)
    observations = {"Voting is weekly.", "The form allows two votes.", "Ties currently fail."}
    assert {c.statement for c in plan.provisional} == observations
    assert observations.isdisjoint(c.statement for c in plan.approved)
    seed_project(store, record, approve(record), TRUSTED)
    claims = store.all_claims()
    for claim in plan.provisional:
        assert claim in claims
        assert claim.claim_key.startswith("onboarding.provisional.")
        assert claim.authority == ClaimAuthority.CODE_OBSERVATION
        assert claim.source.kind == "code_observation"


@pytest.mark.parametrize("changes", [
    {"version": 2},
    {"source_revisions": ()},
    {"source_revisions": (replace(REV, repo="acme/unknown"),)},
    {"source_revisions": (REV, replace(REV, repo="acme/other"))},
    {"source_revisions": (REV, replace(REV, ref="dev"))},
    {"source_revisions": (replace(REV, git_sha="x" * 40),)},
    {"record_text": TEXT.split("## Open decisions")[0]},
    {"record_text": TEXT.replace("intent: No payments.", "No payments.")},
    {"record_text": TEXT.replace("intent: No payments.", "intent: ")},
    {"record_text": TEXT.replace("Who breaks ties?", "~~~\nWho breaks ties?\n~~~")},
    {"record_text": TEXT + "ASIA" + "A" * 16},
    {"record_text": TEXT + "password=hidden"},
])
def test_rejects_invalid_input_without_writing(store, record, changes):
    invalid = replace(record, **changes)
    with pytest.raises(SeedError) as error:
        seed_project(store, invalid, approve(invalid), TRUSTED)
    assert error.value.findings
    assert "ASIA" not in str(error.value) and "hidden" not in str(error.value)
    assert store.all_claims() == []


@pytest.mark.parametrize("trusted", [
    replace(TRUSTED, journeys=frozenset()),
    replace(TRUSTED, registry=ProjectIdentityRegistry.empty()),
])
def test_rechecks_trusted_settings(store, record, trusted):
    with pytest.raises(SeedError):
        seed_project(store, record, approve(record), trusted)
    assert store.all_claims() == []


def test_rejects_sensitive_source_metadata_before_recording_claims(store, record):
    api = SourceRevision("acme/api", "sk-" + "a" * 24, "b" * 40)
    registry = REGISTRY.bind_repo(PID, api.repo, trusted_ref=api.ref)
    record = replace(record, source_revisions=(REV, api))
    with pytest.raises(SeedError) as error:
        seed_project(store, record, approve(record), replace(TRUSTED, registry=registry))
    assert api.ref not in str(error.value)
    assert store.all_claims() == []


@pytest.mark.parametrize("changes", [
    {"approver": "mallory"},
    {"approved_at": WHEN.replace(tzinfo=None)},
    {"approved_at": WHEN.astimezone(timezone(timedelta(hours=1)))},
])
def test_rejects_invalid_approval(store, record, changes):
    with pytest.raises(SeedError):
        seed_project(store, record, replace(approve(record), **changes), TRUSTED)
    assert store.all_claims() == []


def test_stale_approval_cannot_authorize_edits(store, record):
    approval = approve(record)
    assert validate(record, approval, TRUSTED) == ()
    no_journeys = replace(record.manifest.verification, journeys=())
    for edited in (
        replace(record, record_text=TEXT.replace("monthly", "daily")),
        replace(record, source_revisions=(replace(REV, git_sha="b" * 40),)),
        replace(record, manifest=replace(record.manifest, verification=no_journeys)),
    ):
        with pytest.raises(SeedError):
            seed_project(store, edited, approval, TRUSTED)
    assert store.all_claims() == []


def test_source_revision_from_checkout_is_read_only(tmp_path):
    def git(*args):
        return subprocess.check_output([
            "git", "-C", tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.org", *args,
        ], text=True).strip()

    def snapshot():
        return git("status", "--porcelain", "-b"), git("rev-parse", "HEAD"), git("show-ref")

    git("init", "-q", "-b", "main")
    git("commit", "--allow-empty", "-qm", "base")
    git("switch", "-qc", "work")
    git("commit", "--allow-empty", "-qm", "work")
    (tmp_path / "untracked").write_text("keep")
    before = snapshot()
    assert source_revision_from_checkout(tmp_path, REPO, "main") == replace(REV, git_sha=git("rev-parse", "main"))
    assert snapshot() == before


def test_first_job_retrieves_seeded_decisions(tmp_path, store, record):
    seed_project(store, record, approve(record), TRUSTED)
    index = tmp_path / "index.db"
    rebuild_index(index, store=store)
    context = select_knowledge(
        "build", query=QUERY, text="members vote monthly", index_path=index,
        store=store, registry=REGISTRY, trusted_revisions={REPO: REV.git_sha},
    )
    assert context.fallback is None
    assert any("Members vote monthly." in fact.snippet for fact in context.facts)
