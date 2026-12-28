from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import pwd
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TextIO

from lib import attention, config_home, job_detail
from lib.account_doctor import no_ssh_path, ssh_argv
from lib.harness_env import account_home_env, account_unset
from lib.machines_yml import Device, MachinesConfig, load_machines_yml
from lib.project_identity import normalize_repo
from lib.qa_capabilities import MEASURED, UNAVAILABLE, UNVERIFIED
from lib.queue import HARNESS_ACTIONS, SLOTS_TABLE, Candidate, QueueError
from lib.remote import PROBE_TIMEOUT_SECONDS, ByteTransport, SshTransport, _login
from lib.schema import HARNESSES

UNQUALIFIED = "qa-proof-unqualified"
SETTLED_EVENT = "qa-proof-settled"
CAPABILITY_UNQUALIFIED = "capability-unqualified"
ATTEMPT_UNCONFIRMED = "attempt-unconfirmed"
HOST_CAPABILITY_PROBES: Mapping[str, tuple[str, ...]] = MappingProxyType({"docker": ("docker", "info")})
JOB_CAPABILITIES = "required_capabilities"
PROBE_WORKERS = 16
UNREADABLE = "Requirement unreadable. Next owner: operator. Next step: repair the stored requirement."
REQUIREMENTS_TABLE = "qa_proof_requirements"
RECEIPTS_TABLE = "qa_proof_receipts"
ATTEMPTS_TABLE = "qa_proof_attempts"
UNSTARTED_EVENTS = ("requeued-early-exit", "failed-unstarted")
MAX_AGE_LIMIT_SECONDS = 86400.0
VALID_STATUSES = frozenset({MEASURED, UNAVAILABLE, UNVERIFIED})

REASON_NO_RECEIPT = "no receipt"
REASON_WRONG_REPO = "wrong repo"
REASON_WRONG_RUNNER = "wrong runner"
REASON_WRONG_ACCOUNT = "wrong account"
REASON_WRONG_ENVIRONMENT = "wrong environment"
REASON_PROBE_CHANGED = "probe changed"
REASON_DATED_IN_FUTURE = "dated in the future"
REASON_STALE = "stale"
REASON_CAPABILITY_UNAVAILABLE = "capability unavailable"
REASON_CAPABILITY_UNVERIFIED = "capability unverified"

_UNCONFIRMED = "attempt unconfirmed:"
_BEGIN = "ORCH-PROOF-BEGIN"
_USER = "ORCH-PROOF-USER"
_CAPABILITY = "ORCH-PROOF-CAP"
_END = "ORCH-PROOF-END"
_ISOLATION_FAILED = 125
_HOME_VARIABLES = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{field} must be a non-empty string without NUL bytes")
    return value


def _require_finite_float(
    value: object, field: str, *, positive: bool = False, maximum: float | None = None
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number")
    result = float(value)
    if positive and result <= 0:
        raise ValueError(f"{field} must be > 0")
    if maximum is not None and result > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return result


def _require_member(value: object, allowed: Sequence[str], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"unknown {field} {value!r}")
    return value


def _normalize_probes(probes: Mapping[str, Sequence[str]]) -> dict[str, tuple[str, ...]]:
    if not isinstance(probes, Mapping) or not probes:
        raise ValueError("probes must be a non-empty mapping")
    normalized: dict[str, tuple[str, ...]] = {}
    for capability, argv in probes.items():
        cap = _require_text(capability, "capability")
        if isinstance(argv, (str, bytes, bytearray)) or not isinstance(argv, Sequence) or not argv:
            raise ValueError(f"probe for {cap!r} must be a non-empty string sequence")
        items: list[str] = []
        for idx, arg in enumerate(argv):
            if not isinstance(arg, str) or "\x00" in arg or (idx == 0 and not arg.strip()):
                raise ValueError(f"probe for {cap!r} contains an invalid argument")
            items.append(arg)
        normalized[cap] = tuple(items)
    return dict(sorted(normalized.items()))


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _canonical_sha256(payload: object) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CapabilityResult:
    status: str
    exit_code: int | None = None

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"unknown capability status {self.status!r}")
        if self.exit_code is not None and (
            isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int)
        ):
            raise ValueError("exit_code must be an integer or None")


@dataclass(frozen=True)
class Requirement:
    repo: str
    action: str
    probes: Mapping[str, tuple[str, ...]]
    max_age_seconds: float
    set_by: str
    set_at: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo", normalize_repo(self.repo))
        object.__setattr__(self, "action", _require_member(self.action, HARNESS_ACTIONS, "action"))
        object.__setattr__(self, "probes", MappingProxyType(_normalize_probes(self.probes)))
        max_age = _require_finite_float(
            self.max_age_seconds, "max_age_seconds", positive=True, maximum=MAX_AGE_LIMIT_SECONDS
        )
        object.__setattr__(self, "max_age_seconds", max_age)
        _require_text(self.set_by, "set_by")
        object.__setattr__(self, "set_at", _require_finite_float(self.set_at, "set_at"))

    @property
    def probe_digest(self) -> str:
        return probe_digest(self.probes)


@dataclass(frozen=True)
class Receipt:
    repo: str
    harness: str
    account: str
    device: str
    environment_digest: str
    probe_digest: str
    capabilities: Mapping[str, CapabilityResult]
    observed_at: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo", normalize_repo(self.repo))
        object.__setattr__(self, "harness", _require_member(self.harness, HARNESSES, "harness"))
        for field in ("account", "device", "environment_digest", "probe_digest"):
            _require_text(getattr(self, field), field)
        if not isinstance(self.capabilities, Mapping):
            raise ValueError("capabilities must be a mapping")
        normalized: dict[str, CapabilityResult] = {}
        for capability, result in self.capabilities.items():
            cap = _require_text(capability, "capability")
            if not isinstance(result, CapabilityResult):
                raise ValueError(f"capability {cap!r} must map to CapabilityResult")
            normalized[cap] = result
        object.__setattr__(self, "capabilities", MappingProxyType(dict(sorted(normalized.items()))))
        object.__setattr__(self, "observed_at", _require_finite_float(self.observed_at, "observed_at"))


@dataclass(frozen=True)
class Verdict:
    ok: bool
    missing: tuple[str, ...] = ()
    reason: str = ""


def probe_digest(probes: Mapping[str, Sequence[str]]) -> str:
    return _canonical_sha256({name: list(argv) for name, argv in _normalize_probes(probes).items()})


