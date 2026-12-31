"""orch eval-report, eval-corpus, log-message, linear-webhook, usage, accounts,
maint-weekly, wait-brief, security-scan and classify handlers.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import getpass
import json
import math
import os
import re
import signal
import socket
import sqlite3
import stat
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import MISSING, asdict, fields, is_dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from types import NoneType, UnionType
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

from lib import (
    account_doctor,
    account_home,
    change_classifier,
    config_home,
    config_move,
    health,
    linear_webhook,
    maint_weekly,
    max_actions,
    security_scan,
    self_deploy,
    usage_readings,
    usage_record,
    usage_refresh,
    wait_brief,
)
from lib import eval_corpus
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
from lib.config_overlay import overlay_path
from lib.dispatch.plan import (
    CompletedLinearSplit,
    claim_linear_split_decision,
    complete_linear_split_decision,
    completed_linear_split_decision,
    mark_linear_split_partial,
    parked_linear_plan,
)
from lib.dispatch.types import ForeignTicketError, TrackedTicket
from lib.factory_md import FactoryConfig, FactoryContext, min_version_fault, parse_factory_md
from lib.feeder.gates import gate_lines
from lib.feeder.template import IntakeIssue
from lib.feeder_gates import Ref, RefStatus
from lib.intake_live import (
    LINEAR_RELATIONS_PAGE,
    LINEAR_SPLIT_CHILDREN_PAGE,
    LinearIntakeClient,
    LinearWriteRefused,
    LinearWriteUnconfirmed,
)
from lib.linear_split import (
    LINEAR_ISSUE_ID_QUERY,
    LinearIssueSnapshot,
    LinearPlanSnapshot,
    LinearSplitCreateResult,
    LinearSplitDecision,
    LinearSplitPreviewResult,
    LinearSplitProposal,
    LinearSplitTarget,
    SplitDefect,
    create_linear_split_children,
    find_child_markers,
    preview_linear_split,
    render_private_preview,
)
from lib.orch_yml import Approvals, OrchConfig, Project, approvals as config_approvals, load_orch_yml, parse_bind
from lib.poll.source import LivePollSource
from lib.pr_title import read_sources
from lib.project_identity import normalize_repo
from lib.queue import BUSY_TIMEOUT_SECONDS
from lib.release_coordination import ReleasePair, ReleaseSide, preview_release, render_preview
from lib.remote import SshTransport
from lib.state_backup import BackupError
from lib.wait import WaitError
from lib.write_gate import WriteGate
from lib.commands.common import (
    DB_ENV,
    ROOT,
    _Parser,
    _db_path,
    _exit_on_term,
    _machines_config,
    _runtime_config,
)
from lib.commands.poll import _migrate_usage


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


def _finite_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid float value: {text!r}") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"must be a finite number: {text!r}")
    return value


def _eval_corpus(argv: list[str]) -> int:
    if argv[:1] == ["export"]:
        parser = _Parser(prog="orch eval-corpus export", add_help=True)
        parser.add_argument("--db", type=Path, required=True)
        parser.add_argument("--since")
        parser.add_argument("--until")
        parser.add_argument("--out", type=Path, required=True)
        parser.add_argument("--repo", type=Path)
        args = parser.parse_args(argv[1:])
        try:
            eval_corpus.export(args.db, args.out, args.since, args.until, args.repo)
        except (EvalError, eval_corpus.EvalCorpusError, OSError, sqlite3.DatabaseError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    if argv[:1] == ["cohort"]:
        parser = _Parser(prog="orch eval-corpus cohort", add_help=True)
        parser.add_argument("--db", type=Path, required=True)
        parser.add_argument("--since")
        parser.add_argument("--until")
        parser.add_argument("--cutoff")
        parser.add_argument(
            "--attempts-for", metavar="OWNER/REPO",
            help="limit the cohort to this repository and include pre-ship prompt attempts and exposure coverage",
        )
        parser.add_argument("--out", type=Path, required=True)
        args = parser.parse_args(argv[1:])
        try:
            eval_corpus.export_cohort(
                args.db, args.out, args.since, args.until, args.cutoff, attempts_for=args.attempts_for
            )
        except (EvalError, eval_corpus.EvalCorpusError, OSError, sqlite3.DatabaseError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    if argv[:1] != ["score"]:
        _Parser(prog="orch eval-corpus").error("expected subcommand: score, export or cohort")
    parser = _Parser(prog="orch eval-corpus score", add_help=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--min-recall", type=_finite_float)
    parser.add_argument("--max-fp-rate", type=_finite_float)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv[1:])
    try:
        corpus = eval_corpus.read_jsonl(args.corpus, "corpus")
        predictions = eval_corpus.read_jsonl(args.predictions, "predictions")
    except eval_corpus.EvalCorpusError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    result = eval_corpus.score(corpus, predictions)
    failures = eval_corpus.check(result, args.min_recall, args.max_fp_rate)
    if args.json:
        print(eval_corpus.render_score_json(result, args.min_recall, args.max_fp_rate, not failures), end="")
    else:
        print(eval_corpus.render_score(result), end="")
    for failure in failures:
        print(failure, file=sys.stderr)
    return 2 if failures else 0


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


def _usage_migrate(args: argparse.Namespace) -> int:
    try:
        path = _db_path(args.db)
        migrated = _migrate_usage(path)
    except (BackupError, WaitError, OSError, sqlite3.Error) as exc:
        print(f"orch usage migrate: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    if migrated:
        print(f"migrated {path}")
    else:
        print(f"{path} already migrated")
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
        listen_fd = os.environ.get("LINEAR_WEBHOOK_LISTEN_FD")
        if listen_fd:
            sock = socket.socket(fileno=os.dup(int(listen_fd)))
            server = linear_webhook.make_server(app, *bind, sock=sock)
        else:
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


def _usage(argv: list[str]) -> int:
    parser = _Parser(prog="orch usage", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    record = commands.add_parser("record", allow_abbrev=False)
    record.add_argument("--account", required=True)
    record.add_argument("--window", required=True)
    record.add_argument("--used", required=True)
    record.add_argument("--resets-at", required=True)
    record.add_argument("--observed-at")
    record.add_argument("--db", type=Path)
    record.add_argument("--machines", type=Path)
    migrate = commands.add_parser("migrate", allow_abbrev=False)
    migrate.add_argument("--db", type=Path)
    refresh = commands.add_parser("refresh", allow_abbrev=False)
    refresh.add_argument("--db", type=Path)
    refresh.add_argument("--machines", type=Path)
    refresh.add_argument("--json", action="store_true")
    args, unknown = parser.parse_known_args(argv)
    prog = f"orch usage {args.command}"
    if unknown:
        print(f"{prog}: refused: unknown arguments (not echoed)", file=sys.stderr)
        return 2
    if args.command == "migrate":
        return _usage_migrate(args)
    if args.command == "refresh":
        return _usage_refresh(args, prog)
    try:
        machines = _machines_config(args.machines, required=True)
        assert machines is not None
        reading = usage_record.parse(
            machines,
            account=args.account,
            window=args.window,
            used=args.used,
            resets_at=args.resets_at,
            observed_at=args.observed_at,
            now=time.time(),
        )
        written = usage_record.store(_db_path(args.db), reading)
    except (WaitError, ValueError) as exc:
        print(f"{prog}: refused: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"recorded {reading.account} {reading.window}" if written else "kept newer reading")
    return 0


def _usage_refresh(args: argparse.Namespace, prog: str) -> int:
    from lib import self_deploy

    now = time.time()
    try:
        path = _db_path(args.db)
        machines = _machines_config(args.machines, required=True)
        assert machines is not None
        with contextlib.closing(sqlite3.connect(path, timeout=30, isolation_level=None)) as connection:
            results = usage_refresh.run(connection, machines, SshTransport(), now, self_deploy.own_repo(ROOT))
            pairs = usage_refresh.report(results, usage_readings.stored(connection) or [], now)
    except (ValueError, WaitError) as exc:
        print(f"{prog}: refused: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError) as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([asdict(pair) for pair in pairs]))
        return 0
    for pair in pairs:
        print(_usage_line(pair))
    counts = [(sum(pair.outcome == outcome for pair in pairs), outcome) for outcome in get_args(usage_refresh.Outcome)]
    print(f"{len(pairs)} pairs: " + ", ".join(f"{count} {outcome}" for count, outcome in counts if count))
    return 0


def _usage_line(pair: usage_refresh.PairUsage) -> str:
    def percent(used: float | None) -> str:
        return "-" if used is None else f"{round(used * 100)}%"

    if pair.outcome == "read" and pair.reading_age is not None and pair.reading_age < 60:
        tail = "read now"
    else:
        parts = []
        if pair.reading_age is not None:
            parts.append(f"{health.age_text(pair.reading_age)} old ({pair.source})")
        if pair.outcome != "read":
            parts.append(f"{pair.outcome}: {pair.detail}")
        tail = "; ".join(parts)
    return (
        f"{pair.account}@{pair.device} {pair.status} 5h {percent(pair.five_hour)} 7d {percent(pair.seven_day)} {tail}"
    ).rstrip()


def _accounts(argv: list[str]) -> int:
    if argv[:1] == ["signin-broker"]:
        from lib import signin_broker

        return signin_broker.main(argv[1:])
    parser = _Parser(prog="orch accounts", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    prepare = commands.add_parser("prepare", allow_abbrev=False)
    prepare.add_argument("--device", required=True)
    prepare.add_argument("--account")
    prepare.add_argument("--machines", type=Path)
    prepare.set_defaults(run=_accounts_prepare)
    doctor = commands.add_parser("doctor", allow_abbrev=False)
    doctor.add_argument("--db", type=Path)
    doctor.add_argument("--machines", type=Path)
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(run=_accounts_doctor)
    migrate = commands.add_parser("migrate-defaults", allow_abbrev=False)
    migrate.add_argument("--machines", type=Path)
    migrate.add_argument("--apply", action="store_true")
    migrate.set_defaults(run=_accounts_migrate_defaults)
    args = parser.parse_args(argv)
    return args.run(args, f"orch accounts {args.command}")


def _accounts_migrate_defaults(args: argparse.Namespace, prog: str) -> int:
    from lib import account_migrate

    try:
        with (config_move.settings_lock(config_home.folder(ROOT)) if args.apply
              else contextlib.nullcontext()):
            machines_path = config_home.machines_yml(args.machines, root=ROOT)
            machines = _machines_config(machines_path, required=True)
            assert machines is not None
            local = overlay_path(machines_path)
            text = local.read_text(encoding="utf-8") if local.is_file() else ""
            plan = account_migrate.plan_migrate_defaults(machines, text)
            if args.apply and plan.added:
                account_migrate.write(plan, machines_path)
    except (ValueError, OSError) as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    if not plan.added:
        print("ok: no default accounts to migrate")
        return 0
    for account in plan.added:
        print(f"migrate {account.harness}-default -> {account.id} on {', '.join(sorted(account.signed_in_on))}")
    if args.apply:
        print(f"applied: wrote {len(plan.added)} account(s) to {local}")
    else:
        print(f"dry-run: pass --apply to write {local.name}")
    return 0


def _accounts_prepare(args: argparse.Namespace, prog: str) -> int:
    try:
        machines = _machines_config(args.machines, required=True)
        assert machines is not None
        changes = account_home.prepare(
            machines, args.device, getpass.getuser(), Path.home(), args.account
        )
    except ValueError as exc:
        print(f"{prog}: refused: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    for change in changes:
        print(f"{change.action} {change.path}" + (f" ({change.detail})" if change.detail else ""))
    if not changes:
        print("ok: nothing to change")
    return 1 if any(change.action == "conflict" for change in changes) else 0


def _accounts_doctor(args: argparse.Namespace, prog: str) -> int:
    from lib import self_deploy

    try:
        path = _db_path(args.db)
        machines = _machines_config(args.machines, required=True)
        assert machines is not None
        with contextlib.closing(sqlite3.connect(path, timeout=30, isolation_level=None)) as connection:
            rows = account_doctor.run(
                connection, machines, SshTransport(), time.time(), self_deploy.own_repo(ROOT)
            )
    except (ValueError, WaitError) as exc:
        print(f"{prog}: refused: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError) as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([asdict(row) for row in rows]))
        return 0
    for row in rows:
        print(f"{row.account}@{row.device} {row.status} {row.auth_method or '-'} {row.detail}".rstrip())
    return 0


def _maint_weekly(argv: list[str]) -> int:
    parser = _Parser(prog="orch maint-weekly", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser("record", allow_abbrev=False).add_argument("--db", type=Path, required=True)
    args = parser.parse_args(argv)
    prog = "orch maint-weekly record"
    try:
        run = maint_weekly.parse_run(json.loads(sys.stdin.read()))
        repo = self_deploy.own_repo()
        maint_weekly.record(args.db, run, repo, time.time())
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"{prog}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    if run.outcome == "failed" and repo is None:
        print(f"{prog}: no wake queued: this checkout's origin names no GitHub repo", file=sys.stderr)
        return 1
    return 0


def _wait_brief(argv: list[str]) -> int:
    from lib.dashboard import DashboardError
    from lib.redact import redact

    parser = _Parser(prog="orch wait-brief", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    drain = commands.add_parser("drain", allow_abbrev=False)
    drain.add_argument("--db", type=Path)
    drain.add_argument("--orch", type=Path)
    drain.add_argument("--no-local-overlay", action="store_true")
    args = parser.parse_args(argv)
    prog = "orch wait-brief drain"
    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    config, findings = load_orch_yml(orch_path, allow_placeholders=True, overlay=not args.no_local_overlay)
    errors = [item for item in findings if item.severity == "error"]
    if config is None or errors:
        for item in errors or findings:
            print(f"{prog}: {redact(item.format(str(orch_path)))}", file=sys.stderr)
        return 1
    if not wait_brief.enabled(config.wait_brief, os.environ):
        print("wait-brief disabled")
        return 0
    try:
        db = _db_path(args.db)
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    if not db.is_file():
        print(f"{prog}: no database at {redact(str(db))}", file=sys.stderr)
        return 1
    try:
        summary = wait_brief.drain(db, config.wait_brief, os.environ, orch=config)
    except (DashboardError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"{prog}: {redact(' '.join(str(exc).split()) or type(exc).__name__)}", file=sys.stderr)
        return 1
    if summary.busy:
        print("busy")
        return 0
    print(
        f"ready={summary.ready} rejected={summary.rejected} failed={summary.failed} stale={summary.stale} "
        f"interrupted={summary.interrupted} deleted={summary.deleted}"
    )
    return 0


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _reserve(fd: int, size: int) -> None:
    fallocate = getattr(os, "posix_fallocate", None)
    if fallocate is not None:
        try:
            fallocate(fd, 0, size)
            return
        except OSError as exc:
            if exc.errno not in (errno.EOPNOTSUPP, errno.EINVAL):
                raise
    os.ftruncate(fd, size)


def _read_same_file(path: Path, expected: os.stat_result) -> bytes:
    fd = os.open(path, os.O_RDONLY)
    try:
        if not os.path.samestat(os.fstat(fd), expected):
            raise OSError(errno.ESTALE, "--out changed while it was opened", str(path))
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def _write_predictions(out: Path, db: Path, records: list[dict]) -> None:
    """Rewrite --out in place so it keeps its inode, mode, owner, ACL and xattrs.

    The previous bytes are read first, so an unreadable destination fails before any byte changes. The new
    size is reserved before writing, so a full disk fails with the previous file intact. A later write
    error puts the previous bytes back; a new file is removed.
    """
    if out.exists() and out.samefile(db):
        raise ValueError("--out must differ from --db")
    data = "".join(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n" for record in records).encode()
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        created = True
    except FileExistsError:
        fd = os.open(out, os.O_WRONLY)
        created = False
    try:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode):
            _write_all(fd, data)
            return
        previous = b"" if created else _read_same_file(out, current)
        started = False
        try:
            if len(data) > current.st_size:
                _reserve(fd, len(data))
            started = True
            _write_all(fd, data)
            os.ftruncate(fd, len(data))
        except BaseException:
            with contextlib.suppress(OSError):
                if created:
                    out.unlink()
                elif not started:
                    os.ftruncate(fd, current.st_size)
                else:
                    os.lseek(fd, 0, os.SEEK_SET)
                    _write_all(fd, previous)
                    os.ftruncate(fd, len(previous))
            raise
    finally:
        os.close(fd)


def _security_scan(argv: list[str]) -> int:
    from lib.redact import redact

    parser = _Parser(prog="orch security-scan", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    drain = commands.add_parser("drain", allow_abbrev=False)
    drain.add_argument("--db", type=Path)
    drain.add_argument("--orch", type=Path)
    drain.add_argument("--no-local-overlay", action="store_true")
    predictions = commands.add_parser("predictions", allow_abbrev=False)
    predictions.add_argument("--db", type=Path, required=True)
    predictions.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    prog = f"orch security-scan {args.command}"

    def fail(exc: BaseException) -> int:
        print(f"{prog}: {redact(' '.join(str(exc).split()) or type(exc).__name__)}", file=sys.stderr)
        return 1

    if args.command == "predictions":
        try:
            uri = args.db.resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
                records = security_scan.prediction_records(connection)
            _write_predictions(args.out.resolve(), args.db.resolve(), records)
        except (sqlite3.Error, OSError, ValueError) as exc:
            return fail(exc)
        print(f"predictions={len(records)}")
        return 0
    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    try:
        config, findings = load_orch_yml(orch_path, allow_placeholders=True, overlay=not args.no_local_overlay)
    except (OSError, ValueError) as exc:
        return fail(exc)
    errors = [item for item in findings if item.severity == "error"]
    if config is None or errors:
        for item in errors or findings:
            print(f"{prog}: {redact(item.format(str(orch_path)))}", file=sys.stderr)
        return 1
    if not security_scan.enabled(config.security_scan, os.environ):
        print("security-scan disabled")
        return 0
    try:
        db = _db_path(args.db)
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    try:
        if not db.is_file():
            print(f"{prog}: no database at {redact(str(db))}", file=sys.stderr)
            return 1
        summary = security_scan.drain(db, config.security_scan, os.environ)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return fail(exc)
    if summary.busy:
        print("busy")
        return 0
    print(
        f"clean={summary.clean} findings={summary.findings} rejected={summary.rejected} skipped={summary.skipped} "
        f"failed={summary.failed} interrupted={summary.interrupted} deleted={summary.deleted}"
    )
    return 0


def _classify(argv: list[str]) -> int:
    from lib.redact import redact

    parser = _Parser(prog="orch classify", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    drain = commands.add_parser("drain", allow_abbrev=False)
    drain.add_argument("--db", type=Path)
    drain.add_argument("--orch", type=Path, default=config_home.orch_yml(root=ROOT))
    drain.add_argument("--no-local-overlay", action="store_true")
    compare = commands.add_parser("compare", allow_abbrev=False)
    compare.add_argument("--db", type=Path, required=True)
    compare.add_argument("--json", action="store_true")
    compare.add_argument("--predictions-out", type=Path)
    args = parser.parse_args(argv)
    prog = f"orch classify {args.command}"

    try:
        if args.command == "compare":
            _classify_compare(args.db, args.predictions_out, args.json)
            return 0

        config, findings = load_orch_yml(args.orch, allow_placeholders=True, overlay=not args.no_local_overlay)
        errors = [item for item in findings if item.severity == "error"]
        if config is None or errors:
            for item in errors or findings:
                print(f"{prog}: {redact(item.format(str(args.orch)))}", file=sys.stderr)
            return 1
        settings = config.change_classifier
        if not change_classifier.enabled(settings, os.environ):
            print("classify disabled")
            return 0
        db = _db_path(args.db)
        if not db.is_file():
            raise ValueError(f"no database at {db}")
        summary = change_classifier.drain(db, settings, os.environ)
    except WaitError as exc:
        print(f"{prog}: {redact(str(exc))}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError, ValueError) as exc:
        print(f"{prog}: {redact(' '.join(str(exc).split()) or type(exc).__name__)}", file=sys.stderr)
        return 1
    if summary.busy:
        print("busy")
    else:
        print(
            f"ready={summary.ready} rejected={summary.rejected} failed={summary.failed} "
            f"interrupted={summary.interrupted} deleted={summary.deleted}"
        )
    return 0


def _classify_compare(db: Path, out: Path | None, as_json: bool) -> None:
    if out is not None and out.exists() and out.samefile(db):
        raise ValueError("--predictions-out must differ from --db")
    uri = db.resolve(strict=True).as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("BEGIN")
        counts = asdict(change_classifier.compare(connection))
        records = change_classifier.prediction_records(connection) if out is not None else []
    if out is not None:
        with out.open("w", encoding="utf-8", newline="\n") as handle:
            for record in records:
                handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    if as_json:
        print(json.dumps(counts, sort_keys=True))
    else:
        print(" ".join(f"{name}={value}" for name, value in counts.items()))


def _operator_receipt(argv: list[str]) -> int:
    """Report whether one authorized action was posted, handled and picked up; read-only.

    Exit codes: 0 report, 1 unauthorized, 2 usage, 3 action not offered and no wait given.
    """
    prog = "python3 -m lib.commands.ops operator-receipt"
    parser = _Parser(prog=prog, allow_abbrev=False)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--action", required=True, choices=tuple(max_actions.ACTIONS))
    parser.add_argument("--receipt-dir", type=Path, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--audit-log", type=Path)
    parser.add_argument("--json", action="store_true")
    acted_on = parser.add_argument_group("the wait acted on (default: the ticket's current wait)")
    acted_on.add_argument("--channel", choices=get_args(max_actions.ActionChannel))
    acted_on.add_argument("--wait-state")
    acted_on.add_argument("--wait-why", choices=max_actions.WHYS)
    acted_on.add_argument("--wait-comment")
    acted_on.add_argument("--head")

    def fail(message: str, code: int) -> int:
        print(f"{prog}: {message}", file=sys.stderr)
        return code

    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    except ValueError:
        return 2
    required = [value is not None for value in (args.channel, args.wait_state, args.wait_why)]
    explicit = all(required)
    if not explicit and any((*required, args.wait_comment is not None, args.head is not None)):
        return fail("a wait needs --channel, --wait-state and --wait-why together", 2)

    binding = invalid = None
    if explicit:
        try:
            binding = max_actions.ActionBinding(
                args.repo, args.ticket, args.channel, args.head,
                args.wait_state, args.wait_why, args.wait_comment, args.action,
            )
        except ValueError as exc:
            invalid = str(exc)
    _, approver, approvals = _operator_config(config_home.orch_yml(args.orch, root=ROOT))
    if not max_actions.is_authorized_actor(args.actor, approver=approver, approvals=approvals):
        _print_receipt(
            binding, max_actions.ReceiptReport("", "unauthorized", "refuse_unauthorized"), as_json=args.json,
        )
        return 1
    if invalid is not None:
        return fail(invalid, 2)

    try:
        db = _db_path(args.db)
    except WaitError as exc:
        return fail(str(exc), 2)
    if binding is None:
        binding = _offered_binding(db, args.repo, args.ticket, args.action)
    if binding is None:
        return fail(
            "action not offered now, or the database is unreadable; "
            "pass --channel, --wait-state and --wait-why for the wait you acted on", 3,
        )
    report = max_actions.reconcile_receipt(
        binding, actor=args.actor, approver=approver, approvals=approvals, db=db,
        store=max_actions.PrivateReceiptStore(args.receipt_dir), audit_path=args.audit_log,
    )
    if report.submitted == "not_submitted":
        # The dashboard and settings worker post without receipts, so a refusal may precede a post nobody recorded.
        retry = "suppress_ambiguous" if report.decision == "allow_submit" else report.decision
        report = replace(report, submitted="unknown", decision=retry)
    _print_receipt(binding, report, as_json=args.json)
    return 0


def _file_version(path: Path) -> tuple[bytes, int, int, int] | None:
    if not path.is_file():
        return None
    info = path.stat()
    return path.read_bytes(), info.st_dev, info.st_ino, info.st_ctime_ns


def _operator_config(path: Path) -> tuple[OrchConfig | None, str | None, Approvals | None]:
    """The config, the dashboard approver and the approvals; no approver means no GitHub login is authorized."""
    files = (path, overlay_path(path))
    try:
        before = [_file_version(file) for file in files]
        config, findings = load_orch_yml(path, allow_placeholders=True, overlay=before[1] is not None)
        # The loader reads the two files in turn, so a change between reads could mix two versions' authority.
        if [_file_version(file) for file in files] != before:
            return None, None, None
    except (OSError, ValueError):
        return None, None, None
    if config is None:
        return None, None, None
    # Loading drops placeholder logins, which could turn a restricted approver list into an unrestricted one.
    placeholders = {f"accepted placeholder in {key}" for key in ("approver_logins", "trusted_logins")}
    settings = config.dashboard.settings
    if settings is None or any(finding.message in placeholders for finding in findings):
        return config, None, config_approvals(config)
    return config, settings.approver, config_approvals(config)


def _open_read_only(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


@contextlib.contextmanager
def _read_only_db(db: Path) -> Iterator[sqlite3.Connection]:
    with contextlib.closing(_open_read_only(db)) as connection:
        yield connection


def _offered_binding(
    db: Path, repo: str, ticket: str, action: max_actions.ActionName,
) -> max_actions.ActionBinding | None:
    try:
        with _read_only_db(db) as connection:
            context = max_actions.ticket_action_context(connection, repo, ticket)
        return max_actions.binding_for(context, action) if context is not None else None
    except (sqlite3.Error, OSError, ValueError):
        return None


def _print_receipt(
    binding: max_actions.ActionBinding | None, report: max_actions.ReceiptReport, *, as_json: bool,
) -> None:
    from lib.redact import redact

    def clip(value: str | None) -> str | None:
        if value is None:
            return None
        text = redact("".join(char for char in " ".join(str(value).split()) if char.isprintable()))
        return text if len(text) <= 80 else text[:77] + "..."

    job_id = report.job_id
    if job_id is None or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        job_id = clip(job_id)
    bound = None if binding is None else {"key": binding.binding_key, **asdict(binding)}
    submitted = {"state": report.submitted, "comment_id": report.comment_id, "evidence": report.evidence}
    handled = {"state": report.handled, "outcome": clip(report.outcome), "handled_at": report.handled_at}
    pickup = {
        "state": report.job_pickup, "job_id": job_id, "job_state": clip(report.job_state),
        "device": clip(report.device), "job_event": clip(report.job_event),
    }
    if as_json:
        print(json.dumps({
            "schema": "factory-operator-receipt-report/v1", "binding": bound, "submitted": submitted,
            "handled": handled, "job_pickup": pickup, "wait": report.wait, "retry": report.decision,
        }, sort_keys=True))
        return

    def line(name: str, state: str, /, **details: object) -> None:
        shown = [f"{key}={value}" for key, value in details.items() if value is not None]
        print(" ".join([f"{name}: {state}", *shown]))

    if binding is None:
        line("receipt", "unauthorized")
    else:
        line(
            "receipt", f"{binding.project}#{binding.ticket_id} {binding.action} {binding.channel}",
            wait=f"{binding.wait_state}/{binding.wait_why}", comment=binding.wait_comment_id,
            head=binding.head, key=binding.binding_key,
        )
    line("submitted", report.submitted, evidence=report.evidence, comment=report.comment_id)
    line("handled", report.handled, outcome=handled["outcome"], at=report.handled_at)
    line(
        "job pickup", report.job_pickup, job=pickup["job_id"], state=pickup["job_state"],
        device=pickup["device"], event=pickup["job_event"],
    )
    line("wait", report.wait)
    line("retry", report.decision)


_CANONICAL_KEY = {"linear": re.compile(r"[A-Z][A-Z0-9]*-[1-9][0-9]*"), "github": re.compile(r"[1-9][0-9]*")}


def _release_preview(argv: list[str]) -> int:
    """Preview both sides of one coordinated release from private fixtures; offline and read-only.

    Exit codes: 0 preview, 1 unauthorized, 2 usage or refused input, 3 preview of a pair not enabled.
    """
    parser = _Parser(prog="python3 -m lib.commands.ops release-preview", allow_abbrev=False)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--pair", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument(
        "--factory", action="append", required=True, metavar="OWNER/NAME=PATH",
        help="a side's factory.md as read at its orch.yml factory_ref; give one for each side's repo",
    )
    parser.add_argument("--orch", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    except ValueError:
        return 2
    config, approver, approvals = _operator_config(config_home.orch_yml(args.orch, root=ROOT))
    if config is None or not max_actions.is_authorized_actor(args.actor, approver=approver, approvals=approvals):
        print("release preview: unauthorized", file=sys.stderr)
        return 1
    try:
        pair, statuses = _release_fixtures(args.pair, args.receipts, config, _factory_paths(args.factory))
        text = render_preview(preview_release(pair, statuses=statuses, now=time.time()))
    except (OSError, ValueError, OverflowError, RecursionError):
        print("release preview: a pair, receipt or factory.md input is missing, unreadable or refused", file=sys.stderr)
        return 2
    print(text, end="")
    return 0 if pair.authorized else 3


def _release_fixtures(
    pair_path: Path, receipts: Path, config: OrchConfig, factory_paths: dict[str, Path],
) -> tuple[ReleasePair, dict[Ref, RefStatus]]:
    pair = _read_object(pair_path)
    if pair.pop("schema", None) != "factory-release-pair/v1":
        raise ValueError("unknown pair schema")
    listed = _decode(tuple[tuple[Ref, RefStatus], ...], pair.pop("statuses", None))
    statuses = dict(listed)
    # A Linear identifier names one ticket whichever repo its row is filed under.
    linear_rows = {(ref.key, status) for ref, status in listed if ref.tracker == "linear"}
    linear = dict(linear_rows)
    if len(statuses) != len(listed) or len(linear) != len(linear_rows):
        raise ValueError("a ticket has two statuses")
    projects = {project.repo.lower(): project for project in config.projects}
    sides = {}
    for tracker in ("linear", "github"):
        side = pair.pop(tracker, None)
        consumer = _decode(Ref, side.get("consumer") if isinstance(side, dict) else None)
        project = projects.get(consumer.repo)
        if project is None or consumer.repo not in factory_paths:
            raise ValueError("a side has no configured project or no factory.md")
        factory = _trusted_factory(factory_paths[consumer.repo], project)
        receipt = _decode(IntakeIssue, _read_object(receipts / f"{tracker}.json"))
        for key, _ in receipt.blocked_by:
            _canonical_ref(Ref("linear", consumer.repo, key))
        sides[tracker] = _decode(ReleaseSide, side, project=project, config=config, factory=factory, receipt=receipt)
    release = _decode(ReleasePair, pair, **sides)
    # Every ref either side looks up, so no side's status depends on what the other side's receipt names.
    looked_up = {release.blocker}.union(*(gate_lines(side.receipt).blocked_by for side in sides.values()))
    statuses.update({ref: linear[ref.key] for ref in looked_up if ref.key in linear})
    return release, statuses


def _factory_paths(entries: list[str]) -> dict[str, Path]:
    named = [entry.partition("=") for entry in entries]
    paths = {normalize_repo(repo): Path(path) for repo, _, path in named}
    if len(paths) != len(named):
        raise ValueError("a repo has two factory.md files")
    return paths


def _trusted_factory(path: Path, project: Project) -> FactoryConfig:
    """The project's factory.md, refused wherever the feeder would refuse the file."""
    text = path.read_text(encoding="utf-8")
    factory, _ = parse_factory_md(text, strict=False)
    if factory is None or min_version_fault(text) is not None or factory.base_branch != project.factory_ref:
        raise ValueError("factory.md is not usable for its project")
    return factory


