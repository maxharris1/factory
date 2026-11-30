"""Job checkouts as git worktrees of one shared clone per repo.

A review or fix job used to leave a full clone behind in its own directory.
Here every repo has one shared bare clone under `<root>/clones/<owner>/<name>.git`,
and each job gets a detached worktree at `<root>/jobs/<job-id>`, with a
`<job-id>.json` record beside it (repo, clone, creation time, owning pid).

When the job ends, `finish` removes the worktree and prunes the clone unless
the worktree has uncommitted changes or commits on no remote-tracking ref;
it then keeps the worktree and logs why. `gc` applies the same rule to
records older than N hours whose owning process is gone. Both decide under
the clone lock, right before removing, so a job re-run that takes the
worktree over in between keeps it. gc removes only a worktree of the clone
derived from the record's repo, never one the record merely names.

The clone lock is waited on for at most CLONE_LOCK_WAIT_SECONDS. When that
wait runs out, or the clone is corrupt while other worktrees depend on it,
`prepare` makes a standalone clone at `<root>/jobs/<job-id>` instead, with
`"standalone": true` in its record and its own `<job-id>.git.lock`. finish,
gc, owns and keep_work handle it like a worktree; keep_work saves its
unpushed commits as `unpushed.bundle`, since no shared clone can pin them.

Nothing here is project-specific: the remote URL comes from a `{repo}`
template (default GitHub HTTPS), and git authenticates the usual way. A
template carrying credentials is refused, so no secret reaches git's argv or
the clone's config.
"""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

WORK_ROOT_ENV = "ORCH_WORK_ROOT"
URL_TEMPLATE_ENV = "ORCH_GIT_URL_TEMPLATE"
DEFAULT_URL_TEMPLATE = "https://github.com/{repo}.git"
DEFAULT_GC_HOURS = 24.0
NETWORK_TIMEOUT_SECONDS = 900.0
LOCAL_TIMEOUT_SECONDS = 120.0
# Above NETWORK_TIMEOUT_SECONDS, which one git call may hold the lock for.
CLONE_LOCK_WAIT_SECONDS = 1200.0
KEPT_REF = "refs/orch-kept/{job_id}"
PATCH = "worktree.patch"
INDEX_PATCH = "index.patch"
BUNDLE = "unpushed.bundle"
_SET_ASIDE = (".cleanup", ".gone")
_OPERATION_STATE = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")

_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_JOB_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_SHA = re.compile(r"^[0-9a-f]{7,64}$")

Log = Callable[[str], None]


class WorktreeError(Exception):
    """A job worktree could not be created. The message is one line."""


class _LockTimeout(WorktreeError):
    pass


@dataclass(frozen=True)
class JobCheckout:
    job_id: str
    repo: str
    path: Path
    clone: Path
    record: Path
    start: str | None = None
    standalone: bool = False

    @property
    def git_dir(self) -> Path:
        return self.path / ".git" if self.standalone else self.clone


