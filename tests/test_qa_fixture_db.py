from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib.qa_env import DEFAULT_STATE_REL, default_orch_db
from lib.qa_fixture_db import (
    MARKER_NAME,
    FixtureRefused,
    LaneHandle,
    aggregate,
    check,
    check_record,
    claim,
    compare,
    evidence,
    has_snapshot,
    open_readonly,
    open_readwrite,
    restore,
    rows,
    snapshot,
    snapshot_aggregate,
    tables,
    write_evidence,
)

USES = (
    "check",
    "has_snapshot",
    "snapshot_aggregate",
    "open_readonly",
    "open_readwrite",
    "tables",
    "rows",
    "aggregate",
    "snapshot",
    "restore",
)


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
    operations = {
        "has_snapshot": has_snapshot,
        "snapshot_aggregate": snapshot_aggregate,
        "tables": tables,
        "aggregate": aggregate,
        "snapshot": snapshot,
        "restore": restore,
    }
    if use in operations:
        operations[use](handle, env=env)
        return
    if use == "rows":
        rows(handle, "rows", env=env)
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
    if use == "restore":
        snapshot(new, env=env)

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

    snapshot(a, env=env)
    a_files = sorted(a.root.iterdir())
    snapshot(b, env=env)
    assert sorted(a.root.iterdir()) == a_files
    a0, b0 = aggregate(a, env=env), aggregate(b, env=env)
    _journey(a, env)
    assert aggregate(a, env=env) != a0
    assert aggregate(b, env=env) == b0
    restore(a, env=env)
    assert aggregate(a, env=env) == a0
    assert aggregate(b, env=env) == b0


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


def _seed_tables(handle: LaneHandle, env: dict[str, str]) -> None:
    with open_readwrite(handle, env=env) as conn:
        conn.executescript(
            """
            CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT, n INTEGER);
            CREATE TABLE notes (body TEXT);
            CREATE TABLE tags (name TEXT);
            INSERT INTO items (v, n) VALUES ('x', 1), ('y', 2), ('x', 3);
            INSERT INTO notes VALUES ('first');
            INSERT INTO tags VALUES ('t1');
            """
        )


def _journey(handle: LaneHandle, env: dict[str, str]) -> None:
    with open_readwrite(handle, env=env) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS rows (value TEXT)")
        conn.execute("INSERT INTO rows VALUES ('journey')")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'items'").fetchone():
            conn.execute("INSERT INTO items (v, n) VALUES ('z', 9)")
            conn.execute("UPDATE items SET n = n + 10 WHERE v = 'x'")
            conn.execute("DELETE FROM items WHERE v = 'y'")
        conn.commit()


def test_snapshot_restore_round_trip(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)
    baseline = aggregate(handle, env=env)
    seeded = rows(handle, "items", env=env)
    snapshot(handle, env=env)

    _journey(handle, env)
    assert aggregate(handle, env=env) != baseline

    restore(handle, env=env)
    assert aggregate(handle, env=env) == baseline
    assert rows(handle, "items", env=env) == seeded
    assert seeded == [{"id": 1, "v": "x", "n": 1}, {"id": 2, "v": "y", "n": 2}, {"id": 3, "v": "x", "n": 3}]


def test_scoped_reads_filter_and_reject_unknown_identifiers(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)

    assert tables(handle, env=env) == ["items", "notes", "tags"]
    assert rows(handle, "items", columns=["n"], where={"v": "x"}, env=env) == [{"n": 1}, {"n": 3}]
    assert rows(handle, "items", where={"v": "x' OR 1=1 --"}, env=env) == []
    for bad in (
        {"table": "missing"},
        {"table": "items; DROP TABLE items"},
        {"table": "sqlite_master"},
        {"table": "items", "columns": ["nope"]},
        {"table": "items", "columns": ['v" FROM notes --']},
        {"table": "items", "where": {"nope": 1}},
        {"table": "items", "where": {"1=1 OR v": 1}},
    ):
        with pytest.raises(FixtureRefused, match="unknown identifier"):
            rows(handle, env=env, **bad)
    assert len(rows(handle, "items", env=env)) == 3

    with open_readwrite(handle, env=env) as conn:
        conn.executemany("INSERT INTO tags VALUES (?)", [(f"t{i:03}",) for i in range(150)])
        conn.commit()
    assert len(rows(handle, "tags", limit=1000, env=env)) == 100
    assert rows(handle, "tags", limit=0, env=env) == [{"name": "t000"}]


