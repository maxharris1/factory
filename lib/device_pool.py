"""Device pool scheduling (docs/SPEC.md F2-01).

A slot is one row in `device_slots`, in the dispatcher database next to
`jobs`. `claim` moves the first queued job for a harness, in the queue's
claim order (lib/queue.py claim_order), to running
and holds a slot for it on an (account, device) pair (#1315). Devices rank
by utilization (slots held over slot_max; a tie goes to a remote before the
local box, remotes in machines.yml order; issue #223) among those that are
schedulable, not draining, and list that harness (issue #85). Of the
accounts signed in for the harness on a free device that are neither
paused, usage-limited, at max_jobs across every device nor under the
configured headroom floor (or at 0), the one with the highest score wins
(then fewer running jobs, its
best device, its id) and takes its best-ranked device, skipping, not
holding, an account whose `forecast` does not fit the job (#8194). The score is the
burn rate (usage_readings.burn_rate, #4538): the least share of a fresh window
left per day until it resets, after each live job's remaining estimated cost
(usage_readings.live_runs, #8189); with no fresh reading it is
UNREAD_HEADROOM less the seven_day commitment, spread over 7 days.
`forecast` separately estimates whether the live runs and one more job fit
before each reset, allowing for cost spread. A job only the forecast keeps
from a free pair stays queued, and each claim that reaches it restarts its
queue wait, so it does not time out (#8184). Each job a claim weighs gets a
`placement_decisions` row with every candidate account's score, forecast and
reason, whether it was placed or waits (#8186). A job of a project pinned
to devices (orch.yml projects[].devices, #1172) takes only a listed device;
with none free it stays queued and the next job in claim order is tried.
A job whose detail names `required_capabilities` (#7728) takes only a pair with
a fresh passing probe of each (lib/qa_proof_placement.py); with none it stays
queued under a `capability-unqualified` flag and the next job is tried.
Both writes happen
in one BEGIN IMMEDIATE transaction, so two claims cannot take the same
last slot. A pinned project's QA job (recipient 'qa') holds a slot on a listed
device too, a row in `qa_device_slots` written by `place_qa` in the QA claim's
own transaction. Slots are generic: any free slot on an eligible device takes
any harness. Inside that transaction a pool given `machines_path` reads
the shared settings row (lib/live_settings.py, #852) with machines.yml as
it is now written into it, and places by the row's enabled, drain and
slot_max, and each account's paused, max_jobs and signed_in_on, not by the
config the process loaded. A settings change written under the same lock
(lib/settings_apply.py) that disables, drains or lowers slot_max, or pauses
an account, lowers its max_jobs or drops a device from its signed_in_on,
stops the next claim in every process
(#777). An enable, an undrain, a resume or a higher cap reaches placement
once the poller's DeviceMonitor adopts the file and every machines.yml the
row holds allows it, with no restart. Until the poller first adopts, every
device is closed.

A running harness job with no slot row (claimed without a device: an older
`orch wait`, issue #90) counts as one slot on the box, so the box never runs
more than its slot_max; `lib/wait.py claim_once` refuses such a claim now.

A queued job never holds a slot. Requeueing a claimed job
(SQLiteJobQueue.release) frees its slot in the same transaction, and
claim drops any slot row left on a queued job before counting, so a
requeued job can always be claimed again.

A QA slot counts only while its job is running: it needs no release,
since no device worker runs it.

Finishing, failing or timing out a harness job does not free its slot. Apart
from a requeue, only `DevicePool.release` frees a slot, and F2-02 calls
it only once the worker is confirmed gone: `orch job run` after its
command exits (a remote worker is checked over SSH first), or the
dispatcher's `DeviceMonitor` for a finished job whose runner died.

F2-02 records on the slot row who runs the job: `runner_pid` and
`runner_start` (the box's `orch job run`), `worker_pid` and
`worker_start` (its local command), `remote_started` (a remote start
was attempted, so the device must confirm the worker gone) and
`worker_tag` (the random tag every process of that remote start carries,
lib/remote.py, so a check never trusts a stored process number). #722
adds `run_tag`: the tag every process of a box job's run carries, and #817
`run_scope`: the systemd user scope the run was spawned into on Linux (NULL
for an uncontained run, lib/process_tree.py scope_prefix). #80 adds
`autostart_pid` and `autostart_start`: the autostart waiter that claimed
the job, if one did. #96 adds `run_token_hash`: the hash of the secret
token the job's current `orch job run` holds (never the token itself). The
`device_health` table holds each remote device's last successful SSH
contact and when it began failing, for the lost check (#662). #460
adds `device_backoff`: a device whose start preflight could not reach it
takes no new placement, for any harness, until its `until` time. #662
adds `device_orphans`: the slot of a job lost with its device, moved there
so the slot is free while its worker may still run. #679 reads it back:
the monitor stops that worker once its device answers and forgets the row
once the worker is gone. #722 keeps a lost box job's `run_tag` (and #817
its `run_scope`) there, and `members`, every process of its run seen so
far (pid and start time), so the monitor finds the run again after it
restarts. #1226 adds `device_memory_holds`: a device over its memory limits
takes no new placement until its `until` time, apart from any backoff.

This module starts nothing and contacts no device.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Collection, Mapping
import json
from dataclasses import dataclass, field, replace
import functools
from fractions import Fraction
from pathlib import Path

from lib import account_doctor, device_sync, epoch, lane_limit, live_settings, usage_readings
from lib import qa_proof_placement as proof_placement
from lib.device_sync import NOTHING_BLOCKED, Blocked
from lib.machines_yml import (
    Device,
    MachinesConfig,
    default_account,
    orch_host,
    shared_tailscale_names,
)
from lib.queue import (
    PLACEMENTS_TABLE,
    SLOTS_TABLE,
    Candidate,
    Job,
    Proof,
    QueueError,
    SQLiteJobQueue,
    _columns,
    _job,
    claim_order,
    refuse_cancelled,
    release_unstarted_claim,
    require_latest_claim,
    require_proof,
    require_proof_while_slot_held,
    retire_requeued,
)
from lib.remote import new_tag
from lib.schema import HARNESSES

HEALTH_TABLE = "device_health"
BACKOFF_TABLE = "device_backoff"
MEMORY_HOLDS_TABLE = "device_memory_holds"
ORPHANS_TABLE = "device_orphans"
QA_SLOTS_TABLE = "qa_device_slots"
DECISIONS_TABLE = "placement_decisions"
DECISION_RETENTION_SECONDS = 7 * 24 * 3600
DECISION_ROWS_MAX = 20_000
# Waiters claim every second under the one write lock, and each write syncs the disk.
DECISION_REFRESH_SECONDS = 30
BALANCE_WINDOW_SECONDS = 6 * 3600
SKEW_THRESHOLD = 0.20
SKEW_MIN_PLACEMENTS = 4
UNREACHABLE_BACKOFF_SECONDS = 5 * 60
PREFLIGHT_BACKOFF_SECONDS = 5 * 60
# By the free requeues the job has used: a first failure costs the lane little.
CHECKOUT_BACKOFF_SECONDS = (60, 120, 300)
# A repository or commit that does not exist: other jobs on the lane can work.
NOT_FOUND_BACKOFF_SECONDS = (60,)
# Columns F2-02 added to the F2-01 slot table, added in place on an old database.
_SLOT_COLUMNS = (
    ("runner_pid", "INTEGER"),
    ("runner_start", "TEXT"),
    ("worker_pid", "INTEGER"),
    ("worker_start", "TEXT"),
    ("remote_started", "INTEGER NOT NULL DEFAULT 0"),
    ("worker_tag", "TEXT"),
    # #80: the autostart waiter (`orch wait <bot> --autostart`) that claimed
    # the job, recorded in the claim's own transaction. Only that waiter's
    # child may `orch job run` the job, so a bot turn never runs it too.
    ("autostart_pid", "INTEGER"),
    ("autostart_start", "TEXT"),
    # #96: SHA-256 of the secret token that `orch job run` minted for an
    # autostart run (lib/job_token.py). Only that run, which holds the
    # token, may `orch job done` the job. The token itself is never stored.
    ("run_token_hash", "TEXT"),
    # #722: the RUN_TAG_ENV value every process of a box job's run carries
    # (lib/process_tree.py), so a lost run is found after its parents exit.
    ("run_tag", "TEXT"),
    ("run_scope", "TEXT"),
    ("account", "TEXT"),
    ("steerable", "INTEGER"),
    ("steer_reason", "TEXT"),
)
STEER_REASONS = (
    "ok",
    "no-spool",
    "telemetry-off",
    "unsupported-harness",
    "no-factory-root",
    "codex-refusal",
    "claude-no-stream",
)


@dataclass(frozen=True)
class Placement:
    job_id: str
    device: str
    harness: str
    os_user: str
    placed_at: float
    runner_pid: int | None = None
    runner_start: str | None = None
    worker_pid: int | None = None
    worker_start: str | None = None
    remote_started: bool = False
    worker_tag: str | None = None
    autostart_pid: int | None = None
    autostart_start: str | None = None
    run_tag: str | None = None
    run_scope: str | None = None
    account: str | None = None

    @property
    def autostarted(self) -> bool:
        return self.autostart_pid is not None


@dataclass(frozen=True)
class HeldSlot:
    """A held slot and its job's state (None when the job row is gone)."""

    placement: Placement
    job_state: str | None


