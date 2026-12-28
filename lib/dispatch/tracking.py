"""Ticket discovery and tracking: feeder intake, tracked refs and terminal states."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection, Mapping
from dataclasses import replace

from lib import merged_sources, ownership, verify_upkeep
from lib.dispatch.constants import (
    _NOT_FINISHED,
    HANDED_OFF_EXTERNALLY,
    SETTLE_CLEARS,
    STOPPED_POLL_SECONDS,
    STOPPED_STATES,
    WATCHED_STATES,
)
from lib.dispatch.helpers import _is_full_sha, _matching_head, _post_to, _spread
from lib.dispatch.eval_log import remember_repo
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import Comment, PollSource, TicketRef, TrackedTicket
from lib.handoff import HandoffError, parse_comment
from lib.pr_title import SOURCES_TABLE, TITLE_LIMIT, prefixed
from lib.queue import QA_RECIPIENT, _has_table, held_repos


def _staggered_first_read(now: float, key: tuple[str, str]) -> float:
    return now + _spread(*key) % STOPPED_POLL_SECONDS - STOPPED_POLL_SECONDS


class TrackingMixin:
    def _feed(self, source: PollSource) -> None:
        """Run the backlog feeder, then start tracking what it fed.

        A fed ticket is read fresh and discovered here, so its go queues
        the job in this same poll (issue #85: N eligible tickets are N
        queued jobs within one poll). A feeder error is recorded and the
        poll goes on.
        """
        from lib.feeder import close_fed, fed_untracked

        if self.feeder is None:
            return
        reserve = getattr(source, "reserve_tracked_linear", None)
        if reserve is not None:
            reserve(sum(ref.tracker == "linear" for ref in self._tracked_refs()))
        fed: tuple[TicketRef, ...] = ()
        try:
            fed = tuple(getattr(self.feeder.feed_once(), "fed", ()))
        except Exception as exc:
            self.record_poll_exception("feeder", "-", exc)
        fresh_reader = getattr(source, "fresh_ticket", None)
        if fresh_reader is None:
            return
        with self._connect() as connection:
            untracked = fed_untracked(connection)
        refs = {(ref.repo.lower(), ref.ticket_id): ref for ref in fed}
        for repo, ticket_id, tracker, _ in untracked:
            refs.setdefault((repo, ticket_id), TicketRef(repo, ticket_id, tracker))
        for ref in refs.values():
            try:
                ticket = fresh_reader(ref)
            except Exception as exc:
                self.record_poll_exception(ref.repo, ref.ticket_id, exc)
                continue
            if ticket is None:
                continue
            if ticket.merged or ticket.closed or ticket.linear_closed:
                with self._connect() as connection:
                    close_fed(
                        connection, ref.repo, ref.ticket_id,
                        "merged before tracking" if ticket.merged else "closed before tracking",
                    )
                    if ticket.merged:
                        self._record_merged_source(connection, ref.repo, ref.ticket_id, ticket)
                        self._capture_upkeep(connection, ticket, ticket.current_head, merged=True)
                continue
            self._discover((ticket,), tracker=ref.tracker)

    def record_terminal(
        self,
        repo: str,
        ticket_id: str,
        state: str,
        ticket: TrackedTicket | None = None,
    ) -> None:
        """The poll saw a terminal ticket: for a merged PR, _enter_merged.

        ticket, when the source could build it, gets the orch:state/merged
        label, best effort: a failed write is a poll_errors row and never
        undoes the state.
        """
        if state not in ("merged", "handed-off", "done"):
            raise ValueError(f"{state!r} is not a completed terminal state")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            remember_repo(connection, repo)
            if state == "merged":
                entered = self._enter_merged(
                    connection,
                    repo,
                    ticket_id,
                    "observed",
                    merged_head=ticket.current_head if ticket is not None else None,
                    changed_lines=ticket.changed_lines if ticket is not None else None,
                    ticket=ticket,
                )
            else:
                entered = False
                write_workflow_state(
                    connection,
                    repo,
                    ticket_id,
                    state,
                    source="terminal",
                    at=self.queue.now(),
                    guard=_NOT_FINISHED,
                    insert={"gate_count": 0, "stuck": 0},
                )
            connection.commit()
        if not entered:
            return
        if self.log is not None:
            self.log(f"merged: {repo}#{ticket_id} (merge observed by the poll)")
        if ticket is None:
            return
        try:
            self._review_actions(ticket).set_state(ticket, "merged")
        except Exception as exc:
            self.record_poll_error(repo, ticket_id, f"merged-label:{type(exc).__name__}")

    def _cancel_queued_on_merge(
        self,
        connection: sqlite3.Connection,
        key: tuple[str, str],
        reason: str,
        keep_qa_head: str | None,
    ) -> None:
        queued = connection.execute(
            """
            SELECT id FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
              AND recipient != 'grok'
              AND (recipient != ? OR ? IS NULL OR head IS NOT ?)
            ORDER BY created_at, id
            """,
            (*key, QA_RECIPIENT, keep_qa_head, keep_qa_head),
        ).fetchall()
        for row in queued:
            self.queue.cancel(str(row["id"]), f"merged:{reason}", connection=connection)

    def _log_plan_calibration(
        self,
        connection: sqlite3.Connection,
        repo: str,
        ticket_id: str,
        head: str | None,
        changed_lines: int | None,
        finish: str,
    ) -> None:
        if self.log is None or head is None or not _is_full_sha(head):
            return
        row = connection.execute(
            "SELECT plan_estimate FROM ticket_state WHERE repo = ? AND ticket_id = ?",
            (repo.lower(), ticket_id),
        ).fetchone()
        estimate = row["plan_estimate"] if row is not None else None
        if estimate is None or estimate <= 0:
            return
        if changed_lines is None:
            row = connection.execute(
                """
                SELECT changed_lines FROM verdict_heads
                WHERE repo = ? AND ticket_id = ? AND head = ?
                  AND changed_lines IS NOT NULL
                ORDER BY posted_at DESC, comment_id DESC LIMIT 1
                """,
                (repo.lower(), ticket_id, head),
            ).fetchone()
            changed_lines = row["changed_lines"] if row is not None else None
        if changed_lines is None or changed_lines < 0:
            return
        self.log(
            f"plan-calibration: repo={repo} ticket={ticket_id} head={head} finish={finish} "
            f"estimate={estimate} actual={changed_lines} ratio={changed_lines / estimate:.4f}"
        )

    def _capture_upkeep(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, head: str | None, *, merged: bool,
    ) -> None:
        project = self.wake_routes.get(ticket.repo.lower())
        if project is not None and project.factory_ref and head is not None and _is_full_sha(head):
            verify_upkeep.capture_event(connection, ticket, head, merged=merged)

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
    ) -> bool:
        key = (repo.lower(), ticket_id)
        prior = connection.execute(
            "SELECT workflow_state, merged_head FROM ticket_state WHERE repo = ? AND ticket_id = ?",
            key,
        ).fetchone()
        if (
            prior is not None
            and prior["workflow_state"] == "merged"
            and prior["merged_head"] is not None
        ):
            keep_qa_head: str | None = str(prior["merged_head"])
        else:
            keep_qa_head = merged_head
        also = (
            {**SETTLE_CLEARS, "merged_head": keep_qa_head}
            if keep_qa_head is not None
            else SETTLE_CLEARS
        )
        insert: dict[str, object] = {"gate_count": 0, "stuck": 0}
        if keep_qa_head is not None:
            insert["merged_head"] = keep_qa_head
        write_workflow_state(
            connection,
            repo,
            ticket_id,
            "merged",
            source="enter-merged",
            at=self.queue.now(),
            also=also,
            insert=insert,
        )
        connection.execute(
            "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ?", key
        )
        if ticket is not None:
            self._capture_upkeep(connection, ticket, merged_head, merged=True)
        self._cancel_queued_on_merge(connection, key, reason, keep_qa_head)
        newly_merged = prior is None or prior["workflow_state"] != "merged"
        if newly_merged:
            self._record_merged_source(connection, repo, ticket_id, ticket)
            self.merged_this_poll.add(repo.lower())
            self._log_plan_calibration(
                connection, repo, ticket_id, merged_head, changed_lines, "merged"
            )
        return newly_merged

    def _record_merged_source(
        self,
        connection: sqlite3.Connection,
        repo: str,
        ticket_id: str,
        ticket: TrackedTicket | None,
    ) -> None:
        """Queue the merged ticket's source issue for the feeder to close.

        The source is the ticket's, else the one _title_pull recorded, else
        the feeder row's issue.
        """
        from lib.feeder.store import FEEDER_TABLE

        key = (repo.lower(), ticket_id)
        source = ticket.source_issue if ticket is not None else None
        pr_number = ticket.pr_number if ticket is not None else None
        if source is None:
            row = connection.execute(
                f"SELECT source, pr_number FROM {SOURCES_TABLE} WHERE repo = ? AND ticket_id = ?",
                key,
            ).fetchone()
            if row is None and _has_table(connection, FEEDER_TABLE):
                row = connection.execute(
                    f"SELECT '#' || issue, pr_number FROM {FEEDER_TABLE} "
                    "WHERE repo = ? AND ticket_id = ? AND tracker = 'github'",
                    key,
                ).fetchone()
            if row is not None:
                source, pr_number = row[0], pr_number or row[1]
        merged_sources.record(connection, repo, pr_number, source, self.queue.now())

    def _follow_current_pull(self, ticket: TrackedTicket) -> None:
        if ticket.pr_number is None:
            with self._connect() as connection:
                connection.execute(
                    f"UPDATE {SOURCES_TABLE} SET pr_number = NULL WHERE repo = ? AND ticket_id = ?",
                    (ticket.repo.lower(), ticket.ticket_id),
                )
            return
        new = ticket.pr_number
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT id, head, json_extract(detail, '$.pr_number') AS pr_number FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'
                  AND recipient != 'grok'
                  AND json_extract(detail, '$.pr_number') != ?
                ORDER BY created_at, id
                """,
                (ticket.repo.lower(), ticket.ticket_id, new),
            ).fetchall()
            for row in rows:
                if row["head"] is not None:
                    self.queue.cancel(
                        str(row["id"]),
                        f"rebound:{row['pr_number']}->{new}",
                        connection=connection,
                    )
                    connection.execute(
                        "UPDATE jobs SET dedupe_key = 'rebound:' || id || ':' || dedupe_key "
                        "WHERE id = ?",
                        (row["id"],),
                    )
                    continue
                connection.execute(
                    "UPDATE jobs SET detail = json_set(detail, '$.pr_number', ?, '$.post_to', ?) "
                    "WHERE id = ?",
                    (new, _post_to(new), row["id"]),
                )

    def _title_pull(self, ticket: TrackedTicket) -> None:
        """Record the ticket's source issue and, once per PR, prefix its title.

        Issue #115: the first time the poller sees an open PR, a title that
        does not start with the source (`#115: ` or `AUT-2284: `) is renamed.
        The rename is recorded, so a title a person edits later is left
        alone; a failed rename is retried on the next poll.
        """
        if ticket.source_issue is None or ticket.pr_number is None:
            return
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT pr_number, titled_at FROM {SOURCES_TABLE} "
                "WHERE repo = ? AND ticket_id = ?",
                key,
            ).fetchone()
            titled = (
                row is not None
                and row["pr_number"] == ticket.pr_number
                and row["titled_at"] is not None
            )
            connection.execute(
                f"""
                INSERT INTO {SOURCES_TABLE} (repo, ticket_id, source, pr_number, titled_at)
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(repo, ticket_id) DO UPDATE SET
                    source = excluded.source,
                    pr_number = excluded.pr_number,
                    titled_at = CASE
                        WHEN {SOURCES_TABLE}.pr_number = excluded.pr_number
                        THEN {SOURCES_TABLE}.titled_at
                    END
                """,
                (*key, ticket.source_issue, ticket.pr_number),
            )
        if titled or ticket.pr_title is None:
            return
        wanted = prefixed(ticket.source_issue, ticket.pr_title)[:TITLE_LIMIT]
        if wanted != ticket.pr_title:
            self._review_actions(ticket).set_title(ticket, wanted)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE {SOURCES_TABLE} SET titled_at = ? WHERE repo = ? AND ticket_id = ?",
                (self.queue.now(), *key),
            )

    def _discover(
        self,
        candidates: tuple[TrackedTicket, ...],
        *,
        tracker: str,
    ) -> None:
        for ticket in candidates:
            if ticket.factory.tickets != tracker or not self.ownership.ours_to_track(ticket.repo, ticket.ticket_id):
                continue
            for item in sorted(
                ticket.comments,
                key=lambda value: (value.created_at, value.id),
            ):
                try:
                    fields = parse_comment(item.body).as_dict()
                except HandoffError:
                    continue
                if not self._starts_tracking(ticket, item, fields):
                    continue
                with self._connect() as connection:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO tracked_tickets (
                            repo, ticket_id, tracker, tracked_at
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            ticket.repo.lower(),
                            ticket.ticket_id,
                            tracker,
                            self.queue.now(),
                        ),
                    )
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO ticket_state (
                            repo, ticket_id, gate_count, stuck, generation
                        ) VALUES (?, ?, 0, 0, 1)
                        """,
                        (ticket.repo.lower(), ticket.ticket_id),
                    )
                break

    def _starts_tracking(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> bool:
        """A trusted Grok brief, go or questions, or (ready_starts_review) the builder's ready.

        The ready path applies T2's own trust rule (factory.md's builder,
        role=builder, a trusted_logins author) and needs the ready head to
        name the PR head, so T2 can then queue the review in the same cycle.
        An unlabelled PR admitted through the issue #59 ready exception
        starts tracking only that way: its Grok handoff still needs the
        orch:state/ label.
        """
        if fields["kind"] in ("brief", "go", "questions"):
            if ticket.admitted_by_ready:
                return False
            return self._trusted(
                ticket,
                comment,
                fields,
                "grok-bot",
                role="orchestrator",
            )
        if fields["kind"] != "ready" or not ticket.ready_starts_review:
            return False
        return (
            self._trusted(
                ticket,
                comment,
                fields,
                f"{ticket.factory.builder_harness}-bot",
                role="builder",
            )
            and _matching_head(fields["head"], ticket.current_head) is not None
        )

    def _tracked_refs(
        self,
        now: float | None = None,
        closed: Callable[[tuple[TicketRef, ...]], Collection[tuple[str, str]]] | None = None,
    ) -> tuple[TicketRef, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT repo, ticket_id, tracker, workflow_state, stuck, replay,
                       unsettled, outbox, qa_open, read_at, pr_number
                FROM (
                    SELECT tracked.repo, tracked.ticket_id, tracked.tracker,
                           state.workflow_state, reads.read_at, sources.pr_number,
                           COALESCE(state.stuck, 0) AS stuck,
                           EXISTS (
                               SELECT 1
                               FROM ship_intents AS ship
                               LEFT JOIN handled_comments AS handled
                                 ON handled.repo = ship.repo
                                AND handled.ticket_id = ship.ticket_id
                                AND handled.comment_id = ship.comment_id
                               WHERE ship.repo = tracked.repo
                                 AND ship.ticket_id = tracked.ticket_id
                                 AND ship.status = 'completed'
                                 AND handled.comment_id IS NULL
                           ) AS replay,
                           EXISTS (
                               SELECT 1
                               FROM external_ship_intents AS external
                               WHERE external.repo = tracked.repo
                                 AND external.ticket_id = tracked.ticket_id
                                 AND external.settled = 0
                           ) AS unsettled,
                           EXISTS (
                               SELECT 1
                               FROM followup_filings AS filing
                               WHERE filing.repo = tracked.repo
                                 AND filing.ticket_id = tracked.ticket_id
                                 AND filing.status IN ('pending', 'filed')
                           ) OR EXISTS (
                               SELECT 1
                               FROM followup_wakes AS wake
                               WHERE wake.repo = LOWER(tracked.repo)
                                 AND wake.ticket_id = tracked.ticket_id
                           ) OR EXISTS (
                               SELECT 1
                               FROM auto_extra_comments AS notice
                               WHERE notice.repo = LOWER(tracked.repo)
                                 AND notice.ticket_id = tracked.ticket_id
                                 AND notice.status = 'pending'
                           ) OR EXISTS (
                               SELECT 1
                               FROM skipped_wakes AS skipped
                               WHERE skipped.repo = LOWER(tracked.repo)
                                 AND skipped.ticket_id = tracked.ticket_id
                                 AND skipped.status = 'pending'
                           ) AS outbox,
                           EXISTS (
                               SELECT 1
                               FROM qa_runs AS run
                               JOIN jobs AS job ON job.id = run.job_id
                               WHERE run.repo = LOWER(tracked.repo)
                                 AND run.ticket_id = tracked.ticket_id
                                 AND run.state IN ('queued', 'running')
                                 AND NOT (
                                     job.state = 'done'
                                     AND EXISTS (
                                         SELECT 1
                                         FROM handled_comments AS handled
                                         WHERE handled.repo = run.repo
                                           AND handled.ticket_id = run.ticket_id
                                           AND handled.comment_id = job.handoff_comment_id
                                     )
                                 )
                           ) AS qa_open
                    FROM tracked_tickets AS tracked
                    LEFT JOIN ticket_state AS state
                      ON state.repo = tracked.repo
                     AND state.ticket_id = tracked.ticket_id
                    LEFT JOIN ticket_reads AS reads
                      ON reads.repo = LOWER(tracked.repo)
                     AND reads.ticket_id = tracked.ticket_id
                    LEFT JOIN {SOURCES_TABLE} AS sources
                      ON sources.repo = LOWER(tracked.repo)
                     AND sources.ticket_id = tracked.ticket_id
                )
                WHERE COALESCE(workflow_state, '') != ?
                  AND (
                      workflow_state IS NULL
                      OR workflow_state NOT IN ('merged', 'done', 'abandoned')
                      OR (workflow_state = 'merged' AND (replay OR unsettled))
                      OR (workflow_state IN ('merged', 'done') AND qa_open)
                      OR outbox
                  )
                ORDER BY repo, ticket_id
                """,
                (HANDED_OFF_EXTERNALLY,),
            ).fetchall()
            held_back = held_repos(connection)
            blocked = ownership.Blocked(connection)
        rows = [
            row for row in rows
            if str(row["repo"]).lower() not in held_back
            and not blocked.unread(str(row["repo"]), str(row["ticket_id"]))
        ]
        refs: list[TicketRef] = []
        held: list[TicketRef] = []
        probed: list[TicketRef] = []
        first_reads: list[tuple[str, str, float]] = []
        for row in rows:
            state = row["workflow_state"]
            ref = TicketRef(
                repo=str(row["repo"]),
                ticket_id=str(row["ticket_id"]),
                tracker=str(row["tracker"]),
                allow_merged=state == "merged"
                or bool(row["outbox"])
                or (state == "done" and bool(row["qa_open"]))
                or (
                    state in ("handed-off", *WATCHED_STATES)
                    and bool(row["replay"])
                ),
                pr_number=row["pr_number"] if row["tracker"] == "linear" else None,
                read_at=row["read_at"],
            )
            catching_up = (
                bool(row["replay"]) or bool(row["unsettled"]) or bool(row["outbox"])
            )
            stopped = bool(row["stuck"]) or state in STOPPED_STATES
            if now is not None and stopped and not catching_up:
                read_at = row["read_at"]
                if read_at is None:
                    key = (ref.repo.lower(), ref.ticket_id)
                    read_at = _staggered_first_read(now, key)
                    first_reads.append((*key, read_at))
                probed.append(ref)
                if now - read_at < STOPPED_POLL_SECONDS:
                    held.append(ref)
                    continue
            refs.append(ref)
        shut = closed(tuple(probed)) if closed is not None else ()
        refs.extend(ref for ref in held if (ref.repo.lower(), ref.ticket_id) in shut)
        refs = [
            replace(ref, closed=True) if (ref.repo.lower(), ref.ticket_id) in shut else ref
            for ref in refs
        ]
        if first_reads:
            with self._connect() as connection:
                connection.executemany(
                    "INSERT OR IGNORE INTO ticket_reads VALUES (?, ?, ?)", first_reads
                )
        return tuple(refs)

    def active_job_tickets(self) -> frozenset[tuple[str, str]]:
        """(repo, ticket) pairs with a queued or running job, repo lowercased.

        Only the Linear webhook poller reads this: those tickets are reread
        in full every cycle (docs/SPEC.md section 7).
        """
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT repo, ticket_id
                FROM jobs
                WHERE state IN ('queued', 'running')
                """
            ).fetchall()
        return frozenset(
            (str(row["repo"]).lower(), str(row["ticket_id"])) for row in rows
        )

    def unpolled_linear_tickets(self) -> frozenset[str]:
        """Tracked Linear tickets that poll_once no longer reads.

        Merged, done or abandoned with nothing left to replay or settle
        (_tracked_refs); a handed-off ticket is still polled (#108). Only the Linear webhook poller reads this, to ack
        their dirty rows unread (docs/SPEC.md section 7).
        """
        polled = {
            ref.ticket_id for ref in self._tracked_refs() if ref.tracker == "linear"
        }
        return self._tracked_linear_ids() - polled

    def _tracked_github_ids(self) -> frozenset[tuple[str, str]]:
        """(repo, PR number) of every tracked GitHub ticket, repo lowercased."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT repo, ticket_id FROM tracked_tickets WHERE tracker = 'github'"
            ).fetchall()
        return frozenset(
            (str(row["repo"]).lower(), str(row["ticket_id"])) for row in rows
        )

    def _tracked_linear_ids(self) -> frozenset[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT ticket_id
                FROM tracked_tickets
                WHERE tracker = 'linear'
                """
            ).fetchall()
        return frozenset(str(row["ticket_id"]) for row in rows)
