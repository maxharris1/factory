"""Read-only status summary for the tracker and local job list.

A running job is shown with its lib/job_state.py state (claimed, running,
stale or dead) instead of the queue's plain `running` (#75), so a job a bot
claimed and never started, or whose heartbeat stopped, reads as such.
The Health section (#92) lists each component heartbeat (lib/health.py) and
marks a queued job with no live waiter for its harness.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, TextIO

from lib import config_home, health as component_health
from lib import lane_limit
from lib.device_pool import SLOTS_TABLE, Placement, placed_account
from lib.feeder import fed_untracked, feeder_counts, feeder_items, last_feeder_poll
from lib.feeder_gates import ATTENTION_CRITICAL_PATH, ATTENTION_IDLE_BLOCKED
from lib.job_state import Alive, JobStateConfig, derive, liveness, read_placements
from lib.linear_webhook import WebhookHealth, read_health
from lib.machines_yml import (
    DEFAULT_ORCH_HOST,
    MachinesConfig,
    default_account,
    load_machines_yml,
    orch_host,
)
from lib.orch_yml import load_orch_yml
from lib.pr_title import label, read_sources
from lib.queue import RECIPIENTS
from lib.schema import HARNESSES
from lib.worktrees import pid_alive

ROOT = Path(__file__).resolve().parent.parent

MERGE_QUEUE_STATES = ("merge-queue", "updating")
FED_UNTRACKED_SECONDS = 15 * 60
ATTENTION_GROUPS = {
    ATTENTION_CRITICAL_PATH: "Critical-path blockers",
    ATTENTION_IDLE_BLOCKED: "Idle-blocked-ready",
}
PAUSED_STATES = frozenset(
    {"waiting-max", "waiting-external", "awaiting-ok", "stuck", "blocked", "capped"}
)
# Issue #86: the dispatcher's ship_holds table names who a held PR waits on.
SHIP_HOLDS_TABLE = "ship_holds"


class StatusError(RuntimeError):
    pass


@dataclass(frozen=True)
class Retried:
    count: int
    stuck_reason: str | None
    action: str | None
    recorded_at: float


@dataclass(frozen=True)
class TrackerRow:
    repo: str
    ticket_id: str
    tracker: str
    state: str
    paused_action: str | None = None
    stuck: bool = False
    stuck_reason: str | None = None
    # Issue #86: the hold approver while the ticket is awaiting-ok.
    waiting_on: str | None = None
    # #130: when the covering APPROVE landed, for a merge-queue position.
    approved_at: float | None = None
    # Issue #115: the source issue and the PR, shown issue first.
    source: str | None = None
    pr_number: str | None = None
    retried: Retried | None = None


@dataclass(frozen=True)
class JobRow:
    id: str
    repo: str
    ticket_id: str
    action: str
    recipient: str
    state: str
    created_at: float
    last_activity_at: float
    # lib/job_state.py's state, set by build_status for a running job.
    job_state: str | None = None
    source: str | None = None
    pr_number: str | None = None
    retried: Retried | None = None


@dataclass(frozen=True)
class DeviceRow:
    device: str
    harnesses: tuple[str, ...] | None
    used: int
    slot_max: int | None
    enabled: bool = True
    drain: bool = False
    placeholder: bool = False
    listed: bool = True


@dataclass(frozen=True)
class FeederItem:
    repo: str
    issue: str
    state: str
    pr: str | None = None
    reason: str | None = None  # why a waiting-blocked ticket waits (#156)
    tier: int | None = None
    own_tier: int | None = None


@dataclass(frozen=True)
class FeederState:
    """The backlog feeder at its last poll (issue #85)."""

    eligible: int
    fed: int
    waiting_capacity: int
    waiting_blocked: int = 0
    items: tuple[FeederItem, ...] = ()


@dataclass(frozen=True)
class AttentionRow:
    repo: str
    ticket_id: str
    reason: str
    detail: str | None
    source: str | None = None
    pr_number: str | None = None


@dataclass(frozen=True)
class QaRunRow:
    repo: str
    ticket_id: str
    runner: str
    scope: str
    arm: str
    lanes: int
    started_at: float


@dataclass(frozen=True)
class Status:
    observed_at: float
    queued: tuple[JobRow, ...]
    # Running grok wakes: bot-to-bot, they hold no device slot.
    wakes: tuple[JobRow, ...]
    devices: tuple[DeviceRow, ...]
    paused: tuple[TrackerRow, ...]
    device_jobs: Mapping[str, tuple[JobRow, ...]] = field(default_factory=dict)
    # Only when a Linear webhook listener or webhook-mode poller has run on
    # this database (#55).
    webhook: WebhookHealth | None = None
    feeder: FeederState | None = None
    attention: tuple[AttentionRow, ...] = ()
    # Running harness jobs with no device placement (a claim made without a
    # device, issue #90): listed and counted on the orch host.
    unplaced: frozenset[str] = frozenset()
    # Component heartbeats (#92), when build_status was given a reader.
    health: component_health.HealthReport | None = None
    # When each running job was claimed: its slot's placed_at, else created_at.
    started: Mapping[str, float] = field(default_factory=dict)
    # #130: approved tickets watched until merge, oldest approval first.
    merge_queue: tuple[TrackerRow, ...] = ()
    lane_limits: Mapping[str, str] = field(default_factory=dict)
    qa_runs: tuple[QaRunRow, ...] = ()
    accounts: Mapping[str, str] = field(default_factory=dict)


class TrackerReader(Protocol):
    def tracker_rows(self) -> tuple[TrackerRow, ...]: ...


class JobReader(Protocol):
    def job_rows(self) -> tuple[JobRow, ...]: ...


class SQLiteStatusReader:
    """Read the existing dispatcher database without initializing or mutating it."""

    def __init__(self, path: Path, *, serving: Mapping[str, frozenset[str]] | None = None):
        self.path = path
        self.serving = serving or {}
        self._snapshot: (
            tuple[tuple[TrackerRow, ...], tuple[JobRow, ...], dict[str, str]] | None
        ) = None
        self._slots: dict[str, Placement] = {}

    def tracker_rows(self) -> tuple[TrackerRow, ...]:
        return self._rows()[0]

    def job_rows(self) -> tuple[JobRow, ...]:
        return self._rows()[1]

    def placements(self) -> dict[str, str]:
        """Device-pool slots held, as job id -> device."""
        return self._rows()[2]

    def slots(self) -> dict[str, Placement]:
        """Device-pool slots held, as job id -> the full placement."""
        self._rows()
        return self._slots

    def slot_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for device in self.placements().values():
            counts[device] = counts.get(device, 0) + 1
        return counts

    def lane_limits(self, now: float) -> dict[str, str]:
        """#367: `usage limit until <time>` for each paused lane, keyed by
        recipient, and for each limited account, keyed `recipient (account)`.
        A lane pauses as lane_limit.recipient_paused decides, with
        the serving accounts this reader was given."""
        connection = self._connect()
        try:
            paused = [
                lane_limit.recipient_paused(connection, recipient, now, self.serving.get(recipient))
                for recipient in RECIPIENTS
            ]
            accounts = lane_limit.account_limits(connection, now)
        finally:
            connection.close()
        return {
            **{limit.recipient: lane_limit.label(limit) for limit in paused if limit is not None},
            **{
                f"{limit.recipient} ({account})": lane_limit.label(limit)
                for account, limit in accounts.items()
            },
        }

    def feeder(self) -> FeederState | None:
        """The feeder's last poll, or None when no feeder has run here."""
        connection = self._connect()
        try:
            if last_feeder_poll(connection) is None:
                return None
            items = feeder_items(connection)
            counts = feeder_counts(connection)
        finally:
            connection.close()
        return FeederState(
            eligible=counts["eligible"],
            fed=counts["fed"],
            waiting_capacity=counts["waiting_capacity"],
            waiting_blocked=counts["waiting_blocked"],
            items=tuple(
                FeederItem(
                    repo=str(item["repo"]),
                    issue=str(item["issue"]),
                    state=str(item["state"]),
                    pr=str(item["pr_number"]) if item["pr_number"] is not None else None,
                    reason=str(item["waiting_reason"]) if item["waiting_reason"] else None,
                    tier=None if item["tier"] is None else int(item["tier"]),
                    own_tier=None if item["own_tier"] is None else int(item["own_tier"]),
                )
                for item in items
            ),
        )

    def attention(self) -> tuple[AttentionRow, ...]:
        """Tickets flagged needs-attention (#83, #84) that are not finished."""
        connection = self._connect()
        try:
            present = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'needs_attention'"
            ).fetchone()
            if present is None:
                return ()
            finished = (
                """
                LEFT JOIN ticket_state AS state
                  ON state.repo = flag.repo AND state.ticket_id = flag.ticket_id
                WHERE COALESCE(state.workflow_state, '') NOT IN ('merged', 'done')
                """
                if _has_table(connection, "ticket_state")
                else ""
            )
            rows = connection.execute(
                f"""
                SELECT flag.repo, flag.ticket_id, flag.reason, flag.detail
                FROM needs_attention AS flag
                {finished}
                ORDER BY flag.raised_at, flag.repo, flag.ticket_id, flag.reason
                """
            ).fetchall()
            sources = read_sources(connection)
        finally:
            connection.close()
        return tuple(
            AttentionRow(
                repo=str(row["repo"]),
                ticket_id=str(row["ticket_id"]),
                reason=str(row["reason"]),
                detail=str(row["detail"]) if row["detail"] is not None else None,
                **_source(sources, row),
            )
            for row in rows
        )

    def fed_untracked(self, now: float) -> tuple[AttentionRow, ...]:
        """Tickets fed more than FED_UNTRACKED_SECONDS ago that no poll has tracked."""
        connection = self._connect()
        try:
            rows = fed_untracked(connection, fed_before=now - FED_UNTRACKED_SECONDS)
            sources = read_sources(connection)
        finally:
            connection.close()
        return tuple(
            AttentionRow(
                repo=repo,
                ticket_id=ticket_id,
                reason="fed-untracked",
                detail=f"fed {_age(now, fed_at)} ago, not tracked yet",
                **_source(sources, {"repo": repo, "ticket_id": ticket_id}),
            )
            for repo, ticket_id, _, fed_at in rows
        )

    def qa_runs(self) -> tuple[QaRunRow, ...]:
        connection = self._connect()
        try:
            if not (_has_table(connection, "qa_runs") and _has_table(connection, "qa_lanes")):
                return ()
            rows = connection.execute(
                """
                SELECT run.repo, run.ticket_id, run.runner, run.scope, run.arm, run.started_at,
                       COUNT(DISTINCT lane.slice) AS lanes
                FROM qa_runs AS run
                LEFT JOIN qa_lanes AS lane
                  ON lane.run_id = run.run_id AND lane.kind != 'base-check'
                WHERE run.state = 'running'
                GROUP BY run.run_id
                """
            ).fetchall()
        finally:
            connection.close()
        return tuple(
            QaRunRow(
                repo=str(row["repo"]),
                ticket_id=str(row["ticket_id"]),
                runner=str(row["runner"]),
                scope=str(row["scope"]),
                arm=str(row["arm"]),
                lanes=int(row["lanes"]),
                started_at=float(row["started_at"]),
            )
            for row in rows
        )

    def webhook_health(self) -> WebhookHealth | None:
        connection = self._connect()
        try:
            return read_health(connection)
        finally:
            connection.close()

    def _rows(
        self,
    ) -> tuple[tuple[TrackerRow, ...], tuple[JobRow, ...], dict[str, str]]:
        if self._snapshot is not None:
            return self._snapshot
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            approvers = _hold_approvers(connection)
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(ticket_state)")
            }
            approved_at = (
                "state.approved_at" if "approved_at" in columns else "NULL"
            )
            queue_hold_head = (
                "state.queue_hold_head" if "queue_hold_head" in columns else "NULL"
            )
            tracker_rows = (
                connection.execute(
                    f"""
                    SELECT tracked.repo, tracked.ticket_id, tracked.tracker,
                           COALESCE(state.workflow_state, 'intake') AS workflow_state,
                           state.paused_action, COALESCE(state.stuck, 0) AS stuck,
                           state.stuck_reason, {approved_at} AS approved_at,
                           {queue_hold_head} AS queue_hold_head
                    FROM tracked_tickets AS tracked
                    LEFT JOIN ticket_state AS state
                      ON state.repo = tracked.repo
                     AND state.ticket_id = tracked.ticket_id
                    """
                ).fetchall()
                if _has_table(connection, "tracked_tickets")
                and _has_table(connection, "ticket_state")
                else []
            )
            job_rows = (
                connection.execute(
                    """
                    SELECT id, repo, ticket_id, action, recipient, state,
                           created_at, last_activity_at
                    FROM jobs
                    WHERE state IN ('queued', 'running')
                    """
                ).fetchall()
                if _has_table(connection, "jobs")
                else []
            )
            has_slots = _has_table(connection, SLOTS_TABLE)
            placements = (
                {
                    str(row[0]): str(row[1])
                    for row in connection.execute(
                        f"SELECT job_id, device FROM {SLOTS_TABLE}"
                    )
                }
                if has_slots
                else {}
            )
            self._slots = read_placements(connection) if has_slots else {}
            sources = read_sources(connection)
            retried = _retried_by_ticket(connection)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        tracker = tuple(
            TrackerRow(
                repo=str(row["repo"]),
                ticket_id=str(row["ticket_id"]),
                tracker=str(row["tracker"]),
                state=str(row["workflow_state"]),
                paused_action=(
                    str(row["paused_action"])
                    if row["paused_action"] is not None
                    else None
                ),
                stuck=bool(row["stuck"]),
                stuck_reason=(
                    str(row["stuck_reason"])
                    if row["stuck_reason"] is not None
                    else None
                ),
                waiting_on=(
                    approvers.get((str(row["repo"]), str(row["ticket_id"])))
                    if row["workflow_state"] == "awaiting-ok"
                    or (row["workflow_state"] == "merge-queue" and row["queue_hold_head"])
                    else None
                ),
                approved_at=(
                    float(row["approved_at"]) if row["approved_at"] is not None else None
                ),
                **_source(sources, row),
                retried=retried.get((str(row["repo"]).casefold(), str(row["ticket_id"]))),
            )
            for row in tracker_rows
        )
        jobs = tuple(
            JobRow(
                id=str(row["id"]),
                repo=str(row["repo"]),
                ticket_id=str(row["ticket_id"]),
                action=str(row["action"]),
                recipient=str(row["recipient"]),
                state=str(row["state"]),
                created_at=float(row["created_at"]),
                last_activity_at=float(row["last_activity_at"]),
                **_source(sources, row),
                retried=retried.get((str(row["repo"]).casefold(), str(row["ticket_id"]))),
            )
            for row in job_rows
        )
        self._snapshot = (tracker, jobs, placements)
        return self._snapshot

    def _connect(self) -> sqlite3.Connection:
        if not self.path.is_file():
            raise StatusError(f"database does not exist: {self.path}")
        wal_path = Path(f"{self.path}-wal")
        # A -wal that appears or goes after this check, or a -wal with no
        # -shm, at worst fails or shows the last checkpoint; it never writes.
        query = "?mode=ro" if wal_path.exists() else "?mode=ro&immutable=1"
        uri = self.path.resolve().as_uri() + query
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(uri, uri=True)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            return connection
        except sqlite3.Error as exc:
            if connection is not None:
                connection.close()
            raise StatusError(f"cannot read database: {exc}") from exc


