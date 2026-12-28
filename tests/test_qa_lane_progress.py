from __future__ import annotations

import dataclasses
import errno
import getpass
import inspect
import json
import math
import re
import socket
import sqlite3
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn, get_args
from uuid import uuid4

import pytest

from lib import qa_lane_diagnosis, qa_lane_progress, telemetry
from lib import queue as queue_module
from lib.handoff import parse_comment
from lib.qa_cloud import Detail, LaneRow, decide
from lib.qa_lane_diagnosis import RunnerDiagnosis, build_diagnosis, load_progress, render_text, report_to_dict
from lib.qa_lane_progress import (
    CONFIRMED_STOP_REPLY_CLASSES,
    LEGACY_SERIALIZED_KEYS,
    SERIALIZED_KEYS,
    STOP_KEYS,
    STOP_REPLY_CLASSES,
    Attempt,
    Diagnosis,
    LaneProgress,
    Milestone,
    ProgressRecorder,
    StopReply,
    StopReplyClass,
    diagnose,
    observe,
    observe_stop_reply,
    parse_observer_field,
    parse_stop_reply_fields,
)
from lib.qa_recovery import QaFailure
from lib.qa_runners import ActivityEntry, Lane, Launched, LaunchFailed, RunnerOutage, UsageLimit
from lib.qa_runners import _claude_cloud_exec, claude_cloud
from scripts import qa_replay_readiness as readiness
from lib.qa_storage import (
    BUNDLE_NAME,
    LIVE_DIR,
    RESULT_NAME,
    STARTUP_PHASES,
    UPLOAD_OUTCOMES,
    UPLOAD_TARGETS,
    VERDICT_NAME,
    Heartbeat,
    StorageError,
    UploadAttempt,
    lane_prefix,
    parse_heartbeat,
)
from tests.qa_support import REPO, SIGNATURE, STORE
from tests.test_qa_cloud import (
    _GIT_ENV,
    STREAM_SECRET,
    Activity,
    ClaudeCloudCliAdapter,
    Lab,
    _assert_private_startup,
    _claude_cli_assets,
    _end_lane,
    _first_live_key,
    _normalized_job_events,
    _operational_logs,
    _restart,
    _startup_lab,
    _use_runner_backend,
    lane_telemetry,
    replay_root,
    stream_records,
)
from tests.test_qa_cloud_checkpoints import note, png

__all__ = ["_claude_cli_assets", "replay_root"]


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
        json.dumps({
            "lane_id": "lane-1",
            "run_id": "run-1",
            "attempt": 1,
            "runner": "cursor-cloud",
            "reached": "CHECKPOINT",
            "observed": {"CHECKPOINT": 40.0},
            "observer": "maybe",
        }),
        json.dumps({
            "lane_id": "lane-1",
            "run_id": "run-1",
            "attempt": 1,
            "runner": "cursor-cloud",
            "reached": "CHECKPOINT",
            "observed": {"CHECKPOINT": 40.0},
            "observer": True,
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
    legacy_milestones = (
        Milestone.LAUNCH_CALLED,
        Milestone.RUNNER_ACCEPTED,
        Milestone.FIRST_ACTIVITY,
        Milestone.CHECKPOINT,
        Milestone.BUNDLE,
    )

    for activity_observable in (True, False):
        progress = LaneProgress(attempt=attempt, activity_observable=activity_observable)
        diagnosis = diagnose(progress)
        stages_seen.add(diagnosis.stage)
        assert diagnosis.intervals["checkout"] == "unknown:not-reported"
        assert diagnosis.intervals["boot"] == "unknown:not-reported"
        assert diagnosis.intervals["doctor"] == "unknown:not-reported"

        for idx, milestone in enumerate(legacy_milestones, start=1):
            progress = observe(progress, attempt, milestone, float(idx * 10))
            diagnosis = diagnose(progress)
            stages_seen.add(diagnosis.stage)
            assert diagnosis.intervals["checkout"] == "unknown:not-reported"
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
        "checkout": "unknown:not-reported",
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


@pytest.mark.parametrize(
    ("observer", "milestones", "expected_stage", "expected_accept_activity", "expected_activity_checkpoint"),
    [
        (
            "unavailable",
            {Milestone.RUNNER_ACCEPTED: 10.0},
            "accepted-observer-unavailable",
            "unknown:not-observable",
            "unknown:not-observable",
        ),
        (
            "unavailable",
            {Milestone.RUNNER_ACCEPTED: 10.0, Milestone.FIRST_ACTIVITY: 25.0},
            "accepted-observer-unavailable",
            15.0,
            "unknown:not-observable",
        ),
        (
            "unavailable",
            {Milestone.RUNNER_ACCEPTED: 10.0, Milestone.CHECKPOINT: 30.0},
            "checkpoint-without-bundle",
            "unknown:not-observable",
            "unknown:not-observable",
        ),
        (
            "unavailable",
            {Milestone.RUNNER_ACCEPTED: 10.0, Milestone.CHECKPOINT: 30.0, Milestone.BUNDLE: 40.0},
            "handover-complete",
            "unknown:not-observable",
            "unknown:not-observable",
        ),
        (
            "available",
            {Milestone.RUNNER_ACCEPTED: 10.0},
            "accepted-without-activity",
            "unknown:not-reached",
            "unknown:not-reached",
        ),
    ],
    ids=[
        "unavailable-accepted",
        "unavailable-first-activity",
        "unavailable-checkpoint",
        "unavailable-bundle",
        "available-accepted-control",
    ],
)
def test_observer_state_diagnosis(
    observer: str,
    milestones: dict[Milestone, float],
    expected_stage: str,
    expected_accept_activity: float | str,
    expected_activity_checkpoint: float | str,
) -> None:
    attempt = _attempt()
    progress = LaneProgress(attempt=attempt, activity_observable=True, observer=observer)
    for milestone, ts in milestones.items():
        progress = observe(progress, attempt, milestone, ts)

    diagnosis = diagnose(progress)
    assert diagnosis.stage == expected_stage
    assert diagnosis.intervals["accept→activity"] == expected_accept_activity
    assert diagnosis.intervals["activity→checkpoint"] == expected_activity_checkpoint


def test_legacy_record_without_observer_is_unknown(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    path = recorder.path_for(attempt)
    path.write_text(
        json.dumps({
            "lane_id": attempt.lane_id,
            "run_id": attempt.run_id,
            "attempt": attempt.attempt,
            "runner": attempt.runner,
            "reached": "RUNNER_ACCEPTED",
            "observed": {"RUNNER_ACCEPTED": 10.0},
        }),
        encoding="utf-8",
    )

    loaded = recorder.load(attempt)
    assert loaded.observer is None
    diag = diagnose(loaded)
    assert diag.stage == "accepted-observer-unknown"
    assert diag.intervals["accept→activity"] == "unknown:not-recorded"
    assert diag.intervals["activity→checkpoint"] == "unknown:not-recorded"

    updated = recorder.record(attempt, Milestone.CHECKPOINT, 30.0)
    assert updated.observer is None
    assert diagnose(updated).stage == "checkpoint-without-bundle"
    assert diagnose(updated).intervals["accept→activity"] == "unknown:not-recorded"
    assert diagnose(updated).intervals["activity→checkpoint"] == "unknown:not-recorded"

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert set(raw.keys()) == SERIALIZED_KEYS
    assert raw["observer"] is None

    cp_attempt = _attempt(lane_id="lane-legacy-cp")
    cp_path = recorder.path_for(cp_attempt)
    cp_path.write_text(
        json.dumps({
            "lane_id": cp_attempt.lane_id,
            "run_id": cp_attempt.run_id,
            "attempt": cp_attempt.attempt,
            "runner": cp_attempt.runner,
            "reached": "CHECKPOINT",
            "observed": {"RUNNER_ACCEPTED": 10.0, "CHECKPOINT": 30.0},
        }),
        encoding="utf-8",
    )
    cp_loaded = recorder.load(cp_attempt)
    assert cp_loaded.observer is None
    assert diagnose(cp_loaded).stage == "checkpoint-without-bundle"


def test_activity_flag_is_optional_for_old_records_and_strictly_boolean(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path)
    attempt = _attempt()
    recorder.record(attempt, Milestone.CHECKPOINT, 10.0)
    path = recorder.path_for(attempt)
    raw = json.loads(path.read_text())
    assert raw.pop("activity_observable") is True
    path.write_text(json.dumps(raw))
    loaded = recorder.load(attempt, activity_observable=False)
    assert loaded.observer == "available" and loaded.reached == Milestone.CHECKPOINT
    assert not loaded.activity_observable
    path.write_text(json.dumps({**raw, "activity_observable": "false"}))
    assert recorder.load(attempt).reached is None


def test_observer_is_sticky(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)

    recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 10.0, observer="available")
    marked = recorder.mark_unavailable(attempt)
    assert marked.observer == "unavailable"
    assert marked.reached is Milestone.RUNNER_ACCEPTED

    raw = json.loads(recorder.path_for(attempt).read_text(encoding="utf-8"))
    assert raw["observer"] == "unavailable"
    assert recorder.load(attempt, observer="available").observer == "unavailable"

    after_record = recorder.record(attempt, Milestone.CHECKPOINT, 25.0, observer="available")
    assert after_record.observer == "unavailable"
    assert json.loads(recorder.path_for(attempt).read_text(encoding="utf-8"))["observer"] == "unavailable"

    after_observe = observe(after_record, attempt, Milestone.BUNDLE, 40.0)
    assert after_observe.observer == "unavailable"

    fresh_attempt = _attempt(lane_id="lane-fresh-unavail")
    fresh_marked = recorder.mark_unavailable(fresh_attempt)
    assert fresh_marked.observer == "unavailable"
    assert fresh_marked.reached is None
    assert recorder.path_for(fresh_attempt).exists()
    assert json.loads(recorder.path_for(fresh_attempt).read_text(encoding="utf-8"))["observer"] == "unavailable"

    same_ms_attempt = _attempt(lane_id="lane-same-milestone")
    recorder.record(same_ms_attempt, Milestone.RUNNER_ACCEPTED, 10.0, observer="available")
    saved_same_ms = recorder.record(same_ms_attempt, Milestone.RUNNER_ACCEPTED, 20.0, observer="unavailable")
    assert saved_same_ms.observer == "unavailable"
    assert saved_same_ms.observed == {Milestone.RUNNER_ACCEPTED: 10.0}
    assert json.loads(recorder.path_for(same_ms_attempt).read_text(encoding="utf-8"))["observer"] == "unavailable"


@pytest.mark.parametrize(
    ("runner", "activity_observable"),
    [
        ("cursor-cloud", True),
        ("cursor-cloud", False),
        ("claude-cloud", False),
    ],
    ids=["cursor-full", "cursor-private", "claude-cloud"],
)
@pytest.mark.parametrize(
    ("stop_at", "expected_stage", "expected_intervals"),
    [
        (
            Milestone.RUNNER_ACCEPTED,
            None,
            {
                "launch→accept": 4.0,
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": "unknown:not-reported",
                "boot": "unknown:not-reported",
                "doctor": "unknown:not-reported",
            },
        ),
        (
            Milestone.CHECKOUT_STARTED,
            "checkout-in-progress",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": "unknown:not-reached",
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": "unknown:not-reached",
                "boot": "unknown:not-reached",
                "doctor": "unknown:not-reached",
            },
        ),
        (
            Milestone.CHECKOUT_DONE,
            "checkout-without-boot",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": "unknown:not-reached",
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": 7.5,
                "boot": "unknown:not-reached",
                "doctor": "unknown:not-reached",
            },
        ),
        (
            Milestone.BOOT_STARTED,
            "boot-without-ready",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": "unknown:not-reached",
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": 7.5,
                "boot": "unknown:not-reached",
                "doctor": "unknown:not-reached",
            },
        ),
        (
            Milestone.APP_READY,
            "ready-without-doctor",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": "unknown:not-reached",
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": 7.5,
                "boot": 5.5,
                "doctor": "unknown:not-reached",
            },
        ),
        (
            Milestone.DOCTOR_FAILED,
            "doctor-failed",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": "unknown:not-reached",
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": 7.5,
                "boot": 5.5,
                "doctor": 4.5,
            },
        ),
        (
            Milestone.DOCTOR_PASSED,
            "doctor-without-checkpoint",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": "unknown:not-reached",
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": 7.5,
                "boot": 5.5,
                "doctor": 6.5,
            },
        ),
        (
            Milestone.CHECKPOINT,
            "checkpoint-without-bundle",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": 35.0,
                "checkpoint→bundle": "unknown:not-reached",
                "checkout": 7.5,
                "boot": 5.5,
                "doctor": 6.5,
            },
        ),
        (
            Milestone.BUNDLE,
            "handover-complete",
            {
                "launch→accept": 4.0,
                "accept→activity": 6.0,
                "activity→checkpoint": 35.0,
                "checkpoint→bundle": 6.0,
                "checkout": 7.5,
                "boot": 5.5,
                "doctor": 6.5,
            },
        ),
    ],
    ids=[
        "before-first-action",
        "checkout-in-progress",
        "checkout-without-boot",
        "boot-without-ready",
        "ready-without-doctor",
        "doctor-failed",
        "doctor-without-checkpoint",
        "checkpoint-without-bundle",
        "handover-complete",
    ],
)
def test_startup_boundaries_stages_and_intervals(
    runner: str,
    activity_observable: bool,
    stop_at: Milestone,
    expected_stage: str | None,
    expected_intervals: dict[str, float | str],
) -> None:
    attempt = _attempt(runner=runner)
    progress = LaneProgress(attempt=attempt, activity_observable=activity_observable)
    sequence = (
        (Milestone.LAUNCH_CALLED, 10.0),
        (Milestone.RUNNER_ACCEPTED, 14.0),
        (Milestone.FIRST_ACTIVITY, 20.0),
        (Milestone.CHECKOUT_STARTED, 22.0),
        (Milestone.CHECKOUT_DONE, 29.5),
        (Milestone.BOOT_STARTED, 31.0),
        (Milestone.APP_READY, 36.5),
        (Milestone.DOCTOR_FAILED, 41.0),
        (Milestone.DOCTOR_PASSED, 43.0),
        (Milestone.CHECKPOINT, 55.0),
        (Milestone.BUNDLE, 61.0),
    )
    for milestone, ts in sequence:
        if milestone is Milestone.DOCTOR_FAILED and stop_at is not Milestone.DOCTOR_FAILED:
            continue
        progress = observe(progress, attempt, milestone, ts)
        if milestone is stop_at:
            break

    diagnosis = diagnose(progress)
    if expected_stage is None:
        stage = "accepted-without-activity" if activity_observable else "accepted-without-checkpoint"
        activity_unknown = "unknown:not-reached" if activity_observable else "unknown:not-observable"
        expected = {
            **expected_intervals,
            "accept→activity": activity_unknown,
            "activity→checkpoint": activity_unknown,
        }
    else:
        stage = expected_stage
        expected = expected_intervals

    assert diagnosis.stage == stage
    assert diagnosis.intervals == expected


def test_startup_doctor_failure_and_recovery_monotonic() -> None:
    attempt = _attempt(runner="claude-cloud")
    progress = LaneProgress(attempt=attempt, activity_observable=False)
    for milestone, ts in (
        (Milestone.LAUNCH_CALLED, 1.0),
        (Milestone.RUNNER_ACCEPTED, 3.0),
        (Milestone.FIRST_ACTIVITY, 5.0),
        (Milestone.CHECKOUT_STARTED, 6.0),
        (Milestone.CHECKOUT_DONE, 9.0),
        (Milestone.BOOT_STARTED, 10.0),
        (Milestone.APP_READY, 15.0),
        (Milestone.DOCTOR_FAILED, 18.5),
    ):
        progress = observe(progress, attempt, milestone, ts)

    failed_diag = diagnose(progress)
    assert failed_diag.stage == "doctor-failed"
    assert failed_diag.intervals["doctor"] == 3.5

    recovered = observe(progress, attempt, Milestone.DOCTOR_PASSED, 24.0)
    recovered_diag = diagnose(recovered)
    assert recovered_diag.stage == "doctor-without-checkpoint"
    assert recovered_diag.intervals["doctor"] == 9.0
    assert recovered.observed[Milestone.DOCTOR_FAILED] == 18.5
    assert recovered.observed[Milestone.DOCTOR_PASSED] == 24.0

    after_late_fail = observe(recovered, attempt, Milestone.DOCTOR_FAILED, 30.0)
    assert after_late_fail == recovered

    skipped_pass = observe(progress, attempt, Milestone.CHECKPOINT, 40.0)
    skipped_diag = diagnose(skipped_pass)
    assert skipped_diag.stage == "checkpoint-without-bundle"
    assert skipped_diag.intervals["doctor"] == "unknown:implied"
    assert skipped_diag.intervals["boot"] == 5.0
    assert skipped_diag.intervals["checkout"] == 3.0


def test_startup_unknown_reasons_and_observer_states() -> None:
    attempt = _attempt(runner="claude-cloud")

    legacy = LaneProgress(attempt=attempt, activity_observable=False)
    legacy = observe(legacy, attempt, Milestone.RUNNER_ACCEPTED, 10.0)
    legacy = observe(legacy, attempt, Milestone.CHECKPOINT, 30.0)
    legacy_diag = diagnose(legacy)
    assert legacy_diag.intervals["checkout"] == "unknown:not-reported"
    assert legacy_diag.intervals["boot"] == "unknown:not-reported"
    assert legacy_diag.intervals["doctor"] == "unknown:not-reported"
    assert legacy_diag.intervals["accept→activity"] == "unknown:not-observable"
    assert legacy_diag.intervals["activity→checkpoint"] == "unknown:not-observable"

    implied = LaneProgress(attempt=attempt, activity_observable=False)
    for milestone, ts in (
        (Milestone.FIRST_ACTIVITY, 12.0),
        (Milestone.CHECKOUT_DONE, 18.0),
        (Milestone.APP_READY, 25.0),
        (Milestone.DOCTOR_PASSED, 28.0),
    ):
        implied = observe(implied, attempt, milestone, ts)
    implied_diag = diagnose(implied)
    assert implied_diag.stage == "doctor-without-checkpoint"
    assert implied_diag.intervals["accept→activity"] == "unknown:implied"
    assert implied_diag.intervals["activity→checkpoint"] == "unknown:not-reached"
    assert implied_diag.intervals["checkout"] == "unknown:implied"
    assert implied_diag.intervals["boot"] == "unknown:implied"
    assert implied_diag.intervals["doctor"] == 3.0

    missing_ready = LaneProgress(attempt=attempt, activity_observable=True)
    missing_ready = observe(missing_ready, attempt, Milestone.BOOT_STARTED, 10.0)
    missing_ready = observe(missing_ready, attempt, Milestone.DOCTOR_FAILED, 20.0)
    missing_ready_diag = diagnose(missing_ready)
    assert missing_ready_diag.stage == "doctor-failed"
    assert missing_ready_diag.intervals["boot"] == "unknown:implied"
    assert missing_ready_diag.intervals["doctor"] == "unknown:implied"

    one_observation = LaneProgress(attempt=attempt, activity_observable=True)
    one_observation = observe(one_observation, attempt, Milestone.BOOT_STARTED, 30.0)
    one_observation = observe(one_observation, attempt, Milestone.APP_READY, 30.0)
    assert diagnose(one_observation).intervals["boot"] == "unknown:implied"

    no_first_activity = LaneProgress(attempt=attempt, activity_observable=False)
    no_first_activity = observe(no_first_activity, attempt, Milestone.RUNNER_ACCEPTED, 10.0)
    no_first_activity = observe(no_first_activity, attempt, Milestone.CHECKOUT_STARTED, 15.0)
    no_first_activity_diag = diagnose(no_first_activity)
    assert no_first_activity_diag.stage == "checkout-in-progress"
    assert no_first_activity_diag.intervals["accept→activity"] == "unknown:not-observable"
    assert no_first_activity_diag.intervals["activity→checkpoint"] == "unknown:not-observable"
    assert no_first_activity_diag.intervals["checkout"] == "unknown:not-reached"

    for observer, unreached_reason in (
        ("unavailable", "unknown:not-observable"),
        (None, "unknown:not-recorded"),
    ):
        prog = LaneProgress(attempt=attempt, activity_observable=False, observer=observer)
        for milestone, ts in (
            (Milestone.RUNNER_ACCEPTED, 10.0),
            (Milestone.FIRST_ACTIVITY, 14.0),
            (Milestone.CHECKOUT_STARTED, 16.0),
            (Milestone.CHECKOUT_DONE, 21.0),
            (Milestone.BOOT_STARTED, 22.0),
            (Milestone.APP_READY, 28.0),
        ):
            prog = observe(prog, attempt, milestone, ts)
        diag = diagnose(prog)
        assert diag.stage == "ready-without-doctor"
        assert diag.intervals["accept→activity"] == 4.0
        assert diag.intervals["activity→checkpoint"] == unreached_reason
        assert diag.intervals["checkout"] == 5.0
        assert diag.intervals["boot"] == 6.0
        assert diag.intervals["doctor"] == unreached_reason


_STARTUP_PATH = (
    (Milestone.RUNNER_ACCEPTED, 10.0),
    (Milestone.FIRST_ACTIVITY, 12.0),
    (Milestone.CHECKOUT_STARTED, 13.0),
    (Milestone.CHECKOUT_DONE, 16.0),
    (Milestone.BOOT_STARTED, 17.0),
    (Milestone.APP_READY, 21.0),
)


def test_recorder_isolates_wrong_attempt_startup_milestones(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path, log=lambda _: None)
    first = _attempt(runner="claude-cloud")
    for milestone, ts in _STARTUP_PATH:
        recorder.record(first, milestone, ts)
    first_path = recorder.path_for(first)
    first_bytes = first_path.read_bytes()

    second = dataclasses.replace(first, attempt=2)
    for milestone, ts in (
        (Milestone.RUNNER_ACCEPTED, 40.0),
        (Milestone.CHECKOUT_STARTED, 41.0),
        (Milestone.CHECKOUT_DONE, 43.0),
        (Milestone.BOOT_STARTED, 44.0),
        (Milestone.APP_READY, 50.0),
        (Milestone.DOCTOR_FAILED, 52.5),
    ):
        recorder.record(second, milestone, ts)

    assert recorder.path_for(second).name == "lane-1-2.json"
    assert first_path.read_bytes() == first_bytes
    first_diag = diagnose(recorder.load(first))
    assert first_diag.stage == "ready-without-doctor"
    assert first_diag.intervals["checkout"] == 3.0
    assert first_diag.intervals["boot"] == 4.0
    assert first_diag.intervals["doctor"] == "unknown:not-reached"
    second_diag = diagnose(recorder.load(second))
    assert second_diag.stage == "doctor-failed"
    assert (second_diag.intervals["checkout"], second_diag.intervals["boot"], second_diag.intervals["doctor"]) == (
        2.0, 6.0, 2.5,
    )

    assert observe(recorder.load(first), second, Milestone.DOCTOR_PASSED, 60.0) == recorder.load(first)

    for foreign in (
        dataclasses.replace(first, run_id="run-2"),
        dataclasses.replace(first, runner="cursor-cloud"),
    ):
        logs: list[str] = []
        first_path.write_bytes(first_bytes)
        foreign_progress = LaneProgress(attempt=foreign)
        for milestone, ts in (*_STARTUP_PATH, (Milestone.DOCTOR_PASSED, 23.0)):
            foreign_progress = observe(foreign_progress, foreign, milestone, ts)
        ProgressRecorder(tmp_path).save(foreign_progress)

        loaded = ProgressRecorder(tmp_path, log=logs.append).load(first)

        assert logs == ["qa progress: ignoring invalid file for lane-1 attempt 1: stored attempt does not match"]
        assert loaded == LaneProgress(attempt=first)
        diag = diagnose(loaded)
        assert diag.stage == "no-runner-response"
        assert {diag.intervals[k] for k in ("checkout", "boot", "doctor")} == {"unknown:not-reported"}

        resumed = ProgressRecorder(tmp_path, log=logs.append).record(first, Milestone.CHECKPOINT, 30.0)
        assert resumed.observed == {Milestone.CHECKPOINT: 30.0}
        assert diagnose(resumed).intervals["doctor"] == "unknown:not-reported"


_LEGACY = "legacy"
_PARITY_RECORDS: dict[str, tuple[tuple[Milestone, float], ...]] = {
    _LEGACY: ((Milestone.CHECKPOINT, 30.0), (Milestone.BUNDLE, 34.0)),
    "healthy": (*_STARTUP_PATH, (Milestone.DOCTOR_PASSED, 23.0), (Milestone.CHECKPOINT, 30.0), (Milestone.BUNDLE, 34.0)),
    "failed": (
        *_STARTUP_PATH, (Milestone.DOCTOR_FAILED, 22.0), (Milestone.DOCTOR_PASSED, 26.0), (Milestone.BUNDLE, 34.0),
    ),
    "blocked": (*_STARTUP_PATH, (Milestone.DOCTOR_FAILED, 22.0), (Milestone.BUNDLE, 34.0)),
}
_PARITY_EXPECTED: dict[str, dict[str, object]] = {
    _LEGACY: {"checkout": "unknown:not-reported", "boot": "unknown:not-reported", "doctor": "unknown:not-reported",
              "checkpoint→bundle": 4.0},
    "healthy": {"checkout": 3.0, "boot": 4.0, "doctor": 2.0, "checkpoint→bundle": 4.0},
    "failed": {"checkout": 3.0, "boot": 4.0, "doctor": 5.0, "checkpoint→bundle": "unknown:implied"},
    "blocked": {"checkout": 3.0, "boot": 4.0, "doctor": "unknown:implied", "checkpoint→bundle": "unknown:implied"},
}


def _parity_recorder(root: Path, attempt: Attempt, record: str) -> ProgressRecorder:
    recorder = ProgressRecorder(root)
    if record == _LEGACY:
        recorder.path_for(attempt).parent.mkdir(parents=True, exist_ok=True)
        payload = {"lane_id": attempt.lane_id, "run_id": attempt.run_id, "attempt": attempt.attempt,
                   "runner": attempt.runner, "reached": "RUNNER_ACCEPTED", "observed": {"RUNNER_ACCEPTED": 10.0}}
        assert set(payload) == LEGACY_SERIALIZED_KEYS
        recorder.path_for(attempt).write_text(json.dumps(payload), encoding="utf-8")
    for milestone, ts in _PARITY_RECORDS[record]:
        recorder.record(attempt, milestone, ts)
    return recorder


