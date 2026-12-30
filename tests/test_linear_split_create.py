from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from lib.dispatch.types import ForeignTicketError
from lib.factory_md import FactoryConfig
from lib.github_actions import GitHubAdapterError
from lib.intake_live import (
    LINEAR_BLOCKS_QUERY,
    LINEAR_ISSUE_CREATE_MUTATION,
    LINEAR_ISSUE_RELATION_CREATE_MUTATION,
    LINEAR_RELATIONS_MAX_PAGES,
    LINEAR_RELATIONS_QUERY,
    LINEAR_SPLIT_CHILDREN_MAX_PAGES,
    LINEAR_SPLIT_CHILDREN_QUERY,
    LinearIntakeClient,
    LinearWriteRefused,
    LinearWriteUnconfirmed,
)
from lib.outbound import mask
from lib.ownership import RELEASED
from lib.poll.errors import PollSourceError, RetryablePollSourceError
from lib.linear_split import (
    LinearChildMarker,
    LinearChildSpec,
    LinearIssueSnapshot,
    LinearPlanSnapshot,
    LinearSplitDecision,
    LinearSplitProposal,
    LinearSplitTarget,
    ReturnedLinearChild,
    SourceRevisionBinding,
    SplitDefect,
    child_marker,
    child_marker_prefix,
    decision_defects,
    find_child_markers,
    parse_child_marker,
    preview_linear_split,
    verify_linear_child,
)
from lib.orch_yml import Approvals, Intake, Project
from lib.split_coverage import CoverageReport
from lib.write_gate import WriteGate
from tests.test_write_gate import Database, shared_config

FINGERPRINT = "0123456789abcdef" * 4
SOURCE = "0b7c1f5e-8f5d-4c1e-9a53-2f8f6f0f7a11"
MARKER = f"<!-- orch-linear-split source={SOURCE} proposal={FINGERPRINT} part=part-1 -->"
BRANCH = "Max/LIN-42-Add-the-Models"
APPROVALS = Approvals(logins=frozenset({"maxharris1"}), linear_users=frozenset({"linear:user-1"}))
SPEC = LinearChildSpec(
    order=1,
    part_id="part-1",
    source_part_index=1,
    title="Add the models",
    body="## Goal",
    risk="low",
    estimate=120,
    project_id="project-1",
    team_id="team-1",
    assignee_id="user-1",
    target_branch="main",
)
PROPOSAL = LinearSplitProposal(
    binding=SourceRevisionBinding(
        repo="maxharris1/factory",
        issue_id=SOURCE,
        identifier="LIN-10",
        updated_at="2026-12-29T12:00:00Z",
        description_sha256="a" * 64,
        intent_revision="3f9a10ca27495083",
        plan_comment_id="comment-1",
        plan_sha256="b" * 64,
    ),
    children=(SPEC,),
    blocker_edges=(),
    coverage=CoverageReport(),
    fingerprint=FINGERPRINT,
    over_size_summary="Estimate 640 exceeds max_size 300",
    source_split_depth=0,
    child_split_depth=1,
    split_max_depth=3,
)
DECISION = LinearSplitDecision(
    source_issue_id=SOURCE,
    plan_comment_id="comment-1",
    fingerprint=FINGERPRINT,
    decided_by="linear:user-1",
    decision_comment_id="comment-2",
    decided_at="2026-12-29T13:00:00Z",
)
RETURNED = ReturnedLinearChild(
    issue_id="child-uuid-1",
    identifier="LIN-42",
    title="Add the models",
    description=f"## Goal\n\nBuild it.\n\n{MARKER}\n",
    project_id="project-1",
    team_id="team-1",
    assignee_id="user-1",
    git_branch_name=BRANCH,
)
GRAPHQL = {
    "id": "child-uuid-1",
    "identifier": "LIN-42",
    "title": "Add the models",
    "description": RETURNED.description,
    "project": {"id": "project-1"},
    "team": {"id": "team-1"},
    "assignee": {"id": "user-1"},
    "gitBranchName": BRANCH,
}


def _project(takers=("user-1",), **overrides):
    mapped = {} if takers is None else {"project-1": frozenset(takers)}
    return Project(
        repo="maxharris1/factory",
        linear_project_ids=frozenset({"project-1", "project-2"}),
        intake=Intake(linear_assignees=MappingProxyType(mapped)),
        **overrides,
    )


def test_decision_model_is_frozen_and_validates_fields():
    with pytest.raises(FrozenInstanceError):
        DECISION.decided_by = "linear:user-2"
    for name in asdict(DECISION):
        for value, error in ((None, TypeError), (" ", ValueError), ("a\nb", ValueError)):
            with pytest.raises(error, match=name):
                replace(DECISION, **{name: value})


def test_decision_defects_accepts_trusted_matching_decision():
    assert decision_defects(DECISION, PROPOSAL, APPROVALS) == ()


