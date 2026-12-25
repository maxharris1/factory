from __future__ import annotations

import contextlib
import gc
import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import dashboard, dashboard_cli, dashboard_direct, health
from lib.dashboard import SNAPSHOT_FILES
from lib.dashboard_direct import TTL_SECONDS, DirectSnapshot, SnapshotUnavailable, last_cycle_end
from tests.test_dashboard import NOW, add_job, seeded
from tests.dashboard_test_support import GOOD, write_week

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
    for retired in ("job.html", "activity.html", "efficiency.html", "evals.html", "health.html", "settings.html"):
        assert retired not in SNAPSHOT_FILES
        assert source.read(retired) is None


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
            assert queued(source) == 3
            source._refresher.join(10)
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
    assert source.read("status.json") is first
    source._refresher.join(10)
    assert builds == [100.0, 103.0]
    assert source.read("status.json") is not first
    assert builds == [100.0, 103.0]


def test_reads_past_the_ttl_serve_the_last_build_while_one_refresh_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    clock = Clock()
    source = direct(where, clock=clock)
    old = source.read("status.json")
    assert queued(source) == 2
    writer = sqlite3.connect(where.db)
    add_job(writer, "q-during-refresh", created_at=NOW - 30)
    writer.commit()
    writer.close()
    calls: list[int] = []
    entered = threading.Event()
    gate = threading.Event()
    real = dashboard_direct.collect

    def blocked(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert gate.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(dashboard_direct, "collect", blocked)
    clock.now += TTL_SECONDS
    bodies: list[bytes] = []

    def reader() -> None:
        for _ in range(50):
            bodies.append(source.read("status.json"))

    threads = [threading.Thread(target=reader) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in threads)
    refresher = source._refresher
    assert refresher is not None and refresher.is_alive()
    assert len(bodies) == 400 and all(body is old for body in bodies)
    assert entered.wait(10)
    assert calls == [1]
    assert [t.name for t in threading.enumerate()].count("dashboard-direct-refresh") == 1
    gate.set()
    refresher.join(10)
    assert source._refresher is refresher
    assert queued(source) == 3
    assert calls == [1]


def test_reads_of_a_built_snapshot_never_render_on_the_reader_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    clock = Clock()
    source = direct(where, clock=clock)
    source.read("index.html")
    clock.now += TTL_SECONDS
    source.read("index.html")
    source._refresher.join(10)
    renders: list[str] = []
    gate = threading.Event()
    real = dashboard_direct.snapshot_text

    def held(*args, **kwargs):
        renders.append(threading.current_thread().name)
        assert gate.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(dashboard_direct, "snapshot_text", held)
    try:
        for name in SNAPSHOT_FILES:
            bodies: list[bytes] = []
            threads = [threading.Thread(target=lambda: bodies.append(source.read(name)))
                       for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
            assert renders == [], name
            assert len(bodies) == 8 and len({id(body) for body in bodies}) == 1, name
    finally:
        gate.set()


def test_concurrent_first_reads_build_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    where = state(tmp_path)
    calls: list[int] = []
    gate = threading.Event()
    real = dashboard_direct.collect

    def blocked(*args, **kwargs):
        calls.append(1)
        assert gate.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(dashboard_direct, "collect", blocked)
    source = direct(where, clock=Clock())
    bodies: list[bytes] = []
    threads = [threading.Thread(target=lambda: bodies.append(source.read("status.json")))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 10
    while not calls:
        assert time.monotonic() < deadline, "no build started"
        time.sleep(0.001)
    assert not bodies
    gate.set()
    for thread in threads:
        thread.join(10)
    assert calls == [1]
    assert source._refresher is None
    assert len(bodies) == 8 and len({id(body) for body in bodies}) == 1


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
    source._refresher.join(10)
    assert source.read("status.json") is good
    clock.now += TTL_SECONDS - 0.1
    assert source.read("status.json") is good
    assert attempts == [1]
    clock.now += 0.1
    assert source.read("status.json") is good
    source._refresher.join(10)
    assert source.read("status.json") is good
    assert attempts == [1, 1]
    assert lines == 2 * [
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


def _gated(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], threading.Event]:
    calls: list[int] = []
    gate = threading.Event()
    real = dashboard_direct.collect

    def blocked(*args, **kwargs):
        calls.append(1)
        assert gate.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(dashboard_direct, "collect", blocked)
    return calls, gate


def _until(done: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline, what
        time.sleep(0.001)


def test_warm_builds_once_in_the_background_and_a_reader_reuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    calls, gate = _gated(monkeypatch)
    source = direct(where, clock=Clock())
    source.warm()
    _until(lambda: calls, "no warm build started")
    bodies: list[bytes] = []
    reader = threading.Thread(target=lambda: bodies.append(source.read("status.json")))
    reader.start()
    reader.join(0.05)
    assert reader.is_alive() and not bodies
    gate.set()
    reader.join(10)
    source.close()
    assert calls == [1]
    assert len(bodies) == 1 and source.read("status.json") is bodies[0]


def test_a_failed_warm_logs_one_line_and_the_next_attempt_waits_a_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    clock = Clock()
    lines: list[str] = []
    real = dashboard_direct.collect

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(dashboard_direct, "collect", broken)
    source = direct(where, clock=clock, report=lines.append)
    source.warm()
    source._refresher.join(10)
    assert lines == ["dashboard direct: build failed, serving nothing: OperationalError: disk I/O error"]
    with pytest.raises(SnapshotUnavailable, match="disk I/O error"):
        source.read("status.json")
    assert len(lines) == 1
    monkeypatch.setattr(dashboard_direct, "collect", real)
    clock.now += TTL_SECONDS
    assert queued(source) == 2
    source.close()


def test_after_a_failed_warm_and_close_a_reader_past_the_ttl_starts_no_build(tmp_path: Path) -> None:
    clock = Clock()
    lines: list[str] = []
    source = DirectSnapshot(tmp_path / "absent.db", evals_dir=tmp_path / "evals",
                            clock=clock, report=lines.append)
    source.warm()
    source._refresher.join(10)
    assert len(lines) == 1
    source.close()
    clock.now += TTL_SECONDS
    with pytest.raises(SnapshotUnavailable, match="database does not exist"):
        source.read("status.json")
    assert len(lines) == 1


def test_close_joins_an_in_flight_refresh_and_no_refresh_starts_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = state(tmp_path)
    clock = Clock()
    source = direct(where, clock=clock)
    first = source.read("status.json")
    calls, gate = _gated(monkeypatch)
    clock.now += TTL_SECONDS
    assert source.read("status.json") is first
    refresher = source._refresher
    _until(lambda: calls, "no refresh started")
    closer = threading.Thread(target=source.close)
    closer.start()
    closer.join(0.05)
    assert closer.is_alive()
    gate.set()
    closer.join(10)
    assert not closer.is_alive() and not refresher.is_alive()
    built = source.read("status.json")
    assert built is not first
    clock.now += 2 * TTL_SECONDS
    assert source.read("status.json") is built
    assert calls == [1] and source._refresher is refresher and not refresher.is_alive()
    source.close()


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
        source.read("status.json")
        source._refresher.join(10)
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
    source.read("status.json")
    source._refresher.join(10)
    assert json.loads(source.read("status.json"))["poller"]["health"]["last_cycle_age_seconds"] == 20
    where.log.write_text("orch poll: queued after rotation\n", encoding="utf-8")
    clock.now += TTL_SECONDS
    source.read("status.json")
    source._refresher.join(10)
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


class _InstalledDirectSource:
    """The QA detail path of the root-installed server shipped at e8f64782 (#4430).

    The installed script is not replaced when the checkout updates, so a newer
    lib must keep answering this exact call and error contract.
    """

    def __init__(self, db: Path, qa_evidence: Path | None) -> None:
        self._qa_evidence = qa_evidence
        self._unavailable = dashboard_direct.SnapshotUnavailable
        self._snapshot = dashboard_direct.DirectSnapshot(db, ttl=3)

    def qa_run_detail(self, run_id: str) -> dict | None:
        try:
            return self._snapshot.qa_run_detail(run_id, evidence_root=self._qa_evidence)
        except self._unavailable:
            return {"status": 503}


def test_an_installed_server_from_4430_reads_qa_run_detail_from_this_checkout(tmp_path: Path) -> None:
    from lib import qa_run_detail
    from tests.test_qa_evidence_recycle import _run

    where = state(tmp_path)
    run_id = "0123456789abcdef" * 2
    with contextlib.closing(sqlite3.connect(where.db)) as connection:
        _run(connection, run_id, None)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    for root in (None, evidence):
        source = _InstalledDirectSource(where.db, root)
        with contextlib.closing(dashboard.open_readonly(where.db)) as connection:
            expected = qa_run_detail.read_qa_run_detail(connection, run_id, evidence_root=root)
        assert expected is not None and source.qa_run_detail(run_id) == expected
        assert source.qa_run_detail("1" * 32) is None
    assert _InstalledDirectSource(tmp_path / "absent.db", None).qa_run_detail(run_id) == {"status": 503}


def test_qa_run_details_cache_revalidates_expiry_retention_pruning_and_supersession(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace
    from lib import qa_evidence, qa_run_detail
    from tests import test_qa_run_detail as trd

    # 1. Per-file expires_at invalidates cached proof without waiting for the 60s TTL.
    db_exp = tmp_path / "exp.db"
    trd._seed(db_exp, detail={"live": trd.LIVE[:1]})
    with contextlib.closing(sqlite3.connect(db_exp)) as connection:
        trd._add_lane(connection, lane_id=trd._lane_id(1), result=trd._reported(trd._item("s-1", "verified")))
        connection.commit()
    root_exp, folder_exp = trd._evidence_root(tmp_path / "ev-exp", db_exp)
    trd._evidence(folder_exp, 1, {"s-1/after-screenshot.png": b"png"})
    wall_start = 1_800_000_000.0
    clock = [wall_start, 100.0]
    monkeypatch.setattr(
        dashboard_direct,
        "time",
        SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[1]),
    )
    manifest_path = folder_exp / "lane-1" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][0]["expires_at"] = wall_start + 1.0
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    cache_exp = dashboard_direct.QaRunDetails(db_exp, root_exp)
    try:
        first = cache_exp.read(trd.RUN_ID)
        assert first is not None
        assert first["evidence"]["standing"] == "current"
        assert first["evidence"]["current_proof"] is True
        assert first["evidence"]["scenarios"][0]["current_proof"] is True
        assert first["evidence"]["scenarios"][0]["after"]["current_proof"] is True

        clock[0] += 1.2
        clock[1] += 1.2
        second = cache_exp.read(trd.RUN_ID)
        assert second is not None
        assert second["evidence"]["standing"] == "expired"
        assert second["evidence"]["current_proof"] is False
        assert second["evidence"]["scenarios"][0]["current_proof"] is False
        assert second["evidence"]["scenarios"][0]["after"]["current_proof"] is False
        assert second["evidence"]["scenarios"][0]["after"]["status"] == "expired"
        assert second["evidence"]["scenarios"][0]["after"]["url"] is None
    finally:
        cache_exp.close()

    # 2. Closed-ticket retention window expiring while cached invalidates cached proof.
    assert qa_evidence.RETENTION == 30 * 86400
    db_ret = tmp_path / "ret.db"
    trd._seed(db_ret, detail={"live": trd.LIVE[:1]})
    with contextlib.closing(sqlite3.connect(db_ret)) as connection:
        trd._add_lane(connection, lane_id=trd._lane_id(1), result=trd._reported(trd._item("s-1", "verified")))
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, closed_at) "
            "VALUES ('maxharris1/factory', '4388', 'merged', ?)",
            (clock[0] - qa_evidence.RETENTION + 5.0,),
        )
        connection.commit()
    root_ret, folder_ret = trd._evidence_root(tmp_path / "ev-ret", db_ret)
    trd._evidence(folder_ret, 1, {"s-1/after-screenshot.png": b"png"})
    cache_ret = dashboard_direct.QaRunDetails(db_ret, root_ret)
    try:
        warm = cache_ret.read(trd.RUN_ID)
        assert warm is not None and warm["evidence"]["standing"] == "current"
        clock[0] += 6.0
        clock[1] += 6.0
        after_ret = cache_ret.read(trd.RUN_ID)
        assert after_ret is not None
        assert after_ret["evidence"]["standing"] == "expired"
        assert after_ret["evidence"]["current_proof"] is False
    finally:
        cache_ret.close()

    # 3. A newer superseding run (running full or carry-forward scope='none') or bucket pruning invalidates cache.
    db_sup = tmp_path / "sup.db"
    trd._seed(db_sup, detail={"live": trd.LIVE[:1]})
    with contextlib.closing(sqlite3.connect(db_sup)) as connection:
        trd._add_lane(connection, lane_id=trd._lane_id(1), result=trd._reported(trd._item("s-1", "verified")))
        connection.commit()
    root_sup, folder_sup = trd._evidence_root(tmp_path / "ev-sup", db_sup)
    trd._evidence(folder_sup, 1, {"s-1/after-screenshot.png": b"png"})
    cache_sup = dashboard_direct.QaRunDetails(db_sup, root_sup)
    try:
        before = cache_sup.read(trd.RUN_ID)
        assert before is not None and before["evidence"]["standing"] == "current"
        with contextlib.closing(sqlite3.connect(db_sup)) as connection:
            connection.execute(
                "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, "
                "started_at) VALUES (?, 'maxharris1/factory', '4388', ?, 3, 'full', 'claude-cloud', 'primary', "
                "'b', 'running', ?)",
                ("f" * 32, trd.NEW_HEAD, trd.NOW - 100),
            )
            connection.commit()
        after_sup = cache_sup.read(trd.RUN_ID)
        with contextlib.closing(dashboard.open_readonly(db_sup)) as connection:
            fresh_sup = qa_run_detail.read_qa_run_detail(connection, trd.RUN_ID, evidence_root=root_sup, now=clock[0])
        assert after_sup == fresh_sup
        assert after_sup is not None
        assert after_sup["evidence"]["standing"] == "superseded"
        assert after_sup["evidence"]["current_proof"] is False
        assert after_sup["evidence"]["scenarios"][0]["current_proof"] is False
        assert after_sup["evidence"]["scenarios"][0]["after"]["current_proof"] is False
    finally:
        cache_sup.close()

    # 4. Setting bucket_deleted_at invalidates cached proof.
    db_prune = tmp_path / "prune.db"
    root_prune, lane = trd._local_pass(tmp_path / "ev-prune", db_prune)
    output = lane / "s-1/pass-test-output.txt"
    output.unlink()
    cache_prune = dashboard_direct.QaRunDetails(db_prune, root_prune)
    try:
        before_prune = cache_prune.read(trd.RUN_ID)
        assert before_prune is not None and before_prune["evidence"]["standing"] == "current"
        assert before_prune["scenarios"][0]["files"][1]["exists"] is False
        output.write_bytes(b"ok")
        with contextlib.closing(sqlite3.connect(db_prune)) as connection:
            connection.execute("UPDATE qa_runs SET bucket_deleted_at = ? WHERE run_id = ?", (clock[0], trd.RUN_ID))
            connection.commit()
        after_delete = cache_prune.read(trd.RUN_ID)
        assert after_delete is not None
        trd._assert_local_pass(after_delete)

        trd._leave_only_manifest(lane)
        after_prune = cache_prune.read(trd.RUN_ID)
        assert after_prune is not None
        assert after_prune["evidence"]["standing"] == "expired"
        assert after_prune["evidence"]["current_proof"] is False
        assert after_prune["evidence"]["scenarios"][0]["after"]["status"] == "pruned"
    finally:
        cache_prune.close()


def test_a_reused_cache_gives_the_bodies_a_fresh_build_gives(tmp_path: Path, fixed_uptime: None) -> None:
    """The same process across a quiet build, then a job added to one ticket."""
    where = state(tmp_path)
    kept = direct(where, ttl=0)
    for change in (None, None, "added-job"):
        if change is not None:
            with contextlib.closing(sqlite3.connect(where.db)) as connection:
                add_job(connection, change)
                connection.commit()
        kept._rebuild()
        fresh = direct(where)
        fresh._rebuild()
        assert kept._bodies is not None and fresh._bodies is not None
        for name in SNAPSHOT_FILES:
            assert kept._bodies[name] == fresh._bodies[name], name
        plain = dashboard_cli.collect(
            where.db, now=NOW, log=where.log, evals_dir=where.evals, refresh_seconds=20,
        )
        assert json.loads(kept._bodies["tickets.json"]) == json.loads(dashboard.tickets_json(plain))
        assert kept._bodies["tickets.json"].decode() == dashboard.tickets_json(plain)


def test_only_a_changed_record_is_scrubbed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = dashboard.BuildCache()
    scrubbed: list[object] = []
    real = dashboard._scrub
    monkeypatch.setattr(dashboard, "_scrub", lambda value: scrubbed.append(value) or real(value))
    secret = "ghp_" + "a" * 36
    records = {"a": {"title": f"<b> {secret}"}, "b": {"title": "two"}, "gone": {"title": "x"}}
    first = cache.record_texts(records)
    assert secret not in first["a"] and "<" not in first["a"]
    scrubbed.clear()
    changed = {"a": dict(records["a"]), "b": {"title": f"two {secret}"}}
    second = cache.record_texts(changed)
    assert [item for item in scrubbed if isinstance(item, dict)] == [changed["b"]]
    assert second["a"] == first["a"] and secret not in second["b"] and set(second) == {"a", "b"}


def test_a_record_whose_ages_alone_grew_is_not_scrubbed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    def record(age: int, title: str = "one") -> dict:
        return {
            "state_age_seconds": age,
            "title": title,
            "visits": [
                {"state": "building", "current": False, "duration_seconds": 5},
                {"state": "shipped", "current": True, "duration_seconds": age + 1},
            ],
        }

    cache = dashboard.BuildCache()
    cache.record_texts({"a": record(10)})
    real = dashboard._scrub
    monkeypatch.setattr(dashboard, "_scrub", lambda value: pytest.fail("scrubbed an unchanged record"))
    assert json.loads(cache.record_texts({"a": record(900)})["a"]) == record(900)
    monkeypatch.setattr(dashboard, "_scrub", real)
    digits = str(dashboard._AGE_MARK)
    for age in (1, 2):
        assert json.loads(cache.record_texts({"a": record(age, digits)})["a"]) == record(age, digits)


def test_text_kept_for_a_trusted_type_is_not_reused_for_plain_text() -> None:
    """_scrub leaves a CommentId alone, so the same characters as str must be redacted."""
    cache = dashboard.BuildCache()
    secret = "ghp_" + "a" * 36
    assert secret in cache.record_texts({"a": {"id": dashboard.max_actions.CommentId(secret)}})["a"]
    assert secret not in cache.record_texts({"a": {"id": secret}})["a"]


def test_a_rollup_is_kept_for_a_minute_and_for_its_key_only() -> None:
    cache = dashboard.BuildCache()
    made = iter(range(10))

    def ask(key: object, now: float) -> int:
        return cache.rollup("report", key, now, lambda: next(made))

    assert [ask("v1", 100.0), ask("v1", 159.0)] == [0, 0]
    assert ask("v1", 160.0) == 1
    assert ask("v2", 161.0) == 2
    assert ask("v2", 150.0) == 3  # the clock went back


def test_a_newly_recorded_ship_is_in_the_next_builds_outcomes(tmp_path: Path, fixed_uptime: None) -> None:
    where = state(tmp_path)
    cache = dashboard.BuildCache()

    def collect(now: float, cache: dashboard.BuildCache | None) -> dict:
        return dashboard_cli.collect(
            where.db, now=now, log=where.log, evals_dir=where.evals, refresh_seconds=20, cache=cache,
        )

    before = collect(NOW, cache)["measures"]
    with contextlib.closing(sqlite3.connect(where.db)) as connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(ticket_transitions)")]
        values = {"repo": "acme/new", "ticket_id": "77", "to_state": "merged", "at": NOW - 8 * 86400, "source": "test"}
        used = [name for name in columns if name in values]
        connection.execute(
            f"INSERT INTO ticket_transitions ({', '.join(used)}) VALUES ({', '.join('?' * len(used))})",
            [values[name] for name in used],
        )
        connection.commit()
    after = collect(NOW + 1, cache)["measures"]
    assert after == collect(NOW + 1, None)["measures"]
    held = [measures["shipped_hold"]["last_7_days"]["tickets"] for measures in (before, after)]
    assert held[1] == held[0] + 1


def test_the_harness_week_starts_where_its_kept_rows_start(tmp_path: Path, fixed_uptime: None) -> None:
    where = state(tmp_path)
    cache = dashboard.BuildCache()
    since = [
        dashboard_cli.collect(
            where.db, now=now, log=where.log, evals_dir=where.evals, refresh_seconds=20, cache=cache,
        )["harness_report"]["last_7_days"]["since"]
        for now in (NOW, NOW + 59, NOW + 60)
    ]
    week = dashboard.HARNESS_REPORT_WINDOW
    assert since == [NOW - week, NOW - week, NOW + 60 - week]


def test_tickets_json_refuses_a_layout_it_cannot_join(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = dashboard.BuildCache().record_texts({"a": {"title": "one"}})
    snapshot = {"generated_at_epoch": NOW, dashboard.RECORDS: texts}
    assert json.loads(dashboard.tickets_json(snapshot))["tickets"] == {"a": {"title": "one"}}
    monkeypatch.setattr(dashboard, "_compact_json", lambda *_: '{"tickets":{},"z":1}\n')
    with pytest.raises(dashboard.DashboardError):
        dashboard.tickets_json(snapshot)


def test_unchanged_db_version_reuses_flows_and_reticks_ages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed_uptime: None
) -> None:
    """When PRAGMA data_version has not changed, static reads reuse cached results while ages still tick."""
    where = state(tmp_path)
    wall = [NOW]
    kept = DirectSnapshot(where.db, log=where.log, evals_dir=where.evals, wall=lambda: wall[0])
    try:
        kept._rebuild()
        calls: list[str] = []
        for attr in ("_ticket_flows_raw", "_handled", "ticket_totals", "_inbox_facts", "_feeder_titles"):
            real = getattr(dashboard, attr)

            def _wrap(name: str, fn: Callable):
                def _wrapped(*args, **kwargs):
                    calls.append(name)
                    return fn(*args, **kwargs)
                return _wrapped

            monkeypatch.setattr(dashboard, attr, _wrap(attr, real))
        real_exposures = dashboard.exposure.read_all
        monkeypatch.setattr(
            dashboard.exposure,
            "read_all",
            lambda *a, **kw: calls.append("exposures") or real_exposures(*a, **kw),
        )
        real_knowledge = dashboard.dashboard_knowledge.ticket_knowledge
        monkeypatch.setattr(
            dashboard.dashboard_knowledge,
            "ticket_knowledge",
            lambda *a, **kw: calls.append("knowledge") or real_knowledge(*a, **kw),
        )

        # Advance wall clock by 25s without modifying orch.db -> all versioned reads hit cache
        wall[0] = NOW + 25
        kept._rebuild()
        assert calls == []

        # Compare every rendered file byte-for-byte against a fresh uncached DirectSnapshot at NOW + 25
        fresh = DirectSnapshot(where.db, log=where.log, evals_dir=where.evals, wall=lambda: NOW + 25)
        try:
            fresh._rebuild()
            assert kept._bodies is not None and fresh._bodies is not None
            for name in SNAPSHOT_FILES:
                if name == "status.json":
                    # harness_report.last_7_days.since stays pinned for 60s by design
                    k_doc = json.loads(kept._bodies[name])
                    f_doc = json.loads(fresh._bodies[name])
                    k_doc.pop("harness_report", None)
                    f_doc.pop("harness_report", None)
                    assert k_doc == f_doc, name
                else:
                    assert kept._bodies[name] == fresh._bodies[name], name
        finally:
            fresh.close()

        # Verify ages actually moved forward by 25s in tickets.json
        tickets = json.loads(kept._bodies["tickets.json"])["tickets"]
        fresh_0 = DirectSnapshot(where.db, log=where.log, evals_dir=where.evals, wall=lambda: NOW)
        try:
            fresh_0._rebuild()
            tickets_0 = json.loads(fresh_0._bodies["tickets.json"])["tickets"]
        finally:
            fresh_0.close()
        aged = [
            key
            for key, rec in tickets.items()
            if rec.get("state_age_seconds") is not None
            and tickets_0[key].get("state_age_seconds") is not None
        ]
        assert aged, "expected at least one ticket with a ticking state_age_seconds"
        for key in aged:
            assert tickets[key]["state_age_seconds"] == tickets_0[key]["state_age_seconds"] + 25
    finally:
        kept.close()


def test_db_write_invalidates_versioned_cache_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed_uptime: None
) -> None:
    """Any commit to orch.db bumps PRAGMA data_version and forces fresh reads on the next build."""
    where = state(tmp_path)
    kept = direct(where)
    try:
        kept._rebuild()
        flow_calls = 0
        real_flows = dashboard._ticket_flows_raw

        def count_flows(*args, **kwargs):
            nonlocal flow_calls
            flow_calls += 1
            return real_flows(*args, **kwargs)

        monkeypatch.setattr(dashboard, "_ticket_flows_raw", count_flows)
        kept._rebuild()
        assert flow_calls == 0

        with contextlib.closing(sqlite3.connect(where.db)) as connection:
            add_job(connection, "j-version-bump", created_at=NOW + 1)
            connection.commit()

        kept._rebuild()
        assert flow_calls == 1
        fresh = direct(where)
        try:
            fresh._rebuild()
            assert kept._bodies is not None and fresh._bodies is not None
            for name in SNAPSHOT_FILES:
                assert kept._bodies[name] == fresh._bodies[name], name
        finally:
            fresh.close()
    finally:
        kept.close()


