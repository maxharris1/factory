"""TR: Max's kind=retry restarts a stuck ticket at the step that got stuck."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from lib import job_detail
from lib.approver_commands import parse_slash_go
from lib.device_monitor import retry_stranded
from lib.device_pool import HEALTH_TABLE
from lib.dispatch.constants import (
    CI_NEVER_STARTED,
    FIX_REPLAY_STATES,
    HARNESS_WORK,
    SETTLE_CLEARS,
    TERMINAL_STATES,
    UPDATE_FAILURES_TO_STOP,
)
from lib.dispatch.helpers import (
    _comment_link,
    _detail_field,
    _is_report_evidence_job,
    _matching_head,
    _planner_harness,
    _queue_state,
    _resolve_plan_routing,
    _routing_payload,
    _scope,
    _stored_plan_mode,
)
from lib.dispatch.plan import gap_of
from lib.dispatch.qa import QaCoordinator
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import Comment, DeviceChecks, TrackedTicket
from lib.handoff import HandoffError, parse_comment
from lib.job_state import requeue_link_drop
from lib.queue import (
    HARNESS_ACTIONS,
    SLOTS_TABLE,
    STOPPED_BY_APPROVER,
    Job,
    JobRequest,
    SQLiteJobQueue,
    _has_table,
    _job,
    plan_round,
)
from lib.schema import routed_slot

if TYPE_CHECKING:
    from lib.dispatch.holds import HoldCoordinator

RetryStep = Literal["replay", "ci-fix", "plan", "build", "update"]

_LAST_ATTEMPT = 2
HELD_HANDOFF = "retried-held-handoff"
_LAST_PLAN_GAP_COUNT = 1
_STEP_BY_REASON: Mapping[str, RetryStep] = {
    "ci-red-3": "ci-fix",
    "plan-gaps-2": "plan",
    "update-failed-2": "update",
    "ready-at-base-2": "build",
    STOPPED_BY_APPROVER: "replay",
}
_STEP_BY_STATE: Mapping[str, RetryStep] = {
    "planning": "plan",
    "plan-check": "plan",
    "building": "build",
    "fixing": "replay",
    "review": "replay",
    "updating": "update",
}
_REPLAY_STATE: Mapping[str, str] = {
    "plan": "planning",
    "build": "building",
    "review": "review",
    "update-from-main": "updating",
}
_LEGACY_BUILDING_FIX_PREFIXES = ("t2:", "base-update:", "retry:")
_LEGACY_AWAITING_OK_FIX_PREFIXES = ("t4-held:", "t2:", "base-update:", "retry:")


def _replay_state(target: Job, current_state: str | None) -> str | None:
    action = target.request.action
    if action in _REPLAY_STATE:
        return _REPLAY_STATE[action]
    if action == "fix":
        recorded = _detail_field(target.request.detail, "workflow_state")
        if recorded in FIX_REPLAY_STATES:
            return recorded
        if current_state == "building" and target.dedupe_key.startswith(
            _LEGACY_BUILDING_FIX_PREFIXES
        ):
            return "building"
        if current_state == "awaiting-ok" and target.dedupe_key.startswith(
            _LEGACY_AWAITING_OK_FIX_PREFIXES
        ):
            return "awaiting-ok"
        return "fixing"
    return current_state


def _replay_refusal(
    ticket: TrackedTicket, row: sqlite3.Row, target: Job, *, cap: int
) -> str | None:
    action = target.request.action
    next_round = int(row["review_round"]) + 1
    if action == "review":
        head = ticket.current_head
        if head is None:
            return "rejected-retry-no-head"
        same_head = (
            target.request.head is not None
            and _matching_head(target.request.head, head) is not None
        )
        is_rebase = same_head and _detail_field(target.request.detail, "source") == "rebase"
        if next_round > cap and not is_rebase:
            return "rejected-retry-over-cap"
        return None
    if action == "build":
        return "rejected-retry-over-cap" if next_round > cap else None
    if action == "fix":
        is_rebase = _detail_field(target.request.detail, "kind") == "rebase"
        return "rejected-retry-over-cap" if not is_rebase and next_round > cap else None
    if action == "update-from-main":
        if ticket.current_head is None:
            return "rejected-retry-no-head"
        if row["approved_head"] is None:
            return "rejected-retry-not-approved"
        return None
    return None


def _retry_step(
    stuck_reason: str | None,
    workflow_state: str | None,
    target_job_state: str | None,
) -> RetryStep | None:
    step = _STEP_BY_REASON.get(stuck_reason or "")
    if step is None:
        step = (
            "replay"
            if target_job_state == "failed"
            else _STEP_BY_STATE.get(workflow_state or "")
        )
    if step == "replay" and target_job_state is None:
        return None
    return step


def _with_fields(detail: str | None, **fields: object) -> str | None:
    try:
        context = json.loads(detail) if detail else {}
    except ValueError:
        return detail
    if not isinstance(context, dict):
        return detail
    context.update(fields)
    return json.dumps(context, separators=(",", ":"), sort_keys=True)


def _cancelled_slot_held(
    connection: sqlite3.Connection,
    key: tuple[str, str],
    *,
    harness_only: bool = False,
) -> bool:
    if not _has_table(connection, SLOTS_TABLE):
        return False
    scope = f" AND jobs.{HARNESS_WORK}" if harness_only else ""
    rows = connection.execute(
        f"""
        SELECT jobs.action, jobs.detail FROM jobs
        JOIN {SLOTS_TABLE} AS slots ON slots.job_id = jobs.id
        WHERE lower(jobs.repo) = ? AND jobs.ticket_id = ?{scope}
          AND jobs.state = 'cancelled'
        """,
        key,
    ).fetchall()
    return any(not _is_report_evidence_job(str(action), detail) for action, detail in rows)


def _has_running_job(
    connection: sqlite3.Connection,
    key: tuple[str, str],
    *,
    harness_only: bool = False,
) -> bool:
    scope = f" AND {HARNESS_WORK}" if harness_only else ""
    rows = connection.execute(
        f"""
        SELECT action, detail FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ?{scope}
          AND state = 'running'
        """,
        key,
    ).fetchall()
    return any(not _is_report_evidence_job(str(action), detail) for action, detail in rows)


def _harness_job_active(connection: sqlite3.Connection, key: tuple[str, str]) -> bool:
    rows = connection.execute(
        f"""
        SELECT action, detail FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
          AND state IN ('queued', 'running')
        """,
        key,
    ).fetchall()
    return any(
        not _is_report_evidence_job(str(action), detail) for action, detail in rows
    ) or _cancelled_slot_held(connection, key, harness_only=True)


def _newest_harness_job(
    connection: sqlite3.Connection, key: tuple[str, str]
) -> Job | None:
    rows = connection.execute(
        f"""
        SELECT * FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
          AND action IN ({", ".join("?" for _ in HARNESS_ACTIONS)})
        ORDER BY created_at DESC, rowid DESC
        """,
        (*key, *HARNESS_ACTIONS),
    ).fetchall()
    for row in rows:
        if not _is_report_evidence_job(str(row["action"]), row["detail"]):
            return _job(row, connection)
    return None


def _predates_stop(
    connection: sqlite3.Connection,
    key: tuple[str, str],
    comment: Comment,
    stuck_since: float,
) -> bool:
    if comment.predates(stuck_since):
        return True
    if not _has_table(connection, "handled_times"):
        return False
    return (
        connection.execute(
            """
            SELECT 1 FROM handled_times
            WHERE repo = ? AND ticket_id = ? AND comment_id = ? AND handled_at < ?
            LIMIT 1
            """,
            (*key, comment.id, stuck_since),
        ).fetchone()
        is not None
    )


def _stopped_harness_job(
    connection: sqlite3.Connection,
    key: tuple[str, str],
    source_comment_id: object,
    stuck_since: float | None,
) -> Job | None:
    prefix = (
        source_comment_id[len("stop:") :] or None
        if isinstance(source_comment_id, str) and source_comment_id.startswith("stop:")
        else None
    )
    actions = ", ".join("?" for _ in HARNESS_ACTIONS)
    if _has_table(connection, "job_events"):
        prefix_clause = " AND substr(jobs.id, 1, length(?)) = ?" if prefix is not None else ""
        params: list[object] = [*key, *HARNESS_ACTIONS, f"{STOPPED_BY_APPROVER}:%"]
        if prefix is not None:
            params.extend((prefix, prefix))
        params.extend((stuck_since, stuck_since))
        rows = connection.execute(
            f"""
            SELECT jobs.* FROM job_events
            JOIN jobs ON jobs.id = job_events.job_id
            WHERE lower(jobs.repo) = ? AND jobs.ticket_id = ? AND jobs.{HARNESS_WORK}
              AND jobs.action IN ({actions})
              AND jobs.state = 'cancelled'
              AND job_events.event = 'cancelled'
              AND job_events.detail LIKE ?{prefix_clause}
            ORDER BY CASE WHEN ? IS NOT NULL AND job_events.recorded_at = ? THEN 0 ELSE 1 END,
                     job_events.recorded_at DESC, job_events.id DESC
            """,
            params,
        ).fetchall()
        for row in rows:
            if not _is_report_evidence_job(str(row["action"]), row["detail"]):
                return _job(row, connection)
    if prefix is None:
        return None
    rows = connection.execute(
        f"""
        SELECT * FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
          AND action IN ({actions})
          AND state = 'cancelled'
          AND substr(id, 1, length(?)) = ?
        ORDER BY finished_at DESC, created_at DESC, rowid DESC
        """,
        (*key, *HARNESS_ACTIONS, prefix, prefix),
    ).fetchall()
    for row in rows:
        if not _is_report_evidence_job(str(row["action"]), row["detail"]):
            return _job(row, connection)
    return None


def _replayable(comment: Comment) -> bool:
    try:
        return parse_comment(comment.body).as_dict()["kind"] in ("go", "ready", "verdict")
    except HandoffError:
        return parse_slash_go(comment.body) is not None


def _held_by_stuck(
    connection: sqlite3.Connection, ticket: TrackedTicket, stuck_since: float | None
) -> list[str]:
    if stuck_since is None:
        return []
    held = []
    for comment in ticket.comments:
        if not _replayable(comment):
            continue
        row = connection.execute(
            """
            SELECT handled.outcome, times.handled_at FROM handled_comments AS handled
            LEFT JOIN handled_times AS times USING (repo, ticket_id, comment_id)
            WHERE handled.repo = ? AND handled.ticket_id = ? AND handled.comment_id = ?
            """,
            (ticket.repo.lower(), ticket.ticket_id, comment.id),
        ).fetchone()
        if row is None or row["outcome"] != "ticket-stuck":
            continue
        if (
            not comment.predates(stuck_since)
            if row["handled_at"] is None
            else row["handled_at"] >= stuck_since
        ):
            held.append(comment.id)
    return held


def _answers_retry(ticket: TrackedTicket, target: Job | None, held: list[str]) -> bool:
    if target is None or target.state != "done" or target.handoff_comment_id not in held:
        return False
    handoff = next(c for c in ticket.comments if c.id == target.handoff_comment_id)
    head = parse_comment(handoff.body).as_dict().get("head") or ""
    return _matching_head(head, ticket.current_head) is not None


def _newest_retry(connection: sqlite3.Connection, ticket: TrackedTicket) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT comment_id, stuck_reason, outcome, recorded_at FROM ticket_retries
        WHERE repo = ? AND ticket_id = ?
          AND outcome NOT LIKE 'rejected-%'
        ORDER BY recorded_at DESC, rowid DESC LIMIT 1
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()


def _release(connection: sqlite3.Connection, ticket: TrackedTicket, held: list[str]) -> None:
    for comment_id in held:
        for table in ("handled_comments", "handled_times"):
            connection.execute(
                f"DELETE FROM {table} WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            )


def _clear_stuck(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    state: str,
    at: float,
    held: list[str],
    **also: object,
) -> None:
    clears: dict[str, object] = (
        {**SETTLE_CLEARS, "stuck_since": None}
        if state != "waiting-max"
        else {
            "stuck": 0,
            "stuck_reason": None,
            "stuck_source_comment_id": None,
            "stuck_wake_job_id": None,
            "stuck_since": None,
        }
    )
    write_workflow_state(
        connection,
        ticket.repo,
        ticket.ticket_id,
        state,
        source="retry",
        at=at,
        also={**clears, **also},
    )
    _release(connection, ticket, held)


@runtime_checkable
class RetryPort(Protocol):
    holds: HoldCoordinator
    qa: QaCoordinator
    refused_harnesses: frozenset[str]

    def _effective_cap(
        self,
        ticket: TrackedTicket,
        connection: sqlite3.Connection | None = None,
    ) -> int: ...

    def _enqueue_step(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        request: JobRequest,
        *,
        dedupe_key: str,
    ) -> tuple[Job, Comment | None]: ...

    def _fresh_issue(self, ticket: TrackedTicket) -> TrackedTicket: ...

    def _job_detail(
        self,
        ticket: TrackedTicket,
        *,
        action: str,
        head: str | None = None,
        round_number: int | None = None,
        instruction: str | None = None,
        plan_text: str | None = None,
        resume: bool = False,
        cap: int | None = None,
        plan_round: int | None = None,
        plan_mode: str | None = None,
        unmapped: str | None = None,
        workflow_state: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> str: ...

    def _lose_running_job(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        device: str,
        reason: str,
        now: float,
    ) -> tuple[Job, str] | None: ...

    def _posted_handoff(self, job: Job, ticket: TrackedTicket | None) -> Comment | object | None: ...

    def _record_job_event(
        self,
        connection: sqlite3.Connection,
        job: Job,
        event: str,
        detail: str,
        now: float,
    ) -> None: ...

    def _resumed_step_detail(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        action: str,
        question_id: str | None,
    ) -> dict[str, object] | None: ...

    def _trusted(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        expected_bot: str,
        *,
        role: str,
    ) -> bool: ...

    def _write_state_label(self, ticket: TrackedTicket, state: str) -> None: ...


class RetryCoordinator:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        devices: DeviceChecks | None,
        port: RetryPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.devices = devices
        self.port = port

    def record(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        if not (
            self.port._trusted(ticket, comment, fields, "grok-bot", role="orchestrator")
            and self.port.holds.may_approve_go(comment.author)
        ):
            return True, "rejected-retry-author"
        if not parse_comment(comment.body).body.strip():
            return True, "rejected-retry-no-reason"
        ticket = self.port._fresh_issue(ticket)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            outcome, state = self._retry_in_transaction(connection, ticket, comment)
            connection.commit()
        if state is not None:
            self.port._write_state_label(ticket, state)
        return True, outcome

    def _retry_in_transaction(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
    ) -> tuple[str, str | None]:
        key = (ticket.repo.lower(), ticket.ticket_id)
        row = connection.execute(
            """
            SELECT stuck, stuck_reason, stuck_source_comment_id, stuck_since,
                   workflow_state, review_round, plan_gap_count,
                   plan_check_comment_id, generation, update_failures, approved_head
            FROM ticket_state
            WHERE repo = ? AND ticket_id = ?
            """,
            key,
        ).fetchone()
        prior = connection.execute(
            """
            SELECT outcome FROM ticket_retries
            WHERE repo = ? AND ticket_id = ? AND comment_id = ?
            """,
            (*key, comment.id),
        ).fetchone()
        if prior is not None:
            outcome = str(prior["outcome"])
            if outcome.startswith("rejected-") or outcome == "retry-waiting-ci" or row is None:
                return outcome, None
            return outcome, row["workflow_state"]
        reason = None if row is None else row["stuck_reason"]
        now = self.queue.now()
        if row is not None and row["stuck"] and reason == CI_NEVER_STARTED:
            return record_retry(
                connection, ticket, comment, reason, None, "retry-waiting-ci", at=now
            ), None
        stopped_by_approver = (
            row is not None and bool(row["stuck"]) and reason == STOPPED_BY_APPROVER
        )
        if (
            stopped_by_approver
            and row["stuck_since"] is not None
            and _predates_stop(connection, key, comment, float(row["stuck_since"]))
        ):
            return record_retry(
                connection, ticket, comment, reason, None, "rejected-retry-stopped", at=now
            ), None
        if _cancelled_slot_held(connection, key, harness_only=True):
            return record_retry(
                connection, ticket, comment, reason, None, "rejected-retry-job-active", at=now
            ), None
        lost = None if stopped_by_approver else self._lose_stranded_job(connection, key, now)
        if lost is not None:
            job, detail = lost
            state = None
            if row is not None and row["stuck"]:
                state = row["workflow_state"]
                _clear_stuck(
                    connection, ticket, state, now, _held_by_stuck(connection, ticket, row["stuck_since"])
                )
                self._supersede_stuck(connection, key, keep=job.id)
            if self.port._posted_handoff(job, ticket) is not None:
                return record_retry(
                    connection, ticket, comment, reason, job, "retried-stranded-posted",
                    at=self.queue.now(),
                ), state
            requeue_link_drop(
                connection, job.id, now=now, reason=f"retry {comment.id}: {detail}"
            )
            return record_retry(
                connection, ticket, comment, reason, job, "queued-retry-stranded",
                at=self.queue.now(),
            ), state
        if row is None or not row["stuck"]:
            if self.unlanded_plan(connection, ticket) is not None:
                job = self.replan_in_transaction(
                    connection, ticket, comment, preserve_plan_mode=True
                )
                return record_retry(
                    connection, ticket, comment, None, job, "queued-retry-plan",
                    at=self.queue.now(),
                ), "planning"
            if (
                row is not None
                and row["workflow_state"] == "awaiting-ok"
                and "**Re-run QA**" in parse_comment(comment.body).body
                and ticket.factory.qa is not None
                and ticket.current_head is not None
            ):
                outcome, job, state = self.port.qa.rerun_hold_in_transaction(
                    connection, ticket, comment, row
                )
                return record_retry(
                    connection, ticket, comment, None, job, outcome, at=self.queue.now()
                ), state
            return record_retry(
                connection, ticket, comment, reason, None, "rejected-retry-not-stuck",
                at=self.queue.now(),
            ), None
        if _harness_job_active(connection, key):
            return record_retry(
                connection, ticket, comment, reason, None, "rejected-retry-job-active",
                at=self.queue.now(),
            ), None
        target = (
            _stopped_harness_job(
                connection, key, row["stuck_source_comment_id"], row["stuck_since"]
            )
            if reason == STOPPED_BY_APPROVER
            else _newest_harness_job(connection, key)
        )
        held = _held_by_stuck(connection, ticket, row["stuck_since"])
        if _answers_retry(ticket, target, held):
            return self._run_step(
                connection, ticket, comment, row, reason, None, target, held,
                idle=HELD_HANDOFF,
            )
        step = _retry_step(reason, row["workflow_state"], None if target is None else target.state)
        return self._run_step(connection, ticket, comment, row, reason, step, target, held)

    def resume_after_held_handoff(self, ticket: TrackedTicket) -> None:
        """Queue the job a retry skipped when the handoff it waited on was refused."""
        with self.connect() as connection:
            retry = _newest_retry(connection, ticket)
            if retry is None or retry["outcome"] != HELD_HANDOFF:
                return
            connection.execute("BEGIN IMMEDIATE")
            state = self._resume_after_held_handoff(connection, ticket)
            connection.commit()
        if state is not None:
            self.port._write_state_label(ticket, state)

    def _resume_after_held_handoff(
        self, connection: sqlite3.Connection, ticket: TrackedTicket
    ) -> str | None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        retry = _newest_retry(connection, ticket)
        if retry is None or retry["outcome"] != HELD_HANDOFF:
            return None
        row = connection.execute(
            """
            SELECT stuck, stuck_reason, stuck_source_comment_id, stuck_since,
                   workflow_state, review_round, plan_gap_count,
                   plan_check_comment_id, generation, update_failures, approved_head
            FROM ticket_state
            WHERE repo = ? AND ticket_id = ?
            """,
            key,
        ).fetchone()
        if (
            row is None
            or row["stuck"]
            or row["workflow_state"] in TERMINAL_STATES
            or _harness_job_active(connection, key)
        ):
            return None
        target = _newest_harness_job(connection, key)
        if (
            target is None
            or target.state != "done"
            or target.handoff_comment_id is None
            or target.created_at >= retry["recorded_at"]
        ):
            return None
        refused = connection.execute(
            """
            SELECT 1 FROM handled_comments
            WHERE repo = ? AND ticket_id = ? AND comment_id = ?
              AND NOT EXISTS (
                SELECT 1 FROM ticket_transitions
                WHERE repo = ? AND ticket_id = ? AND at >= ?
              )
            """,
            (*key, target.handoff_comment_id, *key, retry["recorded_at"]),
        ).fetchone()
        comment = next((c for c in ticket.comments if c.id == retry["comment_id"]), None)
        if refused is None or comment is None:
            return None
        connection.execute(
            "DELETE FROM ticket_retries WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
            (*key, comment.id),
        )
        reason = retry["stuck_reason"]
        step = _retry_step(reason, row["workflow_state"], target.state)
        return self._run_step(connection, ticket, comment, row, reason, step, target, [])[1]

    def _run_step(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        row: sqlite3.Row,
        reason: str | None,
        step: RetryStep | None,
        target: Job | None,
        held: list[str],
        *,
        idle: str = "retried-no-job",
    ) -> tuple[str, str | None]:
        key = (ticket.repo.lower(), ticket.ticket_id)
        if step == "replay" and target is not None:
            cap = self.port._effective_cap(ticket, connection)
            refusal = _replay_refusal(ticket, row, target, cap=cap)
            if refusal is not None:
                return record_retry(
                    connection, ticket, comment, reason, None, refusal, at=self.queue.now()
                ), None
        generation = int(row["generation"]) + 1
        state = row["workflow_state"]
        gaps = int(row["plan_gap_count"])
        update_failures = int(row["update_failures"])
        if step == "plan":
            state = "planning"
            gaps = min(gaps, _LAST_PLAN_GAP_COUNT)
        elif step == "build":
            state = "building"
        elif step == "ci-fix":
            state = state if state in FIX_REPLAY_STATES else "fixing"
        elif step == "replay" and target is not None:
            state = _replay_state(target, state)
            if target.request.action == "plan":
                gaps = max(0, plan_round(target.request.detail) - 1)
        elif step == "update":
            state = (
                "updating"
                if ticket.current_head is not None
                else _queue_state(ticket.factory.ship)
            )
            update_failures = UPDATE_FAILURES_TO_STOP - 1
        plan_check = None if state == "planning" else row["plan_check_comment_id"]
        _clear_stuck(
            connection,
            ticket,
            state,
            self.queue.now(),
            held,
            generation=generation,
            plan_gap_count=gaps,
            plan_check_comment_id=plan_check,
            update_failures=update_failures,
        )
        self._supersede_stuck(connection, key)
        if step == "update" and state != "updating":
            return record_retry(
                connection, ticket, comment, reason, None, f"retried-{state}", at=self.queue.now()
            ), state
        request = (
            None
            if step is None
            else self._retry_request(
                connection, ticket, comment, row, step, target, generation, gaps, state
            )
        )
        if request is None:
            return record_retry(
                connection, ticket, comment, reason, None, idle, at=self.queue.now()
            ), state
        job, _ = self.port._enqueue_step(
            connection,
            ticket,
            comment,
            request,
            dedupe_key=f"retry:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}",
        )
        return record_retry(
            connection,
            ticket,
            comment,
            reason,
            job,
            f"queued-retry-{request.action}",
            at=self.queue.now(),
        ), state

    def _supersede_stuck(
        self, connection: sqlite3.Connection, key: tuple[str, str], keep: str | None = None
    ) -> None:
        failed = connection.execute(
            f"""
            SELECT id, action, detail FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
              AND state = 'failed' AND failure_handled = 0 AND id IS NOT ?
            """,
            (*key, keep),
        ).fetchall()
        for row in failed:
            if _is_report_evidence_job(str(row["action"]), row["detail"]):
                continue
            connection.execute("UPDATE jobs SET failure_handled = 1 WHERE id = ?", (row["id"],))
        for wake in connection.execute(
            """
            SELECT id FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND action = 'stuck'
              AND state = 'queued'
            """,
            key,
        ).fetchall():
            self.queue.cancel(str(wake["id"]), "retried", connection=connection)

    def _lose_stranded_job(
        self, connection: sqlite3.Connection, key: tuple[str, str], now: float
    ) -> tuple[Job, str] | None:
        config = getattr(self.devices, "config", None)
        if config is None:
            return None
        rows = connection.execute(
            f"""
            SELECT jobs.id, jobs.action, jobs.detail, slots.device, health.failing_since
            FROM jobs
            JOIN {SLOTS_TABLE} AS slots ON slots.job_id = jobs.id
            LEFT JOIN {HEALTH_TABLE} AS health ON health.device = slots.device
            WHERE lower(jobs.repo) = ? AND jobs.ticket_id = ? AND jobs.{HARNESS_WORK}
              AND jobs.action IN ({", ".join("?" for _ in HARNESS_ACTIONS)})
              AND jobs.state = 'running'
            ORDER BY jobs.created_at, jobs.rowid
            """,
            (*key, *HARNESS_ACTIONS),
        ).fetchall()
        row = next(
            (
                candidate
                for candidate in rows
                if not _is_report_evidence_job(str(candidate["action"]), candidate["detail"])
            ),
            None,
        )
        device = None if row is None else config.device(str(row["device"]))
        if device is None or device.local:
            return None
        reason = retry_stranded(device, row["failing_since"], now)
        if reason is None:
            return None
        return self.port._lose_running_job(connection, str(row["id"]), device.name, reason, now)

    def unlanded_plan(
        self, connection: sqlite3.Connection, ticket: TrackedTicket
    ) -> Job | None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        row = connection.execute(
            "SELECT workflow_state, stuck FROM ticket_state"
            " WHERE repo = ? AND ticket_id = ?",
            key,
        ).fetchone()
        if (
            row is None
            or row["workflow_state"] != "planning"
            or row["stuck"]
            or _harness_job_active(connection, key)
        ):
            return None
        newest = _newest_harness_job(connection, key)
        if (
            newest is None
            or newest.request.action != "plan"
            or newest.state != "done"
            or any(item.id == newest.handoff_comment_id for item in ticket.comments)
        ):
            return None
        return newest

    def _retire_superseded_handoff_audit(
        self, connection: sqlite3.Connection, superseded: Job, generation: int
    ) -> None:
        if connection.execute(
            """
            SELECT 1 FROM job_events
            WHERE job_id = ? AND event IN ('handoff-verified', 'handoff-unverified')
            """,
            (superseded.id,),
        ).fetchone() is None:
            self.port._record_job_event(
                connection,
                superseded,
                "handoff-unverified",
                f"superseded by the generation {generation} plan",
                self.queue.now(),
            )

    def replan_in_transaction(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        *,
        preserve_plan_mode: bool = False,
    ) -> Job:
        key = (ticket.repo.lower(), ticket.ticket_id)
        generation = int(
            connection.execute(
                "SELECT generation FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                key,
            ).fetchone()["generation"]
        ) + 1
        connection.execute(
            """
            UPDATE ticket_state
            SET generation = ?, plan_gap_count = 0, plan_check_comment_id = NULL
            WHERE repo = ? AND ticket_id = ?
            """,
            (generation, *key),
        )
        superseded = _newest_harness_job(connection, key)
        plan_mode = (
            _stored_plan_mode(superseded.request.detail)
            if preserve_plan_mode
            and superseded is not None
            and superseded.request.action == "plan"
            else None
        )
        job, _ = self.port._enqueue_step(
            connection,
            ticket,
            comment,
            JobRequest(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                action="plan",
                recipient=_planner_harness(ticket),
                source_comment_id=comment.id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                generation=generation,
                detail=self.port._job_detail(ticket, action="plan", plan_mode=plan_mode),
            ),
            dedupe_key=f"t1:{_scope(ticket.repo, ticket.ticket_id)}:plan:g{generation}",
        )
        if superseded is not None:
            self._retire_superseded_handoff_audit(connection, superseded, generation)
        connection.execute(
            """
            DELETE FROM needs_attention
            WHERE repo = ? AND ticket_id = ? AND reason = 'unverified-handoff'
            """,
            key,
        )
        return job

    def _replay_routing(
        self, ticket: TrackedTicket, request: JobRequest
    ) -> dict[str, object] | None:
        action = request.action
        if action not in ("review", "build", "fix", "plan"):
            return None
        detail = job_detail.as_object(request.detail)
        if detail is None or not isinstance(old := detail.get("routing"), dict):
            return None
        mode = _stored_plan_mode(detail)
        planner = None
        if action == "plan":
            _, ticket, planner = _resolve_plan_routing(
                ticket, mode or "full", self.port.refused_harnesses
            )
        elif ticket.factory_md is None:
            return None
        current = _routing_payload(ticket, planner=planner)
        harness = request.recipient
        slot = routed_slot(current, action=action, harness=harness, plan_mode=mode)
        if slot == (None, None) or slot == routed_slot(old, action=action, harness=harness, plan_mode=mode):
            return None
        return current

    def _retry_request(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        row: sqlite3.Row,
        step: RetryStep,
        target: Job | None,
        generation: int,
        gaps: int,
        state: str | None,
    ) -> JobRequest | None:
        if step == "replay":
            assert target is not None
            attempt = (
                target.request.attempt
                if row["stuck_reason"] == STOPPED_BY_APPROVER
                else _LAST_ATTEMPT
            )
            extra: dict[str, object] = {
                "retry_of": target.id,
                "retry_comment": comment.id,
                "resume": True,
            }
            head = target.request.head
            if target.request.action == "fix" and state in FIX_REPLAY_STATES:
                extra["workflow_state"] = state
            elif target.request.action == "review":
                current_head = ticket.current_head
                assert current_head is not None
                next_round = int(row["review_round"]) + 1
                cap = self.port._effective_cap(ticket, connection)
                reviewer_changed = target.request.recipient != ticket.factory.reviewer_harness
                matched = (
                    None
                    if target.request.head is None or reviewer_changed
                    else _matching_head(target.request.head, current_head)
                )
                if matched is None:
                    detail = self.port._job_detail(
                        ticket,
                        action="review",
                        head=current_head,
                        round_number=next_round,
                        cap=cap,
                        resume=not reviewer_changed,
                        connection=connection,
                    )
                    return replace(
                        target.request,
                        recipient=ticket.factory.reviewer_harness,
                        generation=generation,
                        attempt=attempt,
                        head=current_head,
                        detail=_with_fields(
                            detail, retry_of=target.id, retry_comment=comment.id
                        ),
                    )
                head = matched
                if _detail_field(target.request.detail, "head") != matched:
                    extra["head"] = matched
                round_text = f"{next_round}/{cap}"
                if _detail_field(target.request.detail, "round") != round_text:
                    extra["round"] = round_text
            elif target.request.action == "update-from-main":
                current_head = ticket.current_head
                assert current_head is not None
                head = current_head
                if _detail_field(target.request.detail, "head") != current_head:
                    extra["head"] = current_head
            if (routing := self._replay_routing(ticket, target.request)) is not None:
                extra["routing"] = routing
            return replace(
                target.request,
                generation=generation,
                attempt=attempt,
                head=head,
                detail=_with_fields(target.request.detail, **extra),
            )
        head = None
        round_number = int(row["review_round"]) + 1
        if step == "ci-fix":
            head = ticket.current_head
            if head is None:
                return None
            result = ticket.ci.get(head)
            action = "fix"
            detail = self.port._job_detail(
                ticket,
                action=action,
                head=head,
                round_number=round_number,
                cap=self.port._effective_cap(ticket, connection),
                instruction=(result.log if result else None) or f"CI failed on {head}",
                resume=True,
                workflow_state=state,
            )
        elif step == "update":
            head = ticket.current_head
            action = "update-from-main"
            detail = self.port._job_detail(
                ticket,
                action=action,
                head=head,
                round_number=round_number,
                instruction=(
                    f"Resume the update of this approved PR: merge "
                    f"{ticket.factory.base_branch} in and post a ready naming the head."
                ),
                resume=True,
            )
        elif step == "plan":
            action = "plan"
            prior = self.port._resumed_step_detail(connection, ticket, comment, action, None)
            gap = self._previous_plan_gap(ticket, row) if gaps else None
            detail = self.port._job_detail(
                ticket,
                action=action,
                instruction=(
                    f"round=2/2; previous plan {self._previous_plan_link(ticket, row)}"
                    if gaps
                    else None
                ),
                resume=True,
                plan_round=2 if gaps else None,
                plan_mode=_stored_plan_mode(prior),
                plan_text=gap[0] if gap else None,
                unmapped=gap[1] if gap else None,
            )
        else:
            action = "build"
            prior = self.port._resumed_step_detail(connection, ticket, comment, action, None)
            plan_text = (prior or {}).get("plan_text")
            detail = self.port._job_detail(
                ticket,
                action=action,
                round_number=round_number,
                cap=self.port._effective_cap(ticket, connection),
                plan_text=plan_text if isinstance(plan_text, str) and plan_text else None,
                resume=True,
            )
        return JobRequest(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            action=action,
            recipient=_planner_harness(ticket) if action == "plan" else ticket.factory.builder_harness,
            source_comment_id=comment.id,
            timeout_seconds=ticket.job_timeout_minutes * 60,
            generation=generation,
            attempt=_LAST_ATTEMPT,
            head=head,
            detail=_with_fields(detail, retry_comment=comment.id),
        )

    def _previous_plan_gap(
        self, ticket: TrackedTicket, row: sqlite3.Row
    ) -> tuple[str, str] | None:
        source = row["stuck_source_comment_id"]
        found = next((item for item in ticket.comments if item.id == source), None)
        return None if found is None else gap_of(found)

    def _previous_plan_link(self, ticket: TrackedTicket, row: sqlite3.Row) -> str:
        source = row["stuck_source_comment_id"]
        found = next((item for item in ticket.comments if item.id == source), None)
        if found is not None:
            return _comment_link(found)
        return ticket.ticket_url or f"comment:{source}"


def record_retry(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    comment: Comment,
    stuck_reason: str | None,
    job: Job | None,
    outcome: str,
    *,
    at: float,
) -> str:
    connection.execute(
        """
        INSERT INTO ticket_retries (
            repo, ticket_id, comment_id, stuck_reason, resumed_action,
            job_id, outcome, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ticket.repo.lower(),
            ticket.ticket_id,
            comment.id,
            stuck_reason,
            None if job is None else job.request.action,
            None if job is None else job.id,
            outcome,
            at,
        ),
    )
    return outcome
