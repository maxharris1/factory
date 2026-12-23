"""The Ticket screen's flow diagram, read from the real statechart.

model/chart.mmd is the ticket loop's chart as the statechart tool draws it
from model/Orchestrator.tla; model/check.sh fails CI when the two differ.
The dashboard parses that file at snapshot time (states, transitions,
colour groups and legend), so the diagram on the Ticket screen is the chart, not
a copy of it: change the chart and the diagram changes.

A job's path is its ticket's history: the start state, then the state each
of the ticket's jobs worked in (build -> building, review -> review, ...),
then the ticket's current workflow state. Where two of those states have no
direct transition, a bridge of at most MAX_BRIDGE steps through the chart is
filled in, avoiding human waits (HUMAN_WAITS) and transitions that require
prior approval (EARNED_IN). Other gaps remain jumps with no edge drawn.
Once the ticket has rows in ticket_transitions, those rows are
the path from the first one on, with their times and no bridge.

A state is finished (is_terminal) when the chart has no way back to work
from it: no state reachable from it lies on a cycle (done, merged, handed-off, ...).
"""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Iterable, Sequence
from functools import cached_property
from pathlib import Path
from typing import NamedTuple

from lib.dispatch.constants import HANDED_OFF_EXTERNALLY

ROOT = Path(__file__).resolve().parent.parent
CHART_PATH = ROOT / "model" / "chart.mmd"
CHART_MAX_BYTES = 256 * 1024
MAX_BRIDGE = 2
OFF_CHART = "no direct transition on the chart"
HUMAN_WAITS = frozenset({"waiting-max", "questions", "awaiting-ok", "waiting-external"})
GROUPS = ("blue", "purple", "orange", "yellow", "teal", "tan")
# The step a job works in, by job action (lib/dispatcher.py _state_for_action,
# plus the Grok Bot wakes that are themselves a state).
JOB_STATES = {
    "plan": "planning",
    "build": "building",
    "review": "review",
    "fix": "fixing",
    "update-from-main": "updating",
    "clarify": "questions",
    "intake-clarify": "intake",
    "stuck": "stuck",
    "blocked": "blocked",
    "capped": "capped",
    "refused": "refused",
    "awaiting-ok": "awaiting-ok",
}
QUEUE_JOB_BEFORE_ROW = frozenset(
    {
        "set-state",
        "plan-gap",
        "t3",
        "t5-answers",
        "cap-resume",
        "handoff-reopen",
        "blocked-resume",
        "overrule-review",
        "blocked-overrule",
        "unsat-fix",
        "update-queued",
        "held-base-update",
        "rebase-queued",
    }
)
# A transition that only an approval won in another state can take: fixing ->
# ship ships the APPROVE a review left on red CI (T2ReadyCovered), so a path
# that skips review never takes it.
EARNED_IN = {
    ("fixing", "ship"): "review",
    ("fixing", "awaiting-ok"): "review",
    ("fixing", "handed-off"): "review",
    ("fixing", "merge-queue"): "review",
    ("fixing", "waiting-external"): "review",
    ("waiting-max", "updating"): "review",
}
NOT_FACTORY_STEPS = frozenset({"Max hands it off (answers state=handed-off)"})
# Plain words under a state's name. Only text: states and transitions all
# come from the chart.
GLOSS = {
    "intake": "ticket",
    "fixing": "revise",
    "handed-off": "ready for review",
    "merge-queue": "approved, waiting to merge",
    "updating": "merging base in",
    "done": "shipped",
    "awaiting-ok": "waiting on a human OK",
}

_STATE = re.compile(r"^  (s\d+): (\S.*?)\s*$")
_LEGEND_ITEM = re.compile(r"^    (lg\d+): (\S.*?)\s*$")
_START = re.compile(r"^  \[\*\] --> (s\d+)\s*$")
_EDGE = re.compile(r"^  (s\d+) --> (s\d+)(?:: (.*?))?\s*$")
_CLASS = re.compile(r"^  class (\w+) (\w+)\s*$")


