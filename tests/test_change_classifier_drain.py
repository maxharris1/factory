import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import change_classifier
from lib.change_classifier import ClassifierConfig, ClassifierInput, build_messages, classify, classify_messages
from lib.dispatch.schema import StateSchema
from lib.queue import SQLiteJobQueue

_CHANGE = ClassifierInput(
    repo="Org/repo",
    ticket_id="4652",
    head="abc",
    goal="Keep reports private",
    criteria=("Check permissions",),
    policy_text="Report access changes require review.",
    changed_files=("lib/report.py",),
    diff_summary="+check_access(report)",
)
_RESULT_COLUMNS = (
    "risk_level", "needs_human_risk", "needs_human_decision", "ok_scope_preserved", "confidence", "payload_json",
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    StateSchema(state_path=path, connect=queue.connect).initialize()
    with closing(queue.connect()) as connection:
        yield connection


def test_dispatch_schema_creates_change_classifications(db: sqlite3.Connection) -> None:
    columns = db.execute("PRAGMA table_info(change_classifications)").fetchall()
    assert {c["name"] for c in columns} == {
        "repo", "ticket_id", "head", "status", "input_json", "policy_sources_json", *_RESULT_COLUMNS,
        "detail", "attempts", "created_at", "updated_at",
    }
    assert {c["name"]: c["pk"] for c in columns if c["pk"]} == {"repo": 1, "ticket_id": 2, "head": 3}
    index = db.execute("PRAGMA index_info(change_classifications_status)")
    assert [c["name"] for c in index] == ["status", "updated_at"]


def test_ledger_constraints_survive_reinitialization(db: sqlite3.Connection, tmp_path: Path) -> None:
    insert = (
        "INSERT INTO change_classifications "
        "(repo, ticket_id, head, status, input_json, policy_sources_json, created_at, updated_at) "
        "VALUES ('Org/repo', '7', 'abc', 'pending', '{}', '[]', 1, 1)"
    )
    db.execute(insert)
    db.commit()
    change_classifier.ensure_table(db)
    change_classifier.ensure_table(db)
    path = tmp_path / "orch.db"
    StateSchema(state_path=path, connect=SQLiteJobQueue(path, clock=lambda: 100.0).connect).initialize()
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        db.execute(insert)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE change_classifications SET status = 'done'")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE change_classifications SET attempts = -1")


def test_enqueue_stores_redacted_capped_messages(db: sqlite3.Connection) -> None:
    token = "ghp_apikey" + "a" * 36
    marker = "MARKER-PAST-THE-CAP"
    diff = f"+value = '{token}'\n" + "+abc\n" * 5_000 + marker
    change = replace(_CHANGE, diff_summary=diff)
    assert len(diff) > change_classifier.INPUT_DIFF_CAP

    assert change_classifier.enqueue(db, change, ("factory.md", "AGENTS.md"), 10) is True

    (row,) = db.execute("SELECT * FROM change_classifications")
    assert (row["repo"], row["ticket_id"], row["head"]) == ("Org/repo", "4652", "abc")
    assert (row["status"], row["attempts"], row["created_at"], row["updated_at"]) == ("pending", 0, 10, 10)
    assert all(row[name] is None for name in (*_RESULT_COLUMNS, "detail"))
    stored = json.loads(row["input_json"])
    assert stored == {"messages": [dict(m) for m in build_messages(change)], "scope_check": False}
    assert token not in row["input_json"] and marker not in row["input_json"]
    assert all(diff not in str(value) for value in tuple(row))
    assert json.loads(row["policy_sources_json"]) == ["factory.md", "AGENTS.md"]


def test_enqueue_records_scope_check_for_followup(db: sqlite3.Connection) -> None:
    followup = replace(_CHANGE, prior_ok_comment="/ok ship it", followup_diff="+more")

    assert change_classifier.enqueue(db, followup, (), 10)

    (row,) = db.execute("SELECT input_json FROM change_classifications")
    stored = json.loads(row["input_json"])
    assert stored == {"messages": [dict(m) for m in build_messages(followup)], "scope_check": True}


def test_enqueue_once_per_head_in_caller_transaction(db: sqlite3.Connection) -> None:
    assert change_classifier.enqueue(db, _CHANGE, ("factory.md",), 1)
    (original,) = db.execute("SELECT * FROM change_classifications")

    assert change_classifier.enqueue(db, replace(_CHANGE, goal="Other"), (), 2) is False
    assert db.execute("SELECT * FROM change_classifications").fetchall() == [original]
    assert change_classifier.enqueue(db, replace(_CHANGE, head="def"), (), 2)
    assert db.execute("SELECT count(*) FROM change_classifications").fetchone()[0] == 2
    db.rollback()
    assert db.execute("SELECT * FROM change_classifications").fetchall() == []


def _reply(scope: bool | None) -> str:
    return json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "risk_level": "low",
                                "needs_human_risk": False,
                                "risk_reason": "",
                                "needs_human_decision": False,
                                "decision_question": "",
                                "ok_scope_preserved": scope,
                                "confidence": "high",
                            }
                        )
                    }
                }
            ]
        }
    )


@pytest.mark.parametrize(
    "change", [_CHANGE, replace(_CHANGE, head="def", prior_ok_comment="/ok ship it", followup_diff="+more")]
)
def test_classify_messages_sends_stored_messages(db: sqlite3.Connection, change: ClassifierInput) -> None:
    config = ClassifierConfig(endpoint="https://classifier.test/v1", api_key="sk-test", model="m", timeout_seconds=5)
    posted = []

    def send(url, headers, data, timeout):
        posted.append(json.loads(data.decode("utf-8")))
        return SimpleNamespace(status=200, body=_reply(True if change.prior_ok_comment else None))

    change_classifier.enqueue(db, change, (), 1)
    (row,) = db.execute("SELECT input_json FROM change_classifications WHERE head = ?", (change.head,))
    stored = json.loads(row["input_json"])

    result = classify_messages(config, stored["messages"], stored["scope_check"], send)

    assert posted[0]["messages"] == [dict(m) for m in build_messages(change)]
    assert result == classify(config, change, send)
