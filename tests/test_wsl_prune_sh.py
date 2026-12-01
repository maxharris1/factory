"""deploy/wsl-prune.sh and its daily user timer (issue #2284), run in a temporary HOME."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from lib import wsl_prune

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "wsl-prune.sh"
SERVICE = ROOT / "deploy" / "factory-wsl-prune.service"
TIMER = ROOT / "deploy" / "factory-wsl-prune.timer"
UNITS = (SERVICE.name, TIMER.name)

FAKE_SYSTEMCTL = """#!/bin/sh
echo "$*" >>"$HOME/systemctl-calls"
exit 0
"""

FAKE_ORCH = f"""#!{sys.executable}
import json, os, sys
with open(os.path.join(os.environ["HOME"], "orch-argv"), "a") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
"""


def _executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    return home


def _run(home: Path, *args: str, **extra: str) -> subprocess.CompletedProcess:
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin",
           "ORCH_SYSTEMCTL": str(home / "no-such-systemctl"), **extra}
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, text=True,
                          capture_output=True, timeout=60, check=False)


def test_timer_runs_daily_at_0430_new_york_and_catches_up() -> None:
    timer = TIMER.read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 04:30:00 America/New_York\n" in timer
    assert "Persistent=true\n" in timer
    assert "Unit=factory-wsl-prune.service\n" in timer
    assert "WantedBy=timers.target\n" in timer


def test_service_runs_the_script_once_and_treats_a_busy_lock_as_success() -> None:
    service = SERVICE.read_text(encoding="utf-8")
    assert "Type=oneshot\n" in service
    assert "ExecStart=%h/factory/deploy/wsl-prune.sh run\n" in service
    assert "SuccessExitStatus=75\n" in service


def test_script_is_executable() -> None:
    assert SCRIPT.stat().st_mode & 0o111
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0


def test_install_and_remove_autostart(home: Path) -> None:
    systemctl = _executable(home / "fake-bin" / "systemctl", FAKE_SYSTEMCTL)
    result = _run(home, "install-autostart", ORCH_SYSTEMCTL=str(systemctl))

    assert result.returncode == 0, result.stderr
    units = home / ".config" / "systemd" / "user"
    service = (units / SERVICE.name).read_text(encoding="utf-8")
    assert f"ExecStart={ROOT}/deploy/wsl-prune.sh run\n" in service
    assert "%h/factory/" not in service
    assert (units / TIMER.name).read_text(encoding="utf-8") == TIMER.read_text(encoding="utf-8")
    assert (home / "systemctl-calls").read_text().splitlines() == [
        "--user show-environment",
        "--user daemon-reload",
        "--user enable --now factory-wsl-prune.timer",
    ]

    removed = _run(home, "remove-autostart", ORCH_SYSTEMCTL=str(systemctl))
    assert removed.returncode == 0, removed.stderr
    assert "--user disable --now factory-wsl-prune.timer" in (home / "systemctl-calls").read_text()
    assert not any((units / name).exists() for name in UNITS)


def test_install_autostart_without_systemd_writes_nothing(home: Path) -> None:
    result = _run(home, "install-autostart")
    assert result.returncode == 1
    assert "systemd" in result.stderr
    assert not (home / ".config").exists()


@pytest.mark.parametrize(("args", "passed"), [
    (("run", "--dry-run", "-v"), ["--dry-run", "-v"]),
    (("--dry-run",), ["--dry-run"]),
    ((), []),
    (("run", "--only", "db-copies"), ["--only", "db-copies"]),
])
def test_run_passes_its_arguments_to_orch_prune_run(home: Path, args, passed) -> None:
    orch = _executable(home / "bin" / "orch", FAKE_ORCH)
    result = _run(home, *args, ORCH_BIN=str(orch))
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in (home / "orch-argv").read_text().splitlines()]
    assert calls == [["prune", "run", *passed]]


def test_header_and_docstring_state_the_caps() -> None:
    header = "".join(line for line in SCRIPT.read_text(encoding="utf-8").splitlines(True)
                     if line.startswith("#"))
    for cap in ("6 h", "newest 5", "48 h", "newest 15", "1 d", "exit 75", "wsl-prune.lock"):
        assert cap in header, cap
        assert cap in wsl_prune.__doc__, cap
