"""Classify each QA lane attempt's current stage against its budget from a frozen snapshot.

Read-only: reads a qa_lanes export or SQLite snapshot plus the qa-progress tree
and writes nothing. Reports carry no lane ids, run ids, paths or raw errors.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args

from lib.qa_lane_diagnosis import DEFAULT_ACTIVITY_OBSERVABLE_RUNNERS, load_observations, load_observations_from_db
from lib.qa_lane_progress import (
    Attempt,
    LaneProgress,
    ObservationRecord,
    ProgressRecorder,
    _parse_observation,
    _parse_payload,
)
from lib.qa_stage_budget import BudgetDecision, BudgetPolicy, BudgetQuery, decide, stratum_of
from lib.qa_stage_clock import StageClock, _latest_stamp, stage_clock

InputStatus = Literal["bound", "missing-input", "incompatible-input"]
InputReason = Literal[
    "lane-identity-unreadable",
    "lane-identity-conflict",
    "lane-after-snapshot",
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
            "budget_stage": None if decision is None else decision.stage.label,
            "budget_source": None if decision is None else decision.source,
            "budget_seconds": None if decision is None else decision.seconds,
            "status": self.status,
            "reason": self.reason,
        }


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
        _bind(recorder, attempt, roles, started, snapshot)
        for attempt, roles, started in _attempts(lanes, project)
    )
    return WatchInputs(project, cutoff.timestamp(), snapshot, policy, rows)


def _attempts(
    lanes: Iterable[Mapping[str, object]], project: str,
) -> list[tuple[Attempt | None, set[object], float | None]]:
    grouped: dict[object, tuple[Attempt | None, set[object], list[float]]] = {}
    for index, lane in enumerate(lanes):
        if str(lane.get("repo", "")).lower() != project.lower():
            continue
        attempt = _attempt(lane)
        _, roles, starts = grouped.setdefault(attempt or index, (attempt, set(), []))
        roles.add(lane.get("kind"))
        started = lane.get("started_at")
        if isinstance(started, (int, float)) and not isinstance(started, bool):
            starts.append(float(started))
    found = [(attempt, roles, min(starts, default=None)) for attempt, roles, starts in grouped.values()]
    return sorted(found, key=lambda item: (
        item[2] is None,
        item[2] or 0.0,
        ("", "", 0, "") if item[0] is None else (item[0].lane_id, item[0].run_id, item[0].attempt, item[0].runner),
    ))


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
    started: float | None,
    snapshot: float,
) -> WatchInput:
    if attempt is None:
        return WatchInput(None, None, "incompatible-input", "lane-identity-unreadable")
    if len(roles) != 1 or not isinstance(role := next(iter(roles)), str):
        return WatchInput(attempt, None, "incompatible-input", "lane-identity-conflict")
    if started is not None and started > snapshot:
        return WatchInput(attempt, role, "incompatible-input", "lane-after-snapshot")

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
        return WatchInput(attempt, role, "missing-input", record, progress, known)
    return WatchInput(attempt, role, "bound", None, progress, record)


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
