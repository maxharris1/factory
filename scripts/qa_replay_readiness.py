#!/usr/bin/env python3
"""Read-only, offline check of worker-to-dashboard QA replay readiness per provider.

Distinguishes diagnostic progress-only storage from an authorized, publishable
replay route for each cloud QA provider (`claude-cloud`, `cursor-cloud`) and
identifies the first missing link without printing paths, raw events, account
details, identifiers, or private URLs.

Usage:
    python3 scripts/qa_replay_readiness.py --capabilities caps.json [--format json]
    python3 scripts/qa_replay_readiness.py [--db PATH] [--dashboard-replay-root DIR]
        [--dashboard-direct] [--dashboard-evidence] [--dashboard-signin] [--format json]

Never parses secret env files (`/etc/factory-dashboard/http.env`, QA cloud env),
makes no network calls, and writes nothing.

Exit codes:
    0  every provider is `proven`
    1  at least one provider is not `proven`
    2  usage or input error
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import pwd
import re
import sqlite3
import stat
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import telemetry  # noqa: E402
from lib.dashboard import DashboardError, open_readonly  # noqa: E402
from lib.qa_cloud import qa_replay_target
from lib.qa_lane_progress import parse_observer_field  # noqa: E402
from lib.queue import QA_RECIPIENT  # noqa: E402

PROVIDERS: tuple[str, ...] = ("claude-cloud", "cursor-cloud")
STATES: tuple[str, ...] = (
    "unset",
    "refused",
    "progress-only",
    "root-mismatch",
    "not-yet-observed",
    "proven",
)
FIRST_MISSING_LINKS: tuple[str, ...] = (
    "worker-collection",
    "publication-root",
    "dashboard-pin",
    "observed-lane",
    "authorized-read",
)
ROOT_STATES: tuple[str, ...] = ("unset", "set")
EVIDENCE_STATES: tuple[str, ...] = ("unset", "set", "refused")
DETAIL_VALUES: tuple[str, ...] = ("ok", "unset", "unauthorized")
EVIDENCE_VALUES: tuple[str, ...] = ("ok", "unset", "refused")
COLLECTION_VALUES: tuple[str, ...] = ("ok", "unset", "refused", "progress-only")
REPLAY_VALUES: tuple[str, ...] = (
    "ok",
    "unset",
    "refused",
    "progress-only",
    "root-mismatch",
    "not-yet-observed",
    "unauthorized",
)
MEASUREMENT_VALUES: tuple[str, ...] = ("available", "missing-measurement", "partial-measurement")

RootState = Literal["unset", "set"]
EvidenceState = Literal["unset", "set", "refused"]

_RUN_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_STREAM_FILES: tuple[str, ...] = ("stream.jsonl", "stream.jsonl.1")
_REPLAY_LINE_LIMIT = 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off", ""})


class ReadinessInputError(ValueError):
    pass


@dataclass(frozen=True)
class WorkerCapabilities:
    replay_root: RootState = "unset"
    refused: bool = False
    progress_only: bool = False

    def __post_init__(self) -> None:
        if self.replay_root not in ROOT_STATES:
            raise ReadinessInputError("worker.replay_root must be unset or set")
        if not isinstance(self.refused, bool) or not isinstance(self.progress_only, bool):
            raise ReadinessInputError("worker flags must be booleans")


@dataclass(frozen=True)
class DashboardCapabilities:
    direct: bool = False
    replay_pinned: bool = False
    replay_refused: bool = False
    replay_progress_only: bool = False
    evidence_dir: EvidenceState = "unset"
    signin: bool = False

    def __post_init__(self) -> None:
        for flag in (self.direct, self.replay_pinned, self.replay_refused, self.replay_progress_only, self.signin):
            if not isinstance(flag, bool):
                raise ReadinessInputError("dashboard flags must be booleans")
        if self.evidence_dir not in EVIDENCE_STATES:
            raise ReadinessInputError("dashboard.evidence_dir must be unset, set, or refused")


@dataclass(frozen=True)
class ProviderObservation:
    lanes_seen: int = 0
    readable_scenario_lanes: int = 0
    observer_unavailable_records: int = 0

    def __post_init__(self) -> None:
        for count in (self.lanes_seen, self.readable_scenario_lanes, self.observer_unavailable_records):
            if type(count) is not int or count < 0:
                raise ReadinessInputError("observation counts must be non-negative integers")


@dataclass(frozen=True)
class Capabilities:
    worker: WorkerCapabilities = field(default_factory=WorkerCapabilities)
    dashboard: DashboardCapabilities = field(default_factory=DashboardCapabilities)
    roots_match: bool | None = None
    observations: Mapping[str, ProviderObservation] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if self.roots_match is not None and not isinstance(self.roots_match, bool):
            raise ReadinessInputError("roots_match must be a boolean or null")
        normalized = {
            provider: self.observations.get(provider, ProviderObservation())
            for provider in PROVIDERS
        }
        object.__setattr__(self, "observations", MappingProxyType(normalized))


@dataclass(frozen=True)
class ProviderRow:
    provider: str
    state: str
    first_missing: str | None
    detail: str
    evidence: str
    collection: str
    replay: str
    measurement: str
    lanes_seen: int = 0
    readable_scenario_lanes: int = 0
    observer_unavailable_records: int = 0


def _assess_detail(dashboard: DashboardCapabilities) -> str:
    if not dashboard.direct:
        return "unset"
    if not dashboard.signin:
        return "unauthorized"
    return "ok"


def _assess_evidence(dashboard: DashboardCapabilities) -> str:
    if dashboard.evidence_dir == "refused":
        return "refused"
    if dashboard.evidence_dir == "set":
        return "ok" if dashboard.direct else "refused"
    return "unset"


def _assess_collection(worker: WorkerCapabilities) -> str:
    if worker.refused:
        return "refused"
    if worker.progress_only:
        return "progress-only"
    if worker.replay_root == "unset":
        return "unset"
    return "ok"


def _assess_measurement(obs: ProviderObservation) -> str:
    if not obs.observer_unavailable_records:
        return "available"
    if obs.readable_scenario_lanes:
        return "partial-measurement"
    return "missing-measurement"


def assess(caps: Capabilities) -> dict[str, ProviderRow]:
    detail = _assess_detail(caps.dashboard)
    evidence = _assess_evidence(caps.dashboard)
    collection = _assess_collection(caps.worker)
    rows: dict[str, ProviderRow] = {}

    for provider in PROVIDERS:
        obs = caps.observations.get(provider, ProviderObservation())

        if caps.worker.refused:
            state = "refused"
            first_missing: str | None = "publication-root"
            if not caps.dashboard.direct or not caps.dashboard.replay_pinned:
                replay = "unset"
            else:
                replay = "refused"
        elif caps.worker.progress_only:
            state = "progress-only"
            first_missing = "worker-collection"
            if not caps.dashboard.direct or not caps.dashboard.replay_pinned:
                replay = "unset"
            elif caps.dashboard.replay_refused:
                replay = "refused"
            else:
                replay = "progress-only"
        elif caps.worker.replay_root == "unset":
            state = "unset"
            first_missing = "worker-collection"
            if not caps.dashboard.direct or not caps.dashboard.replay_pinned:
                replay = "unset"
            elif caps.dashboard.replay_refused:
                replay = "refused"
            elif caps.dashboard.replay_progress_only:
                replay = "progress-only"
            elif not caps.dashboard.signin:
                replay = "unauthorized"
            else:
                replay = "unset"
        elif not caps.dashboard.direct or not caps.dashboard.replay_pinned:
            state = "unset"
            first_missing = "dashboard-pin"
            replay = "unset"
        elif caps.dashboard.replay_refused:
            state = "refused"
            first_missing = "dashboard-pin"
            replay = "refused"
        elif caps.dashboard.replay_progress_only:
            state = "progress-only"
            first_missing = "dashboard-pin"
            replay = "progress-only"
        elif caps.roots_match is not True:
            state = "root-mismatch"
            first_missing = "publication-root"
            replay = "root-mismatch"
        elif obs.readable_scenario_lanes < 1:
            state = "not-yet-observed"
            first_missing = "observed-lane"
            replay = "not-yet-observed"
        elif not caps.dashboard.signin:
            state = "unset"
            first_missing = "authorized-read"
            replay = "unauthorized"
        else:
            state = "proven"
            first_missing = None
            replay = "ok"

        rows[provider] = ProviderRow(
            provider=provider,
            state=state,
            first_missing=first_missing,
            detail=detail,
            evidence=evidence,
            collection=collection,
            replay=replay,
            measurement=_assess_measurement(obs),
            lanes_seen=obs.lanes_seen,
            readable_scenario_lanes=obs.readable_scenario_lanes,
            observer_unavailable_records=obs.observer_unavailable_records,
        )

    return rows


def _roots_match_label(roots_match: bool | None) -> str:
    if roots_match is True:
        return "match"
    if roots_match is False:
        return "mismatch"
    return "unset"


def report_to_dict(caps: Capabilities, rows: Mapping[str, ProviderRow]) -> dict[str, object]:
    return {
        "all_proven": all(rows[provider].state == "proven" for provider in PROVIDERS),
        "roots_match": _roots_match_label(caps.roots_match),
        "providers": {
            provider: {
                "provider": rows[provider].provider,
                "state": rows[provider].state,
                "first_missing": rows[provider].first_missing,
                "detail": rows[provider].detail,
                "evidence": rows[provider].evidence,
                "collection": rows[provider].collection,
                "replay": rows[provider].replay,
                "measurement": rows[provider].measurement,
                "lanes_seen": rows[provider].lanes_seen,
                "readable_scenario_lanes": rows[provider].readable_scenario_lanes,
                "observer_unavailable_records": rows[provider].observer_unavailable_records,
            }
            for provider in PROVIDERS
        },
    }


def render_text(caps: Capabilities, rows: Mapping[str, ProviderRow]) -> str:
    lines = [f"roots: {_roots_match_label(caps.roots_match)}"]
    for provider in PROVIDERS:
        row = rows[provider]
        state_text = row.state
        if row.measurement != "available":
            state_text += f" ({row.measurement.replace('-', ' ')})"
        missing = row.first_missing if row.first_missing is not None else "none"
        line = (
            f"{row.provider}: state={state_text} detail={row.detail} evidence={row.evidence} "
            f"collection={row.collection} replay={row.replay} first_missing={missing} "
            f"lanes={row.lanes_seen} scenario_lanes={row.readable_scenario_lanes}"
        )
        if row.observer_unavailable_records > 0:
            line += f" observer_unavailable={row.observer_unavailable_records}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def _expect_bool(raw: Mapping[str, object], key: str, default: bool, label: str) -> bool:
    if key not in raw:
        return default
    value = raw[key]
    if not isinstance(value, bool):
        raise ReadinessInputError(f"{label}.{key} must be a boolean")
    return value


def _expect_nonneg_int(raw: Mapping[str, object], key: str, default: int, label: str) -> int:
    if key not in raw:
        return default
    value = raw[key]
    if type(value) is not int or value < 0:
        raise ReadinessInputError(f"{label}.{key} must be a non-negative integer")
    return value


def _parse_root_state(value: object) -> RootState:
    if value == "unset":
        return "unset"
    if value == "set":
        return "set"
    raise ReadinessInputError("capabilities.worker.replay_root must be one of: unset, set")


def _parse_evidence_state(value: object) -> EvidenceState:
    if isinstance(value, bool):
        return "set" if value else "unset"
    if value == "unset":
        return "unset"
    if value == "set":
        return "set"
    if value == "refused":
        return "refused"
    raise ReadinessInputError("capabilities.dashboard.evidence_dir must be a boolean or one of: unset, set, refused")


def load_capabilities(path: Path) -> Capabilities:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ReadinessInputError("capabilities file could not be read as valid JSON") from None
    if not isinstance(raw, dict):
        raise ReadinessInputError("capabilities root must be a JSON object")

    worker_raw = raw.get("worker", {})
    if not isinstance(worker_raw, dict):
        raise ReadinessInputError("capabilities.worker must be a JSON object")
    worker = WorkerCapabilities(
        replay_root=_parse_root_state(worker_raw.get("replay_root", "unset")),
        refused=_expect_bool(worker_raw, "refused", False, "capabilities.worker"),
        progress_only=_expect_bool(worker_raw, "progress_only", False, "capabilities.worker"),
    )

    dash_raw = raw.get("dashboard", {})
    if not isinstance(dash_raw, dict):
        raise ReadinessInputError("capabilities.dashboard must be a JSON object")
    dashboard = DashboardCapabilities(
        direct=_expect_bool(dash_raw, "direct", False, "capabilities.dashboard"),
        replay_pinned=_expect_bool(dash_raw, "replay_pinned", False, "capabilities.dashboard"),
        replay_refused=_expect_bool(dash_raw, "replay_refused", False, "capabilities.dashboard"),
        replay_progress_only=_expect_bool(dash_raw, "replay_progress_only", False, "capabilities.dashboard"),
        evidence_dir=_parse_evidence_state(dash_raw.get("evidence_dir", "unset")),
        signin=_expect_bool(dash_raw, "signin", False, "capabilities.dashboard"),
    )

    roots_match_raw = raw.get("roots_match", None)
    if roots_match_raw is not None and not isinstance(roots_match_raw, bool):
        raise ReadinessInputError("capabilities.roots_match must be a boolean or null")

    obs_raw = raw.get("observations", {})
    if not isinstance(obs_raw, dict):
        raise ReadinessInputError("capabilities.observations must be a JSON object")
    observations: dict[str, ProviderObservation] = {}
    for provider in PROVIDERS:
        entry = obs_raw.get(provider)
        if entry is None:
            observations[provider] = ProviderObservation()
            continue
        if not isinstance(entry, dict):
            raise ReadinessInputError(f"capabilities.observations.{provider} must be a JSON object")
        observations[provider] = ProviderObservation(
            lanes_seen=_expect_nonneg_int(entry, "lanes_seen", 0, f"capabilities.observations.{provider}"),
            readable_scenario_lanes=_expect_nonneg_int(
                entry, "readable_scenario_lanes", 0, f"capabilities.observations.{provider}"
            ),
            observer_unavailable_records=_expect_nonneg_int(
                entry, "observer_unavailable_records", 0, f"capabilities.observations.{provider}"
            ),
        )

    return Capabilities(
        worker=worker,
        dashboard=dashboard,
        roots_match=roots_match_raw,
        observations=observations,
    )


def _absolute_normalized(value: str) -> Path | None:
    if not value.startswith("/") or "\\" in value or "\0" in value:
        return None
    if any(part in ("", ".", "..") for part in value[1:].split("/")):
        return None
    return Path(value)


def _parse_env_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    token = value.strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    return None


@dataclass(frozen=True)
class _RootOpen:
    fd: int | None
    refused: bool


def _open_root_nofollow(root: Path) -> _RootOpen:
    flags = os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW
    try:
        fd = os.open("/", flags)
    except OSError:
        return _RootOpen(fd=None, refused=True)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return _RootOpen(fd=fd, refused=False)
    except FileNotFoundError:
        os.close(fd)
        return _RootOpen(fd=None, refused=False)
    except OSError as exc:
        os.close(fd)
        return _RootOpen(fd=None, refused=exc.errno != errno.ENOENT)


def _open_under(root_fd: int, parts: tuple[str, ...]) -> int | None:
    fd = root_fd
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW, dir_fd=fd)
            if fd != root_fd:
                os.close(fd)
            fd = child
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW, dir_fd=fd)
    except OSError:
        return None
    finally:
        if fd != root_fd:
            os.close(fd)
    try:
        info = os.fstat(leaf)
    except OSError:
        os.close(leaf)
        return None
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return leaf
    os.close(leaf)
    return None


def _stream_has_scenario(root_fd: int, rel_parts: tuple[str, ...]) -> bool:
    for filename in _STREAM_FILES:
        fd = _open_under(root_fd, (*rel_parts, filename))
        if fd is None:
            continue
        with os.fdopen(fd, "rb") as handle:
            skipping = False
            while True:
                line = handle.readline(_REPLAY_LINE_LIMIT + 1)
                if not line:
                    break
                if skipping:
                    skipping = not line.endswith(b"\n")
                    continue
                if not line.endswith(b"\n"):
                    if len(line) > _REPLAY_LINE_LIMIT:
                        skipping = True
                        continue
                    break
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if (
                    isinstance(record, dict)
                    and record.get("kind") == "scenario"
                    and type(record.get("seq")) is int
                    and record["seq"] >= 1
                ):
                    return True
    return False


def _dashboard_root_refused(
    value: str,
    *,
    home_value: str | None,
    state_dir: Path | None,
    dashboard_dir: str | None,
) -> tuple[Path | None, int | None, bool]:
    root = _absolute_normalized(value)
    if root is None:
        return None, None, True
    try:
        home_path = Path(home_value or pwd.getpwuid(os.geteuid()).pw_dir).resolve()
    except (OSError, RuntimeError, ValueError, KeyError):
        return None, None, True
    if root == home_path or root in home_path.parents:
        return None, None, True
    if state_dir is not None:
        try:
            private = state_dir.resolve()
        except (OSError, RuntimeError):
            return None, None, True
        if private.is_relative_to(root):
            return None, None, True
    if dashboard_dir:
        dash_path = _absolute_normalized(dashboard_dir)
        if dash_path is not None and (root.is_relative_to(dash_path) or dash_path.is_relative_to(root)):
            return None, None, True
    opened = _open_root_nofollow(root)
    if opened.refused:
        return None, None, True
    return root, opened.fd, False


def _count_unavailable_progress(progress_dir: Path | None) -> dict[str, int]:
    counts = {provider: 0 for provider in PROVIDERS}
    if progress_dir is None:
        return counts
    try:
        if not progress_dir.is_dir():
            return counts
        entries = sorted(progress_dir.glob("*.json"))
    except OSError:
        return counts
    for child in entries:
        try:
            if child.is_symlink() or not child.is_file():
                continue
            raw = json.loads(child.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        runner = raw.get("runner")
        if not isinstance(runner, str) or runner not in counts:
            continue
        observer, error = parse_observer_field(raw)
        if error is None and observer == "unavailable":
            counts[runner] += 1
    return counts


def _collect_db_observations(
    db_path: Path | None,
    dash_root: Path | None,
    dash_root_fd: int | None,
    *,
    roots_match: bool | None,
    allow_stream_proof: bool,
) -> tuple[dict[str, int], dict[str, int]]:
    lanes_seen = {provider: 0 for provider in PROVIDERS}
    readable_scenario = {provider: 0 for provider in PROVIDERS}
    if db_path is None or not db_path.exists():
        return lanes_seen, readable_scenario
    try:
        conn = open_readonly(db_path)
        with contextlib.closing(conn):
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (telemetry.TABLE,),
            ).fetchone()
            if has_table is None:
                return lanes_seen, readable_scenario
            rows = conn.execute(
                f"SELECT job_id, harness, replay_dir FROM {telemetry.TABLE} WHERE bot = ? AND harness IN (?, ?)",
                (QA_RECIPIENT, *PROVIDERS),
            ).fetchall()
    except (DashboardError, sqlite3.Error):
        raise ReadinessInputError("cannot read database in read-only mode") from None

    for job_id, harness, replay_dir in rows:
        if harness not in lanes_seen:
            continue
        lanes_seen[harness] += 1
        if (
            not allow_stream_proof
            or roots_match is not True
            or dash_root is None
            or dash_root_fd is None
            or not isinstance(job_id, str)
            or _RUN_ID.fullmatch(job_id) is None
            or not isinstance(replay_dir, str)
        ):
            continue
        lane_path = _absolute_normalized(replay_dir)
        if lane_path is None or lane_path == dash_root or not lane_path.is_relative_to(dash_root):
            continue
        rel_parts = lane_path.relative_to(dash_root).parts
        if _stream_has_scenario(dash_root_fd, rel_parts):
            readable_scenario[harness] += 1

    return lanes_seen, readable_scenario


def _same_path_str(left: str, right: str) -> bool:
    a = _absolute_normalized(left)
    b = _absolute_normalized(right)
    return a is not None and b is not None and a == b


def collect_host_capabilities(
    *,
    env: Mapping[str, str] | None = None,
    db_path: Path | None = None,
    state_dir: Path | None = None,
    progress_dir: Path | None = None,
    worker_replay_root: str | None = None,
    worker_progress_root: str | None = None,
    service_default: bool = False,
    dashboard_replay_root: str | None = None,
    dashboard_direct: bool | None = None,
    dashboard_evidence: bool | None = None,
    dashboard_evidence_dir: str | None = None,
    dashboard_signin: bool | None = None,
) -> Capabilities:
    environ = dict(os.environ) if env is None else dict(env)

    resolved_db = db_path
    if resolved_db is None:
        raw_db = environ.get("ORCH_DB") or environ.get("DASHBOARD_DB_PATH") or ""
        if raw_db:
            resolved_db = Path(raw_db)

    resolved_state = state_dir
    if resolved_state is None:
        raw_state = environ.get("ORCH_STATE_DIR", "")
        if raw_state:
            resolved_state = Path(raw_state)
        elif resolved_db is not None:
            resolved_state = resolved_db.parent

    if resolved_db is None and resolved_state is not None:
        candidate_db = resolved_state / "orch.db"
        if candidate_db.exists():
            resolved_db = candidate_db

    resolved_progress_dir = progress_dir
    if resolved_progress_dir is None and resolved_state is not None:
        resolved_progress_dir = resolved_state / "qa-progress"

    default_diag_root = str(resolved_state / "qa-replay") if resolved_state is not None else ""

    w_root = environ.get(telemetry.REPLAY_ROOT_ENV, "") if worker_replay_root is None else worker_replay_root
    w_prog = environ.get("ORCH_QA_PROGRESS_ROOT", "") if worker_progress_root is None else worker_progress_root

    inferred_service_default = False
    if not w_root and not w_prog and resolved_state is not None:
        if service_default:
            inferred_service_default = True
        else:
            try:
                inferred_service_default = (resolved_state / "qa-replay" / "qa").is_dir()
            except OSError:
                inferred_service_default = False
    if inferred_service_default:
        w_root = default_diag_root
        w_prog = default_diag_root

    worker_refused = False
    worker_progress_only = False
    if w_root:
        private_for_check = resolved_state if resolved_state is not None else Path("/nonexistent-orch-state")
        worker_env = {**environ, telemetry.REPLAY_ROOT_ENV: w_root}
        worker_progress_only = (
            (bool(w_prog) and w_root == w_prog)
            or (bool(default_diag_root) and _same_path_str(w_root, default_diag_root))
        )
        modeled = worker_replay_root is not None or (service_default and inferred_service_default)
        if modeled:
            target = telemetry.replay_target("probe", QA_RECIPIENT, private_for_check, worker_env)
        else:
            target = qa_replay_target("probe", private_for_check, worker_env, progress_only=worker_progress_only)
        worker_refused = target.refused is not None
    worker_caps = WorkerCapabilities(
        replay_root="set" if w_root else "unset",
        refused=worker_refused,
        progress_only=worker_progress_only,
    )

    if dashboard_direct is not None:
        direct = dashboard_direct
    else:
        parsed_direct = _parse_env_bool(environ.get("DASHBOARD_DIRECT"))
        direct = parsed_direct if parsed_direct is not None else bool(environ.get("DASHBOARD_DB_PATH"))

    if dashboard_signin is not None:
        signin = dashboard_signin
    else:
        parsed_signin = _parse_env_bool(environ.get("DASHBOARD_SIGNIN"))
        if parsed_signin is not None:
            signin = parsed_signin
        else:
            signin = bool(
                environ.get("DASHBOARD_GITHUB_CLIENT_ID")
                and environ.get("DASHBOARD_APPROVER")
                and environ.get("DASHBOARD_ACTION_CLIENTS")
            )

    if dashboard_evidence is not None:
        evidence_state: EvidenceState = "set" if dashboard_evidence else "unset"
    else:
        ev_dir = environ.get("DASHBOARD_QA_EVIDENCE_DIR", "") if dashboard_evidence_dir is None else dashboard_evidence_dir
        if ev_dir:
            evidence_state = "set" if _absolute_normalized(ev_dir) is not None else "refused"
        else:
            parsed_ev = _parse_env_bool(environ.get("DASHBOARD_EVIDENCE"))
            evidence_state = "set" if parsed_ev is True else "unset"

    d_root = environ.get("DASHBOARD_REPLAY_ROOT", "") if dashboard_replay_root is None else dashboard_replay_root
    dash_root_path: Path | None = None
    dash_root_fd: int | None = None
    dash_replay_refused = False
    dash_replay_progress_only = False
    if d_root:
        dash_root_path, dash_root_fd, dash_replay_refused = _dashboard_root_refused(
            d_root,
            home_value=environ.get("HOME"),
            state_dir=resolved_state,
            dashboard_dir=environ.get("DASHBOARD_DIR") or None,
        )
        dash_replay_progress_only = (
            (bool(w_prog) and d_root == w_prog)
            or (bool(default_diag_root) and _same_path_str(d_root, default_diag_root))
        )

    try:
        dashboard_caps = DashboardCapabilities(
            direct=direct,
            replay_pinned=bool(d_root),
            replay_refused=dash_replay_refused,
            replay_progress_only=dash_replay_progress_only,
            evidence_dir=evidence_state,
            signin=signin,
        )

        if (
            w_root
            and d_root
            and not worker_refused
            and not dash_replay_refused
        ):
            roots_match: bool | None = w_root == d_root
        else:
            roots_match = None

        allow_stream_proof = (
            not worker_refused
            and not worker_progress_only
            and not dash_replay_refused
            and not dash_replay_progress_only
        )
        lanes_seen, readable_scenario = _collect_db_observations(
            resolved_db,
            dash_root_path,
            dash_root_fd,
            roots_match=roots_match,
            allow_stream_proof=allow_stream_proof,
        )
    finally:
        if dash_root_fd is not None:
            os.close(dash_root_fd)

    unavailable_counts = _count_unavailable_progress(resolved_progress_dir)
    observations = {
        provider: ProviderObservation(
            lanes_seen=lanes_seen[provider],
            readable_scenario_lanes=readable_scenario[provider],
            observer_unavailable_records=unavailable_counts[provider],
        )
        for provider in PROVIDERS
    }
    return Capabilities(
        worker=worker_caps,
        dashboard=dashboard_caps,
        roots_match=roots_match,
        observations=observations,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--capabilities",
        type=Path,
        help="Safe JSON capability file (booleans, enums, and counts only).",
    )
    parser.add_argument("--db", type=Path, help="Read-only orch.db path for host check.")
    parser.add_argument("--state-dir", type=Path, help="Worker state directory (defaults to ORCH_STATE_DIR).")
    parser.add_argument("--progress-dir", type=Path, help="Optional qa-progress directory.")
    parser.add_argument("--worker-replay-root", help="Worker ORCH_REPLAY_ROOT string for comparison only.")
    parser.add_argument("--worker-progress-root", help="Worker ORCH_QA_PROGRESS_ROOT string for comparison only.")
    parser.add_argument(
        "--service-default",
        action="store_true",
        help="Treat unset ORCH_REPLAY_ROOT as the qa-worker service default progress-only store.",
    )
    parser.add_argument("--dashboard-replay-root", help="Dashboard DASHBOARD_REPLAY_ROOT string for comparison only.")
    parser.add_argument(
        "--dashboard-direct",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Whether dashboard direct mode is enabled (or DASHBOARD_DIRECT / DASHBOARD_DB_PATH).",
    )
    parser.add_argument(
        "--dashboard-evidence",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Whether dashboard QA evidence dir is enabled (or DASHBOARD_EVIDENCE / DASHBOARD_QA_EVIDENCE_DIR).",
    )
    parser.add_argument("--dashboard-evidence-dir", help="Dashboard QA evidence dir path for validation only.")
    parser.add_argument(
        "--dashboard-signin",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Whether dashboard approver sign-in is configured (or DASHBOARD_SIGNIN / GitHub actions env).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format written to stdout (default: text).",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    host_flag_used = args.service_default or any(
        value is not None
        for value in (
            args.db,
            args.state_dir,
            args.progress_dir,
            args.worker_replay_root,
            args.worker_progress_root,
            args.dashboard_replay_root,
            args.dashboard_direct,
            args.dashboard_evidence,
            args.dashboard_evidence_dir,
            args.dashboard_signin,
        )
    )
    if args.capabilities is not None and host_flag_used:
        sys.stderr.write("qa_replay_readiness: --capabilities cannot be combined with host-check flags\n")
        return 2

    try:
        caps = (
            load_capabilities(args.capabilities)
            if args.capabilities is not None
            else collect_host_capabilities(
                env=env,
                db_path=args.db,
                state_dir=args.state_dir,
                progress_dir=args.progress_dir,
                worker_replay_root=args.worker_replay_root,
                worker_progress_root=args.worker_progress_root,
                service_default=args.service_default,
                dashboard_replay_root=args.dashboard_replay_root,
                dashboard_direct=args.dashboard_direct,
                dashboard_evidence=args.dashboard_evidence,
                dashboard_evidence_dir=args.dashboard_evidence_dir,
                dashboard_signin=args.dashboard_signin,
            )
        )
    except ReadinessInputError as exc:
        sys.stderr.write(f"qa_replay_readiness: {exc}\n")
        return 2

    rows = assess(caps)
    if args.format == "json":
        sys.stdout.write(json.dumps(report_to_dict(caps, rows), indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(render_text(caps, rows))
    return 0 if all(rows[provider].state == "proven" for provider in PROVIDERS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
