"""#784: the QA worker's user unit, in the waiter unit's style."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests import procs
from tests.conftest import reap_home, sandbox_env
from tests.procs import alive, open_files
from tests.test_host_pidns import fake_proc
from tests.test_oom import linux
from tests.test_poller_service import fake_systemd, scope_units

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy" / "orch-qa-worker.service"


def test_unit_restarts_the_qa_worker_and_reads_the_poller_environment() -> None:
    unit = UNIT.read_text(encoding="utf-8")
    assert "ExecStart=%h/.local/bin/orch qa-worker\n" in unit
    assert "Restart=always" in unit
    assert "RestartSec=5" in unit
    assert "RestartPreventExitStatus=79" in unit
    assert "Environment=PYTHONUNBUFFERED=1" in unit
    assert "EnvironmentFile=-%h/.config/factory/orch-poll.env\nEnvironmentFile=-%h/.config/factory/qa-cloud.env\n" in unit
    assert "webhook.env" not in unit


def test_unit_holds_no_credentials_and_nothing_installs_it() -> None:
    unit = UNIT.read_text(encoding="utf-8")
    text = unit.lower()
    for word in ("token=", "password", "auth.json"):
        assert word not in text, word
    settings = re.sub(r"^[A-Za-z]+=", "", unit, flags=re.MULTILINE)
    assert re.findall(r"\b[A-Z][A-Z0-9_]*=\S+", settings) == ["PYTHONUNBUFFERED=1"]
    assert "nothing in this repository installs, enables or starts this unit" in text
    for path in (ROOT / "deploy").iterdir():
        if path.is_file() and path != UNIT:
            assert "orch-qa-worker" not in path.read_text(encoding="utf-8", errors="replace"), path


def test_unit_comment_documents_the_factory_user_wiring() -> None:
    comment = "".join(line for line in UNIT.read_text(encoding="utf-8").splitlines(True) if line.startswith("#"))
    for word in ("factory", "claude-bot", "0600", "ORCH_QA_CLAUDE_CONFIG_DIR", "qa-worker-service.sh"):
        assert word in comment, word


def test_unit_comment_names_every_condition_for_claude_cloud_ssh_mode() -> None:
    comment = " ".join(line.lstrip("# ") for line in UNIT.read_text(encoding="utf-8").splitlines() if line.startswith("#"))
    condition = next(sentence for sentence in comment.split(". ") if "orch_host" in sentence)
    for word in ("local: true", "claude", "another user"):
        assert word in condition, word


SERVICE = ROOT / "deploy" / "qa-worker-service.sh"

FAKE_ORCH = """#!/usr/bin/env python3
import fcntl, json, os, signal, sys, time
from pathlib import Path

assert sys.argv[1:] == ["qa-worker"], sys.argv
seen = {k: v for k, v in os.environ.items() if k.startswith("QA_") or k == "SHARED"}
with (Path(os.environ["HOME"]) / "env-seen").open("a") as handle:
    handle.write(json.dumps(seen) + "\\n")
starts = Path(os.environ["HOME"]) / "starts"
with starts.open("a") as handle:
    handle.write(f"{os.getpid()} {os.environ.get('ORCH_DB', '')}\\n")
lock = open(os.environ["ORCH_DB"] + ".qa-worker.lock", "a")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("another qa worker holds this database", file=sys.stderr)
    sys.exit(1)
drain = Path(os.environ["HOME"]) / "drain"


def on_term(*_):
    if drain.exists():
        (drain.parent / "draining").touch()
        while drain.exists():
            time.sleep(0.05)
    sys.exit(0)


signal.signal(signal.SIGTERM, on_term)
plan = Path(os.environ["HOME"]) / "plan"
if plan.exists():
    runs = plan.read_text().split()
    time.sleep(float(runs[min(len(starts.read_text().splitlines()), len(runs)) - 1]))
    sys.exit(1)
while True:
    time.sleep(0.2)
