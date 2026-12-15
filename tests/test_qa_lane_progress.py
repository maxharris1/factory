from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from lib.qa_cloud import Detail, LaneRow, decide
from lib.qa_lane_progress import (
    SERIALIZED_KEYS,
    Attempt,
    Diagnosis,
    LaneProgress,
    Milestone,
    ProgressRecorder,
    diagnose,
    observe,
)


def _attempt(
    *,
    lane_id: str = "lane-1",
    run_id: str = "run-1",
    attempt: int = 1,
    runner: str = "cursor-cloud",
) -> Attempt:
    return Attempt(lane_id=lane_id, run_id=run_id, attempt=attempt, runner=runner)


def test_duplicate_keeps_first_time() -> None:
    attempt = _attempt()
    initial = LaneProgress(attempt=attempt, activity_observable=True)

    first = observe(initial, attempt, Milestone.CHECKPOINT, 10.0)
    duplicate = observe(first, attempt, Milestone.CHECKPOINT, 20.0)

    assert duplicate == first
    assert duplicate.reached is Milestone.CHECKPOINT
    assert duplicate.observed == {Milestone.CHECKPOINT: 10.0}


@pytest.mark.parametrize(
    "lower",
    [
        Milestone.LAUNCH_CALLED,
        Milestone.RUNNER_ACCEPTED,
        Milestone.FIRST_ACTIVITY,
    ],
)
def test_out_of_order_never_regresses(lower: Milestone) -> None:
    attempt = _attempt()
    initial = LaneProgress(attempt=attempt, activity_observable=True)

    at_checkpoint = observe(initial, attempt, Milestone.CHECKPOINT, 40.0)
    after_late = observe(at_checkpoint, attempt, lower, 50.0)

    assert after_late == at_checkpoint
    assert after_late.reached is Milestone.CHECKPOINT
    assert lower not in after_late.observed

    diagnosis = diagnose(after_late)
    assert diagnosis.stage == "checkpoint-without-bundle"
    assert diagnosis.intervals["launch→accept"] == "unknown:implied"
    assert diagnosis.intervals["accept→activity"] == "unknown:implied"
    assert diagnosis.intervals["activity→checkpoint"] == "unknown:implied"
    assert diagnosis.intervals["checkpoint→bundle"] == "unknown:not-reached"


def test_other_attempt_ignored() -> None:
    attempt_1 = _attempt(attempt=1)
    attempt_2 = _attempt(attempt=2)
    other_lane = _attempt(lane_id="lane-2", attempt=1)
    other_run = _attempt(run_id="run-2", attempt=1)
    other_runner = _attempt(runner="claude-cloud", attempt=1)

    progress = observe(LaneProgress(attempt=attempt_1), attempt_1, Milestone.RUNNER_ACCEPTED, 15.0)

    for foreign in (attempt_2, other_lane, other_run, other_runner):
        updated = observe(progress, foreign, Milestone.CHECKPOINT, 30.0)
        assert updated == progress
        assert updated.attempt == attempt_1
        assert updated.reached is Milestone.RUNNER_ACCEPTED
        assert updated.observed == {Milestone.RUNNER_ACCEPTED: 15.0}


def test_restart_reload_is_monotonic(tmp_path: Path) -> None:
    attempt = _attempt(attempt=1)
    recorder_a = ProgressRecorder(tmp_path)

    recorder_a.record(attempt, Milestone.LAUNCH_CALLED, 10.0)
    recorder_a.record(attempt, Milestone.RUNNER_ACCEPTED, 20.0)
    recorder_a.record(attempt, Milestone.FIRST_ACTIVITY, 30.0)
    saved = recorder_a.record(attempt, Milestone.CHECKPOINT, 40.0)

    files_before = list(tmp_path.iterdir())
    assert len(files_before) == 1
    path = files_before[0]
    assert path.name == "lane-1-1.json"
    bytes_before = path.read_bytes()
    inode_before = path.stat().st_ino

    recorder_b = ProgressRecorder(tmp_path)
    reloaded = recorder_b.load(
        attempt,
        activity_observable=True,
        launch_called_at=5.0,
        started_at=15.0,
        agent_id="agent-1",
    )
    assert reloaded == saved

    after_activity = recorder_b.record(attempt, Milestone.FIRST_ACTIVITY, 35.0)
    after_dup_checkpoint = recorder_b.record(
        attempt,
        Milestone.CHECKPOINT,
        50.0,
        activity_observable=True,
        launch_called_at=5.0,
        started_at=15.0,
        agent_id="agent-1",
    )

    assert after_activity == saved
    assert after_dup_checkpoint == saved
    assert after_dup_checkpoint.reached is Milestone.CHECKPOINT
    assert after_dup_checkpoint.observed == {
        Milestone.LAUNCH_CALLED: 10.0,
        Milestone.RUNNER_ACCEPTED: 20.0,
        Milestone.FIRST_ACTIVITY: 30.0,
        Milestone.CHECKPOINT: 40.0,
    }
    assert after_dup_checkpoint.attempt.attempt == 1
    assert path.read_bytes() == bytes_before
    assert path.stat().st_ino == inode_before
    assert list(tmp_path.iterdir()) == [path]


