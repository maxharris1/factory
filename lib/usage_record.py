"""`orch usage record`: one usage reading for an account no probe reads.

No factory process can read Grok's or Cursor's usage, so an operator or a
Grok Bot routine reports it by hand. Only accounts machines.yml declares
with `harness: external`, or with a harness that has no automatic source
(NOT_TRACKED: cursor), are accepted; an implicit `<harness>-default` account
that machines.yml does not list is refused; Claude, Codex and Gemini are read at
each job's start and are refused. The reading is stored in usage_readings
under the account's own harness (`external` or `cursor`), bot the account
id and the reserved device `external`, keyed by the account id, and in
usage_account_readings once `orch usage migrate` has created it. It never
replaces a reading with a newer source time.
Only the account id, the window and numbers are written.

`remind` is the poller's nudge for those records. An account whose harness
is NOT_TRACKED has its newest record `due` on an America/New_York calendar
day, weekends included, when it is over STALE_SECONDS old or from an earlier
day, and no pass stamped that day in `usage_record_reminder`. Each stale
record queues one Grok wake asking Max to run `orch usage record`; the
table keeps the announced record's time, so only a newer record rearms it.
A record's time is that of the account's newest number, a live one
included, so a fresh live number keeps it quiet.
Nothing here reads a credential file.
"""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from lib.machines_yml import EXTERNAL as EXTERNAL_HARNESS
from lib.machines_yml import MachinesConfig
from lib.queue import Job, JobRequest, SQLiteJobQueue
from lib.usage_readings import (
    ACCOUNT_READINGS,
    ACCOUNT_READINGS_UPSERT,
    CLOCK_SKEW_SECONDS,
    EXTERNAL_DEVICE,
    EXTERNAL_JOB,
    NOT_TRACKED,
    RESET_HORIZON_SECONDS,
    STALE_SECONDS,
    TABLE,
    Reading,
    ensure_table,
    measured_at,
    reset_time,
    stored,
    tables,
    used_fraction,
)

ZONE = ZoneInfo("America/New_York")
REMINDER_TABLE = "usage_record_reminder"
_REMINDER_SCHEMA = f"CREATE TABLE IF NOT EXISTS {REMINDER_TABLE} (account TEXT PRIMARY KEY, record_at REAL, day TEXT)"
WINDOW_NAMES = {"five_hour": "five_hour", "seven_day": "seven_day", "weekly": "seven_day"}

_UPSERT = f"""
INSERT INTO {TABLE} (harness, bot, device, window, used, resets_at, observed_at, job_id, absent, source_at, account)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
ON CONFLICT (harness, bot, device, window) DO UPDATE SET
    used = excluded.used,
    resets_at = excluded.resets_at,
    observed_at = excluded.observed_at,
    job_id = excluded.job_id,
    absent = 0,
    source_at = excluded.source_at,
    account = excluded.account
WHERE COALESCE(excluded.source_at, excluded.observed_at) > COALESCE({TABLE}.source_at, {TABLE}.observed_at)
"""


class Refused(ValueError):
    """A reading not stored; the message is one line and echoes no refused value."""


@dataclass(frozen=True)
class ExternalReading:
    account: str
    harness: str
    window: str
    used: float
    resets_at: int
    observed_at: float


def parse(
    machines: MachinesConfig,
    *,
    account: str,
    window: str,
    used: str,
    resets_at: str,
    observed_at: str | None,
    now: float,
) -> ExternalReading:
    declared = next((item for item in machines.accounts if item.id == account), None)
    if declared is None:
        raise Refused("the account is not declared in machines.yml")
    if declared.harness != EXTERNAL_HARNESS and declared.harness not in NOT_TRACKED:
        raise Refused(
            f"account {declared.id} is harness {declared.harness}, whose usage is read automatically;"
            f" only harness: external or {', '.join(sorted(NOT_TRACKED))} accounts are recorded"
        )
    stored_window = WINDOW_NAMES.get(window)
    if stored_window is None:
        raise Refused(f"--window must be one of {', '.join(WINDOW_NAMES)}")
    fraction = used_fraction(_float(used))
    if fraction is None:
        raise Refused("--used must be a number from 0 to 1")
    resets = reset_time(_float(resets_at), now)
    if resets is None:
        days = RESET_HORIZON_SECONDS // 86400
        raise Refused(f"--resets-at must be whole epoch seconds within {days} days of now")
    observed = now if observed_at is None else _float(observed_at)
    if observed is None or not math.isfinite(observed) or observed > now + CLOCK_SKEW_SECONDS:
        raise Refused(f"--observed-at must be epoch seconds no more than {CLOCK_SKEW_SECONDS}s ahead of now")
    return ExternalReading(declared.id, declared.harness, stored_window, fraction, resets, observed)


