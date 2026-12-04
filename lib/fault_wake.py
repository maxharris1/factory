import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Literal, NamedTuple

from lib.dashboard import LOG_TAIL_BYTES, RAW_LINE_LIMIT, read_log_tail
from lib.dashboard_cli import poll_log
from lib.heal import stamp
from lib.orchestrator_pull import ensure_inbox_columns
from lib.queue import JobRequest, SQLiteJobQueue, _columns, _has_table
from lib.redact_output import redact_output


_OPEN_JOB = "j.state IN ('queued', 'running')"
_OPEN_PULL = f"COALESCE(i.pull_state IN ('queued', 'claimed', 'acked'), {_OPEN_JOB})"
_PULL_JOIN = "LEFT JOIN driver_inbox i ON i.job_id = j.id"


class FaultOutcome(NamedTuple):
    result: Literal["applied", "refused"]
    error: str | None
    wake_job_id: str | None


def read_open_faults(
    connection: sqlite3.Connection, repo: str | Callable[[], str | None] | None,
) -> dict[tuple[str, str | None], str]:
    """Map open fault selectors to their UTC hand-off times without migrating the inbox."""
    if not _has_table(connection, "jobs"):
        return {}
    pull = "pull_state" in _columns(connection, "driver_inbox")
    open_jobs = (
        f"FROM jobs j {_PULL_JOIN if pull else ''} "
        f"WHERE j.action = 'fault-to-driver' AND {_OPEN_PULL if pull else _OPEN_JOB}"
    )
    if callable(repo):
        if not connection.execute(f"SELECT 1 {open_jobs} LIMIT 1").fetchone():
            return {}
        repo = repo()
    if repo is None:
        return {}

    rows = connection.execute(
        f"""
        SELECT CASE WHEN json_valid(j.detail) THEN json_extract(j.detail, '$.fault') END,
               CASE WHEN json_valid(j.detail) THEN json_extract(j.detail, '$.device') END,
               j.ticket_id, j.created_at
        {open_jobs} AND lower(j.repo) = lower(?)
        ORDER BY j.created_at
        """, (repo,),
    )
    faults: dict[tuple[str, str | None], str] = {}
    for fault, device, ticket_id, created_at in rows:
        if (isinstance(fault, str) and (device is None or isinstance(device, str))
                and ticket_id == _fault_ticket_id(fault, device)):
            faults.setdefault((fault, device), stamp(created_at))
    return faults


def _fault_ticket_id(fault: str, device: str | None) -> str:
    return f"fault@{fault}:{device or 'all'}"


def _recent_log(db: Path, device: str | None) -> list[str]:
    try:
        lines = read_log_tail(poll_log(db, None), lines=LOG_TAIL_BYTES, line_limit=LOG_TAIL_BYTES)
    except FileNotFoundError:
        return []
    safe = redact_output("\n".join(lines)).splitlines()
    if device is not None:
        identifier = re.compile(rf"(?<![\w-]){re.escape(device)}(?![\w-])")
        safe = [line for line in safe if identifier.search(line)]
    return [line if len(line) <= RAW_LINE_LIMIT else "[long line omitted]" for line in safe[-40:]]


def hand_fault(
    queue: SQLiteJobQueue, repo: str, *, request_id: str, fault: str, device: str | None = None,
    text: str, actor: str,
) -> FaultOutcome:
    request = JobRequest(
        repo=repo, ticket_id=_fault_ticket_id(fault, device), action="fault-to-driver", recipient="grok",
        source_comment_id=f"owner-fault:{request_id}", timeout_seconds=24 * 60 * 60,
    )
    while (outcome := _record_fault_if_ready(queue, request, device)) is None:
        by = redact_output(actor)
        safe_text = redact_output(text)
        scope = f" on {device}" if device is not None else ""
        detail = {
            "fault": fault, "device": device, "text": safe_text, "log": _recent_log(queue.path, device),
            "by": by, "detail": redact_output(f"{by} handed the {fault} fault{scope} to the driver: {safe_text}"),
        }
        request = replace(request, detail=json.dumps(detail, sort_keys=True))
    return outcome


def _record_fault_if_ready(queue: SQLiteJobQueue, request: JobRequest, device: str | None) -> FaultOutcome | None:
    key = request.source_comment_id
    with queue.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fault_wake_receipts "
            "(request_id TEXT PRIMARY KEY, result TEXT NOT NULL, error TEXT, wake_job_id TEXT)"
        )
        receipt = conn.execute(
            "SELECT result, error, wake_job_id FROM fault_wake_receipts WHERE request_id = ?", (key,)
        ).fetchone()
        if receipt is not None:
            return FaultOutcome(*receipt)

        ensure_inbox_columns(conn)
        existing = conn.execute(
            f"""
            SELECT 1 FROM jobs j {_PULL_JOIN}
            WHERE lower(j.repo) = lower(?) AND j.ticket_id = ? AND j.action = 'fault-to-driver'
              AND json_extract(j.detail, '$.device') IS ?
              AND {_OPEN_PULL}
            LIMIT 1
            """, (request.repo, request.ticket_id, device),
        ).fetchone()
        if existing:
            outcome = FaultOutcome("refused", "already-handed", None)
        elif request.detail is None:
            return None
        else:
            job = queue.enqueue_in_transaction(conn, request, dedupe_key=key)
            outcome = FaultOutcome("applied", None, job.id)
        conn.execute(
            "INSERT INTO fault_wake_receipts (request_id, result, error, wake_job_id) VALUES (?, ?, ?, ?)",
            (key, *outcome),
        )
        return outcome
