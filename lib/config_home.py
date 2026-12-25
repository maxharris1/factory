"""Where a Factory's own settings live: outside the Git checkout.

The checkout's orch.yml and machines.yml are the same for everyone. Each
person's full settings are ~/.config/factory/orch.yml and machines.yml of the
account that owns the checkout, each with its optional overlay beside it
(lib/config_overlay.py). Every program takes its default paths from here, so
the poller, the waiters and a command typed by hand read the same files. In
order:

1. the path given on the command line (--orch, --machines);
2. $ORCH_CONFIG for orch.yml, $ORCH_MACHINES for machines.yml;
3. the file in the owner's folder, when it exists;
4. the checkout's own file: an install whose settings have not moved yet
   (lib/config_move.py), or a template, which every loader refuses.

A checkout may be shared by several accounts, so the folder is its owner's and
not the running account's: whoever can write the checkout already decides what
runs. ORCH_NO_LOCAL_OVERLAY=1 ignores everything local to this host, so step 3
too; the test suite sets it.

Moving a file writes its new path into the checkout's .git (`record`). An
account that may not look into the owner's folder, or runs with another HOME,
finds the path there and fails on it, rather than reading the checkout's old
file without a word. Name a readable copy for it in the variables of step 2.

The dashboard server runs sandboxed as another account and sees no home at
all, so the poller copies the files it reads beside orch.db (`publish`), and
the server reads those (`published`).

Standard library only: scripts run `python3 -m lib.config_home machines` before
anything else works. Run as a file it would import lib/types.py as `types`.
"""

from __future__ import annotations

import contextlib
import os
import pwd
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ORCH = "orch.yml"
MACHINES = "machines.yml"
NAMES = (ORCH, MACHINES)
PATH_ENV = {ORCH: "ORCH_CONFIG", MACHINES: "ORCH_MACHINES"}
DISABLE_ENV = "ORCH_NO_LOCAL_OVERLAY"
FOLDER = Path(".config") / "factory"
PUBLISHED = "settings"
RECORD = "factory-settings"


def local_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return (os.environ if environ is None else environ).get(DISABLE_ENV, "") in ("", "0")


def folder(root: Path = ROOT) -> Path:
    """~/.config/factory of the account that owns the checkout `root`.

    The running account's home is $HOME: an extra harness account gets a home
    of its own with this folder linked into it (lib/account_home.py)."""
    try:
        owner = os.stat(root).st_uid
        if owner != os.geteuid():
            return Path(pwd.getpwuid(owner).pw_dir) / FOLDER
    except (OSError, KeyError):
        pass
    return Path.home() / FOLDER


def own_file(name: str, root: Path = ROOT) -> Path:
    """The person's own `name`, whether or not it exists."""
    return folder(root) / name


def _record(name: str, root: Path) -> Path:
    """The note's place: the clone's .git, also for a worktree of it."""
    git = Path(root) / ".git"
    with contextlib.suppress(OSError, UnicodeDecodeError):
        if git.is_file():
            own = Path(root) / git.read_text(encoding="utf-8").removeprefix("gitdir:").strip()
            git = own / (own / "commondir").read_text(encoding="utf-8").strip()
    return git / f"{RECORD}-{name}"


def record(name: str, root: Path = ROOT) -> None:
    """Note in the checkout whose account the person's own `name` is of, and where it is."""
    note, own = _record(name, root), _own(name, root)
    if own is not None and note.parent.is_dir():
        write_file(note, f"{os.stat(root).st_uid} {own}\n".encode())


def _noted(name: str, root: Path) -> Path | None:
    """The path in the note, unless the checkout is another account's copy."""
    with contextlib.suppress(OSError, UnicodeDecodeError):
        uid, _, path = _record(name, root).read_text(encoding="utf-8").strip().partition(" ")
        if uid == str(os.stat(root).st_uid) and os.path.isabs(path):
            return Path(path)
    return None


def present(path: Path) -> bool:
    """`path` exists, or this account may not look."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _own(name: str, root: Path) -> Path | None:
    """The person's own `name` when it has one."""
    path = own_file(name, root)
    if os.path.lexists(path):
        return path
    noted = _noted(name, root)
    return noted if noted is not None and present(noted) else None


