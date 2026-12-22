from __future__ import annotations

import getpass
import hashlib
import json
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_hosted_pair
from lib.qa_runners import Lane, gemini_trial
from lib.qa_runners.gemini_trial import (
    ENV_ALLOWLIST, NEON_LOW, GeminiTrialRunner, LocalProcessTransport, TrialWorkspace, build_invocation, stop_profile,
    teardown_refusal,
)
from scripts import qa_gemini_stop_check as stop_check

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "qa_gemini_stop_check.py"
UNOBSERVABLE = ["gemini-cli", "hosted-model", "non-python-network", "supervisor-identity"]
ISOLATION = {
    "scratch": "fresh", "client": "local-stand-in", "worker_env": "allowlisted", "network": "none-observed",
}
linux = pytest.mark.skipif(sys.platform != "linux", reason="requires PR_SET_CHILD_SUBREAPER")

SUPERVISOR = """
import ctypes, json, os, sys

PR_SET_CHILD_SUBREAPER = 36
assert ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
reaping, report, *command = sys.argv[1:]
check = os.posix_spawn(sys.executable, command, os.environ)
if reaping == "delayed":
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
        reaped.append({"code": code, "after_check": exit_code is not None})
with open(report, "w") as file:
    json.dump(reaped, file)
sys.exit(exit_code)
"""

# Reaches seams the CLI cannot select, such as a live grandchild that outlives the signaled leader.
DRIVER = """
import io, json, os, signal, subprocess, sys
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from lib.qa_runners.gemini_trial import LocalProcessTransport
from scripts import qa_gemini_stop_check as check

mode, report = sys.argv[2], Path(sys.argv[3])
if mode.endswith("+no-pidfd"):
    mode = mode.removesuffix("+no-pidfd")
    vars(os).pop("pidfd_open", None)
calls = []
confirm_gone = LocalProcessTransport.confirm_gone


def counted(self, handle):
    calls.append(handle.handle_id)
    return confirm_gone(self, handle)


def leader_only(self, handle):
    proc = self._own(handle)
    if proc is not None:
        proc.send_signal(signal.SIGTERM)


def in_process(root, app):
    os.chdir(root)
    os.environ.clear()
    os.environ.update(PATH="/usr/bin:/bin", HOME=str(root / "home"), TMPDIR=str(root))
    decoys = []
    if mode.startswith("live"):
        LocalProcessTransport.terminate = leader_only
        owned_home = {"HOME": str(root / "group-stop" / "worker" / "home")}
        decoys = [
            subprocess.Popen(["/bin/sleep", "60"], stdout=subprocess.DEVNULL, start_new_session=True),
            subprocess.Popen(["/bin/sleep", "60"], stdout=subprocess.DEVNULL, env=owned_home, start_new_session=True),
        ]
    if mode == "unobservable":
        check.PROC = root / "proc"
        check.PROC.mkdir()
    elif mode == "live-unobservable":
        check.PROC = root / "missing-proc"
    stdout = io.StringIO()
    try:
        with redirect_stdout(stdout):
            check._child(app)
        alive = [decoy.poll() is None for decoy in decoys]
        sleepers = [int(marker.read_text()) for marker in sorted(root.glob("*/running"))]
    finally:
        for decoy in decoys:
            decoy.kill()
            decoy.wait()
        os.chdir("/")
    report.write_text(json.dumps({"confirm_gone": [calls.count(pid) for pid in dict.fromkeys(calls)], "decoys": alive, "sleepers": sleepers}))
    observed = json.loads(stdout.getvalue())
    check._validate(observed)
    return observed


LocalProcessTransport.confirm_gone = counted
check._check = in_process
sys.argv = ["qa_gemini_stop_check.py", "--run", "--json"]
sys.exit(check.main())
"""


@pytest.mark.parametrize("args", [[], ["--ru"], ["--format", "json"], ["--json"], ["--app"], ["--run", "--js"]])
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
        "check": "gemini-stop", "schema_version": 2, "status": "refused", "reason": "shutdown-unknown",
        "profile": None, "runtime": None, "unobservable": UNOBSERVABLE,
        "isolation": dict.fromkeys(ISOLATION, "unproven"),
        "cases": {"lifecycle": "not-run", "group-stop": "not-run", "replay": "not-run"},
        "descendants": {"lifecycle": "unobservable", "group-stop": "unobservable", "replay": "unobservable"},
    }


