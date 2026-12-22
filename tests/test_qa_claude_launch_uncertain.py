from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib import qa_cloud
from lib.dispatch import qa as qa_dispatch
from lib.handoff import parse_comment
from lib.qa_cloud import BACKOFF_SECONDS
from lib.qa_runners import (
    AccountTarget, Lane, Launched, LaunchFailed, RunnerOutage, submission_uncertain, uncertain_submission,
)
from lib.qa_runners import _claude_cloud_exec
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner, _default_run_pty
from lib.remote import Exchanged
from tests.qa_support import HEAD_A, HEAD_B
from tests.test_qa_claude_cloud import (
    _bot_transport, _calls, _lane, _runner, _runner_ignoring_synthetic_commits, _ssh_runner,
)
from tests.test_qa_cloud import (
    PRIVATE, WEIGHTED, Lab, _assert_never_claims_stopped, _assert_no_private_detail, _assignment_events,
    _blocked_comments, _Crash,
)

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

CLAUDE, CURSOR = "claude-cloud", "cursor-cloud"
CLAUDE_WEIGHTED = {"selected": WEIGHTED["fallbacks"][0], "fallbacks": [WEIGHTED["selected"]]}
UNRESOLVED = "launch-unresolved:RunnerOutage"
LANES = "SELECT runner, state, reason FROM qa_lanes WHERE job_id = ?"
CALLED_AT = "SELECT launch_called_at FROM qa_lanes WHERE job_id = ?"


def _lose_claude_reply(lab: Lab) -> None:
    """Like the adapter, a lane submitted before is adopted from its receipt or stays uncertain."""
    fake = lab.fakes[CLAUDE]
    submit = fake.launch
    submitted: set[str] = set()

    def lost(lane: Lane) -> Launched:
        if lane.lane_id in submitted and lane.lane_id not in fake._by_lane:
            raise uncertain_submission(RunnerOutage(PRIVATE))
        submitted.add(lane.lane_id)
        launched = submit(lane)
        if launched.adopted:
            return launched
        raise uncertain_submission(RunnerOutage(PRIVATE))

    fake.launch = lost  # type: ignore[method-assign]


def _crash_on(lab: Lab, method: str) -> None:
    def crash(*_args: Any, **_kwargs: Any) -> None:
        raise _Crash(f"worker died in {method}")

    setattr(lab.worker, method, crash)
    with pytest.raises(_Crash):
        lab.tick()
    lab.worker = lab.new_worker()


def _acceptances(lab: Lab) -> dict[str, int]:
    return {name: len(fake.agents) for name, fake in lab.fakes.items()}


def _unresolved_claude_run(tmp_path: Path) -> tuple[Lab, float]:
    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE, CURSOR), gate="block")
    _lose_claude_reply(lab)
    first = lab.enqueue(ids=1)
    lab.tick(3)
    assert lab.run.rows(LANES, first) == [(CLAUDE, "gap", UNRESOLVED)]
    [(called_at,)] = lab.run.rows(CALLED_AT, first)
    return lab, called_at


