"""Job checkouts as git worktrees of one shared clone per repo.

A review or fix job used to leave a full clone behind in its own directory.
Here every repo has one shared bare clone under `<root>/clones/<owner>/<name>.git`,
and each job gets a detached worktree at `<root>/jobs/<job-id>`, with a
`<job-id>.json` record beside it (repo, clone, creation time, owning pid).

When the job ends, `finish` removes the worktree and prunes the clone unless
the worktree has uncommitted changes or commits on no remote-tracking ref;
it then keeps the worktree and logs why. `gc` applies the same rule to
records older than N hours whose owning process is gone. Every operation on
a job's checkout holds `<job-id>.git.lock`, then the clone lock unless the
record, read under the job lock, is standalone; so a job re-run that takes
the worktree over in between keeps it. gc removes only a worktree of the clone
derived from the record's repo, never one the record merely names.

The clone lock is waited on for at most CLONE_LOCK_WAIT_SECONDS. When that
wait runs out, or the clone is corrupt while other worktrees depend on it,
`prepare` makes a standalone clone at `<root>/jobs/<job-id>` instead, with
`"standalone": true` in its record. finish, gc, owns and keep_work handle it
like a worktree, except that its local branches and tags die with it, so they
count as unpushed work, and keep_work saves it as a full `unpushed.bundle`.
The origin's tags are fetched as usual and mirrored under ORIGIN_TAGS, so
they count as pushed.

A repository inside a placed job's checkout keeps the job's folder when it holds
work of its own (keep_placed_work):
- a linked worktree of the checkout: any change or untracked file git does not ignore;
- a submodule: the same, a commit its remote-tracking refs lack, or a moved commit.
  One merely left at a commit an earlier superproject commit records is not moved;
- any other clone under an ignored path: a commit it made and did not push, a stash,
  or a changed tracked file. What it fetched, tags included, is not its work, nor
  are untracked files, nor anything in one with no remote or no commit;
- any other clone elsewhere: as a submodule.

Nothing here is project-specific: the remote URL comes from a `{repo}`
template (default GitHub HTTPS), and git authenticates the usual way. A
template carrying credentials is refused, so no secret reaches git's argv or
the clone's config.
"""

from __future__ import annotations

import fcntl
import filecmp
import itertools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from lib import scratch, watchdog
from lib.remote import JOB_TMP

WORK_ROOT_ENV = "ORCH_WORK_ROOT"
URL_TEMPLATE_ENV = "ORCH_GIT_URL_TEMPLATE"
DEFAULT_URL_TEMPLATE = "https://github.com/{repo}.git"
DEFAULT_GC_HOURS = 24.0
NETWORK_TIMEOUT_SECONDS = 900.0
LOCAL_TIMEOUT_SECONDS = 120.0
CLONE_LOCK_WAIT_SECONDS = NETWORK_TIMEOUT_SECONDS + 300.0
KEPT_REF = "refs/orch-kept/{job_id}"
PATCH = "worktree.patch"
INDEX_PATCH = "index.patch"
BUNDLE = "unpushed.bundle"
ORIGIN_TAGS = "refs/remotes/origin-tags/"
# These commands use no hooks and no fsmonitor.
NO_CLONE_HOOKS = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false")
_NO_SUBMODULES = ("-c", "submodule.recurse=false", "-c", "fetch.recurseSubmodules=false")
# The settings these commands leave in a clone or checkout; any other is removed first.
_KEPT_SETTING = re.compile(
    r"core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks|autocrlf"
    r"|eol|safecrlf|longpaths|quotepath|hookspath|fsmonitor|untrackedcache|splitindex|sharedrepository|compression"
    r"|abbrev|commentchar|excludesfile|attributesfile|preloadindex|checkstat|trustctime|multipackindex|commitgraph"
    r"|whitespace|sparsecheckout|sparsecheckoutcone|bigfilethreshold)"
    r"|remote\..*\.(?:url|pushurl|fetch|push|tagopt|prune|prunetags|gh-resolved)"
    r"|extensions\.(?:worktreeconfig|objectformat|compatobjectformat|refstorage|relativeworktrees|preciousobjects)"
    r"|gc\.(?:auto|autodetach|autopacklimit|pruneexpire|reflogexpire|reflogexpireunreachable|worktreepruneexpire)"
    r"|submodule\..*\.(?:url|active|branch|ignore)|submodule\.active"
    r"|lfs\.(?:repositoryformatversion|locksverify|.*\.access|.*\.locksverify)"
    r"|fetch\.(?:prune|prunetags|parallel|writecommitgraph)|gpg\.format"
    r"|(?:diff\.(?!external$)|merge\.)[a-z0-9]+"
    r"|(?:user|author|committer|branch|push|pull|advice|color|rerere|rebase|commit|tag|status|index)\..*",
    re.IGNORECASE | re.DOTALL,
)
_LFS_FILTER = re.compile(
    r"filter\.lfs\.required\ntrue|filter\.lfs\.(?:"
    r"clean\ngit-lfs clean -- %f|smudge\ngit-lfs smudge (?:--skip )?-- %f|process\ngit-lfs filter-process(?: --skip)?)"
)
_CONFIG_BYTES = 1 << 20
_CONFIG_ATTEMPTS = 5
_CLEAN_CONFIGS: set[tuple[str, int, int, int, int]] = set()
SET_ASIDE = (".cleanup", ".gone")
ARTIFACT_TREES = ("node_modules", ".next", ".nuxt", "dist", "build", ".turbo", ".supabase", ".venv",
                  "__pycache__", ".pytest_cache")
_ARTIFACTS_EXCLUDED = tuple(f":(exclude,glob)**/{name}/**" for name in ARTIFACT_TREES)
# A placed checkout's untracked `dist` or `build` may be source: git does not ignore it.
_CACHE_TREES = frozenset(ARTIFACT_TREES) - {"dist", "build"}
MAX_SAVED_BYTES = 100 << 20
_WITH_SUBMODULES = "--ignore-submodules=none"
# Each option overrides a git config key that could make a patch `git apply` refuses.
_PATCH_FROM_HEAD = ("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--no-color",
                    "--src-prefix=a/", "--dst-prefix=b/", "-U3", "--submodule=short", _WITH_SUBMODULES,
                    "HEAD")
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
    named = sorted({job_id} if adopt is None else {job_id, adopt})
    with ExitStack() as held:
        for name in named:
            held.enter_context(_flock(_job_lock(jobs, name)))
        try:
            return _prepare_job_locked(root, checkout, url, head, pid, adopt, log)
        finally:
            for name in named:
                _drop_lock_if_gone(jobs, name)


