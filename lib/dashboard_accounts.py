"""Every account on every device, for the dashboard's Accounts screen (issue #1361).

Every value `read_accounts` publishes comes from an allowlist. It never
reads a sign-in fingerprint, and the doctor's detail text only yields the
ids of other listed accounts.
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from typing import get_args

from lib import account_diagnostics, account_doctor, account_sharding, device_pool, epoch, harnesses, usage_readings, usage_refresh
from lib.machines_yml import EXTERNAL, Account, Device, MachinesConfig
from lib.queue import ACTIONS
from lib.schema import HARNESSES

TEXT_MAX = 100
_TICKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_STATUSES = frozenset(get_args(account_doctor.Status))
_DOCTORED = frozenset(get_args(account_doctor.Harness))
_HOLD_REASONS = account_doctor.HOLD_REASONS | {"signed-out"}
_SHARED = account_doctor.SHARED_IDENTITY.format("")

_SignInRow = tuple[object, object, object, object, object]


def _accounts(machines: MachinesConfig) -> list[Account]:
    ids: dict[str, None] = {}
    for device in machines.devices:
        for harness in HARNESSES:
            login = device.account_for(harness)
            if login is not None:
                ids.setdefault(login)
    for declared in machines.accounts:
        ids.setdefault(declared.id)
    return [account for account_id in ids if (account := machines.account(account_id)) is not None]


def identity_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def safe_text(value: object) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= TEXT_MAX and value.isprintable() else None


def declared_devices(machines: MachinesConfig, account: Account) -> list[Device]:
    return [device for device in machines.devices if account.id in machines.accounts_on(device.name, account.harness)]


def _sign_ins(connection: sqlite3.Connection) -> dict[tuple[str, str], _SignInRow]:
    try:
        rows = connection.execute(
            "SELECT account, device, status, auth_method, subscription_type, checked_at, detail "
            f"FROM {account_doctor.TABLE}"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {(str(account), str(device)): tuple(rest) for account, device, *rest in rows}


def _refresh_statuses(connection: sqlite3.Connection) -> dict[tuple[str, str], usage_refresh.RefreshStatus]:
    try:
        rows = usage_refresh.read_statuses(connection)
    except sqlite3.OperationalError:
        return {}
    return {(row.account, row.device): row for row in rows}


def _headroom_pct(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and 0.0 <= number <= 100.0 else None


def _resets_at(value: object) -> int | None:
    return value if type(value) is int else None


def _refresh_failure(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    sanitized = usage_refresh._sanitize_failure_reason(value)
    return sanitized if 0 < len(sanitized) <= usage_refresh.FAILURE_REASON_MAX and sanitized.isprintable() else None


def doctor_statuses(connection: sqlite3.Connection) -> dict[tuple[str, str], str]:
    return {pair: row[0] for pair, row in _sign_ins(connection).items() if row[0] in _STATUSES}


def _same_login(detail: object, account_id: str, listed: frozenset[str]) -> list[str]:
    if not isinstance(detail, str):
        return []
    named = {
        other
        for part in detail.split("; ")
        if part.startswith(_SHARED)
        for other in part.removeprefix(_SHARED).split(", ")
    }
    return sorted((named & listed) - {account_id})


def _command(machines: MachinesConfig, device: str, account: Account, detail: object) -> str | None:
    if detail == account_doctor.GH_NOT_LOGGED_IN:
        return account_doctor.gh_login_command()
    if detail == account_doctor.GH_CLI_NOT_FOUND:
        return None
    if account.harness not in _DOCTORED:
        return None
    try:
        home = machines.account_home(device, account.harness, account.id)
    except ValueError:
        return None
    return account_doctor.login_command(account.harness, home)


def _diagnostic_dict(diag: account_diagnostics.Diagnostic | None) -> dict[str, object] | None:
    if diag is None:
        return None
    return {
        "source": diag.source,
        "updated_at": epoch.cell(diag.updated_at),
        "cli_version": diag.cli_version or None,
        "fingerprint_short": diag.fingerprint_short or None,
        "gh_status": diag.gh_status or None,
        "detail": diag.detail or None,
        "redacted_output": diag.redacted_output or None,
    }


def _signed_in_on(
    machines: MachinesConfig,
    account: Account,
    sign_ins: dict[tuple[str, str], _SignInRow],
    health_by_pair: Mapping[tuple[str, str], account_doctor.PairHealth],
    refresh_statuses: Mapping[tuple[str, str], usage_refresh.RefreshStatus],
    listed: frozenset[str],
    freshness: dict[tuple[str, str], usage_readings.Freshness],
    diagnostics: Mapping[tuple[str, str], account_diagnostics.Diagnostic],
) -> list[dict]:
    from lib import signin_broker

    entries = []
    tracked = account.harness not in usage_readings.NOT_TRACKED
    methods = account_doctor.AUTH_METHODS.get(account.harness, frozenset())
    spec = harnesses.signin_spec_for(account.harness)
    signin_flow = None if spec is None else spec.flow
    for device in declared_devices(machines, account):
        pair = (account.id, device.name)
        raw_status, method, subscription, raw_checked_at, raw_detail = sign_ins.get(
            pair, (None, None, None, None, None)
        )
        raw_status = raw_status if raw_status in _STATUSES else None
        health = health_by_pair.get(pair)
        held = False if health is None else bool(health.held)
        hold_reason = health.hold_reason if health is not None and health.hold_reason in _HOLD_REASONS else None
        shown_status, detail = account_doctor.shown_status(raw_status, raw_detail, hold_reason)
        if health is not None:
            status = health.status if health.status in _STATUSES else None
            checked_at = epoch.cell(health.checked_at)
        else:
            status = shown_status
            checked_at = epoch.cell(raw_checked_at)
        action = signin_broker.action_for_pair(machines, account.id, device.name, health=health)
        refresh = refresh_statuses.get(pair)
        reading, age, reason = (
            freshness.get(pair, usage_readings.UNREAD) if tracked else (None, None, None)
        )
        diag = diagnostics.get(pair)
        entries.append({
            "device": device.name,
            "device_hash": identity_hash(device.name),
            "device_enabled": bool(device.enabled),
            "primary": device.account_for(account.harness) == account.id,
            "status": status,
            "auth_method": method if method in methods else None,
            "subscription_type": subscription
            if isinstance(subscription, str) and account_doctor.SUBSCRIPTION.fullmatch(subscription)
            else None,
            "checked_at": checked_at,
            "same_login_as": _same_login(detail, account.id, listed),
            "command": None if status == "ok" else _command(machines, device.name, account, detail),
            "login": device.login_for(account.harness),
            "reading": reading,
            "reading_age": age,
            "reading_reason": reason,
            "held": held,
            "hold_reason": hold_reason,
            "gh_status": None if health is None or not health.gh_status else health.gh_status,
            "signin_supported": bool(action is not None and action.broker_eligible and account.auth_mode == "oauth"),
            "signin_flow": signin_flow if account.auth_mode == "oauth" else account.auth_mode,
            "signin_href": None if action is None else action.href,
            "diagnostic": _diagnostic_dict(diag),
            "refreshed_at": None if refresh is None else epoch.cell(refresh.refreshed_at),
            "headroom_pct": None if refresh is None else _headroom_pct(refresh.headroom_pct),
            "resets_at": None if refresh is None else _resets_at(refresh.resets_at),
            "refresh_failure": None if refresh is None else _refresh_failure(refresh.failure_reason),
        })
    return entries


def _stored(connection: sqlite3.Connection) -> list[usage_readings.StoredRow]:
    try:
        return usage_readings.stored(connection) or []
    except sqlite3.OperationalError:
        return []


def _used(reading: usage_readings.Reading | None, now: float) -> float | None:
    if reading is None or usage_readings.window_state(reading, now) != "ok":
        return None
    return reading.used


def _running(connection: sqlite3.Connection, machines: MachinesConfig) -> dict[str, list[dict]]:
    try:
        rows = connection.execute("SELECT id, ticket_id, action FROM jobs WHERE state = 'running'").fetchall()
    except sqlite3.OperationalError:
        return {}
    jobs = {str(job_id): (ticket, action) for job_id, ticket, action in rows}
    running: dict[str, list[dict]] = {}
    pairs = sorted(device_pool.running_pairs(connection, machines), key=lambda pair: (pair.placed_at, pair.job_id))
    for pair in pairs:
        if pair.job_id not in jobs:
            continue
        ticket, action = jobs[pair.job_id]
        running.setdefault(pair.account, []).append({
            "ticket": ticket if isinstance(ticket, str) and _TICKET.fullmatch(ticket) else None,
            "kind": action if action in ACTIONS else "other",
            "device": pair.device,
        })
    return running


def read_accounts(
    connection: sqlite3.Connection, now: float, machines: MachinesConfig | None
) -> list[dict]:
    if machines is None:
        return []
    accounts = _accounts(machines)
    listed = frozenset(account.id for account in accounts)
    declared = frozenset(account.id for account in machines.accounts)
    sign_ins = _sign_ins(connection)
    health_by_pair = {(item.account, item.device): item for item in account_doctor.health_matrix(connection, machines)}
    refresh_statuses = _refresh_statuses(connection)
    diagnostics = account_diagnostics.read_all(connection)
    rebalance = account_sharding.rebalance_plan(machines)
    stored = _stored(connection)
    windows = usage_readings.newest_by_account(stored, now)
    freshness = usage_readings.freshness_by_pair(stored, now)
    running = _running(connection, machines)
    entries = []
    for account in accounts:
        readings = windows.get(account.id, {})
        if account.harness == EXTERNAL:
            read_only = "external"
        elif account.id not in declared:
            read_only = "default"
        else:
            read_only = None
        entries.append({
            "id": account.id,
            "account_hash": identity_hash(account.id),
            "harness": account.harness,
            "label": safe_text(account.label),
            "plan": safe_text(account.plan),
            "auth_mode": account.auth_mode,
            "endpoint": account.endpoint,
            "endpoint_scope": account.endpoint_scope,
            "placement": account.placement,
            "shard_count": account.shard_count,
            "recommended_devices": list(rebalance[account.id]) if account.id in rebalance else None,
            "not_tracked": None if readings else usage_readings.NOT_TRACKED.get(account.harness),
            "max_jobs": account.max_jobs,
            "paused": account.paused,
            "read_only": read_only,
            "signed_in_on": _signed_in_on(
                machines, account, sign_ins, health_by_pair, refresh_statuses, listed, freshness, diagnostics
            ),
            **{f"{window}_used": _used(readings.get(window), now) for window in usage_readings.WINDOWS},
            "headroom": usage_readings.headroom(list(readings.values()), now),
            "floor": machines.headroom_floor,
            "running": running.get(account.id, []),
        })
    return entries


def needs_pair_attention(entry: Mapping[str, object]) -> bool:
    if entry.get("device_enabled") is False:
        return False
    return bool(entry.get("held")) or entry.get("status") == "signed-out"


def attention_pairs(accounts: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    from lib import signin_broker

    seen: set[tuple[str, str]] = set()
    pairs: list[dict[str, object]] = []
    for account in accounts:
        account_id = account.get("id")
        harness = account.get("harness")
        signed_in_on = account.get("signed_in_on")
        if (
            not isinstance(account_id, str)
            or not account_id
            or not isinstance(signed_in_on, Sequence)
            or isinstance(signed_in_on, (str, bytes))
        ):
            continue
        safe_harness = harness if isinstance(harness, str) and (harness in HARNESSES or harness == EXTERNAL) else None
        for entry in signed_in_on:
            if not isinstance(entry, Mapping):
                continue
            device = entry.get("device")
            if not isinstance(device, str) or not device or not needs_pair_attention(entry):
                continue
            pair = (account_id, device)
            if pair in seen:
                continue
            seen.add(pair)
            raw_status = entry.get("status")
            raw_hold_reason = entry.get("hold_reason")
            raw_href = entry.get("signin_href")
            expected_href = signin_broker.action_href(account_id, device)
            pairs.append({
                "account": account_id,
                "harness": safe_harness,
                "device": device,
                "status": raw_status if isinstance(raw_status, str) and raw_status in _STATUSES else None,
                "held": bool(entry.get("held")),
                "hold_reason": raw_hold_reason
                if isinstance(raw_hold_reason, str) and raw_hold_reason in _HOLD_REASONS
                else None,
                "signin_supported": bool(entry.get("signin_supported")),
                "signin_href": raw_href if isinstance(raw_href, str) and raw_href == expected_href else None,
            })
    return pairs


def attention_count(accounts: Sequence[Mapping[str, object]]) -> int:
    return len(attention_pairs(accounts))