@pytest.mark.parametrize(
    "changes, linear_users, codes",
    [
        ({}, None, ["untrusted-decision-author"]),
        ({}, (), ["untrusted-decision-author"]),
        ({"decided_by": "linear:user-2"}, ("linear:user-1",), ["untrusted-decision-author"]),
        ({"decided_by": "maxharris1"}, ("linear:user-1", "maxharris1"), ["untrusted-decision-author"]),
        ({"decided_by": "user-1"}, ("linear:user-1",), ["untrusted-decision-author"]),
        ({"source_issue_id": "LIN-10"}, ("linear:user-1",), ["decision-source-mismatch"]),
        ({"plan_comment_id": "comment-9"}, ("linear:user-1",), ["decision-plan-comment-mismatch"]),
        ({"fingerprint": "f" * 64}, ("linear:user-1",), ["decision-fingerprint-mismatch"]),
        ({"fingerprint": FINGERPRINT[:12]}, ("linear:user-1",), ["decision-fingerprint-mismatch"]),
        (
            {"source_issue_id": "x", "plan_comment_id": "x", "fingerprint": "x"},
            None,
            [
                "untrusted-decision-author",
                "decision-source-mismatch",
                "decision-plan-comment-mismatch",
                "decision-fingerprint-mismatch",
            ],
        ),
    ],
)
def test_decision_defects_rejects_untrusted_and_mismatched_decisions(changes, linear_users, codes):
    users = None if linear_users is None else frozenset(linear_users)
    defects = decision_defects(replace(DECISION, **changes), PROPOSAL, replace(APPROVALS, linear_users=users))
    assert [defect.code for defect in defects] == codes


@pytest.mark.parametrize("position", range(3))
def test_decision_defects_rejects_wrong_argument_types(position):
    arguments = [DECISION, PROPOSAL, APPROVALS]
    arguments[position] = object()
    with pytest.raises(TypeError):
        decision_defects(*arguments)


def test_child_marker_renders_and_round_trips_exact_fields():
    assert child_marker(SOURCE, FINGERPRINT, "part-1") == MARKER
    assert parse_child_marker(MARKER) == LinearChildMarker(SOURCE, FINGERPRINT, "part-1")
    assert child_marker_prefix(SOURCE) == f"<!-- orch-linear-split source={SOURCE} "
    assert MARKER.startswith(child_marker_prefix(SOURCE))


def test_find_child_markers_reads_only_standalone_unfenced_lines():
    second = child_marker(SOURCE, FINGERPRINT, "part-12")
    partial = f"<!-- orch-linear-split source={SOURCE} -->"
    upper = MARKER.replace("orch-linear-split", "ORCH-Linear-Split")
    description = "\r\n".join(
        ["Goal", f"The marker is `{MARKER}`.", "```", MARKER, partial, "```", "", MARKER, "", second, "", partial, upper]
    )
    assert find_child_markers(description) == (
        (LinearChildMarker(SOURCE, FINGERPRINT, "part-1"), LinearChildMarker(SOURCE, FINGERPRINT, "part-12")),
        (partial, upper),
    )


@pytest.mark.parametrize(
    "arguments, error",
    [
        (("", FINGERPRINT, "part-1"), ValueError),
        (("a b", FINGERPRINT, "part-1"), ValueError),
        (("a--b", FINGERPRINT, "part-1"), ValueError),
        (("a>", FINGERPRINT, "part-1"), ValueError),
        ((None, FINGERPRINT, "part-1"), TypeError),
        ((SOURCE, FINGERPRINT[:-1], "part-1"), ValueError),
        ((SOURCE, FINGERPRINT.upper(), "part-1"), ValueError),
        ((SOURCE, "g" * 64, "part-1"), ValueError),
        ((SOURCE, None, "part-1"), TypeError),
        ((SOURCE, FINGERPRINT, "part-0"), ValueError),
        ((SOURCE, FINGERPRINT, "1"), ValueError),
        ((SOURCE, FINGERPRINT, 1), TypeError),
    ],
)
def test_child_marker_rejects_invalid_inputs(arguments, error):
    with pytest.raises(error):
        child_marker(*arguments)
    if arguments[1:] == (FINGERPRINT, "part-1"):
        with pytest.raises(error):
            child_marker_prefix(arguments[0])


@pytest.mark.parametrize(
    "text",
    [
        "",
        MARKER.replace(f" source={SOURCE}", ""),
        MARKER.replace(f" proposal={FINGERPRINT}", ""),
        MARKER.replace(" part=part-1", ""),
        MARKER.replace(SOURCE, ""),
        MARKER.replace(FINGERPRINT, ""),
        MARKER.replace("part-1", ""),
        f"<!-- orch-linear-split proposal={FINGERPRINT} source={SOURCE} part=part-1 -->",
        MARKER.replace(" -->", " extra=1 -->"),
        MARKER.replace(" part=", "  part="),
        MARKER.replace(" part=", "\tpart="),
        MARKER.replace(" part=", "\npart="),
        f" {MARKER}",
        f"{MARKER}\n",
        f"See {MARKER}",
        MARKER.removeprefix("<!-- "),
        MARKER.removesuffix(" -->"),
        MARKER.replace("orch-linear-split", "orch-split"),
        MARKER.replace(FINGERPRINT, FINGERPRINT[:12]),
        MARKER.replace(FINGERPRINT, FINGERPRINT.upper()),
        MARKER.replace("part-1", "part-0"),
        MARKER.replace(SOURCE, "a--b"),
    ],
)
def test_parse_child_marker_rejects_malformed_and_partial_markers(text):
    assert parse_child_marker(text) is None


def test_parse_child_marker_requires_text():
    with pytest.raises(TypeError):
        parse_child_marker(None)


@pytest.mark.parametrize("returned", [RETURNED, asdict(RETURNED), GRAPHQL], ids=["dataclass", "flat", "graphql"])
def test_verify_linear_child_accepts_valid_child_and_returns_branch_verbatim(returned):
    assert verify_linear_child(SPEC, returned, MARKER, _project()) == BRANCH


def test_verify_linear_child_accepts_an_unassigned_child_only_where_everyone_is_taken():
    spec, returned = replace(SPEC, assignee_id=None), {**GRAPHQL, "assignee": None}
    assert verify_linear_child(spec, returned, MARKER, _project(takers=None)) == BRANCH
    assert verify_linear_child(spec, returned, MARKER, _project()).code == "child-assignee-out-of-scope"


