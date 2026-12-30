from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from lib import job_detail
from lib.approve_rule import ApproveRefusal, approve_refusal
from lib.dispatch.constants import APPROVE_ROUND_STATES, LOCAL_GATE_WAITING, MERGED_BEFORE_HANDOFF
from lib.dispatch.helpers import (
    _base_update_key,
    _comment_link,
    _holds,
    _is_full_sha,
    _matching_head,
    _merge_only,
    _round_number,
    _scope,
    _stack_wait,
)
from lib.dispatch.qa import (
    CheckEvidence,
    EnsureQa,
    FixFromQa,
    HonorOverrule,
    MaintainSkill,
    ParkQa,
    RetryQa,
    Wait,
)
from lib.dispatch.types import (
    AlreadyMergedShip,
    CIResult,
    Comment,
    FailedCheck,
    Registration,
    RetryableShipError,
    RetryableStateError,
    RouteError,
    TrackedTicket,
)
from lib.dispatch.verdict.convergence import Repeated
from lib.handoff import parse_comment


class T4Mixin:
    def _t4(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        if not self._trusted_reviewer(ticket, comment, fields):
            if self._rerouted_reviewer(ticket, comment, fields) is Registration.PENDING:
                return False, "verdict-awaiting-registration"
            return True, "rejected-approve-author"
        registration = self._registration(ticket, comment, "verdict")
        if registration is Registration.UNREGISTERED:
            if self.log is not None:
                cause = self._diagnose_unregistered(ticket, fields)
                self.log(
                    f"unregistered verdict {comment.id} on {ticket.repo}#{ticket.ticket_id}: {cause}"
                )
            return True, "rejected-unregistered-verdict"
        if registration is Registration.PENDING:
            return False, "verdict-awaiting-registration"
        if self._wrote_reviewed_head(ticket, comment):
            return True, "rejected-approve-writer"
        current_head = ticket.current_head
        if current_head is None:
            return False, "pr-head-unavailable"
        ship = ticket.factory.ship
        intent = self.ship.intent(ticket, comment.id)
        if intent is not None:
            return self.ship.replay_intent(
                ticket,
                comment,
                current_head,
                ship,
                intent,
            )
        replayed = self.holds.replay_base_update(ticket, comment)
        if replayed is not None:
            return replayed
        refusal = self._approve_refusal(comment, fields)
        if refusal is not None:
            return True, refusal.outcome
        approved_head = fields["head"]
        replayed = self._replay_approve_repair(ticket, comment, approved_head)
        if replayed is not None:
            return replayed
        state, review_round = self._review_context(ticket)
        reported_round = _round_number(fields.get("round"))
        if self._over_cap(ticket, reported_round):
            return True, "rejected-over-cap"
        if _holds(ticket) and self._superseded_by_revise(
            ticket, comment, reported_round
        ):
            return True, "superseded-approve"
        review_head = self._latest_review_head(ticket)
        held_fix = state in ("fixing", "waiting-max") and self._held_ci_fix_out(
            ticket, comment.id
        )
        stale_state = state not in ("review", "awaiting-ok") and not held_fix
        if state == "waiting-max" and self._paused_for_qa(ticket):
            return False, "waiting-max-qa"
        if state == "waiting-max" and self._paused_evidence_check(ticket):
            return False, "waiting-max-evidence-check"
        if state == "blocked" and self._blocked_evidence_check(ticket):
            return False, "blocked-evidence-check"
        if state == "fixing" and self._carry_waits(ticket, approved_head):
            return False, "approve-carry-waits"
        if stale_state:
            reconciled = self.ship.reconcile_handoff(ticket, reading_comment_id=comment.id)
            if reconciled is None:
                return False, "verified-pin-stale"
            if reconciled:
                return True, "handed-off-reconciled"
        if stale_state or reported_round != review_round + 1:
            self._wake_comment_problem(
                ticket, comment, "stale", "stale-approve"
            )
            return True, "stale-approve"
        if review_head is None or _matching_head(approved_head, review_head) is None:
            return True, "stale-approve"
        if state == "waiting-max":
            return False, "approve-held-ci-fix-paused"
        if self._checks_unproven(ticket, current_head):
            return False, "approve-head-check-waits"
        if state == "awaiting-ok" or (
            held_fix and not self._open_job_at(ticket, current_head)
        ):
            held = self._held_approval_gate(ticket, comment, current_head)
            if held is not None:
                return held
        if not _is_full_sha(current_head):
            self.ship.wake_failed(
                ticket,
                comment,
                f"PR head {current_head!r} is not a lowercase 40-character SHA",
            )
            return True, "refused-ship-head"
        result = ticket.ci.get(current_head)
        if result is None or result.status == "pending":
            if (
                state == "review"
                and _matching_head(approved_head, current_head) is not None
                and self._needs_conflict_base_update(ticket, current_head, result)
            ):
                outcome = self._queue_base_update(
                    ticket,
                    comment,
                    current_head,
                    review_round,
                    workflow_state="fixing",
                    wait_outcome="approve-ci-not-green",
                )
                if outcome == "ci-pending-base-update":
                    self._set_workflow_state(ticket, "fixing")
                    return True, "approve-ci-base-update"
                if outcome == "stuck-base-update-failed-2":
                    return True, outcome
                return False, outcome
            self._silent_ci_waits[(ticket.repo.lower(), ticket.ticket_id)] = (current_head, comment)
            return False, "approve-ci-not-green"
        if result.status == "failure":
            if state in ("awaiting-ok", "fixing") or self.holds.in_play(
                ticket, current_head
            ):
                return self._held_ci_red(
                    ticket, comment, current_head, result, state, review_round
                )
            if ticket.factory.start_before_ci:
                return self._approve_ci_red_fix(
                    ticket, comment, current_head, result, review_round
                )
            self.wake_grok_once(
                ticket,
                reason="blocked",
                source_comment_id=comment.id,
                detail=self._project_wake_detail(
                    ticket,
                    f"APPROVE {_comment_link(comment)} landed on red CI at "
                    f"{current_head}",
                ),
                head=current_head,
            )
            return True, "approve-ci-red"
        return self._ship_approval(
            ticket, comment, approved_head, current_head, reported_round
        )

    def _replay_approve_repair(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        approved_head: str,
    ) -> tuple[bool, str] | None:
        ci_fix_key = f"t4:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}"
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, dedupe_key, head, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ?
                  AND action = 'fix'
                  AND source_comment_id = ?
                ORDER BY created_at DESC, rowid DESC
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id),
            ).fetchall()
            outcome: str | None = None
            for row in rows:
                dedupe_key = str(row["dedupe_key"])
                if dedupe_key == ci_fix_key:
                    outcome = "approve-ci-red-fix"
                    break
                head = row["head"]
                if (
                    head is not None
                    and dedupe_key == _base_update_key(ticket, str(head))
                    and _matching_head(approved_head, str(head)) is not None
                ):
                    try:
                        loaded = job_detail.load_row(connection, str(row["id"]), row["detail"])
                    except (job_detail.JobDetailError, OSError, ValueError):
                        loaded = row["detail"]
                    if _merge_only(loaded):
                        outcome = "approve-ci-base-update"
                        break
        if outcome is None:
            return None
        state = self._review_context(ticket)[0]
        if state == "review":
            self._set_workflow_state(ticket, "fixing")
        elif state is not None:
            self._write_state_label(ticket, state)
        return True, outcome

    def _t4_evidence(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        job, rejected = self._evidence_verdict_job(
            ticket, comment, fields, author_rejection="rejected-approve-author"
        )
        if rejected is not None:
            return rejected
        assert job is not None
        if self._wrote_reviewed_head(ticket, comment):
            return True, "rejected-approve-writer"
        refusal = self._approve_refusal(comment, fields)
        if refusal is not None:
            return True, refusal.outcome
        self.qa.record_evidence_approval(ticket, comment.id, job)
        return True, "evidence-check-approved"

    def _paused_for_qa(self, ticket: TrackedTicket) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT paused_action FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return row is not None and row["paused_action"] == "qa"

    def _paused_evidence_check(self, ticket: TrackedTicket) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT paused_evidence_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return row is not None and row["paused_evidence_state"] is not None

    def _blocked_evidence_check(self, ticket: TrackedTicket) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT comment_id FROM review_events
                WHERE repo = ? AND ticket_id = ? AND outcome = 'blocked-review'
                ORDER BY rowid DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return row is not None and self._is_evidence_job_handoff(ticket, str(row["comment_id"]))

    def _held_approval_gate(
        self, ticket: TrackedTicket, comment: Comment, head: str, *, accepted_ready: bool = False,
    ) -> tuple[bool, str] | None:
        if ticket.mergeable_state in ("dirty", "behind"):
            return self.holds.base_update(ticket, comment, head, accepted_ready=accepted_ready)
        result = ticket.ci.get(head)
        if result is None or result.status == "pending":
            if head == ticket.current_head:
                self._silent_ci_waits[(ticket.repo.lower(), ticket.ticket_id)] = (head, comment)
            return False, "approve-ci-not-green"
        if result.status == "failure":
            state, review_round = self._review_context(ticket)
            return self._held_ci_red(
                ticket, comment, head, result, state, review_round, accepted_ready=accepted_ready,
            )
        return None

    def _approve_qa(
        self, ticket: TrackedTicket, comment: Comment, head: str, reported_round: int | None,
        *, accepted_ready: bool = False,
    ) -> tuple[bool, str] | None:
        match self.qa.gate(ticket, "APPROVE", head, approve_id=comment.id):
            case Wait(outcome):
                return False, outcome
            case CheckEvidence(report_id):
                review_round = reported_round or self._review_context(ticket)[1] + 1
                try:
                    self._queue_evidence_check(
                        ticket, comment, head=head, review_round=review_round, report_id=report_id
                    )
                except RouteError as error:
                    self._reject_route(ticket, error)
                    return False, "approve-evidence-check-route-rejected"
                return False, "approve-evidence-check"
            case EnsureQa():
                self.qa.enqueue(
                    ticket, comment, head=head, review_round=reported_round or 0, trigger="approve"
                )
                return False, "approve-qa-pending"
            case RetryQa():
                self.qa.retry(ticket, comment, head)
                return False, "approve-qa-env-retry"
            case ParkQa():
                self.qa.park(ticket, comment, head)
                return False, "waiting-max-qa"
            case MaintainSkill(report_id):
                self.qa.pause(ticket, comment, head)
                self.qa.wake_skill_drift(ticket, report_id, head)
                return False, "waiting-max-qa"
            case HonorOverrule():
                return None
            case FixFromQa(report_id):
                self.qa.wake_skill_drift(ticket, report_id, head)
                qa = self.qa.fix(ticket, report_id)
                match self._convergence(ticket, comment, reported_round, frozenset(qa.failed)):
                    case Repeated() as repeated:
                        return self._t3_repeat(
                            ticket, comment, repeated, reported_round, qa=qa, states=APPROVE_ROUND_STATES,
                            accepted_ready=accepted_ready,
                        )
                    case convergence:
                        return self._spend_review_round(
                            ticket, comment, reported_round, qa=qa, from_approve=True, convergence=convergence,
                            accepted_ready=accepted_ready,
                        )
        return None

    def _approve_local_gate(
        self, ticket: TrackedTicket, comment: Comment, head: str, *, accepted_ready: bool = False,
    ) -> tuple[bool, str] | None:
        """None once ci.local_gate passed at head or does not apply. Without a result a
        waiter runs it; a failure becomes one fix, or on a held PR is shown."""
        if not self._local_gate_missing(ticket, head):
            with self._connect() as connection:
                self._end_local_gate_wait(connection, (ticket.repo.lower(), ticket.ticket_id))
            return None
        failure = self._local_gate_failure(ticket, head)
        if failure is None:
            self._ask_local_gate(ticket, comment.id, head)
            self._wait_for_local_gate(ticket, comment.id, head)
            return False, LOCAL_GATE_WAITING
        if not self._may_fix_local_gate(ticket, comment.id, head, failure):
            return False, "approve-local-gate-failed"
        _status, count = self._record_ci_result(ticket, head, "failure")
        if self._mark_stuck_on_third_red(ticket, comment, head, count, accepted_ready=accepted_ready):
            return True, "stuck-ci-red-3"
        generation = self._generation(ticket.repo, ticket.ticket_id)
        self._queue_ci_fix(
            ticket,
            comment,
            head,
            CIResult(
                "failure",
                log=f"ci.local_gate failed at {head}: {failure}",
                failed=(FailedCheck("local_gate", cause="code"),),
            ),
            self._review_context(ticket)[1],
            generation,
            dedupe_key=self._ci_fix_dedupe_key(ticket, head, generation),
            accepted_ready=accepted_ready,
        )
        with self._connect() as connection:
            self._end_local_gate_wait(connection, (ticket.repo.lower(), ticket.ticket_id))
        self._set_workflow_state(ticket, "fixing")
        return True, "approve-ci-red-fix"

    def _ship_approval(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        approved_head: str,
        current_head: str,
        reported_round: int | None,
        *,
        accepted_ready: bool = False,
    ) -> tuple[bool, str]:
        ship = ticket.factory.ship
        result = ticket.ci.get(current_head)
        if ticket.factory.start_before_ci and result is not None and result.status == "success":
            self._record_ci_result(ticket, current_head, "success")
        covered = self._approval_carries(ticket, approved_head, current_head)
        if not covered:
            return self._queue_patch_review(ticket, comment, current_head, accepted_ready=accepted_ready)
        if self._pre_ready_unmet(ticket, current_head):
            return False, "approve-pre-ready-unmet"
        if ship == "handoff" and _stack_wait(ticket, current_head) is not None:
            return False, "stacked-handoff-waits"
        if ticket.factory.finish_line != "merge" and not ship.startswith("after:"):
            # The merge queue and an approver's ok ask for the gate themselves.
            gated = self._approve_local_gate(ticket, comment, current_head, accepted_ready=accepted_ready)
            if gated is not None:
                return gated
        gated = self._approve_qa(ticket, comment, current_head, reported_round, accepted_ready=accepted_ready)
        if gated is not None:
            return gated
        self.qa.enqueue(
            ticket, comment, head=current_head, review_round=reported_round or 0, trigger="approve"
        )
        held = self.holds.gate(ticket, comment, current_head, accepted_ready=accepted_ready)
        if held is not None:
            return held
        with self._connect() as connection:
            self.followups.record(connection, ticket, comment, reported_round)
            if accepted_ready:
                self._capture_upkeep(connection, ticket, current_head, merged=False)
            connection.commit()
        watch = ticket.factory.finish_line == "merge"
        owner_drafted = watch and ship == "handoff" and self._owner_drafted(ticket)
        intent = self.ship.intent(ticket, comment.id)
        if intent is not None:
            return self.ship.replay_intent(
                ticket,
                comment,
                current_head,
                ship,
                intent,
            )

        def claim(connection: sqlite3.Connection) -> None:
            self.ship.claim_intent(connection, ticket, comment.id, current_head, ship)

        if ship == "merge":
            try:
                merged = self._review_actions(ticket).is_merged(ticket, current_head)
            except RetryableStateError:
                raise
            except Exception:
                # _ship_raised marks this intent failed, which is what allows its one re-drive.
                self.ship.prepare_intent(ticket, comment.id, current_head, ship)
                raise
            if merged:
                self.ship.complete_intent(ticket, comment.id, "merged")
                self._write_state_label(ticket, "merged")
                self._wake_done(ticket, comment, "merged")
                return True, "merge-confirmed"
            if watch:
                return self._enter_merge_queue(ticket, comment, current_head)
            self.holds.ship_head(ticket, current_head, claim)
            self.ship.complete_intent(ticket, comment.id, "merged")
            self._write_state_label(ticket, "merged")
            self._wake_done(ticket, comment, "merged")
            return True, "merged"
        if ship == "handoff":
            if owner_drafted:
                return self._enter_merge_queue(ticket, comment, current_head)
            self.holds.require_fresh_pins(ticket, claim)
            try:
                note = self._review_actions(ticket).handoff(ticket, current_head)
            except AlreadyMergedShip:
                self.ship.complete_intent(ticket, comment.id, "merged")
                self._write_state_label(ticket, "merged")
                self._wake_done(ticket, comment, "merged", note=MERGED_BEFORE_HANDOFF)
                return True, "merge-confirmed"
            if watch:
                return self._enter_merge_queue(ticket, comment, current_head)
            self.ship.complete_intent(
                ticket,
                comment.id,
                "handed-off",
                handoff_approval=(comment.id, current_head, reported_round or 0),
            )
            self._write_state_label(ticket, "handed-off")
            self._wake_done(ticket, comment, "handed-off", note=note)
            return True, "handed-off"
        self.ship.prepare_intent(ticket, comment.id, current_head, ship)
        approver = ship.removeprefix("after:")
        self._review_actions(ticket).await_approver(ticket, current_head, approver)
        self.ship.complete_intent(
            ticket,
            comment.id,
            "waiting-external",
            approval=(current_head, comment) if watch else None,
        )
        self._write_state_label(ticket, "waiting-external")
        return True, "waiting-external"

    def _ship_covered(
        self,
        ticket: TrackedTicket,
        approve: Comment,
        approved_head: str,
        approved_round: int,
        reported_head: str,
    ) -> tuple[bool, str]:
        """Ship the red-CI APPROVE a ready covers (T2, #493), with T4's
        intent replay and failure handling kept on the APPROVE."""
        head = ticket.current_head
        assert head is not None
        if self._checks_unproven(ticket, head):
            return False, "approve-head-check-waits"
        accepted_ready = _matching_head(reported_head, head) is not None
        intent = self.ship.intent(ticket, approve.id)
        if accepted_ready and intent is not None and intent[:2] == (head, ticket.factory.ship):
            with self._connect() as connection:
                self._capture_upkeep(connection, ticket, head, merged=False)
        try:
            if intent is not None:
                return self.ship.replay_intent(
                    ticket, approve, head, ticket.factory.ship, intent
                )
            if self._review_context(ticket)[0] == "awaiting-ok":
                held = self._held_approval_gate(ticket, approve, head, accepted_ready=accepted_ready)
                if held is not None:
                    return held
            return self._ship_approval(
                ticket, approve, approved_head, head, approved_round,
                accepted_ready=accepted_ready,
            )
        except RetryableShipError:
            self.ship.discard_pending_intent(ticket, approve.id, "fixing")
            raise
        except (RetryableStateError, sqlite3.Error):
            raise
        except Exception as exc:
            self._ship_raised(ticket, approve, exc)
            return True, f"failed-{type(exc).__name__}"

    def _approve_refusal(
        self, comment: Comment, fields: Mapping[str, str]
    ) -> ApproveRefusal | None:
        with self._connect() as connection:
            since = connection.execute("SELECT since FROM approve_rule_floor").fetchone()[0]
        if comment.created_at < since:
            return None
        return approve_refusal(fields, parse_comment(comment.body).body)

    def _held_ci_red(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        result: CIResult,
        state: str,
        review_round: int,
        *,
        accepted_ready: bool = False,
    ) -> tuple[bool, str]:
        if not ticket.factory.start_before_ci:
            return False, "approve-ci-red"
        key = _held_ci_fix_key(ticket, comment.id, head)
        with self._connect() as connection:
            queued = connection.execute(
                "SELECT 1 FROM jobs WHERE dedupe_key = ?", (key,)
            ).fetchone()
        if queued is None:
            settled = self._settled_red(ticket, comment, head, result)
            if isinstance(settled, str):
                return False, f"approve-{settled}"
            _status, count = self._record_ci_result(ticket, head, "failure")
            if self._mark_stuck_on_third_red(ticket, comment, head, count, accepted_ready=accepted_ready):
                return True, "stuck-ci-red-3"
            self._queue_ci_fix(
                ticket,
                self._latest_fix_answer(ticket, comment, head),
                head,
                settled,
                review_round,
                self._generation(ticket.repo, ticket.ticket_id),
                dedupe_key=key,
                workflow_state="awaiting-ok" if state == "awaiting-ok" else "fixing",
            )
        if state == "review":
            self._set_workflow_state(ticket, "fixing")
        return False, "approve-ci-red-fix-held"

    def _latest_fix_answer(
        self, ticket: TrackedTicket, approve: Comment, head: str
    ) -> Comment:
        source = approve
        while True:
            answer = self._answered_by(
                ticket,
                source,
                "fix",
                ticket.factory.builder_harness,
                queued_at=self.queue.now(),
                head=head,
            )
            if answer is None:
                return source
            source = answer

    def _held_ci_fix_out(self, ticket: TrackedTicket, approve_id: str) -> bool:
        prefix = _held_ci_fix_key(ticket, approve_id, "")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM jobs WHERE substr(dedupe_key, 1, ?) = ?",
                (len(prefix), prefix),
            ).fetchone()
        return row is not None

    def _held_approve_covers(self, ticket: TrackedTicket, head: str) -> bool:
        for comment in ticket.comments:
            if self._is_handled(ticket, comment.id):
                continue
            if not self._held_ci_fix_out(ticket, comment.id):
                continue
            approved = parse_comment(comment.body).as_dict().get("head")
            if approved and self._approval_carries(ticket, approved, head):
                return True
        return False

    def _approve_ci_red_fix(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        result: CIResult,
        review_round: int,
    ) -> tuple[bool, str]:
        settled = self._settled_red(ticket, comment, head, result)
        if isinstance(settled, str):
            return False, f"approve-{settled}"
        _status, count = self._record_ci_result(ticket, head, "failure")
        if self._mark_stuck_on_third_red(ticket, comment, head, count):
            return True, "stuck-ci-red-3"
        self._queue_ci_fix(
            ticket,
            comment,
            head,
            settled,
            review_round,
            self._generation(ticket.repo, ticket.ticket_id),
            dedupe_key=f"t4:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}",
        )
        self._set_workflow_state(ticket, "fixing")
        return True, "approve-ci-red-fix"


def _held_ci_fix_key(ticket: TrackedTicket, approve_id: str, head: str) -> str:
    return f"t4-held:{_scope(ticket.repo, ticket.ticket_id)}:{approve_id}:{head}"
