import argparse
import base64
import fcntl
import json
import math
import os
import re
import runpy
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.verify_run_probe import PROBE, bounded_errors, judge  # noqa: E402

PHONE = (390, 844)
LIVE_ENV = {"ORCH_DB", "ORCH_STATE_DIR", "ORCH_DASHBOARD_DIR", "ORCH_POLL_LOG", "ORCH_DB_BACKUP"}


class SetupError(Exception):
    def __init__(self, kind: str, stage: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.stage = stage
        self.exit_code = {"missing_seeded_run": 3, "journey_failed": 1}.get(kind, 2)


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
            # macOS answers EPERM for a group whose only member is the exited, unreaped lane.
            with suppress(ProcessLookupError, PermissionError):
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


def find_chrome(explicit: Path | None) -> Path:
    explicit = explicit or os.getenv("CHROME_BIN")
    browsers = Path(os.getenv("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache/ms-playwright")
    candidates = [explicit] if explicit else [
        *(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser", "chrome")),
        *sorted(browsers.glob("chromium-*/chrome-linux64/chrome"), reverse=True),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for candidate in filter(None, candidates):
        if os.access(candidate, os.X_OK) and Path(candidate).is_file():
            return Path(candidate)
    raise SetupError("chrome_missing", "browser", "No Chrome or Chromium found; pass --chrome or set CHROME_BIN")


def viewport(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"([1-9][0-9]{2,3})x([1-9][0-9]{2,3})", text)
    if not match:
        raise SetupError("invalid_viewport", "guards", "Expected a viewport like 1440x900")
    return int(match[1]), int(match[2])


class Chrome:
    """Headless Chromium over --remote-debugging-pipe: NUL-framed CDP JSON on fds 3 and 4."""

    def __init__(self, binary: Path, profile: Path, size: tuple[int, int], timeout: float):
        self.timeout = timeout
        to_chrome, self.writer = os.pipe()
        self.reader, from_chrome = os.pipe()

        def pipes():
            high = [fcntl.fcntl(fd, fcntl.F_DUPFD, 10) for fd in (to_chrome, from_chrome)]
            for target, fd in enumerate(high, 3):
                os.dup2(fd, target)

        self.process = subprocess.Popen(
            [binary, "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
             "--disable-crash-reporter", "--disable-breakpad", "--hide-scrollbars", "--remote-debugging-pipe",
             f"--user-data-dir={profile}", f"--window-size={size[0]},{size[1]}", "about:blank"],
            pass_fds=(3, 4), preexec_fn=pipes, start_new_session=True,
            # Chromium's singleton socket lives under TMPDIR and must fit a 108-byte Unix socket path.
            env={**os.environ, "TMPDIR": "/tmp"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        os.close(to_chrome)
        os.close(from_chrome)
        self.buffer = b""
        self.next_id = 0
        self.methods: dict[str, str] = {}
        self.events: list[dict] = []
        self.session = None

    def open(self, size: tuple[int, int]) -> None:
        target = self.send("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.send("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        for domain in ("Page", "Runtime", "Network", "Log"):
            self.send(f"{domain}.enable")
        self.send("Fetch.enable", patterns=[{"urlPattern": "*"}])
        self.resize(size)

    def resize(self, size: tuple[int, int]) -> None:
        self.send("Emulation.setDeviceMetricsOverride", width=size[0], height=size[1], deviceScaleFactor=1, mobile=False)

    def write(self, method: str, params: dict) -> int:
        self.next_id += 1
        message = {"id": self.next_id, "method": method, "params": params}
        if self.session:
            message["sessionId"] = self.session
        os.write(self.writer, json.dumps(message).encode() + b"\0")
        return self.next_id

    def send(self, method: str, **params) -> dict:
        wanted = self.write(method, params)
        deadline = time.monotonic() + self.timeout
        while True:
            while b"\0" not in self.buffer:
                if not select.select([self.reader], [], [], max(0, deadline - time.monotonic()))[0]:
                    raise SetupError("journey_failed", "browser", f"Chrome did not answer {method}")
                chunk = os.read(self.reader, 1 << 20)
                if not chunk:
                    raise SetupError("journey_failed", "browser", "Chrome closed its DevTools pipe")
                self.buffer += chunk
            raw, self.buffer = self.buffer.split(b"\0", 1)
            message = json.loads(raw)
            if message.get("id") == wanted:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error'].get('message')}")
                return message["result"]
            if "method" in message:
                self.observe(message["method"], message.get("params", {}))

    def observe(self, method: str, params: dict) -> None:
        if method == "Fetch.requestPaused":
            url = urlsplit(params["request"]["url"])
            if url.path.endswith("/favicon.ico"):
                self.write("Fetch.fulfillRequest", {"requestId": params["requestId"], "responseCode": 204})
            elif url.scheme in ("http", "https", "ws", "wss") and url.hostname not in ("127.0.0.1", "localhost", "::1"):
                self.events.append({"kind": "blocked", "url": params["request"]["url"]})
                self.write("Fetch.failRequest", {"requestId": params["requestId"], "errorReason": "BlockedByClient"})
            else:
                self.write("Fetch.continueRequest", {"requestId": params["requestId"]})
        elif method == "Network.requestWillBeSent":
            self.methods[params["requestId"]] = params["request"]["method"]
        elif method == "Network.responseReceived" and params["response"]["status"] >= 400:
            self.events.append({"kind": "response", "method": self.methods.get(params["requestId"], "GET"),
                                "url": params["response"]["url"], "status": params["response"]["status"]})
        elif method == "Log.entryAdded" and params["entry"]["level"] == "error":
            entry = params["entry"]
            self.events.append({"kind": "console", "type": "error", "text": entry["text"], "url": entry.get("url")})
        elif method == "Runtime.consoleAPICalled" and params["type"] == "error":
            frames = params.get("stackTrace", {}).get("callFrames") or [{}]
            text = " ".join(str(arg.get("value", arg.get("description", ""))) for arg in params["args"])
            self.events.append({"kind": "console", "type": "error", "text": text, "url": frames[0].get("url")})
        elif method == "Runtime.exceptionThrown":
            details = params["exceptionDetails"]
            self.events.append({"kind": "pageerror",
                                "text": details.get("exception", {}).get("description") or details["text"]})

    def evaluate(self, expression: str):
        result = self.send("Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"]["text"])
        return result["result"].get("value")

    def wait(self, expression: str, what: str):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            with suppress(RuntimeError):
                if value := self.evaluate(expression):
                    return value
            time.sleep(0.1)
        raise SetupError("journey_failed", what, f"Timed out waiting for {what}")

    def click(self, element: str, what: str) -> None:
        # A page that still loads can move the element after it is measured, and the press then hits its neighbour.
        spot = f"""(() => {{ const e = {element}; if (!e) return null;
            e.scrollIntoView({{block: 'center'}}); const r = e.getBoundingClientRect();
            const at = [r.x + r.width / 2, r.y + r.height / 2];
            return r.width && r.height && e.contains(document.elementFromPoint(...at)) ? at : null; }})()"""
        deadline = time.monotonic() + self.timeout
        while True:
            x, y = self.wait(spot, what)
            self.send("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
            with suppress(RuntimeError):
                if self.evaluate(spot) == [x, y]:
                    break
            if time.monotonic() > deadline:
                raise SetupError("journey_failed", what, f"{what} never stopped moving")
        for kind in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)

    def screenshot(self) -> bytes:
        self.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        return base64.b64decode(self.send("Page.captureScreenshot", format="png")["data"])

    def close(self) -> None:
        with suppress(OSError, RuntimeError, SetupError, subprocess.TimeoutExpired):
            self.timeout = 2
            self.send("Browser.close")
            self.process.wait(timeout=2)
        with suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait()
        for fd in (self.writer, self.reader):
            os.close(fd)


@contextmanager
def chrome(binary: Path, size: tuple[int, int], timeout: float):
    with tempfile.TemporaryDirectory(prefix="verify-dashboard-chrome-", ignore_cleanup_errors=True) as profile:
        browser = Chrome(binary, Path(profile), size, timeout)
        try:
            browser.open(size)
            yield browser
        finally:
            browser.close()


FAILED_QA_CELL = "qa 1 · failed"


def by_text(selector: str, text: str) -> str:
    return f"[...document.querySelectorAll({json.dumps(selector)})].find(e => e.textContent.trim() === {json.dumps(text)})"


DASHBOARD_READY = ("document.readyState === 'complete' && document.fonts.status === 'loaded'"
                   " && document.getElementById('link-text')?.textContent === 'LIVE'")
SETTLED_PROOF = """(() => {
  const row = document.querySelector('tr.qa-row.qa-sel th.qa-id');
  const head = document.querySelector('#qa-proof .qp-head .qa-h');
  const revision = document.querySelector('#qa-proof .qp-rev code');
  if (!row || !head || !revision || !document.querySelector('#qa-proof .qp-pre')) return null;
  const [proof, criterion] = head.textContent.trim().split(' · ');
  if (proof !== row.textContent.trim() || document.fonts.status !== 'loaded') return null;
  return {selected: row.textContent.trim(), proof, criterion: criterion || null, tested: revision.textContent.trim()};
})()"""


def checked_png(data: bytes, size: tuple[int, int]) -> bytes:
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR" or struct.unpack(">II", data[16:24]) != size:
        raise SetupError("journey_failed", "screenshot", f"Screenshot is not a {size[0]}x{size[1]} PNG")
    return data


def revision() -> str | None:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return result.stdout.strip() or None


def measure(browser: Chrome, size: tuple[int, int], screenshot: Path) -> dict:
    observation = browser.evaluate(PROBE)
    screenshot.write_bytes(checked_png(browser.screenshot(), size))
    return {**observation, "screenshot": str(screenshot)}


def journey(browser: Chrome, url: str, live_job: str, size: tuple[int, int], out: Path, started: float) -> dict:
    browser.send("Page.navigate", url=f"{url}/session-drawer/")
    browser.click(by_text("a", "Open the Floor"), "Open the Floor")
    browser.wait(DASHBOARD_READY, "the Floor")
    browser.click(f"document.querySelector('a.tile[href$=\"&job={live_job}\"]')", "live job tile")
    browser.click(by_text("#run-thread button", "Sign in with GitHub"), "Sign in with GitHub")
    browser.wait("document.querySelector('#run-thread')?.innerText.includes('qa-approver')"
                 " && document.querySelector('#run-composer textarea.rv-input') !== null"
                 " && document.querySelector('#run-head .sd-badge')?.textContent.trim() === 'LIVE'", "qa-approver LIVE")
    browser.send("Page.navigate", url=f"{url}/ticket.html#t=maxharris1%2Ffactory%237")
    browser.click(by_text("a.tb-pick[href*='%237&']", FAILED_QA_CELL), FAILED_QA_CELL)
    return inspect(browser, url, size, out, started)


def settle(browser: Chrome, expression: str, what: str) -> tuple[dict | None, str | None]:
    try:
        return browser.wait(expression, what), None
    except SetupError as exc:
        return None, str(exc)


def inspect(browser: Chrome, url: str, size: tuple[int, int], out: Path, started: float) -> dict:
    proof, missing = settle(browser, SETTLED_PROOF, "settled proof")
    elapsed = time.monotonic() - started
    desktop = measure(browser, size, out / "after-screenshot.png")
    browser.resize(PHONE)
    browser.wait(f"innerWidth === {PHONE[0]}", "phone viewport")
    unsettled = [missing]
    try:
        browser.click(by_text("tr.qa-row th.qa-id", "qa-2"), "qa-2 row")
        browser.wait(f"{SETTLED_PROOF}?.selected === 'qa-2'", "phone proof")
    except SetupError as exc:
        unsettled.append(str(exc))
    phone = measure(browser, PHONE, out / "qa-phone.png")
    events = out / "browser-events.json"
    events.write_text(json.dumps(browser.events, indent=2))
    judged = runpy.run_path(str(ROOT / "skills/factory/verify-factory/browser_errors.py"))["classify"](
        browser.events, url, read_only=False)
    checks = judge(desktop, phone)
    proof = proof or {}
    report = {
        "selected_scenario_id": proof.get("selected"), "proof_scenario_id": proof.get("proof"),
        "proof_criterion_id": proof.get("criterion"), "viewport": f"{size[0]}x{size[1]}", "revision": revision(),
        "tested_revision": proof.get("tested"), "screenshot": desktop["screenshot"],
        "browser_events": str(events), "time_to_first_proof_seconds": round(elapsed, 2) if proof else None,
        "layout": {"observations": [desktop, phone], "checks": checks},
        "browser_errors": bounded_errors(judged["unexpected"]),
    }
    problems = [message for message in unsettled if message]
    if failed := [name for name, check in checks.items() if check["status"] != "pass"]:
        problems.append(f"Layout checks not passed: {', '.join(failed)}")
    if not judged["pass"]:
        problems.append("Unexpected browser errors")
    if problems:
        stage = "layout" if failed else "browser errors" if not judged["pass"] else "proof"
        report.update(ok=False, error_kind="journey_failed", stage=stage, message="; ".join(problems), exit_code=1)
    return report


def verify(args: argparse.Namespace, started: float) -> dict:
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise SetupError("invalid_timeout", "guards", "Timeout must be positive and finite")
    scratch = safe_path(args.scratch_dir) if args.scratch_dir else None
    for path in (args.out_dir, args.chrome):
        if path:
            safe_path(path)
    size = viewport(args.viewport)
    root = scratch
    if args.adopt_url is not None:
        url = loopback(args.adopt_url)
        directory = args.lane_dir or os.getenv("QA_LANE_DIR")
        if not directory:
            raise SetupError("invalid_lane", "guards", "Pass --lane-dir with --adopt-url or set QA_LANE_DIR")
        root = safe_path(Path(directory))
    elif args.lane_dir:
        raise SetupError("invalid_lane", "guards", "--lane-dir requires --adopt-url")
    binary = None if args.doctor_only or args.preflight_only else find_chrome(args.chrome)
    with ExitStack() as stack:
        if args.adopt_url is not None:
            env = lane_env(root, url.rsplit(":", 1)[1])
        else:
            if root is None:
                tmp = safe_path(Path(os.getenv("TMPDIR") or "/tmp"))
                root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="verify-dashboard-", dir=tmp)))
            env = lane_env(root)
            url = stack.enter_context(boot(root, env, args.timeout))
        doctor(root, url, env, args.timeout)
        if args.doctor_only:
            return {"ok": True, "stage": "doctor", "url": url}
        fixture = preflight(url, args.timeout)
        if args.preflight_only:
            return {"ok": True, "stage": "preflight", "url": url, **fixture}
        out = args.out_dir or Path(tempfile.mkdtemp(prefix="dashboard-qa-run-", dir=os.getenv("TMPDIR") or "/tmp"))
        out.mkdir(parents=True, exist_ok=True)
        browser = stack.enter_context(chrome(binary, size, args.timeout))
        return {"ok": True, "stage": "journey", "url": url, **fixture,
                **journey(browser, url, fixture["live_job"], size, out.resolve(), started)}


def main() -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=(
        "Boot or adopt a scratch dashboard lane, pass the verify-factory doctor, sign in through the fixture and "
        "open ticket 7's failed QA run in headless Chromium, then judge its scenario order, column width and proof "
        "label at the desktop viewport and 390x844. Prints one JSON observation."))
    parser.add_argument("--scratch-dir", type=Path, help="Fresh lane directory to keep after exit")
    parser.add_argument("--adopt-url", help="HTTP loopback origin of a running scratch lane, left running after exit")
    parser.add_argument("--lane-dir", type=Path, help="Adopted lane root (defaults to QA_LANE_DIR)")
    parser.add_argument("--timeout", type=float, default=30, help="Seconds per setup step (default 30)")
    stop = parser.add_mutually_exclusive_group()
    stop.add_argument("--doctor-only", action="store_true", help="Stop before the session drawer preflight")
    stop.add_argument("--preflight-only", action="store_true", help="Stop before starting Chromium")
    browser = parser.add_argument_group("Signed-in journey")
    browser.add_argument("--viewport", default="1440x900", help="WIDTHxHEIGHT (default 1440x900)")
    browser.add_argument("--out-dir", type=Path,
                         help="Evidence directory for after-screenshot.png, qa-phone.png and browser-events.json (default: a new temp dir)")
    browser.add_argument("--chrome", type=Path,
                         help="Chrome or Chromium binary (default: CHROME_BIN, PATH, then the Playwright cache)")
    args = parser.parse_args()
    try:
        report = verify(args, started)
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
