"""Subscription usage readings per bot account (issue #151).

Sources, chosen by Max (PR #234, 2026-11-14):

* Claude: the reply to Claude Code's SDK control request `get_usage`,
  which `orch job run` sends once at each job's start (lib/usage_probe.py)
  with no model turn. `parse_get_usage` keeps `rate_limits.five_hour` and
  `rate_limits.seven_day`: `utilization` (0-100) and `resets_at`. While
  the login cannot report limits (`rate_limits_available` false) there is
  no reading. Each `rate_limit_event` in the job's own stream-json output
  (lib/telemetry.py) is read too: `parse_rate_limit_event` keeps
  `rate_limit_info.unifiedWindows.{five_hour,seven_day}`, with
  `utilization` as a fraction (0-1) and `resetsAt`. A window that event
  leaves out or reports invalid gives nothing, so it never clears a reading.
* Codex: the `rate_limits` of the last `token_count` event in that job's
  own session rollout (lib/codex_rollout.py). `parse_codex` maps each of
  `primary` and `secondary` to a window by `window_minutes` (300, 10080),
  never by position, and keeps `used_percent` and the reset time. The
  usage refresh pass (lib/usage_refresh.py) reads Codex live instead, from
  `codex app-server`'s `account/rateLimits/read` with no model turn
  (lib/codex_app_server.py): `parse_codex_live` maps its windows by
  `windowDurationMins` through the same rule, observed now. When that read
  gives no number, the pass falls back to the newest rollout. The reads at
  a job's start and end stay on the rollout.
* Gemini: the reply to `agy -p /usage --output-format json`, which `orch
  job run` runs once at a gemini job's start (lib/usage_probe.py) with no
  model turn. `parse_agy_usage` keeps only the `Gemini Models` group: its
  `5h` and `weekly` buckets are `five_hour` and `seven_day`, `used` is
  `1 - remaining_fraction`, and `reset_time` is kept only within
  RESET_HORIZON_SECONDS of now (the unused third-party pool reports
  `1970-01-01T00:00:00Z`).
* Cursor: the one line lib/cursor_usage.py prints. `parse_cursor_usage`
  keeps its weekly `used` and `resetsAt` as `seven_day`, observed now,
  named `live` when the CLI answered (`via` cli) and `cursor dashboard
  (unofficial)` when the dashboard endpoint did.

Only the window, the used fraction and the reset time are kept, as numbers.
A missing or invalid used value stays None, never 0. A source that answers
without a window (a null or missing window, a login without limits, a
`token_count` with no `rate_limits`, or a reset time not within
RESET_HORIZON_SECONDS of now) gives that window an explicit no-reading
(`used` and `resets_at` None), which replaces that device's older numbers.
Across the account's devices it never hides another device's fresh number
unless it is a newer Codex omission, and a number wins a tie
(`account_reading`). Its pair reads `no reading` with why, or names the
window beside the pair's numbers. A Codex
reading is observed at its event's own time, so rereading the same event
never makes it fresher. A window the account's readings, on any of its
devices, leave out of its newest NOT_ON_PLAN_READINGS distinct source
observations, ordered by source time (fresh readings that report other
limits: a window the event leaves out), is `not on plan`: the plan has no
such limit. Only harnesses in PLAN_INFERRED (Codex) are read this way. A
Codex event read again is the same observation, and any reading that
reports the window ends the streak.
`Session._write` (lib/telemetry.py) stores them in the same transaction as
the job's telemetry row, on the existing heartbeat flush. A reading is keyed
by account, device and window in `usage_account_readings`, so two accounts
signed in on one device keep their own, and replaces one only when it
was written later (`updated_at`). Each row names the source that read
its numbers (`source`) with the `observed_at` it was written with
(`source_observed_at`). Older code replaces the numbers and leaves both
as they were, so a row whose source is NULL or stamped with another
`observed_at` is the harness's SOURCES name. `usage_readings`, keyed by harness, bot (the login's
OS user) and device, is the table older binaries read and write: only the
device's own login account's readings go there too. `stored` reads both
tables; a `usage_readings` row wins only when written later. Its
`account` is the subscription the placed device's login uses, and readers
and the not-on-plan streak key on it; a NULL account, written by older
code, is `<harness>-default`.

`store` also keeps a bounded history (#8188). Each newer numeric reading is a
`usage_samples` row, and its rise over the account's last sample is split
between the `usage_jobs` runs that overlap the two, by overlapping seconds,
into `usage_job_windows.cost`. A rise across a window reset or a drop in usage
is discarded and marks those runs `crossed_reset`. The sample's `shares` keeps
what each run was charged, so a claim that never started gives exactly its own
shares back to the runs it split them with (`discard_job`).
Retention runs on every claim and every `store`. It keeps each account window's
newest sample at any age, so a replayed reading is never charged twice.
`estimate` takes nearest-rank p75 and p90 costs and p75 duration per window
over ended, non-reset runs, walking `(account, harness, action, project)`, `(account, harness,
action)`, `(harness, action)` and `(harness)` until a bucket has at least
`MIN_BUCKET_SAMPLES` samples, else `DEFAULT_COST` and `DEFAULT_SECONDS` (#8189).
`live_runs` reports each open, active run's expected duration and remaining
cost per window. `live_commitments` sums those costs by account and window.

Nothing here opens a file or runs a process: readings come from parsed
CLI output and orch.db rows only. The one exception is `migrate`, which has
lib/state_backup.py copy the database before any write.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NamedTuple

from lib import epoch, lane_limit_tables, state_backup
from lib.machines_yml import default_account

if TYPE_CHECKING:
    from pathlib import Path

TABLE = "usage_readings"
WINDOWS = ("five_hour", "seven_day")
SOURCES = {
    "claude": "get_usage",
    "codex": "rollout",
    "gemini": "agy /usage",
    "cursor": "usage record",
    "external": "external",
}
LIVE = "live"
CURSOR_UNOFFICIAL = "cursor dashboard (unofficial)"
CURSOR_VIA = {"cli": LIVE, "unofficial": CURSOR_UNOFFICIAL}
SOURCE_NAMES = frozenset({*SOURCES.values(), LIVE, CURSOR_UNOFFICIAL})
# A harness no probe reads, mapped to the reason its accounts are `not
# tracked`.
NOT_TRACKED: Mapping[str, str] = MappingProxyType({})
RECORDABLE: frozenset[str] = frozenset({"cursor"})
CODEX_WINDOW_MINUTES = {300: "five_hour", 10080: "seven_day"}
AGY_GROUP = "Gemini Models"
AGY_WINDOWS = {"5h": "five_hour", "weekly": "seven_day"}
AGY_BUCKET_IDS = {"gemini-5h": "five_hour", "gemini-weekly": "seven_day"}
GET_USAGE_ID = "orch-usage"
RESET_HORIZON_SECONDS = 30 * 24 * 3600
CLOCK_SKEW_SECONDS = 300
STALE_SECONDS = 24 * 3600
DAY_SECONDS = 24 * 3600
MIN_HORIZON_SECONDS = 3600
WINDOW_SECONDS = {window: minutes * 60 for minutes, window in CODEX_WINDOW_MINUTES.items()}
NOT_ON_PLAN_READINGS = 3
PLAN_INFERRED = frozenset({"codex"})
MAX_REPLY_BYTES = 256 * 1024

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    harness TEXT NOT NULL,
    bot TEXT NOT NULL,
    device TEXT NOT NULL,
    window TEXT NOT NULL,
    used REAL,
    resets_at INTEGER,
    observed_at REAL NOT NULL,
    job_id TEXT NOT NULL,
    absent INTEGER NOT NULL DEFAULT 0,
    source_at REAL,
    account TEXT,
    source TEXT,
    source_observed_at REAL,
    PRIMARY KEY (harness, bot, device, window)
)
"""

