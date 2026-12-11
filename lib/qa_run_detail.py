"""One QA run's detail, read from SQLite for the run page.

Every free-text field written by an agent or a person is untrusted: it is
redacted, cut at the first host path, stripped of control characters and
capped. A value of the wrong type reads as `None` (or is dropped from a list)
rather than raising.
"""

from __future__ import annotations

import re
import sqlite3

from lib.brief.qa import design_ref_ok
from lib.dashboard import _id_parts
from lib.dashboard_telemetry import _text
from lib.job_detail import as_object, load_row

REASON_LIMIT = 200
RULED_BY_LIMIT = 64
RULING_REASON_LIMIT = 300
CRITERION_LIMIT = 32
DESIGN_REFS_MAX = 12
NOT_LIVE_MAX = 20

_SHA = re.compile(r"[0-9a-f]{7,40}")
_CRITERION = re.compile(r"ac-[1-9][0-9]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def read_qa_run_detail(connection: sqlite3.Connection, run_id: str) -> dict | None:
    if not isinstance(run_id, str) or _id_parts(run_id) is None:
        return None
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "qa_runs" not in tables:
        return None
    cursor = connection.execute("SELECT * FROM qa_runs WHERE run_id = ?", (run_id,))
    found = cursor.fetchone()
    if found is None:
        return None
    row = dict(zip([column[0] for column in cursor.description], found))
    detail = _job_detail(connection, row["job_id"]) if "jobs" in tables else {}
    return {
        "run": _id_parts(run_id),
        "repo": row["repo"],
        "ticket_id": row["ticket_id"],
        "pr_number": _positive_int(detail.get("pr_number")),
        "round": row["round"],
        "head_sha_short": _short_sha(row["head"]),
        "base_sha_short": _short_sha(detail.get("base_commit")),
        "state": row["state"],
        "verdict": row["result"],
        "cause": row["cause"],
        "reason": _scrub(row["reason"], REASON_LIMIT),
        "ruling": row["ruling"],
        "ruled_by": _scrub(row["ruled_by"], RULED_BY_LIMIT),
        "ruled_at": row["ruled_at"],
        "ruling_reason": _scrub(row["ruling_reason"], RULING_REASON_LIMIT),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "design_refs": _design_refs(detail.get("design_refs")),
        "not_live": _not_live(detail.get("not_live")),
    }


def _job_detail(connection: sqlite3.Connection, job_id: object) -> dict[str, object]:
    if not isinstance(job_id, str):
        return {}
    found = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if found is None or not isinstance(found[0], str):
        return {}
    try:
        return as_object(load_row(connection, job_id, found[0])) or {}
    except (ValueError, OSError):
        return {}


def _scrub(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return _text(_CONTROL.sub(" ", value), limit, hide_paths=True) or None


def _short_sha(value: object) -> str | None:
    return value[:12] if isinstance(value, str) and _SHA.fullmatch(value) else None


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _design_refs(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [ref for ref in value[:DESIGN_REFS_MAX] if isinstance(ref, str) and design_ref_ok(ref)]


def _not_live(value: object) -> list[dict[str, str | None]]:
    if not isinstance(value, list):
        return []
    entries = []
    for item in value[:NOT_LIVE_MAX]:
        if not isinstance(item, dict):
            continue
        criterion = item.get("criterion")
        if not isinstance(criterion, str) or len(criterion) > CRITERION_LIMIT or not _CRITERION.fullmatch(criterion):
            continue
        entries.append({"criterion": criterion, "reason": _scrub(item.get("reason"), REASON_LIMIT)})
    return entries
