"""`orch cleanup` (issue #928): delete finished job checkouts on every device.

A placed job's checkout is `<workdir_root>/jobs/<job-id>/` on its device.
Its log, handoff and exit code live beside it in `jobs/<job-id>.run/`, with
`jobs/<job-id>.launched` and `jobs/<job-id>.brief.md`; telemetry and
transcripts are never under the work root.

The orch host decides and the device acts. `orch cleanup run` reads orch.db
once and names the finished jobs: done, failed or cancelled before the
cutoff (now minus the grace period), except a failed job whose ticket still
has a queued or running job (a retry may still need it). It sends that list
to every device target over ssh. `orch cleanup device` then moves each
named folder aside to `<job-id>.cleanup` unless `_live_reason`, a held lock
or a `jobs-kept/` on another device keeps it. The host reads orch.db again
and confirms only the ids still finished, so a job requeued and claimed
since the first read is moved back. For each confirmed folder the device
renames `<job-id>.cleanup` to `<job-id>.gone`, the commit point, then moves
its logs, results and worker records with the `.run/`, `.brief.md` and
`.launched` beside it to `jobs-kept/<job-id>/` (lib/job_leftovers.py),
deletes `.claimed`, the `.tmp` temp dir and the folder, and writes
`kept.json` last. Each HOLD and FINISH then prunes `jobs-kept/` to the
KEPT_KEEP newest archives of each bot the plan names, none older than
KEPT_MAX_AGE_SECONDS, apart from archives that hold saved work, which stay
WORK_MAX_AGE_SECONDS and have a cap of their own: a pass names each one that
cap drops. A HOLD also deletes the `.tmp` temp dir of a finished
job whose folder is gone. A folder
that is a dead owner's worktree has its uncommitted work saved as
`jobs-kept/<job-id>/worktree.patch` and its unpushed commits pinned as
`refs/orch-kept/<job-id>` just before that rename, and its `<job-id>.json`
record is retired with the folder. A placed job's own checkout has both saved
there as files, its commits as `unpushed.bundle` (lib/job_leftovers.py says how
to restore them), and a folder whose work cannot be saved is put back and
reported kept with the error. A record with no folder whose owner is
gone is retired the same way. Once nothing else of a job is left under
`jobs/`, its `.lock` is unlinked last, while still held, when the host's
plan says `unlink_lock`; a holder that waited on it relocks the new file. A
plan from an older host leaves the `.lock`. A `<job-id>.gone` already
there puts the folder back with an error. `_CLAIM` only ever restores
`.cleanup`, never `.gone`, so the next HOLD first finishes every
`<job-id>.gone` and pending `kept.json.tmp` under the root it was sent
to. It archives the siblings and deletes `.claimed` only while the host
still names the job finished, nothing claimed it since and no later
`<job-id>` or `<job-id>.cleanup` checkout exists; otherwise it finishes
only the `.gone` tree and leaves the siblings to the later run and its own
guards. A device that cannot scan for processes of this user with a cwd,
executable, open file or mapped file in a folder removes nothing. A process
of this user whose cwd or open files the scan cannot read (a non-dumpable
one: ssh, an agent, a sandboxed shell) could be in any job folder. So while one lives, every
folder is kept as held-open.

The runner's checkout and start claim the job first under `flock` on
`jobs/<job-id>.lock` (or `python3` with `fcntl.flock` when `flock` is
absent): they touch `jobs/<job-id>.claimed` and move a set-aside folder back
(lib/remote.py `_CLAIM`). Each move aside and each archive here holds the
same lock. A device whose login PATH has neither `flock` nor a working
`python3` (`fcntl`) claims unlocked, so it removes nothing. A folder the
host did not name is never touched; the host labels each one live, recent,
retry-held or unknown.

`orch cleanup run --bot <bot>` sweeps only the jobs that bot received, on
that bot's targets, after a default 10 minute grace. Its plan names every id
the bot owns, so on a work root several bots share the device leaves the rest
alone. It holds a flock on `cleanup-<bot>.lock` beside orch.db for the whole
pass, and exits 75 at once when another pass for that bot holds it. A pass
that exits non-zero ends its output with one `orch cleanup run: failed:` line
naming the first failing target, or the exception after its traceback. A folder
an error has kept STUCK_AFTER_SECONDS after its job finished fails the pass the
same way, so the bot's waiter raises its `cleanup-failing` row (lib/waiter.py)
naming the oldest such folder and the error, until the folder is dealt with. A
pass in which every job it tried to clean up failed with an unexpected exception
fails at once: the fault is likely the pass's own.

`orch cleanup run --backlog --root [LOGIN@]DEVICE:PATH` (issue #1766) sweeps a
work root DEVICE no longer lists in machines.yml with the same backlog plan,
once per ssh login the device lists (or once as LOGIN). Its device steps get
`--owner-guard`: a job with any entry under `jobs/` another user owns is left
alone, and kept `not-owner` when the step would otherwise look at it. Old
`jobs-kept/` archives are pruned only when that folder is no symlink and this
user owns it. A root without `jobs/` fails that target.

`expire_replays` names each bot replay (a `job_telemetry` row with a
`replay_dir` and no `parent_job_id`) whose row and job finished before
`ORCH_REPLAY_RETENTION_DAYS` (default 14), and each orchestrator wake
attempt (a row whose `parent_job_id` names the wake) whose row finished
before it, with the bytes of its old `stream.jsonl` and `stream.jsonl.1`.
Every attempt of a wake is kept `wake-active` while the wake's
`driver_inbox.pull_state` is queued, claimed or acked. It walks to the
home without following symlinks. It keeps the replay `unsafe-path` when a component is a
symlink or no directory or a generation is not a single-link regular file,
`not-owner` when another user owns the home or a generation, and
`young-generation` when every generation present is newer than the cutoff.
`--dry-run` reads an idle WAL orch.db without creating `-wal` or `-shm`. While another
connection holds the database open, SQLite may update the read marks in the
existing `-shm`; the database and `-wal` bytes stay unchanged.

`orch cleanup run --bot` and `--backlog` run that sweep after the device
lines, under the `--bot` flock. They run it even with no device targets.
`--root` never runs it. `--bot` sweeps only that bot's own replays. Wake
attempts are swept only by `--backlog` and `orch prune run`
(lib/wsl_prune.py), at `<orch.db dir>/telemetry-orchestrator/<run-id>` or
`$ORCH_REPLAY_ROOT/orchestrator/<run-id>`. Each bot account's waiter runs a
`--bot` pass every 15 minutes with `--state-dir` naming its state dir. The
account that runs `orch wait orchestrator --autostart` runs `orch prune run`
daily with the same `ORCH_REPLAY_ROOT`, so the wake homes are its own. That
daily pass knows only its own account's waiter state dirs, so another bot
account's replay is `unsafe-path` at that account's own waiter home,
`cannot-scan` behind a directory this account cannot traverse, and
`not-owner` only at a home it recognizes and reaches that another account
owns; each stays for its own account's 15-minute `--bot` pass. The sweep keeps 14 days of
replays unless `ORCH_REPLAY_RETENTION_DAYS` says otherwise. It accepts a replay home only
at `<orch.db dir>/telemetry-<bot>/<id>`, at `<state>/jobs/<id>` for the
waiter's default state dir (`~/.local/state/factory/waiter-<bot>`) and for
each `--state-dir`, or at `$ORCH_REPLAY_ROOT/<bot>/<id>` when the producer
accepts that root.

A real pass reads each named replay's row again under a write lock. A busy
database keeps it `db-locked`. A row that changed since the first read (a
requeued job, a reclaimed wake, a new `finished_at`, a moved `replay_dir`)
keeps it `changed`.
It removes each old generation and leaves a young one. Once neither
generation is left it sets that row's `replay_dir` to NULL, only while it
still names the same folder, and removes the job folder when it is a
dedicated `$ORCH_REPLAY_ROOT` home left empty. `events.jsonl*`, `run.log`
and `brief.md` stay, and it writes no other column. `--dry-run` only reports what a real pass would remove. It
deletes no file and writes no row.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import math
import os
import posixpath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import TextIO

from lib import health, job_leftovers, remote, scratch, telemetry, worktrees
from lib.device_deploy import PROBE_JOB, Target, targets
from lib.job_leftovers import GONE, WORKER_RECORD, disk_bytes
from lib.remote import (
    PICK_PYTHON,
    SSH_UNREACHABLE,
    CaptureTransport,
    RemoteError,
    RemoteTarget,
    SshTransport,
    _login,
    _marked,
    ssh_argv,
)
from lib.wait import BUSY_TIMEOUT_SECONDS, OWNING_BOTS, is_locked

DEFAULT_GRACE_HOURS = 6.0
BOT_GRACE_MINUTES = 10
TIMEOUT_SECONDS = 3600.0
STUCK_AFTER_SECONDS = 3 * 24 * 3600.0
UNEXPECTED = "error: unexpected "
MARK = "orch-cleanup:"
FINISHED = ("done", "failed", "cancelled")
ACTIVE = ("queued", "running")
LIVE = "live"
RECENT = "recent"
BAD_FINISHED_AT = "bad-finished-at"
RETRY_HELD = "retry-held"
UNKNOWN = "unknown"
NOT_NAMED = "not-finished"
HELD_OPEN = "held-open"
CANNOT_SCAN = "cannot-scan"
CANNOT_LOCK = "cannot-lock"
LOCK_HELD = "lock-held"
CLAIMED_SINCE = "claimed-since"
WORKTREE_RECORD = "worktree-record"
WORKTREE_OWNER_LIVE = "worktree-owner-live"
WORKER_LIVE = "worker-live"
WORKER_UNSURE = "worker-unsure"
NOT_OWNER = "not-owner"
HOLD = "hold"
FINISH = "finish"
SET_ASIDE = ".cleanup"
CLAIMED = ".claimed"
LAUNCHED = ".launched"
LOCK = ".lock"
PROC = Path("/proc")
SSH_SESSION = frozenset({"sshd", "sshd-session", "systemd", "(sd-pam)"})

_JOB_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_TAG = re.compile(r"[0-9a-f]{32}")
_RECORD_TAG = re.compile(rf"{re.escape(WORKER_RECORD)}-([0-9a-f]{{32}})\.")


class Unreadable(Enum):
    VALUE = "unreadable"


UNREADABLE = Unreadable.VALUE


@dataclass(frozen=True)
class JobRow:
    id: str
    repo: str
    ticket_id: str
    state: str
    finished_at: float | None | Unreadable
    recipient: str
    failure_handled: bool = True


def keep_reason(job: JobRow, ticket_active: bool, cutoff: float) -> str | None:
    if job.state not in FINISHED:
        return LIVE
    if job.finished_at is UNREADABLE:
        return BAD_FINISHED_AT
    if job.finished_at is None or job.finished_at >= cutoff:
        return RECENT
    if job.state == "failed" and (ticket_active or not job.failure_handled):
        return RETRY_HELD
    return None


def keep_reasons(jobs: Iterable[JobRow], cutoff: float) -> dict[str, str | None]:
    rows = list(jobs)
    active = {(row.repo.lower(), row.ticket_id) for row in rows if row.state in ACTIVE}
    return {
        row.id: keep_reason(row, (row.repo.lower(), row.ticket_id) in active, cutoff)
        for row in rows
    }


def _finish_time(value: object) -> float | None | Unreadable:
    if value is None:
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return UNREADABLE


REPLAY_RETENTION_ENV = "ORCH_REPLAY_RETENTION_DAYS"
DEFAULT_REPLAY_DAYS = 14.0
WAKE_ACTIVE = "wake-active"
ACTIVE_WAKE_STATES = frozenset({"queued", "claimed", "acked"})


@dataclass(frozen=True)
class ReplayRow:
    job_id: str
    bot: str
    replay_dir: str
    finished_at: float | None | Unreadable
    job: JobRow | None
    parent_job_id: str | None = None
    wake_state: str | None = None


@dataclass(frozen=True)
class ReplayHome:
    path: Path
    dedicated: bool


@dataclass(frozen=True)
class ReplayReport:
    removed: dict[str, int] = field(default_factory=dict)
    kept: dict[str, str] = field(default_factory=dict)
    failed: str | None = None


def replay_cutoff(now: float, environ: Mapping[str, str]) -> float:
    raw = environ.get(REPLAY_RETENTION_ENV, "")
    if raw == "":
        return now - DEFAULT_REPLAY_DAYS * 86400
    try:
        days = float(raw)
    except ValueError:
        days = math.nan
    if not (math.isfinite(days) and days > 0 and math.isfinite(days * 86400)):
        raise ValueError(f"{REPLAY_RETENTION_ENV} must be a positive number of days, not {raw!r}")
    return now - days * 86400


def _age_reason(finished_at: float | None | Unreadable, cutoff: float) -> str | None:
    if finished_at is UNREADABLE or (finished_at is not None and not math.isfinite(finished_at)):
        return BAD_FINISHED_AT
    if finished_at is None or finished_at >= cutoff:
        return RECENT
    return None


def replay_keep_reason(row: ReplayRow, cutoff: float) -> str | None:
    reason = _age_reason(row.finished_at, cutoff)
    if reason is not None:
        return reason
    if row.parent_job_id is not None:
        return WAKE_ACTIVE if row.wake_state in ACTIVE_WAKE_STATES else None
    if row.job is None:
        return UNKNOWN
    if row.job.state not in FINISHED:
        return LIVE
    return _age_reason(row.job.finished_at, cutoff)


def _normalized(path: str) -> bool:
    return (path.startswith("/") and not path.startswith("//") and "\0" not in path
            and path == posixpath.normpath(path))


def replay_target(row: ReplayRow, db: Path, environ: Mapping[str, str]) -> telemetry.ReplayTarget:
    return telemetry.replay_target(row.job_id, row.bot, telemetry.state_dir(row.job_id, row.bot, db, {}), environ)


def replay_homes(row: ReplayRow, db: Path, shared: telemetry.ReplayTarget,
                 state_dirs: Sequence[Path]) -> tuple[ReplayHome, ...]:
    if not (_normalized(row.replay_dir) and _JOB_ID.fullmatch(row.job_id)
            and telemetry._REPLAY_NAME.fullmatch(row.bot)):
        return ()
    private = telemetry.state_dir(row.job_id, row.bot, db, {})
    candidates = [(str(private), False), *((str(state / "jobs" / row.job_id), False) for state in state_dirs)]
    if (shared.shared_root and shared.refused is None
            and shared.directory == Path(shared.shared_root, row.bot, row.job_id)):
        candidates.append((str(shared.directory), True))
    return tuple(ReplayHome(Path(path), dedicated) for path, dedicated in candidates
                 if _normalized(path) and path == row.replay_dir)


def _job_rows(connection: sqlite3.Connection) -> list[JobRow]:
    return [
        JobRow(id, repo, ticket, state, _finish_time(finished_at), recipient, bool(handled))
        for id, repo, ticket, state, finished_at, recipient, handled in connection.execute(
            "SELECT id, repo, ticket_id, state, finished_at, recipient, failure_handled"
            " FROM jobs"
        )
    ]


def read_jobs(db: Path) -> list[JobRow]:
    return health._read_orch_ro(db, _job_rows)


GENERATIONS = (telemetry.REPLAY_LOG_NAME, telemetry.REPLAY_LOG_NAME + ".1")
UNSAFE_PATH = "unsafe-path"
YOUNG_GENERATION = "young-generation"
YOUNG = "young"
CHANGED = "changed"
DB_LOCKED = "db-locked"
REPLAY_BUSY_SECONDS = BUSY_TIMEOUT_SECONDS
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def generation_reason(info: os.stat_result, euid: int, cutoff: float) -> str | None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return UNSAFE_PATH
    if info.st_uid != euid:
        return NOT_OWNER
    if info.st_mtime >= cutoff:
        return YOUNG
    return None


def _replay_rows(connection: sqlite3.Connection, bot: str | None,
                 job_id: str | None = None) -> list[ReplayRow]:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(job_telemetry)")}
    if not {"replay_dir", "parent_job_id"} <= columns:
        return []
    inbox = "pull_state" in {row[1] for row in connection.execute("PRAGMA table_info(driver_inbox)")}
    query = ("SELECT t.job_id, t.bot, t.replay_dir, t.finished_at, t.parent_job_id,"
             + (" i.pull_state," if inbox else " NULL,") +
             " j.id, j.repo, j.ticket_id, j.state, j.finished_at, j.recipient, j.failure_handled"
             " FROM job_telemetry t LEFT JOIN jobs j ON t.parent_job_id IS NULL AND j.id = t.job_id"
             + (" LEFT JOIN driver_inbox i ON t.parent_job_id IS NOT NULL AND i.job_id = t.parent_job_id"
                if inbox else "")
             + " WHERE t.replay_dir IS NOT NULL")
    params = []
    if bot is not None:
        query += " AND t.parent_job_id IS NULL AND t.bot = ?"
        params.append(bot)
    if job_id is not None:
        query += " AND t.job_id = ?"
        params.append(job_id)
    return [
        ReplayRow(job_id, row_bot, replay_dir, _finish_time(finished_at),
                  None if id is None else JobRow(id, repo, ticket, state, _finish_time(job_finished),
                                                 recipient, bool(handled)),
                  parent, wake_state)
        for (job_id, row_bot, replay_dir, finished_at, parent, wake_state,
             id, repo, ticket, state, job_finished, recipient, handled) in connection.execute(query, params)
    ]


def _open_home(path: Path, euid: int, fds: ExitStack) -> tuple[int, int] | str | None:
    try:
        parent = fd = os.open("/", _DIRECTORY)
        fds.callback(os.close, fd)
        for part in path.parts[1:]:
            parent, fd = fd, os.open(part, _DIRECTORY, dir_fd=fd)
            fds.callback(os.close, fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return UNSAFE_PATH if exc.errno in (errno.ELOOP, errno.ENOTDIR) else CANNOT_SCAN
    return NOT_OWNER if os.fstat(fd).st_uid != euid else (parent, fd)


def _generations(fd: int, euid: int, cutoff: float) -> list[tuple[str, int, str | None]]:
    present = []
    for name in GENERATIONS:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            present.append((name, 0, CANNOT_SCAN))
            continue
        present.append((name, info.st_size, generation_reason(info, euid, cutoff)))
    return present


def _nothing_old(found: list[tuple[str, int, str | None]]) -> str | None:
    reasons = [reason for _, _, reason in found]
    if not reasons or None in reasons:
        return None
    return next((reason for reason in reasons if reason != YOUNG), YOUNG_GENERATION)


def _replay_outcome(home: Path, euid: int, cutoff: float) -> int | str:
    with ExitStack() as fds:
        opened = _open_home(home, euid, fds)
        if opened is None:
            return 0
        if isinstance(opened, str):
            return opened
        found = _generations(opened[1], euid, cutoff)
        return _nothing_old(found) or sum(size for _, size, reason in found if reason is None)


def _expire_locked(connection: sqlite3.Connection, row: ReplayRow, home: ReplayHome,
                   euid: int, cutoff: float) -> int | str:
    if _replay_rows(connection, None, row.job_id) != [row]:
        return CHANGED
    with ExitStack() as fds:
        opened = _open_home(home.path, euid, fds)
        if isinstance(opened, str):
            return opened
        found = [] if opened is None else _generations(opened[1], euid, cutoff)
        kept = _nothing_old(found)
        if kept is not None:
            return kept
        removed = 0
        for name, size, reason in found:
            if reason is None:
                try:
                    os.unlink(name, dir_fd=opened[1])
                except FileNotFoundError:
                    continue
                removed += size
        if all(reason is None for _, _, reason in found):
            connection.execute("UPDATE job_telemetry SET replay_dir = NULL WHERE job_id = ? AND replay_dir = ?",
                               (row.job_id, row.replay_dir))
            if home.dedicated and opened is not None:
                try:
                    os.rmdir(home.path.name, dir_fd=opened[0])
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                        raise
        return removed


def _expire_row(connection: sqlite3.Connection, row: ReplayRow, home: ReplayHome,
                euid: int, cutoff: float) -> int | str:
    try:
        connection.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError as exc:
        if is_locked(exc):
            return DB_LOCKED
        raise
    outcome: int | str = CHANGED
    try:
        outcome = _expire_locked(connection, row, home, euid, cutoff)
    finally:
        connection.execute("COMMIT" if isinstance(outcome, int) else "ROLLBACK")
    return outcome


def replay_state_dirs(bot: str | None, extra: Sequence[Path] = ()) -> dict[str, list[Path]]:
    from lib.waiter import default_state_dir
    return {b: [default_state_dir(b), *extra] for b in ((bot,) if bot else tuple(OWNING_BOTS))}


def expire_replays(db: Path, *, now: float, environ: Mapping[str, str], bot: str | None,
                   state_dirs: Mapping[str, Sequence[Path]], dry_run: bool) -> ReplayReport:
    try:
        cutoff = replay_cutoff(now, environ)
    except ValueError as exc:
        return ReplayReport(failed=str(exc))
    rows = health._read_orch_ro(db, lambda connection: _replay_rows(connection, bot))
    euid = os.geteuid()
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    with ExitStack() as held:
        writer: sqlite3.Connection | None = None
        for row in rows:
            outcome = replay_keep_reason(row, cutoff)
            if outcome == RECENT:
                continue
            if outcome is None:
                homes = replay_homes(row, db, replay_target(row, db, environ), state_dirs.get(row.bot, ()))
                if not homes:
                    outcome = UNSAFE_PATH
                elif dry_run:
                    outcome = _replay_outcome(homes[0].path, euid, cutoff)
                else:
                    if writer is None:
                        writer = held.enter_context(closing(sqlite3.connect(
                            db.resolve().as_uri() + "?mode=rw", uri=True,
                            timeout=REPLAY_BUSY_SECONDS, isolation_level=None)))
                    outcome = _expire_row(writer, row, homes[0], euid, cutoff)
            if isinstance(outcome, str):
                kept[row.job_id] = outcome
            else:
                removed[row.job_id] = outcome
    return ReplayReport(removed, kept)


def _job_ids(value: object, name: str) -> frozenset[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and _JOB_ID.fullmatch(item) for item in value
    ):
        raise ValueError(f"{name} must be a list of plain job ids")
    return frozenset(value)


@dataclass(frozen=True)
class Plan:
    finished: frozenset[str]
    cutoff: float
    dry_run: bool
    step: str = HOLD
    finished_at: Mapping[str, float] = field(default_factory=dict)
    unlink_lock: bool = False
    owned: frozenset[str] | None = None
    bots: tuple[frozenset[str], ...] = ()

    def __post_init__(self) -> None:
        if self.dry_run and self.step == FINISH:
            raise ValueError(f"a {FINISH} step cannot be a dry run")

    def own_finish(self, job_id: str) -> float:
        return self.finished_at.get(job_id, self.cutoff)

    def owns(self, job_id: str) -> bool:
        return self.owned is None or job_id in self.owned

    def to_json(self) -> str:
        data = {"finished": sorted(self.finished), "cutoff": self.cutoff,
                "dry_run": self.dry_run, "step": self.step,
                "finished_at": dict(sorted(self.finished_at.items())),
                "unlink_lock": self.unlink_lock}
        if self.owned is not None:
            data["owned"] = sorted(self.owned)
        if self.bots:
            data["bots"] = [sorted(ids) for ids in self.bots]
        return json.dumps(data)

    @classmethod
    def parse(cls, text: str) -> Plan:
        data = json.loads(text)
        finished = _job_ids(data["finished"], "finished")
        owned = data.get("owned")
        step = data.get("step", HOLD)
        if step not in (HOLD, FINISH):
            raise ValueError(f"unknown step {step!r}")
        bots = data.get("bots", [])
        if not isinstance(bots, list):
            raise ValueError("bots must be a list of job id lists")
        finished_at = data.get("finished_at", {})
        if not isinstance(finished_at, dict) or not all(
            isinstance(key, str) and _JOB_ID.fullmatch(key) for key in finished_at
        ):
            raise ValueError("finished_at must map plain job ids to times")
        return cls(finished, float(data["cutoff"]), bool(data["dry_run"]), step,
                   {key: float(value) for key, value in finished_at.items()},
                   bool(data.get("unlink_lock", False)),
                   None if owned is None else _job_ids(owned, "owned"),
                   tuple(_job_ids(ids, "bots") for ids in bots))


@dataclass(frozen=True)
class Report:
    removed: dict[str, int]
    kept: dict[str, str]
    dry_run: bool
    held: tuple[str, ...] = ()
    pruned: dict[str, int] = field(default_factory=dict)
    failed: str | None = None
    over_cap: tuple[str, ...] = ()
    stuck: str | None = None

    @property
    def bytes_freed(self) -> int:
        return sum(self.removed.values()) + sum(self.pruned.values())

    def archive_name(self, job_id: str) -> str:
        why = " (its saved work, over the limit)" if job_id in self.over_cap else ""
        return f"{job_leftovers.KEPT_ROOT}/{job_id}{why}"

    def to_json(self) -> str:
        return json.dumps(
            {"removed": self.removed, "dry_run": self.dry_run,
             # A file name that is not UTF-8 could not be printed by the host.
             "kept": {job_id: reason.encode("utf-8", "backslashreplace").decode()
                      for job_id, reason in self.kept.items()},
             "held": list(self.held), "pruned": self.pruned, "bytes_freed": self.bytes_freed,
             "over_cap": list(self.over_cap)}
        )

    @classmethod
    def parse(cls, text: str) -> Report:
        data = json.loads(text)
        return cls(
            {str(k): int(v) for k, v in data["removed"].items()},
            {str(k): str(v) for k, v in data["kept"].items()},
            bool(data["dry_run"]),
            tuple(str(job_id) for job_id in data.get("held", ())),
            {str(k): int(v) for k, v in data.get("pruned", {}).items()},
            over_cap=tuple(str(job_id) for job_id in data.get("over_cap", ())),
        )


def _status(process: Path) -> list[str] | None:
    try:
        return (process / "status").read_text().splitlines()
    except OSError:
        return None


def _mine(process: Path) -> bool | None:
    status = _status(process)
    if status is None or not any(line.startswith("VmSize:") for line in status):
        return None
    uids = next((line.split()[1:] for line in status if line.startswith("Uid:")), [])
    return str(os.getuid()) in uids


def _parent(process: Path) -> Path | None:
    try:
        stat = (process / "stat").read_text()
    except OSError:
        return None
    return process.with_name(stat.rsplit(")", 1)[1].split()[1])


NON_JOB_AGENTS = frozenset({"ssh-agent", "gpg-agent", "dbus-daemon", "dbus-broker"})


def _setgid(status: list[str]) -> bool:
    gids = next((line.split()[1:] for line in status if line.startswith("Gid:")), [])
    return len(gids) >= 3 and len(set(gids[:3])) > 1


def _hides_from_scan(process: Path) -> bool:
    """Root starts sshd's session process, `systemd --user` and `(sd-pam)` and
    then drops them to this user, which leaves them non-dumpable, so their
    cwd cannot be read. Setgid agents (such as ssh-agent) are likewise
    non-dumpable and never hold job checkouts."""
    status = _status(process) if _mine(process) else None
    if status is None:
        return False
    name = next((line.removeprefix("Name:").strip() for line in status
                 if line.startswith("Name:")), None)
    if name in NON_JOB_AGENTS or _setgid(status):
        return False
    return name not in SSH_SESSION or not _started_by_another_user(process)


def _started_by_another_user(process: Path) -> bool:
    seen = {process.name}
    while (parent := _parent(process)) is not None and parent.name not in seen:
        seen.add(parent.name)
        if parent.name == "0":
            return True
        mine = _mine(parent)
        if mine is None:
            return False
        if not mine:
            return True
        if _process_paths(parent) is not None:
            return False
        process = parent
    return _mine(process) is None


def _process_paths(process: Path) -> list[str] | None:
    try:
        links = [process / "cwd", process / "exe", *(process / "fd").iterdir()]
    except (FileNotFoundError, ProcessLookupError):
        return []
    except OSError:
        return None
    paths = []
    for link in links:
        try:
            paths.append(os.readlink(link).removesuffix(" (deleted)"))
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return None
    try:
        maps = (process / "maps").read_text(errors="surrogateescape").splitlines()
    except (FileNotFoundError, ProcessLookupError):
        maps = []
    except OSError:
        return None
    for line in maps:
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[5].startswith("/"):
            paths.append(fields[5].removesuffix(" (deleted)"))
    return paths


def jobs_held_open(jobs: Path) -> set[str] | None:
    prefix = f"{os.path.realpath(jobs)}/"
    if (PROC / "self" / "cwd").exists():
        paths_of = {process: _process_paths(process) for process in PROC.iterdir()
                    if process.name.isdigit()}
        paths = [path for listed in paths_of.values() if listed for path in listed]
        blind = any(listed is None and _hides_from_scan(process)
                    for process, listed in paths_of.items())
    else:
        try:
            found = subprocess.run(
                ["lsof", "-u", str(os.getuid()), "-Fn"],
                capture_output=True, text=True, timeout=120, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if found.returncode != 0:
            return None
        paths = [line[1:] for line in found.stdout.splitlines() if line.startswith("n")]
        blind = False
    held = {path[len(prefix):].split("/", 1)[0] for path in paths if path.startswith(prefix)}
    if blind and jobs.is_dir():
        held |= {entry.name for entry in jobs.iterdir()}
    return held


def _changed_after(path: Path, when: float) -> bool:
    try:
        return path.lstat().st_mtime > when
    except FileNotFoundError:
        return False


_SHUTIL_WHICH = shutil.which


def _abs_path() -> str:
    raw = os.environ.get("PATH")
    if raw is None:
        raw = os.defpath
    return os.pathsep.join(
        entry for entry in raw.split(os.pathsep) if os.path.isabs(entry)
    )


def _which_abs(name: str) -> str | None:
    if shutil.which is _SHUTIL_WHICH:
        path = _abs_path()
        return shutil.which(name, path=path) if path else None
    found = shutil.which(name)
    return found if found and os.path.isabs(found) else None


def runner_locks() -> bool:
    if _which_abs("flock") is not None:
        return True
    python = _which_abs("python3")
    if python is None:
        return False
    try:
        return subprocess.run(
            [python, "-c", "import fcntl"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _still_the_lock_file(lock, path: Path) -> bool:
    try:
        return os.fstat(lock.fileno()).st_ino == os.stat(path).st_ino
    except FileNotFoundError:
        return False


@contextmanager
def _claim_lock(jobs: Path, job_id: str, *, wait: bool = True,
                create: bool = True) -> Iterator[TextIO | bool]:
    path = jobs / f"{job_id}{LOCK}"
    while True:
        try:
            opened = open(path, "a" if create else "r")
        except FileNotFoundError:
            if create:
                raise
            yield True
            return
        with opened as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            if _still_the_lock_file(lock, path):
                yield lock
                return


def _unlink_held_lock(jobs: Path, job_id: str, plan: Plan, held: TextIO | bool) -> None:
    lock = f"{job_id}{LOCK}"
    if (plan.unlink_lock and not plan.dry_run and not isinstance(held, bool)
            and _still_the_lock_file(held, jobs / lock) and not any(
            entry.name.split(".", 1)[0] == job_id and entry.name != lock
            for entry in jobs.iterdir())):
        (jobs / lock).unlink(missing_ok=True)


def _worker_tags(folder: Path, job_id: str) -> list[str]:
    tags = {match.group(1) for path in folder.iterdir()
            if (match := _RECORD_TAG.match(path.name))}
    run = folder.parent / f"{job_id}.run"
    if run.is_dir():
        tags |= {path.name for path in run.iterdir()
                 if _TAG.fullmatch(path.name) and path.is_dir() and not path.is_symlink()}
    return sorted(tags)


def _worker_reason(folder: Path, job_id: str) -> str | None:
    for tag in _worker_tags(folder, job_id):
        try:
            state = remote.worker_state(subprocess.run(
                ["sh", "-c", remote.worker_check_script(str(folder), tag)],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=120, check=False,
            ).returncode)
        except (OSError, subprocess.TimeoutExpired):
            return WORKER_UNSURE
        if state != remote.GONE:
            return WORKER_LIVE if state == remote.RUNNING else WORKER_UNSURE
    return None


def _record_reason(record: Path) -> str | None:
    live = worktrees.record_owner_live(record)
    if live is None:
        return WORKTREE_RECORD
    return WORKTREE_OWNER_LIVE if live else None


def _worktree_reason(folder: Path, job_id: str) -> str | None:
    record = folder.parent / f"{job_id}.json"
    if not os.path.lexists(record):
        return None
    reason = _record_reason(record)
    if reason is None and not worktrees.owns(folder.parent.parent, record, folder):
        return WORKTREE_RECORD
    return reason


def _claimed_since(jobs: Path, job_id: str, own_finish: float) -> bool:
    return any(_changed_after(jobs / f"{job_id}{mark}", own_finish) for mark in (CLAIMED, LAUNCHED))


def _checked_out_again(jobs: Path, job_id: str) -> bool:
    return any(os.path.lexists(jobs / f"{job_id}{mark}") for mark in ("", SET_ASIDE))


def _live_reason(folder: Path, job_id: str, own_finish: float,
                 scan: Callable[[Path], set[str] | None]) -> str | None:
    if _claimed_since(folder.parent, job_id, own_finish):
        return CLAIMED_SINCE
    return (_worktree_reason(folder, job_id) or _worker_reason(folder, job_id)
            or _in_use(folder, job_id, scan))


def _in_use(folder: Path, job_id: str, scan: Callable[[Path], set[str] | None]) -> str | None:
    held = scan(folder.parent)
    if held is None:
        return CANNOT_SCAN
    if folder.name in held or f"{job_id}.run" in held:
        return HELD_OPEN
    return None


def _deleted_bytes(folder: Path) -> int:
    return disk_bytes([folder]) - disk_bytes(job_leftovers.kept_entries(folder))


def _job_folders(jobs: Path, suffix: str = "") -> dict[str, Path]:
    found = {}
    for path in jobs.iterdir() if jobs.is_dir() else ():
        job_id = path.name.removesuffix(suffix) if suffix else path.name
        if (path.name.endswith(suffix) and _JOB_ID.fullmatch(job_id) and path.is_dir()
                and not path.is_symlink()):
            found[job_id] = path
    return dict(sorted(found.items()))


def _retire(root: Path, job_id: str, gone: Path, size: int, *, siblings: bool,
            finished_at: float) -> tuple[int, str | None]:
    try:
        job_leftovers.retire(root, job_id, gone, siblings=siblings, finished_at=finished_at,
                             removed_bytes=size)
    except Exception as exc:
        left = _deleted_bytes(gone) if os.path.lexists(gone) else 0
        return max(size - left, 0), _error(exc)
    return size, None


def _error(exc: Exception) -> str:
    """The kept reason of one job, so that nothing its folder holds stops the pass for the others."""
    expected = isinstance(exc, (OSError, worktrees.WorktreeError))
    return (f"error: {exc}" if expected else f"{UNEXPECTED}{type(exc).__name__}: {exc}").splitlines()[0]


def _put_back(aside: Path, job_id: str) -> str | None:
    home = aside.with_name(job_id)
    if home.exists() or home.is_symlink():
        return f"error: {job_id} was made again, left {aside.name}"
    aside.rename(home)
    return None


def _finish_crashed(root: Path, plan: Plan, locks: bool) -> tuple[dict[str, int], dict[str, str]]:
    jobs = root / "jobs"
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    pending = filter(_JOB_ID.fullmatch, job_leftovers.pending(root))
    for job_id in sorted(filter(plan.owns, set(_job_folders(jobs, GONE)).union(pending))):
        gone = jobs / f"{job_id}{GONE}"
        try:
            with _claim_lock(jobs, job_id, wait=False, create=not plan.dry_run) as locked:
                if not locked:
                    kept[job_id] = LOCK_HELD
                elif gone.is_dir() and not gone.is_symlink():
                    size = _deleted_bytes(gone)
                    if plan.dry_run:
                        removed[job_id] = size
                        continue
                    siblings = (locks and job_id in plan.finished
                                and not _checked_out_again(jobs, job_id)
                                and not _claimed_since(jobs, job_id, plan.own_finish(job_id)))
                    freed, error = _retire(root, job_id, gone, size, siblings=siblings,
                                           finished_at=plan.own_finish(job_id))
                    if error is None or freed:
                        removed[job_id] = freed
                    if error is not None:
                        kept[job_id] = error
                    elif siblings:
                        _unlink_held_lock(jobs, job_id, plan, locked)
                else:
                    if not plan.dry_run:
                        job_leftovers.commit_record(root, job_id)
                    removed[job_id] = 0
                    _unlink_held_lock(jobs, job_id, plan, locked)
        except Exception as exc:
            kept[job_id] = _error(exc)
    return removed, kept


def _orphan_records(root: Path, plan: Plan,
                    locks: bool) -> tuple[dict[str, int], dict[str, str]]:
    jobs = root / "jobs"
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    for record in sorted(jobs.glob("*.json")):
        job_id = record.stem
        if (job_id not in plan.finished or not plan.owns(job_id)
                or _checked_out_again(jobs, job_id)
                or os.path.lexists(jobs / f"{job_id}{GONE}")):
            continue
        if not locks:
            kept[job_id] = CANNOT_LOCK
            continue
        try:
            with _claim_lock(jobs, job_id, wait=False, create=not plan.dry_run) as locked:
                claimed = _claimed_since(jobs, job_id, plan.own_finish(job_id))
                reason = (LOCK_HELD if not locked else CLAIMED_SINCE if claimed
                          else _record_reason(record))
                if reason is not None:
                    kept[job_id] = reason
                    continue
                if not plan.dry_run:
                    worktrees.retire_record(root, record)
                    _unlink_held_lock(jobs, job_id, plan, locked)
                removed[job_id] = 0
        except Exception as exc:
            kept[job_id] = _error(exc)
    return removed, kept


def _unlink_stranded_locks(jobs: Path, plan: Plan) -> dict[str, str]:
    kept: dict[str, str] = {}
    if not plan.unlink_lock or plan.dry_run:
        return kept
    for lock in sorted(jobs.glob(f"*{LOCK}")):
        job_id = lock.name.removesuffix(LOCK)
        if job_id not in plan.finished or not plan.owns(job_id):
            continue
        try:
            with _claim_lock(jobs, job_id, wait=False, create=False) as locked:
                _unlink_held_lock(jobs, job_id, plan, locked)
        except Exception as exc:
            kept[job_id] = _error(exc)
    return kept


def _orphan_temps(jobs: Path, plan: Plan) -> dict[str, str]:
    kept: dict[str, str] = {}
    for job_id, temp in _job_folders(jobs, remote.JOB_TMP).items():
        if (plan.dry_run or job_id not in plan.finished or not plan.owns(job_id)
                or any(os.path.lexists(jobs / f"{job_id}{mark}")
                       for mark in ("", SET_ASIDE, GONE))):
            continue
        try:
            with _claim_lock(jobs, job_id, wait=False) as locked:
                if (locked and not _claimed_since(jobs, job_id, plan.own_finish(job_id))
                        and not os.path.lexists(jobs / job_id)):
                    failed = scratch.remove(temp)
                    if failed is not None:
                        kept[job_id] = f"error: {failed}".splitlines()[0]
                        continue
                    _unlink_held_lock(jobs, job_id, plan, locked)
        except Exception as exc:
            kept[job_id] = _error(exc)
    return kept


def _hold(root: Path, plan: Plan, scan: Callable[[Path], set[str] | None]) -> Report:
    jobs = root / "jobs"
    locks = runner_locks()
    removed, kept = _finish_crashed(root, plan, locks)
    orphans_removed, orphans_kept = _orphan_records(root, plan, locks)
    removed = {**orphans_removed, **removed}
    kept = {**_unlink_stranded_locks(jobs, plan), **orphans_kept, **kept}
    if locks:
        kept = {**_orphan_temps(jobs, plan), **kept}
    held = list(filter(plan.owns, _job_folders(jobs, SET_ASIDE)))
    folders = {job_id: folder for job_id, folder in _job_folders(jobs).items()
               if plan.owns(job_id)}
    away = job_leftovers.cross_device(root) if folders else None
    for job_id, folder in folders.items():
        if job_id not in plan.finished:
            kept[job_id] = NOT_NAMED
            continue
        if not locks:
            kept[job_id] = CANNOT_LOCK
            continue
        if away is not None:
            kept[job_id] = away
            continue
        try:
            with _claim_lock(jobs, job_id, wait=False, create=not plan.dry_run) as locked:
                reason = (_live_reason(folder, job_id, plan.own_finish(job_id), scan)
                          if locked else LOCK_HELD)
                if reason is not None:
                    kept[job_id] = reason
                elif plan.dry_run:
                    removed[job_id] = removed.get(job_id, 0) + _deleted_bytes(folder)
                elif job_id in held:
                    kept[job_id] = f"error: {job_id}{SET_ASIDE} is still there"
                else:
                    folder.rename(folder.with_name(job_id + SET_ASIDE))
                    held.append(job_id)
        except OSError as exc:
            kept[job_id] = f"error: could not set aside {folder}: {exc}".splitlines()[0]
        except Exception as exc:
            kept[job_id] = _error(exc)
    return Report(removed, kept, plan.dry_run, tuple(sorted(held)))


def _finish_reason(aside: Path, job_id: str, plan: Plan, locks: bool,
                   scan: Callable[[Path], set[str] | None]) -> str | None:
    if job_id not in plan.finished:
        return NOT_NAMED
    if not locks:
        return CANNOT_LOCK
    return _live_reason(aside, job_id, plan.own_finish(job_id), scan)


def _finish(root: Path, plan: Plan, scan: Callable[[Path], set[str] | None]) -> Report:
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    jobs = root / "jobs"
    locks = runner_locks()
    for job_id, aside in _job_folders(jobs, SET_ASIDE).items():
        if not plan.owns(job_id):
            continue
        gone = jobs / f"{job_id}{GONE}"
        try:
            with _claim_lock(jobs, job_id) as locked:
                if not aside.is_dir():
                    kept[job_id] = RECENT
                    _unlink_held_lock(jobs, job_id, plan, locked)
                    continue
                reason = (_finish_reason(aside, job_id, plan, locks, scan)
                          or job_leftovers.cross_device(root)
                          or (f"error: {gone.name} is still there"
                              if os.path.lexists(gone) else None))
                if reason is not None or os.path.lexists(jobs / job_id):
                    kept[job_id] = _put_back(aside, job_id) or reason
                    continue
                try:
                    job_leftovers.save_work(root, job_id, aside)
                except Exception as exc:
                    kept[job_id] = (_put_back(aside, job_id)
                                    or _error(exc).replace(str(aside), str(jobs / job_id)))
                    continue
                size = _deleted_bytes(aside)
                aside.rename(gone)
                freed, error = _retire(root, job_id, gone, size, siblings=True,
                                       finished_at=plan.own_finish(job_id))
                if error is None or freed:
                    removed[job_id] = freed
                if error is not None:
                    kept[job_id] = error
                    continue
                _unlink_held_lock(jobs, job_id, plan, locked)
        except Exception as exc:
            kept[job_id] = _error(exc)
    return Report(removed, kept, False)


def _owner(path: Path) -> int:
    return path.lstat().st_uid


def _inspected(root: Path, plan: Plan) -> set[str]:
    """The job ids this step acts on or reports, whoever owns their entries."""
    jobs = root / "jobs"
    if plan.step == FINISH:
        return set(filter(plan.owns, _job_folders(jobs, SET_ASIDE)))
    ids = {job_id for mark in ("", SET_ASIDE, GONE) for job_id in _job_folders(jobs, mark)}
    ids.update(filter(_JOB_ID.fullmatch, job_leftovers.pending(root)))
    leftovers = {record.stem for record in jobs.glob("*.json")}.union(_job_folders(jobs, remote.JOB_TMP))
    return set(filter(plan.owns, ids | (leftovers & plan.finished)))


def _guarded(root: Path, plan: Plan) -> tuple[Plan, dict[str, str]]:
    me = os.getuid()
    jobs = root / "jobs"
    seen = [(entry.name.split(".", 1)[0], entry) for entry in jobs.iterdir()]
    seen += [(job_id, root / job_leftovers.KEPT_ROOT / job_id)
             for job_id in job_leftovers.pending(root)]
    owners: dict[str, set[int]] = {}
    for job_id, path in seen:
        try:
            uid = _owner(path)
        except FileNotFoundError:
            continue
        owners.setdefault(job_id, set()).add(uid)
    foreign = {job_id for job_id, uids in owners.items() if uids != {me}}
    kept = {job_id: NOT_OWNER for job_id in sorted(foreign & _inspected(root, plan))}
    owned = frozenset(filter(plan.owns, owners)) - foreign
    return replace(plan, owned=owned), kept


def _may_prune(root: Path) -> bool:
    archive = root / job_leftovers.KEPT_ROOT
    return archive.is_dir() and not archive.is_symlink() and _owner(archive) == os.getuid()


def device_step(root: Path, plan: Plan, *, scan: Callable[[Path], set[str] | None] = jobs_held_open,
                owner_guard: bool = False) -> Report:
    foreign: dict[str, str] = {}
    owned = plan.owned
    if owner_guard:
        plan, foreign = _guarded(root, plan)
    report = _finish(root, plan, scan) if plan.step == FINISH else _hold(root, plan, scan)
    pruned: dict[str, int] = {}
    errors: dict[str, str] = {}
    over_cap: set[str] = set()
    if not owner_guard or _may_prune(root):
        pruned, errors = job_leftovers.prune_kept(
            root, now=time.time(), owned=owned, bots=plan.bots, dry_run=plan.dry_run,
            saved=frozenset(report.removed), over_cap=over_cap)
    kept = {f"{job_leftovers.KEPT_ROOT}/{name}": f"error: {error}"
            for name, error in errors.items()}
    return replace(report, kept={**report.kept, **kept, **foreign}, pruned=pruned,
                   over_cap=tuple(sorted(over_cap)))


def label_unnamed(report: Report, reasons: Mapping[str, str | None]) -> Report:
    kept = {
        job_id: (reasons.get(job_id) or UNKNOWN) if reason == NOT_NAMED else reason
        for job_id, reason in report.kept.items()
    }
    return Report(report.removed, kept, report.dry_run, pruned=report.pruned,
                  over_cap=report.over_cap)


def _gib(size: int) -> str:
    return f"{size / 2**30:.2f} GiB"


def _label(target: Target) -> str:
    return f"{target.label} {target.remote.workdir_root}"


def summary(target: Target, outcome: Report | str) -> str:
    label = _label(target)
    if isinstance(outcome, str):
        return f"{label}: failed: {outcome}"
    report = outcome
    failed = f"; failed: {report.failed}" if report.failed else ""
    verb = "would remove" if report.dry_run else "removed"
    archives = f" and {len(report.pruned)} old archives" if report.pruned else ""
    return (
        f"{label}: {verb} {len(report.removed)} checkouts{archives} "
        f"({_gib(report.bytes_freed)}), {_kept_counts(report.kept)}" + failed
    )


def _kept_counts(kept: Mapping[str, str]) -> str:
    counts = Counter(reason.split(":", 1)[0] for reason in kept.values())
    reasons = ", ".join(f"{reason} {count}" for reason, count in sorted(counts.items()))
    return f"kept {len(kept)}" + (f" ({reasons})" if reasons else "")


def report_lines(target: Target, outcome: Report | str) -> list[str]:
    if isinstance(outcome, str):
        return [summary(target, outcome)]
    label = _label(target)
    verb = "would remove" if outcome.dry_run else "removed"
    return [summary(target, outcome),
            *(f"{label}: {verb} {job_id} {size} bytes"
              for job_id, size in sorted(outcome.removed.items())),
            *(f"{label}: {verb} {outcome.archive_name(job_id)} {size} bytes"
              for job_id, size in sorted(outcome.pruned.items())),
            *(f"{label}: kept {job_id} {reason}"
              for job_id, reason in sorted(outcome.kept.items()))]


def replay_lines(report: ReplayReport, *, dry_run: bool) -> list[str]:
    if report.failed:
        return [f"replay: failed: {report.failed}"]
    verb = "would remove" if dry_run else "removed"
    return [f"replay: {verb} {len(report.removed)} ({_gib(sum(report.removed.values()))}), "
            f"{_kept_counts(report.kept)}",
            *(f"replay: {verb} {job_id} {size} bytes" for job_id, size in sorted(report.removed.items())),
            *(f"replay: kept {job_id} {reason}" for job_id, reason in sorted(report.kept.items()))]


def device_script(checkout: str, workdir_root: str, *, owner_guard: bool = False) -> str:
    body = PICK_PYTHON + 'cd -- "$1" || exit 3; exec "$py" ./bin/orch cleanup device --root "$2"'
    if owner_guard:
        body += " --owner-guard"
    return _login(body, "orch-cleanup", (checkout, workdir_root))


def cleanup_script(target: Target, owner_guard: bool) -> str:
    return device_script(target.checkout, target.remote.workdir_root, owner_guard=owner_guard)


def _device_call(transport: CaptureTransport, target: Target, plan: Plan, owner_guard: bool,
                 script: Callable[[Target, bool], str] = cleanup_script) -> Report | str:
    try:
        result = transport.call(
            ssh_argv(target.remote, script(target, owner_guard)),
            timeout=TIMEOUT_SECONDS,
            input=plan.to_json().encode(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ssh did not finish ({type(exc).__name__})"
    if result.code == SSH_UNREACHABLE:
        return "ssh failed"
    said = _marked(result.stdout, MARK)
    if result.code != 0 or said is None:
        detail = (result.stderr.strip().splitlines() or [""])[-1]
        return f"device step exited {result.code}" + (f": {detail}" if detail else "")
    try:
        return Report.parse(said)
    except (ValueError, KeyError, TypeError, AttributeError):
        return "device step printed an unreadable report"


def _stuck(target: Target, plan: Plan, kept: Mapping[str, str], now: float) -> str | None:
    """The folders an error has kept STUCK_AFTER_SECONDS after their jobs finished, on one line."""
    held = sorted((plan.finished_at[job_id], job_id) for job_id, reason in kept.items()
                  if reason.startswith("error") and job_id in plan.finished_at
                  and plan.finished_at[job_id] < now - STUCK_AFTER_SECONDS)
    if not held:
        return None
    oldest = held[0][1]
    more = f" (and {len(held) - 1} more)" if held[1:] else ""
    return (f"{target.remote.workdir_root}/jobs/{oldest}{more} not cleaned up "
            f"{STUCK_AFTER_SECONDS / 86400:.0f} days after its job finished, save or delete it by hand: "
            f"{kept[oldest].removeprefix('error: ')}")


def _all_failed(outcomes: Iterable[tuple[Target, Report | str]]) -> str | None:
    """The first job's error when every job the pass tried failed with an unexpected exception."""
    first = None
    for target, outcome in outcomes:
        if isinstance(outcome, str):
            continue
        errors = {job_id: reason for job_id, reason in sorted(outcome.kept.items())
                  if reason.startswith("error") and not job_id.startswith(f"{job_leftovers.KEPT_ROOT}/")}
        if outcome.removed.keys() - errors.keys() or any(
                not reason.startswith(UNEXPECTED) for reason in errors.values()):
            return None
        for job_id, reason in errors.items():
            first = first or (f"{_label(target)}: every job this pass tried failed: "
                              f"{job_id}: {reason.removeprefix('error: ')}")
    return first


