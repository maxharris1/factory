"""The gate helpers outside Feeder: plan mode, intake trust, holds, critical path and tiers."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Literal, NamedTuple

from lib.branch_stack import OpenPull
from lib.dispatch.constants import TERMINAL_STATES
from lib.feeder.store import FEEDER_TABLE
from lib.feeder_gates import (
    FILE_PATH,
    GateLines,
    Progress,
    Ref,
    RefStatus,
    Wait,
    parse_gate_lines,
    path_matches,
    paths_collide,
    unfenced_lines,
)
from lib.orch_yml import OrchConfig, Project
from lib.queue import _has_table

if TYPE_CHECKING:
    from lib.feeder.runner import _Candidate
    from lib.feeder.template import IntakeIssue

LIGHT_PROD_FILES = 3
FULL_PROD_FILES = 5
LIGHT_TOTAL_PATHS = 4


def _holding(lines: GateLines, capped: bool) -> GateLines:
    """What a holder holds: a capped one keeps only its Conflicts with edges."""
    return GateLines(conflicts_with=lines.conflicts_with) if capped else lines


def gate_lines(issue: IntakeIssue) -> GateLines:
    """The ticket's gate lines, plus its Linear blocks relations."""
    lines = parse_gate_lines(issue.body, issue.repo)
    if not issue.blocked_by:
        return lines
    linear = {Ref("linear", issue.repo.lower(), key) for key, _ in issue.blocked_by}
    return replace(lines, blocked_by=lines.blocked_by | linear)


PlanMode = Literal["none", "light", "full"]

_TEST_SEGMENTS = frozenset({"test", "tests", "__tests__"})
_TEST_BASENAME_WORDS = frozenset({"test", "tests", "conftest"})
_BASENAME_WORD_SPLIT = re.compile(r"[_.*-]+")


def _normalize_path(path: str) -> str:
    while path.startswith("./"):
        path = path[2:]
    return path


def _is_test_or_doc_path(path: str) -> bool:
    normalized = _normalize_path(path.strip()).lower().rstrip("/")
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return False
    if parts[0] == "docs" or normalized.endswith(".md"):
        return True
    if any(part in _TEST_SEGMENTS for part in parts):
        return True
    basename = parts[-1]
    if ".spec." in basename:
        return True
    return any(word in _TEST_BASENAME_WORDS for word in _BASENAME_WORD_SPLIT.split(basename))


class PlanScope(NamedTuple):
    total: int
    production: int
    declared: bool


def _is_concrete_write(path: str) -> bool:
    return path.lower() != "n/a" and all(
        part not in (".", "..") and re.fullmatch(r"[\w.@+-]+", part)
        for part in path.split("/")
    )


def plan_scope(body: str, touches: Collection[str]) -> PlanScope:
    paths = set(touches)
    declared = bool(paths) and all(map(_is_concrete_write, paths))
    if not declared:
        paths.update(
            _normalize_path(match.group(1))
            for line in unfenced_lines(body)
            for match in FILE_PATH.finditer(line)
        )
    production = sum(1 for path in paths if not _is_test_or_doc_path(path))
    return PlanScope(len(paths), production, declared)


def plan_mode_for(body: str, plan_first: bool | None = None, *, risk: str = "low") -> PlanMode:
    """full when Plan first: yes, high risk, or >4 production files;
    light when 3-4 production files or 4+ total paths; none otherwise."""
    if plan_first or risk == "high":
        return "full"
    text = body or ""
    scope = plan_scope(text, parse_gate_lines(text, "").touches)
    if scope.production >= FULL_PROD_FILES:
        return "full"
    if scope.production >= LIGHT_PROD_FILES or scope.total >= LIGHT_TOTAL_PATHS:
        return "light"
    return "none"


def go_state_for(body: str, plan_first: bool | None = None, *, risk: str = "low") -> str:
    """building when plan_mode_for is none, else planning."""
    return "building" if plan_mode_for(body, plan_first, risk=risk) == "none" else "planning"


def intake_trusted(config: OrchConfig, project: Project) -> frozenset[str]:
    """Who may apply a project's intake signal."""
    intake = project.intake
    if intake is not None and intake.trusted is not None:
        return intake.trusted
    if project.linear_project_ids:
        # orch.yml keys Linear users as "linear:<user id>".
        return frozenset(key.removeprefix("linear:") for key in config.trusted_linear_users)
    return frozenset(config.trusted_logins)


def github_intake_label(project: Project, tickets: str | None) -> str | None:
    """The label the feeder reads a project's GitHub intake by, or None when it
    reads none. `tickets` is factory.md's tracker, None while it is unread."""
    intake = project.intake
    if intake is None or project.linear_project_ids or tickets not in (None, "github"):
        return None
    return intake.label