def _source(
    sources: Mapping[tuple[str, str], tuple[str, str | None]],
    row: sqlite3.Row | Mapping[str, str],
) -> dict[str, str | None]:
    found = sources.get((str(row["repo"]).casefold(), str(row["ticket_id"])))
    return {"source": found[0], "pr_number": found[1]} if found else {}


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _retried_by_ticket(connection: sqlite3.Connection) -> dict[tuple[str, str], Retried]:
    if not _has_table(connection, "ticket_retries"):
        return {}
    found: dict[tuple[str, str], Retried] = {}
    for row in connection.execute(
        """
        SELECT repo, ticket_id, stuck_reason, resumed_action, recorded_at
        FROM ticket_retries WHERE outcome NOT LIKE 'rejected-%'
        ORDER BY recorded_at, rowid
        """
    ):
        key = (str(row["repo"]).casefold(), str(row["ticket_id"]))
        previous = found.get(key)
        found[key] = Retried(
            count=(previous.count if previous else 0) + 1,
            stuck_reason=row["stuck_reason"],
            action=row["resumed_action"],
            recorded_at=float(row["recorded_at"]),
        )
    return found


def _ticket_key(ticket_id: str) -> tuple[int, int | str]:
    return (0, int(ticket_id)) if ticket_id.isdigit() else (1, ticket_id.casefold())


