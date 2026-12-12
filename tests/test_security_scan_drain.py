import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from lib import eval_corpus, security_scan
from lib.dispatch.schema import StateSchema
from lib.queue import SQLiteJobQueue


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    StateSchema(state_path=path, connect=queue.connect).initialize()
    with closing(queue.connect()) as connection:
        yield connection


def test_dispatch_schema_creates_security_scans(db: sqlite3.Connection) -> None:
    columns = db.execute("PRAGMA table_info(security_scans)").fetchall()
    assert {c["name"] for c in columns} == {
        "repo", "ticket_id", "head", "status", "input_json", "surfaces_json",
        "findings_json", "detail", "attempts", "created_at", "updated_at",
    }
    assert {c["name"]: c["pk"] for c in columns if c["pk"]} == {"repo": 1, "ticket_id": 2, "head": 3}
    assert [c["name"] for c in db.execute("PRAGMA index_info(security_scans_status)")] == ["status", "updated_at"]


def test_ledger_constraints_survive_reinitialization(db: sqlite3.Connection) -> None:
    insert = (
        "INSERT INTO security_scans (repo, ticket_id, head, status, input_json, surfaces_json, created_at, updated_at) "
        "VALUES ('Org/repo', '7', 'abc', 'pending', '{}', '[]', 1, 1)"
    )
    db.execute(insert)
    security_scan.ensure_table(db)
    security_scan.ensure_table(db)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute(insert)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE security_scans SET status = 'done'")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE security_scans SET attempts = -1")


def test_enqueue_stores_capped_input_and_raw_surfaces(db: sqlite3.Connection) -> None:
    token = "ghp_apikey" + "a" * 36
    diff = f'--- a/main.py\n+++ b/main.py\n+value = "{token}"\n' + "+abc\n" * 12_000
    assert security_scan.enqueue(db, "Org/repo", 7, "abc", token, ["main.py"], diff, 10) is True
    (row,) = db.execute("SELECT * FROM security_scans")
    assert (row["repo"], row["ticket_id"], row["head"]) == ("Org/repo", "7", "abc")
    assert (row["status"], row["attempts"], row["created_at"], row["updated_at"]) == ("pending", 0, 10, 10)
    assert row["findings_json"] is None and row["detail"] is None
    stored = json.loads(row["input_json"])
    assert "ghp_" not in row["input_json"]
    assert stored["diff_text"].index("\n[truncated ") == security_scan.INPUT_DIFF_CAP
    surfaces = json.loads(row["surfaces_json"])
    assert surfaces == ["secrets-env"]
    change = security_scan.ScanInput("Org/repo", token, ("main.py",), diff, ("secrets-env",))
    assert security_scan.messages_from(stored, surfaces) == security_scan.build_messages(change)


def test_enqueue_once_per_head_in_caller_transaction(db: sqlite3.Connection) -> None:
    assert security_scan.enqueue(db, "Org/repo", "7", "abc", "Docs", ["docs/auth.md"], "", 1)
    (original,) = db.execute("SELECT * FROM security_scans")
    assert json.loads(original["surfaces_json"]) == []
    assert security_scan.enqueue(db, "Org/repo", "7", "abc", "Edit", ["auth.py"], "+login()", 2) is False
    assert db.execute("SELECT * FROM security_scans").fetchall() == [original]
    assert security_scan.enqueue(db, "Org/repo", "7", "def", "Edit", ["auth.py"], "+login()", 2)
    assert db.execute("SELECT count(*) FROM security_scans").fetchone()[0] == 2
    db.rollback()
    assert db.execute("SELECT * FROM security_scans").fetchall() == []


def test_prediction_records_export_newest_eligible_head_per_ticket(db: sqlite3.Connection, tmp_path: Path) -> None:
    db.executemany(
        "INSERT INTO security_scans (repo, ticket_id, head, status, created_at, updated_at, input_json, surfaces_json) "
        "VALUES (?, ?, ?, ?, ?, ?, '{}', '[]')",
        [
            ("Other/repo", "7", "abc", "findings", 1, 1),
            ("Org/repo", "7", "old", "findings", 2, 2),
            ("Org/repo", "7", "abc", "clean", 1, 3),
            ("Org/repo", "7", "new", "pending", 4, 4),
            ("Org/repo", "8", "z", "findings", 1, 3),
            ("Org/repo", "8", "a", "clean", 2, 3),
            ("Org/repo", "8", "b", "skipped", 2, 3),
            ("Org/repo", "9", "a", "pending", 1, 1),
            ("Org/repo", "9", "b", "rejected", 2, 2),
            ("Org/repo", "9", "c", "failed", 3, 3),
        ],
    )
    records = security_scan.prediction_records(db)
    assert records == [
        {"id": "Org/repo#7", "head": "abc", "flagged": False},
        {"id": "Org/repo#8", "head": "b", "flagged": False},
        {"id": "Other/repo#7", "head": "abc", "flagged": True},
    ]
    path = tmp_path / "predictions.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    assert eval_corpus.read_jsonl(path, "predictions") == {record["id"]: record for record in records}


def test_prediction_records_without_table() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        assert security_scan.prediction_records(connection) == []