def assignee_allowed(project: Project, issue: IntakeIssue) -> bool:
    """Whether this Factory may take the ticket, by who it is assigned to.

    A GitHub issue counts only with exactly one assignee: with several, every
    Factory that reads it reaches the same answer, that nobody takes it."""
    if not project.linear_project_ids:
        logins = project.github_takers
        return logins is None or (
            len(issue.assignees) == 1 and issue.assignees[0].lower() in logins
        )
    allowlists = project.intake.linear_assignees if project.intake is not None else {}
    if not allowlists and not project.shared_repo:
        return True
    if issue.linear_project not in project.linear_project_ids:
        return False
    allowed = project.linear_takers(issue.linear_project)
    return allowed is None or (issue.assignee is not None and issue.assignee in allowed)


def ours_among_several(project: Project, issue: IntakeIssue) -> bool:
    """One of ours is among several GitHub assignees, so nobody takes the issue."""
    if project.linear_project_ids or not project.github_takers or len(issue.assignees) < 2:
        return False
    return any(login.lower() in project.github_takers for login in issue.assignees)


def _dependents_by_blocker(
    candidates: Sequence[_Candidate], eligible_gates: Mapping[Ref, GateLines], pull_of: Mapping[Ref, Ref]
) -> dict[Ref, set[Ref]]:
    owner = {c.ref: c.ref for c in candidates}
    owner.update({pull_of[c.ref]: c.ref for c in candidates if c.ref in pull_of})
    blocks: dict[Ref, set[Ref]] = {c.ref: set() for c in candidates}
    for dependent, lines in eligible_gates.items():
        for blocker in lines.blocked_by:
            if owner.get(blocker, dependent) != dependent:
                blocks[owner[blocker]].add(dependent)
    return blocks


def _with_dependents(blocks: Mapping[Ref, set[Ref]], seed: set[Ref]) -> set[Ref]:
    found = set(seed)
    pending = list(found)
    while pending:
        for dependent in blocks[pending.pop()] - found:
            found.add(dependent)
            pending.append(dependent)
    return found


def critical_path_counts(
    candidates: Sequence[_Candidate],
    blocks: Mapping[Ref, set[Ref]],
    unstarted: Collection[Ref],
    shared: Mapping[str, Collection[str]],
) -> dict[Ref, int]:
    counts: dict[Ref, int] = {}
    for c in candidates:
        assert c.project.intake is not None
        if not c.project.intake.critical_path_order:
            counts[c.ref] = 0
            continue
        own = shared.get(c.ref.repo, ())
        found = _with_dependents(blocks, blocks[c.ref] | {
            other.ref
            for other in candidates
            if other.ref in unstarted
            and other.ref.repo == c.ref.repo
            and _paths_meet(c.lines.touches, other.lines.touches, own)
        })
        found.discard(c.ref)
        counts[c.ref] = len(found)
    return counts


def effective_tiers(
    candidates: Sequence[_Candidate], blocks: Mapping[Ref, set[Ref]]
) -> dict[Ref, int | None]:
    own = {c.ref: c.own_tier for c in candidates}
    tiers: dict[Ref, int | None] = {}
    for c in candidates:
        found = [own[ref] for ref in _with_dependents(blocks, {c.ref})]
        tiers[c.ref] = min((tier for tier in found if tier is not None), default=None)
    return tiers


def _paths_meet(first: Collection[str], second: Collection[str], shared: Collection[str]) -> bool:
    return any(
        paths_collide(path, other)
        for path in first
        if not path_matches(shared, path)
        for other in second
        if not path_matches(shared, other)
    )


def _progress(statuses: Mapping[Ref, RefStatus], ref: Ref) -> Progress | None:
    status = statuses.get(ref)
    return None if status is None else status.progress


def _open_blockers(wait: Wait, home: str) -> str:
    return ", ".join(blocker.label(home) for blocker in wait.open_blockers)


def _factory_pull(connection: sqlite3.Connection, repo: str, pulls: Mapping[int, OpenPull]) -> bool:
    if any(pull.branch.startswith("factory/") for pull in pulls.values()):
        return True
    tracked = {
        str(number)
        for (number,) in connection.execute(
            f"SELECT pr_number FROM {FEEDER_TABLE} WHERE repo = ? AND pr_number IS NOT NULL", (repo,)
        )
    }
    if _has_table(connection, "ticket_state"):
        tracked |= {
            str(ticket)
            for (ticket,) in connection.execute(
                "SELECT ticket_id FROM ticket_state WHERE lower(repo) = ?"
                f" AND COALESCE(workflow_state, '') NOT IN ({','.join('?' * len(TERMINAL_STATES))})",
                (repo, *TERMINAL_STATES),
            )
        }
    return not tracked.isdisjoint(str(number) for number in pulls)
