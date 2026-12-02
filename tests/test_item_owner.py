from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from lib import attention, item_owner
from lib.dashboard import collect_snapshot, redact
from lib.dispatch.schema import StateSchema
from lib.dispatch.transitions import write_workflow_state
from lib.orchestrator_pull import claim_next, enqueue_pull_wake, finish_wake
from lib.queue import Job, JobRequest, SQLiteJobQueue
from tests.test_ship_hold import (
    HEAD as HOLD_HEAD,
    NEW_HEAD as HOLD_NEW_HEAD,
    approve as hold_approve,
    setup as ship_hold_setup,
    snapshot as ship_snapshot,
)

REPO = "maxharris1/factory"
MIXED_REPO = "MaxHarris1/Factory"
NOW = 1_800_000_000.0
SECRET = "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8"

WAIT_UPDATE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_update\n"
    "AFTER UPDATE OF workflow_state, stuck, queue_hold_head, paused_question_id,\n"
    "    stuck_source_comment_id, stuck_reason ON ticket_state\n"
    "WHEN NEW.workflow_state IS NOT OLD.workflow_state\n"
    "  OR NEW.stuck IS NOT OLD.stuck\n"
    "  OR NEW.queue_hold_head IS NOT OLD.queue_hold_head\n"
    "  OR NEW.paused_question_id IS NOT OLD.paused_question_id\n"
    "  OR (NEW.stuck != 0 AND (\n"
    "      NEW.stuck_source_comment_id IS NOT OLD.stuck_source_comment_id\n"
    "      OR NEW.stuck_reason IS NOT OLD.stuck_reason\n"
    "  ))\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
WAIT_DELETE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_delete\n"
    "AFTER DELETE ON ticket_state\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
HOLD_INSERT_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_hold_insert\n"
    "AFTER INSERT ON ship_holds\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(NEW.repo) AND ticket_id = NEW.ticket_id AND subject = 'wait';\n"
    "END"
)
HOLD_UPDATE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_hold_update\n"
    "AFTER UPDATE OF head, approver, reasons, approve_comment_id ON ship_holds\n"
    "WHEN NEW.head IS NOT OLD.head\n"
    "  OR NEW.approver IS NOT OLD.approver\n"
    "  OR NEW.reasons IS NOT OLD.reasons\n"
    "  OR NEW.approve_comment_id IS NOT OLD.approve_comment_id\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
HOLD_DELETE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_hold_delete\n"
    "AFTER DELETE ON ship_holds\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
PLAN_EVENT_INSERT_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_plan_event_insert\n"
    "AFTER INSERT ON plan_events\n"
    "WHEN NEW.outcome = 'waiting-max-size'\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(NEW.repo) AND ticket_id = NEW.ticket_id AND subject = 'wait';\n"
    "END"
)
PLAN_EVENT_UPDATE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_plan_event_update\n"
    "AFTER UPDATE OF comment_id, outcome ON plan_events\n"
    "WHEN (NEW.comment_id IS NOT OLD.comment_id OR NEW.outcome IS NOT OLD.outcome)\n"
    "  AND (NEW.outcome = 'waiting-max-size' OR OLD.outcome = 'waiting-max-size')\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
PLAN_EVENT_DELETE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_plan_event_delete\n"
    "AFTER DELETE ON plan_events\n"
    "WHEN OLD.outcome = 'waiting-max-size'\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
REVIEW_EVENT_INSERT_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_review_event_insert\n"
    "AFTER INSERT ON review_events\n"
    "WHEN NEW.outcome IN ('waiting-max-repeat', 'waiting-max-unsat', 'capped-review', 'blocked-review')\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(NEW.repo) AND ticket_id = NEW.ticket_id AND subject = 'wait';\n"
    "END"
)
REVIEW_EVENT_UPDATE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_review_event_update\n"
    "AFTER UPDATE OF comment_id, outcome ON review_events\n"
    "WHEN (NEW.comment_id IS NOT OLD.comment_id OR NEW.outcome IS NOT OLD.outcome)\n"
    "  AND (\n"
    "      NEW.outcome IN ('waiting-max-repeat', 'waiting-max-unsat', 'capped-review', 'blocked-review')\n"
    "      OR OLD.outcome IN ('waiting-max-repeat', 'waiting-max-unsat', 'capped-review', 'blocked-review')\n"
    "  )\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
REVIEW_EVENT_DELETE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_wait_review_event_delete\n"
    "AFTER DELETE ON review_events\n"
    "WHEN OLD.outcome IN ('waiting-max-repeat', 'waiting-max-unsat', 'capped-review', 'blocked-review')\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'wait';\n"
    "END"
)
FLAG_DELETE_TRIGGER = (
    "CREATE TRIGGER item_owner_clear_flag_delete\n"
    "AFTER DELETE ON needs_attention\n"
    "BEGIN\n"
    "DELETE FROM item_owner\n"
    "WHERE lower(repo) = lower(OLD.repo) AND ticket_id = OLD.ticket_id AND subject = 'flag:' || OLD.reason;\n"
    "END"
)

EXPECTED_TRIGGERS = [
    ("item_owner_clear_flag_delete", FLAG_DELETE_TRIGGER),
    ("item_owner_clear_wait_delete", WAIT_DELETE_TRIGGER),
    ("item_owner_clear_wait_hold_delete", HOLD_DELETE_TRIGGER),
    ("item_owner_clear_wait_hold_insert", HOLD_INSERT_TRIGGER),
    ("item_owner_clear_wait_hold_update", HOLD_UPDATE_TRIGGER),
    ("item_owner_clear_wait_plan_event_delete", PLAN_EVENT_DELETE_TRIGGER),
    ("item_owner_clear_wait_plan_event_insert", PLAN_EVENT_INSERT_TRIGGER),
    ("item_owner_clear_wait_plan_event_update", PLAN_EVENT_UPDATE_TRIGGER),
    ("item_owner_clear_wait_review_event_delete", REVIEW_EVENT_DELETE_TRIGGER),
    ("item_owner_clear_wait_review_event_insert", REVIEW_EVENT_INSERT_TRIGGER),
    ("item_owner_clear_wait_review_event_update", REVIEW_EVENT_UPDATE_TRIGGER),
    ("item_owner_clear_wait_update", WAIT_UPDATE_TRIGGER),
]


