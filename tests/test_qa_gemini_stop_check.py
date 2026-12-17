from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from scripts.qa_gemini_stop_check import _checkout

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "qa_gemini_stop_check.py"
linux = pytest.mark.skipif(sys.platform != "linux", reason="requires PR_SET_CHILD_SUBREAPER")

SUPERVISOR = """
import ctypes, os, signal, sys

PR_SET_CHILD_SUBREAPER = 36
assert ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
command = [sys.executable, sys.argv[1], "--run", "--format", "json"]
check = os.posix_spawn(sys.executable, command, os.environ)
if sys.argv[2] == "delayed":
    os.waitid(os.P_PID, check, os.WEXITED | os.WNOWAIT)
exit_code = None
reaped = []
while True:
    try:
        pid, status = os.waitpid(-1, os.WNOHANG if exit_code is not None else 0)
    except ChildProcessError:
        break
    assert pid, "live descendant left after check"
    code = os.waitstatus_to_exitcode(status)
    if pid == check:
        exit_code = code
    else:
        reaped.append(code)
assert len(reaped) == 2 and all(code in (-signal.SIGTERM, -signal.SIGKILL) for code in reaped), reaped
sys.exit(exit_code)
"""


@pytest.mark.parametrize("args", [[], ["--ru"], ["--format", "json"]])
def test_requires_explicit_invocation(tmp_path, args):
    result = subprocess.run(
        [sys.executable, SCRIPT, *args], env={"TMPDIR": str(tmp_path)}, capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "--run" in result.stderr and not result.stdout
    assert not list(tmp_path.iterdir())


def test_refuses_without_scratch(tmp_path):
    result = subprocess.run(
        [sys.executable, SCRIPT, "--run"], env={"TMPDIR": str(tmp_path / "missing")},
        capture_output=True, text=True,
    )
    assert result.returncode == 1 and not result.stderr
    assert json.loads(result.stdout) == {
        "check": "gemini-stop", "status": "refused", "reason": "shutdown-unknown",
        "cases": {"lifecycle": "not-run", "group-stop": "not-run", "replay": "not-run"},
    }


def test_checkout_starts_no_git_maintenance(tmp_path, monkeypatch):
    trace = tmp_path / "git-trace"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        _checkout(Path(scratch))
    events = (json.loads(line) for line in trace.read_text().splitlines())
    commands = [event["name"] for event in events if event["event"] == "cmd_name"]
    assert "commit" in commands
    assert "maintenance" not in commands and "gc" not in commands


def _supervised(tmp_path: Path, reaping: str) -> subprocess.CompletedProcess:
    sentinel = tmp_path / "keep"
    sentinel.write_text("untouched")
    with subprocess.Popen(["/bin/sleep", "90"], start_new_session=True) as unrelated:
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-c", SUPERVISOR, SCRIPT, reaping],
                env={"TMPDIR": str(tmp_path), "HOME": str(tmp_path)},
                capture_output=True, text=True, timeout=60,
            )
            assert unrelated.poll() is None
        finally:
            unrelated.terminate()
    assert not result.stderr
    assert list(tmp_path.iterdir()) == [sentinel] and sentinel.read_text() == "untouched"
    assert str(tmp_path) not in result.stdout and not any(c.isdigit() for c in result.stdout)
    return result


@linux
def test_ready_with_prompt_reaping_parent(tmp_path):
    result = _supervised(tmp_path, "prompt")
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "check": "gemini-stop", "status": "ready", "reason": None,
        "cases": {"lifecycle": "pass", "group-stop": "pass", "replay": "pass"},
    }


@linux
def test_refuses_when_teardown_unconfirmed(tmp_path):
    result = _supervised(tmp_path, "delayed")
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "check": "gemini-stop", "status": "refused", "reason": "shutdown-unknown",
        "cases": {"lifecycle": "pass", "group-stop": "shutdown-unknown", "replay": "shutdown-unknown"},
    }
