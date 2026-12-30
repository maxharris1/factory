import ast
import copy
import hashlib
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest

from lib import verified_dependency
from lib.feeder_gates import GateLines, Progress, Ref, RefStatus, Wait, blocker_waits
from lib.verified_dependency import (
    REASON_CODES,
    CheckSnapshot,
    ChecksSnapshot,
    ContractArtifactSnapshot,
    PullRequestSnapshot,
    ReadEnvelope,
    ReasonCode,
    ReviewRecord,
    ReviewsSnapshot,
    TrackerStateSnapshot,
    TrustedReviewStateMapping,
    VerifiedDependencyEvidence,
    VerifiedDependencyPolicy,
    VerifiedDependencyResult,
    evaluate_blocker_waits,
    evaluate_verified_dependency,
    verify_review_target,
)

NOW = 1000.0
READ = ReadEnvelope(read_at=NOW - 10)
MAPPING = TrustedReviewStateMapping("project", "review", team_id="team")
TRACKER = TrackerStateSnapshot("project", "team", "review", "Ready for Review", "started", READ)
PR = PullRequestSnapshot("Org/Repo", 42, "open", False, "main", "b" * 40, "a" * 40, NOW - 20, READ)
POLICY = VerifiedDependencyPolicy(
    dependency=Ref("linear", "org/repo", "TEAM-7"),
    mode="verified-review-head",
    authorized=True,
    state_mapping=MAPPING,
    expected_pr_repo="org/repo",
    expected_pr_number=42,
    expected_base_ref="main",
    expected_source_sha="a" * 40,
    expected_base_sha="b" * 40,
    required_checks=("ci", "lint"),
    expected_artifact_id="contract-1",
)


def test_ac1_accepts_exact_mapping_active_pr_full_shas():
    assert verify_review_target(POLICY, TRACKER, PR, now=NOW) == VerifiedDependencyResult(
        True, "verified-review-head", source_sha="a" * 40, base_sha="b" * 40, pr_number=42
    )


def test_ac1_default_policy_keeps_merged_requirement():
    policy = VerifiedDependencyPolicy(POLICY.dependency)
    assert policy.mode == "merged" and not policy.authorized
    result = verify_review_target(policy, TRACKER, PR, now=NOW)
    assert not result.satisfied and result.reason_code == "mode-not-selected"


def test_ac1_accepts_pinned_target_at_age_limit_without_team_constraint():
    policy = replace(
        POLICY,
        state_mapping=replace(MAPPING, team_id=None),
        max_read_age_seconds=10,
        expected_source_sha=PR.head_sha,
        expected_base_sha=PR.base_sha,
    )
    assert verify_review_target(policy, TRACKER, replace(PR, updated_at=READ.read_at), now=NOW).satisfied


