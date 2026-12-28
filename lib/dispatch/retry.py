"""TR: Max's kind=retry restarts a stuck ticket at the step that got stuck."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from lib import job_detail, ticket_memory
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
    _merge_only,
    _planner_harness,
    _queue_state,
    _resolve_plan_routing,
    _routing_payload,
    _scope,
    _stored_plan_mode,
)
from lib.dispatch.plan import gap_of
from lib.dispatch.qa import RECOVERY_MARKER, HoldView, QaCoordinator
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import CIResult, Comment, DeviceChecks, TrackedTicket
from lib.handoff import HEAD_SHA, HandoffError, parse_comment
from lib.job_state import REQUEUED_LINK_DROP, requeue_link_drop
from lib.knowledge_store import KnowledgeStore
from lib.project_identity import ProjectIdentityRegistry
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
from lib.retry_diagnosis import Attempt, diagnose_retry
from lib.schema import routed_slot
from lib.ticket_memory import TicketMemory

if TYPE_CHECKING:
    from lib.dispatch.holds import HoldCoordinator

RetryStep = Literal["replay", "ci-fix", "base-update", "plan", "build", "update"]

RETRY_CONTEXT_VERSION = 1
_MAX_RETRY_ATTEMPTS = 8
_DEFERRED_PRIOR_ATTEMPTS_EVENT = "retry-prior-attempts"
_LAST_ATTEMPT = 2
HELD_HANDOFF = "retried-held-handoff"
_LAST_PLAN_GAP_COUNT = 1
_STEP_BY_REASON: Mapping[str, RetryStep] = {
    "ci-red-3": "ci-fix",
    "plan-gaps-2": "plan",
    "update-failed-2": "update",
    "base-update-failed-2": "base-update",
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
_HEAD_BOUND_HANDOFF: Mapping[str, tuple[str, str]] = {
    "build": ("ready", "builder"),
    "fix": ("ready", "builder"),
    "update-from-main": ("ready", "builder"),
    "review": ("verdict", "reviewer"),
}
_VERIFIED_HANDOFF_DETAIL = re.compile(
    r"^comment (?P<comment_id>.+?) checked head=(?P<head>[0-9a-f]{7,40})$"
)


@dataclass(frozen=True)
class RetryAttempt:
    job_id: str
    action: str
    head: str | None
    attempt: int
    generation: int
    state: str
    cause: str
    recipient: str | None = None


@dataclass(frozen=True)
class RetryContext:
    head: str | None
    previous_attempts: tuple[RetryAttempt, ...]
    invalidated_successes: tuple[str, ...]
    changed_conditions: tuple[str, ...]
    next_check: str
    version: int = RETRY_CONTEXT_VERSION


def _valid_head(value: object) -> bool:
    return value is None or (isinstance(value, str) and HEAD_SHA.fullmatch(value) is not None)


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _nonempty_strs(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, (list, tuple)) or not all(_nonempty(item) for item in value):
        return None
    return tuple(value)


def _valid_attempt(item: object) -> bool:
    return (
        isinstance(item, RetryAttempt)
        and _nonempty(item.job_id)
        and isinstance(item.action, str)
        and item.action in HARNESS_ACTIONS
        and _valid_head(item.head)
        and type(item.attempt) is int and item.attempt >= 1
        and type(item.generation) is int and item.generation >= 1
        and _nonempty(item.state) and item.state != "cancelled"
        and _nonempty(item.cause)
        and (item.recipient is None or _nonempty(item.recipient))
    )


def _attempt_record(item: RetryAttempt) -> dict[str, object]:
    entry: dict[str, object] = {
        "job_id": item.job_id,
        "action": item.action,
        "head": item.head,
        "attempt": item.attempt,
        "generation": item.generation,
        "state": item.state,
        "cause": item.cause,
    }
    if item.recipient is not None:
        entry["recipient"] = item.recipient
    return entry


def retry_context_record(ctx: RetryContext) -> dict[str, object]:
    return {
        "version": ctx.version,
        "head": ctx.head,
        "previous_attempts": [_attempt_record(item) for item in ctx.previous_attempts],
        "invalidated_successes": list(ctx.invalidated_successes),
        "changed_conditions": list(ctx.changed_conditions),
        "next_check": ctx.next_check,
    }


def _parse_attempt(entry: object) -> RetryAttempt | None:
    if not isinstance(entry, Mapping):
        return None
    job_id, action, head = entry.get("job_id"), entry.get("action"), entry.get("head")
    attempt_no, generation = entry.get("attempt"), entry.get("generation")
    state, cause, recipient = entry.get("state"), entry.get("cause"), entry.get("recipient")
    if (
        not isinstance(job_id, str)
        or not isinstance(action, str)
        or not (head is None or isinstance(head, str))
        or type(attempt_no) is not int
        or type(generation) is not int
        or not isinstance(state, str)
        or not isinstance(cause, str)
        or not (recipient is None or isinstance(recipient, str))
    ):
        return None
    parsed = RetryAttempt(job_id, action, head, attempt_no, generation, state, cause, recipient)
    return parsed if _valid_attempt(parsed) else None


def read_retry_context(value: object) -> RetryContext | None:
    if not isinstance(value, Mapping):
        return None
    if type(value.get("version")) is not int or value["version"] != RETRY_CONTEXT_VERSION:
        return None
    head, check = value.get("head"), value.get("next_check")
    raw_attempts = value.get("previous_attempts")
    invalidated = _nonempty_strs(value.get("invalidated_successes"))
    conditions = _nonempty_strs(value.get("changed_conditions"))
    if (
        not _valid_head(head)
        or not _nonempty(check)
        or not isinstance(raw_attempts, (list, tuple))
        or len(raw_attempts) > _MAX_RETRY_ATTEMPTS
        or invalidated is None
        or conditions is None
    ):
        return None
    parsed = [_parse_attempt(entry) for entry in raw_attempts]
    if any(item is None for item in parsed):
        return None
    return RetryContext(
        head=head if isinstance(head, str) else None,
        previous_attempts=tuple(item for item in parsed if item is not None),
        invalidated_successes=invalidated,
        changed_conditions=conditions,
        next_check=str(check),
        version=RETRY_CONTEXT_VERSION,
    )


def _harness_job_rows(connection: sqlite3.Connection, key: tuple[str, str]) -> list[Job]:
    rows = connection.execute(
        f"""
        SELECT * FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
          AND action IN ({", ".join("?" for _ in HARNESS_ACTIONS)})
        ORDER BY created_at ASC, rowid ASC
        """,
        (*key, *HARNESS_ACTIONS),
    ).fetchall()
    return [
        _job(row, connection)
        for row in rows
        if not _is_report_evidence_job(str(row["action"]), row["detail"])
    ]


_QUEUE_DECISION_EVENTS = frozenset({"queue-decision", "queue-decision-last"})


def _job_event_facts(
    connection: sqlite3.Connection, job_ids: Sequence[str]
) -> tuple[dict[str, str], set[str], dict[str, tuple[str, str]]]:
    if not job_ids or not _has_table(connection, "job_events"):
        return {}, set(), {}
    marks = ", ".join("?" for _ in job_ids)
    rows = connection.execute(
        f"SELECT job_id, event, detail FROM job_events WHERE job_id IN ({marks}) ORDER BY recorded_at DESC, id DESC",
        tuple(job_ids),
    ).fetchall()
    causes: dict[str, str] = {}
    verified_state: dict[str, str] = {}
    verified_heads: dict[str, tuple[str, str]] = {}
    for row in rows:
        job_id, event = str(row["job_id"]), str(row["event"])
        if event.strip() and event not in _QUEUE_DECISION_EVENTS and job_id not in causes:
            causes[job_id] = event
        if event in ("handoff-verified", "handoff-unverified") and job_id not in verified_state:
            verified_state[job_id] = event
            if event == "handoff-verified":
                match = _VERIFIED_HANDOFF_DETAIL.fullmatch(str(row["detail"] or "").strip())
                if match is not None:
                    verified_heads[job_id] = (match.group("comment_id"), match.group("head"))
    unverified = {
        job_id for job_id, event in verified_state.items() if event == "handoff-unverified"
    }
    return causes, unverified, verified_heads


def verified_handoff_head(
    job: Job,
    ticket: TrackedTicket | None,
    *,
    unverified: Collection[str] = (),
    trusted: Callable[..., bool] | None = None,
) -> str | None:
    spec = _HEAD_BOUND_HANDOFF.get(job.request.action)
    if (
        spec is None
        or job.state != "done"
        or job.handoff_comment_id is None
        or job.id in unverified
        or ticket is None
    ):
        return None
    handoff = next((c for c in ticket.comments if c.id == job.handoff_comment_id), None)
    if handoff is None or handoff.edited_at is not None:
        return None
    try:
        fields = parse_comment(handoff.body).as_dict()
    except HandoffError:
        return None
    expected_kind, role = spec
    if fields.get("kind") != expected_kind:
        return None
    expected_bot = f"{job.request.recipient}-bot"
    if trusted is not None:
        if not trusted(ticket, handoff, fields, expected_bot, role=role):
            return None
    elif fields.get("from") != expected_bot or fields.get("role") != role:
        return None
    head = fields.get("head")
    return head if isinstance(head, str) and HEAD_SHA.fullmatch(head) else None


def _durable_result_head(
    connection: sqlite3.Connection,
    job: Job,
    verified_heads: Mapping[str, tuple[str, str]],
) -> str | None:
    comment_id = job.handoff_comment_id
    if comment_id is None:
        return None
    recorded = verified_heads.get(job.id)
    if recorded is not None and recorded[0] == comment_id and HEAD_SHA.fullmatch(recorded[1]):
        return recorded[1]
    key = (job.request.repo.lower(), job.request.ticket_id)
    if job.request.action == "review":
        if not _has_table(connection, "verdict_heads"):
            return None
        row = connection.execute(
            """
            SELECT head FROM verdict_heads
            WHERE repo = ? AND ticket_id = ? AND comment_id = ?
            """,
            (*key, comment_id),
        ).fetchone()
        head = None if row is None else row["head"]
        return head if isinstance(head, str) and HEAD_SHA.fullmatch(head) else None
    if job.request.action in ("build", "fix", "update-from-main"):
        rows = connection.execute(
            f"""
            SELECT action, head, dedupe_key, detail FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
              AND source_comment_id = ? AND action IN ('review', 'fix')
              AND head IS NOT NULL
            ORDER BY created_at ASC, rowid ASC
            """,
            (*key, comment_id),
        ).fetchall()
        for row in rows:
            action = str(row["action"])
            if _is_report_evidence_job(action, row["detail"]):
                continue
            if action == "fix" and not str(row["dedupe_key"]).startswith(("t2:", "base-update:")):
                continue
            if (
                _detail_field(row["detail"], "retry_of") is not None
                or _detail_field(row["detail"], "retry_comment") is not None
            ):
                continue
            head = str(row["head"])
            if HEAD_SHA.fullmatch(head):
                return head
    return None


def _fallback_attempt_head(job: Job) -> str | None:
    if job.request.head is not None and HEAD_SHA.fullmatch(job.request.head):
        return job.request.head
    for field in ("head", "start_head"):
        candidate = _detail_field(job.request.detail, field)
        if isinstance(candidate, str) and HEAD_SHA.fullmatch(candidate):
            return candidate
    return None


def _attempt_head_and_state(
    connection: sqlite3.Connection,
    job: Job,
    ticket: TrackedTicket | None,
    *,
    unverified: Collection[str],
    verified_heads: Mapping[str, tuple[str, str]],
    trusted: Callable[..., bool] | None = None,
) -> tuple[str | None, str]:
    if job.state == "done" and job.request.action in _HEAD_BOUND_HANDOFF:
        verified = verified_handoff_head(
            job, ticket, unverified=unverified, trusted=trusted
        )
        if verified is not None:
            return verified, "done"
        comment_present = (
            ticket is not None
            and job.handoff_comment_id is not None
            and any(c.id == job.handoff_comment_id for c in ticket.comments)
        )
        if not comment_present and job.id not in unverified:
            durable = _durable_result_head(connection, job, verified_heads)
            if durable is not None:
                return durable, "done"
        return _fallback_attempt_head(job), "invalidated"
    return _fallback_attempt_head(job), job.state


def _collect_attempts(
    connection: sqlite3.Connection,
    jobs: Sequence[Job],
    prior_attempts: Sequence[RetryAttempt] | None = None,
    *,
    ticket: TrackedTicket | None = None,
    trusted: Callable[..., bool] | None = None,
) -> tuple[RetryAttempt, ...]:
    db_ids = {job.id for job in jobs}
    active = [job for job in jobs if job.state != "cancelled"]
    causes, unverified, verified_heads = _job_event_facts(connection, [job.id for job in active])
    db_attempts: list[RetryAttempt] = []
    for job in active:
        head, state = _attempt_head_and_state(
            connection,
            job,
            ticket,
            unverified=unverified,
            verified_heads=verified_heads,
            trusted=trusted,
        )
        item = RetryAttempt(
            job.id,
            job.request.action,
            head,
            job.request.attempt,
            job.request.generation,
            state,
            causes.get(job.id, job.state),
            job.request.recipient,
        )
        if _valid_attempt(item):
            db_attempts.append(item)
    supplied: list[RetryAttempt] = []
    seen: set[str] = set()
    for item in prior_attempts or ():
        if _valid_attempt(item) and item.job_id not in db_ids and item.job_id not in seen:
            seen.add(item.job_id)
            supplied.append(item)
    return tuple([*supplied, *db_attempts])


def _deferred_attempts_job_id(comment_id: str) -> str:
    return f"retry:{comment_id}"


def _save_deferred_prior_attempts(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    comment_id: str,
    prior_attempts: Sequence[RetryAttempt] | None,
    *,
    at: float,
) -> None:
    if not prior_attempts or not _has_table(connection, "job_events"):
        return
    valid: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in prior_attempts:
        if _valid_attempt(item) and item.job_id not in seen:
            seen.add(item.job_id)
            valid.append(_attempt_record(item))
    if not valid:
        return
    job_id = _deferred_attempts_job_id(comment_id)
    key = (ticket.repo.lower(), ticket.ticket_id)
    connection.execute(
        """
        DELETE FROM job_events
        WHERE repo = ? AND ticket_id = ? AND job_id = ? AND event = ?
        """,
        (*key, job_id, _DEFERRED_PRIOR_ATTEMPTS_EVENT),
    )
    connection.execute(
        """
        INSERT INTO job_events (
            job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            key[0],
            key[1],
            "retry",
            "grok",
            _DEFERRED_PRIOR_ATTEMPTS_EVENT,
            json.dumps(valid, separators=(",", ":"), sort_keys=True),
            at,
        ),
    )


