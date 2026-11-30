"""orch eval-report, log-message, linear-webhook, usage and accounts handlers."""

from __future__ import annotations

import os
import signal
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from lib import health, linear_webhook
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
from lib.orch_yml import parse_bind
from lib.wait import WaitError
from lib.commands.common import DB_ENV, _Parser, _db_path, _exit_on_term, _runtime_config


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


def _linear_webhook(argv: list[str]) -> int:
    parser = _Parser(prog="orch linear-webhook", add_help=True)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    serve = commands.add_parser("serve")
    serve.add_argument("--db", type=Path)
    serve.add_argument("--orch", type=Path)
    serve.add_argument("--bind")
    args = parser.parse_args(argv)
    try:
        config = _runtime_config(args.orch)
    except ValueError as exc:
        print(f"orch linear-webhook: {exc}", file=sys.stderr)
        return 1
    webhook = config.linear_webhook
    if webhook is None:
        print(
            "orch linear-webhook: linear_webhook is not configured in orch.yml",
            file=sys.stderr,
        )
        return 2
    bind = parse_bind(args.bind) if args.bind is not None else (
        webhook.host,
        webhook.port,
    )
    if bind is None:
        print("orch linear-webhook: --bind must be host:port", file=sys.stderr)
        return 2
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(line_buffering=True)
    try:
        path = _db_path(args.db)
        if not path.is_file():
            raise ValueError(
                f"dispatcher database {path} does not exist; run orch init-db first"
            )
        app = linear_webhook.WebhookApp(
            secret=linear_webhook.read_secret(webhook.secret_file),
            project_ids=frozenset(
                project_id
                for project in config.projects
                for project_id in project.linear_project_ids
            ),
            db_path=path,
            path=webhook.path,
            log=linear_webhook.utc_log,
        )
        server = linear_webhook.make_server(app, *bind)
    except (
        linear_webhook.WebhookSecretError,
        WaitError,
        OSError,
        sqlite3.Error,
        ValueError,
    ) as exc:
        print(f"orch linear-webhook: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    host, port = server.server_address[:2]
    shown = f"[{host}]" if ":" in str(host) else str(host)
    linear_webhook.utc_log(f"linear-webhook: listening on {shown}:{port}{webhook.path}")
    signal.signal(signal.SIGTERM, _exit_on_term)
    try:
        # Heartbeat (#92), and the tunnel probe when public_url is set.
        with health.listener_beats(path, webhook.public_url):
            server.serve_forever()
    except KeyboardInterrupt:
        return 130
    finally:
        server.server_close()
    return 0