@pytest.mark.parametrize("recovery", ["same-worker", "new-worker", "crash-before-close", "crash-without-receipt"])
@pytest.mark.parametrize("order", ["claude-first", "cursor-refused-first"])
def test_lost_claude_reply_holds_one_acceptance_and_names_claude(tmp_path: Path, order: str, recovery: str) -> None:
    runners = (CLAUDE, CURSOR) if order == "claude-first" else (CURSOR, CLAUDE)
    lab = Lab(tmp_path, lanes=1, runners=runners, gate="block")
    if order == "cursor-refused-first":
        lab.fakes[CURSOR].launch_errors.append(RunnerOutage("connection refused"))
    _lose_claude_reply(lab)
    job = lab.enqueue(ids=1, runner=runners[0])
    launched_at = lab.run.now[0]

    if recovery == "crash-without-receipt":
        _crash_on(lab, "_close")
        lab.fakes[CLAUDE]._by_lane.clear()
    if recovery == "crash-before-close":
        lab.silent.add((0, 1))
        _crash_on(lab, "_close")
        lab.tick(3)
        assert lab.run.rows("SELECT runner, state, agent_id, launch_called_at FROM qa_lanes WHERE job_id = ?", job) == [
            (CLAUDE, "running", f"{CLAUDE}-1", launched_at)
        ]
        assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 0}
        assert lab.posted == {}
        return

    lab.tick()
    if recovery == "new-worker":
        lab.worker = lab.new_worker()
    lab.tick(2)
    lab.run.now[0] = launched_at + BACKOFF_SECONDS + 1
    lab.tick(2)

    assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 0}
    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert lab.run.rows(CALLED_AT, job) == [(launched_at,)]
    assert lab.fakes[CLAUDE].stopped == []
    comment = lab.only_comment()
    assert (lab.header()["result"], lab.header()["runner"]) == ("BLOCKED", CLAUDE)
    assert "claude-cloud may have started an agent" in comment
    assert "PASS" not in comment and "ISSUES" not in comment and "Cursor may" not in comment
    assert PRIVATE not in comment
    moves = [(move["from"], move["to"]) for move in _assignment_events(lab, job, "qa-runner-moved")]
    assert moves == ([] if order == "claude-first" else [(CURSOR, CLAUDE)])
    _assert_never_claims_stopped(comment, "\n".join(lab.logs))
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("restart", [False, True], ids=["same-worker", "restart"])
@pytest.mark.parametrize("ranking", ["same", "flipped", "weighted"])
def test_unresolved_claude_prior_holds_retries_on_any_runner(tmp_path: Path, ranking: str, restart: bool) -> None:
    lab, called_at = _unresolved_claude_run(tmp_path)
    assert qa_dispatch.decide_gate("APPROVE", qa_dispatch.EnvFailed(len(_blocked_comments(lab)))) == qa_dispatch.RetryQa()
    runner = CLAUDE if ranking == "same" else CURSOR
    if ranking == "flipped":
        base = lab.run.thread.base.factory
        flipped = replace(base, qa=replace(base.qa, runners=tuple(reversed(base.qa.runners))))
        lab.run.thread.base = replace(lab.run.thread.base, factory=flipped)
    if restart:
        lab.worker = lab.new_worker()
    assignment = WEIGHTED if ranking == "weighted" else None

    lab.run.now[0] = called_at + 299
    retry = lab.enqueue(ids=1, runner=runner, assignment=assignment, run_id="run-784-retry")
    lab.tick(3)

    assert lab.run.rows(LANES, retry) == [(runner, "gap", qa_cloud.UNRESOLVED_PRIOR)]
    assert lab.run.rows(CALLED_AT, retry) == [(None,)]
    assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 0}
    blocked = _blocked_comments(lab)
    assert len(blocked) == 2
    assert qa_dispatch.decide_gate("APPROVE", qa_dispatch.EnvFailed(len(blocked))) == qa_dispatch.ParkQa()
    assert "an earlier launch may have started an agent" in blocked[1]
    assert f"launch-unresolved:prior on {runner} (prior on {CLAUDE})" in "\n".join(lab.logs)
    for comment in blocked:
        _assert_never_claims_stopped(comment, "\n".join(lab.logs))

    del lab.fakes[CLAUDE].launch
    later = lab.enqueue(ids=1, runner=runner, assignment=assignment, run_id="run-784-later")
    lab.tick(3)
    assert lab.run.rows(LANES, later) == [(runner, "reported", None)]
    assert sum(_acceptances(lab).values()) == 2
    _assert_no_private_detail(lab)


@pytest.mark.parametrize(
    "other", [{"ticket": "785"}, {"head": HEAD_B}, {"arm": "shootout"}], ids=["ticket", "head", "shootout-arm"]
)
def test_unresolved_claude_prior_isolates_other_work(tmp_path: Path, other: dict[str, str]) -> None:
    lab, called_at = _unresolved_claude_run(tmp_path)
    lab.current_head = other.get("head", HEAD_A)

    job = lab.enqueue(ids=1, runner=CURSOR, run_id="run-other", **other)
    lab.tick()

    assert lab.run.now[0] < called_at + 300
    assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 1}
    assert [(runner, reason) for runner, _, reason in lab.run.rows(LANES, job)] == [(CURSOR, None)]


