from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import qa_cloud
from lib.handoff import parse_comment
from lib.qa_cloud import BACKOFF_SECONDS, CIRCUIT_BACKOFF_SECONDS, CIRCUIT_THRESHOLD
from lib.qa_lane_progress import Attempt, Milestone, ProgressRecorder, UnresolvedCause
from lib.qa_runners import Lane, Launched, LaunchFailed, RunnerOutage, UsageLimit, uncertain_submission
from lib.qa_runners import claude_cloud
from tests.qa_support import REPO
from tests.test_qa_cloud import (
    OTHER,
    PRIVATE,
    Lab,
    _assert_runner_wide,
    _backoff_until,
    _circuit_flags,
    _outages,
    _poll_at,
    _probe,
    _setup_error,
    _setup_streak,
    _two_projects,
)
from tests.test_qa_routing_explain import FACTORY, save_mix

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = "claude-cloud"
CURSOR = "cursor-cloud"
PRIVATE_CAUSES = (
    UnresolvedCause.CLI_TIMEOUT,
    UnresolvedCause.TRANSPORT_LOST,
    UnresolvedCause.SUBMISSION_UNRESOLVED,
)


def _unresolved_claude(cause: UnresolvedCause | None = UnresolvedCause.CLI_TIMEOUT) -> RunnerOutage:
    outage = RunnerOutage(PRIVATE)
    if cause is None:
        return uncertain_submission(outage)
    return claude_cloud._unresolved(outage, cause)


def _unresolved_streak(
    lab: Lab,
    count: int = CIRCUIT_THRESHOLD,
    *,
    causes: tuple[UnresolvedCause | None, ...] = (
        UnresolvedCause.CLI_TIMEOUT,
        UnresolvedCause.TRANSPORT_LOST,
        UnresolvedCause.SUBMISSION_UNRESOLVED,
        None,
        UnresolvedCause.CLI_TIMEOUT,
    ),
    timeout_seconds: int = 1800,
) -> float:
    at = lab.run.now[0]
    for index in range(count):
        lab.enqueue(ids=1, ticket=str(900 + index), timeout_seconds=timeout_seconds)
        before = len(lab.posted)
        at = _probe(lab, _unresolved_claude(causes[index % len(causes)]))
        assert len(lab.posted) == before + 1
        assert parse_comment(list(lab.posted.values())[-1][1]).as_dict()["result"] == "BLOCKED"
    return at


def _snapshot(source: Path, destination: Path) -> Path:
    with closing(sqlite3.connect(source)) as live, closing(sqlite3.connect(destination)) as copy:
        live.backup(copy)
    save_mix(destination)
    with closing(sqlite3.connect(destination)) as copy:
        copy.execute("PRAGMA journal_mode = DELETE")
    return destination


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _explain(factory: Path, db: Path, repo: str, ticket: str, as_of: float, fmt: str) -> str:
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/qa_routing_explain.py"),
            "--factory-md",
            str(factory),
            "--db",
            str(db),
            "--repo",
            repo,
            "--ticket",
            ticket,
            "--as-of",
            _utc(as_of),
            "--format",
            fmt,
        ],
        text=True,
        capture_output=True,
        cwd=factory.parent,
        check=True,
    )
    return result.stdout


def _setup_readout(evidence: Path, repo: str, as_of: float, fmt: str) -> str:
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/qa_setup_readout.py"),
            "--evidence",
            str(evidence),
            "--project",
            repo,
            "--as-of",
            _utc(as_of),
            "--format",
            fmt,
        ],
        text=True,
        capture_output=True,
        cwd=evidence.parent,
        check=True,
    )
    return result.stdout


