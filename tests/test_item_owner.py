from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from lib import attention, item_owner, settings_apply
from lib.dashboard import collect_snapshot, redact
from lib.dispatch.schema import StateSchema
from lib.dispatch.transitions import write_workflow_state
from lib.dispatcher import Dispatcher
from lib.grok_delivery import PullDriverDelivery
from lib.orch_yml import DriverInbox, Project
from lib.orchestrator_pull import claim_next, enqueue_pull_wake, finish_wake
from lib.pr_title import SOURCES_TABLE
from lib.queue import ACTIONS, Job, JobRequest, SQLiteJobQueue
from lib.schema import AUT0_REPO
from tests.test_account_doctor import poller
from tests.test_dispatcher import TRUSTED_LOGINS, FakeReviewActions, RaisingGrokDelivery
from tests.test_driver_inbox import InboxIssue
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


FAULT_REQUEST = {
    "id": "fault-request-00000001", "actor": "maxharris1", "requested_at": "2026-01-15T20:04:00Z",
    "target": "owner", "op": "fault", "fault": "unreachable", "device": "pc",
    "text": "pc cannot be reached",
}


@pytest.mark.parametrize(("fault", "device"), [("unreachable", "pc"), ("down", None),
                                               ("old-code", None), ("ci-pool", None)])
def test_parse_fault_request(fault: str, device: str | None) -> None:
    body = {**FAULT_REQUEST, "fault": fault, "device": device, "text": "故障 🚀"}
    request = settings_apply.parse_request(json.dumps(body).encode(), body["id"])
    assert isinstance(request, item_owner.OwnerFaultRequest)
    assert (request.id, request.actor, request.requested_at, request.target, request.op,
            request.fault, request.device, request.text) == (
                body["id"], body["actor"], body["requested_at"], "owner", "fault", fault, device, body["text"])


@pytest.mark.parametrize("changes", [
    {"id": "wrong-id"}, {"requested_at": "yesterday"}, {"actor": "\ud800"},
    {"fault": ...}, {"fault": "other"}, {"fault": []}, {"device": ...}, {"device": None},
    {"device": "PC"}, {"device": "../pc"}, {"device": "x" * 64}, {"device": True},
    {"device": "[redacted-url]"}, {"device": "a[redacted-token]"},
    {"device": "a" * 48 + "-[redacted-token]"},
    {"fault": "down", "device": "pc"}, {"fault": "ci-pool", "device": False},
    {"text": ...}, {"text": None}, {"text": ""}, {"text": "\udfff"},
    {"repo": REPO}, {"note": "forged note"},
])
def test_parse_fault_request_refuses_invalid_envelope(changes: dict) -> None:
    body = {key: value for key, value in (FAULT_REQUEST | changes).items() if value is not ...}
    with pytest.raises(settings_apply.BadRequest):
        settings_apply.parse_request(json.dumps(body).encode(), FAULT_REQUEST["id"])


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
    state: str | None = "waiting-max",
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
    assert tickets["30"]["actions"] == ["answer", "close"]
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


def test_repeat_stuck_keeps_wait_owner_until_stuck_identity_changes(tmp_path: Path) -> None:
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
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) == keep

    repeated = _snapshot(tmp_path, db)
    current = {row["ticket_id"]: row for row in repeated["tickets"]}["42"]
    assert current["wait"] == ticket["wait"]
    assert current["owner"]["who"] == "approver"

    with _connect(db) as connection:
        connection.execute(
            "UPDATE ticket_state SET stuck_source_comment_id = '102' "
            "WHERE repo = 'owner/repo' AND ticket_id = '42'"
        )
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None

        _record_wait(connection, "42", repo="owner/repo", owner="approver", request_id="r-stuck-2")
        connection.execute(
            "UPDATE ticket_state SET stuck_reason = 'fresh-reason' "
            "WHERE repo = 'owner/repo' AND ticket_id = '42'"
        )
        assert item_owner.current_owner(connection, "owner/repo", "42", item_owner.WAIT_SUBJECT) is None

    changed = _snapshot(tmp_path, db)
    current = {row["ticket_id"]: row for row in changed["tickets"]}["42"]
    assert current["wait"] == {"why": "stuck", "comment_id": "102", "detail": "fresh-reason"}
    assert "owner" not in current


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


_DEFAULT_EXPECT = object()


def _pass_request(
    request_id: str,
    ticket_id: str,
    *,
    repo: str = REPO,
    actor: str = "maxharris1",
    subject: str = item_owner.WAIT_SUBJECT,
    expect: object = _DEFAULT_EXPECT,
    note: str = "",
) -> item_owner.OwnerPassRequest:
    if expect is _DEFAULT_EXPECT:
        expect = {"state": "waiting-max", "why": "question", "comment_id": "q-101"} if subject == item_owner.WAIT_SUBJECT else None
    return item_owner.OwnerPassRequest(
        id=request_id,
        actor=actor,
        requested_at="2026-12-02T20:00:00Z",
        repo=repo,
        ticket_id=ticket_id,
        subject=subject,
        expect=expect,
        note=note,
    )