DEFAULT_ACCOUNT_SQL = "harness || '-default'"
ACCOUNT_SQL = f"COALESCE(account, {DEFAULT_ACCOUNT_SQL})"
EXTERNAL = "external"
EXTERNAL_DEVICE = "external"
EXTERNAL_JOB = "orch-usage-record"

ACCOUNT_READINGS = "usage_account_readings"
ACCOUNT_READINGS_DDL = f"""
CREATE TABLE IF NOT EXISTS {ACCOUNT_READINGS} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    window TEXT NOT NULL,
    harness TEXT NOT NULL,
    bot TEXT NOT NULL,
    used REAL,
    resets_at INTEGER,
    observed_at REAL NOT NULL,
    job_id TEXT NOT NULL,
    absent INTEGER NOT NULL DEFAULT 0,
    source_at REAL,
    source TEXT,
    source_observed_at REAL,
    PRIMARY KEY (account, device, window)
)
"""

ADDED_COLUMNS = {
    "absent": "INTEGER NOT NULL DEFAULT 0",
    "source_at": "REAL",
    "source": "TEXT",
    "source_observed_at": "REAL",
}
BACKUP_LABEL = "usage-accounts"

OBSERVATIONS = "usage_observations"
OBSERVATIONS_DDL = f"""
CREATE TABLE IF NOT EXISTS {OBSERVATIONS} (
    harness TEXT NOT NULL,
    bot TEXT NOT NULL,
    window TEXT NOT NULL,
    source_at REAL NOT NULL,
    absent INTEGER NOT NULL,
    PRIMARY KEY (harness, bot, window, source_at)
)
"""

ACCOUNT_OBSERVATIONS = "usage_account_observations"
ACCOUNT_OBSERVATIONS_DDL = f"""
CREATE TABLE IF NOT EXISTS {ACCOUNT_OBSERVATIONS} (
    account TEXT NOT NULL,
    window TEXT NOT NULL,
    source_at REAL NOT NULL,
    absent INTEGER NOT NULL,
    PRIMARY KEY (account, window, source_at)
)
"""

SAMPLES_TABLE = "usage_samples"
JOBS_TABLE = "usage_jobs"
JOB_WINDOWS_TABLE = "usage_job_windows"
SAMPLES_RETENTION_SECONDS = 14 * DAY_SECONDS
JOBS_RETENTION_SECONDS = 30 * DAY_SECONDS
DEFAULT_COST = 0.02
DEFAULT_SECONDS = 3600.0
MIN_BUCKET_SAMPLES = 5
_ESTIMATE_BUCKETS = (
    ("account,harness,action,project", "j.account = ? AND j.harness = ? AND j.action = ? AND j.project = ?"),
    ("account,harness,action", "j.account = ? AND j.harness = ? AND j.action = ?"),
    ("harness,action", "j.harness = ? AND j.action = ?"),
    ("harness", "j.harness = ?"),
)
_HISTORY_DDL = (
    f"""
    CREATE TABLE IF NOT EXISTS {SAMPLES_TABLE} (
        account TEXT NOT NULL,
        window TEXT NOT NULL,
        used REAL NOT NULL,
        resets_at INTEGER,
        observed_at REAL NOT NULL,
        shares TEXT NOT NULL DEFAULT '{{}}',
        PRIMARY KEY (account, window, observed_at)
    )
    """,
    f"CREATE INDEX IF NOT EXISTS usage_samples_observed ON {SAMPLES_TABLE} (observed_at)",
    f"""
    CREATE TABLE IF NOT EXISTS {JOBS_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('device', 'qa')),
        account TEXT NOT NULL,
        harness TEXT NOT NULL,
        action TEXT NOT NULL,
        project TEXT NOT NULL,
        started_at REAL NOT NULL,
        ended_at REAL,
        estimate TEXT NOT NULL DEFAULT '{{}}',
        expected_seconds REAL NOT NULL DEFAULT 0.0
    )
    """,
    f"CREATE INDEX IF NOT EXISTS usage_jobs_account_ended ON {JOBS_TABLE} (account, ended_at)",
    f"CREATE INDEX IF NOT EXISTS usage_jobs_job_ended ON {JOBS_TABLE} (job_id, ended_at)",
    f"""
    CREATE TABLE IF NOT EXISTS {JOB_WINDOWS_TABLE} (
        usage_job_id INTEGER NOT NULL,
        window TEXT NOT NULL,
        start_used REAL,
        end_used REAL,
        cost REAL NOT NULL DEFAULT 0.0,
        crossed_reset INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (usage_job_id, window)
    )
    """,
)
_LIVE_JOBS = {
    "device": ("device_slots", "SELECT job_id FROM device_slots"),
    "qa": ("qa_lanes", "SELECT lane_id FROM qa_lanes WHERE state IN ('launching', 'running')"),
}
_ADD_JOB_WINDOW = f"""
INSERT INTO {JOB_WINDOWS_TABLE} (usage_job_id, window, start_used, end_used, cost, crossed_reset)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (usage_job_id, window) DO UPDATE SET
    end_used = excluded.end_used,
    cost = {JOB_WINDOWS_TABLE}.cost + excluded.cost,
    crossed_reset = MAX({JOB_WINDOWS_TABLE}.crossed_reset, excluded.crossed_reset)
"""

