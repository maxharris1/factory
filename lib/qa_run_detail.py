"""One QA run's detail, read from SQLite for the run page.

Every free-text field written by an agent or a person is untrusted: it is
redacted, cut at the first host path, stripped of control characters and
capped. A value of the wrong type reads as `None` (or is dropped from a list)
rather than raising.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat
import time
from contextlib import nullcontext
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import get_args
from urllib.parse import quote

from lib import qa_cloud, qa_evidence, qa_exploration
from lib.brief.qa import AFTER_SCREENSHOT, PASS_OUTPUT, Scenario as LaneScenario, design_ref_ok
from lib.dashboard import _id_parts, _qa_agent_url
from lib.dashboard_telemetry import HARNESSES, _text
from lib.design_contract import is_private_link
from lib.dispatch.schema import QA_LANE_STATES
from lib.factory_md import QA_RUNNERS, _SKILL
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
from lib.queue import JOB_ATTEMPTS, QA_RECOVERY_ATTEMPT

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
REPLAY_STEPS_MAX = 20
UNAVAILABLE_ARTIFACTS_MAX = 20
EXPLORATION_FINDINGS_MAX = qa_exploration.MAX_ACTIONS
EXPLORATION_STEPS_MAX = 20
EXPLORATION_ARTIFACTS_MAX = 12
VISUAL_TARGET_LIMIT = 128
ENV_CAPS_MAX = 16
ENV_LANES_MAX = 16
MISMATCH_RANK = {"sha256": 4, "size": 3, "missing": 2, "invalid network.json": 1, "bad path": 0}

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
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
_RUN_SCOPES = frozenset(("full", "targeted", "smoke", "none"))
_RUNNERS = frozenset((*QA_RUNNERS, qa_cloud.GEMINI_TRIAL_RUNNER))
_MOVE_STAGES = frozenset(("claim", "launch"))
_MOVE_REASONS = {
    "launch-usage-limit": "usage-limit",
    "shared-account-limit": "usage-limit",
    "launch-outage": "unavailable",
    "circuit-open": "unavailable",
    "backoff": "unavailable",
    "capacity": "busy",
    "paused": "paused",
    "unconfigured": "not-set-up",
    "unregistered": "not-set-up",
    "trial-refused": "not-set-up",
}
_FIDELITIES = frozenset(("exact", "adaptive", "directional"))
_VISUAL_COMPARISONS = frozenset(("compared", "unavailable"))
_VISUAL_DRIFTS = frozenset(("none", "advisory", "beyond-tolerance"))
_MANIFEST_ORIGINS = frozenset(("dispatched", "rehearsal"))
_CAPABILITY_STATUSES = frozenset(("measured", "unavailable", "unverified", "inapplicable"))
_EXPLORATION_DIR = "exploration"
_EXPLORATION_FILE = "exploration.json"


@dataclass(frozen=True)
class _RunStanding:
    standing: str
    current_proof: bool
    reason: str | None
    superseded_by_head_short: str | None
    pruned: bool
    retention_expired: bool


@dataclass(frozen=True)
class DbProofState:
    state: str | None
    ruling: object
    ruled_at: object
    head: object
    evidence_dir: object
    bucket_deleted_at: object
    standing: _RunStanding
    retention_expiry: float | None
    lane_commits: tuple[tuple[object, ...], ...]


@dataclass(frozen=True)
class _FileRecord:
    entry: dict[str, object]
    on_disk: bool
    expired: bool
    pruned: bool
    mismatch_reason: str | None


@dataclass(frozen=True)
class _ExplorationRead:
    lane_summary: dict[str, object]
    findings: list[dict[str, object]]


@dataclass(frozen=True)
class _LaneInventory:
    manifest_present: bool
    manifest_expired: bool
    files: list[_FileRecord]
    exploration: _ExplorationRead | None


@dataclass(frozen=True)
class _EvidenceStore:
    root_attached: bool
    run_folder_available: bool
    lanes: dict[int, _LaneInventory]
    exploration: dict[int, _ExplorationRead]


Inventory = dict[int, list[dict[str, object]] | None]


def read_qa_run_detail(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    evidence_root: Path | None = None,
    current_head: str | None = None,
    now: float | None = None,
) -> dict | None:
    if not isinstance(run_id, str) or _id_parts(run_id) is None:
        return None
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "qa_runs" not in tables:
        return None
    cursor = connection.execute("SELECT rowid AS _rowid, * FROM qa_runs WHERE run_id = ?", (run_id,))
    found = cursor.fetchone()
    if found is None:
        return None
    row = dict(zip([column[0] for column in cursor.description], found))
    row_rowid = row.pop("_rowid")
    now_ts = time.time() if now is None else float(now)
    detail, timeout_seconds = _job_detail(connection, row["job_id"]) if "jobs" in tables else ({}, 0)
    lanes = _lane_rows(connection, run_id, tables)
    folder = (
        qa_evidence.open_run_evidence(evidence_root, run_id, row.get("evidence_dir"))
        if evidence_root is not None else nullcontext(None)
    )
    with folder as run_fd:
        pruned = row.get("bucket_deleted_at") is not None and qa_evidence.local_evidence(run_fd) != "files"
        standing = _run_standing(connection, row, row_rowid, tables, current_head, now_ts, pruned=pruned)
        store = _read_store(
            run_fd, run_id, detail, timeout_seconds // 60, lanes, standing, now_ts,
            root_attached=evidence_root is not None,
        )
    inventory: Inventory = {
        lane_no: [record.entry for record in lane_inv.files] if lane_inv.manifest_present else None
        for lane_no, lane_inv in store.lanes.items()
    }
    scenarios = _scenarios(detail, lanes, inventory)
    lane_views = [_lane(lane, inventory.get(lane["lane_no"])) for lane in lanes]
    evidence = _evidence_summary(row, detail, lanes, store, standing)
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
        "scenarios": scenarios,
        "lanes": lane_views,
        "route": _route(connection, row, detail, lanes, scenarios, tables),
        "evidence": evidence,
    }


def db_proof_state(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    now: float | None = None,
) -> DbProofState | None:
    if not isinstance(run_id, str) or _id_parts(run_id) is None:
        return None
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "qa_runs" not in tables:
        return None
    cursor = connection.execute("SELECT rowid AS _rowid, * FROM qa_runs WHERE run_id = ?", (run_id,))
    found = cursor.fetchone()
    if found is None:
        return None
    row = dict(zip([column[0] for column in cursor.description], found))
    row_rowid = row.pop("_rowid")
    now_ts = time.time() if now is None else float(now)
    retention_expiry = _retention_expiry_at(connection, row, tables)
    standing = _run_standing(
        connection, row, row_rowid, tables, None, now_ts, pruned=False, retention_expiry=retention_expiry
    )
    lane_commits: tuple[tuple[object, ...], ...] = ()
    if "qa_lanes" in tables:
        lane_commits = tuple(
            tuple(entry)
            for entry in connection.execute(
                "SELECT lane_no, slice, attempt, kind, state, commit_sha FROM qa_lanes "
                "WHERE run_id = ? ORDER BY lane_no, attempt, rowid",
                (run_id,),
            ).fetchall()
        )
    return DbProofState(
        state=row["state"] if isinstance(row.get("state"), str) else None,
        ruling=row.get("ruling"),
        ruled_at=row.get("ruled_at"),
        head=row.get("head"),
        evidence_dir=row.get("evidence_dir"),
        bucket_deleted_at=row.get("bucket_deleted_at"),
        standing=standing,
        retention_expiry=retention_expiry,
        lane_commits=lane_commits,
    )


def next_evidence_expiry(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    evidence_root: Path | None = None,
    now: float | None = None,
) -> float | None:
    if evidence_root is None or not isinstance(run_id, str) or _id_parts(run_id) is None:
        return None
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "qa_runs" not in tables or "qa_lanes" not in tables:
        return None
    cols = {str(col[1]) for col in connection.execute("PRAGMA table_info(qa_runs)")}
    ev_col = "evidence_dir" if "evidence_dir" in cols else "NULL AS evidence_dir"
    found = connection.execute(f"SELECT {ev_col} FROM qa_runs WHERE run_id = ?", (run_id,)).fetchone()
    if found is None:
        return None
    lane_nos = sorted({
        row[0]
        for row in connection.execute("SELECT DISTINCT lane_no FROM qa_lanes WHERE run_id = ?", (run_id,))
        if type(row[0]) is int
    })
    if not lane_nos:
        return None
    now_ts = time.time() if now is None else float(now)
    earliest: float | None = None
    with qa_evidence.open_run_evidence(evidence_root, run_id, found[0]) as run_fd:
        if run_fd is None:
            return None
        for lane_no in lane_nos:
            with qa_evidence.open_lane_dir(run_fd, lane_no) as lane_fd:
                manifest = None if lane_fd is None else qa_evidence.read_confined_json(lane_fd, qa_evidence.MANIFEST_NAME)
            if manifest is None:
                continue
            earliest = _earlier_future(earliest, manifest.get("expires_at"), now_ts)
            listed = manifest.get("files")
            seen: set[tuple[str, ...]] = set()
            for item in listed if isinstance(listed, list) else ():
                parts = _safe_parts(item.get("path") if isinstance(item, dict) else None)
                if parts is None or parts == (RESULT_NAME,):
                    continue
                if parts[0] != _EXPLORATION_DIR and (len(seen) >= LANE_FILES_MAX or parts in seen):
                    continue
                seen.add(parts)
                earliest = _earlier_future(earliest, item.get("expires_at"), now_ts)
    return earliest


def _earlier_future(current: float | None, candidate: object, now: float) -> float | None:
    ts = _finite_timestamp(candidate)
    if ts is None or ts <= now:
        return current
    return ts if current is None or ts < current else current


def _finite_timestamp(value: object) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _run_standing(
    connection: sqlite3.Connection,
    row: dict[str, object],
    row_rowid: object,
    tables: set[str],
    current_head: str | None,
    now: float,
    *,
    pruned: bool,
    retention_expiry: float | None = None,
) -> _RunStanding:
    deadline = _retention_expiry_at(connection, row, tables) if retention_expiry is None else retention_expiry
    retention_expired = deadline is not None and now >= deadline
    state = row.get("state")
    if state == "cancelled":
        return _RunStanding("cancelled", False, "run was cancelled", None, pruned, retention_expired)
    if state in ("queued", "running"):
        return _RunStanding("pending", False, "run has not reported yet", None, pruned, retention_expired)
    if state == "stale":
        return _RunStanding("superseded", False, "run marked stale", None, pruned, retention_expired)
    if isinstance(current_head, str) and current_head and row.get("head") != current_head:
        return _RunStanding(
            "superseded",
            False,
            "head superseded by newer commit",
            _short_sha(current_head),
            pruned,
            retention_expired,
        )
    newer = _superseding_run(connection, row, row_rowid, tables)
    if newer is not None:
        head_changed = isinstance(newer, str) and newer != row.get("head")
        return _RunStanding(
            "superseded",
            False,
            "superseded by a newer head" if head_changed else "superseded by a newer QA run",
            _short_sha(newer) if head_changed else None,
            pruned,
            retention_expired,
        )
    if pruned:
        return _RunStanding("expired", False, "evidence pruned from storage", None, True, retention_expired)
    if retention_expired:
        return _RunStanding("expired", False, "evidence expired after retention window", None, False, True)
    if _sha_parts(row.get("head")) is None:
        return _RunStanding("unverified", False, "tested head is missing or invalid", None, False, False)
    return _RunStanding("current", True, None, None, False, False)


def _superseding_run(
    connection: sqlite3.Connection, row: dict[str, object], row_rowid: object, tables: set[str]
) -> str | None:
    started_at = row.get("started_at")
    if type(started_at) not in (int, float) or not math.isfinite(started_at) or type(row_rowid) is not int:
        return None
    repo, ticket_id, head = row.get("repo"), row.get("ticket_id"), row.get("head")
    newer_head = connection.execute(
        "SELECT head, started_at FROM qa_runs "
        "WHERE lower(repo) = lower(?) AND ticket_id = ? AND run_id != ? "
        "AND head != ? AND head != '' "
        "AND (started_at > ? OR (started_at = ? AND rowid > ?)) "
        "ORDER BY started_at DESC, rowid DESC LIMIT 1",
        (repo, ticket_id, row.get("run_id"), head, started_at, started_at, row_rowid),
    ).fetchone()
    waived_head: tuple[object, object] | None = None
    if "qa_waivers" in tables:
        waiver_cols = {str(col[1]) for col in connection.execute("PRAGMA table_info(qa_waivers)")}
        if {"repo", "ticket_id", "head", "waived_at"} <= waiver_cols:
            waived_head = connection.execute(
                "SELECT head, waived_at FROM qa_waivers "
                "WHERE lower(repo) = lower(?) AND ticket_id = ? AND head != ? AND head != '' AND waived_at > ? "
                "ORDER BY waived_at DESC, rowid DESC LIMIT 1",
                (repo, ticket_id, head, started_at),
            ).fetchone()
    if newer_head is not None or waived_head is not None:
        candidates = [
            (head_val, ts)
            for item in (newer_head, waived_head)
            if item is not None
            for head_val, ts in ((item[0], _finite_timestamp(item[1])),)
        ]
        best_head = max(candidates, key=lambda pair: pair[1] if pair[1] is not None else float("-inf"))[0]
        return best_head if isinstance(best_head, str) else ""
    rerun = connection.execute(
        "SELECT head FROM qa_runs "
        "WHERE lower(repo) = lower(?) AND ticket_id = ? AND arm = ? AND run_id != ? "
        "AND head = ? AND scope != 'none' AND state = 'reported' "
        "AND (started_at > ? OR (started_at = ? AND rowid > ?)) "
        "ORDER BY started_at DESC, rowid DESC LIMIT 1",
        (repo, ticket_id, row.get("arm"), row.get("run_id"), head, started_at, started_at, row_rowid),
    ).fetchone()
    if rerun is None:
        return None
    return rerun[0] if isinstance(rerun[0], str) else ""


def _retention_expiry_at(
    connection: sqlite3.Connection, row: dict[str, object], tables: set[str]
) -> float | None:
    if "ticket_state" not in tables:
        return None
    cols = {str(col[1]) for col in connection.execute("PRAGMA table_info(ticket_state)")}
    if not {"repo", "ticket_id", "workflow_state"} <= cols:
        return None
    closed_col = "closed_at" if "closed_at" in cols else "NULL AS closed_at"
    state_row = connection.execute(
        f"SELECT workflow_state, {closed_col} FROM ticket_state "
        "WHERE lower(repo) = lower(?) AND ticket_id = ? LIMIT 1",
        (row.get("repo"), row.get("ticket_id")),
    ).fetchone()
    if state_row is None or state_row[0] not in qa_evidence.CLOSED_STATES:
        return None
    closed_at: float | None = None
    if "ticket_transitions" in tables:
        trans_cols = {str(col[1]) for col in connection.execute("PRAGMA table_info(ticket_transitions)")}
        if {"repo", "ticket_id", "to_state", "at"} <= trans_cols:
            placeholders = ", ".join("?" for _ in qa_evidence.CLOSED_STATES)
            found = connection.execute(
                f"SELECT max(at) FROM ticket_transitions "
                f"WHERE lower(repo) = lower(?) AND ticket_id = ? AND to_state IN ({placeholders})",
                (row.get("repo"), row.get("ticket_id"), *qa_evidence.CLOSED_STATES),
            ).fetchone()
            if found is not None:
                closed_at = _finite_timestamp(found[0])
    if closed_at is None:
        closed_at = _finite_timestamp(state_row[1])
    return None if closed_at is None else closed_at + qa_evidence.RETENTION


def _is_expired(expires_at: object, now: float) -> bool:
    ts = _finite_timestamp(expires_at)
    return ts is not None and now >= ts


def _latest_lanes(lanes: list[dict[str, object]]) -> dict[object, dict[str, object]]:
    return {lane["slice"]: lane for lane in sorted(lanes, key=lambda row: (row["slice"], row["attempt"]))}


def _read_store(
    run_fd: int | None,
    run_id: str,
    detail: dict[str, object],
    timeout_minutes: int,
    lanes: list[dict[str, object]],
    standing: _RunStanding,
    now: float,
    *,
    root_attached: bool,
) -> _EvidenceStore:
    lane_nos: set[int] = set()
    head_by_lane_no: dict[int, dict[str, object]] = {}
    for lane in lanes:
        number = lane.get("lane_no")
        if type(number) is not int:
            continue
        lane_nos.add(number)
        if lane.get("kind") == "head":
            head_by_lane_no[number] = lane

    if run_fd is None:
        exploration = {
            lane_no: read
            for lane_no, head_lane in head_by_lane_no.items()
            if (read := _read_lane_exploration(
                None, run_id, lane_no, head_lane, detail, timeout_minutes, {}, standing, False, set(), {},
            )) is not None
        }
        return _EvidenceStore(
            root_attached=root_attached, run_folder_available=False, lanes={}, exploration=exploration,
        )

    lane_map: dict[int, _LaneInventory] = {}
    for lane_no in sorted(lane_nos):
        lane_map[lane_no] = _read_lane_inventory(
            run_fd,
            run_id,
            lane_no,
            head_lane=head_by_lane_no.get(lane_no),
            detail=detail,
            timeout_minutes=timeout_minutes,
            standing=standing,
            now=now,
        )
    exploration = {
        lane_no: inv.exploration for lane_no, inv in lane_map.items() if inv.exploration is not None
    }
    return _EvidenceStore(
        root_attached=True, run_folder_available=True, lanes=lane_map, exploration=exploration,
    )


def _read_lane_inventory(
    run_fd: int,
    run_id: str,
    lane_no: int,
    *,
    head_lane: dict[str, object] | None,
    detail: dict[str, object],
    timeout_minutes: int,
    standing: _RunStanding,
    now: float,
) -> _LaneInventory:
    with qa_evidence.open_lane_dir(run_fd, lane_no) as lane_fd:
        manifest = None if lane_fd is None else qa_evidence.read_confined_json(lane_fd, qa_evidence.MANIFEST_NAME)
        manifest_present = manifest is not None
        manifest = manifest or {}
        listed = manifest.get("files")
        mismatches = _mismatches(manifest)
        manifest_expired = _is_expired(manifest.get("expires_at"), now)
        records: list[_FileRecord] = []
        by_path: dict[str, _FileRecord] = {}
        expired_paths: set[str] = set()
        for item in listed if isinstance(listed, list) else ():
            parts = _safe_parts(item.get("path") if isinstance(item, dict) else None)
            if parts is None or parts == (RESULT_NAME,):
                continue
            path_str = item["path"]
            file_expired = standing.retention_expired or manifest_expired or _is_expired(item.get("expires_at"), now)
            if file_expired and parts[0] == _EXPLORATION_DIR:
                expired_paths.add(path_str)
            if len(records) >= LANE_FILES_MAX or path_str in by_path:
                continue
            on_disk = qa_evidence.confined_file_size(lane_fd, parts)
            size = item.get("size")
            reason = mismatches.get(parts)
            exists = on_disk is not None and not standing.pruned and not file_expired
            entry: dict[str, object] = {
                "path": path_str,
                "url": _artifact_url(run_id, lane_no, parts),
                "lane_no": lane_no,
                "kind": qa_evidence.kind(PurePosixPath(*parts)),
                "size": size if type(size) is int and size >= 0 else on_disk or 0,
                "exists": exists,
                "hash_ok": reason is None,
                "mismatch_reason": reason,
            }
            record = _FileRecord(
                entry=entry,
                on_disk=on_disk is not None,
                expired=file_expired,
                pruned=standing.pruned,
                mismatch_reason=reason,
            )
            records.append(record)
            by_path[path_str] = record
        exploration = (
            _read_lane_exploration(
                lane_fd,
                run_id,
                lane_no,
                head_lane,
                detail,
                timeout_minutes,
                by_path,
                standing,
                manifest_expired,
                expired_paths,
                mismatches,
            )
            if head_lane is not None
            else None
        )
        return _LaneInventory(
            manifest_present=manifest_present,
            manifest_expired=manifest_expired,
            files=records,
            exploration=exploration,
        )


def _artifact_url(run_id: str, lane_no: int, parts: tuple[str, ...]) -> str:
    return f"/qa/runs/{run_id}/lane-{lane_no}/" + "/".join(quote(part, safe="") for part in parts)


def _lane_exploration_scenarios(
    detail: dict[str, object], head_lane: dict[str, object]
) -> tuple[LaneScenario, ...]:
    live = detail.get("live")
    if not isinstance(live, list):
        return ()
    live_by_id: dict[str, dict[str, object]] = {}
    for item in live:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            live_by_id[item["id"]] = item
    scenarios: list[LaneScenario] = []
    for sid in _lane_scenarios(head_lane.get("scenarios")):
        item = live_by_id.get(sid)
        if item is None or not all(isinstance(item.get(key), str) for key in ("criterion", "steps", "passes")):
            continue
        saves = item.get("saves", [])
        if not isinstance(saves, list) or not all(isinstance(name, str) for name in saves):
            continue
        scenarios.append(qa_cloud._scenario(item))
    return tuple(scenarios)


def _safe_exploration_artifact(lane_fd: int, raw: object) -> str | None:
    parts = _safe_parts(raw)
    if parts is None or len(parts) < 2 or parts[0] != _EXPLORATION_DIR:
        return None
    return "/".join(parts) if qa_evidence.confined_file_size(lane_fd, parts) is not None else None


def _read_lane_exploration(
    lane_fd: int | None,
    run_id: str,
    lane_no: int,
    head_lane: dict[str, object],
    detail: dict[str, object],
    timeout_minutes: int,
    by_path: dict[str, _FileRecord],
    standing: _RunStanding,
    manifest_expired: bool,
    expired_paths: set[str],
    mismatches: dict[tuple[str, ...], str],
) -> _ExplorationRead | None:
    exp_config = qa_exploration.config(detail.get("exploration"))
    if exp_config is None:
        return None
    head_short = _short_sha(head_lane.get("commit_sha"))

    def _summary(status: str, stage: qa_cloud.ExplorationStage, reason: str | None) -> _ExplorationRead:
        reason = _scrub(reason, REASON_LIMIT)
        return _ExplorationRead(
            lane_summary={
                "lane_no": lane_no,
                "attempt": attempt if type(attempt) is int else None,
                "tested_head_short": head_short,
                "stage": stage,
                "stage_reason": reason,
                "status": status,
                "stopped": None,
                "reset_confirmed": None,
                "finding_count": 0,
                "unavailable_reason": reason,
            },
            findings=[],
        )

    commit = head_lane.get("commit_sha")
    lane_id = head_lane.get("lane_id")
    runner = head_lane.get("runner")
    attempt = head_lane.get("attempt")
    kind = head_lane.get("kind")
    if (
        not isinstance(commit, str)
        or not isinstance(lane_id, str)
        or not isinstance(runner, str)
        or type(attempt) is not int
        or not isinstance(kind, str)
    ):
        return _summary("refused", "requested", "record is for another run, lane or commit")
    scenarios = _lane_exploration_scenarios(detail, head_lane)
    reset = qa_cloud._exploration_reset(detail.get("exploration"))
    skip = qa_cloud.post_boot_skip(
        exp_config,
        scenarios,
        lane_id=lane_id,
        kind=kind,
        attempt=attempt,
        runner=runner,
        timeout_minutes=timeout_minutes,
        reset=reset,
    )
    if skip is not None:
        return _summary("skipped", "requested", skip)
    if lane_fd is None:
        stored = head_lane.get("reason")
        return _summary("unavailable", "eligible", stored if isinstance(stored, str) else "lane evidence directory missing")
    try:
        exp_fd = os.open(_EXPLORATION_DIR, _DIR_FLAGS, dir_fd=lane_fd)
    except FileNotFoundError:
        return _summary("unavailable", "eligible", "no post-boot receipt")
    except OSError:
        return _summary("refused", "eligible", "malformed exploration record")
    record_loss: tuple[str, str] | None = None
    try:
        if standing.pruned:
            return _summary("pruned", "eligible", "evidence pruned from storage")
        if standing.retention_expired:
            return _summary("expired", "eligible", "evidence expired after retention window")
        for path, label in ((qa_cloud._MEASUREMENT_RECORD, "receipt"), (qa_exploration.RECORD, "record")):
            if manifest_expired or path in expired_paths:
                loss = ("expired", f"exploration {label} expired")
            elif mismatch := mismatches.get(tuple(path.split("/"))):
                loss = ("refused", f"exploration {label} failed integrity check ({mismatch})")
            else:
                continue
            if label == "receipt":
                return _summary(loss[0], "eligible", loss[1])
            record_loss = loss
        record: dict | qa_exploration.Refused
        if record_loss is not None:
            record = qa_exploration.Refused(record_loss[1])
        else:
            try:
                info = os.lstat(_EXPLORATION_FILE, dir_fd=exp_fd)
            except FileNotFoundError:
                record = qa_exploration.Refused("no exploration record")
            except OSError:
                record = qa_exploration.Refused("malformed exploration record")
            else:
                data = (
                    qa_evidence.read_confined_json(exp_fd, _EXPLORATION_FILE, cap=qa_exploration.RECORD_CAP)
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    else None
                )
                record = data if data is not None else qa_exploration.Refused("malformed exploration record")
        measurement = qa_evidence.read_confined_json(exp_fd, "measurement.json", cap=qa_exploration.RECORD_CAP)
    finally:
        os.close(exp_fd)

    def read_artifact(path: str) -> bytes | None:
        parts = tuple(path.split("/"))
        if path in expired_paths or parts in mismatches:
            return None
        try:
            with qa_evidence._open_file(lane_fd, parts) as handle:
                raw = handle.read(qa_exploration.RECORD_CAP + 1)
        except OSError:
            return None
        return raw if len(raw) <= qa_exploration.RECORD_CAP else None

    status = qa_cloud.exploration_status(
        exp_config,
        scenarios,
        binding=qa_cloud.ExplorationBinding(
            commit=commit, run_id=run_id, lane_id=lane_id, lane_no=lane_no, attempt=attempt, runner=runner, kind=kind,
        ),
        timeout_minutes=timeout_minutes,
        reset=reset,
        measurement=measurement,
        record=record,
        resolve_artifact=lambda raw: _safe_exploration_artifact(lane_fd, raw),
        read_artifact=read_artifact,
    )
    assert status is not None
    parsed = status.record
    if parsed is None:
        if record_loss is not None and status.reason == record_loss[1]:
            label = record_loss[0]
        elif status.reason in ("no post-boot receipt", "no exploration record"):
            label = "unavailable"
        else:
            label = "refused"
        return _summary(label, status.stage, status.reason)

    findings = [
        _format_exploration_finding(obs, lane_fd, run_id, lane_no, head_short, by_path, standing)
        for obs in parsed.observations
    ]
    return _ExplorationRead(
        lane_summary={
            "lane_no": lane_no,
            "attempt": attempt,
            "tested_head_short": head_short,
            "stage": status.stage,
            "stage_reason": status.reason,
            "status": "recorded",
            "stopped": parsed.stopped,
            "reset_confirmed": parsed.reset_confirmed,
            "finding_count": len(findings),
            "unavailable_reason": None,
        },
        findings=findings,
    )


def _format_exploration_finding(
    obs: qa_exploration.Observation,
    lane_fd: int,
    run_id: str,
    lane_no: int,
    head_short: str | None,
    by_path: dict[str, _FileRecord],
    standing: _RunStanding,
) -> dict[str, object]:
    steps = [
        cleaned
        for item in obs.steps[:EXPLORATION_STEPS_MAX]
        if (cleaned := _scrub(item, FINDING_LIMIT)) is not None
    ]
    observed = _scrub(obs.observed, OBSERVED_LIMIT) or ""
    counterevidence = None if obs.counterevidence is None else _scrub(obs.counterevidence, OBSERVED_LIMIT)
    artifacts: list[dict[str, object]] = []
    seen_paths: set[str] = set()
    for path_str in obs.artifacts:
        if len(artifacts) >= EXPLORATION_ARTIFACTS_MAX:
            break
        if path_str in seen_paths:
            continue
        seen_paths.add(path_str)
        parts = tuple(path_str.split("/"))
        artifacts.append(_exploration_artifact_link(lane_fd, run_id, lane_no, parts, by_path.get(path_str), standing))
    return {
        "lane_no": lane_no,
        "tested_head_short": head_short,
        "advisory": True,
        "probe": obs.probe,
        "steps": steps,
        "observed": observed,
        "counterevidence": counterevidence,
        "artifacts": artifacts,
    }


def _exploration_artifact_link(
    lane_fd: int,
    run_id: str,
    lane_no: int,
    parts: tuple[str, ...],
    record: _FileRecord | None,
    standing: _RunStanding,
) -> dict[str, object]:
    path_str = "/".join(parts)
    file_kind = qa_evidence.kind(PurePosixPath(*parts))
    if standing.pruned:
        return _exp_artifact(path_str, lane_no, file_kind, False, "pruned", None, "evidence pruned from storage")
    if standing.retention_expired or (record is not None and record.expired):
        reason = (
            "evidence expired after retention window" if standing.retention_expired else "artifact expired"
        )
        return _exp_artifact(path_str, lane_no, file_kind, False, "expired", None, reason)
    if record is not None and record.mismatch_reason is not None:
        return _exp_artifact(
            path_str,
            lane_no,
            file_kind,
            False,
            "mismatched",
            None,
            f"artifact failed integrity check ({record.mismatch_reason})",
        )
    on_disk = record.on_disk if record is not None else qa_evidence.confined_file_size(lane_fd, parts) is not None
    if not on_disk:
        return _exp_artifact(
            path_str, lane_no, file_kind, False, "missing", None, "artifact recycled or missing on disk"
        )
    url = _artifact_url(run_id, lane_no, parts)
    status = "superseded" if standing.standing == "superseded" else "available"
    return _exp_artifact(path_str, lane_no, file_kind, True, status, url, None)


def _exp_artifact(
    path: str,
    lane_no: int,
    kind: str,
    available: bool,
    status: str,
    url: str | None,
    reason: str | None,
) -> dict[str, object]:
    return {
        "available": available,
        "current_proof": False,
        "status": status,
        "path": path,
        "url": url,
        "lane_no": lane_no,
        "kind": kind,
        "unavailable_reason": reason,
    }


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


def _job_detail(connection: sqlite3.Connection, job_id: object) -> tuple[dict[str, object], int]:
    if not isinstance(job_id, str):
        return {}, 0
    found = connection.execute("SELECT detail, timeout_seconds FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if found is None or not isinstance(found[0], str):
        return {}, 0
    try:
        return as_object(load_row(connection, job_id, found[0])) or {}, _positive_int(found[1]) or 0
    except (ValueError, OSError):
        return {}, 0


def _route(
    connection: sqlite3.Connection,
    row: dict[str, object],
    detail: dict[str, object],
    lanes: list[dict[str, object]],
    scenarios: list[dict[str, object]],
    tables: set[str],
) -> dict[str, object]:
    primary = _enum_or_none(detail.get("runner"), _RUNNERS)
    serving = _enum_or_none(row.get("runner"), _RUNNERS)
    history = []
    if "job_events" in tables and row["job_id"] is not None:
        events = connection.execute(
            "SELECT event, detail FROM job_events WHERE job_id = ? "
            "AND event IN ('qa-runner-moved', 'qa-requeued') ORDER BY id DESC LIMIT 8",
            (row["job_id"],),
        )
        for event, payload in events:
            if event == "qa-requeued":
                break
            move = _json_object(payload)
            if move:
                history.append(move)
        history.reverse()
    if history and primary is None:
        primary = _enum_or_none(history[0].get("assigned"), _RUNNERS)
    if not history and primary and serving and primary != serving:
        history.append({"from": primary, "to": serving})
    start, refusal = _route_start(lanes)
    return {
        "primary": primary,
        "serving": serving,
        "moves": [_route_move(move) for move in history],
        "start": start,
        "refusal": refusal,
        "executed": sum(scenario["result"] is not None for scenario in scenarios),
    }


def _route_move(move: dict[str, object]) -> dict[str, object]:
    reason = move.get("reason")
    lane = _positive_int(move.get("lane"))
    attempt = _positive_int(move.get("attempt"))
    return {
        "from": _enum_or_none(move.get("from"), _RUNNERS),
        "to": _enum_or_none(move.get("to"), _RUNNERS),
        "reason": _MOVE_REASONS.get(reason, "unknown") if isinstance(reason, str) else "unknown",
        "stage": _enum_or_none(move.get("stage"), _MOVE_STAGES),
        "lane_no": lane if lane is not None and lane <= 8 else None,
        "attempt": attempt if attempt in (*JOB_ATTEMPTS, QA_RECOVERY_ATTEMPT) else None,
    }


def _route_start(lanes: list[dict[str, object]]) -> tuple[str, str | None]:
    if any(lane.get("agent_id") or lane["state"] in ("running", "reported") for lane in lanes):
        return "started", None
    latest = _latest_lanes(lanes).values()
    if not latest or not all(
        lane["state"] == "gap" and isinstance(lane["reason"], str) and lane["reason"].startswith("launch-failed:")
        for lane in latest
    ):
        return "unknown", None
    failures = {lane.get("setup_failure") for lane in latest}
    if failures == {"workspace-refused"}:
        return "not-started", "workspace"
    if failures <= set(qa_cloud.ProjectSetupFailure):
        return "not-started", "setup"
    return "not-started", "launch"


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
    kept: list[str] = []
    for ref in value[:DESIGN_REFS_MAX]:
        if not isinstance(ref, str) or not design_ref_ok(ref):
            continue
        if ref.startswith(("http://", "https://")) and is_private_link(ref):
            continue
        kept.append(ref)
    return kept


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
        for col in ("replay_dir", "has_browser", "elapsed_seconds", "harness")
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
    latest = _latest_lanes(lanes)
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


def _evidence_summary(
    row: dict[str, object],
    detail: dict[str, object],
    lanes: list[dict[str, object]],
    store: _EvidenceStore,
    standing: _RunStanding,
) -> dict[str, object]:
    latest = _latest_lanes(lanes)
    latest_sorted = sorted(latest.values(), key=lambda item: (item["lane_no"], item["attempt"]))
    head_lanes_by_scenario: dict[str, dict[str, object]] = {}
    base_lanes_by_scenario: dict[str, dict[str, object]] = {}
    head_reported: dict[str, dict] = {}
    base_reported: dict[str, tuple[str, dict]] = {}
    head_files: dict[str, list[_FileRecord]] = {}
    base_files: dict[str, list[_FileRecord]] = {}

    for lane in latest_sorted:
        kind = lane.get("kind")
        lane_no = lane.get("lane_no")
        for sid in _lane_scenarios(lane.get("scenarios")):
            if kind == "head":
                head_lanes_by_scenario.setdefault(sid, lane)
            elif kind in ("base-check", "regression"):
                base_lanes_by_scenario.setdefault(sid, lane)
        if lane.get("state") == "reported":
            reported = _json_object(lane.get("result")).get("scenarios")
            for item in reported if isinstance(reported, list) else ():
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    qid = qa_id(item["id"])
                    if kind == "head":
                        head_reported[qid] = item
                        head_lanes_by_scenario.setdefault(qid, lane)
                    elif kind in ("base-check", "regression"):
                        base_reported[qid] = (str(kind), item)
                        base_lanes_by_scenario.setdefault(qid, lane)
        lane_inv = store.lanes.get(lane_no) if type(lane_no) is int else None
        if lane_inv is not None:
            for record in lane_inv.files:
                sid = _file_scenario(record.entry)
                if sid is None:
                    continue
                if kind == "head":
                    head_files.setdefault(sid, []).append(record)
                elif kind in ("base-check", "regression"):
                    base_files.setdefault(sid, []).append(record)

    live = detail.get("live")
    new = detail.get("new")
    new_ids = {item for item in new if isinstance(item, str)} if isinstance(new, list) else set()
    any_expired_proof = any(
        store.lanes[lane["lane_no"]].manifest_expired
        for lane in latest_sorted
        if type(lane.get("lane_no")) is int and lane["lane_no"] in store.lanes
    ) or any(
        record.expired
        for records in (*head_files.values(), *base_files.values())
        for record in records
    )
    if standing.current_proof and any_expired_proof:
        standing = replace(standing, standing="expired", current_proof=False, reason="evidence artifacts expired")

    scenario_items: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in live if isinstance(live, list) else ():
        if not isinstance(item, dict):
            continue
        scenario_id = item.get("id")
        if not isinstance(scenario_id, str) or not _QA_ID.fullmatch(scenario_id) or scenario_id in seen:
            continue
        seen.add(scenario_id)
        h_lane = head_lanes_by_scenario.get(scenario_id)
        b_lane = base_lanes_by_scenario.get(scenario_id)
        h_rep = head_reported.get(scenario_id, {})
        b_kind, b_rep = base_reported.get(scenario_id, (None, {}))
        h_recs = head_files.get(scenario_id, [])
        b_recs = base_files.get(scenario_id, [])
        lane_commit = h_lane.get("commit_sha") if h_lane is not None else row.get("head")
        lane_head_mismatch = (
            h_lane is not None
            and isinstance(row.get("head"), str)
            and isinstance(lane_commit, str)
            and lane_commit != row.get("head")
        )
        after = _after_link(h_lane, h_recs, store, standing, lane_head_mismatch)
        before = _before_link(
            b_lane,
            b_recs,
            h_lane,
            h_recs,
            item.get("target"),
            scenario_id in new_ids,
            store,
            standing,
            lane_head_mismatch,
        )
        visual = _visual_summary(item.get("target"), h_rep.get("visual"), after)
        unavailable = _unavailable_artifacts([*h_recs, *b_recs])
        sc_current, sc_reason = _scenario_proof(standing, lane_head_mismatch, after)
        scenario_items.append({
            "id": scenario_id,
            "criterion": _criterion(item.get("criterion")),
            "tested_head_short": _short_sha(lane_commit),
            "tested_head_parts": _sha_parts(lane_commit),
            "base_head_short": _short_sha(
                (b_lane or h_lane or {}).get("base_commit") or detail.get("base_commit")
            ),
            "claim": _scrub(item.get("passes"), STEPS_LIMIT),
            "result": _enum_or_none(h_rep.get("result"), _SCENARIO_RESULTS),
            "cause": _enum_or_none(h_rep.get("cause"), _CAUSES),
            "current_proof": sc_current,
            "proof_reason": sc_reason,
            "replay_steps": _replay_steps(item),
            "observations": {
                "head": _scrub(h_rep.get("observed"), OBSERVED_LIMIT),
                "base": _scrub(b_rep.get("observed"), OBSERVED_LIMIT),
                "base_result": _enum_or_none(b_rep.get("result"), _SCENARIO_RESULTS),
                "base_kind": b_kind,
            },
            "counterexamples": _findings(h_rep.get("findings")),
            "before": before,
            "after": after,
            "visual": visual,
            "unavailable_artifacts": unavailable,
        })

    exp_lanes: list[dict[str, object]] = []
    exp_findings: list[dict[str, object]] = []
    current = {id(lane) for lane in latest.values()}
    for lane_no, read in sorted(store.exploration.items()):
        lane = next(item for item in reversed(lanes) if item["lane_no"] == lane_no and item.get("kind") == "head")
        if id(lane) not in current:
            reason = _scrub(lane.get("reason"), REASON_LIMIT)
            exp_lanes.append({
                **read.lane_summary,
                "status": "replaced",
                "finding_count": 0,
                "unavailable_reason": f"replaced after {reason}" if reason else "replaced",
            })
            continue
        exp_lanes.append(read.lane_summary)
        for finding in read.findings:
            if len(exp_findings) >= EXPLORATION_FINDINGS_MAX:
                break
            exp_findings.append(finding)

    return {
        "standing": standing.standing,
        "current_proof": standing.current_proof,
        "reason": standing.reason,
        "tested_head_short": _short_sha(row.get("head")),
        "tested_head_parts": _sha_parts(row.get("head")),
        "base_head_short": _short_sha(detail.get("base_commit")),
        "superseded_by_head_short": standing.superseded_by_head_short,
        "environment": _environment_summary(row, detail, latest_sorted, store),
        "scenarios": scenario_items,
        "exploratory": {
            "advisory": True,
            "affects_verdict": False,
            "findings": exp_findings,
            "lanes": exp_lanes,
        },
    }


def _scenario_proof(
    standing: _RunStanding, lane_head_mismatch: bool, after: dict[str, object]
) -> tuple[bool, str | None]:
    if not standing.current_proof:
        return False, standing.reason
    if lane_head_mismatch:
        return False, "lane commit does not match run head"
    if after["status"] in ("expired", "pruned"):
        return False, str(after["unavailable_reason"])
    return True, None


def _replay_steps(item: dict[str, object]) -> list[str]:
    explicit = item.get("replay_steps")
    if isinstance(explicit, list):
        return [
            cleaned
            for step in explicit[:REPLAY_STEPS_MAX]
            if (cleaned := _scrub(step, STEPS_LIMIT)) is not None
        ]
    raw = item.get("steps")
    if not isinstance(raw, str):
        return []
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    return [
        cleaned
        for line in lines[:REPLAY_STEPS_MAX]
        if (cleaned := _scrub(line, STEPS_LIMIT)) is not None
    ]


def _pick_after_record(records: list[_FileRecord]) -> _FileRecord | None:
    for record in records:
        if PurePosixPath(str(record.entry["path"])).name == AFTER_SCREENSHOT:
            return record
    for record in records:
        name = PurePosixPath(str(record.entry["path"])).name.lower()
        if record.entry["kind"] == "screenshot" and not name.startswith("before"):
            return record
    return None


def _pick_before_record(records: list[_FileRecord], *, base_lane: bool) -> _FileRecord | None:
    if base_lane:
        for record in records:
            if PurePosixPath(str(record.entry["path"])).name == AFTER_SCREENSHOT:
                return record
        for record in records:
            if PurePosixPath(str(record.entry["path"])).name.lower().startswith("before"):
                return record
        for record in records:
            if record.entry["kind"] == "screenshot":
                return record
        return None
    for record in records:
        name = PurePosixPath(str(record.entry["path"])).name.lower()
        if record.entry["kind"] == "screenshot" and name.startswith("before"):
            return record
    return None


def _record_link(
    record: _FileRecord,
    *,
    source: str,
    standing: _RunStanding,
    superseded_override: str | None = None,
) -> dict[str, object]:
    entry = record.entry
    path = str(entry["path"])
    lane_no = entry["lane_no"] if type(entry.get("lane_no")) is int else None
    file_kind = str(entry["kind"])
    if record.pruned or standing.pruned:
        return _artifact_link(False, False, "pruned", source, path, None, lane_no, file_kind, "evidence pruned from storage")
    if record.expired or standing.retention_expired:
        reason = "evidence expired after retention window" if standing.retention_expired else "artifact expired"
        return _artifact_link(False, False, "expired", source, path, None, lane_no, file_kind, reason)
    if record.mismatch_reason is not None:
        return _artifact_link(
            False,
            False,
            "mismatched",
            source,
            path,
            None,
            lane_no,
            file_kind,
            f"artifact failed integrity check ({record.mismatch_reason})",
        )
    if not record.on_disk:
        return _artifact_link(
            False, False, "missing", source, path, None, lane_no, file_kind, "artifact recycled or missing on disk"
        )
    url = str(entry["url"])
    if superseded_override is not None or standing.standing == "superseded":
        return _artifact_link(True, False, "superseded", source, path, url, lane_no, file_kind, None)
    if not standing.current_proof:
        return _artifact_link(True, False, standing.standing, source, path, url, lane_no, file_kind, None)
    return _artifact_link(True, True, "available", source, path, url, lane_no, file_kind, None)


def _artifact_link(
    available: bool,
    current_proof: bool,
    status: str,
    source: str | None,
    path: str | None,
    url: str | None,
    lane_no: int | None,
    kind: str | None,
    unavailable_reason: str | None,
) -> dict[str, object]:
    return {
        "available": available,
        "current_proof": current_proof,
        "status": status,
        "source": source,
        "path": path,
        "url": url,
        "lane_no": lane_no,
        "kind": kind,
        "unavailable_reason": unavailable_reason,
    }


def _after_link(
    head_lane: dict[str, object] | None,
    records: list[_FileRecord],
    store: _EvidenceStore,
    standing: _RunStanding,
    lane_head_mismatch: bool,
) -> dict[str, object]:
    picked = _pick_after_record(records)
    if picked is not None:
        override = "lane commit does not match run head" if lane_head_mismatch else None
        return _record_link(picked, source="head-lane", standing=standing, superseded_override=override)
    lane_no = head_lane["lane_no"] if head_lane is not None and type(head_lane.get("lane_no")) is int else None
    source = "head-lane" if head_lane is not None else None
    if standing.pruned:
        return _artifact_link(False, False, "pruned", source, None, None, lane_no, "screenshot", "evidence pruned from storage")
    if standing.retention_expired:
        return _artifact_link(
            False, False, "expired", source, None, None, lane_no, "screenshot", "evidence expired after retention window"
        )
    if not store.root_attached:
        return _artifact_link(False, False, "unavailable", source, None, None, lane_no, "screenshot", "evidence storage not attached")
    if not store.run_folder_available:
        return _artifact_link(False, False, "unavailable", source, None, None, lane_no, "screenshot", "run evidence folder unavailable")
    if head_lane is None:
        return _artifact_link(False, False, "unavailable", None, None, None, None, "screenshot", "no head lane assigned to this scenario")
    if head_lane.get("state") != "reported":
        return _artifact_link(False, False, "unavailable", source, None, None, lane_no, "screenshot", "head lane has not reported yet")
    lane_inv = store.lanes.get(lane_no) if lane_no is not None else None
    if lane_inv is None or not lane_inv.manifest_present:
        return _artifact_link(False, False, "unavailable", source, None, None, lane_no, "screenshot", "lane evidence manifest missing")
    return _artifact_link(False, False, "missing", source, None, None, lane_no, "screenshot", "no after screenshot recorded in lane manifest")


def _before_link(
    base_lane: dict[str, object] | None,
    base_records: list[_FileRecord],
    head_lane: dict[str, object] | None,
    head_records: list[_FileRecord],
    target: object,
    is_new: bool,
    store: _EvidenceStore,
    standing: _RunStanding,
    lane_head_mismatch: bool,
) -> dict[str, object]:
    base_picked = _pick_before_record(base_records, base_lane=True)
    if base_picked is not None:
        return _record_link(base_picked, source="base-lane", standing=standing)
    head_picked = _pick_before_record(head_records, base_lane=False)
    if head_picked is not None:
        override = "lane commit does not match run head" if lane_head_mismatch else None
        return _record_link(head_picked, source="head-lane", standing=standing, superseded_override=override)
    if isinstance(target, dict):
        return _target_before_link(target, standing)
    lane_no = base_lane["lane_no"] if base_lane is not None and type(base_lane.get("lane_no")) is int else None
    if standing.pruned:
        return _artifact_link(False, False, "pruned", None, None, None, lane_no, "screenshot", "evidence pruned from storage")
    if standing.retention_expired:
        return _artifact_link(
            False, False, "expired", None, None, None, lane_no, "screenshot", "evidence expired after retention window"
        )
    if base_lane is not None:
        if base_lane.get("state") != "reported":
            return _artifact_link(
                False, False, "unavailable", "base-lane", None, None, lane_no, "screenshot", "base comparison lane has not reported yet"
            )
        if not store.root_attached:
            return _artifact_link(
                False, False, "unavailable", "base-lane", None, None, lane_no, "screenshot", "evidence storage not attached"
            )
        lane_inv = store.lanes.get(lane_no) if lane_no is not None else None
        if lane_inv is None or not lane_inv.manifest_present:
            return _artifact_link(
                False, False, "unavailable", "base-lane", None, None, lane_no, "screenshot", "base lane evidence manifest missing"
            )
        return _artifact_link(
            False, False, "missing", "base-lane", None, None, lane_no, "screenshot", "no before screenshot recorded in base lane manifest"
        )
    if is_new:
        return _artifact_link(
            False, False, "unavailable", None, None, None, None, "screenshot", "new scenario has no base comparison"
        )
    return _artifact_link(
        False,
        False,
        "unavailable",
        None,
        None,
        None,
        None,
        "screenshot",
        "no base comparison lane or before screenshot was recorded",
    )


def _target_before_link(target: dict[str, object], standing: _RunStanding) -> dict[str, object]:
    gap_reason = _target_unavailable_reason(target)
    if gap_reason is not None:
        return _artifact_link(
            False, False, "unavailable", "visual-target", None, None, None, "screenshot", f"visual target unavailable: {gap_reason}"
        )
    assets = target.get("assets")
    still = next(
        (asset for asset in assets if isinstance(asset, dict) and asset.get("role") == "still"),
        None,
    ) if isinstance(assets, list) else None
    if still is None:
        return _artifact_link(
            False, False, "unavailable", "visual-target", None, None, None, "screenshot", "visual target has no still reference"
        )
    raw_url = still.get("url")
    if raw_url is not None:
        return _artifact_link(
            False, False, "unavailable", "visual-target", None, None, None, "screenshot", "visual target external or signed link refused"
        )
    parts = _safe_parts(still.get("path"))
    if parts is None:
        return _artifact_link(
            False, False, "unavailable", "visual-target", None, None, None, "screenshot", "visual target path is invalid"
        )
    path_str = "/".join(parts)
    if standing.pruned:
        return _artifact_link(False, False, "pruned", "visual-target", path_str, None, None, "screenshot", "evidence pruned from storage")
    if standing.retention_expired:
        return _artifact_link(
            False, False, "expired", "visual-target", path_str, None, None, "screenshot", "evidence expired after retention window"
        )
    status = "available" if standing.current_proof else standing.standing
    return _artifact_link(True, standing.current_proof, status, "visual-target", path_str, None, None, "screenshot", None)


def _target_unavailable_reason(target: dict[str, object]) -> str | None:
    gaps = target.get("unavailable")
    if not isinstance(gaps, list) or not gaps:
        return None
    for gap in gaps:
        if isinstance(gap, dict):
            detail = _scrub(gap.get("detail"), REASON_LIMIT)
            kind = _scrub(gap.get("kind"), METHOD_LIMIT)
            if detail:
                return detail
            if kind:
                return kind
    return "reference missing"


def _visual_summary(
    target: object, reported_visual: object, after: dict[str, object]
) -> dict[str, object] | None:
    has_target = isinstance(target, dict)
    has_reported = isinstance(reported_visual, dict)
    if not has_target and not has_reported:
        return None
    target_name: str | None = None
    fidelity: str | None = None
    gap_reason: str | None = None
    if has_target:
        board = target.get("board")
        state = target.get("state")
        if isinstance(board, str) and isinstance(state, str) and board.strip() and state.strip():
            target_name = _scrub(f"{board}/{state}", VISUAL_TARGET_LIMIT)
        fidelity = _enum_or_none(target.get("fidelity"), _FIDELITIES)
        gap_reason = _target_unavailable_reason(target)
    if target_name is None and has_reported:
        target_name = _scrub(reported_visual.get("target"), VISUAL_TARGET_LIMIT)
    comparison = _enum_or_none(reported_visual.get("comparison"), _VISUAL_COMPARISONS) if has_reported else None
    drift = _enum_or_none(reported_visual.get("drift"), _VISUAL_DRIFTS) if has_reported else None
    unavailable_reason: str | None = None
    if gap_reason is not None:
        comparison = "unavailable"
        unavailable_reason = f"visual target unavailable: {gap_reason}"
    elif comparison == "compared" and not after["available"]:
        comparison = "unavailable"
        unavailable_reason = str(after["unavailable_reason"] or "after screenshot unavailable")
    elif comparison != "compared":
        comparison = "unavailable"
        unavailable_reason = (
            _scrub(reported_visual.get("reason"), REASON_LIMIT) if has_reported else None
        ) or "visual comparison not recorded"
    final_drift = drift if comparison == "compared" and drift is not None else "none"
    advisory = fidelity == "directional" or final_drift == "advisory"
    return {
        "target": target_name,
        "fidelity": fidelity,
        "advisory": advisory,
        "comparison": comparison,
        "drift": final_drift,
        "unavailable_reason": unavailable_reason,
    }


def _unavailable_artifacts(records: list[_FileRecord]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for record in records:
        if len(items) >= UNAVAILABLE_ARTIFACTS_MAX:
            break
        path = str(record.entry["path"])
        lane_no = record.entry["lane_no"] if type(record.entry.get("lane_no")) is int else None
        if record.pruned:
            items.append({"path": path, "lane_no": lane_no, "status": "pruned", "reason": "evidence pruned from storage"})
        elif record.expired:
            items.append({"path": path, "lane_no": lane_no, "status": "expired", "reason": "artifact expired"})
        elif record.mismatch_reason is not None:
            items.append({
                "path": path,
                "lane_no": lane_no,
                "status": "mismatched",
                "reason": f"artifact failed integrity check ({record.mismatch_reason})",
            })
        elif not record.on_disk:
            items.append({
                "path": path,
                "lane_no": lane_no,
                "status": "missing",
                "reason": "artifact recycled or missing on disk",
            })
    return items


def _environment_summary(
    row: dict[str, object],
    detail: dict[str, object],
    latest_lanes: list[dict[str, object]],
    store: _EvidenceStore,
) -> dict[str, object]:
    methods: list[str] = []
    lane_entries: list[dict[str, object]] = []
    has_browser = False
    has_replay = False
    for lane in latest_lanes[:ENV_LANES_MAX]:
        result = _json_object(lane.get("result"))
        method = _method(result.get("method"))
        if method is not None and method not in methods:
            methods.append(method)
        browser = lane.get("t_has_browser") == 1
        stream = _has_stream(lane)
        has_browser = has_browser or browser
        has_replay = has_replay or stream
        lane_no = lane.get("lane_no")
        lane_inv = store.lanes.get(lane_no) if type(lane_no) is int else None
        lane_entries.append({
            "lane_no": lane_no,
            "kind": _enum_or_none(lane.get("kind"), _LANE_KINDS),
            "runner": _scrub(lane.get("runner"), METHOD_LIMIT),
            "method": method,
            "state": _enum_or_none(lane.get("state"), _LANE_STATES),
            "boot_seconds": _non_negative_float(result.get("boot_seconds")),
            "doctor": _scrub(result.get("doctor"), DOCTOR_LIMIT),
            "cpus": _positive_int(result.get("cpus")),
            "memory_mb": _positive_number(result.get("memory")),
            "has_browser": browser,
            "feed": _feed(lane),
            "manifest_present": lane_inv.manifest_present if lane_inv is not None else False,
        })
    return {
        "runner": _scrub(row.get("runner"), METHOD_LIMIT),
        "scope": _enum_or_none(row.get("scope"), _RUN_SCOPES),
        "arm": row["arm"] if isinstance(row.get("arm"), str) else None,
        "methods": methods,
        "has_browser": has_browser,
        "has_replay": has_replay,
        "manifest": _environment_manifest(detail.get("environment_manifest")),
        "lanes": lane_entries,
    }


def _environment_manifest(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        return None
    origin = _enum_or_none(raw.get("origin"), _MANIFEST_ORIGINS)
    complete = raw.get("complete") if type(raw.get("complete")) is bool else None
    parity = raw.get("parity") if type(raw.get("parity")) is bool else None
    capabilities = _capability_map(raw.get("capabilities"))
    missing_optional = _capability_map(raw.get("missing_optional"))
    untestable = _untestable_map(raw.get("untestable"))
    if origin is None and complete is None and parity is None and not capabilities:
        return None
    return {
        "origin": origin,
        "complete": complete,
        "parity": parity,
        "capabilities": capabilities,
        "missing_optional": missing_optional,
        "untestable": untestable,
    }


def _capability_map(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in islice(raw.items(), ENV_CAPS_MAX):
        name = _scrub(key, METHOD_LIMIT)
        status = _enum_or_none(value, _CAPABILITY_STATUSES)
        if name is not None and status is not None:
            out[name] = status
    return out


def _untestable_map(raw: object) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for key, value in islice(raw.items(), ENV_CAPS_MAX):
        claim = _scrub(key, VISUAL_TARGET_LIMIT)
        if claim is None or not isinstance(value, list):
            continue
        caps = [
            name
            for item in value[:ENV_CAPS_MAX]
            if (name := _scrub(item, METHOD_LIMIT)) is not None
        ]
        out[claim] = caps
    return out


def _positive_number(value: object) -> int | float | None:
    if type(value) is int and value > 0:
        return value
    if type(value) is float and math.isfinite(value) and value > 0:
        return value
    return None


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


def _has_stream(row: dict[str, object]) -> bool:
    return isinstance(row["t_replay_dir"], str) and bool(row["t_replay_dir"])


def _has_full_stream(row: dict[str, object]) -> bool:
    # lib/qa_cloud.py stores the runner name as the harness of a lane that records only checkpoints.
    return _has_stream(row) and row["t_harness"] in HARNESSES


def _feed(row: dict[str, object]) -> str | None:
    if row["runner"] == LOCAL_DOCKER_RUNNER:
        return "replay" if row["t_has_browser"] == 1 else None
    if _has_full_stream(row):
        return "replay"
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
        "has_stream": _has_stream(row),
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
