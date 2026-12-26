"""orch db handlers."""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from lib import job_detail, worktrees
from lib.dispatch.transitions import is_allowed_transition, load_model_states
from lib.dispatcher import ShipError
from lib.grok_delivery import GrokDeliveryError
from lib.poll_source import PollSourceError
from lib.handoff import STATES as WORKFLOW_STATES
from lib.queue import ACTIONS, BUSY_TIMEOUT_SECONDS, SLOTS_TABLE, STATES, QueueError
from lib.state_backup import (
    BackupError,
    backup,
    check_manifest,
    db_facts,
    default_backup_path,
    labelled_backup,
    merge_job_detail,
    restore,
    write_manifest,
)
from lib.wait import WaitError
from lib.commands.common import (
    _Parser,
    _db_path,
    _held_locks,
    _held_waiter_locks,
    _lock_path,
    _poll_lock,
)
from lib.commands.poll import _runtime


def db_command(argv: list[str]) -> int:
    parser = _Parser(prog="orch db", add_help=True)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-invariants", add_help=True)
    check.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    try:
        path = _db_path(args.db)
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            violations = check_db_invariants(connection)
        finally:
            connection.close()
    except (WaitError, OSError, sqlite3.Error) as exc:
        print(f"orch db check-invariants: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    if not violations:
        print("ok")
        return 0
    for line in violations:
        print(line)
    print(f"{len(violations)} violation(s)")
    return 1


def check_db_invariants(connection: sqlite3.Connection) -> list[str]:
    tables = {
        str(name)
        for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    violations: list[str] = []
    if "jobs" in tables:
        for job_id, repo, ticket, state, action in connection.execute(
            "SELECT id, repo, ticket_id, state, action FROM jobs ORDER BY id"
        ):
            if state not in STATES:
                violations.append(
                    f"jobs {job_id} ({repo}#{ticket}): unknown state {state!r}; "
                    f"expected one of {', '.join(STATES)}"
                )
            if action not in ACTIONS:
                violations.append(
                    f"jobs {job_id} ({repo}#{ticket}): unknown action {action!r}; "
                    f"expected one of {', '.join(ACTIONS)}"
                )
    if "ticket_state" in tables:
        for repo, ticket, state in connection.execute(
            "SELECT repo, ticket_id, workflow_state FROM ticket_state "
            "WHERE workflow_state IS NOT NULL ORDER BY repo, ticket_id"
        ):
            if state not in WORKFLOW_STATES:
                violations.append(
                    f"ticket_state {repo}#{ticket}: unknown workflow_state {state!r}; "
                    f"expected NULL or one of {', '.join(WORKFLOW_STATES)}"
                )
    if "ticket_transitions" in tables:
        known = load_model_states()
        for row_id, repo, ticket, from_state, to_state, source in connection.execute(
            "SELECT id, repo, ticket_id, from_state, to_state, source "
            "FROM ticket_transitions ORDER BY id"
        ):
            prefix = f"ticket_transitions id={row_id} {repo}#{ticket}"
            edge = f"{from_state!r} -> {to_state!r} (source={source})"
            unknown = [s for s in (from_state, to_state) if s is not None and s not in known]
            if unknown:
                violations.extend(f"{prefix}: unknown state {s!r} in {edge}" for s in unknown)
            elif from_state is not None and not is_allowed_transition(
                from_state, to_state, source=source
            ):
                violations.append(
                    f"{prefix}: illegal edge {edge}; not in model/transitions.json "
                    "or UNMODELED_DISPATCH_TRANSITIONS for that source"
                )
    if SLOTS_TABLE in tables:
        for job_id, device, state in connection.execute(
            f"SELECT job_id, device, (SELECT state FROM jobs WHERE jobs.id = slots.job_id) "
            f"FROM {SLOTS_TABLE} AS slots ORDER BY job_id"
        ):
            if state != "running":
                violations.append(
                    f"{SLOTS_TABLE} {job_id} on {device}: orphan slot; "
                    f"no running job {job_id} (job state: {state or 'missing'})"
                )
    return violations


def _init_db(argv: list[str]) -> int:
    parser = _Parser(prog="orch init-db", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--orch", type=Path)
    args = parser.parse_args(argv)
    try:
        _runtime(args.db, args.orch, create=True)
    except (
        GrokDeliveryError,
        PollSourceError,
        QueueError,
        ShipError,
        WaitError,
        OSError,
        sqlite3.Error,
        ValueError,
    ) as exc:
        print(f"orch init-db: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    print("ok")
    return 0


def _backup_db(argv: list[str]) -> int:
    parser = _Parser(prog="orch backup-db", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--backup", type=Path)
    args = parser.parse_args(argv)
    try:
        path = _db_path(args.db)
        dest = args.backup or default_backup_path()
        backup(path, dest)
    except (BackupError, WaitError, OSError, sqlite3.Error) as exc:
        print(f"orch backup-db: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    print(f"backed up {path} to {dest}")
    return 0


def _db_backup(argv: list[str]) -> int:
    parser = _Parser(prog="orch db-backup", add_help=True)
    parser.add_argument("label")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--dir", type=Path)
    args = parser.parse_args(argv)
    try:
        path = _db_path(args.db)
        directory = args.dir or default_backup_path().parent / "manual"
        target, pruned = labelled_backup(path, directory, args.label, datetime.now(timezone.utc))
    except (BackupError, WaitError, OSError, sqlite3.Error) as exc:
        print(f"orch db-backup: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    print(f"backed up {path} to {target}")
    for old in pruned:
        print(f"pruned {old}")
    return 0


def _restore_db(argv: list[str]) -> int:
    """Exit 0 restored, 3 no backup, 1 the database exists or the backup is bad."""
    parser = _Parser(prog="orch restore-db", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--backup", type=Path)
    args = parser.parse_args(argv)
    try:
        path = _db_path(args.db)
        source = args.backup or default_backup_path()
        taken = restore(source, path, on_set_aside=lambda aside: print(
            f"orch restore-db: set aside {aside}, left by the missing database", file=sys.stderr))
    except FileNotFoundError as exc:
        print(f"orch restore-db: {exc}", file=sys.stderr)
        return 3
    except (BackupError, WaitError, OSError, sqlite3.Error) as exc:
        print(f"orch restore-db: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    print(f"restored {path} from {source} (backup taken {taken:%Y-%m-%d %H:%M:%S} UTC)")
    return 0


def _db_spill_detail(argv: list[str]) -> int:
    parser = _Parser(prog="orch db-spill-detail", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--dir", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--vacuum", action="store_true")
    args = parser.parse_args(argv)
    try:
        path = _db_path(args.db)
        if args.dry_run:
            connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            try:
                _print_survey(job_detail.survey(connection))
            finally:
                connection.close()
            return 0
        with _poll_lock(path):
            held = _held_waiter_locks(path) if args.vacuum else []
            for lock in held:
                print(f"orch db-spill-detail: a waiter holds {lock}; stop it before --vacuum", file=sys.stderr)
            if held:
                return 1
            directory = args.dir or default_backup_path().parent / "manual"
            backup, pruned = labelled_backup(path, directory, "pre-spill", datetime.now(timezone.utc))
            for old in pruned:
                print(f"pruned {old}")
            _check_integrity(backup)
            connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
            try:
                inline = _inline_bytes(connection)
                stripped = job_detail.strip_preflight_files(connection)
                print(f"stripped {stripped} skill_preflight file maps, {inline - _inline_bytes(connection)} inline bytes")
                inline = _inline_bytes(connection)
                by_key = job_detail.spill_existing(connection)
                cold = job_detail.spill_cold(connection)
                print(f"moved {by_key} jobs by key, {cold} cold jobs")
                print(f"moved {inline - _inline_bytes(connection)} inline bytes")
                print(f"backup: {backup}")
                print(f"restore with: orch restore-db --db {path} --backup {backup}")
                if args.vacuum:
                    before = _file_bytes(path)
                    connection.execute("VACUUM")
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    print(f"vacuumed {path}: {before} -> {_file_bytes(path)} bytes")
            finally:
                connection.close()
    except (BackupError, ValueError, WaitError, OSError, sqlite3.Error) as exc:
        print(f"orch db-spill-detail: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    return 0


def _print_survey(survey: job_detail.Survey) -> None:
    for name in job_detail.CLASSES:
        share = survey.classes[name]
        print(f"{name}: {share.rows} rows, {share.inline_bytes} inline bytes")
    print(f"would strip: {survey.strippable.rows} skill_preflight file maps, {survey.strippable.inline_bytes} inline bytes")
    print(f"would move: {survey.movable_bytes} bytes")
    print(f"non-object rows: {survey.non_object}")
    print("largest inline keys:")
    width = max((len(key) for key, _size in survey.largest_keys), default=0)
    for key, size in survey.largest_keys:
        print(f"  {key:<{width}}  {size}")


def _check_integrity(backup: Path) -> None:
    try:
        connection = sqlite3.connect(f"{backup.resolve().as_uri()}?mode=ro", uri=True)
        try:
            result = connection.execute("PRAGMA integrity_check").fetchall()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise BackupError(f"backup {backup} failed integrity_check: {exc}") from exc
    if result != [("ok",)]:
        raise BackupError(f"backup {backup} failed integrity_check: {result[0][0]}")


def _inline_bytes(connection: sqlite3.Connection) -> int:
    return connection.execute(
        "SELECT coalesce(sum(length(CAST(detail AS BLOB))), 0) FROM jobs"
    ).fetchone()[0]


def _file_bytes(database: Path) -> int:
    wal = Path(f"{database.resolve()}-wal")
    return database.stat().st_size + (wal.stat().st_size if wal.exists() else 0)


def _gc(argv: list[str]) -> int:
    parser = _Parser(prog="orch gc", add_help=True)
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--older-than", type=float, default=worktrees.DEFAULT_GC_HOURS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.older_than >= 0:
        print("orch gc: --older-than must be 0 or more hours", file=sys.stderr)
        return 2
    root = worktrees.work_root(args.work_root)
    problems = worktrees.gc(
        root,
        older_than_hours=args.older_than,
        log=lambda message: print(message, flush=True),
        dry_run=args.dry_run,
    )
    return 1 if problems else 0


def _move_db(argv: list[str]) -> int:
    parser = _Parser(prog="orch move-db", add_help=True)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    drained = commands.add_parser("drained")
    drained.add_argument("--db", type=Path, required=True)
    manifest = commands.add_parser("manifest")
    manifest.add_argument("--db", type=Path, required=True)
    manifest.add_argument("--out", type=Path, required=True)
    manifest.add_argument("--source-host", required=True)
    manifest.add_argument("--to", required=True)
    manifest.add_argument("--retired", required=True)
    check = commands.add_parser("check")
    check.add_argument("--db", type=Path, required=True)
    check.add_argument("--manifest", type=Path, required=True)
    unlocked = commands.add_parser("unlocked")
    unlocked.add_argument("--db", type=Path, required=True)
    merge = commands.add_parser("merge-detail")
    merge.add_argument("--from", dest="source", type=Path, required=True)
    merge.add_argument("--to", dest="target", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "unlocked":
        held = _held_locks(args.db)
        for path in held:
            role = "poller" if path == _lock_path(args.db) else "waiter"
            print(f"orch move-db unlocked: a {role} still holds {path}", file=sys.stderr)
        return 1 if held else 0
    try:
        if args.command == "drained":
            facts = db_facts(args.db)
            print(f"running jobs {facts.running_jobs}, held device slots {facts.held_slots}")
            return 0 if facts.running_jobs == 0 and facts.held_slots == 0 else 1
        if args.command == "merge-detail":
            merge_job_detail(args.source, args.target)
            return 0
        if args.command == "check":
            facts = check_manifest(args.db, args.manifest)
            print(f"{args.db} matches {args.manifest}; integrity ok; row counts:")
            for name, count in facts.tables.items():
                print(f"  {name} {count}")
            return 0
        write_manifest(
            args.db, args.out, source_host=args.source_host, to=args.to, retired=args.retired
        )
    except (BackupError, OSError) as exc:
        print(f"orch move-db {args.command}: {exc}", file=sys.stderr)
        return 2 if args.command == "drained" else 1
    print(f"wrote {args.out}")
    return 0
