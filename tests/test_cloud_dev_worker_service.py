"""Tests for deploy/orch-cloud-dev-worker.service and deploy/cloud-dev-worker-service.sh."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import procs
from tests.conftest import reap_home, sandbox_env
from tests.procs import alive

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy" / "orch-cloud-dev-worker.service"
SERVICE = ROOT / "deploy" / "cloud-dev-worker-service.sh"

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="bash supervisor requires POSIX")

FAKE_ORCH = """#!/usr/bin/env python3
import fcntl, json, os, signal, sys, time
from pathlib import Path

assert sys.argv[1:] == ["cloud-dev-worker"], sys.argv
seen = {k: v for k, v in os.environ.items() if k.startswith("QA_") or k == "SHARED"}
with (Path(os.environ["HOME"]) / "env-seen").open("a") as handle:
    handle.write(json.dumps(seen) + "\\n")
starts = Path(os.environ["HOME"]) / "starts"
with starts.open("a") as handle:
    handle.write(f"{os.getpid()} {os.environ.get('ORCH_DB', '')}\\n")
lock = open(os.environ["ORCH_DB"] + ".cloud-dev-worker.lock", "a")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("another cloud dev worker holds this database", file=sys.stderr)
    sys.exit(1)


def on_term(*_):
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


def test_unit_contract_and_no_credentials() -> None:
    unit = UNIT.read_text(encoding="utf-8")
    assert "ExecStart=%h/.local/bin/orch cloud-dev-worker\n" in unit
    assert "Restart=always" in unit
    assert "RestartSec=5" in unit
    assert "RestartPreventExitStatus=79" in unit
    assert "Environment=PYTHONUNBUFFERED=1" in unit
    assert (
        "EnvironmentFile=-%h/.config/factory/orch-poll.env\n"
        "EnvironmentFile=-%h/.config/factory/qa-cloud.env\n"
    ) in unit
    assert "cloud-dev-worker-service.sh" in unit
    assert "webhook.env" not in unit
    text = unit.lower()
    for word in ("token=", "password", "auth.json"):
        assert word not in text, word
    assert "nothing in this repository installs, enables, or starts this unit" in text


def test_service_script_hygiene_and_lf_endings() -> None:
    raw = SERVICE.read_bytes()
    assert b"\r\n" not in raw, "shell supervisor must use LF line endings"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "orch-qa-worker" not in text
    assert "orch cloud-dev-worker" in text or '"${HOME}/.local/bin/orch" cloud-dev-worker' in text
    assert ".cloud-dev-worker.lock" in text
    assert "# factory-cloud-dev-worker" in text
    if sys.platform != "win32":
        assert os.access(SERVICE, os.X_OK), "cloud-dev-worker-service.sh must be executable"
        syntax = subprocess.run(["bash", "-n", str(SERVICE)], text=True, capture_output=True, check=False)
        assert syntax.returncode == 0, syntax.stderr