def _hold_approvers(connection: sqlite3.Connection) -> dict[tuple[str, str], str]:
    """(repo, ticket id) -> approver of the ticket's latest hold, if any."""
    if not _has_table(connection, SHIP_HOLDS_TABLE):
        return {}
    return {
        (str(row[0]), str(row[1])): str(row[2])
        for row in connection.execute(
            f"SELECT repo, ticket_id, approver FROM {SHIP_HOLDS_TABLE}"
        )
    }


def device_rows(
    config: MachinesConfig,
    used: dict[str, int],
) -> tuple[DeviceRow, ...]:
    """machines.yml order, then held slots on devices no longer listed."""
    rows = [
        DeviceRow(
            device=device.name,
            harnesses=(
                None
                if "harnesses" in device.placeholders
                else tuple(device.harnesses)
            ),
            used=used.get(device.name, 0),
            slot_max=device.slot_max,
            enabled=device.enabled,
            drain=device.drain,
            placeholder=device.placeholder,
        )
        for device in config.devices
    ]
    listed = {device.name for device in config.devices}
    rows.extend(
        DeviceRow(device=name, harnesses=None, used=count, slot_max=None, listed=False)
        for name, count in sorted(used.items())
        if name not in listed
    )
    return tuple(rows)


def build_status(
    tracker: TrackerReader,
    jobs: JobReader,
    *,
    clock: Callable[[], float] = time.time,
    devices: Sequence[DeviceRow] = (),
    placements: Mapping[str, str] | None = None,
    webhook: WebhookHealth | None = None,
    slots: Mapping[str, Placement] | None = None,
    job_states: JobStateConfig | None = None,
    alive: Alive | None = None,
    feeder: FeederState | None = None,
    attention: Sequence[AttentionRow] = (),
    qa_runs: Sequence[QaRunRow] = (),
    health: Callable[[float, list[tuple[str, str]]], component_health.HealthReport]
    | None = None,
    lane_limits: Callable[[float], Mapping[str, str]] | None = None,
    host: str = DEFAULT_ORCH_HOST,
    accounts: Mapping[str, str] | None = None,
) -> Status:
    """`placements` maps job id -> device for held device-pool slots. A
    running job with a placement is listed under its device. A running
    harness job without one (a claim made with no device, issue #90) runs on
    the orch host `host`, so it is listed under that device and counted in its slots:
    one slot count per device. Running grok wakes hold no slot and are
    listed apart. Each running job gets its job_state from `slots` (the
    full placements), the stale threshold in `job_states`, and `alive` (a
    local pid check, or None). `health(now, queued)` builds the Health
    section from (job id, recipient) for each queued job."""
    observed_at = clock()
    config = job_states if job_states is not None else JobStateConfig()
    held = slots or {}
    job_rows = tuple(
        replace(
            row,
            job_state=derive(
                last_activity_at=row.last_activity_at,
                now=observed_at,
                placement=held.get(row.id),
                stale_seconds=config.stale_seconds,
                liveness=liveness(held.get(row.id), alive),
            ),
        )
        if row.state == "running"
        else row
        for row in jobs.job_rows()
    )
    tracker_rows = tracker.tracker_rows()
    placed = placements or {}
    running = sorted(
        (row for row in job_rows if row.state == "running"),
        key=lambda row: (
            row.recipient,
            row.repo.casefold(),
            _ticket_key(row.ticket_id),
            row.id,
        ),
    )
    report = (
        health(
            observed_at,
            [(row.id, row.recipient) for row in job_rows if row.state == "queued"],
        )
        if health is not None
        else None
    )
    device_rows_out = list(devices)
    device_jobs: dict[str, tuple[JobRow, ...]] = {}
    unplaced: set[str] = set()
    for row in running:
        if row.id in placed:
            name = placed[row.id]
        elif row.recipient != "grok":
            name = host
            unplaced.add(row.id)
        else:
            continue
        device_jobs[name] = (*device_jobs.get(name, ()), row)
    if unplaced:
        for index, row in enumerate(device_rows_out):
            if row.device == host:
                device_rows_out[index] = replace(row, used=row.used + len(unplaced))
                break
        else:
            device_rows_out.insert(
                0,
                DeviceRow(device=host, harnesses=None, used=len(unplaced), slot_max=None,
                          listed=False),
            )
    return Status(
        observed_at=observed_at,
        lane_limits=lane_limits(observed_at) if lane_limits is not None else {},
        queued=tuple(
            sorted(
                (row for row in job_rows if row.state == "queued"),
                key=lambda row: (row.created_at, row.id),
            )
        ),
        webhook=webhook,
        feeder=feeder,
        attention=tuple(attention),
        qa_runs=tuple(
            sorted(
                qa_runs,
                key=lambda row: (row.repo.casefold(), _ticket_key(row.ticket_id), row.runner),
            )
        ),
        health=report,
        wakes=tuple(
            row for row in running if row.id not in placed and row.recipient == "grok"
        ),
        devices=tuple(device_rows_out),
        device_jobs=device_jobs,
        started={
            row.id: held[row.id].placed_at if row.id in held else row.created_at
            for row in running
        },
        unplaced=frozenset(unplaced),
        accounts=accounts or {},
        merge_queue=tuple(
            sorted(
                (
                    row
                    for row in tracker_rows
                    if not row.stuck
                    and (
                        row.state in MERGE_QUEUE_STATES
                        or (row.state == "waiting-external" and row.approved_at is not None)
                    )
                ),
                key=lambda row: (
                    row.repo.casefold(),
                    row.approved_at if row.approved_at is not None else float("inf"),
                    row.ticket_id,
                ),
            )
        ),
        paused=tuple(
            sorted(
                (
                    row
                    for row in tracker_rows
                    if row.stuck or row.state in PAUSED_STATES or row.waiting_on is not None
                ),
                key=lambda row: (
                    row.repo.casefold(),
                    _ticket_key(row.ticket_id),
                    row.tracker,
                ),
            )
        ),
    )


