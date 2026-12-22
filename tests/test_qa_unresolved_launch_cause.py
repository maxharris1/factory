from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from lib import qa_cloud
from lib.qa_cloud import BACKOFF_SECONDS
from lib.qa_lane_diagnosis import (
    build_diagnosis, load_observations_from_db, load_progress, render_text, report_to_dict,
)
from lib.qa_lane_progress import (
    LEGACY_SERIALIZED_KEYS, SERIALIZED_KEYS, Attempt, LaunchFailureClass, Milestone, ProgressRecorder,
    UnresolvedCause, parse_observer_field,
)
from lib.qa_runners import Lane, Launched, RunnerOutage, submission_uncertain, uncertain_submission
from lib.qa_runners import claude_cloud
from lib.remote import Exchanged
from tests.qa_support import REPO
from tests.test_qa_claude_launch_uncertain import (
    CALLED_AT, CLAUDE, CURSOR, DROPPED, LANES, UNREACHABLE, UNRESOLVED, _RealClaude, _acceptances, _crash_on,
    _git_timeout, _killed, _timed_out, _worker_lock_unusable,
)
from tests.test_qa_cloud import (
    PRIVATE, Lab, _assert_never_claims_stopped, _assert_no_private_detail, _assignment_events, _Crash,
)

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

SSH_TIMED_OUT = Exchanged(-9, b"", "", timed_out=True)
MISLEADING = f"claude --cloud launch timed out; Connection closed; previous launch submission is unresolved {PRIVATE}"


def _records(lab: Lab) -> list[dict]:
    return load_progress(lab.run.queue.path.parent / "qa-progress")


def _causes(lab: Lab) -> list[object]:
    return [record.get("unresolved_cause") for record in _records(lab)]


def _diagnose(lab: Lab, records: list[dict]) -> tuple[dict[str, object], str]:
    until = datetime.fromtimestamp(lab.run.now[0] + 1, timezone.utc)
    report = build_diagnosis(
        load_observations_from_db(lab.run.queue.path, repo=REPO, until=until), records, repo=REPO,
        since=datetime.fromtimestamp(0, timezone.utc), until=until,
    )
    return report_to_dict(report), render_text(report)


@pytest.mark.parametrize("order", ["claude-first", "cursor-refused-first"])
@pytest.mark.parametrize(
    ("path", "lose", "drop", "crash", "cause"),
    [
        pytest.param("local", _timed_out, None, False, "cli-timeout", id="local-timeout"),
        pytest.param("local", _timed_out, None, True, "cli-timeout", id="local-timeout-replayed"),
        pytest.param("helper", _timed_out, None, False, "cli-timeout", id="helper-timeout"),
        pytest.param("helper", _timed_out, None, True, "cli-timeout", id="helper-timeout-replayed"),
        pytest.param("helper", None, DROPPED, False, "transport-lost", id="ssh-dropped"),
        pytest.param("helper", None, DROPPED, True, "transport-lost", id="ssh-dropped-replayed"),
        pytest.param("helper", None, SSH_TIMED_OUT, False, "transport-lost", id="ssh-timed-out"),
        pytest.param("local", _killed, None, True, "submission-unresolved", id="local-prior-marker"),
        pytest.param("helper", _killed, None, True, "submission-unresolved", id="helper-prior-marker"),
    ],
)
def test_unresolved_cause_survives_worker_reconstruction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, lose: Any, drop: Exchanged | None, crash: bool,
    cause: str, order: str,
) -> None:
    runners = (CLAUDE, CURSOR) if order == "claude-first" else (CURSOR, CLAUDE)
    claude = _RealClaude(tmp_path, monkeypatch, path, runners)
    lab = claude.lab
    if order == "cursor-refused-first":
        lab.fakes[CURSOR].launch_errors.append(RunnerOutage("connection refused"))
    claude.lose, claude.drop = lose, drop
    job = lab.enqueue(ids=1, runner=runners[0], timeout_seconds=1800)
    launched_at = lab.run.now[0]
    if crash:
        _crash_on(lab, "_close")
        claude.lose = None
        if drop is not None:
            claude.drop, claude.reached = UNREACHABLE, False
    else:
        lab.tick()
    lab.run.now[0] += 7
    claude.restart()
    lab.tick(3)

    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert lab.run.rows(CALLED_AT, job) == [(launched_at,)]
    [row] = lab.worker._lanes(lab.run.rows("SELECT run_id FROM qa_lanes WHERE job_id = ?", job)[0][0])
    recorder = ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    saved = recorder.load(Attempt(row.lane_id, row.run_id, row.attempt, row.runner))
    assert (saved.reached, dict(saved.observed)) == (Milestone.LAUNCH_CALLED, {Milestone.LAUNCH_CALLED: launched_at})
    assert (saved.launch_failure, saved.stop) == (None, None)
    assert _causes(lab) == [cause]
    assert (lab.header()["result"], lab.header()["runner"]) == ("BLOCKED", CLAUDE)

    lab.run.now[0] = launched_at + BACKOFF_SECONDS + 1
    [record] = _records(lab)
    retry = lab.enqueue(ids=1, runner=CURSOR, run_id="run-784-retry")
    lab.tick(3)
    assert lab.run.rows(LANES, retry) == [(CURSOR, "gap", qa_cloud.UNRESOLVED_PRIOR)]
    assert [item for item in _records(lab) if "unresolved_cause" in item] == [record]
    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == (1, 0)
    for _, comment in lab.posted.values():
        assert cause not in comment
        _assert_never_claims_stopped(comment, "\n".join(lab.logs))
    assert cause not in str(lab.run.rows("SELECT detail FROM job_events"))