def test_isolation_unresolved_claude_pauses_only_affected_project_across_restart(tmp_path: Path) -> None:
    lab = _two_projects(tmp_path, lanes=1)
    timeout_seconds = CIRCUIT_BACKOFF_SECONDS + 600
    at = _unresolved_streak(lab, timeout_seconds=timeout_seconds)
    until = at + CIRCUIT_BACKOFF_SECONDS

    lab.worker = lab.new_worker()

    assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []
    assert lab.run.rows("SELECT repo, runner, failures, setup_failure, paused_until FROM qa_runner_failures") == [
        (REPO, CLAUDE, CIRCUIT_THRESHOLD, "launch-unresolved", until)
    ]
    assert lab.run.rows("SELECT DISTINCT setup_failure, attempt FROM qa_lanes") == [(None, 1)]

    other_job = lab.enqueue(ids=1, ticket="911", repo=OTHER)
    blocked_job = lab.enqueue(ids=1, ticket="912")
    _poll_at(lab, until - 1)

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("done",)]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", blocked_job) == [("queued",)]
    assert [lane.repo for lane in lab.fakes[CLAUDE].launched] == [OTHER]
    assert lab.run.rows("SELECT repo, failures, setup_failure, paused_until FROM qa_runner_failures") == [
        (REPO, CIRCUIT_THRESHOLD, "launch-unresolved", until)
    ]

    retry_uncertain = lab.enqueue(ids=1, ticket="900", run_id="run-900-retry")
    _poll_at(lab, until)

    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", blocked_job) == [("done",)]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", retry_uncertain) == [("done",)]
    assert lab.run.rows("SELECT runner, state, reason FROM qa_lanes WHERE job_id = ?", retry_uncertain) == [
        (CLAUDE, "gap", qa_cloud.UNRESOLVED_PRIOR)
    ]
    assert [lane.repo for lane in lab.fakes[CLAUDE].launched] == [OTHER, REPO]
    assert lab.run.rows("SELECT MAX(attempt) FROM qa_lanes") == [(1,)]
    assert lab.run.rows("SELECT * FROM qa_runner_failures") == []
    assert _circuit_flags(lab) == []


@pytest.mark.parametrize("overlap", ["shorter-shared", "longer-shared", "tied-shared"])
def test_shared_preexisting_cooldown_still_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlap: str,
) -> None:
    lab = _two_projects(tmp_path, lanes=1)
    _unresolved_streak(lab, CIRCUIT_THRESHOLD - 1)
    lab.enqueue(ids=1, ticket="910")

    def unavailable(*_args: object) -> str:
        raise ConnectionError("pause finish to seed pre-existing shared backoff")

    monkeypatch.setattr(lab.worker, "post", unavailable)
    _probe(lab, _unresolved_claude())

    at = lab.run.now[0]
    project_until = at + CIRCUIT_BACKOFF_SECONDS
    if overlap == "shorter-shared":
        shared_until = at + BACKOFF_SECONDS
    elif overlap == "longer-shared":
        shared_until = project_until + 600
    else:
        shared_until = project_until
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO qa_runner_backoff (runner, until) VALUES (?, ?)",
            (CLAUDE, shared_until),
        )

    lab.worker = lab.new_worker()
    lab.tick()
    with lab.run.queue.connect() as connection:
        gate = qa_cloud._backoff_gate(connection, REPO, CLAUDE, at)
    expected_scope = "project" if overlap == "shorter-shared" else "runner"
    expected_until = max(project_until, shared_until)
    assert gate == {"scope": expected_scope, "until": expected_until}
    assert lab.run.rows("SELECT runner, until FROM qa_runner_backoff") == [(CLAUDE, shared_until)]
    assert lab.run.rows("SELECT repo, setup_failure, paused_until FROM qa_runner_failures") == [
        (REPO, "launch-unresolved", project_until)
    ]

    lab.worker = lab.new_worker()
    other_job = lab.enqueue(ids=1, ticket="911", repo=OTHER)
    repo_job = lab.enqueue(ids=1, ticket="912")

    _poll_at(lab, shared_until - 1)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("queued",)]
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", repo_job) == [("queued",)]
    assert lab.launched() == []

    _poll_at(lab, shared_until)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("done",)]
    if overlap == "shorter-shared":
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", repo_job) == [("queued",)]
        assert [lane.repo for lane in lab.launched()] == [OTHER]
        _poll_at(lab, project_until)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", repo_job) == [("done",)]
    assert len(lab.launched()) == 2
    assert {lane.repo for lane in lab.launched()} == {OTHER, REPO}


