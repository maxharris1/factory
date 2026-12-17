"""Judge a verify-factory browser event log: pass only when every error is the read-only lane's session 404 or an expected response.

Usage: python3 -B browser_errors.py --origin http://127.0.0.1:8787 [--read-only] [--expect METHOD PATH STATUS ...] [--summary] browser-events.json

Each --expect names one error response the journey causes on purpose, such as `--expect POST /api/act 409`.
That response must appear exactly once in the log, and one matching console echo is allowed with it.

The log is a JSON list of events collected before the first navigation:
  {"kind": "response", "method", "url", "status"}   every response with status >= 400
  {"kind": "console", "type", "text", "url"}        every console error, url from the message location
  {"kind": "pageerror", "text"}                     every uncaught page error

Prints {"pass", "allowed", "unexpected", "missing"} by default and exits 0 on pass, 1 on fail.
"""

from __future__ import annotations

import argparse
import json
import sys
from http import HTTPStatus
from pathlib import Path


def echo_text(status: int) -> str:
    return f"Failed to load resource: the server responded with a status of {status} ({HTTPStatus(status).phrase})"


ECHO_TEXT = echo_text(404)


def classify(events: list[dict], origin: str, read_only: bool, expect: list[tuple[str, str, int]] = ()) -> dict:
    session = origin.rstrip("/") + "/api/session"

    def allowed_response(event: dict) -> bool:
        return (read_only and event.get("kind") == "response" and event.get("method") == "GET"
                and event.get("url") == session and event.get("status") == 404)

    def echo(event: dict) -> bool:
        return (read_only and event.get("kind") == "console" and event.get("type") == "error"
                and event.get("url") == session and event.get("text") == ECHO_TEXT)

    def is_error(event: dict) -> bool:
        kind = event.get("kind")
        if kind == "response":
            return not isinstance(event.get("status"), int) or event["status"] >= 400
        if kind == "console":
            return event.get("type") == "error"
        return True

    def response_of(want: dict) -> dict:
        return {"kind": "response", "method": want["method"], "url": want["url"], "status": want["status"]}

    def echo_of(want: dict) -> dict:
        return {"kind": "console", "type": "error", "text": echo_text(want["status"]), "url": want["url"]}

    def take(pool: list[dict], event: dict, shape) -> dict | None:
        for want in pool:
            if all(event.get(key) == value for key, value in shape(want).items()):
                pool.remove(want)
                return want
        return None

    expected = [{"method": method, "url": origin.rstrip("/") + path, "status": status} for method, path, status in expect]
    missing = list(expected)
    echoes = [want for want in (take(missing, event, response_of) for event in events) if want]
    pending = list(expected)
    unpaired = sum(map(allowed_response, events))
    allowed, unexpected = [], []
    for event in filter(is_error, events):
        if take(pending, event, response_of) or take(echoes, event, echo_of) or allowed_response(event):
            allowed.append(event)
        elif echo(event) and unpaired:
            unpaired -= 1
            allowed.append(event)
        else:
            unexpected.append(event)
    return {"pass": not unexpected and not missing, "allowed": allowed, "unexpected": unexpected, "missing": missing}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--origin", required=True)
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--summary", action="store_true", help="Print only the verdict and event counts for evidence")
    parser.add_argument("--expect", nargs=3, action="append", default=[], metavar=("METHOD", "PATH", "STATUS"))
    parser.add_argument("events", type=Path)
    args = parser.parse_args(argv)
    report = classify(json.loads(args.events.read_text(encoding="utf-8")), args.origin, args.read_only,
                      [(method, path, int(status)) for method, path, status in args.expect])
    if args.summary:
        verdict = "succeeded" if report["pass"] else "failed"
        print(
            f"browser check {verdict}: allowed {len(report['allowed'])}, "
            f"unexpected {len(report['unexpected'])}, missing {len(report['missing'])}"
        )
    else:
        print(json.dumps(report, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