def _connect(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    return connection


def _init_db(tmp_path: Path) -> tuple[Path, SQLiteJobQueue]:
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: NOW)
    StateSchema(state_path=db, connect=lambda: _connect(db)).initialize()
    return db, queue


def _seed_ticket(
    connection: sqlite3.Connection,
    ticket_id: str,
    *,
    repo: str = REPO,
    state: str = "waiting-max",
    stuck: int = 0,
    queue_hold_head: str | None = None,
    paused_question_id: str | None = None,
    stuck_reason: str | None = None,
    stuck_source_comment_id: str | None = None,
    approve_comment_id: str | None = None,
) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
        (repo, ticket_id, NOW - 100),
    )
    connection.execute(
        """
        INSERT OR REPLACE INTO ticket_state (
            repo, ticket_id, gate_count, stuck, workflow_state,
            queue_hold_head, paused_question_id, stuck_reason,
            stuck_source_comment_id, approve_comment_id
        ) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            repo,
            ticket_id,
            stuck,
            state,
            queue_hold_head,
            paused_question_id,
            stuck_reason,
            stuck_source_comment_id,
            approve_comment_id,
        ),
    )


def _record_wait(
    connection: sqlite3.Connection,
    ticket_id: str,
    *,
    repo: str = REPO,
    owner: item_owner.Owner = "approver",
    note: str = "needs decision",
    set_by: str = "max",
    set_at: float = NOW - 10,
    request_id: str = "req-1",
    wake_job_id: str | None = None,
) -> item_owner.OwnerRecord:
    return item_owner.record_owner(
        connection,
        repo=repo,
        ticket_id=ticket_id,
        subject=item_owner.WAIT_SUBJECT,
        owner=owner,
        note=note,
        set_by=set_by,
        set_at=set_at,
        request_id=request_id,
        wake_job_id=wake_job_id,
    )


def _record_flag(
    connection: sqlite3.Connection,
    ticket_id: str,
    reason: str,
    *,
    repo: str = REPO,
    owner: item_owner.Owner = "approver",
    note: str = "checking flag",
    set_by: str = "max",
    set_at: float = NOW - 10,
    request_id: str = "req-flag-1",
    wake_job_id: str | None = None,
) -> item_owner.OwnerRecord:
    return item_owner.record_owner(
        connection,
        repo=repo,
        ticket_id=ticket_id,
        subject=item_owner.flag_subject(reason),
        owner=owner,
        note=note,
        set_by=set_by,
        set_at=set_at,
        request_id=request_id,
        wake_job_id=wake_job_id,
    )


def _make_pull_wake(db: Path, queue: SQLiteJobQueue, ticket_id: str, comment: str = "c-1") -> Job:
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
        dedupe_key=f"owner-wake:{ticket_id}:{comment}",
    )
    assert job is not None
    with _connect(db) as connection:
        enqueue_pull_wake(connection, job, f"owner-wake:{ticket_id}:{comment}", now=NOW - 30)
    return job


def _snapshot(tmp_path: Path, db: Path) -> dict:
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW)


def _item_owner_triggers(db: Path) -> list[tuple[str, str]]:
    with _connect(db) as connection:
        return [
            (str(row["name"]), str(row["sql"]))
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
                "AND name LIKE 'item_owner_%' ORDER BY name"
            ).fetchall()
        ]


def _strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_schema_creates_table_and_pins_triggers_idempotently(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    StateSchema(state_path=db, connect=lambda: _connect(db)).initialize()

    assert _item_owner_triggers(db) == EXPECTED_TRIGGERS, (
        "the item_owner triggers changed. CREATE TRIGGER IF NOT EXISTS means an existing orch.db keeps "
        "the old trigger, so rename the trigger and drop the old name in the same change, "
        "then update this pin"
    )
    with _connect(db) as connection:
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'item_owner'"
            ).fetchall()
        }
    assert "item_owner_item" in indexes


def test_check_and_unique_constraints(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO item_owner (
                    repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
                ) VALUES (?, '1', 'wait', 'other', '', 'max', ?, 'r-bad-owner', NULL)
                """,
                (REPO, NOW),
            )
        with pytest.raises(sqlite3.IntegrityError):
            _record_wait(connection, "1", owner="driver", wake_job_id=None, request_id="r-driver-no-wake")
        with pytest.raises(sqlite3.IntegrityError):
            _record_wait(connection, "1", owner="approver", wake_job_id="job-1", request_id="r-approver-wake")

        first = _record_wait(connection, "1", repo=MIXED_REPO, owner="driver", wake_job_id="job-1", request_id="req-dup")
        assert first.repo == REPO
        assert first.wake_job_id == "job-1"

        with pytest.raises(sqlite3.IntegrityError):
            _record_wait(connection, "1", repo=REPO, owner="approver", request_id="req-dup")

        other_ticket = _record_wait(connection, "2", owner="approver", request_id="req-dup")
        other_repo = _record_wait(connection, "1", repo="other/repo", owner="approver", request_id="req-dup")
        other_subject = _record_flag(connection, "1", "ship-failed", owner="approver", request_id="req-dup")
        assert len({first.seq, other_ticket.seq, other_repo.seq, other_subject.seq}) == 4


