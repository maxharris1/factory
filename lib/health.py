"""Component heartbeats: which parts of the factory are running (issue #92).

Every long-running part writes one heartbeat row every BEAT_SECONDS (15):

* `poller`: `orch poll` (not `--once`);
* `waiter`: each bot's `orch wait`, one row per device it can claim on
  (`--autostart` waiters: box devices only); a plain `orch wait` removes
  its rows when it exits, an autostart waiter marks them stopped;
* `linear-listener`: `orch linear-webhook serve`;
* `dashboard`: the dashboard writer, once per `orch dashboard push`
  snapshot (its interval is the push interval);
* `dashboard-push` (#106): whether the poller's dashboard pushes reach the
  dashboard host, written by `orch poll` from each push child's exit
  status (`push_result`). A failed push leaves it stale ("push failing"),
  and failures for DOWN_BEATS push intervals make it down. It is listed
  once a push has finished, and is not in the expected registry: with no
  push at all, `dashboard` is already down;
* `device-probe`: one row per enabled remote device in machines.yml, from
  an SSH round trip the poller makes every PROBE_SECONDS (60); only a
  device that answered counts as seen;
* `tunnel`: the Linear listener's Funnel, from a GET the listener sends to
  `linear_webhook.public_url` every BEAT_SECONDS; only the listener's own
  405 for that path counts as seen. While the tunnel loop has given up on a
  port another owner holds on the tunnel host (`linear-webhook-tunnel.held`
  beside orch.db, written by deploy/linear-webhook-service.sh, issue #427),
  it runs no ssh, so the tunnel is down whatever answers the public URL, with
  the reason "port held by another owner: PORT on HOST". When the tunnel host
  is this machine, deploy/linear-webhook-service.sh runs no tunnel and removes
  the held record (#934), so the row is up from the listener's own 405 like
  any reachable tunnel;
* `signin-broker`: `orch accounts signin-broker`, expected only when
  orch.yml sets `dashboard.settings.relay`;
* `qa-worker`: `orch qa-worker`, expected on the orch host only when a
  project in orch.yml sets `qa_storage`; each beat records whether a QA run
  or lane is active (`active`);
* `settings-apply`: `orch settings apply` passes, stored in the one-row
  `settings_apply` table (the one non-heartbeat table storing sanitized,
  redacted free text); emitted as a down component after
  SETTINGS_APPLY_DOWN_FAILURES consecutive failed passes until an ok pass
  clears it;
* `account-usage`: derived read-only from `orch.db` (`usage_refresh_status`
  and live `usage_readings`); emitted as a stale component for each enabled
  actively-probed account whose usage reading is missing or older than
  USAGE_STALE_SECONDS (3600).

A row (`_COLUMNS`) is one per process: the key holds the pid, so one waiter
exiting never removes another's row. Every value is an allowlisted name, a
device listed in machines.yml, a number, a 12-digit git SHA (`HealthStore.beat`
refuses anything else) or the kernel's boot id (`read_uptime` keeps only its
UUID form), so no argv, environment value, path, URL or token can reach a row. A beat also removes
rows other processes left for the same component and bot once they are
down.

The rows live in their own SQLite file beside orch.db (`health_path`,
orch.health.db), not in orch.db: a heartbeat every 15 seconds from each
component would otherwise wake the dashboard's live push (which watches
orch.db for changes) and add writers to the dispatcher's database. The file
is created with orch.db's permission bits and group, so a waiter running as
another bot user can write it whenever it can write orch.db. It runs in WAL
mode (#440), so a reader never blocks a beat; the -wal and -shm files get
the same bits and group. A beat from a heartbeat or probe thread waits at
most DB_BUSY_SECONDS for a lock, since that delays nothing else; every other
open waits at most BUSY_SECONDS: a beat that cannot be written is logged and
dropped, and a report that cannot be read says so (`error`) and needs
attention.

State (`classify`): up while the last beat is at most STALE_BEATS (3)
intervals old, stale up to DOWN_BEATS (8) intervals, then down. A beat's age
leaves out time the box was suspended (#544): each beat also records the boot
id and the monotonic clock, which stops while the box sleeps, and a reader on
the same boot takes the smaller of the wall and monotonic ages. A beat from an
earlier boot is down, since its process died with that boot. A clean
stop is down at once, and so is a component with no beat at all. A device
whose latest probe failed is at least stale. With the default 15 seconds,
stale after 45 seconds and down after 2 minutes; a probe (60 seconds) is
stale after 3 minutes and down after 8. A poller that still beats while its
current cycle (`cycle_started_at`) has run over SLOW_CYCLE_SECONDS (300) is
stale with the reason "poller slow (cycle Ns)"; each poller row also carries
its last cycle's length (`last_cycle_seconds`).

`build_report` shows one entry per (component, device, bot), the best of
its processes' rows (for a device probe or tunnel, its newest check), and
adds every expected component (`expected`: the poller; each bot's waiter on
some eligible device and each probed device when machines.yml is known;
the Linear listener and its tunnel when orch.yml has `linear_webhook`; the
dashboard writer when it pushes) that has no row as down. A row that the
registry does not expect (a retired device or bot) is listed but is not
down for attention. It flags each queued harness job that has no live (up
or stale) waiter for its bot on any device eligible for its harness as "no
waiter for <harness>". The dashboard's Machine screen, its needs-attention
line, `orch status` and `orch health` all read the same report.

Needs attention (#581): a configured tunnel down longer than
`linear_webhook.tunnel_alert_minutes` is a "tunnel-down" item, derived on
every read, so it stays while the tunnel is down and is gone on the first
read that finds it up. It is down since its last success, or, if it never
succeeded, since the first listener that checked it started, so no
listener restart (same or new PID) and no reboot resets the clock; while
the tunnel loop holds, since the held record was written if that is
earlier. A tunnel with none of these raises no item.
A configured device probe down longer than DEVICE_UNREACHABLE_SECONDS is a
"device-unreachable" item, timed the same way. While a configured device
probe is down or has never checked, that device's waiters are down too, so they
do not count as live. A check row outlives its process: only a newer success
for the same target removes it, so a poller restart keeps the outage clock.
The item makes `orch health` exit 3 and is `needs_attention` in its JSON,
which the hourly momentum check reads.

Bad job times (#1787): orch.db refuses a `jobs` time that is not epoch
seconds (#1786), but a value stored before that is still there. `orch health`
alone reads them (`job_times.bad_times`) on its read-only orch.db connection
and lists each as a "bad-job-time" item: the slugged job id, the column and
the stored kind (text, blob, infinity or null), never the stored value. It
shows the first BAD_JOB_TIMES_SHOWN (20) after a count line, puts the count in
`bad_job_times`, and exits 3. Nothing is migrated; a person repairs the row.

Devices (#297): the report also lists each factory checkout's sync state,
the box's own (HEAD against origin/main, `box_sync`) and every remote
target's from orch.db's `device_sync` table (lib/device_sync.py). A remote
target needs attention when missing or refused at once, or after
SYNC_GRACE_SECONDS lagging or deploying; the box needs attention whenever its
HEAD is not origin/main, since it has no `since` to wait on. Devices out of
sync never change `orch health`'s exit status.

Storage (#395): `orch health` alone (not `orch status` or the dashboard)
measures disk use, free bytes and inode use where it runs: on the box with
statvfs, for each filesystem holding the checkout, the database or /tmp; on
each probed remote device with one `df` over SSH of its workdir_root. Inode
use at INODE_ALERT_PERCENT (85) or more needs attention and makes `orch
health` exit 3; a device that cannot be measured says so and leaves the exit
status to its device probe.

Disk (#2275): the poller measures disk every DISK_SECONDS into the `disk`
table of orch.health.db, and `orch health`, `orch status` and the dashboard
read it from there: the size of the WSL disk image at VHDX_PATH and the free
space on the Windows volume holding it (both only while that volume is
mounted), and free space and use of the orch host's checkout filesystem and
each probed device's workdir_root. A failed, stale (3 * DISK_SECONDS),
never-made or unprobed measurement is `no reading` with its reason, never a
number. A reading past its kind's line (_DISK_LINES, in GiB, the unit Windows
Explorer labels GB) is an alert: the image at DISK_VHDX_ALERT_GB or more, the
Windows volume under DISK_WINDOWS_FREE_ALERT_GB free, a device's disk at
DISK_DEVICE_USED_ALERT_PERCENT used or more or under DISK_DEVICE_FREE_ALERT_GB
free. `orch health` names it and the dashboard lists it as a needs-attention
item, but it changes no exit status; a row with no reading never alerts.

Self-heal decisions (#2330): each self-heal pass (lib/heal.py) writes one row
per component it owns on its device into the `self_heal` table
(HEAL_SCHEMA): the decision, a reason code from heal.HEAL_REASONS, and the
numbers behind it (backoff end, last restart, restart exit code), never free
text. Each account replaces only the rows of the services it owns.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shlex
import signal
import sqlite3
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Literal, NamedTuple, TextIO, TypeVar

from lib import device_sync, job_times, usage_refresh
from lib.dashboard_config import EVERY_MINUTES_MAX
from lib.device_monitor import remote_target
from lib.machines_yml import DEFAULT_ORCH_HOST, MachinesConfig, load_machines_yml, orch_host
from lib.remote import ByteTransport, RemoteTarget, Transport, probe_device, ssh_argv
from lib.wait import OWNING_BOTS

if TYPE_CHECKING:
    from lib.orch_yml import OrchConfig

ROOT = Path(__file__).resolve().parent.parent

TABLE = "component_heartbeats"
BEAT_SECONDS = 15.0
PROBE_SECONDS = 60.0
STALE_BEATS = 3
DOWN_BEATS = 8
BUSY_SECONDS = 0.5
DB_BUSY_SECONDS = 5.0
SLOW_CYCLE_SECONDS = 300.0
TUNNEL_TIMEOUT = 10.0
TUNNEL_SEEN = 405
TUNNEL_HELD = "linear-webhook-tunnel.held"
PORT_HELD = "port held by another owner"
TUNNEL_DOWN = "tunnel-down"
DEVICE_UNREACHABLE = "device-unreachable"
DEVICE_UNREACHABLE_SECONDS = 15 * 60.0
BAD_JOB_TIME = "bad-job-time"
BAD_JOB_TIMES_SHOWN = 20
_HELD_RECORD = re.compile(r"([1-9][0-9]{0,4}) ([A-Za-z0-9][A-Za-z0-9._@-]*)")
MIN_INTERVAL = 5.0
MAX_INTERVAL = EVERY_MINUTES_MAX * 60.0
PROBE_JOB_ID = "health-probe"

POLLER = "poller"
WAITER = "waiter"
LISTENER = "linear-listener"
TUNNEL = "tunnel"
DASHBOARD = "dashboard"
DASHBOARD_PUSH = "dashboard-push"
DEVICE_PROBE = "device-probe"
SIGNIN_BROKER = "signin-broker"
QA_WORKER = "qa-worker"
SETTINGS_APPLY = "settings-apply"
ACCOUNT_USAGE = "account-usage"
COMPONENTS = (
    POLLER, WAITER, LISTENER, TUNNEL, DASHBOARD, DASHBOARD_PUSH, DEVICE_PROBE, SIGNIN_BROKER,
    SETTINGS_APPLY, ACCOUNT_USAGE, QA_WORKER,
)
USAGE_STALE_SECONDS = usage_refresh.STALE_SECONDS
# Checks of a target, not liveness of a process: the newest check decides.
CHECKS = (DEVICE_PROBE, TUNNEL, DASHBOARD_PUSH)

SETTINGS_APPLY_TABLE = "settings_apply"
SETTINGS_APPLY_SECONDS = 120.0
SETTINGS_APPLY_DOWN_FAILURES = 2
SETTINGS_APPLY_REASON_MAX = 160
_SETTINGS_APPLY_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {SETTINGS_APPLY_TABLE} (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    status TEXT NOT NULL CHECK (status IN ('ok', 'error')),
    at REAL NOT NULL,
    failures INTEGER NOT NULL CHECK (failures >= 0),
    failing_since REAL,
    last_ok_at REAL,
    reason TEXT NOT NULL DEFAULT ''
)
"""
_SETTINGS_APPLY_REASON_DISALLOWED = re.compile(r"[^A-Za-z0-9 ._:/()=,;-]")

UP = "up"
STALE = "stale"
DOWN = "down"

TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
VERSION = re.compile(r"[0-9a-f]{12}|unknown")
_SHA = re.compile(r"[0-9a-f]{40}")
_BOT_HARNESS = {bot: harness for bot, harness in OWNING_BOTS.items()}
_HARNESS_BOT = {harness: bot for bot, harness in OWNING_BOTS.items()}

