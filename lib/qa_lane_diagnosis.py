"""Join QA lane census to observed milestones and replay bounded recovery advice (#5532).

Pure read-only analysis over frozen `qa_lanes` snapshots, `qa_lane_progress`
records, and recovery replay cases. Performs no retries, delivery, or state
mutation.
"""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from lib.eval_lane_health import (
    OUTCOMES,
    EvalLaneHealthError,
    LaneHealth,
    build as build_census,
    render as render_census,
)
from lib.qa_attribution import Check, LaneChecks, Role, ScenarioResult, attribute_failure
from lib.qa_lane_progress import (
    BRIEF_REFUSED,
    LAUNCH_FAILURE_PHASE,
    POOL_MEMBER,
    STOP_REPLY_CLASSES,
    Attempt,
    HeartbeatRecord,
    LaneProgress,
    LaunchFailureClass,
    Milestone,
    ObserverState,
    ProviderState,
    StartClass,
    StopReply,
    StopReplyClass,
    Upload,
    _parse_heartbeat,
    diagnose,
    last_evidence_at,
    parse_observer_field,
    parse_start_facts,
    parse_stop_reply_fields,
    start_class,
)
from lib.qa_recovery import Action, QaFailure, recommend

_ProgressEntry = tuple[Attempt, dict[Milestone, float], bool | None, ObserverState | None, StopReply | None]
_PoolOutcome = tuple[str, str | None, bool]
_StartFacts = tuple[float | None, dict[str, Upload], ProviderState | None]

STAGES: tuple[str, ...] = (
    "no-runner-response",
    "accepted-without-activity",
    "accepted-without-checkpoint",
    "accepted-observer-unavailable",
    "accepted-observer-unknown",
    "activity-without-checkpoint",
    "checkout-in-progress",
    "checkout-without-boot",
    "boot-refused",
    "boot-without-ready",
    "ready-without-doctor",
    "doctor-failed",
    "doctor-without-checkpoint",
    "checkpoint-without-bundle",
    "handover-complete",
    "unobserved",
)
STALL_STAGES: frozenset[str] = frozenset({
    "no-runner-response",
    "accepted-without-activity",
    "accepted-without-checkpoint",
    "accepted-observer-unavailable",
    "accepted-observer-unknown",
    "activity-without-checkpoint",
    "checkout-in-progress",
    "checkout-without-boot",
    "boot-refused",
    "boot-without-ready",
    "ready-without-doctor",
    "doctor-failed",
    "doctor-without-checkpoint",
    "checkpoint-without-bundle",
})
SILENT_STAGES: frozenset[str] = frozenset({
    "no-runner-response",
    "accepted-without-activity",
    "accepted-without-checkpoint",
    "accepted-observer-unavailable",
    "accepted-observer-unknown",
    "activity-without-checkpoint",
    "checkout-in-progress",
    "checkout-without-boot",
    "boot-refused",
    "boot-without-ready",
    "ready-without-doctor",
    "doctor-failed",
    "doctor-without-checkpoint",
    "unobserved",
})
MEASURED_INTERVALS: tuple[tuple[str, Milestone, Milestone], ...] = (
    ("launch→accept", Milestone.LAUNCH_CALLED, Milestone.RUNNER_ACCEPTED),
    ("accept→activity", Milestone.RUNNER_ACCEPTED, Milestone.FIRST_ACTIVITY),
    ("activity→checkpoint", Milestone.FIRST_ACTIVITY, Milestone.CHECKPOINT),
    ("checkpoint→bundle", Milestone.CHECKPOINT, Milestone.BUNDLE),
)
ALL_INTERVALS: tuple[str, ...] = (
    "launch→accept",
    "accept→activity",
    "activity→checkpoint",
    "checkpoint→bundle",
    "checkout",
    "boot",
    "doctor",
)
_WITHIN_ATTEMPT_INTERVALS: tuple[tuple[str, Milestone, tuple[Milestone, ...]], ...] = (
    ("launch→accept", Milestone.LAUNCH_CALLED, (Milestone.RUNNER_ACCEPTED,)),
    ("accept→activity", Milestone.RUNNER_ACCEPTED, (Milestone.FIRST_ACTIVITY,)),
    ("checkout", Milestone.CHECKOUT_STARTED, (Milestone.CHECKOUT_DONE,)),
    ("boot", Milestone.BOOT_STARTED, (Milestone.APP_READY,)),
    ("doctor", Milestone.APP_READY, (Milestone.DOCTOR_PASSED, Milestone.DOCTOR_FAILED)),
    ("activity→checkpoint", Milestone.FIRST_ACTIVITY, (Milestone.CHECKPOINT,)),
    ("checkpoint→bundle", Milestone.CHECKPOINT, (Milestone.BUNDLE,)),
)
_OUTER_INTERVAL_NAMES: frozenset[str] = frozenset(name for name, _, _ in MEASURED_INTERVALS)
DEFAULT_REQUIRED_CHECKS: frozenset[str] = frozenset({"ci", "qa-evidence", "review"})
DEFAULT_ACTIVITY_OBSERVABLE_RUNNERS: frozenset[str] = frozenset({"cursor-cloud"})
MIN_CONCENTRATION_SAMPLES = 3
CONCENTRATION_SHARE_THRESHOLD = 0.5

_REASONS = {
    "no-result-in-time": "no-result",
    "ended-without-result": "no-result",
    "handover-timeout": "missing-handover",
    "handover-ended": "missing-handover",
}
_STATES = {
    "reported": "product",
    "dropped": "failed",
    "cancelled": "cancelled",
    "pending": "active",
    "launching": "active",
    "running": "active",
}
_IDENTITY = ("repo", "pr", "kind", "slice", "head")
_ACTIVE_STATES = frozenset(state for state, outcome in _STATES.items() if outcome == "active")
SPACING_STATUSES = (
    "first-in-group", "later-in-group", "tied", "isolated", "missing-launch-time", "incomplete-window",
    "uncertain-isolation",
)
SPACING_OUTCOMES = ("reported", "timed-out", "failed", "cancelled", "active", "unknown")
_SPACING_OUTCOME = {"product": "reported", "no-result": "timed-out", "missing-handover": "timed-out"}
TIMEOUT_SPLITS = ("before-checkpoint", "after-checkpoint", "observer-gap")
_TIMEOUT_SPLIT = {
    "accepted-without-activity": "before-checkpoint",
    "accepted-without-checkpoint": "before-checkpoint",
    "activity-without-checkpoint": "before-checkpoint",
    "checkout-in-progress": "before-checkpoint",
    "checkout-without-boot": "before-checkpoint",
    "boot-refused": "before-checkpoint",
    "boot-without-ready": "before-checkpoint",
    "ready-without-doctor": "before-checkpoint",
    "doctor-failed": "before-checkpoint",
    "doctor-without-checkpoint": "before-checkpoint",
    "checkpoint-without-bundle": "after-checkpoint",
    "handover-complete": "after-checkpoint",
    "no-runner-response": "observer-gap",
    "accepted-observer-unavailable": "observer-gap",
    "accepted-observer-unknown": "observer-gap",
    "unobserved": "observer-gap",
    "conflicting-progress": "observer-gap",
}
VALID_LANE_KINDS = frozenset({"head", "regression", "base-check"})
SPACING_STRATA = ("head", "head-first-attempt", "base-check")
POOL_STRATA = ("head-first-assignment", "head-environment-retry", "head-retry-unknown", "base-check")
_OPTIONAL_STRATA = ("regression",)
WARNING_STATUSES: tuple[str, ...] = (
    "flagged",
    "pending",
    "cleared",
    "censored",
    "unaccepted",
    "missing-acceptance-time",
    "unavailable",
    "ambiguous",
)
_FLAGGED_VERDICTS = {
    "product": "late-product-report",
    "no-result": "no-result-timeout",
    "cancelled": "censored-cancellation",
    "active": "still-active",
}
_TIMED = frozenset(OUTCOMES) - {"active", "unknown"}
_LOST_OUTCOMES = _TIMED - {"product"}
_MILESTONES_BY_NAME: dict[str, Milestone] = {m.name: m for m in Milestone}


@dataclass(frozen=True)
class DurationDistribution:
    sample_size: int
    total_attempts: int
    total_seconds: float
    min_seconds: float | None
    p50_seconds: float | None
    p90_seconds: float | None
    max_seconds: float | None
    unknown_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Reconciliation:
    reconciled: bool
    lanes: int
    attempts: int
    retries: int
    timed_lanes: int
    lane_seconds: float
    attempt_outcomes: dict[str, int]
    attempt_seconds: dict[str, float]
    lost_attempt_seconds: float
    untimed_attempts: int
    mismatches: tuple[str, ...] = ()


@dataclass(frozen=True)
class DelayFinding:
    status: Literal["concentrated", "withheld"]
    kind: Literal["measured-interval", "stall-stage"] | None
    stage: str | None
    measured_cost_seconds: float | None
    sample_size: int
    total_attempts: int
    share: float | None
    reason: str


@dataclass(frozen=True)
class AttemptStopReply:
    attempt: int | None
    outcome: str
    stage: str
    reply_class: StopReplyClass
    observed_at: str | None


@dataclass(frozen=True)
class AttemptStart:
    attempt: int | None
    stage: str
    start_class: StartClass
    last_evidence_at: str | None


ObservedOffer = Literal["requested", "omitted", "not-offered", "unknown"]
ObservedChannel = Literal["no-read", "absent", "read-failed", "rejected", "valid", "unavailable"]
ObservedExecution = Literal["observed", "not-observed", "uncertain", "unavailable"]


@dataclass(frozen=True)
class ObservedStart:
    attempt: int | None
    offer: ObservedOffer
    channel: ObservedChannel
    first_seen_at: str | None
    execution: ObservedExecution
    start_class: StartClass | None
    last_evidence_at: str | None


@dataclass(frozen=True)
class LaunchFailureBreakdown:
    total: int
    by_phase: dict[str, int]
    by_class: dict[str, int]
    reconciled: bool


@dataclass(frozen=True)
class RunnerDiagnosis:
    runner: str
    lanes: int
    attempts: int
    retries: int
    attempt_outcomes: dict[str, int]
    attempt_seconds: dict[str, float]
    lost_attempt_seconds: float
    observed_attempts: int
    unobserved_attempts: int
    stage_counts: dict[str, int]
    stage_lost_seconds: dict[str, float]
    milestone_coverage: dict[str, int]
    attempt_duration: DurationDistribution
    time_to_first_evidence: DurationDistribution
    intervals: dict[str, DurationDistribution]
    within_attempt_measured_seconds: dict[str, float]
    unknown_attempt_seconds: float
    delay_finding: DelayFinding
    stop_reply_counts: dict[str, int]
    attempt_stop_replies: tuple[AttemptStopReply, ...]
    launch_failures: LaunchFailureBreakdown
    attempt_starts: tuple[AttemptStart, ...]
    observed_starts: tuple[ObservedStart, ...] | None = None


@dataclass(frozen=True)
class RecoveryCase:
    case_id: str
    label: str
    head: str
    current: QaFailure | None = None
    history: tuple[QaFailure, ...] = ()
    proof: bool = False
    attempts_left: int = 1
    required: frozenset[str] = DEFAULT_REQUIRED_CHECKS
    doctor_ok: bool | None = None
    doctor_detail: str | None = None
    stage: str | None = None
    outcome: str | None = None
    head_checks: LaneChecks | None = None
    base_checks: LaneChecks | None = None
    evidence: str = ""


@dataclass(frozen=True)
class RecoveryReplay:
    case_id: str
    label: str
    cause: str
    action: Action
    owner: Role
    repeats: int
    health_check: str | None
    doctor_status: Literal["passed", "failed", "unverified", "not-required"]
    required: frozenset[str]
    evidence: str
    reason: str


@dataclass(frozen=True)
class SlowAttemptWarning:
    threshold_seconds: float
    cutoff: str
    attempts: int
    status_counts: dict[str, int]
    outcomes_by_status: dict[str, dict[str, int]]
    stages_by_status: dict[str, dict[str, int]]


@dataclass(frozen=True)
class SpacingOutcomes:
    attempts: int
    outcomes: dict[str, int]
    timeouts: dict[str, int]
    timeout_stages: dict[str, int]


@dataclass(frozen=True)
class ProviderLaunchSpacing:
    in_window_attempts: int
    accepted_attempts: int
    unobserved_launch_time_peers: int
    status_counts: dict[str, int]
    strata: dict[str, dict[str, SpacingOutcomes]]