def test_seed_accept_only_with_agent_id(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)

    without_agent = recorder.load(
        attempt,
        activity_observable=True,
        launch_called_at=10.0,
        started_at=10.0,
        agent_id=None,
    )
    assert without_agent.reached is Milestone.LAUNCH_CALLED
    assert Milestone.RUNNER_ACCEPTED not in without_agent.observed
    assert diagnose(without_agent).stage == "no-runner-response"

    blank_agent = recorder.load(
        attempt,
        activity_observable=True,
        launch_called_at=0.0,
        started_at=5.0,
        agent_id="   ",
    )
    assert blank_agent.reached is Milestone.LAUNCH_CALLED
    assert blank_agent.observed == {Milestone.LAUNCH_CALLED: 0.0}
    assert diagnose(blank_agent).stage == "no-runner-response"

    with_agent = recorder.load(
        attempt,
        activity_observable=True,
        launch_called_at=10.0,
        started_at=18.0,
        agent_id="agent-42",
    )
    assert with_agent.reached is Milestone.RUNNER_ACCEPTED
    assert with_agent.observed == {
        Milestone.LAUNCH_CALLED: 10.0,
        Milestone.RUNNER_ACCEPTED: 18.0,
    }
    assert diagnose(with_agent).stage == "accepted-without-activity"
    assert diagnose(with_agent).intervals["launch→accept"] == 8.0


@pytest.mark.parametrize(
    "payload",
    [
        "{not valid json",
        json.dumps([1, 2, 3]),
        json.dumps({
            "lane_id": "lane-1",
            "run_id": "run-1",
            "attempt": 2,
            "runner": "cursor-cloud",
            "reached": "CHECKPOINT",
            "observed": {"CHECKPOINT": 40.0},
        }),
        json.dumps({
            "lane_id": "other-lane",
            "run_id": "run-1",
            "attempt": 1,
            "runner": "cursor-cloud",
            "reached": "CHECKPOINT",
            "observed": {"CHECKPOINT": 40.0},
        }),
        json.dumps({
            "lane_id": "lane-1",
            "run_id": "run-1",
            "attempt": 1,
            "runner": "cursor-cloud",
            "reached": "BOGUS",
            "observed": {"BOGUS": 40.0},
        }),
        json.dumps({
            "lane_id": "lane-1",
            "run_id": "run-1",
            "attempt": 1,
            "runner": "cursor-cloud",
            "reached": "CHECKPOINT",
            "observed": {"CHECKPOINT": 40.0},
            "agent_id": "secret-leak",
        }),
    ],
)
def test_corrupt_or_foreign_file_starts_empty(tmp_path: Path, payload: str) -> None:
    attempt = _attempt(attempt=1)
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    (tmp_path / "lane-1-1.json").write_text(payload, encoding="utf-8")

    loaded = recorder.load(
        attempt,
        activity_observable=True,
        launch_called_at=10.0,
        started_at=15.0,
        agent_id=None,
    )

    assert loaded.reached is Milestone.LAUNCH_CALLED
    assert loaded.observed == {Milestone.LAUNCH_CALLED: 10.0}
    assert len(logs) == 1


def test_boot_and_doctor_always_unknown() -> None:
    attempt = _attempt()
    stages_seen: set[str] = set()

    for activity_observable in (True, False):
        progress = LaneProgress(attempt=attempt, activity_observable=activity_observable)
        diagnosis = diagnose(progress)
        stages_seen.add(diagnosis.stage)
        assert diagnosis.intervals["boot"] == "unknown:not-reported"
        assert diagnosis.intervals["doctor"] == "unknown:not-reported"

        for idx, milestone in enumerate(Milestone, start=1):
            progress = observe(progress, attempt, milestone, float(idx * 10))
            diagnosis = diagnose(progress)
            stages_seen.add(diagnosis.stage)
            assert diagnosis.intervals["boot"] == "unknown:not-reported"
            assert diagnosis.intervals["doctor"] == "unknown:not-reported"

    assert {
        "no-runner-response",
        "accepted-without-activity",
        "accepted-without-checkpoint",
        "activity-without-checkpoint",
        "checkpoint-without-bundle",
        "handover-complete",
    }.issubset(stages_seen)


