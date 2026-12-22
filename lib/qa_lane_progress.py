from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from enum import IntEnum, StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Literal, get_args

from lib.qa_storage import UPLOAD_OUTCOMES, UPLOAD_TARGETS, Heartbeat

_LOGGER = logging.getLogger(__name__)

Stage = Literal[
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
]

ObserverState = Literal["available", "unavailable"]
ClosingStatus = Literal["absent", "incomplete", "failed", "unrecorded"]

UnknownReason = Literal[
    "unknown:not-reported",
    "unknown:not-observable",
    "unknown:not-recorded",
    "unknown:implied",
    "unknown:not-reached",
]

IntervalValue = float | UnknownReason

BRIEF_REFUSED = "launch-failed:BriefTooLarge"


class LaunchFailureClass(StrEnum):
    CONFIG = "config"
    CHECKOUT = "checkout"
    WORKSPACE_REFUSED = "workspace-refused"
    SIGNIN_REFUSED = "signin-refused"
    CLI_REJECTED = "cli-rejected"
    NO_REPLY = "no-reply"
    UNKNOWN = "unknown"


LAUNCH_FAILURE_PHASE = MappingProxyType({
    LaunchFailureClass.CONFIG: "pre-invocation",
    LaunchFailureClass.CHECKOUT: "pre-invocation",
    LaunchFailureClass.WORKSPACE_REFUSED: "pre-invocation",
    LaunchFailureClass.SIGNIN_REFUSED: "possibly-submitted",
    LaunchFailureClass.CLI_REJECTED: "possibly-submitted",
    LaunchFailureClass.NO_REPLY: "possibly-submitted",
    LaunchFailureClass.UNKNOWN: "unknown",
})


class UnresolvedCause(StrEnum):
    CLI_TIMEOUT = "cli-timeout"
    TRANSPORT_LOST = "transport-lost"
    SUBMISSION_UNRESOLVED = "submission-unresolved"
    UNKNOWN = "unknown"


StopReplyClass = Literal["acknowledged", "already-ended", "missing-session", "refused", "unknown"]
STOP_REPLY_CLASSES: tuple[StopReplyClass, ...] = (
    "acknowledged",
    "already-ended",
    "missing-session",
    "refused",
    "unknown",
)
CONFIRMED_STOP_REPLY_CLASSES: frozenset[StopReplyClass] = frozenset({
    "acknowledged",
    "already-ended",
    "missing-session",
})

LEGACY_SERIALIZED_KEYS: frozenset[str] = frozenset({
    "lane_id",
    "run_id",
    "attempt",
    "runner",
    "reached",
    "observed",
})

_OBSERVER_KEYS = LEGACY_SERIALIZED_KEYS | {"observer"}
SERIALIZED_KEYS: frozenset[str] = _OBSERVER_KEYS | {"activity_observable"}
_POOL_MEMBER_KEYS: frozenset[str] = SERIALIZED_KEYS | {"pool_member"}
STOP_KEYS: frozenset[str] = frozenset({"stop_reply", "stop_observed_at"})
_STOP_SERIALIZED_KEYS: frozenset[str] = SERIALIZED_KEYS | STOP_KEYS
_POOL_MEMBER_STOP_KEYS: frozenset[str] = _POOL_MEMBER_KEYS | STOP_KEYS
POOL_MEMBER = re.compile(r"^[0-9a-f]{10}\.[0-9a-f]{10}$")
START_KEYS: frozenset[str] = frozenset({
    "heartbeat_at", "uploads", "provider_state", "provider_state_at", "startup_offer",
})
CHECKS_KEYS: frozenset[str] = frozenset({"checks", "checks_receipt"})
CHECKS_RECEIPT_KEYS: frozenset[str] = frozenset({"outcome", "tools", "files", "deps", "setting"})
CHECKS_MAX_ITEMS = 16
_CHECKS_BITS = re.compile(r"[01]{0,16}")

ChecksState = Literal["recorded", "absent", "malformed", "unavailable", "not-offered", "unknown"]
CHECKS_STATES: tuple[ChecksState, ...] = get_args(ChecksState)
ChecksOutcome = Literal["ok", "blocked"]
CHECKS_OUTCOMES: tuple[ChecksOutcome, ...] = get_args(ChecksOutcome)
ChecksDeps = Literal["present", "absent", "unchecked"]
CHECKS_DEPS: tuple[ChecksDeps, ...] = get_args(ChecksDeps)
ChecksSetting = Literal["true", "false", "unknown"]
CHECKS_SETTINGS: tuple[ChecksSetting, ...] = get_args(ChecksSetting)

ProviderStateName = Literal["queued", "running", "finished", "failed", "not-started"]
PROVIDER_STATES: tuple[ProviderStateName, ...] = get_args(ProviderStateName)
StartClass = Literal["never-started", "start-unconfirmed", "started-then-stalled", "started"]
StartupOffer = Literal["requested", "omitted:argument-cap", "not-offered", "unknown"]
STARTUP_OFFERS: tuple[StartupOffer, ...] = get_args(StartupOffer)
StartupEvidence = Literal[
    "confirmed", "omitted", "not-offered", "read-empty", "rejected", "unreadable", "interrupted", "unknown",
]
STARTUP_EVIDENCE_CLASSES: tuple[StartupEvidence, ...] = get_args(StartupEvidence)
RetentionStatus = Literal["complete", "incomplete"]

_OBSERVER_PRIORITY: Mapping[ObserverState | None, int] = MappingProxyType({
    "available": 0,
    None: 1,
    "unavailable": 2,
})


class Milestone(IntEnum):
    LAUNCH_CALLED = 1
    RUNNER_ACCEPTED = 2
    FIRST_ACTIVITY = 3
    CHECKOUT_STARTED = 4
    CHECKOUT_DONE = 5
    BOOT_REFUSED = 6
    BOOT_STARTED = 7
    APP_READY = 8
    DOCTOR_FAILED = 9
    DOCTOR_PASSED = 10
    CHECKPOINT = 11
    BUNDLE = 12


_MILESTONES_BY_NAME: Mapping[str, Milestone] = MappingProxyType({m.name: m for m in Milestone})

_STARTUP_STAGE_BY_MILESTONE: Mapping[Milestone, Stage] = MappingProxyType({
    Milestone.CHECKOUT_STARTED: "checkout-in-progress",
    Milestone.CHECKOUT_DONE: "checkout-without-boot",
    Milestone.BOOT_REFUSED: "boot-refused",
    Milestone.BOOT_STARTED: "boot-without-ready",
    Milestone.APP_READY: "ready-without-doctor",
    Milestone.DOCTOR_FAILED: "doctor-failed",
    Milestone.DOCTOR_PASSED: "doctor-without-checkpoint",
})

_STARTUP_MILESTONES: frozenset[Milestone] = frozenset(_STARTUP_STAGE_BY_MILESTONE)


@dataclass(frozen=True)
class Attempt:
    lane_id: str
    run_id: str
    attempt: int
    runner: str


@dataclass(frozen=True)
class LateObservation:
    first_seen_at: float
    closing: ClosingStatus

    def __post_init__(self) -> None:
        object.__setattr__(self, "first_seen_at", _finite_float(self.first_seen_at))
        if self.closing not in get_args(ClosingStatus):
            raise ValueError("invalid closing status")


@dataclass(frozen=True)
class ProviderState:
    state: ProviderStateName
    observed_at: float

    def __post_init__(self) -> None:
        if self.state not in PROVIDER_STATES:
            raise ValueError("invalid provider state")
        object.__setattr__(self, "observed_at", _finite_float(self.observed_at))


def provider_state(state: object, observed_at: object) -> ProviderState | None:
    try:
        return ProviderState(state, observed_at)
    except ValueError:
        return None


@dataclass(frozen=True)
class Upload:
    at: float
    outcome: str

    def __post_init__(self) -> None:
        if self.outcome not in UPLOAD_OUTCOMES:
            raise ValueError("invalid upload outcome")
        object.__setattr__(self, "at", _finite_float(self.at))


@dataclass(frozen=True)
class CheckoutChecks:
    outcome: ChecksOutcome
    tools: str
    files: str
    deps: ChecksDeps
    setting: ChecksSetting

    def __post_init__(self) -> None:
        if type(self.outcome) is not str or self.outcome not in CHECKS_OUTCOMES:
            raise ValueError("invalid checks outcome")
        if type(self.tools) is not str or not _CHECKS_BITS.fullmatch(self.tools):
            raise ValueError("invalid checks tools")
        if type(self.files) is not str or not _CHECKS_BITS.fullmatch(self.files):
            raise ValueError("invalid checks files")
        if len(self.tools) + len(self.files) > CHECKS_MAX_ITEMS:
            raise ValueError("checks items exceed bound")
        if type(self.deps) is not str or self.deps not in CHECKS_DEPS:
            raise ValueError("invalid checks deps")
        if type(self.setting) is not str or self.setting not in CHECKS_SETTINGS:
            raise ValueError("invalid checks setting")


