"""poll_once, handoff verification, poll-error streaks, attention, and PollLoop."""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from itertools import islice
from typing import TYPE_CHECKING

from lib import (
    attention,
    change_classifier,
    ownership,
    policy_tree,
    project_rules,
    queue as queue_module,
    security_scan,
    verify_upkeep,
    wait_brief,
    watchdog,
)
from lib.dispatch import bookkeeping, ci_board
from lib.dispatch.bookkeeping import LockLedger, bookkeeping_write
from lib.dispatch.constants import (
    GITHUB_STATE_LABEL_PREFIX,
    HANDED_OFF_EXTERNALLY,
    LINEAR_HANDOFF_QUERY,
    OFF_LOOP_VERIFY_READS,
    POLL_ERROR_RETENTION_SECONDS,
    POLL_ERROR_STREAK,
    PR_DIFF_RETRY_SECONDS,
    SHIP_ERROR_LIMIT,
    _UNVERIFIED_HANDOFF,
)
from lib.dispatch.cycle_clock import (
    LOCK_ERRORS,
    POLLER_REPO,
    POLLER_TICKET,
    SLOW_CYCLE,
    SLOW_CYCLE_SECONDS,
    CycleClock,
)
from lib.dispatch.errors_text import poll_error_detail, poll_error_text
from lib.dispatch.followups import FollowupReadClient, FollowupWriteClient
from lib.dispatch.helpers import (
    _matching_head,
    own_close_at_head,
    own_close_holds,
    record_own_close,
    retire_unclosed_restart,
    unlanded_close_heads,
)
from lib.dispatch.retry import _has_running_job, verified_handoff_head
from lib.dispatch.types import (
    AlreadyDeferred,
    PollCycleFailed,
    PollSource,
    TicketRef,
    TrackedTicket,
)
from lib.followups import (
    FollowupIssueComment,
    FollowupIssueSnapshot,
    FollowupSweepResult,
    OpenTicketRef,
)
from lib.handoff import HandoffError, parse_comment
from lib.orch_yml import DEFAULT_JOB_TIMEOUT_MINUTES, POLL_SECONDS, OrchConfig, Project, resolve_job_timeout
from lib.queue import Job, _job, held_repos, hold_repos
from lib.wait import is_locked

if TYPE_CHECKING:
    from lib.dispatcher import Dispatcher
    from lib.poll_nudge import FinishedReader, NudgeKey, NudgeReader