class _RealClaude:
    """The real adapter over the offline CLI, rebuilt on every restart; `sessions` counts what the CLI accepted."""

    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str,
        runners: tuple[str, ...] = (CLAUDE, CURSOR),
    ) -> None:
        self.root, self.path = tmp_path / "claude", path
        self.lose: Callable[[list[str]], BaseException] | None = None
        self.drop: Exchanged | None = None
        self.reached = True
        self.transport, bot_state = _bot_transport(self.root)
        self.state = self.root / "cli-state" if path == "local" else bot_state
        self.state.mkdir(parents=True, exist_ok=True)
        dispatch = self.transport.exchange
        run_pty = _claude_cloud_exec._run_pty
        self.lab = Lab(tmp_path / "lab", lanes=1, runners=runners, gate="block")

        def exchange(argv: Any, *, timeout: float, input: bytes = b"") -> Exchanged:
            if not self.reached:
                assert self.drop is not None
                return self.drop
            reply = dispatch(argv, timeout=timeout, input=input)
            return self.drop or reply

        def remote_pty(argv: Any, **kwargs: Any) -> Any:
            return self._answer(argv, run_pty(argv, **kwargs))

        monkeypatch.setattr(self.transport, "exchange", exchange)
        monkeypatch.setattr(_claude_cloud_exec, "_run_pty", remote_pty)
        self.restart()

    def _answer(self, argv: Any, proc: Any) -> Any:
        if self.lose is not None:
            raise self.lose(argv)
        return proc

    def restart(self) -> None:
        environments = {"full-stack": "ccpool_full_stack"}
        if self.path == "local":
            runner, _ = _runner(
                self.root, environments=environments,
                run_pty=lambda argv, **kwargs: self._answer(argv, _default_run_pty(argv, **kwargs)),
            )
        else:
            runner = _ssh_runner(self.root, self.transport, environments=environments)
        self.runner = runner
        self.lab.fakes[CLAUDE] = _runner_ignoring_synthetic_commits(runner)  # type: ignore[assignment]
        self.lab.worker = self.lab.new_worker()

    @property
    def sessions(self) -> int:
        counter = self.state / "counter"
        return int(counter.read_text(encoding="utf-8")) if counter.exists() else 0


def _timed_out(argv: list[str]) -> BaseException:
    return subprocess.TimeoutExpired(argv, 1, output="")


def _killed(_argv: list[str]) -> BaseException:
    return _Crash("worker died while the CLI ran")


DROPPED = Exchanged(255, b"", "Connection closed")
UNREACHABLE = Exchanged(255, b"", "ssh: connect to host bot.example port 22: Connection refused")
AUTH_REFUSED = Exchanged(255, b"", "Permission denied (publickey).")


@pytest.mark.parametrize(
    ("path", "lose", "drop", "replay"),
    [
        ("local", _timed_out, None, None),
        ("local", _killed, None, None),
        ("helper", _timed_out, None, None),
        ("helper", _killed, None, None),
        ("helper", None, DROPPED, UNREACHABLE),
        ("helper", None, DROPPED, AUTH_REFUSED),
        ("helper", None, DROPPED, None),
    ],
    ids=[
        "local-timeout", "local-killed", "helper-timeout", "helper-killed", "replay-unreachable",
        "replay-auth-refused", "receipt-saved",
    ],
)
def test_interrupted_claude_launch_never_submits_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, lose: Any, drop: Exchanged | None,
    replay: Exchanged | None,
) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, path)
    lab = claude.lab
    lab.silent.add((0, 1))
    claude.lose, claude.drop = lose, drop
    job = lab.enqueue(ids=1)
    launched_at = lab.run.now[0]
    _crash_on(lab, "_close")
    assert claude.sessions == 1
    assert lab.run.rows("SELECT state, launch_called_at FROM qa_lanes") == [("launching", launched_at)]

    claude.lose, claude.drop, claude.reached = None, replay, replay is None
    claude.restart()
    lab.tick(3)

    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == (1, 0)
    assert lab.run.rows(CALLED_AT, job) == [(launched_at,)]
    if drop is DROPPED and replay is None:
        assert lab.run.rows("SELECT runner, state, agent_id FROM qa_lanes") == [
            (CLAUDE, "running", "session_01TestClaude0001")
        ]
        return
    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert (lab.header()["result"], lab.header()["runner"]) == ("BLOCKED", CLAUDE)
    _assert_never_claims_stopped(lab.only_comment(), "\n".join(lab.logs))


def _refuse(message: str) -> Callable[..., Any]:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise LaunchFailed(message)

    return refuse


def _helper_answers(kind: str) -> Callable[[_RealClaude], None]:
    reply = Exchanged(0, json.dumps({"ok": False, "kind": kind, "error": "refused"}).encode(), "")

    def block(claude: _RealClaude) -> None:
        claude.drop, claude.reached = reply, False

    return block


