"""Follow-up filings (issues #259, #492): record at T3/T4, then park and link once.

T3 and T4 record a pending row for a trusted verdict they accept whose
`[follow-up]` items fall from factory.md review.followup_from_round on, or
from round 1 under bootstrap or review.block_on: user-impact. The drain runs
after the comment pass and before a done wake. A PR's first row files an issue
with only the bootstrap backlog label or no labels. A later row adds its
findings as a comment on the PR's newest parked issue. It must be open, lack
the intake label and have no prior automatic closure by the stale sweep.
A row whose source issue is at follow_up.max_depth or deeper joins the repo's
newest backlog issue if that one is still open and parked, else it files a new
one with the backlog label. While the limit holds, no done wake names it, and
the wake for a verdict filed there names no issue at all.
Rows go pending -> filed (the issue holds the findings) -> commented (the PR
links it). Each tracker write first looks for its marker, so a crash between
a write and its status update never writes twice. A retry that finds no marker
on the issue it chose chooses again.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol, runtime_checkable

from lib.dispatch.helpers import _comment_link
from lib.dispatch.linear_inventory import SQLiteLinearOpenInventoryStore
from lib.dispatch.plan import (
    CYCLE_DEPTH,
    IssueDepths,
    RecoveredFiling,
    fed_issue,
    read_ancestry,
    source_issue_number,
    store_recorded_cycles,
    store_recovered_filings,
    trusted_github_logins,
)
from lib.dispatch.types import Comment, ForeignTicketError, ReviewActions, TrackedTicket
from lib.feeder_gates import Ref, github_ref
from lib.followups import (
    AutoCloseBodyLimitError,
    FollowupCandidateDecision,
    FollowupCloseOutcome,
    FollowupDeferred,
    FollowupFilingGroup,
    FollowupIssueComment,
    FollowupIssueSnapshot,
    FollowupSelection,
    FollowupSweepResult,
    FollowupSweepSchedule,
    OpenTicketRef,
    auto_close_comment,
    auto_close_marker,
    can_fit_auto_close_body_marker,
    can_reconcile_auto_close,
    comment_history_mismatch,
    could_be_auto_closed_by_factory,
    evaluate_followup_eligibility,
    evaluate_followup_issue_guards,
    find_auto_close_comment,
    followup_addition,
    followup_findings,
    followup_issue,
    followup_marker,
    followup_start,
    followups_active,
    incoming_dependency_refs,
    link_comment,
    link_marker,
    with_auto_close_body_marker,
)
from lib.handoff import parse_comment
from lib.orch_yml import Project
from lib.queue import SQLiteJobQueue
from lib.write_gate import WriteScopes


@dataclass(frozen=True)
class _CandidateCheck:
    decision: FollowupCandidateDecision
    comments: tuple[FollowupIssueComment, ...]


@runtime_checkable
class FollowupReadClient(Protocol):
    def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot: ...

    def list_followup_comments(
        self, repo: str, number: int
    ) -> Sequence[FollowupIssueComment]: ...

    def list_open_tickets(self, repo: str) -> Sequence[OpenTicketRef]: ...


@runtime_checkable
class FollowupWriteClient(Protocol):
    def post_issue_comment_once(
        self, repo: str, number: int, body: str, marker: str
    ) -> str: ...

    def close_issue(
        self,
        repo: str,
        number: int,
        comment: str | None,
        *,
        completed: bool = False,
        body: str | None = None,
    ) -> None: ...


def _resolve_writer(
    writer_for: Callable[[str], FollowupWriteClient | None] | FollowupWriteClient,
    repo: str,
) -> FollowupWriteClient | None:
    if isinstance(writer_for, FollowupWriteClient):
        return writer_for
    return writer_for(repo)


@runtime_checkable
class FollowupsPort(Protocol):
    @property
    def wake_routes(self) -> Mapping[str, Project]: ...

    @property
    def trusted_logins(self) -> Mapping[str, Mapping[str, frozenset[str]]]: ...

    @property
    def write_scope(self) -> WriteScopes: ...

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions: ...

    def record_poll_exception(
        self, repo: str, ticket_id: str, exc: BaseException, *, prefix: str = ""
    ) -> None: ...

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


def _project_uses_linear(project: Project) -> bool:
    if (
        project.linear_project_ids
        or project.linear_ready_for_review
        or project.linear_rework_states
    ):
        return True
    intake = project.intake
    if intake is None:
        return False
    return bool(
        intake.linear_state
        or intake.natural_linear_state
        or intake.linear_assignees
        or intake.base_branches
    )


def _collect_open_tickets(
    tickets: Iterable[OpenTicketRef],
    seen: dict[Ref, OpenTicketRef],
) -> None:
    for ticket in tickets:
        if (
            not isinstance(ticket, OpenTicketRef)
            or not isinstance(ticket.ref, Ref)
            or not isinstance(ticket.body, str)
        ):
            raise TypeError(
                "open ticket entries must be OpenTicketRef with Ref and str body"
            )
        normalized = Ref(ticket.ref.tracker, ticket.ref.repo.lower(), ticket.ref.key)
        if normalized in seen:
            raise ValueError(
                f"duplicate open ticket {normalized.tracker}:"
                f"{normalized.repo}#{normalized.key}"
            )
        seen[normalized] = OpenTicketRef(normalized, ticket.body)


def _inventory_inconsistency(
    snapshots: Sequence[tuple[FollowupFilingGroup, FollowupIssueSnapshot | FollowupDeferred]],
    open_tickets: Mapping[Ref, OpenTicketRef],
    repos_in_scope: Collection[str],
) -> tuple[str, str] | None:
    scoped_repos = {repo.lower() for repo in repos_in_scope}
    for group, item in snapshots:
        if not isinstance(item, FollowupIssueSnapshot):
            continue
        group_ref = github_ref(group.repo, group.issue_number)
        issue_ref = github_ref(item.repo, item.number)
        is_open = item.state.lower() == "open"
        listed_ref = (
            group_ref
            if group_ref in open_tickets
            else (issue_ref if issue_ref in open_tickets else None)
        )
        reason: str | None = None
        if listed_ref is not None:
            if not is_open:
                reason = "open ticket closed during pass"
            elif listed_ref == group_ref and issue_ref != group_ref:
                reason = "open ticket moved during pass"
            elif open_tickets[listed_ref].body != item.body:
                reason = "open ticket body changed during pass"
        elif is_open and issue_ref.repo in scoped_repos:
            reason = "open ticket missing from inventory"
        if reason is not None:
            ref = listed_ref or issue_ref
            label = f"{ref.repo}#{ref.key}"
            return f"{label}: {reason}", f"{reason} ({label})"
    return None


def _backlog_labels(raw: str) -> tuple[str, ...]:
    labels = json.loads(raw)
    # Before #492, pending rows could carry the intake label and "urgent".
    return tuple(labels) if len(labels) == 1 else ()


def _source_or_pr_number(connection: sqlite3.Connection, ticket: TrackedTicket) -> int:
    pr = int(ticket.pr_number or ticket.ticket_id)
    return source_issue_number(ticket) or fed_issue(connection, ticket.repo, pr) or pr


def _depth_limit(ticket: TrackedTicket) -> int | None:
    limit = ticket.factory.followup_max_depth
    return None if limit is None else min(limit, CYCLE_DEPTH)


class Followups:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        port: FollowupsPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.port = port

    def linear_inventory_store(self) -> SQLiteLinearOpenInventoryStore:
        return SQLiteLinearOpenInventoryStore(self.connect)

    def record(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        comment: Comment,
        round_number: int | None,
    ) -> None:
        if ticket.factory.tickets != "github" or round_number is None:
            return
        factory = ticket.factory
        start = followup_start(factory.followup_from_round, factory.block_on, factory.mode)
        if not followups_active(start, round_number):
            return
        findings = followup_findings(comment.body)
        if not findings:
            return
        pr = int(ticket.pr_number or ticket.ticket_id)
        verdict_url = _comment_link(comment)
        title, body = followup_issue(
            ticket.repo,
            pr,
            round_number,
            verdict_url,
            comment.id,
            findings,
            parse_comment(comment.body).as_dict().get("risk", ticket.risk),
        )
        addition = followup_addition(
            ticket.repo, pr, round_number, verdict_url, comment.id, findings
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO followup_filings (
                repo, ticket_id, comment_id, round, title, body, labels,
                status, created_at, addition, source_issue
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (
                ticket.repo.lower(),
                ticket.ticket_id,
                comment.id,
                round_number,
                title,
                body,
                json.dumps([factory.follow_up_backlog_label] if factory.mode == "bootstrap" else []),
                self.queue.now(),
                addition,
                _source_or_pr_number(connection, ticket),
            ),
        )

    def park(self, ticket: TrackedTicket) -> None:
        try:
            self._drain(ticket)
        except Exception as exc:
            self.port.record_poll_exception(ticket.repo, ticket.ticket_id, exc)
        self._send_done_wakes_once_parked(ticket)

    def hold_done_wake(
        self, ticket: TrackedTicket, comment: Comment, detail: dict[str, object]
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO followup_wakes (
                    repo, ticket_id, source_comment_id, head, timeout_seconds, detail
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket.repo.lower(),
                    ticket.ticket_id,
                    comment.id,
                    ticket.current_head,
                    ticket.job_timeout_minutes * 60,
                    json.dumps(detail),
                ),
            )
            connection.commit()

    def _send_done_wakes_once_parked(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            if connection.execute(
                """
                SELECT 1 FROM followup_filings
                WHERE repo = ? AND ticket_id = ? AND status = 'pending'
                """,
                key,
            ).fetchone() is not None:
                return
            wakes = connection.execute(
                """
                SELECT source_comment_id, head, timeout_seconds, detail
                FROM followup_wakes WHERE repo = ? AND ticket_id = ?
                """,
                key,
            ).fetchall()
        for wake in wakes:
            detail = json.loads(wake["detail"])
            parked = self._done_wake_issue(ticket, str(wake["source_comment_id"]))
            if parked is not None:
                detail["followup_issue"] = parked
            self.port.wake_grok_once(
                ticket,
                reason="done",
                source_comment_id=str(wake["source_comment_id"]),
                detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
                head=wake["head"],
            )
            with self.connect() as connection:
                connection.execute(
                    """
                    DELETE FROM followup_wakes
                    WHERE repo = ? AND ticket_id = ? AND source_comment_id = ?
                    """,
                    (*key, wake["source_comment_id"]),
                )
                connection.commit()

    def _drain(self, ticket: TrackedTicket) -> None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        limit = _depth_limit(ticket)
        with self.connect() as connection:
            if limit is not None:
                store_recorded_cycles(
                    connection, ticket.repo, ticket.ticket_id,
                    lambda *wanted: self.port._review_actions(ticket).issue_has_marker(*wanted),
                )
                connection.commit()
            rows = connection.execute(
                """
                SELECT comment_id, round, title, body, status,
                       issue_number, created_at, addition, labels,
                       source_issue, followup_depth, split_depth
                FROM followup_filings
                WHERE repo = ? AND ticket_id = ? AND status IN ('pending', 'filed')
                ORDER BY created_at, comment_id
                """,
                key,
            ).fetchall()
        if not rows:
            return
        actions = self.port._review_actions(ticket)
        for row in rows:
            comment_id = str(row["comment_id"])
            issue_number = row["issue_number"]
            if row["status"] == "pending":
                marker = followup_marker(comment_id)
                if issue_number is not None and not actions.issue_has_marker(ticket.repo, int(issue_number), marker):
                    issue_number = None  # it may have closed or left the park since it was chosen
                labels = _backlog_labels(row["labels"])
                over_limit = limit is not None and self._pending_depth(ticket, actions, row) >= limit
                if issue_number is None and over_limit:
                    labels = (ticket.factory.follow_up_backlog_label,)
                    self._set_labels(key, comment_id, labels)
                if issue_number is None and row["addition"] is not None:
                    issue_number = (
                        self._open_backlog_issue(ticket, actions)
                        if over_limit
                        else self._parked_issue(ticket, actions)
                    )
                    if issue_number is None:
                        self._drop_addition(key, comment_id)
                    else:
                        self._set_status(key, comment_id, "pending", issue_number)
                if issue_number is None:
                    issue_number = actions.file_issue(
                        ticket,
                        str(row["title"]),
                        str(row["body"]),
                        labels,
                        marker,
                        float(row["created_at"]),
                    )
                else:
                    actions.comment_on_issue_once(
                        ticket,
                        int(issue_number),
                        str(row["addition"]),
                        marker,
                    )
                self._set_status(key, comment_id, "filed", issue_number)
            actions.comment_once(
                ticket,
                link_comment(comment_id, int(issue_number), int(row["round"])),
                link_marker(comment_id),
            )
            self._set_status(key, comment_id, "commented", issue_number)

    def _pending_depth(self, ticket: TrackedTicket, actions: ReviewActions, row: sqlite3.Row) -> int:
        source, depth = row["source_issue"], row["followup_depth"]
        stored = depth is not None and row["split_depth"] is not None
        if source is None or str(source) == ticket.ticket_id:
            with self.connect() as connection:
                resolved = _source_or_pr_number(connection, ticket)
            stored = stored and resolved == source
            source = resolved
        if stored:
            return int(depth)
        depths = self._source_depths(ticket, actions, source)
        with self.connect() as connection:
            store_recovered_filings(connection, ticket.repo, (RecoveredFiling(ticket.ticket_id, source, depths),))
            connection.commit()
        return depths.followup_depth

    def _source_depths(self, ticket: TrackedTicket, actions: ReviewActions, source: int) -> IssueDepths:
        with self.connect() as connection:
            stored = connection.execute(
                """
                SELECT followup_depth, split_depth FROM followup_filings
                WHERE repo = ? AND ticket_id = ? AND source_issue = ?
                  AND followup_depth IS NOT NULL AND split_depth IS NOT NULL
                ORDER BY created_at, comment_id LIMIT 1
                """,
                (ticket.repo.lower(), ticket.ticket_id, source),
            ).fetchone()
            if stored is not None:
                return IssueDepths(*stored)
            trusted = trusted_github_logins(self.port.trusted_logins, self.port.wake_routes, ticket.repo)
            found = read_ancestry(
                connection, ticket.repo, source, actions.read_followup_issue, actions.issue_has_marker, trusted
            )
            store_recovered_filings(connection, ticket.repo, found.recovered)
            connection.commit()
            return found.depths

    def _set_labels(self, key: tuple[str, str], comment_id: str, labels: tuple[str, ...]) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE followup_filings SET labels = ? WHERE repo = ? AND ticket_id = ? AND comment_id = ?",
                (json.dumps(labels), *key, comment_id),
            )
            connection.commit()

    def _parked_issue(self, ticket: TrackedTicket, actions: ReviewActions) -> int | None:
        return self._usable_issue(ticket, actions, self._latest_promotable_issue(ticket, ("filed", "commented")))

    def _open_backlog_issue(self, ticket: TrackedTicket, actions: ReviewActions) -> int | None:
        with self.connect() as connection:
            number = connection.execute(
                """
                SELECT MAX(issue_number) FROM followup_filings
                WHERE repo = ? AND followup_depth >= ? AND status IN ('filed', 'commented')
                  AND issue_number != ? AND labels != '[]'
                """,
                (ticket.repo.lower(), _depth_limit(ticket), _source_or_pr_number(connection, ticket)),
            ).fetchone()[0]
        return self._usable_issue(ticket, actions, number, ticket.factory.follow_up_backlog_label)

    def _usable_issue(
        self, ticket: TrackedTicket, actions: ReviewActions, number: int | None, required_label: str | None = None
    ) -> int | None:
        if number is None:
            return None
        labels = actions.open_issue_labels(ticket, number)
        if labels is None or ticket.intake_label in labels:
            return None
        if required_label is not None and required_label.casefold() not in {label.casefold() for label in labels}:
            return None
        takers = self._takers(ticket.repo)
        if takers is not None and not all(
            name.lower() in takers for name in actions.read_followup_issue(ticket.repo, number).assignees
        ):
            return None  # somebody else has it now
        return number

    def _latest_promotable_issue(self, ticket: TrackedTicket, statuses: tuple[str, ...]) -> int | None:
        repo = ticket.repo.lower()
        marks = ", ".join("?" for _ in statuses)
        with self.connect() as connection:
            row = connection.execute(
                f"""
                SELECT issue_number FROM followup_filings
                WHERE repo = ? AND ticket_id = ? AND status IN ({marks})
                  AND issue_number NOT IN (
                    SELECT issue_number FROM followup_filings
                    WHERE repo = ? AND followup_depth >= ? AND issue_number IS NOT NULL
                  )
                ORDER BY created_at DESC, comment_id DESC LIMIT 1
                """,
                (repo, ticket.ticket_id, *statuses, repo, _depth_limit(ticket)),
            ).fetchone()
        return None if row is None else int(row["issue_number"])

    def _done_wake_issue(self, ticket: TrackedTicket, comment_id: str) -> int | None:
        """The issue to triage, or None when the verdict's own filing, else the PR's newest, is over the limit."""
        repo = ticket.repo.lower()
        with self.connect() as connection:
            filing = connection.execute(
                """
                SELECT issue_number IN (
                    SELECT issue_number FROM followup_filings
                    WHERE repo = ? AND followup_depth >= ? AND issue_number IS NOT NULL
                ) FROM followup_filings
                WHERE repo = ? AND ticket_id = ? AND status IN ('filed', 'commented', 'auto_closed')
                ORDER BY comment_id = ? DESC, created_at DESC, comment_id DESC LIMIT 1
                """,
                (repo, _depth_limit(ticket), repo, ticket.ticket_id, comment_id),
            ).fetchone()
        if filing is None or filing[0]:
            return None
        return self._latest_promotable_issue(ticket, ("filed", "commented", "auto_closed"))

    def _drop_addition(self, key: tuple[str, str], comment_id: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE followup_filings SET addition = NULL, issue_number = NULL
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (*key, comment_id),
            )
            connection.commit()

    def _set_status(
        self,
        key: tuple[str, str],
        comment_id: str,
        status: str,
        issue_number: int,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE followup_filings SET status = ?, issue_number = ?
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (status, issue_number, *key, comment_id),
            )
            connection.commit()

    def settled_groups(
        self,
    ) -> tuple[tuple[FollowupFilingGroup, ...], tuple[FollowupDeferred, ...]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT repo, ticket_id, comment_id, title, status,
                       issue_number, created_at, addition, labels
                FROM followup_filings
                WHERE status IN ('pending', 'filed', 'commented')
                ORDER BY repo, issue_number, created_at, comment_id
                """
            ).fetchall()
        by_issue: dict[tuple[str, int], list[sqlite3.Row]] = {}
        assigned_tickets: set[tuple[str, str]] = set()
        unassigned_tickets: set[tuple[str, str]] = set()
        for row in rows:
            repo = str(row["repo"]).lower()
            ticket_id = str(row["ticket_id"])
            issue_number = row["issue_number"]
            if issue_number is None:
                unassigned_tickets.add((repo, ticket_id))
            else:
                assigned_tickets.add((repo, ticket_id))
                by_issue.setdefault((repo, int(issue_number)), []).append(row)
        settled: list[FollowupFilingGroup] = []
        deferred: list[FollowupDeferred] = []
        for (repo, issue_number) in sorted(by_issue):
            group_rows = by_issue[(repo, issue_number)]
            ticket_ids = tuple(dict.fromkeys(str(row["ticket_id"]) for row in group_rows))
            has_unfinished_row = any(
                str(row["status"]) in ("pending", "filed") for row in group_rows
            )
            has_pending_unassigned = any(
                (repo, tid) in unassigned_tickets for tid in ticket_ids
            )
            if has_unfinished_row or has_pending_unassigned:
                deferred.append(
                    FollowupDeferred(
                        repo=repo,
                        issue_number=issue_number,
                        reason="unfinished-filing",
                        detail="follow-up filing has unfinished rows",
                    )
                )
                continue
            settled.append(
                FollowupFilingGroup(
                    repo=repo,
                    issue_number=issue_number,
                    ticket_ids=ticket_ids,
                    comment_ids=tuple(
                        dict.fromkeys(str(row["comment_id"]) for row in group_rows)
                    ),
                    titles=tuple(dict.fromkeys(str(row["title"]) for row in group_rows)),
                    labels=tuple(dict.fromkeys(
                        label for row in group_rows for label in _backlog_labels(row["labels"])
                    )),
                    additions=tuple(
                        (
                            str(row["comment_id"]),
                            None if row["addition"] is None else str(row["addition"]),
                        )
                        for row in group_rows
                    ),
                )
            )
        for repo, ticket_id in sorted(unassigned_tickets - assigned_tickets):
            deferred.append(
                FollowupDeferred(
                    repo=repo,
                    issue_number=None,
                    reason="unfinished-filing",
                    detail=f"ticket #{ticket_id} has unfinished follow-up filing",
                )
            )
        return tuple(settled), tuple(deferred)

    def check_candidate(
        self,
        group: FollowupFilingGroup,
        reader: FollowupReadClient,
        *,
        referenced_by_open: Collection[Ref],
        now: float,
        intake_label: str | None = None,
        intake_labels: Collection[str] = (),
        factory_logins: Collection[str] = (),
    ) -> FollowupCandidateDecision | FollowupDeferred:
        checked = self._check_candidate_with_comments(
            group,
            reader,
            referenced_by_open=referenced_by_open,
            now=now,
            intake_label=intake_label,
            intake_labels=intake_labels,
            factory_logins=factory_logins,
        )
        return checked if isinstance(checked, FollowupDeferred) else checked.decision

    def _check_candidate_with_comments(
        self,
        group: FollowupFilingGroup,
        reader: FollowupReadClient,
        *,
        referenced_by_open: Collection[Ref],
        now: float,
        intake_label: str | None = None,
        intake_labels: Collection[str] = (),
        factory_logins: Collection[str] = (),
        own_notice_comment_id: str | None = None,
    ) -> _CandidateCheck | FollowupDeferred:
        try:
            issue = reader.read_followup_issue(group.repo, group.issue_number)
        except Exception as exc:
            return FollowupDeferred(
                repo=group.repo,
                issue_number=group.issue_number,
                reason="read-error",
                detail=f"issue read failed: {type(exc).__name__}",
            )
        return self._evaluate_candidate_with_comments(
            group,
            issue,
            reader,
            referenced_by_open=referenced_by_open,
            now=now,
            intake_label=intake_label,
            intake_labels=intake_labels,
            factory_logins=factory_logins,
            own_notice_comment_id=own_notice_comment_id,
        )

    def _evaluate_candidate_snapshot(
        self,
        group: FollowupFilingGroup,
        issue: FollowupIssueSnapshot,
        reader: FollowupReadClient,
        *,
        referenced_by_open: Collection[Ref],
        now: float,
        intake_label: str | None = None,
        intake_labels: Collection[str] = (),
        factory_logins: Collection[str] = (),
    ) -> FollowupCandidateDecision | FollowupDeferred:
        checked = self._evaluate_candidate_with_comments(
            group,
            issue,
            reader,
            referenced_by_open=referenced_by_open,
            now=now,
            intake_label=intake_label,
            intake_labels=intake_labels,
            factory_logins=factory_logins,
        )
        return checked if isinstance(checked, FollowupDeferred) else checked.decision

    def _evaluate_candidate_with_comments(
        self,
        group: FollowupFilingGroup,
        issue: FollowupIssueSnapshot,
        reader: FollowupReadClient,
        *,
        referenced_by_open: Collection[Ref],
        now: float,
        intake_label: str | None = None,
        intake_labels: Collection[str] = (),
        factory_logins: Collection[str] = (),
        own_notice_comment_id: str | None = None,
    ) -> _CandidateCheck | FollowupDeferred:
        blocked = evaluate_followup_issue_guards(
            group,
            issue,
            referenced_by_open=referenced_by_open,
            now=now,
            intake_label=intake_label,
            intake_labels=intake_labels,
            takers=self._takers(group.repo),
        )
        if blocked is not None:
            return _CandidateCheck(decision=blocked, comments=())
        try:
            comments = tuple(reader.list_followup_comments(group.repo, group.issue_number))
        except Exception as exc:
            return FollowupDeferred(
                repo=group.repo,
                issue_number=group.issue_number,
                reason="read-error",
                detail=f"comment read failed: {type(exc).__name__}",
            )
        mismatch = comment_history_mismatch(issue, comments)
        if mismatch is not None:
            return FollowupDeferred(
                repo=group.repo,
                issue_number=group.issue_number,
                reason="read-error",
                detail=mismatch,
            )
        decision = evaluate_followup_eligibility(
            group,
            issue,
            comments,
            referenced_by_open=referenced_by_open,
            now=now,
            intake_label=intake_label,
            intake_labels=intake_labels,
            factory_logins=factory_logins,
            own_notice_comment_id=own_notice_comment_id,
        )
        if decision.reason == "notice-missing":
            return FollowupDeferred(
                repo=group.repo,
                issue_number=group.issue_number,
                reason="notice-missing",
                detail=f"auto-close notice {own_notice_comment_id} absent from final read",
            )
        return _CandidateCheck(decision=decision, comments=comments)

    def select_eligible_followups(
        self,
        reader: FollowupReadClient,
        *,
        now: float | None = None,
        scope_repos: Collection[str] | None = None,
        intake_labels: Mapping[str, str | Collection[str]] | None = None,
        factory_logins: Collection[str] = (),
        extra_open_tickets: Callable[..., Sequence[OpenTicketRef]] | None = None,
    ) -> FollowupSelection:
        current_time = self.queue.now() if now is None else now
        settled, unfinished = self.settled_groups()
        wake_routes = {
            repo.lower(): project for repo, project in self.port.wake_routes.items()
        }
        out_of_scope_preserved: tuple[FollowupCandidateDecision, ...] = ()
        if wake_routes:
            in_scope_settled = tuple(
                group for group in settled if group.repo.lower() in wake_routes
            )
            out_of_scope = tuple(
                group for group in settled if group.repo.lower() not in wake_routes
            )
            unfinished = tuple(
                item for item in unfinished if item.repo.lower() in wake_routes
            )
            out_of_scope_preserved = tuple(
                FollowupCandidateDecision(
                    group=group,
                    eligible=False,
                    reason="unconfigured-repo",
                    issue=None,
                )
                for group in out_of_scope
            )
            settled = in_scope_settled
        if not settled:
            return FollowupSelection(
                eligible=(),
                preserved=out_of_scope_preserved,
                deferred=unfinished,
                referenced_by_open=frozenset(),
            )
        linear_repos = sorted(
            repo for repo, project in wake_routes.items() if _project_uses_linear(project)
        )
        if linear_repos and extra_open_tickets is None:
            err = f"linear ({', '.join(linear_repos)}): open-ticket inventory not supplied"
            detail = f"dependency scope incomplete ({err})"
            return FollowupSelection(
                eligible=(),
                preserved=out_of_scope_preserved,
                deferred=(
                    *unfinished,
                    *(
                        FollowupDeferred(
                            repo=group.repo,
                            issue_number=group.issue_number,
                            reason="incomplete-scope",
                            detail=detail,
                        )
                        for group in settled
                    ),
                ),
                referenced_by_open=frozenset(),
                dependency_error=err,
            )
        extra_repos = () if scope_repos is None else (repo.lower() for repo in scope_repos)
        repos_in_scope = sorted(
            {*wake_routes.keys(), *extra_repos, *(group.repo.lower() for group in settled)}
        )
        open_tickets: dict[Ref, OpenTicketRef] = {}
        for repo in repos_in_scope:
            try:
                _collect_open_tickets(reader.list_open_tickets(repo), open_tickets)
            except Exception as exc:
                return self._dependency_read_failure(
                    settled, unfinished, repo, exc, preserved=out_of_scope_preserved
                )
        if extra_open_tickets is not None:
            try:
                owner = getattr(extra_open_tickets, "__self__", None)
                if (
                    owner is not None
                    and getattr(owner, "open_linear_tickets", None) == extra_open_tickets
                    and hasattr(owner, "linear_inventory_store")
                ):
                    extra = extra_open_tickets(store=self.linear_inventory_store())
                else:
                    extra = extra_open_tickets()
                _collect_open_tickets(extra, open_tickets)
            except Exception as exc:
                return self._dependency_read_failure(
                    settled,
                    unfinished,
                    "extra-open-tickets",
                    exc,
                    preserved=out_of_scope_preserved,
                )
        snapshots: list[tuple[FollowupFilingGroup, FollowupIssueSnapshot | FollowupDeferred]] = []
        for group in settled:
            try:
                issue = reader.read_followup_issue(group.repo, group.issue_number)
            except Exception as exc:
                snapshots.append(
                    (
                        group,
                        FollowupDeferred(
                            repo=group.repo,
                            issue_number=group.issue_number,
                            reason="read-error",
                            detail=f"issue read failed: {type(exc).__name__}",
                        ),
                    )
                )
                continue
            snapshots.append((group, issue))
        inconsistency = _inventory_inconsistency(snapshots, open_tickets, repos_in_scope)
        if inconsistency is not None:
            err, detail = inconsistency
            return self._dependency_failure(
                settled,
                unfinished,
                err=err,
                detail=detail,
                preserved=out_of_scope_preserved,
            )
        referenced = incoming_dependency_refs(open_tickets.values())
        label_map = {
            repo.lower(): label for repo, label in (intake_labels or {}).items()
        }
        eligible: list[FollowupCandidateDecision] = []
        preserved: list[FollowupCandidateDecision] = list(out_of_scope_preserved)
        deferred: list[FollowupDeferred] = list(unfinished)
        for group, item in snapshots:
            if isinstance(item, FollowupDeferred):
                deferred.append(item)
                continue
            resolved_intake_labels = self._intake_labels_for(group.repo, label_map, wake_routes)
            outcome = self._evaluate_candidate_snapshot(
                group,
                item,
                reader,
                referenced_by_open=referenced,
                now=current_time,
                intake_labels=resolved_intake_labels,
                factory_logins=factory_logins,
            )
            if isinstance(outcome, FollowupDeferred):
                deferred.append(outcome)
            elif outcome.eligible:
                eligible.append(outcome)
            else:
                preserved.append(outcome)
        return FollowupSelection(
            eligible=tuple(eligible),
            preserved=tuple(preserved),
            deferred=tuple(deferred),
            referenced_by_open=referenced,
        )

    @staticmethod
    def _intake_labels_for(
        repo: str,
        label_map: Mapping[str, str | Collection[str]],
        wake_routes: Mapping[str, Project],
    ) -> tuple[str, ...]:
        key = repo.lower()
        labels: list[str] = []
        configured = label_map.get(key)
        if isinstance(configured, str):
            if configured.strip():
                labels.append(configured.strip())
        elif configured is not None:
            for item in configured:
                if item and item.strip():
                    labels.append(item.strip())
        project = wake_routes.get(key)
        if project is not None and project.intake is not None:
            for candidate in (project.intake.label, project.intake.natural_label):
                if candidate and candidate.strip():
                    labels.append(candidate.strip())
        return tuple(dict.fromkeys(labels))

    @staticmethod
    def _dependency_failure(
        settled: tuple[FollowupFilingGroup, ...],
        unfinished: tuple[FollowupDeferred, ...],
        *,
        err: str,
        detail: str,
        preserved: tuple[FollowupCandidateDecision, ...] = (),
    ) -> FollowupSelection:
        return FollowupSelection(
            eligible=(),
            preserved=preserved,
            deferred=(
                *unfinished,
                *(
                    FollowupDeferred(
                        repo=group.repo,
                        issue_number=group.issue_number,
                        reason="read-error",
                        detail=detail,
                    )
                    for group in settled
                ),
            ),
            referenced_by_open=frozenset(),
            dependency_error=err,
        )

    @classmethod
    def _dependency_read_failure(
        cls,
        settled: tuple[FollowupFilingGroup, ...],
        unfinished: tuple[FollowupDeferred, ...],
        scope_label: str,
        exc: Exception,
        *,
        preserved: tuple[FollowupCandidateDecision, ...] = (),
    ) -> FollowupSelection:
        return cls._dependency_failure(
            settled,
            unfinished,
            err=f"{scope_label}: {type(exc).__name__}",
            detail=f"dependency read failed ({scope_label}): {type(exc).__name__}",
            preserved=preserved,
        )

    def _takers(self, repo: str) -> frozenset[str] | None:
        project = next((found for name, found in self.port.wake_routes.items() if name.lower() == repo.lower()), None)
        return project.github_takers if project is not None and project.shared_repo else None

    def sweep_schedule(self) -> FollowupSweepSchedule:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT last_completed_at, retry_at, failures
                FROM followup_sweep_state
                WHERE id = 1
                """
            ).fetchone()
        if row is None:
            return FollowupSweepSchedule()
        return FollowupSweepSchedule(
            last_completed_at=(
                None if row["last_completed_at"] is None else float(row["last_completed_at"])
            ),
            retry_at=None if row["retry_at"] is None else float(row["retry_at"]),
            failures=int(row["failures"]),
        )

    def _save_sweep_schedule(self, schedule: FollowupSweepSchedule) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO followup_sweep_state (id, last_completed_at, retry_at, failures)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_completed_at = excluded.last_completed_at,
                    retry_at = excluded.retry_at,
                    failures = excluded.failures
                """,
                (schedule.last_completed_at, schedule.retry_at, schedule.failures),
            )
            connection.commit()

    @staticmethod
    def _group_has_unfinished(
        connection: sqlite3.Connection, group: FollowupFilingGroup
    ) -> bool:
        repo = group.repo.lower()
        if (
            connection.execute(
                """
                SELECT 1 FROM followup_filings
                WHERE lower(repo) = ? AND issue_number = ? AND status IN ('pending', 'filed')
                LIMIT 1
                """,
                (repo, group.issue_number),
            ).fetchone()
            is not None
        ):
            return True
        if not group.ticket_ids:
            return False
        marks = ", ".join("?" for _ in group.ticket_ids)
        return (
            connection.execute(
                f"""
                SELECT 1 FROM followup_filings
                WHERE lower(repo) = ? AND ticket_id IN ({marks})
                  AND issue_number IS NULL AND status IN ('pending', 'filed')
                LIMIT 1
                """,
                (repo, *group.ticket_ids),
            ).fetchone()
            is not None
        )

    def _is_group_settled(self, group: FollowupFilingGroup) -> bool:
        with self.connect() as connection:
            if self._group_has_unfinished(connection, group):
                return False
            return (
                connection.execute(
                    """
                    SELECT 1 FROM followup_filings
                    WHERE lower(repo) = ? AND issue_number = ? AND status = 'commented'
                    LIMIT 1
                    """,
                    (group.repo.lower(), group.issue_number),
                ).fetchone()
                is not None
            )

    def _mark_auto_closed(self, group: FollowupFilingGroup) -> int | None:
        repo = group.repo.lower()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if self._group_has_unfinished(connection, group):
                    connection.rollback()
                    return None
                cursor = connection.execute(
                    """
                    UPDATE followup_filings
                    SET status = 'auto_closed'
                    WHERE lower(repo) = ? AND issue_number = ? AND status = 'commented'
                    """,
                    (repo, group.issue_number),
                )
                connection.commit()
                return cursor.rowcount
            except BaseException:
                connection.rollback()
                raise

    def _reconcile_closed(
        self,
        decision: FollowupCandidateDecision,
        reader: FollowupReadClient,
        *,
        factory_logins: Collection[str] = (),
    ) -> FollowupCloseOutcome | FollowupCandidateDecision | FollowupDeferred:
        group = decision.group
        issue = decision.issue
        if issue is None or not could_be_auto_closed_by_factory(group, issue):
            return decision
        try:
            comments = reader.list_followup_comments(group.repo, group.issue_number)
        except Exception as exc:
            return FollowupDeferred(
                repo=group.repo,
                issue_number=group.issue_number,
                reason="read-error",
                detail=f"comment read failed: {type(exc).__name__}",
            )
        mismatch = comment_history_mismatch(issue, comments)
        if mismatch is not None:
            return FollowupDeferred(
                repo=group.repo,
                issue_number=group.issue_number,
                reason="read-error",
                detail=mismatch,
            )
        if not can_reconcile_auto_close(
            group,
            issue,
            comments,
            factory_logins=factory_logins,
        ):
            return decision
        updated = self._mark_auto_closed(group)
        if updated is None:
            return FollowupDeferred(
                repo=group.repo,
                issue_number=group.issue_number,
                reason="unfinished-filing",
                detail="follow-up filing has unfinished rows",
            )
        return FollowupCloseOutcome(group.repo, group.issue_number, "reconciled", updated)

    def sweep_if_due(
        self,
        reader: FollowupReadClient,
        writer_for: Callable[[str], FollowupWriteClient | None] | FollowupWriteClient,
        *,
        now: float | None = None,
        scope_repos: Collection[str] | None = None,
        intake_labels: Mapping[str, str | Collection[str]] | None = None,
        factory_logins: Collection[str] = (),
        extra_open_tickets: Callable[..., Sequence[OpenTicketRef]] | None = None,
    ) -> FollowupSweepResult:
        started_at = self.queue.now() if now is None else now
        schedule = self.sweep_schedule()
        if not schedule.is_due(started_at):
            return FollowupSweepResult(ran=False, complete=True)
        result = self.sweep(
            reader,
            writer_for,
            now=now,
            scope_repos=scope_repos,
            intake_labels=intake_labels,
            factory_logins=factory_logins,
            extra_open_tickets=extra_open_tickets,
        )
        finished_at = max(started_at, self.queue.now()) if now is None else now
        next_schedule = (
            schedule.on_complete(finished_at)
            if result.complete
            else schedule.on_incomplete(finished_at)
        )
        self._save_sweep_schedule(next_schedule)
        return result

    def sweep(
        self,
        reader: FollowupReadClient,
        writer_for: Callable[[str], FollowupWriteClient | None] | FollowupWriteClient,
        *,
        now: float | None = None,
        scope_repos: Collection[str] | None = None,
        intake_labels: Mapping[str, str | Collection[str]] | None = None,
        factory_logins: Collection[str] = (),
        extra_open_tickets: Callable[..., Sequence[OpenTicketRef]] | None = None,
    ) -> FollowupSweepResult:
        current_time = self.queue.now() if now is None else now
        selection = self.select_eligible_followups(
            reader,
            now=now,
            scope_repos=scope_repos,
            intake_labels=intake_labels,
            factory_logins=factory_logins,
            extra_open_tickets=extra_open_tickets,
        )
        if selection.dependency_error is not None:
            return FollowupSweepResult(
                ran=True,
                preserved=selection.preserved,
                deferred=selection.deferred,
                dependency_error=selection.dependency_error,
                complete=False,
            )
        wake_routes = {
            repo.lower(): project for repo, project in self.port.wake_routes.items()
        }
        label_map = {
            repo.lower(): label for repo, label in (intake_labels or {}).items()
        }
        closed: list[FollowupCloseOutcome] = []
        reconciled: list[FollowupCloseOutcome] = []
        preserved: list[FollowupCandidateDecision] = []
        deferred: list[FollowupDeferred] = list(selection.deferred)

        def record_reconciled(decision: FollowupCandidateDecision) -> None:
            outcome = self._reconcile_closed(
                decision,
                reader,
                factory_logins=factory_logins,
            )
            if isinstance(outcome, FollowupCloseOutcome):
                reconciled.append(outcome)
            elif isinstance(outcome, FollowupDeferred):
                deferred.append(outcome)
            else:
                preserved.append(outcome)

        def record_unfinished(group: FollowupFilingGroup) -> None:
            deferred.append(
                FollowupDeferred(
                    repo=group.repo,
                    issue_number=group.issue_number,
                    reason="unfinished-filing",
                    detail="follow-up filing has unfinished rows",
                )
            )

        def record_write_error(group: FollowupFilingGroup, exc: Exception) -> None:
            self.port.record_poll_exception(
                group.repo, str(group.issue_number), exc, prefix="followup-sweep: "
            )
            deferred.append(
                FollowupDeferred(
                    repo=group.repo,
                    issue_number=group.issue_number,
                    reason="write-error",
                    detail=f"close failed: {type(exc).__name__}",
                )
            )

        for decision in selection.preserved:
            if decision.issue is not None and could_be_auto_closed_by_factory(
                decision.group, decision.issue
            ):
                record_reconciled(decision)
            else:
                preserved.append(decision)

        for decision in selection.eligible:
            group = decision.group
            writer = _resolve_writer(writer_for, group.repo)
            if writer is None:
                deferred.append(
                    FollowupDeferred(
                        repo=group.repo,
                        issue_number=group.issue_number,
                        reason="no-writer",
                        detail=f"no writer configured for {group.repo}",
                    )
                )
                continue
            resolved_intake_labels = self._intake_labels_for(
                group.repo, label_map, wake_routes
            )
            fresh = self._check_candidate_with_comments(
                group,
                reader,
                referenced_by_open=selection.referenced_by_open,
                now=current_time if now is not None else self.queue.now(),
                intake_labels=resolved_intake_labels,
                factory_logins=factory_logins,
            )
            if isinstance(fresh, FollowupDeferred):
                deferred.append(fresh)
                continue
            if not fresh.decision.eligible:
                if fresh.decision.issue is not None and could_be_auto_closed_by_factory(
                    group, fresh.decision.issue
                ):
                    record_reconciled(fresh.decision)
                else:
                    preserved.append(fresh.decision)
                continue
            if not self._is_group_settled(group):
                record_unfinished(group)
                continue
            assert fresh.decision.issue is not None
            existing_notice = find_auto_close_comment(
                fresh.comments,
                group,
                fresh.decision.issue,
                factory_logins=factory_logins,
            )
            if existing_notice is None:
                if not can_fit_auto_close_body_marker(
                    fresh.decision.issue.body, group.repo, group.issue_number
                ):
                    preserved.append(
                        FollowupCandidateDecision(
                            group=group,
                            eligible=False,
                            reason="body-too-large",
                            issue=fresh.decision.issue,
                        )
                    )
                    continue
                try:
                    with self.port.write_scope(group.repo, ours=True):
                        posted_comment_id = writer.post_issue_comment_once(
                            group.repo,
                            group.issue_number,
                            auto_close_comment(group.repo, group.issue_number),
                            auto_close_marker(group.repo, group.issue_number),
                        )
                except ForeignTicketError:
                    preserved.append(replace(fresh.decision, eligible=False, reason="assigned-elsewhere"))
                    continue
                except Exception as exc:
                    record_write_error(group, exc)
                    continue
                if not isinstance(posted_comment_id, str) or not posted_comment_id.strip():
                    deferred.append(
                        FollowupDeferred(
                            repo=group.repo,
                            issue_number=group.issue_number,
                            reason="notice-missing",
                            detail="auto-close notice comment id missing from writer",
                        )
                    )
                    continue
                post_notice = self._check_candidate_with_comments(
                    group,
                    reader,
                    referenced_by_open=selection.referenced_by_open,
                    now=current_time if now is not None else self.queue.now(),
                    intake_labels=resolved_intake_labels,
                    factory_logins=factory_logins,
                    own_notice_comment_id=posted_comment_id,
                )
                if isinstance(post_notice, FollowupDeferred):
                    deferred.append(post_notice)
                    continue
                if not post_notice.decision.eligible:
                    if (
                        post_notice.decision.issue is not None
                        and could_be_auto_closed_by_factory(
                            group, post_notice.decision.issue
                        )
                    ):
                        record_reconciled(post_notice.decision)
                    else:
                        preserved.append(post_notice.decision)
                    continue
                assert post_notice.decision.issue is not None
                latest_issue = post_notice.decision.issue
                latest_comments = post_notice.comments
                notice_comment_id = posted_comment_id
            else:
                if not existing_notice.id.strip():
                    deferred.append(
                        FollowupDeferred(
                            repo=group.repo,
                            issue_number=group.issue_number,
                            reason="notice-missing",
                            detail="existing auto-close notice has no comment id",
                        )
                    )
                    continue
                latest_issue = fresh.decision.issue
                latest_comments = fresh.comments
                notice_comment_id = existing_notice.id
            if not self._is_group_settled(group):
                record_unfinished(group)
                continue
            try:
                confirmed_issue = reader.read_followup_issue(group.repo, group.issue_number)
            except Exception as exc:
                deferred.append(
                    FollowupDeferred(
                        repo=group.repo,
                        issue_number=group.issue_number,
                        reason="read-error",
                        detail=f"issue read failed: {type(exc).__name__}",
                    )
                )
                continue
            blocked = evaluate_followup_issue_guards(
                group,
                confirmed_issue,
                referenced_by_open=selection.referenced_by_open,
                now=current_time if now is not None else self.queue.now(),
                intake_labels=resolved_intake_labels,
                takers=self._takers(group.repo),
            )
            if blocked is not None:
                if could_be_auto_closed_by_factory(group, confirmed_issue):
                    record_reconciled(blocked)
                else:
                    preserved.append(blocked)
                continue
            mismatch = comment_history_mismatch(confirmed_issue, latest_comments)
            if mismatch is not None:
                deferred.append(
                    FollowupDeferred(
                        repo=group.repo,
                        issue_number=group.issue_number,
                        reason="read-error",
                        detail=mismatch,
                    )
                )
                continue
            if confirmed_issue.body != latest_issue.body:
                deferred.append(
                    FollowupDeferred(
                        repo=group.repo,
                        issue_number=group.issue_number,
                        reason="body-changed",
                        detail="issue body changed before close",
                    )
                )
                continue
            try:
                closed_body = with_auto_close_body_marker(
                    confirmed_issue.body, group.repo, group.issue_number, notice_comment_id
                )
            except AutoCloseBodyLimitError:
                preserved.append(
                    FollowupCandidateDecision(
                        group=group,
                        eligible=False,
                        reason="body-too-large",
                        issue=confirmed_issue,
                    )
                )
                continue
            except ValueError:
                deferred.append(
                    FollowupDeferred(
                        repo=group.repo,
                        issue_number=group.issue_number,
                        reason="notice-missing",
                        detail="auto-close notice comment id is invalid",
                    )
                )
                continue
            try:
                with self.port.write_scope(group.repo, ours=True):
                    writer.close_issue(group.repo, group.issue_number, None, body=closed_body)
            except ForeignTicketError:
                preserved.append(replace(fresh.decision, eligible=False, reason="assigned-elsewhere"))
                continue
            except Exception as exc:
                record_write_error(group, exc)
                continue
            updated = self._mark_auto_closed(group)
            if updated is None:
                record_unfinished(group)
            else:
                closed.append(
                    FollowupCloseOutcome(group.repo, group.issue_number, "closed", updated)
                )

        complete = selection.dependency_error is None and not deferred
        return FollowupSweepResult(
            ran=True,
            closed=tuple(closed),
            reconciled=tuple(reconciled),
            preserved=tuple(preserved),
            deferred=tuple(deferred),
            dependency_error=selection.dependency_error,
            complete=complete,
        )