@pytest.mark.parametrize(
    "changes, code",
    [
        *(({"issue_id": value}, "invalid-child-id") for value in (None, "", " child-uuid-1", 7)),
        *(({"identifier": value}, "invalid-child-key") for value in (None, "lin-42", "LIN-0", "LIN-42 ", 42)),
        ({"project_id": "project-2"}, "child-project-mismatch"),
        *(({"project_id": value}, "child-project-out-of-scope") for value in (None, "project-9", ["project-1"])),
        *(({"team_id": value}, "child-team-mismatch") for value in (None, "", "team-2")),
        ({"assignee_id": "user-2"}, "child-assignee-mismatch"),
        *(({"assignee_id": value}, "child-assignee-out-of-scope") for value in (None, "user-9", ["user-1"])),
        *(({"title": value}, "child-title-mismatch") for value in (None, "Add the models ", "add the models")),
        *(({"description": value}, "child-marker-missing") for value in (None, "", f"```\n{MARKER}\n```")),
        ({"description": MARKER.replace("part-1", "part-2")}, "child-marker-mismatch"),
        ({"description": MARKER.replace(FINGERPRINT, "f" * 64)}, "child-marker-mismatch"),
        ({"description": f"{MARKER}\n<!-- orch-linear-split source=x -->"}, "child-marker-malformed"),
        ({"description": f"{MARKER}\n{MARKER}"}, "child-marker-ambiguous"),
        *(
            ({"git_branch_name": value}, "invalid-child-branch")
            for value in (None, 42, "", f"{BRANCH} ", "max/lin-42..x", f"refs/heads/{BRANCH}", "max/lin-43-add")
        ),
    ],
)
def test_verify_linear_child_rejects_invalid_fields_scope_marker_and_branch(changes, code):
    result = verify_linear_child(SPEC, replace(RETURNED, **changes), MARKER, _project(takers=("user-1", "user-2")))
    assert isinstance(result, SplitDefect)
    assert (result.code, result.part_id, result.field) == (code, "part-1", *changes)


def test_verify_linear_child_checks_the_spec_against_the_authorized_scope():
    def code(spec, returned, project):
        return verify_linear_child(spec, returned, MARKER, project).code

    outside = replace(SPEC, project_id="project-9"), replace(RETURNED, project_id="project-9")
    assert code(*outside, _project()) == "child-project-out-of-scope"
    unmapped = replace(SPEC, project_id="project-2"), replace(RETURNED, project_id="project-2")
    assert code(*unmapped, _project(shared_repo=True)) == "child-assignee-out-of-scope"
    not_taker = replace(SPEC, assignee_id="user-9"), replace(RETURNED, assignee_id="user-9")
    assert code(*not_taker, _project()) == "child-assignee-out-of-scope"
    no_team = replace(SPEC, team_id=None), replace(RETURNED, team_id=None)
    assert code(*no_team, _project()) == "child-team-mismatch"


@pytest.mark.parametrize(
    "changes, field",
    [
        ({"project": "project-1"}, "project_id"),
        ({"team": {}}, "team_id"),
        ({"assignee": {"id": None}}, "assignee_id"),
        ({"project_id": "project-2"}, "project_id"),
        ({"assignee_id": None}, "assignee_id"),
        ({"issue_id": "child-uuid-2"}, "issue_id"),
        ({"git_branch_name": "max/lin-42"}, "git_branch_name"),
    ],
)
def test_verify_linear_child_rejects_malformed_and_conflicting_mappings(changes, field):
    result = verify_linear_child(SPEC, {**GRAPHQL, **changes}, MARKER, _project())
    assert (result.code, result.part_id, result.field) == ("malformed-child-response", "part-1", field)


def test_verify_linear_child_does_not_read_an_absent_assignee_as_unassigned():
    returned = {key: value for key, value in GRAPHQL.items() if key != "assignee"}
    result = verify_linear_child(replace(SPEC, assignee_id=None), returned, MARKER, _project(takers=None))
    assert (result.code, result.field) == ("malformed-child-response", "assignee_id")


@pytest.mark.parametrize("marker", ["", MARKER[:-4], MARKER.replace("part-1", "part-2")])
def test_verify_linear_child_rejects_an_invalid_expected_marker(marker):
    assert verify_linear_child(SPEC, RETURNED, marker, _project()).code == "invalid-child-marker"


@pytest.mark.parametrize("position", range(4))
def test_verify_linear_child_rejects_wrong_argument_types(position):
    arguments = [SPEC, RETURNED, MARKER, _project()]
    arguments[position] = object()
    with pytest.raises(TypeError):
        verify_linear_child(*arguments)


ISSUE_ID = "issue-uuid-1"
COMMENT_ID = "comment-uuid-1"
TEAM_ID = "team-uuid-1"
REPOS = {"project-uuid-1": "acme/app"}


def _page(*nodes: dict, more: bool = False, cursor: str | None = None) -> dict:
    return {"nodes": list(nodes), "pageInfo": {"hasNextPage": more, "endCursor": cursor}}


def _relation(identifier: str, kind: str | None = "blocks", state: str = "started") -> dict:
    return {"type": kind, "issue": {"identifier": identifier, "state": {"type": state}}}


