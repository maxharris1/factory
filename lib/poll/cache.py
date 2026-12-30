"""GitHub rate pacing, call budgets, read reuse and the poller's SQLite stores."""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypeVar, cast

from lib.dispatch.constants import STOPPED_POLL_SECONDS
from lib.dispatch.cycle_clock import CallKind
from lib.dispatch.types import CIChange, PullReview
from lib.dispatcher import CIResult, Comment
from lib.feeder import FEEDER_TABLE, POLL_TABLE
from lib.feeder.store import NEVER_BEGUN
from lib.intake_risk import INTAKE_RISK_SCHEMA, INTAKE_RISK_TABLE, stored_risk
from lib.main_fix import MAIN_FIX_TABLE


BACKOFF_SECONDS = 300.0
SECONDARY_BACKOFF_SECONDS = 60.0
SECONDARY_BACKOFF_MAX_SECONDS = 300.0
RATE_RESET_GRACE_SECONDS = 5.0
RATE_WINDOW_SECONDS = 3600.0
RATE_SHED_FRACTION = 0.20
RATE_PAUSE_REMAINING = 50
MAX_POLL_INTERVAL_SECONDS = 120.0
LOW_PRIORITY_PHASES = frozenset({"feed", "github-candidates", "ci-board", "factory-reads"})
GH_CALL_TIMEOUT_SECONDS = 20.0
GH_CALL_ATTEMPTS = 3
GH_RETRY_BACKOFF_SECONDS = 2.0
CACHE_REPLAY_SLACK_SECONDS = 2.0
READ_DEADLINE_SECONDS = 30.0
TRACKED_READ_BUDGET_SECONDS = 120.0


POLL_READ_WORKERS = 6


HEAD_READ_IDLE_SECONDS = 12 * STOPPED_POLL_SECONDS
FULL_READ_SECONDS = 600.0
HOLD_INPUT_UNREAD_SECONDS = 600.0
LABEL_EVENTS_TOUCH_SECONDS = 86400.0
LABEL_EVENTS_RETENTION_SECONDS = 90 * 86400.0


_Method = TypeVar("_Method", bound=Callable[..., Any])


@dataclass(frozen=True)
class RateWindow:
    limit: int
    remaining: int
    reset_epoch: float


Account = str | None
LOGIN: Account = None
LOGIN_ONLY_READ_ROUTES: frozenset[str] = frozenset({"GET actions/runners"})
PacingReason = Literal["normal", "stretch", "shed", "pause"]
QuotaState = Literal["normal", "shed", "pause"]


@dataclass(frozen=True)
class Pacing:
    interval_seconds: float
    shed_low_priority: bool
    reason: PacingReason


def quota_state(window: RateWindow | None, wall_now: float) -> QuotaState:
    if window is None or window.reset_epoch <= wall_now:
        return "normal"
    if window.remaining <= RATE_PAUSE_REMAINING:
        return "pause"
    return "shed" if window.remaining < RATE_SHED_FRACTION * window.limit else "normal"


def pace(
    window: RateWindow | None,
    wall_now: float,
    base_interval: float,
    recent_billed: int,
    cycle_seconds: float,
) -> Pacing:
    state = quota_state(window, wall_now)
    if state == "pause":
        return Pacing(MAX_POLL_INTERVAL_SECONDS, True, "pause")
    if window is None or window.reset_epoch <= wall_now:
        return Pacing(base_interval, False, "normal")
    spendable = window.remaining - RATE_PAUSE_REMAINING
    needed = (window.reset_epoch - wall_now) * max(recent_billed, 1) / spendable - cycle_seconds
    interval = min(max(needed, base_interval), MAX_POLL_INTERVAL_SECONDS)
    if state == "shed":
        return Pacing(interval, True, "shed")
    return Pacing(interval, False, "stretch" if interval > base_interval else "normal")


_TTL_PART = re.compile(r"([0-9]+)([hms])")
_TTL = re.compile(r"(?:[0-9]+[hms])+")
_TTL_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0}