Log = Callable[[str], None]

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    component TEXT NOT NULL,
    device TEXT NOT NULL,
    bot TEXT NOT NULL DEFAULT '',
    pid INTEGER,
    started_at REAL,
    last_seen REAL,
    version TEXT NOT NULL DEFAULT 'unknown',
    interval_seconds REAL NOT NULL,
    stopped_at REAL,
    checked_at REAL,
    cycle_started_at REAL,
    last_cycle_seconds REAL,
    seen_boot TEXT,
    seen_monotonic REAL,
    checked_boot TEXT,
    down_since REAL,
    active INTEGER,
    PRIMARY KEY (component, device, bot, pid)
)
"""
_ADDED = {"cycle_started_at": "REAL", "last_cycle_seconds": "REAL",
          "seen_boot": "TEXT", "seen_monotonic": "REAL", "checked_boot": "TEXT",
          "down_since": "REAL", "active": "INTEGER"}
_BACKFILL = {"down_since": "COALESCE(last_seen, started_at)"}
_COLUMNS = (
    "component, device, bot, pid, started_at, last_seen, version, "
    "interval_seconds, stopped_at, checked_at, cycle_started_at, last_cycle_seconds, "
    "seen_boot, seen_monotonic, checked_boot, down_since, active"
)
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_BOOT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_FORGET_SUCCESS_FROM_ANOTHER_BOOT = ", ".join(
    f"{column} = CASE WHEN seen_boot <> ?9 THEN NULL ELSE {column} END"
    for column in ("last_seen", "seen_monotonic", "seen_boot")
)
Cycle = Callable[[], "tuple[float | None, float | None]"]


class HealthError(ValueError):
    """A heartbeat value outside the allowlist, or an unreadable health file."""


class Uptime(NamedTuple):
    """Where this boot's monotonic clock stands: it stops while the box is suspended."""

    boot: str
    monotonic: float


def read_uptime(clock: Callable[[], float] = time.time) -> Uptime | None:
    """This boot's id and monotonic clock, or None when the boot id is
    unreadable or `clock` is not the real wall clock."""
    if clock is not time.time:
        return None
    try:
        boot = BOOT_ID.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return Uptime(boot, time.monotonic()) if _BOOT.fullmatch(boot) else None


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def health_path(db: Path) -> Path:
    """orch.db -> orch.health.db, in the same directory."""
    db = Path(db)
    stem = db.name[:-3] if db.name.endswith(".db") else db.name
    return db.with_name(f"{stem}.health.db")


def checkout_sha(root: Path = ROOT, ref: str = "HEAD") -> str | None:
    """The full sha a ref of the checkout names, read from .git without running git."""
    try:
        git = root / ".git"
        if git.is_file():
            text = git.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return None
            git = (root / text.split(":", 1)[1].strip()).resolve()
        common = git
        if (git / "commondir").is_file():
            common = (git / (git / "commondir").read_text(encoding="utf-8").strip()).resolve()
        sha = ref
        if ref == "HEAD":
            sha = (git / "HEAD").read_text(encoding="utf-8").strip()
            if sha.startswith("ref: "):
                ref = sha[5:].strip()
        if not _SHA.fullmatch(sha):
            sha = ""
            for base in (git, common):
                if (base / ref).is_file():
                    sha = (base / ref).read_text(encoding="utf-8").strip()
                    break
            else:
                packed = common / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8").splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref:
                            sha = parts[0]
                            break
        if _SHA.fullmatch(sha):
            return sha
    except (OSError, UnicodeDecodeError):
        pass
    return None


def factory_version(root: Path = ROOT) -> str:
    """The checkout's commit as 12 hex digits, or "unknown"."""
    sha = checkout_sha(root)
    return sha[:12] if sha is not None else "unknown"


LOADED_VERSION = factory_version()
CODE_COMPONENTS = frozenset({POLLER, WAITER, LISTENER, SIGNIN_BROKER, QA_WORKER})


# --- writing ---------------------------------------------------------------------------


def _check(component: str, device: str, bot: str, pid: int, version: str,
           interval: float, devices: Collection[str]) -> None:
    if component not in COMPONENTS:
        raise HealthError(f"unknown component {component!r}")
    if not isinstance(device, str) or not TOKEN.fullmatch(device) or device not in devices:
        raise HealthError("device must be a device machines.yml lists")
    if bot != "" and bot not in OWNING_BOTS:
        raise HealthError("bot must be claude-bot, codex-bot, cursor-bot or gemini-bot")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        raise HealthError("pid must be a positive integer")
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise HealthError("version must be a short git SHA or unknown")
    if (
        isinstance(interval, bool)
        or not isinstance(interval, (int, float))
        or not MIN_INTERVAL <= interval <= MAX_INTERVAL
    ):
        raise HealthError(f"interval must be {MIN_INTERVAL:g} to {MAX_INTERVAL:g} seconds")


def _check_cycle(*values: float | None) -> None:
    for value in values:
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise HealthError("cycle times must be non-negative numbers")


def _sharing(like: Path) -> tuple[int, int | None]:
    try:
        info = like.stat()
        return stat.S_IMODE(info.st_mode) & 0o666, info.st_gid
    except OSError:
        return 0o600, None


def _create(path: Path, like: Path) -> None:
    """Create the health file with orch.db's permission bits and group."""
    mode, gid = _sharing(like)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    except FileExistsError:
        return
    try:
        os.fchmod(fd, mode)
        if gid is not None:
            try:
                os.fchown(fd, -1, gid)
            except OSError:
                pass
    finally:
        os.close(fd)


def share_sidecars(path: Path) -> None:
    """Give the -wal and -shm files the health file's permission bits and group."""
    mode, gid = _sharing(path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.stat().st_uid != os.geteuid():
                continue
            os.chmod(sidecar, mode)
            if gid is not None:
                os.chown(sidecar, -1, gid)
        except OSError:
            pass


@dataclass(frozen=True)
class SettingsApplyStatus:
    status: str
    at: float
    failures: int
    failing_since: float | None
    last_ok_at: float | None
    reason: str


def _settings_apply_reason(reason: str) -> str:
    if not reason:
        return ""
    from lib.redact import redact

    redacted = redact(reason)
    collapsed = " ".join(redacted.split())
    cleaned = _SETTINGS_APPLY_REASON_DISALLOWED.sub("", collapsed)
    return " ".join(cleaned.split())[:SETTINGS_APPLY_REASON_MAX].rstrip()


class HealthStore:
    """Writes heartbeat rows to the health file beside `db`, for `devices` only."""

    def __init__(self, db: Path, *, devices: Collection[str],
                 clock: Callable[[], float] = time.time,
                 uptime: Callable[[], Uptime | None] | None = None):
        self.db = Path(db)
        self.path = health_path(self.db)
        self.devices = frozenset(devices)
        self.clock = clock
        self.uptime = uptime if uptime is not None else (lambda: read_uptime(clock))
        self._prepared: bool = False
        self._tables_prepared: set[str] = set()
        self._prepare_lock = threading.Lock()

    def _connect(self, busy: float = BUSY_SECONDS, *, table: str | None = TABLE) -> sqlite3.Connection:
        if not self.path.exists():
            _create(self.path, self.db)
        connection = sqlite3.connect(self.path, timeout=busy)
        try:
            with self._prepare_lock:
                if not self._prepared:
                    self._prepare(connection)
                    self._prepared = True
                if table is not None and table not in self._tables_prepared:
                    self._prepare_table(connection, table)
                    self._tables_prepared.add(table)
        except BaseException:
            connection.close()
            raise
        return connection

    def _prepare(self, connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA journal_mode = WAL")
        share_sidecars(self.path)

    def _prepare_table(self, connection: sqlite3.Connection, table: str) -> None:
        with connection:
            if table == TABLE:
                connection.execute(_SCHEMA)
                have = {row[1] for row in connection.execute(f"PRAGMA table_info({TABLE})")}
                for column, kind in _ADDED.items():
                    if column not in have:
                        connection.execute(f"ALTER TABLE {TABLE} ADD COLUMN {column} {kind}")
                        if column in _BACKFILL:
                            connection.execute(f"UPDATE {TABLE} SET {column} = {_BACKFILL[column]}")
            elif table == DISK_TABLE:
                connection.execute(_DISK_SCHEMA)
            elif table == SETTINGS_APPLY_TABLE:
                connection.execute(_SETTINGS_APPLY_SCHEMA)
            else:
                raise HealthError(f"unknown table {table!r}")

    def _write(self, sql: str, params: tuple, busy: float = BUSY_SECONDS, *, table: str = TABLE) -> int:
        connection = self._connect(busy, table=table)
        try:
            with connection:
                return connection.execute(sql, params).rowcount
        finally:
            connection.close()

    def _delete_if_table(
        self, table: str, sql: str, params: tuple, busy: float = BUSY_SECONDS
    ) -> int:
        if not self.path.is_file():
            return 0
        connection = self._connect(busy, table=None)
        try:
            with connection:
                exists = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (table,),
                ).fetchone()
                if not exists:
                    return 0
                return connection.execute(sql, params).rowcount
        finally:
            connection.close()

    def beat(
        self,
        component: str,
        device: str,
        *,
        bot: str = "",
        pid: int,
        started_at: float | None = None,
        version: str = "unknown",
        interval: float = BEAT_SECONDS,
        cycle_started_at: float | None = None,
        last_cycle_seconds: float | None = None,
        active: bool | None = None,
        busy: float = BUSY_SECONDS,
    ) -> None:
        _check(component, device, bot, pid, version, interval, self.devices)
        _check_cycle(cycle_started_at, last_cycle_seconds)
        now = float(self.clock())
        seen = self.uptime()
        boot, monotonic = (None, None) if seen is None else (seen.boot, float(seen.monotonic))
        connection = self._connect(busy)
        try:
            with connection:
                connection.execute(
                    f"INSERT INTO {TABLE} ({_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, NULL, ?) "
                    "ON CONFLICT (component, device, bot, pid) DO UPDATE SET "
                    "started_at = excluded.started_at, last_seen = excluded.last_seen, "
                    "version = excluded.version, interval_seconds = excluded.interval_seconds, "
                    "stopped_at = NULL, checked_at = excluded.checked_at, "
                    "cycle_started_at = excluded.cycle_started_at, "
                    "last_cycle_seconds = excluded.last_cycle_seconds, "
                    "seen_boot = excluded.seen_boot, seen_monotonic = excluded.seen_monotonic, "
                    "checked_boot = excluded.checked_boot, down_since = NULL, "
                    "active = excluded.active",
                    (component, device, bot, pid, _real(started_at, now), now, version,
                     float(interval), now, _optional(cycle_started_at),
                     _optional(last_cycle_seconds), boot, monotonic, boot,
                     None if active is None else int(bool(active))),
                )
                connection.execute(
                    f"DELETE FROM {TABLE} WHERE component = ? AND bot = ? AND pid IS NOT ? "
                    "AND (? OR device = ?) "
                    "AND (stopped_at IS NOT NULL "
                    "OR (COALESCE(last_seen, checked_at, 0) < ? - ? * interval_seconds "
                    "AND NOT COALESCE(seen_boot = ? AND seen_monotonic BETWEEN "
                    "? - ? * interval_seconds AND ?, 0)))",
                    (component, bot, pid, component not in CHECKS, device, now, DOWN_BEATS,
                     boot, monotonic, DOWN_BEATS, monotonic),
                )
                _forget_previous_release_checks(connection, component, device, bot, boot,
                                                succeeded=True)
        finally:
            connection.close()

    def checked(
        self,
        component: str,
        device: str,
        *,
        bot: str = "",
        pid: int,
        started_at: float | None = None,
        version: str = "unknown",
        interval: float = BEAT_SECONDS,
        busy: float = BUSY_SECONDS,
    ) -> None:
        """A failed check (an unreachable device or tunnel): recorded, never seen."""
        _check(component, device, bot, pid, version, interval, self.devices)
        now = float(self.clock())
        seen = self.uptime()
        boot = None if seen is None else seen.boot
        connection = self._connect(busy)
        try:
            with connection:
                connection.execute(
                    f"INSERT INTO {TABLE} ({_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL, ?, NULL, NULL, NULL, NULL, ?9, ?5, NULL) "
                    "ON CONFLICT (component, device, bot, pid) DO UPDATE SET "
                    "started_at = excluded.started_at, version = excluded.version, "
                    "interval_seconds = excluded.interval_seconds, stopped_at = NULL, "
                    "checked_at = excluded.checked_at, checked_boot = excluded.checked_boot, "
                    "down_since = COALESCE(down_since, last_seen, excluded.down_since), "
                    f"{_FORGET_SUCCESS_FROM_ANOTHER_BOOT}",
                    (component, device, bot, pid, _real(started_at, now), version,
                     float(interval), now, boot),
                )
                _forget_previous_release_checks(connection, component, device, bot, boot,
                                                succeeded=False)
        finally:
            connection.close()

    def record_disk(self, readings: Iterable[DiskReading], *, busy: float = BUSY_SECONDS) -> None:
        """Replace each reading's (device, kind) row; a failed one stores NULL numbers."""
        readings = tuple(readings)
        for reading in readings:
            _check_disk(reading, self.devices)
        connection = self._connect(busy, table=DISK_TABLE)
        try:
            with connection:
                connection.executemany(
                    f"INSERT OR REPLACE INTO {DISK_TABLE} ({_DISK_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(r.device, str(r.kind), r.size_bytes, r.free_bytes, r.used_percent,
                      float(r.measured_at), r.error) for r in readings],
                )
        finally:
            connection.close()

    def record_settings_apply(
        self,
        *,
        ok: bool,
        reason: str = "",
        now: float | None = None,
        busy: float = BUSY_SECONDS,
    ) -> None:
        at = float(self.clock() if now is None else now)
        if not math.isfinite(at):
            raise HealthError("at must be a finite number")
        if ok:
            self._write(
                f"INSERT INTO {SETTINGS_APPLY_TABLE} "
                "(id, status, at, failures, failing_since, last_ok_at, reason) "
                "VALUES (1, 'ok', ?, 0, NULL, ?, '') "
                "ON CONFLICT (id) DO UPDATE SET "
                "status = 'ok', at = excluded.at, failures = 0, failing_since = NULL, "
                "last_ok_at = excluded.last_ok_at, reason = ''",
                (at, at),
                busy=busy,
                table=SETTINGS_APPLY_TABLE,
            )
            return
        cleaned = _settings_apply_reason(reason)
        self._write(
            f"INSERT INTO {SETTINGS_APPLY_TABLE} "
            "(id, status, at, failures, failing_since, last_ok_at, reason) "
            "VALUES (1, 'error', ?, 1, ?, NULL, ?) "
            "ON CONFLICT (id) DO UPDATE SET "
            "status = 'error', at = excluded.at, "
            f"failures = CASE WHEN {SETTINGS_APPLY_TABLE}.status = 'error' "
            f"THEN {SETTINGS_APPLY_TABLE}.failures + 1 ELSE 1 END, "
            f"failing_since = CASE WHEN {SETTINGS_APPLY_TABLE}.status = 'error' "
            f"THEN COALESCE({SETTINGS_APPLY_TABLE}.failing_since, excluded.failing_since) "
            "ELSE excluded.failing_since END, "
            "reason = excluded.reason",
            (at, at, cleaned),
            busy=busy,
            table=SETTINGS_APPLY_TABLE,
        )

    def stop(self, component: str, device: str, *, bot: str = "", pid: int) -> None:
        """Mark this process's row stopped (a clean exit)."""
        self._write(
            f"UPDATE {TABLE} SET stopped_at = ? WHERE component = ? AND device = ? "
            "AND bot = ? AND pid = ?",
            (float(self.clock()), component, device, bot, pid),
        )

    def delete(self, component: str, device: str, *, bot: str = "", pid: int) -> None:
        """Remove this process's row (a plain `orch wait` that claimed and exited)."""
        self._write(
            f"DELETE FROM {TABLE} WHERE component = ? AND device = ? AND bot = ? AND pid = ?",
            (component, device, bot, pid),
        )

    def forget(self, component: str, *, device: str | None = None, bot: str | None = None) -> int:
        """Remove a retired component's rows (`orch health forget`)."""
        if component not in COMPONENTS:
            raise HealthError(f"unknown component {component!r}")
        if component == ACCOUNT_USAGE:
            raise HealthError(
                "account-usage is derived read-only from orch.db and cannot be forgotten"
            )
        if component == SETTINGS_APPLY:
            if device is not None or bot is not None:
                raise HealthError("settings-apply does not accept device or bot filters")
            return self._delete_if_table(
                SETTINGS_APPLY_TABLE, f"DELETE FROM {SETTINGS_APPLY_TABLE}", ()
            )
        sql = f"DELETE FROM {TABLE} WHERE component = ?"
        params: list = [component]
        if device is not None:
            sql += " AND device = ?"
            params.append(device)
        if bot is not None:
            sql += " AND bot = ?"
            params.append(bot)
        return self._delete_if_table(TABLE, sql, tuple(params))

    def keep_only(self, component: str, devices: Collection[str]) -> None:
        """Remove `component` rows for devices no longer listed (retired probes)."""
        connection = self._connect()
        try:
            with connection:
                for (device,) in connection.execute(
                    f"SELECT device FROM {TABLE} WHERE component = ?", (component,)
                ).fetchall():
                    if device not in devices:
                        connection.execute(
                            f"DELETE FROM {TABLE} WHERE component = ? AND device = ?",
                            (component, device),
                        )
        finally:
            connection.close()