def work_root(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    configured = os.environ.get(WORK_ROOT_ENV)
    if configured:
        return Path(configured)
    return Path.home() / "factory-work"


def url_template(explicit: str | None) -> str:
    return explicit or os.environ.get(URL_TEMPLATE_ENV) or DEFAULT_URL_TEMPLATE


_SSH_SCHEMES = ("ssh", "git+ssh", "ssh+git")


def check_remote_url(url: str) -> None:
    """Refuse a remote URL that carries credentials. Never echoes the URL.

    A password is never allowed. A user name is allowed only for SSH
    (`ssh://git@host/...` or `git@host:...`), where it is not a secret; over
    HTTPS the user slot is where tokens go. Use a git credential helper.
    """
    if "://" in url:
        scheme = url.split("://", 1)[0].lower()
        authority = urllib.parse.urlsplit(url).netloc
        user_allowed = scheme in _SSH_SCHEMES
    else:
        authority = url.split("/", 1)[0]  # scp-like [user@]host:path, or a path
        user_allowed = True
    userinfo, at, _host = authority.rpartition("@")
    if at and (":" in userinfo or not user_allowed):
        raise WorktreeError(
            "the git URL template carries credentials before '@'; "
            "remove them and let a git credential helper authenticate"
        )


def prepare(
    root: Path,
    job_id: str,
    repo: str,
    head: str | None,
    *,
    url_template: str = DEFAULT_URL_TEMPLATE,
    pid: int | None = None,
    adopt: str | None = None,
    log: Log | None = None,
) -> JobCheckout:
    """Create (or reuse) the job's worktree at head, else the default branch.

    `adopt` names the failed job a T6 retry repeats (#105). When that job's
    worktree was kept for its work (uncommitted changes or unpushed commits)
    and no live run owns it, it is moved to this job instead of starting
    from head, so the retry picks up where the first attempt stopped.
    """
    if not _JOB_ID.match(job_id):
        raise WorktreeError(f"unsafe job id {job_id!r}")
    if adopt is not None and (not _JOB_ID.match(adopt) or adopt == job_id):
        adopt = None
    if head is not None and not _SHA.match(head):
        raise WorktreeError(f"head {head!r} is not a commit SHA")
    root = root.absolute()
    clone = _clone_path(root, repo)
    jobs = root / "jobs"
    checkout = JobCheckout(
        job_id=job_id,
        repo=repo,
        path=jobs / job_id,
        clone=clone,
        record=jobs / f"{job_id}.json",
    )
    url = url_template.format(repo=repo)
    check_remote_url(url)
    jobs.mkdir(parents=True, exist_ok=True)
    loaded = _named_record(root, checkout.record)
    if (loaded is not None and loaded[0].standalone and loaded[0].repo == repo
            and (checkout.path / ".git").is_dir()):
        reused = loaded[0]
        with _checkout_lock(reused):
            _write_record(reused, pid)
        return reused
    try:
        with _clone_lock(clone):
            try:
                return _prepare_locked(root, checkout, url, head, pid, adopt, log)
            except WorktreeError as exc:
                reason = _corrupt_clone_locked(root, checkout, exc, log)
                if reason is None:
                    return _prepare_locked(root, checkout, url, head, pid, adopt, log)
    except _LockTimeout as exc:
        reason = _one_line(exc)
    return _prepare_standalone(checkout, url, head, pid, reason, log)


def _prepare_locked(
    root: Path,
    checkout: JobCheckout,
    url: str,
    head: str | None,
    pid: int | None,
    adopt: str | None,
    log: Log | None,
) -> JobCheckout:
    clone = checkout.clone
    _ensure_clone(clone, url)
    if checkout.path.exists():
        if not checkout.record.is_file() or not (checkout.path / ".git").is_file():
            raise WorktreeError(f"{checkout.path} exists and is not this job's worktree")
        reused = replace(checkout, start=recorded_start(checkout.record))
        _write_record(reused, pid)
        return reused
    if adopt is not None:
        adopted = _adopt_kept(root, adopt, checkout, pid, log)
        if adopted is not None:
            return adopted
    target = _target(clone, head)
    start = _git(clone, "rev-parse", "--verify", f"{target}^{{commit}}").strip()
    checkout = replace(checkout, start=start)
    _write_record(checkout, pid)
    try:
        _git(clone, "worktree", "add", "--detach", "--quiet", str(checkout.path), start)
    except WorktreeError:
        checkout.record.unlink(missing_ok=True)
        raise
    return checkout


def _corrupt_clone_locked(
    root: Path, checkout: JobCheckout, error: WorktreeError, log: Log | None
) -> str | None:
    """Set a corrupt clone aside and return None, or say why the job needs a
    standalone checkout. Re-raises error when the clone is not the problem
    or a rerun's worktree depends on it.
    """
    clone = checkout.clone
    if not clone.exists() or _clone_sound(clone):
        raise error
    if not _clone_in_use(root, checkout.repo, clone):
        broken = clone.with_name(f"{clone.name}.broken-{time.time_ns()}")
        clone.rename(broken)
        if log is not None:
            log(f"set aside corrupt clone {clone} as {broken}: {_one_line(error)}")
        return None
    if os.path.lexists(checkout.path):
        raise error
    return f"corrupt clone {clone} is in use: {_one_line(error)}"


def _prepare_standalone(
    checkout: JobCheckout,
    url: str,
    head: str | None,
    pid: int | None,
    reason: str,
    log: Log | None,
) -> JobCheckout:
    standalone = replace(checkout, standalone=True)
    path = standalone.path
    with _checkout_lock(standalone):
        if os.path.lexists(path):
            raise WorktreeError(f"{path} exists and is not this job's checkout")
        if log is not None:
            log(f"standalone checkout {path}: {reason}")
        # The record's live owner is what keeps job cleanup off a folder in use.
        _write_record(standalone, pid)
        try:
            _git(path.parent, "clone", "--no-checkout", "--quiet", url, str(path), network=True)
            target = _target(path, head)
            start = _git(path, "rev-parse", "--verify", f"{target}^{{commit}}").strip()
            _git(path, "checkout", "--detach", "--quiet", start)
        except WorktreeError:
            shutil.rmtree(path, ignore_errors=True)
            standalone.record.unlink(missing_ok=True)
            raise
        standalone = replace(standalone, start=start)
        _write_record(standalone, pid)
    return standalone


def _clone_in_use(root: Path, repo: str, clone: Path) -> bool:
    for record in (root / "jobs").glob("*.json"):
        data = _read_record(record)
        if data is not None and data.get("repo") == repo and data.get("standalone") is not True:
            return True
    for gitdir in clone.glob("worktrees/*/gitdir"):
        try:
            target = gitdir.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return True
        if os.path.lexists(gitdir.parent / target):
            return True
    return False


def _clone_sound(clone: Path) -> bool:
    # An explicit --git-dir keeps git from discovering a repository above a junk directory.
    try:
        _git(clone.parent, f"--git-dir={clone}", "rev-parse", "--git-dir")
        _git(clone.parent, f"--git-dir={clone}", "fsck", "--connectivity-only")
    except WorktreeError:
        return False
    return True


def fetched_clone(root: Path, repo: str, heads: tuple[str, ...], template: str) -> Path:
    """The repo's bare clone, fetched, holding every commit in heads (#130).

    The poller's read of the clone the waiter keeps for job worktrees, under
    the same lock. It never makes a worktree or moves a local ref.
    """
    clone = _clone_path(root, repo)
    url = template.format(repo=repo)
    check_remote_url(url)
    with _clone_lock(clone):
        _ensure_clone(clone, url)
        for head in heads:
            _target(clone, head)
    return clone


@contextmanager
def detached_checkout(root: Path, repo: str, head: str, template: str) -> Iterator[Path]:
    """A throwaway detached worktree of the repo's shared clone at head (#503).

    It has no job record, so gc never sees it; it is deleted on exit.
    """
    if not _SHA.match(head):
        raise WorktreeError(f"head {head!r} is not a commit SHA")
    clone = _clone_path(root, repo)
    url = template.format(repo=repo)
    check_remote_url(url)
    with tempfile.TemporaryDirectory(prefix="orch-checkout-") as scratch:
        path = Path(scratch) / "checkout"
        with _clone_lock(clone):
            _ensure_clone(clone, url)
            _target(clone, head)
            _git(clone, "worktree", "add", "--detach", "--quiet", str(path), head)
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)
            with _clone_lock(clone):
                try:
                    _pin_then_prune_locked(clone)
                except WorktreeError:
                    pass  # the next prepare or finish prunes it


