"""The intake protocols, the run-loop types and the Feeder that runs one poll."""

from __future__ import annotations

import heapq
import json
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import partial
from math import inf
from types import MappingProxyType
from typing import Literal, NamedTuple, NoReturn, Protocol, TypeVar

from lib import attention, github_actions, intake_pause, lane_limit, live_settings, merged_sources, ownership
from lib.branch_stack import (
    ABANDONED_STACK_WAKE,
    Blocker,
    OpenPull,
    abandoned_stack_detail,
    classify_blocker,
    is_recoverable,
    predecessors,
    stack_wait,
    stacked_pulls,
)
from lib.device_pool import account_loads, free_slots, harness_placeable, placement_blocked, slots_in_use
from lib.device_sync import Blocked
from lib.dispatch.bookkeeping import LockLedger, bookkeeping_write, locked_write, must_write
from lib.dispatch.constants import OWN_CLOSE_SETTLE_SECONDS, TERMINAL_STATES
from lib.dispatch.holds import check_pin, mark_failed_pins, pin_key
from lib.dispatch.plan import (
    CYCLE_DEPTH,
    IssueAncestry,
    WrittenIssue,
    pending_split_plans,
    read_ancestry,
    read_split_ancestors,
    store_recovered_filings,
)
from lib.dispatch.schema import ensure_followup_depth_parks
from lib.dispatch.types import (
    BaseCheck,
    FailedCheck,
    ForeignTicketError,
    ParentFacts,
    ParentMerged,
    RetargetProof,
    StackParent,
)
from lib.dispatcher import Comment, TicketRef, TrackedTicket, safe_ship_error
from lib.evidence.ci import CIEvidence, MainRed, ci_evidence, main_green, main_red, run_logs_by_job
from lib.evidence.criteria import numbered
from lib.factory_md import FactoryContext
from lib.feeder.gates import (
    PlanMode,
    _dependents_by_blocker,
    _factory_pull,
    _holding,
    _open_blockers,
    _progress,
    _with_dependents,
    assignee_allowed,
    critical_path_counts,
    effective_tiers,
    gate_lines,
    github_intake_label,
    intake_trusted,
    ours_among_several,
    plan_mode_for,
)
from lib.feeder.store import (
    FED,
    FEEDER_TABLE,
    FEED_NOT_BEGUN,
    FINAL,
    HOLDING,
    IDLE_TABLE,
    IN_FLIGHT,
    NEVER_BEGUN,
    POLL_TABLE,
    SPLIT_CURSOR_TABLE,
    SPLIT_UNSETTLED_TABLE,
    STACK_RECOVERY_TABLE,
    UNSTARTED,
    _FINAL_SQL,
    _key_order,
    _merged_issues,
    ensure_tables,
    interrupted_feeds,
    last_feeder_poll,
    split_undecided,
)
from lib.feeder.template import (
    HELD_MARKER,
    ORCHESTRATOR,
    Defect,
    IntakeIssue,
    IntakeTemplate,
    IssueRecord,
    _bare_author,
    _brief,
    _existing_comment,
    _existing_decision,
    _go,
    _pull_body,
    _pull_title,
    _stack_line,
    _start_commit_message,
    _ticket_name,
    held_note,
    parse_intake,
)
from lib.feeder_gates import (
    ATTENTION_CRITICAL_PATH,
    ATTENTION_IDLE_BLOCKED,
    MAIN_FIX_LABEL,
    WAIT_REASONS,
    GateLines,
    Holds,
    PathPolicy,
    Progress,
    Ref,
    RefStatus,
    Wait,
    blocker_waits,
    closed_under_open_pull,
    github_ref,
    is_main_fix,
    labels,
    line_stop,
    linear_status,
    source_issue_closed_reason,
    stacked_lines,
)
from lib.followups import FollowupIssueSnapshot, has_marker, split_marker_plans, split_parent
from lib.journeys import NO_VERIFY, map_ids, map_problems, qa_plan
from lib.main_fix import (
    MAIN_FIX_TABLE,
    Close,
    Comment as MainFixComment,
    File,
    MainFixRow,
    MainRead,
    Overdue,
    Retire,
    close_comment,
    close_marker,
    decide,
    head_comment,
    head_marker,
    issue_body,
    issue_title,
    marked_issue_fate,
    marker,
    marker_in,
    needs_new_head,
    overdue_comment,
    overdue_marker,
    verified,
)
from lib.machines_yml import MachinesConfig
from lib.natural_intake import INTAKE_STATE_LABEL
from lib.orch_yml import OrchConfig, Project, resolve_job_timeout
from lib.poll.errors import FactoryVersionError
from lib.ownership import Owned
from lib.pr_title import read_sources
from lib.schema import AUT0_REPO
from lib import routing_settings
from lib.queue import (
    CLOSED_SOURCE_WAKE,
    PINS,
    RECIPIENTS,
    JobRequest,
    SQLiteJobQueue,
    VerifiedPin,
    _has_table,
    end_replaced_pin,
    pair_pin,
    pinned_blocked,
    rank,
    refresh_pin,
    set_ticket_priority,
    stamp_pin,
)
from lib.role_router import (
    RoutingConfig,
    RoutingError,
    ShareTable,
    build_role_for_ticket_type,
    central_routing,
    slot_pool,
)
from lib.split_parent import close_split_parent, split_evidence
from lib.verified_dependency import (
    VerifiedDependencyEvidence,
    VerifiedDependencyPolicy,
    VerifiedDependencyResult,
    evaluate_blocker_waits,
)
from lib.write_gate import WriteScopes, no_scope

_T = TypeVar("_T")
_R = TypeVar("_R")

SPLIT_CURSOR_OVERLAP_SECONDS = 120  # clock skew between orch and GitHub
SPLIT_RECHECK_SECONDS = 120  # GitHub search allows 30 reads a minute
SPLIT_RECHECK_MAX_PER_CYCLE = 5  # cap due rechecks per repo per poll to stay well under 30 req/min

FACTORY_LABEL = "factory"

INTAKE_REFUSED = "intake-refused"  # needs_attention reason
LINEAR_BRANCH_INVALID = "linear-branch-invalid"
TARGET_BRANCH_MISSING = "target-branch-missing"

LINEAR_PRIORITIES = (1, 2, 3, 4)  # Urgent, High, Medium, Low; 0 is no priority

# A fed ticket holds room until its job is queued, at most this long: a go
# the poller never acts on (say, an untrusted author) must not stall the
# feeder for its harness forever.
FED_PENDING_SECONDS = 600
_FED_WITHOUT_JOB = f"""
    SELECT COUNT(*) FROM {FEEDER_TABLE} AS item
    WHERE item.state = 'fed' AND item.fed_at > ?
      AND NOT EXISTS (
        SELECT 1 FROM jobs
        WHERE lower(jobs.repo) = item.repo
          AND jobs.ticket_id = item.ticket_id
          AND jobs.recipient != 'grok'
      )
"""

SKILL_WALK_READS = 64
CLAIM_SECONDS = 15 * github_actions.TIMEOUT_SECONDS

_FEED_BEGUN = (
    f"FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ? "
    f"AND (branch IS NOT NULL OR state IN ({','.join('?' * len(HOLDING))}))"
)
_CLOSED_ON_GREEN = (
    f"SELECT 1 FROM {MAIN_FIX_TABLE} WHERE repo = ? AND CAST(issue AS TEXT) = ? "
    "AND state IN ('closing', 'closed-unfed')"
)
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")

Log = Callable[[str], None]


class GitHubIntake(Protocol):
    """GitHub reads and writes the feeder needs. Tests pass a fake."""

    def github_intake(
        self, repo: str, label: str, takes: Callable[[IntakeIssue], bool] | None = None
    ) -> Sequence[IntakeIssue]: ...

    def branch_sha(self, repo: str, branch: str) -> str | None: ...

    def create_start_commit(self, repo: str, base_sha: str, message: str) -> str: ...

    def create_branch(self, repo: str, branch: str, sha: str) -> None: ...

    def find_pull(self, repo: str, branch: str) -> int | None: ...

    def branch_pulls(self, repo: str, branch: str) -> Sequence[int]: ...

    def ahead_commits(self, repo: str, base: str, tip: str) -> Sequence[str]: ...

    def open_pull_commits(self, repo: str) -> Mapping[int, OpenPull]: ...

    def pull_commits(self, repo: str, base: str, head: str) -> Collection[str]: ...

    def pull_state(self, repo: str, number: int) -> str: ...

    def pull_base(self, repo: str, number: int) -> str: ...

    def pull_landing(self, repo: str, number: int) -> ParentFacts: ...

    def open_draft_pull(
        self, repo: str, *, branch: str, base: str, title: str, body: str
    ) -> int: ...

    def pull_body(self, repo: str, number: int) -> str: ...

    def pull_owner_facts(self, repo: str, number: int) -> tuple[str, str]: ...

    def own_login(self) -> str: ...

    def set_pull_body(self, repo: str, number: int, body: str) -> None: ...

    def add_labels(self, repo: str, number: int, labels: Sequence[str]) -> None: ...

    def comments(self, repo: str, number: int) -> Sequence[Comment]: ...

    def post_comment(self, repo: str, number: int, body: str) -> str: ...

    def ref_statuses(self, refs: Collection[Ref]) -> Mapping[Ref, RefStatus]: ...

    def base_checks(self, repo: str, branch: str) -> Mapping[str, BaseCheck]: ...

    def tree_paths(self, repo: str, sha: str, path: str = "") -> tuple[Sequence[str], bool]: ...

    def dir_names(self, repo: str, path: str, sha: str) -> Sequence[str]: ...

    def file_repo_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: tuple[str, ...],
        marker: str,
        since: float,
        *,
        before_post: Callable[[], None],
    ) -> int: ...

    def marked_issues(self, repo: str, marker: str, since: float) -> tuple[int, ...]: ...

    def close_issue(
        self, repo: str, number: int, comment: str | None, *, completed: bool = False
    ) -> None: ...

    def remove_issue_label(self, repo: str, number: int, label: str) -> None: ...

    def closed_issues_since(self, repo: str, since: float) -> Sequence[IssueRecord]: ...

    def split_children(self, repo: str, parent: int) -> Sequence[IssueRecord]: ...

    def issue_record(self, repo: str, number: int) -> IssueRecord: ...

    def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot: ...

    def issue_has_marker(self, repo: str, number: int, marker: str) -> bool: ...

    def open_labelled(self, repo: str, label: str) -> Sequence[IssueRecord]: ...

    def post_issue_comment_once(self, repo: str, number: int, body: str, marker: str) -> str: ...

    def issue_state(self, repo: str, number: int) -> str: ...

    def failed_run_logs(self, repo: str, run_id: str) -> Mapping[str, str]: ...


class _ClaimLost(Exception):
    pass


class _FiledElsewhere(Exception):
    pass


class LinearIntake(Protocol):
    def linear_intake(
        self,
        project_ids: frozenset[str],
        state: str,
        assignees: Mapping[str, frozenset[str]],
    ) -> Sequence[IntakeIssue]: ...

    def linear_comments(self, issue_id: str) -> Sequence[Comment]: ...

    def post_linear_comment(self, issue_id: str, body: str) -> str: ...


class FanOut(Protocol):
    """Runs read over items, maybe in parallel. Results come back in input
    order; an Exception a read raises is that item's result."""

    def __call__(self, items: Sequence[_T], read: Callable[[_T], _R]) -> list[_R | Exception]: ...


def inline_fan_out(items: Sequence[_T], read: Callable[[_T], _R]) -> list[_R | Exception]:
    outcomes: list[_R | Exception] = []
    for item in items:
        try:
            outcomes.append(read(item))
        except Exception as exc:
            outcomes.append(exc)
    return outcomes


@dataclass(frozen=True)
class FeedReport:
    fed: tuple[TicketRef, ...] = ()
    eligible: int = 0
    waiting: int = 0
    blocked: int = 0
    errors: int = 0
    refused: int = 0
    natural_queued: int = 0


@dataclass
class _MainLine:
    project: Project
    label: str
    required: tuple[str, ...]
    read: MainRead
    hold: Wait | None = None


@dataclass
class _Candidate:
    project: Project
    context: FactoryContext
    issue: IntakeIssue

    lines: GateLines = GateLines()
    template: IntakeTemplate = IntakeTemplate()
    unblocks: int = 0
    effective_tier: int | None = None

    @property
    def harness(self) -> str:
        return self.context.config.builder_harness

    @property
    def base(self) -> str | None:
        if self.template.target_branch is not None:
            return self.template.target_branch
        intake = self.project.intake
        if intake is not None and intake.base_branches and self.issue.linear_project is None:
            return None
        return self.project.base_for(self.issue.linear_project) or self.context.config.base_branch

    @property
    def target_source(self) -> str:
        return "project" if self.template.target_branch is None else "ticket"

    @property
    def line(self) -> tuple[str, str | None]:
        return (self.project.repo.lower(), self.base)

    @property
    def own_tier(self) -> int | None:
        intake = self.project.intake
        assert intake is not None
        labels = {label.lower() for label in self.issue.labels}
        for index, label in enumerate(intake.priority_labels):
            if label.lower() in labels:
                return index
        if intake.priority_from_linear and self.issue.priority in LINEAR_PRIORITIES:
            return LINEAR_PRIORITIES.index(self.issue.priority)
        return 0 if self.issue.urgent else None

    @property
    def ref(self) -> Ref:
        return Ref(self.issue.tracker, self.issue.repo.lower(), self.issue.key)  # type: ignore[arg-type]

    def order(self) -> tuple[bool, int, int, int, float, tuple[int, int, str]]:
        return (
            *rank(tier=self.effective_tier, urgent=self.issue.urgent, resume=False, bug=self.issue.bug,
                  unblocks=self.unblocks),
            self.issue.created_at,
            _key_order(self.issue.key),
        )


@dataclass(frozen=True)
class _Holder:
    """A fed ticket's feeder row: its gate lines, PR, whether its PR ended
    (`released`), its dispatcher ticket, whether it last held as capped and
    whether its PR's status is still read (`watch`: unreleased, or fed or
    done, so a later abandoned label retires it), and whether a feed of it
    began on verified proof (`verified`)."""

    lines: GateLines
    pull: Ref | None
    released: bool
    ticket: tuple[str, str] | None
    capped_release: bool
    watch: bool
    in_flight: bool
    go_id: str | None
    verified: bool


class _GoRecovery(NamedTuple):
    accepted: dict[Ref, str]
    unreadable: set[Ref]
    errors: int


class _StateWrite(NamedTuple):
    # Field order is the parameter order of the UPDATE in Feeder._set_states.
    state: str
    error: str | None
    reason: str | None
    repo: str
    issue: str


class _DepthPark(NamedTuple):
    label_applied_at: float | None
    released: bool


def validate_linear_branch(branch: object, *, issue_key: str | None = None) -> str | None:
    ticket = issue_key or "Linear issue"
    if not isinstance(branch, str) or not branch:
        return f"{ticket} has no gitBranchName (got {branch!r})"
    name = f"{ticket} gitBranchName {branch!r}"
    if any(ch.isspace() for ch in branch):
        return f"{name} contains whitespace"
    if ".." in branch:
        return f"{name} contains '..'"
    if branch.startswith("refs/"):
        return f"{name} must be a branch name without the 'refs/' prefix"
    if not _BRANCH.fullmatch(branch) or not github_actions._github_branch(branch):
        return f"{name} is not a valid feeder branch name"
    if issue_key is not None and not ownership.names_ticket(branch, issue_key):
        return f"{name} must name ticket {issue_key}"
    return None


def _linear_id(issue: IntakeIssue) -> str | None:
    """The id to read the issue's comments by. A blank one finds none, which would pass for no go."""
    return issue.linear_id if issue.linear_id and issue.linear_id.strip() else None


def _has_backlog_label(context: FactoryContext, issue: IntakeIssue) -> bool:
    backlog = context.config.follow_up_backlog_label.casefold()
    return issue.tracker == "github" and any(label.casefold() == backlog for label in issue.labels)


def _in_backlog(context: FactoryContext, issue: IntakeIssue) -> bool:
    return context.config.mode is not None and _has_backlog_label(context, issue)


def _ticket_ref(repo: str, value: str) -> Ref:
    number = value.removeprefix("#")
    return github_ref(repo, number) if number.isdigit() else Ref("linear", repo.lower(), value)


def _state_write(
    candidate: _Candidate, state: str, *, error: str | None = None, reason: str | None = None
) -> _StateWrite:
    return _StateWrite(state, error, reason, candidate.issue.repo.lower(), candidate.issue.key)


def _logged_error(exc: Exception) -> str:
    summary = getattr(exc, "stderr_summary", None)
    return safe_ship_error(exc) + (f" (stderr: {summary})" if summary else "")


class _Held(Exception):
    def __init__(self, wait: Wait, pull: int | None = None):
        super().__init__(wait.reason)
        self.wait = wait
        self.pull = pull  # the ticket's open PR, when the feed found one


class _SplitParent(Exception):
    def __init__(self, evidence: str):
        super().__init__(evidence)
        self.evidence = evidence


def resolve_verify_dir(github: GitHubIntake, repo: str, verify: str, sha: str) -> str:
    tail = f"/{verify}/SKILL.md"
    folders = [""]
    best: str | None = None
    reads = 0
    while folders and (best is None or folders[0] < best):
        if reads == SKILL_WALK_READS:
            raise RuntimeError(f"verify skill {verify} not found in {SKILL_WALK_READS} tree reads")
        prefix = heapq.heappop(folders)
        folder = prefix.removesuffix("/")
        tree, truncated = github.tree_paths(repo, sha, folder)
        reads += 1
        paths = [prefix + path for path in tree]
        if truncated:
            for name in github.dir_names(repo, folder, sha):
                if name.endswith("/"):
                    heapq.heappush(folders, prefix + name)
                else:
                    paths.append(prefix + name)
        best = min((path for path in (*paths, best) if path and ("/" + path).endswith(tail)), default=None)
    if best is None:
        raise RuntimeError(f"verify skill {verify} not found at {sha}")
    return best.removesuffix("/SKILL.md")


def _dispatcher_merged(connection: sqlite3.Connection, repo: str, pr_number: str) -> bool:
    """The dispatcher's merge already queued the source, or predates merged_sources and must not."""
    if not _has_table(connection, "ticket_state"):
        return False
    row = connection.execute(
        "SELECT 1 FROM ticket_state WHERE repo = ? AND ticket_id = ? AND workflow_state = 'merged'",
        (repo.lower(), pr_number),
    ).fetchone()
    return row is not None


def _no_verified_evidence(
    pair: tuple[Ref, Ref], policy: VerifiedDependencyPolicy
) -> VerifiedDependencyEvidence:
    return VerifiedDependencyEvidence()


def _never(*args: object) -> bool:
    return False


@dataclass(frozen=True)
class VerifiedPins:
    """The (consumer, blocker) edges enrolled in verified dependencies, and their evidence reader.

    The pins of a consumer's `paired` edges go stale together, and only `claim_checked` claims its work. `refuses`
    holds a consumer at intake when no blocker does, as when they all completed natively.
    """

    policies: Mapping[tuple[Ref, Ref], VerifiedDependencyPolicy] = MappingProxyType({})
    read_evidence: Callable[
        [tuple[Ref, Ref], VerifiedDependencyPolicy], VerifiedDependencyEvidence
    ] = _no_verified_evidence
    paired: Callable[[tuple[Ref, Ref]], bool] = _never
    refuses: Callable[[Ref, GateLines], bool] = _never


class _PinDecision(NamedTuple):
    blocker: Ref
    policy: VerifiedDependencyPolicy
    result: VerifiedDependencyResult
    at: float

    @property
    def fresh_until(self) -> float:
        return self.at + self.policy.max_read_age_seconds


