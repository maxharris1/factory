"""Merge queue and base updates: queue entry/exit, update jobs and their outcomes."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import cache
from typing import NamedTuple

from lib import draft_ci, job_detail, merge_queue_status, ownership, protected_base
from lib.approver_commands import parse_slash_go
from lib.attention import DEDUPE_DROPPED
from lib.dispatch.constants import (
    BASE_UNREAD_REASON,
    BASE_UNREAD_SECONDS,
    BASE_UPDATE_GRACE_SECONDS,
    CI_BEHIND_BASE_WORKFLOW,
    PRE_READY_WAITING,
    SETTLE_CLEARS,
    STALE_UPDATES_TO_STOP,
    TERMINAL_STATES,
    UPDATE_CI_WAIT_REASON,
    UPDATE_CI_WAIT_SECONDS,
    UPDATE_FAILURES_TO_STOP,
    UPDATE_READY_GRACE_SECONDS,
    _NOT_FINISHED,
)
from lib.dispatch.errors_text import safe_ship_error
from lib.dispatch.helpers import (
    _base_update_key,
    _comment_order,
    _handoff_fields,
    _is_nonblocking_evidence_verdict,
    _matching_head,
    _merge_only,
    _queue_state,
    _scope,
    _stack_wait,
    own_close_at_head,
    own_close_holds,
    trusted_bots,
)
from lib.dispatch.retry import _harness_job_active
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import (
    AlreadyDeferred,
    BaseMismatch,
    CIResult,
    Comment,
    DraftEvent,
    OwnerStop,
    Registration,
    RetryableStateError,
    RouteError,
    ShipError,
    TrackedTicket,
)
from lib.factory_md import DEFAULT_HOLD_APPROVER, DEFAULT_HOLD_LABEL, HoldConfig
from lib.feeder_gates import is_source_issue_closed_reason
from lib.handoff import HandoffError, parse_comment
from lib.hold import VISUAL_QA_REASON, HoldDecision, _approver_ok
from lib.job_state import (
    FAILED_UNSTARTED,
    JOB_EVENTS_TABLE,
    LINK_DROP,
    REQUEUED_LINK_DROP,
    Placement,
    has_job_events,
    lagging_end,
    never_started,
    read_placements,
)
from lib.pre_ready import planned
from lib.queue import (
    CHECK_DEFERRED_EVENTS, CHECK_FAILED_EVENTS, CHECK_PASSED_EVENTS, CHECK_UNAVAILABLE_EVENTS,
    LOCAL_GATE_FAILED, JobRequest, check_head, held_repos,
)
from lib.update_check import UpdateClass, UpdateScope


MERGES_BEFORE_OVERLAP_WAITS = 1

LATE_VERDICT_REASON = "late-verdict"
OWNER_STOP_REASON = "owner-stop"
# A comment's first line: "stop", "stop this|please|merging" or "do not merge"
# alone or before punctuation, or "do not merge this|it|yet|please|until ...".
# "Stop the retry loop" is not a stop.
_STOP_LINE = re.compile(
    r"/?(?:please )?(?:stop(?: (?:this|it|now|please|merging|merge|pr))*"
    r"|(?:do not|don['\u2019]?t) merge(?: (?:this|it|yet|please|until)\b.*)?)"
    r"(?:\s*[.,:;!\u2013\u2014-].*)?",
    re.IGNORECASE,
)

QueueRow = sqlite3.Row | dict[str, object]


class QueueWait(NamedTuple):
    code: str
    detail: str
    held: HoldDecision | None = None


def _ci_unstarted_for_conflict(result: CIResult | None, required: tuple[str, ...]) -> bool:
    if result is None or not result.reported:
        return True
    if draft_ci.draft_wait_cause(result, required) is not None:
        return True
    return (
        result.observation_complete
        and not (result.workflow_runs_error or result.unsettled or result.failed or result.pending)
        and bool(result.checks)
        and not result.gate_checks
        and not result.statuses
        and all(
            row.status == "completed" and row.run_status in (None, "completed")
            for row in result.checks
        )
    )


def _source_closed_and_wake_settled(
    connection: sqlite3.Connection, repo: str, ticket_id: str
) -> bool:
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'feeder_items'"
    ).fetchone():
        return False
    key = (repo.lower(), ticket_id)
    row = connection.execute(
        """
        SELECT waiting_reason FROM feeder_items
        WHERE repo = ? AND ticket_id = ? AND tracker = 'github' AND state = 'abandoned'
        """,
        key,
    ).fetchone()
    if row is None or not is_source_issue_closed_reason(row["waiting_reason"] or ""):
        return False
    return connection.execute(
        """
        SELECT 1 FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND recipient = 'grok'
          AND state = 'queued' AND source_comment_id LIKE 'feeder-closed-issue:%'
        """,
        key,
    ).fetchone() is None


class MergeQueueMixin:
    def _needs_conflict_base_update(
        self,
        ticket: TrackedTicket,
        head: str,
        result: CIResult | None,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        pending = result is None or result.status == "pending"
        return (
            pending
            and _ci_unstarted_for_conflict(result, ticket.factory.ci_required_checks)
            and ticket.no_ci_base is None
            and ticket.mergeable_state == "dirty"
            and _matching_head(head, ticket.current_head) is not None
            and not self._queue_owns_base_updates(
                ticket.repo, ticket.ticket_id, connection=connection
            )
        )

    def _existing_base_update(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        head: str,
    ) -> sqlite3.Row | None:
        key = _base_update_key(ticket, head)
        row = connection.execute(
            "SELECT id, dedupe_key, source_comment_id, state FROM jobs WHERE dedupe_key = ?",
            (key,),
        ).fetchone()
        if row is not None:
            return row
        return self._existing_conflict_repair(connection, ticket, head)

    def _existing_conflict_repair(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        head: str,
        *,
        done_only: bool = False,
    ) -> sqlite3.Row | None:
        state_clause = "state = 'done'" if done_only else "state != 'cancelled'"
        rows = connection.execute(
            f"""
            SELECT id, dedupe_key, action, head, source_comment_id, state, detail,
                   state IN ('queued', 'running')
                   OR (state = 'failed' AND failure_handled = 0) AS open
            FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ?
              AND action IN ('fix', 'update-from-main')
              AND {state_clause}
              AND head IS NOT NULL
            ORDER BY created_at DESC, rowid DESC
            """,
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchall()
        for candidate in rows:
            if _matching_head(str(candidate["head"]), head) is None:
                continue
            if candidate["action"] == "update-from-main":
                return candidate
            try:
                loaded = job_detail.load_row(connection, str(candidate["id"]), candidate["detail"])
            except (job_detail.JobDetailError, OSError, ValueError):
                loaded = candidate["detail"]
            if _merge_only(loaded):
                return candidate
        return None

    def _conflict_repair_open(self, ticket: TrackedTicket, head: str) -> bool:
        """A repair is replacing head, or failed and T6 has yet to settle it."""
        with self._connect() as connection:
            repair = self._existing_conflict_repair(connection, ticket, head)
        return repair is not None and bool(repair["open"])

    def _consecutive_base_updates(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
    ) -> int:
        rows = connection.execute(
            """
            SELECT id, action, head, state, detail, created_at FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ?
              AND recipient NOT IN ('grok', 'qa')
              AND state != 'cancelled'
            ORDER BY created_at DESC, rowid DESC
            """,
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchall()
        heads: set[str] = set()
        for row in rows:
            action = str(row["action"])
            if action not in ("plan", "build", "fix", "update-from-main"):
                continue
            is_repair = action == "update-from-main"
            if not is_repair and action == "fix":
                try:
                    loaded = job_detail.load_row(connection, str(row["id"]), row["detail"])
                except (job_detail.JobDetailError, OSError, ValueError):
                    loaded = row["detail"]
                is_repair = _merge_only(loaded)
            if not is_repair:
                break
            if row["state"] not in ("done", "failed"):
                continue
            if (
                self._other_merges_since(
                    ticket.repo,
                    ticket.ticket_id,
                    float(row["created_at"]),
                    connection=connection,
                )
                > 0
            ):
                break
            head = row["head"]
            if head is not None:
                heads.add(str(head).lower())
        return len(heads)

    def _queue_base_update(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        review_round: int,
        *,
        workflow_state: str = "fixing",
        wait_outcome: str = "ci-pending",
    ) -> str:
        """#255: GitHub runs no pull_request CI on a conflicting PR, so the
        ready or pending APPROVE at head would wait on CI forever. Once the
        grace has passed with no runnable CI on head, queue one merge-only
        job there; it charges no round."""
        dedupe_key = _base_update_key(ticket, head)
        key = (ticket.repo.lower(), ticket.ticket_id)
        grace_elapsed = self.queue.now() - comment.created_at >= BASE_UPDATE_GRACE_SECONDS
        with self._connect() as connection:
            existing = self._existing_base_update(connection, ticket, head)
            if existing is not None:
                if (
                    existing["dedupe_key"] == dedupe_key
                    and existing["source_comment_id"] == comment.id
                ):
                    return "ci-pending-base-update"
                if (
                    grace_elapsed
                    and existing["state"] not in ("queued", "running")
                    and not _harness_job_active(connection, key)
                ):
                    self.attention_outbox.pop((*key, DEDUPE_DROPPED), None)
                    self._flag_attention_once(
                        connection,
                        ticket.repo,
                        ticket.ticket_id,
                        DEDUPE_DROPPED,
                        f"fix for comment {comment.id} matched "
                        f"finished job {existing['id']} ({existing['state']}); nothing was queued",
                    )
                    connection.commit()
                return wait_outcome
            if _harness_job_active(connection, key):
                return wait_outcome
            if not grace_elapsed:
                return wait_outcome
            prior_repairs = self._consecutive_base_updates(connection, ticket)
        if prior_repairs >= UPDATE_FAILURES_TO_STOP:
            self._mark_stuck_and_wake(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                source_comment_id=comment.id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                reason="base-update-failed-2",
                detail=self._project_wake_detail(
                    ticket,
                    f"merge-only base update left the PR conflicting after "
                    f"{UPDATE_FAILURES_TO_STOP} consecutive repairs; latest head {head}",
                ),
            )
            return "stuck-base-update-failed-2"
        self._enqueue_base_update(
            ticket,
            comment,
            head,
            review_round,
            f"The PR conflicts with {ticket.factory.base_branch}, so GitHub "
            f"ran no CI on {head}: merge {ticket.factory.base_branch} in.",
            workflow_state=workflow_state,
        )
        return "ci-pending-base-update"

    def _enqueue_base_update(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        review_round: int,
        instruction: str,
        *,
        workflow_state: str = "fixing",
    ) -> None:
        self._enqueue_or_flag(
            ticket,
            comment,
            self._base_update_request(
                ticket,
                comment,
                head,
                review_round,
                instruction,
                workflow_state=workflow_state,
            ),
            dedupe_key=_base_update_key(ticket, head),
        )

    def _base_update_request(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        review_round: int,
        instruction: str,
        *,
        workflow_state: str = "fixing",
    ) -> JobRequest:
        return JobRequest(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            action="fix",
            recipient=ticket.factory.builder_harness,
            source_comment_id=comment.id,
            timeout_seconds=ticket.job_timeout_minutes * 60,
            generation=self._generation(ticket.repo, ticket.ticket_id),
            head=head,
            detail=self._job_detail(
                ticket,
                action="fix",
                head=head,
                round_number=review_round + 1,
                instruction=instruction,
                kind="merge-only",
                workflow_state=workflow_state,
            ),
        )

    def _settle_update(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reported_head: str,
    ) -> tuple[bool, str] | UpdateScope | None:
        """The builder's ready after an update-from-main job (#130).

        A trivial update keeps the approval: the ticket goes back to the
        queue at the new head and the ready is recorded as
        approval-carried:<old>-><new>. A PR that still conflicts counts as
        a failed update. None sends the ready on through T2 to review (a
        non-trivial update) or to a CI fix (red CI), with the fresh ticket
        in _polled. A non-trivial update shaped as a merge of base returns
        its UpdateScope instead, so the review covers only that (#260).
        """
        key = (ticket.repo.lower(), ticket.ticket_id)
        row = self._queue_row(ticket)
        approved = row["approved_head"]
        back_to = _queue_state(ticket.factory.ship)
        failed = {
            "repo": ticket.repo,
            "ticket_id": ticket.ticket_id,
            "source_comment_id": comment.id,
            "timeout_seconds": ticket.job_timeout_minutes * 60,
            "project_bot": ticket.grok_bot,
            "back_to": back_to,
            "job_id": self._update_job_before(ticket, comment),
        }

        def update_failed(why: str) -> str:
            if failed["job_id"] is None:
                if self.log is not None:
                    self.log(
                        f"update ready no started job produced: "
                        f"{ticket.repo}#{ticket.ticket_id}: {why}"
                    )
                return "update-unattributed"
            return self._update_failed(**failed, why=why, ticket=ticket)

        if row["update_from_head"] is not None and _matching_head(
            reported_head, str(row["update_from_head"])
        ):
            return True, update_failed("the ready names the old head")
        try:
            fresh = self._fresh_ticket(ticket)
        except BaseMismatch:
            return False, "base-mismatch"
        except Exception:
            return False, "pr-head-unavailable"
        fresh = fresh or ticket
        if fresh.merged:
            return True, "ready-on-merged-pr"
        if fresh.closed:
            return True, "ready-on-closed-pr"
        head = _matching_head(reported_head, fresh.current_head)
        if head is None:
            return True, "stale-ready-head"
        self._polled[key] = fresh
        if fresh.mergeable_state == "dirty":
            if failed["job_id"] is not None and self._merged_since_job(
                ticket, str(failed["job_id"])
            ):
                return True, self._conflicts_anew(ticket, back_to)
            return True, update_failed("the PR still conflicts")
        if fresh.mergeable is None:
            return False, "update-mergeable-pending"
        if _behind_base_workflow(fresh):
            return True, self._base_workflow_anew(ticket, back_to)
        # An update whose head checks did not pass never carries the approval.
        hold = self._head_check_hold(fresh, comment.id, head)
        if hold is not None:
            return (False, hold.waiting) if hold.waiting is not None else None
        deferred = self._deferred_pre_ready(fresh, comment.id, head)
        ci = fresh.ci.get(head)
        if ci is None or ci.status == "pending" or deferred in ("pending", "fallback"):
            return False, "ci-pending"
        if approved is None or not ci.clears:
            return None
        verdict = self._classify_update(fresh, str(approved), head)
        if deferred is not None and not verdict.clean:
            self._ask_deferred_pre_ready(
                fresh, comment.id, head, f"the update is no clean merge: {verdict.reason}"
            )
            return False, PRE_READY_WAITING
        if not verdict.trivial:
            if self.log is not None:
                self.log(
                    f"update re-review: {ticket.repo}#{ticket.ticket_id} at "
                    f"{head[:12]}: {verdict.reason}"
                )
            return verdict.scope
        self._carry_approval(
            fresh, str(approved), head, verdict.reason, from_state="updating", accepted_ready=True,
        )
        return True, f"approval-carried:{str(approved)[:12]}->{head[:12]}"

    def _watch_update_ci_wait(self, ticket: TrackedTicket, comment: Comment) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            state = connection.execute(
                "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?", key
            ).fetchone()
            if state is None or state["workflow_state"] != "updating":
                return
            latest = connection.execute(
                """
                SELECT state, handoff_comment_id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'update-from-main'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                key,
            ).fetchone()
            if (
                latest is None
                or latest["state"] not in ("done", "failed")
                or latest["handoff_comment_id"] != comment.id
            ):
                return
            wait = connection.execute(
                """
                SELECT head, since FROM ci_waits
                WHERE repo = ? AND ticket_id = ? AND comment_id = ? AND reason = 'ci-pending'
                """,
                (*key, comment.id),
            ).fetchone()
            if wait is None:
                return
            head = str(wait["head"])
            waited = self.queue.now() - float(wait["since"])
            if waited < UPDATE_CI_WAIT_SECONDS:
                return
            ci = ticket.ci.get(head)
            units = ", ".join(ci.pending) if ci is not None and ci.pending else "none reported"
            text = (
                f"update ready at {head} has waited {waited / 60:.0f} min on CI; "
                f"pending checks: {units}"
            )
            self._flag_attention_once(
                connection, ticket.repo, ticket.ticket_id, UPDATE_CI_WAIT_REASON, text
            )
        self.wake_grok_once(
            ticket,
            reason=UPDATE_CI_WAIT_REASON,
            source_comment_id=comment.id,
            detail=self._project_wake_detail(ticket, text),
            head=head,
            once_key=head,
        )

    def _carry_approval(
        self, ticket: TrackedTicket, approved: str, head: str, reason: str, *,
        from_state: str, accepted_ready: bool = False,
    ) -> None:
        back_to = _queue_state(ticket.factory.ship)
        self._write_state_label(ticket, back_to)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            carried = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                back_to,
                source="update-settled",
                at=self.queue.now(),
                also={
                    "approved_head": head,
                    "update_failures": 0,
                    "update_from_head": None,
                },
                guard="workflow_state = ?",
                guard_args=(from_state,),
            )
            if carried and accepted_ready:
                self._capture_upkeep(connection, ticket, head, merged=False)
            row = (
                connection.execute(
                    "SELECT approve_comment_id, approved_at, review_round FROM ticket_state"
                    " WHERE repo = ? AND ticket_id = ?",
                    (ticket.repo.lower(), ticket.ticket_id),
                ).fetchone()
                if carried
                else None
            )
            connection.commit()
        if carried and row is not None:
            self.qa.enqueue(
                ticket,
                self._queue_comment(ticket, row),
                head=head,
                review_round=int(row["review_round"] or 0) + 1,
                trigger="approve",
            )
        if self.log is not None:
            self.log(
                f"approval carried: {ticket.repo}#{ticket.ticket_id} "
                f"{approved[:12]} -> {head[:12]} ({reason})"
            )
        if ticket.factory.ship.startswith("after:"):
            try:
                self._review_actions(ticket).await_approver(
                    ticket, head, ticket.factory.ship.removeprefix("after:")
                )
            except Exception as exc:
                self.record_poll_error(
                    ticket.repo, ticket.ticket_id, f"carried-preview:{type(exc).__name__}"
                )

    def _merged_since_job(self, ticket: TrackedTicket, job_id: str) -> bool:
        with self._connect() as connection:
            job = connection.execute(
                "SELECT created_at FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        since = float(job["created_at"])
        return self._other_merges_since(ticket.repo, ticket.ticket_id, since) > 0

    def _other_merges_since(
        self,
        repo: str,
        ticket_id: str,
        since: float,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> int:
        query = """
            SELECT COUNT(DISTINCT ticket_id) FROM ticket_transitions
            WHERE repo = ? AND ticket_id != ? AND to_state = 'merged'
              AND at >= ?
        """
        params = (repo.lower(), ticket_id, since)
        if connection is not None:
            return int(connection.execute(query, params).fetchone()[0])
        with self._connect() as own_connection:
            return int(own_connection.execute(query, params).fetchone()[0])

    def _conflicts_anew(self, ticket: TrackedTicket, back_to: str) -> str:
        self._write_state_label(ticket, back_to)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                back_to,
                source="update-conflicts-anew",
                at=self.queue.now(),
                also={"update_failed_job": None},
                guard="workflow_state = 'updating'",
            )
            connection.commit()
        if self.log is not None:
            self.log(
                f"update conflicts anew: {ticket.repo}#{ticket.ticket_id}: "
                f"{ticket.factory.base_branch} moved after the update; one more update"
            )
        return "update-conflicts-anew"

    def _base_workflow_anew(self, ticket: TrackedTicket, back_to: str) -> str:
        self._write_state_label(ticket, back_to)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                back_to,
                source="update-base-workflow-anew",
                at=self.queue.now(),
                also={"update_failed_job": None},
                guard="workflow_state = 'updating'",
            )
            connection.commit()
        if self.log is not None:
            self.log(
                f"update behind a main workflow change: {ticket.repo}#{ticket.ticket_id}: "
                f"{ticket.factory.base_branch} changed a CI workflow after the update; "
                "one more update"
            )
        return "update-base-workflow-anew"

    def _classify_update(
        self, ticket: TrackedTicket, approved_head: str, head: str
    ) -> UpdateClass:
        if self.update_classifier is None:
            return UpdateClass(False, "no update check is configured")
        try:
            return self.update_classifier(
                ticket.repo,
                ticket.factory.base_branch,
                approved_head,
                head,
                ticket.factory.shared_paths,
            )
        except Exception as exc:
            return UpdateClass(False, f"check failed: {type(exc).__name__}")

    def _queue_row(self, ticket: TrackedTicket) -> dict[str, object]:
        """The ticket's merge-queue columns (#130), all None when unset."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT approved_head, approved_at, approve_comment_id,
                       update_failures, update_from_head
                FROM ticket_state WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if row is None:
            return dict.fromkeys(
                (
                    "approved_head",
                    "approved_at",
                    "approve_comment_id",
                    "update_failures",
                    "update_from_head",
                )
            )
        return dict(row)

    def _leave_merge_queue(self, ticket: TrackedTicket, reason: str) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._clear_approval(connection, ticket, reason)
            connection.commit()

    def _clear_approval(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, reason: str
    ) -> None:
        """Clear the ticket's approval so ship waits for a new APPROVE, and
        cancel a queued update-from-main job (#130), in the caller's transaction."""
        key = (ticket.repo.lower(), ticket.ticket_id)
        connection.execute(
            """
            UPDATE ticket_state
            SET approved_head = NULL, approved_at = NULL,
                approve_comment_id = NULL, update_failures = 0,
                update_from_head = NULL, queue_hold_head = NULL
            WHERE repo = ? AND ticket_id = ?
            """,
            key,
        )
        for job in connection.execute(
            """
            SELECT id FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
              AND action = 'update-from-main'
            """,
            key,
        ).fetchall():
            self.queue.cancel(str(job["id"]), reason, connection=connection)

    def _uncovered_queue_head(self, ticket: TrackedTicket, head: str) -> str | None:
        """The approved head, when head is a proven new patch that approval does not cover."""
        approved = self._queue_row(ticket)["approved_head"]
        if approved is None or not self._patch_changed(ticket, str(approved), head):
            return None
        return None if self._approval_carries(ticket, str(approved), head) else str(approved)

    def _leave_queue_uncovered(
        self, ticket: TrackedTicket, state: str, approved: str, completed: int
    ) -> bool:
        """Leave the queue for review or capped in one transaction with the
        approval cleared, so no later poll can merge on the old approval."""
        self._write_state_label(ticket, state)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            moved = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                state,
                source="uncovered-head",
                at=self.queue.now(),
                also={"review_round": completed},
                guard="approved_head = ? AND stuck = 0",
                guard_args=(approved,),
            )
            if moved:
                self._clear_approval(connection, ticket, "uncovered-head")
            connection.commit()
        return moved

    def _enter_merge_queue(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
    ) -> tuple[bool, str]:
        """#130: a covered APPROVE on a finish_line: merge project. The
        ticket waits in merge-queue, watched every poll, until the queue
        step merges it or its PR closes. The done wake comes with the merge."""
        self.ship.complete_intent(
            ticket, comment.id, "merge-queue", approval=(head, comment)
        )
        self._write_state_label(ticket, "merge-queue")
        if self.log is not None:
            self.log(
                f"merge-queue: {ticket.repo}#{ticket.ticket_id} approved at "
                f"{head[:12]}; the poller merges it"
            )
        return True, "merge-queue"

    def _advance_merge_queues(self) -> None:
        self._queue_waits.clear()
        for row in self._merge_queue_members():
            polled = self._polled.get((str(row["repo"]), str(row["ticket_id"])))
            if polled is not None and _failed_update_may_settle(row, polled):
                self._settle_failed_update_head(polled)
            if polled is not None and row["queue_hold_head"] is not None:
                try:
                    self._sync_queue_hold(polled, row, polled.current_head, None)
                except Exception as exc:
                    self._record_queue_error(row, exc)
        queues: dict[str, list[sqlite3.Row]] = {}
        for row in self._merge_queue_members():
            if str(row["repo"]) not in self._merged_repos:
                queues.setdefault(str(row["repo"]), []).append(row)
        for repo, (head, *behind) in queues.items():
            self._settle_behind_updates(behind)
            updating = any(row["workflow_state"] == "updating" for row in behind)
            try:
                head_wait = self._advance_merge_queue(head, update_out=updating)
            except Exception as exc:
                self._record_queue_error(head, exc)
                continue
            if head_wait:
                reads: dict[tuple[str, str], TrackedTicket | None] = {}
                merged_or_stopped = self._merge_first_ready(
                    head, behind, reads, head_held=head_wait == "held"
                )
                if not merged_or_stopped and not updating and not self._update_job_in_flight(repo):
                    stalled = self._head_stalled(head)
                    if stalled or head_wait in ("held", "checks"):
                        self._update_oldest_behind(
                            behind, reads, stale=stalled or head_wait == "held"
                        )
        self._recover_queue_gates()
        self._record_queue_ci_waits()

    def _record_queue_ci_waits(self) -> None:
        members = self._merge_queue_members()
        for row in members:
            key = (str(row["repo"]), str(row["ticket_id"]))
            polled = self._polled.get(key)
            if polled is None:
                continue
            head = polled.current_head
            try:
                with self._connect() as connection:
                    if head is None or not _behind_base_workflow(polled):
                        connection.execute(
                            "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason = ?",
                            (*key, CI_BEHIND_BASE_WORKFLOW),
                        )
                        continue
                    connection.execute(
                        """
                        INSERT INTO ci_waits
                            (repo, ticket_id, comment_id, head, reason, checks, since, next_round)
                        VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                        ON CONFLICT (repo, ticket_id) DO UPDATE SET
                            comment_id = excluded.comment_id,
                            head = excluded.head,
                            checks = excluded.checks,
                            since = CASE WHEN ci_waits.head = excluded.head
                                         THEN ci_waits.since ELSE excluded.since END
                        WHERE ci_waits.reason = excluded.reason
                        """,
                        (
                            *key,
                            str(row["approve_comment_id"] or ""),
                            head,
                            CI_BEHIND_BASE_WORKFLOW,
                            json.dumps(list(polled.ci[head].pending)),
                            self.queue.now(),
                        ),
                    )
            except Exception as exc:
                self._record_queue_error(row, exc)
        with self._connect() as connection:
            connection.execute(
                f"""
                DELETE FROM ci_waits WHERE reason = ? AND NOT EXISTS (
                    SELECT 1 FROM ticket_state
                    WHERE ticket_state.repo = ci_waits.repo
                        AND ticket_state.ticket_id = ci_waits.ticket_id AND {merge_queue_status.MEMBER}
                )
                """,
                (CI_BEHIND_BASE_WORKFLOW,),
            )
            merge_queue_status.record(
                connection, members, self._polled | self._fresh_reads, self._queue_waits, self.queue.now(),
                external=self._external_base_waits,
            )
            self._flag_unread_bases(connection)
            connection.execute(
                "DELETE FROM needs_attention WHERE reason = ? AND NOT EXISTS ("
                "SELECT 1 FROM merge_queue_observations o WHERE o.repo = needs_attention.repo "
                "AND o.ticket_id = needs_attention.ticket_id AND o.reason = needs_attention.reason)",
                (protected_base.WAIT,),
            )
            blocked = connection.execute(
                "SELECT repo, ticket_id, head, approval FROM merge_queue_observations "
                "WHERE reason = ? AND since <= ?", (protected_base.WAIT, self.queue.now() - protected_base.GRACE),
            ).fetchall()
        for row in blocked:
            key = row["repo"], row["ticket_id"]
            ticket = self._polled.get(key)
            if ticket is None or ticket.current_head != row["head"]:
                continue
            detail = (
                f"Merge held: {ticket.repo}#{ticket.ticket_id} at {row['head'][:12]}. "
                f"Owner: repository operator. Check {ticket.factory.base_branch} update restrictions, "
                "current push CI and required candidate checks. Escalate repair exceptions to the owner."
            )
            with self._connect() as connection:
                self._flag_attention_once(connection, *key, protected_base.WAIT, detail)
            self.wake_grok_once(
                ticket, reason="ci-stale", source_comment_id=row["approval"], detail=detail,
                head=row["head"], once_key=f"base-ci:{row['head']}", skip_allowed=False,
            )


    def _flag_unread_bases(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            DELETE FROM needs_attention WHERE reason = ? AND NOT EXISTS (
                SELECT 1 FROM merge_queue_observations AS obs
                WHERE obs.repo = needs_attention.repo AND obs.ticket_id = needs_attention.ticket_id
                  AND obs.reason = needs_attention.reason
            )
            """,
            (BASE_UNREAD_REASON,),
        )
        for row in connection.execute(
            "SELECT repo, ticket_id, head FROM merge_queue_observations WHERE reason = ? AND since <= ?",
            (BASE_UNREAD_REASON, self.queue.now() - BASE_UNREAD_SECONDS),
        ).fetchall():
            self._flag_attention_once(
                connection, str(row["repo"]), str(row["ticket_id"]), BASE_UNREAD_REASON,
                f"{str(row['head'])[:12]} is ready to merge but could not be compared with its base "
                f"branch for {BASE_UNREAD_SECONDS / 60:.0f} min; see the poll errors",
            )

    def _record_queue_error(self, row: sqlite3.Row, exc: Exception) -> None:
        self._queue_waits[(row["repo"], row["ticket_id"])] = "error"
        if isinstance(exc, AlreadyDeferred):
            return
        self.record_poll_error(
            str(row["repo"]), str(row["ticket_id"]), f"merge-queue:{type(exc).__name__}"
        )

    def _advance_merge_queue(self, row: sqlite3.Row, *, update_out: bool) -> str | None:
        key = (str(row["repo"]), str(row["ticket_id"]))
        polled = self._polled.get(key)
        if polled is None:
            self._queue_waits[key] = "unread"
            return None
        try:
            ticket = self._fresh_ticket(polled)
        except BaseMismatch:
            self._queue_waits[key] = "base-mismatch"
            return None
        if ticket is None:
            self._queue_waits[key] = "unread"
            return None
        self._polled[(ticket.repo.lower(), ticket.ticket_id)] = ticket
        if ticket.merged:
            self.record_terminal(ticket.repo, ticket.ticket_id, "merged", ticket)
            return None
        if ticket.closed:
            return None
        if row["workflow_state"] == "updating":
            self._check_updating_member(ticket, row)
            return "update-or-ci"
        if ticket.factory.finish_line != "merge":
            self._queue_waits[key] = "disabled"
            if row["queue_hold_head"] is not None:
                self._clear_queue_hold(ticket)
            return None
        head = ticket.current_head
        wait = self._queue_head_wait(ticket, row, head) or self._stale_base_wait(ticket, head)
        if wait is not None:
            if wait.code == "update" and not update_out and self._maybe_queue_base_update(ticket, row):
                return "update-or-ci"
            self._queue_waits[key] = wait.code
            self._sync_queue_hold(ticket, row, head, wait.held)
            self._log_queue_wait(ticket, head, wait.detail)
            if wait.code == "held":
                return "held"
            if wait.code == "ci-failed" and head:
                self._recover_queue_ci(ticket, row, head)
            if wait.code in (
                "ci", "ci-unread", "ci-stuck", "local-gate", "local-gate-failed", "head-check", "qa",
                "evidence", BASE_UNREAD_REASON,
            ):
                return "checks"
            if wait.code == "approval":
                return "approval"
            return "update-or-ci" if wait.code == "update" or _waits_on_update_or_ci(ticket) else None
        if row["queue_hold_head"] is not None:
            self._clear_queue_hold(ticket)
        self._merge_queue_head(ticket, row, head)
        return None

    def _recover_queue_ci(self, ticket: TrackedTicket, row: sqlite3.Row, head: str) -> None:
        """A failure after green has no unhandled ready or verdict to drive CI recovery."""
        if (
            row["workflow_state"] != "merge-queue" or row["approved_head"] != head
            or row["update_from_head"] is not None or not ticket.ci[head].observation_complete
            or (self.ci_rerun is None and not ticket.factory.start_before_ci)
        ):
            return
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            if _harness_job_active(connection, key):
                return
        source = self._queue_comment(ticket, row)
        settled = self._settled_red(ticket, source, head, ticket.ci[head])
        if isinstance(settled, str):
            self._queue_waits[key] = settled
            return
        # Use the same repair policy as an APPROVE arriving on red CI. Never
        # turn a held PR or a partial check rollup into an automatic edit.
        if ticket.factory.start_before_ci and not settled.pending and not self.holds.in_play(ticket, head):
            self._fix_queue_ci(ticket, row, source, head, settled)

    def _update_orphaned(self, ticket: TrackedTicket, row: sqlite3.Row, head: str) -> bool:
        """#660: no ready will settle a head its gone update job pushed.
        Pending CI waits, as TU's ready would."""
        if ticket.factory.finish_line != "merge":
            return False
        from_head = row["update_from_head"]
        if from_head is None:
            return False
        if _matching_head(head, str(from_head)) is not None or ticket.mergeable is not True:
            return False
        ci = ticket.ci.get(head)
        if ci is None or ci.status == "pending":
            return False
        with self._connect() as connection:
            if _harness_job_active(connection, (ticket.repo.lower(), ticket.ticket_id)):
                return False
        return not ci.clears or not self._approval_carries(ticket, str(row["approved_head"]), head)

    def _settle_failed_update_head(self, polled: TrackedTicket) -> None:
        row = next(
            (
                row
                for row in self._merge_queue_members(polled.repo)
                if row["ticket_id"] == polled.ticket_id
            ),
            None,
        )
        if row is None:
            return
        try:
            ticket = self._fresh_ticket(polled)
            if ticket is None or ticket.merged or ticket.closed:
                return
            head = ticket.current_head
            if head is not None and self._update_orphaned(ticket, row, head):
                self._settle_orphaned_update(ticket, row, head)
        except BaseMismatch:
            return
        except Exception as exc:
            self._record_queue_error(row, exc)

    def _unmet_gate_instruction(
        self, fresh: TrackedTicket, row: sqlite3.Row, head: str, classify: Callable[[], UpdateClass]
    ) -> str | None:
        from lib.pre_ready_ci import deferred_ci_state

        job_id = row["update_failed_job"]
        if job_id is None:
            return None
        results = (
            *CHECK_FAILED_EVENTS, *CHECK_PASSED_EVENTS, *CHECK_UNAVAILABLE_EVENTS, *CHECK_DEFERRED_EVENTS
        )
        events: list[sqlite3.Row] = []
        with self._connect() as connection:
            if has_job_events(connection):
                events = connection.execute(
                    f"""
                    SELECT event, detail FROM {JOB_EVENTS_TABLE}
                    WHERE job_id = ? AND event IN ({", ".join("?" * len(results))}) ORDER BY id
                    """,
                    (job_id, *results),
                ).fetchall()
        failed = [(event, str(detail)) for event, detail in events if event in CHECK_FAILED_EVENTS]
        if failed:
            event, detail = failed[-1]
            name = "local_gate" if event == LOCAL_GATE_FAILED else "pre_ready"
            return f"The update job pushed {head} but its {name} check failed: {detail}"
        at_head = [event for event, detail in events if check_head(detail) == head]
        for check in planned(fresh.factory, fresh.pr_base):
            if check.passed_event in at_head:
                continue
            tries = [event for event in at_head if event in (check.deferred_event, check.unavailable_event)]
            if (
                tries
                and tries[-1] == check.deferred_event
                and check.ci_base
                and deferred_ci_state(fresh.ci.get(head), check.required_ci) == "green"
                and classify().clean
            ):
                continue
            return f"The update job pushed {head} but its {check.name} check never passed at that head"
        return None

    def _recover_orphaned_deferral(self, ticket: TrackedTicket, row: sqlite3.Row, head: str) -> None:
        """CI proved an orphaned update's deferred check when its approval carried and
        cannot any more: no ready will run it, so a fix does. A held PR waits."""
        if self._orphaned_deferral(ticket, head) != "fallback" or self.holds.in_play(ticket, head):
            return
        with self._connect() as connection:
            if _harness_job_active(connection, (ticket.repo.lower(), ticket.ticket_id)):
                return
        unmet = self._unmet_gate_instruction(
            ticket, row, head, lambda: self._classify_update(ticket, str(row["approved_head"]), head)
        )
        if unmet is not None:
            self._queue_gate_fix(ticket, row, self._queue_comment(ticket, row), head, unmet)

    def _recover_queue_gates(self) -> None:
        """No ready will run ci.local_gate on a head that moved without one (a
        branch update made on GitHub): a waiter runs it, and only a failure is fixed."""
        for row in self._merge_queue_members():
            key = (str(row["repo"]), str(row["ticket_id"]))
            ticket = self._fresh_reads.get(key) or self._polled.get(key)
            source_id = str(row["approve_comment_id"] or "")
            try:
                if ticket is None or (head := ticket.current_head) is None:
                    continue
                if self._queue_waits.get(key) == "head-check":
                    self._recover_orphaned_deferral(ticket, row, head)
                if self._queue_waits.get(key) not in ("local-gate", "local-gate-failed"):
                    # Another wait may come and go: the gate's clock runs on at this head.
                    with self._connect() as connection:
                        wait = connection.execute(
                            "SELECT head FROM ci_waits WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                            (*key, source_id),
                        ).fetchone()
                        if wait is not None and (
                            wait["head"] != head or not self._local_gate_missing(ticket, head)
                        ):
                            self._end_local_gate_wait(connection, key)
                    continue
                with self._connect() as connection:
                    if _harness_job_active(connection, key):
                        continue
                failure = self._local_gate_failure(ticket, head)
                if failure is None:
                    self._ask_local_gate(ticket, source_id, head)
                    self._wait_for_local_gate(ticket, source_id, head)
                elif row["workflow_state"] == "waiting-external":
                    self._wait_for_local_gate(ticket, source_id, head, failure)
                elif row["workflow_state"] == "merge-queue" and self._may_fix_local_gate(
                    ticket, source_id, head, failure
                ):
                    self._queue_gate_fix(
                        ticket, row, self._queue_comment(ticket, row), head,
                        f"factory.md ci.local_gate failed at {head}: {failure}",
                        dedupe_key=self._ci_fix_dedupe_key(ticket, head, int(row["generation"])),
                    )
                    with self._connect() as connection:
                        self._end_local_gate_wait(connection, key)
            except Exception as exc:
                self._record_queue_error(row, exc)

    def _queue_gate_fix(
        self, ticket: TrackedTicket, row: sqlite3.Row, source: Comment, head: str, unmet: str,
        *, dedupe_key: str | None = None,
    ) -> None:
        generation = int(row["generation"])
        scope = _scope(ticket.repo, ticket.ticket_id)
        self._enqueue_or_flag(
            ticket,
            source,
            JobRequest(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                action="fix",
                recipient=ticket.factory.builder_harness,
                source_comment_id=source.id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                generation=generation,
                head=head,
                detail=self._job_detail(
                    ticket,
                    action="fix",
                    head=head,
                    round_number=int(row["review_round"]) + 1,
                    instruction=unmet,
                ),
            ),
            dedupe_key=dedupe_key or f"t-update-gate:{scope}:{head}:g{generation}",
        )
        self._leave_merge_queue(ticket, "update-gate-unmet")
        self._set_workflow_state(ticket, "fixing")
        if self.log is not None:
            self.log(
                f"head checks unmet: {ticket.repo}#{ticket.ticket_id} at {head[:12]}: fix queued"
            )

    def _settle_orphaned_update(self, ticket: TrackedTicket, row: sqlite3.Row, head: str) -> bool:
        """True once the ticket left the queue, so another may merge ahead of it (#660)."""
        approved = str(row["approved_head"])
        source = self._queue_comment(ticket, row)
        generation = int(row["generation"])
        ci = ticket.ci[head]
        if ci.clears:
            classify = cache(lambda: self._classify_update(ticket, approved, head))
            unmet = self._unmet_gate_instruction(ticket, row, head, classify)
            if unmet is not None:
                self._queue_gate_fix(ticket, row, source, head, unmet)
                return True
            verdict = classify()
            if verdict.trivial:
                self._carry_approval(
                    ticket, approved, head, verdict.reason, from_state=str(row["workflow_state"])
                )
                return False
            try:
                queued, _answered = self._queue_review(
                    ticket, source, head=head, generation=generation, update=verdict.scope
                )
            except RouteError as error:
                self._reject_route(ticket, error)
                return True
            if not queued:
                return False
            self._leave_merge_queue(ticket, "update-rereview")
            self._set_workflow_state(ticket, "review")
            if self.log is not None:
                self.log(
                    f"update re-review: {ticket.repo}#{ticket.ticket_id} at "
                    f"{head[:12]}, its update job gone: {verdict.reason}"
                )
            return True
        settled = self._settled_red(ticket, source, head, ci)
        if isinstance(settled, str):
            return False
        return self._fix_queue_ci(ticket, row, source, head, settled)

    def _fix_queue_ci(
        self, ticket: TrackedTicket, row: sqlite3.Row, source: Comment, head: str, settled: CIResult
    ) -> bool:
        generation = int(row["generation"])
        _status, count = self._record_ci_result(ticket, head, settled.status)
        if self._mark_stuck_on_third_red(ticket, source, head, count):
            return True
        self._queue_ci_fix(
            ticket,
            source,
            head,
            settled,
            int(row["review_round"]),
            generation,
            dedupe_key=self._ci_fix_dedupe_key(ticket, head, generation),
        )
        self._leave_merge_queue(ticket, "update-ci-red")
        self._set_workflow_state(ticket, "fixing")
        if self.log is not None:
            self.log(
                f"merge-queue: {ticket.repo}#{ticket.ticket_id} at {head[:12]}: CI fix queued"
            )
        return True

    def _merge_first_ready(
        self,
        head: sqlite3.Row,
        rows: list[sqlite3.Row],
        reads: dict[tuple[str, str], TrackedTicket | None],
        *,
        head_held: bool = False,
    ) -> bool:
        waiting = self._polled.get((str(head["repo"]), str(head["ticket_id"])))
        merged_since_approval = self._other_merges_since(
            str(head["repo"]), str(head["ticket_id"]), float(head["approved_at"])
        )
        if (
            not head_held
            and self._updates_since_approval(head) > MERGES_BEFORE_OVERLAP_WAITS
            and not self._head_stalled(head)
        ):
            # Each merge past it moves the base and costs it another update.
            return False
        for row in rows:
            if row["workflow_state"] != "merge-queue":
                continue
            key = (str(row["repo"]), str(row["ticket_id"]))
            polled = self._polled.get(key)
            if polled is None or polled.current_head is None:
                continue
            ci = polled.ci.get(polled.current_head)
            if ci is None or not ci.clears:
                continue
            overlap_waits = (
                not head_held
                and merged_since_approval >= MERGES_BEFORE_OVERLAP_WAITS
                and (waiting is None or _stack_wait(waiting, waiting.current_head) is None)
            )
            if overlap_waits and self._waits_behind(head, waiting, polled):
                continue
            try:
                ticket = reads[key] = self._fresh_ticket(polled)
                if ticket is None:
                    self._queue_waits[key] = "unread"
                    continue
                if ticket.merged or ticket.closed:
                    continue
                if overlap_waits and self._waits_behind(head, waiting, ticket):
                    continue
                if ticket.factory.finish_line != "merge":
                    return True
                current = ticket.current_head
                if current is None:
                    continue
                wait = self._queue_head_wait(ticket, row, current) or self._stale_base_wait(
                    ticket, current
                )
                if wait is not None:
                    self._queue_waits[key] = wait.code
                    self._sync_queue_hold(ticket, row, current, wait.held)
                    continue
                if row["queue_hold_head"] is not None:
                    self._clear_queue_hold(ticket)
                if self.log is not None:
                    why = "its hold" if head_held else "its update or checks"
                    self.log(
                        f"merge-queue: {ticket.repo}#{ticket.ticket_id} merges ahead of "
                        f"#{head['ticket_id']}, which waits on {why}"
                    )
                self._merge_queue_head(ticket, row, current)
            except BaseMismatch:
                self._queue_waits[key] = "base-mismatch"
                reads[key] = None
                continue
            except Exception as exc:
                self._record_queue_error(row, exc)
            return True
        return False

    def _check_updating_member(self, ticket: TrackedTicket, row: sqlite3.Row) -> None:
        # An update job is out: its ready (T2) or failure (T6) moves on,
        # and so does a done job whose ready never came.
        unanswered = self._update_unanswered(ticket)
        if unanswered is not None:
            job_id, why = unanswered
            counted = self._update_failed(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                source_comment_id=self._queue_comment(ticket, row).id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                project_bot=ticket.grok_bot,
                back_to=_queue_state(ticket.factory.ship),
                job_id=job_id,
                why=why,
                ticket=ticket,
            )
            if counted == "update-failed-1":
                self._settle_failed_update_head(ticket)

    def _base_update_wait(
        self, ticket: TrackedTicket, row: sqlite3.Row, head: str
    ) -> QueueWait | None:
        stack_wait = _stack_wait(ticket, head)
        if stack_wait is not None:
            return QueueWait("stack", stack_wait)
        if (
            ticket.mergeable_state not in ("dirty", "behind")
            and not _behind_base_workflow(ticket)
            and not self._stale_base(ticket)
        ):
            return None
        # A conflicting builder ready can get no CI until we merge the
        # base (#255). Only the ready already validated by T2 for this
        # exact head can request that repair. It never grants approval.
        if row["update_from_head"] is None and not self._approval_carries(ticket, str(row["approved_head"]), head):
            pending = self._silent_ci_waits.get((ticket.repo.lower(), ticket.ticket_id))
            if (
                ticket.mergeable_state != "dirty" or pending is None or pending[0] != head
                or pending[1] not in ticket.comments or pending[1].edited_at is not None
                or parse_comment(pending[1].body).as_dict()["kind"] != "ready"
            ):
                return QueueWait("approval", "new head needs review before base update")
        return QueueWait("update", "base update out")

    def _maybe_queue_base_update(self, ticket: TrackedTicket, row: sqlite3.Row) -> bool:
        if self._update_job_in_flight(ticket.repo) or self._base_update_out(ticket):
            return False
        if ticket.mergeable_state in ("dirty", "behind"):
            self._queue_update(ticket, row)
            return True
        if _behind_base_workflow(ticket):
            base = ticket.factory.base_branch
            self._queue_update(
                ticket,
                row,
                f"{base} changed a CI workflow after the checks on this head started, "
                f"and a rerun keeps the old workflow: merge {base} in so CI runs the new one.",
            )
            return True
        if self._stale_base(ticket):
            base = ticket.factory.base_branch
            if self._stop_on_moving_base(ticket, row, base):
                return True
            self._queue_update(
                ticket,
                row,
                f"{base} moved after the checks on this head: merge {base} in so CI runs on "
                "what will land.",
                because="is behind ",
            )
            return True
        return False

    def _stale_base(self, ticket: TrackedTicket) -> bool:
        head = self._stale_heads.get((ticket.repo.lower(), ticket.ticket_id))
        return head is not None and head == ticket.current_head

    def _protected_base_wait(self, ticket: TrackedTicket, base: str, head: str) -> QueueWait | None:
        if base in (ticket.factory.ci_branches or ()):
            try:
                check = self._review_actions(ticket).protected_base_wait
                detail = check(ticket, base=base, head=head)
            except Exception as exc:
                detail = f"base CI unreadable ({type(exc).__name__})"
            if detail is not None:
                return QueueWait(protected_base.WAIT, f"{base}: {detail}")
        return None

    def _stale_base_wait(self, ticket: TrackedTicket, head: str) -> QueueWait | None:
        """The last check before a merge: head must hold the base branch's tip, or
        its green CI ran on a base that is gone. GitHub reports "behind" only where
        a rule requires up-to-date branches. A push between this read and the merge
        is not seen; that gap is accepted."""
        key = (ticket.repo.lower(), ticket.ticket_id)
        base = ticket.pr_base or ticket.factory.base_branch
        if wait := self._protected_base_wait(ticket, base, head):
            return wait
        if self._stale_heads.get(key) != head:
            try:
                moved = self._review_actions(ticket).base_moved(ticket, base=base, head=head)
            except Exception as exc:
                self.record_poll_error(
                    ticket.repo, ticket.ticket_id, f"merge-queue-base:{type(exc).__name__}"
                )
                return QueueWait(BASE_UNREAD_REASON, f"{base} could not be compared: {type(exc).__name__}")
            if not moved:
                return None
            self._stale_heads[key] = head
        return QueueWait("update", f"{base} moved after the checks on this head")

    def _updates_since_approval(self, row: sqlite3.Row) -> int:
        with self._connect() as connection:
            return int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND action = 'update-from-main'
                      AND state != 'cancelled' AND created_at >= ?
                    """,
                    (row["repo"], row["ticket_id"], row["approved_at"]),
                ).fetchone()[0]
            )

    def _stop_on_moving_base(self, ticket: TrackedTicket, row: sqlite3.Row, base: str) -> bool:
        with self._connect() as connection:
            # Not since the approval: an update can need a review and so a new one.
            updates = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND action = 'update-from-main'
                      AND state != 'cancelled' AND created_at > (
                          SELECT COALESCE(MAX(recorded_at), 0) FROM ticket_retries
                          WHERE repo = ? AND ticket_id = ? AND outcome NOT LIKE 'rejected-%'
                      )
                    """,
                    (row["repo"], row["ticket_id"]) * 2,
                ).fetchone()[0]
            )
        if updates < STALE_UPDATES_TO_STOP:
            return False
        self._stale_heads.pop((ticket.repo.lower(), ticket.ticket_id), None)
        self._mark_stuck_and_wake(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            source_comment_id=self._queue_comment(ticket, row).id,
            timeout_seconds=ticket.job_timeout_minutes * 60,
            reason="update-failed-2",
            detail=self._project_wake_detail(
                ticket,
                f"{base} moved during {updates} updates of this PR; retry once it is quieter",
            ),
        )
        return True

    def _head_stalled(self, row: sqlite3.Row) -> bool:
        """The queue head has sat in its state too long to keep others from updating."""
        with self._connect() as connection:
            at = connection.execute(
                "SELECT MAX(at) FROM ticket_transitions WHERE repo = ? AND ticket_id = ?",
                (row["repo"], row["ticket_id"]),
            ).fetchone()[0]
        return (
            at is not None
            and self.queue.now() - float(at) >= UPDATE_CI_WAIT_SECONDS
            and not self._update_job_in_flight(str(row["repo"]))
        )

    def _settle_behind_updates(self, rows: list[sqlite3.Row]) -> None:
        for row in rows:
            if row["workflow_state"] != "updating":
                continue
            key = (str(row["repo"]), str(row["ticket_id"]))
            polled = self._polled.get(key)
            if polled is None:
                continue
            try:
                ticket = self._fresh_ticket(polled)
                if ticket is None:
                    self._queue_waits[key] = "unread"
                    continue
                if ticket.closed:
                    continue
                self._polled[key] = ticket
                if ticket.merged:
                    self.record_terminal(ticket.repo, ticket.ticket_id, "merged", ticket)
                    continue
                self._check_updating_member(ticket, row)
            except BaseMismatch:
                self._queue_waits[key] = "base-mismatch"
                continue
            except Exception as exc:
                self._record_queue_error(row, exc)

    def _update_oldest_behind(
        self,
        rows: list[sqlite3.Row],
        reads: dict[tuple[str, str], TrackedTicket | None],
        *,
        stale: bool,
    ) -> None:
        """stale: also update a PR only behind on commits. Not while the queue head
        still moves: its merge would make that update stale again."""
        for row in rows:
            if row["workflow_state"] not in ("merge-queue", "waiting-external"):
                continue
            key = (str(row["repo"]), str(row["ticket_id"]))
            try:
                if key in reads:
                    ticket = reads[key]
                else:
                    polled = self._polled.get(key)
                    if polled is None or (
                        polled.mergeable_state not in ("dirty", "behind", None, "unknown")
                        and not _behind_base_workflow(polled)
                        and not (stale and self._stale_base(polled))
                    ):
                        continue
                    ticket = self._fresh_ticket(polled)
                    if ticket is None:
                        self._queue_waits[key] = "unread"
                if ticket is None or ticket.closed or ticket.current_head is None:
                    continue
                self._polled[key] = ticket
                if ticket.merged:
                    self.record_terminal(ticket.repo, ticket.ticket_id, "merged", ticket)
                    continue
                if ticket.factory.finish_line != "merge":
                    if row["queue_hold_head"] is not None:
                        self._clear_queue_hold(ticket)
                    return
                stop = self._owner_stop(ticket, row, ticket.current_head)
                if stop is not None and not stop.waits_for_ci:
                    wait = self._hold_wait(ticket, row, ticket.current_head)
                else:
                    wait = self._base_update_wait(ticket, row, ticket.current_head)
                if wait is None:
                    continue
                if wait.code != "update":
                    self._queue_waits[key] = wait.code
                    if wait.held is not None:
                        self._sync_queue_hold(ticket, row, ticket.current_head, wait.held)
                    continue
                if (
                    not stale
                    and ticket.mergeable_state not in ("dirty", "behind")
                    and not _behind_base_workflow(ticket)
                ):
                    continue
                if self._maybe_queue_base_update(ticket, row):
                    return
            except BaseMismatch:
                self._queue_waits[key] = "base-mismatch"
                continue
            except Exception as exc:
                self._record_queue_error(row, exc)

    def _waits_behind(
        self, head: sqlite3.Row, waiting: TrackedTicket | None, entry: TrackedTicket
    ) -> bool:
        if not _may_share_files(waiting, entry):
            return False
        self._queue_waits[(entry.repo.lower(), entry.ticket_id)] = "overlap"
        self._log_queue_wait(
            entry,
            entry.current_head,
            f"behind #{head['ticket_id']}, which may share its files and was passed already",
        )
        return True

    def _queue_head_wait_reason(
        self, ticket: TrackedTicket, row: sqlite3.Row, head: str | None
    ) -> str | None:
        wait = self._queue_head_wait(ticket, row, head)
        return wait.detail if wait else None

    def _queue_head_wait(
        self, ticket: TrackedTicket, row: sqlite3.Row, head: str | None
    ) -> QueueWait | None:
        if head is None:
            return QueueWait("unread", "head unread")
        stop = self._owner_stop(ticket, row, head)
        if stop is not None and not stop.waits_for_ci:
            # Reported before any other wait, so no update, fix or QA job starts.
            return self._hold_wait(ticket, row, head)
        if self.holds.refuse_stale_pins(ticket):
            # "held" lets the PRs behind it merge.
            return QueueWait("held", "a verified pin went stale")
        base_wait = self._base_update_wait(ticket, row, head)
        if base_wait is not None:
            return base_wait
        if ticket.mergeable is not True:
            return QueueWait("mergeability", f"not mergeable ({ticket.mergeable_state or 'pending'})")
        ci = ticket.ci.get(head)
        if ci is None or not ci.clears:
            code = "ci" if ci is None else "ci-failed" if ci.status == "failure" else ci.wait_code
            detail = f"CI {'missing' if ci is None else ci.status} at {head[:12]}"
            if ci is not None and ci.status == "pending" and ci.unsettled:
                detail += ": " + ", ".join(ci.unsettled)
            return QueueWait(code, detail)
        approved = str(row["approved_head"])
        if not self._approval_carries(ticket, approved, head):
            return QueueWait("approval", f"approval at {approved[:12]} does not cover {head[:12]}")
        if ticket.factory.gate_faults:
            return QueueWait("gate-config", f"factory.md: {'; '.join(ticket.factory.gate_faults)}")
        if self._local_gate_missing(ticket, head):
            if (failure := self._local_gate_failure(ticket, head)) is not None:
                return QueueWait("local-gate-failed", f"ci.local_gate failed at {head[:12]}: {failure}")
            return QueueWait("local-gate", f"ci.local_gate has no pass at {head[:12]}")
        if self._checks_unproven(ticket, head):
            return QueueWait("head-check", f"a head check never passed at {head[:12]}")
        qa_wait = self._queue_qa_wait(ticket, row, head)
        if qa_wait is not None:
            return qa_wait
        return self._hold_wait(ticket, row, head)

    def _hold_wait(self, ticket: TrackedTicket, row: QueueRow, head: str) -> QueueWait | None:
        held = self._queue_hold(ticket, row, head)
        ship = ticket.factory.ship
        if ship.startswith("after:"):
            # The approver's ok still ships it (ReviewShipper).
            return QueueWait("external", f"ship {ship} waits for the approver's ok", held)
        return _held_wait(held)

    def _counts_as_owner(self, ticket: TrackedTicket, login: str) -> bool:
        ship = ticket.factory.capped_from or ticket.factory.ship
        if ship.startswith("after:") and ship.removeprefix("after:") in trusted_bots(self.trusted_logins, login):
            return True
        hold = ticket.factory.hold if ticket.factory.configured_hold_applies else None
        return self.holds.may_approve(login) and (
            hold is None or login.casefold() in {name.casefold() for name in self.holds.hold_approvers(hold)}
        )

    def _drafted_by(self, ticket: TrackedTicket, login: str) -> DraftEvent | None:
        latest = max(
            (item for item in ticket.draft_events or () if item.actor.casefold() == login),
            key=lambda item: (item.created_at, int(item.id)),
            default=None,
        )
        return latest if latest is not None and latest.drafted else None

    def _reread_stops(self, ticket: TrackedTicket) -> TrackedTicket:
        if self._stop_reader is None:
            return ticket
        try:
            return self._stop_reader(ticket)
        except Exception as exc:
            raise RetryableStateError(f"stops unread: {type(exc).__name__}") from exc

    def _owner_drafted(self, ticket: TrackedTicket) -> bool:
        """The handoff would mark such a PR ready, under a login that may be the owner's."""
        if self._stop_reader is None:
            return False
        ticket = self._reread_stops(ticket)
        return any(
            self._counts_as_owner(ticket, item.actor)
            and self._drafted_by(ticket, item.actor.casefold()) is not None
            for item in ticket.draft_events or ()
        )

    def _owner_stopped(self, ticket: TrackedTicket, approve: Comment, head: str) -> bool:
        """Whether the approver stopped a PR that is handed off instead of merged."""
        row: QueueRow = {"approve_comment_id": approve.id, "approved_at": approve.created_at, "approved_head": head}
        return self._owner_stop(self._reread_stops(ticket), row, head) is not None

    def _objected_since(self, ticket: TrackedTicket, approve: Comment, head: str) -> bool:
        """Whether a late objection would hold a PR that is handed off instead of merged."""
        row: QueueRow = {"approve_comment_id": approve.id, "approved_at": approve.created_at, "approved_head": head}
        return self._late_objection(ticket, row, head) is not None

    def _owner_stop(self, ticket: TrackedTicket, row: QueueRow, head: str) -> OwnerStop | None:
        """The newest stop from a person whose ok would clear a hold here: a
        stop comment, a Request changes still in force, or a conversion to
        draft. Only its author lifts it. Undoing it on GitHub ends it (delete or
        edit the comment, dismiss or replace the review, mark the PR ready), as
        does a later ok covering head, or a go between it and the queue's
        APPROVE: a kind=go in the queue asks for a new build, and lifts the stop
        once that is approved; a /go there starts nothing."""
        logins = {
            login.casefold()
            for login in (
                *(item.author for item in (*ticket.comments, *ticket.reviews)),
                *(item.actor for item in ticket.draft_events or ()),
            )
            if self._counts_as_owner(ticket, login)
        }
        approved_at = self._queue_comment(ticket, row).created_at
        stops = [self._stop_by(ticket, login, head, approved_at) for login in logins]
        return max(
            (item for item in stops if item is not None),
            key=lambda item: (item.doubt is None, item.at, item.id),
            default=None,
        )

    def _stop_by(
        self, ticket: TrackedTicket, login: str, head: str, approved_at: float
    ) -> OwnerStop | None:
        comments = [item for item in ticket.comments if item.author.casefold() == login]
        stops = [
            OwnerStop(_changed_at(item), item.id, item.url, item.author)
            for item in comments
            if _is_stop(item.body)
        ]
        review = max(
            (item for item in ticket.reviews if item.state != "COMMENTED" and item.author.casefold() == login),
            key=lambda item: (item.submitted_at, int(item.id)),
            default=None,
        )
        if review is not None and review.state == "CHANGES_REQUESTED":
            stops.append(OwnerStop(review.submitted_at, f"review:{review.id}", review.url, review.author))
        draft = self._drafted_by(ticket, login)
        if draft is not None:
            stops.append(OwnerStop(draft.created_at, f"draft:{draft.id}", ticket.ticket_url, draft.actor))
        if not stops:
            return None
        newest = max(stops, key=lambda item: (item.at, item.id))
        # In the same second as the stop, an ok or go cannot be an answer to it.
        answers = [item for item in comments if item.created_at > newest.at and item.edited_at is None]
        if any(item.created_at < approved_at and _is_go(item) for item in answers):
            return None
        doubts: list[str] = []

        def covers(named: str) -> bool:
            covered, doubt = self.holds.ok_covers(ticket, named, head)
            if doubt is not None:
                doubts.append(doubt)
            return covered

        if _approver_ok(answers, login, covers) is not None:
            return None
        return newest._replace(doubt=doubts[0]) if doubts else newest

    def _queue_hold(self, ticket: TrackedTicket, row: QueueRow, head: str) -> HoldDecision | None:
        """Everything that holds head: the per-PR hold, the approver's stop and
        a late objection together."""
        held = self.holds.held(ticket, head)
        stop = self._owner_stop(ticket, row, head)
        objection = self._late_objection(ticket, row, head)
        if stop is None and objection is None:
            return held
        held = held or HoldDecision()
        if stop is not None and stop.doubt is not None:
            # It still blocks, but the approver may owe no new ok: ask for none.
            held, stop = replace(held, unread=held.unread or stop.doubt), None
        reasons = (
            *held.reasons,
            *((OWNER_STOP_REASON,) if stop else ()),
            *((LATE_VERDICT_REASON,) if objection else ()),
        )
        return replace(held, reasons=reasons, objection=objection, stop=stop)

    def _late_objection(self, ticket: TrackedTicket, row: QueueRow, head: str) -> Comment | None:
        """The REVISE or BLOCKED posted since the queue's APPROVE that no later
        APPROVE or approver ok answers. It only ever stops a merge, so it needs
        a trusted author, not a registered job, and it counts at any head not
        already superseded before that APPROVE. Editing or deleting a recorded
        one does not withdraw it."""
        approve = self._queue_comment(ticket, row)
        approve_known = approve in ticket.comments
        live = [head, str(row["approved_head"]), _handoff_fields(approve).get("head", "")]
        superseded: list[str] = []
        recorded = self._recorded_objections(ticket)
        thread = {comment.id: comment for comment, _head in recorded.values()}
        thread |= {item.id: item for item in ticket.comments}
        objections: dict[str | None, tuple[Comment, str]] = {}
        for item in sorted(thread.values(), key=_comment_order):
            fields = _handoff_fields(item)
            named = recorded[item.id][1] if item.id in recorded else fields.get("head", "")
            if _comment_order(item) < _comment_order(approve):
                superseded.append(named)
                continue
            if not _names(named, live) and (not approve_known or _names(named, superseded)):
                continue
            if item.id not in recorded:
                if fields.get("kind") != "verdict" or _is_nonblocking_evidence_verdict(ticket, fields):
                    continue
                if fields["verdict"] == "APPROVE":
                    # An evidence check answers only an evidence check.
                    answered = objections.get(fields.get("check"))
                    if (
                        answered is not None
                        and item.id != approve.id
                        and item.created_at >= _changed_at(answered[0])
                        and _names(named, (head, answered[1]))
                        and self._answers_objection(ticket, item, fields)
                    ):
                        del objections[fields.get("check")]
                    continue
                if not (self._trusted_session(ticket, item, fields) or self.holds.may_approve(item.author)):
                    continue
            objections[fields.get("check")] = (item, named)
        if not objections:
            return None
        objection = max((item for item, _named in objections.values()), key=_changed_at)
        ship = ticket.factory.capped_from or ticket.factory.ship
        after = ship.removeprefix("after:") if ship.startswith("after:") else None
        # In the same second as the objection, the ok cannot be an answer to it.
        answers = [
            item
            for item in ticket.comments
            if item.created_at > _changed_at(objection)
            and (self.holds.may_approve(item.author) if after is None else after in self._trusted_bots(item))
        ]
        approvers = (
            self.holds.hold_approvers(ticket.factory.hold)
            if after is None and ticket.factory.configured_hold_applies and ticket.factory.hold is not None
            else {item.author for item in answers}
        )
        ok_at = _approver_ok(answers, approvers, lambda named: self._approval_covers(ticket, named, head))
        return objection if ok_at is None else None

    def _standing_approve(
        self, ticket: TrackedTicket, *, declining: bool = False
    ) -> tuple[Comment, dict[str, str]] | None:
        """The APPROVE an after: approver's ok may ship: the latest verdict, or
        the queue's own once the approver answered every objection after it.
        None while a late objection stands. A decline agrees with an objection,
        so it always gets the queue's own."""
        latest = self._latest_review_verdict(ticket)
        head = ticket.current_head
        row = next(
            (item for item in self._merge_queue_members(ticket.repo) if item["ticket_id"] == ticket.ticket_id),
            None,
        )
        if row is None or head is None:
            return latest
        if not declining and self._late_objection(ticket, row, head) is not None:
            return None
        approve = self._queue_comment(ticket, row)
        fields = _handoff_fields(approve)
        if fields.get("verdict") != "APPROVE" or (
            not declining and latest is not None and latest[1].get("verdict") == "APPROVE"
        ):
            return latest
        return approve, fields

    def _answers_objection(self, ticket: TrackedTicket, item: Comment, fields: dict[str, str]) -> bool:
        return (
            item.edited_at is None
            and self._counted_verdict(ticket, item, fields)
            and self._registration(ticket, item, "verdict") is Registration.REGISTERED
            and self._approve_refusal(item, fields) is None
        )

    def _recorded_objections(self, ticket: TrackedTicket) -> dict[str, tuple[Comment, str]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT comment_id, head, posted_at FROM verdict_heads
                WHERE repo = ? AND ticket_id = ? AND verdict IN ('REVISE', 'BLOCKED')
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        return {
            str(row["comment_id"]): (
                Comment(str(row["comment_id"]), author="", body="", created_at=float(row["posted_at"] or 0)),
                str(row["head"]),
            )
            for row in rows
        }

    def _queue_hold_config(self, ticket: TrackedTicket) -> HoldConfig:
        if ticket.factory.configured_hold_applies:
            hold = ticket.factory.hold
            assert hold is not None
            return self.holds.addressed(hold)
        if ticket.factory.ship.startswith("after:"):
            return HoldConfig(approver=ticket.factory.ship.removeprefix("after:"))
        candidates = (
            self.approvals.logins
            if self.approvals.listed
            else self.trusted_logins.get("github", ())
        )
        primary = min(candidates, default=DEFAULT_HOLD_APPROVER)
        return HoldConfig(label=DEFAULT_HOLD_LABEL, approver=primary, paths=())

    def _sync_queue_hold(
        self,
        ticket: TrackedTicket,
        row: sqlite3.Row,
        head: str | None,
        held: HoldDecision | None,
    ) -> None:
        if held is None:
            if row["queue_hold_head"] is None or head is None:
                return
            if ticket.draft_events is None and self._owner_stop_recorded(ticket):
                # Only a fresh read shows every way the owner stops a PR.
                return
            held = self._queue_hold(ticket, row, head)
            if held is None:
                self._clear_queue_hold(ticket)
                return
        if held.unread is None and head is not None:
            self._record_queue_hold(ticket, row, head, held)

    def _owner_stop_recorded(self, ticket: TrackedTicket) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT reasons FROM ship_holds WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return row is not None and OWNER_STOP_REASON in str(row["reasons"]).split(",")

    def _queue_hold_wake_key(
        self,
        ticket: TrackedTicket,
        head: str,
        hold: HoldConfig,
        decision: HoldDecision,
    ) -> str:
        """A key that is new only when some cause was in no earlier wake at head."""
        causes = [reason for reason in decision.reasons if reason not in (OWNER_STOP_REASON, LATE_VERDICT_REASON)]
        wanted = hold.label.casefold()
        labeled = [
            event
            for event in (ticket.label_events or ())
            if event.action == "labeled" and event.label.casefold() == wanted
        ]
        if "label" in causes and labeled:
            latest = max(
                labeled,
                key=lambda event: (
                    event.created_at,
                    0 if event.id.isdigit() else 1,
                    int(event.id) if event.id.isdigit() else event.id,
                ),
            )
            causes[causes.index("label")] = f"label:{latest.id}"
        if decision.stop is not None:
            causes.append(f"stop:{decision.stop.id}")
        objection = decision.objection
        if objection is not None:
            edited = "" if objection.edited_at is None else f"@{objection.edited_at:.0f}"
            causes.append(f"verdict:{objection.id}{edited}")
        told = self._told_hold_causes(ticket, head)
        if told and all(
            any(f":{cause}:" in f"{earlier}:" for earlier in told.values()) for cause in causes
        ):
            return head + next(iter(told))
        if not told and all(":" not in cause for cause in causes):
            return head
        return ":".join((head, *causes))

    def _told_hold_causes(self, ticket: TrackedTicket, head: str) -> dict[str, str]:
        """The causes each earlier wake at head told, by its key's end. A key of
        the head alone names none: its job's detail does, and a skipped wake
        counts as having told every cause without an id."""
        exact = f"t7:{_scope(ticket.repo, ticket.ticket_id)}:awaiting-ok:{head}"
        with self._connect() as connection:
            found = connection.execute(
                """
                SELECT dedupe_key, detail FROM jobs
                WHERE dedupe_key = ? OR substr(dedupe_key, 1, ?) = ?
                UNION
                SELECT dedupe_key, NULL FROM skipped_wakes
                WHERE dedupe_key = ? OR substr(dedupe_key, 1, ?) = ?
                """,
                (exact, len(exact) + 1, f"{exact}:") * 2,
            ).fetchall()
        told = {str(row[0])[len(exact):]: row[1] for row in found}
        return {end: end or _told_reasons(detail) for end, detail in told.items()}

    def _record_queue_hold(
        self,
        ticket: TrackedTicket,
        row: QueueRow,
        head: str,
        decision: HoldDecision,
    ) -> None:
        hold = self._queue_hold_config(ticket)
        after = ticket.factory.ship.startswith("after:")
        if decision.stop is not None and not after:
            hold = replace(hold, approver=decision.stop.by)
        approve = self._queue_comment(ticket, row)
        scope = (ticket.repo.lower(), ticket.ticket_id)
        reasons = ",".join(decision.reasons)
        now = self.queue.now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO ship_holds (
                    repo, ticket_id, head, approver, reasons,
                    approve_comment_id, held_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, ticket_id) DO UPDATE SET
                    head = excluded.head,
                    approver = excluded.approver,
                    reasons = excluded.reasons,
                    approve_comment_id = excluded.approve_comment_id,
                    held_at = CASE WHEN ship_holds.head = excluded.head
                        AND ship_holds.reasons = excluded.reasons
                        THEN ship_holds.held_at ELSE excluded.held_at END,
                    changed_at = CASE WHEN ship_holds.head != excluded.head THEN NULL
                        WHEN ship_holds.approver != excluded.approver
                            OR ship_holds.reasons != excluded.reasons
                        THEN excluded.held_at ELSE ship_holds.changed_at END
                """,
                (*scope, head, hold.approver, reasons, approve.id, now),
            )
            connection.execute(
                """
                UPDATE ticket_state SET queue_hold_head = ?
                WHERE repo = ? AND ticket_id = ? AND workflow_state = 'merge-queue'
                """,
                (head, *scope),
            )
            connection.commit()
        detail: dict[str, object] = {
            "project_bot": ticket.grok_bot,
            "outcome": "awaiting-ok",
            "pr": ticket.ticket_url or ticket.pr_number,
            "pr_number": ticket.pr_number,
            "post_to": ticket.ticket_url,
            "head": head,
            "approver": hold.approver,
            "reasons": list(decision.reasons),
            "held_paths": list(decision.paths),
            "label": hold.label,
            "clears_with": (
                f"<!-- orch:v1 kind=ok head={head} --> from "
                f"{hold.approver}"
                + (
                    f", or {hold.approver} removing {hold.label}"
                    if decision.reasons == ("label",)
                    else ""
                )
            ),
        }
        if after:
            detail["clears_with"] = (
                f"<!-- orch:v1 kind=ok from={hold.approver} role=approver head={head} -->"
            )
            if decision.stop is not None:
                detail["stopped_by"] = decision.stop.by
        elif not ticket.factory.hold_applies:
            detail["clears_with"] = f"/ok {head} from {hold.approver}"
        if decision.objection is not None:
            detail["verdict"] = decision.objection.url or decision.objection.id
        if decision.stop is not None:
            detail["stop"] = decision.stop.url or decision.stop.id
        if ticket.factory.qa is not None:
            qa = self.qa.held(ticket, head, VISUAL_QA_REASON in decision.reasons)
            if qa is not None:
                detail["qa"] = qa
            elif not set(decision.reasons) <= {OWNER_STOP_REASON, LATE_VERDICT_REASON}:
                return
        self.wake_grok_once(
            ticket,
            reason="awaiting-ok",
            source_comment_id=approve.id,
            head=head,
            once_key=self._queue_hold_wake_key(ticket, head, hold, decision),
            detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
        )

    def _clear_queue_hold(self, ticket: TrackedTicket) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE ticket_state SET queue_hold_head = NULL WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            )
            connection.commit()

    def _queue_qa_wait(self, ticket: TrackedTicket, row: sqlite3.Row, head: str) -> QueueWait | None:
        gated = self._approve_qa(
            ticket, self._queue_comment(ticket, row), head, int(row["review_round"] or 0) + 1
        )
        if gated is None:
            return None
        spent, outcome = gated
        if spent:
            self._leave_merge_queue(ticket, outcome)
        if outcome == "approve-evidence-check":
            code = "evidence"
        elif outcome in ("approve-qa-running", "approve-qa-pending", "approve-qa-env-retry"):
            code = "qa"
        else:
            code = "qa-blocked"
        return QueueWait(code, f"QA {outcome} at {head[:12]}")

    def _log_queue_wait(self, ticket: TrackedTicket, head: str | None, reason: str) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        logged_head, reasons = self._logged_queue_waits.get(key, (None, set()))
        if logged_head != head:
            reasons = set()
        if reason in reasons:
            return
        reasons.add(reason)
        self._logged_queue_waits[key] = (head, reasons)
        if self.log is not None:
            self.log(
                f"merge-queue: {ticket.repo}#{ticket.ticket_id} waits at "
                f"{(head or 'no head')[:12]}: {reason}"
            )

    def _update_job_before(self, ticket: TrackedTicket, comment: Comment) -> str | None:
        """The update-from-main job that recorded this ready as its handoff,
        else the newest one that started (docs/SPEC.md, TU). Never by time:
        GitHub stamps comments in whole seconds."""
        with self._connect() as connection:
            jobs = connection.execute(
                """
                SELECT id, state, handoff_comment_id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'update-from-main'
                ORDER BY created_at DESC, id DESC
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
            for job in jobs:
                if job["handoff_comment_id"] == comment.id:
                    return str(job["id"])
            placements = read_placements(connection)
            ids = [str(job["id"]) for job in jobs]
            ran = _with_event(connection, ids, LINK_DROP, REQUEUED_LINK_DROP)
            unstarted = _with_event(connection, ids, FAILED_UNSTARTED) | {
                job_id for job_id in ids if lagging_end(connection, job_id) is not None
            }
        return next(
            (str(job["id"]) for job in jobs if _started(job, placements, ran, unstarted)),
            None,
        )

    def _update_unanswered(self, ticket: TrackedTicket) -> tuple[str, str] | None:
        """Why the latest update-from-main job counts as failed though it
        finished done (#130 Unit 6): its handoff is not a ready, its ready
        was handled and left the ticket updating, or no handoff showed on
        the thread within UPDATE_READY_GRACE_SECONDS. None while the job is
        out, failed (T6 counts it) or its ready is still to be read."""
        with self._connect() as connection:
            job = connection.execute(
                """
                SELECT id, state, handoff_comment_id, finished_at FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'update-from-main'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if job is None or job["state"] != "done":
            return None
        handoff = next(
            (item for item in ticket.comments if item.id == job["handoff_comment_id"]),
            None,
        )
        if handoff is not None:
            try:
                kind = parse_comment(handoff.body).as_dict()["kind"]
            except HandoffError:
                kind = None
            if kind == "ready" and not self._is_handled(ticket, handoff.id):
                return None
        elif self.queue.now() - float(job["finished_at"] or 0) < UPDATE_READY_GRACE_SECONDS:
            return None
        return str(job["id"]), f"job {job['id']} finished with no ready that settles the update"

    def _merge_queue_head(
        self,
        ticket: TrackedTicket,
        row: sqlite3.Row,
        head: str,
    ) -> None:
        if self._stop_reader is not None:
            ticket = self._stop_reader(ticket)
            wait = _held_wait(self._queue_hold(ticket, row, head))
            if wait is not None:
                self._queue_waits[(ticket.repo.lower(), ticket.ticket_id)] = wait.code
                self._sync_queue_hold(ticket, row, head, wait.held)
                return
        approve = self._queue_comment(ticket, row)
        try:
            self.holds.ship_head(ticket, head)
        except ShipError as exc:
            if exc.retryable or type(exc).__name__ == "HeadMismatchError":
                self._queue_waits[(ticket.repo.lower(), ticket.ticket_id)] = "retry"
                # The head moved under the merge, or GitHub is not ready: the
                # next poll reads the PR again.
                self.record_poll_error(
                    ticket.repo, ticket.ticket_id, f"merge-queue-merge:{type(exc).__name__}"
                )
                return
            self._mark_stuck_and_wake(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                source_comment_id=approve.id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                reason="merge-failed",
                detail=self._project_wake_detail(
                    ticket,
                    f"the merge queue could not merge {head[:12]}: {safe_ship_error(exc)}",
                ),
            )
            return
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._enter_merged(
                connection, ticket.repo, ticket.ticket_id, "merge-queue",
                merged_head=head,
                changed_lines=ticket.changed_lines if ticket.current_head == head else None,
                ticket=ticket,
            )
            connection.commit()
        self._logged_queue_waits.pop((ticket.repo.lower(), ticket.ticket_id), None)
        self._stale_heads.pop((ticket.repo.lower(), ticket.ticket_id), None)
        if self.log is not None:
            self.log(f"merged: {ticket.repo}#{ticket.ticket_id} at {head[:12]} (merge queue)")
        try:
            self._write_state_label(ticket, "merged")
        except RetryableStateError:
            self.record_poll_error(ticket.repo, ticket.ticket_id, "merged-label")
        self._wake_done(ticket, approve, "merged")

    def _queue_comment(self, ticket: TrackedTicket, row: QueueRow) -> Comment:
        """The APPROVE the queue entry came from, as wake and job source."""
        comment_id = str(row["approve_comment_id"])
        return next(
            (item for item in ticket.comments if item.id == comment_id),
            Comment(id=comment_id, author="", body="", created_at=float(row["approved_at"] or 0)),
        )

    def _abandon_closed(self, ticket: TrackedTicket) -> None:
        if ticket.closed and self.plan.closing_split(ticket):
            self.plan.finish_auto_split(ticket)
            return
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            written = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "abandoned",
                source="closed-unmerged",
                at=self.queue.now(),
                also=(
                    {"closed_at": ticket.closed_at}
                    if ticket.closed
                    else {**SETTLE_CLEARS, "closed_at": None}
                ),
                guard=_NOT_FINISHED,
            )
            if not written:
                connection.rollback()
                return
            self.clear_attention(
                ticket.repo, ticket.ticket_id, "ship-failed", connection=connection
            )
            for job in connection.execute(
                """
                SELECT id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
                  AND recipient != 'grok'
                """,
                key,
            ).fetchall():
                self.queue.cancel(str(job["id"]), "closed", connection=connection)
            connection.commit()
        if self.log is not None:
            cause = "closed unmerged" if ticket.closed else "source issue closed while PR open"
            self.log(f"abandoned: {ticket.repo}#{ticket.ticket_id} {cause}")
        try:
            self._write_state_label(ticket, "abandoned")
        except RetryableStateError:
            self.record_poll_error(ticket.repo, ticket.ticket_id, "abandoned-label")

    def _base_update_out(self, ticket: TrackedTicket) -> bool:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'fix'
                  AND head = ? AND state IN ('queued', 'running')
                """,
                (ticket.repo.lower(), ticket.ticket_id, ticket.current_head),
            ).fetchall()
        return any(_merge_only(row["detail"]) for row in rows)

    def _update_job_in_flight(self, repo: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                """
                SELECT 1 FROM jobs
                WHERE lower(repo) = ? AND action = 'update-from-main'
                  AND state IN ('queued', 'running')
                LIMIT 1
                """,
                (repo.lower(),),
            ).fetchone() is not None

    def _queue_update(
        self,
        ticket: TrackedTicket,
        row: sqlite3.Row,
        why: str | None = None,
        *,
        because: str | None = None,
    ) -> None:
        head = ticket.current_head
        if head is None:
            return
        scope = _scope(ticket.repo, ticket.ticket_id)
        generation = int(row["generation"])
        failures = int(row["update_failures"])
        source = self._queue_comment(ticket, row)
        request = JobRequest(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            action="update-from-main",
            recipient=ticket.factory.builder_harness,
            source_comment_id=source.id,
            timeout_seconds=ticket.job_timeout_minutes * 60,
            generation=generation,
            head=head,
            detail=self._job_detail(
                ticket,
                action="update-from-main",
                head=head,
                round_number=int(row["review_round"]) + 1,
                instruction=why
                or (
                    f"The approved PR is {ticket.mergeable_state} against "
                    f"{ticket.factory.base_branch}: merge it in."
                ),
            ),
        )
        self._write_state_label(ticket, "updating")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.queue.enqueue_in_transaction(
                connection,
                request,
                dedupe_key=f"t-update:{scope}:{head}:u{failures}:g{generation}",
            )
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "updating",
                source="update-queued",
                at=self.queue.now(),
                also={"update_from_head": head},
                guard="workflow_state = ?",
                guard_args=(row["workflow_state"],),
            )
            connection.commit()
        self._queue_waits.pop((ticket.repo.lower(), ticket.ticket_id), None)
        # Read the base again if this update brings no new head: it may have been forced back.
        self._stale_heads.pop((ticket.repo.lower(), ticket.ticket_id), None)
        if self.log is not None:
            self.log(
                f"updating: {ticket.repo}#{ticket.ticket_id} "
                + (because or ("is behind a CI workflow change on " if why else "conflicts with "))
                + f"{ticket.factory.base_branch}; update-from-main queued"
            )

    def _update_failed(
        self,
        *,
        repo: str,
        ticket_id: str,
        source_comment_id: str,
        timeout_seconds: int,
        project_bot: str | None,
        back_to: str,
        job_id: str,
        why: str,
        ticket: TrackedTicket | None = None,
    ) -> str:
        """Count one failed update job, once however many signals report it
        (its old-head ready, its failed exit). The second stops the ticket,
        cancels any queued update and asks Max (update-failed-2); the first
        puts it back in the queue, whose next pass queues one more update
        job."""
        key = (repo.lower(), ticket_id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT update_failures, update_from_head, update_failed_job
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ? AND workflow_state = 'updating'
                """,
                key,
            ).fetchone()
            if row is None:
                connection.commit()
                return "update-not-pending"
            if row["update_failed_job"] == job_id:
                connection.commit()
                return "update-failure-counted"
            newest = connection.execute(
                """
                SELECT id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'update-from-main'
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                key,
            ).fetchone()
            if str(newest["id"]) != job_id:
                connection.commit()
                return "update-superseded"
            failures = int(row["update_failures"]) + 1
            if failures < UPDATE_FAILURES_TO_STOP:
                write_workflow_state(
                    connection,
                    repo,
                    ticket_id,
                    back_to,
                    source="update-failed",
                    at=self.queue.now(),
                    also={"update_failures": failures, "update_failed_job": job_id},
                )
                connection.commit()
                if ticket is not None:
                    try:
                        self._write_state_label(ticket, back_to)
                    except Exception as exc:
                        self.record_poll_error(repo, ticket_id, f"state-label:{type(exc).__name__}")
                if self.log is not None:
                    self.log(f"update failed once: {repo}#{ticket_id}: {why}")
                return "update-failed-1"
            connection.execute(
                """
                UPDATE ticket_state SET update_failures = ?, update_failed_job = ?
                WHERE repo = ? AND ticket_id = ?
                """,
                (failures, job_id, *key),
            )
            for job in connection.execute(
                """
                SELECT id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
                  AND action = 'update-from-main'
                """,
                key,
            ).fetchall():
                self.queue.cancel(str(job["id"]), "update-failed-2", connection=connection)
            updated = self._set_stuck_in_transaction(
                connection,
                repo=repo,
                ticket_id=ticket_id,
                source_comment_id=source_comment_id,
                timeout_seconds=timeout_seconds,
                reason="update-failed-2",
            )
            self._ensure_stuck_wake_in_transaction(
                connection,
                repo=repo,
                ticket_id=ticket_id,
                detail=json.dumps(
                    {
                        "project_bot": project_bot,
                        "job_id": job_id,
                        "detail": (
                            "update-from-main failed twice on "
                            f"{str(row['update_from_head'] or '')[:12]} ({why}): ask Max"
                        ),
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                ) if updated else None,
            )
            connection.commit()
        return "stuck-update-failed-2"

    def _merge_turn(self, ticket: TrackedTicket) -> bool:
        """Whether a finish_line: merge ticket may merge now (#130): it heads
        its repo's merge queue, GitHub says it merges cleanly, and nothing in
        that repo merged this poll. Every merge of a watched ticket passes
        this one gate; a PR that conflicts, is behind or is still being
        checked waits for the queue's update instead of failing its ship.
        During the per-ticket pass it defers, so the queue holds every
        approval this poll records before one is chosen."""
        if ticket.factory.finish_line != "merge":
            return True
        if _stack_wait(ticket, ticket.current_head) is not None:
            return False
        if self._ticket_pass:
            self._deferred_ships[(ticket.repo.lower(), ticket.ticket_id)] = ticket
            return False
        if ticket.repo.lower() in self._merged_repos:
            return False
        if ticket.mergeable is not True or ticket.mergeable_state in ("dirty", "behind"):
            return False
        members = self._merge_queue_members(ticket.repo)
        return not members or members[0]["ticket_id"] == ticket.ticket_id

    def _queue_owns_base_updates(
        self,
        repo: str,
        ticket_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        query = (
            "SELECT 1 FROM ticket_state WHERE repo = ? AND ticket_id = ? "
            "AND workflow_state IN ('merge-queue', 'updating', 'waiting-external') "
            "AND approved_head IS NOT NULL"
        )
        params = (repo.lower(), ticket_id)
        if connection is not None:
            return connection.execute(query, params).fetchone() is not None
        with self._connect() as own_connection:
            return own_connection.execute(query, params).fetchone() is not None

    def _closed_unfinished(self, ticket: TrackedTicket) -> bool:
        if ticket.merged and not ticket.closed:
            return False
        with self._connect() as connection:
            if not ticket.closed and not _source_closed_and_wake_settled(
                connection, ticket.repo, ticket.ticket_id
            ):
                return False
            row = connection.execute(
                """
                SELECT workflow_state, approved_head FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            own_closing = own_close_holds(own_close_at_head(connection, ticket), self.queue.now())
        if row is None or row["workflow_state"] in TERMINAL_STATES or own_closing:
            return False
        if not ticket.closed:
            return not self.plan.closing_split(ticket)
        # GitHub auto-closes a PR whose branch has no commits beyond base (#705).
        if ticket.pr_commits == 0:
            return row["approved_head"] is not None and not self._emptied_by_running_job(ticket)
        return True

    def _merge_queue_members(self, repo: str | None = None) -> list[sqlite3.Row]:
        """Approved tickets still watched, oldest approval first (#130).

        merge-queue and updating tickets, plus waiting-external ones whose
        APPROVE recorded an approval (ship: after: with finish_line: merge).
        A stuck ticket leaves the queue, so the next one moves up.
        """
        query = f"""
            SELECT repo, ticket_id, workflow_state, approved_head, approved_at,
                   approve_comment_id, update_failures, update_from_head,
                   update_failed_job, generation, review_round, queue_hold_head
            FROM ticket_state
            WHERE {merge_queue_status.MEMBER}
        """
        args: tuple[str, ...] = ()
        if repo is not None:
            query += " AND repo = ?"
            args = (repo.lower(),)
        query += f" ORDER BY {merge_queue_status.ORDER}"
        with self._connect() as connection:
            held = held_repos(connection)
            blocked = ownership.Blocked(connection)
            rows = connection.execute(query, args).fetchall()
        return [
            row for row in rows
            if str(row["repo"]).lower() not in held and not blocked(str(row["repo"]), str(row["ticket_id"]))
        ]

    def _superseded_by_revise(
        self,
        ticket: TrackedTicket,
        approve: Comment,
        reported_round: int | None,
    ) -> bool:
        """Issue #86: a held APPROVE can wait long enough for the reviewer
        to post a REVISE for the same round at the current head. That
        REVISE replaces the APPROVE; T3 acts on it in the same pass."""
        for item in ticket.comments:
            if _comment_order(item) <= _comment_order(approve):
                continue
            try:
                fields = parse_comment(item.body).as_dict()
            except HandoffError:
                continue
            round_field = fields.get("round")
            if (
                fields["kind"] == "verdict"
                and fields.get("verdict") == "REVISE"
                and fields.get("check") != "qa-evidence"
                and round_field is not None
                and int(round_field.split("/", 1)[0]) == reported_round
                and _matching_head(fields.get("head") or "", ticket.current_head)
                is not None
                and self._counted_verdict(ticket, item, fields)
            ):
                return True
        return False


def _told_reasons(detail: str | None) -> str:
    try:
        reasons = json.loads(detail or "")["reasons"]
    except (ValueError, KeyError, TypeError):
        reasons = ("label", "paths", VISUAL_QA_REASON)
    return "".join(f":{reason}" for reason in reasons if reason != LATE_VERDICT_REASON)


def _names(named: str, heads: Iterable[str]) -> bool:
    return any(_matching_head(named, known) is not None for known in heads)


def _changed_at(comment: Comment) -> float:
    return max(comment.created_at, comment.edited_at or 0)


def _held_wait(held: HoldDecision | None) -> QueueWait | None:
    if held is None:
        return None
    parts = [",".join(held.reasons)] if held.reasons else []
    if held.paths:
        parts.append("paths: " + ", ".join(held.paths[:3]))
    if held.stop is not None:
        parts.append(f"stop: {held.stop.id}")
    if held.objection is not None:
        parts.append(f"verdict: {held.objection.id}")
    if held.unread is not None:
        parts.append(f"unread: {held.unread}")
    return QueueWait("hold-unread" if held.unread is not None else "held", f"held ({', '.join(parts)})", held)


def _is_stop(body: str) -> bool:
    return _STOP_LINE.fullmatch(body.strip().partition("\n")[0].strip(" \r*_#")) is not None


def _is_go(comment: Comment) -> bool:
    try:
        return parse_comment(comment.body).as_dict()["kind"] == "go"
    except HandoffError:
        return parse_slash_go(comment.body) is not None


def _may_share_files(head: TrackedTicket | None, entry: TrackedTicket) -> bool:
    if head is None or not head.changed_files or not entry.changed_files:
        return True
    return not set(head.changed_files).isdisjoint(entry.changed_files)


def _failed_update_may_settle(row: sqlite3.Row, polled: TrackedTicket) -> bool:
    from_head = row["update_from_head"]
    if from_head is None or row["workflow_state"] == "updating":
        return False
    head = polled.current_head
    if head is None or _matching_head(head, str(from_head)) is not None:
        return False
    ci = polled.ci.get(head)
    return ci is not None and ci.status != "pending"


def _waits_on_update_or_ci(ticket: TrackedTicket) -> bool:
    if ticket.mergeable_state in ("dirty", "behind"):
        return True
    if _stack_wait(ticket, ticket.current_head) is not None:
        return True
    head = ticket.current_head
    if head is None:
        return False
    ci = ticket.ci.get(head)
    return ci is None or ci.status == "pending"


def _started(
    job: sqlite3.Row,
    placements: dict[str, Placement],
    ran: set[str],
    unstarted: set[str],
) -> bool:
    job_id = str(job["id"])
    if job_id in ran:
        return True
    placement = placements.get(job_id)
    if placement is not None:
        return not never_started(placement)
    return job["state"] in ("running", "done", "failed") and job_id not in unstarted


def _with_event(connection: sqlite3.Connection, job_ids: list[str], *events: str) -> set[str]:
    if not job_ids or not has_job_events(connection):
        return set()
    jobs = ", ".join("?" for _ in job_ids)
    kinds = ", ".join("?" for _ in events)
    return {
        str(row[0])
        for row in connection.execute(
            f"SELECT job_id FROM {JOB_EVENTS_TABLE} "
            f"WHERE event IN ({kinds}) AND job_id IN ({jobs})",
            (*events, *job_ids),
        )
    }


def _behind_base_workflow(ticket: TrackedTicket) -> bool:
    head = ticket.current_head
    ci = ticket.ci.get(head) if head is not None else None
    return ci is not None and any(change.kind == "base-workflow" for change in ci.stale)
