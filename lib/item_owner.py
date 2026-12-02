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


@dataclass(frozen=True)
class _TriggerSpec:
    table: str
    name: str
    event: str
    ref: Literal["OLD", "NEW"] = "OLD"
    when: str | None = None
    subject_sql: str = "'wait'"


_PLAN_WAIT_OUTCOME = "'waiting-max-size'"
_REVIEW_WAIT_OUTCOMES = "('waiting-max-repeat', 'waiting-max-unsat', 'capped-review', 'blocked-review')"

_TRIGGERS: tuple[_TriggerSpec, ...] = (
    _TriggerSpec(
        table="ticket_state",
        name="item_owner_clear_wait_update",
        event=(
            "AFTER UPDATE OF workflow_state, stuck, queue_hold_head, paused_question_id,\n"
            "    stuck_source_comment_id, stuck_reason"
        ),
        when=(
            "NEW.workflow_state IS NOT OLD.workflow_state\n"
            "  OR NEW.stuck IS NOT OLD.stuck\n"
            "  OR NEW.queue_hold_head IS NOT OLD.queue_hold_head\n"
            "  OR NEW.paused_question_id IS NOT OLD.paused_question_id\n"
            "  OR (NEW.stuck != 0 AND (\n"
            "      NEW.stuck_source_comment_id IS NOT OLD.stuck_source_comment_id\n"
            "      OR NEW.stuck_reason IS NOT OLD.stuck_reason\n"
            "  ))"
        ),
    ),
    _TriggerSpec(
        table="ticket_state",
        name="item_owner_clear_wait_delete",
        event="AFTER DELETE",
    ),
    _TriggerSpec(
        table="ship_holds",
        name="item_owner_clear_wait_hold_insert",
        event="AFTER INSERT",
        ref="NEW",
    ),
    _TriggerSpec(
        table="ship_holds",
        name="item_owner_clear_wait_hold_update",
        event="AFTER UPDATE OF head, approver, reasons, approve_comment_id",
        when=(
            "NEW.head IS NOT OLD.head\n"
            "  OR NEW.approver IS NOT OLD.approver\n"
            "  OR NEW.reasons IS NOT OLD.reasons\n"
            "  OR NEW.approve_comment_id IS NOT OLD.approve_comment_id"
        ),
    ),
    _TriggerSpec(
        table="ship_holds",
        name="item_owner_clear_wait_hold_delete",
        event="AFTER DELETE",
    ),
    _TriggerSpec(
        table="plan_events",
        name="item_owner_clear_wait_plan_event_insert",
        event="AFTER INSERT",
        ref="NEW",
        when=f"NEW.outcome = {_PLAN_WAIT_OUTCOME}",
    ),
    _TriggerSpec(
        table="plan_events",
        name="item_owner_clear_wait_plan_event_update",
        event="AFTER UPDATE OF comment_id, outcome",
        when=(
            "(NEW.comment_id IS NOT OLD.comment_id OR NEW.outcome IS NOT OLD.outcome)\n"
            f"  AND (NEW.outcome = {_PLAN_WAIT_OUTCOME} OR OLD.outcome = {_PLAN_WAIT_OUTCOME})"
        ),
    ),
    _TriggerSpec(
        table="plan_events",
        name="item_owner_clear_wait_plan_event_delete",
        event="AFTER DELETE",
        when=f"OLD.outcome = {_PLAN_WAIT_OUTCOME}",
    ),
    _TriggerSpec(
        table="review_events",
        name="item_owner_clear_wait_review_event_insert",
        event="AFTER INSERT",
        ref="NEW",
        when=f"NEW.outcome IN {_REVIEW_WAIT_OUTCOMES}",
    ),
    _TriggerSpec(
        table="review_events",
        name="item_owner_clear_wait_review_event_update",
        event="AFTER UPDATE OF comment_id, outcome",
        when=(
            "(NEW.comment_id IS NOT OLD.comment_id OR NEW.outcome IS NOT OLD.outcome)\n"
            "  AND (\n"
            f"      NEW.outcome IN {_REVIEW_WAIT_OUTCOMES}\n"
            f"      OR OLD.outcome IN {_REVIEW_WAIT_OUTCOMES}\n"
            "  )"
        ),
    ),
    _TriggerSpec(
        table="review_events",
        name="item_owner_clear_wait_review_event_delete",
        event="AFTER DELETE",
        when=f"OLD.outcome IN {_REVIEW_WAIT_OUTCOMES}",
    ),
    _TriggerSpec(
        table="needs_attention",
        name="item_owner_clear_flag_delete",
        event="AFTER DELETE",
        subject_sql="'flag:' || OLD.reason",
    ),
)


def _render_trigger(spec: _TriggerSpec) -> str:
    lines = [
        f"CREATE TRIGGER IF NOT EXISTS {spec.name}",
        f"{spec.event} ON {spec.table}",
    ]
    if spec.when is not None:
        lines.append(f"WHEN {spec.when}")
    lines.extend(
        (
            "BEGIN",
            "DELETE FROM item_owner",
            f"WHERE lower(repo) = lower({spec.ref}.repo) "
            f"AND ticket_id = {spec.ref}.ticket_id "
            f"AND subject = {spec.subject_sql};",
            "END",
        )
    )
    return "\n".join(lines)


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
    existing: dict[str, bool] = {}
    for spec in _TRIGGERS:
        if spec.table not in existing:
            existing[spec.table] = _table_exists(connection, spec.table)
        if existing[spec.table]:
            connection.execute(_render_trigger(spec))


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
