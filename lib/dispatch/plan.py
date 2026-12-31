"""Plan-step handling (T_plan)."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import sqlite3
import sys
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol, runtime_checkable

from lib import job_detail
from lib.dispatch.bookkeeping import LockLedger, locked_write
from lib.dispatch.constants import PAUSE_CLEARS, SIZE_APPROVAL_STALE
from lib.dispatch.helpers import (
    _comment_link,
    _planner_harness,
    _round_number,
    _scope,
    _stored_plan_mode,
    _ticket_block,
    plan_mode_of as plan_mode_of,
    plan_slot_for as plan_slot_for,
    step_lineage,
)
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import (
    AlreadyMergedShip,
    Comment,
    RetryableStateError,
    ReviewActions,
    TrackedTicket,
)
from lib.factory_md import effective_estimate, padded_estimate, padding_text
from lib.feeder_gates import FILE_PATH, Ref, github_ref, matches_at_or_under, parse_gate_lines, path_matches, path_tokens
from lib.followups import (
    SPLIT_DEPENDS_WORST,
    SplitPart,
    _split_write_set,
    _ungated,
    approved_design_refs,
    followup_marker,
    followup_parent,
    missing_qa_parts,
    parked_followup_pr,
    parked_on_issues,
    plan_breakdown,
    proposed_split,
    slice_sections,
    split_comment,
    split_dependencies,
    split_issue,
    split_journeys,
    split_limit_comment,
    split_limit_marker,
    split_link_marker,
    split_marker,
    split_parent,
    split_parts,
    unapproved_design_refs,
)
from lib.handoff import HandoffError, parse_comment, plan_deletions, plan_estimate
from lib.journeys import Journey, QaCheck, QaPlan, qa_plan
from lib.pr_title import SOURCES_TABLE
from lib.queue import STOPPED_BY_APPROVER, Job, JobRequest, SQLiteJobQueue

if TYPE_CHECKING:
    from lib.evidence.criteria import CriteriaEvidence
    from lib.feeder.template import IntakeTemplate
    from lib.orch_yml import Project
    from lib.split_coverage import Claim


_SPLIT_COHORT_LABEL = "factory:v2"


def _split_issue_number(ticket: TrackedTicket) -> str:
    return (ticket.source_issue or ticket.ticket_id).removeprefix("#")


@dataclass(frozen=True)
class SplitAncestor:
    parent_issue: int
    parent_pr: int


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _recorded_split(connection: sqlite3.Connection, repo: str, issue: int) -> SplitAncestor | None:
    if not _table_exists(connection, "split_lineage"):
        return None
    row = connection.execute(
        "SELECT parent_issue, parent_pr FROM split_lineage WHERE repo = ? AND child_issue = ?",
        (repo.lower(), issue),
    ).fetchone()
    return None if row is None else SplitAncestor(*row)


def read_split_ancestors(connection: sqlite3.Connection, repo: str, issue: int) -> tuple[SplitAncestor, ...]:
    ancestors: list[SplitAncestor] = []
    seen = {issue}
    while (ancestor := _recorded_split(connection, repo, issue)) and ancestor.parent_issue not in seen:
        ancestors.append(ancestor)
        issue = ancestor.parent_issue
        seen.add(issue)
    return tuple(ancestors)


CYCLE_DEPTH = 1_000_000


@dataclass(frozen=True)
class IssueDepths:
    followup_depth: int
    split_depth: int


_CYCLE = IssueDepths(CYCLE_DEPTH, CYCLE_DEPTH)


def trusted_github_logins(
    trusted_logins: Mapping[str, Collection[str]], wake_routes: Mapping[str, Project], repo: str
) -> frozenset[str]:
    project = wake_routes.get(repo.lower())
    intake_trusted = project.intake.trusted if project is not None and project.intake is not None else None
    return frozenset(login.lower() for login in (*trusted_logins.get("github", ()), *(intake_trusted or ())))


class WrittenIssue(Protocol):
    @property
    def title(self) -> str: ...

    @property
    def body(self) -> str: ...

    @property
    def author(self) -> str | None: ...


HasMarker = Callable[[str, int, str], bool]  # whether an issue in a repo has the factory's comment with this marker


@dataclass(frozen=True)
class _Filing:
    ticket_id: str
    source_issue: int | None
    depths: IssueDepths | None  # source_issue's stored depths, None when they are missing or not its own


@dataclass(frozen=True)
class RecoveredFiling:
    """The source issue of a PR's followup_filings rows, with the depths its ancestry gives."""

    ticket_id: str
    source_issue: int
    depths: IssueDepths


@dataclass(frozen=True)
class IssueAncestry:
    depths: IssueDepths
    split_from: tuple[int, ...]  # ancestors reached through splits alone, nearest first
    recovered: tuple[RecoveredFiling, ...]


def fed_issue(connection: sqlite3.Connection, repo: str, pr: int | str) -> int | None:
    if not _table_exists(connection, "feeder_items"):
        return None
    row = connection.execute(
        "SELECT CAST(issue AS INTEGER) FROM feeder_items WHERE repo = ? AND pr_number = ? AND tracker = 'github'",
        (repo.lower(), str(pr)),
    ).fetchone()
    return None if row is None else row[0]


def _recorded_filings(
    connection: sqlite3.Connection, repo: str, issue: int, has_marker: HasMarker
) -> tuple[_Filing, ...]:
    """Every PR source filed into issue: several PRs can share one backlog issue.

    A pending row names the issue its comment was meant for, so it counts only once has_marker finds it there.
    """
    if not _table_exists(connection, "followup_filings"):
        return ()
    rows = connection.execute(
        """
        SELECT ticket_id, source_issue, followup_depth, split_depth, status, comment_id FROM followup_filings
        WHERE repo = ? AND issue_number = ?
        ORDER BY status = 'pending', COALESCE(followup_depth, -1) DESC, source_issue IS NULL,
                 created_at DESC, comment_id DESC
        """,
        (repo.lower(), issue),
    ).fetchall()
    filings: dict[tuple[str, int | None], _Filing] = {}
    for ticket_id, source, followup_depth, split_depth, status, comment_id in rows:
        depths = None if followup_depth is None or split_depth is None else IssueDepths(followup_depth, split_depth)
        if source is None or str(source) == ticket_id:  # the PR's own number stands in for an unknown source
            fed = fed_issue(connection, repo, ticket_id)
            if fed is not None:
                source, depths = fed, None
        known = filings.get((ticket_id, source))
        if status == "pending" and (known is not None or not has_marker(repo, issue, followup_marker(comment_id))):
            continue
        if known is None or known.depths is None:
            filings[ticket_id, source] = _Filing(ticket_id, source, depths)
    return tuple(filings.values())


def _trusted_parked_pr(source: WrittenIssue, trusted: Collection[str]) -> int | None:
    if (source.author or "").lower() not in trusted:
        return None
    return parked_followup_pr(source.title, source.body)


@dataclass(frozen=True)
class _Edge:
    kind: Literal["parked", "split", "follows"]
    parent: int | None
    filing: _Filing | None = None


def _recorded_edges(
    connection: sqlite3.Connection, repo: str, issue: int, has_marker: HasMarker
) -> tuple[_Edge, ...]:
    if filings := _recorded_filings(connection, repo, issue, has_marker):
        return tuple(_Edge("parked", filing.source_issue, filing) for filing in filings)
    if (recorded := _recorded_split(connection, repo, issue)) is not None:
        return (_Edge("split", recorded.parent_issue),)
    return ()


def _parent_edges(
    connection: sqlite3.Connection,
    repo: str,
    issue: int,
    read_issue: Callable[[str, int], WrittenIssue],
    has_marker: HasMarker,
    trusted: Collection[str],
) -> tuple[_Edge, ...]:
    if recorded := _recorded_edges(connection, repo, issue, has_marker):
        return recorded
    source = read_issue(repo, issue)
    body = source.body if (source.author or "").lower() in trusted else ""
    split, follows = split_parent(body), followup_parent(body)
    if split is not None or follows is not None:  # both, when the body kept its parent's own line
        return (
            *((_Edge("split", split),) if split is not None else ()),
            *((_Edge("follows", follows),) if follows is not None else ()),
        )
    if (pr := _trusted_parked_pr(source, trusted)) is not None:
        return (_Edge("parked", fed_issue(connection, repo, pr)),)
    for number in parked_on_issues(body):
        if (
            _recorded_filings(connection, repo, number, has_marker)
            or _trusted_parked_pr(read_issue(repo, number), trusted) is not None
        ):
            return (_Edge("follows", number),)
    return ()


def read_ancestry(
    connection: sqlite3.Connection,
    repo: str,
    issue: int,
    read_issue: Callable[[str, int], WrittenIssue],
    has_marker: HasMarker,
    trusted: Collection[str],
    split_cap: int | None = None,
) -> IssueAncestry:
    """Count over every parent of issue. Each depth is the most edges of its kind on any one path up.

    With split_cap, the walk stops at a path with that many splits, and the depths are then
    lower bounds. A failed read is raised unless a cycle or the cap is proven without it.
    """
    enough = CYCLE_DEPTH if split_cap is None else min(split_cap, CYCLE_DEPTH)
    edges: dict[int, tuple[_Edge, ...]] = {}
    unread: list[Exception] = []

    def delivered(repo: str, number: int, marker: str) -> bool:
        try:
            return has_marker(repo, number, marker)
        except Exception as error:
            unread.append(error)
            return False

    stack = [(issue, 0)]
    while stack:
        number, splits = stack.pop()
        if number in edges:
            continue
        try:
            edges[number] = _parent_edges(connection, repo, number, read_issue, delivered, trusted)
        except Exception as error:
            unread.append(error)
            edges[number] = ()
        for edge in reversed(edges[number]):
            stored = edge.filing.depths if edge.filing is not None else None
            above = splits + (edge.kind == "split")
            proven = above + (stored.split_depth if stored is not None else 0)
            if split_cap is not None and proven >= enough:
                return IssueAncestry(IssueDepths(0, proven), (), ())
            if edge.parent is not None and stored is None:
                stack.append((edge.parent, above))

    depths = _count_depths(_with_recorded_ancestors(connection, repo, edges, delivered))
    if unread and depths[issue].split_depth < enough:
        raise unread[0]
    split_from: list[int] = []
    number = issue
    while len(edges[number]) == 1 and edges[number][0].kind == "split":
        parent = edges[number][0].parent
        if parent is None or parent == issue or parent in split_from:
            break
        split_from.append(parent)
        number = parent
    recovered = tuple(
        RecoveredFiling(edge.filing.ticket_id, edge.parent, depths[edge.parent])
        for above in edges.values()
        for edge in above
        if edge.filing is not None and edge.filing.depths is None and edge.parent is not None
    )
    return IssueAncestry(depths[issue], tuple(split_from), () if unread else recovered)


def _with_recorded_ancestors(
    connection: sqlite3.Connection, repo: str, edges: Mapping[int, tuple[_Edge, ...]], has_marker: HasMarker
) -> dict[int, tuple[_Edge, ...]]:
    """edges, and the recorded edges above each parent they lack, which can close a cycle past stored depths."""
    found = dict(edges)
    stack = [edge.parent for above in edges.values() for edge in above]
    while stack:
        number = stack.pop()
        if number is not None and number not in found:
            found[number] = _recorded_edges(connection, repo, number, has_marker)
            stack.extend(edge.parent for edge in found[number])
    return found


