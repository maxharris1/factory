from __future__ import annotations

import copy
from collections.abc import Callable

import pytest

from lib.github_actions import GitHubAdapterError
from lib.intake_live import LINEAR_RELATIONS_QUERY, LinearIntakeClient
from lib.linear_split import LinearIssueSnapshot, LinearPlanSnapshot

ISSUE_ID = "issue-uuid-1"
COMMENT_ID = "comment-uuid-1"
TEAM_ID = "team-uuid-1"
REPOS = {"project-uuid-1": "acme/app"}


def _page(*nodes: dict, more: bool = False, cursor: str | None = None) -> dict:
    return {"nodes": list(nodes), "pageInfo": {"hasNextPage": more, "endCursor": cursor}}


def _relation(identifier: str, kind: str = "blocks", state: str = "started") -> dict:
    return {"type": kind, "issue": {"identifier": identifier, "state": {"type": state}}}


SOURCE = {
    "issue": {
        "id": ISSUE_ID,
        "identifier": "AUT-10",
        "title": " Oversized plan ",
        "description": "Body text\n",
        "url": "https://linear.app/acme/issue/AUT-10",
        "gitBranchName": "max/aut-10-oversized-plan",
        "updatedAt": "2026-12-29T12:00:00.123Z",
        "project": {"id": "project-uuid-1"},
        "team": {"id": TEAM_ID, "key": "AUT"},
        "assignee": {"id": "user-uuid-1"},
        "state": {"name": "In Progress", "type": "started"},
        "labels": _page({"name": "Bug"}, {"name": "risk: high"}),
        "inverseRelations": _page(
            _relation("AUT-3"), _relation("AUT-4", kind="related"),
            _relation("OPS-7", state="completed"), _relation("AUT-3"),
        ),
    },
    "comment": {
        "id": COMMENT_ID,
        "body": "## Plan\n\nSplit into parts.\n",
        "createdAt": "2026-12-29T12:05:00.456Z",
        "editedAt": None,
        "url": "https://linear.app/acme/issue/AUT-10#comment-1",
        "user": {"id": "user-uuid-2"},
        "issue": {"id": ISSUE_ID},
    },
}
SCOPE = {
    "team": {
        "id": TEAM_ID,
        "states": _page(
            {"id": "state-1", "name": "Todo", "type": "unstarted"},
            {"id": "state-2", "name": "In Progress", "type": "started"},
        ),
    },
    "issueLabels": _page(
        {"id": "label-1", "name": "Bug", "isGroup": False, "team": {"id": TEAM_ID}},
        {"id": "label-2", "name": "risk: high", "isGroup": False, "team": None},
        {"id": "label-3", "name": "Area", "isGroup": True, "team": None},
    ),
}


class FakeSource:
    def __init__(self, *replies: dict):
        self.replies = list(replies)
        self.documents: list[dict] = []

    def _linear_request(self, document: dict) -> dict:
        self.documents.append(document)
        return {"data": self.replies.pop(0)}


def _changed(reply: dict, path: str, value: object) -> dict:
    changed = copy.deepcopy(reply)
    *parents, last = path.split(".")
    node = changed
    for key in parents:
        node = node[key]
    node[last] = value
    return changed


def _read_source(source: FakeSource) -> tuple[LinearIssueSnapshot, LinearPlanSnapshot]:
    return LinearIntakeClient(source, REPOS).linear_split_source(ISSUE_ID, COMMENT_ID)


def test_linear_split_source_builds_snapshots_verbatim() -> None:
    source = FakeSource(SOURCE)

    assert _read_source(source) == (
        LinearIssueSnapshot(
            repo="acme/app",
            issue_id=ISSUE_ID,
            identifier="AUT-10",
            title=" Oversized plan ",
            description="Body text\n",
            updated_at="2026-12-29T12:00:00.123Z",
            project_id="project-uuid-1",
            team_id=TEAM_ID,
            team_key="AUT",
            assignee_id="user-uuid-1",
            labels=("Bug", "risk: high"),
            state_name="In Progress",
            state_type="started",
            url="https://linear.app/acme/issue/AUT-10",
            blocked_by=("AUT-3", "OPS-7"),
            target_branch="max/aut-10-oversized-plan",
        ),
        LinearPlanSnapshot(
            comment_id=COMMENT_ID,
            plan_text="## Plan\n\nSplit into parts.\n",
            author="user-uuid-2",
            created_at="2026-12-29T12:05:00.456Z",
            edited_at=None,
            plan_url="https://linear.app/acme/issue/AUT-10#comment-1",
        ),
    )
    assert [document["variables"] for document in source.documents] == [
        {"issue": ISSUE_ID, "comment": COMMENT_ID}
    ]
    assert "gitBranchName: branchName" in source.documents[0]["query"]


def test_linear_split_source_keeps_an_edit_and_empty_optional_fields() -> None:
    reply = _changed(SOURCE, "comment.editedAt", "2026-12-29T13:00:00.789Z")
    reply["issue"].update(assignee=None, description=None, gitBranchName=None)

    issue, plan = _read_source(FakeSource(reply))

    assert plan.edited_at == "2026-12-29T13:00:00.789Z"
    assert (issue.assignee_id, issue.description, issue.target_branch) == (None, "", None)