def _adopt_kept(
    root: Path,
    adopt: str,
    checkout: JobCheckout,
    pid: int | None,
    log: Log | None,
) -> JobCheckout | None:
    """Move a kept, ownerless worktree of the same clone to checkout's path.

    The caller holds the clone lock. None when there is nothing to adopt.
    """
    record = checkout.record.with_name(f"{adopt}.json")
    loaded = _load_record(root, record)
    if loaded is None:
        return None
    previous, data, _created = loaded
    if previous.job_id != adopt or previous.clone != checkout.clone:
        return None
    if previous.path.is_symlink() or not previous.path.is_dir():
        return None
    if _live_owner(data) is not None:
        return None
    try:
        _require_worktree_of(previous.path, checkout.clone)
    except WorktreeError:
        return None
    reason = keep_reason(previous.path, previous.start)
    if reason is None:
        return None
    moved = replace(checkout, start=previous.start)
    _write_record(moved, pid)
    try:
        _git(checkout.clone, "worktree", "move", str(previous.path), str(moved.path))
    except WorktreeError:
        moved.record.unlink(missing_ok=True)
        raise
    record.unlink(missing_ok=True)
    if log is not None:
        log(f"reusing kept worktree of job {adopt} ({reason})")
    return moved


def finish(checkout: JobCheckout, log: Log) -> bool:
    """Remove a finished job's worktree unless it holds work. True if removed.

    Decided under the clone lock: if another live `orch job run` has taken
    the worktree over (its record names another live owner), it is kept.
    """
    with _checkout_lock(checkout):
        reason = None
        data = _read_record(checkout.record)
        if data is not None:
            owner = _live_owner(data)
            if owner is not None and owner != os.getpid():
                reason = f"in use by pid {owner}"
        if reason is None:
            reason = keep_reason(checkout.path, checkout.start)
        if reason is None:
            _remove_locked(checkout)
    if reason is not None:
        log(f"kept job worktree {checkout.path}: {reason}")
        return False
    log(f"removed job worktree {checkout.path}")
    return True


