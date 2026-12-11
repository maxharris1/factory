"""One QA run's detail, read from SQLite for the run page.

Every free-text field written by an agent or a person is untrusted: it is
redacted, cut at the first host path, stripped of control characters and
capped. A value of the wrong type reads as `None` (or is dropped from a list)
rather than raising.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import get_args

from lib.brief.qa import design_ref_ok
from lib.dashboard import _id_parts, _qa_agent_url
from lib.dashboard_telemetry import _text
from lib.dispatch.schema import QA_LANE_STATES
from lib.factory_md import _SKILL
from lib.job_detail import as_object, load_row
from lib.qa_cloud import FALLBACK_METHODS, LANE_STATUSES, SliceKind

REASON_LIMIT = 200
RULED_BY_LIMIT = 64
RULING_REASON_LIMIT = 300
DOCTOR_LIMIT = 300
METHOD_LIMIT = 64
CRITERION_LIMIT = 32
DESIGN_REFS_MAX = 12
NOT_LIVE_MAX = 20

_SHA = re.compile(r"[0-9a-f]{7,40}")
_CRITERION = re.compile(r"ac-[1-9][0-9]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_LANE_KINDS = frozenset(get_args(SliceKind))
_LANE_STATES = frozenset(QA_LANE_STATES)
_LANE_STATUSES = frozenset(LANE_STATUSES)
_FALLBACK_METHODS = frozenset(FALLBACK_METHODS)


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
        "lanes": _lanes(connection, run_id, tables),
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


def _lanes(connection: sqlite3.Connection, run_id: str, tables: set[str]) -> list[dict[str, object]]:
    if "qa_lanes" not in tables:
        return []
    telemetry = (
        {str(row[1]) for row in connection.execute("PRAGMA table_info(job_telemetry)")}
        if "job_telemetry" in tables
        else set()
    )
    has_telemetry = "job_id" in telemetry
    t_cols = ", ".join(
        f"t.{col} AS t_{col}" if has_telemetry and col in telemetry else f"NULL AS t_{col}"
        for col in ("replay_dir", "has_browser", "elapsed_seconds")
    )
    join = "LEFT JOIN job_telemetry AS t ON t.job_id = l.lane_id" if has_telemetry else ""
    cursor = connection.execute(
        f"SELECT l.*, {t_cols} FROM qa_lanes AS l {join} "
        "WHERE l.run_id = ? ORDER BY l.lane_no, l.attempt, l.rowid",
        (run_id,),
    )
    columns = [column[0] for column in cursor.description]
    return [_lane(dict(zip(columns, found))) for found in cursor.fetchall()]


def _lane(row: dict[str, object]) -> dict[str, object]:
    result = _json_object(row["result"])
    return {
        "lane": _id_parts(row["lane_id"]) if isinstance(row["lane_id"], str) else None,
        "lane_no": row["lane_no"],
        "slice": row["slice"],
        "attempt": row["attempt"],
        "kind": _enum_or_none(row["kind"], _LANE_KINDS),
        "commit_short": _short_sha(row["commit_sha"]),
        "base_commit_short": _short_sha(row["base_commit"]),
        "runner": row["runner"],
        "state": _enum_or_none(row["state"], _LANE_STATES),
        "reason": _scrub(row["reason"], REASON_LIMIT),
        "agent_url": _qa_agent_url(row["agent_url"]),
        "scenarios": _lane_scenarios(row["scenarios"]),
        "has_stream": isinstance(row["t_replay_dir"], str) and bool(row["t_replay_dir"]),
        "has_browser": row["t_has_browser"] == 1,
        "elapsed_seconds": _elapsed_seconds(row["t_elapsed_seconds"], row["started_at"], row["finished_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "status": _enum_or_none(result.get("status"), _LANE_STATUSES),
        "method": _method(result.get("method")),
        "boot_seconds": _non_negative_float(result.get("boot_seconds")),
        "doctor": _scrub(result.get("doctor"), DOCTOR_LIMIT),
    }


def _json_value(value: object) -> object:
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def _json_object(value: object) -> dict[str, object]:
    parsed = _json_value(value)
    return parsed if isinstance(parsed, dict) else {}


def _lane_scenarios(value: object) -> list[str]:
    parsed = _json_value(value)
    return [item for item in parsed if isinstance(item, str)] if isinstance(parsed, list) else []


def _enum_or_none(value: object, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _method(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if value in _FALLBACK_METHODS or (len(value) <= METHOD_LIMIT and _SKILL.fullmatch(value)):
        return value
    return None


def _non_negative_float(value: object) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return 0.0 if value == 0 else float(value)


def _elapsed_seconds(telemetry_elapsed: object, started_at: object, finished_at: object) -> float | None:
    direct = _non_negative_float(telemetry_elapsed)
    if direct is not None:
        return direct
    if (
        type(started_at) in (int, float)
        and type(finished_at) in (int, float)
        and math.isfinite(started_at)
        and math.isfinite(finished_at)
    ):
        return max(0.0, float(finished_at) - float(started_at))
    return None