def test_checkout_starts_no_git_maintenance(tmp_path, monkeypatch, git_auto_maintenance):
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
        "gemini-stop refused shutdown-unknown schema=2 lifecycle=not-run group-stop=not-run replay=not-run\n"
    )


LANE = Lane("offline", "Offline", "local/check", "main", "offline", NEON_LOW)
DIGESTS = {
    False: "sha256:84782365d559879d9eefecceb05d085582a3de7f8b275698ebdf662fdc2e0b74",
    True: "sha256:e48742e5219e97cd4a00c84cda7f65677341849097df982a356a2351e879fc35",
}


def _workspace(root, app=False):
    return TrialWorkspace(
        root / "worker", root / "checkout", "0" * 40, root / "client", root / "browser", reset_fixture=lambda: None,
        origin=stop_check.APP_ORIGIN if app else None,
    )


def _invocation(root, app=False):
    return build_invocation(_workspace(root, app), LANE)


def test_profile_digest_tracks_invocation(tmp_path):
    invocation = _invocation(tmp_path)
    profile = stop_profile(invocation)
    assert profile == stop_profile(_invocation(tmp_path / "different"))
    assert profile["digest"] != stop_profile(replace(invocation, argv=(*invocation.argv, "--extra")))["digest"]
    assert profile["digest"] != stop_profile(replace(invocation, env={**invocation.env, "EXTRA": ""}))["digest"]
    assert profile == stop_profile(replace(invocation, env={**invocation.env, "HOME": "private"}))
    assert profile != stop_profile(_invocation(tmp_path, app=True))
    assert stop_profile(_invocation(tmp_path, app=True)) == stop_profile(build_invocation(
        replace(_workspace(tmp_path), origin="http://127.0.0.2:8787/"), LANE,
    ))


def test_stop_profile_contract_is_pinned(tmp_path):
    invocation = _invocation(tmp_path)
    contract = (
        sorted(ENV_ALLOWLIST),
        ["<client>", *(arg.replace(str(invocation.stdin_path), "<brief>") for arg in invocation.argv[1:])],
        gemini_trial._KILL_GRACE_SECONDS, LocalProcessTransport.__name__,
        {app: stop_profile(_invocation(tmp_path, app))["digest"] for app in (False, True)},
    )
    assert contract == (
        [
            "CI", "HOME", "NO_COLOR", "PATH", "QA_BRIEF", "QA_BROWSER", "QA_EVIDENCE_DIR", "QA_ORIGIN",
            "TERM", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
        ],
        [
            "<client>", "-p", "Execute the QA brief provided on stdin (<brief>).", "--model", "gemini-4-neon-low",
            "--output-format", "stream-json", "--dangerously-skip-permissions",
        ],
        5, "LocalProcessTransport", DIGESTS,
    ), "stop proof contract changed: follow 'When to invalidate a result' in docs/architecture/qa-gemini-stop-check.md"
    assert not hasattr(stop_check, "_profile")
    assert qa_hosted_pair.stop_profile is gemini_trial.stop_profile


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


