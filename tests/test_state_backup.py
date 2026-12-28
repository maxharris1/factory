"""#108 Unit 7 (#66): the dispatcher database is backed up every poll cycle
and restored when it is missing."""

from __future__ import annotations

import gc
import gzip
import hashlib
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

import pytest

from lib import cli
from lib.commands import poll as poll_command
from lib.queue import JobRequest
from lib.state_backup import (
    BackupError,
    CycleBackup,
    backup,
    backup_every,
    default_backup_path,
    labelled_backup,
    prune_labelled,
    prune_snapshots,
    prune_unlabelled,
    restore,
    weekly_snapshot,
)
from tests.test_dispatcher import setup, ticket


def _seeded(tmp_path: Path):
    dispatcher, queue = setup(tmp_path / "state")
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="build",
            recipient="claude",
            source_comment_id="go-1",
            timeout_seconds=3600,
        ),
        dedupe_key="t1:build",
    )
    return dispatcher, queue


def _snapshot(path: Path) -> tuple[int, list[str]]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return path.stat().st_ino, list(connection.iterdump())
    finally:
        connection.close()


def _dedupe_keys(path: Path) -> list[str]:
    with sqlite3.connect(path) as connection:
        return [row[0] for row in connection.execute("SELECT dedupe_key FROM jobs")]


class OneCycle:
    def __init__(self, dispatcher, source) -> None:
        del dispatcher, source

    def run(self, *, after_poll=None, **_kwargs) -> None:
        after_poll()


def _poll_once(monkeypatch, dispatcher, db: Path, backup_path: Path) -> int:
    monkeypatch.setenv("ORCH_DB_BACKUP", str(backup_path))
    monkeypatch.setattr(poll_command, "_runtime", lambda path, orch, create, **_: (dispatcher, object()))
    monkeypatch.setattr(poll_command, "PollLoop", OneCycle)
    monkeypatch.setattr(poll_command, "_dashboard_pusher", lambda *_args: (None, 0.0))
    return cli.main(["poll", "--db", str(db), "--once"])


