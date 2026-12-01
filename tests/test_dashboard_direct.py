from __future__ import annotations

import gc
import hashlib
import json
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import dashboard, dashboard_cli, dashboard_direct, health
from lib.dashboard import SNAPSHOT_FILES
from lib.dashboard_direct import TTL_SECONDS, DirectSnapshot, SnapshotUnavailable, last_cycle_end
from tests.test_dashboard import NOW, add_job, seeded
from tests.test_dashboard_evals_view import GOOD, write_week

WRITES = {
    sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TEMP_INDEX,
    sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
    sqlite3.SQLITE_CREATE_TEMP_VIEW, sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_INDEX, sqlite3.SQLITE_DROP_TEMP_TABLE, sqlite3.SQLITE_DROP_TEMP_TRIGGER,
    sqlite3.SQLITE_DROP_TEMP_VIEW, sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_DROP_VTABLE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_REINDEX,
    sqlite3.SQLITE_ANALYZE, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
}

READ_PRAGMAS = {"query_only", "table_info"}


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def state(tmp_path: Path) -> SimpleNamespace:
    """A seeded orch.db, poller.log and evals dir, every writer closed."""
    root = tmp_path / "state"
    root.mkdir()
    db, log = seeded(root)
    evals = root / "evals"
    evals.mkdir()
    write_week(evals, GOOD)
    gc.collect()
    return SimpleNamespace(root=root, db=db, log=log, evals=evals)


def direct(where: SimpleNamespace, **kwargs) -> DirectSnapshot:
    return DirectSnapshot(where.db, log=where.log, evals_dir=where.evals, wall=lambda: NOW, **kwargs)


def queued(source: DirectSnapshot) -> int:
    return json.loads(source.read("status.json"))["queue"]["totals"]["queued"]


@pytest.fixture
def fixed_uptime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "read_uptime", lambda: None)


def test_direct_bodies_equal_orch_dashboard_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed_uptime: None
) -> None:
    where = state(tmp_path)
    out = tmp_path / "site"
    monkeypatch.setattr(dashboard_cli, "time", SimpleNamespace(time=lambda: NOW))
    assert dashboard_cli.main([
        "snapshot", "--db", str(where.db), "--log", str(where.log), "--out", str(out),
        "--evals-dir", str(where.evals),
    ]) == 0
    assert sorted(path.name for path in out.iterdir()) == sorted(SNAPSHOT_FILES)
    source = direct(where)
    for name in SNAPSHOT_FILES:
        assert source.read(name) == (out / name).read_bytes(), name
    assert json.loads(source.read("evals.json"))["weeks"]
    assert source.read("poller.log") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_build_reads_a_wal_db_in_a_read_only_dir_while_a_writer_commits(
    tmp_path: Path,
) -> None:
    where = state(tmp_path)
    clock = Clock()
    writer = sqlite3.connect(where.db)
    try:
        add_job(writer, "q-before-lock", created_at=NOW - 60)
        writer.commit()
        assert Path(f"{where.db}-wal").exists()
        files = [path for path in where.root.rglob("*") if path.is_file()]
        for path in files:
            path.chmod(0o444)
        where.evals.chmod(0o555)
        where.root.chmod(0o555)
        try:
            source = direct(where, clock=clock)
            assert queued(source) == 3
            add_job(writer, "q-while-serving", created_at=NOW - 30)
            writer.commit()
            assert queued(source) == 3
            clock.now += TTL_SECONDS
            assert queued(source) == 4
        finally:
            where.root.chmod(0o755)
            where.evals.chmod(0o755)
            for path in files:
                path.chmod(0o644)
    finally:
        writer.close()


def test_builds_are_cached_for_the_ttl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    where = state(tmp_path)
    builds: list[float] = []
    real = dashboard_direct.collect

    def counting(*args, **kwargs):
        builds.append(clock.now)
        return real(*args, **kwargs)

    monkeypatch.setattr(dashboard_direct, "collect", counting)
    clock = Clock()
    source = direct(where, clock=clock)
    assert TTL_SECONDS == 3
    first = source.read("status.json")
    source.read("index.html")
    clock.now += 2.9
    assert source.read("status.json") is first
    source.read("tickets.json")
    assert builds == [100.0]
    clock.now += 0.1
    source.read("status.json")
    assert builds == [100.0, 103.0]


class HandoffLock:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._owner: int | None = None
        self._queue: deque[int] = deque()

    @property
    def blocked(self) -> int:
        with self._cond:
            return len(self._queue)

    def __enter__(self) -> HandoffLock:
        me = threading.get_ident()
        with self._cond:
            if self._owner is None:
                self._owner = me
            else:
                self._queue.append(me)
                self._cond.wait_for(lambda: self._owner == me)
        return self

    def __exit__(self, *exc: object) -> None:
        with self._cond:
            self._owner = self._queue.popleft() if self._queue else None
            self._cond.notify_all()