def render(status: Status) -> str:
    timestamp = datetime.fromtimestamp(
        status.observed_at,
        tz=timezone.utc,
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"orch status {timestamp}", "", f"Queue ({len(status.queued)})"]
    lines.extend(
        _job_line(row, status.observed_at, row.created_at) + _queued_flag(status, row)
        for row in status.queued
    )
    if not status.queued:
        lines.append("  empty")
    if status.lane_limits:
        lines.extend(("", f"Lanes ({len(status.lane_limits)})"))
        lines.extend(
            f"  {recipient}: {label}" for recipient, label in sorted(status.lane_limits.items())
        )
    if status.qa_runs:
        lines.extend(("", f"QA runs ({len(status.qa_runs)})"))
        lines.extend(
            f"  {run.repo}#{run.ticket_id} {run.runner} {run.scope} lanes={run.lanes} "
            f"{_age(status.observed_at, run.started_at)}"
            + (" arm=shootout" if run.arm == "shootout" else "")
            for run in status.qa_runs
        )

    lines.extend(("", f"Devices ({len(status.devices)})"))
    for device in status.devices:
        lines.append(_device_line(device))
        lines.extend(
            "  "
            + _running_line(status, row)
            + (" no-placement" if row.id in status.unplaced else "")
            for row in status.device_jobs.get(device.device, ())
        )
    if not status.devices:
        lines.append("  none")

    if status.wakes:
        lines.extend(("", f"Grok wakes ({len(status.wakes)})"))
        lines.extend(_running_line(status, row) for row in status.wakes)

    lines.extend(("", f"Paused ({len(status.paused)})"))
    for row in status.paused:
        action = f" paused={row.paused_action}" if row.paused_action else ""
        state = row.state
        if row.waiting_on:
            state = f"{state} waiting on {row.waiting_on}"
        if row.stuck:
            reason = f" ({row.stuck_reason})" if row.stuck_reason else ""
            state = f"stuck{reason}"
        lines.append(
            f"  {_label(row)} {state}{_retried(row, status.observed_at)} [{row.tracker}]{action}"
        )
    if not status.paused:
        lines.append("  empty")
    if status.merge_queue:
        lines.extend(("", f"Merge queue ({len(status.merge_queue)})"))
        sizes: dict[str, int] = {}
        for row in status.merge_queue:
            sizes[row.repo.casefold()] = sizes.get(row.repo.casefold(), 0) + 1
        positions: dict[str, int] = {}
        for row in status.merge_queue:
            key = row.repo.casefold()
            positions[key] = positions.get(key, 0) + 1
            waiting = f" waiting on {row.waiting_on}" if row.waiting_on else ""
            lines.append(
                f"  {row.repo}#{row.ticket_id} {row.state}{waiting}{_retried(row, status.observed_at)} "
                f"{positions[key]} of {sizes[key]} [{row.tracker}]"
            )
    for reason, heading in ATTENTION_GROUPS.items():
        grouped = [flag for flag in status.attention if flag.reason == reason]
        if grouped:
            lines.extend(("", f"{heading} ({len(grouped)})"))
            lines.extend(f"  {_label(flag)} {flag.detail or ''}".rstrip() for flag in grouped)
    flags = [flag for flag in status.attention if flag.reason not in ATTENTION_GROUPS]
    if flags:
        lines.extend(("", f"Needs attention ({len(flags)})"))
        for flag in flags:
            detail = f": {flag.detail}" if flag.detail else ""
            lines.append(f"  {_label(flag)} {flag.reason}{detail}")
    if status.feeder is not None:
        feeder = status.feeder
        lines.extend(
            (
                "",
                f"Feeder — eligible {feeder.eligible}, fed {feeder.fed}, "
                f"waiting for capacity {feeder.waiting_capacity}, "
                f"waiting on blockers or files {feeder.waiting_blocked}",
            )
        )
        for item in feeder.items:
            label = {
                "waiting-capacity": "waiting for capacity",
                "waiting-blocked": item.reason or "waiting on a blocker",
                "done": "fed, job queued",
                "closed": "PR closed, not fed",
                "split-parent": "split into parts, not fed",
                "abandoned": "abandoned, not fed",
            }.get(item.state, item.state)
            where = f" -> PR #{item.pr}" if item.pr else ""
            tier = "" if item.tier is None else f"tier {item.tier} "
            if item.tier is not None and item.own_tier != item.tier:
                tier = f"tier {item.tier} (own {'none' if item.own_tier is None else item.own_tier}) "
            lines.append(f"  {item.repo}#{item.issue} {tier}{label}{where}")
    if status.webhook is not None:
        lines.extend(("", "Linear webhook"))
        lines.append(_webhook_line(status.webhook, status.observed_at))
        warning = status.webhook.warning(status.observed_at)
        if warning is not None:
            lines.append(f"  warning: {warning}")
        note = status.webhook.quiet_note(status.observed_at)
        if note is not None:
            lines.append(f"  note: {note}")
    if status.health is not None:
        lines.append("")
        lines.extend(component_health.render_lines(status.health, status.observed_at))
    return "\n".join(lines) + "\n"


