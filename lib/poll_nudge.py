from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

NUDGE_FILE = ".nudge"
NUDGE_BYTES = 8192
NUDGE_SEEN = 64
_NUDGE_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

NudgeKey = tuple[str, str]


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

