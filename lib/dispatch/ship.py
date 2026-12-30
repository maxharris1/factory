"""Ship intents, handoff redrive, external ships, and ReviewShipper."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from functools import partial
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from lib import protected_base
from lib.approve_rule import ApproveRefusal
from lib.dispatch.constants import (
    HARNESS_WORK,
    MERGED_BEFORE_HANDOFF,
    SETTLE_CLEARS,
    SETTLE_FAILURES_TO_WAKE,
    WATCHED_STATES,
    _NOT_FINISHED,
)
from lib.dispatch.errors_text import safe_ship_error
from lib.dispatch.helpers import (
    _comment_order,
    _is_full_sha,
    _is_report_evidence_job,
    _round_number,
    _ship_state,
    ship_mode,
)
from lib.dispatch.holds import HoldCoordinator
from lib.dispatch.merge_queue import _changed_at
from lib.dispatch.qa import QaCoordinator
from lib.dispatch.transitions import record_handoff_approval, write_workflow_state
from lib.dispatch.types import (
    AlreadyMergedShip,
    BaseMismatch,
    Comment,
    PollSource,
    RetryableShipError,
    RetryableStateError,
    ReviewActions,
    RouteError,
    ShipError,
    ShipRequest,
    TicketRef,
    TrackedTicket,
    UnclaimedShipError,
)
from lib.queue import SQLiteJobQueue

if TYPE_CHECKING:
    from lib.dispatcher import Dispatcher


# Why a PR is not handed off under local_finish_line_cap, and what a person can do.
_OBJECTED = "a later review objects to it; settle that review, then mark the PR ready for review by hand"
_UNAPPROVED = (
    "no approval recorded for that merge covers its newest commit; "
    "mark it ready for review and merge it by hand"
)
_RED = "its checks failed; mark it ready for review and merge it by hand"
_HELD = "it is on hold; clearing the hold hands it off"
_STOPPED = "its approver stopped it; undoing the stop or an /ok for its newest commit hands it off"
# What a ship intent's error says once the cap turned its merge into a handoff.
_CAPPED = "local_finish_line_cap was set before its merge"


@runtime_checkable
class ShipPort(Protocol):
    holds: HoldCoordinator
    qa: QaCoordinator

    def _review_context(self, ticket: TrackedTicket) -> tuple[str | None, int]: ...

    def _write_state_label(self, ticket: TrackedTicket, state: str) -> None: ...

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions: ...

    def _record_approval(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        head: str,
        comment: Comment,
    ) -> None: ...

    def clear_attention(
        self,
        repo: str,
        ticket_id: str,
        reason: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None: ...

    def flag_attention(
        self,
        repo: str,
        ticket_id: str,
        reason: str,
        detail: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None: ...

    def _latest_review_verdict(
        self,
        ticket: TrackedTicket,
    ) -> tuple[Comment, dict[str, str]] | None: ...

    def _approval_carries(
        self, ticket: TrackedTicket, approved_head: str, head: str
    ) -> bool: ...

    def _approve_qa(
        self, ticket: TrackedTicket, comment: Comment, head: str, reported_round: int | None
    ) -> tuple[bool, str] | None: ...

    def _approve_local_gate(
        self, ticket: TrackedTicket, comment: Comment, head: str
    ) -> tuple[bool, str] | None: ...

    def _owner_drafted(self, ticket: TrackedTicket) -> bool: ...

    def _owner_stopped(self, ticket: TrackedTicket, approve: Comment, head: str) -> bool: ...

    def _objected_since(self, ticket: TrackedTicket, approve: Comment, head: str) -> bool: ...

    def _checks_unproven(self, ticket: TrackedTicket, head: str) -> bool: ...

    def _pre_ready_unmet(self, ticket: TrackedTicket, head: str) -> bool: ...

    def _wake_done(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        outcome: str,
        *,
        note: str | None = None,
    ) -> None: ...

    def _enter_merged(
        self,
        connection: sqlite3.Connection,
        repo: str,
        ticket_id: str,
        reason: str,
        *,
        merged_head: str | None = None,
        changed_lines: int | None = None,
        ticket: TrackedTicket | None = None,
    ) -> bool: ...

    def _log_plan_calibration(
        self,
        connection: sqlite3.Connection,
        repo: str,
        ticket_id: str,
        head: str | None,
        changed_lines: int | None,
        finish: str,
    ) -> None: ...

    def _is_stuck(self, ticket: TrackedTicket) -> bool: ...

    def _handled_outcome(self, ticket: TrackedTicket, comment_id: str) -> str | None: ...

    def _approve_refusal(
        self, comment: Comment, fields: Mapping[str, str]
    ) -> ApproveRefusal | None: ...

    def _over_cap(self, ticket: TrackedTicket, reported_round: int | None) -> bool: ...

    def wake_grok_once(
        self,
        ticket: TrackedTicket,
        *,
        reason: str,
        source_comment_id: str,
        detail: str,
        head: str | None = None,
        once_key: str | None = None,
    ) -> None: ...

    def _project_wake_detail(
        self,
        ticket: TrackedTicket,
        detail: str,
        *,
        question: str | None = None,
    ) -> str: ...


class ShipCoordinator:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        port: ShipPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.port = port

    def intent(
        self,
        ticket: TrackedTicket,
        comment_id: str,
    ) -> tuple[str, str, str] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT head, policy, status FROM ship_intents
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            ).fetchone()
        if row is None:
            return None
        return str(row["head"]), str(row["policy"]), str(row["status"])

    def replay_intent(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        current_head: str,
        policy: str,
        intent: tuple[str, str, str],
    ) -> tuple[bool, str]:
        intent_head, intent_policy, status = intent
        if intent_head != current_head or intent_policy != policy:
            raise RuntimeError("ship intent does not match approval")
        if status == "completed":
            current = self.port._review_context(ticket)[0]
            if current in ("merged", *WATCHED_STATES):
                state = current
            else:
                state = _ship_state(policy)
                if state == "waiting-external" and self._external_ship_completed(
                    ticket, intent_head
                ):
                    state = "merged"
            self.port._write_state_label(ticket, state)
            return True, f"ship-already-completed-{policy}"
        if status == "pending":
            if policy == "merge" and self.port._review_actions(ticket).is_merged(
                ticket,
                current_head,
            ):
                self.complete_intent(ticket, comment.id, "merged")
                self.port._write_state_label(ticket, "merged")
                return True, "merge-confirmed"
            self._hold_intent(ticket, comment.id)
            self.wake_failed(ticket, comment, f"{policy} ship is unconfirmed")
            return True, "ship-unconfirmed"
        if status == "unconfirmed":
            self.wake_failed(ticket, comment, f"{policy} ship is unconfirmed")
            return True, "ship-unconfirmed"
        if status == "failed":
            self.wake_failed(ticket, comment, f"{policy} ship failed")
            return True, "ship-failed"
        raise RuntimeError(f"unknown ship intent status {status!r}")

    def _external_ship_completed(self, ticket: TrackedTicket, head: str) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM external_ship_intents
                WHERE repo = ? AND ticket_id = ? AND head = ?
                  AND status = 'completed'
                """,
                (ticket.repo.lower(), ticket.ticket_id, head),
            ).fetchone()
        return row is not None

    def prepare_intent(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        head: str,
        policy: str,
    ) -> None:
        self.port.holds.require_fresh_pins(
            ticket, lambda connection: self.claim_intent(connection, ticket, comment_id, head, policy)
        )

    def claim_intent(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment_id: str,
        head: str,
        policy: str,
    ) -> None:
        """Record, in the caller's transaction, that the ship may be sent from here on. A
        later poll never sends a pending intent again, so claim it only once nothing but
        the send is left."""
        claimed = connection.execute(
            """
            INSERT OR IGNORE INTO ship_intents (
                repo, ticket_id, comment_id, head, policy, status
            ) VALUES (?, ?, ?, ?, ?, 'pending')
            """,
            (ticket.repo.lower(), ticket.ticket_id, comment_id, head, policy),
        ).rowcount
        if claimed != 1:
            raise UnclaimedShipError("ship intent already recorded")
        write_workflow_state(
            connection,
            ticket.repo,
            ticket.ticket_id,
            "ship",
            source="ship-intent",
            at=self.queue.now(),
        )

    def _hold_intent(
        self,
        ticket: TrackedTicket,
        comment_id: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE ship_intents SET status = 'unconfirmed'
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND status = 'pending'
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            )
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "ship",
                source="ship-hold",
                at=self.queue.now(),
                guard=_NOT_FINISHED,
            )
            connection.commit()

    def complete_intent(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        state: str,
        *,
        approval: tuple[str, Comment] | None = None,
        handoff_approval: tuple[str, str, int] | None = None,
    ) -> None:
        """Record the ship done. One with nothing to send was never claimed, so its intent is
        made here, once the verified pins are fresh. A merge already made is recorded regardless."""

        def record(connection: sqlite3.Connection) -> None:
            if not self._has_intent(connection, ticket, comment_id):
                assert ticket.current_head is not None
                self.claim_intent(connection, ticket, comment_id, ticket.current_head, ticket.factory.ship)
            shipped_head = self._intent_head(connection, ticket, comment_id)
            connection.execute(
                """
                UPDATE ship_intents
                SET status = 'completed', error = NULL
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            )
            self._enter_ship_state(
                connection, ticket, state, shipped_head=shipped_head
            )
            if approval is not None:
                self.port._record_approval(connection, ticket, *approval)
            if handoff_approval is not None:
                record_handoff_approval(
                    connection, ticket.repo, ticket.ticket_id, *handoff_approval
                )
            self.port.clear_attention(
                ticket.repo, ticket.ticket_id, "ship-failed", connection=connection
            )

        if state != "merged" and self.intent(ticket, comment_id) is None:
            self.port.holds.require_fresh_pins(ticket, record)
            return
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record(connection)
            connection.commit()

    def mark_intent_failed(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        error: str,
        *,
        redrive: bool = False,
        ship_failed_detail: str | None = None,
    ) -> bool:
        """pending -> failed. A handoff that failed before any confirmed
        write, or a merge that failed with a retryable error (issue #83), is
        marked redrive='eligible' for one re-drive."""
        with self.connect() as connection:
            changed = connection.execute(
                """
                UPDATE ship_intents
                SET status = 'failed', error = ?,
                    redrive = CASE
                        WHEN ? AND policy IN ('handoff', 'merge') THEN 'eligible'
                        ELSE NULL
                    END
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND status = 'pending'
                """,
                (
                    error,
                    1 if redrive else 0,
                    ticket.repo.lower(),
                    ticket.ticket_id,
                    comment_id,
                ),
            ).rowcount
            if changed == 1 and ship_failed_detail is not None:
                self.port.flag_attention(
                    ticket.repo,
                    ticket.ticket_id,
                    "ship-failed",
                    ship_failed_detail,
                    connection=connection,
                )
        return changed == 1

    def redrive_handoffs(self, ticket: TrackedTicket) -> None:
        """Re-drive, once, a ship that failed in a way that may be retried.

        A handoff that failed before any confirmed write, or (issue #83) a
        merge that failed with a retryable error. For a merge the re-drive
        first checks whether the PR is already merged at the head, and then
        ships through the same path as T4 (which marks a draft PR ready
        before the squash merge). A re-drive that fails again flags the
        ticket needs-attention: no further retry is made.

        The intent's comment must still be the APPROVE in force: the latest
        trusted reviewer verdict on the ticket, picked by the same rule the
        live path uses (_latest_review_verdict). A newer trusted verdict, a
        REVISE or another APPROVE, spends the re-drive with no write, so of
        several eligible intents on one ticket only the latest APPROVE can
        hand off. That APPROVE's head field must also still cover the
        intent's head, by T4's rule (_approval_carries), so an APPROVE
        edited in place to name another head spends the re-drive. A ticket
        already merged, handed off or done, or one with a completed handoff
        intent at the intent's head, is never handed off again: its
        re-drives are spent with no write.

        Then it checks what else can have changed since T4: the ship policy
        is still handoff, the PR head is still the intent's head and CI on
        it is still green. A moved head or red CI spends the re-drive with
        no write. Pending CI or an unread head waits for a later poll.

        The re-drive is claimed (eligible -> spent) in the transaction that
        last finds the verified pins fresh, right before the adapter runs, so
        a crash mid-handoff never repeats it and a refusal never spends it. A
        retryable error hands the claim back. Any other error keeps the intent
        failed and records its safe detail; the ship-failed wake is once per
        comment, so Grok keeps the wake from the first failure. Success
        completes the intent, wakes done and lets T4 replay the state label.
        """
        policy = ticket.factory.ship
        if policy not in ("handoff", "merge"):
            return
        if ticket.factory.capped_from is not None:
            self._hand_off_instead_of_merging(ticket)
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT comment_id, head, error FROM ship_intents
                WHERE repo = ? AND ticket_id = ? AND policy = ?
                  AND status = 'failed' AND redrive = 'eligible'
                ORDER BY comment_id
                """,
                (ticket.repo.lower(), ticket.ticket_id, policy),
            ).fetchall()
        if not rows:
            return
        by_id = {comment.id: comment for comment in ticket.comments}
        in_force = self.port._latest_review_verdict(ticket)
        approve_in_force = (
            in_force
            if in_force is not None and in_force[1].get("verdict") == "APPROVE"
            else None
        )
        for row in rows:
            comment_id = str(row["comment_id"])
            comment = by_id.get(comment_id)
            was_capped = row["error"] == _CAPPED
            if comment is None:
                if (
                    was_capped
                    and self.port._review_context(ticket)[0] == "ship"
                    and (approve_in_force is None or self._ships_nothing_more(ticket, *approve_in_force))
                ):
                    objected = in_force is not None and approve_in_force is None
                    self._tell_not_handed_off(ticket, _OBJECTED if objected else _UNAPPROVED)
                continue
            if (
                approve_in_force is None
                or comment_id != approve_in_force[0].id
                or self.port._review_context(ticket)[0]
                in ("merged", "handed-off", "done", *WATCHED_STATES)
                or self._has_completed_ship_at(ticket, str(row["head"]), policy)
                or not self.port._approval_carries(
                    ticket, approve_in_force[1].get("head", ""), str(row["head"])
                )
            ):
                if was_capped and self.port._review_context(ticket)[0] == "ship":
                    objected = in_force is not None and approve_in_force is None
                    self._tell_not_handed_off(ticket, _OBJECTED if objected else _UNAPPROVED)
                self._set_redrive(ticket, comment_id, "spent", "eligible")
                continue
            head = ticket.current_head
            if head is None:
                continue
            if head != row["head"]:
                if was_capped:
                    self._tell_not_handed_off(ticket, _UNAPPROVED)
                self._set_redrive(ticket, comment_id, "spent", "eligible")
                continue
            ci = ticket.ci.get(head)
            if ci is None or ci.status == "pending":
                continue
            if not ci.clears:
                if was_capped:
                    self._tell_not_handed_off(ticket, _RED)
                self._set_redrive(ticket, comment_id, "spent", "eligible")
                continue
            if self.port.holds.held(ticket, head):
                # Issue #86 on the #83 re-drive: a hold that applies at this
                # head (a label put back after the OK, or an unread hold
                # input) keeps the ship waiting; the re-drive is kept.
                if was_capped:
                    self._tell_not_handed_off(ticket, _HELD)
                continue
            if self.port.holds.refuse_stale_pins(ticket):
                continue
            if self.port._checks_unproven(ticket, head) or self.port._pre_ready_unmet(ticket, head):
                continue
            if was_capped and self.port._objected_since(ticket, comment, head):
                self._tell_not_handed_off(ticket, _OBJECTED)
                continue
            if was_capped and self.port._owner_stopped(ticket, comment, head):
                self._tell_not_handed_off(ticket, _STOPPED)
                continue
            if ticket.factory.finish_line != "merge":
                gated = self.port._approve_local_gate(ticket, comment, head)
                if gated is not None:
                    if gated[0]:
                        self._set_redrive(ticket, comment_id, "spent", "eligible")
                    continue
            if ticket.factory.qa is not None and ticket.factory.qa.gate == "block":
                self.port.qa.record_unhandled(ticket)
                gated = self.port._approve_qa(
                    ticket,
                    comment,
                    head,
                    _round_number(approve_in_force[1].get("round")),
                )
                if gated is not None:
                    if gated[0]:
                        self._set_redrive(ticket, comment_id, "spent", "eligible")
                    continue
            elif ticket.factory.qa is not None:
                self.port.qa.enqueue(
                    ticket,
                    comment,
                    head=head,
                    review_round=_round_number(approve_in_force[1].get("round")) or 0,
                    trigger="approve",
                )
            to_queue = ticket.factory.finish_line == "merge" and (
                policy == "merge" or self.port._owner_drafted(ticket)
            )
            if to_queue:
                # #130: a watched ticket merges only through the queue.
                self._complete_redrive(
                    ticket, comment_id, "merge-queue", approval=(head, comment), sent=False
                )
                continue
            claim = partial(self._claim_redrive, ticket=ticket, comment_id=comment_id)
            try:
                if policy == "handoff":
                    self.port.holds.require_fresh_pins(ticket, claim)
                    try:
                        note = self.port._review_actions(ticket).handoff(ticket, head)
                    except AlreadyMergedShip:
                        self._complete_redrive(ticket, comment_id, "merged")
                        self.port._wake_done(
                            ticket, comment, "merged", note=MERGED_BEFORE_HANDOFF
                        )
                        continue
                else:
                    note = None
                    if not self.port._review_actions(ticket).is_merged(ticket, head):
                        self.port.holds.ship_head(ticket, head, claim)
            except UnclaimedShipError:
                raise
            except RetryableStateError:
                self._set_redrive(ticket, comment_id, "eligible", "spent")
                raise
            except Exception as exc:
                error = safe_ship_error(exc)
                with self.connect() as connection:
                    connection.execute(
                        """
                        UPDATE ship_intents SET error = ?, redrive = 'spent'
                        WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                          AND status = 'failed'
                        """,
                        (error, ticket.repo.lower(), ticket.ticket_id, comment_id),
                    )
                    self.port.flag_attention(
                        ticket.repo,
                        ticket.ticket_id,
                        "ship-failed",
                        f"{policy} ship failed again on its one retry: {error}",
                        connection=connection,
                    )
                self.wake_failed(
                    ticket,
                    comment,
                    f"{policy} re-drive raised {error}",
                )
                continue
            state = _ship_state(policy)
            if state == "handed-off" and ticket.factory.finish_line == "merge":
                self._complete_redrive(
                    ticket, comment_id, "merge-queue", approval=(head, comment)
                )
                continue
            self._complete_redrive(
                ticket,
                comment_id,
                state,
                handoff_approval=(
                    (comment_id, head, _round_number(approve_in_force[1].get("round")) or 0)
                    if state == "handed-off"
                    else None
                ),
            )
            self.port._wake_done(ticket, comment, state, note=note)

    def _hand_off_instead_of_merging(self, ticket: TrackedTicket) -> None:
        """A merge that was on its way when local_finish_line_cap was set becomes a handoff.

        Its approval's intent turns into a failed handoff that may be re-driven, so the
        re-drive repeats every check of a handoff. An approval that no longer allows one
        needs a person: nothing here merges, reviews or fixes a queued PR any more."""
        key = (ticket.repo.lower(), ticket.ticket_id)
        state = self.port._review_context(ticket)[0]
        if state not in ("ship", "building", "awaiting-ok", "merge-queue", "waiting-external"):
            return
        waits = state in ("merge-queue", "waiting-external")
        if ticket.merged or ticket.closed or ticket.current_head is None:
            return
        head = ticket.current_head
        latest = self.port._latest_review_verdict(ticket)
        if latest is not None and latest[1].get("verdict") != "APPROVE":
            if waits:
                self._tell_not_handed_off(ticket, _OBJECTED)
            return
        approve = None if latest is None else latest[0]
        with self.connect() as connection:
            intent = None if approve is None else connection.execute(
                """
                SELECT policy, status, redrive FROM ship_intents
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (*key, approve.id),
            ).fetchone()
        if not waits and (
            intent is None
            or intent["policy"] == "handoff"
            or intent["status"] == "completed"
            or (intent["status"] == "failed" and intent["redrive"] != "eligible")
        ):
            return
        ci = ticket.ci.get(head)
        if ci is None or ci.status == "pending":
            return
        if approve is None or latest is None or intent is None or not self.port._approval_carries(
            ticket, latest[1].get("head", ""), head
        ):
            reason = _UNAPPROVED
        elif not ci.clears:
            reason = _RED
        elif self.port.holds.held(ticket, head):
            reason = _HELD
        elif self.port._checks_unproven(ticket, head) or self.port._pre_ready_unmet(ticket, head):
            return
        elif waits and self.port._objected_since(ticket, approve, head):
            reason = _OBJECTED
        elif waits and self.port._owner_stopped(ticket, approve, head):
            reason = _STOPPED
        else:
            with self.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE ship_intents
                    SET policy = 'handoff', status = 'failed', redrive = 'eligible', head = ?,
                        error = ?
                    WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                    """,
                    (head, _CAPPED, *key, approve.id),
                )
                write_workflow_state(
                    connection, ticket.repo, ticket.ticket_id, "ship", source="ship-capped", at=self.queue.now()
                )
                self.port.clear_attention(ticket.repo, ticket.ticket_id, "ship-failed", connection=connection)
                connection.commit()
            return
        self._tell_not_handed_off(ticket, reason)

    def _ships_nothing_more(self, ticket: TrackedTicket, approve: Comment, fields: dict[str, str]) -> bool:
        """Whether this APPROVE is for an older commit, was refused, or its ship has already ended.
        A handoff of its own that failed keeps the reason a person was already given."""
        if ticket.current_head is None:
            return False
        if not self.port._approval_carries(ticket, fields.get("head", ""), ticket.current_head):
            return True
        with self.connect() as connection:
            key = (ticket.repo.lower(), ticket.ticket_id, approve.id)
            intent = connection.execute(
                "SELECT policy, status, redrive FROM ship_intents WHERE repo = ? AND ticket_id = ? AND comment_id = ?", key
            ).fetchone()
            if intent is not None:
                if intent["status"] != "failed" or intent["redrive"] == "eligible":
                    return bool(intent["status"] == "completed")
                return intent["policy"] != "handoff" or connection.execute(
                    "SELECT 1 FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = 'ship-failed'", key[:2]
                ).fetchone() is None
            return connection.execute(
                "SELECT 1 FROM handled_comments WHERE repo = ? AND ticket_id = ? AND comment_id = ?", key
            ).fetchone() is not None

    def _tell_not_handed_off(self, ticket: TrackedTicket, reason: str) -> None:
        detail = f"not handed off: local_finish_line_cap stopped its merge, and {reason}"
        with self.connect() as connection:
            told = connection.execute(
                "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = 'ship-failed'",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if told is None or told["detail"] != detail:
            self.port.flag_attention(ticket.repo, ticket.ticket_id, "ship-failed", detail)

    def _complete_redrive(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        state: str = "handed-off",
        *,
        approval: tuple[str, Comment] | None = None,
        handoff_approval: tuple[str, str, int] | None = None,
        sent: bool = True,
    ) -> None:
        """Record the re-drive done. One with nothing to send is recorded only once the pins are fresh."""
        scope = (ticket.repo.lower(), ticket.ticket_id)

        def record(connection: sqlite3.Connection) -> None:
            shipped_head = self._intent_head(connection, ticket, comment_id)
            connection.execute(
                """
                UPDATE ship_intents SET status = 'completed', error = NULL, redrive = 'spent'
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND status = 'failed'
                """,
                (*scope, comment_id),
            )
            self._enter_ship_state(
                connection, ticket, state, shipped_head=shipped_head
            )
            if approval is not None:
                self.port._record_approval(connection, ticket, *approval)
            if handoff_approval is not None:
                record_handoff_approval(
                    connection, ticket.repo, ticket.ticket_id, *handoff_approval
                )
            connection.execute(
                """
                DELETE FROM handled_comments
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (*scope, comment_id),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO verdict_acceptances
                SELECT repo, ticket_id, comment_id, handled_at FROM handled_times
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (*scope, comment_id),
            )
            connection.execute(
                "DELETE FROM handled_times WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                (*scope, comment_id),
            )
            self.port.clear_attention(
                ticket.repo, ticket.ticket_id, "ship-failed", connection=connection
            )

        if not sent:
            self.port.holds.require_fresh_pins(ticket, record)
            return
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record(connection)
            connection.commit()

    @staticmethod
    def _has_intent(connection: sqlite3.Connection, ticket: TrackedTicket, comment_id: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM ship_intents WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
            (ticket.repo.lower(), ticket.ticket_id, comment_id),
        ).fetchone() is not None

    def _intent_head(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment_id: str,
    ) -> str | None:
        row = connection.execute(
            """
            SELECT head FROM ship_intents
            WHERE repo = ? AND ticket_id = ? AND comment_id = ?
            """,
            (ticket.repo.lower(), ticket.ticket_id, comment_id),
        ).fetchone()
        return str(row["head"]) if row is not None else ticket.current_head

    def _enter_ship_state(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        state: str,
        *,
        shipped_head: str | None,
        reconcile: bool = False,
    ) -> bool:
        changed_lines = ticket.changed_lines if ticket.current_head == shipped_head else None
        if state == "merged":
            return self.port._enter_merged(
                connection, ticket.repo, ticket.ticket_id, "shipped",
                merged_head=shipped_head, changed_lines=changed_lines, ticket=ticket,
            )
        first_handoff = (
            state == "handed-off"
            and ticket.factory.finish_line == "ready-for-review"
            and connection.execute(
                """
                SELECT 1 FROM ticket_state AS state
                WHERE state.repo = ? AND state.ticket_id = ?
                  AND state.workflow_state IS NOT 'handed-off'
                  AND NOT EXISTS (
                    SELECT 1 FROM ticket_transitions AS transition
                    WHERE transition.repo = state.repo AND transition.ticket_id = state.ticket_id
                      AND transition.to_state = 'handed-off'
                      AND transition.source IN ('ship-state', 'handoff-reconcile')
                  )
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone() is not None
        )
        if reconcile:
            written = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                state,
                source="handoff-reconcile",
                at=self.queue.now(),
                also=SETTLE_CLEARS,
                guard="workflow_state = 'building'",
            )
        else:
            written = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                state,
                source="ship-state",
                at=self.queue.now(),
                also=SETTLE_CLEARS,
                guard=_NOT_FINISHED,
            )
        if written and first_handoff:
            self.port._log_plan_calibration(
                connection, ticket.repo, ticket.ticket_id, shipped_head, changed_lines, "handed-off"
            )
        return written

    def reconcile_handoff(
        self,
        ticket: TrackedTicket,
        *,
        reading_comment_id: str | None = None,
    ) -> bool | None:
        """Whether a building ticket was already handed off and is now recorded so. None
        when it would be, but a stale verified pin refuses it."""
        if ticket.factory.ship != "handoff" or ticket.factory.finish_line == "merge":
            return False
        if ticket.draft is not False:
            return False
        if self.port._review_context(ticket)[0] != "building" or self.port._is_stuck(ticket):
            return False
        if self._has_open_factory_work(ticket, reading_comment_id):
            return False
        standing = self._standing_approval(ticket)
        approve = standing[0] if standing is not None else None
        if approve is None and ticket.linear_state_phase != "ready-for-review":
            return False
        head = ticket.current_head
        if approve is not None:
            if head is None:
                return False
            intent = self.intent(ticket, approve.id)
            if intent is not None and intent[2] != "completed":
                return False
        covering = (
            standing is not None
            and head is not None
            and bool(standing[1].get("head"))
            and self.port._approval_carries(ticket, standing[1]["head"], head)
        )
        if self.port.holds.refuse_stale_pins(ticket):
            return None
        self.port._write_state_label(ticket, "handed-off")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self.port.holds.pins_lapsed(connection, ticket):
                connection.rollback()
                self.port._write_state_label(ticket, "building")
                return None
            if approve is not None:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO ship_intents (
                        repo, ticket_id, comment_id, head, policy, status
                    ) VALUES (?, ?, ?, ?, 'handoff', 'completed')
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, approve.id, head),
                )
            written = self._enter_ship_state(
                connection, ticket, "handed-off", shipped_head=head,
                reconcile=True,
            )
            if written:
                if covering and standing is not None and head is not None:
                    record_handoff_approval(
                        connection,
                        ticket.repo,
                        ticket.ticket_id,
                        standing[0].id,
                        head,
                        _round_number(standing[1].get("round")) or 0,
                    )
                connection.commit()
            else:
                connection.rollback()
        if written:
            self.ensure_handed_off_qa(ticket)
        return written

    def ensure_handed_off_qa(self, ticket: TrackedTicket) -> None:
        if (
            ticket.factory.qa is None
            or ticket.factory.qa.gate != "report"
            or ticket.current_head is None
            or self.port._review_context(ticket)[0] != "handed-off"
            or self.port._is_stuck(ticket)
        ):
            return
        head = ticket.current_head
        ci = ticket.ci.get(head)
        if ci is None or not ci.clears:
            return
        latest = self.port._latest_review_verdict(ticket)
        if latest is not None and latest[1].get("verdict") != "APPROVE":
            return
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT comment_id, approved_head, review_round
                FROM handoff_approvals
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if row is None or not self.port._approval_carries(ticket, str(row["approved_head"]), head):
            return
        comment_id = str(row["comment_id"])
        source = next(
            (comment for comment in ticket.comments if comment.id == comment_id),
            Comment(id=comment_id, author="", body="", created_at=0),
        )
        self.port.qa.enqueue(
            ticket,
            source,
            head=head,
            review_round=int(row["review_round"]),
            trigger="approve",
        )

    def _standing_approval(self, ticket: TrackedTicket) -> tuple[Comment, dict[str, str]] | None:
        latest = self.port._latest_review_verdict(ticket)
        if latest is None:
            return None
        comment, fields = latest
        if fields.get("verdict") != "APPROVE" or comment.edited_at is not None:
            return None
        outcome = self.port._handled_outcome(ticket, comment.id)
        if outcome is not None and outcome.startswith(("rejected-", "superseded-")):
            return None
        if self.port._approve_refusal(comment, fields) is not None:
            return None
        if self.port._over_cap(ticket, _round_number(fields.get("round"))):
            return None
        return comment, fields

    def _has_open_factory_work(
        self, ticket: TrackedTicket, reading_comment_id: str | None
    ) -> bool:
        scope = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT action, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK}
                  AND (
                    state IN ('queued', 'running')
                    OR (state = 'failed' AND failure_handled = 0)
                    OR (
                      handoff_comment_id IS NOT NULL AND handoff_comment_id != ?
                      AND handoff_comment_id NOT IN (
                        SELECT comment_id FROM handled_comments
                        WHERE repo = ? AND ticket_id = ?
                      )
                    )
                  )
                """,
                (*scope, reading_comment_id or "", *scope),
            ).fetchall()
        return any(not _is_report_evidence_job(str(action), detail) for action, detail in rows)

    def _has_completed_ship_at(
        self,
        ticket: TrackedTicket,
        head: str,
        policy: str = "handoff",
    ) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM ship_intents
                WHERE repo = ? AND ticket_id = ? AND policy = ?
                  AND head = ? AND status = 'completed'
                """,
                (ticket.repo.lower(), ticket.ticket_id, policy, head),
            ).fetchone()
        return row is not None

    def _set_redrive(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        value: str,
        expected: str,
    ) -> bool:
        with self.connect() as connection:
            changed = connection.execute(
                """
                UPDATE ship_intents SET redrive = ?
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND status = 'failed' AND redrive = ?
                """,
                (value, ticket.repo.lower(), ticket.ticket_id, comment_id, expected),
            ).rowcount
        return changed == 1

    def _claim_redrive(self, connection: sqlite3.Connection, *, ticket: TrackedTicket, comment_id: str) -> None:
        claimed = connection.execute(
            """
            UPDATE ship_intents SET redrive = 'spent'
            WHERE repo = ? AND ticket_id = ? AND comment_id = ?
              AND status = 'failed' AND redrive = 'eligible'
            """,
            (ticket.repo.lower(), ticket.ticket_id, comment_id),
        ).rowcount
        if claimed != 1:
            raise UnclaimedShipError("ship re-drive already claimed")

    def discard_pending_intent(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        state: str = "review",
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                """
                DELETE FROM ship_intents
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND status = 'pending'
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment_id),
            ).rowcount
            if changed == 1:
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    state,
                    source="ship-discard",
                    at=self.queue.now(),
                )
            connection.commit()

    def wake_failed(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        detail: str,
    ) -> None:
        self.port.wake_grok_once(
            ticket,
            reason="ship-failed",
            source_comment_id=comment.id,
            detail=self.port._project_wake_detail(ticket, detail),
        )

    def has_completed_intent(
        self, repo: str, ticket_id: str, comment_id: str, policy: str
    ) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM ship_intents
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND policy = ? AND status = 'completed'
                """,
                (repo.lower(), ticket_id, comment_id, policy),
            ).fetchone()
        return row is not None

    def external_status(self, request: ShipRequest) -> str | None:
        """The status recorded for this ok's ship, or None when it was never claimed."""
        with self.connect() as connection:
            existing = connection.execute(
                """
                SELECT head, status FROM external_ship_intents
                WHERE repo = ? AND ticket_id = ? AND source_comment_id = ?
                """,
                (request.repo.lower(), request.ticket_id, request.source_comment_id),
            ).fetchone()
        if existing is None:
            return None
        if existing["head"] != request.head:
            raise ShipError("ship intent does not match the request head")
        return str(existing["status"])

    def claim_external(self, connection: sqlite3.Connection, request: ShipRequest) -> None:
        if not self._record_external(connection, request):
            raise UnclaimedShipError("ship intent already recorded")

    @staticmethod
    def _record_external(connection: sqlite3.Connection, request: ShipRequest) -> bool:
        return connection.execute(
            """
            INSERT OR IGNORE INTO external_ship_intents (
                repo, ticket_id, source_comment_id, head, status
            ) VALUES (?, ?, ?, ?, 'pending')
            """,
            (request.repo.lower(), request.ticket_id, request.source_comment_id, request.head),
        ).rowcount == 1

    def finish_external(
        self,
        request: ShipRequest,
        status: str,
        error: str | None,
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._record_external(connection, request)
            connection.execute(
                """
                UPDATE external_ship_intents SET status = ?, error = ?
                WHERE repo = ? AND ticket_id = ? AND source_comment_id = ?
                  AND status = 'pending'
                """,
                (
                    status,
                    error,
                    request.repo.lower(),
                    request.ticket_id,
                    request.source_comment_id,
                ),
            )
            connection.commit()

    def fail_external(self, request: ShipRequest, exc: Exception) -> None:
        """Record why the write failed. One that was refused before it was sent leaves nothing."""
        if isinstance(exc, UnclaimedShipError):
            return
        if not isinstance(exc, RetryableShipError):
            self.finish_external(request, "failed", safe_ship_error(exc))
            return
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM external_ship_intents "
                "WHERE repo = ? AND ticket_id = ? AND source_comment_id = ? AND status = 'pending'",
                (request.repo.lower(), request.ticket_id, request.source_comment_id),
            )

    def _settle_external_ship(
        self,
        ticket: TrackedTicket,
        source_comment_id: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT head FROM external_ship_intents
                WHERE repo = ? AND ticket_id = ? AND source_comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, source_comment_id),
            ).fetchone()
            merged_head = str(row["head"]) if row is not None else ticket.current_head
            self.port._enter_merged(
                connection, ticket.repo, ticket.ticket_id, "shipped",
                merged_head=merged_head,
                changed_lines=ticket.changed_lines if ticket.current_head == merged_head else None,
                ticket=ticket,
            )
            connection.commit()
        self.port._write_state_label(ticket, "merged")
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE external_ship_intents SET settled = 1
                WHERE repo = ? AND ticket_id = ? AND source_comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, source_comment_id),
            )

    def settle_external_ships(self, ticket: TrackedTicket) -> None:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT source_comment_id FROM external_ship_intents
                WHERE repo = ? AND ticket_id = ?
                  AND status = 'completed' AND settled = 0
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        for row in rows:
            self.try_settle_external(ticket, str(row["source_comment_id"]))

    def try_settle_external(
        self,
        ticket: TrackedTicket,
        source_comment_id: str,
    ) -> None:
        try:
            self._settle_external_ship(ticket, source_comment_id)
        except Exception as exc:
            with self.connect() as connection:
                connection.execute(
                    """
                    UPDATE external_ship_intents
                    SET settle_failures = settle_failures + 1
                    WHERE repo = ? AND ticket_id = ? AND source_comment_id = ?
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, source_comment_id),
                )
                failures = int(
                    connection.execute(
                        """
                        SELECT settle_failures FROM external_ship_intents
                        WHERE repo = ? AND ticket_id = ? AND source_comment_id = ?
                        """,
                        (ticket.repo.lower(), ticket.ticket_id, source_comment_id),
                    ).fetchone()[0]
                )
            if failures >= SETTLE_FAILURES_TO_WAKE:
                self.port.wake_grok_once(
                    ticket,
                    reason="ship-failed",
                    source_comment_id=source_comment_id,
                    detail=self.port._project_wake_detail(
                        ticket,
                        (
                            f"merged, but the merged state or label write failed "
                            f"{failures} times: {type(exc).__name__}: {exc}"
                        ),
                    ),
                )


class ReviewShipper:
    """F1-05's ship for T8's after:<approver> ok (the hook_t8 Shipper).

    ship raises unless F1-05 completed an after:<approver> ship intent for
    request.approve_comment_id whose previewed head (_previewed_head: on a
    finish_line: merge ticket, the approval the merge queue holds now) is
    request.head, CI on request.head is green, and request.head is a full
    SHA that is still the PR head. A finish_line: merge ticket that is not
    yet its merge queue's turn (_merge_turn) raises RetryableStateError
    before CI is checked, so T8 reads the ok again next poll: an ok posted
    while the PR conflicts waits for the update whatever CI on the old
    head says. A review.pre_ready not proven at request.head raises
    RetryableStateError too, so the ok ships once it is. The
    ticket is re-read from source, and in those fresh comments the latest
    trusted reviewer verdict must still be that APPROVE, before the ok.
    Last, the comments, reviews and draft events are read again: an
    approver's stop that its author has not lifted, or a late objection
    newer than the ok, is recorded as a hold, wakes Grok once and raises
    RetryableStateError, so the ok ships once it is lifted. What is posted
    between that read and the merge is not seen; that gap is accepted.
    Then ship lands exactly that head in the repo's
    ship_mode. An after: repo fast-forwards base_branch to it, raising if
    that is not a fast-forward, and counts as shipped only when
    base_branch's tip is exactly that head; a squash repo squash-merges it
    or confirms it is already merged. Its own intent is keyed on the ok
    comment, so
    one request never merges twice. Once the completed write for that
    intent has committed, ship no longer raises: a failed merged state or
    label write is retried by Dispatcher.process, and wakes Grok after
    SETTLE_FAILURES_TO_WAKE failed attempts, not polls: the ship's own
    settle and each later process call are attempts, so the wake can come
    on the second poll. Before that commit, any failure raises.
    """

    def __init__(self, dispatcher: Dispatcher, source: PollSource):
        self.dispatcher = dispatcher
        self.source = source

    def ship(self, request: ShipRequest) -> None:
        dispatcher = self.dispatcher
        head = request.head
        policy = f"after:{request.approver}"
        if not _is_full_sha(head):
            raise ShipError(f"ship head {head!r} is not a 40-character SHA")
        if not dispatcher.ship.has_completed_intent(
            request.repo, request.ticket_id, request.approve_comment_id, policy
        ):
            raise ShipError(f"no completed {policy} ship intent for {head}")
        ticket = self._ticket(request)
        latest = dispatcher._standing_approve(ticket)
        if (
            latest is None
            or latest[0].id != request.approve_comment_id
            or latest[1].get("verdict") != "APPROVE"
        ):
            raise ShipError(
                f"latest review verdict is not APPROVE {request.approve_comment_id}"
            )
        ok = next(
            (item for item in ticket.comments if item.id == request.source_comment_id),
            None,
        )
        if ok is None or _comment_order(latest[0]) >= _comment_order(ok):
            raise ShipError(
                f"APPROVE {request.approve_comment_id} does not precede "
                f"ok {request.source_comment_id}"
            )
        if ticket.factory.ship != policy:
            raise ShipError(f"ticket ship policy is {ticket.factory.ship}")
        if dispatcher._previewed_head(ticket, request.approve_comment_id) != head:
            raise ShipError(f"no completed {policy} ship intent for {head}")
        if ticket.current_head != head:
            raise ShipError(f"PR head is {ticket.current_head}, not {head}")
        if ticket.closed:
            raise RetryableStateError(f"PR closed before {head} shipped")
        if not dispatcher._merge_turn(ticket):
            raise RetryableStateError(f"{head} waits its turn in the merge queue")
        result = ticket.ci.get(head)
        if result is None or not result.clears:
            waits = f" ({', '.join(result.unsettled)})" if result and result.unsettled else ""
            if waits and result and result.wait_code == "ci":
                raise RetryableStateError(f"CI on {head} is not green yet{waits}")
            raise ShipError(f"CI on {head} is not green{waits}")
        if dispatcher._local_gate_missing(ticket, head):
            if (failure := dispatcher._local_gate_failure(ticket, head)) is not None:
                with dispatcher._connect() as connection:
                    dispatcher._end_local_gate_wait(connection, (ticket.repo.lower(), ticket.ticket_id))
                raise ShipError(f"ci.local_gate failed at {head}: {failure}")
            dispatcher._ask_local_gate(ticket, request.approve_comment_id, head)
            dispatcher._wait_for_local_gate(ticket, request.approve_comment_id, head)
            raise RetryableStateError(f"ci.local_gate has no pass at {head}")
        if not ticket.merged:
            # after: writes the configured branch even when the finish line is
            # ready-for-review. Preserve the queue's separate ancestry check.
            target = ticket.factory.base_branch
            wait = None
            if ticket.factory.finish_line == "merge":
                wait = dispatcher._stale_base_wait(ticket, head)
            if wait is None and (ticket.factory.finish_line != "merge" or ticket.pr_base not in (None, target)):
                wait = dispatcher._protected_base_wait(ticket, target, head)
            if wait is not None:
                if wait.code == protected_base.WAIT:
                    key = (ticket.repo.lower(), ticket.ticket_id)
                    dispatcher._external_base_waits[key] = (request.approve_comment_id, head)
                raise RetryableStateError(f"{head} waits: {wait.detail}")
            if dispatcher._checks_unproven(ticket, head) or dispatcher._pre_ready_unmet(ticket, head):
                raise RetryableStateError(f"review.pre_ready is not proven at {head}")
            self._check_stops(request, ticket, latest[0], ok)
        status = dispatcher.ship.external_status(request)
        fresh = status is None
        if status in (None, "pending"):
            claim = partial(dispatcher.ship.claim_external, request=request)
            if ship_mode(ticket.factory.ship) == "fast-forward":
                self._fast_forward(request, ticket, fresh, claim)
            elif dispatcher.review_actions.is_merged(ticket, head):
                pass
            elif not fresh:
                raise ShipError(f"ship of {head} has no recorded result")
            else:
                try:
                    dispatcher.holds.ship_head(ticket, head, claim)
                except Exception as exc:
                    dispatcher.ship.fail_external(request, exc)
                    raise
            dispatcher.ship.finish_external(request, "completed", None)
        elif status != "completed":
            raise ShipError(f"ship of {head} is {status}; not shipping again")
        try:
            dispatcher.ship.try_settle_external(ticket, request.source_comment_id)
        except Exception:
            # The completed write has committed; Dispatcher.process retries.
            pass

    def _check_stops(
        self, request: ShipRequest, ticket: TrackedTicket, approve: Comment, ok: Comment
    ) -> None:
        dispatcher = self.dispatcher
        ticket = dispatcher._reread_stops(ticket)
        row: dict[str, object] = {
            "approve_comment_id": approve.id,
            "approved_at": approve.created_at,
            "approved_head": request.head,
        }
        held = dispatcher._queue_hold(ticket, row, request.head)
        if held is None or (
            held.stop is None
            and held.unread is None
            and held.objection is not None
            and ok.created_at > _changed_at(held.objection)
        ):
            return
        if held.unread is None:
            dispatcher._record_queue_hold(ticket, row, request.head, held)
        raise RetryableStateError(f"{request.head} is held: {', '.join(held.reasons) or held.unread}")

    def _fast_forward(
        self,
        request: ShipRequest,
        ticket: TrackedTicket,
        fresh: bool,
        claim: Callable[[sqlite3.Connection], None],
    ) -> None:
        """Confirm only when base_branch's tip is exactly request.head.

        is_merged(head) is not enough: a squash or a merge commit made
        elsewhere also merges the PR at that head, and a merge commit even
        makes head reachable, but the branch is then not the approved SHA.
        """
        actions = self.dispatcher._review_actions(ticket)
        head = request.head
        branch = ticket.factory.base_branch
        try:
            tip = actions.branch_tip(ticket, branch)
            if tip == head:
                return
            if not fresh:
                raise ShipError(f"ship of {head} has no recorded result")
            if actions.is_merged(ticket, head):
                raise ShipError(
                    f"{branch} is {tip}, not {head}; the PR was merged another way"
                )
            self.dispatcher.holds.ship_head(ticket, head, claim)
            try:
                tip = actions.branch_tip(ticket, branch)
            except Exception as exc:
                # Only the inner safe detail or the class name: str(exc) of
                # an adapter error can hold gh's stdout or stderr.
                inner = getattr(exc, "safe_detail", None)
                tip = (
                    f"unreadable ({type(exc).__name__}: {inner})"
                    if isinstance(inner, str) and inner
                    else f"unreadable ({type(exc).__name__})"
                )
            if tip != head:
                raise ShipError(f"{branch} is {tip}, not {head}, after fast-forward")
        except Exception as exc:
            if fresh:
                self.dispatcher.ship.fail_external(request, exc)
            raise

    def _ticket(self, request: ShipRequest) -> TrackedTicket:
        tracker = self.dispatcher._tracker(request.repo, request.ticket_id)
        if tracker is None:
            raise ShipError(f"{request.repo}#{request.ticket_id} is not tracked")
        # #108 (#42 N3): a merged PR is read, not dropped; the is_merged
        # check in ship confirms it.
        ref = TicketRef(request.repo, request.ticket_id, tracker, allow_merged=True)
        fresh_reader = getattr(self.source, "fresh_ticket", None)
        if fresh_reader is not None:
            fresh = fresh_reader(ref)
            found = () if fresh is None else (fresh,)
        else:
            found = self.source.tracked_tickets((ref,))
        found = [
            item
            for item in found
            if item.repo.lower() == request.repo.lower()
            and item.ticket_id == request.ticket_id
        ]
        if len(found) != 1:
            raise ShipError(f"{request.repo}#{request.ticket_id} was not found")
        try:
            observed = self.dispatcher._observed(found[0])
            return self.dispatcher._routed(observed or found[0])
        except (BaseMismatch, RouteError) as error:
            raise ShipError(str(error)) from error
