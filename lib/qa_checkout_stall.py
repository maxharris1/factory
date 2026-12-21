"""Decide whether an accepted Claude lane stalled after a verified checkout.

A pure decision function for the QA worker: it never stops a lane itself.
Missing measurement is not proof of inactivity, so every gap abstains.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, get_args

from lib.qa_lane_progress import (
    CONFIRMED_STOP_REPLY_CLASSES,
    COUNT_CAP,
    MAX_GAPS,
    Attempt,
    GapCause,
    HeartbeatOffer,
    HeartbeatRead,
    HeartbeatRecord,
    LaneProgress,
    LaunchFailureClass,
    Milestone,
    ObservationRecord,
    ProviderState,
    ReadTally,
    StopReply,
    fold_heartbeat_read,
    fold_read,
    last_evidence_at,
)
from lib.qa_stage_clock import Observation, StageKey, _fold, _measure, _order, stage_clock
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
_STARTUP_COVERAGES = frozenset(get_args(StartupCoverage))
_HEARTBEAT_OFFERS = frozenset(get_args(HeartbeatOffer))
_HEARTBEAT_READS = frozenset(get_args(HeartbeatRead))
_GAP_CAUSES = get_args(GapCause)
_STRING_FACTS = frozenset({"poll-missed", "heartbeat", "observer-unavailable"})
_HEALTHY_HEARTBEAT_READ = ReadTally(listed=True)
_HEARTBEAT_READ_ORDER: dict[HeartbeatRead, int] = {
    "valid": 0,
    "absent": 1,
    "rejected": 2,
    "read-failed": 3,
}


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
    heartbeat_record: ObservationRecord | None = None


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
    if not _liveness_monitored(item.heartbeat, item.cutoff, policy.stale_after):
        return StallDecision("abstain", "liveness-unmonitored")

    if clock.uncertain or item.future_dated:
        return StallDecision("abstain", "clock-uncertain")
    if clock.visibility == "unobserved":
        return StallDecision("abstain", "observer-gap")
    if (
        clock.visibility not in ("visible", "recovered")
        or clock.state != "waiting"
        or clock.observed is None
        or clock.blind is None
    ):
        return StallDecision("abstain", "clock-uncertain")

    hb_record = item.heartbeat_record
    if hb_record is None or not _heartbeat_history_covers(item.heartbeat, hb_record):
        return StallDecision("abstain", "liveness-unmonitored")
    hb_clock = stage_clock(
        progress, hb_record, project=item.project, cutoff=item.cutoff, stale_after=policy.stale_after,
    )
    if hb_clock.uncertain:
        return StallDecision("abstain", "clock-uncertain")
    if hb_clock.visibility == "unobserved":
        return StallDecision("abstain", "observer-gap")
    if (
        hb_clock.visibility not in ("visible", "recovered")
        or hb_clock.state != "waiting"
        or hb_clock.observed is None
        or hb_clock.blind is None
    ):
        return StallDecision("abstain", "clock-uncertain")

    checkout_at = progress.observed[Milestone.CHECKOUT_DONE]
    spans = _blind_spans(record, checkout_at, item.cutoff, policy.stale_after) + _blind_spans(
        hb_record, checkout_at, item.cutoff, policy.stale_after,
    )
    observed = (item.cutoff - checkout_at) - _measure(spans, checkout_at, item.cutoff)

    evidence_at = last_evidence_at(progress)
    alive = evidence_at if evidence_at is not None and evidence_at > checkout_at else None
    if alive is not None and item.cutoff - alive <= policy.stale_after:
        return StallDecision("wait", "liveness-current", checkout_at, observed)
    anchor = checkout_at if alive is None else alive
    quiet_observed = (item.cutoff - anchor) - _measure(spans, anchor, item.cutoff)
    if quiet_observed >= policy.threshold:
        return StallDecision("candidate", "threshold-met", checkout_at, observed, signal_at=item.cutoff)
    return StallDecision("wait", "below-threshold", checkout_at, observed)


def evaluate_replay(
    observations: Iterable[Observation],
    key: StageKey,
    *,
    cutoff: float,
    policy: StallPolicy,
    heartbeat_offer: HeartbeatOffer = "requested",
    heartbeat_reads: Iterable[tuple[float, HeartbeatRead]] = (),
    startup: StartupCoverage = "requested",
    latest_attempt: int | None = None,
    lane_active: bool = True,
    activity_observable: bool = True,
) -> StallDecision:
    if (
        not isinstance(key, StageKey)
        or not isinstance(key.attempt, Attempt)
        or not isinstance(policy, StallPolicy)
        or not _finite(cutoff)
        or not isinstance(heartbeat_offer, str)
        or heartbeat_offer not in _HEARTBEAT_OFFERS
        or not isinstance(startup, str)
        or startup not in _STARTUP_COVERAGES
        or not isinstance(lane_active, bool)
        or not isinstance(activity_observable, bool)
    ):
        return StallDecision("abstain", "invalid-input")
    resolved_latest = key.attempt.attempt if latest_attempt is None else latest_attempt
    if not (_attempt_number(key.attempt.attempt) and _attempt_number(resolved_latest)):
        return StallDecision("abstain", "invalid-input")
    visible_observations = _collect_observations(observations, key, cutoff)
    if visible_observations is None:
        return StallDecision("abstain", "invalid-input")
    visible_reads = _collect_heartbeat_reads(heartbeat_reads, cutoff)
    if visible_reads is None:
        return StallDecision("abstain", "invalid-input")

    progress = LaneProgress(key.attempt, activity_observable=activity_observable)
    record = ObservationRecord(key.attempt)
    future_dated = False
    for item in sorted(visible_observations, key=_order):
        progress, record = _fold(progress, record, item)
        future_dated |= item.produced_at is not None and item.produced_at > item.seen_at

    heartbeat = HeartbeatRecord(key.attempt, offer=heartbeat_offer)
    heartbeat_record = ObservationRecord(key.attempt)
    for at, outcome in sorted(visible_reads, key=lambda read: (read[0], _HEARTBEAT_READ_ORDER[read[1]])):
        heartbeat = fold_heartbeat_read(heartbeat, at, outcome)
        read = _HEALTHY_HEARTBEAT_READ if outcome in ("valid", "absent") else "poll-missed"
        heartbeat_record = fold_read(heartbeat_record, at, read)

    return evaluate(
        StallInput(
            project=key.project,
            progress=progress,
            record=record,
            heartbeat=heartbeat,
            startup=startup,
            latest_attempt=resolved_latest,
            lane_active=lane_active,
            cutoff=cutoff,
            future_dated=future_dated,
            heartbeat_record=heartbeat_record,
        ),
        policy,
    )


def _blind_spans(
    record: ObservationRecord, entered_at: float, cutoff: float, stale_after: float,
) -> list[tuple[float, float]]:
    spans = [(gap.opened_at, cutoff if gap.closed_at is None else gap.closed_at) for gap in record.gaps]
    if record.quiet != "unknown:not-recorded":
        spans += [(quiet.started_at, quiet.ended_at) for quiet in record.quiet if quiet.length > stale_after]
    if isinstance(record.first_read_at, float) and record.first_read_at - entered_at > stale_after:
        spans.append((entered_at, record.first_read_at))
    return spans


def _heartbeat_history_covers(heartbeat: HeartbeatRecord, hb_record: ObservationRecord) -> bool:
    read_failed = heartbeat.counts.get("read-failed", 0)
    rejected = heartbeat.counts.get("rejected", 0)
    failures = read_failed + rejected
    if failures == 0:
        return True
    if (
        read_failed >= COUNT_CAP
        or rejected >= COUNT_CAP
        or hb_record.gaps_dropped >= COUNT_CAP
        or any(gap.misses >= COUNT_CAP for gap in hb_record.gaps)
        or any(hb_record.counts.get(cause, 0) >= COUNT_CAP for cause in _GAP_CAUSES)
    ):
        return False
    gap_misses = sum(gap.misses for gap in hb_record.gaps)
    recorded_counts = sum(hb_record.counts.get(cause, 0) for cause in _GAP_CAUSES)
    if hb_record.gaps_dropped == 0:
        if gap_misses != failures:
            return False
        if recorded_counts == 0:
            return True
        if hb_record.counts.get("fetch-failed", 0) == 0:
            return recorded_counts == gap_misses
        return recorded_counts >= gap_misses
    return (
        len(hb_record.gaps) == MAX_GAPS
        and hb_record.counts.get("fetch-failed", 0) == 0
        and recorded_counts == failures
        and recorded_counts >= gap_misses + hb_record.gaps_dropped
    )


def _collect_observations(
    observations: Iterable[Observation], key: StageKey, cutoff: float,
) -> list[Observation] | None:
    if isinstance(observations, (str, bytes)):
        return None
    try:
        iterator = iter(observations)
    except TypeError:
        return None
    visible: list[Observation] = []
    for item in iterator:
        if not isinstance(item, Observation):
            return None
        if item.key != key:
            continue
        if not _finite(item.seen_at):
            return None
        if item.produced_at is not None and not _finite(item.produced_at):
            return None
        if not _valid_fact(item.fact):
            return None
        if item.seen_at <= cutoff:
            visible.append(item)
    return visible


def _collect_heartbeat_reads(
    heartbeat_reads: Iterable[tuple[float, HeartbeatRead]], cutoff: float,
) -> list[tuple[float, HeartbeatRead]] | None:
    if isinstance(heartbeat_reads, (str, bytes)):
        return None
    try:
        iterator = iter(heartbeat_reads)
    except TypeError:
        return None
    visible: list[tuple[float, HeartbeatRead]] = []
    for entry in iterator:
        if isinstance(entry, (str, bytes)):
            return None
        try:
            at, outcome = entry
        except (TypeError, ValueError):
            return None
        if not _finite(at) or not isinstance(outcome, str) or outcome not in _HEARTBEAT_READS:
            return None
        if at <= cutoff:
            visible.append((float(at), outcome))
    return visible


def _valid_fact(fact: object) -> bool:
    if isinstance(fact, (Milestone, LaunchFailureClass, StopReply, ProviderState)):
        return True
    if isinstance(fact, ReadTally):
        return isinstance(fact.listed, bool) and all(
            type(value) is int and value >= 0 for value in (fact.fetch_failed, fact.rejected, fact.receipts)
        )
    return isinstance(fact, str) and fact in _STRING_FACTS


def _liveness_monitored(heartbeat: HeartbeatRecord, cutoff: float, stale_after: float) -> bool:
    last_read = heartbeat.last_read
    return (
        heartbeat.offer == "requested"
        and last_read is not None
        and last_read.outcome in ("absent", "valid")
        and cutoff - last_read.at <= stale_after
    )


def _progress_stamps_valid(progress: LaneProgress, cutoff: float) -> bool:
    if not all(
        isinstance(milestone, Milestone) and _finite(at) and at <= cutoff
        for milestone, at in progress.observed.items()
    ):
        return False
    stamps: list[object] = [upload.at for upload in progress.uploads.values()]
    if progress.heartbeat_at is not None:
        stamps.append(progress.heartbeat_at)
    if progress.provider is not None:
        stamps.append(progress.provider.observed_at)
    if progress.stop is not None:
        stamps.append(progress.stop.observed_at)
    return all(_finite(at) and at <= cutoff for at in stamps)


def _record_stamps_valid(record: ObservationRecord, cutoff: float) -> bool:
    stamps: list[object] = []
    if record.last_healthy_at is not None:
        stamps.append(record.last_healthy_at)
    if record.final is not None:
        stamps.append(record.final.at)
    for maybe_at in (record.first_gap_at, record.first_read_at):
        if maybe_at is not None and maybe_at != "unknown:not-recorded":
            stamps.append(maybe_at)
    if record.quiet != "unknown:not-recorded":
        for quiet in record.quiet:
            stamps.extend((quiet.started_at, quiet.ended_at))
    for gap in record.gaps:
        stamps.append(gap.opened_at)
        if gap.closed_at is not None:
            stamps.append(gap.closed_at)
    return all(_finite(at) and at <= cutoff for at in stamps)


def _valid(item: StallInput, policy: StallPolicy) -> bool:
    if not isinstance(item, StallInput) or not isinstance(policy, StallPolicy):
        return False
    if not (
        isinstance(item.project, str)
        and isinstance(policy.runner, str)
        and isinstance(item.progress, LaneProgress)
        and isinstance(item.record, ObservationRecord)
        and isinstance(item.heartbeat, HeartbeatRecord)
        and (item.heartbeat_record is None or isinstance(item.heartbeat_record, ObservationRecord))
        and isinstance(item.lane_active, bool)
        and isinstance(item.future_dated, bool)
    ):
        return False
    attempt = item.progress.attempt
    if not (
        isinstance(attempt, Attempt)
        and isinstance(attempt.lane_id, str)
        and isinstance(attempt.run_id, str)
        and isinstance(attempt.runner, str)
    ):
        return False
    numbers = (item.cutoff, policy.threshold, policy.stale_after)
    if not all(_finite(value) for value in numbers) or policy.threshold <= 0 or policy.stale_after <= 0:
        return False
    if not isinstance(item.startup, str) or item.startup not in _STARTUP_COVERAGES:
        return False
    if not (_attempt_number(attempt.attempt) and _attempt_number(item.latest_attempt)):
        return False
    if item.record.attempt != attempt or item.heartbeat.attempt != attempt or attempt.attempt > item.latest_attempt:
        return False
    if item.heartbeat_record is not None and item.heartbeat_record.attempt != attempt:
        return False
    if item.progress.reached is not None and not isinstance(item.progress.reached, Milestone):
        return False
    if not isinstance(item.progress.activity_observable, bool):
        return False
    if not _progress_stamps_valid(item.progress, item.cutoff):
        return False
    if not _record_stamps_valid(item.record, item.cutoff):
        return False
    if item.heartbeat_record is not None and not _record_stamps_valid(item.heartbeat_record, item.cutoff):
        return False
    last_read = item.heartbeat.last_read
    heartbeat_stamps = (
        None if last_read is None else last_read.at,
        item.heartbeat.first_miss_at,
        item.heartbeat.first_seen_at,
    )
    return all(_finite(at) and at <= item.cutoff for at in heartbeat_stamps if at is not None)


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