def _validate_checks(checks: object, receipt: object) -> None:
    if type(checks) is not str or checks not in CHECKS_STATES:
        raise ValueError("invalid checks state")
    if checks == "recorded":
        if not isinstance(receipt, CheckoutChecks):
            raise ValueError("recorded checks require CheckoutChecks payload")
    elif receipt is not None:
        raise ValueError("checks receipt requires recorded state")


@dataclass(frozen=True)
class LaneProgress:
    attempt: Attempt
    reached: Milestone | None = None
    observed: Mapping[Milestone, float] = field(default_factory=lambda: MappingProxyType({}))
    activity_observable: bool = True
    observer: ObserverState | None = "available"
    pool_member: str | None = None
    stop: StopReply | None = None
    launch_failure: LaunchFailureClass | None = None
    unresolved_cause: UnresolvedCause | None = None
    heartbeat_at: float | None = None
    uploads: Mapping[str, Upload] = field(default_factory=lambda: MappingProxyType({}))
    provider: ProviderState | None = None
    startup_offer: StartupOffer = "unknown"
    checks: ChecksState = "unknown"
    checks_receipt: CheckoutChecks | None = None

    def __post_init__(self) -> None:
        if self.startup_offer not in STARTUP_OFFERS:
            raise ValueError(f"invalid startup offer: {self.startup_offer!r}")
        if self.observer not in _OBSERVER_PRIORITY:
            raise ValueError(f"invalid observer state: {self.observer!r}")
        if self.stop is not None and not isinstance(self.stop, StopReply):
            raise ValueError(f"invalid stop reply: {self.stop!r}")
        if self.launch_failure is not None:
            object.__setattr__(self, "launch_failure", LaunchFailureClass(self.launch_failure))
        if self.unresolved_cause is not None:
            object.__setattr__(self, "unresolved_cause", UnresolvedCause(self.unresolved_cause))
        if not isinstance(self.observed, MappingProxyType):
            object.__setattr__(self, "observed", MappingProxyType(dict(self.observed)))
        object.__setattr__(self, "pool_member", _sanitize_pool_member(self.pool_member))
        object.__setattr__(self, "heartbeat_at", _optional_float(self.heartbeat_at))
        if not set(self.uploads) <= set(UPLOAD_TARGETS) or not all(
            isinstance(upload, Upload) for upload in self.uploads.values()
        ):
            raise ValueError("invalid uploads")
        if not isinstance(self.uploads, MappingProxyType):
            object.__setattr__(self, "uploads", MappingProxyType(dict(self.uploads)))
        if self.provider is not None and not isinstance(self.provider, ProviderState):
            raise ValueError(f"invalid provider state: {self.provider!r}")
        _validate_checks(self.checks, self.checks_receipt)


@dataclass(frozen=True)
class Diagnosis:
    stage: Stage
    intervals: Mapping[str, IntervalValue]
    stop_reply: StopReplyClass = "unknown"
    stop_observed_at: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.intervals, MappingProxyType):
            object.__setattr__(self, "intervals", MappingProxyType(dict(self.intervals)))


@dataclass(frozen=True)
class StopReply:
    reply_class: StopReplyClass
    observed_at: float

    def __post_init__(self) -> None:
        if self.reply_class not in STOP_REPLY_CLASSES:
            raise ValueError(f"invalid stop reply class: {self.reply_class!r}")
        object.__setattr__(self, "observed_at", _finite_float(self.observed_at))


def _finite_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"expected finite number, got {type(value).__name__}")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("expected finite number") from None
    if not math.isfinite(result):
        raise ValueError("expected finite number")
    return result


def _sanitize_pool_member(value: object) -> str | None:
    return value if isinstance(value, str) and POOL_MEMBER.fullmatch(value) else None


def _merge_pool_member(
    existing: str | None,
    incoming: str | None,
    *,
    accepted: bool,
) -> str | None:
    if incoming is None:
        return existing
    if existing is None:
        return None if accepted else incoming
    return existing if existing == incoming else None


def _merge_observer(
    existing: ObserverState | None,
    incoming: ObserverState | None,
) -> ObserverState | None:
    if existing not in _OBSERVER_PRIORITY:
        raise ValueError(f"invalid observer state: {existing!r}")
    if incoming not in _OBSERVER_PRIORITY:
        raise ValueError(f"invalid observer state: {incoming!r}")
    return existing if _OBSERVER_PRIORITY[existing] >= _OBSERVER_PRIORITY[incoming] else incoming


def parse_stop_reply_fields(raw: Mapping[str, object]) -> tuple[StopReply | None, str | None]:
    has_reply = "stop_reply" in raw
    has_time = "stop_observed_at" in raw
    if not has_reply and not has_time:
        return None, None
    if has_reply != has_time:
        return None, "incomplete stop reply fields"
    raw_class = raw["stop_reply"]
    if not isinstance(raw_class, str) or raw_class not in STOP_REPLY_CLASSES:
        return None, "invalid stop reply class"
    try:
        observed_at = _finite_float(raw["stop_observed_at"])
    except ValueError:
        return None, "invalid stop observation timestamp"
    return StopReply(raw_class, observed_at), None


def parse_observer_field(raw: Mapping[str, object]) -> tuple[ObserverState | None, str | None]:
    keys = set(raw.keys())
    if keys == LEGACY_SERIALIZED_KEYS:
        return None, None
    if "launch_failure" in keys:
        failure = raw["launch_failure"]
        if not isinstance(failure, str) or failure not in LAUNCH_FAILURE_PHASE:
            return None, "invalid launch failure class"
        keys.remove("launch_failure")
    if "unresolved_cause" in keys:
        cause = raw["unresolved_cause"]
        if not isinstance(cause, str) or cause not in tuple(UnresolvedCause):
            return None, "invalid unresolved cause"
        keys.remove("unresolved_cause")
    keys -= START_KEYS | CHECKS_KEYS
    if keys in (SERIALIZED_KEYS, _POOL_MEMBER_KEYS, _STOP_SERIALIZED_KEYS, _POOL_MEMBER_STOP_KEYS):
        if not isinstance(raw["activity_observable"], bool):
            return None, "invalid activity observability"
    elif keys != _OBSERVER_KEYS:
        return None, "payload keys do not match allowlist"
    if keys in (_STOP_SERIALIZED_KEYS, _POOL_MEMBER_STOP_KEYS):
        _, stop_error = parse_stop_reply_fields(raw)
        if stop_error is not None:
            return None, stop_error
    raw_observer = raw["observer"]
    if raw_observer is None:
        return None, None
    if raw_observer == "available":
        return "available", None
    if raw_observer == "unavailable":
        return "unavailable", None
    return None, "invalid observer state"


def observe(
    progress: LaneProgress,
    attempt: Attempt,
    milestone: Milestone,
    now: float,
) -> LaneProgress:
    """Advance progress monotonically for a matching attempt without inventing skipped times."""
    if attempt != progress.attempt:
        return progress
    if progress.reached is not None and milestone <= progress.reached:
        return progress
    ts = _finite_float(now)
    updated_observed = dict(progress.observed)
    updated_observed[milestone] = ts
    return replace(
        progress,
        reached=milestone,
        observed=updated_observed,
    )


def observe_stop_reply(
    progress: LaneProgress,
    attempt: Attempt,
    reply: StopReply,
    *,
    repeat: bool = False,
) -> LaneProgress:
    if attempt != progress.attempt:
        return progress
    if not isinstance(reply, StopReply):
        raise TypeError(f"expected StopReply, got {type(reply).__name__}")
    existing = progress.stop
    if existing is not None and existing.reply_class in CONFIRMED_STOP_REPLY_CLASSES:
        return progress
    if reply.reply_class in CONFIRMED_STOP_REPLY_CLASSES:
        return replace(progress, stop=reply)
    if existing is None:
        return replace(progress, stop=reply)
    if reply.reply_class == "unknown" and existing.reply_class == "refused":
        return progress
    if reply.reply_class == existing.reply_class and (repeat or reply.observed_at <= existing.observed_at):
        return progress
    return replace(progress, stop=reply)


