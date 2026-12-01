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

Later classes delete through `_remove`, which refuses a symlinked root, a
root another user owns, an entry that escapes the root, is a symlink or
reaches another filesystem, and an entry a process of this user holds open
(`job_cleanup.jobs_held_open`); a failed hold scan keeps everything.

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
import os
import shutil
import sys
import time
import traceback
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lib import health, job_cleanup, job_leftovers, state_backup
from lib.remote import CaptureTransport, SshTransport

ALREADY_RUNNING = 75
LOCK = "wsl-prune.lock"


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


CLASSES: tuple[PruneClass, ...] = (
    PruneClass("job-checkouts", _job_checkouts),
    PruneClass("db-copies", _db_copies),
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
    if Path(relative).parts[0] in held:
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
