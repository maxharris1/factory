"""One usage refresh pass over every account and device pair (issue #1837).

`run` runs the account doctor (lib/account_doctor.py), then reads usage for
each pair it judged `ok`, with no job row and no model turn. Claude and
Gemini use the scripts lib/usage_probe.py sends at a job's start. Codex is
read live from `codex app-server` (lib/codex_app_server.py) and, in the same
exchange, from its newest rollout: a live number gives source `live`, else
the rollout's readings give source `rollout` and a detail naming why the
live read gave none. A job's own Codex reads stay on the rollout. Cursor is
read by lib/cursor_usage.py on the account's device; when it gives no number
the account keeps its `orch usage record` readings. The reads run in
parallel under one DEADLINE_SECONDS deadline, and nothing here reads a
credential file: the CLI or the readers run as the account on its device
and only their stdout comes back. lib/cursor_usage.py reads Cursor's login
there, and the token never leaves that process. Every reading is stored through `usage_readings.store` in one
transaction, under its own account and device, with JOB_ID and the
harness's bot user.

Before its first ssh call `run` stamps its `now` into the one-row
`usage_refresh` table, kept as a maximum, and commits. `due(connection,
now)` is true when no pass has started or when `now` falls in a later
SLOT_SECONDS slot of the wall clock than the stored start. `poll_pass` is
the poller's sign-in entry. It runs `run` or `account_doctor.run`, as the
device monitor decided, then `signin_wake.announce` even when the pass
raised, then `usage_record.remind`, which wakes Grok once per stale
manually recorded Cursor reading.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Literal, NamedTuple, TypeVar, cast, get_args

from lib import (
    account_doctor,
    codex_app_server,
    harnesses,
    live_settings,
    signin_wake,
    usage_probe,
    usage_readings,
    usage_record,
)
from lib.machines_yml import MachinesConfig
from lib.queue import Job, SQLiteJobQueue
from lib.remote import ByteTransport
from lib.usage_probe import ProbeFailed
from lib.usage_readings import NOT_TRACKED, RECORDABLE, SOURCES, Reading

JOB_ID = "orch-usage-refresh"
DEADLINE_SECONDS = 30.0
NO_READING = "no reading in the reply"
TABLE = "usage_refresh"
SLOT_SECONDS = 30 * 60
STATUS_TABLE = "usage_refresh_status"
STALE_SECONDS = 3600
FAILURE_REASON_MAX = 160

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    started_at REAL NOT NULL
)
"""
_STAMP = (f"INSERT INTO {TABLE} (id, started_at) VALUES (1, ?) "
          "ON CONFLICT(id) DO UPDATE SET started_at = MAX(started_at, excluded.started_at)")

Outcome = Literal["read", "signed-out", "mismatch", "unreachable", "not tracked", "probe failed"]
_OUTCOMES: frozenset[str] = frozenset(get_args(Outcome))