"""


def _make_home(home: Path) -> Path:
    orch = home / ".local" / "bin" / "orch"
    orch.parent.mkdir(parents=True)
    orch.write_text(FAKE_ORCH, encoding="utf-8")
    orch.chmod(0o755)
    _write_env(home / ".config/factory/qa-cloud.env", "", 0o600)
    return home


def _write_env(path: Path, text: str, mode: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.fixture
def home(tmp_path: Path):
    home = _make_home(tmp_path / "home")
    try:
        yield home
    finally:
        _stop(home)


def _stop(home: Path) -> None:
    try:
        _service(home, "stop")
    finally:
        for pid in _starts(home):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        reap_home(home)
        procs.kill(_groups.pop(home, set()))


_groups: dict[Path, set[int]] = {}


def _state(home: Path) -> Path:
    return home / ".local/state/factory"


def _service(home: Path, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    env = sandbox_env(home, **{"PATH": "/usr/bin:/bin", "ORCH_QA_WORKER_RESTART_SEC": "0.2", **extra})
    env = {name: value for name, value in env.items()
           if value != "<unset>" and (name != "ORCH_DB" or name in extra)}
    done = subprocess.run(
        ["bash", str(SERVICE), *args], env=env, text=True, capture_output=True, timeout=60, check=False,
    )
    _groups.setdefault(home, set()).update(
        proc.pgid for proc in procs.loops({os.environ.get(procs.TAG, "")}, home.parent)
    )
    return done


def _start_lines(home: Path) -> list[list[str]]:
    path = home / "starts"
    if not path.exists():
        return []
    return [line.split(" ", 1) for line in path.read_text().splitlines() if line.strip()]


def _starts(home: Path) -> list[int]:
    return [int(pid) for pid, _ in _start_lines(home)]


def _wait_for(predicate, seconds: float = 15.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def _supervisor(home: Path) -> int:
    return int((_state(home) / "qa-worker.pid").read_text().strip())


def test_teardown_kills_what_a_killed_supervisor_left_in_its_group(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    os.kill(supervisor, signal.SIGKILL)
    _wait_for(lambda: not alive(supervisor))
    os.kill(worker, signal.SIGKILL)
    _wait_for(lambda: not alive(worker))
    assert _group(supervisor), "the supervisor's stable-run timer outlives it in its group"
    _stop(home)
    assert _group(supervisor) == []


def _group(pgid: int) -> list[procs.Proc]:
    return [proc for proc in procs.processes() if proc.pgid == pgid]


def test_start_status_and_stop_drive_one_supervised_worker(home: Path) -> None:
    started = _service(home, "start")
    assert started.returncode == 0, started.stderr
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    assert alive(worker) and alive(supervisor)
    assert _start_lines(home)[0][1] == str(_state(home).resolve() / "orch.db")

    again = _service(home, "start")
    assert again.returncode == 0, again.stderr
    assert "already running" in again.stdout
    assert _supervisor(home) == supervisor

    running = _service(home, "status")
    assert running.returncode == 0, running.stdout
    assert str(supervisor) in running.stdout

    stopped = _service(home, "stop")
    assert stopped.returncode == 0, stopped.stderr
    assert (_state(home) / "qa-worker.stopped").exists()
    assert not alive(supervisor) and not alive(worker)
    time.sleep(0.6)
    assert len(_starts(home)) == 1

    assert _service(home, "status").returncode == 3

    restarted = _service(home, "start")
    assert restarted.returncode == 0, restarted.stderr
    assert not (_state(home) / "qa-worker.stopped").exists()
    _wait_for(lambda: len(_starts(home)) == 2)
    assert _service(home, "status").returncode == 0
    assert (_state(home) / "qa-worker-service.lock").exists()


def test_a_killed_worker_is_restarted_by_the_same_supervisor(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    first = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)

    os.kill(first, signal.SIGKILL)
    second = _wait_for(lambda: len(_starts(home)) >= 2 and _starts(home)[1])
    assert second != first and alive(second)
    assert _supervisor(home) == supervisor and alive(supervisor)
    assert "restarting in 0.2s" in (_state(home) / "qa-worker.log").read_text()


def _restart_pauses(home: Path) -> list[str]:
    log = _state(home) / "qa-worker.log"
    return re.findall(r"restarting in (\S+)s", log.read_text()) if log.exists() else []


def test_a_failing_worker_restarts_after_doubling_pauses_up_to_the_cap(home: Path) -> None:
    (home / "plan").write_text("0\n")
    assert _service(home, "start", ORCH_QA_WORKER_RESTART_MAX="0.8", ORCH_QA_WORKER_POLL_SEC="0.1").returncode == 0
    pauses = _wait_for(lambda: len(_restart_pauses(home)) >= 4 and _restart_pauses(home))
    assert pauses[:4] == ["0.2", "0.4", "0.8", "0.8"]


def test_a_worker_that_ran_stably_restarts_after_the_base_pause_again(home: Path) -> None:
    (home / "plan").write_text("0\n0\n1.5\n0\n")
    assert _service(home, "start", ORCH_QA_WORKER_STABLE_SEC="1", ORCH_QA_WORKER_POLL_SEC="0.1").returncode == 0
    pauses = _wait_for(lambda: len(_restart_pauses(home)) >= 3 and _restart_pauses(home))
    assert pauses[:3] == ["0.2", "0.4", "0.2"]


@pytest.mark.parametrize("poll", ["1", "0.1"])
def test_a_worker_that_ran_under_the_stable_time_keeps_backing_off(home: Path, poll: str) -> None:
    (home / "plan").write_text("0\n1.2\n")
    assert _service(home, "start", ORCH_QA_WORKER_STABLE_SEC="2", ORCH_QA_WORKER_POLL_SEC=poll).returncode == 0
    pauses = _wait_for(lambda: len(_restart_pauses(home)) >= 3 and _restart_pauses(home))
    assert pauses[:3] == ["0.2", "0.4", "0.8"]


def test_the_default_restart_pause_is_five_seconds(home: Path) -> None:
    assert _service(home, "start", ORCH_QA_WORKER_RESTART_SEC="<unset>").returncode == 0
    first = _wait_for(lambda: _starts(home))[0]
    os.kill(first, signal.SIGKILL)
    log = _state(home) / "qa-worker.log"
    _wait_for(lambda: "restarting in 5s" in log.read_text())
    supervisor = _supervisor(home)
    assert _service(home, "stop").returncode == 0
    assert not alive(supervisor)
    assert len(_starts(home)) == 1


def test_orch_db_from_the_environment_reaches_the_worker(home: Path, tmp_path: Path) -> None:
    db = tmp_path / "elsewhere.db"
    assert _service(home, "start", ORCH_DB=str(db)).returncode == 0
    _wait_for(lambda: _start_lines(home))
    assert _start_lines(home)[0][1] == str(db)


@pytest.mark.parametrize("pidfile", ["1\n", "0\n"])
def test_a_supervisor_the_pidfile_no_longer_names_stops_its_running_worker(home: Path, pidfile: str) -> None:
    assert _service(home, "start").returncode == 0
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    (_state(home) / "qa-worker.pid").write_text(pidfile)
    _wait_for(lambda: not alive(supervisor) and not alive(worker))
    assert len(_starts(home)) == 1
    assert "no longer names this supervisor" in (_state(home) / "qa-worker.log").read_text()


def test_the_hold_stops_a_running_supervisor_and_worker(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    (_state(home) / "qa-worker.stopped").touch()
    _wait_for(lambda: not alive(supervisor) and not alive(worker))
    assert _service(home, "status").returncode == 3
    assert len(_starts(home)) == 1


@pytest.mark.parametrize("spelling", ["slash", "dot", "symlink"])
def test_equivalent_state_paths_name_one_service(home: Path, tmp_path: Path, spelling: str) -> None:
    state = _state(home)
    state.mkdir(parents=True)
    link = tmp_path / "state-link"
    link.symlink_to(state)
    other = {"slash": f"{state}/", "dot": f"{state}/.", "symlink": str(link)}[spelling]

    assert _service(home, "start", ORCH_STATE_DIR=str(state)).returncode == 0
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)

    again = _service(home, "start", ORCH_STATE_DIR=other)
    assert again.returncode == 0, again.stderr
    assert "already running" in again.stdout
    assert _service(home, "status", ORCH_STATE_DIR=other).returncode == 0
    time.sleep(0.3)
    assert _starts(home) == [worker]

    stopped = _service(home, "stop", ORCH_STATE_DIR=other)
    assert stopped.returncode == 0, stopped.stderr
    _wait_for(lambda: not alive(supervisor) and not alive(worker))
    assert _starts(home) == [worker]


def _assert_spared(home: Path, pid: int) -> None:
    (_state(home) / "qa-worker.pid").write_text(f"{pid}\n")
    status = _service(home, "status")
    assert status.returncode == 3, status.stdout
    assert alive(pid)
    stop = _service(home, "stop")
    assert stop.returncode == 0, stop.stderr
    assert alive(pid)
    start = _service(home, "start")
    assert start.returncode == 0, start.stderr
    assert alive(pid)
    assert _supervisor(home) != pid
    assert _service(home, "status").returncode == 0


def test_a_pidfile_naming_an_unrelated_process_is_never_signalled(home: Path) -> None:
    _state(home).mkdir(parents=True)
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        _assert_spared(home, sleeper.pid)
    finally:
        sleeper.kill()
        sleeper.wait()


def test_a_pidfile_naming_another_states_supervisor_is_never_signalled(home: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-state"
    assert _service(home, "start", ORCH_STATE_DIR=str(other)).returncode == 0
    try:
        foreign = int((other / "qa-worker.pid").read_text().strip())
        _state(home).mkdir(parents=True)
        _assert_spared(home, foreign)
    finally:
        _service(home, "stop", ORCH_STATE_DIR=str(other))


def test_restart_replaces_the_supervisor_and_leaves_one_live_worker(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)

    restarted = _service(home, "restart")
    assert restarted.returncode == 0, restarted.stderr
    again = _supervisor(home)
    assert again != supervisor and alive(again)
    assert f"started qa worker supervisor (pid {again})" in restarted.stdout
    assert not alive(supervisor) and not alive(worker)
    assert not (_state(home) / "qa-worker.stopped").exists()
    _wait_for(lambda: len(_starts(home)) == 2)
    assert [pid for pid in _starts(home) if alive(pid)] == [_starts(home)[1]]


def test_a_restart_whose_stop_times_out_drops_only_the_hold_it_wrote(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    supervisor = _supervisor(home)

    restarted = _service(home, "restart", ORCH_QA_WORKER_STOP_WAIT="0")
    assert restarted.returncode != 0
    assert "did not exit" in restarted.stderr
    assert not (_state(home) / "qa-worker.stopped").exists()
    _wait_for(lambda: not alive(supervisor))


def test_a_restart_whose_stop_times_out_keeps_a_hold_that_was_already_there(home: Path) -> None:
    assert _service(home, "start", ORCH_QA_WORKER_POLL_SEC="30").returncode == 0
    _wait_for(lambda: _starts(home))
    supervisor = _supervisor(home)
    (_state(home) / "qa-worker.stopped").touch()

    restarted = _service(home, "restart", ORCH_QA_WORKER_STOP_WAIT="0")
    assert restarted.returncode != 0
    assert (_state(home) / "qa-worker.stopped").exists()
    _wait_for(lambda: not alive(supervisor))


def test_ensure_launches_when_nothing_runs_and_nothing_holds_it(home: Path) -> None:
    ensured = _service(home, "ensure")
    assert ensured.returncode == 0, ensured.stderr
    _wait_for(lambda: _starts(home))
    supervisor = _supervisor(home)
    assert alive(supervisor)

    again = _service(home, "ensure")
    assert again.returncode == 0, again.stderr
    time.sleep(0.6)
    assert _supervisor(home) == supervisor
    assert len(_starts(home)) == 1
    assert (_state(home) / "qa-worker-service.lock").exists()


def test_ensure_after_stop_stays_stopped(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    _wait_for(lambda: _starts(home))
    assert _service(home, "stop").returncode == 0

    ensured = _service(home, "ensure")
    assert ensured.returncode == 0, ensured.stderr
    assert _service(home, "status").returncode == 3
    assert (_state(home) / "qa-worker.stopped").exists()
    time.sleep(0.6)
    assert len(_starts(home)) == 1


def test_ensure_after_the_supervisor_is_killed_brings_back_a_new_one(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    _wait_for(lambda: _starts(home))
    supervisor = _supervisor(home)
    os.kill(supervisor, signal.SIGKILL)
    _wait_for(lambda: not alive(supervisor))
    assert _service(home, "status").returncode == 3

    ensured = _service(home, "ensure")
    assert ensured.returncode == 0, ensured.stderr
    again = _supervisor(home)
    assert again != supervisor and alive(again)
    _wait_for(lambda: len(_starts(home)) == 2)
    assert _service(home, "status").returncode == 0


@linux
def test_stop_kills_the_worker_a_killed_supervisor_left_behind(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    orphan = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    os.kill(supervisor, signal.SIGKILL)
    _wait_for(lambda: not alive(supervisor))

    assert _service(home, "ensure").returncode == 0
    _wait_for(lambda: len(_starts(home)) >= 3)
    assert "another qa worker holds this database" in (_state(home) / "qa-worker.log").read_text()
    time.sleep(1)
    assert alive(orphan)

    stopped = _service(home, "stop")
    assert stopped.returncode == 0, stopped.stderr
    assert f"stopped orphaned orch qa-worker (pid {orphan})" in stopped.stdout
    assert [pid for pid in _starts(home) if alive(pid)] == []
    assert not (_state(home) / "qa-worker-child.pid").exists()


DECOY_ORCH = """#!/usr/bin/env python3
import os, time
lock = open(os.environ["DECOY_LOCK"], "a")
time.sleep(60)
"""


@linux
def test_stop_spares_workers_of_other_states_and_unrelated_child_pids(home: Path, tmp_path: Path) -> None:
    decoy = tmp_path / "decoy" / "orch"
    decoy.parent.mkdir()
    decoy.write_text(DECOY_ORCH, encoding="utf-8")
    decoy.chmod(0o755)
    other = tmp_path / "other-state"
    other.mkdir()
    lock = tmp_path / "x.qa-worker.lock"
    _state(home).mkdir(parents=True)
    with (other / "qa-worker.log").open("a") as out:
        worker = subprocess.Popen(
            [str(decoy), "qa-worker"], stdout=out,
            env={**os.environ, "HOME": str(home), "DECOY_LOCK": str(lock)},
        )
    sleeper = subprocess.Popen(["sleep", "60"], env={**os.environ, "HOME": str(home)})
    try:
        _wait_for(lambda: str(lock) in open_files(worker.pid))
        (_state(home) / "qa-worker-child.pid").write_text(f"{sleeper.pid}\n")

        stopped = _service(home, "stop")
        assert stopped.returncode == 0, stopped.stderr
        assert "orphaned" not in stopped.stdout
        assert alive(worker.pid) and alive(sleeper.pid)
    finally:
        for process in (worker, sleeper):
            process.kill()
            process.wait()


@linux
def test_start_and_restart_run_the_supervisor_in_a_new_user_scope(home: Path, tmp_path: Path) -> None:
    path, log = fake_systemd(tmp_path, "yes")
    started = _service(home, "start", PATH=path)
    assert started.returncode == 0, started.stderr
    restarted = _service(home, "restart", PATH=path)
    assert restarted.returncode == 0, restarted.stderr
    supervisor = _supervisor(home)
    assert f"started qa worker supervisor (pid {supervisor})" in restarted.stdout

    units = scope_units(log)
    assert len(units) == 2 and units[0] != units[1], units
    assert all(re.fullmatch(r"qa-worker-\d+-\d+\.scope", unit) for unit in units), units
    assert _service(home, "status", PATH=path).returncode == 0
    assert "uncontained" not in (_state(home) / "qa-worker.log").read_text()


STALLED_ACTIVATION = """#!/bin/sh
case " $* " in *" --help "*) echo "  --expand-environment=BOOL"; exit 0 ;; esac
case " $* " in *" --unit="*) sleep 600 ;; *) exit 0 ;; esac
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""