REJECTIONS = [
    ("mode-not-selected", replace(POLICY, mode="merged"), TRACKER, PR),
    ("unauthorized-mode", replace(POLICY, authorized=False), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_repo=" "), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_number=None), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_number=0), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, expected_pr_number=True), TRACKER, replace(PR, number=1)),
    ("incomplete-policy", replace(POLICY, expected_base_ref=None), TRACKER, PR),
    ("incomplete-policy", replace(POLICY, max_read_age_seconds=float("inf")), TRACKER, PR),
    ("untrusted-state-mapping", replace(POLICY, state_mapping=None), TRACKER, PR),
    ("generic-started-state", POLICY, replace(TRACKER, state_name="In Progress", state_id="working"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, state_id="other"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, project_id="other"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, team_id="other"), PR),
    ("state-mapping-mismatch", POLICY, replace(TRACKER, state_name="Review", state_type="unstarted"), PR),
    ("state-not-ready-for-review", POLICY, replace(TRACKER, state_id="end", state_name="Done", state_type="completed"), PR),
    ("provider-unavailable", POLICY, None, PR),
    ("provider-unavailable", POLICY, TRACKER, None),
    ("stale-read", POLICY, TRACKER, replace(PR, updated_at=NOW)),
    ("stale-read", POLICY, TRACKER, replace(PR, updated_at=float("nan"))),
    ("pr-inactive", POLICY, TRACKER, replace(PR, state="closed")),
    ("pr-inactive", POLICY, TRACKER, replace(PR, state="merged")),
    ("pr-inactive", POLICY, TRACKER, replace(PR, is_draft=True)),
    ("pr-mismatch", POLICY, TRACKER, replace(PR, repo="org/other")),
    ("pr-mismatch", POLICY, TRACKER, replace(PR, number=43)),
    ("pr-mismatch", replace(POLICY, expected_pr_number=1), TRACKER, replace(PR, number=True)),
    ("pr-mismatch", POLICY, TRACKER, replace(PR, base_ref="Main")),
    ("moved-head", replace(POLICY, expected_source_sha="c" * 40), TRACKER, PR),
    ("moved-base", replace(POLICY, expected_base_sha="c" * 40), TRACKER, PR),
]
for mapping in (
    replace(MAPPING, trusted=False),
    replace(MAPPING, state_id=""),
    replace(MAPPING, project_id=" "),
    replace(MAPPING, state_name=" "),
    replace(MAPPING, team_id=" "),
):
    REJECTIONS.append(("untrusted-state-mapping", replace(POLICY, state_mapping=mapping), TRACKER, PR))

BAD_READS = (
    ("provider-unavailable", replace(READ, available=False)),
    ("incomplete-read", replace(READ, complete=False)),
    ("incomplete-read", replace(READ, error="partial")),
    ("incomplete-read", replace(READ, error="")),
    ("stale-read", ReadEnvelope()),
    ("stale-read", ReadEnvelope(read_at=NOW + 1)),
    ("stale-read", ReadEnvelope(read_at=NOW - 301)),
    ("stale-read", ReadEnvelope(read_at=float("nan"))),
)
for reason, read in BAD_READS:
    REJECTIONS.append((reason, POLICY, replace(TRACKER, read=read), PR))
    REJECTIONS.append((reason, POLICY, TRACKER, replace(PR, read=read, updated_at=None)))

for sha in ("a" * 7, "A" * 40, "a" * 64, "g" * 40, "a" * 40 + "\n", None):
    REJECTIONS.append(("invalid-sha", POLICY, TRACKER, replace(PR, head_sha=sha)))
    REJECTIONS.append(("invalid-sha", POLICY, TRACKER, replace(PR, base_sha=sha)))


@pytest.mark.parametrize("reason,policy,tracker,pr", REJECTIONS)
def test_ac1_rejects(reason, policy, tracker, pr):
    result = verify_review_target(policy, tracker, pr, now=NOW)
    assert not result.satisfied and result.reason_code == reason
    assert result.private_reason
    assert result.source_sha is result.base_sha is result.pr_number is None


def test_ac1_private_reason_is_redacted():
    error = "provider detail ghp_" + "x" * 36 + " https://example.org/path reader@example.org"
    tracker = replace(TRACKER, read=replace(READ, error=error))
    result = verify_review_target(POLICY, tracker, PR, now=NOW)
    assert result.reason_code == "incomplete-read"
    assert result.private_reason and all(word not in result.private_reason for word in error.split())


def test_ac1_reason_codes_closed():
    assert REASON_CODES == frozenset(get_args(ReasonCode)) == {
        row[0] for row in REJECTIONS + REVIEW_REJECTIONS + EVIDENCE_REJECTIONS
    }


def test_ac1_module_is_pure():
    tree = ast.parse(Path(verified_dependency.__file__).read_text())
    imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imports.update(node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))
    assert imports <= {
        "__future__", "collections.abc", "re", "dataclasses", "hashlib", "hmac", "math", "typing", "lib.feeder_gates", "lib.redact",
    }