@pytest.mark.parametrize("record", sorted(_PARITY_RECORDS))
def test_recorder_parity_for_legacy_healthy_failed_and_blocked_records(tmp_path: Path, record: str) -> None:
    attempt = _attempt(runner="claude-cloud")
    pure = LaneProgress(attempt=attempt, observer=None if record == _LEGACY else "available")
    for milestone, ts in ((Milestone.RUNNER_ACCEPTED, 10.0),) * (record == _LEGACY) + _PARITY_RECORDS[record]:
        pure = observe(pure, attempt, milestone, ts)

    recorder = _parity_recorder(tmp_path / "a", attempt, record)
    twin = _parity_recorder(tmp_path / "b", attempt, record)
    reloaded = ProgressRecorder(tmp_path / "a").load(attempt)

    assert reloaded == pure
    assert diagnose(reloaded) == diagnose(pure)
    path = recorder.path_for(attempt)
    assert path.read_bytes() == twin.path_for(attempt).read_bytes()
    before, inode = path.read_bytes(), path.stat().st_ino
    for milestone, ts in _PARITY_RECORDS[record]:
        recorder.record(attempt, milestone, ts)
    assert (path.read_bytes(), path.stat().st_ino) == (before, inode)
    diag = diagnose(pure)
    assert diag.stage == "handover-complete"
    assert {k: diag.intervals[k] for k in _PARITY_EXPECTED[record]} == _PARITY_EXPECTED[record]


@pytest.mark.parametrize(
    ("runner", "activity_observable"),
    [
        ("cursor-cloud", True),
        ("cursor-cloud", False),
        ("claude-cloud", False),
    ],
    ids=["cursor-full", "cursor-private", "claude-cloud"],
)
@pytest.mark.parametrize(
    ("stop_at", "expected_stage", "expected_checkout", "expected_boot", "expected_doctor"),
    [
        (Milestone.RUNNER_ACCEPTED, None, "unknown:not-reported", "unknown:not-reported", "unknown:not-reported"),
        (Milestone.CHECKOUT_STARTED, "checkout-in-progress", "unknown:not-reached", "unknown:not-reached", "unknown:not-reached"),
        (Milestone.BOOT_STARTED, "boot-without-ready", 6.0, "unknown:not-reached", "unknown:not-reached"),
        (Milestone.APP_READY, "ready-without-doctor", 6.0, 4.5, "unknown:not-reached"),
        (Milestone.DOCTOR_FAILED, "doctor-failed", 6.0, 4.5, 3.0),
        (Milestone.DOCTOR_PASSED, "doctor-without-checkpoint", 6.0, 4.5, 7.0),
    ],
    ids=["before-first-action", "checkout-started", "boot-started", "app-ready", "doctor-failed", "doctor-passed"],
)
def test_startup_milestones_restart_persistence_and_allowlist(
    tmp_path: Path,
    runner: str,
    activity_observable: bool,
    stop_at: Milestone,
    expected_stage: str | None,
    expected_checkout: float | str,
    expected_boot: float | str,
    expected_doctor: float | str,
) -> None:
    attempt = _attempt(lane_id=f"lane-{stop_at.name.lower()}", runner=runner)
    recorder_a = ProgressRecorder(tmp_path)
    sequence = (
        (Milestone.RUNNER_ACCEPTED, 15.0),
        (Milestone.FIRST_ACTIVITY, 20.0),
        (Milestone.CHECKOUT_STARTED, 22.0),
        (Milestone.CHECKOUT_DONE, 28.0),
        (Milestone.BOOT_STARTED, 29.5),
        (Milestone.APP_READY, 34.0),
        (Milestone.DOCTOR_FAILED, 37.0),
        (Milestone.DOCTOR_PASSED, 41.0),
    )

    saved: LaneProgress | None = None
    for milestone, ts in sequence:
        saved = recorder_a.record(
            attempt,
            milestone,
            ts,
            activity_observable=activity_observable,
            launch_called_at=10.0,
            started_at=15.0,
            agent_id="secret-agent-token",
        )
        if milestone is stop_at:
            break

    assert saved is not None
    path = recorder_a.path_for(attempt)
    bytes_before = path.read_bytes()
    inode_before = path.stat().st_ino

    recorder_b = ProgressRecorder(tmp_path)
    reloaded = recorder_b.load(
        attempt,
        activity_observable=activity_observable,
        launch_called_at=1.0,
        started_at=2.0,
        agent_id="secret-agent-token",
    )
    assert reloaded == saved
    assert reloaded.reached is stop_at

    late_milestone = Milestone.LAUNCH_CALLED if stop_at is Milestone.RUNNER_ACCEPTED else Milestone.CHECKOUT_STARTED
    after_late = recorder_b.record(
        attempt,
        late_milestone,
        99.0,
        activity_observable=activity_observable,
        launch_called_at=1.0,
        started_at=2.0,
        agent_id="secret-agent-token",
    )
    assert after_late == saved
    assert path.read_bytes() == bytes_before
    assert path.stat().st_ino == inode_before

    diag = diagnose(reloaded)
    if expected_stage is None:
        stage = "accepted-without-activity" if activity_observable else "accepted-without-checkpoint"
        accept_activity: float | str = "unknown:not-reached" if activity_observable else "unknown:not-observable"
        activity_checkpoint: float | str = "unknown:not-reached" if activity_observable else "unknown:not-observable"
    else:
        stage = expected_stage
        accept_activity = 5.0
        activity_checkpoint = "unknown:not-reached"

    assert diag.stage == stage
    assert diag.intervals["launch→accept"] == 5.0
    assert diag.intervals["accept→activity"] == accept_activity
    assert diag.intervals["activity→checkpoint"] == activity_checkpoint
    assert diag.intervals["checkpoint→bundle"] == "unknown:not-reached"
    assert diag.intervals["checkout"] == expected_checkout
    assert diag.intervals["boot"] == expected_boot
    assert diag.intervals["doctor"] == expected_doctor

    raw_text = path.read_text(encoding="utf-8")
    assert "secret-agent-token" not in raw_text
    raw = json.loads(raw_text)
    assert set(raw.keys()) == SERIALIZED_KEYS
    assert raw["reached"] == stop_at.name


_STARTUP_STAGES = (
    "checkout-in-progress",
    "checkout-without-boot",
    "boot-refused",
    "boot-without-ready",
    "ready-without-doctor",
    "doctor-failed",
    "doctor-without-checkpoint",
)
_STARTUP_SEQUENCE = (
    (Milestone.RUNNER_ACCEPTED, 15.0),
    (Milestone.FIRST_ACTIVITY, 20.0),
    (Milestone.CHECKOUT_STARTED, 22.0),
    (Milestone.CHECKOUT_DONE, 28.0),
    (Milestone.BOOT_STARTED, 29.5),
    (Milestone.APP_READY, 34.0),
    (Milestone.DOCTOR_FAILED, 37.0),
    (Milestone.DOCTOR_PASSED, 41.0),
    (Milestone.CHECKPOINT, 60.0),
    (Milestone.BUNDLE, 70.0),
)
_OFFLINE_SINCE = datetime(2026, 12, 14, tzinfo=timezone.utc)
_OFFLINE_T = _OFFLINE_SINCE.timestamp()


def _offline_startup_report(
    tmp_path: Path,
    runner: str,
    activity_observable: bool,
    stop_at: Milestone,
    state: str,
    reason: str | None,
) -> qa_lane_diagnosis.LaneDiagnosisReport:
    attempt = _attempt(lane_id="lane-startup", runner=runner)
    recorder = ProgressRecorder(tmp_path)
    for milestone, offset in _STARTUP_SEQUENCE:
        recorder.record(
            attempt,
            milestone,
            _OFFLINE_T + offset,
            activity_observable=activity_observable,
            launch_called_at=_OFFLINE_T + 10.0,
        )
        if milestone is stop_at:
            break
    observations = [
        {
            "lane_id": "lane-startup", "repo": REPO, "pr": 1, "kind": "head", "slice": 0, "head": "a" * 40,
            "runner": runner, "started_at": _OFFLINE_T + 10.0, "at": _OFFLINE_T + at, "state": lane_state,
            "reason": lane_reason, **({"finished_at": _OFFLINE_T + 600.0} if lane_state != "running" else {}),
        }
        for at, lane_state, lane_reason in ((10.0, "running", None), (600.0, state, reason))
    ]
    return build_diagnosis(
        observations,
        load_progress(tmp_path),
        repo=REPO,
        since=_OFFLINE_SINCE,
        until=_OFFLINE_SINCE + timedelta(days=1),
        launch_spacing_seconds=60.0,
    )


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("activity_observable", [False, True])
@pytest.mark.parametrize(
    ("stop_at", "stage", "startup", "measured"),
    [
        (Milestone.RUNNER_ACCEPTED, None, ("unknown:not-reported",) * 3, {"launch→accept": 5.0}),
        (
            Milestone.CHECKOUT_STARTED,
            "checkout-in-progress",
            ("unknown:not-reached",) * 3,
            {"launch→accept": 5.0, "accept→activity": 5.0},
        ),
        (
            Milestone.BOOT_STARTED,
            "boot-without-ready",
            (6.0, "unknown:not-reached", "unknown:not-reached"),
            {"launch→accept": 5.0, "accept→activity": 5.0, "checkout": 6.0},
        ),
        (
            Milestone.APP_READY,
            "ready-without-doctor",
            (6.0, 4.5, "unknown:not-reached"),
            {"launch→accept": 5.0, "accept→activity": 5.0, "checkout": 6.0, "boot": 4.5},
        ),
        (
            Milestone.DOCTOR_FAILED,
            "doctor-failed",
            (6.0, 4.5, 3.0),
            {"launch→accept": 5.0, "accept→activity": 5.0, "checkout": 6.0, "boot": 4.5, "doctor": 3.0},
        ),
    ],
    ids=["before-first-action", "during-checkout", "after-boot-start", "after-ready", "doctor-failed"],
)
def test_offline_startup_interruption_last_boundary_and_conservation(
    tmp_path: Path,
    runner: str,
    activity_observable: bool,
    stop_at: Milestone,
    stage: str | None,
    startup: tuple[float | str, float | str, float | str],
    measured: dict[str, float],
) -> None:
    report = _offline_startup_report(
        tmp_path, runner, activity_observable, stop_at, "timed-out", "no-result-in-time"
    )
    if stage is None:
        stage = "accepted-without-activity" if activity_observable else "accepted-without-checkpoint"
    [diagnosis] = report.runners.values()

    assert diagnosis.stage_counts == {stage: 1}
    assert diagnosis.stage_lost_seconds == {stage: 590.0}
    for name, expected in zip(("checkout", "boot", "doctor"), startup):
        interval = diagnosis.intervals[name]
        if isinstance(expected, float):
            assert (interval.sample_size, interval.p50_seconds) == (1, expected)
        else:
            assert (interval.sample_size, interval.unknown_counts) == (0, {expected: 1})
    assert diagnosis.within_attempt_measured_seconds == measured
    assert sum(diagnosis.within_attempt_measured_seconds.values()) + diagnosis.unknown_attempt_seconds == (
        pytest.approx(sum(diagnosis.attempt_seconds.values()))
    )
    assert report.launch_spacing is not None
    [spacing] = report.launch_spacing.providers.values()
    [cell] = [cell for cell in spacing.strata["head"].values() if cell.attempts]
    assert cell.timeouts == {"before-checkpoint": 1, "after-checkpoint": 0, "observer-gap": 0}

    text = render_text(report)
    assert "interval checkout:" in text
    assert f"{stage}=1/1" in text


def test_offline_startup_recovery_attributes_once(tmp_path: Path) -> None:
    report = _offline_startup_report(tmp_path, "cursor-cloud", True, Milestone.BUNDLE, "reported", None)
    [diagnosis] = report.runners.values()

    assert diagnosis.stage_counts == {"handover-complete": 1}
    assert diagnosis.intervals["doctor"].p50_seconds == 41.0 - 34.0
    assert diagnosis.within_attempt_measured_seconds == {
        "launch→accept": 5.0,
        "accept→activity": 5.0,
        "checkout": 6.0,
        "boot": 4.5,
        "doctor": 7.0,
        "activity→checkpoint": (60.0 - 20.0) - (6.0 + 4.5 + 7.0),
        "checkpoint→bundle": 10.0,
    }
    assert list(diagnosis.within_attempt_measured_seconds) == [
        "launch→accept", "accept→activity", "checkout", "boot", "doctor", "activity→checkpoint", "checkpoint→bundle",
    ]
    assert diagnosis.unknown_attempt_seconds == pytest.approx(590.0 - 60.0)
    assert [name for name, _, _ in qa_lane_diagnosis.MEASURED_INTERVALS] == [
        "launch→accept", "accept→activity", "activity→checkpoint", "checkpoint→bundle",
    ]


def test_delay_share_counts_startup_seconds_outside_outer_intervals(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path)
    observations = []
    for lane in range(3):
        start = _OFFLINE_T + 1000.0 * lane
        attempt = _attempt(lane_id=f"lane-{lane}", runner="cursor-cloud")
        for milestone, offset in (
            (Milestone.RUNNER_ACCEPTED, 0.0),
            (Milestone.FIRST_ACTIVITY, 5.0),
            (Milestone.CHECKOUT_STARTED, 5.0),
            (Milestone.CHECKOUT_DONE, 99.0),
        ):
            recorder.record(attempt, milestone, start + offset, activity_observable=True, launch_called_at=start)
        observations += [
            {
                "lane_id": f"lane-{lane}", "repo": REPO, "pr": lane + 1, "kind": "head", "slice": 0,
                "head": "a" * 40, "runner": "cursor-cloud", "started_at": start, "at": start + at,
                "state": state, "reason": reason, **({"finished_at": start + 100.0} if state != "running" else {}),
            }
            for at, state, reason in ((0.0, "running", None), (100.0, "timed-out", "no-result-in-time"))
        ]
    def diagnose_at(threshold: float) -> qa_lane_diagnosis.LaneDiagnosisReport:
        return build_diagnosis(
            observations,
            load_progress(tmp_path),
            repo=REPO,
            since=_OFFLINE_SINCE,
            until=_OFFLINE_SINCE + timedelta(days=1),
            concentration_threshold=threshold,
        )

    report = diagnose_at(qa_lane_diagnosis.CONCENTRATION_SHARE_THRESHOLD)
    [diagnosis] = report.runners.values()
    assert diagnosis.within_attempt_measured_seconds == {"accept→activity": 15.0, "checkout": 282.0}
    assert diagnosis.unknown_attempt_seconds == pytest.approx(3.0)
    for finding in (diagnosis.delay_finding, report.delay_finding):
        assert (finding.kind, finding.stage) == ("stall-stage", "checkout-without-boot"), finding.reason

    low = diagnose_at(0.04)
    [low_diagnosis] = low.runners.values()
    for finding in (low_diagnosis.delay_finding, low.delay_finding):
        assert (finding.kind, finding.stage) == ("measured-interval", "accept→activity")
        assert finding.share == pytest.approx(15.0 / 300.0), finding.reason


_BEFORE_BOOT = (
    (Milestone.LAUNCH_CALLED, 10.0),
    (Milestone.RUNNER_ACCEPTED, 15.0),
    (Milestone.FIRST_ACTIVITY, 20.0),
    (Milestone.CHECKOUT_STARTED, 22.0),
    (Milestone.CHECKOUT_DONE, 28.0),
)


def _before_boot(attempt: Attempt) -> LaneProgress:
    progress = LaneProgress(attempt=attempt, activity_observable=False)
    for milestone, ts in _BEFORE_BOOT:
        progress = observe(progress, attempt, milestone, ts)
    return progress


def test_boot_refusal_stage_credits_no_boot(tmp_path: Path) -> None:
    attempt = _attempt(runner="claude-cloud")
    refused = observe(_before_boot(attempt), attempt, Milestone.BOOT_REFUSED, 30.0)
    diagnosis = diagnose(refused)
    assert diagnosis.stage == "boot-refused"
    assert not {m for m in refused.observed if m >= Milestone.BOOT_STARTED}
    assert (diagnosis.intervals["checkout"], diagnosis.intervals["boot"]) == (6.0, "unknown:not-reached")
    assert diagnosis.intervals["doctor"] == "unknown:not-reached"

    recorder = ProgressRecorder(tmp_path)
    for milestone, ts in (*_BEFORE_BOOT[2:], (Milestone.BOOT_REFUSED, 30.0)):
        recorder.record(attempt, milestone, ts, launch_called_at=10.0, started_at=15.0, agent_id="agent")
    saved = json.loads(recorder.path_for(attempt).read_text(encoding="utf-8"))
    assert saved["reached"] == "BOOT_REFUSED"
    assert "BOOT_STARTED" not in saved["observed"]


def test_boot_refusal_after_boot_credit_is_ignored() -> None:
    attempt = _attempt(runner="claude-cloud")
    booted = observe(_before_boot(attempt), attempt, Milestone.BOOT_STARTED, 29.0)
    assert observe(booted, attempt, Milestone.BOOT_REFUSED, 30.0) is booted
    assert diagnose(booted).stage == "boot-without-ready"

    refused = observe(_before_boot(attempt), attempt, Milestone.BOOT_REFUSED, 29.0)
    superseded = observe(refused, attempt, Milestone.BOOT_STARTED, 35.0)
    assert diagnose(superseded).stage == "boot-without-ready"
    assert superseded.observed[Milestone.BOOT_STARTED] == 35.0


def test_boot_refusal_survives_reconstruction_and_repeat_polls(tmp_path: Path) -> None:
    attempt = _attempt(runner="claude-cloud")
    seeds = {"launch_called_at": 10.0, "started_at": 15.0, "agent_id": "agent"}
    for milestone, ts in (*_BEFORE_BOOT[2:], (Milestone.BOOT_REFUSED, 30.0)):
        ProgressRecorder(tmp_path).record(attempt, milestone, ts, **seeds)
    path = ProgressRecorder(tmp_path).path_for(attempt)
    before = path.read_bytes()
    mtime = path.stat().st_mtime_ns

    fresh = ProgressRecorder(tmp_path)
    loaded = fresh.load(attempt)
    assert (loaded.reached, diagnose(loaded).stage) == (Milestone.BOOT_REFUSED, "boot-refused")
    for now in (40.0, 50.0):
        again = fresh.record(attempt, Milestone.BOOT_REFUSED, now, **seeds)
        assert again.observed[Milestone.BOOT_REFUSED] == 30.0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (before, mtime)
    assert qa_lane_diagnosis._parse_progress_record(json.loads(before))[1][Milestone.BOOT_REFUSED] == 30.0


def test_offline_startup_stage_sets() -> None:
    stages = qa_lane_diagnosis.STAGES
    for stage in get_args(qa_lane_progress.Stage):
        assert stage in stages
        assert stage in qa_lane_diagnosis._TIMEOUT_SPLIT
    assert [stage for stage in stages if stage in _STARTUP_STAGES] == list(_STARTUP_STAGES)
    for stage in _STARTUP_STAGES:
        assert stage in qa_lane_diagnosis.STALL_STAGES & qa_lane_diagnosis.SILENT_STAGES
        assert qa_lane_diagnosis._TIMEOUT_SPLIT[stage] == "before-checkpoint"
    full = LaneProgress(attempt=_attempt(), reached=Milestone.BUNDLE, observed=dict(_STARTUP_SEQUENCE))
    assert set(qa_lane_diagnosis.ALL_INTERVALS) == set(diagnose(full).intervals)

    replays = qa_lane_diagnosis.replay_recovery(
        qa_lane_diagnosis.RecoveryCase(
            case_id=stage,
            label=stage,
            head="a" * 40,
            current=QaFailure(stage, "a" * 40, "product-defect"),
            stage=stage,
        )
        for stage in _STARTUP_STAGES
    )
    assert {replay.case_id: replay.cause for replay in replays} == dict.fromkeys(_STARTUP_STAGES, "unknown")


def _saved_path(lab: Lab, lane: int = 1) -> Path:
    [identity] = lab.run.rows("SELECT lane_id, run_id, attempt, runner FROM qa_lanes WHERE lane_no = ?", lane)
    return ProgressRecorder(lab.run.queue.path.parent / "qa-progress").path_for(Attempt(*identity))


def _saved(lab: Lab, lane: int = 1) -> LaneProgress:
    [identity] = lab.run.rows("SELECT lane_id, run_id, attempt, runner FROM qa_lanes WHERE lane_no = ?", lane)
    recorder = ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    return recorder.load(Attempt(*identity))


def _running(tmp_path: Path, runner: str, root: Path | None = None) -> Lab:
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(root)} if root else {}
    if runner == "cursor-cloud":
        lab.fakes[runner].activity = Activity()
    lab.enqueue(ids=1, runner=runner)
    lab.silent.add((0, 1))
    return lab


def _checkpoint(lab: Lab) -> None:
    [(run_id,)] = lab.run.rows("SELECT run_id FROM qa_lanes")
    prefix = lane_prefix(REPO, run_id, 1) + "live/qa-1"
    lab.storage.objects[prefix + ".png"] = png()
    lab.storage.objects[prefix + ".json"] = note("qa-1", "title visible")
    lab.worker.stream_activity()


def test_worker_launch_failure_is_no_runner_response(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2)
    lab.enqueue(ids=2)
    lab.tick()
    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("offline"))
    called = lab.run.now[0]
    lab.tick()

    assert lab.lanes()[1][3:5] == ("gap", "launch-failed:RunnerOutage")
    progress = _saved(lab, 2)
    assert progress.observed == {Milestone.LAUNCH_CALLED: called}
    assert diagnose(progress).stage == "no-runner-response"
    assert diagnose(progress).intervals["launch→accept"] == "unknown:not-reached"
    assert any("attempt 1: stalled at no-runner-response" in line for line in lab.logs)


@pytest.mark.parametrize("error", [RunnerOutage("offline"), UsageLimit("at limit")], ids=["outage", "limit"])
def test_worker_fallback_times_its_own_launch(tmp_path: Path, error: Exception) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    lab.enqueue(ids=1)
    lab.silent.add((0, 1))
    launch = lab.fakes["cursor-cloud"].launch

    def unavailable(lane: Lane) -> Launched:
        lab.run.now[0] += 120
        raise error

    def delayed(lane: Lane) -> Launched:
        lab.run.now[0] += 2
        return launch(lane)

    lab.fakes["claude-cloud"].launch = unavailable
    lab.fakes["cursor-cloud"].launch = delayed
    called = lab.run.now[0] + 120
    lab.tick()

    progress = _saved(lab)
    assert progress.attempt.runner == "cursor-cloud"
    assert progress.observed == {Milestone.LAUNCH_CALLED: called, Milestone.RUNNER_ACCEPTED: called + 2}
    assert diagnose(progress).intervals["launch→accept"] == 2
    assert lab.run.rows("SELECT launch_called_at FROM qa_lanes") == [(called,)]


def test_worker_failed_fallback_records_the_last_runner(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
    lab.enqueue(ids=1)
    lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("offline"))
    lab.fakes["cursor-cloud"].launch_errors.append(LaunchFailed("bad image"))
    lab.tick()

    progress = _saved(lab)
    assert progress.attempt.runner == "cursor-cloud"
    assert progress.reached is Milestone.LAUNCH_CALLED
    assert any("stalled at no-runner-response" in line for line in lab.logs)


def test_worker_restart_during_launch_keeps_first_call_time(tmp_path: Path) -> None:
    lab = _running(tmp_path, "claude-cloud")
    runner = lab.fakes["claude-cloud"]
    launch = runner.launch

    def interrupted(lane: Lane) -> Launched:
        launch(lane)
        raise SystemExit

    called = lab.run.now[0]
    runner.launch = interrupted
    with pytest.raises(SystemExit):
        lab.tick()
    runner.launch = launch
    lab.worker = lab.new_worker()
    lab.run.now[0] += 30
    lab.tick()

    assert len(lab.launched()) == 1
    assert _saved(lab).observed == {Milestone.LAUNCH_CALLED: called, Milestone.RUNNER_ACCEPTED: called + 30}


def test_worker_cancellation_is_not_a_stall(tmp_path: Path) -> None:
    lab = _running(tmp_path, "claude-cloud")
    lab.tick()
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'cancelled' WHERE action = 'qa'")
    lab.tick()

    assert lab.lanes()[0][3:5] == ("cancelled", None)
    assert not any("stalled at" in line for line in lab.logs)


def test_worker_cursor_activity_without_checkpoint(tmp_path: Path, replay_root: Path) -> None:
    lab = _running(tmp_path, "cursor-cloud", replay_root)
    runner = lab.fakes["cursor-cloud"]
    launch = runner.launch

    def delayed(lane: Lane) -> Launched:
        lab.run.now[0] += 4.5
        return launch(lane)

    runner.launch = delayed
    called = lab.run.now[0]
    lab.tick()
    assert _saved(lab).reached is Milestone.RUNNER_ACCEPTED
    runner.activity.say("first", "second")
    first = lab.run.now[0]
    lab.worker.stream_activity()
    runner.activity.say("later")
    lab.tick()
    lab.worker.stream_activity()
    lab.run.now[0] += 300
    lab.tick()

    progress = _saved(lab)
    assert progress.observed == {
        Milestone.LAUNCH_CALLED: called, Milestone.RUNNER_ACCEPTED: called + 4.5,
        Milestone.FIRST_ACTIVITY: first,
    }
    assert diagnose(progress).stage == "activity-without-checkpoint"
    [stall] = [line for line in lab.logs if "stalled at activity-without-checkpoint" in line]
    assert "launch→accept=4.5s" in stall and "accept→activity=30.0s" in stall


def test_worker_claude_checkpoint_without_bundle(tmp_path: Path, replay_root: Path) -> None:
    lab = _running(tmp_path, "claude-cloud", replay_root)
    lab.tick()
    seen = lab.run.now[0]
    _checkpoint(lab)
    lab.run.now[0] += 300
    lab.tick()

    progress = _saved(lab)
    assert progress.observed[Milestone.CHECKPOINT] == seen
    assert diagnose(progress).stage == "checkpoint-without-bundle"
    [stall] = [line for line in lab.logs if "stalled at checkpoint-without-bundle" in line]
    assert "accept→activity=unknown:not-observable" in stall
    assert "activity→checkpoint=unknown:not-observable" in stall


def test_worker_verdict_checkpoint_at_final_intake_counts(tmp_path: Path) -> None:
    lab = _running(tmp_path, "cursor-cloud")
    lab.tick()
    [(run_id, commit, agent)] = lab.run.rows("SELECT run_id, commit_sha, agent_id FROM qa_lanes")
    lab.storage.objects[lane_prefix(REPO, run_id, 1) + VERDICT_NAME] = json.dumps(
        {"run_id": run_id, "lane": 1, "commit": commit}
    ).encode()
    lab.fakes["cursor-cloud"].end(agent)
    ended = lab.run.now[0]
    lab.tick()

    assert lab.lanes()[0][3:5] == ("gap", "handover-ended")
    assert _saved(lab).observed[Milestone.CHECKPOINT] == ended
    [stall] = [line for line in lab.logs if "stalled at checkpoint-without-bundle" in line]
    assert "accept→activity=unknown:not-observable" in stall


def test_worker_pending_result_keeps_first_observation_until_timeout(tmp_path: Path) -> None:
    lab = _running(tmp_path, "claude-cloud")
    lab.tick()
    lab.silent.clear()
    lab.unbundled.add((0, 1))
    seen = lab.run.now[0]
    lab.tick()
    lab.run.now[0] += 300
    lab.tick()

    assert lab.lanes()[0][3:5] == ("timed-out", "handover-timeout")
    assert _saved(lab).observed[Milestone.CHECKPOINT] == seen
    assert any("stalled at checkpoint-without-bundle" in line for line in lab.logs)