def _set_aside_only(hold: Report, held: Report, cause: str) -> Report:
    stuck = {i: f"error: set aside as {i}{SET_ASIDE}, {FINISH} step did not finish"
             for i in hold.held}
    return Report(hold.removed, {**held.kept, **stuck}, False, pruned=hold.pruned, over_cap=hold.over_cap,
                  failed=f"set aside {len(hold.held)} checkouts, then {cause}")


def clean_target(transport: CaptureTransport, target: Target, db: Path, plan: Plan,
                 reasons: Mapping[str, str | None], owner_guard: bool = False,
                 script: Callable[[Target, bool], str] = cleanup_script) -> Report | str:
    hold = _device_call(transport, target, plan, owner_guard, script)
    if isinstance(hold, str):
        return hold
    held = label_unnamed(hold, reasons)
    if plan.dry_run or not hold.held:
        return held
    try:
        reread = keep_reasons(read_jobs(db), plan.cutoff)
    except (sqlite3.Error, OSError) as exc:
        return _set_aside_only(hold, held, f"could not reread {db}: {exc}")
    confirmed = frozenset(i for i in hold.held if i in reread and reread[i] is None)
    finish = _device_call(transport, target, replace(
        plan, finished=confirmed, step=FINISH,
        finished_at={i: at for i, at in plan.finished_at.items() if i in confirmed}), owner_guard,
        script)
    if isinstance(finish, str):
        return _set_aside_only(hold, held, finish)
    taken_back = {i: reread.get(i) or RECENT for i in hold.held if i not in finish.removed}
    removed = {i: hold.removed.get(i, 0) + finish.removed.get(i, 0)
               for i in hold.removed | finish.removed}
    return Report(removed,
                  {**held.kept, **taken_back, **label_unnamed(finish, reread).kept}, False,
                  pruned={name: hold.pruned.get(name, 0) + finish.pruned.get(name, 0)
                          for name in hold.pruned | finish.pruned},
                  over_cap=(*hold.over_cap, *finish.over_cap))