def observe_heartbeat(progress: LaneProgress, attempt: Attempt, heartbeat: Heartbeat) -> LaneProgress:
    if attempt != progress.attempt:
        return progress
    times = [float(at) for at in heartbeat.started] + [float(item.at) for item in heartbeat.attempts]
    if progress.heartbeat_at is not None:
        times.append(progress.heartbeat_at)
    latest: dict[str, Upload] = {}
    for item in heartbeat.attempts:
        current = latest.get(item.target)
        if current is None or item.at >= current.at:
            latest[item.target] = Upload(item.at, item.outcome)
    uploads = dict(progress.uploads)
    for target, upload in latest.items():
        current = uploads.get(target)
        if current is None or upload.at > current.at:
            uploads[target] = upload
    return replace(progress, heartbeat_at=max(times, default=None), uploads=uploads)


def observe_checks(
    progress: LaneProgress,
    attempt: Attempt,
    state: ChecksState,
    receipt: CheckoutChecks | None = None,
) -> LaneProgress:
    _validate_checks(state, receipt)
    if attempt != progress.attempt:
        return progress
    if progress.checks == "recorded" or state == "unknown":
        return progress
    return replace(progress, checks=state, checks_receipt=receipt)


def start_class(progress: LaneProgress) -> StartClass:
    reached = progress.reached
    if progress.heartbeat_at is not None or progress.uploads or (
        reached is not None and reached >= Milestone.FIRST_ACTIVITY
    ):
        return "started" if reached is not None and reached >= Milestone.CHECKPOINT else "started-then-stalled"
    if progress.provider is not None and progress.provider.state == "not-started":
        return "never-started"
    return "start-unconfirmed"


def last_evidence_at(progress: LaneProgress) -> float | None:
    times = [upload.at for upload in progress.uploads.values()]
    if progress.heartbeat_at is not None:
        times.append(progress.heartbeat_at)
    return max(times, default=None)


def _interval(progress: LaneProgress, start: Milestone, end: Milestone) -> IntervalValue:
    if progress.reached is None or progress.reached < end:
        return "unknown:not-reached"
    if start not in progress.observed or end not in progress.observed:
        return "unknown:implied"
    return max(0.0, progress.observed[end] - progress.observed[start])


def _observed_interval(
    progress: LaneProgress,
    start: Milestone,
    end: Milestone,
    fallback: UnknownReason,
) -> IntervalValue:
    if (
        progress.reached is not None
        and progress.reached >= end
        and start in progress.observed
        and end in progress.observed
    ):
        return max(0.0, progress.observed[end] - progress.observed[start])
    return fallback


def _startup_interval(
    progress: LaneProgress,
    start: Milestone,
    end: Milestone,
    has_startup: bool,
) -> IntervalValue:
    if not has_startup:
        return "unknown:not-reported"
    if progress.reached is None or progress.reached < end:
        if progress.observer == "unavailable":
            return "unknown:not-observable"
        if progress.observer is None:
            return "unknown:not-recorded"
        return "unknown:not-reached"
    if start not in progress.observed or end not in progress.observed:
        return "unknown:implied"
    if progress.observed[end] == progress.observed[start]:
        return "unknown:implied"
    return max(0.0, progress.observed[end] - progress.observed[start])


def _doctor_interval(progress: LaneProgress, has_startup: bool) -> IntervalValue:
    end = (
        Milestone.DOCTOR_PASSED
        if Milestone.DOCTOR_PASSED in progress.observed
        or (progress.reached is not None and progress.reached >= Milestone.DOCTOR_PASSED)
        else Milestone.DOCTOR_FAILED
    )
    return _startup_interval(progress, Milestone.APP_READY, end, has_startup)


def diagnose(progress: LaneProgress) -> Diagnosis:
    reached = progress.reached
    if reached is None or reached == Milestone.LAUNCH_CALLED:
        stage: Stage = "no-runner-response"
    elif reached in (Milestone.RUNNER_ACCEPTED, Milestone.FIRST_ACTIVITY):
        if progress.observer == "unavailable":
            stage = "accepted-observer-unavailable"
        elif progress.observer is None:
            stage = "accepted-observer-unknown"
        elif reached == Milestone.RUNNER_ACCEPTED:
            stage = "accepted-without-activity" if progress.activity_observable else "accepted-without-checkpoint"
        else:
            stage = "activity-without-checkpoint"
    elif reached in _STARTUP_STAGE_BY_MILESTONE:
        stage = _STARTUP_STAGE_BY_MILESTONE[reached]
    elif reached == Milestone.CHECKPOINT:
        stage = "checkpoint-without-bundle"
    else:
        stage = "handover-complete"

    if progress.observer != "available":
        fallback: UnknownReason = (
            "unknown:not-observable" if progress.observer == "unavailable" else "unknown:not-recorded"
        )
        accept_to_activity = _observed_interval(
            progress, Milestone.RUNNER_ACCEPTED, Milestone.FIRST_ACTIVITY, fallback
        )
        activity_to_checkpoint = _observed_interval(
            progress, Milestone.FIRST_ACTIVITY, Milestone.CHECKPOINT, fallback
        )
    elif progress.activity_observable or Milestone.FIRST_ACTIVITY in progress.observed:
        accept_to_activity = _interval(progress, Milestone.RUNNER_ACCEPTED, Milestone.FIRST_ACTIVITY)
        activity_to_checkpoint = _interval(progress, Milestone.FIRST_ACTIVITY, Milestone.CHECKPOINT)
    else:
        accept_to_activity = "unknown:not-observable"
        activity_to_checkpoint = "unknown:not-observable"

    has_startup = bool(_STARTUP_MILESTONES.intersection(progress.observed))
    intervals: dict[str, IntervalValue] = {
        "launch→accept": _interval(progress, Milestone.LAUNCH_CALLED, Milestone.RUNNER_ACCEPTED),
        "accept→activity": accept_to_activity,
        "activity→checkpoint": activity_to_checkpoint,
        "checkpoint→bundle": _interval(progress, Milestone.CHECKPOINT, Milestone.BUNDLE),
        "checkout": _startup_interval(progress, Milestone.CHECKOUT_STARTED, Milestone.CHECKOUT_DONE, has_startup),
        "boot": _startup_interval(progress, Milestone.BOOT_STARTED, Milestone.APP_READY, has_startup),
        "doctor": _doctor_interval(progress, has_startup),
    }
    stop_reply: StopReplyClass = "unknown" if progress.stop is None else progress.stop.reply_class
    stop_observed_at = None if progress.stop is None else progress.stop.observed_at
    return Diagnosis(
        stage=stage,
        intervals=intervals,
        stop_reply=stop_reply,
        stop_observed_at=stop_observed_at,
    )


def _fold_seeds(
    progress: LaneProgress,
    *,
    launch_called_at: float | None,
    started_at: float | None,
    agent_id: str | None,
) -> LaneProgress:
    if launch_called_at is not None:
        progress = observe(progress, progress.attempt, Milestone.LAUNCH_CALLED, launch_called_at)
    if started_at is not None and isinstance(agent_id, str) and agent_id.strip():
        progress = observe(progress, progress.attempt, Milestone.RUNNER_ACCEPTED, started_at)
    return progress


def _serialize(progress: LaneProgress) -> dict[str, object]:
    payload: dict[str, object] = {
        "lane_id": progress.attempt.lane_id,
        "run_id": progress.attempt.run_id,
        "attempt": progress.attempt.attempt,
        "runner": progress.attempt.runner,
        "reached": None if progress.reached is None else progress.reached.name,
        "observed": {m.name: progress.observed[m] for m in sorted(progress.observed)},
        "observer": progress.observer,
        "activity_observable": progress.activity_observable,
    }
    if progress.launch_failure is not None:
        payload["launch_failure"] = progress.launch_failure.value
    if progress.unresolved_cause is not None:
        payload["unresolved_cause"] = progress.unresolved_cause.value
    if progress.pool_member is not None:
        payload["pool_member"] = progress.pool_member
    if progress.stop is not None:
        payload["stop_reply"] = progress.stop.reply_class
        payload["stop_observed_at"] = progress.stop.observed_at
    if progress.heartbeat_at is not None:
        payload["heartbeat_at"] = progress.heartbeat_at
    if progress.uploads:
        payload["uploads"] = {target: asdict(upload) for target, upload in sorted(progress.uploads.items())}
    if progress.provider is not None:
        payload["provider_state"] = progress.provider.state
        payload["provider_state_at"] = progress.provider.observed_at
    if progress.startup_offer != "unknown":
        payload["startup_offer"] = progress.startup_offer
    if progress.checks != "unknown":
        payload["checks"] = progress.checks
    if progress.checks_receipt is not None:
        payload["checks_receipt"] = asdict(progress.checks_receipt)
    return payload


