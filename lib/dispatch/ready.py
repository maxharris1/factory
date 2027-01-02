"""T2 ready handling: queue review, CI results, verdict ordering and re-entry after handoff."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from functools import partial
from typing import TYPE_CHECKING

from lib import draft_ci, job_detail, merge_queue_status
from lib.attention import DEDUPE_DROPPED
from lib.dispatch.bookkeeping import bookkeeping_write
from lib.dispatch.ci_recovery import (
    INACTIVE_CI_STATES,
    active_ci_incidents,
    ci_incident_ends_in_state,
    has_main_fix_proof_read_error,
    has_pending_main_fix_proof_advice,
    resolve_ci_incidents,
    retire_main_fix_proof_unavailable,
    undelivered_inbox_clause,
)
from lib.dispatch.constants import (
    APPROVE_ROUND_STATES,
    CHECK_UNAVAILABLE_REASON,
    CI_BASE_RED,
    CI_INFRA_BLOCKED_REASON,
    CI_INFRA_WAIT,
    CI_INFRA_WAIT_SECONDS,
    CI_NEVER_STARTED,
    CI_PENDING_DIRTY,
    CI_RERUN,
    CI_RERUN_REFUSED,
    CI_RERUN_SETTLE_SECONDS,
    CI_SILENT_REASON,
    CI_SILENT_SECONDS,
    CI_STALE_REASON,
    CI_STALE_SECONDS,
    CI_WAIT_REASONS,
    FIX_REPLAY_STATES,
    HARNESS_WORK,
    HEAD_CHECK_WAITS,
    LOCAL_GATE_UNFIXED,
    LOCAL_GATE_WAITING,
    MAIN_FIX_PROOF_READ_ERROR_TRIGGER,
    MAIN_FIX_PROOF_UNAVAILABLE,
    PRE_READY_WAITING,
    SHIP_ERROR_LIMIT,
    TERMINAL_STATES,
    UNANNOUNCED_AFTER_CAP,
    CIHold,
)
from lib.dispatch.helpers import (
    _HANDOFF_UNREAD,
    _acted_verdict,
    _answering_outcome,
    _base_mismatch,
    _comment_link,
    _comment_order,
    _detail_field,
    _detail_project_bot,
    _detail_round_number,
    _evidence_check_dedupe_key,
    _handoff_fields,
    _has_questions,
    _is_evidence_check_approve,
    _is_full_sha,
    _is_nonblocking_evidence_verdict,
    _is_report_evidence_job,
    _matching_head,
    _pull_matches,
    _round_number,
    _scope,
    action_pull_number,
    ci_restart_phase,
    clear_restart_landed,
    failed_checks,
    mark_ci_restart_closed,
    note_close_missed,
    own_close_at_head,
    preserve_finished_own_close,
    record_own_close,
    release_superseded_closing_hold,
    retire_unclosed_restart,
    superseded_closing_head,
)
from lib.dispatch.qa import _carried_report
from lib.dispatch.shared_rules import RebaseStep, _approved_round, carries, newest_rebase, parent_overlap
from lib.dispatch.retry import _harness_job_active
from lib.dispatch.transitions import record_handoff_approval, write_workflow_state
from lib.dispatch.types import (
    CHECK_FAILED,
    BaseCheck,
    BaseMismatch,
    CheckRow,
    CIResult,
    Comment,
    FailedCheck,
    ForeignTicketError,
    Registration,
    RouteError,
    TicketRef,
    TrackedTicket,
    ci_required,
    stale_units,
)
from lib.factory_md import padded_estimate
from lib.handoff import HandoffError, parse_comment
from lib.pre_ready import HeadCheck, planned
from lib.queue import (
    CHECK_MISSES_TO_TELL,
    CHECK_RETRY_DELAYS,
    JobRequest,
    _columns,
    _has_table,
    _job,
    cancel_queued,
    check_head,
    check_misses,
    passed_detail,
)
from lib.update_check import RebaseScope, RetargetDelta, UpdateScope

if TYPE_CHECKING:
    from lib.evidence.ci import CIEvidence
    from lib.pre_ready_ci import DeferredCI

_CI_RED_READY = frozenset({"queued-ci-fix", "ci-red-in-flight"})
_RERUN_STATES = (None, "building", "fixing", "review")
_AFTER_BUILD_STATES = frozenset({"review", "fixing", "awaiting-ok", "handed-off", "merge-queue"})
_UNANNOUNCED_GREEN_STATES = frozenset({"building", "fixing", "review"})
_UNANNOUNCED_GREEN_SOURCE = "unannounced-green-head"
_QUEUED_STATES = frozenset({"merge-queue", "waiting-external"})
_CI_LOG_READS = 64
_NOTICE_HEAD = re.compile(r"\bhead ([0-9a-fA-F]{7,40})\b")
MAIN_FIX_PROOF_TRIGGER = "main-fix-proof"
_SHARD_FRACTION = re.compile(r"^(.*)\(([1-9][0-9]*)/([1-9][0-9]*)\)(.*)$")
READY_TAKEOVERS = ("queued-review", "answered-review", "queued-ci-fix")
# T2 ended these readies for the ticket's state, without reading their head checks.
_CHECK_UNREAD = ("blocked-ready", "capped-ready", "ready-already-shipped", "ticket-stuck")
_REENTERS_FROM = {"handoff": ("handed-off", "merge-queue"), "rebase": ("fixing",)}


@dataclass(frozen=True)
class HeadCheckHold:
    """A head check that did not pass at a ready; `waiting` is the ready's
    ci_waits reason while the check could not run, None once it failed."""

    name: str
    reason: str
    misses: int
    waiting: str | None
    failed_at: float = 0.0


class ReadyMixin:
    def _t2(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        try:
            handled, outcome = self._ready(ticket, comment, fields)
        except RouteError as error:
            self._reject_route(ticket, error)
            return False, "ready-route-rejected"
        self._record_ci_wait(ticket, comment, fields["head"], outcome)
        self._tell_unavailable_check(ticket, comment, outcome)
        key = (ticket.repo.lower(), ticket.ticket_id)
        if not handled and outcome in ("ci-pending", "approved-ci-pending", "retarget-carry-ci-pending"):
            current = self._polled.get(key, ticket).current_head
            if current is not None:
                self._silent_ci_waits[key] = (current, comment)
        if outcome == "ci-pending":
            self._watch_update_ci_wait(self._polled.get(key, ticket), comment)
        with self._connect() as connection:
            connection.execute(
                """
                DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?
                AND NOT EXISTS (
                    SELECT 1 FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason = ?
                )
                """,
                (*key, CI_INFRA_BLOCKED_REASON, *key, CI_INFRA_WAIT),
            )
        return handled, outcome

    def _ready_at_base(self, ticket: TrackedTicket, comment: Comment) -> None:
        with self._connect() as connection:
            poster = connection.execute(
                "SELECT * FROM jobs WHERE lower(repo) = ? AND ticket_id = ? AND handoff_comment_id = ?",
                (ticket.repo.lower(), ticket.ticket_id, comment.id),
            ).fetchone()
            repeated = connection.execute(
                """
                SELECT 1 FROM handled_comments
                WHERE repo = ? AND ticket_id = ? AND outcome = 'rejected-ready-at-base'
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if poster is None:
                return
            job = _job(poster, connection)
        if repeated is None:
            self.queue.enqueue(
                replace(job.request, generation=job.request.generation + 1),
                dedupe_key=f"ready-at-base:{comment.id}",
            )
            return
        self._mark_stuck_and_wake(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            source_comment_id=job.request.source_comment_id,
            timeout_seconds=job.request.timeout_seconds,
            reason="ready-at-base-2",
            detail=json.dumps(
                {
                    "project_bot": _detail_project_bot(job.request.detail),
                    "detail": f"{job.request.action} posted a ready at the base twice",
                    "job_id": job.id,
                },
                separators=(",", ":"),
                sort_keys=True,
            ),
        )

    def _ready_route(self, ticket: TrackedTicket) -> TrackedTicket:
        if not ticket.ready_starts_review or self._job_builder_harness(ticket) is not None:
            return ticket
        routed = self._routed_outside_queue(ticket)
        self._polled[(routed.repo.lower(), routed.ticket_id)] = routed
        return routed

    def _ready(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        ticket = self._ready_route(ticket)
        builder_harness = (
            ticket.factory.builder_harness
            if ticket.factory_md is not None
            else self._job_builder_harness(ticket)
        )
        if builder_harness is None and ticket.ready_starts_review:
            # The project builds its PRs outside the queue (orch.yml
            # projects[].ready_starts_review): factory.md's builder, trusted
            # as usual below, may start review with no build job.
            builder_harness = ticket.factory.builder_harness
        if builder_harness is None:
            return True, "rejected-ready-without-builder-job"
        expected = f"{builder_harness}-bot"
        if not self._trusted(ticket, comment, fields, expected, role="builder"):
            job_builder = self._job_builder_harness(ticket)
            if (
                job_builder is not None
                and job_builder != builder_harness
                and self._trusted(ticket, comment, fields, f"{job_builder}-bot", role="builder")
            ):
                builder_harness = job_builder
            else:
                return True, "rejected-ready-author"
        if (
            builder_harness in self.refused_harnesses
            or ticket.factory.reviewer_harness in self.refused_harnesses
        ):
            return True, "rejected-ready-refused-harness"
        registration = (
            Registration.REGISTERED
            if ticket.ready_starts_review and self._job_builder_harness(ticket) is None
            else self._registration(ticket, comment, "ready")
        )
        if registration is Registration.UNREGISTERED:
            return True, "rejected-unregistered-ready"
        if registration is Registration.PENDING:
            return False, "ready-awaiting-registration"
        self._require_cross_family_review(ticket, comment.id)
        if self._superseded_by_rebase(ticket, comment):
            return True, "ready-superseded-by-rebase"
        state, review_round = self._review_context(ticket)
        if state in ("planning", "plan-check"):
            return True, "rejected-ready-in-planning"
        if state == "capped":
            self._flag_ready_after_cap(ticket, comment, fields["head"])
            return True, "capped-ready"
        parked = self._parked_for_max(ticket) if state == "waiting-max" else None
        if parked is not None:
            return True, f"ready-while-{parked}"
        if state == "blocked":
            return True, "blocked-ready"
        if _at_base(ticket, fields["head"]):
            self._ready_at_base(ticket, comment)
            return True, "rejected-ready-at-base"
        reported_head = fields["head"]
        reentry: int | None = None
        rebase: RebaseStep | None = None
        rereview = False
        update: UpdateScope | None = None
        unproven: HeadCheckHold | None = None
        if state == "updating":
            settled = self._settle_update(ticket, comment, reported_head)
            if isinstance(settled, tuple):
                return settled
            update = settled
            ticket = self._polled.get((ticket.repo.lower(), ticket.ticket_id), ticket)
            rereview = True
        elif state in ("handed-off", "merge-queue"):
            shipped = self._shipped_approval(ticket)
            approved = self._queue_row(ticket)["approved_head"]
            # The merge queue waits for an unproven ready, so none ends here before its check does.
            if state == "merge-queue":
                unproven = self._head_check_hold(
                    ticket, comment.id, _matching_head(reported_head, ticket.current_head) or reported_head
                )
            # The queue itself asks for an approved head's local gate, and never edits a held PR for it.
            queue_asks = unproven is not None and unproven.name == "local_gate" and (
                self._local_gate_missing(ticket, ticket.current_head or reported_head)
            )
            if (unproven is None or queue_asks) and (
                (shipped is not None and _matching_head(reported_head, shipped[0]))
                or (approved is not None and _matching_head(reported_head, approved))
            ):
                return True, "ready-already-shipped"
            reentry = self._completed_round(ticket)
            if reentry + 1 > self._effective_cap(ticket) and (unproven is None or unproven.waiting is None):
                self._flag_ready_after_cap(ticket, comment, reported_head)
                return True, "ready-after-cap"
        elif state == "fixing" and (rebase := self._reviewed_rebase(ticket)) is not None:
            reentry = rebase.review_round - 1
        if (
            state == "awaiting-ok"
            and ticket.current_head is not None
            and self._head_check_hold(
                ticket, comment.id, _matching_head(reported_head, ticket.current_head) or reported_head
            ) is None
        ):
            held = self._red_ci_approval_covering(ticket, reported_head)
            if held is not None:
                handled, shipped = self._ship_covered(ticket, *held, reported_head)
                return handled, f"approval-covers:{shipped}"
        head = _matching_head(reported_head, ticket.current_head)
        if head is None:
            try:
                fresh = self._fresh_ticket(ticket)
            except BaseMismatch:
                return False, "base-mismatch"
            except Exception:
                return False, "pr-head-unavailable"
            if fresh is not None and fresh.merged:
                # #108: the next poll's own read records the merge.
                return True, "ready-on-merged-pr"
            if fresh is not None and self._review_context(fresh)[0] == "abandoned":
                return True, "ready-on-closed-pr"
            if fresh is not None:
                head = _matching_head(reported_head, fresh.current_head)
            if head is None:
                current = fresh.current_head if fresh is not None else ticket.current_head
                self._clear_main_fix_proof_unavailable(ticket, exclude_head=current)
                return True, "stale-ready-head"
            assert fresh is not None
            if _at_base(fresh, reported_head):
                self._ready_at_base(fresh, comment)
                return True, "rejected-ready-at-base"
            self._polled[(fresh.repo.lower(), fresh.ticket_id)] = fresh
            ticket = self._ready_route(fresh)
        if state == "fixing":
            with self._connect() as connection:
                newest = newest_rebase(connection, (ticket.repo.lower(), ticket.ticket_id))
            if (
                newest is not None
                and newest.onto_from is not None
                and _matching_head(head, newest.from_head) is not None
            ):
                self._restart_ci(ticket, head)
        if rebase is not None and _matching_head(head, rebase.from_head) is not None:
            return self._rebase_noop(ticket, rebase)
        if self._pending_evidence_revise(
            ticket, comment, head, reentry if reentry is not None else review_round
        ):
            return False, "ready-awaiting-evidence-revise"
        gate = unproven or self._head_check_hold(ticket, comment.id, head)
        answered = self._verdict_after(
            ticket,
            comment,
            head,
            reentry if reentry is not None else review_round,
            reentry=reentry is not None,
        )
        if answered and gate is not None:
            # An APPROVE waits for this ready's check; a REVISE brings a new ready.
            latest = self._latest_review_verdict(ticket)
            if latest is not None and latest[1].get("verdict") == "APPROVE":
                answered = set()
        if answered:
            # #71: that review already ran. A ready posted after the verdict
            # (a fix that changed nothing) is still reviewed, as round N+1.
            if max(answered) > review_round and state in (None, "questions"):
                self._set_workflow_state(ticket, "review")
            return True, "stale-ready-verdict"
        if state == "waiting-max" and self._verdict_behind_question(
            ticket, comment, head, review_round
        ):
            return True, "stale-ready-verdict"
        if state == "waiting-max" and self._paused_for_qa_at(ticket, head):
            return False, "ready-waiting-max-qa"
        if gate is None and state in ("fixing", "awaiting-ok") and self._held_approve_covers(ticket, head):
            return True, "held-ci-fix-ready"
        if gate is None:
            gate = self._ask_unrun_gate(ticket, comment.id, head)
        if gate is not None and self._superseded_by_later_ready(ticket, comment):
            return True, "ready-superseded-by-ready"
        if gate is not None and gate.waiting is not None:
            return False, gate.waiting
        gate_red = None if gate is None else CIResult(
            "failure",
            log=f"{'ci' if gate.name == 'local_gate' else 'review'}.{gate.name} failed at {head}: {gate.reason}",
            failed=(FailedCheck(gate.name, cause="code"),),
        )
        result = gate_red or ticket.ci.get(head) or ticket.ci.get(reported_head)
        pending = result is None or result.status == "pending"
        covering = self._red_ci_approval_covering(ticket, head)
        if self._needs_conflict_base_update(ticket, head, result):
            outcome = self._queue_base_update(
                ticket,
                comment,
                head,
                review_round,
                workflow_state=state if state in FIX_REPLAY_STATES else "fixing",
                wait_outcome="approved-ci-pending" if covering is not None else "ci-pending",
            )
            return outcome == "stuck-base-update-failed-2", outcome
        if self._conflict_repair_open(ticket, head):
            return False, "ci-pending-base-update"
        proof_rows: tuple[CheckRow, ...] | None = None
        if gate_red is None and covering is None:
            proved = self._main_fix_proof(ticket, head, result)
            if isinstance(proved, str):
                return False, proved
            result, proof_rows = proved
            pending = result is None or result.status == "pending"
        if pending:
            if covering is not None:
                return False, "approved-ci-pending"
            if not ticket.factory.start_before_ci:
                return False, "ci-pending"
        elif result.clears and covering is not None:
            handled, shipped = self._ship_covered(ticket, *covering, head)
            return handled, f"approval-covers:{shipped}"
        if self.feeder is not None and (pending or result.clears):
            base = self.feeder.review_base_unless_stacked(
                ticket, head, recover=partial(self._queue_port_recovery, ticket, head)
            )
            if base is None or self._port_running(ticket, head):
                return False, "stacked-held"
            ticket = replace(ticket, factory=replace(ticket.factory, base_branch=base))
        retarget = rebase if rebase is not None and rebase.onto_from is not None else None
        delta = None
        if retarget is not None and (pending or result.clears):
            held = self._approval_held(ticket, retarget)
            if held and pending:
                return False, "retarget-carry-ci-pending"
            delta = self._retarget_delta_read(ticket, retarget, head)
            if held and carries(delta, ticket.factory.exclusive_paths):
                return self._carry_retarget_approval(ticket, retarget, head)
        if result is not None and gate_red is None:
            settled = self._settled_red(ticket, comment, head, result)
            if isinstance(settled, str):
                return False, settled
            result = settled
        if reentry is not None:
            if not self._reenter_after_handoff(
                ticket, reentry, after="handoff" if rebase is None else "rebase"
            ):
                return True, "stale-ready"
            review_round = reentry
        recorded_status, count = (
            (result.status if result is not None else "pending", 0)
            if pending or result.status == "not-run"
            else self._record_ci_result(ticket, head, result.status)
        )
        if gate_red is not None:
            recorded_status = "failure"  # CI may have been green at this head before
        generation = self._generation(ticket.repo, ticket.ticket_id)
        if covering is None and recorded_status in ("pending", "success", "not-run"):
            if proof_rows is not None:
                self._require_cross_family_review(ticket, comment.id)
                _, completed_rounds = self._review_context(ticket)
                if rebase is not None or completed_rounds + 1 <= self._effective_cap(ticket):
                    if not self._post_main_fix_proof_evidence(ticket, head, proof_rows):
                        return False, "ci-pending"
            queued, answered = self._queue_review(
                ticket,
                comment,
                head=head,
                generation=generation,
                update=update,
                source=None if rebase is None else "rebase",
                retarget=retarget,
                delta=delta,
                accepted_ready=True,
            )
            if not queued:
                return True, "capped-ready"
            if rereview:
                self._leave_merge_queue(ticket, "update-rereview")
            self._set_workflow_state(ticket, "review")
            return True, "answered-review" if answered else "queued-review"
        assert result is not None
        if self._mark_stuck_on_third_red(ticket, comment, head, count, accepted_ready=True):
            return True, "stuck-ci-red-3"
        carried = ticket.factory.start_before_ci and self._ci_failure_carried(ticket, head)
        if carried is _HANDOFF_UNREAD:
            return False, "ci-red-handoff-unread"
        if carried:
            return True, "ci-red-in-flight"
        dedupe_key = self._ci_fix_dedupe_key(ticket, head, generation)
        if result.cause == "infra" and self._ci_fix_finished(dedupe_key, comment):
            self._flag_infra_blocked(ticket, head, result)
            return False, CI_INFRA_WAIT
        fix_state = (
            "fixing"
            if reentry is not None or rereview
            else (state if state in FIX_REPLAY_STATES else "fixing")
        )
        self._queue_ci_fix(
            ticket,
            comment,
            head,
            result,
            review_round,
            generation,
            dedupe_key=dedupe_key,
            workflow_state=fix_state,
            accepted_ready=True,
        )
        if rereview:
            self._leave_merge_queue(ticket, "update-ci-red")
        if reentry is not None or rereview:
            self._set_workflow_state(ticket, "fixing")
        return True, "queued-ci-fix"

    def _superseded_by_later_ready(self, ticket: TrackedTicket, comment: Comment) -> bool:
        with self._connect() as connection:
            handled = {
                row["comment_id"]
                for row in connection.execute(
                    f"""
                    SELECT comment_id FROM handled_comments
                    WHERE repo = ? AND ticket_id = ?
                      AND outcome IN ({", ".join("?" * len(READY_TAKEOVERS))})
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, *READY_TAKEOVERS),
                )
            }
        return any(
            _comment_order(comment) < _comment_order(later)
            for later in ticket.comments
            if later.id in handled
        )

    def _head_check_hold(
        self, ticket: TrackedTicket, comment_id: str, head: str
    ) -> HeadCheckHold | None:
        """#1464: the first planned check that ran for this ready at its head and never
        passed there. A pass is never undone by a later event, and while the check could
        not run here, a pass of the same command at the same head for another
        ready counts too. A check left to CI holds here only once CI cannot decide it."""
        for check in planned(ticket.factory, ticket.pr_base):
            tries = self._unproven_tries(ticket, check, comment_id, head)
            results = [row for row in tries if row["event"] != check.retry_event]
            if not results:
                continue
            last = results[-1]
            if last["event"] == check.failed_event:
                reason = str(last["detail"]).split(": ", 2)[-1]
                return HeadCheckHold(check.name, reason, 0, None, float(last["recorded_at"]))
            if last["event"] == check.deferred_event:
                if self._deferred_pre_ready(ticket, comment_id, head) != "fallback":
                    continue
                reason = f"GitHub CI cannot decide {check.name} at this head"
                self._ask_deferred_pre_ready(ticket, comment_id, head, reason)
                return HeadCheckHold(check.name, reason, 1, HEAD_CHECK_WAITS[check.name])
            misses = check_misses(
                [(str(row["event"]), float(row["recorded_at"])) for row in tries],
                check.unavailable_event, check.retry_event, self.queue.now(),
            )
            reason = (
                str(last["detail"]).split(": ", 2)[-1] if tries[-1] is last
                else "the try broke off before it had a result"
            )
            return HeadCheckHold(check.name, reason, misses, HEAD_CHECK_WAITS[check.name])
        return None

    def _unproven_tries(
        self, ticket: TrackedTicket, check: HeadCheck, comment_id: str, head: str
    ) -> list[sqlite3.Row]:
        """The check's events for this ready at head, oldest first; none once it passed.
        A failure stands even if the same command passed at head for another ready."""
        prefix = f"handoff {comment_id}:"
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT event, detail, recorded_at FROM job_events
                WHERE repo = ? AND ticket_id = ? AND (substr(detail, 1, ?) = ? OR event = ?)
                ORDER BY id
                """,
                (ticket.repo.lower(), ticket.ticket_id, len(prefix), prefix, check.passed_event),
            ).fetchall()
        known = (
            check.passed_event, check.failed_event, check.unavailable_event, check.retry_event,
            check.deferred_event,
        )
        # A refused hand-off names no head; every other result names the one it is for.
        tries = [
            row for row in rows
            if row["event"] in known
            and str(row["detail"]).startswith(prefix)
            and check_head(row["detail"]) in (None, head)
        ]
        results = [row["event"] for row in tries if row["event"] != check.retry_event]
        if not results or check.passed_event in results:
            return []
        if results[-1] == check.failed_event:
            return tries
        proof = passed_detail("", head, check.spec.command).removeprefix("handoff : ")
        proven = any(
            row["event"] == check.passed_event and str(row["detail"]).split(": ", 2)[1] == proof
            for row in rows
        )
        return [] if proven else tries

    def _deferred_pre_ready(
        self, ticket: TrackedTicket, comment_id: str, head: str
    ) -> DeferredCI | None:
        """What CI at head says of the review.pre_ready this ready left to it, None
        when the ready's newest result is no deferral or the check passed there.
        Only a fresh read says which checks are the PR's own and which base they ran
        for; without one, or on a base that is not the ticket's, CI is pending."""
        from lib.pre_ready_ci import deferred_ci_state

        def left_to_ci(base: str | None) -> HeadCheck | None:
            checks = planned(ticket.factory, base)
            return next((item for item in checks if item.deferred_event is not None), None)

        check = left_to_ci(ticket.pr_base)
        if check is None:
            return None
        results = [
            row for row in self._unproven_tries(ticket, check, comment_id, head)
            if row["event"] != check.retry_event
        ]
        if not results or results[-1]["event"] != check.deferred_event:
            return None
        fresh = self._fresh_reads.get((ticket.repo.lower(), ticket.ticket_id))
        if fresh is None:
            try:
                fresh = self._fresh_ticket(ticket)
            except Exception:
                return "pending"
        if fresh is None or _base_mismatch(fresh) is not None:
            return "pending"
        check = left_to_ci(fresh.pr_base)
        if check is None or not check.ci_base:
            return "fallback"
        ci = fresh.ci.get(head)
        if ci is None:
            return "pending"
        waited = self.queue.now() - float(results[-1]["recorded_at"])
        return deferred_ci_state(ci, check.required_ci, waited=max(0.0, waited))

    def _orphaned_deferral(self, ticket: TrackedTicket, head: str) -> DeferredCI | None:
        """What CI at head says of a review.pre_ready left to it there by a job that
        handed over no ready, None when none was or the check passed there. A later
        result that is no pass ends the deferral, so the check must run."""
        check = next(
            (item for item in planned(ticket.factory, ticket.pr_base) if item.deferred_event is not None), None
        )
        if check is None:
            return None
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT detail FROM job_events WHERE repo = ? AND ticket_id = ? AND event = ? ORDER BY id DESC",
                (ticket.repo.lower(), ticket.ticket_id, check.deferred_event),
            ).fetchall()
        detail = next((str(row["detail"]) for row in rows if check_head(row["detail"]) == head), None)
        if detail is None:
            return None
        comment_id = detail.removeprefix("handoff ").partition(":")[0]
        if not self._unproven_tries(ticket, check, comment_id, head):
            return None
        return self._deferred_pre_ready(ticket, comment_id, head) or "fallback"

    def _ask_unrun_gate(
        self, ticket: TrackedTicket, comment_id: str, head: str
    ) -> HeadCheckHold | None:
        """#1464: ci.local_gate has no result at this ready's head, so a waiter is asked
        to run it. A ready on a ticket with no job to ask through goes on to review:
        the merge queue asks through that job."""
        if not self._local_gate_missing(ticket, head) or not self._ask_local_gate(ticket, comment_id, head):
            return None
        return HeadCheckHold("local_gate", "no gate result at this head", 1, LOCAL_GATE_WAITING)

    def _newest_handed_over(self, ticket: TrackedTicket) -> Comment | None:
        """The newest comment a build, fix or update job recorded as its handoff."""
        with self._connect() as connection:
            handed = {
                row["handoff_comment_id"]
                for row in connection.execute(
                    """
                    SELECT handoff_comment_id FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND handoff_comment_id IS NOT NULL
                      AND action IN ('build', 'fix', 'update-from-main')
                    """,
                    (ticket.repo.lower(), ticket.ticket_id),
                )
            }
        return max(
            (item for item in ticket.comments if item.id in handed), key=_comment_order, default=None
        )

    def _checks_unproven(self, ticket: TrackedTicket, head: str) -> bool:
        """The newest ready names this head and one of its head checks never passed,
        or no ready does and CI no longer proves the check an update job left to it.
        T2 reads no handled ready again, so one that blocks here still gets its
        retries, and T2 again once its check failed."""
        ready = self._newest_handed_over(ticket)
        named = "" if ready is None else _handoff_fields(ready).get("head", head)
        if ready is None or _matching_head(named, head) is None:
            return self._orphaned_deferral(ticket, head) not in (None, "green")
        hold = self._head_check_hold(ticket, ready.id, head)
        if hold is None:
            return self._deferred_pre_ready(ticket, ready.id, head) not in (None, "green")
        outcome = self._handled_outcome(ticket, ready.id)
        if outcome is None:
            return True
        if hold.waiting is not None:
            self._record_ci_wait(ticket, ready, named, hold.waiting)
            self._tell_unavailable_check(ticket, ready, hold.waiting)
        else:
            self._reread_failed_ready(ticket, ready, outcome, hold.failed_at)
        return True

    def _reread_failed_ready(
        self, ticket: TrackedTicket, ready: Comment, outcome: str, failed_at: float
    ) -> None:
        """Let T2 answer a check that failed after the ready was handled. Once: the
        outcome it then gets is newer than the failure."""
        key = (ticket.repo.lower(), ticket.ticket_id, ready.id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            handled = connection.execute(
                "SELECT handled_at FROM handled_times WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                key,
            ).fetchone()
            if (
                outcome in _CHECK_UNREAD
                or outcome.startswith("ready-while-")
                or handled is None
                or float(handled["handled_at"]) <= failed_at
            ):
                for table in ("handled_comments", "handled_times"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE repo = ? AND ticket_id = ? AND comment_id = ?", key
                    )
            connection.commit()

    def _settle_handled_check_wait(self, ticket: TrackedTicket) -> None:
        """End the wait _checks_unproven recorded for a handled ready: no T2 ends it."""
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT comment_id FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason IN (?, ?)",
                (*key, *HEAD_CHECK_WAITS.values()),
            ).fetchone()
        if row is None or not self._is_handled(ticket, row["comment_id"]):
            return
        named = next(
            (fields.get("head", "") for item in ticket.comments if item.id == row["comment_id"]
             if (fields := _handoff_fields(item)).get("kind") == "ready"),
            None,
        )
        if named is None:
            return  # The gate an APPROVE waits for: _end_local_gate_wait ends it.
        newest = self._newest_handed_over(ticket)
        if newest is not None and newest.id == row["comment_id"]:
            self._tell_unavailable_check(ticket, newest, "")
            head = _matching_head(named, ticket.current_head)
            hold = None if head is None else self._head_check_hold(ticket, newest.id, head)
            latest = self._latest_review_verdict(ticket)
            if ticket.current_head is None or hold is not None and hold.waiting is not None and (
                latest is None or latest[1].get("verdict") == "APPROVE"
            ):
                return
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                (*key, row["comment_id"]),
            )

    def _tell_unavailable_check(self, ticket: TrackedTicket, comment: Comment, outcome: str) -> None:
        """Raise check-unavailable once this ready's check could not run
        CHECK_MISSES_TO_TELL times; only a pass, a failure or a newer ready clears
        it, never a poll that ended early (an unread PR, mergeability pending).
        Only the newest ready a job handed over decides."""
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        newest = self._newest_handed_over(ticket)
        if newest is None or newest.id != comment.id:
            return
        named = _handoff_fields(newest).get("head", "")
        hold = self._head_check_hold(
            ticket, comment.id, _matching_head(named, ticket.current_head) or named
        )
        with self._connect() as connection:
            if hold is None or hold.waiting is None or hold.misses < CHECK_MISSES_TO_TELL:
                connection.execute(
                    "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, CHECK_UNAVAILABLE_REASON),
                )
            elif outcome in HEAD_CHECK_WAITS.values():
                # The reason comes last: a long one is cut, never what the owner can do.
                self._flag_attention_once(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    CHECK_UNAVAILABLE_REASON,
                    f"The check before review could not run {hold.misses} times. "
                    f"Factory retries every {CHECK_RETRY_DELAYS[-1] // 60} minutes. "
                    "Free disk or fix the tool on the machine, or change the check if it exits 75 itself. "
                    f"Last reason: {hold.reason}.",
                )

    def _ci_fix_finished(self, dedupe_key: str, comment: Comment) -> bool:
        with self._connect() as connection:
            fix = connection.execute(
                "SELECT state, source_comment_id FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
        return (
            fix is not None
            and fix["state"] not in ("queued", "running")
            and fix["source_comment_id"] != comment.id
        )

    def _flag_infra_blocked(self, ticket: TrackedTicket, head: str, result: CIResult) -> None:
        now = self.queue.now()
        with self._connect() as connection:
            wait = connection.execute(
                "SELECT since FROM ci_waits WHERE repo = ? AND ticket_id = ? AND head = ?",
                (ticket.repo.lower(), ticket.ticket_id, head),
            ).fetchone()
            if wait is None or now - float(wait["since"]) < CI_INFRA_WAIT_SECONDS:
                return
            signals = ", ".join(
                dict.fromkeys(check.signal for check in failed_checks(result) if check.signal)
            )
            self._flag_attention_once(
                connection,
                ticket.repo,
                ticket.ticket_id,
                CI_INFRA_BLOCKED_REASON,
                f"CI on {head} is red for infrastructure ({signals or 'infra'}) "
                f"{(now - float(wait['since'])) / 60:.0f} minutes after a CI fix; "
                "the ready waits for green",
            )

    def _record_ci_wait(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reported_head: str,
        outcome: str,
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        current = _matching_head(reported_head, ticket.current_head)
        with self._connect() as connection:
            if outcome in ("ci-red-in-flight", "held-ci-fix-ready"):
                self._capture_upkeep(connection, ticket, current, merged=False)
            if outcome not in CI_WAIT_REASONS:
                connection.execute(
                    "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                    (*key, comment.id),
                )
                if outcome in READY_TAKEOVERS:
                    self._end_local_gate_wait(connection, key)
                    connection.execute(
                        "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason = ?",
                        (*key, PRE_READY_WAITING),
                    )
                return
            head = current or reported_head
            result = ticket.ci.get(head) or ticket.ci.get(reported_head)
            connection.execute(
                """
                INSERT INTO ci_waits
                    (repo, ticket_id, comment_id, head, reason, checks, since, next_round)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (repo, ticket_id) DO UPDATE SET
                    comment_id = excluded.comment_id,
                    head = excluded.head,
                    reason = excluded.reason,
                    checks = excluded.checks,
                    next_round = excluded.next_round,
                    since = CASE WHEN ci_waits.head = excluded.head
                                 THEN ci_waits.since ELSE excluded.since END
                """,
                (
                    *key,
                    comment.id,
                    head,
                    outcome,
                    json.dumps(
                        ["gate unavailable"] if outcome == LOCAL_GATE_WAITING
                        else ["check unavailable"] if outcome in HEAD_CHECK_WAITS.values()
                        else list(result.pending) if result is not None
                        else []
                    ),
                    self.queue.now(),
                    self._completed_round(ticket) + 1,
                ),
            )

    def _shipped_round(self, ticket: TrackedTicket, completed: int) -> int:
        return _approved_round(self._shipped_approval(ticket), completed)

    def _completed_round(self, ticket: TrackedTicket) -> int:
        state, completed = self._review_context(ticket)
        if state in ("handed-off", "merge-queue"):
            return self._shipped_round(ticket, completed)
        return completed

    def _watch_ci_silence(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        head = ticket.current_head
        result = ticket.ci.get(head) if head is not None else None
        deferred = self._silent_ci_waits.get(key)
        handoff = self._named_head_comment(ticket, head, ("ready",)) if head is not None else None
        gated = deferred[1] if deferred is not None and deferred[0] == head else None
        if gated is not None:
            handoff = gated
        now = self.queue.now()
        with self._connect() as connection:
            recovery = connection.execute(
                """
                SELECT post_reopen_state FROM ci_head_restart
                WHERE repo = ? AND ticket_id = ? AND head = ? AND pull = ?
                  AND phase = 'reopened'
                """,
                (*key, head, action_pull_number(ticket)),
            ).fetchone()
            row = connection.execute(
                "SELECT head, since FROM ci_silence WHERE repo = ? AND ticket_id = ?", key
            ).fetchone()
            flag = connection.execute(
                "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, CI_SILENT_REASON),
            ).fetchone()
        recovery_state = recovery[0] if recovery is not None else None
        if recovery_state == "escalated":
            return
        silent = (
            head is not None
            and (
                result is None or not result.reported
                or (recovery_state == "waiting" and not result.observation_complete)
            )
            and ticket.pr_base is not None
            and ticket.no_ci_base is None
            and ticket.mergeable_state != "dirty"
            and self._review_context(ticket)[0] not in INACTIVE_CI_STATES
            and handoff is not None
        )
        have_flag = flag["detail"] if flag is not None else None
        have_row = (row["head"], row["since"]) if row is not None else None
        pending = self.ci_silence_pending.pop(key, None)
        want_row = None
        if silent:
            since = now
            if row is not None and row["head"] == head:
                since = row["since"]
            elif pending is not None and pending[0] == head:
                since = pending[1]
            want_row = (head, since)
        want_flag = None
        if want_row is not None and now - want_row[1] >= CI_SILENT_SECONDS:
            branches = ticket.factory.ci_branches
            if branches is None:
                where = f"on base {ticket.pr_base} (factory.md sets no ci.branches)"
            elif ticket.pr_base in branches:
                where = f"on CI base {ticket.pr_base}"
            else:
                where = (
                    f"on base_branch {ticket.pr_base}, which factory.md ci.branches does not list: "
                    "list it, or set ci.local_gate if CI never runs there"
                )
            want_flag = (
                f"no check run or status on {head[:12]} after "
                f"{CI_SILENT_SECONDS / 60:.0f} minutes {where}"
            )[:SHIP_ERROR_LIMIT]
        written = True
        if have_row != want_row or have_flag != want_flag:

            def work(connection: sqlite3.Connection) -> None:
                if want_row is None:
                    connection.execute(
                        "DELETE FROM ci_silence WHERE repo = ? AND ticket_id = ?", key
                    )
                else:
                    connection.execute(
                        """
                        INSERT INTO ci_silence (repo, ticket_id, head, since) VALUES (?, ?, ?, ?)
                        ON CONFLICT (repo, ticket_id) DO UPDATE SET
                            head = excluded.head, since = excluded.since
                        """,
                        (*key, *want_row),
                    )
                if have_flag == want_flag:
                    return
                connection.execute(
                    "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, CI_SILENT_REASON),
                )
                if want_flag is not None:
                    self._flag_attention_once(
                        connection, ticket.repo, ticket.ticket_id, CI_SILENT_REASON, want_flag
                    )

            written = bookkeeping_write(
                self._connect, work, site="_watch_ci_silence", ledger=self.lock_ledger
            )
            if not written and want_row is not None:
                self.ci_silence_pending[key] = want_row

        if not written:
            return
        if want_row is not None and handoff is not None and (
            recovery_state == "waiting"
            or now - want_row[1] >= ticket.factory.ci_silence_grace_minutes * 60
        ):
            self._restart_silent_ci(ticket, want_row[0], gated)
            return
        self._retire_unfinished_close(ticket)

    def _restart_silent_ci(self, ticket: TrackedTicket, head: str, handoff: Comment | None) -> None:
        with self._connect() as connection:
            phase = ci_restart_phase(connection, ticket, head)
        if phase == "reopened":
            if handoff is not None:
                self._escalate_reopened_ci(ticket, head, handoff)
            return
        if phase != "closed" and not self._silent_ci_confirmed(ticket, head):
            if phase == "closing":
                self._retire_unfinished_close(ticket)
            return
        self._restart_ci(ticket, head, silence_restart=True)

    def _escalate_reopened_ci(self, ticket: TrackedTicket, head: str, handoff: Comment) -> None:
        pull = action_pull_number(ticket)
        if pull is None or not _is_full_sha(head) or _base_mismatch(ticket) is not None:
            return
        key = (ticket.repo.lower(), ticket.ticket_id)
        deadline = self.queue.now() - ticket.factory.ci_silence_grace_minutes * 60
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT at FROM ci_head_restart
                WHERE repo = ? AND ticket_id = ? AND head = ? AND pull = ?
                  AND phase = 'reopened' AND post_reopen_state = 'waiting' AND at <= ?
                """,
                (*key, head, pull, deadline),
            ).fetchone()
        if row is None or not self._silent_ci_confirmed(ticket, head, exact=True):
            return
        reopened = row["at"]
        source = f"{CI_NEVER_STARTED}:{pull}:{head}"
        detail = json.dumps({
            "project_bot": ticket.grok_bot,
            "detail": (
                f"{CI_NEVER_STARTED}: PR #{pull} at {head} reopened at {reopened}; "
                f"no check run or status; waiting on {_comment_link(handoff)}"
            ),
            "link": handoff.url or ticket.ticket_url or f"https://github.com/{ticket.repo}/pull/{pull}",
        })

        def work(connection: sqlite3.Connection) -> None:
            state = connection.execute(
                "SELECT stuck, workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                key,
            ).fetchone()
            if (
                state is None or state["stuck"]
                or state["workflow_state"] in INACTIVE_CI_STATES
                or _harness_job_active(connection, key)
                or connection.execute(
                    "SELECT 1 FROM handled_comments WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                    (*key, handoff.id),
                ).fetchone() is not None
            ):
                return
            changed = connection.execute(
                """
                UPDATE ci_head_restart SET post_reopen_state = 'escalated'
                WHERE repo = ? AND ticket_id = ? AND head = ? AND pull = ?
                  AND phase = 'reopened' AND post_reopen_state = 'waiting' AND at = ?
                """,
                (*key, head, pull, reopened),
            ).rowcount
            if changed != 1:
                return
            self._set_stuck_in_transaction(
                connection,
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                source_comment_id=source,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                reason=CI_NEVER_STARTED,
            )
            self._ensure_stuck_wake_in_transaction(
                connection, repo=ticket.repo, ticket_id=ticket.ticket_id, detail=detail,
            )

        bookkeeping_write(self._connect, work, site="_escalate_reopened_ci", ledger=self.lock_ledger)

    def _stuck_on_ci_silence(self, ticket: TrackedTicket) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT stuck_reason FROM ticket_state
                WHERE repo = ? AND ticket_id = ? AND stuck = 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            return row is None or row["stuck_reason"] == CI_NEVER_STARTED

    def _reconcile_ci_silence(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        pull = action_pull_number(ticket)
        head = ticket.current_head
        result = ticket.ci.get(head) if head is not None else None
        with self._connect() as connection:
            rows = active_ci_incidents(connection, key)
        if not rows:
            return
        state = self._review_context(ticket)[0]
        resolved = [
            row for row in rows
            if ci_incident_ends_in_state(row, state)
            or (pull is not None and pull != row["pull"])
            or (head is not None and _is_full_sha(head) and head != row["head"])
            or (
                pull == row["pull"] and head == row["head"]
                and (
                    ticket.no_ci_base is not None
                    or (
                        result is not None and result.observation_complete
                        and (result.reported or result.checks or result.statuses)
                    )
                )
            )
        ]
        if not resolved:
            return

        def work(connection: sqlite3.Connection) -> None:
            resolve_ci_incidents(connection, key, resolved, self.queue.now())

        bookkeeping_write(self._connect, work, site="_reconcile_ci_silence", ledger=self.lock_ledger)

    def _retire_unfinished_close(self, ticket: TrackedTicket) -> None:
        if ticket.current_head is None or ticket.closed or ticket.merged:
            return
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT head, phase, pull FROM ci_head_restart
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        closing: list[str] = []
        finished: list[str] = []
        for row in rows:
            stored, phase = str(row[0]), str(row[1])
            pull = None if row[2] is None else str(row[2])
            if not _pull_matches(pull, ticket):
                continue
            if phase == "closed":
                finished.append(stored)
            elif phase == "closing":
                closing.append(stored)
        if not closing and not finished:
            self._release_superseded_closing(ticket)
            return
        if not self._open_pull_confirmed(ticket, ticket.current_head):
            return
        for stored in closing:
            with self._connect() as connection:
                retire_unclosed_restart(connection, ticket, stored)
        for stored in finished:
            with self._connect() as connection:
                record_own_close(connection, ticket, stored, "reopened", self.queue.now())
        self._release_superseded_closing(ticket)

    def _release_superseded_closing(self, ticket: TrackedTicket) -> None:
        if ticket.current_head is None:
            return
        with self._connect() as connection:
            if superseded_closing_head(connection, ticket) is None:
                return
        if not self._open_pull_confirmed(ticket, ticket.current_head):
            return
        with self._connect() as connection:
            release_superseded_closing_hold(connection, ticket)

    def _silent_ci_confirmed(self, ticket: TrackedTicket, head: str, *, exact: bool = False) -> bool:
        reader = self._fresh_reader
        if reader is None:
            return False
        tracker = self._tracker(ticket.repo, ticket.ticket_id)
        if tracker is None:
            return False
        try:
            fresh = reader(TicketRef(ticket.repo, ticket.ticket_id, tracker))
        except Exception:
            return False
        if (
            fresh is None
            or fresh.closed
            or fresh.merged
            or fresh.pr_base is None
            or fresh.no_ci_base is not None
            or fresh.mergeable_state == "dirty"
            or action_pull_number(fresh) is None
            or action_pull_number(fresh) != action_pull_number(ticket)
            or _matching_head(head, fresh.current_head) is None
        ):
            return False
        if exact and (
            fresh.current_head != head
            or fresh.repo.lower() != ticket.repo.lower()
            or fresh.ticket_id != ticket.ticket_id
            or fresh.pr_base != ticket.pr_base
            or _base_mismatch(fresh) is not None
        ):
            return False
        result = fresh.ci.get(head) if exact else next(
            (item for key, item in fresh.ci.items() if _matching_head(head, key) is not None),
            None,
        )
        return (
            result is not None
            and result.observation_complete
            and result.reported is False
            and result.status == "pending"
            and not result.checks
            and not result.statuses
        )

    def _ci_stale_state(self, ticket: TrackedTicket) -> str | None:
        if self._review_context(ticket)[0] in TERMINAL_STATES:
            return None
        key = (ticket.repo.lower(), ticket.ticket_id)
        head = ticket.current_head
        result = ticket.ci.get(head) if head is not None else None
        with self._connect() as connection:
            stuck = connection.execute(
                "SELECT stuck_reason FROM ticket_state WHERE repo = ? AND ticket_id = ? AND stuck = 1",
                key,
            ).fetchone()
            if stuck is not None:
                reason = stuck["stuck_reason"]
                return reason if reason in ("ci-red-3", "base-update-failed-2") else None
            wait = connection.execute(
                "SELECT reason, head FROM ci_waits WHERE repo = ? AND ticket_id = ?", key
            ).fetchone()
            if wait is not None and (
                wait["reason"] in (CI_INFRA_WAIT, CI_BASE_RED)
                or wait["reason"] in (LOCAL_GATE_UNFIXED, *HEAD_CHECK_WAITS.values()) and wait["head"] == head
            ):
                if wait["reason"] in HEAD_CHECK_WAITS.values() and connection.execute(
                    "SELECT 1 FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, CHECK_UNAVAILABLE_REASON),
                ).fetchone() is not None:
                    return None  # Its retries already told the owner.
                return str(wait["reason"])
            if (blocked := merge_queue_status.blocked_ci(connection, key, head)) is not None:
                return blocked[0]
            deferred = self._silent_ci_waits.get(key)
            if (
                ticket.draft is True and not ticket.closed and not ticket.merged
                and ticket.pr_base and ticket.no_ci_base is None and ticket.mergeable_state != "dirty"
                and deferred is not None and deferred[0] == head
                and wait is not None and wait["head"] == head and wait["reason"] == "ci-pending"
                and self._review_context(ticket)[0] not in INACTIVE_CI_STATES
                and result is not None and draft_ci.draft_wait_cause(result, ticket.factory.ci_required_checks)
                and not _harness_job_active(connection, key)
            ):
                return draft_ci.DRAFT_WAIT
            if (
                head is not None and not ticket.closed and not ticket.merged
                and self._review_context(ticket)[0] in ("building", "fixing")
                and wait is not None and wait["head"] == head and wait["reason"] == "ci-pending"
                and self._dirty_wait(connection, ticket, head)
                and not _harness_job_active(connection, key)
                and not self._repair_drop_flagged(connection, ticket, head)
            ):
                return CI_PENDING_DIRTY
            if result is None or result.status != "failure":
                return None
            held = connection.execute(
                """
                SELECT 1 FROM ci_reruns
                WHERE repo = ? AND ticket_id = ? AND head = ? AND outcome = ?
                """,
                (*key, head, CI_BASE_RED),
            ).fetchone()
            if held is not None:
                return CI_BASE_RED
            if _harness_job_active(connection, key):
                return None
        return "ci-failed"

    def _dirty_wait(self, connection: sqlite3.Connection, ticket: TrackedTicket, head: str) -> bool:
        """GitHub reads unknown while it recomputes mergeability after each base
        merge, so an unknown read keeps a dirty wait that already began."""
        if ticket.mergeable_state in (None, "unknown"):
            return connection.execute(
                "SELECT 1 FROM ci_stale WHERE repo = ? AND ticket_id = ? AND state = ? AND head = ?",
                (ticket.repo.lower(), ticket.ticket_id, CI_PENDING_DIRTY, head),
            ).fetchone() is not None
        return ticket.mergeable_state == "dirty"

    def _repair_drop_flagged(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, head: str
    ) -> bool:
        return connection.execute(
            "SELECT 1 FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
            (ticket.repo.lower(), ticket.ticket_id, DEDUPE_DROPPED),
        ).fetchone() is not None and self._existing_base_update(connection, ticket, head) is not None

    def _clear_recovered_base_red(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        current = ticket.current_head
        if current is None:
            return
        with self._connect() as connection:
            wait = connection.execute(
                "SELECT head FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, CI_BASE_RED),
            ).fetchone()
            if wait is None:
                return
            result = ticket.ci.get(current)
            if _matching_head(str(wait["head"]), current) is None or (
                result is not None and result.clears
            ):
                connection.execute(
                    "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, CI_BASE_RED),
                )

    def _watch_ci_stale(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        state = self._ci_stale_state(ticket)
        head = ticket.current_head or "-"
        failure = self._local_gate_failure(ticket, head) if state == LOCAL_GATE_UNFIXED else None
        now = self.queue.now()
        with self._connect() as connection:
            if state is None:
                connection.execute("DELETE FROM ci_stale WHERE repo = ? AND ticket_id = ?", key)
                connection.execute(
                    "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, CI_STALE_REASON),
                )
                return
            prior = connection.execute(
                "SELECT state, head, since FROM ci_stale WHERE repo = ? AND ticket_id = ?", key
            ).fetchone()
            if prior is None or (prior["state"], prior["head"]) != (state, head):
                connection.execute(
                    """
                    INSERT INTO ci_stale (repo, ticket_id, state, head, since)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (repo, ticket_id) DO UPDATE SET
                        state = excluded.state, head = excluded.head, since = excluded.since
                    """,
                    (*key, state, head, now),
                )
                connection.execute(
                    "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, CI_STALE_REASON),
                )
                if failure is None:
                    return
            waited = 0.0 if prior is None else now - float(prior["since"])
            if failure is not None:
                text = f"ci.local_gate failed at {head[:12]}: {failure}"
            elif state == draft_ci.DRAFT_WAIT:
                if waited < CI_SILENT_SECONDS:
                    return
                cause = draft_ci.draft_wait_cause(ticket.ci[head], ticket.factory.ci_required_checks)
                text = (
                    f"{ticket.repo}#{action_pull_number(ticket)} draft at {head[:12]}: {cause}. "
                    "Owner: repository maintainer. Enable required checks for draft PRs or mark "
                    "this PR ready for review when appropriate, then confirm CI ran on this head."
                )
            elif waited < CI_STALE_SECONDS:
                return
            else:
                text = f"CI {state} on {head[:12]} for {waited / 3600:.1f} hours with no progress"
                if (blocked := merge_queue_status.blocked_ci(connection, key, ticket.current_head)) is not None:
                    text += f": {blocked[1]}"
            self._flag_attention_once(connection, ticket.repo, ticket.ticket_id, CI_STALE_REASON, text)
        source = self._latest_trusted_comment(ticket)
        self.wake_grok_once(
            ticket,
            reason=CI_STALE_REASON,
            source_comment_id=source.id if source is not None else "",
            detail=self._project_wake_detail(ticket, text),
            head=ticket.current_head,
            once_key=f"{state}:{head}",
        )

    def _names_head(self, ticket: TrackedTicket, head: str, kinds: tuple[str, ...]) -> bool:
        return self._named_head_comment(ticket, head, kinds) is not None

    def _named_head_comment(
        self,
        ticket: TrackedTicket,
        head: str,
        kinds: tuple[str, ...],
        *,
        pending_only: bool = False,
    ) -> Comment | None:
        for comment in ticket.comments:
            if comment.edited_at is not None:
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if fields["kind"] not in kinds or _matching_head(fields.get("head", ""), head) is None:
                continue
            if not self._trusted_session(ticket, comment, fields):
                continue
            outcome = self._handled_outcome(ticket, comment.id)
            if outcome is None or not (pending_only or outcome.startswith("rejected-")):
                return comment
        return None

    def _settled_red(
        self, ticket: TrackedTicket, comment: Comment, head: str, result: CIResult
    ) -> CIResult | CIHold:
        if result.status != "failure":
            return result
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT outcome, job_ids, requested_at FROM ci_reruns
                WHERE repo = ? AND ticket_id = ? AND head = ?
                """,
                (*key, head),
            ).fetchone()
        if row is not None and row["outcome"] == "requested":
            # GitHub gives rerun jobs new ids: the old ids are the attempt
            # before the rerun, which a stale read can still show.
            before = set(json.loads(row["job_ids"]))
            if (
                any(check.job_id in before for check in failed_checks(result))
                and self.queue.now() - float(row["requested_at"]) < CI_RERUN_SETTLE_SECONDS
            ):
                return CI_RERUN
        from lib.evidence.ci import classify_logged

        logs = self._failed_job_logs(ticket.repo, result)
        result = classify_logged(result, logs, self._unlogged_job_steps(ticket.repo, result, logs))
        failed = failed_checks(result)
        job_ids = [check.job_id for check in failed if check.job_id is not None]
        held = row is not None and row["outcome"] == CI_BASE_RED
        if self._base_explains(ticket, result, logs, held=held):
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO ci_reruns
                        (repo, ticket_id, head, outcome, job_ids, requested_at, detail)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (repo, ticket_id, head) DO UPDATE SET
                        outcome = excluded.outcome,
                        job_ids = excluded.job_ids,
                        detail = excluded.detail,
                        requested_at = CASE WHEN ci_reruns.outcome = excluded.outcome
                                       THEN ci_reruns.requested_at
                                       ELSE excluded.requested_at END
                    """,
                    (*key, head, CI_BASE_RED, json.dumps(job_ids), self.queue.now(), ticket.pr_base),
                )
            self._record_ci_wait(ticket, comment, head, CI_BASE_RED)
            if self.log is not None and not held:
                self.log(
                    f"ci base red: {ticket.repo}#{ticket.ticket_id} at {head[:12]} fails "
                    f"as {ticket.pr_base} does; holding with no charge"
                )
            return CI_BASE_RED
        if held:
            with self._connect() as connection:
                connection.execute(
                    "DELETE FROM ci_reruns WHERE repo = ? AND ticket_id = ? AND head = ?",
                    (*key, head),
                )
                connection.execute(
                    "DELETE FROM ci_waits WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (*key, CI_BASE_RED),
                )
            row = None
        if self.ci_rerun is None or row is not None:
            return result
        if result.pending:
            return CI_RERUN
        run_ids = list(dict.fromkeys(check.run_id for check in failed if check.run_id is not None))
        outcome, detail, why = "unavailable", None, ""
        if run_ids:
            try:
                with self.write_scope(ticket.repo, ticket.ticket_id, body=ticket.pr_body):
                    rerun = self.ci_rerun(ticket.repo, run_ids)
                if rerun == "running":
                    return CI_RERUN
                outcome = "requested"
            except ForeignTicketError:
                raise
            except Exception as exc:
                outcome, detail, why = "refused", *_safe_refusal(exc)
        with self._connect() as connection:
            inserted = connection.execute(
                """
                INSERT OR IGNORE INTO ci_reruns
                    (repo, ticket_id, head, outcome, job_ids, requested_at, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (*key, head, outcome, json.dumps(job_ids), self.queue.now(), detail),
            ).rowcount
        runs = ", ".join(run_ids)
        if self.log is not None and outcome != "unavailable":
            self.log(
                f"ci rerun: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                + (
                    f"rerunning the failed jobs of run {runs} (cause {result.cause})"
                    + (f" after {ticket.pr_base} went green" if held else "")
                    if outcome == "requested"
                    else f"rerun of run {runs} refused ({detail}); charging the failure"
                )
            )
        if outcome == "refused" and inserted:
            self._flag_rerun_refused(ticket, head, runs, why)
        return CI_RERUN if outcome == "requested" else result

    def _base_explains(
        self,
        ticket: TrackedTicket,
        result: CIResult,
        logs: Mapping[str, str | None],
        *,
        held: bool,
    ) -> bool:
        if not ticket.pr_base:
            return False
        if self.feeder is not None and self.feeder.main_fix_pr(ticket.repo, ticket.ticket_id):
            return False
        base = self._base_checks_for(ticket.repo, ticket.pr_base)
        if base is None:
            return held
        from lib.evidence.ci import base_red

        red = [
            FailedCheck(check.name, check.run_id, check.job_id)
            for check in base.values()
            if check.conclusion in CHECK_FAILED
        ]
        if not red:
            return False
        return base_red(failed_checks(result), logs, base, self._job_logs(ticket.repo, red))

    def _flag_rerun_refused(self, ticket: TrackedTicket, head: str, runs: str, why: str) -> None:
        self._flag_refused(
            ticket, head, f"{ticket.repo}#{ticket.ticket_id} head {head[:12]}: "
            f"rerun-failed-jobs for run {runs} refused{why}"
        )

    def _request_fresh_ci(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        head = ticket.current_head
        result = ticket.ci.get(head) if head is not None else None
        if head is None or result is None or self.ci_full_rerun is None:
            return
        # A rerun reuses the run's original merge ref, so it can never pick up
        # a base workflow change or prove CI on a retargeted base.
        changes = [
            change for change in result.stale if change.kind not in ("base-workflow", "retarget")
        ]
        if not changes or self._is_stuck(ticket):
            return
        state = self._review_context(ticket)[0]
        if state not in _AFTER_BUILD_STATES and not (
            state == "building" and self._names_head(ticket, head, ("ready",))
        ):
            return
        trigger = " ".join(sorted(change.trigger for change in changes))
        with self._connect() as connection:
            if _harness_job_active(connection, key) or connection.execute(
                """
                SELECT 1 FROM ci_fresh_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                """,
                (*key, head, trigger),
            ).fetchone():
                return
        units = [
            (unit, rows)
            for change in changes
            for unit, rows in stale_units(result, change, ticket.factory.ci_required_checks)
        ]
        unrunnable = [unit for unit, rows in units if not any(row.run_id for row in rows)]
        run_ids = list(
            dict.fromkeys(row.run_id for _unit, rows in units for row in rows if row.run_id)
        )
        outcome, detail = "refused", None
        why = f": no Actions run to rerun for {', '.join(unrunnable)}"
        if not unrunnable:
            try:
                with self.write_scope(ticket.repo, ticket.ticket_id, body=ticket.pr_body):
                    rerun = self.ci_full_rerun(ticket.repo, run_ids)
                if rerun == "running":
                    return
                outcome, why = "requested", ""
            except ForeignTicketError:
                raise
            except Exception as exc:
                detail, why = _safe_refusal(exc)
        with self._connect() as connection:
            inserted = connection.execute(
                """
                INSERT OR IGNORE INTO ci_fresh_runs
                    (repo, ticket_id, head, trigger, outcome, run_ids, requested_at, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*key, head, trigger, outcome, json.dumps(run_ids), self.queue.now(), detail),
            ).rowcount
        stale = ", ".join(result.pending)
        if self.log is not None:
            self.log(
                f"ci fresh run: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                + (
                    f"rerunning run {', '.join(run_ids)} in full ({stale})"
                    if outcome == "requested"
                    else f"fresh run refused ({stale}){why}; holding pending"
                )
            )
        if outcome == "refused" and inserted:
            self._flag_refused(
                ticket, head, f"{ticket.repo}#{ticket.ticket_id} head {head[:12]}: "
                f"fresh CI run for {stale} refused{why}"
            )

    def _main_fix_proof_branch(self, ticket: TrackedTicket) -> str | None:
        if not ticket.factory.required_checks or ticket.no_ci_base is not None:
            return None
        lookup = getattr(self.feeder, "main_fix_branch", None)
        if lookup is None:
            return None
        return lookup(ticket.repo, ticket.ticket_id)

    def _forget_dispatching(self, key: tuple[str, str], head: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                DELETE FROM ci_fresh_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                  AND outcome = 'dispatching'
                """,
                (*key, head, MAIN_FIX_PROOF_TRIGGER),
            )

    def _main_fix_proof_ready(self, ticket: TrackedTicket, result: CIResult) -> bool:
        if self._main_fix_proof_branch(ticket) is None:
            return True
        if not result.reported or not result.observation_complete:
            return False
        return self._main_fix_proof_rows(ticket, ticket.factory.required_checks, result) is not None

    def _has_main_fix_proof_row(self, ticket: TrackedTicket, head: str) -> bool:
        with self._connect() as connection:
            return (
                connection.execute(
                    """
                    SELECT 1 FROM ci_fresh_runs
                    WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, head, MAIN_FIX_PROOF_TRIGGER),
                ).fetchone()
                is not None
            )

    def _has_main_fix_proof_read_error(self, ticket: TrackedTicket, head: str) -> bool:
        with self._connect() as connection:
            return has_main_fix_proof_read_error(
                connection, (ticket.repo.lower(), ticket.ticket_id), head=head
            )

    def _clear_main_fix_proof_read_error(
        self, ticket: TrackedTicket, head: str | None = None
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            if not has_main_fix_proof_read_error(connection, key, head=head):
                return

        def work(connection: sqlite3.Connection) -> None:
            if head is None:
                connection.execute(
                    """
                    DELETE FROM ci_fresh_runs
                    WHERE repo = ? AND ticket_id = ? AND trigger = ?
                    """,
                    (*key, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
                )
            else:
                connection.execute(
                    """
                    DELETE FROM ci_fresh_runs
                    WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                    """,
                    (*key, head, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
                )

        bookkeeping_write(
            self._connect, work, site="_clear_main_fix_proof_read_error", ledger=self.lock_ledger
        )

    def _handle_main_fix_proof_read_error(
        self,
        ticket: TrackedTicket,
        head: str,
        branch: str,
        *,
        detail: str,
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        now = self.queue.now()
        clean_detail = " ".join(detail.split()) or "GitHub Actions read failed"
        with self._connect() as connection:
            existing = connection.execute(
                """
                SELECT requested_at FROM ci_fresh_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                """,
                (*key, head, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
            ).fetchone()
        if existing is None:
            requested_at = now

            def insert_work(connection: sqlite3.Connection) -> None:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO ci_fresh_runs
                        (repo, ticket_id, head, trigger, outcome, run_ids, requested_at, detail)
                    VALUES (?, ?, ?, ?, 'read-failed', '[]', ?, ?)
                    """,
                    (*key, head, MAIN_FIX_PROOF_READ_ERROR_TRIGGER, now, clean_detail),
                )

            bookkeeping_write(
                self._connect,
                insert_work,
                site="_handle_main_fix_proof_read_error",
                ledger=self.lock_ledger,
            )
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT requested_at FROM ci_fresh_runs
                    WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                    """,
                    (*key, head, MAIN_FIX_PROOF_READ_ERROR_TRIGGER),
                ).fetchone()
                if row is not None:
                    requested_at = float(row["requested_at"])
        else:
            requested_at = float(existing["requested_at"])
        if now - requested_at < CI_SILENT_SECONDS:
            self._clear_main_fix_proof_unavailable(ticket, clear_read_error=False)
            return
        text = _main_fix_proof_unavailable_detail(
            "read-failed",
            branch=branch,
            head=head,
            globs=ticket.factory.required_checks,
            run_ids_raw=None,
            requested_at=requested_at,
            detail=clean_detail,
        )
        self._expose_main_fix_proof_unavailable(ticket, head, text, wake_tag="read-failed")

    def _expose_main_fix_proof_unavailable(
        self,
        ticket: TrackedTicket,
        head: str,
        text: str,
        *,
        wake_tag: str | None = None,
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        want = text[:SHIP_ERROR_LIMIT]
        scope_prefix = f"t7:{_scope(ticket.repo, ticket.ticket_id)}:{MAIN_FIX_PROOF_UNAVAILABLE}:"
        primary_dedupe = f"{scope_prefix}{head}"
        with self._connect() as connection:
            flag = connection.execute(
                "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (*key, MAIN_FIX_PROOF_UNAVAILABLE),
            ).fetchone()
            wake_rows = connection.execute(
                """
                SELECT id, dedupe_key, state, handoff_comment_id, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = ? AND head = ?
                """,
                (*key, MAIN_FIX_PROOF_UNAVAILABLE, head),
            ).fetchall()
            undelivered_inbox_ids: set[str] = set()
            delivered_inbox_ids: set[str] = set()
            if wake_rows and _has_table(connection, "driver_inbox"):
                marks = ", ".join("?" for _ in wake_rows)
                has_pull_state = "pull_state" in _columns(connection, "driver_inbox")
                select_cols = (
                    "job_id, status, pull_state"
                    if has_pull_state
                    else "job_id, status, NULL AS pull_state"
                )
                for row in connection.execute(
                    f"SELECT {select_cols} FROM driver_inbox WHERE job_id IN ({marks})",
                    tuple(str(row["id"]) for row in wake_rows),
                ).fetchall():
                    job_id = str(row["job_id"])
                    pull_state = row["pull_state"]
                    if (pull_state is None and row["status"] != "posted") or pull_state == "queued":
                        undelivered_inbox_ids.add(job_id)
                    else:
                        delivered_inbox_ids.add(job_id)
            skipped_rows = connection.execute(
                """
                SELECT dedupe_key, status, body FROM skipped_wakes
                WHERE repo = ? AND ticket_id = ? AND reason = ?
                  AND (once_key = ? OR once_key LIKE ?)
                """,
                (*key, MAIN_FIX_PROOF_UNAVAILABLE, head, f"{head}:%"),
            ).fetchall()
        obsolete_queued_ids: list[str] = []
        obsolete_inbox_ids: list[str] = []
        have_wake = False
        for row in wake_rows:
            job_id = str(row["id"])
            state = row["state"]
            same_detail = _detail_field(row["detail"], "detail") == want
            if state == "queued":
                if same_detail:
                    have_wake = True
                else:
                    obsolete_queued_ids.append(job_id)
            elif state == "running":
                have_wake = True
            elif state == "done":
                receipt = str(row["handoff_comment_id"] or "")
                if not receipt.startswith(("pull:", "inbox:")):
                    have_wake = True
                elif job_id in delivered_inbox_ids:
                    have_wake = True
                elif job_id in undelivered_inbox_ids:
                    if same_detail:
                        have_wake = True
                    else:
                        obsolete_inbox_ids.append(job_id)
        obsolete_skipped_keys: list[str] = []
        want_skip_line = f"- detail: {' '.join(want.split())}\n"
        for row in skipped_rows:
            if row["status"] == "posted":
                have_wake = True
            elif row["status"] == "pending":
                if want_skip_line in str(row["body"] or ""):
                    have_wake = True
                else:
                    obsolete_skipped_keys.append(str(row["dedupe_key"]))
        have_flag = flag["detail"] if flag is not None else None
        if (
            have_flag != want
            or obsolete_queued_ids
            or obsolete_inbox_ids
            or obsolete_skipped_keys
        ):
            now = self.queue.now()

            def work(connection: sqlite3.Connection) -> None:
                if have_flag != want:
                    connection.execute(
                        "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                        (*key, MAIN_FIX_PROOF_UNAVAILABLE),
                    )
                    self._flag_attention_once(
                        connection, ticket.repo, ticket.ticket_id, MAIN_FIX_PROOF_UNAVAILABLE, want
                    )
                for job_id in obsolete_queued_ids:
                    cancel_queued(connection, job_id, "main-fix proof unavailable superseded", now)
                if obsolete_inbox_ids and _has_table(connection, "driver_inbox"):
                    undelivered = undelivered_inbox_clause(connection)
                    marks = ", ".join("?" for _ in obsolete_inbox_ids)
                    connection.execute(
                        f"DELETE FROM driver_inbox WHERE {undelivered} AND job_id IN ({marks})",
                        tuple(obsolete_inbox_ids),
                    )
                if obsolete_skipped_keys and _has_table(connection, "skipped_wakes"):
                    marks = ", ".join("?" for _ in obsolete_skipped_keys)
                    connection.execute(
                        f"DELETE FROM skipped_wakes WHERE status = 'pending' AND dedupe_key IN ({marks})",
                        tuple(obsolete_skipped_keys),
                    )

            if not bookkeeping_write(
                self._connect, work, site="_expose_main_fix_proof_unavailable", ledger=self.lock_ledger
            ):
                return
        if not have_wake:
            taken_dedupes = {str(row["dedupe_key"]) for row in wake_rows} | {
                str(row["dedupe_key"]) for row in skipped_rows if row["status"] != "pending"
            }
            if primary_dedupe not in taken_dedupes:
                once_key: str | None = None
            else:
                digest = hashlib.sha256(want.encode("utf-8")).hexdigest()[:12]
                tag = wake_tag or digest
                candidate = f"{head}:{tag}"
                if f"{scope_prefix}{candidate}" in taken_dedupes:
                    candidate = f"{head}:{digest}"
                    suffix = 2
                    while f"{scope_prefix}{candidate}" in taken_dedupes:
                        candidate = f"{head}:{digest}:{suffix}"
                        suffix += 1
                once_key = candidate
            source = self._latest_trusted_comment(ticket)
            self.wake_grok_once(
                ticket,
                reason=MAIN_FIX_PROOF_UNAVAILABLE,
                head=head,
                once_key=once_key,
                source_comment_id=source.id if source is not None else "",
                detail=self._project_wake_detail(ticket, want),
            )

    def _clear_main_fix_proof_unavailable(
        self,
        ticket: TrackedTicket,
        *,
        exclude_head: str | None = None,
        check: bool = True,
        clear_read_error: bool = True,
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        if check:
            with self._connect() as connection:
                if not has_pending_main_fix_proof_advice(connection, key) and not (
                    clear_read_error
                    and has_main_fix_proof_read_error(connection, key, exclude_head=exclude_head)
                ):
                    return

        def work(connection: sqlite3.Connection) -> None:
            retire_main_fix_proof_unavailable(
                connection,
                key,
                self.queue.now(),
                exclude_head=exclude_head,
                clear_read_error=clear_read_error,
            )

        bookkeeping_write(
            self._connect, work, site="_clear_main_fix_proof_unavailable", ledger=self.lock_ledger
        )

    def _reconcile_main_fix_proof_unavailable(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            if not has_pending_main_fix_proof_advice(connection, key) and not has_main_fix_proof_read_error(
                connection, key
            ):
                return
        state = self._review_context(ticket)[0]
        branch = self._main_fix_proof_branch(ticket)
        if ticket.closed or ticket.merged or state in TERMINAL_STATES or branch is None:
            self._clear_main_fix_proof_unavailable(ticket, check=False)
            return
        head = ticket.current_head
        if head is None:
            self._clear_main_fix_proof_unavailable(ticket, check=False)
            return
        self._clear_main_fix_proof_unavailable(ticket, exclude_head=head, check=False)
        with self._connect() as connection:
            if not has_pending_main_fix_proof_advice(connection, key) and not has_main_fix_proof_read_error(
                connection, key, head=head
            ):
                return
        result = ticket.ci.get(head)
        if result is None:
            if not self._has_main_fix_proof_row(ticket, head) and not self._has_main_fix_proof_read_error(
                ticket, head
            ):
                self._clear_main_fix_proof_unavailable(ticket, check=False)
            return
        if result.status == "failure":
            self._clear_main_fix_proof_unavailable(ticket, check=False)
            return
        required = ticket.factory.required_checks
        if not result.observation_complete:
            if _all_required_globs_present(result.checks, required):
                self._handle_main_fix_proof_read_error(
                    ticket,
                    head,
                    branch,
                    detail=result.workflow_runs_error or "CI check observation incomplete",
                )
            return
        if not result.reported:
            if not self._has_main_fix_proof_row(ticket, head):
                self._clear_main_fix_proof_unavailable(ticket, check=False)
            return
        verdict = ci_required(result, required)
        if verdict.status == "failure" or _has_running_required_shard(result, required):
            self._clear_main_fix_proof_unavailable(ticket, check=False)
            return
        if verdict.status == "success":
            if result.status != "success":
                self._clear_main_fix_proof_unavailable(ticket, check=False)
                return
            base_branch = ticket.pr_base or ticket.factory.base_branch
            base = self._base_checks_for(ticket.repo, base_branch)
            if base is None:
                base_error = self._base_checks_errors.get((ticket.repo.lower(), base_branch))
                if base_error is not None:
                    self._handle_main_fix_proof_read_error(
                        ticket, head, branch, detail=f"base checks read failed ({base_error})"
                    )
                else:
                    self._clear_main_fix_proof_unavailable(ticket, check=False)
                return
            inspection = _inspect_required_proof_rows(result, required, base)
            if inspection.rows is not None or inspection.in_flight:
                self._clear_main_fix_proof_unavailable(ticket, check=False)
                return
            if inspection.status_unknown:
                self._handle_main_fix_proof_read_error(
                    ticket,
                    head,
                    branch,
                    detail=result.workflow_runs_error or "workflow run status unreadable",
                )
                return
            self._clear_main_fix_proof_read_error(ticket, head)
            self._expose_terminal_incomplete_proof(
                ticket,
                head,
                branch,
                required,
                base_branch=base_branch,
                incomplete_reason=inspection.incomplete_reason,
                missing_base=inspection.missing_base,
            )
            return
        missing_globs = tuple(
            glob for glob in required if f"{glob} (not reported)" in verdict.pending
        )
        if missing_globs:
            if not self._has_main_fix_proof_row(ticket, head) and not self._has_main_fix_proof_read_error(
                ticket, head
            ):
                self._clear_main_fix_proof_unavailable(ticket, check=False)
            return
        if not result.pending and any(f"{glob} (no success)" in verdict.pending for glob in required):
            if _has_in_flight_required_run(result, required):
                self._clear_main_fix_proof_unavailable(ticket, check=False)
                return
            if _has_unknown_required_run(result, required):
                self._handle_main_fix_proof_read_error(
                    ticket,
                    head,
                    branch,
                    detail=result.workflow_runs_error or "workflow run status unreadable",
                )
                return
            base_branch = ticket.pr_base or ticket.factory.base_branch
            base = self._base_checks_for(ticket.repo, base_branch)
            if base is not None:
                inspection = _inspect_required_proof_rows(result, required, base)
                incomplete_reason, missing_base = (
                    inspection.incomplete_reason,
                    inspection.missing_base,
                )
            else:
                incomplete_reason, missing_base = None, ()
            self._clear_main_fix_proof_read_error(ticket, head)
            self._expose_terminal_incomplete_proof(
                ticket,
                head,
                branch,
                required,
                base_branch=base_branch,
                incomplete_reason=incomplete_reason or _summarize_non_success_rows(result, required),
                missing_base=missing_base,
            )
            return
        self._clear_main_fix_proof_unavailable(ticket, check=False)

    def _main_fix_proof_run_ids(self, ticket: TrackedTicket, head: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT run_ids FROM ci_fresh_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, head, MAIN_FIX_PROOF_TRIGGER),
            ).fetchone()
        return str(row["run_ids"]) if row is not None and row["run_ids"] is not None else None

    def _expose_terminal_incomplete_proof(
        self,
        ticket: TrackedTicket,
        head: str,
        branch: str,
        required: tuple[str, ...],
        *,
        base_branch: str,
        incomplete_reason: str | None,
        missing_base: tuple[str, ...],
    ) -> None:
        if missing_base:
            text = _main_fix_proof_unavailable_detail(
                "unavailable",
                branch=branch,
                head=head,
                globs=missing_base,
                run_ids_raw=None,
                requested_at=self.queue.now(),
                detail=f"no {base_branch} run matching {', '.join(missing_base)}",
            )
            self._expose_main_fix_proof_unavailable(ticket, head, text, wake_tag="incomplete")
            return
        if incomplete_reason is None:
            return
        text = _main_fix_proof_unavailable_detail(
            "incomplete",
            branch=branch,
            head=head,
            globs=required,
            run_ids_raw=self._main_fix_proof_run_ids(ticket, head),
            requested_at=self.queue.now(),
            detail=incomplete_reason,
        )
        self._expose_main_fix_proof_unavailable(ticket, head, text, wake_tag="incomplete")

    def _main_fix_proof(
        self, ticket: TrackedTicket, head: str, result: CIResult | None
    ) -> tuple[CIResult | None, tuple[CheckRow, ...] | None] | str:
        branch = self._main_fix_proof_branch(ticket)
        if branch is None:
            return result, None
        required = ticket.factory.required_checks
        if result is not None and result.status == "failure":
            self._clear_main_fix_proof_unavailable(ticket)
            return result, None
        if result is None or not result.reported:
            if not self._has_main_fix_proof_row(ticket, head):
                self._clear_main_fix_proof_unavailable(ticket)
            return "ci-pending"
        if not result.observation_complete:
            if _all_required_globs_present(result.checks, required):
                self._handle_main_fix_proof_read_error(
                    ticket,
                    head,
                    branch,
                    detail=result.workflow_runs_error or "CI check observation incomplete",
                )
            return "ci-pending"
        verdict = ci_required(result, required)
        if verdict.status == "failure":
            self._clear_main_fix_proof_unavailable(ticket)
            return verdict, None
        if verdict.status == "success":
            if result.status != "success":
                self._clear_main_fix_proof_unavailable(ticket)
                return "ci-pending"
            base_branch = ticket.pr_base or ticket.factory.base_branch
            base = self._base_checks_for(ticket.repo, base_branch)
            if base is None:
                base_error = self._base_checks_errors.get((ticket.repo.lower(), base_branch))
                if base_error is not None:
                    self._handle_main_fix_proof_read_error(
                        ticket, head, branch, detail=f"base checks read failed ({base_error})"
                    )
                else:
                    self._clear_main_fix_proof_unavailable(ticket)
                return "ci-pending"
            inspection = _inspect_required_proof_rows(result, required, base)
            if inspection.rows is not None:
                self._clear_main_fix_proof_unavailable(ticket)
                return result, inspection.rows
            if inspection.in_flight:
                self._clear_main_fix_proof_unavailable(ticket)
                return "ci-pending"
            if inspection.status_unknown:
                self._handle_main_fix_proof_read_error(
                    ticket,
                    head,
                    branch,
                    detail=result.workflow_runs_error or "workflow run status unreadable",
                )
                return "ci-pending"
            self._clear_main_fix_proof_read_error(ticket, head)
            self._expose_terminal_incomplete_proof(
                ticket,
                head,
                branch,
                required,
                base_branch=base_branch,
                incomplete_reason=inspection.incomplete_reason,
                missing_base=inspection.missing_base,
            )
            return "ci-pending"
        missing_globs = tuple(
            glob for glob in required if f"{glob} (not reported)" in verdict.pending
        )
        if missing_globs:
            self._dispatch_main_fix_proof(ticket, head, branch, missing_globs)
        elif (
            not _has_running_required_shard(result, required)
            and not result.pending
            and any(f"{glob} (no success)" in verdict.pending for glob in required)
        ):
            if _has_in_flight_required_run(result, required):
                self._clear_main_fix_proof_unavailable(ticket)
                return "ci-pending"
            if _has_unknown_required_run(result, required):
                self._handle_main_fix_proof_read_error(
                    ticket,
                    head,
                    branch,
                    detail=result.workflow_runs_error or "workflow run status unreadable",
                )
                return "ci-pending"
            base_branch = ticket.pr_base or ticket.factory.base_branch
            base = self._base_checks_for(ticket.repo, base_branch)
            if base is not None:
                inspection = _inspect_required_proof_rows(result, required, base)
                incomplete_reason, missing_base = (
                    inspection.incomplete_reason,
                    inspection.missing_base,
                )
            else:
                incomplete_reason, missing_base = None, ()
            self._clear_main_fix_proof_read_error(ticket, head)
            self._expose_terminal_incomplete_proof(
                ticket,
                head,
                branch,
                required,
                base_branch=base_branch,
                incomplete_reason=incomplete_reason or _summarize_non_success_rows(result, required),
                missing_base=missing_base,
            )
        else:
            self._clear_main_fix_proof_unavailable(ticket)
        return "ci-pending"

    def _main_fix_proof_rows(
        self, ticket: TrackedTicket, required: tuple[str, ...], result: CIResult
    ) -> tuple[CheckRow, ...] | None:
        base_branch = ticket.pr_base or ticket.factory.base_branch
        base = self._base_checks_for(ticket.repo, base_branch)
        if base is None:
            return None
        return _select_required_proof_rows(result, required, base)

    def _dispatch_main_fix_proof(
        self,
        ticket: TrackedTicket,
        head: str,
        branch: str,
        globs: tuple[str, ...],
    ) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            existing = connection.execute(
                """
                SELECT outcome, run_ids, requested_at, detail FROM ci_fresh_runs
                WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                """,
                (*key, head, MAIN_FIX_PROOF_TRIGGER),
            ).fetchone()
        if existing is not None:
            self._clear_main_fix_proof_read_error(ticket, head)
            outcome = str(existing["outcome"])
            requested_at = float(existing["requested_at"])
            if outcome in ("unavailable", "refused") or (
                outcome in ("dispatching", "requested", "ambiguous", "moved")
                and self.queue.now() - requested_at >= CI_SILENT_SECONDS
            ):
                text = _main_fix_proof_unavailable_detail(
                    outcome,
                    branch=branch,
                    head=head,
                    globs=globs,
                    run_ids_raw=existing["run_ids"],
                    requested_at=requested_at,
                    detail=existing["detail"],
                )
                self._expose_main_fix_proof_unavailable(ticket, head, text)
            else:
                self._clear_main_fix_proof_unavailable(ticket)
            return
        if self.ci_proof_workflow is None or self.ci_dispatch is None:
            self._clear_main_fix_proof_unavailable(ticket)
            return
        base_branch = ticket.pr_base or ticket.factory.base_branch
        base = self._base_checks_for(ticket.repo, base_branch)
        if base is None:
            base_error = self._base_checks_errors.get((ticket.repo.lower(), base_branch))
            if base_error is not None:
                self._handle_main_fix_proof_read_error(
                    ticket, head, branch, detail=f"base checks read failed ({base_error})"
                )
            else:
                self._clear_main_fix_proof_unavailable(ticket)
            return
        matching_run_ids = list(
            dict.fromkeys(
                check.run_id
                for check in base.values()
                if check.run_id and any(fnmatchcase(check.name, glob) for glob in globs)
            )
        )
        workflows: dict[int, str] = {}
        unavailable_detail: str | None = None
        if not matching_run_ids:
            unavailable_detail = f"no {base_branch} run matching {', '.join(globs)}"
        else:
            for run_id in matching_run_ids:
                try:
                    wf_id, wf_path = self.ci_proof_workflow(ticket.repo, run_id)
                except Exception as exc:
                    if _is_transient_proof_error(exc):
                        refusal = _safe_refusal(exc)[0]
                        if self.log is not None:
                            self.log(
                                f"main-fix proof: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                                f"workflow lookup failed ({refusal}); will retry"
                            )
                        self._handle_main_fix_proof_read_error(
                            ticket, head, branch, detail=f"proof workflow lookup failed ({refusal})"
                        )
                        return
                    unavailable_detail = _safe_refusal(exc)[0]
                    break
                workflows[wf_id] = wf_path
            if unavailable_detail is None and len(workflows) != 1:
                unavailable_detail = f"expected 1 proof workflow, got {len(workflows)}"
        if unavailable_detail is not None:
            self._clear_main_fix_proof_read_error(ticket, head)
            requested_at = self.queue.now()
            run_ids_raw = json.dumps(matching_run_ids)
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO ci_fresh_runs
                        (repo, ticket_id, head, trigger, outcome, run_ids, requested_at, detail)
                    VALUES (?, ?, ?, ?, 'unavailable', ?, ?, ?)
                    """,
                    (
                        *key,
                        head,
                        MAIN_FIX_PROOF_TRIGGER,
                        run_ids_raw,
                        requested_at,
                        unavailable_detail,
                    ),
                )
            if self.log is not None:
                self.log(
                    f"main-fix proof: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                    f"unavailable ({unavailable_detail}); holding pending"
                )
            text = _main_fix_proof_unavailable_detail(
                "unavailable",
                branch=branch,
                head=head,
                globs=globs,
                run_ids_raw=run_ids_raw,
                requested_at=requested_at,
                detail=unavailable_detail,
            )
            self._expose_main_fix_proof_unavailable(ticket, head, text)
            return
        [(workflow_id, workflow_path)] = workflows.items()
        payload = json.dumps({"path": workflow_path, "workflow_id": workflow_id}, sort_keys=True)
        requested_at = self.queue.now()
        with self._connect() as connection:
            inserted = connection.execute(
                """
                INSERT OR IGNORE INTO ci_fresh_runs
                    (repo, ticket_id, head, trigger, outcome, run_ids, requested_at, detail)
                VALUES (?, ?, ?, ?, 'dispatching', ?, ?, NULL)
                """,
                (*key, head, MAIN_FIX_PROOF_TRIGGER, payload, requested_at),
            ).rowcount
        if not inserted:
            return
        retry_before_post = False
        detail: str | None = None
        outcome = "refused"
        try:
            with self.write_scope(ticket.repo, ticket.ticket_id, body=ticket.pr_body):
                outcome = self.ci_dispatch(ticket.repo, workflow_id, branch, head)
            if outcome not in ("requested", "ambiguous", "moved"):
                detail = f"unexpected dispatch outcome: {outcome!r}"
                outcome = "refused"
        except ForeignTicketError:
            self._forget_dispatching(key, head)
            raise
        except Exception as exc:
            detail = _safe_refusal(exc)[0]
            if getattr(exc, "write_confirmed", True) is False and _is_transient_proof_error(exc):
                retry_before_post = True
            else:
                outcome = "refused"
        if retry_before_post:
            self._forget_dispatching(key, head)
            if self.log is not None:
                self.log(
                    f"main-fix proof: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                    f"pre-dispatch read failed ({detail}); will retry"
                )
            self._handle_main_fix_proof_read_error(
                ticket,
                head,
                branch,
                detail=f"pre-dispatch read failed ({detail or 'transient error'})",
            )
            return
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE ci_fresh_runs
                SET outcome = ?, detail = ?
                WHERE repo = ? AND ticket_id = ? AND head = ? AND trigger = ?
                """,
                (outcome, detail, *key, head, MAIN_FIX_PROOF_TRIGGER),
            )
        if self.log is not None:
            suffix = f" ({detail})" if detail else ""
            self.log(
                f"main-fix proof: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                f"workflow {workflow_id} ({workflow_path}) on {branch}: {outcome}{suffix}"
            )
        if outcome == "refused":
            self._clear_main_fix_proof_read_error(ticket, head)
            text = _main_fix_proof_unavailable_detail(
                outcome,
                branch=branch,
                head=head,
                globs=globs,
                run_ids_raw=payload,
                requested_at=requested_at,
                detail=detail,
            )
            self._expose_main_fix_proof_unavailable(ticket, head, text)
        else:
            self._clear_main_fix_proof_unavailable(ticket)

    def _post_main_fix_proof_evidence(
        self, ticket: TrackedTicket, head: str, proof_rows: tuple[CheckRow, ...]
    ) -> bool:
        body, marker = _main_fix_proof_comment(ticket.repo, head, proof_rows)
        try:
            self._review_actions(ticket).comment_once(ticket, body, marker)
        except Exception as exc:
            if self.log is not None:
                self.log(
                    f"main-fix proof evidence: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                    f"comment failed ({_safe_refusal(exc)[0]}); holding pending"
                )
            return False
        return True

    def _flag_refused(self, ticket: TrackedTicket, head: str, text: str) -> None:
        self.flag_attention(ticket.repo, ticket.ticket_id, CI_RERUN_REFUSED, text)
        source = self._latest_trusted_comment(ticket)
        if source is not None:
            self.wake_grok_once(
                ticket, reason=CI_RERUN_REFUSED, head=head, source_comment_id=source.id, detail=text
            )

    def _charge_unannounced_red(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        head = ticket.current_head
        result = ticket.ci.get(head) if head is not None else None
        if head is None or result is None or result.status != "failure":
            return
        current_state = self._review_context(ticket)[0]
        if current_state not in _AFTER_BUILD_STATES or self._is_stuck(ticket):
            return
        if self._handed_off_by_max(*key):
            return
        if self._names_head(ticket, head, ("ready", "verdict")):
            return
        with self._connect() as connection:
            charged = connection.execute(
                "SELECT 1 FROM ci_events WHERE repo = ? AND ticket_id = ? AND head = ?",
                (*key, head),
            ).fetchone()
            updating = connection.execute(
                """
                SELECT 1 FROM ticket_state
                WHERE repo = ? AND ticket_id = ? AND update_from_head IS NOT NULL
                """,
                key,
            ).fetchone()
            if charged or updating or _harness_job_active(connection, key):
                return
        source = self._latest_trusted_comment(ticket)
        if source is None:
            return
        settled = self._settled_red(ticket, source, head, result)
        if isinstance(settled, str):
            return
        result = settled
        _status, count = self._record_ci_result(ticket, head, "failure")
        if self._mark_stuck_on_third_red(ticket, source, head, count):
            outcome = "stuck-ci-red-3"
        else:
            generation = self._generation(ticket.repo, ticket.ticket_id)
            self._queue_ci_fix(
                ticket,
                source,
                head,
                result,
                self._completed_round(ticket),
                generation,
                dedupe_key=self._ci_fix_dedupe_key(ticket, head, generation),
                workflow_state="awaiting-ok" if current_state == "awaiting-ok" else "fixing",
            )
            outcome = "CI fix queued"
        if self.log is not None:
            self.log(
                f"unannounced red: {ticket.repo}#{ticket.ticket_id} at {head[:12]} "
                f"with no ready or verdict on it: {outcome}"
            )

    def _resume_unannounced_review(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        head = ticket.current_head
        state, completed = self._review_context(ticket)
        if head is None or state not in _UNANNOUNCED_GREEN_STATES or state == "review":
            return
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT review.id, review.head, review.detail, review.created_at
                FROM jobs AS review
                WHERE lower(review.repo) = ? AND review.ticket_id = ?
                  AND review.action = 'review'
                  AND review.state IN ('queued', 'running', 'done')
                  AND NOT EXISTS (
                      SELECT 1 FROM ticket_transitions
                      WHERE repo = ? AND ticket_id = ? AND at >= review.created_at
                  )
                """,
                key * 2,
            ).fetchall()
            matched = [
                row
                for row in rows
                if _matching_head(str(row["head"] or ""), head)
                and _detail_field(row["detail"], "source") == _UNANNOUNCED_GREEN_SOURCE
                and _detail_round_number(row["detail"]) == completed + 1
            ]
            if not matched:
                return
            harness_jobs = connection.execute(
                f"""
                SELECT id, action, detail, created_at FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
                """,
                key,
            ).fetchall()
        non_report = [
            job
            for job in harness_jobs
            if not _is_report_evidence_job(str(job["action"]), job["detail"])
        ]
        if any(
            not any(
                other["id"] != row["id"] and other["created_at"] >= row["created_at"]
                for other in non_report
            )
            for row in matched
        ):
            self._set_workflow_state(ticket, "review")

    def _review_unannounced_green(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._polled.get(key, ticket)
        head = ticket.current_head
        result = ticket.ci.get(head) if head is not None else None
        if head is None or result is None:
            return
        state, completed = self._review_context(ticket)
        queued = state in _QUEUED_STATES
        if state not in _UNANNOUNCED_GREEN_STATES and not queued:
            return
        # A review state the queue exit left keeps the queue's rules until its
        # review is queued, so an exit between the two still gets that review.
        exited = None if queued else self._uncovered_exit_at(ticket, state)
        pending = queued or exited is not None
        # A queued new patch passes the same CI gate as a ready, so a base CI
        # never runs on (not-run) clears it without recording a green (#615).
        cleared = ("success", "not-run") if pending else ("success",)
        if result.status not in cleared or self._is_stuck(ticket):
            return
        # In the queue only a comment still waiting on T2 covers this head;
        # handled ones either queued work the job checks below see, or none.
        if self._named_head_comment(ticket, head, ("ready", "verdict"), pending_only=pending):
            return
        since = float(self._queue_row(ticket)["approved_at"] or 0) if queued else exited or 0.0
        with self._connect() as connection:
            held = connection.execute(
                """
                SELECT 1 FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                  AND (paused_action IS NOT NULL OR update_from_head IS NOT NULL)
                """,
                key,
            ).fetchone()
            jobs = connection.execute(
                """
                SELECT action, head, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action IN ('build', 'review')
                  AND created_at >= ?
                """,
                (*key, since),
            ).fetchall()
            unreconciled_builders = connection.execute(
                """
                SELECT action, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action IN ('build', 'fix')
                  AND state = 'failed' AND failure_handled = 0
                """,
                key,
            ).fetchall()
            active = _harness_job_active(connection, key)
        if held or any(
            not _is_report_evidence_job(str(row["action"]), row["detail"])
            for row in unreconciled_builders
        ):
            return
        reviews = [
            row
            for row in jobs
            if row["action"] == "review"
            and not _is_report_evidence_job(str(row["action"]), row["detail"])
            and _matching_head(str(row["head"] or ""), head)
        ]
        if reviews:
            return
        if active or any(
            row["action"] == "build"
            and _matching_head(str(_detail_field(row["detail"], "start_head") or ""), head)
            for row in jobs
        ):
            return
        if self._open_job_at(ticket, head):
            return
        approved = self._uncovered_queue_head(ticket, head) if queued else None
        if queued:
            if approved is None:
                return
            completed = self._shipped_round(ticket, completed)
        source = self._latest_trusted_comment(ticket, kinds=("ready", "go"))
        if source is None:
            return
        proved = self._main_fix_proof(ticket, head, result)
        if isinstance(proved, str):
            return
        result, proof_rows = proved
        if result is None or result.status not in cleared:
            return
        if self.feeder is not None:
            base = self.feeder.review_base_unless_stacked(
                ticket, head, recover=partial(self._queue_port_recovery, ticket, head)
            )
            if base is None:
                return
            ticket = replace(ticket, factory=replace(ticket.factory, base_branch=base))
        review_round = completed + 1
        cap = self._effective_cap(ticket)
        if review_round > cap:
            detail = (
                f"head {head[:12]} was pushed with no ready and went green past the "
                "review cap; nothing was queued"
            )
            if approved is not None:
                detail = (
                    f"head {head[:12]} is a new patch the approval at {approved[:12]} does "
                    f"not cover, and review round {review_round} is past the cap "
                    f"({completed}/{cap} rounds); it leaves the merge queue"
                )
            # Notice and wake land before the queue exit, so a crash between
            # them repeats this pass instead of leaving a silent capped stop.
            if not self._cap_noticed(ticket, head):
                with self._connect() as connection:
                    self._flag_attention_once(
                        connection, ticket.repo, ticket.ticket_id, UNANNOUNCED_AFTER_CAP, detail
                    )
            self.wake_grok_once(
                ticket,
                reason="capped",
                source_comment_id=source.id,
                head=head,
                once_key=f"unannounced:{head}",
                detail=self._project_wake_detail(ticket, detail),
            )
            if approved is not None and not self._leave_queue_uncovered(
                ticket, "capped", approved, completed
            ):
                return
            outcome = f"review round {review_round} is past the cap; flagged"
        else:
            try:
                self._require_cross_family_review(ticket, source.id)
            except RouteError as error:
                self._reject_route(ticket, error)
                return
            if proof_rows is not None and not self._post_main_fix_proof_evidence(
                ticket, head, proof_rows
            ):
                return
            if approved is not None and not self._leave_queue_uncovered(
                ticket, "review", approved, completed
            ):
                return
            if result.status == "success":
                self._record_ci_result(ticket, head, "success")
            self._queue_review(
                ticket,
                source,
                head=head,
                generation=self._generation(ticket.repo, ticket.ticket_id),
                source=_UNANNOUNCED_GREEN_SOURCE,
            )
            self._set_workflow_state(ticket, "review")
            outcome = f"review round {review_round} queued"
        if self.log is not None:
            self.log(
                f"unannounced green: {ticket.repo}#{ticket.ticket_id} at {head[:12]}: {outcome}"
            )

    def _latest_trusted_comment(
        self, ticket: TrackedTicket, kinds: tuple[str, ...] | None = None
    ) -> Comment | None:
        for comment in sorted(ticket.comments, key=_comment_order, reverse=True):
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if kinds is not None and fields["kind"] not in kinds:
                continue
            outcome = self._handled_outcome(ticket, comment.id)
            if self._trusted_session(ticket, comment, fields) and not (
                outcome or ""
            ).startswith("rejected-"):
                return comment
        return None

    def _review_after_green_rerun(self, ticket: TrackedTicket) -> None:
        ticket = self._polled.get((ticket.repo.lower(), ticket.ticket_id), ticket)
        head = ticket.current_head
        result = ticket.ci.get(head) if head is not None else None
        if result is None or result.status != "success" or self._is_stuck(ticket):
            return
        state = self._review_context(ticket)[0]
        if state not in TERMINAL_STATES and self._main_fix_proof_ready(ticket, result):
            with self._connect() as connection:
                failed = connection.execute(
                    """
                    SELECT 1 FROM ci_events
                    WHERE repo = ? AND ticket_id = ? AND head = ? AND status = 'failure'
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, head),
                ).fetchone()
            if failed is not None:
                self._record_ci_result(ticket, head, "success")
        if state not in _RERUN_STATES:
            return
        latest = self._latest_ready_at(ticket, head)
        if latest is None or self._open_job_at(ticket, head):
            return
        comment, fields = latest
        handled, outcome = self._t2(ticket, comment, fields)
        if not handled:
            return
        self._rehandle(ticket, comment.id, outcome)
        if self.log is not None:
            self.log(
                f"green rerun at {head[:12]}: ready {comment.id} {outcome} "
                f"({ticket.repo}#{ticket.ticket_id})"
            )

    def _latest_ready_at(
        self, ticket: TrackedTicket, head: str
    ) -> tuple[Comment, dict[str, str]] | None:
        for comment in sorted(ticket.comments, key=_comment_order, reverse=True):
            if comment.edited_at is not None:
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if fields["kind"] != "ready" or _matching_head(fields["head"], head) is None:
                continue
            outcome = self._handled_outcome(ticket, comment.id)
            if outcome is None or outcome.startswith("rejected-"):
                continue
            return (comment, fields) if outcome in _CI_RED_READY else None
        return None

    def _open_job_at(self, ticket: TrackedTicket, head: str) -> bool:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT action, head, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action IN ('review', 'fix')
                  AND (state IN ('queued', 'running') OR (state = 'failed' AND failure_handled = 0))
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        return any(
            not _is_report_evidence_job(str(row["action"]), row["detail"])
            and _matching_head(str(row["head"] or ""), head) is not None
            for row in rows
        )

    def _mark_stuck_on_third_red(
        self, ticket: TrackedTicket, comment: Comment, head: str, count: int,
        *, accepted_ready: bool = False,
    ) -> bool:
        if count < 3:
            return False
        self._mark_stuck_and_wake(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            source_comment_id=comment.id,
            timeout_seconds=ticket.job_timeout_minutes * 60,
            reason="ci-red-3",
            accepted_ready=ticket if accepted_ready else None,
            detail=self._project_wake_detail(
                ticket,
                f"CI failed three times in a row; latest head {head}",
            ),
        )
        return True

    def _queue_ci_fix(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        result: CIResult,
        review_round: int,
        generation: int,
        *,
        dedupe_key: str,
        workflow_state: str = "fixing",
        accepted_ready: bool = False,
    ) -> None:
        self._enqueue_or_flag(
            ticket,
            comment,
            JobRequest(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                action="fix",
                recipient=ticket.factory.builder_harness,
                source_comment_id=comment.id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                generation=generation,
                head=head,
                detail=self._job_detail(
                    ticket,
                    action="fix",
                    head=head,
                    round_number=review_round + 1,
                    instruction=result.log or f"CI failed on {head}",
                    workflow_state=workflow_state,
                ),
            ),
            dedupe_key=dedupe_key,
            ci=self._ci_fix_evidence(ticket.repo, result, dedupe_key),
            accepted_ready=accepted_ready,
        )

    def _ci_fix_evidence(
        self, repo: str, result: CIResult, dedupe_key: str
    ) -> CIEvidence | None:
        """Runs outside the enqueue's transaction, so no network read holds the DB lock."""
        from lib.evidence.ci import ci_evidence

        with self._connect() as connection:
            held = connection.execute(
                "SELECT 1 FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
        if held is not None:
            return None
        return ci_evidence(failed=failed_checks(result), logs=self._failed_job_logs(repo, result))

    def _failed_job_logs(self, repo: str, result: CIResult) -> dict[str, str | None]:
        return self._job_logs(repo, failed_checks(result))

    def _job_logs(self, repo: str, failed: Sequence[FailedCheck]) -> dict[str, str | None]:
        from lib.evidence.ci import run_logs_by_job

        logs: dict[str, str | None] = {}
        if self.ci_logs is None:
            return logs
        for run_id in dict.fromkeys(check.run_id for check in failed if check.run_id is not None):
            checks = [check for check in failed if check.run_id == run_id]
            key = (repo.lower(), run_id, tuple(check.job_id for check in checks))
            run_logs = self._ci_log_reads.get(key, {})
            if key not in self._ci_log_reads and key not in self._ci_log_failures:
                try:
                    run_logs = self._ci_log_reads[key] = self.ci_logs(repo, run_id)
                except Exception as exc:
                    self._ci_log_failures.add(key)
                    if self.log is not None:
                        self.log(f"ci log: {repo} run {run_id} unavailable: {type(exc).__name__}")
                if len(self._ci_log_reads) > _CI_LOG_READS:
                    del self._ci_log_reads[next(iter(self._ci_log_reads))]
            by_job = run_logs_by_job(run_logs, checks)
            for check in checks:
                if check.job_id is not None:
                    logs[check.job_id] = (
                        by_job[check.job_id] if check.job_id in by_job else self._job_log(repo, check.job_id)
                    )
        return logs

    def _job_log(self, repo: str, job_id: str) -> str | None:
        key = (repo.lower(), job_id)
        if self.ci_job_log is None or key in self._ci_job_log_failures:
            return None
        if key in self._ci_job_log_reads:
            return self._ci_job_log_reads[key]
        try:
            log = self._ci_job_log_reads[key] = self.ci_job_log(repo, job_id)
        except Exception as exc:
            self._ci_job_log_failures.add(key)
            if self.log is not None:
                self.log(f"ci log: {repo} job {job_id} unavailable: {type(exc).__name__}")
            return None
        if len(self._ci_job_log_reads) > _CI_LOG_READS:
            del self._ci_job_log_reads[next(iter(self._ci_job_log_reads))]
        return log

    def _base_checks_for(self, repo: str, base: str) -> Mapping[str, BaseCheck] | None:
        key = (repo.lower(), base)
        if key not in self._base_checks:
            self._base_checks[key] = None
            if self.ci_base_checks is not None:
                try:
                    self._base_checks[key] = self.ci_base_checks(repo, base)
                    self._base_checks_errors.pop(key, None)
                except Exception as exc:
                    self._base_checks_errors[key] = _safe_refusal(exc)[0]
                    if self.log is not None:
                        self.log(f"ci base: {repo} {base} unavailable: {type(exc).__name__}")
        return self._base_checks[key]

    def _unlogged_job_steps(
        self, repo: str, result: CIResult, logs: Mapping[str, str | None]
    ) -> dict[str, int | None]:
        steps: dict[str, int | None] = {}
        if self.ci_runs is None:
            return steps
        unlogged: dict[str, list[str]] = {}
        for check in failed_checks(result):
            if (
                check.cause != "infra"
                and check.run_id is not None
                and check.job_id is not None
                and logs.get(check.job_id) is None
            ):
                unlogged.setdefault(check.run_id, []).append(check.job_id)
        for run_id, job_ids in unlogged.items():
            key = (repo.lower(), run_id, tuple(job_ids))
            if key not in self._ci_step_reads and key not in self._ci_step_failures:
                try:
                    self._ci_step_reads[key] = {
                        job.job_id: job.steps for job in self.ci_runs(repo, run_id)
                    }
                except Exception as exc:
                    self._ci_step_failures.add(key)
                    if self.log is not None:
                        self.log(f"ci jobs: {repo} run {run_id} unavailable: {type(exc).__name__}")
                if len(self._ci_step_reads) > _CI_LOG_READS:
                    del self._ci_step_reads[next(iter(self._ci_step_reads))]
            steps.update(self._ci_step_reads.get(key, {}))
        return steps

    def _reenter_after_handoff(
        self, ticket: TrackedTicket, approved_round: int, *, after: str = "handoff"
    ) -> bool:
        """#108: a trusted ready after handoff re-enters review. The approved
        round counts as completed, so the next review is approved_round + 1.
        A merge-queue ticket (#130) leaves the queue the same way, and a
        rebased head (#1408) from fixing. False when the ticket left those
        states meanwhile."""
        states = _REENTERS_FROM[after]
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                f"""
                UPDATE ticket_state
                SET review_round = ?, approved_head = NULL, approved_at = NULL,
                    approve_comment_id = NULL, update_failures = 0,
                    update_from_head = NULL
                WHERE repo = ? AND ticket_id = ?
                  AND workflow_state IN ({", ".join("?" for _ in states)})
                """,
                (approved_round, ticket.repo.lower(), ticket.ticket_id, *states),
            ).rowcount
            connection.commit()
        if changed == 1 and self.log is not None:
            self.log(
                f"re-entry: {ticket.repo}#{ticket.ticket_id} after {after}, "
                f"next review round {approved_round + 1}"
            )
        return changed == 1

    def _port_running(self, ticket: TrackedTicket, head: str) -> bool:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            step = newest_rebase(connection, key)
            return (
                step is not None
                and step.port is True
                and _matching_head(head, step.from_head) is not None
                and _harness_job_active(connection, key)
            )

    def _reviewed_rebase(self, ticket: TrackedTicket) -> RebaseStep | None:
        with self._connect() as connection:
            rebase = newest_rebase(connection, (ticket.repo.lower(), ticket.ticket_id))
        if rebase is None or rebase.port:
            return None
        reviewed = self._latest_review_head(ticket)
        if reviewed is None or _matching_head(rebase.from_head, reviewed) is None:
            return None
        return rebase

    def _rebase_noop(self, ticket: TrackedTicket, rebase: RebaseStep) -> tuple[bool, str]:
        self._write_state_label(ticket, rebase.from_state)
        with self._connect() as connection:
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                rebase.from_state,
                source="rebase-noop",
                at=self.queue.now(),
                also=rebase.approval(),
            )
            self._capture_upkeep(connection, ticket, ticket.current_head, merged=False)
            if (
                rebase.from_state == "handed-off"
                and rebase.handoff_approve_comment_id is not None
                and rebase.handoff_approved_head is not None
            ):
                record_handoff_approval(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    rebase.handoff_approve_comment_id,
                    rebase.handoff_approved_head,
                    rebase.handoff_review_round
                    if rebase.handoff_review_round is not None
                    else rebase.review_round,
                )
            connection.commit()
        return True, "rebase-noop"

    def _restart_ci(self, ticket: TrackedTicket, head: str, *, silence_restart: bool = False) -> None:
        with self._connect() as connection:
            phase = ci_restart_phase(connection, ticket, head)
            record = own_close_at_head(connection, ticket)
            same_head = _matching_head(head, ticket.current_head) is not None
        if phase == "reopened" or (
            same_head and record is not None and record[0] == "reopened"
        ):
            with self._connect() as connection:
                preserve_finished_own_close(
                    connection, ticket.repo, ticket.ticket_id, self.queue.now()
                )
                connection.commit()
            return
        if phase == "closed" and self._open_pull_confirmed(ticket, head):
            with self._connect() as connection:
                record_own_close(connection, ticket, head, "reopened", self.queue.now())
            return
        if phase != "closed":
            with self._connect() as connection:
                claimed = record_own_close(
                    connection, ticket, head, "closing", self.queue.now(), silence_restart=silence_restart
                )
            if not claimed:
                self._release_superseded_closing(ticket)
                return
        actions = self._review_actions(ticket)
        if phase != "closed":
            with self._connect() as connection:
                clear_restart_landed(connection, ticket, head)
            try:
                actions.close_pull(ticket)
            except Exception:
                if self._open_pull_confirmed(ticket, head):
                    with self._connect() as connection:
                        note_close_missed(connection, ticket, head)
                raise
            with self._connect() as connection:
                mark_ci_restart_closed(connection, ticket, head)
        actions.reopen(ticket)
        with self._connect() as connection:
            record_own_close(connection, ticket, head, "reopened", self.queue.now())
        if phase != "closed" and self.log is not None:
            self.log(
                f"restarted CI: {ticket.repo}#{ticket.ticket_id} closed and reopened at {head[:12]}"
            )

    def _verdict_after(
        self,
        ticket: TrackedTicket,
        ready: Comment,
        head: str,
        review_round: int,
        *,
        reentry: bool = False,
    ) -> set[int]:
        """The rounds of trusted reviewer verdicts for head, posted after the
        ready, that are the first for their round (#71).

        A verdict whose round already had one at or before the ready (a late
        duplicate) answered an earlier ready. One with no round, a round
        above the cap, or a round past the one this ready asks for answers
        none: T3 and T4 act on no such verdict. Nor does one for a completed
        round that T3 did not act on: another verdict closed that round.
        A verdict for the next round answers it only if T3 or T4 could act
        on it once T2 moves the ticket to review: not BLOCKED, not while the
        ticket is in a state other than none, questions, review or
        awaiting-ok, not an APPROVE for a head other than the last reviewed
        one, not one they already handled without acting, and not one behind
        a question pause from the ready on.

        With #108, review_round is the last completed round (the approved
        round for a ready that re-enters review after handoff, which T2 moves
        to review), so this ready would start review_round + 1. A verdict for
        that round answers this ready only once that round's review job for
        head is recorded; on a thread read whole with none (an empty DB) it
        is the verdict of the review this ready starts, which _enqueue_step
        records as answered (answered-review, no claimable job) so that
        verdict can then act.
        """
        next_round = review_round + 1
        last_round = min(
            self._effective_cap(ticket),
            next_round
            if self._has_review_job(ticket, head, next_round)
            else review_round,
        )
        actable = self._review_context(ticket)[0] in (
            None, "questions", "review", "awaiting-ok"
        ) or reentry
        review_head = self._latest_review_head(ticket)
        approvable = (
            review_head is not None and _matching_head(head, review_head) is not None
        )
        with self._connect() as connection:
            handled = {
                str(row["comment_id"]): str(row["outcome"])
                for row in connection.execute(
                    """
                    SELECT comment_id, outcome FROM handled_comments
                    WHERE repo = ? AND ticket_id = ?
                    """,
                    (ticket.repo.lower(), ticket.ticket_id),
                )
            }
            round_closers = {
                str(row["comment_id"])
                for row in connection.execute(
                    """
                    SELECT comment_id FROM review_events
                    WHERE repo = ? AND ticket_id = ?
                    AND outcome IN ('queued-review-fix', 'capped-review')
                    """,
                    (ticket.repo.lower(), ticket.ticket_id),
                )
            }
        before: set[tuple[int, bool]] = set()
        after: set[tuple[int, bool]] = set()
        for item in ticket.comments:
            try:
                fields = parse_comment(item.body).as_dict()
            except HandoffError:
                continue
            if _is_evidence_check_approve(fields) or _is_nonblocking_evidence_verdict(ticket, fields):
                continue
            round_number = _round_number(fields.get("round"))
            if (
                round_number is not None
                and round_number <= last_round
                and (
                    item.id in round_closers
                    if round_number <= review_round
                    else actable
                    and (item.id not in handled or _acted_verdict(handled[item.id]))
                    and (approvable or fields.get("verdict") != "APPROVE")
                    and not self._paused_between(ticket, ready, item)
                )
                and fields.get("kind") == "verdict"
                and fields.get("verdict") in ("REVISE", "APPROVE")
                and self._counted_verdict(ticket, item, fields)
                and _matching_head(fields.get("head") or "", head) is not None
            ):
                key = (round_number, fields.get("check") == "qa-evidence")
                if _comment_order(item) <= _comment_order(ready):
                    before.add(key)
                else:
                    after.add(key)
        return {round_number for round_number, _ in after - before}

    def _pending_evidence_revise(
        self,
        ticket: TrackedTicket,
        ready: Comment,
        head: str,
        review_round: int,
    ) -> bool:
        if ticket.factory.qa is None or ticket.factory.qa.gate != "block":
            return False
        state, _ = self._review_context(ticket)
        if state not in APPROVE_ROUND_STATES:
            return False
        next_round = review_round + 1
        if self._over_cap(ticket, next_round):
            return False
        for item in ticket.comments:
            if (
                _comment_order(item) <= _comment_order(ready)
                or item.edited_at is not None
                or self._is_handled(ticket, item.id)
            ):
                continue
            try:
                fields = parse_comment(item.body).as_dict()
            except HandoffError:
                continue
            if (
                fields.get("kind") == "verdict"
                and fields.get("verdict") == "REVISE"
                and fields.get("check") == "qa-evidence"
                and _round_number(fields.get("round")) == next_round
                and _matching_head(fields.get("head") or "", head) is not None
                and self._counted_verdict(ticket, item, fields)
            ):
                return True
        return False

    def _paused_for_qa_at(self, ticket: TrackedTicket, head: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT paused_action, paused_evidence_state, paused_head FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return (
            row is not None
            and (row["paused_action"] == "qa" or row["paused_evidence_state"] is not None)
            and _matching_head(str(row["paused_head"] or ""), head) is not None
        )

    def _verdict_behind_question(
        self,
        ticket: TrackedTicket,
        ready: Comment,
        head: str,
        review_round: int,
    ) -> bool:
        """Whether T5 holds a review of head at waiting-max and a trusted
        REVISE or APPROVE for head and a round past review_round follows the
        ready.

        _verdict_after skips that verdict, but the review this ready would
        queue takes it as answered (_answered_by), so T2 would clear the
        pause and T3 or T4 would act on it with no trusted answer. Max's
        answer resumes the paused review instead (Codex PR #112 r9 F1)."""
        with self._connect() as connection:
            paused = connection.execute(
                """
                SELECT paused_action, paused_head FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if (
            paused is None
            or paused["paused_action"] != "review"
            or _matching_head(str(paused["paused_head"] or ""), head) is None
        ):
            return False
        for item in ticket.comments:
            if _comment_order(item) <= _comment_order(ready):
                continue
            try:
                fields = parse_comment(item.body).as_dict()
            except HandoffError:
                continue
            if _is_evidence_check_approve(fields) or _is_nonblocking_evidence_verdict(ticket, fields):
                continue
            round_number = _round_number(fields.get("round"))
            if (
                round_number is not None
                and round_number > review_round
                and fields.get("kind") == "verdict"
                and fields.get("verdict") in ("REVISE", "APPROVE")
                and self._counted_verdict(ticket, item, fields)
                and _matching_head(fields.get("head") or "", head) is not None
            ):
                return True
        return False

    def _paused_between(
        self, ticket: TrackedTicket, ready: Comment, verdict: Comment
    ) -> bool:
        """Whether T5 holds the ticket at waiting-max at any point from ready
        to verdict. With the ready unreviewed, answers resume clarify, not
        review, so T3 and T4 act on no such verdict (#112 r7, r8)."""
        start, end = _comment_order(ready), _comment_order(verdict)
        waiting = held = False
        for item in sorted(ticket.comments, key=_comment_order):
            order = _comment_order(item)
            if order >= end:
                break
            held = held or (waiting and order >= start)
            try:
                handoff = parse_comment(item.body)
            except HandoffError:
                continue
            fields = handoff.as_dict()
            if fields.get("kind") == "questions":
                waiting = waiting or (
                    self._trusted_session(ticket, item, fields)
                    and (
                        fields.get("state") == "waiting-max"
                        or (
                            fields.get("role") != "orchestrator"
                            and _has_questions(handoff.body)
                        )
                    )
                )
            elif fields.get("kind") == "answers" and self._trusted(
                ticket, item, fields, "grok-bot", role="orchestrator"
            ):
                waiting = False
        return held or waiting

    def _queue_review(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        *,
        head: str,
        generation: int,
        detail: str | None = None,
        update: UpdateScope | None = None,
        source: str | None = None,
        retarget: RebaseStep | None = None,
        delta: RetargetDelta | None = None,
        accepted_ready: bool = False,
    ) -> tuple[bool, Comment | None]:
        """Queue the next review round for comment, with the later trusted
        verdict that already answered it (_enqueue_step); (False, None), with
        nothing queued, past the cap."""
        self._require_cross_family_review(ticket, comment.id)
        _state, completed_rounds = self._review_context(ticket)
        review_round = completed_rounds + 1
        if source != "rebase" and review_round > self._effective_cap(ticket):
            self.flag_attention(
                ticket.repo,
                ticket.ticket_id,
                "ready-after-cap",
                f"review round {review_round} for head {head[:12]} is past the cap "
                f"and no extra round was approved (comment {comment.id})",
            )
            return False, None
        _job, answered = self._enqueue_or_flag(
            ticket,
            comment,
            JobRequest(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                action="review",
                recipient=ticket.factory.reviewer_harness,
                source_comment_id=comment.id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                generation=generation,
                head=head,
                detail=self._job_detail(
                    ticket,
                    action="review",
                    head=head,
                    round_number=review_round,
                    instruction=detail,
                    update=update,
                    source=source,
                    rebase=(
                        self._rebase_scope(ticket, comment, head, review_round, retarget, delta)
                        if (review_round > 1 or source == "rebase") and update is None
                        else None
                    ),
                    size_flag=self._size_flag(ticket),
                ),
            ),
            dedupe_key=self._review_dedupe_key(ticket, head, review_round),
            accepted_ready=accepted_ready,
        )
        self.qa.enqueue(ticket, comment, head=head, review_round=review_round)
        return True, answered

    def _queue_evidence_check(
        self,
        ticket: TrackedTicket,
        approve: Comment,
        *,
        head: str,
        review_round: int,
        report_id: str,
    ) -> tuple[bool, Comment | None]:
        key = _evidence_check_dedupe_key(
            ticket.repo, ticket.ticket_id, head, review_round, report_id
        )
        report_gate = ticket.factory.qa is not None and ticket.factory.qa.gate == "report"
        state_clause = (
            "state != 'cancelled'"
            if report_gate
            else "state != 'cancelled' AND NOT (state = 'failed' AND failure_handled = 1)"
        )
        with self._connect() as connection:
            checks = connection.execute(
                f"""
                SELECT id, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review' AND head = ?
                  AND {state_clause}
                """,
                (ticket.repo.lower(), ticket.ticket_id, head),
            ).fetchall()
            for check in checks:
                detail = job_detail.load_row(connection, check["id"], check["detail"])
                if (
                    _detail_field(detail, "source") == "qa-evidence"
                    and (report_gate or _detail_round_number(detail) == review_round)
                    and _carried_report(connection, check) == report_id
                ):
                    return False, None
            taken = connection.execute(
                "SELECT count(*) FROM jobs WHERE dedupe_key = ? OR substr(dedupe_key, 1, ?) = ?",
                (key, len(key) + 1, f"{key}:"),
            ).fetchone()[0]
        if taken:
            key = f"{key}:{taken}"
        self._require_cross_family_review(ticket, approve.id)
        _job, answered = self._enqueue_or_flag(
            ticket,
            approve,
            JobRequest(
                repo=ticket.repo,
                ticket_id=ticket.ticket_id,
                action="review",
                recipient=ticket.factory.reviewer_harness,
                source_comment_id=approve.id,
                timeout_seconds=ticket.job_timeout_minutes * 60,
                generation=self._generation(ticket.repo, ticket.ticket_id),
                head=head,
                detail=self._job_detail(
                    ticket,
                    action="review",
                    head=head,
                    round_number=review_round,
                    source="qa-evidence",
                    qa_gate="report" if report_gate else None,
                ),
            ),
            dedupe_key=key,
            qa=self.qa.evidence(ticket, report_id),
            accepted_ready=False,
        )
        return True, answered

    def _size_flag(self, ticket: TrackedTicket) -> dict[str, int | float] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT plan_estimate FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        estimate = None if row is None else row["plan_estimate"]
        changed = ticket.changed_lines
        factor = ticket.factory.plan_padding_factor
        max_lines = ticket.factory.plan_max_lines
        if estimate is None or changed is None or changed <= max(max_lines, padded_estimate(estimate, factor)):
            return None
        return {"changed_lines": changed, "estimate": estimate, "padding_factor": factor, "max_lines": max_lines}

    def _review_dedupe_key(
        self, ticket: TrackedTicket, head: str, review_round: int
    ) -> str:
        key = f"review:{_scope(ticket.repo, ticket.ticket_id)}:{head}:r{review_round}"
        with self._connect() as connection:
            fix = connection.execute(
                """
                SELECT fix.id FROM jobs AS keyed
                JOIN jobs AS review
                  ON review.id = keyed.id
                  OR review.dedupe_key LIKE 't6-retry:' || keyed.id || ':%'
                JOIN jobs AS fix
                  ON lower(fix.repo) = lower(review.repo)
                 AND fix.ticket_id = review.ticket_id
                 AND fix.action = 'fix' AND fix.head = review.head
                 AND fix.rowid > review.rowid
                WHERE keyed.dedupe_key = ? AND review.state = 'done'
                ORDER BY fix.rowid DESC LIMIT 1
                """,
                (key,),
            ).fetchone()
        return key if fix is None else f"{key}:after-{fix['id']}"

    def _ci_fix_dedupe_key(self, ticket: TrackedTicket, head: str, generation: int) -> str:
        key = f"t2:{_scope(ticket.repo, ticket.ticket_id)}:{head}:g{generation}"
        repeat = f"{key}:after-"
        with self._connect() as connection:
            latest = connection.execute(
                """
                SELECT keyed.rowid AS keyed_rowid, keyed.repo, keyed.ticket_id, keyed.dedupe_key
                FROM jobs AS keyed
                WHERE keyed.dedupe_key = ? OR substr(keyed.dedupe_key, 1, ?) = ?
                ORDER BY keyed.rowid DESC LIMIT 1
                """,
                (key, len(repeat), repeat),
            ).fetchone()
            if latest is None:
                return key
            later_rows = connection.execute(
                """
                SELECT id, action, detail FROM jobs
                WHERE lower(repo) = lower(?) AND ticket_id = ?
                  AND action IN ('review', 'fix') AND state != 'cancelled'
                  AND rowid > ?
                ORDER BY rowid DESC
                """,
                (latest["repo"], latest["ticket_id"], latest["keyed_rowid"]),
            ).fetchall()
        later = next(
            (
                row
                for row in later_rows
                if not _is_report_evidence_job(str(row["action"]), row["detail"])
            ),
            None,
        )
        if later is None:
            return str(latest["dedupe_key"])
        return f"{repeat}{later['id']}"

    def _ci_failure_carried(self, ticket: TrackedTicket, head: str) -> bool | object:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, action, state, source_comment_id, detail, created_at,
                       handoff_comment_id, state IN ('queued', 'running')
                       OR (state = 'failed' AND failure_handled = 0) AS open
                FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND head = ?
                  AND action IN ('review', 'fix') AND state != 'cancelled'
                ORDER BY open DESC, rowid DESC
                """,
                (ticket.repo.lower(), ticket.ticket_id, head),
            ).fetchall()
        row = next(
            (
                candidate
                for candidate in rows
                if not _is_report_evidence_job(str(candidate["action"]), candidate["detail"])
            ),
            None,
        )
        if row is None:
            return False
        if (row["action"], row["state"]) == ("fix", "failed") and row["open"]:
            failed = next(job for job in self.queue.unhandled_failures() if job.id == row["id"])
            handoff = self._posted_handoff(
                failed, self._polled.get((ticket.repo.lower(), ticket.ticket_id))
            )
            return handoff if handoff is _HANDOFF_UNREAD else handoff is None
        if row["open"]:
            return True
        return (row["action"], row["state"]) == ("review", "done") and not self._verdict_handled(
            ticket,
            head,
            _detail_round_number(row["detail"]),
            str(row["source_comment_id"]),
            float(row["created_at"]),
            row["handoff_comment_id"],
        )

    def _verdict_handled(
        self,
        ticket: TrackedTicket,
        head: str,
        review_round: int | None,
        ready_id: str,
        review_queued_at: float,
        handoff_id: str | None,
    ) -> bool:
        self._remember_verdicts(ticket, ticket.comments)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT verdict.comment_id, verdict.outcome, recorded.head
                FROM handled_comments AS verdict
                LEFT JOIN verdict_heads AS recorded USING (repo, ticket_id, comment_id)
                WHERE verdict.repo = ? AND verdict.ticket_id = ?
                  AND verdict.outcome NOT IN ('rejected-edited', 'rejected-unregistered-verdict')
                  AND NOT COALESCE(recorded.posted_at < ?, 0)
                  AND (
                      recorded.review_round = ?
                      OR recorded.head IS NULL AND verdict.comment_id = ? AND verdict.rowid <= (
                          SELECT MAX(handled_rowid) FROM verdict_heads_floor
                      ) AND NOT EXISTS (
                          SELECT 1 FROM handled_times AS handled
                          WHERE handled.repo = verdict.repo
                            AND handled.ticket_id = verdict.ticket_id
                            AND handled.comment_id = verdict.comment_id
                            AND handled.handled_at < ?
                      )
                  )
                  AND verdict.rowid > COALESCE((
                      SELECT ready.rowid FROM handled_comments AS ready
                      WHERE ready.repo = verdict.repo AND ready.ticket_id = verdict.ticket_id
                        AND ready.comment_id = ?
                  ), 0)
                """,
                (
                    ticket.repo.lower(),
                    ticket.ticket_id,
                    review_queued_at,
                    review_round,
                    handoff_id,
                    review_queued_at,
                    ready_id,
                ),
            ).fetchall()
        visible = {comment.id for comment in ticket.comments}
        return any(
            _matching_head(str(row["head"]), head) is not None
            if row["head"] is not None
            else row["comment_id"] not in visible and _answering_outcome(str(row["outcome"]))
            for row in rows
        )

    def _flag_ready_after_cap(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
    ) -> None:
        head = _matching_head(head, ticket.current_head) or head
        if self._cap_noticed(ticket, head):
            return
        self.flag_attention(
            ticket.repo,
            ticket.ticket_id,
            "ready-after-cap",
            f"ready {_comment_link(comment)} for head {head[:12]} came after the "
            "review cap with no extra round approved; nothing was queued",
        )

    def _uncovered_exit_at(self, ticket: TrackedTicket, state: str | None) -> float | None:
        """When the ticket's latest transition is the queue exit to review, its time."""
        if state != "review":
            return None
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT to_state, source, at FROM ticket_transitions
                WHERE repo = ? AND ticket_id = ? ORDER BY id DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if row is None or (row["to_state"], row["source"]) != ("review", "uncovered-head"):
            return None
        return float(row["at"])

    def _cap_noticed(self, ticket: TrackedTicket, head: str) -> bool:
        """True when a cap notice already names head: one notice per revision,
        whether its ready or its unannounced push reached the cap first. A
        notice may name a shorter prefix than head, so heads match by prefix."""
        repo = ticket.repo.lower()
        reasons = ("ready-after-cap", UNANNOUNCED_AFTER_CAP)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT detail FROM needs_attention
                WHERE repo = ? AND ticket_id = ? AND reason IN (?, ?)
                """,
                (repo, ticket.ticket_id, *reasons),
            ).fetchall()
        details = [str(row["detail"]) for row in rows] + [
            flag[0]
            for reason in reasons
            if (flag := self.attention_outbox.get((repo, ticket.ticket_id, reason))) is not None
        ]
        return any(
            _matching_head(named, head) is not None
            for detail in details
            for named in _NOTICE_HEAD.findall(detail)
        )

    def _queue_patch_review(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        current_head: str,
        *,
        accepted_ready: bool = False,
    ) -> tuple[bool, str]:
        try:
            queued, _answered = self._queue_review(
                ticket,
                comment,
                head=current_head,
                generation=self._generation(ticket.repo, ticket.ticket_id),
                detail=f"Approval does not cover current head {current_head}",
                accepted_ready=accepted_ready,
            )
        except RouteError as error:
            self._reject_route(ticket, error)
            return False, "patch-review-route-rejected"
        if not queued:
            return True, "capped-patch-review"
        self._set_workflow_state(ticket, "review")
        return True, "queued-patch-review"

    def _review_context(self, ticket: TrackedTicket) -> tuple[str | None, int]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT workflow_state, review_round FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if row is None:
            return None, 0
        state = (
            str(row["workflow_state"])
            if row["workflow_state"] is not None
            else None
        )
        return state, int(row["review_round"])

    def _has_review_job(self, ticket: TrackedTicket, head: str, round_number: int) -> bool:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT head, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        return any(
            _detail_round_number(row["detail"]) == round_number
            and _matching_head(str(row["head"] or ""), head) is not None
            for row in rows
        )

    def _latest_review_head(self, ticket: TrackedTicket) -> str | None:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT head, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
                ORDER BY created_at DESC, rowid DESC
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        row = next((row for row in rows if _detail_field(row["detail"], "source") != "qa-evidence"), None)
        if row is None or row["head"] is None:
            return None
        return str(row["head"])

    def _rebase_scope(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        review_round: int,
        retarget: RebaseStep | None = None,
        delta: RetargetDelta | None = None,
    ) -> RebaseScope | None:
        last = (
            retarget.from_head
            if retarget is not None
            else self._reviewed_head(ticket, comment, review_round)
        )
        if last is None or last == head or self.rebase_classifier is None:
            return None
        try:
            scope = self.rebase_classifier(ticket.repo, ticket.factory.base_branch, last, head)
        except Exception as exc:
            self.record_poll_error(
                ticket.repo, ticket.ticket_id, f"rebase-check:{type(exc).__name__}"
            )
            return None
        if retarget is None or scope is None:
            return scope
        return replace(
            scope,
            reviewed_base=retarget.onto_from,
            overlap=(
                None if delta is None else parent_overlap(delta, ticket.factory.exclusive_paths)
            ),
            retarget=True,
        )

    def _retarget_delta_read(
        self, ticket: TrackedTicket, retarget: RebaseStep, head: str
    ) -> RetargetDelta | None:
        if retarget.parent_head is None or self.retarget_delta is None:
            return None
        try:
            return self.retarget_delta(
                ticket.repo,
                ticket.factory.base_branch,
                retarget.onto_from,
                retarget.from_head,
                retarget.parent_head,
                head,
            )
        except Exception as exc:
            self.record_poll_error(
                ticket.repo, ticket.ticket_id, f"retarget-delta:{type(exc).__name__}"
            )
            return None

    def _record_ci_result(
        self,
        ticket: TrackedTicket,
        head: str,
        status: str,
    ) -> tuple[str, int]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT status, gate_count_after FROM ci_events
                WHERE repo = ? AND ticket_id = ? AND head = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, head),
            ).fetchone()
            if existing is not None:
                if existing["status"] == "failure" and status == "success":
                    # Issue #84: CI was rerun at this head and its latest
                    # attempts all passed. The recorded failure no longer
                    # holds; green resets the gate count as a new head would.
                    connection.execute(
                        """
                        UPDATE ci_events SET status = 'success', gate_count_after = 0
                        WHERE repo = ? AND ticket_id = ? AND head = ?
                        """,
                        (ticket.repo.lower(), ticket.ticket_id, head),
                    )
                    connection.execute(
                        """
                        UPDATE ticket_state SET gate_count = 0
                        WHERE repo = ? AND ticket_id = ?
                        """,
                        (ticket.repo.lower(), ticket.ticket_id),
                    )
                    connection.commit()
                    return "success", 0
                connection.commit()
                return str(existing["status"]), int(existing["gate_count_after"])
            row = connection.execute(
                """
                SELECT gate_count FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            previous = int(row["gate_count"]) if row is not None else 0
            count = previous + 1 if status == "failure" else 0
            connection.execute(
                """
                INSERT INTO ci_events (
                    repo, ticket_id, head, status, gate_count_after
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (ticket.repo.lower(), ticket.ticket_id, head, status, count),
            )
            connection.execute(
                """
                INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(repo, ticket_id)
                DO UPDATE SET gate_count = excluded.gate_count
                """,
                (ticket.repo.lower(), ticket.ticket_id, count),
            )
            connection.commit()
        return status, count


def _at_base(ticket: TrackedTicket, head: str) -> bool:
    return ticket.pr_commits == 0 and _matching_head(head, ticket.current_head) is not None


def _safe_refusal(exc: Exception) -> tuple[str, str]:
    status = getattr(exc, "http_status", None)
    message = getattr(exc, "api_message", None) or getattr(exc, "safe_detail", None)
    http = f"HTTP {status}" if status is not None else ""
    detail = " ".join(part for part in (type(exc).__name__, http, message or "") if part)
    return detail, (f" ({http})" if http else "") + f": {message or type(exc).__name__}"


def _shard_sort_key(name: str) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"([0-9]+)", name)
        if part
    )


def _check_run_key(row: CheckRow) -> str:
    if row.run_id:
        return f"actions-run:{row.run_id}"
    if row.workflow and not row.workflow.startswith("check:"):
        return row.workflow
    return ""


def _workflow_num(workflow: str) -> int:
    if workflow.startswith(("actions-run:", "suite:")):
        suffix = workflow.partition(":")[2]
        if suffix.isdigit():
            return int(suffix)
    return -1


def _check_row_order(row: CheckRow) -> tuple[int, float, int]:
    run = int(row.run_id) if row.run_id and row.run_id.isdigit() else _workflow_num(row.workflow)
    started = row.started_at if row.started_at is not None else -1.0
    check = int(row.check_id) if row.check_id and row.check_id.isdigit() else -1
    return run, started, check


def _is_transient_proof_error(exc: Exception) -> bool:
    if getattr(exc, "retryable", False) or getattr(exc, "rate_limited", False):
        return True
    status = getattr(exc, "http_status", None)
    if isinstance(status, int):
        return status >= 500 or status == 429
    return isinstance(exc, (OSError, TimeoutError))


def _shard_family_key(name: str) -> tuple[str, int, str] | None:
    match = _SHARD_FRACTION.fullmatch(name)
    if match is None:
        return None
    prefix, index_str, total_str, suffix = match.groups()
    index, total = int(index_str), int(total_str)
    if 1 <= index <= total:
        return prefix, total, suffix
    return None


def _shard_family_expected(names: Iterable[str]) -> set[str]:
    expected: set[str] = set()
    for name in names:
        family = _shard_family_key(name)
        if family is None:
            continue
        prefix, total, suffix = family
        for shard in range(1, total + 1):
            expected.add(f"{prefix}({shard}/{total}){suffix}")
    return expected


def _run_is_in_flight(row: CheckRow) -> bool:
    return row.run_status is not None and row.run_status not in ("completed", "unknown")


def _run_status_unknown(row: CheckRow) -> bool:
    return row.run_status == "unknown"


def _all_required_globs_present(rows: Sequence[CheckRow], required: tuple[str, ...]) -> bool:
    return bool(required) and all(
        any(fnmatchcase(row.name, glob) for row in rows) for glob in required
    )


def _has_running_required_shard(result: CIResult, required: tuple[str, ...]) -> bool:
    return any(
        row.conclusion is None
        for row in result.gate_checks
        if any(fnmatchcase(row.name, glob) for glob in required)
    )


def _has_in_flight_required_run(result: CIResult, required: tuple[str, ...]) -> bool:
    return any(
        _run_is_in_flight(row)
        for row in result.gate_checks
        if any(fnmatchcase(row.name, glob) for glob in required)
    )


def _has_unknown_required_run(result: CIResult, required: tuple[str, ...]) -> bool:
    return any(
        _run_status_unknown(row)
        for row in result.gate_checks
        if any(fnmatchcase(row.name, glob) for glob in required)
    )


@dataclass(frozen=True)
class _ProofInspection:
    rows: tuple[CheckRow, ...] | None = None
    incomplete_reason: str | None = None
    missing_base: tuple[str, ...] = ()
    in_flight: bool = False
    status_unknown: bool = False


def _format_shard_list(items: Sequence[str], *, limit: int = 3) -> str:
    shown = ", ".join(items[:limit])
    extra = len(items) - limit
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def _summarize_non_success_rows(result: CIResult, required: tuple[str, ...]) -> str:
    rows = sorted(
        (
            row
            for row in result.gate_checks
            if row.conclusion != "success"
            and any(fnmatchcase(row.name, glob) for glob in required)
        ),
        key=lambda row: _shard_sort_key(row.name),
    )
    if not rows:
        return "required shards had no success"
    return _format_shard_list([f"{row.name} {row.conclusion or row.status}" for row in rows])


def _inspect_required_proof_rows(
    result: CIResult,
    required: tuple[str, ...],
    base: Mapping[str, BaseCheck],
) -> _ProofInspection:
    expected: set[str] = set()
    missing_base: list[str] = []
    for glob in required:
        matched = {name for name in base if fnmatchcase(name, glob)}
        if not matched:
            missing_base.append(glob)
        else:
            expected.update(matched)
    if missing_base:
        return _ProofInspection(missing_base=tuple(missing_base))
    matching = [
        row
        for row in result.gate_checks
        if any(fnmatchcase(row.name, glob) for glob in required)
    ]
    if not matching:
        return _ProofInspection(incomplete_reason="no required checks reported")
    expected.update(_shard_family_expected(expected))
    expected.update(_shard_family_expected(row.name for row in matching))

    all_names = expected | {row.name for row in matching}
    parent = {name: name for name in all_names}

    def find(name: str) -> str:
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    def union(left: str, right: str) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    by_family: dict[tuple[str, int, str], str] = {}
    for name in all_names:
        family = _shard_family_key(name)
        if family is not None:
            union(by_family.setdefault(family, name), name)

    by_base_run: dict[str, str] = {}
    for name in expected:
        base_check = base.get(name)
        if base_check is not None and base_check.run_id:
            union(by_base_run.setdefault(base_check.run_id, name), name)

    by_pr_run_glob: dict[tuple[str, str], str] = {}
    for row in matching:
        run_key = _check_run_key(row)
        if not run_key:
            continue
        for glob in required:
            if fnmatchcase(row.name, glob):
                union(by_pr_run_glob.setdefault((run_key, glob), row.name), row.name)

    groups: dict[str, set[str]] = {}
    for name in all_names:
        groups.setdefault(find(name), set()).add(name)

    selected: dict[str, CheckRow] = {}
    non_success: list[CheckRow] = []
    missing_names: list[str] = []
    in_flight = False
    status_unknown = False
    for members in groups.values():
        group_rows = [row for row in matching if row.name in members]
        if not group_rows:
            missing_names.extend(members & expected)
            continue
        by_run: dict[str, list[CheckRow]] = {}
        for row in group_rows:
            by_run.setdefault(_check_run_key(row), []).append(row)
        newest_rows = max(
            by_run.values(),
            key=lambda rows: max(_check_row_order(row) for row in rows),
        )
        run_latest: dict[str, CheckRow] = {}
        for row in newest_rows:
            current = run_latest.get(row.name)
            if current is None or _check_row_order(row) > _check_row_order(current):
                run_latest[row.name] = row
        bad = [row for row in run_latest.values() if row.conclusion != "success"]
        absent = [name for name in (members & expected) if name not in run_latest]
        if bad or absent:
            if any(_run_is_in_flight(row) for row in newest_rows):
                in_flight = True
                continue
            if any(_run_status_unknown(row) for row in newest_rows):
                status_unknown = True
                continue
            non_success.extend(bad)
            missing_names.extend(absent)
            continue
        selected.update(run_latest)

    if in_flight:
        return _ProofInspection(in_flight=True)
    if status_unknown:
        return _ProofInspection(status_unknown=True)

    if non_success or missing_names:
        parts: list[str] = []
        if non_success:
            ordered_bad = sorted(non_success, key=lambda row: _shard_sort_key(row.name))
            parts.append(
                _format_shard_list(
                    [f"{row.name} {row.conclusion or row.status}" for row in ordered_bad]
                )
            )
        if missing_names:
            ordered_missing = sorted(set(missing_names), key=_shard_sort_key)
            parts.append(f"missing {_format_shard_list(ordered_missing)}")
        return _ProofInspection(incomplete_reason="; ".join(parts))

    return _ProofInspection(rows=tuple(selected[name] for name in sorted(selected, key=_shard_sort_key)))


def _select_required_proof_rows(
    result: CIResult,
    required: tuple[str, ...],
    base: Mapping[str, BaseCheck],
) -> tuple[CheckRow, ...] | None:
    return _inspect_required_proof_rows(result, required, base).rows


def _main_fix_proof_comment(
    repo: str, head: str, proof_rows: tuple[CheckRow, ...]
) -> tuple[str, str]:
    shards = sorted(proof_rows, key=lambda row: _shard_sort_key(row.name))
    run_urls = [
        f"https://github.com/{repo}/actions/runs/{run_id}"
        for run_id in dict.fromkeys(row.run_id for row in shards if row.run_id)
    ]
    marker = f"<!-- orch:main-fix-proof:{head} -->"
    lines = [
        marker,
        f"Main repair verification passed for `{head}`.",
        "",
    ]
    if len(run_urls) == 1:
        lines.append(f"- Run: {run_urls[0]}")
    elif run_urls:
        lines.append(f"- Runs: {', '.join(run_urls)}")
    lines.append(f"- Head: `{head}`")
    if shards:
        lines.extend(["", "| Shard | Result | Link |", "| --- | --- | --- |"])
        for row in shards:
            conclusion = row.conclusion or row.status
            if row.log_url:
                link = row.log_url
            elif row.run_id and row.job_id:
                link = f"https://github.com/{repo}/actions/runs/{row.run_id}/job/{row.job_id}"
            elif row.run_id:
                link = f"https://github.com/{repo}/actions/runs/{row.run_id}"
            else:
                link = "-"
            lines.append(f"| `{row.name}` | {conclusion} | {link} |")
    return "\n".join(lines), marker


def _bounded_action_message(prefix: str, reason: str, action: str) -> str:
    suffix = f"; {action}"
    full = f"{prefix}{reason}{suffix}"
    if len(full) <= SHIP_ERROR_LIMIT:
        return full
    available = SHIP_ERROR_LIMIT - len(prefix) - len(suffix)
    if available >= 4:
        return f"{prefix}{reason[: available - 3].rstrip()}...{suffix}"
    if available > 0:
        return f"{prefix}{reason[:available]}{suffix}"
    prefix_budget = SHIP_ERROR_LIMIT - len(suffix)
    if prefix_budget > 0:
        return f"{prefix[:prefix_budget].rstrip(': ')}{suffix}"
    return action[:SHIP_ERROR_LIMIT]


def _proof_workflow_label(run_ids_raw: str | None) -> str:
    if run_ids_raw:
        try:
            parsed = json.loads(run_ids_raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            path = parsed.get("path")
            if isinstance(path, str) and path.strip():
                return path.strip()
            workflow_id = parsed.get("workflow_id")
            if workflow_id is not None and not isinstance(workflow_id, bool):
                return f"workflow {workflow_id}"
    return "proof workflow"


def _main_fix_proof_unavailable_detail(
    outcome: str,
    *,
    branch: str,
    head: str,
    globs: tuple[str, ...],
    run_ids_raw: str | None,
    requested_at: float,
    detail: str | None,
) -> str:
    short_head = head[:12]
    clean_detail = " ".join((detail or "").split())
    if outcome == "read-failed":
        return _bounded_action_message(
            f"main-fix proof read failed for {short_head}: ",
            clean_detail or "GitHub Actions read failed",
            "check GitHub Actions read access or wait for reads to recover",
        )
    if outcome == "unavailable":
        globs_text = ", ".join(globs) if globs else "required"
        return _bounded_action_message(
            f"main-fix proof unavailable for {short_head} ({branch}): ",
            clean_detail or "workflow unavailable",
            f"fix {globs_text} workflow on base or push a new head",
        )
    workflow = _proof_workflow_label(run_ids_raw)
    action = f"dispatch {workflow} on {branch} by hand, or push a new head"
    if outcome == "refused":
        return _bounded_action_message(
            f"main-fix proof refused for {short_head}: ",
            clean_detail or "dispatch refused",
            action,
        )
    if outcome == "incomplete":
        return _bounded_action_message(
            f"main-fix proof incomplete for {short_head}: ",
            clean_detail or "required shards incomplete",
            action,
        )
    timestamp = datetime.fromtimestamp(float(requested_at), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    mins = max(1, int(CI_SILENT_SECONDS // 60))
    reason = f"no required checks after {mins}m"
    if clean_detail:
        reason = f"{reason} ({clean_detail})"
    return _bounded_action_message(
        f"main-fix proof {outcome} at {timestamp} for {short_head}: ",
        reason,
        action,
    )
