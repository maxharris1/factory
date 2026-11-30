"""The shared liveness probe, and the reaper for keeper and `_supervise` loops tests leave behind."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import procs
from tests.procs import alive, open_files

pytestmark = pytest.mark.spawns_group
needs_proc = pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")


def _child() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])


@needs_proc
def test_a_running_process_is_alive() -> None:
    child = _child()
    try:
        assert alive(child.pid)
    finally:
        child.kill()
        child.wait()


@needs_proc
def test_an_unreaped_zombie_is_not_alive() -> None:
    child = _child()
    child.kill()
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    try:
        assert not alive(child.pid)
    finally:
        child.wait()


@needs_proc
def test_a_reaped_process_is_not_alive() -> None:
    child = _child()
    child.kill()
    child.wait()
    assert not alive(child.pid)


@needs_proc
def test_a_process_reaped_right_after_the_signal_probe_is_not_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = _child()
    real_kill = os.kill

    def kill_then_reap(pid: int, sig: int) -> None:
        real_kill(pid, sig)
        if pid == child.pid and sig == 0:
            real_kill(pid, signal.SIGKILL)
            child.wait()

    monkeypatch.setattr(os, "kill", kill_then_reap)
    assert not alive(child.pid)


@needs_proc
def test_open_files_skips_an_fd_that_closes_mid_scan(tmp_path: Path, monkeypatch) -> None:
    held = tmp_path / "held"
    closing = tmp_path / "closing"
    held.touch()
    closing.touch()
    real_readlink = os.readlink
    with open(held), open(closing) as gone:
        vanished = f"/fd/{gone.fileno()}"

        def readlink(path, *args, **kwargs):
            if str(path).endswith(vanished):
                raise FileNotFoundError(path)
            return real_readlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "readlink", readlink)
        found = open_files(os.getpid())
    assert str(held.resolve()) in found
    assert str(closing.resolve()) not in found


def _group(pgid: int) -> list[procs.Proc]:
    return [proc for proc in procs.processes() if proc.pgid == pgid]


def _started(popen: subprocess.Popen, root: Path) -> list[procs.Proc]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if found := [proc for proc in procs.spawned([root]) if proc.pid == popen.pid]:
            return found
        time.sleep(0.05)
    raise AssertionError(f"pid {popen.pid} never matched under {root}")


def _keeper(cwd: Path, script: str = "sleep 60 & sleep 60; :", **options) -> subprocess.Popen:
    return subprocess.Popen(["sh", "-c", script, "orch-keeper"], cwd=cwd, **options)


def _assert_reaped(popen: subprocess.Popen, root: Path) -> None:
    members = _group(popen.pid)
    assert procs.reap([root])
    popen.wait(timeout=5)
    assert _group(popen.pid) == []
    assert not any(alive(proc.pid) for proc in members)


def test_reap_kills_a_keeper_group_and_its_straggler_child(tmp_path: Path) -> None:
    keeper = _keeper(tmp_path, start_new_session=True)
    _started(keeper, tmp_path)
    assert len(_group(keeper.pid)) >= 2
    _assert_reaped(keeper, tmp_path)


def test_reap_kills_a_supervise_loop_named_by_its_state_path(tmp_path: Path) -> None:
    script = tmp_path / "qa-worker-service.sh"
    script.write_text("sleep 60 & sleep 60\n", encoding="utf-8")
    loop = subprocess.Popen(
        ["bash", str(script), "_supervise", str(tmp_path / "state")], cwd=tmp_path.parent, start_new_session=True,
    )
    _started(loop, tmp_path)
    _assert_reaped(loop, tmp_path)


def test_reap_in_pytests_own_group_kills_only_the_match(tmp_path: Path) -> None:
    keeper = _keeper(tmp_path, "while sleep 0.1; do :; done")
    _started(keeper, tmp_path)
    procs.reap([tmp_path])
    assert keeper.wait(timeout=5) < 0
    assert alive(os.getpid())


def test_reap_spares_a_keeper_outside_the_roots(tmp_path: Path) -> None:
    (mine := tmp_path / "mine").mkdir()
    (other := tmp_path / "other").mkdir()
    keeper = _keeper(other, start_new_session=True)
    try:
        _started(keeper, other)
        assert procs.reap([mine]) == []
        assert keeper.poll() is None
    finally:
        _assert_reaped(keeper, other)


def test_sweep_kills_a_keeper_still_alive_after_the_grace(tmp_path: Path) -> None:
    keeper = _keeper(tmp_path, start_new_session=True)
    _started(keeper, tmp_path)
    assert [proc.pid for proc in procs.sweep(tmp_path, grace=0.2)] == [keeper.pid]
    keeper.wait(timeout=5)
    assert procs.spawned([tmp_path]) == []


def test_sweep_with_nothing_running_returns_nothing(tmp_path: Path) -> None:
    assert procs.sweep(tmp_path, grace=5) == []
