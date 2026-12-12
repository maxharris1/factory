import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from lib import report_measures
from lib.feeder import store as feeder
from tests.test_dashboard import make_db

NOW = 1_800_000_000.0
DAY = 86400.0
REPO = "maxharris1/factory"
KEYS = {"since", "tickets", "held_share", "regressions", "reverts", "main_breaks", "excluded"}


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "state.sqlite3"
    make_db(path)
    with closing(sqlite3.connect(path)) as connection:
        feeder.ensure_tables(connection)
        yield connection


def _ship(db: sqlite3.Connection, ticket: str, at: float, repo: str = REPO) -> None:
    for to_state, instant in (("building", at - DAY), ("merged", at)):
        db.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, ?, NULL, ?, ?, 'test')",
            (repo, ticket, to_state, instant),
        )


def _item(
    db: sqlite3.Connection,
    issue: str,
    title: str,
    at: float,
    *,
    ticket: str | None = None,
    bug: int = 0,
    repo: str = REPO,
    tracker: str = "github",
) -> None:
    db.execute(
        "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, bug, risk, "
        "issue_created_at, ticket_id, first_seen_at, seen_at) "
        "VALUES (?, ?, ?, ?, 'claude', 'fed', ?, 'low', ?, ?, ?, ?)",
        (repo, issue, tracker, title, bug, at, ticket, at, at),
    )


def _hold(db: sqlite3.Connection, window: str = "last_28_days") -> dict:
    return report_measures.measures(db, NOW)["shipped_hold"][window]


def test_shipped_hold_has_both_windows_with_every_key(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 10 * DAY)
    before = report_measures.measures(db, NOW)

    _item(db, "90", "fix(measures): repair #10", NOW - 9 * DAY)
    after = report_measures.measures(db, NOW)

    assert set(after["shipped_hold"]) == {"last_7_days", "last_28_days"}
    for window in after["shipped_hold"].values():
        assert set(window) == KEYS
        assert window["main_breaks"] == 0
    assert {name: after[name] for name in ("wait_on_approver", "flow", "ci")} == {
        name: before[name] for name in ("wait_on_approver", "flow", "ci")
    }