SOURCE_REPLY = {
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
SCOPE_REPLY = {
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


class _RawReply:
    def __init__(self, document: object):
        self.document = document


class FakeSource:
    def __init__(self, *replies: object):
        self.replies = list(replies)
        self.documents: list[dict] = []

    def _linear_request(self, document: dict) -> Any:
        self.documents.append(document)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, _RawReply):
            return reply.document
        return {"data": reply}


def _changed(reply: dict, path: str, value: object) -> dict:
    changed = copy.deepcopy(reply)
    *parents, last = path.split(".")
    node = changed
    for key in parents:
        node = node[key]
    node[last] = value
    return changed


def _without(reply: dict, path: str) -> dict:
    changed = copy.deepcopy(reply)
    *parents, last = path.split(".")
    node = changed
    for key in parents:
        node = node[key]
    del node[last]
    return changed


def _relation_page(*relations: dict) -> dict:
    return {"issue": {"id": ISSUE_ID, "inverseRelations": _page(*relations)}}


def _read_source(source: FakeSource) -> tuple[LinearIssueSnapshot, LinearPlanSnapshot]:
    return LinearIntakeClient(source, REPOS).linear_split_source(ISSUE_ID, COMMENT_ID)


def test_linear_split_source_builds_snapshots_verbatim() -> None:
    source = FakeSource(SOURCE_REPLY)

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
            target_branch=None,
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
    reply = _changed(SOURCE_REPLY, "comment.editedAt", "2026-12-29T13:00:00.789Z")
    reply["issue"].update(assignee=None, description=None, gitBranchName=None)

    issue, plan = _read_source(FakeSource(reply))

    assert plan.edited_at == "2026-12-29T13:00:00.789Z"
    assert (issue.assignee_id, issue.description, issue.target_branch) == (None, "", None)


@pytest.mark.parametrize(("header", "expected"), [
    ("Target branch: release/v2\n", "release/v2"),
    ("", "dev"),
], ids=["described", "project-default"])
def test_linear_split_source_leaves_the_target_branch_to_the_ticket_and_project(header: str, expected: str) -> None:
    reply = _changed(SOURCE_REPLY, "issue.description", (
        f"Risk: high\nPlan first: yes\nDepends on: none\nConflicts with: none\n{header}\n"
        "## Goal\nG\n\n## Acceptance criteria\n- Export [req:o1 proof:unit]\n- Docs [req:o2 proof:docs]\n"
    ))
    reply["issue"]["inverseRelations"] = _page()
    reply["comment"]["body"] = (
        "Estimate: 500\n\n## Proposed split\n\n"
        "### Part 1: Export\nEstimate: 250\nDepends on: none\n- ac-1: Export [req:o1 proof:unit]\n\n"
        "### Part 2: Docs\nEstimate: 250\nDepends on: part 1\n- ac-2: Docs [req:o2 proof:docs]\n"
    )
    target = LinearSplitTarget(
        factory=FactoryConfig(
            base_branch="main", tickets="linear", builder_harness="claude", reviewer_harness="codex",
            rounds_low=1, rounds_high=3, verify="pytest", ship="handoff", skills=(),
            plan_max_lines=300, plan_max_criteria=6,
        ),
        project=Project(
            repo="acme/app",
            linear_project_ids=frozenset(REPOS),
            intake=Intake(linear_state="Ready", base_branches=MappingProxyType({"project-uuid-1": "dev"})),
        ),
        target_child_state="Backlog",
        target_child_state_type="backlog",
    )

    preview = preview_linear_split(*_read_source(FakeSource(reply)), target)

    assert preview.defects == ()
    assert [child.target_branch for child in preview.proposal.children] == [expected, expected]


def test_linear_split_source_reads_every_blocks_relation_page() -> None:
    first = _changed(SOURCE_REPLY, "issue.inverseRelations", _page(_relation("AUT-3"), more=True, cursor="rel-1"))
    source = FakeSource(first, _relation_page(_relation("AUT-9")))

    issue, _ = _read_source(source)

    assert issue.blocked_by == ("AUT-3", "AUT-9")
    assert source.documents[1] == {
        "query": LINEAR_RELATIONS_QUERY, "variables": {"issue": ISSUE_ID, "after": "rel-1"},
    }
    assert "issue(id: $issue) { id inverseRelations(" in LINEAR_RELATIONS_QUERY


BAD_RELATIONS = [
    ("issue.inverseRelations", None),
    ("issue.inverseRelations.nodes", None),
    ("issue.inverseRelations.pageInfo", None),
    ("issue.inverseRelations.pageInfo.hasNextPage", None),
    ("issue.inverseRelations.pageInfo", {"hasNextPage": True, "endCursor": None}),
    ("issue.inverseRelations.nodes", [None]),
    ("issue.inverseRelations.nodes", [{"issue": {"identifier": "AUT-5"}}]),
    ("issue.inverseRelations.nodes", [_relation("AUT-5", kind=None)]),
    ("issue.inverseRelations.nodes", [{"type": "blocks", "issue": None}]),
    ("issue.inverseRelations.nodes", [_relation("")]),
    ("issue.inverseRelations.nodes", [_relation("AUT-ten")]),
]


@pytest.mark.parametrize(("path", "value"), BAD_RELATIONS)
def test_linear_split_source_fails_closed_on_a_malformed_first_relation_page(path: str, value: object) -> None:
    with pytest.raises(GitHubAdapterError):
        _read_source(FakeSource(_changed(SOURCE_REPLY, path, value), _relation_page()))


@pytest.mark.parametrize(("path", "value"), [
    ("issue", None),
    ("issue.id", None),
    ("issue.id", "issue-uuid-2"),
    *BAD_RELATIONS,
])
def test_linear_split_source_fails_closed_on_a_malformed_later_relation_page(path: str, value: object) -> None:
    first = _changed(SOURCE_REPLY, "issue.inverseRelations", _page(_relation("AUT-3"), more=True, cursor="rel-1"))
    with pytest.raises(GitHubAdapterError):
        _read_source(FakeSource(first, _changed(_relation_page(), path, value)))


@pytest.mark.parametrize("path", [
    "issue.description", "issue.assignee", "issue.gitBranchName", "comment.editedAt",
])
def test_linear_split_source_fails_closed_on_an_absent_nullable_field(path: str) -> None:
    with pytest.raises(GitHubAdapterError):
        _read_source(FakeSource(_without(SOURCE_REPLY, path)))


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
        _read_source(FakeSource(_changed(SOURCE_REPLY, path, value)))


def test_linear_team_scope_resolves_states_and_labels_by_exact_name() -> None:
    source = FakeSource(SCOPE_REPLY)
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
    client = LinearIntakeClient(FakeSource(_changed(SCOPE_REPLY, path, value)), REPOS)
    with pytest.raises(GitHubAdapterError):
        client.linear_team_scope(TEAM_ID)


@pytest.mark.parametrize("label", [
    {"id": "label-4", "name": "Bug", "isGroup": None, "team": None},
    {"id": "label-4", "name": "Bug", "isGroup": "false", "team": None},
    {"id": "label-4", "name": "Bug", "team": None},
    {"id": "label-4", "name": "Other", "isGroup": False},
], ids=["null-group", "text-group", "absent-group", "absent-team"])
def test_linear_team_scope_fails_closed_on_an_unreadable_label(label: dict) -> None:
    labels = _page(*SCOPE_REPLY["issueLabels"]["nodes"], label)
    client = LinearIntakeClient(FakeSource(_changed(SCOPE_REPLY, "issueLabels", labels)), REPOS)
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
    ("issueLabels", SCOPE_REPLY["issueLabels"], lambda scope: scope.label_ids(("Area",))),
], ids=["missing-state", "duplicate-state", "missing-label", "duplicate-label", "group-label"])
def test_linear_team_scope_fails_closed_on_a_missing_or_duplicate_name(
    path: str, value: object, resolve: Callable[..., object],
) -> None:
    scope = LinearIntakeClient(FakeSource(_changed(SCOPE_REPLY, path, value)), REPOS).linear_team_scope(TEAM_ID)
    with pytest.raises(GitHubAdapterError):
        resolve(scope)