def environment_digest(config: MachinesConfig, device: Device, harness: str, account: str) -> str:
    if not isinstance(config, MachinesConfig) or not isinstance(device, Device):
        raise TypeError("config must be MachinesConfig and device must be Device")
    _require_member(harness, HARNESSES, "harness")
    if harness not in device.harnesses:
        raise ValueError(f"harness {harness!r} is not configured on device {device.name!r}")
    if config.device(device.name) != device:
        raise ValueError(f"device {device.name!r} does not match MachinesConfig")
    _require_text(account, "account")
    account_home = config.account_home(device.name, harness, account)
    return _canonical_sha256(
        {
            "device": device.name,
            "local": device.local,
            "ssh_alias": device.ssh_alias_for(harness),
            "bot": device.harnesses[harness],
            "login": device.login_for(harness),
            "workdir_root": device.workdir_for(harness),
            "factory_root": device.factory_root_for(harness),
            "home": device.home_for(harness),
            "account_home": account_home,
        }
    )


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _requirement_from_row(row: Sequence[object]) -> Requirement:
    requirement = Requirement(
        repo=str(row[0]),
        action=str(row[1]),
        probes=json.loads(str(row[2])),
        max_age_seconds=float(row[4]),
        set_by=str(row[5]),
        set_at=float(row[6]),
    )
    if str(row[3]) != requirement.probe_digest:
        raise ValueError("stored requirement probe_digest does not match probes_json")
    return requirement


def _receipt_from_row(row: Sequence[object]) -> Receipt:
    raw_caps = json.loads(str(row[6]))
    if not isinstance(raw_caps, Mapping):
        raise ValueError("stored capabilities_json must be a JSON object")
    capabilities: dict[str, CapabilityResult] = {}
    for name, payload in raw_caps.items():
        if not isinstance(payload, Mapping):
            raise ValueError(f"stored capability {name!r} must be a JSON object")
        status = payload.get("status")
        if not isinstance(status, str):
            raise ValueError(f"stored capability {name!r} missing string status")
        capabilities[name] = CapabilityResult(status, payload.get("exit_code"))
    return Receipt(
        repo=str(row[0]),
        harness=str(row[1]),
        account=str(row[2]),
        device=str(row[3]),
        environment_digest=str(row[4]),
        probe_digest=str(row[5]),
        capabilities=capabilities,
        observed_at=float(row[7]),
    )


def require(
    connection: sqlite3.Connection,
    repo: str,
    action: str,
    probes: Mapping[str, Sequence[str]],
    max_age_seconds: float,
    set_by: str,
    set_at: float,
) -> Requirement:
    requirement = Requirement(repo, action, probes, max_age_seconds, set_by, set_at)
    probes_json = _canonical_json({k: list(v) for k, v in requirement.probes.items()})
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {REQUIREMENTS_TABLE} ("
        "repo TEXT NOT NULL, action TEXT NOT NULL, probes_json TEXT NOT NULL, "
        "probe_digest TEXT NOT NULL, "
        "max_age_seconds REAL NOT NULL CHECK (max_age_seconds > 0 AND max_age_seconds <= 86400), "
        "set_by TEXT NOT NULL, set_at REAL NOT NULL, PRIMARY KEY (repo, action))"
    )
    connection.execute(
        f"INSERT INTO {REQUIREMENTS_TABLE} "
        "(repo, action, probes_json, probe_digest, max_age_seconds, set_by, set_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(repo, action) DO UPDATE SET "
        "probes_json = excluded.probes_json, probe_digest = excluded.probe_digest, "
        "max_age_seconds = excluded.max_age_seconds, set_by = excluded.set_by, set_at = excluded.set_at",
        (
            requirement.repo,
            requirement.action,
            probes_json,
            requirement.probe_digest,
            requirement.max_age_seconds,
            requirement.set_by,
            requirement.set_at,
        ),
    )
    return requirement


def withdraw(connection: sqlite3.Connection, repo: str, action: str) -> bool:
    normalized_repo = normalize_repo(repo)
    _require_member(action, HARNESS_ACTIONS, "action")
    if not _table_exists(connection, REQUIREMENTS_TABLE):
        return False
    cur = connection.execute(
        f"DELETE FROM {REQUIREMENTS_TABLE} WHERE repo = ? AND action = ?",
        (normalized_repo, action),
    )
    return cur.rowcount > 0


def get_requirement(connection: sqlite3.Connection, repo: str, action: str) -> Requirement | None:
    normalized_repo = normalize_repo(repo)
    _require_member(action, HARNESS_ACTIONS, "action")
    if not _table_exists(connection, REQUIREMENTS_TABLE):
        return None
    row = connection.execute(
        f"SELECT repo, action, probes_json, probe_digest, max_age_seconds, set_by, set_at "
        f"FROM {REQUIREMENTS_TABLE} WHERE repo = ? AND action = ?",
        (normalized_repo, action),
    ).fetchone()
    return None if row is None else _requirement_from_row(row)


def _requirement_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        f"SELECT repo, action, probes_json, probe_digest, max_age_seconds, set_by, set_at "
        f"FROM {REQUIREMENTS_TABLE} ORDER BY repo, action"
    ).fetchall()


def load_requirements(connection: sqlite3.Connection) -> dict[tuple[str, str], Requirement]:
    if not _table_exists(connection, REQUIREMENTS_TABLE):
        return {}
    requirements = map(_requirement_from_row, _requirement_rows(connection))
    return {(req.repo, req.action): req for req in requirements}


def store(connection: sqlite3.Connection, receipt: Receipt) -> bool:
    if not isinstance(receipt, Receipt):
        raise TypeError("receipt must be a Receipt")
    capabilities_json = _canonical_json(
        {k: {"status": v.status, "exit_code": v.exit_code} for k, v in receipt.capabilities.items()}
    )
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {RECEIPTS_TABLE} ("
        "repo TEXT NOT NULL, harness TEXT NOT NULL, account TEXT NOT NULL, device TEXT NOT NULL, "
        "environment_digest TEXT NOT NULL, probe_digest TEXT NOT NULL, "
        "capabilities_json TEXT NOT NULL, observed_at REAL NOT NULL, "
        "PRIMARY KEY (repo, harness, account, device))"
    )
    cur = connection.execute(
        f"INSERT INTO {RECEIPTS_TABLE} "
        "(repo, harness, account, device, environment_digest, probe_digest, capabilities_json, observed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(repo, harness, account, device) DO UPDATE SET "
        "environment_digest = excluded.environment_digest, probe_digest = excluded.probe_digest, "
        "capabilities_json = excluded.capabilities_json, observed_at = excluded.observed_at "
        f"WHERE excluded.observed_at >= {RECEIPTS_TABLE}.observed_at",
        (
            receipt.repo,
            receipt.harness,
            receipt.account,
            receipt.device,
            receipt.environment_digest,
            receipt.probe_digest,
            capabilities_json,
            receipt.observed_at,
        ),
    )
    return cur.rowcount == 1


def get_receipt(
    connection: sqlite3.Connection, repo: str, harness: str, account: str, device: str
) -> Receipt | None:
    normalized_repo = normalize_repo(repo)
    _require_member(harness, HARNESSES, "harness")
    _require_text(account, "account")
    _require_text(device, "device")
    if not _table_exists(connection, RECEIPTS_TABLE):
        return None
    row = connection.execute(
        f"SELECT repo, harness, account, device, environment_digest, probe_digest, capabilities_json, observed_at "
        f"FROM {RECEIPTS_TABLE} WHERE repo = ? AND harness = ? AND account = ? AND device = ?",
        (normalized_repo, harness, account, device),
    ).fetchone()
    return None if row is None else _receipt_from_row(row)


