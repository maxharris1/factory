"""The dashboard snapshot built in process from a read-only orch.db.

A build is `orch dashboard snapshot`'s own `collect` at the wall clock, and
each file is `snapshot_text`, so every body is byte-equal to that command's
file for the same inputs and `now`. orch.db is opened
`mode=ro` with `query_only` (`open_readonly`), and a build writes no file.

A build is kept for `ttl` seconds after it ends. The first reader past that
rebuilds while the others wait on the lock and reuse the result. A failed
rebuild logs one line and keeps serving the last good build until the next
attempt, one TTL later; with no good build yet, `read` raises
`SnapshotUnavailable`.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from lib.dashboard import SNAPSHOT_FILES, DashboardError, read_log_tail, snapshot_text
from lib.dashboard_cli import collect, load_config, poll_log
from lib.health import et

TTL_SECONDS = 3.0
PROG = "dashboard direct"
CYCLE_END = re.compile(
    r"orch poll: cycle end ((\w{3}) (\d{1,2}) (\d{1,2}):(\d\d):(\d\d) ([AP]M) ET)"
)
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


class SnapshotUnavailable(DashboardError):
    pass


@dataclass
class _Build:
    snapshot: dict
    bodies: dict[str, bytes] = field(default_factory=dict)


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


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
        self._lock = threading.Lock()
        self._build: _Build | None = None
        self._error = "no build yet"
        self._due = float("-inf")

    def read(self, name: str) -> bytes | None:
        """A SNAPSHOT_FILES body from the current build; None for any other name."""
        if name not in SNAPSHOT_FILES:
            return None
        with self._lock:
            if self._clock() >= self._due:
                self._rebuild()
            if self._build is None:
                raise SnapshotUnavailable(f"dashboard snapshot unavailable: {self._error}")
            bodies = self._build.bodies
            if name not in bodies:
                bodies[name] = snapshot_text(self._build.snapshot, name).encode("utf-8")
            return bodies[name]

    def _rebuild(self) -> None:
        try:
            self._build = _Build(self._collect())
        except Exception as exc:
            self._error = " ".join(f"{type(exc).__name__}: {exc}".split())
            kept = "the last good snapshot" if self._build is not None else "nothing"
            self._report(f"{PROG}: build failed, serving {kept}: {self._error}")
        self._due = self._clock() + self._ttl

    def _collect(self) -> dict:
        loaded = load_config(self._orch, PROG)
        if loaded is None:
            raise DashboardError("orch.yml did not load")
        config, job_states, poll_seconds, orch = loaded
        now = self._wall()
        log = poll_log(self._db, self._log)
        return collect(
            self._db,
            now=now,
            log=log,
            last_cycle_at=last_cycle_end(read_log_tail(log), now),
            machines=self._machines,
            evals_dir=self._evals_dir,
            refresh_seconds=config.refresh_seconds,
            job_states=job_states,
            poll_seconds=poll_seconds,
            orch=orch,
        )