def test_unobservable_activity_is_unknown_not_silent() -> None:
    attempt = _attempt(runner="claude-cloud")
    progress = LaneProgress(attempt=attempt, activity_observable=False)
    progress = observe(progress, attempt, Milestone.LAUNCH_CALLED, 10.0)
    progress = observe(progress, attempt, Milestone.RUNNER_ACCEPTED, 15.0)

    accepted_diagnosis = diagnose(progress)
    assert accepted_diagnosis.stage != "accepted-without-activity"
    assert accepted_diagnosis.stage == "accepted-without-checkpoint"
    assert accepted_diagnosis.intervals["launch→accept"] == 5.0
    assert accepted_diagnosis.intervals["accept→activity"] == "unknown:not-observable"
    assert accepted_diagnosis.intervals["activity→checkpoint"] == "unknown:not-observable"
    assert accepted_diagnosis.intervals["checkpoint→bundle"] == "unknown:not-reached"

    progress = observe(progress, attempt, Milestone.CHECKPOINT, 45.0)
    checkpoint_diagnosis = diagnose(progress)
    assert checkpoint_diagnosis.stage == "checkpoint-without-bundle"
    assert checkpoint_diagnosis.stage != "accepted-without-activity"
    assert checkpoint_diagnosis.intervals["accept→activity"] == "unknown:not-observable"
    assert checkpoint_diagnosis.intervals["activity→checkpoint"] == "unknown:not-observable"
    assert checkpoint_diagnosis.intervals["checkpoint→bundle"] == "unknown:not-reached"


def test_silence_has_no_cause() -> None:
    field_names = {f.name for f in dataclasses.fields(Diagnosis)}
    assert field_names.isdisjoint({"cause", "verdict", "result", "product"})

    attempt = _attempt(runner="claude-cloud")
    progress = observe(
        LaneProgress(attempt=attempt, activity_observable=False),
        attempt,
        Milestone.CHECKPOINT,
        40.0,
    )
    assert diagnose(progress).stage == "checkpoint-without-bundle"

    row = LaneRow(
        lane_id="lane-1",
        run_id="run-1",
        job_id="job-1",
        slice=0,
        kind="head",
        lane_no=1,
        scenarios=("qa-1",),
        commit="head-sha",
        base_commit="base-sha",
        runner="claude-cloud",
        agent_id="agent-1",
        agent_url=None,
        state="gap",
        attempt=1,
        reason="no-result-in-time",
        result=None,
        started_at=10.0,
        launch_called_at=5.0,
        pack_keys=None,
    )
    detail = Detail(
        head="head-sha",
        scope="pr",
        runner="claude-cloud",
        arm="control",
        run_id="run-1",
        pr=5597,
        ids=("qa-1",),
        live={"qa-1": {"id": "qa-1", "criterion": "ac-2"}},
        regression=(),
        new=(),
        base_commit="base-sha",
    )

    decision = decide([row], detail)
    assert decision.result == "BLOCKED"
    assert decision.cause != "product"


def test_full_lifecycle_intervals_and_allowlist(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)

    recorder.record(attempt, Milestone.LAUNCH_CALLED, 10.0)
    recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 14.5, agent_id="agent-secret-id")
    recorder.record(attempt, Milestone.FIRST_ACTIVITY, 20.0)
    recorder.record(attempt, Milestone.CHECKPOINT, 35.0)
    final = recorder.record(attempt, Milestone.BUNDLE, 42.5)

    diagnosis = diagnose(final)
    assert diagnosis.stage == "handover-complete"
    assert diagnosis.intervals == {
        "launch→accept": 4.5,
        "accept→activity": 5.5,
        "activity→checkpoint": 15.0,
        "checkpoint→bundle": 7.5,
        "boot": "unknown:not-reported",
        "doctor": "unknown:not-reported",
    }

    raw_text = (tmp_path / "lane-1-1.json").read_text(encoding="utf-8")
    assert "agent-secret-id" not in raw_text
    raw = json.loads(raw_text)
    assert set(raw.keys()) == SERIALIZED_KEYS


def test_unsafe_lane_id_rejected(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path)
    bad = _attempt(lane_id="../escape")
    with pytest.raises(ValueError):
        recorder.load(bad)
