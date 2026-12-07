"""The one writer of ticket_state.workflow_state and its ticket_transitions log."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence

from lib.attention import DEDUPE_DROPPED
from lib.dispatch.ci_recovery import (
    INACTIVE_CI_STATES,
    active_ci_incidents,
    ci_incident_ends_in_state,
    resolve_ci_incidents,
)
from lib.dispatch.constants import (
    CI_BASE_RED,
    CI_INFRA_BLOCKED_REASON,
    CI_SILENT_REASON,
    CI_STALE_REASON,
    OK_COVERED_STATES,
    OK_WITHOUT_APPROVE,
    TERMINAL_STATES,
    UPDATE_CI_WAIT_REASON,
)


def record_handoff_approval(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    comment_id: str,
    approved_head: str,
    review_round: int,
) -> None:
    connection.execute(
        """
        INSERT INTO handoff_approvals (
            repo, ticket_id, comment_id, approved_head, review_round
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (repo, ticket_id) DO UPDATE SET
            comment_id = excluded.comment_id,
            approved_head = excluded.approved_head,
            review_round = excluded.review_round
        """,
        (repo.lower(), ticket_id, comment_id, approved_head, review_round),
    )


def write_workflow_state(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    state: str,
    *,
    source: str,
    at: float,
    also: Mapping[str, object] | None = None,
    guard: str | None = None,
    guard_args: Sequence[object] = (),
    insert: Mapping[str, object] | None = None,
) -> bool:
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    key = (repo.lower(), ticket_id)
    row = connection.execute(
        "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
        key,
    ).fetchone()
    if row is None and insert is None:
        return False
    cleared_stop = False
    if state in INACTIVE_CI_STATES:
        if row is not None and guard is not None and connection.execute(
            f"SELECT 1 FROM ticket_state WHERE repo = ? AND ticket_id = ? AND ({guard})",
            (*key, *guard_args),
        ).fetchone() is None:
            return False
        incidents = [
            incident for incident in active_ci_incidents(connection, key)
            if ci_incident_ends_in_state(incident, state)
        ]
        cleared_stop = resolve_ci_incidents(connection, key, incidents, at)
        guard, guard_args = None, ()
    if row is None:
        assert insert is not None
        columns = {**insert, "workflow_state": state}
        connection.execute(
            f"""
            INSERT INTO ticket_state (repo, ticket_id, {", ".join(columns)})
            VALUES (?, ?, {", ".join("?" for _ in columns)})
            """,
            (*key, *columns.values()),
        )
        prior = None
    else:
        updates = {"workflow_state": state, **(also or {})}
        if "paused_question_id" in updates:
            updates.setdefault("paused_ci_state", None)
            updates.setdefault("paused_evidence_state", None)
        if cleared_stop and "external_from_stuck" in updates:
            updates["external_from_stuck"] = 0
        written = connection.execute(
            f"""
            UPDATE ticket_state SET {", ".join(f"{name} = ?" for name in updates)}
            WHERE repo = ? AND ticket_id = ?{f" AND ({guard})" if guard else ""}
            """,
            (*updates.values(), *key, *guard_args),
        ).rowcount
        if not written:
            return False
        prior = row[0]
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'handoff_approvals'"
        ).fetchone()
        is not None
    ):
        connection.execute(
            "DELETE FROM handoff_approvals WHERE repo = ? AND ticket_id = ?",
            key,
        )
    if prior == "merge-queue" and state != "merge-queue" and "queue_hold_head" not in (also or {}):
        if any(
            str(col[1]) == "queue_hold_head"
            for col in connection.execute("PRAGMA table_info(ticket_state)").fetchall()
        ):
            connection.execute(
                "UPDATE ticket_state SET queue_hold_head = NULL WHERE repo = ? AND ticket_id = ?",
                key,
            )
    if state in TERMINAL_STATES:
        connection.execute("DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ?", key)
        connection.execute("DELETE FROM ci_silence WHERE repo = ? AND ticket_id = ?", key)
        connection.execute("DELETE FROM ci_stale WHERE repo = ? AND ticket_id = ?", key)
        connection.execute(
            "DELETE FROM ci_reruns WHERE repo = ? AND ticket_id = ? AND outcome = ?",
            (*key, CI_BASE_RED),
        )
        connection.execute(
            "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason IN (?, ?, ?)",
            (*key, CI_SILENT_REASON, CI_INFRA_BLOCKED_REASON, CI_STALE_REASON),
        )
    if state in TERMINAL_STATES or state in OK_COVERED_STATES:
        connection.execute(
            "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
            (*key, OK_WITHOUT_APPROVE),
        )
    if prior != state:
        if prior == "updating":
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, UPDATE_CI_WAIT_REASON),
            )
        if prior is not None:
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, DEDUPE_DROPPED),
            )
        connection.execute(
            """
            INSERT INTO ticket_transitions (
                repo, ticket_id, from_state, to_state, at, source
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (*key, prior, state, at, source),
        )
    return True