def keep_reason(path: Path, start: str | None = None) -> str | None:
    """Why a worktree must not be deleted, or None when it is disposable.

    Unpushed commits are those reachable from HEAD but from no remote-tracking
    ref and not from `start`, the commit the job was checked out at (a PR head
    fetched by SHA is on no remote-tracking ref).
    """
    if not path.exists():
        if any(os.path.lexists(f"{path}{suffix}") for suffix in _SET_ASIDE):
            return "set aside by cleanup"
        return None
    try:
        status = _git(path, "status", "--porcelain", "--untracked-files=all")
    except WorktreeError:
        return "not a readable git worktree"
    if status.strip():
        return "uncommitted changes"
    try:
        unsavable = _unsavable_state(path)
        excluded = ["--remotes"] + ([start] if start else [])
        unpushed = _git(path, "rev-list", "--count", "HEAD", "--not", *excluded)
    except WorktreeError:
        return "not a readable git worktree"
    if unsavable is not None:
        return unsavable
    if unpushed.strip() not in ("", "0"):
        return "unpushed commits"
    return None


def _unsavable_state(path: Path) -> str | None:
    if _git(path, "ls-files", "--unmerged"):
        return "conflict stages in its index"
    for state in _OPERATION_STATE:
        if os.path.lexists(path / _git(path, "rev-parse", "--git-path", state).strip()):
            return f"a git operation in progress ({state})"
    return None


def gc(
    root: Path,
    *,
    older_than_hours: float,
    log: Log,
    dry_run: bool = False,
    now: float | None = None,
) -> int:
    """Remove job worktrees older than N hours with no work and no live owner.

    Returns the number of records that could not be read or removed. The
    clone is always `<root>/clones/<owner>/<name>.git` for the record's repo
    (the record's own `clone` field is ignored), a worktree is removed only
    if it belongs to that clone, and a symlinked `jobs` directory or job
    path is refused.
    """
    root = root.absolute()
    jobs = root / "jobs"
    if jobs.is_symlink():
        log(f"skipped {jobs}: a symlink, not a job directory")
        return 1
    if not jobs.is_dir():
        return 0
    current = time.time() if now is None else now
    cutoff = older_than_hours * 3600
    problems = 0
    clones: set[Path] = set()
    for record in sorted(jobs.glob("*.json")):
        loaded = _load_record(root, record)
        if loaded is None:
            log(f"skipped unreadable job record {record}")
            problems += 1
            continue
        checkout, data, created = loaded
        if record.stem != checkout.job_id:
            log(f"skipped mismatched job record {record}")
            problems += 1
            continue
        if not checkout.standalone:
            clones.add(checkout.clone)
        age = current - created
        if age < cutoff:
            continue
        detail = f"({checkout.repo}, {int(age // 3600)}h old)"
        if dry_run:
            reason = _gc_keep_reason(checkout, data)
            if reason is not None:
                log(f"kept job worktree {checkout.path}: {reason}")
            else:
                log(f"would remove job worktree {checkout.path} {detail}")
            continue
        try:
            with _checkout_lock(checkout):
                # Decide under the lock, from the record as it is now: a
                # job re-run may have taken the worktree over since the scan.
                fresh = _load_record(root, record)
                if fresh is None or fresh[0] != checkout:
                    continue  # finished or replaced meanwhile; next gc decides
                reason = _gc_keep_reason(checkout, fresh[1])
                if reason is None:
                    _remove_locked(checkout)
        except (WorktreeError, OSError) as exc:
            log(f"could not remove job worktree {checkout.path}: {_one_line(exc)}")
            problems += 1
            continue
        if reason is not None:
            log(f"kept job worktree {checkout.path}: {reason}")
            continue
        log(f"removed job worktree {checkout.path} {detail}")
    if not dry_run:
        for clone in sorted(clones):
            if clone.is_dir():
                try:
                    with _clone_lock(clone):
                        _pin_then_prune_locked(clone)
                except WorktreeError:
                    problems += 1
    return problems


