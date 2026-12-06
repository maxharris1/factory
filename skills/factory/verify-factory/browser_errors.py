"""Judge a verify-factory browser event log: pass only when every error is the read-only lane's session 404.

Usage: python3 -B browser_errors.py --origin http://127.0.0.1:8787 [--read-only] browser-events.json

The log is a JSON list of events collected before the first navigation:
  {"kind": "response", "method", "url", "status"}   every response with status >= 400
  {"kind": "console", "type", "text", "url"}        every console error, url from the message location
  {"kind": "pageerror", "text"}                     every uncaught page error

Prints {"pass", "allowed", "unexpected"} and exits 0 on pass, 1 on fail.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ECHO_TEXT = "Failed to load resource: the server responded with a status of 404 (Not Found)"


def classify(events: list[dict], origin: str, read_only: bool) -> dict:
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

    unpaired = sum(map(allowed_response, events))
    allowed, unexpected = [], []
    for event in filter(is_error, events):
        if allowed_response(event):
            allowed.append(event)
        elif echo(event) and unpaired:
            unpaired -= 1
            allowed.append(event)
        else:
            unexpected.append(event)
    return {"pass": not unexpected, "allowed": allowed, "unexpected": unexpected}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--origin", required=True)
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("events", type=Path)
    args = parser.parse_args(argv)
    report = classify(json.loads(args.events.read_text(encoding="utf-8")), args.origin, args.read_only)
    print(json.dumps(report, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
