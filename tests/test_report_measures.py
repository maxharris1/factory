import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import report_measures
from tests.test_dashboard import make_db

NOW = 1_800_000_000.0
DAY = 86400.0
REPO = "maxharris1/factory"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "state.sqlite3"
    make_db(path)
    with closing(sqlite3.connect(path)) as connection:
        yield connection


def _moves(db: sqlite3.Connection, ticket: str, *moves: tuple[str, float | str], repo: str = REPO) -> None:
    for to_state, at in moves:
        db.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, ?, NULL, ?, ?, 'test')",
            (repo, ticket, to_state, at),
        )


def _now_in(db: sqlite3.Connection, ticket: str, state: str, repo: str = REPO) -> None:
    db.execute(
        "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', 0)",
        (repo, ticket),
    )
    db.execute(
        "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, ?)",
        (repo, ticket, state),
    )


def _handled(db: sqlite3.Connection, ticket: str, at: float, repo: str = REPO) -> None:
    db.execute(
        "INSERT INTO handled_times (repo, ticket_id, comment_id, handled_at) VALUES (?, ?, ?, ?)",
        (repo, ticket, f"c-{ticket}-{at}", at),
    )


def _wait(db: sqlite3.Connection) -> dict:
    return report_measures.measures(db, NOW)["wait_on_approver"]


def _seed_data(db: sqlite3.Connection) -> None:
    start = NOW - DAY
    _moves(db, "1", ("waiting-max", start), ("building", start + 600))
    _moves(db, "2", ("awaiting-ok", start), ("building", start + 1800))
    _moves(db, "3", ("capped", start), ("blocked", start + 1000), ("ready", start + 3600))
    _moves(db, "4", ("building", NOW - 6000), ("waiting-max", NOW - 5000))
    _now_in(db, "4", "waiting-max")
    _moves(db, "5", ("blocked", NOW - 900))
    _now_in(db, "5", "blocked")


def test_wait_with_data_exact_percentiles(db: sqlite3.Connection) -> None:
    _seed_data(db)
    wait = _wait(db)
    for name, span in (("last_7_days", 7 * DAY), ("last_28_days", 28 * DAY)):
        assert wait[name] == {
            "since": NOW - span,
            "tickets": 3,
            "p50_seconds": 1800,
            "p90_seconds": 3240,
            "excluded": 0,
        }
    assert wait["waiting_now"] == {"count": 2, "oldest_seconds": 5000, "excluded": 0}


def test_wait_sums_episodes_that_ended_in_window(db: sqlite3.Connection) -> None:
    _moves(
        db,
        "1",
        ("waiting-max", NOW - 10 * DAY - 100),
        ("blocked", NOW - 10 * DAY),
        ("ready", NOW - 2 * DAY),
    )
    _moves(db, "2", ("stuck", NOW - 3 * DAY), ("waiting-external", NOW - 2 * DAY), ("ready", NOW - DAY))
    wait = _wait(db)
    assert wait["last_7_days"]["tickets"] == 1
    assert wait["last_7_days"]["p50_seconds"] == 8 * DAY
    assert wait["last_28_days"]["tickets"] == 1
    assert wait["last_28_days"]["p50_seconds"] == 8 * DAY + 100
    assert wait["last_28_days"]["p90_seconds"] == 8 * DAY + 100


def test_wait_with_no_data_is_unknown(db: sqlite3.Connection) -> None:
    wait = _wait(db)
    for name in ("last_7_days", "last_28_days"):
        assert wait[name]["tickets"] == 0
        assert wait[name]["excluded"] == 0
        assert wait[name]["p50_seconds"] == "unknown"
        assert wait[name]["p90_seconds"] == "unknown"
    assert wait["waiting_now"] == {"count": 0, "oldest_seconds": "unknown", "excluded": 0}


def test_a_window_with_no_ended_wait_is_unknown(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("waiting-max", NOW - 10 * DAY - 60), ("ready", NOW - 10 * DAY))
    wait = _wait(db)
    assert wait["last_7_days"]["p50_seconds"] == "unknown"
    assert wait["last_7_days"]["p90_seconds"] == "unknown"
    assert wait["last_28_days"]["p50_seconds"] == 60
    assert wait["last_28_days"]["p90_seconds"] == 60


def test_wait_excludes_ticket_without_transitions(db: sqlite3.Connection) -> None:
    _seed_data(db)
    before = _wait(db)
    _handled(db, "1", NOW - 3 * DAY, repo="MaxHarris1/Factory")
    _handled(db, "9", NOW - 3 * DAY)
    _now_in(db, "9", "waiting-max")
    _handled(db, "10", NOW - 10 * DAY)
    after = _wait(db)
    assert after["last_7_days"] == {**before["last_7_days"], "excluded": 1}
    assert after["last_28_days"] == {**before["last_28_days"], "excluded": 2}
    assert after["waiting_now"] == {
        "count": before["waiting_now"]["count"] + 1,
        "oldest_seconds": before["waiting_now"]["oldest_seconds"],
        "excluded": 1,
    }


def test_an_old_database_without_the_tables_reads_unknown() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        wait = report_measures.measures(connection, NOW)["wait_on_approver"]
    assert wait["waiting_now"] == {"count": 0, "oldest_seconds": "unknown", "excluded": 0}
    assert wait["last_28_days"]["p50_seconds"] == "unknown"


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def test_datetime_stamps_read_as_the_same_instants(db: sqlite3.Connection) -> None:
    _seed_data(db)
    _handled(db, "9", NOW - 3 * DAY)
    expected = _wait(db)
    db.execute("UPDATE ticket_transitions SET at = datetime(at, 'unixepoch')")
    db.execute("UPDATE handled_times SET handled_at = datetime(handled_at, 'unixepoch')")
    assert _wait(db) == expected


def test_mixed_stamps_order_transitions_by_instant(db: sqlite3.Connection) -> None:
    start = NOW - DAY
    _moves(db, "1", ("waiting-max", _stamp(start)), ("building", start + 600))
    wait = _wait(db)
    assert wait["last_7_days"]["tickets"] == 1
    assert wait["last_7_days"]["p50_seconds"] == 600
    assert wait["waiting_now"]["count"] == 0


def test_a_datetime_handled_stamp_counts_as_excluded(db: sqlite3.Connection) -> None:
    db.execute(
        "INSERT INTO handled_times VALUES (?, '42', 'comment-42', datetime(?, 'unixepoch'))",
        (REPO, int(NOW) - 1),
    )
    assert _wait(db)["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "tickets": 0,
        "p50_seconds": "unknown",
        "p90_seconds": "unknown",
        "excluded": 1,
    }