def _prepare_job_locked(
    root: Path,
    checkout: JobCheckout,
    url: str,
    head: str | None,
    pid: int | None,
    adopt: str | None,
    log: Log | None,
) -> JobCheckout:
    loaded = _named_record(root, checkout.record)
    if loaded is not None and loaded[0].standalone and loaded[0].repo == checkout.repo:
        if _pending(loaded[1]):
            _discard_pending_locked(loaded[0])
        elif (checkout.path / ".git").is_dir():
            _write_record(loaded[0], pid)
            return loaded[0]
        elif any(os.path.lexists(f"{checkout.path}{suffix}") for suffix in SET_ASIDE):
            raise WorktreeError(f"{checkout.path} is set aside by cleanup")
    if adopt is not None and not os.path.lexists(checkout.path):
        adopted = _adopt_kept_locked(root, adopt, checkout, pid, log, standalone=True)
        if adopted is not None:
            return adopted
    try:
        with _clone_lock(checkout.clone):
            try:
                return _prepare_locked(root, checkout, url, head, pid, adopt, log)
            except WorktreeError as exc:
                reason = _corrupt_clone_locked(root, checkout, exc, log)
                if reason is None:
                    return _prepare_locked(root, checkout, url, head, pid, adopt, log)
    except _LockTimeout as exc:
        reason = _one_line(exc)
    if adopt is not None and _adoptable(root, adopt, checkout, standalone=False) is not None:
        raise WorktreeError(f"cannot adopt the kept worktree of job {adopt}: {reason}")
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
    loaded = _named_record(root, checkout.record)
    if loaded is not None and not loaded[0].standalone and _pending(loaded[1]):
        _discard_pending_locked(loaded[0])
    if checkout.path.exists():
        if not checkout.record.is_file() or not (checkout.path / ".git").is_file():
            raise WorktreeError(f"{checkout.path} exists and is not this job's worktree")
        reused = replace(checkout, start=recorded_start(checkout.record))
        _write_record(reused, pid)
        return reused
    if adopt is not None:
        adopted = _adopt_kept_locked(root, adopt, checkout, pid, log, standalone=False)
        if adopted is not None:
            return adopted
    target = _target(clone, head)
    start = _git(clone, "rev-parse", "--verify", f"{target}^{{commit}}").strip()
    checkout = replace(checkout, start=start)
    _write_record(checkout, pid, pending=True)
    try:
        _git(clone, "worktree", "add", "--detach", "--quiet", str(checkout.path), start)
    except WorktreeError:
        checkout.record.unlink(missing_ok=True)
        raise
    _write_record(checkout, pid)
    return checkout


def _corrupt_clone_locked(
    root: Path, checkout: JobCheckout, error: WorktreeError, log: Log | None
) -> str | None:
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
    if os.path.lexists(path):
        raise WorktreeError(f"{path} exists and is not this job's checkout")
    if log is not None:
        log(f"standalone checkout {path}: {reason}")
    _write_record(standalone, pid, pending=True)
    try:
        _git(path.parent, "clone", "--no-checkout", "--quiet",
             "--config", f"remote.origin.fetch=+refs/tags/*:{ORIGIN_TAGS}*", url, str(path),
             network=True)
        target = _target(path, head)
        start = _git(path, "rev-parse", "--verify", f"{target}^{{commit}}").strip()
        _git(path, "checkout", "--detach", "--quiet", start)
        for branch in _git(path, "for-each-ref", "--format=%(refname)", "refs/heads/").split():
            _git(path, "update-ref", "-d", branch)
    except WorktreeError:
        shutil.rmtree(path, ignore_errors=True)
        standalone.record.unlink(missing_ok=True)
        raise
    standalone = replace(standalone, start=start)
    _write_record(standalone, pid)
    return standalone


def _pending(data: dict) -> bool:
    return data.get("pending") is True


def _discard_pending_locked(checkout: JobCheckout) -> None:
    shared = not checkout.standalone and checkout.clone.is_dir()
    if shared:
        try:
            _git(checkout.clone, "worktree", "unlock", str(checkout.path))
        except WorktreeError:
            pass
    if not checkout.path.is_symlink():
        shutil.rmtree(checkout.path, ignore_errors=True)
    if shared:
        _pin_then_prune_locked(checkout.clone)
    checkout.record.unlink(missing_ok=True)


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


def cached_clone(root: Path, repo: str, heads: tuple[str, ...], template: str) -> Path:
    """The repo's bare clone holding every commit in heads, fetched only when one is missing."""
    clone = _clone_path(root, repo)
    if (clone / "HEAD").is_file():
        with _clone_lock(clone):
            if all(_has_commit(clone, head) for head in heads):
                return clone
    return fetched_clone(root, repo, heads, template)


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
            try:
                with _clone_lock(clone):
                    _pin_then_prune_locked(clone)
            except WorktreeError:
                pass


def _adopt_kept_locked(
    root: Path,
    adopt: str,
    checkout: JobCheckout,
    pid: int | None,
    log: Log | None,
    *,
    standalone: bool,
) -> JobCheckout | None:
    adoptable = _adoptable(root, adopt, checkout, standalone=standalone)
    if adoptable is None:
        return None
    previous, reason = adoptable
    moved = replace(checkout, start=previous.start, standalone=standalone)
    _write_record(moved, pid)
    try:
        if standalone:
            os.rename(previous.path, moved.path)
        else:
            _git(checkout.clone, "worktree", "move", str(previous.path), str(moved.path))
    except (WorktreeError, OSError) as exc:
        moved.record.unlink(missing_ok=True)
        raise WorktreeError(f"cannot move {previous.path}: {_one_line(exc)}") from exc
    previous.record.unlink(missing_ok=True)
    if log is not None:
        log(f"reusing kept worktree of job {adopt} ({reason})")
    return moved


