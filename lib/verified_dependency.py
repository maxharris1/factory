import hashlib
import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from math import isfinite
from typing import Literal, TypeGuard, get_args

from lib.feeder_gates import GateLines, Ref, RefStatus, Wait, blocker_waits
from lib.redact import redact

DependencyMode = Literal["merged", "verified-review-head"]
ReasonCode = Literal[
    "mode-not-selected", "unauthorized-mode", "incomplete-policy", "untrusted-state-mapping",
    "provider-unavailable", "incomplete-read", "stale-read", "generic-started-state",
    "state-mapping-mismatch", "state-not-ready-for-review", "pr-inactive", "pr-mismatch",
    "invalid-sha", "moved-head", "moved-base", "missing-approval", "self-review",
    "changes-requested", "stale-evidence", "missing-required-check", "incomplete-check",
    "skipped-required-check", "unsuccessful-required-check", "unapproved-contract-artifact",
    "contract-digest-mismatch",
]
REASON_CODES = frozenset(get_args(ReasonCode))
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_SHA256_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def is_full_sha(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _FULL_SHA.fullmatch(value) is not None


def is_sha256_digest(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _SHA256_DIGEST.fullmatch(value) is not None


@dataclass(frozen=True)
class ReadEnvelope:
    available: bool = True
    complete: bool = True
    read_at: float | None = None
    error: str | None = None


@dataclass(frozen=True)
class TrustedReviewStateMapping:
    project_id: str
    state_id: str
    state_name: str = "Ready for Review"
    team_id: str | None = None
    trusted: bool = True


@dataclass(frozen=True)
class TrackerStateSnapshot:
    project_id: str
    team_id: str | None
    state_id: str
    state_name: str
    state_type: str
    read: ReadEnvelope


@dataclass(frozen=True)
class PullRequestSnapshot:
    repo: str
    number: int
    state: str
    is_draft: bool
    base_ref: str
    base_sha: str | None
    head_sha: str | None
    updated_at: float | None
    read: ReadEnvelope
    author: str | None = None
    writers: frozenset[str] = frozenset()
    writer_families: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ReviewRecord:
    reviewer: str
    state: str
    head_sha: str | None
    base_sha: str | None
    submitted_at: float | None
    reviewer_family: str | None = None
    trusted: bool = False


@dataclass(frozen=True)
class ReviewsSnapshot:
    reviews: tuple[ReviewRecord, ...]
    read: ReadEnvelope


@dataclass(frozen=True)
class CheckSnapshot:
    name: str
    status: str
    conclusion: str | None
    head_sha: str | None
    base_sha: str | None


@dataclass(frozen=True)
class ChecksSnapshot:
    checks: tuple[CheckSnapshot, ...]
    read: ReadEnvelope


@dataclass(frozen=True)
class ContractArtifactSnapshot:
    artifact_id: str
    approved: bool
    approved_digest: str | None
    content: bytes | None
    head_sha: str | None
    base_sha: str | None
    read: ReadEnvelope


@dataclass(frozen=True)
class VerifiedDependencyEvidence:
    tracker: TrackerStateSnapshot | None = None
    pull_request: PullRequestSnapshot | None = None
    reviews: ReviewsSnapshot | None = None
    checks: ChecksSnapshot | None = None
    contract_artifact: ContractArtifactSnapshot | None = None


@dataclass(frozen=True)
class VerifiedDependencyPolicy:
    dependency: Ref
    mode: DependencyMode = "merged"
    authorized: bool = False
    state_mapping: TrustedReviewStateMapping | None = None
    expected_pr_repo: str | None = None
    expected_pr_number: int | None = None
    expected_base_ref: str | None = None
    expected_source_sha: str | None = None
    expected_base_sha: str | None = None
    max_read_age_seconds: float = 300.0
    required_checks: tuple[str, ...] = ()
    expected_artifact_id: str | None = None


@dataclass(frozen=True)
class VerifiedDependencyResult:
    satisfied: bool
    mode: DependencyMode
    reason_code: ReasonCode | None = None
    private_reason: str | None = None
    source_sha: str | None = None
    base_sha: str | None = None
    pr_number: int | None = None
    artifact_digest: str | None = None
    verified_policy: VerifiedDependencyPolicy | None = field(default=None, repr=False)


def _reject(policy: VerifiedDependencyPolicy, code: ReasonCode, detail: str) -> VerifiedDependencyResult:
    assert code in REASON_CODES
    return VerifiedDependencyResult(False, policy.mode, code, redact(detail))


def _read_problem(
    read: ReadEnvelope, now: float, max_age: float, label: str, *, updated_at: float | None = None
) -> tuple[ReasonCode, str] | None:
    if read.available is not True:
        return "provider-unavailable", f"{label} unavailable"
    if read.complete is not True or read.error is not None:
        return "incomplete-read", f"Incomplete {label} read"
    if read.read_at is None or not 0 <= now - read.read_at <= max_age:
        return "stale-read", f"Cannot confirm a fresh {label} read"
    if updated_at is not None and (not isfinite(updated_at) or updated_at > read.read_at):
        return "stale-read", f"{label} read does not cover the latest update"
    return None


def verify_review_target(
    policy: VerifiedDependencyPolicy,
    tracker: TrackerStateSnapshot | None,
    pull_request: PullRequestSnapshot | None,
    *,
    now: float,
) -> VerifiedDependencyResult:
    if policy.mode != "verified-review-head":
        return _reject(policy, "mode-not-selected", "Dependency requires completion")
    if policy.authorized is not True:
        return _reject(policy, "unauthorized-mode", "Review handoff lacks authorization")
    repo = policy.expected_pr_repo or ""
    max_age = policy.max_read_age_seconds
    if (
        not repo.strip()
        or type(policy.expected_pr_number) is not int
        or policy.expected_pr_number < 1
        or not (policy.expected_base_ref or "").strip()
        or not isfinite(max_age) or max_age < 0
    ):
        return _reject(policy, "incomplete-policy", "Missing PR target or invalid read age limit")

    mapping = policy.state_mapping
    if (
        mapping is None
        or mapping.trusted is not True
        or not all(value and value.strip() for value in (mapping.project_id, mapping.state_id, mapping.state_name))
        or (mapping.team_id is not None and not mapping.team_id.strip())
    ):
        return _reject(policy, "untrusted-state-mapping", "Missing or untrusted review state mapping")

    if tracker is None:
        return _reject(policy, "provider-unavailable", "Missing tracker snapshot")
    if problem := _read_problem(tracker.read, now, max_age, "tracker"):
        return _reject(policy, *problem)
    if (
        tracker.state_id != mapping.state_id
        or tracker.state_name != mapping.state_name
        or tracker.project_id != mapping.project_id
        or (mapping.team_id is not None and tracker.team_id != mapping.team_id)
    ):
        if tracker.state_type == "started" and tracker.state_name != mapping.state_name:
            return _reject(policy, "generic-started-state", "Started work has not reached the mapped review state")
        if tracker.state_name == mapping.state_name or tracker.state_id == mapping.state_id:
            return _reject(policy, "state-mapping-mismatch", "Review state identity or scope differs")
        return _reject(policy, "state-not-ready-for-review", "Tracker state is outside review handoff")

    pr = pull_request
    if pr is None:
        return _reject(policy, "provider-unavailable", "Missing PR snapshot")
    if problem := _read_problem(pr.read, now, max_age, "PR", updated_at=pr.updated_at):
        return _reject(policy, *problem)
    if pr.state != "open" or pr.is_draft is not False:
        return _reject(policy, "pr-inactive", "PR must be open and ready for review")
    if (
        pr.repo.lower() != repo.lower()
        or type(pr.number) is not int
        or pr.number != policy.expected_pr_number
        or pr.base_ref != policy.expected_base_ref
    ):
        return _reject(policy, "pr-mismatch", "PR repository, number or base branch differs")

    if not is_full_sha(pr.head_sha) or not is_full_sha(pr.base_sha):
        return _reject(policy, "invalid-sha", "PR head and base require full lowercase commit IDs")
    if policy.expected_source_sha is not None and pr.head_sha != policy.expected_source_sha:
        return _reject(policy, "moved-head", "PR head differs from the expected commit")
    if policy.expected_base_sha is not None and pr.base_sha != policy.expected_base_sha:
        return _reject(policy, "moved-base", "PR base differs from the expected commit")
    return VerifiedDependencyResult(True, policy.mode, source_sha=pr.head_sha, base_sha=pr.base_sha, pr_number=pr.number)


def _check_problem(
    required: tuple[str, ...], checks: tuple[CheckSnapshot, ...], revision: tuple[str | None, str | None]
) -> tuple[ReasonCode, str] | None:
    for name in required:
        named = [check for check in checks if check.name == name]
        current = [check for check in named if (check.head_sha, check.base_sha) == revision]
        if not current:
            if named:
                return "stale-evidence", "Required check does not cover the current head and base"
            return "missing-required-check", "Missing required check"
        if any(check.status != "completed" or check.conclusion is None for check in current):
            return "incomplete-check", "Required check has not completed"
        if any(check.conclusion == "skipped" for check in current):
            return "skipped-required-check", "Required check was skipped"
        if any(check.conclusion != "success" for check in current):
            return "unsuccessful-required-check", "Required check did not succeed"
    return None


_REVIEW_TIE_PRIORITY = {"APPROVED": 0, "DISMISSED": 1, "CHANGES_REQUESTED": 2}


def evaluate_verified_dependency(
    policy: VerifiedDependencyPolicy, evidence: VerifiedDependencyEvidence, *, now: float
) -> VerifiedDependencyResult:
    pr = evidence.pull_request
    target = verify_review_target(policy, evidence.tracker, pr, now=now)
    if not target.satisfied:
        return target
    assert pr is not None
    if policy.expected_source_sha is None or policy.expected_base_sha is None:
        return _reject(policy, "incomplete-policy", "Missing expected head or base commit")

    revision = (target.source_sha, target.base_sha)
    required = policy.required_checks
    if (
        type(required) is not tuple
        or not required
        or not all(isinstance(name, str) and name.strip() for name in required)
        or not (policy.expected_artifact_id or "").strip()
    ):
        return _reject(policy, "incomplete-policy", "Missing required checks or contract artifact identity")

    snapshot = evidence.reviews
    if snapshot is None:
        return _reject(policy, "provider-unavailable", "Missing review snapshot")
    if problem := _read_problem(snapshot.read, now, policy.max_read_age_seconds, "review", updated_at=pr.updated_at):
        return _reject(policy, *problem)
    assert snapshot.read.read_at is not None

    families = {family.strip().casefold() for family in pr.writer_families}
    contributors = {login.strip().casefold() for login in (*pr.writers, pr.author or "")}
    if "" in contributors or not families or "" in families:
        return _reject(policy, "incomplete-read", "Missing PR author or writer identity")

    latest: dict[str, tuple[float, int]] = {}
    for review in snapshot.reviews:
        login = review.reviewer.strip().casefold()
        if not login or review.submitted_at is None or not isfinite(review.submitted_at):
            return _reject(policy, "incomplete-read", "Missing reviewer or invalid submission time")
        if review.state != "COMMENTED" and review.state not in _REVIEW_TIE_PRIORITY:
            return _reject(policy, "incomplete-read", "Unrecognized review state")
        if review.submitted_at > snapshot.read.read_at:
            return _reject(policy, "stale-read", "Review was submitted after the snapshot was read")
        if review.state in _REVIEW_TIE_PRIORITY:
            key = (review.submitted_at, _REVIEW_TIE_PRIORITY[review.state])
            if login not in latest or key > latest[login]:
                latest[login] = key

    blocking: set[str] = set()
    decisions = (review for review in snapshot.reviews if review.state in _REVIEW_TIE_PRIORITY)
    for review in sorted(decisions, key=lambda item: (item.submitted_at, _REVIEW_TIE_PRIORITY[item.state])):
        login = review.reviewer.strip().casefold()
        if review.state == "CHANGES_REQUESTED":
            blocking.add(login)
        elif review.trusted is True and (review.head_sha, review.base_sha) == revision:
            blocking.discard(login)
    if blocking:
        return _reject(policy, "changes-requested", "An active review requests changes")

    stale = self_review = False
    for review in snapshot.reviews:
        if review.state != "APPROVED" or review.trusted is not True:
            continue
        login = review.reviewer.strip().casefold()
        if latest[login] != (review.submitted_at, _REVIEW_TIE_PRIORITY["APPROVED"]):
            continue
        if (review.head_sha, review.base_sha) != revision:
            stale = True
            continue
        family = (review.reviewer_family or "").strip().casefold()
        if login in contributors or not family or family in families:
            self_review = True
            continue
        break
    else:
        if self_review:
            return _reject(policy, "self-review", "Approval lacks an independent reviewer")
        if stale:
            return _reject(policy, "stale-evidence", "Approval does not cover the current head and base")
        return _reject(policy, "missing-approval", "Missing trusted approval")

    checks = evidence.checks
    if checks is None:
        return _reject(policy, "provider-unavailable", "Missing check snapshot")
    if problem := _read_problem(checks.read, now, policy.max_read_age_seconds, "check", updated_at=pr.updated_at):
        return _reject(policy, *problem)
    if problem := _check_problem(required, checks.checks, revision):
        return _reject(policy, *problem)

    artifact = evidence.contract_artifact
    if artifact is None:
        return _reject(policy, "provider-unavailable", "Missing contract artifact snapshot")
    if problem := _read_problem(
        artifact.read, now, policy.max_read_age_seconds, "contract artifact", updated_at=pr.updated_at
    ):
        return _reject(policy, *problem)
    approved_digest = artifact.approved_digest
    if (
        artifact.artifact_id != policy.expected_artifact_id
        or artifact.approved is not True
        or approved_digest is None
    ):
        return _reject(policy, "unapproved-contract-artifact", "Contract artifact is not the approved one")
    if (artifact.head_sha, artifact.base_sha) != revision:
        return _reject(policy, "stale-evidence", "Contract artifact does not cover the current head and base")
    content = artifact.content
    if type(content) is not bytes or not is_sha256_digest(approved_digest):
        return _reject(policy, "contract-digest-mismatch", "Missing contract content or malformed approved digest")
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    if not hmac.compare_digest(digest, approved_digest):
        return _reject(policy, "contract-digest-mismatch", "Contract content differs from the approved digest")
    return replace(target, artifact_digest=digest, verified_policy=policy)


def evaluate_blocker_waits(
    gated: Mapping[Ref, GateLines],
    statuses: Mapping[Ref, RefStatus],
    policies: Mapping[tuple[Ref, Ref], VerifiedDependencyPolicy],
    evidence: Mapping[tuple[Ref, Ref], VerifiedDependencyEvidence],
    *,
    now: float,
) -> tuple[dict[Ref, Wait], dict[tuple[Ref, Ref], VerifiedDependencyResult]]:
    results: dict[tuple[Ref, Ref], VerifiedDependencyResult] = {}
    for pair, policy in policies.items():
        consumer, blocker = pair
        if consumer not in gated or blocker not in gated[consumer].blocked_by:
            continue
        if policy.dependency != blocker:
            results[pair] = _reject(policy, "incomplete-policy", "Policy names a different dependency")
            continue
        results[pair] = evaluate_verified_dependency(
            policy, evidence.get(pair, VerifiedDependencyEvidence()), now=now
        )
    return blocker_waits(gated, statuses, verified_review_heads=results), results