def _forget_previous_release_checks(connection: sqlite3.Connection, component: str, device: str,
                                    bot: str, boot: str | None, *, succeeded: bool) -> None:
    if component in CHECKS and boot is not None:
        connection.execute(
            f"DELETE FROM {TABLE} WHERE component = ? AND device = ? AND bot = ? "
            "AND seen_boot IS NULL AND checked_boot IS NULL AND (? OR last_seen IS NULL)",
            (component, device, bot, succeeded),
        )


def _real(value: float | None, default: float) -> float:
    return float(default if value is None else value)


def _optional(value: float | None) -> float | None:
    return None if value is None else float(value)


# Signals a heartbeat thread never takes, so the kernel delivers them to the
# main thread: `orch wait` blocks SIGINT and SIGTERM there while it claims a
# job (lib/wait.py), and a signal taken by an unblocked heartbeat thread
# would still run its handler in the main thread mid-claim.
BLOCKED_SIGNALS = frozenset({signal.SIGINT, signal.SIGTERM, signal.SIGHUP})


class _Loop:
    """A daemon thread that calls `step` now and then every `interval` seconds,
    counted from each step's start, so a slow step does not stretch the cadence."""

    def __init__(self, name: str, interval: float, step: Callable[[], None], *,
                 block_signals: bool = True):
        self._interval = interval
        self._step = step
        self._block = block_signals
        self._halt = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, *, wait: bool = True) -> None:
        self._halt.set()
        if wait and self._thread.is_alive():
            self._thread.join(timeout=BUSY_SECONDS + 1)

    def _run(self) -> None:
        if self._block:
            signal.pthread_sigmask(signal.SIG_BLOCK, BLOCKED_SIGNALS)
        while not self._halt.is_set():
            started = time.monotonic()
            self._step()
            self._halt.wait(max(0.0, started + self._interval - time.monotonic()))


