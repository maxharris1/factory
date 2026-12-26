"""#222: the suite's autouse SSH control-dir fixture tears down after the
test's own monkeypatches are undone, so a test that patches os or shutil
cannot break that teardown."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest
from tests.procs import alive

ROOT = Path(__file__).resolve().parent.parent


def _run_with_suite_conftest(tmp_path: Path, name: str, body: str) -> subprocess.CompletedProcess:
    """Run one generated test file under the suite's own conftest, loaded as a
    plugin from the repo so its `lib` imports and skills install still work."""
    case = tmp_path / "case"
    case.mkdir()
    (case / name).write_text(body, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-p", "tests.conftest", "--rootdir", str(case), str(case / name)],
        cwd=case, capture_output=True, text=True, timeout=120, env=env,
    )

PATCHING_TEST = '''
import os
import shutil

PATCHED = ("lstat", "stat", "open", "scandir", "rmdir", "unlink", "remove", "rmtree")


def refuse(*_args, **_kwargs):
    raise AssertionError("a test monkeypatch leaked into the conftest teardown")


def test_patches_the_filesystem(monkeypatch):
    for name in PATCHED:
        if hasattr(os, name):
            monkeypatch.setattr(os, name, refuse)
    monkeypatch.setattr(shutil, "rmtree", refuse)
    monkeypatch.setenv("ORCH_SSH_CONTROL_DIR", "/nonexistent/test-owned")


def test_the_control_dir_is_back_and_gone_after(tmp_path):
    import os as real_os
    seen = real_os.environ["ORCH_SSH_CONTROL_DIR"]
    assert seen != "/nonexistent/test-owned"
    assert real_os.path.isdir(seen)
'''


def test_a_test_that_patches_os_and_shutil_does_not_break_conftest_teardown(
    tmp_path: Path,
) -> None:
    result = _run_with_suite_conftest(tmp_path, "test_patching.py", PATCHING_TEST)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
    assert "error" not in result.stdout.lower()


def test_the_control_dir_is_removed_after_each_test(tmp_path: Path) -> None:
    record = tmp_path / "dirs.txt"
    result = _run_with_suite_conftest(
        tmp_path,
        "test_record.py",
        "import os\n"
        f"def test_one():\n    open({str(record)!r}, 'a').write(os.environ['ORCH_SSH_CONTROL_DIR'] + '\\n')\n"
        f"def test_two():\n    open({str(record)!r}, 'a').write(os.environ['ORCH_SSH_CONTROL_DIR'] + '\\n')\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    first, second = record.read_text(encoding="utf-8").split()
    assert first != second
    assert not Path(first).exists()
    assert not Path(second).exists()


def _run_guarded(tmp_path: Path, body: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    case = tmp_path / "case"
    case.mkdir()
    (case / "test_leak.py").write_text(body, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tests.child_reaper",
         "-p", "tests.conftest", "--rootdir", str(case), "--basetemp", str(tmp_path / "bt"),
         *args, str(case / "test_leak.py")],
        cwd=case, capture_output=True, text=True, timeout=120, env=env,
    )


DETACHED_LEAK = '''
import os
import signal
import subprocess
from pathlib import Path

import pytest

from tests.procs import alive


def test_starts_a_detached_loop(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["sh", "-c", "setsid sleep 60 </dev/null >/dev/null 2>&1 & echo $! >{record}"],
                   env={{"HOME": str(home), "PATH": os.environ["PATH"]}}, check=True)
    {stop}
'''


def _detached(tmp_path: Path, stop: str) -> tuple[subprocess.CompletedProcess, int]:
    record = tmp_path / "pid"
    result = _run_guarded(tmp_path, DETACHED_LEAK.format(record=record, stop=stop))
    return result, int(record.read_text(encoding="utf-8"))


def test_the_guard_fails_a_test_that_leaves_a_detached_untagged_loop(tmp_path: Path) -> None:
    result, pid = _detached(tmp_path, "pass")
    assert result.returncode != 0, result.stdout + result.stderr
    assert "left processes running" in result.stdout
    assert f"{pid} HOME={tmp_path / 'bt'}" in result.stdout
    assert not alive(pid)


def test_the_guard_passes_a_test_that_stops_what_it_started(tmp_path: Path) -> None:
    stop = "os.kill(int(Path('{}').read_text()), signal.SIGKILL)".format(tmp_path / "pid")
    result, pid = _detached(tmp_path, stop)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert not alive(pid)


def test_the_guard_fails_a_test_that_leaves_an_untagged_child(tmp_path: Path) -> None:
    record = tmp_path / "pid"
    result = _run_guarded(
        tmp_path,
        "import os, subprocess\n"
        "def test_forgets_its_child():\n"
        "    child = subprocess.Popen(['sleep', '60'], env={'PATH': os.environ['PATH']})\n"
        f"    open({str(record)!r}, 'w').write(str(child.pid))\n",
    )
    pid = int(record.read_text(encoding="utf-8"))
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"{pid} HOME= sleep 60" in result.stdout
    assert not alive(pid)


SELF_HEAL = '''
import os
import signal
import subprocess


def _self_heal(command):
    environment = {{"HOME": {home!r}, "ORCH_DB": {db!r}, "PATH": os.environ["PATH"],
                    "ORCH_BIN": "/bin/true", "ORCH_HEAL_SECONDS": "60"}}
    result = subprocess.run(["bash", {script!r}, command], env=environment,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_self_heal():
    _self_heal("start")
    with open({pidfile!r}) as source, open({record!r}, "w") as copy:
        copy.write(source.read())
    {stop}
'''


def _self_heal_run(tmp_path: Path, stop: str) -> tuple[subprocess.CompletedProcess, int]:
    home = tmp_path / "home"
    body = SELF_HEAL.format(home=str(home), db=str(tmp_path / "orch.db"),
                            script=str(ROOT / "deploy/self-heal.sh"), stop=stop,
                            pidfile=str(home / ".local/state/factory/self-heal.pid"),
                            record=str(tmp_path / "pid"))
    record = tmp_path / "pid"
    pid = 0
    try:
        result = _run_guarded(tmp_path, body)
        pid = int(record.read_text(encoding="utf-8"))
        return result, pid
    finally:
        if pid and alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_the_guard_fails_a_test_that_leaves_a_scrubbed_self_heal_loop(tmp_path: Path) -> None:
    result, pid = _self_heal_run(tmp_path, "pass")
    assert result.returncode != 0, result.stdout + result.stderr
    assert "left processes running" in result.stdout
    assert f"{pid} HOME={tmp_path / 'home'}" in result.stdout
    assert not alive(pid)


def test_the_guard_passes_a_test_that_stops_its_self_heal_loop(tmp_path: Path) -> None:
    result, pid = _self_heal_run(tmp_path, '_self_heal("stop")')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert not alive(pid)


MASKED_SIGNAL_TEST = '''
import os
import signal
import time


def test_a_signal_the_main_thread_blocks_waits_for_it():
    fired = []
    previous = signal.signal(signal.SIGUSR1, lambda *_: fired.append(True))
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
    try:
        os.kill(os.getpid(), signal.SIGUSR1)
        time.sleep(0.3)
        assert fired == [], "a harness thread took a signal the main thread blocks"
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})
        signal.signal(signal.SIGUSR1, previous)
    assert fired == [True]
'''


def test_harness_threads_leave_process_signals_to_the_main_thread(tmp_path: Path) -> None:
    result = _run_guarded(tmp_path, MASKED_SIGNAL_TEST)
    assert result.returncode == 0, result.stdout + result.stderr


SCOPED_FIXTURE = '''
import os
import subprocess
import pytest


@pytest.fixture(scope="{scope}")
def loop():
    child = subprocess.Popen(["sleep", "60"], env={{"PATH": os.environ["PATH"]}}, start_new_session=True)
    open({record!r}, "w").write(str(child.pid))
    yield
    {stop}


def test_one(loop):
    pass


def test_two(loop):
    pass
'''


@pytest.mark.parametrize("scope", ["module", "session"])
def test_the_guard_fails_a_broader_fixture_that_leaves_its_loop(tmp_path: Path, scope: str) -> None:
    record = tmp_path / "pid"
    result = _run_guarded(tmp_path, SCOPED_FIXTURE.format(scope=scope, record=str(record), stop="pass"))
    pid = int(record.read_text(encoding="utf-8"))
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"{scope}-scoped fixture 'loop' left processes running" in result.stdout
    assert f"{pid} HOME= sleep 60" in result.stdout
    assert "2 passed, 1 error" in result.stdout
    assert not alive(pid)


FINALIZER_LOOP = '''
import os
import subprocess
import pytest


@pytest.fixture(scope="{scope}")
def loop():
    yield
    child = subprocess.Popen(["sleep", "60"], env={{"PATH": os.environ["PATH"]}}, start_new_session=True)
    open({record!r}, "w").write(str(child.pid))


def test_one(loop):
    pass
'''


@pytest.mark.parametrize("scope", ["module", "session"])
def test_the_guard_fails_a_broader_fixture_that_starts_a_loop_in_its_finalizer(tmp_path: Path, scope: str) -> None:
    record = tmp_path / "pid"
    result = _run_guarded(tmp_path, FINALIZER_LOOP.format(scope=scope, record=str(record)))
    pid = int(record.read_text(encoding="utf-8"))
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"{scope}-scoped fixture 'loop' left processes running" in result.stdout
    assert f"{pid} HOME= sleep 60" in result.stdout
    assert not alive(pid)


def test_the_guard_passes_a_broader_fixture_that_stops_its_loop(tmp_path: Path) -> None:
    record = tmp_path / "pid"
    stop = "child.kill(); child.wait()"
    result = _run_guarded(tmp_path, SCOPED_FIXTURE.format(scope="module", record=str(record), stop=stop))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
    assert not alive(int(record.read_text(encoding="utf-8")))


CHILD_LISTS = """
import json
import os

