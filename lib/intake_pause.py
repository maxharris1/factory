from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from lib import epoch
from lib.queue import _has_table

TABLE = "feeder_pause"
REQUESTS = "intake_requests"


@dataclass(frozen=True)
class Pause:
    actor: str
    since: float

    @property
    def reason(self) -> str:
        since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.since))
        return f"intake is paused by {self.actor} since {since}"


@dataclass(frozen=True)
class Outcome:
    previous: bool
    error: str | None
    at: float


def read(connection: sqlite3.Connection) -> Pause | None:
    if not _has_table(connection, TABLE):
        return None
    row = connection.execute(f"SELECT actor, since FROM {TABLE} WHERE id = 1").fetchone()
    return None if row is None else Pause(actor=row[0], since=epoch.read(row[1]))


def pause(connection: sqlite3.Connection, *, actor: str, now: float) -> Pause:
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} "
        "(id INTEGER PRIMARY KEY CHECK (id = 1), actor TEXT NOT NULL, since REAL NOT NULL)"
    )
    connection.execute(
        f"INSERT INTO {TABLE} (id, actor, since) VALUES (1, ?, ?) ON CONFLICT(id) DO NOTHING",
        (actor, now),
    )
    stored = read(connection)
    assert stored is not None
    return stored


def resume(connection: sqlite3.Connection) -> None:
    if _has_table(connection, TABLE):
        connection.execute(f"DELETE FROM {TABLE}")


def change(db: Path, *, request_id: str, actor: str, expect: bool, value: bool, now: float) -> Outcome:
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {REQUESTS} "
            "(request_id TEXT PRIMARY KEY, at REAL NOT NULL, previous INTEGER NOT NULL, error TEXT)"
        )
        row = connection.execute(
            f"SELECT at, previous, error FROM {REQUESTS} WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is not None:
            return Outcome(previous=bool(row[1]), error=row[2], at=epoch.read(row[0]))
        previous = read(connection) is not None
        error = None if previous == expect else "changed"
        if error is None:
            if value:
                pause(connection, actor=actor, now=now)
            else:
                resume(connection)
        connection.execute(
            f"INSERT INTO {REQUESTS} (request_id, at, previous, error) VALUES (?, ?, ?, ?)",
            (request_id, now, previous, error),
        )
        connection.execute("COMMIT")
        return Outcome(previous=previous, error=error, at=now)