def _pass_jobs(db: Path) -> list[sqlite3.Row]:
    with _connect(db) as connection:
        return list(
            connection.execute(
                "SELECT * FROM jobs WHERE action = 'passed-to-driver' ORDER BY created_at, id"
            ).fetchall()
        )


def _snapshot_wait_expect(tmp_path: Path, db: Path) -> dict:
    ticket, = _snapshot(tmp_path, db)["tickets"]
    wait = ticket["wait"]
    return {"state": ticket["state"], "why": wait["why"], "comment_id": wait["comment_id"]}


def _seed_review_stop(connection: sqlite3.Connection, state: str) -> None:
    _seed_ticket(connection, "101", state=state, paused_question_id="202")
    connection.execute(
        "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, '101', 'stop-101', ?)",
        (REPO, f"{state}-review"),
    )


@pytest.mark.parametrize("state", [None, "capped", "blocked"], ids=["stuck-intake", "capped", "blocked"])
def test_pass_snapshot_and_take_preserve_raw_cause_and_link(tmp_path: Path, state: str | None) -> None:
    db, _ = _init_db(tmp_path)
    pr_url = f"https://github.com/{REPO}/pull/101"
    with _connect(db) as connection:
        if state is None:
            raw_id = "stuck-101"
            _seed_ticket(connection, "101", state=None, stuck=1, stuck_source_comment_id=raw_id)
            expected = {"state": "intake", "why": "stuck", "comment_id": None}
        else:
            raw_id = "stop-101"
            _seed_review_stop(connection, state)
            expected = {"state": state, "why": state, "comment_id": "202"}
        connection.executemany(
            "INSERT INTO comment_links (repo, ticket_id, comment_id, link) VALUES (?, '101', ?, ?)",
            [(REPO, raw_id, f"{pr_url}#issuecomment-101"), (REPO, "202", f"{pr_url}#issuecomment-202")],
        )

    expect = _snapshot_wait_expect(tmp_path, db)
    assert expect == expected
    req = _pass_request("req-pass-snapshot-01", "101", expect=expect)
    outcome = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW)
    assert outcome.result == "applied", outcome
    with _connect(db) as connection:
        owner = item_owner.current_owner(connection, REPO, "101", item_owner.WAIT_SUBJECT)
    assert owner is not None and owner.owner == "driver"
    job, = _pass_jobs(db)
    detail = json.loads(job["detail"])
    assert detail["comment_id"] == raw_id
    assert detail["link"] == f"{pr_url}#issuecomment-101"

    take_expect = _snapshot_wait_expect(tmp_path, db)
    assert take_expect == expected
    take = item_owner.OwnerTakeRequest(
        "req-take-snapshot-01", req.actor, req.requested_at,
        (item_owner.OwnerItem(REPO, "101", "wait", take_expect),),
    )
    taken = item_owner.apply_take(db, take, approver="maxharris1", now=NOW + 1)
    assert (taken.result, taken.previous, taken.new) == ("applied", "driver", "approver")
    with _connect(db) as connection:
        owner = item_owner.current_owner(connection, REPO, "101", "wait")
        assert owner is not None and owner.owner == "approver" and owner.wake_job_id is None
        assert connection.execute("SELECT * FROM jobs").fetchall() == [job]


def _assert_pass_refused_changed(db: Path, expect: dict) -> None:
    req = _pass_request("req-pass-snapshot-02", "101", expect=expect)
    outcome = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW)
    assert (outcome.result, outcome.error) == ("refused", "changed")
    assert _pass_jobs(db) == []
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, REPO, "101", item_owner.WAIT_SUBJECT) is None


