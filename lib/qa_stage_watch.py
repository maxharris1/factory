"""Classify each QA lane attempt's current stage against its budget from a frozen snapshot.

Read-only: reads a qa_lanes export or SQLite snapshot plus the qa-progress tree
and writes nothing. Reports carry no lane ids, run ids, paths or raw errors.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args

from lib.dispatch.schema import QA_LANE_STATES
from lib.qa_lane_diagnosis import DEFAULT_ACTIVITY_OBSERVABLE_RUNNERS, load_observations, load_observations_from_db
from lib.qa_lane_progress import (
    Attempt,
    LaneProgress,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    _parse_observation,
    _parse_payload,
)
from lib.qa_stage_budget import BudgetDecision, BudgetPolicy, BudgetQuery, decide, stratum_of
from lib.qa_stage_clock import StageClock, _latest_stamp, stage_clock

InputStatus = Literal["bound", "missing-input", "incompatible-input"]
ACTIVE_LANE_STATES = ("launching", "running")
InputReason = Literal[
    "lane-identity-unreadable",
    "lane-identity-conflict",
    "lane-after-snapshot",
    "launch-after-snapshot",
    "finish-after-snapshot",
    "lane-observed-after-snapshot",
    "lane-state-unknown",
    "lane-lifecycle-inconsistent",
    "progress-missing",
    "progress-unreadable",
    "progress-attempt-mismatch",
    "observation-missing",
    "observation-unreadable",
    "observation-attempt-mismatch",
    "record-after-snapshot",
]


@dataclass(frozen=True)
class WatchInput:
    attempt: Attempt | None
    lane_role: str | None
    status: InputStatus
    reason: InputReason | None = None
    progress: LaneProgress | None = None
    record: ObservationRecord | None = None
    lane_end: str | None = None

    def report(self, ordinal: int) -> dict[str, object]:
        return {
            "ordinal": ordinal,
            "attempt": None if self.attempt is None else self.attempt.attempt,
            "runner": None if self.attempt is None else self.attempt.runner,
            "lane_role": self.lane_role,
            "reached": None if self.progress is None or self.progress.reached is None else self.progress.reached.name,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class WatchInputs:
    project: str
    cutoff: float
    snapshot_at: float
    policy: BudgetPolicy
    rows: tuple[WatchInput, ...]

    def report(self) -> dict[str, object]:
        statuses = [row.status for row in self.rows]
        return {
            "cutoff": self.cutoff,
            "snapshot_at": self.snapshot_at,
            "policy": self.policy.identity(),
            "counts": {"rows": len(statuses), **{status: statuses.count(status) for status in get_args(InputStatus)}},
            "rows": [row.report(ordinal) for ordinal, row in enumerate(self.rows, start=1)],
        }


StageStatus = Literal[
    "overdue", "within-budget", "unobserved", "uncalibrated", "unknown", "ended", "handed-over",
    "missing-input", "incompatible-input",
]


@dataclass(frozen=True)
class StageRow:
    input: WatchInput
    status: StageStatus
    reason: str | None
    clock: StageClock | None = None
    decision: BudgetDecision | None = None

    def report(self, ordinal: int) -> dict[str, object]:
        clock, decision = self.clock, self.decision
        return {
            **self.input.report(ordinal),
            "input_status": self.input.status,
            "input_reason": self.input.reason,
            "boundary": None if clock is None or clock.boundary is None else clock.boundary.name,
            "entered_at": None if clock is None else clock.entered_at,
            "age": None if clock is None else clock.waiting,
            "observed_age": None if clock is None else clock.observed,
            "visibility": None if clock is None else clock.visibility,
            "checked": _checked(self.input.record, clock),
            "budget_stage": None if decision is None else decision.stage.label,
            "budget_source": None if decision is None else decision.source,
            "budget_seconds": None if decision is None else decision.seconds,
            "status": self.status,
            "reason": self.reason,
        }


Checked = Literal["not-recorded", "result-unreadable", "bundle-unreadable", "not-polled", "result", "no-read"]
OPEN_GAP_CHECKED: Mapping[str, Checked] = {
    "list-failed": "result-unreadable",
    "fetch-failed": "bundle-unreadable",
    "poll-missed": "not-polled",
}


def _checked(record: ObservationRecord | None, clock: StageClock | None) -> Checked | None:
    """`result` also covers an empty read and a result awaiting its bundle."""
    if clock is None or clock.state != "waiting" or clock.boundary != Milestone.CHECKPOINT:
        return None
    if record is None or "unknown:not-recorded" in (record.first_gap_at, record.first_read_at, record.quiet):
        return "not-recorded"
    if record.gaps and record.gaps[-1].closed_at is None:
        return OPEN_GAP_CHECKED.get(record.last_failure, "not-recorded")
    healthy = record.last_healthy_at
    if healthy is not None and healthy > clock.entered_at and "stale" not in clock.uncertain:
        return "result"
    return "no-read"


@dataclass(frozen=True)
class StageWatch:
    inputs: WatchInputs
    stale_after: float
    rows: tuple[StageRow, ...]

    def report(self) -> dict[str, object]:
        statuses = [row.status for row in self.rows]
        inputs = self.inputs.report()
        return {
            "cutoff": inputs["cutoff"],
            "snapshot_at": inputs["snapshot_at"],
            "policy": inputs["policy"],
            "stale_after": self.stale_after,
            "input_counts": inputs["counts"],
            "counts": {"rows": len(statuses), **{status: statuses.count(status) for status in get_args(StageStatus)}},
            "rows": [row.report(ordinal) for ordinal, row in enumerate(self.rows, start=1)],
        }


def classify(inputs: WatchInputs, *, stale_after: float) -> StageWatch:
    return StageWatch(inputs, stale_after, tuple(_classify(row, inputs, stale_after) for row in inputs.rows))


def _classify(row: WatchInput, inputs: WatchInputs, stale_after: float) -> StageRow:
    if row.progress is None:
        return StageRow(row, row.status, row.reason)
    clock = stage_clock(row.progress, row.record, project=inputs.project, cutoff=inputs.cutoff, stale_after=stale_after)
    if "contradictory" in clock.uncertain:
        return StageRow(row, "unknown", "conflicting-evidence", clock)
    if clock.state == "ended":
        return StageRow(row, "ended", clock.ended_by, clock)
    if clock.state == "handed-over":
        return StageRow(row, "handed-over", "bundled", clock)
    if row.lane_end is not None:
        ended = StageClock(clock.key, clock.cutoff, "ended", clock.boundary, clock.entered_at, uncertain=clock.uncertain)
        return StageRow(row, "ended", f"lane-{row.lane_end}", ended)
    if clock.visibility == "unobserved":
        gap_open = bool(row.record.gaps) and row.record.gaps[-1].closed_at is None
        return StageRow(row, "unobserved", "observer-gap" if gap_open else "stale-reads", clock)
    if clock.state == "unknown" or clock.visibility == "unknown":
        return StageRow(row, "unknown", clock.uncertain[0], clock)
    decision = _budget(inputs, row, clock)
    if isinstance(decision, str):
        return StageRow(row, "uncalibrated", decision, clock)
    if decision.abstained:
        return StageRow(row, "uncalibrated", decision.reason, clock, decision)
    if clock.observed >= decision.seconds:
        return StageRow(row, "overdue", "observed-wait-over-budget", clock, decision)
    return StageRow(row, "within-budget", "observed-wait-under-budget", clock, decision)


def _budget(inputs: WatchInputs, row: WatchInput, clock: StageClock) -> BudgetDecision | str:
    attempt = row.attempt
    base = (inputs.project, attempt.runner, row.lane_role, stratum_of(attempt))
    stages = {
        entry.key.stage for entry in inputs.policy.entries
        if entry.key.stage.start == clock.boundary
        and (entry.key.project, entry.key.provider, entry.key.lane_role, entry.key.stratum) == base
    }
    if not stages:
        return "no-entry"
    if len(stages) > 1:
        return "ambiguous-stage"
    return decide(inputs.policy, BudgetQuery(inputs.project, attempt, row.lane_role, stages.pop(), inputs.cutoff))


def load_watch_inputs(
    *,
    project: str,
    progress: Path,
    cutoff: datetime,
    snapshot_at: datetime,
    policy: BudgetPolicy,
    observations: Path | None = None,
    db: Path | None = None,
) -> WatchInputs:
    if (observations is None) == (db is None):
        raise ValueError("read exactly one of an observations export or a database snapshot")
    if snapshot_at > cutoff:
        raise ValueError("snapshot is later than the cutoff")
    lanes = (
        load_observations(observations)
        if observations is not None
        else load_observations_from_db(db, repo=project, until=snapshot_at)
    )
    snapshot = snapshot_at.timestamp()
    recorder = ProgressRecorder(progress)
    rows = tuple(
        _bind(recorder, attempt, roles, lifecycle, snapshot)
        for attempt, roles, lifecycle in _attempts(lanes, project)
    )
    return WatchInputs(project, cutoff.timestamp(), snapshot, policy, rows)


@dataclass(frozen=True)
class LaneRow:
    state: object
    started: float | None
    finished: float | None
    launched: float | None
    observed: float | None
    unreadable: bool


def _attempts(
    lanes: Iterable[Mapping[str, object]], project: str,
) -> list[tuple[Attempt | None, set[object], list[LaneRow]]]:
    grouped: dict[object, tuple[Attempt | None, set[object], list[LaneRow]]] = {}
    for index, lane in enumerate(lanes):
        if str(lane.get("repo", "")).lower() != project.lower():
            continue
        attempt = _attempt(lane)
        _, roles, lifecycle = grouped.setdefault(attempt or index, (attempt, set(), []))
        roles.add(lane.get("kind"))
        lifecycle.append(_lane_row(lane))
    found = [
        (attempt, roles, lifecycle, min((r.started for r in lifecycle if r.started is not None), default=None))
        for attempt, roles, lifecycle in grouped.values()
    ]
    found.sort(key=lambda item: (
        item[3] is None,
        item[3] or 0.0,
        ("", "", 0, "") if item[0] is None else (item[0].lane_id, item[0].run_id, item[0].attempt, item[0].runner),
    ))
    return [item[:3] for item in found]


def _lane_row(lane: Mapping[str, object]) -> LaneRow:
    raw = [lane.get(key) for key in ("started_at", "finished_at", "launch_called_at", "at")]
    stamps = [_stamp(value) for value in raw]
    unreadable = lane.get("lifecycle_unreadable") is True or any(
        value is not None and stamp is None for value, stamp in zip(raw, stamps)
    )
    return LaneRow(lane.get("state"), *stamps, unreadable)


def _stamp(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _lifecycle_fault(lifecycle: list[LaneRow], snapshot: float) -> InputReason | None:
    if any(r.started is not None and r.started > snapshot for r in lifecycle):
        return "lane-after-snapshot"
    if any(r.launched is not None and r.launched > snapshot for r in lifecycle):
        return "launch-after-snapshot"
    if any(r.finished is not None and r.finished > snapshot for r in lifecycle):
        return "finish-after-snapshot"
    if any(r.observed is not None and r.observed > snapshot for r in lifecycle):
        return "lane-observed-after-snapshot"
    if any(r.state not in QA_LANE_STATES for r in lifecycle):
        return "lane-state-unknown"
    if any(r.unreadable for r in lifecycle):
        return "lane-lifecycle-inconsistent"
    if any((r.finished is None) != (r.state in ACTIVE_LANE_STATES) for r in lifecycle):
        return "lane-lifecycle-inconsistent"
    ends = {(r.state, r.finished) for r in lifecycle if r.finished is not None}
    if len(ends) > 1 or any(
        t is not None and t > finished for _, finished in ends for r in lifecycle for t in (r.started, r.launched)
    ):
        return "lane-lifecycle-inconsistent"
    return None


def _terminal_state(lifecycle: list[LaneRow]) -> str | None:
    return next((r.state for r in lifecycle if r.finished is not None), None)


def _attempt(lane: Mapping[str, object]) -> Attempt | None:
    lane_id, run_id, number, runner = (lane.get(key) for key in ("lane_id", "run_id", "attempt", "runner"))
    if not all(isinstance(value, str) and value for value in (lane_id, run_id, runner)):
        return None
    if type(number) is not int or number < 1:
        return None
    return Attempt(lane_id, run_id, number, runner)


def _bind(
    recorder: ProgressRecorder,
    attempt: Attempt | None,
    roles: set[object],
    lifecycle: list[LaneRow],
    snapshot: float,
) -> WatchInput:
    if attempt is None:
        return WatchInput(None, None, "incompatible-input", "lane-identity-unreadable")
    if len(roles) != 1 or not isinstance(role := next(iter(roles)), str):
        return WatchInput(attempt, None, "incompatible-input", "lane-identity-conflict")
    if fault := _lifecycle_fault(lifecycle, snapshot):
        return WatchInput(attempt, role, "incompatible-input", fault)
    lane_end = _terminal_state(lifecycle)

    progress = _read(recorder.path_for(attempt), attempt, "progress", _progress)
    if isinstance(progress, str):
        return WatchInput(attempt, role, _status(progress), progress)
    record = _read(recorder.observation_path(attempt), attempt, "observation", _parse_observation)
    if isinstance(record, str) and record != "observation-missing":
        return WatchInput(attempt, role, "incompatible-input", record)
    known = ObservationRecord(attempt, first_gap_at="unknown:not-recorded") if isinstance(record, str) else record
    if _latest_stamp(progress, known) > snapshot:
        return WatchInput(attempt, role, "incompatible-input", "record-after-snapshot")
    if isinstance(record, str):
        return WatchInput(attempt, role, "missing-input", record, progress, known, lane_end)
    return WatchInput(attempt, role, "bound", None, progress, record, lane_end)


def _progress(raw: object, attempt: Attempt) -> LaneProgress:
    observable = attempt.runner in DEFAULT_ACTIVITY_OBSERVABLE_RUNNERS
    parsed, error = _parse_payload(raw, attempt, activity_observable=observable)
    if parsed is None:
        raise ValueError(error)
    return parsed


def _read(path: Path, attempt: Attempt, kind: str, parse):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return f"{kind}-missing"
    except (OSError, UnicodeDecodeError, ValueError):
        return f"{kind}-unreadable"
    if not isinstance(raw, dict):
        return f"{kind}-unreadable"
    if (raw.get("lane_id"), raw.get("run_id"), raw.get("attempt"), raw.get("runner")) != (
        attempt.lane_id, attempt.run_id, attempt.attempt, attempt.runner,
    ) or type(raw.get("attempt")) is not int:
        return f"{kind}-attempt-mismatch"
    try:
        return parse(raw, attempt)
    except (KeyError, TypeError, ValueError, OverflowError):
        return f"{kind}-unreadable"


def _status(reason: str) -> InputStatus:
    return "missing-input" if reason.endswith("-missing") else "incompatible-input"