def test_newest_seq_wins_across_owner_flips_and_note_is_capped(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        first = _record_wait(
            connection,
            "10",
            owner="driver",
            note="driver pass 1",
            set_by="max",
            set_at=NOW - 30,
            request_id="req-1",
            wake_job_id="wake-1",
        )
        second = _record_wait(
            connection,
            "10",
            owner="approver",
            note="approver takes over",
            set_by="driver",
            set_at=NOW - 20,
            request_id="req-2",
        )
        long_note = "n" * (item_owner.NOTE_LIMIT + 50)
        third = _record_wait(
            connection,
            "10",
            repo=MIXED_REPO,
            owner="driver",
            note=long_note,
            set_by="max",
            set_at=NOW - 10,
            request_id="req-3",
            wake_job_id="wake-2",
        )

    assert first.seq < second.seq < third.seq
    assert third.note == "n" * item_owner.NOTE_LIMIT
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, MIXED_REPO, "10", item_owner.WAIT_SUBJECT) == third
        assert item_owner.read_current(connection) == {(REPO, "10", item_owner.WAIT_SUBJECT): third}


def test_workflow_state_change_clears_wait_owner(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "11", state="waiting-max")
        _record_wait(connection, "11", owner="approver", request_id="r-1")
        assert write_workflow_state(connection, REPO, "11", "building", source="test", at=NOW)
        assert item_owner.current_owner(connection, REPO, "11", item_owner.WAIT_SUBJECT) is None


def test_stuck_set_and_cleared_by_direct_update_and_upsert_clears_wait_owner(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "12", state="waiting-max", stuck=0)
        _record_wait(connection, "12", owner="approver", request_id="r-1")
        connection.execute(
            "UPDATE ticket_state SET stuck = 1 WHERE repo = ? AND ticket_id = '12'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "12", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "12", owner="driver", wake_job_id="w-1", request_id="r-2")
        connection.execute(
            "UPDATE ticket_state SET stuck = 0 WHERE repo = ? AND ticket_id = '12'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "12", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "12", owner="approver", request_id="r-3")
        connection.execute(
            """
            INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state)
            VALUES (?, '12', 0, 1, 'waiting-max')
            ON CONFLICT(repo, ticket_id) DO UPDATE SET stuck = excluded.stuck
            """,
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "12", item_owner.WAIT_SUBJECT) is None


def test_settle_same_workflow_state_while_clearing_stuck_clears_wait_owner(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "13", state="building", stuck=1)
        _record_wait(connection, "13", owner="approver", request_id="r-1")
        assert write_workflow_state(
            connection, REPO, "13", "building", source="settle", at=NOW, also={"stuck": 0}
        )
        assert item_owner.current_owner(connection, REPO, "13", item_owner.WAIT_SUBJECT) is None


@pytest.mark.parametrize(
    ("initial", "updated"),
    [
        (None, "a" * 40),
        ("a" * 40, None),
        ("a" * 40, "b" * 40),
    ],
)
def test_queue_hold_head_change_clears_wait_owner(
    tmp_path: Path, initial: str | None, updated: str | None
) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "14", state="merge-queue", queue_hold_head=initial)
        _record_wait(connection, "14", owner="approver", request_id="r-1")
        connection.execute(
            "UPDATE ticket_state SET queue_hold_head = ? WHERE repo = ? AND ticket_id = '14'",
            (updated, REPO),
        )
        assert item_owner.current_owner(connection, REPO, "14", item_owner.WAIT_SUBJECT) is None


@pytest.mark.parametrize(("initial", "updated"), [("q1", "q2"), ("q1", None)])
def test_paused_question_id_change_clears_wait_owner(
    tmp_path: Path, initial: str, updated: str | None
) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "15", state="waiting-max", paused_question_id=initial)
        _record_wait(connection, "15", owner="approver", request_id="r-1")
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = ? WHERE repo = ? AND ticket_id = '15'",
            (updated, REPO),
        )
        assert item_owner.current_owner(connection, REPO, "15", item_owner.WAIT_SUBJECT) is None


def test_deleting_ticket_state_clears_wait_owner(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "16", state="waiting-max")
        _record_wait(connection, "16", owner="approver", request_id="r-1")
        connection.execute("DELETE FROM ticket_state WHERE repo = ? AND ticket_id = '16'", (REPO,))
        assert item_owner.current_owner(connection, REPO, "16", item_owner.WAIT_SUBJECT) is None


def test_flag_clear_and_sync_only_clear_removed_flag(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "17", state="waiting-max")
        attention.raise_flag(connection, (REPO, "17", "ship-failed"), "boom", NOW - 50)
        attention.raise_flag(connection, (REPO, "17", "dedupe-dropped"), "dropped", NOW - 50)
        wait_rec = _record_wait(connection, "17", owner="approver", request_id="r-wait")
        ship_rec = _record_flag(connection, "17", "ship-failed", owner="approver", request_id="r-ship")
        dedupe_rec = _record_flag(connection, "17", "dedupe-dropped", owner="approver", request_id="r-dedupe")

        assert not attention.raise_flag(connection, (REPO, "17", "ship-failed"), "updated detail", NOW - 20)
        assert item_owner.current_owner(connection, REPO, "17", item_owner.flag_subject("ship-failed")) == ship_rec

        attention.sync(
            connection,
            reasons=("ship-failed", "dedupe-dropped"),
            repos=(REPO,),
            flags={(REPO, "17", "ship-failed"): "still failing", (REPO, "17", "dedupe-dropped"): "still dropped"},
            now=NOW - 10,
        )
        assert item_owner.current_owner(connection, REPO, "17", item_owner.flag_subject("ship-failed")) == ship_rec
        assert item_owner.current_owner(connection, REPO, "17", item_owner.flag_subject("dedupe-dropped")) == dedupe_rec

        assert attention.clear_flag(connection, (REPO, "17", "ship-failed"))
        assert item_owner.current_owner(connection, REPO, "17", item_owner.flag_subject("ship-failed")) is None
        assert item_owner.current_owner(connection, REPO, "17", item_owner.WAIT_SUBJECT) == wait_rec
        assert item_owner.current_owner(connection, REPO, "17", item_owner.flag_subject("dedupe-dropped")) == dedupe_rec

        attention.sync(
            connection,
            reasons=("dedupe-dropped",),
            repos=(REPO,),
            flags={},
            now=NOW,
        )
        assert item_owner.current_owner(connection, REPO, "17", item_owner.flag_subject("dedupe-dropped")) is None
        assert item_owner.current_owner(connection, REPO, "17", item_owner.WAIT_SUBJECT) == wait_rec


