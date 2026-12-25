"""What a finished job leaves under `<workdir_root>/jobs-kept/<id>/` (issue #1202).

The archive mirrors `jobs/`: the job folder's kept files go to
`jobs-kept/<id>/<id>/`, and `<id>.run`, `<id>.brief.md` and `<id>.launched`
to `jobs-kept/<id>/` under their own names. A folder keeps each top-level
regular file that HEAD does not track, every `.orch-worker*` record, the work
only its own checkout holds (worktrees.keep_placed_work), and the
same one level down in a subfolder that is a checkout (the local layout's
`repo/`). `venv/` and `interrogate-*` trees are scratch and never kept, even
when they hold their own `.git`. Other trees, symlinks and the checkout itself
are not kept, and a worktree's saved patch leaves out the files git does not
track under its dependency, build and cache trees (worktrees.ARTIFACT_TREES).
The record goes to `kept.json.tmp` before the folder is deleted and is renamed
to `kept.json` last, so a `kept.json` means the archive is whole. Retiring with
the siblings also deletes the job's temp dir `jobs/<id>.tmp`. A crash after the
`.gone` rename leaves `jobs/<id>.gone` or a `kept.json.tmp` behind for the next
pass to finish. `prune_kept` deletes every whole archive it owns that is older
than KEPT_MAX_AGE_SECONDS, and all but the KEPT_KEEP newest of each bot's.

To restore a placed job's work, in a clone of its repo that fetched origin
(K is the archive, `<sha>` the first line of `worktree.patch`, or
`refs/restored/orch-head/0` when there is no patch):

    git fetch K/unpushed.bundle '+refs/*:refs/restored/*'   # if there is one
    git checkout <sha> && git apply K/worktree.patch

then copy what you need of its top-level files from `K/<id>/`. When the bundle
lacks prerequisite commits, their branch is gone from origin: `git fetch origin
<commit>` each first. `orch-head/0` is where the job's HEAD was, `orch-head/1`
and on the HEADs of worktrees it added, `orch-stash/<n>` its stashes; one that
origin holds is absent. `index.patch` is what was staged, when that differs.

Not saved: ignored files, a bare repository among them, and, while the checkout
has core.fileMode=false, a changed executable bit.
"""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path

from lib import scratch, worktrees
from lib.remote import JOB_TMP

KEPT_ROOT = "jobs-kept"
GONE = ".gone"
KEPT_JSON = "kept.json"
PENDING = f"{KEPT_JSON}.tmp"
WORKER_RECORD = ".orch-worker"
ARCHIVED_SIBLINGS = (".run", ".brief.md", ".launched")
DELETED_SIBLINGS = (".claimed",)
SCRATCH_TREES = ("venv", "interrogate-*")
KEPT_KEEP = 15
KEPT_MAX_AGE_SECONDS = 24 * 3600.0


