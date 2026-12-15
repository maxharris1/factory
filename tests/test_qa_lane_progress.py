from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from lib import telemetry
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
from lib.qa_runners import Lane, Launched, LaunchFailed, RunnerOutage, UsageLimit
from lib.qa_storage import BUNDLE_NAME, RESULT_NAME, VERDICT_NAME, StorageError, lane_prefix
from tests.qa_support import REPO
from tests.test_qa_cloud import Activity, Lab, replay_root
from tests.test_qa_cloud_checkpoints import note, png

__all__ = ["replay_root"]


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
    if final:
        lab.run.now[0] += 300
    seen = lab.run.now[0]
    lab.tick()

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
