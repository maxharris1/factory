
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Literal

from lib.dispatch.bookkeeping import locked_write
from lib.dispatch.constants import UNANNOUNCED_AFTER_CAP
from lib.dispatch.decisions import Decision, chosen_words, explicit_choice, record_decisions
from lib.dispatch.helpers import _comment_link, _matching_head, _scope, grant_open, red_checks
from lib.dispatch.plan import SIZE_APPROVAL_STALE
from lib.dispatch.qa import QaEvidence, _scenario_rows, report_revision, unique_primary_qa_run
from lib.dispatch.retry import _has_running_job
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.shared_rules import (
    OVERRULE,
    Stop,
    _approved_round,
    _format_choice,
    _held_kind,
    _held_row,
    _repeat_finding,
    _starts_with_option,
)
from lib.dispatch.types import Comment, RouteError, RoundGrant, TrackedTicket
from lib.handoff import HandoffError, parse_comment
from lib.queue import JobRequest


def _carried_qa_evidence(
    prior: dict[str, object] | None, source: str | None
) -> QaEvidence | None:
    """Keep the QA report attached when resuming or overruling a qa-evidence review."""
    if source != "qa-evidence" or not isinstance(prior, dict):
        return None
    evidence = prior.get("evidence")
    qa = evidence.get("qa") if isinstance(evidence, dict) else None
    if not isinstance(qa, dict) or not isinstance(qa.get("report_id"), str):
        return None
    return QaEvidence(
        report_id=qa["report_id"],
        result=qa["result"] if isinstance(qa.get("result"), str) else None,
        report_url=qa["report_url"] if isinstance(qa.get("report_url"), str) else None,
        evidence_url=qa["evidence_url"] if isinstance(qa.get("evidence_url"), str) else None,
    )


