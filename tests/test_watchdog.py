"""systemd's watchdog for `orch poll`: beats come from the cycle's own steps, never from a timer."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lib import watchdog, worktrees
from lib.commands import poll as poll_command
from lib.dispatch.cycle_clock import CycleClock
from lib.dispatch.poll import PollLoop, PollMixin
from lib.github_actions import run_gh
from lib.poll.source import Abandoning, _OrderedReads

ROOT = Path(__file__).resolve().parent.parent
NAMES = ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")


class Systemd:
    def __init__(self, path: str):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.socket.bind(path)
        self.socket.setblocking(False)
        self.environ = {"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "1800000000", "WATCHDOG_PID": str(os.getpid())}

    def beats(self) -> int:
        count = 0
        while True:
            try:
                assert self.socket.recv(64) == b"WATCHDOG=1"
            except BlockingIOError:
                return count
            count += 1


@pytest.fixture
def systemd(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "_address", None)
    monkeypatch.setattr(watchdog, "_thread", threading.local())
    monkeypatch.setattr(watchdog.faulthandler, "enable", lambda: None)
    monkeypatch.chdir(tmp_path)  # a socket path has at most 107 bytes
    server = Systemd("notify")
    yield server
    server.socket.close()


@pytest.fixture
def armed(systemd):
    assert watchdog.arm(systemd.environ)
    assert systemd.beats() == 1, "arming is the first beat"
    return systemd


def test_arming_takes_systemds_names_so_no_child_inherits_them(systemd) -> None:
    environ = {**systemd.environ, "HOME": "/h"}
    assert watchdog.arm(environ)
    assert environ == {"HOME": "/h"}


@pytest.mark.parametrize("change", [{"NOTIFY_SOCKET": ""}, {"WATCHDOG_USEC": ""}, {"WATCHDOG_PID": "1"}],
                         ids=["no-socket", "no-limit", "another-process"])
def test_an_unwatched_poller_beats_into_nothing(systemd, change) -> None:
    environ = {**systemd.environ, **change}
    assert not watchdog.arm(environ)
    assert not set(NAMES) & set(environ)
    watchdog.beat()
    assert systemd.beats() == 0


def test_only_the_cycles_own_threads_beat(armed) -> None:
    other = threading.Thread(target=watchdog.beat)
    other.start()
    other.join()
    assert armed.beats() == 0, "a side thread cannot vouch for a cycle that hangs"
    reads = _OrderedReads(type("Source", (), {"_recorded": lambda self, read, item: ((), read(item))})(), 2)
    reads.submit(0, lambda _: watchdog.beat(), "ticket")
    reads.drain()
    reads.close()
    assert armed.beats() == 1, "a thread that reads for the cycle does"


def test_a_vanished_socket_does_not_stop_the_poller(armed) -> None:
    armed.socket.close()
    os.unlink("notify")
    watchdog.beat()


def test_every_phase_step_and_outside_call_beats(armed, tmp_path) -> None:
    clock = CycleClock()
    with clock.phase("process"):
        assert armed.beats() == 0
    assert armed.beats() == 1
    with clock.step("backup"):
        pass
    assert armed.beats() == 1
    run_gh(["true"], 5.0)
    assert armed.beats() == 1
    with pytest.raises(subprocess.TimeoutExpired):
        run_gh(["sleep", "5"], 0.05)
    assert armed.beats() == 1, "a call that timed out is over too"
    Abandoning(1).run(5.0, lambda: None)
    assert armed.beats() == 1
    worktrees._git(tmp_path, "--version")
    assert armed.beats() == 1


def test_every_ticket_beats_even_one_that_fails(armed) -> None:
    class Dispatcher(PollMixin):
        _polled: dict = {}

        def process(self, ticket):
            if ticket == "bad":
                raise ValueError(ticket)

        def _record_poll_error(self, ticket, exc): ...
        def _clear_poll_error_streak(self, ticket): ...

    Dispatcher()._process_tickets(["one", "bad", "two"])
    assert armed.beats() == 3


def test_the_loop_beats_after_each_sleep(armed) -> None:
    dispatcher = type("Dispatcher", (), {"poll_once": lambda self, source: None})()
    seen: list[int] = []

    def sleep(seconds: float) -> None:
        seen.append(armed.beats())

    PollLoop(dispatcher, object(), sleep=sleep, interval_seconds=1).run(max_polls=3)
    assert seen == [0, 1]


def test_orch_poll_arms_before_anything_else_runs(systemd, monkeypatch, tmp_path) -> None:
    for name, value in systemd.environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(poll_command, "_db_path", lambda path: pytest.fail(str(set(NAMES) & set(os.environ))))
    with pytest.raises(pytest.fail.Exception, match=r"^set\(\)$"):
        poll_command._poll(["--once"])
    assert systemd.beats() == 1


def test_the_unit_waits_longer_than_the_longest_step_with_no_beat() -> None:
    unit = (ROOT / "deploy/orch-poll.service").read_text(encoding="utf-8")
    limit = re.search(r"^WatchdogSec=(\d+)$", unit, re.MULTILINE)
    assert limit is not None
    longest = max(worktrees.CLONE_LOCK_WAIT_SECONDS, worktrees.NETWORK_TIMEOUT_SECONDS)
    assert int(limit[1]) >= 1.5 * longest
    assert "\nType=simple\n" in unit and "\nNotifyAccess=main\n" in unit
    assert "\nRestart=on-failure\n" in unit


def test_a_hung_poller_leaves_its_stack_in_the_log(tmp_path) -> None:
    Systemd(str(tmp_path / "notify"))
    code = (
        "import os, time\nfrom lib import watchdog\nos.environ['WATCHDOG_PID'] = str(os.getpid())\n"
        "assert watchdog.arm()\ndef hung():\n    print('up', flush=True)\n    time.sleep(60)\nhung()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "NOTIFY_SOCKET": str(tmp_path / "notify"), "WATCHDOG_USEC": "1"},
    )
    try:
        assert child.stdout is not None and child.stdout.readline() == "up\n"
        time.sleep(0.2)
        child.send_signal(6)
        _, said = child.communicate(timeout=20)
    finally:
        child.kill()
    assert child.returncode == -6, "still a failure systemd restarts"
    assert "in hung" in said