def test_split_reads_send_only_queries() -> None:
    first = _changed(SOURCE_REPLY, "issue.inverseRelations", _page(more=True, cursor="rel-1"))
    source = FakeSource(first, _relation_page(), SCOPE_REPLY, {"issues": _page()}, _relation_page())
    client = LinearIntakeClient(source, REPOS)

    client.linear_split_source(ISSUE_ID, COMMENT_ID)
    client.linear_team_scope(TEAM_ID)
    client.linear_split_children(SOURCE)
    client.linear_blocks(ISSUE_ID)

    queries = [document["query"] for document in source.documents]
    assert len(queries) == 5
    assert all(query.startswith("query") and "mutation" not in query for query in queries)


def test_linear_split_children_reads_every_marked_issue_including_archived() -> None:
    first, second, last = (copy.deepcopy(GRAPHQL) for _ in range(3))
    second.update(id="child-uuid-2", assignee=None, description=None)
    last.update(id="child-uuid-3", title=" Last ")
    source = FakeSource(
        {"issues": _page(first, second, more=True, cursor="child-1")}, {"issues": _page(last)},
    )

    returned = LinearIntakeClient(source, REPOS).linear_split_children(SOURCE)

    assert len(returned) == 3
    assert all(got is sent for got, sent in zip(returned, (first, second, last)))
    assert verify_linear_child(SPEC, returned[0], MARKER, _project()) == BRANCH
    assert source.documents == [
        {"query": LINEAR_SPLIT_CHILDREN_QUERY, "variables": {"marker": child_marker_prefix(SOURCE), "after": after}}
        for after in (None, "child-1")
    ]
    assert "includeArchived: true" in LINEAR_SPLIT_CHILDREN_QUERY
    assert "filter: { description: { contains: $marker } }" in LINEAR_SPLIT_CHILDREN_QUERY
    assert (
        "nodes { id identifier title description gitBranchName: branchName "
        "project { id } team { id } assignee { id } }"
    ) in LINEAR_SPLIT_CHILDREN_QUERY


@pytest.mark.parametrize("later", [False, True], ids=["first-page", "later-page"])
@pytest.mark.parametrize(("path", "value"), [
    ("issues", None),
    ("issues.nodes", None),
    ("issues.nodes", [None]),
    ("issues.pageInfo", None),
    ("issues.pageInfo.hasNextPage", None),
    ("issues.pageInfo.hasNextPage", "true"),
    ("issues.pageInfo", {"hasNextPage": True}),
    ("issues.pageInfo", {"hasNextPage": True, "endCursor": " "}),
    ("issues.pageInfo", {"hasNextPage": True, "endCursor": 7}),
])
def test_linear_split_children_fails_closed_on_a_malformed_page(path: str, value: object, later: bool) -> None:
    bad = _changed({"issues": _page(GRAPHQL)}, path, value)
    before = [{"issues": _page(GRAPHQL, more=True, cursor="child-1")}] if later else []
    source = FakeSource(*before, bad, {"issues": _page()})
    with pytest.raises(GitHubAdapterError):
        LinearIntakeClient(source, REPOS).linear_split_children(SOURCE)
    assert len(source.documents) == len(before) + 1


def test_linear_split_children_fails_closed_past_the_page_cap() -> None:
    pages = [
        {"issues": _page(GRAPHQL, more=True, cursor=f"child-{page}")}
        for page in range(LINEAR_SPLIT_CHILDREN_MAX_PAGES + 1)
    ]
    source = FakeSource(*pages)
    with pytest.raises(GitHubAdapterError, match="pages"):
        LinearIntakeClient(source, REPOS).linear_split_children(SOURCE)
    assert len(source.documents) == LINEAR_SPLIT_CHILDREN_MAX_PAGES


