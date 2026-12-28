"""Process liveness and cleanup for tests that start processes which may outlive them."""

from __future__ import annotations

import contextlib
import getpass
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
ZOMBIE_OR_BEING_REAPED = ("Z", "X")
KEEPER = re.compile(r"(?:\S*/)?sh -c .* orch-keeper(?P<darwin> \d+(?: \S+\.keeper\.pid)?)?", re.DOTALL)
SUPERVISOR = re.compile(
    r"(?:\S*/)?bash (?:\S*/)?(?:qa-worker-service\.sh|cloud-dev-worker-service\.sh|waiter-service\.sh \S+) _supervise (?P<state>\S+)"
)
ANCHOR = re.compile(
    r"""(?:\S*/)?[Pp]ython\S* -I -S -c [^"']*os\.environ\.pop\(["']ORCH_RUN_ORDER_FD["'].*""", re.DOTALL,
)


class Proc(NamedTuple):
    pid: int
    pgid: int
    command: str


class Orphan(NamedTuple):
    pid: int
    ppid: int
    uid: int
    etime: str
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
    return stat.rpartition(")")[2].split()[0] not in ZOMBIE_OR_BEING_REAPED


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
    """Every process but zombies, from one ps listing.

    Empty where the platform denies `ps` (the Codex macOS sandbox), so leak checks are a
    no-op there; they still run in CI and in the factory's own checks.
    """
    ps = shutil.which("ps", path=SYSTEM_PATH) or "ps"
    try:
        listing = subprocess.run(
            [ps, "-A", "-ww", "-o", "pid=", "-o", "pgid=", "-o", "stat=", "-o", "command="],
            capture_output=True, text=True, check=True,
        ).stdout
    except PermissionError:
        return []
    found = []
    for line in listing.splitlines():
        pid, pgid, stat, command = (line.split(None, 3) + ["", ""])[:4]
        if not stat.startswith(ZOMBIE_OR_BEING_REAPED):
            found.append(Proc(int(pid), int(pgid), command))
    return found


def orphans() -> list[Orphan]:
    """Every process but zombies with its parent, owner and elapsed time, empty where `ps` is denied."""
    ps = shutil.which("ps", path=SYSTEM_PATH) or "ps"
    try:
        listing = subprocess.run(
            [ps, "-A", "-ww", "-o", "pid=", "-o", "ppid=", "-o", "uid=", "-o", "etime=", "-o", "stat=",
             "-o", "command="],
            capture_output=True, text=True, check=True,
        ).stdout
    except PermissionError:
        return []
    found = []
    for line in listing.splitlines():
        pid, ppid, uid, etime, stat, command = (line.split(None, 5) + ["", ""])[:6]
        if not stat.startswith(ZOMBIE_OR_BEING_REAPED):
            found.append(Orphan(int(pid), int(ppid), int(uid), etime, command))
    return found


def seconds(etime: str) -> int:
    """`ps` elapsed time, `[[dd-]hh:]mm:ss`, in seconds."""
    days, _, clock = etime.rpartition("-")
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return int(days or 0) * 86400 + total


def sweep_stale_orphans(basetemp: Path, min_age: int = 3600) -> list[Orphan]:
    """Kill this user's orphans older than min_age that name an earlier session's `pytest-of-<user>/pytest-N`.

    A run killed mid-test leaves its reparented processes behind; nothing else reaps them.
    """
    session = next((path for path in (basetemp, *basetemp.parents) if re.fullmatch(r"pytest-\d+", path.name)),
                   basetemp)
    own = re.compile(rf"(?:^|\s)(?:[^\s=/]+=)?(\S*/pytest-of-{re.escape(getpass.getuser())}/pytest-\d+)(?=/|\s|$)")
    found = []
    for proc in orphans():
        if proc.ppid == 1 and proc.uid == os.getuid() and seconds(proc.etime) > min_age:
            named = {os.path.realpath(path) for path in own.findall(proc.command)}
            if named and os.path.realpath(session) not in named:
                found.append(proc)
    kill((), (proc.pid for proc in found))
    return found


def environ(pid: int) -> list[bytes] | None:
    """pid's environment, None where it cannot be read (macOS, another user's process, gone)."""
    try:
        return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return None


def names(command: str, path: Path) -> bool:
    """True when command names path, or a path under it, as an argument or the value after an `=`."""
    return any(re.search(rf"(?:^|[\s=]){re.escape(str(form))}(?:/|\s|$)", command)
               for form in {path, Path(os.path.realpath(path))})


def cwd(pid: int) -> Path | None:
    """pid's working directory, None where it cannot be read."""
    if Path("/proc/self").exists():
        try:
            return Path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            return None
    lsof = shutil.which("lsof", path=SYSTEM_PATH) or "lsof"
    listing = subprocess.run(
        [lsof, "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True, check=False,
    ).stdout
    return next((Path(line[1:]) for line in listing.splitlines() if line.startswith("n")), None)


def loops(tags: Iterable[str], root: Path | None = None) -> list[Proc]:
    """Keepers, supervisors and run anchors owned by tag, or by root when the environment is unreadable."""
    marks = {f"{TAG}={tag}".encode() for tag in tags if tag}
    found = []
    for pid, command in _commands():
        supervisor = SUPERVISOR.fullmatch(command)
        keeper = KEEPER.fullmatch(command)
        anchor = ANCHOR.fullmatch(command)
        if not (supervisor or keeper or anchor):
            continue
        env = environ(pid)
        if env is not None:
            owned = not marks.isdisjoint(env)
        elif not root:
            owned = False
        elif supervisor:
            owned = _under(Path(supervisor["state"]), root)
        elif anchor:
            owned = names(command, root)
        else:
            owned = bool(keeper["darwin"] and (where := cwd(pid)) and _under(where, root))
        if owned:
            with contextlib.suppress(OSError):
                found.append(Proc(pid, os.getpgid(pid), command))
    return found


def kill(groups: Iterable[int], pids: Iterable[int] = ()) -> None:
    """SIGKILL each of pids and every member of groups except pytest's own, then wait up to 5 s for them to go."""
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
    """The loops tags own, each killed with its whole group, or alone where it shares pytest's group."""
    found = loops(tags, root)
    own = os.getpgrp()
    kill({proc.pgid for proc in found}, {proc.pid for proc in found if proc.pgid == own})
    return found


def sweep(tags: Iterable[str], root: Path, grace: float) -> list[Proc]:
    """The loops tags own that were still running after grace seconds, now reaped."""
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
