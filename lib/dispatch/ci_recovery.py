from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from lib.dispatch.constants import (
    CI_NEVER_STARTED,
    CI_SILENT_REASON,
    HANDED_OFF_EXTERNALLY,
    TERMINAL_STATES,
)
from lib.queue import _columns, _has_table, cancel_active_stuck_job

SETTLED_CI_STATES = TERMINAL_STATES | {"handed-off", HANDED_OFF_EXTERNALLY}
PARKED_CI_STATES = frozenset({"waiting-max", "blocked", "capped"})
INACTIVE_CI_STATES = SETTLED_CI_STATES | PARKED_CI_STATES


def active_ci_incidents(
    connection: sqlite3.Connection, key: tuple[str, str]
) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT head, pull, post_reopen_state FROM ci_head_restart
        WHERE repo = ? AND ticket_id = ? AND phase = 'reopened'
          AND post_reopen_state IN ('waiting', 'escalated')
        """,
        key,
    ).fetchall()


def ci_incident_ends_in_state(incident: sqlite3.Row, state: str | None) -> bool:
    return state in SETTLED_CI_STATES or (
        state in PARKED_CI_STATES and incident["post_reopen_state"] == "escalated"
    )


def resolve_ci_incidents(
    connection: sqlite3.Connection, key: tuple[str, str], resolved: Sequence[sqlite3.Row], at: float
) -> bool:
    cleared_stop = False
    for row in resolved:
        stored, bound_pull = row["head"], row["pull"]
        changed = connection.execute(
            """
            UPDATE ci_head_restart SET post_reopen_state = 'resolved'
            WHERE repo = ? AND ticket_id = ? AND head = ? AND pull = ?
              AND phase = 'reopened' AND post_reopen_state IN ('waiting', 'escalated')
            """,
            (*key, stored, bound_pull),
        ).rowcount
        if changed != 1:
            continue
        source = f"{CI_NEVER_STARTED}:{bound_pull}:{stored}"
        cleared = connection.execute(
            """
            UPDATE ticket_state SET stuck = 0, stuck_reason = NULL,
                stuck_source_comment_id = NULL, stuck_wake_job_id = NULL, stuck_since = NULL
            WHERE repo = ? AND ticket_id = ? AND stuck = 1
              AND stuck_reason = ? AND stuck_source_comment_id = ?
            """,
            (*key, CI_NEVER_STARTED, source),
        ).rowcount
        cleared_stop = cleared_stop or bool(cleared)
        for wake in connection.execute(
            """
            SELECT id FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND action = 'stuck'
              AND source_comment_id = ?
            """,
            (*key, source),
        ).fetchall():
            cancel_active_stuck_job(connection, wake[0], "CI silence resolved", at)
            connection.execute(
                """
                DELETE FROM driver_inbox WHERE job_id = ?
                  AND ((pull_state IS NULL AND status != 'posted') OR pull_state = 'queued')
                """,
                (wake[0],),
            )
        removed = connection.execute(
            "DELETE FROM ci_silence WHERE repo = ? AND ticket_id = ? AND head = ?",
            (*key, stored),
        ).rowcount
        if removed:
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, CI_SILENT_REASON),
            )

    return cleared_stop


def delete_resolved_ci_wakes(connection: sqlite3.Connection) -> None:
    if not _has_table(connection, "jobs") or not _has_table(connection, "ci_head_restart"):
        return
    if "post_reopen_state" not in _columns(connection, "ci_head_restart"):
        return
    connection.execute(
        """
        DELETE FROM driver_inbox
        WHERE pull_state = 'queued' AND EXISTS (
            SELECT 1 FROM jobs
            JOIN ci_head_restart AS recovery
              ON recovery.repo = lower(jobs.repo) AND recovery.ticket_id = jobs.ticket_id
              AND jobs.source_comment_id = ? || ':' || recovery.pull || ':' || recovery.head
            WHERE jobs.id = driver_inbox.job_id AND jobs.action = 'stuck'
              AND recovery.phase = 'reopened' AND recovery.post_reopen_state = 'resolved'
        )
        """,
        (CI_NEVER_STARTED,),
    )