def _count_depths(edges: Mapping[int, tuple[_Edge, ...]]) -> dict[int, IssueDepths]:
    """The depths of each issue in edges, _CYCLE for one whose ancestry has a cycle."""
    order = TopologicalSorter(
        {number: [edge.parent for edge in above if edge.parent is not None] for number, above in edges.items()}
    )
    with suppress(CycleError):  # the sorter still yields every issue that reaches no cycle
        order.prepare()
    depths = dict.fromkeys(edges, _CYCLE)
    while ready := order.get_ready():
        for number in ready:
            if number in edges:
                depths[number] = _most_edges(edges, depths, number)
        order.done(*ready)
    return depths


def _most_edges(
    edges: Mapping[int, tuple[_Edge, ...]], depths: Mapping[int, IssueDepths], number: int
) -> IssueDepths:
    followups = splits = 0
    for edge in edges[number]:
        above, promoted = IssueDepths(0, 0), False
        if edge.filing is not None and edge.filing.depths is not None:
            above = edge.filing.depths
        elif edge.parent is not None:
            above = depths[edge.parent]
            # a promotion's parent may also be parked: count that edge once
            promoted = edge.kind == "follows" and any(up.kind == "parked" for up in edges[edge.parent])
        followups = max(followups, above.followup_depth + (edge.kind != "split" and not promoted))
        splits = max(splits, above.split_depth + (edge.kind == "split"))
    return IssueDepths(min(followups, CYCLE_DEPTH), min(splits, CYCLE_DEPTH))


def store_recovered_filings(
    connection: sqlite3.Connection, repo: str, recovered: Iterable[RecoveredFiling]
) -> None:
    """Save the depths on each of the PR's rows that lacks them or was stored for the PR's own number."""
    connection.executemany(
        """
        UPDATE followup_filings SET source_issue = ?, followup_depth = ?, split_depth = ?
        WHERE repo = ? AND ticket_id = ?
          AND (source_issue IS NULL OR CAST(source_issue AS TEXT) = ticket_id
               OR (source_issue = ? AND (followup_depth IS NULL OR split_depth IS NULL)))
        """,
        [
            (
                row.source_issue, row.depths.followup_depth, row.depths.split_depth,
                repo.lower(), row.ticket_id, row.source_issue,
            )
            for row in recovered
        ],
    )


def store_recorded_cycles(connection: sqlite3.Connection, repo: str, ticket_id: str, has_marker: HasMarker) -> None:
    """Replace the PR's stored depths once recorded edges put their source issue in a cycle."""
    sources = connection.execute(
        "SELECT DISTINCT source_issue FROM followup_filings "
        "WHERE repo = ? AND ticket_id = ? AND source_issue IS NOT NULL AND followup_depth < ?",
        (repo.lower(), ticket_id, CYCLE_DEPTH),
    ).fetchall()

    def in_cycle(source: int) -> bool:
        edges = {source: _recorded_edges(connection, repo, source, has_marker)}
        return _count_depths(_with_recorded_ancestors(connection, repo, edges, has_marker))[source] == _CYCLE

    cycles = [source for (source,) in sources if in_cycle(source)]  # comments are read before the write lock
    connection.executemany(
        "UPDATE followup_filings SET followup_depth = ?, split_depth = ? "
        "WHERE repo = ? AND ticket_id = ? AND source_issue = ?",
        [(CYCLE_DEPTH, CYCLE_DEPTH, repo.lower(), ticket_id, source) for source in cycles],
    )


def pending_split_plans(connection: sqlite3.Connection, repo: str) -> frozenset[str]:
    """Plan comment ids of repo's auto-splits that have not finished filing."""
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {"ticket_state", "plan_events"} <= tables:
        return frozenset()
    return frozenset(
        str(comment_id)
        for (comment_id,) in connection.execute(
            """
            SELECT state.plan_check_comment_id
            FROM ticket_state AS state
            JOIN plan_events AS event
              ON event.repo = state.repo AND event.ticket_id = state.ticket_id
             AND event.comment_id = state.plan_check_comment_id
            WHERE state.repo = ? AND state.workflow_state = 'plan-check'
              AND state.paused_plan_text IS NOT NULL AND event.outcome = 'auto-split'
            """,
            (repo.lower(),),
        )
    )


class ParkedLinearPlan(NamedTuple):
    plan_comment_id: str
    plan_text: str
    generation: int


def parked_linear_plan(connection: sqlite3.Connection, ticket: TrackedTicket) -> ParkedLinearPlan | None:
    if ticket.factory.tickets != "linear":
        return None
    if not _table_exists(connection, "ticket_state") or not _table_exists(connection, "plan_events"):
        return None
    row = connection.execute(
        """
        SELECT paused_question_id, paused_plan_text, paused_generation
        FROM ticket_state AS state
        JOIN plan_events AS event
          ON event.repo = state.repo AND event.ticket_id = state.ticket_id
         AND event.comment_id = state.paused_question_id
        WHERE state.repo = ? AND state.ticket_id = ? AND state.workflow_state = 'waiting-max'
          AND COALESCE(state.stuck, 0) = 0 AND event.outcome = 'waiting-max-size'
          AND paused_plan_text IS NOT NULL AND paused_generation IS NOT NULL
        """,
        (ticket.repo.lower(), ticket.ticket_id),
    ).fetchone()
    return None if row is None else ParkedLinearPlan(*row)


SplitBasisRefusal = Literal["not-parked", "superseded", "active-work"]
DecisionClaim = Literal["claimed", "partial", "competing-decision"] | SplitBasisRefusal
DecisionCompletion = Literal["done", "not-claimed", "not-owned", "unauthorized"] | SplitBasisRefusal


class CompletedLinearSplit(NamedTuple):
    plan_comment_id: str
    fingerprint: str
    decided_by: str
    decision_id: str
    created_at: float