def test_pass_snapshot_refuses_stale_numeric_fallback(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_review_stop(connection, "capped")

    expect = _snapshot_wait_expect(tmp_path, db)
    assert expect["comment_id"] == "202"
    with _connect(db) as connection:
        connection.execute(
            "UPDATE ticket_state SET paused_question_id = '203' WHERE repo = ? AND ticket_id = '101'", (REPO,)
        )

    _assert_pass_refused_changed(db, expect)


def test_pass_snapshot_refuses_unrelated_nonnumeric_id(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "101", paused_question_id="question-101")

    expect = _snapshot_wait_expect(tmp_path, db)
    assert expect["comment_id"] is None
    _assert_pass_refused_changed(db, {**expect, "comment_id": "unrelated-question"})


def test_pass_sets_driver_and_queues_one_wake(tmp_path: Path) -> None:
    assert "passed-to-driver" in ACTIONS
    db, queue = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "101", repo=MIXED_REPO, state="waiting-max", paused_question_id="q-101")

    req = _pass_request("req-pass-0001-abcdef", "101", repo=REPO, note="use the simpler default")
    outcome = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW)

    assert outcome.result == "applied"
    assert outcome.error is None
    assert outcome.previous == "approver"
    assert outcome.new == "driver"
    assert outcome.actor == "maxharris1"
    assert outcome.wake_job_id is not None

    with _connect(db) as connection:
        rec = item_owner.current_owner(connection, MIXED_REPO, "101", item_owner.WAIT_SUBJECT)
    assert rec is not None
    assert rec.owner == "driver"
    assert rec.note == "use the simpler default"
    assert rec.set_by == "maxharris1"
    assert rec.set_at == NOW
    assert rec.request_id == req.id
    assert rec.wake_job_id == outcome.wake_job_id

    jobs = _pass_jobs(db)
    assert len(jobs) == 1
    job_row = jobs[0]
    assert job_row["id"] == outcome.wake_job_id
    assert job_row["repo"] == MIXED_REPO
    assert job_row["ticket_id"] == "101"
    assert job_row["recipient"] == "grok"
    assert job_row["dedupe_key"] == item_owner.pass_dedupe_key(req.id)
    assert job_row["source_comment_id"] == item_owner.pass_dedupe_key(req.id)
    assert job_row["timeout_seconds"] == item_owner.WAKE_TIMEOUT_SECONDS
    detail = json.loads(job_row["detail"])
    assert set(detail) == {"subject", "state", "why", "comment_id", "note", "by", "detail", "link"}
    assert detail["subject"] == "wait"
    assert detail["state"] == "waiting-max"
    assert detail["why"] == "question"
    assert detail["comment_id"] == "q-101"
    assert detail["note"] == "use the simpler default"
    assert detail["by"] == "maxharris1"
    assert detail["link"] == f"https://github.com/{MIXED_REPO}/pull/101"
    for phrase in ("maxharris1", MIXED_REPO, "101", "question", "q-101", "use the simpler default", "normal handoffs"):
        assert phrase in detail["detail"]

    snap_before = _snapshot(tmp_path, db)
    ticket_before = {row["ticket_id"]: row for row in snap_before["tickets"]}["101"]
    assert ticket_before["owner"] == {
        "who": "driver",
        "note": "use the simpler default",
        "by": "maxharris1",
        "at": NOW,
        "wake": None,
    }

    dispatcher = Dispatcher(
        db,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=PullDriverDelivery(),
    )
    dispatcher._deliver_grok_jobs(set())

    claimed = claim_next(db, claimer="driver-orch", now=lambda: NOW + 5)
    assert claimed is not None
    assert claimed.job_id == outcome.wake_job_id
    assert claimed.wake["action"] == "passed-to-driver"
    assert claimed.wake["ticket_id"] == "101"
    claimed_detail = json.loads(claimed.wake["detail"])
    assert claimed_detail["comment_id"] == "q-101"
    assert claimed_detail["note"] == "use the simpler default"

    snap_after = _snapshot(tmp_path, db)
    ticket_after = {row["ticket_id"]: row for row in snap_after["tickets"]}["101"]
    assert ticket_after["owner"]["wake"] == {
        "pull_state": "claimed",
        "claimed_by": "driver-orch",
        "claimed_at": NOW + 5,
        "finished_at": None,
        "result": None,
    }


def test_second_pass_is_refused_already_passed_and_queues_nothing(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "102", state="waiting-max", paused_question_id="q-101")

    first = item_owner.apply_pass(
        db,
        _pass_request("req-pass-0001-abcdef", "102", note="first tab"),
        approver="maxharris1",
        now=NOW,
    )
    second = item_owner.apply_pass(
        db,
        _pass_request("req-pass-0002-abcdef", "102", note="second tab"),
        approver="maxharris1",
        now=NOW + 1,
    )

    assert first.result == "applied"
    assert second == item_owner.PassOutcome(
        result="refused",
        error="already-passed",
        previous="driver",
        new="driver",
        actor="maxharris1",
        wake_job_id=None,
    )
    assert len(_pass_jobs(db)) == 1
    with _connect(db) as connection:
        rows = connection.execute("SELECT * FROM item_owner").fetchall()
        assert len(rows) == 1
        assert rows[0]["note"] == "first tab"


def test_replayed_pass_after_crash_queues_nothing(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "103", state="waiting-max", paused_question_id="q-101")

    req = _pass_request("req-pass-replay-0001", "103", note="initial pass")
    first = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW)
    assert first.result == "applied"
    assert first.wake_job_id is not None

    replay_same_state = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW + 5)
    assert replay_same_state == first
    assert len(_pass_jobs(db)) == 1

    with _connect(db) as connection:
        taken = _record_wait(
            connection,
            "103",
            owner="approver",
            note="max took back",
            set_by="maxharris1",
            set_at=NOW + 10,
            request_id="req-take-0001",
        )

    replay_after_take = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW + 15)
    assert replay_after_take == first
    assert len(_pass_jobs(db)) == 1
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, REPO, "103", item_owner.WAIT_SUBJECT) == taken

    with _connect(db) as connection:
        assert write_workflow_state(connection, REPO, "103", "building", source="test", at=NOW + 20)
        assert item_owner.current_owner(connection, REPO, "103", item_owner.WAIT_SUBJECT) is None

    replay_after_clear = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW + 25)
    assert replay_after_clear == first
    assert len(_pass_jobs(db)) == 1
    with _connect(db) as connection:
        assert item_owner.current_owner(connection, REPO, "103", item_owner.WAIT_SUBJECT) is None


