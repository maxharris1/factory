"""#128: the detached start's scripts and the box-side follower.

The launch, poll and stop calls go through tests/fake_ssh.py (#112's link
faults) to real processes on this machine, which plays the device. The
follower's timing (backoff, grace) runs on an injected clock.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import dataclasses
import io
import json
import math
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

import pytest

from lib import placed_run, remote, remote_follow, skill_probe, steer_control
from lib.device_steer import transition_line
from lib.harnesses.resume_steer import ChildExited, Phase, State, Steer, resume_command, step
from lib.job_run import Budget
from lib.machines_yml import Device
from lib.remote_follow import (
    EXITED,
    GONE,
    LOST,
    REFUSED,
    STOPPED,
    CHUNK_BYTES,
    KILL_AFTER_SECONDS,
    STOP_GRACE_SECONDS,
    Follower,
    backoff,
)
from tests.fake_path import link_path_without
from tests.test_remote_darwin import Mac
from lib.harness_env import harness_env
from tests.test_remote_start import (
    FACTORY_PYTHONS,
    Ssh,
    factory_pythons,
    gone,
    kill_quietly,
    past_uncontained,
    use_fake_ssh,
    wait_file,
    wait_gone,
)
from tests.test_telemetry import _driven, _row

ALIAS = "fakepc-codex-bot"
ACL_TYPE_DEFAULT = 0x4000

# A harness: counts its start, saves its pid and its stdin, prints `lines`
# lines `pause` seconds apart, then its handoff.
HARNESS = (
    "import os, sys, time\n"
    "count, lines, pause = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])\n"
    "with open(count, 'a') as f: f.write(f'{os.getpid()}\\n')\n"
    "brief = sys.stdin.buffer.read()\n"
    "with open(count + '.brief', 'wb') as f: f.write(brief)\n"
    "for i in range(lines):\n"
    "    print(f'line {i} ' + 'x' * 40, flush=True)\n"
    "    if i == 0 and len(sys.argv) == 5:\n"
    "        deadline = time.monotonic() + 20\n"
    "        while not os.path.exists(sys.argv[4]) and time.monotonic() < deadline:\n"
    "            time.sleep(0.01)\n"
    "        assert os.path.exists(sys.argv[4]), 'timed out waiting for release'\n"
    "    time.sleep(pause)\n"
    "print('ORCH-HANDOFF: 123456', flush=True)\n"
)


class Box:
    """One remote target, its fake ssh, and the harness's own files."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str | None = None):
        self.tmp = tmp_path
        self.ssh = Ssh(tmp_path)
        use_fake_ssh(monkeypatch, self.ssh)
        self.transport = remote.SshTransport()
        self.target = self.make_target(tag or remote.new_tag())
        self.count = tmp_path / "count"

    def make_target(self, tag: str) -> remote.RemoteTarget:
        return remote.RemoteTarget(
            device="pc", alias=ALIAS, user="codex-bot",
            workdir_root=str(self.tmp / "work"), job_id="job1", tag=tag,
        )

    def launch(
        self,
        lines: int = 3,
        pause: float = 0.05,
        *,
        target: remote.RemoteTarget | None = None,
        brief: bytes = b"the brief",
        not_after: int | None = None,
        command: list[str] | None = None,
    ) -> str:
        """The launch script for the harness (or command)."""
        t = target or self.target
        argv = command or [sys.executable, "-c", HARNESS, str(self.count), str(lines), str(pause)]
        start = remote.start_script(t, argv, {"ORCH_JOB_ID": t.job_id})
        deadline = not_after if not_after is not None else int(time.time()) + 600
        return remote.launch_script(t, start, size=len(brief), not_after=deadline)

    def send(self, script: str, brief: bytes = b"the brief", timeout: float = 30) -> remote.Exchanged:
        return self.transport.exchange(
            remote.ssh_argv(self.target, script), timeout=timeout, input=brief
        )

    def run_dir(self, target: remote.RemoteTarget | None = None) -> Path:
        t = target or self.target
        return Path(remote.run_dir(t)) / t.require_tag()

    def starts(self) -> list[int]:
        if not self.count.exists():
            return []
        return [int(line) for line in self.count.read_text(encoding="utf-8").split()]

    def poll(self, offset: int = 0, chunk: int = CHUNK_BYTES) -> tuple[list[str], bytes]:
        result = self.transport.exchange(
            remote.ssh_argv(self.target, remote.poll_script(self.target, offset, chunk)),
            timeout=30,
        )
        assert result.code == 0, result.stderr
        line = [x for x in result.stderr.splitlines() if x.startswith(remote.FOLLOW_MARK)][-1]
        return line.removeprefix(remote.FOLLOW_MARK).split(), result.stdout

    def wait_exit(self, target: remote.RemoteTarget | None = None) -> str:
        return wait_file(self.run_dir(target) / "exit")

    def cleanup(self) -> None:
        for pid in self.starts():
            kill_quietly(pid)
        for run in Path(self.tmp / "work" / "jobs").glob("*.run/*/pid"):
            for pid in run.read_text(encoding="utf-8").split():
                kill_quietly(int(pid))


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = Box(tmp_path, monkeypatch)
    yield made
    made.cleanup()


def word(result: remote.Exchanged) -> str:
    lines = [x for x in result.stdout.decode().splitlines() if x.startswith(remote.LAUNCH_MARK)]
    assert lines, (result.code, result.stdout, result.stderr)
    return lines[-1].removeprefix(remote.LAUNCH_MARK).strip()


class Stop:
    """A follower Control that never stops, or stops on request."""

    def __init__(self) -> None:
        self.signum: int | None = None

    def wait(self, seconds: float) -> None:
        time.sleep(min(seconds, 0.2))


# --- the launch -------------------------------------------------------------


def test_the_harness_runs_detached_and_writes_its_files_in_the_run_dir(box: Box) -> None:
    result = box.send(box.launch(lines=20, pause=0.1))
    assert result.code == 0 and word(result) == "started"
    harness = int(wait_file(box.count).split()[0])
    # The launch call has returned; the harness runs on in a session of its own.
    assert not gone(harness)
    wrapper, start = (int(x) for x in (box.run_dir() / "pid").read_text().split())
    assert os.getsid(start) == start and os.getsid(wrapper) == wrapper
    assert os.getsid(harness) == start
    assert box.wait_exit() == "0"
    files = sorted(path.name for path in box.run_dir().iterdir())
    assert files == ["exit", "handoff", "log", "pid", "stdin"]
    assert (box.run_dir() / "handoff").read_text() == "ORCH-HANDOFF: 123456\n"
    log = past_uncontained((box.run_dir() / "log").read_bytes()).decode()
    assert log.startswith("line 0 ") and log.endswith("ORCH-HANDOFF: 123456\n")
    assert (box.run_dir() / "stdin").read_bytes() == b"the brief"
    assert Path(f"{box.count}.brief").read_bytes() == b"the brief"
    assert (box.run_dir() / "stdin").stat().st_mode & 0o077 == 0
    current = Path(remote.run_dir(box.target)) / "current"
    assert current.read_text().strip() == box.target.tag


TEMP_WRITER = (
    "import os, pathlib, sys\n"
    "marker = pathlib.Path(os.environ['TMPDIR'], 'marker')\n"
    "marker.write_text('scratch')\n"
    "pathlib.Path(sys.argv[1]).write_text(str(marker))\n"
    "sys.exit(int(sys.argv[2]))\n"
)


def job_temp(target: remote.RemoteTarget) -> Path:
    return Path(target.job_dir + remote.JOB_TMP)


@pytest.mark.parametrize("code", [0, 7])
def test_a_runs_temp_dir_is_gone_once_it_exits(box: Box, code: int) -> None:
    where = box.tmp / "where"
    command = [sys.executable, "-c", TEMP_WRITER, str(where), str(code)]
    assert word(box.send(box.launch(command=command))) == "started"

    assert box.wait_exit() == str(code)
    assert Path(where.read_text()).parent == job_temp(box.target) / box.target.tag
    assert not job_temp(box.target).exists()