@dataclass(frozen=True)
class LaunchSpacingReport:
    spacing_seconds: float
    since: str
    until: str
    providers: dict[str, ProviderLaunchSpacing]


@dataclass(frozen=True)
class Reconciled:
    settled: int
    reported: int
    timed_out: int
    timeouts: dict[str, int]
    failed: int
    cancelled: int
    active: int
    unknown: int
    rate: float | None


@dataclass(frozen=True)
class OutcomeTable:
    launches: Reconciled
    accepted: Reconciled
    provider_confirmed_start: Literal["unknown"] = "unknown"


@dataclass(frozen=True)
class ProviderPoolBreakdown:
    totals: OutcomeTable
    strata: dict[str, dict[str, OutcomeTable]]


@dataclass(frozen=True)
class PoolBreakdownReport:
    since: str
    until: str
    providers: dict[str, ProviderPoolBreakdown]


@dataclass(frozen=True)
class LaneDiagnosisReport:
    project: str
    since: str
    until: str
    census: LaneHealth
    reconciliation: Reconciliation
    runners: dict[str, RunnerDiagnosis]
    delay_finding: DelayFinding
    recovery_replays: tuple[RecoveryReplay, ...]
    slow_warning: SlowAttemptWarning | None = None
    launch_spacing: LaunchSpacingReport | None = None
    pool_breakdown: PoolBreakdownReport | None = None


@dataclass(frozen=True)
class _ResolvedAttempt:
    id: str
    lane: tuple
    runner: str
    kind: str
    start: float | None
    outcome: str
    end: float | None
    started: float | None
    activity_observable: bool | None
    launch_failed: bool = False