def parse_start_facts(raw: Mapping[str, object]) -> tuple[float | None, dict[str, Upload], ProviderState | None]:
    return (
        _parse_heartbeat_at(raw),
        _parse_uploads(raw.get("uploads")),
        provider_state(raw.get("provider_state"), raw.get("provider_state_at")),
    )


def _parse_heartbeat_at(raw: Mapping[str, object]) -> float | None:
    try:
        return _optional_float(raw.get("heartbeat_at"))
    except ValueError:
        return None


def _parse_uploads(raw: object) -> dict[str, Upload]:
    if not isinstance(raw, dict):
        return {}
    uploads: dict[str, Upload] = {}
    for target, item in raw.items():
        if target not in UPLOAD_TARGETS or not isinstance(item, dict) or set(item) != {"at", "outcome"}:
            continue
        try:
            uploads[target] = Upload(item["at"], item["outcome"])
        except ValueError:
            continue
    return uploads


def _parse_payload(
    raw: object,
    attempt: Attempt,
    *,
    activity_observable: bool,
) -> tuple[LaneProgress | None, str | None]:
    if not isinstance(raw, dict):
        return None, "payload is not an object"
    observer, observer_error = parse_observer_field(raw)
    if observer_error is not None:
        return None, observer_error
    stop, stop_error = parse_stop_reply_fields(raw)
    if stop_error is not None:
        return None, stop_error

    raw_attempt = raw["attempt"]
    if (
        raw["lane_id"] != attempt.lane_id
        or raw["run_id"] != attempt.run_id
        or type(raw_attempt) is not int
        or raw_attempt != attempt.attempt
        or raw["runner"] != attempt.runner
    ):
        return None, "stored attempt does not match"

    raw_observed = raw["observed"]
    if not isinstance(raw_observed, dict):
        return None, "observed is not an object"

    observed: dict[Milestone, float] = {}
    for key, value in raw_observed.items():
        if not isinstance(key, str) or key not in _MILESTONES_BY_NAME:
            return None, "unknown milestone in observed"
        try:
            observed[_MILESTONES_BY_NAME[key]] = _finite_float(value)
        except ValueError:
            return None, "invalid timestamp in observed"

    raw_reached = raw["reached"]
    if raw_reached is None:
        reached: Milestone | None = None
    elif isinstance(raw_reached, str) and raw_reached in _MILESTONES_BY_NAME:
        reached = _MILESTONES_BY_NAME[raw_reached]
    else:
        return None, "invalid reached milestone"

    if (reached is None) != (not observed):
        return None, "reached and observed are inconsistent"
    if reached is not None and reached != max(observed):
        return None, "reached does not match highest observed milestone"

    checks, checks_receipt = _parse_checks(raw)
    return (
        LaneProgress(
            attempt=attempt,
            reached=reached,
            observed=observed,
            activity_observable=raw.get("activity_observable", activity_observable),
            observer=observer,
            pool_member=_sanitize_pool_member(raw.get("pool_member")),
            stop=stop,
            launch_failure=raw.get("launch_failure"),
            unresolved_cause=raw.get("unresolved_cause"),
            heartbeat_at=_parse_heartbeat_at(raw),
            uploads=_parse_uploads(raw.get("uploads")),
            provider=provider_state(raw.get("provider_state"), raw.get("provider_state_at")),
            startup_offer=_parse_startup_offer(raw.get("startup_offer")),
            checks=checks,
            checks_receipt=checks_receipt,
        ),
        None,
    )


def _parse_startup_offer(raw: object) -> StartupOffer:
    return raw if isinstance(raw, str) and raw in STARTUP_OFFERS else "unknown"


def _parse_checks(raw: Mapping[str, object]) -> tuple[ChecksState, CheckoutChecks | None]:
    if "checks" not in raw:
        return "unknown", None
    raw_checks = raw["checks"]
    if type(raw_checks) is not str or raw_checks not in CHECKS_STATES:
        return "unknown", None
    if raw_checks != "recorded":
        if "checks_receipt" in raw:
            return "unknown", None
        return raw_checks, None
    raw_receipt = raw.get("checks_receipt")
    if not isinstance(raw_receipt, dict) or set(raw_receipt) != CHECKS_RECEIPT_KEYS:
        return "unknown", None
    try:
        return "recorded", CheckoutChecks(
            outcome=raw_receipt["outcome"],
            tools=raw_receipt["tools"],
            files=raw_receipt["files"],
            deps=raw_receipt["deps"],
            setting=raw_receipt["setting"],
        )
    except ValueError:
        return "unknown", None


def _parse_retained_timeline(raw: object, attempt: Attempt) -> LaneProgress:
    progress, error = _parse_payload(raw, attempt, activity_observable=True)
    if progress is None:
        raise ValueError(error)
    assert isinstance(raw, dict)
    if (
        ("startup_offer" in raw and progress.startup_offer != raw["startup_offer"])
        or (raw.get("pool_member") is not None and progress.pool_member != raw["pool_member"])
        or (raw.get("heartbeat_at") is not None and progress.heartbeat_at is None)
        or ("uploads" in raw and (not isinstance(raw["uploads"], dict) or len(progress.uploads) != len(raw["uploads"])))
        or ((raw.get("provider_state") is not None or raw.get("provider_state_at") is not None) and progress.provider is None)
        or ("checks" in raw and progress.checks != raw["checks"])
        or (
            "checks_receipt" in raw
            and (progress.checks_receipt is None or raw["checks_receipt"] != asdict(progress.checks_receipt))
        )
    ):
        raise ValueError("start fact did not survive parsing")
    return progress


GapCause = Literal["list-failed", "fetch-failed", "poll-missed"]
HealthyRead = Literal["listed-empty", "receipt", "rejected"]
FinalOutcome = Literal[
    "no-new-receipt",
    "new-receipt",
    "receipt-prior-unknown",
    "rejected",
    "list-failed",
    "fetch-failed",
    "unfinished",
    "not-read",
]
FirstGapAt = float | Literal["unknown:not-recorded"] | None
LastFailure = GapCause | Literal["unknown:not-recorded"] | None

MAX_GAPS = 8
MAX_QUIET = 8
COUNT_CAP = 9999
POLL_MISSED: Literal["poll-missed"] = "poll-missed"
_NOT_RECORDED: Literal["unknown:not-recorded"] = "unknown:not-recorded"

_OBSERVATION_KEYS_V1: frozenset[str] = frozenset({
    "schema",
    "lane_id",
    "run_id",
    "attempt",
    "runner",
    "first_gap_at",
    "gaps",
    "gaps_dropped",
    "counts",
    "last_healthy_at",
})
_OBSERVATION_KEYS_V2: frozenset[str] = _OBSERVATION_KEYS_V1 | {"first_read_at", "quiet", "quiet_floor"}
OBSERVATION_KEYS: frozenset[str] = _OBSERVATION_KEYS_V2 | {"last_failure"}
OBSERVATION_QUIET_KEYS: frozenset[str] = frozenset({"started_at", "ended_at"})
OBSERVATION_GAP_KEYS: frozenset[str] = frozenset({"opened_at", "cause", "misses", "closed_at", "closed_by"})
OBSERVATION_COUNT_KEYS: frozenset[str] = frozenset(get_args(GapCause) + get_args(HealthyRead))
OBSERVATION_FINAL_KEYS: frozenset[str] = frozenset({"at", "outcome"})

HeartbeatOffer = Literal["requested", "omitted:brief-size", "not-offered", "unknown"]
HeartbeatRead = Literal["absent", "read-failed", "rejected", "valid"]
HeartbeatChannel = Literal["no-read", "absent", "read-failed", "rejected", "valid"]

HEARTBEAT_KEYS: frozenset[str] = frozenset({
    "schema",
    "lane_id",
    "run_id",
    "attempt",
    "runner",
    "offer",
    "counts",
    "last_read",
    "first_miss_at",
    "first_seen_at",
})
HEARTBEAT_COUNT_KEYS: frozenset[str] = frozenset(get_args(HeartbeatRead))
HEARTBEAT_LAST_READ_KEYS: frozenset[str] = frozenset({"at", "outcome"})

BuildRole = Literal["launch", "adopt", "observe", "close"]

BUILD_KEYS: frozenset[str] = frozenset({
    "schema",
    "lane_id",
    "run_id",
    "attempt",
    "runner",
    "launched_by",
    "observed_by",
    "closed_by",
})
BUILD_MAX_BYTES = 256
_REVISION = re.compile(r"[0-9a-f]{12}")


