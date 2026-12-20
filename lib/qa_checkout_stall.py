"""Decide whether an accepted Claude lane stalled after a verified checkout.

A pure decision function for the QA worker: it never stops a lane itself.
Missing measurement is not proof of inactivity, so every gap abstains.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from lib.qa_lane_progress import (
    CONFIRMED_STOP_REPLY_CLASSES,
    HeartbeatRecord,
    LaneProgress,
    Milestone,
    ObservationRecord,
)
from lib.qa_stage_clock import Observation, StageKey, _fold, _latest_stamp, _order, stage_clock
from lib.qa_storage import UPLOAD_TARGETS

StartupCoverage = Literal["requested", "omitted:argument-cap", "not-offered", "unknown"]
Decision = Literal["candidate", "wait", "abstain", "defeated"]
Reason = Literal[
    "threshold-met",
    "below-threshold",
    "no-verified-checkout",
    "other-provider",
    "superseded",
    "lane-terminal",
    "progressed",
    "in-flight-result",
    "boot-coverage-unknown",
    "liveness-unmonitored",
    "liveness-current",
    "clock-uncertain",
    "observer-gap",
    "invalid-input",
]

DEFAULT_THRESHOLD_SECONDS = 900.0
DEFAULT_RUNNER = "claude-cloud"
POST_CHECKOUT_UPLOAD_TARGETS = frozenset(UPLOAD_TARGETS) - {"checkout-start", "checkout"}


@dataclass(frozen=True)
class StallPolicy:
    stale_after: float
    threshold: float = DEFAULT_THRESHOLD_SECONDS
    runner: str = DEFAULT_RUNNER


@dataclass(frozen=True)
class StallInput:
    project: str
    progress: LaneProgress
    record: ObservationRecord
    heartbeat: HeartbeatRecord
    startup: StartupCoverage
    latest_attempt: int
    lane_active: bool
    cutoff: float
    future_dated: bool = False


@dataclass(frozen=True)
class StallDecision:
    decision: Decision
    reason: Reason
    checkout_at: float | None = None
    observed: float | None = None
    signal_at: float | None = None


def evaluate(item: StallInput, policy: StallPolicy) -> StallDecision:
    if not _valid(item, policy):
        return StallDecision("abstain", "invalid-input")
    progress, record = item.progress, item.record
    if progress.attempt.runner != policy.runner:
        return StallDecision("defeated", "other-provider")
    if progress.attempt.attempt < item.latest_attempt:
        return StallDecision("defeated", "superseded")

    clock = stage_clock(progress, record, project=item.project, cutoff=item.cutoff, stale_after=policy.stale_after)
    if _terminal(item) or clock.state in ("ended", "handed-over"):
        return StallDecision("defeated", "lane-terminal")
    reached = progress.reached
    if reached is not None and reached > Milestone.CHECKOUT_DONE:
        return StallDecision("defeated", "progressed")
    if POST_CHECKOUT_UPLOAD_TARGETS.intersection(progress.uploads):
        return StallDecision("defeated", "in-flight-result")
    if reached != Milestone.CHECKOUT_DONE or Milestone.CHECKOUT_DONE not in progress.observed:
        return StallDecision("abstain", "no-verified-checkout")

    if item.startup != "requested":
        return StallDecision("abstain", "boot-coverage-unknown")
    if item.heartbeat.offer != "requested":
        return StallDecision("abstain", "liveness-unmonitored")

    if clock.uncertain or item.future_dated:
        return StallDecision("abstain", "clock-uncertain")
    if clock.visibility == "unobserved":
        return StallDecision("abstain", "observer-gap")
    if clock.visibility not in ("visible", "recovered") or clock.state != "waiting" or clock.observed is None:
        return StallDecision("abstain", "clock-uncertain")

    checkout_at = progress.observed[Milestone.CHECKOUT_DONE]
    if clock.observed >= policy.threshold:
        return StallDecision("candidate", "threshold-met", checkout_at, clock.observed, signal_at=item.cutoff)
    return StallDecision("wait", "below-threshold", checkout_at, clock.observed)


def evaluate_replay(
    observations: Iterable[Observation],
    key: StageKey,
    *,
    cutoff: float,
    policy: StallPolicy,
    heartbeat: HeartbeatRecord,
    startup: StartupCoverage = "requested",
    latest_attempt: int | None = None,
    lane_active: bool = True,
    activity_observable: bool = True,
) -> StallDecision:
    progress = LaneProgress(key.attempt, activity_observable=activity_observable)
    record = ObservationRecord(key.attempt)
    future_dated = False
    for item in sorted((o for o in observations if o.key == key and o.seen_at <= cutoff), key=_order):
        progress, record = _fold(progress, record, item)
        future_dated |= item.produced_at is not None and item.produced_at > item.seen_at
    return evaluate(
        StallInput(
            project=key.project,
            progress=progress,
            record=record,
            heartbeat=heartbeat,
            startup=startup,
            latest_attempt=key.attempt.attempt if latest_attempt is None else latest_attempt,
            lane_active=lane_active,
            cutoff=cutoff,
            future_dated=future_dated,
        ),
        policy,
    )


def _valid(item: StallInput, policy: StallPolicy) -> bool:
    attempt = item.progress.attempt
    numbers = (item.cutoff, policy.threshold, policy.stale_after)
    if not all(_finite(value) for value in numbers) or policy.threshold <= 0 or policy.stale_after <= 0:
        return False
    if not (_attempt_number(attempt.attempt) and _attempt_number(item.latest_attempt)):
        return False
    if item.record.attempt != attempt or item.heartbeat.attempt != attempt or attempt.attempt > item.latest_attempt:
        return False
    last_read = item.heartbeat.last_read
    return _latest_stamp(item.progress, item.record) <= item.cutoff and (
        last_read is None or last_read.at <= item.cutoff
    )


def _terminal(item: StallInput) -> bool:
    progress = item.progress
    stop = progress.stop
    provider = progress.provider
    return (
        not item.lane_active
        or item.record.final is not None
        or (stop is not None and stop.reply_class in CONFIRMED_STOP_REPLY_CLASSES)
        or (provider is not None and provider.state in ("finished", "failed"))
    )


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _attempt_number(value: object) -> bool:
    return type(value) is int and value >= 1