def _supervised(
    tmp_path: Path, reaping: str, driver: str | None = None, parent: str | None = None, app: bool = False,
    **settings,
) -> tuple[dict, dict]:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    sentinel = home / "keep"
    sentinel.write_text("untouched")
    database = tmp_path / "production.db"
    database.write_text("untouched")
    reaped, driven = tmp_path / "reaped.json", tmp_path / "driver.json"
    env = {"TMPDIR": str(scratch), "HOME": str(home), "ORCH_DB": str(database), **settings}
    if driver is None:
        command = [sys.executable, str(SCRIPT), "--run", "--json", *(["--app"] if app else [])]
    else:
        command = [sys.executable, "-I", "-B", "-c", DRIVER, str(SCRIPT.parents[1]), driver, str(driven)]
    command = [sys.executable, "-I", "-c", SUPERVISOR, reaping, str(reaped), *command]
    if parent is not None:
        command = [sys.executable, "-I", "-c", SUPERVISOR, parent, str(tmp_path / "parent.json"), *command]
    with subprocess.Popen(["/bin/sleep", "90"], start_new_session=True) as unrelated:
        try:
            result = subprocess.run(
                command, env=env, capture_output=True, text=True, timeout=60,
            )
            assert unrelated.poll() is None
        finally:
            unrelated.terminate()
    assert not result.stderr
    assert not list(scratch.iterdir())
    assert list(home.iterdir()) == [sentinel] and sentinel.read_text() == database.read_text() == "untouched"
    private_values = (
        str(tmp_path), "gemini-stop-check-", socket.gethostname(), getpass.getuser(), stop_check.APP_ORIGIN, "127.0.0.1",
        *env.values(),
    )
    for private in private_values:
        assert private not in result.stdout
    data = json.loads(result.stdout)
    assert result.returncode == (0 if data["status"] == "ready" else 1)
    assert set(data) == {
        "check", "schema_version", "status", "reason", "cases", "descendants", "profile", "runtime", "isolation",
        "unobservable",
    }
    assert data["check"] == "gemini-stop" and data["schema_version"] == 2
    assert data["unobservable"] == UNOBSERVABLE
    assert data["isolation"] == ISOLATION
    digest = data["profile"]["digest"]
    assert re.fullmatch("sha256:[0-9a-f]{64}", digest)
    assert data["profile"] == stop_profile(_invocation(tmp_path, app)) == {
        "provider": "gemini-trial", "model": "gemini-4-neon-low", "transport": "LocalProcessTransport",
        "kill_grace_seconds": 5, "digest": digest,
    }
    runtime = {
        "implementation": sys.implementation.name, "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "os": sys.platform, "machine": platform.machine(), "kernel": platform.release(),
    }
    encoded = json.dumps(runtime, sort_keys=True, separators=(",", ":")).encode()
    assert data["runtime"] == {**runtime, "digest": "sha256:" + hashlib.sha256(encoded).hexdigest()}
    stop_check._validate({key: data[key] for key in ("cases", "descendants", "profile", "runtime", "isolation")})
    report = {"reaped": json.loads(reaped.read_text())}
    if driver is not None:
        report.update(json.loads(driven.read_text()))
    return data, report


PASSED = {"lifecycle": "pass", "group-stop": "pass", "replay": "pass"}
UNCONFIRMED = {"lifecycle": "pass", "group-stop": "shutdown-unknown", "replay": "shutdown-unknown"}


def _descendants(stopped: str) -> dict[str, str]:
    return {"lifecycle": "none", "group-stop": stopped, "replay": stopped}


@linux
@pytest.mark.parametrize("reaping,driver,cases,descendants", [
    ("prompt", None, PASSED, _descendants("none")),
    ("delayed", None, UNCONFIRMED, _descendants("exited-unreaped")),
    ("prompt", "live", UNCONFIRMED, _descendants("live")),
    ("prompt", "live+no-pidfd", UNCONFIRMED, _descendants("live")),
    ("prompt", "live-unobservable", UNCONFIRMED, _descendants("unobservable")),
    ("delayed", "unobservable", UNCONFIRMED, _descendants("unobservable")),
    ("prompt", "unobservable", PASSED, _descendants("none")),
])
def test_supervisor_comparison(tmp_path, reaping, driver, cases, descendants):
    data, report = _supervised(tmp_path, reaping, driver)
    assert data["cases"] == cases and data["descendants"] == descendants
    if cases == PASSED:
        assert data["status"] == "ready" and data["reason"] is None
    else:
        assert data["status"] == "refused" and data["reason"] == "shutdown-unknown"
    assert len(report["reaped"]) == 2
    if driver is not None:
        assert report["confirm_gone"] == [1, 1, 1]


@linux
def test_keeps_original_deadline(tmp_path):
    started = time.monotonic()
    data, report = _supervised(tmp_path, "delayed", "plain")
    assert time.monotonic() - started < 30
    assert data["cases"] == UNCONFIRMED and data["descendants"] == _descendants("exited-unreaped")
    assert data["profile"]["kill_grace_seconds"] == 5
    assert report["confirm_gone"] == [1, 1, 1]
    assert [entry["after_check"] for entry in report["reaped"]] == [True, True]


@linux
@pytest.mark.parametrize("driver,observed,code", [
    ("live", "live", -signal.SIGKILL), ("live-unobservable", "unobservable", 0),
])
def test_cleans_only_owned_fixtures(tmp_path, driver, observed, code):
    data, report = _supervised(tmp_path, "prompt", driver)
    assert data["descendants"] == _descendants(observed)
    assert report["decoys"] == [True, True]
    assert [entry["code"] for entry in report["reaped"]] == [code, code]


