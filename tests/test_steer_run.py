import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple

import pytest

from lib import job_run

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

    class Steer:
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
    assert Counter(installs) == {s: 2 for s in GUARDED}, "one install and one restore"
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

    class Steer:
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
        direct = job_run._GATE.replace('if sys.platform == "darwin":', "if False:")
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
