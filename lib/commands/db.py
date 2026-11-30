"""orch db handlers."""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from lib import job_detail
from lib.dispatcher import ShipError
from lib.grok_delivery import GrokDeliveryError
from lib.poll_source import PollSourceError
from lib.queue import BUSY_TIMEOUT_SECONDS, QueueError
from lib.state_backup import BackupError, backup, default_backup_path, labelled_backup, restore
from lib.wait import WaitError
from lib.commands.common import _Parser, _db_path, _held_waiter_locks, _poll_lock
from lib.commands.poll import _runtime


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
        taken = restore(source, path)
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
