from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from lib.factory_md import HoldConfig
from lib.qa_cloud import CIRCUIT_BACKOFF_SECONDS, CIRCUIT_THRESHOLD
from lib.qa_lane_diagnosis import build_diagnosis, load_progress, render_text, report_to_dict
from lib.qa_lane_progress import LAUNCH_FAILURE_PHASE, SERIALIZED_KEYS, Attempt, Milestone, ProgressRecorder
from lib.qa_runners import LaunchError, LaunchFailed, RunnerOutage, UsageLimit
from lib.qa_runners.claude_cloud import launch_failure_class, project_setup_failure
from lib.qa_setup_readout import _refused_before_submission, load_evidence
from tests.qa_support import HEAD_A, REPO, scenarios
from tests.test_dispatch_qa import _assert_refused, _publish, _recover
from tests.test_qa_claude_cloud import (
    PACKED_TRUST_PROMPT, _FakeTransport, _lane, _pool, _remote_runner, _reply, _runner, _ssh_runner,
)
from tests.test_qa_cloud import Lab, _claude_cli_assets as _claude_cli_assets, _use_runner_backend
from tests.test_qa_hold_wake import approve
from tests.test_qa_lane_diagnosis import SINCE, T, UNTIL, _obs, _progress_record

REFUSAL = "Cloud sessions require a claude.ai sign-in"
RUNNER = "claude-cloud"
ATTEMPT = Attempt("lane-1", "run-1", 1, RUNNER)


def _launch_error(tmp_path: Path, path: str, text: str, code: int = 1) -> LaunchError:
    if path == "remote":
        reply = _reply("cli_error", ok=code == 0, output=text, returncode=code, checkout="/private/checkout-canary")
        transport = _FakeTransport(reply=reply)
        runner, _ = _remote_runner(tmp_path, transport)
    else:
        pty = Mock(return_value=subprocess.CompletedProcess([], code, text, ""))
        runner, _ = _runner(tmp_path, run_pty=pty)
    with pytest.raises(LaunchError) as caught:
        runner.launch(_lane(environment="ccpool_profile_canary"))
    assert (len(transport.calls) if path == "remote" else pty.call_count) == 1
    return caught.value


def _diagnosis(records):
    row = _obs(
        ATTEMPT.lane_id, 5, "gap", repo=REPO, runner=RUNNER, reason="launch-failed:LaunchFailed",
        extra={"run_id": ATTEMPT.run_id, "attempt": 1, "has_agent_id": False},
    )
    return build_diagnosis([row], records, repo=REPO, since=SINCE, until=UNTIL)


@pytest.mark.parametrize("path", ["local", "remote"])
@pytest.mark.parametrize("text,expected", [
    (REFUSAL, "signin-refused"),
    (f"\r\n\x1b[31mError: {REFUSAL}.\x1b[0m\r\n", "signin-refused"),
    ("rejected", "cli-rejected"),
], ids=["explicit", "ansi", "generic"])
def test_explicit_signin_refusal_round_trips_through_both_paths(tmp_path: Path, path: str, text: str, expected: str):
    exc = _launch_error(tmp_path, path, text)
    assert type(exc) is LaunchFailed
    failure = launch_failure_class(exc)
    assert failure.value == expected
    assert project_setup_failure(exc) is None
    assert LAUNCH_FAILURE_PHASE[failure] == "possibly-submitted"
    recorder = ProgressRecorder(tmp_path / "progress")
    recorder.record(ATTEMPT, Milestone.LAUNCH_CALLED, T, activity_observable=False, launch_failure=failure)
    assert ProgressRecorder(recorder.root).load(ATTEMPT).launch_failure is failure
    records = load_progress(recorder.root)
    assert [row["launch_failure"] for row in records] == [expected]
    assert set(records[0]) == SERIALIZED_KEYS | {"launch_failure"}
    report = _diagnosis(records)
    counts = report.runners[RUNNER].launch_failures
    assert counts.by_class[expected] == counts.by_phase["possibly-submitted"] == 1
    assert f"{expected}=1" in render_text(report)
    if expected == "signin-refused":
        assert str(exc) == "claude --cloud refused the launch: account sign-in required"
        surfaces = json.dumps([str(exc), records, report_to_dict(report), render_text(report)])
        for canary in (
            REFUSAL, "profile_canary", "checkout-canary", str(tmp_path), "cli_error happened", "SECRET_SIG_TOKEN",
        ):
            assert canary not in surfaces