def owns(root: Path, record: Path, folder: Path) -> bool:
    """Whether record is a readable job record and folder a worktree of its clone.

    folder may be the job's worktree renamed aside: git still works there.
    """
    loaded = _named_record(root, record)
    if loaded is None:
        return False
    try:
        _require_checkout_of(folder, loaded[0])
    except WorktreeError:
        return False
    return True


def keep_work(root: Path, record: Path, folder: Path, dest: Path) -> None:
    """Save a dead job's work before its worktree folder is deleted (#1297).

    Uncommitted changes and untracked files go to `dest/worktree.patch` (the
    first free `.1`, `.2` name; one already holding the same patch is kept),
    applicable with `git apply` on HEAD. Staged content that differs from it
    goes to `dest/index.patch` the same way. Unpushed commits are pinned by
    `_pin_if_unpushed`, or for a standalone checkout saved to `dest/unpushed.bundle`
    the same way as the patches. A nested git repository, conflict stages in the index,
    or a merge, rebase, cherry-pick or revert in progress raises before
    anything is saved: no patch can hold that work.
    """
    loaded = _named_record(root, record)
    if loaded is None:
        raise WorktreeError(f"unreadable job record {record}")
    checkout = loaded[0]
    with _checkout_lock(checkout):
        _require_checkout_of(folder, checkout)
        unsavable = _unsavable_state(folder)
        if unsavable is not None:
            raise WorktreeError(f"{folder} has {unsavable}")
        with tempfile.TemporaryDirectory(prefix="orch-patch-") as scratch:
            index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
            _git(folder, "read-tree", "HEAD", env=index)
            _git(folder, "add", "-A", env=index)
            raw = _git(folder, "diff", "--cached", "--raw", "HEAD", env=index)
            if any(line.split()[1] == "160000" for line in raw.splitlines()):
                raise WorktreeError(
                    f"{folder} holds a nested git repository whose work no patch can save")
            patch = _git_bytes(folder, "diff", "--cached", "--binary", "HEAD", env=index)
        staged = _git_bytes(folder, "diff", "--cached", "--binary", "HEAD")
        if patch:
            _save_kept(dest, PATCH, patch)
        if staged and staged != patch:
            _save_kept(dest, INDEX_PATCH, staged)
        head = _git(folder, "rev-parse", "--verify", "HEAD").strip()
        if checkout.standalone:
            _bundle_if_unpushed(folder, head, checkout.start, dest)
        else:
            _pin_if_unpushed(checkout.clone, checkout.job_id, head, checkout.start)


def retire_record(root: Path, record: Path) -> None:
    """Unlink a dead owner's record whose worktree folder is gone (#1297).

    Prunes the clone's worktree admin entries, first pinning the unpushed
    HEAD of each missing job worktree that cleanup has not set aside. A no-op when the record is unreadable,
    changed, live, or its folder exists again.
    """
    loaded = _named_record(root, record)
    if loaded is None:
        return
    checkout, data, _created = loaded
    with _checkout_lock(checkout):
        if (_load_record(root, record) != loaded or _live_owner(data) is not None
                or os.path.lexists(checkout.path)):
            return
        if checkout.standalone:
            _standalone_lock(checkout).unlink(missing_ok=True)
        elif checkout.clone.is_dir():
            _pin_then_prune_locked(checkout.clone)
        record.unlink(missing_ok=True)


def _named_record(root: Path, record: Path) -> tuple[JobCheckout, dict, float] | None:
    loaded = _load_record(root, record)
    return loaded if loaded is not None and loaded[0].job_id == record.stem else None