class Beater:
    """Heartbeats for one process: one row per device, every `interval`.

    `cycle` (the poller's) returns (cycle_started_at, last_cycle_seconds),
    and `active` (the QA worker's) whether it has work in flight, both
    written on each beat.

    Use as a context manager: the thread starts on entry; on exit it stops
    and the rows are marked stopped (`on_exit="stop"`) or removed
    (`"delete"`). A failed write logs one line naming the exception class,
    once until a write succeeds again, and never raises.
    """

    def __init__(
        self,
        db: Path,
        component: str,
        *,
        devices: Sequence[str],
        bot: str = "",
        interval: float = BEAT_SECONDS,
        on_exit: str = "stop",
        store: HealthStore | None = None,
        pid: int | None = None,
        version: str | None = None,
        log: Log = _stderr,
        cycle: Cycle | None = None,
        active: Callable[[], bool] | None = None,
    ):
        if on_exit not in ("stop", "delete"):
            raise ValueError("on_exit must be stop or delete")
        self.devices = tuple(dict.fromkeys(devices)) or (DEFAULT_ORCH_HOST,)
        self.store = store if store is not None else HealthStore(db, devices=self.devices)
        self.component = component
        self.bot = bot
        self.interval = interval
        self.on_exit = on_exit
        self.pid = pid if pid is not None else os.getpid()
        self.version = version if version is not None else LOADED_VERSION
        self.log = log
        self.cycle = cycle
        self.active = active
        self.started_at = float(self.store.clock())
        self._lock = threading.Lock()
        self._closed = False
        self._failing = False
        self._loop = _Loop(f"health-{component}", interval, self.beat_now)

    def beat_now(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                cycle_started_at, last_cycle_seconds = (
                    self.cycle() if self.cycle is not None else (None, None))
                active = self.active() if self.active is not None else None
                for device in self.devices:
                    self.store.beat(
                        self.component, device, bot=self.bot, pid=self.pid,
                        started_at=self.started_at, version=self.version,
                        interval=self.interval, cycle_started_at=cycle_started_at,
                        last_cycle_seconds=last_cycle_seconds, active=active,
                        busy=DB_BUSY_SECONDS,
                    )
                self._failing = False
            except Exception as exc:  # a heartbeat never stops its component
                if not self._failing:
                    self.log(f"health: {self.component} heartbeat failed: {_failure(exc)}")
                self._failing = True

    def start(self) -> Beater:
        self._loop.start()
        return self

    def close(self) -> None:
        self._loop.stop()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            end = self.store.stop if self.on_exit == "stop" else self.store.delete
            for device in self.devices:
                try:
                    end(self.component, device, bot=self.bot, pid=self.pid)
                except Exception:  # the row ages out to down instead
                    pass

    def __enter__(self) -> Beater:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()


def beat_once(
    db: Path,
    component: str,
    *,
    interval: float = BEAT_SECONDS,
    machines: Path | None = None,
    log: Log = _stderr,
    ok: bool = True,
) -> bool:
    """One heartbeat from a short-lived writer (the dashboard push), on the
    orch host; with ok=False, a failed check instead. Never raises: a
    failure is logged and returns False."""
    try:
        config = load_machines(machines)
        store = HealthStore(db, devices=known_devices(config))
        record = store.beat if ok else store.checked
        record(
            component,
            orch_host(config),
            pid=os.getpid(),
            version=LOADED_VERSION,
            interval=min(max(float(interval), MIN_INTERVAL), MAX_INTERVAL),
        )
        return True
    except Exception as exc:
        log(f"health: {component} heartbeat failed: {_failure(exc)}")
        return False


def _failure(exc: Exception) -> str:
    message = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def push_result(db: Path, ok: bool, *, interval: float, log: Log = _stderr) -> bool:
    """`orch poll`'s record of one finished dashboard push (#106)."""
    return beat_once(db, DASHBOARD_PUSH, interval=interval, log=log, ok=ok)


def record_settings_apply(
    db: Path,
    *,
    ok: bool,
    reason: str = "",
    now: float | None = None,
    log: Log = _stderr,
) -> bool:
    try:
        HealthStore(db, devices=()).record_settings_apply(ok=ok, reason=reason, now=now)
        return True
    except Exception as exc:
        log(f"health: settings-apply status not recorded: {_failure(exc)}")
        return False


# --- the device probe -------------------------------------------------------------------


@dataclass(frozen=True)
class ProbeTarget:
    device: str
    target: RemoteTarget


def probe_targets(machines: MachinesConfig | None) -> list[ProbeTarget]:
    """Each enabled, non-placeholder remote device, over its first bot's alias."""
    targets: list[ProbeTarget] = []
    for device in machines.devices if machines is not None else ():
        if device.local or not device.schedulable or not TOKEN.fullmatch(device.name):
            continue
        harness = next(iter(device.harnesses), None)
        if harness is None:
            continue
        target = remote_target(device, harness, PROBE_JOB_ID)
        if target is not None:
            targets.append(ProbeTarget(device.name, target))
    return targets


class DeviceProber:
    """The poller's per-device SSH reachability probe, every PROBE_SECONDS.

    Each device has its own thread, so a device whose SSH hangs until the
    probe timeout never delays another device's probe."""

    def __init__(
        self,
        store: HealthStore,
        targets: Sequence[ProbeTarget],
        transport: Transport,
        *,
        interval: float = PROBE_SECONDS,
        pid: int | None = None,
        version: str | None = None,
        log: Log = _stderr,
    ):
        self.store = store
        self.targets = tuple(targets)
        self.transport = transport
        self.interval = interval
        self.pid = pid if pid is not None else os.getpid()
        self.version = version if version is not None else LOADED_VERSION
        self.log = log
        self.started_at = float(store.clock())
        self._failing: set[str] = set()
        # Not blocked: its ssh children would inherit the mask. It runs only
        # in `orch poll`, which has no claim guard.
        self._loops = [
            _Loop(f"health-device-probe-{item.device}", interval,
                  lambda item=item: self.probe(item), block_signals=False)
            for item in self.targets
        ]

    def forget_others(self) -> None:
        try:
            self.store.keep_only(DEVICE_PROBE, {t.device for t in self.targets})
        except Exception as exc:
            self.log(f"health: device-probe cleanup failed: {type(exc).__name__}")

    def probe(self, item: ProbeTarget) -> None:
        try:
            reached = probe_device(self.transport, item.target)
            record = self.store.beat if reached else self.store.checked
            record(DEVICE_PROBE, item.device, pid=self.pid, started_at=self.started_at,
                   version=self.version, interval=self.interval, busy=DB_BUSY_SECONDS)
            self._failing.discard(item.device)
        except Exception as exc:  # a probe never stops the poller
            if item.device not in self._failing:
                self.log(f"health: device-probe {item.device} failed: {type(exc).__name__}")
            self._failing.add(item.device)

    def probe_once(self) -> None:
        for item in self.targets:
            self.probe(item)

    def __enter__(self) -> DeviceProber:
        self.forget_others()
        for loop in self._loops:
            loop.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for loop in self._loops:
            loop.stop(wait=False)
        for loop in self._loops:
            loop.stop()


# --- the tunnel probe -------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def http_status(url: str, timeout: float) -> int | None:
    """The HTTP status a GET of `url` answers (no proxy, no redirect), or None."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (OSError, ValueError):
        return None


class TunnelProber:
    """The Linear listener's tunnel check: a GET of `public_url` every
    BEAT_SECONDS. Only the listener's own 405 for its path counts as seen;
    a gateway error, another status or no answer is a failed check."""

    def __init__(
        self,
        store: HealthStore,
        device: str,
        url: str,
        *,
        fetch: Callable[[str, float], int | None] = http_status,
        interval: float = BEAT_SECONDS,
        pid: int | None = None,
        version: str | None = None,
        log: Log = _stderr,
    ):
        self.store = store
        self.device = device
        self.url = url
        self.fetch = fetch
        self.interval = interval
        self.pid = pid if pid is not None else os.getpid()
        self.version = version if version is not None else LOADED_VERSION
        self.log = log
        self.started_at = float(store.clock())
        self._failing = False
        self._loop = _Loop("health-tunnel", interval, self.probe_once)

    def probe_once(self) -> None:
        try:
            seen = self.fetch(self.url, TUNNEL_TIMEOUT) == TUNNEL_SEEN
            record = self.store.beat if seen else self.store.checked
            record(TUNNEL, self.device, pid=self.pid, started_at=self.started_at,
                   version=self.version, interval=self.interval, busy=DB_BUSY_SECONDS)
            self._failing = False
        except Exception as exc:  # a probe never stops the listener
            if not self._failing:
                self.log(f"health: tunnel probe failed: {type(exc).__name__}")
            self._failing = True

    def __enter__(self) -> TunnelProber:
        self._loop.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._loop.stop()
        try:
            self.store.stop(TUNNEL, self.device, pid=self.pid)
        except Exception:  # the row ages out to down instead
            pass


# --- what each component beats as ----------------------------------------------------------


def load_machines(path: Path | None) -> MachinesConfig | None:
    """machines.yml (default: the checkout's) or None when absent or invalid."""
    machines_path = path if path is not None else ROOT / "machines.yml"
    try:
        config, findings = load_machines_yml(machines_path)
    except (OSError, ValueError):
        return None
    if config is None or any(item.severity == "error" for item in findings):
        return None
    return config


def known_devices(machines: MachinesConfig | None) -> frozenset[str]:
    """The device names a heartbeat may carry: machines.yml's, plus the orch host."""
    names = {d.name for d in (machines.devices if machines is not None else ())
             if TOKEN.fullmatch(d.name)}
    return frozenset(names | {orch_host(machines)})


def eligible_devices(machines: MachinesConfig | None) -> dict[str, frozenset[str]] | None:
    """harness -> the devices that may run it, or None when machines.yml is unknown."""
    if machines is None:
        return None
    return {
        harness: frozenset(d.name for d in machines.devices if d.eligible(harness))
        for harness in _HARNESS_BOT
    }


def waiter_devices(machines: MachinesConfig | None, bot: str) -> list[str]:
    """The devices a waiter for `bot` claims on, in machines.yml order."""
    harness = _BOT_HARNESS.get(bot)
    names = [
        d.name
        for d in (machines.devices if machines is not None else ())
        if harness is not None and d.eligible(harness) and TOKEN.fullmatch(d.name)
    ]
    return names or [orch_host(machines)]


class PollerBeats:
    """`orch poll`'s heartbeat, the per-device SSH probe and the disk
    readings: start(), stop()."""

    def __init__(self, beater: Beater, prober: DeviceProber, disk: DiskProber):
        self.beater = beater
        self.prober = prober
        self.disk = disk

    def start(self) -> PollerBeats:
        self.beater.start()
        self.prober.__enter__()
        self.disk.__enter__()
        return self

    def stop(self) -> None:
        self.disk.__exit__(None, None, None)
        self.prober.__exit__(None, None, None)
        self.beater.close()

    def __enter__(self) -> PollerBeats:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def poller_beats(
    db: Path,
    machines_path: Path | None,
    *,
    transport: ByteTransport | None = None,
    interval: float = BEAT_SECONDS,
    log: Log = _stderr,
    cycle: Cycle | None = None,
) -> PollerBeats:
    """The poller's beats for `db`, probing machines.yml's remote devices;
    `cycle` reports the poll cycle (`Beater`)."""
    machines = load_machines(machines_path)
    store = HealthStore(db, devices=known_devices(machines))
    if transport is None:
        from lib.remote import SshTransport

        transport = SshTransport()
    host = orch_host(machines)
    targets = probe_targets(machines)
    beater = Beater(db, POLLER, devices=[host], store=store,
                    interval=interval, log=log, cycle=cycle)
    return PollerBeats(beater, DeviceProber(store, targets, transport, log=log),
                       DiskProber(store, host, targets, transport, log=log))


class ListenerBeats:
    """`orch linear-webhook serve`'s heartbeat, plus its tunnel probe when
    `linear_webhook.public_url` is set."""

    def __init__(self, beater: Beater, tunnel: TunnelProber | None):
        self.beater = beater
        self.tunnel = tunnel

    def __enter__(self) -> ListenerBeats:
        self.beater.start()
        if self.tunnel is not None:
            self.tunnel.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        if self.tunnel is not None:
            self.tunnel.__exit__(None, None, None)
        self.beater.close()


def listener_beats(
    db: Path,
    public_url: str | None,
    *,
    machines_path: Path | None = None,
    fetch: Callable[[str, float], int | None] = http_status,
    interval: float = BEAT_SECONDS,
    log: Log = _stderr,
) -> ListenerBeats:
    machines = load_machines(machines_path)
    device = orch_host(machines)
    store = HealthStore(db, devices=known_devices(machines))
    beater = Beater(db, LISTENER, devices=[device], store=store, interval=interval, log=log)
    tunnel = (
        TunnelProber(store, device, public_url, fetch=fetch, interval=interval, log=log)
        if public_url
        else None
    )
    return ListenerBeats(beater, tunnel)


# --- reading -------------------------------------------------------------------------------


class Heartbeat(NamedTuple):
    component: str
    device: str
    bot: str
    pid: int | None
    started_at: float | None
    last_seen: float | None
    version: str
    interval_seconds: float
    stopped_at: float | None
    checked_at: float | None
    cycle_started_at: float | None = None
    last_cycle_seconds: float | None = None
    seen_boot: str | None = None
    seen_monotonic: float | None = None
    checked_boot: str | None = None
    down_since: float | None = None
    active: int | None = None


def read_heartbeats(db: Path) -> tuple[Heartbeat, ...] | None:
    """Every row, read-only; None when no component has ever written."""
    path = health_path(db)
    if not path.is_file():
        return None
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=BUSY_SECONDS)
    try:
        connection.execute("PRAGMA query_only = ON")
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
        ).fetchone()
        if not exists:
            return None
        have = {row[1] for row in connection.execute(f"PRAGMA table_info({TABLE})")}
        columns = ", ".join(
            name if name in have else f"{_BACKFILL.get(name, 'NULL')} AS {name}"
            for name in (part.strip() for part in _COLUMNS.split(","))
        )
        rows = connection.execute(f"SELECT {columns} FROM {TABLE}").fetchall()
    finally:
        connection.close()
    result = []
    for values in rows:
        record = Heartbeat(*values)
        if record.component in COMPONENTS and isinstance(record.interval_seconds, (int, float)):
            result.append(record._replace(interval_seconds=float(record.interval_seconds)))
    return tuple(result)