def _adoptable(
    root: Path, adopt: str, checkout: JobCheckout, *, standalone: bool
) -> tuple[JobCheckout, str] | None:
    loaded = _load_record(root, checkout.record.with_name(f"{adopt}.json"))
    if loaded is None:
        return None
    previous, data, _created = loaded
    if (previous.job_id != adopt or previous.clone != checkout.clone
            or previous.standalone != standalone or _pending(data)):
        return None
    if previous.path.is_symlink() or not previous.path.is_dir():
        return None
    if _live_owner(data) is not None:
        return None
    try:
        _require_checkout_of(previous.path, previous)
    except WorktreeError:
        return None
    reason = keep_reason(previous.path, previous.start, standalone=standalone)
    return None if reason is None else (previous, reason)


def finish(checkout: JobCheckout, log: Log) -> bool:
    """Remove a finished job's worktree unless it holds work. True if removed.

    Decided under its lock: if another live `orch job run` has taken
    the worktree over (its record names another live owner), it is kept.
    """
    with _job_locked(checkout) as loaded:
        current = checkout if loaded is None else loaded[0]
        reason = None
        data = _read_record(checkout.record)
        if data is not None:
            owner = _live_owner(data)
            if owner is not None and owner != os.getpid():
                reason = f"in use by pid {owner}"
        if reason is None:
            reason = keep_reason(current.path, current.start, standalone=current.standalone)
        if reason is None:
            _remove_locked(current)
    if reason is not None:
        log(f"kept job worktree {checkout.path}: {reason}")
        return False
    log(f"removed job worktree {checkout.path}")
    return True


UNPUSHED = "unpushed commits"


def keep_reason(path: Path, start: str | None = None, *, standalone: bool = False,
                env: dict[str, str] | None = None) -> str | None:
    """Why a worktree must not be deleted, or None when it is disposable.

    Unpushed commits are those reachable from HEAD (from any ref of a
    standalone clone, whose refs die with it) but from no remote-tracking
    ref and not from `start`, the commit the job was checked out at (a PR head
    fetched by SHA is on no remote-tracking ref).
    """
    if not path.exists():
        if any(os.path.lexists(f"{path}{suffix}") for suffix in SET_ASIDE):
            return "set aside by cleanup"
        return None
    try:
        _clean_nested(path, env)
        status = _git(path, "status", "--porcelain", "--untracked-files=all", _WITH_SUBMODULES, env=env)
    except WorktreeError:
        return "not a readable git worktree"
    if status.strip():
        return "uncommitted changes"
    try:
        unsavable = _unsavable_state(path, env)
        unpushed = _unpushed(path, "--all" if standalone else "HEAD", start, env)
    except WorktreeError:
        return "not a readable git worktree"
    if unsavable is not None:
        return unsavable
    if unpushed:
        return UNPUSHED
    return None


def _unsavable_state(path: Path, env: dict[str, str] | None = None) -> str | None:
    if _git(path, "ls-files", "--unmerged", env=env):
        return "conflict stages in its index"
    for state in _OPERATION_STATE:
        if os.path.lexists(path / _git(path, "rev-parse", "--git-path", state, env=env).strip()):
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

    Each goes with its job's `<job_dir>.tmp` temp dir. Returns the number of
    records that could not be read or removed. The clone is always
    `<root>/clones/<owner>/<name>.git` for the record's repo (the record's
    own `clone` field is ignored), a worktree is removed only if it belongs
    to that clone, and a symlinked `jobs` directory or job path is refused.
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
            with _job_locked(checkout) as fresh:
                # Decide under the lock, from the record as it is now: a
                # job re-run may have taken the worktree over since the scan.
                if fresh is None or fresh[0] != checkout:
                    continue  # finished or replaced meanwhile; next gc decides
                reason = _gc_keep_reason(checkout, fresh[1])
                if reason is None and _pending(fresh[1]):
                    _discard_pending_locked(checkout)
                elif reason is None:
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

    Uncommitted changes to paths tracked by HEAD or the index, and untracked
    files outside ARTIFACT_TREES, go to `dest/worktree.patch` (the first free
    `.1`, `.2` name; one already holding the same patch is kept),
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
    with _job_locked(loaded[0]) as fresh:
        if fresh is None:
            raise WorktreeError(f"unreadable job record {record}")
        checkout = fresh[0]
        _require_checkout_of(folder, checkout)
        if _pending(fresh[1]):
            return
        modules = folder / _git(folder, "rev-parse", "--git-dir").strip() / "modules"
        if _clean_nested(folder) or os.path.lexists(modules):
            raise WorktreeError(f"{folder} holds a nested git repository whose work no patch can save")
        unsavable = _unsavable_state(folder)
        if unsavable is not None:
            raise WorktreeError(f"{folder} has {unsavable}")
        patches = _patches(folder, lambda index: _add_untracked(folder, index))
        _save_patches(dest, patches)
        head = _git(folder, "rev-parse", "--verify", "HEAD").strip()
        if checkout.standalone:
            if any(patches) or _unpushed(folder, "--all", checkout.start):
                _bundle_all(folder, dest)
        else:
            _pin_if_unpushed(checkout.clone, checkout.job_id, head, checkout.start)


def _add_untracked(folder: Path, index: dict[str, str]) -> None:
    others = _git_bytes(folder, "ls-files", "-z", "--others", "--exclude-standard", "--", ".",
                        *_ARTIFACTS_EXCLUDED, env=index)
    staged = _git_bytes(folder, "ls-files", "-z", "--stage", env=index).split(b"\0")
    links = {os.fsdecode(entry.partition(b"\t")[2]) for entry in staged if entry.startswith(b"160000 ")}
    if any(name.endswith(b"/") for name in others.split(b"\0")) or any(
            os.path.lexists(folder / name / ".git") for name in links):
        raise WorktreeError(f"{folder} holds a nested git repository whose work no patch can save")
    _git(folder, "add", "-A", "--", ".", *_ARTIFACTS_EXCLUDED, env=index)