MOVED = "c" * 40
REVIEW_PR = replace(PR, author="author", writers=frozenset({"writer"}), writer_families=frozenset({"build-family"}))
APPROVAL = ReviewRecord("reviewer", "APPROVED", PR.head_sha, PR.base_sha, NOW - 15, "review-family", trusted=True)
BLOCK = replace(APPROVAL, state="CHANGES_REQUESTED", reviewer="other", submitted_at=NOW - 30)
DISMISSAL = replace(BLOCK, state="DISMISSED", submitted_at=NOW - 12)
CI = CheckSnapshot("ci", "completed", "success", PR.head_sha, PR.base_sha)
LINT = replace(CI, name="lint")
CHECKS = ChecksSnapshot((CI, LINT), READ)
CONTENT = b"contract v1\n"
DIGEST = "sha256:" + hashlib.sha256(CONTENT).hexdigest()
ARTIFACT = ContractArtifactSnapshot("contract-1", True, DIGEST, CONTENT, PR.head_sha, PR.base_sha, READ)


def evidence(*reviews, pr=REVIEW_PR, read=READ, checks=CHECKS, artifact=ARTIFACT):
    return VerifiedDependencyEvidence(TRACKER, pr, ReviewsSnapshot(reviews, read), checks, artifact)


def with_checks(*checks):
    return evidence(APPROVAL, checks=ChecksSnapshot(checks, READ))


def with_artifact(**changes):
    return evidence(APPROVAL, artifact=replace(ARTIFACT, **changes))


@pytest.mark.parametrize("reviews", [
    (APPROVAL,),
    (APPROVAL, replace(BLOCK, reviewer="Reviewer")),
    (BLOCK, DISMISSAL, APPROVAL),
    (APPROVAL, BLOCK, replace(DISMISSAL, state="APPROVED")),
    (APPROVAL, BLOCK, replace(DISMISSAL, trusted=False, submitted_at=NOW - 20), DISMISSAL),
    (replace(APPROVAL, reviewer="author"), APPROVAL),
    (APPROVAL, replace(DISMISSAL, reviewer="reviewer", state="COMMENTED")),
])
def test_ac2_accepts_independent_trusted_approval_at_current_revision(reviews):
    result = evaluate_verified_dependency(POLICY, evidence(*reviews), now=NOW)
    target = verify_review_target(POLICY, TRACKER, REVIEW_PR, now=NOW)
    assert result.satisfied and result == replace(target, artifact_digest=DIGEST, verified_policy=POLICY)


@pytest.mark.parametrize("snapshot", [
    evidence(APPROVAL),
    with_checks(replace(CI, conclusion="failure", head_sha="c" * 40), CI, LINT),
    with_checks(CI, LINT, replace(CI, name="optional", conclusion="failure")),
    evidence(
        APPROVAL,
        checks=replace(CHECKS, read=ReadEnvelope(read_at=NOW - 300)),
        artifact=replace(ARTIFACT, read=ReadEnvelope(read_at=NOW - 300)),
        pr=replace(REVIEW_PR, updated_at=NOW - 300),
    ),
])
def test_ac2_accepts_independent_approval_success_checks_and_approved_digest(snapshot):
    assert evaluate_verified_dependency(POLICY, snapshot, now=NOW) == VerifiedDependencyResult(
        True,
        "verified-review-head",
        source_sha="a" * 40,
        base_sha="b" * 40,
        pr_number=42,
        artifact_digest=DIGEST,
        verified_policy=POLICY,
    )


@pytest.mark.parametrize("changes", [
    *({"required_checks": names} for names in ((), ("",), ("ci", " "), "ci")),
    *({"expected_artifact_id": artifact_id} for artifact_id in (None, " ")),
])
def test_ac2_rejects_incomplete_evidence_policy(changes):
    result = evaluate_verified_dependency(replace(POLICY, **changes), evidence(APPROVAL), now=NOW)
    assert not result.satisfied and result.reason_code == "incomplete-policy"
    assert result.private_reason and result.artifact_digest is None