@pytest.mark.parametrize(("source_id", "error"), [(None, TypeError), ("", ValueError), ("a b", ValueError)])
def test_linear_split_children_rejects_an_unusable_source_id_unsent(
    source_id: object, error: type[Exception],
) -> None:
    source = FakeSource()
    with pytest.raises(error):
        LinearIntakeClient(source, REPOS).linear_split_children(source_id)
    assert source.documents == []


def _blocker(issue_id: object, kind: object = "blocks") -> dict:
    return {"type": kind, "issue": {"id": issue_id}}


def test_linear_blocks_reads_every_blocks_relation_page() -> None:
    first = {"issue": {"id": ISSUE_ID, "inverseRelations": _page(
        _blocker("blocker-1"), _blocker("other-1", kind="related"), more=True, cursor="rel-1",
    )}}
    source = FakeSource(first, _relation_page(_blocker("blocker-2"), _blocker("blocker-1")))

    assert LinearIntakeClient(source, REPOS).linear_blocks(ISSUE_ID) == ("blocker-1", "blocker-2")
    assert source.documents == [
        {"query": LINEAR_BLOCKS_QUERY, "variables": {"issue": ISSUE_ID, "after": after}}
        for after in (None, "rel-1")
    ]
    assert "nodes { type issue { id } }" in LINEAR_BLOCKS_QUERY


@pytest.mark.parametrize("later", [False, True], ids=["first-page", "later-page"])
@pytest.mark.parametrize(("path", "value"), [
    ("issue", None),
    ("issue.id", "issue-uuid-2"),
    ("issue.inverseRelations", None),
    ("issue.inverseRelations.nodes", None),
    ("issue.inverseRelations.nodes", [None]),
    ("issue.inverseRelations.pageInfo", None),
    ("issue.inverseRelations.pageInfo.hasNextPage", None),
    ("issue.inverseRelations.pageInfo", {"hasNextPage": True, "endCursor": None}),
    ("issue.inverseRelations.pageInfo", {"hasNextPage": True, "endCursor": " "}),
    ("issue.inverseRelations.nodes", [_blocker("blocker-1", kind=None)]),
    ("issue.inverseRelations.nodes", [{"type": "blocks", "issue": None}]),
    ("issue.inverseRelations.nodes", [{"type": "blocks", "issue": {}}]),
    ("issue.inverseRelations.nodes", [_blocker(" ")]),
    ("issue.inverseRelations.nodes", [_blocker(7)]),
])
def test_linear_blocks_fails_closed_on_a_malformed_reply(path: str, value: object, later: bool) -> None:
    first = {"issue": {"id": ISSUE_ID, "inverseRelations": _page(more=True, cursor="rel-1")}}
    before = [first] if later else []
    source = FakeSource(*before, _changed(_relation_page(_blocker("blocker-1")), path, value), _relation_page())
    with pytest.raises(GitHubAdapterError):
        LinearIntakeClient(source, REPOS).linear_blocks(ISSUE_ID)
    assert len(source.documents) == len(before) + 1


def test_linear_blocks_fails_closed_past_the_page_cap() -> None:
    page = {"issue": {"id": ISSUE_ID, "inverseRelations": _page(_blocker("b"), more=True, cursor="rel")}}
    source = FakeSource(*[page] * (LINEAR_RELATIONS_MAX_PAGES + 1))
    with pytest.raises(GitHubAdapterError, match="pages"):
        LinearIntakeClient(source, REPOS).linear_blocks(ISSUE_ID)
    assert len(source.documents) == LINEAR_RELATIONS_MAX_PAGES


@pytest.mark.parametrize("issue_id", [None, "", " "])
def test_linear_blocks_rejects_an_unusable_issue_id_unsent(issue_id: object) -> None:
    source = FakeSource()
    with pytest.raises(GitHubAdapterError):
        LinearIntakeClient(source, REPOS).linear_blocks(issue_id)
    assert source.documents == []


def test_linear_write_outcomes_are_frozen() -> None:
    unconfirmed = LinearWriteUnconfirmed("issueCreate", "TimeoutError")
    refused = LinearWriteRefused("issueCreate", "not written to LIN-1: foreign")
    for outcome in (unconfirmed, refused):
        with pytest.raises(FrozenInstanceError):
            outcome.operation = "other"
        with pytest.raises(FrozenInstanceError):
            outcome.reason = "other"


def test_create_linear_issue_sends_one_masked_issue_create_and_returns_the_node_verbatim() -> None:
    secret = "ghp_" + "a1B2c3D4" * 5
    title = f"Add the models ({secret})"
    description = f"## Goal\n\nToken {secret}\n\n{MARKER}\n"
    issue_node = copy.deepcopy(GRAPHQL)
    source = FakeSource({"issueCreate": {"success": True, "issue": issue_node}})
    client = LinearIntakeClient(source, REPOS)

    returned = client.create_linear_issue(
        team_id="team-1",
        project_id="project-1",
        assignee_id="user-1",
        state_id="state-1",
        label_ids=("label-1", "label-2"),
        title=title,
        description=description,
    )

    assert returned is issue_node
    assert verify_linear_child(SPEC, returned, MARKER, _project()) == BRANCH
    assert len(source.documents) == 1
    document = source.documents[0]
    assert document["query"] == LINEAR_ISSUE_CREATE_MUTATION
    assert document["query"].startswith("mutation")
    assert "issueCreate(" in document["query"]
    assert "gitBranchName: branchName" in document["query"]
    sent_input = document["variables"]["input"]
    assert sent_input == {
        "teamId": "team-1",
        "projectId": "project-1",
        "assigneeId": "user-1",
        "stateId": "state-1",
        "labelIds": ["label-1", "label-2"],
        "title": mask(title),
        "description": mask(description),
    }
    assert secret not in sent_input["title"]
    assert secret not in sent_input["description"]