def store(database: Path, reading: ExternalReading) -> bool:
    """Write the reading; False when the stored one is as new or newer."""
    if not database.is_file():
        raise Refused(f"dispatcher database {database} does not exist; run orch init-db first")
    with closing(sqlite3.connect(database, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            ensure_table(connection)
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({TABLE})")}
            if "account" not in columns:
                raise Refused(f"{TABLE} has no account column; run orch usage migrate first")
            written = connection.execute(
                _UPSERT,
                (
                    reading.harness,
                    reading.account,
                    EXTERNAL_DEVICE,
                    reading.window,
                    reading.used,
                    reading.resets_at,
                    reading.observed_at,
                    EXTERNAL_JOB,
                    reading.observed_at,
                    reading.account,
                ),
            ).rowcount > 0
            if ACCOUNT_READINGS in tables(connection):
                at = reading.observed_at
                values = (reading.used, reading.resets_at, at, EXTERNAL_JOB, 0, at, None, None)
                keyed = (reading.account, EXTERNAL_DEVICE, reading.window, reading.harness, reading.account, *values)
                written = connection.execute(ACCOUNT_READINGS_UPSERT, keyed).rowcount > 0 and written
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        connection.execute("COMMIT")
    return written


@dataclass(frozen=True)
class Record:
    account: str
    harness: str
    observed_at: float
    used: float | None


def due(connection: sqlite3.Connection, config: MachinesConfig, now: float) -> list[Record]:
    connection.execute(_REMINDER_SCHEMA)
    today = _day(now)
    stamped = dict(connection.execute(f"SELECT account, day FROM {REMINDER_TABLE}").fetchall())
    return [
        record for record in _newest(connection, config)
        if stamped.get(record.account) != today
        and (now - record.observed_at > STALE_SECONDS or _day(record.observed_at) < today)
    ]


def remind(queue: SQLiteJobQueue, config: MachinesConfig, repo: str | None, now: float) -> list[Job]:
    if repo is None:
        return []
    today = _day(now)
    jobs = []
    with closing(queue.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            records = due(connection, config, now)
            announced = dict(connection.execute(f"SELECT account, record_at FROM {REMINDER_TABLE}").fetchall())
            for record in records:
                if now - record.observed_at <= STALE_SECONDS:
                    continue
                if announced.get(record.account) != record.observed_at:
                    key = f"usage-record:{repo.lower()}:{record.account}:{record.observed_at!r}"
                    request = _request(repo, record, now, key)
                    jobs.append(queue.enqueue_in_transaction(connection, request, dedupe_key=key))
                connection.execute(
                    f"INSERT INTO {REMINDER_TABLE} (account, record_at, day) VALUES (?, ?, ?)"
                    " ON CONFLICT(account) DO UPDATE SET record_at = excluded.record_at, day = excluded.day",
                    (record.account, record.observed_at, today),
                )
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    return jobs


def _newest(connection: sqlite3.Connection, config: MachinesConfig) -> list[Record]:
    manual = {account.id: account.harness for account in config.accounts if account.harness in NOT_TRACKED}
    found: dict[str, list[Reading]] = {}
    for row in stored(connection) or []:
        reading = row.reading()
        if reading is not None and row.account in manual:
            found.setdefault(str(row.account), []).append(reading)
    records = []
    for account, readings in sorted(found.items()):
        weekly = [r for r in readings if r.window == "seven_day" and r.used is not None]
        observed = measured_at(readings)
        records.append(Record(
            account,
            manual[account],
            max(r.observed_at for r in readings) if observed is None else observed,
            max(weekly, key=lambda r: r.observed_at).used if weekly else None,
        ))
    return records


def _day(at: float) -> str:
    return datetime.fromtimestamp(at, ZONE).date().isoformat()


def _request(repo: str, record: Record, now: float, key: str) -> JobRequest:
    hours = int((now - record.observed_at) // 3600)
    when = datetime.fromtimestamp(record.observed_at, ZONE).strftime("%a %Y-%m-%d %H:%M %Z")
    text = (
        f"Cursor usage for account {record.account} was last recorded {hours} hours ago ({when}). "
        "Ask Max once to record its weekly usage with "
        f"`orch usage record --account {record.account} --window weekly --used <fraction> --resets-at <epoch>`. "
        "Do not read Cursor login, token or config files."
    )
    return JobRequest(
        repo=repo,
        ticket_id=f"usage-record:{record.account}",
        action="usage-record",
        recipient="grok",
        source_comment_id=key,
        timeout_seconds=24 * 60 * 60,
        detail=json.dumps({
            "account": record.account,
            "harness": record.harness,
            "observed_at": record.observed_at,
            "used": record.used,
            "detail": text,
        }, sort_keys=True),
    )


def _float(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None
