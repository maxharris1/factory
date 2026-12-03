"""Ownership records for waiting items (`wait` and `flag:<reason>`) in orch.db."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Literal

from lib import max_actions
from lib.dashboard_config import is_approver
from lib.pr_title import SOURCES_TABLE
from lib.queue import JobRequest, SQLiteJobQueue

Owner = Literal["approver", "driver"]
OWNERS: tuple[Owner, ...] = ("approver", "driver")
OWNER_OPS: tuple[Literal["pass"], ...] = ("pass",)
WAIT_SUBJECT = "wait"
FLAG_PREFIX = "flag:"
NOTE_LIMIT = 500
PASS_DEDUPE_PREFIX = "owner-pass:"
WAKE_TIMEOUT_SECONDS = 24 * 60 * 60
_OTHER_ACTOR = "(other)"
_URL = re.compile(r"https://[^\s<>()\[\]`]+")
_PASS_REQUIRED_KEYS = frozenset(
    {"id", "actor", "requested_at", "target", "op", "repo", "ticket_id", "subject", "expect"}
)
_PASS_ALLOWED_KEYS = _PASS_REQUIRED_KEYS | frozenset({"note"})
_WAIT_EXPECT_KEYS = frozenset({"state", "why", "comment_id"})
Key = tuple[str, str, str]


def flag_subject(reason: str) -> str:
    return f"{FLAG_PREFIX}{reason}"


def pass_dedupe_key(request_id: str) -> str:
    return f"{PASS_DEDUPE_PREFIX}{request_id}"


@dataclass(frozen=True)
class OwnerPassRequest:
    id: str
    actor: str
    requested_at: str
    repo: str
    ticket_id: str
    subject: str
    expect: object
    note: str = ""
    op: ClassVar[Literal["pass"]] = "pass"
    target: ClassVar[Literal["owner"]] = "owner"


@dataclass(frozen=True)
class PassOutcome:
    result: Literal["applied", "refused"]
    error: str | None
    previous: Owner | None
    new: Owner | None
    actor: str
    wake_job_id: str | None = None


@dataclass(frozen=True)
class OwnerRecord:
    seq: int
    repo: str
    ticket_id: str
    subject: str
    owner: Owner
    note: str
    set_by: str
    set_at: float
    request_id: str
    wake_job_id: str | None


@dataclass(frozen=True)
class _TriggerSpec:
    table: str
    name: str
    event: str
    ref: Literal["OLD", "NEW"] = "OLD"
    when: str | None = None
    subject_sql: str = "'wait'"


_PLAN_WAIT_OUTCOME = "'waiting-max-size'"
_REVIEW_WAIT_OUTCOMES = "('waiting-max-repeat', 'waiting-max-unsat', 'capped-review', 'blocked-review')"

_TRIGGERS: tuple[_TriggerSpec, ...] = (
    _TriggerSpec(
        table="ticket_state",
        name="item_owner_clear_wait_update",
        event=(
            "AFTER UPDATE OF workflow_state, stuck, queue_hold_head, paused_question_id,\n"
            "    stuck_source_comment_id, stuck_reason"
        ),
        when=(
            "NEW.workflow_state IS NOT OLD.workflow_state\n"
            "  OR NEW.stuck IS NOT OLD.stuck\n"
            "  OR NEW.queue_hold_head IS NOT OLD.queue_hold_head\n"
            "  OR NEW.paused_question_id IS NOT OLD.paused_question_id\n"
            "  OR (NEW.stuck != 0 AND (\n"
            "      NEW.stuck_source_comment_id IS NOT OLD.stuck_source_comment_id\n"
            "      OR NEW.stuck_reason IS NOT OLD.stuck_reason\n"
            "  ))"
        ),
    ),
    _TriggerSpec(
        table="ticket_state",
        name="item_owner_clear_wait_delete",
        event="AFTER DELETE",
    ),
    _TriggerSpec(
        table="ship_holds",
        name="item_owner_clear_wait_hold_insert",
        event="AFTER INSERT",
        ref="NEW",
    ),
    _TriggerSpec(
        table="ship_holds",
        name="item_owner_clear_wait_hold_update",
        event="AFTER UPDATE OF head, approver, reasons, approve_comment_id",
        when=(
            "NEW.head IS NOT OLD.head\n"
            "  OR NEW.approver IS NOT OLD.approver\n"
            "  OR NEW.reasons IS NOT OLD.reasons\n"
            "  OR NEW.approve_comment_id IS NOT OLD.approve_comment_id"
        ),
    ),
    _TriggerSpec(
        table="ship_holds",
        name="item_owner_clear_wait_hold_delete",
        event="AFTER DELETE",
    ),
    _TriggerSpec(
        table="plan_events",
        name="item_owner_clear_wait_plan_event_insert",
        event="AFTER INSERT",
        ref="NEW",
        when=f"NEW.outcome = {_PLAN_WAIT_OUTCOME}",
    ),
    _TriggerSpec(
        table="plan_events",
        name="item_owner_clear_wait_plan_event_update",
        event="AFTER UPDATE OF comment_id, outcome",
        when=(
            "(NEW.comment_id IS NOT OLD.comment_id OR NEW.outcome IS NOT OLD.outcome)\n"
            f"  AND (NEW.outcome = {_PLAN_WAIT_OUTCOME} OR OLD.outcome = {_PLAN_WAIT_OUTCOME})"
        ),
    ),
    _TriggerSpec(
        table="plan_events",
        name="item_owner_clear_wait_plan_event_delete",
        event="AFTER DELETE",
        when=f"OLD.outcome = {_PLAN_WAIT_OUTCOME}",
    ),
    _TriggerSpec(
        table="review_events",
        name="item_owner_clear_wait_review_event_insert",
        event="AFTER INSERT",
        ref="NEW",
        when=f"NEW.outcome IN {_REVIEW_WAIT_OUTCOMES}",
    ),
    _TriggerSpec(
        table="review_events",
        name="item_owner_clear_wait_review_event_update",
        event="AFTER UPDATE OF comment_id, outcome",
        when=(
            "(NEW.comment_id IS NOT OLD.comment_id OR NEW.outcome IS NOT OLD.outcome)\n"
            "  AND (\n"
            f"      NEW.outcome IN {_REVIEW_WAIT_OUTCOMES}\n"
            f"      OR OLD.outcome IN {_REVIEW_WAIT_OUTCOMES}\n"
            "  )"
        ),
    ),
    _TriggerSpec(
        table="review_events",
        name="item_owner_clear_wait_review_event_delete",
        event="AFTER DELETE",
        when=f"OLD.outcome IN {_REVIEW_WAIT_OUTCOMES}",
    ),
    _TriggerSpec(
        table="needs_attention",
        name="item_owner_clear_flag_delete",
        event="AFTER DELETE",
        subject_sql="'flag:' || OLD.reason",
    ),
)


def _render_trigger(spec: _TriggerSpec) -> str:
    lines = [
        f"CREATE TRIGGER IF NOT EXISTS {spec.name}",
        f"{spec.event} ON {spec.table}",
    ]
    if spec.when is not None:
        lines.append(f"WHEN {spec.when}")
    lines.extend(
        (
            "BEGIN",
            "DELETE FROM item_owner",
            f"WHERE lower(repo) = lower({spec.ref}.repo) "
            f"AND ticket_id = {spec.ref}.ticket_id "
            f"AND subject = {spec.subject_sql};",
            "END",
        )
    )
    return "\n".join(lines)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _record_from_row(row: tuple) -> OwnerRecord:
    seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id = row
    return OwnerRecord(
        seq=int(seq),
        repo=str(repo),
        ticket_id=str(ticket_id),
        subject=str(subject),
        owner=owner,
        note=str(note),
        set_by=str(set_by),
        set_at=float(set_at),
        request_id=str(request_id),
        wake_job_id=None if wake_job_id is None else str(wake_job_id),
    )


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS item_owner (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            owner TEXT NOT NULL CHECK (owner IN ('approver', 'driver')),
            note TEXT NOT NULL,
            set_by TEXT NOT NULL,
            set_at REAL NOT NULL,
            request_id TEXT NOT NULL,
            wake_job_id TEXT,
            CHECK ((owner = 'driver') = (wake_job_id IS NOT NULL)),
            UNIQUE (request_id, repo, ticket_id, subject)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS item_owner_item
        ON item_owner (repo, ticket_id, subject, seq)
        """
    )
    existing: dict[str, bool] = {}
    for spec in _TRIGGERS:
        if spec.table not in existing:
            existing[spec.table] = _table_exists(connection, spec.table)
        if existing[spec.table]:
            connection.execute(_render_trigger(spec))


