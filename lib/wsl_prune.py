"""`orch prune run` (issue #2284): free disk on the orch host's WSL `/`.

Each class in `CLASSES` sweeps one kind of leftover under its own caps:

- job-checkouts: lib/job_cleanup.py's backlog sweep (#928) over every bot
  login and work root of every target in machines.yml (harnesses sharing
  both are swept once), each running
  `orch prune device --jobs-root ROOT` with the owner guard, so a bot locks
  and prunes only the job dirs it owns; logins sharing a root run one after
  another, and a `not-owner` another login on that root removed or kept is
  not reported. Finished jobs past a 6 h grace lose their checkout; their
  logs and handoffs move to `jobs-kept/<id>/`, and `jobs-kept/` keeps each
  bot's newest 15 archives, none older than 1 d, and those with saved work
  7 d, up to 50 and 3 GiB per bot; the pruned archives count in
  the class. Live, retry-held and recent jobs stay. Then
  `job_cleanup.expire_replays` expires every bot's replay and each finished
  orchestrator wake attempt past `ORCH_REPLAY_RETENTION_DAYS` (default 14),
  reported as `replay: <id>`. A wake still queued, claimed or acked keeps
  every attempt `wake-active`. A failed sweep is a class error. Run this
  daily as the account that runs `orch wait orchestrator --autostart`, with
  the same `ORCH_REPLAY_ROOT`. Each bot account's waiter expires its own
  replays every 15 minutes (`orch cleanup run --bot`). The daily pass knows
  only its own account's waiter state dirs, so another bot account's replay
  is kept `unsafe-path` at that account's own waiter home, `cannot-scan`
  behind a directory this account cannot traverse, and `not-owner` only at a
  home it recognizes and reaches that another account owns; each waits for
  its own account's `--bot` pass.
- db-copies: unlabelled orch.db copies (`orch.db.bak-*`, `orch.db.pre-*`,
  `pre-*`) beside orch.db and beside the rolling backup
  (lib/state_backup.py `prune_unlabelled`). The newest 5 per directory and
  anything under 48 h stay, and nothing goes while the rolling backup is
  missing or older than 24 h.
- qa-scratch: QA lane scratch in /tmp (factory-qa-claude checkouts, lanes and
  sessions; factory-qa-repos; factory-qa-cursor lanes; factory-qa-lane; the
  local Docker work root) untouched 72 h, 24 h while its root is over
  20 GiB. Lock files (regular files named `*.lock`) and `launches/` stay. An
  entry its producer locks (`<name>.lock` for a claude checkout, and also the
  checkout's `<name>.lock` for its `.<name>.init` staging; `<stem>.lock` for
  lanes, sessions and repos) is aged and removed under that lock, which the
  prune creates when missing as the producer does; an entry whose lock is
  held stays.
- tmp: this user's top-level `/tmp` entries untouched 6 h. System entries
  (`.*-unix`, `systemd-private-*`, `ssh-*`, `tmux-*`, `orch-ssh-*`,
  `snap-private-tmp`, `wsl*`, `.wsl*`), a tree holding a socket, a name
  containing a queued or running job id, and a tree with another user's file
  stay; an entry that is, holds or sits inside a qa-scratch root, lock files
  and other users' entries are not listed. Active job ids come from orch.db
  once per run; when it cannot be read the class fails and removes nothing.
- npm: `~/.npm/_cacache` while over 1 GiB; `_npx/*` untouched 7 d.
- playwright: `~/.cache/ms-playwright/<browser>-<rev>` untouched 7 d, except
  each browser's newest rev.
- deno: `~/.cache/deno` `deps`, `gen` and `npm` while together over 1 GiB.
- docker: dangling images and build cache older than 168 h
  (`docker image prune`, `docker builder prune`); never volumes or
  containers. No docker on PATH keeps the class quiet.
- runner-work: `_work/*` but `_tool` and `_actions` of each GitHub runner
  (`~/factory-ci-runners/*`, `~/actions-runner*`,
  `gha-runner-*/actions-runner*` beside `$HOME`, `ORCH_RUNNER_HOMES`)
  untouched 24 h.
  A runner with a `Runner.Worker` under it (its path, `.dll`, exe or cwd)
  stays whole; a worker that cannot be placed in a runner home keeps every
  runner. Another user's runner is reported `not-owner`, an unreadable one
  `unreadable`; both leave the other homes swept.
- bot-homes (#2286): each bot login on the orch host (`device_deploy.targets`
  on machines.yml's `orch_host`), reached over its ssh login as
  `orch cleanup` does. There `orch prune device [--dry-run] [--active IDS]`,
  from the bot's own checkout, sweeps the bot's own trees and prints one
  `orch-prune:` JSON line with each device class's result:
  - qa-claude: `~/factory-work/qa-claude/checkouts/*/*` untouched 72 h under
    its checkout lock, then `qa-claude/repos/*.git` untouched 14 d under its
    cache lock while none of that repo's checkouts is left (lock paths from
    lib/qa_runners/_claude_cloud_exec.py). `launches/` is never a candidate.
    An interrupted `.<name>.init` staging is aged under its checkout's lock
    too. A directory named `*.lock` is a repo or checkout, not a lock file.
  - tmp: the bot's own `/tmp` entries under the tmp rules above, with the
    host's active job ids; without them (orch.db unreadable) it fails.
  - npm, playwright, deno: the bot's caches under the caps above.
  Before a class lists anything, each fixed directory from `$HOME` down to
  its root (`factory-work`, `qa-claude`, `checkouts`, `repos`; `.npm`,
  `_npx`; `.cache`, `ms-playwright`, `deno`) is checked: a symlinked or
  foreign one is reported `root-symlink` or `not-owner` and not listed.
  The device step takes no path from the host and lists only those trees,
  never `$HOME` or a credential dir. A failed login is reported in the
  class's error; the other logins and classes still run.

An entry is aged after its locks are taken, and kept `unreadable` when any
part of its tree cannot be read.

The host classes delete through `_remove`, which refuses a symlinked root, a
root another user owns unless it is sticky and the entry is this user's, an
entry that escapes the root, is a symlink or reaches another filesystem, and
an entry a process of this user holds open (`job_cleanup.jobs_held_open` on
the entry's parent); a failed hold scan keeps everything. The open-file scan
and then the runner-worker scan run for each entry before its tree is opened,
and again after it is opened and immediately before rmtree. A held entry
keeps its permissions: a tree held only once opened gets its directory modes
back.

The run holds `wsl-prune.lock` beside orch.db; when another prune holds it,
the run ends at once with exit 75. It prints `/` used before and after and
the bytes each class freed with its kept counts by reason. A class fails when
it raises, a target fails or it keeps anything with an `error` reason. Every
class runs even when one fails; the run then exits 1. Usage errors exit 2.
`--dry-run` deletes nothing and reports the bytes it would free.
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import functools
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from lib import health, job_cleanup, state_backup
from lib.device_deploy import Target, targets
from lib.machines_yml import orch_host
from lib.qa_runners import _claude_cloud_exec as claude_exec
from lib.remote import PICK_PYTHON, SSH_UNREACHABLE, CaptureTransport, SshTransport, _login, _marked, ssh_argv

ALREADY_RUNNING = 75
LOCK = "wsl-prune.lock"
DEVICE_MARK = "orch-prune:"
QA_CLAUDE = Path("factory-work") / "qa-claude"
TMP = Path("/tmp")
TMP_AGE = 6 * 3600
TMP_SYSTEM = (".*-unix", "systemd-private-*", "ssh-*", "tmux-*", "orch-ssh-*", "snap-private-tmp",
              "wsl*", ".wsl*")
GIB = 2**30
DAY = 86400


def _stem_lock(entry: Path) -> tuple[Path, ...]:
    return (entry.with_name(f"{entry.stem}.lock"),)


def _no_lock(entry: Path) -> tuple[Path, ...]:
    return ()


QA_LOCKS: dict[str, dict[str, Callable[[Path], tuple[Path, ...]]]] = {
    "factory-qa-claude": {"checkouts/*/*": claude_exec.checkout_entry_locks,
                          "lanes/*": _stem_lock, "sessions/*": _stem_lock},
    "factory-qa-repos": {"*": _stem_lock},
    "factory-qa-cursor": {"lanes/*": _stem_lock},
    "factory-qa-lane": {"*": _no_lock},
}
PLAYWRIGHT_BUILD = re.compile(r"(.+)-(\d+)")
DOCKER_PRUNES = {"images": "image", "build-cache": "builder"}
DOCKER_DF_TYPES = {"images": "Images", "build-cache": "Build Cache"}
DOCKER_UNITS = {"B": 1, "kB": 10**3, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12,
                "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}
RUNNER_WORKER = "Runner.Worker"


@dataclass(frozen=True)
class Context:
    now: float
    dry_run: bool
    active: frozenset[str] | None = None


@dataclass(frozen=True, kw_only=True)
class HostContext(Context):
    db: Path
    machines: Path | None
    transport: CaptureTransport


@dataclass(frozen=True)
class ClassResult:
    removed: dict[str, int]
    kept: dict[str, str]
    dry_run: bool
    error: str | None = None

    @classmethod
    def of(cls, removed: dict[str, int], kept: dict[str, str], dry_run: bool,
           errors: list[str]) -> ClassResult:
        errors = [*errors, *(f"{key} {reason}" for key, reason in kept.items()
                             if reason.startswith("error"))]
        return cls(removed, kept, dry_run, "; ".join(errors) or None)

    @property
    def bytes_freed(self) -> int:
        return sum(self.removed.values())


@dataclass(frozen=True)
class Candidate:
    root: Path
    relative: str
    keep: str | None = None
    locks: tuple[Path, ...] = ()
    under_lock: tuple[Callable[[], str | None], ...] = ()
    at_delete: tuple[Callable[[], str | None], ...] = ()


@dataclass(frozen=True)
class PruneClass:
    name: str
    sweep: Callable[[HostContext], ClassResult]


@dataclass(frozen=True)
class DeviceClass:
    name: str
    sweep: Callable[[Context], ClassResult]


@dataclass(frozen=True)
class RunReport:
    used_before: int
    used_after: int
    total: int
    dry_run: bool
    classes: dict[str, ClassResult]


def jobs_script(target: Target, owner_guard: bool) -> str:
    body = PICK_PYTHON + ('cd -- "$1" || exit 3; '
                          'exec "$py" ./bin/orch prune device --jobs-root "$2"')
    return _login(body, "orch-prune", (target.checkout, target.remote.workdir_root))


def _job_checkouts(ctx: HostContext) -> ClassResult:
    config = health.load_machines(ctx.machines)
    logins: dict[tuple[str, str, str], Target] = {}
    for target in targets(config):
        logins.setdefault((target.device, target.remote.user, target.remote.workdir_root), target)
    outcomes = job_cleanup.run(ctx.db, config, ctx.transport, now=ctx.now,
                               grace_hours=job_cleanup.DEFAULT_GRACE_HOURS, dry_run=ctx.dry_run,
                               sweep=list(logins.values()), script=jobs_script)
    claimed: dict[tuple[str, str], set[str]] = {}
    for target, outcome in outcomes:
        if not isinstance(outcome, str):
            claimed.setdefault((target.device, target.remote.workdir_root), set()).update(
                outcome.removed, (job_id for job_id, reason in outcome.kept.items()
                                  if reason != job_cleanup.NOT_OWNER))
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    errors = []
    for target, outcome in outcomes:
        label = job_cleanup._label(target)
        if isinstance(outcome, str):
            errors.append(f"{label}: {outcome}")
            continue
        if outcome.failed:
            errors.append(f"{label}: {outcome.failed}")
        others = claimed[(target.device, target.remote.workdir_root)]
        removed.update({f"{label}: {job_id}": size for job_id, size in outcome.removed.items()})
        removed.update({f"{label}: {outcome.archive_name(job_id)}": size
                        for job_id, size in outcome.pruned.items()})
        kept.update({f"{label}: {job_id}": reason for job_id, reason in outcome.kept.items()
                     if reason != job_cleanup.NOT_OWNER or job_id not in others})
    replay = job_cleanup.expire_replays(ctx.db, now=ctx.now, environ=os.environ, bot=None,
                                        state_dirs=job_cleanup.replay_state_dirs(None), dry_run=ctx.dry_run)
    removed.update({f"replay: {job_id}": size for job_id, size in replay.removed.items()})
    kept.update({f"replay: {job_id}": reason for job_id, reason in replay.kept.items()})
    if replay.failed:
        errors.append(f"replay: {replay.failed}")
    return ClassResult.of(removed, kept, ctx.dry_run, errors)


def _db_copies(ctx: HostContext) -> ClassResult:
    rolling = state_backup.default_backup_path()
    directories = {path.resolve(): path for path in (rolling.parent, ctx.db.parent)}
    removed, kept = state_backup.prune_unlabelled(
        directories.values(), datetime.fromtimestamp(ctx.now, UTC),
        live=ctx.db, rolling=rolling, dry_run=ctx.dry_run)
    return ClassResult.of({str(path): size for path, size in removed.items()},
                          {str(path): reason for path, reason in kept.items()}, ctx.dry_run, [])


def _raise(error: OSError) -> None:
    raise error


def _tree(entry: Path) -> Iterator[os.stat_result]:
    info = os.lstat(entry)
    yield info
    if stat.S_ISDIR(info.st_mode):
        for here, directories, files in os.walk(entry, onerror=_raise):
            for name in (*directories, *files):
                yield os.lstat(os.path.join(here, name))


def _young(entry: Path, now: float, seconds: float) -> str | None:
    try:
        newest = max(info.st_mtime for info in _tree(entry))
    except FileNotFoundError:
        return "young"
    except OSError:
        return "unreadable"
    return "young" if now - newest < seconds else None


def _tmp_reason(entry: Path, now: float) -> str | None:
    me = os.getuid()
    socket = foreign = False
    newest = 0.0
    try:
        for info in _tree(entry):
            socket |= stat.S_ISSOCK(info.st_mode)
            foreign |= info.st_uid != me
            newest = max(newest, info.st_mtime)
    except FileNotFoundError:
        return "young"
    except OSError:
        return "unreadable"
    return ("socket" if socket else "not-owner" if foreign
            else "young" if now - newest < TMP_AGE else None)


def _take_lock(stack: ExitStack, lock: Path, *, create: bool) -> bool:
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | (os.O_CREAT if create else 0),
                             0o600)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    stack.callback(os.close, descriptor)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _settle(ctx: Context, candidates: list[Candidate]) -> ClassResult:
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    for candidate in candidates:
        entry = candidate.root / candidate.relative
        if candidate.keep:
            kept[str(entry)] = candidate.keep
            continue
        with ExitStack() as stack:
            if not all(_take_lock(stack, lock, create=not ctx.dry_run) for lock in candidate.locks):
                kept[str(entry)] = "lock-held"
                continue
            outcome = next(filter(None, (check() for check in candidate.under_lock)), None)
            try:
                outcome = outcome or _remove(candidate.root, candidate.relative,
                                             dry_run=ctx.dry_run,
                                             at_delete=(functools.partial(_held_open, entry),
                                                        *candidate.at_delete))
            except OSError as exc:
                outcome = f"error: {exc}"
        if isinstance(outcome, int):
            removed[str(entry)] = outcome
        else:
            kept[str(entry)] = outcome
    return ClassResult.of(removed, kept, ctx.dry_run, [])


def _refused(root: Path) -> str | None:
    return ("root-symlink" if root.is_symlink()
            else "not-owner" if root.lstat().st_uid != os.getuid() else None)


def _home_tree(relative: Path | str) -> list[Path]:
    parts = Path(relative).parts
    return [Path.home().joinpath(*parts[:depth]) for depth in range(1, len(parts) + 1)]


def _guard(tops: list[Path]) -> Candidate | None:
    for top in tops:
        if os.path.lexists(top) and (refused := _refused(top)):
            return Candidate(top, "", refused)
    return None


def _is_lock(entry: Path) -> bool:
    try:
        return entry.name.endswith(".lock") and stat.S_ISREG(os.lstat(entry).st_mode)
    except OSError:
        return False


def _mine(path: Path) -> bool:
    try:
        return os.lstat(path).st_uid == os.getuid()
    except OSError:
        return False


def _docker_root() -> Path:
    return Path(os.environ.get("ORCH_QA_DOCKER_WORK_ROOT") or TMP / "factory-qa-lanes")


def _qa_scratch(ctx: Context) -> ClassResult:
    roots = ({TMP / name: locks for name, locks in QA_LOCKS.items()}
             | {_docker_root(): {"*": _no_lock}})
    candidates = []
    for root, locks in roots.items():
        if not os.path.lexists(root):
            continue
        if refused := _refused(root):
            candidates.append(Candidate(root, "", refused))
            continue
        cap = DAY if job_cleanup.disk_bytes([root]) > 20 * GIB else 3 * DAY
        candidates += [
            Candidate(root, str(entry.relative_to(root)), locks=locks_of(entry),
                      under_lock=(functools.partial(_young, entry, ctx.now, cap),))
            for pattern, locks_of in locks.items() for entry in sorted(root.glob(pattern))
            if not _is_lock(entry)]
    return _settle(ctx, candidates)


def _tmp(ctx: Context) -> ClassResult:
    if ctx.active is None:
        return ClassResult.of({}, {str(TMP): "error: active jobs unknown"}, ctx.dry_run, [])
    scratch = {path for root in (*(TMP / name for name in QA_LOCKS), _docker_root())
               for path in (root, Path(os.path.realpath(root)))}
    return _settle(ctx, [
        Candidate(TMP, entry.name,
                  "system" if any(fnmatch.fnmatchcase(entry.name, name) for name in TMP_SYSTEM)
                  else "active-job" if any(job_id in entry.name for job_id in ctx.active)
                  else None,
                  under_lock=(functools.partial(_tmp_reason, entry, ctx.now),))
        for entry in _children(TMP) if _mine(entry) and not any(
            root.is_relative_to(path) or path.is_relative_to(root)
            for root in scratch for path in (entry, Path(os.path.realpath(entry))))])


def _npm(ctx: Context) -> ClassResult:
    root = Path.home() / ".npm"
    if refused := _guard(_home_tree(".npm")):
        return _settle(ctx, [refused])
    cacache = root / "_cacache"
    candidates = [Candidate(root, "_cacache", None if job_cleanup.disk_bytes([cacache]) > GIB
                            else "under-cap")] if cacache.exists() else []
    if refused := _guard([root / "_npx"]):
        return _settle(ctx, [*candidates, refused])
    candidates += [Candidate(root, str(entry.relative_to(root)),
                             under_lock=(functools.partial(_young, entry, ctx.now, 7 * DAY),))
                   for entry in sorted(root.glob("_npx/*"))]
    return _settle(ctx, candidates)


def _playwright(ctx: Context) -> ClassResult:
    root = Path.home() / ".cache" / "ms-playwright"
    if refused := _guard(_home_tree(".cache/ms-playwright")):
        return _settle(ctx, [refused])
    builds = [(entry, found[1], int(found[2])) for entry in sorted(root.glob("*"))
              if entry.is_dir() and (found := PLAYWRIGHT_BUILD.fullmatch(entry.name))]
    newest: dict[str, int] = {}
    for _, browser, rev in builds:
        newest[browser] = max(rev, newest.get(browser, rev))
    return _settle(ctx, [
        Candidate(root, entry.name, "newest" if rev == newest[browser] else None,
                  under_lock=(functools.partial(_young, entry, ctx.now, 7 * DAY),))
        for entry, browser, rev in builds])


def _deno(ctx: Context) -> ClassResult:
    root = Path.home() / ".cache" / "deno"
    if refused := _guard(_home_tree(".cache/deno")):
        return _settle(ctx, [refused])
    entries = [root / name for name in ("deps", "gen", "npm") if os.path.lexists(root / name)]
    keep = None if job_cleanup.disk_bytes(entries) > GIB else "under-cap"
    return _settle(ctx, [Candidate(root, entry.name, keep) for entry in entries])


def _docker_run(*argv: str) -> str:
    found = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=600,
                           check=False)
    if found.returncode:
        first = (found.stderr.splitlines() or [f"exit {found.returncode}"])[0]
        raise RuntimeError(f"docker {argv[0]} {argv[1]}: {first}")
    return found.stdout


def _docker_bytes(size: str) -> int:
    number, unit = re.match(r"\s*([\d.]+)\s*([A-Za-z]+)", size).groups()
    return round(float(number) * DOCKER_UNITS[unit])


def _docker(ctx: Context) -> ClassResult:
    try:
        if ctx.dry_run:
            rows = [json.loads(line) for line in
                    _docker_run("system", "df", "--format", "{{json .}}").splitlines() if line]
            reclaimable = {row["Type"]: row["Reclaimable"] for row in rows}
            removed = {key: _docker_bytes(reclaimable.get(kind, "0B"))
                       for key, kind in DOCKER_DF_TYPES.items()}
        else:
            removed = {}
            for key, command in DOCKER_PRUNES.items():
                out = _docker_run(command, "prune", "-f", "--filter", "until=168h")
                total = re.search(r"Total(?: reclaimed space)?:\s*(\S+)", out)
                removed[key] = _docker_bytes(total[1]) if total else 0
    except FileNotFoundError:
        return ClassResult({}, {"docker": "no-docker"}, ctx.dry_run)
    return ClassResult(removed, {}, ctx.dry_run)


def _runner_homes() -> dict[Path, bool]:
    home = Path.home()
    found = [*sorted(home.glob("factory-ci-runners/*")), *sorted(home.glob("actions-runner*"))]
    for user in sorted(home.parent.glob("gha-runner-*")):
        try:
            found += [user / name for name in sorted(os.listdir(user))
                      if name.startswith("actions-runner")]
        except OSError:
            found.append(user)
    homes = dict.fromkeys(found, False)
    homes.update({Path(path): True for path in os.environ.get("ORCH_RUNNER_HOMES", "")
                  .split(os.pathsep) if path})
    return homes


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _runner_workers() -> list[list[str]]:
    workers = []
    for process in job_cleanup.PROC.iterdir():
        if not process.name.isdigit():
            continue
        argv = [arg.decode(errors="replace") for arg in _read(process / "cmdline").split(b"\0")
                if arg]
        if (_read(process / "comm").strip() != RUNNER_WORKER.encode()
                and not any(os.path.basename(arg).startswith(RUNNER_WORKER) for arg in argv)):
            continue
        places = [arg for index, arg in enumerate(argv) if os.path.isabs(arg) and (
            index == 0 or os.path.basename(arg).startswith(RUNNER_WORKER))]
        for link in ("exe", "cwd"):
            try:
                places.append(os.readlink(process / link))
            except OSError:
                pass
        workers.append([os.path.realpath(place) for place in places])
    return workers


def _inside(place: str, home: str) -> bool:
    return place == home or place.startswith(home + os.sep)


def _worker_running(home: str, homes: list[str]) -> str | None:
    return "worker-running" if any(
        any(_inside(place, home) for place in places)
        or not any(_inside(place, known) for place in places for known in homes)
        for places in _runner_workers()) else None


def _present(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _runner_work(ctx: Context) -> ClassResult:
    homes = _runner_homes()
    reals = [os.path.realpath(home) for home in homes]
    candidates = []
    for (home, listed), real in zip(homes.items(), reals):
        work = home / "_work"
        try:
            foreign = home.lstat().st_uid != os.getuid()
        except OSError:
            continue
        try:
            found = _present(work)
            runner = bool(found and stat.S_ISDIR(found.st_mode)
                          and (listed or _present(home / "bin" / "Runner.Listener")))
            names = sorted(os.listdir(work)) if runner and not foreign else []
        except OSError:
            candidates.append(Candidate(home, "", "not-owner" if foreign else "unreadable"))
            continue
        if not runner:
            continue
        if foreign:
            candidates.append(Candidate(home, "", "not-owner"))
            continue
        if _worker_running(real, reals):
            candidates.append(Candidate(work, "", "worker-running"))
            continue
        candidates += [Candidate(work, name,
                                 under_lock=(functools.partial(_young, work / name, ctx.now, DAY),),
                                 at_delete=(functools.partial(_worker_running, real, reals),))
                       for name in names if name not in ("_tool", "_actions")]
    return _settle(ctx, candidates)


def _children(directory: Path) -> list[Path]:
    try:
        with os.scandir(directory) as found:
            paths = [Path(entry.path) for entry in found]
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(path for path in paths if not _is_lock(path))


def _checkouts_left(repo: Path, gone: set[str]) -> str | None:
    return "checkouts-left" if any(str(entry) not in gone for entry in _children(repo)) else None


def _qa_claude(ctx: Context) -> ClassResult:
    root = Path.home() / QA_CLAUDE
    checkouts, mirrors = root / "checkouts", root / "repos"
    if refused := _guard([*_home_tree(QA_CLAUDE), checkouts, mirrors]):
        return _settle(ctx, [refused])
    candidates = []
    for repo in _children(checkouts):
        if repo.is_symlink() or not repo.is_dir():
            candidates.append(Candidate(root, str(repo.relative_to(root)), "not-a-repo"))
            continue
        candidates += [
            Candidate(root, str(entry.relative_to(root)),
                      locks=claude_exec.checkout_entry_locks(entry),
                      under_lock=(functools.partial(_young, entry, ctx.now, 3 * DAY),))
            for entry in _children(repo)]
    swept = _settle(ctx, candidates)
    gone = set(swept.removed)
    left = _settle(ctx, [
        Candidate(root, str(mirror.relative_to(root)),
                  locks=(claude_exec.cache_lock_path(mirror),),
                  under_lock=(functools.partial(_checkouts_left, checkouts / mirror.stem, gone),
                              functools.partial(_young, mirror, ctx.now, 14 * DAY)))
        for mirror in _children(mirrors) if mirror.suffix == ".git"])
    return ClassResult.of(swept.removed | left.removed, swept.kept | left.kept, ctx.dry_run, [])


DEVICE_CLASSES: tuple[DeviceClass, ...] = (
    DeviceClass("qa-claude", _qa_claude),
    DeviceClass("tmp", _tmp),
    DeviceClass("npm", _npm),
    DeviceClass("playwright", _playwright),
    DeviceClass("deno", _deno),
)


def device_script(checkout: str, *, dry_run: bool, active: frozenset[str] | None) -> str:
    body = PICK_PYTHON + 'cd -- "$1" || exit 3; exec "$py" ./bin/orch prune device'
    body += " --dry-run" if dry_run else ""
    if active is None:
        return _login(body, "orch-prune", (checkout,))
    return _login(body + ' --active "$2"', "orch-prune", (checkout, ",".join(sorted(active))))


def _login_result(ctx: HostContext, target: Target) -> dict[str, ClassResult] | str:
    try:
        result = ctx.transport.call(
            ssh_argv(target.remote, device_script(target.checkout, dry_run=ctx.dry_run,
                                                  active=ctx.active)),
            timeout=job_cleanup.TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ssh did not finish ({type(exc).__name__})"
    if result.code == SSH_UNREACHABLE:
        return "ssh failed"
    said = _marked(result.stdout, DEVICE_MARK)
    if result.code != 0 or said is None:
        detail = (result.stderr.strip().splitlines() or [""])[-1]
        return f"device step exited {result.code}" + (f": {detail}" if detail else "")
    try:
        return {name: ClassResult({key: int(size) for key, size in found["removed"].items()},
                                  {key: str(reason) for key, reason in found["kept"].items()},
                                  ctx.dry_run, found["error"] and str(found["error"]))
                for name, found in json.loads(said).items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return "device step printed an unreadable report"


def _bot_homes(ctx: HostContext) -> ClassResult:
    config = health.load_machines(ctx.machines)
    host = orch_host(config)
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    errors = []
    for target in targets(config):
        if target.device != host:
            continue
        label = f"{target.remote.user}@{target.device}"
        outcome = _login_result(ctx, target)
        if isinstance(outcome, str):
            errors.append(f"{label}: {outcome}")
            continue
        for name, result in outcome.items():
            removed.update({f"{label} {name}: {key}": size for key, size in result.removed.items()})
            kept.update({f"{label} {name}: {key}": reason for key, reason in result.kept.items()})
            if result.error:
                errors.append(f"{label} {name}: {result.error}")
    return ClassResult(removed, kept, ctx.dry_run, "; ".join(errors) or None)


CLASSES: tuple[PruneClass, ...] = (
    PruneClass("job-checkouts", _job_checkouts),
    PruneClass("db-copies", _db_copies),
    PruneClass("qa-scratch", _qa_scratch),
    PruneClass("tmp", _tmp),
    PruneClass("npm", _npm),
    PruneClass("playwright", _playwright),
    PruneClass("deno", _deno),
    PruneClass("docker", _docker),
    PruneClass("runner-work", _runner_work),
    PruneClass("bot-homes", _bot_homes),
)


def _device(path: str) -> int:
    return os.lstat(path).st_dev


def _reaches_another_filesystem(entry: Path, device: int) -> bool:
    if _device(str(entry)) != device:
        return True
    for here, directories, files in os.walk(entry):
        if any(_device(os.path.join(here, name)) != device for name in (*directories, *files)):
            return True
    return False


def _open_up(directory: str, opened: list[tuple[str, int]]) -> None:
    mode = stat.S_IMODE(os.lstat(directory).st_mode)
    if mode & 0o700 != 0o700:
        os.chmod(directory, mode | 0o700)
        opened.append((directory, mode))
    with os.scandir(directory) as entries:
        for child in entries:
            if child.is_dir(follow_symlinks=False):
                _open_up(child.path, opened)


def _held_open(entry: Path) -> str | None:
    held = job_cleanup.jobs_held_open(entry.parent)
    return "held-scan-failed" if held is None else "held-open" if entry.name in held else None


def _hold(at_delete: tuple[Callable[[], str | None], ...]) -> str | None:
    return next(filter(None, (hold() for hold in at_delete)), None)


def _remove(root: Path, relative: str, *, dry_run: bool,
            at_delete: tuple[Callable[[], str | None], ...]) -> int | str:
    if root.is_symlink():
        return "root-symlink"
    info = root.lstat()
    entry = root / relative
    if info.st_uid != os.getuid() and not (info.st_mode & stat.S_ISVTX and _mine(entry)):
        return "not-owner"
    if os.path.isabs(relative) or not os.path.realpath(entry).startswith(
            os.path.realpath(root) + os.sep):
        return "escapes-root"
    if not os.path.lexists(entry):
        return "missing"
    if entry.is_symlink():
        return "symlink"
    if _reaches_another_filesystem(entry, info.st_dev):
        return "other-filesystem"
    size = job_cleanup.disk_bytes([entry])
    if reason := _hold(at_delete):
        return reason
    if dry_run:
        return size
    opened: list[tuple[str, int]] = []
    if entry.is_dir():
        _open_up(str(entry), opened)
    if reason := _hold(at_delete):
        for directory, mode in reversed(opened):
            os.chmod(directory, mode)
        return reason
    if entry.is_dir():
        shutil.rmtree(entry)
    else:
        entry.unlink()
    return size


def _used(statvfs: Callable[[str], os.statvfs_result]) -> tuple[int, int]:
    found = statvfs("/")
    return (found.f_blocks - found.f_bfree) * found.f_frsize, found.f_blocks * found.f_frsize


def _sweep(ctx: Context, classes: tuple[PruneClass | DeviceClass, ...],
           names: list[str]) -> dict[str, ClassResult]:
    results = {}
    for prune_class in classes:
        if prune_class.name not in names:
            continue
        try:
            results[prune_class.name] = prune_class.sweep(ctx)
        except Exception as exc:
            traceback.print_exc()
            results[prune_class.name] = ClassResult({}, {}, ctx.dry_run,
                                                    error=f"{type(exc).__name__}: {exc}")
    return results


def run(ctx: HostContext, names: list[str], *,
        statvfs: Callable[[str], os.statvfs_result] = os.statvfs) -> RunReport:
    used_before, total = _used(statvfs)
    results = _sweep(ctx, CLASSES, names)
    used_after, _ = _used(statvfs)
    return RunReport(used_before, used_after, total, ctx.dry_run, results)


def device_step(ctx: Context) -> str:
    return json.dumps({name: {"removed": result.removed, "kept": result.kept,
                              "error": result.error}
                       for name, result in _sweep(ctx, DEVICE_CLASSES,
                                                  [c.name for c in DEVICE_CLASSES]).items()})


def _gib(size: int) -> str:
    return f"{size / 2**30:.2f} GiB"


def report_lines(report: RunReport, *, verbose: bool) -> list[str]:
    free = "would free" if report.dry_run else "freed"
    remove = "would remove" if report.dry_run else "removed"
    suffix = " (dry run, nothing deleted)" if report.dry_run else ""
    lines = [f"wsl-prune: / used before {_gib(report.used_before)} of {_gib(report.total)}{suffix}"]
    width = max(len(prune_class.name) for prune_class in CLASSES)
    for name, result in report.classes.items():
        counts = Counter(reason.split(":", 1)[0] for reason in result.kept.values())
        reasons = ", ".join(f"{reason} {count}" for reason, count in sorted(counts.items()))
        lines.append(
            f"wsl-prune: {name:<{width}} {free} {result.bytes_freed} bytes "
            f"({_gib(result.bytes_freed)}): {len(result.removed)} removed, "
            f"{len(result.kept)} kept" + (f" ({reasons})" if reasons else "")
            + (f"; failed: {result.error}" if result.error else ""))
        if verbose:
            lines += [f"wsl-prune: {name} {remove} {key} {size} bytes"
                      for key, size in sorted(result.removed.items())]
            lines += [f"wsl-prune: {name} kept {key} {reason}"
                      for key, reason in sorted(result.kept.items())]
    total = sum(result.bytes_freed for result in report.classes.values())
    lines.append(f"wsl-prune: / used after {_gib(report.used_after)}; classes {free} {_gib(total)}")
    return lines


USAGE = """\
orch prune run [--dry-run] [--only CLASS]... [-v] [--db PATH] [--machines PATH]
orch prune device [--dry-run] [--active IDS]  (run over a bot's ssh login by bot-homes)
orch prune device --jobs-root DIR [--dry-run]  (job-checkouts; reads the host's plan as JSON on stdin)
"""


def _device_jobs(root: Path, dry_run: bool) -> int:
    try:
        plan = job_cleanup.Plan.parse(sys.stdin.read())
        plan = replace(plan, dry_run=plan.dry_run or dry_run)
    except (ValueError, KeyError, TypeError) as exc:
        print(f"orch prune device: bad plan: {exc}", file=sys.stderr)
        return 2
    report = (job_cleanup.device_step(root, plan, owner_guard=True) if (root / "jobs").is_dir()
              else job_cleanup.Report({}, {}, plan.dry_run))
    print(job_cleanup.MARK, report.to_json(), flush=True)
    return 0


def _active_jobs(db: Path) -> frozenset[str] | None:
    try:
        return frozenset(row.id for row in job_cleanup.read_jobs(db)
                         if row.state in job_cleanup.ACTIVE)
    except (sqlite3.Error, OSError):
        return None


def main(argv: list[str], *, clock: Callable[[], float] = time.time,
         transport: CaptureTransport | None = None,
         statvfs: Callable[[str], os.statvfs_result] = os.statvfs) -> int:
    parser = argparse.ArgumentParser(prog="orch prune", usage=USAGE)
    commands = parser.add_subparsers(dest="command", required=True)
    host = commands.add_parser("run", prog="orch prune run")
    host.add_argument("--dry-run", action="store_true")
    host.add_argument("--only", action="append", choices=[c.name for c in CLASSES])
    host.add_argument("-v", "--verbose", action="store_true")
    host.add_argument("--db", type=Path)
    host.add_argument("--machines", type=Path)
    device = commands.add_parser("device", prog="orch prune device")
    device.add_argument("--dry-run", action="store_true")
    device.add_argument("--active")
    device.add_argument("--jobs-root", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    if args.command == "device":
        if args.jobs_root is not None:
            return _device_jobs(args.jobs_root, args.dry_run)
        active = None if args.active is None else frozenset(filter(None, args.active.split(",")))
        print(DEVICE_MARK, device_step(Context(clock(), args.dry_run, active)), flush=True)
        return 0
    db = args.db or Path(os.environ.get("ORCH_DB")
                         or Path.home() / ".local/state/factory/orch.db")
    if not db.is_file():
        print(f"wsl-prune: no orch.db at {db}", file=sys.stderr)
        return 1
    lock_path = db.parent / LOCK
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"wsl-prune: another prune holds {lock_path}", flush=True)
            return ALREADY_RUNNING
        names = args.only or [c.name for c in CLASSES]
        active = _active_jobs(db) if {"tmp", "bot-homes"} & set(names) else None
        ctx = HostContext(clock(), args.dry_run, active, db=db, machines=args.machines,
                          transport=transport if transport is not None else SshTransport())
        report = run(ctx, names, statvfs=statvfs)
    for line in report_lines(report, verbose=args.verbose):
        print(line, flush=True)
    return 1 if any(result.error for result in report.classes.values()) else 0
