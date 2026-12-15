from __future__ import annotations

import gc
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from lib import feeder
from lib.dashboard import collect_snapshot
from tests.test_dashboard import GH_CLASSIC, NOW, _idle_wal_db, add_ticket, make_db

REPO = "maxharris1/factory"
DAY = 86400


def _world(tmp_path: Path) -> tuple[Path, Path]:
    db = tmp_path / "orch.db"
    make_db(db)
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return db, log


def _poll(connection: sqlite3.Connection) -> None:
    feeder.ensure_tables(connection)
    connection.execute(f"INSERT OR REPLACE INTO {feeder.POLL_TABLE} (id, at) VALUES (1, ?)", (NOW - 60,))


def _item(
    connection: sqlite3.Connection,
    issue: str,
    title: str,
    *,
    state: str = "fed",
    depends_on: str | None = None,
    seen_at: float = NOW - 60,
) -> None:
    connection.execute(
        f"""
        INSERT INTO {feeder.FEEDER_TABLE} (
            repo, issue, tracker, title, harness, state, risk,
            issue_created_at, first_seen_at, seen_at, depends_on, ticket_type
        ) VALUES (?, ?, 'github', ?, 'claude', ?, 'low', ?, ?, ?, ?, 'feature')
        """,
        (REPO, issue, title, state, NOW - 7200, NOW - 7200, seen_at, depends_on),
    )


def _tracked(connection: sqlite3.Connection, ticket_id: str, issue: str, state: str) -> None:
    add_ticket(connection, REPO, ticket_id, state=state)
    connection.execute(
        "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
        (REPO, ticket_id, f"#{issue}", ticket_id),
    )


def _links(*issues: str) -> str:
    return json.dumps([["github", REPO, issue] for issue in issues])


def _chain_world(tmp_path: Path) -> tuple[Path, Path]:
    db, log = _world(tmp_path)
    with sqlite3.connect(db) as connection:
        _poll(connection)
        _item(connection, "10", "feat(dashboard): Done work", seen_at=NOW - 3 * DAY)
        _tracked(connection, "11", "10", "merged")
        connection.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, '11', 'ship', 'merged', ?, 'poller')",
            (REPO, NOW - 2 * DAY),
        )
        _item(connection, "20", "feat(dashboard): Work in progress", depends_on=_links("10"))
        _tracked(connection, "21", "20", "building")
        _item(connection, "30", "Waiting work", state="eligible", depends_on=_links("20"))
        connection.execute(
            "INSERT INTO followup_filings (repo, ticket_id, comment_id, round, title, body, labels,"
            " status, issue_number, created_at) VALUES (?, '11', 'c1', 1, 't', 'b', '[]', 'filed', 40, ?)",
            (REPO, NOW - DAY),
        )
    return db, log


def test_a_done_ticket_its_dependents_and_its_leftover_publish_one_chain(tmp_path: Path) -> None:
    db, log = _chain_world(tmp_path)
    tree = collect_snapshot(db, log, now=NOW)["tree"]
    assert tree["days"] == 3
    [chain] = tree["chains"]
    assert (chain["id"], chain["name"], chain["more"], chain["type"], chain["older_done"]) == (
        f"{REPO}#10", "Done work", 0, "feature", 0,
    )
    tickets = {ticket["key"]: ticket for ticket in chain["tickets"]}
    assert {
        key: (ticket["state"], ticket["depends_on"], ticket["leftover"], ticket["done_days_ago"])
        for key, ticket in tickets.items()
    } == {
        f"{REPO}#10": ("done", [], False, 2),
        f"{REPO}#20": ("progress", [f"{REPO}#10"], False, None),
        f"{REPO}#30": ("waiting", [f"{REPO}#20"], False, None),
        f"{REPO}#40": ("not-started", [f"{REPO}#10"], True, None),
    }
    assert tickets[f"{REPO}#10"]["address"] == f"{REPO}#11"
    assert tickets[f"{REPO}#40"]["title"] == "Fixes left by the review of #10"


def test_tree_is_none_before_the_feeder_polls(tmp_path: Path) -> None:
    db, log = _world(tmp_path)
    assert collect_snapshot(db, log, now=NOW)["tree"] is None