_UPSERT = f"""
INSERT INTO {TABLE}
    (harness, bot, device, window, used, resets_at, observed_at, job_id, absent, source_at, source, source_observed_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (harness, bot, device, window) DO UPDATE SET
    used = excluded.used,
    resets_at = excluded.resets_at,
    observed_at = excluded.observed_at,
    job_id = excluded.job_id,
    absent = excluded.absent,
    source_at = excluded.source_at,
    source = excluded.source,
    source_observed_at = excluded.source_observed_at
WHERE COALESCE(excluded.source_at, excluded.observed_at) > COALESCE({TABLE}.source_at, {TABLE}.observed_at)
"""

_ACCOUNT_UPSERT = f"""
INSERT INTO {TABLE}
    (harness, bot, device, window, used, resets_at, observed_at, job_id, absent, source_at, source, source_observed_at,
    account)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (harness, bot, device, window) DO UPDATE SET
    used = excluded.used,
    resets_at = excluded.resets_at,
    observed_at = excluded.observed_at,
    job_id = excluded.job_id,
    absent = excluded.absent,
    source_at = excluded.source_at,
    source = excluded.source,
    source_observed_at = excluded.source_observed_at,
    account = excluded.account
WHERE COALESCE(excluded.source_at, excluded.observed_at) > COALESCE({TABLE}.source_at, {TABLE}.observed_at)
"""


def updated_at(row: str = "") -> str:
    """A historical writer's upsert advances observed_at but leaves source_at as it was."""
    prefix = f"{row}." if row else ""
    return f"MAX({prefix}observed_at, COALESCE({prefix}source_at, {prefix}observed_at))"


_READINGS_COLUMNS = (
    "account, device, window, harness, bot, used, resets_at, observed_at, job_id, absent, source_at, source,"
    " source_observed_at"
)
_READINGS_CONFLICT = f"""
ON CONFLICT (account, device, window) DO UPDATE SET
    harness = excluded.harness,
    bot = excluded.bot,
    used = excluded.used,
    resets_at = excluded.resets_at,
    observed_at = excluded.observed_at,
    job_id = excluded.job_id,
    absent = excluded.absent,
    source_at = excluded.source_at,
    source = excluded.source,
    source_observed_at = excluded.source_observed_at
WHERE {updated_at("excluded")} > {updated_at(ACCOUNT_READINGS)}
"""
ACCOUNT_READINGS_UPSERT = f"""
INSERT INTO {ACCOUNT_READINGS} ({_READINGS_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
{_READINGS_CONFLICT}
"""
_SEED_READINGS = f"""
INSERT INTO {ACCOUNT_READINGS} ({_READINGS_COLUMNS})
SELECT {_READINGS_COLUMNS} FROM {TABLE} WHERE true
{_READINGS_CONFLICT}
"""
_MARK_READINGS = f"UPDATE {ACCOUNT_READINGS} SET absent = MAX(?, 1) WHERE account = ? AND window = ? AND absent > 0"


@dataclass(frozen=True)
class _Keyed:
    adopt: str
    retained: str
    observe: str
    newest: str
    prune: str
    mark: str


def _keyed(observations: str, key: str, row_key: str) -> _Keyed:
    marks = ", ".join("?" for _ in key.split(","))
    match = f"({row_key}) = ({marks}) AND window = ?"
    conflict = f"ON CONFLICT ({key}, window, source_at) DO UPDATE SET absent = MIN({observations}.absent, excluded.absent)"
    return _Keyed(
        adopt=f"UPDATE {TABLE} SET source_at = observed_at, absent = 0 WHERE {match} AND observed_at > source_at",
        retained=f"""
            INSERT INTO {observations} ({key}, window, source_at, absent)
            SELECT {row_key}, window, COALESCE(source_at, observed_at), absent > 0 FROM {TABLE}
            WHERE {match}
            {conflict}
        """,
        observe=f"INSERT INTO {observations} ({key}, window, source_at, absent) VALUES ({marks}, ?, ?, ?) {conflict}",
        newest=f"""
            SELECT source_at, absent FROM {observations} WHERE ({key}) = ({marks}) AND window = ?
            ORDER BY source_at DESC LIMIT {NOT_ON_PLAN_READINGS}
        """,
        prune=f"DELETE FROM {observations} WHERE ({key}) = ({marks}) AND window = ? AND source_at < ?",
        mark=f"UPDATE {TABLE} SET absent = MAX(?, 1) WHERE {match} AND absent > 0",
    )


_BY_HARNESS = _keyed(OBSERVATIONS, "harness, bot", "harness, bot")
_BY_ACCOUNT = _keyed(ACCOUNT_OBSERVATIONS, "account", ACCOUNT_SQL)


@dataclass(frozen=True)
class Reading:
    window: str
    used: float | None
    resets_at: int | None
    observed_at: float
    absent: int = 0
    source_at: float | None = None


class CursorReply(NamedTuple):
    readings: list[Reading]
    source: str | None
    why: str | None


class Cost(NamedTuple):
    value: float
    samples: int
    bucket: str
    p90: float = DEFAULT_COST
    seconds_p75: float = DEFAULT_SECONDS


@dataclass(frozen=True)
class LiveRun:
    job_id: str
    kind: Literal["device", "qa"]
    account: str
    started_at: float
    expected_seconds: float
    remaining: Mapping[str, float]


def missing(window: str, observed_at: float, absent: int = 0, source_at: float | None = None) -> Reading:
    return Reading(window, None, None, observed_at, absent, source_at)


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(DDL)
    connection.execute(OBSERVATIONS_DDL)
    added = [(TABLE, ADDED_COLUMNS)]
    if ACCOUNT_READINGS in tables(connection):
        added.append((ACCOUNT_READINGS, {name: ADDED_COLUMNS[name] for name in ("source", "source_observed_at")}))
    for table, wanted in added:
        columns = _columns(connection, table)
        for name, kind in wanted.items():
            if name in columns:
                continue
            try:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc):
                    raise


def ensure_history_tables(connection: sqlite3.Connection) -> None:
    for statement in _HISTORY_DDL:
        connection.execute(statement)