def test_unchanged_state_keeps_owner_and_clears_stay_isolated_across_case_and_keys(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "20", repo=MIXED_REPO, state="waiting-max", stuck=0, paused_question_id="q1")
        _seed_ticket(connection, "21", repo=REPO, state="waiting-max")
        _seed_ticket(connection, "20", repo="other/repo", state="waiting-max")
        attention.raise_flag(connection, (REPO, "20", "ship-failed"), "boom", NOW - 50)

        keep_20 = _record_wait(connection, "20", repo=MIXED_REPO, owner="approver", request_id="r-20")
        keep_21 = _record_wait(connection, "21", repo=REPO, owner="approver", request_id="r-21")
        keep_other = _record_wait(connection, "20", repo="other/repo", owner="approver", request_id="r-other")
        keep_flag = _record_flag(connection, "20", "ship-failed", repo=MIXED_REPO, owner="approver", request_id="r-f20")

        connection.execute(
            """
            UPDATE ticket_state
            SET gate_count = 3, review_round = 2, stuck_reason = 'note',
                workflow_state = 'waiting-max', stuck = 0, queue_hold_head = NULL, paused_question_id = 'q1'
            WHERE repo = ? AND ticket_id = '20'
            """,
            (MIXED_REPO,),
        )
        assert item_owner.current_owner(connection, MIXED_REPO, "20", item_owner.WAIT_SUBJECT) == keep_20

        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'building' WHERE repo = ? AND ticket_id = '20'",
            (MIXED_REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "20", item_owner.WAIT_SUBJECT) is None
        assert item_owner.current_owner(connection, REPO, "21", item_owner.WAIT_SUBJECT) == keep_21
        assert item_owner.current_owner(connection, "other/repo", "20", item_owner.WAIT_SUBJECT) == keep_other
        assert item_owner.current_owner(connection, REPO, "20", item_owner.flag_subject("ship-failed")) == keep_flag

        connection.execute(
            "INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at) VALUES (?, '22', 'ship-failed', 'x', ?)",
            (MIXED_REPO, NOW),
        )
        _record_flag(connection, "22", "ship-failed", repo=REPO, owner="approver", request_id="r-f22")
        connection.execute(
            "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = '22' AND reason = 'ship-failed'",
            (MIXED_REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "22", item_owner.flag_subject("ship-failed")) is None


def test_snapshot_publishes_wait_and_flag_owners_with_wakes_and_omits_absent_or_cleared(tmp_path: Path) -> None:
    db, queue = _init_db(tmp_path)
    wake_wait = _make_pull_wake(db, queue, "30", comment="c-wait")
    claimed_wait = claim_next(db, claimer="driver-alpha", now=lambda: NOW - 20)
    assert claimed_wait is not None
    assert finish_wake(db, wake_wait.id, lease_token=claimed_wait.lease_token, result="replied ok", now=lambda: NOW - 15)

    wake_flag = _make_pull_wake(db, queue, "34", comment="c-flag")
    claimed_flag = claim_next(db, claimer="driver-beta", now=lambda: NOW - 10)
    assert claimed_flag is not None

    with _connect(db) as connection:
        connection.execute(
            "INSERT INTO driver_inbox (job_id, inbox_repo, inbox_number, body, status, created_at) "
            "VALUES ('non-pull-wake', ?, 1, 'body', 'pending', ?)",
            (REPO, NOW - 5),
        )
        _seed_ticket(connection, "30", state="waiting-max", paused_question_id="q-30")
        _seed_ticket(connection, "31", state="building", stuck=1, stuck_reason="stuck")
        _seed_ticket(connection, "32", state="merge-queue", queue_hold_head="a" * 40)
        _seed_ticket(connection, "33", state="building", stuck=0)
        _seed_ticket(connection, "35", state="waiting-max")
        _seed_ticket(connection, "36", state="waiting-max")

        _record_wait(
            connection,
            "30",
            owner="driver",
            note="driver answering question",
            set_by="max",
            set_at=NOW - 25,
            request_id="r-30",
            wake_job_id=wake_wait.id,
        )
        _record_wait(
            connection,
            "31",
            owner="approver",
            note="max investigating",
            set_by="max",
            set_at=NOW - 24,
            request_id="r-31",
        )
        _record_wait(
            connection,
            "32",
            owner="driver",
            note="waiting on undelivered wake",
            set_by="max",
            set_at=NOW - 23,
            request_id="r-32",
            wake_job_id="missing-wake-job",
        )
        _record_wait(
            connection,
            "33",
            owner="approver",
            note="orphan wait owner",
            set_by="max",
            set_at=NOW - 22,
            request_id="r-33",
        )
        _record_wait(
            connection,
            "36",
            owner="driver",
            note="non pull wake",
            set_by="max",
            set_at=NOW - 21,
            request_id="r-36",
            wake_job_id="non-pull-wake",
        )

        attention.raise_flag(connection, (REPO, "34", "ship-failed"), "failed ship", NOW - 40)
        attention.raise_flag(connection, (REPO, "34", "dedupe-dropped"), "dropped", NOW - 35)
        attention.raise_flag(connection, (REPO, "34", "ci-silent"), "silent ci", NOW - 34)
        _record_flag(
            connection,
            "34",
            "ship-failed",
            owner="driver",
            note="driver retrying ship",
            set_by="max",
            set_at=NOW - 12,
            request_id="r-34-ship",
            wake_job_id=wake_flag.id,
        )
        _record_flag(
            connection,
            "34",
            "ci-silent",
            owner="approver",
            note="max took ci flag",
            set_by="max",
            set_at=NOW - 11,
            request_id="r-34-ci",
        )

    snapshot = _snapshot(tmp_path, db)
    tickets = {row["ticket_id"]: row for row in snapshot["tickets"]}
    assert tickets["30"]["owner"] == {
        "who": "driver",
        "note": "driver answering question",
        "by": "max",
        "at": NOW - 25,
        "wake": {
            "pull_state": "done",
            "claimed_by": "driver-alpha",
            "claimed_at": NOW - 20,
            "finished_at": NOW - 15,
            "result": "replied ok",
        },
    }
    assert tickets["31"]["owner"] == {
        "who": "approver",
        "note": "max investigating",
        "by": "max",
        "at": NOW - 24,
        "wake": None,
    }
    assert tickets["32"]["owner"] == {
        "who": "driver",
        "note": "waiting on undelivered wake",
        "by": "max",
        "at": NOW - 23,
        "wake": None,
    }
    assert tickets["36"]["owner"]["wake"] is None
    assert "owner" not in tickets["33"]
    assert "owner" not in tickets["35"]

    inbox = {(row["ticket_id"], row["reason"]): row for row in snapshot["driver_inbox"]}
    assert inbox[("34", "ship-failed")]["owner"] == {
        "who": "driver",
        "note": "driver retrying ship",
        "by": "max",
        "at": NOW - 12,
        "wake": {
            "pull_state": "claimed",
            "claimed_by": "driver-beta",
            "claimed_at": NOW - 10,
            "finished_at": None,
            "result": None,
        },
    }
    assert inbox[("34", "ci-silent")]["owner"] == {
        "who": "approver",
        "note": "max took ci flag",
        "by": "max",
        "at": NOW - 11,
        "wake": None,
    }
    assert "owner" not in inbox[("34", "dedupe-dropped")]

    with _connect(db) as connection:
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = 'q-31' WHERE repo = ? AND ticket_id = '30'",
            (REPO,),
        )
        connection.execute("UPDATE ticket_state SET stuck = 0 WHERE repo = ? AND ticket_id = '31'", (REPO,))
        attention.clear_flag(connection, (REPO, "34", "ship-failed"))
        attention.raise_flag(connection, (REPO, "34", "ship-failed"), "failed again", NOW - 1)

    after = _snapshot(tmp_path, db)
    tickets_after = {row["ticket_id"]: row for row in after["tickets"]}
    assert tickets_after["30"]["wait"] is not None
    assert "owner" not in tickets_after["30"]
    assert "owner" not in tickets_after["31"]
    inbox_after = {(row["ticket_id"], row["reason"]): row for row in after["driver_inbox"]}
    assert "owner" not in inbox_after[("34", "ship-failed")]


