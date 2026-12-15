import argparse
import json
import math
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE_ENV = {"ORCH_DB", "ORCH_STATE_DIR", "ORCH_DASHBOARD_DIR", "ORCH_POLL_LOG", "ORCH_DB_BACKUP"}


class SetupError(Exception):
    def __init__(self, kind: str, stage: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.stage = stage
        self.exit_code = 3 if kind == "missing_seeded_run" else 2


def safe_path(path: Path) -> Path:
    path = path.expanduser().absolute()
    resolved = path.resolve()
    for live in (Path.home() / ".local/state/factory", Path("/srv/orch")):
        if path.is_relative_to(live) or resolved.is_relative_to(live.resolve()):
            raise SetupError("live_state_rejected", "guards", f"Refusing live state under {live}")
    return resolved


def loopback(url: str) -> str:
    match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/?", url)
    if not match or not 0 < int(match[2]) <= 65535:
        raise SetupError("invalid_url", "guards", "Expected an HTTP loopback origin with a port")
    return url.rstrip("/").replace("localhost", "127.0.0.1")


def lane_env(root: Path, port: str = "0") -> dict[str, str]:
    env = os.environ.copy()
    for key in LIVE_ENV | {"QA_LANE_PACK", "QA_LANE_POLL_SECONDS"}:
        env.pop(key, None)
    env.update(QA_LANE_DIR=str(root), QA_LANE_PORT=port)
    packages = safe_path(root / "pkgs")
    if packages.is_dir():
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(packages), env.get("PYTHONPATH"))))
    return env


