"""#1522: carry an approval across a stacked child's retarget rebase."""

from __future__ import annotations

from lib.dispatch.helpers import _matching_head
from lib.dispatch.rebase import LEAVES_MERGE_QUEUE, RebaseStep, newest_rebase, parent_overlap
from lib.dispatch.transitions import record_handoff_approval, write_workflow_state
from lib.dispatch.types import Comment, TrackedTicket
from lib.update_check import RetargetDelta


def carries(delta: RetargetDelta | None, shared: tuple[str, ...]) -> bool:
    return (
        delta is not None
        and delta.own_patch_before is not None
        and delta.own_patch_before == delta.own_patch_after
        and not parent_overlap(delta, shared)
    )


class ApprovalCarryMixin:
    def _approval_carries(
        self, ticket: TrackedTicket, approved_head: str, head: str
    ) -> bool:
        """_approval_covers, or a recorded retarget carry chain reaches head
        from a head the APPROVE covers."""
        if self._approval_covers(ticket, approved_head, head):
            return True
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT from_head, to_head FROM approval_carries WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        frontier = [head]
        seen = {head}
        while frontier:
            reached = frontier.pop()
            for row in rows:
                from_head = str(row["from_head"])
                if from_head in seen or _matching_head(reached, str(row["to_head"])) is None:
                    continue
                if self._approval_covers(ticket, approved_head, from_head):
                    return True
                seen.add(from_head)
                frontier.append(from_head)
        return False

    def _approval_held(self, ticket: TrackedTicket, rebase: RebaseStep) -> bool:
        if rebase.from_state in LEAVES_MERGE_QUEUE:
            return rebase.approved_head is not None
        if rebase.from_state == "handed-off":
            return True
        if rebase.from_state != "review":
            return False
        latest = self._latest_review_verdict(ticket)
        if latest is None:
            return False
        approve, fields = latest
        return (
            fields.get("verdict") == "APPROVE"
            and _matching_head(fields.get("head", ""), rebase.from_head) is not None
            and not self._is_handled(ticket, approve.id)
        )

    def _carry_retarget_approval(
        self,
        ticket: TrackedTicket,
        rebase: RebaseStep,
        head: str,
    ) -> tuple[bool, str]:
        self._write_state_label(ticket, rebase.from_state)
        now = self.queue.now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO approval_carries
                    (repo, ticket_id, from_head, to_head, carried_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ticket.repo.lower(), ticket.ticket_id, rebase.from_head, head, now),
            )
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                rebase.from_state,
                source="retarget-carry",
                at=now,
                also=rebase.approval(),
            )
            self._capture_upkeep(connection, ticket, head, merged=False)
            connection.commit()
        if rebase.from_state != "review":
            source = self._retarget_approval_comment(ticket, rebase, head)
            if source is not None:
                review_round = (
                    rebase.handoff_review_round
                    if rebase.from_state == "handed-off"
                    and rebase.handoff_review_round is not None
                    else rebase.review_round
                )
                if rebase.from_state == "handed-off":
                    with self._connect() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        record_handoff_approval(
                            connection,
                            ticket.repo,
                            ticket.ticket_id,
                            source.id,
                            head,
                            review_round,
                        )
                        connection.commit()
                self.qa.enqueue(
                    ticket, source, head=head, review_round=review_round, trigger="approve"
                )
        if self.log is not None:
            self.log(
                f"retarget carry: {ticket.repo}#{ticket.ticket_id} keeps its approval "
                f"from {rebase.from_head[:12]} at {head[:12]} as {rebase.from_state}"
            )
        return True, "retarget-carry"

    def _retarget_approval_comment(
        self, ticket: TrackedTicket, rebase: RebaseStep, head: str
    ) -> Comment | None:
        if rebase.from_state in LEAVES_MERGE_QUEUE:
            approved_head = rebase.approved_head
            comment_id = rebase.approve_comment_id
        elif rebase.from_state == "handed-off":
            latest = self._latest_review_verdict(ticket)
            if latest is not None and latest[1].get("verdict") != "APPROVE":
                return None
            approved_head = rebase.handoff_approved_head
            comment_id = rebase.handoff_approve_comment_id
        else:
            return None
        if (
            approved_head is None
            or comment_id is None
            or not self._approval_carries(ticket, approved_head, head)
        ):
            return None
        return next(
            (item for item in ticket.comments if item.id == comment_id),
            Comment(id=comment_id, author="", body="", created_at=0),
        )

    def _carry_waits(self, ticket: TrackedTicket, approved_head: str) -> bool:
        with self._connect() as connection:
            rebase = newest_rebase(connection, (ticket.repo.lower(), ticket.ticket_id))
        return (
            rebase is not None
            and rebase.onto_from is not None
            and rebase.from_state == "review"
            and _matching_head(approved_head, rebase.from_head) is not None
        )