def _pin_then_prune_locked(clone: Path) -> None:
    """Prune is clone-wide, so it would drop every missing worktree's admin
    entry, and with it the only ref to unpushed commits. One that cleanup
    renamed aside and has not saved yet is locked through the prune, so git
    keeps working in the renamed folder.
    """
    jobs = os.path.realpath(clone.parents[2] / "jobs")
    locked: list[str] = []
    try:
        for entry in _git(clone, "worktree", "list", "--porcelain").split("\n\n"):
            fields = dict(line.partition(" ")[::2] for line in entry.splitlines())
            path = fields.get("worktree")
            if (path is None or "locked" in fields or os.path.lexists(path)
                    or os.path.realpath(os.path.dirname(path)) != jobs):
                continue
            job_id = os.path.basename(path)
            if not _JOB_ID.match(job_id):
                continue
            if any(os.path.lexists(f"{path}{suffix}") for suffix in _SET_ASIDE):
                _git(clone, "worktree", "lock", "--reason", "orch-cleanup", path)
                locked.append(path)
            elif "HEAD" in fields:
                start = recorded_start(Path(jobs, f"{job_id}.json"))
                _pin_if_unpushed(clone, job_id, fields["HEAD"], start)
        _git(clone, "worktree", "prune")
    finally:
        for path in locked:
            _git(clone, "worktree", "unlock", path)


def _pin_if_unpushed(clone: Path, job_id: str, head: str, start: str | None) -> None:
    excluded = ["--remotes"] + ([start] if start else [])
    if _git(clone, "rev-list", "--count", head, "--not", *excluded).strip() == "0":
        return
    base = KEPT_REF.format(job_id=job_id)
    listed = _git(clone, "for-each-ref", "--format=%(refname) %(objectname)", "refs/orch-kept/")
    pinned = dict(line.split(" ", 1) for line in listed.splitlines())
    for ref in itertools.chain([base], (f"{base}.{n}" for n in itertools.count(1))):
        if pinned.get(ref) == head:
            return
        if ref not in pinned:
            _git(clone, "update-ref", ref, head, "")
            return


def _bundle_if_unpushed(folder: Path, head: str, start: str | None, dest: Path) -> None:
    excluded = ["--remotes"] + ([start] if start else [])
    if _git(folder, "rev-list", "--count", head, "--not", *excluded).strip() == "0":
        return
    with tempfile.TemporaryDirectory(prefix="orch-bundle-") as scratch:
        bundle = Path(scratch) / BUNDLE
        _git(folder, "bundle", "create", "--quiet", str(bundle), "HEAD", "--not", *excluded)
        _save_kept(dest, BUNDLE, bundle.read_bytes())


def _save_kept(dest: Path, name: str, content: bytes) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    target, n = dest / name, 0
    while os.path.lexists(target):
        if target.is_file() and target.read_bytes() == content:
            return
        n += 1
        target = dest / f"{name}.{n}"
    pending = dest / f".{name}.tmp"
    pending.write_bytes(content)
    os.replace(pending, target)


def _gc_keep_reason(checkout: JobCheckout, data: dict) -> str | None:
    owner = _live_owner(data)
    if owner is not None:
        return f"in use by pid {owner}"
    return keep_reason(checkout.path, checkout.start)


def _load_record(root: Path, record: Path) -> tuple[JobCheckout, dict, float] | None:
    data = _read_record(record)
    if data is None:
        return None
    try:
        job_id = str(data["job_id"])
        repo = str(data["repo"])
        checkout = JobCheckout(
            job_id=job_id,
            repo=repo,
            path=root / "jobs" / job_id,
            clone=_clone_path(root, repo),
            record=record,
            start=_valid_start(data.get("start")),
            standalone=data.get("standalone") is True,
        )
        created = float(data["created_at"])
    except (ValueError, KeyError, TypeError, WorktreeError):
        return None
    return checkout, data, created


def _read_record(record: Path) -> dict | None:
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _remove_locked(checkout: JobCheckout) -> None:
    """Remove the checkout; the caller holds its lock."""
    if checkout.path.is_symlink():
        raise WorktreeError(f"{checkout.path} is a symlink, not a job worktree")
    if checkout.standalone:
        if checkout.path.exists():
            _require_checkout_of(checkout.path, checkout)
            shutil.rmtree(checkout.path)
        checkout.record.unlink(missing_ok=True)
        _standalone_lock(checkout).unlink(missing_ok=True)
        return
    if checkout.path.exists():
        _require_checkout_of(checkout.path, checkout)
        # keep_reason found nothing to keep; --force only lets git also
        # drop ignored build output, which `worktree remove` refuses.
        _git(checkout.clone, "worktree", "remove", "--force", str(checkout.path))
    if checkout.clone.is_dir():
        _pin_then_prune_locked(checkout.clone)
    checkout.record.unlink(missing_ok=True)


