"""Each project's factory.md rules as the poller last read them (issue #152).

Every poll cycle the dispatcher stores one row per orch.yml project, taken
from the same parsed FactoryConfig the poll acts on
(LivePollSource.factory_reads, through LivePollSource._factory). The
read-only dashboard reads the rows back for status.json's `projects`; it
never fetches or parses a factory.md itself. A factory.md the poller could
not read is a row with the reason and no values, never a default. Each
cycle replaces every row, so a project dropped from orch.yml loses its row
and a failed read replaces an older good one. `project_routing` holds the
fields routing reads (RepoRouting) for each project read this cycle, which
the Role routing panel shows.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from lib.factory_md import FactoryConfig, HoldConfig
from lib.role_router import RepoRouting

TABLE = "project_rules"
ROUTING_TABLE = "project_routing"
HOLDS_TABLE = "project_holds"


class Hold(NamedTuple):
    """approver is who a held PR asks on this Factory; approvers is everyone who may clear it here."""

    label: str
    approver: str
    approvers: tuple[str, ...] = ()


@dataclass(frozen=True)
class FactoryRead:
    """One project's factory.md in one poll cycle: its config or the reason
    it could not be read. Exactly one of the two is set."""

    repo: str
    config: FactoryConfig | None
    reason: str | None

    def __post_init__(self) -> None:
        if (self.config is None) == (self.reason is None):
            raise ValueError("a FactoryRead has exactly one of config and reason")


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            repo TEXT PRIMARY KEY,
            read_at REAL NOT NULL,
            tickets TEXT,
            ship TEXT,
            rounds_low INTEGER,
            rounds_high INTEGER,
            reason TEXT,
            CHECK (
                (reason IS NULL AND tickets IS NOT NULL AND ship IS NOT NULL
                 AND rounds_low IS NOT NULL AND rounds_high IS NOT NULL)
                OR
                (reason IS NOT NULL AND tickets IS NULL AND ship IS NULL
                 AND rounds_low IS NULL AND rounds_high IS NULL)
            )
        )
        """
    )
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {ROUTING_TABLE} (repo TEXT PRIMARY KEY, routing TEXT NOT NULL)"
    )
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {HOLDS_TABLE} "
        "(repo TEXT PRIMARY KEY, label TEXT NOT NULL, approver TEXT NOT NULL, approvers TEXT)"
    )
    if "approvers" not in _columns(connection, HOLDS_TABLE):
        connection.execute(f"ALTER TABLE {HOLDS_TABLE} ADD COLUMN approvers TEXT")


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def record_reads(
    connection: sqlite3.Connection,
    reads: Sequence[FactoryRead],
    now: float,
    hold_approvers: Callable[[HoldConfig], tuple[str, ...]] = lambda hold: (hold.approver,),
) -> None:
    """Replace every row with this cycle's reads. The caller commits. hold_approvers names
    who may clear a hold on this Factory, the one it asks first."""
    connection.execute(f"DELETE FROM {TABLE}")
    connection.executemany(
        f"""
        INSERT INTO {TABLE} (
            repo, read_at, tickets, ship, rounds_low, rounds_high, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                read.repo.lower(),
                now,
                read.config.tickets if read.config else None,
                read.config.ship if read.config else None,
                read.config.rounds_low if read.config else None,
                read.config.rounds_high if read.config else None,
                read.reason,
            )
            for read in reads
        ],
    )
    connection.execute(f"DELETE FROM {ROUTING_TABLE}")
    connection.executemany(
        f"INSERT INTO {ROUTING_TABLE} (repo, routing) VALUES (?, ?)",
        [(read.repo, RepoRouting.of(read.config).to_json()) for read in reads if read.config is not None],
    )
    connection.execute(f"DELETE FROM {HOLDS_TABLE}")
    connection.executemany(
        f"INSERT INTO {HOLDS_TABLE} (repo, label, approver, approvers) VALUES (?, ?, ?, ?)",
        [
            (read.repo.lower(), hold.label, allowed[0] if allowed else hold.approver, ",".join(allowed))
            for read in reads
            if read.config is not None and read.config.configured_hold_applies
            and (hold := read.config.hold) is not None
            for allowed in (hold_approvers(hold),)
        ],
    )


def read_rows(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Lowercased repo -> row. Empty when the table does not exist yet (a
    database no poller of this version has opened)."""
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
    ).fetchone()
    if not present:
        return {}
    cursor = connection.execute(
        f"SELECT repo, read_at, tickets, ship, rounds_low, rounds_high, reason FROM {TABLE}"
    )
    cursor.row_factory = sqlite3.Row  # type: ignore[assignment]
    return {str(row["repo"]): row for row in cursor.fetchall()}


def read_routing(connection: sqlite3.Connection) -> dict[str, RepoRouting]:
    """Repo -> the factory.md fields routing reads, for each project the poller last read. Empty when the
    table does not exist yet."""
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (ROUTING_TABLE,)
    ).fetchone()
    if not present:
        return {}
    rows = connection.execute(f"SELECT repo, routing FROM {ROUTING_TABLE} ORDER BY repo").fetchall()
    return {str(repo): RepoRouting.from_json(text) for repo, text in rows}


def read_holds(connection: sqlite3.Connection) -> dict[str, Hold]:
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (HOLDS_TABLE,)
    ).fetchone()
    if not present:
        return {}
    approvers = "approvers" if "approvers" in _columns(connection, HOLDS_TABLE) else "NULL"
    rows = connection.execute(f"SELECT repo, label, approver, {approvers} FROM {HOLDS_TABLE}").fetchall()
    return {
        str(repo): Hold(str(label), str(approver), tuple(str(names).split(",")) if names else ())
        for repo, label, approver, names in rows
    }