class BadRoot(ValueError):
    pass


def root_targets(machines, spec: str) -> list[Target]:
    head, colon, path = spec.partition(":")
    login, at, name = head.rpartition("@")
    if not colon or not name or (at and not login):
        raise BadRoot(f"{spec!r} is not [LOGIN@]DEVICE:PATH")
    devices = machines.devices if machines is not None else ()
    device = next((d for d in devices if d.name == name), None)
    if device is None:
        raise BadRoot(f"no device {name!r} in machines.yml")
    if device.local:
        raise BadRoot(f"{name} is the local device")
    if not path.startswith("/"):
        raise BadRoot(f"{path!r} is not an absolute path")
    path = "/" + posixpath.normpath(path).lstrip("/")  # normpath keeps a leading "//"
    if any(posixpath.normpath(root) == path
           for root in map(device.workdir_for, device.harnesses) if root):
        raise BadRoot(f"{path} is a work root {name} lists today")
    harness_of: dict[str, str] = {}
    for harness in device.harnesses:
        harness_of.setdefault(device.login_for(harness), harness)
    if not harness_of:
        raise BadRoot(f"{name} lists no harness")
    if login:
        harness_of = {login: harness_of.get(login, next(iter(harness_of.values())))}
    found = []
    for user, harness in harness_of.items():
        alias, checkout = device.ssh_alias_for(harness), device.factory_root_for(harness)
        if not alias or not checkout:
            raise BadRoot(f"{name} has no ssh alias or checkout for {harness}")
        try:
            remote_target = RemoteTarget(device=name, alias=alias, user=user,
                                         workdir_root=path, job_id=PROBE_JOB)
        except RemoteError as exc:
            raise BadRoot(str(exc)) from exc
        found.append(Target(name, harness, user, checkout, remote_target))
    return found