def _finite_real(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    real = float(value)
    return real if math.isfinite(real) else None


def read_settings_apply(db: Path) -> SettingsApplyStatus | None:
    path = health_path(db)
    if not path.is_file():
        return None
    connection = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS
    )
    try:
        connection.execute("PRAGMA query_only = ON")
        try:
            row = connection.execute(
                f"SELECT status, at, failures, failing_since, last_ok_at, reason "
                f"FROM {SETTINGS_APPLY_TABLE} WHERE id = 1"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
    finally:
        connection.close()
    if row is None:
        return None
    status, at_raw, failures, failing_raw, last_ok_raw, reason = row
    at = _finite_real(at_raw)
    failing_since = None if failing_raw is None else _finite_real(failing_raw)
    last_ok_at = None if last_ok_raw is None else _finite_real(last_ok_raw)
    if (
        status not in ("ok", "error")
        or at is None
        or type(failures) is not int
        or failures < 0
        or (failing_raw is not None and failing_since is None)
        or (last_ok_raw is not None and last_ok_at is None)
        or not isinstance(reason, str)
    ):
        return None
    return SettingsApplyStatus(status, at, failures, failing_since, last_ok_at, reason)


def classify(row: Heartbeat, now: float, uptime: Uptime | None = None) -> tuple[str, str]:
    """(state, reason): up, stale or down by the age of the last beat (`_age`),
    down when it came from an earlier boot; a poller that beats while one cycle runs past SLOW_CYCLE_SECONDS is stale."""
    if row.last_seen is None:
        return DOWN, _never(row.component)
    if row.stopped_at is not None and row.stopped_at >= row.last_seen:
        return DOWN, "stopped"
    if uptime is not None and row.seen_boot is not None and row.seen_boot != uptime.boot:
        return DOWN, f"{_never(row.component)} since reboot"
    interval = max(float(row.interval_seconds), 1.0)
    age = _age(row, now, uptime)
    failed = row.checked_at is not None and row.checked_at > row.last_seen
    if age > DOWN_BEATS * interval:
        state = DOWN
    elif age > STALE_BEATS * interval or failed:
        state = STALE
    else:
        cycle = _cycle_seconds(row, now)
        if row.component == POLLER and cycle is not None and cycle > SLOW_CYCLE_SECONDS:
            return STALE, f"poller slow (cycle {int(cycle)}s)"
        return UP, ""
    if failed and row.component == DASHBOARD_PUSH:
        return state, f"push failing, last pushed {age_text(age)} ago"
    if failed:
        return state, f"unreachable, last reached {age_text(age)} ago"
    return state, f"no heartbeat for {age_text(age)}"


def _age(row: Heartbeat, now: float, uptime: Uptime | None) -> float:
    wall = max(0.0, now - row.last_seen)
    if uptime is None or row.seen_monotonic is None or row.seen_boot != uptime.boot:
        return wall
    awake = uptime.monotonic - row.seen_monotonic
    return min(wall, awake) if awake >= 0 else wall


def _cycle_seconds(row: Heartbeat, now: float) -> float | None:
    return None if row.cycle_started_at is None else max(0.0, now - row.cycle_started_at)


def _never(component: str) -> str:
    if component == DASHBOARD_PUSH:
        return "never pushed"
    return "never reached" if component in (DEVICE_PROBE, TUNNEL) else "never seen"


def label(component: str, bot: str, device: str) -> str:
    who = f"{component} {bot}" if bot else component
    return f"{who} @ {device}"


@dataclass(frozen=True)
class Component:
    component: str
    device: str
    bot: str
    pid: int | None
    state: str
    reason: str
    last_seen: float | None
    started_at: float | None
    version: str
    interval: float = BEAT_SECONDS
    configured: bool = True
    stale_code: bool = False
    last_cycle_seconds: float | None = None
    cycle_seconds: float | None = None
    down_since: float | None = None
    checked_at: float | None = None
    active: bool | None = None

    @property
    def label(self) -> str:
        return label(self.component, self.bot, self.device)

    @property
    def anchor(self) -> str:
        parts = [self.component, self.bot, self.device]
        return "health-" + "-".join(_slug(part) for part in parts if part)


def probe_unanswered(c: Component) -> bool:
    return not (c.last_seen is not None and c.last_seen >= (c.checked_at or 0.0))


@dataclass(frozen=True)
class NoWaiter:
    harness: str
    bot: str
    jobs: tuple[str, ...]

    @property
    def anchor(self) -> str:
        return f"health-waiter-{self.bot}"


@dataclass(frozen=True)
class DeviceSync:
    """One factory checkout's sync state: the box's, or a remote bot's."""

    device: str
    bot: str
    checkout: str
    sha: str | None
    target: str | None
    state: str
    detail: str
    since: float | None
    needs_attention: bool

    @classmethod
    def of(cls, row: device_sync.Row, now: float) -> DeviceSync:
        return cls(row.device, row.bot, row.checkout, row.sha, row.target, row.state,
                   row.detail, row.since, row.needs_attention(now))


def box_sync(device: str, root: Path = ROOT) -> DeviceSync | None:
    """The box checkout's HEAD against its origin/main; None when either is unknown."""
    head = checkout_sha(root)
    target = checkout_sha(root, "refs/remotes/origin/main")
    if head is None or target is None:
        return None
    synced = head == target
    return DeviceSync(device, "", str(root), head, target,
                      device_sync.SYNCED if synced else device_sync.LAGGING,
                      "", None, not synced)


@dataclass(frozen=True)
class Attention:
    kind: str
    label: str
    reason: str
    since: float
    anchor: str


@dataclass(frozen=True)
class HealthReport:
    known: bool
    components: tuple[Component, ...] = ()
    no_waiter: tuple[NoWaiter, ...] = ()
    error: str | None = None
    code_version: str = "unknown"
    devices: tuple[DeviceSync, ...] = ()
    storage: tuple[Storage, ...] = ()
    attention: tuple[Attention, ...] = ()
    disk: tuple[DiskReading, ...] = ()

    @property
    def down(self) -> tuple[Component, ...]:
        """Configured components that are down: what needs attention."""
        return tuple(c for c in self.components if c.state == DOWN and c.configured)

    @property
    def stale_code(self) -> tuple[Component, ...]:
        """Configured components running code older than the checkout."""
        return tuple(c for c in self.components if c.stale_code and c.configured)

    @property
    def devices_out_of_sync(self) -> tuple[DeviceSync, ...]:
        return tuple(d for d in self.devices if d.needs_attention)

    @property
    def storage_alerts(self) -> tuple[Storage, ...]:
        return tuple(s for s in self.storage if s.alert)

    @property
    def disk_alerts(self) -> tuple[DiskReading, ...]:
        return tuple(d for d in self.disk if d.alert)

    def no_waiter_for(self, harness: str) -> NoWaiter | None:
        return next((n for n in self.no_waiter if n.harness == harness), None)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", text)


@dataclass(frozen=True)
class Slot:
    """One expected component: a row for `component` and `bot` on any of `devices`."""

    component: str
    devices: tuple[str, ...]
    bot: str = ""


@dataclass(frozen=True)
class Expected:
    """The components this deployment runs. `covers` names the component
    kinds the registry decides; a row of a covered kind that no slot
    expects is shown but is not down for attention."""

    slots: tuple[Slot, ...]
    covers: frozenset[str]

    def wants(self, component: str, device: str, bot: str) -> bool:
        if component not in self.covers:
            return True
        return any(s.component == component and s.bot == bot and device in s.devices
                   for s in self.slots)


def expected_components(machines: MachinesConfig | None, orch: OrchConfig | None) -> Expected:
    """The poller always; each bot's waiter on one of its eligible devices
    (unless orch.yml lists its harness in `refused_harnesses`) and each probed
    device when machines.yml is known; the Linear listener when orch.yml has
    `linear_webhook`, and its tunnel when that sets `public_url`; the
    dashboard writer when orch.yml pushes the dashboard; the sign-in broker
    when orch.yml sets `dashboard.settings.relay`; the QA worker when a
    project sets `qa_storage`."""
    host = orch_host(machines)
    slots = [Slot(POLLER, (host,))]
    covers = {POLLER}
    refused = frozenset(orch.refused_harnesses) if orch is not None else frozenset()
    if machines is not None:
        covers |= {WAITER, DEVICE_PROBE}
        for bot, harness in OWNING_BOTS.items():
            if harness in refused:
                continue
            devices = tuple(d.name for d in machines.devices
                            if d.eligible(harness) and TOKEN.fullmatch(d.name))
            if devices:
                slots.append(Slot(WAITER, devices, bot))
        slots.extend(Slot(DEVICE_PROBE, (t.device,)) for t in probe_targets(machines))
    if orch is not None:
        covers |= {LISTENER, TUNNEL, DASHBOARD, SIGNIN_BROKER, QA_WORKER}
        if orch.linear_webhook is not None:
            slots.append(Slot(LISTENER, (host,)))
            if orch.linear_webhook.public_url:
                slots.append(Slot(TUNNEL, (host,)))
        if orch.dashboard.push.transport != "none":
            slots.append(Slot(DASHBOARD, (host,)))
        else:
            covers.add(DASHBOARD_PUSH)
        if orch.dashboard.settings is None:
            covers.add(SETTINGS_APPLY)
        if orch.dashboard.settings is not None and orch.dashboard.settings.relay is not None:
            slots.append(Slot(SIGNIN_BROKER, (host,)))
        if any(p.qa_storage is not None for p in orch.projects):
            slots.append(Slot(QA_WORKER, (host,)))
    return Expected(tuple(slots), frozenset(covers))


_RANK = {DOWN: 0, STALE: 1, UP: 2}


def _better(a: Component, b: Component) -> bool:
    return (_RANK[a.state], a.last_seen or 0.0) > (_RANK[b.state], b.last_seen or 0.0)


def _latest_checks(rows: Sequence[Heartbeat], uptime: Uptime | None) -> list[Heartbeat]:
    """A device probe, tunnel check or dashboard push is a fact about its
    target, not about the process that made it: across processes (a poller
    or listener that restarted), the newest check decides, with the newest
    success as its last seen and the earliest outage start as its down
    since. Every other component keeps one row per process."""
    groups: dict[tuple[str, str, str], list[Heartbeat]] = {}
    others = []
    for row in rows:
        if row.component in CHECKS:
            groups.setdefault((row.component, row.device, row.bot), []).append(row)
        else:
            others.append(row)
    merged = []
    for group in groups.values():
        group = _without_earlier_boots_once_this_boot_succeeded(group, uptime)
        last_check = max(group, key=_checked)
        last_success = max(group, key=lambda r: -math.inf if r.last_seen is None else r.last_seen)
        merged.append(last_check._replace(
            last_seen=last_success.last_seen,
            seen_boot=last_success.seen_boot,
            seen_monotonic=last_success.seen_monotonic,
            checked_at=_checked(last_check),
            down_since=min((r.down_since for r in group if r.down_since is not None), default=None),
        ))
    return others + merged


def _without_earlier_boots_once_this_boot_succeeded(
        group: list[Heartbeat], uptime: Uptime | None) -> list[Heartbeat]:
    if uptime is None or all(r.seen_boot != uptime.boot for r in group):
        return group
    return [r for r in group if (r.checked_boot or r.seen_boot) in (uptime.boot, None)]


def _checked(row: Heartbeat) -> float:
    return max(row.checked_at or 0.0, row.last_seen or 0.0)


def _usage_stale_reason(item: usage_refresh.StaleAccount) -> str:
    base = (
        "usage never refreshed"
        if item.age_seconds is None
        else f"usage stale ({age_text(item.age_seconds)} old)"
    )
    return f"{base}: {item.failure_reason}" if item.failure_reason else base


def build_report(
    rows: Sequence[Heartbeat] | None,
    now: float,
    *,
    queued: Iterable[tuple[str, str]] = (),
    eligible: Mapping[str, Collection[str]] | None = None,
    expected: Expected | None = None,
    checkout_version: str = "unknown",
    devices: Sequence[DeviceSync] = (),
    tunnel_held: str | None = None,
    tunnel_held_since: float | None = None,
    tunnel_alert_seconds: float | None = None,
    uptime: Uptime | None = None,
    settings_apply: SettingsApplyStatus | None = None,
    stale_usage: Sequence[usage_refresh.StaleAccount] = (),
) -> HealthReport:
    """Classify every row and flag queued jobs no live waiter can take.

    `queued` is (job id, recipient) per queued job; `eligible` maps a harness
    to the devices that may run it (None: any device counts); `expected` is
    the registry of components that should be running (default: the poller
    on the box); `checkout_version` is the checkout's commit: a poller,
    waiter or listener whose row names another known commit runs stale
    code; `devices` are the factory checkouts' sync states; `tunnel_held`
    is the `PORT on HOST` the tunnel loop gave up on, if any, and
    `tunnel_held_since` when it wrote that record; a tunnel down longer than
    `tunnel_alert_seconds` needs attention (None: never), as does a device
    probe down longer than DEVICE_UNREACHABLE_SECONDS; while a configured
    probe is down, its device's waiters are down; `uptime`
    is the reader's boot and monotonic clock at `now` (`_age`)."""
    checkout = checkout_version
    checkouts = tuple(devices)
    settings_down = (
        settings_apply is not None
        and settings_apply.status == "error"
        and settings_apply.failures >= SETTINGS_APPLY_DOWN_FAILURES
    )
    has_heartbeats = rows is not None or bool(tunnel_held)
    if not has_heartbeats and not settings_down and not stale_usage:
        return HealthReport(known=False, code_version=checkout, devices=checkouts)
    registry = expected if expected is not None else Expected(
        (Slot(POLLER, (DEFAULT_ORCH_HOST,)),), frozenset({POLLER}))
    best: dict[tuple[str, str, str], Component] = {}
    for row in _latest_checks(rows or (), uptime):
        state, reason = classify(row, now, uptime)
        item = Component(
            component=row.component,
            device=row.device,
            bot=row.bot,
            pid=row.pid,
            state=state,
            reason=reason,
            last_seen=row.last_seen,
            started_at=row.started_at,
            down_since=row.down_since,
            checked_at=row.checked_at,
            version=row.version,
            interval=row.interval_seconds,
            configured=registry.wants(row.component, row.device, row.bot),
            stale_code=_stale(row.component, row.version, checkout),
            last_cycle_seconds=row.last_cycle_seconds,
            cycle_seconds=_cycle_seconds(row, now),
            active=None if row.active is None else bool(row.active),
        )
        key = (row.component, row.device, row.bot)
        if key not in best or _better(item, best[key]):
            best[key] = item
    components = list(best.values())
    if has_heartbeats:
        for slot in registry.slots:
            if not any(c.component == slot.component and c.bot == slot.bot
                       and c.device in slot.devices for c in components):
                components.append(Component(slot.component, slot.devices[0], slot.bot, None, DOWN,
                                            _never(slot.component), None, None, "unknown"))
    if tunnel_held:
        components = [replace(c, state=DOWN, reason=f"{PORT_HELD}: {tunnel_held}")
                      if c.component == TUNNEL else c for c in components]
    unreachable = {c.device: c for c in components
                   if c.component == DEVICE_PROBE and c.state == DOWN and c.configured}
    components = [replace(c, state=DOWN, reason=f"device {unreachable[c.device].reason}")
                  if c.component == WAITER and c.state != DOWN and c.device in unreachable else c
                  for c in components]
    if settings_down:
        host = next((s.devices[0] for s in registry.slots if s.component == POLLER and s.devices),
                    DEFAULT_ORCH_HOST)
        n = settings_apply.failures
        reason_text = (
            f"{n} failed passes in a row: {settings_apply.reason}"
            if settings_apply.reason
            else f"{n} failed passes in a row"
        )
        components.append(
            Component(
                SETTINGS_APPLY,
                host,
                "",
                None,
                DOWN,
                reason_text,
                last_seen=settings_apply.last_ok_at,
                started_at=None,
                version="unknown",
                interval=SETTINGS_APPLY_SECONDS,
                configured=registry.wants(SETTINGS_APPLY, host, ""),
                down_since=settings_apply.failing_since,
                checked_at=settings_apply.at,
            )
        )
    for item in stale_usage:
        components.append(
            Component(
                ACCOUNT_USAGE,
                item.device,
                item.account,
                None,
                STALE,
                _usage_stale_reason(item),
                last_seen=item.refreshed_at,
                started_at=None,
                version="unknown",
                interval=float(USAGE_STALE_SECONDS),
                configured=True,
            )
        )
    components.sort(key=lambda c: (COMPONENTS.index(c.component), c.bot, c.device))
    flags = []
    if has_heartbeats:
        jobs: dict[str, list[str]] = {}
        for job_id, recipient in queued:
            if recipient in _HARNESS_BOT:
                jobs.setdefault(recipient, []).append(job_id)
        for harness in sorted(jobs):
            bot = _HARNESS_BOT[harness]
            devices = None if eligible is None else eligible.get(harness, frozenset())
            live = any(
                c.component == WAITER and c.bot == bot and c.state != DOWN
                and (devices is None or c.device in devices)
                for c in components
            )
            if not live:
                flags.append(NoWaiter(harness, bot, tuple(jobs[harness])))
    attention = []
    for c in components:
        if c.component == DEVICE_PROBE and c.device in unreachable:
            since = _down_since(c, None)
            if since is not None and now - since > DEVICE_UNREACHABLE_SECONDS:
                attention.append(Attention(DEVICE_UNREACHABLE, c.label, c.reason, since, c.anchor))
            continue
        if (tunnel_alert_seconds is None or c.component != TUNNEL or c.state != DOWN
                or not c.configured):
            continue
        since = _down_since(c, tunnel_held_since)
        if since is not None and now - since > tunnel_alert_seconds:
            attention.append(Attention(TUNNEL_DOWN, c.label, c.reason, since, c.anchor))
    return HealthReport(known=has_heartbeats, components=tuple(components), no_waiter=tuple(flags),
                        code_version=checkout, devices=checkouts, attention=tuple(attention))


def _down_since(c: Component, held_since: float | None) -> float | None:
    checked = c.last_seen if c.last_seen is not None else c.down_since
    return min((t for t in (held_since, checked) if t is not None), default=None)


def _stale(component: str, version: str, checkout: str) -> bool:
    return (component in CODE_COMPONENTS and "unknown" not in (version, checkout)
            and version != checkout)


def load_report(
    db: Path,
    now: float,
    *,
    queued: Iterable[tuple[str, str]] = (),
    machines: MachinesConfig | None = None,
    orch: OrchConfig | None = None,
    root: Path | None = None,
    uptime: Uptime | None = None,
) -> HealthReport:
    """`build_report` from the health file and orch.db's `device_sync` rows;
    an unreadable health file is reported (`error`, which needs attention),
    not raised."""
    box = box_sync(orch_host(machines), ROOT if root is None else root)
    devices = ((box,) if box is not None else ()) + tuple(
        DeviceSync.of(row, now) for row in read_device_sync(db))
    disk = expected_disk(read_disk(db), machines, now)
    try:
        rows = read_heartbeats(db)
        settings_apply = read_settings_apply(db)
    except (sqlite3.Error, OSError) as exc:
        return HealthReport(known=False, error=f"cannot read {health_path(db).name}: {type(exc).__name__}",
                            code_version=factory_version(), devices=devices, disk=disk)
    held, held_since = _read_held(db) or (None, None)
    webhook = orch.linear_webhook if orch is not None else None
    refused = frozenset(orch.refused_harnesses) if orch is not None else frozenset()
    stale_usage = read_usage_staleness(db, machines, now, refused_harnesses=refused)
    report = build_report(rows, now, queued=queued, eligible=eligible_devices(machines),
                          expected=expected_components(machines, orch),
                          checkout_version=factory_version(), devices=devices,
                          tunnel_held=held, tunnel_held_since=held_since,
                          tunnel_alert_seconds=None if webhook is None else webhook.tunnel_alert_minutes * 60,
                          uptime=uptime, settings_apply=settings_apply,
                          stale_usage=stale_usage)
    return replace(report, disk=disk)


def read_tunnel_held(db: Path) -> str | None:
    """`PORT on HOST` from the tunnel loop's held record beside orch.db, if any."""
    held = _read_held(db)
    return held[0] if held else None


def _read_held(db: Path) -> tuple[str, float] | None:
    try:
        with open(db.parent / TUNNEL_HELD, encoding="utf-8") as record:
            text = record.read().strip()
            written = os.fstat(record.fileno()).st_mtime
    except OSError:
        return None
    match = _HELD_RECORD.fullmatch(text)
    return (f"{match[1]} on {match[2]}", written) if match else None


_T = TypeVar("_T")
_SQLITE_MAGIC = b"SQLite format 3\x00"
_IDLE_READ_ATTEMPTS = 4
_HASH_CHUNK_BYTES = 65536
_IdleWalMode = Literal["active", "non_wal", "idle_wal"]


class _IdleWalFingerprint(NamedTuple):
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    digest: bytes


def _sidecars_exist(resolved: Path) -> bool:
    return Path(f"{resolved}-wal").exists() or Path(f"{resolved}-shm").exists()


def _idle_wal_fingerprint(resolved: Path) -> tuple[_IdleWalMode, _IdleWalFingerprint | None]:
    if _sidecars_exist(resolved):
        return ("active", None)
    with open(resolved, "rb") as handle:
        st = os.fstat(handle.fileno())
        first = handle.read(_HASH_CHUNK_BYTES)
        if len(first) < 20 or first[:16] != _SQLITE_MAGIC or first[18:20] != b"\x02\x02":
            return ("non_wal", None)
        hasher = hashlib.blake2b(first, digest_size=32)
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            hasher.update(chunk)
    if _sidecars_exist(resolved):
        return ("active", None)
    return (
        "idle_wal",
        _IdleWalFingerprint(
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            st.st_ctime_ns,
            hasher.digest(),
        ),
    )


@contextlib.contextmanager
def _open_orch_direct(resolved: Path, *, immutable: bool) -> Iterator[sqlite3.Connection]:
    query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    connection = sqlite3.connect(
        resolved.as_uri() + query,
        uri=True,
        timeout=DB_BUSY_SECONDS,
        isolation_level=None,
    )
    try:
        connection.execute("PRAGMA query_only = ON")
        yield connection
    finally:
        connection.close()


def _read_orch_ro(db: Path, read: Callable[[sqlite3.Connection], _T]) -> _T:
    for _ in range(_IDLE_READ_ATTEMPTS):
        resolved = db.resolve()
        mode, before = _idle_wal_fingerprint(resolved)
        if mode != "idle_wal":
            with _open_orch_direct(resolved, immutable=False) as connection:
                return read(connection)
        try:
            with _open_orch_direct(resolved, immutable=True) as connection:
                result = read(connection)
        except (sqlite3.Error, ValueError):
            after_resolved = db.resolve()
            after_mode, after = _idle_wal_fingerprint(after_resolved)
            if after_resolved == resolved and after_mode == "idle_wal" and after == before:
                raise
            continue
        after_resolved = db.resolve()
        after_mode, after = _idle_wal_fingerprint(after_resolved)
        if after_resolved == resolved and after_mode == "idle_wal" and after == before:
            return result
    with _open_orch_direct(db.resolve(), immutable=False) as connection:
        return read(connection)


def read_device_sync(db: Path) -> list[device_sync.Row]:
    """orch.db's `device_sync` rows, read-only; none when the database or table is unreadable."""
    if not db.is_file():
        return []
    try:
        return _read_orch_ro(db, device_sync.read)
    except (sqlite3.Error, OSError, ValueError):
        return []


def read_usage_staleness(
    db: Path,
    machines: MachinesConfig | None,
    now: float,
    *,
    max_age_seconds: float = USAGE_STALE_SECONDS,
    refused_harnesses: Collection[str] = (),
) -> tuple[usage_refresh.StaleAccount, ...]:
    if machines is None or not db.is_file():
        return ()
    try:
        return _read_orch_ro(
            db,
            lambda connection: tuple(
                usage_refresh.stale_accounts(
                    connection,
                    machines,
                    now,
                    max_age_seconds=max_age_seconds,
                    refused_harnesses=refused_harnesses,
                )
            ),
        )
    except (sqlite3.Error, OSError, ValueError):
        return ()


# --- storage ---------------------------------------------------------------------------------

INODE_ALERT_PERCENT = 85
STORAGE_TIMEOUT = 15.0
DISK_ALERT_GIB = 300


def disk_alert_bytes(environ: Mapping[str, str] = os.environ) -> int:
    try:
        gib = float(environ.get("ORCH_DISK_ALERT_GIB", DISK_ALERT_GIB))
    except ValueError:
        gib = DISK_ALERT_GIB
    if not 0 < gib < math.inf:
        gib = DISK_ALERT_GIB
    return int(gib * 2**30)


DISK_ALERT_BYTES = disk_alert_bytes()


@dataclass(frozen=True)
class Storage:
    device: str
    path: str
    disk: int | None
    inodes: int | None
    free: int | None = None
    error: str | None = None
    used_bytes: int | None = None

    @property
    def alert(self) -> bool:
        return self.inodes is not None and self.inodes >= INODE_ALERT_PERCENT


def _df_percent(used: int, free: int) -> int | None:
    return math.ceil(used * 100 / (used + free)) if used + free > 0 else None


def _mount(path: Path) -> Path:
    path = path.resolve()
    while not os.path.ismount(path):
        path = path.parent
    return path


def box_storage(device: str, paths: Iterable[Path],
                statvfs: Callable[[Path], os.statvfs_result] = os.statvfs) -> list[Storage]:
    seen: set[Path] = set()
    found = []
    for path in paths:
        try:
            mount = _mount(path)
            if mount in seen:
                continue
            seen.add(mount)
            st = statvfs(mount)
        except OSError as exc:
            found.append(Storage(device, str(path), None, None, error=type(exc).__name__))
            continue
        found.append(Storage(device, str(mount),
                             _df_percent(st.f_blocks - st.f_bfree, st.f_bavail),
                             _df_percent(st.f_files - st.f_ffree, st.f_ffree),
                             st.f_bavail * st.f_frsize,
                             used_bytes=(st.f_blocks - st.f_bfree) * st.f_frsize))
    return found


def df_script(directory: str) -> str:
    path = shlex.quote(directory)
    return f"exec env -u DF_BLOCK_SIZE -u BLOCK_SIZE -u BLOCKSIZE LC_ALL=C sh -c {shlex.quote(f'df -Pk {path} && df -i {path}')}"


class DfReading(NamedTuple):
    disk: int | None
    inodes: int | None
    free: int | None


def parse_df(text: str) -> DfReading:
    """The filesystem and mount names may both hold spaces."""
    columns: dict[str, str] = {}
    free_bytes = None
    for table in re.split(r"^(?=Filesystem)", text, flags=re.MULTILINE):
        lines = table.split("\n", 1)
        if len(lines) < 2:
            continue
        names = lines[0].lower().split()[1:-2]
        if not names:
            continue
        value = r"(?:-?\d+%?|-)"
        row = re.match(rf".*?\s({value}(?:\s+{value}){{{len(names) - 1}}})\s+/",
                       " ".join(lines[1].split()))
        if row is None:
            continue
        table_columns = dict(zip(names, row.group(1).split()))
        for name, found in table_columns.items():
            columns.setdefault(name, found)
        # BSD's `df -i` table reports `available` in 512-byte blocks; only `df -Pk`'s counts are KiB.
        if "1024-blocks" in table_columns and free_bytes is None:
            try:
                free_bytes = max(0, int(table_columns.get("available", table_columns.get("avail", "")))) * 1024
            except ValueError:
                pass

    def pair(used: str, free: tuple[str, ...]) -> int | None:
        spare = next((columns[f] for f in free if f in columns), None)
        if used not in columns or spare is None:
            return None
        try:
            return _df_percent(int(columns[used]), int(spare))
        except ValueError:
            return None

    return DfReading(pair("used", ("available", "avail")), pair("iused", ("ifree",)), free_bytes)


def remote_storage(transport: ByteTransport, item: ProbeTarget,
                   timeout: float = STORAGE_TIMEOUT) -> Storage:
    path = item.target.workdir_root
    result = transport.exchange(ssh_argv(item.target, df_script(path)), timeout=timeout)
    disk, inodes, free = parse_df(result.stdout.decode("utf-8", "replace"))
    if result.code != 0 or (disk is None and inodes is None):
        return Storage(item.device, path, disk, inodes, free, f"df exited {result.code}")
    return Storage(item.device, path, disk, inodes, free)


def measure_storage(machines: MachinesConfig | None, db: Path,
                    transport: ByteTransport) -> tuple[Storage, ...]:
    box = box_storage(orch_host(machines), (ROOT, db.parent, Path("/tmp")))
    targets = probe_targets(machines)
    if not targets:
        return tuple(box)
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        return (*box, *pool.map(lambda item: remote_storage(transport, item), targets))


VHDX_PATH = r"B:\WSL\Ubuntu-24.04\ext4.vhdx"
DISK_SECONDS = 300.0
DISK_STALE_SECONDS = 3 * DISK_SECONDS
DISK_TABLE = "disk"
_DISK_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {DISK_TABLE} (
    device TEXT NOT NULL,
    kind TEXT NOT NULL,
    size_bytes INTEGER,
    free_bytes INTEGER,
    used_percent INTEGER,
    measured_at REAL NOT NULL,
    error TEXT,
    PRIMARY KEY (device, kind)
)
"""
HEAL_TABLE = "self_heal"
HEAL_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {HEAL_TABLE} (
    component TEXT NOT NULL,
    device TEXT NOT NULL,
    bot TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL,
    decision TEXT NOT NULL,
    code TEXT NOT NULL,
    until REAL,
    restarted_at REAL,
    exit_code INTEGER,
    pass_at REAL NOT NULL,
    account TEXT,
    PRIMARY KEY (component, device, bot)
)
"""
_DISK_COLUMNS = "device, kind, size_bytes, free_bytes, used_percent, measured_at, error"
_DISK_ERROR = re.compile(r"[A-Za-z0-9 ._-]{1,40}")
GIB = 1024**3
DISK_VHDX_ALERT_GB = 400
DISK_WINDOWS_FREE_ALERT_GB = 200
DISK_DEVICE_USED_ALERT_PERCENT = 85
DISK_DEVICE_FREE_ALERT_GB = 20


class DiskKind(StrEnum):
    VHDX = "vhdx"
    WINDOWS = "windows"
    DEVICE = "device"


@dataclass(frozen=True)
class DiskReading:
    device: str
    kind: DiskKind
    size_bytes: int | None
    free_bytes: int | None
    used_percent: int | None
    measured_at: float | None
    error: str | None = None

    @property
    def reading(self) -> bool:
        return any(value is not None for value in (self.size_bytes, self.free_bytes, self.used_percent))

    @property
    def alert(self) -> str | None:
        return ", ".join(text for crossed, text in _DISK_LINES[self.kind] if crossed(self)) or None

    @property
    def figure(self) -> str:
        parts = []
        if self.size_bytes is not None:
            parts.append(f"{_whole_gb_floor(self.size_bytes)} GB")
        if self.used_percent is not None:
            parts.append(f"{self.used_percent}% used")
        if self.free_bytes is not None:
            parts.append(f"{_whole_gb_floor(self.free_bytes)} GB free")
        if parts:
            return ", ".join(parts)
        return f"no reading ({self.error})" if self.error else "no reading"

    @property
    def label(self) -> str:
        return _DISK_KIND_LABEL[self.kind]

    @property
    def anchor(self) -> str:
        return f"disk-{_slug(self.device)}-{self.kind}"


def _whole_gb_floor(n: int) -> int:
    return n // GIB


def _at_or_over(field: str, line: int) -> Callable[[DiskReading], bool]:
    return lambda d: getattr(d, field) is not None and getattr(d, field) >= line


def _under(field: str, line: int) -> Callable[[DiskReading], bool]:
    return lambda d: getattr(d, field) is not None and getattr(d, field) < line


_DISK_LINES: dict[DiskKind, tuple[tuple[Callable[[DiskReading], bool], str], ...]] = {
    DiskKind.VHDX: (
        (_at_or_over("size_bytes", DISK_VHDX_ALERT_GB * GIB), f"at or over {DISK_VHDX_ALERT_GB} GB"),),
    DiskKind.WINDOWS: (
        (_under("free_bytes", DISK_WINDOWS_FREE_ALERT_GB * GIB), f"under {DISK_WINDOWS_FREE_ALERT_GB} GB free"),),
    DiskKind.DEVICE: (
        (_at_or_over("used_percent", DISK_DEVICE_USED_ALERT_PERCENT),
         f"at or over {DISK_DEVICE_USED_ALERT_PERCENT}% used"),
        (_under("free_bytes", DISK_DEVICE_FREE_ALERT_GB * GIB), f"under {DISK_DEVICE_FREE_ALERT_GB} GB free"),
    ),
}


_DISK_KIND_LABEL = {
    DiskKind.VHDX: f"{PureWindowsPath(VHDX_PATH).parent.name} VHDX",
    DiskKind.WINDOWS: f"{PureWindowsPath(VHDX_PATH).drive} (Windows volume)",
    DiskKind.DEVICE: "disk",
}


def _no_reading(device: str, kind: DiskKind, measured_at: float | None, error: str) -> DiskReading:
    return DiskReading(device, kind, None, None, None, measured_at, error)


def _check_disk(r: DiskReading, devices: Collection[str]) -> None:
    if r.device not in devices:
        raise HealthError("device must be a device machines.yml lists")
    if r.kind not in set(DiskKind):
        raise HealthError(f"unknown disk kind {r.kind!r}")
    for value in (r.size_bytes, r.free_bytes, r.used_percent):
        if value is not None and (type(value) is not int or value < 0):
            raise HealthError("disk numbers must be non-negative integers")
    if type(r.measured_at) not in (int, float) or not math.isfinite(r.measured_at):
        raise HealthError("measured_at must be a number")
    if r.error is not None and not (isinstance(r.error, str) and _DISK_ERROR.fullmatch(r.error)):
        raise HealthError("a disk error must be 1 to 40 letters, digits, spaces, dots, dashes or underscores")


def read_vhdx(device: str, now: float, path: str = VHDX_PATH, mounts: Path = Path("/mnt"),
              stat: Callable[[Path], os.stat_result] = os.stat,
              statvfs: Callable[[Path], os.statvfs_result] = os.statvfs,
              ismount: Callable[[str], bool] = os.path.ismount) -> tuple[DiskReading, DiskReading]:
    """The image's size and its volume's free space, each read on its own.
    An unmounted volume's directory is the Linux root filesystem, so neither
    is read then."""
    windows = PureWindowsPath(path)
    volume = mounts / windows.drive[0].lower()
    if not ismount(os.path.realpath(volume)):
        return (_no_reading(device, DiskKind.VHDX, now, "not mounted"),
                _no_reading(device, DiskKind.WINDOWS, now, "not mounted"))
    try:
        image = DiskReading(device, DiskKind.VHDX, stat(volume.joinpath(*windows.parts[1:])).st_size,
                            None, None, now)
    except OSError as exc:
        image = _no_reading(device, DiskKind.VHDX, now, type(exc).__name__)
    try:
        st = statvfs(volume)
        free = DiskReading(device, DiskKind.WINDOWS, None, st.f_bavail * st.f_frsize,
                           _df_percent(st.f_blocks - st.f_bfree, st.f_bavail), now)
    except OSError as exc:
        free = _no_reading(device, DiskKind.WINDOWS, now, type(exc).__name__)
    return image, free


def _device_reading(s: Storage, now: float) -> DiskReading:
    if s.error is not None:
        return _no_reading(s.device, DiskKind.DEVICE, now, s.error)
    return DiskReading(s.device, DiskKind.DEVICE, None, s.free, s.disk, now)


class DiskProber:
    """The poller's disk readings, every DISK_SECONDS: the orch host's image,
    Windows volume and checkout filesystem, and each probed device's
    workdir_root over SSH. One failed probe is its own row's error."""

    def __init__(
        self,
        store: HealthStore,
        host: str,
        targets: Sequence[ProbeTarget],
        transport: ByteTransport,
        *,
        interval: float = DISK_SECONDS,
        log: Log = _stderr,
    ):
        self.store = store
        self.host = host
        self.targets = tuple(t for t in targets if t.device != host)
        self.transport = transport
        self.log = log
        self.read_vhdx: Callable[[str, float], tuple[DiskReading, ...]] = read_vhdx
        self.statvfs: Callable[[Path], os.statvfs_result] = os.statvfs
        self._failing: set[tuple[str, str]] = set()
        self._write_failing = False
        # Not blocked, as DeviceProber's: its ssh children would inherit the mask.
        self._loop = _Loop("health-disk", interval, self.measure_once, block_signals=False)

    def _measured(self, device: str, kinds: tuple[DiskKind, ...], now: float,
                  measure: Callable[[], tuple[DiskReading, ...]]) -> tuple[DiskReading, ...]:
        key = (device, str(kinds[0]))
        try:
            readings = measure()
        except Exception as exc:
            if key not in self._failing:
                self.log(f"health: disk {kinds[0]} on {device} failed: {type(exc).__name__}")
            self._failing.add(key)
            return tuple(_no_reading(device, kind, now, type(exc).__name__) for kind in kinds)
        self._failing.discard(key)
        return readings

    def measure_once(self) -> None:
        now = float(self.store.clock())
        readings = [
            *self._measured(self.host, (DiskKind.VHDX, DiskKind.WINDOWS), now,
                            lambda: self.read_vhdx(self.host, now)),
            *self._measured(self.host, (DiskKind.DEVICE,), now, lambda: (
                _device_reading(box_storage(self.host, [ROOT], self.statvfs)[0], now),)),
        ]
        with ThreadPoolExecutor(max_workers=max(1, len(self.targets))) as pool:
            for rows in pool.map(lambda item: self._remote(item, now), self.targets):
                readings.extend(rows)
        try:
            self.store.record_disk(readings, busy=DB_BUSY_SECONDS)
            self._write_failing = False
        except Exception as exc:
            if not self._write_failing:
                self.log(f"health: disk write failed: {type(exc).__name__}")
            self._write_failing = True

    def _remote(self, item: ProbeTarget, now: float) -> tuple[DiskReading, ...]:
        return self._measured(item.device, (DiskKind.DEVICE,), now, lambda: (
            _device_reading(remote_storage(self.transport, item), now),))

    def __enter__(self) -> DiskProber:
        self._loop.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._loop.stop()


def read_disk(db: Path) -> tuple[DiskReading, ...]:
    """Every stored disk row, read-only; none when the file or table is unreadable."""
    path = health_path(db)
    if not path.is_file():
        return ()
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=BUSY_SECONDS)
        try:
            connection.execute("PRAGMA query_only = ON")
            rows = connection.execute(f"SELECT {_DISK_COLUMNS} FROM {DISK_TABLE}").fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        return ()
    kinds = {str(kind): kind for kind in DiskKind}
    return tuple(
        DiskReading(device, kinds[kind], size, free, used, float(at), error)
        for device, kind, size, free, used, at, error in rows
        if kind in kinds and type(at) in (int, float)
    )