def _ensure_split_decisions(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS linear_split_decisions (
            repo TEXT NOT NULL, ticket_id TEXT NOT NULL, plan_comment_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, decided_by TEXT NOT NULL, decision_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('claimed', 'partial', 'done')),
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY (repo, ticket_id, plan_comment_id)
        )
        """
    )


def _split_decision_fingerprint(connection: sqlite3.Connection, key: tuple[str, str, str]) -> str | None:
    if not _table_exists(connection, "linear_split_decisions"):
        return None
    row = connection.execute(
        "SELECT fingerprint FROM linear_split_decisions WHERE repo = ? AND ticket_id = ? AND plan_comment_id = ?",
        key,
    ).fetchone()
    return None if row is None else row[0]


def _newest_plan_comment(connection: sqlite3.Connection, key: tuple[str, str]) -> str | None:
    row = connection.execute(
        """
        SELECT comment_id FROM plan_events
        WHERE repo = ? AND ticket_id = ? AND outcome != ?
        ORDER BY rowid DESC LIMIT 1
        """,
        (*key, SIZE_APPROVAL_STALE),
    ).fetchone()
    return None if row is None else row[0]


def _split_work_active(connection: sqlite3.Connection, key: tuple[str, str]) -> bool:
    from lib.dispatch.retry import _cancelled_slot_held

    active = connection.execute(
        """
        SELECT 1 FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND recipient != 'grok'
          AND state IN ('queued', 'running')
        LIMIT 1
        """,
        key,
    ).fetchone()
    return active is not None or _cancelled_slot_held(connection, key, harness_only=True)


def _split_basis_refusal(
    connection: sqlite3.Connection, ticket: TrackedTicket, plan_comment_id: str,
) -> SplitBasisRefusal | None:
    key = (ticket.repo.lower(), ticket.ticket_id)
    parked = parked_linear_plan(connection, ticket)
    if parked is None or parked.plan_comment_id != plan_comment_id:
        return "not-parked"
    if _newest_plan_comment(connection, key) != plan_comment_id:
        return "superseded"
    return "active-work" if _split_work_active(connection, key) else None


def claim_linear_split_decision(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    *,
    plan_comment_id: str,
    fingerprint: str,
    decided_by: str,
    decision_id: str,
    now: float,
) -> DecisionClaim:
    from lib.wait_brief import immediate

    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("expected a 64-character lowercase hex fingerprint")
    plan_key = (ticket.repo.lower(), ticket.ticket_id, plan_comment_id)
    with immediate(connection):
        if (refusal := _split_basis_refusal(connection, ticket, plan_comment_id)) is not None:
            return refusal
        prior = _split_decision_fingerprint(connection, plan_key)
        if prior is not None:
            if prior != fingerprint:
                return "competing-decision"
            connection.execute(
                """
                UPDATE linear_split_decisions SET state = 'partial', updated_at = ?
                WHERE repo = ? AND ticket_id = ? AND plan_comment_id = ?
                """,
                (now, *plan_key),
            )
            return "partial"
        _ensure_split_decisions(connection)
        connection.execute(
            """
            INSERT INTO linear_split_decisions (
                repo, ticket_id, plan_comment_id, fingerprint, decided_by, decision_id, state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'claimed', ?, ?)
            """,
            (*plan_key, fingerprint, decided_by, decision_id, now, now),
        )
        return "claimed"


def _advance_split_decision(
    connection: sqlite3.Connection,
    key: tuple[str, str, str],
    fingerprint: str,
    state: Literal["partial", "done"],
    now: float,
    *,
    decision_id: str | None = None,
) -> bool:
    if not _table_exists(connection, "linear_split_decisions"):
        return False
    query = """
        UPDATE linear_split_decisions SET state = ?, updated_at = ?
        WHERE repo = ? AND ticket_id = ? AND plan_comment_id = ? AND fingerprint = ?
          AND state IN ('claimed', 'partial')
    """
    params: list[object] = [state, now, *key, fingerprint]
    if decision_id is not None:
        query += " AND decision_id = ?"
        params.append(decision_id)
    return connection.execute(query, params).rowcount == 1


def mark_linear_split_partial(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    *,
    plan_comment_id: str,
    fingerprint: str,
    now: float,
    decision_id: str | None = None,
) -> bool:
    from lib.wait_brief import immediate

    plan_key = (ticket.repo.lower(), ticket.ticket_id, plan_comment_id)
    with immediate(connection):
        return _advance_split_decision(connection, plan_key, fingerprint, "partial", now, decision_id=decision_id)


def _close_queued_jobs(connection: sqlite3.Connection, key: tuple[str, str], now: float) -> None:
    from lib.job_state import record_job_event

    queued = connection.execute(
        "SELECT id FROM jobs WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued' ORDER BY created_at, id",
        key,
    ).fetchall()
    for (job_id,) in queued:
        connection.execute(
            """
            UPDATE jobs SET state = 'failed', failure_handled = 1, finished_at = ?, last_activity_at = ?
            WHERE id = ?
            """,
            (now, now, job_id),
        )
        record_job_event(connection, job_id, "abandoned", "the Linear plan was split; nothing more starts for it", now)


def complete_linear_split_decision(
    connection: sqlite3.Connection,
    ticket: TrackedTicket,
    *,
    plan_comment_id: str,
    fingerprint: str,
    now: float,
    shared_repo: bool = False,
    shared_owner: str | None = None,
    decision_id: str | None = None,
    check_authority: Callable[[sqlite3.Connection, str], Literal["unauthorized", "not-owned"] | None] | None = None,
) -> DecisionCompletion:
    from lib.wait_brief import immediate

    key = (ticket.repo.lower(), ticket.ticket_id)
    row_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        with immediate(connection):
            if (refusal := _split_basis_refusal(connection, ticket, plan_comment_id)) is not None:
                return refusal
            if check_authority is not None:
                row = None
                if _table_exists(connection, "linear_split_decisions"):
                    query = """
                        SELECT decided_by FROM linear_split_decisions
                        WHERE repo = ? AND ticket_id = ? AND plan_comment_id = ? AND fingerprint = ?
                          AND state IN ('claimed', 'partial')
                    """
                    params: list[object] = [*key, plan_comment_id, fingerprint]
                    if decision_id is not None:
                        query += " AND decision_id = ?"
                        params.append(decision_id)
                    row = connection.execute(query, params).fetchone()
                if row is None:
                    return "not-claimed"
                if (auth_refusal := check_authority(connection, str(row[0]))) is not None:
                    return auth_refusal
            elif shared_repo:
                from lib.write_gate import WriteScope, refusal as ownership_refusal

                if ownership_refusal(connection, shared_owner, WriteScope(ticket.repo, ticket.ticket_id)) is not None:
                    return "not-owned"
            if not _advance_split_decision(
                connection, (*key, plan_comment_id), fingerprint, "done", now, decision_id=decision_id,
            ):
                return "not-claimed"
            if not write_workflow_state(
                connection, *key, "abandoned", source="plan-linear-split", at=now,
                guard="workflow_state = 'waiting-max' AND paused_question_id = ? AND COALESCE(stuck, 0) = 0",
                guard_args=(plan_comment_id,), also=PAUSE_CLEARS,
            ):
                raise RuntimeError(f"{ticket.repo}#{ticket.ticket_id} left the parked plan during completion")
            _close_queued_jobs(connection, key, now)
            return "done"
    finally:
        connection.row_factory = row_factory


def completed_linear_split_decision(
    connection: sqlite3.Connection, ticket: TrackedTicket,
) -> CompletedLinearSplit | None:
    if ticket.factory.tickets != "linear" or not all(
        _table_exists(connection, table) for table in ("ticket_state", "plan_events", "linear_split_decisions")
    ):
        return None
    key = (ticket.repo.lower(), ticket.ticket_id)
    row = connection.execute(
        """
        SELECT plan_comment_id, fingerprint, decided_by, decision_id, decision.created_at
        FROM linear_split_decisions AS decision
        JOIN ticket_state AS state ON state.repo = decision.repo AND state.ticket_id = decision.ticket_id
        WHERE decision.repo = ? AND decision.ticket_id = ? AND plan_comment_id = ?
          AND decision.state = 'done' AND state.workflow_state = 'abandoned'
        """,
        (*key, _newest_plan_comment(connection, key)),
    ).fetchone()
    return None if row is None else CompletedLinearSplit(*row)


def source_issue_number(ticket: TrackedTicket) -> int | None:
    if not ticket.source_issue:
        return None
    raw = ticket.source_issue.removeprefix("#")
    if not raw.isdigit():
        return None
    number = int(raw)
    return number if number >= 1 else None


def _split_child_labels(
    intake_label: str,
    parent_labels: Collection[str],
    priority_labels: Sequence[str],
) -> tuple[str, ...]:
    labels: list[str] = []
    seen: set[str] = set()

    def add(label: str) -> None:
        key = label.casefold()
        if label and key not in seen:
            seen.add(key)
            labels.append(label)

    add(intake_label)
    present = {label.casefold() for label in parent_labels}
    for priority in priority_labels:
        if priority.casefold() in present:
            add(priority)
            break
    if _SPLIT_COHORT_LABEL.casefold() in present:
        add(_SPLIT_COHORT_LABEL)
    return tuple(labels)


_URL = re.compile(r"https?://\S+")
_PATH_TOKEN = re.compile(r"[\w.@*?/+~-]+")
_LOW_RISK_ROOTS = ("tests", "docs")


def _is_path(token: str) -> bool:
    bare = token.rstrip(".?")
    return bool(
        "/" in token
        or re.search(r"[*?]", bare)
        or FILE_PATH.fullmatch(bare)
        or re.match(r"\.[A-Za-z]", token)
    )


def _named_paths(text: str) -> list[str]:
    return [token for token in _PATH_TOKEN.findall(_URL.sub(" ", text)) if _is_path(token)]


def _low_risk_path(path: str, hold_paths: Collection[str]) -> bool:
    if ".." in path:
        return False
    path = posixpath.normpath(path.rstrip("."))
    if path.split("/", 1)[0] not in _LOW_RISK_ROOTS:
        return False
    wildcard = re.search(r"[*?]", path)
    if wildcard:
        path = path[: path.rindex("/", 0, wildcard.start())]
    return not matches_at_or_under(hold_paths, f"{path}/")


def _split_child_risk(parent_risk: str, part: SplitPart, hold_paths: Collection[str]) -> str:
    if part.risk == "high":
        return "high"
    if parent_risk == "low":
        return "low"
    prose = _URL.sub(" ", " ".join((part.title, part.scope, *part.criteria)))
    paths = [*_named_paths(prose), *path_tokens(prose), *(part.touches or ())]
    if parent_risk == "high" and paths and all(_low_risk_path(path, hold_paths) for path in paths):
        return "low"
    return "high"


def _parent_risk(ticket: TrackedTicket, parent_labels: Collection[str] = ()) -> str:
    if ticket.risk == "high":
        return "high"
    from lib.feeder import parse_intake

    if parse_intake(_parent_body(ticket) or "", parent_labels).risk == "high":
        return "high"
    return ticket.risk


def _child_risk(
    ticket: TrackedTicket,
    part: SplitPart,
    parent_labels: Collection[str] = (),
) -> str:
    hold = ticket.factory.hold
    return _split_child_risk(
        _parent_risk(ticket, parent_labels),
        part,
        hold.paths if hold is not None else (),
    )


def _parent_journeys(ticket: TrackedTicket) -> tuple[Journey, ...]:
    from lib.feeder import parse_intake

    return parse_intake(_parent_body(ticket) or "", ()).journeys


def _parent_qa_paths(
    ticket: TrackedTicket,
    parent_journeys: tuple[Journey, ...],
    parent_qa: QaPlan | None,
) -> tuple[str, ...]:
    qa = ticket.factory.qa
    if qa is None or not qa.verify or not qa.paths or not parent_journeys:
        return ()
    if parent_qa is not None and parent_qa.checks:
        return qa.paths
    from lib.feeder import parse_intake

    return qa.paths if parse_intake(_parent_body(ticket) or "", ()).qa_criteria else ()


def _parent_design_refs(ticket: TrackedTicket) -> tuple[str, ...]:
    from lib.brief.qa import design_ref_ok
    from lib.feeder import parse_intake
    from lib.feeder.template import parse_brief_design_refs

    if ticket.issue_body is not None:
        raw = parse_intake(ticket.issue_body, ()).design_refs
    elif ticket.brief_comment is not None:
        raw = parse_brief_design_refs(ticket.brief_comment.body)
    else:
        return ()
    return approved_design_refs(ref for ref in raw if design_ref_ok(ref))


@dataclass(frozen=True)
class _ParentContract:
    goal: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    touches: frozenset[str]
    sections: tuple[tuple[str, str], ...]
    conflicts: frozenset[Ref]


def _parent_body(ticket: TrackedTicket) -> str | None:
    if ticket.issue_body is None and ticket.brief_comment is not None:
        return _ticket_block(ticket.brief_comment.body)
    return ticket.issue_body


def _refresh_split_ticket(ticket: TrackedTicket) -> TrackedTicket:
    if ticket.read_issue_body is None:
        return ticket
    body = ticket.read_issue_body()
    if body is None:
        raise RetryableStateError(
            f"could not read source issue body for {ticket.repo}#{ticket.ticket_id}"
        )
    return replace(ticket, issue_body=body, read_issue_body=None)


def _parent_contract(ticket: TrackedTicket) -> _ParentContract:
    from lib.feeder import parse_intake

    body = _parent_body(ticket) or ""
    parent = parse_intake(body, ())
    gates = parse_gate_lines(body, ticket.repo)
    own_refs = {github_ref(ticket.repo, _split_issue_number(ticket)), github_ref(ticket.repo, ticket.ticket_id)}
    return _ParentContract(
        goal=parent.goal,
        out_of_scope=parent.out_of_scope,
        touches=gates.touches,
        sections=slice_sections(body),
        conflicts=gates.conflicts_with - own_refs,
    )


def _render_split_child(
    ticket: TrackedTicket,
    *,
    contract: _ParentContract,
    plan_url: str,
    comment_id: str,
    number: int,
    part: SplitPart,
    depends_on: tuple[int, ...],
    journeys: tuple[Journey, ...],
    design_refs: tuple[str, ...],
    parent_labels: Collection[str] = (),
) -> tuple[str, str]:
    return split_issue(
        _split_issue_number(ticket),
        plan_url,
        comment_id,
        number,
        part,
        _child_risk(ticket, part, parent_labels),
        depends_on,
        journeys,
        design_refs,
        goal=contract.goal,
        out_of_scope=contract.out_of_scope,
        touches=contract.touches,
        sections=contract.sections,
        conflicts=tuple(ref.label(ticket.repo) for ref in sorted(contract.conflicts, key=Ref.sort_key)),
    )


_ABBREV = re.compile(r"\b(?:e\.g|i\.e)\.$", re.IGNORECASE)
_END_PUNCT = re.compile(r"[\w`\"'\u201d\u2019\u00bb)\]}][.!?]$")
_HTML_OPEN_TAG = re.compile(
    r"<(?P<tag>[A-Za-z][A-Za-z0-9-]*)(?:\s+(?:[^<>\"']|\"[^\"]*\"|'[^']*')*)?(?P<self>/)?>"
)
_HTML_CLOSE_TAG = re.compile(r"</(?P<tag>[A-Za-z][A-Za-z0-9-]*)\s*>")
_LITERAL_HTML_TAGS = frozenset({"code", "kbd", "samp", "q", "pre", "var"})
_FORMATTING_HTML_TAGS = frozenset(
    {
        "a",
        "abbr",
        "b",
        "blockquote",
        "cite",
        "del",
        "em",
        "i",
        "ins",
        "mark",
        "s",
        "small",
        "span",
        "strong",
        "sub",
        "sup",
        "u",
    }
)
_VOID_HTML_TAGS = frozenset({"br", "hr", "img", "input", "link", "meta"})
_KNOWN_HTML_TAGS = _LITERAL_HTML_TAGS | _FORMATTING_HTML_TAGS
_INNER_SENTENCE_BREAK = re.compile(r"[.!?][\"'\u201d\u2019\u00bb)\]}]*\s")
_YEAR_OR_DECADE = re.compile(r"\d{2}[sS]?")
_NEWLINE = re.compile(r"\r\n?|\n")
_QUOTE_CLOSE = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019", "\u00ab": "\u00bb"}
_ASYMMETRIC_QUOTE_CLOSERS = frozenset({"\u201d", "\u2019", "\u00bb"})
_BRACKET_CLOSE = {"(": ")", "[": "]", "{": "}"}
_BRACKET_CLOSERS = frozenset(_BRACKET_CLOSE.values())
_OPEN_BEFORE = frozenset("([{\u201c\u2018\u00ab\"'")
_SENTENCE_START_OPEN = _OPEN_BEFORE | frozenset("*_~")
_POSSESSIVE_PREV = frozenset("sSxXzZ")


class _AmbiguousSpanError(Exception):
    pass


def _run_end(text: str, pos: int, ch: str) -> int:
    n = len(text)
    while pos < n and text[pos] == ch:
        pos += 1
    return pos


def _find_code_end(text: str, start: int) -> int | None:
    tick_end = _run_end(text, start, "`")
    width = tick_end - start
    j = tick_end
    n = len(text)
    while j < n:
        if text[j] == "`":
            end = _run_end(text, j, "`")
            if end - j == width:
                return end
            j = end
        else:
            j += 1
    return None


def _find_html_span(text: str, start: int, *, strict: bool) -> tuple[int, bool, int, int] | None:
    match = _HTML_OPEN_TAG.match(text, start)
    if match is None:
        return None
    tag = match.group("tag").casefold()
    is_literal = tag in _LITERAL_HTML_TAGS
    if match.group("self") is not None or tag in _VOID_HTML_TAGS:
        return match.end(), is_literal, match.end(), match.end()
    j = match.end()
    n = len(text)
    depth = 1
    while j < n:
        lt = text.find("<", j)
        if lt == -1:
            break
        close_match = _HTML_CLOSE_TAG.match(text, lt)
        if close_match is not None and close_match.group("tag").casefold() == tag:
            depth -= 1
            if depth == 0:
                return close_match.end(), is_literal, match.end(), lt
            j = close_match.end()
            continue
        if not is_literal:
            open_match = _HTML_OPEN_TAG.match(text, lt)
            if (
                open_match is not None
                and open_match.group("self") is None
                and open_match.group("tag").casefold() == tag
            ):
                depth += 1
                j = open_match.end()
                continue
        j = lt + 1
    if strict and tag in _KNOWN_HTML_TAGS:
        raise _AmbiguousSpanError("unclosed html tag")
    return None


def _is_intra_word_apostrophe(text: str, pos: int) -> bool:
    return (
        text[pos] in ("'", "\u2019")
        and pos > 0
        and text[pos - 1].isalnum()
        and pos + 1 < len(text)
        and text[pos + 1].isalnum()
    )


def _is_leading_apostrophe(text: str, pos: int) -> bool:
    return (
        text[pos] in ("'", "\u2019")
        and (pos == 0 or text[pos - 1].isspace() or text[pos - 1] in _OPEN_BEFORE)
        and pos + 1 < len(text)
        and text[pos + 1].isalnum()
    )


def _is_top_level_possessive(text: str, pos: int) -> bool:
    if text[pos] not in ("'", "\u2019") or pos == 0:
        return False
    if text[pos - 1] not in _POSSESSIVE_PREV:
        return False
    n = len(text)
    if pos + 1 >= n or not text[pos + 1].isspace():
        return False
    k = pos + 1
    while k < n and text[k].isspace():
        k += 1
    return k < n and text[k].isalpha()


def _is_inch_mark(text: str, pos: int) -> bool:
    return (
        text[pos] == '"'
        and pos > 0
        and text[pos - 1].isdigit()
        and (pos + 1 >= len(text) or not text[pos + 1].isalnum())
    )


def _is_nested_straight_opener(text: str, pos: int, ch: str) -> bool:
    n = len(text)
    if (
        text[pos] != ch
        or pos == 0
        or not (text[pos - 1].isspace() or text[pos - 1] in "([{")
        or pos + 1 >= n
        or text[pos + 1].isspace()
    ):
        return False
    if ch == "'" and text[pos + 1].isdigit():
        return False
    if text[pos + 1] not in ".,;:!?)]}\"'":
        return True
    return pos + 2 < n and text[pos + 2] == ch


def _digit_single_quote_end(text: str, pos: int) -> int | None:
    n = len(text)
    if text[pos] != "'" or pos + 1 >= n or not text[pos + 1].isdigit():
        return None
    k = pos + 1
    while k < n and text[k].isalnum():
        k += 1
    if k < n and text[k] == "'" and (k + 1 >= n or not text[k + 1].isalnum()):
        token = text[pos + 1 : k]
        if k + 1 == n and _YEAR_OR_DECADE.fullmatch(token) is not None:
            return None
        return k + 1
    return None


def _can_open_quote(text: str, pos: int) -> bool:
    ch = text[pos]
    if ch in ("\u201c", "\u2018", "\u00ab"):
        return True
    n = len(text)
    prev = text[pos - 1] if pos > 0 else ""
    nxt = text[pos + 1] if pos + 1 < n else ""
    if nxt == "":
        return False
    before_opener = prev == "" or prev.isspace() or prev in "([{"
    if nxt.isspace():
        return before_opener and pos + 2 < n and text[pos + 2] == ch
    if nxt in ".,;:!?)]}\"'" and not before_opener:
        return False
    if ch == "'":
        return not (prev.isalnum() or prev == "_")
    if ch == '"':
        if _is_inch_mark(text, pos):
            return False
        return not (prev.isalnum() and not nxt.isalnum())
    return False


def _has_unmatched_later_closer(
    text: str,
    pos: int,
    opener: str,
    closer: str,
    *,
    nest_depth: int = 0,
) -> bool:
    n = len(text)
    depth = 0
    j = pos
    while j < n:
        ch = text[j]
        if ch == "\\" and closer in ('"', "'"):
            j += 2
            continue
        if ch == "`":
            end = _find_code_end(text, j)
            j = end if end is not None else _run_end(text, j, "`")
            continue
        if ch == "<":
            html = _find_html_span(text, j, strict=False)
            if html is not None:
                j = html[0]
                continue
        if ch in _QUOTE_CLOSE and ch != opener and ch != closer and nest_depth < 4:
            nested = _find_nested_other_quote(text, j, outer_closer=closer, nest_depth=nest_depth + 1)
            if nested is not None:
                j = nested
                continue
        if opener != closer and ch == opener:
            depth += 1
            j += 1
            continue
        if ch == closer:
            if _is_intra_word_apostrophe(text, j):
                j += 1
                continue
            if closer in ("'", "\u2019") and _is_leading_apostrophe(text, j):
                if opener == closer:
                    if j + 1 < n and text[j + 1].isdigit():
                        digit_end = _digit_single_quote_end(text, j)
                        j = digit_end if digit_end is not None else j + 1
                        continue
                    depth += 1
                j += 1
                continue
            if depth == 0 and closer in ("'", "\u2019") and _is_top_level_possessive(text, j):
                j += 1
                continue
            if depth == 0 and closer == '"' and _is_inch_mark(text, j):
                j += 1
                continue
            if opener == closer and (
                _is_nested_straight_opener(text, j, closer)
                or (depth == 0 and _can_open_quote(text, j))
            ):
                depth += 1
                j += 1
                continue
            if depth == 0:
                return True
            depth -= 1
            j += 1
            continue
        j += 1
    return False


def _find_nested_other_quote(
    text: str,
    start: int,
    *,
    outer_closer: str,
    nest_depth: int,
) -> int | None:
    end = _find_quote_end(text, start, strict=False, nest_depth=nest_depth)
    if end is None:
        return None
    inner = text[start + 1 : end - 1]
    if outer_closer not in inner or _INNER_SENTENCE_BREAK.search(inner) is None:
        return end
    return None


def _find_quote_end(
    text: str,
    start: int,
    *,
    strict: bool,
    nest_depth: int = 0,
) -> int | None:
    if not _can_open_quote(text, start):
        return None
    opener = text[start]
    closer = _QUOTE_CLOSE[opener]
    n = len(text)
    depth = 1
    j = start + 1
    while j < n:
        ch = text[j]
        if ch == "\\" and closer in ('"', "'"):
            j += 2
            continue
        if ch == "`":
            code_end = _find_code_end(text, j)
            if code_end is not None:
                j = code_end
                continue
            tick_end = _run_end(text, j, "`")
            if strict and tick_end < n and text[tick_end] == closer:
                raise _AmbiguousSpanError("unclosed code span before quote closer")
            j = tick_end
            continue
        if ch == "<":
            html = _find_html_span(text, j, strict=strict)
            if html is not None:
                j = html[0]
                continue
        if ch in _QUOTE_CLOSE and ch != opener and ch != closer and nest_depth < 4:
            nested = _find_nested_other_quote(text, j, outer_closer=closer, nest_depth=nest_depth + 1)
            if nested is not None:
                j = nested
                continue
        if opener != closer and ch == opener:
            depth += 1
            j += 1
            continue
        if opener == closer and ch == closer and _is_nested_straight_opener(text, j, closer):
            depth += 1
            j += 1
            continue
        if ch == closer:
            if _is_intra_word_apostrophe(text, j):
                j += 1
                continue
            if closer in ("'", "\u2019") and _is_leading_apostrophe(text, j):
                if opener == closer:
                    if j + 1 < n and text[j + 1].isdigit():
                        digit_end = _digit_single_quote_end(text, j)
                        j = digit_end if digit_end is not None else j + 1
                        continue
                    depth += 1
                j += 1
                continue
            if depth > 1:
                depth -= 1
                j += 1
                continue
            if (
                opener == closer == "'"
                and start + 1 < n
                and text[start + 1].isdigit()
                and _is_top_level_possessive(text, j)
                and any(c.isspace() for c in text[start + 1 : j])
            ):
                j += 1
                continue
            maybe_inner = (
                (closer in ("'", "\u2019") and _is_top_level_possessive(text, j))
                or (closer == '"' and j > start + 1 and text[j - 1].isdigit() and j + 1 < n and text[j + 1].isspace())
            )
            if maybe_inner and _has_unmatched_later_closer(
                text, j + 1, opener, closer, nest_depth=nest_depth
            ):
                j += 1
                continue
            return j + 1
        j += 1
    if strict:
        if opener == "'" and start + 1 < n and text[start + 1].isdigit():
            return None
        raise _AmbiguousSpanError("unclosed quote")
    return None


def _next_span(text: str, pos: int, *, strict: bool) -> tuple[int, str, int, int] | None:
    ch = text[pos]
    if ch == "`":
        end = _find_code_end(text, pos)
        if end is None:
            if strict:
                raise _AmbiguousSpanError("unclosed code span")
            return None
        return end, "code", pos, end
    if ch == "<":
        html = _find_html_span(text, pos, strict=strict)
        if html is not None:
            end, is_literal, inner_start, inner_end = html
            return end, "html_literal" if is_literal else "html_format", inner_start, inner_end
    if ch in _QUOTE_CLOSE:
        end = _find_quote_end(text, pos, strict=strict)
        if end is not None:
            return end, "quote", pos + 1, end - 1
    return None


def _find_bracket_end(text: str, start: int) -> int:
    opener = text[start]
    closer = _BRACKET_CLOSE[opener]
    n = len(text)
    depth = 1
    j = start + 1
    while j < n:
        span = _next_span(text, j, strict=True)
        if span is not None:
            j = span[0]
            continue
        if text[j] == opener:
            depth += 1
        elif text[j] == closer:
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise _AmbiguousSpanError("unclosed bracket")


def _find_emphasis_end(text: str, start: int) -> tuple[int, int] | None:
    ch = text[start]
    n = len(text)
    open_end = _run_end(text, start, ch)
    width = open_end - start
    if ch == "~" and width < 2:
        return None
    if open_end >= n or text[open_end].isspace():
        return None
    if start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
        return None
    j = open_end
    while j < n:
        span = _next_span(text, j, strict=True)
        if span is not None:
            j = span[0]
            continue
        if text[j] == ch:
            close_end = _run_end(text, j, ch)
            if (
                close_end - j == width
                and not text[j - 1].isspace()
                and not (close_end < n and (text[close_end].isalnum() or text[close_end] == "_"))
            ):
                return close_end, width
            j = close_end
            continue
        j += 1
    return None


def _is_unclosed_literal_start(text: str, pos: int) -> bool:
    ch = text[pos]
    if ch == "`":
        return True
    if ch in _QUOTE_CLOSE and _can_open_quote(text, pos):
        return not (ch == "'" and pos + 1 < len(text) and text[pos + 1].isdigit())
    if ch == "<":
        match = _HTML_OPEN_TAG.match(text, pos)
        return match is not None and match.group("self") is None and match.group("tag").casefold() in _LITERAL_HTML_TAGS
    return False


def _normalize_html_format(text: str, start: int, inner_start: int, inner_end: int, end: int) -> str:
    open_tag = _NEWLINE.sub(" ", text[start:inner_start])
    close_tag = _NEWLINE.sub(" ", text[inner_end:end])
    inner = _normalize_inline(text[inner_start:inner_end]) if inner_start < inner_end else ""
    return f"{open_tag}{inner}{close_tag}"


def _normalize_inline(text: str) -> str:
    n = len(text)
    parts: list[str] = []
    pending_space = False
    preserve_case = False
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            pending_space = True
            i += 1
            continue
        if pending_space and parts:
            parts.append(" ")
        pending_space = False
        if not preserve_case:
            span = _next_span(text, i, strict=False)
            if span is not None:
                end, kind, inner_start, inner_end = span
                if kind == "html_format":
                    parts.append(_normalize_html_format(text, i, inner_start, inner_end, end))
                else:
                    parts.append(_NEWLINE.sub(" ", text[i:end]))
                i = end
                continue
            if _is_unclosed_literal_start(text, i):
                preserve_case = True
        parts.append(ch if preserve_case else ch.casefold())
        i += 1
    return "".join(parts)


def _normalize_full(text: str) -> str:
    return _normalize_inline(text).removesuffix(".")


def _is_orphan_closer(text: str, pos: int) -> bool:
    ch = text[pos]
    if ch == '"':
        return not _is_inch_mark(text, pos)
    if ch in _ASYMMETRIC_QUOTE_CLOSERS:
        if ch == "\u2019":
            return not (
                _is_intra_word_apostrophe(text, pos)
                or _is_top_level_possessive(text, pos)
                or _is_leading_apostrophe(text, pos)
            )
        return True
    if ch == "'":
        if _is_intra_word_apostrophe(text, pos) or _is_top_level_possessive(text, pos):
            return False
        if _is_leading_apostrophe(text, pos) and pos + 1 < len(text) and text[pos + 1].isdigit():
            return False
        return True
    if ch in _BRACKET_CLOSERS:
        return True
    if ch == "<":
        close_tag = _HTML_CLOSE_TAG.match(text, pos)
        return close_tag is not None and close_tag.group("tag").casefold() in _KNOWN_HTML_TAGS
    return False


def _ends_enclosed_sentence(inner: str, text: str, pos: int) -> bool:
    if _END_PUNCT.search(inner) is None or _ABBREV.search(inner) is not None:
        return False
    n = len(text)
    if pos >= n or not text[pos].isspace():
        return False
    while pos < n and text[pos].isspace():
        pos += 1
    while pos < n and text[pos] in _SENTENCE_START_OPEN:
        pos += 1
    return pos < n and text[pos].isupper()


def _split_sentences(text: str) -> tuple[str, ...] | None:
    try:
        return _sentences(text)
    except _AmbiguousSpanError:
        return None


def _sentences(text: str) -> tuple[str, ...]:
    n = len(text)
    sentences: list[str] = []
    parts: list[str] = []
    pending_space = False

    def flush() -> None:
        nonlocal pending_space
        if parts:
            sentences.append("".join(parts).removesuffix("."))
            parts.clear()
        pending_space = False

    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace():
            pending_space = True
            i += 1
            continue
        if pending_space and parts:
            parts.append(" ")
        pending_space = False
        span = _next_span(text, i, strict=True)
        if span is not None:
            end, kind, inner_start, inner_end = span
            if kind == "html_format":
                parts.append(_normalize_html_format(text, i, inner_start, inner_end, end))
            else:
                parts.append(_NEWLINE.sub(" ", text[i:end]))
            i = end
            if kind in ("quote", "html_format") and _ends_enclosed_sentence(text[inner_start:inner_end], text, i):
                flush()
            continue
        if ch in _BRACKET_CLOSE:
            end = _find_bracket_end(text, i)
            parts.append(_normalize_inline(text[i:end]))
            inner = text[i + 1 : end - 1]
            i = end
            if _ends_enclosed_sentence(inner, text, i):
                flush()
            continue
        if ch in ("*", "_", "~"):
            found = _find_emphasis_end(text, i)
            if found is not None:
                end, width = found
                parts.append(_normalize_inline(text[i:end]))
                inner = text[i + width : end - width]
                i = end
                if _ends_enclosed_sentence(inner, text, i):
                    flush()
                continue
            end = _run_end(text, i, ch)
            parts.append(text[i:end])
            i = end
            continue
        if _is_orphan_closer(text, i):
            raise _AmbiguousSpanError("orphan closer")
        parts.append(ch.casefold())
        i += 1
        if ch in ".!?" and i < n and text[i].isspace() and _ABBREV.search("".join(parts)) is None:
            flush()
    flush()
    return tuple(sentences)


def _matches_check(check_text: str, criterion_text: str) -> bool:
    if _normalize_full(check_text) == _normalize_full(criterion_text):
        return True
    needle = _split_sentences(check_text)
    haystack = _split_sentences(criterion_text)
    if needle is None or haystack is None:
        return False
    if not needle:
        return not haystack
    width = len(needle)
    return any(haystack[i : i + width] == needle for i in range(len(haystack) - width + 1))


def _child_qa_plan(parent: QaPlan, child: IntakeTemplate, body: str) -> QaPlan | None:
    from lib.evidence.criteria import numbered

    if not child.journeys:
        return None
    criteria = ((criterion.id, criterion.text) for criterion in numbered(body))
    emitted = qa_plan(parent.verify, parent.base_sha, child.journeys, criteria)
    return QaPlan.parse("\n".join(emitted.render()))


def _child_owns(child: QaPlan | None, check_text: str, journey: str, owner_suffix: str | None) -> bool:
    if child is None:
        return False
    features = {item.id for item in child.journeys}
    if journey not in features:
        return False
    for emitted in child.checks:
        if journey not in emitted.journeys:
            continue
        if _matches_check(check_text, emitted.text):
            return True
        text = emitted.text.rstrip()
        if owner_suffix and text.endswith(owner_suffix):
            if _matches_check(check_text, text.removesuffix(owner_suffix)):
                return True
    return False


def _full_criteria(ticket: TrackedTicket) -> CriteriaEvidence:
    from lib.dispatch.detail import _ticket_criteria

    return _ticket_criteria(ticket, full=True)


def _unowned(ticket: TrackedTicket, plan: QaPlan, children: Collection[QaPlan | None]) -> tuple[QaCheck, str] | None:
    from lib.intent_snapshot import freeze

    requirements = freeze(_full_criteria(ticket)).requirements
    suffixes = {req.ac: f" [id: {req.id}, owner: qa]" for req in requirements if req.owner == "qa"}
    for check in plan.checks:
        owner_suffix = suffixes.get(check.ac)
        for journey in check.journeys:
            if not any(_child_owns(child, check.text, journey, owner_suffix) for child in children):
                return check, journey
    return None


def _requirement_gap(parent: Iterable[Claim], children: Iterable[Claim]) -> tuple[str, str] | None:
    required: dict[str, set[str]] = {}
    for claim in parent:
        required.setdefault(claim.outcome_id, set()).update(claim.proof_ids)
    if not required:
        return None
    carried: dict[str, set[str]] = {}
    for claim in children:
        carried.setdefault(claim.outcome_id, set()).update(claim.proof_ids)
    for outcome in sorted(required):
        if outcome not in carried:
            return outcome, "missing"
    for outcome in sorted(required):
        if dropped := sorted(required[outcome] - carried[outcome]):
            return outcome, f"proof dropped: {dropped[0]}"
    unknown = sorted(carried.keys() - required.keys())
    return (unknown[0], "unknown") if unknown else None


def _child_contract_defect(
    contract: _ParentContract, number: int, part: SplitPart, child: IntakeTemplate, body: str, repo: str
) -> str | None:
    gates = parse_gate_lines(body, repo)
    if gates.conflicts_with != contract.conflicts:
        return "contract-mismatch: conflicts"
    if contract.touches:
        for path in part.touches or ():
            if not path_matches(contract.touches, path):
                return f"unverified-write-path: {path}"
        if not gates.touches:
            return f"missing-write-paths: part {number}"
        if gates.touches != set(_split_write_set(part, contract.touches)):
            return "contract-mismatch: write paths"
    expected_goal = (part.goal,) if part.goal else _ungated(contract.goal)
    if child.goal != expected_goal:
        return "contract-mismatch: goal"
    if child.out_of_scope != _ungated(contract.out_of_scope):
        return "contract-mismatch: out of scope"
    return None


class _PlanSize(NamedTuple):
    """stop is empty when the plan fits. sizes is the calculation when reason
    leaves it out: the dashboard reads any size in reason as over the line."""

    reason: str
    stop: str
    sizes: str = ""


def _breakdown_text(plan_text: str) -> str:
    breakdown = plan_breakdown(plan_text)
    estimate = plan_estimate(plan_text)
    if breakdown.problem == "inconsistent":
        return f"unavailable (inconsistent: sums to {breakdown.total}, estimate {estimate})"
    if breakdown.problem is not None:
        return f"unavailable ({breakdown.problem})"
    counts = " ".join(f"{key}={count}" for key, count in breakdown.counts)
    return f"{counts} (sums to estimate {estimate})"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _criteria_texts(ticket: TrackedTicket) -> list[str]:
    return [criterion.text for criterion in _full_criteria(ticket).criteria]


def size_inputs(ticket: TrackedTicket, plan_comment_id: str, plan_text: str) -> dict[str, object]:
    criteria = _criteria_texts(ticket)
    return {
        "repo": ticket.repo.lower(),
        "ticket_id": ticket.ticket_id,
        "head": ticket.current_head,
        "plan_comment_id": plan_comment_id if any(item.id == plan_comment_id for item in ticket.comments) else None,
        "plan_sha256": _sha256(plan_text),
        "estimate": plan_estimate(plan_text),
        "deletions": plan_deletions(plan_text),
        "breakdown": _breakdown_text(plan_text),
        "plan_max_lines": ticket.factory.plan_max_lines,
        "plan_max_criteria": ticket.factory.plan_max_criteria,
        "plan_padding_factor": ticket.factory.plan_padding_factor,
        "criteria": len(criteria),
        "criteria_sha256": _sha256(json.dumps(criteria, separators=(",", ":"))),
    }


def _changed_inputs(recorded: object, current: Mapping[str, object]) -> str:
    if not isinstance(recorded, dict) or recorded.keys() != current.keys():
        return "no usable record of the approved inputs"
    named = {"plan_sha256": "plan text", "criteria_sha256": "criteria text"}
    return "; ".join(
        named.get(key, f"{key} {recorded[key]} -> {value}")
        for key, value in current.items()
        if recorded[key] != value
    )


@dataclass(frozen=True)
class _SplitCheck:
    parts: tuple[SplitPart, ...] = ()
    unmapped: str | None = None
    capped: str | None = None


def _intake_split(
    ticket: TrackedTicket,
    plan_text: str,
    *,
    comment_id: str = "",
    plan_url: str = "",
    parent_labels: Collection[str] = (),
) -> _SplitCheck:
    from lib.feeder import parse_intake
    from lib.feeder.template import BODY_LIMIT
    from lib.split_coverage import claims_from_child

    parts = split_parts(plan_text)
    if not parts:
        return _SplitCheck()
    depends = split_dependencies(parts)
    parent_journeys = _parent_journeys(ticket)
    journeys = split_journeys(parts, parent_journeys)
    design_refs = _parent_design_refs(ticket)
    contract = _parent_contract(ticket)
    children: list[tuple[IntakeTemplate, str]] = []
    for number, part in enumerate(parts, 1):
        if unapproved := unapproved_design_refs(part, design_refs):
            refs = ", ".join(unapproved)
            print(
                f"orch plan: {ticket.repo} {ticket.ticket_id} auto-split part {number} rejected: "
                f"bad-design-ref: unapproved design ref(s): {refs}",
                file=sys.stderr,
                flush=True,
            )
            return _SplitCheck()
        _, body = _render_split_child(
            ticket,
            contract=contract,
            plan_url=plan_url,
            comment_id=comment_id,
            number=number,
            part=part,
            depends_on=(SPLIT_DEPENDS_WORST,) * len(depends[number - 1]),
            journeys=journeys[number - 1],
            design_refs=design_refs,
            parent_labels=parent_labels,
        )
        child = parse_intake(body, (ticket.intake_label,))
        if len(body) >= BODY_LIMIT:
            defect = f"too-long: {len(body)} characters, the feeder cuts at {BODY_LIMIT}"
        elif child.defects:
            codes = ", ".join(defect.code for defect in child.defects)
            reasons = "; ".join(defect.reason for defect in child.defects)
            defect = f"{codes}: {reasons}"
        elif child.criteria != part.criteria:
            defect = f"criteria-mismatch: expected {len(part.criteria)} criteria, intake read {len(child.criteria)}"
        else:
            defect = _child_contract_defect(contract, number, part, child, body, ticket.repo)
        if defect is None:
            children.append((child, body))
            continue
        print(
            f"orch plan: {ticket.repo} {ticket.ticket_id} auto-split part {number} rejected: {defect}",
            file=sys.stderr,
            flush=True,
        )
        return _SplitCheck()
    parent_qa = QaPlan.parse(ticket.brief_comment.body) if ticket.brief_comment is not None else None
    if missing_qa := missing_qa_parts(parts, _parent_qa_paths(ticket, parent_journeys, parent_qa), contract.touches):
        reasons = "; ".join(f"part {number} touches qa paths and has no qa criterion" for number in missing_qa)
        print(
            f"orch plan: {ticket.repo} {ticket.ticket_id} auto-split rejected: qa-missing: {reasons}",
            file=sys.stderr,
            flush=True,
        )
        return _SplitCheck(unmapped=f"qa-split {','.join(str(number) for number in missing_qa)}")
    if parent_qa is not None:
        child_plans = [_child_qa_plan(parent_qa, child, body) for child, body in children]
        if (missing := _unowned(ticket, parent_qa, child_plans)) is not None:
            check, journey = missing
            print(
                f"orch plan: {ticket.repo} {ticket.ticket_id} auto-split rejected: "
                f"qa-unowned: {check.ac} [{journey}]: {check.text}",
                file=sys.stderr,
                flush=True,
            )
            return _SplitCheck()
    required = claims_from_child("parent", _parent_body(ticket) or "")
    carried = (
        claim for number, (_, body) in enumerate(children, 1) for claim in claims_from_child(f"part-{number}", body)
    )
    if (gap := _requirement_gap(required, carried)) is not None:
        outcome, reason = gap
        print(
            f"orch plan: {ticket.repo} {ticket.ticket_id} auto-split rejected: requirement-lost: {outcome} ({reason})",
            file=sys.stderr,
            flush=True,
        )
        return _SplitCheck(unmapped=f"requirement {outcome}")
    return _SplitCheck(parts)


@dataclass(frozen=True)
class _PendingSplit:
    comment_id: str
    plan_text: str
    since: float
    closing: bool = False


@runtime_checkable
class PlanPort(Protocol):
    lock_ledger: LockLedger

    @property
    def wake_routes(self) -> Mapping[str, Project]: ...

    @property
    def trusted_logins(self) -> Mapping[str, Mapping[str, frozenset[str]]]: ...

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

    def _ensure_stuck_wake_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        repo: str,
        ticket_id: str,
        detail: str | None,
    ) -> None: ...

    def _fail_abandoned_queued(self, connection: sqlite3.Connection) -> list[Job]: ...

    def _grok_request(self, request: JobRequest) -> JobRequest: ...

    def _handled_outcome(self, ticket: TrackedTicket, comment_id: str) -> str | None: ...

    def _job_detail(
        self,
        ticket: TrackedTicket,
        *,
        action: str,
        round_number: int | None = None,
        instruction: str | None = None,
        plan_text: str | None = None,
        cap: int | None = None,
        plan_round: int | None = None,
        plan_mode: str | None = None,
        unmapped: str | None = None,
    ) -> str: ...

    def _log_abandoned_jobs(self, closed: list[Job]) -> None: ...

    def _project_wake_detail(
        self,
        ticket: TrackedTicket,
        detail: str,
        *,
        question: str | None = None,
    ) -> str: ...

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions: ...

    def _set_workflow_state(
        self,
        ticket: TrackedTicket,
        state: str,
    ) -> None: ...

    def _trusted(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
        expected_bot: str,
        *,
        role: str,
    ) -> bool: ...

    def _write_state_label(self, ticket: TrackedTicket, state: str) -> None: ...

    def record_poll_error(
        self,
        repo: str,
        ticket_id: str,
        error: str | BaseException,
        detail: str | None = None,
        *,
        prefix: str = "",
    ) -> None: ...


class PlanCoordinator:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        log: Callable[[str], None] | None,
        port: PlanPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.log = log
        self.port = port

    def record(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        fields: Mapping[str, str],
    ) -> tuple[bool, str]:
        plan_step = self.latest_step(ticket)
        if plan_step is None:
            return True, "rejected-plan-without-plan-job"
        builder_harness, generation = plan_step
        if not self.port._trusted(
            ticket,
            comment,
            fields,
            f"{builder_harness}-bot",
            role="builder",
        ):
            return True, "rejected-plan-author"
        ac = fields.get("ac")
        if ac not in ("met", "unmet"):
            return True, "rejected-plan-result"
        reported_round = _round_number(fields.get("round"))
        settled = self._open_plan_check(ticket, comment, reported_round)
        if settled in ("stale-plan", "auto-split"):
            return True, settled
        if settled == "waiting-max-size":
            self.port._write_state_label(ticket, "waiting-max")
            return True, settled
        if settled is not None:
            self.port._set_workflow_state(ticket, "plan-check")
            self.port._set_workflow_state(
                ticket,
                "stuck" if settled == "stuck-plan-gaps" else (
                    "planning" if settled == "queued-plan-gap" else "building"
                ),
            )
            return True, settled
        plan_text = parse_comment(comment.body).body.strip()
        estimate = plan_estimate(plan_text)
        mapped = ac == "met" and estimate is not None
        size = self._plan_size(ticket, estimate, plan_deletions(plan_text)) if mapped else None
        over_size = size if size is not None and size.stop else None
        check = (
            self._auto_split_parts(
                ticket,
                plan_text,
                comment_id=comment.id,
                plan_url=_comment_link(comment),
            )
            if mapped and over_size is not None
            else _SplitCheck()
        )
        if over_size is not None and check.capped is not None:
            self._comment_split_limit(ticket, comment.id, check.capped)
            over_size = over_size._replace(reason=f"{over_size.reason}; {check.capped}")
        self.port._write_state_label(ticket, "plan-check")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                """
                SELECT workflow_state, plan_gap_count, plan_check_comment_id,
                    review_round
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            if (
                state is None
                or state["workflow_state"] != "plan-check"
                or state["plan_check_comment_id"] != comment.id
                or reported_round != int(state["plan_gap_count"]) + 1
            ):
                connection.commit()
                return True, "stale-plan"
            if over_size is not None:
                self._record_plan_source(connection, ticket)
            if check.parts:
                connection.execute(
                    """
                    UPDATE ticket_state SET paused_plan_text = ?, plan_estimate = ?
                    WHERE repo = ? AND ticket_id = ?
                    """,
                    (plan_text, estimate, ticket.repo.lower(), ticket.ticket_id),
                )
                connection.execute(
                    """
                    INSERT INTO plan_events (
                        repo, ticket_id, comment_id, outcome
                    ) VALUES (?, ?, ?, 'auto-split')
                    """,
                    (ticket.repo.lower(), ticket.ticket_id, comment.id),
                )
                connection.commit()
                return True, "auto-split"
            gap_count = int(state["plan_gap_count"])
            paused: dict[str, object] = {}
            if mapped and over_size is not None and check.unmapped is None:
                next_state = "waiting-max"
                outcome = "waiting-max-size"
                paused = {
                    "paused_action": "build",
                    "paused_recipient": ticket.factory.builder_harness,
                    "paused_head": None,
                    "paused_generation": generation,
                    "paused_question_id": comment.id,
                    "paused_plan_text": plan_text,
                }
                self._enqueue_plan_size_wake(
                    connection,
                    ticket,
                    comment_id=comment.id,
                    plan_url=_comment_link(comment),
                    plan_text=plan_text,
                    generation=generation,
                    over_size=over_size,
                )
            elif mapped and check.unmapped is None:
                next_state = "building"
                outcome = "queued-plan-build"
                request = JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="build",
                    recipient=ticket.factory.builder_harness,
                    source_comment_id=comment.id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=generation,
                    detail=self.port._job_detail(
                        ticket,
                        action="build",
                        round_number=int(state["review_round"]) + 1,
                        cap=self.port._effective_cap(ticket, connection),
                        instruction=_comment_link(comment),
                        plan_text=plan_text,
                    ),
                )
                self.port._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    request,
                    dedupe_key=(
                        f"plan-build:{_scope(ticket.repo, ticket.ticket_id)}:"
                        f"{comment.id}"
                    ),
                )
            elif gap_count == 0:
                next_state = "planning"
                outcome = "queued-plan-gap"
                gap_count = 1
                prior_plan = connection.execute(
                    """
                    SELECT detail FROM jobs
                    WHERE lower(repo) = ? AND ticket_id = ? AND action = 'plan'
                      AND attempt = 1
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                    """,
                    (ticket.repo.lower(), ticket.ticket_id),
                ).fetchone()
                prior_mode = _stored_plan_mode(
                    None if prior_plan is None else prior_plan["detail"]
                )
                self.port._enqueue_step(
                    connection,
                    ticket,
                    comment,
                    JobRequest(
                        repo=ticket.repo,
                        ticket_id=ticket.ticket_id,
                        action="plan",
                        recipient=_planner_harness(ticket),
                        source_comment_id=comment.id,
                        timeout_seconds=ticket.job_timeout_minutes * 60,
                        generation=generation,
                        detail=self.port._job_detail(
                            ticket,
                            action="plan",
                            instruction=(
                                "round=2/2; previous plan "
                                f"{_comment_link(comment)}"
                            ),
                            plan_round=2,
                            plan_mode=prior_mode,
                            plan_text=plan_text,
                            unmapped=(
                                _unmapped(fields, plan_text)
                                if check.unmapped is None
                                else check.unmapped
                            ),
                        ),
                    ),
                    dedupe_key=(
                        f"plan-gap:{_scope(ticket.repo, ticket.ticket_id)}:"
                        f"{comment.id}"
                    ),
                )
            else:
                next_state = "stuck"
                outcome = "stuck-plan-gaps"
                gap_count = 2
                connection.execute(
                    """
                    UPDATE ticket_state
                    SET stuck = 1, stuck_reason = 'plan-gaps-2',
                        stuck_source_comment_id = ?, timeout_seconds = ?
                    WHERE repo = ? AND ticket_id = ?
                      AND NOT (stuck = 1 AND stuck_reason IS ?)
                    """,
                    (
                        comment.id,
                        ticket.job_timeout_minutes * 60,
                        ticket.repo.lower(),
                        ticket.ticket_id,
                        STOPPED_BY_APPROVER,
                    ),
                )
                self.port._ensure_stuck_wake_in_transaction(
                    connection,
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    detail=self.port._project_wake_detail(
                        ticket,
                        (
                            "plan has gaps a second time, "
                            f"{_comment_link(comment)}"
                        ),
                    ),
                )
            write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                next_state,
                source="plan-gap",
                at=self.queue.now(),
                also={
                    "plan_gap_count": gap_count,
                    "plan_check_comment_id": None,
                    **paused,
                    **({"plan_estimate": estimate} if mapped else {}),
                },
            )
            connection.execute(
                """
                INSERT INTO plan_events (
                    repo, ticket_id, comment_id, outcome
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    ticket.repo.lower(),
                    ticket.ticket_id,
                    comment.id,
                    outcome,
                ),
            )
            connection.commit()
        self.port._write_state_label(ticket, next_state)
        return True, outcome

    def _enqueue_plan_size_wake(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        *,
        comment_id: str,
        plan_url: str,
        plan_text: str,
        generation: int,
        over_size: _PlanSize,
        notes: str = "",
        stale_approval_id: str | None = None,
    ) -> None:
        sizes = f"size: {over_size.sizes}\n" if over_size.sizes else ""
        detail = json.loads(
            self.port._project_wake_detail(
                ticket,
                f"plan-over-size: {over_size.reason}, {plan_url}\n"
                f"{sizes}"
                f"breakdown: {_breakdown_text(plan_text)}\n"
                f"stop: {over_size.stop}\n"
                f"{notes}"
                f"{proposed_split(plan_text)}",
            )
        )
        detail["size_inputs"] = size_inputs(ticket, comment_id, plan_text)
        stale = "" if stale_approval_id is None else f":stale:{stale_approval_id}"
        self.queue.enqueue_in_transaction(
            connection,
            self.port._grok_request(
                JobRequest(
                    repo=ticket.repo,
                    ticket_id=ticket.ticket_id,
                    action="clarify",
                    recipient="grok",
                    source_comment_id=comment_id,
                    timeout_seconds=ticket.job_timeout_minutes * 60,
                    generation=generation,
                    detail=json.dumps(detail, separators=(",", ":"), sort_keys=True),
                )
            ),
            dedupe_key=(
                f"plan-size:{_scope(ticket.repo, ticket.ticket_id)}:"
                f"{comment_id}{stale}"
            ),
        )

    def size_approval_refused(self, connection: sqlite3.Connection, ticket: TrackedTicket, approval_id: str) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM plan_events WHERE repo = ? AND ticket_id = ? AND comment_id = ? AND outcome = ?",
                (ticket.repo.lower(), ticket.ticket_id, approval_id, SIZE_APPROVAL_STALE),
            ).fetchone()
            is not None
        )

    def refuse_stale_size_approval(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        approval: Comment,
        *,
        plan_comment_id: str,
        plan_text: str,
        generation: int,
    ) -> bool:
        from lib.dispatch.retry import predates_stop

        if self.size_approval_refused(connection, ticket, approval.id):
            return True
        key = (ticket.repo.lower(), ticket.ticket_id)

        def record_refusal() -> bool:
            connection.execute(
                "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)",
                (*key, approval.id, SIZE_APPROVAL_STALE),
            )
            return True

        if _split_decision_fingerprint(connection, (*key, plan_comment_id)) is not None:
            return record_refusal()
        stops = connection.execute(
            """
            SELECT detail, created_at FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ? AND source_comment_id = ?
              AND action = 'clarify' AND dedupe_key LIKE 'plan-size:%'
            ORDER BY rowid
            """,
            (*key, plan_comment_id),
        ).fetchall()
        details = [job_detail.as_object(stop["detail"]) or {} for stop in stops]
        changed = _changed_inputs(
            details[-1].get("size_inputs") if details else None,
            size_inputs(ticket, plan_comment_id, plan_text),
        )
        if not changed:
            stopped_at = float(stops[-1]["created_at"])
            # GitHub times are whole seconds, so one in the stop's own second may be from before it.
            if approval.created_at <= stopped_at or predates_stop(connection, key, approval, stopped_at):
                changed = "the approval predates this stop"
        if not changed:
            return False
        first = str(details[0].get("detail", "")) if details else ""
        first_stop = first.partition("\n")[0].removeprefix("plan-over-size: ")
        self._enqueue_plan_size_wake(
            connection,
            ticket,
            comment_id=plan_comment_id,
            plan_url=next(
                (_comment_link(item) for item in ticket.comments if item.id == plan_comment_id),
                f"comment:{plan_comment_id}",
            ),
            plan_text=plan_text,
            generation=generation,
            over_size=self._stop_size(ticket, plan_text, "approval needs fresh review"),
            notes=f"changed: {changed}\n" + (f"first stop: {first_stop}\n" if first_stop else ""),
            stale_approval_id=approval.id,
        )
        return record_refusal()

    def _stop_size(self, ticket: TrackedTicket, plan_text: str, why: str, *notes: str | None) -> _PlanSize:
        estimate = plan_estimate(plan_text)
        size = (
            self._plan_size(ticket, estimate, plan_deletions(plan_text))
            if estimate is not None
            else _PlanSize("", "")
        )
        return _PlanSize(
            reason="; ".join(filter(None, (size.reason if size.stop else why, *notes))),
            stop="; ".join(filter(None, (size.stop, why))),
            sizes="" if size.stop else size.reason,
        )

    def _auto_split_parts(
        self,
        ticket: TrackedTicket,
        plan_text: str,
        *,
        comment_id: str = "",
        plan_url: str = "",
        parent_labels: Collection[str] = (),
    ) -> _SplitCheck:
        if ticket.factory.tickets != "github" or not ticket.intake_label:
            return _SplitCheck()
        if split_parts(plan_text) and (capped := self._split_limit(ticket)) is not None:
            return _SplitCheck(capped=capped)
        return _intake_split(
            ticket,
            plan_text,
            comment_id=comment_id,
            plan_url=plan_url,
            parent_labels=parent_labels,
        )

    def _record_plan_source(self, connection: sqlite3.Connection, ticket: TrackedTicket) -> None:
        """Keep the PR's source issue with its over-size plan, so split_undecided finds the PR
        even when the poll has not recorded the source."""
        if ticket.factory.tickets != "github" or ticket.source_issue is None:
            return
        connection.execute(
            f"INSERT OR IGNORE INTO {SOURCES_TABLE} (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
            (ticket.repo.lower(), ticket.ticket_id, ticket.source_issue, ticket.ticket_id),
        )

    def _split_limit(self, ticket: TrackedTicket) -> str | None:
        limit = ticket.factory.split_max_depth
        if limit is None:
            return None
        if limit == 0:
            return "split.max_depth is 0, which turns automatic splitting off"
        actions = self.port._review_actions(ticket)
        trusted = trusted_github_logins(self.port.trusted_logins, self.port.wake_routes, ticket.repo)
        with self.connect() as connection:
            ancestry = read_ancestry(
                connection, ticket.repo, int(_split_issue_number(ticket)), actions.read_followup_issue,
                actions.issue_has_marker, trusted, split_cap=limit,
            )
        depth = ancestry.depths.split_depth
        if depth >= CYCLE_DEPTH:
            return "this ticket's ancestry is a cycle, which counts as over split.max_depth"
        if depth >= limit:
            return f"this ticket is already at split depth {depth} or deeper and split.max_depth is {limit}"
        return None

    def _comment_split_limit(
        self, ticket: TrackedTicket, comment_id: str, reason: str, filed: tuple[int, ...] = ()
    ) -> None:
        self.port._review_actions(ticket).comment_once(
            ticket, split_limit_comment(comment_id, reason, filed), split_limit_marker(comment_id)
        )

    def _record_filed_parts(self, ticket: TrackedTicket, pending: _PendingSplit) -> tuple[int, ...]:
        """Record the lineage of each part an interrupted split already filed, filing none.

        The feeder holds an unrecorded part only while its split is pending."""
        actions = self.port._review_actions(ticket)
        filed = tuple(
            child
            for number in range(1, len(split_parts(pending.plan_text)) + 1)
            for child in actions.marked_issues(ticket.repo, split_marker(pending.comment_id, number), pending.since)
        )
        for child in filed:
            self._record_split_lineage(ticket, child)
        return filed

    def _pending_split(self, ticket: TrackedTicket) -> _PendingSplit | None:
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT state.plan_check_comment_id, state.paused_plan_text,
                       state.split_close_comment_id
                FROM ticket_state AS state
                JOIN plan_events AS event
                  ON event.repo = state.repo AND event.ticket_id = state.ticket_id
                 AND event.comment_id = state.plan_check_comment_id
                WHERE state.repo = ? AND state.ticket_id = ?
                  AND state.workflow_state = 'plan-check'
                  AND state.paused_plan_text IS NOT NULL
                  AND event.outcome = 'auto-split'
                """,
                key,
            ).fetchone()
            if row is None:
                return None
            since = connection.execute(
                """
                SELECT max(at) FROM ticket_transitions
                WHERE repo = ? AND ticket_id = ? AND to_state = 'plan-check'
                """,
                key,
            ).fetchone()[0]
        comment_id = str(row["plan_check_comment_id"])
        return _PendingSplit(
            comment_id,
            str(row["paused_plan_text"]),
            float(since or 0.0),
            closing=row["split_close_comment_id"] == comment_id,
        )

    def _park_rejected_split(
        self,
        ticket: TrackedTicket,
        pending: _PendingSplit,
        plan_url: str,
        capped: str | None = None,
    ) -> None:
        filed = self._record_filed_parts(ticket, pending)
        if capped is not None:
            self._comment_split_limit(ticket, pending.comment_id, capped, filed)
        already = f"parts already filed: {', '.join(f'#{child}' for child in filed)}" if filed else None
        parked = self._stop_size(ticket, pending.plan_text, "auto-split rejected", capped, already)
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                """
                SELECT generation FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                  AND workflow_state = 'plan-check' AND plan_check_comment_id = ?
                """,
                (*key, pending.comment_id),
            ).fetchone()
            if state is None:
                connection.rollback()
                return
            generation = int(state["generation"])
            written = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "waiting-max",
                source="plan-split-rejected",
                at=self.queue.now(),
                guard="workflow_state = 'plan-check' AND plan_check_comment_id = ?",
                guard_args=(pending.comment_id,),
                also={
                    "plan_check_comment_id": None,
                    "split_close_comment_id": None,
                    "paused_action": "build",
                    "paused_recipient": ticket.factory.builder_harness,
                    "paused_head": None,
                    "paused_generation": generation,
                    "paused_question_id": pending.comment_id,
                    "paused_plan_text": pending.plan_text,
                },
            )
            if not written:
                connection.rollback()
                return
            self._enqueue_plan_size_wake(
                connection,
                ticket,
                comment_id=pending.comment_id,
                plan_url=plan_url,
                plan_text=pending.plan_text,
                generation=generation,
                over_size=parked,
            )
            connection.execute(
                """
                UPDATE plan_events SET outcome = 'waiting-max-size'
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (*key, pending.comment_id),
            )
            connection.execute(
                """
                UPDATE handled_comments SET outcome = 'waiting-max-size'
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                  AND outcome = 'auto-split'
                """,
                (*key, pending.comment_id),
            )
            connection.commit()
        try:
            self.port._write_state_label(ticket, "waiting-max")
        except RetryableStateError:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, "waiting-max-label")

    def _project_priority_labels(self, repo: str) -> tuple[str, ...]:
        project = self.port.wake_routes.get(repo.lower())
        if project is None or project.intake is None:
            return ()
        return project.intake.priority_labels

    def _parent_issue_labels(
        self, ticket: TrackedTicket, actions: ReviewActions
    ) -> tuple[str, ...]:
        parent = source_issue_number(ticket)
        read = getattr(actions, "issue_labels", None)
        if parent is None or read is None:
            return ()
        return tuple(read(ticket, parent))

    def _split_labels(
        self, ticket: TrackedTicket, parent_labels: Collection[str]
    ) -> tuple[str, ...]:
        assert ticket.intake_label is not None
        return _split_child_labels(
            ticket.intake_label,
            parent_labels,
            self._project_priority_labels(ticket.repo),
        )

    def finish_auto_split(self, ticket: TrackedTicket) -> None:
        pending = self._pending_split(ticket)
        if pending is None:
            return
        comment_id = pending.comment_id
        actions = self.port._review_actions(ticket)
        if not pending.closing:
            plan_url = next(
                (
                    _comment_link(comment)
                    for comment in ticket.comments
                    if comment.id == comment_id
                ),
                f"comment:{comment_id}",
            )
            if ticket.factory.tickets != "github" or not ticket.intake_label:
                self._park_rejected_split(ticket, pending, plan_url)
                return
            ticket = _refresh_split_ticket(ticket)
            parent_labels = self._parent_issue_labels(ticket, actions)
            check = self._auto_split_parts(
                ticket,
                pending.plan_text,
                comment_id=comment_id,
                plan_url=plan_url,
                parent_labels=parent_labels,
            )
            parts = check.parts
            if not parts:
                self._park_rejected_split(ticket, pending, plan_url, check.capped)
                return
            labels = self._split_labels(ticket, parent_labels)
            numbers: list[int] = []
            journeys = split_journeys(parts, _parent_journeys(ticket))
            design_refs = _parent_design_refs(ticket)
            contract = _parent_contract(ticket)
            for number, (part, depends) in enumerate(zip(parts, split_dependencies(parts)), 1):
                title, body = _render_split_child(
                    ticket,
                    contract=contract,
                    plan_url=plan_url,
                    comment_id=comment_id,
                    number=number,
                    part=part,
                    depends_on=tuple(numbers[ref - 1] for ref in depends),
                    journeys=journeys[number - 1],
                    design_refs=design_refs,
                    parent_labels=parent_labels,
                )
                child_issue = actions.file_issue(
                    ticket,
                    title,
                    body,
                    labels,
                    split_marker(comment_id, number),
                    pending.since,
                )
                self._record_split_lineage(ticket, child_issue)
                numbers.append(child_issue)
            actions.comment_once(
                ticket,
                split_comment(comment_id, tuple(numbers)),
                split_link_marker(comment_id),
            )
            self._mark_split_closing(ticket, comment_id)
        try:
            actions.close_pull(ticket)
        except AlreadyMergedShip:
            if self.log is not None:
                self.log(f"auto-split: {ticket.repo}#{ticket.ticket_id} merged before its PR closed; left open")
            return
        self._abandon_split(ticket, comment_id)

    def _record_split_lineage(self, ticket: TrackedTicket, child_issue: int) -> None:
        def record(connection: sqlite3.Connection) -> None:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS split_lineage (
                    repo TEXT NOT NULL,
                    child_issue INTEGER NOT NULL,
                    parent_issue INTEGER NOT NULL,
                    parent_pr INTEGER NOT NULL,
                    PRIMARY KEY (repo, child_issue)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO split_lineage (repo, child_issue, parent_issue, parent_pr)
                VALUES (?, ?, ?, ?) ON CONFLICT (repo, child_issue) DO NOTHING
                """,
                (ticket.repo.lower(), child_issue, int(_split_issue_number(ticket)), int(ticket.ticket_id)),
            )

        locked_write(self.connect, record, site="_record_split_lineage", ledger=self.port.lock_ledger)

    def _mark_split_closing(self, ticket: TrackedTicket, comment_id: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE ticket_state SET split_close_comment_id = ?
                WHERE repo = ? AND ticket_id = ?
                  AND workflow_state = 'plan-check' AND plan_check_comment_id = ?
                """,
                (comment_id, ticket.repo.lower(), ticket.ticket_id, comment_id),
            )
            connection.commit()

    def closing_split(self, ticket: TrackedTicket) -> bool:
        """True when this split filed every child, posted its link, and sent
        the parent PR's close, so a closed PR is the split's own close."""
        pending = self._pending_split(ticket)
        return pending is not None and pending.closing

    def _abandon_split(self, ticket: TrackedTicket, comment_id: str) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            written = write_workflow_state(
                connection,
                ticket.repo,
                ticket.ticket_id,
                "abandoned",
                source="plan-auto-split",
                at=self.queue.now(),
                guard="workflow_state = 'plan-check' AND plan_check_comment_id = ?",
                guard_args=(comment_id,),
                also={
                    "plan_check_comment_id": None,
                    "paused_plan_text": None,
                    "split_close_comment_id": None,
                },
            )
            if not written:
                connection.rollback()
                return
            closed = self.port._fail_abandoned_queued(connection)
            connection.commit()
        self.port._log_abandoned_jobs(closed)
        if self.log is not None:
            self.log(f"abandoned: {ticket.repo}#{ticket.ticket_id} split into intake issues")
        try:
            self.port._write_state_label(ticket, "abandoned")
        except RetryableStateError:
            self.port.record_poll_error(ticket.repo, ticket.ticket_id, "abandoned-label")

    def _plan_size(self, ticket: TrackedTicket, estimate: int, deletions: int | None) -> _PlanSize:
        criteria = len(_criteria_texts(ticket))
        max_lines = ticket.factory.plan_max_lines
        max_criteria = ticket.factory.plan_max_criteria
        factor = ticket.factory.plan_padding_factor
        effective = effective_estimate(estimate, deletions)
        padded = padded_estimate(effective, factor)
        stops = []
        if padded > max_lines:
            stops.append(f"padded {padded} over line {max_lines}")
        if criteria > max_criteria:
            stops.append(f"criteria {criteria} over line {max_criteria}")
        weighed = f" deletions={deletions} effective={effective}" if effective != estimate else ""
        return _PlanSize(
            reason=f"estimate={estimate}{weighed} x{padding_text(factor)}={padded} (line {max_lines}), "
            f"criteria={criteria} (line {max_criteria})",
            stop="; ".join(stops),
        )

    def _open_plan_check(
        self,
        ticket: TrackedTicket,
        comment: Comment,
        reported_round: int | None,
    ) -> str | None:
        """Move the ticket to plan-check for this plan comment, in one
        transaction. Returns the outcome when the comment is already settled
        (a replay, or stale-plan), None when the plan check is open."""
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                """
                SELECT outcome FROM plan_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id),
            ).fetchone()
            if prior is not None:
                connection.commit()
                return str(prior["outcome"])
            state = connection.execute(
                """
                SELECT workflow_state, plan_gap_count, plan_check_comment_id
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
            resuming = (
                state is not None
                and state["workflow_state"] == "plan-check"
                and state["plan_check_comment_id"] == comment.id
            )
            if (
                state is None
                or (state["workflow_state"] != "planning" and not resuming)
                or reported_round != int(state["plan_gap_count"]) + 1
            ):
                connection.commit()
                return "stale-plan"
            if not resuming:
                write_workflow_state(
                    connection,
                    ticket.repo,
                    ticket.ticket_id,
                    "plan-check",
                    source="plan-check",
                    at=self.queue.now(),
                    also={"plan_check_comment_id": comment.id},
                )
            connection.commit()
        return None

    def accepted_or_accepts(
        self, ticket: TrackedTicket, comment: Comment, reported_round: int | None
    ) -> bool:
        with self.connect() as connection:
            if connection.execute(
                """
                SELECT 1 FROM plan_events
                WHERE repo = ? AND ticket_id = ? AND comment_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id, comment.id),
            ).fetchone() is not None:
                return True
            state = connection.execute(
                """
                SELECT workflow_state, plan_gap_count, plan_check_comment_id
                FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        return (
            self.port._handled_outcome(ticket, comment.id) is None
            and state is not None
            and (
                state["workflow_state"] == "planning"
                or (
                    state["workflow_state"] == "plan-check"
                    and state["plan_check_comment_id"] == comment.id
                )
            )
            and reported_round == int(state["plan_gap_count"]) + 1
        )

    def latest_step(self, ticket: TrackedTicket) -> tuple[str, int] | None:
        with self.connect() as connection:
            lineage = step_lineage(connection, ticket.repo, ticket.ticket_id, ("plan",))
        if not lineage:
            return None
        return str(lineage[-1]["recipient"]), int(lineage[-1]["generation"])


def gap_of(comment: Comment) -> tuple[str, str] | None:
    """A plan comment's text and the item it left unmapped, or None when the
    comment is not a plan."""
    try:
        handoff = parse_comment(comment.body)
    except HandoffError:
        return None
    fields = handoff.as_dict()
    if fields["kind"] != "plan":
        return None
    return handoff.body.strip(), _unmapped(fields, handoff.body)


def _unmapped(fields: Mapping[str, str], body: str) -> str:
    if "unsat" in fields:
        return fields["unsat"]
    return "expected size" if plan_estimate(body) is None else "not named"
