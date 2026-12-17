"""Time how long one lane attempt has waited at its last observed boundary.

The clock starts at the first trusted observation of forward progress, the
factory's own `seen_at`, never a producer's timestamp.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

from lib.qa_lane_progress import (
    CONFIRMED_STOP_REPLY_CLASSES,
    LAUNCH_FAILURE_PHASE,
    PROVIDER_STATES,
    STOP_REPLY_CLASSES,
    Attempt,
    LaneProgress,
    LaunchFailureClass,
    Milestone,
    ObservationRecord,
    ProviderState,
    ReadTally,
    StopReply,
    fold_read,
    observe,
    observe_stop_reply,
)

ClockState = Literal["waiting", "handed-over", "ended", "unknown"]
Visibility = Literal["visible", "unobserved", "recovered", "unknown"]
EndedBy = Literal[
    "launch-refused",
    "boot-refused",
    "doctor-failed",
    "stopped",
    "provider-finished",
    "provider-failed",
]
Uncertainty = Literal[
    "missing",
    "stale",
    "contradictory",
    "history-dropped",
    "unsupported-channel",
    "visibility-unknown",
]
Fact = (
    Milestone
    | ReadTally
    | LaunchFailureClass
    | StopReply
    | ProviderState
    | Literal["poll-missed", "heartbeat", "observer-unavailable"]
)


@dataclass(frozen=True)
class StageKey:
    project: str
    attempt: Attempt


@dataclass(frozen=True)
class Observation:
    key: StageKey
    seen_at: float
    fact: Fact
    produced_at: float | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.seen_at):
            raise ValueError("seen_at must be finite")


@dataclass(frozen=True)
class StageClock:
    key: StageKey
    cutoff: float
    state: ClockState
    boundary: Milestone | None = None
    entered_at: float | None = None
    waiting: float | None = None
    observed: float | None = None
    blind: float | None = None
    visibility: Visibility | None = None
    ended_by: EndedBy | None = None
    uncertain: tuple[Uncertainty, ...] = ()


def replay(
    observations: Iterable[Observation],
    key: StageKey,
    cutoff: float,
    *,
    stale_after: float,
) -> StageClock:
    progress = LaneProgress(key.attempt)
    record = ObservationRecord(key.attempt)
    future_dated = False
    visible = sorted((o for o in observations if o.key == key and o.seen_at <= cutoff), key=_order)
    for item in visible:
        progress, record = _fold(progress, record, item)
        future_dated |= item.produced_at is not None and item.produced_at > item.seen_at
    clock = stage_clock(progress, record, project=key.project, cutoff=cutoff, stale_after=stale_after)
    if future_dated and "contradictory" not in clock.uncertain:
        return replace(clock, uncertain=(*clock.uncertain, "contradictory"))
    return clock


def stage_clock(
    progress: LaneProgress,
    record: ObservationRecord,
    *,
    project: str,
    cutoff: float,
    stale_after: float,
) -> StageClock:
    """Time the stage from a progress and observation snapshot taken at `cutoff`."""
    key = StageKey(project, progress.attempt)
    if record.attempt != progress.attempt:
        return StageClock(key, cutoff, "unknown", uncertain=("contradictory",))
    reached = progress.reached
    if (reached is not None and reached not in progress.observed) or _latest_stamp(progress, record) > cutoff:
        return StageClock(key, cutoff, "unknown", uncertain=("visibility-unknown",))
    times = [progress.observed[milestone] for milestone in sorted(progress.observed)]
    if times != sorted(times):
        return StageClock(key, cutoff, "unknown", uncertain=("contradictory",))

    uncertain: list[Uncertainty] = []
    if _contradictory(progress):
        uncertain.append("contradictory")
    entered_at = None if reached is None else progress.observed[reached]
    ended_by = _ended_by(progress)
    if reached == Milestone.BUNDLE:
        return StageClock(key, cutoff, "handed-over", reached, entered_at, uncertain=tuple(uncertain))
    if ended_by is not None:
        return StageClock(key, cutoff, "ended", reached, entered_at, ended_by=ended_by, uncertain=tuple(uncertain))
    if reached is None or entered_at is None:
        return StageClock(key, cutoff, "unknown", uncertain=(*uncertain, "missing"))

    waiting = cutoff - entered_at
    visibility, blind = _visibility(progress, record, entered_at, cutoff, stale_after, uncertain)
    return StageClock(
        key,
        cutoff,
        "waiting",
        reached,
        entered_at,
        waiting,
        observed=None if blind is None else waiting - blind,
        blind=blind,
        visibility=visibility,
        uncertain=tuple(uncertain),
    )


def _visibility(
    progress: LaneProgress,
    record: ObservationRecord,
    entered_at: float,
    cutoff: float,
    stale_after: float,
    uncertain: list[Uncertainty],
) -> tuple[Visibility, float | None]:
    timed = record.first_gap_at != "unknown:not-recorded" and bool(record.gaps)
    if (progress.observer == "unavailable" and not timed) or (
        progress.reached == Milestone.RUNNER_ACCEPTED and not progress.activity_observable
    ):
        uncertain.append("unsupported-channel")
        return "unknown", None
    if progress.observer is None or record.first_gap_at == "unknown:not-recorded":
        uncertain.append("missing")
        return "unknown", None
    if not _chronological(record):
        uncertain.append("contradictory")
        return "unknown", None

    last_healthy = record.last_healthy_at
    if last_healthy is None:
        uncertain.append("missing")
    stale = last_healthy is not None and cutoff - last_healthy > stale_after
    if stale:
        uncertain.append("stale")
    open_gap = record.gaps[-1] if record.gaps and record.gaps[-1].closed_at is None else None
    dropped = record.gaps_dropped > 0 and (not record.gaps or entered_at < record.gaps[0].opened_at)
    if dropped:
        uncertain.append("history-dropped")
        return ("unobserved" if open_gap else "unknown"), None
    if last_healthy is None:
        return ("unobserved" if open_gap else "unknown"), None

    blind = 0.0
    recovered = False
    for gap in record.gaps:
        if gap.closed_at is not None and (gap.closed_at > entered_at or gap.opened_at >= entered_at):
            blind += max(0.0, gap.closed_at - max(gap.opened_at, entered_at))
            recovered = True
    if open_gap is not None:
        # Silence longer than `stale_after` before the failed read was already blind.
        blind_since = last_healthy if open_gap.opened_at - last_healthy > stale_after else open_gap.opened_at
        return "unobserved", blind + max(0.0, cutoff - max(blind_since, entered_at))
    if stale:
        return "unobserved", blind + cutoff - max(last_healthy, entered_at)
    return ("recovered" if recovered else "visible"), blind


def _chronological(record: ObservationRecord) -> bool:
    gaps = record.gaps
    if not gaps:
        return record.first_gap_at is None and record.gaps_dropped == 0
    first = record.first_gap_at
    if first is None or (first > gaps[0].opened_at if record.gaps_dropped else first != gaps[0].opened_at):
        return False
    bounds = [at for gap in gaps for at in (gap.opened_at, gap.closed_at) if at is not None]
    if bounds != sorted(bounds):
        return False
    healthy = record.last_healthy_at
    closed = [gap for gap in gaps if gap.closed_at is not None]
    if closed and (healthy is None or healthy < closed[-1].closed_at):
        return False
    return gaps[-1].closed_at is not None or healthy is None or healthy <= gaps[-1].opened_at


def _ended_by(progress: LaneProgress) -> EndedBy | None:
    reached = progress.reached
    if reached == Milestone.BOOT_REFUSED:
        return "boot-refused"
    if reached == Milestone.DOCTOR_FAILED:
        return "doctor-failed"
    if progress.launch_failure is not None and (reached is None or reached <= Milestone.LAUNCH_CALLED):
        return "launch-refused"
    if progress.stop is not None and progress.stop.reply_class in CONFIRMED_STOP_REPLY_CLASSES:
        return "stopped"
    if progress.provider is not None and progress.provider.state in ("finished", "failed"):
        return f"provider-{progress.provider.state}"
    return None


def _contradictory(progress: LaneProgress) -> bool:
    reached = progress.reached
    if reached is None:
        return False
    failed_then_progressed = any(
        failure in progress.observed and reached > failure
        for failure in (Milestone.BOOT_REFUSED, Milestone.DOCTOR_FAILED)
    )
    refused_then_progressed = (
        progress.launch_failure is not None
        and LAUNCH_FAILURE_PHASE[progress.launch_failure] == "pre-invocation"
        and reached > Milestone.LAUNCH_CALLED
    )
    return failed_then_progressed or refused_then_progressed


def _latest_stamp(progress: LaneProgress, record: ObservationRecord) -> float:
    stamps = [*progress.observed.values(), *(upload.at for upload in progress.uploads.values())]
    stamps += [at for at in (progress.heartbeat_at, record.last_healthy_at) if at is not None]
    if progress.provider is not None:
        stamps.append(progress.provider.observed_at)
    if progress.stop is not None:
        stamps.append(progress.stop.observed_at)
    if record.final is not None:
        stamps.append(record.final.at)
    if isinstance(record.first_gap_at, float):
        stamps.append(record.first_gap_at)
    for gap in record.gaps:
        stamps += [at for at in (gap.opened_at, gap.closed_at) if at is not None]
    return max(stamps, default=-math.inf)


def _healthy(read: ReadTally) -> bool:
    return read.listed and read.fetch_failed == 0


def _order(item: Observation) -> tuple[float, int, tuple[object, ...]]:
    # At one instant, progress lands before reads and a failed read lands last, so a tie leaves the lane unobserved.
    fact = item.fact
    if isinstance(fact, Milestone):
        return item.seen_at, 0, (int(fact),)
    if isinstance(fact, LaunchFailureClass):
        return item.seen_at, 1, (fact.value,)
    if isinstance(fact, StopReply):
        return item.seen_at, 2, (STOP_REPLY_CLASSES.index(fact.reply_class),)
    if isinstance(fact, ProviderState):
        return item.seen_at, 3, (PROVIDER_STATES.index(fact.state),)
    if isinstance(fact, ReadTally):
        tally = (fact.listed, fact.fetch_failed, fact.rejected, fact.receipts)
        return item.seen_at, 5 if _healthy(fact) else 6, tally
    return item.seen_at, 7 if fact == "poll-missed" else 4, (fact,)


def _fold(
    progress: LaneProgress,
    record: ObservationRecord,
    item: Observation,
) -> tuple[LaneProgress, ObservationRecord]:
    fact = item.fact
    at = item.seen_at
    if isinstance(fact, Milestone):
        return observe(progress, progress.attempt, fact, at), record
    if isinstance(fact, ReadTally) or fact == "poll-missed":
        return progress, fold_read(record, at, fact)
    if isinstance(fact, LaunchFailureClass):
        return replace(progress, launch_failure=progress.launch_failure or fact), record
    if isinstance(fact, StopReply):
        return observe_stop_reply(progress, progress.attempt, replace(fact, observed_at=at)), record
    if isinstance(fact, ProviderState):
        return replace(progress, provider=replace(fact, observed_at=at)), record
    if fact == "heartbeat":
        return replace(progress, heartbeat_at=at), record
    return replace(progress, observer="unavailable"), record