def _bot_lock_unusable(claude: _RealClaude) -> None:
    next((claude.root / "bot-work").rglob("launches/*.lock")).chmod(0o400)


def _worker_lock_unusable(claude: _RealClaude) -> None:
    next((claude.root / "work" / "lanes").glob("*.lock")).chmod(0o400)


def _worker_markers_read_only(claude: _RealClaude) -> None:
    (claude.root / "work" / "lanes").chmod(0o555)


def _bot_receipt_malformed(claude: _RealClaude) -> None:
    [receipt] = (claude.root / "bot-work").rglob("launches/*.json")
    receipt.write_text(
        json.dumps(json.loads(receipt.read_text(encoding="utf-8")) | {"session_id": "../session"}), encoding="utf-8"
    )


def _lane_inputs_unavailable(claude: _RealClaude) -> None:
    claude.lab.worker.environment_manifest = _refuse("environment manifest is unavailable")


def _claude_unconfigured(claude: _RealClaude) -> None:
    thread = claude.lab.run.thread
    factory = thread.base.factory
    runners = tuple(runner for runner in factory.qa.runners if runner.name != CLAUDE)
    thread.base = replace(thread.base, factory=replace(factory, qa=replace(factory.qa, runners=runners)))


def _claude_unregistered(claude: _RealClaude) -> None:
    claude.lab.worker.runners = {CURSOR: claude.lab.fakes[CURSOR]}


def _environment_unmapped(claude: _RealClaude) -> None:
    claude.runner.config = replace(claude.runner.config, environments={})


def _bot_unconfigured(claude: _RealClaude) -> None:
    claude.runner._remote = _refuse("machines.yml device has no usable ssh_alias")


def _account_states_unreadable(claude: _RealClaude) -> None:
    pool = (AccountTarget("acct", "ccpool_full_stack"),)
    claude.runner.config = replace(claude.runner.config, environments={"full-stack": pool})
    claude.runner._account_states = _refuse("account states are unreadable")


@pytest.mark.parametrize("order", ["claude-first", "cursor-refused-first"])
@pytest.mark.parametrize(
    ("path", "lose", "block"),
    [
        pytest.param("helper", _timed_out, _bot_lock_unusable, id="bot-lock"),
        pytest.param("helper", None, _bot_lock_unusable, id="bot-lock-receipt-saved"),
        pytest.param("helper", _timed_out, _helper_answers("protected_path"), id="bot-path-refused"),
        pytest.param("helper", _timed_out, _helper_answers("invalid_request"), id="bot-request-refused"),
        pytest.param("helper", _timed_out, _helper_answers("some_new_kind"), id="bot-unknown-kind"),
        pytest.param("helper", _timed_out, _worker_lock_unusable, id="worker-lock"),
        pytest.param("helper", _timed_out, _worker_markers_read_only, id="worker-markers"),
        pytest.param("helper", None, _worker_markers_read_only, id="worker-markers-receipt-saved"),
        pytest.param("helper", _timed_out, _environment_unmapped, id="environment-unmapped"),
        pytest.param("helper", _timed_out, _bot_unconfigured, id="bot-unconfigured"),
        pytest.param("helper", _timed_out, _account_states_unreadable, id="account-states"),
        pytest.param("local", _timed_out, _worker_lock_unusable, id="local-worker-lock"),
        pytest.param("helper", None, _bot_receipt_malformed, id="bot-receipt-malformed"),
        pytest.param("helper", _timed_out, _lane_inputs_unavailable, id="lane-inputs"),
        pytest.param("helper", _timed_out, _claude_unconfigured, id="claude-unconfigured"),
        pytest.param("helper", _timed_out, _claude_unregistered, id="claude-unregistered"),
    ],
)
def test_a_replay_that_cannot_check_the_prior_send_stays_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, lose: Any, block: Callable[[_RealClaude], None],
    order: str,
) -> None:
    runners = (CLAUDE, CURSOR) if order == "claude-first" else (CURSOR, CLAUDE)
    claude = _RealClaude(tmp_path, monkeypatch, path, runners)
    lab = claude.lab
    if order == "cursor-refused-first":
        lab.fakes[CURSOR].launch_errors.append(RunnerOutage("connection refused"))
    claude.lose, claude.drop = lose, None if lose else DROPPED
    job = lab.enqueue(ids=1, runner=runners[0], timeout_seconds=1800)
    launched_at = lab.run.now[0]
    _crash_on(lab, "_close")
    assert claude.sessions == 1

    claude.lose = claude.drop = None
    claude.restart()
    block(claude)
    lab.tick(3)
    (claude.root / "work" / "lanes").chmod(0o755)

    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert lab.run.rows(CALLED_AT, job) == [(launched_at,)]
    assert (lab.header()["result"], lab.header()["runner"]) == ("BLOCKED", CLAUDE)
    _assert_never_claims_stopped(lab.only_comment(), "\n".join(lab.logs))

    lab.run.now[0] = launched_at + BACKOFF_SECONDS + 1
    retry = lab.enqueue(ids=1, runner=CURSOR, run_id="run-784-retry")
    lab.tick(3)
    assert lab.run.rows(LANES, retry) == [(CURSOR, "gap", qa_cloud.UNRESOLVED_PRIOR)]
    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == (1, 0)