def _lock_is_free(home: Path) -> bool:
    with (_state(home) / "qa-worker-service.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(handle, fcntl.LOCK_UN)
        return True


@linux
def test_a_start_whose_launch_stalls_releases_the_service_lock(home: Path, tmp_path: Path) -> None:
    path, _ = fake_systemd(tmp_path, "yes")
    (tmp_path / "systemd-bin" / "systemd-run").write_text(STALLED_ACTIVATION, encoding="utf-8")
    waits = {"PATH": path, "ORCH_QA_WORKER_START_WAIT": "1", "ORCH_QA_WORKER_STOP_WAIT": "1"}

    started = _service(home, "start", **waits)
    assert started.returncode == 1
    assert "did not write" in started.stderr
    assert _lock_is_free(home)

    begun = time.monotonic()
    stopped = _service(home, "stop", **waits)
    assert stopped.returncode == 0, stopped.stderr
    assert time.monotonic() - begun < 5
    assert (_state(home) / "qa-worker.stopped").exists()
    assert _service(home, "status", **waits).returncode == 3
    assert not (_state(home) / "qa-worker.pid").exists()
    assert _starts(home) == []


def test_ensure_honours_a_hold_written_after_its_last_pid_lookup(home: Path, tmp_path: Path) -> None:
    state = _state(home)
    state.mkdir(parents=True)
    (state / "qa-worker.pid").write_text("999999999\n")
    reads = tmp_path / "pidfile-reads"
    head = home / ".local" / "bin" / "head"
    head.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *qa-worker.pid) echo >>"{reads}"\n'
        f'  [ "$(wc -l <"{reads}")" -eq 2 ] && : >"{state / "qa-worker.stopped"}" ;; esac\n'
        'exec /usr/bin/head "$@"\n',
        encoding="utf-8",
    )
    head.chmod(0o755)

    ensured = _service(home, "ensure")
    assert ensured.returncode == 0, ensured.stderr
    assert reads.read_text().count("\n") >= 2
    assert not (state / "qa-worker.log").exists()
    assert _starts(home) == []


