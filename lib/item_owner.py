"""Ownership records for waiting items (`wait` and `flag:<reason>`) in orch.db."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

Owner = Literal["approver", "driver"]
OWNERS: tuple[Owner, ...] = ("approver", "driver")
WAIT_SUBJECT = "wait"
FLAG_PREFIX = "flag:"
NOTE_LIMIT = 500
Key = tuple[str, str, str]


def flag_subject(reason: str) -> str:
    return f"{FLAG_PREFIX}{reason}"


@dataclass(frozen=True)
class OwnerRecord:
    seq: int
    repo: str
    ticket_id: str
    subject: str
    owner: Owner
    note: str
    set_by: str
    set_at: float
    request_id: str
    wake_job_id: str | None


_WAIT_UPDATE_TRIGGER = (
    "CREATE TRIGGER IF NOT EXISTS item_owner_clear_wait_update\n"
    "AFTER UPDATE OF workflow_state, stuck, queue_hold_head, paused_question_id ON ticket_state\n"
    "WHEN NEW.workflow_state IS NOT OLD.workflow_state\n"
    "  OR NEW.stuck IS NOT OLD.stuck\n"
    "  OR NEW.queue_hold_head IS NOT OLD.queue_hold_head\n"
    "  OR NEW.paused_question_id IS NOT OLD.paused_question_id\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
_WAIT_DELETE_TRIGGER = (
    "CREATE TRIGGER IF NOT EXISTS item_owner_clear_wait_delete\n"
    "AFTER DELETE ON ticket_state\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
_FLAG_DELETE_TRIGGER = (
    "CREATE TRIGGER IF NOT EXISTS item_owner_clear_flag_delete\n"
    "AFTER DELETE ON needs_attention\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'flag:' || OLD.reason;\n"
    "END"
)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _record_from_row(row: tuple) -> OwnerRecord:
    seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id = row
    return OwnerRecord(
        seq=int(seq),
        repo=str(repo),
        ticket_id=str(ticket_id),
        subject=str(subject),
        owner=owner,
        note=str(note),
        set_by=str(set_by),
        set_at=float(set_at),
        request_id=str(request_id),
        wake_job_id=None if wake_job_id is None else str(wake_job_id),
    )


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS item_owner (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            owner TEXT NOT NULL CHECK (owner IN ('approver', 'driver')),
            note TEXT NOT NULL,
            set_by TEXT NOT NULL,
            set_at REAL NOT NULL,
            request_id TEXT NOT NULL,
            wake_job_id TEXT,
            CHECK ((owner = 'driver') = (wake_job_id IS NOT NULL)),
            UNIQUE (request_id, repo, ticket_id, subject)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS item_owner_item
        ON item_owner (repo, ticket_id, subject, seq)
        """
    )
    if _table_exists(connection, "ticket_state"):
        connection.execute(_WAIT_UPDATE_TRIGGER)
        connection.execute(_WAIT_DELETE_TRIGGER)
    if _table_exists(connection, "needs_attention"):
        connection.execute(_FLAG_DELETE_TRIGGER)


def record_owner(
    connection: sqlite3.Connection,
    *,
    repo: str,
    ticket_id: str,
    subject: str,
    owner: Owner,
    note: str,
    set_by: str,
    set_at: float,
    request_id: str,
    wake_job_id: str | None = None,
) -> OwnerRecord:
    stored_repo = repo.lower()
    stored_note = note[:NOTE_LIMIT]
    stored_at = float(set_at)
    cursor = connection.execute(
        """
        INSERT INTO item_owner (
            repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (stored_repo, ticket_id, subject, owner, stored_note, set_by, stored_at, request_id, wake_job_id),
    )
    assert cursor.lastrowid is not None
    return OwnerRecord(
        seq=int(cursor.lastrowid),
        repo=stored_repo,
        ticket_id=ticket_id,
        subject=subject,
        owner=owner,
        note=stored_note,
        set_by=set_by,
        set_at=stored_at,
        request_id=request_id,
        wake_job_id=wake_job_id,
    )


def read_current(connection: sqlite3.Connection) -> dict[Key, OwnerRecord]:
    if not _table_exists(connection, "item_owner"):
        return {}
    rows = connection.execute(
        """
        SELECT seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
        FROM (
            SELECT seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY lower(repo), ticket_id, subject
                       ORDER BY seq DESC
                   ) AS rn
            FROM item_owner
        )
        WHERE rn = 1
        """
    ).fetchall()
    records: dict[Key, OwnerRecord] = {}
    for row in rows:
        record = _record_from_row(tuple(row))
        records[(record.repo.casefold(), record.ticket_id, record.subject)] = record
    return records


def current_owner(
    connection: sqlite3.Connection, repo: str, ticket_id: str, subject: str
) -> OwnerRecord | None:
    if not _table_exists(connection, "item_owner"):
        return None
    row = connection.execute(
        """
        SELECT seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
        FROM item_owner
        WHERE lower(repo) = ? AND ticket_id = ? AND subject = ?
        ORDER BY seq DESC
        LIMIT 1
        """,
        (repo.lower(), ticket_id, subject),
    ).fetchone()
    return None if row is None else _record_from_row(tuple(row))