@pytest.mark.parametrize("final", [False, True], ids=["poll", "final"])
@pytest.mark.parametrize("refused", ["bundle", "bundle-without-verdict", "result"])
def test_worker_refusal_keeps_valid_checkpoint(tmp_path: Path, final: bool, refused: str) -> None:
    lab = _running(tmp_path, "claude-cloud")
    lab.tick()
    [(run_id, commit)] = lab.run.rows("SELECT run_id, commit_sha FROM qa_lanes")
    prefix = lane_prefix(REPO, run_id, 1)
    if refused != "bundle-without-verdict":
        lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
            {"run_id": run_id, "lane": 1, "commit": commit}
        ).encode()
    if refused == "result":
        lab.storage.objects[prefix + RESULT_NAME] = b"invalid"
    else:
        lab.silent.clear()
        lab.malformed_bundle.add((0, 1))
        lab.storage._upload(prefix.rstrip("/"))
    if final:
        lab.run.now[0] += 300
    seen = lab.run.now[0]
    lab.storage.fetched.clear()
    lab.tick()

    assert prefix + (RESULT_NAME if refused == "result" else BUNDLE_NAME) in lab.storage.fetched
    assert lab.lanes()[0][3:5] == ("dropped", "evidence-refused")
    progress = _saved(lab)
    assert progress.reached is Milestone.CHECKPOINT
    assert progress.observed[Milestone.CHECKPOINT] == seen
    assert any("stalled at checkpoint-without-bundle" in line for line in lab.logs)


def test_worker_refusal_without_valid_checkpoint(tmp_path: Path) -> None:
    lab = _running(tmp_path, "cursor-cloud")
    lab.tick()
    [(run_id,)] = lab.run.rows("SELECT run_id FROM qa_lanes")
    prefix = lane_prefix(REPO, run_id, 1)
    lab.storage.objects[prefix + RESULT_NAME] = b"invalid"
    lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
        {"run_id": run_id, "lane": 1, "commit": "foreign"}
    ).encode()
    lab.tick()

    assert lab.lanes()[0][3:5] == ("dropped", "evidence-refused")
    assert _saved(lab).reached is Milestone.RUNNER_ACCEPTED


def test_worker_bundle_fetch_retry_preserves_result_time(tmp_path: Path) -> None:
    lab = _running(tmp_path, "cursor-cloud")
    lab.tick()
    lab.silent.clear()
    fetch = lab.storage.fetch

    def unavailable_bundle(key: str, dest: Path, max_bytes: int) -> bool:
        if key.endswith(BUNDLE_NAME):
            lab.run.now[0] += 10
            raise StorageError("unavailable")
        return fetch(key, dest, max_bytes)

    lab.storage.fetch = unavailable_bundle
    seen = lab.run.now[0]
    lab.tick()
    assert lab.lanes()[0][3] == "running"
    assert _saved(lab).observed[Milestone.CHECKPOINT] == seen
    lab.storage.fetch = fetch
    lab.tick()
    assert diagnose(_saved(lab)).intervals["checkpoint→bundle"] == 40


def test_worker_rejected_result_is_only_a_checkpoint(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1)
    lab.enqueue(ids=1)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.tick()

    assert _saved(lab).reached is Milestone.CHECKPOINT
    assert any("stalled at checkpoint-without-bundle" in line for line in lab.logs)


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_worker_valid_bundle_is_handover_complete(tmp_path: Path, replay_root: Path, runner: str) -> None:
    lab = _running(tmp_path, runner, replay_root)
    lab.tick()
    seen = lab.run.now[0]
    _checkpoint(lab)
    lab.run.now[0] += 7.5
    lab.silent.clear()
    lab.tick()
    lab.worker.stream_activity()

    progress = _saved(lab)
    assert progress.observed[Milestone.BUNDLE] == seen + 7.5
    assert diagnose(progress).stage == "handover-complete"
    assert diagnose(progress).intervals["checkpoint→bundle"] == 7.5
    assert not any("stalled at" in line for line in lab.logs)


def test_worker_restart_and_relaunch_keep_attempts_apart(tmp_path: Path, replay_root: Path) -> None:
    lab = _running(tmp_path, "cursor-cloud", replay_root)
    lab.tick()
    _checkpoint(lab)
    original = _saved(lab)
    assert original.reached is Milestone.CHECKPOINT
    lab.worker = lab.new_worker()
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root)}
    lab.fakes["cursor-cloud"].activity.say("late")
    lab.tick()
    lab.worker.stream_activity()
    assert _saved(lab) == original

    lab.silent.clear()
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.tick(2)
    assert _saved(lab) == original
    retry = _saved(lab, 2)
    assert retry.attempt.attempt == 2 and retry.attempt.lane_id != original.attempt.lane_id
    assert retry.reached is Milestone.BUNDLE
    assert diagnose(retry).intervals["checkpoint→bundle"] == "unknown:implied"
    assert len([line for line in lab.logs if "attempt 1: stalled at checkpoint-without-bundle" in line]) == 1


_RECORDER_SECRET = "recorder-token-canary-9182"
_RECORDER_PRIVATE_LINK = "https://private.invalid/recorder?token=recorder-sig-7741"


class _FailingRecorder:
    def __init__(self, message: str | None = None) -> None:
        self.calls = 0
        self._message = message or f"recorder boom secret={_RECORDER_SECRET} link={_RECORDER_PRIVATE_LINK}"

    def _fail(self) -> NoReturn:
        self.calls += 1
        raise RuntimeError(self._message)

    def load(self, *args: object, **kwargs: object) -> NoReturn:
        self._fail()

    def record(self, *args: object, **kwargs: object) -> NoReturn:
        self._fail()

    def record_stop_reply(self, *args: object, **kwargs: object) -> NoReturn:
        self._fail()

    def mark_unavailable(self, *args: object, **kwargs: object) -> NoReturn:
        self._fail()

    def save(self, *args: object, **kwargs: object) -> NoReturn:
        self._fail()

    def path_for(self, *args: object, **kwargs: object) -> NoReturn:
        self._fail()


