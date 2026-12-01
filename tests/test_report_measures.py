import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import report_measures, telemetry
from lib.schema import AUT0_REPO
from tests.test_dashboard import add_job, make_db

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


def _flow(db: sqlite3.Connection) -> dict:
    return report_measures.measures(db, NOW)["flow"]


def _ticket_state(db: sqlite3.Connection, ticket: str, state: str, repo: str = REPO) -> None:
    db.execute(
        "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, ?)",
        (repo, ticket, state),
    )


def _job_telemetry(
    db: sqlite3.Connection,
    job_id: str,
    ticket: str,
    elapsed: float | None,
    *,
    repo: str = REPO,
) -> None:
    telemetry.ensure_table(db)
    add_job(db, job_id, repo=repo, ticket_id=ticket, state="done")
    if elapsed is None:
        return
    db.execute(
        "INSERT INTO job_telemetry ("
        "job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, "
        "events, turns, tool_calls, files_touched, commands, test_runs, "
        "tokens_in, tokens_cached, tokens_out, steps"
        ") VALUES (?, 'claude-bot', 'claude', ?, ?, ?, ?, 0, 0, '{}', 0, 0, 0, 0, 0, 0, '[]')",
        (job_id, repo, NOW - 100, NOW, elapsed),
    )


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


def _seed_flow(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - 2 * DAY), ("merged", NOW - 2 * DAY + 1000))
    _job_telemetry(db, "j-1a", "1", 300.0)
    _job_telemetry(db, "j-1b", "1", 200.0)

    _moves(db, "2", ("building", NOW - 3 * DAY), ("done", NOW - 3 * DAY + 1000))
    _job_telemetry(db, "j-2", "2", 1400.0)

    _moves(
        db,
        "3",
        ("building", NOW - DAY),
        ("handed-off", NOW - DAY + 3000),
        repo=AUT0_REPO,
    )
    _job_telemetry(db, "j-3", "3", 1000.0, repo=AUT0_REPO)

    _moves(db, "4", ("building", NOW - DAY), ("handed-off", NOW - DAY + 1000))
    _job_telemetry(db, "j-4", "4", 500.0)

    _moves(
        db,
        "5",
        ("building", NOW - 10 * DAY),
        ("merged", NOW - 10 * DAY + 1000),
        ("done", NOW - 2 * DAY),
    )
    _job_telemetry(db, "j-5", "5", 100.0)


def test_flow_with_data_exact_median_and_windows(db: sqlite3.Connection) -> None:
    _seed_flow(db)
    flow = _flow(db)
    assert flow["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "tickets": 3,
        "working_share_p50": 0.5,
        "excluded": 0,
        "unmeasured": 0,
    }
    assert flow["last_28_days"] == {
        "since": NOW - 28 * DAY,
        "tickets": 4,
        "working_share_p50": 0.4167,
        "excluded": 0,
        "unmeasured": 0,
    }


def test_flow_does_not_cap_working_share_above_one(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - DAY), ("merged", NOW - DAY + 1000))
    _job_telemetry(db, "j-1a", "1", 900.0)
    _job_telemetry(db, "j-1b", "1", 600.0)
    assert _flow(db)["last_7_days"]["working_share_p50"] == 1.5


def test_flow_with_no_data_is_unknown(db: sqlite3.Connection) -> None:
    flow = _flow(db)
    for name, span in (("last_7_days", 7 * DAY), ("last_28_days", 28 * DAY)):
        assert flow[name] == {
            "since": NOW - span,
            "tickets": 0,
            "working_share_p50": "unknown",
            "excluded": 0,
            "unmeasured": 0,
        }


def test_flow_old_database_without_tables_reads_unknown() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        flow = report_measures.measures(connection, NOW)["flow"]
    for name, span in (("last_7_days", 7 * DAY), ("last_28_days", 28 * DAY)):
        assert flow[name] == {
            "since": NOW - span,
            "tickets": 0,
            "working_share_p50": "unknown",
            "excluded": 0,
            "unmeasured": 0,
        }