@pytest.mark.parametrize("policy,tracker,reason", [
    (VerifiedDependencyPolicy(POLICY.dependency), TRACKER, "mode-not-selected"),
    (replace(POLICY, authorized=False), TRACKER, "unauthorized-mode"),
    (POLICY, replace(TRACKER, state_name="In Progress", state_id="working"), "generic-started-state"),
])
def test_ac2_calls_verify_review_target(policy, tracker, reason):
    result = evaluate_verified_dependency(policy, replace(evidence(APPROVAL), tracker=tracker), now=NOW)
    assert result == verify_review_target(policy, tracker, REVIEW_PR, now=NOW)
    assert not result.satisfied and result.reason_code == reason


TIED_BLOCK = replace(BLOCK, reviewer="REVIEWER", submitted_at=APPROVAL.submitted_at)


@pytest.mark.parametrize("submitted_at", [989.0, 990.0])
def test_ac2_approval_through_read_time_clears_changes(submitted_at):
    approval = replace(APPROVAL, submitted_at=submitted_at)
    assert evaluate_verified_dependency(POLICY, evidence(TIED_BLOCK, approval), now=NOW).satisfied


@pytest.mark.parametrize("submitted_at", [991.0, 1001.0])
@pytest.mark.parametrize("prior,decision", [
    ((), APPROVAL),
    ((TIED_BLOCK,), APPROVAL),
    ((APPROVAL, BLOCK), DISMISSAL),
])
def test_ac2_rejects_decision_after_read_time(prior, decision, submitted_at):
    snapshot = evidence(*prior, replace(decision, submitted_at=submitted_at))
    result = evaluate_verified_dependency(POLICY, snapshot, now=NOW)
    assert not result.satisfied and result.reason_code == "stale-read"
    assert result.private_reason


REVIEW_REJECTIONS = [
    ("self-review", evidence(replace(APPROVAL, reviewer="author"))),
    ("self-review", evidence(replace(APPROVAL, reviewer="Author"))),
    ("self-review", evidence(replace(APPROVAL, reviewer="WRITER"))),
    ("self-review", evidence(replace(APPROVAL, reviewer_family="Build-Family"))),
    ("self-review", evidence(replace(APPROVAL, reviewer_family=None))),
    ("self-review", evidence(replace(APPROVAL, reviewer_family=" "))),
    ("changes-requested", evidence(APPROVAL, BLOCK)),
    ("changes-requested", evidence(APPROVAL, replace(BLOCK, head_sha="c" * 40))),
    ("changes-requested", evidence(APPROVAL, replace(BLOCK, trusted=False))),
    ("changes-requested", evidence(APPROVAL, BLOCK, replace(DISMISSAL, state="COMMENTED"))),
    *(
        ("changes-requested", evidence(APPROVAL, BLOCK, replace(DISMISSAL, **changes)))
        for changes in (
            {"trusted": False},
            {"head_sha": MOVED},
            {"base_sha": MOVED},
            {"state": "APPROVED", "trusted": False},
            {"state": "APPROVED", "head_sha": MOVED},
            {"state": "APPROVED", "base_sha": MOVED},
        )
    ),
    ("changes-requested", evidence(replace(DISMISSAL, trusted=False), BLOCK, APPROVAL)),
    ("changes-requested", evidence(replace(TIED_BLOCK, submitted_at=NOW - 11), APPROVAL)),
    ("changes-requested", evidence(APPROVAL, TIED_BLOCK)),
    ("changes-requested", evidence(TIED_BLOCK, APPROVAL)),
    ("stale-evidence", evidence(replace(APPROVAL, head_sha="c" * 40))),
    ("stale-evidence", evidence(replace(APPROVAL, base_sha="c" * 40))),
    ("stale-evidence", evidence(replace(APPROVAL, base_sha=None))),
    ("missing-approval", evidence()),
    ("missing-approval", evidence(ReviewRecord("other", "APPROVED", PR.head_sha, PR.base_sha, NOW - 15, "fam"))),
    ("missing-approval", evidence(replace(APPROVAL, trusted=1))),
    ("missing-approval", evidence(replace(APPROVAL, state="COMMENTED"))),
    ("missing-approval", evidence(APPROVAL, replace(DISMISSAL, reviewer="reviewer"))),
    ("provider-unavailable", VerifiedDependencyEvidence(TRACKER, REVIEW_PR)),
    ("incomplete-read", evidence(APPROVAL, replace(BLOCK, state="changes_requested", submitted_at=988.0))),
    ("incomplete-read", evidence(APPROVAL, replace(BLOCK, state="", submitted_at=988.0))),
    ("incomplete-read", evidence(APPROVAL, replace(BLOCK, state="REQUEST_CHANGES", submitted_at=988.0))),
    ("incomplete-read", evidence(APPROVAL, replace(BLOCK, state="dismissed", submitted_at=988.0))),
    ("incomplete-read", evidence(replace(APPROVAL, state="approved"))),
    ("incomplete-read", evidence(APPROVAL, pr=replace(REVIEW_PR, author=None))),
    ("incomplete-read", evidence(APPROVAL, pr=replace(REVIEW_PR, author=" "))),
    ("incomplete-read", evidence(APPROVAL, pr=replace(REVIEW_PR, writer_families=frozenset()))),
    ("incomplete-read", evidence(APPROVAL, pr=replace(REVIEW_PR, writer_families=frozenset({" "})))),
    ("incomplete-read", evidence(replace(APPROVAL, submitted_at=None))),
    ("incomplete-read", evidence(APPROVAL, replace(BLOCK, submitted_at=float("nan")))),
    ("incomplete-read", evidence(replace(APPROVAL, reviewer=" "))),
    ("stale-read", evidence(APPROVAL, read=ReadEnvelope(read_at=NOW - 21))),
    *((reason, evidence(APPROVAL, read=read, pr=replace(REVIEW_PR, updated_at=None))) for reason, read in BAD_READS),
]

