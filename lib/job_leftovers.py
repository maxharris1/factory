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
than KEPT_MAX_AGE_SECONDS, and all but the KEPT_KEEP newest of each bot's. One
that holds saved work stays WORK_MAX_AGE_SECONDS and does not count toward
KEPT_KEEP, so a busy bot's later jobs cannot push it out. Saved work is a patch,
a bundle, or a moved top-level file that git does not ignore (`loose_work` in
`kept.json`); the `handoff.md` every job writes is none, loose or in a patch.
Past WORK_KEEP such archives, or WORK_MAX_BYTES, of one bot in one work root the
older go sooner, those with loose files only before any with a patch or a
bundle; never its newest, nor one the same pass saved. An
archive over WORK_MAX_BYTES by itself does not use up the limit for the others.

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
import re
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
# What every job leaves, a name _free made for a second copy included: the worker's
# own records and the handoff its brief has it write and never commit.
_NO_WORK = re.compile(re.escape(WORKER_RECORD) + r".*|handoff\.md(?:\.\d+)?", re.DOTALL)
SCRATCH_TREES = ("venv", "interrogate-*")
KEPT_KEEP = 15
KEPT_MAX_AGE_SECONDS = 24 * 3600.0
WORK_MAX_AGE_SECONDS = 7 * 24 * 3600.0
WORK_KEEP = 50
WORK_MAX_BYTES = 3 << 30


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


def _loose_work(dest: Path, job_id: str, folder: Path) -> bool:
    """Whether a top-level file git does not ignore is moved, or was by a pass that crashed."""
    moving = [entry for entry in kept_entries(folder) if not _NO_WORK.fullmatch(entry.name)]
    for checkout in {entry.parent for entry in moving}:
        names = {entry.name for entry in moving if entry.parent == checkout}
        try:
            ignored = subprocess.run(
                ["git", *worktrees.NO_CLONE_HOOKS, f"--git-dir={checkout / '.git'}",
                 f"--work-tree={checkout}", "check-ignore", "-z", "--stdin"],
                cwd=checkout, input=b"".join(os.fsencode(name) + b"\0" for name in names),
                capture_output=True, timeout=60, check=False,
                env={**os.environ, "GIT_ALLOW_PROTOCOL": ""}).stdout  # never fetches a missing object
        except (OSError, subprocess.TimeoutExpired):
            ignored = b""
        if names.difference(map(os.fsdecode, ignored.split(b"\0"))):
            return True
    return any(not _NO_WORK.fullmatch(name)
               for _, _, files in os.walk(dest / job_id) for name in files)


def retire(root: Path, job_id: str, gone: Path, *, siblings: bool, finished_at: float,
           removed_bytes: int) -> None:
    loose_work = _loose_work(root / KEPT_ROOT / job_id, job_id, gone)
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
        "removed_bytes": removed_bytes, "loose_work": loose_work, "at": time.time()}))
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
    if record.is_symlink():
        return record.lstat().st_mtime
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


def _holds_commits_or_edits(entry: Path) -> bool:
    return any(path.is_file() and not path.is_symlink()
               and (name == worktrees.BUNDLE or not _only_handoff(path))
               for name in (worktrees.PATCH, worktrees.INDEX_PATCH, worktrees.BUNDLE)
               for path in entry.glob(f"{name}*"))


def _only_handoff(path: Path) -> bool:
    """Whether path is a patch that touches nothing but the top-level handoff.md."""
    found = False
    try:
        with path.open("rb") as lines:
            for line in lines:
                if line.startswith(b"diff --git "):
                    if line.rstrip(b"\n") != b"diff --git a/handoff.md b/handoff.md":
                        return False
                    found = True
    except OSError:
        return False
    return found


def _holds_work(entry: Path) -> bool:
    if _holds_commits_or_edits(entry):
        return True
    record = entry / KEPT_JSON
    try:
        return not record.is_symlink() and json.loads(record.read_text())["loose_work"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _whole(root: Path, entry: Path) -> bool:
    """A finished archive in kept_root itself, and not one a rerun is being saved into now."""
    return (not entry.is_symlink() and entry.is_dir()
            and ((entry / KEPT_JSON).is_file() or (entry / KEPT_JSON).is_symlink())
            and not os.path.lexists(entry / PENDING)
            and not any(os.path.lexists(root / "jobs" / f"{entry.name}{suffix}")
                        for suffix in worktrees.SET_ASIDE))


def _over_cap(newest_first: list[Path]) -> list[Path]:
    """Which archives go: never the newest, then those with only loose files before any with a patch
    or a bundle, the oldest first."""
    newest_first = newest_first[:1] + sorted(
        newest_first[1:], key=lambda entry: not _holds_commits_or_edits(entry))
    dropped: list[Path] = []
    total = 0
    for n, entry in enumerate(newest_first):
        size = disk_bytes([entry])
        if n and (n - len(dropped) >= WORK_KEEP or total + size > WORK_MAX_BYTES):
            dropped.append(entry)
        elif size <= WORK_MAX_BYTES:
            total += size
    return dropped


def prune_kept(root: Path, *, now: float, owned: frozenset[str] | None = None,
               bots: tuple[frozenset[str], ...] = (), keep: int = KEPT_KEEP,
               max_age: float = KEPT_MAX_AGE_SECONDS, dry_run: bool = False,
               saved: frozenset[str] = frozenset(),
               over_cap: set[str] | None = None) -> tuple[dict[str, int], dict[str, str]]:
    """Bytes freed and errors by archive name; over_cap gains each whose saved work the cap dropped.

    saved names the jobs this pass archived. max_age and keep never shorten WORK_MAX_AGE_SECONDS.
    """
    kept_root = root / KEPT_ROOT
    if not kept_root.is_dir():
        return {}, {}
    entries = sorted(
        ((_archived_at(entry), entry) for entry in kept_root.iterdir()
         if (owned is None or entry.name in owned) and _whole(root, entry)),
        reverse=True)
    work = {entry for _, entry in entries if _holds_work(entry)}
    doomed = {entry for at, entry in entries
              if at < now - (max(max_age, WORK_MAX_AGE_SECONDS) if entry in work else max_age)}
    for ids in bots:
        doomed.update([entry for _, entry in entries
                       if entry.name in ids and entry not in work][keep:])
    of_no_bot = frozenset(entry.name for entry in work).difference(*bots)
    dropped: set[Path] = set()
    for ids in (*bots, of_no_bot):
        dropped.update(entry for entry in _over_cap(
            [entry for _, entry in entries
             if entry.name in ids and entry in work and entry not in doomed])
            if entry.name not in saved)
    doomed |= dropped
    freed: dict[str, int] = {}
    errors: dict[str, str] = {}
    for entry in sorted(doomed):
        if not _whole(root, entry):
            continue
        size = disk_bytes([entry])
        failed = None if dry_run else scratch.remove(entry)
        gone = size if failed is None else size - disk_bytes([entry])
        if gone > 0:
            freed[entry.name] = gone
            if over_cap is not None and entry in dropped:
                over_cap.add(entry.name)
        if failed is not None:
            errors[entry.name] = failed
    return freed, errors
