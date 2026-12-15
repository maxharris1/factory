from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

from lib.feeder import FEEDER_TABLE, ensure_tables, feeder_items
from tests.test_feeder import (
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    TEMPLATE,
    issue,
    linear_issue,
    make_feeder,
    rows,
)

HOME = "owner/app"


def _body(*lines: str) -> str:
    return "\n".join(lines) + "\n\nRisk: low\nPlan first: no\n\n## Acceptance criteria\n\n- [ ] It works.\n"


def test_depends_on_is_the_sorted_refs_from_the_body(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [
        issue(7, body=_body("Depends on: #12, owner/other#3"), template=False),
        issue(8, body=_body("Depends on: owner/other#3, #12"), template=False),
        issue(9),
    ]

    feeder.feed_once()
    stored = rows(tmp_path / "orch.db")

    expected = [["github", "owner/app", "12"], ["github", "owner/other", "3"]]
    assert json.loads(stored["7"]["depends_on"]) == expected
    assert json.loads(stored["8"]["depends_on"]) == expected
    assert stored["9"]["depends_on"] == "[]"


def test_split_parent_and_type_are_kept_else_null(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [
        issue(7, body="Split from #40"),
        issue(8, body="Type: bug-fix"),
        issue(9),
    ]

    feeder.feed_once()
    stored = rows(tmp_path / "orch.db")

    assert stored["7"]["split_parent"] == "40"
    assert stored["7"]["ticket_type"] is None
    assert stored["8"]["split_parent"] is None
    assert stored["8"]["ticket_type"] == "bug-fix"
    assert stored["9"]["split_parent"] is None
    assert stored["9"]["ticket_type"] is None


def test_linear_blocks_relations_join_depends_on(tmp_path: Path) -> None:
    feeder, _, _, linear = make_feeder(tmp_path, orch=LINEAR_ORCH, factory_text=LINEAR_FACTORY_MD)
    linear.issues = [
        replace(
            linear_issue("AUT-8"),
            blocked_by=(("AUT-7", "started"),),
            body="Blocked by #12" + TEMPLATE,
        ),
    ]

    feeder.feed_once()
    stored = rows(tmp_path / "orch.db")

    assert json.loads(stored["AUT-8"]["depends_on"]) == [
        ["github", "acme/linear-app", "12"],
        ["linear", "acme/linear-app", "AUT-7"],
    ]


def test_old_table_gains_null_columns_and_keeps_rows(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body="Split from #40\nType: bug-fix")]
    feeder.feed_once()

    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        for column in ("depends_on", "split_parent", "ticket_type"):
            connection.execute(f"ALTER TABLE {FEEDER_TABLE} DROP COLUMN {column}")
        before_columns = {row[1] for row in connection.execute(f"PRAGMA table_info({FEEDER_TABLE})")}
        assert not ({"depends_on", "split_parent", "ticket_type"} & before_columns)
        before_rows = [dict(row) for row in connection.execute(f"SELECT * FROM {FEEDER_TABLE}")]
        before_items = feeder_items(connection)

        ensure_tables(connection)

        after_columns = {
            row[1]: (row[2], row[3]) for row in connection.execute(f"PRAGMA table_info({FEEDER_TABLE})")
        }
        for column in ("depends_on", "split_parent", "ticket_type"):
            assert after_columns[column] == ("TEXT", 0)
        after_rows = [dict(row) for row in connection.execute(f"SELECT * FROM {FEEDER_TABLE}")]
        assert len(after_rows) == len(before_rows) == 1
        for before, after in zip(before_rows, after_rows):
            assert after["depends_on"] is None
            assert after["split_parent"] is None
            assert after["ticket_type"] is None
            for key, value in before.items():
                assert after[key] == value
        assert feeder_items(connection) == before_items

    feeder.feed_once()
    refreshed = rows(db)["7"]
    assert refreshed["depends_on"] == "[]"
    assert refreshed["split_parent"] == "40"
    assert refreshed["ticket_type"] == "bug-fix"


def test_edited_body_replaces_values_even_when_done(tmp_path: Path) -> None:
    clock = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, now=clock)
    github.issues[HOME] = [
        issue(7, body="Split from #40\nType: feature"),
        issue(8, body=_body("Depends on: #12", "Split from #41", "Type: bug-fix"), template=False),
    ]
    feeder.feed_once()

    db = tmp_path / "orch.db"
    initial = rows(db)
    assert initial["7"]["depends_on"] == "[]"
    assert initial["7"]["split_parent"] == "40"
    assert initial["7"]["ticket_type"] == "feature"
    assert json.loads(initial["8"]["depends_on"]) == [["github", "owner/app", "12"]]
    assert initial["8"]["split_parent"] == "41"
    assert initial["8"]["ticket_type"] == "bug-fix"

    with sqlite3.connect(db) as connection:
        connection.execute(f"UPDATE {FEEDER_TABLE} SET state = 'done' WHERE issue = '7'")

    clock[0] += 60.0
    github.issues[HOME] = [
        issue(7, body=_body("Depends on: #99", "Split from #55", "Type: refactoring"), template=False),
        issue(8),
    ]
    feeder.feed_once()

    stored = rows(db)
    assert stored["7"]["state"] == "done"
    assert json.loads(stored["7"]["depends_on"]) == [["github", "owner/app", "99"]]
    assert stored["7"]["split_parent"] == "55"
    assert stored["7"]["ticket_type"] == "refactoring"

    assert stored["8"]["depends_on"] == "[]"
    assert stored["8"]["split_parent"] is None
    assert stored["8"]["ticket_type"] is None


def test_split_origin_keeps_the_first_recorded_parent(tmp_path: Path) -> None:
    clock = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, now=clock)
    github.issues[HOME] = [issue(7, body="Split from #40"), issue(8, body="Split from #41"), issue(9)]
    feeder.feed_once()

    clock[0] += 60.0
    github.issues[HOME] = [issue(7), issue(8, body="Split from #41"), issue(9, body="Split from #42")]
    feeder.feed_once()

    clock[0] += 60.0
    github.issues[HOME] = [issue(7, body="Split from #55"), issue(8, body="Split from #41"), issue(9)]
    feeder.feed_once()

    stored = rows(tmp_path / "orch.db")
    assert (stored["7"]["split_parent"], stored["7"]["split_origin"], stored["7"]["split_origin_at"]) == ("55", "40", 10_000.0)
    assert (stored["8"]["split_parent"], stored["8"]["split_origin"], stored["8"]["split_origin_at"]) == ("41", "41", 10_000.0)
    assert (stored["9"]["split_parent"], stored["9"]["split_origin"], stored["9"]["split_origin_at"]) == (None, "42", 10_060.0)


def test_upgrade_keeps_recorded_split_parent_as_origin(tmp_path: Path) -> None:
    clock = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, now=clock)
    github.issues[HOME] = [issue(7, body="Split from #40"), issue(8)]
    feeder.feed_once()
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute(f"ALTER TABLE {FEEDER_TABLE} DROP COLUMN split_origin")
        connection.execute(f"ALTER TABLE {FEEDER_TABLE} DROP COLUMN split_origin_at")
        ensure_tables(connection)

    clock[0] += 60.0
    github.issues[HOME] = [issue(7), issue(8)]
    feeder.feed_once()

    stored = rows(tmp_path / "orch.db")
    assert (stored["7"]["split_parent"], stored["7"]["split_origin"], stored["7"]["split_origin_at"]) == (None, "40", 10_000.0)
    assert (stored["8"]["split_origin"], stored["8"]["split_origin_at"]) == (None, None)
