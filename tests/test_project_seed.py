from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from lib import knowledge_store, state_backup
from lib.commands.db import check_db_invariants
from lib.commands.knowledge import (
    KnowledgeCommandError,
    build_scoped_query,
    challenge_knowledge,
    supersede_knowledge,
)
from lib.dispatch.schema import StateSchema
from lib.knowledge_claims import ClaimAuthority, ClaimResolutionQuery, ClaimScope, ClaimState, DuplicateClaimError
from lib.knowledge_retrieval import RetrievalRequest, rebuild_index, retrieve
from lib.orch_yml import OrchConfig, Project
from lib.project_identity import ProjectIdentityRegistry, project_id
from lib.project_manifest import TrustedSettings, validate_manifest
from lib.project_seed import (
    OnboardingApproval,
    OnboardingRecord,
    SeedConflictError,
    SeedError,
    SourceRevision,
    onboarding_digest,
    plan_seed,
    seed_project,
    source_revision_from_checkout,
    validate,
)
from lib.queue import SQLiteJobQueue
from lib.role_context import select_knowledge

PID = project_id("club")
REPO = "acme/books"
REV = SourceRevision(REPO, "main", "a1" * 20)
SIBLING = project_id("club-books")
SIBLING_REV = SourceRevision("acme/books-club", "main", "c" * 40)
REGISTRY = (
    ProjectIdentityRegistry.empty()
    .register_project(PID).bind_repo(PID, REPO, trusted_ref="main")
    .register_project(SIBLING).bind_repo(SIBLING, SIBLING_REV.repo, trusted_ref="main")
    .register_project("other").bind_repo("other", "acme/other", trusted_ref="main")
)
TRUSTED = TrustedSettings(
    registrations=(Project(repo=REPO, factory_ref="main"), Project(repo=SIBLING_REV.repo, factory_ref="main")),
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


def onboarding_record(pid, revision, text):
    result = validate_manifest({
        "version": 1,
        "project": {"id": pid},
        "trusted_ref": "main",
        "repos": [{"repo": revision.repo}],
        "product_source": {"kind": "doc", "location": "vision.md"},
        "tracker": {"kind": "github"},
        "review": {"owners": ["alice"]},
        "verification": {"profile": "none", "journeys": ["vote"]},
    }, TRUSTED)
    assert result.manifest is not None, result.findings
    return OnboardingRecord(1, result.manifest, text, (revision,))


@pytest.fixture
def record():
    return onboarding_record(PID, REV, TEXT)


@pytest.fixture
def sibling():
    return onboarding_record(SIBLING, SIBLING_REV, TEXT.replace("monthly", "weekly").replace("two votes", "five votes"))


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "orch.db"
    with closing(sqlite3.connect(path)) as conn:
        knowledge_store.upgrade(conn)
    return knowledge_store.KnowledgeStore(path)


def approve(record):
    return OnboardingApproval("alice", WHEN, onboarding_digest(record))


def scoped_query(role="operator"):
    config = OrchConfig(
        poll_seconds=60, projects=TRUSTED.registrations, trusted_logins={"alice": frozenset({"grok-bot"})},
    )
    return build_scoped_query(config, caller="alice", role=role, project_id=PID, registry=REGISTRY)


def edit_args(target):
    return {
        "claim_id": target.claim_id,
        "expected_fingerprint": knowledge_store.claim_fingerprint(target),
        "statement": "Members vote quarterly.",
        "reason": "Schedule changed",
        "ref": "decision:42",
        "now": WHEN + timedelta(hours=1),
    }


def vision_constraint(store):
    active = store.read(QUERY, registry=REGISTRY).active
    return next(c for c in active if c.claim_key.startswith("onboarding.constraint.vision."))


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


@pytest.mark.parametrize("action", ["supersede", "challenge"])
def test_repeat_after_correction_skips_superseded_claims(store, record, action):
    first = seed_project(store, record, approve(record), TRUSTED)
    target = vision_constraint(store)
    if action == "supersede":
        edit = supersede_knowledge(scoped_query(), store, **edit_args(target), base_revision=REV.git_sha)
        assert edit.target_state is ClaimState.SUPERSEDED
        expected = edit.record
    else:
        edit = challenge_knowledge(scoped_query(), store, **edit_args(target))
        assert edit.target_state is ClaimState.CONFLICTING
        expected = None
    rows = store.all_claims()
    again = seed_project(store, record, approve(record), TRUSTED)
    assert again.recorded == ()
    assert again.skipped == first.recorded
    assert store.all_claims() == rows
    assert store.read(QUERY, registry=REGISTRY).effective_for(target.claim_key) == expected


@pytest.mark.parametrize("scope", ["project", "bound-repo"])
def test_conflicting_active_claim_raises_before_any_write(store, record, scope):
    key = "onboarding.journey.vote"
    journey = next(c for c in plan_seed(record, approve(record), TRUSTED).approved if c.claim_key == key)
    trusted = TRUSTED
    if scope == "project":
        store.record(journey)
        supersede_knowledge(scoped_query(), store, **edit_args(journey), base_revision=REV.git_sha)
    else:
        registry = REGISTRY.bind_repo(PID, "acme/api", trusted_ref="main")
        trusted = replace(TRUSTED, registry=registry)
        repo_key = registry.resolve_binding("acme/api").repo_key
        store.record(replace(journey, scope=ClaimScope.for_project(PID, repo_key=repo_key), statement="Private vote."))
    rows = store.all_claims()
    revised = replace(record, source_revisions=(replace(REV, git_sha="b" * 40),))
    with pytest.raises(SeedError) as error:
        seed_project(store, revised, approve(revised), trusted)
    assert isinstance(error.value, SeedConflictError)
    assert error.value.findings == (f"active claim conflicts: {key}",)
    assert store.all_claims() == rows


@pytest.fixture
def revised_seed(store, record):
    seed_project(store, record, approve(record), TRUSTED)
    revision = replace(REV, git_sha="b" * 40)
    source = store.read(QUERY, registry=REGISTRY).effective_for("onboarding.source_revision.acme.books")
    args = edit_args(source) | {"statement": f"{REPO} main at {revision.git_sha}"}
    supersede_knowledge(scoped_query(), store, **args, base_revision=REV.git_sha)
    return replace(record, source_revisions=(revision,))


def test_revised_seed_rejects_conflict_between_project_and_bound_repo(store, revised_seed):
    registry = REGISTRY.bind_repo(PID, "acme/api", trusted_ref="main")
    scope = ClaimScope.for_project(PID, repo_key=registry.resolve_binding("acme/api").repo_key)
    key = "onboarding.journey.vote"
    journey = store.read(QUERY, registry=registry).effective_for(key)
    store.record(replace(journey, claim_id="repo-vote", scope=scope, statement="Private vote."))
    rows = store.all_claims()
    with pytest.raises(SeedConflictError) as error:
        seed_project(store, revised_seed, approve(revised_seed), replace(TRUSTED, registry=registry))
    assert error.value.findings == (f"active claim conflicts: {key}",)
    assert store.all_claims() == rows


@pytest.mark.parametrize("case", ["different-statement", "same-statement", "active-peer"])
def test_revised_seed_cannot_reactivate_operator_challenged_claim(store, revised_seed, case):
    target = vision_constraint(store)
    peer = None
    if case == "active-peer":
        peer = replace(target, claim_id="other-vision", revision=replace(target.revision, git_sha="c" * 40))
        assert store.record(peer)
    args = edit_args(target)
    if case == "same-statement":
        args["statement"] = target.statement
    challenge_knowledge(scoped_query(), store, **args)
    assert store.read(QUERY, registry=REGISTRY).effective_for(target.claim_key) == peer
    rows = store.all_claims()
    with pytest.raises(SeedConflictError) as error:
        seed_project(store, revised_seed, approve(revised_seed), TRUSTED)
    assert error.value.findings == (f"active claim conflicts: {target.claim_key}",)
    assert store.all_claims() == rows


def test_revised_seed_preserves_effective_constraint_after_driver_challenge(store, revised_seed):
    target = vision_constraint(store)
    challenge_knowledge(scoped_query("driver"), store, **edit_args(target))
    seed_project(store, revised_seed, approve(revised_seed), TRUSTED)
    assert target in store.read(QUERY, registry=REGISTRY).active


def test_repeat_rejects_same_id_with_different_provenance(store, record):
    approval = approve(record)
    seed_project(store, record, approval, TRUSTED)
    with pytest.raises(DuplicateClaimError):
        seed_project(store, record, replace(approval, approved_at=WHEN + timedelta(days=1)), TRUSTED)


@pytest.mark.parametrize("change", ["amended-record", "later-approval"])
def test_changed_provenance_writes_nothing(store, record, change):
    seed_project(store, record, approve(record), TRUSTED)
    amended = replace(record, record_text=TEXT.replace("Members vote monthly.", "Members vote biweekly."))
    approval = approve(amended)
    if change == "later-approval":
        amended = record
        approval = replace(approve(record), approved_at=WHEN + timedelta(days=1))
    rows = store.all_claims()
    with pytest.raises(DuplicateClaimError):
        seed_project(store, amended, approval, TRUSTED)
    assert store.all_claims() == rows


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


def test_sibling_project_with_similar_name_sees_no_private_data(tmp_path, store, record, sibling):
    seed_project(store, record, approve(record), TRUSTED)
    target = store.read(QUERY, registry=REGISTRY).effective_for("onboarding.journey.vote")
    supersede_knowledge(scoped_query(), store, **edit_args(target), base_revision=REV.git_sha)
    seed_project(store, sibling, approve(sibling), TRUSTED)
    index = tmp_path / "index.db"
    rebuild_index(index, store=store)
    sources = {"index_path": index, "store": store, "registry": REGISTRY}
    revisions = {REPO: REV.git_sha, SIBLING_REV.repo: SIBLING_REV.git_sha}
    for pid, repo, private in (
        (PID, REPO, "Members vote quarterly."),
        (SIBLING, SIBLING_REV.repo, "Members vote weekly."),
    ):
        own = [c for c in store.all_claims() if c.scope.project_id == pid]
        active = {c.claim_id: c.statement for c in own if c.state is ClaimState.ACTIVE}
        for query in (
            ClaimResolutionQuery(project_id=pid, include_global=False),
            ClaimResolutionQuery(requester_repo=repo, include_global=False),
        ):
            result = store.read(query, registry=REGISTRY)
            visible = result.claims(include_superseded=True, include_conflicting=True)
            assert set(visible) == set(own)
            assert {c.claim_id: c.statement for c in result.active} == active
            request = RetrievalRequest(query, "builder", "members vote", 8192, revisions)
            packet = retrieve(request, **sources)
            context = select_knowledge("build", query=query, text=request.text, trusted_revisions=revisions, **sources)
            for facts in (packet.facts, context.facts):
                assert private in {f.snippet for f in facts}
                assert all(active[f.ref_id] == f.snippet for f in facts)


def test_operator_correction_supersedes_only_its_target_and_needs_review(store, record, sibling):
    for item in (record, sibling):
        seed_project(store, item, approve(item), TRUSTED)
    target = vision_constraint(store)
    assert target.authority is ClaimAuthority.APPROVED_INTENT
    before = store.all_claims()
    operator = scoped_query()
    for revision in (None, "b" * 40):
        with pytest.raises(KnowledgeCommandError) as error:
            supersede_knowledge(operator, store, **edit_args(target), base_revision=revision)
        assert error.value.code == "unsupported-policy-change"
        assert store.all_claims() == before

    edit = supersede_knowledge(operator, store, **edit_args(target), base_revision=REV.git_sha)
    assert edit.human_review_required is True
    assert "approved-intent" in edit.protected_reasons
    expected = {c.claim_id: c for c in before}
    expected[target.claim_id] = replace(target, state=ClaimState.SUPERSEDED, superseded_by=edit.record.claim_id)
    expected[edit.record.claim_id] = edit.record
    assert {c.claim_id: c for c in store.all_claims()} == expected
    assert store.read(QUERY, registry=REGISTRY).effective_for(target.claim_key) == edit.record


def test_driver_challenge_of_seeded_constraint_is_non_destructive(store, record):
    seed_project(store, record, approve(record), TRUSTED)
    target = vision_constraint(store)
    edit = challenge_knowledge(scoped_query("driver"), store, **edit_args(target))
    assert edit.target_state is ClaimState.ACTIVE
    assert edit.human_review_required is True
    rows = store.all_claims()
    assert target in rows
    assert seed_project(store, record, approve(record), TRUSTED).recorded == ()
    assert store.all_claims() == rows


@pytest.mark.parametrize("phase", ["pre-seed", "post-seed", "post-correction"])
def test_backup_wipe_restore_repeat_reproduces_seed_set(tmp_path, record, phase):
    db = tmp_path / "state" / "orch.db"
    backup = tmp_path / "backup" / "orch.db"
    queue = SQLiteJobQueue(db, clock=WHEN.timestamp)
    StateSchema(state_path=db, connect=queue.connect).initialize()
    store = knowledge_store.KnowledgeStore(db)

    def fingerprints():
        return {c.claim_id: knowledge_store.claim_fingerprint(c) for c in store.all_claims()}

    if phase == "pre-seed":
        state_backup.backup(db, backup)
    first = seed_project(store, record, approve(record), TRUSTED)
    if phase == "post-correction":
        supersede_knowledge(scoped_query(), store, **edit_args(vision_constraint(store)), base_revision=REV.git_sha)
    expected = fingerprints()
    if phase != "pre-seed":
        state_backup.backup(db, backup)

    db.unlink()
    state_backup.restore(backup, db)
    with closing(sqlite3.connect(db)) as conn:
        assert check_db_invariants(conn) == []
    assert fingerprints() == ({} if phase == "pre-seed" else expected)
    restored = seed_project(store, record, approve(record), TRUSTED)
    assert restored.recorded == (first.recorded if phase == "pre-seed" else ())
    assert fingerprints() == expected
    assert seed_project(store, record, approve(record), TRUSTED).recorded == ()
    assert fingerprints() == expected
    with closing(sqlite3.connect(db)) as conn:
        assert check_db_invariants(conn) == []
