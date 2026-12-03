"""The shared liveness probe, and the reaper for keeper and `_supervise` loops tests leave behind."""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from lib import remote
from tests import procs
from tests.procs import TAG, alive, open_files

needs_proc = pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="job_run's session keeper is Linux only")
ROOT = Path(__file__).resolve().parents[1]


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


def _mine() -> set[str]:
    return {os.environ[TAG]}


def _wait(predicate, seconds: float = 10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def _supervisor(where: Path, state: Path, **options) -> subprocess.Popen:
    script = where / "qa-worker-service.sh"
    script.write_text("sleep 60 & sleep 60\n", encoding="utf-8")
    return subprocess.Popen(["bash", str(script), "_supervise", str(state)], start_new_session=True, **options)


def _keeper(cwd: Path, script: str = "sleep 60 & sleep 60; :", **options) -> subprocess.Popen:
    return subprocess.Popen(["sh", "-c", script, "orch-keeper"], cwd=cwd, **options)


def _darwin_keeper_fork() -> str:
    target = remote.RemoteTarget(
        device="mac", alias="mac", user="bot", workdir_root="/tmp", job_id="job", tag="0" * 32,
    )
    inner = shlex.split(remote.start_script(target, ["true"], {}))[-1]
    match = re.search(rf"k=\$\(sh -c {re.escape(shlex.quote(remote._DARWIN_KEEPER))}[^;]*&\);", inner)
    assert match is not None, "Darwin keeper invocation missing from remote.start_script"
    return match.group(0)


DARWIN_START = f'{_darwin_keeper_fork()} echo "$k" > keeper; exec sleep 60'
LEGACY_DARWIN_START = (
    f"k=$(sh -c {shlex.quote(remote._DARWIN_KEEPER)} orch-keeper $$ .orch-worker-review.keeper.pid "
    '< /dev/null 2> /dev/null &); echo "$k" > keeper; exec sleep 60'
)


def _darwin_start(job: Path, script: str = DARWIN_START, **options) -> subprocess.Popen:
    """lib/remote.py's Darwin start: a group leader in the job directory forks the real keeper out of a subshell."""
    return subprocess.Popen(["sh", "-c", script, "start"], cwd=job, start_new_session=True, **options)


def _darwin_keeper(job: Path) -> int:
    return int(_wait(lambda: (job / "keeper").exists() and (job / "keeper").read_text().strip()))


def _owned(popen: subprocess.Popen, root: Path | None) -> procs.Proc:
    return _wait(lambda: next((proc for proc in procs.loops(_mine(), root) if proc.pid == popen.pid), None))


def _assert_group_gone(popen: subprocess.Popen, members: list[procs.Proc]) -> None:
    popen.wait(timeout=5)
    assert _group(popen.pid) == []
    assert not any(alive(proc.pid) for proc in members)


def test_reap_kills_a_supervise_loop_group_and_its_straggler(tmp_path: Path) -> None:
    loop = _supervisor(tmp_path, tmp_path / "state", cwd=tmp_path.parent)
    _owned(loop, tmp_path)
    members = _wait(lambda: len(group := _group(loop.pid)) >= 2 and group)
    assert [proc.pid for proc in procs.reap(_mine(), tmp_path)] == [loop.pid]
    _assert_group_gone(loop, members)


@linux
def test_reap_kills_a_keeper_group_by_its_tag_wherever_it_runs(tmp_path: Path) -> None:
    keeper = _keeper(ROOT, start_new_session=True)
    _owned(keeper, None)
    members = _wait(lambda: len(group := _group(keeper.pid)) >= 2 and group)
    assert [proc.pid for proc in procs.reap(_mine(), tmp_path)] == [keeper.pid]
    _assert_group_gone(keeper, members)


@linux
def test_reap_in_pytests_own_group_kills_only_the_loop(tmp_path: Path) -> None:
    keeper = _keeper(tmp_path, "while sleep 0.1; do :; done")
    _owned(keeper, tmp_path)
    procs.reap(_mine(), tmp_path)
    assert keeper.wait(timeout=5) < 0
    assert alive(os.getpid())


@pytest.mark.parametrize(
    ("command", "expected_darwin"),
    [
        (f"sh -c {remote.KEEPER} orch-keeper", False),
        (f"/bin/sh -c {remote.KEEPER} orch-keeper", False),
        (f"sh -c {remote._DARWIN_KEEPER} orch-keeper 123", True),
        (f"/bin/sh -c {remote._DARWIN_KEEPER} orch-keeper 123", True),
        (f"sh -c {remote._DARWIN_KEEPER} orch-keeper 123 .orch-worker-review.keeper.pid", True),
        (f"/bin/sh -c {remote._DARWIN_KEEPER} orch-keeper 123 .orch-worker-review.keeper.pid", True),
    ],
)
def test_keeper_pattern_matches_linux_current_and_legacy_darwin_invocations(
    command: str, expected_darwin: bool,
) -> None:
    match = procs.KEEPER.fullmatch(command)
    assert match is not None
    assert bool(match["darwin"]) is expected_darwin


@pytest.mark.parametrize(
    "command",
    [
        "python -c 'import time; time.sleep(60)' orch-keeper 123",
        "bash -c 'sleep 60' orch-keeper 123",
        "sh -c 'sleep 60' orch-keeper /tmp/report.log",
        "sh -c 'sleep 60' orch-keeper 123 extra",
        "sh -c 'sleep 60' orch-keeper 123 .orch-worker-review.keeper.pid extra",
        "sh -c 'sleep 60' orch-keeper 123 .keeper.pid",
        "sh -c 'sleep 60' orch-keeper123",
    ],
)
def test_keeper_pattern_rejects_non_keepers(command: str) -> None:
    assert procs.KEEPER.fullmatch(command) is None


@pytest.mark.parametrize("environment", ["readable", "unreadable"])
@pytest.mark.parametrize("invocation", ["emitted", "legacy"])
def test_reap_kills_the_real_darwin_keepers_group(
    tmp_path: Path, monkeypatch, environment: str, invocation: str,
) -> None:
    """#2340 f-5: the Darwin keeper takes the start's group (and, in legacy runs, a `.keeper.pid` file)
    after `orch-keeper`, and macOS hides its environment, so its job directory under root proves it ours."""
    if environment == "unreadable":
        monkeypatch.setattr(procs, "environ", lambda pid: None)
    script = DARWIN_START if invocation == "emitted" else LEGACY_DARWIN_START
    (job := tmp_path / "job").mkdir()
    start = _darwin_start(job, script=script)
    try:
        keeper = _darwin_keeper(job)
        members = _wait(lambda: len(group := _group(start.pid)) >= 3 and group)
        assert keeper in [proc.pid for proc in members]
        assert [proc.pid for proc in procs.reap(_mine(), tmp_path)] == [keeper]
        _assert_group_gone(start, members)
    finally:
        procs.kill([start.pid])
        start.wait(timeout=5)


def test_reap_spares_a_sibling_basetemps_loops_and_a_process_that_only_names_orch_keeper(tmp_path: Path) -> None:
    """#2340 f-1: pytest-10 shares pytest-1's prefix, loops with another session's tag are not ours,
    and a process that only names orch-keeper is not a keeper."""
    (mine := tmp_path / "pytest-1").mkdir()
    (other := tmp_path / "pytest-10").mkdir()
    foreign = {**os.environ, TAG: uuid.uuid4().hex}
    spared = [
        _supervisor(other, other / "state", cwd=other, env=foreign),
        _keeper(mine, env=foreign, start_new_session=True),
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "orch-keeper", str(mine / "report.log")],
                         cwd=mine, start_new_session=True),
        _darwin_start(other, env=foreign),
    ]
    try:
        _darwin_keeper(other)
        _wait(lambda: all(_group(popen.pid) for popen in spared))
        assert procs.reap(_mine(), mine) == []
        assert all(popen.poll() is None for popen in spared)
    finally:
        procs.kill(popen.pid for popen in spared)
        for popen in spared:
            popen.wait(timeout=5)


