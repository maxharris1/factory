"""Discovery on a shared repo reads only the tickets this Factory takes."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from lib.dispatcher import LINEAR_HANDOFF_QUERY, TicketRef
from lib.orch_yml import Intake, Project
from lib.poll.linear import (
    LINEAR_ASSIGNED_SEARCH_QUERY,
    LINEAR_SEARCH_QUERY,
    _linear_request_complexity,
    assigned_search,
)
from lib.poll_source import HTTPResult, LivePollSource, PollCycleError
from tests.test_live_poll import FACTORY, FakeGh, config, linear_search_page
from tests.test_live_poll_no_webhook import REPO, Clock, issue, source_for
from tests.test_live_poll_webhook import FakeDirty, webhook_config

OURS, ALSO_OURS, THEIRS = "user-ours", "user-also-ours", "user-theirs"
OTHER = "acme/other"


def assigned(identifier: str, assignee: str | None, project: str = "project-1") -> dict:
    value = issue(identifier, project=project)
    value["assignee"] = None if assignee is None else {"id": assignee}
    return value


def shared(cfg, assignees=None, **changes):
    (project,) = cfg.projects
    intake = Intake(
        linear_state="Todo",
        linear_assignees={"project-1": frozenset({OURS})} if assignees is None else assignees,
    )
    return replace(cfg, projects=(replace(project, shared_repo=True, intake=intake, **changes),))


class Linear:
    """Fake Linear: a search returns the issues its filter lets through."""

    def __init__(self, *issues: dict, ignore_filter: bool = False):
        self.issues = {value["id"]: value for value in issues}
        self.ignore_filter = ignore_filter
        self.requests: list[dict] = []

    def _found(self, value: dict, variables: dict) -> bool:
        if self.ignore_filter:
            return True
        branches = variables["filter"]["or"] if "filter" in variables else [
            {"project": {"id": {"in": variables["projectIds"]}}}
        ]
        assignee = (value.get("assignee") or {}).get("id")
        return any(
            value["project"]["id"] in branch["project"]["id"]["in"]
            and ("assignee" not in branch or assignee in branch["assignee"]["id"]["in"])
            for branch in branches
        )

    def __call__(self, url, headers, body, timeout):
        del url, headers, timeout
        request = json.loads(body)
        self.requests.append(request)
        variables = request["variables"]
        if "searchIssues" in request["query"]:
            fields = ["id", "identifier", "project"]
            if request["query"] == LINEAR_ASSIGNED_SEARCH_QUERY:
                fields.append("assignee")
            return linear_search_page([
                {field: value[field] for field in fields if field in value}
                for value in self.issues.values() if self._found(value, variables)
            ])
        return HTTPResult(200, json.dumps({"data": {"issue": self.issues.get(variables["id"])}}))

    @property
    def read(self) -> list[str]:
        return [item["variables"]["id"] for item in self.requests if "id" in item["variables"]]

    @property
    def complexity(self) -> int:
        return sum(_linear_request_complexity(item["query"]) for item in self.requests)


def discover(source, *, exclude=frozenset()) -> list[str]:
    source.begin_cycle()
    found = source.linear_candidates(LINEAR_HANDOFF_QUERY, exclude=exclude, reserve=0)
    source.end_cycle()
    return [ticket.ticket_id for ticket in found]


def ticket_reads(gh: FakeGh) -> list[str]:
    return [call[-1] for call in gh.calls if "/contents/" not in " ".join(call)]


def test_foreign_tickets_cost_a_shared_repo_no_issue_read() -> None:
    issues = [assigned(f"AUT-{number}", THEIRS) for number in range(100, 130)]
    issues.append(assigned("AUT-900", OURS))
    cost = {}
    for name, cfg in (("alone", config(linear=True)), ("shared", shared(config(linear=True)))):
        linear = Linear(*issues)
        source, _gh = source_for(cfg, linear)
        found = discover(source)
        cost[name] = (len(linear.requests), linear.complexity, found)

    requests, complexity, found = cost["alone"]
    assert (requests, complexity) == (18, 2 * 116 + 16 * 781)
    assert "AUT-900" not in found  # the budget ran out on other people's tickets
    assert cost["shared"] == (3, 2 * 171 + 781, ["AUT-900"])


def test_a_config_without_a_shared_repo_sends_the_same_search() -> None:
    linear = Linear(assigned("AUT-1", THEIRS))
    source, _gh = source_for(config(linear=True), linear)

    assert discover(source) == ["AUT-1"]
    assert linear.requests[0]["query"] == LINEAR_SEARCH_QUERY
    assert linear.requests[0]["variables"] == {
        "term": "orch:v1 kind=brief", "first": 50, "after": None,
        "projectIds": ["project-1"], "includeComments": True,
    }


def test_an_answer_that_ignores_the_filter_is_checked_here() -> None:
    unknown = issue("AUT-3")  # the answer does not name its assignee
    linear = Linear(
        assigned("AUT-1", THEIRS), assigned("AUT-2", None), unknown, assigned("AUT-4", OURS),
        ignore_filter=True,
    )
    source, _gh = source_for(shared(config(linear=True)), linear)

    assert discover(source) == ["AUT-4"]
    assert linear.read == ["id-AUT-4"]


def test_a_ticket_reassigned_after_the_search_is_dropped_before_github() -> None:
    linear = Linear(assigned("AUT-1", OURS))
    listed = linear.issues["id-AUT-1"]
    source, gh = source_for(shared(config(linear=True)), linear)
    answer = linear.__call__

    def transport(url, headers, body, timeout):
        found = answer(url, headers, body, timeout)
        listed["assignee"] = {"id": THEIRS}
        return found

    linear.ignore_filter = True
    source.linear_transport = transport
    # The second search term sees the new assignee; the first is what counts here.
    source.begin_cycle()
    assert source.linear_candidates("one term") == ()
    assert linear.read == ["id-AUT-1"]
    assert ticket_reads(gh) == []


def projects(*items: Project) -> dict[str, Project]:
    return {project_id: item for item in items for project_id in sorted(item.linear_project_ids)}


def linear_project(repo: str, ids: set[str], assignees=None, *, shared_repo: bool = True) -> Project:
    return Project(
        repo, factory_ref="main", linear_project_ids=frozenset(ids), shared_repo=shared_repo,
        intake=Intake(linear_state="Todo", linear_assignees=assignees or {}),
    )


def test_one_search_covers_projects_with_different_people() -> None:
    query, scope = assigned_search(projects(
        linear_project("a/open", {"p1"}, {"p1": frozenset({OURS})}, shared_repo=False),
        linear_project("a/one", {"p2", "p3"}, {"p2": frozenset({OURS}), "p3": frozenset({OURS})}),
        linear_project("a/two", {"p4", "p5"}, {"p4": frozenset({OURS, ALSO_OURS})}),
    ))

    assert query == LINEAR_ASSIGNED_SEARCH_QUERY
    assert scope == {"filter": {
        "state": {"type": {"nin": ["completed", "canceled"]}},
        "or": [
            {"project": {"id": {"in": ["p1"]}}},
            {"project": {"id": {"in": ["p2", "p3"]}}, "assignee": {"id": {"in": [OURS]}}},
            {"project": {"id": {"in": ["p4"]}}, "assignee": {"id": {"in": [ALSO_OURS, OURS]}}},
        ],
    }}


def test_projects_nobody_is_named_for_are_not_searched() -> None:
    linear = Linear(assigned("AUT-1", OURS))
    source, _gh = source_for(shared(config(linear=True), assignees={}), linear)

    assert discover(source) == []
    assert linear.requests == []


def test_each_hit_is_checked_against_its_own_projects_people() -> None:
    cfg = shared(config(linear=True))
    second = linear_project(OTHER, {"project-2"}, {"project-2": frozenset({ALSO_OURS})})
    linear = Linear(
        assigned("AUT-1", ALSO_OURS, "project-1"), assigned("AUT-2", ALSO_OURS, "project-2"),
        assigned("AUT-3", OURS, "project-2"), assigned("AUT-4", OURS, "project-1"),
        ignore_filter=True,
    )
    source, _gh = source_for(replace(cfg, projects=(*cfg.projects, second)), linear)

    assert discover(source) == ["AUT-2", "AUT-4"]


def test_owned_drops_a_linear_candidate_before_its_read() -> None:
    linear = Linear(assigned("AUT-1", OURS), assigned("AUT-2", OURS))
    asked: list[tuple[str, str]] = []
    source, _gh = source_for(shared(config(linear=True)), linear)
    source.owned = lambda repo, ticket: asked.append((repo, ticket)) or ticket == "AUT-2"

    assert discover(source) == ["AUT-2"]
    assert linear.read == ["id-AUT-2"]
    assert asked == [(REPO, "AUT-1"), (REPO, "AUT-2")]


def test_owned_is_not_asked_outside_a_shared_repo() -> None:
    source, _gh = source_for(config(linear=True), Linear(assigned("AUT-1", THEIRS)))
    source.owned = lambda repo, ticket: pytest.fail("asked")

    assert discover(source) == ["AUT-1"]


def webhook_source(*issues: dict, cfg=None):
    linear, clock, dirty = Linear(), Clock(), FakeDirty()
    source, gh = source_for(cfg or shared(webhook_config()), linear, clock=clock)
    source.linear_dirty = dirty
    discover(source)
    linear.requests.clear()
    gh.calls.clear()
    clock.now += 60
    for value in issues:
        linear.issues[value["id"]] = value
        dirty.add(value["id"], value["identifier"], 5.0)
    return source, linear, gh, dirty


@pytest.mark.parametrize("assignee", [THEIRS, None], ids=["theirs", "unassigned"])
def test_a_dirty_foreign_ticket_is_acked_without_a_github_read(assignee: str | None) -> None:
    source, linear, gh, dirty = webhook_source(assigned("AUT-1", assignee), assigned("AUT-2", OURS))

    assert discover(source) == ["AUT-2"]
    assert linear.read == ["id-AUT-1", "id-AUT-2"]
    assert dirty.rows == {}
    assert not any("aut-1" in call.lower() for call in ticket_reads(gh))


def test_a_dirty_ticket_no_shared_repo_owns_is_acked_unread() -> None:
    source, linear, _gh, dirty = webhook_source(assigned("AUT-1", OURS), assigned("AUT-2", OURS))
    source.owned = lambda repo, ticket: ticket == "AUT-2"

    assert discover(source) == ["AUT-2"]
    assert linear.read == ["id-AUT-2"]
    assert dirty.rows == {}


def test_a_dirty_ticket_that_may_belong_to_an_unshared_repo_is_read() -> None:
    cfg = shared(webhook_config())
    other = linear_project(OTHER, {"project-2"}, shared_repo=False)
    source, linear, _gh, dirty = webhook_source(
        assigned("AUT-1", OURS), assigned("AUT-2", THEIRS, "project-2"),
        cfg=replace(cfg, projects=(*cfg.projects, other)),
    )
    source.owned = lambda repo, ticket: False

    assert discover(source) == ["AUT-2"]
    assert linear.read == ["id-AUT-1", "id-AUT-2"]
    assert dirty.rows == {}


def test_foreign_tickets_do_not_hold_a_reconcile_pass_open() -> None:
    source, linear, _gh, _dirty = webhook_source()
    source.owned = lambda repo, ticket: False
    linear.issues = {value["id"]: value for value in (assigned("AUT-1", THEIRS), assigned("AUT-2", OURS))}
    linear.ignore_filter = True
    source._last_reconcile = None

    assert discover(source) == []
    linear.requests.clear()
    source.clock.now += 60
    assert discover(source) == []
    assert linear.requests == []


def test_an_ownership_error_keeps_the_ticket_out_and_the_pass_open() -> None:
    source, linear, _gh, _dirty = webhook_source()
    linear.issues = {"id-AUT-2": assigned("AUT-2", OURS)}
    source._last_reconcile = None

    def locked(repo: str, ticket: str) -> bool:
        raise RuntimeError("database is locked")

    source.owned = locked
    source.begin_cycle()
    assert source.linear_candidates(LINEAR_HANDOFF_QUERY) == ()
    with pytest.raises(PollCycleError):
        source.end_cycle()
    source.owned = lambda repo, ticket: True
    source.clock.now += 60
    assert discover(source) == ["AUT-2"]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [({"assignee": {"id": THEIRS}}, (THEIRS,)), ({"assignee": None}, ()), ({}, None)],
    ids=["assigned", "unassigned", "not-read"],
)
def test_a_tracked_linear_ticket_carries_its_assignee(fields: dict, expected) -> None:
    linear = Linear({**issue("AUT-1"), **fields})
    linear.issues["AUT-1"] = linear.issues["id-AUT-1"]
    source, _gh = source_for(shared(config(linear=True)), linear)
    source.begin_cycle()

    (ticket,) = source.tracked_tickets((TicketRef(REPO, "AUT-1", "linear"),))

    assert ticket.assignees == expected


def github_source(*, shared_repo: bool = True):
    gh = FakeGh(FACTORY.format(tickets="github", ship="merge"))
    gh.pull = {"body": "Fixes #7"}
    gh.issues = [
        {"number": 12, "pull_request": {}, "labels": [{"name": "orch:state/building"}]},
        {"number": 7, "labels": [], "assignees": [{"login": "Alice"}]},
        {"number": 8, "labels": [], "assignees": []},
    ]
    cfg = config()
    intake = Intake(label="factory:ready", github_assignees=frozenset({"alice"}))
    project = replace(cfg.projects[0], shared_repo=shared_repo, intake=intake)
    return LivePollSource(replace(cfg, projects=(project,)), gh_runner=gh), gh


def test_owned_drops_a_github_candidate_before_any_read_of_it() -> None:
    source, gh = github_source()
    source.owned = lambda repo, ticket: (repo, ticket) != (REPO, "12")

    assert source.github_candidates("orch:state/") == ()
    assert ticket_reads(gh) == ["repos/acme/widgets/issues?state=open&per_page=100"]
    source.owned = lambda repo, ticket: (repo, ticket) == (REPO, "12")
    assert [item.ticket_id for item in source.github_candidates("orch:state/")] == ["12"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [("Fixes #7", ("Alice",)), ("Fixes #8", ()), ("Fixes #9", None)],
    ids=["assigned", "unassigned", "not-listed"],
)
def test_a_shared_github_ticket_carries_its_issues_assignees(body: str, expected) -> None:
    source, gh = github_source()
    gh.pull = {"body": body}

    (ticket,) = source.github_candidates("orch:state/")
    assert ticket.assignees == expected
    shared_calls = len(gh.calls)

    source, gh = github_source(shared_repo=False)
    gh.pull = {"body": body}
    (ticket,) = source.github_candidates("orch:state/")
    assert ticket.assignees is None
    assert len(gh.calls) == shared_calls


def test_an_issue_gone_from_the_list_leaves_the_assignees_unread() -> None:
    source, gh = github_source()
    source.github_candidates("orch:state/")
    source.begin_cycle()
    gh.issues = [{"number": 12, "pull_request": {}, "labels": [{"name": "orch:state/building"}]}]

    (ticket,) = source.github_candidates("orch:state/")

    assert ticket.assignees is None