def moved(name: str, root: Path = ROOT) -> bool:
    """The person has a `name` of their own, so nothing reads the checkout's."""
    return _own(name, root) is not None


def resolve(name: str, explicit: Path | None = None, *, root: Path = ROOT) -> Path:
    """The file a program reads as `name` (ORCH or MACHINES)."""
    if explicit is not None:
        return Path(explicit)
    named = os.environ.get(PATH_ENV[name])
    if named:
        return Path(named)
    own = _own(name, root) if local_enabled() else None
    return own if own is not None else Path(root) / name


def orch_yml(explicit: Path | None = None, *, root: Path = ROOT) -> Path:
    return resolve(ORCH, explicit, root=root)


def machines_yml(explicit: Path | None = None, *, root: Path = ROOT) -> Path:
    return resolve(MACHINES, explicit, root=root)


def where(name: str, *, root: Path = ROOT) -> str:
    """Why `resolve` picks its file, in words."""
    if os.environ.get(PATH_ENV[name]):
        return f"named by {PATH_ENV[name]}"
    if not local_enabled():
        return f"this checkout's; {DISABLE_ENV} is set"
    own = _own(name, root)
    if own is not None:
        return ("your own settings" if os.access(own, os.R_OK) and os.stat(root).st_uid == os.geteuid() else
                "the settings of the checkout's owner" if os.access(own, os.R_OK) else
                f"the owner's, which this account may not read; name a copy in {PATH_ENV[name]}")
    home = folder(root)
    parent = next((path for path in (home, *home.parents) if os.path.lexists(path)), home)
    if not os.access(parent, os.X_OK):
        return f"this checkout's; this account may not look into {home}"
    noted = _noted(name, root)
    if noted is not None:
        return f"this checkout's; your own, {noted}, is gone"
    return "this checkout's; your settings have not moved out of it yet"


def overlay_of(path: Path) -> Path:
    """orch.yml -> orch.local.yml, in the same directory."""
    return path.with_name(f"{path.stem}.local.yml")


def write_file(path: Path, body: bytes, mode: int = 0o644) -> None:
    """Replace `path` whole: a reader sees the old bytes or the new ones."""
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(body)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
        raise


def publish(db: Path, orch: Path, machines: Path) -> None:
    """Poller only: copy the settings files it reads into settings/ beside
    orch.db, each overlay included, writing only what changed. Whoever may
    read orch.db may read them, and nobody else, whatever the originals allow."""
    target, beside = Path(db).parent / PUBLISHED, Path(db).parent.stat()
    if target.is_symlink():
        target.unlink()
    target.mkdir(mode=0o700, exist_ok=True)
    _share(target, stat.S_IMODE(beside.st_mode) & 0o2755, beside.st_gid)
    data = Path(db).stat()
    for name, base in ((ORCH, orch), (MACHINES, machines)):
        pairs = [(overlay_of(Path(base)), overlay_of(target / name)), (Path(base), target / name)]
        for source, copy in pairs:
            body = _read(source)
            if body is None or (source != Path(base) and not local_enabled()):
                copy.unlink(missing_ok=True)
                continue
            if _read(copy) != body:
                write_file(copy, body, 0o600)
            _share(copy, stat.S_IMODE(data.st_mode) & 0o644, data.st_gid)


def _share(path: Path, mode: int, gid: int) -> None:
    """Give `path` this group and mode; a group this account is not in is left out."""
    found = path.stat()
    if found.st_gid != gid:
        try:
            os.chown(path, -1, gid)
        except PermissionError:
            mode &= ~0o2070
    if stat.S_IMODE(path.stat().st_mode) != mode:
        path.chmod(mode)


def published(name: str, db: Path, *, root: Path = ROOT) -> Path:
    """The file the dashboard server reads as `name`: `resolve`'s, unless it
    sees only the checkout's, or may not read the person's, and the poller has
    published the one it reads."""
    found = resolve(name, root=root)
    copy = Path(db).parent / PUBLISHED / name
    if os.environ.get(PATH_ENV[name]) or not local_enabled():
        return found
    unseen = found == Path(root) / name or not os.access(found, os.R_OK)
    return copy if unseen and os.access(copy, os.R_OK) else found


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


if __name__ == "__main__":
    import sys

    print(resolve(f"{sys.argv[1]}.yml"))