def parse_chart(text: str) -> dict | None:
    """States, transitions, groups and legend of a stateDiagram-v2 chart in
    the statechart tool's format, or None if it is not one."""
    if "stateDiagram-v2" not in text:
        return None
    names: dict[str, str] = {}
    legend: dict[str, str] = {}
    groups: dict[str, str] = {}
    start: str | None = None
    edges: list[dict] = []
    seen: dict[tuple[str, str], dict] = {}
    raw_edges: list[tuple[str, str, str]] = []
    for line in text.splitlines():
        if match := _LEGEND_ITEM.match(line):
            legend[match.group(1)] = match.group(2)
        elif match := _START.match(line):
            start = start or match.group(1)
        elif match := _EDGE.match(line):
            raw_edges.append((match.group(1), match.group(2), match.group(3) or ""))
        elif match := _CLASS.match(line):
            groups[match.group(1)] = match.group(2)
        elif match := _STATE.match(line):
            names[match.group(1)] = match.group(2)
    if not names or start not in names:
        return None
    for a, b, label in raw_edges:
        if a not in names or b not in names:
            continue
        key = (names[a], names[b])
        if key in seen:
            # One arrow per pair; the labels are joined.
            seen[key]["label"] = " / ".join(x for x in (seen[key]["label"], label) if x)
            continue
        seen[key] = {"from": key[0], "to": key[1], "label": label}
        edges.append(seen[key])

    def group(ident: str) -> str:
        value = groups.get(ident, "")
        return value if value in GROUPS else "other"

    return {
        "start": names[start],
        "states": [{"name": name, "group": group(ident)} for ident, name in names.items()],
        "edges": edges,
        "legend": [{"name": name, "group": group(ident)} for ident, name in legend.items()],
    }


def load_chart(path: Path | None = None) -> dict | None:
    path = CHART_PATH if path is None else path
    try:
        if not path.is_file() or path.stat().st_size > CHART_MAX_BYTES:
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    chart = parse_chart(text)
    if chart is not None:
        chart["source"] = path.name
    return chart


def _bridge(
    adjacency: dict[str, list[str]], a: str, b: str, hops: int, avoid: frozenset[str]
) -> list[str] | None:
    """The shortest path of at most `hops` transitions that needs no prior approval."""
    queue = deque([[a]])
    while queue:
        path = queue.popleft()
        if len(path) - 1 >= hops:
            continue
        for nxt in adjacency.get(path[-1], ()):
            if nxt in path or (path[-1], nxt) in EARNED_IN:
                continue
            if nxt == b:
                return [*path, b]
            if nxt not in avoid:
                queue.append([*path, nxt])
    return None


class JobStep(NamedTuple):
    action: str
    recipient: str
    created_at: float
    started_at: float | None
    finished_at: float | None
    attempt: int = 1
    job: str = ""
    exposure: dict | None = None
    suite_wait_seconds: int | None = None
    handoff: str | None = None
    qa: dict | None = None
    job_parts: list[str] | None = None
    has_stream: bool = False
    ended: str | None = None
    elapsed_seconds: int | None = None
    end_reason: str | None = None

    @property
    def verdict(self) -> str | None:
        if self.action == "review" and self.handoff and self.handoff.isdigit():
            return self.handoff
        return None


class Visit(NamedTuple):
    state: str
    steps: list[JobStep]


class Transition(NamedTuple):
    from_state: str | None
    to_state: str
    at: float
    source: str


def chart_visits(
    chart: dict | None, observed: Iterable[tuple[str | None, JobStep | None]]
) -> list[Visit]:
    known = None if chart is None else chart_facts(chart).names
    adjacency = {} if chart is None else chart_facts(chart).adjacency
    visits: list[Visit] = []
    for state, step in observed:
        if state is None or (known is not None and state not in known):
            continue
        steps = [] if step is None else [step]
        if visits and state == visits[-1].state:
            visits[-1].steps.extend(steps)
            continue
        if visits and chart is not None and state not in adjacency[visits[-1].state]:
            bridge = _bridge(adjacency, visits[-1].state, state, MAX_BRIDGE, HUMAN_WAITS) or []
            visits.extend(Visit(name, []) for name in bridge[1:-1])
        visits.append(Visit(state, steps))
    return visits


def chart_path(chart: dict | None, observed: Iterable[str | None]) -> list[str]:
    """The states a ticket went through, in order, on the chart."""
    return [visit.state for visit in chart_visits(chart, ((state, None) for state in observed))]


def path_edges(chart: dict | None, path: Sequence[str]) -> list[tuple[str, str]]:
    """The chart transitions the path took, in order."""
    if chart is None:
        return []
    edges = {(edge["from"], edge["to"]) for edge in chart["edges"]}
    return [pair for pair in zip(path, path[1:]) if pair in edges]