def test_pass_after_take_queues_a_new_wake_with_the_new_note(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "104", state="waiting-max", paused_question_id="q-101")

    first = item_owner.apply_pass(
        db,
        _pass_request("req-pass-flip-0001", "104", note="first note"),
        approver="maxharris1",
        now=NOW,
    )
    with _connect(db) as connection:
        _record_wait(
            connection,
            "104",
            owner="approver",
            note="taking a look",
            set_by="maxharris1",
            set_at=NOW + 10,
            request_id="req-take-flip-0001",
        )
    second = item_owner.apply_pass(
        db,
        _pass_request("req-pass-flip-0002", "104", note="second note"),
        approver="maxharris1",
        now=NOW + 20,
    )

    assert first.result == "applied"
    assert second.result == "applied"
    assert second.wake_job_id is not None
    assert second.wake_job_id != first.wake_job_id
    jobs = _pass_jobs(db)
    assert len(jobs) == 2
    assert json.loads(jobs[1]["detail"])["note"] == "second note"
    with _connect(db) as connection:
        rec = item_owner.current_owner(connection, REPO, "104", item_owner.WAIT_SUBJECT)
    assert rec is not None
    assert rec.owner == "driver"
    assert rec.note == "second note"
    assert rec.wake_job_id == second.wake_job_id


def test_pass_on_flag_defaults_to_already_passed_and_succeeds_after_take(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "105", state="building")
        attention.raise_flag(connection, (REPO, "105", "ship-failed"), "merge failed", NOW - 30)

    subject = item_owner.flag_subject("ship-failed")
    for idx, expect in enumerate(
        (None, {}, {"reason": "ship-failed"}, {"state": None, "why": "ship-failed", "comment_id": None}),
        start=1,
    ):
        refused = item_owner.apply_pass(
            db,
            _pass_request(f"req-flag-def-{idx:04d}", "105", subject=subject, expect=expect),
            approver="maxharris1",
            now=NOW,
        )
        assert refused == item_owner.PassOutcome(
            result="refused",
            error="already-passed",
            previous="driver",
            new="driver",
            actor="maxharris1",
            wake_job_id=None,
        )
    assert _pass_jobs(db) == []

    stale_reason = item_owner.apply_pass(
        db,
        _pass_request("req-flag-stale-0001", "105", subject=subject, expect={"reason": "other"}),
        approver="maxharris1",
        now=NOW,
    )
    assert stale_reason == item_owner.PassOutcome("refused", "changed", None, None, "maxharris1")

    stale_why = item_owner.apply_pass(
        db,
        _pass_request(
            "req-flag-stale-0002",
            "105",
            subject=subject,
            expect={"state": None, "why": "other", "comment_id": None},
        ),
        approver="maxharris1",
        now=NOW,
    )
    assert stale_why == item_owner.PassOutcome("refused", "changed", None, None, "maxharris1")

    with _connect(db) as connection:
        _record_flag(connection, "105", "ship-failed", owner="approver", set_by="maxharris1", request_id="take-f1")

    applied = item_owner.apply_pass(
        db,
        _pass_request(
            "req-flag-pass-0001",
            "105",
            subject=subject,
            expect={"reason": "ship-failed"},
            note="retry merge",
        ),
        approver="maxharris1",
        now=NOW + 5,
    )
    assert applied.result == "applied"
    assert applied.previous == "approver"
    assert applied.new == "driver"
    assert applied.wake_job_id is not None

    jobs = _pass_jobs(db)
    assert len(jobs) == 1
    detail = json.loads(jobs[0]["detail"])
    assert detail["subject"] == "flag:ship-failed"
    assert detail["state"] == "building"
    assert detail["why"] == "ship-failed"
    assert detail["comment_id"] is None
    assert detail["note"] == "retry merge"

    missing = item_owner.apply_pass(
        db,
        _pass_request("req-flag-miss-0001", "105", subject=item_owner.flag_subject("ci-silent"), expect=None),
        approver="maxharris1",
        now=NOW + 6,
    )
    assert missing == item_owner.PassOutcome("refused", "not-waiting", None, None, "maxharris1")


def test_pass_redacts_secret_in_note_and_allows_empty_note(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "106", state="waiting-max", paused_question_id="q-101")
        _seed_ticket(connection, "107", state="waiting-max", paused_question_id="q-101")

    too_long = item_owner.apply_pass(
        db,
        _pass_request("req-pass-long-0001", "106", note="x" * (item_owner.NOTE_LIMIT + 1)),
        approver="maxharris1",
        now=NOW,
    )
    assert too_long == item_owner.PassOutcome("refused", "bad-note", None, None, "maxharris1")
    assert _pass_jobs(db) == []

    with_secret = item_owner.apply_pass(
        db,
        _pass_request("req-pass-sec-0001", "106", note=f"  use {SECRET} now  "),
        approver="maxharris1",
        now=NOW,
    )
    assert with_secret.result == "applied"
    with _connect(db) as connection:
        rec = item_owner.current_owner(connection, REPO, "106", item_owner.WAIT_SUBJECT)
    assert rec is not None
    assert SECRET not in rec.note
    assert rec.note == redact(f"use {SECRET} now")
    job_detail = json.loads(_pass_jobs(db)[0]["detail"])
    assert SECRET not in json.dumps(job_detail)
    assert job_detail["note"] == rec.note

    empty_note = item_owner.apply_pass(
        db,
        _pass_request("req-pass-emp-0001", "107", note=""),
        approver="maxharris1",
        now=NOW + 1,
    )
    assert empty_note.result == "applied"
    empty_detail = json.loads(_pass_jobs(db)[1]["detail"])
    assert empty_detail["note"] == ""
    assert "no note" in empty_detail["detail"]