@pytest.mark.parametrize("case", ["all-confirmed", "four-unresolved-then-confirmed", "confirmed-on-other"])
def test_outage_confirmed_provider_outages_affect_both_projects(tmp_path: Path, case: str) -> None:
    lab = _two_projects(tmp_path, lanes=1)
    if case == "all-confirmed":
        lab.enqueue(ids=1, ticket="900")
        at = _outages(lab, CIRCUIT_THRESHOLD)
        assert _backoff_until(lab) == at + CIRCUIT_BACKOFF_SECONDS
        other_job = lab.enqueue(ids=1, ticket="911", repo=OTHER)
        lab.worker = lab.new_worker()
        _poll_at(lab, _backoff_until(lab) - 1)
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("queued",)]
        assert lab.launched() == []
        return

    if case == "four-unresolved-then-confirmed":
        _unresolved_streak(lab, CIRCUIT_THRESHOLD - 1)
        lab.enqueue(ids=1, ticket="910")
        at = _outages(lab, 1)
        _assert_runner_wide(lab, at)
        return

    at = _unresolved_streak(lab)
    other_job = lab.enqueue(ids=1, ticket="911", repo=OTHER)
    lab.fakes[CLAUDE].launch_errors.append(RunnerOutage("definite provider 503"))
    outage_at = _probe(lab)
    assert _backoff_until(lab) == outage_at + BACKOFF_SECONDS
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("queued",)]
    _poll_at(lab, outage_at + BACKOFF_SECONDS - 1)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("queued",)]
    _poll_at(lab, outage_at + BACKOFF_SECONDS)
    assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("done",)]
    assert lab.run.rows("SELECT paused_until FROM qa_runner_failures WHERE repo = ?", REPO) == [
        (at + CIRCUIT_BACKOFF_SECONDS,)
    ]


@pytest.mark.parametrize(
    "case",
    [
        "accepted-timeout",
        "mixed-lanes",
        "other-runner-cursor",
        "setup-then-unresolved",
        "unresolved-then-setup",
        "untagged-launch-failed",
    ],
)
def test_boundary_other_outcomes_stay_runner_wide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    if case == "other-runner-cursor":
        lab = _two_projects(tmp_path, lanes=1, runners=(CURSOR,))
        at = lab.run.now[0]
        for index in range(CIRCUIT_THRESHOLD):
            lab.enqueue(ids=1, ticket=str(900 + index), runner=CURSOR)
            lab.fakes[CURSOR].launch_errors.append(uncertain_submission(RunnerOutage(PRIVATE)))
            at = lab.run.now[0]
            lab.tick()
        until = at + CIRCUIT_BACKOFF_SECONDS
        assert lab.run.rows("SELECT repo, runner, failures, setup_failure, paused_until FROM qa_runner_failures") == [
            (REPO, CURSOR, CIRCUIT_THRESHOLD, None, None)
        ]
        assert lab.run.rows("SELECT runner, until FROM qa_runner_backoff") == [(CURSOR, until)]
        other_job = lab.enqueue(ids=1, ticket="911", repo=OTHER, runner=CURSOR)
        lab.worker = lab.new_worker()
        _poll_at(lab, until - 1)
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", other_job) == [("queued",)]
        _poll_at(lab, until)
        assert [lane.repo for lane in lab.fakes[CURSOR].launched] == [OTHER]
        return

    if case == "mixed-lanes":
        lab = _two_projects(tmp_path, lanes=2)
        _unresolved_streak(lab, CIRCUIT_THRESHOLD - 1)
        fake = lab.fakes[CLAUDE]
        launch = fake.launch

        def second_lane_unresolved(lane: Lane) -> Launched:
            if lane.brief.startswith("# QA lane 2 brief"):
                raise _unresolved_claude()
            return launch(lane)

        monkeypatch.setattr(fake, "launch", second_lane_unresolved)
        lab.enqueue(ids=2, ticket="910")
        lab.silent.add((0, 1))
        lab.tick()
        at = lab.run.now[0] + 300
        _poll_at(lab, at)
        _assert_runner_wide(lab, at)
        return

    lab = _two_projects(tmp_path, lanes=1)
    if case == "accepted-timeout":
        _unresolved_streak(lab, CIRCUIT_THRESHOLD - 1)
        lab.enqueue(ids=1, ticket="910")
        lab.silent.add((0, 1))
        lab.tick()
        at = lab.run.now[0] + 300
        _poll_at(lab, at)
    elif case == "setup-then-unresolved":
        _setup_streak(lab, CIRCUIT_THRESHOLD - 1)
        lab.enqueue(ids=1, ticket="910")
        at = _probe(lab, _unresolved_claude())
    elif case == "unresolved-then-setup":
        _unresolved_streak(lab, CIRCUIT_THRESHOLD - 1)
        lab.enqueue(ids=1, ticket="910")
        at = _probe(lab, _setup_error())
    else:
        _unresolved_streak(lab, CIRCUIT_THRESHOLD - 1)
        lab.enqueue(ids=1, ticket="910")
        at = _probe(lab, LaunchFailed("untagged launch refusal"))
    _assert_runner_wide(lab, at)