class _MalformedRecorder:
    def __init__(self) -> None:
        self.calls = 0

    def load(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        return {"not": "a-lane-progress"}

    def record(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        return "not-a-lane-progress"

    def record_stop_reply(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        return "not-a-lane-progress"

    def mark_unavailable(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        return "not-a-lane-progress"


def _worker_snapshot(lab: Lab) -> dict[str, object]:
    return {
        "qa_lanes": lab.run.rows(
            """
            SELECT slice, kind, attempt, state, reason, runner, launch_called_at, started_at, finished_at, result
            FROM qa_lanes
            ORDER BY slice, attempt
            """
        ),
        "jobs": lab.run.rows("SELECT state, handoff_comment_id FROM jobs ORDER BY rowid"),
        "launched": {
            name: [
                (lane.repo, lane.base_ref, lane.environment_name, lane.model, lane.commits,
                 lane.brief.replace(lane.lane_id, "<lane>"))
                for lane in fake.launched
            ]
            for name, fake in sorted(lab.fakes.items())
        },
        "stopped": {name: list(fake.stopped) for name, fake in sorted(lab.fakes.items())},
        "posted": [
            (comment_id, pr, body, parse_comment(body).as_dict())
            for comment_id, (pr, body) in sorted(lab.posted.items())
        ],
    }


def _run_worker_scenario(scenario: str, tmp_path: Path, replay_root: Path, progress: object) -> Lab:
    if scenario == "cursor-pass":
        lab = _running(tmp_path, "cursor-cloud", replay_root)
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.tick()
        lab.fakes["cursor-cloud"].activity.say("checking route")
        lab.worker.stream_activity()
        lab.tick()
        _checkpoint(lab)
        lab.silent.clear()
        lab.tick()
        lab.worker.stream_activity()
        assert lab.lanes()[0][3:5] == ("reported", None)
        assert lab.header()["result"] == "PASS"
        return lab

    if scenario == "claude-pass":
        lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",))
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.enqueue(ids=1, runner="claude-cloud")
        lab.tick(2)
        assert lab.lanes()[0][3:5] == ("reported", None)
        assert lab.header()["result"] == "PASS"
        return lab

    if scenario == "fallback-fail":
        lab = Lab(tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"))
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("offline"))
        lab.head_outcome["qa-1"] = "failed"
        lab.enqueue(ids=1, runner="claude-cloud")
        lab.tick(4)
        assert [(row[1], row[3], row[5]) for row in lab.lanes()] == [
            ("head", "reported", "cursor-cloud"),
            ("base-check", "reported", "cursor-cloud"),
        ]
        assert lab.header()["result"] == "FAIL"
        return lab

    if scenario == "launch-gap-blocked":
        lab = Lab(tmp_path, lanes=2, runners=("claude-cloud",))
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.enqueue(ids=2, runner="claude-cloud")
        lab.tick()
        lab.fakes["claude-cloud"].launch_errors.append(RunnerOutage("offline"))
        lab.tick(2)
        assert lab.lanes()[1][3:5] == ("gap", "launch-failed:RunnerOutage")
        assert lab.header()["result"] == "BLOCKED"
        return lab

    if scenario == "timeout-silent":
        lab = _running(tmp_path, "cursor-cloud", replay_root)
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.tick()
        lab.fakes["cursor-cloud"].activity.say("booting server")
        lab.worker.stream_activity()
        lab.run.now[0] += 300
        lab.tick()
        assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
        assert lab.fakes["cursor-cloud"].stopped == ["cursor-cloud-1"]
        assert lab.header()["result"] == "BLOCKED"
        return lab

    if scenario == "timeout-pending-bundle":
        lab = _running(tmp_path, "claude-cloud")
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.tick()
        lab.silent.clear()
        lab.unbundled.add((0, 1))
        lab.tick()
        lab.run.now[0] += 300
        lab.tick()
        assert lab.lanes()[0][3:5] == ("timed-out", "handover-timeout")
        assert lab.fakes["claude-cloud"].stopped == ["claude-cloud-1"]
        assert lab.header()["result"] == "BLOCKED"
        return lab

    if scenario == "refused-corrupt-result":
        lab = _running(tmp_path, "claude-cloud")
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.tick()
        [(run_id, commit)] = lab.run.rows("SELECT run_id, commit_sha FROM qa_lanes")
        prefix = lane_prefix(REPO, run_id, 1)
        lab.storage.objects[prefix + RESULT_NAME] = b"invalid"
        lab.storage.objects[prefix + VERDICT_NAME] = json.dumps(
            {"run_id": run_id, "lane": 1, "commit": commit}
        ).encode()
        lab.tick()
        lab.silent.clear()
        lab.tick(2)
        assert [(row[2], row[3], row[4]) for row in lab.lanes()] == [
            (1, "dropped", "evidence-refused"),
            (2, "reported", None),
        ]
        assert lab.header()["result"] == "PASS"
        return lab

    if scenario == "refused-malformed-bundle":
        lab = _running(tmp_path, "claude-cloud")
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.tick()
        lab.silent.clear()
        lab.malformed_bundle.add((0, 1))
        lab.tick(3)
        assert [(row[2], row[3], row[4]) for row in lab.lanes()] == [
            (1, "dropped", "evidence-refused"),
            (2, "reported", None),
        ]
        assert lab.header()["result"] == "PASS"
        return lab

    if scenario == "rejected-relaunch-pass":
        lab = Lab(tmp_path, lanes=1, runners=("claude-cloud",))
        lab.worker = dataclasses.replace(lab.worker, progress=progress)
        lab.enqueue(ids=1, runner="claude-cloud")
        lab.broken[(0, 1)] = lambda result: result.pop("commit")
        lab.tick(3)
        assert [(row[2], row[3]) for row in lab.lanes()] == [(1, "dropped"), (2, "reported")]
        assert lab.header()["result"] == "PASS"
        return lab

    raise AssertionError(f"unknown scenario: {scenario}")


@pytest.mark.parametrize(
    "scenario",
    [
        "cursor-pass",
        "claude-pass",
        "fallback-fail",
        "launch-gap-blocked",
        "timeout-silent",
        "timeout-pending-bundle",
        "refused-corrupt-result",
        "refused-malformed-bundle",
        "rejected-relaunch-pass",
    ],
)
def test_failing_recorder_leaves_worker_behavior_unchanged(
    tmp_path: Path, replay_root: Path, scenario: str
) -> None:
    baseline = _run_worker_scenario(scenario, tmp_path / "none", replay_root, progress=None)
    recorder = _FailingRecorder()
    failing = _run_worker_scenario(scenario, tmp_path / "failing", replay_root, progress=recorder)

    assert _worker_snapshot(failing) == _worker_snapshot(baseline)
    assert recorder.calls > 0
    progress_logs = [line for line in failing.logs if line.startswith("qa progress:")]
    lane_count = len(failing.lanes())
    assert 1 <= len(progress_logs) <= lane_count
    assert all(line == "qa progress: RuntimeError" for line in progress_logs)
    assert not any(_RECORDER_SECRET in line or _RECORDER_PRIVATE_LINK in line for line in failing.logs)


def test_optional_progress_none_and_malformed_recorder_isolated(tmp_path: Path) -> None:
    lab_none = _running(tmp_path / "none", "claude-cloud")
    lab_none.worker = dataclasses.replace(lab_none.worker, progress=None)
    assert lab_none.worker.progress is None
    lab_none.tick()
    [(run_id, commit)] = lab_none.run.rows("SELECT run_id, commit_sha FROM qa_lanes")
    prefix = lane_prefix(REPO, run_id, 1)
    lab_none.storage.objects[prefix + RESULT_NAME] = b"invalid"
    lab_none.storage.objects[prefix + VERDICT_NAME] = json.dumps(
        {"run_id": run_id, "lane": 1, "commit": commit}
    ).encode()
    lab_none.storage.fetched.clear()
    lab_none.tick()

    assert lab_none.lanes()[0][3:5] == ("dropped", "evidence-refused")
    assert not (lab_none.run.queue.path.parent / "qa-progress").exists()
    assert not any(key.endswith(VERDICT_NAME) for key in lab_none.storage.fetched)

    lab_close = _running(tmp_path / "malformed-close", "claude-cloud")
    bad_close = _MalformedRecorder()
    lab_close.worker = dataclasses.replace(lab_close.worker, progress=bad_close)
    lab_close.tick()
    lab_close.run.now[0] += 300
    lab_close.tick()

    assert bad_close.calls > 0
    assert lab_close.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    assert lab_close.header()["result"] == "BLOCKED"
    assert [line for line in lab_close.logs if line.startswith("qa progress:")] == ["qa progress: TypeError"]
    assert not any("stalled at" in line for line in lab_close.logs)

    lab_drop = Lab(tmp_path / "malformed-drop", lanes=1, runners=("claude-cloud",))
    bad_drop = _MalformedRecorder()
    lab_drop.worker = dataclasses.replace(lab_drop.worker, progress=bad_drop)
    lab_drop.enqueue(ids=1, runner="claude-cloud")
    lab_drop.broken[(0, 1)] = lambda result: result.pop("commit")
    lab_drop.tick(3)

    assert bad_drop.calls > 0
    assert [(row[2], row[3]) for row in lab_drop.lanes()] == [(1, "dropped"), (2, "reported")]
    assert lab_drop.header()["result"] == "PASS"
    assert [line for line in lab_drop.logs if line.startswith("qa progress:")] == [
        "qa progress: TypeError",
        "qa progress: TypeError",
    ]
    assert not any("stalled at" in line for line in lab_drop.logs)


def test_progress_data_and_logs_exclude_sensitive_and_raw_browser_data(
    tmp_path: Path, replay_root: Path
) -> None:
    private_query_url = "https://private.invalid/qa/artifact?token=privlink-canary-4419"
    activity_payload = "ACTIVITY_PAYLOAD_CANARY_8821"
    checkpoint_payload = "CHECKPOINT_NOTE_CANARY_3394"
    result_payload = "RESULT_PAYLOAD_CANARY_6612"
    raw_browser_canary = "RAW_BROWSER_DOM_CANARY_5507"
    credential_canary = "ghp_secretCanaryToken9876543210"

    def feed_sensitive(lab: Lab) -> None:
        lab.worker.environ = {
            telemetry.REPLAY_ROOT_ENV: str(replay_root),
            "CURSOR_API_KEY": STREAM_SECRET,
            "GITHUB_TOKEN": credential_canary,
        }
        activity = lab.fakes["cursor-cloud"].activity
        activity.say(
            f"{activity_payload} {STREAM_SECRET} {credential_canary} {private_query_url} {STORE}/{SIGNATURE}"
        )
        activity.entries.append(
            ActivityEntry(
                "browser-1",
                "browser",
                f"click #checkout-btn <div data-canary='{raw_browser_canary}'>",
            )
        )
        lab.worker.stream_activity()
        [(run_id,)] = lab.run.rows("SELECT run_id FROM qa_lanes")
        prefix = lane_prefix(REPO, run_id, 1) + "live/qa-1"
        lab.storage.objects[prefix + ".png"] = png()
        lab.storage.objects[prefix + ".json"] = note(
            "qa-1",
            f"{checkpoint_payload} {STREAM_SECRET} {credential_canary} {private_query_url}",
        )
        lab.tick()
        lab.worker.stream_activity()

    lab_done = _running(tmp_path / "done", "cursor-cloud", replay_root)
    lab_done.receipted[(0, 1)] = lambda result: result["scenarios"][0].update(
        {"notes": f"{result_payload} {STREAM_SECRET} {private_query_url}"}
    )
    lab_done.tick()
    feed_sensitive(lab_done)
    lab_done.silent.clear()
    lab_done.tick()
    lab_done.worker.stream_activity()
    assert lab_done.header()["result"] == "PASS"
    done_progress = _saved(lab_done)
    assert done_progress.reached is Milestone.BUNDLE
    assert {Milestone.FIRST_ACTIVITY, Milestone.CHECKPOINT, Milestone.BUNDLE} <= set(done_progress.observed)
    assert lab_done.storage.signed

    lab_stalled = _running(tmp_path / "stalled", "cursor-cloud", replay_root)
    lab_stalled.tick()
    feed_sensitive(lab_stalled)
    lab_stalled.run.now[0] += 300
    lab_stalled.tick()
    assert lab_stalled.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    stalled_progress = _saved(lab_stalled)
    assert stalled_progress.reached is Milestone.CHECKPOINT
    assert {Milestone.FIRST_ACTIVITY, Milestone.CHECKPOINT} <= set(stalled_progress.observed)

    lab_failing = _running(tmp_path / "failing", "cursor-cloud", replay_root)
    recorder = _FailingRecorder(
        f"boom {STREAM_SECRET} {credential_canary} {private_query_url} {activity_payload} {raw_browser_canary}"
    )
    lab_failing.worker = dataclasses.replace(lab_failing.worker, progress=recorder)
    lab_failing.tick()
    feed_sensitive(lab_failing)
    lab_failing.run.now[0] += 300
    lab_failing.tick()
    assert recorder.calls > 0

    agent_rows = [
        row
        for lab in (lab_done, lab_stalled, lab_failing)
        for row in lab.run.rows("SELECT agent_id, agent_url FROM qa_lanes")
    ]
    assert len(agent_rows) == 3 and all(agent_id and agent_url for agent_id, agent_url in agent_rows)
    agent_canaries = {value for row in agent_rows for value in row}
    canaries = {
        STREAM_SECRET,
        credential_canary,
        STORE,
        SIGNATURE,
        "agents.invalid",
        private_query_url,
        activity_payload,
        checkpoint_payload,
        result_payload,
        raw_browser_canary,
        *agent_canaries,
    }

    valid_milestones = {m.name for m in Milestone}
    progress_files = [
        path
        for lab in (lab_done, lab_stalled, lab_failing)
        for path in sorted((lab.run.queue.path.parent / "qa-progress").glob("*.json"))
    ]
    assert len(progress_files) == 2
    build_files = [
        path for lab in (lab_done, lab_stalled, lab_failing)
        for path in (lab.run.queue.path.parent / "qa-progress" / "build").glob("*.json")
    ]
    assert len(build_files) == 2
    for path in build_files:
        text = path.read_text(encoding="utf-8")
        assert set(json.loads(text)) == qa_lane_progress.BUILD_KEYS
        assert not [canary for canary in canaries if canary in text]
    for path in progress_files:
        text = path.read_text(encoding="utf-8")
        raw = json.loads(text)
        assert set(raw.keys()) == SERIALIZED_KEYS | {"startup_offer"}
        assert raw["startup_offer"] == "requested"
        assert raw["reached"] in valid_milestones
        assert isinstance(raw["observed"], dict) and raw["observed"]
        for name, ts in raw["observed"].items():
            assert name in valid_milestones
            assert type(ts) in (int, float) and math.isfinite(ts)
        for canary in canaries:
            assert canary not in text, f"canary {canary!r} leaked into {path.name}"

    all_logs = [*lab_done.logs, *lab_stalled.logs, *lab_failing.logs]
    stall_logs = [line for line in all_logs if "stalled at" in line]
    progress_logs = [line for line in all_logs if line.startswith("qa progress:")]
    assert len(stall_logs) == 1 and "stalled at checkpoint-without-bundle" in stall_logs[0]
    assert progress_logs == ["qa progress: RuntimeError"]
    for line in (*stall_logs, *progress_logs):
        for canary in canaries:
            assert canary not in line, f"canary {canary!r} leaked into log {line!r}"


_REFUSED_ROOT = "relative/replay"


def _observer_lab(tmp_path: Path, runner: str, replay_root: Path, observer: str) -> Lab:
    lab = _running(tmp_path, runner, replay_root)
    if observer == "refused":
        lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: _REFUSED_ROOT}
    elif observer == "unavailable":
        no_bot_dir = replay_root.with_name("replay-without-bot-dir")
        no_bot_dir.mkdir(mode=0o755, exist_ok=True)
        lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(no_bot_dir)}
    elif observer == "unset":
        lab.worker.environ = {}
    elif observer in ("private", "private-ancestor"):
        if observer == "private-ancestor":
            replay_root.parent.chmod(0o700)
        lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    return lab


def _timed_out_with_checkpoint(lab: Lab, runner: str, *, checkpoint: bool) -> None:
    start = lab.run.now[0]
    lab.tick()
    if runner == "cursor-cloud" and checkpoint:
        lab.fakes[runner].activity.say("WORKER_CONTENT_CANARY_2291")
    if checkpoint:
        _checkpoint(lab)
    else:
        lab.worker.stream_activity()
    [lane] = lab.worker._lanes(_saved(lab).attempt.run_id)
    lab.worker._end_stream(lane)
    env = lab.worker.environ
    lab.worker = lab.new_worker()
    lab.worker.environ = env
    lab.run.now[0] = start + 300
    lab.tick()
    lab.worker.stream_activity()
    lab.worker._end_stream(lane)


def _offline_report(lab: Lab, *, with_polls: bool = True) -> tuple[RunnerDiagnosis, str, str]:
    queue_path = lab.run.queue.path
    [(started,)] = lab.run.rows("SELECT MIN(started_at) FROM qa_lanes")
    since = datetime.fromtimestamp(started - 3600, timezone.utc)
    until = datetime.fromtimestamp(lab.run.now[0] + 1, timezone.utc)
    lanes = lab.run.rows(
        "SELECT lane_id, kind, slice, commit_sha, runner, started_at, finished_at, state, reason, activity_polls "
        "FROM qa_lanes"
    )
    observations = [
        {
            "lane_id": lane_id, "repo": REPO, "pr": 1, "kind": kind, "slice": lane_slice, "head": head,
            "runner": runner, "started_at": started_at, "finished_at": finished_at, "at": finished_at,
            "state": state, "reason": reason,
            **({"activity_polls": polls} if with_polls else {}),
        }
        for lane_id, kind, lane_slice, head, runner, started_at, finished_at, state, reason, polls in lanes
    ]
    report = build_diagnosis(
        observations,
        load_progress(queue_path.parent / "qa-progress"),
        repo=REPO,
        since=since,
        until=until,
    )
    [runner_report] = report.runners.values()
    return runner_report, render_text(report), json.dumps(report_to_dict(report))


@pytest.fixture(params=["claude-cloud", "cursor-cloud"])
def startup_runner(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _claude_cli_assets: Path,
) -> Iterator[str]:
    yield from _use_runner_backend(request.param, monkeypatch, _claude_cli_assets)


@pytest.mark.parametrize("private", [True, False], ids=["private", "full"])
@pytest.mark.parametrize(
    "stop,stage,measured",
    [
        (None, "accepted-without-checkpoint", {}),
        ("checkout-start", "checkout-in-progress", {"accept→activity": 60.0}),
        ("boot", "boot-without-ready", {"accept→activity": 60.0, "checkout": 30.0}),
        ("ready", "ready-without-doctor", {"accept→activity": 60.0, "checkout": 30.0, "boot": 30.0}),
        ("doctor-failed", "doctor-failed", {"accept→activity": 60.0, "checkout": 30.0, "boot": 30.0, "doctor": 30.0}),
    ],
    ids=["before-first-action", "during-checkout", "after-boot-start", "after-ready", "doctor-failed"],
)
def test_worker_startup_restart_matrix_offline_diagnosis(
    tmp_path: Path, replay_root: Path, startup_runner: str, private: bool,
    stop: str | None, stage: str, measured: dict[str, float],
) -> None:
    runner = startup_runner
    lab, row, receipts = _startup_lab(tmp_path, replay_root, runner, private)
    lab.worker.stream_activity()
    assert set(_saved(lab).observed) == {Milestone.LAUNCH_CALLED, Milestone.RUNNER_ACCEPTED}
    phases = STARTUP_PHASES[:STARTUP_PHASES.index(stop) + 1] if stop else ()
    for phase in phases:
        lab.tick()
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = receipts[phase]
        lab.worker.stream_activity()

    before = _saved(lab)
    lab.worker._end_stream(row)
    _restart(lab)
    _end_lane(lab, row, runner, "timeout")

    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    assert lab.header()["result"] == "BLOCKED"
    saved = _saved(lab)
    assert saved.observed == before.observed
    live = diagnose(saved)
    offline, _, _ = _offline_report(lab)
    observes_activity = runner == "cursor-cloud" and not private
    if not stop and observes_activity:
        stage = "accepted-without-activity"
    assert live.stage == stage
    assert offline.stage_counts == {stage: 1}
    assert offline.within_attempt_measured_seconds == measured
    assert sum(measured.values()) + offline.unknown_attempt_seconds == sum(offline.attempt_seconds.values()) == 300.0
    expected: dict[str, float | str] = {
        "accept→activity": "unknown:not-reached" if observes_activity else "unknown:not-observable",
        **dict.fromkeys(("checkout", "boot", "doctor"), "unknown:not-reached" if stop else "unknown:not-reported"),
        **measured,
    }
    for name, value in expected.items():
        assert live.intervals[name] == value
        interval = offline.intervals[name]
        if isinstance(value, float):
            assert (interval.sample_size, interval.p50_seconds) == (1, value)
        else:
            assert (interval.sample_size, interval.unknown_counts) == (0, {value: 1})
    if private:
        _assert_private_startup(lab, runner, replay_root)
    else:
        assert stream_records(replay_root, lab) == []


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("observer", ["refused", "unavailable", "unset"])
def test_worker_unobservable_checkpoint_is_not_silence(
    tmp_path: Path, replay_root: Path, runner: str, observer: str
) -> None:
    lab = _observer_lab(tmp_path / observer, runner, replay_root, observer)
    _timed_out_with_checkpoint(lab, runner, checkpoint=True)
    _assert_unavailable(lab, replay_root)
    assert lane_telemetry(lab) == []
    assert not Path(_REFUSED_ROOT).exists()
    assert not any(replay_root.parent.glob("replay-without-bot-dir/*"))


def _assert_unavailable(lab: Lab, replay_root: Path) -> None:
    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")

    saved = _saved(lab)
    assert saved.observer == "unavailable"
    assert set(saved.observed) == {Milestone.LAUNCH_CALLED, Milestone.RUNNER_ACCEPTED}
    diagnosis = diagnose(saved)
    assert diagnosis.stage == "accepted-observer-unavailable"
    assert diagnosis.intervals["accept→activity"] == "unknown:not-observable"
    assert diagnosis.intervals["activity→checkpoint"] == "unknown:not-observable"
    [stall] = [line for line in lab.logs if "stalled at" in line]
    assert "stalled at accepted-observer-unavailable" in stall

    offline, text, payload = _offline_report(lab)
    assert offline.stage_counts == {"accepted-observer-unavailable": 1}
    assert offline.intervals["activity→checkpoint"].unknown_counts == {"unknown:not-observable": 1}
    assert offline.delay_finding.stage is None

    progress_files = (lab.run.queue.path.parent / "qa-progress").rglob("*")
    published = [stall, text, payload, *(path.read_text(encoding="utf-8") for path in progress_files if path.is_file())]
    for canary in (_REFUSED_ROOT, str(replay_root), "replay root", "replay log", "WORKER_CONTENT_CANARY_2291",
                   "title visible", "private session", "Error", "Traceback"):
        assert not any(canary in item for item in published), canary


def _fail_collection(lab: Lab, runner: str, replay_root: Path, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    failures: list[bool] = []
    if runner == "cursor-cloud":
        def full(log: telemetry.EventLog, data: bytes) -> NoReturn:
            failures.append(log.available and b"WORKER_CONTENT_CANARY_2291" in data)
            raise OSError(errno.ENOSPC, f"No space left on device at {log.path}")

        monkeypatch.setattr(telemetry.EventLog, "_write_raw", full)
    else:
        list_keys = lab.storage.list_keys

        def unavailable(prefix: str) -> list[str]:
            if prefix.endswith(LIVE_DIR):
                failures.append(bool(list_keys(prefix)))
                raise StorageError(f"private session {replay_root}")
            return list_keys(prefix)

        monkeypatch.setattr(lab.storage, "list_keys", unavailable)
    return failures


_collectors = pytest.mark.parametrize(
    "runner,mode", [
        ("cursor-cloud", "enabled"), ("claude-cloud", "enabled"), ("claude-cloud", "private"),
        ("claude-cloud", "private-ancestor"),
    ]
)


@_collectors
def test_worker_collection_failure_is_not_silence(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, runner: str, mode: str
) -> None:
    lab = _observer_lab(tmp_path, runner, replay_root, mode)
    failures = _fail_collection(lab, runner, replay_root, monkeypatch)
    _timed_out_with_checkpoint(lab, runner, checkpoint=True)
    assert len(failures) >= 2 and all(failures)
    _assert_unavailable(lab, replay_root)
    assert lab.lanes() == [(0, "head", 1, "timed-out", "no-result-in-time", runner)]
    assert lab.run.rows("SELECT finished_at - started_at FROM qa_lanes") == [(300,)]
    assert lab.header()["result"] == "BLOCKED"
    assert len(lab.launched()) == len(lab.fakes[runner].stopped) == 1
    for canary in ("private session", str(replay_root), "WORKER_CONTENT_CANARY_2291", "title visible"):
        assert not any(canary in line for line in lab.logs)


@_collectors
@pytest.mark.parametrize("bundle", [False, True], ids=["pending", "bundle"])
def test_worker_collection_recovery_keeps_proof(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, runner: str, mode: str, bundle: bool
) -> None:
    lab = _observer_lab(tmp_path, runner, replay_root, mode)
    start = lab.run.now[0]
    lab.tick()
    if runner == "cursor-cloud":
        lab.fakes[runner].activity.say("WORKER_CONTENT_CANARY_2291")
    with monkeypatch.context() as patch:
        failures = _fail_collection(lab, runner, replay_root, patch)
        _checkpoint(lab)
    assert failures == [True]
    assert _saved(lab).observer == "unavailable"
    lab.tick()
    seen = lab.run.now[0]
    lab.worker.stream_activity()
    assert _saved(lab).observed[Milestone.CHECKPOINT] == seen

    lab.run.now[0] = start + 300
    lab.silent.clear()
    if not bundle:
        lab.unbundled.add((0, 1))
    lab.tick()
    lab.worker.stream_activity()
    assert len(lab.launched()) == len(lab.fakes[runner].stopped) == 1
    assert _saved(lab).observed[Milestone.CHECKPOINT] == seen
    if bundle:
        assert lab.lanes()[0][3:5] == ("reported", None)
        assert lab.header()["result"] == "PASS"
        assert diagnose(_saved(lab)).stage == "handover-complete"
        assert not any("stalled at" in line for line in lab.logs)
    else:
        assert lab.lanes()[0][3:5] == ("timed-out", "handover-timeout")
        assert lab.header()["result"] == "BLOCKED"
        assert any("stalled at checkpoint-without-bundle" in line for line in lab.logs)
        assert _offline_report(lab)[0].stage_counts == {"checkpoint-without-bundle": 1}


@pytest.mark.parametrize("checkpoint", [False, True], ids=["activity", "checkpoint"])
def test_worker_collection_failure_preserves_prior_progress(
    tmp_path: Path, replay_root: Path, checkpoint: bool
) -> None:
    lab = _running(tmp_path, "cursor-cloud", replay_root)
    lab.tick()
    activity = lab.fakes["cursor-cloud"].activity
    activity.say("observed")
    if checkpoint:
        _checkpoint(lab)
    else:
        lab.worker.stream_activity()
    prior = _saved(lab)
    assert prior.reached is (Milestone.CHECKPOINT if checkpoint else Milestone.FIRST_ACTIVITY)
    activity.error = RuntimeError("activity unavailable")
    lab.tick()
    lab.worker.stream_activity()
    lab.run.now[0] += 300
    lab.tick()
    lab.worker.stream_activity()
    assert _saved(lab) == dataclasses.replace(prior, observer="unavailable")
    stage = "checkpoint-without-bundle" if checkpoint else "accepted-observer-unavailable"
    assert any(f"stalled at {stage}" in line for line in lab.logs)
    assert _offline_report(lab)[0].stage_counts == {stage: 1}


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("with_polls", [True, False], ids=["db", "without-polls"])
def test_silent_private_lane_diagnosis(tmp_path: Path, replay_root: Path, runner: str, with_polls: bool) -> None:
    lab = _observer_lab(tmp_path, runner, replay_root, "private")
    _timed_out_with_checkpoint(lab, runner, checkpoint=False)
    assert any("stalled at accepted-without-checkpoint;" in line for line in lab.logs)
    offline, _, _ = _offline_report(lab, with_polls=with_polls)
    assert offline.stage_counts == {"accepted-without-checkpoint": 1}
    for interval in ("accept→activity", "activity→checkpoint"):
        assert offline.intervals[interval].unknown_counts == {"unknown:not-observable": 1}
    assert diagnose(_saved(lab)).stage == "accepted-without-checkpoint"


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("mode", ["private", "private-ancestor"])
def test_worker_private_progress_only(tmp_path: Path, replay_root: Path, runner: str, mode: str) -> None:
    lab = _observer_lab(tmp_path, runner, replay_root, mode)
    _timed_out_with_checkpoint(lab, runner, checkpoint=True)
    if runner == "cursor-cloud":
        assert lab.fakes[runner].activity.calls == 0
    assert any(prefix.endswith(LIVE_DIR) for prefix in lab.storage.listed)
    assert any("stalled at checkpoint-without-bundle" in line for line in lab.logs)
    saved = _saved(lab)
    assert saved.observer == "available"
    assert saved.reached is Milestone.CHECKPOINT
    offline, text, payload = _offline_report(lab)
    assert offline.stage_counts == {"checkpoint-without-bundle": 1}
    for marker in ("WORKER_CONTENT_CANARY_2291", "title visible"):
        assert marker not in text and marker not in payload
    assert lane_telemetry(lab) == []
    assert [path.relative_to(replay_root) for path in replay_root.rglob("*")] == [Path("qa")]
    assert stat.S_IMODE((replay_root / "qa").stat().st_mode) == 0o750


@pytest.mark.parametrize(
    ("runner", "checkpoint", "stage"),
    [
        ("claude-cloud", True, "checkpoint-without-bundle"),
        ("cursor-cloud", True, "checkpoint-without-bundle"),
        ("claude-cloud", False, "accepted-without-checkpoint"),
        ("cursor-cloud", False, "accepted-without-activity"),
    ],
    ids=["claude-checkpoint", "cursor-checkpoint", "claude-silent", "cursor-silent"],
)
def test_worker_observable_controls_keep_measured_stage(
    tmp_path: Path, replay_root: Path, runner: str, checkpoint: bool, stage: str
) -> None:
    lab = _observer_lab(tmp_path, runner, replay_root, "enabled")
    _timed_out_with_checkpoint(lab, runner, checkpoint=checkpoint)

    saved = _saved(lab)
    assert saved.observer == "available"
    assert any(f"stalled at {stage}" in line for line in lab.logs)
    offline, _, _ = _offline_report(lab)
    assert offline.stage_counts == {stage: 1}


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_observer_state_leaves_qa_outcome_unchanged(tmp_path: Path, replay_root: Path, runner: str) -> None:
    outcomes = {}
    for observer in ("enabled", "refused", "unavailable", "unset"):
        lab = _observer_lab(tmp_path / observer, runner, replay_root, observer)
        _timed_out_with_checkpoint(lab, runner, checkpoint=True)
        lab.tick(2)
        outcomes[observer] = (
            lab.lanes(),
            lab.header()["result"],
            lab.run.rows("SELECT state FROM jobs ORDER BY rowid"),
            [(name, list(fake.stopped)) for name, fake in sorted(lab.fakes.items())],
        )

    assert outcomes["enabled"][1] == "BLOCKED"
    assert outcomes["refused"] == outcomes["enabled"]
    assert outcomes["unavailable"] == outcomes["enabled"]
    assert outcomes["unset"] == outcomes["enabled"]


_SYNTHETIC_POOL_KEY = b"\x5a" * 32


def _synthetic_labels() -> dict[str, str]:
    return claude_cloud._pool_labels(
        _SYNTHETIC_POOL_KEY,
        REPO,
        "staging",
        ["syn-member-a", "syn-member-b"],
    )


def test_pool_member_round_trips_only_when_set(tmp_path: Path) -> None:
    label = _synthetic_labels()["syn-member-a"]
    recorder = ProgressRecorder(tmp_path)

    with_label = _attempt(lane_id="lane-with-label", runner="claude-cloud")
    saved = recorder.record(with_label, Milestone.RUNNER_ACCEPTED, 12.5, pool_member=label)
    assert saved.pool_member == label

    raw_with = json.loads(recorder.path_for(with_label).read_text(encoding="utf-8"))
    assert set(raw_with.keys()) == SERIALIZED_KEYS | {"pool_member"}
    assert raw_with["pool_member"] == label
    assert recorder.load(with_label).pool_member == label

    without_label = _attempt(lane_id="lane-without-label", runner="claude-cloud")
    saved_none = recorder.record(without_label, Milestone.RUNNER_ACCEPTED, 12.5, pool_member=None)
    assert saved_none.pool_member is None

    path_none = recorder.path_for(without_label)
    raw_bytes = path_none.read_bytes()
    raw_none = json.loads(raw_bytes.decode("utf-8"))
    assert set(raw_none.keys()) == SERIALIZED_KEYS
    assert "pool_member" not in raw_none
    expected_bytes = (
        json.dumps(
            {
                "lane_id": without_label.lane_id,
                "run_id": without_label.run_id,
                "attempt": without_label.attempt,
                "runner": without_label.runner,
                "reached": "RUNNER_ACCEPTED",
                "observed": {"RUNNER_ACCEPTED": 12.5},
                "observer": "available",
                "activity_observable": True,
            },
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")
    assert raw_bytes == expected_bytes
    assert recorder.load(without_label).pool_member is None


def test_pool_member_merge_keeps_proven_value(tmp_path: Path) -> None:
    labels = _synthetic_labels()
    label_a = labels["syn-member-a"]
    label_b = labels["syn-member-b"]
    recorder = ProgressRecorder(tmp_path)
    attempt = _attempt(lane_id="lane-merge", runner="claude-cloud")

    recorder.record(attempt, Milestone.LAUNCH_CALLED, 10.0)
    accepted = recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 15.0, pool_member=label_a)
    assert accepted.pool_member == label_a

    assert recorder.load(attempt).pool_member == label_a
    assert recorder.record(attempt, Milestone.FIRST_ACTIVITY, 20.0).pool_member == label_a
    assert recorder.mark_unavailable(attempt).pool_member == label_a
    assert json.loads(recorder.path_for(attempt).read_text(encoding="utf-8"))["pool_member"] == label_a

    after_observe = observe(recorder.load(attempt), attempt, Milestone.CHECKPOINT, 25.0)
    assert after_observe.pool_member == label_a

    same_label = recorder.record(attempt, Milestone.CHECKPOINT, 25.0, pool_member=label_a)
    assert same_label.pool_member == label_a

    conflicting_load = recorder.load(attempt, pool_member=label_b)
    assert conflicting_load.pool_member is None

    conflicting = recorder.record(attempt, Milestone.CHECKPOINT, 30.0, pool_member=label_b)
    assert conflicting.pool_member is None
    raw_after_conflict = json.loads(recorder.path_for(attempt).read_text(encoding="utf-8"))
    assert "pool_member" not in raw_after_conflict
    assert set(raw_after_conflict.keys()) == SERIALIZED_KEYS
    assert recorder.load(attempt).pool_member is None
    assert recorder.record(attempt, Milestone.BUNDLE, 40.0).pool_member is None
    assert recorder.record(attempt, Milestone.BUNDLE, 45.0, pool_member=label_a).pool_member is None


@pytest.mark.parametrize(
    "bad_value",
    [
        "syn-member-a",
        "/syn/home/a/.claude",
        "https://syn.invalid/a",
        "prov-raw-77",
        _SYNTHETIC_POOL_KEY.hex(),
        "",
        12345,
        True,
        "0123456789.abcdef012",
        "0123456789.abcdef01234",
        "0123456789.ABCDEF0123",
        "0123456789.abcdef0123\n",
    ],
)
def test_pool_member_rejects_non_label_values(tmp_path: Path, bad_value: Any) -> None:
    attempt = _attempt(lane_id="lane-reject", runner="claude-cloud")
    direct = LaneProgress(attempt=attempt, pool_member=bad_value)
    assert direct.pool_member is None

    recorder = ProgressRecorder(tmp_path)
    saved = recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 10.0, pool_member=bad_value)
    assert saved.reached is Milestone.RUNNER_ACCEPTED
    assert saved.observed == {Milestone.RUNNER_ACCEPTED: 10.0}
    assert saved.pool_member is None

    raw_text = recorder.path_for(attempt).read_text(encoding="utf-8")
    raw = json.loads(raw_text)
    assert set(raw.keys()) == SERIALIZED_KEYS
    assert "pool_member" not in raw
    if isinstance(bad_value, str) and bad_value:
        assert bad_value not in raw_text


def test_legacy_and_current_progress_still_parse(tmp_path: Path) -> None:
    label = _synthetic_labels()["syn-member-a"]
    base_payload = {
        "lane_id": "lane-compat",
        "run_id": "run-1",
        "attempt": 1,
        "runner": "claude-cloud",
        "reached": "RUNNER_ACCEPTED",
        "observed": {"RUNNER_ACCEPTED": 15.0},
    }
    assert set(base_payload.keys()) == LEGACY_SERIALIZED_KEYS

    cases: list[tuple[str, dict[str, object], str | None, str | None, StopReply | None, int]] = [
        ("legacy", dict(base_payload), None, None, None, 0),
        ("observer", {**base_payload, "observer": "unavailable"}, "unavailable", None, None, 1),
        (
            "current",
            {**base_payload, "observer": "unavailable", "activity_observable": False},
            "unavailable",
            None,
            None,
            1,
        ),
        (
            "pool-valid",
            {**base_payload, "observer": "unavailable", "activity_observable": False, "pool_member": label},
            "unavailable",
            label,
            None,
            1,
        ),
        (
            "pool-malformed",
            {**base_payload, "observer": "unavailable", "activity_observable": False, "pool_member": "syn-member-a"},
            "unavailable",
            None,
            None,
            1,
        ),
        (
            "stop-10",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "stop_reply": "already-ended",
                "stop_observed_at": 321.5,
            },
            "unavailable",
            None,
            StopReply("already-ended", 321.5),
            1,
        ),
        (
            "pool-and-stop-11",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "pool_member": label,
                "stop_reply": "missing-session",
                "stop_observed_at": 456.25,
            },
            "unavailable",
            label,
            StopReply("missing-session", 456.25),
            1,
        ),
    ]
    attempt = _attempt(lane_id="lane-compat", runner="claude-cloud")

    for name, payload, expected_observer, expected_pool_member, expected_stop, expected_unavail_count in cases:
        case_dir = tmp_path / name
        case_dir.mkdir()
        recorder = ProgressRecorder(case_dir)
        recorder.path_for(attempt).write_text(json.dumps(payload), encoding="utf-8")

        observer, err = parse_observer_field(payload)
        assert err is None, name
        assert observer == expected_observer, name

        parsed_stop, stop_err = parse_stop_reply_fields(payload)
        assert stop_err is None, name
        assert parsed_stop == expected_stop, name

        loaded = recorder.load(attempt, activity_observable=False)
        assert loaded.reached is Milestone.RUNNER_ACCEPTED, name
        assert loaded.observed == {Milestone.RUNNER_ACCEPTED: 15.0}, name
        assert loaded.observer == expected_observer, name
        assert loaded.pool_member == expected_pool_member, name
        assert loaded.stop == expected_stop, name

        diag = diagnose(loaded)
        if expected_stop is None:
            assert diag.stop_reply == "unknown", name
            assert diag.stop_observed_at is None, name
        else:
            assert diag.stop_reply == expected_stop.reply_class, name
            assert diag.stop_observed_at == expected_stop.observed_at, name

        diag_entry = qa_lane_diagnosis._parse_progress_record(payload)
        assert diag_entry is not None, name
        assert diag_entry[0] == attempt, name
        assert diag_entry[1] == {Milestone.RUNNER_ACCEPTED: 15.0}, name
        assert diag_entry[3] == expected_observer, name

        counts = readiness._count_unavailable_progress(case_dir)
        assert counts["claude-cloud"] == expected_unavail_count, name

    refused_payload = {
        **base_payload,
        "observer": "available",
        "activity_observable": False,
        "reached": "BOOT_REFUSED",
        "observed": {"RUNNER_ACCEPTED": 15.0, "CHECKOUT_DONE": 28.0, "BOOT_REFUSED": 30.0},
    }
    refused_dir = tmp_path / "current-boot-refused"
    refused_dir.mkdir()
    refused_recorder = ProgressRecorder(refused_dir)
    refused_recorder.path_for(attempt).write_text(json.dumps(refused_payload), encoding="utf-8")
    refused = refused_recorder.load(attempt, activity_observable=False)
    assert (refused.reached, diagnose(refused).stage) == (Milestone.BOOT_REFUSED, "boot-refused")
    refused_entry = qa_lane_diagnosis._parse_progress_record(refused_payload)
    assert refused_entry is not None and Milestone.BOOT_REFUSED in refused_entry[1]

    malformed_stop_cases: list[tuple[str, dict[str, object]]] = [
        (
            "only-stop-reply",
            {**base_payload, "observer": "unavailable", "activity_observable": False, "stop_reply": "acknowledged"},
        ),
        (
            "only-stop-time",
            {**base_payload, "observer": "unavailable", "activity_observable": False, "stop_observed_at": 100.0},
        ),
        (
            "invalid-stop-class",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "stop_reply": "bogus",
                "stop_observed_at": 100.0,
            },
        ),
        (
            "null-stop-class",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "stop_reply": None,
                "stop_observed_at": 100.0,
            },
        ),
        (
            "bool-stop-time",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "stop_reply": "acknowledged",
                "stop_observed_at": True,
            },
        ),
        (
            "null-stop-time",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "stop_reply": "acknowledged",
                "stop_observed_at": None,
            },
        ),
        (
            "nan-stop-time",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "stop_reply": "acknowledged",
                "stop_observed_at": float("nan"),
            },
        ),
        (
            "inf-stop-time",
            {
                **base_payload,
                "observer": "unavailable",
                "activity_observable": False,
                "stop_reply": "acknowledged",
                "stop_observed_at": float("inf"),
            },
        ),
    ]
    for name, payload in malformed_stop_cases:
        parsed_stop, stop_err = parse_stop_reply_fields(payload)
        assert parsed_stop is None, name
        assert stop_err is not None, name
        _, obs_err = parse_observer_field(payload)
        assert obs_err is not None, name
        assert qa_lane_diagnosis._parse_progress_record(payload) is None, name
        if name not in ("nan-stop-time", "inf-stop-time"):
            bad_dir = tmp_path / name
            bad_dir.mkdir()
            recorder = ProgressRecorder(bad_dir)
            recorder.path_for(attempt).write_text(json.dumps(payload), encoding="utf-8")
            assert recorder.load(attempt).reached is None, name
            assert readiness._count_unavailable_progress(bad_dir)["claude-cloud"] == 0, name

    unknown_dir = tmp_path / "unknown-extra"
    unknown_dir.mkdir()
    unknown_payload = {
        **base_payload,
        "observer": "unavailable",
        "activity_observable": False,
        "pool_member": label,
        "unexpected_key": "nope",
    }
    recorder = ProgressRecorder(unknown_dir)
    recorder.path_for(attempt).write_text(json.dumps(unknown_payload), encoding="utf-8")
    _, err = parse_observer_field(unknown_payload)
    assert err is not None
    assert recorder.load(attempt).reached is None
    assert qa_lane_diagnosis._parse_progress_record(unknown_payload) is None
    assert readiness._count_unavailable_progress(unknown_dir)["claude-cloud"] == 0


def test_pool_member_pattern_matches_runner() -> None:
    assert qa_lane_progress.POOL_MEMBER.pattern == _claude_cloud_exec.POOL_MEMBER.pattern


def _make_git_source(base: Path) -> Path:
    source = base / "claude-source"
    if not source.exists():
        subprocess.run(["git", "init", "-b", "main", str(source)], env=_GIT_ENV, check=True, capture_output=True, text=True)
        (source / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=source, env=_GIT_ENV, check=True, capture_output=True, text=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=source, env=_GIT_ENV, check=True, capture_output=True, text=True)
    return source


def _silent_claude_cli_lab(
    tmp_path: Path,
    *,
    adapter_clock: list[float] | None = None,
) -> tuple[Lab, ClaudeCloudCliAdapter]:
    source = _make_git_source(tmp_path)
    clock_box = adapter_clock if adapter_clock is not None else [5000.0]
    adapter = ClaudeCloudCliAdapter(tmp_path / "cli", source, clock=lambda: clock_box[0])
    lab = _running(tmp_path / "lab", "claude-cloud")
    lab.fakes["claude-cloud"] = adapter
    return lab, adapter


@pytest.mark.parametrize("reply_class", STOP_REPLY_CLASSES)
def test_stop_reply_diagnosis_preserves_class_and_time(tmp_path: Path, reply_class: StopReplyClass) -> None:
    attempt = _attempt(lane_id=f"lane-stop-{reply_class}", runner="claude-cloud")
    initial = LaneProgress(attempt=attempt, reached=Milestone.RUNNER_ACCEPTED, observed={Milestone.RUNNER_ACCEPTED: 10.0})
    assert diagnose(initial).stop_reply == "unknown"
    assert diagnose(initial).stop_observed_at is None

    reply = StopReply(reply_class, 315.25)
    other_attempt = _attempt(lane_id=attempt.lane_id, attempt=2, runner="claude-cloud")
    assert observe_stop_reply(initial, other_attempt, reply) == initial

    observed = observe_stop_reply(initial, attempt, reply)
    diag = diagnose(observed)
    assert diag.stop_reply == reply_class
    assert diag.stop_observed_at == 315.25
    assert diag.stage == "accepted-without-activity"

    recorder = ProgressRecorder(tmp_path)
    saved = recorder.record_stop_reply(
        attempt,
        reply,
        activity_observable=False,
        observer="unavailable",
        launch_called_at=5.0,
        started_at=10.0,
        agent_id="session_qa_1",
    )
    assert saved.stop == reply
    raw = json.loads(recorder.path_for(attempt).read_text(encoding="utf-8"))
    assert set(raw.keys()) == SERIALIZED_KEYS | STOP_KEYS
    assert raw["stop_reply"] == reply_class
    assert raw["stop_observed_at"] == 315.25

    reloaded = recorder.load(attempt, activity_observable=False, observer="available")
    assert reloaded == saved
    reloaded_diag = diagnose(reloaded)
    assert reloaded_diag.stop_reply == reply_class
    assert reloaded_diag.stop_observed_at == 315.25


def test_confirmed_stop_reply_is_immutable(tmp_path: Path) -> None:
    for confirmed in sorted(CONFIRMED_STOP_REPLY_CLASSES):
        attempt = _attempt(lane_id=f"lane-immut-{confirmed}", runner="claude-cloud")
        recorder = ProgressRecorder(tmp_path / confirmed)
        first = StopReply(confirmed, 100.0)
        saved = recorder.record_stop_reply(
            attempt,
            first,
            activity_observable=False,
            observer="unavailable",
            launch_called_at=1.0,
            started_at=2.0,
            agent_id="session_qa_1",
        )
        path = recorder.path_for(attempt)
        bytes_before = path.read_bytes()
        stat_before = path.stat()

        other_confirmed = next(cls for cls in sorted(CONFIRMED_STOP_REPLY_CLASSES) if cls != confirmed)
        for incoming in (
            StopReply(confirmed, 200.0),
            StopReply(other_confirmed, 250.0),
            StopReply("refused", 300.0),
            StopReply("unknown", 350.0),
        ):
            updated = recorder.record_stop_reply(
                attempt,
                incoming,
                activity_observable=False,
                observer="unavailable",
                launch_called_at=1.0,
                started_at=2.0,
                agent_id="session_qa_1",
            )
            assert updated == saved
            assert updated.stop == first
            assert path.read_bytes() == bytes_before
            assert path.stat().st_ino == stat_before.st_ino
            assert path.stat().st_mtime_ns == stat_before.st_mtime_ns

    refusal_attempt = _attempt(lane_id="lane-refusal-sticky", runner="claude-cloud")
    recorder = ProgressRecorder(tmp_path / "refusal")
    refused_1 = StopReply("refused", 110.0)
    recorder.record_stop_reply(refusal_attempt, refused_1)
    path = recorder.path_for(refusal_attempt)
    ino_refused = path.stat().st_ino

    after_unknown = recorder.record_stop_reply(refusal_attempt, StopReply("unknown", 150.0))
    assert after_unknown.stop == refused_1
    assert path.stat().st_ino == ino_refused

    refused_2 = StopReply("refused", 180.0)
    after_refused_2 = recorder.record_stop_reply(refusal_attempt, refused_2)
    assert after_refused_2.stop == refused_2

    confirmed_after = StopReply("acknowledged", 210.0)
    after_confirmed = recorder.record_stop_reply(refusal_attempt, confirmed_after)
    assert after_confirmed.stop == confirmed_after

    unknown_attempt = _attempt(lane_id="lane-unknown-upgraded", runner="claude-cloud")
    recorder.record_stop_reply(unknown_attempt, StopReply("unknown", 50.0))
    upgraded = recorder.record_stop_reply(unknown_attempt, StopReply("refused", 60.0))
    assert upgraded.stop == StopReply("refused", 60.0)