def test_pass_refuses_stale_expect_non_waiting_and_non_approver(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "108", state="waiting-max", paused_question_id="q-101")
        _seed_ticket(connection, "109", state="building", stuck=0)

    non_approver = item_owner.apply_pass(
        db,
        _pass_request("req-pass-auth-0001", "108", actor=f"bot {SECRET}"),
        approver="maxharris1",
        now=NOW,
    )
    assert non_approver == item_owner.PassOutcome("refused", "not-approver", None, None, "(other)")

    for idx, bad_expect in enumerate(
        (
            None,
            {},
            {"state": "waiting-max", "why": "question"},
            {"state": "waiting-max", "why": "question", "comment_id": 123},
            {"state": 1, "why": "question", "comment_id": None},
        ),
        start=1,
    ):
        bad = item_owner.apply_pass(
            db,
            _pass_request(f"req-pass-bexp-{idx:04d}", "108", expect=bad_expect),
            approver="maxharris1",
            now=NOW,
        )
        assert bad == item_owner.PassOutcome("refused", "bad-expect", None, None, "maxharris1")

    for idx, bad_flag_expect in enumerate(
        (
            "ship-failed",
            {"reason": 123},
            {"state": "building", "why": "ship-failed", "comment_id": None},
            {"extra": "key"},
        ),
        start=1,
    ):
        bad = item_owner.apply_pass(
            db,
            _pass_request(
                f"req-flag-bexp-{idx:04d}",
                "108",
                subject=item_owner.flag_subject("ship-failed"),
                expect=bad_flag_expect,
            ),
            approver="maxharris1",
            now=NOW,
        )
        assert bad == item_owner.PassOutcome("refused", "bad-expect", None, None, "maxharris1")

    for idx, stale in enumerate(
        (
            {"state": "awaiting-ok", "why": "question", "comment_id": "q-101"},
            {"state": "waiting-max", "why": "plan-size", "comment_id": "q-101"},
            {"state": "waiting-max", "why": "question", "comment_id": "q-999"},
        ),
        start=1,
    ):
        changed = item_owner.apply_pass(
            db,
            _pass_request(f"req-pass-chg-{idx:04d}", "108", expect=stale),
            approver="maxharris1",
            now=NOW,
        )
        assert changed == item_owner.PassOutcome("refused", "changed", None, None, "maxharris1")

    not_waiting = item_owner.apply_pass(
        db,
        _pass_request("req-pass-nw-0001", "109"),
        approver="maxharris1",
        now=NOW,
    )
    assert not_waiting == item_owner.PassOutcome("refused", "not-waiting", None, None, "maxharris1")

    missing = item_owner.apply_pass(
        db,
        _pass_request("req-pass-miss-0001", "999"),
        approver="maxharris1",
        now=NOW,
    )
    assert missing == item_owner.PassOutcome("refused", "not-waiting", None, None, "maxharris1")
    assert _pass_jobs(db) == []


def test_passed_to_driver_failed_job_is_marked_handled_by_t6_without_retry(tmp_path: Path) -> None:
    world = poller(tmp_path, sign_ins=False)
    world.dispatcher.grok_delivery = RaisingGrokDelivery(OSError("webhook down"))
    db = Path(world.queue.path)
    with _connect(db) as connection:
        _seed_ticket(connection, "110", repo="owner/factory", state="waiting-max", paused_question_id="q-101")

    outcome = item_owner.apply_pass(
        db,
        _pass_request("req-pass-t6-0001", "110", repo="owner/factory", note="decide it"),
        approver="maxharris1",
        now=60.0,
    )
    assert outcome.result == "applied"

    world.poll(60.0)
    for at in (item_owner.WAKE_TIMEOUT_SECONDS + 60.0, item_owner.WAKE_TIMEOUT_SECONDS + 120.0):
        world.poll(at)
        with _connect(db) as connection:
            rows = [
                tuple(row)
                for row in connection.execute(
                    "SELECT action, state, failure_handled, attempt FROM jobs ORDER BY created_at"
                )
            ]
        assert rows == [("passed-to-driver", "failed", 1, 1)]