def test_cancelled_unresolved_launch_keeps_its_cause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, "local")
    lab = claude.lab
    claude.lose = _killed
    job = lab.enqueue(ids=1)
    launched_at = lab.run.now[0]
    with pytest.raises(_Crash):
        lab.tick()
    claude.lose = None
    claude.restart()
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job,))
    lab.run.now[0] = launched_at + 300
    lab.tick()

    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert _causes(lab) == ["submission-unresolved"]
    assert _records(lab)[0]["observed"] == {"LAUNCH_CALLED": launched_at}
    assert claude.sessions == 1


def _cancel_before_first_send(lab: Lab, runner: str = CLAUDE) -> str:
    job = lab.enqueue(ids=1, runner=runner)
    _crash_on(lab, "_attribute_build")
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job,))
    return job


@pytest.mark.parametrize(
    ("path", "lose", "drop", "cause"),
    [
        pytest.param("local", _timed_out, None, "cli-timeout", id="local-timeout"),
        pytest.param("helper", _timed_out, None, "cli-timeout", id="helper-timeout"),
        pytest.param("helper", None, DROPPED, "transport-lost", id="ssh-dropped"),
        pytest.param("helper", None, SSH_TIMED_OUT, "transport-lost", id="ssh-timed-out"),
    ],
)
def test_cancelled_launch_keeps_the_cause_seen_before_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, lose: Any, drop: Exchanged | None, cause: str,
) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, path)
    lab = claude.lab
    launched_at = lab.run.now[0]
    job = _cancel_before_first_send(lab)
    assert claude.sessions == 0
    claude.lose, claude.drop = lose, drop
    lab.run.now[0] = launched_at + 299
    lab.tick()
    assert lab.run.rows(LANES, job) == [(CLAUDE, "launching", None)]

    claude.lose = None
    if drop is not None:
        claude.drop, claude.reached = UNREACHABLE, False
    claude.restart()
    lab.run.now[0] = launched_at + 300
    lab.tick()

    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert lab.run.rows(CALLED_AT, job) == [(launched_at,)]
    [record] = _records(lab)
    assert (record["unresolved_cause"], record["observed"]) == (cause, {"LAUNCH_CALLED": launched_at})
    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == (1, 0)


@pytest.mark.parametrize("runner", [CLAUDE, CURSOR])
def test_cancelled_launch_records_no_cause_for_a_definite_outage_or_cursor(tmp_path: Path, runner: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,), gate="block")
    job = _cancel_before_first_send(lab, runner)
    lab.fakes[runner].launch_errors.append(
        _git_timeout(tmp_path) if runner == CLAUDE else uncertain_submission(RunnerOutage(MISLEADING))
    )
    lab.tick()
    assert lab.run.rows(LANES, job) == [(runner, "launching", None)]
    assert not (lab.run.queue.path.parent / "qa-progress").exists()


