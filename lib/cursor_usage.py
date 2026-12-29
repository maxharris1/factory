"""A Cursor account's weekly usage, read on the account's own device.

The login token stays in this process: it never goes into argv or the
environment, the request skips every proxy, and a redirect is refused, not
followed, so the header reaches that one URL only.

Of the CLI's or the endpoint's reply only finite numbers are kept, as
`{"weekly": {"used": <0..1>, "resetsAt": <epoch seconds>}, "via": "cli" | "unofficial"}`;
`resetsAt` is left out when the reply has no billing cycle end. Any other
outcome is `{"weekly": None, "why": <word>}`, the word one of WHY. No reply
text, header or error message is kept.

`run` prints one JSON line and returns 0 on every outcome: an internal
error, an oversized reply, the deadline, SIGTERM, SIGHUP or SIGINT included.
The launcher starts it with those three signals blocked: the reader unblocks
them once its handler is in place, so a signal sent from launch on is held
until then, not lost. A reader launched with them unblocked has no such cover
before its first statement runs, and a signal there ends it with the signal's
default action.

The file is stdlib only and has no repo imports: it runs as
`python3 -I -S -c <source>`, and `main` takes its URL from ENDPOINT alone.
"""

if __name__ == "__main__":
    import _signal
    import posix

    def _failed_before_run(signum: int, frame: object) -> None:
        posix.write(1, b'{"weekly": null, "why": "failed"}\n')
        posix._exit(0)

    for _signum in (_signal.SIGTERM, _signal.SIGHUP, _signal.SIGINT):
        _signal.signal(_signum, _failed_before_run)
    _signal.pthread_sigmask(_signal.SIG_UNBLOCK, (_signal.SIGTERM, _signal.SIGHUP, _signal.SIGINT))

import json
import math
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ENDPOINT = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
DEADLINE_SECONDS = 20.0
TICK_SECONDS = 0.25
TIMEOUT_SECONDS = 5.0
MAX_BYTES = 256 * 1024
WHY = ("no login", "refused", "timed out", "too much output", "unexpected reply", "no number", "failed")
TOKEN_KEYS = ("accessToken", "access_token")
SIGNALS = (signal.SIGALRM, signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
TIMEOUTS = (TimeoutError, socket.timeout)


class _Stopped(BaseException):
    pass


def _handle_signals(handler: object) -> None:
    for signum in SIGNALS:
        signal.signal(signum, handler)


def _drop(signum: int, frame: object) -> None:
    pass


def _stop(signum: int, frame: object) -> None:
    # Not SIG_IGN: CPython prints to stderr when a signal it already noted has become ignored.
    _handle_signals(_drop)
    raise _Stopped(signum)


def _no(why: str) -> dict:
    return {"weekly": None, "why": WHY[WHY.index(why)]}


def _finite(value: object, text: bool = False) -> "float | None":
    if isinstance(value, bool) or not isinstance(value, (int, float, str) if text else (int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _weekly(reply: object) -> "dict | None":
    if not isinstance(reply, dict):
        return None
    plan = reply.get("planUsage") if isinstance(reply.get("planUsage"), dict) else {}
    used = _finite(plan.get("totalPercentUsed"))
    if used is not None:
        used /= 100
    else:
        spend, limit = _finite(plan.get("totalSpend")), _finite(plan.get("limit"))
        used = spend / limit if spend is not None and limit is not None and limit > 0 else None
    if used is None:
        return None
    weekly = {"used": min(max(used, 0.0), 1.0)}
    end = _finite(reply.get("billingCycleEnd"), text=True)
    if end is not None:
        weekly["resetsAt"] = end / 1000
    return weekly


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _cursor_agent(*args: str) -> bytes:
    child = subprocess.Popen(["cursor-agent", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    timer = threading.Timer(TIMEOUT_SECONDS, _kill_group, (child.pid,))
    timer.start()
    try:
        out = child.stdout.read(MAX_BYTES + 1)
        if len(out) <= MAX_BYTES:
            child.wait()
    finally:
        timer.cancel()
        _kill_group(child.pid)
        child.wait()
        child.stdout.close()
    if len(out) > MAX_BYTES or child.returncode:
        raise subprocess.SubprocessError
    return out


def _cli() -> "dict | None":
    try:
        lines = _cursor_agent("--help").decode(errors="replace").splitlines()
        if not any(line.split()[:1] == ["usage"] for line in lines):
            return None
        return _weekly(json.loads(_cursor_agent("usage", "--output-format", "json")))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return None


def _token() -> "str | None":
    home = os.environ.get("HOME", "")
    folders = [os.path.join(home, ".config", "cursor"), os.path.join(home, ".cursor")]
    if os.environ.get("XDG_CONFIG_HOME"):
        folders.insert(0, os.path.join(os.environ["XDG_CONFIG_HOME"], "cursor"))
    for folder in folders:
        path = os.path.join(folder, "auth.json")
        if os.path.isfile(path):
            with open(path, "rb") as file:
                data = file.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError
            auth = json.loads(data)
            auth = auth if isinstance(auth, dict) else {}
            return next((auth[key] for key in TOKEN_KEYS if isinstance(auth.get(key), str) and auth[key]), None)
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object) -> None:
        return None


def _endpoint(token: str, url: str) -> dict:
    request = urllib.request.Request(url, data=b"{}", method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        error.close()
        return _no("refused" if 300 <= error.code < 400 else "failed")
    except TIMEOUTS:
        return _no("timed out")
    except urllib.error.URLError as error:
        return _no("timed out" if isinstance(error.reason, TIMEOUTS) else "failed")
    if len(body) > MAX_BYTES:
        return _no("too much output")
    try:
        reply = json.loads(body)
    except (ValueError, RecursionError):
        return _no("unexpected reply")
    weekly = _weekly(reply)
    return {"weekly": weekly} if weekly else _no("no number")


def read_usage(url: str) -> dict:
    weekly = _cli()
    if weekly:
        return {"weekly": weekly, "via": "cli"}
    token = _token()
    if token is None:
        return _no("no login")
    outcome = _endpoint(token, url)
    return {**outcome, "via": "unofficial"} if outcome["weekly"] else outcome


def run(url: str) -> int:
    deadline = time.monotonic() + DEADLINE_SECONDS

    def tick(signum: int, frame: object) -> None:
        if time.monotonic() >= deadline:
            _stop(signum, frame)

    try:
        try:
            _handle_signals(_stop)
            signal.signal(signal.SIGALRM, tick)
            # CPython can note a signal just before a system call blocks, and the call then waits
            # its full time before the handler runs. Each tick interrupts the call.
            signal.setitimer(signal.ITIMER_REAL, TICK_SECONDS, TICK_SECONDS)
            outcome = read_usage(url)
        finally:
            _handle_signals(_drop)
    except _Stopped as stopped:
        outcome = _no("timed out" if stopped.args[0] == signal.SIGALRM else "failed")
    except BaseException:
        outcome = _no("failed")
    signal.setitimer(signal.ITIMER_REAL, 0)
    _handle_signals(signal.SIG_IGN)
    sys.stdout.write(json.dumps(outcome, allow_nan=False) + "\n")
    return 0


def main() -> int:
    return run(ENDPOINT)


if __name__ == "__main__":
    sys.exit(main())
