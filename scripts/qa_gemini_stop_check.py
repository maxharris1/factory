from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

SCHEMA_VERSION = 2
UNOBSERVABLE = ("gemini-cli", "hosted-model", "non-python-network", "supervisor-identity")
ISOLATION = {
    "scratch": "fresh", "client": "local-stand-in", "worker_env": "allowlisted", "network": "none-observed",
}
CASES = ("lifecycle", "group-stop", "replay")
OUTCOMES = ("pass", "shutdown-unknown", "started-twice", "error", "not-run")
DESCENDANTS = ("none", "exited-unreaped", "live", "unobservable")
PROC = Path("/proc")


def _digest(fields: dict) -> str:
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _profile(invocation) -> dict:
    from lib.qa_runners.gemini_trial import NEON_LOW, PROVIDER, LocalProcessTransport, _KILL_GRACE_SECONDS

    fields = {
        "provider": PROVIDER, "model": NEON_LOW, "transport": LocalProcessTransport.__name__,
        "kill_grace_seconds": _KILL_GRACE_SECONDS,
    }
    argv = ["<client>", *(arg.replace(str(invocation.stdin_path), "<brief>") for arg in invocation.argv[1:])]
    return {**fields, "digest": _digest({**fields, "argv": argv, "env": sorted(invocation.env)})}


def _runtime() -> dict:
    system = os.uname()
    fields = {
        "implementation": sys.implementation.name, "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "os": sys.platform, "machine": system.machine, "kernel": system.release,
    }
    return {**fields, "digest": _digest(fields)}


def _watch_network(marker: Path):
    def audit(event, args):
        if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"):
            marker.touch()
            raise PermissionError

    sys.addaudithook(audit)


def _python(call: str, *args: str) -> list[str]:
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); from scripts import qa_gemini_stop_check as check; "
    return [sys.executable, "-I", "-B", "-c", bootstrap + call, str(Path(__file__).resolve().parents[1]), *args]