def test_non_confirmed_stop_reply_rejects_older_and_repeat(tmp_path: Path) -> None:
    for reply_class in ("refused", "unknown"):
        attempt = _attempt(lane_id=f"lane-non-confirmed-{reply_class}", runner="claude-cloud")
        recorder = ProgressRecorder(tmp_path / reply_class)
        first = StopReply(reply_class, 180.0)
        saved = recorder.record_stop_reply(attempt, first)
        path = recorder.path_for(attempt)
        bytes_before = path.read_bytes()
        stat_before = path.stat()

        for incoming, is_repeat in (
            (StopReply(reply_class, 110.0), False),
            (StopReply(reply_class, 180.0), False),
            (StopReply(reply_class, 8000.0), True),
            (StopReply(reply_class, 110.0), True),
        ):
            assert observe_stop_reply(saved, attempt, incoming, repeat=is_repeat) == saved
            updated = recorder.record_stop_reply(attempt, incoming, repeat=is_repeat)
            assert updated == saved
            assert updated.stop == first
            assert path.read_bytes() == bytes_before
            assert path.stat().st_ino == stat_before.st_ino
            assert path.stat().st_mtime_ns == stat_before.st_mtime_ns

    empty_attempt = _attempt(lane_id="lane-repeat-recover-empty", runner="claude-cloud")
    empty_recorder = ProgressRecorder(tmp_path / "recover-empty")
    recovered = empty_recorder.record_stop_reply(empty_attempt, StopReply("refused", 7000.0), repeat=True)
    assert recovered.stop == StopReply("refused", 7000.0)

    upgrade_attempt = _attempt(lane_id="lane-repeat-upgrade", runner="claude-cloud")
    upgrade_recorder = ProgressRecorder(tmp_path / "repeat-upgrade")
    upgrade_recorder.record_stop_reply(upgrade_attempt, StopReply("unknown", 1330.0))
    upgraded_refused = upgrade_recorder.record_stop_reply(upgrade_attempt, StopReply("refused", 1000.0), repeat=True)
    assert upgraded_refused.stop == StopReply("refused", 1000.0)
    upgraded_confirmed = upgrade_recorder.record_stop_reply(
        upgrade_attempt, StopReply("acknowledged", 900.0), repeat=True
    )
    assert upgraded_confirmed.stop == StopReply("acknowledged", 900.0)


def test_milestone_after_stop_preserves_observation(tmp_path: Path) -> None:
    attempt = _attempt(lane_id="lane-ms-after-stop", runner="claude-cloud")
    label = _synthetic_labels()["syn-member-a"]
    recorder = ProgressRecorder(tmp_path)
    recorder.record(attempt, Milestone.LAUNCH_CALLED, 5.0, pool_member=label)
    recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 10.0, pool_member=label)

    stop = StopReply("already-ended", 310.0)
    after_stop = recorder.record_stop_reply(attempt, stop)
    assert after_stop.stop == stop
    assert after_stop.pool_member == label

    after_checkpoint = recorder.record(attempt, Milestone.CHECKPOINT, 320.0)
    assert after_checkpoint.reached is Milestone.CHECKPOINT
    assert after_checkpoint.stop == stop
    assert after_checkpoint.pool_member == label

    after_unavail = recorder.mark_unavailable(attempt)
    assert after_unavail.observer == "unavailable"
    assert after_unavail.stop == stop
    assert after_unavail.pool_member == label

    reloaded = recorder.load(attempt)
    assert reloaded.stop == stop
    assert reloaded.pool_member == label
    assert reloaded.reached is Milestone.CHECKPOINT
    raw = json.loads(recorder.path_for(attempt).read_text(encoding="utf-8"))
    assert set(raw.keys()) == SERIALIZED_KEYS | {"pool_member"} | STOP_KEYS


@pytest.mark.parametrize("reply_class", ["acknowledged", "already-ended", "missing-session"])
def test_worker_silent_claude_lane_records_stop_reply_continuously(
    tmp_path: Path, reply_class: StopReplyClass
) -> None:
    adapter_clock = [9000.0]
    lab, adapter = _silent_claude_cli_lab(tmp_path, adapter_clock=adapter_clock)
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")
    adapter.set_stop_reply(agent_id, reply_class)

    lab.run.now[0] += 300
    stop_tick_now = float(lab.run.now[0])
    lab.tick()

    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    progress = _saved(lab)
    assert progress.reached is Milestone.RUNNER_ACCEPTED
    diag = diagnose(progress)
    assert diag.stop_reply == reply_class
    assert diag.stop_observed_at == stop_tick_now