def parse_utc(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise EvalLaneHealthError(f"invalid UTC timestamp: {value!r}") from exc
    if dt.utcoffset() != timedelta(0):
        raise EvalLaneHealthError(f"bound {value!r} is not UTC")
    return dt.astimezone(timezone.utc)


def _epoch(bound: datetime) -> float:
    if bound.utcoffset() != timedelta(0):
        raise EvalLaneHealthError(f"bound {bound.isoformat()} is not UTC")
    return bound.timestamp()


def _iso_utc(bound: datetime) -> str:
    return bound.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_utc_epoch(epoch: float) -> str:
    return _iso_utc(datetime.fromtimestamp(epoch, timezone.utc))


def _outcome(state: str, reason: str | None) -> str:
    if state == "timed-out":
        return _REASONS.get(reason or "", "unknown")
    if state == "gap":
        return _REASONS.get(reason or "", "failed")
    return _STATES.get(state, "unknown")


def _agreed(values: Iterable) -> object:
    distinct = set(values)
    return distinct.pop() if len(distinct) == 1 else None


def _valid_runner_history(seen: list[dict]) -> bool:
    if len({o["runner"] for o in seen}) == 1:
        return True
    if any(o["at"] is None for o in seen):
        return False
    ordered = sorted(seen, key=lambda o: o["at"])
    launching = True
    for previous, current in zip(ordered, ordered[1:]):
        launching = launching and previous["state"] == "launching"
        if previous["runner"] != current["runner"] and (not launching or previous["at"] == current["at"]):
            return False
    return True


def _infer_obs_activity_observable(last: list[dict]) -> bool | None:
    explicit = [o["activity_observable"] for o in last if isinstance(o.get("activity_observable"), bool)]
    if explicit and len(set(explicit)) == 1:
        return explicit[0]
    if all("activity_polls" in o and o["runner"] != "claude-cloud" for o in last):
        flags = {o["activity_polls"] is not None for o in last}
        if len(flags) == 1:
            return flags.pop()
    return None


def _resolve_attempt(lane_id: str, seen: list[dict], until: float, *, inclusive: bool = False) -> _ResolvedAttempt:
    identities = {tuple(str(o[key]).lower() if key == "repo" else o[key] for key in _IDENTITY) for o in seen}
    if len(identities) > 1 or not _valid_runner_history(seen):
        raise EvalLaneHealthError(f"lane {lane_id} changes identity between observations")
    timed = [o for o in seen if o["at"] is not None]
    before = [o for o in timed if o["at"] < until or (inclusive and o["at"] == until)]
    candidates = before or timed or seen
    last_at = max((o["at"] for o in candidates if o["at"] is not None), default=None)
    last = [o for o in candidates if o["at"] == last_at]
    ident = identities.pop()
    runner = last[0]["runner"]
    lane = (*ident, runner)
    kind = ident[2]
    obs_observable = _infer_obs_activity_observable(last)
    started = _agreed(o["started_at"] for o in last)
    start = min((o["at"] for o in timed), default=None) if started is None else started
    if not before or len(timed) < len(seen):
        return _ResolvedAttempt(lane_id, lane, runner, kind, start, "unknown", None, started, obs_observable)
    final = _agreed((o["state"], o["reason"]) for o in last)
    finishes = {o.get("finished_at") for o in last}
    if started is None or final is None or len(finishes) > 1 or last_at < started:
        return _ResolvedAttempt(lane_id, lane, runner, kind, start, "unknown", None, started, obs_observable)
    outcome = _outcome(*final)
    if outcome not in _TIMED:
        return _ResolvedAttempt(lane_id, lane, runner, kind, start, outcome, None, started, obs_observable)
    changed = max((o["at"] for o in before if (o["state"], o["reason"]) != final), default=None)
    finished = finishes.pop()
    end = (
        finished
        if finished is not None
        else min(
            o["at"]
            for o in before
            if (o["state"], o["reason"]) == final and (changed is None or o["at"] > changed)
        )
    )
    if not started <= end <= last_at:
        return _ResolvedAttempt(lane_id, lane, runner, kind, start, "unknown", None, started, obs_observable)
    state, reason = final
    launch_failed = state == "gap" and (reason or "").startswith("launch-failed:") and reason != BRIEF_REFUSED
    return _ResolvedAttempt(lane_id, lane, runner, kind, start, outcome, end, started, obs_observable, launch_failed)


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _parse_progress_record(
    raw: LaneProgress | Mapping[str, object],
) -> _ProgressEntry | None:
    if isinstance(raw, LaneProgress):
        return raw.attempt, dict(raw.observed), raw.activity_observable, raw.observer, raw.stop
    if not isinstance(raw, Mapping):
        return None
    observer, observer_error = parse_observer_field(raw)
    if observer_error is not None:
        return None
    stop, stop_error = parse_stop_reply_fields(raw)
    if stop_error is not None:
        return None
    lane_id, run_id, attempt_no, runner = raw["lane_id"], raw["run_id"], raw["attempt"], raw["runner"]
    if (
        not isinstance(lane_id, str)
        or not lane_id
        or not isinstance(run_id, str)
        or not isinstance(runner, str)
        or not runner
        or type(attempt_no) is not int
        or attempt_no < 1
    ):
        return None
    raw_observed = raw["observed"]
    if not isinstance(raw_observed, Mapping):
        return None
    observed: dict[Milestone, float] = {}
    for key, value in raw_observed.items():
        if not isinstance(key, str) or key not in _MILESTONES_BY_NAME:
            return None
        ts = _finite_float(value)
        if ts is None:
            return None
        observed[_MILESTONES_BY_NAME[key]] = ts
    raw_reached = raw["reached"]
    if raw_reached is None:
        reached: Milestone | None = None
    elif isinstance(raw_reached, str) and raw_reached in _MILESTONES_BY_NAME:
        reached = _MILESTONES_BY_NAME[raw_reached]
    else:
        return None
    if (reached is None) != (not observed):
        return None
    if reached is not None and reached != max(observed):
        return None
    attempt = Attempt(lane_id=lane_id, run_id=run_id, attempt=attempt_no, runner=runner)
    observable = raw.get("activity_observable")
    return attempt, observed, observable if isinstance(observable, bool) else None, observer, stop


def _progress_variants(
    progress_records: Iterable[LaneProgress | Mapping[str, object]],
    *,
    pool_breakdown: bool,
) -> tuple[
    dict[tuple[str, str], list[_ProgressEntry]],
    dict[tuple[str, str], str | None],
    dict[tuple[str, str], LaunchFailureClass],
    dict[tuple[str, str], _StartFacts | None],
]:
    variants: dict[tuple[str, str], list[_ProgressEntry]] = {}
    members: dict[tuple[str, str], str | None] = {}
    failures: dict[tuple[str, str], LaunchFailureClass] = {}
    starts: dict[tuple[str, str], _StartFacts | None] = {}
    for raw in progress_records:
        parsed = _parse_progress_record(raw)
        if parsed is None:
            continue
        attempt = parsed[0]
        key = (attempt.lane_id, attempt.runner)
        tag = raw.launch_failure if isinstance(raw, LaneProgress) else raw.get("launch_failure")
        failure = LaunchFailureClass(tag) if tag is not None else LaunchFailureClass.UNKNOWN
        if failures.setdefault(key, failure) != failure:
            failures[key] = LaunchFailureClass.UNKNOWN
        facts = (
            (raw.heartbeat_at, dict(raw.uploads), raw.provider) if isinstance(raw, LaneProgress)
            else parse_start_facts(raw)
        )
        if starts.setdefault(key, facts) != facts:
            starts[key] = None
        if pool_breakdown and attempt.runner == "claude-cloud":
            value = raw.pool_member if isinstance(raw, LaneProgress) else raw.get("pool_member")
            label = value if isinstance(value, str) and POOL_MEMBER.fullmatch(value) else None
            if members.setdefault(key, label) != label:
                members[key] = None
        seen = variants.setdefault(key, [])
        if parsed not in seen:
            seen.append(parsed)
    return variants, members, failures, starts


def _agreed_progress(
    variants: Mapping[tuple[str, str], list[_ProgressEntry]],
    *,
    at: float | None = None,
) -> dict[tuple[str, str], _ProgressEntry | None]:
    """One entry per attempt, or None where records disagree on evidence stamped at or before `at`."""
    indexed: dict[tuple[str, str], _ProgressEntry | None] = {}
    for key, entries in variants.items():
        visible = [
            (attempt, {m: ts for m, ts in observed.items() if at is None or ts <= at}, explicit, observer)
            for attempt, observed, explicit, observer, _ in entries
        ]
        if not all(entry == visible[0] for entry in visible):
            indexed[key] = None
            continue
        stops = {
            stop
            for _, _, _, _, stop in entries
            if stop is not None and (at is None or stop.observed_at <= at)
        }
        agreed_stop = stops.pop() if len(stops) == 1 else None
        indexed[key] = (*visible[0], agreed_stop)
    return indexed


def _progress_before_cutoff(
    attempt: _ResolvedAttempt,
    entry: _ProgressEntry | None,
    *,
    until: float,
    activity_observable_runners: frozenset[str],
    inclusive: bool = False,
) -> LaneProgress | None:
    if entry is None:
        return None
    prog_attempt, observed, explicit_observable, observer, stop = entry
    if prog_attempt.runner != attempt.runner:
        return None
    before = {m: ts for m, ts in observed.items() if ts < until or (inclusive and ts == until)}
    if not before:
        return None
    visible_stop = (
        stop
        if stop is not None and (stop.observed_at < until or (inclusive and stop.observed_at == until))
        else None
    )
    if explicit_observable is not None:
        observable = explicit_observable
    elif Milestone.FIRST_ACTIVITY in before:
        observable = True
    elif attempt.activity_observable is not None:
        observable = attempt.activity_observable
    elif observer == "available":
        observable = attempt.runner in activity_observable_runners
    else:
        observable = False
    return LaneProgress(
        attempt=prog_attempt,
        reached=max(before),
        observed=before,
        activity_observable=observable,
        observer=observer,
        stop=visible_stop,
    )


def _attempt_start(
    stage: str, progress: LaneProgress | None, facts: _StartFacts | None, until: float,
) -> AttemptStart:
    if progress is None:
        return AttemptStart(None, stage, "start-unconfirmed", None)
    if facts is not None:
        heartbeat_at, uploads, provider = facts
        progress = replace(
            progress,
            heartbeat_at=heartbeat_at if heartbeat_at is not None and heartbeat_at < until else None,
            uploads={target: upload for target, upload in uploads.items() if upload.at < until},
            provider=provider if provider is not None and provider.observed_at < until else None,
        )
    evidence = last_evidence_at(progress)
    return AttemptStart(
        progress.attempt.attempt, stage, start_class(progress), None if evidence is None else _iso_utc_epoch(evidence),
    )


def _heartbeat_index(raw_records: Iterable[Mapping[str, object]]) -> dict[Attempt, HeartbeatRecord | None]:
    index: dict[Attempt, HeartbeatRecord | None] = {}
    for raw in raw_records:
        try:
            attempt = Attempt(raw["lane_id"], raw["run_id"], raw["attempt"], raw["runner"])
            record = _parse_heartbeat(raw, attempt)
            if index.setdefault(attempt, record) != record:
                index[attempt] = None
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return index


def _channel_at(record: HeartbeatRecord, until: float, seen: bool) -> ObservedChannel:
    if record.last_read is not None and record.last_read.at < until:
        return record.last_read.outcome
    if seen:
        return "valid"
    if record.first_miss_at is None or record.first_miss_at >= until:
        return "no-read"
    misses = {outcome for outcome, count in record.counts.items() if outcome != "valid" and count}
    return misses.pop() if len(misses) == 1 else "unavailable"


def _observed_start(
    attempt: Attempt | None, heartbeats: Mapping[Attempt, HeartbeatRecord | None], start: AttemptStart, until: float,
) -> ObservedStart:
    if attempt is None:
        return ObservedStart(start.attempt, "unknown", "unavailable", None, "unavailable", None, None)
    record = heartbeats.get(attempt)
    if record is None:
        return ObservedStart(attempt.attempt, "unknown", "unavailable", None, "unavailable", None, None)
    offer: ObservedOffer = "omitted" if record.offer.startswith("omitted") else record.offer
    seen = record.first_seen_at is not None and record.first_seen_at < until
    channel = _channel_at(record, until, seen)
    if not seen:
        return ObservedStart(attempt.attempt, offer, channel, None, "not-observed", None, None)
    first_seen = _iso_utc_epoch(record.first_seen_at)
    if record.last_read.at < until or record.counts.get("valid") == 1:
        return ObservedStart(
            attempt.attempt, offer, channel, first_seen, "observed", start.start_class, start.last_evidence_at,
        )
    return ObservedStart(attempt.attempt, offer, channel, first_seen, "uncertain", None, None)


def _launch_failure(
    progress: LaneProgress | None,
    observations: Iterable[dict],
    failures: Mapping[tuple[str, str], LaunchFailureClass],
    until: float,
) -> LaunchFailureClass:
    if progress is None or progress.reached != Milestone.LAUNCH_CALLED:
        return LaunchFailureClass.UNKNOWN
    attempt = progress.attempt
    for row in observations:
        if row["runner"] != attempt.runner or row["at"] is None or row["at"] >= until:
            continue
        if (
            row.get("run_id", attempt.run_id) != attempt.run_id
            or row.get("attempt", attempt.attempt) != attempt.attempt
            or row.get("has_agent_id")
            or row.get("agent_id")
        ):
            return LaunchFailureClass.UNKNOWN
    return failures[attempt.lane_id, attempt.runner]


def _launch_failure_breakdown(counts: Counter[LaunchFailureClass], total: int) -> LaunchFailureBreakdown:
    phases: Counter[str] = Counter()
    for failure, phase in LAUNCH_FAILURE_PHASE.items():
        phases[phase] += counts[failure]
    classes = {failure.value: counts[failure] for failure in LaunchFailureClass}
    return LaunchFailureBreakdown(total, dict(phases), classes, sum(classes.values()) == phases.total() == total)


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = q * (len(sorted_values) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_values[lo]
    return sorted_values[lo] + (idx - lo) * (sorted_values[hi] - sorted_values[lo])


def _distribution(
    values: Sequence[float],
    total_attempts: int,
    unknown_counts: Mapping[str, int] | None = None,
) -> DurationDistribution:
    unknown = {k: int(v) for k, v in sorted((unknown_counts or {}).items()) if v > 0}
    if not values:
        return DurationDistribution(
            sample_size=0,
            total_attempts=total_attempts,
            total_seconds=0.0,
            min_seconds=None,
            p50_seconds=None,
            p90_seconds=None,
            max_seconds=None,
            unknown_counts=unknown,
        )
    ordered = sorted(values)
    return DurationDistribution(
        sample_size=len(ordered),
        total_attempts=total_attempts,
        total_seconds=sum(ordered),
        min_seconds=ordered[0],
        p50_seconds=_percentile(ordered, 0.50),
        p90_seconds=_percentile(ordered, 0.90),
        max_seconds=ordered[-1],
        unknown_counts=unknown,
    )


def _first_evidence_seconds(
    attempt: _ResolvedAttempt,
    progress: LaneProgress | None,
) -> tuple[float | None, str | None]:
    if progress is None:
        return None, "unknown:no-progress"
    evidence_times = [
        progress.observed[m]
        for m in (Milestone.CHECKPOINT, Milestone.BUNDLE)
        if m in progress.observed
    ]
    if not evidence_times:
        return None, "unknown:not-reached"
    origin: float | None = None
    if Milestone.LAUNCH_CALLED in progress.observed:
        origin = progress.observed[Milestone.LAUNCH_CALLED]
    elif Milestone.RUNNER_ACCEPTED in progress.observed:
        origin = progress.observed[Milestone.RUNNER_ACCEPTED]
    elif attempt.started is not None:
        origin = attempt.started
    if origin is None:
        return None, "unknown:missing-start"
    first_ts = min(evidence_times)
    if first_ts < origin:
        return None, "unknown:inconsistent-clock"
    return first_ts - origin, None


def _within_attempt_overlaps(
    attempt: _ResolvedAttempt,
    progress: LaneProgress | None,
    diagnosed_intervals: Mapping[str, float | str] | None,
) -> tuple[dict[str, float], float, float]:
    if attempt.end is None or attempt.start is None:
        return {}, 0.0, 0.0
    duration = max(0.0, attempt.end - attempt.start)
    if progress is None or diagnosed_intervals is None:
        return {}, duration, 0.0
    overlaps: dict[str, float] = {}
    covered: list[tuple[float, float]] = []
    outer: list[tuple[float, float]] = []
    for name, start_m, end_ms in _WITHIN_ATTEMPT_INTERVALS:
        if not isinstance(diagnosed_intervals.get(name), float):
            continue
        t0 = progress.observed.get(start_m)
        t1 = next((progress.observed[m] for m in end_ms if m in progress.observed), None)
        if t0 is None or t1 is None:
            continue
        lo, hi = max(t0, attempt.start), min(t1, attempt.end)
        if name in _OUTER_INTERVAL_NAMES and hi > lo:
            outer.append((lo, hi))
        fresh: list[tuple[float, float]] = []
        for seg_start, seg_end in covered:
            if seg_start >= hi:
                break
            if seg_start > lo:
                fresh.append((lo, seg_start))
            lo = max(lo, seg_end)
        if hi > lo:
            fresh.append((lo, hi))
        if fresh:
            overlaps[name] = sum(seg_end - seg_start for seg_start, seg_end in fresh)
            covered = sorted(covered + fresh)
    measured_total = sum(overlaps.values())
    outer_total = 0.0
    reach = -math.inf
    for seg_start, seg_end in sorted(outer):
        outer_total += max(0.0, seg_end - max(seg_start, reach))
        reach = max(reach, seg_end)
    return overlaps, max(0.0, duration - measured_total), max(0.0, measured_total - outer_total)


def _reconcile(
    census: LaneHealth,
    lanes: Mapping[tuple, list[_ResolvedAttempt]],
) -> Reconciliation:
    diag_groups: dict[tuple[str, str], dict] = {}
    for (_, _, kind, _, _, runner), tries in lanes.items():
        group = diag_groups.setdefault(
            (runner, kind),
            {
                "lanes": 0,
                "attempts": 0,
                "retries": 0,
                "attempt_outcomes": Counter(),
                "attempt_seconds": Counter(),
                "timed_lanes": 0,
                "lane_seconds": 0.0,
            },
        )
        group["lanes"] += 1
        group["attempts"] += len(tries)
        group["retries"] += len(tries) - 1
        for attempt in tries:
            group["attempt_outcomes"][attempt.outcome] += 1
            if attempt.end is not None and attempt.start is not None:
                group["attempt_seconds"][attempt.outcome] += attempt.end - attempt.start
        if tries[0].started is not None and tries[-1].end is not None and tries[0].start is not None:
            group["timed_lanes"] += 1
            group["lane_seconds"] += tries[-1].end - tries[0].start

    mismatches: list[str] = []
    if set(diag_groups) != set(census.groups):
        mismatches.append(f"group keys differ: {sorted(diag_groups)} != {sorted(census.groups)}")
    for key in sorted(set(diag_groups) & set(census.groups)):
        c_tally = census.groups[key]
        d_tally = diag_groups[key]
        for attr in ("lanes", "attempts", "retries", "timed_lanes"):
            if getattr(c_tally, attr) != d_tally[attr]:
                mismatches.append(f"{key} {attr}: census={getattr(c_tally, attr)} diag={d_tally[attr]}")
        if dict(d_tally["attempt_outcomes"]) != dict(c_tally.attempt_outcomes):
            mismatches.append(f"{key} attempt_outcomes differ")
        if not math.isclose(c_tally.lane_seconds, d_tally["lane_seconds"], abs_tol=1e-6):
            mismatches.append(f"{key} lane_seconds: census={c_tally.lane_seconds} diag={d_tally['lane_seconds']}")
        for outcome in set(c_tally.attempt_seconds) | set(d_tally["attempt_seconds"]):
            c_sec = c_tally.attempt_seconds.get(outcome, 0.0)
            d_sec = d_tally["attempt_seconds"].get(outcome, 0.0)
            if not math.isclose(c_sec, d_sec, abs_tol=1e-6):
                mismatches.append(f"{key} attempt_seconds[{outcome}]: census={c_sec} diag={d_sec}")

    total_outcomes: Counter[str] = Counter()
    total_seconds: Counter[str] = Counter()
    for tally in census.groups.values():
        total_outcomes.update(tally.attempt_outcomes)
        for outcome, secs in tally.attempt_seconds.items():
            total_seconds[outcome] += secs

    lost_seconds = sum(total_seconds.get(outcome, 0.0) for outcome in _LOST_OUTCOMES)
    untimed = total_outcomes.get("active", 0) + total_outcomes.get("unknown", 0)
    return Reconciliation(
        reconciled=not mismatches,
        lanes=sum(t.lanes for t in census.groups.values()),
        attempts=sum(t.attempts for t in census.groups.values()),
        retries=sum(t.retries for t in census.groups.values()),
        timed_lanes=sum(t.timed_lanes for t in census.groups.values()),
        lane_seconds=sum(t.lane_seconds for t in census.groups.values()),
        attempt_outcomes={k: total_outcomes[k] for k in OUTCOMES if total_outcomes.get(k, 0)},
        attempt_seconds={k: total_seconds[k] for k in OUTCOMES if total_seconds.get(k, 0.0)},
        lost_attempt_seconds=lost_seconds,
        untimed_attempts=untimed,
        mismatches=tuple(mismatches),
    )


def _assess_delay_concentration(
    *,
    total_attempts: int,
    observed_attempts: int,
    intervals: Mapping[str, DurationDistribution],
    interval_cost_counts: Mapping[str, int],
    unknown_attempt_seconds: float,
    nested_only_seconds: float,
    stage_lost_counts: Mapping[str, int],
    stage_lost_seconds: Mapping[str, float],
    lost_attempt_seconds: float,
    min_samples: int,
    concentration_threshold: float,
) -> DelayFinding:
    if total_attempts == 0:
        return DelayFinding(
            status="withheld",
            kind=None,
            stage=None,
            measured_cost_seconds=None,
            sample_size=0,
            total_attempts=0,
            share=None,
            reason="withheld: no attempts in window",
        )
    if observed_attempts < min_samples:
        return DelayFinding(
            status="withheld",
            kind=None,
            stage=None,
            measured_cost_seconds=None,
            sample_size=observed_attempts,
            total_attempts=total_attempts,
            share=None,
            reason=(
                f"withheld: sparse observations ({observed_attempts}/{total_attempts} attempts "
                f"have progress milestones; minimum {min_samples} required)"
            ),
        )

    measured_names = [name for name, _, _ in MEASURED_INTERVALS]
    measured_total = sum(intervals[name].total_seconds for name in measured_names)
    accounted_total = measured_total + nested_only_seconds + unknown_attempt_seconds
    best_interval = max(
        measured_names,
        key=lambda n: (intervals[n].total_seconds, interval_cost_counts.get(n, 0)),
    )
    best_dist = intervals[best_interval]
    best_interval_count = interval_cost_counts.get(best_interval, 0)
    if (
        accounted_total > 0
        and best_interval_count >= min_samples
        and best_dist.total_seconds / accounted_total >= concentration_threshold
    ):
        share = best_dist.total_seconds / accounted_total
        return DelayFinding(
            status="concentrated",
            kind="measured-interval",
            stage=best_interval,
            measured_cost_seconds=best_dist.total_seconds,
            sample_size=best_interval_count,
            total_attempts=total_attempts,
            share=share,
            reason=(
                f"measured delays concentrate in {best_interval} ({best_dist.total_seconds:g}s "
                f"across n={best_interval_count}, {share:.1%} of observed+unknown time); "
                "timing identifies cost, not root cause"
            ),
        )

    best_stall_count = 0
    if lost_attempt_seconds > 0:
        stall_candidates = [
            (stage, stage_lost_seconds.get(stage, 0.0), stage_lost_counts.get(stage, 0))
            for stage in sorted(STALL_STAGES)
            if stage_lost_seconds.get(stage, 0.0) > 0
        ]
        if stall_candidates:
            best_stage, best_lost, best_count = max(stall_candidates, key=lambda item: (item[1], item[2]))
            best_stall_count = best_count
            if best_count >= min_samples and best_lost / lost_attempt_seconds >= concentration_threshold:
                share = best_lost / lost_attempt_seconds
                return DelayFinding(
                    status="concentrated",
                    kind="stall-stage",
                    stage=best_stage,
                    measured_cost_seconds=best_lost,
                    sample_size=best_count,
                    total_attempts=total_attempts,
                    share=share,
                    reason=(
                        f"lost QA time concentrates in stalled stage {best_stage} ({best_lost:g}s "
                        f"across n={best_count}, {share:.1%} of timed lost duration); "
                        "unreached intervals remain unknown and cause is not inferred from silence"
                    ),
                )

    if accounted_total > 0 and unknown_attempt_seconds / accounted_total > (1.0 - concentration_threshold):
        unknown_share = unknown_attempt_seconds / accounted_total
        return DelayFinding(
            status="withheld",
            kind=None,
            stage=None,
            measured_cost_seconds=None,
            sample_size=max(best_interval_count, best_stall_count),
            total_attempts=total_attempts,
            share=None,
            reason=(
                f"withheld: unobserved intervals dominate ({unknown_attempt_seconds:g}s of "
                f"{accounted_total:g}s, {unknown_share:.1%} charged to unknown)"
            ),
        )
    if best_interval_count < min_samples:
        return DelayFinding(
            status="withheld",
            kind=None,
            stage=None,
            measured_cost_seconds=None,
            sample_size=best_interval_count,
            total_attempts=total_attempts,
            share=None,
            reason=(
                f"withheld: sparse stage samples (largest measured interval n={best_interval_count} "
                f"< {min_samples} minimum)"
            ),
        )
    return DelayFinding(
        status="withheld",
        kind=None,
        stage=None,
        measured_cost_seconds=None,
        sample_size=observed_attempts,
        total_attempts=total_attempts,
        share=None,
        reason=(
            f"withheld: no single stage accounts for at least {concentration_threshold:.0%} "
            "of measured+unknown time"
        ),
    )


def _launch_evidence(
    attempt: _ResolvedAttempt, observations: Iterable[dict], progress: Iterable[_ProgressEntry], until: float,
) -> tuple[set[float], bool]:
    launches: set[float] = set()
    acceptances: set[float] = set()
    for _, observed, _, _, _ in progress:
        called = _finite_float(observed.get(Milestone.LAUNCH_CALLED))
        if called is not None and called < until:
            launches.add(called)
        accepted = _finite_float(observed.get(Milestone.RUNNER_ACCEPTED))
        if accepted is not None and accepted < until:
            acceptances.add(accepted)

    agents = set()
    for row in observations:
        if row["runner"] != attempt.runner:
            continue
        snapshot = row.get("timing_source") == "qa_lanes"
        if not snapshot and (row["at"] is None or row["at"] >= until):
            continue
        called = _finite_float(row.get("launch_called_at"))
        if called is not None and called < until:
            launches.add(called)
        started = _finite_float(row["started_at"])
        if started is None or started >= until or (not snapshot and started > row["at"]):
            continue
        if row["state"] in ("pending", "launching"):
            continue
        if row["state"] == "gap" and (row["reason"] or "").partition(":")[0] == "launch-failed":
            continue
        if "agent_id" in row:
            agent = row["agent_id"]
            agents.add(isinstance(agent, str) and bool(agent.strip()))
        elif isinstance(row.get("has_agent_id"), bool):
            agents.add(row["has_agent_id"])

    return launches, len(acceptances) == 1 or agents == {True}


def _spacing_by_time(
    launches: Counter[float], conflicts: set[float], since: float, until: float, spacing: float,
) -> dict[float, str]:
    times = sorted(launches)
    candidates = iter(sorted(conflicts))
    candidate = next(candidates, math.inf)
    statuses = {}
    for i, t in enumerate(times):
        while t - candidate > spacing:
            candidate = next(candidates, math.inf)
        if launches[t] > 1:
            status = "tied"
        elif i and t - times[i - 1] <= spacing:
            status = "later-in-group"
        elif t - spacing < since:
            status = "incomplete-window"
        elif i + 1 < len(times) and times[i + 1] - t <= spacing:
            status = "first-in-group"
        elif t + spacing >= until:
            status = "incomplete-window"
        elif candidate - t <= spacing:
            status = "uncertain-isolation"
        else:
            status = "isolated"
        statuses[t] = status
    return statuses


def _spacing_outcomes(attempts: Sequence[tuple[str, str | None]]) -> SpacingOutcomes:
    outcomes = Counter(outcome for outcome, _ in attempts)
    stages = Counter(stage for _, stage in attempts if stage is not None)
    splits = Counter(_TIMEOUT_SPLIT[stage] for stage in stages.elements())
    return SpacingOutcomes(
        attempts=len(attempts),
        outcomes={o: outcomes[o] for o in SPACING_OUTCOMES},
        timeouts={s: splits[s] for s in TIMEOUT_SPLITS},
        timeout_stages={s: stages[s] for s in (*STAGES, "conflicting-progress") if stages[s]},
    )


def _known_retry(observations: Iterable[dict]) -> bool:
    return any(type(o.get("attempt")) is int and o["attempt"] > 1 for o in observations)


def _first_attempts(
    attempts: Sequence[_ResolvedAttempt],
    by_lane: Mapping[str, Mapping[str, dict]],
    progress: Mapping[tuple[str, str], list[_ProgressEntry]],
) -> set[str]:
    firsts, seen = set(), set()
    for attempt in sorted(attempts, key=lambda a: (a.start is None, a.start or 0, a.id)):
        if attempt.lane in seen:
            continue
        seen.add(attempt.lane)
        if not _known_retry(by_lane[attempt.id].values()) and all(
            entry[0].attempt == 1 for entry in progress.get((attempt.id, attempt.runner), [])
        ):
            firsts.add(attempt.id)
    return firsts


def _spacing_outcome(
    attempt: _ResolvedAttempt,
    agreed: Mapping[tuple[str, str], _ProgressEntry | None],
    stop: float,
    activity_observable_runners: frozenset[str],
) -> tuple[str, str | None]:
    outcome = _SPACING_OUTCOME.get(attempt.outcome, attempt.outcome)
    if outcome != "timed-out":
        return outcome, None
    key = (attempt.id, attempt.runner)
    if key in agreed and agreed[key] is None:
        return outcome, "conflicting-progress"
    visible = _progress_before_cutoff(
        attempt, agreed.get(key), until=stop, activity_observable_runners=activity_observable_runners,
    )
    return outcome, "unobserved" if visible is None else diagnose(visible).stage


def _require_valid_lane_kind(kind: object) -> str:
    if not isinstance(kind, str) or kind not in VALID_LANE_KINDS:
        raise EvalLaneHealthError(
            "unsupported lane kind in launch spacing input; expected head, regression, or base-check"
        )
    return kind


def _retry_stratum(
    attempt: _ResolvedAttempt, firsts: set[str], observations: Iterable[dict], progress: Sequence[_ProgressEntry],
) -> str:
    kind = _require_valid_lane_kind(attempt.kind)
    if kind != "head":
        return kind
    if attempt.id in firsts:
        return "head-first-assignment"
    if _known_retry(observations) or (progress and all(entry[0].attempt > 1 for entry in progress)):
        return "head-environment-retry"
    return "head-retry-unknown"


def _reconciled(attempts: Sequence[tuple[str, str | None]]) -> Reconciled:
    outcomes = Counter(outcome for outcome, _ in attempts)
    splits = Counter(_TIMEOUT_SPLIT[stage] for _, stage in attempts if stage is not None)
    settled = outcomes["reported"] + outcomes["timed-out"] + outcomes["failed"]
    return Reconciled(
        settled=settled,
        reported=outcomes["reported"],
        timed_out=outcomes["timed-out"],
        timeouts={s: splits[s] for s in TIMEOUT_SPLITS},
        failed=outcomes["failed"],
        cancelled=outcomes["cancelled"],
        active=outcomes["active"],
        unknown=outcomes["unknown"],
        rate=outcomes["reported"] / settled if settled else None,
    )


def _outcome_table(attempts: Sequence[_PoolOutcome]) -> OutcomeTable:
    return OutcomeTable(
        launches=_reconciled([(outcome, stage) for outcome, stage, _ in attempts]),
        accepted=_reconciled([(outcome, stage) for outcome, stage, accepted in attempts if accepted]),
    )


def _accepting_member(
    label: str | None, entry: _ProgressEntry | None, observations: Iterable[dict],
) -> str | None:
    if label is None or entry is None:
        return None
    attempt, observed, _, observer, _ = entry
    if observer != "available" or Milestone.RUNNER_ACCEPTED not in observed:
        return None
    for row in observations:
        if row["runner"] == attempt.runner and (
            row.get("run_id") not in (None, attempt.run_id) or row.get("attempt") not in (None, attempt.attempt)
        ):
            return None
    return label


def _provider_pool_breakdown(rows: Sequence[tuple[str, str | None, _PoolOutcome]]) -> ProviderPoolBreakdown:
    pools: dict[str, set[str]] = defaultdict(set)
    for _, label, _ in rows:
        if label is not None:
            scope, _ = label.split(".")
            pools[scope].add(label)
    aliases = {
        label: f"pool-{i}/member-{j}"
        for i, scope in enumerate(sorted(pools), 1)
        for j, label in enumerate(sorted(pools[scope]), 1)
    }
    strata: dict[str, dict[str, list[_PoolOutcome]]] = defaultdict(lambda: defaultdict(list))
    for stratum, label, outcome in rows:
        bucket = aliases[label] if label is not None else "unknown"
        strata[stratum][bucket].append(outcome)
    return ProviderPoolBreakdown(
        totals=_outcome_table([outcome for _, _, outcome in rows]),
        strata={
            stratum: {
                bucket: _outcome_table(group)
                for bucket, group in sorted(strata.get(stratum, {"unknown": []}).items())
            }
            for stratum in (*POOL_STRATA, *(s for s in _OPTIONAL_STRATA if s in strata))
        },
    )


def _assess_pool_breakdown(
    attempts: Sequence[_ResolvedAttempt],
    by_lane: Mapping[str, Mapping[str, dict]],
    progress: Mapping[tuple[str, str], list[_ProgressEntry]],
    members: Mapping[tuple[str, str], str | None],
    since: datetime,
    until: datetime,
    activity_observable_runners: frozenset[str],
) -> PoolBreakdownReport:
    start, stop = _epoch(since), _epoch(until)
    agreed = _agreed_progress(progress, at=math.nextafter(stop, -math.inf))
    firsts = _first_attempts(attempts, by_lane, progress)
    rows: dict[str, list[tuple[str, str | None, _PoolOutcome]]] = defaultdict(list)
    for attempt in attempts:
        if attempt.runner not in ("claude-cloud", "cursor-cloud"):
            continue
        if attempt.start is None or not start <= attempt.start < stop:
            continue
        key = (attempt.id, attempt.runner)
        entries = progress.get(key, [])
        observations = by_lane[attempt.id].values()
        _, accepted = _launch_evidence(attempt, observations, entries, stop)
        outcome, stage = _spacing_outcome(attempt, agreed, stop, activity_observable_runners)
        stratum = _retry_stratum(attempt, firsts, observations, entries)
        label = _accepting_member(members.get(key), agreed.get(key), observations)
        rows[attempt.runner].append((stratum, label, (outcome, stage, accepted)))

    providers = {runner: _provider_pool_breakdown(group) for runner, group in sorted(rows.items())}
    return PoolBreakdownReport(_iso_utc(since), _iso_utc(until), providers)


def _assess_launch_spacing(
    attempts: Sequence[_ResolvedAttempt],
    by_lane: Mapping[str, Mapping[str, dict]],
    progress: Mapping[tuple[str, str], list[_ProgressEntry]],
    since: datetime,
    until: datetime,
    spacing: float,
    activity_observable_runners: frozenset[str],
) -> LaunchSpacingReport:
    if _finite_float(spacing) is None or spacing <= 0:
        raise EvalLaneHealthError("launch spacing must be a positive finite number of seconds")
    start, stop = _epoch(since), _epoch(until)
    agreed = _agreed_progress(progress, at=math.nextafter(stop, -math.inf))
    firsts = _first_attempts(attempts, by_lane, progress)
    launches: dict[str, Counter[float]] = defaultdict(Counter)
    conflicts: dict[str, set[float]] = defaultdict(set)
    accepted: dict[str, list[tuple[_ResolvedAttempt, float | None]]] = defaultdict(list)
    totals: Counter[str] = Counter()
    missing: Counter[str] = Counter()
    for attempt in attempts:
        in_window = attempt.start is not None and start <= attempt.start < stop
        if in_window:
            _require_valid_lane_kind(attempt.kind)
        runner = attempt.runner
        if runner not in ("claude-cloud", "cursor-cloud"):
            continue
        candidates, is_accepted = _launch_evidence(
            attempt, by_lane[attempt.id].values(), progress.get((attempt.id, runner), []), stop,
        )
        if candidates and not in_window:
            _require_valid_lane_kind(attempt.kind)
        launch = candidates.pop() if len(candidates) == 1 else None
        if launch is not None:
            launches[runner][launch] += 1
        else:
            conflicts[runner].update(candidates)
        if not in_window:
            continue
        totals[runner] += 1
        if launch is None:
            missing[runner] += 1
        if is_accepted:
            accepted[runner].append((attempt, launch))

    providers = {}
    for runner in sorted(totals):
        statuses = _spacing_by_time(launches[runner], conflicts[runner], start, stop, spacing)
        counts: Counter[str] = Counter()
        cells: dict[str, dict[str, list[tuple[str, str | None]]]] = defaultdict(lambda: defaultdict(list))
        for attempt, launch in accepted[runner]:
            status = statuses[launch] if launch is not None else "missing-launch-time"
            counts[status] += 1
            outcome, stage = _spacing_outcome(attempt, agreed, stop, activity_observable_runners)
            cells[attempt.kind][status].append((outcome, stage))
            if attempt.kind == "head" and attempt.id in firsts:
                cells["head-first-attempt"][status].append((outcome, stage))
        providers[runner] = ProviderLaunchSpacing(
            in_window_attempts=totals[runner],
            accepted_attempts=len(accepted[runner]),
            unobserved_launch_time_peers=missing[runner],
            status_counts={status: counts[status] for status in SPACING_STATUSES},
            strata={
                stratum: {status: _spacing_outcomes(cells[stratum][status]) for status in SPACING_STATUSES}
                for stratum in (*SPACING_STRATA, *(s for s in _OPTIONAL_STRATA if s in cells))
            },
        )
    return LaunchSpacingReport(spacing, _iso_utc(since), _iso_utc(until), providers)


def _slow_attempt_status(
    attempt: _ResolvedAttempt,
    seen: Iterable[dict],
    entry: _ProgressEntry | None,
    *,
    conflicting: bool,
    cutoff: float,
    threshold: float,
    activity_observable_runners: frozenset[str],
) -> tuple[str, str | None]:
    """Classify one attempt as an operator would have seen it at `cutoff`.

    Only evidence stamped at or before the cutoff counts; a bundle or finish at
    exactly acceptance + threshold preempts the warning.
    """
    if conflicting or attempt.outcome == "unknown":
        return "ambiguous", None

    def visible(at: float) -> LaneProgress | None:
        return _progress_before_cutoff(
            attempt,
            entry,
            until=at,
            activity_observable_runners=activity_observable_runners,
            inclusive=True,
        )

    progress = visible(cutoff)
    if progress is None:
        return "unavailable", None
    accepted = progress.observed.get(Milestone.RUNNER_ACCEPTED)
    if accepted is None:
        status = "missing-acceptance-time" if max(progress.observed) > Milestone.RUNNER_ACCEPTED else "unaccepted"
        return status, diagnose(progress).stage

    alert_at = accepted + threshold
    early = visible(min(alert_at, cutoff))
    assert early is not None
    stage = diagnose(early).stage
    ends = sorted(
        (o["at"] if o.get("finished_at") is None else o["finished_at"], o["state"] != "cancelled")
        for o in seen
        if o["at"] is not None and o["at"] <= cutoff and o["state"] not in _ACTIVE_STATES
    )
    bundle = early.observed.get(Milestone.BUNDLE)
    if bundle is not None:
        ends.append((bundle, True))
    first_end = min(ends, default=None)
    if first_end is not None and first_end[0] <= alert_at:
        return ("cleared" if first_end[1] else "censored"), stage
    return ("flagged" if alert_at <= cutoff else "pending"), stage


def _corroborate_running_attempt(
    attempt: _ResolvedAttempt, seen: Sequence[dict], entry: _ProgressEntry | None, cutoff: float
) -> _ResolvedAttempt:
    if attempt.outcome not in ("active", "unknown") or entry is None or len(seen) != 1:
        return attempt
    (row,) = seen
    progress_attempt, observed = entry[0], entry[1]
    accepted = observed.get(Milestone.RUNNER_ACCEPTED)
    if row.get("timing_source") != "qa_lanes" or accepted is None:
        return attempt
    stamps = [observed[m] for m in sorted(observed)]
    launch = row.get("launch_called_at")
    if not (
        row.get("has_agent_id") is True
        and row.get("run_id") == progress_attempt.run_id
        and row.get("attempt") == progress_attempt.attempt
        and accepted == row["started_at"]
        and stamps == sorted(stamps)
        and (launch is None or launch <= accepted)
        and (launch is None or observed.get(Milestone.LAUNCH_CALLED) in (None, launch))
    ):
        return replace(attempt, outcome="unknown")
    if (
        row["state"] not in _ACTIVE_STATES
        and _outcome(row["state"], row["reason"]) != "unknown"
        and row["at"] is not None
        and row.get("finished_at") == row["at"]
        and accepted <= cutoff < row["at"]
    ):
        return replace(attempt, outcome="active")
    return attempt


def _assess_slow_attempts(
    lane_ids: Sequence[str],
    by_lane: Mapping[str, Mapping[str, dict]],
    progress_variants: Mapping[tuple[str, str], list[_ProgressEntry]],
    *,
    cutoff: datetime,
    threshold: float,
    activity_observable_runners: frozenset[str],
) -> SlowAttemptWarning:
    statuses: Counter[str] = Counter()
    outcomes: dict[str, Counter[str]] = defaultdict(Counter)
    stages: dict[str, Counter[str]] = defaultdict(Counter)
    cutoff_epoch = _epoch(cutoff)
    progress_index = _agreed_progress(progress_variants, at=cutoff_epoch)
    for lane_id in lane_ids:
        seen = by_lane[lane_id]
        rows = [seen[k] for k in sorted(seen)]
        attempt = _resolve_attempt(lane_id, rows, cutoff_epoch, inclusive=True)
        key = (attempt.id, attempt.runner)
        entry = progress_index.get(key)
        attempt = _corroborate_running_attempt(attempt, rows, entry, cutoff_epoch)
        status, stage = _slow_attempt_status(
            attempt,
            rows,
            entry,
            conflicting=key in progress_index and entry is None,
            cutoff=cutoff_epoch,
            threshold=threshold,
            activity_observable_runners=activity_observable_runners,
        )
        statuses[status] += 1
        outcomes[status][attempt.outcome] += 1
        if stage is not None:
            stages[status][stage] += 1
    return SlowAttemptWarning(
        threshold_seconds=threshold,
        cutoff=_iso_utc(cutoff),
        attempts=len(lane_ids),
        status_counts={s: statuses[s] for s in WARNING_STATUSES},
        outcomes_by_status={
            s: {o: outcomes[s][o] for o in OUTCOMES if outcomes[s][o]} for s in WARNING_STATUSES if statuses[s]
        },
        stages_by_status={
            s: {g: stages[s][g] for g in STAGES if stages[s][g]} for s in WARNING_STATUSES if stages[s]
        },
    )


def canonical_recovery_cases(
    *,
    required: frozenset[str] = DEFAULT_REQUIRED_CHECKS,
) -> tuple[RecoveryCase, ...]:
    head = "a" * 40
    old_head = "b" * 40
    setup_step = "Lane doctor: Chrome did not start"
    first_setup = QaFailure("run-setup-1", head, "setup-failure", setup_step)
    return (
        RecoveryCase(
            case_id="setup-failure-with-doctor",
            label="Setup failure with proof and successful doctor",
            head=head,
            current=first_setup,
            proof=True,
            attempts_left=1,
            required=required,
            doctor_ok=True,
            doctor_detail="The lane doctor boots the app on a fresh lane.",
            evidence="confirmed setup-failure with proof; lane doctor passed on fresh lane",
        ),
        RecoveryCase(
            case_id="repeated-setup-failure",
            label="Repeated setup failure",
            head=head,
            current=QaFailure("run-setup-2", head, "setup-failure", setup_step),
            history=(first_setup,),
            proof=True,
            attempts_left=1,
            required=required,
            doctor_ok=True,
            doctor_detail="The lane doctor boots the app on a fresh lane.",
            evidence="same setup-failure repeated across run-setup-1 and run-setup-2",
        ),
        RecoveryCase(
            case_id="silent-timeout",
            label="Silent timeout with no evidence",
            head=head,
            proof=False,
            attempts_left=1,
            required=required,
            stage="no-runner-response",
            outcome="no-result",
            head_checks=LaneChecks(),
            evidence="lane timed out with no-result-in-time at no-runner-response; no checkpoint or bundle",
        ),
        RecoveryCase(
            case_id="missing-upload",
            label="Checkpoint without uploaded bundle",
            head=head,
            current=QaFailure("run-upload-1", head, "invalid-evidence"),
            proof=False,
            attempts_left=1,
            required=required,
            stage="checkpoint-without-bundle",
            outcome="missing-handover",
            evidence="scenario checkpoint observed, final evidence bundle upload missing",
        ),
        RecoveryCase(
            case_id="moved-head",
            label="PR head moved after QA run",
            head=head,
            current=QaFailure("run-moved-1", old_head, "setup-failure", setup_step),
            proof=True,
            attempts_left=1,
            required=required,
            doctor_ok=True,
            evidence=f"QA ran on {old_head[:8]}, current PR head is {head[:8]}",
        ),
        RecoveryCase(
            case_id="exhausted-budget",
            label="Attempt budget exhausted",
            head=head,
            current=QaFailure("run-budget-1", head, "setup-failure", setup_step),
            proof=True,
            attempts_left=0,
            required=required,
            doctor_ok=True,
            evidence="confirmed setup-failure with proof, but attempts_left=0",
        ),
        RecoveryCase(
            case_id="measured-regression",
            label="Measured regression (head failed where base passed)",
            head=head,
            proof=True,
            attempts_left=1,
            required=required,
            stage="handover-complete",
            outcome="product",
            head_checks=LaneChecks(
                boot=Check(True, "booted"),
                fixture=Check(True, "ready"),
                app=ScenarioResult("checkout", "failed", "500 on submit", "product"),
                artifact=Check(True, "bundle verified"),
            ),
            base_checks=LaneChecks(
                boot=Check(True, "booted"),
                fixture=Check(True, "ready"),
                app=ScenarioResult("checkout", "verified", "200 on submit"),
                artifact=Check(True, "bundle verified"),
            ),
            evidence="head checkout failed (500 on submit) while base checkout verified (200 on submit)",
        ),
    )


def _evaluate_recovery_case(case: RecoveryCase) -> RecoveryReplay:
    if case.head_checks is not None:
        attribution = attribute_failure(case.head_checks, case.base_checks)
        failure_id = case.current.id if case.current is not None else case.case_id
        failure_head = case.current.head if case.current is not None else case.head
        setup = case.current.setup if case.current is not None else None
        current = QaFailure(failure_id, failure_head, attribution.cause, setup)
        evidence = case.evidence or attribution.observation
    elif case.current is not None:
        current = case.current
        evidence = case.evidence or (current.setup or current.cause)
    else:
        current = QaFailure(case.case_id, case.head, "unknown")
        evidence = case.evidence or "no attributed failure evidence"

    is_silent = (case.stage in SILENT_STAGES) or (case.outcome == "no-result" and case.head_checks is None)
    if is_silent and current.cause == "product-defect":
        current = QaFailure(current.id, current.head, "unknown", current.setup)

    rec = recommend(
        current,
        case.history,
        head=case.head,
        proof=case.proof is True,
        attempts_left=case.attempts_left if type(case.attempts_left) is int else 0,
        required=case.required,
    )

    action = rec.action
    owner = rec.owner
    repeats = rec.repeats
    reason = rec.reason
    health_check = rec.health_check
    doctor_status: Literal["passed", "failed", "unverified", "not-required"] = "not-required"

    if rec.action == "repeat":
        if case.doctor_ok is True:
            doctor_status = "passed"
        elif case.doctor_ok is False:
            doctor_status = "failed"
            action = "stop"
            repeats = 0
            reason = f"doctor check failed: {case.doctor_detail or rec.health_check}"
        else:
            doctor_status = "unverified"
            action = "review"
            repeats = 0
            reason = f"health check unverified before repeat: {rec.health_check}"

    return RecoveryReplay(
        case_id=case.case_id,
        label=case.label,
        cause=current.cause,
        action=action,
        owner=owner,
        repeats=repeats,
        health_check=health_check,
        doctor_status=doctor_status,
        required=rec.required,
        evidence=evidence,
        reason=reason,
    )


def replay_recovery(cases: Iterable[RecoveryCase]) -> tuple[RecoveryReplay, ...]:
    return tuple(_evaluate_recovery_case(case) for case in cases)


def build_diagnosis(
    observations: Iterable[dict],
    progress_records: Iterable[LaneProgress | Mapping[str, object]] = (),
    *,
    repo: str,
    since: datetime,
    until: datetime,
    recovery_cases: Iterable[RecoveryCase] | None = None,
    activity_observable_runners: Iterable[str] = DEFAULT_ACTIVITY_OBSERVABLE_RUNNERS,
    min_concentration_samples: int = MIN_CONCENTRATION_SAMPLES,
    concentration_threshold: float = CONCENTRATION_SHARE_THRESHOLD,
    slow_warning_seconds: float | None = None,
    launch_spacing_seconds: float | None = None,
    pool_breakdown: bool = False,
    heartbeat_records: Iterable[Mapping[str, object]] | None = None,
) -> LaneDiagnosisReport:
    if pool_breakdown and launch_spacing_seconds is None:
        raise EvalLaneHealthError("the pool breakdown extends launch spacing and needs launch spacing seconds")
    if launch_spacing_seconds is None:
        obs_list = list(observations)
    else:
        obs_list = [row if isinstance(row.get("kind"), str) else dict(row, kind="") for row in observations]
    start_epoch, stop_epoch = _epoch(since), _epoch(until)
    census = build_census(obs_list, repo=repo, since=since, until=until)

    by_lane: dict[str, dict[str, dict]] = {}
    for observation in obs_list:
        if str(observation["repo"]).lower() == repo.lower():
            text = json.dumps(observation, sort_keys=True, default=str)
            by_lane.setdefault(str(observation["lane_id"]), {})[text] = observation

    resolved = [
        _resolve_attempt(lane_id, [seen[key] for key in sorted(seen)], stop_epoch)
        for lane_id, seen in by_lane.items()
    ]
    lanes: dict[tuple, list[_ResolvedAttempt]] = {}
    for attempt in sorted(resolved, key=lambda a: (a.start is None, a.start or 0, a.id)):
        if attempt.start is not None and start_epoch <= attempt.start < stop_epoch:
            lanes.setdefault(attempt.lane, []).append(attempt)

    reconciliation = _reconcile(census, lanes)
    progress_variants, members, failures, starts = _progress_variants(
        progress_records, pool_breakdown=pool_breakdown,
    )
    progress_index = _agreed_progress(progress_variants, at=math.nextafter(stop_epoch, -math.inf))
    observable_runners = frozenset(activity_observable_runners)
    heartbeats = None if heartbeat_records is None else _heartbeat_index(heartbeat_records)

    runner_lanes: dict[str, list[list[_ResolvedAttempt]]] = defaultdict(list)
    for (_, _, _, _, _, runner), tries in lanes.items():
        runner_lanes[runner].append(tries)

    runners_out: dict[str, RunnerDiagnosis] = {}
    overall_interval_values: dict[str, list[float]] = {name: [] for name in ALL_INTERVALS}
    overall_interval_cost_counts: Counter[str] = Counter()
    overall_interval_unknowns: dict[str, Counter[str]] = {name: Counter() for name in ALL_INTERVALS}
    overall_stage_lost_counts: Counter[str] = Counter()
    overall_stage_lost: Counter[str] = Counter()
    overall_unknown_seconds = 0.0
    overall_nested_only_seconds = 0.0
    overall_observed = 0

    for runner in sorted(runner_lanes):
        lane_groups = runner_lanes[runner]
        attempts = [attempt for tries in lane_groups for attempt in tries]
        total_attempts = len(attempts)
        retries = sum(len(tries) - 1 for tries in lane_groups)
        outcomes: Counter[str] = Counter()
        outcome_seconds: Counter[str] = Counter()
        stage_counts: Counter[str] = Counter()
        stage_lost_counts: Counter[str] = Counter()
        stage_lost: Counter[str] = Counter()
        milestone_cov: Counter[str] = Counter()
        attempt_durations: list[float] = []
        attempt_duration_unknowns: Counter[str] = Counter()
        first_evidence_vals: list[float] = []
        first_evidence_unknowns: Counter[str] = Counter()
        interval_vals: dict[str, list[float]] = {name: [] for name in ALL_INTERVALS}
        interval_cost_counts: Counter[str] = Counter()
        interval_unknowns: dict[str, Counter[str]] = {name: Counter() for name in ALL_INTERVALS}
        within_measured: Counter[str] = Counter()
        unknown_attempt_secs = 0.0
        nested_only_secs = 0.0
        observed_count = 0
        stop_reply_counts: Counter[str] = Counter()
        failure_counts: Counter[LaunchFailureClass] = Counter()
        attempt_stop_replies: list[AttemptStopReply] = []
        attempt_starts: list[AttemptStart] = []
        observed_starts: list[ObservedStart] = []

        for attempt in attempts:
            outcomes[attempt.outcome] += 1
            duration = (
                attempt.end - attempt.start
                if attempt.end is not None and attempt.start is not None
                else None
            )
            if duration is not None:
                outcome_seconds[attempt.outcome] += duration
                attempt_durations.append(duration)
            else:
                attempt_duration_unknowns[f"unknown:{attempt.outcome}"] += 1

            entry = progress_index.get((attempt.id, attempt.runner))
            progress = _progress_before_cutoff(
                attempt,
                entry,
                until=stop_epoch,
                activity_observable_runners=observable_runners,
            )
            if attempt.launch_failed:
                failure = _launch_failure(progress, by_lane[attempt.id].values(), failures, stop_epoch)
                failure_counts[failure] += 1
            if progress is None:
                stage = "unobserved"
                diagnosed_intervals = None
                stop_reply_class: StopReplyClass = "unknown"
                stop_observed_at: str | None = None
                attempt_no: int | None = None
                for name in ALL_INTERVALS:
                    interval_unknowns[name]["unknown:no-progress"] += 1
                    overall_interval_unknowns[name]["unknown:no-progress"] += 1
            else:
                observed_count += 1
                diag = diagnose(progress)
                stage = diag.stage
                diagnosed_intervals = diag.intervals
                stop_reply_class = diag.stop_reply
                stop_observed_at = (
                    None if diag.stop_observed_at is None else _iso_utc_epoch(diag.stop_observed_at)
                )
                attempt_no = progress.attempt.attempt
                for milestone in progress.observed:
                    milestone_cov[milestone.name] += 1
                for name in ALL_INTERVALS:
                    value = diag.intervals[name]
                    if isinstance(value, float):
                        interval_vals[name].append(value)
                        overall_interval_values[name].append(value)
                        if value > 0:
                            interval_cost_counts[name] += 1
                            overall_interval_cost_counts[name] += 1
                    else:
                        interval_unknowns[name][value] += 1
                        overall_interval_unknowns[name][value] += 1

            stop_reply_counts[stop_reply_class] += 1
            attempt_stop_replies.append(
                AttemptStopReply(
                    attempt=attempt_no,
                    outcome=attempt.outcome,
                    stage=stage,
                    reply_class=stop_reply_class,
                    observed_at=stop_observed_at,
                )
            )

            attempt_starts.append(
                _attempt_start(stage, progress, starts.get((attempt.id, attempt.runner)), stop_epoch)
            )
            if heartbeats is not None:
                observed_starts.append(
                    _observed_start(None if entry is None else entry[0], heartbeats, attempt_starts[-1], stop_epoch)
                )
            stage_counts[stage] += 1
            if duration is not None and attempt.outcome in _LOST_OUTCOMES:
                stage_lost[stage] += duration
                overall_stage_lost[stage] += duration
                if duration > 0:
                    stage_lost_counts[stage] += 1
                    overall_stage_lost_counts[stage] += 1

            fe_val, fe_unknown = _first_evidence_seconds(attempt, progress)
            if fe_val is not None:
                first_evidence_vals.append(fe_val)
            elif fe_unknown is not None:
                first_evidence_unknowns[fe_unknown] += 1

            overlaps, rem_unknown, nested_only = _within_attempt_overlaps(attempt, progress, diagnosed_intervals)
            for name, secs in overlaps.items():
                within_measured[name] += secs
            unknown_attempt_secs += rem_unknown
            nested_only_secs += nested_only

        overall_observed += observed_count
        overall_unknown_seconds += unknown_attempt_secs
        overall_nested_only_seconds += nested_only_secs
        lost_secs = sum(outcome_seconds.get(o, 0.0) for o in _LOST_OUTCOMES)
        interval_dists = {
            name: _distribution(interval_vals[name], total_attempts, interval_unknowns[name])
            for name in ALL_INTERVALS
        }
        runner_finding = _assess_delay_concentration(
            total_attempts=total_attempts,
            observed_attempts=observed_count,
            intervals=interval_dists,
            interval_cost_counts=interval_cost_counts,
            unknown_attempt_seconds=unknown_attempt_secs,
            nested_only_seconds=nested_only_secs,
            stage_lost_counts=stage_lost_counts,
            stage_lost_seconds=stage_lost,
            lost_attempt_seconds=lost_secs,
            min_samples=min_concentration_samples,
            concentration_threshold=concentration_threshold,
        )
        runners_out[runner] = RunnerDiagnosis(
            runner=runner,
            lanes=len(lane_groups),
            attempts=total_attempts,
            retries=retries,
            attempt_outcomes={k: outcomes[k] for k in OUTCOMES if outcomes.get(k, 0)},
            attempt_seconds={k: outcome_seconds[k] for k in OUTCOMES if outcome_seconds.get(k, 0.0)},
            lost_attempt_seconds=lost_secs,
            observed_attempts=observed_count,
            unobserved_attempts=total_attempts - observed_count,
            stage_counts={s: stage_counts[s] for s in STAGES if stage_counts.get(s, 0)},
            stage_lost_seconds={s: stage_lost[s] for s in STAGES if stage_lost.get(s, 0.0)},
            milestone_coverage={m.name: milestone_cov.get(m.name, 0) for m in Milestone},
            attempt_duration=_distribution(attempt_durations, total_attempts, attempt_duration_unknowns),
            time_to_first_evidence=_distribution(first_evidence_vals, total_attempts, first_evidence_unknowns),
            intervals=interval_dists,
            within_attempt_measured_seconds={
                name: within_measured[name]
                for name, _, _ in _WITHIN_ATTEMPT_INTERVALS
                if within_measured.get(name, 0.0)
            },
            unknown_attempt_seconds=unknown_attempt_secs,
            delay_finding=runner_finding,
            launch_failures=_launch_failure_breakdown(failure_counts, sum(a.launch_failed for a in attempts)),
            stop_reply_counts={cls: stop_reply_counts[cls] for cls in STOP_REPLY_CLASSES},
            attempt_stop_replies=tuple(
                sorted(
                    attempt_stop_replies,
                    key=lambda r: (
                        r.observed_at is None,
                        r.observed_at or "",
                        r.reply_class,
                        r.attempt is None,
                        r.attempt or 0,
                        r.outcome,
                        r.stage,
                    ),
                )
            ),
            attempt_starts=tuple(attempt_starts),
            observed_starts=None if heartbeats is None else tuple(observed_starts),
        )

    overall_intervals = {
        name: _distribution(
            overall_interval_values[name],
            reconciliation.attempts,
            overall_interval_unknowns[name],
        )
        for name in ALL_INTERVALS
    }
    overall_finding = _assess_delay_concentration(
        total_attempts=reconciliation.attempts,
        observed_attempts=overall_observed,
        intervals=overall_intervals,
        interval_cost_counts=overall_interval_cost_counts,
        unknown_attempt_seconds=overall_unknown_seconds,
        nested_only_seconds=overall_nested_only_seconds,
        stage_lost_counts=overall_stage_lost_counts,
        stage_lost_seconds=overall_stage_lost,
        lost_attempt_seconds=reconciliation.lost_attempt_seconds,
        min_samples=min_concentration_samples,
        concentration_threshold=concentration_threshold,
    )
    cases = canonical_recovery_cases() if recovery_cases is None else tuple(recovery_cases)
    replays = replay_recovery(cases)
    slow_warning = (
        None
        if slow_warning_seconds is None
        else _assess_slow_attempts(
            [attempt.id for tries in lanes.values() for attempt in tries],
            by_lane,
            progress_variants,
            cutoff=until,
            threshold=slow_warning_seconds,
            activity_observable_runners=observable_runners,
        )
    )
    return LaneDiagnosisReport(
        project=repo,
        since=_iso_utc(since),
        until=_iso_utc(until),
        census=census,
        reconciliation=reconciliation,
        runners=runners_out,
        delay_finding=overall_finding,
        recovery_replays=replays,
        slow_warning=slow_warning,
        launch_spacing=(
            None
            if launch_spacing_seconds is None
            else _assess_launch_spacing(
                resolved, by_lane, progress_variants, since, until, launch_spacing_seconds, observable_runners,
            )
        ),
        pool_breakdown=(
            _assess_pool_breakdown(resolved, by_lane, progress_variants, members, since, until, observable_runners)
            if pool_breakdown
            else None
        ),
    )


def _read_json_records(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text[0] == "[":
        data = json.loads(text)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValueError(f"{path}: expected a JSON array of objects")
        return data
    if text[0] == "{" and "\n" not in text:
        return [json.loads(text)]
    records: list[dict] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        item = json.loads(stripped)
        if not isinstance(item, dict):
            raise ValueError(f"{path}:{line_no}: expected a JSON object")
        records.append(item)
    return records


def load_observations(path: Path) -> list[dict]:
    return _read_json_records(path)


def _query_qa_lanes(
    uri: str,
    *,
    repo: str,
    recover_journal: bool = False,
    require_schema: bool = False,
) -> tuple[bool, list[sqlite3.Row]]:
    conn = sqlite3.connect(uri, uri=True)
    try:
        if recover_journal:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        conn.execute("PRAGMA query_only = ON")
        conn.row_factory = sqlite3.Row
        lane_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(qa_lanes)")}
        if not lane_cols:
            if require_schema:
                raise sqlite3.OperationalError("qa_lanes table is missing")
            return False, []
        has_activity = "activity_polls" in lane_cols
        activity_expr = "l.activity_polls" if has_activity else "NULL AS activity_polls"
        launch_expr = "l.launch_called_at" if "launch_called_at" in lane_cols else "NULL"
        agent_expr = "length(trim(l.agent_id)) > 0" if "agent_id" in lane_cols else "NULL"
        attempt_expr = "l.attempt" if "attempt" in lane_cols else "NULL"
        rows = conn.execute(
            f"""
            SELECT
                l.lane_id,
                l.run_id,
                r.repo,
                r.ticket_id AS pr,
                l.kind,
                l.slice,
                r.head AS head,
                l.runner,
                l.started_at,
                l.finished_at,
                l.state,
                l.reason,
                {launch_expr} AS launch_called_at,
                {agent_expr} AS has_agent_id,
                {attempt_expr} AS attempt,
                {activity_expr}
            FROM qa_lanes AS l
            JOIN qa_runs AS r ON r.run_id = l.run_id
            WHERE lower(r.repo) = lower(?)
            ORDER BY l.started_at, l.lane_id
            """,
            (repo,),
        ).fetchall()
        return has_activity, rows
    finally:
        conn.close()


def load_observations_from_db(
    db_path: Path, *, repo: str, until: datetime, require_schema: bool = False,
) -> list[dict]:
    until_epoch = _epoch(until)
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"database snapshot not found: {db_path}")
    wal_path = Path(f"{resolved}-wal")
    shm_path = Path(f"{resolved}-shm")
    journal_path = Path(f"{resolved}-journal")
    if wal_path.exists() or shm_path.exists() or journal_path.exists():
        with tempfile.TemporaryDirectory(prefix="qa-lane-health-db-") as tmp:
            copy_path = Path(tmp) / resolved.name
            shutil.copyfile(resolved, copy_path)
            if wal_path.exists():
                shutil.copyfile(wal_path, Path(f"{copy_path}-wal"))
            if journal_path.exists():
                shutil.copyfile(journal_path, Path(f"{copy_path}-journal"))
            uri = copy_path.as_uri() if journal_path.exists() else f"{copy_path.as_uri()}?mode=ro"
            has_activity, rows = _query_qa_lanes(
                uri, repo=repo, recover_journal=journal_path.exists(), require_schema=require_schema,
            )
    else:
        has_activity, rows = _query_qa_lanes(
            f"{resolved.as_uri()}?mode=ro&immutable=1", repo=repo, require_schema=require_schema,
        )
    if not rows:
        return []

    observations: list[dict] = []
    for row in rows:
        started_at = _finite_float(row["started_at"])
        finished_at = _finite_float(row["finished_at"])
        state = str(row["state"])
        if finished_at is not None:
            at: float | None = finished_at
        elif state in ("pending", "launching", "running"):
            at = max(started_at, until_epoch - 1e-6) if started_at is not None and started_at < until_epoch else started_at
        else:
            at = None
        entry: dict[str, object] = {
            "lane_id": str(row["lane_id"]),
            "run_id": str(row["run_id"]),
            "repo": str(row["repo"]),
            "pr": row["pr"],
            "kind": str(row["kind"]),
            "slice": row["slice"],
            "head": str(row["head"]),
            "runner": str(row["runner"]),
            "started_at": started_at,
            "timing_source": "qa_lanes",
            "launch_called_at": _finite_float(row["launch_called_at"]),
            "has_agent_id": bool(row["has_agent_id"]),
            "attempt": row["attempt"],
            "state": str(row["state"]),
            "reason": row["reason"],
            "at": at,
        }
        if finished_at is not None:
            entry["finished_at"] = finished_at
        if any(
            row[key] is not None and _finite_float(row[key]) is None
            for key in ("started_at", "finished_at", "launch_called_at")
        ):
            entry["lifecycle_unreadable"] = True
        if has_activity:
            entry["activity_polls"] = row["activity_polls"]
        observations.append(entry)
    return observations


def load_progress(path: Path) -> list[dict]:
    if path.is_dir():
        records: list[dict] = []
        for child in sorted(path.glob("*.json")):
            if not child.is_file():
                continue
            try:
                raw = json.loads(child.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict):
                records.append(raw)
        return records
    return _read_json_records(path)


def load_heartbeats(progress: Path) -> list[dict]:
    directory = progress / "heartbeat"
    return load_progress(directory) if directory.is_dir() else []


def _parse_check(raw: object) -> Check | None:
    if not isinstance(raw, Mapping) or not isinstance(raw.get("ok"), bool):
        return None
    detail = raw.get("detail")
    if not isinstance(detail, str):
        return None
    return Check(raw["ok"], detail)


def _parse_checks(raw: Mapping[str, object] | None) -> LaneChecks | None:
    if raw is None:
        return None
    boot = _parse_check(raw.get("boot"))
    fixture = _parse_check(raw.get("fixture"))
    artifact = _parse_check(raw.get("artifact"))
    app_raw = raw.get("app")
    app = (
        ScenarioResult(
            id=str(app_raw["id"]),
            result=app_raw["result"],
            observed=str(app_raw["observed"]),
            cause=app_raw.get("cause"),
        )
        if isinstance(app_raw, Mapping)
        else None
    )
    return LaneChecks(boot=boot, fixture=fixture, app=app, artifact=artifact)


def _parse_failure(raw: Mapping[str, object]) -> QaFailure:
    return QaFailure(
        id=str(raw["id"]),
        head=str(raw["head"]),
        cause=raw["cause"],
        setup=raw.get("setup"),
    )


def load_recovery_cases(path: Path) -> tuple[RecoveryCase, ...]:
    cases: list[RecoveryCase] = []
    for raw in _read_json_records(path):
        required_raw = raw.get("required")
        required = frozenset(required_raw) if required_raw is not None else DEFAULT_REQUIRED_CHECKS
        attempts_left_raw = raw.get("attempts_left", 1)
        attempts_left = attempts_left_raw if type(attempts_left_raw) is int else 0
        doctor_ok_raw = raw.get("doctor_ok")
        doctor_ok = doctor_ok_raw if isinstance(doctor_ok_raw, bool) else None
        cases.append(
            RecoveryCase(
                case_id=str(raw["case_id"]),
                label=str(raw.get("label", raw["case_id"])),
                head=str(raw["head"]),
                current=_parse_failure(raw["current"]) if raw.get("current") else None,
                history=tuple(_parse_failure(item) for item in raw.get("history", ())),
                proof=raw.get("proof") is True,
                attempts_left=attempts_left,
                required=required,
                doctor_ok=doctor_ok,
                doctor_detail=raw.get("doctor_detail"),
                stage=raw.get("stage"),
                outcome=raw.get("outcome"),
                head_checks=_parse_checks(raw.get("head_checks")),
                base_checks=_parse_checks(raw.get("base_checks")),
                evidence=str(raw.get("evidence", "")),
            )
        )
    return tuple(cases)


def _fmt_dist(dist: DurationDistribution) -> str:
    base = f"n={dist.sample_size}/{dist.total_attempts}"
    if dist.sample_size > 0:
        stats = (
            f"min={dist.min_seconds:g}s p50={dist.p50_seconds:g}s "
            f"p90={dist.p90_seconds:g}s max={dist.max_seconds:g}s total={dist.total_seconds:g}s"
        )
        parts = [base, stats]
    else:
        parts = [base, "unobserved"]
    if dist.unknown_counts:
        unknowns = ", ".join(f"{k}={v}" for k, v in dist.unknown_counts.items())
        parts.append(f"unknown[{unknowns}]")
    return " | ".join(parts)


def render_text(report: LaneDiagnosisReport) -> str:
    rec = report.reconciliation
    status = "OK" if rec.reconciled else f"MISMATCH ({'; '.join(rec.mismatches)})"
    total_attempt_seconds = sum(rec.attempt_seconds.values())
    lines = [
        f"QA Lane Health Diagnosis: {report.project} [{report.since}, {report.until})",
        (
            f"Census reconciliation: {status} "
            f"({rec.lanes} lanes, {rec.attempts} attempts, {rec.retries} retries, "
            f"{total_attempt_seconds:g}s timed attempt time, "
            f"{rec.lost_attempt_seconds:g}s lost non-product time, "
            f"{rec.untimed_attempts} untimed attempts)"
        ),
        "",
        "Census:",
    ]
    census_text = render_census(report.census).strip()
    if census_text:
        lines.extend(f"  {line}" for line in census_text.splitlines())
    else:
        lines.append("  (no attempts in window)")

    lines.extend(["", "Overall delay finding:"])
    finding = report.delay_finding
    if finding.status == "concentrated":
        lines.append(
            f"  concentrated ({finding.kind}): stage={finding.stage} "
            f"measured_cost={finding.measured_cost_seconds:g}s n={finding.sample_size}/{finding.total_attempts} "
            f"share={finding.share:.1%} — {finding.reason}"
        )
    else:
        lines.append(f"  withheld: {finding.reason}")

    lines.extend(["", "Per-runner diagnosis:"])
    if not report.runners:
        lines.append("  (no runners in window)")
    for name, runner in report.runners.items():
        measured_within = sum(runner.within_attempt_measured_seconds.values())
        timed_total = sum(runner.attempt_seconds.values())
        lines.append(
            f"  {name}: {runner.lanes} lanes, {runner.attempts} attempts, {runner.retries} retries, "
            f"progress coverage {runner.observed_attempts}/{runner.attempts} "
            f"({runner.unobserved_attempts} unobserved), lost={runner.lost_attempt_seconds:g}s"
        )
        stages = ", ".join(f"{s}={c}/{runner.attempts}" for s, c in runner.stage_counts.items())
        lines.append(f"    stages: {stages or 'none'}")
        milestones = ", ".join(f"{m}={c}/{runner.attempts}" for m, c in runner.milestone_coverage.items())
        lines.append(f"    milestones: {milestones}")
        failures = runner.launch_failures
        if failures.total:
            lines.append(f"    launch failures={failures.total}  {_counts(failures.by_phase)}")
            lines.append(f"    launch failure classes  {_counts(failures.by_class)}")
        stop_replies = ", ".join(
            f"{cls}={count}/{runner.attempts}" for cls, count in runner.stop_reply_counts.items() if count
        )
        lines.append(f"    stop replies: {stop_replies or 'none'}")
        for entry in runner.attempt_stop_replies:
            attempt_label = "?" if entry.attempt is None else str(entry.attempt)
            observed_label = "unknown" if entry.observed_at is None else entry.observed_at
            lines.append(
                f"    stop reply: attempt={attempt_label} class={entry.reply_class} "
                f"observed_at={observed_label} stage={entry.stage} outcome={entry.outcome}"
            )
        for start in runner.attempt_starts:
            lines.append(
                f"    start: attempt={'?' if start.attempt is None else start.attempt} class={start.start_class} "
                f"last_evidence_at={start.last_evidence_at or 'unknown'} stage={start.stage}"
            )
        for seen in runner.observed_starts or ():
            lines.append(
                f"    observed: attempt={'?' if seen.attempt is None else seen.attempt} offer={seen.offer} "
                f"channel={seen.channel} first_seen_at={seen.first_seen_at or 'none'} execution={seen.execution} "
                f"class={seen.start_class or 'unknown'} last_evidence_at={seen.last_evidence_at or 'unknown'}"
            )
        lines.append(f"    attempt duration: {_fmt_dist(runner.attempt_duration)}")
        lines.append(f"    time to first evidence: {_fmt_dist(runner.time_to_first_evidence)}")
        lines.append(
            f"    attempt time accounting: {measured_within:g}s measured in-stage + "
            f"{runner.unknown_attempt_seconds:g}s unknown = {timed_total:g}s timed"
        )
        for interval_name in ALL_INTERVALS:
            lines.append(f"    interval {interval_name}: {_fmt_dist(runner.intervals[interval_name])}")
        rf = runner.delay_finding
        if rf.status == "concentrated":
            lines.append(
                f"    delay finding: concentrated ({rf.kind}) stage={rf.stage} "
                f"cost={rf.measured_cost_seconds:g}s n={rf.sample_size}/{rf.total_attempts}"
            )
        else:
            lines.append(f"    delay finding: {rf.reason}")

    lines.extend(["", "Bounded recovery advice replay:"])
    for entry in report.recovery_replays:
        req = ",".join(sorted(entry.required))
        hc = f" health_check={entry.health_check!r}" if entry.health_check else ""
        lines.append(
            f"  {entry.case_id}: action={entry.action} repeats={entry.repeats} owner={entry.owner} "
            f"cause={entry.cause} doctor={entry.doctor_status} required=[{req}]{hc}"
        )
        lines.append(f"    evidence: {entry.evidence}")
        lines.append(f"    reason: {entry.reason}")
    if report.slow_warning is not None:
        lines.extend(["", *_render_slow_warning(report.slow_warning)])
    if report.launch_spacing is not None:
        lines.extend(["", *_render_launch_spacing(report.launch_spacing)])
    if report.pool_breakdown is not None:
        lines.extend(["", *_render_pool_breakdown(report.pool_breakdown)])
    return "\n".join(lines) + "\n"


def _counts(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in counts.items() if v)


def _render_launch_spacing(spacing: LaunchSpacingReport) -> list[str]:
    lines = [
        f"Launch spacing (opt-in): launches within {spacing.spacing_seconds:g}s, "
        f"window [{spacing.since}, {spacing.until})"
    ]
    if not spacing.providers:
        lines.append("  (no cloud attempts in window)")
    for runner, provider in spacing.providers.items():
        lines.append(
            f"  {runner}: {provider.in_window_attempts} in window, {provider.accepted_attempts} accepted, "
            f"{provider.unobserved_launch_time_peers} without a unique launch time"
        )
        lines.append(f"    status: {_counts(provider.status_counts) or 'none'}")
        for stratum, cells in provider.strata.items():
            for status, cell in cells.items():
                if not cell.attempts:
                    continue
                line = f"    {stratum}/{status} {cell.attempts}: {_counts(cell.outcomes)}"
                if any(cell.timeouts.values()):
                    line += f" | timeouts: {_counts(cell.timeouts)}"
                lines.append(line)
    return lines


def _render_reconciled(label: str, row: Reconciled) -> str:
    rate = "n/a" if row.rate is None else f"{row.rate:.1%}"
    line = f"{label} {row.reported}/{row.settled} settled reported ({rate}); timed-out {row.timed_out}"
    if row.timed_out:
        line += f" ({_counts(row.timeouts)})"
    return line + f", failed {row.failed}; cancelled {row.cancelled}, active {row.active}, unknown {row.unknown}"


def _render_pool_breakdown(breakdown: PoolBreakdownReport) -> list[str]:
    lines = [
        f"Pool breakdown (opt-in): reported over settled launches and accepted launches, "
        f"window [{breakdown.since}, {breakdown.until})"
    ]
    if not breakdown.providers:
        lines.append("  (no cloud attempts in window)")
    for runner, provider in breakdown.providers.items():
        lines.append(f"  {runner} total: provider-confirmed starts {provider.totals.provider_confirmed_start}")
        lines.append(_render_reconciled("    launches", provider.totals.launches))
        lines.append(_render_reconciled("    accepted", provider.totals.accepted))
        for stratum, buckets in provider.strata.items():
            for member, table in buckets.items():
                lines.append(_render_reconciled(f"    {stratum}/{member} launches", table.launches))
                lines.append(_render_reconciled(f"    {stratum}/{member} accepted", table.accepted))
    return lines


def _render_slow_warning(warning: SlowAttemptWarning) -> list[str]:
    lines = [
        f"Slow attempt warning (opt-in): alert {warning.threshold_seconds:g}s after acceptance, "
        f"cutoff {warning.cutoff}, {warning.attempts} attempts"
    ]
    for status in WARNING_STATUSES:
        outcomes = warning.outcomes_by_status.get(status, {})
        labels = _FLAGGED_VERDICTS if status == "flagged" else {}
        line = f"  {status} {warning.status_counts[status]}/{warning.attempts}"
        if outcomes:
            line += ": " + ", ".join(f"{labels.get(o, o)}={c}" for o, c in outcomes.items())
        stages = warning.stages_by_status.get(status)
        if stages:
            line += " | stages: " + ", ".join(f"{s}={c}" for s, c in stages.items())
        lines.append(line)
    return lines


def _dist_to_dict(dist: DurationDistribution) -> dict[str, object]:
    return {
        "sample_size": dist.sample_size,
        "total_attempts": dist.total_attempts,
        "total_seconds": dist.total_seconds,
        "min_seconds": dist.min_seconds,
        "p50_seconds": dist.p50_seconds,
        "p90_seconds": dist.p90_seconds,
        "max_seconds": dist.max_seconds,
        "unknown_counts": dict(dist.unknown_counts),
    }


def _finding_to_dict(finding: DelayFinding) -> dict[str, object]:
    return {
        "status": finding.status,
        "kind": finding.kind,
        "stage": finding.stage,
        "measured_cost_seconds": finding.measured_cost_seconds,
        "sample_size": finding.sample_size,
        "total_attempts": finding.total_attempts,
        "share": finding.share,
        "reason": finding.reason,
    }


def report_to_dict(report: LaneDiagnosisReport) -> dict[str, object]:
    payload: dict[str, object] = {
        "project": report.project,
        "since": report.since,
        "until": report.until,
        "reconciliation": {
            "reconciled": report.reconciliation.reconciled,
            "lanes": report.reconciliation.lanes,
            "attempts": report.reconciliation.attempts,
            "retries": report.reconciliation.retries,
            "timed_lanes": report.reconciliation.timed_lanes,
            "lane_seconds": report.reconciliation.lane_seconds,
            "attempt_outcomes": dict(report.reconciliation.attempt_outcomes),
            "attempt_seconds": dict(report.reconciliation.attempt_seconds),
            "lost_attempt_seconds": report.reconciliation.lost_attempt_seconds,
            "untimed_attempts": report.reconciliation.untimed_attempts,
            "mismatches": list(report.reconciliation.mismatches),
        },
        "delay_finding": _finding_to_dict(report.delay_finding),
        "runners": {
            name: {
                "runner": r.runner,
                "lanes": r.lanes,
                "attempts": r.attempts,
                "retries": r.retries,
                "attempt_outcomes": dict(r.attempt_outcomes),
                "attempt_seconds": dict(r.attempt_seconds),
                "lost_attempt_seconds": r.lost_attempt_seconds,
                "observed_attempts": r.observed_attempts,
                "unobserved_attempts": r.unobserved_attempts,
                "stage_counts": dict(r.stage_counts),
                "stage_lost_seconds": dict(r.stage_lost_seconds),
                "milestone_coverage": dict(r.milestone_coverage),
                "attempt_duration": _dist_to_dict(r.attempt_duration),
                "time_to_first_evidence": _dist_to_dict(r.time_to_first_evidence),
                "intervals": {k: _dist_to_dict(v) for k, v in r.intervals.items()},
                "within_attempt_measured_seconds": dict(r.within_attempt_measured_seconds),
                "unknown_attempt_seconds": r.unknown_attempt_seconds,
                "delay_finding": _finding_to_dict(r.delay_finding),
                "launch_failures": asdict(r.launch_failures),
                "stop_reply_counts": dict(r.stop_reply_counts),
                "attempt_stop_replies": [asdict(entry) for entry in r.attempt_stop_replies],
                "attempt_starts": [asdict(entry) for entry in r.attempt_starts],
            }
            for name, r in report.runners.items()
        },
        "recovery_replays": [
            {
                "case_id": entry.case_id,
                "label": entry.label,
                "cause": entry.cause,
                "action": entry.action,
                "owner": entry.owner,
                "repeats": entry.repeats,
                "health_check": entry.health_check,
                "doctor_status": entry.doctor_status,
                "required": sorted(entry.required),
                "evidence": entry.evidence,
                "reason": entry.reason,
            }
            for entry in report.recovery_replays
        ],
    }
    for name, r in report.runners.items():
        if r.observed_starts is not None:
            payload["runners"][name]["observed_starts"] = [asdict(entry) for entry in r.observed_starts]
    if report.slow_warning is not None:
        warning = report.slow_warning
        payload["slow_warning"] = {
            "threshold_seconds": warning.threshold_seconds,
            "cutoff": warning.cutoff,
            "attempts": warning.attempts,
            "status_counts": dict(warning.status_counts),
            "outcomes_by_status": {k: dict(v) for k, v in warning.outcomes_by_status.items()},
            "stages_by_status": {k: dict(v) for k, v in warning.stages_by_status.items()},
        }
    if report.launch_spacing is not None:
        payload["launch_spacing"] = asdict(report.launch_spacing)
    if report.pool_breakdown is not None:
        payload["pool_breakdown"] = asdict(report.pool_breakdown)
    return payload
