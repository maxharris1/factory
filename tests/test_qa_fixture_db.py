from __future__ import annotations

import dataclasses
import os
import sqlite3
from pathlib import Path

import pytest

from lib.qa_env import DEFAULT_STATE_REL, default_orch_db
from lib.qa_fixture_db import (
    MARKER_NAME,
    FixtureRefused,
    LaneHandle,
    check,
    claim,
    open_readonly,
    open_readwrite,
)

USES = ("check", "open_readonly", "open_readwrite")


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return {"HOME": str(home)}


def _lane(tmp_path: Path, env: dict[str, str], name: str = "lane-a", run_id: str = "run-1") -> LaneHandle:
    root = tmp_path / name
    root.mkdir(exist_ok=True)
    return claim(root, "fixture.db", lane=name, run_id=run_id, env=env)


def _seed(handle: LaneHandle, env: dict[str, str], value: str) -> None:
    with open_readwrite(handle, env=env) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS rows (value TEXT)")
        conn.execute("INSERT INTO rows VALUES (?)", (value,))
        conn.commit()


def _rows(handle: LaneHandle, env: dict[str, str]) -> list[str]:
    with open_readonly(handle, env=env) as conn:
        return [row[0] for row in conn.execute("SELECT value FROM rows")]


def _use(use: str, handle: LaneHandle, env: dict[str, str]) -> None:
    if use == "check":
        check(handle, env=env)
        return
    opener = open_readonly if use == "open_readonly" else open_readwrite
    with opener(handle, env=env) as conn:
        conn.execute("SELECT 1").fetchall()


def _outside_file(tmp_path: Path) -> Path:
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"")
    return outside


def _symlinked_db(tmp_path: Path, root: Path) -> tuple[Path, str]:
    (root / "fixture.db").symlink_to(_outside_file(tmp_path))
    return root, "fixture.db"


def _symlinked_dir(tmp_path: Path, root: Path) -> tuple[Path, str]:
    (tmp_path / "outside").mkdir()
    (root / "sub").symlink_to(tmp_path / "outside")
    return root, "sub/fixture.db"


def _symlinked_root(tmp_path: Path, root: Path) -> tuple[Path, str]:
    link = tmp_path / "linked-root"
    link.symlink_to(root)
    return link, "fixture.db"


def _symlinked_marker(tmp_path: Path, root: Path) -> tuple[Path, str]:
    (tmp_path / "marker.json").write_text("{}")
    (root / MARKER_NAME).symlink_to(tmp_path / "marker.json")
    return root, "fixture.db"


def _escaping_sub(tmp_path: Path, root: Path) -> None:
    (tmp_path / "other" / "sub").mkdir(parents=True)
    (tmp_path / "other" / "fixture.db").write_bytes(b"")
    (root / "sub").symlink_to(tmp_path / "other" / "sub")


def _dotdot_through_symlink(tmp_path: Path, root: Path) -> tuple[Path, str]:
    _escaping_sub(tmp_path, root)
    return root, "sub/../fixture.db"


def _absolute_dotdot_through_symlink(tmp_path: Path, root: Path) -> tuple[Path, str]:
    _escaping_sub(tmp_path, root)
    return root.absolute(), str(root.absolute() / "sub" / ".." / "fixture.db")


def _root_dotdot_through_symlink(tmp_path: Path, root: Path) -> tuple[Path, str]:
    _escaping_sub(tmp_path, root)
    return root / "sub" / "..", "fixture.db"


def _hardlinked_db(tmp_path: Path, root: Path) -> tuple[Path, str]:
    os.link(_outside_file(tmp_path), root / "fixture.db")
    return root, "fixture.db"


CLAIM_REFUSALS = {
    "db outside root": lambda tmp_path, root: (root, str(_outside_file(tmp_path))),
    "dotdot traversal": lambda tmp_path, root: (root, "../escape.db"),
    "db is root": lambda tmp_path, root: (root, "."),
    "db is marker": lambda tmp_path, root: (root, MARKER_NAME),
    "nul byte": lambda tmp_path, root: (root, "fix\x00ture.db"),
    "db symlink escape": _symlinked_db,
    "dotdot through symlinked dir": _dotdot_through_symlink,
    "absolute dotdot through symlinked dir": _absolute_dotdot_through_symlink,
    "root dotdot through symlinked dir": _root_dotdot_through_symlink,
    "intermediate symlink escape": _symlinked_dir,
    "symlinked root": _symlinked_root,
    "nonexistent root": lambda tmp_path, root: (tmp_path / "missing", "fixture.db"),
    "symlinked marker": _symlinked_marker,
    "hardlinked db": _hardlinked_db,
}