def _bounded_count(value: object, low: int = 0) -> int:
    if type(value) is not int or not low <= value <= COUNT_CAP:
        raise ValueError("count out of range")
    return value


def _optional_float(value: object) -> float | None:
    return None if value is None else _finite_float(value)


class ProgressUnreadable(Exception):
    pass


@dataclass
class ReadTally:
    listed: bool = False
    fetch_failed: int = 0
    rejected: int = 0
    receipts: int = 0


@dataclass(frozen=True)
class Gap:
    opened_at: float
    cause: GapCause
    misses: int
    closed_at: float | None
    closed_by: HealthyRead | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "opened_at", _finite_float(self.opened_at))
        object.__setattr__(self, "closed_at", _optional_float(self.closed_at))
        _bounded_count(self.misses, low=1)
        if self.cause not in get_args(GapCause):
            raise ValueError("invalid gap cause")
        if self.closed_by is not None and self.closed_by not in get_args(HealthyRead):
            raise ValueError("invalid gap closer")
        if (self.closed_at is None) != (self.closed_by is None):
            raise ValueError("gap closure is incomplete")


@dataclass(frozen=True)
class Quiet:
    started_at: float
    ended_at: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "started_at", _finite_float(self.started_at))
        object.__setattr__(self, "ended_at", _finite_float(self.ended_at))
        if self.ended_at <= self.started_at:
            raise ValueError("quiet interval must have positive length")

    @property
    def length(self) -> float:
        return self.ended_at - self.started_at


QuietHistory = tuple[Quiet, ...] | Literal["unknown:not-recorded"]


@dataclass(frozen=True)
class FinalProbe:
    at: float
    outcome: FinalOutcome

    def __post_init__(self) -> None:
        object.__setattr__(self, "at", _finite_float(self.at))
        if self.outcome not in get_args(FinalOutcome):
            raise ValueError("invalid final outcome")

    def allows_retry(self, at: float) -> bool:
        return self.outcome in ("unfinished", "not-read") and at >= self.at


@dataclass(frozen=True)
class ObservationRecord:
    attempt: Attempt
    first_gap_at: FirstGapAt = None
    gaps: tuple[Gap, ...] = ()
    gaps_dropped: int = 0
    counts: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    last_healthy_at: float | None = None
    final: FinalProbe | None = None
    first_read_at: FirstGapAt = None
    quiet: QuietHistory = ()
    quiet_floor: float = 0.0
    last_failure: LastFailure = None

    def __post_init__(self) -> None:
        if self.last_failure not in (None, _NOT_RECORDED, *get_args(GapCause)):
            raise ValueError("invalid last failure")
        if self.first_gap_at != _NOT_RECORDED:
            object.__setattr__(self, "first_gap_at", _optional_float(self.first_gap_at))
        if self.first_read_at != _NOT_RECORDED:
            object.__setattr__(self, "first_read_at", _optional_float(self.first_read_at))
        if self.quiet != _NOT_RECORDED:
            object.__setattr__(self, "quiet", _valid_quiet(self.quiet))
        floor = _finite_float(self.quiet_floor)
        if floor < 0 or (floor > 0 and (
            self.quiet == _NOT_RECORDED
            or len(self.quiet) != MAX_QUIET
            or any(item.length < floor for item in self.quiet)
        )):
            raise ValueError("invalid quiet floor")
        object.__setattr__(self, "quiet_floor", floor)
        object.__setattr__(self, "last_healthy_at", _optional_float(self.last_healthy_at))
        gaps = tuple(self.gaps)
        if len(gaps) > MAX_GAPS or not all(isinstance(gap, Gap) for gap in gaps):
            raise ValueError("invalid gaps")
        if any(gap.closed_at is None for gap in gaps[:-1]):
            raise ValueError("only the last gap may be open")
        object.__setattr__(self, "gaps", gaps)
        _bounded_count(self.gaps_dropped)
        counts = dict(self.counts)
        if not set(counts) <= OBSERVATION_COUNT_KEYS:
            raise ValueError("invalid count key")
        for value in counts.values():
            _bounded_count(value)
        object.__setattr__(self, "counts", MappingProxyType(counts))
        if self.final is not None and not isinstance(self.final, FinalProbe):
            raise ValueError("invalid final probe")


def _valid_quiet(value: Iterable[Quiet]) -> tuple[Quiet, ...]:
    quiet = tuple(value)
    if len(quiet) > MAX_QUIET or not all(isinstance(item, Quiet) for item in quiet):
        raise ValueError("invalid quiet intervals")
    if any(later.started_at < earlier.ended_at for earlier, later in zip(quiet, quiet[1:])):
        raise ValueError("quiet intervals must be sorted and disjoint")
    return quiet


def _with_quiet(record: ObservationRecord, now: float) -> tuple[QuietHistory, float]:
    quiet, floor = record.quiet, record.quiet_floor
    gap_open = bool(record.gaps) and record.gaps[-1].closed_at is None
    if quiet == _NOT_RECORDED or gap_open or record.last_healthy_at is None:
        return quiet, floor
    start = max(record.last_healthy_at, quiet[-1].ended_at) if quiet else record.last_healthy_at
    if now <= start:
        return quiet, floor
    kept = [*quiet, Quiet(start, now)]
    if len(kept) > MAX_QUIET:
        shortest = min(range(len(kept)), key=lambda index: kept[index].length)
        floor = max(floor, kept.pop(shortest).length)
    return tuple(kept), floor


def _classify(read: ReadTally | Literal["poll-missed"]) -> GapCause | HealthyRead:
    if not isinstance(read, ReadTally):
        return "poll-missed"
    if not read.listed:
        return "list-failed"
    if read.fetch_failed > 0:
        return "fetch-failed"
    if read.rejected > 0:
        return "rejected"
    if read.receipts > 0:
        return "receipt"
    return "listed-empty"


def _event_counts(read: ReadTally | Literal["poll-missed"], kind: GapCause | HealthyRead) -> dict[str, int]:
    if not isinstance(read, ReadTally) or not read.listed:
        return {kind: 1}
    events = {"fetch-failed": read.fetch_failed, "rejected": read.rejected, "receipt": read.receipts}
    if kind == "listed-empty":
        events["listed-empty"] = 1
    return {key: value for key, value in events.items() if value > 0}


def fold_read(
    record: ObservationRecord,
    now: float,
    read: ReadTally | Literal["poll-missed"],
) -> ObservationRecord:
    now = _finite_float(now)
    kind = _classify(read)
    counts = dict(record.counts)
    for key, value in _event_counts(read, kind).items():
        counts[key] = min(COUNT_CAP, counts.get(key, 0) + value)
    quiet, quiet_floor = _with_quiet(record, now)
    record = replace(
        record,
        first_read_at=now if record.first_read_at is None else record.first_read_at,
        quiet=quiet,
        quiet_floor=quiet_floor,
    )
    gaps = list(record.gaps)
    open_gap = gaps[-1] if gaps and gaps[-1].closed_at is None else None

    if kind == "listed-empty" or kind == "receipt" or kind == "rejected":
        if open_gap is not None:
            gaps[-1] = replace(open_gap, closed_at=max(now, open_gap.opened_at), closed_by=kind)
        return replace(record, gaps=tuple(gaps), counts=counts, last_healthy_at=now, last_failure=None)

    gaps_dropped = record.gaps_dropped
    if open_gap is not None:
        gaps[-1] = replace(open_gap, misses=min(COUNT_CAP, open_gap.misses + 1))
    else:
        gaps.append(Gap(now, kind, 1, None, None))
        if len(gaps) > MAX_GAPS:
            del gaps[0]
            gaps_dropped = min(COUNT_CAP, gaps_dropped + 1)
    return replace(
        record,
        first_gap_at=now if record.first_gap_at is None else record.first_gap_at,
        gaps=tuple(gaps),
        gaps_dropped=gaps_dropped,
        counts=counts,
        last_failure=kind,
    )


def with_final(record: ObservationRecord, at: float, outcome: FinalOutcome) -> ObservationRecord:
    return replace(record, final=FinalProbe(at, outcome))


def settle_final(record: ObservationRecord, at: float, outcome: FinalOutcome) -> ObservationRecord:
    """Keep the first confirmed final; only a same-or-later probe may replace an unconfirmed one."""
    candidate = FinalProbe(at, outcome)
    existing = record.final
    if existing is not None and (not existing.allows_retry(candidate.at) or candidate == existing):
        return record
    return replace(record, final=candidate)