def test_snapshot_redacts_and_caps_every_owner_string(tmp_path: Path) -> None:
    db, queue = _init_db(tmp_path)
    wake = _make_pull_wake(db, queue, "40", comment="c-redact")
    claimed = claim_next(
        db,
        claimer=f"driver\x00 {SECRET} https://example.com/path alice@example.com " + "c" * 200,
        now=lambda: NOW - 20,
    )
    assert claimed is not None
    assert finish_wake(
        db,
        wake.id,
        lease_token=claimed.lease_token,
        result=f"done\x07 {SECRET} https://example.com/r bob@example.com " + "r" * 300,
        now=lambda: NOW - 10,
    )

    with _connect(db) as connection:
        _seed_ticket(connection, "40", state="waiting-max")
        attention.raise_flag(connection, (REPO, "40", "ship-failed"), "boom", NOW - 30)
        connection.execute(
            """
            INSERT INTO item_owner (
                repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
            ) VALUES (?, '40', 'wait', 'driver', ?, ?, ?, 'r-40', ?)
            """,
            (
                REPO,
                f"note\x01 {SECRET} https://secret.example/x carol@example.com " + "n" * 600,
                f"by\x02 {SECRET} https://by.example/y dave@example.com " + "b" * 200,
                NOW - 15,
                wake.id,
            ),
        )
        connection.execute(
            """
            INSERT INTO item_owner (
                repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
            ) VALUES (?, '40', 'flag:ship-failed', 'approver', ?, ?, ?, 'r-40-flag', NULL)
            """,
            (
                REPO,
                f"flag-note\x03 {SECRET} https://flag.example/z erin@example.com " + "f" * 600,
                f"flag-by\x04 {SECRET} https://flag-by.example/w frank@example.com " + "g" * 200,
                NOW - 14,
            ),
        )

    snapshot = _snapshot(tmp_path, db)
    wait_owner = {row["ticket_id"]: row for row in snapshot["tickets"]}["40"]["owner"]
    flag_owner = {(row["ticket_id"], row["reason"]): row for row in snapshot["driver_inbox"]}[
        ("40", "ship-failed")
    ]["owner"]
    for owner in (wait_owner, flag_owner):
        dumped = json.dumps(owner)
        assert SECRET not in dumped
        assert "https://" not in dumped
        assert "example.com" not in dumped
        assert not any(ch in dumped for ch in ("\x00", "\x01", "\x02", "\x03", "\x04", "\x07"))
        assert len(owner["note"]) <= item_owner.NOTE_LIMIT
        assert len(owner["by"]) <= 120
        for text in _strings(owner):
            assert text == redact(text)
    assert len(wait_owner["wake"]["claimed_by"]) <= 120
    assert len(wait_owner["wake"]["result"]) <= 200


