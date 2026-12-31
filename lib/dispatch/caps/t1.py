
from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from lib.dispatch.constants import HARNESS_WORK, TERMINAL_STATES, WATCHED_STATES
from lib.dispatch.helpers import (
    _comment_link,
    _planner_harness,
    _route_go,
    _scope,
    writer_conflicts,
    writers_note,
)
from lib.dispatch.retry import _harness_job_active
from lib.dispatch.types import Comment, TrackedTicket
from lib.queue import JobRequest
from lib.role_router import RoutingError


def _ticket_abandoned(connection: sqlite3.Connection, ticket: TrackedTicket) -> bool:
    row = connection.execute(
        "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()
    return row is not None and row["workflow_state"] == "abandoned"


class T1Mixin:
    def _t1(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        trusted = self._trusted(
            ticket, comment, fields, "grok-bot", role="orchestrator"
        )
        if not trusted and not self.holds.approver_go(comment, fields):
            return True, "rejected-go-author"
        current = self._review_context(ticket)[0]
        state = fields.get("state")
        action = {"planning": "plan", "building": "build"}.get(state)
        if action is not None:
            try:
                if "builder" in fields or "reviewer" in fields:
                    ticket = self._with_live_routing(ticket)
                routed = _route_go(ticket, fields, self.refused_harnesses)
            except RoutingError:
                return True, "rejected-go-routing"
            if routed is None:
                return True, "rejected-go-same-family"
            if (
                routed.factory.builder_harness in self.refused_harnesses
                or routed.factory.reviewer_harness in self.refused_harnesses
            ):
                return True, "rejected-go-refused-harness"
            ticket = routed
            resumed = (
                self._overrule_stop(ticket, comment)
                or (self._fix_unsat_revise(ticket, comment) if state == "building" else None)
                or self._resume_for_max(ticket, comment)
                or self._resume_after_blocked(ticket, comment)
                or self._resume_after_cap(ticket, comment, building=state == "building")
                or (self.holds.resume_after_hold(ticket, comment) if state == "building" else None)
            )
            if resumed is not None:
                self._polled[(ticket.repo.lower(), ticket.ticket_id)] = ticket
                return resumed
            if current == "awaiting-ok" and not self.holds.may_approve_go(comment.author):
                self._wake_comment_problem(
                    ticket, comment, "go-not-from-approver", "go-not-from-approver"
                )
                return True, "go-not-from-approver"
        if current == "handed-off":
            return True, "go-after-handoff"
        if current == "abandoned":
            return True, "ticket-abandoned"
        if not trusted:
            return True, "rejected-go-author"
        if action == "plan":
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if _ticket_abandoned(connection, ticket):
                    connection.commit()
                    return True, "ticket-abandoned"
                replanned = self.retry.unlanded_plan(connection, ticket) is not None
                if replanned:
                    self.retry.replan_in_transaction(connection, ticket, comment)
                connection.commit()
            if replanned:
                self._polled[(ticket.repo.lower(), ticket.ticket_id)] = ticket
                self._write_state_label(ticket, "planning")
                return True, "queued-plan"
        generation = self._generation(ticket.repo, ticket.ticket_id)
        if action is None:
            self.queue.enqueue(
                self._grok_request(
                    JobRequest(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        action="clarify",
                        recipient="grok",
                        source_comment_id=comment.id,
                        timeout_seconds=ticket.job_timeout_minutes * 60,
                        generation=generation,
                        detail=self._job_detail(
                            ticket,
                            action="clarify",
                            instruction=(
                                "kind=go must set state=planning or state=building"
                            ),
                        ),
                    )
                ),
                dedupe_key=(
                    f"t1-clarify:{_scope(ticket.repo, ticket.ticket_id)}:"
                    f"g{generation}"
                ),
            )
            return True, "queued-go-clarification"
        once = self._go_once(ticket, comment, action, generation, current)
        if current in WATCHED_STATES or (
            current == "waiting-external"
            and self._queue_row(ticket)["approved_head"] is not None
        ):
            # #130: a go on a watched ticket is honored; the ticket leaves
            # the merge queue and ship waits for a new APPROVE. Keyed on the
            # go, since the build that got it approved holds this generation.
            self._leave_merge_queue(ticket, "go")
            once = comment.id
        elif once == f"g{generation}" and self._outstanding(ticket, comment, action, generation):
            return True, f"deduped-{action}"
        request = JobRequest(
            repo=ticket.repo,
            ticket_id=ticket.ticket_id,
            action=action,
            recipient=_planner_harness(ticket) if action == "plan" else ticket.factory.builder_harness,
            source_comment_id=comment.id,
            timeout_seconds=ticket.job_timeout_minutes * 60,
            generation=generation,
            detail=self._job_detail(
                ticket,
                action=action,
                round_number=(
                    None
                    if action == "plan"
                    else self._review_context(ticket)[1] + 1
                ),
            ),
        )
        dedupe_key = f"t1:{_scope(ticket.repo, ticket.ticket_id)}:{action}:{once}"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if _ticket_abandoned(connection, ticket):
                connection.commit()
                return True, "ticket-abandoned"
            job, answered = self._enqueue_step(
                connection, ticket, comment, request, dedupe_key=dedupe_key
            )
            if answered is None:
                self._flag_dropped(connection, ticket, request, job)
            connection.commit()
        if job.request.source_comment_id != comment.id:
            return True, f"deduped-{action}"
        self._polled[(ticket.repo.lower(), ticket.ticket_id)] = ticket
        reviewer = ticket.factory.reviewer_harness
        writers = self._started_writers(ticket) if "reviewer" in fields else ()
        if writer_conflicts(writers, reviewer, ticket.factory.reviewer_model):
            self.wake_grok_once(
                ticket,
                reason="blocked",
                source_comment_id=comment.id,
                detail=self._project_wake_detail(
                    ticket,
                    f"go {_comment_link(comment)} names {reviewer} as reviewer{writers_note(writers)}; "
                    "the build goes on and an independent harness reviews it,"
                    " or the ticket goes stuck after the build when none is available",
                ),
                once_key=f"go-reviewer:{comment.id}",
            )
        self._set_workflow_state(ticket, state)
        return True, f"answered-{action}" if answered else f"queued-{action}"

    def _outstanding(
        self, ticket: TrackedTicket, comment: Comment, action: str, generation: int
    ) -> bool:
        with self._connect() as connection:
            return (
                connection.execute(
                    f"""
                    SELECT 1 FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
                      AND action = ? AND generation = ? AND state IN ('queued', 'running')
                      AND source_comment_id IS NOT ?
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, action, generation, comment.id),
                ).fetchone()
                is not None
            )

    def _go_once(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        action: str,
        generation: int,
        current: str | None,
    ) -> str:
        prefix = f"t1:{_scope(ticket.repo, ticket.ticket_id)}:{action}:"
        with self._connect() as connection:
            held = {
                row["dedupe_key"]: row
                for row in connection.execute(
                    "SELECT dedupe_key, state, source_comment_id FROM jobs"
                    " WHERE dedupe_key IN (?, ?)",
                    (prefix + comment.id, f"{prefix}g{generation}"),
                )
            }
            if prefix + comment.id in held:
                return comment.id
            spent = held.get(f"{prefix}g{generation}")
            if (
                current not in TERMINAL_STATES
                and spent is not None
                and spent["state"] not in ("queued", "running")
                and spent["source_comment_id"] != comment.id
                and not _harness_job_active(connection, (ticket.repo.lower(), ticket.ticket_id))
            ):
                return comment.id
        return f"g{generation}"