def _pop_deferred_prior_attempts(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    comment_id: str,
) -> tuple[RetryAttempt, ...]:
    if not _has_table(connection, "job_events"):
        return ()
    job_id = _deferred_attempts_job_id(comment_id)
    key = (ticket.repo.lower(), ticket.ticket_id)
    rows = connection.execute(
        """
        SELECT detail FROM job_events
        WHERE repo = ? AND ticket_id = ? AND job_id = ? AND event = ?
        ORDER BY recorded_at DESC, id DESC
        LIMIT 1
        """,
        (*key, job_id, _DEFERRED_PRIOR_ATTEMPTS_EVENT),
    ).fetchall()
    connection.execute(
        """
        DELETE FROM job_events
        WHERE repo = ? AND ticket_id = ? AND job_id = ? AND event = ?
        """,
        (*key, job_id, _DEFERRED_PRIOR_ATTEMPTS_EVENT),
    )
    if not rows:
        return ()
    try:
        raw = json.loads(str(rows[0]["detail"]))
    except ValueError:
        return ()
    if not isinstance(raw, list):
        return ()
    return tuple(item for entry in raw if (item := _parse_attempt(entry)) is not None)


def _invalidate_moved_head(
    attempts: Sequence[RetryAttempt], current_head: str | None
) -> tuple[tuple[RetryAttempt, ...], tuple[str, ...]]:
    updated: list[RetryAttempt] = []
    invalidated: list[str] = []
    for item in attempts:
        if item.state == "done" and (
            (item.action in _HEAD_BOUND_HANDOFF and item.head is None)
            or (
                item.head is not None
                and current_head is not None
                and _matching_head(item.head, current_head) is None
            )
        ):
            item = replace(item, state="invalidated")
        if item.state == "invalidated" and item.job_id not in invalidated:
            invalidated.append(item.job_id)
        updated.append(item)
    return tuple(updated), tuple(invalidated)


