"""orch eval-report, log-message, linear-webhook, usage and accounts handlers."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from lib.eval_report import (
    EvalError,
    append_message,
    build_metrics,
    build_report,
    render,
    render_json,
    render_metrics,
    render_metrics_json,
    render_qa,
)
from lib.commands.common import DB_ENV, _Parser


def _eval_report(argv: list[str]) -> int:
    parser = _Parser(prog="orch eval-report", add_help=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path)
    source.add_argument("--db", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--baseline-since")
    parser.add_argument("--baseline-until")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.db is not None:
        if (args.baseline_since is not None or args.baseline_until is not None) and args.baseline is None:
            parser.error("--baseline-since/--baseline-until need --baseline")
        try:
            current = build_metrics(args.db, since=args.since, until=args.until)
            baseline = None
            if args.baseline is not None:
                if args.baseline_since is not None or args.baseline_until is not None:
                    b_since, b_until = args.baseline_since, args.baseline_until
                else:
                    b_since, b_until = args.since, args.until
                baseline = build_metrics(args.baseline, since=b_since, until=b_until)
        except EvalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            print(render_metrics_json(current, baseline), end="")
        else:
            print(render_metrics(current, baseline), end="")
            print(render_qa(current), end="")
        return 0
    if args.baseline is not None or args.baseline_since is not None or args.baseline_until is not None:
        parser.error("--baseline needs --db")
    try:
        built = build_report(args.input, since=args.since, until=args.until)
    except EvalError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for warning in built.warnings:
        print(warning, file=sys.stderr)
    print((render_json if args.json else render)(built.report), end="")
    return 0


def _log_message(argv: list[str]) -> int:
    parser = _Parser(prog="orch log-message", add_help=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr")
    parser.add_argument("--from", dest="sender", required=True)
    parser.add_argument("--to", dest="recipient", required=True)
    parser.add_argument("--kind", default="handoff")
    parser.add_argument("--log", type=Path)
    args = parser.parse_args(argv)
    log = args.log
    if log is None:
        database = os.environ.get(DB_ENV)
        if not database:
            parser.error(f"pass --log or set {DB_ENV}")
        log = Path(database).with_name("dispatcher.log")
    try:
        append_message(
            log,
            repo=args.repo,
            pr=args.pr,
            sender=args.sender,
            recipient=args.recipient,
            kind=args.kind,
            at=datetime.now(timezone.utc),
        )
    except EvalError as exc:
        print(f"orch log-message: {exc}", file=sys.stderr)
        return 2
    return 0