_STATUS_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {STATUS_TABLE} (
    account TEXT NOT NULL,
    device TEXT NOT NULL,
    harness TEXT NOT NULL,
    refreshed_at REAL,
    outcome TEXT NOT NULL,
    headroom_pct REAL,
    resets_at INTEGER,
    failure_reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account, device)
)
"""
_NEWER_REFRESH = (
    f"excluded.refreshed_at IS NOT NULL "
    f"AND ({STATUS_TABLE}.refreshed_at IS NULL OR excluded.refreshed_at >= {STATUS_TABLE}.refreshed_at)"
)
_STATUS_UPSERT = f"""
INSERT INTO {STATUS_TABLE} (
    account, device, harness, refreshed_at, outcome, headroom_pct, resets_at, failure_reason
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(account, device) DO UPDATE SET
    harness = excluded.harness,
    outcome = excluded.outcome,
    failure_reason = excluded.failure_reason,
    refreshed_at = CASE WHEN {_NEWER_REFRESH} THEN excluded.refreshed_at ELSE {STATUS_TABLE}.refreshed_at END,
    headroom_pct = CASE WHEN {_NEWER_REFRESH} THEN excluded.headroom_pct ELSE {STATUS_TABLE}.headroom_pct END,
    resets_at = CASE WHEN {_NEWER_REFRESH} THEN excluded.resets_at ELSE {STATUS_TABLE}.resets_at END
"""

_CONTROL_SPACE_RE = re.compile(r"[\t\r\n]+")
_CONTROL_DROP_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PEM_BLOCK_RE = re.compile(r"-----BEGIN [^-]+-----.*?-----END [^-]+-----")
_PEM_LONE_RE = re.compile(r"-----BEGIN [^-]+-----.*")
_URL_RE = re.compile(r"(?i)(?:https?|ssh|ftp)://\S+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(?:Bearer|Basic)\s+\S+")
_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:gh[pousr]_|github_pat_|lin_api_|xox[a-zA-Z]-|sk-|eyJ|AIza|ya29\.)[^\s,;\"'()<>]+"
)
_SECRET_KEY = (
    r"[A-Za-z0-9._-]*(?:token|secret|password|passwd|api[_-]?key|auth[_-]?key"
    r"|authorization|cookie|session[_-]?id|credential|private[_-]?key)[A-Za-z0-9._-]*"
)
_SECRET_ASSIGN_RE = re.compile(
    rf"(?i)\b({_SECRET_KEY})[\"' ]*([:=])\s*(?:\"[^\"]*(?:\"|$)|'[^']*(?:'|$)|[^\s,;]+)"
)
_ALLOWED_REASON_RE = re.compile(r"[^A-Za-z0-9 ._:/()=,;-]")
_WHITESPACE_RE = re.compile(r"\s+")


class Parsed(NamedTuple):
    readings: list[Reading]
    source: str
    detail: str


@dataclass(frozen=True)
class Reader:
    script: Callable[[str | None], str]
    stdin: bytes
    parse: Callable[[bytes, float], Parsed]


def _sourced(harness: str, parse: Callable[[bytes, float], list[Reading]]) -> Callable[[bytes, float], Parsed]:
    def parsed(stdout: bytes, now: float) -> Parsed:
        readings = parse(stdout, now)
        has_number = usage_readings.measured_at(readings) is not None
        return Parsed(readings, SOURCES[harness], "" if has_number else NO_READING)

    return parsed


def _parse_codex(stdout: bytes, now: float) -> Parsed:
    lines = []
    for line in stdout.splitlines():
        try:
            decoded = json.loads(line)
        except ValueError:
            continue
        if isinstance(decoded, dict):
            lines.append(decoded)
    driven = next((line for line in lines if "rateLimits" in line), None)
    found = next((line for line in reversed(lines) if "rateLimits" not in line), None)
    if driven is None:
        why = "no reply"
    else:
        readings = usage_readings.parse_codex_live(driven, now)
        if any(reading.used is not None for reading in readings):
            return Parsed(readings, usage_readings.LIVE, "")
        said = driven.get("why")
        why = said if driven["rateLimits"] is None and said in codex_app_server.WHY else "no number"
    rollout = usage_readings.parse_codex(found, now)
    has_number = usage_readings.measured_at(rollout) is not None
    return Parsed(rollout, "rollout", f"live: {why}" if has_number else f"live: {why}; rollout: {NO_READING}")


def _parse_cursor(stdout: bytes, now: float) -> Parsed:
    reply = usage_readings.parse_cursor_usage(stdout, now)
    return Parsed(reply.readings, reply.source or "", reply.why or "")


READERS: dict[str, Reader] = {
    "claude": Reader(
        usage_probe.claude_remote_script, usage_probe.REQUEST, _sourced("claude", usage_readings.parse_get_usage)
    ),
    "codex": Reader(usage_probe.codex_usage_remote_script, b"", _parse_codex),
    "gemini": Reader(
        usage_probe.gemini_remote_script, b"", _sourced("gemini", usage_readings.parse_agy_usage)
    ),
    "cursor": Reader(usage_probe.cursor_usage_remote_script, b"", _parse_cursor),
}


@dataclass(frozen=True)
class Result:
    account: str
    device: str
    harness: str
    outcome: Outcome
    source: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class RefreshStatus:
    account: str
    device: str
    harness: str
    refreshed_at: float | None
    outcome: Outcome
    headroom_pct: float | None
    resets_at: int | None
    failure_reason: str


@dataclass(frozen=True)
class StaleAccount:
    account: str
    device: str
    harness: str
    refreshed_at: float | None
    age_seconds: float | None
    outcome: str | None
    failure_reason: str


@dataclass(frozen=True)
class _Pair:
    account: str
    device: str
    harness: str
    home: str | None
    own_login: bool


def _sanitize_failure_reason(reason: str) -> str:
    text = _CONTROL_SPACE_RE.sub(" ", reason)
    text = _CONTROL_DROP_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    text = _PEM_BLOCK_RE.sub("(redacted)", text)
    text = _PEM_LONE_RE.sub("(redacted)", text)
    text = _URL_RE.sub("(redacted)", text)
    text = _EMAIL_RE.sub("(redacted)", text)
    text = _AUTH_SCHEME_RE.sub("(redacted)", text)
    text = _TOKEN_PREFIX_RE.sub("(redacted)", text)
    text = _SECRET_ASSIGN_RE.sub(r"\1\2(redacted)", text)
    text = _ALLOWED_REASON_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text[:FAILURE_REASON_MAX].rstrip()


class _Summary(NamedTuple):
    refreshed_at: float | None
    headroom_pct: float | None
    resets_at: int | None


_EMPTY_SUMMARY = _Summary(None, None, None)


def _summarize_readings(readings: Sequence[Reading], now: float, harness: str) -> _Summary:
    refreshed_at = usage_readings.measured_at(readings)
    if refreshed_at is None:
        return _EMPTY_SUMMARY
    at = max(now, refreshed_at)
    fresh = [
        reading
        for reading in readings
        if reading.used is not None and usage_readings.window_state(reading, at, harness) == "ok"
    ]
    if not fresh:
        return _Summary(refreshed_at, None, None)
    tightest = min(
        fresh,
        key=lambda reading: (
            1.0 - reading.used,
            reading.resets_at is None,
            0 if reading.resets_at is None else reading.resets_at,
            reading.window,
        ),
    )
    headroom_pct = round(max(0.0, min(100.0, (1.0 - tightest.used) * 100.0)), 2)
    return _Summary(refreshed_at, headroom_pct, tightest.resets_at)


def _readings_by_pair(rows: Iterable[usage_readings.StoredRow]) -> dict[tuple[str, str], list[Reading]]:
    by_pair: dict[tuple[str, str], list[Reading]] = {}
    for srow in rows:
        reading = srow.reading()
        if reading is not None and isinstance(srow.account, str) and isinstance(srow.device, str):
            by_pair.setdefault((srow.account, srow.device), []).append(reading)
    return by_pair


_T = TypeVar("_T")


def _newest_per_window(items: Iterable[_T], reading_of: Callable[[_T], Reading]) -> list[_T]:
    by_window: dict[str, tuple[_T, Reading]] = {}
    for item in items:
        reading = reading_of(item)
        current = by_window.get(reading.window)
        if current is None or (reading.used is not None, reading.observed_at) >= (
            current[1].used is not None,
            current[1].observed_at,
        ):
            by_window[reading.window] = (item, reading)
    return [item for item, _ in by_window.values()]


def _pair_readings(
    readings_by_pair: Mapping[tuple[str, str], Sequence[Reading]], result: Result
) -> list[Reading]:
    own = list(readings_by_pair.get((result.account, result.device), ()))
    if result.harness not in RECORDABLE:
        return own
    external = readings_by_pair.get((result.account, usage_readings.EXTERNAL_DEVICE), ())
    return _newest_per_window((*external, *own), lambda reading: reading)


def _status_values(
    prior_by_pair: Mapping[tuple[str, str], Sequence[Reading]],
    after_by_pair: Mapping[tuple[str, str], Sequence[Reading]],
    result: Result,
    parsed: Parsed | None,
    now: float,
) -> tuple[_Summary, str]:
    after_summary = _summarize_readings(_pair_readings(after_by_pair, result), now, result.harness)
    if result.harness in NOT_TRACKED:
        failure_reason = (
            ""
            if result.outcome == "not tracked" and after_summary.refreshed_at is not None
            else _sanitize_failure_reason(result.detail)
        )
        return after_summary, failure_reason
    if result.outcome == "read":
        if after_summary.refreshed_at is not None:
            return after_summary, ""
        parsed_summary = _summarize_readings(parsed.readings if parsed is not None else (), now, result.harness)
        if parsed_summary.refreshed_at is not None:
            return parsed_summary, ""
        prior_summary = _summarize_readings(_pair_readings(prior_by_pair, result), now, result.harness)
        return prior_summary, _sanitize_failure_reason(result.detail or NO_READING)
    if after_summary.refreshed_at is not None:
        return after_summary, _sanitize_failure_reason(result.detail)
    prior_summary = _summarize_readings(_pair_readings(prior_by_pair, result), now, result.harness)
    return prior_summary, _sanitize_failure_reason(result.detail)


def _timed_out() -> str:
    return f"timed out after {DEADLINE_SECONDS:g}s"


def _read(transport: ByteTransport, config: MachinesConfig, pair: _Pair, deadline: float) -> bytes:
    reader = READERS[pair.harness]
    argv = account_doctor.ssh_argv(config.device(pair.device), pair.harness, reader.script(pair.home))
    timeout = max(0.0, deadline - time.monotonic())
    exchanged = transport.exchange(argv, timeout=timeout, input=reader.stdin)
    if exchanged.timed_out:
        raise ProbeFailed(_timed_out())
    if exchanged.code != 0:
        raise ProbeFailed(f"ssh exit {exchanged.code}")
    return exchanged.stdout[: usage_readings.MAX_REPLY_BYTES]


def _not_read(row: account_doctor.SignIn, harness: str) -> Result | None:
    if row.status != "ok":
        return Result(row.account, row.device, harness, row.status, detail=row.detail)
    if harness in NOT_TRACKED:
        return Result(row.account, row.device, harness, "not tracked", detail=NOT_TRACKED[harness])
    return None


def due(connection: sqlite3.Connection, now: float) -> bool:
    connection.execute(_SCHEMA)
    row = connection.execute(f"SELECT started_at FROM {TABLE}").fetchone()
    return row is None or now // SLOT_SECONDS > row[0] // SLOT_SECONDS


def run(
    connection: sqlite3.Connection,
    config: MachinesConfig,
    transport: ByteTransport,
    now: float,
    repo: str | None,
) -> list[Result]:
    connection.execute(_SCHEMA)
    connection.execute(_STAMP, (now,))
    connection.commit()
    rows = account_doctor.run(connection, config, transport, now, repo)
    results: dict[tuple[str, str], Result] = {}
    pairs: list[_Pair] = []
    for row in rows:
        harness = config.account(row.account).harness
        skipped = _not_read(row, harness)
        if skipped is not None:
            results[row.account, row.device] = skipped
            continue
        login = config.accounts_on(row.device, harness)[0]
        home = config.account_home(row.device, harness, row.account)
        pairs.append(_Pair(row.account, row.device, harness, home, row.account == login))

    deadline = time.monotonic() + DEADLINE_SECONDS
    pool = ThreadPoolExecutor(max_workers=max(len(pairs), 1))
    futures = {pool.submit(_read, transport, config, pair, deadline): pair for pair in pairs}
    wait(futures, timeout=DEADLINE_SECONDS)
    pool.shutdown(wait=False, cancel_futures=True)

    stored: list[tuple[_Pair, Parsed]] = []
    for future, pair in futures.items():
        key = (pair.account, pair.device)
        try:
            if not future.done():
                raise ProbeFailed(_timed_out())
            stdout = future.result()
            parsed = READERS[pair.harness].parse(stdout, now)
        except ProbeFailed as failed:
            results[key] = Result(*key, pair.harness, "probe failed", detail=_sanitize_failure_reason(str(failed)))
            continue
        except Exception as exc:
            results[key] = Result(*key, pair.harness, "probe failed", detail=type(exc).__name__)
            continue
        if parsed.readings:
            stored.append((pair, parsed))
        if usage_readings.measured_at(parsed.readings) is None:
            results[key] = Result(
                *key, pair.harness, "probe failed", detail=_sanitize_failure_reason(parsed.detail or NO_READING)
            )
            continue
        results[key] = Result(*key, pair.harness, "read", source=parsed.source, detail=parsed.detail)

    parsed_by_pair = {(pair.account, pair.device): parsed for pair, parsed in stored}
    connection.execute("BEGIN IMMEDIATE")
    try:
        prior_readings = _readings_by_pair(usage_readings.stored(connection) or ())
        for pair, parsed in stored:
            usage_readings.store(
                connection,
                harness=pair.harness,
                bot=harnesses.get(pair.harness).bot_user,
                device=pair.device,
                job_id=JOB_ID,
                readings=parsed.readings,
                account=pair.account,
                own_login=pair.own_login,
                source=parsed.source,
                now=now,
            )
        after_readings = _readings_by_pair(usage_readings.stored(connection) or ()) if stored else prior_readings
        connection.execute(_STATUS_SCHEMA)
        for row in rows:
            key = (row.account, row.device)
            result = results[key]
            summary, failure_reason = _status_values(
                prior_readings, after_readings, result, parsed_by_pair.get(key), now
            )
            connection.execute(
                _STATUS_UPSERT,
                (
                    result.account,
                    result.device,
                    result.harness,
                    summary.refreshed_at,
                    result.outcome,
                    summary.headroom_pct,
                    summary.resets_at,
                    failure_reason,
                ),
            )
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    return [results[row.account, row.device] for row in rows]


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def read_statuses(connection: sqlite3.Connection) -> list[RefreshStatus]:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (STATUS_TABLE,),
    ).fetchone()
    if exists is None:
        return []
    rows = connection.execute(
        f"SELECT account, device, harness, refreshed_at, outcome, headroom_pct, resets_at, failure_reason "
        f"FROM {STATUS_TABLE} ORDER BY account, device"
    ).fetchall()
    statuses: list[RefreshStatus] = []
    for account, device, harness, refreshed_at, outcome, headroom_pct, resets_at, failure_reason in rows:
        if not (
            isinstance(account, str) and account.strip()
            and isinstance(device, str) and device.strip()
            and isinstance(harness, str) and harness.strip()
            and isinstance(outcome, str) and outcome in _OUTCOMES
            and isinstance(failure_reason, str)
        ):
            continue
        if refreshed_at is None:
            refreshed_val: float | None = None
        else:
            refreshed_val = _finite_float(refreshed_at)
            if refreshed_val is None:
                continue
        if headroom_pct is None:
            headroom_val: float | None = None
        else:
            headroom_val = _finite_float(headroom_pct)
            if headroom_val is None or not (0.0 <= headroom_val <= 100.0):
                continue
        if resets_at is not None and type(resets_at) is not int:
            continue
        statuses.append(RefreshStatus(
            account=account,
            device=device,
            harness=harness,
            refreshed_at=refreshed_val,
            outcome=cast(Outcome, outcome),
            headroom_pct=headroom_val,
            resets_at=resets_at,
            failure_reason=_sanitize_failure_reason(failure_reason),
        ))
    return statuses


@contextlib.contextmanager
def _read_snapshot(connection: sqlite3.Connection) -> Iterator[None]:
    started = not connection.in_transaction
    if started:
        connection.execute("BEGIN DEFERRED")
    try:
        connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        yield
    finally:
        if started and connection.in_transaction:
            connection.execute("ROLLBACK")


def stale_accounts(
    connection: sqlite3.Connection,
    config: MachinesConfig,
    now: float,
    max_age_seconds: float = STALE_SECONDS,
    *,
    refused_harnesses: Collection[str] = (),
) -> list[StaleAccount]:
    with _read_snapshot(connection):
        live = live_settings.peek(connection)
        status_by_pair = {(status.account, status.device): status for status in read_statuses(connection)}
        stored_rows = usage_readings.stored(connection) or ()
    effective = live.placement_config(config) if live is not None else config
    refused = frozenset(refused_harnesses)
    candidates: dict[tuple[str, str], str] = {}
    for device in effective.devices:
        if not device.enabled or device.placeholder:
            continue
        for harness in device.harnesses:
            if harness not in READERS or harness in refused:
                continue
            if account_doctor.no_ssh_path(device, harness) is not None:
                continue
            for account_id in effective.accounts_on(device.name, harness):
                account = effective.account(account_id)
                if account is not None and account.paused:
                    continue
                candidates.setdefault((account_id, device.name), harness)

    live_by_pair: dict[tuple[str, str], float] = {}
    for srow in stored_rows:
        reading = srow.reading()
        if reading is None or reading.used is None:
            continue
        if not (isinstance(srow.account, str) and isinstance(srow.device, str)):
            continue
        key = (srow.account, srow.device)
        previous = live_by_pair.get(key)
        if previous is None or reading.observed_at > previous:
            live_by_pair[key] = reading.observed_at

    stale: list[StaleAccount] = []
    for account_id, device_name in sorted(candidates):
        harness = candidates[account_id, device_name]
        status = status_by_pair.get((account_id, device_name))
        external = (
            live_by_pair.get((account_id, usage_readings.EXTERNAL_DEVICE)) if harness in RECORDABLE else None
        )
        timestamps = [
            ts
            for ts in (
                None if status is None else status.refreshed_at,
                live_by_pair.get((account_id, device_name)),
                external,
            )
            if ts is not None
        ]
        refreshed_at = max(timestamps) if timestamps else None
        outcome = None if status is None else status.outcome
        failure_reason = "" if status is None else status.failure_reason
        if refreshed_at is None:
            stale.append(StaleAccount(account_id, device_name, harness, None, None, outcome, failure_reason))
            continue
        age_seconds = now - refreshed_at
        if age_seconds > max_age_seconds:
            stale.append(StaleAccount(account_id, device_name, harness, refreshed_at, age_seconds, outcome, failure_reason))
    return stale


def poll_pass(
    queue: SQLiteJobQueue,
    transport: ByteTransport,
    repo: str | None,
    config: MachinesConfig,
    now: float,
    usage: bool,
) -> list[Job]:
    try:
        with contextlib.closing(queue.connect()) as connection:
            (run if usage else account_doctor.run)(connection, config, transport, now, repo)
    finally:
        wakes = signin_wake.announce(queue, config, repo) + usage_record.remind(queue, config, repo, now)
    return wakes


@dataclass(frozen=True)
class PairUsage:
    account: str
    device: str
    harness: str
    status: account_doctor.Status
    outcome: Outcome
    detail: str
    five_hour: float | None
    seven_day: float | None
    reading_age: int | None
    source: str | None


def report(results: list[Result], rows: list[usage_readings.StoredRow], now: float) -> list[PairUsage]:
    by_pair: dict[tuple[str, str], list[usage_readings.StoredRow]] = {}
    for row in rows:
        by_pair.setdefault((str(row.account), str(row.device)), []).append(row)
    pairs = []
    for result in results:
        own = [
            (row, reading)
            for row in by_pair.get((result.account, result.device), ())
            if (reading := row.reading()) is not None
        ]
        if result.harness in RECORDABLE:
            external = [
                (row, reading)
                for row in by_pair.get((result.account, usage_readings.EXTERNAL_DEVICE), ())
                if (reading := row.reading()) is not None
            ]
            found = _newest_per_window((*external, *own), lambda pair: pair[1])
        else:
            found = own
        used = {
            reading.window: reading.used
            for _, reading in found
            if usage_readings.window_state(reading, now, result.harness) == "ok"
        }
        newest = max(found, key=lambda pair: (pair[1].used is not None, pair[1].observed_at), default=None)
        status = result.outcome if result.outcome in get_args(account_doctor.Status) else "ok"
        pairs.append(PairUsage(
            result.account,
            result.device,
            result.harness,
            status,
            result.outcome,
            result.detail,
            used.get("five_hour"),
            used.get("seven_day"),
            None if newest is None else int(now - newest[1].observed_at),
            None if newest is None else newest[0].source_name(),
        ))
    return pairs