def _retire(home: Path) -> Path:
    retired = home / ".config/factory/orch-retired"
    retired.parent.mkdir(parents=True, exist_ok=True)
    retired.write_text("pc 2026-11-29T12:00Z\n", encoding="utf-8")
    return retired


def _args(home: Path, command: str) -> tuple[str, ...]:
    return (command, str(_state(home))) if command == "_supervise" else (command,)


@pytest.mark.parametrize("command", ["start", "restart", "ensure", "_supervise"])
def test_a_retired_host_starts_no_qa_worker(home: Path, command: str) -> None:
    _state(home).mkdir(parents=True)
    retired = _retire(home)

    result = _service(home, *_args(home, command))

    assert result.returncode == 79, result.stderr
    assert str(retired) in result.stderr
    assert _starts(home) == []
    assert not (_state(home) / "qa-worker.pid").exists()
    assert not (_state(home) / "qa-worker.log").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root creates directories under a read-only parent")
@pytest.mark.parametrize("command", ["start", "restart", "ensure"])
def test_a_retired_host_refuses_before_creating_state(home: Path, command: str) -> None:
    retired = _retire(home)
    archived = home / "archived"
    archived.mkdir()
    archived.chmod(0o555)
    try:
        result = _service(home, command, ORCH_STATE_DIR=str(archived / "state"))
    finally:
        archived.chmod(0o755)

    assert result.returncode == 79, result.stderr
    assert str(retired) in result.stderr
    assert not (archived / "state").exists()
    assert _starts(home) == []