def test_pass_refusal_leaves_older_db_without_item_owner_and_replay_checks_subject(
    tmp_path: Path,
) -> None:
    db = tmp_path / "legacy.db"
    SQLiteJobQueue(db, clock=lambda: NOW)
    refused = item_owner.apply_pass(
        db,
        _pass_request("req-legacy-unauth-1", "111", actor="claude-bot"),
        approver="maxharris1",
        now=NOW,
    )
    assert refused == item_owner.PassOutcome("refused", "not-approver", None, None, "(other)")
    with _connect(db) as connection:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_owner'"
        ).fetchone()
    assert row is None

    db2, _ = _init_db(tmp_path / "replay-subject")
    with _connect(db2) as connection:
        _seed_ticket(connection, "112", state="waiting-max", paused_question_id="q-101")
    first = item_owner.apply_pass(
        db2,
        _pass_request("req-subj-0001-abcdef", "112", note="take this"),
        approver="maxharris1",
        now=NOW,
    )
    assert first.result == "applied"
    with _connect(db2) as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'building', paused_question_id = NULL "
            "WHERE repo = ? AND ticket_id = '112'",
            (REPO,),
        )
    wrong_subject = item_owner.apply_pass(
        db2,
        _pass_request(
            "req-subj-0001-abcdef",
            "112",
            subject=item_owner.flag_subject("ship-failed"),
        ),
        approver="maxharris1",
        now=NOW + 5,
    )
    assert wrong_subject == item_owner.PassOutcome("refused", "not-waiting", None, None, "maxharris1")
    assert len(_pass_jobs(db2)) == 1


def test_pass_dedupe_dropped_flag_preserves_flag_history_and_refuses_repeat(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "120", state="building")
        attention.raise_flag(connection, (REPO, "120", attention.DEDUPE_DROPPED), "dropped", NOW - 30)
        taken = _record_flag(
            connection,
            "120",
            attention.DEDUPE_DROPPED,
            owner="approver",
            note="checking dropped job",
            set_by="maxharris1",
            set_at=NOW - 10,
            request_id="req-take-dd-0001",
        )

    subject = item_owner.flag_subject(attention.DEDUPE_DROPPED)
    first = item_owner.apply_pass(
        db,
        _pass_request(
            "req-pass-dd-0001",
            "120",
            subject=subject,
            expect={"reason": attention.DEDUPE_DROPPED},
            note="requeue the dropped step",
        ),
        approver="maxharris1",
        now=NOW,
    )
    second = item_owner.apply_pass(
        db,
        _pass_request(
            "req-pass-dd-0002",
            "120",
            subject=subject,
            expect={"reason": attention.DEDUPE_DROPPED},
            note="second tab",
        ),
        approver="maxharris1",
        now=NOW + 1,
    )

    assert first.result == "applied"
    assert first.error is None
    assert first.wake_job_id is not None
    assert second == item_owner.PassOutcome(
        result="refused",
        error="already-passed",
        previous="driver",
        new="driver",
        actor="maxharris1",
        wake_job_id=None,
    )
    assert len(_pass_jobs(db)) == 1
    with _connect(db) as connection:
        flags = [
            tuple(row)
            for row in connection.execute(
                "SELECT repo, ticket_id, reason FROM needs_attention ORDER BY reason"
            ).fetchall()
        ]
        history = [
            (row["owner"], row["request_id"], row["wake_job_id"])
            for row in connection.execute(
                "SELECT owner, request_id, wake_job_id FROM item_owner "
                "WHERE lower(repo) = ? AND ticket_id = '120' AND subject = ? ORDER BY seq",
                (REPO, subject),
            ).fetchall()
        ]
    assert flags == [(REPO, "120", attention.DEDUPE_DROPPED)]
    assert history == [
        ("approver", taken.request_id, None),
        ("driver", "req-pass-dd-0001", first.wake_job_id),
    ]


def test_pass_wait_and_other_flag_preserve_unrelated_dedupe_dropped_flag(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "121", state="waiting-max", paused_question_id="q-121")
        attention.raise_flag(connection, (REPO, "121", attention.DEDUPE_DROPPED), "dropped", NOW - 40)
        attention.raise_flag(connection, (REPO, "121", "ship-failed"), "merge failed", NOW - 30)
        dd_owner = _record_flag(
            connection,
            "121",
            attention.DEDUPE_DROPPED,
            owner="approver",
            set_by="maxharris1",
            set_at=NOW - 20,
            request_id="req-take-dd-121",
        )
        _record_flag(
            connection,
            "121",
            "ship-failed",
            owner="approver",
            set_by="maxharris1",
            set_at=NOW - 15,
            request_id="req-take-sf-121",
        )

    wait_pass = item_owner.apply_pass(
        db,
        _pass_request(
            "req-pass-wait-121",
            "121",
            expect={"state": "waiting-max", "why": "question", "comment_id": "q-121"},
            note="answer the question",
        ),
        approver="maxharris1",
        now=NOW,
    )
    flag_pass = item_owner.apply_pass(
        db,
        _pass_request(
            "req-pass-sf-121",
            "121",
            subject=item_owner.flag_subject("ship-failed"),
            expect={"reason": "ship-failed"},
            note="retry ship",
        ),
        approver="maxharris1",
        now=NOW + 1,
    )

    assert wait_pass.result == "applied"
    assert flag_pass.result == "applied"
    with _connect(db) as connection:
        reasons = [
            row["reason"]
            for row in connection.execute(
                "SELECT reason FROM needs_attention WHERE repo = ? AND ticket_id = '121' ORDER BY reason",
                (REPO,),
            ).fetchall()
        ]
        current_dd = item_owner.current_owner(
            connection, REPO, "121", item_owner.flag_subject(attention.DEDUPE_DROPPED)
        )
    assert reasons == [attention.DEDUPE_DROPPED, "ship-failed"]
    assert current_dd == dd_owner