@pytest.mark.skipif(shutil.which("jq") is None, reason="the documented readout needs jq")
def test_guide_readout_matches_each_claude_lane_to_its_cause(tmp_path: Path) -> None:
    guide = (Path(__file__).resolve().parents[1] / "knowledge-base/OPERATIONS.md").read_text(encoding="utf-8")
    section = guide.split("## Reconcile an uncertain Claude Cloud launch", 1)[1].split("\n## ", 1)[0]
    query, command = (section.split(f"```{lang}\n", 1)[1].split("```", 1)[0] for lang in ("sql", "sh"))

    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE, CURSOR), gate="block")
    launched_at = lab.run.now[0]
    jobs = {}
    for ticket, runner, cause in (
        ("785", CLAUDE, UnresolvedCause.CLI_TIMEOUT), ("786", CLAUDE, UnresolvedCause.TRANSPORT_LOST),
        ("787", CURSOR, None),
    ):
        outage = RunnerOutage(PRIVATE)
        lab.fakes[runner].launch_errors.append(
            uncertain_submission(outage) if cause is None else claude_cloud._unresolved(outage, cause)
        )
        lab.run.now[0] = launched_at
        job = lab.enqueue(ids=1, runner=runner, ticket=ticket, run_id=f"run-{ticket}")
        lab.tick()
        assert lab.run.rows(LANES, job) == [(runner, "gap", UNRESOLVED)]
        if cause is not None:
            jobs[job] = cause.value

    with closing(sqlite3.connect(f"{lab.run.queue.path.as_uri()}?mode=ro", uri=True)) as snapshot:
        snapshot.row_factory = sqlite3.Row
        lanes = [dict(row) for row in snapshot.execute(query)]
    readout = subprocess.run(
        ["sh", "-c", command], cwd=lab.run.queue.path.parent, check=True, capture_output=True, text=True,
    ).stdout
    causes = {(item["lane_id"], item["attempt"]): item for item in map(json.loads, readout.splitlines())}
    assert len(lanes) == len(causes) == 2
    matched = {lane["job_id"]: causes[lane["lane_id"], lane["attempt"]] for lane in lanes}
    assert {job: item["unresolved_cause"] for job, item in matched.items()} == jobs
    assert {item["launched_at"] for item in matched.values()} == {launched_at}
    assert PRIVATE not in readout


@pytest.mark.parametrize("backup", [True, False], ids=["fallback", "requeue"])
def test_git_timeout_stays_a_definite_pre_send_outage(tmp_path: Path, backup: bool) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE, CURSOR) if backup else (CLAUDE,), gate="block")
    outage = _git_timeout(tmp_path)
    assert not submission_uncertain(outage)
    lab.fakes[CLAUDE].launch_errors.append(outage)
    job = lab.enqueue(ids=1)
    lab.tick()

    moves = [(move["from"], move["to"], move["reason"]) for move in _assignment_events(lab, job, "qa-runner-moved")]
    requeues = lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job)
    assert (moves, requeues) == (
        ([(CLAUDE, CURSOR, "launch-outage")], []) if backup else ([], [(f"{CLAUDE}:RunnerOutage",)])
    )
    if not backup:
        lab.run.now[0] += BACKOFF_SECONDS
    lab.worker = lab.new_worker()
    lab.tick(3)
    assert lab.run.rows(LANES, job) == [(CURSOR if backup else CLAUDE, "reported", None)]
    assert all("unresolved_cause" not in record for record in _records(lab))


def test_definite_outage_on_a_later_lane_records_no_cause(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=2, gate="block")
    launch, calls = lab.fakes[CLAUDE].launch, []

    def second_times_out(lane: Lane) -> Launched:
        calls.append(lane.lane_id)
        if len(calls) == 2:
            raise _git_timeout(tmp_path)
        return launch(lane)

    lab.fakes[CLAUDE].launch = second_times_out  # type: ignore[method-assign]
    job = lab.enqueue(ids=2)
    lab.tick(3)

    assert (CLAUDE, "gap", "launch-failed:RunnerOutage") in lab.run.rows(LANES, job)
    assert _causes(lab) == [None, None]


def _untyped_error(lab: Lab) -> None:
    lab.fakes[CLAUDE].launch_errors.append(uncertain_submission(RunnerOutage(MISLEADING)))