class ResumeMixin:
    def _overrule_stop(
        self,
        ticket: TrackedTicket,
        comment: Comment,
    ) -> tuple[bool, str] | None:
        explicit = explicit_choice(comment.body)
        is_explicit_overrule = explicit is not None and explicit[0].lower() == OVERRULE.name.lower()
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._fresh_issue(ticket)
        with self._connect() as connection:
            replayed, state = _overrule_state(connection, key, comment)
        if replayed:
            stopped: int | Literal["rejected-overrule-state"] | None = int(state["review_round"]) + 1
        else:
            held = self._held_stop(ticket)
            if held is None or held[0] == "unsat":
                if not self.holds.may_lift_cap(comment.author):
                    return None
                choice = _overrule_choice(comment.body)
                blocked = self._blocked_qa_evidence(ticket) if choice is not None else None
                if blocked is None:
                    return (True, "rejected-overrule-state") if is_explicit_overrule else None
                return self._overrule_blocked(ticket, comment, *blocked, choice)
            if not self.holds.may_lift_cap(comment.author):
                return None
            stop, verdict = held
            decision = self._stop_decision(ticket, verdict, stop, comment, "Another round")
            if not decision.choice.lower().startswith(OVERRULE.name.lower()):
                return None
            try:
                self._require_cross_family_review(ticket, comment.id)
            except RouteError as error:
                self._reject_route(ticket, error)
                return False, "overrule-route-rejected"

            def overrule(connection: sqlite3.Connection) -> int | Literal["rejected-overrule-state"] | None:
                replayed, state = _overrule_state(connection, key, comment)
                if replayed:
                    return int(state["review_round"]) + 1
                row = _held_row(connection, ticket)
                if row is None or (row["comment_id"], _held_kind(row)) != (verdict.id, stop):
                    return "rejected-overrule-state" if is_explicit_overrule else None
                if _has_running_job(connection, key):
                    return "rejected-overrule-state"
                round_number = int(state["review_round"])
                now = self.queue.now()
                planned = _plan_qa_overrules(
                    connection,
                    ticket,
                    stop=stop,
                    verdict_id=verdict.id,
                    choice=decision.choice,
                    comment=comment,
                    paused_head=state["paused_head"],
                    overruled_at=now,
                )
                if planned == "reject":
                    return "rejected-overrule-state"
                record_decisions(connection, ticket, verdict.id, [decision])
                if planned:
                    _insert_qa_overrules(connection, planned)
                connection.execute(
                    """
                    INSERT INTO review_events (repo, ticket_id, comment_id, outcome)
                    VALUES (?, ?, ?, 'overruled-finding')
                    """,
                    (*key, comment.id),
                )
                prior = self._resumed_step_detail(connection, ticket, comment, "review", verdict.id)
                update, review_rebase, prior_source = self._review_scope(
                    prior, ticket.current_head, keep_source=True
                )
                self._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    JobRequest(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        action="review",
                        recipient=ticket.factory.reviewer_harness,
                        source_comment_id=comment.id,
                        timeout_seconds=ticket.job_timeout_minutes * 60,
                        generation=int(state["generation"]),
                        head=ticket.current_head,
                        detail=self._job_detail(
                            ticket,
                            action="review",
                            head=ticket.current_head,
                            round_number=round_number,
                            instruction="\n".join([_comment_link(verdict), _comment_link(comment)]),
                            update=update,
                            rebase=review_rebase,
                            connection=connection,
                        ),
                    ),
                    dedupe_key=f"t1:{_scope(ticket.repo, ticket.ticket_id)}:review:{comment.id}",
                    qa=_carried_qa_evidence(prior, prior_source),
                )
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    "review",
                    source="overrule-review",
                    at=now,
                    also={
                        "review_round": round_number - 1,
                        "paused_action": None,
                        "paused_recipient": None,
                        "paused_head": None,
                        "paused_generation": None,
                        "paused_question_id": None,
                    },
                )
                return round_number

            stopped = locked_write(self._connect, overrule, site="_overrule_stop", ledger=self.lock_ledger)
            if stopped == "rejected-overrule-state":
                return True, "rejected-overrule-state"
            if stopped is None:
                return None
        self._write_state_label(ticket, "review")
        self.qa.enqueue(ticket, comment, head=ticket.current_head, review_round=stopped)
        return True, "overruled-finding"

    def _blocked_qa_evidence(self, ticket: TrackedTicket) -> tuple[Comment, str] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT review_events.comment_id FROM ticket_state
                JOIN review_events
                  ON review_events.repo = ticket_state.repo
                 AND review_events.ticket_id = ticket_state.ticket_id
                WHERE ticket_state.repo = ? AND ticket_state.ticket_id = ?
                  AND ticket_state.workflow_state = 'blocked'
                  AND review_events.outcome = 'blocked-review'
                ORDER BY review_events.rowid DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if row is None:
            return None
        verdict = next((item for item in ticket.comments if item.id == row["comment_id"]), None)
        if verdict is None:
            return None
        fields = parse_comment(verdict.body).as_dict()
        return (verdict, fields.get("head") or "") if fields.get("check") == "qa-evidence" else None

    def _overrule_blocked(
        self, ticket: TrackedTicket, comment: Comment, verdict: Comment, blocked_head: str, choice: str
    ) -> tuple[bool, str]:
        go_head = _go_head(comment.body)
        if _matching_head(blocked_head, ticket.current_head) is None or (
            go_head is not None and _matching_head(go_head, ticket.current_head) is None
        ):
            return True, "rejected-overrule-state"
        decision = Decision(
            f"The QA evidence check at {blocked_head} came back BLOCKED ({_comment_link(verdict)}).",
            (OVERRULE.name,),
            choice,
            comment.author,
            comment.created_at,
            comment.url,
            comment.id,
            0,
        )
        try:
            outcome = self._queue_blocked_review(ticket, comment, overrule=(verdict.id, decision))
        except RouteError as error:
            self._reject_route(ticket, error)
            return False, "overrule-route-rejected"
        if outcome != "overruled-finding":
            return True, "rejected-overrule-state"
        self._write_state_label(ticket, "review")
        self.qa.enqueue(
            ticket, comment, head=ticket.current_head, review_round=self._review_context(ticket)[1] + 1
        )
        return True, outcome

    def _resume_after_cap(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        *,
        building: bool = False,
    ) -> tuple[bool, str] | None:
        """A trusted go on a capped ticket: Max's OK for one more round (#105).

        One transaction raises cap_extra by 1, moves the ticket to fixing
        and queues the fix, keyed on the go comment so every go Max relays
        queues exactly one fix. A handed-off ticket whose next round T2
        would flag ready-after-cap resumes the same way (#118): the approved
        round counts as completed and the approval is cleared, as a T2
        re-entry does. Inside the cap a building go on a ship: handoff
        ticket reopens it the same way, without cap_extra (#1197). None
        when none of these holds. A go holds.may_lift_cap refuses wakes Grok
        once with go-not-from-approver and changes nothing (#122, #174).
        """
        lifted = self._apply_round_grant(ticket, RoundGrant.approver(comment, building=building))
        if lifted is None:
            return None
        outcome, queued, reopened = lifted
        if outcome == "go-not-from-approver":
            self._wake_comment_problem(ticket, comment, outcome, outcome)
            return True, outcome
        self._after_lift(ticket, queued, reopened)
        return True, outcome

    def _reopen_on_reviews(self, ticket: TrackedTicket) -> None:
        if ticket.factory.ship != "handoff" or not ticket.reviews:
            return
        with self._connect() as connection:
            row = connection.execute(
                "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            replayed = {
                str(item["comment_id"])
                for item in connection.execute(
                    "SELECT comment_id FROM review_events"
                    " WHERE repo = ? AND ticket_id = ? AND comment_id LIKE 'review:%'",
                    (ticket.repo.lower(), ticket.ticket_id),
                )
            }
            unlabelled = [
                str(item["comment_id"])
                for item in connection.execute(
                    """
                    SELECT comment_id FROM review_events
                    WHERE repo = ? AND ticket_id = ? AND comment_id LIKE 'review:%'
                      AND outcome = 'queued-fix'
                      AND NOT EXISTS (
                        SELECT 1 FROM handled_comments
                        WHERE handled_comments.repo = review_events.repo
                          AND handled_comments.ticket_id = review_events.ticket_id
                          AND handled_comments.comment_id = review_events.comment_id
                      )
                    """,
                    (ticket.repo.lower(), ticket.ticket_id),
                )
            ]
        for comment_id in unlabelled:
            self._after_lift(ticket, queued=False, reopened=False)
            self._mark_handled(ticket, comment_id, "queued-fix")
        if row is None or row["workflow_state"] != "handed-off":
            return
        approved_at = self._shipped_approval_at(ticket)
        if approved_at is None:
            return
        reviewers = {login.casefold() for login in ticket.factory.human_reviewers}
        for review in sorted(ticket.reviews, key=lambda item: (item.submitted_at, int(item.id))):
            if (
                review.state != "CHANGES_REQUESTED"
                or review.submitted_at <= approved_at
                or f"review:{review.id}" in replayed
                or not (self.approvals.may_approve(review.author) or review.author.casefold() in reviewers)
            ):
                continue
            comment = Comment(
                id=f"review:{review.id}",
                author=review.author,
                body="",
                created_at=review.submitted_at,
                url=review.url,
            )
            lifted = self._apply_round_grant(ticket, RoundGrant.approver(comment, building=True), trusted_review=True)
            if lifted is not None and lifted[1]:
                self._after_lift(ticket, queued=True, reopened=True)
                self._mark_handled(ticket, comment.id, "queued-fix")
                return

    def _after_lift(self, ticket: TrackedTicket, queued: bool, reopened: bool) -> None:
        if self._review_context(ticket)[0] != "fixing":
            return
        if queued:
            self.clear_attention(ticket.repo, ticket.ticket_id, "ready-after-cap")
            self.clear_attention(ticket.repo, ticket.ticket_id, UNANNOUNCED_AFTER_CAP)
        if reopened:
            self.linear_states.reopen(ticket)
        self._write_state_label(ticket, "fixing")

    def _apply_round_grant(
        self,
        ticket: TrackedTicket,
        grant: RoundGrant,
        *,
        trusted_review: bool = False,
    ) -> tuple[str, bool, bool] | None:
        scope = _scope(ticket.repo, ticket.ticket_id)
        ticket = self._fresh_issue(ticket)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                """
                SELECT outcome FROM review_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, grant.key),
            ).fetchone()
            if prior is not None:
                connection.commit()
                return str(prior["outcome"]), False, False
            row = connection.execute(
                """
                SELECT workflow_state, review_round, cap_extra, generation
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if row is None or row["workflow_state"] not in ("capped", "handed-off"):
                connection.commit()
                return None
            handed_off = row["workflow_state"] == "handed-off"
            if trusted_review and not handed_off:
                connection.commit()
                return None
            completed = int(row["review_round"])
            reopen = False
            if handed_off:
                completed = _approved_round(self._shipped_approval(ticket), completed)
                if completed + 1 <= self._effective_cap(ticket, connection):
                    if not grant.building or ticket.factory.ship != "handoff":
                        connection.commit()
                        return None
                    reopen = True
                elif trusted_review:
                    connection.execute(
                        """
                        INSERT INTO review_events (repo, ticket_id, comment_id, outcome)
                        VALUES (?, ?, ?, 'changes-requested-after-cap')
                        """,
                        (ticket.repo.lower(), ticket.ticket_id, grant.key),
                    )
                    self._flag_attention_once(
                        connection,
                        ticket.repo,
                        ticket.ticket_id,
                        "changes-requested-after-cap",
                        _comment_link(grant.trigger),
                    )
                    connection.commit()
                    return "changes-requested-after-cap", False, False
            if (
                grant.released_by == "approver"
                and not trusted_review
                and not self.holds.may_lift_cap(grant.trigger.author)
            ):
                connection.commit()
                return "go-not-from-approver", False, False
            cap_extra = int(row["cap_extra"]) + (0 if reopen else 1)
            capping = connection.execute(
                """
                SELECT comment_id FROM review_events
                WHERE repo = ? AND ticket_id = ? AND outcome = 'capped-review'
                ORDER BY rowid DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if grant.released_by == "engine" and (
                handed_off or not grant_open(connection, ticket, grant, capping and capping["comment_id"])
            ):
                connection.commit()
                return None
            verdict = _comment_link(grant.trigger) if handed_off else None
            if capping is not None and not handed_off:
                stop = next((item for item in ticket.comments if item.id == capping["comment_id"]), None)
                verdict = _comment_link(stop) if stop is not None else f"comment:{capping['comment_id']}"
                if stop is not None and grant.released_by == "approver":
                    record_decisions(
                        connection,
                        ticket,
                        stop.id,
                        [
                            self._stop_decision(
                                ticket, stop, self._capped_stop(ticket, stop), grant.trigger, "Another round"
                            )
                        ],
                    )
            self._enqueue_step(
                connection,
                ticket,
                grant.trigger,
                JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="fix",
                    recipient=ticket.factory.builder_harness,
                    source_comment_id=grant.trigger.id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=int(row["generation"]),
                    head=ticket.current_head,
                    detail=self._job_detail(
                        ticket,
                        action="fix",
                        head=ticket.current_head,
                        round_number=completed + 1,
                        cap=self._config_cap(ticket, connection) + cap_extra,
                        instruction=verdict,
                        resume=True,
                        kind="reopen" if reopen else None,
                        source="review" if trusted_review else None,
                        ci_failure=red_checks(ticket, ticket.current_head),
                        connection=connection,
                    ),
                ),
                dedupe_key=f"t1:{scope}:fix:{grant.key}",
            )
            cleared = {"cap_extra": cap_extra} | (
                {
                    "review_round": completed,
                    "approved_head": None,
                    "approved_at": None,
                    "approve_comment_id": None,
                    "update_failures": 0,
                    "update_from_head": None,
                }
                if handed_off
                else {}
            )
            if reopen:
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    "fixing",
                    source="handoff-reopen",
                    at=self.queue.now(),
                    also=cleared | {"reopen_hold": _reopen_hold(connection, ticket)},
                )
            else:
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    "fixing",
                    source="cap-resume",
                    at=self.queue.now(),
                    also=cleared,
                )
            connection.execute(
                """
                INSERT INTO review_events (repo, ticket_id, comment_id, outcome)
                VALUES (?, ?, ?, 'queued-fix')
                """,
                (ticket.repo.lower(), ticket.ticket_id, grant.key),
            )
            connection.commit()
        return "queued-fix", True, reopen

    def _resume_after_blocked(
        self,
        ticket: TrackedTicket,
        comment: Comment,
    ) -> tuple[bool, str] | None:
        """An approver's go on a blocked ticket queues a fresh review (#188).

        The review runs at the same head and round the BLOCKED named, keyed
        on the go. None when the ticket is not blocked. A go holds.may_lift_cap
        refuses wakes Grok once with go-not-from-approver and changes nothing.
        """
        try:
            outcome = self._queue_blocked_review(ticket, comment)
        except RouteError as error:
            self._reject_route(ticket, error)
            return False, "blocked-route-rejected"
        if outcome is None:
            return None
        if outcome == "go-not-from-approver":
            self._wake_comment_problem(ticket, comment, outcome, outcome)
            return True, outcome
        self._write_state_label(ticket, "review")
        self.qa.enqueue(
            ticket,
            comment,
            head=ticket.current_head,
            review_round=self._review_context(ticket)[1] + 1,
        )
        return True, outcome

    def _queue_blocked_review(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        *,
        overrule: tuple[str, Decision] | None = None,
    ) -> str | None:
        scope = _scope(ticket.repo, ticket.ticket_id)
        ticket = self._fresh_issue(ticket)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                """
                SELECT outcome FROM review_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND outcome IN ('queued-blocked-review', 'overruled-finding')
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id),
            ).fetchone()
            if prior is not None:
                connection.commit()
                return str(prior["outcome"])
            row = connection.execute(
                """
                SELECT workflow_state, review_round, generation
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if row is None or row["workflow_state"] != "blocked":
                connection.commit()
                return None
            if not self.holds.may_lift_cap(comment.author):
                connection.commit()
                return "go-not-from-approver"
            self._require_cross_family_review(ticket, comment.id, connection=connection)
            blocking = connection.execute(
                """
                SELECT comment_id FROM review_events
                WHERE repo = ? AND ticket_id = ? AND outcome = 'blocked-review'
                ORDER BY rowid DESC LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if overrule is not None:
                if blocking is None or blocking["comment_id"] != overrule[0]:
                    connection.commit()
                    return "rejected-overrule-state"
                record_decisions(connection, ticket, overrule[0], [overrule[1]])
            links = [
                _comment_link(item)
                for item in ticket.comments
                if blocking is not None and item.id == blocking["comment_id"]
            ]
            prior_detail = self._resumed_step_detail(
                connection,
                ticket,
                comment,
                "review",
                str(blocking["comment_id"]) if blocking is not None else None,
            )
            update, review_rebase, source = self._review_scope(prior_detail, ticket.current_head)
            self._enqueue_step(
                connection,
                ticket,
                comment,
                JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="review",
                    recipient=ticket.factory.reviewer_harness,
                    source_comment_id=comment.id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=int(row["generation"]),
                    head=ticket.current_head,
                    detail=self._job_detail(
                        ticket,
                        action="review",
                        head=ticket.current_head,
                        round_number=int(row["review_round"]) + 1,
                        instruction="\n".join([*links, _comment_link(comment)]),
                        update=update,
                        rebase=review_rebase,
                        source=source,
                        connection=connection,
                    ),
                ),
                dedupe_key=f"t1:{scope}:review:{comment.id}",
                qa=_carried_qa_evidence(prior_detail, source),
            )
            if overrule is None:
                write_workflow_state(
                    connection, ticket.repo, ticket.ticket_id, "review",
                    source="blocked-resume", at=self.queue.now(),
                )
                outcome = "queued-blocked-review"
            else:
                write_workflow_state(
                    connection, ticket.repo, ticket.ticket_id, "review",
                    source="blocked-overrule", at=self.queue.now(),
                )
                outcome = "overruled-finding"
            connection.execute(
                "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)",
                (ticket.repo.lower(), ticket.ticket_id, comment.id, outcome),
            )
            connection.commit()
        return outcome

    def _fix_unsat_revise(
        self,
        ticket: TrackedTicket,
        comment: Comment,
    ) -> tuple[bool, str] | None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        ticket = self._fresh_issue(ticket)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replayed = connection.execute(
                """
                SELECT 1 FROM review_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND outcome = 'queued-fix'
                """,
                (*key, comment.id),
            ).fetchone()
            if replayed is None:
                row = connection.execute(
                    """
                    SELECT ticket_state.review_round, ticket_state.cap_extra,
                           ticket_state.generation, ticket_state.paused_question_id
                    FROM ticket_state
                    JOIN review_events
                      ON review_events.repo = ticket_state.repo
                     AND review_events.ticket_id = ticket_state.ticket_id
                     AND review_events.comment_id = ticket_state.paused_question_id
                    WHERE ticket_state.repo = ? AND ticket_state.ticket_id = ?
                      AND ticket_state.workflow_state = 'waiting-max'
                      AND review_events.outcome = 'waiting-max-unsat'
                    """,
                    key,
                ).fetchone()
                if row is None or not self.holds.may_lift_cap(comment.author):
                    connection.commit()
                    return None
                counted_round = int(row["review_round"]) + 1
                at_cap = counted_round >= self._effective_cap(ticket, connection)
                cap_extra = int(row["cap_extra"]) + (1 if at_cap else 0)
                stop = next((item for item in ticket.comments if item.id == row["paused_question_id"]), None)
                verdict = _comment_link(stop) if stop is not None else f"comment:{row['paused_question_id']}"
                if stop is not None:
                    record_decisions(
                        connection,
                        ticket,
                        stop.id,
                        [self._stop_decision(ticket, stop, "unsat", comment, "Fix round")],
                    )
                self._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    JobRequest(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        action="fix",
                        recipient=ticket.factory.builder_harness,
                        source_comment_id=comment.id,
                        timeout_seconds=ticket.job_timeout_minutes * 60,
                        generation=int(row["generation"]),
                        head=ticket.current_head,
                        detail=self._job_detail(
                            ticket,
                            action="fix",
                            head=ticket.current_head,
                            round_number=counted_round + 1,
                            cap=self._config_cap(ticket, connection) + cap_extra,
                            instruction=verdict,
                            resume=True,
                            ci_failure=red_checks(ticket, ticket.current_head),
                            connection=connection,
                        ),
                    ),
                    dedupe_key=f"t1:{_scope(ticket.repo, ticket.ticket_id)}:fix:{comment.id}",
                )
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    "fixing",
                    source="unsat-fix",
                    at=self.queue.now(),
                    also={
                        "review_round": counted_round,
                        "cap_extra": cap_extra,
                        "paused_action": None,
                        "paused_recipient": None,
                        "paused_head": None,
                        "paused_generation": None,
                        "paused_question_id": None,
                    },
                )
                connection.execute(
                    """
                    INSERT INTO review_events (repo, ticket_id, comment_id, outcome)
                    VALUES (?, ?, ?, 'queued-fix')
                    """,
                    (*key, comment.id),
                )
            connection.commit()
        self._write_state_label(ticket, "fixing")
        return True, "queued-fix"

    def _resume_for_max(
        self,
        ticket: TrackedTicket,
        comment: Comment,
    ) -> tuple[bool, str] | None:
        parked = self._parked_for_max(ticket)
        if parked is not None:
            if not self.holds.may_lift_cap(comment.author):
                self._wake_comment_problem(
                    ticket, comment, "go-not-from-approver", "go-not-from-approver"
                )
                return True, "go-not-from-approver"
            return self._resume_paused(
                ticket, comment, grant=RoundGrant.approver(comment) if parked == "repeat" else None
            )
        with self._connect() as connection:
            resumed = connection.execute(
                """
                SELECT 1 FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ?
                  AND source_comment_id = ? AND dedupe_key LIKE 't5:%'
                UNION ALL
                SELECT 1 FROM plan_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ? AND outcome = ?
                """,
                (*(ticket.repo.lower(), ticket.ticket_id, comment.id) * 2, SIZE_APPROVAL_STALE),
            ).fetchone()
        return None if resumed is None else self._resume_paused(ticket, comment)

    def _parked_for_max(
        self, ticket: TrackedTicket
    ) -> Literal["unsat", "repeat", "size"] | None:
        with self._connect() as connection:
            if connection.execute(
                """
                SELECT 1 FROM ticket_state
                JOIN plan_events
                  ON plan_events.repo = ticket_state.repo
                 AND plan_events.ticket_id = ticket_state.ticket_id
                 AND plan_events.comment_id = ticket_state.paused_question_id
                WHERE ticket_state.repo = ? AND ticket_state.ticket_id = ?
                  AND ticket_state.workflow_state = 'waiting-max'
                  AND plan_events.outcome = 'waiting-max-size'
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone() is not None:
                return "size"
            parked = connection.execute(
                """
                SELECT review_events.outcome FROM ticket_state
                JOIN review_events
                  ON review_events.repo = ticket_state.repo
                 AND review_events.ticket_id = ticket_state.ticket_id
                 AND review_events.comment_id = ticket_state.paused_question_id
                WHERE ticket_state.repo = ? AND ticket_state.ticket_id = ?
                  AND ticket_state.workflow_state = 'waiting-max'
                  AND review_events.outcome IN ('waiting-max-unsat', 'waiting-max-repeat')
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return None if parked is None else "unsat" if parked["outcome"] == "waiting-max-unsat" else "repeat"


def _overrule_state(
    connection: sqlite3.Connection, key: tuple[str, str], comment: Comment
) -> tuple[bool, sqlite3.Row | None]:
    replayed = connection.execute(
        """
        SELECT 1 FROM review_events
        WHERE repo = ? AND ticket_id = ? AND comment_id = ?
          AND outcome = 'overruled-finding'
        """,
        (*key, comment.id),
    ).fetchone()
    state = connection.execute(
        "SELECT review_round, generation, paused_head FROM ticket_state WHERE repo = ? AND ticket_id = ?",
        key,
    ).fetchone()
    return replayed is not None, state


_TARGET_ID = r"(?:qa|f)-[1-9][0-9]*"
_EXPLICIT_TARGET_ID = re.compile(rf"(?<![\w-])(?:{_TARGET_ID})(?![\w-])", re.IGNORECASE)
_TARGET_HINT = re.compile(
    r"(?<![\w-])(?:"
    r"(?:qa|f)-(?![a-z])"
    r"|(?:qa|f)(?:[ \t_#]+|(?=[0-9]))[0-9]"
    r"|(?:scenario|finding)[ \t]*#?[ \t]*[0-9]"
    r")",
    re.IGNORECASE,
)
_MALFORMED_ID_START = re.compile(
    r"^(?:`|\*\*)?(?:qa|f)-(?:0[0-9]*|[1-9][0-9]*(?:[a-z_]|-[0-9]|\.[0-9])|(?![1-9a-z]))",
    re.IGNORECASE,
)
_LOOSE_TARGET_START = re.compile(
    r"^(?:`|\*\*)?(?:"
    r"(?:qa|f)(?:[ \t_#]+|(?=[0-9]))[0-9]+(?:[a-z_][a-z0-9_]*)?"
    r"|(?:scenario|finding)[ \t]*#?[ \t]*[0-9]+(?:[a-z_][a-z0-9_]*)?"
    r")(?:`|\*\*)?",
    re.IGNORECASE,
)
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_WRAPPED_TARGET = rf"(?:`{_TARGET_ID}`|\*\*{_TARGET_ID}\*\*|{_TARGET_ID}(?![\w-]))"
_TARGET_LIST_SEP = r"(?:[ \t]*,[ \t]*(?:(?:and|&)[ \t]+)?|[ \t]+(?:and|&)[ \t]+)"
_TARGET_LIST = rf"{_WRAPPED_TARGET}(?:{_TARGET_LIST_SEP}{_WRAPPED_TARGET})*"
_EXPLICIT_LABEL = (
    r"(?:\*\*(?:targets?|findings?|scenarios?)\*\*[ \t]*(?::[ \t]*|\n[ \t]*)"
    r"|\*\*(?:targets?|findings?|scenarios?):\*\*[ \t]*\n?[ \t]*"
    r"|(?:targets?|findings?|scenarios?)[ \t]*:[ \t]*)"
)
_EXPLICIT_LABEL_PREFIX = re.compile(rf"^{_EXPLICIT_LABEL}", re.IGNORECASE)
_TARGET_LABEL = (
    rf"(?:{_EXPLICIT_LABEL}"
    r"|overrule(?:[ \t]+(?:the[ \t]+)?(?:finding|scenario))?(?:[ \t]*[:.,;\-\u2013\u2014][ \t]*|[ \t]+))"
)
_TARGET_LABEL_PREFIX = re.compile(rf"^{_TARGET_LABEL}(?:`|\*\*)?", re.IGNORECASE)
_REASON_STARTER = r"(?:because|since|as|for|due[ \t]+to|given|while|though|although|per|but|except)\b"
_TARGET_END = (
    rf"(?:[ \t]+only)?(?=(?:[ \t]*(?:$|[\n:;,()\-\u2013\u2014]|\.(?![0-9]))|[ \t]+{_REASON_STARTER}))"
)
_LEADING_TARGETS = re.compile(
    rf"^(?:{_TARGET_LABEL})?"
    rf"(?:\([ \t]*(?P<paren_items>{_TARGET_LIST})[ \t]*\)|(?P<items>{_TARGET_LIST})){_TARGET_END}",
    re.IGNORECASE,
)
_TARGET_LIST_START = re.compile(
    rf"^(?:\([ \t]*{_TARGET_LIST}[ \t]*\)|{_TARGET_LIST})",
    re.IGNORECASE,
)
_TARGET_CLAUSE_END = re.compile(
    rf"^(?:[ \t]+only)?(?:"
    rf"[ \t]*(?:$|[\n:;,()\-\u2013\u2014]|\.(?![0-9]))"
    rf"|[ \t]+{_REASON_STARTER}"
    rf"|(?:[ \t]*[,+/|][ \t]*|[ \t]+(?:and|&|or)[ \t]+)(?:`|\*\*)?(?={_TARGET_HINT.pattern})"
    r")",
    re.IGNORECASE,
)
_OPTION_SEPARATOR = re.compile(r"^(?:[ \t]*[:.,;\-\u2013\u2014]\s*|\s+|(?=\())")
_EMPTY_PAREN = re.compile(r"^[ \t]*\([ \t]*\)")
_LIST_TARGET_CONTINUATION = re.compile(
    r"^[ \t]*(?:,[ \t]*(?:(?:and|&|or)[ \t]+)?|[ \t]+(?:and|&|or)[ \t]+)(?:`|\*\*)?",
    re.IGNORECASE,
)
_CLAUSE_OR_SENTENCE_SEP = re.compile(r"^[ \t]*(?:[:;\-\u2013\u2014][ \t]*|\([ \t]*|\.\s*|\n\s*)")
_ADDITIVE_TARGET_PREFIX = re.compile(
    r"^(?:(?:or|plus|also)[ \t]+|\+[ \t]*)(?:`|\*\*)?",
    re.IGNORECASE,
)
_CONJUNCTION_PREFIX = re.compile(r"^(?:and|&)[ \t]+", re.IGNORECASE)


@dataclass(frozen=True)
class _ParsedTargets:
    qa: frozenset[str] = frozenset()
    review: frozenset[str] = frozenset()
    unparsed: bool = False


def _starts_additional_target(after: str) -> bool:
    if _EXPLICIT_LABEL_PREFIX.match(after) is not None:
        return True
    label = _TARGET_LABEL_PREFIX.match(after)
    if label is not None and _TARGET_HINT.match(after[label.end() :]) is not None:
        return True
    additive = _ADDITIVE_TARGET_PREFIX.match(after)
    if additive is not None:
        return _TARGET_HINT.match(after[additive.end() :]) is not None
    conj = _CONJUNCTION_PREFIX.match(after)
    candidate = after[conj.end() :] if conj is not None else after
    if _MALFORMED_ID_START.match(candidate) is not None:
        return True
    loose = _LOOSE_TARGET_START.match(candidate)
    if loose is not None:
        return _TARGET_CLAUSE_END.match(candidate[loose.end() :]) is not None
    targets = _TARGET_LIST_START.match(candidate)
    if targets is not None:
        return _TARGET_CLAUSE_END.match(candidate[targets.end() :]) is not None
    return False


def _ambiguous_target_remainder(remainder: str) -> bool:
    cleaned = _EMPTY_PAREN.sub("", _URL.sub("", remainder), count=1)
    continuation = _LIST_TARGET_CONTINUATION.match(cleaned)
    if continuation is not None:
        return _TARGET_HINT.match(cleaned[continuation.end() :]) is not None
    clause = _CLAUSE_OR_SENTENCE_SEP.match(cleaned)
    if clause is not None:
        return _starts_additional_target(cleaned[clause.end() :])
    return False


def _explicit_overrule_targets(choice: str) -> _ParsedTargets:
    if not _starts_with_option(choice, OVERRULE.name):
        return _ParsedTargets()
    rest = choice[len(OVERRULE.name) :]
    if not rest.strip():
        return _ParsedTargets()
    separator = _OPTION_SEPARATOR.match(rest)
    if separator is None:
        return _ParsedTargets(unparsed=True)
    tail = rest[separator.end() :]
    if not tail.strip():
        return _ParsedTargets()
    match = _LEADING_TARGETS.match(tail)
    if match is None:
        stripped = _URL.sub("", tail)
        return _ParsedTargets(
            unparsed=(
                _TARGET_HINT.search(stripped) is not None
                or _EXPLICIT_LABEL_PREFIX.match(tail) is not None
            )
        )
    if _ambiguous_target_remainder(tail[match.end() :]):
        return _ParsedTargets(unparsed=True)
    items = match.group("paren_items") or match.group("items") or ""
    qa_ids: set[str] = set()
    review_ids: set[str] = set()
    for found in _EXPLICIT_TARGET_ID.finditer(items):
        token = found.group(0).lower()
        if token.startswith("qa-"):
            qa_ids.add(token)
        else:
            review_ids.add(token)
    return _ParsedTargets(frozenset(qa_ids), frozenset(review_ids))


def _resolve_overruled_qa_scenarios(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    *,
    stop: Stop,
    verdict_id: str,
    qa_failed: frozenset[str],
    review_blocking: frozenset[str],
    choice: str,
) -> frozenset[str] | Literal["reject"] | None:
    parsed = _explicit_overrule_targets(choice)
    if stop == "repeat":
        repeated_all = _repeat_finding(connection, ticket, verdict_id)
        repeated_qa = repeated_all & qa_failed
        repeated_review = repeated_all - qa_failed
        if not repeated_qa:
            return None
        if parsed.unparsed:
            return "reject"
        if parsed.qa or parsed.review:
            if not parsed.qa:
                return None if parsed.review <= repeated_review else "reject"
            if parsed.qa <= repeated_qa and parsed.review <= repeated_review:
                return parsed.qa
            return "reject"
        return repeated_qa if len(repeated_all) == 1 else "reject"
    if stop not in ("stalled", "capped"):
        return None
    if parsed.unparsed:
        return "reject"
    if parsed.qa or parsed.review:
        if not parsed.qa:
            return None if parsed.review <= review_blocking else "reject"
        if parsed.qa <= qa_failed and parsed.review <= review_blocking:
            return parsed.qa
        return "reject"
    if review_blocking:
        return "reject"
    return qa_failed if len(qa_failed) == 1 else "reject"


def _plan_qa_overrules(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    *,
    stop: Stop,
    verdict_id: str,
    choice: str,
    comment: Comment,
    paused_head: str | None,
    overruled_at: float,
) -> list[tuple[object, ...]] | Literal["reject"] | None:
    key = (ticket.repo.lower(), ticket.ticket_id)
    stop_row = connection.execute(
        """
        SELECT qa_failed, qa_report_id, qa_head, qa_run_id, qa_report_revision, finding_ids
        FROM review_events
        WHERE repo = ? AND ticket_id = ? AND comment_id = ?
        """,
        (*key, verdict_id),
    ).fetchone()
    if stop_row is None or not stop_row["qa_failed"]:
        return None
    qa_failed = frozenset(json.loads(stop_row["qa_failed"]))
    review_blocking = frozenset(json.loads(stop_row["finding_ids"] or "[]")) - qa_failed
    target = _resolve_overruled_qa_scenarios(
        connection,
        ticket,
        stop=stop,
        verdict_id=verdict_id,
        qa_failed=qa_failed,
        review_blocking=review_blocking,
        choice=choice,
    )
    if target is None or target == "reject":
        return target
    report_id = stop_row["qa_report_id"]
    qa_run_id = stop_row["qa_run_id"]
    stop_revision = stop_row["qa_report_revision"]
    if (
        not isinstance(report_id, str)
        or not report_id
        or not isinstance(qa_run_id, str)
        or not qa_run_id
        or not isinstance(stop_revision, str)
        or not stop_revision
    ):
        return "reject"
    stop_head = stop_row["qa_head"] or paused_head
    if not isinstance(stop_head, str):
        return "reject"
    head = _matching_head(stop_head, ticket.current_head)
    if head is None:
        return "reject"
    go_head = _go_head(comment.body)
    if go_head is not None and _matching_head(go_head, head) is None:
        return "reject"
    if unique_primary_qa_run(connection, key, head, report_id) != qa_run_id:
        return "reject"
    report = next((item for item in ticket.comments if item.id == report_id), None)
    if report is None or report_revision(report) != stop_revision:
        return "reject"
    failed_in_report = frozenset(
        qa_id for qa_id, word in _scenario_rows(report.body) if word == "Failed"
    )
    if not (target <= failed_in_report):
        return "reject"
    return [
        (
            *key,
            head,
            qa_run_id,
            report_id,
            stop_revision,
            scenario_id,
            verdict_id,
            comment.id,
            comment.author,
            overruled_at,
        )
        for scenario_id in sorted(target)
    ]


def _insert_qa_overrules(connection: sqlite3.Connection, rows: list[tuple[object, ...]]) -> None:
    connection.executemany(
        """
        INSERT OR IGNORE INTO qa_overrules (
            repo, ticket_id, head, qa_run_id, report_id, report_revision, scenario_id,
            verdict_id, comment_id, author, overruled_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _overrule_choice(body: str) -> str | None:
    explicit = explicit_choice(body)
    if explicit is not None:
        return _format_choice(OVERRULE.name, explicit[1]) if explicit[0].lower() == OVERRULE.name.lower() else None
    words = chosen_words(body)
    return _format_choice(OVERRULE.name, words) if _starts_with_option(words, OVERRULE.name) else None


def _go_head(body: str) -> str | None:
    try:
        return parse_comment(body).as_dict().get("head")
    except HandoffError:
        return None


def _reopen_hold(connection: sqlite3.Connection, ticket: TrackedTicket) -> str:
    row = connection.execute(
        "SELECT state_name FROM linear_states WHERE repo = ? AND ticket_id = ?",
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()
    return "-" if row is None or row["state_name"] is None else str(row["state_name"])