def run(db: Path, machines, transport: CaptureTransport, *, now: float, grace_hours: float,
        dry_run: bool, bot: str | None = None,
        sweep: list[Target] | None = None, script: Callable[[Target, bool], str] = cleanup_script,
        ) -> list[tuple[Target, Report | str]]:
    cutoff = now - grace_hours * 3600
    rows = read_jobs(db)
    reasons = keep_reasons(rows, cutoff)
    mine = [row for row in rows if bot is None or row.recipient == OWNING_BOTS[bot]]
    owned = None if bot is None else frozenset(row.id for row in mine)
    for row in sorted(mine, key=lambda row: row.id):
        if reasons[row.id] == BAD_FINISHED_AT:
            print(f"orch cleanup run: kept {row.id} {BAD_FINISHED_AT}", flush=True)
    finished_at = {row.id: row.finished_at for row in mine
                   if reasons[row.id] is None and isinstance(row.finished_at, float)}
    bots: dict[str, set[str]] = {}
    for row in mine:
        bots.setdefault(row.recipient, set()).add(row.id)
    plan = Plan(frozenset(finished_at), cutoff, dry_run, HOLD, finished_at, unlink_lock=True,
                owned=owned, bots=tuple(frozenset(ids) for _, ids in sorted(bots.items())))
    found = {(t.device, t.remote.workdir_root): t for t in targets(machines)
             if bot is None or t.bot == bot}
    work = list(found.values()) if sweep is None else sweep
    if not work:
        return []
    by_root: dict[tuple[str, str], list[Target]] = {}
    for target in work:
        by_root.setdefault((target.device, target.remote.workdir_root), []).append(target)
    with ThreadPoolExecutor(max_workers=len(by_root)) as pool:
        done = pool.map(lambda group: [
            (t, clean_target(transport, t, db, plan, reasons, sweep is not None, script))
            for t in group],
            by_root.values())
        return [(target, outcome if isinstance(outcome, str)
                 else replace(outcome, stuck=_stuck(target, plan, outcome.kept, now)))
                for group in done for target, outcome in group]