def test_worker_silent_claude_replies_distinguish_classes_and_refused_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed_classes: set[StopReplyClass] = set()
    for reply_class in ("acknowledged", "already-ended", "missing-session"):
        lab, adapter = _silent_claude_cli_lab(tmp_path / reply_class, adapter_clock=[9000.0])
        lab.tick()
        [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")
        adapter.set_stop_reply(agent_id, reply_class)
        lab.run.now[0] += 300
        lab.tick()
        assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
        assert _saved(lab).reached is Milestone.RUNNER_ACCEPTED
        observed_classes.add(diagnose(_saved(lab)).stop_reply)
    assert observed_classes == {"acknowledged", "already-ended", "missing-session"}

    refused_clock = [8000.0]
    lab, adapter = _silent_claude_cli_lab(tmp_path / "refused-then-unknown", adapter_clock=refused_clock)
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")
    adapter.set_stop_reply(agent_id, "refused")

    lab.run.now[0] += 300
    first_refusal_now = float(lab.run.now[0])
    lab.tick()
    assert lab.lanes()[0][3] == "running"
    assert lab.lanes()[0][4].startswith("timeout-stop-unconfirmed:")
    diag_after_refusal = diagnose(_saved(lab))
    assert (diag_after_refusal.stop_reply, diag_after_refusal.stop_observed_at) == ("refused", first_refusal_now)
    refusal_path = _saved_path(lab)
    refusal_stat = refusal_path.stat()

    refused_clock[0] = 8100.0
    adapter.set_stop_reply(agent_id, "unknown")
    lab.run.now[0] += 10
    lab.tick()
    assert lab.lanes()[0][3] == "running"
    assert lab.lanes()[0][4].startswith("timeout-stop-unconfirmed:")
    diag_after_unknown = diagnose(_saved(lab))
    assert (diag_after_unknown.stop_reply, diag_after_unknown.stop_observed_at) == ("refused", first_refusal_now)
    assert refusal_path.stat().st_ino == refusal_stat.st_ino
    assert refusal_path.stat().st_mtime_ns == refusal_stat.st_mtime_ns

    def _pre_exchange_outage(_agent_id: str) -> NoReturn:
        raise RunnerOutage("runner offline before stop exchange")

    monkeypatch.setattr(adapter, "stop", _pre_exchange_outage)
    lab.run.now[0] += 10
    lab.tick()
    assert lab.lanes()[0][3] == "running"
    diag_after_outage = diagnose(_saved(lab))
    assert (diag_after_outage.stop_reply, diag_after_outage.stop_observed_at) == ("refused", first_refusal_now)
    assert refusal_path.stat().st_ino == refusal_stat.st_ino
    assert refusal_path.stat().st_mtime_ns == refusal_stat.st_mtime_ns

    unknown_clock = [8000.0]
    unknown_lab, unknown_adapter = _silent_claude_cli_lab(
        tmp_path / "unknown-outage-then-refused", adapter_clock=unknown_clock
    )
    unknown_lab.tick()
    [(unknown_agent_id,)] = unknown_lab.run.rows("SELECT agent_id FROM qa_lanes")
    unknown_adapter.set_stop_reply(unknown_agent_id, "unknown")

    unknown_lab.run.now[0] += 300
    first_unknown_now = float(unknown_lab.run.now[0])
    unknown_lab.tick()
    assert unknown_lab.lanes()[0][3] == "running"
    diag_unknown = diagnose(_saved(unknown_lab))
    assert (diag_unknown.stop_reply, diag_unknown.stop_observed_at) == ("unknown", first_unknown_now)
    unknown_path = _saved_path(unknown_lab)
    unknown_stat = unknown_path.stat()

    orig_stop = unknown_adapter.stop
    monkeypatch.setattr(unknown_adapter, "stop", _pre_exchange_outage)
    unknown_lab.run.now[0] += 10
    unknown_lab.tick()
    diag_unknown_outage = diagnose(_saved(unknown_lab))
    assert (diag_unknown_outage.stop_reply, diag_unknown_outage.stop_observed_at) == ("unknown", first_unknown_now)
    assert unknown_path.stat().st_ino == unknown_stat.st_ino
    assert unknown_path.stat().st_mtime_ns == unknown_stat.st_mtime_ns

    monkeypatch.setattr(unknown_adapter, "stop", orig_stop)
    unknown_clock[0] = 8100.0
    unknown_adapter.set_stop_reply(unknown_agent_id, "refused")
    unknown_lab.run.now[0] += 10
    retry_refusal_now = float(unknown_lab.run.now[0])
    unknown_lab.tick()
    diag_upgraded = diagnose(_saved(unknown_lab))
    assert (diag_upgraded.stop_reply, diag_upgraded.stop_observed_at) == ("refused", retry_refusal_now)


class _WorkerCrash(BaseException):
    pass


class _CrashOnStopReplyRecorder(ProgressRecorder):
    def record_stop_reply(self, *args: object, **kwargs: object) -> NoReturn:
        raise _WorkerCrash("simulated crash between stop and progress write")


@pytest.mark.parametrize("reply_class", ["acknowledged", "already-ended", "missing-session"])
def test_worker_reconstruction_keeps_stop_observation(
    tmp_path: Path, reply_class: StopReplyClass
) -> None:
    lab_a, adapter_a = _silent_claude_cli_lab(tmp_path / "after-confirm", adapter_clock=[7000.0])
    lab_a.tick()
    [(agent_id_a,)] = lab_a.run.rows("SELECT agent_id FROM qa_lanes")
    adapter_a.set_stop_reply(agent_id_a, reply_class)

    lab_a.run.now[0] += 300
    stop_tick_a = float(lab_a.run.now[0])
    lab_a.tick()
    assert diagnose(_saved(lab_a)).stop_reply == reply_class
    assert diagnose(_saved(lab_a)).stop_observed_at == stop_tick_a

    lab_a.worker = lab_a.new_worker()
    lab_a.tick(2)
    diag_a = diagnose(_saved(lab_a))
    assert diag_a.stop_reply == reply_class
    assert diag_a.stop_observed_at == stop_tick_a

    runner_time = 7777.5
    lab_b, adapter_b = _silent_claude_cli_lab(tmp_path / "crash-recover", adapter_clock=[runner_time])
    lab_b.tick()
    [(agent_id_b,)] = lab_b.run.rows("SELECT agent_id FROM qa_lanes")
    adapter_b.set_stop_reply(agent_id_b, reply_class)

    lab_b.run.now[0] += 300
    lab_b.worker = dataclasses.replace(
        lab_b.worker,
        progress=_CrashOnStopReplyRecorder(lab_b.run.queue.path.parent / "qa-progress"),
    )
    with pytest.raises(_WorkerCrash):
        lab_b.tick()

    assert lab_b.lanes()[0][3] == "running"
    assert lab_b.lanes()[0][4].startswith("timeout-stop-unconfirmed:")
    assert _saved(lab_b).stop is None
    assert adapter_b.stop_reply(agent_id_b) == StopReply(reply_class, runner_time)

    lab_b.run.now[0] += 90
    rebuilt_now = float(lab_b.run.now[0])
    assert rebuilt_now != runner_time
    lab_b.worker = lab_b.new_worker()
    lab_b.tick()

    assert lab_b.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    diag_b = diagnose(_saved(lab_b))
    assert diag_b.stop_reply == reply_class
    assert diag_b.stop_observed_at == runner_time


def test_local_ended_marker_does_not_manufacture_stop_reply(tmp_path: Path) -> None:
    lab, adapter = _silent_claude_cli_lab(tmp_path, adapter_clock=[6000.0])
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")

    adapter.end(agent_id)
    assert adapter.stop_reply(agent_id) is None

    lab.run.now[0] += 300
    lab.tick()

    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    assert adapter.stop_reply(agent_id) is None
    saved = _saved(lab)
    assert saved.stop is None
    diag = diagnose(saved)
    assert diag.stop_reply == "unknown"
    assert diag.stop_observed_at is None


def test_stop_reply_read_failure_leaves_stop_outcome_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _run_case(name: str, *, mode: str) -> tuple[Lab, list[tuple]]:
        lab, adapter = _silent_claude_cli_lab(tmp_path / name, adapter_clock=[6500.0])
        if mode == "baseline":
            lab.worker = dataclasses.replace(lab.worker, progress=None)
        elif mode == "failing-recorder":
            lab.worker = dataclasses.replace(lab.worker, progress=_FailingRecorder())
        lab.tick()
        [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")
        adapter.set_stop_reply(agent_id, "already-ended")

        if mode == "raising-reader":
            def _boom(_agent_id: str) -> NoReturn:
                raise RuntimeError(f"stop_reply secret={_RECORDER_SECRET} link={_RECORDER_PRIVATE_LINK}")
            monkeypatch.setattr(adapter, "stop_reply", _boom)
        elif mode == "bad-return":
            monkeypatch.setattr(adapter, "stop_reply", lambda _agent_id: "not-a-stop-reply")

        lab.run.now[0] += 300
        lab.tick()
        [(lane_id,)] = lab.run.rows("SELECT lane_id FROM qa_lanes")
        events = [
            (event, detail.replace(lane_id, "<lane_id>"))
            for event, detail in lab.run.rows("SELECT event, detail FROM job_events ORDER BY rowid")
        ]
        return lab, events

    baseline_lab, baseline_events = _run_case("baseline", mode="baseline")
    raising_lab, raising_events = _run_case("raising", mode="raising-reader")
    bad_return_lab, bad_return_events = _run_case("bad-return", mode="bad-return")
    failing_rec_lab, failing_rec_events = _run_case("failing-recorder", mode="failing-recorder")

    base_snap = _worker_snapshot(baseline_lab)
    assert _worker_snapshot(raising_lab) == base_snap
    assert raising_events == baseline_events
    assert _worker_snapshot(bad_return_lab) == base_snap
    assert bad_return_events == baseline_events
    assert _worker_snapshot(failing_rec_lab) == base_snap
    assert failing_rec_events == baseline_events

    raising_progress_logs = [line for line in raising_lab.logs if line.startswith("qa progress:")]
    assert raising_progress_logs == ["qa progress: RuntimeError"]
    assert not any(_RECORDER_SECRET in line or _RECORDER_PRIVATE_LINK in line for line in raising_lab.logs)

    failing_progress_logs = [line for line in failing_rec_lab.logs if line.startswith("qa progress:")]
    assert failing_progress_logs == ["qa progress: RuntimeError"]
    assert not any(_RECORDER_SECRET in line or _RECORDER_PRIVATE_LINK in line for line in failing_rec_lab.logs)

    assert _saved(bad_return_lab).stop is None
    assert not any(line.startswith("qa progress:") for line in bad_return_lab.logs)


def _diagnostic_failure_modes() -> list[tuple[StopReplyClass, str]]:
    return [
        *((reply_class, mode) for reply_class in STOP_REPLY_CLASSES for mode in ("failing-recorder", "malformed-recorder")),
        *((reply_class, "failing-marker") for reply_class in ("refused", "unknown")),
    ]


@pytest.mark.parametrize(("reply_class", "mode"), _diagnostic_failure_modes())
def test_failed_diagnostic_write_matches_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply_class: StopReplyClass,
    mode: str,
) -> None:
    def _drive(name: str, *, case_mode: str) -> dict[str, object]:
        runner_clock = [7100.0]
        lab, adapter = _silent_claude_cli_lab(tmp_path / name, adapter_clock=runner_clock)
        recorder: _FailingRecorder | _MalformedRecorder | None = None
        if case_mode == "control":
            lab.worker = dataclasses.replace(lab.worker, progress=None)
        elif case_mode == "failing-recorder":
            recorder = _FailingRecorder()
            lab.worker = dataclasses.replace(lab.worker, progress=recorder)
        elif case_mode == "malformed-recorder":
            recorder = _MalformedRecorder()
            lab.worker = dataclasses.replace(lab.worker, progress=recorder)
        lab.tick()
        [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")

        marker_write_attempts = 0
        orig_write_json = claude_cloud._write_json_atomic
        with monkeypatch.context() as patch:
            if case_mode == "failing-marker":
                def _fail_unconfirmed_marker(path: Path, payload: dict[str, object]) -> None:
                    nonlocal marker_write_attempts
                    if payload.get("state") != "ended":
                        marker_write_attempts += 1
                        raise OSError(f"marker disk full {_RECORDER_SECRET} {_RECORDER_PRIVATE_LINK}")
                    orig_write_json(path, payload)

                patch.setattr(claude_cloud, "_write_json_atomic", _fail_unconfirmed_marker)

            adapter.set_stop_reply(agent_id, reply_class)
            lab.run.now[0] += 300
            lab.tick()
            after_stop = {
                "snapshot": _worker_snapshot(lab),
                "events": _normalized_job_events(lab),
                "stop_calls": len(adapter.stop_calls),
                "status": adapter.status(agent_id),
            }
            in_memory_reply = adapter.stop_reply(agent_id)
            disk_marker_after_stop = json.loads(adapter._runner._session_marker(agent_id).read_text(encoding="utf-8"))

            if reply_class not in CONFIRMED_STOP_REPLY_CLASSES:
                adapter.set_stop_reply(agent_id, "acknowledged")
            lab.tick()
            after_retry = {
                "snapshot": _worker_snapshot(lab),
                "events": _normalized_job_events(lab),
                "stop_calls": len(adapter.stop_calls),
                "status": adapter.status(agent_id),
            }

        return {
            "after_stop": after_stop,
            "after_retry": after_retry,
            "in_memory_reply": in_memory_reply,
            "disk_marker_after_stop": disk_marker_after_stop,
            "marker_write_attempts": marker_write_attempts,
            "recorder_calls": 0 if recorder is None else recorder.calls,
            "logs": list(lab.logs),
        }

    control = _drive("control", case_mode="control")
    got = _drive(mode, case_mode=mode)

    assert got["after_stop"] == control["after_stop"]
    assert got["after_retry"] == control["after_retry"]

    progress_logs = [line for line in got["logs"] if line.startswith("qa progress:")]
    assert len(progress_logs) <= 1
    if mode == "failing-recorder":
        assert got["recorder_calls"] > 0
        assert progress_logs == ["qa progress: RuntimeError"]
    elif mode == "malformed-recorder":
        assert got["recorder_calls"] > 0
        assert progress_logs == ["qa progress: TypeError"]
    else:
        assert got["marker_write_attempts"] == 1
        assert "stop_reply" not in got["disk_marker_after_stop"]
        assert got["in_memory_reply"] == StopReply(reply_class, 7100.0)
        assert got["after_stop"]["snapshot"]["qa_lanes"][0][3] == "running"
        assert str(got["after_stop"]["snapshot"]["qa_lanes"][0][4]).startswith("timeout-stop-unconfirmed:")
        assert progress_logs == []

    assert _operational_logs(got["logs"]) == control["logs"]
    assert all(_RECORDER_SECRET not in line and _RECORDER_PRIVATE_LINK not in line for line in got["logs"])


@pytest.mark.parametrize("reply_class", STOP_REPLY_CLASSES)
def test_stop_reply_keeps_pre_deadline_progress(tmp_path: Path, reply_class: StopReplyClass) -> None:
    lab, adapter = _silent_claude_cli_lab(tmp_path, adapter_clock=[9000.0])
    lab.tick()
    [(agent_id,)] = lab.run.rows("SELECT agent_id FROM qa_lanes")

    before = _saved(lab)
    before_diag = diagnose(before)
    assert before.stop is None
    assert before_diag.stop_reply == "unknown"
    assert before_diag.stop_observed_at is None

    adapter.set_stop_reply(agent_id, reply_class)
    lab.run.now[0] += 300
    stop_tick_now = float(lab.run.now[0])
    lab.tick()

    after = _saved(lab)
    after_diag = diagnose(after)
    assert after.reached == before.reached
    assert after.observed == before.observed
    assert dataclasses.replace(after, stop=None) == before
    assert after.stop == StopReply(reply_class, stop_tick_now)

    assert after_diag.stage == before_diag.stage
    assert after_diag.intervals == before_diag.intervals
    assert after_diag.intervals["boot"] == "unknown:not-reported"
    assert after_diag.intervals["doctor"] == "unknown:not-reported"
    assert str(after_diag.intervals["accept→activity"]).startswith("unknown:")
    assert str(after_diag.intervals["activity→checkpoint"]).startswith("unknown:")
    assert after_diag.intervals["checkpoint→bundle"] == "unknown:not-reached"
    assert after_diag.stop_reply == reply_class
    assert after_diag.stop_observed_at == stop_tick_now
    assert (
        dataclasses.replace(
            after_diag,
            stop_reply=before_diag.stop_reply,
            stop_observed_at=before_diag.stop_observed_at,
        )
        == before_diag
    )


@pytest.mark.parametrize("reply_class", STOP_REPLY_CLASSES)
def test_stop_reply_progress_and_logs_redacted(tmp_path: Path, reply_class: StopReplyClass) -> None:
    raw_canary = "raw-stop-stderr-canary-7741"
    cred_canary = "sk-ant-api03-canary-secret-9182"
    link_canary = "https://private.invalid/stop/secret-99?sig=abc123"

    lab, adapter = _silent_claude_cli_lab(tmp_path / "recorded", adapter_clock=[9000.0])
    control, control_adapter = _silent_claude_cli_lab(tmp_path / "control", adapter_clock=[9000.0])
    control.worker = dataclasses.replace(control.worker, progress=None)

    lab.tick()
    control.tick()
    [(lane_id, agent_id)] = lab.run.rows("SELECT lane_id, agent_id FROM qa_lanes")
    [(control_agent_id,)] = control.run.rows("SELECT agent_id FROM qa_lanes")

    extra = f"{agent_id} {raw_canary} token={cred_canary} {link_canary}"
    adapter.set_stop_reply(agent_id, reply_class, extra=extra)
    control_adapter.set_stop_reply(control_agent_id, reply_class, extra=extra)

    lab.run.now[0] += 300
    control.run.now[0] += 300
    stop_tick_now = float(lab.run.now[0])
    lab.tick()
    control.tick()

    raw_text = _saved_path(lab).read_text(encoding="utf-8")
    raw_payload = json.loads(raw_text)
    assert set(raw_payload.keys()) == SERIALIZED_KEYS | STOP_KEYS | {"startup_offer"}
    assert raw_payload["startup_offer"] == "requested"
    assert raw_payload["stop_reply"] == reply_class
    assert raw_payload["stop_observed_at"] == stop_tick_now

    forbidden_in_diagnostics = (
        agent_id,
        raw_canary,
        cred_canary,
        "sk-ant-",
        link_canary,
        "private.invalid",
        "already ended",
        "not found",
        "permission denied",
        "ECONNRESET",
    )
    for canary in forbidden_in_diagnostics:
        assert canary not in raw_text

    diag_logs = [line for line in lab.logs if line.startswith("qa progress:") or "stalled at " in line]
    if reply_class in CONFIRMED_STOP_REPLY_CLASSES:
        assert len(diag_logs) == 1
    for line in diag_logs:
        for canary in (*forbidden_in_diagnostics, lane_id):
            assert canary not in line

    for line in lab.logs:
        for secret in (cred_canary, "sk-ant-", link_canary, "private.invalid"):
            assert secret not in line

    assert _operational_logs(lab.logs) == control.logs


_MISSED = re.compile(
    r"qa activity streams: poll missed at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ "
    r"\(stage record-owed, OperationalError SQLITE_BUSY\); (1 attempt|attempt unknown) unobserved"
)
_RESUMED = re.compile(
    r"qa activity streams: polls resumed at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ "
    r"after (\d+) missed since \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
)


@contextmanager
def _sqlite_locked(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(queue_module, "BUSY_TIMEOUT_SECONDS", 0.05)
    holder = sqlite3.connect(lab.run.queue.path, timeout=0.05, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        holder.rollback()
        holder.close()
        monkeypatch.undo()


def _owing_lab(tmp_path: Path, replay_root: Path, *, proof: bool) -> Lab:
    lab = _observer_lab(tmp_path, "claude-cloud", replay_root, "private")
    lab.tick()
    lab.worker.stream_activity()
    lab.tick()
    if proof:
        [(run_id,)] = lab.run.rows("SELECT run_id FROM qa_lanes")
        prefix = lane_prefix(REPO, run_id, 1) + "live/qa-1"
        lab.storage.objects[prefix + ".png"] = png()
        lab.storage.objects[prefix + ".json"] = note("qa-1", "title visible")
    return lab


def _gap_lines(lab: Lab) -> list[str]:
    return [line for line in lab.logs if line.startswith("qa activity streams")]


@pytest.mark.parametrize("proof", [False, True], ids=["empty", "proof"])
def test_unlocked_poll_control_reports_no_gap(tmp_path: Path, replay_root: Path, proof: bool) -> None:
    lab = _owing_lab(tmp_path, replay_root, proof=proof)
    lab.worker.stream_activity()
    saved = _saved(lab)
    assert saved.observer == "available"
    assert saved.reached is (Milestone.CHECKPOINT if proof else Milestone.RUNNER_ACCEPTED)
    assert _gap_lines(lab) == []
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(0,)]


def test_locked_poll_is_a_timed_gap_not_an_empty_read(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = _owing_lab(tmp_path, replay_root, proof=True)
    with _sqlite_locked(lab, monkeypatch):
        for _ in range(3):
            lab.worker.stream_activity()
            lab.tick()
    [missed] = _gap_lines(lab)
    assert _MISSED.fullmatch(missed) and "1 attempt" in missed
    saved = _saved(lab)
    assert saved.observer == "unavailable"
    assert saved.reached is Milestone.RUNNER_ACCEPTED
    assert diagnose(saved).stage == "accepted-observer-unavailable"
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(0,)]
    assert lab.worker._owed_polls.qsize() == 4

    lab.worker.stream_activity()
    resumed = _gap_lines(lab)[1]
    assert _RESUMED.fullmatch(resumed)[1] == "3"
    assert _saved(lab).reached is Milestone.CHECKPOINT
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(0,)]
    lab.worker.stream_activity()
    assert len(_gap_lines(lab)) == 2

    for canary in ("locked", "database", str(lab.run.queue.path.parent), str(replay_root), "session_", "title visible"):
        assert not any(canary in line for line in _gap_lines(lab)), canary
        assert canary not in _saved_path(lab).read_text(encoding="utf-8"), canary


def test_lock_without_an_owed_attempt_keeps_worker_level_uncertainty(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = _owing_lab(tmp_path, replay_root, proof=False)
    lab.worker.stream_activity()
    lab.worker = lab.new_worker()
    lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
    monkeypatch.setattr(telemetry, "ensure_table", lambda connection: connection.execute("UPDATE jobs SET id = id"))
    with _sqlite_locked(lab, monkeypatch):
        lab.worker.stream_activity()
    [missed] = _gap_lines(lab)
    assert "attempt unknown unobserved" in missed
    assert "stage telemetry-table" in missed
    assert _saved(lab).observer == "available"


@pytest.mark.parametrize("recovery", ["later-poll", "final-probe", "removed"])
def test_released_lock_recovers_retained_proof_only(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch, recovery: str
) -> None:
    lab = _owing_lab(tmp_path, replay_root, proof=True)
    start = lab.run.rows("SELECT started_at FROM qa_lanes")[0][0]
    with _sqlite_locked(lab, monkeypatch):
        lab.worker.stream_activity()
    if recovery == "removed":
        for key in [key for key in lab.storage.objects if f"/{LIVE_DIR}" in key]:
            del lab.storage.objects[key]
    if recovery != "final-probe":
        lab.worker.stream_activity()
    lab.run.now[0] = start + 300
    lab.tick()
    lab.worker.stream_activity()

    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    assert lab.header()["result"] == "BLOCKED"
    assert len(lab.launched()) == len(lab.fakes["claude-cloud"].stopped) == 1
    assert lab.run.rows("SELECT finished_at - started_at FROM qa_lanes") == [(300,)]
    lab.worker = lab.new_worker()
    saved = _saved(lab)
    assert saved.observer == "unavailable"
    if recovery == "removed":
        assert saved.reached is Milestone.RUNNER_ACCEPTED
        stage = "accepted-observer-unavailable"
        assert diagnose(saved).intervals["activity→checkpoint"] == "unknown:not-observable"
    else:
        assert saved.reached is Milestone.CHECKPOINT
        stage = "checkpoint-without-bundle"
    assert diagnose(saved).stage == stage
    assert any(f"stalled at {stage}" in line for line in lab.logs)
    assert _offline_report(lab)[0].stage_counts == {stage: 1}
    assert not any("provider" in line or "outage" in line for line in _gap_lines(lab))


def test_contention_leaves_a_healthy_sibling_and_valid_result_unchanged(
    tmp_path: Path, replay_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(locked: bool) -> tuple[object, ...]:
        lab = Lab(tmp_path / str(locked), lanes=2)
        lab.worker.environ = {telemetry.REPLAY_ROOT_ENV: str(replay_root), "ORCH_QA_PROGRESS_ROOT": str(replay_root)}
        lab.enqueue(ids=2)
        lab.silent.add((0, 1))
        lab.tick()
        lab.worker.stream_activity()
        for _ in range(3):
            lab.tick()
            if locked:
                with _sqlite_locked(lab, monkeypatch):
                    lab.worker.stream_activity()
        lab.silent.clear()
        lab.tick(2)
        lab.worker.stream_activity()
        return (
            lab.lanes(),
            lab.header()["result"],
            lab.run.rows("SELECT state FROM jobs ORDER BY rowid"),
            lab.run.rows("SELECT finished_at - started_at, activity_polls FROM qa_lanes ORDER BY slice"),
            len(lab.launched()),
            [diagnose(_saved(lab, lane)).stage for lane in (1, 2)],
            len(_gap_lines(lab)),
        )

    control, contended = run(False), run(True)
    assert control[1] == "PASS"
    assert contended[:5] == control[:5]
    assert control[6] == 0 and contended[6] == 2
    assert contended[5] == control[5] == ["handover-complete", "handover-complete"]


def test_read_failure_after_recording_keeps_the_known_attempt_unobserved(tmp_path: Path, replay_root: Path) -> None:
    lab = _owing_lab(tmp_path, replay_root, proof=True)
    start = lab.run.rows("SELECT started_at FROM qa_lanes")[0][0]
    uri = f"file:{lab.run.queue.path}?cache=shared"
    holder = sqlite3.connect(uri, uri=True, isolation_level=None)
    held: list[bool] = []

    class LockedAfterCommit(queue_module._ClosingConnection):
        def commit(self) -> None:
            super().commit()
            if not held:
                holder.execute("BEGIN IMMEDIATE")
                holder.execute("UPDATE jobs SET id = id")
                held.append(True)

    def shared() -> sqlite3.Connection:
        connection = sqlite3.connect(uri, uri=True, timeout=0.05, factory=LockedAfterCommit)
        connection._db_path = lab.run.queue.path
        connection.row_factory = sqlite3.Row
        return connection

    connect = lab.run.queue._connect
    lab.run.queue._connect = shared
    lab.worker.stream_activity()
    lab.run.queue._connect = connect
    holder.rollback()
    holder.close()

    [missed] = _gap_lines(lab)
    assert "(stage read-owed, OperationalError SQLITE_LOCKED_SHAREDCACHE); 1 attempt unobserved" in missed
    assert _saved(lab).observer == "unavailable"
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(1,)]
    assert lab.worker._owed_polls.qsize() == 0

    for key in [key for key in lab.storage.objects if f"/{LIVE_DIR}" in key]:
        del lab.storage.objects[key]
    lab.worker.stream_activity()
    lab.run.now[0] = start + 300
    lab.tick()
    lab.worker.stream_activity()
    assert lab.lanes()[0][3:5] == ("timed-out", "no-result-in-time")
    lab.worker = lab.new_worker()
    saved = _saved(lab)
    assert saved.observer == "unavailable"
    assert saved.reached is Milestone.RUNNER_ACCEPTED
    assert _offline_report(lab)[0].stage_counts == {"accepted-observer-unavailable": 1}


def test_launch_failure_round_trips_and_legacy_keys_parse_unchanged(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path)
    first = _attempt(runner="claude-cloud")
    second = dataclasses.replace(first, attempt=2)
    path = recorder.path_for(first)
    recorder.record(first, Milestone.LAUNCH_CALLED, 10)
    original = json.loads(path.read_text())
    assert set(original) == SERIALIZED_KEYS
    cls = qa_lane_progress.LaunchFailureClass
    recorder.record(first, Milestone.LAUNCH_CALLED, 11, launch_failure=cls.CONFIG)
    recorder.record(second, Milestone.LAUNCH_CALLED, 12, launch_failure=cls.NO_REPLY)

    reader = ProgressRecorder(tmp_path)
    assert json.loads(path.read_text()) == {**original, "launch_failure": "config"}
    assert reader.load(first).launch_failure is cls.CONFIG
    assert reader.load(second).launch_failure is cls.NO_REPLY
    reader.record(first, Milestone.LAUNCH_CALLED, 13, launch_failure=cls.CHECKOUT)
    assert reader.load(first).launch_failure is cls.UNKNOWN
    for invalid in (None, [], "session_private", "pre-invocation"):
        payload = dict(original, launch_failure=invalid)
        assert parse_observer_field(payload)[1] == "invalid launch failure class"
        path.write_text(json.dumps(payload))
        assert reader.load(first).reached is None
    for keys in (SERIALIZED_KEYS, LEGACY_SERIALIZED_KEYS):
        path.write_text(json.dumps({k: original[k] for k in keys}))
        legacy = reader.load(first)
        assert legacy.reached is Milestone.LAUNCH_CALLED and legacy.launch_failure is None


_FAILURES = {
    "list-failed": qa_lane_progress.ReadTally(),
    "fetch-failed": qa_lane_progress.ReadTally(listed=True, fetch_failed=1),
    "poll-missed": qa_lane_progress.POLL_MISSED,
}
_HEALTHY = {
    "listed-empty": qa_lane_progress.ReadTally(listed=True),
    "receipt": qa_lane_progress.ReadTally(listed=True, receipts=1),
    "rejected": qa_lane_progress.ReadTally(listed=True, rejected=1),
}


def _fresh_observation(attempt: Attempt | None = None) -> qa_lane_progress.ObservationRecord:
    return qa_lane_progress.ObservationRecord(attempt=attempt or _attempt())


@pytest.mark.parametrize("closer", sorted(_HEALTHY))
@pytest.mark.parametrize("cause", sorted(_FAILURES))
def test_fold_read_causes(cause: str, closer: str) -> None:
    fold = qa_lane_progress.fold_read
    record = fold(_fresh_observation(), 34.0, _HEALTHY["listed-empty"])
    assert record.gaps == () and record.first_gap_at is None and record.last_healthy_at == 34.0

    record = fold(record, 65.0, _FAILURES[cause])
    assert record.first_gap_at == 65.0
    assert record.gaps == (qa_lane_progress.Gap(65.0, cause, 1, None, None),)

    record = fold(record, 95.0, _HEALTHY[closer])
    assert record.gaps == (qa_lane_progress.Gap(65.0, cause, 1, 95.0, closer),)
    assert record.last_healthy_at == 95.0

    record = fold(record, 96.0, _FAILURES[cause])
    assert record.first_gap_at == 65.0
    assert [gap.opened_at for gap in record.gaps] == [65.0, 96.0]

    outage = _fresh_observation()
    for tick in range(5):
        outage = fold(outage, 65.0 + tick, _FAILURES[cause])
    assert outage.gaps == (qa_lane_progress.Gap(65.0, cause, 5, None, None),)
    assert outage.last_healthy_at is None
    assert outage.counts[cause] == 5


def test_fold_read_same_poll_failure() -> None:
    fold = qa_lane_progress.fold_read
    mixed = fold(_fresh_observation(), 65.0, qa_lane_progress.ReadTally(listed=True, fetch_failed=1, receipts=1))
    assert mixed.gaps == (qa_lane_progress.Gap(65.0, "fetch-failed", 1, None, None),)
    assert mixed.counts["receipt"] == 1 and mixed.counts["fetch-failed"] == 1
    assert mixed.last_healthy_at is None

    control = fold(_fresh_observation(), 65.0, qa_lane_progress.ReadTally(listed=True, receipts=2))
    assert control.gaps == ()
    assert control.counts["receipt"] == 2
    assert control.last_healthy_at == 65.0


def test_fold_read_is_bounded() -> None:
    fold = qa_lane_progress.fold_read
    cap = qa_lane_progress.COUNT_CAP
    record = _fresh_observation()
    now = 10.0
    for _ in range(cap + qa_lane_progress.MAX_GAPS + 2):
        record = fold(record, now, qa_lane_progress.ReadTally(listed=True, fetch_failed=3))
        record = fold(record, now + 0.5, qa_lane_progress.ReadTally(listed=True, receipts=2))
        now += 1.0
    assert len(record.gaps) == qa_lane_progress.MAX_GAPS
    assert record.gaps_dropped == cap
    for _ in range(10_000):
        record = fold(record, now, qa_lane_progress.POLL_MISSED)
        now += 1.0
    assert len(record.gaps) <= qa_lane_progress.MAX_GAPS
    assert record.gaps[-1].misses == cap and record.gaps[-1].closed_at is None
    assert all(gap.closed_at is not None for gap in record.gaps[:-1])
    assert record.first_gap_at == 10.0
    assert record.gaps_dropped <= cap
    assert record.counts["fetch-failed"] == cap
    assert all(0 <= value <= cap for value in record.counts.values())


def _observation_file(root: Path, attempt: Attempt) -> Path:
    return root / "observation" / f"{attempt.lane_id}-{attempt.attempt}.json"


def test_observation_reload(tmp_path: Path) -> None:
    attempt = _attempt()
    first = ProgressRecorder(tmp_path).fold_observation(attempt, 65.0, qa_lane_progress.ReadTally())
    assert _observation_file(tmp_path, attempt).is_file()
    assert first.first_gap_at == 65.0

    second = ProgressRecorder(tmp_path)
    record = second.fold_observation(attempt, 70.0, qa_lane_progress.POLL_MISSED)
    assert record.gaps == (qa_lane_progress.Gap(65.0, "list-failed", 2, None, None),)
    assert ProgressRecorder(tmp_path).load_observation(attempt).last_failure == "poll-missed"
    record = ProgressRecorder(tmp_path).fold_observation(attempt, 95.0, _HEALTHY["receipt"])
    assert record.gaps[0].closed_at == 95.0 and record.last_failure is None
    record = ProgressRecorder(tmp_path).fold_observation(attempt, 120.0, _FAILURES["fetch-failed"])
    assert record.gaps[1] == qa_lane_progress.Gap(120.0, "fetch-failed", 1, None, None)
    assert record.first_gap_at == 65.0
    assert ProgressRecorder(tmp_path).load_observation(attempt) == record


@pytest.mark.parametrize("field_name", ["run_id", "runner"])
def test_observation_attempt_scope(tmp_path: Path, field_name: str) -> None:
    logs: list[str] = []
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    recorder.fold_observation(attempt, 65.0, qa_lane_progress.ReadTally())
    path = _observation_file(tmp_path, attempt)
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored[field_name] = "other"
    path.write_text(json.dumps(stored), encoding="utf-8")

    reloaded = recorder.load_observation(attempt)
    assert reloaded.gaps == ()
    assert reloaded.first_gap_at == "unknown:not-recorded"
    assert logs == ["qa progress: ignoring invalid observation for lane-1 attempt 1"]

    sibling = _attempt(lane_id="lane-2")
    retry = _attempt(attempt=2)
    for other in (sibling, retry):
        record = recorder.fold_observation(other, 80.0, _HEALTHY["listed-empty"])
        assert record.gaps == () and record.first_gap_at is None
        assert _observation_file(tmp_path, other).is_file()


@pytest.mark.parametrize("progress", ["unavailable", "legacy"])
def test_observation_legacy_unknown(tmp_path: Path, progress: str) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    if progress == "unavailable":
        recorder.mark_unavailable(attempt)
    else:
        legacy = {"lane_id": "lane-1", "run_id": "run-1", "attempt": 1, "runner": "cursor-cloud",
                  "reached": None, "observed": {}}
        recorder.path_for(attempt).write_text(json.dumps(legacy), encoding="utf-8")

    record = recorder.fold_observation(attempt, 65.0, qa_lane_progress.ReadTally())
    assert record.first_gap_at == "unknown:not-recorded"
    assert record.gaps[0].opened_at == 65.0
    recorder.fold_observation(attempt, 95.0, _HEALTHY["receipt"])
    record = recorder.fold_observation(attempt, 120.0, qa_lane_progress.POLL_MISSED)
    assert record.first_gap_at == "unknown:not-recorded"
    assert len(record.gaps) == 2

    available = _attempt(lane_id="lane-available")
    recorder.record(available, Milestone.RUNNER_ACCEPTED, 10.0)
    assert recorder.fold_observation(available, 65.0, qa_lane_progress.ReadTally()).first_gap_at == 65.0


def _leaves(value: object) -> Iterator[object]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def test_observation_payload_allowlist(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    for now, read in [
        (60.0, _HEALTHY["listed-empty"]),
        (61.0, _HEALTHY["rejected"]),
        (62.0, _HEALTHY["receipt"]),
        (65.0, _FAILURES["list-failed"]),
        (66.0, _FAILURES["fetch-failed"]),
        (95.0, _HEALTHY["receipt"]),
        (96.0, _FAILURES["poll-missed"]),
    ]:
        recorder.fold_observation(attempt, now, read)
    recorder.record_final(attempt, 130.0, "fetch-failed")

    path = _observation_file(tmp_path, attempt)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored) == qa_lane_progress.OBSERVATION_KEYS | {"final"}
    assert all(set(gap) == qa_lane_progress.OBSERVATION_GAP_KEYS for gap in stored["gaps"])
    assert stored["quiet"]
    assert all(set(item) == qa_lane_progress.OBSERVATION_QUIET_KEYS for item in stored["quiet"])
    assert set(stored["counts"]) == qa_lane_progress.OBSERVATION_COUNT_KEYS
    assert set(stored["final"]) == qa_lane_progress.OBSERVATION_FINAL_KEYS
    assert [gap["closed_at"] for gap in stored["gaps"]] == [95.0, None]

    enums = (
        set(get_args(qa_lane_progress.GapCause))
        | set(get_args(qa_lane_progress.HealthyRead))
        | set(get_args(qa_lane_progress.FinalOutcome))
        | {"unknown:not-recorded"}
    )
    identity = {stored.pop(key) for key in ("lane_id", "run_id", "runner")}
    assert identity == {attempt.lane_id, attempt.run_id, attempt.runner}
    for leaf in _leaves(stored):
        assert leaf is None or (isinstance(leaf, (int, float)) and not isinstance(leaf, bool)) or leaf in enums, leaf

    pristine = path.read_text(encoding="utf-8")
    for mutate in (
        lambda raw: raw.__setitem__("detail", "boom"),
        lambda raw: raw["gaps"][0].__setitem__("error", "Traceback"),
        lambda raw: raw["gaps"][0].__setitem__("cause", "timeout"),
        lambda raw: raw["counts"].__setitem__("exception", 1),
        lambda raw: raw["final"].__setitem__("outcome", "crashed"),
        lambda raw: raw.__setitem__("first_gap_at", "later"),
        lambda raw: raw.__setitem__("final", None),
        lambda raw: raw.__setitem__("schema", True),
    ):
        raw = json.loads(pristine)
        mutate(raw)
        path.write_text(json.dumps(raw), encoding="utf-8")
        loaded = recorder.load_observation(attempt)
        assert loaded.gaps == () and loaded.final is None


def _fold_healthy(record: qa_lane_progress.ObservationRecord, times: list[float]) -> qa_lane_progress.ObservationRecord:
    for now in times:
        record = qa_lane_progress.fold_read(record, now, _HEALTHY["listed-empty"])
    return record


def test_twin_cadences_fold_to_different_records() -> None:
    Quiet = qa_lane_progress.Quiet
    t = 1000.0
    steady = _fold_healthy(_fresh_observation(), [t + s for s in (30, 60, 90, 120, 150, 180, 210)])
    burst = _fold_healthy(_fresh_observation(), [t + s for s in (30, 35, 40, 45, 50, 60, 210)])

    assert steady != burst
    assert steady.quiet == tuple(Quiet(t + a, t + a + 30) for a in (30, 60, 90, 120, 150, 180))
    assert burst.quiet == (
        Quiet(t + 30, t + 35), Quiet(t + 35, t + 40), Quiet(t + 40, t + 45),
        Quiet(t + 45, t + 50), Quiet(t + 50, t + 60), Quiet(t + 60, t + 210),
    )
    assert steady.first_read_at == burst.first_read_at == t + 30
    assert steady.quiet_floor == burst.quiet_floor == 0.0

    fold = qa_lane_progress.fold_read
    mixed = fold(_fresh_observation(), t + 30, _HEALTHY["receipt"])
    mixed = fold(mixed, t + 60, _FAILURES["poll-missed"])
    assert mixed.quiet == (Quiet(t + 30, t + 60),)
    assert mixed.gaps[-1].opened_at == t + 60
    mixed = fold(mixed, t + 90, _HEALTHY["rejected"])
    assert mixed.quiet == (Quiet(t + 30, t + 60),)
    mixed = fold(mixed, t + 120, _HEALTHY["listed-empty"])
    assert mixed.quiet == (Quiet(t + 30, t + 60), Quiet(t + 90, t + 120))

    first_failed = fold(_fresh_observation(), t + 10, _FAILURES["list-failed"])
    assert first_failed.first_read_at == t + 10 and first_failed.quiet == ()

    in_order = _fold_healthy(_fresh_observation(), [t + s for s in range(0, 421, 20)])
    late = _fold_healthy(in_order, [t + 100, t + 250, t + 400])
    assert late.quiet == in_order.quiet and in_order.quiet[-1] == Quiet(t + 400, t + 420)


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_quiet_intervals_survive_a_recorder_restart_per_attempt(tmp_path: Path, runner: str) -> None:
    attempt = _attempt(runner=runner)
    sibling = _attempt(runner=runner, lane_id="lane-2")
    retry = _attempt(runner=runner, attempt=2)
    reads = [
        (30.0, _HEALTHY["listed-empty"]),
        (60.0, _HEALTHY["receipt"]),
        (180.0, _FAILURES["poll-missed"]),
        (210.0, _HEALTHY["listed-empty"]),
        (215.0, _HEALTHY["rejected"]),
        (400.0, _HEALTHY["listed-empty"]),
    ]
    expected = _fresh_observation(attempt)
    for now, read in reads:
        expected = qa_lane_progress.fold_read(expected, now, read)
    assert expected.quiet == (
        qa_lane_progress.Quiet(30.0, 60.0), qa_lane_progress.Quiet(60.0, 180.0),
        qa_lane_progress.Quiet(210.0, 215.0), qa_lane_progress.Quiet(215.0, 400.0),
    )

    def history() -> tuple[object, object, object]:
        record = ProgressRecorder(tmp_path).load_observation(attempt)
        return record.quiet, record.first_read_at, record.quiet_floor

    neighbours = [
        lambda r, now: r.fold_observation(sibling, now + 1, _HEALTHY["listed-empty"]),
        lambda r, now: r.fold_observation(retry, now + 2, _FAILURES["list-failed"]),
        lambda r, now: r.fold_observation(retry, now + 3, _HEALTHY["receipt"]),
        lambda r, now: r.record_heartbeat_read(attempt, now + 4, "valid"),
        lambda r, now: r.record_heartbeat_offer(attempt, "requested"),
        lambda r, now: r.record(attempt, Milestone.CHECKOUT_DONE, now + 5),
    ]
    for now, read in reads:
        ProgressRecorder(tmp_path).fold_observation(attempt, now, read)
        for neighbour in neighbours:
            before = history()
            neighbour(ProgressRecorder(tmp_path), now)
            assert history() == before

    loaded = ProgressRecorder(tmp_path).load_observation(attempt)
    assert (loaded.quiet, loaded.first_read_at, loaded.quiet_floor) == (
        expected.quiet, expected.first_read_at, expected.quiet_floor,
    )
    assert loaded.gaps == expected.gaps
    assert ProgressRecorder(tmp_path).load_observation(sibling).quiet != expected.quiet
    assert ProgressRecorder(tmp_path).load_observation(retry).quiet != expected.quiet


def _observation_bytes(record: qa_lane_progress.ObservationRecord) -> int:
    return len(json.dumps(qa_lane_progress._serialize_observation(record)))


def test_quiet_history_is_bounded_and_floors_evictions() -> None:
    cap = qa_lane_progress.MAX_QUIET
    cadences = [1.0, 2.0, 3.0, 5.0, 8.0, 13.0, 4.0, 7.0]
    times = [100_000.0, 105_000.0]
    for index in range(10_000 - len(times)):
        times.append(times[-1] + cadences[(index * 5) % len(cadences)])

    record = _fresh_observation()
    sizes = {}
    for count, now in enumerate(times, start=1):
        record = qa_lane_progress.fold_read(record, now, _HEALTHY["listed-empty"])
        assert len(record.quiet) <= cap
        if count in (100, 10_000):
            sizes[count] = _observation_bytes(record)

    intervals = [(end - start, index, start, end) for index, (start, end) in enumerate(zip(times, times[1:]))]
    ranked = sorted(intervals)
    kept, evicted = ranked[-cap:], ranked[:-cap]
    assert record.quiet == tuple(
        qa_lane_progress.Quiet(start, end) for _, _, start, end in sorted(kept, key=lambda item: item[1])
    )
    assert record.quiet_floor == max(length for length, *_ in evicted) == 13.0
    assert qa_lane_progress.Quiet(100_000.0, 105_000.0) in record.quiet
    assert all(item.ended_at - item.started_at >= record.quiet_floor for item in record.quiet)
    assert sizes[10_000] <= sizes[100] + 8

    with_failures = _fresh_observation()
    for index, now in enumerate(times[:500]):
        read = _FAILURES["fetch-failed"] if index % 7 == 3 else _HEALTHY["receipt"]
        with_failures = qa_lane_progress.fold_read(with_failures, now, read)
    assert len(with_failures.quiet) == cap and len(with_failures.gaps) == qa_lane_progress.MAX_GAPS


def _legacy_payload(tmp_path: Path, attempt: Attempt) -> dict[str, Any]:
    recorder = ProgressRecorder(tmp_path)
    for now, read in [(30.0, _HEALTHY["listed-empty"]), (60.0, _FAILURES["list-failed"]), (90.0, _HEALTHY["receipt"])]:
        recorder.fold_observation(attempt, now, read)
    stored = json.loads(_observation_file(tmp_path, attempt).read_text(encoding="utf-8"))
    assert stored["schema"] == 3
    for key in ("first_read_at", "quiet", "quiet_floor", "last_failure"):
        del stored[key]
    stored["schema"] = 1
    return stored


def test_schema_2_observation_reads_last_failure_not_recorded(tmp_path: Path) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    for now, read in [(30.0, _HEALTHY["listed-empty"]), (60.0, _FAILURES["list-failed"])]:
        recorder.fold_observation(attempt, now, read)
    path = _observation_file(tmp_path, attempt)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["last_failure"] == "list-failed"
    del stored["last_failure"]
    path.write_text(json.dumps(stored | {"schema": 2}), encoding="utf-8")

    assert recorder.load_observation(attempt).last_failure == "unknown:not-recorded"
    assert recorder.fold_observation(attempt, 90.0, _FAILURES["fetch-failed"]).last_failure == "fetch-failed"
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == 3


def test_schema_1_observation_still_reads_with_cadence_not_recorded(tmp_path: Path) -> None:
    logs: list[str] = []
    attempt = _attempt()
    path = _observation_file(tmp_path, attempt)
    legacy = _legacy_payload(tmp_path, attempt)
    path.write_text(json.dumps(legacy), encoding="utf-8")

    recorder = ProgressRecorder(tmp_path, log=logs.append)
    loaded = recorder.load_observation(attempt)
    assert loaded.gaps == (qa_lane_progress.Gap(60.0, "list-failed", 1, 90.0, "receipt"),)
    assert dict(loaded.counts) == {"listed-empty": 1, "list-failed": 1, "receipt": 1}
    assert (loaded.first_gap_at, loaded.last_healthy_at) == (60.0, 90.0)
    assert loaded.quiet == loaded.first_read_at == "unknown:not-recorded"
    assert loaded.quiet_floor == 0.0

    folded = recorder.fold_observation(attempt, 120.0, _HEALTHY["listed-empty"])
    assert folded.quiet == folded.first_read_at == "unknown:not-recorded"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["schema"] == 3 and stored["quiet"] == stored["first_read_at"] == "unknown:not-recorded"
    assert ProgressRecorder(tmp_path).load_observation(attempt) == folded
    assert logs == []

    path.write_text(json.dumps(dict(legacy, quiet=[], first_read_at=30.0, quiet_floor=0.0)), encoding="utf-8")
    rejected = recorder.load_observation(attempt)
    assert rejected.gaps == () and rejected.quiet == "unknown:not-recorded"
    assert logs == ["qa progress: ignoring invalid observation for lane-1 attempt 1"]

    unavailable = _attempt(lane_id="lane-unavailable")
    recorder.mark_unavailable(unavailable)
    record = recorder.fold_observation(unavailable, 30.0, _HEALTHY["listed-empty"])
    record = recorder.fold_observation(unavailable, 60.0, _HEALTHY["listed-empty"])
    assert record.quiet == record.first_read_at == "unknown:not-recorded"


_CANARY = 987654.125


def _quiet_entries(*pairs: tuple[float, float]) -> list[dict[str, float]]:
    return [{"started_at": start, "ended_at": end} for start, end in pairs]


_INVALID_QUIET: dict[str, Any] = {
    "out-of-order": lambda raw: raw.__setitem__(
        "quiet", _quiet_entries((_CANARY + 10, _CANARY + 20), (_CANARY, _CANARY + 5))
    ),
    "overlapping": lambda raw: raw.__setitem__(
        "quiet", _quiet_entries((_CANARY, _CANARY + 10), (_CANARY + 5, _CANARY + 15))
    ),
    "negative-length": lambda raw: raw.__setitem__("quiet", _quiet_entries((_CANARY + 10, _CANARY))),
    "zero-length": lambda raw: raw.__setitem__("quiet", _quiet_entries((_CANARY, _CANARY))),
    "over-cap": lambda raw: raw.__setitem__(
        "quiet", _quiet_entries(*((_CANARY + i, _CANARY + i + 1) for i in range(qa_lane_progress.MAX_QUIET + 1)))
    ),
    "extra-key": lambda raw: raw["quiet"][0].__setitem__("note", f"canary-{_CANARY}"),
    "missing-key": lambda raw: raw.__setitem__("quiet", [{"started_at": _CANARY}]),
    "not-a-list": lambda raw: raw.__setitem__("quiet", f"canary-{_CANARY}"),
    "negative-floor": lambda raw: raw.__setitem__("quiet_floor", -_CANARY),
    "floor-without-full-list": lambda raw: raw.__setitem__("quiet_floor", _CANARY),
    "first-read-text": lambda raw: raw.__setitem__("first_read_at", f"canary-{_CANARY}"),
}


@pytest.mark.parametrize("case", [*sorted(_INVALID_QUIET), "truncated"])
def test_invalid_quiet_history_is_rejected_without_echoing_it(tmp_path: Path, case: str) -> None:
    logs: list[str] = []
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    for now in (30.0, 60.0, 90.0):
        recorder.fold_observation(attempt, now, _HEALTHY["listed-empty"])
    path = _observation_file(tmp_path, attempt)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert len(raw["quiet"]) == 2
    if case == "truncated":
        raw["quiet"][0]["started_at"] = _CANARY
        raw["quiet"][0]["ended_at"] = _CANARY + 30
        text = json.dumps(raw)
        text = text[: text.index(str(_CANARY)) + len(str(_CANARY))]
    else:
        _INVALID_QUIET[case](raw)
        text = json.dumps(raw)
    assert str(_CANARY) in text
    path.write_text(text, encoding="utf-8")

    loaded = recorder.load_observation(attempt)
    assert loaded == qa_lane_progress.ObservationRecord(
        attempt, first_gap_at="unknown:not-recorded", first_read_at="unknown:not-recorded",
        quiet="unknown:not-recorded",
    )
    assert logs == ["qa progress: ignoring invalid observation for lane-1 attempt 1"]
    assert not any(str(_CANARY) in line or "canary" in line for line in logs)

@pytest.mark.parametrize("unavailable", [False, True])
def test_observation_invisible_to_progress_readers(tmp_path: Path, unavailable: bool) -> None:
    attempt = _attempt(runner="claude-cloud")
    recorder = ProgressRecorder(tmp_path)
    if unavailable:
        recorder.mark_unavailable(attempt)
    else:
        recorder.record(attempt, Milestone.CHECKOUT_DONE, 34.0)
    progress_path = recorder.path_for(attempt)
    before = (
        progress_path.read_bytes(),
        load_progress(tmp_path),
        readiness._count_unavailable_progress(tmp_path),
        recorder.load(attempt),
    )

    recorder.fold_observation(attempt, 65.0, qa_lane_progress.ReadTally())
    recorder.fold_observation(attempt, 70.0, _FAILURES["fetch-failed"])
    recorder.fold_observation(attempt, 95.0, _HEALTHY["receipt"])
    recorder.record_final(attempt, 130.0, "no-new-receipt")
    assert _observation_file(tmp_path, attempt).is_file()

    after = (
        progress_path.read_bytes(),
        load_progress(tmp_path),
        readiness._count_unavailable_progress(tmp_path),
        recorder.load(attempt),
    )
    assert after == before
    assert before[2]["claude-cloud"] == int(unavailable)


@pytest.mark.parametrize("outcome", get_args(qa_lane_progress.FinalOutcome))
def test_observation_final_is_separate(tmp_path: Path, outcome: str) -> None:
    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    assert _fresh_observation().final is None
    for now, read in [
        (65.0, _FAILURES["list-failed"]),
        (95.0, _HEALTHY["receipt"]),
        (100.0, _FAILURES["poll-missed"]),
    ]:
        before = recorder.fold_observation(attempt, now, read)
    assert "final" not in json.loads(_observation_file(tmp_path, attempt).read_text(encoding="utf-8"))
    assert recorder.load_observation(attempt).final is None

    after = recorder.record_final(attempt, 130.0, outcome)
    assert after.final == qa_lane_progress.FinalProbe(130.0, outcome)
    assert (after.gaps, after.counts, after.first_gap_at, after.last_healthy_at) == (
        before.gaps, before.counts, before.first_gap_at, before.last_healthy_at,
    )
    assert ProgressRecorder(tmp_path).load_observation(attempt) == after
    assert qa_lane_progress.with_final(after, 140.0, "not-read").final == qa_lane_progress.FinalProbe(140.0, "not-read")

    with pytest.raises(ValueError):
        recorder.record_final(attempt, 140.0, "crashed")
    assert recorder.load_observation(attempt) == after


def _claude_attempt(attempt: int = 1) -> Attempt:
    return _attempt(runner="claude-cloud", attempt=attempt)


def _accepted(recorder: ProgressRecorder, attempt: Attempt) -> None:
    recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 100.0, launch_called_at=90.0)


@pytest.mark.parametrize("state", qa_lane_progress.PROVIDER_STATES)
def test_provider_state_from_allowlist_persists_with_its_time(tmp_path: Path, state: str) -> None:
    attempt = _claude_attempt()
    ProgressRecorder(tmp_path).record_provider_state(attempt, qa_lane_progress.ProviderState(state, 150.0))

    raw = json.loads(ProgressRecorder(tmp_path).path_for(attempt).read_text())
    assert (raw["provider_state"], raw["provider_state_at"]) == (state, 150.0)
    assert ProgressRecorder(tmp_path).load(attempt).provider == qa_lane_progress.ProviderState(state, 150.0)


@pytest.mark.parametrize("value", ["ended", "unknown", "https://example.test/session/abc", 7, None])
def test_provider_state_outside_allowlist_loads_as_unknown(tmp_path: Path, value: object) -> None:
    attempt = _claude_attempt()
    recorder = ProgressRecorder(tmp_path)
    _accepted(recorder, attempt)
    path = recorder.path_for(attempt)
    raw = json.loads(path.read_text())
    path.write_text(json.dumps({**raw, "provider_state": value, "provider_state_at": 150.0}))

    loaded = ProgressRecorder(tmp_path).load(attempt)

    assert loaded.provider is None
    assert loaded.reached is Milestone.RUNNER_ACCEPTED
    assert qa_lane_progress.provider_state(value, 150.0) is None
    with pytest.raises(ValueError):
        qa_lane_progress.ProviderState(value, 150.0)


@pytest.mark.parametrize("marker", get_args(claude_cloud.AgentStatus))
def test_no_recorder_method_takes_the_local_session_marker_as_provider_state(
    tmp_path: Path, marker: str,
) -> None:
    attempt = _claude_attempt()
    recorder = ProgressRecorder(tmp_path)
    _accepted(recorder, attempt)
    before = recorder.path_for(attempt).read_bytes()

    with pytest.raises(TypeError):
        recorder.record_provider_state(attempt, marker)
    for name in dir(ProgressRecorder):
        if name.startswith("_") or not callable(getattr(recorder, name)):
            continue
        assert "provider" not in name or name == "record_provider_state"
        assert "status" not in inspect.signature(getattr(recorder, name)).parameters

    assert recorder.path_for(attempt).read_bytes() == before
    assert recorder.load(attempt).provider is None


def _heartbeat(*started: int, attempts: tuple[tuple[int, str, str], ...] = ()) -> Heartbeat:
    return Heartbeat(started, tuple(UploadAttempt(at, target, outcome) for at, target, outcome in attempts))


def test_start_class_matrix(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path)
    cases: dict[str, Attempt] = {name: _claude_attempt(n) for n, name in enumerate(
        ["heartbeat-then-nothing", "failed-first-upload", "no-evidence", "provider-not-started",
         "not-started-but-heartbeat", "provider-running-no-evidence", "checkpoint"], start=1)}
    for attempt in cases.values():
        _accepted(recorder, attempt)

    recorder.record_heartbeat(cases["heartbeat-then-nothing"], _heartbeat(110))
    recorder.record_heartbeat(cases["failed-first-upload"], _heartbeat(attempts=((112, "checkout-start", "denied"),)))
    recorder.record_provider_state(cases["provider-not-started"], qa_lane_progress.ProviderState("not-started", 120.0))
    recorder.record_provider_state(
        cases["not-started-but-heartbeat"], qa_lane_progress.ProviderState("not-started", 120.0))
    recorder.record_heartbeat(cases["not-started-but-heartbeat"], _heartbeat(110))
    recorder.record_provider_state(
        cases["provider-running-no-evidence"], qa_lane_progress.ProviderState("running", 120.0))
    before_heartbeat = recorder.record(cases["checkpoint"], Milestone.CHECKPOINT, 130.0)
    after_heartbeat = recorder.record_heartbeat(
        cases["checkpoint"], _heartbeat(110, attempts=((129, "checkpoint", "ok"),)))

    classes = {name: qa_lane_progress.start_class(recorder.load(attempt)) for name, attempt in cases.items()}

    assert classes == {
        "heartbeat-then-nothing": "started-then-stalled",
        "failed-first-upload": "started-then-stalled",
        "no-evidence": "start-unconfirmed",
        "provider-not-started": "never-started",
        "not-started-but-heartbeat": "started-then-stalled",
        "provider-running-no-evidence": "start-unconfirmed",
        "checkpoint": "started",
    }
    assert diagnose(after_heartbeat) == diagnose(before_heartbeat)
    assert diagnose(after_heartbeat).stage == "checkpoint-without-bundle"
    assert diagnose(recorder.load(cases["heartbeat-then-nothing"])) == diagnose(
        recorder.load(cases["no-evidence"]))
    assert qa_lane_progress.start_class(LaneProgress(attempt=_claude_attempt())) == "start-unconfirmed"


def test_heartbeat_facts_are_bounded(tmp_path: Path) -> None:
    attempt = _claude_attempt()
    recorder = ProgressRecorder(tmp_path)
    _accepted(recorder, attempt)
    targets = qa_lane_progress.UPLOAD_TARGETS
    for round_ in range(20):
        base = 200 + round_ * 100
        entries = tuple((base + i, targets[i % len(targets)], "server") for i in range(15))
        recorder.record_heartbeat(attempt, _heartbeat(base, attempts=entries))

    loaded = ProgressRecorder(tmp_path).load(attempt)
    raw = json.loads(recorder.path_for(attempt).read_text())

    assert set(loaded.uploads) == set(targets)
    assert len(raw["uploads"]) == len(targets)
    assert loaded.heartbeat_at == 200 + 19 * 100 + 14
    assert loaded.uploads["checkout-start"] == qa_lane_progress.Upload(2110.0, "server")
    assert len(recorder.path_for(attempt).read_bytes()) < 2048


def test_heartbeat_keeps_the_latest_attempt_per_target_and_never_regresses(tmp_path: Path) -> None:
    attempt = _claude_attempt()
    recorder = ProgressRecorder(tmp_path)
    recorder.record_heartbeat(attempt, _heartbeat(110, attempts=((120, "boot", "network"),)))
    recorder.record_heartbeat(attempt, _heartbeat(105, attempts=((115, "boot", "ok"),)))

    loaded = recorder.load(attempt)

    assert loaded.heartbeat_at == 120.0
    assert loaded.uploads == {"boot": qa_lane_progress.Upload(120.0, "network")}


def _wire(*lines: str) -> Heartbeat:
    data = "\n".join(["qa-heartbeat 1 run-1 1 1", *lines]).encode("ascii") + b"\n"
    heartbeat = parse_heartbeat(data, run_id="run-1", lane=1, attempt=1)
    assert heartbeat is not None
    return heartbeat


@pytest.mark.parametrize("target", ["result", "bundle"])
@pytest.mark.parametrize("first,last", [("server", "ok"), ("server", "denied"), ("ok", "server"), ("denied", "server")])
def test_same_second_retry_keeps_the_last_upload_outcome_after_reload(
    tmp_path: Path, target: str, first: str, last: str,
) -> None:
    attempt = _claude_attempt()
    ProgressRecorder(tmp_path).record_heartbeat(
        attempt, _wire("100 started", f"120 {target} {first}", f"120 {target} {last}"))

    assert ProgressRecorder(tmp_path).load(attempt).uploads == {target: qa_lane_progress.Upload(120.0, last)}


def test_greatest_time_per_target_wins_and_replays_never_reverse_it(tmp_path: Path) -> None:
    attempt, sibling = _claude_attempt(1), _claude_attempt(2)
    recorder = ProgressRecorder(tmp_path)
    _accepted(recorder, sibling)
    sibling_before = recorder.path_for(sibling).read_bytes()
    lines = ("130 result server", "125 bundle ok", "120 result ok", "130 bundle denied", "125 bundle server",
             "130 result ok")
    expected = {"result": qa_lane_progress.Upload(130.0, "ok"), "bundle": qa_lane_progress.Upload(130.0, "denied")}

    recorder.record_heartbeat(attempt, _wire(*lines))
    stored = recorder.path_for(attempt).read_bytes()
    assert ProgressRecorder(tmp_path).load(attempt).uploads == expected

    recorder.record_heartbeat(attempt, _wire(*lines))
    recorder.record_heartbeat(attempt, _wire(*lines[:1]))
    recorder.record_heartbeat(attempt, _wire("130 bundle ok"))
    recorder.record_heartbeat(attempt, _wire("130 result server", "130 bundle server"))

    assert recorder.path_for(attempt).read_bytes() == stored
    assert ProgressRecorder(tmp_path).load(attempt).uploads == expected
    assert recorder.path_for(sibling).read_bytes() == sibling_before
    assert dict(ProgressRecorder(tmp_path).load(sibling).uploads) == {}


def test_upload_order_changes_only_the_stored_outcome(tmp_path: Path) -> None:
    records: list[dict[str, Any]] = []
    loaded: list[LaneProgress] = []
    for n, (first, last) in enumerate([("server", "ok"), ("ok", "server")], start=1):
        attempt = _claude_attempt(n)
        recorder = ProgressRecorder(tmp_path)
        _accepted(recorder, attempt)
        recorder.record_heartbeat(attempt, _heartbeat(110, attempts=((120, "result", first), (120, "result", last))))
        records.append(json.loads(recorder.path_for(attempt).read_text()))
        loaded.append(ProgressRecorder(tmp_path).load(attempt))

    for record in records:
        record.pop("attempt")
    assert records[0]["uploads"] == {"result": {"at": 120.0, "outcome": "ok"}}
    assert records[1]["uploads"] == {"result": {"at": 120.0, "outcome": "server"}}
    assert {**records[0], "uploads": None} == {**records[1], "uploads": None}
    assert set(records[0]) == set(records[1]) <= SERIALIZED_KEYS | qa_lane_progress.START_KEYS
    assert loaded[0].heartbeat_at == loaded[1].heartbeat_at == 120.0
    assert diagnose(loaded[0]) == diagnose(loaded[1])
    assert qa_lane_progress.start_class(loaded[0]) == qa_lane_progress.start_class(loaded[1]) == "started-then-stalled"


def test_heartbeat_facts_reload_from_a_new_recorder_and_stay_in_their_attempt(tmp_path: Path) -> None:
    first, second = _claude_attempt(1), _claude_attempt(2)
    recorder_a = ProgressRecorder(tmp_path)
    _accepted(recorder_a, first)
    _accepted(recorder_a, second)
    second_before = recorder_a.path_for(second).read_bytes()
    recorder_a.record_heartbeat(first, _heartbeat(110, attempts=((112, "boot", "expired"),)))
    recorder_a.record_provider_state(first, qa_lane_progress.ProviderState("running", 115.0))

    recorder_b = ProgressRecorder(tmp_path)
    reloaded = recorder_b.load(first)

    assert reloaded.heartbeat_at == 112.0
    assert reloaded.uploads == {"boot": qa_lane_progress.Upload(112.0, "expired")}
    assert reloaded.provider == qa_lane_progress.ProviderState("running", 115.0)
    assert recorder_b.path_for(second).read_bytes() == second_before
    untouched = recorder_b.load(second)
    assert (untouched.heartbeat_at, dict(untouched.uploads), untouched.provider) == (None, {}, None)
    assert qa_lane_progress.start_class(untouched) == "start-unconfirmed"
    assert qa_lane_progress.start_class(reloaded) == "started-then-stalled"

    same = recorder_b.record_heartbeat(first, _heartbeat(110, attempts=((112, "boot", "expired"),)))
    assert same == reloaded
    assert recorder_b.record_heartbeat(first, _heartbeat(), started_at=100.0, agent_id="a") == reloaded


def test_progress_files_without_the_new_keys_still_load(tmp_path: Path) -> None:
    attempt = _claude_attempt()
    recorder = ProgressRecorder(tmp_path)
    saved = recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 100.0, launch_called_at=90.0)
    raw = json.loads(recorder.path_for(attempt).read_text())
    assert not {"heartbeat_at", "uploads", "provider_state", "provider_state_at"} & set(raw)

    loaded = ProgressRecorder(tmp_path).load(attempt)

    assert loaded == saved
    assert (loaded.heartbeat_at, dict(loaded.uploads), loaded.provider) == (None, {}, None)
    assert qa_lane_progress.start_class(loaded) == "start-unconfirmed"


def test_offline_diagnosis_reads_a_progress_file_with_the_new_keys(tmp_path: Path) -> None:
    attempt = _claude_attempt()
    recorder = ProgressRecorder(tmp_path)
    _accepted(recorder, attempt)
    recorder.record_heartbeat(attempt, _heartbeat(110, attempts=((112, "boot", "denied"),)))
    recorder.record_provider_state(attempt, qa_lane_progress.ProviderState("queued", 105.0))
    raw = json.loads(recorder.path_for(attempt).read_text())

    assert parse_observer_field(raw) == ("available", None)
    for key, bad in (("uploads", {"boot": {"at": 1.0, "outcome": "https://x"}}), ("heartbeat_at", "soon")):
        recorder.path_for(attempt).write_text(json.dumps({**raw, key: bad}))
        loaded = ProgressRecorder(tmp_path).load(attempt)
        assert loaded.reached is Milestone.RUNNER_ACCEPTED
        assert "https://x" not in repr(loaded)


_HEARTBEAT_READS = get_args(qa_lane_progress.HeartbeatRead)


def _heartbeat_file(root: Path, attempt: Attempt) -> Path:
    return root / "heartbeat" / f"{attempt.lane_id}-{attempt.attempt}.json"


def test_heartbeat_offer_is_unknown_when_missing_or_invalid_and_reads_never_set_it(tmp_path: Path) -> None:
    attempt = _attempt()
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)

    fresh = recorder.load_heartbeat(attempt)
    assert fresh == qa_lane_progress.HeartbeatRecord(attempt)
    assert (fresh.offer, qa_lane_progress.heartbeat_channel(fresh), dict(fresh.counts)) == ("unknown", "no-read", {})
    assert not _heartbeat_file(tmp_path, attempt).exists() and logs == []

    for offer in get_args(qa_lane_progress.HeartbeatOffer):
        recorder.record_heartbeat_offer(attempt, offer)
        assert ProgressRecorder(tmp_path).load_heartbeat(attempt).offer == offer
    assert recorder.heartbeat_path(attempt) == tmp_path / "heartbeat" / "lane-1-1.json"
    assert _heartbeat_file(tmp_path, attempt).is_file()

    recorder.record_heartbeat_offer(attempt, "requested")
    stored = _heartbeat_file(tmp_path, attempt).read_bytes()
    with pytest.raises(ValueError):
        recorder.record_heartbeat_offer(attempt, "delivered")
    assert _heartbeat_file(tmp_path, attempt).read_bytes() == stored

    for now, outcome in enumerate(_HEARTBEAT_READS, start=40):
        assert recorder.record_heartbeat_read(attempt, float(now), outcome).offer == "requested"
    assert ProgressRecorder(tmp_path).load_heartbeat(attempt).offer == "requested"

    unoffered = _attempt(attempt=2)
    for now, outcome in enumerate(_HEARTBEAT_READS, start=40):
        assert recorder.record_heartbeat_read(unoffered, float(now), outcome).offer == "unknown"

    before = recorder.load_heartbeat(attempt)
    rerecorded = recorder.record_heartbeat_offer(attempt, "omitted:brief-size")
    assert rerecorded == dataclasses.replace(before, offer="omitted:brief-size")

    path = _heartbeat_file(tmp_path, attempt)
    bogus = json.loads(path.read_text(encoding="utf-8"))
    bogus["offer"] = "bogus"
    for garbled in ("{not json", json.dumps(bogus)):
        path.write_text(garbled, encoding="utf-8")
        logs.clear()
        loaded = recorder.load_heartbeat(attempt)
        assert loaded == qa_lane_progress.HeartbeatRecord(attempt)
        assert logs == ["qa progress: ignoring invalid heartbeat record for lane-1 attempt 1"]


