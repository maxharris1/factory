"""Replay the stage watch and the fixed slow-attempt rule on identical as-of ticks."""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, get_args

from lib.brief.qa import LaneKind
from lib.qa_lane_diagnosis import _ResolvedAttempt, _slow_attempt_status
from lib.qa_lane_progress import Attempt, LaneProgress, Milestone, ObservationRecord
from lib.qa_stage_budget import BudgetPolicy, Stratum, stratum_of
from lib.qa_stage_clock import Observation, StageKey, _ended_by, _fold, _order
from lib.qa_stage_watch import WatchInput, WatchInputs, _classify

Rule = Literal["stage", "fixed"]
RULES: tuple[Rule, ...] = get_args(Rule)
Verdict = Literal["warned", "quiet", "unknown"]
_QUIET = {"stage": {"within-budget", "ended", "handed-over"}, "fixed": {"pending", "cleared", "censored"}}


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
    roles: Mapping[Attempt, LaneKind]
    verdicts: Mapping[tuple[Attempt, Rule], tuple[Verdict, ...]]

    def report(self) -> dict[str, object]:
        ordinals = {attempt: n for n, attempt in enumerate(self.roles, start=1)}
        gaps = [b - a for a, b in zip(self.ticks, self.ticks[1:])]
        return {
            "spec": self.spec.report(),
            "polls": {
                "observed": len(self.ticks),
                "missed": sum(max(0, round(gap / self.spec.poll_seconds) - 1) for gap in gaps),
                "largest_gap": max(gaps, default=None),
            },
            "warnings": [{
                "ordinal": ordinals[w.attempt],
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
    verdicts: dict[tuple[Attempt, Rule], list[Verdict]] = {(a, rule): [] for a in roles for rule in RULES}
    for tick in polls:
        for attempt, role in roles.items():
            for rule, (verdict, warning) in _judge_at(spec, facts, attempt, role, tick).items():
                verdicts[attempt, rule].append(verdict)
                if warning is not None:
                    first.setdefault((attempt, rule), warning)
    ordered = sorted(first.values(), key=lambda w: (w.warned_at, w.eligible_at, w.rule == "fixed"))
    return Replay(spec, polls, tuple(ordered), dict(roles), {k: tuple(v) for k, v in verdicts.items()})


def _judge_at(
    spec: ReplaySpec, facts: Sequence[Observation], attempt: Attempt, role: LaneKind, tick: float,
) -> dict[Rule, tuple[Verdict, FirstWarning | None]]:
    blind: dict[Rule, tuple[Verdict, FirstWarning | None]] = {rule: ("unknown", None) for rule in RULES}
    key = StageKey(spec.project, attempt)
    progress, record = LaneProgress(attempt), ObservationRecord(attempt)
    for item in facts:
        if item.key != key or item.seen_at > tick:
            continue
        if item.produced_at is not None and item.produced_at > item.seen_at:
            return blind
        progress, record = _fold(progress, record, item)
    if not progress.observed:
        return blind
    row = _classify(
        WatchInput(attempt, role, "bound", progress=progress, record=record),
        WatchInputs(spec.project, tick, tick, spec.policy, ()),
        spec.stale_after,
    )
    found = {"stage": _verdict("stage", row.status)}
    if row.status == "overdue":
        eligible = tick - (row.clock.observed - row.decision.seconds)
        found["stage"] = ("warned", FirstWarning("stage", attempt, role, row.decision.stage.label, eligible, tick))
    if progress.reached == Milestone.BUNDLE or _ended_by(progress) is not None:
        return found | {"fixed": ("quiet", None)}
    status, stage = _slow_attempt_status(
        _ResolvedAttempt(
            id=attempt.lane_id, lane=(), runner=attempt.runner, kind=role, start=None, outcome="active",
            end=None, started=None, activity_observable=progress.activity_observable,
        ),
        (),
        (attempt, dict(progress.observed), progress.activity_observable, progress.observer, progress.stop),
        conflicting=False,
        cutoff=tick,
        threshold=spec.fixed_seconds,
        activity_observable_runners=frozenset(),
    )
    found["fixed"] = _verdict("fixed", status)
    if status == "flagged":
        eligible = progress.observed[Milestone.RUNNER_ACCEPTED] + spec.fixed_seconds
        found["fixed"] = ("warned", FirstWarning("fixed", attempt, role, stage, eligible, tick))
    return found


def _verdict(rule: Rule, status: str) -> tuple[Verdict, None]:
    return ("quiet" if status in _QUIET[rule] else "unknown"), None



OutcomeKind = Literal[
    "pass", "product-fail", "timeout", "launch-refused", "cancelled", "active", "never-launched", "incomplete",
]
Standing = Literal["warned", "quiet", "unknown", "censored"]
_USEFUL = ("pass", "product-fail")
_CENSORED = ("cancelled", "active", "incomplete")
_UNLAUNCHED = ("launch-refused", "never-launched")


@dataclass(frozen=True)
class HeldOutcome:
    kind: OutcomeKind
    launched_at: float | None = None
    ended_at: float | None = None

    def __post_init__(self) -> None:
        if self.kind not in get_args(OutcomeKind):
            raise ValueError("unknown outcome kind")
        times = [t for t in (self.launched_at, self.ended_at) if t is not None]
        if not all(math.isfinite(t) for t in times):
            raise ValueError("outcome times must be finite")
        if (self.launched_at is None) != (self.kind in _UNLAUNCHED):
            raise ValueError("only a launched outcome has a launch time")
        if self.ended_at is None and self.kind in (*_USEFUL, "timeout", "cancelled"):
            raise ValueError("a finished outcome needs its end time")
        if self.kind == "active" and self.ended_at is not None:
            raise ValueError("an active outcome has no end time")
        if len(times) == 2 and self.ended_at < self.launched_at:
            raise ValueError("an outcome cannot end before launch")

    def active_at(self, tick: float) -> bool:
        return self.launched_at is not None and self.launched_at <= tick and (
            self.ended_at is None or tick < self.ended_at
        )


@dataclass(frozen=True)
class RuleScore:
    standing: Standing
    warned_at: float | None
    polls: int
    blind_polls: int


@dataclass(frozen=True)
class AttemptScore:
    project: str
    attempt: Attempt
    lane_role: LaneKind
    outcome: HeldOutcome
    rules: Mapping[Rule, RuleScore]

    @property
    def group(self) -> tuple[str, str, LaneKind, Stratum]:
        return (self.project, self.attempt.runner, self.lane_role, stratum_of(self.attempt))


@dataclass(frozen=True)
class Reconciliation:
    scores: tuple[AttemptScore, ...]

    def report(self) -> dict[str, object]:
        projects = {p: n for n, p in enumerate(dict.fromkeys(s.project for s in self.scores), start=1)}
        groups: dict[tuple[str, str, LaneKind, Stratum], list[AttemptScore]] = {}
        for score in self.scores:
            groups.setdefault(score.group, []).append(score)
        return {
            "groups": [
                {"project": projects[project], "provider": provider, "lane_role": role, "stratum": stratum,
                 **_tally(groups[project, provider, role, stratum])}
                for project, provider, role, stratum in sorted(groups, key=lambda g: (projects[g[0]], *g[1:]))
            ],
            "total": _tally(list(self.scores)),
        }


def reconcile(replays: Iterable[Replay], outcomes: Mapping[StageKey, HeldOutcome]) -> Reconciliation:
    scores = []
    for result in replays:
        for attempt, role in result.roles.items():
            key = StageKey(result.spec.project, attempt)
            if key not in outcomes:
                raise ValueError("every replayed attempt needs a held-out outcome")
            outcome = outcomes[key]
            launched = outcome.launched_at is not None
            scored = {rule: _score(result, attempt, rule, outcome) for rule in RULES} if launched else {}
            scores.append(AttemptScore(key.project, attempt, role, outcome, scored))
    if len(scores) != len(outcomes):
        raise ValueError("every held-out outcome needs a replayed attempt")
    return Reconciliation(tuple(scores))


def _score(result: Replay, attempt: Attempt, rule: Rule, outcome: HeldOutcome) -> RuleScore:
    active = [(t, v) for t, v in zip(result.ticks, result.verdicts[attempt, rule]) if outcome.active_at(t)]
    warned_at = next((t for t, v in active if v == "warned"), None)
    blind = sum(v == "unknown" for _, v in active)
    if outcome.kind in _CENSORED:
        standing: Standing = "censored"
    elif warned_at is not None:
        standing = "warned"
    elif not active or blind:
        standing = "unknown"
    else:
        standing = "quiet"
    return RuleScore(standing, warned_at, len(active), blind)


def _tally(scores: list[AttemptScore]) -> dict[str, object]:
    launched = [s for s in scores if s.rules]
    labeled = [s for s in launched if s.outcome.kind not in _CENSORED]
    useful = [s for s in labeled if s.outcome.kind in _USEFUL]
    timeouts = [s for s in labeled if s.outcome.kind == "timeout"]
    rules = {}
    for rule in RULES:
        standings = [s.rules[rule].standing for s in launched]
        leads = [s.outcome.ended_at - s.rules[rule].warned_at for s in timeouts if s.rules[rule].standing == "warned"]
        polls = sum(s.rules[rule].polls for s in launched)
        rules[rule] = {
            **{standing: standings.count(standing) for standing in get_args(Standing)},
            "active_polls": polls,
            "missing_polls": sum(s.rules[rule].blind_polls for s in launched),
            "coverage": _share(sum(s.rules[rule].standing in ("warned", "quiet") for s in labeled), len(labeled)),
            "warned_on_useful": sum(s.rules[rule].standing == "warned" for s in useful),
            "timeout_recall": _share(len(leads), len(timeouts)),
            "lead_to_timeout": {"median": statistics.median(leads), "min": min(leads), "max": max(leads)}
            if leads else None,
        }
    return {
        "attempts": len(scores),
        "outcomes": {kind: sum(s.outcome.kind == kind for s in scores) for kind in get_args(OutcomeKind)},
        "eligible": len(launched),
        "rules": rules,
        "paired": {"useful": _paired(useful), "timeout": _paired(timeouts)},
    }


def _paired(scores: list[AttemptScore]) -> dict[str, object]:
    cells = [(s.rules["stage"].standing, s.rules["fixed"].standing) for s in scores]
    standings = ("warned", "quiet", "unknown")
    return {
        "cells": {f"{a}/{b}": cells.count((a, b)) for a in standings for b in standings},
        "warned_difference": sum(a == "warned" for a, _ in cells) - sum(b == "warned" for _, b in cells),
    }


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None
