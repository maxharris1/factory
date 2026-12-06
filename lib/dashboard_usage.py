"""Subscription headroom on the dashboard (issue #151, SPEC 3.5 item 5).

`read_usage` reads the stored readings (written by `orch job run` and `orch
usage record`) inside the dashboard's read-only transaction. Only
allowlisted columns are read and every value is checked again. The
snapshot is then walked by lib/dashboard.py's `_scrub`.

There is one entry per account: a subscription, named in machines.yml
(lib/machines_yml.py). A row with no account belongs to its harness's
`<harness>-default` account. Entries come from the enabled machines.yml
devices in machines.yml order (`devices` and `bots` name the devices that
log in to the account and their bot users), then declared accounts no
device uses (external ones included), then any account that only stored
readings name, with the devices its rows name. A row on the reserved device
`external` (an `orch usage record` reading) adds no device or bot, so an
external account has none and a cursor account keeps its logins'. Each
window holds the account's reading across its rows (lib/usage_readings.py
`account_reading`: the newest, but a reply with no number never hides a
fresh number unless it is a newer Codex omission) and is `ok`,
`stale` (the window has reset or the reading is older than STALE_SECONDS,
and `used` is then null, except that a RECORDABLE harness's window that has
not reset keeps its recorded `used`), `not on plan` (Codex only: left out of
NOT_ON_PLAN_READINGS fresh readings in a row that report other limits) or
`no reading`. An account is `not tracked` (its harness is in NOT_TRACKED
and it has no stored reading; `not_tracked` says why), `no reading` (no row
yet), `no telemetry` (no table: an older database, or telemetry never on),
`stale` or `ok`. Its `observed_at` is its newest window with a number, else
its newest window, and `source` names that reading, else its harness's
usual source. Its
limit is its own lane pause, else an older recipient-wide pause on its
harness. No value is guessed: a missing utilization stays null. Each entry
also carries what placement reads (lib/device_pool.py account_loads): its
`running` jobs, `max_jobs`, the devices it is `signed_in` on and those it is
`running_on` now, and `doctor`: every device machines.yml declares for it
with the account doctor's last status there, or `unchecked`.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from lib import device_pool, lane_limit
from lib.dashboard_accounts import declared_devices, doctor_statuses, identity_hash, safe_text
from lib.machines_yml import EXTERNAL, MachinesConfig
from lib.usage_readings import (
    EXTERNAL_DEVICE,
    NOT_TRACKED,
    RECORDABLE,
    SOURCES,
    WINDOWS,
    Reading,
    account_reading,
    headroom,
    stored,
    window_state,
)

HARNESSES = ("claude", "codex", "cursor", "gemini")
ROW_HARNESSES = (*HARNESSES, EXTERNAL)
ROW_LIMIT = 500
UNCHECKED = "unchecked"
_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


@dataclass
class _Account:
    harness: str
    devices: list[str] = field(default_factory=list)
    bots: list[str] = field(default_factory=list)
    windows: dict[str, Reading] = field(default_factory=dict)
    sources: dict[str, str | None] = field(default_factory=dict)

    def used_by(self, device: str, bot: str) -> None:
        if device not in self.devices:
            self.devices.append(device)
        if bot not in self.bots:
            self.bots.append(bot)


def _names(*values: object) -> bool:
    return all(isinstance(value, str) and _NAME.fullmatch(value) for value in values)


def _configured(machines: MachinesConfig | None) -> dict[str, _Account]:
    found: dict[str, _Account] = {}
    if machines is None:
        return found
    for device in machines.devices:
        if not device.enabled or device.placeholder:
            continue
        for harness in HARNESSES:
            account, bot = device.account_for(harness), device.harnesses.get(harness)
            if _names(device.name, account, bot):
                found.setdefault(account, _Account(harness)).used_by(device.name, bot)
    for declared in machines.accounts:
        if _names(declared.id):
            found.setdefault(declared.id, _Account(declared.harness))
    return found


def _rows(connection: sqlite3.Connection, now: float) -> dict[str, _Account] | None:
    try:
        rows = stored(connection, limit=ROW_LIMIT)
    except sqlite3.OperationalError:
        return None
    if rows is None:
        return None
    found: dict[str, _Account] = {}
    candidates: dict[str, dict[str, list[tuple[Reading, str | None]]]] = {}
    for row in rows:
        if row.harness not in ROW_HARNESSES or not _names(row.account, row.device, row.bot):
            continue
        reading = row.reading()
        if reading is None:
            continue
        account = found.setdefault(str(row.account), _Account(str(row.harness)))
        if row.harness != EXTERNAL and row.device != EXTERNAL_DEVICE:
            account.used_by(str(row.device), str(row.bot))
        candidates.setdefault(str(row.account), {}).setdefault(reading.window, []).append(
            (reading, row.source_name())
        )
    for account_id, windows in candidates.items():
        account = found[account_id]
        for window, readings in windows.items():
            chosen = account_reading([reading for reading, _ in readings], now, account.harness)
            account.windows[window] = chosen
            account.sources[window] = next(source for reading, source in readings if reading is chosen)
    return found


def _window(reading: Reading | None, now: float, harness: str) -> dict:
    if reading is None:
        return {"used": None, "resets_at": None, "observed_at": None, "state": "no reading"}
    state = window_state(reading, now, harness)
    kept = (state == "stale" and harness in RECORDABLE
            and reading.resets_at is not None and reading.resets_at > now)
    return {
        "used": reading.used if state == "ok" or kept else None,
        "resets_at": reading.resets_at,
        "observed_at": reading.observed_at,
        "state": state,
    }


def _entry(
    account_id: str,
    account: _Account,
    kept: _Account | None,
    now: float,
    machines: MachinesConfig | None,
    loads: device_pool.AccountLoads,
    signed_in: dict[str, list[str]],
    statuses: dict[tuple[str, str], str],
) -> dict:
    harness = account.harness
    held = kept or _Account(harness)
    windows = held.windows
    not_tracked = None if windows else NOT_TRACKED.get(harness)
    newest = max(windows.values(), key=lambda r: (r.used is not None, r.observed_at), default=None)
    observed = None if newest is None else newest.observed_at
    declared = None if machines is None else machines.account(account_id)
    entry = {
        "account": account_id,
        "account_hash": identity_hash(account_id),
        "plan": None if declared is None else safe_text(declared.plan),
        "label": None if declared is None else safe_text(declared.label),
        "source": SOURCES.get(harness) if newest is None else held.sources[newest.window],
        "not_tracked": not_tracked,
        "bot": account.bots[0] if account.bots else None,
        "bots": account.bots,
        "harness": harness,
        "devices": account.devices,
        **{window: _window(windows.get(window), now, harness) for window in WINDOWS},
        "headroom": headroom(list(windows.values()), now),
        "observed_at": observed,
        "age_seconds": None if observed is None else int(max(0.0, now - observed)),
        "running": loads.running.get(account_id, 0),
        "max_jobs": None if declared is None else declared.max_jobs,
        "signed_in": signed_in.get(account_id, []),
        "running_on": [device for device in loads.running_on.get(account_id, ()) if _names(device)],
        "doctor": [] if machines is None or declared is None else [
            {"device": device.name, "status": statuses.get((account_id, device.name), UNCHECKED)}
            for device in declared_devices(machines, declared)
        ],
    }
    states = {entry[window]["state"] for window in WINDOWS}
    if not_tracked is not None:
        state = "not tracked"
    elif kept is None:
        state = "no telemetry"
    elif "ok" in states:
        state = "ok"
    elif "stale" in states:
        state = "stale"
    else:
        state = "no reading"
    return {**entry, "state": state}


def read_usage(
    connection: sqlite3.Connection, now: float, machines: MachinesConfig | None
) -> dict:
    """The snapshot's `usage`: {state, accounts: [...]}, one entry per account."""
    stored = _rows(connection, now)
    accounts = _configured(machines)
    for account_id in sorted(stored or {}):
        accounts.setdefault(account_id, stored[account_id])
    limits = lane_limit.account_limits(connection, now)
    loads = device_pool.account_loads(connection, machines, now)
    signed_in = {} if machines is None else loads.signed_in_devices(machines)
    statuses = doctor_statuses(connection)
    legacy: dict[str, lane_limit.LaneLimit] = {}
    for limit in lane_limit.all_active(connection, now):
        legacy.setdefault(limit.harness, limit)
    entries = [
        _limited(
            _entry(
                account_id,
                account,
                None if stored is None else stored.get(account_id, _Account(account.harness)),
                now,
                machines,
                loads,
                signed_in,
                statuses,
            ),
            limits.get(account_id) or legacy.get(account.harness),
        )
        for account_id, account in accounts.items()
    ]
    entries = _with_balance(entries, loads)
    return {"state": "no telemetry" if stored is None else "ok", "accounts": entries}