@pytest.mark.parametrize("outcome", _HEARTBEAT_READS)
def test_fold_heartbeat_read_classifies_each_outcome(tmp_path: Path, outcome: str) -> None:
    attempt = _attempt()
    fresh = qa_lane_progress.HeartbeatRecord(attempt)
    channels = {qa_lane_progress.heartbeat_channel(fresh)}
    for each in _HEARTBEAT_READS:
        channels.add(qa_lane_progress.heartbeat_channel(qa_lane_progress.fold_heartbeat_read(fresh, 40.0, each)))
    assert channels == set(get_args(qa_lane_progress.HeartbeatChannel)) and len(channels) == 5

    folded = qa_lane_progress.fold_heartbeat_read(fresh, 40.0, outcome)
    assert qa_lane_progress.heartbeat_channel(folded) == outcome
    assert dict(folded.counts) == {outcome: 1}
    if outcome == "valid":
        assert (folded.first_seen_at, folded.first_miss_at) == (40.0, None)
    else:
        assert (folded.first_seen_at, folded.first_miss_at) == (None, 40.0)
        assert "valid" not in folded.counts

    recorder = ProgressRecorder(tmp_path)
    recorder.record(attempt, Milestone.CHECKOUT_DONE, 34.0)
    recorder.fold_observation(attempt, 35.0, qa_lane_progress.ReadTally())
    before = (
        recorder.path_for(attempt).read_bytes(),
        recorder.observation_path(attempt).read_bytes(),
        recorder.load(attempt),
        recorder.load_observation(attempt),
    )
    assert recorder.record_heartbeat_read(attempt, 40.0, outcome) == folded
    after = (
        recorder.path_for(attempt).read_bytes(),
        recorder.observation_path(attempt).read_bytes(),
        recorder.load(attempt),
        recorder.load_observation(attempt),
    )
    assert after == before

    with pytest.raises(ValueError):
        qa_lane_progress.fold_heartbeat_read(fresh, 40.0, "timeout")


def test_heartbeat_record_reloads_per_attempt_from_a_new_recorder(tmp_path: Path) -> None:
    attempt = _attempt()
    record = ProgressRecorder(tmp_path).record_heartbeat_read(attempt, 34.0, "absent")
    assert (record.first_miss_at, record.first_seen_at) == (34.0, None)
    record = ProgressRecorder(tmp_path).record_heartbeat_read(attempt, 140.0, "valid")
    assert (record.first_miss_at, record.first_seen_at) == (34.0, 140.0)
    record = ProgressRecorder(tmp_path).record_heartbeat_read(attempt, 170.0, "valid")
    assert (record.first_seen_at, record.counts["valid"]) == (140.0, 2)
    record = ProgressRecorder(tmp_path).record_heartbeat_read(attempt, 200.0, "read-failed")
    assert qa_lane_progress.heartbeat_channel(record) == "read-failed"
    assert (record.first_seen_at, record.first_miss_at, record.counts["valid"]) == (140.0, 34.0, 2)
    assert ProgressRecorder(tmp_path).load_heartbeat(attempt) == record

    first_bytes = _heartbeat_file(tmp_path, attempt).read_bytes()
    for other in (_attempt(attempt=2), _attempt(lane_id="lane-2")):
        isolated = ProgressRecorder(tmp_path).record_heartbeat_read(other, 50.0, "absent")
        assert (isolated.offer, dict(isolated.counts), isolated.first_seen_at) == ("unknown", {"absent": 1}, None)
        assert _heartbeat_file(tmp_path, other).is_file()
        assert ProgressRecorder(tmp_path).load_heartbeat(other) == isolated
    assert _heartbeat_file(tmp_path, attempt).read_bytes() == first_bytes
    assert ProgressRecorder(tmp_path).load_heartbeat(attempt) == record