def successors(chart: dict | None, state: str | None) -> list[str]:
    """The chart's direct successors of `state`, in chart order."""
    if chart is None or state is None:
        return []
    return list(chart_facts(chart).successors(state))


def _reach(adjacency: dict[str, list[str]], state: str) -> set[str]:
    """Every state reachable from `state` by at least one transition."""
    seen: set[str] = set()
    queue = deque(adjacency.get(state, ()))
    while queue:
        nxt = queue.popleft()
        if nxt not in seen:
            seen.add(nxt)
            queue.extend(adjacency.get(nxt, ()))
    return seen


def is_terminal(chart: dict | None, state: str | None) -> bool:
    """True when the chart has no way back to work from `state`: no state
    reachable from it (itself included) lies on a cycle. done, abandoned and
    the other stop states qualify, and so do merged and post-merge, which
    only lead on to done."""
    if chart is None or state is None:
        return False
    return chart_facts(chart).terminal(state)


PIPELINE = ("Ask", "Plan", "Build", "Review", "Ship")
SHIPPED = ("handed-off", "merged", "done", HANDED_OFF_EXTERNALLY)
PHASES = (*PIPELINE, "Shipped", "Stop")
PHASE_OVERRIDES = {"capped": "Stop", **{name: "Shipped" for name in SHIPPED}}


def ticket_phases(chart: dict | None) -> dict[str, str]:
    """Every chart state's board phase, from the legend item that shares its
    colour group, then PHASE_OVERRIDES. In reading order: breadth first along
    paths satisfying EARNED_IN, then any state the start cannot reach."""
    if chart is None:
        return {}
    return dict(chart_facts(chart).phases)


def hops_to_shipped(chart: dict | None, state: str | None) -> int | None:
    if chart is None or state is None:
        return None
    return chart_facts(chart).hops(state)


class ChartFacts:
    def __init__(self, chart: dict) -> None:
        self.chart = chart
        self._terminal: dict[str, bool] = {}
        self._hops: dict[str, int | None] = {}
        self._successors: dict[str, list[str]] = {}

    @cached_property
    def adjacency(self) -> dict[str, list[str]]:
        adjacency: dict[str, list[str]] = {state["name"]: [] for state in self.chart["states"]}
        for edge in self.chart["edges"]:
            if edge["label"] not in NOT_FACTORY_STEPS:
                adjacency[edge["from"]].append(edge["to"])
        return adjacency

    @cached_property
    def names(self) -> frozenset[str]:
        return frozenset(state["name"] for state in self.chart["states"])

    @cached_property
    def labels(self) -> dict[tuple[str, str], str]:
        return {(edge["from"], edge["to"]): edge["label"] for edge in self.chart["edges"]}

    @cached_property
    def phases(self) -> dict[str, str]:
        chart = self.chart
        legend = {item["group"]: item["name"] for item in chart["legend"]}
        groups = {state["name"]: state["group"] for state in chart["states"]}
        order = [name for name, _ in self._walk(chart["start"], to_shipped=False)]
        phases = {}
        for name in dict.fromkeys([*order, *groups]):
            phase = PHASE_OVERRIDES.get(name) or legend.get(groups[name])
            phases[name] = phase if phase in PHASES else "Stop"
        return phases

    def successors(self, state: str) -> list[str]:
        if state not in self._successors:
            self._successors[state] = list(
                dict.fromkeys(edge["to"] for edge in self.chart["edges"] if edge["from"] == state)
            )
        return self._successors[state]

    def terminal(self, state: str) -> bool:
        if state not in self._terminal:
            adjacency = self.adjacency
            self._terminal[state] = state in adjacency and not any(
                name in _reach(adjacency, name) for name in {state} | _reach(adjacency, state)
            )
        return self._terminal[state]

    def hops(self, state: str) -> int | None:
        if state not in self._hops:
            self._hops[state] = self._hops_from(state)
        return self._hops[state]

    def _hops_from(self, state: str) -> int | None:
        return next((distance for name, distance in self._walk(state, to_shipped=True) if name in SHIPPED), None)

    def _walk(self, state: str, *, to_shipped: bool) -> Iterable[tuple[str, int]]:
        adjacency = self.adjacency
        if state not in adjacency:
            return
        earners = frozenset(EARNED_IN.values())
        start = (state, earners & {state})
        hops = {start: 0}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            name, passed = node
            yield name, hops[node]
            # A ticket already in this state may have earned approval before the walk.
            allow_prior_approval = to_shipped and hops[node] == 0
            for nxt in adjacency[name]:
                # Max's move in Linear is not a step the factory takes (#749).
                if to_shipped and nxt == HANDED_OFF_EXTERNALLY:
                    continue
                need = EARNED_IN.get((name, nxt))
                if need is not None and not allow_prior_approval and need not in passed:
                    continue
                ahead = (nxt, passed | (earners & {nxt}))
                if ahead not in hops:
                    hops[ahead] = hops[node] + 1
                    queue.append(ahead)