def test_flow_window_with_no_shipped_tickets_is_unknown(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - 10 * DAY), ("merged", NOW - 10 * DAY + 1000))
    _job_telemetry(db, "j-1", "1", 400.0)
    flow = _flow(db)
    assert flow["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "tickets": 0,
        "working_share_p50": "unknown",
        "excluded": 0,
        "unmeasured": 0,
    }
    assert flow["last_28_days"] == {
        "since": NOW - 28 * DAY,
        "tickets": 1,
        "working_share_p50": 0.4,
        "excluded": 0,
        "unmeasured": 0,
    }


def test_flow_excludes_shipped_tickets_without_transitions(db: sqlite3.Connection) -> None:
    _seed_flow(db)
    before = _flow(db)

    _ticket_state(db, "1", "merged", repo="MaxHarris1/Factory")
    _handled(db, "1", NOW - 3 * DAY, repo="MaxHarris1/Factory")

    _ticket_state(db, "9", "merged")
    _handled(db, "9", NOW - 3 * DAY)

    _ticket_state(db, "10", "done")
    _handled(db, "10", NOW - 10 * DAY)

    _ticket_state(db, "11", "handed-off", repo=AUT0_REPO)
    _handled(db, "11", NOW - 2 * DAY, repo=AUT0_REPO)

    _ticket_state(db, "12", "building")
    _handled(db, "12", NOW - 2 * DAY)

    _ticket_state(db, "13", "handed-off")
    _handled(db, "13", NOW - 2 * DAY)

    after = _flow(db)
    assert after["last_7_days"] == {**before["last_7_days"], "excluded": 2}
    assert after["last_28_days"] == {**before["last_28_days"], "excluded": 3}


def test_flow_datetime_stamps_match_epoch_stamps(db: sqlite3.Connection) -> None:
    _seed_flow(db)
    _ticket_state(db, "9", "merged")
    _handled(db, "9", NOW - 3 * DAY)
    expected = _flow(db)
    db.execute("UPDATE ticket_transitions SET at = datetime(at, 'unixepoch')")
    db.execute("UPDATE handled_times SET handled_at = datetime(handled_at, 'unixepoch')")
    assert _flow(db) == expected


def test_flow_counts_unmeasured_shipped_tickets(db: sqlite3.Connection) -> None:
    _seed_flow(db)
    before = _flow(db)

    _moves(db, "20", ("building", NOW - 2 * DAY), ("merged", NOW - 2 * DAY + 1000))
    _job_telemetry(db, "j-20", "20", None)

    _moves(db, "21", ("building", NOW - 2 * DAY), ("done", NOW - 2 * DAY + 1000))

    _moves(db, "22", ("merged", NOW - 2 * DAY))
    _job_telemetry(db, "j-22", "22", 50.0)

    _moves(db, "23", ("building", NOW - 10 * DAY), ("merged", NOW - 10 * DAY + 1000))

    after = _flow(db)
    assert after["last_7_days"] == {**before["last_7_days"], "unmeasured": 3}
    assert after["last_28_days"] == {**before["last_28_days"], "unmeasured": 4}


def test_flow_window_with_only_unmeasured_tickets_is_unknown(db: sqlite3.Connection) -> None:
    _moves(db, "20", ("building", NOW - 2 * DAY), ("merged", NOW - 2 * DAY + 1000))
    _moves(db, "21", ("merged", NOW - DAY))
    assert _flow(db)["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "tickets": 0,
        "working_share_p50": "unknown",
        "excluded": 0,
        "unmeasured": 2,
    }


def test_flow_zero_elapsed_telemetry_is_measured(db: sqlite3.Connection) -> None:
    _moves(db, "1", ("building", NOW - DAY), ("merged", NOW - DAY + 1000))
    _job_telemetry(db, "j-1", "1", 0.0)
    assert _flow(db)["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "tickets": 1,
        "working_share_p50": 0.0,
        "excluded": 0,
        "unmeasured": 0,
    }


