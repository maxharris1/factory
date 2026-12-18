"""Replay the stage watch and the fixed slow-attempt rule on identical as-of ticks."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, get_args

from lib.brief.qa import LaneKind
from lib.qa_lane_diagnosis import _ResolvedAttempt, _slow_attempt_status
from lib.qa_lane_progress import (
    Attempt, LaneProgress, LaunchFailureClass, Milestone, ObservationRecord, ProviderState, ReadTally, StopReply,
)
from lib.qa_stage_budget import BudgetPolicy, Stratum, stratum_of
from lib.qa_stage_clock import Observation, StageKey, _ended_by, _fold, _order
from lib.qa_stage_watch import StageRow, WatchInput, WatchInputs, _classify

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
            "window": [float(self.window_start), float(self.window_stop)],
            "poll_seconds": float(self.poll_seconds),
            "stale_after": float(self.stale_after),
            "fixed_seconds": float(self.fixed_seconds),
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
    stages: Mapping[tuple[Attempt, Rule], tuple[str | None, ...]]
    progress: Mapping[Attempt, tuple[float, ...]]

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
    stages: dict[tuple[Attempt, Rule], list[str | None]] = {(a, rule): [] for a in roles for rule in RULES}
    for tick in polls:
        for attempt, role in roles.items():
            for rule, (verdict, warning) in _judge_at(spec, facts, attempt, role, tick).items():
                verdicts[attempt, rule].append(verdict)
                stages[attempt, rule].append(None if warning is None else warning.stage)
                if warning is not None:
                    first.setdefault((attempt, rule), warning)
    ordered = sorted(first.values(), key=lambda w: (w.warned_at, w.eligible_at, w.rule == "fixed"))
    return Replay(
        spec, polls, tuple(ordered), dict(roles),
        {k: tuple(v) for k, v in verdicts.items()},
        {k: tuple(v) for k, v in stages.items()},
        {a: _progress_times(facts, StageKey(spec.project, a)) for a in roles},
    )


def _judge_at(
    spec: ReplaySpec, facts: Sequence[Observation], attempt: Attempt, role: LaneKind, tick: float,
) -> dict[Rule, tuple[Verdict, FirstWarning | None]]:
    blind: dict[Rule, tuple[Verdict, FirstWarning | None]] = {rule: ("unknown", None) for rule in RULES}
    key = StageKey(spec.project, attempt)
    progress, record = LaneProgress(attempt), ObservationRecord(attempt)
    states = []
    for item in facts:
        if item.key != key or item.seen_at > tick:
            continue
        if item.produced_at is not None and item.produced_at > item.seen_at:
            return blind
        progress, record = _fold(progress, record, item)
        states.append((item.seen_at, progress, record))
    if not progress.observed:
        return blind
    row = _stage_row(spec, role, progress, record, tick)
    found = {"stage": _verdict("stage", row.status)}
    if row.status == "overdue":
        eligible = _first_crossing(spec, role, states, row.clock.entered_at, tick)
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


def _stage_row(
    spec: ReplaySpec, role: LaneKind, progress: LaneProgress, record: ObservationRecord, cutoff: float,
) -> StageRow:
    return _classify(
        WatchInput(progress.attempt, role, "bound", progress=progress, record=record),
        WatchInputs(spec.project, cutoff, cutoff, spec.policy, ()),
        spec.stale_after,
    )


def _first_crossing(
    spec: ReplaySpec,
    role: LaneKind,
    states: Sequence[tuple[float, LaneProgress, ObservationRecord]],
    entered: float,
    tick: float,
) -> float:
    """The first instant the stage clock, fed only the facts seen by then, calls the stage overdue."""
    bounds = [at for at, _, _ in states[1:]] + [tick]
    for (at, progress, record), until in zip(states, bounds):
        if at < entered or at == until:
            continue
        row = _stage_row(spec, role, progress, record, at)
        if row.status == "overdue":
            return at
        if row.status == "within-budget":
            at += row.decision.seconds - row.clock.observed
            # Rounding can land the jump a hair under budget.
            if at < until and _stage_row(spec, role, progress, record, at).status in ("overdue", "within-budget"):
                return at
    return tick


def _progress_times(facts: Sequence[Observation], key: StageKey) -> tuple[float, ...]:
    """When each milestone was first seen, up to the first fact whose source time is after its arrival."""
    progress, record, times = LaneProgress(key.attempt), ObservationRecord(key.attempt), []
    for item in facts:
        if item.key != key:
            continue
        if item.produced_at is not None and item.produced_at > item.seen_at:
            break
        seen = len(progress.observed)
        progress, record = _fold(progress, record, item)
        if len(progress.observed) > seen:
            times.append(item.seen_at)
    return tuple(times)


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
    stage: str | None
    progressed: bool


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
    scores: dict[StageKey, AttemptScore] = {}
    for result in replays:
        for attempt, role in result.roles.items():
            key = StageKey(result.spec.project, attempt)
            if key not in outcomes:
                raise ValueError("every replayed attempt needs a held-out outcome")
            if key in scores:
                raise ValueError("each attempt may be replayed only once")
            outcome = outcomes[key]
            launched = outcome.launched_at is not None
            scored = {rule: _score(result, attempt, rule, outcome) for rule in RULES} if launched else {}
            scores[key] = AttemptScore(key.project, attempt, role, outcome, scored)
    if scores.keys() != outcomes.keys():
        raise ValueError("every held-out outcome needs a replayed attempt")
    return Reconciliation(tuple(scores.values()))


def _score(result: Replay, attempt: Attempt, rule: Rule, outcome: HeldOutcome) -> RuleScore:
    calls = zip(result.ticks, result.verdicts[attempt, rule], result.stages[attempt, rule])
    active = [call for call in calls if outcome.active_at(call[0])]
    warning = next((call for call in active if call[1] == "warned"), None)
    blind = sum(v == "unknown" for _, v, _ in active)
    warned_at, stage, progressed = None, None, False
    if warning is not None:
        warned_at, _, stage = warning
        progressed = any(
            warned_at < t and (outcome.ended_at is None or t < outcome.ended_at) for t in result.progress[attempt]
        )
    if outcome.kind in _CENSORED:
        standing: Standing = "censored"
    elif warned_at is not None:
        standing = "warned"
    elif not active or blind:
        standing = "unknown"
    else:
        standing = "quiet"
    return RuleScore(standing, warned_at, len(active), blind, stage, progressed)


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


Source = Literal["held-out", "fixture"]
Decision = Literal["promote", "hold", "insufficient"]
MIN_PRS = 20
_Z = 1.959964


def promotion(
    reconciliation: Reconciliation, prs: Mapping[StageKey, str], source: Source, min_prs: int = MIN_PRS,
) -> dict[str, object]:
    """Decide whether the stage rule beats the fixed rule, counting each independent PR once."""
    if source not in get_args(Source):
        raise ValueError("unknown evidence source")
    if min_prs < MIN_PRS:
        raise ValueError("the PR floor can be raised but not lowered")
    if any(StageKey(s.project, s.attempt) not in prs for s in reconciliation.scores):
        raise ValueError("every attempt needs its PR")
    labeled = [s for s in reconciliation.scores if s.rules and s.outcome.kind not in _CENSORED]
    ambiguous = {rule: _ambiguous(labeled, rule) for rule in RULES}
    figures = _figures(labeled, prs)
    reasons = _bar(figures, source, min_prs)
    if not reasons and ambiguous["stage"]:
        clear = [s for s in labeled if StageKey(s.project, s.attempt) not in ambiguous["stage"]]
        if _bar(_figures(clear, prs), source, min_prs):
            reasons = ["ambiguous-early-warnings"]
    insufficient = {
        "fixture", "too-few-timeout-prs", "too-few-useful-prs", "too-few-matched-timeout-prs",
        "too-few-matched-useful-prs",
    }
    decision: Decision = "promote" if not reasons else "hold" if set(reasons) - insufficient else "insufficient"
    return {
        "decision": decision,
        "reasons": reasons,
        "source": source,
        "min_prs": min_prs,
        "prs": figures["prs"],
        "support": figures["support"],
        "rules": {rule: {**figures["rules"][rule], "ambiguous_attempts": len(ambiguous[rule])} for rule in RULES},
    }


def _ambiguous(scores: list[AttemptScore], rule: Rule) -> set[StageKey]:
    """Attempts sharing a first warning (group, stage, offset from launch) with an attempt of the opposite outcome."""
    alike: dict[tuple[object, ...], list[AttemptScore]] = {}
    for s in scores:
        score = s.rules[rule]
        if score.standing == "warned" and s.outcome.kind in (*_USEFUL, "timeout"):
            alike.setdefault((s.group, score.stage, score.warned_at - s.outcome.launched_at), []).append(s)
    return {
        StageKey(s.project, s.attempt)
        for same in alike.values()
        if len({s.outcome.kind == "timeout" for s in same}) == 2
        for s in same
    }


def _figures(scores: list[AttemptScore], prs: Mapping[StageKey, str]) -> dict[str, object]:
    def pr(s: AttemptScore) -> str:
        return prs[StageKey(s.project, s.attempt)]

    timeouts = [s for s in scores if s.outcome.kind == "timeout"]
    useful = [s for s in scores if s.outcome.kind in _USEFUL]
    calls = {"timeout": _pr_standings(timeouts, pr), "useful": _pr_standings(useful, pr)}
    support = {stratum: {
        "attempts": len(group),
        "prs": len(calls[stratum]),
        "matched_prs": sum("unknown" not in by_rule.values() for by_rule in calls[stratum].values()),
        "lost_prs": {rule: sum(by_rule[rule] == "unknown" for by_rule in calls[stratum].values()) for rule in RULES},
    } for stratum, group in (("timeout", timeouts), ("useful", useful))}
    matched_useful = [by_rule for by_rule in calls["useful"].values() if "unknown" not in by_rule.values()]
    rules = {}
    for rule in RULES:
        leads: dict[str, list[float]] = {}
        preceded = set()
        for s in timeouts:
            score = s.rules[rule]
            if score.standing != "warned":
                continue
            if score.progressed:
                preceded.add(pr(s))
            else:
                leads.setdefault(pr(s), []).append(s.outcome.ended_at - score.warned_at)
        false = sum(by_rule[rule] == "warned" for by_rule in matched_useful)
        per_pr = [statistics.median(v) for v in leads.values()]
        rules[rule] = {
            "detected": _interval(len(leads), len(calls["timeout"])),
            "preceded_progress": len(preceded - leads.keys()),
            "useful_lead": {"prs": len(per_pr), "median": statistics.median(per_pr), "min": min(per_pr)}
            if per_pr else None,
            "false_warning": _interval(false, len(matched_useful)),
        }
    prs = {stratum: counts["prs"] for stratum, counts in support.items()}
    return {"prs": prs, "support": support, "rules": rules}


def _pr_standings(
    scores: list[AttemptScore], pr: Callable[[AttemptScore], str],
) -> dict[str, dict[Rule, Standing]]:
    found: dict[str, dict[Rule, set[Standing]]] = {}
    for s in scores:
        for rule in RULES:
            found.setdefault(pr(s), {r: set() for r in RULES})[rule].add(s.rules[rule].standing)
    return {
        key: {rule: next(c for c in ("warned", "unknown", "quiet") if c in seen) for rule, seen in by_rule.items()}
        for key, by_rule in found.items()
    }


def _bar(figures: dict[str, object], source: Source, min_prs: int) -> list[str]:
    stage, fixed = figures["rules"]["stage"], figures["rules"]["fixed"]
    reasons = []
    if source != "held-out":
        reasons.append("fixture")
    if figures["prs"]["timeout"] < min_prs:
        reasons.append("too-few-timeout-prs")
    if figures["prs"]["useful"] < min_prs:
        reasons.append("too-few-useful-prs")
    if reasons:
        return reasons
    if stage["detected"]["prs"] < fixed["detected"]["prs"]:
        reasons.append("worse-timeout-coverage")
    lead, baseline = stage["useful_lead"], fixed["useful_lead"]
    if lead is None or (baseline is not None and lead["median"] < baseline["median"]):
        reasons.append("no-useful-lead")
    support = figures["support"]
    for stratum in ("useful", "timeout"):
        if support[stratum]["lost_prs"]["stage"] > support[stratum]["lost_prs"]["fixed"]:
            reasons.append(f"lost-{stratum}-coverage")
    thin = [stratum for stratum in ("useful", "timeout") if support[stratum]["matched_prs"] < min_prs]
    reasons += [f"too-few-matched-{stratum}-prs" for stratum in thin]
    false, other = stage["false_warning"], fixed["false_warning"]
    if "useful" not in thin and (false["prs"] >= other["prs"] or false["wilson"][1] >= other["rate"]):
        reasons.append("not-fewer-false-warnings")
    return reasons


def _interval(part: int, whole: int) -> dict[str, object]:
    return {"prs": part, "of": whole, "rate": _share(part, whole), "wilson": _wilson(part, whole)}


def _wilson(part: int, whole: int) -> tuple[float, float] | None:
    if not whole:
        return None
    rate, spread = part / whole, _Z * _Z / whole
    centre = (rate + spread / 2) / (1 + spread)
    half = _Z * math.sqrt(rate * (1 - rate) / whole + spread / (4 * whole)) / (1 + spread)
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


@dataclass(frozen=True)
class Snapshots:
    observations: tuple[Observation, ...]
    roles: Mapping[Attempt, LaneKind]
    ticks: tuple[float, ...]
    digest: str


@dataclass(frozen=True)
class Ledger:
    outcomes: Mapping[StageKey, HeldOutcome]
    prs: Mapping[StageKey, str]
    digest: str


_LITERAL_FACTS = ("poll-missed", "heartbeat", "observer-unavailable")


def load_snapshots(documents: Iterable[object], project: str) -> Snapshots:
    """Decode consecutive redacted snapshots, rejecting any fact a snapshot could not yet have seen.

    A fact first appears in the snapshot taken next after its `seen_at`, so a fact newer than its snapshot, or
    one an earlier snapshot already covered but lacked, would let the replay act on data it did not have.
    """
    try:
        taken = sorted(((_number(doc["at"]), doc["attempts"]) for doc in documents), key=lambda d: d[0])
        if not taken or any(b[0] <= a[0] for a, b in zip(taken, taken[1:])):
            raise ValueError("snapshot times must be distinct")
        roles: dict[Attempt, LaneKind] = {}
        seen: dict[str, Observation] = {}
        previous = -math.inf
        for at, entries in taken:
            for entry in entries:
                attempt, role = _attempt(entry["attempt"]), entry["role"]
                if role not in get_args(LaneKind) or roles.setdefault(attempt, role) != role:
                    raise ValueError("an attempt needs one known lane role")
                for raw in entry["facts"]:
                    item = _observation(project, attempt, raw)
                    identity = json.dumps([entry["attempt"], raw], sort_keys=True)
                    if identity in seen:
                        continue
                    if not previous < item.seen_at <= at:
                        raise ValueError("a fact must first appear in the snapshot taken next after it was seen")
                    seen[identity] = item
            previous = at
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed snapshot") from exc
    canonical = {"ticks": [at for at, _ in taken], "facts": sorted(seen), "roles": sorted(
        json.dumps([dataclasses.asdict(a), r], sort_keys=True) for a, r in roles.items())}
    return Snapshots(tuple(seen.values()), roles, tuple(at for at, _ in taken), _digest(canonical))


def load_outcomes(document: object, project: str) -> Ledger:
    outcomes: dict[StageKey, HeldOutcome] = {}
    prs: dict[StageKey, str] = {}
    try:
        for row in document:
            key = StageKey(project, _attempt(row["attempt"]))
            if key in outcomes or not isinstance(row["pr"], str) or not row["pr"]:
                raise ValueError("each attempt needs one outcome and a PR")
            launched, ended = row.get("launched_at"), row.get("ended_at")
            outcomes[key] = HeldOutcome(
                row["kind"], None if launched is None else _number(launched), None if ended is None else _number(ended),
            )
            prs[key] = row["pr"]
        canonical = sorted(json.dumps(row, sort_keys=True) for row in document)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed outcome ledger") from exc
    return Ledger(outcomes, prs, _digest(canonical))


def frozen_report(
    spec: ReplaySpec, snapshots: Snapshots, ledger: Ledger, source: Source, min_prs: int = MIN_PRS,
) -> dict[str, object]:
    result = replay(spec, snapshots.observations, snapshots.roles, snapshots.ticks)
    reconciled = reconcile([result], ledger.outcomes)
    return {
        "inputs": {"snapshots": snapshots.digest, "outcomes": ledger.digest},
        "replay": result.report(),
        "reconciliation": reconciled.report(),
        "promotion": promotion(reconciled, ledger.prs, source, min_prs),
    }


def _attempt(raw: Mapping[str, object]) -> Attempt:
    lane_id, run_id, number, runner = raw["lane_id"], raw["run_id"], raw["attempt"], raw["runner"]
    if not all(isinstance(v, str) and v for v in (lane_id, run_id, runner)):
        raise ValueError("attempt identifiers must be nonempty strings")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("attempt number must be a positive integer")
    return Attempt(lane_id, run_id, number, runner)


def _observation(project: str, attempt: Attempt, raw: Mapping[str, object]) -> Observation:
    produced = raw.get("produced_at")
    return Observation(
        StageKey(project, attempt), _number(raw["seen_at"]), _fact(raw["fact"]),
        None if produced is None else _number(produced),
    )


def _fact(raw: object) -> object:
    if isinstance(raw, str):
        if raw in _LITERAL_FACTS:
            return raw
        if raw in Milestone.__members__:
            return Milestone[raw]
        raise ValueError("unknown fact")
    if set(raw) == {"read"}:
        counts = raw["read"]
        if set(counts) - {"listed", "fetch_failed", "rejected", "receipts"}:
            raise ValueError("unknown read field")
        listed = counts.get("listed", False)
        tallies = [counts.get(k, 0) for k in ("fetch_failed", "rejected", "receipts")]
        if not isinstance(listed, bool) or any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in tallies):
            raise ValueError("read tallies must be counts")
        return ReadTally(listed, *tallies)
    if set(raw) == {"stop", "at"}:
        return StopReply(raw["stop"], _number(raw["at"]))
    if set(raw) == {"provider", "at"}:
        return ProviderState(raw["provider"], _number(raw["at"]))
    if set(raw) == {"launch_failure"}:
        return LaunchFailureClass(raw["launch_failure"])
    raise ValueError("unknown fact")


def _number(raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        raise ValueError("expected a finite number")
    return float(raw)


def _digest(canonical: object) -> str:
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