def test_ensure_table_without_target_tables_skips_triggers(tmp_path: Path) -> None:
    db = tmp_path / "bare.db"
    with sqlite3.connect(db) as connection:
        item_owner.ensure_table(connection)
        rec = _record_wait(connection, "1", owner="approver", request_id="r-bare")
        assert item_owner.current_owner(connection, REPO, "1", item_owner.WAIT_SUBJECT) == rec
    assert _item_owner_triggers(db) == []


def test_legacy_db_without_item_owner_table_reads_cleanly(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "50", state="waiting-max")
        attention.raise_flag(connection, (REPO, "50", "ship-failed"), "boom", NOW - 30)
        for name, _ in EXPECTED_TRIGGERS:
            connection.execute(f"DROP TRIGGER IF EXISTS {name}")
        connection.execute("DROP TABLE item_owner")

        assert item_owner.read_current(connection) == {}
        assert item_owner.current_owner(connection, REPO, "50", item_owner.WAIT_SUBJECT) is None

    assert _item_owner_triggers(db) == []
    snapshot = _snapshot(tmp_path, db)
    tickets = {row["ticket_id"]: row for row in snapshot["tickets"]}
    assert "owner" not in tickets["50"]
    inbox = {(row["ticket_id"], row["reason"]): row for row in snapshot["driver_inbox"]}
    assert "owner" not in inbox[("50", "ship-failed")]


def test_holds_gate_clears_wait_owner_when_hold_head_or_reasons_change(tmp_path: Path) -> None:
    dispatcher, _queue, _actions = ship_hold_setup(tmp_path)
    db = tmp_path / "d.db"
    with _connect(db) as connection:
        _seed_ticket(connection, "42", repo="owner/repo", state="review")

    first_approve = hold_approve(HOLD_HEAD, "101")
    dispatcher.holds.gate(
        ship_snapshot(first_approve, head=HOLD_HEAD, files=("src/view/Board.tsx",)),
        first_approve,
        HOLD_HEAD,
    )
    with _connect(db) as connection:
        keep = _record_wait(connection, "42", repo="owner/repo", owner="approver", request_id="r-hold-1")

    snap = _snapshot(tmp_path, db)
    ticket = {row["ticket_id"]: row for row in snap["tickets"]}["42"]
    assert ticket["wait"] == {"why": "awaiting-ok", "comment_id": "101", "detail": None}
    assert ticket["owner"]["who"] == "approver"

    dispatcher.holds.gate(
        ship_snapshot(first_approve, head=HOLD_HEAD, files=("src/view/Board.tsx",)),
        first_approve,
        HOLD_HEAD,
    )
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) == keep

    second_approve = hold_approve(HOLD_NEW_HEAD, "102")
    dispatcher.holds.gate(
        ship_snapshot(second_approve, head=HOLD_NEW_HEAD, files=("src/view/Board.tsx",)),
        second_approve,
        HOLD_NEW_HEAD,
    )
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None
    snap_new_head = _snapshot(tmp_path, db)
    ticket_new_head = {row["ticket_id"]: row for row in snap_new_head["tickets"]}["42"]
    assert ticket_new_head["wait"] == {"why": "awaiting-ok", "comment_id": "102", "detail": None}
    assert "owner" not in ticket_new_head

    with _connect(db) as connection:
        _record_wait(connection, "42", repo="owner/repo", owner="approver", request_id="r-hold-2")
    dispatcher.holds.gate(
        ship_snapshot(
            second_approve,
            head=HOLD_NEW_HEAD,
            labels=("factory:hold",),
            files=("src/view/Board.tsx",),
        ),
        second_approve,
        HOLD_NEW_HEAD,
    )
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None
    snap_reasons = _snapshot(tmp_path, db)
    ticket_reasons = {row["ticket_id"]: row for row in snap_reasons["tickets"]}["42"]
    assert ticket_reasons["wait"] == {"why": "awaiting-ok", "comment_id": "102", "detail": None}
    assert "owner" not in ticket_reasons


def test_set_stuck_in_transaction_clears_wait_owner_when_stuck_identity_changes(tmp_path: Path) -> None:
    dispatcher, _queue, _actions = ship_hold_setup(tmp_path)
    db = tmp_path / "d.db"
    with _connect(db) as connection:
        _seed_ticket(connection, "42", repo="owner/repo", state="building")
        dispatcher._set_stuck_in_transaction(
            connection,
            repo="owner/repo",
            ticket_id="42",
            source_comment_id="101",
            timeout_seconds=300,
            reason="device-lagging",
        )
        keep = _record_wait(connection, "42", repo="owner/repo", owner="approver", request_id="r-stuck-1")

    snap = _snapshot(tmp_path, db)
    ticket = {row["ticket_id"]: row for row in snap["tickets"]}["42"]
    assert ticket["wait"] == {"why": "stuck", "comment_id": "101", "detail": "device-lagging"}
    assert ticket["owner"]["who"] == "approver"

    with _connect(db) as connection:
        dispatcher._set_stuck_in_transaction(
            connection,
            repo="owner/repo",
            ticket_id="42",
            source_comment_id="101",
            timeout_seconds=600,
            reason="device-lagging",
        )
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) == keep

        dispatcher._set_stuck_in_transaction(
            connection,
            repo="owner/repo",
            ticket_id="42",
            source_comment_id="102",
            timeout_seconds=300,
            reason="route-same-family",
        )
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None

    snap_both = _snapshot(tmp_path, db)
    ticket_both = {row["ticket_id"]: row for row in snap_both["tickets"]}["42"]
    assert ticket_both["wait"] == {"why": "stuck", "comment_id": "102", "detail": "route-same-family"}
    assert "owner" not in ticket_both

    with _connect(db) as connection:
        _record_wait(connection, "42", repo="owner/repo", owner="approver", request_id="r-stuck-2")
        dispatcher._set_stuck_in_transaction(
            connection,
            repo="owner/repo",
            ticket_id="42",
            source_comment_id="103",
            timeout_seconds=300,
            reason="route-same-family",
        )
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "42", repo="owner/repo", owner="approver", request_id="r-stuck-3")
        dispatcher._set_stuck_in_transaction(
            connection,
            repo="owner/repo",
            ticket_id="42",
            source_comment_id="103",
            timeout_seconds=300,
            reason="fresh-reason",
        )
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None


