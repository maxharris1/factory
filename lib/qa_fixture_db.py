"""A QA lane's disposable SQLite database, reachable only through a claimed handle."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from lib.qa_env import DEFAULT_STATE_REL, default_orch_db
from lib.qa_storage import check_id

MARKER_NAME = ".fixture-lane.json"
_MARKER_CAP = 4096
_SIDECARS = ("-wal", "-shm", "-journal")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION})
# VACUUM INTO also reports SQLITE_ATTACH, so this denies it too.
_LINK_ACTIONS = frozenset({sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH})


class FixtureRefused(Exception):
    pass


@dataclass(frozen=True)
class LaneHandle:
    lane: str
    run_id: str
    root: Path
    db: Path


def claim(
    root: Path | str,
    db: Path | str,
    *,
    lane: str,
    run_id: str,
    env: Mapping[str, str] | None = None,
) -> LaneHandle:
    """Mark `root` as owned by this lane and run, and return the handle for
    `db` under it. A later claim of the same root makes this handle stale."""
    env = os.environ if env is None else env
    _check_ids(lane, run_id)
    _no_dotdot(root, db)
    root_path = Path(os.path.abspath(root))
    db_path = Path(os.path.abspath(root_path / db))
    _check_not_production((root_path, db_path), env)
    parts = _db_parts(root_path, db_path)
    root_fd = _open_root(root_path)
    try:
        _db_exists(root_fd, parts)
        _plain_file(root_fd, MARKER_NAME, "lane marker")
    finally:
        os.close(root_fd)
    real_root = Path(os.path.realpath(root_path))
    _no_enclosing_lane(real_root)
    _no_nested_lane(real_root)
    _write_marker(real_root, _marker(lane, run_id, parts))
    return LaneHandle(lane, run_id, real_root, real_root.joinpath(*parts))


def check(handle: LaneHandle, *, env: Mapping[str, str] | None = None) -> Path:
    _verify(handle, os.environ if env is None else env)
    return handle.db


@contextmanager
def open_readonly(handle: LaneHandle, *, env: Mapping[str, str] | None = None) -> Iterator[sqlite3.Connection]:
    if not _verify(handle, os.environ if env is None else env):
        raise FixtureRefused(f"no database: {handle.db} does not exist")
    conn = sqlite3.connect(handle.db.as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.set_authorizer(_read_only)
        yield conn
    finally:
        conn.close()


@contextmanager
def open_readwrite(handle: LaneHandle, *, env: Mapping[str, str] | None = None) -> Iterator[sqlite3.Connection]:
    _verify(handle, os.environ if env is None else env)
    conn = sqlite3.connect(handle.db.as_uri() + "?mode=rwc", uri=True)
    try:
        conn.set_authorizer(_no_attach)
        yield conn
    finally:
        conn.close()


def _read_only(action: int, *_: object) -> int:
    return sqlite3.SQLITE_OK if action in _READ_ACTIONS else sqlite3.SQLITE_DENY


def _no_attach(action: int, *_: object) -> int:
    return sqlite3.SQLITE_DENY if action in _LINK_ACTIONS else sqlite3.SQLITE_OK


def _verify(handle: LaneHandle, env: Mapping[str, str]) -> bool:
    """Whether the handle's database exists; refuses before answering."""
    _check_ids(handle.lane, handle.run_id)
    _no_dotdot(handle.root, handle.db)
    _check_not_production((handle.root, handle.db), env)
    parts = _db_parts(handle.root, handle.db)
    root_fd = _open_root(handle.root)
    try:
        exists = _db_exists(root_fd, parts)
        marker = _read_marker(root_fd)
    finally:
        os.close(root_fd)
    _no_enclosing_lane(handle.root)
    if marker != _marker(handle.lane, handle.run_id, parts):
        raise FixtureRefused(
            f"stale run handle: {handle.root} is no longer claimed for lane {handle.lane} run {handle.run_id}"
        )
    return exists


def _check_ids(lane: str, run_id: str) -> None:
    try:
        check_id(lane, "lane")
        check_id(run_id, "run_id")
    except ValueError as exc:
        raise FixtureRefused(f"no isolation: {exc}") from None


def _home(env: Mapping[str, str]) -> Path:
    return Path(env["HOME"]) if env.get("HOME") else Path.home()


def _expand(raw: str, env: Mapping[str, str]) -> Path:
    if raw == "~" or raw.startswith("~/"):
        return _home(env) / raw[2:]
    return Path(raw)


