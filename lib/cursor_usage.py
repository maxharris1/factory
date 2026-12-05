"""A Cursor account's weekly usage, read on the account's own device.

`read_usage(url)` first asks the CLI: when `cursor-agent --help` lists a
`usage` command, it runs `cursor-agent usage --output-format json`. Failing
that it reads the login token from the first `auth.json` among
`$XDG_CONFIG_HOME/cursor/`, `~/.config/cursor/` and `~/.cursor/`, and POSTs
`{}` to `url` with it as a bearer token. The token stays in this process: it
never goes into argv or the environment, the request skips every proxy, and a
redirect is refused, not followed, so the header reaches that one URL only.

Of either reply only finite numbers are kept, as
`{"weekly": {"used": <0..1>, "resetsAt": <epoch seconds>}, "via": "cli" | "unofficial"}`;
`resetsAt` is left out when the reply has no billing cycle end. Any other
outcome is `{"weekly": None, "why": <word>}`, the word one of WHY. No reply
text, header or error message is kept.

The file is stdlib only and has no repo imports: it runs as
`python3 -I -S -c <source>`, and `main` prints one JSON line, always, and
takes its URL from ENDPOINT alone.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import urllib.error
import urllib.request

ENDPOINT = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
TIMEOUT_SECONDS = 10.0
WHY = ("no login", "refused", "no number", "failed")
TOKEN_KEYS = ("accessToken", "access_token")


def _no(why: str) -> dict:
    return {"weekly": None, "why": WHY[WHY.index(why)]}


def _finite(value: object, text: bool = False) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str) if text else (int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _weekly(reply: object) -> dict | None:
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


def _cursor_agent(*args: str) -> bytes:
    return subprocess.run(["cursor-agent", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=TIMEOUT_SECONDS, check=True).stdout


def _cli() -> dict | None:
    try:
        lines = _cursor_agent("--help").decode(errors="replace").splitlines()
        if not any(line.split()[:1] == ["usage"] for line in lines):
            return None
        return _weekly(json.loads(_cursor_agent("usage", "--output-format", "json")))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return None


def _token() -> str | None:
    home = os.environ.get("HOME", "")
    folders = [os.path.join(home, ".config", "cursor"), os.path.join(home, ".cursor")]
    if os.environ.get("XDG_CONFIG_HOME"):
        folders.insert(0, os.path.join(os.environ["XDG_CONFIG_HOME"], "cursor"))
    for folder in folders:
        path = os.path.join(folder, "auth.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as file:
                auth = json.load(file)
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
            reply = json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        if 300 <= error.code < 400:
            return _no("refused")
        return _no("failed")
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
    try:
        outcome = read_usage(url)
    except Exception:
        outcome = _no("failed")
    sys.stdout.write(json.dumps(outcome, allow_nan=False) + "\n")
    return 0


def main() -> int:
    return run(ENDPOINT)


if __name__ == "__main__":
    sys.exit(main())