@pytest.mark.parametrize("order", ["claude-first", "cursor-refused-first"])
@pytest.mark.parametrize("block", [_worker_markers_read_only, _claude_unconfigured, _claude_unregistered])
def test_a_weighted_replay_that_cannot_check_the_prior_send_stays_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: Callable[[_RealClaude], None], order: str
) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, "helper")
    lab = claude.lab
    assignment = CLAUDE_WEIGHTED if order == "claude-first" else WEIGHTED
    if order == "cursor-refused-first":
        lab.fakes[CURSOR].launch_errors.append(RunnerOutage("connection refused"))
    claude.lose = _timed_out
    job = lab.enqueue(ids=1, runner=assignment["selected"]["runner"], assignment=assignment)
    launched_at = lab.run.now[0]
    _crash_on(lab, "_close")

    claude.lose = None
    claude.restart()
    block(claude)
    lab.tick(3)
    (claude.root / "work" / "lanes").chmod(0o755)

    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == (1, 0)
    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert lab.run.rows(CALLED_AT, job) == [(launched_at,)]
    [receipt] = [line for line in lab.only_comment().splitlines() if line.startswith("Runner: ")]
    assert "acceptance unconfirmed" in receipt and "accepted none" not in receipt


@pytest.mark.parametrize("sent", ["first-send", "replay"])
def test_a_definite_helper_outage_still_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: str
) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, "helper")
    lab = claude.lab
    job = lab.enqueue(ids=1)
    if sent == "first-send":
        launches = claude.root / "bot-work" / "qa-claude" / "launches"
        launches.parent.mkdir(parents=True)
        launches.write_text("", encoding="utf-8")
    else:
        claude.drop, claude.reached = DROPPED, False
        _crash_on(lab, "_close")
        claude.drop, claude.reached = None, True
        claude.restart()

        def git_timeout(*_args: Any, **_kwargs: Any) -> Any:
            raise _claude_cloud_exec._ExecError("git_timeout", "git fetch timed out", subcommand="fetch")

        monkeypatch.setattr(_claude_cloud_exec, "_prepare_checkout", git_timeout)
    lab.tick(3)

    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == (0, 1)
    assert lab.run.rows(LANES, job) == [(CURSOR, "reported", None)]
    moves = [(move["from"], move["to"], move["reason"]) for move in _assignment_events(lab, job, "qa-runner-moved")]
    assert moves == [(CLAUDE, CURSOR, "launch-outage")]


@pytest.mark.parametrize("path", ["local", "helper"])
def test_an_accepted_session_the_worker_cannot_record_stays_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, path)
    lab = claude.lab

    def full_disk(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(claude.runner, "_persist_markers", full_disk)
    job = lab.enqueue(ids=1)
    lab.tick(3)

    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == (1, 0)
    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]


@pytest.mark.parametrize("path", ["local", "helper", "unreachable"])
def test_a_refused_claude_launch_still_retries_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, path)
    lab = claude.lab
    mode = claude.state / "mode.json"
    if path == "unreachable":
        claude.drop, claude.reached = UNREACHABLE, False
    else:
        mode.write_text(json.dumps({"launch_error": {"text": "Error: 503 service unavailable"}}), encoding="utf-8")
    job = lab.enqueue(ids=1)
    _crash_on(lab, "_move_to_next")
    assert claude.sessions == 0

    mode.unlink(missing_ok=True)
    claude.restart()
    lab.run.now[0] += BACKOFF_SECONDS
    lab.tick(3)

    served = CURSOR if path == "unreachable" else CLAUDE
    assert (claude.sessions, len(lab.fakes[CURSOR].agents)) == ((0, 1) if path == "unreachable" else (1, 0))
    assert [row[0] for row in lab.run.rows(LANES, job)] == [served]


