from __future__ import annotations

import getpass
import hashlib
import json
import platform
import re
import socket
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from lib.qa_runners import Lane
from lib.qa_runners.gemini_trial import NEON_LOW, TrialWorkspace, build_invocation
from scripts import qa_gemini_stop_check as stop_check

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "qa_gemini_stop_check.py"
UNOBSERVABLE = ["gemini-cli", "hosted-model", "non-python-network", "supervisor-identity"]
ISOLATION = {
    "scratch": "fresh", "client": "local-stand-in", "worker_env": "allowlisted", "network": "none-observed",
}
linux = pytest.mark.skipif(sys.platform != "linux", reason="requires PR_SET_CHILD_SUBREAPER")

SUPERVISOR = """
import ctypes, os, signal, sys

PR_SET_CHILD_SUBREAPER = 36
assert ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
command = [sys.executable, sys.argv[1], "--run", "--json"]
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


@pytest.mark.parametrize("args", [[], ["--ru"], ["--format", "json"], ["--json"], ["--run", "--js"]])
def test_requires_explicit_invocation(tmp_path, args):
    result = subprocess.run(
        [sys.executable, SCRIPT, *args], env={"TMPDIR": str(tmp_path)}, capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "--run" in result.stderr and not result.stdout
    assert not list(tmp_path.iterdir())


def test_refuses_without_scratch(tmp_path):
    result = subprocess.run(
        [sys.executable, SCRIPT, "--run", "--json"], env={"TMPDIR": str(tmp_path / "missing")},
        capture_output=True, text=True,
    )
    assert result.returncode == 1 and not result.stderr
    assert json.loads(result.stdout) == {
        "check": "gemini-stop", "schema_version": 1, "status": "refused", "reason": "shutdown-unknown",
        "profile": None, "runtime": None, "unobservable": UNOBSERVABLE,
        "isolation": dict.fromkeys(ISOLATION, "unproven"),
        "cases": {"lifecycle": "not-run", "group-stop": "not-run", "replay": "not-run"},
    }


def test_checkout_starts_no_git_maintenance(tmp_path, monkeypatch):
    trace = tmp_path / "git-trace"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        stop_check._checkout(Path(scratch))
    events = (json.loads(line) for line in trace.read_text().splitlines())
    commands = [event["name"] for event in events if event["event"] == "cmd_name"]
    assert "commit" in commands
    assert "maintenance" not in commands and "gc" not in commands


def test_text_by_default(tmp_path):
    result = subprocess.run(
        [sys.executable, SCRIPT, "--run"], env={"TMPDIR": str(tmp_path / "missing")},
        capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert result.stdout == (
        "gemini-stop refused shutdown-unknown schema=1 lifecycle=not-run group-stop=not-run replay=not-run\n"
    )


def _invocation(root):
    workspace = TrialWorkspace(
        root / "worker", root / "checkout", "0" * 40, root / "client", root / "browser", reset_fixture=lambda: None,
    )
    return build_invocation(workspace, Lane("offline", "Offline", "local/check", "main", "offline", NEON_LOW))


def test_profile_digest_tracks_invocation(tmp_path):
    invocation = _invocation(tmp_path)
    profile = stop_check._profile(invocation)
    assert profile == stop_check._profile(_invocation(tmp_path / "different"))
    assert profile["digest"] != stop_check._profile(replace(invocation, argv=(*invocation.argv, "--extra")))["digest"]
    assert profile["digest"] != stop_check._profile(replace(invocation, env={**invocation.env, "EXTRA": ""}))["digest"]
    assert profile == stop_check._profile(replace(invocation, env={**invocation.env, "HOME": "private"}))


def test_network_hook_records_connect(tmp_path):
    marker = tmp_path / "network"
    probe = """
import socket, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.qa_gemini_stop_check import _watch_network
_watch_network(Path(sys.argv[2]))
with socket.socket() as client:
    try:
        client.connect(("127.0.0.1", 9))
    except PermissionError:
        pass
