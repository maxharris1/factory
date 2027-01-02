"""Hold gate and approver checks before ship."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from math import inf
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from lib.dispatch.constants import (
    _NOT_FINISHED,
    OK_COVERED_STATES,
    OK_UNREAD,
    OK_WITHOUT_APPROVE,
    TERMINAL_STATES,
    OkReading,
)
from lib.dispatch.errors_text import safe_ship_error
from lib.dispatch.helpers import (
    _base_update_key,
    _comment_link,
    _is_full_sha,
    _matching_head,
    _round_number,
    _scope,
    ship_mode,
    source_issue_closed,
)
from lib.dispatch.ok_note import HeldStop, LatestVerdict, no_hold_body, ok_marker, other_head_body
from lib.dispatch.qa import HoldView, QaCoordinator
from lib.dispatch.review import DecisionMeta, ReviewCoordinator
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import (
    OK_WAITS_FOR_CI,
    Comment,
    HoldCarry,
    MovedHeadProbe,
    PinCheck,
    ReviewActions,
    ShipError,
    TrackedTicket,
    UnclaimedShipError,
    VerifiedPinStaleError,
)
from lib.dispatch.verdict.repeat import Stop
from lib.factory_md import DEFAULT_HOLD_APPROVER, DEFAULT_HOLD_LABEL, HoldConfig
from lib.handoff import parse_comment
from lib.hold import VISUAL_QA_REASON, HoldDecision, decide, ok_carries
from lib.orch_yml import Approvals
from lib.queue import (
    PINS, Job, JobRequest, SQLiteJobQueue, cancel_queued, mark_partners_stale, mark_pin_stale, pair_pin,
)
from lib.rule_engine import (
    Escalate,
    HeadProbe,
    Land,
    MovedHeadFacts,
    Outcome,
    Wait,
    git_path,
    sha,
)
from lib.rule_engine import decide as engine_decide
from lib.update_check import MovedHead
from lib.verified_dependency import evaluate_verified_dependency

if TYPE_CHECKING:
    from lib.feeder.runner import Feeder, VerifiedPins
    from lib.feeder_gates import Ref

_HELD_BASE_UPDATE = "held-base-update"
ALWAYS_HELD = ("supabase/migrations/**", ".github/**", "factory.md")


def pin_key(pin: sqlite3.Row) -> tuple[str, str, str]:
    return pin["repo"], pin["ticket_id"], pin["blocker"]


def _enrolled(pin: sqlite3.Row, pins: VerifiedPins) -> list[tuple[Ref, Ref]]:
    repo = pin["repo"]
    return [
        (consumer, blocker) for consumer, blocker in pins.policies
        if consumer.repo == repo and consumer.label(repo) == pin["consumer"] and blocker.label(repo) == pin["blocker"]
    ]


def _pair_of(pin: sqlite3.Row, pins: VerifiedPins) -> set[str]:
    """The blockers these pins pair for this pin's consumer, or none when its own is not among them."""
    repo = pin["repo"]
    pair = {
        edge[1].label(repo) for edge in pins.policies
        if edge[0].repo == repo and edge[0].label(repo) == pin["consumer"] and pins.paired(edge)
    }
    return pair if pin["blocker"] in pair else set()


def record_pairs(
    connection: sqlite3.Connection, pinned: Iterable[sqlite3.Row], pins: VerifiedPins, *, stage: str, at: float,
) -> None:
    """Record each pair these pins belong to now. Pins stamped before that were never decided as a pair, so
    they go stale."""
    for pin in pinned:
        repo, ticket_id, _ = pin_key(pin)
        added = [pair_pin(connection, repo, ticket_id, blocker) for blocker in _pair_of(pin, pins)]
        if any(added):
            mark_partners_stale(connection, *pin_key(pin), at=at, stage=stage)


def _pair_problem(connection: sqlite3.Connection, pin: sqlite3.Row, pins: VerifiedPins, now: float) -> str | None:
    """Why a pin recorded as paired fails whatever its own proof says: it expired, the pins no longer pair it, or
    its partner has no recorded decision."""
    if not pin["paired"]:
        return None
    if pin["fresh_until"] <= now:
        return "stale-read"
    recorded = {row[0] for row in connection.execute(
        "SELECT blocker FROM verified_pins WHERE repo = ? AND ticket_id = ?", pin_key(pin)[:2],
    )}
    return None if {pin["blocker"]} < _pair_of(pin, pins) <= recorded else "unauthorized-mode"