def expected_disk(rows: Iterable[DiskReading], machines: MachinesConfig | None,
                  now: float) -> tuple[DiskReading, ...]:
    """The host's three rows, then each other machines.yml device's own disk,
    in machines.yml order; what was not measured, or not lately, has no numbers."""
    host = orch_host(machines)
    probed = {t.device for t in probe_targets(machines)} | {host}
    wanted = [(host, kind) for kind in DiskKind] + [
        (d.name, DiskKind.DEVICE) for d in (machines.devices if machines is not None else ())
        if TOKEN.fullmatch(d.name) and d.name != host]
    stored = {(r.device, r.kind): r for r in rows}
    found = []
    for device, kind in wanted:
        r = stored.get((device, kind))
        if device not in probed:
            found.append(_no_reading(device, kind, None, "not probed"))
        elif r is None:
            found.append(_no_reading(device, kind, None, "never measured"))
        elif now - r.measured_at > DISK_STALE_SECONDS:
            found.append(_no_reading(device, kind, r.measured_at, "stale"))
        else:
            found.append(r)
    return tuple(found)


# --- text ------------------------------------------------------------------------------------


def et(when: float) -> str:
    """A Unix time in US Eastern time, e.g. "Nov 12 9:19:05 PM ET"."""
    utc = datetime.fromtimestamp(when, tz=timezone.utc)
    local = utc + timedelta(hours=-4 if _eastern_dst(utc) else -5)
    hour = local.hour % 12 or 12
    half = "AM" if local.hour < 12 else "PM"
    return f"{local:%b} {local.day} {hour}:{local:%M:%S} {half} ET"


