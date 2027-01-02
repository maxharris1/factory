"""Job detail, step enqueue and Grok wake delivery."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from collections.abc import Callable, Collection, Sequence
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, TypeVar

from lib import job_detail
from lib.attention import DEDUPE_DROPPED, DRIVER_WAKE_UNANSWERED
from lib.dispatch.constants import (
    APPROVE_REJECTION_NOTES,
    GROK_WAKE_REASONS,
    GROK_WAKE_SKIP,
    LOCAL_GATE_UNFIXED,
    LOCAL_GATE_WAITING,
    MAIN_FIX_PROOF_UNAVAILABLE,
    ORCHESTRATOR,
    ORCHESTRATOR_COMMAND_KINDS,
    REBASE_REJECTION_NOTES,
    RETRY_REJECTION_NOTES,
)
from lib.dispatch.helpers import (
    _ANSWERS,
    _comment_link,
    _detail_field,
    _detail_round_number,
    _grok_logical_key,
    _handoff_fields,
    _is_report_evidence_job,
    _matching_head,
    _post_to,
    _resolve_plan_routing,
    _routing_payload,
    _scope,
    VENUE_ACTION_ROLE,
    failed_checks,
    local_has_capacity_on,
    plan_mode_of,
    resolve_venue_payload,
    ticket_capabilities,
)
from lib.dispatch.retry import _harness_job_active
from lib.dispatch.shared_rules import first_review_after_port
from lib.dispatch.types import Comment, TrackedTicket
from lib.feeder_gates import MAIN_FIX_LABEL, parse_gate_lines
from lib.grok_delivery import GrokDeliveryError, PullDriverDelivery, wake_body
from lib.handoff import HandoffError, parse_comment
from lib.max_actions import wait_facts, wait_of
from lib.pre_ready import planned
from lib.qa_proof_placement import JOB_CAPABILITIES
from lib.queue import (
    HARNESS_ACTIONS,
    LOCAL_GATE_EVENTS,
    LOCAL_GATE_FAILED,
    LOCAL_GATE_PASSED,
    LOCAL_GATE_UNAVAILABLE,
    PRE_READY_DEFERRED,
    PRE_READY_EVENTS,
    PRE_READY_FAILED,
    PRE_READY_PASSED,
    PRE_READY_UNAVAILABLE,
    STOPPED_BY_APPROVER,
    Job,
    JobRequest,
    QueueError,
    cancel_active_stuck_job,
    job_from_row,
    passed_detail,
    passed_head,
    stuck_wake_suppressed,
)
from lib.queue import plan_round as _plan_round
from lib.role_router import Candidate
from lib.ticket_type import ticket_type_of
from lib.update_check import RebaseScope, UpdateScope

if TYPE_CHECKING:
    from lib.dispatch.qa import QaEvidence, QaFix
    from lib.dispatch.rebase import RebaseStep
    from lib.evidence.ci import CIEvidence
    from lib.evidence.criteria import CriteriaEvidence
    from lib.evidence.receipt import EvidenceReceipt
    from lib.factory_md import FactoryConfig
    from lib.role_context import KnowledgeContext
    from lib.ticket_memory import TicketMemory

T = TypeVar("T")

DriverWakeStep = Literal["wait", "rewake", "flag"]


def driver_wake_step(
    deliveries: Sequence[float | None], rewoken: bool, now: float, timeout: float
) -> DriverWakeStep:
    if not deliveries or None in deliveries:
        return "wait"
    if now - max(deliveries) < timeout:
        return "wait"
    return "flag" if rewoken else "rewake"


CRITICAL_WAKE_ACTIONS = frozenset(
    {"stuck", "capped", "blocked", "awaiting-ok", "ship-failed"}
)


class DetailMixin:
    def _deliver_grok_jobs(self, deferred: set[str]) -> None:
        while (
            job := self.queue.claim(
                "grok",
                excluded_job_ids=deferred,
            )
        ) is not None:
            route = self.inbox.wake_route(job)
            inbox = route.driver_inbox if route is not None else None
            pull_driver = isinstance(self.grok_delivery, PullDriverDelivery)
            uses_webhook = (not pull_driver) and (inbox is None or route.grok_webhook)
            if uses_webhook and self.queue.now() < getattr(self, "_grok_backoff_until", 0.0):
                self._release_grok_job(job, deferred)
                continue
            try:
                if pull_driver:
                    logical_key = _grok_logical_key(job)
                    if not self.inbox.queue_pull_wake(job, logical_key, inbox=inbox):
                        continue
                    if self._retire_stopped_stuck_wake(job):
                        continue
                    receipt = self.grok_delivery.deliver(job, logical_key=logical_key)
                elif inbox is not None and not route.grok_webhook:
                    if not self.inbox.queue_post(job, inbox):
                        continue
                    receipt = f"inbox:{_grok_logical_key(job)}"
                else:
                    if inbox is not None:
                        if self._retire_stopped_stuck_wake(job):
                            continue
                        try:
                            posted = self.inbox.queue_post(job, inbox)
                        except Exception as exc:
                            self._record_job_error(job, exc, prefix="driver-inbox:")
                        else:
                            if not posted:
                                continue
                    logical_key = _grok_logical_key(job)
                    if self._retire_stopped_stuck_wake(job):
                        continue
                    receipt = self.grok_delivery.deliver(job, logical_key=logical_key)
                    if self.log is not None:
                        request = job.request
                        digest = hashlib.sha256(wake_body(job, logical_key)).hexdigest()
                        self.log(
                            f"wake delivered: job={job.id} repo={request.repo} "
                            f"ticket={request.ticket_id} action={request.action} "
                            f"attempt={request.attempt} body_sha256={digest}"
                        )
                if not isinstance(receipt, str) or not receipt:
                    raise ValueError("Grok delivery receipt must be a non-empty string")
                self._finish_grok_job(job, receipt)
            except Exception as exc:
                if isinstance(exc, GrokDeliveryError):
                    self._record_job_error(job, f"{type(exc).__name__}:{exc.detail}",
                                           prefix="grok-delivery:")
                    if exc.retry_after is not None:
                        self._grok_backoff_until = self.queue.now() + exc.retry_after
                else:
                    self._record_job_error(job, exc, prefix="grok-delivery:")
                self._release_grok_job(job, deferred)

    def _release_grok_job(self, job: Job, deferred: set[str]) -> None:
        try:
            released = self.queue.release(job.id, owner="grok")
        except Exception as exc:
            if isinstance(exc, QueueError) and self._is_cancelled_stuck_job(job):
                return
            self._record_job_error(job, exc, prefix="grok-delivery-release:")
            deferred.add(job.id)
        else:
            if released.state == "queued":
                deferred.add(job.id)

    def _retire_stopped_stuck_wake(self, job: Job) -> bool:
        if job.request.action != "stuck":
            return False
        now = self.queue.now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not stuck_wake_suppressed(connection, job):
                connection.commit()
                return False
            cancel_active_stuck_job(connection, job.id, STOPPED_BY_APPROVER, now)
            connection.commit()
        return True

    def _is_cancelled_stuck_job(self, job: Job) -> bool:
        if job.request.action != "stuck":
            return False
        with self._connect() as connection:
            row = connection.execute(
                "SELECT state FROM jobs WHERE id = ?",
                (job.id,),
            ).fetchone()
        return row is not None and row["state"] == "cancelled"

    def _finish_grok_job(self, job: Job, receipt: str) -> None:
        try:
            self.queue.finish(
                job.id,
                owner="grok",
                handoff_comment_id=receipt,
            )
        except QueueError:
            if self._is_cancelled_stuck_job(job):
                return
            raise

    def _backstop_driver_wakes(self) -> None:
        with self._connect() as connection:
            facts = wait_facts(connection)
            states = {
                (str(row["repo"]).lower(), str(row["ticket_id"])): row
                for row in connection.execute(
                    "SELECT repo, ticket_id, workflow_state, stuck FROM ticket_state"
                )
            }
            flagged = {
                (str(row["repo"]), str(row["ticket_id"]))
                for row in connection.execute(
                    "SELECT repo, ticket_id FROM needs_attention WHERE reason = ?",
                    (DRIVER_WAKE_UNANSWERED,),
                )
            }
            rewakes = connection.execute(
                """
                SELECT jobs.id, jobs.repo, jobs.ticket_id, jobs.source_comment_id, jobs.state
                FROM jobs LEFT JOIN driver_inbox AS inbox ON inbox.job_id = jobs.id
                WHERE jobs.dedupe_key LIKE 'driver-rewake:%'
                  AND (
                      jobs.state = 'queued'
                      OR (jobs.state = 'done' AND (inbox.status != 'posted' OR inbox.pull_state = 'queued'))
                  )
                """
            ).fetchall()

        def asking(key: tuple[str, str]) -> str | None:
            state, fact = states.get(key), facts.get(key, {})
            if state is None:
                return None
            wait = wait_of(
                str(state["workflow_state"]),
                bool(state["stuck"]),
                question_id=fact.get("question_id"),
                parked_outcome=fact.get("parked"),
            )
            return fact.get("question_id") if wait is not None and wait.why == "question" else None

        for row in rewakes:
            if asking((str(row["repo"]).lower(), str(row["ticket_id"]))) == row["source_comment_id"]:
                continue
            try:
                with self._connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if row["state"] == "queued":
                        self.queue.cancel(row["id"], "question-settled", connection=connection)
                    else:
                        connection.execute(
                            "DELETE FROM driver_inbox WHERE job_id = ? AND (status != 'posted' OR pull_state = 'queued')",
                            (row["id"],),
                        )
                    connection.commit()
            except Exception as exc:
                self.record_poll_exception(
                    row["repo"], row["ticket_id"], exc, prefix="driver-wake:"
                )
        for key, ticket in list(self._polled.items()):
            question_id = asking(key)
            if question_id is None and key not in flagged:
                continue
            try:
                self._backstop_driver_wake(ticket, question_id)
            except Exception as exc:
                self.record_poll_exception(
                    ticket.repo, ticket.ticket_id, exc, prefix="driver-wake:"
                )
        self._backstop_undelivered_critical_wakes()

    def _undelivered_critical_wakes(self, connection: sqlite3.Connection) -> list[sqlite3.Row]:
        cutoff = self.queue.now() - self.job_states.driver_wake_seconds
        actions = sorted(CRITICAL_WAKE_ACTIONS)
        marks = ", ".join("?" for _ in actions)
        return connection.execute(
            f"""
            SELECT id, repo, ticket_id, action, created_at
            FROM jobs
            WHERE recipient = 'grok' AND state = 'queued'
              AND action IN ({marks}) AND created_at <= ?
            ORDER BY created_at, id
            """,
            (*actions, cutoff),
        ).fetchall()

    def _flag_names_undelivered_wake(self, connection: sqlite3.Connection, repo: str, ticket_id: str) -> bool:
        flag = connection.execute(
            "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
            (repo.lower(), ticket_id, DRIVER_WAKE_UNANSWERED),
        ).fetchone()
        return flag is not None and any(
            str(row["repo"]).lower() == repo.lower()
            and str(row["ticket_id"]) == ticket_id
            and str(flag["detail"]).startswith(_undelivered_wake(row))
            for row in self._undelivered_critical_wakes(connection)
        )

    def _backstop_undelivered_critical_wakes(self) -> None:
        """Raise needs_attention if any critical driver wake stays undelivered
        (queued past driver_wake_seconds) due to webhook/429/network outages."""
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                rows = self._undelivered_critical_wakes(connection)
                now = self.queue.now()
                for row in rows:
                    minutes = int((now - float(row["created_at"])) // 60)
                    self._flag_attention_once(
                        connection,
                        str(row["repo"]),
                        str(row["ticket_id"]),
                        DRIVER_WAKE_UNANSWERED,
                        f"{_undelivered_wake(row)} for {minutes} min",
                    )
                connection.commit()
        except Exception as exc:
            self.record_poll_exception("driver-wake", "-", exc, prefix="driver-wake:")

    def _backstop_driver_wake(self, ticket: TrackedTicket, question_id: str | None) -> None:
        repo, ticket_id = ticket.repo, ticket.ticket_id
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if question_id is None:
                if not self._flag_names_undelivered_wake(connection, repo, ticket_id):
                    self.clear_attention(
                        repo, ticket_id, DRIVER_WAKE_UNANSWERED, connection=connection
                    )
                connection.commit()
                return
            head = ticket.current_head or "-"
            rewake_prefix = f"driver-rewake:{_scope(repo, ticket_id)}:{question_id}:"
            wakes = connection.execute(
                """
                SELECT jobs.*, CASE
                    WHEN jobs.state != 'done' THEN NULL
                    WHEN jobs.handoff_comment_id LIKE 'inbox:%' THEN inbox.posted_at
                    WHEN jobs.handoff_comment_id LIKE 'pull:%' THEN COALESCE(inbox.acked_at, inbox.finished_at, inbox.created_at)
                    ELSE jobs.finished_at
                END AS delivered_at
                FROM jobs LEFT JOIN driver_inbox AS inbox ON inbox.job_id = jobs.id
                WHERE lower(jobs.repo) = ? AND jobs.ticket_id = ? AND jobs.recipient = 'grok'
                  AND jobs.action = 'clarify' AND jobs.source_comment_id = ?
                  AND jobs.state IN ('queued', 'running', 'done')
                """,
                (repo.lower(), ticket_id, question_id),
            ).fetchall()
            deliveries = [row["delivered_at"] for row in wakes]
            rewoken = connection.execute(
                "SELECT 1 FROM jobs WHERE substr(dedupe_key, 1, ?) = ?",
                (len(rewake_prefix), rewake_prefix),
            ).fetchone() is not None
            now = self.queue.now()
            step = driver_wake_step(
                deliveries, rewoken, now, self.job_states.driver_wake_seconds
            )
            if step == "wait":
                connection.commit()
                return
            latest = job_from_row(max(wakes, key=lambda row: row["delivered_at"]), connection)
            if step == "rewake":
                self.queue.enqueue_in_transaction(
                    connection,
                    replace(latest.request, attempt=2),
                    dedupe_key=f"{rewake_prefix}{head}",
                )
            else:
                minutes = int((now - min(deliveries)) // 60)
                self._flag_attention_once(
                    connection,
                    repo,
                    ticket_id,
                    DRIVER_WAKE_UNANSWERED,
                    f"clarify wake {latest.id} at head {head} unanswered for {minutes} min",
                )
            connection.commit()

    grok_wake_skip: frozenset[str] = GROK_WAKE_SKIP

    def wake_grok_once(
        self,
        ticket: TrackedTicket,
        *,
        reason: str,
        source_comment_id: str,
        detail: str,
        head: str | None = None,
        once_key: str | None = None,
        skip_allowed: bool = True,
        rejected_go: Comment | None = None,
    ) -> None:
        """T7: one Grok wake per stop, across restarts.

        refused wakes once per ticket. blocked and capped wake once per
        ticket and head. unparsed, ship-failed and go-not-from-approver wake
        once per comment. A caller's once_key replaces the reason's key, as
        a BLOCKED verdict wakes once per verdict comment.
        stuck goes through the ticket's stuck flag, which wakes once.
        """
        if reason not in GROK_WAKE_REASONS:
            raise ValueError(f"unknown wake reason {reason!r}")
        repo, ticket_id = ticket.repo, ticket.ticket_id
        timeout_seconds = ticket.job_timeout_minutes * 60
        if once_key is None:
            if reason in ("unparsed", "ship-failed", "rejected", "stale", "go-not-from-approver"):
                once_key = source_comment_id
            elif reason in (
                "blocked",
                "capped",
                "done",
                "awaiting-ok",
                "ci-rerun-refused",
                MAIN_FIX_PROOF_UNAVAILABLE,
            ):
                once_key = head or "-"
            else:
                once_key = "-"
        if reason == "stuck":
            self._mark_stuck_and_wake(
                repo=repo,
                ticket_id=ticket_id,
                source_comment_id=source_comment_id,
                timeout_seconds=timeout_seconds,
                reason="t7-stuck",
                detail=detail,
            )
            return
        dedupe_key = f"t7:{_scope(repo, ticket_id)}:{reason}:{once_key}"
        request = self._grok_request(
            JobRequest(
                repo=repo,
                ticket_id=ticket_id,
                action=reason,
                recipient="grok",
                source_comment_id=source_comment_id,
                timeout_seconds=timeout_seconds,
                generation=self._generation(repo, ticket_id),
                head=head,
                detail=detail,
            )
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM skipped_wakes WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone():
                return
            if rejected_go is not None:
                stop = connection.execute(
                    """
                    SELECT paused_question_id FROM ticket_state
                    WHERE repo = ? AND ticket_id = ? AND workflow_state = 'waiting-max'
                    """,
                    (repo.lower(), ticket_id),
                ).fetchone()
                if stop is not None:
                    skip_allowed = False
                    payload = json.loads(request.detail or "{}")
                    payload["workflow_state"] = "waiting-max"
                    if stop_id := stop["paused_question_id"]:
                        payload["stop_comment_id"] = stop_id
                        payload["stop"] = self._wake_link(repo, ticket_id, stop_id)
                    payload["note"] = "Review the stop and ask the approver for a fresh, unedited decision."
                    request = replace(
                        request, detail=json.dumps(payload, separators=(",", ":"), sort_keys=True)
                    )
                elif not self._trusted_bots(rejected_go):
                    return
            if skip_allowed and self._skips_wake(connection, ticket, reason):
                if not connection.execute(
                    "SELECT 1 FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
                ).fetchone():
                    connection.execute(
                        """
                        INSERT INTO skipped_wakes (
                            dedupe_key, repo, ticket_id, reason, once_key, body,
                            status, skipped_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                        """,
                        (
                            dedupe_key,
                            repo.lower(),
                            ticket_id,
                            reason,
                            once_key,
                            _skip_notice(reason, once_key, request.detail or ""),
                            self.queue.now(),
                        ),
                    )
                    connection.commit()
                return
            self.queue.enqueue_in_transaction(connection, request, dedupe_key=dedupe_key)
            connection.commit()

    def _skips_wake(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, reason: str
    ) -> bool:
        if reason not in self.grok_wake_skip:
            return False
        if ticket.pr_number is None and ticket.factory.tickets != "github":
            return False
        return reason != "done" or not connection.execute(
            "SELECT 1 FROM followup_filings WHERE repo = ? AND ticket_id = ?",
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchone()

    def _drain_skipped_wakes(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT dedupe_key, reason, once_key, body FROM skipped_wakes
                WHERE repo = ? AND ticket_id = ? AND status = 'pending'
                ORDER BY skipped_at, dedupe_key
                """,
                key,
            ).fetchall()
        if not rows:
            return
        actions = self._review_actions(ticket)
        for row in rows:
            dedupe_key = str(row["dedupe_key"])
            actions.comment_once(
                ticket, str(row["body"]), _skip_marker(str(row["reason"]), str(row["once_key"]))
            )
            with self._connect() as connection:
                connection.execute(
                    "UPDATE skipped_wakes SET status = 'posted' WHERE dedupe_key = ?",
                    (dedupe_key,),
                )
                connection.commit()

    def _grok_request(self, request: JobRequest) -> JobRequest:
        return replace(
            request,
            detail=self._linked_wake_detail(
                request.repo,
                request.ticket_id,
                request.source_comment_id,
                request.detail or "",
            ),
        )

    def _linked_wake_detail(
        self,
        repo: str,
        ticket_id: str,
        source_comment_id: str,
        detail: str,
    ) -> str:
        try:
            parsed = json.loads(detail)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict):
            parsed = {"detail": detail}
        parsed.setdefault("link", self._wake_link(repo, ticket_id, source_comment_id))
        return json.dumps(parsed, separators=(",", ":"), sort_keys=True)

    def _wake_link(self, repo: str, ticket_id: str, source_comment_id: str) -> str:
        ticket = self._polled.get((repo.lower(), ticket_id))
        if ticket is not None:
            for comment in ticket.comments:
                if comment.id == source_comment_id and comment.url:
                    return comment.url
        with self._connect() as connection:
            remembered = connection.execute(
                """
                SELECT link FROM comment_links
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (repo.lower(), ticket_id, source_comment_id),
            ).fetchone()
        if remembered is not None and remembered["link"]:
            return str(remembered["link"])
        if ticket is not None and ticket.ticket_url:
            return ticket.ticket_url
        return f"comment:{source_comment_id}"

    def _enqueue_or_flag(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        request: JobRequest,
        *,
        dedupe_key: str,
        ci: CIEvidence | None = None,
        qa: QaEvidence | None = None,
        accepted_ready: bool = False,
    ) -> tuple[Job, Comment | None]:
        """Enqueue comment's step; when dedupe drops the job, flag the ticket
        (issue #84). Returns the job holding the key and the later trusted
        comment that already answered the step, which _enqueue_step cancels
        in the same transaction.

        A drop is benign while the job already holding the key is still
        queued or running. When that job is finished, the comment queues
        nothing and the ticket would stall silently, so it is flagged
        needs-attention instead. A job that is queued clears the flag.
        """
        if request.action in ("review", "fix") or json.loads(request.detail or "{}").get("resume"):
            ticket = self._fresh_issue(ticket)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job, answered = self._enqueue_step(
                connection, ticket, comment, request, dedupe_key=dedupe_key, ci=ci, qa=qa
            )
            if accepted_ready:
                self._capture_upkeep(connection, ticket, request.head, merged=False)
            if answered is None:
                self._flag_dropped(connection, ticket, request, job)
            connection.commit()
        return job, answered

    def _flag_dropped(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        request: JobRequest,
        job: Job,
    ) -> None:
        if job.request.source_comment_id == request.source_comment_id:
            self.clear_attention(
                ticket.repo, ticket.ticket_id, DEDUPE_DROPPED, connection=connection
            )
        elif job.state not in ("queued", "running") and not _harness_job_active(
            connection, (ticket.repo.lower(), ticket.ticket_id)
        ):
            self.flag_attention(
                ticket.repo,
                ticket.ticket_id,
                DEDUPE_DROPPED,
                f"{request.action} for comment {request.source_comment_id} matched "
                f"finished job {job.id} ({job.state}); nothing was queued",
                connection=connection,
            )

    def _effective_review_request(
        self, ticket: TrackedTicket, request: JobRequest
    ) -> JobRequest:
        if (
            request.action == "review"
            and request.recipient != ticket.factory.reviewer_harness
            and ticket.factory.reviewer_harness not in self.refused_harnesses
            and (
                request.recipient in self.refused_harnesses
                or request.recipient in {writer.harness for writer in self._started_writers(ticket)}
            )
        ):
            return _review_for_reviewer_of_record(ticket, request)
        return request

    def _enqueue_step(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        request: JobRequest,
        *,
        dedupe_key: str,
        ci: CIEvidence | None = None,
        qa: QaEvidence | None = None,
    ) -> tuple[Job, Comment | None]:
        """Enqueue the step comment asks for in the caller's open transaction,
        and cancel it in that transaction when a later trusted comment in the
        read already answered it (#108). Every plan, build, fix and review a
        comment queues goes through here, so no claim sees an answered step
        queued. Returns the job and that answer.
        """
        if request.recipient == "grok":
            request = self._grok_request(request)
        request = self._effective_review_request(ticket, request)
        request = self._with_evidence(connection, ticket, comment, request, ci=ci, qa=qa)
        job = self.queue.enqueue_in_transaction(connection, request, dedupe_key=dedupe_key)
        self._record_handled_time(connection, ticket, comment.id, self.queue.now())
        if request.action not in _ANSWERS:
            return job, None
        answered = self._answered_by(
            ticket,
            comment,
            request.action,
            request.recipient,
            queued_at=self._first_queued_at(job, connection=connection),
            head=request.head,
            round_number=_detail_round_number(request.detail),
            plan_round=_plan_round(request.detail),
            unhandled_plan_by_round=True,
            source=_detail_field(request.detail, "source"),
            job_id=job.id,
        )
        if answered is not None:
            self._cancel_answered(connection, job, request, answered)
        return job, answered

    def _reviewed_head(
        self, ticket: TrackedTicket, comment: Comment, through_round: int
    ) -> str | None:
        from lib.evidence.findings import findings_evidence

        with self._connect() as connection:
            comments = _verdict_sources(connection, ticket, comment)
            reviewers = _accepted_reviewers(connection, ticket)
        return findings_evidence(
            comments=comments,
            trusted_logins=self.trusted_logins,
            reviewers=reviewers,
            current_round=through_round + 1,
            bases={},
        ).reviewed_head

    def _fresh_issue(self, ticket: TrackedTicket) -> TrackedTicket:
        """Call before BEGIN IMMEDIATE: the GitHub read must not hold the queue's write lock."""
        if ticket.read_issue_body is None:
            return ticket
        body = ticket.read_issue_body()
        return replace(
            ticket,
            issue_body=ticket.issue_body if body is None else body,
            issue_refresh_failed=body is None,
            read_issue_body=None,
        )

    def _with_evidence(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        request: JobRequest,
        *,
        ci: CIEvidence | None = None,
        qa: QaEvidence | None = None,
    ) -> JobRequest:
        detail = json.loads(request.detail or "{}")
        resume = detail.get("resume") is True
        if request.action not in ("review", "fix") and not resume:
            return request
        from lib.evidence.ci import ci_evidence
        from lib.evidence.findings import findings_evidence
        from lib.evidence.instructions import instructions_evidence

        state = connection.execute(
            """
            SELECT plan_gap_count, paused_question_id FROM ticket_state
            WHERE repo = ? AND ticket_id = ?
            """,
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchone()
        scope = (ticket.repo.lower(), ticket.ticket_id)
        findings = findings_evidence(
            comments=_verdict_sources(connection, ticket, comment),
            trusted_logins=self.trusted_logins,
            reviewers=_accepted_reviewers(connection, ticket),
            current_round=(_detail_round_number(request.detail) or 1)
            + (request.action == "review"),
            bases=_review_bases(
                [
                    str(row["detail"] or "{}")
                    for row in connection.execute(
                        """
                        SELECT detail FROM jobs
                        WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
                        ORDER BY rowid
                        """,
                        scope,
                    )
                ]
                + ([request.detail or "{}"] if request.action == "review" else [])
            ),
        )
        rebase = detail.get("rebase") if request.action == "review" else None
        if rebase is not None and rebase["last_reviewed_head"] == findings.reviewed_head:
            findings = replace(findings, reviewed_base=rebase["reviewed_base"])
        result = ticket.ci.get(request.head or "")
        if ci is None and result is not None and result.status == "failure":
            ci = ci_evidence(failed=failed_checks(result), logs={})
        prior_detail = (
            self._resumed_step_detail(
                connection,
                ticket,
                comment,
                request.action,
                state["paused_question_id"] if state is not None else None,
            )
            if resume
            else None
        )
        existing_evidence = detail.get("evidence")
        prior_evidence = prior_detail.get("evidence") if isinstance(prior_detail, dict) else None
        qa_payload: dict[str, object] | None = (
            asdict(qa)
            if qa is not None
            else existing_evidence["qa"]
            if isinstance(existing_evidence, dict) and isinstance(existing_evidence.get("qa"), dict)
            else prior_evidence["qa"]
            if isinstance(prior_evidence, dict) and isinstance(prior_evidence.get("qa"), dict)
            else None
        )
        instructions = instructions_evidence(
            comments=ticket.comments,
            trusted_logins=self.trusted_logins,
            source_comment_id=comment.id,
            action=request.action,
            detail=detail,
            prior_detail=prior_detail,
            plan_gaps=int(state["plan_gap_count"]) if state is not None else 0,
            findings=findings.findings,
            approvers=self.approvals.logins,
        )
        evidence: dict[str, object] = {
            "criteria": asdict(_ticket_criteria(ticket)),
            "findings": asdict(findings),
            "instructions": asdict(instructions),
            "ci": asdict(ci) if ci is not None else None,
        }
        if qa_payload is not None:
            evidence["qa"] = qa_payload
        detail["evidence"] = evidence
        if "role_context" in detail:
            from lib import role_context
            from lib.dispatch.qa import QaEvidence

            packet = role_context.read_record(detail["role_context"])
            if qa is None and packet.review_target and qa_payload and isinstance(qa_payload.get("report_id"), str):
                qa = QaEvidence(
                    qa_payload["report_id"], qa_payload.get("result"),
                    qa_payload.get("report_url"), qa_payload.get("evidence_url"),
                )
            enriched = role_context.attach_evidence(packet, findings=findings, ci=ci, instructions=instructions, qa=qa)
            detail["role_context"] = role_context.to_record(enriched)
        return replace(
            request, detail=json.dumps(detail, separators=(",", ":"), sort_keys=True)
        )

    def _resumed_step_detail(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        action: str,
        question_id: str | None,
    ) -> dict[str, object] | None:
        rows = connection.execute(
            """
            SELECT id, detail FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND action = ?
              AND source_comment_id != ?
              AND (? IS NULL OR handoff_comment_id = ? OR handoff_comment_id IS NULL)
            ORDER BY coalesce(handoff_comment_id = ?, 0) DESC, created_at DESC, rowid DESC
            """,
            (
                ticket.repo.lower(),
                ticket.ticket_id,
                action,
                comment.id,
                question_id,
                question_id,
                question_id,
            ),
        ).fetchall()
        row = next(
            (
                candidate
                for candidate in rows
                if not _is_report_evidence_job(action, candidate["detail"])
            ),
            None,
        )
        if row is None:
            return None
        return json.loads(job_detail.load_row(connection, row["id"], row["detail"]) or "{}")

    def _review_scope(
        self,
        prior: dict[str, object] | None,
        head: str | None,
        *,
        keep_source: bool = True,
    ) -> tuple[UpdateScope | None, RebaseScope | None, str | None]:
        if not prior or head is None or prior.get("head") != head:
            return None, None, None
        prior_source = prior.get("source")
        source = (
            prior_source
            if keep_source and isinstance(prior_source, str) and prior_source in ("rebase", "qa-evidence")
            else None
        )
        return UpdateScope.from_detail(prior, head), RebaseScope.from_detail(prior, head), source

    def _break_glass(self, ticket: TrackedTicket) -> bool:
        if not ticket.factory.break_glass:
            return False
        from lib.main_fix import is_break_glass

        labels = ticket.labels
        if labels is None:
            main_fix = self.feeder is not None and self.feeder.main_fix_pr(ticket.repo, ticket.ticket_id)
            labels = (MAIN_FIX_LABEL,) if main_fix else ()
        return is_break_glass(labels, enabled=True)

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
        update: UpdateScope | None = None,
        rebase: RebaseScope | None = None,
        rebase_step: RebaseStep | None = None,
        plan_round: int | None = None,
        plan_mode: str | None = None,
        ci_failure: tuple[str, ...] = (),
        unmapped: str | None = None,
        qa_findings: QaFix | None = None,
        source: str | None = None,
        qa_gate: str | None = None,
        size_flag: dict[str, int | float] | None = None,
        resume_answer_ids: tuple[str, ...] = (),
        workflow_state: str | None = None,
        ticket_memory: TicketMemory | None = None,
        receipts: Sequence[EvidenceReceipt] = (),
        connection: sqlite3.Connection | None = None,
    ) -> str:
        if round_number is not None and cap is None:
            cap = self._effective_cap(ticket, connection)
        context: dict[str, object] = {
            "linear_url": ticket.ticket_url,
            "gitBranchName": ticket.git_branch_name,
            "base_branch": ticket.factory.base_branch,
            "pr_number": ticket.pr_number,
            "source_issue": ticket.source_issue,
            "brief": ticket.brief or ticket.ticket_url,
            "risk": ticket.risk,
            "round": f"{round_number}/{cap}" if round_number is not None else None,
            "reviewer_harness": ticket.factory.reviewer_harness,
            "verify_skill": ticket.factory.verify,
            "repo_skill_paths": [
                f".claude/skills/{skill}/SKILL.md"
                for skill in ticket.factory.skills
                if action != "review" or skill not in _verify_skills(ticket.factory)
            ],
            **({"verify_skills": sorted(_verify_skills(ticket.factory))} if action == "review" else {}),
            "post_to": _post_to(ticket.pr_number),
            "action": action,
            "head": head,
            "project_bot": ticket.grok_bot,
        }
        if action == "fix":
            context["workflow_state"] = workflow_state or "fixing"
        if instruction is not None:
            context["instruction"] = instruction
        if source is not None:
            context["source"] = source
        if qa_gate is not None:
            context["qa_gate"] = qa_gate
        if action == "build" and ticket.current_head is not None:
            context["start_head"] = ticket.current_head
        if action == "review":
            if ticket.changed_lines is not None and ticket.current_head == head:
                context["changed_lines"] = ticket.changed_lines
            if self._break_glass(ticket):
                context["break_glass"] = True
            if round_number is not None and update is None and source != "qa-evidence":
                with self._connect() if connection is None else nullcontext(connection) as reading:
                    if first_review_after_port(reading, (ticket.repo.lower(), ticket.ticket_id), round_number):
                        context["ported"] = True
                        rebase = None
        if action in ("plan", "build") and ticket.brief_text:
            context.update(brief_text=ticket.brief_text, brief_url=ticket.brief_url)
        if action in ("build", "fix") and ticket.brief_text:
            from lib.proof import required, to_detail

            if proof := required(ticket.brief_text, ticket.issue_body):
                context["proof"] = to_detail(proof)
        if action in ("plan", "build", "fix") and ticket.brief_comment is not None:
            if (ticket_type := ticket_type_of(ticket.brief_comment.body)) is not None:
                context["ticket_type"] = ticket_type
        if plan_text is not None:
            context["plan_text"] = plan_text
        if action in ("plan", "build") and (answers := self._answers(ticket)):
            context["answers"] = answers
        if action in ("plan", "build", "fix", "review", "update-from-main") and (
            decisions := self._decisions(ticket, connection)
        ):
            context["decisions"] = decisions
        planner_pick: Candidate | None = None
        if action == "plan":
            requested_mode: Literal["light", "full"] = (
                "light"
                if plan_mode == "light"
                else "full"
                if plan_mode == "full"
                else plan_mode_of(
                    None if ticket.brief_comment is None else ticket.brief_comment.body
                )
            )
            resolved_mode, ticket, planner_pick = _resolve_plan_routing(
                ticket, requested_mode, self.refused_harnesses
            )
            context["plan_mode"] = resolved_mode
        if ticket.factory_md is not None or planner_pick is not None:
            context["routing"] = _routing_payload(ticket, planner=planner_pick)
        required_capabilities = ticket_capabilities(
            ticket, action=action, kind="rebase" if rebase_step is not None else kind
        )
        if required_capabilities:
            context[JOB_CAPABILITIES] = required_capabilities
        if (
            venue_payload := self._resolve_venue_payload(
                ticket,
                action=action,
                connection=connection,
                kind=kind,
                is_rebase=(rebase_step is not None),
                planner_harness=None if planner_pick is None else planner_pick.harness,
                required_capabilities=required_capabilities,
            )
        ) is not None:
            context["venue"] = venue_payload
        if kind is not None:
            context["kind"] = kind
        if plan_round is not None:
            context["plan_round"] = plan_round
        if unmapped is not None:
            context["unmapped"] = unmapped
        if update is not None:
            context.update(
                kind="update",
                last_reviewed_head=update.last_reviewed_head,
                update_merge=update.merge,
                update_commits=list(update.commits),
            )
        if rebase is not None:
            context["rebase"] = {
                name: value
                for name, value in asdict(rebase).items()
                if value is not None and value is not False
            }
        if rebase_step is not None:
            context.update(kind="rebase", rebase=rebase_step.block())
        if size_flag is not None:
            context["size_flag"] = size_flag
        if ci_failure:
            context["ci_failure"] = {"failed_checks": list(ci_failure)}
        if qa_findings is not None:
            context["qa_findings"] = asdict(qa_findings)
        if ticket.stack is not None:
            context["stack"] = asdict(ticket.stack)
        if (no_ci_base := ticket.no_ci_base) is not None:
            context.update(no_ci_base=no_ci_base, local_checks=list(ticket.factory.ci_local_checks))
            if (gate := ticket.factory.ci_local_gate) is not None:
                context["local_gate"] = asdict(gate)
                if (gate_head := self._local_gate_head(ticket, connection)) is not None:
                    context["local_gate_head"] = gate_head
        if resume:
            # Claim order (lib/queue.py): a resumed paused step goes before
            # bug and ordinary work, after urgent (issue #85).
            context["resume"] = True
        if resume_answer_ids:
            context["resume_answer_ids"] = list(resume_answer_ids)
        if action in ("plan", "build", "fix", "review") and context.get("kind") not in ("merge-only", "rebase"):
            self._add_role_context(ticket, context, ticket_memory, receipts, update, rebase)
        return json.dumps(context, separators=(",", ":"), sort_keys=True)

    def _add_role_context(
        self,
        ticket: TrackedTicket,
        detail: dict,
        memory: TicketMemory | None,
        receipts: Sequence[EvidenceReceipt],
        update: UpdateScope | None,
        rebase: RebaseScope | None,
    ) -> None:
        from lib import role_context
        from lib.evidence.criteria import quoted_ticket
        from lib.feeder.template import parse_intake
        from lib.intent_snapshot import Decision, freeze
        from lib.proof import from_detail

        criteria = _ticket_criteria(ticket, full=True)
        decisions = tuple(
            Decision(
                f"{row['answer_id']}:{row['position']}", row["question"], row["choice"], row["answerer"], row["url"]
            )
            for row in detail.get("decisions", ())
        )
        if criteria.source == "none" and not (decisions or receipts or (memory and memory.entries)):
            return
        body = {"issue": ticket.issue_body, "pr": ticket.pr_body}.get(criteria.source) or ""
        if criteria.source == "brief" and ticket.brief_comment is not None:
            body = quoted_ticket(parse_comment(ticket.brief_comment.body).body)
        intake = parse_intake(body, ())
        trusted = {login.casefold() for login in self.approvals.logins}
        trusted.update(
            login.casefold()
            for logins in self.trusted_logins.values()
            for login, bots in logins.items()
            if ORCHESTRATOR in bots
        )
        intent = freeze(
            criteria, exclusions=intake.out_of_scope, decisions=decisions,
            authorities={d.author for d in decisions if d.author and d.author.casefold() in trusted},
        )
        facts = role_context.CanonicalFacts(intent, memory, tuple(receipts))
        action = detail["action"]
        factory = ticket.factory
        ticket_type = detail.get("ticket_type") or intake.ticket_type
        if action == "plan":
            gates = parse_gate_lines(body, ticket.repo)
            planner = role_context.PlannerConstraints(
                plan_mode=detail["plan_mode"], plan_round=detail.get("plan_round"), unmapped=detail.get("unmapped"),
                risk=ticket.risk, base_branch=factory.base_branch, ticket_type=ticket_type,
                touches=tuple(sorted(gates.touches)),
                dependencies=tuple(sorted(ref.label(ticket.repo) for ref in gates.blocked_by)),
                qa_journeys=tuple(j.id for j in intake.journeys), max_lines=factory.plan_max_lines,
                padding_factor=factory.plan_padding_factor, max_criteria=factory.plan_max_criteria,
                prior_plan=detail.get("plan_text"),
            )
            facts = replace(facts, planner=planner)
        elif action == "build":
            proof = from_detail(detail.get("proof")) or ()
            obligations = role_context.BuilderObligations(
                branch=ticket.git_branch_name, base_branch=factory.base_branch,
                proof=tuple(role_context.ProofObligation(p.id, p.kind, p.journeys) for p in proof),
                start_head=ticket.current_head, risk=ticket.risk, ticket_type=ticket_type,
                plan_url=detail.get("instruction") if detail.get("plan_text") and not detail.get("resume") else None,
                plan_text=detail.get("plan_text"), no_ci_base=detail.get("no_ci_base"),
                local_checks=tuple(detail.get("local_checks", ())),
                local_gate=factory.ci_local_gate if "local_gate" in detail else None, stack=ticket.stacked_on,
            )
            facts = replace(facts, obligations=obligations)
        elif action == "fix":
            delta = role_context.FixDelta(
                head=detail["head"] or "", round=detail["round"] or "", workflow_state=detail["workflow_state"],
                qa_failures=detail.get("qa_findings", {}).get("failed", ()), instruction=detail.get("instruction"),
            )
            facts = replace(facts, fix_delta=delta)
        else:
            target = role_context.ReviewTarget(
                head=detail["head"] or "", base_branch=factory.base_branch, round=detail["round"] or "",
                risk=ticket.risk, changed_lines=detail.get("changed_lines"), source=detail.get("source"),
                break_glass=detail.get("break_glass", False), local_gate_head=detail.get("local_gate_head"),
                update=update, rebase=rebase, stack=ticket.stacked_on,
            )
            facts = replace(facts, review_target=target)
        packet = role_context.build_role_context(action, facts, now=int(self.queue.now()))
        packet = self._select_knowledge(
            ticket, criteria.text, lambda **selection: role_context.inject_knowledge(packet, **selection)
        ) or packet
        detail["role_context"] = role_context.to_record(packet)
        from lib.brief.common import TicketClaim
        from lib.brief.inline import (
            brief_reference_definitions,
            claim_reference_definitions,
            divergent_brief_criteria,
        )

        claims = tuple(
            TicketClaim(id=req.ac, text=req.outcome, owner=req.owner, requirement_id=req.id)
            for req in intent.requirements
        )
        canonical_refs = claim_reference_definitions(body, claims)
        if canonical_refs or (ticket.brief_text and brief_reference_definitions(ticket.brief_text, claims)):
            detail["criteria_references"] = canonical_refs
        if action in ("fix", "review") and ticket.brief_text and "brief_text" not in detail:
            if divergent := divergent_brief_criteria(
                ticket.brief_text, claims, canonical_references=canonical_refs
            ):
                detail.update(brief_text=divergent, brief_url=ticket.brief_url)

    def _qa_knowledge(self, ticket: TrackedTicket) -> KnowledgeContext | None:
        from lib.role_context import select_knowledge

        text = _ticket_criteria(ticket, full=True).text
        return self._select_knowledge(ticket, text, lambda **selection: select_knowledge("qa", **selection))

    def _select_knowledge(self, ticket: TrackedTicket, text: str, select: Callable[..., T]) -> T | None:
        from lib.knowledge_claims import ClaimResolutionQuery

        if self.knowledge is None:
            return None
        try:
            sources = self.knowledge(ticket)
            if sources is None:
                return None
            query = ClaimResolutionQuery(requester_repo=ticket.repo, ticket_id=ticket.ticket_id)
            return select(
                **sources.selection(), query=query, text=text,
                now=datetime.fromtimestamp(self.queue.now(), timezone.utc),
            )
        except Exception as exc:
            self.record_poll_error(ticket.repo, ticket.ticket_id, f"knowledge:{type(exc).__name__}")
            return None

    def _local_gate_head(
        self, ticket: TrackedTicket, connection: sqlite3.Connection | None = None
    ) -> str | None:
        if connection is None:
            with self._connect() as connection:
                return self._local_gate_head(ticket, connection)
        rows = connection.execute(
            "SELECT detail FROM job_events WHERE repo = ? AND ticket_id = ? AND event = ? "
            "ORDER BY recorded_at DESC, id DESC",
            (ticket.repo.lower(), ticket.ticket_id, LOCAL_GATE_PASSED),
        )
        return next((head for row in rows if (head := passed_head(row["detail"])) is not None), None)

    def _pre_ready_unmet(self, ticket: TrackedTicket, head: str) -> bool:
        """Whether head is a build's or fix's push that its pre_ready check refused
        or has yet to see. A push by a person or by GitHub's update button gets no
        such check, so a head with no result ships unless a fix that may have pushed
        it is still open. A fix queued for its first attempt has pushed nothing.
        A check that could not run is no pass, but takes none away, and one left to
        CI is met only while CI is green at head."""
        if ticket.factory.pre_ready is None:
            return False
        readies = {
            item.id for item in ticket.comments
            if item.edited_at is None
            and (fields := _handoff_fields(item)).get("kind") == "ready"
            and _matching_head(fields.get("head", ""), head) is not None
        }
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            results = connection.execute(
                "SELECT event, detail FROM job_events WHERE repo = ? AND ticket_id = ? "
                "AND event IN (?, ?, ?, ?) ORDER BY recorded_at DESC, id DESC",
                (*key, PRE_READY_FAILED, PRE_READY_PASSED, PRE_READY_UNAVAILABLE, PRE_READY_DEFERRED),
            ).fetchall()
        unproven = False
        for row in results:
            ready = str(row["detail"]).removeprefix("handoff ").partition(":")[0]
            if row["event"] == PRE_READY_PASSED:
                if passed_head(row["detail"]) == head:
                    return False
            elif ready in readies:
                if row["event"] == PRE_READY_FAILED:
                    return True
                unproven = unproven or (
                    row["event"] != PRE_READY_DEFERRED
                    or self._deferred_pre_ready(ticket, ready, head) != "green"
                )
        if unproven:
            return True
        with self._connect() as connection:
            fixes = connection.execute(
                "SELECT head FROM jobs WHERE lower(repo) = ? AND ticket_id = ? AND action = 'fix' "
                "AND (state = 'running' OR (state = 'queued' AND attempt > 1) "
                "OR (state = 'failed' AND failure_handled = 0))",
                key,
            ).fetchall()
        return any(_matching_head(str(row["head"] or ""), head) is None for row in fixes)

    def _local_gate_missing(self, ticket: TrackedTicket, head: str) -> bool:
        """Whether ci.local_gate applies to this PR and has no pass at exactly head."""
        if not any(check.name == "local_gate" for check in planned(ticket.factory, ticket.pr_base)):
            return False
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT detail FROM job_events WHERE repo = ? AND ticket_id = ? AND event = ?",
                (ticket.repo.lower(), ticket.ticket_id, LOCAL_GATE_PASSED),
            ).fetchall()
        return all(passed_head(row["detail"]) != head for row in rows)

    def _local_gate_failure(self, ticket: TrackedTicket, head: str) -> str | None:
        """The reason of the newest gate result at head, when that result is a failure."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT event, detail FROM job_events WHERE repo = ? AND ticket_id = ? "
                "AND event IN (?, ?) ORDER BY id DESC",
                (ticket.repo.lower(), ticket.ticket_id, LOCAL_GATE_FAILED, LOCAL_GATE_UNAVAILABLE),
            ).fetchall()
        for row in rows:
            _handoff, _, result = str(row["detail"]).partition(": ")
            at, _, reason = result.partition(": ")
            if at == f"at {head}":
                return reason if row["event"] == LOCAL_GATE_FAILED else None
        return None

    def _gate_comment(self, ticket: TrackedTicket, comment_id: str, head: str) -> str:
        """The comment whose tries of the gate at head go on: the newest ready's when
        they began there, so one head never has two rows of tries."""
        ready = self._newest_handed_over(ticket)
        if ready is None:
            return comment_id
        begun = passed_detail(ready.id, head)
        with self._connect() as connection:
            found = connection.execute(
                f"""
                SELECT 1 FROM job_events WHERE repo = ? AND ticket_id = ?
                  AND event IN ({", ".join("?" * len(LOCAL_GATE_EVENTS))}) AND substr(detail, 1, ?) = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, *LOCAL_GATE_EVENTS, len(begun), begun),
            ).fetchone()
        return comment_id if found is None else ready.id

    def _wait_for_local_gate(
        self, ticket: TrackedTicket, comment_id: str, head: str, failure: str | None = None
    ) -> None:
        """Record the wait, whose clock runs while the head and reason stay. With
        failure, _watch_ci_stale shows it at once and no waiter runs the gate again."""
        if failure is None:
            comment_id = self._gate_comment(ticket, comment_id, head)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO ci_waits
                    (repo, ticket_id, comment_id, head, reason, checks, since, next_round)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT (repo, ticket_id) DO UPDATE SET
                    comment_id = excluded.comment_id, head = excluded.head,
                    reason = excluded.reason, checks = excluded.checks, next_round = NULL,
                    since = CASE WHEN ci_waits.head = excluded.head AND ci_waits.reason = excluded.reason
                                 THEN ci_waits.since ELSE excluded.since END
                """,
                (
                    ticket.repo.lower(), ticket.ticket_id, comment_id, head,
                    LOCAL_GATE_WAITING if failure is None else LOCAL_GATE_UNFIXED,
                    json.dumps([failure or "gate unavailable"]), self.queue.now(),
                ),
            )
        source = next((item for item in ticket.comments if item.id == comment_id), None)
        if failure is None and source is not None:
            self._tell_unavailable_check(ticket, source, LOCAL_GATE_WAITING)

    def _end_local_gate_wait(self, connection: sqlite3.Connection, key: tuple[str, str]) -> None:
        connection.execute(
            "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason IN (?, ?)",
            (*key, LOCAL_GATE_WAITING, LOCAL_GATE_UNFIXED),
        )

    def _may_fix_local_gate(
        self, ticket: TrackedTicket, comment_id: str, head: str, failure: str
    ) -> bool:
        """A held PR never becomes an automatic edit: its failure is shown
        instead. An unread hold waits."""
        if ticket.factory.hold_applies and self.holds.decision(ticket, head).unread is not None:
            return False
        if self.holds.in_play(ticket, head):
            self._wait_for_local_gate(ticket, comment_id, head, failure)
            return False
        return True

    def _ask_local_gate(self, ticket: TrackedTicket, comment_id: str, head: str) -> bool:
        """Have a waiter run the gate at head (Waiter._retry_waiting_gates), asking
        once per comment and head. The event sits on the job that posted the comment,
        else the ticket's newest finished one. False when no job can carry it."""
        key = (ticket.repo.lower(), ticket.ticket_id)
        comment_id = self._gate_comment(ticket, comment_id, head)
        prefix = f"handoff {comment_id}:"
        with self._connect() as connection:
            job = connection.execute(
                f"""
                SELECT id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND state NOT IN ('queued', 'running')
                  AND action IN ({", ".join("?" * len(HARNESS_ACTIONS))})
                ORDER BY handoff_comment_id IS ? DESC, created_at DESC, rowid DESC LIMIT 1
                """,
                (*key, *HARNESS_ACTIONS, comment_id),
            ).fetchone()
            if job is None:
                return False
            newest = connection.execute(
                f"""
                SELECT detail FROM job_events WHERE repo = ? AND ticket_id = ?
                  AND event IN ({", ".join("?" * len(LOCAL_GATE_EVENTS))}) AND substr(detail, 1, ?) = ?
                ORDER BY id DESC LIMIT 1
                """,
                (*key, *LOCAL_GATE_EVENTS, len(prefix), prefix),
            ).fetchone()
        if newest is None or not str(newest["detail"]).startswith(passed_detail(comment_id, head)):
            self.queue.record_head_check(
                job["id"], event=LOCAL_GATE_UNAVAILABLE, comment_id=comment_id, head=head,
                reason="no gate result at this head",
            )
        return True

    def _ask_deferred_pre_ready(
        self, ticket: TrackedTicket, comment_id: str, head: str, reason: str
    ) -> None:
        """Have a waiter run the review.pre_ready a ready left to CI
        (Waiter._retry_waiting_gates), asking once: the event it records, on the job
        that deferred the check, then replaces the deferral as the newest."""
        prefix = f"handoff {comment_id}:"
        events = (*PRE_READY_EVENTS, PRE_READY_DEFERRED)
        with self._connect() as connection:
            newest = connection.execute(
                f"""
                SELECT job_id, event, detail FROM job_events WHERE repo = ? AND ticket_id = ?
                  AND event IN ({", ".join("?" * len(events))}) AND substr(detail, 1, ?) = ?
                ORDER BY id DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id, *events, len(prefix), prefix),
            ).fetchone()
        if (
            newest is not None
            and newest["event"] == PRE_READY_DEFERRED
            and passed_head(newest["detail"]) == head
        ):
            self.queue.record_head_check(
                newest["job_id"], event=PRE_READY_UNAVAILABLE, comment_id=comment_id, head=head,
                reason=reason,
            )

    def _answers(self, ticket: TrackedTicket) -> list[dict[str, str | None]]:
        answers: list[dict[str, str | None]] = []
        for comment in ticket.comments:
            try:
                handoff = parse_comment(comment.body)
            except HandoffError:
                continue
            fields = handoff.as_dict()
            if (
                fields["kind"] != "answers"
                or fields.get("state") == "abandoned"
                or not self._trusted(ticket, comment, fields, "grok-bot", role="orchestrator")
            ):
                continue
            prose = None if comment.edited_at is not None else handoff.body.strip()
            answers.append({"id": comment.id, "url": comment.url, "prose": prose})
        return answers

    def _wake_comment_problem(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reason: str,
        outcome: str,
        *,
        skip_allowed: bool = True,
    ) -> None:
        bots = self._trusted_bots(comment)
        try:
            fields = parse_comment(comment.body).as_dict()
        except HandoffError:
            fields = {}
        recovery_go = (
            reason == "rejected"
            and fields.get("kind") == "go"
            and fields.get("role") == "approver"
            and fields.get("from") in ("approver", ORCHESTRATOR)
            and (
                ORCHESTRATOR in bots
                or self.approvals.may_approve(comment.author)
            )
        )
        if not bots and not recovery_go:
            return
        detail = {
            "project_bot": ticket.grok_bot,
            "outcome": outcome,
            "comment": _comment_link(comment),
        }
        note = (
            RETRY_REJECTION_NOTES.get(outcome)
            or REBASE_REJECTION_NOTES.get(outcome)
            or APPROVE_REJECTION_NOTES.get(outcome)
        )
        if outcome in _VERDICT_AUTHOR_REJECTIONS:
            sender = fields.get("from")
            note = (
                f"expected a verdict from {ticket.factory.reviewer_harness}-bot (reviewer of"
                f" record); this one is from={sender} by login {comment.author}"
            )
        if note is not None:
            detail["note"] = note
        if (
            fields.get("kind") in ORCHESTRATOR_COMMAND_KINDS
            and fields.get("from") == ORCHESTRATOR
            and self._trusted(ticket, comment, fields, ORCHESTRATOR, role="orchestrator")
        ):
            skip_allowed = False
            workflow_state = self._review_context(ticket)[0]
            if workflow_state is not None:
                detail["workflow_state"] = workflow_state
        self.wake_grok_once(
            ticket,
            reason=reason,
            source_comment_id=comment.id,
            detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
            head=ticket.current_head,
            skip_allowed=skip_allowed,
            rejected_go=comment if recovery_go else None,
        )

    def _project_wake_detail(
        self,
        ticket: TrackedTicket,
        detail: str,
        *,
        question: str | None = None,
    ) -> str:
        return json.dumps(
            {
                "project_bot": ticket.grok_bot,
                "detail": detail,
            }
            | ({} if question is None else {"question": question}),
            separators=(",", ":"),
            sort_keys=True,
        )

    def _wake_done(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        outcome: str,
        *,
        note: str | None = None,
    ) -> None:
        detail: dict[str, object] = {
            "project_bot": ticket.grok_bot,
            "follow_up_owner": ticket.grok_bot,
            "outcome": outcome,
            "pr_number": ticket.pr_number,
            "post_to": ticket.ticket_url,
        }
        if outcome == "handed-off" and (stacked := ticket.stacked_on) is not None:
            parent = f"Stacked on #{stacked.pr}. Merge #{stacked.pr} first."
            note = f"{parent} {note}" if note else parent
        if note is not None:
            detail["note"] = note
        self.followups.hold_done_wake(ticket, comment, detail)
        self.followups.park(ticket)

    def _resolve_venue_payload(
        self,
        ticket: TrackedTicket,
        *,
        action: str,
        connection: sqlite3.Connection | None,
        kind: str | None = None,
        is_rebase: bool = False,
        planner_harness: str | None = None,
        required_capabilities: Collection[str] = (),
    ) -> dict[str, object] | None:
        if action not in VENUE_ACTION_ROLE:
            return None
        harness = (
            ticket.factory.reviewer_harness
            if action == "review"
            else (
                planner_harness or ticket.factory.builder_harness
                if action == "plan"
                else ticket.factory.builder_harness
            )
        )
        pins_fn = getattr(self, "_pins", None)
        pins = pins_fn() if callable(pins_fn) else None
        head_fn = getattr(self, "_head", None)
        head = head_fn() if callable(head_fn) else None
        devices = getattr(self, "devices", None)
        now = self.queue.now()

        def _cap(conn: sqlite3.Connection) -> Callable[[], bool]:
            return lambda: local_has_capacity_on(
                conn,
                devices,
                ticket.repo,
                harness,
                now=now,
                head=head,
                pins=pins,
            )

        if connection is not None:
            return resolve_venue_payload(
                ticket,
                action=action,
                connection=connection,
                kind=kind,
                is_rebase=is_rebase,
                local_has_capacity=_cap(connection),
                required_capabilities=required_capabilities,
            )
        try:
            with self._connect() as conn:
                return resolve_venue_payload(
                    ticket,
                    action=action,
                    connection=conn,
                    kind=kind,
                    is_rebase=is_rebase,
                    local_has_capacity=_cap(conn),
                    required_capabilities=required_capabilities,
                )
        except sqlite3.Error:
            return None


_VERDICT_AUTHOR_REJECTIONS = frozenset(
    {"rejected-approve-author", "rejected-revise-author", "rejected-blocked-author"}
)


_GH_PULL_URL = re.compile(r"^(https://[^/]+)/([^/]+/[^/]+)/pull/[1-9][0-9]*(?:[/?#].*)?$")


def _undelivered_wake(row: sqlite3.Row) -> str:
    return f"{row['action']} wake {row['id']} undelivered"


def _source_issue_url(ticket: TrackedTicket) -> str | None:
    if ticket.source_issue and ticket.source_issue.startswith("#"):
        issue_number = ticket.source_issue.removeprefix("#")
        if issue_number.isdigit() and ticket.repo:
            match = _GH_PULL_URL.fullmatch(ticket.ticket_url or "")
            if match is not None and match.group(2).casefold() == ticket.repo.casefold():
                return f"{match.group(1)}/{match.group(2)}/issues/{issue_number}"
            if (
                ticket.ticket_url
                and f"/{ticket.repo.casefold()}/issues/{issue_number}" in ticket.ticket_url.casefold()
            ):
                return ticket.ticket_url
            return f"https://github.com/{ticket.repo}/issues/{issue_number}"
    return ticket.ticket_url


def _pr_url(ticket: TrackedTicket) -> str | None:
    if ticket.ticket_url and _GH_PULL_URL.fullmatch(ticket.ticket_url) is not None:
        return ticket.ticket_url
    if ticket.repo and ticket.pr_number:
        return f"https://github.com/{ticket.repo}/pull/{ticket.pr_number}"
    return ticket.ticket_url


def _ticket_criteria(ticket: TrackedTicket, *, full: bool = False) -> CriteriaEvidence:
    from lib.evidence.criteria import TEXT_LIMIT, criteria_evidence

    return criteria_evidence(
        issue_key=ticket.source_issue or ticket.ticket_id,
        issue_url=_source_issue_url(ticket),
        brief=ticket.brief_comment,
        issue_body=ticket.issue_body,
        pr_body=ticket.pr_body,
        ready_starts_review=ticket.ready_starts_review,
        pr_url=_pr_url(ticket),
        limit=sys.maxsize if full else TEXT_LIMIT,
        whole=True,
    )


def _skip_marker(reason: str, once_key: str) -> str:
    return f"<!-- orch-wake-skip {reason}:{once_key} -->"


def _skip_notice(reason: str, once_key: str, detail: str) -> str:
    parsed = json.loads(detail)
    facts = "".join(
        f"- {name}: {' '.join(str(parsed[name]).split())}\n"
        for name in ("outcome", "note", "detail", "link")
        if parsed.get(name)
    )
    return (
        f"Factory notice: `{reason}` needs no orchestrator decision, "
        "so the poller did not wake the orchestrator.\n\n"
        f"{facts}\n{_skip_marker(reason, once_key)}"
    )


def _verdict_sources(
    connection: sqlite3.Connection, ticket: TrackedTicket, comment: Comment
) -> list[Comment]:
    accepted = {
        row[0]
        for row in connection.execute(
            """
            SELECT comment_id FROM review_events WHERE lower(repo) = ? AND ticket_id = ?
            UNION SELECT comment_id FROM ship_intents WHERE lower(repo) = ? AND ticket_id = ?
            UNION SELECT approve_comment_id FROM ship_holds
                WHERE lower(repo) = ? AND ticket_id = ?
            UNION SELECT source_comment_id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
            """,
            (ticket.repo.lower(), ticket.ticket_id) * 4,
        )
    }
    return [item for item in ticket.comments if item.id == comment.id or item.id in accepted]


def _review_for_reviewer_of_record(ticket: TrackedTicket, request: JobRequest) -> JobRequest:
    detail = json.loads(request.detail or "{}")
    detail["reviewer_harness"] = ticket.factory.reviewer_harness
    if ticket.factory_md is not None:
        detail["routing"] = _routing_payload(ticket)
    return replace(
        request,
        recipient=ticket.factory.reviewer_harness,
        detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
    )


def _accepted_reviewers(connection: sqlite3.Connection, ticket: TrackedTicket) -> frozenset[str]:
    return frozenset(
        {f"{ticket.factory.reviewer_harness}-bot"}
        | {
            f"{row[0]}-bot"
            for row in connection.execute(
                """
                SELECT DISTINCT recipient FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
                  AND handoff_comment_id IS NOT NULL
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            )
        }
    )


def _review_bases(details: list[str]) -> dict[int, str]:
    bases: dict[int, str] = {}
    for text in details:
        detail = json.loads(text)
        rebase = detail.get("rebase")
        number = _detail_round_number(text)
        if not isinstance(rebase, dict) or number is None:
            continue
        bases[number - 1] = str(rebase["reviewed_base"])
        bases[number] = str(rebase["base"])
    return bases


def _verify_skills(factory: FactoryConfig) -> set[str]:
    return {name for name in (factory.verify, factory.qa and factory.qa.verify) if name}
