import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest

from lib import report_measures

NOW = 1_800_000_000.0
DAY = 86400


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE job_telemetry (finished_at REAL, elapsed_seconds REAL, parent_job_id TEXT)"
        )
        yield connection


def test_capacity_counts_only_top_level_jobs_finished_in_each_window(db: sqlite3.Connection) -> None:
    db.executemany(
        "INSERT INTO job_telemetry VALUES (?, ?, ?)",
        [
            (NOW, 3600, None),
            (NOW - 7 * DAY, 7200, None),
            (NOW - 10 * DAY, 3600, None),
            (NOW - 28 * DAY, 3600, None),
            (NOW - 28 * DAY - 1, 3600, None),
            (NOW + 1, 3600, None),
            (NOW, 3600, "parent"),
            (None, 3600, None),
            (NOW, None, None),
            (NOW, "unknown", None),
        ],
    )
    assert report_measures.measures(db, NOW, total_slots=4)["capacity"] == {
        "last_7_days": {
            "since": NOW - 7 * DAY,
            "busy_share": 0.0045,
            "slot_hours_used": 3.0,
            "slot_hours_available": 672.0,
            "jobs_timed": 2,
        },
        "last_28_days": {
            "since": NOW - 28 * DAY,
            "busy_share": 0.0019,
            "slot_hours_used": 5.0,
            "slot_hours_available": 2688.0,
            "jobs_timed": 4,
        },
    }


@pytest.mark.parametrize(("seconds", "share", "hours"), [(8 * DAY, 1.0, 192), (-3600, 0.0, -1), (100, 0.0002, 0)])
def test_capacity_clamps_only_the_share_and_uses_unrounded_seconds(
    db: sqlite3.Connection, seconds: int, share: float, hours: int
) -> None:
    db.execute("INSERT INTO job_telemetry VALUES (?, ?, NULL)", (NOW, seconds))
    week = report_measures.measures(db, NOW, total_slots=1)["capacity"]["last_7_days"]
    assert week["busy_share"] == share
    assert week["slot_hours_used"] == hours


def test_capacity_keeps_timed_hours_without_a_slot_count(db: sqlite3.Connection) -> None:
    db.execute("INSERT INTO job_telemetry VALUES (?, 4400, NULL)", (NOW,))
    for kwargs in ({}, {"total_slots": 0}, {"total_slots": -1}):
        for window in report_measures.measures(db, NOW, **kwargs)["capacity"].values():
            assert window["busy_share"] == window["slot_hours_available"] == "unknown"
            assert window["slot_hours_used"] == 1.2
            assert window["jobs_timed"] == 1


def test_capacity_without_timed_jobs_is_unknown(db: sqlite3.Connection) -> None:
    week = report_measures.measures(db, NOW, total_slots=2)["capacity"]["last_7_days"]
    assert week["busy_share"] == "unknown"
    assert week["jobs_timed"] == week["slot_hours_used"] == 0
    assert week["slot_hours_available"] == 336


def test_capacity_on_legacy_databases() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        assert report_measures.measures(connection, NOW)["capacity"]["last_7_days"]["busy_share"] == "unknown"
        connection.execute("CREATE TABLE job_telemetry (elapsed_seconds REAL, finished_at TEXT)")
        connection.execute("INSERT INTO job_telemetry VALUES (3600, datetime(?, 'unixepoch'))", (NOW,))
        week = report_measures.measures(connection, NOW, total_slots=1)["capacity"]["last_7_days"]
        assert week["jobs_timed"] == 1
        assert week["busy_share"] == 0.006