def startup_evidence(progress: LaneProgress, observation: ObservationRecord | None = None) -> StartupEvidence:
    """Say why startup milestones are absent without claiming the lane never started."""
    if _STARTUP_MILESTONES.intersection(progress.observed):
        return "confirmed"
    if progress.startup_offer == "omitted:argument-cap":
        return "omitted"
    if progress.startup_offer == "not-offered":
        return "not-offered"
    if observation is None or observation.attempt != progress.attempt:
        return "unknown"
    counts = observation.counts
    final = None if observation.final is None else observation.final.outcome
    if final == "unfinished":
        return "interrupted"
    if final in ("list-failed", "fetch-failed"):
        return "unreadable"
    if final == "rejected":
        return "rejected"
    if final == "no-new-receipt":
        return "rejected" if counts.get("rejected", 0) > 0 else "read-empty"
    if observation.last_failure in ("list-failed", "fetch-failed"):
        return "unreadable"
    if counts.get("rejected", 0) > 0:
        return "rejected"
    if counts.get("listed-empty", 0) > 0:
        return "read-empty"
    if counts.get("list-failed", 0) > 0 or counts.get("fetch-failed", 0) > 0:
        return "unreadable"
    return "unknown"


def _serialize_observation(record: ObservationRecord) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": 3,
        "lane_id": record.attempt.lane_id,
        "run_id": record.attempt.run_id,
        "attempt": record.attempt.attempt,
        "runner": record.attempt.runner,
        "first_gap_at": record.first_gap_at,
        "gaps": [asdict(gap) for gap in record.gaps],
        "gaps_dropped": record.gaps_dropped,
        "counts": dict(record.counts),
        "last_healthy_at": record.last_healthy_at,
        "first_read_at": record.first_read_at,
        "quiet": record.quiet if record.quiet == _NOT_RECORDED else [asdict(item) for item in record.quiet],
        "quiet_floor": record.quiet_floor,
        "last_failure": record.last_failure,
    }
    if record.final is not None:
        payload["final"] = asdict(record.final)
    return payload


def _parse_observation(raw: object, attempt: Attempt) -> ObservationRecord:
    if not isinstance(raw, dict):
        raise ValueError("observation is not an object")
    keys = set(raw) - {"final"}
    schema = raw.get("schema")
    if type(schema) is not int or (schema, keys) not in (
        (1, _OBSERVATION_KEYS_V1), (2, _OBSERVATION_KEYS_V2), (3, OBSERVATION_KEYS),
    ):
        raise ValueError("observation keys do not match allowlist")
    if (
        raw["lane_id"] != attempt.lane_id
        or raw["run_id"] != attempt.run_id
        or type(raw["attempt"]) is not int
        or raw["attempt"] != attempt.attempt
        or raw["runner"] != attempt.runner
    ):
        raise ValueError("stored attempt does not match")
    if not isinstance(raw["gaps"], list) or not isinstance(raw["counts"], dict):
        raise ValueError("invalid observation containers")
    return ObservationRecord(
        attempt=attempt,
        first_gap_at=raw["first_gap_at"],
        gaps=tuple(Gap(**item) for item in raw["gaps"]),
        gaps_dropped=raw["gaps_dropped"],
        counts=raw["counts"],
        last_healthy_at=raw["last_healthy_at"],
        final=FinalProbe(**raw["final"]) if "final" in raw else None,
        first_read_at=_NOT_RECORDED if schema == 1 else raw["first_read_at"],
        quiet=_NOT_RECORDED if schema == 1 else _parse_quiet(raw["quiet"]),
        quiet_floor=0.0 if schema == 1 else raw["quiet_floor"],
        last_failure=raw["last_failure"] if schema == 3 else _NOT_RECORDED,
    )


def _parse_quiet(raw: object) -> QuietHistory:
    if raw == _NOT_RECORDED:
        return _NOT_RECORDED
    if not isinstance(raw, list) or not all(
        isinstance(item, dict) and set(item) == OBSERVATION_QUIET_KEYS for item in raw
    ):
        raise ValueError("invalid quiet intervals")
    return tuple(Quiet(**item) for item in raw)


@dataclass(frozen=True)
class HeartbeatLastRead:
    at: float
    outcome: HeartbeatRead

    def __post_init__(self) -> None:
        object.__setattr__(self, "at", _finite_float(self.at))
        if self.outcome not in get_args(HeartbeatRead):
            raise ValueError("invalid heartbeat read")


@dataclass(frozen=True)
class HeartbeatRecord:
    attempt: Attempt
    offer: HeartbeatOffer = "unknown"
    counts: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    last_read: HeartbeatLastRead | None = None
    first_miss_at: float | None = None
    first_seen_at: float | None = None

    def __post_init__(self) -> None:
        if self.offer not in get_args(HeartbeatOffer):
            raise ValueError("invalid heartbeat offer")
        counts = dict(self.counts)
        if not set(counts) <= HEARTBEAT_COUNT_KEYS:
            raise ValueError("invalid heartbeat count key")
        for value in counts.values():
            _bounded_count(value)
        object.__setattr__(self, "counts", MappingProxyType(counts))
        if self.last_read is not None and not isinstance(self.last_read, HeartbeatLastRead):
            raise ValueError("invalid heartbeat last read")
        object.__setattr__(self, "first_miss_at", _optional_float(self.first_miss_at))
        object.__setattr__(self, "first_seen_at", _optional_float(self.first_seen_at))
        if (self.last_read is None) != (sum(counts.values()) == 0):
            raise ValueError("heartbeat last read does not match counts")
        if (self.first_seen_at is None) != (counts.get("valid", 0) == 0):
            raise ValueError("heartbeat first sight does not match valid count")


def fold_heartbeat_read(record: HeartbeatRecord, now: float, outcome: HeartbeatRead) -> HeartbeatRecord:
    candidate = HeartbeatLastRead(now, outcome)
    delayed = record.last_read is not None and candidate.at < record.last_read.at
    last_read = record.last_read if delayed else candidate
    counts = dict(record.counts)
    counts[outcome] = min(COUNT_CAP, counts.get(outcome, 0) + 1)
    first_seen_at = record.first_seen_at
    first_miss_at = record.first_miss_at
    if outcome == "valid":
        first_seen_at = candidate.at if first_seen_at is None else first_seen_at
    elif first_seen_at is None and first_miss_at is None:
        first_miss_at = candidate.at
    return replace(
        record,
        counts=counts,
        last_read=last_read,
        first_miss_at=first_miss_at,
        first_seen_at=first_seen_at,
    )


def heartbeat_channel(record: HeartbeatRecord) -> HeartbeatChannel:
    return "no-read" if record.last_read is None else record.last_read.outcome


def _serialize_heartbeat(record: HeartbeatRecord) -> dict[str, object]:
    return {
        "schema": 1,
        "lane_id": record.attempt.lane_id,
        "run_id": record.attempt.run_id,
        "attempt": record.attempt.attempt,
        "runner": record.attempt.runner,
        "offer": record.offer,
        "counts": dict(record.counts),
        "last_read": None if record.last_read is None else asdict(record.last_read),
        "first_miss_at": record.first_miss_at,
        "first_seen_at": record.first_seen_at,
    }


def _parse_heartbeat(raw: object, attempt: Attempt) -> HeartbeatRecord:
    if not isinstance(raw, dict) or set(raw) != HEARTBEAT_KEYS:
        raise ValueError("heartbeat keys do not match allowlist")
    if type(raw["schema"]) is not int or raw["schema"] != 1:
        raise ValueError("unsupported heartbeat schema")
    if (
        raw["lane_id"] != attempt.lane_id
        or raw["run_id"] != attempt.run_id
        or type(raw["attempt"]) is not int
        or raw["attempt"] != attempt.attempt
        or raw["runner"] != attempt.runner
    ):
        raise ValueError("stored attempt does not match")
    last_read = raw["last_read"]
    if not isinstance(raw["counts"], dict) or not (
        last_read is None or (isinstance(last_read, dict) and set(last_read) == HEARTBEAT_LAST_READ_KEYS)
    ):
        raise ValueError("invalid heartbeat containers")
    return HeartbeatRecord(
        attempt=attempt,
        offer=raw["offer"],
        counts=raw["counts"],
        last_read=None if last_read is None else HeartbeatLastRead(**last_read),
        first_miss_at=raw["first_miss_at"],
        first_seen_at=raw["first_seen_at"],
    )


def factory_revision(value: object) -> str:
    return value if type(value) is str and _REVISION.fullmatch(value) else "unknown"