def test_linear_split_source_reads_every_blocks_relation_page() -> None:
    first = _changed(SOURCE, "issue.inverseRelations", _page(_relation("AUT-3"), more=True, cursor="rel-1"))
    source = FakeSource(first, {"issue": {"inverseRelations": _page(_relation("AUT-9"))}})

    issue, _ = _read_source(source)

    assert issue.blocked_by == ("AUT-3", "AUT-9")
    assert source.documents[1] == {
        "query": LINEAR_RELATIONS_QUERY, "variables": {"issue": ISSUE_ID, "after": "rel-1"},
    }


@pytest.mark.parametrize(("path", "value"), [
    ("issue", None),
    ("issue.id", "issue-uuid-2"),
    ("issue.identifier", "OPS-10"),
    ("issue.identifier", "AUT-ten"),
    ("issue.title", None),
    ("issue.description", 7),
    ("issue.updatedAt", None),
    ("issue.team", None),
    ("issue.state", None),
    ("issue.labels", _page({"name": "Bug"}, more=True, cursor="label-1")),
    ("issue.inverseRelations", None),
    ("issue.inverseRelations", _page({"type": "blocks", "issue": None})),
    ("issue.project", None),
    ("issue.project", {"id": "project-uuid-2"}),
    ("comment", None),
    ("comment.id", "comment-uuid-2"),
    ("comment.issue", {"id": "issue-uuid-2"}),
    ("comment.issue", None),
    ("comment.user", None),
    ("comment.body", None),
    ("comment.createdAt", None),
])
def test_linear_split_source_fails_closed_on_mismatch(path: str, value: object) -> None:
    with pytest.raises(GitHubAdapterError):
        _read_source(FakeSource(_changed(SOURCE, path, value)))


def test_linear_team_scope_resolves_states_and_labels_by_exact_name() -> None:
    source = FakeSource(SCOPE)
    scope = LinearIntakeClient(source, REPOS).linear_team_scope(TEAM_ID)

    assert scope.state("Todo") == ("state-1", "unstarted")
    assert scope.label_ids(("risk: high", "Bug")) == ("label-2", "label-1")
    assert scope.label_ids(()) == ()
    with pytest.raises(GitHubAdapterError, match="todo"):
        scope.state("todo")
    with pytest.raises(GitHubAdapterError, match=" Bug"):
        scope.label_ids(("risk: high", " Bug"))

    (document,) = source.documents
    assert document["variables"] == {"team": TEAM_ID, "labelTeam": TEAM_ID}
    assert "or: [{ team: { id: { eq: $labelTeam } } }, { team: { null: true } }]" in document["query"]


@pytest.mark.parametrize(("path", "value"), [
    ("team", None),
    ("team.id", "team-uuid-2"),
    ("team.states.pageInfo", {"hasNextPage": True, "endCursor": "state-2"}),
    ("issueLabels.pageInfo", {"hasNextPage": True, "endCursor": "label-3"}),
    ("issueLabels", None),
    ("issueLabels", _page({"id": "label-9", "name": "Other", "isGroup": False, "team": {"id": "team-uuid-2"}})),
])
def test_linear_team_scope_fails_closed_on_a_mismatched_reply(path: str, value: object) -> None:
    client = LinearIntakeClient(FakeSource(_changed(SCOPE, path, value)), REPOS)
    with pytest.raises(GitHubAdapterError):
        client.linear_team_scope(TEAM_ID)


@pytest.mark.parametrize(("path", "value", "resolve"), [
    ("team.states", _page(), lambda scope: scope.state("Todo")),
    ("team.states", _page(
        {"id": "state-1", "name": "Todo", "type": "unstarted"},
        {"id": "state-3", "name": "Todo", "type": "backlog"},
    ), lambda scope: scope.state("Todo")),
    ("issueLabels", _page(), lambda scope: scope.label_ids(("Bug",))),
    ("issueLabels", _page(
        {"id": "label-1", "name": "Bug", "isGroup": False, "team": {"id": TEAM_ID}},
        {"id": "label-4", "name": "Bug", "isGroup": False, "team": None},
    ), lambda scope: scope.label_ids(("Bug",))),
    ("issueLabels", SCOPE["issueLabels"], lambda scope: scope.label_ids(("Area",))),
], ids=["missing-state", "duplicate-state", "missing-label", "duplicate-label", "group-label"])
def test_linear_team_scope_fails_closed_on_a_missing_or_duplicate_name(
    path: str, value: object, resolve: Callable[..., object],
) -> None:
    scope = LinearIntakeClient(FakeSource(_changed(SCOPE, path, value)), REPOS).linear_team_scope(TEAM_ID)
    with pytest.raises(GitHubAdapterError):
        resolve(scope)


def test_split_reads_send_only_queries() -> None:
    first = _changed(SOURCE, "issue.inverseRelations", _page(more=True, cursor="rel-1"))
    source = FakeSource(first, {"issue": {"inverseRelations": _page()}}, SCOPE)
    client = LinearIntakeClient(source, REPOS)

    client.linear_split_source(ISSUE_ID, COMMENT_ID)
    client.linear_team_scope(TEAM_ID)

    queries = [document["query"] for document in source.documents]
    assert len(queries) == 3
    assert all(query.startswith("query") and "mutation" not in query for query in queries)