def _action_role(action: str) -> str:
    if action == "plan":
        return "plan"
    if action == "review":
        return "review"
    return "builder"


def _routed_harness(ticket: TrackedTicket, action: str) -> str:
    if action == "plan":
        return _planner_harness(ticket)
    if action == "review":
        return ticket.factory.reviewer_harness
    return ticket.factory.builder_harness


def changed_conditions(
    attempts: Sequence[RetryAttempt],
    ticket: TrackedTicket,
    reason: str | None,
    *,
    step_action: str | None = None,
    recipient: str | None = None,
) -> tuple[str, ...]:
    conditions: list[str] = []
    last_headed = next((item for item in reversed(attempts) if item.head is not None), None)
    if (
        last_headed is not None
        and last_headed.head is not None
        and ticket.current_head is not None
        and _matching_head(last_headed.head, ticket.current_head) is None
    ):
        conditions.append(f"head-moved:{last_headed.head}→{ticket.current_head}")
    if step_action is not None:
        role = _action_role(step_action)
        prior_harness = next(
            (
                item
                for item in reversed(attempts)
                if item.recipient is not None and _action_role(item.action) == role
            ),
            None,
        )
    else:
        prior_harness = attempts[-1] if attempts and attempts[-1].recipient is not None else None
    if prior_harness is not None and prior_harness.recipient is not None:
        target_recipient = (
            recipient
            if recipient is not None
            else _routed_harness(ticket, step_action or prior_harness.action)
        )
        if prior_harness.recipient != target_recipient:
            conditions.append(f"harness-changed:{prior_harness.recipient}→{target_recipient}")
    if isinstance(reason, str) and reason.strip():
        conditions.append(f"stuck-reason:{reason.strip()}")
    return tuple(conditions)


