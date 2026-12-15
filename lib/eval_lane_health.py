"""How often required cloud QA lanes return no result, and what that costs (#5515).

Input is a frozen snapshot of `qa_lanes` observations: dicts with `lane_id`,
`repo`, `pr`, `kind`, `slice`, `head` (the PR head the run was for), `runner`,
`started_at`, `state`, `reason`, `at` (epoch seconds the row was read) and
optionally `finished_at`.
Each `lane_id` is one physical attempt. Attempts with the same repo, pr, kind,
slice, head and runner form one logical lane. A launch redirect keeps the
same attempt. Its latest observation before the cutoff, if any, determines
the runner.

Only attempts of `repo` that started in [since, until) count, whatever the job's
later fate (active, cancelled, failed, unmerged). An attempt's outcome is its
latest observation before `until`; observations at or after `until` are ignored,
so later work cannot improve the frozen result. Its start is the
`started_at` of its latest read, since launch restamps the row when it starts
running. An attempt ends at its `finished_at`, else at the first read of its
final state, so rereading a closed row adds no time. A missing or inconsistent
timestamp, no observation before `until`, disagreeing observations at the
latest instant or an unrecognised state make the outcome unknown.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise

OUTCOMES = ("no-result", "missing-handover", "product", "failed", "cancelled", "active", "unknown")
_REASONS = {
    "no-result-in-time": "no-result",
    "ended-without-result": "no-result",
    "handover-timeout": "missing-handover",
    "handover-ended": "missing-handover",
}
_STATES = {"reported": "product", "dropped": "failed", "cancelled": "cancelled",
           "pending": "active", "launching": "active", "running": "active"}
_IDENTITY = ("repo", "pr", "kind", "slice", "head")
_TIMED = frozenset(OUTCOMES) - {"active", "unknown"}


class EvalLaneHealthError(ValueError):
    pass


@dataclass(frozen=True)
class Tally:
    lanes: int = 0
    attempts: int = 0
    retries: int = 0
    attempt_outcomes: dict[str, int] = field(default_factory=dict)
    attempt_seconds: dict[str, float] = field(default_factory=dict)
    first_outcomes: dict[str, int] = field(default_factory=dict)
    final_outcomes: dict[str, int] = field(default_factory=dict)
    timed_lanes: int = 0
    lane_seconds: float = 0


@dataclass(frozen=True)
class LaneHealth:
    groups: dict[tuple[str, str], Tally]


@dataclass(frozen=True)
class _Attempt:
    id: str
    lane: tuple
    start: float
    outcome: str
    end: float | None
    started: float | None


def _epoch(bound: datetime) -> float:
    if bound.utcoffset() != timedelta(0):
        raise EvalLaneHealthError(f"bound {bound.isoformat()} is not UTC")
    return bound.timestamp()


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
    launching = True
    for previous, current in pairwise(sorted(seen, key=lambda o: o["at"])):
        launching = launching and previous["state"] == "launching"
        if previous["runner"] != current["runner"] and (not launching or previous["at"] == current["at"]):
            return False
    return True


def _attempt(lane_id: str, seen: list[dict], until: float) -> _Attempt:
    identities = {tuple(str(o[key]).lower() if key == "repo" else o[key] for key in _IDENTITY) for o in seen}
    if len(identities) > 1 or not _valid_runner_history(seen):
        raise EvalLaneHealthError(f"lane {lane_id} changes identity between observations")
    timed = [o for o in seen if o["at"] is not None]
    before = [o for o in timed if o["at"] < until]
    candidates = before or timed or seen
    last_at = max((o["at"] for o in candidates if o["at"] is not None), default=None)
    last = [o for o in candidates if o["at"] == last_at]
    lane = (*identities.pop(), last[0]["runner"])
    started = _agreed(o["started_at"] for o in last)
    start = min((o["at"] for o in timed), default=None) if started is None else started
    if not before or len(timed) < len(seen):
        return _Attempt(lane_id, lane, start, "unknown", None, started)
    final = _agreed((o["state"], o["reason"]) for o in last)
    finishes = {o.get("finished_at") for o in last}
    if started is None or final is None or len(finishes) > 1 or last_at < started:
        return _Attempt(lane_id, lane, start, "unknown", None, started)
    outcome = _outcome(*final)
    if outcome not in _TIMED:
        return _Attempt(lane_id, lane, start, outcome, None, started)
    changed = max((o["at"] for o in before if (o["state"], o["reason"]) != final), default=None)
    finished = finishes.pop()
    end = finished if finished is not None else min(
        o["at"] for o in before if (o["state"], o["reason"]) == final and (changed is None or o["at"] > changed))
    if not started <= end <= last_at:
        return _Attempt(lane_id, lane, start, "unknown", None, started)
    return _Attempt(lane_id, lane, start, outcome, end, started)


def build(observations: Iterable[dict], *, repo: str, since: datetime, until: datetime) -> LaneHealth:
    start, stop = _epoch(since), _epoch(until)
    by_lane: dict[str, dict[str, dict]] = {}
    for observation in observations:
        if str(observation["repo"]).lower() == repo.lower():
            text = json.dumps(observation, sort_keys=True, default=str)
            by_lane.setdefault(str(observation["lane_id"]), {})[text] = observation
    attempts = [_attempt(lane_id, [seen[key] for key in sorted(seen)], stop) for lane_id, seen in by_lane.items()]

    lanes: dict[tuple, list[_Attempt]] = {}
    for attempt in sorted(attempts, key=lambda a: (a.start is None, a.start or 0, a.id)):
        if attempt.start is not None and start <= attempt.start < stop:
            lanes.setdefault(attempt.lane, []).append(attempt)

    groups: dict[tuple[str, str], dict] = {}
    for (_, _, kind, _, _, runner), tries in lanes.items():
        group = groups.setdefault((runner, kind), {
            "lanes": 0, "attempts": 0, "retries": 0, "attempt_outcomes": Counter(),
            "attempt_seconds": Counter(), "first_outcomes": Counter(), "final_outcomes": Counter(),
            "timed_lanes": 0, "lane_seconds": 0,
        })
        group["lanes"] += 1
        group["attempts"] += len(tries)
        group["retries"] += len(tries) - 1
        for attempt in tries:
            group["attempt_outcomes"][attempt.outcome] += 1
            if attempt.end is not None:
                group["attempt_seconds"][attempt.outcome] += attempt.end - attempt.start
        group["first_outcomes"][tries[0].outcome] += 1
        group["final_outcomes"][tries[-1].outcome] += 1
        if tries[0].started is not None and tries[-1].end is not None:
            group["timed_lanes"] += 1
            group["lane_seconds"] += tries[-1].end - tries[0].start
    return LaneHealth({key: Tally(**{name: dict(value) if isinstance(value, Counter) else value
                                     for name, value in group.items()})
                       for key, group in groups.items()})


def _shares(counts: dict[str, int], total: int) -> str:
    return ", ".join(f"{outcome} {counts.get(outcome, 0)}/{total}" for outcome in OUTCOMES)


def render(health: LaneHealth) -> str:
    lines = []
    for runner, kind in sorted(health.groups):
        tally = health.groups[(runner, kind)]
        lines += [
            f"{runner} {kind}: {tally.lanes} lanes, {tally.attempts} attempts, {tally.retries} retries",
            f"  attempts: {_shares(tally.attempt_outcomes, tally.attempts)}",
            f"  first attempt: {_shares(tally.first_outcomes, tally.lanes)}",
            f"  final: {_shares(tally.final_outcomes, tally.lanes)}",
            f"  time: no-result {tally.attempt_seconds.get('no-result', 0):g}s of "
            f"{sum(tally.attempt_seconds.values()):g}s attempt time; "
            f"{tally.lane_seconds:g}s over {tally.timed_lanes} timed lanes",
        ]
    return "\n".join(lines) + "\n"
