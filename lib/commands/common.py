"""Shared helpers for the orch command handlers."""

from __future__ import annotations

import argparse
import fcntl
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import FrameType

from lib import config_home, health, waiter
from lib.dispatch.poll import sleep_on_either_clock
from lib.device_pool import DevicePool
from lib.doctor_runtime import DB_ENV
from lib.machines_yml import MachinesConfig, load_machines_yml
from lib.orch_yml import OrchConfig, ProjectPins, load_orch_yml
from lib.queue import QueueError, SQLiteJobQueue
from lib.wait import OWNING_BOTS, WaitError, retry_locked


PIDFILE_ENV = "ORCH_POLL_PIDFILE"
ROOT = Path(__file__).resolve().parents[2]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise ValueError(message)


def _machines_config(path: Path | None, *, required: bool) -> MachinesConfig | None:
    """machines.yml for scheduling: placeholders allowed (never scheduled).

    With no --machines lib/config_home.py names the file. A missing file
    is an error only when required; an invalid one always is.
    """
    machines_path = _machines_path(path)
    if not machines_path.is_file() and not required and path is None:
        return None
    config, findings = load_machines_yml(machines_path)
    errors = [item for item in findings if item.severity == "error"]
    if config is None or errors:
        detail = errors[0].message if errors else "invalid machines.yml"
        raise ValueError(f"{machines_path}: {detail}")
    return config


def _machines_path(path: Path | None) -> Path:
    return config_home.machines_yml(path, root=ROOT)


def _device_pool(
    queue: SQLiteJobQueue,
    machines: MachinesConfig,
    path: Path | None,
    *,
    orch: Path | None = None,
) -> DevicePool:
    pins = ProjectPins(config_home.orch_yml(orch, root=ROOT))
    try:
        return retry_locked(
            lambda: DevicePool(
                queue, machines, machines_path=_machines_path(path),
                head=lambda: health.checkout_sha(ROOT),
                pins=pins,
            )
        )
    except (QueueError, sqlite3.Error, OSError) as exc:
        raise WaitError(f"cannot open the device pool: {' '.join(str(exc).split())}") from exc


def _pidfile_path(explicit: Path | None, database: Path) -> Path:
    if explicit is not None:
        return explicit
    configured = os.environ.get(PIDFILE_ENV)
    if configured:
        return Path(configured)
    return database.with_name("poller.pid")


def _retired() -> str | None:
    path = Path.home() / ".config/factory/orch-retired"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    return f"{path}: {lines[0] if lines else ''}"


def _lock_path(database: Path) -> Path:
    return Path(f"{database.resolve()}.lock")


def _held_locks(database: Path) -> list[Path]:
    poller = [] if _lock_free(_lock_path(database)) else [_lock_path(database)]
    return [*poller, *_held_waiter_locks(database)]


def _held_waiter_locks(database: Path) -> list[Path]:
    waiters = [waiter.lock_path(database, bot) for bot in OWNING_BOTS]
    return [path for path in waiters if not _lock_free(path)]


def _lock_free(path: Path) -> bool:
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return True
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return True


@contextmanager
def _poll_lock(path: Path, pidfile: Path | None = None):
    """Hold the single-poller lock; while held, own the pidfile.

    The pidfile is written only after the lock is taken, so a refused second
    poller never touches it, and a stale one left by a killed poller is
    replaced. On exit it is removed only if it still names this process.
    """
    if not path.is_file():
        raise ValueError(
            f"dispatcher database {path} does not exist; run orch init-db first"
        )
    lock_path = _lock_path(path)
    handle = lock_path.open("a+", encoding="utf-8")
    written = False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(
                f"another orch poll owns {lock_path}"
            ) from None
        if pidfile is not None:
            _write_pidfile(pidfile)
            written = True
        yield
    finally:
        if written and pidfile is not None:
            _remove_own_pidfile(pidfile)
        handle.close()


def _write_pidfile(pidfile: Path) -> None:
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    temporary = pidfile.with_name(f".{pidfile.name}.{os.getpid()}.tmp")
    temporary.write_text(f"{os.getpid()}\n", encoding="utf-8")
    os.replace(temporary, pidfile)


def _remove_own_pidfile(pidfile: Path) -> None:
    try:
        if pidfile.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pidfile.unlink()
    except OSError:
        pass


def _runtime_config(path: Path | None, *, allow_placeholders: bool = False) -> OrchConfig:
    config_path = config_home.orch_yml(path, root=ROOT)
    config, findings = load_orch_yml(config_path, allow_placeholders=allow_placeholders)
    errors = [item for item in findings if item.severity == "error"]
    if config is None or errors:
        detail = errors[0].message if errors else "invalid configuration"
        raise ValueError(f"{config_path}: {detail}")
    return config


def _exit_on_term(_signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(143)


class StopAtBoundary:
    """`orch poll`'s SIGTERM (#107): during a cycle it waits for the cycle to
    end, so no handoff or ship is cut in half; during the sleep between
    cycles, or a second SIGTERM, exits at once. Either way the exit is 143.
    A cycle that ends with `due` true exits the same way."""

    def __init__(self, sleep: Callable[..., None] = sleep_on_either_clock,
                 due: Callable[[], bool] = lambda: False):
        self._sleep = sleep
        self._due = due
        self.cycling = True
        self.requested = False

    def on_term(self, _signum: int, _frame: FrameType | None) -> None:
        if self.cycling and not self.requested:
            self.requested = True
            return
        raise SystemExit(143)

    def sleep(self, seconds: float, wake: Callable[[], bool] | None = None) -> None:
        self.cycling = False
        if self.requested or self._due():
            raise SystemExit(143)
        if wake is None:
            self._sleep(seconds)
        else:
            self._sleep(seconds, wake=wake)
        self.cycling = True


def _quiet_stdout() -> None:
    """Point a broken stdout at /dev/null so exit does not print a traceback."""
    try:
        sys.stdout.flush()
    except OSError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)


def db_path(path: Path | None) -> Path:
    if path is not None:
        return path
    env = os.environ.get(DB_ENV)
    if not env:
        raise WaitError(f"pass --db or set {DB_ENV} to the dispatcher database")
    return Path(env)


_db_path = db_path
CommandParser = _Parser
runtime_config = _runtime_config