def test_create_linear_issue_sends_a_null_assignee_for_an_unassigned_child() -> None:
    issue_node = {**copy.deepcopy(GRAPHQL), "assignee": None}
    source = FakeSource({"issueCreate": {"success": True, "issue": issue_node}})
    client = LinearIntakeClient(source, REPOS)

    returned = client.create_linear_issue(
        team_id="team-1",
        project_id="project-1",
        assignee_id=None,
        state_id="state-1",
        label_ids=(),
        title="Add the models",
        description=RETURNED.description,
    )

    assert returned is issue_node
    assert verify_linear_child(replace(SPEC, assignee_id=None), returned, MARKER, _project(takers=None)) == BRANCH
    assert source.documents[0]["variables"]["input"]["assigneeId"] is None
    assert source.documents[0]["variables"]["input"]["labelIds"] == []


@pytest.mark.parametrize(
    "reply",
    [
        {"issueCreate": {"success": False, "issue": GRAPHQL}},
        {"issueCreate": {"issue": GRAPHQL}},
        {"issueCreate": {"success": "true", "issue": GRAPHQL}},
        {"issueCreate": {"success": True, "issue": None}},
        {"issueCreate": {"success": True}},
        {"issueCreate": {"success": True, "issue": {**GRAPHQL, "id": None}}},
        {"issueCreate": {"success": True, "issue": {k: v for k, v in GRAPHQL.items() if k != "id"}}},
        {"issueCreate": {"success": True, "issue": {**GRAPHQL, "id": ""}}},
        {"issueCreate": {"success": True, "issue": {**GRAPHQL, "id": "   "}}},
        {"issueCreate": {"success": True, "issue": {**GRAPHQL, "id": 123}}},
        _RawReply({}),
        _RawReply({"data": None}),
        _RawReply({"data": {"issueCreate": None}}),
        _RawReply({"data": {"issueCreate": []}}),
        _RawReply(None),
        _RawReply({"data": {"issueCreate": {"success": True, "issue": GRAPHQL}}, "errors": [{"message": "reply-echo"}]}),
    ],
    ids=[
        "success-false",
        "success-missing",
        "success-string",
        "issue-none",
        "issue-missing",
        "issue-id-none",
        "issue-id-missing",
        "issue-id-empty",
        "issue-id-blank",
        "issue-id-non-string",
        "raw-empty",
        "raw-data-none",
        "raw-issue-create-none",
        "raw-issue-create-list",
        "raw-non-dict",
        "raw-graphql-errors",
    ],
)
def test_create_linear_issue_is_unconfirmed_without_success_and_an_issue_id(reply: object) -> None:
    source = FakeSource(reply)
    client = LinearIntakeClient(source, REPOS)

    result = client.create_linear_issue("team-1", "project-1", "user-1", "state-1", ("label-1",), "Title", "Body")

    assert type(result) is LinearWriteUnconfirmed
    assert result.operation == "issueCreate"
    assert not isinstance(result, Mapping)
    assert "reply-echo" not in result.reason
    assert len(source.documents) == 1


def _create_issue(client: LinearIntakeClient) -> object:
    return client.create_linear_issue("team-1", "project-1", "user-1", "state-1", ("label-1",), "Title", "Body")


def _create_blocks(client: LinearIntakeClient) -> object:
    return client.create_linear_blocks("blocker-1", "blocked-1")


WRITES = pytest.mark.parametrize(
    ("write", "operation"),
    [(_create_issue, "issueCreate"), (_create_blocks, "issueRelationCreate")],
    ids=["issue", "blocks"],
)


@WRITES
@pytest.mark.parametrize(
    ("exc", "expected_type"),
    [
        (ForeignTicketError("not written to LIN-1: foreign"), LinearWriteRefused),
        (PollSourceError("secret-echo-poll"), LinearWriteUnconfirmed),
        (RetryablePollSourceError("secret-echo-retry"), LinearWriteUnconfirmed),
        (GitHubAdapterError("secret-echo-gh"), LinearWriteUnconfirmed),
        (TimeoutError("secret-echo-timeout"), LinearWriteUnconfirmed),
        (RuntimeError("secret-echo-runtime"), LinearWriteUnconfirmed),
        (ValueError("secret-echo-value"), LinearWriteUnconfirmed),
    ],
    ids=[
        "foreign-ticket",
        "poll-source",
        "retryable-poll-source",
        "github-adapter",
        "timeout",
        "runtime",
        "value",
    ],
)
def test_linear_write_classifies_a_raised_request(
    write: Callable[[LinearIntakeClient], Any], operation: str,
    exc: Exception, expected_type: type[LinearWriteRefused | LinearWriteUnconfirmed],
) -> None:
    source = FakeSource(exc)

    result = write(LinearIntakeClient(source, REPOS))

    assert type(result) is expected_type
    assert result.operation == operation
    assert not isinstance(result, Mapping)
    assert len(source.documents) == 1
    if expected_type is LinearWriteRefused:
        assert result.reason == "not written to LIN-1: foreign"
    else:
        assert result.reason == type(exc).__name__
        assert "secret-echo" not in result.reason


