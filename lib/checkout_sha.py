"""The checkout's commit, and the lock that keeps it paired with the files on disk.

Self-deploy moves HEAD and the working tree under `checkout_lock(exclusive=True)`.
A reader under the shared lock sees HEAD and the files from one commit.
`STARTED_SHA` is read under that lock when `lib` is first imported, before any
other `lib` module's source is read, so it names the commit this process loads.
"""

from __future__ import annotations

import fcntl
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK_NAME = "orch-checkout.lock"

_SHA = re.compile(r"[0-9a-f]{40}")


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


@contextmanager
def checkout_lock(root: Path = ROOT, *, exclusive: bool = False) -> Iterator[None]:
    """Hold the checkout's deploy lock; a no-op outside a git checkout or when
    this account can neither open nor create the lock file."""
    handle = None
    try:
        dirs = _git_dirs(root)
        if dirs is not None:
            path = dirs[1] / LOCK_NAME
            try:
                handle = open(path, "a", encoding="utf-8")
            except OSError:
                handle = open(path, encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        handle = None
    if handle is None:
        yield
        return
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


def locked_sha(root: Path = ROOT) -> str | None:
    """HEAD read while no self-deploy is moving the checkout."""
    with checkout_lock(root):
        return checkout_sha(root)


STARTED_SHA = locked_sha()