def until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline, "schedule did not settle"
        time.sleep(0.001)


def test_concurrent_reads_past_the_ttl_build_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    builds: list[int] = []
    renders: list[int] = []
    gate = threading.Event()
    real_collect = dashboard_direct.collect
    real_render = dashboard_direct.snapshot_text

    def counting(*args, **kwargs):
        builds.append(1)
        return real_collect(*args, **kwargs)

    def held(*args, **kwargs):
        renders.append(1)
        if len(renders) == 1:
            assert gate.wait(10)
        return real_render(*args, **kwargs)

    monkeypatch.setattr(dashboard_direct, "collect", counting)
    monkeypatch.setattr(dashboard_direct, "snapshot_text", held)
    clock = Clock()
    source = direct(where, clock=clock)
    lock = source._lock = HandoffLock()
    for expected in (1, 2):
        bodies: list[bytes] = []
        threads = [threading.Thread(target=lambda: bodies.append(source.read("status.json")))
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        until(lambda: len(renders) > 1 or (len(renders) == 1 and lock.blocked == 7))
        gate.set()
        for thread in threads:
            thread.join(10)
        assert (len(builds), len(renders)) == (expected, 1)
        assert len(bodies) == 8 and len({id(body) for body in bodies}) == 1
        renders.clear()
        gate.clear()
        clock.now += TTL_SECONDS


def test_a_failed_rebuild_serves_the_last_good_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    clock = Clock()
    lines: list[str] = []
    source = direct(where, clock=clock, report=lines.append)
    good = source.read("status.json")
    attempts: list[int] = []

    def broken(*args, **kwargs):
        attempts.append(1)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(dashboard_direct, "collect", broken)
    clock.now += TTL_SECONDS
    assert source.read("status.json") is good
    assert source.read("status.json") is good
    assert attempts == [1]
    assert lines == [
        "dashboard direct: build failed, serving the last good snapshot:"
        " OperationalError: disk I/O error"
    ]


def test_no_good_build_yet_is_unavailable(tmp_path: Path) -> None:
    lines: list[str] = []
    source = DirectSnapshot(tmp_path / "absent.db", evals_dir=tmp_path / "evals",
                            report=lines.append)
    with pytest.raises(SnapshotUnavailable, match="database does not exist"):
        source.read("status.json")
    assert not (tmp_path / "absent.db").exists()
    assert len(lines) == 1 and "serving nothing" in lines[0]


def _files(root: Path) -> dict[str, tuple]:
    """Every file but SQLite's own -wal and -shm sidecars, which any WAL reader maps."""
    return {
        str(path.relative_to(root)): (
            path.stat().st_size, path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith(("-wal", "-shm"))
    }


def test_a_build_writes_no_file_and_attempts_no_sqlite_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    assert health.beat_once(where.db, health.DASHBOARD, log=lambda line: None)
    writer = sqlite3.connect(where.db)
    add_job(writer, "q-live-wal", created_at=NOW - 30)
    writer.commit()
    gc.collect()
    before = _files(tmp_path)

    writes: list[tuple] = []
    opened: list[str] = []
    real_connect = sqlite3.connect

    def watched(target, *args, **kwargs):
        opened.append(str(target))
        connection = real_connect(target, *args, **kwargs)

        def authorizer(action, arg1, arg2, database, trigger):
            if action in WRITES or (
                action == sqlite3.SQLITE_PRAGMA and arg2 is not None and arg1 not in READ_PRAGMAS
            ):
                writes.append((action, arg1, arg2, database))
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorizer)
        return connection

    refused: list[str] = []

    monkeypatch.setattr(sqlite3, "connect", watched)
    monkeypatch.setattr(dashboard, "write_snapshot_pages", lambda *a, **k: refused.append("write"))
    monkeypatch.setattr(health, "beat_once", lambda *a, **k: refused.append("beat"))
    clock = Clock()
    source = direct(where, clock=clock)
    for _ in range(3):
        for name in SNAPSHOT_FILES:
            assert source.read(name)
        clock.now += TTL_SECONDS
    after = _files(tmp_path)
    writer.close()

    assert opened and all("mode=ro" in target for target in opened), opened
    assert writes == []
    assert refused == []
    assert after == before


def _utc(*parts: int) -> float:
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize("ended", [
    _utc(2026, 7, 4, 16, 5, 9),
    _utc(2026, 12, 1, 2, 0, 0),
    _utc(2026, 11, 1, 5, 30, 0),
    _utc(2026, 11, 1, 6, 30, 0),
    _utc(2026, 3, 8, 7, 0, 1),
    _utc(2024, 2, 29, 23, 59, 59),
])
def test_last_cycle_end_inverts_the_pollers_eastern_stamp(ended: float) -> None:
    line = f"orch poll: cycle end {health.et(ended)} (2.1s): poll 1.0s"
    assert last_cycle_end([line], ended + 5) == ended


def test_last_cycle_end_across_new_year_is_last_year() -> None:
    ended = _utc(2027, 1, 1, 4, 59, 0)
    assert health.et(ended).startswith("Dec 31 ")
    line = f"orch poll: cycle end {health.et(ended)} (1.0s): poll 1.0s"
    assert last_cycle_end([line], _utc(2027, 1, 1, 5, 1, 0)) == ended


def test_last_cycle_end_reads_the_newest_cycle_end_line() -> None:
    older, newer = NOW - 600, NOW - 30
    lines = [
        f"orch poll: cycle end {health.et(older)} (1.0s): poll 1.0s",
        f"orch poll: cycle end {health.et(newer)} (1.0s): poll 1.0s",
        "orch poll: queued q-1",
    ]
    assert last_cycle_end(lines, NOW) == float(int(newer))


@pytest.mark.parametrize("lines", [
    [],
    ["orch poll: queued q-1"],
    ["orch poll: cycle end Feb 30 1:00:00 AM ET (1.0s): poll 1.0s"],
])
def test_last_cycle_end_without_a_readable_line_is_none(lines: list[str]) -> None:
    assert last_cycle_end(lines, NOW) is None


def test_a_build_takes_poll_health_from_the_logs_last_cycle_end(tmp_path: Path) -> None:
    where = state(tmp_path)
    with where.log.open("a", encoding="utf-8") as handle:
        handle.write(f"orch poll: cycle end {health.et(NOW - 12)} (1.0s): poll 1.0s\n")
    poll = json.loads(direct(where).read("status.json"))["poller"]["health"]
    assert poll["last_cycle_age_seconds"] == 12
    assert poll["state"] == "ok"


@pytest.mark.parametrize("after", [49, 50, 5000])
def test_poll_health_survives_a_busy_cycle_past_the_display_tail(tmp_path: Path, after: int) -> None:
    where = state(tmp_path)
    with where.log.open("a", encoding="utf-8") as handle:
        handle.write(f"orch poll: cycle end {health.et(NOW - 12)} (1.0s): poll 1.0s\n")
        handle.writelines(f"orch poll: queued q-{n} {'x' * 80}\n" for n in range(after))
    poll = json.loads(direct(where).read("status.json"))["poller"]["health"]
    assert poll["last_cycle_age_seconds"] == 12
    assert poll["state"] == "ok"


def test_poll_health_follows_the_log_across_builds_and_rotation(tmp_path: Path) -> None:
    where = state(tmp_path)
    clock = Clock()
    source = direct(where, clock=clock)
    with where.log.open("a", encoding="utf-8") as handle:
        handle.write(f"orch poll: cycle end {health.et(NOW - 300)} (1.0s): poll 1.0s\n")
        handle.writelines(f"orch poll: queued q-{n}\n" for n in range(60))
    assert json.loads(source.read("status.json"))["poller"]["health"]["last_cycle_age_seconds"] == 300
    with where.log.open("a", encoding="utf-8") as handle:
        handle.writelines(f"orch poll: queued r-{n}\n" for n in range(60))
        handle.write(f"orch poll: cycle end {health.et(NOW - 20)} (1.0s): poll 1.0s\n")
        handle.write("orch poll: queued r-partial")
    clock.now += TTL_SECONDS
    assert json.loads(source.read("status.json"))["poller"]["health"]["last_cycle_age_seconds"] == 20
    where.log.write_text("orch poll: queued after rotation\n", encoding="utf-8")
    clock.now += TTL_SECONDS
    assert json.loads(source.read("status.json"))["poller"]["health"]["last_cycle_age_seconds"] is None


def test_newest_cycle_end_skips_long_lines_and_partial_tails_across_chunks(tmp_path: Path) -> None:
    log = tmp_path / "poller.log"
    real = f"orch poll: cycle end {health.et(NOW - 40)} (1.0s): poll 1.0s"
    fake = f"orch poll: cycle end {health.et(NOW - 5)} (1.0s): poll 1.0s"
    log.write_text(
        real + "\n"
        + "y" * (3 * dashboard_direct.SCAN_CHUNK) + fake + "\n"
        + "z" * (dashboard_direct.SCAN_CHUNK + 7) + "\n"
        + fake,
        encoding="utf-8",
    )
    assert dashboard_direct.NewestCycleEnd(log).find() == real