@linux
@pytest.mark.parametrize("driver,cases,descendants", [
    ("plain+no-pidfd", PASSED, _descendants("none")),
    ("live-unobservable+no-pidfd", UNCONFIRMED, _descendants("unobservable")),
])
def test_without_pidfd_stops_once_and_leaves_no_sleeper(tmp_path, driver, cases, descendants):
    for index in range(2):
        run = tmp_path / str(index)
        run.mkdir()
        data, report = _supervised(run, "prompt", driver)
        assert data["cases"] == cases and data["descendants"] == descendants
        assert report["confirm_gone"] == [1, 1, 1] and len(report["sleepers"]) == 2
        assert len(report["reaped"]) == 2


@linux
@pytest.mark.parametrize("parent", ["prompt", "delayed"])
@pytest.mark.parametrize("reaping,cases,descendants", [
    ("prompt", PASSED, _descendants("none")),
    ("delayed", UNCONFIRMED, _descendants("exited-unreaped")),
])
def test_result_ignores_parent_supervisor(tmp_path, parent, reaping, cases, descendants):
    data, report = _supervised(tmp_path, reaping, parent=parent)
    assert data["cases"] == cases and data["descendants"] == descendants
    assert len(report["reaped"]) == 2
    assert json.loads((tmp_path / "parent.json").read_text()) == []


def _naming(base: str) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if any(base.encode() in (entry / name).read_bytes() for name in ("cmdline", "environ")):
                    found.append(int(entry.name))
            except OSError:
                pass
    return found


@linux
def test_repeated_checks_leave_no_worker(tmp_path):
    runs = [("prompt", None)] * 3 + [("delayed", None), ("prompt", "live"), ("delayed", "unobservable")]
    runs += [("prompt", "live-unobservable")] * 2
    for index, (reaping, driver) in enumerate(runs):
        run = tmp_path / str(index)
        run.mkdir()
        _supervised(run, reaping, driver)
        assert _naming(str(run / "scratch")) == []


@linux
@pytest.mark.parametrize("app", [False, True])
def test_never_runs_gemini_cli(tmp_path, app):
    gemini = tmp_path / "gemini"
    gemini.write_text('#!/bin/sh\ntouch "$0.called"\n')
    gemini.chmod(0o700)
    data, _ = _supervised(tmp_path, "prompt", app=app, PATH=f"{tmp_path}:/usr/bin:/bin")
    assert data["status"] == "ready"
    assert not (tmp_path / "gemini.called").exists()


@linux
@pytest.mark.parametrize("app", [False, True])
def test_ignores_inherited_provider_settings(tmp_path, app):
    data, _ = _supervised(
        tmp_path, "prompt", app=app, GEMINI_API_KEY="private-gemini-key", GOOGLE_API_KEY="private-google-key",
        GOOGLE_APPLICATION_CREDENTIALS=str(tmp_path / "private-credentials"),
        GEMINI_CLI_HOME=str(tmp_path / "private-profile"), HTTPS_PROXY="https://private.invalid",
    )
    assert data["status"] == "ready"


def _consumers(tmp_path: Path, proof: dict, app: bool) -> tuple[str | None, tuple[str, ...]]:
    attempts = tmp_path.resolve() / f"attempts-{app}"
    runner = GeminiTrialRunner(_workspace(tmp_path.resolve(), app), LocalProcessTransport(), attempts, environ={})
    now = time.time()
    return (
        teardown_refusal(proof, runner.invocation(LANE)),
        qa_hosted_pair.teardown_refusals({"recorded_at": now - 60, "result": proof}, now=now, runner=runner, lane=LANE),
    )


@linux
def test_app_and_plain_proofs_bind_both_consumers(tmp_path):
    proofs = {}
    for app in (False, True):
        run = tmp_path / str(app)
        run.mkdir()
        proofs[app], _ = _supervised(run, "prompt", app=app)
        assert proofs[app]["status"] == "ready" and proofs[app]["profile"]["digest"] == DIGESTS[app]
    for proved in (False, True):
        for target in (False, True):
            expected = (None, ()) if proved == target else ("teardown-proof-mismatch", ("teardown-proof-mismatch",))
            assert _consumers(tmp_path, proofs[proved], target) == expected, (proved, target)