def _revision_or_unknown(value: object) -> bool:
    return value == "unknown" or factory_revision(value) == value


@dataclass(frozen=True)
class BuildAttribution:
    attempt: Attempt
    launched_by: str = "unknown"
    observed_by: str | None = None
    closed_by: str | None = None

    def __post_init__(self) -> None:
        if not _revision_or_unknown(self.launched_by):
            raise ValueError("invalid launched_by revision")
        for value in (self.observed_by, self.closed_by):
            if value is not None and not _revision_or_unknown(value):
                raise ValueError("invalid build revision")


def attribute_build(
    record: BuildAttribution | None, attempt: Attempt, version: object, role: BuildRole,
) -> BuildAttribution:
    revision = factory_revision(version)
    base = record if record is not None and record.attempt == attempt else BuildAttribution(attempt)
    if role == "launch":
        return BuildAttribution(attempt, launched_by=revision)
    if role == "adopt":
        return base
    if role == "observe":
        return replace(base, observed_by=revision)
    if role == "close":
        return replace(base, observed_by=revision, closed_by=revision)
    raise ValueError(f"unknown build role: {role!r}")


def _serialize_build(record: BuildAttribution) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": 1,
        "lane_id": record.attempt.lane_id,
        "run_id": record.attempt.run_id,
        "attempt": record.attempt.attempt,
        "runner": record.attempt.runner,
        "launched_by": record.launched_by,
        "observed_by": record.observed_by,
        "closed_by": record.closed_by,
    }
    if len(json.dumps(payload, sort_keys=True).encode("utf-8")) + 1 > BUILD_MAX_BYTES:
        raise ValueError("build record exceeds byte bound")
    return payload


def _parse_build(raw: object, attempt: Attempt) -> BuildAttribution:
    if not isinstance(raw, dict) or set(raw) != BUILD_KEYS:
        raise ValueError("build keys do not match allowlist")
    if type(raw["schema"]) is not int or raw["schema"] != 1:
        raise ValueError("unsupported build schema")
    if (
        raw["lane_id"] != attempt.lane_id
        or raw["run_id"] != attempt.run_id
        or type(raw["attempt"]) is not int
        or raw["attempt"] != attempt.attempt
        or raw["runner"] != attempt.runner
    ):
        raise ValueError("stored attempt does not match")
    return BuildAttribution(
        attempt, launched_by=raw["launched_by"], observed_by=raw["observed_by"], closed_by=raw["closed_by"],
    )


def _changed(disk: LaneProgress | None, updated: LaneProgress) -> bool:
    return (
        disk is None
        or updated.reached != disk.reached
        or updated.observed != disk.observed
        or updated.observer != disk.observer
        or updated.pool_member != disk.pool_member
        or updated.stop != disk.stop
        or updated.launch_failure != disk.launch_failure
        or updated.unresolved_cause != disk.unresolved_cause
        or updated.heartbeat_at != disk.heartbeat_at
        or updated.uploads != disk.uploads
        or updated.provider != disk.provider
        or updated.startup_offer != disk.startup_offer
        or updated.checks != disk.checks
        or updated.checks_receipt != disk.checks_receipt
    )


def _not_recorded_observation(attempt: Attempt) -> ObservationRecord:
    return ObservationRecord(attempt, first_gap_at=_NOT_RECORDED, first_read_at=_NOT_RECORDED, quiet=_NOT_RECORDED)


