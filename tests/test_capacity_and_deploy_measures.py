import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest

from lib import report_measures
from lib.queue import ensure_deploy_events_table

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


@pytest.fixture
def landings(db: sqlite3.Connection) -> sqlite3.Connection:
    db.execute(
        "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, to_state TEXT, at REAL)"
    )
    db.executemany(
        "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, ?, ?, ?)",
        [
            ("org/factory", "1", "merged", NOW - 360),
            ("org/factory", "1", "done", NOW - 30),
            ("org/factory", "2", "merged", NOW - 300),
            ("org/factory", "3", "merged", NOW - 7 * DAY),
            ("org/factory", "4", "merged", NOW - 28 * DAY),
            ("org/factory", "5", "merged", NOW - 28 * DAY - 1),
            ("org/other", "6", "merged", NOW - 300),
        ],
    )
    return db


def test_landing_to_prod_matches_each_ticket_to_its_first_deploy(landings: sqlite3.Connection) -> None:
    ensure_deploy_events_table(landings)
    landings.executemany(
        "INSERT INTO deploy_events (repo, new_sha, deployed_at) VALUES (?, 'sha', ?)",
        [
            ("Org/Factory", NOW),
            ("Org/Factory", NOW - 240),
            ("org/app", NOW - 270),
            ("Org/Factory", NOW - 7 * DAY + 300),
            ("Org/Factory", NOW - 28 * DAY + 600),
            ("Org/Factory", NOW - 29 * DAY),
        ],
    )
    assert report_measures.measures(landings, NOW)["landing_to_prod"] == {
        "last_7_days": {
            "since": NOW - 7 * DAY,
            "deploys": 3,
            "p50_seconds": 120,
            "p90_seconds": 264,
            "excluded": 0,
        },
        "last_28_days": {
            "since": NOW - 28 * DAY,
            "deploys": 4,
            "p50_seconds": 210,
            "p90_seconds": 510,
            "excluded": 0,
        },
    }


def test_landing_to_prod_excludes_merges_outside_deploy_history(landings: sqlite3.Connection) -> None:
    ensure_deploy_events_table(landings)
    landings.executemany(
        "INSERT INTO deploy_events (repo, new_sha, deployed_at) VALUES ('org/factory', 'sha', ?)",
        [(NOW - 360,), (NOW + 1,)],
    )
    assert report_measures.measures(landings, NOW)["landing_to_prod"]["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "deploys": 1,
        "p50_seconds": 0,
        "p90_seconds": 0,
        "excluded": 2,
    }


@pytest.mark.parametrize("columns", [None, "repo TEXT", "deployed_at REAL"])
def test_landing_to_prod_on_legacy_databases(landings: sqlite3.Connection, columns: str | None) -> None:
    if columns:
        landings.execute(f"CREATE TABLE deploy_events ({columns})")
    landings.execute("PRAGMA query_only = ON")
    result = report_measures.measures(landings, NOW)["landing_to_prod"]
    for name, days in (("last_7_days", 7), ("last_28_days", 28)):
        assert result[name] == {
            "since": NOW - days * DAY,
            "deploys": 0,
            "p50_seconds": "unknown",
            "p90_seconds": "unknown",
            "excluded": 0,
        }