@WRITES
def test_linear_write_does_not_swallow_base_exceptions(
    write: Callable[[LinearIntakeClient], object], operation: str,
) -> None:
    with pytest.raises(KeyboardInterrupt):
        write(LinearIntakeClient(FakeSource(KeyboardInterrupt()), REPOS))


RELATION = {
    "id": "relation-1", "type": "blocks", "issue": {"id": "blocker-1"}, "relatedIssue": {"id": "blocked-1"},
}


def test_create_linear_blocks_sends_one_blocks_relation_and_returns_its_id() -> None:
    source = FakeSource({"issueRelationCreate": {"success": True, "issueRelation": RELATION}})

    assert _create_blocks(LinearIntakeClient(source, REPOS)) == "relation-1"
    assert source.documents == [{
        "query": LINEAR_ISSUE_RELATION_CREATE_MUTATION,
        "variables": {"issueId": "blocker-1", "relatedIssueId": "blocked-1"},
    }]
    assert LINEAR_ISSUE_RELATION_CREATE_MUTATION.startswith("mutation")
    assert (
        "issueRelationCreate(input: { issueId: $issueId, relatedIssueId: $relatedIssueId, type: blocks })"
    ) in LINEAR_ISSUE_RELATION_CREATE_MUTATION


@pytest.mark.parametrize(("blocker_id", "blocked_id", "error"), [
    (None, "blocked-1", TypeError),
    ("blocker-1", 7, TypeError),
    (" ", "blocked-1", ValueError),
    ("blocker-1", "", ValueError),
    ("same-1", "same-1", ValueError),
])
def test_create_linear_blocks_rejects_unusable_endpoints_unsent(
    blocker_id: object, blocked_id: object, error: type[Exception],
) -> None:
    source = FakeSource()
    with pytest.raises(error):
        LinearIntakeClient(source, REPOS).create_linear_blocks(blocker_id, blocked_id)
    assert source.documents == []


CONFIRMED = {"issueRelationCreate": {"success": True, "issueRelation": RELATION}}


@pytest.mark.parametrize("reply", [
    _changed(CONFIRMED, "issueRelationCreate.success", False),
    _changed(CONFIRMED, "issueRelationCreate.success", "true"),
    _without(CONFIRMED, "issueRelationCreate.success"),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation", None),
    _without(CONFIRMED, "issueRelationCreate.issueRelation"),
    _without(CONFIRMED, "issueRelationCreate.issueRelation.id"),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation.id", " "),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation.id", 7),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation.type", "reply-echo"),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation.issue", None),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation.issue.id", "reply-echo"),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation.relatedIssue", None),
    _changed(CONFIRMED, "issueRelationCreate.issueRelation.relatedIssue.id", "reply-echo"),
    {"issueRelationCreate": {"success": True, "issueRelation": {
        **RELATION, "issue": RELATION["relatedIssue"], "relatedIssue": RELATION["issue"],
    }}},
    _RawReply({}),
    _RawReply({"data": CONFIRMED, "errors": [{"message": "reply-echo"}]}),
], ids=[
    "success-false", "success-string", "success-missing", "relation-none", "relation-missing",
    "id-missing", "id-blank", "id-non-string", "wrong-type", "issue-none", "wrong-issue",
    "related-none", "wrong-related", "swapped", "raw-empty", "raw-graphql-errors",
])
def test_create_linear_blocks_is_unconfirmed_without_a_matching_relation(reply: object) -> None:
    source = FakeSource(reply)

    result = _create_blocks(LinearIntakeClient(source, REPOS))

    assert type(result) is LinearWriteUnconfirmed
    assert result.operation == "issueRelationCreate"
    assert "reply-echo" not in result.reason
    assert len(source.documents) == 1


class GatedSource(FakeSource):
    def __init__(self, gate: WriteGate, *replies: object):
        super().__init__(*replies)
        self.gate = gate

    def _linear_request(self, document: dict) -> Any:
        self.gate.linear(document)
        return super()._linear_request(document)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "orch.db")


@WRITES
def test_linear_write_through_a_shared_repo_gate_is_refused_unsent(
    write: Callable[[LinearIntakeClient], Any], operation: str, db: Database,
) -> None:
    source = GatedSource(WriteGate(db.connect, shared_config(linear=True)))

    result = write(LinearIntakeClient(source, REPOS))

    assert type(result) is LinearWriteRefused
    assert result.operation == operation
    assert "no ticket this Factory took is named" in result.reason
    assert source.documents == []


def test_create_linear_blocks_names_the_blocker_to_the_write_gate(db: Database) -> None:
    db.row("LIN-7", linear_id="blocker-1")
    db.row("LIN-8", state=RELEASED, linear_id="released-1", pr_number="13", ticket_id="13", branch="b-8")
    source = GatedSource(WriteGate(db.connect, shared_config(linear=True)), CONFIRMED)
    client = LinearIntakeClient(source, REPOS)

    refused = client.create_linear_blocks("released-1", "blocker-1")
    assert type(refused) is LinearWriteRefused
    assert "released-1" in refused.reason and "LIN-8 is released" in refused.reason
    assert source.documents == []

    assert client.create_linear_blocks("blocker-1", "blocked-1") == "relation-1"
    assert len(source.documents) == 1


def test_split_child_and_blocks_reads_pass_the_write_gate(db: Database) -> None:
    gate = WriteGate(db.connect, shared_config(linear=True))
    source = GatedSource(gate, {"issues": _page(GRAPHQL)}, _relation_page(_blocker("blocker-1")))
    client = LinearIntakeClient(source, REPOS)

    assert client.linear_split_children(SOURCE) == (GRAPHQL,)
    assert client.linear_blocks(ISSUE_ID) == ("blocker-1",)