class PollMixin:
    cycle_clock: CycleClock | None = None

    @contextmanager
    def _phase(self, name: str) -> Iterator[None]:
        """A lock error ends only its own phase; the next phase still runs (#839)."""
        self.lock_ledger.phase = name
        try:
            with nullcontext() if self.cycle_clock is None else self.cycle_clock.phase(name):
                yield
        except sqlite3.OperationalError as exc:
            if not is_locked(exc):
                raise
            self.lock_ledger.missed("phase")
            self.record_poll_exception(name, "-", exc)

    def poll_once(self, source: PollSource) -> None:
        with self.queue.reuse_connections():
            self._poll_once(source)

    def _poll_once(self, source: PollSource) -> None:
        begin = getattr(source, "begin_cycle", None)
        end = getattr(source, "end_cycle", None)
        if hasattr(source, "cycle_clock"):
            source.cycle_clock = self.cycle_clock
        if begin is not None:
            begin()
        self._reset_cycle_state(source)
        self._send_attention(self.lock_ledger)
        tracked: tuple[TrackedTicket, ...] = ()
        read_from = self.queue.now()
        with self._phase("version-holds"):
            self._hold_old_versions(source)
        with self._phase("ownership"):
            self.ownership.sync(source)
        with self._phase("linear-states"):
            self.linear_states.read(source)
            self.linear_states.apply_moves()
        with self._phase("feed"), getattr(source, "discovery", nullcontext)():
            self._feed(source)
        with self._phase("github-candidates"):
            try:
                github = source.github_candidates(
                    GITHUB_STATE_LABEL_PREFIX, exclude=self._tracked_github_ids()
                )
            except Exception as exc:
                self.record_poll_exception("github", "-", exc)
                self._cycle_failures.append(f"github: {type(exc).__name__}")
                github = ()
            self._discover(github, tracker="github")
        with self._phase("linear-candidates"):
            active_refs = self._tracked_refs()
            try:
                linear = source.linear_candidates(
                    LINEAR_HANDOFF_QUERY,
                    exclude=self._tracked_linear_ids(),
                    reserve=sum(
                        ref.tracker == "linear"
                        for ref in active_refs
                    ),
                )
            except Exception as exc:
                self.record_poll_exception("linear", "-", exc)
                self._cycle_failures.append(f"linear: {type(exc).__name__}")
                linear = ()
            self._discover(linear, tracker="linear")
        with self._phase("tracked-read"):
            read_at = self._read_started = self.queue.now()
            refs = self._tracked_refs(read_at, closed=self._closed_probe(source))
            self._source_errors = {}
            try:
                tracked = source.tracked_tickets(refs)
            except Exception as exc:
                self.record_poll_exception("tracked", "-", exc)
                self._cycle_failures.append(f"tracked: {type(exc).__name__}")
                tracked = ()
            self._settle_reads(refs, tracked, read_at)
        with self._phase("process"):
            self._process_tickets(tracked)
            blocked = self._blocked()
            tracked = tuple(ticket for ticket in tracked if not blocked(ticket.repo, ticket.ticket_id))
        with self._phase("linear-moves"):
            self.linear_states.apply_moves(only=self._polled)
        with self._phase("merge-queue"):
            self._advance_merge_queues()
        with self._phase("verify-handoffs"):
            self._verify_handoffs(source, read_from)
        reads: tuple[project_rules.FactoryRead, ...] = ()
        with self._phase("factory-reads"):
            reads = self._record_factory_reads(source)
        with self._phase("verify-upkeep"):
            self._request_upkeep(source, reads)
        with self._phase("reconcile-jobs"):
            try:
                self.reconcile_jobs()
            finally:
                self._read_started = None
        with self._phase("ci-board"):
            try:
                ci_board.record(
                    self._connect,
                    list(
                        (
                            {
                                key: self._polled.get(key, ticket)
                                for ticket in tracked
                                for key in [(ticket.repo.lower(), ticket.ticket_id)]
                            }
                            | self._fresh_reads
                        ).values()
                    ),
                    self.queue.now(),
                    run_jobs=self.ci_runs,
                    job_log=self.ci_job_log,
                    log=self.log,
                )
            except Exception as exc:
                self.record_poll_exception("ci-board", "-", exc)
        with self._phase("ci-pool"):
            self._read_ci_pool(reads)
        with self._phase("followup-sweep"):
            self._sweep_followups(source)
        cycle_tickets = self._cycle_tickets(tracked)
        with self._phase("wait-briefs"):
            self._queue_wait_briefs(cycle_tickets)
        with self._phase("security-scans"):
            self._queue_security_scans(cycle_tickets)
        with self._phase("change-classifications"):
            self._queue_change_classifications(cycle_tickets)
        self.eval_log.export()
        self._prune_poll_errors()
        self._flush_pass()
        failed = "poll cycle failed: " + ", ".join(self._cycle_failures)
        try:
            if end is not None:
                end()
        except Exception as exc:
            if self._cycle_failures:
                raise PollCycleFailed(f"{failed}; {exc}") from exc
            raise
        if self._cycle_failures:
            raise PollCycleFailed(failed)

    def _hold_old_versions(self, source: PollSource) -> None:
        """Before any work: hold each repo whose factory.md needs a newer Factory than
        this one, and raise its one attention item. No ticket of a held repo is read,
        so nothing starts, ships or posts there. Its running jobs finish."""
        read = getattr(source, "version_faults", None)
        if read is None:
            return
        faults: dict[str, str | None] = read()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            hold_repos(connection, faults, {*self.wake_routes, *faults})
            attention.sync(connection, (attention.FACTORY_UPDATE_NEEDED,), faults, {
                (repo, "factory.md", attention.FACTORY_UPDATE_NEEDED): fault
                for repo, fault in faults.items() if fault is not None
            }, self.queue.now())
            connection.commit()

    def _blocked(self) -> ownership.Blocked:
        with self._connect() as connection:
            return ownership.Blocked(connection)

    def _held_repos(self) -> frozenset[str]:
        with self._connect() as connection:
            return held_repos(connection)

    def _flush_pass(self) -> None:
        if not self._send_attention(None):
            self.lock_ledger.missed("attention")
        if self.lock_ledger.misses and self.log is not None:
            self.log(f"lock misses: {self.lock_ledger.summary()}")

    def poll_nudged(
        self,
        source: PollSource,
        keys: Collection[tuple[str, str]],
        finished: Collection[tuple[str, str]] = (),
    ) -> None:
        """Fresh reads, because the source's per-cycle cache still holds the
        pre-act ticket. Stopped tickets are read too: the act is what un-stops them.

        `finished` are the keys here only because a job of theirs is done. The
        tracker can show comments and the PR head a moment behind the job, so one
        whose read does not have both yet is left to the next full cycle, and so
        is one whose read fails.
        """
        with self.queue.reuse_connections():
            self._poll_nudged(source, keys, finished)

    def _poll_nudged(
        self,
        source: PollSource,
        keys: Collection[tuple[str, str]],
        finished: Collection[tuple[str, str]],
    ) -> None:
        self._reset_cycle_state(source)
        tracked: list[TrackedTicket] = []
        with self._phase("tracked-read"):
            read_at = self._read_started = self.queue.now()
            self._source_errors = {}
            refs = tuple(ref for ref in self._tracked_refs() if (ref.repo.lower(), ref.ticket_id) in keys)
            for ref in refs:
                try:
                    ticket = source.fresh_ticket(ref)
                except Exception as exc:
                    if (ref.repo.lower(), ref.ticket_id) not in finished:
                        self.record_poll_exception(ref.repo, ref.ticket_id, exc, prefix="nudge:")
                    elif self.log is not None:
                        self.log(
                            f"{ref.repo}#{ref.ticket_id}: finished job left to the next cycle: {type(exc).__name__}"
                        )
                    continue
                if ticket is None:
                    continue
                if (ref.repo.lower(), ref.ticket_id) in finished and not self._handoffs_listed(ticket, read_at):
                    continue
                tracked.append(ticket)
            self._settle_reads(refs, tracked, read_at)
        try:
            with self._phase("process"):
                self._process_tickets(tracked)
            with self._phase("linear-moves"):
                self.linear_states.apply_moves(only=self._polled)
            if finished:
                with self._phase("verify-handoffs"):
                    self._verify_ticket_handoffs(
                        {key: ticket for key, ticket in self._polled.items() if key in finished}, read_at
                    )
        finally:
            self._read_started = None
        self._flush_pass()

    def _handoffs_listed(self, ticket: TrackedTicket, read_at: float) -> bool:
        """Every unverified handoff is on this read, and the PR head it names is
        the read's head. _ready settles a ready at any other head for good as
        stale-ready-head, so a head that lags the push must not reach it."""
        listed = {comment.id: comment for comment in ticket.comments}
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT handoff_comment_id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND {_UNVERIFIED_HANDOFF}
                """,
                (ticket.repo.lower(), ticket.ticket_id, read_at),
            ).fetchall()
        for row in rows:
            found = listed.get(row["handoff_comment_id"])
            if found is None:
                return False
            try:
                head = parse_comment(found.body).as_dict().get("head")
            except HandoffError:
                continue
            if head is not None and _matching_head(head, ticket.current_head) is None:
                return False
        return True

    def _reset_cycle_state(self, source: PollSource) -> None:
        self._external_base_waits.clear()
        self._polled = {}
        self._fresh_reads = {}
        self._ci_log_failures = set()
        self._ci_job_log_failures = set()
        self._ci_step_failures = set()
        self._base_checks = {}
        self._base_checks_errors = {}
        self._pr_diffs = {}
        self.holds.clear_moved_heads()
        self._read_started = None
        self._merged_repos = set()
        self.merged_this_poll = set()
        self._routing_deferred = False
        self._fresh_reader = getattr(source, "fresh_ticket", None)
        self._stop_reader = getattr(source, "reread_stops", None)
        self._cycle_failures: list[str] = []
        self.lock_ledger.reset()
        if self.feeder is not None:
            self.feeder.ledger = self.lock_ledger

    def _settle_reads(
        self, refs: Sequence[TicketRef], tracked: Sequence[TrackedTicket], read_at: float
    ) -> None:
        read = {(ticket.repo.lower(), ticket.ticket_id) for ticket in tracked}
        self._record_reads(read, read_at)
        for ref in refs:
            identity = (ref.repo.lower(), ref.ticket_id)
            error = self._source_errors.get(identity)
            if error is not None and identity not in read:
                self._advance_poll_error_streak(*identity, error)

    def _process_tickets(self, tracked: Sequence[TrackedTicket]) -> None:
        self._ticket_pass, self._deferred_ships = True, {}
        try:
            for ticket in tracked:
                try:
                    self.process(ticket)
                except Exception as exc:
                    self._record_poll_error(ticket, exc)
                else:
                    self._clear_poll_error_streak(ticket)
                watchdog.beat()
        finally:
            self._ticket_pass = False
        for key, ticket in self._deferred_ships.items():
            try:
                self.process(self._polled.get(key, ticket))
            except Exception as exc:
                self._record_poll_error(ticket, exc)
            watchdog.beat()

    def _request_upkeep(self, source: PollSource, reads: tuple[project_rules.FactoryRead, ...]) -> None:
        read_surface = getattr(source, "upkeep_surface", None)
        held, blocked = self._held_repos(), self._blocked()
        for event in verify_upkeep.pending_events(self.queue) if read_surface is not None else ():
            project = self.wake_routes.get(event.repo)
            if project is None or not project.factory_ref or event.repo.lower() in held or (
                blocked(event.repo, str(event.pr_number))
            ):
                continue
            try:
                if not verify_upkeep.already_requested(self.queue, event):
                    scope = read_surface(project, event)
                    if scope is not None:
                        verify_upkeep.request_pass(
                            self.queue, project, event.occurrence, lambda: scope,
                            timeout_seconds=event.timeout_seconds, pr_number=event.pr_number,
                        )
                verify_upkeep.settle_event(self.queue, event)
            except Exception as exc:
                self.record_poll_exception(event.repo, str(event.pr_number), exc, prefix="verify-upkeep:")
        read_scope = getattr(source, "upkeep_scope", None)
        config = getattr(source, "config", None)
        for read in reads if read_scope is not None else ():
            project = self.wake_routes.get(read.repo.lower())
            if project is None or not project.factory_ref or read.config is None:
                continue
            if read.repo.lower() in held or blocked(read.repo, "weekly"):
                continue
            if read.config.qa is None or read.config.qa.verify is None:
                continue
            minutes = (
                resolve_job_timeout(config, project.repo) if isinstance(config, OrchConfig)
                else project.job_timeout or DEFAULT_JOB_TIMEOUT_MINUTES
            )

            def resolve(project: Project = project) -> tuple[str, str] | None:
                scope = read_scope(project)
                return None if scope is None else (scope.revision, scope.skill_dir)

            try:
                verify_upkeep.request_cadence_pass(self.queue, project, resolve, timeout_seconds=minutes * 60)
            except Exception as exc:
                self.record_poll_exception(project.repo, "weekly", exc, prefix="verify-upkeep:")

    def _closed_probe(
        self, source: PollSource
    ) -> Callable[[tuple[TicketRef, ...]], frozenset[tuple[str, str]]] | None:
        probe = getattr(source, "closed_pulls", None)
        if probe is None:
            return None

        def closed(refs: tuple[TicketRef, ...]) -> frozenset[tuple[str, str]]:
            corrections = verify_upkeep.pending_corrections(self.queue)
            if not refs and not corrections:
                return frozenset()
            pulls = (TicketRef(repo, str(number), "github") for repo, _, number in corrections)
            try:
                observed = frozenset(probe((*refs, *pulls)))
            except Exception as exc:
                self.record_poll_exception("closed-probe", "-", exc)
                return frozenset()
            for repo, pass_id, number in corrections:
                if (repo, str(number)) in observed:
                    verify_upkeep.close_correction(self.queue, pass_id, number)
            return observed.intersection((ref.repo.lower(), ref.ticket_id) for ref in refs)

        return closed

    def _verify_handoffs(self, source: PollSource, read_from: float) -> None:
        """#18: check each done job's handoff comment once, on the ticket read.

        Only jobs finished before this poll read its tickets: the handoff
        must be one of the comments read, carry an orch:v1 header, and come
        from a login trusted for the job's recipient. Otherwise the ticket
        is flagged unverified-handoff. The job stays done either way. A
        ticket that left the poll loop (shipped, abandoned) is read here,
        newest job first, only while it has a job to verify.
        """
        tickets = dict(self._polled)
        unread = self._unpolled_handoff_refs(read_from)
        if unread:
            try:
                for ticket in source.tracked_tickets(unread):
                    tickets[(ticket.repo.lower(), ticket.ticket_id)] = ticket
            except Exception as exc:
                self.record_poll_error("verify", "-", type(exc).__name__)
                self._cycle_failures.append(f"verify: {type(exc).__name__}")
        self._verify_ticket_handoffs(tickets, read_from)

    def _verify_ticket_handoffs(
        self, tickets: Mapping[tuple[str, str], TrackedTicket], read_from: float
    ) -> None:
        with self._connect() as connection:
            parked = {
                (str(row["repo"]), str(row["ticket_id"]))
                for row in connection.execute(
                    "SELECT repo, ticket_id FROM ticket_state WHERE workflow_state = ?",
                    (HANDED_OFF_EXTERNALLY,),
                )
            }
        for (repo, ticket_id), ticket in tickets.items():
            if (repo, ticket_id) in parked:
                continue
            with self._connect() as connection:
                rows = connection.execute(
                    f"""
                    SELECT * FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND {_UNVERIFIED_HANDOFF}
                    ORDER BY finished_at, id
                    """,
                    (repo, ticket_id, read_from),
                ).fetchall()
                jobs = [_job(row, connection) for row in rows]
            for job in jobs:
                problem = self._handoff_problem(ticket, job)
                event = "handoff-unverified" if problem else "handoff-verified"
                verified_head = (
                    None
                    if problem
                    else verified_handoff_head(job, ticket, trusted=self._trusted)
                )
                detail = problem or (
                    f"comment {job.handoff_comment_id} checked head={verified_head}"
                    if verified_head is not None
                    else f"comment {job.handoff_comment_id} checked"
                )
                with self._connect() as connection:
                    self._record_job_event(
                        connection, job, event, detail, self.queue.now()
                    )
                    if problem:
                        self.flag_attention(
                            ticket.repo,
                            ticket.ticket_id,
                            "unverified-handoff",
                            f"job {job.id[:8]} {job.request.action}: {problem}",
                            connection=connection,
                        )
                self._log_job_event(job, event, detail)

    def _unpolled_handoff_refs(self, read_from: float) -> tuple[TicketRef, ...]:
        held, blocked = self._held_repos(), self._blocked()
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT tracked.repo, tracked.ticket_id, tracked.tracker
                FROM jobs
                JOIN tracked_tickets AS tracked
                  ON tracked.repo = lower(jobs.repo)
                 AND tracked.ticket_id = jobs.ticket_id
                LEFT JOIN ticket_state AS state
                  ON state.repo = tracked.repo AND state.ticket_id = tracked.ticket_id
                WHERE {_UNVERIFIED_HANDOFF}
                  AND COALESCE(state.workflow_state, '') != '{HANDED_OFF_EXTERNALLY}'
                GROUP BY tracked.repo, tracked.ticket_id, tracked.tracker
                ORDER BY max(jobs.finished_at) DESC, tracked.repo, tracked.ticket_id
                """,
                (read_from,),
            ).fetchall()
        refs = (
            TicketRef(
                repo=str(row["repo"]),
                ticket_id=str(row["ticket_id"]),
                tracker=str(row["tracker"]),
                allow_merged=True,
            )
            for row in rows
            if (str(row["repo"]), str(row["ticket_id"])) not in self._polled
            and str(row["repo"]).lower() not in held
            and not blocked.unread(str(row["repo"]), str(row["ticket_id"]))
        )
        return tuple(islice(refs, OFF_LOOP_VERIFY_READS))

    def _handoff_problem(self, ticket: TrackedTicket, job: Job) -> str | None:
        found = next(
            (item for item in ticket.comments if item.id == job.handoff_comment_id),
            None,
        )
        if found is None:
            return f"handoff comment {job.handoff_comment_id} is not on the ticket"
        try:
            parse_comment(found.body)
        except HandoffError:
            return f"handoff comment {found.id} has no orch:v1 header"
        if f"{job.request.recipient}-bot" not in self._trusted_bots(found):
            return (
                f"handoff comment {found.id} is not from a login trusted for "
                f"{job.request.recipient}-bot"
            )
        return None

    def _record_factory_reads(self, source: PollSource) -> tuple[project_rules.FactoryRead, ...]:
        """Store each project's factory.md as this cycle read it (#152)."""
        reads = getattr(source, "factory_reads", None)
        if reads is None:
            return ()
        try:
            cycle = reads()
            with self._connect() as connection:
                project_rules.record_reads(connection, cycle, self.queue.now(), self.holds.hold_approvers)
                read = {item.repo.lower(): item.config for item in cycle if item.config is not None}
                attention.sync(connection, (attention.GATE_CONFIG_INVALID,), read, {
                    (repo, "factory.md", attention.GATE_CONFIG_INVALID):
                        f"{'; '.join(config.gate_faults)}; nothing ships until it is fixed"
                    for repo, config in read.items() if config.gate_faults
                }, self.queue.now())
        except Exception as exc:
            self.record_poll_error("factory", "-", type(exc).__name__)
            return ()
        return tuple(cycle)

    def _read_ci_pool(self, reads: tuple[project_rules.FactoryRead, ...]) -> None:
        if self.ci_pool is None:
            return
        repos = sorted(
            {read.repo.lower() for read in reads if read.config is not None and read.config.ci_runner}
        )
        try:
            ci_board.read_pool(self._connect, repos, self.ci_pool, self.queue.now(), self.log)
        except Exception as exc:
            self.record_poll_exception("ci-pool", "-", exc)

    def _followup_reader(self, source: PollSource) -> FollowupReadClient | None:
        if self.followup_reader is not None:
            return self.followup_reader
        source_github = getattr(source, "github", None)
        if isinstance(source_github, FollowupReadClient):
            return source_github
        if isinstance(self.review_actions, FollowupReadClient):
            return self.review_actions
        if isinstance(self.review_actions, Mapping):
            readers = {
                repo.lower(): action
                for repo, action in self.review_actions.items()
                if isinstance(action, FollowupReadClient)
            }
            if readers:
                return _RepoFollowupReadClient(readers)
        return None

    def _followup_writer_for(
        self, reader: FollowupReadClient
    ) -> Callable[[str], FollowupWriteClient | None]:
        held, blocked = self._held_repos(), self._blocked()

        def resolve(repo: str) -> FollowupWriteClient | None:
            key = repo.lower()
            if key in held or (blocked.fault is not None and key in blocked.repos):
                return None
            if self.wake_routes and key not in self.wake_routes:
                return None
            if self.followup_writer is not None:
                return self.followup_writer
            if isinstance(self.review_actions, Mapping):
                for configured, action in self.review_actions.items():
                    if configured.lower() == key:
                        return action if isinstance(action, FollowupWriteClient) else None
                return None
            if isinstance(self.review_actions, FollowupWriteClient):
                return self.review_actions
            if isinstance(reader, FollowupWriteClient):
                return reader
            return None

        return resolve

    def _sweep_followups(self, source: PollSource) -> FollowupSweepResult | None:
        reader = self._followup_reader(source)
        if reader is None:
            return None
        extra_open_tickets = (
            self.followup_open_tickets
            if self.followup_open_tickets is not None
            else getattr(source, "open_linear_tickets", None)
        )
        factory_logins = tuple(self.trusted_logins.get("github", {}).keys())
        try:
            return self.followups.sweep_if_due(
                reader,
                self._followup_writer_for(reader),
                factory_logins=factory_logins,
                extra_open_tickets=extra_open_tickets,
            )
        except Exception as exc:
            self.record_poll_exception("followup-sweep", "-", exc)
            return None

    def _cycle_tickets(self, tracked: Sequence[TrackedTicket]) -> dict[tuple[str, str], TrackedTicket]:
        return {(ticket.repo.lower(), ticket.ticket_id): ticket for ticket in tracked} | self._polled | self._fresh_reads

    def _queue_wait_briefs(self, tickets: Mapping[tuple[str, str], TrackedTicket]) -> None:
        if not self.wait_briefs or not tickets:
            return
        now = self.queue.now()
        self._queue_write(
            "wait_briefs", "wait-briefs", lambda connection: wait_brief.enqueue(connection, tickets.values(), now)
        )

    def _unqueued_diffs(
        self, table: str, label: str, tickets: Mapping[tuple[str, str], TrackedTicket]
    ) -> list[tuple[TrackedTicket, str, tuple[str, ...], str]]:
        """Each open PR whose head has no row in `table`, with its changed files and diff.

        A PR whose diff cannot be read is left out, not queued without one: a head is
        queued once, so an empty diff would stand as its result."""
        ready = [
            (ticket, ticket.current_head, tuple(ticket.changed_files))
            for ticket in tickets.values()
            if not ticket.merged and not ticket.closed and not ticket.draft and ticket.current_head and ticket.changed_files
        ]
        if not ready:
            return []
        try:
            with self._connect() as connection:
                # A non-fresh read of a merged PR reports neither merged nor closed; the recorded merge does.
                ready = [
                    (ticket, head, files)
                    for ticket, head, files in ready
                    if connection.execute(
                        f"SELECT 1 FROM {table} WHERE repo = ? AND ticket_id = ? AND head = ? UNION ALL "
                        "SELECT 1 FROM ticket_state WHERE repo = ? AND ticket_id = ? AND workflow_state = 'merged'",
                        (ticket.repo, ticket.ticket_id, head, ticket.repo.lower(), ticket.ticket_id),
                    ).fetchone() is None
                ]
        except sqlite3.Error as exc:
            if is_locked(exc):
                self.lock_ledger.missed(table)
            if self.log is not None:
                self.log(f"{label}: {_queue_error(exc)}")
            return []
        found = []
        for ticket, head, files in ready:
            diff = self._read_pr_diff(ticket, head, label)
            if diff is not None:
                found.append((ticket, head, files, diff))
        return found

    def _read_pr_diff(self, ticket: TrackedTicket, head: str, label: str) -> str | None:
        if self.pr_diff is None:
            return ""
        key = (ticket.repo.lower(), head)
        if key in self._pr_diffs:
            return self._pr_diffs[key]
        now = self.queue.now()
        if now < self._pr_diff_retry_at.get(key, now):
            return None
        try:
            diff = self.pr_diff(ticket.repo, ticket.pr_base or ticket.factory.base_branch, head)
        except Exception as exc:
            self._pr_diff_retry_at[key] = now + PR_DIFF_RETRY_SECONDS
            if self.log is not None:
                self.log(f"{label}: {ticket.repo}#{ticket.ticket_id} diff unread: {_queue_error(exc)}")
            return None
        self._pr_diff_retry_at.pop(key, None)
        self._pr_diffs[key] = diff
        return diff

    def _queue_security_scans(self, tickets: Mapping[tuple[str, str], TrackedTicket]) -> None:
        if not self.security_scans:
            return
        scans = self._unqueued_diffs("security_scans", "security-scans", tickets)
        if not scans:
            return
        now = self.queue.now()

        def work(connection: sqlite3.Connection) -> None:
            for ticket, head, files, diff in scans:
                security_scan.enqueue(
                    connection, ticket.repo, ticket.ticket_id, head, ticket.pr_title or "", files, diff, now
                )

        self._queue_write("security_scans", "security-scans", work)

    def _queue_change_classifications(self, tickets: Mapping[tuple[str, str], TrackedTicket]) -> None:
        if not self.change_classifications:
            return
        eligible = self._unqueued_diffs("change_classifications", "change-classifications", tickets)
        if not eligible:
            return
        items: list[tuple[change_classifier.ClassifierInput, tuple[str, ...]]] = []
        for ticket, head, files, diff in eligible:
            goal, criteria = wait_brief.goal_and_criteria(ticket, extra=(ticket.pr_body,))
            ctx = policy_tree.PolicyContext()
            if (root := self.policy_roots.get(ticket.repo.lower())) is not None:
                try:
                    ctx = policy_tree.load_policy_context(root, files)
                except Exception as exc:
                    if self.log is not None:
                        self.log(f"change-classifications: {_queue_error(exc)}")
            items.append(
                (
                    change_classifier.ClassifierInput(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        head=head,
                        goal=goal,
                        criteria=criteria,
                        policy_text=ctx.text,
                        changed_files=files,
                        diff_summary=diff,
                    ),
                    ctx.sources,
                )
            )
        now = self.queue.now()

        def work(connection: sqlite3.Connection) -> None:
            for inp, sources in items:
                change_classifier.enqueue(connection, inp, sources, now)

        self._queue_write("change_classifications", "change-classifications", work)

    def _queue_write(self, site: str, label: str, work: Callable[[sqlite3.Connection], object]) -> None:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect()
            timeout_ms = (
                0
                if self.lock_ledger.spent()
                else int(min(queue_module.BUSY_TIMEOUT_SECONDS, bookkeeping.BOOKKEEPING_BUSY_SECONDS) * 1000)
            )
            connection.execute(f"PRAGMA busy_timeout = {timeout_ms}")
            connection.execute("BEGIN IMMEDIATE")
            work(connection)
            connection.commit()
        except Exception as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
            if is_locked(exc):
                self.lock_ledger.missed(site)
            if self.log is not None:
                self.log(f"{label}: {_queue_error(exc)}")
        finally:
            if connection is not None:
                connection.close()

    def _prune_poll_errors(self) -> None:
        try:
            with self._connect() as connection:
                connection.execute(
                    "DELETE FROM poll_errors WHERE recorded_at < ?",
                    (self.queue.now() - POLL_ERROR_RETENTION_SECONDS,),
                )
        except sqlite3.Error as exc:
            self.record_poll_error("prune", "-", type(exc).__name__)

    def _record_reads(self, keys: set[tuple[str, str]], at: float) -> None:
        bookkeeping_write(
            self._connect,
            lambda connection: _write_reads(connection, keys, at),
            site="_record_reads",
            ledger=self.lock_ledger,
        )

    def record_poll_error(
        self,
        repo: str,
        ticket_id: str,
        error: str | BaseException,
        detail: str | None = None,
        *,
        prefix: str = "",
    ) -> None:
        identity = (repo.lower(), ticket_id)
        text = prefix + poll_error_text(error)
        now = self.queue.now()
        self._source_errors[identity] = poll_error_text(error)

        def work(connection: sqlite3.Connection) -> None:
            if _should_record_error_read(ticket_id, text, detail):
                _write_reads(connection, {identity}, now)
            connection.execute(
                """
                INSERT INTO poll_errors (
                    repo, ticket_id, error, detail, recorded_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (*identity, text, detail, now),
            )

        if not bookkeeping_write(
            self._connect, work, site="record_poll_error", ledger=self.lock_ledger
        ):
            _print_deferred(repo, ticket_id, text)

    def record_poll_exception(
        self,
        repo: str,
        ticket_id: str,
        exc: BaseException,
        *,
        prefix: str = "",
    ) -> None:
        """Record the class in poll_errors.error and the traceback in detail.

        The same traceback goes to stderr, the poller's log.
        """
        if isinstance(exc, AlreadyDeferred):
            return
        error = f"{prefix}{type(exc).__name__}"
        detail = poll_error_detail(exc)
        print(f"orch poll: {repo} {ticket_id} {error}\n{detail}", file=sys.stderr, flush=True)
        self.record_poll_error(repo, ticket_id, error, detail)

    def record_poll_deferral(self, detail: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO poll_deferrals (detail, recorded_at) VALUES (?, ?)",
                (detail, self.queue.now()),
            )

    def _defer_routing_unavailable(self, error: Exception) -> None:
        """Record one poll deferral per cycle."""
        if self._routing_deferred:
            return
        self._routing_deferred = True
        self.record_poll_deferral(f"routing.yml unavailable: {error}")
        if self.log is not None:
            self.log(f"routing.yml unavailable, deferring routed work: {error}")

    def flag_attention(
        self,
        repo: str,
        ticket_id: str,
        reason: str,
        detail: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        """Show a ticket as needs-attention in orch status and the dashboard."""
        flag = (detail[:SHIP_ERROR_LIMIT], self.queue.now())
        self._note_attention((repo.lower(), ticket_id, reason), flag, connection)
        if self.log is not None:
            self.log(f"needs attention: {repo}#{ticket_id} {reason}")

    def _flag_attention_once(
        self,
        connection: sqlite3.Connection,
        repo: str,
        ticket_id: str,
        reason: str,
        detail: str,
    ) -> None:
        added = connection.execute(
            """
            INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(repo, ticket_id, reason) DO NOTHING
            """,
            (repo.lower(), ticket_id, reason, detail[:SHIP_ERROR_LIMIT], self.queue.now()),
        ).rowcount
        if added and self.log is not None:
            self.log(f"needs attention: {repo}#{ticket_id} {reason}")

    def clear_attention(
        self,
        repo: str,
        ticket_id: str,
        reason: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        self._note_attention((repo.lower(), ticket_id, reason), None, connection)

    def _note_attention(
        self,
        key: tuple[str, str, str],
        flag: tuple[str, float] | None,
        connection: sqlite3.Connection | None,
    ) -> None:
        if connection is None:
            self.attention_outbox[key] = flag
            self._send_attention(self.lock_ledger)
            return
        self.attention_outbox.pop(key, None)
        _put_attention(connection, {key: flag})

    def _write_attention_outbox(
        self, connection: sqlite3.Connection
    ) -> dict[tuple[str, str, str], tuple[str, float] | None]:
        """Write every queued flag and clear in connection's transaction; pass
        the result to _settle_attention once that transaction commits."""
        pending = dict(self.attention_outbox)
        _put_attention(connection, pending)
        return pending

    def _settle_attention(
        self, sent: Mapping[tuple[str, str, str], tuple[str, float] | None]
    ) -> None:
        for key, flag in sent.items():
            if self.attention_outbox.get(key) == flag:
                del self.attention_outbox[key]

    def _send_attention(self, ledger: LockLedger | None) -> bool:
        if not self.attention_outbox:
            return True
        pending = dict(self.attention_outbox)
        if not bookkeeping_write(
            self._connect,
            lambda connection: _put_attention(connection, pending),
            site="attention",
            ledger=ledger,
        ):
            return False
        self._settle_attention(pending)
        return True

    def watch_cycle(self, clock: CycleClock) -> None:
        seconds = clock.last_cycle_seconds or 0.0
        phase, spent = clock.slowest() or ("-", 0.0)
        locked = self.cycle_alarms[LOCK_ERRORS]
        self._sound(
            SLOW_CYCLE,
            seconds > SLOW_CYCLE_SECONDS,
            lambda: f"poll cycle took {seconds:.0f}s (over {SLOW_CYCLE_SECONDS:g}s); "
            f"slowest phase {phase} {spent:.0f}s",
        )
        self._sound(
            LOCK_ERRORS,
            self.lock_ledger.misses > 0,
            lambda: f"{locked.bad} poll cycles in a row hit orch.db lock errors; "
            f"most in phase {self.lock_ledger.worst_phase()} ({self.lock_ledger.summary()})",
        )

    def _sound(self, reason: str, bad: bool, detail: Callable[[], str]) -> None:
        change = self.cycle_alarms[reason].observe(bad)
        if change == "raise":
            self.flag_attention(POLLER_REPO, POLLER_TICKET, reason, detail())
        elif change == "clear":
            self.clear_attention(POLLER_REPO, POLLER_TICKET, reason)

    def _record_poll_error(self, ticket: TrackedTicket, exc: BaseException) -> None:
        """Record a ticket's failed poll; the POLL_ERROR_STREAK-th failure
        in a row flags poll-errors attention."""
        if isinstance(exc, AlreadyDeferred):
            return
        self.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        self._advance_poll_error_streak(
            ticket.repo.lower(), ticket.ticket_id, type(exc).__name__
        )

    def _advance_poll_error_streak(self, repo: str, ticket_id: str, error: str) -> None:
        identity = (repo, ticket_id)
        now = self.queue.now()
        flagged = [False]

        def work(connection: sqlite3.Connection) -> None:
            count = connection.execute(
                """
                INSERT INTO poll_error_streaks (repo, ticket_id, count)
                VALUES (?, ?, 1)
                ON CONFLICT(repo, ticket_id) DO UPDATE SET count = count + 1
                RETURNING count
                """,
                identity,
            ).fetchone()[0]
            flagged[0] = count == POLL_ERROR_STREAK
            if flagged[0]:
                detail = f"{count} polls in a row failed: {error}"
                _write_attention(
                    connection, (*identity, "poll-errors", detail[:SHIP_ERROR_LIMIT], now)
                )

        written = bookkeeping_write(
            self._connect, work, site="_advance_poll_error_streak", ledger=self.lock_ledger
        )
        if written and flagged[0] and self.log is not None:
            self.log(f"needs attention: {repo}#{ticket_id} poll-errors")

    def _clear_poll_error_streak(self, ticket: TrackedTicket) -> None:
        identity = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT count FROM poll_error_streaks WHERE repo = ? AND ticket_id = ?",
                identity,
            ).fetchone()
        if row is None:
            return

        def work(connection: sqlite3.Connection) -> None:
            connection.execute(
                "DELETE FROM poll_error_streaks WHERE repo = ? AND ticket_id = ?",
                identity,
            )
            if row[0] >= POLL_ERROR_STREAK:
                _delete_attention(connection, *identity, "poll-errors")

        bookkeeping_write(
            self._connect, work, site="_clear_poll_error_streak", ledger=self.lock_ledger
        )

    def _record_job_error(
        self, job: Job, error: str | BaseException, *, prefix: str = ""
    ) -> None:
        text = prefix + poll_error_text(error)
        values = (job.request.repo.lower(), job.request.ticket_id, text, self.queue.now())
        if not bookkeeping_write(
            self._connect,
            lambda connection: connection.execute(
                """
                INSERT INTO poll_errors (
                    repo, ticket_id, error, recorded_at
                ) VALUES (?, ?, ?, ?)
                """,
                values,
            ),
            site="_record_job_error",
            ledger=self.lock_ledger,
        ):
            _print_deferred(job.request.repo, job.request.ticket_id, text)

    def _emptied_by_running_job(self, ticket: TrackedTicket) -> bool:
        if not (ticket.pr_commits == 0 and ticket.git_branch_name and ticket.pr_base):
            return False
        with self._connect() as connection:
            return _has_running_job(
                connection, (ticket.repo.lower(), ticket.ticket_id), harness_only=True
            )

    def _reopen_emptied_pull(self, ticket: TrackedTicket) -> bool:
        """GitHub auto-closes a PR whose branch has no commits beyond base and
        freezes its head, so a rebuilt branch's ready is never read until the
        PR is reopened (#705)."""
        if not (
            ticket.closed
            and ticket.pr_commits == 0
            and ticket.git_branch_name
            and ticket.pr_base
        ) or self._finished_identity(ticket.repo, ticket.ticket_id):
            return False
        actions = self._review_actions(ticket)
        tip = actions.branch_tip(ticket, ticket.git_branch_name)
        if _matching_head(tip, ticket.current_head) is not None:
            return False
        if actions.commits_ahead(ticket, base=ticket.pr_base, head=tip) <= 0:
            return False
        actions.reopen(ticket)
        if self.log is not None:
            self.log(f"reopened: {ticket.repo}#{ticket.ticket_id} branch is ahead at {tip}")
        return True

    def _reopen_own_close(self, ticket: TrackedTicket) -> bool:
        if not (ticket.closed and not ticket.merged and ticket.current_head is not None):
            return False
        now = self.queue.now()
        with self._connect() as connection:
            record = own_close_at_head(connection, ticket)
            missed = unlanded_close_heads(connection, ticket)
        if missed:
            with self._connect() as connection:
                for head in missed:
                    retire_unclosed_restart(connection, ticket, head)
            return False
        if not own_close_holds(record, now):
            return False
        if record is not None and record[0] == "reopened":
            return True
        self._review_actions(ticket).reopen(ticket)
        with self._connect() as connection:
            record_own_close(connection, ticket, ticket.current_head, "reopened", self.queue.now())
        if self.log is not None:
            self.log(
                f"reopened: {ticket.repo}#{ticket.ticket_id} after its own close"
                f" at {ticket.current_head[:12]}"
            )
        return True


NUDGE_KEYS = 10
NUDGE_GAP_SECONDS = 5.0


class PollLoop:
    def __init__(
        self,
        dispatcher: Dispatcher,
        source: PollSource,
        *,
        sleep: Callable[..., None] | None = None,
        interval_seconds: float | None = None,
        nudges: NudgeReader | None = None,
        finished: FinishedReader | None = None,
    ):
        self.dispatcher = dispatcher
        self.source = source
        self.sleep = sleep_on_either_clock if sleep is None else sleep
        self.nudges = nudges
        self.finished = finished
        if interval_seconds is None:
            # orch.yml poll_seconds (30 or 60) when the source carries it.
            config = getattr(source, "config", None)
            interval_seconds = getattr(config, "poll_seconds", POLL_SECONDS)
        self.interval_seconds = interval_seconds
        self.clock = CycleClock()

    def cycle_state(self) -> tuple[float | None, float | None]:
        return self.clock.state()

    def run(
        self,
        *,
        max_polls: int | None = None,
        on_error: Callable[[Exception], None] | None = None,
        after_poll: Callable[[], None] | None = None,
    ) -> None:
        """Poll forever (or `max_polls` times), sleeping between cycles.

        The sleep (`interval_seconds`, orch.yml poll_seconds, stretched by the
        source's `pacing` when GitHub quota runs low) starts after a cycle
        finishes, so cycle start to cycle start is the cycle's own work plus
        the interval.

        `after_poll` (the dashboard push, when configured) runs after every
        cycle, including one whose error went to `on_error`. It must not block; if it raises, one line
        naming only the exception class goes to stderr and polling goes on.
        """
        if max_polls is not None and max_polls < 1:
            raise ValueError("max_polls must be positive")
        polls = 0
        if hasattr(after_poll, "cycle_clock"):
            after_poll.cycle_clock = self.clock
        asked = self.interval_seconds
        rest_calls = 0
        while True:
            slow = self.clock.between(asked)
            if slow is not None:
                print(slow, flush=True)
            print(self.clock.start(), flush=True)
            self.dispatcher.cycle_clock = self.clock
            try:
                try:
                    self.dispatcher.poll_once(self.source)
                except Exception as exc:
                    if on_error is None:
                        raise
                    on_error(exc)
                # Not in a `finally`: a stop (SIGTERM, Ctrl-C) or a fatal --once
                # error must not start a push on the way out.
                if after_poll is not None:
                    with self.clock.phase("after-poll"):
                        _after_poll(after_poll)
            finally:
                print(self.clock.end(), flush=True)
            watch = getattr(self.dispatcher, "watch_cycle", None)
            if watch is not None:
                watch(self.clock)
            polls += 1
            if max_polls is not None and polls >= max_polls:
                return
            wake_on_finish = True
            pacing = getattr(self.source, "pacing", None)
            if pacing is not None:
                paced = pacing(
                    self.interval_seconds,
                    self.clock.billed_calls + rest_calls,
                    self.clock.last_cycle_seconds or 0.0,
                )
                asked = paced.interval_seconds
                wake_on_finish = not paced.shed_low_priority
                if paced.reason != "normal":
                    print(f"orch poll: pacing {paced.reason}, next cycle in {asked:g}s", flush=True)
            if self.nudges is None and self.finished is None:
                self.sleep(asked)
            else:
                cycle_calls = self.clock.billed_calls
                self._rest(asked, after_poll, wake_on_finish)
                rest_calls = self.clock.billed_calls - cycle_calls
            watchdog.beat()

    def _rest(self, seconds: float, after_poll: Callable[[], None] | None, wake_on_finish: bool) -> None:
        """Sleep, but re-read a ticket at once when the dashboard acts on it or
        a job of its finishes. What finished during the cycle is read first.
        While GitHub quota is short (`wake_on_finish` False) finished jobs
        wait for the full cycle; Max's own acts still wake it."""
        self.sleep(0)  # A stop asked for during the cycle exits here, before any re-read.
        deadline = time.monotonic() + seconds
        pending: list[NudgeKey] = []
        acted: set[NudgeKey] = set()

        def woken() -> bool:
            acts = () if self.nudges is None else self.nudges.take()
            done = () if self.finished is None or not wake_on_finish else self.finished.take()
            acted.update(acts)
            pending.extend(key for key in dict.fromkeys((*acts, *done)) if key not in pending)
            return bool(pending)

        while (left := deadline - time.monotonic()) > 0:
            if not woken():
                self.sleep(left, wake=woken)
                if not pending:
                    return
            keys, pending[:] = pending[:NUDGE_KEYS], pending[NUDGE_KEYS:]
            print(f"orch poll: nudge re-read {', '.join(f'{repo}#{ticket}' for repo, ticket in keys)}", flush=True)
            finished = frozenset(keys) - acted
            acted.difference_update(keys)
            try:
                if finished:
                    self.dispatcher.poll_nudged(self.source, keys, finished)
                else:
                    self.dispatcher.poll_nudged(self.source, keys)
            except Exception as exc:
                self.dispatcher.record_poll_exception("nudge", "-", exc)
            if after_poll is not None:
                _after_poll(after_poll)
            self.sleep(min(NUDGE_GAP_SECONDS, max(0.0, deadline - time.monotonic())))


class _RepoFollowupReadClient:
    def __init__(self, readers: Mapping[str, FollowupReadClient]) -> None:
        self._readers = dict(readers)
        self._default = next(iter(readers.values()))

    def _for(self, repo: str) -> FollowupReadClient:
        return self._readers.get(repo.lower(), self._default)

    def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot:
        return self._for(repo).read_followup_issue(repo, number)

    def list_followup_comments(
        self, repo: str, number: int
    ) -> Sequence[FollowupIssueComment]:
        return self._for(repo).list_followup_comments(repo, number)

    def list_open_tickets(self, repo: str) -> Sequence[OpenTicketRef]:
        return self._for(repo).list_open_tickets(repo)


def _should_record_error_read(ticket_id: str, text: str, detail: str | None) -> bool:
    rate_limits = ("Linear returned HTTP 429", "Linear returned RATELIMITED", "Linear rate-limit backoff")
    return ticket_id != "-" and not any(reason in text or reason in (detail or "") for reason in rate_limits)


def _write_reads(
    connection: sqlite3.Connection, keys: set[tuple[str, str]], at: float
) -> None:
    connection.executemany(
        """
        INSERT INTO ticket_reads (repo, ticket_id, read_at) VALUES (?, ?, ?)
        ON CONFLICT (repo, ticket_id) DO UPDATE SET read_at = excluded.read_at
        """,
        [(repo, ticket_id, at) for repo, ticket_id in keys],
    )


def _write_attention(
    connection: sqlite3.Connection, values: tuple[str, str, str, str, float]
) -> None:
    connection.execute(
        """
        INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(repo, ticket_id, reason) DO UPDATE SET
            detail = excluded.detail, raised_at = excluded.raised_at
        """,
        values,
    )


def _delete_attention(
    connection: sqlite3.Connection, repo: str, ticket_id: str, reason: str
) -> None:
    connection.execute(
        "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
        (repo.lower(), ticket_id, reason),
    )


def _put_attention(
    connection: sqlite3.Connection,
    flags: Mapping[tuple[str, str, str], tuple[str, float] | None],
) -> None:
    for (repo, ticket_id, reason), flag in flags.items():
        if flag is None:
            _delete_attention(connection, repo, ticket_id, reason)
        else:
            _write_attention(connection, (repo, ticket_id, reason, *flag))


def _print_deferred(repo: str, ticket_id: str, error: str) -> None:
    print(f"orch poll: deferred poll error {repo} {ticket_id} {error}", file=sys.stderr, flush=True)


def sleep_on_either_clock(
    seconds: float,
    *,
    wall: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    wake: Callable[[], bool] | None = None,
) -> None:
    wall_deadline = wall() + seconds
    monotonic_deadline = monotonic() + seconds
    while (left := min(wall_deadline - wall(), monotonic_deadline - monotonic())) > 0:
        sleep(min(1.0, left))
        if wake is not None and wake():
            return


def _after_poll(hook: Callable[[], None]) -> None:
    try:
        hook()
    except Exception as exc:  # a dashboard push never breaks polling
        print(f"dashboard push: {type(exc).__name__}", file=sys.stderr, flush=True)


def _queue_error(exc: Exception) -> str:
    try:
        from lib.redact import redact

        text = " ".join(redact(poll_error_text(exc)).split())
        return text or type(exc).__name__
    except Exception:
        return type(exc).__name__
