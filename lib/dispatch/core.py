"""DispatcherBase: Dispatcher.__init__ plus shared trust, state-label, stuck and hook helpers."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lib.dispatch.bookkeeping import LockLedger
from lib.dispatch.cycle_clock import cycle_alarms
from lib.dispatch.constants import (
    CORE_KINDS,
    FINISHED_STATES,
    ORCHESTRATOR,
    WORKER_KINDS,
    _NOT_FINISHED,
)
from lib.dispatch.helpers import (
    _REGISTERING_ACTIONS,
    _UNQUEUEABLE,
    _base_mismatch,
    _builder_pick,
    _comment_order,
    _detail_field,
    _detail_round,
    _detail_routing,
    _disabled_harnesses,
    _evidence_job_mismatch,
    _evidence_job_owns_handoff,
    _fallback_deprioritized,
    _family_errors,
    _is_planner_only_picks,
    _live_pick,
    _matching_head,
    _normalize_trusted_logins,
    _parse_writers,
    _plan_pick,
    _planner_harness,
    _route,
    _route_go,
    _route_picks,
    _review_pick,
    _router_picks,
    _routing_config,
    _routing_payload,
    _stored_writers,
    _writers,
    _zero_shares,
    action_pull_number,
    add_started_writers,
    plan_mode_of,
    plan_slot_for,
    step_lineage,
    trusted_bots,
    writer_conflicts,
    writers_note,
)
from lib.dispatch.eval_log import EvalLog
from lib.dispatch.followups import FollowupReadClient, FollowupWriteClient, Followups
from lib.dispatch.holds import HoldCoordinator
from lib.dispatch.inbox import InboxCoordinator
from lib.dispatch.linear_states import LinearStates
from lib.dispatch.ownership import TicketOwnership
from lib.dispatch.plan import PlanCoordinator
from lib.dispatch.qa import QaCoordinator, QaFeatureMapSource
from lib.dispatch.retry import RetryCoordinator
from lib.dispatch.review import ReviewCoordinator
from lib.dispatch.schema import StateSchema
from lib.dispatch.ship import ShipCoordinator
from lib.dispatch.transitions import write_workflow_state
from lib import exposure, job_detail, routing_settings
from lib.factory_md import family_findings
from lib.followups import OpenTicketRef
from lib.role_router import (
    Candidate,
    RoutingConfigError,
    RoutingError,
    build_role_for_ticket_type,
    family_for,
    routed_pool,
    slot_pool,
)
from lib.ticket_type import ticket_type_of
from lib.dispatch.types import (
    BaseCheck,
    BaseMismatch,
    Comment,
    DeviceChecks,
    DispatchOutcome,
    Feeder,
    ForeignTicketError,
    GrokDelivery,
    Hook,
    HoldCarry,
    MovedHeadProbe,
    PoolRunner,
    PrDiff,
    QaDiff,
    QaTargets,
    RebaseClassifier,
    Registration,
    RerunOutcome,
    RetargetDeltaProbe,
    RetryableStateError,
    ReviewActions,
    RouteError,
    RouterPicks,
    RoutingUnavailable,
    RunJob,
    ShipError,
    StackBoundsProbe,
    TicketRef,
    TrackedTicket,
    UpdateClassifier,
)
from lib.handoff import HandoffError, parse_comment
from lib.job_state import JobStateConfig
from lib.orch_yml import Approvals, Project
from lib.queue import QueueError, SQLiteJobQueue, job_venue
from lib.write_gate import WriteScopes, no_scope

if TYPE_CHECKING:
    from lib.role_context import KnowledgeSources


def _routing_unavailable(ticket: TrackedTicket, error: RoutingConfigError) -> RoutingUnavailable:
    return RoutingUnavailable(
        f"{ticket.repo}#{ticket.ticket_id} routing: {error}",
        ticket.comments[-1].id if ticket.comments else "",
    )


_ROUTED_STEPS = ("plan", "build", "fix")


def _awaits_review(row: sqlite3.Row) -> bool:
    return str(row["action"]) != "plan" and str(row["state"]) == "done"


class UnregisteredCause(StrEnum):
    RACE = "race"
    WRONG_ROUND = "wrong-round"
    WRONG_HEAD = "wrong-head"
    STALE = "stale"
    MISSING = "missing"


def _review_matches(job: sqlite3.Row, fields: Mapping[str, str]) -> tuple[bool, bool, bool]:
    """Whether the job's head, round and evidence kind each fit the verdict."""
    return (
        _matching_head(fields.get("head") or "", job["head"]) is not None,
        _detail_round(job["detail"]) in (None, fields.get("round")),
        (_detail_field(job["detail"], "source") == "qa-evidence")
        == (fields.get("check") == "qa-evidence"),
    )


def classify_unregistered(
    sender_review_jobs: Sequence[sqlite3.Row], fields: Mapping[str, str]
) -> UnregisteredCause:
    if not sender_review_jobs:
        return UnregisteredCause.MISSING
    if any(
        all(_review_matches(row, fields))
        and (
            row["state"] in ("queued", "running")
            or (row["state"] == "failed" and not row["failure_handled"])
        )
        for row in sender_review_jobs
    ):
        return UnregisteredCause.RACE
    matches = {_review_matches(row, fields)[:2] for row in sender_review_jobs}
    if (True, True) in matches:
        return UnregisteredCause.STALE
    if (True, False) in matches:
        return UnregisteredCause.WRONG_ROUND
    if (False, True) in matches:
        return UnregisteredCause.WRONG_HEAD
    return UnregisteredCause.STALE


