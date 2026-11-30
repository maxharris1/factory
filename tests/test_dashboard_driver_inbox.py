import json
import sqlite3
from pathlib import Path

import pytest

from lib.attention import DRIVER_WAKE_UNANSWERED, raise_flag
from lib.dashboard import collect_snapshot, redact
from lib.feeder import INTAKE_REFUSED, TARGET_BRANCH_MISSING
from lib.orchestrator_pull import claim_next, enqueue_pull_wake, finish_wake
from lib.queue import SUBMITTED_INVALID, Job, JobRequest, SQLiteJobQueue
from tests.test_orchestrator_pull import REPO, _make_db

NOW = 1_800_000_000.0
SECRET = "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8"


def _job(queue: SQLiteJobQueue, ticket_id: str, comment: str = "c-1") -> Job:
    job = queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id=ticket_id,
            action="awaiting-ok",
            recipient="grok",
            source_comment_id=comment,
            timeout_seconds=300,
            generation=1,
            attempt=1,
            head="a" * 40,
        ),
        dedupe_key=f"wake:{ticket_id}:{comment}",
    )
    assert job is not None
    return job


def _wake(db: Path, queue: SQLiteJobQueue, ticket_id: str, created: float, comment: str = "c-1") -> Job:
    job = _job(queue, ticket_id, comment)
    with sqlite3.connect(db) as connection:
        enqueue_pull_wake(connection, job, f"key:{ticket_id}:{comment}", now=created)
    return job


def _flag(db: Path, ticket_id: str, raised_at: float, detail: str = "no reply", reason: str = DRIVER_WAKE_UNANSWERED) -> None:
    with sqlite3.connect(db) as connection:
        raise_flag(connection, (REPO, ticket_id, reason), detail, raised_at)


def _snapshot(tmp_path: Path, db: Path) -> dict:
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW)


def _rows(snapshot: dict) -> dict[str, dict]:
    return {row["ticket_id"]: row for row in snapshot["driver_inbox"]}


def test_open_flags_are_rows_and_finished_tickets_are_not(tmp_path: Path) -> None:
    db, _queue, _clock = _make_db(tmp_path)
    _flag(db, "7", NOW - 50, detail="driver silent")
    _flag(db, "8", NOW - 40)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state) "
            "VALUES (?, '8', 0, 0, 'merged')",
            (REPO,),
        )

    snapshot = _snapshot(tmp_path, db)

    rows = _rows(snapshot)
    assert set(rows) == {"7"}
    row = rows["7"]
    assert row["repo"] == REPO
    assert row["reason"] == DRIVER_WAKE_UNANSWERED
    assert row["detail"] == "driver silent"
    assert row["raised_at"] == NOW - 50
    assert row["wake"] is None


@pytest.mark.parametrize(
    "reason", ["ready-after-cap", INTAKE_REFUSED, TARGET_BRANCH_MISSING, SUBMITTED_INVALID, DRIVER_WAKE_UNANSWERED]
)
def test_row_keeps_the_flags_own_reason(tmp_path: Path, reason: str) -> None:
    db, _queue, _clock = _make_db(tmp_path)
    _flag(db, "7", NOW - 50, reason=reason)

    assert _rows(_snapshot(tmp_path, db))["7"]["reason"] == reason


def test_claimed_wake_shows_who_picked_it_up(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path)
    _flag(db, "7", NOW - 50)
    _wake(db, queue, "7", 1000.0)
    clock[0] = 1010.0

    assert claim_next(db, claimer="driver-a", now=lambda: clock[0]) is not None

    wake = _rows(_snapshot(tmp_path, db))["7"]["wake"]
    assert wake["pull_state"] == "claimed"
    assert wake["claimed_by"] == "driver-a"
    assert wake["claimed_at"] == 1010.0
    assert wake["finished_at"] is None


def test_finished_wake_shows_capped_result(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path)
    _flag(db, "7", NOW - 50)
    job = _wake(db, queue, "7", 1000.0)
    claimed = claim_next(db, claimer="driver-a", now=lambda: 1010.0)
    assert claimed is not None

    assert finish_wake(db, job.id, lease_token=claimed.lease_token, result="x" * 500, now=lambda: 1020.0)

    wake = _rows(_snapshot(tmp_path, db))["7"]["wake"]
    assert wake["pull_state"] == "done"
    assert wake["finished_at"] == 1020.0
    assert wake["result"].startswith("x")
    assert len(wake["result"]) <= 200


def test_wake_for_another_ticket_does_not_attach(tmp_path: Path) -> None:
    db, queue, _clock = _make_db(tmp_path)
    _flag(db, "7", NOW - 50)
    _wake(db, queue, "9", 1000.0)

    assert _rows(_snapshot(tmp_path, db))["7"]["wake"] is None


def test_newest_wake_wins(tmp_path: Path) -> None:
    db, queue, _clock = _make_db(tmp_path)
    _flag(db, "7", NOW - 50)
    _wake(db, queue, "7", 1000.0, comment="c-1")
    claim_next(db, claimer="driver-old", now=lambda: 1005.0)
    _wake(db, queue, "7", 2000.0, comment="c-2")

    wake = _rows(_snapshot(tmp_path, db))["7"]["wake"]
    assert wake["pull_state"] == "queued"
    assert wake["claimed_by"] is None


def _strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_secrets_are_redacted(tmp_path: Path) -> None:
    db, queue, _clock = _make_db(tmp_path)
    _flag(db, "7", NOW - 50, detail=f"token {SECRET} leaked", reason=f"odd {SECRET}")
    job = _wake(db, queue, "7", 1000.0)
    claimed = claim_next(db, claimer=f"driver {SECRET}", now=lambda: 1010.0)
    assert claimed is not None
    finish_wake(db, job.id, lease_token=claimed.lease_token, result=f"saw {SECRET}", now=lambda: 1020.0)

    inbox = _snapshot(tmp_path, db)["driver_inbox"]

    assert inbox and inbox[0]["wake"] is not None
    assert SECRET not in json.dumps(inbox)
    for text in _strings(inbox):
        assert text == redact(text)


def test_inbox_caps_at_200_oldest_first(tmp_path: Path) -> None:
    db, _queue, _clock = _make_db(tmp_path)
    for index in range(203):
        _flag(db, str(index + 1), NOW - 1000 + index)

    snapshot = _snapshot(tmp_path, db)

    inbox = snapshot["driver_inbox"]
    assert len(inbox) == 200
    assert inbox[0]["ticket_id"] == "1"
    assert {"201", "202", "203"}.isdisjoint(row["ticket_id"] for row in inbox)
    assert snapshot["attention"]["driver"] == {"count": 203, "more": 3}


def test_small_inbox_has_nothing_more(tmp_path: Path) -> None:
    db, _queue, _clock = _make_db(tmp_path)
    for index in range(3):
        _flag(db, str(index + 1), NOW - 100 + index)

    snapshot = _snapshot(tmp_path, db)

    assert len(snapshot["driver_inbox"]) == 3
    assert snapshot["attention"]["driver"] == {"count": 3, "more": 0}