@pytest.mark.parametrize("failure", list(claude_cloud.ProjectSetupFailure))
def test_setup_known_refusals_retain_project_pause_and_wording(
    tmp_path: Path, failure: claude_cloud.ProjectSetupFailure,
) -> None:
    lab = _two_projects(tmp_path, lanes=1)

    def make_error() -> LaunchFailed:
        return claude_cloud._project_setup(LaunchFailed(f"private detail {PRIVATE}"), failure)

    until = _setup_streak(lab, error=make_error) + CIRCUIT_BACKOFF_SECONDS
    assert lab.run.rows("SELECT * FROM qa_runner_backoff") == []
    assert lab.run.rows("SELECT repo, setup_failure, paused_until FROM qa_runner_failures") == [
        (REPO, failure.value, until)
    ]
    [(_, _, detail, _)] = _circuit_flags(lab)
    assert detail == (
        "QA launches for this project are paused on this runner after repeated project setup failures "
        f"({failure.value}). Fix the project's QA setup. A passing run clears the pause."
    )
    lab.enqueue(ids=1, ticket="911", repo=OTHER)
    lab.tick()
    assert [lane.repo for lane in lab.launched()] == [OTHER]


@pytest.mark.parametrize(
    "tamper",
    [
        "progress-none",
        "missing-launch-called-at",
        "missing-progress-file",
        "corrupt-progress-file",
        "advanced-milestone",
        "mismatched-timestamp",
        "launch-failure-present",
        "stop-present",
        "provider-present",
        "heartbeat-present",
        "uploads-present",
        "late-observation",
        "corrupt-late-file",
        "incomplete-milestone",
        "non-null-agent-id",
        "non-null-setup-failure",
    ],
)
def test_milestone_missing_or_contradictory_controls_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str,
) -> None:
    lab = _two_projects(tmp_path, lanes=1)
    _unresolved_streak(lab, CIRCUIT_THRESHOLD - 1)
    if tamper == "progress-none":
        lab.worker.progress = None
        lab.enqueue(ids=1, ticket="910")
        at = _probe(lab, _unresolved_claude())
        _assert_runner_wide(lab, at)
        return

    job = lab.enqueue(ids=1, ticket="910")
    original_post = lab.worker.post

    def unavailable(*_args: object) -> str:
        raise ConnectionError("retry finish after tamper")

    monkeypatch.setattr(lab.worker, "post", unavailable)
    _probe(lab, _unresolved_claude())
    assert lab.run.rows("SELECT failures FROM qa_runner_failures") == [(CIRCUIT_THRESHOLD - 1,)]

    [(lane_id, run_id, attempt_no, called_at)] = lab.run.rows(
        "SELECT lane_id, run_id, attempt, launch_called_at FROM qa_lanes WHERE job_id = ?", job
    )
    recorder = ProgressRecorder(lab.run.queue.path.parent / "qa-progress")
    attempt = Attempt(lane_id, run_id, attempt_no, CLAUDE)
    progress_file = recorder.path_for(attempt)
    late_file = recorder.root / "late" / progress_file.name

    if tamper == "missing-launch-called-at":
        with lab.run.queue.connect() as connection:
            connection.execute("UPDATE qa_lanes SET launch_called_at = NULL WHERE lane_id = ?", (lane_id,))
    elif tamper == "missing-progress-file":
        progress_file.unlink()
    elif tamper == "corrupt-progress-file":
        progress_file.write_text("{corrupt", encoding="utf-8")
    elif tamper == "advanced-milestone":
        payload = json.loads(progress_file.read_text(encoding="utf-8"))
        payload["reached"] = Milestone.RUNNER_ACCEPTED.name
        payload["observed"][Milestone.RUNNER_ACCEPTED.name] = called_at + 1
        progress_file.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "mismatched-timestamp":
        payload = json.loads(progress_file.read_text(encoding="utf-8"))
        payload["observed"][Milestone.LAUNCH_CALLED.name] = called_at + 1
        progress_file.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "launch-failure-present":
        payload = json.loads(progress_file.read_text(encoding="utf-8"))
        payload["launch_failure"] = "no-reply"
        progress_file.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "stop-present":
        payload = json.loads(progress_file.read_text(encoding="utf-8"))
        payload["stop_reply"] = "acknowledged"
        payload["stop_observed_at"] = called_at + 1
        progress_file.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "provider-present":
        payload = json.loads(progress_file.read_text(encoding="utf-8"))
        payload["provider_state"] = "queued"
        payload["provider_state_at"] = called_at + 1
        progress_file.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "heartbeat-present":
        payload = json.loads(progress_file.read_text(encoding="utf-8"))
        payload["heartbeat_at"] = called_at + 1
        progress_file.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "uploads-present":
        payload = json.loads(progress_file.read_text(encoding="utf-8"))
        payload["uploads"] = {"bundle": {"at": called_at + 1, "outcome": "ok"}}
        progress_file.write_text(json.dumps(payload), encoding="utf-8")
    elif tamper == "late-observation":
        recorder.record_late(attempt, Milestone.DOCTOR_PASSED, called_at + 5, "unrecorded")
    elif tamper == "corrupt-late-file":
        late_file.parent.mkdir(parents=True, exist_ok=True)
        late_file.write_text("{corrupt", encoding="utf-8")
    elif tamper == "non-null-agent-id":
        with lab.run.queue.connect() as connection:
            connection.execute("UPDATE qa_lanes SET agent_id = 'agent-contradictory' WHERE lane_id = ?", (lane_id,))
    elif tamper == "non-null-setup-failure":
        with lab.run.queue.connect() as connection:
            connection.execute(
                "UPDATE qa_lanes SET setup_failure = 'environment-unmapped' WHERE lane_id = ?", (lane_id,)
            )

    if tamper == "incomplete-milestone":
        lab.worker.post = original_post
        lab.worker._incomplete_milestone_progress[(lane_id, attempt_no)] = Milestone.LAUNCH_CALLED
    else:
        lab.worker = lab.new_worker()

    at = lab.run.now[0]
    lab.tick()
    _assert_runner_wide(lab, at)