@pytest.mark.parametrize("case", sorted(CLAIM_REFUSALS))
def test_claim_refuses_missing_isolation(case: str, tmp_path: Path, env: dict[str, str]) -> None:
    root = tmp_path / "lane-a"
    root.mkdir()
    lane_root, db = CLAIM_REFUSALS[case](tmp_path, root)

    with pytest.raises(FixtureRefused, match="no isolation"):
        claim(lane_root, db, lane="lane-a", run_id="run-1", env=env)


@pytest.mark.parametrize(("lane", "run_id"), [("../lane", "run-1"), ("lane-a", ""), ("lane-a", "a/b")])
def test_claim_refuses_invalid_identity(lane: str, run_id: str, tmp_path: Path, env: dict[str, str]) -> None:
    (tmp_path / "lane-a").mkdir()

    with pytest.raises(FixtureRefused, match="no isolation"):
        claim(tmp_path / "lane-a", "fixture.db", lane=lane, run_id=run_id, env=env)


def _swap_db_for_symlink(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    handle.db.rename(tmp_path / "moved.db")
    handle.db.symlink_to(tmp_path / "moved.db")
    return handle


def _hardlink_db(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    os.link(handle.db, tmp_path / "copy.db")
    return handle


def _symlink_wal(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    Path(f"{handle.db}-wal").symlink_to(_outside_file(tmp_path))
    return handle


def _swap_root_for_symlink(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    handle.root.rename(tmp_path / "moved-root")
    handle.root.symlink_to(tmp_path / "moved-root")
    return handle


def _forge_dotdot_db(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    _escaping_sub(tmp_path, handle.root)
    return dataclasses.replace(handle, db=handle.root / "sub" / ".." / handle.db.name)


def _nest_lane_below(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    (handle.root / "inner").mkdir()
    (handle.root / "inner" / MARKER_NAME).write_text("{}")
    return handle


def _nest_lane_above(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    (handle.root.parent / MARKER_NAME).write_text("{}")
    return handle


def _remove_marker(tmp_path: Path, handle: LaneHandle) -> LaneHandle:
    (handle.root / MARKER_NAME).unlink()
    return handle


USE_REFUSALS = {
    "missing lane marker": _remove_marker,
    "db swapped to symlink": _swap_db_for_symlink,
    "db hardlinked": _hardlink_db,
    "symlinked wal sidecar": _symlink_wal,
    "root swapped to symlink": _swap_root_for_symlink,
    "forged dotdot through symlinked dir": _forge_dotdot_db,
    "lane root nested above": _nest_lane_above,
    "forged db inside a nested lane root": lambda tmp_path, h: dataclasses.replace(
        _nest_lane_below(tmp_path, h), db=h.root / "inner" / "fixture.db"),
    "forged db outside root": lambda tmp_path, h: dataclasses.replace(h, db=_outside_file(tmp_path)),
    "forged invalid lane": lambda tmp_path, h: dataclasses.replace(h, lane=".."),
    "forged invalid run_id": lambda tmp_path, h: dataclasses.replace(h, run_id="a/b"),
}


@pytest.mark.parametrize("use", USES)
@pytest.mark.parametrize("case", sorted(USE_REFUSALS))
def test_use_refuses_missing_isolation(case: str, use: str, tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed(handle, env, "a")
    tampered = USE_REFUSALS[case](tmp_path, handle)

    with pytest.raises(FixtureRefused, match="no isolation"):
        _use(use, tampered, env)


def _home_state(tmp_path: Path, env: dict[str, str]) -> tuple[Path, str, dict[str, str]]:
    return Path(env["HOME"]) / DEFAULT_STATE_REL, "fixture.db", {}


def _default_orch_db(tmp_path: Path, env: dict[str, str]) -> tuple[Path, str, dict[str, str]]:
    db = Path(default_orch_db(env))
    return db.parent, db.name, {}


PRODUCTION_REFUSALS = {
    "ORCH_DB is the db": lambda tmp_path, env: (
        tmp_path / "lane-a", "fixture.db", {"ORCH_DB": str(tmp_path / "lane-a" / "fixture.db")}),
    "ORCH_DB inside root": lambda tmp_path, env: (
        tmp_path / "lane-a", "fixture.db", {"ORCH_DB": str(tmp_path / "lane-a" / "orch.db")}),
    "ORCH_DB with tilde": lambda tmp_path, env: (
        Path(env["HOME"]) / "lane-a", "fixture.db", {"ORCH_DB": "~/lane-a/fixture.db"}),
    "ORCH_STATE_DIR contains root": lambda tmp_path, env: (
        tmp_path / "state" / "lane-a", "fixture.db", {"ORCH_STATE_DIR": str(tmp_path / "state")}),
    "default_orch_db": _default_orch_db,
    "home state dir": _home_state,
    "root wraps home state dir": lambda tmp_path, env: (Path(env["HOME"]), "fixture.db", {}),
    "srv orch": lambda tmp_path, env: (Path("/srv/orch/lane-a"), "fixture.db", {}),
}


@pytest.mark.parametrize("case", sorted(PRODUCTION_REFUSALS))
def test_claim_refuses_production_target(case: str, tmp_path: Path, env: dict[str, str]) -> None:
    root, db, extra = PRODUCTION_REFUSALS[case](tmp_path, env)
    if not str(root).startswith("/srv/"):
        root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(FixtureRefused, match="production target"):
        claim(root, db, lane="lane-a", run_id="run-1", env={**env, **extra})


@pytest.mark.parametrize("use", USES)
@pytest.mark.parametrize("var", ["ORCH_DB", "ORCH_STATE_DIR"])
def test_use_refuses_production_target_set_after_claim(
    var: str, use: str, tmp_path: Path, env: dict[str, str]
) -> None:
    handle = _lane(tmp_path, env)
    _seed(handle, env, "a")
    target = handle.db if var == "ORCH_DB" else handle.root

    with pytest.raises(FixtureRefused, match="production target"):
        _use(use, handle, {**env, var: str(target)})


@pytest.mark.parametrize("use", USES)
@pytest.mark.parametrize("reclaim", [{"run_id": "run-2"}, {"lane": "lane-z"}, {"db": "other.db"}])
def test_stale_run_handle_refused(reclaim: dict[str, str], use: str, tmp_path: Path, env: dict[str, str]) -> None:
    old = _lane(tmp_path, env)
    _seed(old, env, "a")
    new = claim(
        old.root,
        reclaim.get("db", "fixture.db"),
        lane=reclaim.get("lane", "lane-a"),
        run_id=reclaim.get("run_id", "run-1"),
        env=env,
    )
    _seed(new, env, "b")

    with pytest.raises(FixtureRefused, match="stale run handle"):
        _use(use, old, env)
    _use(use, new, env)


def test_two_lanes_do_not_see_each_other(tmp_path: Path, env: dict[str, str]) -> None:
    a = _lane(tmp_path, env, "lane-a")
    b = _lane(tmp_path, env, "lane-b")
    _seed(a, env, "from-a")
    _seed(b, env, "from-b")

    assert _rows(a, env) == ["from-a"]
    assert _rows(b, env) == ["from-b"]

    for forged in (
        dataclasses.replace(b, db=a.db),
        dataclasses.replace(b, root=a.root, db=a.db),
        dataclasses.replace(b, root=a.root),
    ):
        for use in USES:
            with pytest.raises(FixtureRefused):
                _use(use, forged, env)

    for handle, other in ((a, b), (b, a)):
        for opener in (open_readonly, open_readwrite):
            with opener(handle, env=env) as conn, pytest.raises(sqlite3.DatabaseError, match="authoriz"):
                conn.execute("ATTACH DATABASE ? AS other", (str(other.db),))
        with open_readwrite(handle, env=env) as conn, pytest.raises(sqlite3.DatabaseError, match="authoriz"):
            conn.execute("VACUUM INTO ?", (str(other.db) + ".copy",))

    with open_readonly(a, env=env) as conn, pytest.raises(sqlite3.DatabaseError):
        conn.execute("INSERT INTO rows VALUES ('write')")
    assert _rows(a, env) == ["from-a"]


def _nested_roots(tmp_path: Path) -> tuple[Path, Path]:
    outer = tmp_path / "p"
    (outer / "b").mkdir(parents=True)
    return outer, outer / "b"


@pytest.mark.parametrize("outer_first", [True, False], ids=["outer-first", "inner-first"])
def test_two_lanes_do_not_see_each_other_across_nested_roots(
    outer_first: bool, tmp_path: Path, env: dict[str, str]
) -> None:
    outer, inner = _nested_roots(tmp_path)
    claims = [
        lambda: claim(outer, "b/fixture.db", lane="lane-a", run_id="run-a", env=env),
        lambda: claim(inner, "fixture.db", lane="lane-b", run_id="run-b", env=env),
    ]
    first, second = claims if outer_first else claims[::-1]
    handle = first()

    with pytest.raises(FixtureRefused, match="no isolation: .*lane root"):
        second()
    _seed(handle, env, "first")
    assert _rows(handle, env) == ["first"]


def test_claim_refuses_root_wrapping_another_lane(tmp_path: Path, env: dict[str, str]) -> None:
    outer, inner = _nested_roots(tmp_path)
    claim(inner, "fixture.db", lane="lane-b", run_id="run-b", env=env)

    with pytest.raises(FixtureRefused, match="no isolation: .*lane root"):
        claim(outer, "fixture.db", lane="lane-a", run_id="run-a", env=env)


def test_open_readonly_refuses_missing_database(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)

    with pytest.raises(FixtureRefused), open_readonly(handle, env=env):
        pass
    assert not handle.db.exists()