def mark_failed_pins(
    connection: sqlite3.Connection, checks: Iterable[tuple[sqlite3.Row, PinCheck]], pins: VerifiedPins,
    *, stage: str, now: float,
) -> list[tuple[sqlite3.Row, PinCheck]]:
    """Mark each pin that failed its check stale, then the pins paired with it. Returns the checks that passed.

    A check counts only for the exact decision it read.
    """
    checks = list(checks)
    record_pairs(connection, [pin for pin, _ in checks], pins, stage=stage, at=now)
    passed: list[tuple[sqlite3.Row, PinCheck]] = []
    failed: list[tuple[sqlite3.Row, PinCheck]] = []
    for read, check in checks:
        pin = connection.execute(
            f"SELECT * FROM {PINS} WHERE repo = ? AND ticket_id = ? AND blocker = ? AND decision = ?"
            " AND state = 'fresh'", (*pin_key(read), read["decision"]),
        ).fetchone()
        if pin is None:
            continue
        reason = _pair_problem(connection, pin, pins, now) or check.reason_code
        if reason is None and check.fresh_until > now:
            passed.append((pin, check))
            continue
        failed.append((pin, check))
        mark_pin_stale(connection, *pin_key(pin), at=check.at, stage=stage, reason_code=reason or "stale-read")
    for pin, check in failed:
        mark_partners_stale(connection, *pin_key(pin), at=check.at, stage=stage)
    return passed


def claim_checked(
    queue: SQLiteJobQueue, pins: VerifiedPins, recipient: str, *, log: Callable[[str], None] | None = None,
) -> Job | None:
    """Claim a job after checking the current proof of every pinned ticket that has one queued.

    Paired tickets can be claimed only this way. A proof that fails, or a pair that expired, is recorded before any
    work starts. A proof that passes never extends its pin, and a pin stamped during the reads waits for the next
    claim.
    """
    with queue.connect() as connection:
        pinned = connection.execute(
            f"""SELECT * FROM {PINS} AS pin WHERE state = 'fresh' AND EXISTS (
                SELECT 1 FROM jobs WHERE lower(repo) = pin.repo AND ticket_id = pin.ticket_id
                    AND state = 'queued' AND recipient = ?
            )""", (recipient,),
        ).fetchall()
    now = queue.now()
    checks = [
        (pin, check_pin(pin, pins, clock=queue.now, log=log)) for pin in pinned
        if pin["fresh_until"] > now or pin["paired"] or _pair_of(pin, pins)
    ]
    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        passed = mark_failed_pins(connection, checks, pins, stage="claim", now=queue.now())
        connection.commit()
    return queue.claim(recipient, checked_pins={pin["decision"] for pin, _ in passed})


def check_pin(
    pin: sqlite3.Row, pins: VerifiedPins, *, clock: Callable[[], float], log: Callable[[str], None] | None
) -> PinCheck:
    """Check current proof against the exact PR, head, base and artifact pinned."""

    def failed(reason_code: str) -> PinCheck:
        at = clock()
        return PinCheck(reason_code, at, at)

    repo = pin["repo"]
    enrolled = _enrolled(pin, pins)
    if not enrolled:
        return failed("unauthorized-mode")
    pair = enrolled[0]
    policy = pins.policies[pair]
    if len(enrolled) > 1 or policy.dependency != pair[1]:
        return failed("incomplete-policy")
    try:
        evidence = pins.read_evidence(pair, policy)
    except Exception as exc:
        if log is not None:
            log(f"cannot recheck verified pin of {repo} {pin['consumer']} on {pin['blocker']}: "
                f"{safe_ship_error(exc)}")
        return failed("provider-unavailable")
    at = clock()
    result = evaluate_verified_dependency(policy, evidence, now=at)
    fresh_until = at + policy.max_read_age_seconds
    reason: str | None = None
    if not result.satisfied:
        reason = result.reason_code
    elif ((policy.expected_pr_repo or "").lower(), result.pr_number) != (pin["pr_repo"], pin["pr_number"]):
        reason = "pr-mismatch"
    elif result.source_sha != pin["source_sha"]:
        reason = "moved-head"
    elif result.base_sha != pin["base_sha"]:
        reason = "moved-base"
    elif result.artifact_digest != pin["artifact_digest"]:
        reason = "contract-digest-mismatch"
    elif not at < fresh_until < inf:
        reason = "incomplete-policy"
    return PinCheck(reason, at, fresh_until)


def _ok_head(comment: Comment) -> str | None:
    head = parse_comment(comment.body).as_dict().get("head")
    return head if head is not None and _is_full_sha(head) else None