def test_a_canary_launchs_temp_dir_is_gone_once_it_exits(box: Box) -> None:
    where = box.tmp / "where"
    launch = skill_probe.Launch(
        "pc", "codex", skill_probe.CanaryStyle.CANARY,
        (sys.executable, "-c", TEMP_WRITER, str(where), "0"), {}, box.target.job_dir,
        "SKILL.md", box.target)

    code = skill_probe.start_launch(launch, "the brief", timeout=60,
                                    log_path=box.tmp / "canary.log")

    assert code == 0
    assert Path(where.read_text()).parent == job_temp(box.target) / box.target.tag
    assert not job_temp(box.target).exists()


def test_a_relaunch_of_the_same_tag_starts_nothing(box: Box) -> None:
    script = box.launch(lines=10, pause=0.1)
    assert word(box.send(script)) == "started"
    assert word(box.send(script)) == "already"
    box.wait_exit()
    assert word(box.send(script)) == "already"
    assert len(box.starts()) == 1


def test_a_launch_after_its_deadline_is_refused_and_runs_nothing(box: Box) -> None:
    result = box.send(box.launch(not_after=int(time.time()) - 1))
    assert word(result) == "refused late"
    assert not box.run_dir().exists()
    assert box.starts() == []


def test_a_short_brief_is_not_taken(box: Box) -> None:
    result = box.send(box.launch(brief=b"the whole brief"), brief=b"the who")
    assert word(result) == "short"
    assert not box.run_dir().exists()
    assert box.starts() == []
    assert word(box.send(box.launch(brief=b"the whole brief"), brief=b"the whole brief")) == "started"


def test_a_second_tag_of_the_job_is_busy_while_the_first_runs(box: Box) -> None:
    assert word(box.send(box.launch(lines=50, pause=0.1))) == "started"
    wait_file(box.count)
    other = box.make_target(remote.new_tag())
    result = box.transport.exchange(
        remote.ssh_argv(other, box.launch(target=other)), timeout=30, input=b"the brief"
    )
    assert word(result) == "busy"
    assert len(box.starts()) == 1
    assert (box.run_dir(other) / "exit").read_text().strip() == "125"
    current = Path(remote.run_dir(box.target)) / "current"
    assert current.read_text().strip() == box.target.tag


def test_a_new_tag_may_start_once_the_first_has_exited(box: Box) -> None:
    assert word(box.send(box.launch())) == "started"
    box.wait_exit()
    other = box.make_target(remote.new_tag())
    result = box.transport.exchange(
        remote.ssh_argv(other, box.launch(target=other)), timeout=30, input=b"the brief"
    )
    assert word(result) == "started"
    box.wait_exit(other)
    assert len(box.starts()) == 2


