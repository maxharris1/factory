"""Replay the stage watch and the fixed slow-attempt rule on identical as-of ticks."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from lib.brief.qa import LaneKind
from lib.qa_lane_diagnosis import _ResolvedAttempt, _slow_attempt_status
from lib.qa_lane_progress import CONFIRMED_STOP_REPLY_CLASSES, Attempt, LaneProgress, Milestone, ObservationRecord
from lib.qa_stage_budget import BudgetPolicy
from lib.qa_stage_clock import Observation, StageKey, _fold, _order
from lib.qa_stage_watch import WatchInput, WatchInputs, _classify

Rule = Literal["stage", "fixed"]


@dataclass(frozen=True)
class ReplaySpec:
    project: str
    policy: BudgetPolicy
    window_start: float
    window_stop: float
    poll_seconds: float
    stale_after: float
    fixed_seconds: float = 420.0

    def __post_init__(self) -> None:
        numbers = (self.window_start, self.window_stop, self.poll_seconds, self.stale_after, self.fixed_seconds)
        if not all(math.isfinite(n) for n in numbers):
            raise ValueError("spec values must be finite")
        if self.window_stop <= self.window_start or min(self.poll_seconds, self.stale_after, self.fixed_seconds) <= 0:
            raise ValueError("spec needs a forward window and positive cadence, staleness and threshold")

    @property
    def digest(self) -> str:
        canonical = json.dumps({
            "policy": self.policy.identity(),
            "window": [self.window_start, self.window_stop],
            "poll_seconds": self.poll_seconds,
            "stale_after": self.stale_after,
            "fixed_seconds": self.fixed_seconds,
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]

    def report(self) -> dict[str, object]:
        return {
            "digest": self.digest,
            "policy": self.policy.identity(),
            "window_seconds": self.window_stop - self.window_start,
            "poll_seconds": self.poll_seconds,
            "stale_after": self.stale_after,
            "fixed_seconds": self.fixed_seconds,
        }


@dataclass(frozen=True)
class FirstWarning:
    rule: Rule
    attempt: Attempt
    lane_role: LaneKind
    stage: str | None
    eligible_at: float
    warned_at: float


@dataclass(frozen=True)
class Replay:
    spec: ReplaySpec
    ticks: tuple[float, ...]
    warnings: tuple[FirstWarning, ...]
    ordinals: Mapping[Attempt, int]

    def report(self) -> dict[str, object]:
        gaps = [b - a for a, b in zip(self.ticks, self.ticks[1:])]
        return {
            "spec": self.spec.report(),
            "polls": {
                "observed": len(self.ticks),
                "missed": sum(max(0, round(gap / self.spec.poll_seconds) - 1) for gap in gaps),
                "largest_gap": max(gaps, default=None),
            },
            "warnings": [{
                "ordinal": self.ordinals[w.attempt],
                "runner": w.attempt.runner,
                "attempt": w.attempt.attempt,
                "lane_role": w.lane_role,
                "rule": w.rule,
                "stage": w.stage,
                "eligible_at": w.eligible_at,
                "warned_at": w.warned_at,
                "poll_delay": w.warned_at - w.eligible_at,
            } for w in self.warnings],
        }


def replay(
    spec: ReplaySpec,
    observations: Iterable[Observation],
    roles: Mapping[Attempt, LaneKind],
    ticks: Sequence[float],
) -> Replay:
    """Score each attempt in `roles` at every tick inside the window, keeping each rule's first warning."""
    if any(b <= a for a, b in zip(ticks, ticks[1:])):
        raise ValueError("ticks must be strictly increasing snapshot times")
    polls = tuple(t for t in ticks if spec.window_start <= t <= spec.window_stop)
    facts = sorted((o for o in observations if o.key.project == spec.project), key=_order)
    first: dict[tuple[Attempt, Rule], FirstWarning] = {}
    for tick in polls:
        for attempt, role in roles.items():
            for warning in _warnings_at(spec, facts, attempt, role, tick):
                first.setdefault((attempt, warning.rule), warning)
    ordered = sorted(first.values(), key=lambda w: (w.warned_at, w.eligible_at, w.rule == "fixed"))
    return Replay(spec, polls, tuple(ordered), {attempt: n for n, attempt in enumerate(roles, start=1)})


def _warnings_at(
    spec: ReplaySpec, facts: Sequence[Observation], attempt: Attempt, role: LaneKind, tick: float,
) -> list[FirstWarning]:
    key = StageKey(spec.project, attempt)
    progress, record = LaneProgress(attempt), ObservationRecord(attempt)
    for item in facts:
        if item.key != key or item.seen_at > tick:
            continue
        if item.produced_at is not None and item.produced_at > item.seen_at:
            return []
        progress, record = _fold(progress, record, item)
    if not progress.observed:
        return []
    found = []
    row = _classify(
        WatchInput(attempt, role, "bound", progress=progress, record=record),
        WatchInputs(spec.project, tick, tick, spec.policy, ()),
        spec.stale_after,
    )
    if row.status == "overdue":
        eligible = tick - (row.clock.observed - row.decision.seconds)
        found.append(FirstWarning("stage", attempt, role, row.decision.stage.label, eligible, tick))
    status, stage = _slow_attempt_status(
        _ResolvedAttempt(
            id=attempt.lane_id, lane=(), runner=attempt.runner, kind=role, start=None, outcome="active",
            end=None, started=None, activity_observable=progress.activity_observable,
        ),
        _ends(progress),
        (attempt, dict(progress.observed), progress.activity_observable, progress.observer, progress.stop),
        conflicting=False,
        cutoff=tick,
        threshold=spec.fixed_seconds,
        activity_observable_runners=frozenset(),
    )
    if status == "flagged":
        eligible = progress.observed[Milestone.RUNNER_ACCEPTED] + spec.fixed_seconds
        found.append(FirstWarning("fixed", attempt, role, stage, eligible, tick))
    return found


def _ends(progress: LaneProgress) -> list[dict]:
    ends = []
    if progress.provider is not None and progress.provider.state in ("finished", "failed"):
        at = progress.provider.observed_at
        ends.append({"at": at, "finished_at": at, "state": "reported"})
    if progress.stop is not None and progress.stop.reply_class in CONFIRMED_STOP_REPLY_CLASSES:
        at = progress.stop.observed_at
        ends.append({"at": at, "finished_at": at, "state": "cancelled"})
    return ends