def _canonical_ref(ref: Ref) -> Ref:
    """The spelling gate lines use, so one ticket is always one key. Raises ValueError for any other ticket key."""
    if not _CANONICAL_KEY[ref.tracker].fullmatch(ref.key):
        raise ValueError("ticket key is not canonical")
    return replace(ref, repo=normalize_repo(ref.repo))


def _read_object(path: Path) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError("duplicate key")
        return found

    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("fixture must be an object")
    return data


def _decode(kind: Any, value: Any, **trusted: object) -> Any:
    origin, args = get_origin(kind), get_args(kind)
    if is_dataclass(kind) and isinstance(value, dict):
        hints = get_type_hints(kind)
        wanted = {item.name: item for item in fields(kind) if item.name not in trusted}
        required = {
            name for name, item in wanted.items() if item.default is MISSING and item.default_factory is MISSING
        }
        if required <= value.keys() <= wanted.keys():
            decoded = kind(**trusted, **{name: _decode(hints[name], item) for name, item in value.items()})
            return _canonical_ref(decoded) if kind is Ref else decoded
    elif origin in (Union, UnionType):
        if value is None and NoneType in args:
            return None
        (arm,) = (arm for arm in args if arm is not NoneType)
        return _decode(arm, value)
    elif origin is Literal:
        if value in args:
            return value
    elif origin is tuple and isinstance(value, list):
        kinds = args[:1] * len(value) if args[1:] == (...,) else args
        return tuple(_decode(item_kind, item) for item_kind, item in zip(kinds, value, strict=True))
    elif origin is frozenset and isinstance(value, list):
        return frozenset(_decode(args[0], item) for item in value)
    elif kind is bytes and isinstance(value, str):
        return base64.b64decode(value, validate=True)
    elif kind is float and type(value) in (int, float) and math.isfinite(value):
        return float(value)
    elif kind in (str, int, bool) and type(value) is kind:
        return value
    elif isinstance(kind, type) and issubclass(kind, Enum):
        return kind(value)
    raise ValueError("fixture value does not match its type")


