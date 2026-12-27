"""`orch config`: where this install's settings are, and moving them out of the checkout.

`move` copies orch.yml and machines.yml, each with its overlay, byte for byte
from the checkout to the owner's ~/.config/factory (lib/config_home.py). From
the next start every program reads the copies. deploy/install.sh runs it, so
an update moves an install by itself. For each file:

* the person's own file exists: nothing to do;
* the checkout's file holds real settings: those are copied, local edits too;
* the checkout's file is already the neutral template, because this update
  replaced it: the settings are taken from the last commit this checkout was
  on that still had them (its reflog), so they are never lost. A fresh clone
  has no such commit and nothing is moved: `init` writes a starter there.

The effective settings before and after must have the same digest, or nothing
is put in place. The overlay is placed first and the base last, and a base is
what makes a file count, so an interrupted move changes nothing and can be
repeated. An existing file is never overwritten. The checkout's own files are
left as they are; lib/self_deploy.py takes upstream's version of them later.

`move` also hands the dashboard's entry in orch.db to the new path
(live_settings.renamed). Otherwise the row would hold on to the old file for
good and could keep a computer closed. machines.yml is read and placed under
orch.db's write lock, which Mission Control holds while it edits that file.

A running poller or waiter sees that its file has moved, and exits for its
service to start it again. An account that runs this checkout's programs but
could not read the new folder stops the move.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterator
from pathlib import Path

import yaml

from lib import config_home, live_settings
from lib.config_home import MACHINES, NAMES, ORCH, ROOT, overlay_of
from lib.config_overlay import TEMPLATE_KEY, digest
from lib.load import load_yaml

LOCK = ".settings.lock"
# Longer than any holder waits for orch.db (30 s).
LOCK_SECONDS = 60
REFLOG_DEPTH = 200
GIT_TIMEOUT = 30
STARTER = {ORCH: "config/orch.starter.yml", MACHINES: "config/machines.starter.yml"}


class MoveError(ValueError):
    """The settings stay where they are, for the reason given."""


@contextlib.contextmanager
def settings_lock(folder: Path, seconds: float | None = None) -> Iterator[None]:
    """Held by every program that writes orch.yml, machines.yml or an overlay,
    in the settings folder or still in the checkout; TimeoutError after `seconds` (LOCK_SECONDS).

    Locks are taken in this order, each only by a holder of none after it:
    self-deploy.lock, this one, the checkout's deploy_lock (lib/checkout_sha.py),
    orch.db's BEGIN IMMEDIATE. Taking this one twice in one process waits for
    itself, so nothing that takes it (deploy/install.sh does), and no service
    restart, runs under it."""
    folder.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + (LOCK_SECONDS if seconds is None else seconds)
    with (folder / LOCK).open("a") as handle:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{folder / LOCK} is held by another settings change") from None
            time.sleep(0.05)
        yield


def is_template(body: bytes) -> bool:
    try:
        data = load_yaml(body.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return False
    return isinstance(data, dict) and data.get(TEMPLATE_KEY) is True


def _git(root: Path, *args: str) -> bytes | None:
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    try:
        done = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL,
                              capture_output=True, env=env, timeout=GIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def _before_template(root: Path, name: str) -> bytes | None:
    """`name` at the last commit this checkout was on that held settings."""
    log = _git(root, "log", "--walk-reflogs", "--format=%H", f"--max-count={REFLOG_DEPTH}", "HEAD", "--")
    seen = set()
    for sha in (log or b"").decode("ascii", "replace").split():
        if sha in seen:
            continue
        seen.add(sha)
        body = _git(root, "show", f"{sha}:{name}")
        if body is not None and not is_template(body):
            return body
    return None


def _source(root: Path, name: str) -> bytes | None:
    try:
        body = (root / name).read_bytes()
    except FileNotFoundError:
        return _before_template(root, name)
    return _before_template(root, name) if is_template(body) else body


def _mode(path: Path) -> int:
    """The permissions a copy of `path` gets: its own."""
    try:
        return stat.S_IMODE(path.stat().st_mode) & 0o777
    except FileNotFoundError:
        return 0o644


def move_file(name: str, root: Path = ROOT, *, before_place: Callable[[], None] = lambda: None) -> str | None:
    """Move one file; what was done in words, or None when there is nothing
    to move. `before_place` runs once all else is ready. The caller holds `settings_lock`."""
    target = config_home.own_file(name, root)
    if config_home.moved(name, root):
        return None
    body = _source(root, name)
    if body is None:
        return None
    local = overlay_of(root / name)
    with tempfile.TemporaryDirectory(prefix=".move-", dir=target.parent) as scratch:
        staged = Path(scratch) / name
        old = Path(scratch) / "old" / name
        old.parent.mkdir()
        old.write_bytes(body)
        config_home.write_file(staged, body, _mode(root / name))
        extra = local.read_bytes() if local.is_file() else None
        if extra is not None:
            overlay_of(old).write_bytes(extra)
            config_home.write_file(overlay_of(staged), extra, _mode(local))
        if overlay_of(target).exists() and overlay_of(target).read_bytes() != extra:
            raise MoveError(f"{overlay_of(target)} is already there and differs from "
                            f"{'the checkout, which has none' if extra is None else local}; "
                            "remove one of them, then run orch config move")
        wanted = digest(old)
        if wanted is None:
            raise MoveError(f"{root / name} does not read as settings; mend it, then run orch config move")
        if digest(staged) != wanted:
            raise MoveError(f"the copy of {root / name} would not mean the same; nothing was moved")
        if _source(root, name) != body or (local.read_bytes() if local.is_file() else None) != extra:
            raise MoveError(f"{root / name} was edited meanwhile; run orch config move again")
        before_place()
        if extra is not None and not overlay_of(target).exists():
            os.link(overlay_of(staged), overlay_of(target))
        os.link(staged, target)
    return f"{root / name}{'' if extra is None else ' and its overlay'} -> {target}"


@contextlib.contextmanager
def _orch_db(db: Path | None) -> Iterator[sqlite3.Connection | None]:
    """orch.db's write lock; what is written under it stands only if the body ends well."""
    if db is None or not db.is_file():
        yield None
        return
    with contextlib.closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.execute("COMMIT")