class DispatcherBase:
    def __init__(
        self,
        state_path: Path,
        queue: SQLiteJobQueue,
        *,
        trusted_logins: Mapping[str, object],
        review_actions: ReviewActions | Mapping[str, ReviewActions],
        grok_delivery: GrokDelivery,
        projects: Sequence[Project] = (),
        hooks: Sequence[Hook] = (),
        devices: DeviceChecks | None = None,
        job_states: JobStateConfig | None = None,
        log: Callable[[str], None] | None = None,
        feeder: Feeder | None = None,
        update_classifier: UpdateClassifier | None = None,
        rebase_classifier: RebaseClassifier | None = None,
        approvals: Approvals | None = None,
        refused_harnesses: Collection[str] = (),
        ci_logs: Callable[[str, str], Mapping[str, str]] | None = None,
        ci_rerun: Callable[[str, Sequence[str]], RerunOutcome] | None = None,
        ci_full_rerun: Callable[[str, Sequence[str]], RerunOutcome] | None = None,
        ci_base_checks: Callable[[str, str], Mapping[str, BaseCheck]] | None = None,
        ci_proof_workflow: Callable[[str, str], tuple[int, str]] | None = None,
        ci_dispatch: Callable[[str, int, str, str], DispatchOutcome] | None = None,
        ci_runs: Callable[[str, str], Sequence[RunJob]] | None = None,
        ci_job_log: Callable[[str, str], str] | None = None,
        ci_pool: Callable[[str], Sequence[PoolRunner]] | None = None,
        hold_carry: HoldCarry | None = None,
        qa_diff: QaDiff | None = None,
        qa_targets: QaTargets | None = None,
        qa_feature_map: QaFeatureMapSource | None = None,
        moved_head: MovedHeadProbe | None = None,
        stack_bounds: StackBoundsProbe | None = None,
        retarget_delta: RetargetDeltaProbe | None = None,
        followup_reader: FollowupReadClient | None = None,
        followup_writer: FollowupWriteClient | None = None,
        followup_open_tickets: Callable[[], Sequence[OpenTicketRef]] | None = None,
        wait_briefs: bool = False,
        security_scans: bool = False,
        change_classifications: bool = False,
        pr_diff: PrDiff | None = None,
        policy_roots: Mapping[str, Path] | None = None,
        knowledge: Callable[[TrackedTicket], KnowledgeSources | None] | None = None,
        factory_owner: str | None = None,
        write_scope: WriteScopes = no_scope,
    ):
        if state_path.resolve() != queue.path.resolve():
            raise QueueError("dispatcher state and queue must use one database")
        if not trusted_logins:
            raise ValueError("trusted_logins must not be empty")
        if review_actions is None or (
            isinstance(review_actions, Mapping) and not review_actions
        ):
            raise ValueError("review_actions must be configured")
        if grok_delivery is None:
            raise ValueError("grok_delivery must be configured")
        self.state_path = state_path
        self.queue = queue
        self.trusted_logins = _normalize_trusted_logins(trusted_logins)
        self.review_actions = review_actions
        self.grok_delivery = grok_delivery
        self.write_scope = write_scope
        self.wake_routes = {project.repo.lower(): project for project in projects}
        self.hooks = tuple(hooks)
        self.devices = devices
        self.job_states = job_states if job_states is not None else JobStateConfig()
        self.log = log
        self.feeder = feeder
        self.lock_ledger = LockLedger()
        self.ci_silence_pending: dict[tuple[str, str], tuple[str, float]] = {}
        self._silent_ci_waits: dict[tuple[str, str], tuple[str, Comment]] = {}
        self.attention_outbox: dict[tuple[str, str, str], tuple[str, float] | None] = {}
        self.cycle_alarms = cycle_alarms()
        # #130: decides whether an update-from-main kept the approval. None,
        # or any error, sends the update back to review (fail closed).
        self.update_classifier = update_classifier
        self.rebase_classifier = rebase_classifier
        self.hold_carry = hold_carry
        self.moved_head = moved_head
        self.stack_bounds = stack_bounds
        self.retarget_delta = retarget_delta
        self.followup_reader = followup_reader
        self.followup_writer = followup_writer
        self.followup_open_tickets = followup_open_tickets
        self.wait_briefs = wait_briefs
        self.security_scans = security_scans
        self.change_classifications = change_classifications
        self.pr_diff = pr_diff
        self._pr_diffs: dict[tuple[str, str], str] = {}
        self._pr_diff_retry_at: dict[tuple[str, str], float] = {}
        self.policy_roots = {repo.lower(): path for repo, path in (policy_roots or {}).items()}
        self.knowledge = knowledge
        self.approvals = approvals if approvals is not None else Approvals()
        self.refused_harnesses = frozenset(refused_harnesses)
        self.ci_logs = ci_logs
        self._ci_log_reads: dict[tuple[str, str, tuple[str | None, ...]], Mapping[str, str]] = {}
        self._ci_log_failures: set[tuple[str, str, tuple[str | None, ...]]] = set()
        self._ci_job_log_reads: dict[tuple[str, str], str] = {}
        self._ci_job_log_failures: set[tuple[str, str]] = set()
        self._ci_step_reads: dict[tuple[str, str, tuple[str, ...]], dict[str, int | None]] = {}
        self._ci_step_failures: set[tuple[str, str, tuple[str, ...]]] = set()
        self.ci_rerun = ci_rerun
        self.ci_full_rerun = ci_full_rerun
        self.ci_base_checks = ci_base_checks
        self.ci_proof_workflow = ci_proof_workflow
        self.ci_dispatch = ci_dispatch
        self._base_checks: dict[tuple[str, str], Mapping[str, BaseCheck] | None] = {}
        self._base_checks_errors: dict[tuple[str, str], str] = {}
        self.ci_runs = ci_runs
        self.ci_job_log = ci_job_log
        self.ci_pool = ci_pool
        # #91: the tickets this poll read, so T6 can see a verdict a failed
        # review job already posted. Cleared at the start of each poll.
        self._polled: dict[tuple[str, str], TrackedTicket] = {}
        self._fresh_reads: dict[tuple[str, str], TrackedTicket] = {}
        self._read_started: float | None = None
        # #109: tickets whose read the source reported failed, by error.
        self._source_errors: dict[tuple[str, str], str] = {}
        # #105: the source's uncached read, for a ready naming a newer head.
        self._fresh_reader: Callable[[TicketRef], TrackedTicket | None] | None = None
        self._stop_reader: Callable[[TrackedTicket], TrackedTicket] | None = None
        # Repos (lowercased) that merged a PR this poll: one merge each (#130).
        self._merged_repos: set[str] = set()
        self._external_base_waits: dict[tuple[str, str], tuple[str, str]] = {}
        self._queue_waits: dict[tuple[str, str], str] = {}
        # PR heads whose merge base was no longer the base branch's tip.
        self._stale_heads: dict[tuple[str, str], str] = {}
        self._eligible_at: dict[str, tuple[str, float]] = {}
        self._logged_queue_waits: dict[tuple[str, str], tuple[str | None, set[str]]] = {}
        # #219: repos (lowercased) with a ticket that entered merged this
        # poll, for the self-deploy kick after the cycle.
        self.merged_this_poll: set[str] = set()
        self._routing_deferred = False
        # #130: while the per-ticket pass runs, an approval later in it may
        # not be recorded yet, so an after: ok's ship waits for the pass end.
        self._ticket_pass = False
        self._deferred_ships: dict[tuple[str, str], TrackedTicket] = {}
        self.review = ReviewCoordinator(queue=queue, connect=self._connect, port=self)
        self.qa = QaCoordinator(
            queue=queue, connect=self._connect, qa_diff=qa_diff, qa_targets=qa_targets, port=self,
            qa_feature_map=qa_feature_map,
        )
        self.holds = HoldCoordinator(
            queue=queue,
            connect=self._connect,
            approvals=self.approvals,
            trusted_logins=self.trusted_logins,
            hold_carry=hold_carry,
            moved_head=moved_head,
            log=log,
            port=self,
        )
        self.inbox = InboxCoordinator(queue=queue, connect=self._connect, port=self)
        self.eval_log = EvalLog(state_path=state_path, connect=self._connect, port=self)
        self.followups = Followups(queue=queue, connect=self._connect, port=self)
        self.ownership = TicketOwnership(
            queue=queue, connect=self._connect, log=log, slug=factory_owner, port=self
        )
        self.linear_states = LinearStates(queue=queue, connect=self._connect, log=log, port=self)
        self.ship = ShipCoordinator(queue=queue, connect=self._connect, port=self)
        self.plan = PlanCoordinator(queue=queue, connect=self._connect, log=log, port=self)
        self.retry = RetryCoordinator(
            queue=queue, connect=self._connect, devices=devices, port=self
        )
        self.schema = StateSchema(state_path=state_path, connect=self._connect)
        self.schema.initialize()
        for hook in self.hooks:
            hook.initialize(self)

    def _connect(self) -> sqlite3.Connection:
        return self.queue.connect()

    def gate_count(self, ticket: TrackedTicket) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT gate_count FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return int(row["gate_count"]) if row is not None else 0

    def is_stuck(self, ticket: TrackedTicket) -> bool:
        return self._is_stuck(ticket)

    def _run_hooks(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str] | None,
    ) -> tuple[bool, str] | None:
        if fields is not None and fields["kind"] in CORE_KINDS:
            return None
        for hook in self.hooks:
            result = hook.handle(self, ticket, comment, fields)
            if result is not None:
                return result
        return None

    def _trusted_reviewer(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> bool:
        return (
            self._trusted(
                ticket,
                comment,
                fields,
                f"{ticket.factory.reviewer_harness}-bot",
                role="reviewer",
            )
            or self._rerouted_reviewer(ticket, comment, fields) is Registration.REGISTERED
        )

    def _rerouted_reviewer(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> Registration | None:
        sender = fields.get("from") or ""
        harness = sender.removesuffix("-bot")
        if (
            harness == sender
            or harness in self.refused_harnesses
            or not self._trusted(ticket, comment, fields, sender, role="reviewer")
        ):
            return None
        registration, job = self._registering_job(ticket, comment, "verdict", recipient=harness)
        if job is None:
            return None
        routing = _detail_routing(job["detail"])
        model = routing[2].reviewer.model if routing is not None and routing[2] else None
        writers = [Candidate(ticket.factory.builder_harness, ticket.factory.builder_model)]
        if ticket.factory_md is None and (row := self._stored_route(ticket)) is not None:
            writers = [self._stored_builder(ticket, row, require_proven=True), *_stored_writers(row)]
        writers += self._started_writers(ticket, before=job["finished_at"])
        return None if writer_conflicts(writers, harness, model) else registration

    def _started_writers(
        self,
        ticket: TrackedTicket,
        *,
        before: float | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[Candidate, ...]:
        """Every harness whose job started writing the ticket, read live from its jobs."""
        if connection is None:
            with self._connect() as owned:
                return self._started_writers(ticket, before=before, connection=owned)
        routing: dict[str, Any] = {}
        add_started_writers(connection, ticket.repo, ticket.ticket_id, routing, before=before)
        base = ticket.factory_md or ticket.factory
        return tuple(
            replace(writer, model=base.builder_model)
            if writer.model is None and writer.harness == base.builder_harness
            else writer
            for writer in _parse_writers(routing.get("writers"))
        )

    def _wrote_reviewed_head(self, ticket: TrackedTicket, comment: Comment) -> bool:
        """Whether the reviewer behind a verdict started writing the ticket before its review ended."""
        job = self._registering_job(ticket, comment, "verdict")[1]
        if job is None:
            return False
        harness = str(job["recipient"])
        routing = _detail_routing(job["detail"])
        model = routing[2].reviewer.model if routing is not None and routing[2] else None
        if model is None and harness == ticket.factory.reviewer_harness:
            model = ticket.factory.reviewer_model
        writers = self._started_writers(ticket, before=job["finished_at"])
        return bool(writer_conflicts(writers, harness, model))

    def _is_evidence_job_handoff(self, ticket: TrackedTicket, comment_id: str) -> bool:
        with self._connect() as connection:
            return _evidence_job_owns_handoff(
                connection, ticket.repo, ticket.ticket_id, comment_id
            )

    def _counted_verdict(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> bool:
        if not self._trusted_reviewer(ticket, comment, fields):
            return False
        if fields.get("check") == "qa-evidence":
            registration, job = self._registering_job(ticket, comment, "verdict")
            return registration is not Registration.UNREGISTERED and not _evidence_job_mismatch(
                job, fields
            )
        return (
            self._registration(ticket, comment, "verdict") is not Registration.UNREGISTERED
            and not self._is_evidence_job_handoff(ticket, comment.id)
        )

    def _registration(
        self, ticket: TrackedTicket, comment: Comment, kind: str
    ) -> Registration:
        return self._registering_job(ticket, comment, kind)[0]

    def _registering_rows(
        self, ticket: TrackedTicket, kind: str, recipient: str | None = None
    ) -> list[sqlite3.Row]:
        actions = _REGISTERING_ACTIONS[kind]
        marks = ", ".join("?" for _ in actions)
        with self._connect() as connection:
            return [
                row
                for row in connection.execute(
                    f"""
                    SELECT id, state, failure_handled, handoff_comment_id, recipient, head, detail,
                           finished_at
                    FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND action IN ({marks})
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, *actions),
                ).fetchall()
                if recipient is None or row["recipient"] == recipient
            ]

    def _diagnose_unregistered(
        self, ticket: TrackedTicket, fields: Mapping[str, str]
    ) -> UnregisteredCause:
        harness = (fields.get("from") or "").removesuffix("-bot")
        return classify_unregistered(self._registering_rows(ticket, "verdict", harness), fields)

    def _latest_review_handoff(self, ticket: TrackedTicket) -> str | None:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT handoff_comment_id, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review' AND state != 'cancelled'
                ORDER BY created_at DESC, rowid DESC
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        for row in rows:
            if _detail_field(row["detail"], "source") != "qa-evidence":
                return row["handoff_comment_id"]
        return None

    def _registering_job(
        self, ticket: TrackedTicket, comment: Comment, kind: str, recipient: str | None = None
    ) -> tuple[Registration, sqlite3.Row | None]:
        rows = self._registering_rows(ticket, kind, recipient)
        for row in rows:
            if row["handoff_comment_id"] == comment.id:
                return Registration.REGISTERED, row
        for row in rows:
            if row["state"] == "running" and self._can_register(row, comment, kind):
                return Registration.PENDING, row
        failed = {
            row["id"]: row
            for row in rows
            if row["state"] == "failed" and not row["failure_handled"]
        }
        for job in self.queue.unhandled_failures():
            if job.id not in failed:
                continue
            candidate = self._handoff_candidate(job)
            if candidate is not None and candidate.comment.id == comment.id:
                registration = (
                    Registration.REGISTERED if candidate.unread else Registration.PENDING
                )
                return registration, failed[job.id]
        return Registration.UNREGISTERED, None

    @staticmethod
    def _can_register(job: sqlite3.Row, comment: Comment, kind: str) -> bool:
        try:
            fields = parse_comment(comment.body).as_dict()
        except HandoffError:
            return False
        if fields.get("from") != f"{job['recipient']}-bot":
            return False
        return kind != "verdict" or all(_review_matches(job, fields))

    def _trusted_session(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> bool:
        del ticket
        sender = fields.get("from")
        return (
            sender is not None
            and sender in self._trusted_bots(comment)
            and self._app_may_post(comment, fields)
        )

    def _latest_step(
        self,
        ticket: TrackedTicket,
        *,
        include_advisory_evidence: bool = False,
    ) -> tuple[str, str, str | None, int, bool] | None:
        skip_advisory = (
            not include_advisory_evidence
            and ticket.factory.qa is not None
            and ticket.factory.qa.gate == "report"
        )
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, action, recipient, head, generation, detail
                FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ?
                  AND action IN (
                      'plan', 'build', 'review', 'fix', 'update-from-main', 'clarify'
                  )
                  AND attempt = 1
                ORDER BY created_at DESC, rowid DESC
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
            for row in rows:
                detail = job_detail.load_row(connection, row["id"], row["detail"])
                evidence_check = _detail_field(detail, "source") == "qa-evidence"
                if skip_advisory and evidence_check:
                    continue
                return (
                    str(row["action"]),
                    str(row["recipient"]),
                    str(row["head"]) if row["head"] is not None else None,
                    int(row["generation"]),
                    evidence_check,
                )
        return None

    def _open_pull_confirmed(self, ticket: TrackedTicket, head: str) -> bool:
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
        number = action_pull_number(ticket)
        return (
            fresh is not None
            and not fresh.closed
            and not fresh.merged
            and number is not None
            and action_pull_number(fresh) == number
            and _matching_head(head, fresh.current_head) is not None
        )

    def _fresh_ticket(self, ticket: TrackedTicket) -> TrackedTicket | None:
        """The ticket read again, uncached, or None when the source cannot."""
        if self._fresh_reader is None:
            return None
        tracker = self._tracker(ticket.repo, ticket.ticket_id)
        if tracker is None:
            return None
        fresh = self._observed(
            self._fresh_reader(TicketRef(ticket.repo, ticket.ticket_id, tracker))
        )
        return None if fresh is None else self._routed(fresh)

    def _observed(self, fresh: TrackedTicket | None) -> TrackedTicket | None:
        if fresh is None:
            return None
        held = False
        if _base_mismatch(fresh) is not None:
            fresh, held = self._advance_stack(fresh)
        self._fresh_reads[(fresh.repo.lower(), fresh.ticket_id)] = fresh
        if held:
            raise BaseMismatch(f"PR #{fresh.pr_number} waits for its stack retarget", fresh)
        if fresh.merged:
            return fresh
        if fresh.closed:
            if self._closed_unfinished(fresh):
                self._abandon_closed(fresh)
            return fresh
        mismatch = self._sync_base_mismatch(fresh)
        if mismatch is not None:
            self._polled[(fresh.repo.lower(), fresh.ticket_id)] = fresh
            raise BaseMismatch(mismatch, fresh)
        return fresh

    def _sync_base_mismatch(self, ticket: TrackedTicket) -> str | None:
        mismatch = _base_mismatch(ticket)
        if mismatch is not None:
            with self._connect() as connection:
                self._flag_attention_once(
                    connection, ticket.repo, ticket.ticket_id, "base-mismatch", mismatch
                )
        elif ticket.pr_base is not None:
            self.clear_attention(ticket.repo, ticket.ticket_id, "base-mismatch")
        return mismatch

    def _tracker(self, repo: str, ticket_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT tracker FROM tracked_tickets
                WHERE repo = ? AND ticket_id = ?
                """,
                (repo.lower(), ticket_id),
            ).fetchone()
        return str(row["tracker"]) if row is not None else None

    def _write_state_label(self, ticket: TrackedTicket, state: str) -> None:
        try:
            self._review_actions(ticket).set_state(ticket, state)
        except ForeignTicketError:
            raise
        except Exception as exc:
            raise RetryableStateError(state) from exc

    def _set_workflow_state(
        self,
        ticket: TrackedTicket,
        state: str,
    ) -> None:
        if self._review_context(ticket)[0] in FINISHED_STATES:
            return
        self._write_state_label(ticket, state)
        with self._connect() as connection:
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                state,
                source="set-state",
                at=self.queue.now(),
                guard=_NOT_FINISHED,
                insert={"gate_count": 0, "stuck": 0},
            )

    def _named_go_roles(self, ticket: TrackedTicket) -> tuple[bool, bool]:
        """Return ``(named_builder, named_reviewer)`` from the latest trusted
        planning/building ``go`` comment (#1833: each pinned role stays ahead of
        saved settings without bypassing disabled harnesses on the unpinned role).
        A named reviewer that started writing the ticket is not pinned."""
        for comment in sorted(ticket.comments, key=_comment_order, reverse=True):
            if comment.edited_at is not None:
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if (
                fields["kind"] != "go"
                or fields.get("state") not in ("planning", "building")
                or not (
                    self._trusted(ticket, comment, fields, ORCHESTRATOR, role="orchestrator")
                    or self.holds.approver_go(comment, fields)
                )
            ):
                continue
            reviewer = fields.get("reviewer")
            return (
                "builder" in fields,
                reviewer is not None
                and reviewer not in {writer.harness for writer in self._started_writers(ticket)},
            )
        return (False, False)

    def _is_named_go_route(self, ticket: TrackedTicket) -> bool:
        """True when the latest trusted planning/building `go` comment explicitly
        pinned `builder=` or `reviewer=` (#1833: named go stays ahead of saved settings)."""
        return any(self._named_go_roles(ticket))

    def _routed(self, ticket: TrackedTicket) -> TrackedTicket:
        try:
            return self._restored_route(ticket)
        except RoutingConfigError as error:
            raise _routing_unavailable(ticket, error) from error

    def _restored_route(self, ticket: TrackedTicket) -> TrackedTicket:
        if ticket.factory_md is not None:
            return ticket
        row = self._stored_route(ticket)
        routing = _detail_routing(None if row is None else row["detail"])
        named_builder, named_reviewer = self._named_go_roles(ticket)
        if routing is None:
            if row is None:
                return self._fresh_route(ticket, None)
            actual_built_by = self._stored_builder(ticket, row)
            actual_executed, _, _ = self._builder_job_provenance(
                ticket, row, actual_built_by.harness
            )
            if not actual_executed and str(row["state"]) == "queued" and not named_builder:
                ticket = self._with_live_routing(ticket)
                live = None if ticket.routing_snapshot is None else ticket.routing_snapshot[1]
                share_override = live is not None and live.has_share_override
                build_off = _disabled_harnesses(live, "build")
                old_builder = actual_built_by.harness
                unavailable = old_builder in self.refused_harnesses or old_builder in build_off
                guarded = False
                if not unavailable and share_override:
                    guards = self._guards(ticket)
                    if guards is not None:
                        facts = guards(old_builder)
                        guarded = facts.refused or facts.signed_out or facts.usage_held
                if unavailable or guarded:
                    return self._fresh_route(ticket, None)
            started = self._started_writers(ticket) if _awaits_review(row) else ()
            return self._fresh_route(ticket, actual_built_by, writers=started)
        builder, reviewer, picks = routing
        if (
            (ticket.factory_md or ticket.factory).routing is None
            and picks is not None
            and _is_planner_only_picks(picks)
        ):
            picks = None
        base = ticket.factory_md or ticket.factory
        actual_built_by = self._stored_builder(ticket, row, builder, picks)
        actual_executed, _, _ = self._builder_job_provenance(
            ticket, row, actual_built_by.harness
        )
        built_outside_queue = str(row["action"]) == "review" and not actual_executed
        stored_writers = () if picks is None else picks.writers
        started = self._started_writers(ticket)
        # A stored writer that ran no job means the outside builder was already replaced:
        # its replacement writes only by running a job.
        replaced = {writer.harness for writer in stored_writers} - {writer.harness for writer in started}
        wrote_code = actual_executed or (built_outside_queue and not replaced)
        built_by = actual_built_by
        if not (named_builder and named_reviewer):
            ticket = self._with_live_routing(ticket)
        central = _routing_config(ticket)
        live = None if (named_builder and named_reviewer) or ticket.routing_snapshot is None else ticket.routing_snapshot[1]
        mix_active = live is not None and live.version is not None
        share_override = live is not None and live.has_share_override
        build_off = frozenset() if named_builder else _disabled_harnesses(live, "build")
        review_off = frozenset() if named_reviewer else _disabled_harnesses(live, "review")
        guards = self._guards(ticket) if share_override else None

        builder_unavailable = (
            builder in self.refused_harnesses or (not named_builder and builder in build_off)
        )
        builder_guarded = False
        if not named_builder and not builder_unavailable and guards is not None:
            facts = guards(builder)
            builder_guarded = facts.refused or facts.signed_out or facts.usage_held

        brief = ticket.brief_comment
        build_role = build_role_for_ticket_type(None if brief is None else ticket_type_of(brief.body))
        if (builder_unavailable or builder_guarded) and central is not None and not named_builder:
            build_pool, build_source = slot_pool(build_role, routing=central, factory=base)
            if build_source == "routing.yml":
                zero_build = _zero_shares(live, "build")
                deprioritized_build = _fallback_deprioritized(
                    "build",
                    build_pool,
                    guards,
                    central.shares,
                    skip_already=self.refused_harnesses | build_off | set(_UNQUEUEABLE),
                )
                has_healthy_alt = any(
                    c.harness != builder
                    and c.harness not in (self.refused_harnesses | build_off | set(_UNQUEUEABLE) | deprioritized_build)
                    for c in build_pool
                )
                if builder_unavailable or has_healthy_alt:
                    reviewer_ok = reviewer not in self.refused_harnesses and reviewer not in review_off
                    reviewer_model = (
                        picks.reviewer.model
                        if picks is not None
                        else (base.reviewer_model if reviewer == base.reviewer_harness else None)
                    )
                    reviewer_family = family_for(reviewer, reviewer_model)[0] if reviewer_ok else None
                    same_family_builders = (
                        {
                            c.harness
                            for c in build_pool
                            if family_for(c.harness, c.model)[0] == reviewer_family
                        }
                        if reviewer_family is not None
                        else set()
                    )
                    fresh_builder = None
                    if same_family_builders:
                        fresh_builder = _builder_pick(
                            ticket,
                            self.refused_harnesses,
                            routing=central,
                            off=build_off,
                            unavailable=same_family_builders | {builder},
                            zero_share=zero_build,
                            deprioritized=deprioritized_build,
                            mix_active=mix_active,
                        )
                        if fresh_builder is not None and fresh_builder.harness in deprioritized_build and has_healthy_alt:
                            # Prefer a healthy builder even if it requires re-picking the reviewer.
                            fresh_builder = None
                    if fresh_builder is None:
                        fresh_builder = _builder_pick(
                            ticket,
                            self.refused_harnesses,
                            routing=central,
                            off=build_off,
                            unavailable={builder},
                            zero_share=zero_build,
                            deprioritized=deprioritized_build,
                            mix_active=mix_active,
                        )
                    if fresh_builder is not None:
                        builder = fresh_builder.harness
                        built_by = fresh_builder
                        existing_reviewer = (
                            picks.reviewer
                            if picks is not None
                            else Candidate(
                                reviewer,
                                base.reviewer_model if reviewer == base.reviewer_harness else None,
                            )
                        )
                        plan_slot = plan_slot_for(plan_mode_of(None if brief is None else brief.body))
                        planner = _plan_pick(
                            central,
                            base,
                            self.refused_harnesses,
                            on=fresh_builder.harness,
                            slot=plan_slot,
                            require_slot=plan_slot == "plan:light",
                        )
                        if planner is None and plan_slot == "plan:light":
                            planner = _plan_pick(
                                central,
                                base,
                                self.refused_harnesses,
                                on=fresh_builder.harness,
                                slot="plan",
                            )
                        picks = (
                            RouterPicks(fresh_builder, existing_reviewer, planner)
                            if picks is None
                            else replace(picks, builder=fresh_builder, planner=planner)
                        )

        if picks is not None and central is not None and (base.routing is not None or mix_active):
            if not named_builder and not built_outside_queue and built_by is actual_built_by:
                built_by = _live_pick(built_by, *routed_pool(build_role, routing=central, factory=base))
            if not named_reviewer:
                reviewer_pick = _live_pick(picks.reviewer, *routed_pool("review", routing=central, factory=base))
                picks = replace(picks, reviewer=reviewer_pick)

        reviewer_model = (
            picks.reviewer.model
            if picks is not None
            else (base.reviewer_model if reviewer == base.reviewer_harness else None)
        )
        writers = blocking = _writers(((actual_built_by,) if wrote_code else ()) + stored_writers)
        writers = _writers((*writers, *started))
        if _awaits_review(row):
            # Before then a missing reviewer stops nothing: queueing the review checks again.
            blocking = writers
        if (
            picks is not None
            and wrote_code
            and family_for(built_by.harness, built_by.model)[0]
            != family_for(actual_built_by.harness, actual_built_by.model)[0]
        ):
            picks = replace(picks, writers=writers)
        writer_families = frozenset(
            family for family in (family_for(w.harness, w.model)[0] for w in writers) if family is not None
        )
        same_family_with_actual = bool(writer_conflicts(writers, reviewer, reviewer_model))
        same_family_with_prospective = any(
            finding.severity == "error"
            for finding in family_findings(
                built_by.harness,
                built_by.model,
                reviewer_harness=reviewer,
                reviewer_model=reviewer_model,
            )
        )
        same_family_now = same_family_with_actual or same_family_with_prospective
        reviewer_off_now = not named_reviewer and reviewer in review_off
        reviewer_unavailable = (
            reviewer in self.refused_harnesses or reviewer_off_now or same_family_now
        )
        reviewer_guarded = False
        if not named_reviewer and not reviewer_unavailable and guards is not None:
            rfacts = guards(reviewer)
            reviewer_guarded = rfacts.refused or rfacts.signed_out or rfacts.usage_held

        if reviewer_unavailable or reviewer_guarded:
            zero_review = _zero_shares(live, "review")
            deprioritized_review: frozenset[str] = frozenset()
            can_repick = reviewer_unavailable
            if central is not None:
                review_pool, review_source = slot_pool("review", routing=central, factory=base)
                if share_override and review_source == "routing.yml":
                    builder_family = family_for(built_by.harness, built_by.model)[0]
                    deprioritized_review = _fallback_deprioritized(
                        "review",
                        review_pool,
                        guards,
                        central.shares,
                        skip_already=self.refused_harnesses | review_off | set(_UNQUEUEABLE),
                        excluded_family=builder_family,
                        excluded_families=writer_families,
                    )
                    if not can_repick:
                        can_repick = any(
                            c.harness != reviewer
                            and c.harness not in (
                                self.refused_harnesses
                                | review_off
                                | set(_UNQUEUEABLE)
                                | deprioritized_review
                            )
                            and family_for(c.harness, c.model)[0] not in writer_families | {builder_family}
                            for c in review_pool
                        )
            if can_repick:
                fresh = _review_pick(
                    ticket,
                    self.refused_harnesses,
                    built_by,
                    drawn=picks.sample.review if picks is not None and picks.sample is not None else None,
                    routing=central,
                    off=review_off if not named_reviewer else frozenset(),
                    excluded_families=writer_families,
                    zero_share=zero_review,
                    deprioritized=deprioritized_review,
                    mix_active=mix_active,
                    share_override=share_override,
                )
                if fresh is not None:
                    reviewer = fresh.harness
                    picks = (
                        RouterPicks(built_by, fresh, None, writers=writers)
                        if picks is None
                        else replace(picks, reviewer=fresh)
                    )
                elif reviewer_off_now and not writer_conflicts(blocking, reviewer, reviewer_model):
                    raise RouteError(
                        f"{ticket.repo}#{ticket.ticket_id} routing: no eligible cross-family "
                        f"reviewer for {actual_built_by.harness}{writers_note(writers)}",
                        str(row["source_comment_id"]),
                    )
        if picks is None:
            routed = _route(ticket, builder, reviewer)
            routed = replace(
                routed, factory=replace(routed.factory, builder_model=built_by.model)
            )
        else:
            routed = _route_picks(ticket, replace(picks, builder=built_by))
        errors = _family_errors(routed.factory)
        errors.extend(
            writer_conflicts(blocking, routed.factory.reviewer_harness, routed.factory.reviewer_model)
        )
        if errors:
            raise RouteError(
                f"{ticket.repo}#{ticket.ticket_id} routing "
                f"{builder} / {reviewer}: {'; '.join(dict.fromkeys(errors))}{writers_note(writers)}",
                str(row["source_comment_id"]),
            )
        return routed

    def _retarget_off_queued_jobs(self, ticket: TrackedTicket) -> None:
        """Retarget unclaimed queued jobs whose recipient is now refused, turned off
        in live routing settings, or usage-held/signed-out while an active harness was picked,
        and queued reviews whose recipient started writing the ticket."""
        with self._connect() as connection:
            candidates = connection.execute(
                """
                SELECT id, action, recipient, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
                  AND action IN ('plan', 'build', 'fix', 'update-from-main', 'review')
                ORDER BY created_at, id
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
        mismatched = [
            row
            for row in candidates
            if job_venue(row["detail"]) != "cloud"
            and str(row["recipient"])
            != (
                ticket.factory.reviewer_harness
                if str(row["action"]) == "review"
                else (_planner_harness(ticket) if str(row["action"]) == "plan" else ticket.factory.builder_harness)
            )
        ]
        if not mismatched:
            return
        named_builder, named_reviewer = self._named_go_roles(ticket)
        if not (named_builder and named_reviewer):
            ticket = self._with_live_routing(ticket)
        live = None if (named_builder and named_reviewer) or ticket.routing_snapshot is None else ticket.routing_snapshot[1]
        share_override = live is not None and live.has_share_override
        live_build_off = frozenset() if named_builder else _disabled_harnesses(live, "build")
        live_review_off = frozenset() if named_reviewer else _disabled_harnesses(live, "review")
        build_off = self.refused_harnesses | live_build_off
        review_off = self.refused_harnesses | live_review_off
        writers = (
            self._started_writers(ticket) if any(str(row["action"]) == "review" for row in mismatched) else ()
        )
        if not share_override and not self.refused_harnesses and not writers:
            return
        guards = self._guards(ticket) if share_override else None
        guard_cache: dict[str, str | None] = {}

        def _guard_reason(harness: str) -> str | None:
            if harness not in guard_cache:
                facts = None if guards is None else guards(harness)
                if facts is not None and (facts.signed_out or facts.usage_held):
                    guard_cache[harness] = "quota-or-account-limit"
                elif facts is not None and facts.refused:
                    guard_cache[harness] = "routing-exclusion"
                else:
                    guard_cache[harness] = None
            return guard_cache[harness]

        now = self.queue.now()
        placement = self._placement_config()
        updates: list[tuple[str, str, str, str, str]] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT id, action, recipient, detail FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
                  AND action IN ('plan', 'build', 'fix', 'update-from-main', 'review')
                ORDER BY created_at, id
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchall()
            for row in rows:
                if job_venue(row["detail"]) == "cloud":
                    continue
                action = str(row["action"])
                old = str(row["recipient"])
                target = (
                    ticket.factory.reviewer_harness
                    if action == "review"
                    else (_planner_harness(ticket) if action == "plan" else ticket.factory.builder_harness)
                )
                if old == target:
                    continue
                off = review_off if action == "review" else build_off
                live_off = live_review_off if action == "review" else live_build_off
                reason = "routing-exclusion" if old in off else _guard_reason(old)
                routing = _detail_routing(row["detail"])
                if action == "review" and writer_conflicts(
                    writers, old, routing[2].reviewer.model if routing is not None and routing[2] else None
                ):
                    reason = "writer-independence"
                if reason is None:
                    continue
                detail = json.loads(row["detail"]) if row["detail"] else {}
                if isinstance(detail, dict):
                    if (
                        reason != "writer-independence"
                        and "failover_of" in detail
                        and old not in live_off
                        and not self._harness_placeability(connection, placement, now)(old)
                    ):
                        continue
                    if ticket.factory_md is not None:
                        detail["routing"] = _routing_payload(ticket)
                    if isinstance(detail.get("routing"), dict):
                        add_started_writers(connection, ticket.repo, ticket.ticket_id, detail["routing"])
                    if action == "review":
                        detail["reviewer_harness"] = target
                    new_detail = json.dumps(detail, separators=(",", ":"), sort_keys=True)
                else:
                    new_detail = row["detail"]
                cursor = connection.execute(
                    """
                    UPDATE jobs
                    SET recipient = ?, detail = ?, last_activity_at = ?
                    WHERE id = ? AND state = 'queued'
                    """,
                    (target, new_detail, now, str(row["id"])),
                )
                if cursor.rowcount:
                    self._restamp_capabilities(connection, str(row["id"]), ticket)
                    connection.execute(
                        """
                        INSERT INTO job_events (
                            job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(row["id"]),
                            ticket.repo.lower(),
                            ticket.ticket_id,
                            action,
                            target,
                            "rerouted",
                            f"retargeted queued {action} from {old} to {target} reason={reason}",
                            now,
                        ),
                    )
                    updates.append((str(row["id"]), action, old, target, reason))
            connection.commit()
        if self.log is not None:
            for job_id, action, old, target, reason in updates:
                self.log(
                    f"job {job_id[:8]} {ticket.repo}#{ticket.ticket_id} "
                    f"{action}: rerouted: retargeted queued {action} from {old} to {target} reason={reason}"
                )

    def _stored_route(
        self,
        ticket: TrackedTicket,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> sqlite3.Row | None:
        """The latest plan, build or fix job, else the latest review job that
        names its routing: a ticket built outside the queue stores its route
        on its first review."""
        if connection is None:
            with self._connect() as owned:
                return self._stored_route(ticket, connection=owned)
        lineage = step_lineage(connection, ticket.repo, ticket.ticket_id, _ROUTED_STEPS)
        if lineage:
            return lineage[-1]
        reviews = connection.execute(
            """
            SELECT id, rowid, action, state, detail, recipient, source_comment_id, created_at FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND action = 'review'
            ORDER BY created_at DESC, rowid DESC
            """,
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchall()
        return next(
            (review for review in reviews if _detail_routing(review["detail"]) is not None),
            None,
        )

    def _builder_job_provenance(
        self,
        ticket: TrackedTicket,
        row: sqlite3.Row,
        harness: str,
        *,
        comment_id: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[bool, bool, str | None]:
        if connection is None:
            with self._connect() as owned:
                return self._builder_job_provenance(
                    ticket, row, harness, comment_id=comment_id, connection=owned
                )
        lineage = step_lineage(connection, ticket.repo, ticket.ticket_id, _ROUTED_STEPS) or [row]
        rows = connection.execute(
            f"""
            SELECT id, state, handoff_comment_id FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ?
              AND action IN ('build', 'fix', 'update-from-main')
              AND recipient = ?
              AND (
                id IN ({", ".join("?" * len(lineage))})
                OR (
                  (action = 'update-from-main' OR (attempt > 1 AND substr(dedupe_key, 1, 6) = 'retry:'))
                  AND (created_at > ? OR (created_at = ? AND rowid > ?))
                )
              )
            ORDER BY
              CASE WHEN ? IS NOT NULL AND handoff_comment_id = ? THEN 1 ELSE 0 END DESC,
              CASE WHEN state = 'done' THEN 1 ELSE 0 END DESC,
              created_at DESC,
              rowid DESC
            """,
            (
                ticket.repo.lower(),
                ticket.ticket_id,
                harness,
                *(step["id"] for step in lineage),
                lineage[0]["created_at"],
                lineage[0]["created_at"],
                lineage[0]["rowid"],
                comment_id,
                comment_id,
            ),
        ).fetchall()
        for candidate in rows:
            found = exposure.read(connection, str(candidate["id"]))
            if (
                (comment_id is not None and candidate["handoff_comment_id"] == comment_id)
                or candidate["state"] == "done"
                or found is not None
            ):
                if found is None:
                    return True, False, None
                return True, True, None if found.model == exposure.UNKNOWN else found.model
        return False, False, None

    def _stored_builder(
        self,
        ticket: TrackedTicket,
        row: sqlite3.Row,
        builder: str | None = None,
        picks: RouterPicks | None = None,
        *,
        comment_id: str | None = None,
        require_proven: bool = False,
        connection: sqlite3.Connection | None = None,
    ) -> Candidate:
        harness = picks.builder.harness if picks is not None else (builder or str(row["recipient"]))
        effort = picks.builder.effort if picks is not None else None
        routed_model = picks.builder.model if picks is not None else None
        executed, has_exposure, observed = self._builder_job_provenance(
            ticket, row, harness, comment_id=comment_id, connection=connection
        )
        if executed:
            if has_exposure:
                model = routed_model if routed_model is not None and harness != "cursor" else observed
            else:
                model = routed_model
        elif require_proven or routed_model is not None:
            model = routed_model
        else:
            base = ticket.factory_md or ticket.factory
            model = base.builder_model if harness == base.builder_harness else None
        return Candidate(harness, model, effort)

    def _require_cross_family_review(
        self,
        ticket: TrackedTicket,
        comment_id: str,
        *,
        reviewer_harness: str | None = None,
        reviewer_model: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        writers = list(self._started_writers(ticket, connection=connection))
        builder = ticket.factory.builder_harness
        # _restored_route already checked a routed ticket's stored pair.
        if ticket.factory_md is None:
            row = self._stored_route(ticket, connection=connection)
            if row is None:
                return
            built_by = self._stored_builder(
                ticket,
                row,
                comment_id=comment_id,
                require_proven=True,
                connection=connection,
            )
            builder = built_by.harness
            writers = [built_by, *_stored_writers(row), *writers]
        target_harness = reviewer_harness or ticket.factory.reviewer_harness
        target_model = (
            ticket.factory.reviewer_model
            if target_harness == ticket.factory.reviewer_harness
            else reviewer_model
        )
        errors = writer_conflicts(writers, target_harness, target_model)
        if errors:
            raise RouteError(
                f"{ticket.repo}#{ticket.ticket_id} routing "
                f"{builder} / {target_harness}: {'; '.join(dict.fromkeys(errors))}{writers_note(writers)}",
                comment_id,
            )

    def _fresh_route(
        self,
        ticket: TrackedTicket,
        built_by: Candidate | None,
        *,
        built_outside: bool = False,
        writers: tuple[Candidate, ...] = (),
    ) -> TrackedTicket:
        try:
            ticket = self._with_live_routing(ticket)
            if built_by is None and not built_outside:
                named = self._routed_by_first_go(ticket)
                if named is not None:
                    return named
            if built_by is None and built_outside:
                base = ticket.factory_md or ticket.factory
                built_by = Candidate(base.builder_harness, base.builder_model)
            picks = _router_picks(
                ticket,
                self.refused_harnesses,
                built_by=built_by,
                writers=writers,
                guards=self._guards(ticket),
            )
        except RoutingConfigError as error:
            raise _routing_unavailable(ticket, error) from error
        except RoutingError as error:
            if built_by is None and not built_outside and self._pending_outside_ready(ticket):
                return self._fresh_route(ticket, None, built_outside=True)
            raise RouteError(
                f"{ticket.repo}#{ticket.ticket_id} routing: {error}{writers_note(writers)}",
                ticket.comments[-1].id if ticket.comments else "",
            ) from error
        return ticket if picks is None else _route_picks(ticket, picks)

    def _with_live_routing(self, ticket: TrackedTicket) -> TrackedTicket:
        if ticket.routing_snapshot is not None:
            return ticket
        config = _routing_config(ticket)
        if config is None:
            return ticket
        with self._connect() as connection:
            return replace(ticket, routing_snapshot=routing_settings.live_routing(connection, config))

    def _routed_outside_queue(self, ticket: TrackedTicket) -> TrackedTicket:
        """A ticket with no stored route, routed for a build the queue did not
        run: its review is drawn and its builder is not."""
        if ticket.factory_md is None or self._stored_route(ticket) is not None:
            return ticket
        unrouted = replace(ticket, factory=ticket.factory_md, factory_md=None, router_picks=None)
        return self._fresh_route(unrouted, None, built_outside=True)

    def _routed_by_first_go(self, ticket: TrackedTicket) -> TrackedTicket | None:
        for comment in sorted(ticket.comments, key=_comment_order):
            if comment.edited_at is not None or self._is_handled(ticket, comment.id):
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if (
                fields["kind"] != "go"
                or fields.get("state") not in ("planning", "building")
                or not self._trusted(
                    ticket, comment, fields, ORCHESTRATOR, role="orchestrator"
                )
            ):
                continue
            if not {"builder", "reviewer"} & fields.keys():
                return None
            try:
                routed = _route_go(ticket, fields, self.refused_harnesses)
            except RoutingError:
                continue
            if routed is not None and not {
                routed.factory.builder_harness,
                routed.factory.reviewer_harness,
            } & self.refused_harnesses:
                return routed
        return None

    def _pending_outside_ready(self, ticket: TrackedTicket) -> bool:
        if not ticket.ready_starts_review or self._job_builder_harness(ticket) is not None:
            return False
        base = ticket.factory_md or ticket.factory
        for comment in ticket.comments:
            if comment.edited_at is not None or self._is_handled(ticket, comment.id):
                continue
            try:
                fields = parse_comment(comment.body).as_dict()
            except HandoffError:
                continue
            if fields["kind"] == "ready" and self._trusted(
                ticket, comment, fields, f"{base.builder_harness}-bot", role="builder"
            ):
                return True
        return False

    def _job_builder_harness(self, ticket: TrackedTicket) -> str | None:
        with self._connect() as connection:
            lineage = step_lineage(
                connection, ticket.repo, ticket.ticket_id, (*_ROUTED_STEPS, "update-from-main")
            )
        return str(lineage[-1]["recipient"]) if lineage else None

    def _trusted(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        expected_bot: str,
        *,
        role: str,
    ) -> bool:
        del ticket
        if (
            expected_bot == ORCHESTRATOR
            and role == "orchestrator"
            and fields.get("from") == "approver"
            and fields.get("role") == "approver"
            and self.holds.may_approve(comment.author)
            and self.approvals.app_bot(comment.author) is None
        ):
            return True
        return (
            fields.get("from") == expected_bot
            and fields.get("role") == role
            and expected_bot in self._trusted_bots(comment)
            and self._app_may_post(comment, fields)
        )

    def _trusted_bots(self, comment: Comment) -> frozenset[str]:
        bots = trusted_bots(self.trusted_logins, comment.author)
        app_bot = self.approvals.app_bot(comment.author)
        if app_bot is None:
            return bots
        return bots & {app_bot}

    def _app_may_post(self, comment: Comment, fields: Mapping[str, str]) -> bool:
        """#170: with the switch on, a worker bot's App login speaks only
        its own handoff kinds; answers, go and ok stay Factory's."""
        app_bot = self.approvals.app_bot(comment.author)
        return app_bot in (None, ORCHESTRATOR) or fields.get("kind") in WORKER_KINDS

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions:
        if isinstance(self.review_actions, Mapping):
            try:
                return self.review_actions[ticket.repo.lower()]
            except KeyError as exc:
                raise ShipError(
                    f"no ReviewActions configured for {ticket.repo}"
                ) from exc
        return self.review_actions

    def _workflow_state(self, repo: str, ticket_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (repo.lower(), ticket_id),
            ).fetchone()
        return None if row is None else row["workflow_state"]

    def _is_abandoned(self, repo: str, ticket_id: str) -> bool:
        return self._workflow_state(repo, ticket_id) == "abandoned"

    def _is_stuck(self, ticket: TrackedTicket) -> bool:
        return self._is_stuck_identity(ticket.repo, ticket.ticket_id)

    def _finished_identity(self, repo: str, ticket_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                (repo.lower(), ticket_id),
            ).fetchone()
        return row is not None and row["workflow_state"] in (*FINISHED_STATES, "abandoned")

    def _is_stuck_identity(self, repo: str, ticket_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT stuck FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (repo.lower(), ticket_id),
            ).fetchone()
        return row is not None and bool(row["stuck"])

    def _generation(self, repo: str, ticket_id: str) -> int:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO ticket_state (
                    repo, ticket_id, gate_count, stuck, generation
                ) VALUES (?, ?, 0, 0, 1)
                """,
                (repo.lower(), ticket_id),
            )
            row = connection.execute(
                """
                SELECT generation FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (repo.lower(), ticket_id),
            ).fetchone()
        assert row is not None
        return int(row["generation"])

    def _settle(
        self,
        repo: str,
        ticket_id: str,
        reason: str,
        write: Callable[[sqlite3.Connection], bool],
    ) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not write(connection):
                connection.rollback()
                return False
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ?",
                (repo, ticket_id),
            )
            self._cancel_queued(connection, repo, ticket_id, reason)
            connection.commit()
        return True

    def _cancel_queued(
        self, connection: sqlite3.Connection, repo: str, ticket_id: str, reason: str
    ) -> None:
        rows = connection.execute(
            """
            SELECT id FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
            ORDER BY created_at, id
            """,
            (repo, ticket_id),
        ).fetchall()
        for row in rows:
            self.queue.cancel(str(row["id"]), reason, connection=connection)
