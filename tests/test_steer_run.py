import io
import json
import math
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest

import lib.dashboard as dashboard
from lib import device_steer, job_run, placed_run, remote, steer_loop
from lib.device_pool import DevicePool
from lib.harnesses.resume_steer import (
    NO_SESSION_ID,
    RESUME_TEXT,
    Ack,
    PauseBudget,
    Record,
    ResumeBudget,
    SetPaused,
    resume_command,
)
from lib.machines_yml import Device, load_machines_yml
from lib.queue import Job, JobCancelledError, JobRequest, QueueError, SQLiteJobQueue
from lib.steer_control import SPOOL_ENV, SteerRequest, enqueue_request, new_request
from lib.steer_loop import SteerLoop
from tests.pool_helpers import pool_claim
from tests.test_steer_loop import LoggedBudget
from tests.test_telemetry import _replay, _session

CHILD = (
    "import json, os, sys\n"
    "prev = int(sys.argv[1]) if len(sys.argv) > 1 else None\n"
    "dead = None\n"
    "if prev is not None:\n"
    "    try:\n"
    "        os.kill(prev, 0)\n"
    "        dead = False\n"
    "    except ProcessLookupError:\n"
    "        dead = True\n"
    "print(json.dumps({'cwd': os.getcwd(),\n"
    f"    'tag': os.environ.get({job_run.RUN_TAG_ENV!r}), 'prev_dead': dead}}))\n"
    "sys.exit(0 if prev is None else 3)\n"
)

GUARDED = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


class Keeper:
    def __init__(self, number: int, events: list[str]):
        self.number = number
        self.events = events

    def kill(self) -> None:
        self.events.append(f"kill {self.number}")

    def wait(self) -> int:
        return 0


class AfterOnly:
    poll_seconds = 60.0

    def tick(self) -> str:
        return "keep"

    def idle(self) -> str:
        return "paused"