@pytest.mark.parametrize("path", ["local", "remote"])
@pytest.mark.parametrize("text,code,error,category,setup", [
    ("Cloud sessions require a sign-in", 1, LaunchFailed, "cli-rejected", None),
    ("Error:\n" + REFUSAL, 1, LaunchFailed, "cli-rejected", None),
    (REFUSAL, 0, LaunchFailed, "no-reply", None),
    (json.dumps({"ok": False, "error": REFUSAL}), 0, LaunchFailed, "cli-rejected", None),
    (json.dumps({"ok": False, "error": REFUSAL}), 1, LaunchFailed, "cli-rejected", None),
    (f"Unexpected message: '{REFUSAL}'", 1, LaunchFailed, "cli-rejected", None),
    (f"Example:\n{REFUSAL}", 1, LaunchFailed, "cli-rejected", None),
    (f'{REFUSAL}\n"session_id": "session_private"', 1, LaunchFailed, "cli-rejected", None),
    (f"{REFUSAL}\nView: https://example.invalid/", 1, LaunchFailed, "cli-rejected", None),
    (f"Created cloud session: QA\n{REFUSAL}", 1, LaunchFailed, "cli-rejected", None),
    ("HTTP 403: access denied", 1, LaunchFailed, "cli-rejected", None),
    (f"Permission denied\n{REFUSAL}", 1, LaunchFailed, "cli-rejected", None),
    (PACKED_TRUST_PROMPT, 1, LaunchFailed, "workspace-refused", "workspace-refused"),
    (PACKED_TRUST_PROMPT + "Created cloud session: QA", 1, LaunchFailed, "unknown", None),
    ("usage limit reached", 1, UsageLimit, "unknown", None),
    ("503 Service Unavailable", 1, RunnerOutage, "unknown", None),
], ids=[
    "partial", "split", "zero", "json", "json-nonzero", "quoted", "example", "session-id", "url", "banner",
    "forbidden", "denied", "trust", "ambiguous-trust", "limit", "outage",
])
def test_signin_lookalikes_stay_conservative(tmp_path, path, text, code, error, category, setup):
    exc = _launch_error(tmp_path, path, text, code)
    assert type(exc) is error
    assert launch_failure_class(exc) == category
    assert project_setup_failure(exc) == setup


@pytest.mark.parametrize("fields", [
    {}, {"returncode": 0}, {"returncode": True}, {"returncode": 1, "session_id": "session_private"},
    {"returncode": 1, "url": "https://example.invalid/"}, {"returncode": 1, "first_account": False},
    {"returncode": 1, "stderr": "access denied"}, {"returncode": 1, "stdout": REFUSAL, "output": "example"},
])
def test_ambiguous_helper_reply_stays_generic(tmp_path, fields):
    reply = _reply("cli_error", **{"output": REFUSAL, **fields})
    runner, _ = _remote_runner(tmp_path, _FakeTransport(reply=reply))
    with pytest.raises(LaunchFailed) as caught:
        runner.launch(_lane(environment="ccpool_qa"))
    assert launch_failure_class(caught.value) == "cli-rejected"
    assert project_setup_failure(caught.value) is None


@pytest.mark.parametrize("path", ["local", "remote"])
def test_prior_account_attempt_cannot_be_ruled_out(tmp_path, path):
    pool = _pool(first="ccpool_one", second="ccpool_two")
    if path == "remote":
        transport = _FakeTransport(reply=_reply("cli_error", output=REFUSAL, returncode=1))
        runner = _ssh_runner(tmp_path, transport, environments=pool)
    else:
        pty = Mock(side_effect=[
            subprocess.CompletedProcess([], 1, text, "") for text in ("usage limit reached", REFUSAL)
        ])
        runner, _ = _runner(tmp_path, environments=pool, run_pty=pty)
    with pytest.raises(LaunchFailed) as caught:
        runner.launch(_lane(environment="qa-pool"))
    if path == "local":
        assert pty.call_count == 2
    else:
        assert len(json.loads(transport.calls[0][1])["accounts"]) == 2
    assert launch_failure_class(caught.value) == "cli-rejected"
    assert project_setup_failure(caught.value) is None


@pytest.mark.parametrize("path,environment,base,category,setup", [
    ("local", "unmapped", "main", "config", "environment-unmapped"),
    ("remote", "unmapped", "main", "config", "environment-unmapped"),
    ("local", "qa-prod", "missing", "checkout", "base-missing"),
    ("remote", "ccpool_qa", "missing", "checkout", None),
])
def test_pre_invocation_failures_unchanged(tmp_path, path, environment, base, category, setup):
    if path == "remote":
        transport = _FakeTransport(reply=_reply("git_error", stderr=REFUSAL))
        runner, _ = _remote_runner(tmp_path, transport)
    else:
        pty = Mock()
        runner, _ = _runner(tmp_path, run_pty=pty)
    with pytest.raises(LaunchFailed) as caught:
        runner.launch(_lane(environment=environment, base_ref=base))
    if path == "remote":
        assert len(transport.calls) == int(category == "checkout")
    else:
        pty.assert_not_called()
    assert launch_failure_class(caught.value) == category
    assert project_setup_failure(caught.value) == setup
    assert {tag.value for tag, phase in LAUNCH_FAILURE_PHASE.items() if phase == "pre-invocation"} == {
        "config", "checkout", "workspace-refused",
    }