KEEPER_RUN = """import sys
from pathlib import Path
from lib.job_run import run
root = Path(sys.argv[1])
run([sys.executable, "-c", "from pathlib import Path; Path('ready').touch(); import time; time.sleep(60)"],
    beat=lambda: None, interval=60, log=print, cwd=root)
"""


@linux
def test_reap_kills_a_real_runners_keeper_whose_cwd_is_not_the_tests(tmp_path: Path) -> None:
    """#2340 f-3: the keeper runs in the runner's cwd, here the checkout, and names no test path."""
    (root := tmp_path / "root").mkdir()
    runner = subprocess.Popen(
        [sys.executable, "-c", KEEPER_RUN, str(root)], cwd=ROOT, start_new_session=True,
        env={**os.environ, "PYTHONPATH": str(ROOT)}, stdout=subprocess.DEVNULL,
    )
    try:
        _wait(lambda: (root / "ready").exists(), 30)
        keeper = _wait(lambda: next((proc for proc in procs.loops(_mine())
                                     if proc.pgid == runner.pid and procs.KEEPER.fullmatch(proc.command)), None))
        assert os.readlink(f"/proc/{keeper.pid}/cwd") == str(ROOT)
        members = _group(runner.pid)
        assert keeper.pid in [proc.pid for proc in procs.reap(_mine(), root)]
        _assert_group_gone(runner, members)
    finally:
        procs.kill([runner.pid])
        runner.wait(timeout=5)