def _require_checkout_of(folder: Path, checkout: JobCheckout) -> None:
    # folder may be the checkout renamed aside, so a standalone's git dir comes from folder.
    _require_worktree_of(folder, folder / ".git" if checkout.standalone else checkout.clone)


def _require_worktree_of(path: Path, clone: Path) -> None:
    try:
        common = _git(path, "rev-parse", "--git-common-dir").strip()
    except WorktreeError:
        common = ""
    if not common or (path / common).resolve() != clone.resolve():
        raise WorktreeError(f"{path} is not a worktree of {clone}")


def _clone_path(root: Path, repo: str) -> Path:
    owner, name = _split_repo(repo)
    return root / "clones" / owner / f"{name}.git"


def _split_repo(repo: str) -> tuple[str, str]:
    parts = repo.split("/")
    if len(parts) != 2 or not all(_NAME.match(part) and ".." not in part for part in parts):
        raise WorktreeError(f"unsafe repo name {repo!r}")
    return parts[0], parts[1]


def _ensure_clone(clone: Path, url: str) -> None:
    if not (clone / "HEAD").is_file():
        if clone.exists() and any(clone.iterdir()):
            raise WorktreeError(f"{clone} exists and is not a git clone")
        clone.mkdir(parents=True, exist_ok=True)
        _git(clone, "init", "--bare", "--quiet")
        _git(clone, "remote", "add", "origin", url)
    else:
        _git(clone, "remote", "set-url", "origin", url)
    _git(clone, "fetch", "--prune", "--quiet", "origin", network=True)


def _target(clone: Path, head: str | None) -> str:
    if head is None:
        try:
            _git(clone, "remote", "set-head", "origin", "--auto", network=True)
        except WorktreeError as exc:
            raise WorktreeError(f"cannot find the default branch: {exc}") from exc
        return "refs/remotes/origin/HEAD"
    if not _has_commit(clone, head):
        # A PR head is not on a branch; GitHub serves reachable SHAs directly.
        try:
            _git(clone, "fetch", "--quiet", "origin", head, network=True)
        except WorktreeError as exc:
            raise WorktreeError(f"cannot fetch {head}: {exc}") from exc
        if not _has_commit(clone, head):
            raise WorktreeError(f"cannot fetch {head}")
    return head


def _has_commit(clone: Path, sha: str) -> bool:
    try:
        _git(clone, "cat-file", "-e", f"{sha}^{{commit}}")
    except WorktreeError:
        return False
    return True