def _untyped_replay(lab: Lab) -> None:
    def crash(_lane: Lane) -> Launched:
        raise _Crash("worker died in launch")

    launch = lab.fakes[CLAUDE].launch
    lab.fakes[CLAUDE].launch = crash  # type: ignore[method-assign]
    with pytest.raises(_Crash):
        lab.tick()
    lab.fakes[CLAUDE].launch = launch  # type: ignore[method-assign]
    lab.worker = lab.new_worker()

    def refuse(*_args: Any) -> Any:
        raise ValueError(MISLEADING)

    lab.worker._lane = refuse  # type: ignore[method-assign]


@pytest.mark.parametrize("fail", [_untyped_error, _untyped_replay])
def test_untyped_uncertain_error_with_misleading_text_stays_unknown(
    tmp_path: Path, fail: Callable[[Lab], None]
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE, CURSOR), gate="block")
    job = lab.enqueue(ids=1)
    fail(lab)
    lab.tick(3)

    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert _causes(lab) == ["unknown"]
    assert _acceptances(lab) == {CLAUDE: 0, CURSOR: 0}
    [record] = _records(lab)
    assert set(record) == SERIALIZED_KEYS | {"unresolved_cause"}
    for private in (MISLEADING, *PRIVATE.split(), "timed out", "Connection closed"):
        assert private not in json.dumps(record)
    assert PRIVATE not in lab.only_comment()
    _assert_no_private_detail(lab)

    without = [{key: value for key, value in record.items() if key != "unresolved_cause"}]
    assert _diagnose(lab, [record]) == _diagnose(lab, without)


def test_a_replay_blocked_by_an_unusable_lock_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, "helper")
    claude.lose = _killed
    claude.lab.enqueue(ids=1)
    with pytest.raises(_Crash):
        claude.lab.tick()
    claude.lose = None
    claude.restart()
    _worker_lock_unusable(claude)
    claude.lab.tick(3)
    assert _causes(claude.lab) == ["unknown"]


def test_older_progress_records_still_read(tmp_path: Path) -> None:
    recorder = ProgressRecorder(tmp_path)
    attempt = Attempt("lane-1", "run-1", 1, CLAUDE)
    recorder.record(attempt, Milestone.LAUNCH_CALLED, 10)
    path = recorder.path_for(attempt)
    current = json.loads(path.read_text(encoding="utf-8"))
    assert set(current) == SERIALIZED_KEYS

    legacy = {key: current[key] for key in LEGACY_SERIALIZED_KEYS}
    for older in (legacy, current, {**current, "launch_failure": "config"}):
        path.write_text(json.dumps(older), encoding="utf-8")
        loaded = ProgressRecorder(tmp_path).load(attempt)
        assert (loaded.reached, loaded.unresolved_cause) == (Milestone.LAUNCH_CALLED, None)
    assert loaded.launch_failure is LaunchFailureClass.CONFIG

    for cause in ("cli-timeout", "transport-lost", "submission-unresolved", "unknown"):
        path.write_text(json.dumps({**current, "unresolved_cause": cause}), encoding="utf-8")
        assert ProgressRecorder(tmp_path).load(attempt).unresolved_cause == cause
    for invalid in (None, [], "session_private", "no-reply"):
        payload = {**current, "unresolved_cause": invalid}
        assert parse_observer_field(payload)[1] == "invalid unresolved cause"
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert ProgressRecorder(tmp_path).load(attempt).reached is None


def test_cursor_unresolved_launch_records_no_cause(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(CURSOR, CLAUDE), gate="block")
    lab.fakes[CURSOR].launch_errors.append(uncertain_submission(RunnerOutage(MISLEADING)))
    job = lab.enqueue(ids=1, runner=CURSOR)
    lab.tick(3)
    assert lab.run.rows(LANES, job) == [(CURSOR, "gap", UNRESOLVED)]
    assert [set(record) for record in _records(lab)] == [SERIALIZED_KEYS]


def test_workspace_refusal_keeps_its_own_attribution(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.fakes[CLAUDE].launch_errors.append(claude_cloud._workspace_refusal("checkout", "", first_account=True))
    job = lab.enqueue(ids=1)
    lab.tick(3)
    assert lab.run.rows("SELECT reason, setup_failure FROM qa_lanes WHERE job_id = ?", job) == [
        ("launch-failed:LaunchFailed", "workspace-refused")
    ]
    [record] = _records(lab)
    assert set(record) == SERIALIZED_KEYS | {"launch_failure"}
    assert record["launch_failure"] == "workspace-refused"
