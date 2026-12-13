import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib import epoch, post_ship, report_measures
from lib.feeder import store as feeder
from tests.test_dashboard import make_db
from tests.test_post_ship import DAY, NOW, REPO, db  # noqa: F401

SHIPPED = NOW - 20 * DAY


def _item(
    db: sqlite3.Connection,
    issue: str,
    title: str,
    at: float,
    *,
    ticket: str | None = None,
    pr: str | None = None,
    touches: tuple[str, ...] = (),
    bug: int = 0,
    tracker: str = "github",
) -> None:
    db.execute(
        "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, bug, risk, "
        "issue_created_at, ticket_id, pr_number, touches, first_seen_at, seen_at) "
        "VALUES (?, ?, ?, ?, 'claude', 'fed', ?, 'low', ?, ?, ?, ?, ?, ?)",
        (REPO, issue, tracker, title, bug, at, ticket, pr, json.dumps(sorted(touches)), at, at),
    )


def _regressed(db: sqlite3.Connection, ships: dict[str, float]) -> dict[str, bool]:
    epoch.register(db)
    schema = report_measures.snapshot_schema(db)
    found = post_ship.outcomes(db, schema, {(REPO, ticket): at for ticket, at in ships.items()})
    return {outcome.key[1]: outcome.regressed for outcome in found}


@pytest.mark.parametrize(
    ("title", "bug"),
    [("fix(x): repair #501", 0), ("Report crashes since #501", 1)],
)
def test_a_fix_citing_the_shipped_pr_number_regresses_it(db: sqlite3.Connection, title: str, bug: int) -> None:
    _item(db, "ENG-7", "feat(x): the ticket", SHIPPED - DAY, ticket="ENG-7", pr="501", tracker="linear")
    _item(db, "ENG-90", title, SHIPPED + DAY, bug=bug, tracker="linear")

    assert _regressed(db, {"ENG-7": SHIPPED}) == {"ENG-7": True}


def test_a_fix_touching_a_shipped_file_regresses_only_the_latest_overlap(db: sqlite3.Connection) -> None:
    _item(db, "1", "feat(x): first", SHIPPED - 7 * DAY, ticket="11", touches=("lib/x.py", "lib/a.py"))
    _item(db, "2", "feat(x): second", SHIPPED - 3 * DAY, ticket="12", touches=("lib/x.py", "lib/b.py"))
    _item(db, "90", "fix(x): stop the crash", SHIPPED, touches=("lib/x.py", "tests/test_x.py"))

    assert _regressed(db, {"11": SHIPPED - 6 * DAY, "12": SHIPPED - 2 * DAY}) == {"11": False, "12": True}


def test_a_bug_touching_a_shipped_file_regresses_it(db: sqlite3.Connection) -> None:
    _item(db, "1", "feat(x): first", SHIPPED - DAY, ticket="11", touches=("lib/x.py",))
    _item(db, "90", "Crash on load", SHIPPED + DAY, bug=1, touches=("lib/x.py",))

    assert _regressed(db, {"11": SHIPPED}) == {"11": True}


@pytest.mark.parametrize("path", ["tests/test_x.py", "docs/x.md", "README.md", "docs/guide.txt"])
def test_shared_tests_docs_or_markdown_paths_do_not_count(db: sqlite3.Connection, path: str) -> None:
    _item(db, "1", "feat(x): first", SHIPPED - DAY, ticket="11", touches=("lib/x.py", path))
    _item(db, "90", "fix(x): stop the crash", SHIPPED + DAY, touches=("lib/y.py", path))

    assert _regressed(db, {"11": SHIPPED}) == {"11": False}


def test_the_fix_does_not_count_its_own_shipped_ticket(db: sqlite3.Connection) -> None:
    _item(db, "1", "feat(x): first", SHIPPED - DAY, ticket="11", touches=("lib/x.py",))
    _item(db, "90", "fix(x): stop the crash", SHIPPED, ticket="12", touches=("lib/x.py",))

    assert _regressed(db, {"11": SHIPPED - 2 * DAY, "12": SHIPPED - DAY}) == {"11": True, "12": False}


@pytest.mark.parametrize(
    ("title", "at"),
    [("fix(x): stop the crash", SHIPPED + 8 * DAY), ("feat(x): extend it", SHIPPED + DAY)],
)
def test_a_late_fix_or_a_feat_on_the_same_file_leaves_the_ticket_held(
    db: sqlite3.Connection, title: str, at: float
) -> None:
    _item(db, "1", "feat(x): first", SHIPPED - DAY, ticket="11", pr="11", touches=("lib/x.py",))
    _item(db, "90", title, at, touches=("lib/x.py",))

    assert _regressed(db, {"11": SHIPPED}) == {"11": False}


def test_outcomes_tolerate_feeder_items_without_pr_number_or_touches() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE feeder_items (repo TEXT, issue TEXT, title TEXT, issue_created_at REAL, "
            "ticket_id TEXT, bug INTEGER)"
        )
        connection.executemany(
            "INSERT INTO feeder_items VALUES (?, ?, ?, ?, ?, 0)",
            [
                (REPO, "1", "feat(x): first", SHIPPED - DAY, "11"),
                (REPO, "90", "fix(x): repair #11", SHIPPED + DAY, None),
            ],
        )

        assert _regressed(connection, {"11": SHIPPED, "12": SHIPPED}) == {"11": True, "12": False}


def test_overlap_reads_a_read_only_database(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    make_db(path)
    with closing(sqlite3.connect(path)) as connection:
        feeder.ensure_tables(connection)
        _item(connection, "1", "feat(x): first", SHIPPED - DAY, ticket="11", touches=("lib/x.py",))
        _item(connection, "90", "fix(x): stop the crash", SHIPPED + DAY, touches=("lib/x.py",))
        connection.commit()
        tables = connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()

    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
        assert _regressed(connection, {"11": SHIPPED}) == {"11": True}
        assert connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() == tables