def _write_record(checkout: JobCheckout, pid: int | None) -> None:
    owner = os.getpid() if pid is None else pid
    created = time.time()
    if checkout.record.is_file():
        try:
            created = float(json.loads(checkout.record.read_text(encoding="utf-8"))["created_at"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    data = {
        "job_id": checkout.job_id,
        "repo": checkout.repo,
        "clone": str(checkout.git_dir),
        "created_at": created,
        "pid": owner,
    }
    if checkout.standalone:
        data["standalone"] = True
    if checkout.start is not None:
        data["start"] = checkout.start
    start = _process_start(owner)
    if start is not None:
        data["pid_start"] = start
    tmp = checkout.record.with_name(checkout.record.name + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, checkout.record)


def recorded_start(record: Path) -> str | None:
    try:
        return _valid_start(json.loads(record.read_text(encoding="utf-8")).get("start"))
    except (OSError, ValueError, AttributeError):
        return None


def _valid_start(value: object) -> str | None:
    return value if isinstance(value, str) and _SHA.match(value) else None


def _live_owner(data: dict) -> int | None:
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    except OSError:
        return None
    stat = _proc_stat(pid)
    if stat is not None and stat.zombie:
        return None
    recorded = data.get("pid_start")
    if recorded is not None and stat is not None and stat.start != recorded:
        return None  # the pid was reused by an unrelated process
    return pid


def record_owner_live(record: Path) -> bool | None:
    """Whether the process that owns a `<job-id>.json` record still runs; None when unreadable."""
    data = _read_record(record)
    return None if data is None else _live_owner(data) is not None


def process_start(pid: int) -> str | None:
    """A pid's start time, recorded beside it so a reused pid is not mistaken."""
    return _process_start(pid)


def pid_alive(pid: int | None, start: str | None) -> bool:
    """True while pid runs and, when start was recorded, is the same process."""
    if pid is None:
        return False
    data: dict = {"pid": pid}
    if start is not None:
        data["pid_start"] = start
    return _live_owner(data) is not None


def pid_gone(pid: int, start: str | None) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    if start is None:
        return False
    current = _process_start(pid)
    return current is not None and current != start


def parent_pid(pid: int) -> int | None:
    """A pid's parent; None if unknown."""
    stat = _proc_stat(pid)
    return stat.ppid if stat is not None else None


def descends_from(pid: int, ancestor: int, *, parent=parent_pid, limit: int = 64) -> bool:
    """True when ancestor is pid itself or one of its parents (at most limit up)."""
    current: int | None = pid
    for _ in range(limit):
        if current is None or current <= 1:
            return False
        if current == ancestor:
            return True
        current = parent(current)
    return False


def _process_start(pid: int) -> str | None:
    stat = _proc_stat(pid)
    return stat.start if stat is not None else None


class _ProcStat(NamedTuple):
    zombie: bool
    ppid: int | None
    start: str | None


def _proc_stat(pid: int) -> _ProcStat | None:
    if not os.path.isdir("/proc/self"):
        return _ps_stat(pid)
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    fields = text.rpartition(")")[2].split()
    return _ProcStat(
        zombie=fields[:1] == ["Z"],
        ppid=int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None,
        start=fields[19] if len(fields) > 19 else None,
    )


def _ps_stat(pid: int) -> _ProcStat | None:
    try:
        done = subprocess.run(
            ["ps", "-o", "stat=,ppid=,lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    fields = done.stdout.split(None, 2)
    if done.returncode != 0 or len(fields) < 3 or not fields[1].isdigit():
        return None
    return _ProcStat(zombie=fields[0].startswith("Z"), ppid=int(fields[1]), start=fields[2].strip())


@contextmanager
def _flock(lock: Path) -> Iterator[None]:
    lock.parent.mkdir(parents=True, exist_ok=True)
    wait = CLONE_LOCK_WAIT_SECONDS
    deadline = time.monotonic() + wait
    with lock.open("a+", encoding="utf-8") as handle:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _LockTimeout(f"{lock} stayed locked for {wait:g}s") from None
                time.sleep(0.1)
        yield


def _clone_lock(clone: Path) -> AbstractContextManager[None]:
    return _flock(clone.with_name(clone.name + ".lock"))


def _standalone_lock(checkout: JobCheckout) -> Path:
    # Not <job-id>.lock: job cleanup holds that one while it calls keep_work.
    return checkout.path.with_name(f"{checkout.job_id}.git.lock")


def _checkout_lock(checkout: JobCheckout) -> AbstractContextManager[None]:
    if checkout.standalone:
        return _flock(_standalone_lock(checkout))
    return _clone_lock(checkout.clone)


def _git(cwd: Path, *args: str, network: bool = False, env: dict[str, str] | None = None) -> str:
    return _run_git(cwd, args, network=network, env=env, text=True).stdout


def _git_bytes(cwd: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    return _run_git(cwd, args, network=False, env=env, text=False).stdout


def _run_git(cwd: Path, args: tuple[str, ...], *, network: bool, env: dict[str, str] | None,
             text: bool) -> subprocess.CompletedProcess:
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=environment,
            text=text,
            capture_output=True,
            check=False,
            timeout=NETWORK_TIMEOUT_SECONDS if network else LOCAL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeError(f"git {args[0]} failed: {type(exc).__name__}") from exc
    if result.returncode != 0:
        stderr = result.stderr if text else os.fsdecode(result.stderr)
        detail = " ".join(stderr.split())[:200] or f"exit {result.returncode}"
        raise WorktreeError(f"git {args[0]} failed: {detail}")
    return result


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split()) or type(exc).__name__


__all__ = [
    "BUNDLE",
    "CLONE_LOCK_WAIT_SECONDS",
    "DEFAULT_GC_HOURS",
    "INDEX_PATCH",
    "JobCheckout",
    "KEPT_REF",
    "PATCH",
    "WorktreeError",
    "check_remote_url",
    "detached_checkout",
    "finish",
    "gc",
    "keep_reason",
    "keep_work",
    "owns",
    "prepare",
    "retire_record",
    "url_template",
    "work_root",
]