def _with_balance(entries: list[dict], loads: device_pool.AccountLoads) -> list[dict]:
    """Attach intra-harness rolling placement counts, effective headroom score,
    placement share, and skew indicator to each account entry (E2-5)."""
    by_harness: dict[str, list[dict]] = {}
    for entry in entries:
        by_harness.setdefault(str(entry["harness"]), []).append(entry)
    out: list[dict] = []
    for entry in entries:
        account_id = str(entry["account"])
        peers = by_harness.get(str(entry["harness"]), [])
        count = loads.recent_placements.get(account_id, 0)
        total = sum(loads.recent_placements.get(str(peer["account"]), 0) for peer in peers)
        share = round(count / total, 4) if total > 0 else None
        if len(peers) < 2 or total < device_pool.SKEW_MIN_PLACEMENTS or share is None:
            skew = "none"
        else:
            even = 1.0 / len(peers)
            if share - even > device_pool.SKEW_THRESHOLD:
                skew = "high"
            elif even - share > device_pool.SKEW_THRESHOLD:
                skew = "low"
            else:
                skew = "balanced"
        out.append(
            {
                **entry,
                "recent_placements": count,
                "effective_score": loads.score_of(account_id),
                "placement_share": share,
                "skew": skew,
            }
        )
    return out


def _limited(entry: dict, limit: lane_limit.LaneLimit | None) -> dict:
    return {
        **entry,
        "limited_until": None if limit is None else limit.until,
        "limit_label": None if limit is None else lane_limit.label(limit),
    }