def test_flow_tolerates_job_telemetry_missing_elapsed_seconds(db: sqlite3.Connection) -> None:
    db.execute("DROP TABLE IF EXISTS job_telemetry")
    db.execute("CREATE TABLE job_telemetry (job_id TEXT, updated_at REAL)")
    _moves(db, "1", ("building", NOW - DAY), ("merged", NOW - DAY + 1000))
    add_job(db, "j-1", repo=REPO, ticket_id="1", state="done")
    db.execute("INSERT INTO job_telemetry VALUES ('j-1', ?)", (NOW,))
    _ticket_state(db, "9", "merged")
    _handled(db, "9", NOW - DAY)
    flow = _flow(db)
    for name, span in (("last_7_days", 7 * DAY), ("last_28_days", 28 * DAY)):
        assert flow[name] == {
            "since": NOW - span,
            "tickets": 0,
            "working_share_p50": "unknown",
            "excluded": 1,
            "unmeasured": 1,
        }


@pytest.mark.parametrize(
    ("table", "ddl"),
    [
        ("job_telemetry", "CREATE TABLE job_telemetry (elapsed_seconds REAL)"),
        ("jobs", "CREATE TABLE jobs (id TEXT, repo TEXT)"),
    ],
)
def test_flow_tolerates_working_tables_missing_join_columns(
    db: sqlite3.Connection, table: str, ddl: str
) -> None:
    telemetry.ensure_table(db)
    db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute(ddl)
    _moves(db, "1", ("building", NOW - DAY), ("merged", NOW - DAY + 1000))
    assert _flow(db)["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "tickets": 0,
        "working_share_p50": "unknown",
        "excluded": 0,
        "unmeasured": 1,
    }


def test_measures_tolerates_ticket_state_missing_workflow_state(db: sqlite3.Connection) -> None:
    db.execute("DROP TABLE ticket_state")
    db.execute("CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, stuck INTEGER)")
    db.execute(
        "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, '1', 'github', 0)",
        (REPO,),
    )
    db.execute("INSERT INTO ticket_state VALUES (?, '1', 0)", (REPO,))
    db.execute("INSERT INTO ticket_state VALUES (?, '9', 0)", (REPO,))
    _handled(db, "9", NOW - DAY)
    _moves(db, "1", ("building", NOW - DAY), ("merged", NOW - DAY + 1000))
    _job_telemetry(db, "j-1", "1", 400.0)
    result = report_measures.measures(db, NOW)
    assert result["wait_on_approver"]["waiting_now"] == {
        "count": 0,
        "oldest_seconds": "unknown",
        "excluded": 0,
    }
    assert result["flow"]["last_7_days"] == {
        "since": NOW - 7 * DAY,
        "tickets": 1,
        "working_share_p50": 0.4,
        "excluded": 0,
        "unmeasured": 0,
    }


@pytest.mark.parametrize(
    ("table", "ddl"),
    [
        ("ticket_transitions", "CREATE TABLE ticket_transitions (id INTEGER, repo TEXT, ticket_id TEXT, at REAL)"),
        ("ticket_transitions", "CREATE TABLE ticket_transitions (repo TEXT, ticket_id TEXT, to_state TEXT, at REAL)"),
        ("handled_times", "CREATE TABLE handled_times (repo TEXT, ticket_id TEXT)"),
        ("tracked_tickets", "CREATE TABLE tracked_tickets (repo TEXT, tracker TEXT)"),
    ],
)
def test_measures_tolerates_missing_required_columns_on_each_table(
    db: sqlite3.Connection, table: str, ddl: str
) -> None:
    db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute(ddl)
    result = report_measures.measures(db, NOW)
    wait = result["wait_on_approver"]
    flow = result["flow"]
    assert wait["waiting_now"] == {"count": 0, "oldest_seconds": "unknown", "excluded": 0}
    for name, span in (("last_7_days", 7 * DAY), ("last_28_days", 28 * DAY)):
        assert wait[name] == {
            "since": NOW - span,
            "tickets": 0,
            "p50_seconds": "unknown",
            "p90_seconds": "unknown",
            "excluded": 0,
        }
        assert flow[name] == {
            "since": NOW - span,
            "tickets": 0,
            "working_share_p50": "unknown",
            "excluded": 0,
            "unmeasured": 0,
        }
