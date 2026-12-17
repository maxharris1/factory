from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

CASES = ("lifecycle", "group-stop", "replay")
OUTCOMES = ("pass", "shutdown-unknown", "started-twice", "error", "not-run")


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


def _client(directory: Path, model: str) -> Path:
    init = json.dumps({"event": "init", "init": {"model": model}})
    success = json.dumps({"event": "result", "result": {"status": "SUCCESS"}})
    source = directory / "client.py"
    source.write_text(f"""
import subprocess, time
from pathlib import Path

directory = Path(__file__).parent
with (directory / "launches").open("a") as counter:
    counter.write("x")
print({init!r}, flush=True)
if directory.name != "lifecycle":
    child = subprocess.Popen(["/bin/sleep", "60"])
    if child.poll() is not None:
        raise SystemExit(1)
    marker = directory / "starting"
    marker.write_text(str(child.pid))
    marker.rename(directory / "running")
    time.sleep(60)
print({success!r})
""")
    client = directory / "client"
    command = shlex.join([sys.executable, "-I", str(source)])
    client.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    client.chmod(0o700)
    return client


def _case(directory: Path, checkout: Path, revision: str, browser: Path, cleanup: ExitStack) -> str:
    from lib.qa_runners import Lane
    from lib.qa_runners.gemini_trial import NEON_LOW, GeminiTrialRunner, LocalProcessTransport, TrialWorkspace

    active = []

    class TrackedTransport(LocalProcessTransport):
        def start(self, invocation, nonce, stream_path):
            handle = super().start(invocation, nonce, stream_path)
            active.append(handle)
            cleanup.callback(self.terminate, handle)
            return handle

        def terminate(self, handle):
            if handle in active:
                super().terminate(handle)
                active.remove(handle)

    directory.mkdir()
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
        descendant = int(marker.read_text())
        if owner.status(agent) != "running" or os.getpgid(descendant) != int(active[0].handle_id):
            return "error"

    owner.stop(agent)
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


def _child():
    from lib.qa_runners import RunnerOutage

    signal.signal(signal.SIGTERM, _interrupted)
    root = Path.cwd()
    Path.home().mkdir()
    checkout, revision = _checkout(root)
    browser = root / "browser"
    browser.write_text("#!/bin/sh\necho offline-browser\n")
    browser.chmod(0o700)
    cases = {}
    for name in CASES:
        try:
            with ExitStack() as cleanup:
                cases[name] = _case(root / name, checkout, revision, browser, cleanup)
        except RunnerOutage as error:
            cases[name] = "shutdown-unknown" if str(error).startswith("shutdown-unknown") else "error"
        except Exception:
            cases[name] = "error"
    print(json.dumps(cases))


def _check(root: Path) -> dict[str, str]:
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from scripts.qa_gemini_stop_check import _child; _child()"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", bootstrap, Path(__file__).resolve().parents[1]],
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
    cases = json.loads(stdout)
    if child.returncode or not isinstance(cases, dict) or set(cases) != set(CASES):
        raise ValueError
    if any(value not in OUTCOMES for value in cases.values()):
        raise ValueError
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description="Check local Gemini process group shutdown offline.", allow_abbrev=False)
    parser.add_argument("--run", action="store_true", required=True)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, _interrupted)
    try:
        with tempfile.TemporaryDirectory(prefix="gemini-stop-check-", dir=os.getenv("TMPDIR")) as scratch:
            cases = _check(Path(scratch).resolve())
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        cases = dict.fromkeys(CASES, "not-run")
    ready = all(value == "pass" for value in cases.values())
    status = "ready" if ready else "refused"
    reason = None if ready else "shutdown-unknown"
    if args.format == "json":
        print(json.dumps({"check": "gemini-stop", "status": status, "reason": reason, "cases": cases}))
    else:
        print("gemini-stop", status, reason or "", *(f"{name}={value}" for name, value in cases.items()))
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