EVIDENCE_REJECTIONS = [
    ("missing-required-check", with_checks(CI)),
    ("missing-required-check", with_checks(replace(CI, name="CI"), LINT)),
    ("incomplete-check", with_checks(replace(CI, status="in_progress", conclusion=None), LINT)),
    ("incomplete-check", with_checks(replace(CI, status="in_progress"), LINT)),
    ("incomplete-check", with_checks(CI, replace(LINT, conclusion=None))),
    ("skipped-required-check", with_checks(replace(CI, conclusion="skipped"), LINT)),
    ("skipped-required-check", with_checks(replace(CI, conclusion="skipped"), CI, LINT)),
    *(
        ("unsuccessful-required-check", with_checks(CI, replace(LINT, conclusion=conclusion)))
        for conclusion in ("neutral", "failure", "SUCCESS")
    ),
    ("unsuccessful-required-check", with_checks(replace(CI, conclusion="failure"), CI, LINT)),
    ("stale-evidence", with_checks(replace(CI, head_sha=MOVED), LINT)),
    ("stale-evidence", with_checks(replace(CI, base_sha=MOVED), LINT)),
    ("unapproved-contract-artifact", with_artifact(artifact_id="contract-2")),
    ("unapproved-contract-artifact", with_artifact(approved=False)),
    ("unapproved-contract-artifact", with_artifact(approved=1)),
    ("unapproved-contract-artifact", with_artifact(approved_digest=None)),
    ("stale-evidence", with_artifact(head_sha=MOVED)),
    ("stale-evidence", with_artifact(base_sha=MOVED)),
    ("contract-digest-mismatch", with_artifact(content=CONTENT + b" ")),
    ("contract-digest-mismatch", with_artifact(content=None)),
    ("contract-digest-mismatch", with_artifact(content=CONTENT.decode())),
    *(
        ("contract-digest-mismatch", with_artifact(approved_digest=digest))
        for digest in ("sha256:" + DIGEST[7:].upper(), DIGEST[7:], DIGEST[:-1], DIGEST[:-1] + "é")
    ),
    ("provider-unavailable", evidence(APPROVAL, checks=None)),
    ("provider-unavailable", evidence(APPROVAL, artifact=None)),
    ("stale-read", evidence(APPROVAL, checks=replace(CHECKS, read=ReadEnvelope(read_at=NOW - 21)))),
    ("stale-read", evidence(APPROVAL, artifact=replace(ARTIFACT, read=ReadEnvelope(read_at=NOW - 21)))),
    ("stale-evidence", evidence(
        replace(APPROVAL, head_sha=MOVED), checks=ChecksSnapshot((replace(CI, conclusion="failure"), LINT), READ),
    )),
    ("unsuccessful-required-check", evidence(
        APPROVAL,
        checks=ChecksSnapshot((replace(CI, conclusion="failure"), LINT), READ),
        artifact=replace(ARTIFACT, approved=False),
    )),
]
for reason, read in BAD_READS:
    pr = replace(REVIEW_PR, updated_at=None)
    EVIDENCE_REJECTIONS.append((reason, evidence(APPROVAL, pr=pr, checks=replace(CHECKS, read=read))))
    EVIDENCE_REJECTIONS.append((reason, evidence(APPROVAL, pr=pr, artifact=replace(ARTIFACT, read=read))))


