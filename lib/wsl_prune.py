"""`orch prune run` (issue #2284): free disk on the orch host's WSL `/`.

Each class in `CLASSES` sweeps one kind of leftover under its own caps:

- job-checkouts: `orch cleanup run --backlog` (lib/job_cleanup.py, #928) on
  every target in machines.yml. Finished jobs past a 6 h grace lose their
  checkout; their logs and handoffs move to `jobs-kept/<id>/`, and
  `jobs-kept/` keeps each bot's newest 15 archives, none older than 1 d; the
  pruned archives count in the class. Live, retry-held and recent jobs stay.
- db-copies: unlabelled orch.db copies (`orch.db.bak-*`, `orch.db.pre-*`,
  `pre-*`) beside orch.db and beside the rolling backup
  (lib/state_backup.py `prune_unlabelled`). The newest 5 per directory and
  anything under 48 h stay, and nothing goes while the rolling backup is
  missing or older than 24 h.
- qa-scratch: QA lane scratch in /tmp (factory-qa-claude checkouts, lanes and
  sessions; factory-qa-repos; factory-qa-cursor lanes; factory-qa-lane; the
  local Docker work root) untouched 72 h, 24 h while its root is over
  20 GiB. `.lock` files and `launches/` stay; an entry whose `<name>.lock`
  or `<stem>.lock` is held stays.
- npm: `~/.npm/_cacache` while over 1 GiB; `_npx/*` untouched 7 d.
- playwright: `~/.cache/ms-playwright/<browser>-<rev>` untouched 7 d, except
  each browser's newest rev.
- deno: `~/.cache/deno` `deps`, `gen` and `npm` while together over 1 GiB.
- docker: dangling images and build cache older than 168 h
  (`docker image prune`, `docker builder prune`); never volumes or
  containers. No docker on PATH keeps the class quiet.
- runner-work: `_work/*` but `_tool` and `_actions` of each GitHub runner
  (`~/factory-ci-runners/*`, `~/actions-runner*`, `ORCH_RUNNER_HOMES`)
  untouched 24 h. A runner with a `Runner.Worker` under it stays whole; a
  worker that cannot be placed keeps every runner.

The host classes delete through `_remove`, which refuses a symlinked root, a
root another user owns, an entry that escapes the root, is a symlink or
reaches another filesystem, and an entry a process of this user holds open
(`job_cleanup.jobs_held_open` on the entry's parent); a failed hold scan
keeps everything.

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
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lib import health, job_cleanup, job_leftovers, state_backup
from lib.remote import CaptureTransport, SshTransport

ALREADY_RUNNING = 75
LOCK = "wsl-prune.lock"
TMP = Path("/tmp")
GIB = 2**30
DAY = 86400
QA_GLOBS = {
    "factory-qa-claude": ("checkouts/*/*", "lanes/*", "sessions/*"),
    "factory-qa-repos": ("*",),
    "factory-qa-cursor": ("lanes/*",),
    "factory-qa-lane": ("*",),
}
PLAYWRIGHT_BUILD = re.compile(r"(.+)-(\d+)")
DOCKER_PRUNES = {"images": "image", "build-cache": "builder"}
DOCKER_DF_TYPES = {"images": "Images", "build-cache": "Build Cache"}
DOCKER_UNITS = {"B": 1, "kB": 10**3, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12,
                "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}
RUNNER_WORKER = "Runner.Worker"


@dataclass(frozen=True)
class Context:
    db: Path
    machines: Path | None
    now: float
    dry_run: bool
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
    keep: str | None
    locks: tuple[Path, ...] = ()


@dataclass(frozen=True)
class PruneClass:
    name: str
    sweep: Callable[[Context], ClassResult]


@dataclass(frozen=True)
class RunReport:
    used_before: int
    used_after: int
    total: int
    dry_run: bool
    classes: dict[str, ClassResult]


def _job_checkouts(ctx: Context) -> ClassResult:
    outcomes = job_cleanup.run(ctx.db, health.load_machines(ctx.machines), ctx.transport,
                               now=ctx.now, grace_hours=job_cleanup.DEFAULT_GRACE_HOURS,
                               dry_run=ctx.dry_run)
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
        removed.update({f"{label}: {job_id}": size for job_id, size in outcome.removed.items()})
        removed.update({f"{label}: {job_leftovers.KEPT_ROOT}/{job_id}": size
                        for job_id, size in outcome.pruned.items()})
        kept.update({f"{label}: {job_id}": reason for job_id, reason in outcome.kept.items()})
    return ClassResult.of(removed, kept, ctx.dry_run, errors)


def _db_copies(ctx: Context) -> ClassResult:
    rolling = state_backup.default_backup_path()
    directories = {path.resolve(): path for path in (rolling.parent, ctx.db.parent)}
    removed, kept = state_backup.prune_unlabelled(
        directories.values(), datetime.fromtimestamp(ctx.now, UTC),
        live=ctx.db, rolling=rolling, dry_run=ctx.dry_run)
    return ClassResult.of({str(path): size for path, size in removed.items()},
                          {str(path): reason for path, reason in kept.items()}, ctx.dry_run, [])


def _young(entry: Path, now: float, seconds: float) -> str | None:
    try:
        newest = entry.lstat().st_mtime
        for here, directories, files in os.walk(entry):
            for name in (*directories, *files):
                newest = max(newest, os.lstat(os.path.join(here, name)).st_mtime)
    except FileNotFoundError:
        return "young"
    return "young" if now - newest < seconds else None


def _locked(stack: ExitStack, lock: Path) -> bool:
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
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
    held_in = functools.cache(job_cleanup.jobs_held_open)
    removed: dict[str, int] = {}
    kept: dict[str, str] = {}
    for candidate in candidates:
        entry = candidate.root / candidate.relative
        if candidate.keep:
            kept[str(entry)] = candidate.keep
            continue
        with ExitStack() as stack:
            if not all(_locked(stack, lock) for lock in dict.fromkeys(candidate.locks)):
                kept[str(entry)] = "lock-held"
                continue
            try:
                outcome = _remove(candidate.root, candidate.relative, dry_run=ctx.dry_run,
                                  held=held_in(entry.parent))
            except OSError as exc:
                outcome = f"error: {exc}"
        if isinstance(outcome, int):
            removed[str(entry)] = outcome
        else:
            kept[str(entry)] = outcome
    return ClassResult.of(removed, kept, ctx.dry_run, [])


def _qa_scratch(ctx: Context) -> ClassResult:
    docker_root = Path(os.environ.get("ORCH_QA_DOCKER_WORK_ROOT") or TMP / "factory-qa-lanes")
    roots = {TMP / name: globs for name, globs in QA_GLOBS.items()} | {docker_root: ("*",)}
    candidates = []
    for root, globs in roots.items():
        if not os.path.lexists(root):
            continue
        refused = ("root-symlink" if root.is_symlink()
                   else "not-owner" if root.lstat().st_uid != os.getuid() else None)
        if refused:
            candidates.append(Candidate(root, "", refused))
            continue
        cap = DAY if job_cleanup.disk_bytes([root]) > 20 * GIB else 3 * DAY
        candidates += [
            Candidate(root, str(entry.relative_to(root)), _young(entry, ctx.now, cap),
                      (entry.with_name(f"{entry.name}.lock"),
                       entry.with_name(f"{entry.stem}.lock")))
            for pattern in globs for entry in sorted(root.glob(pattern))
            if not entry.name.endswith(".lock")]
    return _settle(ctx, candidates)


def _npm(ctx: Context) -> ClassResult:
    root = Path.home() / ".npm"
    cacache = root / "_cacache"
    candidates = [Candidate(root, "_cacache", None if job_cleanup.disk_bytes([cacache]) > GIB
                            else "under-cap")] if cacache.exists() else []
    candidates += [Candidate(root, str(entry.relative_to(root)), _young(entry, ctx.now, 7 * DAY))
                   for entry in sorted(root.glob("_npx/*"))]
    return _settle(ctx, candidates)


def _playwright(ctx: Context) -> ClassResult:
    root = Path.home() / ".cache" / "ms-playwright"
    builds = [(entry, found[1], int(found[2])) for entry in sorted(root.glob("*"))
              if entry.is_dir() and (found := PLAYWRIGHT_BUILD.fullmatch(entry.name))]
    newest: dict[str, int] = {}
    for _, browser, rev in builds:
        newest[browser] = max(rev, newest.get(browser, rev))
    return _settle(ctx, [
        Candidate(root, entry.name, "newest" if rev == newest[browser]
                  else _young(entry, ctx.now, 7 * DAY))
        for entry, browser, rev in builds])


def _deno(ctx: Context) -> ClassResult:
    root = Path.home() / ".cache" / "deno"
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


def _runner_homes() -> list[Path]:
    home = Path.home()
    found = [path for path in (*sorted(home.glob("factory-ci-runners/*")),
                               *sorted(home.glob("actions-runner*")))
             if (path / "bin" / "Runner.Listener").exists() and (path / "_work").is_dir()]
    found += [Path(path) for path in os.environ.get("ORCH_RUNNER_HOMES", "").split(os.pathsep)
              if path and os.path.isdir(path)]
    return list(dict.fromkeys(found))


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
        places = [argv[0]] if argv and os.path.isabs(argv[0]) else []
        for link in ("exe", "cwd"):
            try:
                places.append(os.readlink(process / link))
            except OSError:
                pass
        workers.append([os.path.realpath(place) for place in places])
    return workers


def _runner_work(ctx: Context) -> ClassResult:
    workers = _runner_workers()
    candidates = []
    for home in _runner_homes():
        work = home / "_work"
        if home.lstat().st_uid != os.getuid():
            candidates.append(Candidate(home, "", "not-owner"))
            continue
        inside = os.path.realpath(home) + os.sep
        if any(not places or any(place.startswith(inside) for place in places)
               for places in workers):
            candidates.append(Candidate(work, "", "worker-running"))
            continue
        candidates += [Candidate(work, entry.name, _young(entry, ctx.now, DAY))
                       for entry in sorted(work.glob("*"))
                       if entry.name not in ("_tool", "_actions")]
    return _settle(ctx, candidates)


CLASSES: tuple[PruneClass, ...] = (
    PruneClass("job-checkouts", _job_checkouts),
    PruneClass("db-copies", _db_copies),
    PruneClass("qa-scratch", _qa_scratch),
    PruneClass("npm", _npm),
    PruneClass("playwright", _playwright),
    PruneClass("deno", _deno),
    PruneClass("docker", _docker),
    PruneClass("runner-work", _runner_work),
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


def _open_up(directory: str) -> None:
    os.chmod(directory, 0o700)
    with os.scandir(directory) as entries:
        for child in entries:
            if child.is_dir(follow_symlinks=False):
                _open_up(child.path)


def _remove(root: Path, relative: str, *, dry_run: bool, held: set[str] | None) -> int | str:
    if root.is_symlink():
        return "root-symlink"
    info = root.lstat()
    if info.st_uid != os.getuid():
        return "not-owner"
    entry = root / relative
    if os.path.isabs(relative) or not os.path.realpath(entry).startswith(
            os.path.realpath(root) + os.sep):
        return "escapes-root"
    if not os.path.lexists(entry):
        return "missing"
    if entry.is_symlink():
        return "symlink"
    if _reaches_another_filesystem(entry, info.st_dev):
        return "other-filesystem"
    if held is None:
        return "held-scan-failed"
    if Path(relative).name in held:
        return "held-open"
    size = job_cleanup.disk_bytes([entry])
    if dry_run:
        return size
    if entry.is_dir():
        _open_up(str(entry))
        shutil.rmtree(entry)
    else:
        entry.unlink()
    return size


def _used(statvfs: Callable[[str], os.statvfs_result]) -> tuple[int, int]:
    found = statvfs("/")
    return (found.f_blocks - found.f_bfree) * found.f_frsize, found.f_blocks * found.f_frsize


def run(ctx: Context, names: list[str], *,
        statvfs: Callable[[str], os.statvfs_result] = os.statvfs) -> RunReport:
    used_before, total = _used(statvfs)
    results = {}
    for prune_class in CLASSES:
        if prune_class.name not in names:
            continue
        try:
            results[prune_class.name] = prune_class.sweep(ctx)
        except Exception as exc:
            traceback.print_exc()
            results[prune_class.name] = ClassResult({}, {}, ctx.dry_run,
                                                    error=f"{type(exc).__name__}: {exc}")
    used_after, _ = _used(statvfs)
    return RunReport(used_before, used_after, total, ctx.dry_run, results)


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


USAGE = "orch prune run [--dry-run] [--only CLASS]... [-v] [--db PATH] [--machines PATH]"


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
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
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
        ctx = Context(db, args.machines, clock(), args.dry_run,
                      transport if transport is not None else SshTransport())
        report = run(ctx, args.only or [c.name for c in CLASSES], statvfs=statvfs)
    for line in report_lines(report, verbose=args.verbose):
        print(line, flush=True)
    return 1 if any(result.error for result in report.classes.values()) else 0