def _production_paths(env: Mapping[str, str]) -> set[Path]:
    raw = [
        env.get("ORCH_DB"),
        env.get("ORCH_STATE_DIR"),
        default_orch_db(env),
        _home(env) / DEFAULT_STATE_REL,
        Path.home() / DEFAULT_STATE_REL,
        "/srv/orch",
    ]
    paths = set()
    for item in raw:
        if item:
            path = _expand(os.fspath(item), env)
            paths |= {Path(os.path.abspath(path)), Path(os.path.realpath(path))}
    return paths


def _check_not_production(paths: tuple[Path, ...], env: Mapping[str, str]) -> None:
    targets = _production_paths(env)
    for path in paths:
        if "\x00" in os.fspath(path):
            raise FixtureRefused("no isolation: path holds a NUL byte")
        for candidate in {Path(os.path.abspath(path)), Path(os.path.realpath(path))}:
            for target in targets:
                if candidate.is_relative_to(target) or target.is_relative_to(candidate):
                    raise FixtureRefused(f"production target: {path} overlaps {target}")


def _no_dotdot(*paths: Path | str) -> None:
    """Refuse `..` before anything collapses it: `sub/..` names the parent of
    wherever `sub` points, which is outside the root when `sub` is a link."""
    for path in paths:
        if ".." in Path(path).parts:
            raise FixtureRefused(f"no isolation: {path} holds a '..' component")


def _no_enclosing_lane(root: Path) -> None:
    for parent in root.parents:
        if _entry_exists(parent / MARKER_NAME):
            raise FixtureRefused(f"no isolation: lane root {root} is inside lane root {parent}")


def _no_nested_lane(root: Path) -> None:
    def refuse(_: OSError) -> None:
        raise FixtureRefused(f"no isolation: cannot scan lane root {root} for nested lane roots")

    for dirpath, dirnames, filenames in os.walk(root, onerror=refuse):
        if dirpath != os.fspath(root) and MARKER_NAME in dirnames + filenames:
            raise FixtureRefused(f"no isolation: lane root {root} holds another lane root {dirpath}")


def _entry_exists(path: Path | str, dir_fd: int | None = None) -> bool:
    try:
        os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        raise FixtureRefused(f"no isolation: cannot inspect {path}") from None
    return True


def _db_parts(root: Path, db: Path) -> tuple[str, ...]:
    parts = Path(os.path.relpath(os.path.abspath(db), os.path.abspath(root))).parts
    if not parts or parts[0] == ".." or parts == (MARKER_NAME,):
        raise FixtureRefused(f"no isolation: {db} is not strictly inside lane root {root}")
    return parts


def _open_root(root: Path) -> int:
    try:
        return os.open(root, _DIR_FLAGS)
    except OSError:
        raise FixtureRefused(f"no isolation: lane root {root} is missing, a symlink or not a directory") from None


def _db_exists(root_fd: int, parts: tuple[str, ...]) -> bool:
    dir_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError:
                raise FixtureRefused(f"no isolation: {part} under the lane root is missing or a symlink") from None
            os.close(dir_fd)
            dir_fd = next_fd
            if _entry_exists(MARKER_NAME, dir_fd):
                raise FixtureRefused(f"no isolation: {part} under the lane root is another lane root")
        name = parts[-1]
        for sidecar in _SIDECARS:
            _plain_file(dir_fd, name + sidecar, "database sidecar")
        return _plain_file(dir_fd, name, "database")
    finally:
        os.close(dir_fd)


def _plain_file(dir_fd: int, name: str, what: str) -> bool:
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        raise FixtureRefused(f"no isolation: cannot inspect {what} {name}") from None
    if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise FixtureRefused(f"no isolation: {what} {name} is not a singly linked regular file")
    return True


def _marker(lane: str, run_id: str, parts: tuple[str, ...]) -> dict[str, str]:
    return {"lane": lane, "run_id": run_id, "db": "/".join(parts)}


def _write_marker(root: Path, marker: dict[str, str]) -> None:
    fd, tmp = tempfile.mkstemp(dir=root, prefix=MARKER_NAME + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(marker, handle)
        os.replace(tmp, root / MARKER_NAME)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_marker(root_fd: int) -> object:
    try:
        fd = os.open(MARKER_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
    except FileNotFoundError:
        raise FixtureRefused("no isolation: missing lane marker") from None
    except OSError:
        raise FixtureRefused("no isolation: invalid lane marker") from None
    with open(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            raise FixtureRefused("no isolation: invalid lane marker")
        data = handle.read(_MARKER_CAP + 1)
    try:
        if len(data) > _MARKER_CAP:
            raise ValueError
        return json.loads(data)
    except (ValueError, RecursionError):
        raise FixtureRefused("no isolation: invalid lane marker") from None
