from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence

from lib.dispatch.constants import (
    CI_NEVER_STARTED,
    CI_SILENT_REASON,
    HANDED_OFF_EXTERNALLY,
    MAIN_FIX_PROOF_READ_ERROR_TRIGGER,
    MAIN_FIX_PROOF_UNAVAILABLE,
    TERMINAL_STATES,
)
from lib.queue import _columns, _has_table, cancel_active_stuck_job, cancel_queued

_PROOF_FLAG_HEAD = re.compile(r"\bfor ([0-9a-f]{7,40})\b")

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


def _same_head(candidate: str | None, current: str) -> bool:
    if not candidate or not current:
        return False
    left, right = candidate.lower(), current.lower()
    return left == right or right.startswith(left) or left.startswith(right)


def undelivered_inbox_clause(connection: sqlite3.Connection) -> str:
    if "pull_state" in _columns(connection, "driver_inbox"):
        return "((pull_state IS NULL AND status != 'posted') OR pull_state = 'queued')"
    return "status != 'posted'"


def _wake_detail_text(detail: object) -> str | None:
    if not isinstance(detail, str) or not detail:
        return None
    try:
        parsed = json.loads(detail)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("detail")
    return value if isinstance(value, str) else None


def has_pending_main_fix_proof_advice(
    connection: sqlite3.Connection, key: tuple[str, str]
) -> bool:
    if _has_table(connection, "needs_attention"):
        if (
            connection.execute(
                "SELECT 1 FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, MAIN_FIX_PROOF_UNAVAILABLE),
            ).fetchone()
            is not None
        ):
            return True
    if _has_table(connection, "jobs"):
        if (
            connection.execute(
                """
                SELECT 1 FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = ? AND state = 'queued'
                """,
                (*key, MAIN_FIX_PROOF_UNAVAILABLE),
            ).fetchone()
            is not None
        ):
            return True
        if _has_table(connection, "driver_inbox"):
            undelivered = undelivered_inbox_clause(connection)
            if (
                connection.execute(
                    f"""
                    SELECT 1 FROM driver_inbox
                    WHERE {undelivered}
                      AND job_id IN (
                          SELECT id FROM jobs
                          WHERE lower(repo) = ? AND ticket_id = ? AND action = ?
                      )
                    """,
                    (*key, MAIN_FIX_PROOF_UNAVAILABLE),
                ).fetchone()
                is not None
            ):
                return True
    if _has_table(connection, "skipped_wakes"):
        if (
            connection.execute(
                """
                SELECT 1 FROM skipped_wakes
                WHERE repo = ? AND ticket_id = ? AND reason = ? AND status = 'pending'
                """,
                (*key, MAIN_FIX_PROOF_UNAVAILABLE),
            ).fetchone()
            is not None
        ):
            return True
    return False