def _split_authority(path: Path, actor: str, decided_by: str | None = None) -> tuple[OrchConfig, Approvals] | None:
    config, _, approvals = _operator_config(path)
    if config is None or approvals is None or not approvals.may_approve_linear(actor):
        return None
    if decided_by is not None and not approvals.may_approve_linear(decided_by):
        return None
    return config, approvals


def _linear_split(argv: list[str]) -> int:
    """Preview the split of one parked Linear plan without writing, or accept its exact previewed fingerprint.

    Exit codes: 0 proposal or accepted, 1 unauthorized, 2 usage or refused input, 3 no parked plan, 4 preview with
    defects only, 5 fingerprint mismatch, 6 not this Factory's ticket or claim refused, 7 creation stopped.
    """
    parser = _Parser(prog="python3 -m lib.commands.ops linear-split", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview", allow_abbrev=False)
    accept = commands.add_parser("accept", allow_abbrev=False)
    for command in (preview, accept):
        command.add_argument("--actor", required=True, metavar="linear:USER_ID")
        command.add_argument("--repo", required=True)
        command.add_argument("--ticket", required=True)
        command.add_argument(
            "--child-state", required=command is accept,
            help="the Linear state new children start in; the fingerprint covers it",
        )
        command.add_argument("--orch", type=Path)
        command.add_argument("--db", type=Path)
    preview.add_argument("--json", action="store_true")
    accept.add_argument("--fingerprint", required=True, help="the fingerprint the preview printed")
    accept.add_argument("--receipt-dir", type=Path, required=True, help="the 0700 private directory for split receipts")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    except ValueError:
        return 2

    def fail(message: str, code: int) -> int:
        print(f"linear-split {args.command}: {message}", file=sys.stderr)
        return code

    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    authority = _split_authority(orch_path, args.actor)
    if authority is None:
        return fail("unauthorized", 1)
    config, _ = authority
    if args.command == "accept" and not re.fullmatch(r"[0-9a-f]{64}", args.fingerprint):
        return fail("--fingerprint must be the 64-character lowercase hex value the preview printed", 2)
    try:
        repo = normalize_repo(args.repo)
        project = next((item for item in config.projects if item.repo.lower() == repo), None)
        if project is None or not project.linear_project_ids:
            return fail(f"{repo} has no Linear project in orch.yml", 2)
        db = _db_path(args.db)
        with _linear_split_reader(config, db) as (client, factory_for, gate):
            factory = factory_for(project).config
            if factory.tickets != "linear":
                return fail(f"{repo} factory.md does not take Linear tickets", 2)
            ticket = TrackedTicket(
                project.repo, args.ticket, factory, comments=(), current_head=None, ci={}, risk="high",
            )
            with _read_only_db(db) as connection:
                completed = completed_linear_split_decision(connection, ticket) if args.command == "accept" else None
                parked = parked_linear_plan(connection, ticket)
                _, linked_pr = read_sources(connection).get((repo, args.ticket), ("", None))
            if args.command == "accept" and completed is not None:
                return _replay_completed_split(
                    max_actions.LinearSplitReceiptStore(args.receipt_dir),
                    project.repo, args.ticket, completed, args.fingerprint, fail,
                )
            if parked is None:
                return fail(f"{args.ticket} has no parked Linear size plan", 3)
            # A GitHub comment id is a number and a Linear one is a UUID.
            on_github = parked.plan_comment_id.isdecimal()
            if on_github and linked_pr is None:
                return fail(f"{args.ticket} has no linked pull request to read its plan from", 2)
            plan_pr = linked_pr if on_github else None
            source, plan, target, source_reads = _linear_split_inputs(
                client, factory, project, args.ticket, parked.plan_comment_id, plan_pr, args.child_state,
            )
            result = _linear_split_result(
                source, plan, target, source_reads, client.source.linear_window_requests(),
            )
            if args.command == "accept" and _split_authority(orch_path, args.actor) is None:
                return fail("unauthorized", 1)
            if args.command == "accept" and result.proposal is not None:
                if result.proposal.fingerprint != args.fingerprint:
                    return fail("fingerprint-mismatch: the live split is not the one named; preview it again", 5)
                try:
                    gate.ticket(project.repo, args.ticket)
                except ForeignTicketError:
                    return fail("not-owned: nothing was created", 6)
                # The ownership check can fetch the linked PR body while approvers change.
                authority = _split_authority(orch_path, args.actor)
                if authority is None:
                    return fail("unauthorized", 1)
                _, approvals = authority
                store = max_actions.LinearSplitReceiptStore(args.receipt_dir)
                receipt_key = _split_receipt_key(project.repo, args.ticket, parked.plan_comment_id, args.fingerprint)
                with store.locked(receipt_key):
                    decision = _claim_split(
                        db, ticket, source.issue_id, parked.plan_comment_id, args.fingerprint, args.actor,
                    )
                    if isinstance(decision, str):
                        if decision == "not-parked":
                            with _read_only_db(db) as connection:
                                completed = completed_linear_split_decision(connection, ticket)
                            if completed is not None and completed.plan_comment_id == parked.plan_comment_id:
                                return _replay_completed_split(
                                    store, project.repo, args.ticket, completed, args.fingerprint, fail,
                                )
                        return fail(f"{decision}: nothing was created", 3 if decision == "not-parked" else 6)
                    prior_receipt = store.read(receipt_key)
                    if prior_receipt is not None and prior_receipt.decision_id != decision.decision_comment_id:
                        prior_receipt = None
                    writer = _SplitWriter(
                        client, plan_pr, project.repo, args.ticket, _requests_per_write(result.proposal, source_reads),
                        orch_path=orch_path, actor=args.actor, decided_by=decision.decided_by,
                    )
                    created = create_linear_split_children(
                        result.proposal, decision, client=writer, target=target, approvals=approvals, activate=True,
                    )
                    receipt = _verify_split_receipt(
                        writer, factory, project, args.ticket, parked.plan_comment_id, plan_pr,
                        args.child_state, args.fingerprint, decision, args.actor, result.proposal, created,
                        prior=prior_receipt,
                    )
                    shared_repo = False
                    shared_owner: str | None = None
                    if receipt.stopped is None:
                        guard_stop, shared_repo, shared_owner = _completion_guard(
                            gate, orch_path, db, client, project, args.ticket, args.actor, decision.decided_by,
                        )
                        if guard_stop is not None:
                            receipt = replace(receipt, stopped=guard_stop)
                    if receipt.stopped is None:
                        store.write(receipt)
                        outcome = _complete_split(
                            db, ticket, parked.plan_comment_id, args.fingerprint,
                            shared_repo=shared_repo, shared_owner=shared_owner,
                            decision_id=decision.decision_comment_id,
                            check_authority=lambda connection, decided_by: _completion_lock_guard(
                                connection, orch_path, project.repo, args.ticket, args.actor, decided_by,
                                decision.decided_by, shared_repo=shared_repo, shared_owner=shared_owner,
                            ),
                        )
                        if outcome == "done":
                            print(receipt.render(), end="")
                            return 0
                        if outcome in ("not-parked", "not-claimed"):
                            with _read_only_db(db) as connection:
                                completed = completed_linear_split_decision(connection, ticket)
                            if (
                                completed is not None
                                and completed.plan_comment_id == parked.plan_comment_id
                                and completed.fingerprint == args.fingerprint
                                and completed.decision_id == decision.decision_comment_id
                            ):
                                print(receipt.render(), end="")
                                return 0
                        receipt = replace(receipt, stopped=_normalize_split_stop(f"completion-refused: {outcome}"))
                        _mark_split_partial(
                            db, ticket, parked.plan_comment_id, args.fingerprint,
                            decision_id=decision.decision_comment_id,
                        )
                        store.write(receipt)
                    else:
                        _mark_split_partial(
                            db, ticket, parked.plan_comment_id, args.fingerprint,
                            decision_id=decision.decision_comment_id,
                        )
                        store.write(receipt)
                    rendered = receipt.render()
                    print(rendered, end="")
                    return fail(rendered.splitlines()[1], 7)
    except max_actions.ReceiptStoreError as exc:
        from lib.redact import redact

        return fail(redact(f"receipt-dir: {' '.join(str(exc).split())}"), 2)
    except (RuntimeError, ValueError, OSError, WaitError, sqlite3.Error) as exc:
        from lib.redact import redact

        return fail(redact(" ".join(str(exc).split())), 2)
    if args.command == "preview" and args.json:
        print(json.dumps({
            "schema": "factory-linear-split-preview/v1", "plan_comment_id": parked.plan_comment_id,
            "generation": parked.generation,
            "fingerprint": None if result.proposal is None else result.proposal.fingerprint,
            "preview": result.to_dict(),
        }, sort_keys=True))
    else:
        print(render_private_preview(result), end="")
    return 4 if result.proposal is None else 0


def _claim_split(
    db: Path, ticket: TrackedTicket, issue_id: str, plan_comment_id: str, fingerprint: str, actor: str,
) -> LinearSplitDecision | str:
    with contextlib.closing(sqlite3.connect(db, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)) as connection:
        outcome = claim_linear_split_decision(
            connection, ticket, plan_comment_id=plan_comment_id, fingerprint=fingerprint, decided_by=actor,
            decision_id=f"cli:{uuid.uuid4().hex}", now=time.time(),
        )
        if outcome not in ("claimed", "partial"):
            return outcome
        decided_by, decision_id, created_at = connection.execute(
            """
            SELECT decided_by, decision_id, created_at FROM linear_split_decisions
            WHERE repo = ? AND ticket_id = ? AND plan_comment_id = ?
            """,
            (ticket.repo.lower(), ticket.ticket_id, plan_comment_id),
        ).fetchone()
    decided_at = datetime.fromtimestamp(created_at, timezone.utc).isoformat()
    return LinearSplitDecision(issue_id, plan_comment_id, fingerprint, decided_by, decision_id, decided_at)


def _split_receipt_key(repo: str, ticket: str, plan_comment_id: str, fingerprint: str) -> str:
    return max_actions.LinearSplitReceipt(
        repo=repo, parent_ticket_id=ticket, plan_comment_id=plan_comment_id,
        fingerprint=fingerprint, decision_id="lookup", actor="lookup",
    ).receipt_key


def _normalize_split_stop(reason: str) -> str:
    cleaned = "".join(ch for ch in " ".join(reason.split()) if ch.isprintable())
    return cleaned or "stopped"


def _replay_completed_split(
    store: max_actions.LinearSplitReceiptStore,
    repo: str,
    ticket: str,
    completed: CompletedLinearSplit,
    fingerprint: str,
    fail: Callable[[str, int], int],
) -> int:
    if completed.fingerprint != fingerprint:
        return fail("competing-decision: nothing was created", 6)
    key = _split_receipt_key(repo, ticket, completed.plan_comment_id, completed.fingerprint)
    receipt = store.read(key)
    if receipt is None or receipt.stopped is not None or receipt.decision_id != completed.decision_id:
        return fail("receipt-dir: no completed receipt for this split", 2)
    print(receipt.render(), end="")
    return 0


def _mark_split_partial(
    db: Path,
    ticket: TrackedTicket,
    plan_comment_id: str,
    fingerprint: str,
    *,
    decision_id: str | None = None,
) -> bool:
    with contextlib.closing(sqlite3.connect(db, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)) as connection:
        return mark_linear_split_partial(
            connection, ticket, plan_comment_id=plan_comment_id, fingerprint=fingerprint, now=time.time(),
            decision_id=decision_id,
        )


def _complete_split(
    db: Path,
    ticket: TrackedTicket,
    plan_comment_id: str,
    fingerprint: str,
    *,
    shared_repo: bool = False,
    shared_owner: str | None = None,
    decision_id: str | None = None,
    check_authority: Callable[[sqlite3.Connection, str], Literal["unauthorized", "not-owned"] | None] | None = None,
) -> str:
    with contextlib.closing(sqlite3.connect(db, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)) as connection:
        return complete_linear_split_decision(
            connection,
            ticket,
            plan_comment_id=plan_comment_id,
            fingerprint=fingerprint,
            now=time.time(),
            shared_repo=shared_repo,
            shared_owner=shared_owner,
            decision_id=decision_id,
            check_authority=check_authority,
        )


def _completion_lock_guard(
    connection: sqlite3.Connection,
    orch_path: Path,
    project_repo: str,
    ticket_id: str,
    actor: str,
    decided_by: str,
    expected_decided_by: str,
    *,
    shared_repo: bool,
    shared_owner: str | None,
) -> Literal["unauthorized", "not-owned"] | None:
    from lib.write_gate import WriteScope, refusal as ownership_refusal

    if decided_by != expected_decided_by:
        return "unauthorized"
    authority = _split_authority(orch_path, actor, decided_by)
    if authority is None:
        return "unauthorized"
    fresh_config, _ = authority
    fresh_project = next((item for item in fresh_config.projects if item.repo.lower() == project_repo.lower()), None)
    if fresh_project is None:
        return "unauthorized"
    if fresh_project.shared_repo:
        if ownership_refusal(connection, fresh_config.factory_owner, WriteScope(project_repo, ticket_id)) is not None:
            return "not-owned"
    elif shared_repo:
        if ownership_refusal(connection, shared_owner, WriteScope(project_repo, ticket_id)) is not None:
            return "not-owned"
    return None


def _completion_guard(
    gate: WriteGate,
    orch_path: Path,
    db: Path,
    client: LinearIntakeClient,
    project: Project,
    ticket_id: str,
    actor: str,
    decided_by: str,
) -> tuple[str | None, bool, str | None]:
    try:
        gate.ticket(project.repo, ticket_id)
    except ForeignTicketError as exc:
        return _normalize_split_stop(f"not-owned: {exc}"), False, None
    authority = _split_authority(orch_path, actor, decided_by)
    if authority is None:
        return "unauthorized: authority is no longer trusted", False, None
    config, _ = authority
    fresh_project = next((item for item in config.projects if item.repo.lower() == project.repo.lower()), None)
    if fresh_project is None:
        return "unauthorized: project is no longer configured", False, None
    if fresh_project.shared_repo and (
        config.factory_owner != gate.slug or project.repo.lower() not in gate.shared
    ):
        fresh_gate = WriteGate(lambda: _open_read_only(db), config, pull_body=client.source.github.pull_body)
        try:
            fresh_gate.ticket(project.repo, ticket_id)
        except ForeignTicketError as exc:
            return _normalize_split_stop(f"not-owned: {exc}"), False, None
    return None, fresh_project.shared_repo, config.factory_owner


def _verify_split_receipt(
    writer: _SplitWriter,
    factory: FactoryConfig,
    project: Project,
    ticket_id: str,
    plan_comment_id: str,
    plan_pr: str | None,
    child_state: str,
    fingerprint: str,
    decision: LinearSplitDecision,
    actor: str,
    proposal: LinearSplitProposal,
    created: LinearSplitCreateResult,
    *,
    prior: max_actions.LinearSplitReceipt | None = None,
) -> max_actions.LinearSplitReceipt:
    writer.finish_writes()
    stopped: str | None = None
    if not created.ok:
        assert created.stopped is not None
        stopped = _normalize_split_stop(f"{created.stopped.code}: {created.stopped.message}")
    else:
        try:
            re_source, re_plan, re_target, re_reads = _linear_split_inputs(
                writer, factory, project, ticket_id, plan_comment_id, plan_pr, child_state,
            )
            repreview = _linear_split_result(
                re_source, re_plan, re_target, re_reads, writer.source.linear_window_requests(),
            )
        except (RuntimeError, ValueError, OSError, WaitError) as exc:
            stopped = _normalize_split_stop(f"repreview-failed: {exc}")
        else:
            if not repreview.ok or repreview.proposal is None:
                if repreview.defects:
                    defect = repreview.defects[0]
                    stopped = _normalize_split_stop(f"{defect.code}: {defect.message}")
                else:
                    stopped = "repreview-failed: live re-preview returned no proposal"
            elif not repreview.proposal.coverage.ok:
                stopped = "coverage-gap: live re-preview coverage failed"
            elif repreview.proposal.fingerprint != fingerprint:
                stopped = "fingerprint-mismatch: the live split changed before parent completion"

    children_by_part = {child.part_id: child for child in created.children}
    reread_blocks: dict[str, set[str]] = {}
    blocks_read_error: str | None = None
    if created.ok:
        for part_id in dict.fromkeys(edge.blocked_part_id for edge in proposal.blocker_edges):
            child = children_by_part.get(part_id)
            if child is None:
                continue
            try:
                reread_blocks[part_id] = set(writer.linear_blocks(child.linear_id))
            except (RuntimeError, ValueError, OSError, WaitError) as exc:
                if blocks_read_error is None:
                    blocks_read_error = _normalize_split_stop(f"blocks-reread-failed: {exc}")

    if prior is not None and prior.decision_id != decision.decision_comment_id:
        prior = None

    if created.children or prior is None or writer.reconcile_completed:
        children = tuple(
            max_actions.LinearSplitChildReceipt(
                child.part_id, child.identifier, child.branch, "adopted" if child.adopted else "created",
            )
            for child in created.children
        )
    else:
        children = prior.children

    current_child_keys = {child.part_id: child.issue_key for child in children}
    prior_child_keys = {} if prior is None else {child.part_id: child.issue_key for child in prior.children}

    def prior_endpoint_matches(part_id: str | None) -> bool:
        if part_id is None:
            return True
        prior_key = prior_child_keys.get(part_id)
        return prior_key is not None and current_child_keys.get(part_id) == prior_key

    prior_blockers = {} if prior is None else {(row.blocker, row.blocked): row for row in prior.blockers}
    blockers: list[max_actions.LinearSplitBlockerReceipt] = []
    missing_edges: list[str] = []
    for edge in proposal.blocker_edges:
        blocker = edge.blocker_part_id if edge.blocker_part_id is not None else edge.blocker_issue_key
        assert blocker is not None
        blocked_child = children_by_part.get(edge.blocked_part_id)
        if edge.blocker_part_id is not None:
            blocker_child = children_by_part.get(edge.blocker_part_id)
            blocker_id = None if blocker_child is None else blocker_child.linear_id
        else:
            blocker_id = writer.external_ids.get(blocker)
        if edge.blocked_part_id in reread_blocks:
            observed: set[str] | None = reread_blocks[edge.blocked_part_id]
        elif blocked_child is not None and blocked_child.linear_id in writer.observed_blocks:
            observed = writer.observed_blocks[blocked_child.linear_id]
        else:
            observed = None
        if observed is not None:
            present = blocked_child is not None and blocker_id is not None and blocker_id in observed
            if present:
                assert blocked_child is not None and blocker_id is not None
                relation_id = writer.created_relations.get((blocker_id, blocked_child.linear_id))
                if relation_id is not None:
                    row = max_actions.LinearSplitBlockerReceipt(blocker, edge.blocked_part_id, "added", (relation_id,))
                else:
                    row = max_actions.LinearSplitBlockerReceipt(blocker, edge.blocked_part_id, "present")
            else:
                row = max_actions.LinearSplitBlockerReceipt(blocker, edge.blocked_part_id, "missing")
                missing_edges.append(f"{blocker} -> {edge.blocked_part_id}")
        else:
            prior_row = prior_blockers.get((blocker, edge.blocked_part_id))
            if (
                prior_row is not None
                and prior_row.status != "missing"
                and prior_endpoint_matches(edge.blocker_part_id)
                and prior_endpoint_matches(edge.blocked_part_id)
            ):
                row = prior_row
            else:
                row = max_actions.LinearSplitBlockerReceipt(blocker, edge.blocked_part_id, "missing")
                missing_edges.append(f"{blocker} -> {edge.blocked_part_id}")
        blockers.append(row)

    if stopped is None:
        if blocks_read_error is not None:
            stopped = blocks_read_error
        elif missing_edges:
            stopped = _normalize_split_stop(f"blocker-missing: {', '.join(missing_edges)}")

    return max_actions.LinearSplitReceipt(
        repo=project.repo,
        parent_ticket_id=ticket_id,
        plan_comment_id=plan_comment_id,
        fingerprint=fingerprint,
        decision_id=decision.decision_comment_id,
        actor=actor,
        children=children,
        blockers=tuple(blockers),
        stopped=stopped,
    )


class _SplitWriter(LinearIntakeClient):
    """Creates the children of one parent, for as many Linear budget windows as that takes.

    Every write is checked as the parent's by the write gate. A read may wait for the next window; a
    write never does, and is refused unsent when a wait came after the source recheck that allowed it
    or the window has no room left."""

    def __init__(
        self, client: LinearIntakeClient, plan_pr: str | None, repo: str, ticket: str, requests_per_write: int,
        *, orch_path: Path, actor: str, decided_by: str,
    ) -> None:
        super().__init__(client.source, client.repo_for_project)
        self._orch_path = orch_path
        self._actor = actor
        self._decided_by = decided_by
        self._plan_pr = plan_pr
        self._parent = (repo, ticket)
        self._rechecked = False
        self._writing = True
        self._children_read = False
        self.reconcile_completed = False
        self._requests = 0
        self.created_relations: dict[tuple[str, str], str] = {}
        self.observed_blocks: dict[str, set[str]] = {}
        self.external_ids: dict[str, str] = {}
        # One is spare, where a window has it, for a page the source or a child gains meanwhile.
        self._recheck_and_write = min(requests_per_write + 1, client.source.linear_window_requests())

    def finish_writes(self) -> None:
        self._writing = False
        self._rechecked = False

    def _wait(self, requests: int) -> None:
        if self.source.wait_for_linear(requests):
            self._rechecked = False

    def _request(self, query: str, variables: dict[str, object]) -> dict[str, Any]:
        self._wait(1)
        self._requests += 1
        return super()._request(query, variables)

    def _mutate(
        self, name: str, query: str, variables: dict[str, object],
    ) -> dict[str, Any] | LinearWriteUnconfirmed | LinearWriteRefused:
        if not self._writing or not self._rechecked or not self.source._linear_request_available(query):
            return LinearWriteRefused(name, "the Linear budget ran out after the source was reread; accept again")
        if _split_authority(self._orch_path, self._actor, self._decided_by) is None:
            return LinearWriteRefused(name, "authority is no longer trusted")
        # ours: a blocker is a child just created or an outside issue, which no owned row names.
        with self.source.write_scope(*self._parent, ours=True):
            return super()._mutate(name, query, variables)

    def linear_split_children(self, source_issue_id: str) -> tuple[dict[str, Any], ...]:
        nodes = super().linear_split_children(source_issue_id)
        if self._writing:
            self._children_read = True
        return nodes

    def linear_team_scope(self, team_id: str) -> Any:
        if self._writing and self._children_read:
            self.reconcile_completed = True
        return super().linear_team_scope(team_id)

    def linear_blocks(self, issue_id: str) -> tuple[str, ...]:
        if self._writing and self._children_read:
            self.reconcile_completed = True
        blocks = super().linear_blocks(issue_id)
        self.observed_blocks[issue_id] = set(blocks)
        return blocks

    def linear_issue_id(self, key: str) -> Any:
        if self._writing and self._children_read:
            self.reconcile_completed = True
        issue = self._request(LINEAR_ISSUE_ID_QUERY, {"issue": key}).get("issue")
        if isinstance(issue, dict) and issue.get("identifier") == key:
            issue_id = issue.get("id")
            if isinstance(issue_id, str) and issue_id and issue_id == issue_id.strip():
                self.external_ids[key] = issue_id
        return issue

    def create_linear_blocks(
        self, blocker_id: str, blocked_id: str,
    ) -> str | LinearWriteUnconfirmed | LinearWriteRefused:
        outcome = super().create_linear_blocks(blocker_id, blocked_id)
        if isinstance(outcome, str):
            self.created_relations[(blocker_id, blocked_id)] = outcome
            self.observed_blocks.setdefault(blocked_id, set()).add(blocker_id)
        return outcome

    def linear_split_source(
        self, issue_id: str, plan_comment_id: str, *, plan_pr: str | None = None,
    ) -> tuple[LinearIssueSnapshot, LinearPlanSnapshot]:
        if self._writing:
            if self._children_read:
                self.reconcile_completed = True
            self._wait(self._recheck_and_write)
            self._rechecked = True
        return super().linear_split_source(issue_id, plan_comment_id, plan_pr=plan_pr or self._plan_pr)


@contextlib.contextmanager
def _linear_split_reader(
    config: OrchConfig, db: Path,
) -> Iterator[tuple[LinearIntakeClient, Callable[[Project], FactoryContext], WriteGate]]:
    def log(line: str) -> None:
        print(f"linear-split: {line}", file=sys.stderr, flush=True)

    repos = {project_id: project.repo for project in config.projects for project_id in project.linear_project_ids}
    with LivePollSource(config) as source:
        gate = WriteGate(lambda: _open_read_only(db), config, log, pull_body=source.github.pull_body)
        source.write_gate, source.warning_sink = gate, log
        yield LinearIntakeClient(source, repos), source.factory_context, gate


def _linear_split_inputs(
    client: LinearIntakeClient, factory: FactoryConfig, project: Project, ticket: str, plan_comment_id: str,
    plan_pr: str | None, child_state: str | None,
) -> tuple[LinearIssueSnapshot, LinearPlanSnapshot, LinearSplitTarget, int]:
    """The live source, plan and target, and how many Linear requests the source took."""
    issue = client._request(LINEAR_ISSUE_ID_QUERY, {"issue": ticket}).get("issue")
    if not isinstance(issue, dict):
        raise ValueError(f"Linear did not return issue {ticket}")
    before = client._requests if isinstance(client, _SplitWriter) else client.source._linear_requests
    source, plan = client.linear_split_source(str(issue.get("id")), plan_comment_id, plan_pr=plan_pr)
    after = client._requests if isinstance(client, _SplitWriter) else client.source._linear_requests
    source_reads = after - before
    if source.identifier != ticket:
        raise ValueError(f"Linear returned {source.identifier}, not {ticket}")
    child_state_type = None
    if child_state is not None:
        _, child_state_type = client.linear_team_scope(source.team_id).state(child_state)
    return source, plan, LinearSplitTarget(factory, project, child_state, child_state_type), source_reads


def _requests_per_write(proposal: LinearSplitProposal, source_reads: int) -> int:
    """The most Linear requests one write needs in a single budget window: the source recheck, the reads after it
    and the write. A child write reads the team and the children, a relation write the blockers its child has."""
    def pages(items: int, size: int) -> int:
        return max(1, math.ceil(items / size))

    blockers = Counter(edge.blocked_part_id for edge in proposal.blocker_edges)
    child_reads = 1 + pages(len(proposal.children) - 1, LINEAR_SPLIT_CHILDREN_PAGE)
    blocker_reads = pages(max(blockers.values(), default=0) - 1, LINEAR_RELATIONS_PAGE)
    return source_reads + max(child_reads, blocker_reads) + 1


def _linear_split_result(
    source: LinearIssueSnapshot, plan: LinearPlanSnapshot, target: LinearSplitTarget, source_reads: int,
    window_requests: int,
) -> LinearSplitPreviewResult:
    result = preview_linear_split(source, plan, target)
    if result.proposal is not None:
        needed = _requests_per_write(result.proposal, source_reads)
        if needed > window_requests:
            result = replace(result, ok=False, proposal=None, defects=(SplitDefect(
                "split-exceeds-linear-budget",
                f"one write needs {needed} Linear requests with its source recheck, and a budget window allows "
                f"{window_requests}; remove relations from {source.identifier}",
                field="blocked_by",
            ),))
    if not any(find_child_markers(source.description)):
        return result
    nested = SplitDefect(
        "nested-split-unsupported",
        f"{source.identifier} is itself a split child, and its depth cannot be checked against the limit here",
        field="description",
    )
    return replace(result, ok=False, proposal=None, defects=(*result.defects, nested))


operator_receipt_command = _operator_receipt
release_preview_command = _release_preview
linear_split_command = _linear_split
_MODULE_COMMANDS = {
    "operator-receipt": operator_receipt_command, "release-preview": release_preview_command,
    "linear-split": linear_split_command,
}


if __name__ == "__main__":
    command = _MODULE_COMMANDS.get(sys.argv[1]) if len(sys.argv) > 1 else None
    if command is None:
        print(f"usage: python3 -m lib.commands.ops {{{','.join(_MODULE_COMMANDS)}}} [options]", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(command(sys.argv[2:]))
