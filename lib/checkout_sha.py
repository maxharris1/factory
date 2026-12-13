"""The checkout's commit, and the lock that keeps it paired with the files on disk.

Self-deploy moves HEAD and the working tree while it holds `deploy_lock`, and
refuses to move them when it cannot take it. `synchronized` reads HEAD and files
under the shared lock through a read-only handle, so a reader sees one commit
and writes nothing. `STARTED_SHA` is read when `lib` is first imported, before
any other `lib` module's source is read, so it names the commit this process loads.
"""

from __future__ import annotations

import fcntl
import re
from collections.abc import Callable
from pathlib import Path
from typing import IO, TypeVar

ROOT = Path(__file__).resolve().parent.parent
LOCK_NAME = "orch-checkout.lock"

_SHA = re.compile(r"[0-9a-f]{40}")
T = TypeVar("T")


def _git_dirs(root: Path) -> tuple[Path, Path] | None:
    git = root / ".git"
    if git.is_file():
        text = git.read_text(encoding="utf-8").strip()
        if not text.startswith("gitdir:"):
            return None
        git = (root / text.split(":", 1)[1].strip()).resolve()
    if not git.is_dir():
        return None
    common = git
    if (git / "commondir").is_file():
        common = (git / (git / "commondir").read_text(encoding="utf-8").strip()).resolve()
    return git, common


def checkout_sha(root: Path = ROOT, ref: str = "HEAD") -> str | None:
    """The full sha a ref of the checkout names, read from .git without running git."""
    try:
        dirs = _git_dirs(root)
        if dirs is None:
            return None
        git, common = dirs
        sha = ref
        if ref == "HEAD":
            sha = (git / "HEAD").read_text(encoding="utf-8").strip()
            if sha.startswith("ref: "):
                ref = sha[5:].strip()
        if not _SHA.fullmatch(sha):
            sha = ""
            for base in (git, common):
                if (base / ref).is_file():
                    sha = (base / ref).read_text(encoding="utf-8").strip()
                    break
            else:
                packed = common / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8").splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref:
                            sha = parts[0]
                            break
        if _SHA.fullmatch(sha):
            return sha
    except (OSError, UnicodeDecodeError):
        pass
    return None


class Unsynchronized(OSError):
    """The lock file exists but this account cannot open it, so a read may
    overlap a self-deploy."""


def _lock_path(root: Path) -> Path | None:
    try:
        dirs = _git_dirs(root)
    except (OSError, UnicodeDecodeError):
        return None
    return None if dirs is None else dirs[1] / LOCK_NAME


def deploy_lock(root: Path) -> IO[bytes]:
    """The checkout's lock file, created when missing and held exclusively until
    the handle closes. Raises OSError when it cannot be held."""
    path = _lock_path(root)
    if path is None:
        raise OSError(f"{root}: not a git checkout")
    handle = open(path, "ab")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
    except OSError:
        handle.close()
        raise
    return handle


def synchronized(read: Callable[[], T], root: Path = ROOT) -> tuple[str | None, T]:
    """HEAD and `read()` from one commit: read while no self-deploy holds the lock.
    Raises Unsynchronized when the lock file cannot be opened."""
    path = _lock_path(root)
    if path is None:
        return checkout_sha(root), read()
    while True:
        try:
            handle = open(path, "rb")
        except FileNotFoundError:
            result = checkout_sha(root), read()
            if not path.exists():
                return result
            continue
        except OSError as exc:
            raise Unsynchronized(f"{path}: {exc}") from exc
        with handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return checkout_sha(root), read()


def _started_sha() -> str | None:
    try:
        return synchronized(lambda: None)[0]
    except Unsynchronized:
        return checkout_sha()


STARTED_SHA = _started_sha()
