"""The dashboard snapshot built in process from a read-only orch.db.

A build is `orch dashboard snapshot`'s own `collect` at the wall clock, and
it renders every file with `snapshot_text` before it is served, so a read
never renders. The HTTP server also supplies its installed-script status for
the snapshot's health report. orch.db is opened
`mode=ro` with `query_only` (`open_readonly`), and a build writes no file.

The first build runs in the reader's thread, and concurrent first readers
wait on the lock and reuse it. After that a build is kept for `ttl` seconds
after it ends, and a read never waits on a rebuild: the first reader past the
TTL starts one background refresh, and every reader keeps serving the last
build until the refresh swaps in the new one. A failed build logs one line and
keeps serving the last good build until the next attempt, one TTL later; with
no good build yet, `read` raises `SnapshotUnavailable`. Builds share a
`BuildCache`, so only ticket records that changed are redacted and encoded again.

`warm` starts the first build in a background thread, so readers that arrive
during it wait on the lock and reuse it instead of paying for their own.
`close` waits for a running build and stops any build, first or refresh, from
starting after.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from lib import qa_run_detail
from lib.dashboard import (
    RAW_LINE_LIMIT,
    SNAPSHOT_FILES,
    BuildCache,
    DashboardError,
    open_readonly,
    snapshot_text,
)
from lib.dashboard_cli import collect, load_config, poll_log
from lib.health import et

TTL_SECONDS = 3.0
PROG = "dashboard direct"
CYCLE_END = re.compile(
    r"orch poll: cycle end ((\w{3}) (\d{1,2}) (\d{1,2}):(\d\d):(\d\d) ([AP]M) ET)"
)
SCAN_CHUNK = 64 * 1024
QA_DETAIL_CACHE_SECONDS = 60
MAX_QA_DETAIL_CACHE = 64
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def last_cycle_end(lines: Sequence[str], now: float) -> float | None:
    for line in reversed(lines):
        match = CYCLE_END.search(line)
        if match is not None:
            return _eastern(match, now)
    return None


def _eastern(match: re.Match[str], now: float) -> float | None:
    text, month, day, hour, minute, second, half = match.groups()
    if month not in MONTHS:
        return None
    hour24 = int(hour) % 12 + (12 if half == "PM" else 0)
    year = datetime.fromtimestamp(now, tz=timezone.utc).year
    readings = []
    for candidate_year in (year, year - 1):
        try:
            wall = datetime(candidate_year, MONTHS.index(month) + 1, int(day), hour24,
                            int(minute), int(second), tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        readings += [wall + hours * 3600 for hours in (4, 5)]
    fits = [when for when in readings if when <= now and et(when) == text]
    return max(fits, default=None)


class NewestCycleEnd:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._identity: tuple[int, int] | None = None
        self._scanned = 0
        self._line: str | None = None

    def find(self) -> str | None:
        try:
            handle = self.path.open("rb")
        except OSError:
            self._reset(None)
            return None
        with handle:
            info = os.fstat(handle.fileno())
            if (info.st_dev, info.st_ino) != self._identity or info.st_size < self._scanned:
                self._reset((info.st_dev, info.st_ino))
            end = _end_of_last_full_line(handle, self._scanned, info.st_size)
            line = _newest_marker(handle, self._scanned, end)
            if line is not None:
                self._line = line
            self._scanned = end
        return self._line

    def _reset(self, identity: tuple[int, int] | None) -> None:
        self._identity, self._scanned, self._line = identity, 0, None


def _end_of_last_full_line(handle: BinaryIO, start: int, size: int) -> int:
    pos = size
    while pos > start:
        step = min(SCAN_CHUNK, pos - start)
        pos -= step
        handle.seek(pos)
        cut = handle.read(step).rfind(b"\n")
        if cut >= 0:
            return pos + cut + 1
    return start


def _newest_marker(handle: BinaryIO, start: int, end: int) -> str | None:
    pos, carry, overlong = end, b"", False
    while pos > start:
        step = min(SCAN_CHUNK, pos - start)
        pos -= step
        handle.seek(pos)
        pieces = (handle.read(step) + carry).split(b"\n")
        carry = pieces.pop(0) if pos > start else b""
        for index, piece in enumerate(reversed(pieces)):
            if index == 0 and overlong:
                overlong = False
                continue
            line = _marker(piece)
            if line is not None:
                return line
        if len(carry) > RAW_LINE_LIMIT:
            carry, overlong = b"", True
    return None if overlong else _marker(carry)


def _marker(raw: bytes) -> str | None:
    if len(raw) > RAW_LINE_LIMIT:
        return None
    line = raw.decode("utf-8", errors="replace")
    return line if CYCLE_END.search(line) else None


class SnapshotUnavailable(DashboardError):
    pass


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


_REAL_WALL_TIME = time.time


def _wall_time() -> float:
    wall = getattr(time, "time", None)
    return float(wall()) if callable(wall) else _REAL_WALL_TIME()


def _earliest_future(wall_now: float, *deadlines: float | None) -> float | None:
    future = [ts for ts in deadlines if ts is not None and ts > wall_now]
    return min(future) if future else None


def _db_state_matches_detail(detail: dict, db_state: qa_run_detail.DbProofState | None) -> bool:
    if db_state is None or db_state.state != "reported":
        return False
    if (db_state.ruling, db_state.ruled_at) != (detail.get("ruling"), detail.get("ruled_at")):
        return False
    evidence = detail.get("evidence")
    if not isinstance(evidence, dict):
        return True
    if db_state.standing.standing != "current":
        return (
            evidence.get("standing") == db_state.standing.standing
            and evidence.get("current_proof") is False
            and evidence.get("superseded_by_head_short") == db_state.standing.superseded_by_head_short
        )
    return evidence.get("standing") in ("current", "expired")


@dataclass(frozen=True)
class _CachedQaDetail:
    stamp: float
    version: tuple
    detail: dict
    db_state: qa_run_detail.DbProofState
    file_expiry: float | None
    next_expiry: float | None
    mono_expiry: float | None

    def expired(self, mono_now: float, wall_now: float) -> bool:
        if mono_now - self.stamp >= QA_DETAIL_CACHE_SECONDS:
            return True
        if self.next_expiry is not None and wall_now >= self.next_expiry:
            return True
        return self.mono_expiry is not None and mono_now >= self.mono_expiry


class _DbProbe:
    """Long-lived read-only SQLite probe returning (file_id, gen, data_version).

    PRAGMA data_version increments whenever another connection commits. Using a
    SQLite connection instead of raw descriptor reads avoids releasing POSIX
    read locks held by other connections in this process.
    """

    def __init__(self, db: Path) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._probe: tuple[tuple[int, int], sqlite3.Connection, int] | None = None
        self._generation = 0

    def version(self) -> tuple[tuple[int, int], int, int] | None:
        try:
            facts = os.stat(self._db)
        except OSError:
            return None
        identity = (facts.st_dev, facts.st_ino)
        with self._lock:
            try:
                if self._probe is None or self._probe[0] != identity:
                    self._close_unlocked()
                    real = self._db.resolve(strict=True)
                    connection = sqlite3.connect(
                        real.as_uri() + "?mode=ro", uri=True, check_same_thread=False
                    )
                    self._generation += 1
                    self._probe = (identity, connection, self._generation)
                    connection.execute("PRAGMA query_only = ON")
                _, connection, generation = self._probe
                (data_version,) = connection.execute("PRAGMA data_version").fetchone()
            except (OSError, RuntimeError, sqlite3.Error):
                self._close_unlocked()
                return None
        return identity, generation, data_version

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        if self._probe is not None:
            self._probe[1].close()
            self._probe = None


class QaRunDetails:
    def __init__(self, db: Path, evidence_root: Path | None) -> None:
        self._db = db
        self._evidence_root = evidence_root
        self._cache: dict[str, _CachedQaDetail] = {}
        self._cache_lock = threading.Lock()
        self._forgotten = 0
        self._probe = _DbProbe(db)

    def read(self, run_id: str) -> dict | None:
        now = time.monotonic()
        wall_now = _wall_time()
        version = self._db_version()
        with self._cache_lock:
            cached = self._cache.get(run_id)
            forgotten = self._forgotten
        if cached is not None and cached.expired(now, wall_now):
            cached = None
        if cached is not None and version is not None and cached.version == version:
            return cached.detail
        try:
            with contextlib.closing(open_readonly(self._db)) as connection:
                if cached is None:
                    stamp, detail = now, self._read(connection, run_id)
                else:
                    stamp, detail = cached.stamp, cached.detail
                cache_entry: _CachedQaDetail | None = None
                if detail is not None and detail["state"] == "reported":
                    version = self._db_version()
                    db_state = qa_run_detail.db_proof_state(connection, run_id, now=wall_now)
                    if cached is not None:
                        valid = db_state is not None and db_state == cached.db_state
                        file_expiry = cached.file_expiry if valid else None
                    else:
                        valid = _db_state_matches_detail(detail, db_state)
                        file_expiry = (
                            qa_run_detail.next_evidence_expiry(
                                connection, run_id, evidence_root=self._evidence_root, now=wall_now
                            )
                            if valid
                            else None
                        )
                    if not valid:
                        detail = self._read(connection, run_id)
                    elif version is not None and db_state is not None:
                        next_expiry = _earliest_future(wall_now, file_expiry, db_state.retention_expiry)
                        mono_expiry = None if next_expiry is None else now + max(0.0, next_expiry - wall_now)
                        cache_entry = _CachedQaDetail(
                            stamp, version, detail, db_state, file_expiry, next_expiry, mono_expiry
                        )
        except (DashboardError, sqlite3.Error) as exc:
            raise SnapshotUnavailable(f"qa run detail unavailable: {exc}") from None
        with self._cache_lock:
            admitted = time.monotonic()
            admitted_wall = _wall_time()
            self._cache = {
                key: entry
                for key, entry in self._cache.items()
                if key != run_id and not entry.expired(admitted, admitted_wall)
            }
            if (
                cache_entry is not None
                and forgotten == self._forgotten
                and not cache_entry.expired(admitted, admitted_wall)
            ):
                while len(self._cache) >= MAX_QA_DETAIL_CACHE:
                    self._cache.pop(min(self._cache, key=lambda key: self._cache[key].stamp))
                self._cache[run_id] = cache_entry
        return detail

    def forget(self, run_id: str) -> None:
        with self._cache_lock:
            self._forgotten += 1
            self._cache.pop(run_id, None)

    def _read(self, connection: sqlite3.Connection, run_id: str) -> dict | None:
        return qa_run_detail.read_qa_run_detail(
            connection, run_id, evidence_root=self._evidence_root, now=_wall_time()
        )

    def _db_version(self) -> tuple | None:
        return self._probe.version()

    def close(self) -> None:
        self._probe.close()


class DirectSnapshot:
    def __init__(
        self,
        db: Path,
        *,
        log: Path | None = None,
        orch: Path | None = None,
        machines: Path | None = None,
        evals_dir: Path | None = None,
        ttl: float = TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        report: Callable[[str], None] = _stderr,
        script_health: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self._db = db
        self._log = log
        self._orch = orch
        self._machines = machines
        self._evals_dir = evals_dir
        self._ttl = ttl
        self._clock = clock
        self._wall = wall
        self._report = report
        self._script_health = script_health
        self._lock = threading.Lock()
        self._bodies: dict[str, bytes] | None = None
        self._error = "no build yet"
        self._due = float("-inf")
        self._marker: NewestCycleEnd | None = None
        self._cache = BuildCache()
        self._probe = _DbProbe(db)
        self._refresher: threading.Thread | None = None
        self._closed = False

    def warm(self) -> None:
        self._refresher = threading.Thread(
            target=self._warm, name="dashboard-direct-warm", daemon=True
        )
        self._refresher.start()

    def _warm(self) -> None:
        with contextlib.suppress(SnapshotUnavailable):
            self._first_build()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            refresher = self._refresher
        if refresher is not None:
            refresher.join()
        self._probe.close()

    def read(self, name: str) -> bytes | None:
        """A SNAPSHOT_FILES body from the current build; None for any other name."""
        if name not in SNAPSHOT_FILES:
            return None
        bodies = self._bodies or self._first_build()
        if self._clock() >= self._due:
            self._refresh()
        return bodies[name]

    def replay_metadata(self, job_id: str) -> tuple[str, int | float | None] | None:
        try:
            with contextlib.closing(open_readonly(self._db)) as conn:
                rows = conn.execute(
                    "SELECT replay_dir, finished_at FROM job_telemetry WHERE job_id = ? COLLATE BINARY LIMIT 2",
                    (job_id,),
                ).fetchall()
        except (DashboardError, sqlite3.Error, OSError, ValueError):
            return None
        if len(rows) != 1:
            return None
        directory, finished_at = rows[0]
        if not isinstance(directory, str):
            return None
        if finished_at is not None and (
            not isinstance(finished_at, (int, float)) or not math.isfinite(finished_at)
        ):
            return None
        return directory, finished_at

    def qa_run_detail(
        self, run_id: str, *, evidence_root: Path | None = None
    ) -> dict | None:
        """Uncached QA run detail for root-installed servers older than QaRunDetails."""
        try:
            with contextlib.closing(open_readonly(self._db)) as connection:
                return qa_run_detail.read_qa_run_detail(
                    connection, run_id, evidence_root=evidence_root
                )
        except (DashboardError, sqlite3.Error) as exc:
            raise SnapshotUnavailable(f"qa run detail unavailable: {exc}") from None

    def _first_build(self) -> dict[str, bytes]:
        with self._lock:
            if self._bodies is None and not self._closed and self._clock() >= self._due:
                self._rebuild()
            if self._bodies is None:
                raise SnapshotUnavailable(f"dashboard snapshot unavailable: {self._error}")
            return self._bodies

    def _refresh(self) -> None:
        with self._lock:
            if self._closed or self._clock() < self._due:
                return
            self._due = float("inf")
            self._refresher = threading.Thread(
                target=self._rebuild, name="dashboard-direct-refresh", daemon=True
            )
            self._refresher.start()

    def _rebuild(self) -> None:
        try:
            snapshot = self._collect()
            if self._script_health is not None:
                snapshot["health"]["dashboard_http_script"] = self._script_health()
            self._bodies = {
                name: snapshot_text(snapshot, name).encode("utf-8") for name in SNAPSHOT_FILES
            }
        except Exception as exc:
            self._error = " ".join(f"{type(exc).__name__}: {exc}".split())
            kept = "the last good snapshot" if self._bodies is not None else "nothing"
            self._report(f"{PROG}: build failed, serving {kept}: {self._error}")
        self._due = self._clock() + self._ttl

    def _collect(self) -> dict:
        loaded = load_config(self._orch, PROG)
        if loaded is None:
            raise DashboardError("orch.yml did not load")
        config, job_states, poll_seconds, orch = loaded
        now = self._wall()
        log = poll_log(self._db, self._log)
        if self._marker is None or self._marker.path != log:
            self._marker = NewestCycleEnd(log)
        marker = self._marker.find()
        return collect(
            self._db,
            now=now,
            log=log,
            last_cycle_at=None if marker is None else last_cycle_end([marker], now),
            machines=self._machines,
            evals_dir=self._evals_dir,
            refresh_seconds=config.refresh_seconds,
            job_states=job_states,
            poll_seconds=poll_seconds,
            orch=orch,
            cache=self._cache,
            db_version=self._probe.version,
        )