def _owner_only(root: Path) -> None:
    """Refuse to write into the settings folder as another account."""
    owner = os.stat(root).st_uid
    if owner != os.geteuid():
        raise MoveError(f"the settings are those of the account that owns {root} (uid {owner}); run this as that account")


def _may_enter(path: Path, uid: int, groups: Collection[int]) -> bool:
    found = path.stat()
    bit = stat.S_IXUSR if found.st_uid == uid else stat.S_IXGRP if found.st_gid in groups else stat.S_IXOTH
    return bool(found.st_mode & bit)


def _shut_out(root: Path, proc: Path = Path("/proc")) -> list[int]:
    """Other accounts seen running this checkout's programs whose user and
    groups may not enter the settings folder. One this misses (no /proc, a
    relative path) fails on the noted path instead."""
    folder = config_home.folder(root)
    folder.mkdir(parents=True, exist_ok=True)
    way = (folder, *folder.resolve().parents)
    programs = tuple(os.fsencode(root / part) + b"/" for part in ("bin", "deploy"))
    found = set()
    for entry in proc.glob("[0-9]*"):
        with contextlib.suppress(OSError, ValueError, KeyError):
            uid = entry.stat().st_uid
            if uid in (0, os.geteuid()) or not any(
                    arg.startswith(programs) for arg in (entry / "cmdline").read_bytes().split(b"\0")[:3]):
                continue
            status = dict(line.split(":", 1) for line in (entry / "status").read_text().splitlines() if ":" in line)
            groups = {int(gid) for gid in (status["Gid"] + " " + status["Groups"]).split()}
            if not all(_may_enter(path, uid, groups) for path in way):
                found.add(uid)
    return sorted(found)


