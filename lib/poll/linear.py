"""Linear queries, budgets and pure helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from lib.dispatch.types import has_subsecond_precision
from lib.dispatcher import Comment, TicketRef
from lib.feeder_gates import Ref
from lib.followups import LinearOpenInventoryConflict, LinearOpenInventoryState, OpenTicketRef
from lib.linear_webhook import DirtyRow
from lib.orch_yml import DEFAULT_LINEAR_HANDOFF_STATES, DEFAULT_LINEAR_REOPEN_STATE, Project
from lib.poll.errors import PollSourceError, _array, _object, _optional_string


LINEAR_ENDPOINT = "https://api.linear.app/graphql"
TIMEOUT_SECONDS = 60.0
LINEAR_SEARCH_QUERY = """
query FactoryPoll(
  $term: String!,
  $first: Int!,
  $after: String,
  $projectIds: [ID!]!,
  $includeComments: Boolean!
) {
  searchIssues(
    term: $term,
    first: $first,
    after: $after,
    filter: {
      project: { id: { in: $projectIds } }
      state: { type: { nin: ["completed", "canceled"] } }
    },
    includeComments: $includeComments
  ) {
    nodes {
      id
      identifier
      project { id }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""".strip()
# The search for a config with a shared repo: the filter also names whose
# tickets count, and each hit says who it is assigned to.
LINEAR_ASSIGNED_SEARCH_QUERY = """
query FactoryPollAssigned(
  $term: String!,
  $first: Int!,
  $after: String,
  $filter: IssueFilter!,
  $includeComments: Boolean!
) {
  searchIssues(
    term: $term,
    first: $first,
    after: $after,
    filter: $filter,
    includeComments: $includeComments
  ) {
    nodes {
      id
      identifier
      project { id }
      assignee { id }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""".strip()
LINEAR_ISSUE_QUERY = """
query FactoryIssue($id: String!) {
  issue(id: $id) {
    id
    identifier
    url
    description
    gitBranchName: branchName
    project { id }
    assignee { id }
    state { id type position }
    team {
      states { nodes { id name type position } }
    }
    comments(first: 250) {
      nodes { id body createdAt editedAt url user { id } }
      pageInfo { hasNextPage endCursor }
    }
    labels(first: 50) { nodes { name } pageInfo { hasNextPage } }
  }
}
""".strip()
LINEAR_COMMENTS_QUERY = """
query FactoryComments($id: String!, $after: String!) {
  issue(id: $id) {
    comments(first: 250, after: $after) {
      nodes { id body createdAt editedAt url user { id } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
""".strip()
LINEAR_STATES_QUERY = """
query FactoryStates($team: String!, $numbers: [Float!]!, $first: Int!) {
  issues(
    first: $first,
    filter: { team: { key: { eq: $team } }, number: { in: $numbers } }
  ) {
    nodes { identifier branchName state { name type } canceledAt completedAt }
  }
}
""".strip()
LINEAR_OPEN_ISSUES_QUERY = """
query FactoryOpenIssues(
  $first: Int!,
  $after: String,
  $projects: [ID!]!
) {
  issues(
    first: $first,
    after: $after,
    orderBy: createdAt,
    filter: {
      project: { id: { in: $projects } }
      state: { type: { nin: ["completed", "canceled"] } }
    }
  ) {
    nodes {
      identifier
      description
      project { id }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""".strip()
LINEAR_OPEN_ISSUES_UPDATED_QUERY = """
query FactoryOpenIssuesUpdatedSince(
  $first: Int!,
  $after: String,
  $projects: [ID!]!,
  $updatedSince: DateTimeOrDuration!
) {
  issues(
    first: $first,
    after: $after,
    orderBy: createdAt,
    filter: {
      project: { id: { in: $projects } }
      state: { type: { nin: ["completed", "canceled"] } }
      updatedAt: { gte: $updatedSince }
    }
  ) {
    nodes {
      identifier
      description
      project { id }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""".strip()
LINEAR_ASSIGNEE_QUERY = "query($issue: String!) { issue(id: $issue) { assignee { id } } }"
LINEAR_CLOSED_AT = {"canceled": "canceledAt", "completed": "completedAt"}
LINEAR_READY_MUTATION = """
mutation FactoryReadyForReview($issue: String!, $state: String!) {
  issueUpdate(id: $issue, input: {stateId: $state}) { success }
}
""".strip()


LINEAR_CUTOFF_MARGIN_SECONDS = 1.0
LINEAR_REQUESTS_PER_HOUR = 2_500
LINEAR_COMPLEXITY_PER_HOUR = 3_000_000
LINEAR_SHARE = 0.5
LINEAR_DISCOVERY_SHARE = 0.25
LINEAR_SEARCH_COMPLEXITY = 116
LINEAR_ASSIGNED_SEARCH_COMPLEXITY = 171
LINEAR_ISSUE_COMPLEXITY = 781
LINEAR_ASSIGNEE_COMPLEXITY = 5
LINEAR_COMMENTS_COMPLEXITY = 505
LINEAR_STATES_COMPLEXITY = 250
LINEAR_OPEN_ISSUES_COMPLEXITY = 250
LINEAR_STATES_PAGE = 100
LINEAR_COMMENTS_MAX_PAGES = 20
LINEAR_OPEN_ISSUES_MAX_EMPTY_PAGES = 5
LINEAR_OPEN_INVENTORY_TTL_SECONDS = 24 * 60 * 60
LINEAR_OPEN_INVENTORY_SKEW_SECONDS = 300.0
LINEAR_OPEN_ISSUES_MAX_DELTA_ROUNDS = 5


LINEAR_PROCESS_HEADROOM = 2


LINEAR_SEARCH_MAX_PAGES = 2
LINEAR_TRACKED_RESERVE = 7
LINEAR_SEARCH_DEFERRAL = "Linear poll budget deferred discovery (search)"
LINEAR_DIRTY_DEFERRAL = "Linear poll budget deferred discovery (dirty)"


LinearLane = Literal["discovery", "tracked", "other"]


class DirtyQueue(Protocol):
    """The linear_dirty rows the webhook listener writes (lib/linear_webhook)."""

    def pending(self) -> tuple[DirtyRow, ...]: ...

    def ack(self, rows: Sequence[DirtyRow]) -> None: ...

    def record_polling(self, now: float) -> None: ...

    def seen_at(self, issue_id: str) -> float | None: ...

    def listener_started_at(self) -> float | None: ...

    def record_missed(
        self, issue_id: str, identifier: str | None, event_at: float, found_at: float
    ) -> None: ...


class _MemoryLinearOpenInventoryStore:
    def __init__(self) -> None:
        self._state: LinearOpenInventoryState | None = None
        self._tickets: dict[Ref, tuple[OpenTicketRef, int]] = {}
        self._cursors: dict[Literal["scan", "delta"], set[str]] = {
            "scan": set(),
            "delta": set(),
        }

    def load(self) -> LinearOpenInventoryState | None:
        return self._state

    def clear(self) -> None:
        self._state = None
        self._tickets.clear()
        self._cursors["scan"].clear()
        self._cursors["delta"].clear()

    def has_cursor(self, phase: Literal["scan", "delta"], cursor: str) -> bool:
        return cursor in self._cursors[phase]

    def save_state(self, state: LinearOpenInventoryState) -> None:
        self._state = state

    def save_scan_page(
        self,
        state: LinearOpenInventoryState,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        cursor: str | None = None,
    ) -> None:
        for ref in page_tickets:
            if ref in self._tickets:
                raise LinearOpenInventoryConflict(
                    f"Linear open issue {ref.key} is listed twice"
                )
        if cursor is not None and cursor in self._cursors["scan"]:
            raise LinearOpenInventoryConflict(
                "Linear open issues pagination has no valid endCursor"
            )
        for ref, ticket in page_tickets.items():
            self._tickets[ref] = (ticket, 0)
        if cursor is not None:
            self._cursors["scan"].add(cursor)
        self._state = state

    def save_delta_page(
        self,
        state: LinearOpenInventoryState,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        round_number: int,
        cursor: str | None = None,
        reset_cursors: bool = False,
    ) -> None:
        for ref in page_tickets:
            existing = self._tickets.get(ref)
            if existing is not None and existing[1] == round_number:
                raise LinearOpenInventoryConflict(
                    f"Linear open issue {ref.key} is listed twice"
                )
        if not reset_cursors and cursor is not None and cursor in self._cursors["delta"]:
            raise LinearOpenInventoryConflict(
                "Linear open issues pagination has no valid endCursor"
            )
        for ref, ticket in page_tickets.items():
            self._tickets[ref] = (ticket, round_number)
        if reset_cursors:
            self._cursors["delta"].clear()
        elif cursor is not None:
            self._cursors["delta"].add(cursor)
        self._state = state

    def finish_scan(
        self,
        page_tickets: Mapping[Ref, OpenTicketRef],
    ) -> tuple[OpenTicketRef, ...]:
        for ref in page_tickets:
            if ref in self._tickets:
                raise LinearOpenInventoryConflict(
                    f"Linear open issue {ref.key} is listed twice"
                )
        result = tuple(
            [*(entry[0] for entry in self._tickets.values()), *page_tickets.values()]
        )
        self.clear()
        return result

    def finish_delta(
        self,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        round_number: int,
    ) -> tuple[OpenTicketRef, ...]:
        for ref in page_tickets:
            existing = self._tickets.get(ref)
            if existing is not None and existing[1] == round_number:
                raise LinearOpenInventoryConflict(
                    f"Linear open issue {ref.key} is listed twice"
                )
        for ref, ticket in page_tickets.items():
            self._tickets[ref] = (ticket, round_number)
        result = tuple(entry[0] for entry in self._tickets.values())
        self.clear()
        return result


def _iso_utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_linear_open_nodes(
    connection: Mapping[str, Any],
    projects: Mapping[str, Project],
) -> dict[Ref, OpenTicketRef]:
    page_tickets: dict[Ref, OpenTicketRef] = {}
    for item in _array(connection.get("nodes"), "Linear open issue nodes"):
        raw = _object(item, "Linear open issue")
        identifier = raw.get("identifier")
        if not isinstance(identifier, str) or not identifier.strip():
            raise PollSourceError("Linear open issue has no identifier")
        project_obj = _object(raw.get("project"), "Linear open issue project")
        project_id = project_obj.get("id")
        if not isinstance(project_id, str) or project_id not in projects:
            raise PollSourceError("Linear open issue project is not configured")
        description = raw.get("description")
        if description is not None and not isinstance(description, str):
            raise PollSourceError("Linear open issue description is not readable")
        key = identifier.strip()
        ref = Ref("linear", projects[project_id].repo.lower(), key)
        if ref in page_tickets:
            raise PollSourceError(f"Linear open issue {key} is listed twice")
        page_tickets[ref] = OpenTicketRef(
            ref, "" if description is None else description
        )
    return page_tickets


def _ticket_hint(value: object) -> str:
    if not isinstance(value, dict):
        return "-"
    for key in ("identifier", "number", "id"):
        candidate = value.get(key)
        if isinstance(candidate, (str, int)) and not isinstance(candidate, bool):
            return str(candidate)
    return "-"


def _linear_terms(query: str) -> tuple[str, ...]:
    terms = tuple(
        term.strip()
        for term in query.split(" OR ")
        if term.strip()
    )
    return terms if terms else (query,)


def _linear_candidate_key(issue: Mapping[str, Any]) -> tuple[str, str]:
    return (_ticket_hint(issue), str(issue.get("id", "")))


def _hit_project(
    issue: Mapping[str, Any],
    projects: Mapping[str, Project],
    exclude: frozenset[str],
) -> Project | None:
    if _ticket_hint(issue) in exclude:
        return None
    project = issue.get("project")
    project_id = project.get("id") if isinstance(project, dict) else None
    return projects.get(project_id) if isinstance(project_id, str) else None


def assigned_search(projects: Mapping[str, Project]) -> tuple[str, dict[str, object]] | None:
    """The search over these Linear projects, with the variables that scope it.

    One request covers them all: a shared repo's projects are grouped by whose
    tickets this Factory takes, one `or` branch per group. None when that is
    nobody's in every project."""
    if not any(project.shared_repo for project in projects.values()):
        return LINEAR_SEARCH_QUERY, {"projectIds": tuple(projects)}
    groups: dict[frozenset[str] | None, list[str]] = {}
    for project_id, project in projects.items():
        takers = project.linear_takers(project_id) if project.shared_repo else None
        if takers != frozenset():
            groups.setdefault(takers, []).append(project_id)
    if not groups:
        return None
    branches: list[dict[str, object]] = []
    for takers, project_ids in groups.items():
        branch: dict[str, object] = {"project": {"id": {"in": sorted(project_ids)}}}
        if takers is not None:
            branch["assignee"] = {"id": {"in": sorted(takers)}}
        branches.append(branch)
    return LINEAR_ASSIGNED_SEARCH_QUERY, {
        "filter": {"state": {"type": {"nin": ["completed", "canceled"]}}, "or": branches}
    }


def issue_assignees(issue: Mapping[str, Any]) -> tuple[str, ...] | None:
    """The issue's assignee as a tuple: () is unassigned, None not in the answer."""
    if "assignee" not in issue:
        return None
    assignee = issue["assignee"]
    if assignee is None:
        return ()
    user_id = assignee.get("id") if isinstance(assignee, dict) else None
    return (user_id,) if isinstance(user_id, str) and user_id else None


def issue_is_ours(issue: Mapping[str, Any], project: Project) -> bool:
    """Whether discovery may read this issue on: on a shared repo, only one
    assigned to a person this Factory takes tickets from."""
    if not project.shared_repo:
        return True
    value = issue.get("project")
    takers = project.linear_takers(value.get("id") if isinstance(value, dict) else None)
    return bool(takers and takers.intersection(issue_assignees(issue) or ()))


def _reconcile_pass(
    unread: frozenset[str] | None,
    listed: frozenset[str] | None,
    read: frozenset[str],
) -> frozenset[str] | None:
    if listed is None:
        left = None if unread is None else unread - read
    elif unread is None:
        left = listed - read
    else:
        left = (unread & listed) - read
    return left or None


def _closed_key(ref: TicketRef) -> tuple[str, str]:
    return ref.repo.lower(), ref.ticket_id


def _linear_ref_key(ref: TicketRef) -> tuple[str, str]:
    return (ref.repo.lower(), ref.ticket_id)


def _linear_request_complexity(query: object) -> int:
    if query == LINEAR_SEARCH_QUERY:
        return LINEAR_SEARCH_COMPLEXITY
    if query == LINEAR_ASSIGNED_SEARCH_QUERY:
        return LINEAR_ASSIGNED_SEARCH_COMPLEXITY
    if query == LINEAR_COMMENTS_QUERY:
        return LINEAR_COMMENTS_COMPLEXITY
    if query == LINEAR_ASSIGNEE_QUERY:
        return LINEAR_ASSIGNEE_COMPLEXITY
    if query == LINEAR_STATES_QUERY:
        return LINEAR_STATES_COMPLEXITY
    if query in (LINEAR_OPEN_ISSUES_QUERY, LINEAR_OPEN_ISSUES_UPDATED_QUERY):
        return LINEAR_OPEN_ISSUES_COMPLEXITY
    return LINEAR_ISSUE_COMPLEXITY


def _team_number(identifier: str) -> tuple[str, int] | None:
    team, _, number = identifier.rpartition("-")
    if not team or not number.isdigit():
        return None
    return team, int(number)


def _linear_rate_limited(errors: object) -> bool:
    if not isinstance(errors, list):
        return False
    for error in errors:
        if not isinstance(error, dict):
            continue
        extensions = error.get("extensions")
        code = (
            extensions.get("code")
            if isinstance(extensions, dict)
            else error.get("code")
        )
        if code == "RATELIMITED":
            return True
    return False


def _matches_linear_project(issue: Mapping[str, Any], project: Project) -> bool:
    if not project.linear_project_ids:
        return False
    value = _object(issue.get("project"), "Linear issue project")
    return value.get("id") in project.linear_project_ids


def _linear_project(
    issue: Mapping[str, Any],
    projects: Mapping[str, Project],
) -> Project | None:
    value = issue.get("project")
    if not isinstance(value, dict):
        return None
    project_id = value.get("id")
    return projects.get(project_id) if isinstance(project_id, str) else None


def _linear_closed(issue: Mapping[str, Any]) -> bool:
    state = issue.get("state")
    return isinstance(state, dict) and state.get("type") in ("completed", "canceled")


def _linear_team_states(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
    team = issue.get("team")
    if team is None:
        return []
    states = _object(_object(team, "Linear team").get("states"), "Linear states")
    nodes = _array(states.get("nodes"), "Linear state nodes")
    return [_object(raw, "Linear state") for raw in nodes]


def _linear_team_state(issue: Mapping[str, Any], key: str, value: object) -> dict[str, Any] | None:
    return next((state for state in _linear_team_states(issue) if state.get(key) == value), None)


def _linear_ready_state(
    issue: Mapping[str, Any], name: str = DEFAULT_LINEAR_HANDOFF_STATES[0]
) -> dict[str, Any] | None:
    return _linear_team_state(issue, "name", name)


def _linear_ready_state_id(
    issue: Mapping[str, Any], name: str = DEFAULT_LINEAR_HANDOFF_STATES[0]
) -> str | None:
    state = _linear_ready_state(issue, name)
    return _optional_string(state.get("id")) if state is not None else None


def _linear_reopen_state_id(
    issue: Mapping[str, Any],
    ready_name: str = DEFAULT_LINEAR_HANDOFF_STATES[0],
    handoff_names: frozenset[str] = frozenset(DEFAULT_LINEAR_HANDOFF_STATES),
    rework: frozenset[str] = frozenset(),
) -> str | None:
    if DEFAULT_LINEAR_REOPEN_STATE not in handoff_names:
        named = _linear_team_state(issue, "name", DEFAULT_LINEAR_REOPEN_STATE)
        if named is not None and _linear_state_phase(
            {**issue, "state": named}, ready_name, rework
        ) in ("before-review", "rework", "no-ready-state"):
            return _optional_string(named.get("id"))
    ready = _linear_ready_state(issue, ready_name)
    if ready is None or not _is_position(ready.get("position")):
        return None
    before = [
        state
        for state in _linear_team_states(issue)
        if state.get("type") == "started"
        and state.get("name") not in handoff_names
        and _is_position(state.get("position"))
        and state["position"] < ready["position"]
    ]
    if not before:
        return None
    return _optional_string(min(before, key=lambda state: state["position"]).get("id"))


def _linear_state_phase(
    issue: Mapping[str, Any],
    ready_name: str = DEFAULT_LINEAR_HANDOFF_STATES[0],
    rework: frozenset[str] = frozenset(),
) -> str | None:
    state = issue.get("state")
    if not isinstance(state, dict):
        return None
    state_id = _optional_string(state.get("id"))
    kind = state.get("type")
    if state_id is None or not isinstance(kind, str):
        return None
    if not isinstance(issue.get("team"), dict):
        return None
    ready = _linear_ready_state(issue, ready_name)
    if ready is not None and ready.get("id") == state_id:
        return "ready-for-review"
    if kind in ("completed", "canceled"):
        return "moved-on"
    if kind not in ("backlog", "triage", "unstarted", "started"):
        return None
    if ready is None:
        return "no-ready-state"
    current = _linear_team_state(issue, "id", state_id)
    if current is not None and current.get("name") in rework:
        return "rework"
    if kind != "started" or ready.get("type") != "started":
        return "before-review"
    here, there = state.get("position"), ready.get("position")
    if not _is_position(here) or not _is_position(there):
        return None
    return "moved-on" if here > there else "before-review"


def _is_position(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _linear_comment(value: object) -> Comment | None:
    item = _object(value, "Linear comment")
    comment_id = item.get("id")
    body = item.get("body")
    created_at = item.get("createdAt")
    user = item.get("user")
    if not isinstance(user, dict):
        return None
    user_id = user.get("id")
    author = f"linear:{user_id}" if isinstance(user_id, str) else None
    required = (comment_id, body, created_at, author)
    if not all(isinstance(field, str) and field for field in required):
        raise PollSourceError("Linear comment is missing a required field")
    edited_at = item.get("editedAt")
    url = item.get("url")
    return Comment(
        id=comment_id,
        author=author,
        body=body,
        created_at=_linear_time(created_at, "createdAt"),
        url=url if isinstance(url, str) and url else None,
        edited_at=_linear_time(edited_at, "editedAt") if edited_at is not None else None,
        created_at_subsecond=has_subsecond_precision(created_at),
    )


def _linear_time(value: object, field: str) -> float:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError as exc:
        raise PollSourceError(f"Linear comment {field} is not ISO-8601") from exc
    if parsed is None or parsed.tzinfo is None:
        raise PollSourceError(f"Linear comment {field} is not ISO-8601")
    return parsed.timestamp()


def _newest_comment_at(issue: Mapping[str, Any]) -> float | None:
    comments = issue.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, dict) else None
    newest = None
    for node in nodes if isinstance(nodes, list) else ():
        created = node.get("createdAt") if isinstance(node, dict) else None
        try:
            parsed = datetime.fromisoformat(created) if isinstance(created, str) else None
        except ValueError:
            continue
        if parsed is not None and parsed.tzinfo is not None:
            newest = max(newest or 0.0, parsed.timestamp())
    return newest


def _linear_migrations_label(issue: Mapping[str, Any]) -> bool | None:
    """Whether the issue has a `migrations` label; None when its labels
    cannot be read."""
    labels = issue.get("labels")
    if not isinstance(labels, dict):
        return None
    page = labels.get("pageInfo")
    nodes = labels.get("nodes")
    if not isinstance(page, dict) or not isinstance(nodes, list):
        return None
    names = [node.get("name") if isinstance(node, dict) else None for node in nodes]
    if not all(isinstance(name, str) for name in names):
        return None
    if any(name.strip().lower() == "migrations" for name in names):
        return True
    return None if page.get("hasNextPage") is not False else False