def _eastern_dst(utc: datetime) -> bool:
    """US daylight time: 2 AM on the second Sunday of March to 2 AM on the first Sunday of November."""
    start = _sunday(utc.year, 3, 2) + timedelta(hours=7)  # 2 AM EST
    end = _sunday(utc.year, 11, 1) + timedelta(hours=6)  # 2 AM EDT
    return start <= utc < end


def _sunday(year: int, month: int, nth: int) -> datetime:
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))


def age_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _component_line(c: Component, code_version: str, now: float) -> str:
    notes = [c.reason] if c.reason else []
    if c.last_cycle_seconds is not None:
        notes.append(f"last cycle {int(c.last_cycle_seconds)}s")
    reason = f" ({', '.join(notes)})" if notes else ""
    if not c.configured:
        reason += " (not configured)"
    if c.stale_code:
        reason += f", stale code (running {c.version}, checkout {code_version})"
    if c.last_seen is None:
        seen = "never seen"
    else:
        seen = f"last seen {et(c.last_seen)} ({age_text(now - c.last_seen)} ago)"
    pid = f", pid {c.pid}" if c.pid is not None else ""
    return f"  {c.label} {c.state}{reason}, {seen}{pid}"


def render_lines(report: HealthReport, now: float) -> list[str]:
    """The Health section of `orch status` and `orch health`."""
    devices = [_device_line(d) for d in report.devices if d.state != device_sync.SYNCED]
    storage = [_storage_line(s) for s in report.storage] + [_disk_line(d) for d in report.disk]
    if report.error is not None:
        return ["Health", f"  unknown: {report.error}", *storage, *devices]
    if not report.known:
        return [
            "Health",
            "  no heartbeats recorded yet",
            *(_component_line(c, report.code_version, now) for c in report.components),
            *storage,
            *devices,
        ]
    header = f"{len(report.components)} components, {len(report.down)} down"
    if report.stale_code:
        header += f", {len(report.stale_code)} stale code"
    if report.devices_out_of_sync:
        header += f", {len(report.devices_out_of_sync)} devices out of sync"
    if report.storage_alerts:
        header += f", {len(report.storage_alerts)} inode alert{'' if len(report.storage_alerts) == 1 else 's'}"
    lines = [f"Health ({header})", *(_component_line(c, report.code_version, now) for c in report.components)]
    for flag in report.no_waiter:
        count = len(flag.jobs)
        lines.append(f"  no waiter for {flag.harness}: {count} queued job{'' if count == 1 else 's'}")
    for item in report.attention:
        lines.append(f"  needs attention: {item.label} down {age_text(now - item.since)} ({item.reason})")
    return lines + storage + devices


