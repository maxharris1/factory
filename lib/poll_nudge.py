from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from lib.dispatch.constants import HARNESS_WORK

NUDGE_FILE = ".nudge"
NUDGE_BYTES = 8192
NUDGE_SEEN = 64
_NUDGE_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

NudgeKey = tuple[str, str]

# Covers a poll cycle plus a finish that waited on the write lock: finished_at
# is stamped before the lock, so rows can commit out of finished_at order.
FINISHED_WINDOW_SECONDS = 900.0
# `+state` keeps SQLite on idx_jobs_finished_at: nearly every job is done.
# Grok wakes and QA jobs are left to the full cycle: the check that a handoff
# comment is on the early read covers harness work only.
FINISHED_JOBS = f"""
    SELECT id, lower(repo), ticket_id, finished_at FROM jobs
    WHERE finished_at >= ? AND +state = 'done' AND {HARNESS_WORK}
      AND NOT EXISTS (
          SELECT 1 FROM job_events AS event
          WHERE event.job_id = jobs.id
            AND event.event IN ('handoff-verified', 'handoff-unverified')
      )
    ORDER BY finished_at, id
"""


class NudgeReader:
    """The dashboard's `.nudge` hints (#3906). The poller has only group read
    on the settings spool and cannot unlink a hint, so it remembers the
    (repo, ticket_id, at) hints it has taken. The first take only fills that
    memory: hints from before a restart start no re-read.
    """

    def __init__(self, spool: Path):
        self.path = spool / NUDGE_FILE
        self._seen: dict[tuple[str, str, str], None] = {}
        self._primed = False

    def take(self) -> tuple[NudgeKey, ...]:
        fresh = [hint for hint in self._read() if hint not in self._seen]
        self._seen.update(dict.fromkeys(fresh))
        for old in list(self._seen)[: max(0, len(self._seen) - NUDGE_SEEN)]:
            del self._seen[old]
        if not self._primed:
            self._primed = True
            return ()
        return tuple(dict.fromkeys((repo.lower(), ticket_id) for repo, ticket_id, _ in fresh))

    def _read(self) -> list[tuple[str, str, str]]:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return []
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return []
            data = os.read(fd, NUDGE_BYTES + 1)
        except OSError:
            return []
        finally:
            os.close(fd)
        try:
            hints = json.loads(data) if len(data) <= NUDGE_BYTES else None
        except ValueError:
            return []
        if not isinstance(hints, list):
            return []
        return [
            (hint["repo"], hint["ticket_id"], hint["at"])
            for hint in hints
            if isinstance(hint, dict)
            and isinstance(hint.get("repo"), str) and _NUDGE_REPO.fullmatch(hint["repo"])
            and isinstance(hint.get("ticket_id"), str) and 0 < len(hint["ticket_id"]) <= 64
            and isinstance(hint.get("at"), str)
        ]



class FinishedReader:
    """The tickets whose harness job became done since the last take, from orch.db.

    The jobs row is the signal, so every way a job finishes is seen and a
    writer needs no second channel. Jobs done before this reader was made are
    the first cycle's work, and a job the cycle already verified is not read
    again. Each take opens the database anew, so a restored orch.db is read
    and nothing is left open. A failed read returns nothing: the next take or
    full cycle has it.
    """

    def __init__(self, database: Path, clock: Callable[[], float] = time.time):
        self._uri = f"{database.resolve().as_uri()}?mode=ro"
        self._clock = clock
        self._since = clock()
        self._seen: dict[str, float] = {}

    def take(self) -> tuple[NudgeKey, ...]:
        after = max(self._since, self._clock() - FINISHED_WINDOW_SECONDS)
        try:
            with closing(sqlite3.connect(self._uri, uri=True, timeout=1.0)) as connection:
                rows = connection.execute(FINISHED_JOBS, (after,)).fetchall()
        except sqlite3.Error:
            return ()
        fresh = [row for row in rows if row[0] not in self._seen]
        self._seen = {job: at for job, at in self._seen.items() if at >= after}
        self._seen.update((row[0], row[3]) for row in fresh)
        return tuple(dict.fromkeys((row[1], row[2]) for row in fresh))