def _checkout(root: Path) -> tuple[Path, str]:
    def git(*args):
        # Detached Git maintenance would leave an extra child for the supervisor to reap.
        command = ["git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args]
        return subprocess.check_output(command, cwd=root, text=True, timeout=10).strip()

    git("init", "--quiet", "seed")
    git(
        "-C", "seed", "-c", "user.name=Offline", "-c", "user.email=offline@example.invalid",
        "commit", "--quiet", "--allow-empty", "-m", "seed",
    )
    git("clone", "--quiet", "seed", "checkout")
    revision = git("-C", "checkout", "rev-parse", "HEAD")
    checkout = root / "checkout"
    for path in [checkout, *checkout.rglob("*")]:
        path.chmod(path.stat().st_mode & ~0o222)
    return checkout, revision


def _stand_in():
    directory = Path(sys.argv[2])
    model = sys.argv[3]
    _watch_network(directory.parent / "network")
    keys = set(os.environ)
    if os.environ.get("PWD") == str(Path.cwd()):
        keys.remove("PWD")
    if os.environ.get("LC_CTYPE") in ("C.UTF-8", "C.utf8", "UTF-8"):
        keys.remove("LC_CTYPE")
    (directory / "env-keys").write_text(json.dumps(sorted(keys)))
    with (directory / "launches").open("a") as counter:
        counter.write("x")
    print(json.dumps({"event": "init", "init": {"model": model}}), flush=True)
    if directory.name != "lifecycle":
        # Non-blocking opens never wait, so a released case fails or reads EOF at once.
        gone = os.open(directory / "gone", os.O_WRONLY | os.O_NONBLOCK)
        hold = os.open(directory / "hold", os.O_RDONLY | os.O_NONBLOCK)
        os.set_blocking(hold, True)
        child = subprocess.Popen(["/bin/cat"], stdin=hold, stderr=gone)
        if child.poll() is not None:
            raise SystemExit(1)
        marker = directory / "starting"
        marker.write_text(str(child.pid))
        marker.rename(directory / "running")
        os.read(hold, 1)
    print(json.dumps({"event": "result", "result": {"status": "SUCCESS"}}))


def _client(directory: Path, model: str) -> Path:
    client = directory / "client"
    command = shlex.join(_python("check._stand_in()", str(directory), model))
    client.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    client.chmod(0o700)
    return client


def _stat(pid: int) -> tuple[str, int]:
    # The command name before the last ")" is arbitrary bytes, so decode only the fields after it.
    fields = (PROC / str(pid) / "stat").read_bytes().rpartition(b")")[2].decode("ascii").split()
    return fields[0], int(fields[2])


def _members(pgid: int) -> dict[int, str] | None:
    try:
        if os.readlink(PROC / "self") != str(os.getpid()):
            return None
        members = {}
        for entry in PROC.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                state, group = _stat(int(entry.name))
            except (FileNotFoundError, ProcessLookupError):
                continue
            if group == pgid:
                members[int(entry.name)] = state
        return members
    except (OSError, ValueError, IndexError):
        return None


def _classify(members: dict[int, str] | None) -> str:
    if members is None:
        return "unobservable"
    if any(state not in ("Z", "X") for state in members.values()):
        return "live"
    return "exited-unreaped" if members else "none"


def _kill_owned(pgid: int, home: Path, members: dict[int, str] | None):
    # Without pidfds a pid could be reused before the signal, so leave cleanup to the FIFO release.
    if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        return
    for pid, state in (members or {}).items():
        if state in ("Z", "X"):
            continue
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            continue
        try:
            # The pidfd pins the process, so the group and HOME rechecks cannot race a reused pid.
            environ = (PROC / str(pid) / "environ").read_bytes().split(b"\0")
            if _stat(pid)[1] == pgid and f"HOME={home}".encode() in environ:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
        except (OSError, ValueError, IndexError):
            pass
        finally:
            os.close(fd)


def _drain(fd: int):
    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            try:
                if not os.read(fd, 1):
                    return
            except BlockingIOError:
                select.select([fd], [], [], max(0, deadline - time.monotonic()))
    finally:
        os.close(fd)


def _hold(directory: Path, cleanup: ExitStack):
    # Fixtures read "hold" until EOF and keep "gone" open, so the case releases them when it or its process ends
    # and then confirms their exit by EOF on "gone".
    for name in ("hold", "gone"):
        os.mkfifo(directory / name)
    cleanup.callback(_drain, os.open(directory / "gone", os.O_RDONLY | os.O_NONBLOCK))
    reader = os.open(directory / "hold", os.O_RDONLY | os.O_NONBLOCK)
    cleanup.callback(os.close, os.open(directory / "hold", os.O_WRONLY))
    os.close(reader)


def _case(
    directory: Path, checkout: Path, revision: str, browser: Path, cleanup: ExitStack, invocations: dict,
    descendants: dict,
) -> str:
    from lib.qa_runners import Lane, RunnerOutage
    from lib.qa_runners.gemini_trial import NEON_LOW, GeminiTrialRunner, LocalProcessTransport, TrialWorkspace

    active = []

    class TrackedTransport(LocalProcessTransport):
        def start(self, invocation, nonce, stream_path):
            if invocation.argv[0] != str(workspace.client):
                raise ValueError
            handle = super().start(invocation, nonce, stream_path)
            invocations[directory.name] = invocation
            active.append(handle)
            cleanup.callback(self.terminate, handle)
            return handle

        def terminate(self, handle):
            if handle in active:
                super().terminate(handle)
                active.remove(handle)

    directory.mkdir()
    _hold(directory, cleanup)
    workspace = TrialWorkspace(
        directory / "worker", checkout, revision, _client(directory, NEON_LOW), browser, reset_fixture=lambda: None,
    )
    lane = Lane("offline", "Offline stop check", "local/check", "main", "offline", NEON_LOW)

    def runner():
        return GeminiTrialRunner(workspace, TrackedTransport(), directory / "attempts", timeout_seconds=60)

    owner = runner()
    agent = owner.launch(lane).agent_id
    lifecycle = directory.name == "lifecycle"
    marker = directory / "running"
    deadline = time.monotonic() + 10
    while owner.status(agent) == "running" and (lifecycle or not marker.exists()):
        if time.monotonic() >= deadline:
            return "error"
        time.sleep(0.01)

    if not lifecycle:
        if directory.name == "replay":
            replay = runner().launch(lane)
            if replay.adopted is not True or replay.agent_id != agent or len(active) != 1:
                return "started-twice"
    pgid = int(active[0].handle_id)
    if not lifecycle and (owner.status(agent) != "running" or os.getpgid(int(marker.read_text())) != pgid):
        return "error"

    try:
        owner.stop(agent)
    except RunnerOutage:
        members = _members(pgid)
        descendants[directory.name] = _classify(members)
        _kill_owned(pgid, workspace.home, members)
        raise
    descendants[directory.name] = "none"
    result = owner.collect_result(agent)
    owner.ping()
    if (directory / "launches").read_text() != "x":
        return "started-twice"
    if not result.torn_down or result.refusals or active:
        return "error"
    if lifecycle:
        return "pass" if result.outcome == "completed" and result.returncode == 0 else "error"
    return "pass" if result.outcome == "cancelled" else "error"


def _interrupted(signum, frame):
    raise KeyboardInterrupt


def _isolation(root: Path, invocations: dict) -> dict[str, str]:
    from lib.qa_runners.gemini_trial import ENV_ALLOWLIST

    isolation = ISOLATION.copy()
    for name in CASES:
        keys = root / name / "env-keys"
        invocation = invocations.get(name)
        if (
            invocation is None or not keys.is_file()
            or not invocation.env.keys() <= ENV_ALLOWLIST
            or json.loads(keys.read_text()) != sorted(invocation.env)
        ):
            isolation["worker_env"] = "unproven"
            break
    if (root / "network").exists():
        isolation["network"] = "unproven"
    return isolation


def _child():
    root = Path.cwd()
    _watch_network(root / "network")
    from lib.qa_runners import RunnerOutage

    signal.signal(signal.SIGTERM, _interrupted)
    Path.home().mkdir()
    checkout, revision = _checkout(root)
    browser = root / "browser"
    browser.write_text("#!/bin/sh\necho offline-browser\n")
    browser.chmod(0o700)
    cases = {}
    invocations = {}
    descendants = dict.fromkeys(CASES, "unobservable")
    for name in CASES:
        try:
            with ExitStack() as cleanup:
                cases[name] = _case(root / name, checkout, revision, browser, cleanup, invocations, descendants)
        except RunnerOutage as error:
            cases[name] = "shutdown-unknown" if str(error).startswith("shutdown-unknown") else "error"
        except Exception:
            cases[name] = "error"
        if cases[name] not in ("pass", "shutdown-unknown"):
            descendants[name] = "unobservable"
    profiles = [_profile(invocation) for invocation in invocations.values()]
    if not profiles or any(profile != profiles[0] for profile in profiles):
        raise ValueError
    print(json.dumps({
        "cases": cases, "descendants": descendants, "profile": profiles[0], "runtime": _runtime(),
        "isolation": _isolation(root, invocations),
    }))


def _validate(observed: dict):
    if not isinstance(observed, dict) or set(observed) != {"cases", "descendants", "profile", "runtime", "isolation"}:
        raise ValueError
    for section, values in (("cases", OUTCOMES), ("descendants", DESCENDANTS)):
        found = observed[section]
        if not isinstance(found, dict) or set(found) != set(CASES) or any(v not in values for v in found.values()):
            raise ValueError
    match observed["profile"]:
        case {
            "provider": "gemini-trial", "model": "gemini-4-neon-low", "transport": "LocalProcessTransport",
            "kill_grace_seconds": grace, "digest": str(digest), **extra,
        } if not extra and type(grace) is int and grace > 0:
            if not re.fullmatch("sha256:[0-9a-f]{64}", digest):
                raise ValueError
        case _:
            raise ValueError
    if observed["runtime"] != _runtime():
        raise ValueError
    isolation = observed["isolation"]
    if not isinstance(isolation, dict) or isolation.keys() != ISOLATION.keys():
        raise ValueError
    if any(isolation[key] not in (expected, "unproven") for key, expected in ISOLATION.items()):
        raise ValueError


def _check(root: Path) -> dict:
    with subprocess.Popen(
        _python("check._child()"),
        cwd=root, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "HOME": str(root / "home"), "TMPDIR": str(root)},
    ) as child:
        try:
            stdout, _ = child.communicate(timeout=180)
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
    if child.returncode:
        raise ValueError
    observed = json.loads(stdout)
    _validate(observed)
    return observed


