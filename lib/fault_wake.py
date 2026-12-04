"""Hand one open machine fault to the factory driver."""

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Literal, NamedTuple

from lib.dashboard import LOG_TAIL_BYTES, RAW_LINE_LIMIT, read_log_tail
from lib.dashboard_cli import poll_log
from lib.orchestrator_pull import ensure_inbox_columns
from lib.queue import JobRequest, SQLiteJobQueue
from lib.redact_output import redact_output


class FaultOutcome(NamedTuple):
    result: Literal["applied", "refused"]
    error: str | None
    wake_job_id: str | None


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
        repo=repo, ticket_id=f"fault@{fault}:{device or 'all'}", action="fault-to-driver", recipient="grok",
        source_comment_id=f"owner-fault:{request_id}", timeout_seconds=24 * 60 * 60,
    )
    while (outcome := _record_fault(queue, request, device)) is None:
        by = redact_output(actor)
        safe_text = redact_output(text)
        scope = f" on {device}" if device is not None else ""
        detail = {
            "fault": fault, "device": device, "text": safe_text, "log": _recent_log(queue.path, device),
            "by": by, "detail": redact_output(f"{by} handed the {fault} fault{scope} to the driver: {safe_text}"),
        }
        request = replace(request, detail=json.dumps(detail, sort_keys=True))
    return outcome


def _record_fault(queue: SQLiteJobQueue, request: JobRequest, device: str | None) -> FaultOutcome | None:
    """Return None when a new wake needs evidence before it can be recorded."""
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
            """
            SELECT 1 FROM jobs j LEFT JOIN driver_inbox i ON i.job_id = j.id
            WHERE lower(j.repo) = lower(?) AND j.ticket_id = ? AND j.action = 'fault-to-driver'
              AND json_extract(j.detail, '$.device') IS ?
              AND COALESCE(i.pull_state IN ('queued', 'claimed', 'acked'), j.state IN ('queued', 'running'))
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