@pytest.mark.parametrize("mode", ["output", "duplex"])
def test_two_children_share_one_shell(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    heartbeats: list[str] = []
    installs: list[int] = []
    subreaper: list[bool] = []
    tags: list[str] = []
    budgets: list[int] = []
    started: list[int] = []
    gated: list[int] = []
    heard: list[bytes] = []
    shell: list[str] = []
    workdir = tmp_path / "work"
    workdir.mkdir()

    class CountingHeartbeat(job_run.Heartbeat):
        def __init__(self, *args, **kwargs) -> None:
            heartbeats.append("made")
            super().__init__(*args, **kwargs)

        def start(self) -> None:
            heartbeats.append("started")
            super().start()

    def session_keeper(_env) -> Keeper:
        keeper = Keeper(1 + sum(e.startswith("start") for e in events), events)
        events.append(f"start {keeper.number}")
        return keeper

    def fake_subreaper(on: bool) -> bool:
        subreaper.append(on)
        return False

    real_scope_prefix = job_run.scope_prefix

    def scope_prefix(tag, env, log):
        tags.append(tag)
        return real_scope_prefix(tag, env, log)

    real_past_budget = job_run._past_budget

    def past_budget(code, budget):
        budgets.append(code)
        return real_past_budget(code, budget)

    real_signal = signal.signal

    def spy_signal(signum, handler):
        installs.append(signum)
        return real_signal(signum, handler)

    for signum in GUARDED:
        if signal.getsignal(signum) is signal.SIG_IGN:
            signal.signal(signum, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "Heartbeat", CountingHeartbeat)
    monkeypatch.setattr(job_run, "_session_keeper", session_keeper)
    monkeypatch.setattr(job_run, "_subreaper", fake_subreaper)
    monkeypatch.setattr(job_run, "scope_prefix", scope_prefix)
    monkeypatch.setattr(job_run, "_past_budget", past_budget)
    monkeypatch.setattr(signal, "signal", spy_signal)

    class Steer(AfterOnly):
        def __init__(self) -> None:
            self.calls: list[bool] = []

        def after(self, by_itself: bool):
            events.append("after")
            self.calls.append(by_itself)
            if len(self.calls) == 1:
                return [sys.executable, "-c", CHILD, str(started[0])]
            return "end"

    def collect(*pipes) -> None:
        if mode == "duplex":
            pipes[0].close()
        heard.append(pipes[-1].read())

    def open_gate(pid, go) -> None:
        gated.append(pid)
        go()

    def setup() -> Path:
        shell.append("setup")
        return workdir

    steer = Steer()
    code = job_run.run(
        [sys.executable, "-c", CHILD],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        setup=setup,
        teardown=lambda: shell.append("teardown"),
        started=started.append,
        open_gate=open_gate,
        steer=steer,
        **{mode: collect},
    )

    reports = [json.loads(chunk) for chunk in heard]
    assert code == 3, "run returned the second child's status"
    assert steer.calls == [True, True], "after asked for a second argv, then for the end"
    assert budgets == [3], "_past_budget ran once, on the last status"
    assert [r["prev_dead"] for r in reports] == [None, True], "the first child was reaped"
    assert shell == ["setup", "teardown"]
    assert heartbeats == ["made", "started"], "one heartbeat covered both launches"
    assert Counter(installs) == {s: 2 for s in (*GUARDED, signal.SIGCHLD)}, "one install and one restore"
    assert subreaper == [True, False], "the subreaper flag stayed set between launches"
    assert {Path(r["cwd"]).resolve() for r in reports} == {workdir.resolve()}
    assert len(set(tags)) == 2 and [r["tag"] for r in reports] == tags
    assert started == gated and len(set(started)) == 2, "one started and one open_gate per child"
    assert events == ["start 1", "kill 1", "after", "start 2", "kill 2", "after"], (
        "each keeper was killed before after ran and before the next keeper started"
    )


def exited_unreaped(pid: int) -> None:
    if hasattr(os, "waitid"):
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        return
    ps = ["ps", "-o", "stat=", "-p", str(pid)]
    while not subprocess.run(ps, capture_output=True, text=True).stdout.strip().startswith("Z"):
        time.sleep(0.01)


EXITS = "import sys; sys.exit(int(sys.argv[1]))"
WRITES = "import sys; open(sys.argv[1], 'w').close()"


class Case(NamedTuple):
    exit: int
    reply: object
    signal_in: str | None
    gated: bool
    direct: bool
    code: int | type[TypeError]
    after_calls: int
    keepers: int
    budgets: list[int]
    broken_stderr: bool = False


CASES = {
    "signal-in-tree-end": Case(0, "marker", "tree-end", True, False, 143, 1, 1, [143]),
    "signal-after-go": Case(0, "marker", "after-go", True, True, 143, 1, 1, [143]),
    "signal-in-exit-status": Case(0, "marker", "exit-status", True, True, 143, 1, 1, [143]),
    "signal-in-setup": Case(0, "marker", "setup", True, False, 143, 0, 0, []),
    "end": Case(5, "end", None, True, False, 5, 1, 1, [5]),
    "type-error-str": Case(0, "stop", None, True, False, TypeError, 1, 1, []),
    "type-error-empty": Case(0, [], None, True, False, TypeError, 1, 1, []),
    "type-error-ints": Case(0, [1, 2], None, True, False, TypeError, 1, 1, []),
    "127-gated": Case(0, "missing", None, True, False, 127, 1, 2, [127]),
    "127-ungated": Case(0, "missing", None, False, False, 127, 1, 2, [127]),
    "127-unspawnable-gated": Case(0, "null", None, True, False, 127, 1, 2, [127]),
    "127-unspawnable-ungated": Case(0, "null", None, False, False, 127, 1, 2, [127]),
    "127-empty-gated": Case(0, "empty", None, True, False, 127, 1, 2, [127]),
    "127-empty-direct": Case(0, "empty", None, True, True, 127, 1, 2, [127]),
    "127-empty-ungated": Case(0, "empty", None, False, False, 127, 1, 2, [127]),
    "127-broken-stderr-gated": Case(0, "missing", None, True, False, 127, 1, 2, [127], True),
    "127-broken-stderr-direct": Case(0, "missing", None, True, True, 127, 1, 2, [127], True),
    "127-broken-stderr-ungated": Case(0, "missing", None, False, False, 127, 1, 2, [127], True),
}


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_a_queued_signal_and_the_last_code(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    budgets: list[int] = []
    started: list[int] = []
    shell: list[str] = []
    calls: list[bool] = []
    marker = tmp_path / "marker"
    replies = {
        "marker": [sys.executable, "-c", WRITES, str(marker)],
        "missing": [str(tmp_path / "missing")],
        "null": [sys.executable, "-c", "a\x00b"],
        "empty": [""],
    }

    def session_keeper(_env) -> Keeper:
        keeper = Keeper(1 + sum(e.startswith("start") for e in events), events)
        events.append(f"start {keeper.number}")
        return keeper

    real_past_budget = job_run._past_budget

    def past_budget(code, budget):
        budgets.append(code)
        return real_past_budget(code, budget)

    class SignalledTree(job_run.Tree):
        ends = 0

        def end(self, log) -> None:
            super().end(log)
            SignalledTree.ends += 1
            if case.signal_in == "tree-end" and SignalledTree.ends == 1:
                signal.raise_signal(signal.SIGTERM)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            if len(calls) > 1:
                return "end"
            if isinstance(case.reply, str):
                return replies.get(case.reply, case.reply)
            return case.reply

    def open_gate(pid: int, go) -> None:
        go()
        if case.signal_in == "after-go":
            exited_unreaped(pid)
            signal.raise_signal(signal.SIGTERM)

    def setup() -> None:
        shell.append("setup")
        if case.signal_in == "setup":
            signal.raise_signal(signal.SIGTERM)

    for signum in GUARDED:
        if signal.getsignal(signum) is signal.SIG_IGN:
            signal.signal(signum, signal.SIG_DFL)
    handlers = {signum: signal.getsignal(signum) for signum in GUARDED}
    monkeypatch.setattr(job_run, "_session_keeper", session_keeper)
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "_past_budget", past_budget)
    monkeypatch.setattr(job_run, "Tree", SignalledTree)
    if case.signal_in == "exit-status":
        real_exit_status = subprocess.Popen._handle_exitstatus
        raised: list[int] = []

        def exit_status(self, status, *args, **kwargs):
            if started and self.pid == started[0] and not raised:
                assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
                raised.append(self.pid)
                signal.raise_signal(signal.SIGTERM)
            return real_exit_status(self, status, *args, **kwargs)

        monkeypatch.setattr(subprocess.Popen, "_handle_exitstatus", exit_status)
    if case.direct:
        direct = job_run._GATE.replace('anchor = sys.platform == "darwin"', "anchor = False")
        assert direct != job_run._GATE
        monkeypatch.setattr(job_run, "_GATE", direct)

    def run() -> int:
        return job_run.run(
            [sys.executable, "-c", EXITS, str(case.exit)],
            beat=lambda: None,
            interval=60,
            log=lambda _m: None,
            setup=setup,
            teardown=lambda: shell.append("teardown"),
            started=started.append if case.gated else None,
            open_gate=open_gate if case.gated else None,
            steer=Steer(),
        )

    saved = None
    if case.broken_stderr:
        read, write = os.pipe()
        os.close(read)
        saved = os.dup(2)
        os.dup2(write, 2)
        os.close(write)
    try:
        if case.code is TypeError:
            with pytest.raises(TypeError):
                run()
        else:
            assert run() == case.code, "run returned the expected status"
    finally:
        if saved is not None:
            os.dup2(saved, 2)
            os.close(saved)
    assert calls == [True] * case.after_calls, "after ran once per own exit, never after a 127"
    assert budgets == case.budgets, "_past_budget ran once on the final status"
    assert not marker.exists(), "the argv returned after a queued signal never started"
    assert events == [
        f"{step} {n}" for n in range(1, case.keepers + 1) for step in ("start", "kill")
    ], "one keeper per launch, each killed"
    for pid in started:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert shell == ["setup", "teardown"]
    assert {signum: signal.getsignal(signum) for signum in GUARDED} == handlers, (
        "the handlers were restored"
    )


STAYS = (
    "import os, signal, sys, time\n"
    "out, term, code = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
    "def on_term(*_):\n"
    "    open(os.path.join(out, 'term'), 'w').close()\n"
    "    if term == 'exit':\n"
    "        os._exit(code)\n"
    "signal.signal(signal.SIGTERM, on_term)\n"
    "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
    "with open(os.path.join(out, 'pid'), 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "os.replace(os.path.join(out, 'pid'), os.path.join(out, 'ready'))\n"
    "end = time.monotonic() + 20\n"
    "while not os.path.exists(os.path.join(out, 'go')) and time.monotonic() < end:\n"
    "    time.sleep(0.01)\n"
    "sys.exit(code)\n"
)


class Stop(NamedTuple):
    stop: str
    term: str
    exit: int
    gated: bool
    code: int
    budgets: list[int]
    expired: bool = False
    signum: int | None = None
    after_calls: int = 0


STOPS = {
    "cancel-exit-0": Stop("cancel", "exit", 0, False, 143, [0]),
    "cancel-sigkill": Stop("cancel", "stay", 0, True, 143, [137]),
    "cancel-in-tree-end": Stop("cancel-in-tree-end", "exit", 0, False, 143, [0]),
    "budget-expired-exit-0": Stop("budget", "exit", 0, False, 143, [0], True, signal.SIGTERM),
    "budget-expired-sigkill": Stop("budget", "stay", 0, False, 137, [137], True, signal.SIGKILL),
    "forwarded-sigterm-exit-0": Stop("sigterm", "exit", 0, True, 0, [0]),
    "forwarded-sigterm-exit-code": Stop("sigterm", "exit", 42, False, 42, [42]),
    "sigint-kills-child": Stop("sigint-child", "stay", 0, True, 130, [130]),
    "sigint-parent-live-child": Stop("sigint", "stay", 7, False, 7, [7]),
    "queue-error": Stop("queue", "stay", 5, False, 5, [5]),
    "budget-zero-after-exit": Stop("budget-in-tree-end", "exit", 0, False, 0, [0]),
    "budget-zero-during-after": Stop("budget-in-after", "exit", 0, True, 0, [0], after_calls=1),
}


@pytest.mark.parametrize("case", STOPS.values(), ids=STOPS.keys())
def test_stops_do_not_call_after(
    case: Stop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    budgets: list[int] = []
    calls: list[bool] = []
    fired: list[str] = []
    late = threading.Event()
    cancel = threading.Event()
    heartbeat_stopped = threading.Event()
    ready, go, term, marker = (tmp_path / n for n in ("ready", "go", "term", "marker"))
    if case.stop.endswith(("in-tree-end", "in-after")):
        go.touch()

    def session_keeper(_env) -> Keeper:
        keeper = Keeper(1 + sum(e.startswith("start") for e in events), events)
        events.append(f"start {keeper.number}")
        return keeper

    real_past_budget = job_run._past_budget

    def past_budget(code, budget):
        budgets.append(code)
        return real_past_budget(code, budget)

    class StoppingTree(job_run.Tree):
        def end(self, log) -> None:
            super().end(log)
            if case.stop == "budget-in-tree-end":
                late.set()
            elif case.stop == "cancel-in-tree-end" and not cancel.is_set():
                cancel.set()
                assert heartbeat_stopped.wait(10), "the heartbeat saw the cancel"

    def beat() -> None:
        if cancel.is_set():
            raise JobCancelledError("cancelled")
        if fired or not ready.exists():
            return
        fired.append(case.stop)
        if case.stop == "cancel":
            raise JobCancelledError("cancelled")
        if case.stop == "queue":
            raise QueueError("the queue went away")
        if case.stop == "budget":
            late.set()
        elif case.stop in ("sigterm", "sigint"):
            os.kill(os.getpid(), signal.SIGTERM if case.stop == "sigterm" else signal.SIGINT)
        elif case.stop == "sigint-child":
            os.kill(int(ready.read_text()), signal.SIGINT)

    def log(message: str) -> None:
        if message.startswith("heartbeat stopped"):
            heartbeat_stopped.set()
            if case.stop == "queue":
                go.touch()

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            if case.stop == "budget-in-after":
                late.set()
            return [sys.executable, "-c", WRITES, str(marker)]

    for signum in GUARDED:
        if signal.getsignal(signum) is signal.SIG_IGN:
            signal.signal(signum, signal.SIG_DFL)
    handlers = {signum: signal.getsignal(signum) for signum in GUARDED}
    real_signal = signal.signal

    def spy_signal(signum, handler):
        if signum not in GUARDED or handler in handlers.values():
            return real_signal(signum, handler)

        def handled(n, frame) -> None:
            handler(n, frame)
            go.touch()

        return real_signal(signum, handled)

    monkeypatch.setattr(job_run, "_session_keeper", session_keeper)
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "_past_budget", past_budget)
    monkeypatch.setattr(job_run, "Tree", StoppingTree)
    monkeypatch.setattr(signal, "signal", spy_signal)
    budget = job_run.Budget(
        20, grace=0.3, clock=lambda: time.monotonic() + (1e6 if late.is_set() else 0)
    )

    code = job_run.run(
        [sys.executable, "-c", STAYS, str(tmp_path), case.term, str(case.exit)],
        beat=beat,
        interval=0.05,
        log=log,
        started=(lambda _pid: None) if case.gated else None,
        open_gate=(lambda _pid, open_it: open_it()) if case.gated else None,
        budget=budget,
        steer=Steer(),
    )

    assert code == case.code, "run returned the expected status"
    assert calls == [True] * case.after_calls, "after was not called after a stop"
    assert budgets == case.budgets, "_past_budget ran once on the child's status"
    assert (budget.expired, budget.signum) == (case.expired, case.signum)
    assert not marker.exists(), "nothing was relaunched"
    assert term.exists() == (case.stop in ("cancel", "budget", "sigterm")), (
        "the child got SIGTERM only from a cancel, the budget, or a forwarded SIGTERM"
    )
    assert events == ["start 1", "kill 1"], "one keeper, killed"
    with pytest.raises(ProcessLookupError):
        os.kill(int(ready.read_text()), 0)
    assert {signum: signal.getsignal(signum) for signum in GUARDED} == handlers, (
        "the handlers were restored"
    )


EXITS_9 = "import sys; open(sys.argv[1], 'w').close(); sys.exit(9)"


@pytest.mark.parametrize("stop", ["queue", "budget"])
@pytest.mark.parametrize("where", ["keeper", "popen", "spawn", "gate"])
def test_a_stop_before_the_next_command_keeps_the_last_code(
    stop: str, where: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keepers: list[int] = []
    budgets: list[int] = []
    calls: list[bool] = []
    late = threading.Event()
    failing = threading.Event()
    heartbeat_stopped = threading.Event()
    marker = tmp_path / "marker"
    gated = where not in ("keeper", "popen")

    def halt() -> None:
        if stop == "budget":
            late.set()
            return
        failing.set()
        assert heartbeat_stopped.wait(10), "the heartbeat stopped"

    def session_keeper(_env) -> Keeper:
        keepers.append(len(keepers) + 1)
        if where == "keeper" and len(keepers) == 2:
            halt()
        return Keeper(len(keepers), [])

    real_scope_prefix = job_run.scope_prefix
    prefixes: list[str] = []

    def scope_prefix(tag, env, log):
        prefixes.append(tag)
        if where == "spawn" and len(prefixes) == 2:
            halt()
        return real_scope_prefix(tag, env, log)

    class Popen(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs) -> None:
            if where == "popen" and str(marker) in args:
                halt()
            super().__init__(args, *rest, **kwargs)

    gates: list[int] = []

    def open_gate(pid: int, go) -> None:
        gates.append(pid)
        if where == "gate" and len(gates) == 2:
            halt()
        go()

    real_past_budget = job_run._past_budget

    def past_budget(code, budget):
        budgets.append(code)
        return real_past_budget(code, budget)

    def beat() -> None:
        if failing.is_set():
            raise QueueError("the queue went away")

    def log(message: str) -> None:
        if message.startswith("heartbeat stopped"):
            heartbeat_stopped.set()

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", EXITS_9, str(marker)]

    monkeypatch.setattr(job_run, "_session_keeper", session_keeper)
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", scope_prefix)
    monkeypatch.setattr(job_run, "_past_budget", past_budget)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    budget = job_run.Budget(
        20, grace=0.3, clock=lambda: time.monotonic() + (1e6 if late.is_set() else 0)
    )

    code = job_run.run(
        [sys.executable, "-c", EXITS, "23"],
        beat=beat,
        interval=0.05,
        log=log,
        started=(lambda _pid: None) if gated else None,
        open_gate=open_gate if gated else None,
        budget=budget,
        steer=Steer(),
    )

    assert code == 23, "run returned the last command's status"
    assert calls == [True], "after ran once, for the first command"
    assert budgets == [23], "_past_budget ran once on the last status"
    assert not marker.exists(), "the next command never ran"
    assert (budget.expired, budget.signum) == (False, None), "the budget was not expired"


def test_a_cancel_seen_while_the_heartbeat_stops_returns_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beating = tmp_path / "beating"
    release = threading.Event()
    calls: list[bool] = []

    def beat() -> None:
        if threading.current_thread() is threading.main_thread():
            return
        beating.touch()
        assert release.wait(10), "after released the beat"
        time.sleep(0.2)
        raise JobCancelledError("cancelled")

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            release.set()
            return "end"

    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)

    code = job_run.run(
        [
            sys.executable, "-c",
            "import os, sys, time\n"
            "while not os.path.exists(sys.argv[1]):\n"
            "    time.sleep(0.01)\n"
            "sys.exit(23)\n",
            str(beating),
        ],
        beat=beat,
        interval=0.05,
        log=lambda _m: None,
        steer=Steer(),
    )

    assert calls == [True]
    assert code == 128 + signal.SIGTERM, "a cancel seen before run returned wins"


ANCHORED_GATE = job_run._GATE.replace(
    'anchor = sys.platform == "darwin"', "anchor = True",
).replace(
    "if anchor:\n        disclaimed_exec(",
    "if anchor:\n        os.execv(sys.executable, ",
)
EXITS_7 = (
    "import os, sys\n"
    "with open(sys.argv[1] + '.tmp', 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
    "sys.exit(7)\n"
)


@pytest.mark.parametrize("when", ["before-status", "after-exit-report"])
def test_a_signal_after_the_anchored_command_exited_is_queued(
    when: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ANCHORED_GATE != job_run._GATE
    worker = tmp_path / "worker"
    marker = tmp_path / "marker"
    calls: list[bool] = []
    raised: list[str] = []

    def open_gate(_pid: int, go) -> None:
        go()
        if when != "before-status" or raised:
            return
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if worker.exists():
                try:
                    os.kill(int(worker.read_text()), 0)
                except ProcessLookupError:
                    break
            time.sleep(0.01)
        else:
            pytest.fail("the worker never exited")
        raised.append(when)
        signal.raise_signal(signal.SIGTERM)

    real_exit_wait = job_run._Exit.wait

    def exit_wait(self, timeout: float):
        code = real_exit_wait(self, timeout)
        if code is not None and when == "after-exit-report" and not raised:
            raised.append(when)
            signal.raise_signal(signal.SIGTERM)
        return code

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", WRITES, str(marker)]

    for signum in GUARDED:
        if signal.getsignal(signum) is signal.SIG_IGN:
            signal.signal(signum, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", ANCHORED_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run._Exit, "wait", exit_wait)

    code = job_run.run(
        [sys.executable, "-c", EXITS_7, str(worker)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert raised == [when]
    assert code == 128 + signal.SIGTERM, "the queued signal set the status"
    assert calls == [True], "after ran for the command's own exit"
    assert not marker.exists(), "the argv after a queued signal never started"


@pytest.mark.parametrize("first", [0, 23])
def test_a_budget_spent_inside_the_next_gate_keeps_the_last_code(
    first: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker"
    calls: list[bool] = []
    gates: list[int] = []
    reads: list[float] = []
    real_await_gate = job_run._await_gate

    def await_gate(*args):
        gates.append(len(gates) + 1)
        return real_await_gate(*args)

    def clock() -> float:
        if len(gates) < 2:
            return 0.0
        reads.append(9.99999 if not reads else 10.0)
        return reads[-1]

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", WRITES, str(marker)]

    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])
    monkeypatch.setattr(job_run, "_await_gate", await_gate)
    budget = job_run.Budget(10, clock=clock)

    code = job_run.run(
        [sys.executable, "-c", EXITS, str(first)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        budget=budget,
        steer=Steer(),
    )

    assert len(reads) > 1, "the budget ran out while the next gate waited"
    assert code == first, "run returned the last command's status"
    assert calls == [True]
    assert (budget.expired, budget.signum) == (False, None), "the budget was not expired"
    assert not marker.exists(), "the next command never ran"


def anchor_state(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]


REAPED_ANCHOR = job_run._ANCHOR.replace(
    'say(b"%d\\n" % status)',
    'os.kill(os.getpid(), signal.SIGSTOP)\nsay(b"%d\\n" % status)',
)
REAPED_ANCHOR_GATE = ANCHORED_GATE.replace(repr(job_run._ANCHOR), repr(REAPED_ANCHOR))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_after_the_anchor_reaped_its_command_is_queued(
    signum: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert REAPED_ANCHOR != job_run._ANCHOR
    assert REAPED_ANCHOR_GATE != ANCHORED_GATE
    worker = tmp_path / "worker"
    marker = tmp_path / "marker"
    anchors: list[int] = []
    calls: list[bool] = []
    raised: list[int] = []

    def open_gate(pid: int, go) -> None:
        anchors.append(pid)
        go()

    real_exit_wait = job_run._Exit.wait

    def exit_wait(self, timeout: float):
        if not raised:
            end = time.monotonic() + 10
            while time.monotonic() < end:
                if worker.exists() and anchor_state(anchors[0]) == "T":
                    with pytest.raises(ProcessLookupError):
                        os.kill(int(worker.read_text()), 0)
                    break
                time.sleep(0.01)
            else:
                pytest.fail("the anchor never stopped after reaping its command")
            raised.append(signum)
            signal.raise_signal(signum)
            os.kill(anchors[0], signal.SIGCONT)
        return real_exit_wait(self, timeout)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", WRITES, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", REAPED_ANCHOR_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])
    monkeypatch.setattr(job_run._Exit, "wait", exit_wait)

    code = job_run.run(
        [sys.executable, "-c", EXITS_7, str(worker)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert raised == [signum]
    assert code == 128 + signum, "the queued signal set the status"
    assert calls == [True], "after ran for the command's own exit"
    assert not marker.exists(), "the argv after a queued signal never started"


def test_a_signal_the_anchor_forwards_keeps_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []

    def open_gate(_pid: int, go) -> None:
        go()
        end = time.monotonic() + 10
        while not (tmp_path / "ready").exists():
            assert time.monotonic() < end, "the command started"
            time.sleep(0.01)
        signal.raise_signal(signal.SIGTERM)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return "end"

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", ANCHORED_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])

    code = job_run.run(
        [sys.executable, "-c", STAYS, str(tmp_path), "exit", "0"],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert (tmp_path / "term").exists(), "the anchor forwarded SIGTERM to the live command"
    assert code == 0, "the command's own status stands"
    assert calls == [], "after was not called after a forwarded signal"


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs waitid")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_while_the_exited_command_is_being_reaped_is_queued(
    signum: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = tmp_path / "worker"
    marker = tmp_path / "marker"
    calls: list[bool] = []
    raised: list[int] = []
    real_try_wait = subprocess.Popen._try_wait

    def try_wait(self, wait_flags):
        if not raised and EXITS_7 in self.args:
            os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
            raised.append(signum)
            signal.raise_signal(signum)
        return real_try_wait(self, wait_flags)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", WRITES, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(subprocess.Popen, "_try_wait", try_wait)

    code = job_run.run(
        [sys.executable, "-c", EXITS_7, str(worker)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        steer=Steer(),
    )

    assert raised == [signum]
    assert code == 128 + signum, "the queued signal set the status"
    assert calls == [True], "after ran for the command's own exit"
    assert not marker.exists(), "the argv after a queued signal never started"


@pytest.mark.parametrize("stop", ["queue", "signal"])
def test_a_stop_while_the_last_gate_reads_the_budget_keeps_that_argv_from_starting(
    stop: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker"
    calls: list[bool] = []
    gates: list[int] = []
    armed = threading.Event()
    failing = threading.Event()
    heartbeat_stopped = threading.Event()

    def clock() -> float:
        if armed.is_set():
            armed.clear()
            if stop == "queue":
                failing.set()
                assert heartbeat_stopped.wait(10), "the heartbeat stopped"
            else:
                signal.raise_signal(signal.SIGINT)
        return time.monotonic()

    def beat() -> None:
        if failing.is_set():
            raise QueueError("the queue went away")

    def log(message: str) -> None:
        if message.startswith("heartbeat stopped"):
            heartbeat_stopped.set()

    def open_gate(pid: int, go) -> None:
        gates.append(pid)
        if len(gates) == 2:
            armed.set()
        go()

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", EXITS_9, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])
    budget = job_run.Budget(60, clock=clock)

    code = job_run.run(
        [sys.executable, "-c", EXITS, "23"],
        beat=beat,
        interval=0.05,
        log=log,
        started=lambda _pid: None,
        open_gate=open_gate,
        budget=budget,
        steer=Steer(),
    )

    assert len(gates) == 2 and not armed.is_set(), "the stop came inside the second gate"
    assert code == (23 if stop == "queue" else 128 + signal.SIGINT)
    assert calls == [True], "after ran once, for the first command"
    assert not marker.exists(), "the gated argv never started"
    assert (budget.expired, budget.signum) == (False, None), "the budget was not expired"


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs waitid")
@pytest.mark.parametrize("first", [0, 23])
def test_a_budget_read_after_the_command_exited_keeps_its_code(
    first: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "release"
    marker = tmp_path / "marker"
    workers: list[int] = []
    calls: list[bool] = []
    armed = threading.Event()
    statuses: list[int] = []

    def clock() -> float:
        if not armed.is_set() or statuses:
            return 10.0 if statuses else 0.0
        release.touch()
        statuses.append(os.waitid(os.P_PID, workers[0], os.WEXITED | os.WNOWAIT).si_status)
        return 10.0

    real_exit_wait = job_run._Exit.wait

    def exit_wait(self, timeout: float):
        code = real_exit_wait(self, timeout)
        if code is None and timeout > 0:
            armed.set()
        return code

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", WRITES, str(marker)]

    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])
    monkeypatch.setattr(job_run._Exit, "wait", exit_wait)
    budget = job_run.Budget(10, grace=0.3, clock=clock)

    code = job_run.run(
        [
            sys.executable, "-c",
            "import os, sys, time\n"
            "while not os.path.exists(sys.argv[1]):\n"
            "    time.sleep(0.01)\n"
            "sys.exit(int(sys.argv[2]))\n",
            str(release), str(first),
        ],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=workers.append,
        budget=budget,
        steer=Steer(),
    )

    assert statuses == [first], "the command exited before the budget read that spent it"
    assert code == first, "run returned the command's own status"
    assert (budget.expired, budget.signum) == (False, None), "the budget was not expired"
    assert calls == [], "a spent budget stopped the run before after"
    assert not marker.exists()


NO_WAITID_GATE = ANCHORED_GATE.replace(
    repr(job_run._ANCHOR),
    repr(job_run._ANCHOR.replace("import os, signal, subprocess, sys, time\n",
                                 "import os, signal, subprocess, sys, time\ndel os.waitid\n")),
)


@pytest.mark.parametrize("steered", [False, True])
def test_the_anchor_forwards_sigterm_without_waitid(
    steered: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert NO_WAITID_GATE != ANCHORED_GATE
    calls: list[bool] = []
    workers: list[int] = []

    def signal_the_worker_once_ready() -> None:
        end = time.monotonic() + 10
        while not (workers and (tmp_path / "ready").exists()):
            if time.monotonic() >= end:
                return
            time.sleep(0.01)
        os.kill(workers[0], signal.SIGTERM)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return "end"

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", NO_WAITID_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])
    sender = threading.Thread(target=signal_the_worker_once_ready, daemon=True)
    sender.start()

    code = job_run.run(
        [sys.executable, "-c", STAYS, str(tmp_path), "exit", "0"],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=workers.append,
        steer=Steer() if steered else None,
    )
    sender.join(5)

    assert (tmp_path / "term").exists(), "the anchor forwarded SIGTERM to the command"
    assert code == 0, "the command's own status stands"
    assert calls == [], "after was not called after a forwarded signal"


STOPPED_ANCHOR_GATE = ANCHORED_GATE.replace(
    repr(job_run._ANCHOR),
    repr(job_run._ANCHOR.replace(
        '\nsay(b"s")\n', '\nos.kill(os.getpid(), signal.SIGSTOP)\nsay(b"s")\n'
    )),
)
WAITS_7 = (
    "import os, signal, sys, time\n"
    "out = sys.argv[1]\n"
    "signal.signal(signal.SIGINT, lambda *_: open(os.path.join(out, 'int'), 'w').close())\n"
    "with open(os.path.join(out, 'pid'), 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "os.replace(os.path.join(out, 'pid'), os.path.join(out, 'ready'))\n"
    "end = time.monotonic() + 20\n"
    "while not os.path.exists(os.path.join(out, 'go')) and time.monotonic() < end:\n"
    "    time.sleep(0.01)\n"
    "sys.exit(7)\n"
)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_signal_while_the_anchor_starts_keeps_its_report_framed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert STOPPED_ANCHOR_GATE != ANCHORED_GATE
    calls: list[bool] = []
    first: list[bytes] = []
    opened = threading.Event()

    def wait_for(check, what: str) -> None:
        end = time.monotonic() + 10
        while not check():
            assert time.monotonic() < end, what
            time.sleep(0.01)

    def open_gate(anchor: int, go) -> None:
        go()
        wait_for(lambda: (tmp_path / "ready").exists() and anchor_state(anchor) == "T",
                 "the anchor stopped before saying it started the command")
        os.kill(int((tmp_path / "ready").read_text()), signal.SIGINT)
        wait_for((tmp_path / "int").exists, "the command handled SIGINT")
        os.kill(anchor, signal.SIGINT)
        os.kill(anchor, signal.SIGCONT)
        opened.set()

    real_read = os.read

    def read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        if opened.is_set() and not first and n == 1:
            first.append(chunk)
            (tmp_path / "go").touch()
        return chunk

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return "end"

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", STOPPED_ANCHOR_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])
    monkeypatch.setattr(os, "read", read)
    budget = job_run.Budget(5, grace=0.1)

    code = job_run.run(
        [sys.executable, "-c", WAITS_7, str(tmp_path)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        budget=budget,
        steer=Steer(),
    )

    assert first == [b"s"], "the anchor said it started the command before any f"
    assert code == 7, "the command's own status stands"
    assert not budget.expired
    assert calls == [], "after was not called after a signal the live command got"


GO_WRITE = next(
    number for number, line in enumerate(Path(job_run.__file__).read_text().splitlines(), 1)
    if 'os.write(gate, b"go\\n")' in line
)


def test_a_signal_just_before_the_go_write_keeps_that_argv_from_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker"
    calls: list[bool] = []
    gates: list[int] = []
    raised: list[int] = []

    def line_hook(frame, event: str, _arg):
        if event == "line" and frame.f_lineno == GO_WRITE and len(gates) == 2 and not raised:
            raised.append(frame.f_lineno)
            signal.raise_signal(signal.SIGINT)
        return line_hook

    def call_hook(frame, event: str, _arg):
        if event == "call" and frame.f_code.co_name == "go" and frame.f_code.co_filename == job_run.__file__:
            return line_hook
        return None

    def open_gate(pid: int, go) -> None:
        gates.append(pid)
        previous = sys.gettrace()
        sys.settrace(call_hook)
        try:
            go()
        finally:
            sys.settrace(previous)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", EXITS_9, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])

    code = job_run.run(
        [sys.executable, "-c", EXITS, "23"],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert raised == [GO_WRITE], "SIGINT came while the second gate was still shut"
    assert code == 128 + signal.SIGINT
    assert calls == [True], "after ran once, for the first command"
    assert not marker.exists(), "the gated argv never started"


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs waitid")
def test_a_sigint_to_the_runner_while_the_command_starts_keeps_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker"
    calls: list[bool] = []
    exits: list[int] = []

    def open_gate(pid: int, go) -> None:
        go()
        end = time.monotonic() + 10
        while not (tmp_path / "ready").exists():
            assert time.monotonic() < end, "the command started"
            time.sleep(0.01)
        assert os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
        signal.raise_signal(signal.SIGINT)
        (tmp_path / "go").touch()
        exits.append(os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT).si_status)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", EXITS_9, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)

    code = job_run.run(
        [sys.executable, "-c", WAITS_7, str(tmp_path)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert exits == [7], "the command exited 7 before the runner read its report"
    assert code == 7, "the command's own status stands"
    assert calls == [], "after was not called after a SIGINT the live command got"
    assert not marker.exists()


def test_a_sigint_to_the_runner_while_the_anchored_command_runs_keeps_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker"
    calls: list[bool] = []

    def gone(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def open_gate(_anchor: int, go) -> None:
        go()
        end = time.monotonic() + 10
        while not (tmp_path / "ready").exists():
            assert time.monotonic() < end, "the command started"
            time.sleep(0.01)
        command = int((tmp_path / "ready").read_text())
        assert not gone(command), "the command was alive for the signal"
        os.kill(os.getpid(), signal.SIGINT)
        (tmp_path / "go").touch()
        while not gone(command):
            assert time.monotonic() < end, "the command exited"
            time.sleep(0.01)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", EXITS_9, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", ANCHORED_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])

    code = job_run.run(
        [sys.executable, "-c", WAITS_7, str(tmp_path)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert code == 7, "the command's own status stands"
    assert calls == [], "after was not called after a SIGINT the live command got"
    assert not marker.exists(), "nothing was relaunched"


def held_anchor_gate(anchor: str, out: Path) -> str:
    return ANCHORED_GATE.replace(repr(job_run._ANCHOR), repr(anchor.replace(
        "def forward(signum, frame):\n",
        "def forward(signum, frame):\n"
        "    _forward(signum, frame)\n"
        f"    open(os.path.join({str(out)!r}, 'handled'), 'w').close()\n"
        "\n"
        "def _forward(signum, frame):\n",
    )))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_signal_the_anchor_gets_before_it_reports_the_start_keeps_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = job_run._ANCHOR.replace(
        '\nsay(b"s")\n',
        f"\nopen(os.path.join({str(tmp_path)!r}, 'held'), 'w').close()\n"
        f"while not os.path.exists(os.path.join({str(tmp_path)!r}, 'permit')):\n"
        "    time.sleep(0.01)\n"
        'say(b"s")\n',
    )
    assert held != job_run._ANCHOR
    gate = held_anchor_gate(held, tmp_path)
    marker = tmp_path / "marker"
    calls: list[bool] = []

    def wait_for(check, what: str) -> None:
        end = time.monotonic() + 10
        while not check():
            assert time.monotonic() < end, what
            time.sleep(0.01)

    def open_gate(anchor: int, go) -> None:
        go()
        wait_for(lambda: (tmp_path / "held").exists() and (tmp_path / "ready").exists(),
                 "the anchor started the command and held its report")
        command = int((tmp_path / "ready").read_text())
        os.kill(command, signal.SIGINT)
        os.kill(anchor, signal.SIGINT)
        wait_for(lambda: (tmp_path / "int").exists() and (tmp_path / "handled").exists(),
                 "the command and the anchor handled SIGINT")
        assert anchor_state(command) != "Z", "the command was alive for the signal"
        (tmp_path / "go").touch()
        wait_for(lambda: anchor_state(command) == "Z", "the command exited")
        (tmp_path / "permit").touch()

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", EXITS_9, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", gate)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])

    code = job_run.run(
        [sys.executable, "-c", WAITS_7, str(tmp_path)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert code == 7, "the command's own status stands"
    assert calls == [], "after was not called after a signal the live command got"
    assert not marker.exists()


HANDLES_TERM = (
    "import os, signal, sys, time\n"
    "out = sys.argv[1]\n"
    "def term(*_):\n"
    "    open(os.path.join(out, 'term'), 'w').close()\n"
    "    sys.exit(0)\n"
    "signal.signal(signal.SIGTERM, term)\n"
    "open(os.path.join(out, 'ready'), 'w').close()\n"
    "time.sleep(20)\n"
    "sys.exit(5)\n"
)


def test_a_sigterm_the_anchor_gets_before_its_command_exists_keeps_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    anchor = job_run._ANCHOR.replace(
        "    child = subprocess.Popen(sys.argv[2:])\n",
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "    child = subprocess.Popen(sys.argv[2:])\n",
    ).replace(
        "\nfor signum in before_child:\n",
        f"\nwhile not os.path.exists(os.path.join({str(tmp_path)!r}, 'ready')):\n"
        "    time.sleep(0.01)\n"
        "for signum in before_child:\n",
    )
    assert anchor.count(str(tmp_path)) == 1 and "os.kill(os.getpid(), signal.SIGTERM)" in anchor
    marker = tmp_path / "marker"
    calls: list[bool] = []

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", EXITS_9, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", ANCHORED_GATE.replace(repr(job_run._ANCHOR), repr(anchor)))
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])

    code = job_run.run(
        [sys.executable, "-c", HANDLES_TERM, str(tmp_path)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        steer=Steer(),
    )

    assert (tmp_path / "term").exists(), "the anchor forwarded SIGTERM to its command"
    assert code == 0, "the command's own status stands"
    assert calls == [], "after was not called after a forwarded signal"
    assert not marker.exists(), "nothing was relaunched"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_to_the_runner_while_the_anchored_command_lives_keeps_its_code(
    signum: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker"
    calls: list[bool] = []

    def wait_for(check, what: str) -> None:
        end = time.monotonic() + 10
        while not check():
            assert time.monotonic() < end, what
            time.sleep(0.01)

    def open_gate(anchor: int, go) -> None:
        go()
        wait_for((tmp_path / "ready").exists, "the command started")
        command = int((tmp_path / "ready").read_text())
        os.kill(anchor, signal.SIGSTOP)
        wait_for(lambda: anchor_state(anchor) == "T", "the anchor stopped")
        assert anchor_state(command) not in ("Z", "X"), "the command is alive"
        os.kill(os.getpid(), signum)
        (tmp_path / "go").touch()
        wait_for(lambda: anchor_state(command) == "Z", "the command exited")
        os.kill(anchor, signal.SIGCONT)
        wait_for(lambda: not Path(f"/proc/{command}").exists(), "the anchor reaped the command")

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", WRITES, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    monkeypatch.setattr(job_run, "_GATE", ANCHORED_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])

    code = job_run.run(
        [sys.executable, "-c", WAITS_7, str(tmp_path)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert code == 7, "the command's own status stands"
    assert calls == [], "after was not called after a signal the live command was alive for"
    assert not marker.exists(), "the next argv never started"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("anchored", [False, True], ids=["direct", "anchored"])
def test_a_signal_caught_while_the_command_lives_keeps_its_code_once_it_exits_before_the_handler(
    anchored: bool, signum: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker"
    calls: list[bool] = []
    held: list[str] = []

    def wait_for(check, what: str) -> None:
        end = time.monotonic() + 10
        while not check():
            assert time.monotonic() < end, what
            time.sleep(0.01)

    def open_gate(pid: int, go) -> None:
        go()
        wait_for((tmp_path / "ready").exists, "the command started")
        command = int((tmp_path / "ready").read_text())
        if anchored:
            os.kill(pid, signal.SIGSTOP)
            wait_for(lambda: anchor_state(pid) == "T", "the anchor stopped")
        assert anchor_state(command) not in ("Z", "X"), "the command is alive"

        def hold(frame, event: str, _arg) -> None:
            if event == "call" and frame.f_code.co_name == "on_signal":
                sys.setprofile(None)
                (tmp_path / "go").touch()
                wait_for(lambda: anchor_state(command) == "Z", "the command exited")
                held.append(anchor_state(command))

        sys.setprofile(hold)
        try:
            os.kill(os.getpid(), signum)
        finally:
            sys.setprofile(None)
        if anchored:
            os.kill(pid, signal.SIGCONT)

    class Steer(AfterOnly):
        def after(self, by_itself: bool):
            calls.append(by_itself)
            return [sys.executable, "-c", WRITES, str(marker)]

    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    if anchored:
        monkeypatch.setattr(job_run, "_GATE", ANCHORED_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])

    code = job_run.run(
        [sys.executable, "-c", WAITS_7, str(tmp_path)],
        beat=lambda: None,
        interval=60,
        log=lambda _m: None,
        started=lambda _pid: None,
        open_gate=open_gate,
        steer=Steer(),
    )

    assert held == ["Z"], "the command exited after the signal was caught, before its handler ran"
    assert (code, calls) == (7, []), "the command's own status stands and after was not called"
    assert not marker.exists(), "the next argv never started"


class Scripted:
    def __init__(
        self,
        poll_seconds: object,
        tick: Callable[[], object],
        afters: tuple[object, ...] = ("end",),
        idle: Callable[[], object] = lambda: "paused",
    ):
        self.poll_seconds = poll_seconds
        self._tick = tick
        self._idle = idle
        self._afters = list(afters)
        self.ticks: list[tuple[float, object]] = []
        self.idles: list[tuple[float, object]] = []
        self.afters: list[float] = []
        self.by_itself: list[bool] = []

    def tick(self) -> object:
        answer = self._tick()
        self.ticks.append((time.monotonic(), answer))
        return answer

    def idle(self) -> object:
        at = time.monotonic()
        answer = self._idle()
        self.idles.append((at, answer))
        return answer

    def after(self, by_itself: bool) -> object:
        self.afters.append(time.monotonic())
        self.by_itself.append(by_itself)
        return self._afters.pop(0) if len(self._afters) > 1 else self._afters[0]


@pytest.mark.parametrize(
    ("script", "fewest", "most"),
    [
        ("import sys, time; time.sleep(1.0); sys.exit(5)", 3, 6),
        ("import sys; sys.exit(5)", 0, 0),
    ],
    ids=["sleeps", "exits-at-once"],
)
def test_tick_runs_about_once_every_poll_seconds(
    script: str, fewest: int, most: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    steer = Scripted(0.2, lambda: "keep")

    code = job_run.run(
        [sys.executable, "-c", script], beat=lambda: None, interval=1.0, log=lambda _m: None, steer=steer,
    )

    times = [at for at, _ in steer.ticks]
    assert code == 5
    assert fewest <= len(times) <= most, f"ticked {len(times)} times"
    assert all(b - a >= 0.15 for a, b in zip(times, times[1:])), f"tick gaps {times}"
    assert len(steer.afters) == 1
    assert all(at < steer.afters[0] for at in times), "no tick once the command had exited"


def test_a_tick_cancel_stops_the_child_without_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready"
    lines: list[str] = []
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    budget = job_run.Budget(60, grace=0.3)
    steer = Scripted(0.05, lambda: "cancel" if ready.exists() else "keep")

    code = job_run.run(
        [
            sys.executable, "-c",
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "open(sys.argv[1], 'w').close()\n"
            "time.sleep(30)\n",
            str(ready),
        ],
        beat=lambda: None,
        interval=1.0,
        log=lines.append,
        budget=budget,
        steer=steer,
    )

    log = "\n".join(lines)
    assert code == 128 + signal.SIGTERM
    assert "job cancelled; stopping" in log and "ignored SIGTERM" in log, log
    assert steer.afters == [], "after was never called"
    assert [answer for _, answer in steer.ticks].count("cancel") == 1
    assert steer.ticks[-1][1] == "cancel", "no tick after the cancel, through a grace of six polls"
    assert budget.expired is False


class NoPoll:
    def tick(self) -> str:
        return "keep"

    def idle(self) -> str:
        return "paused"

    def after(self, by_itself: bool) -> str:
        return "end"


@pytest.mark.parametrize(
    "poll_seconds", ["missing", 0, -1, float("nan"), float("inf"), True, "1"],
)
def test_poll_seconds_is_checked_before_the_first_beat(poll_seconds: object, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    beats: list[None] = []
    steer = NoPoll() if poll_seconds == "missing" else Scripted(poll_seconds, lambda: "keep")

    with pytest.raises(ValueError, match="steer.poll_seconds must be a finite number of seconds above 0"):
        job_run.run(
            [sys.executable, "-c", WRITES, str(marker)],
            beat=lambda: beats.append(None),
            interval=1.0,
            log=lambda _m: None,
            steer=steer,
        )

    assert beats == []
    assert not marker.exists(), "the command never ran"


@pytest.mark.parametrize("answer", ["bogus", None])
def test_a_bad_tick_answer_raises_type_error(
    answer: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "pid"
    torn: list[str] = []
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)
    steer = Scripted(0.05, lambda: answer if pidfile.exists() else "keep")

    with pytest.raises(TypeError, match="not 'keep', 'stop' or 'cancel'"):
        job_run.run(
            [
                sys.executable, "-c",
                "import os, sys, time\n"
                "with open(sys.argv[1] + '.tmp', 'w') as f:\n"
                "    f.write(str(os.getpid()))\n"
                "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
                "time.sleep(30)\n",
                str(pidfile),
            ],
            beat=lambda: None,
            interval=1.0,
            log=lambda _m: None,
            teardown=lambda: torn.append("teardown"),
            steer=steer,
        )

    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    assert torn == ["teardown"]
    assert steer.afters == []


STOPPABLE = (
    "import os, signal, sys, time\n"
    "if sys.argv[2] == 'ignore':\n"
    "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "elif sys.argv[2].startswith('exit:'):\n"
    "    signal.signal(signal.SIGTERM, lambda *_: os._exit(int(sys.argv[2][5:])))\n"
    "with open(sys.argv[1] + '.tmp', 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
    "time.sleep(30)\n"
)


def steer_gate(gate: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for guarded in GUARDED:
        if signal.getsignal(guarded) is signal.SIG_IGN:
            signal.signal(guarded, signal.SIG_DFL)
    if gate == "anchored":
        monkeypatch.setattr(job_run, "_GATE", ANCHORED_GATE)
    monkeypatch.setattr(job_run, "_session_keeper", lambda _env: Keeper(1, []))
    monkeypatch.setattr(job_run, "_subreaper", lambda _on: False)


def stop_once_ready(*ready: Path) -> Callable[[], str]:
    left = list(ready)

    def tick() -> str:
        if left and left[0].exists():
            left.pop(0)
            return "stop"
        return "keep"

    return tick


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.parametrize("on_term", ["exits", "ignores"])
@pytest.mark.parametrize("gate", ["plain", "anchored"])
def test_a_tick_stop_stops_the_child_and_calls_after_false(
    gate: str, on_term: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready"
    lines: list[str] = []
    steer_gate(gate, monkeypatch)
    budget = job_run.Budget(60, grace=0.3)
    steer = Scripted(0.05, stop_once_ready(ready))

    code = job_run.run(
        [sys.executable, "-c", STOPPABLE, str(ready), "ignore" if on_term == "ignores" else "default"],
        beat=lambda: None,
        interval=1.0,
        log=lines.append,
        budget=budget,
        steer=steer,
    )

    log = "\n".join(lines)
    assert "steer: stopping" in log, log
    assert ("ignored SIGTERM" in log) == (on_term == "ignores"), log
    assert (budget.expired, budget.signum) == (False, None), "the stop did not mark the budget"
    assert steer.by_itself == [False], "after was asked once, for a stopped command"
    assert [answer for _, answer in steer.ticks].count("stop") == 1
    assert steer.ticks[-1][1] == "stop", "no tick after the stop"
    assert gone(int(ready.read_text())), "the stopped command is gone"
    assert code == 128 + signal.SIGTERM


EXITS_4_ON_GO = (
    "import os, sys, time\n"
    "with open(sys.argv[1] + '.tmp', 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
    "end = time.monotonic() + 20\n"
    "while not os.path.exists(sys.argv[1] + '.go') and time.monotonic() < end:\n"
    "    time.sleep(0.01)\n"
    "sys.exit(4)\n"
)


@pytest.mark.parametrize("gate", ["plain", "anchored"])
def test_a_child_that_exits_in_the_stop_poll_counts_as_stopped(
    gate: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready"
    lines: list[str] = []
    steer_gate(gate, monkeypatch)

    def tick() -> str:
        if not ready.exists():
            return "keep"
        pid = int(ready.read_text())
        Path(f"{ready}.go").touch()
        if gate == "plain":
            exited_unreaped(pid)
            return "stop"
        end = time.monotonic() + 10
        while not gone(pid):
            assert time.monotonic() < end, "the command exited"
            time.sleep(0.01)
        return "stop"

    steer = Scripted(0.05, tick)

    code = job_run.run(
        [sys.executable, "-c", EXITS_4_ON_GO, str(ready)],
        beat=lambda: None,
        interval=1.0,
        log=lines.append,
        steer=steer,
    )

    assert steer.by_itself == [False], "after kept the stop's answer"
    assert code == 128 + signal.SIGTERM, "the stopped command's 4 is not the run's code"
    if gate == "plain":
        assert "steer: stopping" not in "\n".join(lines), "nothing was sent to an exited command"


@pytest.mark.parametrize("gate", ["plain", "anchored"])
def test_a_runner_signal_during_a_stop_halts_the_run(
    gate: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready"
    raised: list[int] = []
    steer_gate(gate, monkeypatch)

    def tick() -> str:
        if not ready.exists():
            return "keep"
        raised.append(signal.SIGHUP)
        signal.raise_signal(signal.SIGHUP)
        return "stop"

    steer = Scripted(0.05, tick, (["true"], "end"))

    code = job_run.run(
        [sys.executable, "-c", STOPPABLE, str(ready), "ignore"],
        beat=lambda: None,
        interval=1.0,
        log=lambda _m: None,
        budget=job_run.Budget(60, grace=5),
        steer=steer,
    )

    assert raised == [signal.SIGHUP]
    assert steer.by_itself == [], "after was not called after a signal the live command got"
    assert code == 128 + signal.SIGHUP


class Child(NamedTuple):
    stopped: bool
    code: int


@pytest.mark.parametrize(
    ("children", "expected"),
    [
        ((Child(True, 0), Child(False, 7)), 7),
        ((Child(True, 9),), 128 + signal.SIGTERM),
        ((Child(False, 3), Child(True, 0)), 3),
        ((Child(True, 0), Child(True, 0)), 128 + signal.SIGTERM),
    ],
    ids=["stopped-0-then-exits-7", "stopped-9", "exits-3-then-stopped-0", "both-stopped-0"],
)
def test_a_stopped_child_code_never_becomes_the_run_code(
    children: tuple[Child, ...], expected: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steer_gate("plain", monkeypatch)
    argvs = [
        [sys.executable, "-c", STOPPABLE, str(tmp_path / f"ready{n}"), f"exit:{child.code}"]
        if child.stopped else [sys.executable, "-c", EXITS, str(child.code)]
        for n, child in enumerate(children)
    ]
    steer = Scripted(
        0.05,
        stop_once_ready(*(tmp_path / f"ready{n}" for n, child in enumerate(children) if child.stopped)),
        (*argvs[1:], "end"),
    )

    code = job_run.run(argvs[0], beat=lambda: None, interval=1.0, log=lambda _m: None, steer=steer)

    assert steer.by_itself == [not child.stopped for child in children]
    assert code == expected


RECORDS = (
    "import sys, time\n"
    "with open(sys.argv[1], 'a') as f:\n"
    "    f.write(f'{time.monotonic()}\\n')\n"
    "sys.exit(int(sys.argv[2]))\n"
)


def records(runs: Path) -> list[float]:
    return [float(line) for line in runs.read_text().split()] if runs.exists() else []


def test_a_pause_polls_idle_until_it_returns_the_next_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    steer_gate("plain", monkeypatch)
    answers: list[object] = ["paused", "paused", [sys.executable, "-c", RECORDS, str(runs), "5"]]
    steer = Scripted(0.2, lambda: "keep", ("paused", "end"), idle=lambda: answers.pop(0))

    code = job_run.run(
        [sys.executable, "-c", RECORDS, str(runs), "0"],
        beat=lambda: None, interval=1.0, log=lambda _m: None, steer=steer,
    )

    idles = [at for at, _ in steer.idles]
    starts = records(runs)
    assert code == 5, "the relaunched command's status is the run's"
    assert steer.by_itself == [True, True]
    assert len(idles) == 3 and len(starts) == 2
    gaps = [b - a for a, b in zip([steer.afters[0], *idles], idles)]
    assert all(gap >= 0.15 for gap in gaps), f"idle gaps {gaps}"
    assert starts[1] > idles[2], "the next command started only once idle returned it"


@pytest.mark.parametrize("by", ["heartbeat", "idle"])
def test_a_cancel_while_paused_returns_sigterm(
    by: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    cancelled_at: list[float] = []
    steer_gate("plain", monkeypatch)

    def beat() -> None:
        if by == "heartbeat" and steer.by_itself:
            cancelled_at.append(time.monotonic())
            raise JobCancelledError("cancelled")

    def idle() -> str:
        if by == "idle" and len(steer.idles) == 1:
            return "cancel"
        return "paused"

    steer = Scripted(0.05, lambda: "keep", ("paused",), idle=idle)
    budget = job_run.Budget(60)

    code = job_run.run(
        [sys.executable, "-c", RECORDS, str(runs), "5"],
        beat=beat, interval=0.05, log=lambda _m: None, budget=budget, steer=steer,
    )

    assert code == 128 + signal.SIGTERM
    assert len(records(runs)) == 1
    assert budget.expired is False
    if by == "idle":
        assert [answer for _, answer in steer.idles] == ["paused", "cancel"], "no idle after the cancel"
    else:
        assert all(at < cancelled_at[0] + 0.02 for at, _ in steer.idles), "no idle after the cancel"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_while_paused_returns_its_code(
    signum: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    lines: list[str] = []
    steer_gate("plain", monkeypatch)

    def idle() -> str:
        if len(steer.idles) == 1:
            signal.raise_signal(signum)
        return "paused"

    steer = Scripted(0.05, lambda: "keep", ("paused",), idle=idle)

    code = job_run.run(
        [sys.executable, "-c", RECORDS, str(runs), "0"],
        beat=lambda: None, interval=1.0, log=lines.append, steer=steer,
    )

    assert code == 128 + signum
    assert f"got signal {signum}" in "\n".join(lines), lines
    assert len(steer.idles) == 2, "no idle once the signal arrived"
    assert len(records(runs)) == 1


@pytest.mark.parametrize(("first", "expected"), [("exits", 5), ("stopped", 128 + signal.SIGTERM)])
def test_a_heartbeat_ended_while_paused_keeps_the_last_code(
    first: str, expected: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready"
    lines: list[str] = []
    steer_gate("plain", monkeypatch)

    def beat() -> None:
        if steer.by_itself:
            raise QueueError("job is finished")

    steer = Scripted(0.05, stop_once_ready(ready), ("paused",))
    budget = job_run.Budget(60, grace=0.3)
    argv = (
        [sys.executable, "-c", EXITS, "5"] if first == "exits"
        else [sys.executable, "-c", STOPPABLE, str(ready), "exit:9"]
    )

    code = job_run.run(argv, beat=beat, interval=0.05, log=lines.append, budget=budget, steer=steer)

    assert code == expected
    assert steer.by_itself == [first == "exits"]
    assert "not starting: the run was stopped" in "\n".join(lines), lines
    assert budget.expired is False


def test_a_pause_past_its_credit_expires_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    lines: list[str] = []
    steer_gate("plain", monkeypatch)
    monkeypatch.setattr(job_run, "scope_prefix", lambda _tag, _env, _log: [])
    budget = job_run.Budget(1.0, max_pause_seconds=0.3)

    class Pauses(Scripted):
        def after(self, by_itself: bool) -> object:
            budget.pause()
            return super().after(by_itself)

    steer = Pauses(0.1, lambda: "keep", ("paused",))
    began = time.monotonic()

    code = job_run.run(
        [sys.executable, "-c", RECORDS, str(runs), "5"],
        beat=lambda: None, interval=1.0, log=lines.append, budget=budget, steer=steer,
    )

    took = time.monotonic() - began
    assert code == 128 + signal.SIGTERM, "the expired budget overrides the command's 5"
    assert (budget.expired, budget.signum) == (True, signal.SIGTERM)
    assert 1.0 < took < 2.5, f"the pause credit extended the budget; took {took:.2f}s"
    assert "stopping while paused" in "\n".join(lines), lines
    assert len(records(runs)) == 1


def test_a_stopped_child_can_pause_then_relaunch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready"
    runs = tmp_path / "runs"
    steer_gate("plain", monkeypatch)
    answers: list[object] = ["paused", [sys.executable, "-c", RECORDS, str(runs), "5"]]
    steer = Scripted(0.05, stop_once_ready(ready), ("paused", "end"), idle=lambda: answers.pop(0))

    code = job_run.run(
        [sys.executable, "-c", STOPPABLE, str(ready), "exit:9"],
        beat=lambda: None, interval=1.0, log=lambda _m: None, steer=steer,
    )

    assert steer.by_itself == [False, True]
    assert len(records(runs)) == 1
    assert code == 5, "the relaunched command's status replaces the stopped one's"


@pytest.mark.parametrize("answer", ["end", "keep", "stop", [], [1], None])
def test_a_bad_idle_answer_raises_type_error(
    answer: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    torn: list[str] = []
    steer_gate("plain", monkeypatch)
    steer = Scripted(0.05, lambda: "keep", ("paused",), idle=lambda: answer)

    with pytest.raises(TypeError, match="not an argv, 'paused' or 'cancel'"):
        job_run.run(
            [sys.executable, "-c", RECORDS, str(runs), "0"],
            beat=lambda: None, interval=1.0, log=lambda _m: None,
            teardown=lambda: torn.append("teardown"), steer=steer,
        )

    assert torn == ["teardown"]
    assert len(records(runs)) == 1


FAKE_HARNESS = (
    "import json, os, sys, time\n"
    "if sys.argv[1:] == ['--version']:\n"
    "    sys.exit(0)\n"
    "log = os.environ['FAKE_LOG']\n"
    "launch = 1 + (sum(1 for _ in open(log)) if os.path.exists(log) else 0)\n"
    "st = os.fstat(0)\n"
    "with open(log, 'a') as f:\n"
    "    f.write(json.dumps({'argv': [os.path.basename(sys.argv[0]), *sys.argv[1:]],\n"
    "        'stdin': [st.st_dev, st.st_ino], 'launch': launch, 'pid': os.getpid()}) + '\\n')\n"
    "cursor = os.path.basename(sys.argv[0]) == 'cursor-agent'\n"
    "handoff = f'ORCH-HANDOFF: {launch}'\n"
    "lines = [] if os.environ.get('FAKE_NO_INIT') else [\n"
    "    {'type': 'system', 'subtype': 'init', 'session_id': 'S-1'} if cursor\n"
    "    else {'event': 'init', 'init': {}, 'conversation_id': 'C-1'}]\n"
    "lines.append({'type': 'fake_marker', 'launch': launch})\n"
    "result = ({'type': 'result', 'delta': True, 'result': handoff} if cursor\n"
    "    else {'event': 'result', 'delta': True, 'result': {'response': handoff}})\n"
    "lines = [*lines, result] if launch == 1 else [result, *lines]\n"
    "for line in lines:\n"
    "    print(json.dumps(line), flush=True)\n"
    "if 'quick' not in sys.argv[-1]:\n"
    "    time.sleep(60)\n"
)

HARNESSES = {
    "cursor": ("cursor-agent", "-p", "--output-format", "stream-json", "--force", "go"),
    "gemini": ("agy", "-p", "--output-format", "stream-json", "go"),
}

Ready = Callable[[str, list[str]], bool]


@pytest.fixture
def stdin_pipe():
    read, write = os.pipe()
    saved = os.dup(0)
    os.dup2(read, 0)
    try:
        yield os.fstat(0)
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read, write):
            os.close(fd)


class SteeredRun(NamedTuple):
    code: int
    launches: list[dict]
    acks: list[tuple[str, str] | None]
    replay: list[dict]
    events: str
    out: str
    budget: list[str]


def steered_run(
    harness: str, script: list[tuple[Ready, str, str | None]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SteeredRun:
    spool, launches, bin_dir = tmp_path / "spool", tmp_path / "launches.jsonl", tmp_path / "bin"
    spool.mkdir(mode=0o700)
    bin_dir.mkdir()
    for name in ("cursor-agent", "agy"):
        (bin_dir / name).write_text(f"#!{sys.executable}\n{FAKE_HARNESS}")
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(launches))
    steer_gate("plain", monkeypatch)
    session, _, out, _ = _session(tmp_path, harness=harness)
    budget_log: list[tuple] = []
    sent: list[SteerRequest] = []
    left = list(script)
    real_poll = steer_loop.poll_requests

    def poll(spool_dir: Path, job_id: str) -> list[SteerRequest]:
        if left and left[0][0](out.getvalue().decode(), [entry[0] for entry in budget_log]):
            _, op, text = left.pop(0)
            sent.append(new_request(job_id, op, "alice", text=text))
            enqueue_request(spool_dir, sent[-1])
        return real_poll(spool_dir, job_id)

    monkeypatch.setattr(steer_loop, "poll_requests", poll)
    argv = HARNESSES[harness]
    loop = SteerLoop(
        spool, "job-abc", resume_command(harness, argv), session,
        LoggedBudget(budget_log, time.monotonic), lambda _m: None, poll_seconds=0.05,
    )
    code = job_run.run(
        argv, beat=lambda: None, interval=1.0, log=lambda _m: None,
        budget=job_run.Budget(60), output=session.consume, steer=loop,
    )
    session.finish(code)

    def ack(request: SteerRequest) -> tuple[str, str] | None:
        [path] = spool.glob(f"*-{request.id}.json")
        body = json.loads(path.read_text()).get("ack")
        return None if body is None else (body["status"], body["detail"])

    return SteeredRun(
        code=code,
        launches=[json.loads(line) for line in launches.read_text().splitlines()],
        acks=[ack(request) for request in sent],
        replay=_replay(tmp_path),
        events=(tmp_path / "state" / "events.jsonl").read_text(),
        out=out.getvalue().decode(),
        budget=[entry[0] for entry in budget_log],
    )


def steers(run: SteeredRun) -> list[tuple[str, str]]:
    return [(event["op"], event["status"]) for event in run.replay if event["kind"] == "steer"]


def handed_off(launch: int) -> Ready:
    return lambda out, _budget: f"ORCH-HANDOFF: {launch}" in out


def budget_is(*ops: str) -> Ready:
    return lambda _out, budget: budget == [f"budget.{op}" for op in ops]


@pytest.mark.parametrize("harness", HARNESSES)
def test_resume_harness_steers_through_job_run(
    harness: str, stdin_pipe: os.stat_result, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = steered_run(harness, [
        (handed_off(1), "nudge", "look"),
        (handed_off(2), "pause", None),
        (budget_is("pause"), "nudge", "quick check"),
        (budget_is("pause", "resume", "pause"), "resume", None),
        (handed_off(4), "stop", None),
    ], tmp_path, monkeypatch)

    head, tail = {
        "cursor": (["cursor-agent", "--resume", "S-1"], ["-p", "--output-format", "stream-json", "--force"]),
        "gemini": (["agy", "--conversation", "C-1"], ["-p", "--output-format", "stream-json"]),
    }[harness]
    assert run.code == 128 + signal.SIGTERM
    assert [launch["argv"] for launch in run.launches] == [
        list(HARNESSES[harness]), *[[*head, *tail, text] for text in ("look", "quick check", RESUME_TEXT)],
    ]
    assert run.acks == [("applied", "")] * 5
    assert steers(run) == [(op, "applied") for op in ("nudge", "pause", "nudge", "resume", "stop")]
    assert run.budget == ["budget.pause", "budget.resume", "budget.pause", "budget.resume"]
    devnull = os.stat(os.devnull)
    assert [tuple(launch["stdin"]) for launch in run.launches] == [
        (stdin_pipe.st_dev, stdin_pipe.st_ino), *[(devnull.st_dev, devnull.st_ino)] * 3,
    ]
    markers = [json.loads(line) for line in run.events.splitlines() if "fake_marker" in line]
    assert [marker["launch"] for marker in markers] == [1, 2, 3, 4]
    assert run.out.splitlines() == [f"ORCH-HANDOFF: {launch}" for launch in (1, 2, 3, 4)]
    assert [event["kind"] == "steer" for event in run.replay] == [
        False, True, False, True, True, False, True, False, True,
    ], "each child's line lands before the steer that ends it, the stop last"


@pytest.mark.parametrize("harness", HARNESSES)
def test_resume_harness_without_a_session_id_refuses_a_nudge(
    harness: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_NO_INIT", "1")
    run = steered_run(harness, [
        (handed_off(1), "nudge", "look"),
        (lambda _out, _budget: True, "stop", None),
    ], tmp_path, monkeypatch)

    assert run.code == 128 + signal.SIGTERM
    assert len(run.launches) == 1
    assert run.acks == [("failed", NO_SESSION_ID), ("applied", "")]
    assert steers(run) == [("nudge", "failed"), ("stop", "applied")]


def _claimed(tmp_path: Path, recipient: str, machines: str) -> tuple[SQLiteJobQueue, Job, Path]:
    path = tmp_path / "machines.yml"
    path.write_text(machines)
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    queue.enqueue(
        JobRequest(repo="acme/widgets", ticket_id="12", action="build", recipient=recipient,
                   source_comment_id="1", timeout_seconds=600),
        dedupe_key=f"k-{recipient}",
    )
    return queue, pool_claim(queue, recipient, path), path


def _slot(queue: SQLiteJobQueue, job_id: str) -> tuple[int | None] | None:
    with sqlite3.connect(queue.path) as connection:
        return connection.execute("SELECT worker_pid FROM device_slots WHERE job_id = ?", (job_id,)).fetchone()


SWAP_MACHINES = """\
devices:
  - name: box
    local: true
    slot_max: 3
    harnesses: {cursor: cursor-bot, gemini: gemini-bot}
"""


def _sleeper() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


@pytest.fixture
def box_run(tmp_path: Path):
    queue, job, machines = _claimed(tmp_path, "cursor", SWAP_MACHINES)
    config, _ = load_machines_yml(machines)
    alive = {"answer": False}
    placed = placed_run.prepare(
        DevicePool(queue, config), config, job_id=job.id, bot="cursor-bot", owner="cursor",
        worktree=False, log=lambda _m: None, transport=object(),
        alive=lambda _pid, _start: alive["answer"], pid=os.getpid(),
    )
    children = [_sleeper() for _ in range(3)]
    try:
        yield queue, job, placed, alive, [child.pid for child in children]
    finally:
        for child in children:
            child.kill()
            child.wait()


def test_started_swaps_a_dead_worker_for_the_next_child(box_run) -> None:
    queue, job, placed, alive, (first, second, _) = box_run
    placed.started(first)
    assert _slot(queue, job.id) == (first,)

    placed.started(second)

    assert _slot(queue, job.id) == (second,)
    went: list[int] = []
    placed.open_gate(second, lambda: went.append(second))
    assert went == [second]
    with pytest.raises(QueueError, match=f"worker {first}"):
        placed.open_gate(first, lambda: went.append(first))
    assert went == [second]


def test_started_refuses_while_the_recorded_worker_still_runs(box_run) -> None:
    queue, job, placed, alive, (first, second, _) = box_run
    placed.started(first)
    alive["answer"] = True

    with pytest.raises(QueueError, match=f"worker pid {first} still runs"):
        placed.started(second)

    assert _slot(queue, job.id) == (first,)
    with pytest.raises(QueueError):
        placed.open_gate(second, lambda: pytest.fail("the refused child ran"))


def test_a_failed_attach_after_the_forget_leaves_the_slot_free_for_the_next_child(box_run) -> None:
    queue, job, placed, alive, (first, second, third) = box_run
    placed.started(first)

    def set_state(state: str) -> None:
        with sqlite3.connect(queue.path) as connection:
            connection.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job.id))

    set_state("cancelled")
    with pytest.raises(JobCancelledError):
        placed.started(second)
    assert _slot(queue, job.id) == (None,)

    set_state("running")
    placed.started(third)
    assert _slot(queue, job.id) == (third,)


ROOT = Path(__file__).resolve().parent.parent

SPY = (
    "import json, os, sqlite3, sys\n"
    f"sys.path.insert(0, {str(ROOT)!r})\n"
    "from lib import cli, job_run\n"
    "def slot():\n"
    "    with sqlite3.connect(sys.argv[sys.argv.index('--db') + 1]) as connection:\n"
    "        return connection.execute('SELECT steerable, steer_reason FROM device_slots WHERE job_id = ?',\n"
    "                                  (sys.argv[4],)).fetchone()\n"
    "def spy(name, real):\n"
    "    def call(*args, **kwargs):\n"
    "        steerable, reason = slot()\n"
    "        with open(os.environ['SPY_LOG'], 'a') as f:\n"
    "            f.write(json.dumps({'call': name, 'steer': type(kwargs.get('steer')).__name__,\n"
    "                                'steerable': steerable, 'steer_reason': reason}) + '\\n')\n"
    "        return real(*args, **kwargs)\n"
    "    return call\n"
    "job_run.run = spy('run', job_run.run)\n"
    "job_run.follow = spy('follow', job_run.follow)\n"
    "sys.exit(cli.main(sys.argv[1:]))\n"
)


def _fake(directory: Path, name: str, body: str = FAKE_HARNESS) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


def _cli_command(tmp_path: Path, bot: str, job: Job, machines: Path, argv: list[str], **env: str) -> tuple[list[str], dict]:
    environ = {k: v for k, v in os.environ.items() if k not in ("ORCH_DB", "ORCH_TELEMETRY", SPOOL_ENV)}
    environ.update(
        ORCH_JOB_STATE_DIR=str(tmp_path / "state"), FAKE_LOG=str(tmp_path / "launches.jsonl"),
        SPY_LOG=str(tmp_path / "spy.jsonl"), **env,
    )
    command = [sys.executable, "-c", SPY, "job", "run", bot, job.id, "--machines", str(machines),
               "--db", str(tmp_path / "orch.db"), "--interval", "0.2", "--", *argv]
    return command, environ


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _wait_for(ready: Callable[[], bool], proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + 30
    while not ready():
        assert proc.poll() is None, proc.communicate()
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _ack(spool: Path, request: SteerRequest) -> dict | None:
    [path] = spool.glob(f"*-{request.id}.json")
    return json.loads(path.read_text()).get("ack")


@pytest.mark.parametrize("harness", HARNESSES)
def test_cli_job_run_steers_a_local_resume_harness_and_swaps_its_slot_worker(
    harness: str, tmp_path: Path
) -> None:
    queue, job, machines = _claimed(tmp_path, harness, SWAP_MACHINES)
    name, *args = HARNESSES[harness]
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    command, env = _cli_command(tmp_path, f"{harness}-bot", job, machines, [str(_fake(tmp_path / "bin", name)), *args],
                        **{SPOOL_ENV: str(spool)})
    launches, events = tmp_path / "launches.jsonl", tmp_path / "state" / "events.jsonl"

    def marker(launch: int) -> bool:
        return events.exists() and f'"launch": {launch}' in events.read_text()

    proc = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        _wait_for(lambda: marker(1), proc)
        [first] = _lines(launches)
        assert _slot(queue, job.id) == (first["pid"],)
        nudge = new_request(job.id, "nudge", "alice", text="look")
        enqueue_request(spool, nudge)
        _wait_for(lambda: marker(2), proc)
        second = _lines(launches)[1]
        assert second["pid"] != first["pid"]
        assert _slot(queue, job.id) == (second["pid"],)
        stop = new_request(job.id, "stop", "alice")
        enqueue_request(spool, stop)
        _, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 128 + signal.SIGTERM, stderr
    assert _lines(tmp_path / "spy.jsonl") == [
        {"call": "run", "steer": "SteerLoop", "steerable": 1, "steer_reason": "ok"},
    ]
    assert [_ack(spool, request)["status"] for request in (nudge, stop)] == ["applied", "applied"]
    markers = [json.loads(line) for line in events.read_text().splitlines() if "fake_marker" in line]
    assert [entry["launch"] for entry in markers] == [1, 2]
    replay = _replay(tmp_path)
    assert [(e["op"], e["status"]) for e in replay if e["kind"] == "steer"] == [
        ("nudge", "applied"), ("stop", "applied"),
    ]
    assert [e["kind"] == "steer" for e in replay] == [False, True, False, True]
    assert _slot(queue, job.id) is None


OFF_MACHINES = """\
devices:
  - name: box
    local: true
    slot_max: 3
    harnesses: {cursor: cursor-bot}
"""


@pytest.mark.parametrize("case", ["invalid", "unset", "telemetry-off", "other-harness"])
def test_cli_job_run_leaves_a_local_run_unsteered(case: str, tmp_path: Path) -> None:
    queue, job, machines = _claimed(tmp_path, "cursor", OFF_MACHINES)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    request = new_request(job.id, "nudge", "alice", text="look")
    enqueue_request(spool, request)
    if case == "other-harness":
        argv = [str(_fake(tmp_path / "bin", "claude", "import sys\nsys.exit(0)\n")), "-p", "quick"]
    else:
        argv = [str(_fake(tmp_path / "bin", "cursor-agent")), *HARNESSES["cursor"][1:-1], "quick"]
    env = {} if case == "unset" else {SPOOL_ENV: str(spool)}
    if case == "telemetry-off":
        env["ORCH_TELEMETRY"] = "off"
    command, environ = _cli_command(tmp_path, "cursor-bot", job, machines, argv, **env)
    if case == "invalid":
        spool.chmod(0o755)

    done = subprocess.run(command, env=environ, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr
    reason = {"invalid": "no-spool", "unset": "no-spool", "telemetry-off": "telemetry-off",
              "other-harness": "unsupported-harness"}[case]
    assert _lines(tmp_path / "spy.jsonl") == [
        {"call": "run", "steer": "NoneType", "steerable": 0, "steer_reason": reason},
    ]
    assert _ack(spool, request) is None
    off = [line for line in done.stderr.splitlines() if "steer: off" in line]
    assert off == ([f"orch job run: steer: off ({SPOOL_ENV} must not grant world access)"]
                   if case == "invalid" else [])


REMOTE_MACHINES = """\
devices:
  - name: box
    local: true
    enabled: false
    slot_max: 3
    harnesses: {{gemini: gemini-bot}}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 3
    harnesses: {{gemini: gemini-bot}}
    workdir_root: {root}/remote/{{bot}}/work
    ssh_alias: fakepc-{{bot}}
    factory_root: {root}/factory
"""


def test_cli_job_run_follows_a_remote_resume_harness_without_a_local_steer(tmp_path: Path) -> None:
    from tests.test_remote_start import Ssh

    _, job, machines = _claimed(tmp_path, "gemini", REMOTE_MACHINES.format(root=tmp_path))
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    request = new_request(job.id, "nudge", "alice", text="look")
    enqueue_request(spool, request)
    relay = tmp_path / "relay.jsonl"
    _fake(tmp_path / "factory" / "bin", "orch", (
        "import glob, json, os, sys, time\n"
        f"open({str(relay)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "spool = sys.argv[sys.argv.index('--spool') + 1]\n"
        "deadline = time.monotonic() + 30\n"
        "while not glob.glob(os.path.join(spool, '*.json')) and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "argv = sys.argv[sys.argv.index('--') + 1:]\n"
        "os.execvp(argv[0], argv)\n"
    ))
    worker_bin = _fake(tmp_path / "worker-bin", "agy").parent
    home = tmp_path / "worker-home"
    home.mkdir()
    (home / ".bash_profile").write_text(
        f"export PATH={worker_bin}:$PATH FAKE_LOG={tmp_path / 'launches.jsonl'}\n")
    ssh = Ssh(tmp_path)
    (ssh.hosts / "fakepc-gemini-bot").write_text("gemini-bot")
    command, environ = _cli_command(
        tmp_path, "gemini-bot", job, machines, ["agy", *HARNESSES["gemini"][1:-1], "quick"],
        HOME=str(tmp_path), **ssh.env(), FAKE_SSH_HOME=str(home), **{SPOOL_ENV: str(spool)},
    )

    done = subprocess.run(command, env=environ, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr
    assert _lines(tmp_path / "spy.jsonl") == [
        {"call": "follow", "steer": "NoneType", "steerable": 1, "steer_reason": "ok"},
    ]
    assert [argv[0] for argv in _lines(relay)] == ["steer-run"], "the device's relay steers it, not this runner"
    assert [launch["argv"][-1] for launch in _lines(tmp_path / "launches.jsonl")] == ["quick"]
    assert _ack(spool, request)["detail"] == "relayed to pc"
    assert "steer: off" not in done.stderr


CLAUDE_STREAM = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
CLAUDE_TARGET = remote.RemoteTarget(
    device="pc", alias="fakepc-claude-bot", user="claude-bot", workdir_root="/w", job_id="job1", tag="0" * 32,
)


def _claude_runner(argv: list[str], spool: Path | None, factory_root: str | None = "/home/{bot}/factory"):
    device = Device(name="pc", slot_max=1, harnesses={"claude": "claude-bot"}, factory_root=factory_root)
    return placed_run._remote_steer_runner(CLAUDE_TARGET, device, "claude", argv, spool)


@pytest.mark.parametrize("argv", [
    CLAUDE_STREAM,
    ["/usr/local/bin/claude", "--print", "--output-format=stream-json"],
    ["claude-harness", "-p", "--output-format", "stream-json"],
], ids=["claude", "absolute-print", "claude-harness"])
def test_remote_steer_runner_steers_a_streaming_claude_print_run(argv: list[str], tmp_path: Path) -> None:
    assert _claude_runner(argv, tmp_path) == (remote.orch_runner(
        "/home/claude-bot/factory", "steer-run", "--spool", remote.run_file(CLAUDE_TARGET, "steer"),
        "--job-id", "job1", "--harness", "claude", "--",
    ), "ok")


@pytest.mark.parametrize(("argv", "spooled", "factory_root", "reason"), [
    (CLAUDE_STREAM, False, "/home/{bot}/factory", "no-spool"),
    (CLAUDE_STREAM, True, None, "no-factory-root"),
    (["claude", "-p"], True, "/home/{bot}/factory", "claude-no-stream"),
    (["claude", "-p", "--output-format", "json"], True, "/home/{bot}/factory", "claude-no-stream"),
    (["claude", "--output-format", "stream-json"], True, "/home/{bot}/factory", "claude-no-stream"),
    (["/opt/bin/run-claude", "-p", "--output-format", "stream-json"], True, "/home/{bot}/factory",
     "claude-no-stream"),
], ids=["no-spool", "no-factory-root", "no-output-format", "json-output", "not-print", "wrapper"])
def test_remote_steer_runner_leaves_other_claude_runs_unsteered(
    argv: list[str], spooled: bool, factory_root: str | None, reason: str, tmp_path: Path
) -> None:
    assert _claude_runner(argv, tmp_path if spooled else None, factory_root) == ((), reason)


@pytest.mark.parametrize("streaming", [True, False], ids=["stream-json", "plain"])
def test_a_placed_claude_run_is_steered_only_when_it_streams_results(
    streaming: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_detached_remote import acks, enqueue, launch_of, make_spool, placed_follow

    argv = CLAUDE_STREAM if streaming else ["claude", "-p"]
    spool = make_spool(tmp_path)
    request = enqueue(spool)
    budget = job_run.Budget(100.4, clock=lambda: 50.0, max_pause_seconds=1800)
    transport, target, launch, run = placed_follow(monkeypatch, "claude", argv, spool, budget=budget)

    runner = remote.orch_runner(
        "/home/claude-bot/fac tory", "steer-run", "--spool", remote.run_file(target, "steer"),
        "--job-id", "job1", "--harness", "claude", "--",
    ) if streaming else ()
    assert launch == launch_of(target, argv, runner, budget=1901 if streaming else 101, grace=math.ceil(budget.grace))
    assert run.steer_state(argv, telemetry=True) == (streaming, "ok" if streaming else "claude-no-stream")
    assert run.steer_state(argv, telemetry=False) == (False, "telemetry-off")
    assert len(transport.steers) == int(streaming)
    assert acks(spool)[request.id]["status"] == ("applied" if streaming else "rejected")


def _claude_steer_line(op: str, status: str, *actions, text: str | None = None, pinned: bool = False) -> bytes:
    request = new_request("job1", op, "max", text=text, pin_to_pr=pinned)
    return device_steer._steer_line(None, (
        *actions, Ack(request.id, status, ""), Record("max", op, text, status, pinned),
    ))


CLAUDE_STEER_FEED = [
    (_claude_steer_line("nudge", "applied", text="rebase", pinned=True), ("max", "nudge", "rebase", "applied", True),
     False, False),
    (_claude_steer_line("pause", "applied", PauseBudget(), SetPaused(True)), ("max", "pause", None, "applied", False),
     True, True),
    (_claude_steer_line("resume", "applied", ResumeBudget(), SetPaused(False)),
     ("max", "resume", None, "applied", False), False, False),
    (_claude_steer_line("stop", "applied"), ("max", "stop", None, "applied", False), False, False),
]
CLAUDE_EVENT = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}).encode() + b"\n"


@pytest.mark.parametrize("steered", [True, False], ids=["steered", "unsteered"])
def test_remote_claude_steer_lines_drive_the_session_and_budget_only_when_steered(
    steered: bool, tmp_path: Path
) -> None:
    from tests.test_telemetry import _driven, _row

    session, db, _, messages, clock, _ = _driven(tmp_path, harness="claude")
    (tmp_path / "twin").mkdir()
    twin, _, _, _, twin_clock, _ = _driven(tmp_path / "twin", harness="claude")
    budget = job_run.Budget(60, clock=lambda: clock["wall"])
    callback = (lambda op: budget.pause() if op == "pause" else budget.resume()) if steered else None
    rows = []
    for line, row, paused, budget_paused in CLAUDE_STEER_FEED:
        twin.consume(io.BytesIO(CLAUDE_EVENT))
        session.consume(io.BytesIO(CLAUDE_EVENT), on_steer_budget=callback)
        for wall in (clock, twin_clock):
            wall["wall"] += 1
        session.consume(io.BytesIO(line), on_steer_budget=callback)
        session.flush()
        if steered:
            rows.append(row)
        assert json.loads(_row(db)["attention"])["paused"] is (paused and steered), line
        assert budget.paused is (budget_paused and steered), line
    assert session.summary.events == twin.summary.events
    session.finish(0)
    stream = [json.loads(entry) for entry in (tmp_path / "state" / "stream.jsonl").read_text().splitlines()]
    assert [(r["actor"], r["op"], r["text"], r["status"], r["pinned_to_pr"])
            for r in stream if r["kind"] == "steer"] == rows
    assert messages == []


CODEX_EXEC = ["codex", "exec", "--json", "-"]
CODEX_TARGET = remote.RemoteTarget(
    device="pc", alias="fakepc-codex-bot", user="codex-bot", workdir_root="/w", job_id="job1", tag="0" * 32,
)


def _codex_runner(argv: list[str], spool: Path | None, factory_root: str | None = "/home/{bot}/factory"):
    device = Device(name="pc", slot_max=1, harnesses={"codex": "codex-bot"}, factory_root=factory_root)
    return placed_run._remote_steer_runner(CODEX_TARGET, device, "codex", argv, spool)


@pytest.mark.parametrize("argv", [
    ["codex", "exec", "-"],
    ["/usr/local/bin/codex", "exec", "--json", "-s", "workspace-write", "-"],
    ["codex", "e", "--full-auto", "Fix bug"],
], ids=["stdin", "absolute-sandboxed", "alias-prompt"])
def test_remote_steer_runner_steers_an_accepted_codex_exec_run(argv: list[str], tmp_path: Path) -> None:
    assert _codex_runner(argv, tmp_path) == (remote.orch_runner(
        "/home/codex-bot/factory", "steer-run", "--spool", remote.run_file(CODEX_TARGET, "steer"),
        "--job-id", "job1", "--harness", "codex", "--",
    ), "ok")


@pytest.mark.parametrize(("argv", "spooled", "factory_root", "reason"), [
    (CODEX_EXEC, False, "/home/{bot}/factory", "no-spool"),
    (CODEX_EXEC, True, None, "no-factory-root"),
    (["codex", "exec", "--add-dir", "/tmp/x", "-"], True, "/home/{bot}/factory", "codex-refusal"),
    (["codex", "exec", "--profile", "dev", "-"], True, "/home/{bot}/factory", "codex-refusal"),
    (["codex", "exec", "--image", "a.png", "-"], True, "/home/{bot}/factory", "codex-refusal"),
    (["codex", "exec", "-a", "on-request", "-"], True, "/home/{bot}/factory", "codex-refusal"),
    (["codex", "login"], True, "/home/{bot}/factory", "codex-refusal"),
    (["codex", "exec", "resume", "--last"], True, "/home/{bot}/factory", "codex-refusal"),
    (["/opt/bin/run-codex", "exec", "-"], True, "/home/{bot}/factory", "codex-refusal"),
], ids=["no-spool", "no-factory-root", "add-dir", "profile", "image", "on-request", "login", "resume", "wrapper"])
def test_remote_steer_runner_leaves_refused_codex_runs_unsteered(
    argv: list[str], spooled: bool, factory_root: str | None, reason: str, tmp_path: Path
) -> None:
    assert _codex_runner(argv, tmp_path if spooled else None, factory_root) == ((), reason)


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "refused"])
def test_a_placed_codex_run_is_steered_only_when_codex_steer_accepts_it(
    accepted: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_detached_remote import acks, enqueue, launch_of, make_spool, placed_follow

    argv = CODEX_EXEC if accepted else ["codex", "exec", "--profile", "dev", "-"]
    spool = make_spool(tmp_path)
    request = enqueue(spool)
    budget = job_run.Budget(100.4, clock=lambda: 50.0, max_pause_seconds=1800)
    transport, target, launch, run = placed_follow(monkeypatch, "codex", argv, spool, budget=budget)

    runner = remote.orch_runner(
        "/home/codex-bot/fac tory", "steer-run", "--spool", remote.run_file(target, "steer"),
        "--job-id", "job1", "--harness", "codex", "--",
    ) if accepted else ()
    assert launch == launch_of(target, argv, runner, budget=1901 if accepted else 101, grace=math.ceil(budget.grace))
    assert run.steer_state(argv, telemetry=True) == (accepted, "ok" if accepted else "codex-refusal")
    assert run.steer_state(argv, telemetry=False) == (False, "telemetry-off")
    assert len(transport.steers) == int(accepted)
    assert acks(spool)[request.id]["status"] == ("applied" if accepted else "rejected")


def _codex_hold_line(paused: bool) -> bytes:
    return device_steer._steer_line(None, (PauseBudget() if paused else ResumeBudget(), SetPaused(paused)))


def _codex_finish_line(op: str, text: str | None = None, pinned: bool = False) -> bytes:
    request = new_request("job1", op, "max", text=text, pin_to_pr=pinned)
    return device_steer._steer_line(None, (Ack(request.id, "applied", ""), Record("max", op, text, "applied", pinned)))


CODEX_STEER_FEED = [
    ([_codex_finish_line("nudge", "rebase", pinned=True)], ("max", "nudge", "rebase", "applied", True), False, False),
    ([_codex_hold_line(True), _codex_finish_line("pause")], ("max", "pause", None, "applied", False), True, True),
    ([_codex_hold_line(False), _codex_finish_line("resume")], ("max", "resume", None, "applied", False), False, False),
    ([_codex_finish_line("stop")], ("max", "stop", None, "applied", False), False, False),
]
CODEX_EVENT = json.dumps(
    {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "hi"}}
).encode() + b"\n"


@pytest.mark.parametrize("steered", [True, False], ids=["steered", "unsteered"])
def test_remote_codex_steer_lines_drive_the_session_and_budget_only_when_steered(
    steered: bool, tmp_path: Path
) -> None:
    from tests.test_telemetry import _driven, _row

    session, db, _, messages, clock, _ = _driven(tmp_path, harness="codex")
    (tmp_path / "twin").mkdir()
    twin, _, _, _, twin_clock, _ = _driven(tmp_path / "twin", harness="codex")
    budget = job_run.Budget(60, clock=lambda: clock["wall"])
    callback = (lambda op: budget.pause() if op == "pause" else budget.resume()) if steered else None
    rows = []
    for lines, row, paused, budget_paused in CODEX_STEER_FEED:
        twin.consume(io.BytesIO(CODEX_EVENT))
        session.consume(io.BytesIO(CODEX_EVENT), on_steer_budget=callback)
        for wall in (clock, twin_clock):
            wall["wall"] += 1
        session.consume(io.BytesIO(b"".join(lines)), on_steer_budget=callback)
        session.flush()
        if steered:
            rows.append(row)
        assert json.loads(_row(db)["attention"])["paused"] is (paused and steered), lines
        assert budget.paused is (budget_paused and steered), lines
    assert session.summary.events == twin.summary.events
    session.finish(0)
    stream = [json.loads(entry) for entry in (tmp_path / "state" / "stream.jsonl").read_text().splitlines()]
    assert [(r["actor"], r["op"], r["text"], r["status"], r["pinned_to_pr"])
            for r in stream if r["kind"] == "steer"] == rows
    assert messages == []


TELEMETRY_OFF_MACHINES = """\
devices:
  - name: box
    local: true
    enabled: false
    slot_max: 3
    harnesses: {{{harness}: {harness}-bot}}
  - name: pc
    tailscale_name: pc.example.ts.net
    slot_max: 3
    harnesses: {{{harness}: {harness}-bot}}
    workdir_root: {root}/remote/{{bot}}/work
    ssh_alias: fakepc-{{bot}}
    factory_root: {root}/factory
"""
ACKED_WORKER = (
    "import glob, json, os, sys, time\n"
    "deadline = time.monotonic() + 30\n"
    "def acked():\n"
    "    return all('ack' in json.load(open(p)) for p in glob.glob(os.path.join(os.environ['BOX_SPOOL'], '*.json')))\n"
    "while not acked() and time.monotonic() < deadline:\n"
    "    time.sleep(0.05)\n"
    "open(os.environ['FAKE_LOG'], 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
)


@pytest.mark.parametrize(("harness", "argv"), [
    ("claude", ["claude", "-p", "--output-format", "stream-json", "--verbose"]),
    ("gemini", ["agy", *HARNESSES["gemini"][1:]]),
    ("codex", CODEX_EXEC),
])
def test_cli_job_run_does_not_steer_a_remote_run_with_telemetry_off(
    harness: str, argv: list[str], tmp_path: Path
) -> None:
    from lib.remote_follow import STEER_UNAVAILABLE
    from tests.test_remote_start import Ssh

    _, job, machines = _claimed(tmp_path, harness, TELEMETRY_OFF_MACHINES.format(harness=harness, root=tmp_path))
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    request = new_request(job.id, "pause", "alice")
    enqueue_request(spool, request)
    relay = tmp_path / "relay.jsonl"
    _fake(tmp_path / "factory" / "bin", "orch", (
        "import json, os, sys\n"
        f"open({str(relay)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "argv = sys.argv[sys.argv.index('--') + 1:]\n"
        "os.execvp(argv[0], argv)\n"
    ))
    worker_bin = _fake(tmp_path / "worker-bin", argv[0], ACKED_WORKER).parent
    home = tmp_path / "worker-home"
    home.mkdir()
    (home / ".bash_profile").write_text(
        f"export PATH={worker_bin}:$PATH FAKE_LOG={tmp_path / 'launches.jsonl'} BOX_SPOOL={spool}\n")
    ssh = Ssh(tmp_path)
    (ssh.hosts / f"fakepc-{harness}-bot").write_text(f"{harness}-bot")
    command, environ = _cli_command(
        tmp_path, f"{harness}-bot", job, machines, argv,
        HOME=str(tmp_path), **ssh.env(), FAKE_SSH_HOME=str(home), ORCH_TELEMETRY="off", **{SPOOL_ENV: str(spool)},
    )

    done = subprocess.run(command, env=environ, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr
    assert _lines(relay) == [], "no budget consumer, so the device must not steer the run"
    assert _lines(tmp_path / "launches.jsonl") == [argv[1:]]
    assert (_ack(spool, request)["status"], _ack(spool, request)["detail"]) == ("rejected", STEER_UNAVAILABLE)
    assert _lines(tmp_path / "spy.jsonl") == [
        {"call": "follow", "steer": "NoneType", "steerable": 0, "steer_reason": "telemetry-off"},
    ]


LOCAL_MACHINES = """\
devices:
  - name: box
    local: true
    slot_max: 3
    harnesses: {{{harness}: {harness}-bot}}
"""
FAKE_CLAUDE = (
    "import json, sys\n"
    "sys.stdin.readline()\n"
    "print(json.dumps({'type': 'result', 'terminal_reason': 'completed'}), flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.mark.parametrize(("options", "steer", "steerable", "reason"), [
    (["--output-format", "stream-json", "--verbose"], "ok", 1, "ok"),
    (["--output-format", "json"], "off", 0, "claude-no-stream"),
], ids=["stream-json", "json"])
def test_cli_job_run_records_a_local_claude_runs_steerability(
    options: list[str], steer: str, steerable: int, reason: str, tmp_path: Path
) -> None:
    _, job, machines = _claimed(tmp_path, "claude", LOCAL_MACHINES.format(harness="claude"))
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    claude = _fake(tmp_path / "bin", "claude", FAKE_CLAUDE)
    command, environ = _cli_command(tmp_path, "claude-bot", job, machines, [str(claude), "-p", *options],
                                    **{SPOOL_ENV: str(spool)})

    done = subprocess.run(command, env=environ, input="the brief", capture_output=True,
                          text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr
    assert _lines(tmp_path / "spy.jsonl") == [
        {"call": "run", "steer": "NoneType", "steerable": steerable, "steer_reason": reason},
    ]
    off = [line for line in done.stderr.splitlines() if "steer: off" in line]
    assert off == ([] if steer == "ok" else
                   ["orch job run: steer: off (Claude print mode needs stream-json output)"])


@pytest.mark.parametrize(("options", "runs", "steerable", "reason"), [
    ([], ["-c", 'model_reasoning_summary="auto"', "app-server"], 1, "ok"),
    (["--add-dir", "/data"], ["exec"], 0, "codex-refusal"),
], ids=["accepted", "refused"])
def test_cli_job_run_records_a_local_codex_runs_steerability(
    options: list[str], runs: list[str], steerable: int, reason: str, tmp_path: Path
) -> None:
    from tests.test_codex_steer import FAKE_CODEX

    _, job, machines = _claimed(tmp_path, "codex", LOCAL_MACHINES.format(harness="codex"))
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    codex = _fake(tmp_path / "bin", "codex", FAKE_CODEX)
    command, environ = _cli_command(tmp_path, "codex-bot", job, machines, [str(codex), "exec", *options, "-"],
                                    CODEX_LOG=str(tmp_path / "codex.jsonl"), **{SPOOL_ENV: str(spool)})

    done = subprocess.run(command, env=environ, input="the brief", capture_output=True,
                          text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr
    assert _lines(tmp_path / "spy.jsonl") == [
        {"call": "run", "steer": "NoneType", "steerable": steerable, "steer_reason": reason},
    ]
    [ran] = [entry for entry in _lines(tmp_path / "codex.jsonl") if entry["argv"] != ["--version"]]
    assert ran["argv"][: len(runs)] == runs


def _steer_cells(queue: SQLiteJobQueue) -> list[tuple[object, object]]:
    with sqlite3.connect(queue.path) as connection:
        return connection.execute("SELECT steerable, steer_reason FROM device_slots").fetchall()


def test_device_slots_migration_adds_steer_columns_idempotently(tmp_path: Path) -> None:
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    with sqlite3.connect(queue.path) as connection:
        connection.execute(
            "CREATE TABLE device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, "
            "harness TEXT NOT NULL, os_user TEXT NOT NULL, placed_at REAL NOT NULL)"
        )
        connection.execute("INSERT INTO device_slots VALUES ('old', 'box', 'cursor', 'cursor-bot', 1.0)")
    path = tmp_path / "machines.yml"
    path.write_text(SWAP_MACHINES)
    config, _ = load_machines_yml(path)
    DevicePool(queue, config)
    DevicePool(queue, config)
    with sqlite3.connect(queue.path) as connection:
        names = [row[1] for row in connection.execute("PRAGMA table_info(device_slots)")]
    assert names.count("steerable") == 1
    assert names.count("steer_reason") == 1
    assert _steer_cells(queue) == [(None, None)]


def test_record_steer_writes_the_slot_and_ignores_a_released_slot(tmp_path: Path) -> None:
    queue, job, machines = _claimed(tmp_path, "cursor", SWAP_MACHINES)
    config, _ = load_machines_yml(machines)
    pool = DevicePool(queue, config)
    pool.record_steer(job.id, True, "ok")
    assert _steer_cells(queue) == [(1, "ok")]
    pool.record_steer(job.id, False, "no-spool")
    assert _steer_cells(queue) == [(0, "no-spool")]
    with pytest.raises(ValueError):
        pool.record_steer(job.id, True, "bogus")
    assert _steer_cells(queue) == [(0, "no-spool")]
    assert pool.release(job.id, owner="cursor")
    pool.record_steer(job.id, True, "ok")
    assert _steer_cells(queue) == []


def _running_item(queue: SQLiteJobQueue, job: Job, tmp_path: Path) -> dict:
    log = tmp_path / "orch.log"
    log.touch()
    snapshot = dashboard.collect_snapshot(queue.path, log, now=time.time())
    (item,) = [row for row in snapshot["running"] if row["job"] == job.id[:8]]
    return item


def test_status_running_publishes_recorded_steerability(tmp_path: Path) -> None:
    queue, job, machines = _claimed(tmp_path, "cursor", SWAP_MACHINES)
    config, _ = load_machines_yml(machines)
    pool = DevicePool(queue, config)
    before = _running_item(queue, job, tmp_path)
    assert (before["steerable"], before["steer_reason"]) == (None, None)
    for steerable, reason in ((True, "ok"), (False, "codex-refusal")):
        pool.record_steer(job.id, steerable, reason)
        item = _running_item(queue, job, tmp_path)
        assert item["steerable"] is steerable
        assert item["steer_reason"] == reason
        assert (item["stoppable"], item["job_parts"]) == (before["stoppable"], before["job_parts"])
    with sqlite3.connect(queue.path) as connection:
        connection.execute("UPDATE device_slots SET steer_reason = '<b>raw</b>'")
    assert _running_item(queue, job, tmp_path)["steer_reason"] == "other"


def test_status_running_degrades_on_a_db_without_steer_columns(tmp_path: Path) -> None:
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    job = queue.enqueue(
        JobRequest(repo="acme/widgets", ticket_id="12", action="build", recipient="cursor",
                   source_comment_id="1", timeout_seconds=600),
        dedupe_key="k-cursor",
    )
    with sqlite3.connect(queue.path) as connection:
        connection.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (job.id,))
        connection.execute(
            "CREATE TABLE device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, "
            "harness TEXT NOT NULL, os_user TEXT NOT NULL, placed_at REAL NOT NULL)"
        )
        connection.execute(
            "INSERT INTO device_slots VALUES (?, 'box', 'cursor', 'cursor-bot', ?)", (job.id, time.time())
        )
    item = _running_item(queue, job, tmp_path)
    assert item["device"] == "box"
    assert item["stoppable"] is True
    assert (item["steerable"], item["steer_reason"]) == (None, None)


def test_a_ticket_record_job_carries_the_running_rows_steerability(tmp_path: Path) -> None:
    from lib.dashboard import tickets_json
    from tests.test_dashboard import add_job, add_ticket, seeded

    db, log = seeded(tmp_path)
    running = "c3" * 16
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "60", state="review")
        add_job(connection, running, action="review", state="running", ticket_id="60", created_at=time.time() - 60)
        connection.execute(
            "CREATE TABLE device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, harness TEXT NOT NULL, "
            "os_user TEXT NOT NULL, placed_at REAL NOT NULL, steerable INTEGER, steer_reason TEXT)"
        )
        connection.execute(
            "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at, steerable, steer_reason) "
            "VALUES (?, 'box', 'claude', 'claude-bot', ?, 0, 'no-spool')",
            (running, time.time()),
        )
    snapshot = dashboard.collect_snapshot(db, log, now=time.time())
    (row,) = [r for r in snapshot["running"] if r["ticket_id"] == "60"]
    (record,) = [r for r in json.loads(tickets_json(snapshot))["tickets"].values() if r["ticket_id"] == "60"]
    (job,) = [j for j in record["jobs"] if j["job"] == running[:8]]
    assert (row["steerable"], row["steer_reason"]) == (False, "no-spool")
    assert (job["steerable"], job["steer_reason"]) == (row["steerable"], row["steer_reason"])
