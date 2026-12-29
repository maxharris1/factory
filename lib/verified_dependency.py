import re
from dataclasses import dataclass
from math import isfinite
from typing import Literal, get_args

from lib.feeder_gates import Ref
from lib.redact import redact

DependencyMode = Literal["merged", "verified-review-head"]
ReasonCode = Literal[
    "mode-not-selected", "unauthorized-mode", "incomplete-policy", "untrusted-state-mapping",
    "provider-unavailable", "incomplete-read", "stale-read", "generic-started-state",
    "state-mapping-mismatch", "state-not-ready-for-review", "pr-inactive", "pr-mismatch",
    "invalid-sha", "moved-head", "moved-base",
]
REASON_CODES = frozenset(get_args(ReasonCode))
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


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


@dataclass(frozen=True)
class VerifiedDependencyResult:
    satisfied: bool
    mode: DependencyMode
    reason_code: ReasonCode | None = None
    private_reason: str | None = None
    source_sha: str | None = None
    base_sha: str | None = None
    pr_number: int | None = None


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

    if not _FULL_SHA.fullmatch(pr.head_sha or "") or not _FULL_SHA.fullmatch(pr.base_sha or ""):
        return _reject(policy, "invalid-sha", "PR head and base require full lowercase commit IDs")
    if policy.expected_source_sha is not None and pr.head_sha != policy.expected_source_sha:
        return _reject(policy, "moved-head", "PR head differs from the expected commit")
    if policy.expected_base_sha is not None and pr.base_sha != policy.expected_base_sha:
        return _reject(policy, "moved-base", "PR base differs from the expected commit")
    return VerifiedDependencyResult(True, policy.mode, source_sha=pr.head_sha, base_sha=pr.base_sha, pr_number=pr.number)