@dataclass(frozen=True)
class Orphan:
    """A lost job's worker that may still run on its device (#662, #679)."""

    job_id: str
    device: str
    harness: str
    os_user: str
    worker_tag: str | None
    lost_at: float
    runner_pid: int | None = None
    runner_start: str | None = None
    worker_pid: int | None = None
    worker_start: str | None = None
    run_tag: str | None = None
    members: Mapping[int, str] = field(default_factory=dict)
    run_scope: str | None = None


def placed_account(config: MachinesConfig, placement: Placement) -> str | None:
    if placement.account is not None:
        return placement.account
    device = config.device(placement.device)
    return None if device is None else device.account_for(placement.harness)


def run_account(config: MachinesConfig, placement: Placement) -> tuple[str, str | None]:
    """The account the placed run uses and its folder, None for the device's own login.
    Raises ValueError when the account is not signed in on the device."""
    account = placed_account(config, placement) or default_account(placement.harness)
    return account, config.account_home(placement.device, placement.harness, account)


UNREAD_HEADROOM = 0.5
UNREAD_RATE = round(UNREAD_HEADROOM / 7, 6)
MIN_REMAINING_SECONDS = 600.0
MARGIN_FLOOR = 0.01
MARGIN_MIN_SCALE = 0.25


@dataclass(frozen=True)
class WindowHeadroom:
    headroom: float
    resets_at: int | None


@dataclass(frozen=True)
class WindowForecast:
    window: str
    headroom: float
    resets_in: float
    committed: float
    job_before: float
    job_after: float
    margin: float
    room: float
    admissible: bool


@dataclass(frozen=True)
class Forecast:
    admissible: bool
    binding_window: str
    room: float
    windows: Mapping[str, WindowForecast]


@dataclass(frozen=True)
class AccountLoads:
    running: Mapping[str, int]
    held: frozenset[str]
    closed: frozenset[str]
    score: Mapping[str, float]
    signed_in: frozenset[tuple[str, str]] | None
    signed_out: frozenset[tuple[str, str]]
    running_on: Mapping[str, tuple[str, ...]]
    recent_placements: Mapping[str, int] = field(default_factory=dict)
    last_placed_at: Mapping[str, tuple[float, int]] = field(default_factory=dict)
    read: frozenset[str] = frozenset()
    committed: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    windows: Mapping[str, Mapping[str, WindowHeadroom]] = field(default_factory=dict)
    live_runs: Mapping[str, tuple[usage_readings.LiveRun, ...]] = field(default_factory=dict)

    def signed_in_on(self, config: MachinesConfig, device: str, harness: str) -> list[str]:
        own = config.device(device)
        login = None if own is None else own.account_for(harness)
        return [
            account
            for account in config.accounts_on(device, harness)
            if (account, device) not in self.signed_out
            and (account == login or self.signed_in is None or (account, device) in self.signed_in)
        ]

    def taking_work(self, config: MachinesConfig, device: str, harness: str) -> list[str]:
        return [
            account
            for account in self.signed_in_on(config, device, harness)
            if account not in self.closed
        ]

    def holds(self, account: str, device: str) -> bool:
        return account in self.held or (account, device) in self.signed_out

    def signed_in_devices(self, config: MachinesConfig) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for device in config.devices:
            if not device.enabled or device.placeholder:
                continue
            for harness in device.harnesses:
                for account in self.signed_in_on(config, device.name, harness):
                    devices = found.setdefault(account, [])
                    if device.name not in devices:
                        devices.append(device.name)
        return found

    def score_of(self, account: str) -> float:
        return self.score.get(account, UNREAD_RATE)


def forecast(loads: AccountLoads, account: str, costs: Mapping[str, usage_readings.Cost], now: float) -> Forecast:
    readings = loads.windows.get(account) or {"seven_day": WindowHeadroom(UNREAD_HEADROOM, None)}
    runs = loads.live_runs.get(account, ())
    windows = {}
    for window, reading in readings.items():
        resets_in = (
            usage_readings.WINDOW_SECONDS[window]
            if reading.resets_at is None
            else max(0.0, reading.resets_at - now)
        )
        committed = 0.0
        for run in runs:
            elapsed = max(0.0, now - run.started_at)
            remaining_seconds = max(MIN_REMAINING_SECONDS, run.expected_seconds - elapsed)
            committed += run.remaining[window] * min(1.0, resets_in / remaining_seconds)
        cost = costs[window]
        job_before = cost.value * min(1.0, resets_in / max(MIN_REMAINING_SECONDS, cost.seconds_p75))
        scale = min(1.0, max(MARGIN_MIN_SCALE, resets_in / usage_readings.DAY_SECONDS))
        margin = max(MARGIN_FLOOR, cost.p90 - cost.value) * scale
        room = round(reading.headroom - committed - job_before - margin, 6)
        windows[window] = WindowForecast(
            window, reading.headroom, resets_in, committed, job_before, cost.value - job_before, margin, room, room >= 0
        )
    binding = min(windows.values(), key=lambda w: (w.room, w.window))
    return Forecast(binding.admissible, binding.window, binding.room, windows)


@dataclass(frozen=True)
class RunningPair:
    job_id: str
    account: str
    device: str
    placed_at: float


def running_pairs(connection: sqlite3.Connection, config: MachinesConfig | None) -> list[RunningPair]:
    if not _has_table(connection, SLOTS_TABLE):
        return []
    present = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({SLOTS_TABLE})")}
    select = ", ".join(
        name if name in present else "NULL" for name in ("job_id", "device", "harness", "account", "placed_at")
    )
    pairs = []
    for job_id, device_name, harness, account, placed_at in connection.execute(
        f"SELECT {select} FROM {SLOTS_TABLE}"
    ):
        if placed_at is None:
            continue
        if account is None:
            device = None if config is None else config.device(str(device_name))
            account = None if device is None else device.account_for(str(harness))
        if account is not None:
            pairs.append(RunningPair(str(job_id), str(account), str(device_name), epoch.read(placed_at)))
    return pairs


def account_loads(
    connection: sqlite3.Connection, config: MachinesConfig | None, now: float
) -> AccountLoads:
    pairs = running_pairs(connection, config)
    devices_of: dict[str, set[str]] = {}
    for pair in pairs:
        devices_of.setdefault(pair.account, set()).add(pair.device)
    order = {device.name: index for index, device in enumerate(config.devices if config is not None else ())}
    running_on = {
        account: tuple(sorted(names, key=lambda name: (order.get(name, len(order)), name)))
        for account, names in devices_of.items()
    }
    running = Counter(pair.account for pair in pairs)
    newest = usage_readings.newest_by_account(usage_readings.stored(connection) or [], now)
    live_runs = usage_readings.live_runs(connection)
    tracked = {run.job_id for runs in live_runs.values() for run in runs if run.kind == "device"}
    for pair in pairs:
        if pair.job_id not in tracked:
            legacy = usage_readings.LiveRun(
                pair.job_id, "device", pair.account, pair.placed_at, usage_readings.DEFAULT_SECONDS,
                {w: usage_readings.DEFAULT_COST for w in usage_readings.WINDOWS},
            )
            live_runs[pair.account] = (*live_runs.get(pair.account, ()), legacy)
    committed = usage_readings.commitments(live_runs)
    windows: dict[str, dict[str, WindowHeadroom]] = {}
    for account, readings in newest.items():
        for window, reading in readings.items():
            left = usage_readings.headroom([reading], now)
            if left is not None:
                windows.setdefault(account, {})[window] = WindowHeadroom(left, reading.resets_at)
    score: dict[str, float] = {}
    for account in running.keys() | newest.keys() | committed.keys():
        charge = committed.get(account, {})
        rate = usage_readings.burn_rate(list(newest.get(account, {}).values()), now, charge)
        score[account] = round(
            max(0.0, UNREAD_HEADROOM - charge.get("seven_day", 0.0)) / 7 if rate is None else rate,
            6,
        )
    floor = config.headroom_floor if config is not None else 0.0
    held = set(lane_limit.account_limits(connection, now))
    held.update(
        account for account, fresh in windows.items()
        if any(w.headroom < floor or w.headroom <= 0 for w in fresh.values())
    )
    closed = set(held)
    for item in config.accounts if config is not None else ():
        if item.paused or (item.max_jobs is not None and running.get(item.id, 0) >= item.max_jobs):
            closed.add(item.id)
    signed_in = None
    if _has_table(connection, account_doctor.TABLE):
        signed_in = frozenset(
            (str(account), str(device))
            for account, device in connection.execute(
                f"SELECT account, device FROM {account_doctor.TABLE} WHERE status = 'ok'"
            )
        )
    signed_out = account_doctor.held(connection) if _has_table(connection, account_doctor.HOLDS) else frozenset()
    if _has_table(connection, account_doctor.SIGNOUTS):
        signed_out |= account_doctor.signing_out(connection, now)
    recent_placements: dict[str, int] = {}
    last_placed_at: dict[str, tuple[float, int]] = {}
    if _has_table(connection, PLACEMENTS_TABLE):
        cutoff = now - BALANCE_WINDOW_SECONDS
        epoch.register(connection)
        placed_at = epoch.sql("placed_at")
        for acct, count, newest_at, max_rowid in connection.execute(
            f"""
            SELECT account, COUNT(*), MAX({placed_at}), MAX(rowid)
            FROM {PLACEMENTS_TABLE}
            WHERE {placed_at} >= ?
            GROUP BY account
            """,
            (cutoff,),
        ):
            recent_placements[str(acct)] = int(count)
            last_placed_at[str(acct)] = (newest_at, int(max_rowid))
    return AccountLoads(
        running,
        frozenset(held),
        frozenset(closed),
        score,
        signed_in,
        signed_out,
        running_on,
        recent_placements,
        last_placed_at,
        frozenset(windows),
        committed,
        windows,
        live_runs,
    )