_held: list = [None, None]


def chart_facts(chart: dict) -> ChartFacts:
    """The ChartFacts for `chart`, kept for the last chart asked about. A
    snapshot asks about one chart thousands of times, and charts are never
    changed after load_chart."""
    if _held[0] is not chart:
        _held[:] = [chart, ChartFacts(chart)]
    return _held[1]


def ticket_phase(phases: dict[str, str], state: str, stuck: bool) -> str:
    return "Stop" if stuck else phases.get(state, "Stop")


def shipped_facts(chart: dict | None, flow: dict) -> dict | None:
    """{at, how} when the ticket's current state is on the Shipped shelf: when
    it first reached a Shipped state, and whether that was a handoff."""
    phases = ticket_phases(chart)
    if phases.get(flow["state"]) != "Shipped":
        return None
    first = next(visit for visit in flow["visits"] if phases.get(visit["state"]) == "Shipped")
    return {
        "at": first["started_at"],
        "how": "handed-off" if first["state"] == "handed-off" else "merged",
    }


def stop_facts(chart: dict | None, flow: dict, stored_state: str, stuck: bool) -> dict | None:
    """{state, at, stopped_in, ways_out} when the board puts the ticket in its
    Stopped group (ticket_phase). A stuck flag on a stored state that is not
    itself a stop reads as stopped in "stuck"."""
    if chart is None:
        return None
    phases = ticket_phases(chart)
    if ticket_phase(phases, stored_state, stuck) != "Stop":
        return None
    stop = stored_state if ticket_phase(phases, stored_state, False) == "Stop" else "stuck"
    visits = flow["visits"]
    index = next(
        (i for i, visit in enumerate(visits) if visit["current"] and visit["state"] == stop),
        None,
    )
    if stop != stored_state:
        stopped_in: str | None = stored_state
    else:
        stopped_in = visits[index - 1]["state"] if index else None
    return {
        "state": stop,
        "at": None if index is None else visits[index]["started_at"],
        "stopped_in": stopped_in,
        "ways_out": [
            {"to": edge["to"], "label": edge["label"]}
            for edge in chart["edges"]
            if edge["from"] == stop
        ],
    }


def anchor_close(flow: dict, closed_at: float | None, now: float) -> dict:
    if closed_at is None or flow["state"] != "abandoned":
        return flow
    age = int(max(0.0, now - closed_at))
    visits = [
        {**visit, "started_at": closed_at, "duration_seconds": age, "time_known": True}
        if visit["current"] and visit["state"] == "abandoned" else visit
        for visit in flow["visits"]
    ]
    return {
        **flow,
        "state_age_seconds": age,
        "visits": visits,
        "all_durations_known": bool(visits) and all(
            visit["duration_seconds"] is not None for visit in visits
        ),
    }


def _started_at(visit: Visit) -> float | None:
    if not visit.steps:
        return None
    step = visit.steps[0]
    return step.created_at if step.started_at is None else step.started_at


def _owning_row(
    transitions: Sequence[Transition],
    floors: Sequence[float],
    ends: Sequence[float],
    state: str,
    created_at: float,
) -> int | None:
    for i, row in enumerate(transitions):
        if row.to_state == state and floors[i] <= created_at < ends[i]:
            return i
    for i, row in enumerate(transitions):
        if row.at <= created_at < ends[i]:
            return i
    return None


def _every_path_visits(chart: dict | None, origin: str | None, target: str, via: str) -> bool:
    if via in (origin, target):
        return True
    if chart is None or origin is None or origin == target:
        return False
    adjacency = chart_facts(chart).adjacency
    avoiding = {
        name: [nxt for nxt in nexts if via not in (nxt, EARNED_IN.get((name, nxt)))]
        for name, nexts in adjacency.items()
    }
    return target in _reach(adjacency, origin) and target not in _reach(avoiding, origin)


