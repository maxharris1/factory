import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import report_measures, telemetry
from lib.schema import AUT0_REPO
from tests.test_ci_board import HEAD, Board, check, pr
from tests.test_ci_board import REPO as BOARD_REPO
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


@pytest.mark.parametrize(("legacy", "share"), [(False, 1.4), (True, 0.2)], ids=["parent", "legacy"])
def test_flow_working_time_counts_attempts_under_their_owner(
    db: sqlite3.Connection, legacy: bool, share: float,
) -> None:
    _moves(db, "1", ("building", NOW - DAY), ("merged", NOW - DAY + 1000))
    _job_telemetry(db, "owner", "1", 200.0)
    for attempt in ("attempt-1", "attempt-2"):
        _job_telemetry(db, attempt, "1", 600.0)
        db.execute("DELETE FROM jobs WHERE id = ?", (attempt,))
    db.execute("UPDATE job_telemetry SET parent_job_id = 'owner' WHERE job_id != 'owner'")
    if legacy:
        db.execute("ALTER TABLE job_telemetry DROP COLUMN parent_job_id")
    assert _flow(db)["last_7_days"]["working_share_p50"] == share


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