@pytest.mark.parametrize("reason,snapshot", REVIEW_REJECTIONS + EVIDENCE_REJECTIONS)
def test_ac2_rejects(reason, snapshot):
    result = evaluate_verified_dependency(POLICY, snapshot, now=NOW)
    assert not result.satisfied and result.reason_code == reason
    assert result.private_reason
    assert result.source_sha is result.base_sha is result.pr_number is result.artifact_digest is None


def test_ac2_private_reason_is_redacted():
    login = "ghp_" + "x" * 36
    error = f"provider detail {login} https://example.org/path reader@example.org"
    for snapshot in (
        evidence(APPROVAL, read=replace(READ, error=error)),
        evidence(APPROVAL, replace(BLOCK, reviewer=login)),
        evidence(APPROVAL, checks=replace(CHECKS, read=replace(READ, error=error))),
        evidence(APPROVAL, artifact=replace(ARTIFACT, read=replace(READ, error=error))),
    ):
        result = evaluate_verified_dependency(POLICY, snapshot, now=NOW)
        assert result.private_reason and all(word not in result.private_reason for word in error.split())


BLOCKER = POLICY.dependency
FIVE, SIX = Ref("github", "org/repo", "5"), Ref("github", "org/repo", "6")
PAIR = (FIVE, BLOCKER)
GATED = {FIVE: GateLines(blocked_by=frozenset({BLOCKER}))}
OPEN = {BLOCKER: RefStatus(Progress.OPEN)}
GOOD = evidence(APPROVAL)
BOUNDARY_REJECTIONS = [
    *((reason, policy, replace(GOOD, tracker=tracker, pull_request=pr)) for reason, policy, tracker, pr in REJECTIONS),
    *((reason, POLICY, snapshot) for reason, snapshot in REVIEW_REJECTIONS + EVIDENCE_REJECTIONS),
    ("provider-unavailable", POLICY, None),
]


@pytest.mark.parametrize("reason,policy,snapshot", BOUNDARY_REJECTIONS)
def test_ac3_boundary_keeps_default_wait(reason, policy, snapshot):
    items = {} if snapshot is None else {PAIR: snapshot}
    waits, results = evaluate_blocker_waits(GATED, OPEN, {PAIR: policy}, items, now=NOW)
    assert waits == blocker_waits(GATED, OPEN) == {FIVE: Wait("waiting on TEAM-7", None, (BLOCKER,))}
    assert not results[PAIR].satisfied and results[PAIR].reason_code == reason
    assert results[PAIR].private_reason and results[PAIR].private_reason not in waits[FIVE].reason