def record_owner(
    connection: sqlite3.Connection,
    *,
    repo: str,
    ticket_id: str,
    subject: str,
    owner: Owner,
    note: str,
    set_by: str,
    set_at: float,
    request_id: str,
    wake_job_id: str | None = None,
) -> OwnerRecord:
    stored_repo = repo.lower()
    stored_note = note[:NOTE_LIMIT]
    stored_at = float(set_at)
    cursor = connection.execute(
        """
        INSERT INTO item_owner (
            repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (stored_repo, ticket_id, subject, owner, stored_note, set_by, stored_at, request_id, wake_job_id),
    )
    assert cursor.lastrowid is not None
    return OwnerRecord(
        seq=int(cursor.lastrowid),
        repo=stored_repo,
        ticket_id=ticket_id,
        subject=subject,
        owner=owner,
        note=stored_note,
        set_by=set_by,
        set_at=stored_at,
        request_id=request_id,
        wake_job_id=wake_job_id,
    )


def read_current(connection: sqlite3.Connection) -> dict[Key, OwnerRecord]:
    if not _table_exists(connection, "item_owner"):
        return {}
    rows = connection.execute(
        """
        SELECT seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
        FROM (
            SELECT seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY lower(repo), ticket_id, subject
                       ORDER BY seq DESC
                   ) AS rn
            FROM item_owner
        )
        WHERE rn = 1
        """
    ).fetchall()
    records: dict[Key, OwnerRecord] = {}
    for row in rows:
        record = _record_from_row(tuple(row))
        records[(record.repo.casefold(), record.ticket_id, record.subject)] = record
    return records


def current_owner(
    connection: sqlite3.Connection, repo: str, ticket_id: str, subject: str
) -> OwnerRecord | None:
    if not _table_exists(connection, "item_owner"):
        return None
    row = connection.execute(
        """
        SELECT seq, repo, ticket_id, subject, owner, note, set_by, set_at, request_id, wake_job_id
        FROM item_owner
        WHERE lower(repo) = ? AND ticket_id = ? AND subject = ?
        ORDER BY seq DESC
        LIMIT 1
        """,
        (repo.lower(), ticket_id, subject),
    ).fetchone()
    return None if row is None else _record_from_row(tuple(row))


def parse_request(
    data: dict,
    stem: str,
    *,
    requested_at_re: re.Pattern[str],
) -> OwnerPassRequest:
    keys = frozenset(data)
    if not (_PASS_REQUIRED_KEYS <= keys <= _PASS_ALLOWED_KEYS):
        raise ValueError("bad-keys")
    op = data.get("op")
    if not isinstance(op, str) or op not in OWNER_OPS:
        raise ValueError("bad-op")
    for key in ("id", "actor", "requested_at", "repo", "ticket_id", "subject"):
        if not isinstance(data[key], str):
            raise ValueError(f"bad-{key}")
    for key in ("repo", "ticket_id", "subject"):
        if not data[key]:
            raise ValueError(f"bad-{key}")
    if data["id"] != stem:
        raise ValueError("id-not-file-name")
    if requested_at_re.fullmatch(data["requested_at"]) is None:
        raise ValueError("bad-requested_at")
    subject = data["subject"]
    if subject != WAIT_SUBJECT and not (
        subject.startswith(FLAG_PREFIX) and len(subject) > len(FLAG_PREFIX)
    ):
        raise ValueError("bad-subject")
    note = data.get("note", "")
    if not isinstance(note, str):
        raise ValueError("bad-note")
    return OwnerPassRequest(
        id=data["id"],
        actor=data["actor"],
        requested_at=data["requested_at"],
        repo=data["repo"],
        ticket_id=data["ticket_id"],
        subject=subject,
        expect=data["expect"],
        note=note,
    )


def _valid_expect(subject: str, expect: object) -> bool:
    if subject == WAIT_SUBJECT:
        if not isinstance(expect, dict) or set(expect) != _WAIT_EXPECT_KEYS:
            return False
        comment_id = expect["comment_id"]
        return (
            isinstance(expect["state"], str)
            and isinstance(expect["why"], str)
            and (comment_id is None or isinstance(comment_id, str))
        )
    if expect is None:
        return True
    if not isinstance(expect, dict):
        return False
    if not expect:
        return True
    if set(expect) == {"reason"}:
        return isinstance(expect["reason"], str)
    if set(expect) == _WAIT_EXPECT_KEYS:
        return (
            expect["state"] is None
            and isinstance(expect["why"], str)
            and expect["comment_id"] is None
        )
    return False


def _replay_outcome(
    connection: sqlite3.Connection,
    request: OwnerPassRequest,
    *,
    approver: str,
) -> PassOutcome | None:
    if _table_exists(connection, "item_owner"):
        row = connection.execute(
            """
            SELECT owner, set_by, wake_job_id
            FROM item_owner
            WHERE request_id = ? AND lower(repo) = ? AND ticket_id = ? AND subject = ?
              AND owner = 'driver'
            LIMIT 1
            """,
            (request.id, request.repo.lower(), request.ticket_id, request.subject),
        ).fetchone()
        if row is not None:
            wake_job_id = row["wake_job_id"]
            return PassOutcome(
                result="applied",
                error=None,
                previous="approver",
                new=row["owner"],
                actor=str(row["set_by"]),
                wake_job_id=None if wake_job_id is None else str(wake_job_id),
            )
    if not _table_exists(connection, "jobs"):
        return None
    job_row = connection.execute(
        "SELECT id, repo, ticket_id, detail FROM jobs WHERE dedupe_key = ?",
        (pass_dedupe_key(request.id),),
    ).fetchone()
    if (
        job_row is not None
        and str(job_row["repo"]).lower() == request.repo.lower()
        and str(job_row["ticket_id"]) == request.ticket_id
    ):
        try:
            detail = json.loads(job_row["detail"] or "{}")
        except ValueError:
            detail = {}
        if isinstance(detail, dict) and detail.get("subject") not in (None, request.subject):
            return None
        recorded_by = detail.get("by") if isinstance(detail, dict) else None
        actor = (
            recorded_by
            if isinstance(recorded_by, str) and recorded_by
            else (approver if is_approver(request.actor, approver) else _OTHER_ACTOR)
        )
        return PassOutcome(
            result="applied",
            error=None,
            previous="approver",
            new="driver",
            actor=actor,
            wake_job_id=str(job_row["id"]),
        )
    return None


def _resolve_wait(
    connection: sqlite3.Connection,
    request: OwnerPassRequest,
    *,
    approver: str,
) -> tuple[str, str, str, str | None] | PassOutcome:
    if not _table_exists(connection, "ticket_state"):
        return PassOutcome("refused", "not-waiting", None, None, approver)
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(ticket_state)")}
    stuck_sql = "stuck" if "stuck" in columns else "0"
    stuck_reason_sql = "stuck_reason" if "stuck_reason" in columns else "NULL"
    row = connection.execute(
        f"SELECT repo, workflow_state, {stuck_sql} AS stuck, {stuck_reason_sql} AS stuck_reason "
        "FROM ticket_state WHERE lower(repo) = ? AND ticket_id = ?",
        (request.repo.lower(), request.ticket_id),
    ).fetchone()
    if row is None:
        return PassOutcome("refused", "not-waiting", None, None, approver)
    canonical_repo = str(row["repo"])
    stuck = bool(row["stuck"])
    if row["workflow_state"] is None and not stuck:
        return PassOutcome("refused", "not-waiting", None, None, approver)
    workflow_state = "intake" if row["workflow_state"] is None else str(row["workflow_state"])
    stuck_reason = None if row["stuck_reason"] is None else str(row["stuck_reason"])
    facts = max_actions.wait_facts(connection).get((canonical_repo.casefold(), request.ticket_id), {})
    wait = max_actions.wait_of(
        workflow_state,
        stuck,
        stuck_reason=stuck_reason,
        stuck_comment_id=facts.get("stuck_comment_id"),
        question_id=facts.get("question_id"),
        parked_outcome=facts.get("parked"),
        approve_comment_id=facts.get("approve_comment_id"),
        hold_reasons=facts.get("hold_reasons"),
        stop_comment_id=facts.get("stop_comment_id"),
        queue_hold_head=facts.get("queue_hold_head"),
    )
    if wait is None:
        return PassOutcome("refused", "not-waiting", None, None, approver)
    expect = request.expect
    assert isinstance(expect, dict)
    public_id = max_actions.public_comment_id(wait.comment_id)
    if public_id is None and wait.why in ("capped", "blocked"):
        public_id = max_actions.public_comment_id(facts.get("question_id"))
    if (
        expect["state"] != workflow_state
        or expect["why"] != wait.why
        or expect["comment_id"] not in (public_id, wait.comment_id)
    ):
        return PassOutcome("refused", "changed", None, None, approver)
    existing = current_owner(connection, canonical_repo, request.ticket_id, WAIT_SUBJECT)
    effective: Owner = existing.owner if existing is not None else "approver"
    if effective == "driver":
        return PassOutcome("refused", "already-passed", "driver", "driver", approver)
    return canonical_repo, workflow_state, wait.why, wait.comment_id


def _resolve_flag(
    connection: sqlite3.Connection,
    request: OwnerPassRequest,
    *,
    approver: str,
) -> tuple[str, str | None, str, None] | PassOutcome:
    reason = request.subject[len(FLAG_PREFIX) :]
    if not _table_exists(connection, "needs_attention"):
        return PassOutcome("refused", "not-waiting", None, None, approver)
    row = connection.execute(
        "SELECT repo, ticket_id, reason FROM needs_attention "
        "WHERE lower(repo) = ? AND ticket_id = ? AND reason = ?",
        (request.repo.lower(), request.ticket_id, reason),
    ).fetchone()
    if row is None:
        return PassOutcome("refused", "not-waiting", None, None, approver)
    canonical_repo = str(row["repo"])
    if isinstance(request.expect, dict):
        if "reason" in request.expect and request.expect["reason"] != reason:
            return PassOutcome("refused", "changed", None, None, approver)
        if "why" in request.expect and request.expect["why"] != reason:
            return PassOutcome("refused", "changed", None, None, approver)
    existing = current_owner(connection, canonical_repo, request.ticket_id, request.subject)
    effective: Owner = existing.owner if existing is not None else "driver"
    if effective == "driver":
        return PassOutcome("refused", "already-passed", "driver", "driver", approver)
    state: str | None = None
    if _table_exists(connection, "ticket_state"):
        state_row = connection.execute(
            "SELECT workflow_state FROM ticket_state WHERE lower(repo) = ? AND ticket_id = ?",
            (canonical_repo.lower(), request.ticket_id),
        ).fetchone()
        if state_row is not None:
            state = str(state_row["workflow_state"])
    return canonical_repo, state, reason, None


def _wake_link(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    comment_id: str | None,
    *,
    fallback_id: str,
) -> str:
    if _table_exists(connection, "comment_links"):
        if comment_id is not None:
            row = connection.execute(
                "SELECT link FROM comment_links "
                "WHERE lower(repo) = ? AND ticket_id = ? AND comment_id = ?",
                (repo.lower(), ticket_id, comment_id),
            ).fetchone()
            if row is not None and isinstance(row["link"], str) and row["link"].strip():
                return row["link"].strip()
        row = connection.execute(
            "SELECT link FROM comment_links "
            "WHERE lower(repo) = ? AND ticket_id = ? AND link LIKE 'https://%' "
            "ORDER BY rowid DESC LIMIT 1",
            (repo.lower(), ticket_id),
        ).fetchone()
        if row is not None and isinstance(row["link"], str):
            base = row["link"].split("#", 1)[0].strip()
            if _URL.fullmatch(base):
                return base
    if ticket_id.isdigit():
        return f"https://github.com/{repo}/pull/{ticket_id}"
    if _table_exists(connection, SOURCES_TABLE):
        row = connection.execute(
            f"SELECT pr_number FROM {SOURCES_TABLE} WHERE lower(repo) = ? AND ticket_id = ?",
            (repo.lower(), ticket_id),
        ).fetchone()
        if row is not None and row["pr_number"] is not None:
            pr_number = str(row["pr_number"])
            if pr_number.isdigit():
                return f"https://github.com/{repo}/pull/{pr_number}"
    return f"comment:{comment_id or fallback_id}"


def _apply_pass_tx(
    queue: SQLiteJobQueue,
    connection: sqlite3.Connection,
    request: OwnerPassRequest,
    *,
    approver: str,
    now: float,
) -> PassOutcome:
    replayed = _replay_outcome(connection, request, approver=approver)
    if replayed is not None:
        return replayed
    if not is_approver(request.actor, approver):
        return PassOutcome("refused", "not-approver", None, None, _OTHER_ACTOR)
    if len(request.note) > NOTE_LIMIT:
        return PassOutcome("refused", "bad-note", None, None, approver)
    if not _valid_expect(request.subject, request.expect):
        return PassOutcome("refused", "bad-expect", None, None, approver)
    resolved = (
        _resolve_wait(connection, request, approver=approver)
        if request.subject == WAIT_SUBJECT
        else _resolve_flag(connection, request, approver=approver)
    )
    if isinstance(resolved, PassOutcome):
        return resolved
    ensure_table(connection)
    canonical_repo, state, why, comment_id = resolved
    from lib.dashboard import redact

    cleaned_note = redact(request.note.strip())[:NOTE_LIMIT]
    dedupe = pass_dedupe_key(request.id)
    comment_part = f", comment {comment_id}" if comment_id else ""
    note_part = cleaned_note if cleaned_note else "no note"
    summary_text = (
        f"{approver} passed {canonical_repo}#{request.ticket_id} "
        f"({why}{comment_part}) to the driver: {note_part}. "
        "Decide the item and act through the ticket's normal handoffs."
    )
    detail_payload = {
        "subject": request.subject,
        "state": state,
        "why": why,
        "comment_id": comment_id,
        "note": cleaned_note,
        "by": approver,
        "detail": summary_text,
        "link": _wake_link(connection, canonical_repo, request.ticket_id, comment_id, fallback_id=dedupe),
    }
    job_request = JobRequest(
        repo=canonical_repo,
        ticket_id=request.ticket_id,
        action="passed-to-driver",
        recipient="grok",
        source_comment_id=dedupe,
        timeout_seconds=WAKE_TIMEOUT_SECONDS,
        detail=json.dumps(detail_payload, sort_keys=True),
    )
    job = queue.enqueue_in_transaction(connection, job_request, dedupe_key=dedupe)
    record_owner(
        connection,
        repo=canonical_repo,
        ticket_id=request.ticket_id,
        subject=request.subject,
        owner="driver",
        note=cleaned_note,
        set_by=approver,
        set_at=now,
        request_id=request.id,
        wake_job_id=job.id,
    )
    return PassOutcome(
        result="applied",
        error=None,
        previous="approver",
        new="driver",
        actor=approver,
        wake_job_id=job.id,
    )


def apply_pass(
    db: Path,
    request: OwnerPassRequest,
    *,
    approver: str,
    now: float,
) -> PassOutcome:
    queue = SQLiteJobQueue(db, clock=lambda: now)
    with queue.connect() as connection:
        connection.isolation_level = None
        connection.execute("BEGIN IMMEDIATE")
        try:
            outcome = _apply_pass_tx(queue, connection, request, approver=approver, now=now)
            connection.execute("COMMIT")
            return outcome
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