@pytest.mark.parametrize("case", ["legacy", "untagged", "cli-rejected"])
def test_older_progress_reads_unchanged(tmp_path, case):
    record = _progress_record(ATTEMPT.lane_id, runner=RUNNER, milestones={"LAUNCH_CALLED": 0}, legacy=case == "legacy")
    if case != "legacy":
        record["activity_observable"] = False
    if case == "cli-rejected":
        record["launch_failure"] = case
    recorder = ProgressRecorder(tmp_path)
    path = recorder.path_for(ATTEMPT)
    original = json.dumps(record).encode()
    path.write_bytes(original)
    progress = recorder.load(ATTEMPT)
    assert progress.reached == Milestone.LAUNCH_CALLED
    assert progress.launch_failure == record.get("launch_failure")
    records = load_progress(tmp_path)
    assert records == [record]
    counts = _diagnosis(records).runners[RUNNER].launch_failures
    assert counts.by_class[record.get("launch_failure", "unknown")] == 1
    assert counts.by_class["signin-refused"] == 0
    assert path.read_bytes() == original


@pytest.fixture
def claude_backend(monkeypatch, _claude_cli_assets):
    yield from _use_runner_backend(RUNNER, monkeypatch, _claude_cli_assets)


@pytest.mark.parametrize("prior", [0, CIRCUIT_THRESHOLD - 1], ids=["first", "threshold"])
@pytest.mark.parametrize("text,expected", [
    (REFUSAL, "signin-refused"), ("rejected", "cli-rejected"),
], ids=["signin", "generic"])
def test_signin_refusal_confers_no_new_authority(tmp_path, claude_backend, prior, text, expected):
    lab = Lab(tmp_path, lanes=1, runners=(RUNNER, "cursor-cloud"), gate="report")
    run = lab.run
    base = run.thread.base
    hold = HoldConfig(label="factory:hold", approver="maxharris1", paths=("src/**",))
    run.thread.base = replace(
        base, factory=replace(base.factory, ship="merge", hold=hold),
        changed_files=("src/app.tsx",), labels=(), label_events=(),
        ticket_url="https://github.com/maxharris1/factory/pull/812",
    )
    approve(run, body=scenarios("qa-1", pack="demo"))
    run.poll()
    holds = run.rows("SELECT * FROM ship_holds")
    assert holds
    if prior:
        with run.queue.connect() as connection:
            connection.execute(
                "INSERT INTO qa_runner_failures (repo, runner, failures, last_error) VALUES (?, ?, ?, 'LaunchFailed')",
                (REPO, RUNNER, prior),
            )
    adapter = lab.fakes[RUNNER]
    pool = _pool(first="ccpool_one", second="ccpool_two")
    adapter._runner.config = replace(adapter._runner.config, environments={"full-stack": pool["qa-pool"]})
    (adapter._state / "next_launch_err").write_text(text)
    at = run.now[0]
    _publish(lab)

    assert (adapter._state / "launch_calls.log").read_text().splitlines() == ["launch"]
    assert not lab.fakes["cursor-cloud"].launched
    assert lab.lanes() == [(0, "head", 1, "gap", "launch-failed:LaunchFailed", RUNNER)]
    assert lab.header()["result"] == "BLOCKED"
    assert expected not in lab.only_comment()
    assert run.rows("SELECT setup_failure FROM qa_lanes") == [(None,)]
    assert run.rows(
        "SELECT repo, runner, failures, last_error, setup_failure, paused_until FROM qa_runner_failures"
    ) == [(REPO, RUNNER, prior + 1, "LaunchFailed", None, None)]
    assert run.rows("SELECT runner, until FROM qa_runner_backoff") == (
        [(RUNNER, at + CIRCUIT_BACKOFF_SECONDS)] if prior else []
    )
    [record] = load_progress(tmp_path / "qa-progress")
    assert record["launch_failure"] == expected
    assert record["reached"] == "LAUNCH_CALLED"
    [launch] = load_evidence({"launches": [{
        "at": at, "repo": REPO, "runner": RUNNER, "failure": record["launch_failure"], "reached": record["reached"],
    }]}).launches
    assert launch.failure == expected
    assert LAUNCH_FAILURE_PHASE[launch.failure] == "possibly-submitted"
    assert not _refused_before_submission(launch)

    assert len(run.qa_jobs()) == 1
    assert run.rows("SELECT * FROM ship_holds") == holds
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    factory = run.thread.base.factory
    run.thread.base = replace(
        run.thread.base, factory=replace(factory, qa=replace(factory.qa, runners=factory.qa.runners[::-1]))
    )
    _assert_refused(lab, _recover(HEAD_A, record["run_id"]), "rejected-recovery-not-refused")