def _write_env(path: Path, text: str, mode: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _make_home(home: Path) -> Path:
    orch = home / ".local" / "bin" / "orch"
    orch.parent.mkdir(parents=True)
    orch.write_text(FAKE_ORCH, encoding="utf-8")
    orch.chmod(0o755)
    _write_env(home / ".config/factory/qa-cloud.env", "", 0o600)
    return home


_groups: dict[Path, set[int]] = {}


def _state(home: Path) -> Path:
    return home / ".local/state/factory"


def _service(home: Path, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    env = sandbox_env(
        home,
        **{"PATH": "/usr/bin:/bin", "ORCH_CLOUD_DEV_WORKER_RESTART_SEC": "0.2", **extra},
    )
    env = {
        name: value
        for name, value in env.items()
        if value != "<unset>" and (name != "ORCH_DB" or name in extra)
    }
    done = subprocess.run(
        ["bash", str(SERVICE), *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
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
    return int((_state(home) / "cloud-dev-worker.pid").read_text().strip())


def _stop(home: Path) -> None:
    try:
        _service(home, "stop")
    finally:
        for pid in _starts(home):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        reap_home(home)
        procs.kill(_groups.pop(home, set()))


@pytest.fixture
def home(tmp_path: Path):
    home = _make_home(tmp_path / "home")
    try:
        yield home
    finally:
        _stop(home)


def _fake_crontab(tmp_path: Path, table: Path, list_status: int = 0, no_crontab: bool = False) -> Path:
    crontab = tmp_path / "crontab"
    crontab.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\nfrom pathlib import Path\n"
        f"table = Path({str(table)!r})\n"
        "if sys.argv[1:] == ['-l']:\n"
        f"    if {no_crontab} and not table.exists():\n"
        "        sys.stderr.write('no crontab for factory\\n')\n"
        "        sys.exit(1)\n"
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


@POSIX_ONLY
def test_start_status_ensure_restart_and_stop_drive_one_supervised_worker(home: Path) -> None:
    _write_env(home / ".config/factory/orch-poll.env", "SHARED=poll\n", 0o600)
    _write_env(home / ".config/factory/qa-cloud.env", "QA_TEST=1\nSHARED=qa\n", 0o600)

    started = _service(home, "start")
    assert started.returncode == 0, started.stderr
    worker = _wait_for(lambda: _starts(home))[0]
    supervisor = _supervisor(home)
    assert alive(worker) and alive(supervisor)
    assert _start_lines(home)[0][1] == str(_state(home).resolve() / "orch.db")
    seen = json.loads((home / "env-seen").read_text().splitlines()[0])
    assert seen == {"QA_TEST": "1", "SHARED": "qa"}

    again = _service(home, "start")
    assert again.returncode == 0 and "already running" in again.stdout
    assert _supervisor(home) == supervisor
    assert _service(home, "status").returncode == 0

    restarted = _service(home, "restart")
    assert restarted.returncode == 0, restarted.stderr
    _wait_for(lambda: len(_starts(home)) == 2)
    assert _service(home, "status").returncode == 0

    stopped = _service(home, "stop")
    assert stopped.returncode == 0, stopped.stderr
    assert (_state(home) / "cloud-dev-worker.stopped").exists()
    assert _service(home, "status").returncode == 3

    # ensure respects the stop hold and does not relaunch.
    assert _service(home, "ensure").returncode == 0
    assert _service(home, "status").returncode == 3
    assert len(_starts(home)) == 2


@POSIX_ONLY
def test_killed_worker_restarts_with_backoff_under_same_supervisor(home: Path) -> None:
    (home / "plan").write_text("0\n")
    assert (
        _service(
            home,
            "start",
            ORCH_CLOUD_DEV_WORKER_RESTART_MAX="0.8",
            ORCH_CLOUD_DEV_WORKER_POLL_SEC="0.1",
        ).returncode
        == 0
    )
    log = _state(home) / "cloud-dev-worker.log"
    pauses = _wait_for(
        lambda: (
            found
            if len(found := re.findall(r"restarting in (\S+)s", log.read_text())) >= 4
            else None
        )
    )
    assert pauses[:4] == ["0.2", "0.4", "0.8", "0.8"]


@POSIX_ONLY
def test_refuses_bad_env_mode_and_retired_host(home: Path) -> None:
    _write_env(home / ".config/factory/qa-cloud.env", "QA_TEST=1\n", 0o644)
    bad = _service(home, "start")
    assert bad.returncode == 78
    assert _service(home, "status").returncode == 3

    _write_env(home / ".config/factory/qa-cloud.env", "QA_TEST=1\n", 0o600)
    (home / ".config/factory/orch-retired").write_text("moved\n", encoding="utf-8")
    for cmd in ("start", "restart", "ensure"):
        refused = _service(home, cmd)
        assert refused.returncode == 79, (cmd, refused.stderr)


@POSIX_ONLY
def test_install_and_remove_autostart_manage_only_cloud_dev_marker(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "crontab.txt"
    qa_line = "*/5 * * * * /x/qa-worker-service.sh ensure >>/tmp/qa.log 2>&1 # factory-qa-worker"
    table.write_text(f"0 1 * * * keep-me\n{qa_line}\n", encoding="utf-8")
    crontab = _fake_crontab(tmp_path, table)
    marker = home / ".config/factory/cloud-dev-worker-autostart"

    for _ in range(2):
        res = _service(home, "install-autostart", ORCH_CRONTAB=str(crontab))
        assert res.returncode == 0, res.stderr
    lines = table.read_text().splitlines()
    tagged = [line for line in lines if line.endswith("# factory-cloud-dev-worker")]
    assert [line.split(" ", 1)[0] for line in tagged] == ["@reboot", "*/5"]
    assert all(
        f"{SERVICE} ensure >>{_state(home)}/cloud-dev-worker-service.log 2>&1" in line
        for line in tagged
    )
    assert lines[:2] == ["0 1 * * * keep-me", qa_line]
    assert marker.exists()

    removed = _service(home, "remove-autostart", ORCH_CRONTAB=str(crontab))
    assert removed.returncode == 0, removed.stderr
    assert table.read_text().splitlines() == ["0 1 * * * keep-me", qa_line]
    assert not marker.exists()


@POSIX_ONLY
def test_autostart_handles_empty_crontab_and_refuses_unreadable_crontab(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "new-crontab.txt"
    crontab = _fake_crontab(tmp_path, table, no_crontab=True)
    res = _service(home, "install-autostart", ORCH_CRONTAB=str(crontab))
    assert res.returncode == 0, res.stderr
    assert len(table.read_text().splitlines()) == 2

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    broken = _fake_crontab(bad_dir, table, list_status=1)
    bad = _service(home, "remove-autostart", ORCH_CRONTAB=str(broken))
    assert bad.returncode == 1
    assert len(table.read_text().splitlines()) == 2

    bad_cmd = _service(home, "bogus")
    assert bad_cmd.returncode == 2
    assert "usage" in bad_cmd.stderr


@POSIX_ONLY
def test_reboot_cron_line_reaches_ensure_after_custom_state_dir_removed(home: Path, tmp_path: Path) -> None:
    table = tmp_path / "crontab.txt"
    table.write_text("", encoding="utf-8")
    custom = tmp_path / "custom-state"
    res = _service(
        home,
        "install-autostart",
        ORCH_CRONTAB=str(_fake_crontab(tmp_path, table)),
        ORCH_STATE_DIR=str(custom),
    )
    assert res.returncode == 0, res.stderr
    reboot = next(line for line in table.read_text().splitlines() if line.startswith("@reboot "))
    shutil.rmtree(custom, ignore_errors=True)
    (home / ".config/factory/orch-retired").write_text("moved\n", encoding="utf-8")
    env = {
        name: value
        for name, value in sandbox_env(home, PATH="/usr/bin:/bin").items()
        if name != "ORCH_STATE_DIR"
    }
    cron = subprocess.run(
        ["sh", "-c", reboot.removeprefix("@reboot ")],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert cron.returncode == 79, cron.stderr
    assert "refusing to ensure" in (_state(home) / "cloud-dev-worker-service.log").read_text()