def test_pass_wait_wake_carries_remembered_cause_link_for_pull_and_cross_repo_inbox(
    tmp_path: Path,
) -> None:
    ask_url = "https://github.com/other/repo/pull/42#issuecomment-42"
    db_pull, queue_pull = _init_db(tmp_path / "pull")
    with _connect(db_pull) as connection:
        _seed_ticket(connection, "42", repo="other/repo", state="waiting-max", paused_question_id="q-42")
        connection.execute(
            "INSERT INTO comment_links (repo, ticket_id, comment_id, link) VALUES (?, ?, ?, ?)",
            ("other/repo", "42", "q-42", ask_url),
        )

    outcome = item_owner.apply_pass(
        db_pull,
        _pass_request(
            "req-pass-link-pull-1",
            "42",
            repo="other/repo",
            expect={"state": "waiting-max", "why": "question", "comment_id": "q-42"},
            note="take default",
        ),
        approver="maxharris1",
        now=NOW,
    )
    assert outcome.result == "applied"

    pull_dispatcher = Dispatcher(
        db_pull,
        queue_pull,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=PullDriverDelivery(),
    )
    pull_dispatcher.reconcile_jobs()

    claimed = claim_next(db_pull, claimer="driver-orch", now=lambda: NOW + 5)
    assert claimed is not None
    claimed_detail = json.loads(claimed.wake["detail"])
    assert claimed_detail["comment_id"] == "q-42"
    assert claimed_detail["note"] == "take default"
    assert claimed_detail["link"] == ask_url

    db_inbox, queue_inbox = _init_db(tmp_path / "inbox")
    aut0_ask_url = "https://linear.app/aut0/issue/AUT-42/jane-roe-intake#comment-42"
    with _connect(db_inbox) as connection:
        _seed_ticket(connection, "42", repo="other/repo", state="waiting-max", paused_question_id="q-42")
        connection.execute(
            "INSERT INTO comment_links (repo, ticket_id, comment_id, link) VALUES (?, ?, ?, ?)",
            ("other/repo", "42", "q-42", ask_url),
        )
        _seed_ticket(connection, "AUT-42", repo=AUT0_REPO, state="waiting-max", paused_question_id="q-aut-42")
        connection.execute(
            "INSERT INTO comment_links (repo, ticket_id, comment_id, link) VALUES (?, ?, ?, ?)",
            (AUT0_REPO, "AUT-42", "q-aut-42", aut0_ask_url),
        )
        connection.execute(
            f"INSERT INTO {SOURCES_TABLE} (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
            (AUT0_REPO, "AUT-42", "AUT-42", "99"),
        )

    other_outcome = item_owner.apply_pass(
        db_inbox,
        _pass_request(
            "req-pass-link-inb-01",
            "42",
            repo="other/repo",
            expect={"state": "waiting-max", "why": "question", "comment_id": "q-42"},
            note="take default",
        ),
        approver="maxharris1",
        now=NOW,
    )
    aut0_outcome = item_owner.apply_pass(
        db_inbox,
        _pass_request(
            "req-pass-link-inb-02",
            "AUT-42",
            repo=AUT0_REPO,
            expect={"state": "waiting-max", "why": "question", "comment_id": "q-aut-42"},
            note="take default",
        ),
        approver="maxharris1",
        now=NOW + 1,
    )
    assert other_outcome.result == "applied"
    assert aut0_outcome.result == "applied"

    inbox_issue = InboxIssue()
    inbox = DriverInbox("owner/inbox", 7)
    inbox_dispatcher = Dispatcher(
        db_inbox,
        queue_inbox,
        trusted_logins=TRUSTED_LOGINS,
        review_actions={"owner/inbox": inbox_issue},
        grok_delivery=RaisingGrokDelivery(AssertionError("inbox-only project must not use grok_delivery")),
        projects=(
            Project("other/repo", driver_inbox=inbox, grok_webhook=False),
            Project(AUT0_REPO, driver_inbox=inbox, grok_webhook=False),
        ),
    )
    inbox_dispatcher.reconcile_jobs()

    assert len(inbox_issue.posts) == 2
    by_header = {body.splitlines()[0]: body.splitlines() for _, _, body in inbox_issue.posts}
    assert by_header["**Wake: passed-to-driver** on other/repo 42"][:4] == [
        "**Wake: passed-to-driver** on other/repo 42",
        "PR: https://github.com/other/repo/pull/42",
        f"Cause: {ask_url}",
        "Detail: (left out: wake from another repo)",
    ]
    assert by_header[f"**Wake: passed-to-driver** on {AUT0_REPO} AUT-42"][:4] == [
        f"**Wake: passed-to-driver** on {AUT0_REPO} AUT-42",
        f"PR: https://github.com/{AUT0_REPO}/pull/99",
        "Cause: https://linear.app/aut0/issue/AUT-42#comment-42",
        "Detail: (left out: Aut0 wakes carry IDs and links only)",
    ]
    assert "jane" not in "\n".join(by_header[f"**Wake: passed-to-driver** on {AUT0_REPO} AUT-42"]).lower()