def test_sweep_kills_a_loop_still_alive_after_the_grace(tmp_path: Path) -> None:
    loop = _supervisor(tmp_path, tmp_path / "state")
    _owned(loop, tmp_path)
    assert [proc.pid for proc in procs.sweep(_mine(), tmp_path, grace=0.2)] == [loop.pid]
    loop.wait(timeout=5)
    assert procs.loops(_mine(), tmp_path) == []


def test_sweep_with_nothing_running_returns_nothing(tmp_path: Path) -> None:
    assert procs.sweep(_mine(), tmp_path, grace=5) == []


UNMARKED = """
import subprocess
import sys
import time
from pathlib import Path


def test_leaves_its_loops_running(tmp_path):
    script = tmp_path / "qa-worker-service.sh"
    script.write_text("sleep 60 & sleep 60\\n", encoding="utf-8")
    loops = [subprocess.Popen(["bash", str(script), "_supervise", str(tmp_path / "state")], start_new_session=True)]
    loops.append(subprocess.Popen(["sh", "-c", {darwin_start!r}, "start"],
                                  cwd=tmp_path, start_new_session=True))
    while not ((tmp_path / "keeper").exists() and (tmp_path / "keeper").read_text().strip()):
        time.sleep(0.05)
    if sys.platform.startswith("linux"):
        loops.append(subprocess.Popen(["sh", "-c", "sleep 60 & sleep 60; :", "orch-keeper"], start_new_session=True))
    Path({record!r}).write_text(" ".join(str(loop.pid) for loop in loops))
"""


def test_every_test_has_its_loops_groups_killed_at_teardown(tmp_path: Path) -> None:
    """#2340 f-2: no marker or module opt-in decides whether a test's loops are reaped."""
    record = tmp_path / "pids"
    (case := tmp_path / "case").mkdir()
    (case / "test_unmarked.py").write_text(
        UNMARKED.format(record=str(record), darwin_start=DARWIN_START), encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
         "-p", "tests.child_reaper", "-p", "tests.conftest", "--rootdir", str(case),
         "--basetemp", str(tmp_path / "bt"), str(case / "test_unmarked.py")],
        cwd=case, capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    pids = [int(pid) for pid in record.read_text().split()]
    try:
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(pids) == (3 if sys.platform.startswith("linux") else 2)
        assert [proc for proc in procs.processes() if proc.pgid in pids] == []
    finally:
        procs.kill(pids)