@pytest.mark.parametrize("command", ["start", "restart", "ensure"])
def test_a_host_retired_while_queued_on_the_service_lock_starts_no_qa_worker(
    home: Path, command: str
) -> None:
    _state(home).mkdir(parents=True)
    lock = os.open(_state(home) / "qa-worker-service.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)

    def retire_then_unlock() -> None:
        time.sleep(1)
        _retire(home)
        fcntl.flock(lock, fcntl.LOCK_UN)

    retirer = threading.Thread(target=retire_then_unlock)
    retirer.start()
    try:
        result = _service(home, command)
    finally:
        retirer.join()
        os.close(lock)

    assert result.returncode == 79, result.stderr
    assert "orch-retired" in result.stderr
    assert _starts(home) == []
    assert not (_state(home) / "qa-worker.pid").exists()


def test_a_running_supervisor_starts_no_worker_once_the_host_is_retired(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    supervisor = _supervisor(home)
    first = _wait_for(lambda: _starts(home))
    _retire(home)
    os.kill(first[0], signal.SIGTERM)

    _wait_for(lambda: not alive(supervisor))
    time.sleep(0.6)
    assert _starts(home) == first
    assert not (_state(home) / "qa-worker.pid").exists()
    assert "retired as the orch host" in (_state(home) / "qa-worker.log").read_text()


def test_stop_and_status_still_work_on_a_retired_host(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    supervisor = _supervisor(home)
    worker = _wait_for(lambda: _starts(home))[0]
    _retire(home)

    assert _service(home, "status").returncode == 0
    stopped = _service(home, "stop")
    assert stopped.returncode == 0, stopped.stderr
    assert not alive(supervisor) and not alive(worker)
    assert (_state(home) / "qa-worker.stopped").exists()
    assert _service(home, "status").returncode == 3


@pytest.mark.parametrize("command", ["start", "stop", "restart", "ensure", "_supervise"])
def test_the_service_refuses_outside_the_host_pid_namespace(
    home: Path, tmp_path: Path, command: str
) -> None:
    state = _state(home)
    state.mkdir(parents=True)
    (state / "qa-worker.pid").write_text("1667506\n", encoding="utf-8")
    before = sorted(p.relative_to(home) for p in home.rglob("*"))
    proc = fake_proc(tmp_path, "1728748\t61")

    result = _service(home, *_args(home, command), ORCH_PROC_DIR=str(proc))

    assert result.returncode == 4, result.stderr
    assert f"refusing to {command} from a non-host PID namespace" in result.stderr
    assert (state / "qa-worker.pid").read_text(encoding="utf-8") == "1667506\n"
    assert sorted(p.relative_to(home) for p in home.rglob("*")) == before
    assert _starts(home) == []


@pytest.mark.parametrize("command", ["start", "stop", "restart", "ensure"])
def test_the_pid_namespace_refusal_creates_no_state(home: Path, tmp_path: Path, command: str) -> None:
    before = sorted(p.relative_to(home) for p in home.rglob("*"))
    proc = fake_proc(tmp_path, "1728748\t61")

    result = _service(home, command, ORCH_PROC_DIR=str(proc))

    assert result.returncode == 4, result.stderr
    assert not _state(home).exists()
    assert sorted(p.relative_to(home) for p in home.rglob("*")) == before


def test_status_still_answers_outside_the_host_pid_namespace(home: Path, tmp_path: Path) -> None:
    proc = fake_proc(tmp_path, "1728748\t61")
    result = _service(home, "status", ORCH_PROC_DIR=str(proc))
    assert result.returncode == 3, result.stderr
    assert "refusing" not in result.stderr


def test_an_unknown_command_exits_2(home: Path) -> None:
    for args in ((), ("restart-now",)):
        result = _service(home, *args)
        assert result.returncode == 2, args
        assert "usage" in result.stderr
        assert "install-autostart|remove-autostart" in result.stderr


def _fake_crontab(tmp_path: Path, table: Path, list_status: int = 0) -> Path:
    crontab = tmp_path / "crontab"
    crontab.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\nfrom pathlib import Path\n"
        f"table = Path({str(table)!r})\n"
        "if sys.argv[1:] == ['-l']:\n"
        f"    if {list_status}:\n"
        "        sys.stderr.write('crontab: cannot open spool\\n')\n"
        f"        sys.exit({list_status})\n"
        "    sys.stdout.write(table.read_text()) if table.exists() else sys.exit(1)\n"
        "elif sys.argv[1:] == ['-']:\n"
        "    table.write_text(sys.stdin.read())\n",
        encoding="utf-8",
    )
    crontab.chmod(0o755)
    return crontab


def test_install_autostart_adds_tagged_cron_lines_and_remove_drops_them(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "crontab.txt"
    waiter = "@reboot /x/waiter-service.sh claude-bot ensure # factory-orch-waiter-claude-bot"
    table.write_text(f"0 1 * * * keep-me\n{waiter}\n", encoding="utf-8")
    crontab = _fake_crontab(tmp_path, table)
    marker = home / ".config/factory/qa-worker-autostart"
    for _ in range(2):
        result = _service(home, "install-autostart", ORCH_CRONTAB=str(crontab))
        assert result.returncode == 0, result.stderr
    lines = table.read_text().splitlines()
    tagged = [line for line in lines if line.endswith("# factory-qa-worker")]
    assert [line.split(" ", 1)[0] for line in tagged] == ["@reboot", "*/5"]
    assert tagged[1].startswith("*/5 * * * * ")
    assert all(f"{SERVICE} ensure >>{_state(home)}/qa-worker-service.log 2>&1" in line for line in tagged)
    assert lines[:2] == ["0 1 * * * keep-me", waiter]
    assert marker.exists()

    result = _service(home, "remove-autostart", ORCH_CRONTAB=str(crontab))
    assert result.returncode == 0, result.stderr
    assert table.read_text().splitlines() == ["0 1 * * * keep-me", waiter]
    assert not marker.exists()


def test_autostart_keeps_a_line_whose_tag_only_starts_with_its_own(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "crontab.txt"
    other = "@daily /usr/local/bin/qa-report # factory-qa-worker-report"
    crontab = str(_fake_crontab(tmp_path, table))
    for command in ("install-autostart", "remove-autostart"):
        table.write_text(f"{other}\n", encoding="utf-8")
        result = _service(home, command, ORCH_CRONTAB=crontab)
        assert result.returncode == 0, result.stderr
        assert table.read_text().splitlines().count(other) == 1, command


def test_the_reboot_line_reaches_ensure_after_an_install_time_state_dir_is_gone(
    home: Path, tmp_path: Path
) -> None:
    table = tmp_path / "crontab.txt"
    table.write_text("", encoding="utf-8")
    custom = tmp_path / "custom-state"
    result = _service(
        home, "install-autostart", ORCH_CRONTAB=str(_fake_crontab(tmp_path, table)), ORCH_STATE_DIR=str(custom)
    )
    assert result.returncode == 0, result.stderr
    reboot = next(line for line in table.read_text().splitlines() if line.startswith("@reboot "))
    shutil.rmtree(custom, ignore_errors=True)
    (home / ".config/factory/orch-retired").write_text("moved\n", encoding="utf-8")
    env = {name: value for name, value in sandbox_env(home, PATH="/usr/bin:/bin").items() if name != "ORCH_STATE_DIR"}
    cron = subprocess.run(
        ["sh", "-c", reboot.removeprefix("@reboot ")], env=env, text=True, capture_output=True, timeout=60, check=False
    )
    assert cron.returncode == 79, cron.stderr
    assert "refusing to ensure" in (_state(home) / "qa-worker-service.log").read_text()


@pytest.mark.parametrize("command", ["install-autostart", "remove-autostart"])
def test_autostart_changes_nothing_when_the_crontab_cannot_be_read(
    home: Path, tmp_path: Path, command: str
) -> None:
    table = tmp_path / "crontab.txt"
    table.write_text("0 1 * * * keep-me\n", encoding="utf-8")
    marker = home / ".config/factory/qa-worker-autostart"
    if command == "remove-autostart":
        marker.touch()
    result = _service(home, command, ORCH_CRONTAB=str(_fake_crontab(tmp_path, table, list_status=1)))
    assert result.returncode == 1
    assert "cannot read the crontab" in result.stderr
    assert table.read_text() == "0 1 * * * keep-me\n"
    assert marker.exists() == (command == "remove-autostart")


def test_autostart_without_crontab_writes_only_the_marker(home: Path, tmp_path: Path) -> None:
    marker = home / ".config/factory/qa-worker-autostart"
    missing = str(tmp_path / "no-crontab")
    result = _service(home, "install-autostart", ORCH_CRONTAB=missing)
    assert result.returncode == 0, result.stderr
    assert marker.exists()
    result = _service(home, "remove-autostart", ORCH_CRONTAB=missing)
    assert result.returncode == 0, result.stderr
    assert not marker.exists()


def test_the_service_script_is_strict_bash() -> None:
    text = SERVICE.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text


def _env_seen(home: Path) -> list[dict[str, str]]:
    path = home / "env-seen"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.skipif(not Path("/proc/self").exists(), reason="reads the worker's /proc/<pid>/cmdline")
def test_the_worker_gets_env_file_values_only_through_its_environment(home: Path, tmp_path: Path) -> None:
    token, poll_only, shared = (secrets.token_hex(16) for _ in range(3))
    shell = "$(touch $HOME/pwned)"
    cloud = _write_env(
        tmp_path / "cloud" / "qa-cloud.env",
        f"QA_TOKEN={token}\nQA_SHELL='{shell}'\nSHARED=cloud-{shared}\n",
        0o600,
    )
    _write_env(home / ".config/factory/orch-poll.env", f"QA_POLL_ONLY={poll_only}\nSHARED=poll-{shared}\n", 0o644)
    env = {"ORCH_QA_CLOUD_ENV_FILE": str(cloud)}

    started = _service(home, "start", **env)
    assert started.returncode == 0, started.stderr
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    assert (_state(home) / "qa-worker-child.pid").read_text().strip() == str(worker)
    assert _env_seen(home)[0] == {
        "QA_TOKEN": token, "QA_SHELL": shell, "QA_POLL_ONLY": poll_only, "SHARED": f"cloud-{shared}",
    }
    assert not (home / "pwned").exists()

    exposed = [
        Path(f"/proc/{worker}/cmdline").read_bytes(),
        Path(f"/proc/{supervisor}/cmdline").read_bytes(),
        Path(f"/proc/{supervisor}/environ").read_bytes(),
    ]
    status = _service(home, "status", **env)
    assert status.returncode == 0, status.stdout
    stopped = _service(home, "stop", **env)
    assert stopped.returncode == 0, stopped.stderr
    exposed += [
        (_state(home) / "qa-worker.log").read_bytes(),
        *(stream.encode() for run in (started, status, stopped) for stream in (run.stdout, run.stderr)),
    ]
    for value in (token, poll_only, shared, shell):
        for text in exposed:
            assert value.encode() not in text, value


@pytest.mark.parametrize("command", ["start", "restart", "ensure"])
def test_a_0644_env_file_is_refused_with_78_and_starts_nothing(home: Path, command: str) -> None:
    value = secrets.token_hex(16)
    cloud = _write_env(home / ".config/factory/qa-cloud.env", f"QA_TOKEN={value}\n", 0o644)
    hold = _state(home) / "qa-worker.stopped"
    if command == "start":
        hold.parent.mkdir(parents=True)
        hold.touch()

    result = _service(home, command)

    assert result.returncode == 78, result.stderr
    assert str(cloud) in result.stderr
    assert value not in result.stdout + result.stderr
    assert _starts(home) == []
    assert not (_state(home) / "qa-worker.pid").exists()
    assert _service(home, "status").returncode == 3
    log = _state(home) / "qa-worker.log"
    assert not log.exists() or value not in log.read_text()
    if command == "start":
        assert hold.exists()


def test_a_restart_refused_for_a_0644_env_file_leaves_the_running_worker_alone(home: Path) -> None:
    assert _service(home, "start").returncode == 0
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    (home / ".config/factory/qa-cloud.env").chmod(0o644)

    restarted = _service(home, "restart")

    assert restarted.returncode == 78, restarted.stderr
    assert alive(supervisor) and alive(worker)
    assert _supervisor(home) == supervisor
    assert _starts(home) == [worker]


def test_the_script_never_sources_or_evals_an_env_file() -> None:
    lines = SERVICE.read_text(encoding="utf-8").splitlines()
    assert not [line for line in lines if re.search(r"\beval\b", line)]
    assert [line.strip() for line in lines if re.match(r"^\s*(source|\.)\s", line)] == ['. "${HERE}/host-pidns.sh"']


@pytest.mark.parametrize("held", [False, True])
def test_a_restart_whose_env_file_goes_bad_during_the_drain_exits_78_and_starts_nothing(
    home: Path, held: bool,
) -> None:
    (home / "drain").touch()
    assert _service(home, "start").returncode == 0
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    hold = _state(home) / "qa-worker.stopped"
    if held:
        hold.touch()
    cloud = home / ".config/factory/qa-cloud.env"

    with ThreadPoolExecutor(max_workers=1) as pool:
        restarting = pool.submit(_service, home, "restart")
        _wait_for(lambda: (home / "draining").exists())
        cloud.chmod(0o644)
        (home / "drain").unlink()
        restarted = restarting.result()

    assert restarted.returncode == 78, restarted.stderr
    assert str(cloud) in restarted.stderr
    assert not alive(supervisor) and not alive(worker)
    assert _starts(home) == [worker]
    assert _service(home, "status").returncode == 3
    assert hold.exists() == held
