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
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import get_args
from urllib.parse import quote

from lib import qa_evidence

from lib.brief.qa import AFTER_SCREENSHOT, PASS_OUTPUT, design_ref_ok
from lib.dashboard import _id_parts, _qa_agent_url
from lib.dashboard_telemetry import _text
from lib.dispatch.schema import QA_LANE_STATES
from lib.factory_md import _SKILL
from lib.job_detail import as_object, load_row
from lib.qa_cloud import (
    FALLBACK_METHODS,
    LANE_STATUSES,
    LOCAL_DOCKER_RUNNER,
    SCENARIO_RESULTS,
    Cause,
    SliceKind,
    checkpoint_keys,
    qa_id,
    save_name,
)
from lib.qa_storage import RESULT_NAME

REASON_LIMIT = 200
RULED_BY_LIMIT = 64
RULING_REASON_LIMIT = 300
DOCTOR_LIMIT = 300
METHOD_LIMIT = 64
CRITERION_LIMIT = 32
DESIGN_REFS_MAX = 12
NOT_LIVE_MAX = 20
STEPS_LIMIT = 600
PACK_LIMIT = 64
SAVE_MAX = 20
OBSERVED_LIMIT = 1000
FINDING_LIMIT = 600
FINDINGS_MAX = 12
REPEATS_MAX = 10
PATH_LIMIT = 200
LANE_FILES_MAX = 200
MISMATCH_RANK = {"sha256": 4, "size": 3, "missing": 2, "invalid network.json": 1, "bad path": 0}