def _retried(row: TrackerRow | JobRow, observed_at: float) -> str:
    retried = row.retried
    if retried is None:
        return ""
    return (
        f" retried {retried.count}x ({retried.stuck_reason or 'stuck'} -> "
        f"{retried.action or 'no job'}, {_age(observed_at, retried.recorded_at)} ago)"
    )


def _queued_flag(status: Status, row: JobRow) -> str:
    limited = status.lane_limits.get(row.recipient)
    return f" [{limited}]" if limited is not None else _no_waiter(status, row)


def _no_waiter(status: Status, row: JobRow) -> str:
    flag = status.health.no_waiter_for(row.recipient) if status.health else None
    return f" [no waiter for {flag.harness}]" if flag is not None else ""


def _webhook_line(health: WebhookHealth, observed_at: float) -> str:
    if health.last_received_at is not None:
        event = f" ({health.last_event})" if health.last_event else ""
        received = f"{_age(observed_at, health.last_received_at)} ago{event}"
    elif health.started_at is not None:
        received = f"never (listener started {_age(observed_at, health.started_at)} ago)"
    else:
        received = "never (listener has not started)"
    return f"  last received {received}, dirty queue {health.dirty}"


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    clock: Callable[[], float] = time.time,
) -> int:
    parser = argparse.ArgumentParser(prog="orch status")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--machines", type=Path, default=config_home.machines_yml(root=ROOT))
    parser.add_argument("--orch", type=Path)
    args = parser.parse_args(argv)
    path = args.db
    if path is None:
        value = os.environ.get("ORCH_DB")
        if not value:
            parser.error("pass --db or set ORCH_DB to the dispatcher database")
        path = Path(value)
    machines, findings = load_machines_yml(args.machines)
    if machines is None:
        errors = [item for item in findings if item.severity == "error"]
        detail = errors[0].message if errors else "invalid machines.yml"
        print(f"orch status: {args.machines}: {detail}", file=sys.stderr)
        return 1
    # job_states.stale_minutes: an explicit --orch must be valid; the
    # checkout's orch.yml is optional, and if it cannot be read the default
    # threshold is used with a warning, so status keeps working.
    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    job_states = JobStateConfig()
    orch = None
    if args.orch is not None or orch_path.is_file():
        orch, orch_findings = load_orch_yml(orch_path, allow_placeholders=True)
        if orch is not None:
            job_states = orch.job_states
        else:
            errors = [item for item in orch_findings if item.severity == "error"]
            detail = errors[0].message if errors else "invalid orch.yml"
            if args.orch is not None:
                print(f"orch status: {orch_path}: {detail}", file=sys.stderr)
                return 1
            print(
                f"orch status: warning: {orch_path}: {detail}; "
                "using the default job_states",
                file=sys.stderr,
            )
    reader = SQLiteStatusReader(
        path, serving={harness: machines.serving(harness) for harness in HARNESSES}
    )
    try:
        report = render(
            build_status(
                reader,
                reader,
                devices=device_rows(machines, reader.slot_counts()),
                placements=reader.placements(),
                clock=clock,
                webhook=reader.webhook_health(),
                slots=reader.slots(),
                job_states=job_states,
                alive=pid_alive,
                feeder=reader.feeder(),
                attention=(*reader.attention(), *reader.fed_untracked(clock())),
                qa_runs=reader.qa_runs(),
                lane_limits=reader.lane_limits,
                host=orch_host(machines),
                accounts={
                    job_id: placed_account(machines, placement) or default_account(placement.harness)
                    for job_id, placement in reader.slots().items()
                },
                health=lambda now, queued: component_health.load_report(
                    path, now, queued=queued, machines=machines, orch=orch,
                    uptime=component_health.read_uptime(clock),
                ),
            )
        )
    except (sqlite3.Error, StatusError) as exc:
        print(f"orch status: {exc}", file=sys.stderr)
        return 1
    print(report, end="", file=stdout or sys.stdout)
    return 0