def _storage_line(s: Storage) -> str:
    def shown(value: int | None) -> str:
        return "unknown" if value is None else f"{value}%"

    free = f" ({_bytes(s.free)} free)" if s.free is not None else ""
    line = f"  storage {s.device} {s.path}: disk {shown(s.disk)}{free}, inodes {shown(s.inodes)}"
    if s.alert:
        line += f" (inode alert: at or over {INODE_ALERT_PERCENT}%)"
    return line + (f" ({s.error})" if s.error else "")


_DISK_LABEL = {
    DiskKind.VHDX: f"vhdx {VHDX_PATH}",
    DiskKind.WINDOWS: f"windows {PureWindowsPath(VHDX_PATH).drive}",
    DiskKind.DEVICE: "device",
}


def _disk_line(d: DiskReading) -> str:
    shown = []
    if d.size_bytes is not None:
        shown.append(_bytes(d.size_bytes))
    if d.free_bytes is not None:
        shown.append(f"{_bytes(d.free_bytes)} free")
    if d.used_percent is not None:
        shown.append(f"{d.used_percent}% used")
    line = f"  disk {d.device} {_DISK_LABEL[d.kind]}: {', '.join(shown) or 'no reading'}"
    if d.alert:
        line += f" (alert: {d.alert})"
    return line + (f" ({d.error})" if d.error else "")


def _bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024:
            break
    return f"{value:.1f} {unit}"


def _device_line(d: DeviceSync) -> str:
    who = f"{d.device} {d.bot}" if d.bot else d.device
    line = f"  device {who} {d.state}"
    if d.sha:
        line += f" at {d.sha[:12]}"
    if d.target:
        line += f", target {d.target[:12]}"
    return line + (f" ({d.detail})" if d.detail else "")


def report_json(report: HealthReport, now: float) -> dict:
    return {
        "known": report.known,
        "error": report.error,
        "code_version": report.code_version,
        "components": [
            {
                "component": c.component,
                "device": c.device,
                "bot": c.bot,
                "pid": c.pid,
                "state": c.state,
                "reason": c.reason,
                "last_seen_et": None if c.last_seen is None else et(c.last_seen),
                "last_seen_age_seconds": None if c.last_seen is None else int(max(0.0, now - c.last_seen)),
                "interval_seconds": c.interval,
                "configured": c.configured,
                "started_at_et": None if c.started_at is None else et(c.started_at),
                "started_at": c.started_at,
                "version": c.version,
                "stale_code": c.stale_code,
                "last_cycle_seconds": c.last_cycle_seconds,
                "cycle_seconds": c.cycle_seconds,
                "active": c.active,
                "label": c.label,
                "anchor": c.anchor,
            }
            for c in report.components
        ],
        "no_waiter": [
            {"harness": n.harness, "bot": n.bot, "jobs": list(n.jobs), "count": len(n.jobs),
             "anchor": n.anchor}
            for n in report.no_waiter
        ],
        "devices": [
            {"device": d.device, "bot": d.bot, "checkout": d.checkout, "sha": d.sha,
             "target": d.target, "state": d.state, "since": d.since, "detail": d.detail,
             "needs_attention": d.needs_attention}
            for d in report.devices
        ],
        "devices_out_of_sync": len(report.devices_out_of_sync),
        "needs_attention": [
            {"kind": a.kind, "label": a.label, "reason": a.reason, "down_since_et": et(a.since),
             "down_seconds": int(max(0.0, now - a.since)), "anchor": a.anchor}
            for a in report.attention
        ],
        "attention": len(report.attention),
        "storage": [
            {"device": s.device, "path": s.path, "disk_percent": s.disk,
             "inode_percent": s.inodes, "free_bytes": s.free, "alert": s.alert, "error": s.error}
            for s in report.storage
        ],
        "disk": [
            {"device": d.device, "kind": str(d.kind), "size_bytes": d.size_bytes,
             "free_bytes": d.free_bytes, "used_percent": d.used_percent, "measured_at": d.measured_at,
             "measured_age_seconds": None if d.measured_at is None else int(max(0.0, now - d.measured_at)),
             "reading": d.reading, "error": d.error, "label": d.label, "figure": d.figure,
             "alert": d.alert, "anchor": d.anchor}
            for d in report.disk
        ],
        "disk_alerts": len(report.disk_alerts),
        "storage_alerts": len(report.storage_alerts),
        "down": len(report.down),
        "stale_code": len(report.stale_code),
        "stale": sum(1 for c in report.components if c.state == STALE and c.configured),
        "thresholds": {
            "beat_seconds": BEAT_SECONDS,
            "probe_seconds": PROBE_SECONDS,
            "stale_beats": STALE_BEATS,
            "down_beats": DOWN_BEATS,
            "inode_alert_percent": INODE_ALERT_PERCENT,
            "disk_seconds": DISK_SECONDS,
            "disk_vhdx_alert_gb": DISK_VHDX_ALERT_GB,
            "disk_windows_free_alert_gb": DISK_WINDOWS_FREE_ALERT_GB,
            "disk_device_used_alert_percent": DISK_DEVICE_USED_ALERT_PERCENT,
            "disk_device_free_alert_gb": DISK_DEVICE_FREE_ALERT_GB,
            "usage_stale_seconds": USAGE_STALE_SECONDS,
        },
    }


# --- orch health ---------------------------------------------------------------------------

USAGE = """\
orch health [--db PATH] [--machines PATH] [--orch PATH] [--json]
orch health forget <component> [--db PATH] [--device NAME] [--bot BOT]
"""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise SystemExit(2)


def _db(value: Path | None) -> Path:
    if value is not None:
        return value
    env = os.environ.get("ORCH_DB")
    if not env:
        print("orch health: pass --db or set ORCH_DB to the dispatcher database", file=sys.stderr)
        raise SystemExit(2)
    return Path(env)


def _jobs(db: Path) -> tuple[list[tuple[str, str]], job_times.BadTimes]:
    if not db.is_file():
        raise HealthError(f"database does not exist: {db}")
    connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=DB_BUSY_SECONDS)
    try:
        connection.execute("PRAGMA query_only = ON")
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
        ).fetchone():
            return [], job_times.BadTimes()
        queued = [
            (str(job_id), str(recipient))
            for job_id, recipient in connection.execute(
                "SELECT id, recipient FROM jobs WHERE state = 'queued' ORDER BY created_at, id"
            )
        ]
        return queued, job_times.bad_times(connection, BAD_JOB_TIMES_SHOWN)
    finally:
        connection.close()


def _bad_time_lines(bad: job_times.BadTimes) -> list[str]:
    if not bad.total:
        return []
    cut = f" (first {len(bad.shown)} listed)" if len(bad.shown) < bad.total else ""
    return [f"  needs attention: {bad.total} job times are not epoch seconds{cut}"] + [
        f"  needs attention: job {_slug(item.job)[:64]} {item.column} holds {item.stored}"
        for item in bad.shown
    ]


def _bad_time_items(bad: job_times.BadTimes) -> list[dict]:
    return [
        {"kind": BAD_JOB_TIME, "job": _slug(item.job)[:64], "column": item.column, "stored": item.stored}
        for item in bad.shown
    ]


def main(argv: list[str], *, stdout: TextIO | None = None,
         clock: Callable[[], float] = time.time,
         transport: ByteTransport | None = None) -> int:
    out = stdout if stdout is not None else sys.stdout
    try:
        if argv[:1] == ["forget"]:
            return _forget(argv[1:])
        return _report(argv, out, clock, transport)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2


def _report(argv: list[str], out: TextIO, clock: Callable[[], float],
            transport: ByteTransport | None) -> int:
    parser = _Parser(prog="orch health", usage=USAGE)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    db = _db(args.db)
    machines = load_machines(args.machines)
    now = clock()
    try:
        orch = _orch(args.orch)
        queued, bad = _jobs(db)
        report = load_report(db, now, queued=queued, machines=machines, orch=orch,
                             uptime=read_uptime(clock))
    except (HealthError, sqlite3.Error) as exc:
        print(f"orch health: {exc}", file=sys.stderr)
        return 1
    if transport is None:
        from lib.remote import SshTransport

        transport = SshTransport()
    report = replace(report, storage=measure_storage(machines, db, transport))
    if args.json:
        data = report_json(report, now)
        data["needs_attention"] += _bad_time_items(bad)
        data["attention"] = len(data["needs_attention"])
        data["bad_job_times"] = bad.total
        print(json.dumps(data, sort_keys=True), file=out)
    else:
        print("\n".join(render_lines(report, now) + _bad_time_lines(bad)), file=out)
    if report.error is not None:
        return 1
    return 3 if (report.down or report.no_waiter or report.storage_alerts or report.attention
                 or bad.total) else 0


def _orch(path: Path | None) -> OrchConfig | None:
    """orch.yml (default: the checkout's, when present); an explicit one must load."""
    from lib.orch_yml import load_orch_yml

    orch_path = path if path is not None else ROOT / "orch.yml"
    if path is None and not orch_path.is_file():
        return None
    config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    if config is None or any(item.severity == "error" for item in findings):
        raise HealthError(f"{orch_path}: invalid orch.yml")
    return config


def _identity(parser: _Parser) -> None:
    parser.add_argument("component", choices=COMPONENTS)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--device")
    parser.add_argument("--bot", choices=tuple(OWNING_BOTS))


def _forget(argv: list[str]) -> int:
    parser = _Parser(prog="orch health forget", usage=USAGE)
    _identity(parser)
    args = parser.parse_args(argv)
    if args.component == ACCOUNT_USAGE:
        parser.error("account-usage is derived read-only from orch.db and cannot be forgotten")
    if args.component == SETTINGS_APPLY and (args.device is not None or args.bot is not None):
        parser.error("settings-apply does not accept --device or --bot")
    db = _db(args.db)
    if not health_path(db).is_file():
        return 0
    try:
        removed = HealthStore(db, devices=()).forget(args.component, device=args.device, bot=args.bot)
    except HealthError as exc:
        print(f"orch health forget: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        print(f"orch health forget: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"removed {removed} row{'' if removed == 1 else 's'}", file=sys.stdout)
    return 0
