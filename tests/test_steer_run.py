import json
import signal
import sys
from collections import Counter
from pathlib import Path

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