def _live_fresh_pins(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Fresh pins of tickets with work out, not of interrupted feeds: their retry gates them."""
    ticket = "repo = pin.repo AND ticket_id = pin.ticket_id"
    open_work = f"EXISTS (SELECT 1 FROM {FEEDER_TABLE} WHERE {ticket} AND state IN {FED} AND released = 0)"
    columns = {row[1] for row in connection.execute("PRAGMA table_info(ticket_state)")}
    if {"repo", "ticket_id", "workflow_state"} <= columns:
        tracked = f"SELECT 1 FROM ticket_state WHERE {ticket}"
        ended = ", ".join(repr(state) for state in sorted(TERMINAL_STATES))
        open_work = f"({open_work} OR EXISTS ({tracked})) AND NOT EXISTS ({tracked} AND workflow_state IN ({ended}))"
    return connection.execute(
        f"""SELECT * FROM {PINS} AS pin WHERE state = 'fresh' AND ({open_work} OR EXISTS (
            SELECT 1 FROM jobs WHERE lower(repo) = pin.repo AND ticket_id = pin.ticket_id
              AND state IN ('queued', 'running') AND recipient != 'grok'
        ))"""
    ).fetchall()


def _check_proof_fresh(pins: Sequence[_PinDecision], now: float, repo: str, number: int) -> None:
    """Hold a verified feed whose proof ran out, so the next poll reads it again."""
    expired = [pin.blocker.label(repo) for pin in pins if pin.fresh_until <= now]
    if expired:
        raise _Held(Wait(f"verified proof for {', '.join(expired)} expired before the feed finished"), number)


class Feeder:
    def __init__(
        self,
        queue: SQLiteJobQueue,
        config: OrchConfig,
        machines: MachinesConfig | None,
        *,
        github: GitHubIntake,
        linear: LinearIntake | None,
        factory_for: Callable[[Project], FactoryContext],
        head: Callable[[], str | None],
        log: Log | None = None,
        fan_out: FanOut = inline_fan_out,
        write_scope: WriteScopes = no_scope,
        verified_pins: VerifiedPins | None = None,
    ):
        self.queue = queue
        self.config = config
        self.machines = machines
        self.head = head
        self.github = github
        self.linear = linear
        self.factory_for = factory_for
        self.fan_out = fan_out
        self.write_scope = write_scope
        self.verified_pins = verified_pins or VerifiedPins()
        self.log = log or (lambda line: None)
        self._base_notes: set[tuple[str, int, str, str, str]] = set()
        self._assignee_notes: set[tuple[str, str, tuple[str, ...]]] = set()
        self._main_fix_notes: set[tuple[str, int]] = set()
        self._held_notes: set[tuple[str, int]] = set()
        self._shared = frozenset(project.repo.lower() for project in config.projects if project.shared_repo)
        self._not_ours: dict[tuple[str, str], str] = {}  # this poll's held tickets, and why
        self._unread: set[str] = set()  # repos whose intake this poll could not list
        self._linear_branch_holds: dict[tuple[str, str], str] = {}
        self._linear_pulls_unread: set[tuple[str, str]] = set()
        # Tickets whose issue read as closed, until a read finds otherwise or the row retires.
        self.unsettled_closures: set[tuple[str, str]] = set()
        self.ledger: LockLedger | None = None
        with self.queue.connect() as connection:
            ensure_tables(connection)
            ensure_followup_depth_parks(connection)

    @property
    def projects(self) -> tuple[Project, ...]:
        return tuple(project for project in self.config.projects if project.intake is not None)

    # -- one poll ------------------------------------------------------------

    def feed_once(self) -> FeedReport:
        now = self.queue.now()
        self._not_ours, self._unread = {}, set()
        self._linear_branch_holds, self._linear_pulls_unread = {}, set()
        if not self._retire_abandoned():
            self.log("feeder: abandoned rows not retired, orch.db is locked; retrying next poll")
        contexts, context_errors = self._contexts()
        context_errors += self._close_split_parents(contexts, now)
        context_errors += self._close_merged_sources(contexts)
        mains, main_errors = self._main_reads(contexts)
        main_errors += self._file_main_fixes(mains, now)
        candidates, read_repos, read_errors = self._candidates(contexts)
        read_errors += context_errors + main_errors
        if not self._record_seen(candidates, read_repos, now):
            self.log("feeder: intake not recorded, orch.db is locked; feeding next poll")
            return FeedReport(eligible=len(candidates), errors=read_errors + 1)
        self._mark_done()
        read_errors += self._recover_interrupted(candidates, read_repos)
        with self.queue.connect() as connection:
            paused = intake_pause.read(connection)
        rows = {c.ref: self._row(c) for c in candidates}
        states = {ref: row["state"] for ref, row in rows.items()}
        begun = {ref for ref, row in rows.items() if row["branch"] is not None}
        pulls = {
            ref: github_ref(ref.repo, row["pr_number"])
            for ref, row in rows.items() if row["pr_number"] is not None and states[ref] not in FINAL
        }
        split = {c.ref for c in candidates if states[c.ref] == "split-parent"}
        pending = {
            ref for ref, state in states.items()
            if state in UNSTARTED or (state in IN_FLIGHT and ref not in begun)
        }
        linear_holds, linear_errors = self._linear_holds(
            [c for c in candidates if states[c.ref] not in FINAL and c.ref not in split], rows
        )
        refusable = pending - begun - linear_holds.keys()
        malformed = {c.ref for c in candidates if c.ref in refusable and c.template.defects}
        unfed = split | linear_holds.keys()
        targets, target_errors = self._target_holds(candidates, begun, unfed | malformed, read_repos, now)
        parent_holds, parent_errors = self._stack_parents(
            candidates, pending, begun, unfed | malformed | targets.keys()
        )
        targets.update(parent_holds)
        unread, unlanded, map_errors = self._add_map_defects(
            candidates, states, targets.keys() | begun | linear_holds.keys()
        )

        def refusals() -> set[Ref]:
            return {
                candidate.ref
                for candidate in candidates
                if candidate.ref in refusable
                and candidate.template.defects
                and candidate.ref not in split
            }

        waits, critical, holds, recovery, gate_read, unblocks, tiers, pins = self._gates(
            candidates, states, pulls, read_repos - self._unread,
            refusals() | unfed, unlanded.keys() & refusable - split,
        )
        pin_errors = self._recheck_pins()
        for candidate in candidates:
            if candidate.ref in unlanded and candidate.ref not in waits:
                template = candidate.template
                candidate.template = replace(template, defects=template.defects + unlanded[candidate.ref])
        refused = refusals()
        skip = refused | split
        writes = [self._refuse(candidate) for candidate in candidates if candidate.ref in refused]
        writes += [_state_write(c, "eligible") for c in candidates if c.ref in unread - skip]
        self._sync_intake_attention(
            [c for c in candidates if c.ref in refused], read_repos, now
        )
        stops, stop_errors = self._line_stops(candidates, begun, refused | unfed | targets.keys(), mains)
        for candidate in candidates:
            candidate.unblocks = unblocks[candidate.ref]
            candidate.effective_tier = tiers[candidate.ref]
        self._record_priority(candidates, now)
        if gate_read:
            self._sync_attention(waits, critical, read_repos, read_errors == 0, now)
        central, share_table = self._live_routing()
        build_harnesses = {
            candidate.ref: self._candidate_build_harnesses(candidate, central, share_table)
            for candidate in candidates
        }
        review_harnesses = {
            candidate.ref: self._candidate_review_harnesses(candidate, central, share_table)
            for candidate in candidates
        }
        all_build = {h for hs in build_harnesses.values() for h in hs}
        room, shared_devices = self._room_and_sharing(all_build, now)
        share_room = self._share_room(candidates, now, harnesses_for=build_harnesses)
        fed: list[TicketRef] = []
        waiting = 0
        blocked = 0
        blocked_on: list[tuple[_Candidate, Wait]] = []
        held_pulls: dict[Ref, int] = {}
        busy = {candidate.ref.repo for candidate in candidates} if paused else set()
        errors = read_errors + stop_errors + target_errors + parent_errors + map_errors + recovery.errors
        errors += linear_errors + pin_errors
        if not gate_read:
            errors += 1
        order = sorted(candidates, key=lambda item: (
            item.ref not in recovery.accepted, states[item.ref] not in IN_FLIGHT, *item.order()
        ))
        while order:
            candidate = next(
                (c for c in order if states[c.ref] in IN_FLIGHT or share_room.get(c.ref.repo, 0) > 0),
                order[0],
            )
            order.remove(candidate)
            branch_problem = linear_holds.get(candidate.ref)
            if candidate.ref in skip or candidate.ref in unread or (
                candidate.ref in recovery.unreadable and branch_problem is None
            ):
                continue
            state = self._state(candidate)
            if state in FINAL:
                continue
            accepted_go = recovery.accepted.get(candidate.ref)
            if branch_problem is not None:
                # A go that was posted, or may have been, keeps the state that holds the ticket's paths.
                if accepted_go is None and candidate.ref not in recovery.unreadable:
                    writes.append(_state_write(candidate, "waiting-blocked", reason=branch_problem))
                blocked += 1
                continue
            aliases = (pulls[candidate.ref],) if candidate.ref in pulls else ()
            wait = None
            if candidate.ref not in begun:
                wait = targets.get(candidate.ref) or line_stop(stops.get(candidate.line), candidate.issue.labels)
            if wait is None and accepted_go is None:
                wait = waits.get(candidate.ref) or holds.collision(candidate.ref, candidate.lines, aliases)
            if wait is not None:
                writes.append(_state_write(candidate, "waiting-blocked", reason=wait.reason))
                if wait.open_blockers and candidate.ref.tracker == "github":
                    blocked_on.append((candidate, wait))
                blocked += 1
                continue
            eligible_builders = build_harnesses[candidate.ref]
            eligible_reviewers = review_harnesses[candidate.ref]
            builder_refused = bool(eligible_builders) and all(
                h in self.config.refused_harnesses for h in eligible_builders
            )
            reviewer_refused = bool(eligible_reviewers) and all(
                h in self.config.refused_harnesses for h in eligible_reviewers
            )
            if builder_refused or reviewer_refused:
                refused_role = (
                    f"builder harness {', '.join(eligible_builders)}"
                    if builder_refused
                    else f"reviewer harness {', '.join(eligible_reviewers)}"
                )
                reason = f"{refused_role} is in refused_harnesses"
                if accepted_go is None:
                    writes.append(_state_write(candidate, "waiting-blocked", reason=reason))
                blocked += 1
                self.log(f"feeder: {candidate.issue.repo}#{candidate.issue.key} refused: {reason}")
                continue
            if paused and candidate.ref not in begun:
                writes.append(_state_write(candidate, "waiting-blocked", reason=paused.reason))
                blocked += 1
                continue
            chosen = next((h for h in eligible_builders if room.get(h, 0) > 0), None)
            if chosen is None:
                if state not in IN_FLIGHT:
                    writes.append(_state_write(candidate, "waiting-capacity"))
                busy.add(candidate.ref.repo)
                waiting += 1
                continue
            affected = [h for h in room if h == chosen or h in shared_devices.get(chosen, ())]
            for h in affected:
                room[h] -= 1
            sharing = holds.co_holders(candidate.ref, candidate.lines)
            if accepted_go is None:
                holds.take(candidate.ref, aliases, candidate.lines)
            self._go_published = accepted_go is not None
            try:
                with self.write_scope(candidate.issue.repo, issue=candidate.issue.key):
                    ref = self._feed(
                        candidate, now, holds, accepted_go,
                        pins.get(candidate.ref, ()) if accepted_go is None else (),
                    )
            except _Held as held:
                if accepted_go is None:
                    holds.drop(candidate.ref)
                    writes.append(_state_write(candidate, "waiting-blocked", reason=held.wait.reason))
                    if held.pull is not None:
                        held_pulls[candidate.ref] = held.pull
                for h in affected:
                    room[h] += 1
                blocked += 1
                continue
            except _SplitParent as refusal:
                for h in affected:
                    room[h] += 1
                if accepted_go is not None:
                    continue
                holds.drop(candidate.ref)
                reason = f"already split into parts ({refusal.evidence})"
                writes.append(_state_write(candidate, "split-parent", reason=reason))
                self.log(f"feeder: {candidate.issue.repo}#{candidate.issue.key} refused: {reason}")
                continue
            except ForeignTicketError:
                if not self._go_published:
                    holds.drop(candidate.ref)
                for h in affected:
                    room[h] += 1
                continue
            except Exception as exc:  # one ticket's failure never stops the poll
                if not self._go_published:
                    holds.drop(candidate.ref)
                errors += 1
                writes.append(_state_write(candidate, "error", error=safe_ship_error(exc)))
                self.log(
                    f"feeder: {candidate.issue.repo}#{candidate.issue.key} "
                    f"not fed yet: {_logged_error(exc)}"
                )
                continue
            if ref is None:
                holds.drop(candidate.ref)
                for h in affected:
                    room[h] += 1
                self.log(
                    f"feeder: {candidate.issue.repo}#{candidate.issue.key} not fed: "
                    "its PR was closed or merged"
                )
                continue
            fed.append(ref)
            busy.add(candidate.ref.repo)
            if candidate.ref.repo in share_room:
                share_room[candidate.ref.repo] -= 1
            self.log(f"feeder: fed {candidate.issue.repo}#{candidate.issue.key} as {ref.ticket_id}")
            if sharing:
                shares = "; ".join(
                    f"{path} with {labels(holders, candidate.ref.repo)}"
                    for path, holders in sharing.items()
                )
                self.log(f"feeder: {candidate.issue.repo}#{candidate.issue.key} shares {shares}")
        self._set_states(writes)
        branch_held = self._linear_branch_holds.keys() | self._linear_pulls_unread
        errors += self._note_held(
            [c for c in candidates if (c.ref.repo, c.ref.key) not in branch_held], writes, held_pulls
        )
        if gate_read:
            self._sync_idle(blocked_on, busy, read_repos, now)
        natural_queued, natural_errors = (0, 0) if paused else self._feed_natural_intake(contexts)
        errors += natural_errors
        self._sync_not_ours(candidates, {project.repo.lower() for project, _ in contexts}, paused, now)
        self._sync_linear_branches(candidates, read_repos - self._unread, paused, now)
        return FeedReport(
            fed=tuple(fed),
            eligible=len(candidates),
            waiting=waiting,
            blocked=blocked,
            errors=errors,
            refused=len(refused),
            natural_queued=natural_queued,
        )

    def _note_held(
        self, candidates: Sequence[_Candidate], writes: Sequence[_StateWrite], held_pulls: Mapping[Ref, int]
    ) -> int:
        parked = {(w.repo, w.issue): w.reason for w in writes if w.state == "waiting-blocked"}
        errors = 0
        for candidate in candidates:
            issue, repo = candidate.issue, candidate.project.repo
            reason = parked.get((issue.repo.lower(), issue.key))
            if reason is None:
                continue
            number = None
            try:
                number = held_pulls.get(candidate.ref) or self._begun_pull(candidate)
                if number is None or (repo, number) in self._held_notes:
                    continue
                if self.github.pull_state(repo, number) != "open":
                    continue
                self._check_linear_pull(issue, number)
                body = self.github.pull_body(repo, number) if candidate.project.shared_repo else None
                with self.write_scope(issue.repo, issue=issue.key, body=body):
                    self.github.post_issue_comment_once(repo, number, held_note(reason), HELD_MARKER)
            except (ForeignTicketError, _Held):
                continue
            except Exception as exc:
                errors += 1
                pull = f"{repo} PR" + (f" #{number}" if number else f" of {_ticket_name(issue)}")
                self.log(f"feeder: {pull} not marked held yet: {_logged_error(exc)}")
                continue
            self._held_notes.add((repo, number))
        return errors

    def _begun_pull(self, candidate: _Candidate) -> int | None:
        """The PR a feed that began opened, also when its number was never recorded. None, with no
        read of GitHub, before a feed began."""
        row = self._row(candidate)
        if row["pr_number"] is not None:
            return int(row["pr_number"])
        if row["branch"] is None:
            return None
        if candidate.project.shared_repo:
            return self._own_pull(candidate.issue, row["branch"])[0]
        return self._reusable_pull(candidate, row, row["branch"])

    def _reusable_pull(self, candidate: _Candidate, row: sqlite3.Row, branch: str) -> int | None:
        issue, repo = candidate.issue, candidate.project.repo
        tracked = row["ticket_id"] or (issue.key if issue.tracker == "linear" else None)
        number = self._tracked_open_pull(repo, tracked)
        return self.github.find_pull(repo, branch) if number is None else number

    def _retire_abandoned(self) -> bool:
        """A fed or done row whose ticket the dispatcher abandoned is abandoned, or split-parent if auto-split."""
        with self.queue.connect() as connection:
            if not _has_table(connection, "ticket_state"):
                return True
            columns = {row[1] for row in connection.execute("PRAGMA table_info(ticket_state)")}
            if not {"repo", "ticket_id", "workflow_state"} <= columns:
                return True
            split = "0"
            if _has_table(connection, "ticket_transitions"):
                split = """EXISTS (
                    SELECT 1 FROM ticket_transitions AS transition
                    WHERE lower(transition.repo) = feed.repo AND transition.ticket_id = feed.ticket_id
                      AND transition.to_state = 'abandoned' AND transition.source = 'plan-auto-split'
                )"""
            found = connection.execute(
                f"""
                SELECT feed.repo, feed.issue, feed.pr_number, {split}
                FROM {FEEDER_TABLE} AS feed
                WHERE feed.state IN ({",".join("?" * len(FED))}) AND feed.ticket_id IS NOT NULL
                  AND EXISTS (
                    SELECT 1 FROM ticket_state AS ticket
                    WHERE lower(ticket.repo) = feed.repo AND ticket.ticket_id = feed.ticket_id
                      AND ticket.workflow_state = 'abandoned'
                  )
                """,
                FED,
            ).fetchall()
        if not found:
            return True
        retired = [
            (repo, issue, "split-parent", f"split into parts on PR #{pull}") if is_split
            else (repo, issue, "abandoned", "ticket abandoned")
            for repo, issue, pull, is_split in found
        ]

        def work(connection: sqlite3.Connection) -> None:
            connection.executemany(
                f"UPDATE {FEEDER_TABLE} SET state = ?, waiting_reason = ?, released = 1, error = NULL "
                f"WHERE repo = ? AND issue = ? AND state IN ({','.join('?' * len(FED))})",
                [(state, reason, repo, issue, *FED) for repo, issue, state, reason in retired],
            )

        if not bookkeeping_write(
            self.queue.connect, work, site="_retire_abandoned", ledger=self.ledger
        ):
            return False
        for repo, issue, _, reason in retired:
            self.log(f"feeder: retired {repo}#{issue}: {reason}")
        return True

    def _contexts(self) -> tuple[list[tuple[Project, FactoryContext]], int]:
        found: list[tuple[Project, FactoryContext]] = []
        errors = 0
        projects = self.projects
        for project, context in zip(projects, self.fan_out(projects, self.factory_for)):
            if isinstance(context, FactoryVersionError) or self._bound_elsewhere(project):
                continue
            if isinstance(context, Exception):
                errors += 1
                self.log(f"feeder: cannot read intake for {project.repo}: {safe_ship_error(context)}")
                continue
            intake = project.intake
            assert intake is not None
            reserved = context.config.mode is not None or context.config.followup_max_depth is not None
            if reserved and any(
                label and label.casefold() == context.config.follow_up_backlog_label.casefold()
                for label in (intake.label, intake.natural_label)
            ):
                errors += 1
                self.log(f"feeder: {project.repo} follow_up.backlog_label equals the intake label")
                continue
            found.append((project, context))
        return found, errors

    def _close_split_parents(
        self, contexts: Sequence[tuple[Project, FactoryContext]], now: float
    ) -> int:
        errors = 0
        for project, context in contexts:
            label = github_intake_label(project, context.config.tickets)
            if label is None or self._bound_elsewhere(project):
                continue
            errors += self._close_repo_split_parents(project, label, now)
        return errors

    def _trusted_authors(self, project: Project) -> frozenset[str]:
        return frozenset(
            login.lower() for login in intake_trusted(self.config, project) | self.config.trusted_logins.keys()
        )

    def _trusted_parts(
        self, project: Project, parent: int, children: Iterable[IssueRecord]
    ) -> list[IssueRecord]:
        """The children whose `Split from` line counts: a trusted login wrote the
        issue, or split_lineage records the split."""
        trusted = self._trusted_authors(project)
        with self.queue.connect() as connection:
            return [
                child for child in children
                if (child.author or "").lower() in trusted
                or any(
                    ancestor.parent_issue == parent
                    for ancestor in read_split_ancestors(connection, project.repo, child.number)[:1]
                )
            ]

    def _close_repo_split_parents(self, project: Project, label: str, now: float) -> int:
        from lib.poll_source import QuotaDeferred

        repo = project.repo
        trusted_parts = partial(self._trusted_parts, project)
        key = repo.lower()
        with self.queue.connect() as connection:
            row = connection.execute(
                f"SELECT at FROM {SPLIT_CURSOR_TABLE} WHERE repo = ?", (key,)
            ).fetchone()
            pending = dict(connection.execute(
                f"SELECT parent, checked_at FROM {SPLIT_UNSETTLED_TABLE} WHERE repo = ?", (key,)
            ).fetchall())
            fresh = {
                int(issue) for (issue,) in connection.execute(
                    f"SELECT issue FROM {FEEDER_TABLE} WHERE repo = ? AND tracker = 'github' "
                    "AND state = 'split-parent' AND split_noted = 0",
                    (key,),
                ) if str(issue).isdigit()
            }
            if row is not None:
                cursor = float(row[0])
            else:
                last = last_feeder_poll(connection)
                cursor = now if last is None else last - SPLIT_CURSOR_OVERLAP_SECONDS
        try:
            closed = self.github.closed_issues_since(repo, cursor)
        except Exception as exc:
            self.log(f"feeder: cannot read closed issues for {repo}: {safe_ship_error(exc)}")
            return 1
        errors = 0
        triggers: dict[int, list[IssueRecord]] = {}
        for record in closed:
            parent = split_parent(record.body)
            if (
                record.reason in ("completed", "not_planned")
                and parent is not None
                and trusted_parts(parent, (record,))
            ):
                triggers.setdefault(parent, []).append(record)
        noted: list[int] = []
        merged_parents: set[int] = set()
        unnoted = sorted(self._merged_issues(repo, unnoted=True))
        records = self.fan_out(unnoted, lambda issue: self.github.issue_record(repo, issue))
        for issue, record in zip(unnoted, records):
            if isinstance(record, Exception):
                errors += 1
                self.log(f"feeder: cannot read merged part {repo}#{issue}: {safe_ship_error(record)}")
                continue
            noted.append(issue)
            parent = split_parent(record.body)
            if parent is not None and trusted_parts(parent, (record,)):
                merged_parents.add(parent)
        due_all = sorted((at, parent) for parent, at in pending.items() if now - at >= SPLIT_RECHECK_SECONDS)
        due = {parent for _, parent in due_all[:SPLIT_RECHECK_MAX_PER_CYCLE]}
        check = merged_parents | due | fresh | (triggers.keys() - pending.keys())
        merged = self._merged_issues(repo) if check else frozenset()
        unsettled = {parent: at for parent, at in pending.items() if parent not in check}
        ordered_check = sorted(check)
        checked_fresh: set[int] = set()
        for idx, parent in enumerate(ordered_check):
            try:
                if project.shared_repo and not self._ours(project, self.github.issue_record(repo, parent)):
                    if parent in fresh:
                        checked_fresh.add(parent)
                    continue
                with self.write_scope(repo, ours=True):
                    outcome = close_split_parent(
                        self.github, repo, parent, triggers.get(parent, ()), merged, label, trusted_parts,
                        partial(self._split_undecided, repo),
                    )
            except QuotaDeferred as exc:
                errors += 1
                self.log(f"feeder: deferring split-parent checks for {repo} at #{parent}: {safe_ship_error(exc)}")
                for rem in ordered_check[idx:]:
                    if rem in pending:
                        unsettled[rem] = pending[rem]
                    elif rem not in fresh:
                        unsettled[rem] = 0.0
                break
            except ForeignTicketError:
                if parent in fresh:
                    checked_fresh.add(parent)
                continue
            except Exception as exc:
                errors += 1
                unsettled[parent] = now
                self.log(f"feeder: cannot close split parent {repo}#{parent}: {safe_ship_error(exc)}")
                continue
            if parent in fresh:
                checked_fresh.add(parent)
            if outcome == "parts-open":
                unsettled[parent] = now
            elif outcome == "closed":
                self.log(f"feeder: closed split parent {repo}#{parent} (all parts merged)")
        if not closed and not check and not noted:
            return errors

        def work(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"INSERT INTO {SPLIT_CURSOR_TABLE} (repo, at) VALUES (?, ?) "
                "ON CONFLICT(repo) DO UPDATE SET at = excluded.at",
                (key, now - SPLIT_CURSOR_OVERLAP_SECONDS),
            )
            connection.execute(f"DELETE FROM {SPLIT_UNSETTLED_TABLE} WHERE repo = ?", (key,))
            connection.executemany(
                f"INSERT INTO {SPLIT_UNSETTLED_TABLE} (repo, parent, checked_at) VALUES (?, ?, ?)",
                [(key, parent, at) for parent, at in sorted(unsettled.items())],
            )
            connection.executemany(
                f"UPDATE {FEEDER_TABLE} SET split_noted = 1 WHERE repo = ? AND issue = ?",
                [(key, str(issue)) for issue in sorted({*noted, *checked_fresh})],
            )

        bookkeeping_write(self.queue.connect, work, site="_close_split_parents", ledger=self.ledger)
        return errors

    def _close_merged_sources(self, contexts: Sequence[tuple[Project, FactoryContext]]) -> int:
        """Close the source issue of each PR merged into the project's base branch.

        GitHub closes `Closes #N` only on a merge into the default branch.
        The PR's own base is where it merged, so a stacked child merged
        into its parent branch leaves its issue open. A split parent is left
        to close_split_parent. A row is settled once its writes succeed or
        it is left open; any error retries it next poll.
        """
        from lib.poll_source import QuotaDeferred

        errors = 0
        for project, context in contexts:
            label = github_intake_label(project, context.config.tickets)
            if label is None or self._bound_elsewhere(project):
                continue
            repo = project.repo
            base = project.base_for(None) or context.config.base_branch
            with self.queue.connect() as connection:
                waiting = merged_sources.pending(connection, repo)
            settled: list[int] = []
            for pr, issue in waiting:
                try:
                    into = self.github.pull_base(repo, pr)
                    if into != base:
                        self.log(f"feeder: left {repo}#{issue} open: PR #{pr} merged into {into}, not {base}")
                        settled.append(pr)
                        continue
                    record = self.github.issue_record(repo, issue)
                    state = record.state
                    if state == "open" and self._is_split_parent(project, record, pr):
                        self.log(f"feeder: left split parent {repo}#{issue} to close with its parts")
                        settled.append(pr)
                        continue
                    if not self._ours(project, record, landed=pr):
                        settled.append(pr)
                        continue
                    with self.write_scope(repo, ours=True, letting_go=True):
                        self.github.remove_issue_label(repo, issue, label)
                        if state == "open":
                            self.github.close_issue(repo, issue, None, completed=True)
                except QuotaDeferred as exc:
                    errors += 1
                    self.log(f"feeder: deferring merged issue closes for {repo} at #{issue}: {safe_ship_error(exc)}")
                    break
                except ForeignTicketError:
                    settled.append(pr)
                    continue
                except Exception as exc:
                    errors += 1
                    self.log(f"feeder: cannot close merged issue {repo}#{issue}: {safe_ship_error(exc)}")
                    continue
                if state == "open":
                    self.log(f"feeder: closed {repo}#{issue} (PR #{pr} merged into {base})")
                settled.append(pr)
            if settled:
                bookkeeping_write(
                    self.queue.connect,
                    lambda connection, repo=repo, settled=settled: merged_sources.settle(
                        connection, repo, settled, self.queue.now()
                    ),
                    site="_close_merged_sources",
                    ledger=self.ledger,
                )
        return errors

    def _bound_elsewhere(self, project: Project) -> bool:
        """A shared repo whose issues wait until this installation may use the database."""
        if not project.shared_repo:
            return False
        with self.queue.connect() as connection:
            return ownership.binding_fault(connection, self.config.factory_owner) is not None

    def _ours(self, project: Project, issue: IssueRecord, *, landed: int | None = None, filed: bool = False) -> bool:
        """On a shared repo, whether an issue is this Factory's to change: as recorded, else by
        its assignees. landed: the merged pull request it is the source of, which counts even
        while the ticket is being handed off. filed: this Factory opened it."""
        if not project.shared_repo:
            return True
        with self.queue.connect() as connection:
            row = ownership.by_number(connection, project.repo, str(issue.number))
            if row is None and landed is not None:
                row = ownership.by_number(connection, project.repo, str(landed))
        if row is not None:
            return row.active or (landed is not None and row.state == ownership.HANDING_OFF)
        if not issue.assignees:
            return filed
        return all(login.lower() in (project.github_takers or ()) for login in issue.assignees)

    def _is_split_parent(self, project: Project, issue: IssueRecord, pr: int) -> bool:
        """Whether issue is a split parent, by the feeder's row or the evidence _feed refuses on."""
        repo = project.repo
        with self.queue.connect() as connection:
            known = connection.execute(
                f"SELECT 1 FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ? AND state = 'split-parent' "
                f"UNION ALL SELECT 1 FROM {SPLIT_UNSETTLED_TABLE} WHERE repo = ? AND parent = ?",
                (repo.lower(), str(issue.number), repo.lower(), issue.number),
            ).fetchone()
            fed = connection.execute(
                f"SELECT branch, pr_number FROM {FEEDER_TABLE} "
                "WHERE repo = ? AND issue = ? AND tracker = 'github'",
                (repo.lower(), str(issue.number)),
            ).fetchone()
        if known is not None:
            return True
        branch = (fed[0] if fed is not None else None) or self._issue_branch(repo, str(issue.number))
        pulls = {pr} | ({int(fed[1])} if fed is not None and fed[1] else set())
        return self._split_record(project, issue.number, issue.body, branch, pulls) is not None

    def _merged_issues(self, repo: str, *, unnoted: bool = False) -> frozenset[int]:
        with self.queue.connect() as connection:
            return _merged_issues(connection, repo, unnoted=unnoted)

    def _split_undecided(self, repo: str, issue: int) -> bool:
        with self.queue.connect() as connection:
            return split_undecided(connection, repo, issue)

    def _linear_intake(self, project: Project, state: str) -> Sequence[IntakeIssue]:
        """Issues of the Linear projects this Factory may take tickets from."""
        assert self.linear is not None and project.intake is not None
        projects = frozenset(
            item for item in project.linear_project_ids if project.linear_takers(item) != frozenset()
        )
        if not projects:
            return ()
        return self.linear.linear_intake(projects, state, project.intake.linear_assignees)

    def _takes(self, project: Project, issue: IntakeIssue, started: Collection[tuple[str, str]]) -> bool:
        if assignee_allowed(project, issue):
            return True
        key = (issue.repo.lower(), issue.key)
        note = (*key, issue.assignees)
        if key not in started and ours_among_several(project, issue) and note not in self._assignee_notes:
            self._assignee_notes.add(note)
            self.log(
                f"feeder: {issue.repo}#{issue.key} skipped: it has {len(issue.assignees)} assignees;"
                " leave one, so one Factory takes it"
            )
        return False

    def _candidates(
        self, contexts: Sequence[tuple[Project, FactoryContext]]
    ) -> tuple[list[_Candidate], set[str], int]:
        found: list[_Candidate] = []
        read: set[str] = set()
        errors = 0
        started = self._started()
        rows = self._main_fix_rows()
        labels = {
            index: label
            for index, (project, context) in enumerate(contexts)
            if not project.linear_project_ids
            and (label := github_intake_label(project, context.config.tickets)) is not None
        }
        reads = [
            (contexts[index][0].repo, label, partial(assignee_allowed, contexts[index][0]))
            for index, label in labels.items()
        ]
        github = dict(zip(labels, self.fan_out(reads, lambda read: self.github.github_intake(*read))))
        for index, (project, context) in enumerate(contexts):
            intake = project.intake
            assert intake is not None
            issues: Sequence[IntakeIssue] | Exception
            if project.linear_project_ids:
                if self.linear is None or intake.linear_state is None:
                    continue
                try:
                    issues = self._linear_intake(project, intake.linear_state)
                except Exception as exc:
                    issues = exc
            elif index in github:
                issues = github[index]
            else:
                continue
            if isinstance(issues, Exception):
                errors += 1
                self._unread.add(project.repo.lower())
                self.log(f"feeder: cannot read intake for {project.repo}: {safe_ship_error(issues)}")
                continue
            read.add(project.repo.lower())
            trusted = intake_trusted(self.config, project)
            local = [active for active in rows if active.repo.lower() == project.repo.lower()]
            parks = self._depth_parks(project.repo)
            for issue in issues:
                if issue.repo.lower() != project.repo.lower() or not _KEY.fullmatch(issue.key):
                    continue
                park = parks.get(issue.key) if issue.tracker == "github" else None
                if _in_backlog(context, issue) and (park is None or park.released):
                    continue
                if not self._takes(project, issue, started) or self._let_go(issue):
                    continue
                row = None
                if issue.tracker == "github" and is_main_fix(issue.labels):
                    row = next((active for active in local if has_marker(issue.body, active.marker)), None)
                fate = "feed" if row is None else marked_issue_fate(row, int(issue.key))
                if fate == "close":
                    try:
                        with self.write_scope(project.repo, ours=True):
                            self.github.close_issue(
                                project.repo,
                                int(issue.key),
                                f"Closing as a duplicate of #{row.issue}, the main-fix issue for this red streak.",
                            )
                    except ForeignTicketError:
                        pass
                    except Exception as exc:
                        errors += 1
                        self.log(
                            f"feeder: cannot close main-fix duplicate {project.repo}#{issue.key}: "
                            f"{safe_ship_error(exc)}"
                        )
                if fate != "feed":
                    continue
                if (issue.repo.lower(), issue.key) in started:
                    continue
                if not self._taken_over(issue):  # else its owner started it with orch ownership takeover
                    if issue.applied_by is None:
                        self.log(f"feeder: {issue.repo}#{issue.key} skipped: no applied_by")
                        continue
                    if issue.applied_by not in trusted:
                        continue
                    if index in labels and row is None:
                        try:
                            with self.write_scope(project.repo, ours=True):
                                if not self._within_followup_depth(project, context, issue, labels[index], parks):
                                    continue
                        except ForeignTicketError:
                            continue
                        except Exception as exc:
                            errors += 1
                            self.log(
                                f"feeder: {issue.repo}#{issue.key} not fed: its follow-up depth check failed: "
                                f"{safe_ship_error(exc)}"
                            )
                            continue
                found.append(
                    _Candidate(
                        project=project,
                        context=context,
                        issue=issue,
                        lines=gate_lines(issue),
                        template=parse_intake(issue.body, issue.labels, head=self._head_branch_for(issue)),
                    )
                )
        return found, read, errors

    def _depth_parks(self, repo: str) -> dict[str, _DepthPark]:
        with self.queue.connect() as connection:
            return {
                str(issue): _DepthPark(applied_at, released_at is not None)
                for issue, applied_at, released_at in connection.execute(
                    "SELECT issue, label_applied_at, released_at FROM followup_depth_parks WHERE repo = ?",
                    (repo.lower(),),
                )
            }

    def _within_followup_depth(
        self, project: Project, context: FactoryContext, issue: IntakeIssue, label: str,
        parks: Mapping[str, _DepthPark],
    ) -> bool:
        """Whether intake may take issue under follow_up.max_depth, parking or releasing it as needed."""
        park = parks.get(issue.key)
        if park is not None and not park.released and (issue.applied_at or 0.0) > (park.label_applied_at or 0.0):
            self._release_from_depth_park(context, issue)
            return True
        if not self._parked_past_depth(project, context, issue, label, parks):
            return True
        # Last: while the intake label is on, the next poll retries the park.
        self.github.remove_issue_label(issue.repo, int(issue.key), label)
        return False

    def _parked_past_depth(
        self, project: Project, context: FactoryContext, issue: IntakeIssue, label: str,
        parks: Mapping[str, _DepthPark],
    ) -> bool:
        limit = context.config.followup_max_depth
        park = parks.get(issue.key)
        if limit is None or (park is not None and park.released):
            return False
        if self._feed_begun(issue.repo.lower(), issue.key):
            return False
        ancestry = self._ancestry(project, issue)
        if ancestry.depths.followup_depth <= limit:
            return False
        if any((held := parks.get(str(number))) and held.released for number in ancestry.split_from):
            return False
        self._park_past_depth(context, issue, label, ancestry.depths.followup_depth, limit)
        return True

    def _ancestry(self, project: Project, issue: IntakeIssue) -> IssueAncestry:
        """Read on every poll until the feed begins: an ancestor may change while the issue waits."""
        number = int(issue.key)

        def read_issue(repo: str, wanted: int) -> WrittenIssue:
            return issue if wanted == number else self.github.read_followup_issue(repo, wanted)

        with self.queue.connect() as connection:
            found = read_ancestry(
                connection, issue.repo, number, read_issue, self.github.issue_has_marker,
                self._trusted_authors(project),
            )
        if found.recovered:
            locked_write(
                self.queue.connect,
                lambda connection: store_recovered_filings(connection, issue.repo, found.recovered),
                site="_ancestry", ledger=self.ledger,
            )
        return found

    def _park_past_depth(
        self, context: FactoryContext, issue: IntakeIssue, label: str, depth: int, limit: int
    ) -> None:
        repo, number = issue.repo, int(issue.key)
        backlog = context.config.follow_up_backlog_label
        locked_write(
            self.queue.connect,
            lambda connection: connection.execute(
                "INSERT OR IGNORE INTO followup_depth_parks (repo, issue, parked_at, label_applied_at) "
                "VALUES (?, ?, ?, ?)",
                (repo.lower(), number, self.queue.now(), issue.applied_at),
            ),
            site="_park_past_depth", ledger=self.ledger,
        )
        why = "its follow-up ancestry is a cycle" if depth >= CYCLE_DEPTH else f"it is at follow-up depth {depth}"
        marker = f"<!-- orch-followup-depth issue={number} -->"
        self.github.post_issue_comment_once(
            repo, number,
            f"Parked under `{backlog}`: {why} and `follow_up.max_depth` is {limit}. "
            f"To build it anyway, a trusted login adds `{label}`.\n\n{marker}",
            marker,
        )
        self.github.add_labels(repo, number, (backlog,))
        self.log(f"feeder: parked {repo}#{number}: {why}, follow_up.max_depth is {limit}")

    def _release_from_depth_park(self, context: FactoryContext, issue: IntakeIssue) -> None:
        backlog = context.config.follow_up_backlog_label.casefold()
        for name in issue.labels:
            if name.casefold() == backlog:
                self.github.remove_issue_label(issue.repo, int(issue.key), name)
        locked_write(
            self.queue.connect,
            lambda connection: connection.execute(
                "UPDATE followup_depth_parks SET released_at = ? WHERE repo = ? AND issue = ?",
                (self.queue.now(), issue.repo.lower(), int(issue.key)),
            ),
            site="_release_from_depth_park", ledger=self.ledger,
        )
        self.log(f"feeder: {issue.repo}#{issue.key} released from its follow-up depth park by {issue.applied_by}")

    def _feeder_started_keys(self) -> set[tuple[str, str]]:
        """(repo, issue) already feeding, fed, done, closed or abandoned."""
        keep = (*IN_FLIGHT, *FINAL)
        with self.queue.connect() as connection:
            rows = connection.execute(
                f"SELECT repo, issue FROM {FEEDER_TABLE} "
                f"WHERE state IN ({','.join('?' * len(keep))})",
                keep,
            ).fetchall()
        return {(str(repo).lower(), str(issue)) for repo, issue in rows}

    def _feed_natural_intake(
        self, contexts: Sequence[tuple[Project, FactoryContext]]
    ) -> tuple[int, int]:
        """Route rough issues on natural_label / natural_linear_state to D31 intake.
        """
        natural_projects = [
            (project, context)
            for project, context in contexts
            if project.intake is not None
            and (
                (
                    bool(project.linear_project_ids)
                    and self.linear is not None
                    and project.intake.natural_linear_state is not None
                )
                or (
                    not project.linear_project_ids
                    and context.config.tickets == "github"
                    and project.intake.natural_label is not None
                )
            )
        ]
        if not natural_projects:
            return 0, 0
        started = self._started() | self._feeder_started_keys()
        queued = 0
        errors = 0
        for project, context in natural_projects:
            intake = project.intake
            assert intake is not None
            try:
                if project.linear_project_ids:
                    assert self.linear is not None and intake.natural_linear_state is not None
                    signal_name = intake.natural_linear_state
                    issues = self._linear_intake(project, intake.natural_linear_state)
                else:
                    assert intake.natural_label is not None
                    signal_name = intake.natural_label
                    issues = self.github.github_intake(
                        project.repo, intake.natural_label, partial(assignee_allowed, project)
                    )
            except Exception as exc:
                errors += 1
                self._unread.add(project.repo.lower())
                self.log(
                    f"feeder: cannot read natural intake for {project.repo}: "
                    f"{safe_ship_error(exc)}"
                )
                continue
            trusted = intake_trusted(self.config, project)
            strict_label = intake.label.lower() if intake.label is not None else None
            parks = self._depth_parks(project.repo)
            for issue in issues:
                if issue.repo.lower() != project.repo.lower() or not _KEY.fullmatch(issue.key):
                    continue
                if _in_backlog(context, issue):
                    continue
                if context.config.followup_max_depth is not None and _has_backlog_label(context, issue):
                    continue
                lower_labels = {label.lower() for label in issue.labels}
                if issue.tracker == "github" and strict_label is not None and strict_label in lower_labels:
                    continue
                if assignee_allowed(project, issue) and self._let_go(issue):
                    continue
                if (issue.repo.lower(), issue.key) in started:
                    continue
                if not self._takes(project, issue, started):
                    continue
                if issue.applied_by is None:
                    self.log(f"feeder: {issue.repo}#{issue.key} natural intake skipped: no applied_by")
                    continue
                if issue.applied_by not in trusted:
                    continue
                dedupe_key = f"intake-clarify:{project.repo.lower()}:{issue.key}"
                with self.queue.connect() as connection:
                    if connection.execute(
                        "SELECT 1 FROM jobs WHERE dedupe_key = ?", (dedupe_key,)
                    ).fetchone():
                        continue
                if issue.tracker == "github":
                    # The natural label never releases a park: that takes the intake label.
                    park = parks.get(issue.key)
                    held = park is not None and not park.released
                    try:
                        assert intake.label is not None
                        with self.write_scope(project.repo, ours=True):
                            if self._parked_past_depth(project, context, issue, intake.label, parks) or held:
                                continue
                    except ForeignTicketError:
                        continue
                    except Exception as exc:
                        errors += 1
                        self.log(
                            f"feeder: {issue.repo}#{issue.key} natural intake skipped: its follow-up depth check "
                            f"failed: {safe_ship_error(exc)}"
                        )
                        continue
                ticket_id, link = issue.key, issue.url
                if project.shared_repo or not project.linear_project_ids:
                    try:
                        with self.write_scope(project.repo, issue=issue.key):
                            number = self._open_natural_pull(project, context, issue)
                    except (ForeignTicketError, _Held):
                        continue
                    except Exception as exc:
                        errors += 1
                        self._linear_pulls_unread.add((issue.repo.lower(), issue.key))
                        self.log(
                            f"feeder: cannot open natural intake PR for {project.repo}#{issue.key}: "
                            f"{safe_ship_error(exc)}"
                        )
                        continue
                    if issue.tracker == "github":
                        ticket_id = str(number)
                        link = f"https://github.com/{project.repo}/pull/{number}"
                payload: dict[str, object] = {
                    "project_bot": project.grok_bot,
                    "detail": (
                        f"{_ticket_name(issue)} entered natural intake ({signal_name}): "
                        "run D31 clarifying questions before posting brief and go."
                    ),
                    "link": link,
                    "ticket_url": issue.url,
                    "tracker": issue.tracker,
                    "signal": signal_name,
                    "natural_intake": True,
                }
                if project.repo.lower() != AUT0_REPO:
                    payload["title"] = " ".join(issue.title.split())[:180]
                request = JobRequest(
                    repo=project.repo,
                    ticket_id=ticket_id,
                    action="intake-clarify",
                    recipient="grok",
                    source_comment_id=f"feeder-natural-intake:{issue.key}",
                    timeout_seconds=resolve_job_timeout(self.config, project.repo) * 60,
                    detail=json.dumps(payload, sort_keys=True),
                )
                with self.queue.connect() as connection:
                    before = connection.total_changes
                    self.queue.enqueue_in_transaction(connection, request, dedupe_key=dedupe_key)
                    inserted = connection.total_changes > before
                if inserted:
                    queued += 1
                    self.log(
                        f"feeder: queued intake-clarify for {project.repo}#{issue.key} "
                        f"({signal_name})"
                    )
        return queued, errors

    def _open_natural_pull(self, project: Project, context: FactoryContext, issue: IntakeIssue) -> int:
        """The draft pull request of a rough issue. On a shared repo a Linear ticket gets one too:
        it is how another Factory sees that the ticket is taken."""
        repo = project.repo
        self._check_linear_branch(issue)
        owned = self._owned(issue)
        branch = (owned and owned.active and owned.branch) or self._branch_for(issue)
        if project.shared_repo:
            number, found = self._own_pull(issue, branch)
            self._claim(issue, number, branch)
        else:
            number = self.github.find_pull(repo, branch)
            found = number is not None or self.github.branch_sha(repo, branch) is not None
        if number is None:
            base = project.base_for(issue.linear_project) or context.config.base_branch
            if not found:
                base_sha = self.github.branch_sha(repo, base)
                if base_sha is None:
                    raise ValueError(f"base branch {base} does not exist on {repo}")
                self._start_branch(issue, branch, base_sha)
            number = self.github.open_draft_pull(
                repo, branch=branch, base=base, title=_pull_title(issue), body=self._pull_body(issue)
            )
            self._own_number(issue, number)
        if issue.tracker == "github":
            self.github.add_labels(repo, number, (FACTORY_LABEL, INTAKE_STATE_LABEL))
        return number

    # -- whose ticket it is (lib/ownership.py) ----------------------------------------

    def _owned(self, issue: IntakeIssue) -> Owned | None:
        if issue.repo.lower() not in self._shared:
            return None
        with self.queue.connect() as connection:
            return ownership.by_issue(connection, issue.repo, issue.key)

    def _own(self, issue: IntakeIssue, **values: object) -> None:
        with self.queue.connect() as connection:
            row = ownership.by_issue(connection, issue.repo, issue.key)
            if row is not None and issue.repo.lower() in self._shared:
                ownership.update(connection, row, self.queue.now(), **values)

    def _own_number(self, issue: IntakeIssue, number: int) -> None:
        self._own(issue, pr_number=str(number), ticket_id=issue.key if issue.tracker == "linear" else str(number))

    def _let_go(self, issue: IntakeIssue) -> bool:
        """A ticket this Factory let go and that is back in intake. Its person hears how to go on."""
        owned = self._owned(issue)
        if owned is None or owned.state != ownership.RELEASED or owned.pr_number is None:
            return False
        self._not_ours[(issue.repo.lower(), issue.key)] = (
            f"this Factory let it go; orch ownership takeover {issue.repo} {issue.key} takes it back"
        )
        return True

    def _taken_over(self, issue: IntakeIssue) -> bool:
        owned = self._owned(issue)
        return owned is not None and owned.active and owned.source == "takeover"

    def _claim(self, issue: IntakeIssue, number: int | None, branch: str) -> None:
        """Record a ticket of a shared repo as ours, before the first write about it."""
        owned = self._owned(issue)
        if issue.repo.lower() not in self._shared or (owned is not None and owned.active):
            return
        assert self.config.factory_owner is not None  # orch.yml requires it with shared_repo
        with self.queue.connect() as connection:
            ownership.put(
                connection, issue.repo, issue.key, slug=self.config.factory_owner, state="owned", source="feeder",
                now=self.queue.now(),
                ticket_id=issue.key if issue.tracker == "linear" else number and str(number),
                pr_number=None if number is None else str(number), branch=branch,
                linear_id=issue.linear_id,
            )

    def _own_pull(self, issue: IntakeIssue, branch: str) -> tuple[int | None, bool]:
        """(our open PR for the ticket, whether its branch exists) on a shared repo.

        Raises _Held when a PR or the branch is somebody else's, or this Factory let the ticket
        go. Ours is what the row records; a PR nobody recorded is ours only when this Factory
        claimed the ticket, and its login opened the PR with our marker."""
        repo = issue.repo
        owned = self._owned(issue)
        takeover = f"orch ownership takeover {repo} {issue.key}"
        if owned is not None and not owned.active and (owned.pr_number or owned.state == ownership.HANDING_OFF):
            self._leave(issue, f"this Factory let it go; {takeover} takes it back")
        if owned is not None and owned.note == ownership.TAKING:
            self._leave(issue, f"its takeover did not finish; run {takeover} again")
        claimed = owned is not None and owned.active
        if owned is not None and claimed and owned.pr_number:
            number = int(owned.pr_number)
            if self.github.pull_state(repo, number) == "open":
                self._check_linear_pull(issue, number)
                self._refuse_marker(issue, self.github.pull_owner_facts(repo, number)[1])
                return number, True
        pulls, facts, ours = self._ticket_pulls(issue, branch, owned)
        if ours is not None:
            self._check_linear_pull(issue, ours)
            self._own_number(issue, ours)
            return ours, True
        # A person who took the ticket was asked about the unmarked ones on other branches.
        asked = owned is not None and claimed and owned.source in ("takeover", "seed")
        for number, (_, body) in facts.items():
            self._refuse_marker(issue, body)
            if asked and pulls[number] != branch and not ownership.markers(body):
                continue
            self._leave(
                issue, f"PR #{number} on branch {pulls[number]} was not opened by this Factory; {takeover} builds on it"
            )
        tip = self.github.branch_sha(repo, branch)
        if tip is not None and not (
            owned is not None and claimed and owned.branch == branch
            and (owned.start_sha == tip or owned.source in ("seed", "activation"))
        ):
            self._leave(
                issue, f"its branch {branch} exists and this Factory did not make it; {takeover} builds on it"
            )
        return None, tip is not None

    def _ticket_pulls(
        self, issue: IntakeIssue, branch: str, owned: Owned | None
    ) -> tuple[dict[int, str], dict[int, tuple[str, str]], int | None]:
        """Open PRs that name the ticket: their branches, their (author, body), and which one is ours.

        Ours is on the ticket's branch. A Linear ticket's may be on another, for the caller to hold."""
        repo = issue.repo
        with self.queue.connect() as connection:
            others = ownership.pulls_of_others(connection, repo, issue.key)
        pulls = {
            number: pull.branch for number, pull in self.github.open_pull_commits(repo).items()
            if ownership.names_ticket(pull.branch, issue.key) and str(number) not in others
        }
        if (exact := self.github.find_pull(repo, branch)) is not None:
            pulls[exact] = branch
        facts = {number: self.github.pull_owner_facts(repo, number) for number in sorted(pulls)}
        if owned is None or not owned.active:
            return pulls, facts, None
        assert self.config.factory_owner is not None
        marker = ownership.Marker(self.config.factory_owner)
        marked = [
            number for number, (author, body) in facts.items()
            if ownership.markers(body) == {marker} and author.lower() == self.github.own_login().lower()
        ]
        on_branch = [number for number in marked if pulls[number] in (branch, owned.branch)]
        return pulls, facts, next(iter(on_branch or (marked if issue.tracker == "linear" else ())), None)

    def _refuse_marker(self, issue: IntakeIssue, body: str) -> None:
        assert self.config.factory_owner is not None
        if (reason := ownership.foreign_marker(body, self.config.factory_owner)) is not None:
            self._leave(issue, f"{reason}; orch ownership takeover {issue.repo} {issue.key} takes it")

    def _since_takeover(self, repo: str, ticket_id: str, comments: Sequence[Comment]) -> list[Comment]:
        """Without the comments the takeover set aside, another Factory's brief and go among them."""
        with self.queue.connect() as connection:
            if not _has_table(connection, "handled_comments"):
                return list(comments)
            aside = {str(row[0]) for row in connection.execute(
                "SELECT comment_id FROM handled_comments WHERE repo = ? AND ticket_id = ? AND outcome = ?",
                (repo.lower(), ticket_id, ownership.SET_ASIDE),
            )}
        return [comment for comment in comments if comment.id not in aside]

    def _leave(self, issue: IntakeIssue, reason: str) -> NoReturn:
        """Hold a ticket that is somebody else's, and tell this Factory's person."""
        with self.queue.connect() as connection:
            ownership.forget(connection, issue.repo, issue.key)
            connection.execute(
                f"UPDATE {FEEDER_TABLE} SET branch = NULL WHERE repo = ? AND issue = ? AND pr_number IS NULL",
                (issue.repo.lower(), issue.key),
            )
        self._not_ours[(issue.repo.lower(), issue.key)] = reason
        raise _Held(Wait(reason))

    def _start_branch(self, issue: IntakeIssue, branch: str, base_sha: str) -> None:
        """Create the ticket's branch. On a shared repo another Factory can create it first."""
        start = self.github.create_start_commit(issue.repo, base_sha, _start_commit_message(issue))
        self._own(issue, start_sha=start, branch=branch)
        try:
            self.github.create_branch(issue.repo, branch, start)
        except Exception:
            if issue.repo.lower() in self._shared:
                tip = self.github.branch_sha(issue.repo, branch)
                if tip == start:
                    return
                if tip is not None:
                    self._leave(issue, f"somebody else made its branch {branch} first")
            raise

    def _pull_body(self, issue: IntakeIssue, parent: StackParent | None = None) -> str:
        body = _pull_body(issue, parent)
        if issue.repo.lower() not in self._shared or self.config.factory_owner is None:
            return body
        return ownership.with_marker(body, ownership.marker_line(self.config.factory_owner))

    def _sync_not_ours(
        self, candidates: Sequence[_Candidate], repos: Collection[str], paused: bool, now: float
    ) -> None:
        """One attention item per ticket held as somebody else's, while it stays in intake."""
        repos = self._shared & set(repos)
        if not repos:
            return
        reason = attention.TICKET_NOT_OURS
        listed = {(c.issue.repo.lower(), c.issue.key) for c in candidates}
        with self.queue.connect() as connection:
            ours = {(row.repo, row.issue) for row in ownership.rows(connection, states=ownership.ACTIVE)}
            kept = {
                (str(repo), str(ticket)): str(detail) for repo, ticket, detail in connection.execute(
                    "SELECT repo, ticket_id, detail FROM needs_attention WHERE reason = ?", (reason,)
                )
                if (repo, ticket) not in ours and (paused or repo in self._unread or (repo, ticket) in listed)
            }
            attention.sync(
                connection, (reason,), repos,
                {(*key, reason): detail for key, detail in (kept | self._not_ours).items()}, now,
            )

    # -- Linear branch identity (#7883) ------------------------------------------------

    def _linear_branch_problem(self, issue: IntakeIssue) -> str | None:
        if issue.tracker != "linear":
            return None
        if _linear_id(issue) is None:
            return f"{issue.key} has no Linear issue id"
        if (reason := validate_linear_branch(issue.branch, issue_key=issue.key)) is not None:
            return reason
        with self.queue.connect() as connection:
            row = connection.execute(
                f"SELECT branch FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ?", (issue.repo.lower(), issue.key)
            ).fetchone()
        owned = self._owned(issue)
        for source, branch in (
            ("feeder", row and row[0]), ("ownership", owned.branch if owned is not None and owned.active else None)
        ):
            if branch is not None and branch != issue.branch:
                return f"{issue.key} gitBranchName {issue.branch!r} is not its recorded {source} branch {branch!r}"
        return None

    def _hold_linear_branch(self, issue: IntakeIssue, reason: str) -> _Held:
        self._linear_branch_holds[(issue.repo.lower(), issue.key)] = reason
        self.log(f"feeder: {issue.repo}#{issue.key} held: {reason}")
        return _Held(Wait(reason, LINEAR_BRANCH_INVALID))

    def _check_linear_branch(self, issue: IntakeIssue) -> None:
        if (reason := self._linear_branch_problem(issue)) is not None:
            raise self._hold_linear_branch(issue, reason)

    def _linear_pull_problem(self, issue: IntakeIssue, number: int) -> str | None:
        if issue.tracker != "linear":
            return None
        assert issue.branch is not None
        if number in self.github.branch_pulls(issue.repo, issue.branch):
            return None
        return f"{issue.key} PR #{number} is not on its gitBranchName {issue.branch!r}"

    def _check_linear_pull(self, issue: IntakeIssue, number: int) -> None:
        if (reason := self._linear_pull_problem(issue, number)) is not None:
            raise self._hold_linear_branch(issue, reason)

    def _linear_holds(
        self, candidates: Sequence[_Candidate], rows: Mapping[Ref, sqlite3.Row]
    ) -> tuple[dict[Ref, str], int]:
        """Why each Linear ticket is held, before any other intake decision. A PR that cannot be
        read holds its ticket too, but raises no flag."""
        holds: dict[Ref, str] = {}
        errors = 0
        for candidate in candidates:
            issue = candidate.issue
            if issue.tracker != "linear":
                continue
            reason = self._linear_branch_problem(issue)
            if reason is None:
                try:
                    number = self._open_linear_pull(candidate, rows[candidate.ref])
                    reason = None if number is None else self._linear_pull_problem(issue, number)
                except Exception as exc:
                    errors += 1
                    self._linear_pulls_unread.add((issue.repo.lower(), issue.key))
                    holds[candidate.ref] = f"{issue.key} PR was not read"
                    self.log(f"feeder: cannot read the PR of {issue.repo}#{issue.key}: {safe_ship_error(exc)}")
                    continue
            if reason is not None:
                self._hold_linear_branch(issue, reason)
                holds[candidate.ref] = reason
        return holds, errors

    def _open_linear_pull(self, candidate: _Candidate, row: sqlite3.Row) -> int | None:
        """The open PR a feed would reuse, found without a write. A PR looked up by branch name
        alone is on that branch, so it is not one."""
        issue, repo, number = candidate.issue, candidate.project.repo, row["pr_number"]
        if number is None:
            if not candidate.project.shared_repo:
                return self._tracked_open_pull(repo, row["ticket_id"] or issue.key)
            owned = self._owned(issue)
            if owned is None or not owned.active:
                return None
            number = owned.pr_number
            if number is None or self.github.pull_state(repo, int(number)) != "open":
                assert issue.branch is not None
                return self._ticket_pulls(issue, issue.branch, owned)[2]
            return int(number)
        return int(number) if self.github.pull_state(repo, int(number)) == "open" else None

    def _sync_linear_branches(
        self, candidates: Sequence[_Candidate], repos: Collection[str], paused: bool, now: float
    ) -> None:
        listed = {(c.ref.repo, c.ref.key) for c in candidates}
        with self.queue.connect() as connection:
            unchecked = {
                (str(repo), str(ticket)): str(detail) for repo, ticket, detail in connection.execute(
                    "SELECT repo, ticket_id, detail FROM needs_attention WHERE reason = ?", (LINEAR_BRANCH_INVALID,)
                )
                if (paused and (repo, ticket) not in listed) or (repo, ticket) in self._linear_pulls_unread
            }
            flags = unchecked | self._linear_branch_holds
            attention.sync(
                connection, (LINEAR_BRANCH_INVALID,), repos,
                {(*key, LINEAR_BRANCH_INVALID): detail for key, detail in flags.items()}, now,
            )

    # -- intake template (#204) ------------------------------------------------------

    def _refuse(self, candidate: _Candidate) -> _StateWrite:
        """Wake Grok once per defect set; the refused-intake state is the
        caller's to write."""
        issue = candidate.issue
        defects = candidate.template.defects
        reason = "; ".join(defect.reason for defect in defects)
        repo = candidate.project.repo
        codes = sorted({defect.code for defect in defects})
        detail = (
            f"{_ticket_name(issue)} was not fed: its body fails the intake template "
            f"(#204): {reason}"
        )
        self.queue.enqueue(
            JobRequest(
                repo=repo,
                ticket_id=issue.key,
                action="refused",
                recipient="grok",
                source_comment_id=f"feeder-intake:{issue.key}",
                timeout_seconds=resolve_job_timeout(self.config, repo) * 60,
                detail=json.dumps(
                    {
                        "project_bot": candidate.project.grok_bot,
                        "detail": detail,
                        "ticket_url": issue.url,
                        "link": issue.url,
                        "defects": codes,
                    },
                    sort_keys=True,
                ),
            ),
            dedupe_key=f"feeder-intake:{repo.lower()}:{issue.key}:{','.join(codes)}",
        )
        self.log(f"feeder: {issue.repo}#{issue.key} refused at intake: {reason}")
        return _state_write(candidate, "refused-intake", reason=reason)

    def _add_map_defects(
        self, candidates: Sequence[_Candidate], states: Mapping[Ref, str], held: Collection[Ref]
    ) -> tuple[set[Ref], dict[Ref, tuple[Defect, ...]], int]:
        """Adds each candidate's feature-map defects. A journey missing from the
        map of a ticket with blockers is returned instead, as the blockers may
        add it: it is a defect only once the ticket no longer waits on them."""
        maps: dict[tuple[str, str | None, str], frozenset[str] | None] = {}
        unread: set[Ref] = set()
        unlanded: dict[Ref, tuple[Defect, ...]] = {}
        errors = 0
        for candidate in candidates:
            journeys = candidate.template.journeys
            if not journeys or states[candidate.ref] not in UNSTARTED or candidate.ref in held:
                continue
            qa = candidate.context.config.qa
            verify = qa.verify if qa else None
            if verify is None:
                found = [NO_VERIFY]
            else:
                key = (candidate.project.repo.lower(), candidate.base, verify)
                if key not in maps:
                    maps[key] = self._map_ids(candidate.project.repo, candidate.base, verify)
                    errors += maps[key] is None
                ids = maps[key]
                if ids is None:
                    unread.add(candidate.ref)
                    continue
                found = map_problems(journeys, ids)
            if candidate.lines.blocked_by:
                if missing := tuple(Defect(*problem) for problem in found if problem[0] == "features-unknown"):
                    unlanded[candidate.ref] = missing
                found = [problem for problem in found if problem[0] != "features-unknown"]
            if found:
                defects = tuple(Defect(code, reason) for code, reason in found)
                template = candidate.template
                candidate.template = replace(template, defects=template.defects + defects)
        return unread, unlanded, errors

    def _map_ids(self, repo: str, base: str | None, verify: str) -> frozenset[str] | None:
        try:
            sha = self.github.branch_sha(repo, base) if base else None
            if sha is not None:
                skill = resolve_verify_dir(self.github, repo, verify, sha)
                return map_ids(self.github.dir_names(repo, f"{skill}/features", sha))
            why = f"no {base or 'base'} branch"
        except Exception as exc:
            why = safe_ship_error(exc)
        self.log(f"feeder: {repo}@{base} feature map unreadable: {why}")
        return None

    def _sync_intake_attention(
        self, refused: Sequence[_Candidate], repos: set[str], now: float
    ) -> None:
        flags = {
            (c.issue.repo.lower(), c.issue.key, INTAKE_REFUSED): "; ".join(
                defect.reason for defect in c.template.defects
            )
            for c in refused
        }
        with self.queue.connect() as connection:
            attention.sync(connection, (INTAKE_REFUSED,), repos, flags, now)

    def _main_reads(
        self, contexts: Sequence[tuple[Project, FactoryContext]]
    ) -> tuple[dict[tuple[str, str], _MainLine], int]:
        eligible: list[tuple[Project, str, str, tuple[str, ...]]] = []
        for project, context in contexts:
            intake = project.intake
            assert intake is not None
            config = context.config
            label = github_intake_label(project, config.tickets)
            if label is None or intake.base_branches or not config.required_checks:
                continue
            base = project.base_for(None) or config.base_branch
            eligible.append((project, label, base, tuple(config.required_checks)))
        reads = self.fan_out(
            [(project.repo, base, required) for project, _, base, required in eligible], self._base_read
        )
        lines: dict[tuple[str, str], _MainLine] = {}
        errors = 0
        for (project, label, base, required), read in zip(eligible, reads):
            if isinstance(read, Exception):
                errors += 1
                self.log(f"feeder: cannot read main CI for {project.repo}@{base}: {safe_ship_error(read)}")
                read = MainRead(None, True)
            lines[(project.repo.lower(), base)] = _MainLine(project, label, required, read)
        return lines, errors

    def _base_read(self, line: tuple[str, str, Sequence[str]]) -> MainRead:
        repo, base, required = line
        checks = self.github.base_checks(repo, base)
        head, run = main_green(checks, required) or (None, None)
        return MainRead(main_red(checks, required), False, green_run=run, green_head=head)

    def _base_red(self, line: tuple[str, str, Sequence[str]]) -> MainRed | None:
        repo, base, required = line
        return main_red(self.github.base_checks(repo, base), required)

    def _file_main_fixes(self, lines: Mapping[tuple[str, str], _MainLine], now: float) -> int:
        errors = 0
        for (repo, base), line in lines.items():
            if self._bound_elsewhere(line.project):
                continue
            row = self._main_fix_row(repo, base)
            issue_open: bool | None = None
            feed_begun = False
            if row is not None and row.issue is not None:
                feed_begun = self._feed_begun(repo, row.issue)
                try:
                    if line.project.shared_repo:
                        record = self.github.issue_record(line.project.repo, row.issue)
                        issue_open = record.state == "open"
                        if not self._ours(line.project, record, filed=True):
                            if not issue_open:
                                self._retire_main_fix(row)
                            continue
                    else:
                        issue_open = self.github.issue_state(line.project.repo, row.issue) == "open"
                except Exception as exc:
                    self.log(f"feeder: cannot read main-fix {repo}#{row.issue}: {safe_ship_error(exc)}")
            if row is not None and not verified(row, line.read, repaired=True):
                line.hold = Wait(f"main-fix {repo}#{row.issue} waits for green required checks on {base}")
            try:
                repaired_at = None
                if row is not None and row.state == "open" and (
                    issue_open is False
                    or (
                        issue_open is True
                        and feed_begun
                        and line.read.red is None
                        and not line.read.failed
                        and not verified(row, line.read, repaired=True)
                    )
                ):
                    repaired_at = self._main_fix_repaired_at(line, row)
                if row is not None and verified(
                    row, line.read, repaired=needs_new_head(row, issue_open, repaired_at)
                ):
                    line.hold = None
                actions = decide(
                    row,
                    line.read,
                    issue_open=issue_open,
                    feed_begun=feed_begun,
                    repaired_at=repaired_at,
                    now=now,
                )
                with self.write_scope(repo, ours=True):
                    for action in actions:
                        if isinstance(action, File):
                            if self._main_fix_elsewhere(line, base) is not None:
                                continue
                            claimed = self._claim_main_fix(line, repo, base, action.red, now)
                            if claimed is not None:
                                self._post_main_fix(line, *claimed)
                            continue
                        if isinstance(action, MainFixComment):
                            self._comment_main_fix(line, action.row, action.red)
                            continue
                        if isinstance(action, Close):
                            self._close_main_fix(line, action.row)
                            continue
                        if isinstance(action, Overdue):
                            self.github.post_issue_comment_once(
                                line.project.repo, action.row.issue,
                                overdue_comment(action.row, line.required), overdue_marker(action.row),
                            )
                            continue
                        claim = None
                        if action.row.state == "filing":
                            claim = self._take_main_fix(action.row.marker, "filing")
                            if claim is None:
                                continue
                        if isinstance(action, Retire):
                            self._retire_main_fix(action.row)
                        elif claim is not None:
                            self._post_main_fix(line, action.row, claim)
            except ForeignTicketError:
                continue
            except Exception as exc:
                errors += 1
                self.log(f"feeder: main-fix for {repo}@{base} not filed yet: {safe_ship_error(exc)}")
        return errors

    def _main_fix_elsewhere(self, line: _MainLine, base: str) -> int | None:
        """On a shared repo, the open main-fix issue for base that another Factory has."""
        project = line.project
        if not project.shared_repo:
            return None
        with self.queue.connect() as connection:
            filed = {
                str(marker) for (marker,) in connection.execute(
                    f"SELECT marker FROM {MAIN_FIX_TABLE} WHERE repo = ? AND base = ?", (project.repo.lower(), base)
                )
            }
        for issue in self.github.open_labelled(project.repo, MAIN_FIX_LABEL):
            found = marker_in(issue.body, project.repo, base)
            if found is None or (found in filed and self._ours(project, issue, filed=True)):
                continue
            if (project.repo, issue.number) not in self._main_fix_notes:
                self._main_fix_notes.add((project.repo, issue.number))
                self.log(f"feeder: main-fix for {project.repo}@{base} left to #{issue.number}")
            return issue.number
        return None

    def _main_fix_repaired_at(self, line: _MainLine, row: MainFixRow) -> float | None:
        """When the newest PR for row's issue merged into row's base. A merge of the
        issue's feed PR that tracking has not recorded yet is recorded first, so every
        hold has a start; a deferred record raises and the hold stays."""
        assert row.issue is not None
        repo, issue = row.repo, str(row.issue)
        merges = self._main_fix_merges(repo, row.issue)
        with self.queue.connect() as connection:
            fed = connection.execute(
                f"SELECT pr_number FROM {FEEDER_TABLE} "
                "WHERE repo = ? AND issue = ? AND pr_number IS NOT NULL",
                (repo, issue),
            ).fetchone()
        if (
            fed is not None
            and int(fed[0]) not in dict(merges)
            and self.github.pull_state(line.project.repo, int(fed[0])) == "merged"
        ):
            must_write(self._close_merged_feed(repo, issue, int(fed[0])))
            merges = self._main_fix_merges(repo, row.issue)
        for pr, recorded_at in merges:
            if self.github.pull_base(line.project.repo, pr) == row.base:
                return recorded_at
        return None

    def _main_fix_merges(self, repo: str, issue: int) -> list[tuple[int, float]]:
        with self.queue.connect() as connection:
            if not _has_table(connection, merged_sources.TABLE):
                return []
            found = connection.execute(
                f"SELECT pr_number, recorded_at FROM {merged_sources.TABLE} "
                "WHERE repo = ? AND issue = ? ORDER BY recorded_at DESC",
                (repo, issue),
            ).fetchall()
        return [(int(pr), float(at)) for pr, at in found]

    def _feed_begun(self, repo: str, issue: int | str) -> bool:
        with self.queue.connect() as connection:
            found = connection.execute(f"SELECT 1 {_FEED_BEGUN}", (repo, str(issue), *HOLDING)).fetchone()
        return found is not None

    def _main_fix_rows(self) -> list[MainFixRow]:
        with self.queue.connect() as connection:
            rows = connection.execute(
                f"SELECT {', '.join(MainFixRow.__dataclass_fields__)} FROM {MAIN_FIX_TABLE} "
                "WHERE state IN ('filing', 'open', 'closing')"
            ).fetchall()
        return [MainFixRow(*row) for row in rows]

    def _main_fix_row(self, repo: str, base: str) -> MainFixRow | None:
        with self.queue.connect() as connection:
            row = connection.execute(
                f"SELECT {', '.join(MainFixRow.__dataclass_fields__)} FROM {MAIN_FIX_TABLE} "
                "WHERE repo = ? AND base = ? AND state IN ('filing', 'open', 'closing')",
                (repo, base),
            ).fetchone()
        return None if row is None else MainFixRow(*row)

    def _claim_main_fix(
        self, line: _MainLine, repo: str, base: str, red: MainRed, now: float
    ) -> tuple[MainFixRow, str] | None:
        tag = marker(repo, base, now)
        body = self._main_fix_body(line, base, red, tag)
        row = MainFixRow(repo, base, tag, "filing", None, red.head, now, issue_title(red), body)
        claim = uuid.uuid4().hex
        try:
            with self.queue.connect() as connection:
                values = {**asdict(row), "claimed_by": claim, "claimed_at": self.queue.now()}
                connection.execute(
                    f"INSERT INTO {MAIN_FIX_TABLE} ({', '.join(values)}) "
                    f"VALUES ({', '.join(':' + name for name in values)})",
                    values,
                )
        except sqlite3.IntegrityError:
            return None
        return row, claim

    def _take_main_fix(self, marker: str, state: str) -> str | None:
        claim = uuid.uuid4().hex
        now = self.queue.now()
        with self.queue.connect() as connection:
            taken = connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET claimed_by = ?, claimed_at = ? "
                "WHERE marker = ? AND state = ? AND (claimed_by IS NULL OR claimed_at <= ?)",
                (claim, now, marker, state, now - CLAIM_SECONDS),
            ).rowcount
        return claim if taken == 1 else None

    def _renew_main_fix(self, marker: str, claim: str, state: str) -> None:
        now = self.queue.now()
        with self.queue.connect() as connection:
            renewed = connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET claimed_at = ? "
                "WHERE marker = ? AND state = ? AND claimed_by = ? AND claimed_at > ?",
                (now, marker, state, claim, now - CLAIM_SECONDS),
            ).rowcount
        if renewed != 1:
            raise _ClaimLost(marker)

    def _release_main_fix(self, marker: str, claim: str) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET claimed_by = NULL WHERE marker = ? AND claimed_by = ?",
                (marker, claim),
            )

    def _retire_main_fix(self, row: MainFixRow) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET state = 'closed' WHERE marker = ? AND state = ?",
                (row.marker, row.state),
            )

    def _main_fix_body(self, line: _MainLine, base: str, red: MainRed, tag: str) -> str:
        runs = self._main_fix_runs(line.project.repo, red)
        evidence = self._main_fix_evidence(line.project.repo, red, runs)
        return issue_body(line.project.repo, base, line.required, red, evidence, tag)

    def _main_fix_runs(self, repo: str, red: MainRed) -> dict[str, Mapping[str, str] | None]:
        runs: dict[str, Mapping[str, str] | None] = {}
        for run_id in dict.fromkeys(check.run_id for check in red.checks):
            try:
                runs[run_id] = self.github.failed_run_logs(repo, run_id)
            except Exception as exc:
                self.log(f"feeder: {repo} run {run_id} log unavailable: {safe_ship_error(exc)}")
                runs[run_id] = None
        return runs

    def _main_fix_evidence(
        self, repo: str, red: MainRed, runs: Mapping[str, Mapping[str, str] | None]
    ) -> CIEvidence:
        logs = {
            job_id: log
            for run_id, run_logs in runs.items()
            if run_logs is not None
            for job_id, log in run_logs_by_job(
                run_logs, [check for check in red.checks if check.run_id == run_id]
            ).items()
        }
        failed = [
            FailedCheck(check.name, check.run_id, check.job_id,
                        f"https://github.com/{repo}/actions/runs/{check.run_id}")
            for check in red.checks
        ]
        return ci_evidence(failed=failed, logs=logs, limit=sys.maxsize)

    def _post_main_fix(self, line: _MainLine, row: MainFixRow, claim: str) -> None:
        repo = line.project.repo

        def before_post() -> None:
            if self._main_fix_elsewhere(line, row.base) is not None:
                raise _FiledElsewhere(row.marker)
            self._renew_main_fix(row.marker, claim, "filing")

        try:
            number = self.github.file_repo_issue(
                repo, row.title, row.body, (line.label, MAIN_FIX_LABEL), row.marker, row.filed_at,
                before_post=before_post,
            )
        except _ClaimLost:
            self._release_main_fix(row.marker, claim)
            self.log(f"feeder: main-fix for {repo}@{row.base} left to the feeder now holding it")
            return
        except _FiledElsewhere:
            self._retire_main_fix(row)
            return
        except Exception:
            self._release_main_fix(row.marker, claim)
            raise
        keep = self._close_main_fix_duplicates(repo, row, number)
        # Two Factories can file at once: the lower number stays.
        first = self._main_fix_elsewhere(line, row.base)
        if first is not None and first < keep:
            self.github.close_issue(
                repo, keep, f"Closing as a duplicate of #{first}, the main-fix issue for this red streak."
            )
            self._retire_main_fix(row)
            return
        with self.queue.connect() as connection:
            connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET state = 'open', issue = ? "
                "WHERE marker = ? AND state IN ('filing', 'open')",
                (keep, row.marker),
            )
        self._release_main_fix(row.marker, claim)
        self.log(f"feeder: filed main-fix {repo}#{keep} for red {row.base} at {row.last_head[:8]}")

    def _comment_main_fix(self, line: _MainLine, row: MainFixRow, red: MainRed) -> None:
        repo = line.project.repo
        claim = self._take_main_fix(row.marker, "open")
        if claim is None:
            return
        try:
            runs = self._main_fix_runs(repo, red)
            if None in runs.values():
                raise RuntimeError(f"a log of red {red.head[:8]} is unreadable")
            evidence = self._main_fix_evidence(repo, red, runs)
            tag = head_marker(row, red.head)
            body = head_comment(row.base, red, evidence, tag)
            self._renew_main_fix(row.marker, claim, "open")
            self.github.post_issue_comment_once(repo, row.issue, body, tag)
        except _ClaimLost:
            self._release_main_fix(row.marker, claim)
            self.log(f"feeder: main-fix {repo}#{row.issue} left to the feeder now holding it")
            return
        except Exception:
            self._release_main_fix(row.marker, claim)
            raise
        with self.queue.connect() as connection:
            connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET last_head = ?, body = body || ?, claimed_by = NULL "
                "WHERE marker = ? AND claimed_by = ?",
                (red.head, body, row.marker, claim),
            )
        self.log(f"feeder: added {red.head[:8]} log to main-fix {repo}#{row.issue}")

    def _close_main_fix(self, line: _MainLine, row: MainFixRow) -> None:
        repo = line.project.repo
        claim = self._begin_main_fix_close(row)
        if claim is None:
            return
        try:
            self.github.post_issue_comment_once(repo, row.issue, close_comment(row), close_marker(row))
            self.github.close_issue(repo, row.issue, None)
        except Exception:
            self._release_main_fix(row.marker, claim)
            raise
        with self.queue.connect() as connection:
            connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET state = 'closed-unfed', claimed_by = NULL "
                "WHERE marker = ? AND claimed_by = ?",
                (row.marker, claim),
            )
        self.log(f"feeder: closed never-fed main-fix {repo}#{row.issue} on {row.base}")

    def _begin_main_fix_close(self, row: MainFixRow) -> str | None:
        claim = uuid.uuid4().hex
        now = self.queue.now()
        with self.queue.connect() as connection:
            taken = connection.execute(
                f"UPDATE {MAIN_FIX_TABLE} SET state = 'closing', claimed_by = ?, claimed_at = ? "
                "WHERE marker = ? AND state IN ('open', 'closing') "
                f"AND (claimed_by IS NULL OR claimed_at <= ?) AND NOT EXISTS (SELECT 1 {_FEED_BEGUN})",
                (claim, now, row.marker, now - CLAIM_SECONDS, row.repo, str(row.issue), *HOLDING),
            ).rowcount
        return claim if taken == 1 else None

    def _close_main_fix_duplicates(self, repo: str, row: MainFixRow, posted: int) -> int:
        found = (posted, *self.github.marked_issues(repo, row.marker, row.filed_at))
        keep = min(found)
        for duplicate in sorted(set(found) - {keep}):
            self.github.close_issue(
                repo, duplicate, f"Closing as a duplicate of #{keep}, the main-fix issue for this red streak."
            )
        return keep

    def _line_stops(
        self,
        candidates: Sequence[_Candidate],
        begun: Collection[Ref],
        refused: Collection[Ref],
        mains: Mapping[tuple[str, str], _MainLine],
    ) -> tuple[dict[tuple[str, str | None], Wait | None], int]:
        """Why each base stops the line, read once per poll, and how many
        reads failed. A failed read stops the line on that base."""
        stops: dict[tuple[str, str | None], Wait | None] = {}
        for key, main in mains.items():
            if main.read.failed:
                stops[key] = Wait(f"main CI unreadable for {key[1]}")
            elif main.read.red is not None:
                stops[key] = main.read.red.wait
            else:
                stops[key] = main.hold
        reads: dict[tuple[str, str | None], tuple[str, str, Sequence[str]]] = {}
        for candidate in candidates:
            required = candidate.context.config.required_checks
            base = candidate.base
            if (
                base is None
                or not required
                or candidate.line in stops
                or candidate.line in reads
                or candidate.ref in begun
                or candidate.ref in refused
            ):
                continue
            reads[candidate.line] = (candidate.project.repo, base, required)
        errors = 0
        for (line, (repo, base, _)), red in zip(
            reads.items(), self.fan_out(list(reads.values()), self._base_red)
        ):
            if isinstance(red, Exception):
                errors += 1
                self.log(f"feeder: cannot read main CI for {repo}@{base}: {safe_ship_error(red)}")
                stops[line] = Wait(f"main CI unreadable for {base}")
            else:
                stops[line] = None if red is None else red.wait
        return stops, errors

    def _target_holds(
        self,
        candidates: Sequence[_Candidate],
        begun: Collection[Ref],
        refused: Collection[Ref],
        repos: set[str],
        now: float,
    ) -> tuple[dict[Ref, Wait], int]:
        holds: dict[Ref, Wait] = {}
        unread: list[Ref] = []
        errors = 0
        targets: list[tuple[_Candidate, str]] = []
        for candidate in candidates:
            target = candidate.template.target_branch
            if target is None or candidate.ref in begun or candidate.ref in refused:
                continue
            targets.append((candidate, target))
        shas = self.fan_out(
            [(candidate.project.repo, target) for candidate, target in targets],
            lambda read: self.github.branch_sha(*read),
        )
        for (candidate, target), sha in zip(targets, shas):
            repo = candidate.project.repo
            if isinstance(sha, Exception):
                errors += 1
                unread.append(candidate.ref)
                self.log(f"feeder: cannot read target branch {repo}@{target}: {safe_ship_error(sha)}")
                holds[candidate.ref] = Wait(f"target branch {target} was not read")
                continue
            if sha is not None:
                continue
            wait = Wait(f"target branch {target} does not exist", TARGET_BRANCH_MISSING)
            holds[candidate.ref] = wait
            issue = candidate.issue
            self.queue.enqueue(
                JobRequest(
                    repo=repo,
                    ticket_id=issue.key,
                    action="blocked",
                    recipient="grok",
                    source_comment_id=f"feeder-target:{issue.key}:{target}",
                    timeout_seconds=resolve_job_timeout(self.config, repo) * 60,
                    detail=json.dumps(
                        {
                            "project_bot": candidate.project.grok_bot,
                            "detail": (
                                f"{_ticket_name(issue)} is held: {wait.reason}; "
                                "it feeds on the first poll the branch exists."
                            ),
                            "link": issue.url,
                            "ticket_url": issue.url,
                        },
                        sort_keys=True,
                    ),
                ),
                dedupe_key=f"feeder-target:{repo.lower()}:{issue.key}:{target}",
            )
            self.log(f"feeder: {issue.repo}#{issue.key} held: {wait.reason}")
        flags = {
            (ref.repo, ref.key, wait.attention): wait.reason
            for ref, wait in holds.items()
            if wait.attention is not None
        }
        with self.queue.connect() as connection:
            for ref in unread:
                row = connection.execute(
                    "SELECT detail FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                    (ref.repo, ref.key, TARGET_BRANCH_MISSING),
                ).fetchone()
                if row is not None:
                    flags[(ref.repo, ref.key, TARGET_BRANCH_MISSING)] = row[0]
            attention.sync(connection, (TARGET_BRANCH_MISSING,), repos, flags, now)
        return holds, errors

    def _stack_parents(
        self,
        candidates: Sequence[_Candidate],
        pending: Collection[Ref],
        begun: Collection[Ref],
        skip: Collection[Ref],
    ) -> tuple[dict[Ref, Wait], int]:
        holds: dict[Ref, Wait] = {}
        errors = 0
        aliases: dict[Ref, set[Ref]] | None = None
        for candidate in candidates:
            if candidate.ref not in pending or candidate.ref in skip:
                continue
            if candidate.ref not in begun:
                target = candidate.template.target_branch
            else:
                row = self._row(candidate)
                target = row["base_branch"] if row["target_source"] == "ticket" else None
            if target is None:
                continue
            repo = candidate.project.repo
            try:
                number = self.github.find_pull(repo, target)
            except Exception as exc:
                errors += 1
                self.log(f"feeder: cannot read the open PR on {repo}@{target}: {safe_ship_error(exc)}")
                holds[candidate.ref] = Wait(f"open PR on target branch {target} was not read")
                continue
            if number is None:
                continue
            pull = github_ref(repo, number)
            if aliases is None:
                aliases = self._tickets_by_pull()
            parent = frozenset({pull, *aliases.get(pull, ())})
            lines = stacked_lines(candidate.lines, parent)
            if lines is not None:
                candidate.lines = lines
                continue
            if candidate.ref in begun:
                continue
            defect = Defect(
                "stack-without-depends",
                f"`Target branch: {target}` is the head of open PR #{number}, "
                f"but no `Depends on` line names #{number} or its ticket",
            )
            candidate.template = replace(candidate.template, defects=(*candidate.template.defects, defect))
        return holds, errors

    def _tickets_by_pull(self) -> dict[Ref, set[Ref]]:
        aliases: dict[Ref, set[Ref]] = {}
        for ref, row in self._feeder_rows().items():
            if row.pull is not None:
                aliases.setdefault(row.pull, set()).add(ref)
        with self.queue.connect() as connection:
            sources = read_sources(connection)
        for (repo, ticket_id), (source, number) in sources.items():
            if number is not None and number.isdigit():
                aliases.setdefault(github_ref(repo, number), set()).update(
                    _ticket_ref(repo, value) for value in (ticket_id, source)
                )
        return aliases

    # -- gates (#156) ----------------------------------------------------------------

    def _in_flight_go(
        self, rows: Mapping[Ref, _Holder], ended: set[Ref], candidates: Sequence[_Candidate]
    ) -> _GoRecovery:
        repos = {p.repo.lower(): p.repo for p in self.config.projects}
        linear_ids = {c.ref: linear_id for c in candidates if (linear_id := _linear_id(c.issue)) is not None}
        accepted: dict[Ref, str] = {}
        unreadable: set[Ref] = set()
        errors = 0
        for ref, row in rows.items():
            if not row.in_flight or row.released or ref in ended:
                continue
            if row.go_id is not None:
                accepted[ref] = row.go_id
                continue
            if row.pull is None:
                continue
            try:
                if ref.tracker == "linear":
                    if self.linear is None or ref not in linear_ids:
                        unreadable.add(ref)
                        continue
                    comments = self.linear.linear_comments(linear_ids[ref])
                else:
                    comments = self.github.comments(repos.get(ref.repo, ref.repo), int(row.pull.key))
                go = _existing_comment(comments, "go", self._orchestrator_authors(ref.tracker))
            except Exception as exc:
                unreadable.add(ref)
                errors += 1
                self.log(f"feeder: cannot read go for {ref.repo}#{ref.key}: {safe_ship_error(exc)}")
                continue
            if go is not None:
                accepted[ref] = go.id
        return _GoRecovery(accepted, unreadable, errors)

    def _gates(
        self,
        candidates: Sequence[_Candidate],
        states: Mapping[Ref, str],
        pulls: Mapping[Ref, Ref],
        read_repos: Collection[str],
        refused: Collection[Ref] = frozenset(),
        unless_waiting: Collection[Ref] = frozenset(),
    ) -> tuple[
        dict[Ref, Wait],
        dict[tuple[str, str, str], str],
        Holds,
        _GoRecovery,
        bool,
        dict[Ref, int],
        dict[Ref, int | None],
        dict[Ref, list[_PinDecision]],
    ]:
        """A ticket refused at intake is not gated, but every candidate, fed or not,
        passes its tier to its blockers. A ticket in `unless_waiting` is
        refused too once the statuses show it waits on no blocker. A verified
        feed that failed midway is gated again on all its blockers, enrolled
        or not, as its proof covers only the poll that read it."""
        rows = self._feeder_rows()
        linear_refs = {ref.key: ref for ref in rows if ref.tracker == "linear"}
        linear_refs.update({c.ref.key: c.ref for c in candidates if c.ref.tracker == "linear"})

        def linear_ref(repo: str, key: str) -> Ref:
            return linear_refs.get(key) or Ref("linear", repo.lower(), key)

        lines_of = {
            c.ref: replace(c.lines, blocked_by=frozenset(
                linear_ref(ref.repo, ref.key) if ref.tracker == "linear" else ref
                for ref in c.lines.blocked_by
            ))
            for c in candidates
            if c.lines.blocked_by
        }
        pull_of = {ref: row.pull for ref, row in rows.items() if row.pull is not None}
        known = set(rows) | set(pull_of.values()) | set(pulls.values()) | {c.ref for c in candidates}
        watched = {ref: row.pull for ref, row in rows.items() if row.watch and row.pull is not None}
        tracked = {project.repo.lower() for project in self.config.projects}
        enrolled = {
            consumer for consumer, blocker in self.verified_pins.policies
            if consumer in lines_of and blocker in lines_of[consumer].blocked_by
        }
        regated = {
            ref for ref in lines_of
            if states[ref] in IN_FLIGHT and (ref in enrolled or (ref in rows and rows[ref].verified))
        }

        def scope(refused: Collection[Ref]):
            unstarted = [
                c for c in candidates if states[c.ref] in UNSTARTED and c.ref not in refused
            ]
            gated = {
                ref: lines for ref, lines in lines_of.items()
                if ref not in refused and (states[ref] in UNSTARTED or ref in regated)
            }
            conflicts = {
                ref for c in candidates
                if states[c.ref] in (*UNSTARTED, *IN_FLIGHT) and c.ref not in refused
                for ref in c.lines.conflicts_with
            }
            flaggable = {ref: lines for ref, lines in lines_of.items() if ref not in refused}
            outside = {
                ref
                for lines in flaggable.values()
                for ref in lines.blocked_by
                if ref not in known and ref.repo in tracked
            }
            return unstarted, gated, conflicts, flaggable, outside

        unstarted, gated, conflicts, flaggable, outside = scope(refused)
        blockers = {ref for lines in gated.values() for ref in lines.blocked_by}
        via = {ref: pull_of[ref] for ref in blockers if ref in pull_of}
        linear = {
            linear_ref(c.issue.repo, key): linear_status(state_type)
            for c in candidates
            for key, state_type in c.issue.blocked_by
        }
        external = {ref for ref in conflicts if ref not in known}
        needed = {ref for ref in blockers | outside if ref.tracker == "github"}
        needed |= set(via.values()) | external
        needed |= set(watched.values())
        sources = {
            ref for ref in watched.keys() - {c.ref for c in candidates}
            if ref.tracker == "github" and ref.repo in read_repos
        }
        needed |= sources
        statuses: dict[Ref, RefStatus] = {}
        ok = True
        if needed:
            try:
                statuses = dict(self.github.ref_statuses(needed))
            except Exception as exc:
                ok = False
                self.log(f"feeder: cannot read blocker status: {safe_ship_error(exc)}")
        statuses.update(linear)
        for blocker, pull in via.items():
            if _progress(statuses, pull) is Progress.DONE:
                statuses[blocker] = statuses[pull]
        proven, pins = self._verified_edges(gated, statuses)
        waiting = blocker_waits(gated, statuses, verified_review_heads=proven)
        pair_waits = {
            c.ref: Wait("waiting on its paired correction") for c in candidates
            if states[c.ref] in (*UNSTARTED, *IN_FLIGHT)
            and c.ref not in refused and c.ref not in waiting and c.ref not in pins
            and self.verified_pins.refuses(c.ref, lines_of.get(c.ref, c.lines))
        }
        if late := set(unless_waiting) - set(refused) - waiting.keys() - pair_waits.keys():
            unstarted, gated, conflicts, flaggable, outside = scope({*refused, *late})
            external = {ref for ref in conflicts if ref not in known}
        lineage = self._split_lineage({*rows, *(c.ref for c in candidates)})
        holds = Holds(
            policies={
                c.ref.repo: PathPolicy(
                    shared=c.context.config.shared_paths,
                    exclusive=c.context.config.exclusive_paths,
                    max_holders=c.context.config.max_holders_per_path,
                )
                for c in candidates
            },
            lineage=lineage,
            unrecorded=self._unrecorded_split_children(candidates, lineage),
        )
        released: list[Ref] = []
        labelled: list[Ref] = []
        closed: dict[Ref, tuple[Ref, str]] = {}
        reopening = self._own_closing({rows[ref].ticket for ref in watched if rows[ref].ticket})
        listed_open = {c.ref for c in candidates}
        self.unsettled_closures &= {rows[ref].ticket for ref in watched if ref not in listed_open}
        for ref, pull in sorted(watched.items()):
            ticket = rows[ref].ticket
            if (
                ticket is not None
                and ref in sources
                and _progress(statuses, ref) in (Progress.DONE, Progress.UNFINISHED)
                and _progress(statuses, pull) is not Progress.DONE
            ):
                self.unsettled_closures.add(ticket)
            if (status := statuses.get(pull)) is not None and status.abandoned:
                labelled.append(ref)
            elif (
                not rows[ref].released
                and ticket not in reopening
                and _progress(statuses, pull) in (Progress.DONE, Progress.UNFINISHED)
            ):
                released.append(ref)
            elif (
                ref in sources
                # Cached statuses can predate the closure or still show the factory's own close;
                # the confirmation reads both again.
                and (
                    closed_under_open_pull(
                        statuses.get(ref),
                        RefStatus(Progress.OPEN, is_pull=True) if ticket in reopening else status,
                    )
                    or (ticket in self.unsettled_closures and _progress(statuses, ref) is Progress.OPEN)
                )
                and (marker := self._confirm_closed_source(ref, pull, ticket)) is not None
            ):
                closed[ref] = (pull, marker)
        ended = {*released, *labelled}
        if self._end_holds(released, labelled, closed):
            ended |= closed.keys()
            self.unsettled_closures -= {rows[ref].ticket for ref in closed}
        recovery = self._in_flight_go(rows, ended, candidates)
        holders = {
            ref: row
            for ref, row in rows.items()
            if not row.released and ref not in ended
            and (not row.in_flight or ref in recovery.accepted or ref in recovery.unreadable)
            and (row.lines or ref in conflicts or row.pull in conflicts or holds.conflict_aliases(ref) & conflicts)
        }
        capped = self._capped({row.ticket for row in holders.values() if row.ticket})
        flips: list[tuple[Ref, bool]] = []
        for ref, row in sorted(holders.items()):
            pull = row.pull
            is_capped = row.ticket in capped
            if is_capped != row.capped_release:
                flips.append((ref, is_capped))
            holds.take(ref, () if pull is None else (pull,), _holding(row.lines, is_capped))
        for ref in sorted(external):
            status = statuses.get(ref)
            if status is None:
                holds.take(ref, (), GateLines(), "status unreadable")
            elif status.is_pull and status.progress is Progress.OPEN:
                holds.take(ref, (), GateLines())
        self._flip_capped(flips)
        shared = {repo: policy.shared for repo, policy in holds.policies.items()}
        blocks = _dependents_by_blocker(candidates, gated, pull_of)
        unblocks = critical_path_counts(candidates, blocks, {c.ref for c in unstarted}, shared)
        inherits = _dependents_by_blocker(candidates, lines_of, pull_of)
        tiers = effective_tiers(candidates, inherits)
        gates: dict[Ref, set[Ref]] = {}
        for dependent, lines in flaggable.items():
            for blocker in lines.blocked_by & outside:
                if _progress(statuses, blocker) is Progress.OPEN:
                    gates.setdefault(blocker, set()).add(dependent)
        critical: dict[tuple[str, str, str], str] = {}
        for blocker, dependents in gates.items():
            found = _with_dependents(inherits, dependents)
            best = min((tier for ref in found if (tier := tiers[ref]) is not None), default=None)
            critical[(blocker.repo, blocker.key, ATTENTION_CRITICAL_PATH)] = (
                f"gates {len(found)} candidates, best tier {'none' if best is None else best}"
            )
        waits = {**pair_waits, **blocker_waits(gated, statuses, verified_review_heads=proven)}
        return waits, critical, holds, recovery, ok, unblocks, tiers, pins

    def _verified_edges(
        self, gated: Mapping[Ref, GateLines], statuses: Mapping[Ref, RefStatus]
    ) -> tuple[dict[tuple[Ref, Ref], VerifiedDependencyResult], dict[Ref, list[_PinDecision]]]:
        """The proof of each enrolled edge whose blocker is open, and the pins to stamp for it.

        A pair releases an open blocker only on proof of both its sides, and both get a pin, even when the other
        blocker already completed."""
        now = self.queue.now()
        usable = {
            (consumer, blocker): policy
            for (consumer, blocker), policy in self.verified_pins.policies.items()
            if consumer in gated and blocker in gated[consumer].blocked_by
            and policy.dependency == blocker
            and now < now + policy.max_read_age_seconds < inf
        }
        active = {pair for pair in usable if _progress(statuses, pair[1]) is Progress.OPEN}
        if not active:
            return {}, {}
        pairs: dict[Ref, list[tuple[Ref, Ref]]] = {
            consumer: [pair for pair in usable if pair[0] == consumer and self.verified_pins.paired(pair)]
            for consumer, _ in filter(self.verified_pins.paired, active)
        }
        needed = {pair: usable[pair] for pair in usable if pair in active or pair in pairs.get(pair[0], ())}
        evidence: dict[tuple[Ref, Ref], VerifiedDependencyEvidence] = {}
        for pair, policy in needed.items():
            try:
                evidence[pair] = self.verified_pins.read_evidence(pair, policy)
            except Exception as exc:
                consumer, blocker = pair
                self.log(
                    f"feeder: cannot read verified evidence for {consumer.repo} {consumer.key} "
                    f"on {blocker.label(consumer.repo)}: {safe_ship_error(exc)}"
                )
        at = self.queue.now()
        _, results = evaluate_blocker_waits(gated, statuses, needed, evidence, now=at)
        for sides in pairs.values():
            if len(sides) < 2 or not all(results[side].satisfied for side in sides):
                for side in sides:
                    del results[side]
        pins: dict[Ref, list[_PinDecision]] = {}
        for (consumer, blocker), result in results.items():
            if result.satisfied:
                pins.setdefault(consumer, []).append(
                    _PinDecision(blocker, needed[consumer, blocker], result, at)
                )
        return results, pins

    def _recheck_pins(self) -> int:
        with self.queue.connect() as connection:
            pins = _live_fresh_pins(connection)
        if not pins:
            return 0
        checks = [(pin, check_pin(pin, self.verified_pins, clock=self.queue.now, log=self.log)) for pin in pins]

        def work(connection: sqlite3.Connection) -> None:
            for pin, check in mark_failed_pins(
                connection, checks, self.verified_pins, stage="recheck", now=self.queue.now(),
            ):
                refresh_pin(connection, *pin_key(pin), checked_at=check.at, fresh_until=check.fresh_until)

        if bookkeeping_write(self.queue.connect, work, site="_recheck_pins", ledger=self.ledger):
            return 0
        self.log("feeder: verified pins not rechecked, orch.db is locked; retrying next poll")
        return 1

    def _split_lineage(self, refs: Collection[Ref]) -> dict[Ref, frozenset[Ref]]:
        """Each GitHub ticket's trusted split ancestors, as their issue and PR refs."""
        lineage: dict[Ref, frozenset[Ref]] = {}
        with self.queue.connect() as connection:
            for ref in refs:
                if ref.tracker != "github":
                    continue
                if ancestors := read_split_ancestors(connection, ref.repo, int(ref.key)):
                    lineage[ref] = frozenset(
                        github_ref(ref.repo, number)
                        for ancestor in ancestors
                        for number in (ancestor.parent_issue, ancestor.parent_pr)
                    )
        return lineage

    def _unrecorded_split_children(
        self, candidates: Collection[_Candidate], lineage: Mapping[Ref, frozenset[Ref]]
    ) -> frozenset[Ref]:
        """Candidates marked as a child of a split still filing whose lineage
        is not yet recorded. A marker only defers; it never grants lineage."""
        marked = {
            c.ref: plans
            for c in candidates
            if c.ref.tracker == "github" and c.ref not in lineage
            and (plans := split_marker_plans(c.issue.body))
        }
        if not marked:
            return frozenset()
        with self.queue.connect() as connection:
            pending = {repo: pending_split_plans(connection, repo) for repo in {ref.repo for ref in marked}}
        return frozenset(ref for ref, plans in marked.items() if plans & pending[ref.repo])

    def _feeder_rows(self) -> dict[Ref, _Holder]:
        """Tickets fed or feeding, and whether each one's PR status is still read."""
        with self.queue.connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"""
                SELECT repo, issue, tracker, pr_number, ticket_id, touches, conflicts,
                       released, capped_release, state, go_comment_id, verified_feed,
                       NOT released OR state IN ({",".join("?" * len(FED))}) AS watch
                FROM {FEEDER_TABLE} AS feed
                WHERE state IN ({",".join("?" * len(HOLDING))})
                """,
                (*FED, *HOLDING),
            ).fetchall()
        found: dict[Ref, _Holder] = {}
        for row in rows:
            ref = Ref(row["tracker"], row["repo"], row["issue"])
            pull = github_ref(row["repo"], row["pr_number"]) if row["pr_number"] else None
            touches = frozenset(json.loads(row["touches"] or "[]"))
            conflicts = frozenset(Ref(*item) for item in json.loads(row["conflicts"] or "[]"))
            lines = GateLines(touches=touches, conflicts_with=conflicts)
            found[ref] = _Holder(
                lines=lines,
                pull=pull,
                released=bool(row["released"]),
                ticket=(row["repo"], row["ticket_id"]) if row["ticket_id"] else None,
                capped_release=bool(row["capped_release"]),
                watch=bool(row["watch"]),
                in_flight=row["state"] in IN_FLIGHT,
                go_id=row["go_comment_id"],
                verified=bool(row["verified_feed"]),
            )
        return found

    def _started(self) -> set[tuple[str, str]]:
        """The (repo, ticket_id) of tickets the dispatcher took past
        questions whose feed is not in flight; read-only."""
        with self.queue.connect() as connection:
            if not _has_table(connection, "ticket_state"):
                return set()
            columns = {row[1] for row in connection.execute("PRAGMA table_info(ticket_state)")}
            if not {"repo", "ticket_id", "workflow_state"} <= columns:
                return set()
            return {
                (str(repo).lower(), str(ticket_id))
                for repo, ticket_id in connection.execute(
                    f"""
                    SELECT ticket.repo, ticket.ticket_id FROM ticket_state AS ticket
                    WHERE COALESCE(ticket.workflow_state, 'intake') NOT IN ('intake', 'refused', 'questions')
                      AND NOT EXISTS (
                        SELECT 1 FROM {FEEDER_TABLE} AS feed
                        WHERE feed.repo = lower(ticket.repo) AND feed.issue = ticket.ticket_id
                          AND feed.state IN ({",".join("?" * len(IN_FLIGHT))})
                      )
                    """,
                    IN_FLIGHT,
                )
            }

    def _capped(self, tickets: set[tuple[str, str]]) -> set[tuple[str, str]]:
        """The (repo, ticket_id) of tickets whose round is capped and not
        stuck; read-only, and empty on a database without that state."""
        if not tickets:
            return set()
        with self.queue.connect() as connection:
            if not _has_table(connection, "ticket_state"):
                return set()
            columns = {row[1] for row in connection.execute("PRAGMA table_info(ticket_state)")}
            if not {"repo", "ticket_id", "workflow_state"} <= columns:
                return set()
            stuck = " AND stuck = 0" if "stuck" in columns else ""
            found = {
                (str(repo), str(ticket_id))
                for repo, ticket_id in connection.execute(
                    f"SELECT repo, ticket_id FROM ticket_state WHERE workflow_state = 'capped'{stuck}"
                )
            }
        return found & tickets

    def _own_closing(self, tickets: set[tuple[str, str]]) -> set[tuple[str, str]]:
        if not tickets:
            return set()
        with self.queue.connect() as connection:
            if not _has_table(connection, "ticket_state"):
                return set()
            columns = {row[1] for row in connection.execute("PRAGMA table_info(ticket_state)")}
            if not {"repo", "ticket_id", "own_close_step", "own_close_at"} <= columns:
                return set()
            found = {
                (str(repo), str(ticket_id))
                for repo, ticket_id in connection.execute(
                    "SELECT repo, ticket_id FROM ticket_state WHERE own_close_step = 'closing' "
                    "OR own_close_at > ?",
                    (self.queue.now() - OWN_CLOSE_SETTLE_SECONDS,),
                )
            }
        return found & tickets

    def _flip_capped(self, flips: Sequence[tuple[Ref, bool]]) -> None:
        """Record and log a holder releasing its paths (capped) or taking them back."""
        if not flips:
            return
        with self.queue.connect() as connection:
            connection.executemany(
                f"UPDATE {FEEDER_TABLE} SET capped_release = ? WHERE repo = ? AND issue = ?",
                [(int(capped), ref.repo, ref.key) for ref, capped in flips],
            )
        for ref, capped in flips:
            name = f"{ref.repo}#{ref.key}"
            self.log(
                f"feeder: released locks of {name} (capped)" if capped
                else f"feeder: re-held locks of {name}"
            )

    def _project_of(self, ref: Ref) -> Project:
        return next(project for project in self.config.projects if project.repo.lower() == ref.repo)

    def _confirm_closed_source(self, ref: Ref, pull: Ref, ticket: tuple[str, str] | None) -> str | None:
        """Why the row retires, or None. Reads both again: the batched statuses can be
        cached, and report an open issue as done once any PR linked to it merges.
        An open issue, a merged PR or a completed split parent settles the ticket's closure.
        A failed read or a closed PR, which can reopen, leaves it unsettled, so it cannot ship."""
        project = self._project_of(ref)
        try:
            record = self.github.issue_record(project.repo, int(ref.key))
            state = self.github.pull_state(project.repo, int(pull.key)) if record.state == "closed" else None
            settled = state in (None, "merged") or (
                state == "open"
                and record.reason == "completed"
                and self._is_split_parent(project, record, int(pull.key))
            )
        except Exception as exc:
            self.log(f"feeder: cannot confirm {ref.repo}#{ref.key} closed: {safe_ship_error(exc)}")
            return None
        if settled:
            self.unsettled_closures.discard(ticket)
        if settled or state != "open":
            return None
        return source_issue_closed_reason(ref.key, pull.key, record.reason)

    def _wake_closed_source(self, connection: sqlite3.Connection, ref: Ref, pull: Ref, marker: str) -> None:
        project = self._project_of(ref)
        repo = project.repo
        self.queue.enqueue_in_transaction(
            connection,
            JobRequest(
                repo=repo,
                ticket_id=pull.key,
                action="blocked",
                recipient="grok",
                source_comment_id=f"{CLOSED_SOURCE_WAKE}{ref.key}:{pull.key}",
                timeout_seconds=resolve_job_timeout(self.config, repo) * 60,
                detail=json.dumps(
                    {
                        "project_bot": project.grok_bot,
                        "detail": (
                            f"{repo}: {marker}. Its path holds are released and it will not be fed again. "
                            f"Close PR #{pull.key} if its work is no longer wanted."
                        ),
                        "link": f"https://github.com/{repo}/pull/{pull.key}",
                        "ticket_url": f"https://github.com/{repo}/issues/{ref.key}",
                        "issue": ref.key,
                        "pull": pull.key,
                    },
                    sort_keys=True,
                ),
            ),
            dedupe_key=f"{CLOSED_SOURCE_WAKE}{ref.repo}:{ref.key}:{pull.key}",
        )

    def _end_holds(
        self, released: Sequence[Ref], labelled: Sequence[Ref], closed: Mapping[Ref, tuple[Ref, str]]
    ) -> bool:
        """A holder whose PR merged or closed stops holding, for good; a fed or
        done row whose PR carries orch:state/abandoned is abandoned too. So is any
        row whose issue closed under its open PR, with one wake to close that PR.
        False when a locked orch.db deferred the write; a closed row then still holds."""
        if not released and not labelled and not closed:
            return True
        retired: list[tuple[Ref, str]] = []

        def work(connection: sqlite3.Connection) -> None:
            retired.clear()
            connection.executemany(
                f"UPDATE {FEEDER_TABLE} SET released = 1 WHERE repo = ? AND issue = ?",
                [(ref.repo, ref.key) for ref in (*released, *labelled)],
            )
            for ref in labelled:
                cursor = connection.execute(
                    f"UPDATE {FEEDER_TABLE} SET state = 'abandoned', "
                    "waiting_reason = 'PR labelled orch:state/abandoned' "
                    f"WHERE repo = ? AND issue = ? AND state IN ({','.join('?' * len(FED))})",
                    (ref.repo, ref.key, *FED),
                )
                if cursor.rowcount:
                    retired.append((ref, "PR labelled orch:state/abandoned"))
            for ref, (pull, reason) in closed.items():
                cursor = connection.execute(
                    f"UPDATE {FEEDER_TABLE} SET state = 'abandoned', waiting_reason = ?, "
                    "released = 1, error = NULL "
                    f"WHERE repo = ? AND issue = ? AND state IN ({','.join('?' * len(HOLDING))})",
                    (reason, ref.repo, ref.key, *HOLDING),
                )
                if cursor.rowcount:
                    self._wake_closed_source(connection, ref, pull, reason)
                    retired.append((ref, reason))

        if not bookkeeping_write(self.queue.connect, work, site="_end_holds", ledger=self.ledger):
            self.log("feeder: ended holds not recorded, orch.db is locked; retrying next poll")
            return False
        for ref, reason in retired:
            self.log(f"feeder: retired {ref.repo}#{ref.key}: {reason}")
        return True

    def _sync_attention(
        self,
        waits: Mapping[Ref, Wait],
        critical: Mapping[tuple[str, str, str], str],
        repos: set[str],
        every_repo_read: bool,
        now: float,
    ) -> None:
        flags = {
            (ref.repo, ref.key, wait.attention): wait.reason
            for ref, wait in waits.items()
            if wait.attention is not None
        }
        tracked = {project.repo.lower() for project in self.config.projects} if every_repo_read else set()
        with self.queue.connect() as connection:
            attention.sync(connection, WAIT_REASONS, repos, flags, now)
            attention.sync(connection, (ATTENTION_CRITICAL_PATH,), tracked, critical, now)

    def _sync_idle(
        self,
        blocked: Sequence[tuple[_Candidate, Wait]],
        busy: set[str],
        repos: set[str],
        now: float,
    ) -> None:
        """Flag each ticket waiting on open blockers in a project with nothing
        in flight, and wake the project's Grok bot once per stall. busy holds
        the repos that fed a ticket or had one wait on capacity this poll."""
        stalls: dict[str, list[tuple[_Candidate, Wait]]] = {}
        for candidate, wait in blocked:
            if candidate.ref.repo not in busy:
                stalls.setdefault(candidate.ref.repo, []).append((candidate, wait))
        scope = set(repos)
        seen: dict[str, float] = {}
        with self.queue.connect() as connection:
            for repo in sorted(stalls):
                running, seen[repo] = connection.execute(
                    "SELECT COALESCE(SUM(state IN ('queued', 'running')), 0),"
                    " COALESCE(MAX(MAX(created_at, COALESCE(finished_at, created_at))), 0)"
                    " FROM jobs WHERE lower(repo) = ? AND recipient != 'grok'",
                    (repo,),
                ).fetchone()
                pending = connection.execute(
                    f"{_FED_WITHOUT_JOB} AND item.repo = ?", (now - FED_PENDING_SECONDS, repo)
                ).fetchone()[0]
                if running or pending:
                    del stalls[repo]
                    continue
                project = stalls[repo][0][0].project
                try:
                    open_pulls = self.github.open_pull_commits(project.repo)
                except Exception as exc:
                    self.log(f"feeder: cannot read open PRs of {project.repo}: {safe_ship_error(exc)}")
                    scope.discard(repo)
                    del stalls[repo]
                    continue
                if _factory_pull(connection, repo, open_pulls):
                    del stalls[repo]
            since: dict[str, float] = {}
            for repo in sorted(scope):
                if repo not in stalls:
                    connection.execute(f"DELETE FROM {IDLE_TABLE} WHERE repo = ?", (repo,))
                    continue
                row = connection.execute(
                    f"SELECT since, seen FROM {IDLE_TABLE} WHERE repo = ?", (repo,)
                ).fetchone()
                if row is None or seen[repo] > row[1]:
                    connection.execute(
                        f"INSERT INTO {IDLE_TABLE} (repo, since, seen) VALUES (?, ?, ?)"
                        " ON CONFLICT(repo) DO UPDATE SET since = excluded.since, seen = excluded.seen",
                        (repo, now, seen[repo]),
                    )
                    connection.execute(
                        "DELETE FROM needs_attention WHERE repo = ? AND reason = ?",
                        (repo, ATTENTION_IDLE_BLOCKED),
                    )
                    since[repo] = now
                else:
                    since[repo] = row[0]
            flags = {
                (repo, candidate.ref.key, ATTENTION_IDLE_BLOCKED): f"waiting on {_open_blockers(wait, repo)}"
                for repo, waiting in stalls.items()
                for candidate, wait in waiting
            }
            attention.sync(connection, (ATTENTION_IDLE_BLOCKED,), scope, flags, now)
            for repo, waiting in sorted(stalls.items()):
                waiting.sort(key=lambda item: _key_order(item[0].issue.key))
                self._wake_idle(connection, waiting, since[repo])

    def _wake_idle(
        self, connection: sqlite3.Connection, waiting: Sequence[tuple[_Candidate, Wait]], stall: float
    ) -> None:
        """Queue the stall's Grok wake, keyed on when the stall began."""
        first = waiting[0][0]
        project = first.project
        repo = project.repo
        tickets = "; ".join(
            f"{candidate.ref.label(repo)} waits on {_open_blockers(wait, repo)}"
            for candidate, wait in waiting
        )
        detail = f"{repo} has no work in flight: {tickets}."
        before = connection.total_changes
        self.queue.enqueue_in_transaction(
            connection,
            JobRequest(
                repo=repo,
                ticket_id=first.issue.key,
                action="blocked",
                recipient="grok",
                source_comment_id=f"feeder-idle:{repo}:{stall!r}",
                timeout_seconds=resolve_job_timeout(self.config, repo) * 60,
                detail=json.dumps(
                    {
                        "project_bot": project.grok_bot,
                        "detail": detail,
                        "link": first.issue.url,
                        "ticket_url": first.issue.url,
                        "blocked": [candidate.issue.key for candidate, _ in waiting],
                    },
                    sort_keys=True,
                ),
            ),
            dedupe_key=f"feeder-idle:{repo.lower()}:{stall!r}",
        )
        if connection.total_changes > before:
            self.log(f"feeder: {detail} Woke {project.grok_bot}")

    # -- capacity --------------------------------------------------------------

    def _live_routing(self) -> tuple[RoutingConfig | None, ShareTable | None]:
        try:
            central = central_routing()
        except RoutingError:
            return None, None
        if central is None:
            return None, None
        with self.queue.connect() as connection:
            return routing_settings.live_routing(connection, central)

    def _candidate_build_harnesses(
        self,
        candidate: _Candidate,
        central: RoutingConfig | None,
        table: ShareTable | None,
    ) -> tuple[str, ...]:
        config = candidate.context.config
        mix_active = table is not None and table.version is not None
        if (config.routing is None and not mix_active) or central is None:
            return (candidate.harness,)
        build_role = build_role_for_ticket_type(candidate.template.ticket_type)
        pool, source = slot_pool(build_role, routing=central, factory=config)
        pool_harnesses = tuple(dict.fromkeys(c.harness for c in pool if c.harness in RECIPIENTS))
        if not pool_harnesses:
            return (candidate.harness,)
        if source == "routing.yml" and table is not None:
            eligible_pool = tuple(h for h in pool_harnesses if h not in table.build_off)
            if not eligible_pool:
                return ()
            shared_entries = [
                entry for entry in table.build if entry.harness in eligible_pool and entry.share > 0
            ]
            shared = tuple(dict.fromkeys(entry.harness for entry in shared_entries))
            shared_total = sum(entry.share for entry in shared_entries)
            if shared and shared_total >= 1.0 - 1e-9:
                return shared
            return tuple(dict.fromkeys((*shared, *eligible_pool)))
        return pool_harnesses

    def _candidate_review_harnesses(
        self,
        candidate: _Candidate,
        central: RoutingConfig | None,
        table: ShareTable | None = None,
    ) -> tuple[str, ...]:
        config = candidate.context.config
        mix_active = table is not None and table.version is not None
        if (config.routing is None and not mix_active) or central is None:
            return (config.reviewer_harness,)
        pool, source = slot_pool("review", routing=central, factory=config)
        pool_harnesses = tuple(dict.fromkeys(c.harness for c in pool if c.harness in RECIPIENTS))
        if source == "routing.yml" and table is not None and table.has_share_override:
            pool_harnesses = tuple(h for h in pool_harnesses if h not in table.review_off)
            return pool_harnesses
        return pool_harnesses or (config.reviewer_harness,)

    def _placement(
        self, connection: sqlite3.Connection, now: float
    ) -> tuple[MachinesConfig | None, Blocked]:
        machines = self.machines
        live = live_settings.peek(connection)
        if live is not None and machines is not None:
            machines = live.placement_config(machines)
        return machines, placement_blocked(connection, now, machines, self.head())

    def _queued_reserves_slot(
        self,
        connection: sqlite3.Connection,
        machines: MachinesConfig | None,
        loads: object | None,
        harness: str,
        now: float,
    ) -> bool:
        if harness in self.config.refused_harnesses:
            return False
        serving = None if machines is None else machines.serving(harness)
        if lane_limit.recipient_paused(connection, harness, now, serving) is not None:
            return False
        if (
            machines is not None
            and loads is not None
            and (loads.held or loads.closed or loads.signed_out)
        ):
            configured = [
                (device.name, account)
                for device in machines.devices
                if device.takes_new(harness)
                for account in machines.accounts_on(device.name, harness)
            ]
            if configured and not any(
                account in loads.taking_work(machines, device_name, harness)
                and not loads.holds(account, device_name)
                for device_name, account in configured
            ):
                return False
        return True

    def _room_and_sharing(
        self, harnesses: set[str], now: float
    ) -> tuple[dict[str, int], dict[str, set[str]]]:
        room: dict[str, int] = {}
        shared_devices: dict[str, set[str]] = {}
        with self.queue.connect() as connection:
            machines, blocked = self._placement(connection, now)
            used = slots_in_use(connection, machines)
            loads = account_loads(connection, machines, now) if machines is not None else None
            placeable_cache: dict[str, bool] = {}
            reserves_cache: dict[str, bool] = {}

            def is_placeable(name: str) -> bool:
                cached = placeable_cache.get(name)
                if cached is None:
                    cached = harness_placeable(
                        connection, machines, blocked, loads, used, name, now,
                        self.config.refused_harnesses,
                    )
                    placeable_cache[name] = cached
                return cached

            def reserves_slot(name: str) -> bool:
                cached = reserves_cache.get(name)
                if cached is None:
                    cached = self._queued_reserves_slot(connection, machines, loads, name, now)
                    reserves_cache[name] = cached
                return cached

            for harness in harnesses:
                if not is_placeable(harness):
                    room[harness] = 0
                    shared_devices[harness] = {harness}
                    continue
                free = free_slots(machines, harness, used, blocked) if machines else 0
                sharing = sorted({harness, *(
                    other
                    for device in (machines.devices if machines else ())
                    if device.takes_new(harness)
                    for other in device.harnesses
                )})
                shared_devices[harness] = set(sharing)
                reserving_sharing = [other for other in sharing if reserves_slot(other)]
                if reserving_sharing:
                    q_marks = ",".join("?" * len(reserving_sharing))
                    queued = connection.execute(
                        f"SELECT COUNT(*) FROM jobs WHERE state = 'queued' AND recipient IN ({q_marks})",
                        reserving_sharing,
                    ).fetchone()[0]
                else:
                    queued = 0
                marks = ",".join("?" * len(sharing))
                pending = connection.execute(
                    f"{_FED_WITHOUT_JOB} AND item.harness IN ({marks})",
                    (now - FED_PENDING_SECONDS, *sharing),
                ).fetchone()[0]
                room[harness] = free - int(queued) - int(pending)
        return room, shared_devices

    def _room(self, harnesses: set[str], now: float) -> dict[str, int]:
        room, _ = self._room_and_sharing(harnesses, now)
        return room

    def _share_room(
        self,
        candidates: Sequence[_Candidate],
        now: float,
        *,
        harnesses_for: Mapping[TicketRef, tuple[str, ...]] | None = None,
    ) -> dict[str, float]:
        """For each project with a capacity_share, how many more tickets it
        is fed before other projects' tickets: its share of the schedulable
        slots of its active build harnesses, minus its tickets in flight."""
        shares: dict[str, tuple[float, set[str]]] = {}
        for c in candidates:
            assert c.project.intake is not None
            if c.project.intake.capacity_share is not None:
                c_harnesses = (
                    harnesses_for.get(c.ref, (c.harness,))
                    if harnesses_for is not None
                    else (c.harness,)
                )
                entry = shares.get(c.ref.repo)
                if entry is None:
                    shares[c.ref.repo] = (c.project.intake.capacity_share, set(c_harnesses))
                else:
                    entry[1].update(c_harnesses)
        room: dict[str, float] = {}
        if not shares:
            return room
        with self.queue.connect() as connection:
            machines, blocked = self._placement(connection, now)
            for repo, (share, repo_harnesses) in shares.items():
                slots = sum(
                    device.slot_max or 0
                    for device in (machines.devices if machines else ())
                    if any(
                        device.takes_new(h) and not blocked.blocks(device.name, h)
                        for h in repo_harnesses
                    )
                )
                running = connection.execute(
                    "SELECT COUNT(DISTINCT ticket_id) FROM jobs WHERE lower(repo) = ?"
                    " AND state IN ('queued', 'running') AND recipient != 'grok'",
                    (repo,),
                ).fetchone()[0]
                pending = connection.execute(
                    f"{_FED_WITHOUT_JOB} AND item.repo = ?", (now - FED_PENDING_SECONDS, repo)
                ).fetchone()[0]
                room[repo] = share * slots - int(running) - int(pending)
        return room

    # -- bookkeeping -------------------------------------------------------------

    def _record_seen(
        self, candidates: Sequence[_Candidate], read_repos: Collection[str], now: float
    ) -> bool:
        def work(connection: sqlite3.Connection) -> None:
            for candidate in candidates:
                issue = candidate.issue
                parent = split_parent(issue.body)
                parent_key = None if parent is None else str(parent)
                connection.execute(
                    f"""
                    INSERT INTO {FEEDER_TABLE} (
                        repo, issue, tracker, title, harness, state, urgent, bug, tier, own_tier,
                        risk, issue_created_at, first_seen_at, seen_at, touches, conflicts,
                        depends_on, split_parent, split_origin, split_origin_at, ticket_type,
                        base_branch, target_source
                    ) VALUES (?, ?, ?, ?, ?, 'eligible', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(repo, issue) DO UPDATE SET
                        title = excluded.title,
                        touches = excluded.touches,
                        conflicts = excluded.conflicts,
                        depends_on = excluded.depends_on,
                        split_parent = excluded.split_parent,
                        split_origin = COALESCE(split_origin, excluded.split_parent),
                        split_origin_at = CASE WHEN split_origin IS NULL THEN excluded.split_origin_at
                                               ELSE split_origin_at END,
                        ticket_type = excluded.ticket_type,
                        urgent = excluded.urgent,
                        bug = excluded.bug,
                        tier = excluded.tier,
                        own_tier = excluded.own_tier,
                        risk = CASE WHEN {NEVER_BEGUN} THEN excluded.risk
                                    ELSE risk END,
                        base_branch = CASE WHEN {FEED_NOT_BEGUN} THEN excluded.base_branch
                                           ELSE base_branch END,
                        target_source = CASE WHEN {FEED_NOT_BEGUN} THEN excluded.target_source
                                             ELSE target_source END,
                        harness = CASE WHEN state IN ({_FINAL_SQL}) THEN harness
                                       ELSE excluded.harness END,
                        seen_at = excluded.seen_at
                    """,
                    (
                        issue.repo.lower(),
                        issue.key,
                        issue.tracker,
                        issue.title[:200],
                        candidate.harness,
                        int(issue.urgent),
                        int(issue.bug),
                        candidate.own_tier,
                        candidate.own_tier,
                        candidate.template.risk or "unset",
                        issue.created_at,
                        now,
                        now,
                        json.dumps(sorted(candidate.lines.touches)),
                        json.dumps(
                            [[ref.tracker, ref.repo, ref.key] for ref in sorted(candidate.lines.conflicts_with)]
                        ),
                        json.dumps(
                            [[ref.tracker, ref.repo, ref.key] for ref in sorted(candidate.lines.blocked_by)]
                        ),
                        parent_key,
                        parent_key,
                        None if parent is None else now,
                        candidate.template.ticket_type,
                        candidate.base,
                        candidate.target_source,
                    ),
                )
            connection.execute(
                f"INSERT INTO {POLL_TABLE} (id, at) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET at = excluded.at",
                (now,),
            )
            # A ticket that lost its signal before its feed began is forgotten;
            # a begun one is kept forever, so it is never opened twice.
            connection.executemany(
                f"DELETE FROM {FEEDER_TABLE} WHERE repo = ? AND seen_at < ? AND {NEVER_BEGUN}",
                [(repo, now) for repo in sorted(read_repos)],
            )

        return bookkeeping_write(
            self.queue.connect, work, site="_record_seen", ledger=self.ledger
        )

    def _record_priority(self, candidates: Sequence[_Candidate], now: float) -> None:
        """Each ticket's unblocks count and effective tier, and the claim
        order of every ticket with a ticket id, so a label or blocker change
        after the feed still moves its queued job."""

        def work(connection: sqlite3.Connection) -> None:
            for candidate in candidates:
                issue = candidate.issue
                where = (issue.repo.lower(), issue.key)
                connection.execute(
                    f"UPDATE {FEEDER_TABLE} SET unblocks = ?, tier = ? WHERE repo = ? AND issue = ?",
                    (candidate.unblocks, candidate.effective_tier, *where),
                )
                ticket = connection.execute(
                    f"SELECT ticket_id FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ?", where
                ).fetchone()[0]
                if ticket is not None:
                    set_ticket_priority(
                        connection, issue.repo, ticket, urgent=issue.urgent, bug=issue.bug,
                        tier=candidate.effective_tier, own_tier=candidate.own_tier,
                        unblocks=candidate.unblocks, at=now,
                    )

        bookkeeping_write(self.queue.connect, work, site="_record_priority", ledger=self.ledger)

    def _mark_done(self) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                f"""
                UPDATE {FEEDER_TABLE} SET state = 'done'
                WHERE state = 'fed' AND EXISTS (
                    SELECT 1 FROM jobs
                    WHERE lower(jobs.repo) = {FEEDER_TABLE}.repo
                      AND jobs.ticket_id = {FEEDER_TABLE}.ticket_id
                      AND jobs.recipient != 'grok'
                )
                """
            )

    def _row(self, candidate: _Candidate) -> sqlite3.Row:
        with self.queue.connect() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                f"SELECT * FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ?",
                (candidate.issue.repo.lower(), candidate.issue.key),
            ).fetchone()
        assert row is not None
        return row

    def _state(self, candidate: _Candidate) -> str:
        return str(self._row(candidate)["state"])

    def _set_state(
        self,
        candidate: _Candidate,
        state: str,
        *,
        error: str | None = None,
        reason: str | None = None,
    ) -> bool:
        return self._set_states(
            [_state_write(candidate, state, error=error, reason=reason)], site="_set_state"
        )

    def _recover_interrupted(self, candidates: Sequence[_Candidate], read_repos: set[str]) -> int:
        """_feed reads a recorded PR only for candidates; this reads it once the source left intake."""
        listed = {(c.issue.repo.lower(), c.issue.key) for c in candidates}
        with self.queue.connect() as connection:
            rows = interrupted_feeds(connection)
        errors = 0
        for repo, issue, tracker, number in rows:
            if repo not in read_repos or (repo, issue) in listed:
                continue
            try:
                pull = self.github.pull_state(repo, number)
            except Exception as exc:
                errors += 1
                self.log(f"feeder: cannot read PR #{number} of {repo} {issue}: {safe_ship_error(exc)}")
                continue
            if pull == "merged" and tracker == "github":
                self._close_merged_feed(repo, issue, number)
            elif pull != "open":
                self._set_states(
                    [_StateWrite("closed", f"PR #{number} is {pull}", None, repo, issue)],
                    site="_recover_interrupted",
                )
        return errors

    def _close_merged_feed(self, repo: str, issue: str, number: int) -> bool:
        write = _StateWrite("closed", f"PR #{number} is merged", None, repo, issue)

        def work(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"UPDATE {FEEDER_TABLE} SET state = ?, error = ?, waiting_reason = ? "
                f"WHERE repo = ? AND issue = ? AND state NOT IN ({_FINAL_SQL})",
                write,
            )
            if not _dispatcher_merged(connection, repo, str(number)):
                merged_sources.record(connection, repo, str(number), f"#{issue}", self.queue.now())

        return bookkeeping_write(self.queue.connect, work, site="_close_merged_feed", ledger=self.ledger)

    def _set_states(self, writes: Sequence[_StateWrite], *, site: str = "_set_states") -> bool:
        if not writes:
            return True
        return bookkeeping_write(
            self.queue.connect,
            lambda connection: connection.executemany(
                f"""
                UPDATE {FEEDER_TABLE} SET state = ?, error = ?, waiting_reason = ?
                WHERE repo = ? AND issue = ? AND state NOT IN ({_FINAL_SQL})
                """,
                writes,
            ),
            site=site,
            ledger=self.ledger,
        )

    def _start_feed(self, candidate: _Candidate, number: int | None) -> None:
        write = _state_write(candidate, "feeding")
        closing: list[bool] = []

        def work(connection: sqlite3.Connection) -> None:
            connection.execute(
                f"UPDATE {FEEDER_TABLE} SET state = ?, error = ?, waiting_reason = ? "
                f"WHERE repo = ? AND issue = ? AND state NOT IN ({_FINAL_SQL}) "
                f"AND NOT EXISTS ({_CLOSED_ON_GREEN})",
                (*write, write.repo, write.issue),
            )
            found = connection.execute(_CLOSED_ON_GREEN, (write.repo, write.issue)).fetchone()
            closing[:] = [found is not None]

        must_write(bookkeeping_write(self.queue.connect, work, site="_start_feed", ledger=self.ledger))
        if closing[0]:
            raise _Held(Wait(f"{_ticket_name(candidate.issue)} is closing or already closed"), number)

    def _mark_verified(self, candidate: _Candidate) -> None:
        """Record that this feed rests on verified proof, so a retry is gated again."""
        key = (candidate.issue.repo.lower(), candidate.issue.key)
        marked = bookkeeping_write(
            self.queue.connect,
            lambda connection: connection.execute(
                f"UPDATE {FEEDER_TABLE} SET verified_feed = 1 WHERE repo = ? AND issue = ?", key
            ),
            site="_mark_verified",
            ledger=self.ledger,
        )
        if not marked:
            raise _Held(Wait("verified feed not recorded, orch.db is locked"))

    def _record(self, candidate: _Candidate, **values: object) -> None:
        assignments = ", ".join(f"{name} = ?" for name in values)
        with self.queue.connect() as connection:
            connection.execute(
                f"UPDATE {FEEDER_TABLE} SET {assignments} WHERE repo = ? AND issue = ?",
                (*values.values(), candidate.issue.repo.lower(), candidate.issue.key),
            )

    # -- one ticket ----------------------------------------------------------------

    def _feed(
        self, candidate: _Candidate, now: float, holds: Holds, accepted_go: str | None,
        pins: Sequence[_PinDecision] = (),
    ) -> TicketRef | None:
        """Feed one ticket; None when its recorded PR is no longer open.

        Raises _Held, before any write, when the open PR it would reuse is
        one a ticket in flight conflicts with, when the branch it would
        reuse carries another open PR's commits (#205), when a green base
        has begun closing its main-fix issue, or when a verified feed would
        leave its configured base. A verified feed also raises it later, when
        its proof expires before the pin, the brief or the go is written, or
        when a pin an earlier try recorded would block the work's claim.
        """
        if pins:
            self._mark_verified(candidate)
        issue = candidate.issue
        config = candidate.context.config
        row = self._row(candidate)
        evidence = self._split_evidence(candidate, row)
        if evidence is not None:
            raise _SplitParent(evidence)
        self._check_linear_branch(issue)
        shared = candidate.project.shared_repo
        owned = self._owned(issue)
        branch = row["branch"] or (owned and owned.active and owned.branch) or self._branch_for(issue)
        if not _BRANCH.fullmatch(branch) or ".." in branch:
            raise ValueError(f"branch name {branch!r} is not safe")
        repo = candidate.project.repo
        base = row["base_branch"] or candidate.base
        if base is None:
            raise _Held(Wait(f"{_ticket_name(issue)} has no Linear project to pick its base branch"))
        base_sha = self.github.branch_sha(repo, base)
        if base_sha is None:
            raise _Held(Wait(f"base branch {base} does not exist on {repo}"))
        tips = {base: base_sha}
        number: int | None = None
        if row["pr_number"]:
            number = int(row["pr_number"])
            pull = self.github.pull_state(repo, number)
            if pull == "merged" and issue.tracker == "github":
                self._close_merged_feed(candidate.issue.repo.lower(), candidate.issue.key, number)
                return None
            if pull != "open":
                self._set_state(candidate, "closed", error=f"PR #{number} is {pull}")
                return None
            self._check_linear_pull(issue, number)
            branch_found = True
            if shared:
                self._refuse_marker(issue, self.github.pull_owner_facts(repo, number)[1])
        elif shared:
            number, branch_found = self._own_pull(issue, branch)
            if number is not None:
                wait = holds.collision(candidate.ref, candidate.lines, (github_ref(repo, number),))
                if wait is not None:
                    raise _Held(wait, number)
        else:
            number = self._reusable_pull(candidate, row, branch)
            if number is not None:
                self._check_linear_pull(issue, number)
                wait = holds.collision(candidate.ref, candidate.lines, (github_ref(repo, number),))
                if wait is not None:
                    raise _Held(wait, number)
            branch_found = number is not None or self.github.branch_sha(repo, branch) is not None
        feed_base = base
        if number is not None:
            tip = self.github.branch_sha(repo, branch) or branch
            feed_base = self._pull_base(repo, issue.key, base, number, tip)
        parent = self._stack_parent(row, repo, feed_base, tips)
        if row["verified_feed"]:
            self._check_verified_base(candidate, row, feed_base, parent, number)
        if feed_base != base:
            base = feed_base
            self._record(candidate, base_branch=base)
        if branch_found:
            wait = self._stack_hold(
                repo, issue.key, base, branch, number,
                where=f"branch {branch}", project_bot=candidate.project.grok_bot,
                ticket_url=issue.url,
                held=f"{_ticket_name(issue)} was not fed", until="it feeds",
            )
            if wait is not None:
                raise _Held(wait, number)
        self._start_feed(candidate, number)
        self._claim(issue, number, branch)
        risk = str(row["risk"])
        if risk not in ("low", "high"):
            raise ValueError(f"ticket risk {risk!r} is not low or high")
        template = candidate.template
        main_fix = is_main_fix(issue.labels)
        plan_mode: PlanMode = (
            "none" if main_fix else plan_mode_for(issue.body, template.plan_first, risk=risk)
        )
        state = "building" if plan_mode == "none" else "planning"
        self._record(
            candidate, branch=branch, base_branch=base,
            stack_parent_pr=parent and parent.pr,
            stack_parent_branch=parent and parent.branch,
            stack_parent_head_at_feed=parent and parent.sha,
        )
        if number is None:
            if not branch_found:
                self._start_branch(issue, branch, base_sha)
            number = self.github.open_draft_pull(
                repo,
                branch=branch,
                base=base,
                title=_pull_title(issue),
                body=self._pull_body(issue, parent),
            )
        elif parent is not None:
            body = self.github.pull_body(repo, number)
            line = _stack_line(parent)
            if line not in body:
                self.github.set_pull_body(repo, number, "\n\n".join(filter(None, (body.rstrip(), line))))
        ticket_id = issue.key if issue.tracker == "linear" else str(number)
        self._own(issue, pr_number=str(number), ticket_id=ticket_id, branch=branch)
        self._record(candidate, pr_number=str(number), ticket_id=ticket_id)
        holds.alias(candidate.ref, github_ref(repo, number))
        with self.queue.connect() as connection:
            set_ticket_priority(
                connection, repo, ticket_id, urgent=issue.urgent, bug=issue.bug,
                tier=candidate.effective_tier, own_tier=candidate.own_tier,
                unblocks=candidate.unblocks, at=now,
            )
            _check_proof_fresh(pins, self.queue.now(), repo, number)
            self._stamp(connection, pins, repo, ticket_id, candidate.ref)
        linear = issue.tracker == "linear"
        if linear:
            if self.linear is None or issue.linear_id is None:
                raise ValueError("Linear issue has no id to comment on")
            existing = list(self.linear.linear_comments(issue.linear_id))
            linear_id = issue.linear_id
            post: Callable[[str], str] = lambda body: self.linear.post_linear_comment(  # type: ignore[union-attr]
                linear_id, body
            )
        else:
            existing = list(self.github.comments(repo, number))
            post = lambda body: self.github.post_comment(repo, number, body)
        if owned is not None and owned.source == "takeover":
            existing = self._since_takeover(repo, ticket_id, existing)
        authors = self._orchestrator_authors(issue.tracker)
        existing_brief = _existing_comment(
            existing, "brief", authors, preferred_id=row["brief_comment_id"]
        )
        existing_go = _existing_comment(
            existing, "go", authors, preferred_id=row["go_comment_id"]
        )
        go_id = row["go_comment_id"] or accepted_go or (existing_go.id if existing_go else None)
        self._go_published = go_id is not None
        brief_id = row["brief_comment_id"] or (
            None if existing_brief is None else existing_brief.id
        )
        if brief_id is None:
            if existing_go is not None:
                state, risk, main_fix = _existing_decision(
                    None, existing_go, state=state, risk=risk, main_fix=main_fix
                )
                plan_mode = (
                    "none"
                    if state == "building"
                    else ("full" if plan_mode == "none" else plan_mode)
                )
            qa = None
            verify = config.qa.verify if config.qa else None
            if template.journeys and verify:
                sha = tips.get(base) or self.github.branch_sha(repo, base)
                if sha is None:
                    raise ValueError(f"base branch {base} has no tip for the brief's QA journeys")
                criteria = ((criterion.id, criterion.text) for criterion in numbered(issue.body))
                qa = qa_plan(verify, sha, template.journeys, criteria)
            brief = _brief(
                issue, candidate.context, number=number, branch=branch, base=base,
                risk=risk, state=state, visible=linear, template=template, qa=qa, parent=parent,
                plan_mode=plan_mode, touches=candidate.lines.touches,
            )
            if accepted_go is None:
                self._check_pins(pins, repo, ticket_id, number)
            brief_id = post(brief)
        else:
            state, risk, main_fix = _existing_decision(
                existing_brief, existing_go, state=state, risk=risk, main_fix=main_fix
            )
        self._record(candidate, brief_comment_id=brief_id)
        if not linear and config.tickets == "github":
            self.github.add_labels(
                repo, number,
                [FACTORY_LABEL, f"orch:state/{state}", *([MAIN_FIX_LABEL] if main_fix else [])],
            )
        if go_id is None:
            self._check_pins(pins, repo, ticket_id, number)
            self._go_published = True
            go_id = post(_go(issue, state=state, risk=risk, number=number, visible=linear))
        self._record(candidate, go_comment_id=go_id, state="fed", fed_at=now, error=None)
        return TicketRef(repo, ticket_id, issue.tracker)

    def _check_verified_base(
        self, candidate: _Candidate, row: sqlite3.Row, base: str, parent: StackParent | None, number: int | None
    ) -> None:
        """Hold a verified feed whose base is not the configured one, or is stacked.

        A begun row keeps the parent it started with, so a retry looks for a
        PR opened on its target branch since."""
        if base != candidate.base:
            raise _Held(Wait(f"verified feed needs its configured base {candidate.base}, not {base}"), number)
        stacked = parent and parent.pr
        if stacked is None and row["branch"] is not None and candidate.target_source == "ticket":
            stacked = self.github.find_pull(candidate.project.repo, base)
        if stacked is not None:
            raise _Held(Wait(f"verified feed cannot stack on PR #{stacked}"), number)

    def _check_pins(self, pins: Sequence[_PinDecision], repo: str, ticket_id: str, number: int) -> None:
        """Hold a feed whose proof ran out, or whose recorded pins would block its claim."""
        now = self.queue.now()
        _check_proof_fresh(pins, now, repo, number)
        with self.queue.connect() as connection:
            blocked = (repo.lower(), ticket_id) in pinned_blocked(connection, now)
        if blocked:
            raise _Held(Wait("a recorded verified pin expired or went stale"), number)

    def _stamp(
        self, connection: sqlite3.Connection, pins: Sequence[_PinDecision], repo: str, ticket_id: str, consumer: Ref
    ) -> None:
        decided: list[VerifiedPin] = []
        for pin in pins:
            policy, result = pin.policy, pin.result
            assert policy.expected_pr_repo and result.pr_number is not None
            assert result.source_sha and result.base_sha and result.artifact_digest
            blocker = pin.blocker.label(repo)
            decided.append(VerifiedPin(
                repo=repo.lower(), ticket_id=ticket_id, blocker=blocker, consumer=consumer.label(repo),
                pr_repo=policy.expected_pr_repo.lower(), pr_number=result.pr_number,
                source_sha=result.source_sha, base_sha=result.base_sha,
                artifact_digest=result.artifact_digest,
                decided_at=pin.at, checked_at=pin.at, fresh_until=pin.fresh_until,
            ))
            if self.verified_pins.paired((consumer, pin.blocker)):
                pair_pin(connection, repo, ticket_id, blocker)
        for decision in decided:
            end_replaced_pin(connection, decision, at=decision.decided_at)
        for decision in decided:
            stamp_pin(connection, decision, at=decision.decided_at)

    def _stack_parent(
        self, row: sqlite3.Row, repo: str, base: str, tips: dict[str, str]
    ) -> StackParent | None:
        if row["branch"] is not None:
            if row["stack_parent_pr"] is None:
                return None
            return StackParent(
                int(row["stack_parent_pr"]), row["stack_parent_branch"], row["stack_parent_head_at_feed"]
            )
        if row["target_source"] != "ticket":
            return None
        number = self.github.find_pull(repo, base)
        if number is None:
            return None
        head = tips.get(base) or self.github.branch_sha(repo, base)
        if head is None:
            return None
        return StackParent(number, base, head)

    def _tracked_open_pull(self, repo: str, ticket_id: str | None) -> int | None:
        if ticket_id is None:
            return None
        with self.queue.connect() as connection:
            _, recorded = read_sources(connection).get((repo.casefold(), ticket_id), ("", None))
        if recorded is None or not recorded.isdigit():
            return None
        number = int(recorded)
        return number if self.github.pull_state(repo, number) == "open" else None

    def main_fix_pr(self, repo: str, ticket_id: str) -> bool:
        with self.queue.connect() as connection:
            row = connection.execute(
                f"SELECT 1 FROM {FEEDER_TABLE} AS item JOIN {MAIN_FIX_TABLE} AS fix "
                "ON fix.repo = item.repo AND CAST(fix.issue AS TEXT) = item.issue "
                "WHERE item.repo = ? AND item.ticket_id = ?",
                (repo.lower(), ticket_id),
            ).fetchone()
        return row is not None

    def main_fix_branch(self, repo: str, ticket_id: str) -> str | None:
        with self.queue.connect() as connection:
            row = connection.execute(
                f"SELECT item.branch FROM {FEEDER_TABLE} AS item JOIN {MAIN_FIX_TABLE} AS fix "
                "ON fix.repo = item.repo AND CAST(fix.issue AS TEXT) = item.issue "
                "WHERE item.repo = ? AND item.ticket_id = ?",
                (repo.lower(), ticket_id),
            ).fetchone()
        if row is None or not row[0]:
            return None
        return str(row[0])

    def review_base_unless_stacked(
        self,
        ticket: TrackedTicket,
        head: str,
        recover: Callable[[tuple[Blocker, ...]], bool | None] | None = None,
    ) -> str | None:
        number = int(ticket.pr_number) if ticket.pr_number else None
        base = ticket.factory.base_branch
        if number is not None:
            key = (ticket.repo.lower(), ticket.ticket_id)
            with self.queue.connect() as connection:
                row = connection.execute(
                    f"SELECT base_branch FROM {FEEDER_TABLE} WHERE repo = ? AND ticket_id = ?", key
                ).fetchone()
            recorded = row[0] if row is not None and row[0] else base
            base = self._pull_base(ticket.repo, ticket.ticket_id, recorded, number, head)
            if base != recorded:
                with self.queue.connect() as connection:
                    connection.execute(
                        f"UPDATE {FEEDER_TABLE} SET base_branch = ? WHERE repo = ? AND ticket_id = ?",
                        (base, *key),
                    )
        wait = self._stack_hold(
            ticket.repo, ticket.ticket_id, base, head, number,
            where=f"head {head[:7]}",
            project_bot=ticket.grok_bot, ticket_url=ticket.ticket_url,
            held=f"{ticket.source_issue or '#' + ticket.ticket_id} was not sent to review",
            until="review starts",
            recover=recover, source_issue=ticket.source_issue,
        )
        return None if wait is not None else base

    def stacked_parent_facts(self, ticket: TrackedTicket) -> ParentFacts | None:
        with self.queue.connect() as connection:
            row = connection.execute(
                "SELECT stack_parent_pr, stack_parent_head_at_feed, base_branch, "
                f"stack_parent_branch FROM {FEEDER_TABLE} WHERE repo = ? AND ticket_id = ?",
                (ticket.repo.lower(), ticket.ticket_id),
            ).fetchone()
        if row is None or row[0] is None or row[2] != row[3]:
            return None
        facts = self.github.pull_landing(ticket.repo, int(row[0]))
        if not isinstance(facts, ParentMerged):
            return facts
        return replace(facts, heads=tuple(dict.fromkeys((row[1], *facts.heads))))

    def move_stack_base(
        self,
        connection: sqlite3.Connection,
        ticket: TrackedTicket,
        base: str,
        proof: RetargetProof,
    ) -> bool:
        key = (ticket.repo.lower(), ticket.ticket_id)
        row = connection.execute(
            f"SELECT base_branch, stack_parent_pr FROM {FEEDER_TABLE} "
            "WHERE repo = ? AND ticket_id = ? AND base_branch = stack_parent_branch",
            key,
        ).fetchone()
        if row is None or row[1] is None:
            return False
        recorded = row[0]
        connection.execute(
            f"UPDATE {FEEDER_TABLE} SET base_branch = ?, retarget_at = ? "
            "WHERE repo = ? AND ticket_id = ? AND base_branch = ?",
            (base, self.queue.now(), *key, recorded),
        )
        self.set_pending_retarget(connection, ticket, proof)
        self.queue.retarget_details(connection, *key, recorded, base)
        self.log(
            f"feeder: {ticket.repo}#{ticket.ticket_id} moved from {recorded} to {base}"
            f" after #{row[1]} merged into it; recorded {base} as its base"
        )
        return True

    def pending_retarget(
        self, connection: sqlite3.Connection, ticket: TrackedTicket
    ) -> RetargetProof | None:
        row = connection.execute(
            f"SELECT pending_retarget FROM {FEEDER_TABLE} WHERE repo = ? AND ticket_id = ?",
            (ticket.repo.lower(), ticket.ticket_id),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        proof = json.loads(row[0])
        return RetargetProof(
            proof["onto_from"],
            proof["head"],
            tuple(proof["parent_heads"]),
            proof.get("parent_head"),
        )

    def set_pending_retarget(
        self, connection: sqlite3.Connection, ticket: TrackedTicket, proof: RetargetProof | None
    ) -> None:
        connection.execute(
            f"UPDATE {FEEDER_TABLE} SET pending_retarget = ? WHERE repo = ? AND ticket_id = ?",
            (
                None if proof is None else json.dumps(asdict(proof)),
                ticket.repo.lower(),
                ticket.ticket_id,
            ),
        )

    def _pull_base(self, repo: str, ticket_id: str, recorded: str, number: int, head: str) -> str:
        base = self.github.pull_base(repo, number)
        note = (repo.lower(), number, head, recorded, base)
        if base != recorded and note not in self._base_notes:
            self._base_notes.add(note)
            self.log(
                f"feeder: {repo}#{ticket_id} recorded base {recorded} differs from PR base {base};"
                " using the PR base"
            )
        return base

    def _classify_blockers(self, repo: str, pulls: Sequence[int]) -> tuple[Blocker, ...]:
        sources: dict[str, list[tuple[str, str]]] = {str(pr): [] for pr in pulls}
        with self.queue.connect() as connection:
            for pr, tracker, issue in connection.execute(
                f"SELECT pr_number, tracker, issue FROM {FEEDER_TABLE} "
                f"WHERE repo = ? AND pr_number IN ({','.join('?' * len(pulls))})",
                (repo.lower(), *sources),
            ):
                sources[pr].append((tracker, issue))
        read_issue = partial(self.github.issue_record, repo)
        on_error = partial(self._log_stack_read, repo)
        return tuple(classify_blocker(pr, sources[str(pr)], read_issue, on_error) for pr in pulls)

    def _log_stack_read(self, repo: str, number: int, exc: Exception) -> None:
        self.log(f"feeder: cannot read stack source {repo}#{number}: {safe_ship_error(exc)}")

    def _replacement_lineage(self, repo: str, ticket_id: str, source_issue: str | None) -> frozenset[int]:
        trusted = self._trusted_authors(self._project_of(github_ref(repo, 1)))

        def read_body(number: int) -> str | None:
            record = self.github.issue_record(repo, number)
            return record.body if (record.author or "").lower() in trusted else None

        with self.queue.connect() as connection:

            def sources(where: str, *keys: str) -> list[tuple[str, str]]:
                return connection.execute(
                    f"SELECT tracker, issue FROM {FEEDER_TABLE} WHERE repo = ? AND {where}",
                    (repo.lower(), *keys),
                ).fetchall()

            def pr_sources(number: int) -> tuple[int, ...]:
                return tuple(
                    int(key) for tracker, key in sources("pr_number = ?", str(number))
                    if tracker == "github" and key.isdecimal()
                )

            def split_parent_of(number: int) -> int | None:
                return next((a.parent_issue for a in read_split_ancestors(connection, repo, number)[:1]), None)

            own = sources("(ticket_id = ? OR pr_number = ?)", ticket_id, ticket_id)
            if not own and source_issue is not None and source_issue.startswith("#"):
                own = [("github", source_issue[1:])]
            if any(tracker != "github" or not key.isdecimal() for tracker, key in own):
                return frozenset()
            on_error = partial(self._log_stack_read, repo)
            return frozenset().union(*(
                predecessors(int(key), read_body, split_parent_of, pr_sources, on_error) for _, key in own
            ))

    def _recovery_queued(
        self,
        repo: str,
        ticket_id: str,
        tip: str,
        source_issue: str | None,
        blockers: tuple[Blocker, ...],
        recover: Callable[[tuple[Blocker, ...]], bool | None],
    ) -> bool | None:
        key = (repo.lower(), ticket_id, ",".join(str(blocker.pr) for blocker in blockers))
        where = "repo = ? AND ticket_id = ? AND blockers = ?"
        with self.queue.connect() as connection:
            tried = connection.execute(
                f"SELECT head, queued FROM {STACK_RECOVERY_TABLE} WHERE {where}", key
            ).fetchone()
        if tried is not None:
            return bool(tried[1]) and tried[0] == tip
        if not is_recoverable(blockers, self._replacement_lineage(repo, ticket_id, source_issue)):
            return False
        # Recorded before the call, so a crash in or after it never repeats the recovery.
        with self.queue.connect() as connection:
            claimed = connection.execute(
                f"INSERT OR IGNORE INTO {STACK_RECOVERY_TABLE} (repo, ticket_id, blockers, head) VALUES (?, ?, ?, ?)",
                (*key, tip),
            ).rowcount
        if not claimed:
            return False
        queued = recover(blockers)
        with self.queue.connect() as connection:
            if queued is None:
                connection.execute(f"DELETE FROM {STACK_RECOVERY_TABLE} WHERE {where} AND queued = 0", key)
            elif queued:
                connection.execute(f"UPDATE {STACK_RECOVERY_TABLE} SET queued = 1 WHERE {where}", key)
        return queued

    def _stack_hold(
        self,
        repo: str,
        ticket_id: str,
        base: str,
        tip: str,
        own: int | None,
        *,
        where: str,
        project_bot: str,
        ticket_url: str | None,
        held: str,
        until: str,
        recover: Callable[[tuple[Blocker, ...]], bool | None] | None = None,
        source_issue: str | None = None,
    ) -> Wait | None:
        pulls = stacked_pulls(self.github, repo, base, tip, own)
        if not pulls:
            return None
        wait = stack_wait(repo, where, pulls)
        blockers = self._classify_blockers(repo, pulls)
        abandoned = [b for b in blockers if b.abandoned]
        detail: dict[str, object] = {
            "project_bot": project_bot,
            "link": ticket_url,
            "ticket_url": ticket_url,
            "pulls": list(pulls),
        }
        if abandoned:
            prefix = ABANDONED_STACK_WAKE
            stack = ",".join(str(b.pr) for b in abandoned)
            outcome: Literal["decision", "queued"] = "decision"
            if recover is not None and len(abandoned) == len(blockers):
                queued = self._recovery_queued(repo, ticket_id, tip, source_issue, blockers, recover)
                if queued is None:
                    self.log(f"feeder: {repo}#{ticket_id} held: {wait.reason}; recovery waits")
                    return wait
                if queued:
                    outcome = "queued"
            identity = f"{ticket_id}:{stack}:{outcome}"
            detail.update(
                detail=abandoned_stack_detail(held, wait, blockers, outcome),
                abandoned=[{"pr": b.pr, "issues": list(b.source_issues)} for b in abandoned],
                active=[b.pr for b in blockers if not b.abandoned],
                outcome=outcome,
            )
        else:
            prefix = "feeder-stack:"
            identity = f"{ticket_id}:{','.join(map(str, pulls))}"
            detail["detail"] = f"{held}: {wait.reason}; {until} once that merges."
        self.queue.enqueue(
            JobRequest(
                repo=repo,
                ticket_id=ticket_id,
                action="blocked",
                recipient="grok",
                source_comment_id=f"{prefix}{identity}",
                timeout_seconds=resolve_job_timeout(self.config, repo) * 60,
                detail=json.dumps(detail, sort_keys=True),
            ),
            dedupe_key=f"{prefix}{repo.lower()}:{identity}",
        )
        self.log(f"feeder: {repo}#{ticket_id} held: {wait.reason}")
        return wait

    def _split_evidence(self, candidate: _Candidate, row: sqlite3.Row) -> str | None:
        issue = candidate.issue
        if issue.tracker != "github":
            return None
        pulls = {int(row["pr_number"])} if row["pr_number"] else set()
        branch = row["branch"] or self._branch_for(issue)
        return self._split_record(candidate.project, int(issue.key), issue.body, branch, pulls)

    def _split_record(
        self, project: Project, number: int, body: str, branch: str, pulls: set[int]
    ) -> str | None:
        """The split evidence on a GitHub issue, its known PRs, and every PR of its branch."""
        repo = project.repo
        children = self._trusted_parts(project, number, self.github.split_children(repo, number))
        comments = list(self.github.comments(repo, number))
        for pull in sorted(pulls | set(self.github.branch_pulls(repo, branch))):
            comments += self.github.comments(repo, pull)
        trusted = intake_trusted(self.config, project) | self._orchestrator_authors("github")
        return split_evidence(body, comments, trusted, children)

    def _orchestrator_authors(self, tracker: str) -> frozenset[str]:
        """Who may have posted the orchestrator's own brief or go (#87 F1.3).

        The logins (GitHub) or Linear user ids that orch.yml trusts as
        grok-bot: the same rule the dispatcher applies to a go (T1), so a
        reused go is one the dispatcher will act on.
        """
        table = (
            self.config.trusted_linear_users
            if tracker == "linear"
            else self.config.trusted_logins
        )
        return frozenset(
            _bare_author(key) for key, bots in table.items() if ORCHESTRATOR in bots
        )

    def _head_branch_for(self, issue: IntakeIssue) -> str | None:
        try:
            return self._branch_for(issue)
        except _Held:
            return None

    def _branch_for(self, issue: IntakeIssue) -> str:
        if issue.tracker == "linear":
            reason = validate_linear_branch(issue.branch, issue_key=issue.key)
            if reason is not None:
                raise _Held(Wait(reason, LINEAR_BRANCH_INVALID))
            assert issue.branch is not None
            return issue.branch
        return self._issue_branch(issue.repo, issue.key)

    def _issue_branch(self, repo: str, number: str) -> str:
        """On a shared repo the name says whose Factory made it."""
        if repo.lower() in self._shared:
            return f"factory/{self.config.factory_owner}/issue-{number}"
        return f"factory/issue-{number}"