def _first_row_floor(
    chart: dict | None, steps: Sequence[tuple[str, JobStep]], first: Transition
) -> float:
    if first.from_state is None:
        return -math.inf
    start = None if chart is None else chart["start"]
    last_other_job, last_state = max(
        ((step.created_at, state) for state, step in steps
         if step.created_at < first.at and state != first.to_state),
        default=(-math.inf, start),
    )
    kept_by_old_visit, *later = sorted(
        (step.created_at, step.attempt) for state, step in steps
        if state == first.to_state and last_other_job < step.created_at < first.at
    ) or [None]
    reopened = [at for at, attempt in later if attempt == 1]
    if not reopened and not _every_path_visits(chart, last_state, first.from_state, first.to_state):
        return last_other_job
    if first.source not in QUEUE_JOB_BEFORE_ROW:
        return first.at
    return max(reopened, default=first.at)


def _recorded_walk(
    chart: dict | None,
    steps: Sequence[tuple[str, JobStep]],
    current: str | None,
    transitions: Sequence[Transition],
    tracked_at: float | None,
) -> tuple[list[Visit], list[float | None]]:
    known = None if chart is None else chart_facts(chart).names
    start = None if chart is None else chart["start"]
    first = transitions[0]
    ends = [row.at for row in transitions[1:]] + [math.inf]
    floors = [_first_row_floor(chart, steps, first), *(row.at for row in transitions[:-1])]
    owned: list[list[JobStep]] = [[] for _ in transitions]
    before = []
    for state, step in steps:
        index = _owning_row(transitions, floors, ends, state, step.created_at)
        if index is None:
            before.append((state, step))
        else:
            owned[index].append(step)
    if first.from_state is None:
        walk = [] if start is None else [Visit(start, [step for _, step in before])]
        opened = tracked_at if tracked_at is not None and tracked_at <= first.at else None
        starts = [opened] * len(walk)
    else:
        walk = chart_visits(chart, [(start, None), *before, (first.from_state, None)])
        starts = [_started_at(visit) for visit in walk]
    recorded = [(row.to_state, row.at, jobs) for row, jobs in zip(transitions, owned)]
    if current is not None and current != transitions[-1].to_state:
        recorded.append((current, None, []))
    for state, began, jobs in recorded:
        if known is not None and state not in known:
            continue
        if walk and walk[-1].state == state:
            walk[-1].steps.extend(jobs)
            continue
        walk.append(Visit(state, jobs))
        starts.append(began)
    return walk, starts


def _visit_at(starts: Sequence[float | None], at: int, created_at: float) -> int:
    begun = [i for i, began in enumerate(starts) if began is not None and began <= created_at]
    if begun:
        return begun[-1]
    return at if at >= 0 else len(starts) - 1


def flow_age_since(
    chart: dict | None,
    history: Sequence[JobStep],
    current: str | None,
    transitions: Sequence[Transition] = (),
) -> float | None:
    """The timestamp `job_flow` measures `state_age_seconds` from, or None."""
    if chart is not None and current is not None and current not in chart_facts(chart).names:
        current = None
    if current is None:
        return None
    if transitions and transitions[-1].to_state == current:
        return transitions[-1].at
    steps = [(JOB_STATES[step.action], step) for step in history if step.action in JOB_STATES]
    if steps and steps[-1][0] == current:
        index = len(steps) - 1
        while index > 0 and steps[index - 1][0] == current:
            index -= 1
        return float(steps[index][1].created_at)
    return None


def retick_flow(flow: dict, age_since: float | None, now: float) -> dict:
    """Return a copy of a cached `job_flow` dict with ticking ages updated for `now`."""
    visits = [
        {**visit, "duration_seconds": int(max(0.0, now - visit["started_at"]))}
        if visit["current"] and visit["started_at"] is not None
        else visit
        for visit in flow["visits"]
    ]
    return {
        **flow,
        "state_age_seconds": None if age_since is None else int(max(0.0, now - age_since)),
        "visits": visits,
    }