def ready_url(process: subprocess.Popen, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    output = b""
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([process.stdout], [], [], remaining)[0]:
            break
        chunk = os.read(process.stdout.fileno(), 4096)
        if not chunk:
            raise SetupError("lane_boot_failed", "boot", "Lane exited before ready")
        output += chunk
        match = re.search(rb"(?m)^ready: (.+)\n", output)
        if match:
            return loopback(match[1].decode(errors="replace"))
    raise SetupError("lane_boot_failed", "boot", "Timed out waiting for lane readiness")


@contextmanager
def boot(root: Path, env: dict[str, str], timeout: float):
    if (root / "run").exists() or (root / "run").is_symlink():
        raise SetupError("lane_boot_failed", "boot", "Choose a fresh scratch directory or adopt the running lane")
    with subprocess.Popen(
        [sys.executable, "deploy/qa-dashboard-lane.py"], env=env, cwd=ROOT, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as process:
        try:
            yield ready_url(process, timeout)
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2)
                os.killpg(process.pid, signal.SIGKILL)


def get(url: str, path: str, timeout: float) -> bytes:
    connection = HTTPConnection(url.removeprefix("http://"), timeout=timeout)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        return response.read()
    finally:
        connection.close()


def doctor(root: Path, url: str, env: dict[str, str], timeout: float) -> None:
    db = safe_path(root / "run/orch.db")
    if not db.is_relative_to(root) or db == root or LIVE_ENV.intersection(env):
        raise SetupError("live_state_rejected", "guards", "Expected an isolated scratch database")
    if not db.is_file():
        raise SetupError("doctor_failed", "database", "Missing scratch run/orch.db")
    try:
        for step in ("/status.json", "/tickets.json", "/evals.json"):
            json.loads(get(url, step, timeout))
        config = ["--orch", "orch.yml", "--machines", "machines.yml"]
        for step, args in (
            ("status", ["--db", str(db), *config]),
            ("check-config", [*config, "--factory", "factory.md", "--allow-placeholders"]),
        ):
            subprocess.run([sys.executable, "bin/orch", step, *args], cwd=ROOT, env=env,
                           capture_output=True, check=True, timeout=timeout)
    except (OSError, HTTPException, ValueError, subprocess.SubprocessError) as exc:
        raise SetupError("doctor_failed", step, str(exc)) from exc


class Drawer(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}
        self.field = None

    def handle_starttag(self, tag, attrs):
        self.field = dict(attrs).get("id")

    def handle_endtag(self, tag):
        self.field = None

    def handle_data(self, data):
        if self.field in ("drawer-jobs", "drawer-qa-run"):
            self.fields[self.field] = data.strip()


def preflight(url: str, timeout: float) -> dict[str, str]:
    drawer = Drawer()
    try:
        drawer.feed(get(url, "/session-drawer/", timeout).decode())
        drawer.close()
    except (OSError, HTTPException, ValueError) as exc:
        raise SetupError("missing_seeded_run", "/session-drawer/", str(exc)) from exc
    live = re.search(r"(?:^|\s)live:\s*([\w-]+)(?:\s|$)", drawer.fields.get("drawer-jobs", ""))
    run = drawer.fields.get("drawer-qa-run", "")
    if not live or not re.fullmatch(r"[\w-]+", run):
        missing = "#drawer-qa-run" if live else "#drawer-jobs live job"
        raise SetupError("missing_seeded_run", "/session-drawer/", f"Missing {missing}")
    return {"live_job": live[1], "qa_run": run}


def verify(args: argparse.Namespace) -> dict:
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise SetupError("invalid_timeout", "guards", "Timeout must be positive and finite")
    scratch = safe_path(args.scratch_dir) if args.scratch_dir else None
    for path in (args.out_dir, args.screenshot, args.chrome):
        if path:
            safe_path(path)
    with ExitStack() as stack:
        if args.adopt_url is not None:
            url = loopback(args.adopt_url)
            directory = args.lane_dir or os.getenv("QA_LANE_DIR")
            if not directory:
                raise SetupError("invalid_lane", "guards", "Pass --lane-dir with --adopt-url or set QA_LANE_DIR")
            root = safe_path(Path(directory))
            env = lane_env(root, url.rsplit(":", 1)[1])
        else:
            if args.lane_dir:
                raise SetupError("invalid_lane", "guards", "--lane-dir requires --adopt-url")
            root = scratch
            if root is None:
                tmp = safe_path(Path(os.getenv("TMPDIR") or "/tmp"))
                root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="verify-dashboard-", dir=tmp)))
            env = lane_env(root)
            url = stack.enter_context(boot(root, env, args.timeout))
        doctor(root, url, env, args.timeout)
        if args.doctor_only:
            return {"ok": True, "stage": "doctor", "url": url}
        return {"ok": True, "stage": "preflight", "url": url, **preflight(url, args.timeout)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the local dashboard lane and ticket 7 fixture.")
    parser.add_argument("--scratch-dir", type=Path, help="Fresh lane directory to keep after exit")
    parser.add_argument("--adopt-url", help="HTTP loopback origin of a running scratch lane")
    parser.add_argument("--lane-dir", type=Path, help="Adopted lane root (defaults to QA_LANE_DIR)")
    parser.add_argument("--timeout", type=float, default=30, help="Seconds per setup step (default 30)")
    parser.add_argument("--doctor-only", action="store_true", help="Stop before the session drawer preflight")
    browser = parser.add_argument_group("Browser options reserved for the signed-in journey")
    browser.add_argument("--viewport", default="1440x900")
    browser.add_argument("--out-dir", type=Path)
    browser.add_argument("--screenshot", type=Path)
    browser.add_argument("--chrome", type=Path, default=os.getenv("CHROME_BIN"))
    args = parser.parse_args()
    try:
        report = verify(args)
    except SetupError as exc:
        report = dict(ok=False, error_kind=exc.kind, stage=exc.stage, message=str(exc), exit_code=exc.exit_code)
    except (OSError, RuntimeError, OverflowError) as exc:
        report = dict(ok=False, error_kind="lane_boot_failed", stage="boot", message=str(exc), exit_code=2)
    except KeyboardInterrupt:
        report = dict(ok=False, error_kind="interrupted", stage="setup", message="Setup interrupted", exit_code=130)
    print(json.dumps(report))
    return report.get("exit_code", 0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