class _ReadBudget(threading.local):
    deadline: float | None = None
    spent: bool = False


@dataclass(frozen=True)
class _InFlightCall:
    seq: int
    started_reset: float | None
    started_wall: float


@dataclass(frozen=True)
class _HeaderlessSpend:
    finish_seq: int
    cost: int
    started_reset: float | None
    started_wall: float


@dataclass(frozen=True)
class _ReportedWindow:
    window: RateWindow
    seq: int


class _RepoBusyTime:
    def __init__(self, seconds: float, urgent_seconds: float, clock: Callable[[], float]) -> None:
        self._seconds = seconds
        self._urgent_seconds = urgent_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._busy_seconds: dict[str, float] = {}
        self._in_flight: dict[str, tuple[int, float]] = {}

    def start(self, repo: str, *, urgent: bool = False, carried: float = 0.0) -> float | None:
        with self._lock:
            running, since = self._in_flight.get(repo, (0, 0.0))
            now = self._clock()
            left = self._left(repo, now)
            if left <= 0 and not urgent:
                return None
            self._busy_seconds[repo] = self._busy_seconds.get(repo, 0.0) + carried
            self._in_flight[repo] = (running + 1, since if running else now)
            return now - carried + (self._urgent_seconds if urgent else left)

    def charge(self, repo: str, seconds: float) -> bool:
        with self._lock:
            if self._left(repo, self._clock()) <= 0:
                return False
            self._busy_seconds[repo] = self._busy_seconds.get(repo, 0.0) + seconds
            return True

    def _left(self, repo: str, now: float) -> float:
        running, since = self._in_flight.get(repo, (0, 0.0))
        busy = self._busy_seconds.get(repo, 0.0)
        return self._seconds - busy - (now - since if running else 0.0)

    def stop(self, repo: str) -> None:
        with self._lock:
            running, since = self._in_flight.pop(repo)
            if running > 1:
                self._in_flight[repo] = (running - 1, since)
            else:
                self._busy_seconds[repo] = self._busy_seconds.get(repo, 0.0) + self._clock() - since


def _locked(method: _Method) -> _Method:
    @functools.wraps(method)
    def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return cast(_Method, run)