def _short_job_id(job_id: str) -> str:
    return job_id[:12] if len(job_id) > 16 else job_id


def next_check(
    attempts: Sequence[RetryAttempt],
    ticket: TrackedTicket,
    prior_checks: Collection[str],
    *,
    step_action: str | None = None,
) -> str:
    seen = {item for item in prior_checks if _nonempty(item)}
    failed = [item for item in attempts if item.state == "failed"]
    candidates: list[str] = []
    if failed:
        diag = [Attempt(item.head, item.action, item.attempt, item.cause) for item in failed]
        obs = diagnose_retry(diag[-1], diag[:-1]).next_observation.strip()
        if obs:
            candidates.append(obs)
    anchor = failed[-1] if failed else (attempts[-1] if attempts else None)
    action = anchor.action if anchor is not None else (step_action or "retry")
    current_head = ticket.current_head or (anchor.head if anchor is not None else None) or "current head"
    base_branch = ticket.factory.base_branch
    candidates.extend(
        (
            f"Re-run {action} proof on {current_head}",
            (
                f"Reproduce attempt {anchor.attempt}'s {anchor.cause} on {anchor.head or current_head} before changing code"
                if anchor is not None
                else f"Verify {action} preconditions on {current_head} before changing code"
            ),
            f"Compare {current_head} against {base_branch} to isolate the failing change before retrying {action}",
            f"Inspect CI logs, runner environment, and tool availability for {action} on {current_head}",
            f"Review prior handoff comments and unmet acceptance criteria on {current_head} before retrying {action}",
            f"Isolate the narrowest failing test or check for {action} on {current_head} before editing",
        )
    )
    for item in reversed(failed or attempts):
        candidates.append(
            f"Inspect {item.action} job {_short_job_id(item.job_id)} "
            f"(generation {item.generation}, {item.cause}) on {item.head or current_head} "
            "for an untested failure mode"
        )
    candidates.extend(
        (
            f"Check git status, untracked files, and checkout cleanliness for {action} on {current_head}",
            f"Check external dependencies, fixtures, and configuration for {action} on {current_head}",
            f"Verify test assumptions and mocks against production behavior for {action} on {current_head}",
            f"Trace the failing call path step by step with minimal input for {action} on {current_head}",
        )
    )
    for candidate in candidates:
        if candidate not in seen:
            return candidate
    step_no = len(seen) + 1
    while (
        candidate := f"Investigate untested failure hypothesis #{step_no} for {action} on {current_head}"
    ) in seen:
        step_no += 1
    return candidate