@runtime_checkable
class HoldPort(Protocol):
    qa: QaCoordinator
    review: ReviewCoordinator
    feeder: Feeder | None
    _merged_repos: set[str]

    def _approval_covers(self, ticket: TrackedTicket, approved_head: str, head: str) -> bool: ...

    def _capture_upkeep(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, head: str | None, *, merged: bool,
    ) -> None: ...

    def _base_update_out(self, ticket: TrackedTicket) -> bool: ...

    def _base_update_request(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        review_round: int,
        instruction: str,
    ) -> JobRequest: ...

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

    def _flag_attention_once(
        self,
        connection: sqlite3.Connection,
        repo: str,
        ticket_id: str,
        reason: str,
        detail: str,
    ) -> None: ...

    def _flag_dropped(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        request: JobRequest,
        job: Job,
    ) -> None: ...

    def _fresh_issue(self, ticket: TrackedTicket) -> TrackedTicket: ...

    def _held_stop(self, ticket: TrackedTicket) -> tuple[Stop, Comment] | None: ...

    def _job_detail(
        self,
        ticket: TrackedTicket,
        *,
        action: str,
        head: str | None = None,
        round_number: int | None = None,
        instruction: str | None = None,
        resume: bool = False,
        cap: int | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> str: ...

    def _latest_fix_answer(
        self,
        ticket: TrackedTicket,
        approve: Comment,
        head: str,
    ) -> Comment: ...

    def _latest_review_verdict(
        self,
        ticket: TrackedTicket,
    ) -> tuple[Comment, dict[str, str]] | None: ...

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions: ...

    def _review_context(self, ticket: TrackedTicket) -> tuple[str | None, int]: ...

    def _stop_disputed(
        self,
        ticket: TrackedTicket,
        verdict: Comment,
        stop: Stop,
    ) -> frozenset[str]: ...

    def _write_state_label(self, ticket: TrackedTicket, state: str) -> None: ...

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


class HoldCoordinator:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        approvals: Approvals,
        trusted_logins: Mapping[str, Mapping[str, frozenset[str]]],
        hold_carry: HoldCarry | None,
        moved_head: MovedHeadProbe | None,
        log: Callable[[str], None] | None,
        port: HoldPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.approvals = approvals
        self.trusted_logins = trusted_logins
        self.hold_carry = hold_carry
        self.moved_head = moved_head
        self.log = log
        self.port = port
        self._hold_carries: dict[tuple[str, str, str, str, tuple[str, ...]], bool] = {}
        self._moved_heads: dict[tuple[str, str, str, str], MovedHead | None] = {}

    def _effective_hold_and_approvers(
        self, ticket: TrackedTicket
    ) -> tuple[HoldConfig, tuple[str, ...]]:
        if ticket.factory.configured_hold_applies:
            hold = ticket.factory.hold
            assert hold is not None
            return self.addressed(hold), self.hold_approvers(hold)
        assert ticket.factory.hold_applies
        candidates = tuple(
            sorted(
                self.approvals.logins
                if self.approvals.listed
                else self.trusted_logins.get("github", ())
            )
        )
        primary = candidates[0] if candidates else DEFAULT_HOLD_APPROVER
        return HoldConfig(label=DEFAULT_HOLD_LABEL, approver=primary, paths=()), candidates

    def hold_approvers(self, hold: HoldConfig) -> tuple[str, ...]:
        """The logins that may clear hold on this Factory (Approvals.hold_approvers)."""
        return self.approvals.hold_approvers(hold, self.trusted_logins.get("github", {}))

    def addressed(self, hold: HoldConfig) -> HoldConfig:
        """hold with approver set to the one a held PR asks: the first who may clear it
        here, else factory.md's own."""
        return replace(hold, approver=next(iter(self.hold_approvers(hold)), hold.approver))

    def refuse_stale_pins(
        self, ticket: TrackedTicket, claim: Callable[[sqlite3.Connection], None] | None = None
    ) -> bool:
        """Whether a verified pin refuses this ship, recording each refusal once. Proof
        that passes here never extends the pin. The proof is read outside any transaction,
        so the pins are read again after it: one that went stale, expired or was stamped
        meanwhile refuses too. claim runs in that last transaction when no pin refuses."""
        with self.connect() as connection:
            pins = self._pins(connection, ticket)
        if not pins and claim is None:
            return False
        checks = {
            pin["decision"]: self._check_pin(pin)
            for pin in pins if pin["state"] == "fresh" and pin["fresh_until"] > self.queue.now()
        }
        refused = False
        lapsed: list[sqlite3.Row] = []
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = self.queue.now()
            verified = self.port.feeder and self.port.feeder.verified_pins
            if verified:
                record_pairs(connection, pins, verified, stage="handoff", at=now)
            for pin in self._pins(connection, ticket):
                last = self._last_pin_event(connection, pin)
                check = checks.get(pin["decision"])
                if pin["state"] == "stale":
                    reason = last[1] or "stale-evidence"
                elif pin["fresh_until"] <= now:
                    reason = "stale-read"
                elif check is None:
                    refused = True  # Stamped since the first read: the next poll checks it.
                    continue
                else:
                    problem = (verified and _pair_problem(connection, pin, verified, now)) or check.reason_code
                    if problem is None and check.fresh_until > now:
                        continue
                    reason = problem or "stale-read"
                refused = True
                if pin["state"] == "fresh":
                    lapsed.append(pin)
                if last == ("handoff", reason):
                    continue
                mark_pin_stale(connection, *pin_key(pin), at=now, stage="handoff", reason_code=reason)
                if self.log is not None:
                    self.log(
                        f"ship refused: {ticket.repo}#{ticket.ticket_id} verified pin on {pin['blocker']}: {reason}"
                    )
            for pin in lapsed:
                mark_partners_stale(connection, *pin_key(pin), at=now, stage="handoff")
            if claim is not None and not refused:
                claim(connection)
            connection.commit()
        return refused

    def require_fresh_pins(
        self, ticket: TrackedTicket, claim: Callable[[sqlite3.Connection], None] | None = None
    ) -> None:
        """Raise, before a ship writes anything, when its source issue closed or the feeder
        has yet to settle whether it did, a verified pin refuses it or the database does.
        claim records the send, so its record exists only once nothing refused."""
        feeder = self.port.feeder
        if feeder is not None and (ticket.repo.lower(), ticket.ticket_id) in feeder.unsettled_closures:
            raise UnclaimedShipError("the source issue reads as closed and is not settled yet")
        try:
            with self.connect() as connection:
                if source_issue_closed(connection, ticket):
                    raise UnclaimedShipError("the source issue closed while the PR was open")
            refused = self.refuse_stale_pins(ticket, claim)
        except sqlite3.Error as exc:
            raise UnclaimedShipError(f"ship refusals unchecked: {type(exc).__name__}") from exc
        if refused:
            raise VerifiedPinStaleError("verified-pin-stale")

    def pins_lapsed(self, connection: sqlite3.Connection, ticket: TrackedTicket) -> bool:
        """Whether a pin is stale or expired now, by its row alone."""
        now = self.queue.now()
        return any(pin["state"] == "stale" or pin["fresh_until"] <= now for pin in self._pins(connection, ticket))

    @staticmethod
    def _pins(connection: sqlite3.Connection, ticket: TrackedTicket) -> list[sqlite3.Row]:
        return connection.execute(
            f"SELECT * FROM {PINS} WHERE repo = ? AND ticket_id = ?",
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchall()

    def _check_pin(self, pin: sqlite3.Row) -> PinCheck:
        feeder = self.port.feeder
        if feeder is None:
            now = self.queue.now()
            return PinCheck("unauthorized-mode", now, now)
        return check_pin(pin, feeder.verified_pins, clock=self.queue.now, log=self.log)

    @staticmethod
    def _last_pin_event(connection: sqlite3.Connection, pin: sqlite3.Row) -> tuple[str, str | None]:
        """Never missing: stamping a pin writes its intake event."""
        event = connection.execute(
            "SELECT stage, reason_code FROM verified_pin_events "
            "WHERE repo = ? AND ticket_id = ? AND blocker = ? ORDER BY id DESC LIMIT 1",
            pin_key(pin),
        ).fetchone()
        return event["stage"], event["reason_code"]

    def gate(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        *, accepted_ready: bool = False,
    ) -> tuple[bool, str] | None:
        """Issue #86: None lets T4 merge; otherwise the APPROVE stays
        unhandled and T4 re-checks it on every poll, at whatever the head
        then is. A held PR moves to awaiting-ok once per head and wakes
        Grok Bot once per head with the PR and head. A stale verified pin refuses
        first, held repo or not."""
        if self.refuse_stale_pins(ticket):
            return False, "verified-pin-stale"
        if not ticket.factory.hold_applies:
            return None
        hold, _approvers = self._effective_hold_and_approvers(ticket)
        decision = self.decision(ticket, head)
        if decision.unread is not None:
            return False, "hold-unread"
        if not decision.blocks:
            return None
        if ticket.mergeable_state in ("dirty", "behind"):
            return self.base_update(ticket, comment, head, accepted_ready=accepted_ready)
        scope = (ticket.repo.lower(), ticket.ticket_id)
        reasons = ",".join(decision.reasons)
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT head, approver, reasons FROM ship_holds
                WHERE repo = ? AND ticket_id = ?
                """,
                scope,
            ).fetchone()
        state, _round = self.port._review_context(ticket)
        stored = None if row is None else (row["head"], row["approver"], row["reasons"])
        if state != "awaiting-ok" or stored != (head, hold.approver, reasons):
            if state != "awaiting-ok":
                self.port._write_state_label(ticket, "awaiting-ok")
            with self.connect() as connection:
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
                            THEN ship_holds.held_at ELSE excluded.held_at END,
                        changed_at = CASE WHEN ship_holds.head != excluded.head THEN NULL
                            WHEN ship_holds.approver != excluded.approver
                                OR ship_holds.reasons != excluded.reasons
                            THEN excluded.held_at ELSE ship_holds.changed_at END
                    """,
                    (
                        *scope,
                        head,
                        hold.approver,
                        reasons,
                        comment.id,
                        self.queue.now(),
                    ),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO verdict_acceptances VALUES (?, ?, ?, ?)",
                    (*scope, comment.id, self.queue.now()),
                )
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    "awaiting-ok",
                    source="hold-gate",
                    at=self.queue.now(),
                )
                connection.commit()
        detail = {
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
        if ticket.factory.qa is not None:
            qa = self.port.qa.held(ticket, head, VISUAL_QA_REASON in decision.reasons)
            if qa is None:
                return False, "awaiting-ok"
            detail["qa"] = qa
        self.port.wake_grok_once(
            ticket,
            reason="awaiting-ok",
            source_comment_id=comment.id,
            head=head,
            detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
        )
        return False, "awaiting-ok"

    def base_update(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        head: str,
        *, accepted_ready: bool = False,
    ) -> tuple[bool, str]:
        _state, review_round = self.port._review_context(ticket)
        base = ticket.factory.base_branch
        source = self.port._latest_fix_answer(ticket, comment, head)
        request = self.port._base_update_request(
            ticket,
            source,
            head,
            review_round,
            f"The approved PR is {ticket.mergeable_state} against {base} while "
            f"it waits for an ok: merge {base} in.",
        )
        out = self.port._base_update_out(ticket)
        job = None
        ticket = self.port._fresh_issue(ticket)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if accepted_ready:
                self.port._capture_upkeep(connection, ticket, head, merged=False)
            if not out:
                job, _answered = self.port._enqueue_step(
                    connection,
                    ticket,
                    source,
                    request,
                    dedupe_key=_base_update_key(ticket, head),
                )
            connection.execute(
                """
                INSERT OR IGNORE INTO review_events (
                    repo, ticket_id, comment_id, outcome
                ) VALUES (?, ?, ?, ?)
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id, _HELD_BASE_UPDATE),
            )
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "fixing",
                source="held-base-update",
                at=self.queue.now(),
                guard=_NOT_FINISHED,
            )
            if job is not None:
                self.port._flag_dropped(connection, ticket, request, job)
            connection.commit()
        self.port._write_state_label(ticket, "fixing")
        return True, _HELD_BASE_UPDATE

    def replay_base_update(
        self, ticket: TrackedTicket, comment: Comment
    ) -> tuple[bool, str] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM review_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND outcome = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id, _HELD_BASE_UPDATE),
            ).fetchone()
        if row is None:
            return None
        self.port._write_state_label(ticket, self.port._review_context(ticket)[0])
        return True, _HELD_BASE_UPDATE

    def resume_after_hold(
        self, ticket: TrackedTicket, comment: Comment
    ) -> tuple[bool, str] | None:
        """An approver's `kind=go state=building` on a held PR (`awaiting-ok`)
        clears the hold, supersedes the held APPROVE, and sends the PR back to
        the builder with the approver's feedback (E4-1 Request Changes)."""
        if not self.may_approve_go(comment.author):
            return None
        scope = (ticket.repo.lower(), ticket.ticket_id)
        dedupe_key = f"hold-changes:{_scope(ticket.repo, ticket.ticket_id)}:{comment.id}"
        ticket = self.port._fresh_issue(ticket)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT 1 FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
            row = connection.execute(
                """
                SELECT workflow_state, review_round, generation
                FROM ticket_state WHERE repo = ? AND ticket_id = ?
                """,
                scope,
            ).fetchone()
            if existing is not None:
                state = str(row["workflow_state"]) if row is not None and row["workflow_state"] else "building"
                connection.commit()
                self.port._write_state_label(ticket, state)
                return True, "queued-hold-changes"
            if row is None or row["workflow_state"] != "awaiting-ok":
                connection.commit()
                return None
            hold = connection.execute(
                "SELECT approve_comment_id FROM ship_holds WHERE repo = ? AND ticket_id = ?",
                scope,
            ).fetchone()
            now = self.queue.now()
            if hold is not None and hold["approve_comment_id"]:
                approve_id = str(hold["approve_comment_id"])
                connection.execute(
                    """
                    INSERT OR IGNORE INTO handled_comments (
                        repo, ticket_id, comment_id, outcome
                    ) VALUES (?, ?, ?, 'superseded-hold-changes')
                    """,
                    (*scope, approve_id),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO handled_times VALUES (?, ?, ?, ?)",
                    (*scope, approve_id, now),
                )
            connection.execute(
                "DELETE FROM ship_holds WHERE repo = ? AND ticket_id = ?",
                scope,
            )
            open_qa = connection.execute(
                """
                SELECT qa_runs.run_id, jobs.id AS job_id, jobs.state AS job_state
                FROM qa_runs LEFT JOIN jobs ON jobs.id = qa_runs.job_id
                WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ?
                  AND qa_runs.state IN ('queued', 'running')
                """,
                scope,
            ).fetchall()
            for qa_row in open_qa:
                if qa_row["job_state"] == "queued" and qa_row["job_id"] is not None:
                    cancel_queued(connection, str(qa_row["job_id"]), "qa-hold-changes", now)
                connection.execute(
                    """
                    UPDATE qa_runs SET state = 'cancelled', reason = 'hold-changes', finished_at = ?
                    WHERE run_id = ?
                    """,
                    (now, qa_row["run_id"]),
                )
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "building",
                source="hold-changes",
                at=now,
                also={
                    "approved_head": None,
                    "approved_at": None,
                    "approve_comment_id": None,
                },
            )
            self.port._enqueue_step(
                connection,
                ticket,
                comment,
                JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="build",
                    recipient=ticket.factory.builder_harness,
                    source_comment_id=comment.id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=int(row["generation"]),
                    head=ticket.current_head,
                    detail=self.port._job_detail(
                        ticket,
                        action="build",
                        head=ticket.current_head,
                        round_number=int(row["review_round"]) + 1,
                        instruction=_comment_link(comment),
                        resume=True,
                        cap=self.port._effective_cap(ticket, connection),
                        connection=connection,
                    ),
                ),
                dedupe_key=dedupe_key,
            )
            connection.commit()
        self.port._write_state_label(ticket, "building")
        return True, "queued-hold-changes"

    def read_moved_head(self, ticket: TrackedTicket, ok: str, head: str) -> MovedHead | None:
        base = ticket.factory.base_branch
        key = (ticket.repo.lower(), base, ok, head)
        if key not in self._moved_heads:
            self._moved_heads[key] = None
            if self.moved_head is not None:
                try:
                    self._moved_heads[key] = self.moved_head(ticket.repo, base, ok, head)
                except Exception as exc:
                    if self.log is not None:
                        self.log(
                            f"moved head unread: {ticket.repo}#{ticket.ticket_id}: "
                            f"{type(exc).__name__}"
                        )
        return self._moved_heads[key]

    def clear_moved_heads(self) -> None:
        self._moved_heads = {}

    def _rule_on_moved_head(self, ticket: TrackedTicket, ok: str, head: str) -> Outcome:
        try:
            ok_head, new_head = sha(ok), sha(head)
        except ValueError:
            return Escalate("bad-sha")
        hold = ticket.factory.effective_hold
        result = ticket.ci.get(head)
        ci = "unknown" if result is None else result.status
        moved = self.read_moved_head(ticket, ok, head)
        try:
            held = tuple(git_path(pattern) for pattern in (*(hold.paths if hold else ()), *ALWAYS_HELD))
            probe = None if moved is None else HeadProbe(
                parents=tuple(sha(parent) for parent in moved.parents),
                second_parent_on_base=moved.second_parent_on_base,
                remerge_empty=moved.remerge_empty,
                changed_paths=tuple(git_path(path) for path in sorted(moved.paths)),
                scan=moved.scan.status,
            )
        except ValueError:
            held, probe = (), None
        ruling = engine_decide(MovedHeadFacts(ok_head, new_head, probe, held, ci))
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.port.review.log_ruling(
                connection,
                ticket,
                "moved-head",
                f"{ok}..{head}",
                ruling,
                (),
                meta=DecisionMeta(head=head),
            )
            connection.commit()
        return ruling.outcome

    def decision(self, ticket: TrackedTicket, head: str) -> HoldDecision:
        return self._read_hold(ticket, head)[0]

    def label_holds(self, ticket: TrackedTicket) -> bool | None:
        """Whether the hold label is on by lib/hold.py's event rule, or None while that is
        unread. An ok clears a hold for the head it names, so it does not count here."""
        if ticket.factory.gate_faults:
            return None
        hold = ticket.factory.effective_hold or HoldConfig()
        if hold.label.casefold() in {name.casefold() for name in ticket.labels or ()}:
            return True
        if not ticket.factory.configured_hold_applies:
            return False
        hold, approvers = self._effective_hold_and_approvers(ticket)
        allowed = tuple(login for login in approvers if self.may_approve(login))
        decision = decide(
            replace(hold, paths=()),
            labels=ticket.labels,
            changed_files=(),
            label_events=ticket.label_events,
            factory_md_trust_changed=None,
            comments=(),
            approver_allowed=bool(allowed),
            covers=lambda _head: False,
            approvers=allowed,
        )
        return None if decision.unread is not None else decision.blocks

    def _read_hold(
        self, ticket: TrackedTicket, head: str, ok_head: str | None = None
    ) -> tuple[HoldDecision, bool, bool]:
        if ticket.factory.gate_faults:
            return HoldDecision(unread=f"factory.md: {'; '.join(ticket.factory.gate_faults)}"), True, False
        hold, approvers = self._effective_hold_and_approvers(ticket)
        allowed_approvers = tuple(login for login in approvers if self.may_approve(login))
        visual = self.port.qa.visual_hold(ticket)
        carry_paths = (*hold.paths, "**") if visual else hold.paths
        waited = False
        coverage_unread = False

        def covers(ok_head: str) -> bool:
            nonlocal waited, coverage_unread
            covered, waits, unread = self._ok_coverage(ticket, ok_head, head, carry_paths)
            waited = waited or waits
            coverage_unread = coverage_unread or unread
            return covered

        decision = decide(
            hold,
            labels=ticket.labels,
            changed_files=ticket.changed_files,
            label_events=ticket.label_events,
            factory_md_trust_changed=ticket.factory_md_trust_changed,
            orch_yml_trust_changed=ticket.orch_yml_trust_changed,
            comments=ticket.comments,
            approver_allowed=bool(allowed_approvers),
            covers=covers,
            check_configured_hold=ticket.factory.configured_hold_applies,
            visual_qa_hold=visual,
            approvers=allowed_approvers,
        )
        if waited and decision.blocks and decision.unread is None:
            decision = replace(decision, unread=OK_WAITS_FOR_CI)
        if ok_head is None or not decision.reasons:
            return decision, coverage_unread, False
        waited = False
        covered = covers(ok_head)
        return decision, coverage_unread or waited, covered

    def ok_covers(self, ticket: TrackedTicket, ok_head: str, head: str) -> tuple[bool, str | None]:
        """Whether an ok naming ok_head covers head, by the rule that clears a hold,
        and what that still waits for. An ok that cannot be read covers nothing: it may
        name a commit that does not exist, and only a new ok would settle it."""
        hold = ticket.factory.effective_hold
        paths = hold.paths if hold is not None else ()
        if self.port.qa.visual_hold(ticket):
            paths = (*paths, "**")
        covered, waits, _unread = self._ok_coverage(ticket, ok_head, head, paths)
        return covered, OK_WAITS_FOR_CI if waits else None

    def _ok_coverage(
        self, ticket: TrackedTicket, ok_head: str, head: str, paths: tuple[str, ...]
    ) -> tuple[bool, bool, bool]:
        """Whether the ok covers head, waits on head's CI, or could not be read."""
        if ticket.factory.rule_engine != "on":
            if self.port._approval_covers(ticket, ok_head, head):
                return True, False, False
            carries = self._ok_carries(ticket, ok_head, head, paths)
            return carries is True, False, carries is None
        if _matching_head(ok_head, head) is not None:
            return True, False, False
        outcome = self._rule_on_moved_head(ticket, ok_head, head)
        unread = (
            outcome == Escalate("probe-unknown")
            and self.moved_head is not None
            and self.read_moved_head(ticket, ok_head, head) is None
        )
        return isinstance(outcome, Land), isinstance(outcome, Wait), unread

    def _ok_carries(
        self, ticket: TrackedTicket, ok_head: str, head: str, paths: tuple[str, ...]
    ) -> bool | None:
        if self.hold_carry is None:
            return False
        base = ticket.factory.base_branch
        key = (ticket.repo.lower(), base, ok_head, head, paths)
        if key in self._hold_carries:
            return self._hold_carries[key]
        try:
            update = self.hold_carry(ticket.repo, base, ok_head, head)
            carries = ok_carries(update, paths)
        except Exception as exc:
            if self.log is not None:
                self.log(
                    f"hold ok carry unread: {ticket.repo}#{ticket.ticket_id}: "
                    f"{type(exc).__name__}"
                )
            return None
        self._hold_carries[key] = carries
        return carries

    def recovery_view(self, ticket: TrackedTicket, head: str, author: str) -> HoldView | None:
        if not ticket.factory.hold_applies:
            return None
        hold, approvers = self._effective_hold_and_approvers(ticket)
        names = approvers if ticket.factory.configured_hold_applies else (hold.approver,)
        return HoldView(
            approver=hold.approver,
            author_allowed=author.casefold() in {name.casefold() for name in names} and self.may_approve(author),
            decision=self.decision(ticket, head),
        )

    def held(self, ticket: TrackedTicket, head: str) -> HoldDecision | None:
        if not ticket.factory.hold_applies:
            return None
        decision = self.decision(ticket, head)
        return decision if decision.blocks else None

    def in_play(self, ticket: TrackedTicket, head: str) -> bool:
        if not ticket.factory.hold_applies:
            return False
        decision = self.decision(ticket, head)
        return decision.unread is not None or bool(decision.reasons)

    def read_ok(
        self, ticket: TrackedTicket, comment: Comment
    ) -> OkReading | Literal["unread"]:
        if ticket.factory.gate_faults:
            return OK_UNREAD
        _hold, approvers = self._effective_hold_and_approvers(ticket)
        if not (
            comment.author.casefold() in {login.casefold() for login in approvers}
            and self.may_approve(comment.author)
        ):
            return "rejected-hold-ok-author"
        if ticket.current_head is None:
            return OK_UNREAD
        decision, coverage_unread, covered = self._read_hold(
            ticket, ticket.current_head, _ok_head(comment)
        )
        if decision.unread is not None or coverage_unread:
            return OK_UNREAD
        if not decision.reasons:
            return "ok-no-hold"
        return "hold-ok" if covered else "hold-ok-other-head"

    def note_ok(self, ticket: TrackedTicket, comment: Comment, outcome: OkReading) -> None:
        head = ticket.current_head
        if head is None:
            return
        actions = self.port._review_actions(ticket)
        if outcome == "hold-ok-other-head":
            body = other_head_body(comment, ok_head=_ok_head(comment), pr_head=head)
            actions.comment_once(ticket, body, ok_marker(comment.id))
            return
        state = self.port._review_context(ticket)[0]
        if outcome != "ok-no-hold" or state in OK_COVERED_STATES or state in TERMINAL_STATES:
            return
        latest = None
        if (found := self.port._latest_review_verdict(ticket)) is not None:
            verdict, fields = found
            number = _round_number(fields.get("round"))
            latest = LatestVerdict(
                _comment_link(verdict),
                fields.get("verdict", "?"),
                fields.get("round", "?")
                if number is None
                else f"{number}/{self.port._effective_cap(ticket)}",
            )
        stop = None
        if (held := self.port._held_stop(ticket)) is not None:
            stop = HeldStop(held[0], self.port._stop_disputed(ticket, held[1], held[0]))
        with self.connect() as connection:
            row = connection.execute(
                "SELECT stuck, stuck_reason FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        stuck = None
        if row is not None and row["stuck"]:
            stuck = row["stuck_reason"] or "unrecorded reason"
        body = no_hold_body(
            comment, pr_head=head, state=state, latest=latest, stop=stop, stuck=stuck
        )
        actions.comment_once(ticket, body, ok_marker(comment.id))
        with self.connect() as connection:
            self.port._flag_attention_once(
                connection,
                ticket.repo,
                ticket.ticket_id,
                OK_WITHOUT_APPROVE,
                f"ok {_comment_link(comment)} moved nothing; no APPROVE covers head {head}",
            )

    def may_approve(self, login: str) -> bool:
        """A Max-only approval (#122): a login in approver_logins, or, with
        none set and the GitHub App switch off, a trusted_logins key."""
        return self.approvals.may_approve_or_trusted(login, self.trusted_logins.get("github", ()))

    def approver_go(self, comment: Comment, fields: Mapping[str, str]) -> bool:
        """A listed approver's go may lift a cap even when the approver is not
        trusted for grok-bot; it starts nothing else (#122)."""
        identity = (fields.get("from"), fields.get("role"))
        return (
            identity in (("grok-bot", "orchestrator"), ("approver", "approver"))
            and self.approvals.may_approve(comment.author)
        )

    def may_approve_go(self, author: str) -> bool:
        """Whether an author already trusted for the comment may also use it
        as an approval. With no list for the author's tracker, trust is enough."""
        if author.startswith("linear:"):
            return self.approvals.linear_users is None or self.approvals.may_approve_linear(author)
        return not self.approvals.listed or self.approvals.may_approve(author)

    def may_lift_cap(self, author: str) -> bool:
        if author.startswith("linear:"):
            return self.approvals.may_approve_linear(author)
        return self.may_approve_go(author)

    def ship_head(
        self, ticket: TrackedTicket, head: str, claim: Callable[[sqlite3.Connection], None] | None = None
    ) -> None:
        """Ship exactly head in the repo's ship_mode, or raise. No fallback."""
        if not _is_full_sha(head):
            raise ShipError(f"ship head {head!r} is not a 40-character SHA")
        self.require_fresh_pins(ticket, claim)
        mode = ship_mode(ticket.factory.ship)
        if mode == "fast-forward":
            self.port._review_actions(ticket).fast_forward(
                ticket,
                branch=ticket.factory.base_branch,
                head=head,
            )
        elif mode == "squash":
            self.port._review_actions(ticket).merge(
                ticket,
                squash=True,
                match_head_commit=head,
            )
        else:
            raise ShipError(f"unknown ship mode {mode!r}")
        self.port._merged_repos.add(ticket.repo.lower())