def assess(
    requirement: Requirement,
    receipt: Receipt | None,
    *,
    harness: str,
    account: str,
    device: str,
    environment: str,
    now: float,
) -> Verdict:
    if receipt is None:
        return Verdict(False, reason=REASON_NO_RECEIPT)
    if receipt.repo != requirement.repo:
        return Verdict(False, reason=REASON_WRONG_REPO)
    if receipt.harness != harness:
        return Verdict(False, reason=REASON_WRONG_RUNNER)
    if receipt.account != account:
        return Verdict(False, reason=REASON_WRONG_ACCOUNT)
    if receipt.device != device or receipt.environment_digest != environment:
        return Verdict(False, reason=REASON_WRONG_ENVIRONMENT)
    if receipt.probe_digest != requirement.probe_digest:
        return Verdict(False, reason=REASON_PROBE_CHANGED)
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        return Verdict(False, reason=REASON_DATED_IN_FUTURE)
    if now < receipt.observed_at:
        return Verdict(False, reason=REASON_DATED_IN_FUTURE)
    if now - receipt.observed_at > requirement.max_age_seconds:
        return Verdict(False, reason=REASON_STALE)
    missing: list[str] = []
    has_unavailable = False
    for capability in sorted(requirement.probes):
        result = receipt.capabilities.get(capability)
        if result is not None and result.status == MEASURED:
            continue
        missing.append(capability)
        if result is not None and result.status == UNAVAILABLE:
            has_unavailable = True
    if missing:
        reason = REASON_CAPABILITY_UNAVAILABLE if has_unavailable else REASON_CAPABILITY_UNVERIFIED
        return Verdict(False, missing=tuple(missing), reason=reason)
    return Verdict(True)


def claim_requirements(connection: sqlite3.Connection) -> dict[tuple[str, str], Requirement | None]:
    if not _table_exists(connection, REQUIREMENTS_TABLE):
        return {}
    requirements: dict[tuple[str, str], Requirement | None] = {}
    for row in _requirement_rows(connection):
        key = (row[0].lower(), row[1])
        try:
            requirements[key] = _requirement_from_row(row)
        except (TypeError, ValueError):
            requirements[key] = None
    prune_holds(connection)
    return requirements


def _retry_held_at_any_head(connection: sqlite3.Connection) -> str:
    """A merge-only retry can wait on an attempt at the PR's new head, not the failed job's."""
    if not _table_exists(connection, REQUIREMENTS_TABLE) or not _table_exists(connection, ATTEMPTS_TABLE):
        return "0"
    return f"""(
        needs_attention.detail LIKE '{_UNCONFIRMED}%' AND EXISTS (
            SELECT 1 FROM jobs AS j
            JOIN {REQUIREMENTS_TABLE} AS r ON r.repo = lower(j.repo) AND r.action = j.action
            JOIN {ATTEMPTS_TABLE} AS attempt
              ON attempt.repo = r.repo AND attempt.action = r.action
             AND attempt.ticket_id IS j.ticket_id AND attempt.source_comment_id IS j.source_comment_id
            WHERE j.state = 'failed' AND j.failure_handled = 0 AND attempt.state = 'submitted'
              AND r.repo = needs_attention.repo AND j.ticket_id = needs_attention.ticket_id
        )
    )"""


def prune_holds(connection: sqlite3.Connection, *, besides: str | None = None) -> None:
    """Drop each qualification flag that no queued job or held retry needs.

    `besides` is a job just queued: its next claim raises any flag it needs."""
    if not _table_exists(connection, REQUIREMENTS_TABLE) or not _table_exists(connection, "needs_attention"):
        return
    connection.execute(
        f"""
        DELETE FROM needs_attention WHERE reason = ? AND NOT {_retry_held_at_any_head(connection)} AND NOT EXISTS (
            SELECT 1 FROM jobs AS j JOIN {REQUIREMENTS_TABLE} AS r
              ON r.repo = lower(j.repo) AND r.action = j.action
            WHERE j.state = 'queued' AND r.repo = needs_attention.repo
              AND j.ticket_id = needs_attention.ticket_id AND j.id IS NOT ?
        )
        """,
        (UNQUALIFIED, besides),
    )


def _assess_pair(
    connection: sqlite3.Connection,
    config: MachinesConfig,
    requirement: Requirement,
    harness: str,
    account: str,
    device: Device,
    now: float,
) -> Verdict:
    try:
        receipt = get_receipt(connection, requirement.repo, harness, account, device.name)
        environment = environment_digest(config, device, harness, account)
        return assess(
            requirement, receipt, harness=harness, account=account,
            device=device.name, environment=environment, now=now,
        )
    except (TypeError, ValueError):
        return Verdict(False, reason="receipt or environment unreadable")


def qualify(
    connection: sqlite3.Connection,
    config: MachinesConfig,
    requirement: Requirement | None,
    harness: str,
    pairs: Iterable[tuple[str, Device]],
    now: float,
) -> tuple[set[tuple[str, str]], str | None]:
    if requirement is None:
        return set(), UNREADABLE
    qualified = set()
    failures = {}
    for account, device in pairs:
        key = (account, device.name)
        verdict = _assess_pair(connection, config, requirement, harness, account, device, now)
        if verdict.ok:
            qualified.add(key)
        else:
            failures[key] = verdict
    if qualified:
        return qualified, None
    if not failures:
        return qualified, _detail(
            requirement.probes, f"no signed-in pair for {harness}",
            f"sign an account in on a device serving {harness}",
        )
    account, name = min(failures, key=lambda pair: (len(failures[pair].missing or requirement.probes), pair))
    failure = failures[account, name]
    missing = failure.missing or requirement.probes
    step = "run measure for this pair"
    if failure.reason == REASON_CAPABILITY_UNAVAILABLE:
        step = "enable the missing capabilities for this account, then measure"
    elif failure.reason == REASON_CAPABILITY_UNVERIFIED:
        step = "measure again because the probe was inconclusive"
    return qualified, _detail(missing, f"{failure.reason} for {harness}/{account} on {name}", step)


def host_requirement(capability: str, max_age_seconds: float) -> Requirement:
    """Host receipts share the repo receipts' table: GitHub never issues an owner named `_host`."""
    probes = {capability: HOST_CAPABILITY_PROBES[capability]}
    return Requirement(f"_host/{capability}", "build", probes, max_age_seconds, "factory", 0.0)


def job_capabilities(detail: str | None) -> dict[str, float]:
    required = (job_detail.as_object(detail) or {}).get(JOB_CAPABILITIES)
    return required if isinstance(required, dict) else {}


_JOB_REQUIRES = (
    f"json_extract(CASE WHEN json_valid(jobs.detail) THEN jobs.detail END, '$.{JOB_CAPABILITIES}') IS NOT NULL"
)


def queued_capabilities(connection: sqlite3.Connection) -> dict[str, dict[str, float]]:
    return {
        str(job_id): required
        for job_id, detail in connection.execute(
            f"SELECT id, detail FROM jobs WHERE state = 'queued' AND {_JOB_REQUIRES}"
        )
        if (required := job_capabilities(detail))
    }