def test_record_queue_hold_keeps_owner_on_repeat_poll_and_clears_on_new_approval(tmp_path: Path) -> None:
    dispatcher, _queue, _actions = ship_hold_setup(tmp_path)
    db = tmp_path / "d.db"
    first_approve = hold_approve(HOLD_HEAD, "101")
    ticket = ship_snapshot(first_approve, head=HOLD_HEAD, files=("src/view/Board.tsx",))
    decision = dispatcher.holds.decision(ticket, HOLD_HEAD)

    with _connect(db) as connection:
        _seed_ticket(connection, "42", repo="owner/repo", state="merge-queue", approve_comment_id="101")
        row = connection.execute(
            "SELECT * FROM ticket_state WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()
    assert row is not None

    dispatcher._record_queue_hold(ticket, row, HOLD_HEAD, decision)
    with _connect(db) as connection:
        keep = _record_wait(connection, "42", repo="owner/repo", owner="approver", request_id="r-qhold-1")

    snap = _snapshot(tmp_path, db)
    snap_ticket = {item["ticket_id"]: item for item in snap["tickets"]}["42"]
    assert snap_ticket["wait"] == {"why": "awaiting-ok", "comment_id": "101", "detail": None}
    assert snap_ticket["owner"]["who"] == "approver"

    dispatcher._record_queue_hold(ticket, row, HOLD_HEAD, decision)
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) == keep

    second_approve = hold_approve(HOLD_HEAD, "102")
    ticket_next = ship_snapshot(second_approve, head=HOLD_HEAD, files=("src/view/Board.tsx",))
    with _connect(db) as connection:
        connection.execute(
            "UPDATE ticket_state SET approve_comment_id = '102' WHERE repo = 'owner/repo' AND ticket_id = '42'"
        )
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) == keep
        row_next = connection.execute(
            "SELECT * FROM ticket_state WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()
    assert row_next is not None

    dispatcher._record_queue_hold(ticket_next, row_next, HOLD_HEAD, decision)
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None
    snap_after = _snapshot(tmp_path, db)
    snap_ticket_after = {item["ticket_id"]: item for item in snap_after["tickets"]}["42"]
    assert snap_ticket_after["wait"] == {"why": "awaiting-ok", "comment_id": "102", "detail": None}
    assert "owner" not in snap_ticket_after


def test_ship_holds_sql_triggers_clear_only_on_identity_changes(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "60", state="awaiting-ok")
        _seed_ticket(connection, "61", state="awaiting-ok")
        attention.raise_flag(connection, (REPO, "60", "ship-failed"), "boom", NOW - 30)
        _record_wait(connection, "60", owner="approver", request_id="r-sh-ins")
        keep_61 = _record_wait(connection, "61", owner="approver", request_id="r-sh-61")
        keep_flag = _record_flag(connection, "60", "ship-failed", owner="approver", request_id="r-sh-flag")

        connection.execute(
            """
            INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at)
            VALUES (?, '60', ?, 'max-login', 'paths', '201', ?)
            """,
            (MIXED_REPO, HOLD_HEAD, NOW - 20),
        )
        assert item_owner.current_owner(connection, REPO, "60", item_owner.WAIT_SUBJECT) is None
        assert item_owner.current_owner(connection, REPO, "61", item_owner.WAIT_SUBJECT) == keep_61
        assert item_owner.current_owner(connection, REPO, "60", item_owner.flag_subject("ship-failed")) == keep_flag

        keep_60 = _record_wait(connection, "60", owner="approver", request_id="r-sh-held-at")
        connection.execute(
            "UPDATE ship_holds SET held_at = ? WHERE repo = ? AND ticket_id = '60'",
            (NOW - 5, MIXED_REPO),
        )
        assert item_owner.current_owner(connection, REPO, "60", item_owner.WAIT_SUBJECT) == keep_60

        for idx, (column, value) in enumerate(
            [
                ("head", HOLD_NEW_HEAD),
                ("approver", "other-approver"),
                ("reasons", "visual-qa-review"),
                ("approve_comment_id", "202"),
            ],
            start=1,
        ):
            _record_wait(connection, "60", owner="approver", request_id=f"r-sh-upd-{idx}")
            connection.execute(
                f"UPDATE ship_holds SET {column} = ? WHERE repo = ? AND ticket_id = '60'",
                (value, MIXED_REPO),
            )
            assert item_owner.current_owner(connection, REPO, "60", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "60", owner="approver", request_id="r-sh-del")
        connection.execute("DELETE FROM ship_holds WHERE repo = ? AND ticket_id = '60'", (MIXED_REPO,))
        assert item_owner.current_owner(connection, REPO, "60", item_owner.WAIT_SUBJECT) is None
        assert item_owner.current_owner(connection, REPO, "61", item_owner.WAIT_SUBJECT) == keep_61
        assert item_owner.current_owner(connection, REPO, "60", item_owner.flag_subject("ship-failed")) == keep_flag

        _seed_ticket(connection, "62", state="awaiting-ok")
        connection.execute(
            """
            INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at)
            VALUES (?, '62', ?, 'max-login', 'paths', '210', ?)
            """,
            (REPO, HOLD_HEAD, NOW - 20),
        )
        _record_wait(connection, "62", owner="approver", request_id="r-sh-vqa")
        connection.execute(
            "UPDATE ship_holds SET reasons = 'paths,visual-qa-review' WHERE repo = ? AND ticket_id = '62'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "62", item_owner.WAIT_SUBJECT) is None

    snap = _snapshot(tmp_path, db)
    ticket_62 = {row["ticket_id"]: row for row in snap["tickets"]}["62"]
    assert ticket_62["wait"] == {"why": "visual-qa-review", "comment_id": "210", "detail": "visual-qa-review"}
    assert "owner" not in ticket_62


@pytest.mark.parametrize(
    ("outcome", "state", "expected_why"),
    [
        ("capped-review", "capped", "capped"),
        ("blocked-review", "blocked", "blocked"),
        ("waiting-max-repeat", "waiting-max", "repeat-stop"),
        ("waiting-max-unsat", "waiting-max", "unsat"),
    ],
)
def test_review_events_sql_triggers_clear_wait_owner_and_keep_unrelated(
    tmp_path: Path, outcome: str, state: str, expected_why: str
) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "70", state=state, paused_question_id="301")
        _record_wait(connection, "70", owner="approver", request_id="r-re-ins")

        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, '70', '301', ?)",
            (REPO, outcome),
        )
        assert item_owner.current_owner(connection, REPO, "70", item_owner.WAIT_SUBJECT) is None

    snap = _snapshot(tmp_path, db)
    ticket = {row["ticket_id"]: row for row in snap["tickets"]}["70"]
    assert ticket["wait"] == {"why": expected_why, "comment_id": "301", "detail": None}
    assert "owner" not in ticket

    with _connect(db) as connection:
        keep = _record_wait(connection, "70", owner="approver", request_id="r-re-keep")
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, '70', '300', 'queued-review-fix')",
            (REPO,),
        )
        connection.execute(
            "UPDATE review_events SET comment_id = '300b' WHERE repo = ? AND ticket_id = '70' AND comment_id = '300'",
            (REPO,),
        )
        connection.execute(
            "DELETE FROM review_events WHERE repo = ? AND ticket_id = '70' AND comment_id = '300b'",
            (REPO,),
        )
        connection.execute(
            "UPDATE review_events SET qa_failed = '[]' WHERE repo = ? AND ticket_id = '70' AND comment_id = '301'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "70", item_owner.WAIT_SUBJECT) == keep

        connection.execute(
            "UPDATE review_events SET comment_id = '302' WHERE repo = ? AND ticket_id = '70' AND comment_id = '301'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "70", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "70", owner="approver", request_id="r-re-out")
        connection.execute(
            "UPDATE review_events SET outcome = 'queued-review-fix' WHERE repo = ? AND ticket_id = '70' AND comment_id = '302'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "70", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "70", owner="approver", request_id="r-re-in")
        connection.execute(
            "UPDATE review_events SET outcome = ? WHERE repo = ? AND ticket_id = '70' AND comment_id = '302'",
            (outcome, REPO),
        )
        assert item_owner.current_owner(connection, REPO, "70", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "70", owner="approver", request_id="r-re-del")
        connection.execute(
            "DELETE FROM review_events WHERE repo = ? AND ticket_id = '70' AND comment_id = '302'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "70", item_owner.WAIT_SUBJECT) is None


def test_plan_events_sql_triggers_clear_waiting_max_size_and_keep_unrelated(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "80", state="waiting-max", paused_question_id="401")
        keep = _record_wait(connection, "80", owner="approver", request_id="r-pe-keep")

        connection.execute(
            "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, '80', '400', 'auto-split')",
            (REPO,),
        )
        connection.execute(
            "UPDATE plan_events SET comment_id = '400b' WHERE repo = ? AND ticket_id = '80' AND comment_id = '400'",
            (REPO,),
        )
        connection.execute(
            "DELETE FROM plan_events WHERE repo = ? AND ticket_id = '80' AND comment_id = '400b'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "80", item_owner.WAIT_SUBJECT) == keep

        connection.execute(
            "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, '80', '401', 'waiting-max-size')",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "80", item_owner.WAIT_SUBJECT) is None

    snap = _snapshot(tmp_path, db)
    ticket = {row["ticket_id"]: row for row in snap["tickets"]}["80"]
    assert ticket["wait"] == {"why": "plan-size", "comment_id": "401", "detail": None}
    assert "owner" not in ticket

    with _connect(db) as connection:
        _record_wait(connection, "80", owner="approver", request_id="r-pe-upd-id")
        connection.execute(
            "UPDATE plan_events SET comment_id = '402' WHERE repo = ? AND ticket_id = '80' AND comment_id = '401'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "80", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "80", owner="approver", request_id="r-pe-upd-out")
        connection.execute(
            "UPDATE plan_events SET outcome = 'auto-split' WHERE repo = ? AND ticket_id = '80' AND comment_id = '402'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "80", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "80", owner="approver", request_id="r-pe-upd-in")
        connection.execute(
            "UPDATE plan_events SET outcome = 'waiting-max-size' WHERE repo = ? AND ticket_id = '80' AND comment_id = '402'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "80", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "80", owner="approver", request_id="r-pe-del")
        connection.execute(
            "DELETE FROM plan_events WHERE repo = ? AND ticket_id = '80' AND comment_id = '402'",
            (REPO,),
        )
        assert item_owner.current_owner(connection, REPO, "80", item_owner.WAIT_SUBJECT) is None