def record_job_start(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    kind: Literal["device", "qa"],
    account: str,
    harness: str,
    action: str,
    project: str,
    started_at: float,
    estimate: Mapping[str, float] | None = None,
    expected_seconds: float = DEFAULT_SECONDS,
) -> None:
    ensure_history_tables(connection)
    _prune_history(connection, started_at)
    record_job_end(connection, job_id, started_at)
    connection.execute(
        f"""
        INSERT INTO {JOBS_TABLE}
            (job_id, kind, account, harness, action, project, started_at, estimate, expected_seconds)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id, kind, account, harness, action, project.lower(), started_at,
            json.dumps(dict(estimate or {})), expected_seconds,
        ),
    )


def estimate(
    connection: sqlite3.Connection,
    *,
    account: str,
    harness: str,
    action: str,
    project: str,
    window: str,
    now: float | None = None,
) -> Cost:
    """Nearest-rank cost (p75 and p90) and positive duration (p75) from ended, non-reset runs.

    When `now` is given, only runs inside `JOBS_RETENTION_SECONDS` count,
    matching `_prune_history`.
    """
    present = tables(connection)
    if JOBS_TABLE not in present or JOB_WINDOWS_TABLE not in present:
        return Cost(DEFAULT_COST, 0, "default")
    normalized_project = project.lower()
    cutoff_sql = " AND j.ended_at >= ?" if now is not None else ""
    cutoff_params = (now - JOBS_RETENTION_SECONDS,) if now is not None else ()
    params_by_bucket = (
        (account, harness, action, normalized_project),
        (account, harness, action),
        (harness, action),
        (harness,),
    )
    for (bucket, where), params in zip(_ESTIMATE_BUCKETS, params_by_bucket, strict=True):
        samples = connection.execute(
            f"""
            SELECT w.cost, MAX(0, j.ended_at - j.started_at)
            FROM {JOBS_TABLE} AS j
            JOIN {JOB_WINDOWS_TABLE} AS w ON w.usage_job_id = j.id
            WHERE j.ended_at IS NOT NULL{cutoff_sql} AND w.window = ? AND w.crossed_reset = 0 AND {where}
            ORDER BY w.cost
            """,
            (*cutoff_params, window, *params),
        ).fetchall()
        n = len(samples)
        if n >= MIN_BUCKET_SAMPLES:
            durations = sorted(seconds for _, seconds in samples if seconds > 0)
            return Cost(
                value=samples[math.ceil(0.75 * n) - 1][0],
                samples=n,
                bucket=bucket,
                p90=samples[math.ceil(0.90 * n) - 1][0],
                seconds_p75=durations[math.ceil(0.75 * len(durations)) - 1] if durations else DEFAULT_SECONDS,
            )
    return Cost(DEFAULT_COST, 0, "default")


def expected_seconds(costs: Mapping[str, Cost]) -> float:
    return max((cost.seconds_p75 for cost in costs.values() if cost.bucket != "default"), default=DEFAULT_SECONDS)


def _parse_estimate(raw: object) -> dict[str, float]:
    if not isinstance(raw, str):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    found: dict[str, float] = {}
    for window in WINDOWS:
        value = _number(data.get(window))
        if value is not None and value >= 0:
            found[window] = value
    return found


def live_runs(connection: sqlite3.Connection) -> dict[str, tuple[LiveRun, ...]]:
    present = tables(connection)
    if JOBS_TABLE not in present:
        return {}
    live_clauses = [
        f"(j.kind = '{kind}' AND j.job_id IN ({live}))"
        for kind, (table, live) in _LIVE_JOBS.items()
        if table in present
    ]
    if not live_clauses:
        return {}
    runs = connection.execute(
        f"""
        SELECT j.id, j.job_id, j.kind, j.account, j.started_at, j.expected_seconds, j.estimate
        FROM {JOBS_TABLE} AS j
        WHERE j.ended_at IS NULL AND ({" OR ".join(live_clauses)})
        """
    ).fetchall()
    if not runs:
        return {}
    attributed: dict[tuple[int, str], float] = {}
    if JOB_WINDOWS_TABLE in present:
        ids = [int(row[0]) for row in runs]
        marks = ", ".join("?" for _ in ids)
        for run_id, window, cost in connection.execute(
            f"SELECT usage_job_id, window, cost FROM {JOB_WINDOWS_TABLE} WHERE usage_job_id IN ({marks})",
            ids,
        ):
            attributed[(int(run_id), str(window))] = float(cost)
    by_account: dict[str, list[LiveRun]] = {}
    for run_id, job_id, kind, account, started_at, seconds, raw_estimate in runs:
        est = _parse_estimate(raw_estimate)
        remaining = {
            window: max(0.0, est.get(window, DEFAULT_COST) - attributed.get((run_id, window), 0.0))
            for window in WINDOWS
        }
        by_account.setdefault(account, []).append(
            LiveRun(job_id, kind, account, started_at, seconds if seconds > 0 else DEFAULT_SECONDS, remaining)
        )
    return {account: tuple(active) for account, active in by_account.items()}


def commitments(runs: Mapping[str, Sequence[LiveRun]]) -> dict[str, dict[str, float]]:
    return {
        account: {window: sum(run.remaining[window] for run in active) for window in WINDOWS}
        for account, active in runs.items()
    }


def live_commitments(connection: sqlite3.Connection) -> dict[str, dict[str, float]]:
    return commitments(live_runs(connection))


def record_job_end(connection: sqlite3.Connection, job_id: str, ended_at: float) -> None:
    if JOBS_TABLE in tables(connection):
        connection.execute(
            f"UPDATE {JOBS_TABLE} SET ended_at = MAX(started_at, ?) WHERE job_id = ? AND ended_at IS NULL",
            (ended_at, job_id),
        )


def discard_job(connection: sqlite3.Connection, job_id: str) -> None:
    """Forget job_id's open run, giving each share it was charged to the runs
    charged for the same rise, in proportion; its ended runs stay."""
    if JOBS_TABLE not in tables(connection):
        return
    for run, account, started_at in connection.execute(
        f"SELECT id, account, started_at FROM {JOBS_TABLE} WHERE job_id = ? AND ended_at IS NULL", (job_id,)
    ).fetchall():
        for window in WINDOWS:
            for sample_at, charged in connection.execute(
                f"SELECT observed_at, shares FROM {SAMPLES_TABLE} WHERE account = ? AND window = ? AND observed_at > ?",
                (account, window, started_at),
            ).fetchall():
                shares = json.loads(charged)
                freed = shares.pop(str(run), None)
                if freed is None:
                    continue
                total = sum(shares.values())
                extra = {other: freed * cost / total for other, cost in shares.items()}
                kept = json.dumps({other: cost + extra[other] for other, cost in shares.items()})
                connection.executemany(
                    f"UPDATE {JOB_WINDOWS_TABLE} SET cost = cost + ? WHERE usage_job_id = ? AND window = ?",
                    [(cost, int(other), window) for other, cost in extra.items()],
                )
                connection.execute(
                    f"UPDATE {SAMPLES_TABLE} SET shares = ? WHERE account = ? AND window = ? AND observed_at = ?",
                    (kept, account, window, sample_at),
                )
    _delete_jobs(connection, "job_id = ? AND ended_at IS NULL", job_id)


def _delete_jobs(connection: sqlite3.Connection, where: str, value: str | float) -> None:
    connection.execute(
        f"DELETE FROM {JOB_WINDOWS_TABLE} WHERE usage_job_id IN (SELECT id FROM {JOBS_TABLE} WHERE {where})", (value,)
    )
    connection.execute(f"DELETE FROM {JOBS_TABLE} WHERE {where}", (value,))


def _prune_history(connection: sqlite3.Connection, now: float) -> None:
    connection.execute(
        f"""
        DELETE FROM {SAMPLES_TABLE} AS old WHERE observed_at < ? AND EXISTS (
            SELECT 1 FROM {SAMPLES_TABLE} AS newer
            WHERE newer.account = old.account AND newer.window = old.window AND newer.observed_at > old.observed_at
        )
        """,
        (now - SAMPLES_RETENTION_SECONDS,),
    )
    _delete_jobs(connection, "ended_at < ?", now - JOBS_RETENTION_SECONDS)


def sweep_ended_jobs(connection: sqlite3.Connection, now: float, account: str | None = None) -> None:
    """End open runs (account's only, when given) whose slot or lane was freed
    without record_job_end."""
    present = tables(connection)
    if JOBS_TABLE not in present:
        return
    for kind, (table, live) in _LIVE_JOBS.items():
        if table in present:
            connection.execute(
                f"""
                UPDATE {JOBS_TABLE} SET ended_at = MAX(started_at, ?)
                WHERE ended_at IS NULL AND kind = ? AND account = COALESCE(?, account) AND job_id NOT IN ({live})
                """,
                (now, kind, account),
            )


def _columns(connection: sqlite3.Connection, table: str = TABLE) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def tables(connection: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _migrated(connection: sqlite3.Connection) -> bool:
    successors = {ACCOUNT_READINGS, ACCOUNT_OBSERVATIONS, lane_limit_tables.ACCOUNT_EVIDENCE_TABLE, lane_limit_tables.ACCOUNT_TABLE}
    return (
        "account" in _columns(connection)
        and successors <= tables(connection)
        and connection.execute(f"SELECT 1 FROM {TABLE} WHERE account IS NULL LIMIT 1").fetchone() is None
    )


def migrate(
    db: Path,
    connect: Callable[[], sqlite3.Connection],
    *,
    directory: Path | None = None,
) -> bool:
    """Key db's usage readings on the account; True when it wrote.

    Already migrated (the column, no unnamed row, the four account tables):
    no backup and no write. Otherwise it first takes the BACKUP_LABEL
    labelled backup into directory (default manual/ beside the rolling
    backup); a failed backup raises before any write. Then one transaction
    creates any missing table, adds the column, names every unnamed row
    `<harness>-default`, creates the account tables and seeds them from the
    harness-keyed ones, keeping the newest reading of each account, device
    and window. No table is rebuilt. Rows written meanwhile by older code
    are named by the next run."""
    with closing(connect()) as connection:
        if _migrated(connection):
            return False
    state_backup.labelled_backup(
        db,
        directory or state_backup.default_backup_path().parent / "manual",
        BACKUP_LABEL,
        datetime.now(UTC),
    )
    with closing(connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        with connection:
            ensure_table(connection)
            try:
                connection.execute(f"ALTER TABLE {TABLE} ADD COLUMN account TEXT")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc):
                    raise
            for ddl in (
                ACCOUNT_READINGS_DDL,
                ACCOUNT_OBSERVATIONS_DDL,
                lane_limit_tables.ACCOUNT_EVIDENCE_DDL,
                lane_limit_tables.ACCOUNT_DDL,
            ):
                connection.execute(ddl)
            connection.execute(f"UPDATE {TABLE} SET account = {DEFAULT_ACCOUNT_SQL} WHERE account IS NULL")
            connection.execute(_SEED_READINGS)
            connection.execute(
                f"""
                INSERT OR IGNORE INTO {ACCOUNT_OBSERVATIONS} (account, window, source_at, absent)
                SELECT {DEFAULT_ACCOUNT_SQL}, window, source_at, absent FROM {OBSERVATIONS}
                """
            )
            if lane_limit_tables.EVIDENCE_TABLE in tables(connection):
                connection.execute(
                    f"""
                    INSERT OR IGNORE INTO {lane_limit_tables.ACCOUNT_EVIDENCE_TABLE} (account, window, observed_at, free_at)
                    SELECT {DEFAULT_ACCOUNT_SQL}, window, observed_at, free_at FROM {lane_limit_tables.EVIDENCE_TABLE}
                    """
                )
    return True


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def used_fraction(value: object) -> float | None:
    number = _number(value)
    return number if number is not None and 0 <= number <= 1 else None


def used_percent(value: object) -> float | None:
    number = _number(value)
    return round(number / 100, 6) if number is not None and 0 <= number <= 100 else None


def reset_time(value: object, now: float) -> int | None:
    number = _number(value)
    if number is None or number != int(number) or abs(number - now) > RESET_HORIZON_SECONDS:
        return None
    return int(number)


def iso_time(value: object) -> float | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.timestamp() if moment.tzinfo is not None else None


def parse_get_usage(stdout: bytes, now: float) -> list[Reading]:
    """The 5-hour and 7-day readings in Claude Code's `get_usage` reply.

    A null window or a bad reset gives that window a no-reading, and a
    login without limits (`rate_limits_available` not true) gives both.
    An error reply, or no reply, is no observation at all."""
    for line in stdout[:MAX_REPLY_BYTES].splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "control_response":
            continue
        response = event.get("response")
        if not isinstance(response, dict) or response.get("request_id") != GET_USAGE_ID:
            continue
        reply = response.get("response")
        if response.get("subtype") != "success" or not isinstance(reply, dict):
            return []
        limits = reply.get("rate_limits")
        if reply.get("rate_limits_available") is not True or not isinstance(limits, dict):
            return [missing(window, now, 0, now) for window in WINDOWS]
        found = []
        for window in WINDOWS:
            info = limits.get(window)
            resets = iso_time(info.get("resets_at")) if isinstance(info, dict) else None
            resets_at = reset_time(int(resets), now) if resets is not None else None
            if resets_at is None:
                found.append(missing(window, now, 0, now))
            else:
                found.append(Reading(window, used_percent(info.get("utilization")), resets_at, now, 0, now))
        return found
    return []


def parse_rate_limit_event(event: object, now: float) -> list[Reading]:
    if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
        return []
    info = event.get("rate_limit_info")
    windows = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(windows, dict):
        return []
    found = []
    for window in WINDOWS:
        entry = windows.get(window)
        if not isinstance(entry, dict):
            continue
        used, resets_at = used_fraction(entry.get("utilization")), reset_time(entry.get("resetsAt"), now)
        if used is not None and resets_at is not None:
            found.append(Reading(window, used, resets_at, now))
    return found


def parse_codex(found: object, now: float) -> list[Reading]:
    """The windows in one Codex rollout `token_count` reading.

    `found` is lib/codex_rollout.py's output: `rate_limits` and the event's
    `timestamp`. Every reading is observed at the event's time, never now,
    and an event without a time (or stamped after now plus
    CLOCK_SKEW_SECONDS) gives nothing. A reset is `resets_at` (epoch
    seconds), else the event time plus `resets_in_seconds`. A window the
    event does not report, or reports without a valid reset, is a
    no-reading, counted as absent only when the event reports another
    window; null `rate_limits` makes both windows no-readings."""
    if not isinstance(found, dict):
        return []
    emitted = iso_time(found.get("timestamp"))
    if emitted is None or emitted > now + CLOCK_SKEW_SECONDS:
        return []
    observed = min(emitted, now)

    def resets(info: dict) -> int | None:
        resets_at = reset_time(info.get("resets_at"), now)
        seconds = _number(info.get("resets_in_seconds"))
        if resets_at is None and seconds is not None and seconds >= 0:
            resets_at = reset_time(round(emitted + seconds), now)
        return resets_at

    return _codex_windows(found.get("rate_limits"), "window_minutes", "used_percent", resets, observed, emitted)


def parse_codex_live(found: object, now: float) -> list[Reading]:
    """The windows in one `account/rateLimits/read` answer, observed now.

    `found` is lib/codex_app_server.py's line or the server's own result:
    `rateLimits.primary` and `secondary` with `usedPercent`,
    `windowDurationMins` and `resetsAt`. Windows map as in `parse_codex`.
    No `rateLimits` object (the driver's `why` line) gives nothing."""
    limits = found.get("rateLimits") if isinstance(found, dict) else None
    if not isinstance(limits, dict):
        return []
    return _codex_windows(
        limits, "windowDurationMins", "usedPercent", lambda info: reset_time(info.get("resetsAt"), now), now, now
    )


def _codex_windows(
    limits: object,
    minutes_key: str,
    used_key: str,
    resets: Callable[[dict], int | None],
    observed: float,
    source_at: float,
) -> list[Reading]:
    readings: dict[str, Reading] = {}
    for key in ("primary", "secondary"):
        info = limits.get(key) if isinstance(limits, dict) else None
        if not isinstance(info, dict):
            continue
        minutes = info.get(minutes_key)
        window = CODEX_WINDOW_MINUTES.get(minutes) if type(minutes) is int else None
        if window is None or window in readings:
            continue
        resets_at = resets(info)
        readings[window] = (
            missing(window, observed, 0, source_at)
            if resets_at is None
            else Reading(window, used_percent(info.get(used_key)), resets_at, observed, 0, source_at)
        )
    return [
        readings.get(window) or missing(window, observed, 1 if readings else 0, source_at) for window in WINDOWS
    ]


def parse_agy_usage(payload: object, now: float) -> list[Reading]:
    """The 5-hour and weekly readings in agy's `/usage` reply.

    `payload` is the reply's stdout (bytes, the JSON document after any
    warning lines) or the parsed document. Only the `Gemini Models` group
    is read; each bucket maps to a window by `window`, else by `id`. A
    remaining fraction outside 0-1 leaves `used` None. A bucket whose reset
    time is not an ISO time within RESET_HORIZON_SECONDS of now, and a
    window the group leaves out, is a no-reading. A reply that is not a
    successful `usage` command, or has no `Gemini Models` group, is no
    observation at all."""
    reply = _agy_reply(payload)
    command = reply.get("command") if isinstance(reply, dict) and reply.get("status") == "SUCCESS" else None
    data = command.get("data") if isinstance(command, dict) and command.get("name") == "usage" else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return []
    group = next((g for g in groups if isinstance(g, dict) and g.get("name") == AGY_GROUP), None)
    buckets = group.get("buckets") if group is not None else None
    if not isinstance(buckets, list):
        return []
    readings: dict[str, Reading] = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        key, ident = bucket.get("window"), bucket.get("id")
        window = (AGY_WINDOWS.get(key) if isinstance(key, str) else None) or (
            AGY_BUCKET_IDS.get(ident) if isinstance(ident, str) else None
        )
        if window is None or window in readings:
            continue
        resets = iso_time(bucket.get("reset_time"))
        resets_at = None if resets is None else reset_time(int(resets), now)
        if resets_at is None:
            readings[window] = missing(window, now, 0, now)
            continue
        remaining = used_fraction(bucket.get("remaining_fraction"))
        used = None if remaining is None else round(1.0 - remaining, 6)
        readings[window] = Reading(window, used, resets_at, now, 0, now)
    return [readings.get(window) or missing(window, now, 0, now) for window in WINDOWS]


def parse_cursor_usage(stdout: bytes, now: float) -> CursorReply:
    """lib/cursor_usage.py's last line as one `seven_day` reading and its
    source name, or no reading and why: a WHY word, `no number` or
    `unexpected reply`. No other reply text is kept."""
    from lib import cursor_usage

    lines = [line for line in stdout[:MAX_REPLY_BYTES].splitlines() if line.strip()]
    try:
        reply = json.loads(lines[-1]) if lines else None
    except (ValueError, RecursionError):
        reply = None
    if not isinstance(reply, dict):
        return CursorReply([], None, "unexpected reply")
    weekly, via = reply.get("weekly"), reply.get("via")
    if reply.keys() == {"weekly", "why"} and weekly is None:
        why = reply["why"]
        return CursorReply([], None, why if isinstance(why, str) and why in cursor_usage.WHY else "no number")
    if (
        reply.keys() != {"weekly", "via"}
        or not isinstance(via, str)
        or via not in CURSOR_VIA
        or not isinstance(weekly, dict)
        or not weekly.keys() <= {"used", "resetsAt"}
    ):
        return CursorReply([], None, "unexpected reply")
    used, resets = used_fraction(weekly.get("used")), _number(weekly.get("resetsAt"))
    resets_at = reset_time(int(resets), now) if resets is not None else None
    if used is None or resets_at is None:
        return CursorReply([], None, "no number")
    return CursorReply([Reading("seven_day", used, resets_at, now, 0, now)], CURSOR_VIA[via], None)


def _agy_reply(payload: object) -> object:
    if not isinstance(payload, (bytes, bytearray)):
        return payload
    text = bytes(payload)
    if len(text) > MAX_REPLY_BYTES:
        return None
    start = 0
    while start < len(text):
        if text[start:].lstrip()[:1] == b"{":
            try:
                return json.loads(text[start:])
            except ValueError:
                pass
        newline = text.find(b"\n", start)
        if newline < 0:
            return None
        start = newline + 1
    return None


def store(
    connection: sqlite3.Connection,
    *,
    harness: str,
    bot: str,
    device: str,
    job_id: str,
    readings: list[Reading],
    account: str | None = None,
    own_login: bool = True,
    source: str | None = None,
    now: float | None = None,
) -> None:
    """Store readings for account (None: `<harness>-default`), named by
    source (None: the harness's SOURCES name), at now (None: when the newest
    was observed, which for a cached reading can be long ago). Only an
    own_login account's row goes in TABLE. Before the migration adds the
    account column, the row and its streak keep the harness-and-bot shape
    and a side account's readings are not stored. After it, every account's row goes in ACCOUNT_READINGS once
    `migrate` has created it. This never adds the column or that table."""
    if not readings:
        return
    account = account or default_account(harness)
    source = source or SOURCES.get(harness)
    if not (own_login or "account" in _columns(connection)):
        return
    ensure_table(connection)
    keyed = "account" in _columns(connection)
    by_account = keyed and ACCOUNT_READINGS in tables(connection)
    if keyed:
        connection.execute(ACCOUNT_OBSERVATIONS_DDL)
    statements, key = (_BY_ACCOUNT, (account,)) if keyed else (_BY_HARNESS, (harness, bot))
    for r in readings:
        source_at = r.observed_at if r.source_at is None else r.source_at
        absent = 1 if r.absent else 0
        scope = (*key, r.window)
        connection.execute(statements.adopt, scope)
        connection.execute(statements.retained, scope)
        connection.execute(statements.observe, (*scope, source_at, absent))
        newest = connection.execute(statements.newest, scope).fetchall()
        connection.execute(statements.prune, (*scope, newest[-1][0]))
        values = (r.used, r.resets_at, r.observed_at, job_id, absent, source_at, source, r.observed_at)
        if not keyed:
            connection.execute(_UPSERT, (harness, bot, device, r.window, *values))
        elif own_login:
            connection.execute(_ACCOUNT_UPSERT, (harness, bot, device, r.window, *values, account))
        if by_account:
            connection.execute(ACCOUNT_READINGS_UPSERT, (account, device, r.window, harness, bot, *values))
        run = _omissions(newest)
        connection.execute(statements.mark, (run, *scope))
        if by_account:
            connection.execute(_MARK_READINGS, (run, account, r.window))
    _record_history(connection, account, readings, max(r.observed_at for r in readings) if now is None else now)
    from lib import lane_limit

    lane_limit.reevaluate(connection, account, readings)


def _record_history(connection: sqlite3.Connection, account: str, readings: list[Reading], now: float) -> None:
    ensure_history_tables(connection)
    sweep_ended_jobs(connection, now, account)
    for r in readings:
        if r.used is None or r.window not in WINDOWS:
            continue
        sample_at = r.observed_at if r.source_at is None else r.source_at
        previous = connection.execute(
            f"""
            SELECT used, resets_at, observed_at FROM {SAMPLES_TABLE} WHERE account = ? AND window = ?
            ORDER BY observed_at DESC LIMIT 1
            """,
            (account, r.window),
        ).fetchone()
        if previous is not None and sample_at <= previous[2]:
            continue
        sample = (r.used, r.resets_at, sample_at)
        shares = {} if previous is None else _split_rise(connection, account, r.window, tuple(previous), sample)
        connection.execute(
            f"INSERT INTO {SAMPLES_TABLE} (account, window, used, resets_at, observed_at, shares)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (account, r.window, *sample, json.dumps(shares)),
        )
    _prune_history(connection, now)


def _split_rise(
    connection: sqlite3.Connection,
    account: str,
    window: str,
    previous: tuple[float, int | None, float],
    sample: tuple[float, int | None, float],
) -> dict[int, float]:
    """Charge the rise to the runs that overlap it; each charged run's share."""
    was_used, was_resets_at, was_at = previous
    used, resets_at, sample_at = sample
    overlaps = connection.execute(
        f"""
        SELECT id, MIN(?, COALESCE(ended_at, ?)) - MAX(?, started_at) AS seconds FROM {JOBS_TABLE}
        WHERE account = ? AND started_at < ? AND (ended_at IS NULL OR ended_at > ?) AND seconds > 0
        """,
        (sample_at, sample_at, was_at, account, sample_at, was_at),
    ).fetchall()
    crossed = used < was_used or (
        was_resets_at is not None
        and (
            was_resets_at <= sample_at
            or (resets_at is not None and abs(resets_at - was_resets_at) > CLOCK_SKEW_SECONDS)
        )
    )
    rise = 0.0 if crossed else used - was_used
    total = sum(seconds for _, seconds in overlaps)
    shares = {run: rise * seconds / total for run, seconds in overlaps}
    connection.executemany(
        _ADD_JOB_WINDOW, [(run, window, was_used, used, share, int(crossed)) for run, share in shares.items()]
    )
    return {run: share for run, share in shares.items() if share > 0}


def _omissions(newest: list[tuple[float, int]]) -> int:
    run, newer = 0, None
    for source_at, absent in newest:
        if not absent or (newer is not None and newer - source_at > STALE_SECONDS):
            break
        run, newer = run + 1, source_at
    return run


def from_row(
    window: object, used: object, resets_at: object, observed_at: object, absent: object = 0
) -> Reading | None:
    """A stored row, re-validated; None when any key value is not what `store` writes."""
    if window not in WINDOWS:
        return None
    observed = epoch.cell(observed_at)
    if observed is None:
        return None
    if resets_at is None:
        count = absent if type(absent) is int and absent >= 0 else 0
        return missing(str(window), observed, count) if used is None else None
    resets = epoch.cell(resets_at)
    if resets is None or resets != int(resets):
        return None
    return Reading(str(window), used_fraction(used), int(resets), observed)


@dataclass(frozen=True)
class StoredRow:
    """One stored reading row, its values as stored and not yet validated."""

    account: object
    device: object
    harness: object
    bot: object
    window: object
    used: object
    resets_at: object
    observed_at: object
    absent: object
    source_at: object
    source: object
    source_observed_at: object

    def reading(self) -> Reading | None:
        return from_row(self.window, self.used, self.resets_at, self.observed_at, self.absent)

    def source_name(self) -> str | None:
        if self.source in SOURCE_NAMES and self.source_observed_at == self.observed_at:
            return str(self.source)
        return SOURCES.get(str(self.harness))


def _source_columns(columns: set[str]) -> str:
    return ", ".join(
        f"{name if name in columns else 'NULL'} AS {name}" for name in ("source", "source_observed_at")
    )


def stored(
    connection: sqlite3.Connection, account: str | None = None, limit: int | None = None
) -> list[StoredRow] | None:
    """The stored rows (account's only, when given), one per account, device
    and window, ordered by account, device, harness and bot: the
    ACCOUNT_READINGS row, unless TABLE holds one written later (`updated_at`).
    None when neither table exists."""
    present = tables(connection)
    parts = []
    if ACCOUNT_READINGS in present:
        named_by = _source_columns(_columns(connection, ACCOUNT_READINGS))
        parts.append(
            "SELECT account, device, harness, bot, window, used, resets_at, observed_at, absent, source_at,"
            f" {named_by}, 0 AS rank FROM {ACCOUNT_READINGS}"
        )
    if TABLE in present:
        columns = _columns(connection)
        named = ACCOUNT_SQL if "account" in columns else DEFAULT_ACCOUNT_SQL
        absent = "absent" if "absent" in columns else "0"
        source_at = "source_at" if "source_at" in columns else "NULL"
        named_by = _source_columns(columns)
        parts.append(
            f"SELECT {named} AS account, device, harness, bot, window, used, resets_at, observed_at,"
            f" {absent} AS absent, {source_at} AS source_at, {named_by}, 1 AS rank FROM {TABLE}"
        )
    if not parts:
        return None
    epoch.register(connection)
    observed, source = epoch.sql("observed_at"), epoch.sql("source_at")
    newest = f"MAX({observed}, COALESCE({source}, {observed}))"
    rows = connection.execute(
        f"""
        SELECT account, device, harness, bot, window, used, resets_at, observed_at, absent, source_at, source,
            source_observed_at FROM (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY account, device, window ORDER BY {newest} DESC, rank
            ) AS n
            FROM ({" UNION ALL ".join(parts)}) WHERE :account IS NULL OR account = :account
        ) WHERE n = 1 ORDER BY account, device, harness, bot LIMIT :limit
        """,
        {"account": account, "limit": -1 if limit is None else limit},
    ).fetchall()
    return [StoredRow(*row) for row in rows]


def window_state(reading: Reading, now: float, harness: str | None = None) -> str:
    """`stale` once the window has reset or the reading is old; else `ok`;
    `not on plan` for a PLAN_INFERRED harness once absent from
    NOT_ON_PLAN_READINGS readings; else `no reading`."""
    if (reading.resets_at is not None and reading.resets_at <= now) or (
        now - reading.observed_at > STALE_SECONDS
    ):
        return "stale"
    if reading.used is not None:
        return "ok"
    if harness in PLAN_INFERRED and reading.resets_at is None and reading.absent >= NOT_ON_PLAN_READINGS:
        return "not on plan"
    return "no reading"


def headroom(readings: list[Reading], now: float) -> float | None:
    """The least `1 - used` over fresh windows, or None when none is fresh."""
    fresh = [1.0 - r.used for r in readings if r.used is not None and window_state(r, now) == "ok"]
    return round(min(fresh), 6) if fresh else None


def burn_rate(
    readings: list[Reading],
    now: float,
    pending_charge: float | Mapping[str, float] = 0.0,
) -> float | None:
    """The least share of a window left per day until it resets, after
    `pending_charge` (scalar or per-window mapping), over fresh windows, or
    None when none is fresh. A window with no reset time counts its nominal
    length."""
    rates = [
        max(
            0.0,
            1.0
            - r.used
            - (pending_charge.get(r.window, 0.0) if isinstance(pending_charge, Mapping) else pending_charge),
        )
        * DAY_SECONDS
        / max(
            MIN_HORIZON_SECONDS,
            r.resets_at - now if r.resets_at is not None else WINDOW_SECONDS.get(r.window, 7 * DAY_SECONDS),
        )
        for r in readings
        if r.used is not None and window_state(r, now) == "ok"
    ]
    return round(min(rates), 6) if rates else None


def account_reading(readings: Sequence[Reading], now: float, harness: object) -> Reading:
    """The reading an account shows for one window across its devices: the
    newest, a number first at the same time. A reply with no number never
    hides a fresh number, unless it is a PLAN_INFERRED omission (a window
    the reply left out)."""
    if any(r.used is not None and window_state(r, now) == "ok" for r in readings):
        omits = harness in PLAN_INFERRED
        readings = [r for r in readings if r.used is not None or (omits and r.absent)]
    return max(reversed(readings), key=lambda r: (r.observed_at, r.used is not None))


def measured_at(readings: Iterable[Reading]) -> float | None:
    """When the newest of these readings that holds a number was observed."""
    return max((r.observed_at for r in readings if r.used is not None), default=None)


def newest_by_account(rows: Iterable[StoredRow], now: float) -> dict[str, dict[str, Reading]]:
    """Each account's reading per window across its devices (`account_reading`)."""
    found: dict[str, dict[str, list[Reading]]] = {}
    harnesses: dict[str, object] = {}
    for row in rows:
        reading = row.reading()
        if reading is not None:
            harnesses.setdefault(str(row.account), row.harness)
            found.setdefault(str(row.account), {}).setdefault(reading.window, []).append(reading)
    return {
        account: {window: account_reading(readings, now, harnesses[account]) for window, readings in windows.items()}
        for account, windows in found.items()
    }


class Freshness(NamedTuple):
    state: Literal["ok", "stale", "no reading"]
    age: int | None
    reason: str | None = None


UNREAD = Freshness("no reading", None)


def freshness_by_pair(rows: Iterable[StoredRow], now: float) -> dict[tuple[str, str], Freshness]:
    """Each account-device pair's state from its numbers. A pair whose rows
    hold no number is `no reading` with the age of its newest row and why;
    one with numbers names any window that gave none (a window not on the
    plan is not one)."""
    found: dict[tuple[str, str], list[tuple[Reading, str | None, object]]] = {}
    for row in rows:
        reading = row.reading()
        if reading is not None and isinstance(row.account, str) and isinstance(row.device, str):
            found.setdefault((row.account, row.device), []).append((reading, row.source_name(), row.harness))
    return {pair: _freshness(readings, now) for pair, readings in found.items()}


def _freshness(found: list[tuple[Reading, str | None, object]], now: float) -> Freshness:
    numbers = [reading for reading, _, _ in found if reading.used is not None]
    if numbers:
        reason = next((f"{source or 'its source'} replied without a usable {r.window} limit"
                       for r, source, harness in found
                       if r.used is None and window_state(r, now, harness) != "not on plan"), None)
        return Freshness(
            "ok" if any(window_state(r, now) == "ok" for r in numbers) else "stale",
            int(max(0.0, now - max(r.observed_at for r in numbers))),
            reason,
        )
    newest, source, _ = max(found, key=lambda pair: pair[0].observed_at)
    reason = f"{source or 'its source'} replied without usable rate limits"
    return Freshness("no reading", int(max(0.0, now - newest.observed_at)), reason)
