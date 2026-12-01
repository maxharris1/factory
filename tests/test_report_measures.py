import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import report_measures
from tests.test_ci_board import HEAD, Board, check, pr
from tests.test_ci_board import REPO as BOARD_REPO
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


def _job(
    db: sqlite3.Connection,
    ticket: str,
    job: str,
    run: str,
    queued: float | None,
    started: float | None,
    completed: float | None,
    conclusion: str | None = "success",
    repo: str = REPO,
) -> None:
    db.execute(
        "INSERT INTO ci_job_history (repo, job_id, ticket_id, head, run_id, queued_at, started_at, "
        "completed_at, conclusion, seen_at) VALUES (?, ?, ?, 'head', ?, ?, ?, ?, ?, ?)",
        (repo, job, ticket, run, queued, started, completed, conclusion, NOW),
    )


def _ci(db: sqlite3.Connection) -> dict:
    return report_measures.measures(db, NOW)["ci"]


def _seed_ci(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - 20 * DAY))
    _moves(db, "2", ("building", NOW - 20 * DAY))
    start = NOW - DAY
    _job(db, "1", "a", "r1", start, start + 60, start + 600)
    _job(db, "1", "b", "r1", start, start + 300, start + 900, "failure")
    _job(db, "1", "f", "r1", None, start + 400, start + 1000, "cancelled")
    old = NOW - 10 * DAY
    _job(db, "1", "c", "r2", old, old + 1200, old + 2000, "timed_out")
    recent = NOW - 2 * DAY
    _job(db, "2", "d", "r3", recent, recent + 30, recent + 100)
    _job(db, "2", "e", "r3", None, recent, recent + 50, "cancelled")


def test_ci_with_data_exact_percentiles(db: sqlite3.Connection) -> None:
    _seed_ci(db)
    ci = _ci(db)
    assert ci["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "runner_waits": 3,
        "runner_wait_p50_seconds": 60,
        "runner_wait_p90_seconds": 252,
        "red_runs": 2,
        "excluded": 0,
    }
    assert ci["last_28_days"] == {
        "since": NOW - 28 * DAY,
        "runner_waits": 4,
        "runner_wait_p50_seconds": 180,
        "runner_wait_p90_seconds": 930,
        "red_runs": 3,
        "excluded": 0,
    }


def test_ci_places_a_wait_by_start_and_a_red_run_by_completion(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - 20 * DAY))
    edge = NOW - 7 * DAY
    _job(db, "1", "a", "r1", edge - 200, edge - 100, edge + 100, "failure")
    ci = _ci(db)
    assert ci["last_7_days"] == {
        "since": edge,
        "runner_waits": 0,
        "runner_wait_p50_seconds": "unknown",
        "runner_wait_p90_seconds": "unknown",
        "red_runs": 1,
        "excluded": 0,
    }
    assert ci["last_28_days"]["runner_waits"] == 1
    assert ci["last_28_days"]["runner_wait_p50_seconds"] == 100


def test_ci_with_no_data_is_unknown(db: sqlite3.Connection) -> None:
    ci = _ci(db)
    for name, span in (("last_7_days", 7 * DAY), ("last_28_days", 28 * DAY)):
        assert ci[name] == {
            "since": NOW - span,
            "runner_waits": "unknown",
            "runner_wait_p50_seconds": "unknown",
            "runner_wait_p90_seconds": "unknown",
            "red_runs": "unknown",
            "excluded": 0,
        }


def test_ci_with_jobs_and_none_red_reads_zero_red_runs(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - 20 * DAY))
    start = NOW - DAY
    _job(db, "1", "a", "r1", start, start + 120, start + 600)
    _job(db, "1", "b", "r1", None, start + 200, start + 700, "skipped")
    ci = _ci(db)
    assert ci["last_7_days"]["red_runs"] == 0
    assert ci["last_7_days"]["runner_waits"] == 1
    assert ci["last_7_days"]["runner_wait_p50_seconds"] == 120
    assert ci["last_28_days"]["red_runs"] == 0