def _has_fts5() -> bool:
    with closing(sqlite3.connect(":memory:")) as conn:
        try:
            conn.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
        except sqlite3.OperationalError as exc:
            if "no such module: fts5" in str(exc):
                return False
            raise
    return True


@pytest.mark.skipif(not _has_fts5(), reason="sqlite3 built without FTS5 support")
def test_scoped_reads_with_fts5(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)
    before = aggregate(handle, env=env)
    with open_readwrite(handle, env=env) as conn:
        conn.executescript(
            """
            CREATE VIRTUAL TABLE docs USING fts5(body);
            INSERT INTO docs VALUES ('first');
            """
        )
    snapshot(handle, env=env)
    data = handle.db.read_bytes()
    mtime = handle.db.stat().st_mtime_ns
    files = set(handle.root.iterdir())

    listed = tables(handle, env=env)
    assert "docs" not in listed
    assert {"items", "docs_content"} <= set(listed)
    for name in listed:
        rows(handle, name, env=env)
    assert rows(handle, "items", columns=["n"], where={"v": "x"}, limit=1, env=env) == [{"n": 1}]
    with pytest.raises(FixtureRefused, match="unsupported virtual table.*docs"):
        rows(handle, "docs", env=env)
    with pytest.raises(FixtureRefused, match="unknown identifier"):
        rows(handle, "missing", env=env)
    with open_readonly(handle, env=env) as conn, pytest.raises(sqlite3.DatabaseError, match="authoriz"):
        conn.execute("PRAGMA data_version")

    after = aggregate(handle, env=env)
    assert set(after) == set(listed)
    assert after["items"] == before["items"]
    assert after["items"].rows == 3
    assert handle.db.read_bytes() == data
    assert handle.db.stat().st_mtime_ns == mtime
    assert set(handle.root.iterdir()) == files

    record = evidence(handle, before, after)
    dest = tmp_path / "ev.json"
    write_evidence(handle, record, dest, env=env)
    assert json.loads(dest.read_text()) == record
    record["tables"]["docs"] = record["tables"]["items"]
    with pytest.raises(FixtureRefused, match="unapproved evidence"):
        write_evidence(handle, record, dest, env=env)

    _lane(tmp_path, env, run_id="run-2")
    with pytest.raises(FixtureRefused, match="stale run handle"):
        rows(handle, "docs", env=env)