def keep_placed_work(folder: Path, dest: Path, *, moved: frozenset[str],
                     scratch: Callable[[str], bool]) -> None:
    """Save a placed job's work before its own checkout (lib/remote.py) is deleted.

    Uncommitted work goes to the two patches `keep_work` writes, each led by a
    `HEAD <sha>` line naming the commit it applies on, and commits no
    remote-tracking ref holds, stashes and detached HEADs included, to
    `dest/unpushed.bundle`.
    Left out: ignored files, the top-level files in `moved`, which the archive
    keeps itself, top-level folders `scratch` accepts and _CACHE_TREES. Anything
    neither a patch nor a bundle holds raises, so the folder stays: work in a
    submodule or in another checkout inside the folder (_check_nested), or git LFS
    objects. So do changed files, a patch or a bundle over MAX_SAVED_BYTES, before
    any of it is written.
    """
    if _git(folder, "rev-parse", "--git-dir").strip() != ".git":
        raise WorktreeError(f"{folder}/.git is not a git directory")
    start = _first_head(folder / ".git")
    _clean_nested(folder)
    clean = _check_nested(folder, start, scratch)
    untracked = []
    for name in _names(folder, "ls-files", "--others", "--exclude-standard"):
        *parents, base = name.rstrip("/").split("/")
        nested = name.endswith("/")
        folders = [*parents, base] if nested else parents
        if (name in moved or not _CACHE_TREES.isdisjoint(folders)
                or (folders and scratch(folders[0]))
                or not clean.keys().isdisjoint(itertools.accumulate(folders, "{}/{}".format))):
            continue
        if nested:
            raise WorktreeError(f"{folder} holds a nested git repository {name} that cannot be checked")
        untracked.append(name)
    try:
        head = _git(folder, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except WorktreeError:  # a checkout that failed before it had a commit holds nothing
        if untracked or _git(folder, "ls-files") or _git(folder, "for-each-ref", "refs/heads", "refs/stash"):
            raise
        return
    unsavable = _unsavable_state(folder)
    if unsavable is not None:
        raise WorktreeError(f"{folder} has {unsavable}")
    behind = frozenset(name for name, git_dir in clean.items()
                       if _submodule_behind(folder, start, name, git_dir))
    rest = _all_but(behind)
    if _moves_a_submodule(_git(folder, "diff", "--raw", _WITH_SUBMODULES, "HEAD", *rest)):
        raise WorktreeError(f"{folder} has work in a submodule")
    # git diff never shows an edit to a file marked skip-worktree or assume-unchanged.
    unseen = [entry[2:] for entry in _names(folder, "ls-files", "-v")
              if entry[0] != "H" and os.path.lexists(folder / entry[2:])]
    changed = [*untracked, *unseen,
               *_names(folder, "diff", "--name-only", _WITH_SUBMODULES, "HEAD", *rest)]
    unpushed = _unpushed(folder, "--all", start)
    if (not changed and not unpushed
            and not _git(folder, "diff", "--cached", "--name-only", _WITH_SUBMODULES, "HEAD")):
        return
    size = sum(os.lstat(folder / name).st_size for name in changed if os.path.lexists(folder / name))
    if size > MAX_SAVED_BYTES:
        raise WorktreeError(f"{folder} has {size} bytes of unsaved files, over {MAX_SAVED_BYTES}")
    patches = _patches(folder, lambda index: _git_bytes(
        folder, "update-index", "--add", "--replace", "-z", "--stdin", env=index,
        stdin=b"".join(os.fsencode(name) + b"\0" for name in untracked)),
        limit=MAX_SAVED_BYTES, left_out=behind)
    # Checked after _patches: git stores a new LFS file's content only once the file is staged.
    if any((folder / ".git" / "lfs" / "objects").glob("*/*/*")):
        raise WorktreeError(f"{folder} has unsaved work beside git LFS objects")
    if unpushed or (any(patches) and _unpushed(folder, "HEAD", None)):
        _bundle_all(folder, dest, "--not", "--remotes", limit=MAX_SAVED_BYTES)
    _save_patches(dest, patches, header=f"HEAD {head}\n\n".encode())


def _check_nested(folder: Path, start: str | None, scratch: Callable[[str], bool]) -> dict[str, Path]:
    """The git directory of each checkout inside folder, ignored ones and submodules included,
    by relative path.

    Raises when one holds work of its own, as the module docstring defines it. A
    linked worktree of folder may hold commits, which the bundle takes; so may no
    other. Top-level folders scratch accepts and _CACHE_TREES are not searched, and
    an ignored bare repository counts as ignored files.
    """
    repository = folder / ".git"
    checked: dict[str, Path] = {}
    loose: set[Path] = set()
    for path in _checkouts_in(folder, scratch):
        name = path.relative_to(folder).as_posix()
        reason: str | None
        try:
            git_dir = checked[name] = _git_dir_of(path, folder)
            if git_dir.exists() and not git_dir.resolve().is_relative_to(folder.resolve()):
                raise WorktreeError("it belongs to a repository outside the folder")
            env = {"GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(path), "GIT_OPTIONAL_LOCKS": "0"}
            linked = git_dir.parent == repository / "worktrees"
            if linked:
                pushed = _git(path, "rev-parse", "--verify", "HEAD", env=env).strip()
            else:
                pushed = _gitlink(folder, start, name) or start
            around = next(parent for parent in path.parents
                          if parent == folder or parent.relative_to(folder).as_posix() in checked)
            if not git_dir.is_relative_to(repository) and (
                    around in loose or _ignored(around, path, repository if around == folder
                                                else checked[around.relative_to(folder).as_posix()])):
                loose.add(path)
                reason = _own_work(path, git_dir, env)
            else:
                known = pushed if pushed and _has_commit(path, pushed, env) else None
                reason = keep_reason(path, known, standalone=not linked, env=env)
                if reason == UNPUSHED and not linked and not _made_here(path, git_dir, known, env):
                    reason = None  # a shallow submodule: its commits are on no remote-tracking ref
        except WorktreeError as exc:
            reason = _one_line(exc)
        if reason is not None:
            raise WorktreeError(
                f"{folder} holds a nested git repository {name}/ with its own work: {reason}")
    # A submodule's repository outlives its checkout here.
    for here, directories, files in os.walk(repository):
        path = Path(here)
        if (path != repository and "HEAD" in files and "objects" in directories
                and path not in checked.values()
                and _made_here(path, path, None, {"GIT_DIR": here, "GIT_WORK_TREE": here})):
            raise WorktreeError(f"{folder} has work in a removed submodule {path.relative_to(repository)}")
        directories[:] = set(directories) - {"objects", "refs", "logs", "hooks", "lfs"}
    return checked


def _ignored(around: Path, path: Path, git_dir: Path) -> bool:
    try:
        _git(around, "check-ignore", "-q", "--", path.relative_to(around).as_posix(),
             env={"GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(around)})
    except WorktreeError:
        return False
    return True


def _own_work(path: Path, git_dir: Path, env: dict[str, str]) -> str | None:
    """Why the clone at path, under an ignored path, holds work, or None.

    What was last fetched and HEAD's first commit came from the remote, on no remote-tracking ref when
    fetched by name. Its submodules are checkouts of their own.
    """
    if not any(os.path.lexists(git_dir / name) for name in ("HEAD", "objects")):
        return None
    if not _git(path, "remote", env=env) or not _git(path, "rev-list", "-n1", "--all", env=env):
        return None
    if _git(path, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all", env=env):
        return "uncommitted changes"
    return UNPUSHED if _made_here(path, git_dir, "--tags", env) else None


def _made_here(path: Path, git_dir: Path, pushed: str | None, env: dict[str, str]) -> bool:
    """Whether the clone holds a commit that pushed, a remote-tracking ref, HEAD's first commit
    or one last fetched from a remote does not reach."""
    fetched = [commit for commit in (_first_head(git_dir, fetched=True), *_last_fetched(path, git_dir, env))
               if commit and _has_commit(path, commit, env)]
    return bool(_git(path, "rev-list", "-n1", "--all", "--not", "--remotes",
                     *([pushed] if pushed else []), *fetched, env=env))


def _last_fetched(path: Path, git_dir: Path, env: dict[str, str]) -> list[str]:
    """The commits FETCH_HEAD says came from one of the clone's remotes. `git fetch .` and a fetch
    from another folder write it too, and those commits may be on no remote."""
    lines = []
    # A linked worktree's commit was mostly fetched in the clone it belongs to.
    for home in (git_dir, git_dir.parent.parent) if git_dir.parent.name == "worktrees" else (git_dir,):
        with suppress(FileNotFoundError):
            lines += os.fsdecode((home / "FETCH_HEAD").read_bytes()).splitlines()
    remotes = {_as_fetched(line.partition("\t")[2].rpartition(" (")[0])
               for line in _git(path, "remote", "-v", env=env).splitlines() if "(fetch)" in line}
    fetched = []
    for line in lines:
        commit, _, note = line.partition("\t")
        source = note.rpartition("\t")[2]
        if _as_fetched(source.rpartition(" of ")[2]) in remotes and (known := _valid_start(commit)):
            fetched.append(known)
    return fetched


def _as_fetched(url: str) -> str:
    """url as git writes it to FETCH_HEAD: without a user, a password, a final slash or .git."""
    return re.sub(r"^([a-z0-9+]+://)[^/@]*@|^[^/@:]*@(?=[^/]*:)", r"\1", url).rstrip("/").removesuffix(".git").rstrip("/")


def _submodule_behind(folder: Path, start: str | None, name: str, git_dir: Path) -> bool:
    """Whether the clean submodule at name is only not updated: it is at the commit that start or
    an earlier commit of HEAD records, and nothing is staged for it."""
    recorded = _gitlink(folder, "HEAD", name)
    if recorded is None:
        return False
    at = _git(folder / name, "rev-parse", "--verify", "HEAD",
              env={"GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(folder / name)}).strip()
    here = f":(literal){name}"
    if at == recorded or _git(folder, "diff", "--cached", "--raw", _WITH_SUBMODULES, "HEAD", "--", here):
        return False
    return at == _gitlink(folder, start, name) or bool(_git(
        folder, "log", "-1", "--no-show-signature", "--format=%H", "--full-history",
        f"--find-object={at}", "HEAD", "--", here))


def _all_but(names: frozenset[str]) -> tuple[str, ...]:
    return ("--", ".", *(f":(exclude,literal){name}" for name in sorted(names))) if names else ()


def _checkouts_in(folder: Path, scratch: Callable[[str], bool]) -> Iterator[Path]:
    def unreadable(error: OSError) -> None:
        raise error

    for here, directories, files in os.walk(folder, onerror=unreadable):
        path = Path(here)
        if path != folder and (".git" in directories or ".git" in files):
            yield path
        directories[:] = [name for name in directories if name != ".git" and name not in _CACHE_TREES
                          and not (path == folder and scratch(name))]


def _git_dir_of(path: Path, folder: Path) -> Path:
    """The git directory of the checkout at path, also when it names folder as it was before cleanup
    renamed it aside."""
    dot_git = path / ".git"
    if dot_git.is_dir():
        return dot_git
    named = os.fsdecode(dot_git.read_bytes()).removeprefix("gitdir:").strip()
    git_dir = Path(os.path.normpath(path / named))
    home = folder.with_name(folder.name.removesuffix(SET_ASIDE[0]))
    for base in (home, Path(os.path.realpath(home))):
        if git_dir.is_relative_to(base):
            return folder / git_dir.relative_to(base)
    return git_dir


def _gitlink(folder: Path, commit: str | None, name: str) -> str | None:
    """The submodule commit recorded at name in commit."""
    fields = _git(folder, "ls-tree", commit, "--", name).split() if commit else []
    return fields[2] if fields[:1] == ["160000"] else None


def _moves_a_submodule(raw: str) -> bool:
    return any(line.split(" ")[1] == "160000" for line in raw.split("\n") if line.startswith(":"))


def _names(folder: Path, *args: str) -> list[str]:
    return [os.fsdecode(name) for name in _git_bytes(folder, args[0], "-z", *args[1:]).split(b"\0") if name]


def _first_head(git_dir: Path, *, fetched: bool = False) -> str | None:
    """The commit a checkout started at: the new side of HEAD's first reflog entry.

    None once that entry has expired: the first one left may be the job's own commit. With
    fetched, None also unless the entry is a clone or a checkout: a commit, am or pull may have made it.
    """
    try:
        with (git_dir / "logs" / "HEAD").open("rb") as log:
            entry, _, action = log.readline().partition(b"\t")
        before, after = entry.split()[:2]
    except (OSError, ValueError):
        return None
    if before.strip(b"0") or (fetched and not action.startswith((b"clone:", b"checkout:"))):
        return None
    return _valid_start(os.fsdecode(after))


def _patches(folder: Path, add_untracked: Callable[[dict[str, str]], object],
             limit: int | None = None, left_out: frozenset[str] = frozenset()) -> tuple[bytes, bytes]:
    """The uncommitted work on disk and the staged work, as patches; empty when there is none.

    add_untracked stages the untracked files to keep in the index its environment names.
    The submodules left_out names stay as HEAD records them.
    """
    with tempfile.TemporaryDirectory(prefix="orch-patch-") as staging:
        index = {"GIT_INDEX_FILE": str(Path(staging) / "index")}
        _git(folder, "read-tree", "HEAD", env=index)
        tracked = _git_bytes(folder, "ls-files", "-z", *_all_but(left_out))
        _git_bytes(folder, "update-index", "--add", "--remove", "--replace", "-z",
                   "--stdin", env=index, stdin=tracked)
        add_untracked(index)
        _git(folder, "add", "-u", *_all_but(left_out), env=index)
        if _moves_a_submodule(_git(folder, "diff", "--cached", "--raw", _WITH_SUBMODULES, "HEAD", env=index)):
            raise WorktreeError(
                f"{folder} holds a nested git repository whose work no patch can save")
        patch = _git_bytes(folder, *_PATCH_FROM_HEAD, env=index, limit=limit)
    return patch, _git_bytes(folder, *_PATCH_FROM_HEAD, limit=limit)


def _save_patches(dest: Path, patches: tuple[bytes, bytes], header: bytes = b"") -> None:
    patch, staged = patches
    if patch:
        _save_kept(dest, PATCH, lambda pending: pending.write_bytes(header + patch))
    if staged and staged != patch:
        _save_kept(dest, INDEX_PATCH, lambda pending: pending.write_bytes(header + staged))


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
    with _job_locked(checkout) as fresh:
        if (fresh != loaded or _live_owner(data) is not None
                or os.path.lexists(checkout.path)):
            return
        if not checkout.standalone and checkout.clone.is_dir():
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
            if any(os.path.lexists(f"{path}{suffix}") for suffix in SET_ASIDE):
                _git(clone, "worktree", "lock", "--reason", "orch-cleanup", path)
                locked.append(path)
            elif "HEAD" in fields:
                start = recorded_start(Path(jobs, f"{job_id}.json"))
                _pin_if_unpushed(clone, job_id, fields["HEAD"], start)
        _git(clone, "worktree", "prune")
    finally:
        for path in locked:
            _git(clone, "worktree", "unlock", path)


def _unpushed(git_dir: Path, tips: str, start: str | None, env: dict[str, str] | None = None) -> bool:
    excluded = ["--remotes"] + ([start] if start else [])
    count = _git(git_dir, "rev-list", "--count", tips, "--not", *excluded, env=env)
    return count.strip() not in ("", "0")


def _pin_if_unpushed(clone: Path, job_id: str, head: str, start: str | None) -> None:
    if not _unpushed(clone, head, start):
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


def _bundle_all(folder: Path, dest: Path, *excluded: str, limit: int | None = None) -> None:
    """Bundle every ref, stash and worktree HEAD of folder's repository.

    Only refs/* come back with one fetch, so each stash and HEAD gets a ref there.
    """
    if _git(folder, "for-each-ref", "refs/stash"):
        stashes = _git(folder, "log", "-g", "--no-show-signature", "--format=%H", "refs/stash").split()
        for n, stash in enumerate(stashes):
            _git(folder, "update-ref", f"refs/orch-stash/{n}", stash)
    listed = _git(folder, "worktree", "list", "--porcelain").splitlines()
    heads = [line.split()[1] for line in listed if line.startswith("HEAD ")]
    for n, head in enumerate(heads):
        if head.strip("0"):
            _git(folder, "update-ref", f"refs/orch-head/{n}", head)
    create = ("-c", "pack.threads=1", "bundle", "create")
    tips = ("HEAD", "--all", *excluded)
    if limit is None:
        _save_kept(dest, BUNDLE, lambda pending: _git(folder, *create, str(pending), *tips))
    else:
        bundle = _git_bytes(folder, *create, "-", *tips, limit=limit)
        _save_kept(dest, BUNDLE, lambda pending: pending.write_bytes(bundle))


def _save_kept(dest: Path, name: str, write: Callable[[Path], object]) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    pending = dest / f".{name}.tmp"
    pending.unlink(missing_ok=True)
    try:
        pending.touch(mode=0o600)
        write(pending)
        pending.chmod(0o600)
        _sync(pending)
    except BaseException:
        pending.unlink(missing_ok=True)
        raise
    target, n = dest / name, 0
    while os.path.lexists(target):
        if (target.is_file() and not target.is_symlink()
                and filecmp.cmp(target, pending, shallow=False)):
            pending.unlink()
            return
        n += 1
        target = dest / f"{name}.{n}"
    os.replace(pending, target)
    _sync(dest)


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _gc_keep_reason(checkout: JobCheckout, data: dict) -> str | None:
    owner = _live_owner(data)
    if owner is not None:
        return f"in use by pid {owner}"
    if _pending(data):
        return None
    return keep_reason(checkout.path, checkout.start, standalone=checkout.standalone)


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
    if checkout.path.is_symlink():
        raise WorktreeError(f"{checkout.path} is a symlink, not a job worktree")
    if checkout.path.exists():
        _require_checkout_of(checkout.path, checkout)
        if checkout.record.is_file():
            _write_record(checkout, None, pending=True)
        if checkout.standalone:
            shutil.rmtree(checkout.path)
        else:
            # keep_reason found nothing to keep; --force only lets git also
            # drop ignored build output, which `worktree remove` refuses.
            _git(checkout.clone, "worktree", "remove", "--force", str(checkout.path))
    failed = scratch.remove(checkout.path.with_name(checkout.path.name + JOB_TMP))
    if failed is not None:
        raise WorktreeError(failed)
    if not checkout.standalone and checkout.clone.is_dir():
        _pin_then_prune_locked(checkout.clone)
    checkout.record.unlink(missing_ok=True)


def _require_checkout_of(folder: Path, checkout: JobCheckout) -> None:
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
        _git(clone, "config", "--replace-all", "remote.origin.url", url)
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


def _has_commit(clone: Path, sha: str, env: dict[str, str] | None = None) -> bool:
    try:
        _git(clone, "cat-file", "-e", f"{sha}^{{commit}}", env=env)
    except WorktreeError:
        return False
    return True


def _write_record(checkout: JobCheckout, pid: int | None, *, pending: bool = False) -> None:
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
    if pending:
        data["pending"] = True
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
    if stat is None and pid_gone(pid, None):
        return None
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
    while True:
        with lock.open("a+", encoding="utf-8") as handle:
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        watchdog.beat()
                        raise _LockTimeout(f"{lock} stayed locked for {wait:g}s") from None
                    time.sleep(0.1)
            try:
                current = os.stat(lock)
            except FileNotFoundError:
                continue
            if os.path.samestat(current, os.fstat(handle.fileno())):
                watchdog.beat()
                yield
                return


def _clone_lock(clone: Path) -> AbstractContextManager[None]:
    return _flock(clone.with_name(clone.name + ".lock"))


def _job_lock(jobs: Path, job_id: str) -> Path:
    return jobs / f"{job_id}.git.lock"


@contextmanager
def _job_locked(checkout: JobCheckout) -> Iterator[tuple[JobCheckout, dict, float] | None]:
    jobs = checkout.record.parent
    with _flock(_job_lock(jobs, checkout.job_id)):
        try:
            loaded = _named_record(jobs.parent, checkout.record)
            current = checkout if loaded is None else loaded[0]
            if current.standalone:
                yield loaded
            else:
                with _clone_lock(current.clone):
                    yield loaded
        finally:
            _drop_lock_if_gone(jobs, checkout.job_id)


def _drop_lock_if_gone(jobs: Path, job_id: str) -> None:
    if not any(os.path.lexists(jobs / f"{job_id}{suffix}") for suffix in ("", ".json")):
        _job_lock(jobs, job_id).unlink(missing_ok=True)


def _git(cwd: Path, *args: str, network: bool = False, env: dict[str, str] | None = None) -> str:
    return _run_git(cwd, args, network=network, env=env, text=True).stdout


def _git_bytes(cwd: Path, *args: str, env: dict[str, str] | None = None,
               stdin: bytes | None = None, limit: int | None = None) -> bytes:
    if limit is not None:
        return _capped_git(cwd, args, env, limit)
    return _run_git(cwd, args, network=False, env=env, text=False, stdin=stdin).stdout


def _capped_git(cwd: Path, args: tuple[str, ...], env: dict[str, str] | None, limit: int) -> bytes:
    """git's output, held in memory; git is killed and this raises once it passes limit bytes."""
    command, environment = _prepared(cwd, args, env)
    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(
                command, cwd=cwd, env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, start_new_session=True)
        except OSError as exc:
            raise WorktreeError(f"git {args[0]} failed: {type(exc).__name__}") from exc
        expired = threading.Event()

        def stop() -> None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

        def expire() -> None:
            expired.set()
            stop()

        timer = threading.Timer(LOCAL_TIMEOUT_SECONDS, expire)
        timer.start()
        try:
            assert process.stdout is not None
            with process.stdout as out:
                output = out.read(limit + 1)
            if len(output) > limit:
                stop()
            code = process.wait()
        finally:
            timer.cancel()
            if process.returncode is None:
                stop()
                process.wait()
        if len(output) > limit:
            raise WorktreeError(f"{cwd} has unsaved work of over {limit} bytes")
        if expired.is_set():
            raise WorktreeError(f"git {args[0]} failed: TimeoutExpired")
        if code != 0:
            errors.seek(0)
            detail = " ".join(os.fsdecode(errors.read()).split())[:200] or f"exit {code}"
            raise WorktreeError(f"git {args[0]} failed: {detail}")
    return output


def _prepared(cwd: Path, args: tuple[str, ...], env: dict[str, str] | None) -> tuple[list[str], dict[str, str]]:
    """The command and environment of a git call, once the repository it uses has only known settings."""
    environment = {
        **os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CEILING_DIRECTORIES": str(cwd.absolute().parent), **(env or {}),
    }
    if env and "GIT_DIR" in env:
        _clean_named(Path(env["GIT_DIR"]), Path(env["GIT_WORK_TREE"]))
    elif args[0].startswith("--git-dir="):
        clone = Path(args[0].removeprefix("--git-dir="))
        if os.path.lexists(clone / ".git"):
            raise WorktreeError(f"{clone} holds a checkout")
        clean_settings(clone)
    else:
        clean_settings(cwd)
    options = [*NO_CLONE_HOOKS, *_NO_SUBMODULES]
    if os.path.lexists(cwd / ".git"):  # never read the folder itself as a bare repository
        options += ["-c", "safe.bareRepository=explicit"]
    return ["git", *options, *args], environment


def _run_git(cwd: Path, args: tuple[str, ...], *, network: bool, env: dict[str, str] | None,
             text: bool, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    command, environment = _prepared(cwd, args, env)
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            encoding="utf-8" if text else None,
            errors="surrogateescape" if text else None,
            input=stdin,
            capture_output=True,
            check=False,
            timeout=NETWORK_TIMEOUT_SECONDS if network else LOCAL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeError(f"git {args[0]} failed: {type(exc).__name__}") from exc
    finally:
        watchdog.beat()
    if result.returncode != 0:
        stderr = result.stderr if text else os.fsdecode(result.stderr)
        detail = " ".join(stderr.split())[:200] or f"exit {result.returncode}"
        raise WorktreeError(f"git {args[0]} failed: {detail}")
    return result


def clean_settings(cwd: Path) -> None:
    """Leave only _KEPT_SETTING in the repository git finds in cwd: a clone, a
    worktree of one, or a checkout with a repository of its own."""
    try:
        for config in _config_files(cwd):
            _clean_config(config)
    except (OSError, ValueError) as exc:
        raise WorktreeError(f"cannot read the settings of {cwd}: {type(exc).__name__}") from exc


def _config_files(cwd: Path) -> tuple[Path, ...]:
    dot_git = cwd / ".git"
    for path in (cwd, dot_git):
        if path.is_symlink():
            raise WorktreeError(f"{path} is a link")
    if dot_git.is_file():
        git_dir = _named_git_dir(dot_git).resolve()
        listed = git_dir / _line(git_dir / "gitdir")
        renamed = [f"{listed.parent.name}{suffix}" for suffix in SET_ASIDE]  # by cleanup, before it saves the work
        if not (listed.samefile(dot_git) if listed.exists() else cwd.name in renamed):
            raise WorktreeError(f"{cwd} is not the worktree its clone lists")
        common = git_dir.parent.parent
        if git_dir.parent.name != "worktrees" or _line(git_dir / "commondir") != "../..":
            raise WorktreeError(f"{git_dir} does not belong to its clone")
    elif dot_git.is_dir():
        git_dir = common = dot_git
    elif os.path.lexists(cwd / "HEAD"):
        git_dir = common = cwd
    else:
        return ()
    if os.path.lexists(common / "commondir"):
        raise WorktreeError(f"{common} is not a repository of its own")
    return tuple(dict.fromkeys((common / "config", common / "config.worktree", git_dir / "config.worktree")))


def _clean_named(git_dir: Path, work_tree: Path) -> None:
    """Leave only _KEPT_SETTING in the repository GIT_DIR names for work_tree."""
    try:
        common = git_dir
        if os.path.lexists(git_dir / "commondir"):
            common = git_dir.parent.parent
            if git_dir.parent.name != "worktrees" or _line(git_dir / "commondir") != "../..":
                raise WorktreeError(f"{git_dir} is not a repository of its own")
        if os.path.lexists(common / "commondir"):
            raise WorktreeError(f"{common} is not a repository of its own")
        for config in dict.fromkeys((common / "config", common / "config.worktree", git_dir / "config.worktree")):
            _clean_config(config, submodule=work_tree)
    except (OSError, ValueError) as exc:
        raise WorktreeError(f"cannot read the settings of {git_dir}: {type(exc).__name__}") from exc


def _clean_nested(folder: Path, env: dict[str, str] | None = None) -> set[str]:
    """Clean each checked-out submodule of a job's checkout, because `git status`
    runs git in it. Returns the paths of the checkout's own submodules."""
    try:
        return _clean_submodules(folder, env)
    except (OSError, ValueError) as exc:
        raise WorktreeError(f"cannot read the submodules of {folder}: {type(exc).__name__}") from exc


def _clean_submodules(folder: Path, env: dict[str, str] | None) -> set[str]:
    cleaned = set()
    git_dir = (folder / _git(folder, "rev-parse", "--git-dir", env=env).strip()).resolve()
    pending = [(folder, git_dir)]
    while pending:
        parent, parent_dir = pending.pop()
        for entry in _git_listing(parent, parent_dir):
            meta, _, name = entry.partition("\t")
            nested = parent / name
            dot_git = nested / ".git"
            if not meta.startswith("160000 ") or not os.path.lexists(dot_git):
                continue
            nested_dir = dot_git
            if dot_git.is_file():
                nested_dir = _named_git_dir(dot_git)
            if dot_git.is_symlink() or nested.resolve() != parent.resolve() / name or not nested_dir.resolve().is_relative_to(
                    nested.resolve() if nested_dir == dot_git else git_dir / "modules"):
                raise WorktreeError(f"{nested} is not a submodule of {folder}")
            nested_dir = nested_dir.resolve()
            if os.path.lexists(nested_dir / "commondir"):
                raise WorktreeError(f"{nested_dir} is not a repository of its own")
            for config in (nested_dir / "config", nested_dir / "config.worktree"):
                _clean_config(config, submodule=nested)
            pending.append((nested, nested_dir))
            if parent == folder:
                cleaned.add(name)
    return cleaned


def _git_listing(folder: Path, git_dir: Path) -> list[str]:
    """What the index and HEAD of a checkout hold, as `mode ...<tab>path`."""
    listed = []
    for command in (("ls-files", "--stage", "-z"), ("ls-tree", "-r", "-z", "HEAD")):
        try:
            done = subprocess.run(
                ["git", *NO_CLONE_HOOKS, f"--git-dir={git_dir}", "--work-tree=.", *command], cwd=folder,
                capture_output=True, text=True, errors="surrogateescape", check=False, timeout=LOCAL_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorktreeError(f"git {command[0]} failed: {type(exc).__name__}") from exc
        if done.returncode != 0 and command[0] == "ls-files":  # HEAD may name no commit yet
            raise WorktreeError(f"git ls-files failed in {folder}: exit {done.returncode}")
        listed += [entry for entry in done.stdout.split("\0") if entry]
    return listed


def _named_git_dir(dot_git: Path) -> Path:
    line = _line(dot_git)
    name = line.removeprefix("gitdir: ")
    if name == line or name != name.strip():
        raise WorktreeError(f"{dot_git} names no repository")
    return dot_git.parent / name


def _line(path: Path) -> str:
    if not path.is_file():
        raise WorktreeError(f"{path} is not a file")
    return os.fsdecode(path.read_bytes()).removesuffix("\n")


def _clean_config(config: Path, *, submodule: Path | None = None) -> None:
    for attempt in range(_CONFIG_ATTEMPTS):
        try:
            found = config.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(found.st_mode) or found.st_size > _CONFIG_BYTES:
            raise WorktreeError(f"{config} is not a plain settings file")
        seen = (str(config), found.st_ino, found.st_mtime_ns, found.st_ctime_ns, found.st_size)
        if seen in _CLEAN_CONFIGS:
            return
        try:
            extra = _extra_settings(config, submodule)
            for name in extra:
                _file_config(config, "--unset-all", name)
        except WorktreeError:  # another process may hold the file's lock
            if attempt == _CONFIG_ATTEMPTS - 1:
                raise
            time.sleep(0.2)
            continue
        if not extra:
            if time.time_ns() - found.st_ctime_ns > 1_000_000_000:
                _CLEAN_CONFIGS.add(seen)
            return
    raise WorktreeError(f"{config} keeps changing")


def _extra_settings(config: Path, submodule: Path | None) -> list[str]:
    names: dict[str, None] = {}
    for entry in filter(None, _file_config(config, "--list", "-z").split("\0")):
        name, _, value = entry.partition("\n")
        kept: object = _KEPT_SETTING.fullmatch(name) or _LFS_FILTER.fullmatch(entry)
        # A submodule's repository is outside its work tree and names it.
        if name == "core.worktree" and submodule is not None:
            kept = (config.parent / value).resolve() == submodule.resolve()
        if config.name == "config.worktree" and name.startswith("remote."):
            kept = None
        if not kept:
            names[name] = None
    return list(names)


def _file_config(config: Path, *args: str) -> str:
    try:
        done = subprocess.run(
            ["git", "config", "--file", str(config), *args], cwd="/", capture_output=True, text=True,
            errors="surrogateescape", check=False, timeout=LOCAL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeError(f"git config failed: {type(exc).__name__}") from exc
    if done.returncode != 0:
        raise WorktreeError(f"git config could not clean {config}: exit {done.returncode}")
    return done.stdout


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split()) or type(exc).__name__


__all__ = [
    "BUNDLE",
    "CLONE_LOCK_WAIT_SECONDS",
    "DEFAULT_GC_HOURS",
    "INDEX_PATCH",
    "JobCheckout",
    "KEPT_REF",
    "NO_CLONE_HOOKS",
    "PATCH",
    "WorktreeError",
    "check_remote_url",
    "clean_settings",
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