def _ranked_free(
    config: MachinesConfig,
    harness: str,
    used: Mapping[str, int],
    blocked: Blocked,
    avoid: Collection[str],
    allowed: Collection[str] | None,
) -> list[tuple[tuple[bool, Fraction, bool, int], Device]]:
    candidates = []
    for index, device in enumerate(config.devices):
        if not _places(device, harness, blocked, allowed):
            continue
        assert device.slot_max is not None
        held = used.get(device.name, 0)
        if held < device.slot_max:
            rank = (device.name in avoid, Fraction(held, device.slot_max), device.local, index)
            candidates.append((rank, device))
    return sorted(candidates, key=lambda candidate: candidate[0])


def offered(
    config: MachinesConfig,
    harness: str,
    used: Mapping[str, int],
    blocked: Blocked,
    loads: AccountLoads,
    avoid: Collection[str] = frozenset(),
    allowed: Collection[str] | None = None,
    qualified: set[tuple[str, str]] | None = None,
) -> dict[str, tuple[tuple[bool, Fraction, bool, int], Device]]:
    best: dict[str, tuple[tuple[bool, Fraction, bool, int], Device]] = {}
    for rank, device in _ranked_free(config, harness, used, blocked, avoid, allowed):
        for account in loads.taking_work(config, device.name, harness):
            if qualified is None or (account, device.name) in qualified:
                best.setdefault(account, (rank, device))
    return best


def choose_pair(
    config: MachinesConfig,
    harness: str,
    used: Mapping[str, int],
    blocked: Blocked,
    loads: AccountLoads,
) -> tuple[str, Device] | None:
    """The top-ranked account and its best free device whatever the forecast says, or None (#1315)."""
    best = offered(config, harness, used, blocked, loads)
    return next(((account, best[account][1]) for account in _ranked(best, best, loads)), None)


def _ranked(
    accounts: Collection[str],
    best: Mapping[str, tuple[tuple[bool, Fraction, bool, int], Device]],
    loads: AccountLoads,
) -> list[str]:
    def order(account: str) -> tuple:
        rank = best[account][0] if account in best else ()
        return (
            bool(rank and rank[0]),
            -loads.score_of(account),
            loads.running.get(account, 0),
            loads.recent_placements.get(account, 0),
            loads.last_placed_at.get(account, (0.0, 0)),
            rank,
            account,
        )

    return sorted(accounts, key=order)


@dataclass(frozen=True)
class Considered:
    account: str
    score: float
    device: str | None
    reason: str
    forecast: Forecast
    costs: Mapping[str, usage_readings.Cost]

    def record(self, rank: int) -> dict[str, object]:
        return {
            "account": self.account,
            "rank": rank,
            "score": self.score,
            "device": self.device,
            "reason": self.reason,
            "admitted": self.reason in ("chosen", "admitted-ranked-below"),
            "binding_window": self.forecast.binding_window,
            "room": self.forecast.room,
            "windows": {
                name: {
                    key: round(value, 6)
                    for key, value in vars(window).items()
                    if key not in ("window", "admissible")
                }
                for name, window in self.forecast.windows.items()
            },
            "cost": {
                name: {
                    "p75": round(cost.value, 6),
                    "p90": round(cost.p90, 6),
                    "seconds_p75": round(cost.seconds_p75, 6),
                    "samples": cost.samples,
                    "bucket": cost.bucket,
                }
                for name, cost in self.costs.items()
            },
        }


@dataclass(frozen=True)
class Decision:
    pair: tuple[str, Device] | None
    candidates: tuple[Considered, ...]

    @property
    def forecast_blocked(self) -> bool:
        return self.pair is None and any(item.reason == "forecast-full" for item in self.candidates)


def decide(
    config: MachinesConfig,
    harness: str,
    used: Mapping[str, int],
    blocked: Blocked,
    loads: AccountLoads,
    *,
    costs: Callable[[str], Mapping[str, usage_readings.Cost]],
    now: float,
    avoid: Collection[str] = frozenset(),
    allowed: Collection[str] | None = None,
    qualified: set[tuple[str, str]] | None = None,
) -> Decision:
    """The best pair whose `forecast` admits the job, and why each account was taken or skipped.

    The avoid flag leads, so a device in `avoid` is used only when no other
    pair exists (#218). `costs` gives the job's cost per window on an account.
    """
    best = offered(config, harness, used, blocked, loads, avoid, allowed, qualified)
    signed_in = {
        account
        for device in config.devices
        if device.takes_new(harness)
        for account in loads.signed_in_on(config, device.name, harness)
    }
    pair: tuple[str, Device] | None = None
    candidates = []
    for account in _ranked(best, best, loads) + _ranked(config.serving(harness) - best.keys(), best, loads):
        account_costs = costs(account)
        predicted = forecast(loads, account, account_costs, now)
        device = best[account][1] if account in best else None
        if device is not None:
            if not predicted.admissible:
                reason = "forecast-full"
            elif pair is None:
                pair, reason = (account, device), "chosen"
            else:
                reason = "admitted-ranked-below"
        elif account in loads.held:
            reason = "held"
        elif account in loads.closed:
            reason = "closed"
        elif account not in signed_in:
            reason = "signed-out"
        else:
            reason = "no-free-pair"
        candidates.append(
            Considered(
                account, loads.score_of(account), None if device is None else device.name,
                reason, predicted, account_costs,
            )
        )
    return Decision(pair, tuple(candidates))