def test_without_setsid_the_launch_detaches_with_perl(
    box: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = link_path_without(
        tmp_path / "no-setsid", os.environ["PATH"].split(os.pathsep), {"setsid", "perl"}
    )
    perl = shutil.which("perl")
    assert perl and not (bare / "setsid").exists()
    (bare / "perl").write_text(f'#!/bin/sh\nsleep 0.5\nexec {perl} "$@"\n')
    (bare / "perl").chmod(0o755)
    monkeypatch.setenv("FAKE_SSH_PATH", str(bare))
    result = box.send(box.launch(lines=10, pause=0.1))
    assert word(result) == "started"
    harness = int(wait_file(box.count).split()[0])
    wrapper, start = (int(x) for x in (box.run_dir() / "pid").read_text().split())
    assert os.getsid(start) == start and os.getsid(wrapper) == wrapper
    assert os.getsid(harness) == start
    assert box.wait_exit() == "0"
    assert len(box.starts()) == 1


def test_darwin_launch_records_the_start_and_polls_it(
    box: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac = Mac(tmp_path)
    monkeypatch.setenv("PATH", mac.path(os.environ["PATH"]))
    assert word(box.send(box.launch(lines=30, pause=0.1))) == "started"
    wrapper, start = (int(x) for x in (box.run_dir() / "pid").read_text().split())
    record = Path(box.target.job_dir) / remote.start_record(box.target.require_tag())
    fields = wait_file(record).split()
    assert fields[0] == str(start) and fields[2] == box.target.tag
    assert box.poll()[0][1] == "running"
    assert box.wait_exit() == "0"
    head, data = box.poll()
    assert head[1:] == ["exited", "0"] and data.endswith(b"ORCH-HANDOFF: 123456\n")


def test_a_poll_never_fences_the_darwin_start_it_follows(
    box: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex PR #129 r1 F1: the wrapper wrote `pid` before the start wrote its record."""
    mac = Mac(tmp_path)
    monkeypatch.setenv("PATH", mac.path(os.environ["PATH"]))
    gate, paused = tmp_path / "gate", tmp_path / "paused"
    gate.touch()
    mac.pause_starts(gate, paused)
    record = Path(box.target.job_dir) / remote.start_record(box.target.require_tag())
    try:
        assert word(box.send(box.launch(lines=1, pause=0))) == "started"
        deadline = time.monotonic() + 10
        while not paused.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert box.poll()[0][1] == "unsure"
        assert box.poll()[0][1] == "unsure"
        assert not record.exists()
    finally:
        gate.unlink(missing_ok=True)
    assert box.wait_exit() == "0"
    assert len(box.starts()) == 1
    assert record.read_text().split()[2] == box.target.tag


# --- the poll ---------------------------------------------------------------


def test_poll_reports_none_for_a_tag_never_launched(box: Box) -> None:
    assert box.poll() == (["0", "none"], b"")


def test_poll_reads_exact_slices_of_the_log_and_the_exit(box: Box) -> None:
    assert word(box.send(box.launch(lines=2, pause=0))) == "started"
    box.wait_exit()
    whole = (box.run_dir() / "log").read_bytes()
    head, data = box.poll(0, 10)
    assert head == [str(len(whole)), "exited", "0"] and data == whole[:10]
    head, data = box.poll(10, 10_000)
    assert data == whole[10:]
    assert box.poll(len(whole))[1] == b""


def test_poll_reports_running_then_exited(box: Box) -> None:
    assert word(box.send(box.launch(lines=40, pause=0.1))) == "started"
    assert box.poll()[0][1] == "running"
    box.wait_exit()
    assert box.poll()[0][1:] == ["exited", "0"]


def test_poll_reports_gone_for_a_killed_worker_with_no_exit(box: Box) -> None:
    assert word(box.send(box.launch(lines=100, pause=0.1))) == "started"
    wrapper, start = (int(x) for x in (box.run_dir() / "pid").read_text().split())
    os.kill(wrapper, signal.SIGKILL)
    os.killpg(start, signal.SIGKILL)
    assert wait_gone(wrapper) and wait_gone(start)
    deadline = time.monotonic() + 10
    while box.poll()[0][1] != "gone":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert not (box.run_dir() / "exit").exists()


def test_poll_is_unsure_while_the_start_has_not_recorded_itself(box: Box) -> None:
    box.run_dir().mkdir(parents=True)
    assert box.poll()[0][1] == "unsure"


def test_stop_reaches_the_detached_worker_and_the_wrapper_records_it(box: Box) -> None:
    assert word(box.send(box.launch(lines=100, pause=0.1))) == "started"
    harness = int(wait_file(box.count).split()[0])
    assert remote.stop_worker(box.transport, box.target)
    assert wait_gone(harness)
    assert box.wait_exit() == str(128 + signal.SIGTERM)
    deadline = time.monotonic() + 5
    while remote.check_worker(box.transport, box.target) != remote.GONE:
        assert time.monotonic() < deadline, "the run is gone once its session keeper left"
        time.sleep(0.1)


# --- the follower: backoff, grace, partial transfers ------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class RecordingSink(io.BytesIO):
    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.flushes: list[tuple[float, bytes]] = []

    def flush(self) -> None:
        super().flush()
        self.flushes.append((self.clock(), self.getvalue()))


class Script:
    """A transport that answers each call from a list (then repeats the last)."""

    def __init__(self, answers: list[remote.Exchanged]):
        self.answers = answers
        self.calls: list[str] = []

    def exchange(self, argv, *, timeout, input=b""):
        self.calls.append(argv[-1])
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def run(self, argv, *, timeout):
        self.calls.append(argv[-1])
        return 0


def launched(word_: str = "started") -> remote.Exchanged:
    return remote.Exchanged(0, f"{remote.LAUNCH_MARK} {word_}\n".encode(), "")


def polled(size: int, state: str, data: bytes = b"") -> remote.Exchanged:
    return remote.Exchanged(0, data, f"{remote.FOLLOW_MARK} {size} {state}\n")


DROP = remote.Exchanged(255, b"", "")


def follower(
    transport, clock: Clock, sink, grace: float = 600.0, *, steer_spool: Path | None = None, log=None,
    steer_relay: bool = True,
) -> Follower:
    target = remote.RemoteTarget(
        device="pc", alias=ALIAS, user="codex-bot", workdir_root="/w", job_id="job1",
        tag="0" * 32,
    )
    return Follower(transport, target, sink, log=log or (lambda _: None), grace=grace,
                    clock=clock, sleep=clock.sleep, steer_spool=steer_spool, steer_relay=steer_relay)


def test_backoff_doubles_from_two_seconds_to_a_minute() -> None:
    assert [backoff(n) for n in range(8)] == [2, 4, 8, 16, 32, 60, 60, 60]


def test_launch_retries_a_dropped_call_with_backoff_then_follows(tmp_path: Path) -> None:
    clock = Clock()
    sink = (tmp_path / "out").open("wb")
    transport = Script([DROP, DROP, DROP, launched("already"), polled(3, "exited 0", b"ok\n")])
    end = follower(transport, clock, sink).run("LAUNCH", b"", Stop())
    sink.close()
    assert (end.kind, end.code) == (EXITED, 0)
    assert clock.slept == [2, 4, 8]
    assert transport.calls[:4] == ["LAUNCH"] * 4
    assert (tmp_path / "out").read_bytes() == b"ok\n"


def test_a_refused_launch_ends_without_a_follow(tmp_path: Path) -> None:
    clock = Clock()
    transport = Script([launched("refused late")])
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", Stop())
    assert (end.kind, end.code) == (REFUSED, remote.START_REFUSED)
    assert transport.calls == ["LAUNCH"]
    assert not end.in_transit


def test_a_refused_launch_after_a_short_answer_has_nothing_in_transit(tmp_path: Path) -> None:
    clock = Clock()
    transport = Script([launched("short"), launched("refused rundir")])
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", Stop())
    assert (end.kind, end.code, end.in_transit) == (REFUSED, remote.START_REFUSED, False)


def test_a_refused_launch_after_an_unanswered_call_may_still_have_one_in_transit(
    tmp_path: Path,
) -> None:
    clock = Clock()
    transport = Script([DROP, launched("refused rundir")])
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", Stop())
    assert (end.kind, end.code, end.in_transit) == (REFUSED, remote.START_REFUSED, True)


def test_healthy_polls_cap_at_one_second_and_relay_bytes() -> None:
    clock = Clock()
    sink = RecordingSink(clock)
    transport = Script([
        launched(),
        polled(4, "running", b"one\n"),
        polled(4, "running"),
        polled(4, "running"),
        polled(4, "running"),
        polled(4, "running"),
        polled(8, "running", b"two\n"),
        polled(8, "running"),
        polled(13, "exited 9", b"done\n"),
    ])
    end = follower(transport, clock, sink).run("LAUNCH", b"", Stop())

    assert (end.kind, end.code) == (EXITED, 9)
    assert clock.slept == [0.25, 0.5, 1, 1, 1, 1, 1]
    assert sink.flushes == [
        (1000.0, b"one\n"),
        (1003.75, b"one\ntwo\n"),
        (1005.75, b"one\ntwo\ndone\n"),
    ]
    assert sink.getvalue() == b"one\ntwo\ndone\n"


def test_follower_drains_chunks_without_sleeping() -> None:
    clock = Clock()
    sink = RecordingSink(clock)
    running_chunks = [b"a" * CHUNK_BYTES, b"b" * CHUNK_BYTES, b"running\n"]
    terminal_chunks = [b"c" * CHUNK_BYTES, b"d" * CHUNK_BYTES, b"done\n"]
    running_size = sum(map(len, running_chunks))
    exit_size = running_size + sum(map(len, terminal_chunks))
    transport = Script([
        launched(),
        *[polled(running_size, "running", chunk) for chunk in running_chunks],
        *[polled(exit_size, "exited 7", chunk) for chunk in terminal_chunks],
    ])
    run = follower(transport, clock, sink)
    end = run.run("LAUNCH", b"", Stop())

    assert (end.kind, end.code) == (EXITED, 7)
    assert clock.slept == [0.25]
    assert [at for at, _ in sink.flushes] == [1000.0] * 3 + [1000.25] * 3
    assert transport.calls == ["LAUNCH", *[
        remote.poll_script(run.target, offset, CHUNK_BYTES) for offset in (
            0, CHUNK_BYTES, 2 * CHUNK_BYTES,
            running_size, running_size + CHUNK_BYTES, running_size + 2 * CHUNK_BYTES,
        )
    ]]
    assert sink.getvalue() == b"".join(running_chunks + terminal_chunks)


def test_a_partial_transfer_is_discarded_and_fetched_again() -> None:
    clock = Clock()
    sink = RecordingSink(clock)
    transport = Script([
        launched(),
        polled(6, "running", b"prefix"),
        polled(10, "running", b"01"),
        remote.Exchanged(255, b"0123", f"{remote.FOLLOW_MARK} 10 running\n"),
        polled(10, "running", b"0123"),
        DROP,
        polled(12, "exited 0", b"ab"),
    ])
    run = follower(transport, clock, sink)
    end = run.run("LAUNCH", b"", Stop())

    assert (end.kind, end.code) == (EXITED, 0)
    assert clock.slept == [0.25, 2, 4, 0.5, 2]
    assert transport.calls == ["LAUNCH", *[
        remote.poll_script(run.target, offset, CHUNK_BYTES) for offset in (0, 6, 6, 6, 10, 10)
    ]]
    assert sink.flushes == [
        (1000.0, b"prefix"),
        (1006.25, b"prefix0123"),
        (1008.75, b"prefix0123ab"),
    ]
    assert sink.getvalue() == b"prefix0123ab"


def test_drops_shorter_than_the_grace_window_never_end_the_follow(tmp_path: Path) -> None:
    clock = Clock()
    transport = Script([launched(), polled(0, "running"), *[DROP] * 9, polled(0, "exited 3")])
    end = follower(transport, clock, (tmp_path / "out").open("wb"), grace=600).run(
        "LAUNCH", b"", Stop()
    )
    assert (end.kind, end.code) == (EXITED, 3)
    assert sum(clock.slept) < 600


def test_no_answer_for_the_grace_window_is_lost(tmp_path: Path) -> None:
    clock = Clock()
    transport = Script([launched(), polled(0, "running"), DROP])
    end = follower(transport, clock, (tmp_path / "out").open("wb"), grace=300).run(
        "LAUNCH", b"", Stop()
    )
    assert end.kind == LOST
    assert 300 <= clock.now - 1000 < 300 + 61


def test_an_unsure_device_does_not_hold_the_follow_forever(tmp_path: Path) -> None:
    clock = Clock()
    transport = Script([launched(), polled(0, "unsure")])
    end = follower(transport, clock, (tmp_path / "out").open("wb"), grace=60).run(
        "LAUNCH", b"", Stop()
    )
    assert end.kind == LOST


def test_a_worker_gone_without_an_exit_status_ends_as_gone(tmp_path: Path) -> None:
    clock = Clock()
    transport = Script([launched(), polled(0, "running"), polled(0, "gone")])
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", Stop())
    assert end.kind == GONE


def test_a_cancel_stops_the_worker_and_follows_it_until_it_exits(tmp_path: Path) -> None:
    clock = Clock()
    control = Stop()
    control.signum = signal.SIGTERM
    transport = Script([launched(), polled(0, "running"), polled(0, "exited 143")])
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", control)
    assert (end.kind, end.code) == (STOPPED, 143)
    assert any("kill -TERM" in call for call in transport.calls)


class IgnoresTerm(Script):
    """A worker that runs on until a SIGKILL stop reaches it; when, on the clock."""

    def __init__(self, clock: Clock):
        super().__init__([launched(), polled(0, "running")])
        self.clock = clock
        self.killed_at: float | None = None

    def exchange(self, argv, *, timeout, input=b""):
        answer = super().exchange(argv, timeout=timeout, input=input)
        return polled(0, "gone") if self.killed_at is not None else answer

    def run(self, argv, *, timeout):
        if "kill -KILL" in argv[-1] and self.killed_at is None:
            self.killed_at = self.clock.now
        return super().run(argv, timeout=timeout)


def test_a_worker_that_ignores_sigterm_is_killed_and_followed_until_gone(
    tmp_path: Path,
) -> None:
    """Codex PR #129 r1 F2: a cancel ends only once the worker is gone."""
    clock = Clock()
    control = Stop()
    control.signum = signal.SIGTERM
    transport = IgnoresTerm(clock)
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", control)
    assert (end.kind, end.code, end.detail) == (STOPPED, 143, "")
    stops = [call for call in transport.calls if "kill -" in call and "kill -0" not in call]
    assert "kill -TERM" in stops[0]
    assert transport.killed_at is not None
    assert KILL_AFTER_SECONDS <= transport.killed_at - 1000 < KILL_AFTER_SECONDS + 10
    assert clock.now < transport.killed_at + 10


class ExitsWhenKilled(IgnoresTerm):
    def exchange(self, argv, *, timeout, input=b""):
        answer = Script.exchange(self, argv, timeout=timeout, input=input)
        return polled(0, "exited 137") if self.killed_at is not None else answer


def test_a_cancelled_run_ends_with_the_runners_signal_not_the_workers_sigkill(
    tmp_path: Path,
) -> None:
    clock = Clock()
    control = Stop()
    control.signum = signal.SIGTERM
    transport = ExitsWhenKilled(clock)
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", control)
    assert transport.killed_at is not None
    assert (end.kind, end.code) == (STOPPED, 128 + signal.SIGTERM)


def test_a_worker_alive_after_sigkill_is_not_confirmed_stopped_after_two_minutes(
    tmp_path: Path,
) -> None:
    clock = Clock()
    control = Stop()
    control.signum = signal.SIGTERM
    transport = Script([launched(), polled(0, "running")])
    end = follower(transport, clock, (tmp_path / "out").open("wb")).run("LAUNCH", b"", control)
    assert (end.kind, end.code, end.detail) == (STOPPED, 143, "not confirmed stopped")
    assert any("kill -KILL" in call for call in transport.calls)
    assert STOP_GRACE_SECONDS <= clock.now - 1000 < STOP_GRACE_SECONDS + 10


# --- the follower over the fake ssh: drops and late delivery ----------------


def test_follow_through_dropped_polls_relays_the_log_byte_for_byte(
    box: Box, tmp_path: Path
) -> None:
    sink_path = tmp_path / "relayed"
    release = tmp_path / "release"
    script = box.launch(command=[
        sys.executable, "-c", HARNESS, str(box.count), "3", "0", str(release),
    ])
    logs: list[str] = []
    drop: Path | None = None

    class DropMidway(Stop):
        def wait(self, seconds: float) -> None:
            nonlocal drop
            if drop is None:
                wait_file(box.count)
                assert any("launched on" in line for line in logs), logs
                assert not any("lost the link" in line for line in logs), logs
                assert not (box.run_dir() / "exit").exists()
                drop = box.ssh.fault(ALIAS, "drop-after", 0)
                assert drop.exists()
            elif drop.exists():
                assert any("lost the link" in line for line in logs), logs
                drop.unlink()
                release.touch()
            super().wait(seconds)

    with sink_path.open("wb") as sink:
        end = Follower(box.transport, box.target, sink, log=logs.append, grace=120).run(
            script, b"the brief", DropMidway()
        )
    assert (end.kind, end.code) == (EXITED, 0)
    assert drop is not None and not drop.exists()
    assert release.exists()
    assert any("lost the link" in line for line in logs), logs
    assert any("reattached to" in line for line in logs), logs
    assert len(box.starts()) == 1
    assert sink_path.read_bytes() == (box.run_dir() / "log").read_bytes()
    assert sink_path.read_bytes().endswith(b"ORCH-HANDOFF: 123456\n")


def test_a_late_launch_delivery_never_starts_a_second_harness(box: Box, tmp_path: Path) -> None:
    """Done-when: the first launch reaches the device after the box gave up on it."""
    late = box.ssh.fault(ALIAS, "delay-detached", 3)
    script = box.launch(lines=20, pause=0.1)
    calls: list[int] = []

    class Transport(remote.SshTransport):
        def exchange(self, argv, *, timeout, input=b""):
            calls.append(1)
            if len(calls) == 2:
                late.unlink()  # the retry goes through at once
            return super().exchange(argv, timeout=timeout, input=input)

    with (tmp_path / "relayed").open("wb") as sink:
        end = Follower(Transport(), box.target, sink, log=lambda _: None, grace=120,
                       call_timeout=1, sleep=lambda s: time.sleep(min(s, 0.2))).run(
            script, b"the brief", Stop()
        )
    assert (end.kind, end.code) == (EXITED, 0)
    time.sleep(3)  # the late copy of the first launch has arrived by now
    assert len(box.starts()) == 1
    assert (tmp_path / "relayed").read_bytes().endswith(b"ORCH-HANDOFF: 123456\n")


def test_a_late_launch_past_its_deadline_starts_nothing(box: Box) -> None:
    box.ssh.fault(ALIAS, "delay-detached", 2)
    script = box.launch(not_after=int(time.time()) + 1)
    result = box.send(script, timeout=0.5)
    assert result.code == 255  # the box gave up on the call
    time.sleep(3)
    assert box.starts() == []
    assert not box.run_dir().exists()


def steer_request(box: Box) -> tuple[steer_control.SteerRequest, bytes, str]:
    request = steer_control.new_request(box.target.job_id, "nudge", "max", text="look at the failing test")
    body = (json.dumps(dataclasses.asdict(request)) + "\n").encode()
    return request, body, f"{time.time_ns():020d}-{request.id}.json"


def steer_word(stdout: bytes) -> str | None:
    return remote._marked(stdout.decode(), remote.STEER_MARK)


def the_steer_file(box: Box, request: steer_control.SteerRequest) -> Path:
    steer = box.run_dir() / "steer"
    files = list(steer.glob(f"*-{request.id}.json"))
    assert len(files) == 1, files
    assert list(steer.glob(".*.tmp")) == []
    assert steer_control.parse_request(json.loads(files[0].read_bytes())) == request
    return files[0]


def wait_for(done, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_a_steer_lands_in_a_live_starts_dir_and_touches_nothing_else(box: Box, tmp_path: Path) -> None:
    release = tmp_path / "release"
    launch = box.launch(command=[sys.executable, "-c", HARNESS, str(box.count), "3", "0", str(release)])
    assert word(box.send(launch)) == "started"
    harness = int(wait_file(box.count).split()[0])
    before = sorted(path.name for path in box.run_dir().iterdir())
    request, body, name = steer_request(box)

    result = box.send(remote.steer_relay_script(box.target, request.id, name), brief=body)

    assert result.code == 0 and steer_word(result.stdout) == "relayed"
    steer = box.run_dir() / "steer"
    assert steer.stat().st_mode & 0o777 == 0o700
    landed = the_steer_file(box, request)
    assert landed.name == name and landed.stat().st_mode & 0o777 == 0o640
    assert not gone(harness) and len(box.starts()) == 1
    assert sorted(path.name for path in box.run_dir().iterdir() if path.name != "steer") == before
    release.touch()
    assert box.wait_exit() == "0"


def set_default_acl(directory: Path, text: str) -> None:
    library = ctypes.util.find_library("acl")
    if library is None:
        pytest.skip("libacl is not installed")
    libacl = ctypes.CDLL(library, use_errno=True)
    libacl.acl_from_text.restype = ctypes.c_void_p
    libacl.acl_from_text.argtypes = [ctypes.c_char_p]
    libacl.acl_set_file.argtypes = [ctypes.c_char_p, ctypes.c_uint, ctypes.c_void_p]
    libacl.acl_free.argtypes = [ctypes.c_void_p]
    acl = libacl.acl_from_text(text.encode())
    assert acl, text
    try:
        if libacl.acl_set_file(str(directory).encode(), ACL_TYPE_DEFAULT, acl) != 0:
            pytest.skip(f"default ACLs are not supported here: {os.strerror(ctypes.get_errno())}")
    finally:
        libacl.acl_free(acl)


@pytest.mark.parametrize("acl", ["u::rwx,g::---,o::---", "u::rwx,g::rwx,o::rwx"])
@pytest.mark.parametrize("pre_made", [False, True])
def test_a_steer_lands_with_exact_modes_under_a_default_acl(box: Box, acl: str, pre_made: bool) -> None:
    start = box.run_dir()
    start.mkdir(parents=True)
    set_default_acl(start, acl)
    if pre_made:
        (start / "steer").mkdir()
    request, body, name = steer_request(box)

    result = box.send(remote.steer_relay_script(box.target, request.id, name), brief=body)

    assert steer_word(result.stdout) == "relayed", result
    assert stat.S_IMODE((start / "steer").stat().st_mode) == 0o700
    assert stat.S_IMODE(the_steer_file(box, request).stat().st_mode) == 0o640


@pytest.mark.parametrize(
    "steer_mode", [None, 0o3755, 0o2700], ids=["made", "pre-made-setgid-sticky", "pre-made-setgid"]
)
def test_a_steer_dir_drops_inherited_special_bits(box: Box, steer_mode: int | None) -> None:
    start = box.run_dir()
    start.mkdir(parents=True)
    start.chmod(0o2750)
    if steer_mode is not None:
        (start / "steer").mkdir()
        (start / "steer").chmod(steer_mode)
    request, body, name = steer_request(box)

    result = box.send(remote.steer_relay_script(box.target, request.id, name), brief=body)

    assert steer_word(result.stdout) == "relayed", result
    assert stat.S_IMODE((start / "steer").stat().st_mode) == 0o700
    assert stat.S_IMODE(the_steer_file(box, request).stat().st_mode) == 0o640


def test_a_steer_lands_under_a_chmod_that_stops_options_at_the_mode(box: Box) -> None:
    chmod = box.ssh.bin / "chmod"
    chmod.write_text(f'#!/bin/sh\nexec env POSIXLY_CORRECT=1 {shutil.which("chmod")} "$@"\n')
    chmod.chmod(0o755)
    box.run_dir().mkdir(parents=True)
    request, body, name = steer_request(box)

    result = box.send(remote.steer_relay_script(box.target, request.id, name), brief=body)

    assert steer_word(result.stdout) == "relayed", result
    assert stat.S_IMODE((box.run_dir() / "steer").stat().st_mode) == 0o700
    assert stat.S_IMODE(the_steer_file(box, request).stat().st_mode) == 0o640


def test_a_steer_for_a_missing_start_creates_nothing(box: Box) -> None:
    request, body, name = steer_request(box)
    script = remote.steer_relay_script(box.target, request.id, name)
    runs = Path(remote.run_dir(box.target))

    first = box.send(script, brief=body)
    runs.mkdir(parents=True)
    second = box.send(script, brief=body)

    for result in (first, second):
        assert result.code == 0 and steer_word(result.stdout) is None, result
    assert list(runs.iterdir()) == []


def test_a_truncated_steer_body_is_never_published(box: Box) -> None:
    box.run_dir().mkdir(parents=True)
    request, body, name = steer_request(box)

    result = box.send(remote.steer_relay_script(box.target, request.id, name), brief=body[:-1])

    assert steer_word(result.stdout) is None
    assert list((box.run_dir() / "steer").iterdir()) == []


def test_a_steer_relay_refuses_a_bad_id_name_or_tag(box: Box) -> None:
    request, _, name = steer_request(box)
    other = steer_control.new_request(box.target.job_id, "pause", "max")
    cases = [
        (box.target, "short", name),
        (box.target, other.id, name),
        (box.target, request.id, f"../{name}"),
        (box.target, request.id, f"{request.id}.json"),
        (dataclasses.replace(box.target, tag=None), request.id, name),
    ]
    for target, request_id, spool_name in cases:
        with pytest.raises(remote.RemoteError):
            remote.steer_relay_script(target, request_id, spool_name)


def test_a_repeated_steer_lands_once(box: Box) -> None:
    box.run_dir().mkdir(parents=True)
    request, body, name = steer_request(box)
    script = remote.steer_relay_script(box.target, request.id, name)

    words = [steer_word(box.send(script, brief=body).stdout) for _ in range(2)]

    assert words == ["relayed", "already"]
    assert the_steer_file(box, request).name == name


def test_two_overlapping_steers_land_once(box: Box) -> None:
    box.run_dir().mkdir(parents=True)
    request, body, name = steer_request(box)
    argv = remote.ssh_argv(box.target, remote.steer_relay_script(box.target, request.id, name))
    steer = box.run_dir() / "steer"
    half = len(body) // 2
    clients = [
        subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        for _ in range(2)
    ]
    try:
        for client in clients:
            client.stdin.write(body[:half])
            client.stdin.flush()
        wait_for(lambda: len(list(steer.glob(f".{request.id}.*.tmp"))) == 2)
        for client in clients:
            client.stdin.write(body[half:])
            client.stdin.close()
        words = sorted(steer_word(client.stdout.read()) or "" for client in clients)
        assert [client.wait(timeout=30) for client in clients] == [0, 0]
    finally:
        for client in clients:
            client.kill()
            client.wait()

    assert words == ["already", "relayed"]
    assert the_steer_file(box, request).name == name


def test_a_steer_through_a_dropped_link_lands_once(box: Box) -> None:
    box.run_dir().mkdir(parents=True)
    request, body, name = steer_request(box)
    script = remote.steer_relay_script(box.target, request.id, name)
    steer = box.run_dir() / "steer"
    drop = box.ssh.fault(ALIAS, "drop-after", 0)

    assert box.send(script, brief=body).code == 255
    wait_for(lambda: (steer / name).exists() and not list(steer.glob(".*.tmp")))
    drop.unlink()

    assert steer_word(box.send(script, brief=body).stdout) == "already"
    assert the_steer_file(box, request).name == name


# --- the follower relays the box's steer requests ----------------------------


def relay_answer(word_: str) -> remote.Exchanged:
    return remote.Exchanged(0, f"{remote.STEER_MARK} {word_}\n".encode(), "")


class Relays(Script):
    """Script for polls; steer relay calls answer from their own list."""

    def __init__(self, answers: list[remote.Exchanged], relays: list[remote.Exchanged],
                 spool: Path | None = None):
        super().__init__(answers)
        self.relays = relays
        self.spool = spool
        self.steers: list[str] = []
        self.pending: list[list[str]] = []

    def exchange(self, argv, *, timeout, input=b""):
        if remote.STEER_MARK not in argv[-1]:
            return super().exchange(argv, timeout=timeout, input=input)
        self.calls.append(argv[-1])
        self.steers.append(argv[-1])
        if self.spool is not None:
            self.pending.append([r.id for r in steer_control.poll_requests(self.spool, "job1")])
        return self.relays.pop(0) if len(self.relays) > 1 else self.relays[0]


def make_spool(tmp_path: Path) -> Path:
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    return spool


def enqueue(spool: Path, job_id: str = "job1") -> steer_control.SteerRequest:
    request = steer_control.new_request(job_id, "nudge", "max", text="look at the failing test")
    steer_control.enqueue_request(spool, request)
    return request


def relay_script(run: Follower, request: steer_control.SteerRequest) -> str:
    name = f"{round(request.created_at * 1e9):020d}-{request.id}.json"
    return remote.steer_relay_script(run.target, request.id, name)


def acks(spool: Path) -> dict[str, dict]:
    bodies = [json.loads(path.read_bytes()) for path in spool.glob("*.json")]
    return {body["id"]: body.get("ack") for body in bodies}


def stops(calls: list[str]) -> list[str]:
    return [call for call in calls if "kill -" in call and "kill -0" not in call]


def test_pending_steers_are_relayed_in_enqueue_order_and_acked(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    first, second = enqueue(spool), enqueue(spool)
    clock = Clock()
    transport = Relays(
        [launched(), polled(0, "running"), polled(0, "running"), polled(0, "exited 0")],
        [relay_answer("relayed"), relay_answer("already")],
    )
    run = follower(transport, clock, io.BytesIO(), steer_spool=spool)
    end = run.run("LAUNCH", b"", Stop())

    assert (end.kind, end.code) == (EXITED, 0)
    assert transport.steers == [relay_script(run, first), relay_script(run, second)]
    assert {k: (v["status"], v["detail"]) for k, v in acks(spool).items()} == {
        first.id: ("applied", "relayed to pc"),
        second.id: ("applied", "relayed to pc"),
    }
    assert steer_control.poll_requests(spool, "job1") == []
    assert stops(transport.calls) == []


def test_a_follow_that_cannot_steer_rejects_each_pending_steer_without_a_relay(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    first, second = enqueue(spool), enqueue(spool)
    transport = Relays([launched(), polled(0, "running"), polled(0, "exited 0")], [relay_answer("relayed")])
    end = follower(transport, Clock(), io.BytesIO(), steer_spool=spool, steer_relay=False).run(
        "LAUNCH", b"", Stop()
    )

    assert (end.kind, end.code) == (EXITED, 0)
    assert transport.steers == []
    assert {k: (v["status"], v["detail"]) for k, v in acks(spool).items()} == {
        first.id: ("rejected", remote_follow.STEER_UNAVAILABLE),
        second.id: ("rejected", remote_follow.STEER_UNAVAILABLE),
    }
    assert remote_follow.STEER_UNAVAILABLE == "steer-unavailable"


def placed_follow(
    monkeypatch: pytest.MonkeyPatch, owner: str, argv: list[str], spool: Path | None,
    factory_root: str | None = "/home/{bot}/fac tory", *, budget: Budget | None = None,
    data: bytes = b"", output=None,
) -> tuple[Relays, remote.RemoteTarget, str, placed_run.PlacedRun]:
    monkeypatch.setattr(placed_run.time, "time", lambda: 1000.0)
    if spool is None:
        monkeypatch.delenv(steer_control.SPOOL_ENV, raising=False)
    else:
        monkeypatch.setenv(steer_control.SPOOL_ENV, str(spool))
    target = remote.RemoteTarget(
        device="pc", alias=f"fakepc-{owner}-bot", user=f"{owner}-bot", workdir_root="/w",
        job_id="job1", tag="0" * 32,
    )
    device = Device(name="pc", slot_max=1, harnesses={owner: f"{owner}-bot"}, factory_root=factory_root)
    transport = Relays(
        [launched(), polled(len(data), "running", data), polled(len(data), "exited 0")], [relay_answer("relayed")]
    )
    run = placed_run.PlacedRun(
        pool=None, placement=None, device=device, owner=owner, log=lambda _: None,
        transport=transport, account=f"{owner}-default", account_home=None, target=target,
    )
    assert run.follow(argv, {"ORCH_JOB_ID": "job1"}, b"brief", Stop(), budget=budget, output=output) == 0
    return transport, target, transport.calls[0], run


def launch_of(target: remote.RemoteTarget, argv: list[str], runner: tuple[str, ...] = (), **limits: int) -> str:
    start = remote.start_script(target, argv, {"ORCH_JOB_ID": "job1"}, runner=runner)
    return remote.launch_script(
        target, start, size=5, not_after=1000 + remote_follow.LAUNCH_TTL_SECONDS, **limits
    )


@pytest.mark.parametrize(("owner", "argv"), [
    ("cursor", ["cursor-agent", "-p"]),
    ("gemini", ["agy", "-p"]),
    ("cursor", ["/opt/bin/run-cursor", "-p"]),
], ids=["cursor", "agy", "cursor-wrapper"])
def test_a_placed_cursor_or_agy_job_starts_under_steer_run_and_relays_steers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, argv: list[str]
) -> None:
    spool = make_spool(tmp_path)
    request = enqueue(spool)
    transport, target, launch, run = placed_follow(monkeypatch, owner, argv, spool)

    runner = remote.orch_runner(
        f"/home/{owner}-bot/fac tory", "steer-run", "--spool", remote.run_file(target, "steer"),
        "--job-id", "job1", "--harness", owner, "--",
    )
    assert launch == launch_of(target, argv, runner)
    assert run.steer_state(argv, telemetry=True) == (True, "ok")
    assert len(transport.steers) == 1
    assert acks(spool)[request.id]["status"] == "applied"


@pytest.mark.parametrize(("owner", "argv", "spooled", "factory_root"), [
    ("cursor", ["cursor-agent", "-p"], False, "/home/{bot}/factory"),
    ("claude", ["claude", "-p"], True, "/home/{bot}/factory"),
    ("codex", ["codex", "exec", "--profile", "dev", "-"], True, "/home/{bot}/factory"),
    ("cursor", ["cursor-agent", "-p"], True, None),
], ids=["no-spool", "claude", "codex-refused", "no-factory-root"])
def test_a_placed_job_that_cannot_be_steered_starts_as_before_and_rejects_steers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, argv: list[str], spooled: bool,
    factory_root: str | None,
) -> None:
    spool = make_spool(tmp_path)
    request = enqueue(spool)
    if not spooled:
        monkeypatch.setattr(steer_control, "poll_requests", lambda *_a, **_k: pytest.fail("spool read"))
    transport, target, launch, run = placed_follow(
        monkeypatch, owner, argv, spool if spooled else None, factory_root
    )

    assert launch == launch_of(target, argv)
    assert not run.steer_state(argv, telemetry=True)[0]
    assert transport.steers == []
    if spooled:
        assert acks(spool)[request.id] | {"acked_at": 0} == {
            "status": "rejected", "detail": remote_follow.STEER_UNAVAILABLE, "acked_at": 0,
        }


def steer_target(workdir_root: str = "/w", tag: str = "0" * 32) -> remote.RemoteTarget:
    return remote.RemoteTarget(
        device="pc", alias="fakepc-cursor-bot", user="cursor-bot", workdir_root=workdir_root, job_id="job1", tag=tag,
    )


def steer_runner(target: remote.RemoteTarget, root: Path, spool: Path) -> tuple[str, ...]:
    device = Device(name="pc", slot_max=1, harnesses={"cursor": "cursor-bot"}, factory_root=str(root))
    runner, reason = placed_run._remote_steer_runner(target, device, "cursor", ["cursor-agent", "-p"], spool)
    assert reason == "ok"
    return runner


def steer_argv(target: remote.RemoteTarget, *command: str) -> list[str]:
    return [
        "steer-run", "--spool", remote.run_file(target, "steer"), "--job-id", "job1", "--harness", "cursor",
        "--", *command,
    ]


@pytest.mark.parametrize("python", FACTORY_PYTHONS)
def test_a_placed_steer_run_runs_bin_orch_under_the_factory_python_else_python3(
    tmp_path: Path, python: str
) -> None:
    home = tmp_path / "bot-home"
    home.mkdir()
    root, path_bin, seen = factory_pythons(tmp_path, home, python)
    target = steer_target()
    runner = steer_runner(target, root, tmp_path)

    result = subprocess.run(
        [*runner, "/bin/echo", "hi"], capture_output=True, text=True, timeout=30,
        env={"PATH": f"{path_bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(home)},
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(seen.read_text(encoding="utf-8")) == [python, steer_argv(target, "/bin/echo", "hi")]


@pytest.mark.parametrize("python", FACTORY_PYTHONS)
def test_a_launched_steer_run_from_an_account_home_runs_under_the_login_homes_factory_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, python: str
) -> None:
    ssh = Ssh(tmp_path)
    use_fake_ssh(monkeypatch, ssh)
    home = tmp_path / "bot-home"
    home.mkdir()
    root, path_bin, seen = factory_pythons(tmp_path, home, python)
    monkeypatch.setenv("FAKE_SSH_HOME", str(home))
    monkeypatch.setenv("PATH", f"{path_bin}{os.pathsep}{os.environ['PATH']}")
    target = steer_target(str(tmp_path / "work"), remote.new_tag())
    runner = steer_runner(target, root, tmp_path)
    env = harness_env("cursor", str(home / ".factory-accounts" / "cursor-b"))
    start = remote.start_script(target, ["/bin/echo", "hi"], env, runner=runner)
    launch = remote.launch_script(target, start, size=5, not_after=int(time.time()) + 600)

    result = remote.SshTransport().exchange(remote.ssh_argv(target, launch), timeout=30, input=b"brief")

    assert word(result) == "started"
    run = Path(remote.run_dir(target)) / target.require_tag()
    assert wait_file(run / "exit") == "0", (run / "log").read_bytes()
    assert past_uncontained((run / "log").read_bytes()) == b"hi\n"
    assert json.loads(seen.read_text(encoding="utf-8")) == [python, steer_argv(target, "/bin/echo", "hi")]


STEERED_ROOT = "/home/{bot}/factory"


@pytest.mark.parametrize(("owner", "argv", "spooled", "factory_root", "padded"), [
    ("cursor", ["cursor-agent", "-p"], True, STEERED_ROOT, True),
    ("gemini", ["agy", "-p"], True, STEERED_ROOT, True),
    ("cursor", ["cursor-agent", "-p"], False, STEERED_ROOT, False),
    ("claude", ["claude", "-p"], True, STEERED_ROOT, False),
    ("codex", ["codex", "exec", "-"], True, STEERED_ROOT, True),
    ("codex", ["codex", "exec", "--profile", "dev", "-"], True, STEERED_ROOT, False),
    ("cursor", ["cursor-agent", "-p"], True, None, False),
], ids=["cursor", "agy", "no-spool", "claude", "codex", "codex-refused", "no-factory-root"])
def test_a_steered_launch_carries_its_pause_credit_and_an_unsteered_one_its_exact_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, argv: list[str], spooled: bool,
    factory_root: str | None, padded: bool,
) -> None:
    budget = Budget(100.4, clock=lambda: 50.0, max_pause_seconds=1800)
    spool = make_spool(tmp_path) if spooled else None
    _, target, launch, run = placed_follow(monkeypatch, owner, argv, spool, factory_root, budget=budget)

    runner = remote.orch_runner(
        f"/home/{owner}-bot/factory", "steer-run", "--spool", remote.run_file(target, "steer"),
        "--job-id", "job1", "--harness", owner, "--",
    ) if padded else ()
    expected = 1901 if padded else 101
    assert launch == launch_of(target, argv, runner, budget=expected, grace=math.ceil(budget.grace))
    assert run.steer_state(argv, telemetry=True)[0] is padded


STEER_STATES = {phase: State(phase, resume_command("cursor", ("cursor-agent", "-p", "--force"))) for phase in Phase}


def steer_line(phase: Phase, op: str | None, text: str | None = None) -> bytes:
    event = ChildExited() if op is None else Steer(steer_control.new_request("job1", op, "max", text=text), "S-1")
    state, actions = step(STEER_STATES[phase], event)
    return transition_line(state, event, actions)


ASSISTANT = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}).encode() + b"\n"

class SteerStep(NamedTuple):
    line: bytes
    steer_row: tuple | None
    attention_paused: bool
    budget_paused: bool


STEER_FEED = [
    SteerStep(steer_line(Phase.RUNNING, "pause"), ("max", "pause", None, "applied"), True, True),
    SteerStep(steer_line(Phase.PAUSED, "nudge", "look"), ("max", "nudge", "look", "applied"), True, False),
    SteerStep(steer_line(Phase.PAUSED_TURN, None), None, True, True),
    SteerStep(steer_line(Phase.PAUSED, "resume"), ("max", "resume", None, "applied"), False, False),
    SteerStep(steer_line(Phase.RUNNING, "stop"), ("max", "stop", None, "applied"), False, False),
    SteerStep(steer_line(Phase.RUNNING, None), None, False, False),
]


def steer_rows(tmp_path: Path) -> list[tuple]:
    path = tmp_path / "state" / "stream.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [(r["actor"], r["op"], r["text"], r["status"]) for r in rows if r["kind"] == "steer"]


def on_budget(budget: Budget):
    return lambda op: budget.pause() if op == "pause" else budget.resume()


@pytest.mark.parametrize("steered", [True, False], ids=["steered", "unsteered"])
def test_device_steer_lines_drive_the_box_telemetry_and_budget_only_when_steered(
    tmp_path: Path, steered: bool,
) -> None:
    session, db, _, messages, clock, _ = _driven(tmp_path, harness="cursor")
    (tmp_path / "twin").mkdir()
    twin, _, _, _, twin_clock, _ = _driven(tmp_path / "twin", harness="cursor")
    budget = Budget(60, clock=lambda: clock["wall"])
    callback = on_budget(budget) if steered else None
    rows: list[tuple] = []
    for line, row, paused, budget_paused in STEER_FEED:
        twin.consume(io.BytesIO(ASSISTANT))
        session.consume(io.BytesIO(ASSISTANT), on_steer_budget=callback)
        for wall in (clock, twin_clock):
            wall["wall"] += 1
        session.consume(io.BytesIO(line), on_steer_budget=callback)
        session.flush()
        if steered and row is not None:
            rows.append(row)
        assert json.loads(_row(db)["attention"])["paused"] is (paused and steered), line
        assert budget.paused is (budget_paused and steered), line
    assert (session.summary.events, session.summary.last_event_at) == (
        twin.summary.events, twin.summary.last_event_at,
    )
    session.finish(0)
    assert steer_rows(tmp_path) == rows
    assert messages == []


def test_a_placed_steered_run_feeds_device_steer_lines_to_its_session_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, db, _, _, _, _ = _driven(tmp_path, harness="cursor")
    budget = Budget(600)
    data = ASSISTANT + steer_line(Phase.RUNNING, "pause")
    placed_follow(
        monkeypatch, "cursor", ["cursor-agent", "-p"], make_spool(tmp_path), budget=budget, data=data,
        output=lambda stream: session.consume(stream, on_steer_budget=on_budget(budget)),
    )
    session.flush()
    assert budget.paused
    assert json.loads(_row(db)["attention"])["paused"] is True
    assert session.summary.events == 1
    session.finish(0)
    assert steer_rows(tmp_path) == [("max", "pause", None, "applied")]


def stopping() -> Stop:
    control = Stop()
    control.signum = signal.SIGTERM
    return control


@pytest.mark.parametrize("polls, control", [
    ([polled(0, "unsure"), polled(0, "exited 0")], Stop),
    ([polled(0, "exited 0")], Stop),
    ([polled(0, "gone")], Stop),
    ([polled(0, "none")], Stop),
    ([DROP, polled(0, "exited 0")], Stop),
    ([polled(0, "running"), polled(0, "running"), polled(0, "exited 143")], stopping),
], ids=["unsure", "exited", "gone", "none", "dropped", "stopping"])
def test_only_a_running_poll_of_a_live_follow_relays(tmp_path: Path, polls, control) -> None:
    spool = make_spool(tmp_path)
    request = enqueue(spool)
    transport = Relays([launched(), *polls], [relay_answer("relayed")])
    follower(transport, Clock(), io.BytesIO(), steer_spool=spool).run("LAUNCH", b"", control())
    assert transport.steers == []
    assert steer_control.poll_requests(spool, "job1") == [request]


def test_a_failed_relay_stays_pending_and_holds_back_later_requests(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    first, second = enqueue(spool), enqueue(spool)
    transport = Relays(
        [launched(), *[polled(0, "running")] * 3, polled(0, "exited 0")],
        [DROP, remote.Exchanged(0, b"", ""), relay_answer("relayed")],
        spool,
    )
    run = follower(transport, Clock(), io.BytesIO(), steer_spool=spool)
    end = run.run("LAUNCH", b"", Stop())

    assert (end.kind, end.code) == (EXITED, 0)
    assert transport.steers == [relay_script(run, first)] * 3 + [relay_script(run, second)]
    assert transport.pending == [[first.id, second.id]] * 3 + [[second.id]]
    assert steer_control.poll_requests(spool, "job1") == []
    assert stops(transport.calls) == []


def test_dropped_relays_never_count_toward_the_grace_or_the_end(tmp_path: Path) -> None:
    polls = [launched(), *[polled(0, "running")] * 15, polled(0, "exited 0")]

    def follow(spool: Path | None) -> tuple[Relays, Clock, list[str], object]:
        clock, logs = Clock(), []
        transport = Relays(list(polls), [DROP])
        end = follower(transport, clock, io.BytesIO(), grace=10, steer_spool=spool,
                       log=logs.append).run("LAUNCH", b"", Stop())
        return transport, clock, logs, end

    spool = make_spool(tmp_path)
    request = enqueue(spool)
    transport, clock, logs, end = follow(spool)
    _, bare_clock, _, bare_end = follow(None)

    assert (end.kind, end.code) == (EXITED, 0) == (bare_end.kind, bare_end.code)
    assert sum(clock.slept) > 10
    assert clock.slept == bare_clock.slept
    assert len(transport.steers) == 15
    assert not any("lost the link" in line for line in logs), logs
    assert steer_control.poll_requests(spool, "job1") == [request]
    assert stops(transport.calls) == []


def test_the_dashboards_direct_modules_import_without_steer_control() -> None:
    probe = (
        "import sys\n"
        "sys.modules['lib.steer_control'] = None\n"
        "import lib.health, lib.dashboard_direct, lib.qa_evidence, lib.remote_follow\n"
    )
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(root)!r})\n{probe}"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr


def unreadable_entry(spool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    other = steer_control.enqueue_request(spool, steer_control.new_request("job2", "stop", "max"))
    other.chmod(0)


def failing_poll(spool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def poll(*_args, **_kwargs):
        raise steer_control.SteerError("steer spool is not readable: boom")
    monkeypatch.setattr(steer_control, "poll_requests", poll)


def failing_ack(spool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def ack(*_args, **_kwargs):
        raise OSError(28, "No space left on device", str(spool / f".{secrets.token_hex(6)}.tmp"))
    monkeypatch.setattr(steer_control, "ack_request", ack)


def unwritable_spool(spool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes a mode 0500 directory")
    spool.chmod(0o500)


@pytest.mark.parametrize("fault", [unreadable_entry, failing_poll, failing_ack, unwritable_spool])
def test_a_box_spool_error_is_logged_once_and_the_follow_carries_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault
) -> None:
    spool = make_spool(tmp_path)
    enqueue(spool)
    fault(spool, monkeypatch)
    logs: list[str] = []
    transport = Relays(
        [launched(), *[polled(0, "running")] * 4, polled(0, "exited 0")], [relay_answer("already")]
    )
    end = follower(transport, Clock(), io.BytesIO(), steer_spool=spool, log=logs.append).run(
        "LAUNCH", b"", Stop()
    )
    assert (end.kind, end.code) == (EXITED, 0)
    assert len([line for line in logs if line.startswith("steer relay:")]) == 1, logs
    assert stops(transport.calls) == []


def test_a_spool_poll_error_and_an_ack_error_are_each_logged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = make_spool(tmp_path)
    request = enqueue(spool)
    unreadable_entry(spool, monkeypatch)
    failing_ack(spool, monkeypatch)
    logs: list[str] = []
    transport = Relays(
        [launched(), *[polled(0, "running")] * 4, polled(0, "exited 0")], [relay_answer("already")]
    )
    end = follower(transport, Clock(), io.BytesIO(), steer_spool=spool, log=logs.append).run(
        "LAUNCH", b"", Stop()
    )
    assert (end.kind, end.code) == (EXITED, 0)
    steer_logs = [line for line in logs if line.startswith("steer relay:")]
    assert len(steer_logs) == 2, logs
    assert sum(request.id in line for line in steer_logs) == 1, logs


class SlowRelays(Relays):
    def __init__(self, answers, relays, clock: Clock, seconds: float):
        super().__init__(answers, relays)
        self.clock, self.seconds = clock, seconds

    def exchange(self, argv, *, timeout, input=b""):
        if remote.STEER_MARK in argv[-1]:
            self.clock.now += self.seconds
        return super().exchange(argv, timeout=timeout, input=input)


TIMED_OUT = remote.Exchanged(255, b"", "timed out after 60 seconds", timed_out=True)


@pytest.mark.parametrize("polls", [
    [polled(0, "running"), polled(0, "exited 0")],
    [polled(0, "running"), DROP, polled(0, "exited 0")],
    [polled(0, "running"), polled(0, "unsure"), polled(0, "exited 0")],
], ids=["running", "then-dropped", "then-unsure"])
def test_a_relay_that_times_out_never_spends_the_grace(tmp_path: Path, polls) -> None:
    spool = make_spool(tmp_path)
    enqueue(spool)
    clock = Clock()
    transport = SlowRelays([launched(), *polls], [TIMED_OUT], clock, 60.0)
    end = follower(transport, clock, io.BytesIO(), grace=60.0, steer_spool=spool).run(
        "LAUNCH", b"", Stop()
    )
    assert (end.kind, end.code) == (EXITED, 0), end
    assert len(transport.steers) == 1


class SlowEnvClear(Relays):
    def __init__(self, answers, relays, clock: Clock):
        super().__init__(answers, relays)
        self.clock = clock

    def run(self, argv, *, timeout):
        self.calls.append(argv[-1])
        self.clock.now += timeout
        return 255


ENV_POLL = remote.Exchanged(
    0, b"", f"{remote.WORKER_ENV_MARK} 41423d310000\n{remote.FOLLOW_MARK} 0 running\n"
)


@pytest.mark.parametrize("spool_kind", ["unset", "empty", "other-job", "pending"])
def test_an_env_clear_that_times_out_still_spends_the_grace(tmp_path: Path, spool_kind) -> None:
    spool = None if spool_kind == "unset" else make_spool(tmp_path)
    if spool_kind == "other-job":
        enqueue(spool, "job2")
    if spool_kind == "pending":
        enqueue(spool)
    clock = Clock()
    transport = SlowEnvClear([launched(), ENV_POLL, polled(0, "exited 0")],
                             [relay_answer("relayed")], clock)
    run = follower(transport, clock, io.BytesIO(), grace=60, steer_spool=spool)
    end = run.run("LAUNCH", b"", Stop())
    calls = ["launch" if c == "LAUNCH" else "env-clear"
             if c == remote.env_clear_script(run.target) else "poll"
             for c in transport.calls if c not in transport.steers]
    assert (end.kind, end.code) == (LOST, None), end
    assert calls == ["launch", "poll", "env-clear"]
    assert len(transport.steers) == (spool_kind == "pending")


def test_a_spool_with_no_request_for_the_job_makes_no_extra_call(tmp_path: Path) -> None:
    spool = make_spool(tmp_path)
    enqueue(spool, "job2")
    polls = [launched(), polled(4, "running", b"one\n"), polled(4, "running"),
             polled(4, "unsure"), DROP, polled(9, "exited 0", b"done\n")]

    def calls(steer_spool: Path | None) -> list[str]:
        transport = Relays(list(polls), [relay_answer("relayed")])
        follower(transport, Clock(), io.BytesIO(), steer_spool=steer_spool).run(
            "LAUNCH", b"", Stop()
        )
        return transport.calls

    assert calls(spool) == calls(None)


def test_a_steer_relayed_through_a_dropped_link_lands_once_and_is_acked(
    box: Box, tmp_path: Path
) -> None:
    spool = make_spool(tmp_path)
    request = enqueue(spool)
    release = tmp_path / "release"
    script = box.launch(command=[
        sys.executable, "-c", HARNESS, str(box.count), "3", "0", str(release),
    ])
    steer = box.run_dir() / "steer"
    relays: list[int] = []

    class DropsTheFirstRelay(remote.SshTransport):
        def exchange(self, argv, *, timeout, input=b""):
            if remote.STEER_MARK not in argv[-1]:
                return super().exchange(argv, timeout=timeout, input=input)
            relays.append(1)
            if len(relays) > 1:
                return super().exchange(argv, timeout=timeout, input=input)
            drop = box.ssh.fault(ALIAS, "drop-after", 0)
            result = super().exchange(argv, timeout=timeout, input=input)
            wait_for(lambda: list(steer.glob(f"*-{request.id}.json"))
                     and not list(steer.glob(".*.tmp")))
            drop.unlink()
            assert result.code == 255
            return result

    class ReleasesOnceAcked(Stop):
        def wait(self, seconds: float) -> None:
            if relays and not release.exists():
                assert len(list(steer.glob(f"*-{request.id}.json"))) == 1
                assert gone(int(wait_file(box.count).split()[0])) is False
                pending = steer_control.poll_requests(spool, "job1")
                if len(relays) == 1:
                    assert pending == [request]
                elif not pending:
                    release.touch()
            super().wait(seconds)

    with (tmp_path / "relayed").open("wb") as sink:
        end = Follower(DropsTheFirstRelay(), box.target, sink, log=lambda _: None, grace=120,
                       steer_spool=spool).run(script, b"the brief", ReleasesOnceAcked())

    assert (end.kind, end.code) == (EXITED, 0)
    assert len(relays) == 2
    assert release.exists()
    the_steer_file(box, request)
    assert acks(spool)[request.id]["detail"] == "relayed to pc"
    assert len(box.starts()) == 1
    calls = box.ssh.calls()
    relayed = [c for c in calls if remote.STEER_MARK in c["script"]]
    polls = [c for c in calls if remote.FOLLOW_MARK in c["script"]]
    assert len(relayed) == 2 and polls
    assert {(c["alias"], c["user"], tuple(c["options"])) for c in relayed + polls} == {
        (ALIAS, "codex-bot", tuple(polls[0]["options"]))
    }