class IntakeRisks:
    """#195: each ticket's stored risk. Written once from intake and only
    ever raised to high, in the dispatcher database so a restart keeps it."""

    def __init__(self, path: Path | None = None):
        self._connection = sqlite3.connect(
            ":memory:" if path is None else str(path),
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        self._lock = threading.RLock()
        self._connection.execute(INTAKE_RISK_SCHEMA)

    @_locked
    def close(self) -> None:
        self._connection.close()

    @_locked
    def get(self, repo: str, ticket_id: str) -> str | None:
        return stored_risk(self._connection, repo, ticket_id)

    @_locked
    def keep(self, repo: str, ticket_id: str, risk: str) -> str:
        self._connection.execute(
            f"""
            INSERT INTO {INTAKE_RISK_TABLE} (repo, ticket_id, risk) VALUES (?, ?, ?)
            ON CONFLICT (repo, ticket_id) DO UPDATE SET risk = 'high'
            WHERE excluded.risk = 'high'
            """,
            (repo.lower(), ticket_id, risk),
        )
        return self.get(repo, ticket_id) or "high"


class FedPulls:
    def __init__(self, path: Path | None = None):
        self._connection = sqlite3.connect(
            ":memory:" if path is None else str(path),
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        self._lock = threading.RLock()

    @_locked
    def close(self) -> None:
        self._connection.close()

    @_locked
    def get(self, repo: str, identifier: str) -> str | None:
        return self._read("pr_number", repo, identifier)

    @_locked
    def base(self, repo: str, identifier: str) -> str | None:
        # A row kept through a failed listing before its feed began is not a current signal.
        # Tables without the poll record or these columns cannot show that a row was kept.
        retained = "0"
        if {"state", "branch", "seen_at"} <= self._columns() and "at" in self._columns(POLL_TABLE):
            retained = f"{NEVER_BEGUN} AND EXISTS (SELECT 1 FROM {POLL_TABLE} WHERE at > seen_at)"
        return self._read("base_branch", repo, identifier, unless=retained)

    @_locked
    def ticket_base(self, repo: str, ticket_id: str) -> str | None:
        columns = {row[1] for row in self._connection.execute(f"PRAGMA table_info({FEEDER_TABLE})")}
        if "target_source" not in columns:
            return None
        row = self._connection.execute(
            f"SELECT base_branch FROM {FEEDER_TABLE} "
            "WHERE repo = ? AND ticket_id = ? AND target_source = 'ticket'",
            (repo.lower(), ticket_id),
        ).fetchone()
        return None if row is None or row[0] is None else str(row[0])

    @_locked
    def stack_parent(self, repo: str, ticket_id: str) -> tuple[int, str] | None:
        if not {"stack_parent_pr", "stack_parent_branch"} <= self._columns():
            return None
        row = self._connection.execute(
            f"SELECT stack_parent_pr, stack_parent_branch FROM {FEEDER_TABLE} WHERE repo = ? AND ticket_id = ?",
            (repo.lower(), ticket_id),
        ).fetchone()
        return None if row is None or None in row else (int(row[0]), str(row[1]))

    @_locked
    def retarget_at(self, repo: str, ticket_id: str) -> float | None:
        if "retarget_at" not in self._columns():
            return None
        row = self._connection.execute(
            f"SELECT retarget_at FROM {FEEDER_TABLE} WHERE repo = ? AND ticket_id = ?",
            (repo.lower(), ticket_id),
        ).fetchone()
        return None if row is None or row[0] is None else float(row[0])

    @_locked
    def main_fix(self, repo: str, ticket_id: str) -> bool:
        if not {"repo", "issue", "ticket_id"} <= self._columns():
            return False
        if not {"repo", "issue"} <= self._columns(MAIN_FIX_TABLE):
            return False
        row = self._connection.execute(
            f"SELECT 1 FROM {FEEDER_TABLE} AS item JOIN {MAIN_FIX_TABLE} AS fix "
            "ON fix.repo = item.repo AND CAST(fix.issue AS TEXT) = item.issue "
            "WHERE item.repo = ? AND item.ticket_id = ?",
            (repo.lower(), ticket_id),
        ).fetchone()
        return row is not None

    def _columns(self, table: str = FEEDER_TABLE) -> set[str]:
        return {row[1] for row in self._connection.execute(f"PRAGMA table_info({table})")}

    def _read(self, column: str, repo: str, identifier: str, *, unless: str = "0") -> str | None:
        if column not in self._columns():
            return None
        row = self._connection.execute(
            f"SELECT {column} FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ? AND NOT ({unless})",
            (repo.lower(), identifier),
        ).fetchone()
        return None if row is None or row[0] is None else str(row[0])


class GhCacheExpiries:
    def __init__(self, path: Path | None = None):
        self._connection = sqlite3.connect(
            ":memory:" if path is None else str(path),
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        self._lock = threading.RLock()
        self._entries_lock = threading.Lock()
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS gh_cache_expiry (key TEXT PRIMARY KEY, expiry REAL NOT NULL)"
        )
        self._entries: dict[str, float] = dict(
            self._connection.execute("SELECT key, expiry FROM gh_cache_expiry").fetchall()
        )

    @_locked
    def close(self) -> None:
        self._connection.close()

    def replays(self, key: tuple[str, ...], now: float) -> bool:
        encoded = json.dumps(key)
        with self._entries_lock:
            expiry = self._entries.get(encoded)
        return expiry is not None and expiry > now

    def keep(self, key: tuple[str, ...], expiry: float, now: float) -> None:
        encoded = json.dumps(key)
        with self._entries_lock:
            expired = [stored for stored, exp in self._entries.items() if exp <= now]
            for stored in expired:
                del self._entries[stored]
            previous = self._entries.get(encoded)
            self._entries[encoded] = expiry if previous is None else max(previous, expiry)
        with self._lock:
            self._connection.execute("DELETE FROM gh_cache_expiry WHERE expiry <= ?", (now,))
            self._connection.execute(
                "INSERT INTO gh_cache_expiry (key, expiry) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET expiry = MAX(expiry, excluded.expiry)",
                (encoded, expiry),
            )


_ALL_CHECKS = ""


def _dated(
    stored: Mapping[str, float | None], wanted: Sequence[str], added_at: float | None = None
) -> tuple[CIChange, ...]:
    return tuple(
        CIChange("required-set", at, () if glob == _ALL_CHECKS else (glob,))
        for glob in wanted
        if (at := stored.get(glob, added_at)) is not None
    )


class RequiredGlobs:
    def __init__(self, path: Path | None = None):
        self._connection = sqlite3.connect(
            ":memory:" if path is None else str(path),
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        self._lock = threading.RLock()
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS ci_required_bases (repo TEXT, base TEXT, PRIMARY KEY (repo, base))"
        )
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS ci_required_globs "
            "(repo TEXT, base TEXT, glob TEXT, added_at REAL, PRIMARY KEY (repo, base, glob))"
        )

    @_locked
    def close(self) -> None:
        self._connection.close()

    @_locked
    def observe(
        self, repo: str, base: str, globs: Sequence[str], now: float
    ) -> tuple[CIChange, ...]:
        repo = repo.lower()
        wanted = tuple(dict.fromkeys(globs)) or (_ALL_CHECKS,)
        stored = self._stored(repo, base)
        if stored is not None and set(stored) == set(wanted):
            return _dated(stored, wanted)
        connection = self._connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            stored = self._stored(repo, base)
            added_at = None if stored is None else now
            stored = stored or {}
            connection.execute(
                "INSERT OR IGNORE INTO ci_required_bases (repo, base) VALUES (?, ?)", (repo, base)
            )
            connection.executemany(
                "DELETE FROM ci_required_globs WHERE repo = ? AND base = ? AND glob = ?",
                [(repo, base, glob) for glob in stored if glob not in wanted],
            )
            connection.executemany(
                "INSERT INTO ci_required_globs (repo, base, glob, added_at) VALUES (?, ?, ?, ?)",
                [(repo, base, glob, added_at) for glob in wanted if glob not in stored],
            )
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        return _dated(stored, wanted, added_at)

    def _stored(self, repo: str, base: str) -> dict[str, float | None] | None:
        if (
            self._connection.execute(
                "SELECT 1 FROM ci_required_bases WHERE repo = ? AND base = ?", (repo, base)
            ).fetchone()
            is None
        ):
            return None
        return dict(
            self._connection.execute(
                "SELECT glob, added_at FROM ci_required_globs WHERE repo = ? AND base = ?",
                (repo, base),
            ).fetchall()
        )


class LabelEventsSeen:
    """The ids of every label event read for a PR. GitHub never takes an
    event back, so a list without a known id is not the whole list."""

    def __init__(self, path: Path | None = None):
        self._connection = sqlite3.connect(
            ":memory:" if path is None else str(path),
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        self._lock = threading.RLock()
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS label_events_seen "
            "(repo TEXT, number TEXT, event_id TEXT, read_at REAL NOT NULL, missing_since REAL, "
            "PRIMARY KEY (repo, number, event_id))"
        )

    @_locked
    def close(self) -> None:
        self._connection.close()

    @_locked
    def observe(self, repo: str, number: str, ids: Collection[str], now: float) -> float | None:
        """Remember ids; when the last known event missing from them went missing."""
        repo = repo.lower()
        stored = {
            event_id: (read_at, missing_since)
            for event_id, read_at, missing_since in self._connection.execute(
                "SELECT event_id, read_at, missing_since FROM label_events_seen WHERE repo = ? AND number = ?",
                (repo, number),
            )
        }
        missing = {event_id: since for event_id, (_, since) in stored.items() if event_id not in ids}
        if (
            any(event_id not in stored or stored[event_id][1] is not None for event_id in ids)
            or None in missing.values()
            or any(now - read_at >= LABEL_EVENTS_TOUCH_SECONDS for read_at, _ in stored.values())
        ):
            self._write(repo, number, ids, missing, now)
        return max((now if since is None else since for since in missing.values()), default=None)

    def _write(
        self, repo: str, number: str, ids: Collection[str], missing: Collection[str], now: float
    ) -> None:
        connection = self._connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.executemany(
                "INSERT INTO label_events_seen (repo, number, event_id, read_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (repo, number, event_id) DO UPDATE SET missing_since = NULL",
                [(repo, number, event_id, now) for event_id in ids],
            )
            connection.executemany(
                "UPDATE label_events_seen SET missing_since = ? "
                "WHERE repo = ? AND number = ? AND event_id = ? AND missing_since IS NULL",
                [(now, repo, number, event_id) for event_id in missing],
            )
            connection.execute(
                "UPDATE label_events_seen SET read_at = ? WHERE repo = ? AND number = ?", (now, repo, number)
            )
            connection.execute(
                "DELETE FROM label_events_seen WHERE read_at < ?", (now - LABEL_EVENTS_RETENTION_SECONDS,)
            )
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


class LastRead(NamedTuple):
    probe_before_read: str | None
    read_at: float
    pull: dict[str, Any]
    comments: tuple[Comment, ...]
    ci: CIResult
    hold_inputs: dict[str, Any]
    reviews: tuple[PullReview, ...] = ()
    required_checks: tuple[str, ...] = ()


def reusable(last: LastRead | None, probed: str | None, now: float) -> bool:
    return (
        last is not None
        and probed is not None
        and probed == last.probe_before_read
        and now - last.read_at < FULL_READ_SECONDS
    )


def _dated_replay(headers: Mapping[str, str], started_wall: float, replayed: bool) -> bool:
    try:
        sent = parsedate_to_datetime(headers["date"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return replayed
    return sent < started_wall - CACHE_REPLAY_SLACK_SECONDS


def _call_kind(route: str, status: int | None, replayed: bool) -> CallKind:
    if route.endswith(" graphql"):
        return "graphql"
    if replayed:
        return "cached"
    return "304" if status == 304 else "billed"


def _gh_cache_key(argv: Sequence[str]) -> tuple[tuple[str, ...], float] | None:
    """gh keys its cache on the request alone, ignoring --include and If-None-Match."""
    if "--cache" not in argv:
        return None
    key: list[str] = []
    ttl = None
    index = 0
    while index < len(argv):
        part = argv[index]
        value = argv[index + 1] if index + 1 < len(argv) else ""
        if part == "--cache":
            ttl = _cache_ttl(value)
            index += 2
        elif part == "-H" and value.lower().startswith("if-none-match:"):
            index += 2
        else:
            if part != "--include":
                key.append(part)
            index += 1
    return None if ttl is None else (tuple(key), ttl)


def _cache_ttl(text: str) -> float | None:
    if not _TTL.fullmatch(text):
        return None
    return sum(int(amount) * _TTL_UNIT_SECONDS[unit] for amount, unit in _TTL_PART.findall(text))


def _rate_window(limit: object, remaining: object, reset: object) -> RateWindow | None:
    try:
        return RateWindow(int(limit), int(remaining), float(int(reset)))
    except (TypeError, ValueError):
        return None


def _cross_reset_ambiguous(
    started_reset: float | None,
    started_wall: float,
    target: RateWindow,
    now: float,
) -> bool:
    if started_reset is not None:
        return started_reset < target.reset_epoch
    return started_wall <= target.reset_epoch - RATE_WINDOW_SECONDS or started_wall < now


def _retry_after_seconds(headers: Mapping[str, str]) -> float:
    value = next(
        (
            header_value
            for name, header_value in headers.items()
            if name.lower() == "retry-after"
        ),
        None,
    )
    if value is None:
        return BACKOFF_SECONDS
    try:
        return max(0.0, float(value))
    except ValueError:
        return BACKOFF_SECONDS