def _prior_checks(
    jobs: Sequence[Job],
    *,
    memory: TicketMemory | None = None,
    step_action: str | None = None,
) -> set[str]:
    checks: set[str] = set()
    for job in jobs:
        detail = job_detail.as_object(job.request.detail)
        parsed = None if detail is None else read_retry_context(detail.get("retry_context"))
        if parsed is not None:
            checks.add(parsed.next_check)
    if memory is not None and (step_action is None or _action_role(step_action) != "review"):
        for entry in memory.entries:
            if not entry.stale and entry.kind in ("next-check", "failed-approach") and _nonempty(entry.text):
                checks.add(entry.text.strip())
    return checks


def build_retry_context(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    reason: str | None,
    *,
    prior_attempts: Sequence[RetryAttempt] | None = None,
    memory: TicketMemory | None = None,
    step_action: str | None = None,
    recipient: str | None = None,
    trusted: Callable[..., bool] | None = None,
) -> RetryContext:
    jobs = _harness_job_rows(connection, (ticket.repo.lower(), ticket.ticket_id))
    attempts, invalidated = _invalidate_moved_head(
        _collect_attempts(connection, jobs, prior_attempts, ticket=ticket, trusted=trusted),
        ticket.current_head,
    )
    head = (
        ticket.current_head
        if ticket.current_head is not None and HEAD_SHA.fullmatch(ticket.current_head)
        else None
    )
    return RetryContext(
        head=head,
        previous_attempts=attempts[-_MAX_RETRY_ATTEMPTS:],
        invalidated_successes=invalidated,
        changed_conditions=changed_conditions(
            attempts, ticket, reason, step_action=step_action, recipient=recipient
        ),
        next_check=next_check(
            attempts,
            ticket,
            _prior_checks(jobs, memory=memory, step_action=step_action),
            step_action=step_action,
        ),
    )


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
        if _merge_only(target.request.detail):
            return None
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
        if target_job_state == "cancelled":
            return None
        step = (
            "replay"
            if target_job_state == "failed"
            else _STEP_BY_STATE.get(workflow_state or "")
        )
    if step == "replay" and target_job_state is None:
        return None
    return step