def test_poll_cycle_writes_a_backup(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"

    assert _poll_once(monkeypatch, dispatcher, queue.path, dest) == 0

    assert _dedupe_keys(dest) == ["t1:build"]
    assert not dest.with_name("orch.db.tmp").exists()


def test_backup_failure_is_a_poll_error_not_a_crash(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue = _seeded(tmp_path)
    inside = queue.path.parent / "orch-backup.db"  # the directory a state loss takes

    assert _poll_once(monkeypatch, dispatcher, queue.path, inside) == 0

    assert not inside.exists()
    with queue.connect() as connection:
        errors = [row[0] for row in connection.execute("SELECT error FROM poll_errors")]
    assert errors == [
        "backup:BackupError",
        "weekly-snapshot:BackupError",
        "labelled-prune:BackupError",
        "snapshot-prune:BackupError",
    ]


def test_restore_db_restores_a_missing_db(tmp_path: Path, capsys) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "orch.db"
    backup(queue.path, dest)
    lost = tmp_path / "rebooted" / "orch.db"

    code = cli.main(["restore-db", "--db", str(lost), "--backup", str(dest)])

    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith(f"restored {lost} from {dest} (backup taken ")
    assert out.rstrip().endswith("UTC)")
    assert _dedupe_keys(lost) == ["t1:build"]


def test_restore_db_sets_aside_a_lost_databases_wal(tmp_path: Path, capsys) -> None:
    db, dest = tmp_path / "state" / "orch.db", tmp_path / "share" / "orch.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db, isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("CREATE TABLE claims (id INTEGER)")
        backup(db, dest)
        writer.execute("INSERT INTO claims VALUES (1)")
        wal = Path(f"{db}-wal").read_bytes()
        db.unlink()

        assert cli.main(["restore-db", "--db", str(db), "--backup", str(dest)]) == 0

    with closing(sqlite3.connect(db)) as restored:
        assert restored.execute("SELECT count(*) FROM claims").fetchone() == (0,)
    [aside] = db.parent.glob("orch.db-wal.stale-*")
    assert aside.read_bytes() == wal, "the lost database's last commits are kept"
    assert f"set aside {aside}" in capsys.readouterr().err


def test_restore_deletes_empty_sidecars(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "orch.db"
    backup(queue.path, dest)
    lost = tmp_path / "rebooted" / "orch.db"
    lost.parent.mkdir()
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{lost}{suffix}").touch()

    restore(dest, lost)

    assert [path.name for path in lost.parent.glob("orch.db*")] == ["orch.db"]


def test_restore_db_refuses_an_existing_db(tmp_path: Path, capsys) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "orch.db"
    backup(queue.path, dest)
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="43",
            action="build",
            recipient="claude",
            source_comment_id="go-2",
            timeout_seconds=3600,
        ),
        dedupe_key="t2:build",
    )
    before = _snapshot(queue.path)

    code = cli.main(["restore-db", "--db", str(queue.path), "--backup", str(dest)])
    gc.collect()

    assert code == 1
    assert "exists; refusing to overwrite it" in capsys.readouterr().err
    assert sorted(_dedupe_keys(queue.path)) == ["t1:build", "t2:build"]
    assert _snapshot(queue.path) == before


def test_restore_db_rejects_a_corrupt_backup(tmp_path: Path, capsys) -> None:
    dest = tmp_path / "share" / "orch.db"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
    lost = tmp_path / "rebooted" / "orch.db"

    code = cli.main(["restore-db", "--db", str(lost), "--backup", str(dest)])

    assert code == 1
    assert "backup" in capsys.readouterr().err
    assert not lost.exists()


def test_restore_db_with_no_backup_exits_3(tmp_path: Path) -> None:
    lost = tmp_path / "rebooted" / "orch.db"
    missing = tmp_path / "share" / "orch.db"

    assert cli.main(["restore-db", "--db", str(lost), "--backup", str(missing)]) == 3
    assert not lost.exists()


def test_backup_refuses_a_path_in_the_databases_own_directory(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    with pytest.raises(BackupError, match="own directory"):
        backup(queue.path, queue.path.parent / "copy.db")


def test_default_backup_path_survives_a_lost_state_dir() -> None:
    assert default_backup_path({"HOME": "/home/bot"}) == Path(
        "/home/bot/.local/share/factory/backup/orch.db"
    )
    assert default_backup_path({"HOME": "/h", "ORCH_DB_BACKUP": "/b/x.db"}) == Path("/b/x.db")


def test_a_restored_backup_is_a_working_dispatcher_database(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "orch.db"
    backup(queue.path, dest)
    lost = tmp_path / "rebooted" / "d.db"
    restore(dest, lost)

    restored_dispatcher, restored = setup(lost.parent)

    assert restored.outstanding() == ()
    assert restored_dispatcher._tracked_refs() == ()
    restored_dispatcher.process(ticket())
    assert [job.request.action for job in restored.outstanding()] == ["build"]


def test_backup_refuses_a_path_nested_in_the_databases_directory(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    with pytest.raises(BackupError, match="own directory"):
        backup(queue.path, queue.path.parent / "backup" / "orch.db")


ET = ZoneInfo("America/New_York")


def _cycle(queue, dest: Path, at: datetime) -> list[str]:
    errors: list[str] = []
    CycleBackup(queue.path, dest, lambda *error: errors.append(error[2]), clock=lambda: at)()
    return errors


def _weekly(dest: Path) -> list[str]:
    directory = dest.parent / "weekly"
    return sorted(path.name for path in directory.iterdir()) if directory.exists() else []


def test_weekly_snapshot_is_taken_monday_morning_beside_the_rolling_copy(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"

    assert _cycle(queue, dest, datetime(2026, 11, 15, 23, 0, tzinfo=ET)) == []
    assert _cycle(queue, dest, datetime(2026, 11, 15, 23, 59, tzinfo=ET)) == []
    assert _weekly(dest) == ["orch-2026-11-09.db"]

    assert _cycle(queue, dest, datetime(2026, 11, 16, 0, 5, tzinfo=ET)) == []
    snapshot = dest.parent / "weekly" / "orch-2026-11-16.db"
    assert _weekly(dest) == ["orch-2026-11-09.db", "orch-2026-11-16.db"]
    assert _dedupe_keys(snapshot) == ["t1:build"]
    with closing(sqlite3.connect(snapshot)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert _dedupe_keys(dest) == ["t1:build"]

    taken = snapshot.stat().st_mtime_ns
    assert _cycle(queue, dest, datetime(2026, 11, 16, 8, 0, tzinfo=ET)) == []
    assert snapshot.stat().st_mtime_ns == taken


def test_a_poller_down_over_monday_takes_the_snapshot_on_its_next_cycle(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"

    assert _cycle(queue, dest, datetime(2026, 11, 18, 14, 0, tzinfo=ET)) == []

    assert _weekly(dest) == ["orch-2026-11-16.db"]
    assert dest.exists()


def test_retention_keeps_four_weeks_plus_the_new_snapshot(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    weekly = tmp_path / "share" / "backup" / "weekly"
    weekly.mkdir(parents=True)
    for day in ("10-05", "10-12", "10-19", "10-26", "11-02", "11-09"):
        (weekly / f"orch-2026-{day}.db").write_bytes(b"")
    (weekly / "notes.txt").write_text("kept")

    weekly_snapshot(queue.path, weekly, datetime(2026, 11, 16, 0, 5, tzinfo=ET))

    assert sorted(path.name for path in weekly.iterdir()) == [
        "notes.txt",
        "orch-2026-10-19.db",
        "orch-2026-10-26.db",
        "orch-2026-11-02.db",
        "orch-2026-11-09.db",
        "orch-2026-11-16.db",
    ]


def test_retention_never_deletes_the_newest_snapshot(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    weekly = tmp_path / "share" / "backup" / "weekly"
    weekly.mkdir(parents=True)
    (weekly / "orch-2027-01-04.db").write_bytes(b"")
    (weekly / "orch-2026-01-05.db").write_bytes(b"")

    weekly_snapshot(queue.path, weekly, datetime(2026, 11, 16, 0, 5, tzinfo=ET))

    assert sorted(path.name for path in weekly.iterdir()) == [
        "orch-2026-11-16.db",
        "orch-2027-01-04.db",
    ]


class Ticks:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _backups_at(tmp_path: Path, every: float, times: list[float], fail_at: set[float] = frozenset()):
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"
    ticks = Ticks()
    errors: list[str] = []
    taken: list[float] = []
    cycle = CycleBackup(
        queue.path,
        dest,
        lambda *error: errors.append(error[2]),
        clock=lambda: datetime(2026, 11, 18, 14, 0, tzinfo=ET),
        every=every,
        monotonic=ticks,
    )
    for at in times:
        ticks.now = at
        dest.unlink(missing_ok=True)
        cycle.db = tmp_path / "missing.db" if at in fail_at else queue.path
        cycle()
        if dest.exists():
            taken.append(at)
    return taken, errors, dest


def test_backup_every_spaces_the_rolling_backup_out(tmp_path: Path) -> None:
    taken, errors, dest = _backups_at(tmp_path, 900, [0, 10, 899, 900, 1000, 1799, 1800])

    assert taken == [0, 900, 1800]
    assert errors == []
    assert _weekly(dest) == ["orch-2026-11-16.db"]


def test_backup_every_retries_a_failed_backup_on_the_next_cycle(tmp_path: Path) -> None:
    taken, errors, _dest = _backups_at(tmp_path, 900, [0, 900, 910, 920], fail_at={900})

    assert taken == [0, 910]
    assert errors == ["backup:BackupError", "weekly-snapshot:BackupError"]


def test_backup_every_zero_backs_up_every_cycle(tmp_path: Path) -> None:
    taken, errors, _dest = _backups_at(tmp_path, 0, [0, 0, 1, 2])

    assert taken == [0, 0, 1, 2]
    assert errors == []


def test_poll_reads_orch_db_backup_every(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue = _seeded(tmp_path)
    built: list[float] = []
    real = poll_command.CycleBackup

    def spy(*args, **kwargs):
        built.append(kwargs["every"])
        return real(*args, **kwargs)

    monkeypatch.setattr(poll_command, "CycleBackup", spy)
    monkeypatch.setenv("ORCH_DB_BACKUP_EVERY", "900")

    assert _poll_once(monkeypatch, dispatcher, queue.path, tmp_path / "share" / "orch.db") == 0
    monkeypatch.delenv("ORCH_DB_BACKUP_EVERY")
    assert _poll_once(monkeypatch, dispatcher, queue.path, tmp_path / "share" / "orch.db") == 0

    assert built == [900, 21600]


@pytest.mark.parametrize("value", ["abc", "-1", "1.5"])
def test_poll_refuses_a_bad_orch_db_backup_every(
    tmp_path: Path, monkeypatch, capsys, value: str
) -> None:
    dispatcher, queue = _seeded(tmp_path)
    monkeypatch.setenv("ORCH_DB_BACKUP_EVERY", value)

    assert _poll_once(monkeypatch, dispatcher, queue.path, tmp_path / "share" / "orch.db") == 1

    assert "ORCH_DB_BACKUP_EVERY" in capsys.readouterr().err


NOW = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)


def _labelled_name(at: datetime, label: str = "fix") -> str:
    return f"orch-{at.astimezone(UTC):%Y%m%dT%H%M%SZ}-{label}.db"


def _make(directory: Path, *ages: timedelta) -> list[str]:
    directory.mkdir(parents=True, exist_ok=True)
    names = [_labelled_name(NOW - age) for age in ages]
    for name in names:
        (directory / name).write_bytes(b"")
    return names


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def test_prune_keeps_the_newest_five_old_backups(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    names = _make(manual, *(timedelta(days=days) for days in range(3, 10)))

    deleted = prune_labelled(manual, NOW)

    assert sorted(path.name for path in deleted) == sorted(names[5:])
    assert _names(manual) == sorted(names[:5])
    assert prune_labelled(manual, NOW) == []
    assert _names(manual) == sorted(names[:5])


def test_prune_keeps_every_backup_under_48_hours_old(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    names = _make(manual, *(timedelta(hours=hours) for hours in range(1, 8)))

    assert prune_labelled(manual, NOW) == []
    assert _names(manual) == sorted(names)


def test_prune_deletes_old_backups_past_the_newest_five_and_keeps_recent_ones(
    tmp_path: Path,
) -> None:
    manual = tmp_path / "manual"
    recent = _make(manual, *(timedelta(hours=hours) for hours in range(1, 7)))
    old = _make(manual, timedelta(days=3), timedelta(days=30))

    prune_labelled(manual, NOW)

    assert _names(manual) == sorted(recent)
    assert set(old).isdisjoint(_names(manual))


def test_prune_age_boundary_is_48_hours(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    newest = _make(manual, *(timedelta(hours=hours) for hours in range(1, 6)))
    [inside] = _make(manual, timedelta(hours=48) - timedelta(seconds=1))
    [at_limit] = _make(manual, timedelta(hours=48))

    prune_labelled(manual, NOW)

    assert _names(manual) == sorted([*newest, inside])
    assert at_limit not in _names(manual)


def test_prune_deletes_wal_and_shm_siblings_with_their_backup(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    names = _make(manual, *(timedelta(days=days) for days in range(3, 9)))
    for name in names:
        (manual / f"{name}-wal").write_bytes(b"w")
        (manual / f"{name}-shm").write_bytes(b"s")

    prune_labelled(manual, NOW)

    kept = names[:5]
    assert _names(manual) == sorted(
        [*kept, *(f"{name}-wal" for name in kept), *(f"{name}-shm" for name in kept)]
    )


def test_prune_never_touches_unrelated_files(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    names = _make(manual, *(timedelta(days=days) for days in range(3, 10)))
    unrelated = [
        "orch.db",
        "orch-2020-01-06.db",
        "notes.txt",
        "orch-20200101T000000Z-x.db.tmp",
        "orch-20201399T000000Z-baddate.db",
        "orch-20200101T000000Z-.db",
    ]
    for name in unrelated:
        (manual / name).write_bytes(b"")
    (manual / "weekly").mkdir()
    (manual / "weekly" / "orch-2020-01-06.db").write_bytes(b"")

    prune_labelled(manual, NOW)

    assert _names(manual) == sorted([*names[:5], *unrelated, "weekly"])
    assert _names(manual / "weekly") == ["orch-2020-01-06.db"]


def test_prune_of_a_missing_directory_deletes_nothing(tmp_path: Path) -> None:
    assert prune_labelled(tmp_path / "absent", NOW) == []


def _wal_source(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    db = tmp_path / "state" / "orch.db"
    db.parent.mkdir(parents=True)
    connection = sqlite3.connect(db)
    assert connection.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    connection.execute("CREATE TABLE notes (body TEXT)")
    connection.executemany("INSERT INTO notes VALUES (?)", [("one",), ("two",)])
    connection.commit()
    return db, connection


def _rows(path: Path) -> list[str]:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return [row[0] for row in connection.execute("SELECT body FROM notes ORDER BY body")]


def test_labelled_backup_copies_rows_still_in_the_wal(tmp_path: Path) -> None:
    db, connection = _wal_source(tmp_path)
    manual = tmp_path / "share" / "manual"
    try:
        assert Path(f"{db}-wal").stat().st_size > 0

        target, pruned = labelled_backup(db, manual, "pre-fix", NOW)
    finally:
        connection.close()

    assert target == manual / "orch-20261117T120000Z-pre-fix.db"
    assert _rows(target) == ["one", "two"]
    assert _names(manual) == [target.name]
    assert pruned == []


def test_labelled_backup_prunes_on_each_call(tmp_path: Path) -> None:
    db, connection = _wal_source(tmp_path)
    connection.close()
    manual = tmp_path / "share" / "manual"
    old = _make(manual, *(timedelta(days=days) for days in range(3, 8)))

    first, pruned = labelled_backup(db, manual, "one", NOW)
    assert _names(manual) == sorted([first.name, *old[:4]])
    assert pruned == [manual / old[4]]

    second, pruned = labelled_backup(db, manual, "two", NOW + timedelta(minutes=1))
    assert _names(manual) == sorted([first.name, second.name, *old[:3]])
    assert pruned == [manual / old[3]]


def test_two_labelled_backups_in_one_second_keep_both(tmp_path: Path) -> None:
    db, connection = _wal_source(tmp_path)
    manual = tmp_path / "share" / "manual"
    try:
        connection.execute("DELETE FROM notes")
        connection.execute("INSERT INTO notes VALUES ('before write')")
        connection.commit()
        first, _ = labelled_backup(db, manual, "fix", NOW + timedelta(milliseconds=100))
        connection.execute("UPDATE notes SET body = 'after write'")
        connection.commit()
        second, _ = labelled_backup(db, manual, "fix", NOW + timedelta(milliseconds=900))
    finally:
        connection.close()

    assert first == manual / "orch-20261117T120000Z-fix.db"
    assert second == manual / "orch-20261117T120001Z-fix.db"
    assert _names(manual) == [first.name, second.name]
    assert _rows(first) == ["before write"]
    assert _rows(second) == ["after write"]


def test_labelled_backup_never_replaces_an_existing_file(tmp_path: Path) -> None:
    db, connection = _wal_source(tmp_path)
    connection.close()
    manual = tmp_path / "share" / "manual"
    manual.mkdir(parents=True)
    taken = manual / _labelled_name(NOW)
    taken.write_bytes(b"keep")

    target, _ = labelled_backup(db, manual, "fix", NOW)

    assert taken.read_bytes() == b"keep"
    assert target == manual / _labelled_name(NOW + timedelta(seconds=1))
    assert _rows(target) == ["one", "two"]
    assert _names(manual) == [taken.name, target.name]


def test_concurrent_labelled_backups_each_keep_a_copy(tmp_path: Path) -> None:
    db, connection = _wal_source(tmp_path)
    connection.close()
    manual = tmp_path / "share" / "manual"

    with ThreadPoolExecutor(max_workers=8) as pool:
        targets = list(pool.map(lambda _: labelled_backup(db, manual, "fix", NOW)[0], range(8)))

    expected = [_labelled_name(NOW + timedelta(seconds=second)) for second in range(8)]
    assert sorted(target.name for target in targets) == expected
    assert _names(manual) == expected
    for target in targets:
        assert _rows(target) == ["one", "two"]


def test_a_failed_labelled_backup_leaves_no_file_behind(tmp_path: Path) -> None:
    db = tmp_path / "state" / "orch.db"
    db.parent.mkdir()
    db.write_bytes(b"not a database" * 100)
    manual = tmp_path / "share" / "manual"

    with pytest.raises(sqlite3.DatabaseError):
        labelled_backup(db, manual, "fix", NOW)
    assert _names(manual) == []


@pytest.mark.parametrize("label", ["", "-x", ".x", "a/b", "../x", "a b", "x" * 65])
def test_labelled_backup_refuses_a_bad_label(tmp_path: Path, label: str) -> None:
    db, connection = _wal_source(tmp_path)
    connection.close()
    manual = tmp_path / "share" / "manual"

    with pytest.raises(BackupError, match="label"):
        labelled_backup(db, manual, label, NOW)
    assert not manual.exists()


def test_labelled_backup_refuses_a_directory_inside_the_databases(tmp_path: Path) -> None:
    db, connection = _wal_source(tmp_path)
    connection.close()

    with pytest.raises(BackupError, match="own directory"):
        labelled_backup(db, db.parent / "manual", "fix", NOW)
    assert not (db.parent / "manual").exists()


def test_cycle_prunes_labelled_backups_once_a_day(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"
    manual = dest.parent / "manual"
    names = _make(manual, *(timedelta(days=days) for days in range(3, 10)))
    errors: list[str] = []
    at = [NOW]
    cycle = CycleBackup(
        queue.path, dest, lambda *error: errors.append(error[2]), clock=lambda: at[0]
    )

    cycle()
    assert _names(manual) == sorted(names[:5])

    later = _make(manual, timedelta(days=20), timedelta(days=21))
    at[0] = NOW + timedelta(hours=23, minutes=59)
    cycle()
    assert _names(manual) == sorted([*names[:5], *later])

    at[0] = NOW + timedelta(hours=24)
    cycle()
    assert _names(manual) == sorted(names[:5])
    assert errors == []


def test_cycle_records_a_labelled_prune_failure_and_goes_on(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"
    dest.parent.mkdir(parents=True)
    (dest.parent / "manual").write_text("not a directory")

    assert _cycle(queue, dest, NOW) == ["labelled-prune:NotADirectoryError"]
    assert _dedupe_keys(dest) == ["t1:build"]


def test_db_backup_command_backs_up_and_prints_what_it_pruned(tmp_path: Path, capsys) -> None:
    db, connection = _wal_source(tmp_path)
    connection.close()
    manual = tmp_path / "share" / "manual"
    manual.mkdir(parents=True)
    old = [f"orch-2020010{day}T000000Z-old.db" for day in range(1, 7)]
    for name in old:
        (manual / name).write_bytes(b"")

    code = cli.main(["db-backup", "pre-fix", "--db", str(db), "--dir", str(manual)])

    assert code == 0
    [target] = [path for path in manual.iterdir() if path.name.endswith("-pre-fix.db")]
    assert _rows(target) == ["one", "two"]
    assert _names(manual) == sorted([target.name, *old[2:]])
    assert capsys.readouterr().out.splitlines() == [
        f"backed up {db} to {target}",
        f"pruned {manual / old[0]}",
        f"pruned {manual / old[1]}",
    ]


def test_db_backup_command_refuses_a_bad_label(tmp_path: Path, capsys) -> None:
    db, connection = _wal_source(tmp_path)
    connection.close()
    manual = tmp_path / "share" / "manual"

    assert cli.main(["db-backup", "../x", "--db", str(db), "--dir", str(manual)]) == 1
    assert capsys.readouterr().err.startswith("orch db-backup: ")
    assert not manual.exists()


def test_help_lists_db_backup(capsys) -> None:
    assert cli.main(["--help"]) == 0
    assert "db-backup <label> [--db PATH] [--dir PATH]" in capsys.readouterr().out


def test_backup_every_defaults_to_six_hours() -> None:
    assert backup_every({}) == 21600
    assert backup_every({"ORCH_DB_BACKUP_EVERY": ""}) == 21600
    assert backup_every({"ORCH_DB_BACKUP_EVERY": "0"}) == 0
    assert backup_every({"ORCH_DB_BACKUP_EVERY": "900"}) == 900


def _detail(db: Path, name: str, body: bytes, mtime: int) -> Path:
    path = db.parent / "job-detail" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.utime(path, (mtime, mtime))
    return path


def test_backup_skips_job_detail_files_whose_size_and_mtime_match(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"
    source = _detail(queue.path, "a.json", b'{"a": 1}', 1_700_000_000)
    backup(queue.path, dest)
    copied = dest.parent / "job-detail" / "a.json"
    assert copied.read_bytes() == b'{"a": 1}'
    assert int(copied.stat().st_mtime) == int(source.stat().st_mtime)

    copied.write_bytes(b'{"a": 9}')
    os.utime(copied, (1_700_000_000, 1_700_000_000))
    backup(queue.path, dest)

    assert copied.read_bytes() == b'{"a": 9}'


def test_backup_recopies_job_detail_files_whose_size_or_mtime_differ(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"
    _detail(queue.path, "a.json", b'{"a": 1}', 1_700_000_000)
    _detail(queue.path, "b.json", b'{"b": 1}', 1_700_000_000)
    backup(queue.path, dest)

    _detail(queue.path, "a.json", b'{"a": 22}', 1_700_000_000)
    _detail(queue.path, "b.json", b'{"b": 2}', 1_700_000_100)
    backup(queue.path, dest)

    assert (dest.parent / "job-detail" / "a.json").read_bytes() == b'{"a": 22}'
    assert (dest.parent / "job-detail" / "b.json").read_bytes() == b'{"b": 2}'


def test_retention_counts_gzipped_weekly_snapshots(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    weekly = tmp_path / "share" / "backup" / "weekly"
    weekly.mkdir(parents=True)
    for day in ("10-05", "10-12", "10-19"):
        (weekly / f"orch-2026-{day}.db.gz").write_bytes(b"")
    (weekly / "orch-2026-11-16.db.gz").write_bytes(b"")

    assert weekly_snapshot(queue.path, weekly, datetime(2026, 11, 16, 0, 5, tzinfo=ET)) == (
        weekly / "orch-2026-11-16.db.gz"
    )

    assert sorted(path.name for path in weekly.iterdir()) == [
        "orch-2026-10-19.db.gz",
        "orch-2026-11-16.db.gz",
    ]


def test_weekly_prune_deletes_a_compressed_snapshots_original_sidecars(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    weekly = tmp_path / "share" / "backup" / "weekly"
    first = weekly_snapshot(queue.path, weekly, datetime(2026, 10, 5, 15, tzinfo=UTC))
    with gzip.open(first.with_name(first.name + ".gz"), "wb") as handle:
        handle.write(first.read_bytes())
    first.unlink()
    for suffix in ("-wal", "-shm"):
        (weekly / f"{first.name}{suffix}").write_bytes(b"")

    weekly_snapshot(queue.path, weekly, datetime(2026, 11, 30, 15, tzinfo=UTC))

    assert _names(weekly) == ["orch-2026-11-30.db"]


def test_weekly_prune_deletes_old_orphan_sidecars(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    weekly = tmp_path / "weekly"
    weekly.mkdir()
    for name in ("orch-2026-09-28.db-wal", "orch-2026-11-23.db-shm", "orch-2026-11-23.db"):
        (weekly / name).write_bytes(b"")

    weekly_snapshot(queue.path, weekly, datetime(2026, 11, 30, 15, tzinfo=UTC))

    assert _names(weekly) == ["orch-2026-11-23.db", "orch-2026-11-23.db-shm", "orch-2026-11-30.db"]


def test_prune_counts_gzipped_labelled_backups(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    names = _make(manual, *(timedelta(days=days) for days in range(3, 10)))
    for name in names[3:]:
        (manual / name).rename(manual / f"{name}.gz")

    deleted = prune_labelled(manual, NOW)

    assert sorted(path.name for path in deleted) == sorted(f"{name}.gz" for name in names[5:])
    assert _names(manual) == sorted([*names[:3], *(f"{name}.gz" for name in names[3:5])])


def test_prune_snapshots_keeps_the_newest_five_and_recent_ones(tmp_path: Path) -> None:
    root = tmp_path / "backup"
    root.mkdir()
    old = [f"orch-202611{day:02d}T000000Z.db" for day in range(1, 10)]
    for name in old:
        (root / name).write_bytes(b"")
    kept_fixed = [
        "orch.db",
        "orch.db.tmp",
        "orch.db-wal",
        "orch.db-shm",
        "orch-notes.db",
        "notes-20200101.db",
        "orch-20200101T000000Z.db.tmp",
    ]
    for name in kept_fixed:
        (root / name).write_bytes(b"")
    (root / "weekly").mkdir()
    (root / "weekly" / "orch-2020-01-06.db").write_bytes(b"")
    (root / "manual").mkdir()
    (root / "job-detail").mkdir()
    for name in old[:2]:
        (root / f"{name}-wal").write_bytes(b"")

    deleted = prune_snapshots(tmp_path / "state" / "orch.db", root / "orch.db", NOW)

    assert sorted(path.name for path in deleted) == sorted(old[:4])
    assert _names(root) == sorted([*old[4:], *kept_fixed, "job-detail", "manual", "weekly"])
    assert _names(root / "weekly") == ["orch-2020-01-06.db"]


def test_prune_snapshots_reads_dated_names_in_several_shapes(tmp_path: Path) -> None:
    root = tmp_path / "backup"
    root.mkdir()
    shapes = [
        "orch-2026-10-01.db",
        "orch.db.20261002",
        "orch-20261003-120000.db.gz",
        "orch.db.bak-2026-10-04T12-00-00",
        "orch-pre-move-20261005T120000Z.db",
        "orch-2026-11-16.db",
        "orch-20261117T000000Z.db",
    ]
    for name in shapes:
        (root / name).write_bytes(b"")
    for name in shapes[:2]:
        (root / f"{name}-shm").write_bytes(b"")

    prune_snapshots(tmp_path / "state" / "orch.db", root / "orch.db", NOW)

    assert _names(root) == sorted(shapes[2:])


def test_prune_snapshots_never_deletes_the_rolling_backup(tmp_path: Path) -> None:
    root = tmp_path / "backup"
    root.mkdir()
    rolling = root / "orch-2020-01-01.db"
    rolling.write_bytes(b"")
    for day in range(1, 8):
        (root / f"orch-2026-10-{day:02d}.db").write_bytes(b"")

    prune_snapshots(tmp_path / "state" / "orch.db", rolling, NOW)

    assert rolling.exists()


def test_cycle_prunes_stale_root_snapshots_once_a_day(tmp_path: Path) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    dest = tmp_path / "share" / "backup" / "orch.db"
    dest.parent.mkdir(parents=True)
    stale = [f"orch-2026-10-{day:02d}.db" for day in range(1, 8)]
    for name in stale:
        (dest.parent / name).write_bytes(b"")

    assert _cycle(queue, dest, NOW) == []

    assert sorted(path.name for path in dest.parent.glob("orch-*.db")) == stale[2:]
    assert dest.exists()


def _sqlite(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE t (x)")
        connection.commit()
    return path


def test_cycle_never_prunes_the_databases_own_directory(tmp_path: Path) -> None:
    db = _sqlite(tmp_path / "orch-2026-10-01.db")
    for day in range(2, 7):
        _sqlite(tmp_path / f"orch-2026-10-{day:02d}.db")
    (tmp_path / "manual").mkdir()
    for day in range(1, 8):
        (tmp_path / "manual" / f"orch-202610{day:02d}T000000Z-fix.db").write_bytes(b"")
    errors: list[str] = []
    at = datetime(2026, 11, 30, tzinfo=UTC)

    CycleBackup(db, tmp_path / "orch.db", lambda *error: errors.append(error[2]), clock=lambda: at)()

    assert db.exists()
    assert len(list(tmp_path.glob("orch-2026-10-*.db"))) == 6
    assert len(list((tmp_path / "manual").iterdir())) == 7
    assert "snapshot-prune:BackupError" in errors
    assert "labelled-prune:BackupError" in errors


def test_prune_snapshots_keeps_five_real_backups_past_an_orphan_sidecar(tmp_path: Path) -> None:
    root = tmp_path / "backup"
    backups = [f"orch-2026-10-{day:02d}.db" for day in range(1, 6)]
    for name in backups:
        _sqlite(root / name)
    orphan = root / "orch-2026-10-06.db-wal"
    orphan.write_bytes(b"")

    deleted = prune_snapshots(tmp_path / "state" / "orch.db", root / "orch.db", NOW)

    assert deleted == [orphan]
    assert _names(root) == backups


def test_prune_deletes_a_compressed_backups_original_sidecars(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    manual.mkdir()
    names = [f"orch-202610{day:02d}T000000Z-before-update.db" for day in range(1, 7)]
    for name in names:
        (manual / name).write_bytes(b"")
    oldest = manual / names[0]
    oldest.rename(manual / f"{names[0]}.gz")
    for suffix in ("-wal", "-shm"):
        (manual / f"{names[0]}{suffix}").write_bytes(b"")

    prune_labelled(manual, datetime(2026, 11, 30, tzinfo=UTC))

    assert _names(manual) == names[1:]


def test_prune_deletes_old_orphan_labelled_sidecars(tmp_path: Path) -> None:
    manual = tmp_path / "manual"
    names = _make(manual, *(timedelta(days=days) for days in range(3, 8)))
    orphan = manual / f"{_labelled_name(NOW - timedelta(days=9))}-wal"
    orphan.write_bytes(b"")
    young = manual / f"{_labelled_name(NOW - timedelta(hours=1))}-shm"
    young.write_bytes(b"")

    prune_labelled(manual, NOW)

    assert _names(manual) == sorted([*names, young.name])


def test_prune_snapshots_deletes_a_compressed_copys_original_sidecars(tmp_path: Path) -> None:
    root = tmp_path / "backup"
    root.mkdir()
    names = [f"orch-2026-10-{day:02d}.db" for day in range(1, 7)]
    for name in names:
        (root / name).write_bytes(b"")
    (root / names[0]).rename(root / f"{names[0]}.gz")
    (root / f"{names[0]}-wal").write_bytes(b"")

    prune_snapshots(tmp_path / "state" / "orch.db", root / "orch.db", NOW)

    assert _names(root) == names[1:]


def test_restore_writes_saved_job_detail_over_a_same_size_same_mtime_file(
    tmp_path: Path,
) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    saved = tmp_path / "share" / "backup" / "orch.db"
    local = _detail(queue.path, "a.json", b'{"instruction": "right"}', 1_700_000_000)
    backup(queue.path, saved)
    queue.path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(f"{queue.path}{suffix}").unlink(missing_ok=True)
    _detail(queue.path, "a.json", b'{"instruction": "wrong"}', 1_700_000_000)

    restore(saved, queue.path)

    assert local.read_bytes() == b'{"instruction": "right"}'


def test_eval_report_names_gunzip_for_a_compressed_baseline(tmp_path: Path, capsys) -> None:
    _dispatcher, queue = _seeded(tmp_path)
    weekly = tmp_path / "share" / "backup" / "weekly"
    snapshot = weekly_snapshot(queue.path, weekly, datetime(2026, 11, 16, 0, 5, tzinfo=ET))
    compressed = snapshot.with_name(snapshot.name + ".gz")
    compressed.write_bytes(gzip.compress(snapshot.read_bytes()))
    snapshot.unlink()
    assert weekly_snapshot(queue.path, weekly, datetime(2026, 11, 17, tzinfo=ET)) == compressed
    capsys.readouterr()

    code = cli.main(["eval-report", "--db", str(queue.path), "--baseline", str(compressed)])

    assert code == 1
    assert f"gunzip -k {compressed}" in capsys.readouterr().err
SQLITE = b"SQLite format 3\x00"


@pytest.fixture(autouse=True)
def _scan_only_this_process(tmp_path_factory, monkeypatch) -> None:
    from lib import job_cleanup

    proc = tmp_path_factory.mktemp("proc")
    (proc / "self").symlink_to(f"/proc/{os.getpid()}")
    (proc / str(os.getpid())).symlink_to(f"/proc/{os.getpid()}")
    monkeypatch.setattr(job_cleanup, "PROC", proc)


def _db_file(path: Path, age: timedelta, body: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(SQLITE + body + path.name.encode())
    stamp = (NOW - age).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _unlabelled_layout(tmp_path: Path, rolling_age: timedelta = timedelta(hours=1)):
    state = tmp_path / "state"
    root = tmp_path / "backup"
    live = _db_file(state / "orch.db", timedelta(days=30))
    for suffix in ("-wal", "-shm", ".tmp"):
        _db_file(state / f"orch.db{suffix}", timedelta(days=30))
    rolling = _db_file(root / "orch.db", rolling_age)
    _db_file(root / "weekly" / "orch-2020-01-06.db", timedelta(days=900))
    _db_file(root / "manual" / "orch-20200101T000000Z-x.db", timedelta(days=900))
    return state, root, live, rolling


def _digests(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_unlabelled_keeps_newest_five_and_under_48h(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    old = [_db_file(state / f"orch.db.bak-{days}", timedelta(days=days)) for days in range(3, 11)]
    young = [_db_file(root / f"orch.db.pre-{hours}h", timedelta(hours=hours)) for hours in (1, 47)]
    old_in_root = [
        _db_file(root / f"pre-cursor-usage-{days}", timedelta(days=days)) for days in range(3, 9)
    ]

    removed, kept = prune_unlabelled([state, root], NOW, live=live, rolling=rolling)

    assert set(removed) == {*old[5:], *old_in_root[3:]}
    for path in [*old[:5], *young, *old_in_root[:3]]:
        assert path.exists(), path
        assert kept[path] in {"newest", "young"}
    assert kept[young[1]] == "young"
    for path in [*old[5:], *old_in_root[3:]]:
        assert not path.exists(), path


def test_unlabelled_age_is_the_newest_of_copy_wal_and_shm(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    copies = [_db_file(state / f"orch.db.bak-{days}", timedelta(days=days)) for days in range(3, 9)]
    _db_file(state / "orch.db.bak-8-wal", timedelta(hours=2))

    removed, kept = prune_unlabelled([state], NOW, live=live, rolling=rolling)

    assert set(removed) == {copies[4]}
    assert kept[copies[5]] in {"newest", "young"}


def test_unlabelled_never_touches_live_wal_shm_tmp_rolling(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    for days in range(3, 12):
        _db_file(state / f"orch.db.bak-{days}", timedelta(days=days))
        _db_file(root / f"orch.db.bak-{days}", timedelta(days=days))
    _db_file(root / "orch.db.tmp", timedelta(days=30))
    protected = [live, *(state / f"orch.db{s}" for s in ("-wal", "-shm", ".tmp")), rolling,
                 root / "orch.db.tmp"]
    before = {path: path.read_bytes() for path in protected}

    removed, kept = prune_unlabelled([state, root], NOW, live=live, rolling=rolling)

    assert removed
    assert {path: path.read_bytes() for path in protected} == before
    assert not set(removed) & set(protected)


def test_unlabelled_leaves_weekly_and_manual(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    _db_file(root / "weekly" / "orch.db.bak-old", timedelta(days=900))
    _db_file(root / "manual" / "orch.db.bak-old", timedelta(days=900))
    for days in range(3, 12):
        _db_file(root / f"orch.db.bak-{days}", timedelta(days=days))
    weekly, manual = _digests(root / "weekly"), _digests(root / "manual")

    prune_unlabelled([state, root], NOW, live=live, rolling=rolling)

    assert _digests(root / "weekly") == weekly
    assert _digests(root / "manual") == manual


def test_unlabelled_takes_wal_shm_with_copy(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    copies = [_db_file(state / f"orch.db.bak-{days}", timedelta(days=days)) for days in range(3, 10)]
    for copy in copies:
        for suffix in ("-wal", "-shm"):
            _db_file(copy.with_name(copy.name + suffix), timedelta(days=60))

    removed, _ = prune_unlabelled([state], NOW, live=live, rolling=rolling)

    assert set(removed) == set(copies[5:])
    for copy in copies[5:]:
        assert removed[copy] > 0
        assert not any(copy.with_name(copy.name + s).exists() for s in ("", "-wal", "-shm"))
    for copy in copies[:5]:
        assert all(copy.with_name(copy.name + s).exists() for s in ("", "-wal", "-shm"))


def test_unrecognised_name_kept_and_reported(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    odd = [
        _db_file(state / "orch.db.weird", timedelta(days=90)),
        _db_file(state / "orch.db.bak", timedelta(days=90)),
        _db_file(root / "orch-copy.db", timedelta(days=90)),
        _db_file(root / "orch.db.bak-x.lock", timedelta(days=90)),
    ]

    removed, kept = prune_unlabelled([state, root], NOW, live=live, rolling=rolling)

    assert removed == {}
    for path in odd:
        assert path.exists()
        assert kept[path] == "unrecognised"


def test_non_sqlite_match_kept(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    for days in range(3, 10):
        _db_file(state / f"orch.db.bak-{days}", timedelta(days=days))
    text = state / "orch.db.bak-notes"
    text.write_bytes(b"not a database at all")
    os.utime(text, ((NOW - timedelta(days=99)).timestamp(),) * 2)

    removed, kept = prune_unlabelled([state], NOW, live=live, rolling=rolling)

    assert text.exists()
    assert text not in removed
    assert kept[text] == "not-sqlite"


def test_hardlink_to_live_kept(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    for days in range(3, 10):
        _db_file(state / f"orch.db.bak-{days}", timedelta(days=days))
    linked = state / "orch.db.bak-linked"
    os.link(live, linked)
    rolling_link = root / "orch.db.pre-rolling"
    os.link(rolling, rolling_link)
    for days in range(3, 10):
        _db_file(root / f"orch.db.bak-{days}", timedelta(days=days))

    removed, kept = prune_unlabelled([state, root], NOW, live=live, rolling=rolling)

    assert linked.exists() and rolling_link.exists()
    assert kept[linked] == "live"
    assert kept[rolling_link] == "rolling"
    assert live.read_bytes().startswith(SQLITE)


def _stale_by_age(rolling: Path) -> None:
    os.utime(rolling, ((NOW - timedelta(hours=24, seconds=1)).timestamp(),) * 2)


def _replaced_by_directory(rolling: Path) -> None:
    rolling.unlink()
    rolling.mkdir()
    os.utime(rolling, (NOW.timestamp(),) * 2)


def _not_sqlite(rolling: Path) -> None:
    rolling.write_bytes(b"not a database at all")
    os.utime(rolling, (NOW.timestamp(),) * 2)


@pytest.mark.parametrize(
    "spoil", [_stale_by_age, Path.unlink, _replaced_by_directory, _not_sqlite]
)
def test_stale_rolling_backup_blocks_prune(tmp_path: Path, spoil) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    spoil(rolling)
    copies = [_db_file(state / f"orch.db.bak-{days}", timedelta(days=days)) for days in range(3, 12)]

    removed, kept = prune_unlabelled([state, root], NOW, live=live, rolling=rolling)

    assert removed == {}
    assert all(copy.exists() for copy in copies)
    assert {kept[copy] for copy in copies[5:]} == {"rolling-backup-stale"}


def _sqlite_copy(path: Path, age: timedelta) -> Path:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE t (x)")
        connection.execute("INSERT INTO t VALUES (1)")
        connection.commit()
    os.utime(path, ((NOW - age).timestamp(),) * 2)
    return path


def _hold_with_sqlite(copy: Path):
    connection = sqlite3.connect(f"{copy.resolve().as_uri()}?mode=ro", uri=True)
    assert connection.execute("SELECT x FROM t").fetchall() == [(1,)]
    return connection


def _hold_its_wal(copy: Path):
    wal = copy.with_name(copy.name + "-wal")
    _db_file(wal, timedelta(days=60))
    return open(wal, "rb")


@pytest.mark.parametrize("hold", [_hold_with_sqlite, _hold_its_wal])
def test_unlabelled_keeps_a_copy_held_open(tmp_path: Path, hold) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    copies = [_sqlite_copy(state / f"orch.db.bak-{days}", timedelta(days=days)) for days in range(3, 10)]
    held = copies[-1]

    with closing(hold(held)):
        held_files = sorted(state.glob(held.name + "*"))
        removed, kept = prune_unlabelled([state], NOW, live=live, rolling=rolling)

    assert set(removed) == {copies[5]}
    assert kept[held] == "held-open"
    assert all(path.exists() for path in held_files)


def test_unlabelled_holding_one_copy_keeps_no_other_copy_sharing_its_prefix(
    tmp_path: Path,
) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    for index in range(5):
        _sqlite_copy(state / f"orch.db.bak-new-{index}", timedelta(hours=80 + index))
    extra = _sqlite_copy(state / "orch.db.bak-20260901-extra", timedelta(hours=85))
    unopened = _sqlite_copy(state / "orch.db.bak-20260901", timedelta(hours=86))

    with closing(_hold_with_sqlite(extra)):
        removed, kept = prune_unlabelled([state], NOW, live=live, rolling=rolling)

    assert set(removed) == {unopened}
    assert not unopened.exists()
    assert kept[extra] == "held-open"
    assert extra.exists()


def test_unlabelled_removes_nothing_when_the_held_scan_fails(tmp_path: Path, monkeypatch) -> None:
    from lib import job_cleanup

    monkeypatch.setattr(job_cleanup, "jobs_held_open", lambda directory: None)
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    copies = [_db_file(state / f"orch.db.bak-{days}", timedelta(days=days)) for days in range(3, 10)]

    removed, kept = prune_unlabelled([state], NOW, live=live, rolling=rolling)

    assert removed == {}
    assert all(copy.exists() for copy in copies)
    assert {kept[copy] for copy in copies[5:]} == {"held-scan-failed"}


def test_unlabelled_dry_run_deletes_nothing(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)
    for days in range(3, 12):
        _db_file(state / f"orch.db.bak-{days}", timedelta(days=days))
        _db_file(root / f"orch.db.pre-{days}", timedelta(days=days))
    before = _digests(tmp_path)

    dry, dry_kept = prune_unlabelled([state, root], NOW, live=live, rolling=rolling, dry_run=True)

    assert _digests(tmp_path) == before
    assert len(dry) == 8
    real, real_kept = prune_unlabelled([state, root], NOW, live=live, rolling=rolling)
    assert real == dry
    assert real_kept == dry_kept


def test_unlabelled_of_a_missing_directory_removes_nothing(tmp_path: Path) -> None:
    state, root, live, rolling = _unlabelled_layout(tmp_path)

    assert prune_unlabelled([tmp_path / "absent"], NOW, live=live, rolling=rolling) == ({}, {})


def test_unlabelled_policy_no_looser_than_labelled() -> None:
    from lib import state_backup

    assert state_backup.KEEP_LABELLED == 5
    assert state_backup.LABELLED_MIN_AGE == timedelta(hours=48)
