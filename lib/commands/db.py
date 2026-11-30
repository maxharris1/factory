"""orch db handlers."""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from lib.dispatcher import ShipError
from lib.grok_delivery import GrokDeliveryError
from lib.poll_source import PollSourceError
from lib.queue import QueueError
from lib.state_backup import BackupError, backup, default_backup_path, labelled_backup, restore
from lib.wait import WaitError
from lib.commands.common import _Parser, _db_path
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