@linux
@pytest.mark.parametrize("app", [False, True])
def test_delayed_proof_authorizes_neither_consumer(tmp_path, app):
    data, _ = _supervised(tmp_path, "delayed", app=app)
    assert data["status"] == "refused" and data["profile"]["digest"] == DIGESTS[app]
    assert _consumers(tmp_path, data, app) == ("teardown-proof-refused", ("teardown-proof-refused",))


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
        "cases": dict.fromkeys(stop_check.CASES, "pass"), "descendants": dict.fromkeys(stop_check.CASES, "none"),
        "profile": stop_profile(_invocation(tmp_path)), "runtime": stop_check._runtime(),
        "isolation": stop_check._isolation(tmp_path, invocations),
    }
    monkeypatch.setattr(stop_check, "_check", lambda root, app: observed)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--run", "--json"])
    assert stop_check.main() == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and data["reason"] == "isolation-unproven"
    field = "network" if evidence == "network" else "worker_env"
    assert data["isolation"] == {**ISOLATION, field: "unproven"}


@pytest.mark.parametrize("section,key", [
    ("profile", "digest"), ("profile", "model"), ("runtime", "kernel"),
    ("isolation", "network"), ("cases", "replay"), ("cases", "extra"),
    ("descendants", "group-stop"), ("descendants", "extra"),
])
def test_rejects_unexpected_child_data(tmp_path, section, key):
    observed = {
        "cases": dict.fromkeys(stop_check.CASES, "pass"), "descendants": dict.fromkeys(stop_check.CASES, "none"),
        "profile": stop_profile(_invocation(tmp_path)), "runtime": stop_check._runtime(),
        "isolation": ISOLATION.copy(),
    }
    observed[section][key] = "private"
    with pytest.raises(ValueError):
        stop_check._validate(observed)


def _proc(root: Path, entries: dict[str, str | bytes | None], own: str | None = "match") -> Path:
    root.mkdir()
    if own is not None:
        (root / "self").symlink_to(str(os.getpid()) if own == "match" else "1")
    (root / "net").mkdir()
    for pid, stat in entries.items():
        (root / pid).mkdir()
        if stat == "unreadable":
            (root / pid / "stat").mkdir()
        elif isinstance(stat, bytes):
            (root / pid / "stat").write_bytes(stat)
        elif stat is not None:
            (root / pid / "stat").write_text(stat)
    return root


# The kernel cuts comm at 15 bytes, which can split a multibyte character.
TRUNCATED = b"12 (" + ("a" * 14 + "\u00e9").encode()[:15] + b") S 1 78 78 0"


@pytest.mark.parametrize("entries,own,expected", [
    ({}, "match", "none"),
    ({"11": "11 (sleep) Z 1 77 77 0"}, "match", "exited-unreaped"),
    ({"11": "11 (sleep) S 1 77 77 0"}, "match", "live"),
    ({"11": "11 (sleep) Z 1 77 77 0", "12": "12 (sleep) S 1 77 77 0"}, "match", "live"),
    ({"11": "11 (sleep) S 1 78 78 0", "12": "12 (sleep) X 1 77 77 0"}, "match", "exited-unreaped"),
    ({"11": None, "12": "12 (sleep) Z 1 77 77 0"}, "match", "exited-unreaped"),
    ({"11": "11 (a) Z 1 9) S 1 77 77 0"}, "match", "live"),
    ({"11": "11 (sleep) Z 1 77 77 0", "12": TRUNCATED}, "match", "exited-unreaped"),
    ({"11": "11 (sleep) S 1 77 77 0", "12": TRUNCATED}, "match", "live"),
    ({"11": b"11 (sleep) \xff 1 77 77 0"}, "match", "unobservable"),
    ({"11": "unreadable"}, "match", "unobservable"),
    ({"11": "11 (sleep) S 1 77 77 0"}, None, "unobservable"),
    ({"11": "11 (sleep) S 1 77 77 0"}, "foreign", "unobservable"),
])
def test_classifier_reads_proc_state(tmp_path, monkeypatch, entries, own, expected):
    monkeypatch.setattr(stop_check, "PROC", _proc(tmp_path / "proc", entries, own))
    assert stop_check._classify(stop_check._members(77)) == expected


@linux
def test_kills_only_owned_group_members(tmp_path):
    home = tmp_path / "home"
    with subprocess.Popen(["/bin/sleep", "60"], env={"HOME": str(home)}, start_new_session=True) as worker:
        members = stop_check._members(worker.pid)
        assert set(members) == {worker.pid}
        stop_check._kill_owned(worker.pid, tmp_path / "other", members)
        stop_check._kill_owned(worker.pid + 1, home, {worker.pid: "S"})
        assert worker.poll() is None
        stop_check._kill_owned(worker.pid, home, members)
        assert worker.wait(timeout=5) == -signal.SIGKILL