def test_cancelled_uncertain_claude_launch_is_released_at_the_job_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = _RealClaude(tmp_path, monkeypatch, "local")
    lab = claude.lab
    claude.lose = _timed_out
    job = lab.enqueue(ids=1)
    launched_at = lab.run.now[0]
    _crash_on(lab, "_close")
    claude.lose = None
    claude.restart()
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job,))

    lab.tick()
    assert lab.run.rows(LANES, job) == [(CLAUDE, "launching", None)]
    lab.run.now[0] = launched_at + 300
    lab.tick()

    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert claude.sessions == 1
    assert [call for call in _calls(claude.state) if "-p" in call["argv"]] == []


@pytest.mark.parametrize("damage", ["unreadable", "unwritable"])
def test_a_damaged_helper_receipt_stays_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    transport, state = _bot_transport(tmp_path)
    if damage == "unreadable":
        _ssh_runner(tmp_path, transport).launch(_lane())
        [receipt] = (tmp_path / "bot-work").rglob("launches/*.json")
        receipt.write_text("{", encoding="utf-8")
        shutil.rmtree(tmp_path / "work")
    else:
        write = _claude_cloud_exec._write_launch_receipt

        def full_disk(path: Path, receipt: Any) -> None:
            if "session_id" in receipt:
                raise _claude_cloud_exec._ExecError("os_error", "cannot write launch receipt")
            write(path, receipt)

        monkeypatch.setattr(_claude_cloud_exec, "_write_launch_receipt", full_disk)
    for _ in range(2):
        with pytest.raises(RunnerOutage) as caught:
            _ssh_runner(tmp_path, transport).launch(_lane())
        assert submission_uncertain(caught.value)
    assert len(_calls(state)) == 1


def _git_timeout(tmp_path: Path) -> RunnerOutage:
    def expire(argv: list[str], **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 1)

    runner = ClaudeCloudRunner(ClaudeCloudConfig(config_dir=tmp_path / "claude-config"), run=expire, environ={})
    with pytest.raises(RunnerOutage) as caught:
        runner._git("fetch")
    return caught.value


ERRORS: dict[str, Callable[[Path], RunnerOutage]] = {
    "git-timeout": _git_timeout,
    "uncertain-text-untagged": lambda _: RunnerOutage("claude --cloud launch timed out"),
    "tagged-plain-text": lambda _: uncertain_submission(RunnerOutage("unavailable")),
}


@pytest.mark.parametrize("routing", ["ordered", "weighted", "no-backup"])
@pytest.mark.parametrize("error", ERRORS)
def test_definite_claude_outage_keeps_fallback_and_requeue(tmp_path: Path, error: str, routing: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE,) if routing == "no-backup" else (CLAUDE, CURSOR), gate="block")
    outage = ERRORS[error](tmp_path)
    tagged = error == "tagged-plain-text"
    assert submission_uncertain(outage) is tagged
    lab.fakes[CLAUDE].launch_errors.append(outage)
    job = lab.enqueue(ids=1, assignment=CLAUDE_WEIGHTED if routing == "weighted" else None)
    lab.tick()

    moves = [(move["from"], move["to"], move["reason"]) for move in _assignment_events(lab, job, "qa-runner-moved")]
    requeues = lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job)
    if tagged:
        assert (moves, requeues) == ([], [])
        assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
        assert _acceptances(lab) == {CLAUDE: 0, CURSOR: 0}
        return
    if routing == "no-backup":
        assert (moves, requeues) == ([], [(f"{CLAUDE}:RunnerOutage",)])
        assert lab.run.rows(LANES, job) == []
        lab.run.now[0] += BACKOFF_SECONDS
        lab.worker = lab.new_worker()
        served = CLAUDE
    else:
        assert (moves, requeues) == ([(CLAUDE, CURSOR, "launch-outage")], [])
        served = CURSOR
    lab.tick(3)
    assert lab.run.rows(LANES, job) == [(served, "reported", None)]
    assert sum(_acceptances(lab).values()) == 1
    [(_, body)] = lab.posted.values()
    assert parse_comment(body).as_dict()["result"] == "PASS"