ALREADY_RUNNING = 75

USAGE = """\
orch cleanup run (--backlog [--root [LOGIN@]DEVICE:PATH] | --bot BOT) [--dry-run]
                  [--grace-hours H] [--db PATH] [--machines PATH] [--state-dir PATH ...]
orch cleanup device --root DIR [--owner-guard]  (reads the host's plan as JSON on stdin)
"""


def main(argv: list[str], *, clock: Callable[[], float] = time.time,
         transport: CaptureTransport | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orch cleanup", usage=USAGE)
    commands = parser.add_subparsers(dest="command", required=True)
    host = commands.add_parser("run", prog="orch cleanup run")
    sweep = host.add_mutually_exclusive_group(required=True)
    sweep.add_argument("--backlog", action="store_true")
    sweep.add_argument("--bot", choices=tuple(OWNING_BOTS))
    host.add_argument("--dry-run", action="store_true")
    host.add_argument("--grace-hours", type=float)
    host.add_argument("--db", type=Path)
    host.add_argument("--machines", type=Path)
    host.add_argument("--root", metavar="[LOGIN@]DEVICE:PATH")
    host.add_argument("--state-dir", action="append", type=Path, default=[])
    device = commands.add_parser("device")
    device.add_argument("--root", type=Path, required=True)
    device.add_argument("--owner-guard", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    if args.command == "device":
        try:
            plan = Plan.parse(sys.stdin.read())
        except (ValueError, KeyError, TypeError) as exc:
            print(f"orch cleanup device: bad plan: {exc}", file=sys.stderr)
            return 2
        if args.owner_guard and not (args.root / "jobs").is_dir():
            print(f"orch cleanup device: no jobs folder under {args.root}", file=sys.stderr)
            return 3
        print(MARK, device_step(args.root, plan, owner_guard=args.owner_guard).to_json(),
              flush=True)
        return 0
    if args.root is not None and not args.backlog:
        print("orch cleanup run: --root needs --backlog", file=sys.stderr)
        return 2
    if args.state_dir and args.root is not None:
        print("orch cleanup run: --state-dir does not apply to --root", file=sys.stderr)
        return 2
    if args.grace_hours is None:
        args.grace_hours = BOT_GRACE_MINUTES / 60 if args.bot else DEFAULT_GRACE_HOURS
    if args.grace_hours < 0:
        print("orch cleanup run: --grace-hours must not be negative", file=sys.stderr)
        return 2
    machines = sweep = None
    if args.root is not None:
        machines = health.load_machines(args.machines)
        try:
            sweep = root_targets(machines, args.root)
        except BadRoot as exc:
            print(f"orch cleanup run: --root: {exc}", file=sys.stderr)
            return 2
    db = args.db or Path(os.environ.get("ORCH_DB")
                         or Path.home() / ".local/state/factory/orch.db")
    if not db.is_file():
        print(f"orch cleanup run: no orch.db at {db}", file=sys.stderr)
        return 1
    try:
        with ExitStack() as held:
            if args.bot:
                lock = held.enter_context(open(db.parent / f"cleanup-{args.bot}.lock", "a"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    print(f"orch cleanup run: cleanup for {args.bot} already running")
                    return ALREADY_RUNNING
            if args.root is None:
                machines = health.load_machines(args.machines)
            now = clock()
            outcomes = run(db, machines,
                           transport if transport is not None else SshTransport(),
                           now=now, grace_hours=args.grace_hours, dry_run=args.dry_run,
                           bot=args.bot, sweep=sweep)
            for target, outcome in outcomes:
                for line in report_lines(target, outcome):
                    print(line, flush=True)
            replay = None
            if args.root is None:
                extra = [path.absolute() for path in args.state_dir]
                replay = expire_replays(db, now=now, environ=os.environ, bot=args.bot,
                                        state_dirs=replay_state_dirs(args.bot, extra),
                                        dry_run=args.dry_run)
                for line in replay_lines(replay, dry_run=args.dry_run):
                    print(line, flush=True)
    except Exception as exc:
        traceback.print_exc()
        print(f"orch cleanup run: failed: {type(exc).__name__}: {' '.join(str(exc).split())}",
              file=sys.stderr, flush=True)
        return 1
    failed = next((f"{_label(target)}: {outcome if isinstance(outcome, str) else outcome.failed}"
                   for target, outcome in outcomes
                   if isinstance(outcome, str) or outcome.failed), None)
    if failed is None and replay is not None and replay.failed:
        failed = f"replay: {replay.failed}"
    failed = failed or _all_failed(outcomes)
    if failed is None:  # last, so that a stuck folder does not hide a target that failed
        failed = next((f"{target.label} {outcome.stuck}" for target, outcome in outcomes
                       if not isinstance(outcome, str) and outcome.stuck), None)
    if failed is None:
        return 0
    print(f"orch cleanup run: failed: {failed}", flush=True)
    return 1
