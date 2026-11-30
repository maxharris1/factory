"""One usage refresh pass over every account and device pair (issue #1837).

`run` runs the account doctor (lib/account_doctor.py), then reads usage for
each pair it judged `ok`, with no job row and no model turn. Claude and
Gemini use the scripts lib/usage_probe.py sends at a job's start. Codex is
read live from `codex app-server` (lib/codex_app_server.py) and, in the same
exchange, from its newest rollout: a live number gives source `live`, else
the rollout's readings give source `rollout` and a detail naming why the
live read gave none. A job's own Codex reads stay on the rollout. The reads
run in parallel under one DEADLINE_SECONDS deadline, and nothing here reads
a credential file: the CLI or the Codex readers run as the account and only
its stdout comes back. Every reading is stored through `usage_readings.store` in one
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
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Literal, NamedTuple, get_args

from lib import account_doctor, codex_app_server, harnesses, signin_wake, usage_probe, usage_readings, usage_record
from lib.machines_yml import MachinesConfig
from lib.queue import Job, SQLiteJobQueue
from lib.remote import ByteTransport
from lib.usage_probe import ProbeFailed
from lib.usage_readings import NOT_TRACKED, SOURCES, Reading

JOB_ID = "orch-usage-refresh"
DEADLINE_SECONDS = 30.0
NO_READING = "no reading in the reply"
TABLE = "usage_refresh"
SLOT_SECONDS = 30 * 60

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    started_at REAL NOT NULL
)
"""
_STAMP = (f"INSERT INTO {TABLE} (id, started_at) VALUES (1, ?) "
          "ON CONFLICT(id) DO UPDATE SET started_at = MAX(started_at, excluded.started_at)")

Outcome = Literal["read", "signed-out", "mismatch", "unreachable", "not tracked", "probe failed"]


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
        return Parsed(readings, SOURCES[harness], "" if readings else NO_READING)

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
    return Parsed(rollout, "rollout", f"live: {why}" if rollout else f"live: {why}; rollout: {NO_READING}")


READERS: dict[str, Reader] = {
    "claude": Reader(
        usage_probe.claude_remote_script, usage_probe.REQUEST, _sourced("claude", usage_readings.parse_get_usage)
    ),
    "codex": Reader(usage_probe.codex_usage_remote_script, b"", _parse_codex),
    "gemini": Reader(
        lambda _home: usage_probe.gemini_remote_script(), b"", _sourced("gemini", usage_readings.parse_agy_usage)
    ),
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
class _Pair:
    account: str
    device: str
    harness: str
    home: str | None
    own_login: bool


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
        except ProbeFailed as failed:
            results[key] = Result(*key, pair.harness, "probe failed", detail=str(failed))
            continue
        except Exception as exc:
            results[key] = Result(*key, pair.harness, "probe failed", detail=type(exc).__name__)
            continue
        parsed = READERS[pair.harness].parse(stdout, now)
        if not parsed.readings:
            results[key] = Result(*key, pair.harness, "probe failed", detail=parsed.detail)
            continue
        results[key] = Result(*key, pair.harness, "read", source=parsed.source, detail=parsed.detail)
        stored.append((pair, parsed))

    connection.execute("BEGIN IMMEDIATE")
    try:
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
            )
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    return [results[row.account, row.device] for row in rows]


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
        own_or_recorded = by_pair.get((result.account, result.device)) or by_pair.get(
            (result.account, usage_readings.EXTERNAL_DEVICE), []
        )
        found = [(row, reading) for row in own_or_recorded if (reading := row.reading()) is not None]
        used = {
            reading.window: reading.used
            for _, reading in found
            if usage_readings.window_state(reading, now, result.harness) == "ok"
        }
        newest = max(found, key=lambda pair: pair[1].observed_at, default=None)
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