def _tracked(folder: Path) -> frozenset[str]:
    if not os.path.lexists(folder / ".git"):
        return frozenset()
    try:
        listed = subprocess.run(
            ["git", f"--git-dir={folder / '.git'}", "ls-tree", "-z", "--name-only", "HEAD"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
            env={**os.environ, "GIT_ALLOW_PROTOCOL": ""})  # never fetches a missing object
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    if listed.returncode != 0:
        return frozenset()
    return frozenset(os.fsdecode(name) for name in listed.stdout.split(b"\0") if name)


def _kept_files(folder: Path) -> list[Path]:
    tracked = _tracked(folder)
    return [entry for entry in folder.iterdir()
            if entry.name != ".git" and not entry.is_symlink() and entry.is_file()
            and (entry.name not in tracked or entry.name.startswith(WORKER_RECORD))]


def _scratch(sub: Path) -> bool:
    return any(fnmatch.fnmatchcase(sub.name, pattern) for pattern in SCRATCH_TREES)


def kept_entries(folder: Path) -> list[Path]:
    kept = _kept_files(folder)
    for sub in folder.iterdir():
        if (not _scratch(sub) and not sub.is_symlink() and sub.is_dir()
                and os.path.lexists(sub / ".git")):
            kept += _kept_files(sub)
    return sorted(kept)


def cross_device(root: Path) -> str | None:
    jobs = root / "jobs"
    probe = root / KEPT_ROOT if (root / KEPT_ROOT).exists() else root
    if os.stat(probe).st_dev != os.stat(jobs).st_dev:
        return f"error: {probe} is on another device than {jobs}"
    return None


def _free(path: Path) -> Path:
    candidate, n = path, 0
    while os.path.lexists(candidate):
        n += 1
        candidate = path.with_name(f"{path.name}.{n}")
    return candidate


def _targets(dest: Path, job_id: str, folder: Path) -> list[tuple[Path, Path]]:
    """Each kept entry of folder and its place in dest; raises when a symlink leads out of dest."""
    moves = [(entry, dest / job_id / entry.relative_to(folder)) for entry in kept_entries(folder)]
    for path in {dest, dest / job_id, *(target.parent for _, target in moves)}:
        if path.is_symlink():
            raise worktrees.WorktreeError(f"{path} is a symlink")
    return moves


def save_work(root: Path, job_id: str, folder: Path) -> None:
    _targets(root / KEPT_ROOT / job_id, job_id, folder)
    record = root / "jobs" / f"{job_id}.json"
    if os.path.lexists(record):
        worktrees.keep_work(root, record, folder, root / KEPT_ROOT / job_id)
    elif (folder / ".git").is_file():
        raise worktrees.WorktreeError(f"{folder} is a worktree with no job record")
    elif os.path.lexists(folder / ".git"):
        worktrees.keep_placed_work(
            folder, root / KEPT_ROOT / job_id, scratch=lambda name: _scratch(Path(name)),
            moved=frozenset(entry.name for entry in _kept_files(folder)))


def archive(root: Path, job_id: str, gone: Path, *, siblings: bool) -> None:
    jobs = root / "jobs"
    dest = root / KEPT_ROOT / job_id
    moves = _targets(dest, job_id, gone)
    if siblings:
        moves += [(jobs / f"{job_id}{suffix}", dest / f"{job_id}{suffix}")
                  for suffix in ARCHIVED_SIBLINGS]
    for source, target in moves:
        if not os.path.lexists(source):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(source, _free(target))


def retire(root: Path, job_id: str, gone: Path, *, siblings: bool, finished_at: float,
           removed_bytes: int) -> None:
    archive(root, job_id, gone, siblings=siblings)
    if siblings:
        for suffix in DELETED_SIBLINGS:
            (root / "jobs" / f"{job_id}{suffix}").unlink(missing_ok=True)
        failed = scratch.remove(root / "jobs" / f"{job_id}{JOB_TMP}")
        if failed is not None:
            raise OSError(failed)
    dest = root / KEPT_ROOT / job_id
    dest.mkdir(parents=True, exist_ok=True)
    record, pending = dest / KEPT_JSON, dest / PENDING
    archived = sorted(
        path.relative_to(dest).as_posix()
        for base, _, names in os.walk(dest) for path in (Path(base, name) for name in names)
        if path not in (record, pending) and not path.is_symlink() and path.is_file())
    pending.unlink(missing_ok=True)
    pending.write_text(json.dumps({
        "id": job_id, "finished_at": finished_at, "archived": archived,
        "removed_bytes": removed_bytes, "at": time.time()}))
    failed = scratch.remove(gone)
    if failed is not None:
        raise OSError(failed)
    record = root / "jobs" / f"{job_id}.json"
    if os.path.lexists(record):
        worktrees.retire_record(root, record)
    commit_record(root, job_id)


def commit_record(root: Path, job_id: str) -> None:
    dest = root / KEPT_ROOT / job_id
    os.replace(dest / PENDING, dest / KEPT_JSON)


def pending(root: Path) -> set[str]:
    return {path.parent.name for path in (root / KEPT_ROOT).glob(f"*/{PENDING}")}


def _archived_at(entry: Path) -> float:
    record = entry / KEPT_JSON
    try:
        return float(json.loads(record.read_text())["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return record.stat().st_mtime


def disk_bytes(paths: Iterable[Path]) -> int:
    seen: set[tuple[int, int]] = set()
    total = 0

    def add(path: str) -> None:
        nonlocal total
        try:
            info = os.lstat(path)
        except OSError:
            return
        if (info.st_dev, info.st_ino) not in seen:
            seen.add((info.st_dev, info.st_ino))
            total += info.st_blocks * 512

    for top in paths:
        add(str(top))
        if top.is_symlink() or not top.is_dir():
            continue
        for root, directories, files in os.walk(top):
            for name in (*directories, *files):
                add(os.path.join(root, name))
    return total


def prune_kept(root: Path, *, now: float, owned: frozenset[str] | None = None,
               bots: tuple[frozenset[str], ...] = (), keep: int = KEPT_KEEP,
               max_age: float = KEPT_MAX_AGE_SECONDS,
               dry_run: bool = False) -> tuple[dict[str, int], dict[str, str]]:
    kept_root = root / KEPT_ROOT
    if not kept_root.is_dir():
        return {}, {}
    entries = sorted(
        ((_archived_at(entry), entry) for entry in kept_root.iterdir()
         if (owned is None or entry.name in owned) and not entry.is_symlink()
         and (entry / KEPT_JSON).is_file() and not os.path.lexists(entry / PENDING)),
        reverse=True)
    doomed = {entry for at, entry in entries if at < now - max_age}
    for ids in bots:
        doomed.update([entry for _, entry in entries if entry.name in ids][keep:])
    freed: dict[str, int] = {}
    errors: dict[str, str] = {}
    for entry in sorted(doomed):
        size = disk_bytes([entry])
        failed = None if dry_run else scratch.remove(entry)
        gone = size if failed is None else size - disk_bytes([entry])
        if gone > 0:
            freed[entry.name] = gone
        if failed is not None:
            errors[entry.name] = failed
    return freed, errors