def test_virtual_table_with_unavailable_module(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    with open_readwrite(handle, env=env) as conn:
        conn.executescript(
            """
            CREATE TABLE "CREATE VIRTUAL TABLE" (x);
            INSERT INTO "CREATE VIRTUAL TABLE" VALUES (1);
            PRAGMA writable_schema = ON;
            INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql)
            VALUES ('table', 'ghost', 'ghost', 0, 'CREATE VIRTUAL TABLE ghost USING missing_mod(x)');
            PRAGMA writable_schema = OFF;
            """
        )

    assert tables(handle, env=env) == ["CREATE VIRTUAL TABLE"]
    assert rows(handle, "CREATE VIRTUAL TABLE", env=env) == [{"x": 1}]
    assert set(aggregate(handle, env=env)) == {"CREATE VIRTUAL TABLE"}
    with pytest.raises(FixtureRefused, match="unsupported virtual table.*ghost"):
        rows(handle, "ghost", env=env)


def test_reads_cannot_write(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)
    before = (hashlib.sha256(handle.db.read_bytes()).hexdigest(), handle.db.stat().st_mtime_ns)

    tables(handle, env=env)
    rows(handle, "items", where={"v": "x'; DELETE FROM items; --"}, env=env)
    for hostile in ("items; DROP TABLE items", 'items" WHERE 0; DELETE FROM items; --'):
        with pytest.raises(FixtureRefused):
            rows(handle, hostile, env=env)
    aggregate(handle, env=env)

    assert (hashlib.sha256(handle.db.read_bytes()).hexdigest(), handle.db.stat().st_mtime_ns) == before
    assert sorted(p.name for p in handle.root.iterdir()) == sorted([MARKER_NAME, handle.db.name])


def test_compare_reports_only_changed_tables(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)
    before = aggregate(handle, env=env)

    with open_readwrite(handle, env=env) as conn:
        conn.execute("UPDATE notes SET body = 'edited'")
        conn.execute("CREATE TABLE extra (x INTEGER)")
        conn.commit()
    after = aggregate(handle, env=env)

    changed = compare(before, after)
    assert set(changed) == {"notes", "extra"}
    assert changed["notes"][0].rows == changed["notes"][1].rows == 1
    assert changed["extra"][0] is None
    assert changed["extra"][1].rows == 0


def test_write_journey_repeats_identically_after_reset(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)
    baseline = aggregate(handle, env=env)
    snapshot(handle, env=env)

    _journey(handle, env)
    first = aggregate(handle, env=env)
    first_items = rows(handle, "items", env=env)
    restore(handle, env=env)
    _journey(handle, env)
    second = aggregate(handle, env=env)

    assert first == second
    assert compare(baseline, first) == compare(baseline, second)
    assert set(compare(baseline, first)) == {"items", "rows"}
    assert rows(handle, "items", env=env) == first_items


def test_refused_restore_leaves_fresh_lane_db_absent(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)

    with pytest.raises(FixtureRefused, match="no baseline"):
        restore(handle, env=env)

    assert not handle.db.exists()
    assert list(handle.root.iterdir()) == [handle.root / MARKER_NAME]
    with pytest.raises(FixtureRefused, match="no database"):
        aggregate(handle, env=env)


def test_refused_restore_keeps_seeded_lane_unchanged(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)
    before = aggregate(handle, env=env)
    items = rows(handle, "items", env=env)
    contents = handle.db.read_bytes()

    with pytest.raises(FixtureRefused, match="no baseline"):
        restore(handle, env=env)

    assert handle.db.read_bytes() == contents
    assert aggregate(handle, env=env) == before
    assert rows(handle, "items", env=env) == items


def test_restore_refuses_stale_handle_and_foreign_baseline(tmp_path: Path, env: dict[str, str]) -> None:
    old = _lane(tmp_path, env)
    _seed_tables(old, env)
    snapshot(old, env=env)
    new = claim(old.root, "fixture.db", lane="lane-a", run_id="run-2", env=env)
    _journey(new, env)
    before = aggregate(new, env=env)
    record = evidence(old, before, before)

    with pytest.raises(FixtureRefused, match="stale run handle"):
        restore(old, env=env)
    with pytest.raises(FixtureRefused, match="stale run handle"):
        write_evidence(old, record, tmp_path / "ev.json", env=env)
    with pytest.raises(FixtureRefused, match="no baseline"):
        restore(new, env=env)
    assert aggregate(new, env=env) == before
    assert not (tmp_path / "ev.json").exists()


def test_evidence_has_only_approved_fields(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed_tables(handle, env)
    with open_readwrite(handle, env=env) as conn:
        conn.execute("INSERT INTO notes VALUES ('sekret-row-value')")
        conn.commit()
    before = aggregate(handle, env=env)
    _journey(handle, env)
    after = aggregate(handle, env=env)
    dest = tmp_path / "ev.json"

    write_evidence(handle, evidence(handle, before, after), dest, env=env)

    text = dest.read_text()
    stored = json.loads(text)
    assert set(stored) == {"lane", "run_id", "tables"}
    assert (stored["lane"], stored["run_id"]) == ("lane-a", "run-1")
    assert stored["tables"]["rows"] == {"before_rows": None, "after_rows": 1, "changed": True}
    assert stored["tables"]["notes"] == {"before_rows": 2, "after_rows": 2, "changed": False}
    for entry in stored["tables"].values():
        assert set(entry) == {"before_rows", "after_rows", "changed"}
    for leaked in ["sekret-row-value", str(handle.root), str(handle.db), *(s.digest for s in after.values())]:
        assert leaked not in text

    good = evidence(handle, before, after)
    bad_records = [
        {**good, "rows": []},
        {**good, "tables": {**good["tables"], "notes": {**good["tables"]["notes"], "values": ["x"]}}},
        {**good, "tables": {**good["tables"], "notes": {**good["tables"]["notes"], "after_rows": "2"}}},
        {**good, "tables": {**good["tables"], "notes": {**good["tables"]["notes"], "changed": 1}}},
        {**good, "tables": {**good["tables"], "notes": {"before_rows": 2, "after_rows": 2}}},
        {**good, "lane": "lane-b"},
        {**good, "run_id": "run-9"},
    ]
    for record in bad_records:
        target = tmp_path / "bad.json"
        with pytest.raises(FixtureRefused):
            write_evidence(handle, record, target, env=env)
        assert not target.exists()

    with pytest.raises(FixtureRefused, match="production target"):
        prod = {**env, "ORCH_STATE_DIR": str(tmp_path / "prod")}
        write_evidence(handle, good, tmp_path / "prod" / "ev.json", env=prod)


def test_compare_ignores_order_ties_between_distinct_values(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    with open_readwrite(handle, env=env) as conn:
        conn.execute("CREATE TABLE names (v TEXT COLLATE NOCASE, n)")
        conn.executemany("INSERT INTO names VALUES (?, ?)", [("A", 1), ("a", 1.0), ("b", 2), ("B", 2.0)])
        conn.commit()
    before = aggregate(handle, env=env)
    listed = rows(handle, "names", env=env)

    with open_readwrite(handle, env=env) as conn:
        conn.execute("CREATE INDEX by_value ON names(v DESC, n DESC)")
        conn.commit()

    assert compare(before, aggregate(handle, env=env)) == {}
    assert rows(handle, "names", env=env) == listed
    assert evidence(handle, before, aggregate(handle, env=env))["tables"]["names"]["changed"] is False


def test_evidence_refuses_table_names_that_are_not_lane_tables(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed(handle, env, "private row")
    snapshot(handle, env=env)
    stats = aggregate(handle, env=env)
    dest = tmp_path / "ev.json"

    for key in (str(handle.db), str(handle.root), "private row", "private_row", "fixture.db"):
        record = evidence(handle, stats, stats)
        record["tables"][key] = record["tables"].pop("rows")
        with pytest.raises(FixtureRefused, match="unapproved evidence"):
            write_evidence(handle, record, dest, env=env)
        assert not dest.exists()

    with open_readwrite(handle, env=env) as conn:
        conn.execute('CREATE TABLE "/mnt/fixture/lane.db" (x)')
        conn.commit()
    pathlike = aggregate(handle, env=env)
    with pytest.raises(FixtureRefused, match="unapproved evidence"):
        write_evidence(handle, evidence(handle, stats, pathlike), dest, env=env)
    assert not dest.exists()

    with open_readwrite(handle, env=env) as conn:
        conn.execute('DROP TABLE "/mnt/fixture/lane.db"')
        conn.execute("DROP TABLE rows")
        conn.execute("CREATE TABLE added (x)")
        conn.commit()
    write_evidence(handle, evidence(handle, stats, aggregate(handle, env=env)), dest, env=env)
    assert json.loads(dest.read_text())["tables"] == {
        "added": {"before_rows": None, "after_rows": 0, "changed": True},
        "rows": {"before_rows": 1, "after_rows": None, "changed": True},
    }


def test_evidence_cannot_overwrite_lane_state(tmp_path: Path, env: dict[str, str]) -> None:
    a = _lane(tmp_path, env, "lane-a")
    b = _lane(tmp_path, env, "lane-b")
    _seed(a, env, "from-a")
    _seed(b, env, "from-b")
    snapshot(a, env=env)
    snapshot(b, env=env)
    a0, b0 = aggregate(a, env=env), aggregate(b, env=env)
    files = {p: p.read_bytes() for h in (a, b) for p in h.root.iterdir()}
    record = evidence(a, a0, a0)

    outside = tmp_path / "out"
    outside.mkdir()
    (outside / "into-b").symlink_to(b.root)
    (outside / "b.db").symlink_to(b.db)
    targets = [
        a.db,
        b.db,
        *[p for p in files if p.name != MARKER_NAME],
        a.root / "ev.json",
        b.root / "ev.json",
        b.root / MARKER_NAME,
        outside / "into-b" / "ev.json",
        outside / "b.db",
        outside / MARKER_NAME,
        outside,
    ]
    for dest in targets:
        with pytest.raises(FixtureRefused):
            write_evidence(a, record, dest, env=env)

    assert {p: p.read_bytes() for h in (a, b) for p in h.root.iterdir()} == files
    assert not (outside / MARKER_NAME).exists()
    restore(a, env=env)
    assert (aggregate(a, env=env), aggregate(b, env=env)) == (a0, b0)

    write_evidence(a, record, outside / "ev.json", env=env)
    write_evidence(a, record, outside / "ev.json", env=env)
    assert json.loads((outside / "ev.json").read_text())["lane"] == "lane-a"


def test_check_record_validates_standalone_records() -> None:
    valid = {
        "lane": "lane-a",
        "run_id": "run-1",
        "tables": {"notes": {"before_rows": 0, "after_rows": None, "changed": True}},
    }
    check_record(valid)

    bad = [
        ["not", "a", "mapping"],
        {**valid, "extra": 1},
        {**valid, "lane": "../bad"},
        {**valid, "run_id": 123},
        {**valid, "tables": []},
        {**valid, "tables": {"bad table": {"before_rows": 0, "after_rows": 0, "changed": False}}},
        {**valid, "tables": {"notes": {"before_rows": -1, "after_rows": 0, "changed": False}}},
        {**valid, "tables": {"notes": {"before_rows": True, "after_rows": 0, "changed": False}}},
        {**valid, "tables": {"notes": {"before_rows": 0, "after_rows": 0, "changed": 1}}},
    ]
    for record in bad:
        with pytest.raises(FixtureRefused, match="unapproved evidence"):
            check_record(record)


def test_has_snapshot_reports_availability_and_refuses_tampering(tmp_path: Path, env: dict[str, str]) -> None:
    handle = _lane(tmp_path, env)
    _seed(handle, env, "a")
    before = aggregate(handle, env=env)
    before_files = sorted(p.name for p in handle.root.iterdir())

    assert has_snapshot(handle, env=env) is False
    assert snapshot_aggregate(handle, env=env) is None
    assert sorted(p.name for p in handle.root.iterdir()) == before_files

    snapshot(handle, env=env)
    snap = next(handle.root.glob(".fixture-baseline-*.db"))
    snap_bytes = snap.read_bytes()
    snap_mtime = snap.stat().st_mtime_ns
    with_snap_files = sorted(p.name for p in handle.root.iterdir())
    assert has_snapshot(handle, env=env) is True
    assert snapshot_aggregate(handle, env=env) == before
    assert sorted(p.name for p in handle.root.iterdir()) == with_snap_files
    assert snap.read_bytes() == snap_bytes
    assert snap.stat().st_mtime_ns == snap_mtime
    assert aggregate(handle, env=env) == before

    _seed(handle, env, "mutated")
    assert aggregate(handle, env=env) != before
    assert snapshot_aggregate(handle, env=env) == before

    raw = bytearray(snap.read_bytes())
    assert len(raw) >= 8192
    raw[4096:8192] = b"\xff" * 4096
    snap.write_bytes(bytes(raw))
    assert has_snapshot(handle, env=env) is False
    assert snapshot_aggregate(handle, env=env) is None

    snap.write_bytes(b"")
    assert has_snapshot(handle, env=env) is False
    assert snapshot_aggregate(handle, env=env) is None

    snap.write_bytes(b"not sqlite")
    assert has_snapshot(handle, env=env) is False
    assert snapshot_aggregate(handle, env=env) is None

    moved = tmp_path / "moved-baseline.db"
    snap.rename(moved)
    assert has_snapshot(handle, env=env) is False
    assert snapshot_aggregate(handle, env=env) is None

    snap.symlink_to(moved)
    with pytest.raises(FixtureRefused, match="no isolation"):
        has_snapshot(handle, env=env)
    with pytest.raises(FixtureRefused, match="no isolation"):
        snapshot_aggregate(handle, env=env)
    snap.unlink()

    os.link(moved, snap)
    with pytest.raises(FixtureRefused, match="no isolation"):
        has_snapshot(handle, env=env)
    with pytest.raises(FixtureRefused, match="no isolation"):
        snapshot_aggregate(handle, env=env)
    snap.unlink()

    snapshot(handle, env=env)
    reclaimed = claim(handle.root, "fixture.db", lane="lane-a", run_id="run-2", env=env)
    assert has_snapshot(reclaimed, env=env) is False
    assert snapshot_aggregate(reclaimed, env=env) is None

    empty_root = tmp_path / "lane-empty"
    empty_root.mkdir()
    sqlite3.connect(empty_root / "fixture.db").close()
    empty = claim(empty_root, "fixture.db", lane="lane-empty", run_id="run-1", env=env)
    snapshot(empty, env=env)
    assert snapshot_aggregate(empty, env=env) == {}
    assert has_snapshot(empty, env=env) is True
    next(empty.root.glob(".fixture-baseline-*.db")).write_bytes(b"")
    assert snapshot_aggregate(empty, env=env) is None
    assert has_snapshot(empty, env=env) is False