def test_a_fix_within_seven_days_regresses_the_ticket(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _ship(db, "11", NOW - 20 * DAY)
    _item(db, "90", "fix(measures): repair #10", NOW - 18 * DAY)

    hold = _hold(db)

    assert hold["tickets"] == 2
    assert hold["regressions"] == 1
    assert hold["reverts"] == 0
    assert hold["held_share"] == 0.5


def test_a_revert_within_seven_days_counts_as_revert(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _item(db, "90", 'Revert "#10: feat(x): y"', NOW - 19 * DAY)

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"], hold["reverts"], hold["held_share"]) == (1, 1, 1, 0.0)


def test_a_bug_ticket_referencing_the_ticket_regresses_it(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _item(db, "90", "Report crashes since #10", NOW - 19 * DAY, bug=1)

    assert _hold(db)["regressions"] == 1


def test_a_fix_referencing_the_source_issue_counts(db: sqlite3.Connection) -> None:
    _ship(db, "12", NOW - 20 * DAY)
    _item(db, "9", "feat(measures): the source issue", NOW - 21 * DAY, ticket="12")
    _item(db, "90", "fix(measures): #9 miscounts", NOW - 19 * DAY)

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"]) == (1, 1)


@pytest.mark.parametrize(
    ("title", "repo"),
    [
        ("fix(measures): repair #100", REPO),
        ("fix(measures): repair #1", REPO),
        ("feat(measures): build on #10", REPO),
        ("fix(measures): repair #10", "maxharris1/other"),
    ],
)
def test_an_unrelated_ticket_leaves_the_ticket_held(db: sqlite3.Connection, title: str, repo: str) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _item(db, "90", title, NOW - 19 * DAY, repo=repo)

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"], hold["held_share"]) == (1, 0, 1.0)


@pytest.mark.parametrize(
    "title",
    [
        f"fix(measures): repair https://github.com/{REPO}/pull/10",
        f"fix(measures): repair https://github.com/{REPO.upper()}/issues/10",
        f"fix(measures): repair {REPO}#10",
        "fix(measures): repair #010",
    ],
)
def test_a_github_reference_to_the_ticket_in_its_repo_regresses_it(db: sqlite3.Connection, title: str) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _item(db, "90", title, NOW - 19 * DAY)

    assert _hold(db)["regressions"] == 1


@pytest.mark.parametrize(
    "title",
    [
        "fix(measures): repair maxharris1/other#10",
        "fix(measures): repair https://github.com/maxharris1/other/pull/10",
        "Revert maxharris1/other#10",
    ],
)
def test_a_reference_to_another_repo_leaves_the_ticket_held(db: sqlite3.Connection, title: str) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _item(db, "90", title, NOW - 19 * DAY)

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"], hold["held_share"]) == (1, 0, 1.0)


@pytest.mark.parametrize(
    ("title", "regressions", "reverts"),
    [
        ("Revert AUT-10", 1, 1),
        ("fix(x): repair AUT-10", 1, 0),
        ("fix(x): repair https://linear.app/acme/issue/AUT-10/slug", 1, 0),
        ("fix(x): repair AUT-100", 0, 0),
        ("fix(x): repair AUT-1", 0, 0),
    ],
)
def test_a_linear_ticket_regresses_on_a_reference_to_its_key(
    db: sqlite3.Connection, title: str, regressions: int, reverts: int
) -> None:
    _ship(db, "AUT-10", NOW - 20 * DAY)
    _item(db, "AUT-10", "feat(x): the ticket", NOW - 21 * DAY, ticket="AUT-10", tracker="linear")
    _item(db, "AUT-90", title, NOW - 18 * DAY, tracker="linear")

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"], hold["reverts"]) == (1, regressions, reverts)
    assert hold["held_share"] == 1.0 - regressions


def test_a_fix_after_seven_days_leaves_the_ticket_held(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _item(db, "90", "fix(measures): repair #10", NOW - 20 * DAY + 7 * DAY + 1)

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"], hold["held_share"]) == (1, 0, 1.0)


def test_the_ticket_does_not_regress_itself(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _item(db, "9", "fix(measures): follow up on #9", NOW - 19 * DAY, ticket="10")

    assert _hold(db)["regressions"] == 0


def test_a_ticket_still_under_observation_is_not_counted_yet(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 3 * DAY)
    _ship(db, "11", NOW - 3 * DAY)
    _item(db, "90", "fix(measures): repair #11", NOW - 2 * DAY)

    hold = _hold(db, "last_7_days")

    assert (hold["tickets"], hold["regressions"], hold["held_share"]) == (1, 1, 0.0)


def test_shipped_hold_on_an_empty_database_reads_unknown() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        hold = report_measures.measures(connection, NOW)["shipped_hold"]

    for window in hold.values():
        assert window["tickets"] == 0
        assert window["held_share"] == "unknown"


def test_shipped_hold_reads_a_read_only_database(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    make_db(path)
    with closing(sqlite3.connect(path)) as connection:
        feeder.ensure_tables(connection)
        _ship(connection, "10", NOW - 20 * DAY)
        _item(connection, "90", "fix(measures): repair #10", NOW - 19 * DAY)
        connection.commit()
        tables = connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()

    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
        hold = report_measures.measures(connection, NOW)["shipped_hold"]["last_28_days"]
        assert connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() == tables

    assert hold["regressions"] == 1


def test_shipped_hold_tolerates_old_feeder_columns() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, "
            "to_state TEXT, at REAL)"
        )
        connection.execute("CREATE TABLE feeder_items (repo TEXT, issue TEXT, title TEXT, issue_created_at REAL)")
        connection.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '10', 'merged', ?)",
            (REPO, NOW - 20 * DAY),
        )
        connection.execute(
            "INSERT INTO feeder_items VALUES (?, '90', 'fix(x): repair #10', ?)", (REPO, NOW - 19 * DAY)
        )

        hold = report_measures.measures(connection, NOW)["shipped_hold"]["last_28_days"]

    assert (hold["tickets"], hold["regressions"], hold["excluded"]) == (1, 1, 0)
