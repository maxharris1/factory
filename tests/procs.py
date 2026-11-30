"""Process liveness and cleanup for tests that start processes which may outlive them."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
LOOP = re.compile(r"(?:^|\s)orch-keeper(?:\s|$)|qa-worker-service\.sh _supervise\b")


class Proc(NamedTuple):
    pid: int
    pgid: int
    command: str
    cwd: str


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
    """Every process but zombies, from one ps listing, cwd left empty."""
    ps = shutil.which("ps", path=SYSTEM_PATH) or "ps"
    listing = subprocess.run(
        [ps, "-A", "-ww", "-o", "pid=", "-o", "pgid=", "-o", "stat=", "-o", "command="],
        capture_output=True, text=True, check=True,
    ).stdout
    found = []
    for line in listing.splitlines():
        pid, pgid, stat, command = (line.split(None, 3) + ["", ""])[:4]
        if not stat.startswith("Z"):
            found.append(Proc(int(pid), int(pgid), command, ""))
    return found


def spawned(roots: Iterable[Path]) -> list[Proc]:
    """The orch-keeper and qa-worker `_supervise` loops started under roots."""
    paths = {path for root in roots for path in (str(root), os.path.realpath(root))}
    loops = [proc for proc in processes() if LOOP.search(proc.command)]
    cwds = _cwds([proc.pid for proc in loops])
    return [
        proc._replace(cwd=cwds.get(proc.pid, "")) for proc in loops
        if any(path in proc.command or _under(cwds.get(proc.pid, ""), path) for path in paths)
    ]


def reap(roots: Iterable[Path]) -> list[Proc]:
    """SIGKILL the groups of spawned(roots); in pytest's own group, only the matched pids."""
    found = spawned(roots)
    own = os.getpgrp()
    groups = {proc.pgid for proc in found if proc.pgid != own}
    pids = {proc.pid for proc in found if proc.pgid == own}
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
    return found


def sweep(root: Path, grace: float) -> list[Proc]:
    """Give loops under root grace seconds to end by themselves, then reap the rest."""
    deadline = time.monotonic() + grace
    while spawned([root]) and time.monotonic() < deadline:
        time.sleep(0.1)
    return reap([root])


def _under(cwd: str, root: str) -> bool:
    return cwd == root or cwd.startswith(root.rstrip("/") + "/")


def _cwds(pids: list[int]) -> dict[int, str]:
    if not pids:
        return {}
    if Path("/proc/self").exists():
        found = {}
        for pid in pids:
            with contextlib.suppress(OSError):
                found[pid] = os.readlink(f"/proc/{pid}/cwd")
        return found
    lsof = shutil.which("lsof", path=SYSTEM_PATH) or "lsof"
    listing = subprocess.run(
        [lsof, "-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, pids))],
        capture_output=True, text=True, check=False,
    ).stdout
    found, pid = {}, 0
    for line in listing.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n"):
            found[pid] = line[1:]
    return found