from tests import child_reaper

_proc_text, _direct_children = child_reaper._proc_text, child_reaper._direct_children
scans = []


def _without_child_lists(path):
    if path.endswith("/children"):
        raise FileNotFoundError(path)
    return _proc_text(path)


def _counted_scan():
    scans.append(True)
    return _direct_children()


if os.environ["CHILD_LISTS"] == "missing":
    child_reaper._proc_text = _without_child_lists
child_reaper._direct_children = _counted_scan


def pytest_unconfigure(config):
    with open(os.environ["CHILD_LISTS_RECORD"], "w") as record:
        json.dump({"child_lists": child_reaper._child_lists, "scans": len(scans)}, record)
"""


def _child_lists_env(tmp_path: Path, mode: str) -> tuple[dict[str, str], Path]:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "child_lists.py").write_text(CHILD_LISTS, encoding="utf-8")
    record = tmp_path / "child-lists.json"
    env = {"PYTHONPATH": f"{ROOT}{os.pathsep}{plugins}", "CHILD_LISTS": mode, "CHILD_LISTS_RECORD": str(record)}
    return env, record


@pytest.mark.skipif(sys.platform != "linux", reason="per-thread child lists are a Linux /proc interface")
@pytest.mark.parametrize("mode", ["missing", "present"])
def test_gemini_local_stop_and_replay_confirm_shutdown_with_or_without_child_lists(tmp_path: Path, mode: str) -> None:
    env, record = _child_lists_env(tmp_path, mode)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "child_lists",
         "tests/test_qa_gemini_trial.py::test_neon_3_local_process_stop_kills_group",
         "tests/test_qa_gemini_trial.py::test_neon_3_local_process_replay_reports_unknown"],
        cwd=ROOT, capture_output=True, text=True, timeout=180, env={**os.environ, **env},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
    seen = json.loads(record.read_text(encoding="utf-8"))
    assert seen["child_lists"] is (mode == "present")
    if mode == "present":
        assert seen["scans"] == 0


WITHOUT_CHILD_LISTS = '''
import os
import signal
import subprocess
import threading
import time

import child_lists
from tests import child_reaper
from tests.procs import alive


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _until(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _orphan(command):
    return int(subprocess.run(["sh", "-c", command + " >/dev/null 2>&1 & echo $!"],
                              capture_output=True, text=True, check=True).stdout)


def test_the_fallback_is_active():
    assert child_reaper._child_lists is False


def test_an_idle_interval_scans_nothing():
    before = len(child_lists.scans)
    time.sleep(1)
    assert len(child_lists.scans) == before


def test_an_exited_adopted_child_is_collected():
    pid = _orphan("sleep 0.2")
    _until(lambda: _gone(pid))


def test_a_callers_child_keeps_its_status_and_live_descendants_survive():
    live = _orphan("sleep 60")
    child = subprocess.Popen(["sh", "-c", "exit 7"])
    short = _orphan("sleep 0.3")
    before = len(child_lists.scans)
    time.sleep(2)
    scans = len(child_lists.scans) - before
    try:
        assert child.wait() == 7
        assert _gone(short)
        assert alive(live)
        assert 1 <= scans <= 5
    finally:
        os.kill(live, signal.SIGKILL)
    _until(lambda: _gone(live))


def test_concurrent_spawns_keep_their_status_while_orphans_come_and_go():
    codes = {}

    def spawn(code):
        for _ in range(5):
            codes[code] = subprocess.run(["sh", "-c", f"(sleep 0.05 &); exit {code}"]).returncode

    threads = [threading.Thread(target=spawn, args=(code,)) for code in range(1, 17)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert codes == {code: code for code in range(1, 17)}
    _until(lambda: child_reaper._waiting_child() is None)
'''


@pytest.mark.skipif(sys.platform != "linux", reason="per-thread child lists are a Linux /proc interface")
def test_without_child_lists_only_exited_orphans_are_collected(tmp_path: Path) -> None:
    env, _ = _child_lists_env(tmp_path, "missing")
    unrelated = subprocess.Popen(["sleep", "60"])
    try:
        result = _run_guarded(tmp_path, WITHOUT_CHILD_LISTS, "-p", "child_lists", env=env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "5 passed" in result.stdout
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
    assert unrelated.wait() == -signal.SIGKILL


def test_the_plugin_loads_and_configures_without_waitid() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import os\nvars(os).pop(\"waitid\", None)\nfrom tests import child_reaper\n"
         "child_reaper.pytest_configure(None)\nprint(child_reaper.tracking_spawns())"],
        cwd=ROOT, capture_output=True, text=True, timeout=30, env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


@pytest.mark.parametrize("args,skipped", [
    (["tests/test_a.py"], {"test_b.py", "test_c.py"}),
    (["tests/../tests/test_a.py::test_x[p::q]", "tests/test_b.py::test_y"], {"test_c.py"}),
    (["tests/test_a.py", "tests"], set()),
    (["tests/test_a.py", "tests/test_missing.py"], set()),
    ([], set()),
])
def test_only_files_the_command_line_names_are_collected(
    tmp_path: Path, args: list[str], skipped: set[str]
) -> None:
    tests = tmp_path / "tests"
    (tests / "sub").mkdir(parents=True)
    files = [tests / name for name in ("test_a.py", "test_b.py", "test_c.py")]
    for file in files:
        file.touch()
    config = SimpleNamespace(
        args=args, stash=pytest.Stash(), option=SimpleNamespace(pyargs=False),
        invocation_params=SimpleNamespace(dir=tmp_path),
    )

    assert {file.name for file in files if conftest.pytest_ignore_collect(file, config)} == skipped
    assert conftest.pytest_ignore_collect(tests / "sub", config) is None


def test_named_files_and_tests_still_run_under_the_suite_conftest(tmp_path: Path) -> None:
    for name in ("test_a.py", "test_b.py", "test_c.py"):
        (tmp_path / name).write_text("def test_x(): pass\ndef test_y(): pass\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tests.conftest",
         "--rootdir", str(tmp_path), "test_a.py", str(tmp_path / "test_b.py::test_y")],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )

    assert "3 passed" in result.stdout, result.stdout + result.stderr
