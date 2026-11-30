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

import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from lib.dashboard import SNAPSHOT_FILES, DashboardError, snapshot_text
from lib.dashboard_cli import collect, load_config

TTL_SECONDS = 3.0
PROG = "dashboard direct"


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
        build = self._current()
        body = build.bodies.get(name)
        if body is None:
            body = build.bodies[name] = snapshot_text(build.snapshot, name).encode("utf-8")
        return body

    def _current(self) -> _Build:
        with self._lock:
            if self._clock() >= self._due:
                self._rebuild()
            if self._build is None:
                raise SnapshotUnavailable(f"dashboard snapshot unavailable: {self._error}")
            return self._build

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
        return collect(
            self._db,
            now=self._wall(),
            log=self._log,
            machines=self._machines,
            evals_dir=self._evals_dir,
            refresh_seconds=config.refresh_seconds,
            job_states=job_states,
            poll_seconds=poll_seconds,
            orch=orch,
        )