def test_ci_excludes_ticket_without_transitions(db: sqlite3.Connection) -> None:
    _seed_ci(db)
    before = _ci(db)
    _job(db, "1", "g", "r9", None, NOW - DAY, NOW - DAY + 10, repo="MaxHarris1/Factory")
    recent = NOW - 3 * DAY
    _job(db, "9", "x", "r10", recent - 5000, recent, recent + 60, "failure")
    old = NOW - 10 * DAY
    _job(db, "10", "y", "r11", old - 7000, old, old + 60, "failure")
    after = _ci(db)
    assert after["last_7_days"] == {**before["last_7_days"], "excluded": 1}
    assert after["last_28_days"] == {**before["last_28_days"], "excluded": 2}


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_ci_window_with_only_an_excluded_ticket_counts_no_wait_and_no_red_run(
    db: sqlite3.Connection, conclusion: str
) -> None:
    _job(db, "9", "x", "r1", NOW - 3 * DAY - 60, NOW - 3 * DAY, NOW - 3 * DAY + 60, conclusion)
    assert _ci(db)["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "runner_waits": 0,
        "runner_wait_p50_seconds": "unknown",
        "runner_wait_p90_seconds": "unknown",
        "red_runs": 0,
        "excluded": 1,
    }


def test_a_job_with_no_lifecycle_stamp_is_placed_by_when_it_was_seen(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - 20 * DAY))
    _job(db, "1", "a", "r1", None, None, None, None)
    _job(db, "2", "b", "r2", None, None, None, None)
    db.execute("UPDATE ci_job_history SET seen_at = ? WHERE job_id = 'b'", (NOW - 10 * DAY,))
    ci = _ci(db)
    week = {key: ci["last_7_days"][key] for key in ("runner_waits", "red_runs", "excluded")}
    month = {key: ci["last_28_days"][key] for key in ("runner_waits", "red_runs", "excluded")}
    assert week == {"runner_waits": 0, "red_runs": 0, "excluded": 0}
    assert month == {"runner_waits": 0, "red_runs": 0, "excluded": 1}


def test_a_stamped_job_is_never_placed_by_when_it_was_seen(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - 20 * DAY))
    old = NOW - 10 * DAY
    _job(db, "1", "a", "r1", old, old + 60, old + 120, "failure")
    assert _ci(db)["last_7_days"]["red_runs"] == "unknown"
    assert _ci(db)["last_7_days"]["runner_waits"] == "unknown"


def _board_ci(board: Board) -> list[tuple[object, object, object]]:
    with board.queue.connect() as connection:
        ci = report_measures.measures(connection, board.now[0])["ci"]
    return [(ci[name]["runner_waits"], ci[name]["red_runs"], ci[name]["excluded"]) for name in ci]


def test_the_writers_green_job_on_a_ticket_without_transitions_reads_zero_red_runs(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1")
    board.cycle(pr("1", HEAD, check("pytest", "completed", "success", started=930, completed=960)))
    with board.queue.connect() as connection:
        connection.execute("DELETE FROM ticket_transitions")
    assert _board_ci(board) == [(0, 0, 1), (0, 0, 1)]


def test_the_writers_queued_jobs_count_before_they_start(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.track("1", "2")
    board.cycle(
        pr("1", HEAD, check("pytest", "queued", job="1")),
        pr("2", HEAD, check("pytest", "queued", job="2")),
    )
    with board.queue.connect() as connection:
        connection.execute("DELETE FROM ticket_transitions")
        _moves(connection, "1", ("building", board.now[0] - DAY), repo=BOARD_REPO)
        stamps = connection.execute(
            "SELECT queued_at, started_at, completed_at FROM ci_job_history"
        ).fetchall()
    assert [tuple(row) for row in stamps] == [(None, None, None), (None, None, None)]
    assert _board_ci(board) == [(0, 0, 1), (0, 0, 1)]


def test_ci_on_an_old_database_without_the_history_reads_unknown() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        ci = report_measures.measures(connection, NOW)["ci"]
    assert ci["last_7_days"]["red_runs"] == "unknown"
    assert ci["last_28_days"]["runner_waits"] == "unknown"