def _job_line(row: JobRow, observed_at: float, since: float) -> str:
    return (
        f"  {_label(row)} {row.action} -> {row.recipient} "
        f"{row.job_state or row.state} {_age(observed_at, since)}"
        f"{_retried(row, observed_at)}"
    )


def _running_line(status: Status, row: JobRow) -> str:
    since = status.started.get(row.id, row.created_at)
    beat = _age(status.observed_at, row.last_activity_at)
    account = status.accounts.get(row.id)
    suffix = "" if account is None else f" account {account}"
    return f"{_job_line(row, status.observed_at, since)} (beat {beat} ago){suffix}"


def _label(row: TrackerRow | JobRow | AttentionRow) -> str:
    return label(row.repo, row.ticket_id, row.source, row.pr_number)


def _device_line(row: DeviceRow) -> str:
    if row.harnesses is None:
        harnesses = "?"
    else:
        harnesses = ",".join(row.harnesses) or "none"
    slot_max = "?" if row.slot_max is None else str(row.slot_max)
    flags = []
    if not row.listed:
        flags.append("not-in-machines.yml")
    if not row.enabled:
        flags.append("disabled")
    if row.drain:
        flags.append("draining")
    if row.placeholder:
        flags.append("placeholder")
    suffix = "".join(f" {flag}" for flag in flags)
    return f"  {row.device} [{harnesses}] {row.used}/{slot_max} slots{suffix}"


def _age(observed_at: float, since: float) -> str:
    seconds = max(0, int(observed_at - since))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"