class ProgressRecorder:
    def __init__(self, root: Path, *, log: Callable[[str], None] | None = None) -> None:
        self.root = Path(root)
        self._log = log

    def _emit_log(self, message: str) -> None:
        if self._log is not None:
            self._log(message)
        else:
            _LOGGER.warning("%s", message)

    def path_for(self, attempt: Attempt) -> Path:
        lane_id = attempt.lane_id
        if (
            not isinstance(lane_id, str)
            or not lane_id
            or "/" in lane_id
            or "\\" in lane_id
            or "\x00" in lane_id
            or lane_id in (".", "..")
        ):
            raise ValueError(f"invalid lane_id for progress path: {lane_id!r}")
        if type(attempt.attempt) is not int or attempt.attempt < 1:
            raise ValueError(f"invalid attempt number: {attempt.attempt!r}")
        return self.root / f"{lane_id}-{attempt.attempt}.json"

    def _read_disk(
        self, attempt: Attempt, *, activity_observable: bool, strict: bool = False,
    ) -> LaneProgress | None:
        path = self.path_for(attempt)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            if strict:
                raise ProgressUnreadable from None
            self._emit_log(
                f"qa progress: ignoring unreadable file for {attempt.lane_id} attempt {attempt.attempt}: "
                f"{type(exc).__name__}"
            )
            return None

        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            if strict:
                raise ProgressUnreadable from None
            self._emit_log(
                f"qa progress: ignoring corrupt JSON for {attempt.lane_id} attempt {attempt.attempt}"
            )
            return None

        parsed, error = _parse_payload(raw, attempt, activity_observable=activity_observable)
        if parsed is None:
            if strict:
                raise ProgressUnreadable
            self._emit_log(
                f"qa progress: ignoring invalid file for {attempt.lane_id} attempt {attempt.attempt}: {error}"
            )
            return None
        return parsed

    def _prepare_base(
        self,
        attempt: Attempt,
        *,
        activity_observable: bool,
        observer: ObserverState | None,
        pool_member: str | None = None,
    ) -> tuple[LaneProgress | None, LaneProgress]:
        disk = self._read_disk(attempt, activity_observable=activity_observable)
        clean_pool_member = _sanitize_pool_member(pool_member)
        if disk is not None:
            merged = _merge_observer(disk.observer, observer)
            accepted = disk.reached is not None and disk.reached >= Milestone.RUNNER_ACCEPTED
            merged_pool_member = _merge_pool_member(disk.pool_member, clean_pool_member, accepted=accepted)
            base = (
                disk
                if merged == disk.observer and merged_pool_member == disk.pool_member
                else replace(disk, observer=merged, pool_member=merged_pool_member)
            )
        else:
            base = LaneProgress(
                attempt=attempt,
                activity_observable=activity_observable,
                observer=observer,
                pool_member=clean_pool_member,
            )
        return disk, base

    def load(
        self,
        attempt: Attempt,
        *,
        activity_observable: bool = True,
        observer: ObserverState | None = "available",
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
        pool_member: str | None = None,
    ) -> LaneProgress:
        _, base = self._prepare_base(
            attempt,
            activity_observable=activity_observable,
            observer=observer,
            pool_member=pool_member,
        )
        return _fold_seeds(
            base,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )

    def load_reached(self, attempt: Attempt) -> Milestone | None:
        disk = self._read_disk(attempt, activity_observable=True, strict=True)
        return None if disk is None else disk.reached

    def save(self, progress: LaneProgress) -> Path:
        return self._write(self.path_for(progress.attempt), _serialize(progress))

    def _late_path(self, attempt: Attempt) -> Path:
        return self.root / "late" / self.path_for(attempt).name

    def load_late(self, attempt: Attempt) -> dict[Milestone, LateObservation]:
        path = self._late_path(attempt)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("expected late observations")
            return {Milestone[name]: LateObservation(**item) for name, item in raw.items()}
        except FileNotFoundError:
            return {}
        except (KeyError, TypeError, ValueError, OverflowError):
            self._emit_log("qa progress: ignoring invalid late observations")
            return {}

    def record_late(
        self, attempt: Attempt, milestone: Milestone, seen_at: float, closing: ClosingStatus,
    ) -> None:
        reached = self.load(attempt).reached
        if reached is not None and milestone <= reached:
            return
        late = self.load_late(attempt)
        observation = LateObservation(seen_at, closing)
        if milestone in late and late[milestone].first_seen_at <= observation.first_seen_at:
            return
        late[milestone] = observation
        self._write(self._late_path(attempt), {m.name: asdict(item) for m, item in late.items()})

    def observation_path(self, attempt: Attempt) -> Path:
        return self.root / "observation" / self.path_for(attempt).name

    def load_observation(self, attempt: Attempt, *, strict: bool = False) -> ObservationRecord:
        record = self._read_observation(attempt)
        if strict and record is None:
            raise ValueError("unreadable observation history")
        return _not_recorded_observation(attempt) if record is None else record

    def _read_observation(self, attempt: Attempt) -> ObservationRecord | None:
        path = self.observation_path(attempt)
        try:
            return _parse_observation(json.loads(path.read_text(encoding="utf-8")), attempt)
        except FileNotFoundError:
            progress = self._read_disk(attempt, activity_observable=True)
            unknown = progress is not None and progress.observer != "available"
            return _not_recorded_observation(attempt) if unknown else ObservationRecord(attempt)
        except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError, OverflowError):
            self._emit_log(
                f"qa progress: ignoring invalid observation for {attempt.lane_id} attempt {attempt.attempt}"
            )
            return None

    def _save_observation(self, record: ObservationRecord) -> ObservationRecord:
        self._write(self.observation_path(record.attempt), _serialize_observation(record))
        return record

    def fold_observation(
        self, attempt: Attempt, now: float, read: ReadTally | Literal["poll-missed"],
    ) -> ObservationRecord:
        return self._save_observation(fold_read(self.load_observation(attempt), now, read))

    def record_final(self, attempt: Attempt, at: float, outcome: FinalOutcome) -> ObservationRecord | None:
        record = self._read_observation(attempt)
        if record is None:
            return None
        updated = settle_final(record, at, outcome)
        return record if updated == record else self._save_observation(updated)

    def heartbeat_path(self, attempt: Attempt) -> Path:
        return self.root / "heartbeat" / self.path_for(attempt).name

    def load_heartbeat(self, attempt: Attempt) -> HeartbeatRecord:
        try:
            return _parse_heartbeat(json.loads(self.heartbeat_path(attempt).read_text(encoding="utf-8")), attempt)
        except FileNotFoundError:
            return HeartbeatRecord(attempt)
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            self._emit_log(
                f"qa progress: ignoring invalid heartbeat record for {attempt.lane_id} attempt {attempt.attempt}"
            )
            return HeartbeatRecord(attempt)

    def _save_heartbeat(self, record: HeartbeatRecord) -> HeartbeatRecord:
        self._write(self.heartbeat_path(record.attempt), _serialize_heartbeat(record))
        return record

    def record_heartbeat_offer(self, attempt: Attempt, offer: HeartbeatOffer) -> HeartbeatRecord:
        return self._save_heartbeat(replace(self.load_heartbeat(attempt), offer=offer))

    def record_heartbeat_read(self, attempt: Attempt, now: float, outcome: HeartbeatRead) -> HeartbeatRecord:
        return self._save_heartbeat(fold_heartbeat_read(self.load_heartbeat(attempt), now, outcome))

    def retention(self, attempt: Attempt) -> RetentionStatus:
        for path, parse, required in (
            (self.path_for(attempt), _parse_retained_timeline, True),
            (self.observation_path(attempt), _parse_observation, False),
            (self.heartbeat_path(attempt), _parse_heartbeat, False),
        ):
            try:
                parse(json.loads(path.read_text(encoding="utf-8")), attempt)
            except FileNotFoundError:
                if required:
                    return "incomplete"
                continue
            except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
                return "incomplete"
        return "complete"

    def build_path(self, attempt: Attempt) -> Path:
        return self.root / "build" / self.path_for(attempt).name

    def load_build(self, attempt: Attempt) -> BuildAttribution | None:
        try:
            data = self.build_path(attempt).read_bytes()
            if len(data) > BUILD_MAX_BYTES:
                raise ValueError("build record exceeds byte bound")
            return _parse_build(json.loads(data.decode("utf-8")), attempt)
        except FileNotFoundError:
            return None
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            self._emit_log(
                f"qa progress: ignoring invalid build record for {attempt.lane_id} attempt {attempt.attempt}"
            )
            return None

    def attribute_build(self, attempt: Attempt, version: object, role: BuildRole) -> BuildAttribution:
        disk = self.load_build(attempt)
        updated = attribute_build(disk, attempt, version, role)
        if updated != disk:
            self._write(self.build_path(attempt), _serialize_build(updated))
        return updated

    def withdraw_build(self, attempt: Attempt) -> None:
        self.build_path(attempt).unlink(missing_ok=True)

    @staticmethod
    def _write(target: Path, record: dict[str, object]) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(record, sort_keys=True, allow_nan=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return target

    def mark_unavailable(
        self,
        attempt: Attempt,
        *,
        activity_observable: bool = True,
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
    ) -> LaneProgress:
        disk, base = self._prepare_base(
            attempt,
            activity_observable=activity_observable,
            observer="unavailable",
        )
        updated = _fold_seeds(
            base,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )
        if _changed(disk, updated):
            self.save(updated)
        return updated

    def record_stop_reply(
        self,
        attempt: Attempt,
        reply: StopReply,
        *,
        repeat: bool = False,
        activity_observable: bool = True,
        observer: ObserverState | None = "available",
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
    ) -> LaneProgress:
        disk, base = self._prepare_base(
            attempt,
            activity_observable=activity_observable,
            observer=observer,
        )
        seeded = _fold_seeds(
            base,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )
        updated = observe_stop_reply(seeded, attempt, reply, repeat=repeat)
        if _changed(disk, updated):
            self.save(updated)
        return updated

    def record_heartbeat(
        self,
        attempt: Attempt,
        heartbeat: Heartbeat,
        *,
        activity_observable: bool = True,
        observer: ObserverState | None = "available",
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
    ) -> LaneProgress:
        if not isinstance(heartbeat, Heartbeat):
            raise TypeError(f"expected Heartbeat, got {type(heartbeat).__name__}")
        return self._update(
            attempt,
            lambda progress: observe_heartbeat(progress, attempt, heartbeat),
            activity_observable=activity_observable,
            observer=observer,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )

    def record_startup_offer(
        self,
        attempt: Attempt,
        offer: StartupOffer,
        *,
        activity_observable: bool = True,
        observer: ObserverState | None = "available",
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
    ) -> LaneProgress:
        if offer not in STARTUP_OFFERS:
            raise ValueError(f"invalid startup offer: {offer!r}")
        return self._update(
            attempt,
            lambda progress: progress if offer == "unknown" else replace(progress, startup_offer=offer),
            activity_observable=activity_observable,
            observer=observer,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )

    def record_checks(
        self,
        attempt: Attempt,
        state: ChecksState,
        receipt: CheckoutChecks | None = None,
        *,
        activity_observable: bool = True,
        observer: ObserverState | None = "available",
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
    ) -> LaneProgress:
        _validate_checks(state, receipt)
        return self._update(
            attempt,
            lambda progress: observe_checks(progress, attempt, state, receipt),
            activity_observable=activity_observable,
            observer=observer,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )

    def record_provider_state(
        self,
        attempt: Attempt,
        reading: ProviderState,
        *,
        activity_observable: bool = True,
        observer: ObserverState | None = "available",
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
    ) -> LaneProgress:
        if not isinstance(reading, ProviderState):
            raise TypeError(f"expected ProviderState, got {type(reading).__name__}")
        return self._update(
            attempt,
            lambda progress: replace(progress, provider=reading),
            activity_observable=activity_observable,
            observer=observer,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )

    def _update(
        self,
        attempt: Attempt,
        change: Callable[[LaneProgress], LaneProgress],
        *,
        activity_observable: bool,
        observer: ObserverState | None,
        launch_called_at: float | None,
        started_at: float | None,
        agent_id: str | None,
    ) -> LaneProgress:
        disk, base = self._prepare_base(attempt, activity_observable=activity_observable, observer=observer)
        updated = change(
            _fold_seeds(base, launch_called_at=launch_called_at, started_at=started_at, agent_id=agent_id)
        )
        if _changed(disk, updated):
            self.save(updated)
        return updated

    def record(
        self,
        attempt: Attempt,
        milestone: Milestone,
        now: float,
        *,
        activity_observable: bool = True,
        observer: ObserverState | None = "available",
        launch_called_at: float | None = None,
        started_at: float | None = None,
        agent_id: str | None = None,
        pool_member: str | None = None,
        launch_failure: LaunchFailureClass | None = None,
        unresolved_cause: UnresolvedCause | None = None,
    ) -> LaneProgress:
        disk, base = self._prepare_base(
            attempt,
            activity_observable=activity_observable,
            observer=observer,
            pool_member=pool_member,
        )
        seeded = _fold_seeds(
            base,
            launch_called_at=launch_called_at,
            started_at=started_at,
            agent_id=agent_id,
        )
        updated = observe(seeded, attempt, milestone, now)
        if launch_failure is not None:
            if updated.launch_failure not in (None, launch_failure):
                launch_failure = LaunchFailureClass.UNKNOWN
            updated = replace(updated, launch_failure=launch_failure)
        if updated.unresolved_cause is None:
            updated = replace(updated, unresolved_cause=unresolved_cause)
        if _changed(disk, updated):
            self.save(updated)
        return updated