def record_decision(
    connection: sqlite3.Connection, job: Candidate, harness: str, decision: Decision, now: float
) -> None:
    reasons = ",".join(sorted(f"{item.account}:{item.reason}" for item in decision.candidates))
    candidates = json.dumps([item.record(rank) for rank, item in enumerate(decision.candidates, 1)])
    if decision.pair is None:
        newest = connection.execute(
            f"SELECT id, outcome, reasons FROM {DECISIONS_TABLE} WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job.id,),
        ).fetchone()
        if newest is not None and (newest["outcome"], newest["reasons"]) == ("waiting", reasons):
            connection.execute(
                f"UPDATE {DECISIONS_TABLE} SET seen_at = ?, repeats = repeats + 1, candidates = ?"
                " WHERE id = ? AND seen_at <= ?",
                (now, candidates, newest["id"], now - DECISION_REFRESH_SECONDS),
            )
            return
    account, device = (None, None) if decision.pair is None else (decision.pair[0], decision.pair[1].name)
    connection.execute(
        f"""
        INSERT INTO {DECISIONS_TABLE} (
            decided_at, seen_at, repeats, job_id, harness, action, project,
            outcome, chosen_account, chosen_device, reasons, candidates
        )
        VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now, now, job.id, harness, job.action, job.repo,
            "waiting" if decision.pair is None else "placed", account, device, reasons, candidates,
        ),
    )
    connection.execute(f"DELETE FROM {DECISIONS_TABLE} WHERE seen_at < ?", (now - DECISION_RETENTION_SECONDS,))
    connection.execute(
        f"DELETE FROM {DECISIONS_TABLE} WHERE id <="
        f" (SELECT id FROM {DECISIONS_TABLE} ORDER BY id DESC LIMIT 1 OFFSET ?)",
        (DECISION_ROWS_MAX,),
    )


def harness_placeable(
    connection: sqlite3.Connection,
    machines: MachinesConfig | None,
    blocked: Blocked,
    loads: AccountLoads | None,
    used: Mapping[str, int],
    harness: str,
    now: float,
    refused: Collection[str],
) -> bool:
    if harness in refused:
        return False
    serving = None if machines is None else machines.serving(harness)
    if lane_limit.recipient_paused(connection, harness, now, serving) is not None:
        return False
    if (
        machines is not None
        and loads is not None
        and (loads.held or loads.closed or loads.signed_out)
        and choose_pair(machines, harness, used, blocked, loads) is None
    ):
        return False
    return True


def choose_device(
    config: MachinesConfig,
    harness: str,
    used: Mapping[str, int],
    blocked: Blocked = NOTHING_BLOCKED,
    avoid: Collection[str] = frozenset(),
    allowed: Collection[str] | None = None,
) -> Device | None:
    """The schedulable, non-draining device listing harness with the lowest utilization, or None.

    Utilization is slots held over slot_max, compared exactly. A tie goes to
    a remote device before the local box, remotes in machines.yml order
    (issue #223). A full device is never chosen, nor one whose factory
    checkout for harness is out of sync or being updated (#297). A device
    in `avoid` is chosen only when no other has a free slot (#218). With
    `allowed`, no device outside it is chosen.
    """
    ranked = _ranked_free(config, harness, used, blocked, avoid, allowed)
    return ranked[0][1] if ranked else None


def free_slots(
    config: MachinesConfig,
    harness: str,
    used: Mapping[str, int],
    blocked: Blocked = NOTHING_BLOCKED,
    allowed: Collection[str] | None = None,
) -> int:
    """Free slots, summed over every device listing harness that choose_device may pick."""
    total = 0
    for device in config.devices:
        if _places(device, harness, blocked, allowed):
            assert device.slot_max is not None
            total += max(0, device.slot_max - used.get(device.name, 0))
    return total


def _places(
    device: Device, harness: str, blocked: Blocked, allowed: Collection[str] | None
) -> bool:
    return (
        device.takes_new(harness)
        and not blocked.blocks(device.name, harness)
        and (allowed is None or device.name in allowed)
    )


class DevicePool:
    def __init__(
        self,
        queue: SQLiteJobQueue,
        config: MachinesConfig,
        *,
        machines_path: Path | None = None,
        head: Callable[[], str | None] = lambda: None,
        pins: Callable[[], Mapping[str, frozenset[str]] | None] = dict,
    ):
        shared = shared_tailscale_names(config.devices)
        if shared:
            raise QueueError(
                f"devices {', '.join(shared[0])} share one tailscale_name; "
                "one host has one slot_max"
            )
        self.queue = queue
        self.config = config
        self.machines_path = machines_path
        self.head = head
        self.pins = pins
        if not self._needs_schema():
            return
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {SLOTS_TABLE} (
                    job_id TEXT PRIMARY KEY,
                    device TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    os_user TEXT NOT NULL,
                    placed_at REAL NOT NULL
                )
                """
            )
            present = {
                str(row["name"])
                for row in connection.execute(f"PRAGMA table_info({SLOTS_TABLE})")
            }
            for name, kind in _SLOT_COLUMNS:
                if name not in present:
                    connection.execute(
                        f"ALTER TABLE {SLOTS_TABLE} ADD COLUMN {name} {kind}"
                    )
            connection.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {HEALTH_TABLE} (
                    device TEXT PRIMARY KEY,
                    last_ok_at REAL,
                    failing_since REAL
                )
                """
            )
            connection.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {PLACEMENTS_TABLE} (
                    job_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    device TEXT NOT NULL,
                    placed_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                f"CREATE INDEX IF NOT EXISTS {PLACEMENTS_TABLE}_window ON {PLACEMENTS_TABLE} (placed_at)"
            )
            connection.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {DECISIONS_TABLE} (
                    id INTEGER PRIMARY KEY,
                    decided_at REAL NOT NULL,
                    seen_at REAL NOT NULL,
                    repeats INTEGER NOT NULL,
                    job_id TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    action TEXT NOT NULL,
                    project TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    chosen_account TEXT,
                    chosen_device TEXT,
                    reasons TEXT NOT NULL,
                    candidates TEXT NOT NULL
                )
                """
            )
            connection.execute(
                f"CREATE INDEX IF NOT EXISTS {DECISIONS_TABLE}_job ON {DECISIONS_TABLE} (job_id, id)"
            )
            connection.execute(
                f"CREATE INDEX IF NOT EXISTS {DECISIONS_TABLE}_seen ON {DECISIONS_TABLE} (seen_at)"
            )
            if "placed_account" not in _columns(connection, "jobs"):
                connection.execute("ALTER TABLE jobs ADD COLUMN placed_account TEXT")
                epoch.register(connection)
                placed_at = epoch.sql("placed_at")
                for table in (SLOTS_TABLE, PLACEMENTS_TABLE):
                    connection.executemany(
                        "UPDATE jobs SET placed_account = ? WHERE id = ?",
                        connection.execute(
                            f"SELECT account, job_id FROM {table} WHERE account != '' ORDER BY {placed_at}, rowid"
                        ),
                    )
            connection.commit()

    def _needs_schema(self) -> bool:
        """True unless required tables and every F2-02 column already exist.

        Checked without a write lock, so a waiter starting while the poller
        writes does not queue behind it just to find nothing to do.
        """
        with self.queue.connect() as connection:
            columns = _columns(connection, SLOTS_TABLE)
            jobs = _columns(connection, "jobs")
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?, ?)",
                    (HEALTH_TABLE, PLACEMENTS_TABLE, DECISIONS_TABLE),
                )
            }
        return (
            not {HEALTH_TABLE, PLACEMENTS_TABLE, DECISIONS_TABLE} <= tables
            or "placed_account" not in jobs
            or not {name for name, _ in _SLOT_COLUMNS} <= columns
        )

    def _placement(
        self, connection: sqlite3.Connection
    ) -> tuple[MachinesConfig, live_settings.Live | None]:
        if self.machines_path is None:
            return self.config, None
        live = live_settings.recorded(connection, self.machines_path)
        return live.placement_config(self.config), live

    def placement_config(self) -> MachinesConfig:
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            config, _ = self._placement(connection)
            connection.commit()
        return config

    def serving(self, harness: str) -> frozenset[str]:
        """The accounts of harness on devices placement may use."""
        return self.placement_config().serving(harness)

    def place_qa(self, connection: sqlite3.Connection, job_id: str, repo: str) -> bool:
        """Hold a slot for a pinned project's QA job on a listed device.

        Runs inside the caller's open BEGIN IMMEDIATE transaction, the one
        that moves the job to running. True for an unpinned project, which
        holds no slot; False when no listed device has a free slot, and for
        every project while the pins are unknown (None). QA runs under no
        harness account, so a limited or capped account never closes its slot.
        """
        pins = self.pins()
        if pins is None:
            return False
        allowed = pins.get(repo.lower())
        if allowed is None:
            return True
        now = self.queue.now()
        config, _ = self._placement(connection)
        blocked = device_blocked(connection, now, config, self.head())
        used = _used(connection, config)
        for harness in sorted(HARNESSES):
            device = choose_device(config, harness, used, blocked, allowed=allowed)
            if device is not None:
                break
        else:
            return False
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {QA_SLOTS_TABLE} (
                job_id TEXT PRIMARY KEY,
                device TEXT NOT NULL,
                placed_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            f"""
            DELETE FROM {QA_SLOTS_TABLE}
            WHERE job_id NOT IN (SELECT id FROM jobs WHERE state = 'running')
            """
        )
        connection.execute(
            f"INSERT OR REPLACE INTO {QA_SLOTS_TABLE} (job_id, device, placed_at) VALUES (?, ?, ?)",
            (job_id, device.name, now),
        )
        return True

    def claim(
        self,
        harness: str,
        *,
        excluded_job_ids: Collection[str] = (),
        autostart: tuple[int, str | None] | None = None,
        token_hash: str | None = None,
    ) -> tuple[Job, Placement] | None:
        """Claim the oldest queued job for harness onto a free slot.

        `autostart` is the claiming autostart waiter's (pid, start); it is
        written on the slot in the same transaction as the claim.
        """
        if harness not in HARNESSES:
            raise QueueError(f"{harness!r} is not a harness; only harness jobs hold slots")
        excluded = frozenset(excluded_job_ids)
        pins = self.pins()
        if pins is None:
            return None
        refused = getattr(self.pins, "refused_harnesses", None)
        if callable(refused) and harness in refused():
            return None
        now = self.queue.now()
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            config, live = self._placement(connection)
            if live is not None and live.places_by_adopted():
                live_settings.record_seen(connection, harness, live.adopted)
            connection.execute(
                f"""
                DELETE FROM {SLOTS_TABLE}
                WHERE job_id IN (SELECT id FROM jobs WHERE state = 'queued')
                """
            )
            usage_readings.sweep_ended_jobs(connection, now)
            proof_placement.settle_unstarted(connection, now)
            blocked = placement_blocked(connection, now, config, self.head())
            used = _used(connection, config)
            loads = account_loads(connection, config, now)
            requirements = proof_placement.claim_requirements(connection)
            proof_placement.prune_capability_holds(connection)
            capabilities = proof_placement.queued_capabilities(connection)
            qualifications = {}

            @functools.cache
            def estimates(account: str, action: str, project: str) -> dict[str, usage_readings.Cost]:
                return {
                    window: usage_readings.estimate(
                        connection,
                        account=account,
                        harness=harness,
                        action=action,
                        project=project,
                        window=window,
                        now=now,
                    )
                    for window in usage_readings.WINDOWS
                }

            def signed_in_pairs(allowed: Collection[str] | None) -> list[tuple[str, Device]]:
                return [
                    (account, device)
                    for device in config.devices
                    if device.takes_new(harness) and (allowed is None or device.name in allowed)
                    for account in loads.signed_in_on(config, device.name, harness)
                ]

            for candidate in claim_order(
                connection, harness, now=now, serving=config.serving(harness), venue="local"
            ):
                if candidate.id in excluded:
                    continue
                key = (candidate.repo.lower(), candidate.action)
                if key in requirements:
                    pending = proof_placement.open_submission(connection, candidate.id)
                    if pending is not None:
                        detail = proof_placement.unconfirmed_detail(pending)
                        proof_placement.hold(connection, candidate, detail, now)
                        continue
                allowed = pins.get(key[0])
                if key in requirements and key not in qualifications:
                    qualifications[key] = proof_placement.qualify(
                        connection, config, requirements[key], harness, signed_in_pairs(allowed), now
                    )
                qualified, detail = qualifications.get(key, (None, None))
                if detail is not None:
                    proof_placement.hold(connection, candidate, detail, now)
                    continue
                if qualified:
                    proof_placement.clear_hold(connection, candidate)
                if candidate.id in capabilities:
                    pairs = [
                        (account, device)
                        for account, device in signed_in_pairs(allowed)
                        if qualified is None or (account, device.name) in qualified
                    ]
                    qualified, detail = proof_placement.qualify_capabilities(
                        connection, config, capabilities[candidate.id], harness, pairs, now
                    )
                    if detail is not None:
                        proof_placement.hold(
                            connection, candidate, detail, now, proof_placement.CAPABILITY_UNQUALIFIED
                        )
                        continue
                    proof_placement.clear_hold(connection, candidate, proof_placement.CAPABILITY_UNQUALIFIED)
                job_costs = functools.partial(estimates, action=candidate.action, project=candidate.repo)
                place = functools.partial(
                    decide, config, harness, used, blocked, loads,
                    costs=job_costs, now=now, allowed=allowed, qualified=qualified,
                )
                decision = place()
                if decision.pair is not None:
                    break
                record_decision(connection, candidate, harness, decision, now)
                if qualified or decision.forecast_blocked:
                    proof_placement.hold(connection, candidate, None, now)
            else:
                connection.commit()
                return None
            dropped = _lost_on(connection, candidate.id)
            if dropped == decision.pair[1].name:
                decision = place(avoid={dropped})
                assert decision.pair is not None
            record_decision(connection, candidate, harness, decision, now)
            account, device = decision.pair
            changed = connection.execute(
                """
                UPDATE jobs
                SET state = 'running', last_activity_at = ?, claim_token_hash = ?, placed_account = ?
                WHERE id = ? AND state = 'queued'
                """,
                (now, token_hash, account, candidate.id),
            ).rowcount
            if changed != 1:
                raise QueueError(f"job {candidate.id} changed during claim")
            os_user = device.harnesses[harness]
            claimer_pid, claimer_start = autostart if autostart is not None else (None, None)
            connection.execute(
                f"""
                INSERT INTO {SLOTS_TABLE} (
                    job_id, device, harness, os_user, placed_at,
                    autostart_pid, autostart_start, account
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (candidate.id, device.name, harness, os_user, now, claimer_pid, claimer_start, account),
            )
            connection.execute(
                f"""
                INSERT INTO {PLACEMENTS_TABLE} (
                    job_id, account, harness, device, placed_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (candidate.id, account, harness, device.name, now),
            )
            connection.execute(
                f"DELETE FROM {PLACEMENTS_TABLE} WHERE placed_at < ?",
                (now - BALANCE_WINDOW_SECONDS,),
            )
            costs = job_costs(account)
            usage_readings.record_job_start(
                connection,
                job_id=candidate.id,
                kind="device",
                account=account,
                harness=harness,
                action=candidate.action,
                project=candidate.repo,
                started_at=now,
                estimate={window: cost.value for window, cost in costs.items()},
                expected_seconds=usage_readings.expected_seconds(costs),
            )
            proof_placement.record_claim(
                connection, candidate.id, harness, account, device.name, now, required=key in requirements
            )
            updated = connection.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (candidate.id,),
            ).fetchone()
            assert updated is not None
            job = _job(updated, connection)
            connection.commit()
        return job, Placement(
            job_id=candidate.id,
            device=device.name,
            harness=harness,
            os_user=os_user,
            placed_at=now,
            autostart_pid=claimer_pid,
            autostart_start=claimer_start,
            account=account,
        )

    def release(self, job_id: str, *, owner: str, proof: Proof | None = None) -> bool:
        """Free a job's slot once its worker is confirmed gone. False if already free."""
        if owner not in HARNESSES:
            raise QueueError(f"unknown owner {owner!r}")
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_proof_while_slot_held(connection, job_id, proof)
            row = connection.execute(
                f"SELECT harness FROM {SLOTS_TABLE} WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                connection.commit()
                return False
            if row["harness"] != owner:
                raise QueueError(
                    f"slot for job {job_id} belongs to {row['harness']}, not {owner}"
                )
            now = self.queue.now()
            proof_placement.settle_released(connection, job_id, now)
            usage_readings.record_job_end(connection, job_id, now)
            connection.execute(
                f"DELETE FROM {SLOTS_TABLE} WHERE job_id = ?",
                (job_id,),
            )
            connection.commit()
        return True

    def requeue_unstarted(
        self,
        job_id: str,
        *,
        owner: str,
        runner: int,
        reason: str,
        proof: Proof | None = None,
        backoff_seconds: float | None = None,
    ) -> bool:
        """Requeue a placed job whose start failed before any worker (#94).

        One transaction, guarded: the job is still running for owner, and
        its slot is still run by `runner` (this `orch job run`) with no
        worker recorded, local or remote. The job goes back to queued with
        its queue-wait clock restarted (created_at is kept, so it keeps its
        place in line), its slot is freed, and nothing else changes: no
        round, no attempt, no failure. When `backoff_seconds` is positive,
        records a per-(device, owner) backoff in the same transaction before
        freeing the slot (#4837). Records a `requeued-unstarted` job
        event when the dispatcher's job_events table exists. On a finished
        ticket, or for a restored claim, the job is cancelled instead
        (retire_requeued, #108). False (nothing changed) when the guard does
        not hold.
        """
        if owner not in HARNESSES:
            raise QueueError(f"unknown owner {owner!r}")
        now = self.queue.now()
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_proof(connection, job_id, proof)
            changed = connection.execute(
                f"""
                UPDATE jobs SET state = 'queued', last_activity_at = ?
                WHERE id = ? AND state = 'running' AND recipient = ?
                  AND EXISTS (
                    SELECT 1 FROM {SLOTS_TABLE}
                    WHERE job_id = ? AND harness = ? AND runner_pid = ?
                      AND worker_pid IS NULL AND COALESCE(remote_started, 0) = 0
                  )
                """,
                (now, job_id, owner, job_id, owner, runner),
            ).rowcount
            if changed != 1:
                connection.commit()
                return False
            if backoff_seconds is not None and backoff_seconds > 0:
                slot = connection.execute(
                    f"SELECT device FROM {SLOTS_TABLE} WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if slot is not None:
                    back_off(
                        connection,
                        str(slot["device"]),
                        until=now + backoff_seconds,
                        reason=reason,
                        harness=owner,
                    )
            release_unstarted_claim(connection, job_id)
            if retire_requeued(connection, job_id, reason, now=now) is None and _has_table(
                connection, "job_events"
            ):
                job = connection.execute(
                    "SELECT repo, ticket_id, action, recipient FROM jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                connection.execute(
                    """
                    INSERT INTO job_events (
                        job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, 'requeued-unstarted', ?, ?)
                    """,
                    (
                        job_id,
                        str(job["repo"]).lower(),
                        job["ticket_id"],
                        job["action"],
                        job["recipient"],
                        f"{reason}; requeued, no round charged",
                        now,
                    ),
                )
            connection.commit()
        return True

    def placement(self, job_id: str) -> Placement | None:
        with self.queue.connect() as connection:
            row = connection.execute(
                f"SELECT * FROM {SLOTS_TABLE} WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return _placement(row)

    def attach_runner(
        self,
        job_id: str,
        *,
        owner: str,
        pid: int,
        start: str | None,
        alive: Callable[[int | None, str | None], bool],
        token_hash: str | None = None,
        proof: Proof | None = None,
    ) -> Placement:
        """Record the box process (`orch job run`) that runs a placed job.

        Refused while another recorded runner is still alive, so two runners
        never share one slot (the later one could release it under the other).
        `token_hash` (#96) is written in the same update, replacing any
        earlier run's, so only this run's token can finish the job.

        Returns the slot as read inside that transaction, with this runner
        on it (#70 F2.1): a worker an earlier runner recorded after the
        caller's own read is on it, so takeover is decided on this row.
        """

        def guard(row: sqlite3.Row) -> None:
            other = row["runner_pid"]
            if (
                other is not None
                and int(other) != pid
                and alive(int(other), _text(row["runner_start"]))
            ):
                raise QueueError(
                    f"job {job_id} is already run by pid {other} (a live orch job run); "
                    "a second run of a running job is refused and nothing was started"
                )

        row = self._update_slot(
            job_id,
            owner,
            "runner_pid = ?, runner_start = ?, run_token_hash = ?",
            (pid, start, token_hash),
            guard=guard,
            proof=proof,
            refuse_if_cancelled=True,
        )
        return replace(_placement(row), runner_pid=pid, runner_start=start)

    def attach_worker(
        self,
        job_id: str,
        *,
        owner: str,
        pid: int | None = None,
        start: str | None = None,
        remote: bool = False,
        tag: str | None = None,
        run_tag: str | None = None,
        run_scope: str | None = None,
        runner: int | None = None,
        proof: Proof | None = None,
    ) -> str | None:
        """Record the worker: a local command's pid, or that a remote start began.

        A remote start is recorded, with its worker tag (a fresh one unless
        given), before ssh is spawned, so a runner that dies mid-spawn still
        leaves the device to confirm the worker gone. Returns the tag.

        An opted-in claim with no open submission is rechecked in the same
        transaction: when its pair no longer qualifies the start is refused.

        With `runner` (#70 F2.1), refused unless that runner still runs the
        slot and the slot names no worker yet: a worker's identity is never
        overwritten.
        """

        def guard(row: sqlite3.Row) -> None:
            slot = _placement(row)
            if slot.runner_pid != runner:
                raise QueueError(
                    f"job {job_id} is now run by pid {slot.runner_pid}, not {runner}; "
                    "its worker was not recorded"
                )
            if slot.worker_pid is not None or slot.remote_started:
                named = slot.worker_pid if slot.worker_pid is not None else f"tag {slot.worker_tag}"
                raise QueueError(
                    f"job {job_id}'s slot already names worker {named}; "
                    "it is never overwritten"
                )

        def recheck(connection: sqlite3.Connection) -> None:
            proof_placement.submit(
                connection, lambda: self._placement(connection)[0], job_id, self.queue.now()
            )

        checked = guard if runner is not None else None
        if remote:
            worker_tag = tag if tag is not None else new_tag()
            self._update_slot(
                job_id,
                owner,
                "remote_started = 1, worker_tag = ?",
                (worker_tag,),
                guard=checked,
                within=recheck,
                proof=proof,
                refuse_if_cancelled=True,
            )
            return worker_tag
        self._update_slot(
            job_id,
            owner,
            "worker_pid = ?, worker_start = ?, run_tag = ?, run_scope = ?",
            (pid, start, run_tag, run_scope),
            guard=checked,
            within=recheck,
            proof=proof,
            refuse_if_cancelled=True,
        )
        return None

    def forget_worker(
        self,
        job_id: str,
        *,
        owner: str,
        runner: int,
        earlier: Placement,
        proof: Proof | None = None,
    ) -> None:
        """Drop the record of an earlier runner's worker, now confirmed gone.

        Guarded: the slot is still run by `runner` and still names exactly
        the worker that was confirmed gone, so a newer record is never
        dropped. The slot then reads as never started, and a start that
        fails before any worker can be requeued (#94). The worker's attempt
        is settled in the same transaction.
        """

        def worker(slot: Placement) -> tuple[object, ...]:
            return (slot.worker_pid, slot.worker_start, slot.remote_started, slot.worker_tag)

        def guard(row: sqlite3.Row) -> None:
            slot = _placement(row)
            if slot.runner_pid != runner or worker(slot) != worker(earlier):
                raise QueueError(
                    f"job {job_id}'s slot changed while its earlier worker was checked; "
                    "nothing was started"
                )

        def settle(connection: sqlite3.Connection) -> None:
            proof_placement.settle_released(connection, job_id, self.queue.now())

        had_worker = earlier.worker_pid is not None or earlier.remote_started
        self._update_slot(
            job_id,
            owner,
            "worker_pid = NULL, worker_start = NULL, remote_started = 0, worker_tag = NULL, "
            "run_tag = NULL, run_scope = NULL",
            (),
            guard=guard,
            within=settle if had_worker else None,
            proof=proof,
        )

    def held(self) -> tuple[HeldSlot, ...]:
        """Every held slot with its job's state, oldest placement first."""
        with self.queue.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT slots.*, jobs.state AS job_state
                FROM {SLOTS_TABLE} AS slots
                LEFT JOIN jobs ON jobs.id = slots.job_id
                ORDER BY slots.placed_at, slots.job_id
                """
            ).fetchall()
        return tuple(
            HeldSlot(
                placement=_placement(row),
                job_state=(
                    str(row["job_state"]) if row["job_state"] is not None else None
                ),
            )
            for row in rows
        )

    def health(self, device: str) -> tuple[float | None, float | None]:
        """(last_ok_at, failing_since) for a device, or (None, None)."""
        with self.queue.connect() as connection:
            row = connection.execute(
                f"SELECT last_ok_at, failing_since FROM {HEALTH_TABLE} WHERE device = ?",
                (device,),
            ).fetchone()
        if row is None:
            return None, None
        return _float(row["last_ok_at"]), _float(row["failing_since"])

    def record_contact(self, device: str, *, ok: bool, at: float) -> float | None:
        """Record one SSH probe. Returns failing_since (None while reachable)."""
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if ok:
                connection.execute(
                    f"""
                    INSERT INTO {HEALTH_TABLE} (device, last_ok_at, failing_since)
                    VALUES (?, ?, NULL)
                    ON CONFLICT(device) DO UPDATE SET
                        last_ok_at = excluded.last_ok_at,
                        failing_since = NULL
                    """,
                    (device, at),
                )
                connection.commit()
                return None
            connection.execute(
                f"""
                INSERT INTO {HEALTH_TABLE} (device, last_ok_at, failing_since)
                VALUES (?, NULL, ?)
                ON CONFLICT(device) DO UPDATE SET
                    failing_since = COALESCE(failing_since, excluded.failing_since)
                """,
                (device, at),
            )
            row = connection.execute(
                f"SELECT failing_since FROM {HEALTH_TABLE} WHERE device = ?",
                (device,),
            ).fetchone()
            connection.commit()
        return _float(row["failing_since"])

    def forget_health(self, *, keep: Collection[str]) -> None:
        """Drop the offline clock of every device that holds no slot now.

        A later failure then starts a fresh clock instead of resuming one
        left from an earlier outage.
        """
        kept = sorted(set(keep))
        marks = ", ".join("?" for _ in kept)
        where = f"WHERE device NOT IN ({marks})" if kept else ""
        with self.queue.connect() as connection:
            connection.execute(f"DELETE FROM {HEALTH_TABLE} {where}", kept)

    def orphans(self) -> list[Orphan]:
        with self.queue.connect() as connection:
            if not _has_table(connection, ORPHANS_TABLE):
                return []
            rows = connection.execute(
                f"SELECT * FROM {ORPHANS_TABLE} ORDER BY lost_at, job_id"
            ).fetchall()
        return [_orphan(row) for row in rows]

    def remember_run(self, job_id: str, tag: str | None, members: Mapping[int, str]) -> None:
        """Keep a lost box job's run tag and every process of it seen so far (pid -> start)."""
        with self.queue.connect() as connection:
            if _has_table(connection, ORPHANS_TABLE):
                _orphan_columns(connection)
                connection.execute(
                    f"UPDATE {ORPHANS_TABLE} SET run_tag = ?, members = ? WHERE job_id = ?",
                    (tag, json.dumps({str(pid): start for pid, start in members.items()}), job_id),
                )

    def forget_orphan(self, job_id: str, *, confirmed_gone: bool = True) -> None:
        """Drop a lost job's orphan row. Its proof attempt settles only when
        its worker is confirmed gone, not when nothing could check it."""
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not _has_table(connection, ORPHANS_TABLE):
                return
            orphan = connection.execute(
                f"DELETE FROM {ORPHANS_TABLE} WHERE job_id = ? RETURNING device, harness, lost_at",
                (job_id,),
            ).fetchone()
            if orphan is not None and confirmed_gone:
                proof_placement.settle_orphan(connection, job_id, **orphan, now=self.queue.now())
            connection.commit()

    def _update_slot(
        self,
        job_id: str,
        owner: str,
        assignments: str,
        values: tuple[object, ...],
        *,
        guard: Callable[[sqlite3.Row], None] | None = None,
        within: Callable[[sqlite3.Connection], None] | None = None,
        proof: Proof | None = None,
        refuse_if_cancelled: bool = False,
    ) -> sqlite3.Row:
        """Update one slot in its own transaction; returns the row read before the update."""
        if owner not in HARNESSES:
            raise QueueError(f"unknown owner {owner!r}")
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_latest_claim(connection, job_id, proof)
            row = connection.execute(
                f"SELECT * FROM {SLOTS_TABLE} WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                connection.commit()
                raise QueueError(f"job {job_id} holds no device slot")
            if row["harness"] != owner:
                raise QueueError(
                    f"slot for job {job_id} belongs to {row['harness']}, not {owner}"
                )
            if refuse_if_cancelled:
                refuse_cancelled(connection, job_id)
            if guard is not None:
                guard(row)
            if within is not None:
                within(connection)
            connection.execute(
                f"UPDATE {SLOTS_TABLE} SET {assignments} WHERE job_id = ?",
                (*values, job_id),
            )
            connection.commit()
        return row

    def record_steer(
        self, job_id: str, steerable: bool, reason: str, *, proof: Proof | None = None
    ) -> None:
        if reason not in STEER_REASONS:
            raise ValueError(f"unknown steer reason {reason!r}")
        with self.queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_latest_claim(connection, job_id, proof)
            connection.execute(
                f"UPDATE {SLOTS_TABLE} SET steerable = ?, steer_reason = ? WHERE job_id = ?",
                (int(steerable), reason, job_id),
            )
            connection.commit()

    def used(self) -> dict[str, int]:
        with self.queue.connect() as connection:
            return _used(connection, self.config)


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def read_autostart(
    connection: sqlite3.Connection, job_id: str
) -> tuple[int, str | None] | None:
    """The autostart waiter (pid, start) that claimed job_id, read without writing.

    None when the job holds no slot, was not claimed by an autostart waiter,
    or the slot table predates the autostart columns (no autostart claim can
    exist there).
    """
    present = {
        str(row[1]) for row in connection.execute(f"PRAGMA table_info({SLOTS_TABLE})")
    }
    if not {"job_id", "autostart_pid", "autostart_start"} <= present:
        return None
    row = connection.execute(
        f"SELECT autostart_pid, autostart_start FROM {SLOTS_TABLE} WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if row is None:
        return None
    pid = _int(tuple(row)[0])
    return None if pid is None else (pid, _text(tuple(row)[1]))


def _orphan(row: sqlite3.Row) -> Orphan:
    keys = set(row.keys())
    return Orphan(
        job_id=str(row["job_id"]),
        device=str(row["device"]),
        harness=str(row["harness"]),
        os_user=str(row["os_user"]),
        worker_tag=_text(row["worker_tag"]),
        lost_at=float(row["lost_at"]),
        runner_pid=_int(row["runner_pid"]) if "runner_pid" in keys else None,
        runner_start=_text(row["runner_start"]) if "runner_start" in keys else None,
        worker_pid=_int(row["worker_pid"]) if "worker_pid" in keys else None,
        worker_start=_text(row["worker_start"]) if "worker_start" in keys else None,
        run_tag=_text(row["run_tag"]) if "run_tag" in keys else None,
        members={
            int(pid): start for pid, start in json.loads(row["members"] or "{}").items()
        }
        if "members" in keys
        else {},
        run_scope=_text(row["run_scope"]) if "run_scope" in keys else None,
    )


def _placement(row: sqlite3.Row) -> Placement:
    return Placement(
        job_id=str(row["job_id"]),
        device=str(row["device"]),
        harness=str(row["harness"]),
        os_user=str(row["os_user"]),
        placed_at=float(row["placed_at"]),
        runner_pid=_int(row["runner_pid"]),
        runner_start=_text(row["runner_start"]),
        worker_pid=_int(row["worker_pid"]),
        worker_start=_text(row["worker_start"]),
        remote_started=bool(row["remote_started"]),
        worker_tag=_text(row["worker_tag"]),
        autostart_pid=_int(row["autostart_pid"]),
        autostart_start=_text(row["autostart_start"]),
        run_tag=_text(row["run_tag"]),
        run_scope=_text(row["run_scope"]),
        account=_text(row["account"]),
    )


def _int(value: object) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _text(value: object) -> str | None:
    return str(value) if value is not None else None


def _float(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _backoff_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {BACKOFF_TABLE} (
            device TEXT NOT NULL,
            harness TEXT NOT NULL DEFAULT '',
            until REAL NOT NULL,
            reason TEXT NOT NULL,
            PRIMARY KEY (device, harness)
        )
        """
    )
    if "harness" in _columns(connection, BACKOFF_TABLE):
        return
    next_table = f"{BACKOFF_TABLE}_next"
    connection.execute(f"DROP TABLE IF EXISTS {next_table}")
    connection.execute(
        f"""
        CREATE TABLE {next_table} (
            device TEXT NOT NULL,
            harness TEXT NOT NULL DEFAULT '',
            until REAL NOT NULL,
            reason TEXT NOT NULL,
            PRIMARY KEY (device, harness)
        )
        """
    )
    connection.execute(
        f"""
        INSERT INTO {next_table} (device, harness, until, reason)
        SELECT device, '', until, reason FROM {BACKOFF_TABLE}
        """
    )
    connection.execute(f"DROP TABLE {BACKOFF_TABLE}")
    connection.execute(f"ALTER TABLE {next_table} RENAME TO {BACKOFF_TABLE}")


def back_off(
    connection: sqlite3.Connection,
    device: str,
    *,
    until: float,
    reason: str,
    harness: str = "",
) -> None:
    """Keep new placements off device (or (device, harness) when harness is set) until `until`, in the caller's transaction (#460, #4837)."""
    if harness and harness not in HARNESSES:
        raise QueueError(f"unknown harness {harness!r}")
    _backoff_table(connection)
    connection.execute(
        f"""
        INSERT INTO {BACKOFF_TABLE} (device, harness, until, reason) VALUES (?, ?, ?, ?)
        ON CONFLICT(device, harness) DO UPDATE SET
            until = MAX(until, excluded.until),
            reason = excluded.reason
        """,
        (device, harness, until, reason),
    )


def _memory_holds_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {MEMORY_HOLDS_TABLE} (
            device TEXT PRIMARY KEY,
            until REAL NOT NULL,
            reason TEXT NOT NULL
        )
        """
    )


def hold_memory(connection: sqlite3.Connection, device: str, *, until: float, reason: str) -> None:
    _memory_holds_table(connection)
    connection.execute(
        f"INSERT OR REPLACE INTO {MEMORY_HOLDS_TABLE} (device, until, reason) VALUES (?, ?, ?)",
        (device, until, reason),
    )


def memory_held(connection: sqlite3.Connection, device: str, now: float) -> bool:
    _memory_holds_table(connection)
    row = connection.execute(
        f"SELECT 1 FROM {MEMORY_HOLDS_TABLE} WHERE device = ? AND until > ?", (device, now)
    ).fetchone()
    return row is not None


def clear_memory_hold(connection: sqlite3.Connection, device: str, now: float) -> None:
    """End device's hold at now; the row stays so the queue-wait clock sees when it ended."""
    _memory_holds_table(connection)
    connection.execute(
        f"UPDATE {MEMORY_HOLDS_TABLE} SET until = MIN(until, ?) WHERE device = ?", (now, device)
    )


def memory_holds(queue: SQLiteJobQueue) -> dict[str, str]:
    with queue.connect() as connection:
        if not _has_table(connection, MEMORY_HOLDS_TABLE):
            return {}
        rows = connection.execute(
            f"SELECT device, reason FROM {MEMORY_HOLDS_TABLE} WHERE until > ?", (queue.now(),)
        ).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


_ORPHAN_PIDS = (
    ("runner_pid", "INTEGER"),
    ("runner_start", "TEXT"),
    ("worker_pid", "INTEGER"),
    ("worker_start", "TEXT"),
    ("run_tag", "TEXT"),
    ("run_scope", "TEXT"),
)


def _orphan_columns(connection: sqlite3.Connection) -> None:
    present = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({ORPHANS_TABLE})")}
    for name, kind in (*_ORPHAN_PIDS, ("members", "TEXT")):
        if name not in present:
            connection.execute(f"ALTER TABLE {ORPHANS_TABLE} ADD COLUMN {name} {kind}")


def orphan_slot(connection: sqlite3.Connection, job_id: str, now: float) -> None:
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {ORPHANS_TABLE} (
            job_id TEXT PRIMARY KEY,
            device TEXT NOT NULL,
            harness TEXT NOT NULL,
            os_user TEXT NOT NULL,
            worker_tag TEXT,
            lost_at REAL NOT NULL
        )
        """
    )
    _orphan_columns(connection)
    pids = ", ".join(name for name, _ in _ORPHAN_PIDS)
    connection.execute(
        f"""
        INSERT OR REPLACE INTO {ORPHANS_TABLE}
            (job_id, device, harness, os_user, worker_tag, lost_at, {pids})
        SELECT job_id, device, harness, os_user, worker_tag, ?, {pids} FROM {SLOTS_TABLE}
        WHERE job_id = ?
        """,
        (now, job_id),
    )
    usage_readings.record_job_end(connection, job_id, now)
    connection.execute(f"DELETE FROM {SLOTS_TABLE} WHERE job_id = ?", (job_id,))


def device_blocked(
    connection: sqlite3.Connection,
    now: float,
    config: MachinesConfig | None,
    head: str | None,
    *,
    memory: bool = True,
) -> Blocked:
    blocked = device_sync.checkout_blocks(device_sync.read(connection), head, orch_host(config))
    devices: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    if _has_table(connection, BACKOFF_TABLE):
        if "harness" in _columns(connection, BACKOFF_TABLE):
            for device, harness in connection.execute(
                f"SELECT device, harness FROM {BACKOFF_TABLE} WHERE until > ?", (now,)
            ):
                if harness:
                    pairs.add((str(device), str(harness)))
                else:
                    devices.add(str(device))
        else:
            for (device,) in connection.execute(
                f"SELECT device FROM {BACKOFF_TABLE} WHERE until > ?", (now,)
            ):
                devices.add(str(device))
    if memory and _has_table(connection, MEMORY_HOLDS_TABLE):
        for (device,) in connection.execute(
            f"SELECT device FROM {MEMORY_HOLDS_TABLE} WHERE until > ?", (now,)
        ):
            devices.add(str(device))
    return replace(blocked, devices=blocked.devices | devices, pairs=blocked.pairs | pairs)


def placement_blocked(
    connection: sqlite3.Connection,
    now: float,
    config: MachinesConfig | None,
    head: str | None,
    *,
    memory: bool = True,
) -> Blocked:
    blocked = device_blocked(connection, now, config, head, memory=memory)
    loads = account_loads(connection, config, now)
    pairs = {
        (device.name, harness)
        for device in (config.devices if config is not None else ())
        for harness in device.harnesses
        if not loads.taking_work(config, device.name, harness)
    }
    return replace(blocked, pairs=blocked.pairs | pairs)


def placement_blocks(
    queue: SQLiteJobQueue, config: MachinesConfig | None, head: str | None, *, memory: bool = True
) -> Blocked:
    with queue.connect() as connection:
        return placement_blocked(connection, queue.now(), config, head, memory=memory)


def backed_off_through(queue: SQLiteJobQueue, config: MachinesConfig) -> dict[str, float]:
    now = queue.now()
    device_until: dict[str, float] = {}
    pair_until: dict[tuple[str, str], float] = {}
    with queue.connect() as connection:
        if _has_table(connection, BACKOFF_TABLE):
            if "harness" in _columns(connection, BACKOFF_TABLE):
                for device, harness, at in connection.execute(
                    f"SELECT device, harness, until FROM {BACKOFF_TABLE}"
                ):
                    capped = min(float(at), now)
                    if harness:
                        key = (str(device), str(harness))
                        pair_until[key] = max(pair_until.get(key, 0.0), capped)
                    else:
                        name = str(device)
                        device_until[name] = max(device_until.get(name, 0.0), capped)
            else:
                for device, at in connection.execute(f"SELECT device, until FROM {BACKOFF_TABLE}"):
                    name = str(device)
                    device_until[name] = max(device_until.get(name, 0.0), min(float(at), now))
        if _has_table(connection, MEMORY_HOLDS_TABLE):
            for device, at in connection.execute(f"SELECT device, until FROM {MEMORY_HOLDS_TABLE}"):
                name = str(device)
                device_until[name] = max(device_until.get(name, 0.0), min(float(at), now))
    through: dict[str, float] = {}
    for device in config.devices:
        whole = device_until.get(device.name)
        for harness in HARNESSES:
            if not device.eligible(harness):
                continue
            pair = pair_until.get((device.name, harness))
            if whole is None and pair is None:
                continue
            at = max(v for v in (whole, pair) if v is not None)
            through[harness] = max(through.get(harness, 0.0), at)
    return through


def used_slots(queue: SQLiteJobQueue, config: MachinesConfig | None) -> dict[str, int]:
    """Slots in use per device, as claims see them (issue #90)."""
    with queue.connect() as connection:
        return _used(connection, config)


def slots_in_use(
    connection: sqlite3.Connection,
    config: MachinesConfig | None,
) -> dict[str, int]:
    """used_slots on an open connection (the feeder's capacity read)."""
    return _used(connection, config)


LINK_DROP_TAG = "; worker tag "


def link_drop_detail(device: str, minutes: str, tag: str) -> str:
    return f"{device}: no certain answer for {minutes}{LINK_DROP_TAG}{tag}"


def device_lost_detail(device: str, reason: str, tag: str | None) -> str:
    return f"{device}: {reason}" + ("" if tag is None else f"{LINK_DROP_TAG}{tag}")


def _lost_on(connection: sqlite3.Connection, job_id: str) -> str | None:
    """#218: the device job_id's latest run lost its link to, or None."""
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'job_events'"
    ).fetchone()
    if table is None:
        return None
    row = connection.execute(
        """
        SELECT event, detail FROM job_events
        WHERE job_id = ? AND event IN ('run-died', 'run-exited', 'link-drop', 'device-lost')
        ORDER BY id DESC LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    if row is None or row[0] not in ("link-drop", "device-lost"):
        return None
    return str(row[1]).split(": ", 1)[0]


def _used(
    connection: sqlite3.Connection,
    config: MachinesConfig | None = None,
) -> dict[str, int]:
    """Held slots per device, running QA jobs' slots, plus every running
    harness job that has no placement (a claim made without a device, issue #90) on the orch host.

    Such a job runs on the orch host all the same, so it takes a slot there:
    the host never runs more than its slot_max, however the job was claimed.
    """
    has_slots = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (SLOTS_TABLE,),
    ).fetchone() is not None
    used: dict[str, int] = {}
    if has_slots:
        used = {
            str(row[0]): int(row[1])
            for row in connection.execute(
                f"SELECT device, COUNT(*) FROM {SLOTS_TABLE} GROUP BY device"
            )
        }
    if _has_table(connection, QA_SLOTS_TABLE):
        for device, count in connection.execute(
            f"""
            SELECT slots.device, COUNT(*) FROM {QA_SLOTS_TABLE} AS slots
            JOIN jobs ON jobs.id = slots.job_id
            WHERE jobs.state = 'running'
            GROUP BY slots.device
            """
        ):
            used[str(device)] = used.get(str(device), 0) + int(count)
    harnesses = sorted(HARNESSES)
    marks = ", ".join("?" for _ in harnesses)
    unplaced_filter = (
        f" AND id NOT IN (SELECT job_id FROM {SLOTS_TABLE})" if has_slots else ""
    )
    unplaced = int(
        connection.execute(
            f"SELECT COUNT(*) FROM jobs WHERE state = 'running' "
            f"AND recipient IN ({marks}){unplaced_filter}",
            harnesses,
        ).fetchone()[0]
    )
    if unplaced:
        host = orch_host(config)
        used[host] = used.get(host, 0) + unplaced
    return used