"""
    subprocess.run([sys.executable, "-I", "-c", probe, SCRIPT.parents[1], marker], check=True, timeout=5)
    assert marker.read_bytes() == b""


def _supervised(tmp_path: Path, reaping: str, **settings) -> subprocess.CompletedProcess:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    sentinel = home / "keep"
    sentinel.write_text("untouched")
    database = tmp_path / "production.db"
    database.write_text("untouched")
    env = {"TMPDIR": str(scratch), "HOME": str(home), "ORCH_DB": str(database), **settings}
    with subprocess.Popen(["/bin/sleep", "90"], start_new_session=True) as unrelated:
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-c", SUPERVISOR, SCRIPT, reaping],
                env=env, capture_output=True, text=True, timeout=60,
            )
            assert unrelated.poll() is None
        finally:
            unrelated.terminate()
    assert not result.stderr
    assert not list(scratch.iterdir())
    assert list(home.iterdir()) == [sentinel] and sentinel.read_text() == database.read_text() == "untouched"
    for private in (str(tmp_path), "gemini-stop-check-", socket.gethostname(), getpass.getuser(), *env.values()):
        assert private not in result.stdout
    data = json.loads(result.stdout)
    assert set(data) == {
        "check", "schema_version", "status", "reason", "cases", "profile", "runtime", "isolation", "unobservable",
    }
    assert data["check"] == "gemini-stop" and data["schema_version"] == 1
    assert data["unobservable"] == UNOBSERVABLE
    assert data["isolation"] == ISOLATION
    digest = data["profile"]["digest"]
    assert re.fullmatch("sha256:[0-9a-f]{64}", digest)
    assert data["profile"] == stop_check._profile(_invocation(tmp_path)) == {
        "provider": "gemini-trial", "model": "gemini-4-neon-low", "transport": "LocalProcessTransport",
        "kill_grace_seconds": 5, "digest": digest,
    }
    runtime = {
        "implementation": sys.implementation.name, "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "os": sys.platform, "machine": platform.machine(), "kernel": platform.release(),
    }
    encoded = json.dumps(runtime, sort_keys=True, separators=(",", ":")).encode()
    assert data["runtime"] == {**runtime, "digest": "sha256:" + hashlib.sha256(encoded).hexdigest()}
    return result


@linux
def test_ready_with_prompt_reaping_parent(tmp_path):
    result = _supervised(tmp_path, "prompt")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["status"] == "ready" and data["reason"] is None
    assert data["cases"] == {"lifecycle": "pass", "group-stop": "pass", "replay": "pass"}


@linux
def test_refuses_when_teardown_unconfirmed(tmp_path):
    result = _supervised(tmp_path, "delayed")
    assert result.returncode == 1
    data = json.loads(result.stdout)
    assert data["status"] == "refused" and data["reason"] == "shutdown-unknown"
    assert data["cases"] == {"lifecycle": "pass", "group-stop": "shutdown-unknown", "replay": "shutdown-unknown"}


@linux
def test_never_runs_gemini_cli(tmp_path):
    gemini = tmp_path / "gemini"
    gemini.write_text('#!/bin/sh\ntouch "$0.called"\n')
    gemini.chmod(0o700)
    result = _supervised(tmp_path, "prompt", PATH=f"{tmp_path}:/usr/bin:/bin")
    assert result.returncode == 0
    assert not (tmp_path / "gemini.called").exists()


@linux
def test_ignores_inherited_provider_settings(tmp_path):
    result = _supervised(
        tmp_path, "prompt", GEMINI_API_KEY="private-gemini-key", GOOGLE_API_KEY="private-google-key",
        GOOGLE_APPLICATION_CREDENTIALS=str(tmp_path / "private-credentials"),
        GEMINI_CLI_HOME=str(tmp_path / "private-profile"), HTTPS_PROXY="https://private.invalid",
    )
    assert result.returncode == 0


@pytest.mark.parametrize("evidence", ["network", "unexpected-key", "missing-keys"])
def test_refuses_unproven_isolation(tmp_path, monkeypatch, capsys, evidence):
    invocations = {case: _invocation(tmp_path / case) for case in stop_check.CASES}
    for case, invocation in invocations.items():
        (tmp_path / case).mkdir()
        (tmp_path / case / "env-keys").write_text(json.dumps(sorted(invocation.env)))
    if evidence == "network":
        (tmp_path / "network").touch()
    elif evidence == "unexpected-key":
        keys = sorted([*invocations["replay"].env, "GEMINI_API_KEY"])
        (tmp_path / "replay" / "env-keys").write_text(json.dumps(keys))
    else:
        (tmp_path / "replay" / "env-keys").unlink()
    observed = {
        "cases": dict.fromkeys(stop_check.CASES, "pass"), "profile": stop_check._profile(_invocation(tmp_path)),
        "runtime": stop_check._runtime(), "isolation": stop_check._isolation(tmp_path, invocations),
    }
    monkeypatch.setattr(stop_check, "_check", lambda root: observed)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--run", "--json"])
    assert stop_check.main() == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and data["reason"] == "isolation-unproven"
    field = "network" if evidence == "network" else "worker_env"
    assert data["isolation"] == {**ISOLATION, field: "unproven"}


@pytest.mark.parametrize("section,key", [
    ("profile", "digest"), ("profile", "model"), ("runtime", "kernel"),
    ("isolation", "network"), ("cases", "replay"), ("cases", "extra"),
])
def test_rejects_unexpected_child_data(tmp_path, section, key):
    observed = {
        "cases": dict.fromkeys(stop_check.CASES, "pass"), "profile": stop_check._profile(_invocation(tmp_path)),
        "runtime": stop_check._runtime(), "isolation": ISOLATION.copy(),
    }
    observed[section][key] = "private"
    with pytest.raises(ValueError):
        stop_check._validate(observed)