def prune_capability_holds(connection: sqlite3.Connection) -> None:
    if _table_exists(connection, "needs_attention"):
        connection.execute(
            f"""
            DELETE FROM needs_attention WHERE reason = ? AND NOT EXISTS (
                SELECT 1 FROM jobs WHERE state = 'queued' AND lower(jobs.repo) = needs_attention.repo
                  AND jobs.ticket_id = needs_attention.ticket_id AND {_JOB_REQUIRES}
            )
            """,
            (CAPABILITY_UNQUALIFIED,),
        )


def capability_held(connection: sqlite3.Connection) -> bool:
    return _table_exists(connection, "needs_attention") and connection.execute(
        "SELECT 1 FROM needs_attention WHERE reason = ? LIMIT 1", (CAPABILITY_UNQUALIFIED,)
    ).fetchone() is not None


def qualify_capabilities(
    connection: sqlite3.Connection,
    config: MachinesConfig,
    required: Mapping[str, float],
    harness: str,
    pairs: Iterable[tuple[str, Device]],
    now: float,
) -> tuple[set[tuple[str, str]], str | None]:
    """The pairs whose receipts prove every required capability, or none and why."""
    remaining = list(pairs)
    qualified: set[tuple[str, str]] = set()
    for capability, max_age in sorted(required.items()):
        try:
            requirement = host_requirement(capability, max_age)
        except (KeyError, TypeError, ValueError):
            return set(), _detail(
                [capability], "this factory cannot measure the capability", "correct the ticket's requirement"
            )
        qualified, detail = qualify(connection, config, requirement, harness, remaining, now)
        if detail is not None:
            return set(), detail
        remaining = [(account, device) for account, device in remaining if (account, device.name) in qualified]
    return qualified, None


def _detail(capabilities: Iterable[str], reason: str, step: str) -> str:
    remedy = f"Next owner: operator. Next step: {step}."
    detail = f"{reason[:200]}. {remedy} Missing: {', '.join(capabilities)}"
    return " ".join(detail.split())[:attention.DETAIL_LIMIT]


def hold(
    connection: sqlite3.Connection, job: Candidate, detail: str | None, now: float, reason: str = UNQUALIFIED
) -> None:
    connection.execute(
        "UPDATE jobs SET last_activity_at = ? WHERE id = ? AND state = 'queued' "
        "AND last_activity_at <= ? - min(30, timeout_seconds / 2.0)",
        (now, job.id, now),
    )
    if detail is None:
        return
    _raise_flag(connection, (job.repo.lower(), job.ticket_id, reason), detail, now)


def _raise_flag(connection: sqlite3.Connection, key: attention.Key, detail: str, now: float) -> None:
    if _table_exists(connection, "needs_attention"):
        current = connection.execute(
            "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?", key
        ).fetchone()
        if current is not None and current[0] == detail:
            return
    attention.raise_flag(connection, key, detail, now)


def clear_hold(connection: sqlite3.Connection, job: Candidate, reason: str = UNQUALIFIED) -> None:
    if _table_exists(connection, "needs_attention"):
        connection.execute(
            "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ? "
            f"AND NOT {_retry_held_at_any_head(connection)}",
            (job.repo.lower(), job.ticket_id, reason),
        )


def no_qualification_hold(connection: sqlite3.Connection) -> str:
    if not _table_exists(connection, "needs_attention"):
        return ""
    capability = f"""
        AND NOT (
            {_JOB_REQUIRES} AND EXISTS (
                SELECT 1 FROM needs_attention AS flag WHERE flag.reason = '{CAPABILITY_UNQUALIFIED}'
                  AND flag.repo = lower(jobs.repo) AND flag.ticket_id = jobs.ticket_id
            )
        )
    """
    if not _table_exists(connection, REQUIREMENTS_TABLE):
        return capability
    return capability + f"""
        AND NOT EXISTS (
            SELECT 1 FROM needs_attention AS flag JOIN {REQUIREMENTS_TABLE} AS r ON r.repo = flag.repo
            WHERE flag.reason = '{UNQUALIFIED}' AND flag.repo = lower(jobs.repo)
              AND flag.ticket_id = jobs.ticket_id AND r.action = jobs.action
        )
    """


def no_submitted_attempt_for_job(connection: sqlite3.Connection) -> str:
    if not _table_exists(connection, ATTEMPTS_TABLE):
        return ""
    return f"""
        AND NOT EXISTS (
            SELECT 1 FROM {ATTEMPTS_TABLE} AS attempt
            WHERE attempt.job_id = jobs.id AND attempt.state = 'submitted'
        )
    """


