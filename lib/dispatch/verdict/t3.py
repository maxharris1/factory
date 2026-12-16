from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from lib import job_detail
from lib.dispatch.constants import APPROVE_ROUND_STATES, REVISE_ROUND_STATES
from lib.dispatch.helpers import (
    _comment_link,
    _evidence_job_mismatch,
    _matching_head,
    _retire_superseded_approves,
    _round_number,
    _scope,
    red_checks,
    verdict_blocking,
)
from lib.dispatch.qa import (
    QaFix,
    ReviewFix,
    Wait,
    _carried_report,
    failed_column,
    report_id_column,
    report_revision_for,
    unique_primary_qa_run,
)
from lib.dispatch.shared_rules import answers_rebase_review
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import CIResult, Comment, Registration, TrackedTicket
from lib.dispatch.verdict.convergence import Continue, Repeated, Stalled
from lib.handoff import parse_comment
from lib.queue import JobRequest


@dataclass(frozen=True)
class ReviseCIGate:
    outcome: tuple[bool, str] | None = None
    ci_failure: tuple[str, ...] = ()


def _brief_only_dispute(comment: Comment, fields: Mapping[str, str], qa: QaFix | None) -> dict[str, str]:
    from lib.evidence.findings import brief_owned_findings

    if fields.get("check") == "qa-evidence" or fields.get("ac") != "met" or qa is not None:
        return {}
    findings = brief_owned_findings(parse_comment(comment.body).body, require_all_blockers=True)
    return findings if findings and verdict_blocking(comment) == findings.keys() else {}