def move(root: Path = ROOT, *, db: Path | None = None, skip: Collection[str] = ()) -> list[str]:
    """Move the files not in `skip`; what was done. MoveError, OSError or
    sqlite3.Error leaves the file it was at where it was."""
    _owner_only(root)
    due = [name for name in NAMES if name not in skip]
    if any(not config_home.moved(name, root) for name in due) and (others := _shut_out(root)):
        raise MoveError(f"uid {', '.join(map(str, others))} runs programs of {root} and may not look into "
                        f"{config_home.folder(root)}; let it, or name readable copies in its ORCH_CONFIG "
                        "and ORCH_MACHINES and stop its programs, then run orch config move")
    done = []
    with settings_lock(config_home.folder(root)):
        for name in due:
            with _orch_db(db if name == MACHINES else None) as connection:
                def hand_over(held: sqlite3.Connection | None = connection, name: str = name) -> None:
                    if held is not None:
                        live_settings.renamed(held, root / name, config_home.own_file(name, root))

                already = config_home.moved(name, root)
                if already:
                    hand_over()
                said = move_file(name, root, before_place=hand_over)
            if config_home.moved(name, root):
                config_home.record(name, root)
            if said is not None:
                done.append(said)
    return done


def init(root: Path = ROOT, *, skip: Collection[str] = ()) -> list[Path]:
    """Write a starter for each of the person's files, not in `skip`, that does not exist."""
    _owner_only(root)
    written = []
    with settings_lock(config_home.folder(root)):
        for name in NAMES:
            target = config_home.own_file(name, root)
            if name in skip or config_home.moved(name, root):
                continue
            config_home.write_file(target, (root / STARTER[name]).read_bytes())
            config_home.record(name, root)
            written.append(target)
    return written


def unmoved(root: Path = ROOT) -> list[str]:
    """The names still read from the checkout."""
    return [name for name in NAMES if config_home.resolve(name, root=root) == root / name]


def database(root: Path = ROOT) -> Path | None:
    """The poller's orch.db: $ORCH_DB, else the one its service names, else the default."""
    named = os.environ.get("ORCH_DB")
    runner = root / "deploy" / "run-poller.sh"
    if not named and runner.is_file():
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            said = subprocess.run([str(runner), "--print-db"], stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, timeout=GIT_TIMEOUT, check=False)
            named = said.stdout.strip() if said.returncode == 0 else None
    path = Path(named) if named else Path.home() / ".local/state/factory/orch.db"
    return path if path.is_file() else None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="orch config")
    commands = parser.add_subparsers(dest="command", required=True)
    path = commands.add_parser("path", help="print the file every program reads")
    path.add_argument("name", choices=("orch", "machines"))
    commands.add_parser("where", help="print both files and why each is the one")
    commands.add_parser("init", help="write starter settings for a new install")
    mover = commands.add_parser("move", help="move this install's settings out of the checkout")
    mover.add_argument("--db", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    # A file a variable names is that variable's business.
    named = [name for name in NAMES if os.environ.get(config_home.PATH_ENV[name])]
    try:
        if args.command == "path":
            print(config_home.resolve(f"{args.name}.yml"))
        elif args.command == "where":
            for name in NAMES:
                print(f"{name}: {config_home.resolve(name)} ({config_home.where(name)})")
        elif args.command == "init":
            written = init(skip=named)
            for target in written:
                print(f"wrote {target}")
            print("Replace every REPLACE_WITH_ value, then run: orch check-config"
                  if written else "nothing to write: your settings are already there")
        else:
            done = move(db=args.db or database(), skip=named)
            for line in done:
                print(f"moved {line}")
            print("The poller and the waiters restart by themselves to read them." if done else "nothing to move")
    except (MoveError, OSError, sqlite3.Error) as exc:
        print(f"orch config {args.command}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    return 0
