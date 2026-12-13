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


HEAD = "4f2a9c1e7b3d5a60c8e1f2a3b4c5d6e7f8091a2b"


def _merged(db: sqlite3.Connection, ticket: str, head: str) -> None:
    db.execute(
        "INSERT INTO ticket_state (repo, ticket_id, workflow_state, merged_head) VALUES (?, ?, 'merged', ?)",
        (REPO, ticket, head),
    )


def _main_fix(
    db: sqlite3.Connection, at: float, *, last_head: str = "0" * 40, title: str = "Main is red", body: str = ""
) -> None:
    db.execute(
        "INSERT INTO feeder_main_fix (marker, repo, base, state, issue, last_head, filed_at, title, body) "
        "VALUES (?, ?, 'main', 'open', 1, ?, ?, ?, ?)",
        (f"m{at}", REPO, last_head, at, title, body),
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


@pytest.mark.parametrize(
    ("last_head", "title", "body"),
    [
        (HEAD, "Main is red", ""),
        (HEAD[:12], "Main is red", ""),
        ("0" * 40, "Main is red", f"Red at {HEAD[:7]} on main"),
        ("0" * 40, "Main is red after #10", ""),
        ("0" * 40, "Main is red", "Likely from #10: feat(x): y"),
    ],
)
def test_a_main_fix_linked_to_the_shipped_ticket_is_a_main_break(
    db: sqlite3.Connection, last_head: str, title: str, body: str
) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _ship(db, "11", NOW - 20 * DAY)
    _merged(db, "10", HEAD)
    _main_fix(db, NOW - 20 * DAY + 3600, last_head=last_head, title=title, body=body)

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"], hold["main_breaks"], hold["held_share"]) == (2, 1, 1, 0.5)


@pytest.mark.parametrize(
    ("filed_at", "last_head", "title"),
    [
        (NOW - 19 * DAY + 1, HEAD, "Main is red after #10"),
        (NOW - 20 * DAY - 1, HEAD, "Main is red after #10"),
        (NOW - 20 * DAY + 3600, HEAD[:6], "Main is red"),
        (NOW - 20 * DAY + 3600, "0" * 40, "Main is red after #100"),
    ],
)
def test_a_main_fix_outside_a_day_or_unlinked_is_not_a_main_break(
    db: sqlite3.Connection, filed_at: float, last_head: str, title: str
) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _merged(db, "10", HEAD)
    _main_fix(db, filed_at, last_head=last_head, title=title)

    hold = _hold(db)

    assert (hold["regressions"], hold["main_breaks"], hold["held_share"]) == (0, 0, 1.0)


def test_a_shipped_outcomes_row_regresses_the_ticket(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE shipped_outcomes (repo TEXT, ticket_id TEXT, revert INTEGER)")
    db.execute("INSERT INTO shipped_outcomes VALUES (?, '10', 1)", (REPO.upper(),))
    db.execute("INSERT INTO shipped_outcomes VALUES (?, '11', 0)", (REPO,))
    for ticket in ("10", "11", "12"):
        _ship(db, ticket, NOW - 20 * DAY)

    hold = _hold(db)

    assert (hold["tickets"], hold["regressions"], hold["reverts"], hold["main_breaks"]) == (3, 2, 1, 0)


def test_main_breaks_tolerate_a_database_without_their_tables() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo TEXT, ticket_id TEXT, "
            "to_state TEXT, at REAL)"
        )
        connection.execute("CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT)")
        connection.execute(
            "CREATE TABLE feeder_main_fix (repo TEXT, last_head TEXT, filed_at REAL, title TEXT, body TEXT)"
        )
        connection.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at) VALUES (?, '10', 'merged', ?)",
            (REPO, NOW - 20 * DAY),
        )
        connection.execute("INSERT INTO ticket_state VALUES (?, '10', 'merged')", (REPO,))
        connection.execute(
            "INSERT INTO feeder_main_fix VALUES (?, ?, ?, 'Main is red after #10', '')",
            (REPO, HEAD, NOW - 20 * DAY + 3600),
        )
        tables = connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()

        hold = report_measures.measures(connection, NOW)["shipped_hold"]["last_28_days"]

        assert connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() == tables
    assert (hold["tickets"], hold["regressions"], hold["main_breaks"]) == (1, 1, 1)


def test_an_oversized_reference_in_a_main_fix_keeps_the_valid_ones(db: sqlite3.Connection) -> None:
    _ship(db, "10", NOW - 20 * DAY)
    _main_fix(db, NOW - 20 * DAY + 3600, body=f"sample #{'1' * 4500}\nLikely from #10")

    hold = _hold(db)

    assert (hold["regressions"], hold["main_breaks"]) == (1, 1)