def test_version_change_during_begin_bypasses_and_does_not_poison_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed_uptime: None
) -> None:
    """If db_version changes between before-BEGIN and after-tables, by_version is skipped cleanly."""
    where = state(tmp_path)
    cache = dashboard.BuildCache()
    # Warm cache at version "v1"
    dashboard_cli.collect(
        where.db, now=NOW, log=where.log, evals_dir=where.evals,
        refresh_seconds=20, cache=cache, db_version=lambda: "v1",
    )

    # Simulate a write landing mid-snapshot: before-BEGIN returns "v1", after-tables returns "v2"
    versions = iter(["v1", "v2"])
    flow_calls = 0
    real_flows = dashboard._ticket_flows_raw

    def count_flows(*args, **kwargs):
        nonlocal flow_calls
        flow_calls += 1
        return real_flows(*args, **kwargs)

    monkeypatch.setattr(dashboard, "_ticket_flows_raw", count_flows)
    dashboard_cli.collect(
        where.db, now=NOW + 1, log=where.log, evals_dir=where.evals,
        refresh_seconds=20, cache=cache, db_version=lambda: next(versions),
    )
    assert flow_calls == 1
    # Cache must NOT have been populated under "v2" during the racing read
    dashboard_cli.collect(
        where.db, now=NOW + 2, log=where.log, evals_dir=where.evals,
        refresh_seconds=20, cache=cache, db_version=lambda: "v2",
    )
    assert flow_calls == 2