@pytest.mark.parametrize("field,moved", [("expected_source_sha", "moved-head"), ("expected_base_sha", "moved-base")])
def test_ac3_pinned_shas_required(field, moved):
    unpinned = replace(POLICY, **{field: None})
    assert verify_review_target(unpinned, TRACKER, REVIEW_PR, now=NOW).satisfied
    assert evaluate_verified_dependency(unpinned, GOOD, now=NOW).reason_code == "incomplete-policy"
    for pin in (getattr(POLICY, field)[:7], getattr(POLICY, field).upper(), ""):
        result = evaluate_verified_dependency(replace(POLICY, **{field: pin}), GOOD, now=NOW)
        assert not result.satisfied and result.reason_code == moved


def test_ac3_clears_only_its_own_pair():
    gated = {**GATED, SIX: GATED[FIVE]}
    waits, results = evaluate_blocker_waits(gated, OPEN, {PAIR: POLICY}, {PAIR: GOOD}, now=NOW)
    assert waits == {SIX: Wait("waiting on TEAM-7", None, (BLOCKER,))}
    assert results.keys() == {PAIR} and results[PAIR].satisfied

    policies = {PAIR: POLICY, (SIX, BLOCKER): POLICY}
    waits, results = evaluate_blocker_waits(gated, OPEN, policies, {PAIR: GOOD}, now=NOW)
    assert waits.keys() == {SIX} and results[(SIX, BLOCKER)].reason_code == "provider-unavailable"

    second = Ref("linear", "org/repo", "TEAM-8")
    gated = {FIVE: GateLines(blocked_by=frozenset({BLOCKER, second}))}
    statuses = {**OPEN, second: RefStatus(Progress.OPEN)}
    waits, _ = evaluate_blocker_waits(gated, statuses, {PAIR: POLICY}, {PAIR: GOOD}, now=NOW)
    assert waits == {FIVE: Wait("waiting on TEAM-8", None, (second,))}


@pytest.mark.parametrize("policy,reason", [
    (VerifiedDependencyPolicy(BLOCKER), "mode-not-selected"),
    (replace(POLICY, authorized=False), "unauthorized-mode"),
    (replace(POLICY, dependency=replace(BLOCKER, key="TEAM-8")), "incomplete-policy"),
])
def test_ac3_default_and_unauthorized_keep_merged_requirement(policy, reason):
    default = blocker_waits(GATED, OPEN)
    waits, results = evaluate_blocker_waits(GATED, OPEN, {PAIR: policy}, {PAIR: GOOD}, now=NOW)
    assert waits == default and results[PAIR].reason_code == reason
    assert blocker_waits(GATED, OPEN, verified_review_heads={}) == default
    done = {BLOCKER: RefStatus(Progress.DONE)}
    assert evaluate_blocker_waits(GATED, done, {PAIR: policy}, {}, now=NOW)[0] == {}


def test_ac3_skips_pairs_that_are_not_edges():
    policies = {(SIX, BLOCKER): POLICY, (FIVE, SIX): replace(POLICY, dependency=SIX)}
    items = dict.fromkeys(policies, GOOD)
    assert evaluate_blocker_waits(GATED, OPEN, policies, items, now=NOW) == (blocker_waits(GATED, OPEN), {})


@pytest.mark.parametrize("statuses", [
    {BLOCKER: RefStatus(Progress.UNFINISHED)}, {BLOCKER: RefStatus(Progress.MISSING)}, {},
])
def test_ac3_only_open_blockers_clear(statuses):
    waits, results = evaluate_blocker_waits(GATED, statuses, {PAIR: POLICY}, {PAIR: GOOD}, now=NOW)
    assert results[PAIR].satisfied
    assert waits == blocker_waits(GATED, statuses) and waits.keys() == {FIVE}