_SHA = re.compile(r"[0-9a-f]{7,40}")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_CRITERION = re.compile(r"ac-[1-9][0-9]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_LANE_KINDS = frozenset(get_args(SliceKind))
_LANE_STATES = frozenset(QA_LANE_STATES)
_LANE_STATUSES = frozenset(LANE_STATUSES)
_FALLBACK_METHODS = frozenset(FALLBACK_METHODS)
_QA_ID = re.compile(r"qa-[1-9][0-9]{0,8}")
_SLICE_SCENARIO = re.compile(r"s-[1-9][0-9]{0,8}")
_SCENARIO_RESULTS = frozenset(SCENARIO_RESULTS)
_CAUSES = frozenset(get_args(Cause))
_FINDING_TAGS = frozenset(("[blocking]", "[follow-up]"))


Inventory = dict[int, list[dict[str, object]] | None]


def read_qa_run_detail(
    connection: sqlite3.Connection, run_id: str, *, evidence_root: Path | None = None
) -> dict | None:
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
    lanes = _lane_rows(connection, run_id, tables)
    inventory = _inventory(evidence_root, run_id, row.get("evidence_dir"), lanes)
    return {
        "run": _id_parts(run_id),
        "repo": row["repo"],
        "ticket_id": row["ticket_id"],
        "pr_number": _positive_int(detail.get("pr_number")),
        "round": row["round"],
        "head_sha_short": _short_sha(row["head"]),
        "head_parts": _sha_parts(row["head"]),
        "base_sha_short": _short_sha(detail.get("base_commit")),
        "state": row["state"],
        "verdict": row["result"],
        "cause": row["cause"],
        "arm": row["arm"] if isinstance(row["arm"], str) else None,
        "has_comment": row["comment_id"] is not None,
        "reason": _scrub(row["reason"], REASON_LIMIT),
        "ruling": row["ruling"],
        "ruled_by": _scrub(row["ruled_by"], RULED_BY_LIMIT),
        "ruled_at": row["ruled_at"],
        "ruling_reason": _scrub(row["ruling_reason"], RULING_REASON_LIMIT),
        "ruling_request": row.get("ruling_request"),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "design_refs": _design_refs(detail.get("design_refs")),
        "not_live": _not_live(detail.get("not_live")),
        "scenarios": _scenarios(detail, lanes, inventory),
        "lanes": [_lane(lane, inventory.get(lane["lane_no"])) for lane in lanes],
    }


def _inventory(
    evidence_root: Path | None, run_id: str, evidence_dir: object, lanes: list[dict[str, object]]
) -> Inventory:
    if evidence_root is None:
        return {}
    with qa_evidence.open_run_evidence(evidence_root, run_id, evidence_dir) as run_fd:
        if run_fd is None:
            return {}
        return {lane_no: _lane_files(run_fd, run_id, lane_no) for lane_no in {lane["lane_no"] for lane in lanes}}


def _lane_files(run_fd: int, run_id: str, lane_no: object) -> list[dict[str, object]] | None:
    with qa_evidence.open_lane_dir(run_fd, lane_no) as lane_fd:
        manifest = None if lane_fd is None else qa_evidence.read_confined_json(lane_fd, qa_evidence.MANIFEST_NAME)
        if manifest is None:
            return None
        listed = manifest.get("files")
        mismatches = _mismatches(manifest)
        entries: list[dict[str, object]] = []
        seen: set[tuple[str, ...]] = set()
        for item in listed if isinstance(listed, list) else ():
            if len(entries) >= LANE_FILES_MAX:
                break
            parts = _safe_parts(item.get("path") if isinstance(item, dict) else None)
            if parts is None or parts == (RESULT_NAME,) or parts in seen:
                continue
            seen.add(parts)
            on_disk = qa_evidence.confined_file_size(lane_fd, parts)
            size = item.get("size")
            reason = mismatches.get(parts)
            entries.append({
                "path": "/".join(parts),
                "url": f"/qa/runs/{run_id}/lane-{lane_no}/" + "/".join(quote(part, safe="") for part in parts),
                "lane_no": lane_no,
                "kind": qa_evidence.kind(PurePosixPath(*parts)),
                "size": size if type(size) is int and size >= 0 else on_disk or 0,
                "exists": on_disk is not None,
                "hash_ok": reason is None,
                "mismatch_reason": reason,
            })
        return entries


def _mismatches(manifest: dict[str, object]) -> dict[tuple[str, ...], str]:
    listed = manifest.get("mismatches")
    reasons: dict[tuple[str, ...], str] = {}
    for item in listed if isinstance(listed, list) else ():
        if not isinstance(item, dict):
            continue
        reason = item.get("reason")
        parts = _safe_parts(item.get("path"))
        if not isinstance(reason, str) or reason not in MISMATCH_RANK or parts is None:
            continue
        if parts not in reasons or MISMATCH_RANK[reason] > MISMATCH_RANK[reasons[parts]]:
            reasons[parts] = reason
    return reasons


def _safe_parts(path: object) -> tuple[str, ...] | None:
    if not isinstance(path, str) or not 0 < len(path) <= PATH_LIMIT:
        return None
    parts = tuple(path.split("/"))
    if any(not part or part.startswith(".") or "\\" in part or _CONTROL.search(part) for part in parts):
        return None
    return parts


def _file_scenario(entry: dict[str, object]) -> str | None:
    folder, *rest = str(entry["path"]).split("/")
    if not rest:
        return None
    if _QA_ID.fullmatch(folder):
        return folder
    return qa_id(folder) if _SLICE_SCENARIO.fullmatch(folder) else None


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


def _sha_parts(value: object) -> list[str] | None:
    return [value[:20], value[20:]] if isinstance(value, str) and _FULL_SHA.fullmatch(value) else None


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


def _lane_rows(connection: sqlite3.Connection, run_id: str, tables: set[str]) -> list[dict[str, object]]:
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
    return [dict(zip(columns, found)) for found in cursor.fetchall()]


def _scenarios(
    detail: dict[str, object], lanes: list[dict[str, object]], inventory: Inventory
) -> list[dict[str, object]]:
    live = detail.get("live")
    if not isinstance(live, list):
        return []
    new = detail.get("new")
    new_ids = {item for item in new if isinstance(item, str)} if isinstance(new, list) else set()
    latest = {lane["slice"]: lane for lane in sorted(lanes, key=lambda row: (row["slice"], row["attempt"]))}
    asked: dict[str, object] = {}
    head: dict[str, dict] = {}
    base: dict[str, tuple[str, dict]] = {}
    for lane in latest.values():
        kind = lane["kind"]
        if kind == "head":
            for item in _lane_scenarios(lane["scenarios"]):
                asked.setdefault(item, lane["lane_no"])
        if lane["state"] != "reported":
            continue
        reported = _json_object(lane["result"]).get("scenarios")
        for item in reported if isinstance(reported, list) else ():
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                if kind == "head":
                    head[qa_id(item["id"])] = item
                else:
                    base[qa_id(item["id"])] = (kind, item)
    files: dict[str, list[dict[str, object]]] = {}
    for lane in sorted(latest.values(), key=lambda row: (row["kind"] != "head", row["lane_no"])):
        for entry in inventory.get(lane["lane_no"]) or ():
            scenario_id = _file_scenario(entry)
            if scenario_id is not None:
                files.setdefault(scenario_id, []).append(entry)
    entries = []
    seen: set[str] = set()
    for item in live:
        if not isinstance(item, dict):
            continue
        scenario_id = item.get("id")
        if not isinstance(scenario_id, str) or not _QA_ID.fullmatch(scenario_id) or scenario_id in seen:
            continue
        seen.add(scenario_id)
        reported = head.get(scenario_id, {})
        base_kind, base_reported = base.get(scenario_id, (None, {}))
        entries.append({
            "id": scenario_id,
            "criterion": _criterion(item.get("criterion")),
            "steps": _scrub(item.get("steps"), STEPS_LIMIT),
            "pass_test": _scrub(item.get("passes"), STEPS_LIMIT),
            "pack": _pack(item.get("pack")),
            "save": _save(item.get("saves")),
            "is_new": scenario_id in new_ids,
            "asked_lane_no": asked.get(scenario_id),
            "result": _enum_or_none(reported.get("result"), _SCENARIO_RESULTS),
            "cause": _enum_or_none(reported.get("cause"), _CAUSES),
            "repeats": _repeats(reported.get("repeats")),
            "observed": _scrub(reported.get("observed"), OBSERVED_LIMIT),
            "findings": _findings(reported.get("findings")),
            "base_result": _enum_or_none(base_reported.get("result"), _SCENARIO_RESULTS),
            "base_kind": base_kind,
            "files": files.get(scenario_id, []),
        })
    return entries


def _criterion(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= CRITERION_LIMIT and _CRITERION.fullmatch(value):
        return value
    return None


def _pack(value: object) -> str | None:
    return "none" if value is None or value == "" else _scrub(value, PACK_LIMIT)


def _save(value: object) -> list[str]:
    phrases = value[:SAVE_MAX] if isinstance(value, list) else []
    named = [name for name in (save_name(item) for item in phrases if isinstance(item, str)) if name]
    return list(dict.fromkeys([*named, AFTER_SCREENSHOT, PASS_OUTPUT]))


def _repeats(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= REPEATS_MAX else None


def _findings(value: object) -> list[dict[str, str | None]]:
    if not isinstance(value, list):
        return []
    tagged = (item for item in value if isinstance(item, dict) and _enum_or_none(item.get("tag"), _FINDING_TAGS))
    return [
        {
            "tag": item["tag"],
            "steps": _scrub(item.get("steps"), FINDING_LIMIT),
            "expected": _scrub(item.get("expected"), FINDING_LIMIT),
            "observed": _scrub(item.get("observed"), FINDING_LIMIT),
        }
        for item in islice(tagged, FINDINGS_MAX)
    ]


def _feed(row: dict[str, object]) -> str | None:
    if row["runner"] == LOCAL_DOCKER_RUNNER:
        return "replay" if row["t_has_browser"] == 1 else None
    return "checkpoints" if row["t_has_browser"] == 1 or _qa_agent_url(row["agent_url"]) else None


def _lane(row: dict[str, object], files: list[dict[str, object]] | None) -> dict[str, object]:
    result = _json_object(row["result"])
    scenarios = _lane_scenarios(row["scenarios"])
    feed = _feed(row)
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
        "scenarios": scenarios,
        "has_stream": isinstance(row["t_replay_dir"], str) and bool(row["t_replay_dir"]),
        "has_browser": row["t_has_browser"] == 1,
        "feed": feed,
        "checkpoint_keys": checkpoint_keys(row["lane_id"], scenarios)
        if feed == "checkpoints" and isinstance(row["lane_id"], str) else {},
        "elapsed_seconds": _elapsed_seconds(row["t_elapsed_seconds"], row["started_at"], row["finished_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "status": _enum_or_none(result.get("status"), _LANE_STATUSES),
        "method": _method(result.get("method")),
        "boot_seconds": _non_negative_float(result.get("boot_seconds")),
        "doctor": _scrub(result.get("doctor"), DOCTOR_LIMIT),
        "manifest_present": files is not None,
        "files": [entry for entry in files or () if _file_scenario(entry) is None],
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