_HEARTBEAT_CANARY = "Traceback /home/secret/token=abc"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw.__setitem__("error", _HEARTBEAT_CANARY),
        lambda raw: raw["counts"].__setitem__(_HEARTBEAT_CANARY, 1),
        lambda raw: raw["last_read"].__setitem__("error", _HEARTBEAT_CANARY),
        lambda raw: raw.__setitem__("offer", _HEARTBEAT_CANARY),
        lambda raw: raw["last_read"].__setitem__("outcome", _HEARTBEAT_CANARY),
        lambda raw: raw["counts"].__setitem__("valid", qa_lane_progress.COUNT_CAP + 1),
        lambda raw: raw["counts"].__setitem__("absent", -1),
        lambda raw: raw["counts"].__setitem__("absent", True),
        lambda raw: raw.__setitem__("first_seen_at", float("nan")),
        lambda raw: raw.__setitem__("first_seen_at", float("inf")),
        lambda raw: raw.__setitem__("first_seen_at", _HEARTBEAT_CANARY),
        lambda raw: raw.__setitem__("schema", True),
        lambda raw: raw.__setitem__("schema", 2),
        lambda raw: raw.__setitem__("run_id", "run-2"),
        lambda raw: raw.__setitem__("runner", "claude-cloud"),
        lambda raw: raw.__setitem__("attempt", 2),
        lambda raw: raw.__setitem__("counts", [_HEARTBEAT_CANARY]),
        lambda raw: raw.__setitem__("first_seen_at", None),
        lambda raw: raw.__setitem__("last_read", None),
        lambda raw: raw.pop("first_miss_at"),
    ],
)
def test_heartbeat_record_rejects_unknown_keys_values_and_overflow(tmp_path: Path, mutate: Any) -> None:
    attempt = _attempt()
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    before = (load_progress(tmp_path), readiness._count_unavailable_progress(tmp_path))
    recorder.record_heartbeat_offer(attempt, "requested")
    recorder.record_heartbeat_read(attempt, 34.0, "absent")
    saved = recorder.record_heartbeat_read(attempt, 140.0, "valid")
    assert (load_progress(tmp_path), readiness._count_unavailable_progress(tmp_path)) == before

    path = _heartbeat_file(tmp_path, attempt)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored) == qa_lane_progress.HEARTBEAT_KEYS
    assert set(stored["last_read"]) == qa_lane_progress.HEARTBEAT_LAST_READ_KEYS
    assert set(stored["counts"]) <= qa_lane_progress.HEARTBEAT_COUNT_KEYS
    enums = set(get_args(qa_lane_progress.HeartbeatOffer)) | set(_HEARTBEAT_READS)
    leaves = dict(stored)
    assert {leaves.pop(key) for key in ("lane_id", "run_id", "runner")} == {"lane-1", "run-1", "cursor-cloud"}
    for leaf in _leaves(leaves):
        assert leaf is None or (isinstance(leaf, (int, float)) and not isinstance(leaf, bool)) or leaf in enums, leaf
    assert ProgressRecorder(tmp_path).load_heartbeat(attempt) == saved and logs == []

    mutate(stored)
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert recorder.load_heartbeat(attempt) == qa_lane_progress.HeartbeatRecord(attempt)
    assert logs == ["qa progress: ignoring invalid heartbeat record for lane-1 attempt 1"]
    assert not any(_HEARTBEAT_CANARY in line for line in logs)


def test_heartbeat_counts_saturate_and_reload(tmp_path: Path) -> None:
    attempt = _attempt()
    record = qa_lane_progress.HeartbeatRecord(attempt)
    for now in range(qa_lane_progress.COUNT_CAP + 5):
        record = qa_lane_progress.fold_heartbeat_read(record, float(now), "valid")
    assert (record.counts["valid"], record.first_seen_at) == (qa_lane_progress.COUNT_CAP, 0.0)
    recorder = ProgressRecorder(tmp_path)
    recorder._write(recorder.heartbeat_path(attempt), qa_lane_progress._serialize_heartbeat(record))
    assert ProgressRecorder(tmp_path).load_heartbeat(attempt) == record


_A = "a" * 12
_B = "b" * 12


def _build_file(root: Path, attempt: Attempt) -> Path:
    return root / "build" / f"{attempt.lane_id}-{attempt.attempt}.json"


def test_attribute_build_roles(tmp_path: Path) -> None:
    attempt = _attempt()
    other = _attempt(attempt=2)
    rule = qa_lane_progress.attribute_build
    BuildAttribution = qa_lane_progress.BuildAttribution
    launched = BuildAttribution(attempt, launched_by=_A)
    for prior, kept in ((None, "unknown"), (launched, _A), (BuildAttribution(other, launched_by=_A), "unknown")):
        assert rule(prior, attempt, _B, "launch") == BuildAttribution(attempt, launched_by=_B)
        assert rule(prior, attempt, _B, "adopt") == BuildAttribution(attempt, launched_by=kept)
        assert rule(prior, attempt, _B, "observe") == BuildAttribution(attempt, launched_by=kept, observed_by=_B)
        assert rule(prior, attempt, _B, "close") == BuildAttribution(
            attempt, launched_by=kept, observed_by=_B, closed_by=_B)
    for missing in (None, "A" * 12):
        assert rule(None, attempt, missing, "launch").launched_by == "unknown"
        assert rule(launched, attempt, missing, "close") == BuildAttribution(
            attempt, launched_by=_A, observed_by="unknown", closed_by="unknown")
    with pytest.raises(ValueError):
        rule(None, attempt, _A, "relaunch")  # type: ignore[arg-type]

    ProgressRecorder(tmp_path).attribute_build(attempt, _A, "launch")
    ProgressRecorder(tmp_path).attribute_build(attempt, _A, "observe")
    assert ProgressRecorder(tmp_path).load_build(attempt) == BuildAttribution(attempt, launched_by=_A, observed_by=_A)
    ProgressRecorder(tmp_path).attribute_build(attempt, _B, "observe")
    assert ProgressRecorder(tmp_path).load_build(attempt).launched_by == _A
    ProgressRecorder(tmp_path).attribute_build(attempt, _B, "close")
    assert ProgressRecorder(tmp_path).load_build(attempt) == BuildAttribution(
        attempt, launched_by=_A, observed_by=_B, closed_by=_B)

    first_bytes = _build_file(tmp_path, attempt).read_bytes()
    ProgressRecorder(tmp_path).attribute_build(other, _B, "launch")
    ProgressRecorder(tmp_path).attribute_build(_attempt(lane_id="lane-2"), _B, "launch")
    assert _build_file(tmp_path, attempt).read_bytes() == first_bytes
    assert ProgressRecorder(tmp_path).load_build(other).launched_by == _B

    legacy = tmp_path / "legacy"
    ProgressRecorder(legacy).attribute_build(attempt, _B, "adopt")
    assert ProgressRecorder(legacy).attribute_build(attempt, _B, "close") == BuildAttribution(
        attempt, launched_by="unknown", observed_by=_B, closed_by=_B)


@pytest.mark.parametrize(
    "value",
    [None, "", "unknown", "a" * 11, "a" * 13, "a" * 40, "A" * 12, "g" * 12, "a" * 12 + "\n",
     123456789012, b"a" * 12, "user@acct", "qa-worker-7.internal"],
)
def test_factory_revision_rejects_malformed(value: object) -> None:
    assert qa_lane_progress.factory_revision(value) == "unknown"
    assert qa_lane_progress.factory_revision("0123456789ab") == "0123456789ab"


_HEX_HOST = "0a1b2c3d4e5f"


def _host_data(stored: dict[str, object]) -> list[str]:
    values = [str(value) for value in stored.values()]
    return [private for private in (socket.gethostname(), getpass.getuser(), str(Path.home()))
            if any(private in value for value in values)]


def test_build_record_allowlist_and_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: _HEX_HOST)
    monkeypatch.setattr(getpass, "getuser", lambda: "qa-synthetic-user")
    monkeypatch.setattr(Path, "home", lambda: Path("/home/qa-synthetic-user"))
    attempt = _attempt(lane_id=uuid4().hex, run_id=uuid4().hex)
    recorder = ProgressRecorder(tmp_path)
    before = (load_progress(tmp_path), readiness._count_unavailable_progress(tmp_path))
    recorder.attribute_build(attempt, _A, "launch")
    recorder.attribute_build(attempt, _B, "observe")
    recorder.attribute_build(attempt, _B, "close")
    assert (load_progress(tmp_path), readiness._count_unavailable_progress(tmp_path)) == before

    path = _build_file(tmp_path, attempt)
    text = path.read_text(encoding="utf-8")
    stored = json.loads(text)
    assert set(stored) == qa_lane_progress.BUILD_KEYS
    assert stored["schema"] == 1
    for key in ("launched_by", "observed_by", "closed_by"):
        assert stored[key] is None or stored[key] == "unknown" or re.fullmatch(r"[0-9a-f]{12}", stored[key])
    assert len(text.encode("utf-8")) <= qa_lane_progress.BUILD_MAX_BYTES
    assert _host_data(stored) == []

    leaked = ProgressRecorder(tmp_path / "leak")
    leaked.attribute_build(attempt, socket.gethostname(), "launch")
    assert leaked.load_build(attempt).launched_by == _HEX_HOST
    assert _host_data(json.loads(_build_file(tmp_path / "leak", attempt).read_text(encoding="utf-8"))) == [_HEX_HOST]

    oversized = _attempt(lane_id="lane-big", run_id="r" * qa_lane_progress.BUILD_MAX_BYTES)
    with pytest.raises(ValueError):
        recorder.attribute_build(oversized, _A, "launch")
    assert not _build_file(tmp_path, oversized).exists()
    assert sorted(p.name for p in (tmp_path / "build").iterdir()) == [path.name]


_BUILD_CANARY = "Traceback /home/secret/token=abc"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda text: text[:-3],
        lambda text: json.dumps({**json.loads(text), "host": _BUILD_CANARY}),
        lambda text: json.dumps({k: v for k, v in json.loads(text).items() if k != "closed_by"}),
        lambda text: json.dumps({**json.loads(text), "schema": True}),
        lambda text: json.dumps({**json.loads(text), "schema": 2}),
        lambda text: json.dumps({**json.loads(text), "run_id": "run-2"}),
        lambda text: json.dumps({**json.loads(text), "runner": "claude-cloud"}),
        lambda text: json.dumps({**json.loads(text), "attempt": 2}),
        lambda text: json.dumps({**json.loads(text), "launched_by": "A" * 12}),
        lambda text: json.dumps({**json.loads(text), "launched_by": _BUILD_CANARY}),
        lambda text: json.dumps({**json.loads(text), "launched_by": None}),
        lambda text: text + " " * qa_lane_progress.BUILD_MAX_BYTES,
    ],
)
def test_build_record_invalid_reads_absent(tmp_path: Path, mutate: Any) -> None:
    attempt = _attempt()
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    recorder.attribute_build(attempt, _A, "launch")
    path = _build_file(tmp_path, attempt)
    path.write_text(mutate(path.read_text(encoding="utf-8")), encoding="utf-8")

    assert recorder.load_build(attempt) is None
    assert recorder.attribute_build(attempt, _B, "adopt").launched_by == "unknown"
    assert set(logs) == {"qa progress: ignoring invalid build record for lane-1 attempt 1"}
    assert not any(_BUILD_CANARY in line for line in logs)


def _raw(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_startup_offer_reloads_per_attempt(tmp_path: Path) -> None:
    offers = qa_lane_progress.STARTUP_OFFERS
    assert set(offers) == {"requested", "omitted:argument-cap", "not-offered", "unknown"}
    for offer in offers:
        attempt = _attempt(lane_id=f"offer-{offers.index(offer)}")
        recorder = ProgressRecorder(tmp_path)
        recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 10.0)
        saved = recorder.record_startup_offer(attempt, offer)
        assert saved.startup_offer == offer
        reloaded = ProgressRecorder(tmp_path).load(attempt)
        assert reloaded == saved and reloaded.reached is Milestone.RUNNER_ACCEPTED
        raw = _raw(recorder.path_for(attempt))
        assert raw.get("startup_offer", "unknown") == offer
        assert parse_observer_field(raw) == ("available", None)
        assert ProgressRecorder(tmp_path).load(_attempt(lane_id=attempt.lane_id, attempt=2)).startup_offer == "unknown"

    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    recorder.record_startup_offer(attempt, "omitted:argument-cap")
    assert recorder.record_startup_offer(attempt, "unknown").startup_offer == "omitted:argument-cap"
    assert ProgressRecorder(tmp_path).load(attempt).startup_offer == "omitted:argument-cap"
    with pytest.raises(ValueError):
        recorder.record_startup_offer(attempt, "omitted:brief-size")
    with pytest.raises(ValueError):
        LaneProgress(attempt=attempt, startup_offer="bogus")

    recorder.record(attempt, Milestone.BOOT_STARTED, 20.0)
    path = recorder.path_for(attempt)
    stored = _raw(path)
    for value in (None, "bogus", 7, ["requested"], "missing"):
        mutated = dict(stored)
        if value == "missing":
            del mutated["startup_offer"]
        else:
            mutated["startup_offer"] = value
        path.write_text(json.dumps(mutated), encoding="utf-8")
        loaded = ProgressRecorder(tmp_path).load(attempt)
        assert loaded.startup_offer == "unknown", value
        assert loaded.reached is Milestone.BOOT_STARTED and set(loaded.observed) == {Milestone.BOOT_STARTED}


def _progress(*, offer: str = "unknown", observed: dict[Milestone, float] | None = None) -> LaneProgress:
    observed = observed or {Milestone.RUNNER_ACCEPTED: 10.0}
    return LaneProgress(
        attempt=_attempt(), reached=max(observed), observed=observed, startup_offer=offer,
    )


def _folded(
    *reads: object, final: str | None = None, attempt: Attempt | None = None,
) -> qa_lane_progress.ObservationRecord:
    record = _fresh_observation(attempt)
    for index, read in enumerate(reads):
        record = qa_lane_progress.fold_read(record, 60.0 + index, read)
    return record if final is None else qa_lane_progress.with_final(record, 120.0, final)


def test_startup_evidence_distinguishes_absence() -> None:
    evidence = qa_lane_progress.startup_evidence
    absent = {
        "listed-empty": (_progress(), _folded(_HEALTHY["listed-empty"])),
        "listed-empty final": (_progress(), _folded(_HEALTHY["listed-empty"], final="no-new-receipt")),
        "offer omitted": (_progress(offer="omitted:argument-cap"), _folded(_HEALTHY["listed-empty"])),
        "not offered": (_progress(offer="not-offered"), None),
        "rejected receipt": (_progress(), _folded(_HEALTHY["rejected"])),
        "rejected then empty final": (
            _progress(), _folded(_HEALTHY["rejected"], _HEALTHY["listed-empty"], final="no-new-receipt"),
        ),
        "rejected final": (_progress(), _folded(final="rejected")),
        "unfinished final": (_progress(), _folded(_HEALTHY["listed-empty"], final="unfinished")),
        "list failed": (_progress(), _folded(_FAILURES["list-failed"])),
        "fetch failed": (_progress(), _folded(_FAILURES["fetch-failed"])),
        "fetch failed final": (_progress(), _folded(_HEALTHY["listed-empty"], final="fetch-failed")),
        "failed then missed": (
            _progress(), _folded(_FAILURES["list-failed"], _HEALTHY["listed-empty"], _FAILURES["poll-missed"]),
        ),
        "no observation": (_progress(), None),
        "foreign attempt": (_progress(), _folded(_HEALTHY["listed-empty"], attempt=_attempt(attempt=2))),
    }
    got = {name: evidence(progress, observation) for name, (progress, observation) in absent.items()}
    assert got == {
        "listed-empty": "read-empty",
        "listed-empty final": "read-empty",
        "offer omitted": "omitted",
        "not offered": "not-offered",
        "rejected receipt": "rejected",
        "rejected then empty final": "rejected",
        "rejected final": "rejected",
        "unfinished final": "interrupted",
        "list failed": "unreadable",
        "fetch failed": "unreadable",
        "fetch failed final": "unreadable",
        "failed then missed": "read-empty",
        "no observation": "unknown",
        "foreign attempt": "unknown",
    }
    assert set(got.values()) == set(qa_lane_progress.STARTUP_EVIDENCE_CLASSES) - {"confirmed"}
    for progress, _ in absent.values():
        assert qa_lane_progress.start_class(progress) != "never-started"

    for milestone in (Milestone.CHECKOUT_STARTED, Milestone.BOOT_STARTED, Milestone.APP_READY, Milestone.DOCTOR_FAILED):
        confirmed = _progress(offer="omitted:argument-cap", observed={milestone: 30.0})
        assert evidence(confirmed, _folded(final="unfinished")) == "confirmed"
    assert evidence(_progress(observed={Milestone.CHECKPOINT: 40.0}), None) == "unknown"


def test_settle_final_and_heartbeat_reads_never_regress(tmp_path: Path) -> None:
    settle = qa_lane_progress.settle_final
    probe = qa_lane_progress.FinalProbe
    fresh = _folded(_HEALTHY["receipt"])
    confirmed = settle(fresh, 130.0, "new-receipt")
    assert confirmed.final == probe(130.0, "new-receipt")
    later_or_earlier = [
        (120.0, "unfinished"), (140.0, "unfinished"), (140.0, "not-read"),
        (150.0, "no-new-receipt"), (120.0, "rejected"),
    ]
    for at, outcome in later_or_earlier:
        assert settle(confirmed, at, outcome) is confirmed, (at, outcome)
    for pending in ("unfinished", "not-read"):
        waiting = settle(fresh, 130.0, pending)
        assert settle(waiting, 120.0, "new-receipt") is waiting
        assert settle(waiting, 130.0, "new-receipt").final == probe(130.0, "new-receipt")
        assert settle(waiting, 160.0, "receipt-prior-unknown").final == probe(160.0, "receipt-prior-unknown")
    for at, outcome in [(float("nan"), "new-receipt"), (140.0, "crashed")]:
        with pytest.raises(ValueError):
            settle(confirmed, at, outcome)

    attempt = _attempt()
    recorder = ProgressRecorder(tmp_path)
    recorder.fold_observation(attempt, 65.0, _HEALTHY["receipt"])
    first = recorder.record_final(attempt, 130.0, "new-receipt")
    stored = _observation_file(tmp_path, attempt).read_bytes()
    for at, outcome in [(140.0, "unfinished"), (140.0, "not-read"), (100.0, "fetch-failed"), (200.0, "no-new-receipt")]:
        assert recorder.record_final(attempt, at, outcome) == first
    assert _observation_file(tmp_path, attempt).read_bytes() == stored
    assert ProgressRecorder(tmp_path).load_observation(attempt).final == probe(130.0, "new-receipt")

    fold = qa_lane_progress.fold_heartbeat_read
    for earlier in _HEARTBEAT_READS:
        for later in _HEARTBEAT_READS:
            ahead = fold(qa_lane_progress.HeartbeatRecord(attempt), 100.0, earlier)
            delayed = fold(ahead, 50.0, later)
            assert delayed.last_read == ahead.last_read, (earlier, later)
            assert delayed.counts[later] == ahead.counts.get(later, 0) + 1
            assert delayed.first_miss_at == ahead.first_miss_at
            if ahead.first_seen_at is None and later == "valid":
                assert delayed.first_seen_at == 50.0
            else:
                assert delayed.first_seen_at == ahead.first_seen_at
            assert fold(delayed, 150.0, later).last_read == qa_lane_progress.HeartbeatLastRead(150.0, later)

    recorder.record_heartbeat_read(attempt, 100.0, "valid")
    recorder.record_heartbeat_read(attempt, 40.0, "absent")
    reloaded = ProgressRecorder(tmp_path).load_heartbeat(attempt)
    assert reloaded.last_read == qa_lane_progress.HeartbeatLastRead(100.0, "valid")
    assert dict(reloaded.counts) == {"valid": 1, "absent": 1} and reloaded.first_seen_at == 100.0


@pytest.mark.parametrize(
    "damage",
    [
        "missing-timeline",
        "corrupt-timeline",
        "invalid-timeline",
        "foreign-timeline",
        "unreadable-timeline",
        "nested-timeline",
        "corrupt-observation",
        "invalid-observation",
        "foreign-observation",
        "unreadable-observation",
        "nested-observation",
        "corrupt-heartbeat",
        "invalid-heartbeat",
        "foreign-heartbeat",
        "unreadable-heartbeat",
        "nested-heartbeat",
    ],
)
def test_retention_reports_unreadable_records(tmp_path: Path, damage: str) -> None:
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    attempt, sibling = _attempt(), _attempt(attempt=2)
    assert recorder.retention(attempt) == "incomplete"
    for each in (attempt, sibling):
        recorder.record(each, Milestone.RUNNER_ACCEPTED, 10.0)
    assert recorder.retention(attempt) == "complete"
    for each in (attempt, sibling):
        recorder.fold_observation(each, 65.0, _HEALTHY["listed-empty"])
        recorder.record_heartbeat_read(each, 70.0, "valid")
    assert recorder.retention(attempt) == recorder.retention(sibling) == "complete"

    kind, _, name = damage.partition("-")
    path = {
        "timeline": recorder.path_for,
        "observation": recorder.observation_path,
        "heartbeat": recorder.heartbeat_path,
    }[name](attempt)
    sibling_path = path.with_name(path.name.replace("-1.json", "-2.json"))
    if kind == "missing":
        path.unlink()
    elif kind == "corrupt":
        path.write_text(path.read_text(encoding="utf-8")[:-4], encoding="utf-8")
    elif kind == "invalid":
        path.write_text(json.dumps({**_raw(path), "extra": "x"}), encoding="utf-8")
    elif kind == "foreign":
        path.write_bytes(sibling_path.read_bytes())
    elif kind == "nested":
        path.write_text("[" * 100_000, encoding="utf-8")
    else:
        path.unlink()
        path.mkdir()
    assert recorder.retention(attempt) == "incomplete"
    assert recorder.retention(sibling) == "complete"
    assert logs == []


@pytest.mark.parametrize(
    "patch",
    [
        {"startup_offer": "bogus"},
        {"startup_offer": 7},
        {"heartbeat_at": "bad"},
        {"heartbeat_at": 10**400},
        {"uploads": {"artifact": {"at": "x", "outcome": "ok"}}},
        {"uploads": []},
        {"provider_state": "bogus", "provider_state_at": 10.0},
        {"observed": {"RUNNER_ACCEPTED": 10**400}},
        {"lane_id": None},
        {"pool_member": "Z" + "0" * 9 + "." + "0" * 10},
    ],
)
def test_retention_reports_corrupt_timeline_fields(tmp_path: Path, patch: dict[str, Any]) -> None:
    recorder = ProgressRecorder(tmp_path, log=lambda _: None)
    attempt = _attempt()
    recorder.record(attempt, Milestone.RUNNER_ACCEPTED, 10.0)
    recorder.record_startup_offer(attempt, "requested")
    path = recorder.path_for(attempt)
    good = _raw(path)
    assert recorder.retention(attempt) == "complete"
    legacy = {key: value for key, value in good.items() if key != "startup_offer"}
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert recorder.retention(attempt) == "complete"

    path.write_text(json.dumps(good | patch), encoding="utf-8")
    assert recorder.retention(attempt) == "incomplete"


_OBSERVATION_ENUMS = (
    set(get_args(qa_lane_progress.GapCause))
    | set(get_args(qa_lane_progress.HealthyRead))
    | set(get_args(qa_lane_progress.FinalOutcome))
    | {"unknown:not-recorded"}
)
_HEARTBEAT_ENUMS = set(get_args(qa_lane_progress.HeartbeatOffer)) | set(_HEARTBEAT_READS)


def _assert_bounded(stored: dict[str, Any], enums: set[str]) -> None:
    leaves = dict(stored)
    assert {leaves.pop(key) for key in ("lane_id", "run_id", "runner")} == {"lane-1", "run-1", "cursor-cloud"}
    pool_member = leaves.pop("pool_member", None)
    assert pool_member is None or qa_lane_progress.POOL_MEMBER.fullmatch(pool_member)
    for leaf in _leaves(leaves):
        assert (
            leaf is None
            or isinstance(leaf, bool)
            or (isinstance(leaf, (int, float)) and math.isfinite(leaf) and abs(leaf) <= 1e12)
            or leaf in enums
        ), leaf


def test_progress_payload_keys_are_bounded(tmp_path: Path) -> None:
    attempt = _attempt()
    logs: list[str] = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    full = LaneProgress(
        attempt=attempt,
        reached=Milestone.BOOT_STARTED,
        observed={Milestone.RUNNER_ACCEPTED: 10.0, Milestone.BOOT_STARTED: 20.0},
        pool_member="0123456789.abcdef0123",
        stop=StopReply("refused", 30.0),
        launch_failure=qa_lane_progress.LaunchFailureClass.NO_REPLY,
        heartbeat_at=25.0,
        uploads={"checkpoint": qa_lane_progress.Upload(26.0, "ok")},
        provider=qa_lane_progress.ProviderState("running", 27.0),
        startup_offer="omitted:argument-cap",
    )
    progress_path = recorder.save(full)
    stored = _raw(progress_path)
    allowed = SERIALIZED_KEYS | {"pool_member", "launch_failure"} | STOP_KEYS | qa_lane_progress.START_KEYS
    assert set(stored) == allowed
    assert set(stored["observed"]) <= set(qa_lane_progress._MILESTONES_BY_NAME)
    assert set(stored["uploads"]) <= set(UPLOAD_TARGETS)
    assert all(set(item) == {"at", "outcome"} for item in stored["uploads"].values())
    _assert_bounded(stored, (
        set(qa_lane_progress._MILESTONES_BY_NAME)
        | set(qa_lane_progress.STARTUP_OFFERS)
        | set(qa_lane_progress.PROVIDER_STATES)
        | set(STOP_REPLY_CLASSES)
        | set(qa_lane_progress.LAUNCH_FAILURE_PHASE)
        | set(UPLOAD_OUTCOMES)
        | {"available", "unavailable"}
    ))
    assert parse_observer_field(stored) == ("available", None)
    assert ProgressRecorder(tmp_path).load(attempt) == full

    recorder.fold_observation(attempt, 60.0, _FAILURES["fetch-failed"])
    recorder.fold_observation(attempt, 65.0, _HEALTHY["rejected"])
    recorder.record_final(attempt, 130.0, "no-new-receipt")
    observation = _raw(recorder.observation_path(attempt))
    assert set(observation) == qa_lane_progress.OBSERVATION_KEYS | {"final"}
    assert all(set(gap) == qa_lane_progress.OBSERVATION_GAP_KEYS for gap in observation["gaps"])
    assert set(observation["counts"]) <= qa_lane_progress.OBSERVATION_COUNT_KEYS
    assert set(observation["final"]) == qa_lane_progress.OBSERVATION_FINAL_KEYS
    _assert_bounded(observation, _OBSERVATION_ENUMS)

    recorder.record_heartbeat_offer(attempt, "requested")
    recorder.record_heartbeat_read(attempt, 70.0, "absent")
    heartbeat = _raw(recorder.heartbeat_path(attempt))
    assert set(heartbeat) == qa_lane_progress.HEARTBEAT_KEYS
    assert set(heartbeat["counts"]) <= qa_lane_progress.HEARTBEAT_COUNT_KEYS
    assert set(heartbeat["last_read"]) == qa_lane_progress.HEARTBEAT_LAST_READ_KEYS
    _assert_bounded(heartbeat, _HEARTBEAT_ENUMS)
    assert logs == []

    for path in (progress_path, recorder.observation_path(attempt), recorder.heartbeat_path(attempt)):
        path.write_text(json.dumps({**_raw(path), "host": "leak"}), encoding="utf-8")
    assert parse_observer_field(_raw(progress_path))[1] == "payload keys do not match allowlist"
    reader = ProgressRecorder(tmp_path, log=logs.append)
    assert reader.load(attempt) == LaneProgress(attempt=attempt)
    assert reader._read_observation(attempt) is None
    assert reader.load_heartbeat(attempt) == qa_lane_progress.HeartbeatRecord(attempt)
    assert reader.retention(attempt) == "incomplete"
    assert not any("leak" in line for line in logs)