def open_submission(connection: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    job = connection.execute(
        "SELECT repo, action, ticket_id, source_comment_id, head FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return None if job is None else open_submission_for_scope(connection, *job)


def open_submission_for_scope(
    connection: sqlite3.Connection,
    repo: str,
    action: str,
    ticket_id: str,
    source_comment_id: str | None,
    head: str | None,
) -> sqlite3.Row | None:
    if not _table_exists(connection, REQUIREMENTS_TABLE) or not _table_exists(connection, ATTEMPTS_TABLE):
        return None
    return connection.execute(
        f"""
        SELECT attempt.* FROM {REQUIREMENTS_TABLE} AS r
        JOIN {ATTEMPTS_TABLE} AS attempt ON attempt.repo = r.repo AND attempt.action = r.action
        WHERE r.repo = ? AND r.action = ? AND attempt.ticket_id IS ? AND attempt.source_comment_id IS ?
          AND attempt.head IS ? AND attempt.state = 'submitted'
        ORDER BY attempt.id DESC LIMIT 1
        """,
        (repo.lower(), action, ticket_id, source_comment_id, head),
    ).fetchone()


def flag_unconfirmed(
    connection: sqlite3.Connection, repo: str, ticket_id: str, attempt: sqlite3.Row, now: float
) -> str:
    detail = unconfirmed_detail(attempt)
    _raise_flag(connection, (repo.lower(), ticket_id, UNQUALIFIED), detail, now)
    return detail


def unconfirmed_detail(attempt: sqlite3.Row) -> str:
    pair = f"{attempt['harness']}/{attempt['account']} on {attempt['device']}"
    detail = (
        f"{_UNCONFIRMED} job {attempt['job_id'][:8]} may still run as {pair[:200]}. "
        "Next owner: operator. Next step: confirm all affected workers are gone before withdrawing the requirement."
    )
    return " ".join(detail.split())[:attention.DETAIL_LIMIT]


def unplaced_candidates(
    connection: sqlite3.Connection, candidates: list[Candidate], now: float, *, cloud: bool
) -> list[Candidate]:
    requirements = claim_requirements(connection)
    prune_capability_holds(connection)
    capabilities = queued_capabilities(connection)
    if not requirements and not capabilities:
        return candidates
    cause = "cloud sandboxes carry no measured qualification" if cloud else "claim has no account and device"
    step = "route to a qualified local pair or withdraw the requirement"
    eligible = []
    for job in candidates:
        key = (job.repo.lower(), job.action)
        if key in requirements:
            requirement = requirements[key]
            detail = UNREADABLE if requirement is None else _detail(requirement.probes, cause, step)
            hold(connection, job, detail, now)
        elif job.id in capabilities:
            hold(connection, job, _detail(capabilities[job.id], cause, step), now, CAPABILITY_UNQUALIFIED)
        else:
            eligible.append(job)
    return eligible


def _latest_attempt(connection: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    if not _table_exists(connection, ATTEMPTS_TABLE):
        return None
    return connection.execute(
        f"SELECT * FROM {ATTEMPTS_TABLE} WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()


def record_claim(
    connection: sqlite3.Connection,
    job_id: str,
    harness: str,
    account: str,
    device: str,
    now: float,
    *,
    required: bool,
) -> None:
    """A tracked job stays tracked once its requirement is withdrawn: its latest attempt is then always
    its current claim, so a later run never settles an earlier submission."""
    tracked = required or _latest_attempt(connection, job_id) is not None
    if not tracked:
        return
    connection.execute(
        f"CREATE TABLE IF NOT EXISTS {ATTEMPTS_TABLE} ("
        "id INTEGER PRIMARY KEY, job_id TEXT NOT NULL, repo TEXT NOT NULL, ticket_id TEXT, action TEXT, "
        "source_comment_id TEXT, head TEXT, harness TEXT NOT NULL, account TEXT NOT NULL, "
        "device TEXT NOT NULL, claimed_at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'claimed' "
        "CHECK (state IN ('claimed', 'submitted', 'refused', 'ended')), "
        "submitted_at REAL, settled_at REAL, events_seen INTEGER NOT NULL DEFAULT 0)"
    )
    connection.execute(
        f"CREATE INDEX IF NOT EXISTS {ATTEMPTS_TABLE}_job ON {ATTEMPTS_TABLE} (job_id)"
    )
    connection.execute(
        f"INSERT INTO {ATTEMPTS_TABLE} "
        "(job_id, repo, ticket_id, action, source_comment_id, head, harness, account, device, claimed_at) "
        "SELECT id, lower(repo), ticket_id, action, source_comment_id, head, ?, ?, ?, ? "
        "FROM jobs WHERE id = ?",
        (harness, account, device, now, job_id),
    )


def submit(
    connection: sqlite3.Connection, config: Callable[[], MachinesConfig], job_id: str, now: float
) -> None:
    """Recheck the claimed pair and record its submission, in the transaction that records the worker.

    When the slot's earlier worker already ended its attempt, the new worker gets an attempt of its own."""
    attempt = _latest_attempt(connection, job_id)
    if attempt is None or attempt["state"] not in ("claimed", "ended"):
        return
    harness, account, name = attempt["harness"], attempt["account"], attempt["device"]
    try:
        requirement = get_requirement(connection, attempt["repo"], attempt["action"])
    except (TypeError, ValueError):
        raise QueueError(f"start refused: requirement unreadable for {harness}/{account} on {name}") from None
    if requirement is not None:
        pending = open_submission(connection, job_id)
        if pending is not None:
            raise QueueError(f"start refused: {unconfirmed_detail(pending)}")
        placed = config()
        device = placed.device(name)
        verdict = (
            Verdict(False, reason="device not configured") if device is None
            else _assess_pair(connection, placed, requirement, harness, account, device, now)
        )
        if not verdict.ok:
            raise QueueError(f"start refused: {verdict.reason} for {harness}/{account} on {name}")
    events_seen = 0
    if _table_exists(connection, "job_events"):
        (events_seen,) = connection.execute("SELECT COALESCE(MAX(id), 0) FROM job_events").fetchone()
    if attempt["state"] == "ended":
        connection.execute(
            f"INSERT INTO {ATTEMPTS_TABLE} "
            "(job_id, repo, ticket_id, action, source_comment_id, head, harness, account, device, claimed_at, "
            "state, submitted_at, events_seen) "
            "SELECT job_id, repo, ticket_id, action, source_comment_id, head, harness, account, device, claimed_at, "
            f"'submitted', ?, ? FROM {ATTEMPTS_TABLE} WHERE id = ?",
            (now, events_seen, attempt["id"]),
        )
        return
    connection.execute(
        f"UPDATE {ATTEMPTS_TABLE} SET state = 'submitted', submitted_at = ?, events_seen = ? WHERE id = ?",
        (now, events_seen, attempt["id"]),
    )


def settle_released(connection: sqlite3.Connection, job_id: str, now: float) -> None:
    """Settle the job's current attempt, its worker confirmed gone."""
    attempt = _latest_attempt(connection, job_id)
    if attempt is not None:
        _settle_gone(connection, attempt["id"], now)


def settle_never_ran(connection: sqlite3.Connection, job_id: str, now: float) -> None:
    """Refuse the job's current attempt, its harness proven never to have run."""
    attempt = _latest_attempt(connection, job_id)
    if attempt is not None:
        _settle_gone(connection, attempt["id"], now, submitted="refused")


def settle_orphan(
    connection: sqlite3.Connection, job_id: str, *, device: str, harness: str, lost_at: float, now: float
) -> None:
    """Settle the attempt the job lost at lost_at, its worker confirmed gone.

    The job may have been claimed again since, so a held slot's attempt is never the lost one."""
    if not _table_exists(connection, ATTEMPTS_TABLE):
        return
    lost = connection.execute(
        f"""
        SELECT id, device, harness FROM {ATTEMPTS_TABLE} AS attempt
        WHERE job_id = ? AND claimed_at <= ? AND NOT (
            EXISTS (SELECT 1 FROM {SLOTS_TABLE} AS slot WHERE slot.job_id = attempt.job_id)
            AND id = (SELECT MAX(id) FROM {ATTEMPTS_TABLE} AS other WHERE other.job_id = attempt.job_id)
        )
        ORDER BY id DESC LIMIT 1
        """,
        (job_id, lost_at),
    ).fetchone()
    if lost is not None and (lost["device"], lost["harness"]) == (device, harness):
        _settle_gone(connection, lost["id"], now)


def _settle_gone(
    connection: sqlite3.Connection, attempt_id: int, now: float, *, submitted: str = "ended"
) -> None:
    connection.execute(
        f"UPDATE {ATTEMPTS_TABLE} SET settled_at = ?, "
        "state = CASE state WHEN 'claimed' THEN 'refused' ELSE ? END "
        "WHERE id = ? AND state IN ('claimed', 'submitted')",
        (now, submitted, attempt_id),
    )
    prune_holds(connection)


def settle_unstarted(connection: sqlite3.Connection, now: float) -> None:
    """Refuse every attempt whose harness provably never ran.

    A claimed attempt without a slot never recorded a worker, which every start does before it launches.
    A submitted one is found by its event, for a runner older than settle_never_ran.
    """
    if not _table_exists(connection, ATTEMPTS_TABLE):
        return
    connection.execute(
        f"UPDATE {ATTEMPTS_TABLE} SET state = 'refused', settled_at = ? WHERE state = 'claimed' "
        f"AND NOT EXISTS (SELECT 1 FROM {SLOTS_TABLE} AS slot WHERE slot.job_id = {ATTEMPTS_TABLE}.job_id)",
        (now,),
    )
    if not _table_exists(connection, "job_events"):
        return
    connection.execute(
        f"UPDATE {ATTEMPTS_TABLE} SET state = 'refused', settled_at = ? WHERE state = 'submitted' "
        f"AND id = (SELECT MAX(id) FROM {ATTEMPTS_TABLE} AS other WHERE other.job_id = {ATTEMPTS_TABLE}.job_id) "
        f"AND EXISTS (SELECT 1 FROM job_events AS event WHERE event.job_id = {ATTEMPTS_TABLE}.job_id "
        f"AND event.event IN (?, ?) AND event.id > {ATTEMPTS_TABLE}.events_seen)",
        (now, *UNSTARTED_EVENTS),
    )


def settle(connection: sqlite3.Connection, attempt_id: int, by: str, now: float) -> bool:
    """Move a submitted attempt to ended after an operator confirms its worker is gone."""
    if isinstance(attempt_id, bool) or not isinstance(attempt_id, int):
        raise ValueError("attempt_id must be an integer")
    operator = _require_text(by, "by")
    settled_at = _require_finite_float(now, "now")
    if not _table_exists(connection, ATTEMPTS_TABLE):
        return False
    row = connection.execute(
        f"SELECT job_id, state FROM {ATTEMPTS_TABLE} WHERE id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None or row[1] != "submitted":
        return False
    cur = connection.execute(
        f"UPDATE {ATTEMPTS_TABLE} SET state = 'ended', settled_at = ? "
        "WHERE id = ? AND state = 'submitted'",
        (settled_at, attempt_id),
    )
    if cur.rowcount != 1:
        return False
    from lib import job_state

    job_state.record_job_event(
        connection,
        str(row[0]),
        SETTLED_EVENT,
        f"attempt {attempt_id} confirmed gone by {operator}",
        settled_at,
    )
    return True


def _effective_user() -> str:
    return pwd.getpwuid(os.geteuid()).pw_name


def _run_discarding_output(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> int:
    return subprocess.run(
        list(argv),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    ).returncode


def _exit_result(code: int) -> CapabilityResult:
    return CapabilityResult(MEASURED if code == 0 else UNAVAILABLE, code)


def _account_binding(
    harness: str, account_home: str | None, login_home: str
) -> tuple[tuple[str, ...], dict[str, str]]:
    """The variables to drop and those to set so a probe sees only this account's directories and login.

    The inherited environment may point at another account, so the device's own login, which has no
    account_home, is bound too."""
    bound = {"HOME": login_home, **account_home_env(harness, account_home)}
    dropped = {*_HOME_VARIABLES, *account_unset(harness, login_home), *account_home_env(harness, login_home)}
    return tuple(sorted(dropped)), bound


def _probe_words(argv: Sequence[str]) -> str:
    """argv as shell words, the program always quoted: shlex.quote leaves `A=b` and `then` bare,
    which bash reads as an assignment and a keyword."""
    program = "'" + argv[0].replace("'", "'\"'\"'") + "'"
    return " ".join((program, *map(shlex.quote, argv[1:])))


def _build_ssh_script(
    probes: Mapping[str, Sequence[str]],
    harness: str,
    account_home: str | None,
    login_home: str | None,
    expected_user: str,
) -> str:
    dropped, bound = _account_binding(harness, account_home, login_home or "~")
    # With HOME unset, bash expands a bare ~ to the user's passwd home.
    words = " ".join(
        f"{name}={value if value == '~' else shlex.quote(value)}" for name, value in sorted(bound.items())
    )
    steps = [
        f"unset {' '.join(dropped)} || exit {_ISOLATION_FAILED};",
        f"export {words} || exit {_ISOLATION_FAILED};",
    ]
    steps += [
        f"code=0; ({_probe_words(argv)} </dev/null >/dev/null 2>&1) || code=$?; "
        f"printf '{_CAPABILITY} %d %d\\n' {index} \"$code\";"
        for index, argv in enumerate(probes.values())
    ]
    inner = " ".join((
        "set +exvT; trap - DEBUG;",
        f"printf '\\n%s\\n' {_BEGIN};",
        "u=$(id -un 2>/dev/null) || u=;",
        f"printf '{_USER} %s\\n' \"$u\";",
        f'if [ "$u" = {shlex.quote(expected_user)} ]; then',
        f"( {' '.join(steps)} ) || exit {_ISOLATION_FAILED};",
        "fi;",
        f"printf '%s\\n' {_END};",
    ))
    return _login(inner, "orch-qa-proof", ())


def _parse_ssh_output(stdout: bytes, expected_user: str, count: int) -> list[int] | None:
    lines = [line.removesuffix(b"\r") for line in stdout.split(b"\n")]
    begin, end = _BEGIN.encode(), _END.encode()
    if lines.count(begin) != 1 or lines.count(end) != 1:
        return None
    frame = lines[lines.index(begin) + 1 : lines.index(end)]
    if frame[:1] != [f"{_USER} {expected_user}".encode()] or len(frame) != count + 1:
        return None
    codes: list[int] = []
    for index, line in enumerate(frame[1:]):
        found = re.fullmatch(rb"%s %d ([0-9]{1,3})" % (_CAPABILITY.encode(), index), line)
        if found is None:
            return None
        codes.append(int(found[1]))
    return codes


def _measure_ssh(
    transport: ByteTransport,
    device: Device,
    probes: Mapping[str, Sequence[str]],
    harness: str,
    account_home: str | None,
    login_home: str | None,
    expected_user: str,
    timeout: float,
) -> dict[str, CapabilityResult]:
    script = _build_ssh_script(probes, harness, account_home, login_home, expected_user)
    exchanged = transport.exchange(ssh_argv(device, harness, script), timeout=timeout)
    if exchanged.timed_out or exchanged.code != 0:
        return {}
    codes = _parse_ssh_output(exchanged.stdout, expected_user, len(probes))
    return {} if codes is None else dict(zip(probes, map(_exit_result, codes), strict=True))


def _measure_local(
    probes: Mapping[str, Sequence[str]],
    harness: str,
    account_home: str | None,
    login_home: str | None,
    expected_user: str,
    timeout: float,
    current_user: Callable[[], str],
    local_run: Callable[[Sequence[str], Mapping[str, str], float], int],
) -> dict[str, CapabilityResult]:
    try:
        if current_user() != expected_user:
            return {}
        login_home = login_home or pwd.getpwuid(os.geteuid()).pw_dir
    except (KeyError, OSError):
        return {}
    dropped, bound = _account_binding(harness, account_home, login_home)
    env = {name: value for name, value in os.environ.items() if name not in dropped} | bound
    results: dict[str, CapabilityResult] = {}
    for name, argv in probes.items():
        try:
            results[name] = _exit_result(local_run(argv, dict(env), timeout))
        except (FileNotFoundError, PermissionError):
            results[name] = CapabilityResult(UNAVAILABLE)
        except (subprocess.TimeoutExpired, OSError):
            results[name] = CapabilityResult(UNVERIFIED)
    return results


def measure(
    transport: ByteTransport | None,
    config: MachinesConfig,
    requirement: Requirement,
    harness: str,
    account: str,
    device: Device,
    now: float,
    *,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    current_user: Callable[[], str] | None = None,
    local_run: Callable[[Sequence[str], Mapping[str, str], float], int] | None = None,
) -> Receipt:
    """Run requirement's probes as account on device and return the receipt, which the caller stores.

    A capability is MEASURED only when its probe exited 0 as the device's login for harness, UNAVAILABLE
    when the probe failed or could not be executed, and UNVERIFIED when nothing conclusive was seen.
    timeout bounds the whole exchange over ssh, and each probe when the device is local.
    """
    if not isinstance(requirement, Requirement):
        raise TypeError("requirement must be a Requirement")
    observed_at = _require_finite_float(now, "now")
    limit = _require_finite_float(timeout, "timeout", positive=True)
    digest = environment_digest(config, device, harness, account)
    account_home = config.account_home(device.name, harness, account)
    login_home = device.home_for(harness)
    expected_user = device.login_for(harness)
    probes = requirement.probes
    results: dict[str, CapabilityResult] = {}
    if device.placeholder or not expected_user or not expected_user.strip():
        pass
    elif device.local and device.ssh_alias_for(harness) is None:
        results = _measure_local(
            probes, harness, account_home, login_home, expected_user, limit,
            current_user or _effective_user, local_run or _run_discarding_output,
        )
    elif no_ssh_path(device, harness) is None:
        if transport is None:
            raise TypeError("measuring over ssh needs a transport")
        results = _measure_ssh(
            transport, device, probes, harness, account_home, login_home, expected_user, limit
        )
    return Receipt(
        repo=requirement.repo,
        harness=harness,
        account=account,
        device=device.name,
        environment_digest=digest,
        probe_digest=requirement.probe_digest,
        capabilities={name: results.get(name, CapabilityResult(UNVERIFIED)) for name in probes},
        observed_at=observed_at,
    )


def measure_host_capabilities(
    connect: Callable[[], sqlite3.Connection],
    transport: ByteTransport | None,
    config: MachinesConfig,
    capabilities: Collection[str],
    now: float,
) -> None:
    """Every probe ends before the write transaction opens, so a slow device never holds the database lock."""
    targets = [
        (host_requirement(capability, MAX_AGE_LIMIT_SECONDS), harness, account, device)
        for capability in sorted(HOST_CAPABILITY_PROBES.keys() & set(capabilities))
        for device in config.devices
        for harness in device.harnesses
        if device.takes_new(harness)
        for account in dict.fromkeys(config.accounts_on(device.name, harness))
    ]
    if not targets:
        return

    def probe(target: tuple[Requirement, str, str, Device]) -> Receipt | None:
        try:
            return measure(transport, config, *target, now)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=min(len(targets), PROBE_WORKERS)) as pool:
        receipts = [receipt for receipt in pool.map(probe, targets) if receipt is not None]
    with connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for receipt in receipts:
            store(connection, receipt)
        connection.commit()


@contextlib.contextmanager
def _write_tx(db: Path):
    connection = sqlite3.connect(db, isolation_level=None, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()


def _open_ro(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _parse_probes(items: Sequence[str]) -> dict[str, tuple[str, ...]]:
    probes: dict[str, tuple[str, ...]] = {}
    for raw in items:
        name, sep, command = raw.partition("=")
        if not sep:
            raise ValueError(f"probe {raw!r} must be in NAME=ARGV form")
        key = _require_text(name, "capability")
        if key in probes:
            raise ValueError(f"duplicate probe {key!r}")
        argv = shlex.split(command)
        if not argv:
            raise ValueError(f"probe for {key!r} must have a non-empty command")
        probes[key] = tuple(argv)
    return probes


def _load_machines(explicit: str | None) -> MachinesConfig:
    config, findings = load_machines_yml(config_home.machines_yml(Path(explicit) if explicit else None))
    errors = [item.message for item in findings if item.severity == "error"]
    if config is None or errors:
        raise RuntimeError(errors[0] if errors else "invalid machines.yml")
    return config


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS)
    common.add_argument("--machines", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(prog="python -m lib.qa_proof_placement")
    parser.add_argument("--db", default=None)
    parser.add_argument("--machines", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    p_req = sub.add_parser("require", parents=[common])
    p_req.add_argument("--repo", required=True)
    p_req.add_argument("--action", required=True)
    p_req.add_argument("--probe", action="extend", nargs="+", required=True, metavar="NAME=ARGV")
    p_req.add_argument("--max-age", type=float, required=True)
    p_req.add_argument("--by", required=True)

    p_wd = sub.add_parser("withdraw", parents=[common])
    p_wd.add_argument("--repo", required=True)
    p_wd.add_argument("--action", required=True)

    p_meas = sub.add_parser("measure", parents=[common])
    p_meas.add_argument("--repo", required=True)
    p_meas.add_argument("--action", required=True)
    p_meas.add_argument("--harness", required=True)
    p_meas.add_argument("--account", required=True)
    p_meas.add_argument("--device", required=True)

    p_stat = sub.add_parser("status", parents=[common])
    p_stat.add_argument("--repo", default=None)

    p_set = sub.add_parser("settle", parents=[common])
    p_set.add_argument("--attempt", type=int, required=True)
    p_set.add_argument("--confirmed-gone", action="store_true")
    p_set.add_argument("--by", required=True)
    return parser


def _cmd_require(db: Path, args: argparse.Namespace, now: float, stdout: TextIO) -> int:
    probes = _parse_probes(args.probe)
    Requirement(args.repo, args.action, probes, args.max_age, args.by, now)
    with _write_tx(db) as conn:
        req = require(conn, args.repo, args.action, probes, args.max_age, args.by, now)
    print(
        f"required {req.repo} {req.action} max_age={req.max_age_seconds:g}s "
        f"by={req.set_by} probe={req.probe_digest[:12]}",
        file=stdout,
    )
    return 0


def _cmd_withdraw(db: Path, args: argparse.Namespace, stdout: TextIO) -> int:
    repo = normalize_repo(args.repo)
    action = _require_member(args.action, HARNESS_ACTIONS, "action")
    removed = False
    if db.exists():
        with _write_tx(db) as conn:
            removed = withdraw(conn, repo, action)
    print(f"{'withdrawn' if removed else 'no requirement for'} {repo} {action}", file=stdout)
    return 0


def _cmd_measure(
    db: Path,
    args: argparse.Namespace,
    now: float,
    transport: ByteTransport | None,
    stdout: TextIO,
) -> int:
    repo = normalize_repo(args.repo)
    action = _require_member(args.action, HARNESS_ACTIONS, "action")
    harness = _require_member(args.harness, HARNESSES, "harness")
    account = _require_text(args.account, "account")
    device_name = _require_text(args.device, "device")
    config = _load_machines(args.machines)
    device = config.device(device_name)
    if device is None:
        raise RuntimeError(f"unknown device {device_name!r}")
    environment_digest(config, device, harness, account)
    if not db.exists():
        raise RuntimeError(f"no requirement for {repo} {action}")
    with contextlib.closing(_open_ro(db)) as conn:
        requirement = get_requirement(conn, repo, action)
    if requirement is None:
        raise RuntimeError(f"no requirement for {repo} {action}")
    active = transport
    if active is None and not (device.local and device.ssh_alias_for(harness) is None):
        active = SshTransport()
    receipt = measure(active, config, requirement, harness, account, device, now)
    with _write_tx(db) as conn:
        store(conn, receipt)
    for name, result in receipt.capabilities.items():
        code = "-" if result.exit_code is None else str(result.exit_code)
        print(f"{name}\t{result.status}\texit={code}", file=stdout)
    return 0


def _receipt_verdict(
    config: MachinesConfig | None,
    machines_error: str | None,
    requirement: Requirement | None,
    receipt: Receipt,
    now: float,
) -> str:
    if requirement is None:
        return "requirement unreadable"
    if config is None:
        return f"machines unavailable ({machines_error})"
    device = config.device(receipt.device)
    if device is None:
        return "device not configured"
    try:
        env = environment_digest(config, device, receipt.harness, receipt.account)
    except (TypeError, ValueError):
        return "environment unreadable"
    verdict = assess(
        requirement, receipt, harness=receipt.harness, account=receipt.account,
        device=receipt.device, environment=env, now=now,
    )
    if verdict.ok:
        return "ok"
    return f"{verdict.reason} (missing: {', '.join(verdict.missing)})" if verdict.missing else verdict.reason


def _cmd_status(db: Path, args: argparse.Namespace, now: float, stdout: TextIO) -> int:
    repo_filter = normalize_repo(args.repo) if args.repo is not None else None
    params: tuple[object, ...] = (repo_filter,) if repo_filter is not None else ()
    where = " WHERE repo = ?" if repo_filter is not None else ""
    with contextlib.closing(_open_ro(db)) as conn:
        reqs_by_repo: dict[str, list[tuple[str, Requirement | None]]] = {}
        if _table_exists(conn, REQUIREMENTS_TABLE):
            rows = conn.execute(
                f"SELECT repo, action, probes_json, probe_digest, max_age_seconds, set_by, set_at "
                f"FROM {REQUIREMENTS_TABLE}{where} ORDER BY repo, action",
                params,
            ).fetchall()
            for row in rows:
                try:
                    req = _requirement_from_row(row)
                except (TypeError, ValueError):
                    reqs_by_repo.setdefault(str(row[0]).lower(), []).append((str(row[1]), None))
                    print(f"requirement {row[0]} {row[1]} unreadable", file=stdout)
                    continue
                reqs_by_repo.setdefault(req.repo, []).append((req.action, req))
                print(
                    f"requirement {req.repo} {req.action} probes={','.join(req.probes)} "
                    f"max_age={req.max_age_seconds:g}s by={req.set_by} probe={req.probe_digest[:12]}",
                    file=stdout,
                )

        if _table_exists(conn, RECEIPTS_TABLE):
            receipt_rows = conn.execute(
                f"SELECT repo, harness, account, device, environment_digest, probe_digest, "
                f"capabilities_json, observed_at FROM {RECEIPTS_TABLE}{where} "
                "ORDER BY repo, harness, account, device",
                params,
            ).fetchall()
            if receipt_rows:
                config: MachinesConfig | None = None
                machines_error: str | None = None
                try:
                    config = _load_machines(args.machines)
                except RuntimeError as exc:
                    machines_error = str(exc)
                for row in receipt_rows:
                    try:
                        receipt = _receipt_from_row(row)
                    except (TypeError, ValueError):
                        print(f"receipt {row[0]} {row[1]}/{row[2]} on {row[3]} unreadable", file=stdout)
                        continue
                    targets = reqs_by_repo.get(receipt.repo, [])
                    if not targets:
                        print(
                            f"receipt {receipt.repo} {receipt.harness}/{receipt.account} on {receipt.device} "
                            f"env={receipt.environment_digest[:12]} probe={receipt.probe_digest[:12]} "
                            "verdict=no requirement",
                            file=stdout,
                        )
                        continue
                    for action, req in targets:
                        verdict = _receipt_verdict(config, machines_error, req, receipt, now)
                        print(
                            f"receipt {receipt.repo} {action} {receipt.harness}/{receipt.account} "
                            f"on {receipt.device} env={receipt.environment_digest[:12]} "
                            f"probe={receipt.probe_digest[:12]} verdict={verdict}",
                            file=stdout,
                        )

        if _table_exists(conn, ATTEMPTS_TABLE):
            attempt_where = " WHERE state IN ('claimed', 'submitted')"
            if repo_filter is not None:
                attempt_where += " AND repo = ?"
            attempts = conn.execute(
                f"SELECT id, job_id, repo, ticket_id, action, harness, account, device, state "
                f"FROM {ATTEMPTS_TABLE}{attempt_where} ORDER BY id",
                params,
            ).fetchall()
            for row in attempts:
                print(
                    f"attempt id={row['id']} state={row['state']} job={str(row['job_id'])[:8]} "
                    f"{row['repo']} ticket={row['ticket_id'] or '-'} {row['action'] or '-'} "
                    f"{row['harness']}/{row['account']} on {row['device']}",
                    file=stdout,
                )
    return 0


def _cmd_settle(
    db: Path, args: argparse.Namespace, now: float, stdout: TextIO, stderr: TextIO
) -> int:
    if not args.confirmed_gone:
        print("settle requires --confirmed-gone", file=stderr)
        return 2
    operator = _require_text(args.by, "by")
    if not db.exists():
        print(f"attempt {args.attempt} not found", file=stderr)
        return 1
    with _write_tx(db) as conn:
        settled = settle(conn, args.attempt, operator, now)
    if not settled:
        print(f"attempt {args.attempt} is not in submitted state", file=stderr)
        return 1
    print(f"settled attempt {args.attempt} by {operator}", file=stdout)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: ByteTransport | None = None,
    clock: Callable[[], float] = time.time,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if err is None else err
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    raw_db = args.db if args.db is not None else os.environ.get("ORCH_DB")
    if not raw_db or not raw_db.strip():
        print("--db or ORCH_DB is required", file=stderr)
        return 2
    db = Path(raw_db)
    now = clock()
    try:
        if args.command == "require":
            return _cmd_require(db, args, now, stdout)
        if args.command == "withdraw":
            return _cmd_withdraw(db, args, stdout)
        if args.command == "measure":
            return _cmd_measure(db, args, now, transport, stdout)
        if args.command == "status":
            return _cmd_status(db, args, now, stdout)
        if args.command == "settle":
            return _cmd_settle(db, args, now, stdout, stderr)
    except ValueError as exc:
        print(f"error: {exc}", file=stderr)
        return 2
    except (RuntimeError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