def test_tree_is_none_when_feeder_items_lacks_the_link_columns(tmp_path: Path) -> None:
    db, log = _chain_world(tmp_path)
    before = collect_snapshot(db, log, now=NOW)
    with sqlite3.connect(db) as connection:
        connection.execute(f"ALTER TABLE {feeder.FEEDER_TABLE} DROP COLUMN depends_on")
    after = collect_snapshot(db, log, now=NOW)
    assert after["tree"] is None
    assert {**after, "tree": before["tree"]} == before


def test_a_missing_followup_filings_table_means_no_leftovers(tmp_path: Path) -> None:
    db, log = _chain_world(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE followup_filings")
    [chain] = collect_snapshot(db, log, now=NOW)["tree"]["chains"]
    assert f"{REPO}#40" not in {ticket["key"] for ticket in chain["tickets"]}


def test_a_depends_on_cell_that_is_not_a_list_of_refs_gives_no_links(tmp_path: Path) -> None:
    db, log = _world(tmp_path)
    with sqlite3.connect(db) as connection:
        _poll(connection)
        _item(connection, "10", "Root", state="eligible")
        for issue, cell in (("20", "not json"), ("30", '{"a": 1}'), ("40", '[["github", "x"]]'), ("50", "[1]")):
            _item(connection, issue, "Child", state="eligible", depends_on=cell)
    tickets = [
        ticket
        for chain in collect_snapshot(db, log, now=NOW)["tree"]["chains"]
        for ticket in chain["tickets"]
    ]
    assert len(tickets) == 5
    assert all(ticket["depends_on"] == [] for ticket in tickets)


def test_a_token_in_a_title_is_redacted_inside_tree(tmp_path: Path) -> None:
    db, log = _world(tmp_path)
    with sqlite3.connect(db) as connection:
        _poll(connection)
        _item(connection, "10", f"fix: Rotate {GH_CLASSIC} out of CI", state="eligible")
        _item(connection, "20", "x" * 200, state="eligible", depends_on=_links("10"))
    snapshot = collect_snapshot(db, log, now=NOW)
    [feeder_item] = [item for item in snapshot["feeder"]["items"] if item["issue"] == "10"]
    [chain] = snapshot["tree"]["chains"]
    titles = {ticket["key"]: ticket["title"] for ticket in chain["tickets"]}
    assert feeder_item["title"] == "fix: Rotate [redacted-token] out of CI"
    assert titles[f"{REPO}#10"] == chain["name"] == "Rotate [redacted-token] out of CI"
    assert titles[f"{REPO}#20"] == "x" * 119 + "…"
    assert GH_CLASSIC not in json.dumps(snapshot["tree"])


def test_the_tree_is_read_without_writing_the_database(tmp_path: Path) -> None:
    db = _idle_wal_db(tmp_path)
    with closing(sqlite3.connect(db)) as connection, connection:
        _poll(connection)
        _item(connection, "10", "Root", state="eligible")
        _item(connection, "20", "Child", state="eligible", depends_on=_links("10"))
    before = db.read_bytes()
    tree = collect_snapshot(db, tmp_path / "poller.log", now=NOW)["tree"]
    gc.collect()
    assert [chain["id"] for chain in tree["chains"] if len(chain["tickets"]) == 2] == [f"{REPO}#10"]
    assert db.read_bytes() == before
    assert not Path(f"{db}-wal").exists() or Path(f"{db}-wal").stat().st_size == 0


def test_a_token_past_the_title_limit_is_redacted_before_the_title_is_shortened(tmp_path: Path) -> None:
    db, log = _world(tmp_path)
    with sqlite3.connect(db) as connection:
        _poll(connection)
        _item(connection, "10", "A" * 100 + " " + GH_CLASSIC, state="eligible")
    snapshot = collect_snapshot(db, log, now=NOW)
    [chain] = snapshot["tree"]["chains"]
    assert chain["name"] == chain["tickets"][0]["title"] == "A" * 100 + " [redacted-token]"
    assert GH_CLASSIC[:18] not in json.dumps(snapshot["tree"])