def test_operator_diagnostics_redacted_after_restart(tmp_path: Path) -> None:
    lab = _two_projects(tmp_path, lanes=1, runners=(CURSOR, CLAUDE))
    at = _unresolved_streak(lab)
    until = at + CIRCUIT_BACKOFF_SECONDS

    lab.worker = lab.new_worker()

    [(flag_repo, flag_runner, detail, _)] = _circuit_flags(lab)
    assert (flag_repo, flag_runner) == (REPO, CLAUDE)
    assert detail == (
        "QA launches for this project are paused on this runner after repeated unresolved launches "
        "(launch-unresolved). Reconcile unresolved launches before retrying. A passing run clears the pause."
    )

    requeue_job = lab.enqueue(ids=1, ticket="920", runner=CURSOR)
    lab.fakes[CURSOR].launch_errors.append(UsageLimit("private cursor limit"))
    lab.tick()
    with lab.run.queue.connect() as connection:
        [first_decision] = qa_cloud.requeue_decisions(connection, requeue_job)
    assert first_decision.reasons[CLAUDE] == "circuit-open"
    assert first_decision.gates[CLAUDE] == {"scope": "project", "until": until}

    factory = tmp_path / "factory.md"
    factory.write_text(FACTORY, encoding="utf-8")
    lab.enqueue(ids=1, ticket="922", runner=CLAUDE)
    other_ticket = "921"
    lab.enqueue(ids=1, ticket=other_ticket, repo=OTHER, runner=CLAUDE)
    snap_project_only = _snapshot(lab.run.queue.path, tmp_path / "snap-project.db")

    repo_active_json = _explain(factory, snap_project_only, REPO, "922", until - 10, "json")
    repo_active_text = _explain(factory, snap_project_only, REPO, "922", until - 10, "text")
    repo_expired_json = _explain(factory, snap_project_only, REPO, "922", until, "json")
    other_active_json = _explain(factory, snap_project_only, OTHER, other_ticket, until - 10, "json")
    other_active_text = _explain(factory, snap_project_only, OTHER, other_ticket, until - 10, "text")

    repo_active = json.loads(repo_active_json)
    assert repo_active["tickets"][0]["queue"]["backoff"] == "missing"
    assert repo_active["tickets"][0]["queue"]["project_pause"] == {
        "state": "active",
        "remaining_seconds": 10.0,
        "until": _utc(until),
        "cause": "unknown",
        "action": "Check the QA circuit flag on the dashboard. A passing run clears the pause.",
    }
    assert json.loads(repo_expired_json)["tickets"][0]["queue"]["project_pause"]["state"] == "expired"

    other_active = json.loads(other_active_json)
    assert other_active["tickets"][0]["queue"]["backoff"] == "missing"
    assert other_active["tickets"][0]["queue"]["project_pause"] == {"state": "missing"}

    [(row_repo, row_runner, row_failures, row_tag, row_paused_until)] = lab.run.rows(
        "SELECT repo, runner, failures, setup_failure, paused_until FROM qa_runner_failures"
    )
    readout_as_of = at + 1
    persisted_fixture = tmp_path / "setup-readout-persisted.json"
    persisted_fixture.write_text(
        json.dumps(
            {
                "configured": {REPO: [CLAUDE], OTHER: [CLAUDE]},
                "complete_from": at - 3600,
                "persisted": [
                    {
                        "observed_at": readout_as_of,
                        "repo": row_repo,
                        "runner": row_runner,
                        "failures": row_failures,
                        "setup_failure": row_tag,
                        "paused_until": row_paused_until,
                        "backoff_until": None,
                    }
                ],
                "readers": [
                    {"at": readout_as_of, "runner": CLAUDE, "reader": kind, "status": "available"}
                    for kind in ("pause", "usage", "progress")
                ],
            }
        ),
        encoding="utf-8",
    )
    readout_repo_json = _setup_readout(persisted_fixture, REPO, readout_as_of, "json")
    readout_repo_text = _setup_readout(persisted_fixture, REPO, readout_as_of, "text")
    readout_other_json = _setup_readout(persisted_fixture, OTHER, readout_as_of, "json")
    readout_other_text = _setup_readout(persisted_fixture, OTHER, readout_as_of, "text")

    readout_repo = json.loads(readout_repo_json)["runners"][CLAUDE]
    assert readout_repo["scope"] == {"pause": "project", "cause": "launch-unresolved", "account": None}
    assert readout_repo["service"]["eligible"] == "no"
    assert readout_repo["next_retry"]["project_pause_until"] == _utc(until)
    assert readout_repo["next_action"]["code"] == "reconcile-unresolved-launches"

    readout_other = json.loads(readout_other_json)["runners"][CLAUDE]
    assert readout_other["scope"] == {"pause": "none", "cause": None, "account": None}
    assert readout_other["service"]["eligible"] == "yes"
    assert readout_other["next_action"]["code"] == "await-natural-run"

    longer_shared = until + 600
    with lab.run.queue.connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO qa_runner_backoff (runner, until) VALUES (?, ?)",
            (CLAUDE, longer_shared),
        )
    lab.worker = lab.new_worker()
    lab.fakes[CURSOR].launch_errors.append(UsageLimit("private cursor limit"))
    cursor_until = lab.run.rows("SELECT until FROM qa_runner_backoff WHERE runner = ?", CURSOR)[0][0]
    _poll_at(lab, cursor_until)
    with lab.run.queue.connect() as connection:
        decisions = qa_cloud.requeue_decisions(connection, requeue_job)
    assert len(decisions) == 2
    assert decisions[-1].reasons[CLAUDE] == "backoff"
    assert decisions[-1].gates[CLAUDE] == {"scope": "runner", "until": longer_shared}

    snap_both = _snapshot(lab.run.queue.path, tmp_path / "snap-both.db")
    both_json = _explain(factory, snap_both, REPO, "922", until - 10, "json")
    both_text = _explain(factory, snap_both, REPO, "922", until - 10, "text")
    both_queue = json.loads(both_json)["tickets"][0]["queue"]
    assert both_queue["backoff"] == "active"
    assert both_queue["until"] == _utc(longer_shared)
    assert both_queue["project_pause"]["state"] == "active"
    assert both_queue["project_pause"]["until"] == _utc(until)

    both_readout_fixture = tmp_path / "setup-readout-both.json"
    both_readout_fixture.write_text(
        json.dumps(
            {
                "configured": {REPO: [CLAUDE], OTHER: [CLAUDE]},
                "complete_from": at - 3600,
                "persisted": [
                    {
                        "observed_at": readout_as_of,
                        "repo": row_repo,
                        "runner": row_runner,
                        "failures": row_failures,
                        "setup_failure": row_tag,
                        "paused_until": row_paused_until,
                        "backoff_until": longer_shared,
                    }
                ],
                "readers": [
                    {"at": readout_as_of, "runner": CLAUDE, "reader": kind, "status": "available"}
                    for kind in ("pause", "usage", "progress")
                ],
            }
        ),
        encoding="utf-8",
    )
    readout_both_json = _setup_readout(both_readout_fixture, REPO, readout_as_of, "json")
    readout_both = json.loads(readout_both_json)["runners"][CLAUDE]
    assert readout_both["scope"] == {"pause": "both", "cause": "launch-unresolved", "account": None}
    assert readout_both["service"]["eligible"] == "no"
    assert readout_both["next_retry"]["project_pause_until"] == _utc(until)
    assert readout_both["next_retry"]["shared_pause_until"] == _utc(longer_shared)
    assert readout_both["next_retry"]["earliest_eligible_at"] == _utc(longer_shared)

    forbidden = (PRIVATE, *(cause.value for cause in PRIVATE_CAUSES))
    for surface in (
        detail,
        json.dumps([d.__dict__ for d in decisions]),
        repo_active_json,
        repo_active_text,
        repo_expired_json,
        other_active_json,
        other_active_text,
        both_json,
        both_text,
        readout_repo_json,
        readout_repo_text,
        readout_other_json,
        readout_other_text,
        readout_both_json,
    ):
        for secret in forbidden:
            assert secret not in surface
    assert OTHER not in detail
    assert OTHER not in repo_active_json and OTHER not in repo_active_text
    assert REPO not in other_active_json and REPO not in other_active_text
    for readout_surface in (readout_repo_json, readout_repo_text, readout_other_json, readout_other_text, readout_both_json):
        assert OTHER not in readout_surface and REPO not in readout_surface