class T3Mixin:
    def _evidence_verdict_job(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        *,
        author_rejection: str,
    ) -> tuple[sqlite3.Row | None, tuple[bool, str] | None]:
        if not self._trusted_reviewer(ticket, comment, fields):
            if self._rerouted_reviewer(ticket, comment, fields) is Registration.PENDING:
                return None, (False, "verdict-awaiting-registration")
            return None, (True, author_rejection)
        registration, job = self._registering_job(ticket, comment, "verdict")
        if registration is Registration.UNREGISTERED:
            return None, (True, "rejected-unregistered-verdict")
        if registration is Registration.PENDING or job is None:
            return None, (False, "verdict-awaiting-registration")
        if _evidence_job_mismatch(job, fields):
            return None, (True, "rejected-evidence-check-job")
        return job, None

    def _t3_evidence_report(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        job, rejected = self._evidence_verdict_job(
            ticket, comment, fields, author_rejection="rejected-revise-author"
        )
        if rejected is not None:
            return rejected
        assert job is not None
        head = _matching_head(fields.get("head") or "", ticket.current_head)
        if head is None:
            return True, "stale-revise"
        with self._connect() as connection:
            report_id = _carried_report(connection, job)
        self.wake_grok_once(
            ticket,
            reason="qa-evidence-revise",
            source_comment_id=comment.id,
            detail=json.dumps(
                {
                    "project_bot": ticket.grok_bot,
                    "head": head,
                    "report_id": report_id,
                    "link": _comment_link(comment),
                },
                separators=(",", ":"),
                sort_keys=True,
            ),
            head=head,
            once_key=report_id or comment.id,
        )
        return True, "evidence-check-revise-reported"

    def _t3(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        evidence_check = fields.get("check") == "qa-evidence"
        if evidence_check:
            _job, rejected = self._evidence_verdict_job(
                ticket, comment, fields, author_rejection="rejected-revise-author"
            )
            if rejected is not None:
                return rejected
        else:
            if not self._trusted_reviewer(ticket, comment, fields):
                if self._rerouted_reviewer(ticket, comment, fields) is Registration.PENDING:
                    return False, "verdict-awaiting-registration"
                return True, "rejected-revise-author"
            registration = self._registration(ticket, comment, "verdict")
            if registration is Registration.UNREGISTERED:
                return True, "rejected-unregistered-verdict"
            if registration is Registration.PENDING:
                return False, "verdict-awaiting-registration"
            if self._is_evidence_job_handoff(ticket, comment.id):
                return True, "rejected-evidence-check-job"
        reported_round = _round_number(fields.get("round"))
        if self._over_cap(ticket, reported_round):
            return True, "rejected-over-cap"
        head = _matching_head(fields.get("head") or "", ticket.current_head)
        if head is None:
            return True, "stale-revise"
        with self._connect() as connection:
            prior = self._prior_revise(connection, ticket, comment)
        if prior is not None:
            return self._finish_revise(ticket, comment, *prior)
        if "unsat" in fields:
            return self._t3_unsat(
                ticket, comment, fields["unsat"], reported_round, evidence_check=evidence_check
            )
        qa = None
        match self.qa.gate(ticket, "REVISE", head, since=comment.created_at):
            case Wait(outcome):
                return False, outcome
            case ReviewFix(report_id, drift_report_id):
                if drift_report_id is not None:
                    self.qa.wake_skill_drift(ticket, drift_report_id, head)
                if report_id is not None:
                    qa = self.qa.fix(ticket, report_id)
        settled = None
        if dispute := _brief_only_dispute(comment, fields, qa):
            ci = ticket.ci.get(head)
            if (
                ticket.factory.start_before_ci
                and ci is not None
                and ci.status == "failure"
                and self._current_revise_round(ticket, reported_round)
            ):
                settled = self._settled_red(ticket, comment, head, ci)
                if isinstance(settled, str):
                    return False, f"revise-{settled}"
                ci = settled
            if ci is None or ci.status != "failure":
                return self._t3_unsat(ticket, comment, dispute, reported_round)
        qa_ids = frozenset(qa.failed) if qa is not None else frozenset()
        match self._convergence(ticket, comment, reported_round, qa_ids):
            case Repeated() as repeated:
                return self._t3_repeat(
                    ticket,
                    comment,
                    repeated,
                    reported_round,
                    qa=qa,
                    evidence_check=evidence_check,
                )
            case convergence:
                ci_failure: tuple[str, ...] = ()
                if ticket.factory.start_before_ci:
                    gate = self._revise_ci_gate(ticket, comment, reported_round, settled)
                    if gate.outcome is not None:
                        return gate.outcome
                    ci_failure = gate.ci_failure
                return self._spend_review_round(
                    ticket,
                    comment,
                    reported_round,
                    ci_failure=ci_failure,
                    qa=qa,
                    convergence=convergence,
                    evidence_check=evidence_check,
                )

    @staticmethod
    def _prior_revise(
        connection: sqlite3.Connection, ticket: TrackedTicket, comment: Comment
    ) -> tuple[str, str] | None:
        row = connection.execute(
            """
            SELECT outcome, workflow_state FROM review_events
            JOIN ticket_state USING (repo, ticket_id)
            WHERE repo = ? AND ticket_id = ? AND comment_id = ?
            """,
            (ticket.repo.lower(), ticket.ticket_id, comment.id),
        ).fetchone()
        return (row["outcome"], row["workflow_state"]) if row is not None else None

    def _spend_review_round(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reported_round: int | None,
        *,
        convergence: Continue | Stalled,
        ci_failure: tuple[str, ...] = (),
        qa: QaFix | None = None,
        from_approve: bool = False,
        accepted_ready: bool = False,
        evidence_check: bool = False,
    ) -> tuple[bool, str]:
        outcome, state = self._record_revise(
            ticket,
            comment,
            reported_round,
            ci_failure,
            qa,
            from_approve,
            convergence=convergence,
            accepted_ready=accepted_ready,
            evidence_check=evidence_check,
        )
        return self._finish_revise(ticket, comment, outcome, state)

    def _finish_revise(
        self, ticket: TrackedTicket, comment: Comment, outcome: str, state: str | None
    ) -> tuple[bool, str]:
        if state is None:
            self._wake_comment_problem(ticket, comment, "stale", outcome)
            return True, outcome
        if outcome == "capped-review" and state == "capped" and self.review.wake_capped(ticket, comment):
            return True, outcome
        self._write_state_label(ticket, state)
        return True, outcome

    def _record_revise(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reported_round: int | None,
        ci_failure: tuple[str, ...],
        qa: QaFix | None = None,
        from_approve: bool = False,
        *,
        convergence: Continue | Stalled,
        accepted_ready: bool = False,
        evidence_check: bool = False,
    ) -> tuple[str, str | None]:
        ticket = self._fresh_issue(ticket)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = self._prior_revise(connection, ticket, comment)
            if prior is not None:
                if accepted_ready:
                    self._capture_upkeep(connection, ticket, ticket.current_head, merged=False)
                connection.commit()
                return prior
            connection.execute(
                """
                INSERT OR IGNORE INTO ticket_state (
                    repo, ticket_id, gate_count, stuck, generation
                ) VALUES (?, ?, 0, 0, 1)
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            )
            state = connection.execute(
                """
                SELECT workflow_state, review_round, generation, cap_extra, stuck
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            assert state is not None
            round_number = int(state["review_round"]) + 1
            cap = self._effective_cap(ticket, connection)
            allowed = APPROVE_ROUND_STATES if (from_approve or evidence_check) else REVISE_ROUND_STATES
            if (
                state["workflow_state"] not in allowed
                or reported_round != round_number
            ):
                connection.commit()
                return "stale-revise", None
            if accepted_ready:
                self._capture_upkeep(connection, ticket, ticket.current_head, merged=False)
            granted = (
                self.review.auto_granted_cap_extra(ticket, state, convergence)
                if round_number >= cap and not answers_rebase_review(connection, ticket, round_number)
                else None
            )
            if granted is not None:
                cap += 1
            next_state = "capped" if isinstance(convergence, Stalled) or round_number >= cap else "fixing"
            answered = None
            if next_state == "fixing":
                detail = self._job_detail(
                    ticket,
                    action="fix",
                    head=ticket.current_head,
                    round_number=round_number + 1,
                    cap=cap,
                    instruction=qa.link if from_approve and qa is not None else _comment_link(comment),
                    ci_failure=ci_failure,
                    qa_findings=qa,
                    connection=connection,
                )
                request = JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="fix",
                    recipient=ticket.factory.builder_harness,
                    source_comment_id=comment.id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=int(state["generation"]),
                    head=ticket.current_head,
                    detail=detail,
                )
                _, answered = self._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    request,
                    dedupe_key=(
                        f"t3:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}"
                    ),
                )
            now = self.queue.now()
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                next_state,
                source="t3",
                at=now,
                also={
                    "review_round": round_number,
                    "cap_extra": (
                        int(state["cap_extra"]) if granted is None else granted
                    ),
                },
            )
            outcome = (
                "capped-review"
                if next_state == "capped"
                else "answered-fix"
                if answered is not None
                else "queued-review-fix"
            )
            if evidence_check:
                _retire_superseded_approves(connection, ticket, comment, round_number, now)
                if state["workflow_state"] == "merge-queue":
                    self._clear_approval(connection, ticket, outcome)
            qa_report_id = report_id_column(qa)
            qa_run_id = unique_primary_qa_run(
                connection, (ticket.repo.lower(), ticket.ticket_id), ticket.current_head, qa_report_id
            )
            connection.execute(
                """
                INSERT INTO review_events (
                    repo, ticket_id, comment_id, outcome, qa_failed,
                    qa_report_id, qa_head, qa_run_id, qa_report_revision, stop, finding_ids
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket.repo.lower(),
                    ticket.ticket_id,
                    comment.id,
                    outcome,
                    failed_column(qa),
                    qa_report_id,
                    ticket.current_head if qa_report_id is not None else None,
                    qa_run_id,
                    report_revision_for(ticket, qa_report_id),
                    "stalled" if next_state == "capped" and isinstance(convergence, Stalled) else None,
                    json.dumps(sorted(verdict_blocking(comment))),
                ),
            )
            if granted is not None:
                self.review.record_auto_extra(
                    connection,
                    ticket,
                    comment,
                    granted,
                    convergence,
                    round_number=round_number,
                    cap=cap,
                )
            self.followups.record(connection, ticket, comment, round_number)
            connection.commit()
        return outcome, next_state

    def _t3_unsat(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        dispute: str | Mapping[str, str],
        reported_round: int | None,
        *,
        evidence_check: bool = False,
    ) -> tuple[bool, str]:
        key = (ticket.repo.lower(), ticket.ticket_id)
        disputed = frozenset({dispute}) if isinstance(dispute, str) else frozenset(dispute)
        question = self._stop_question(ticket, comment, "unsat", disputed)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = self._prior_revise(connection, ticket, comment)
            if prior is not None:
                connection.commit()
                return self._finish_revise(ticket, comment, *prior)
            state = connection.execute(
                """
                SELECT workflow_state, review_round, generation FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                key,
            ).fetchone()
            allowed = APPROVE_ROUND_STATES if evidence_check else REVISE_ROUND_STATES
            if (
                state is None
                or state["workflow_state"] not in allowed
                or reported_round != int(state["review_round"]) + 1
            ):
                connection.commit()
                self._wake_comment_problem(ticket, comment, "stale", "stale-revise")
                return True, "stale-revise"
            if isinstance(dispute, str):
                summary = self._criterion_text(connection, ticket, comment, dispute)
            else:
                ci = ticket.ci.get(ticket.current_head)
                if ticket.factory.start_before_ci and (ci is None or ci.status == "pending"):
                    return False, "revise-ci-pending"
                summary = ", ".join(
                    f"{finding_id} (brief-only): {dispute[finding_id]}"
                    for finding_id in sorted(dispute, key=lambda name: int(name[2:]))
                )
            generation = int(state["generation"])
            now = self.queue.now()
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "waiting-max",
                source="t3-unsat",
                at=now,
                also={
                    "paused_action": "review",
                    "paused_recipient": ticket.factory.reviewer_harness,
                    "paused_head": ticket.current_head,
                    "paused_generation": generation,
                    "paused_question_id": comment.id,
                },
            )
            if evidence_check:
                _retire_superseded_approves(
                    connection, ticket, comment, int(state["review_round"]) + 1, now
                )
                if state["workflow_state"] == "merge-queue":
                    self._clear_approval(connection, ticket, "waiting-max-unsat")
            connection.execute(
                """
                INSERT INTO review_events (repo, ticket_id, comment_id, outcome, finding_ids)
                VALUES (?, ?, ?, 'waiting-max-unsat', ?)
                """,
                (*key, comment.id, json.dumps(sorted(verdict_blocking(comment)))),
            )
            self.queue.enqueue_in_transaction(
                connection,
                self._grok_request(
                    JobRequest(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        action="clarify",
                        recipient="grok",
                        source_comment_id=comment.id,
                        timeout_seconds=ticket.job_timeout_minutes * 60,
                        generation=generation,
                        head=ticket.current_head,
                        detail=self._project_wake_detail(
                            ticket,
                            f"criterion-unsatisfiable: {summary}, {_comment_link(comment)}",
                            question=question,
                        ),
                    )
                ),
                dedupe_key=f"t3-unsat:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}",
            )
            connection.commit()
        self._write_state_label(ticket, "waiting-max")
        return True, "waiting-max-unsat"

    @staticmethod
    def _criterion_text(
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        criterion_id: str,
    ) -> str:
        rows = connection.execute(
            """
            SELECT id, head, detail FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
            ORDER BY coalesce(handoff_comment_id = ?, 0) DESC, created_at DESC, rowid DESC
            """,
            (ticket.repo.lower(), ticket.ticket_id, comment.id),
        ).fetchall()
        review = next(
            (row for row in rows if _matching_head(str(row["head"] or ""), ticket.current_head)),
            None,
        )
        detail = (
            json.loads(job_detail.load_row(connection, review["id"], review["detail"]) or "{}")
            if review is not None
            else {}
        )
        criteria = detail.get("evidence", {}).get("criteria", {}).get("criteria", [])
        text = next((item["text"] for item in criteria if item["id"] == criterion_id), None)
        if text is None:
            return f"{criterion_id} (not in the criteria)"
        return f"{criterion_id}: {text}"

    def _current_revise_round(self, ticket: TrackedTicket, reported_round: int | None) -> bool:
        state, completed = self._review_context(ticket)
        return state in REVISE_ROUND_STATES and reported_round == completed + 1

    def _revise_ci_gate(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reported_round: int | None,
        settled: CIResult | None,
    ) -> ReviseCIGate:
        if not self._current_revise_round(ticket, reported_round):
            return ReviseCIGate()
        head = ticket.current_head
        assert head is not None
        if settled is None:
            result = ticket.ci.get(head)
            if result is None or result.status == "pending":
                return ReviseCIGate(outcome=(False, "revise-ci-pending"))
            if result.status == "not-run":
                return ReviseCIGate()
            settled = self._settled_red(ticket, comment, head, result)
            if isinstance(settled, str):
                return ReviseCIGate(outcome=(False, f"revise-{settled}"))
        _status, count = self._record_ci_result(ticket, head, settled.status)
        if settled.status == "success":
            return ReviseCIGate()
        if self._mark_stuck_on_third_red(ticket, comment, head, count):
            return ReviseCIGate(outcome=(True, "stuck-ci-red-3"))
        return ReviseCIGate(ci_failure=red_checks(ticket, head))
