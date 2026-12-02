"""The intake pause (#2624): one `feeder_pause` row in orch.db names who
paused intake and since when. Its presence is the pause; no row, or no table,
means intake is open. The feeder reads it once per pass."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from lib import epoch
from lib.queue import _has_table

TABLE = "feeder_pause"


@dataclass(frozen=True)
class Pause:
    actor: str
    since: float

    @property
    def reason(self) -> str:
        since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.since))
        return f"intake is paused by {self.actor} since {since}"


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