def has_main_fix_proof_read_error(
    connection: sqlite3.Connection,
    key: tuple[str, str],
    *,
    head: str | None = None,
    exclude_head: str | None = None,
) -> bool:
    if not _has_table(connection, "ci_fresh_runs"):
        return False
    rows = connection.execute(
        """
        SELECT head FROM ci_fresh_runs
        WHERE repo = ? AND ticket_id = ? AND trigger = ?
        """,
        (*key, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
    ).fetchall()
    for row in rows:
        stored = str(row["head"] or "")
        if head is not None and not _same_head(stored, head):
            continue
        if exclude_head is not None and _same_head(stored, exclude_head):
            continue
        return True
    return False


def retire_main_fix_proof_unavailable(
    connection: sqlite3.Connection,
    key: tuple[str, str],
    now: float,
    *,
    exclude_head: str | None = None,
    reason: str = "main-fix proof unavailable cleared",
    clear_read_error: bool = True,
) -> None:
    if _has_table(connection, "jobs"):
        rows = connection.execute(
            """
            SELECT id, head, state FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND action = ?
            """,
            (*key, MAIN_FIX_PROOF_UNAVAILABLE),
        ).fetchall()
        retire_ids: list[str] = []
        for row in rows:
            if exclude_head is not None and _same_head(row["head"], exclude_head):
                continue
            job_id = str(row["id"])
            retire_ids.append(job_id)
            if row["state"] == "queued":
                cancel_queued(connection, job_id, reason, now)
        if retire_ids and _has_table(connection, "driver_inbox"):
            undelivered = undelivered_inbox_clause(connection)
            marks = ", ".join("?" for _ in retire_ids)
            connection.execute(
                f"DELETE FROM driver_inbox WHERE {undelivered} AND job_id IN ({marks})",
                tuple(retire_ids),
            )
    if _has_table(connection, "skipped_wakes"):
        pending_skipped = connection.execute(
            """
            SELECT dedupe_key, once_key FROM skipped_wakes
            WHERE repo = ? AND ticket_id = ? AND reason = ? AND status = 'pending'
            """,
            (*key, MAIN_FIX_PROOF_UNAVAILABLE),
        ).fetchall()
        for row in pending_skipped:
            once_head = str(row["once_key"] or "").partition(":")[0]
            if exclude_head is not None and _same_head(once_head, exclude_head):
                continue
            connection.execute(
                "DELETE FROM skipped_wakes WHERE dedupe_key = ?", (row["dedupe_key"],)
            )
    if _has_table(connection, "needs_attention"):
        flag = connection.execute(
            "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
            (*key, MAIN_FIX_PROOF_UNAVAILABLE),
        ).fetchone()
        if flag is not None:
            keep = False
            if exclude_head is not None:
                match = _PROOF_FLAG_HEAD.search(str(flag["detail"] or ""))
                if match is not None:
                    keep = _same_head(match.group(1), exclude_head)
                elif _has_table(connection, "jobs"):
                    latest = connection.execute(
                        """
                        SELECT head FROM jobs
                        WHERE lower(repo) = ? AND ticket_id = ? AND action = ?
                        ORDER BY created_at DESC, rowid DESC LIMIT 1
                        """,
                        (*key, MAIN_FIX_PROOF_UNAVAILABLE),
                    ).fetchone()
                    keep = latest is not None and _same_head(latest["head"], exclude_head)
            if not keep:
                connection.execute(
                    "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, MAIN_FIX_PROOF_UNAVAILABLE),
                )
    if clear_read_error and _has_table(connection, "ci_fresh_runs"):
        if exclude_head is None:
            connection.execute(
                """
                DELETE FROM ci_fresh_runs
                WHERE repo = ? AND ticket_id = ? AND trigger = ?
                """,
                (*key, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
            )
        else:
            rows = connection.execute(
                """
                SELECT head FROM ci_fresh_runs
                WHERE repo = ? AND ticket_id = ? AND trigger = ?
                """,
                (*key, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
            ).fetchall()
            for row in rows:
                stored = str(row["head"] or "")
                if not _same_head(stored, exclude_head):
                    connection.execute(
                        """
                        DELETE FROM ci_fresh_runs
                        WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                        """,
                        (*key, stored, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
                    )


def delete_resolved_main_fix_proof_wakes(connection: sqlite3.Connection) -> None:
    if (
        not _has_table(connection, "jobs")
        or not _has_table(connection, "driver_inbox")
        or not _has_table(connection, "ticket_state")
        or not _has_table(connection, "needs_attention")
        or "pull_state" not in _columns(connection, "driver_inbox")
    ):
        return
    rows = connection.execute(
        """
        SELECT driver_inbox.job_id, jobs.repo, jobs.ticket_id, jobs.head, jobs.detail,
               ticket_state.workflow_state
        FROM driver_inbox
        JOIN jobs ON jobs.id = driver_inbox.job_id
        JOIN ticket_state
          ON ticket_state.repo = lower(jobs.repo)
         AND ticket_state.ticket_id = jobs.ticket_id
        WHERE driver_inbox.pull_state = 'queued'
          AND jobs.action = ?
        """,
        (MAIN_FIX_PROOF_UNAVAILABLE,),
    ).fetchall()
    if not rows:
        return
    stale_ids: list[str] = []
    for row in rows:
        if row["workflow_state"] in TERMINAL_STATES:
            stale_ids.append(str(row["job_id"]))
            continue
        flag = connection.execute(
            "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
            (str(row["repo"]).lower(), str(row["ticket_id"]), MAIN_FIX_PROOF_UNAVAILABLE),
        ).fetchone()
        if flag is None:
            stale_ids.append(str(row["job_id"]))
            continue
        flag_detail = str(flag["detail"] or "")
        head = row["head"]
        if isinstance(head, str) and len(head) >= 12 and head[:12] not in flag_detail:
            stale_ids.append(str(row["job_id"]))
            continue
        job_detail = _wake_detail_text(row["detail"])
        if job_detail is not None and job_detail != flag_detail:
            stale_ids.append(str(row["job_id"]))
    if stale_ids:
        marks = ", ".join("?" for _ in stale_ids)
        connection.execute(
            f"DELETE FROM driver_inbox WHERE pull_state = 'queued' AND job_id IN ({marks})",
            tuple(stale_ids),
        )
