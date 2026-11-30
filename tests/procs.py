"""Process liveness and cleanup for tests that start processes which may outlive them."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
TAG = "FACTORY_TEST_PROC_TAG"
KEEPER = re.compile(r"(?:\S*/)?sh -c .* orch-keeper", re.DOTALL)
SUPERVISOR = re.compile(r"(?:\S*/)?bash (?:\S*/)?qa-worker-service\.sh _supervise (?P<state>\S+)")


class Proc(NamedTuple):
    pid: int
    pgid: int
    command: str


def alive(pid: int) -> bool:
    """True while pid runs. A zombie, or a pid reaped mid-check, is not alive.

    Without /proc (macOS) the signal probe alone decides.
    """
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat").read_text()
    except ProcessLookupError:
        return False
    except FileNotFoundError:
        return not Path("/proc/self/stat").exists()
    return stat.rpartition(")")[2].split()[0] != "Z"


def open_files(pid: int) -> set[str]:
    """The paths pid holds open, skipping an fd that closes mid-scan."""
    found: set[str] = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            found.add(os.readlink(f"/proc/{pid}/fd/{fd}"))
        except FileNotFoundError:
            continue
    return found


def processes() -> list[Proc]:
    """Every process but zombies, from one ps listing."""
    ps = shutil.which("ps", path=SYSTEM_PATH) or "ps"
    listing = subprocess.run(
        [ps, "-A", "-ww", "-o", "pid=", "-o", "pgid=", "-o", "stat=", "-o", "command="],
        capture_output=True, text=True, check=True,
    ).stdout
    found = []
    for line in listing.splitlines():
        pid, pgid, stat, command = (line.split(None, 3) + ["", ""])[:4]
        if not stat.startswith("Z"):
            found.append(Proc(int(pid), int(pgid), command))
    return found


def environ(pid: int) -> list[bytes] | None:
    """pid's environment, None where it cannot be read (macOS, another user's process, gone)."""
    try:
        return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return None


def names(command: str, path: Path) -> bool:
    """True when command names path or a path under it as a whole argument or prefix of one."""
    return any(re.search(rf"(?:^|[\s=]){re.escape(str(form))}(?:/|\s|$)", command)
               for form in {path, Path(os.path.realpath(path))})


def loops(tags: Iterable[str], root: Path | None = None) -> list[Proc]:
    """The orch-keeper and qa-worker `_supervise` loops one of tags owns.

    A loop is owned when its environment carries one of tags. Where the
    environment cannot be read, a `_supervise` loop is owned when its state
    path lies under root; a keeper names no path, so it is never owned then.
    """
    marks = {f"{TAG}={tag}".encode() for tag in tags if tag}
    found = []
    for pid, command in _commands():
        supervisor = SUPERVISOR.fullmatch(command)
        if not (supervisor or KEEPER.fullmatch(command)):
            continue
        env = environ(pid)
        if env is not None:
            owned = not marks.isdisjoint(env)
        else:
            owned = bool(root and supervisor and _under(Path(supervisor["state"]), root))
        if owned:
            with contextlib.suppress(OSError):
                found.append(Proc(pid, os.getpgid(pid), command))
    return found


def kill(groups: Iterable[int], pids: Iterable[int] = ()) -> None:
    """SIGKILL every member of groups and each of pids, then wait until all are gone.

    pytest's own group is never signalled as a whole.
    """
    own = os.getpgrp()
    groups = set(groups) - {own}
    pids = set(pids)
    if not (groups or pids):
        return
    for pgid in groups:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(
        proc.pgid in groups or proc.pid in pids for proc in processes()
    ):
        time.sleep(0.05)


def reap(tags: Iterable[str], root: Path | None = None) -> list[Proc]:
    """Kill the whole group of every loop tags own; in pytest's own group, only the loop."""
    found = loops(tags, root)
    own = os.getpgrp()
    kill({proc.pgid for proc in found}, {proc.pid for proc in found if proc.pgid == own})
    return found


def sweep(tags: Iterable[str], root: Path, grace: float) -> list[Proc]:
    """Give the loops tags own grace seconds to end by themselves, then reap the rest."""
    tags = set(tags)
    deadline = time.monotonic() + grace
    while loops(tags, root) and time.monotonic() < deadline:
        time.sleep(0.1)
    return reap(tags, root)


def _under(path: Path, root: Path) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))


def _commands() -> Iterator[tuple[int, str]]:
    if not Path("/proc/self").exists():
        yield from ((proc.pid, proc.command) for proc in processes())
        return
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            argv = Path(f"/proc/{entry.name}/cmdline").read_bytes()
        except OSError:
            continue
        if argv:
            yield int(entry.name), argv.rstrip(b"\0").replace(b"\0", b" ").decode(errors="replace")