def test_ac3_discovery_result_does_not_clear():
    discovered = verify_review_target(POLICY, TRACKER, REVIEW_PR, now=NOW)
    verified = evaluate_verified_dependency(POLICY, GOOD, now=NOW)
    assert discovered.satisfied and verified.satisfied
    for result in (discovered, replace(verified, mode="merged"), replace(verified, satisfied=False)):
        assert blocker_waits(GATED, OPEN, verified_review_heads={PAIR: result}) == blocker_waits(GATED, OPEN)
    assert blocker_waits(GATED, OPEN, verified_review_heads={PAIR: verified}) == {}


def test_ac3_cleared_edge_breaks_cycle():
    gated = {FIVE: GateLines(blocked_by=frozenset({SIX})), SIX: GateLines(blocked_by=frozenset({FIVE}))}
    statuses = {FIVE: RefStatus(Progress.OPEN), SIX: RefStatus(Progress.OPEN)}
    pair = (FIVE, SIX)
    assert blocker_waits(gated, statuses)[FIVE].attention == "blocker-cycle"
    waits, _ = evaluate_blocker_waits(gated, statuses, {pair: replace(POLICY, dependency=SIX)}, {pair: GOOD}, now=NOW)
    assert waits == {SIX: Wait("waiting on #5", None, (FIVE,))}


def test_ac3_private_reason_redacted_at_boundary():
    login = "ghp_" + "x" * 36
    error = f"provider detail {login} https://example.org/path reader@example.org"
    bad = replace(READ, error=error)
    for snapshot in (
        replace(GOOD, tracker=replace(TRACKER, read=bad)),
        evidence(APPROVAL, pr=replace(REVIEW_PR, read=bad)),
        evidence(APPROVAL, read=bad),
        evidence(APPROVAL, replace(BLOCK, reviewer=login)),
        evidence(APPROVAL, checks=replace(CHECKS, read=bad)),
        evidence(APPROVAL, artifact=replace(ARTIFACT, read=bad)),
    ):
        waits, results = evaluate_blocker_waits(GATED, OPEN, {PAIR: POLICY}, {PAIR: snapshot}, now=NOW)
        assert waits == blocker_waits(GATED, OPEN) and results[PAIR].private_reason
        assert all(word not in results[PAIR].private_reason + waits[FIVE].reason for word in error.split())


def test_ac3_evaluation_has_no_side_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("evaluation must stay offline")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
        monkeypatch.setattr(owner, name, forbidden)
    inputs = (dict(GATED), dict(OPEN), {PAIR: POLICY}, {PAIR: GOOD})
    before = copy.deepcopy(inputs)
    assert evaluate_blocker_waits(*inputs, now=NOW)[0] == {}
    assert inputs == before


def test_ac3_not_wired_live():
    root = Path(verified_dependency.__file__).parents[1]
    files = [*(root / "lib").rglob("*.py"), *(path for path in (root / "bin").rglob("*") if path.is_file())]
    texts = {path.relative_to(root).as_posix(): path.read_text(errors="ignore") for path in files}

    def mentions(*names):
        return {path for path, text in texts.items() if any(name in text for name in names)}

    evaluators = ("evaluate_blocker_waits", "evaluate_verified_dependency", "verify_review_target")
    assert mentions("verified_review_heads", *evaluators) == {
        "lib/correction_gate.py", "lib/dispatch/holds.py", "lib/feeder/runner.py", "lib/feeder_gates.py",
        "lib/release_coordination.py", "lib/verified_dependency.py",
    }
    assert mentions("verified_dependency") == {
        "lib/correction_gate.py",
        "lib/correction_input.py",
        "lib/dispatch/holds.py",
        "lib/feeder/runner.py",
        "lib/feeder_gates.py",
        "lib/queue.py",
        "lib/release_coordination.py",
        "lib/verified_dependency.py",
    }
    assert mentions("factory_review_evidence") == {"lib/queue.py"}
    assert mentions("VerifiedPins") == {"lib/dispatch/holds.py", "lib/feeder/runner.py"}
    assert mentions("verified_pins=") == set()