def _retry_reason(comment: Comment) -> str | None:
    if comment.edited_at is not None:
        return None
    try:
        body = parse_comment(comment.body).body.strip()
    except HandoffError:
        return None
    return body or None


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
    state_path: Path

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

    def _existing_conflict_repair(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        head: str,
        *,
        done_only: bool = False,
    ) -> sqlite3.Row | None: ...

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
        kind: str | None = None,
        plan_round: int | None = None,
        plan_mode: str | None = None,
        unmapped: str | None = None,
        workflow_state: str | None = None,
        ticket_memory: TicketMemory | None = None,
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

    def _memory_registry(self, ticket: TrackedTicket) -> ProjectIdentityRegistry | None: ...

    def _needs_conflict_base_update(
        self,
        ticket: TrackedTicket,
        head: str,
        result: CIResult | None,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> bool: ...

    def _posted_handoff(self, job: Job, ticket: TrackedTicket | None) -> Comment | object | None: ...

    def _queue_owns_base_updates(
        self,
        repo: str,
        ticket_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> bool: ...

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

    def _restamp_capabilities(
        self, connection: sqlite3.Connection, job_id: str, ticket: TrackedTicket
    ) -> None: ...

    def _with_current_capabilities(
        self, connection: sqlite3.Connection, request: JobRequest, ticket: TrackedTicket
    ) -> JobRequest: ...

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

    def _recall_memory(self, ticket: TrackedTicket) -> TicketMemory | None:
        try:
            registry = self.port._memory_registry(ticket)
            if registry is None:
                return None
            return ticket_memory.recall(
                KnowledgeStore(self.port.state_path, connect=self.connect),
                registry,
                ticket.repo,
                ticket.ticket_id,
                head=ticket.current_head,
            )
        except Exception:
            return None

    def record(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        *,
        prior_attempts: Sequence[RetryAttempt] | None = None,
    ) -> tuple[bool, str]:
        if not (
            self.port._trusted(ticket, comment, fields, "grok-bot", role="orchestrator")
            and self.port.holds.may_approve_go(comment.author)
        ):
            return True, "rejected-retry-author"
        if not parse_comment(comment.body).body.strip():
            return True, "rejected-retry-no-reason"
        ticket = self.port._fresh_issue(ticket)
        memory = self._recall_memory(ticket)
        recovery = RECOVERY_MARKER in parse_comment(comment.body).body
        view = (
            self.port.holds.recovery_view(ticket, ticket.current_head, comment.author)
            if recovery and ticket.current_head is not None
            else None
        )
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            outcome, state = self._retry_in_transaction(
                connection,
                ticket,
                comment,
                prior_attempts=prior_attempts,
                memory=memory,
                recovery=(fields, view) if recovery else None,
            )
            connection.commit()
        if state is not None:
            self.port._write_state_label(ticket, state)
        return True, outcome

    def _retry_in_transaction(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        *,
        prior_attempts: Sequence[RetryAttempt] | None = None,
        memory: TicketMemory | None = None,
        recovery: tuple[Mapping[str, str], HoldView | None] | None = None,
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
        if row is not None and row["workflow_state"] in TERMINAL_STATES:
            return record_retry(
                connection, ticket, comment, reason, None, "rejected-retry-not-stuck", at=now
            ), None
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
        if recovery is not None:
            if row is None or row["stuck"] or row["workflow_state"] != "awaiting-ok":
                outcome, job, state = "rejected-recovery-not-held", None, None
            elif _harness_job_active(connection, key):
                outcome, job, state = "rejected-retry-job-active", None, None
            else:
                fields, view = recovery
                outcome, job, state = self.port.qa.recover_primary_in_transaction(
                    connection, ticket, comment, fields, row, view
                )
            return record_retry(connection, ticket, comment, None, job, outcome, at=now), state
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
            if job.request.action == "fix" and _merge_only(job.request.detail) and (
                self.port._queue_owns_base_updates(
                    ticket.repo, ticket.ticket_id, connection=connection
                )
                or (
                    job.request.head is not None
                    and ticket.current_head is not None
                    and _matching_head(job.request.head, ticket.current_head) is None
                )
            ):
                held_update = self._is_held_base_update(connection, ticket, job)
                refusal = self._base_update_retry_refusal(
                    connection, ticket, target=job, held_update=held_update
                )
                connection.execute(
                    "UPDATE jobs SET failure_handled = 1 WHERE id = ? AND state = 'failed'",
                    (job.id,),
                )
                if refusal is not None:
                    self.port._record_job_event(
                        connection,
                        job,
                        "retry-skipped",
                        f"stranded merge-only fix at {(job.request.head or 'none')[:12]} "
                        f"skipped at {(ticket.current_head or 'none')[:12]} ({refusal})",
                        now,
                    )
                    return record_retry(
                        connection, ticket, comment, reason, None, refusal, at=now
                    ), state
                generation = (int(row["generation"]) if row is not None else job.request.generation) + 1
                replay_state = _replay_state(
                    job, None if row is None else row["workflow_state"]
                )
                if row is not None:
                    connection.execute(
                        "UPDATE ticket_state SET generation = ? WHERE repo = ? AND ticket_id = ?",
                        (generation, *key),
                    )
                request = self._retry_request(
                    connection,
                    ticket,
                    comment,
                    row if row is not None else {"stuck_reason": reason, "review_round": 0},
                    "replay",
                    job,
                    generation,
                    0,
                    replay_state,
                    reason=reason,
                    prior_attempts=prior_attempts,
                    memory=memory,
                )
                assert request is not None
                retargeted, _ = self.port._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    request,
                    dedupe_key=f"retry:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}",
                )
                return record_retry(
                    connection, ticket, comment, reason, retargeted, "queued-retry-fix", at=now
                ), replay_state
            requeued = requeue_link_drop(
                connection, job.id, now=now, reason=f"retry {comment.id}: {detail}"
            )
            if requeued is not None and requeued[0] == REQUEUED_LINK_DROP:
                ctx = build_retry_context(
                    connection,
                    ticket,
                    reason,
                    prior_attempts=prior_attempts,
                    memory=None if job.request.action == "review" else memory,
                    step_action=job.request.action,
                    recipient=job.request.recipient,
                    trusted=self.port._trusted,
                )
                detail_row = connection.execute(
                    "SELECT detail FROM jobs WHERE id = ?", (job.id,)
                ).fetchone()
                if detail_row is not None:
                    requeue_fields: dict[str, object] = {"retry_context": retry_context_record(ctx)}
                    if job.request.action == "review":
                        requeue_fields.update(
                            retry_comment=comment.id,
                            retry_comment_url=comment.url,
                            retry_reason=_retry_reason(comment),
                        )
                    updated = _with_fields(detail_row["detail"], **requeue_fields)
                    connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (updated, job.id))
                self.port._restamp_capabilities(connection, job.id, ticket)
            return record_retry(
                connection, ticket, comment, reason, job, "queued-retry-stranded",
                at=self.queue.now(),
            ), state
        if row is None or not row["stuck"]:
            if self.unlanded_plan(connection, ticket) is not None:
                ctx = build_retry_context(
                    connection,
                    ticket,
                    reason,
                    prior_attempts=prior_attempts,
                    memory=memory,
                    step_action="plan",
                    recipient=_planner_harness(ticket),
                    trusted=self.port._trusted,
                )
                job = self.replan_in_transaction(
                    connection,
                    ticket,
                    comment,
                    preserve_plan_mode=True,
                    retry_context=ctx,
                    memory=memory,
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
                idle=HELD_HANDOFF, prior_attempts=prior_attempts, memory=memory,
            )
        step = _retry_step(reason, row["workflow_state"], None if target is None else target.state)
        return self._run_step(
            connection, ticket, comment, row, reason, step, target, held,
            prior_attempts=prior_attempts, memory=memory,
        )

    def resume_after_held_handoff(self, ticket: TrackedTicket) -> None:
        """Queue the job a retry skipped when the handoff it waited on was refused."""
        with self.connect() as connection:
            retry = _newest_retry(connection, ticket)
            if retry is None or retry["outcome"] != HELD_HANDOFF:
                return
        memory = self._recall_memory(ticket)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self._resume_after_held_handoff(connection, ticket, memory=memory)
            connection.commit()
        if state is not None:
            self.port._write_state_label(ticket, state)

    def _resume_after_held_handoff(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        *,
        memory: TicketMemory | None = None,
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
        deferred_attempts = _pop_deferred_prior_attempts(connection, ticket, comment.id)
        reason = retry["stuck_reason"]
        step = _retry_step(reason, row["workflow_state"], target.state)
        return self._run_step(
            connection,
            ticket,
            comment,
            row,
            reason,
            step,
            target,
            [],
            prior_attempts=deferred_attempts or None,
            memory=memory,
        )[1]

    def _is_held_base_update(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        target: Job,
    ) -> bool:
        instruction = _detail_field(target.request.detail, "instruction")
        if isinstance(instruction, str) and "while it waits for an ok:" in instruction:
            return True
        key = (ticket.repo.lower(), ticket.ticket_id)
        if (
            connection.execute(
                """
                SELECT 1 FROM review_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ? AND outcome = 'held-base-update'
                """,
                (*key, target.request.source_comment_id),
            ).fetchone()
            is not None
        ):
            return True
        if target.request.head is None:
            return False
        if (
            connection.execute(
                """
                SELECT 1 FROM jobs j
                JOIN review_events r
                  ON r.repo = lower(j.repo)
                 AND r.ticket_id = j.ticket_id
                 AND r.comment_id = j.source_comment_id
                WHERE lower(j.repo) = ? AND j.ticket_id = ? AND j.action = 'fix'
                  AND r.outcome = 'held-base-update'
                  AND lower(j.head) = ?
                """,
                (*key, target.request.head.lower()),
            ).fetchone()
            is not None
        ):
            return True
        hold = connection.execute(
            "SELECT head, approve_comment_id FROM ship_holds WHERE repo = ? AND ticket_id = ?",
            key,
        ).fetchone()
        return (
            hold is not None
            and bool(hold["head"])
            and _matching_head(str(hold["head"]), target.request.head) is not None
            and connection.execute(
                """
                SELECT 1 FROM review_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ? AND outcome = 'held-base-update'
                """,
                (*key, str(hold["approve_comment_id"])),
            ).fetchone()
            is not None
        )

    def _base_update_retry_refusal(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        *,
        target: Job | None,
        held_update: bool = False,
    ) -> str | None:
        head = ticket.current_head
        if head is None:
            return "rejected-retry-no-head"
        eligible = (
            ticket.mergeable_state in ("dirty", "behind")
            and not self.port._queue_owns_base_updates(
                ticket.repo, ticket.ticket_id, connection=connection
            )
            if held_update
            else self.port._needs_conflict_base_update(
                ticket, head, ticket.ci.get(head), connection=connection
            )
        )
        if not eligible:
            return "rejected-retry-not-conflicting"
        if target is None:
            if (
                self.port._existing_conflict_repair(connection, ticket, head, done_only=False)
                is not None
            ):
                return "rejected-retry-already-repaired"
            return None
        same_head = (
            target.request.head is not None
            and _matching_head(target.request.head, head) is not None
        )
        if same_head:
            if (
                target.state == "done"
                or self.port._existing_conflict_repair(connection, ticket, head, done_only=True)
                is not None
            ):
                return "rejected-retry-already-repaired"
            return None
        if (
            self.port._existing_conflict_repair(connection, ticket, head, done_only=False)
            is not None
        ):
            return "rejected-retry-already-repaired"
        return None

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
        prior_attempts: Sequence[RetryAttempt] | None = None,
        memory: TicketMemory | None = None,
    ) -> tuple[str, str | None]:
        key = (ticket.repo.lower(), ticket.ticket_id)
        if step == "base-update":
            refusal = self._base_update_retry_refusal(connection, ticket, target=None)
            if refusal is not None:
                return record_retry(
                    connection, ticket, comment, reason, None, refusal, at=self.queue.now()
                ), None
        elif step == "replay" and target is not None:
            cap = self.port._effective_cap(ticket, connection)
            refusal = _replay_refusal(ticket, row, target, cap=cap)
            if (
                refusal is None
                and target.request.action == "fix"
                and _merge_only(target.request.detail)
            ):
                refusal = self._base_update_retry_refusal(
                    connection,
                    ticket,
                    target=target,
                    held_update=self._is_held_base_update(connection, ticket, target),
                )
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
        elif step in ("ci-fix", "base-update"):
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
                connection,
                ticket,
                comment,
                row,
                step,
                target,
                generation,
                gaps,
                state,
                reason=reason,
                prior_attempts=prior_attempts,
                memory=memory,
            )
        )
        if request is None:
            now = self.queue.now()
            if idle == HELD_HANDOFF:
                _save_deferred_prior_attempts(
                    connection, ticket, comment.id, prior_attempts, at=now
                )
            return record_retry(
                connection, ticket, comment, reason, None, idle, at=now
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
        retry_context: RetryContext | Mapping[str, object] | None = None,
        memory: TicketMemory | None = None,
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
        detail = self.port._job_detail(
            ticket, action="plan", plan_mode=plan_mode, ticket_memory=memory
        )
        if retry_context is not None:
            record = (
                retry_context_record(retry_context)
                if isinstance(retry_context, RetryContext)
                else dict(retry_context)
            )
            detail = _with_fields(detail, retry_context=record)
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
                detail=detail,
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
        *,
        reason: str | None = None,
        prior_attempts: Sequence[RetryAttempt] | None = None,
        memory: TicketMemory | None = None,
    ) -> JobRequest | None:
        step_action = (
            target.request.action
            if step == "replay" and target is not None
            else "fix"
            if step in ("ci-fix", "base-update")
            else "update-from-main"
            if step == "update"
            else step
        )
        if step == "replay":
            assert target is not None
            actual_recipient = (
                ticket.factory.reviewer_harness
                if target.request.action == "review"
                else target.request.recipient
            )
        elif step_action == "plan":
            actual_recipient = _planner_harness(ticket)
        else:
            actual_recipient = ticket.factory.builder_harness
        step_memory = None if step_action == "review" else memory
        ctx_record = retry_context_record(
            build_retry_context(
                connection,
                ticket,
                row["stuck_reason"] if reason is None else reason,
                prior_attempts=prior_attempts,
                memory=step_memory,
                step_action=step_action,
                recipient=actual_recipient,
                trusted=self.port._trusted,
            )
        )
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
                "retry_context": ctx_record,
            }
            head = target.request.head
            if target.request.action == "fix":
                if state in FIX_REPLAY_STATES:
                    extra["workflow_state"] = state
                if _merge_only(target.request.detail):
                    current_head = ticket.current_head
                    assert current_head is not None
                    head = current_head
                    if _detail_field(target.request.detail, "head") != current_head:
                        extra["head"] = current_head
                        extra["instruction"] = (
                            f"The approved PR is {ticket.mergeable_state} against "
                            f"{ticket.factory.base_branch} while it waits for an ok: "
                            f"merge {ticket.factory.base_branch} in."
                            if self._is_held_base_update(connection, ticket, target)
                            else f"The PR conflicts with {ticket.factory.base_branch}, so GitHub "
                            f"ran no CI on {current_head}: merge {ticket.factory.base_branch} in."
                        )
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
                            detail,
                            retry_of=target.id,
                            retry_comment=comment.id,
                            retry_comment_url=comment.url,
                            retry_reason=_retry_reason(comment),
                            retry_context=ctx_record,
                        ),
                    )
                head = matched
                extra["retry_comment_url"] = comment.url
                extra["retry_reason"] = _retry_reason(comment)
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
            replay = replace(
                target.request,
                generation=generation,
                attempt=attempt,
                head=head,
                detail=_with_fields(target.request.detail, **extra),
            )
            return self.port._with_current_capabilities(connection, replay, ticket)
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
                ticket_memory=step_memory,
            )
        elif step == "base-update":
            head = ticket.current_head
            if head is None:
                return None
            action = "fix"
            detail = self.port._job_detail(
                ticket,
                action=action,
                head=head,
                round_number=round_number,
                cap=self.port._effective_cap(ticket, connection),
                instruction=(
                    f"The PR conflicts with {ticket.factory.base_branch}, so GitHub "
                    f"ran no CI on {head}: merge {ticket.factory.base_branch} in."
                ),
                kind="merge-only",
                resume=True,
                workflow_state=state,
                ticket_memory=step_memory,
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
                ticket_memory=step_memory,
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
                ticket_memory=step_memory,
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
            detail=_with_fields(detail, retry_comment=comment.id, retry_context=ctx_record),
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