def job_flow(
    chart: dict | None,
    history: Sequence[JobStep],
    current: str | None,
    now: float,
    transitions: Sequence[Transition] = (),
    tracked_at: float | None = None,
) -> dict:
    """{state, path, state_age_seconds, next, terminal, visits,
    hops_to_shipped, all_durations_known} for a ticket whose jobs, oldest
    first, are `history` and whose recorded state changes, oldest first,
    are `transitions` (_recorded_walk). `next` is the chart's direct
    successors of the current state; `terminal` says the current state is
    finished (is_terminal). `visits` holds one entry per `path` state:
    {state, who, started_at, duration_seconds, time_known, off_chart,
    reason, current, jobs}, where `jobs` is the visit's steps, oldest
    first, as {job, action, recipient, exposure, suite_wait_seconds,
    handoff, verdict, qa, job_parts, has_stream, finished, ended, end_reason, elapsed_seconds},
    handoff being the job's public comment id, verdict the numeric handoff
    of a review job, qa the job's QA run facts or None, job_parts
    the full job id's two halves or None, has_stream whether the job
    recorded a replayable stream, finished whether it has ended, ended
    its terminal state, end_reason the failure or stop event when known,
    and elapsed_seconds its telemetry row's recorded run time once
    finished, else None. When there is a visit,
    every job in `history` sits in exactly one visit's `jobs`. A visit ends
    when the next one starts, else when its last job finished; the current
    visit counts up to `now`. Unknown times are None."""
    steps = [(JOB_STATES[step.action], step) for step in history if step.action in JOB_STATES]
    if chart is not None and current is not None and current not in chart_facts(chart).names:
        current = None
    if transitions:
        walk, starts = _recorded_walk(chart, steps, current, transitions, tracked_at)
    else:
        start = chart["start"] if chart is not None else None
        walk = chart_visits(chart, [(start, None), *steps, (current, None)])
        starts = [_started_at(visit) for visit in walk]
    path = [visit.state for visit in walk]
    age = None
    if current is not None and transitions and transitions[-1].to_state == current:
        age = int(max(0.0, now - transitions[-1].at))
    elif current is not None and steps and steps[-1][0] == current:
        # Time in state counts from the first job of the run that is still
        # in it, when no recorded transition says when the state began.
        index = len(steps) - 1
        while index > 0 and steps[index - 1][0] == current:
            index -= 1
        age = int(max(0.0, now - float(steps[index][1].created_at)))
    at = max((i for i, state in enumerate(path) if state == current), default=-1)
    phases = {} if chart is None else chart_facts(chart).phases
    labels = {} if chart is None else chart_facts(chart).labels
    jobs = [list(visit.steps) for visit in walk]
    placed = {id(step) for visit in walk for step in visit.steps}
    for step in history:
        if walk and id(step) not in placed:
            jobs[_visit_at(starts, at, step.created_at)].append(step)
    visits = []
    for i, visit in enumerate(walk):
        began = starts[i]
        end = starts[i + 1] if i + 1 < len(walk) else None
        if i == at and began is not None:
            end = now
        elif end is None and visit.steps:
            end = visit.steps[-1].finished_at
        duration = None if began is None or end is None else int(max(0.0, end - began))
        hop = (path[i - 1], visit.state) if i else None
        visits.append({
            "state": visit.state,
            "who": (
                "script"
                if not visit.steps or phases.get(visit.state) == "Stop"
                else visit.steps[0].recipient
            ),
            "started_at": began,
            "duration_seconds": duration,
            "time_known": duration is not None,
            "off_chart": hop is not None and hop not in labels,
            "reason": None if hop is None else labels.get(hop, OFF_CHART),
            "current": i == at,
            "jobs": [
                {"job": step.job, "action": step.action, "recipient": step.recipient, "exposure": step.exposure,
                 "suite_wait_seconds": step.suite_wait_seconds, "handoff": step.handoff,
                 "verdict": step.verdict, "qa": step.qa,
                 "job_parts": step.job_parts, "has_stream": step.has_stream, "finished": step.ended is not None,
                 "ended": step.ended, "end_reason": step.end_reason,
                 "elapsed_seconds": step.elapsed_seconds if step.ended else None}
                for step in sorted(jobs[i], key=lambda step: step.created_at)
            ],
        })
    return {
        "state": current,
        "path": path,
        "state_age_seconds": age,
        "next": successors(chart, current),
        "terminal": is_terminal(chart, current),
        "visits": visits,
        "hops_to_shipped": hops_to_shipped(chart, current),
        "all_durations_known": bool(visits) and all(
            visit["duration_seconds"] is not None for visit in visits
        ),
    }


# --- colours ---------------------------------------------------------------------

STOP_RED = "#f7768e"
FLOWMAP_TINT = {
    "script": "#a9b1d6",
    "claude": "#e0af68",
    "codex": "#7aa2f7",
    "cursor": "#bb9af7",
    "gemini": "#9ece6a",
    "grok": "#73daca",
    "human": "#ff9e64",
}