def test_pass_wake_falls_back_to_ticket_url_when_cause_comment_link_absent(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "201", state="waiting-max", paused_question_id="q-201")
        _seed_ticket(connection, "202", state="building")
        attention.raise_flag(connection, (REPO, "202", attention.DEDUPE_DROPPED), "dropped", NOW - 30)
        _record_flag(connection, "202", attention.DEDUPE_DROPPED, owner="approver", request_id="t-202")
        connection.execute(
            "INSERT INTO comment_links (repo, ticket_id, comment_id, link) VALUES (?, ?, ?, ?)",
            (REPO, "202", "go-1", f"https://github.com/{REPO}/pull/202#issuecomment-1"),
        )
        _seed_ticket(connection, "AUT-203", repo=AUT0_REPO, state="building")
        attention.raise_flag(connection, (AUT0_REPO, "AUT-203", "ship-failed"), "boom", NOW - 30)
        _record_flag(connection, "AUT-203", "ship-failed", repo=AUT0_REPO, owner="approver", request_id="t-203")
        connection.execute(
            "INSERT INTO comment_links (repo, ticket_id, comment_id, link) VALUES (?, ?, ?, ?)",
            (AUT0_REPO, "AUT-203", "go-2", "https://linear.app/aut0/issue/AUT-203/title#comment-2"),
        )
        _seed_ticket(connection, "AUT-204", repo=AUT0_REPO, state="building")
        attention.raise_flag(connection, (AUT0_REPO, "AUT-204", "ship-failed"), "boom", NOW - 30)
        _record_flag(connection, "AUT-204", "ship-failed", repo=AUT0_REPO, owner="approver", request_id="t-204")
        connection.execute(
            f"INSERT INTO {SOURCES_TABLE} (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
            (AUT0_REPO, "AUT-204", "AUT-204", "204"),
        )
        _seed_ticket(connection, "AUT-205", repo=AUT0_REPO, state="building")
        attention.raise_flag(connection, (AUT0_REPO, "AUT-205", "ship-failed"), "boom", NOW - 30)
        _record_flag(connection, "AUT-205", "ship-failed", repo=AUT0_REPO, owner="approver", request_id="t-205")

    cases = [
        (
            _pass_request(
                "req-pass-fb-0201",
                "201",
                expect={"state": "waiting-max", "why": "question", "comment_id": "q-201"},
            ),
            f"https://github.com/{REPO}/pull/201",
        ),
        (
            _pass_request(
                "req-pass-fb-0202",
                "202",
                subject=item_owner.flag_subject(attention.DEDUPE_DROPPED),
                expect={"reason": attention.DEDUPE_DROPPED},
            ),
            f"https://github.com/{REPO}/pull/202",
        ),
        (
            _pass_request(
                "req-pass-fb-0203",
                "AUT-203",
                repo=AUT0_REPO,
                subject=item_owner.flag_subject("ship-failed"),
                expect={"reason": "ship-failed"},
            ),
            "https://linear.app/aut0/issue/AUT-203/title",
        ),
        (
            _pass_request(
                "req-pass-fb-0204",
                "AUT-204",
                repo=AUT0_REPO,
                subject=item_owner.flag_subject("ship-failed"),
                expect={"reason": "ship-failed"},
            ),
            f"https://github.com/{AUT0_REPO}/pull/204",
        ),
        (
            _pass_request(
                "req-pass-fb-0205",
                "AUT-205",
                repo=AUT0_REPO,
                subject=item_owner.flag_subject("ship-failed"),
                expect={"reason": "ship-failed"},
            ),
            f"comment:{item_owner.pass_dedupe_key('req-pass-fb-0205')}",
        ),
    ]
    for req, expected_link in cases:
        outcome = item_owner.apply_pass(db, req, approver="maxharris1", now=NOW)
        assert outcome.result == "applied"
        with _connect(db) as connection:
            row = connection.execute(
                "SELECT detail FROM jobs WHERE id = ?", (outcome.wake_job_id,)
            ).fetchone()
        assert row is not None
        assert json.loads(row["detail"])["link"] == expected_link


def test_apply_pass_on_a_flag_leaves_an_unset_workflow_state_unset(tmp_path: Path) -> None:
    db, _ = _init_db(tmp_path)
    with _connect(db) as connection:
        _seed_ticket(connection, "140", state=None)
        attention.raise_flag(connection, (REPO, "140", "ship-failed"), "failed ship", NOW - 40)
        _record_flag(connection, "140", "ship-failed", owner="approver", request_id="r-140")

    outcome = item_owner.apply_pass(
        db, _pass_request("pass-req-140", "140", subject="flag:ship-failed"), approver="maxharris1", now=NOW
    )

    assert outcome.result == "applied"
    (job,) = _pass_jobs(db)
    assert json.loads(job["detail"])["state"] is None