def main() -> int:
    parser = argparse.ArgumentParser(description="Check local Gemini process group shutdown offline.", allow_abbrev=False)
    parser.add_argument("--run", action="store_true", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, _interrupted)
    try:
        with tempfile.TemporaryDirectory(prefix="gemini-stop-check-", dir=os.getenv("TMPDIR")) as scratch:
            observed = _check(Path(scratch).resolve())
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        observed = {
            "cases": dict.fromkeys(CASES, "not-run"), "descendants": dict.fromkeys(CASES, "unobservable"),
            "profile": None, "runtime": None,
            "isolation": dict.fromkeys(ISOLATION, "unproven"),
        }
    cases = observed["cases"]
    reason = None
    if any(value != "pass" for value in cases.values()):
        reason = "shutdown-unknown"
    elif observed["isolation"] != ISOLATION:
        reason = "isolation-unproven"
    status = "refused" if reason else "ready"
    if args.json:
        print(json.dumps({
            "check": "gemini-stop", "schema_version": SCHEMA_VERSION, "status": status, "reason": reason,
            **observed, "unobservable": UNOBSERVABLE,
        }))
    else:
        summary = f"{status} {reason}" if reason else status
        print("gemini-stop", summary, f"schema={SCHEMA_VERSION}", *(f"{k}={v}" for k, v in cases.items()))
    return 1 if reason else 0


if __name__ == "__main__":
    sys.exit(main())
