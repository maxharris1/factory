from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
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
    LINEAR_SPLIT_SOURCE_QUERY,
    LINEAR_TEAM_SCOPE_QUERY,
    LinearIntakeClient,
    LinearWriteRefused,
    LinearWriteUnconfirmed,
)
from lib.outbound import mask
from lib.ownership import RELEASED
from lib.poll.errors import PollSourceError, RetryablePollSourceError
from lib.linear_split import (
    LINEAR_ISSUE_ID_QUERY,
    CreatedLinearChild,
    LinearChildMarker,
    LinearChildSpec,
    LinearIssueSnapshot,
    LinearPlanSnapshot,
    LinearSplitClient,
    LinearSplitCreateResult,
    LinearSplitDecision,
    LinearSplitProposal,
    LinearSplitTarget,
    NativeBlockerEdge,
    ReturnedLinearChild,
    SourceRevisionBinding,
    SplitDefect,
    _resolve_external_blocker_id,
    child_marker,
    child_marker_prefix,
    create_linear_split_children,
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


@pytest.mark.parametrize(
    "reply",
    [
        {"issue": None},
        {"issue": {"identifier": "AUT-6", "id": "reply-echo"}},
        {"issue": {"identifier": "AUT-5", "id": " "}},
        {"issue": {"identifier": "AUT-5", "id": " reply-echo "}},
        {"issue": {"identifier": "AUT-5", "id": 5}},
        {"issue": {"identifier": "AUT-5"}},
        {"issue": {"id": "reply-echo"}},
        {"issue": "reply-echo"},
        _RawReply({"errors": ["reply-echo"], "data": {"issue": {"identifier": "AUT-5", "id": "ext-5"}}}),
        _RawReply({}),
        _RawReply(None),
        None,
        RuntimeError("secret-token"),
    ],
)
def test_resolve_external_blocker_id_fails_closed(reply: object) -> None:
    source = FakeSource(reply)
    result = _resolve_external_blocker_id(LinearIntakeClient(source, REPOS), "AUT-5")

    assert isinstance(result, SplitDefect)
    assert (result.code, result.field) == ("unresolved-external-blocker", "external_blockers")
    assert "reply-echo" not in result.message and "secret-token" not in result.message
    if isinstance(reply, RuntimeError):
        assert "RuntimeError" in result.message
    assert source.documents == [{"query": LINEAR_ISSUE_ID_QUERY, "variables": {"issue": "AUT-5"}}]
    assert _mutations(source) == []


def test_resolve_external_blocker_id_reads_fresh_through_gate(db: Database) -> None:
    assert callable(LinearSplitClient.linear_blocks)
    assert callable(LinearSplitClient.create_linear_blocks)
    source = GatedSource(
        WriteGate(db.connect, shared_config(linear=True)),
        {"issue": {"identifier": "AUT-5", "id": "ext-5"}},
        {"issue": {"identifier": "AUT-5", "id": "ext-6"}},
    )
    client = LinearIntakeClient(source, REPOS)
    bad = _resolve_external_blocker_id(client, "aut-5")
    assert isinstance(bad, SplitDefect) and bad.code == "unresolved-external-blocker"
    assert source.documents == []
    assert _resolve_external_blocker_id(client, "AUT-5") == "ext-5"
    assert _resolve_external_blocker_id(client, "AUT-5") == "ext-6"
    assert len(source.documents) == 2


@pytest.mark.parametrize("reply", [None, {"identifier": "AUT-6", "id": "ext-6"}, RuntimeError("secret-token")])
def test_resolve_external_blocker_id_prefers_client_lookup(reply: object) -> None:
    keys = []

    class Client(LinearIntakeClient):
        def linear_issue_id(self, key: str) -> object:
            keys.append(key)
            if len(keys) == 1:
                return {"identifier": key, "id": "ext-5"}
            if isinstance(reply, Exception):
                raise reply
            return reply

    source = FakeSource()
    client = Client(source, REPOS)
    assert _resolve_external_blocker_id(client, "AUT-5") == "ext-5"
    result = _resolve_external_blocker_id(client, "AUT-5")
    assert isinstance(result, SplitDefect) and result.code == "unresolved-external-blocker"
    assert "secret-token" not in result.message
    assert keys == ["AUT-5", "AUT-5"]
    assert source.documents == []


@pytest.fixture(autouse=True)
def _isolate_linear_split_coordination(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "orch-state"))


def _create_fixture(
    *,
    takers: tuple[str, ...] | None = ("user-uuid-1",),
    assignee: dict[str, str] | None = None,
    set_assignee: bool = True,
    target_child_state: str | None = "Backlog",
    target_child_state_type: str | None = "backlog",
    labels: tuple[str, ...] = ("Bug", "risk: high"),
    part1_depends: str = "none",
    part2_depends: str = "part 1",
) -> tuple[dict[str, Any], dict[str, Any], LinearSplitTarget, LinearSplitProposal, LinearSplitDecision, Approvals]:
    source_reply = copy.deepcopy(SOURCE_REPLY)
    source_reply["issue"]["description"] = (
        "Risk: high\nPlan first: yes\nDepends on: none\nConflicts with: none\n\n"
        "## Goal\nShip export and docs.\n\n"
        "## Acceptance criteria\n"
        "- Export [req:o1 proof:unit]\n"
        "- Docs [req:o2 proof:docs]\n"
    )
    source_reply["issue"]["inverseRelations"] = _page()
    source_reply["issue"]["labels"] = _page(*({"name": name} for name in labels))
    if not set_assignee:
        source_reply["issue"]["assignee"] = assignee
    elif assignee is not None:
        source_reply["issue"]["assignee"] = assignee
    source_reply["comment"]["body"] = (
        "Estimate: 500\n\n## Proposed split\n\n"
        f"### Part 1: Export\nEstimate: 250\nDepends on: {part1_depends}\n- ac-1: Export [req:o1 proof:unit]\n\n"
        f"### Part 2: Docs\nEstimate: 250\nDepends on: {part2_depends}\n- ac-2: Docs [req:o2 proof:docs]\n"
    )
    scope_reply = copy.deepcopy(SCOPE_REPLY)
    scope_reply["team"]["states"] = _page(
        {"id": "state-backlog", "name": "Backlog", "type": "backlog"},
        {"id": "state-todo", "name": "Todo", "type": "unstarted"},
        {"id": "state-done", "name": "Done", "type": "completed"},
    )
    mapped = {} if takers is None else {"project-uuid-1": frozenset(takers)}
    target = LinearSplitTarget(
        factory=FactoryConfig(
            base_branch="main",
            tickets="linear",
            builder_harness="claude",
            reviewer_harness="codex",
            rounds_low=1,
            rounds_high=3,
            verify="pytest",
            ship="handoff",
            skills=(),
            plan_max_lines=300,
            plan_max_criteria=6,
        ),
        project=Project(
            repo="acme/app",
            linear_project_ids=frozenset({"project-uuid-1", "project-uuid-2"}),
            intake=Intake(linear_state="Ready", linear_assignees=MappingProxyType(mapped)),
        ),
        target_child_state=target_child_state,
        target_child_state_type=target_child_state_type,
    )
    snapshot, plan = _read_source(FakeSource(source_reply))
    preview = preview_linear_split(snapshot, plan, target)
    assert preview.ok and preview.proposal is not None
    decision = LinearSplitDecision(
        source_issue_id=preview.proposal.binding.issue_id,
        plan_comment_id=preview.proposal.binding.plan_comment_id,
        fingerprint=preview.proposal.fingerprint,
        decided_by="linear:user-uuid-1",
        decision_comment_id="decision-comment-1",
        decided_at="2026-12-29T13:00:00Z",
    )
    approvals = Approvals(logins=frozenset({"maxharris1"}), linear_users=frozenset({"linear:user-uuid-1"}))
    return source_reply, scope_reply, target, preview.proposal, decision, approvals


def _child_node(
    proposal: LinearSplitProposal,
    part_index: int,
    *,
    issue_id: str,
    identifier: str,
    branch: str,
    marker: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    spec = proposal.children[part_index]
    actual_marker = (
        child_marker(proposal.binding.issue_id, proposal.fingerprint, spec.part_id) if marker is None else marker
    )
    description = f"{spec.body.rstrip(chr(10))}\n\n{actual_marker}\n" if actual_marker else spec.body
    node: dict[str, Any] = {
        "id": issue_id,
        "identifier": identifier,
        "title": spec.title,
        "description": description,
        "project": {"id": spec.project_id},
        "team": {"id": spec.team_id},
        "assignee": None if spec.assignee_id is None else {"id": spec.assignee_id},
        "gitBranchName": branch,
    }
    node.update(overrides)
    return node


def _mutations(source: FakeSource) -> list[dict[str, Any]]:
    return [doc for doc in source.documents if doc["query"].lstrip().startswith("mutation")]


def _issue_creates(source: FakeSource) -> list[dict[str, Any]]:
    return [doc for doc in source.documents if doc["query"] == LINEAR_ISSUE_CREATE_MUTATION]


def _blocks_reply(issue_id: str, *blocker_ids: str) -> dict[str, Any]:
    return {"issue": {"id": issue_id, "inverseRelations": _page(*map(_blocker, blocker_ids))}}


def _relation_reply(relation_id: str, blocker_id: str, blocked_id: str) -> dict[str, Any]:
    relation = {
        "id": relation_id, "type": "blocks", "issue": {"id": blocker_id}, "relatedIssue": {"id": blocked_id},
    }
    return {"issueRelationCreate": {"success": True, "issueRelation": relation}}


def test_created_child_and_create_result_are_frozen_and_validate_fields() -> None:
    child = CreatedLinearChild(
        part_id="part-1",
        linear_id="child-uuid-1",
        identifier="AUT-11",
        branch="Max/AUT-11-Export",
        adopted=False,
    )
    with pytest.raises(FrozenInstanceError):
        child.branch = "other"
    for changes, error in (
        ({"part_id": "1"}, ValueError),
        ({"linear_id": " child-uuid-1"}, ValueError),
        ({"linear_id": ""}, ValueError),
        ({"identifier": "aut-11"}, ValueError),
        ({"branch": "max/aut-12-wrong"}, ValueError),
        ({"adopted": 1}, TypeError),
    ):
        with pytest.raises(error):
            replace(child, **changes)

    ok_result = LinearSplitCreateResult(children=(child,))
    assert ok_result.ok is True
    assert ok_result.relations_added == ()
    assert ok_result.stopped is None
    with pytest.raises(FrozenInstanceError):
        ok_result.stopped = SplitDefect("x", "y")

    stopped = LinearSplitCreateResult(children=(child,), stopped=SplitDefect("stop", "stopped"))
    assert stopped.ok is False
    bad_stopped: Any = "not-a-defect"
    with pytest.raises(TypeError):
        LinearSplitCreateResult(stopped=bad_stopped)


@pytest.mark.parametrize("kwargs", [{}, {"activate": False}], ids=["default", "explicit-false"])
def test_create_inactive_by_default_stops_privately_with_zero_requests(kwargs: dict[str, Any]) -> None:
    _, _, target, proposal, decision, approvals = _create_fixture()
    source = FakeSource()
    client = LinearIntakeClient(source, REPOS)

    result = create_linear_split_children(
        proposal, decision, client=client, target=target, approvals=approvals, **kwargs
    )

    assert result.ok is False
    assert result.children == ()
    assert result.relations_added == ()
    assert result.stopped is not None
    assert (result.stopped.code, result.stopped.field) == ("adapter-inactive", "activate")
    assert source.documents == []


@pytest.mark.parametrize(
    "edge, field",
    [
        (NativeBlockerEdge("part-1", None, "part-9"), "blocked_part_id"),
        (NativeBlockerEdge("part-9", None, "part-2"), "blocker_part_id"),
        (NativeBlockerEdge(None, "aut-5", "part-2"), "blocker_issue_key"),
        (NativeBlockerEdge(None, "AUT-0", "part-2"), "blocker_issue_key"),
        (NativeBlockerEdge("part-2", None, "part-2"), "blocker_edges"),
    ],
)
def test_create_rejects_invalid_blocker_edges_with_zero_requests(edge: NativeBlockerEdge, field: str) -> None:
    _, _, target, proposal, decision, approvals = _create_fixture()
    external = NativeBlockerEdge(None, "AUT-5", "part-1")
    proposal = replace(proposal, blocker_edges=(*proposal.blocker_edges, external, edge))
    source = FakeSource()

    result = create_linear_split_children(
        proposal, decision, client=LinearIntakeClient(source, REPOS), target=target, approvals=approvals, activate=True
    )

    assert source.documents == []
    assert not result.ok and result.children == () and result.relations_added == ()
    assert result.stopped is not None
    code = "self-blocker-edge" if field == "blocker_edges" else "invalid-blocker-edge"
    assert (result.stopped.code, result.stopped.field) == (code, field)
    assert result.stopped.part_id == (None if field == "blocked_part_id" else "part-2")


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"activate": 1},
        {"activate": "true"},
        {"target": object()},
        {"approvals": object()},
    ],
)
def test_create_rejects_wrong_argument_types_with_zero_requests(bad_kwargs: dict[str, Any]) -> None:
    _, _, target, proposal, decision, approvals = _create_fixture()
    source = FakeSource()
    client = LinearIntakeClient(source, REPOS)
    call_kwargs: dict[str, Any] = {
        "client": client,
        "target": target,
        "approvals": approvals,
        "activate": False,
        **bad_kwargs,
    }
    with pytest.raises(TypeError):
        create_linear_split_children(proposal, decision, **call_kwargs)
    assert source.documents == []


def test_create_refuses_untrusted_mismatched_or_stale_decision_before_each_write() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()

    for bad_decision, bad_approvals, expected_code in (
        (decision, replace(approvals, linear_users=frozenset({"linear:other"})), "untrusted-decision-author"),
        (replace(decision, source_issue_id="other-issue"), approvals, "decision-source-mismatch"),
        (replace(decision, plan_comment_id="other-comment"), approvals, "decision-plan-comment-mismatch"),
        (replace(decision, fingerprint="f" * 64), approvals, "decision-fingerprint-mismatch"),
    ):
        fake = FakeSource()
        result = create_linear_split_children(
            proposal,
            bad_decision,
            client=LinearIntakeClient(fake, REPOS),
            target=target,
            approvals=bad_approvals,
            activate=True,
        )
        assert result.ok is False
        assert result.children == ()
        assert result.stopped is not None and result.stopped.code == expected_code
        assert fake.documents == []

    stale_before_first = _changed(source_reply, "issue.updatedAt", "2026-12-29T12:10:00.000Z")
    fake_first = FakeSource({"issues": _page()}, stale_before_first)
    res_first = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_first, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert res_first.ok is False
    assert res_first.children == ()
    assert res_first.stopped is not None and res_first.stopped.code == "source-updated-after-plan"
    assert _mutations(fake_first) == []

    part1_node = _child_node(proposal, 0, issue_id="child-1", identifier="AUT-11", branch="Max/AUT-11-Export")
    edited_between = _changed(source_reply, "issue.description", source_reply["issue"]["description"] + "\nExtra.\n")
    fake_between = FakeSource(
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
        {"issueCreate": {"success": True, "issue": part1_node}},
        edited_between,
    )
    res_between = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_between, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert res_between.ok is False
    assert res_between.stopped is not None and res_between.stopped.code == "stale-proposal"
    assert res_between.children == (
        CreatedLinearChild("part-1", "child-1", "AUT-11", "Max/AUT-11-Export", adopted=False),
    )
    assert len(_mutations(fake_between)) == 1


def test_create_writes_children_in_scope_and_uses_returned_branch_verbatim() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()
    original_fingerprint = proposal.fingerprint
    part1_node = _child_node(proposal, 0, issue_id="child-1", identifier="AUT-11", branch="Max/AUT-11-Export-Model")
    part2_node = _child_node(proposal, 1, issue_id="child-2", identifier="AUT-12", branch="Max/AUT-12-Docs-Guide")

    fake = FakeSource(
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
        {"issueCreate": {"success": True, "issue": part1_node}},
        source_reply,
        scope_reply,
        {"issues": _page(part1_node)},
        {"issueCreate": {"success": True, "issue": part2_node}},
        _blocks_reply("child-2"),
        source_reply,
        _blocks_reply("child-2"),
        _relation_reply("relation-1", "child-1", "child-2"),
    )
    result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )

    assert result.ok is True
    assert result.stopped is None
    assert result.relations_added == ("relation-1",)
    assert proposal.fingerprint == original_fingerprint
    assert result.children == (
        CreatedLinearChild("part-1", "child-1", "AUT-11", "Max/AUT-11-Export-Model", adopted=False),
        CreatedLinearChild("part-2", "child-2", "AUT-12", "Max/AUT-12-Docs-Guide", adopted=False),
    )

    queries = [doc["query"] for doc in fake.documents]
    assert queries == [
        LINEAR_SPLIT_CHILDREN_QUERY,
        LINEAR_SPLIT_SOURCE_QUERY,
        LINEAR_TEAM_SCOPE_QUERY,
        LINEAR_SPLIT_CHILDREN_QUERY,
        LINEAR_ISSUE_CREATE_MUTATION,
        LINEAR_SPLIT_SOURCE_QUERY,
        LINEAR_TEAM_SCOPE_QUERY,
        LINEAR_SPLIT_CHILDREN_QUERY,
        LINEAR_ISSUE_CREATE_MUTATION,
        LINEAR_BLOCKS_QUERY,
        LINEAR_SPLIT_SOURCE_QUERY,
        LINEAR_BLOCKS_QUERY,
        LINEAR_ISSUE_RELATION_CREATE_MUTATION,
    ]
    assert _mutations(fake)[-1]["variables"] == {"issueId": "child-1", "relatedIssueId": "child-2"}
    creates = _issue_creates(fake)
    assert len(creates) == 2
    for idx, (doc, spec) in enumerate(zip(creates, proposal.children, strict=True)):
        expected_marker = child_marker(proposal.binding.issue_id, proposal.fingerprint, spec.part_id)
        assert expected_marker not in spec.body
        sent = doc["variables"]["input"]
        assert sent == {
            "teamId": TEAM_ID,
            "projectId": "project-uuid-1",
            "assigneeId": "user-uuid-1",
            "stateId": "state-backlog",
            "labelIds": ["label-1", "label-2"],
            "title": spec.title,
            "description": f"{spec.body.rstrip(chr(10))}\n\n{expected_marker}\n",
        }


def test_create_allows_unassigned_children_when_project_has_no_taker_filter() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture(
        takers=None, assignee=None, set_assignee=False, labels=()
    )
    part1_node = _child_node(proposal, 0, issue_id="child-1", identifier="AUT-11", branch="max/aut-11-export")
    part2_node = _child_node(proposal, 1, issue_id="child-2", identifier="AUT-12", branch="max/aut-12-docs")
    fake = FakeSource(
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
        {"issueCreate": {"success": True, "issue": part1_node}},
        source_reply,
        scope_reply,
        {"issues": _page(part1_node)},
        {"issueCreate": {"success": True, "issue": part2_node}},
        _blocks_reply("child-2"),
        source_reply,
        _blocks_reply("child-2"),
        _relation_reply("relation-1", "child-1", "child-2"),
    )
    result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert result.ok is True
    assert result.relations_added == ("relation-1",)
    assert [doc["variables"]["input"]["assigneeId"] for doc in _issue_creates(fake)] == [None, None]
    assert [doc["variables"]["input"]["labelIds"] for doc in _issue_creates(fake)] == [[], []]


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"project": {"id": "project-uuid-9"}}, "child-project-out-of-scope"),
        ({"project": {"id": "project-uuid-2"}}, "child-project-mismatch"),
        ({"assignee": {"id": "user-uuid-9"}}, "child-assignee-out-of-scope"),
        ({"team": {"id": "team-uuid-9"}}, "child-team-mismatch"),
        ({"title": "Wrong title"}, "child-title-mismatch"),
        ({"gitBranchName": "max/aut-99-wrong"}, "invalid-child-branch"),
        ({"description": "No marker here"}, "child-marker-missing"),
        (
            {"description": f"<!-- orch-linear-split source={ISSUE_ID} proposal={'f' * 64} part=part-1 -->\n"},
            "child-marker-mismatch",
        ),
    ],
    ids=[
        "project-out-of-scope",
        "project-mismatch",
        "assignee-out-of-scope",
        "team-mismatch",
        "title-mismatch",
        "invalid-branch",
        "marker-missing",
        "marker-mismatch",
    ],
)
def test_returned_issue_out_of_scope_stops_before_next_write(
    overrides: dict[str, Any], expected_code: str
) -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()
    bad_part1 = _child_node(
        proposal, 0, issue_id="child-1", identifier="AUT-11", branch="Max/AUT-11-Export", **overrides
    )
    fake = FakeSource(
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
        {"issueCreate": {"success": True, "issue": bad_part1}},
    )
    result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert result.ok is False
    assert result.children == ()
    assert result.stopped is not None
    assert (result.stopped.code, result.stopped.part_id) == (expected_code, "part-1")
    assert len(_mutations(fake)) == 1


@pytest.mark.parametrize(
    ("target_state", "target_state_type", "live_states", "expected_code"),
    [
        (None, None, None, "missing-target-child-state"),
        ("Done", None, None, "child-state-closed"),
        ("Backlog", "unstarted", None, "child-state-type-mismatch"),
        ("Missing", None, None, "child-state-unresolved"),
    ],
    ids=["unset-state", "closed-live-state", "type-mismatch", "missing-state"],
)
def test_create_rejects_unset_closed_mismatched_or_missing_live_state_unsent(
    target_state: str | None,
    target_state_type: str | None,
    live_states: list[dict[str, str]] | None,
    expected_code: str,
) -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture(
        target_child_state=target_state,
        target_child_state_type=target_state_type,
    )
    if live_states is not None:
        scope_reply["team"]["states"] = _page(*live_states)
    replies: list[Any] = [{"issues": _page()}, source_reply]
    if target_state is not None:
        replies.append(scope_reply)
    fake = FakeSource(*replies)

    result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert result.ok is False
    assert result.children == ()
    assert result.stopped is not None and result.stopped.code == expected_code
    assert _mutations(fake) == []


def test_create_stops_privately_on_unresolved_label_and_write_refused(db: Database) -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()
    missing_label_scope = _changed(scope_reply, "issueLabels", _page())
    fake_label = FakeSource({"issues": _page()}, source_reply, missing_label_scope)
    res_label = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_label, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert res_label.ok is False
    assert res_label.stopped is not None and res_label.stopped.code == "child-labels-unresolved"
    assert _mutations(fake_label) == []

    gated = GatedSource(
        WriteGate(db.connect, shared_config(linear=True)),
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
    )
    res_refused = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(gated, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert res_refused.ok is False
    assert res_refused.children == ()
    assert res_refused.stopped is not None
    assert (res_refused.stopped.code, res_refused.stopped.part_id) == ("write-refused", "part-1")
    assert _mutations(gated) == []


def test_create_unconfirmed_write_reconciles_once_without_retry() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()
    part1_node = _child_node(proposal, 0, issue_id="child-1", identifier="AUT-11", branch="Max/AUT-11-Export")
    part2_node = _child_node(proposal, 1, issue_id="child-2", identifier="AUT-12", branch="Max/AUT-12-Docs")

    fake_unsettled = FakeSource(
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
        TimeoutError("secret-echo-timeout"),
        {"issues": _page()},
    )
    res_unsettled = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_unsettled, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert res_unsettled.ok is False
    assert res_unsettled.children == ()
    assert res_unsettled.stopped is not None
    assert (res_unsettled.stopped.code, res_unsettled.stopped.part_id) == ("write-unconfirmed", "part-1")
    assert "secret-echo-timeout" not in res_unsettled.stopped.message
    assert len(_mutations(fake_unsettled)) == 1

    fake_settled = FakeSource(
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
        TimeoutError("secret-echo-timeout"),
        {"issues": _page(part1_node)},
        source_reply,
        scope_reply,
        {"issues": _page(part1_node)},
        {"issueCreate": {"success": True, "issue": part2_node}},
        _blocks_reply("child-2"),
        source_reply,
        _blocks_reply("child-2"),
        _relation_reply("relation-1", "child-1", "child-2"),
    )
    res_settled = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_settled, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert res_settled.ok is True
    assert res_settled.stopped is None
    assert res_settled.children == (
        CreatedLinearChild("part-1", "child-1", "AUT-11", "Max/AUT-11-Export", adopted=True),
        CreatedLinearChild("part-2", "child-2", "AUT-12", "Max/AUT-12-Docs", adopted=False),
    )
    assert res_settled.relations_added == ("relation-1",)
    assert len(_issue_creates(fake_settled)) == 2
    assert len(_mutations(fake_settled)) == 3

    drifted_part1 = _child_node(proposal, 0, issue_id="child-99", identifier="AUT-11", branch="Max/AUT-11-Export")
    fake_drift = FakeSource(
        {"issues": _page()},
        source_reply,
        scope_reply,
        {"issues": _page()},
        {"issueCreate": {"success": True, "issue": part1_node}},
        source_reply,
        scope_reply,
        {"issues": _page(part1_node)},
        TimeoutError("secret-echo-2"),
        {"issues": _page(drifted_part1, part2_node)},
    )
    res_drift = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_drift, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert res_drift.ok is False
    assert res_drift.stopped is not None and res_drift.stopped.code == "reconcile-drift"
    assert res_drift.children == (
        CreatedLinearChild("part-1", "child-1", "AUT-11", "Max/AUT-11-Export", adopted=False),
    )
    assert len(_mutations(fake_drift)) == 2


def test_create_turns_read_exceptions_into_secret_safe_stops_and_propagates_base_exceptions() -> None:
    source_reply, _, target, proposal, decision, approvals = _create_fixture()
    for replies, expected_code in (
        ([RuntimeError("secret-echo-children")], "reconcile-read-failed"),
        ([{"issues": _page()}, RuntimeError("secret-echo-source")], "source-read-failed"),
        ([{"issues": _page()}, source_reply, RuntimeError("secret-echo-scope")], "team-scope-read-failed"),
    ):
        fake = FakeSource(*replies)
        result = create_linear_split_children(
            proposal,
            decision,
            client=LinearIntakeClient(fake, REPOS),
            target=target,
            approvals=approvals,
            activate=True,
        )
        assert result.ok is False
        assert result.stopped is not None
        assert result.stopped.code == expected_code
        assert "secret-echo" not in result.stopped.message
        assert _mutations(fake) == []

    with pytest.raises(KeyboardInterrupt):
        create_linear_split_children(
            proposal,
            decision,
            client=LinearIntakeClient(FakeSource(KeyboardInterrupt()), REPOS),
            target=target,
            approvals=approvals,
            activate=True,
        )


def test_reconcile_adopts_existing_children_before_retry() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()
    part1_node = _child_node(proposal, 0, issue_id="child-1", identifier="AUT-11", branch="Max/AUT-11-Export")
    part2_node = _child_node(proposal, 1, issue_id="child-2", identifier="AUT-12", branch="Max/AUT-12-Docs")
    quoted_prefix = child_marker_prefix(proposal.binding.issue_id)
    prose_mention = {
        **copy.deepcopy(part1_node),
        "id": "unrelated-1",
        "identifier": "AUT-99",
        "title": "Unrelated docs",
        "description": f"Notes:\n```\n{quoted_prefix}proposal={proposal.fingerprint} part=part-1 -->\n```\nInline `{quoted_prefix}`.\n",
    }

    fake_retry = FakeSource(
        {"issues": _page(prose_mention, part1_node)},
        source_reply,
        scope_reply,
        {"issues": _page(prose_mention, part1_node)},
        {"issueCreate": {"success": True, "issue": part2_node}},
        _blocks_reply("child-2"),
        source_reply,
        _blocks_reply("child-2"),
        _relation_reply("relation-1", "child-1", "child-2"),
    )
    first_result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_retry, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert first_result.ok is True
    assert first_result.stopped is None
    assert first_result.children == (
        CreatedLinearChild("part-1", "child-1", "AUT-11", "Max/AUT-11-Export", adopted=True),
        CreatedLinearChild("part-2", "child-2", "AUT-12", "Max/AUT-12-Docs", adopted=False),
    )
    assert first_result.relations_added == ("relation-1",)
    creates = _issue_creates(fake_retry)
    assert len(creates) == 1
    assert len(_mutations(fake_retry)) == 2
    assert creates[0]["variables"]["input"]["title"] == proposal.children[1].title

    fake_complete = FakeSource({"issues": _page(part2_node, part1_node)}, _blocks_reply("child-2", "child-1"))
    second_result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(fake_complete, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert second_result.ok is True
    assert second_result.stopped is None
    assert second_result.children == (
        CreatedLinearChild("part-1", "child-1", "AUT-11", "Max/AUT-11-Export", adopted=True),
        CreatedLinearChild("part-2", "child-2", "AUT-12", "Max/AUT-12-Docs", adopted=True),
    )
    assert second_result.relations_added == ()
    assert [doc["query"] for doc in fake_complete.documents] == [LINEAR_SPLIT_CHILDREN_QUERY, LINEAR_BLOCKS_QUERY]
    assert _mutations(fake_complete) == []

    m1 = child_marker(proposal.binding.issue_id, proposal.fingerprint, "part-1")
    m2 = child_marker(proposal.binding.issue_id, proposal.fingerprint, "part-2")
    for bad_nodes, expected_code in (
        (
            [part1_node, _child_node(proposal, 0, issue_id="child-1b", identifier="AUT-13", branch="max/aut-13-dup")],
            "reconcile-duplicate-child",
        ),
        (
            [
                _child_node(
                    proposal,
                    0,
                    issue_id="child-old",
                    identifier="AUT-14",
                    branch="max/aut-14-old",
                    marker=child_marker(proposal.binding.issue_id, "f" * 64, "part-1"),
                )
            ],
            "reconcile-foreign-fingerprint",
        ),
        (
            [
                _child_node(
                    proposal,
                    0,
                    issue_id="child-extra",
                    identifier="AUT-15",
                    branch="max/aut-15-extra",
                    marker=child_marker(proposal.binding.issue_id, proposal.fingerprint, "part-9"),
                )
            ],
            "reconcile-unknown-part",
        ),
        (
            [
                _child_node(
                    proposal,
                    0,
                    issue_id="child-bad-marker",
                    identifier="AUT-16",
                    branch="max/aut-16-bad",
                    description=f"<!-- orch-linear-split source={proposal.binding.issue_id} broken -->\n",
                )
            ],
            "reconcile-malformed-marker",
        ),
        (
            [
                _child_node(
                    proposal,
                    0,
                    issue_id="child-two-markers",
                    identifier="AUT-17",
                    branch="max/aut-17-two",
                    description=f"{m1}\n{m2}\n",
                )
            ],
            "reconcile-ambiguous-marker",
        ),
        (
            [
                _child_node(
                    proposal,
                    0,
                    issue_id="child-bad-scope",
                    identifier="AUT-18",
                    branch="max/aut-18-scope",
                    project={"id": "project-uuid-9"},
                )
            ],
            "child-project-out-of-scope",
        ),
        (
            [
                _child_node(
                    proposal,
                    0,
                    issue_id="child-null-desc",
                    identifier="AUT-19",
                    branch="max/aut-19-null",
                    description=None,
                )
            ],
            "reconcile-malformed-child",
        ),
    ):
        fake_bad = FakeSource({"issues": _page(*bad_nodes)})
        bad_result = create_linear_split_children(
            proposal,
            decision,
            client=LinearIntakeClient(fake_bad, REPOS),
            target=target,
            approvals=approvals,
            activate=True,
        )
        assert bad_result.ok is False
        assert bad_result.children == ()
        assert bad_result.stopped is not None and bad_result.stopped.code == expected_code
        assert _mutations(fake_bad) == []


def _stored_blocks(relations: list[list[str]], variables: dict[str, Any]) -> dict[str, Any]:
    issue_id = variables["issue"]
    return {"data": _blocks_reply(issue_id, *(blocker for blocker, blocked in relations if blocked == issue_id))}


def _store_relation(relations: list[list[str]], variables: dict[str, Any]) -> dict[str, Any]:
    edge = [variables["issueId"], variables["relatedIssueId"]]
    if edge in relations:
        return {"data": None, "errors": [{"message": "relation already exists"}]}
    relations.append(edge)
    return {"data": _relation_reply(f"relation-{len(relations)}", *edge)}


class _SharedLinearSplitStore:
    def __init__(
        self,
        source_reply: dict[str, Any],
        scope_reply: dict[str, Any],
        *,
        on_after_store: Callable[[str, dict[str, Any]], None] | None = None,
        on_before_store: Callable[[str], None] | None = None,
        on_before_query: Callable[[str], None] | None = None,
        on_after_children_query: Callable[[dict[str, Any]], None] | None = None,
        unconfirm_parts: set[str] | None = None,
        refuse_once_parts: set[str] | None = None,
        external_issue: Any = None,
        unconfirm_relations: bool = False,
    ) -> None:
        self.source_reply = source_reply
        self.scope_reply = scope_reply
        self.on_after_store = on_after_store
        self.on_before_store = on_before_store
        self.on_before_query = on_before_query
        self.on_after_children_query = on_after_children_query
        self.unconfirm_parts = set() if unconfirm_parts is None else set(unconfirm_parts)
        self.refuse_once_parts = set() if refuse_once_parts is None else set(refuse_once_parts)
        self.external_issue = external_issue
        self.unconfirm_relations = unconfirm_relations
        self.queries: list[str] = []
        self.relations: list[list[str]] = []
        self.issues: list[dict[str, Any]] = []
        self.created_parts: list[str] = []
        self._next_number = 10
        self._lock = threading.Lock()

    def _linear_request(self, document: dict[str, Any]) -> Any:
        query = document["query"]
        self.queries.append(query)
        if self.on_before_query is not None:
            self.on_before_query(query)
        if query == LINEAR_SPLIT_CHILDREN_QUERY:
            with self._lock:
                snapshot = list(self.issues)
            reply = {"data": {"issues": _page(*snapshot)}}
            if self.on_after_children_query is not None:
                self.on_after_children_query(reply)
            return reply
        if query == LINEAR_SPLIT_SOURCE_QUERY:
            return {"data": self.source_reply}
        if query == LINEAR_TEAM_SCOPE_QUERY:
            return {"data": self.scope_reply}
        if query == LINEAR_ISSUE_CREATE_MUTATION:
            sent = document["variables"]["input"]
            markers, _ = find_child_markers(sent["description"])
            part_id = markers[0].part_id
            if self.on_before_store is not None:
                self.on_before_store(part_id)
            with self._lock:
                if part_id in self.refuse_once_parts:
                    self.refuse_once_parts.remove(part_id)
                    raise ForeignTicketError(f"refused-{part_id}")
                number = self._next_number
                self._next_number += 1
                node = {
                    "id": f"child-{number}",
                    "identifier": f"AUT-{number}",
                    "title": sent["title"],
                    "description": sent["description"],
                    "project": {"id": sent["projectId"]},
                    "team": {"id": sent["teamId"]},
                    "assignee": None if sent["assigneeId"] is None else {"id": sent["assigneeId"]},
                    "gitBranchName": f"Max/AUT-{number}-{part_id}",
                }
                self.issues.append(node)
                self.created_parts.append(part_id)
                should_unconfirm = part_id in self.unconfirm_parts
                if should_unconfirm:
                    self.unconfirm_parts.remove(part_id)
            if self.on_after_store is not None:
                self.on_after_store(part_id, node)
            if should_unconfirm:
                raise TimeoutError(f"delayed-timeout-{part_id}")
            return {"data": {"issueCreate": {"success": True, "issue": node}}}
        if query == LINEAR_ISSUE_ID_QUERY:
            if isinstance(self.external_issue, _RawReply):
                return self.external_issue.document
            return {"data": {"issue": self.external_issue}}
        if query == LINEAR_BLOCKS_QUERY:
            with self._lock:
                return _stored_blocks(self.relations, document["variables"])
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
            with self._lock:
                reply = _store_relation(self.relations, document["variables"])
            if self.unconfirm_relations:
                raise TimeoutError("secret-echo-relation")
            return reply
        raise AssertionError(f"unexpected query: {query}")


def test_reconcile_adopts_children_created_by_overlapping_calls() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()
    retry_results: list[LinearSplitCreateResult] = []
    ran_retry = False

    def run_retry_while_part1_response_delayed(part_id: str, _node: dict[str, Any]) -> None:
        nonlocal ran_retry
        if part_id == "part-1" and not ran_retry:
            ran_retry = True
            retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )

    store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_after_store=run_retry_while_part1_response_delayed,
    )
    original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(retry_results) == 1
    retry = retry_results[0]

    assert store.created_parts == ["part-1", "part-2"]
    assert retry.ok is True
    assert retry.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=True),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=False),
    )
    assert original.ok is True
    assert original.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=False),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=True),
    )

    followup = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert store.created_parts == ["part-1", "part-2"]
    assert followup.ok is True
    assert followup.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=True),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=True),
    )

    scope_retry_results: list[LinearSplitCreateResult] = []
    ran_scope_retry = False

    def run_retry_during_scope_read(query: str) -> None:
        nonlocal ran_scope_retry
        if query == LINEAR_TEAM_SCOPE_QUERY and not ran_scope_retry:
            ran_scope_retry = True
            scope_retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(scope_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )

    scope_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_before_query=run_retry_during_scope_read,
    )
    scope_original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(scope_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(scope_retry_results) == 1
    assert scope_store.created_parts == ["part-1", "part-2"]
    assert scope_original.ok is True
    assert scope_original.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=True),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=True),
    )

    timeout_retry_results: list[LinearSplitCreateResult] = []
    ran_timeout_retry = False

    def run_retry_before_timeout_settles(part_id: str, _node: dict[str, Any]) -> None:
        nonlocal ran_timeout_retry
        if part_id == "part-1" and not ran_timeout_retry:
            ran_timeout_retry = True
            timeout_retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(timeout_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )

    timeout_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_after_store=run_retry_before_timeout_settles,
        unconfirm_parts={"part-1"},
    )
    timeout_original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(timeout_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(timeout_retry_results) == 1
    assert timeout_store.created_parts == ["part-1", "part-2"]
    assert timeout_store.relations == [["child-10", "child-11"]]
    assert timeout_original.ok is True
    assert timeout_original.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=True),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=True),
    )

    def mutate_part1_after_store(part_id: str, _node: dict[str, Any]) -> None:
        if part_id == "part-1":
            drift_store.issues[0] = {**drift_store.issues[0], "id": "child-mutated"}

    drift_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_after_store=mutate_part1_after_store,
    )
    drift_result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(drift_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert drift_store.created_parts == ["part-1"]
    assert drift_result.ok is False
    assert drift_result.stopped is not None and drift_result.stopped.code == "reconcile-drift"
    assert drift_result.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=False),
    )


def test_delayed_lookup_and_concurrent_writers_do_not_duplicate_parts() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()

    delayed_retry_results: list[LinearSplitCreateResult] = []
    ran_delayed_retry = False

    def run_retry_before_returning_part1_only_lookup(reply: dict[str, Any]) -> None:
        nonlocal ran_delayed_retry
        nodes = reply["data"]["issues"]["nodes"]
        if not ran_delayed_retry and [node["identifier"] for node in nodes] == ["AUT-10"]:
            ran_delayed_retry = True
            delayed_retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(delayed_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )

    delayed_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_after_children_query=run_retry_before_returning_part1_only_lookup,
    )
    delayed_original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(delayed_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(delayed_retry_results) == 1
    delayed_retry = delayed_retry_results[0]
    assert delayed_store.created_parts == ["part-1", "part-2"]
    assert delayed_store.relations == [["child-10", "child-11"]]
    assert delayed_retry.ok is True
    assert delayed_retry.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=True),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=False),
    )
    assert delayed_original.ok is True
    assert delayed_original.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=False),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=True),
    )
    delayed_followup = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(delayed_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert delayed_store.created_parts == ["part-1", "part-2"]
    assert delayed_followup.ok is True
    assert delayed_followup.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=True),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=True),
    )

    inflight_retry_results: list[LinearSplitCreateResult] = []
    ran_inflight_retry = False

    def run_retry_while_part2_create_in_flight(part_id: str) -> None:
        nonlocal ran_inflight_retry
        if part_id == "part-2" and not ran_inflight_retry:
            ran_inflight_retry = True
            inflight_retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(inflight_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )

    inflight_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_before_store=run_retry_while_part2_create_in_flight,
    )
    inflight_original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(inflight_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(inflight_retry_results) == 1
    assert inflight_store.created_parts == ["part-1", "part-2"]
    assert inflight_retry_results[0].ok is False
    assert inflight_retry_results[0].stopped is not None
    assert (inflight_retry_results[0].stopped.code, inflight_retry_results[0].stopped.part_id) == (
        "concurrent-child-create",
        "part-2",
    )
    assert inflight_retry_results[0].children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=True),
    )
    assert inflight_original.ok is True
    assert inflight_original.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=False),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=False),
    )

    captured = threading.Event()
    release = threading.Event()
    threaded_paused = False
    threaded_lock = threading.Lock()

    def pause_first_part1_only_lookup(reply: dict[str, Any]) -> None:
        nonlocal threaded_paused
        nodes = reply["data"]["issues"]["nodes"]
        if [node["identifier"] for node in nodes] != ["AUT-10"]:
            return
        with threaded_lock:
            if threaded_paused:
                return
            threaded_paused = True
        captured.set()
        assert release.wait(timeout=5.0)

    threaded_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_after_children_query=pause_first_part1_only_lookup,
    )
    threaded_original_holder: list[LinearSplitCreateResult] = []

    def run_threaded_original() -> None:
        threaded_original_holder.append(
            create_linear_split_children(
                proposal,
                decision,
                client=LinearIntakeClient(threaded_store, REPOS),
                target=target,
                approvals=approvals,
                activate=True,
            )
        )

    worker = threading.Thread(target=run_threaded_original)
    worker.start()
    try:
        assert captured.wait(timeout=5.0)
        threaded_retry = create_linear_split_children(
            proposal,
            decision,
            client=LinearIntakeClient(threaded_store, REPOS),
            target=target,
            approvals=approvals,
            activate=True,
        )
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert len(threaded_original_holder) == 1
    assert threaded_store.created_parts == ["part-1", "part-2"]
    assert threaded_store.relations == [["child-10", "child-11"]]
    assert threaded_retry.ok is True
    assert threaded_original_holder[0].ok is True
    assert threaded_original_holder[0].children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=False),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=True),
    )

    barrier_store = _SharedLinearSplitStore(source_reply, scope_reply)
    barrier_store.issues.append(
        _child_node(proposal, 0, issue_id="child-10", identifier="AUT-10", branch="Max/AUT-10-part-1")
    )
    barrier_store.created_parts.append("part-1")
    barrier_store._next_number = 11
    part2_lookup_barrier = threading.Barrier(2, timeout=5.0)
    queries_by_thread: dict[int, int] = {}
    pre_create_lock = threading.Lock()

    def sync_part2_pre_create_lookups(reply: dict[str, Any]) -> None:
        if [node["identifier"] for node in reply["data"]["issues"]["nodes"]] != ["AUT-10"]:
            return
        tid = threading.get_ident()
        with pre_create_lock:
            count = queries_by_thread.get(tid, 0) + 1
            queries_by_thread[tid] = count
        if count == 2:
            part2_lookup_barrier.wait()

    barrier_store.on_after_children_query = sync_part2_pre_create_lookups
    race_results: list[LinearSplitCreateResult] = []
    race_results_lock = threading.Lock()

    def run_racer() -> None:
        res = create_linear_split_children(
            proposal,
            decision,
            client=LinearIntakeClient(barrier_store, REPOS),
            target=target,
            approvals=approvals,
            activate=True,
        )
        with race_results_lock:
            race_results.append(res)

    racers = [threading.Thread(target=run_racer), threading.Thread(target=run_racer)]
    for t in racers:
        t.start()
    for t in racers:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert len(race_results) == 2
    assert barrier_store.created_parts == ["part-1", "part-2"]
    assert barrier_store.relations == [["child-10", "child-11"]]
    assert any(res.ok for res in race_results)
    for res in race_results:
        if not res.ok:
            assert res.stopped is not None and res.stopped.code == "concurrent-child-create"
    barrier_followup = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(barrier_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert barrier_followup.ok is True
    assert barrier_store.created_parts == ["part-1", "part-2"]

    refused_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        refuse_once_parts={"part-2"},
    )
    refused_first = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(refused_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert refused_first.ok is False
    assert refused_first.stopped is not None and refused_first.stopped.code == "write-refused"
    refused_retry = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(refused_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert refused_retry.ok is True
    assert refused_store.created_parts == ["part-1", "part-2"]

    stale_refused_retry_results: list[LinearSplitCreateResult] = []
    ran_stale_refused_retry = False

    def run_refused_retry_during_part2_lookup(reply: dict[str, Any]) -> None:
        nonlocal ran_stale_refused_retry
        nodes = reply["data"]["issues"]["nodes"]
        if not ran_stale_refused_retry and [node["identifier"] for node in nodes] == ["AUT-10"]:
            ran_stale_refused_retry = True
            stale_refused_retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(stale_refused_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )

    stale_refused_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_after_children_query=run_refused_retry_during_part2_lookup,
        refuse_once_parts={"part-2"},
    )
    stale_refused_original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(stale_refused_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(stale_refused_retry_results) == 1
    assert stale_refused_retry_results[0].ok is False
    assert stale_refused_retry_results[0].stopped is not None
    assert stale_refused_retry_results[0].stopped.code == "write-refused"
    assert stale_refused_original.ok is True
    assert stale_refused_store.created_parts == ["part-1", "part-2"]
    assert stale_refused_original.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=False),
        CreatedLinearChild("part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", adopted=False),
    )

    other_source_reply = _changed(
        _changed(source_reply, "issue.id", "issue-uuid-2"), "comment.issue.id", "issue-uuid-2"
    )
    other_snapshot, other_plan = LinearIntakeClient(FakeSource(other_source_reply), REPOS).linear_split_source(
        "issue-uuid-2", COMMENT_ID
    )
    other_preview = preview_linear_split(other_snapshot, other_plan, target)
    assert other_preview.ok and other_preview.proposal is not None
    other_proposal = other_preview.proposal
    other_decision = replace(
        decision,
        source_issue_id=other_proposal.binding.issue_id,
        fingerprint=other_proposal.fingerprint,
    )
    other_store = _SharedLinearSplitStore(other_source_reply, scope_reply)
    other_results: list[LinearSplitCreateResult] = []
    ran_other = False

    def run_other_source_during_part1_create(part_id: str) -> None:
        nonlocal ran_other
        if part_id == "part-1" and not ran_other:
            ran_other = True
            other_results.append(
                create_linear_split_children(
                    other_proposal,
                    other_decision,
                    client=LinearIntakeClient(other_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )

    independent_store = _SharedLinearSplitStore(
        source_reply,
        scope_reply,
        on_before_store=run_other_source_during_part1_create,
    )
    independent_result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(independent_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(other_results) == 1
    assert other_results[0].ok is True
    assert other_store.created_parts == ["part-1", "part-2"]
    assert independent_result.ok is True
    assert independent_store.created_parts == ["part-1", "part-2"]


class _JsonFileLinearSplitStore:
    def __init__(
        self,
        store_path: Path,
        *,
        pause_on_children_identifiers: list[str] | None = None,
        pause_hit: int = 1,
        pause_on_before_store_part: str | None = None,
        pause_on_before_relation: bool = False,
        ready_path: Path | None = None,
        release_path: Path | None = None,
    ) -> None:
        self.store_path = store_path
        self.lock_path = store_path.with_suffix(store_path.suffix + ".lock")
        self.pause_on_children_identifiers = pause_on_children_identifiers
        self.pause_hit = pause_hit
        self.pause_on_before_store_part = pause_on_before_store_part
        self.pause_on_before_relation = pause_on_before_relation
        self.ready_path = ready_path
        self.release_path = release_path
        self._children_hits = 0
        self._paused_before_store = False

    def _read_store(self) -> dict[str, Any]:
        with open(self.lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                return json.loads(self.store_path.read_text(encoding="utf-8"))
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _pause(self) -> None:
        assert self.ready_path is not None and self.release_path is not None
        self.ready_path.write_text("ready\n", encoding="utf-8")
        deadline = time.monotonic() + 10.0
        while not self.release_path.exists():
            if time.monotonic() > deadline:
                raise TimeoutError("timed out waiting for two-process release signal")
            time.sleep(0.01)

    def _linear_request(self, document: dict[str, Any]) -> Any:
        query = document["query"]
        if query == LINEAR_SPLIT_CHILDREN_QUERY:
            data = self._read_store()
            reply = {"data": {"issues": _page(*data["issues"])}}
            ids = [node["identifier"] for node in reply["data"]["issues"]["nodes"]]
            if self.pause_on_children_identifiers is not None and ids == self.pause_on_children_identifiers:
                self._children_hits += 1
                if self._children_hits == self.pause_hit:
                    self._pause()
            return reply
        if query == LINEAR_SPLIT_SOURCE_QUERY:
            return {"data": self._read_store()["source_reply"]}
        if query == LINEAR_TEAM_SCOPE_QUERY:
            return {"data": self._read_store()["scope_reply"]}
        if query == LINEAR_ISSUE_CREATE_MUTATION:
            sent = document["variables"]["input"]
            markers, _ = find_child_markers(sent["description"])
            part_id = markers[0].part_id
            if self.pause_on_before_store_part == part_id and not self._paused_before_store:
                self._paused_before_store = True
                self._pause()
            with open(self.lock_path, "a+", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    data = json.loads(self.store_path.read_text(encoding="utf-8"))
                    number = int(data["next_number"])
                    data["next_number"] = number + 1
                    node = {
                        "id": f"child-{number}",
                        "identifier": f"AUT-{number}",
                        "title": sent["title"],
                        "description": sent["description"],
                        "project": {"id": sent["projectId"]},
                        "team": {"id": sent["teamId"]},
                        "assignee": None if sent["assigneeId"] is None else {"id": sent["assigneeId"]},
                        "gitBranchName": f"Max/AUT-{number}-{part_id}",
                    }
                    data["issues"].append(node)
                    data["created_parts"].append(part_id)
                    self.store_path.write_text(json.dumps(data), encoding="utf-8")
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            return {"data": {"issueCreate": {"success": True, "issue": node}}}
        if query == LINEAR_BLOCKS_QUERY:
            return _stored_blocks(self._read_store().get("relations", []), document["variables"])
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
            if self.pause_on_before_relation:
                self._pause()
            with open(self.lock_path, "a+", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    data = json.loads(self.store_path.read_text(encoding="utf-8"))
                    data["relation_attempts"] = data.get("relation_attempts", 0) + 1
                    reply = _store_relation(data.setdefault("relations", []), document["variables"])
                    self.store_path.write_text(json.dumps(data), encoding="utf-8")
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            return reply
        raise AssertionError(f"unexpected query: {query}")


def _run_two_process_worker(config_path: str) -> None:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    _, _, target, proposal, decision, approvals = _create_fixture()
    store = _JsonFileLinearSplitStore(
        Path(cfg["store_path"]),
        pause_on_children_identifiers=cfg.get("pause_on_children_identifiers"),
        pause_hit=cfg.get("pause_hit", 1),
        pause_on_before_store_part=cfg.get("pause_on_before_store_part"),
        pause_on_before_relation=cfg.get("pause_on_before_relation", False),
        ready_path=Path(cfg["ready_path"]) if cfg.get("ready_path") else None,
        release_path=Path(cfg["release_path"]) if cfg.get("release_path") else None,
    )
    result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    payload = {
        "ok": result.ok,
        "stopped_code": None if result.stopped is None else result.stopped.code,
        "stopped_part_id": None if result.stopped is None else result.stopped.part_id,
        "children": [
            [child.part_id, child.linear_id, child.identifier, child.branch, child.adopted]
            for child in result.children
        ],
        "relations_added": list(result.relations_added),
    }
    Path(cfg["result_path"]).write_text(json.dumps(payload), encoding="utf-8")


def _wait_for_path(path: Path, proc: subprocess.Popen[str], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise AssertionError(f"worker exited early ({proc.returncode}): stdout={out!r} stderr={err!r}")
        if time.monotonic() > deadline:
            proc.kill()
            out, err = proc.communicate()
            raise AssertionError(f"timed out waiting for {path}: stdout={out!r} stderr={err!r}")
        time.sleep(0.01)


def test_two_process_delayed_lookup_and_inflight_do_not_duplicate_parts(tmp_path: Path) -> None:
    source_reply, scope_reply, _, proposal, _, _ = _create_fixture()
    repo_root = Path(__file__).resolve().parents[1]
    shared_tmp = tmp_path / "shared-tmp"
    shared_tmp.mkdir()
    worker_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"ORCH_STATE_DIR", "ORCH_DB", "TMPDIR", "TMP", "TEMP"}
    }
    worker_env["TMPDIR"] = str(shared_tmp)
    worker_env["TMP"] = str(shared_tmp)
    worker_env["TEMP"] = str(shared_tmp)
    existing_pythonpath = worker_env.get("PYTHONPATH", "")
    worker_env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(repo_root)

    def spawn_worker(cfg: dict[str, Any], name: str) -> subprocess.Popen[str]:
        cfg_path = tmp_path / f"{name}.config.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; from tests.test_linear_split_create import _run_two_process_worker; "
                "_run_two_process_worker(sys.argv[1])",
                str(cfg_path),
            ],
            cwd=str(repo_root),
            env=worker_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def run_worker(cfg: dict[str, Any], name: str) -> dict[str, Any]:
        proc = spawn_worker(cfg, name)
        out, err = proc.communicate(timeout=15.0)
        assert proc.returncode == 0, f"{name} failed ({proc.returncode}): stdout={out!r} stderr={err!r}"
        return json.loads(Path(cfg["result_path"]).read_text(encoding="utf-8"))

    # Case 1 (f-1): Process A captures [AUT-10], Process B adopts AUT-10 and creates AUT-11,
    # then A receives the captured reply and must adopt AUT-11 instead of creating AUT-12.
    part1_node = _child_node(proposal, 0, issue_id="child-10", identifier="AUT-10", branch="Max/AUT-10-part-1")
    store_path = tmp_path / "delayed-store.json"
    store_path.write_text(
        json.dumps(
            {
                "source_reply": source_reply,
                "scope_reply": scope_reply,
                "issues": [part1_node],
                "created_parts": ["part-1"],
                "next_number": 11,
            }
        ),
        encoding="utf-8",
    )
    ready_a = tmp_path / "a.ready"
    release_a = tmp_path / "a.release"
    result_a_path = tmp_path / "a.result.json"
    proc_a = spawn_worker(
        {
            "store_path": str(store_path),
            "result_path": str(result_a_path),
            "pause_on_children_identifiers": ["AUT-10"],
            "pause_hit": 2,
            "ready_path": str(ready_a),
            "release_path": str(release_a),
        },
        "delayed-a",
    )
    try:
        _wait_for_path(ready_a, proc_a)
        result_b = run_worker(
            {"store_path": str(store_path), "result_path": str(tmp_path / "b.result.json")},
            "delayed-b",
        )
    finally:
        release_a.write_text("go\n", encoding="utf-8")
        out_a, err_a = proc_a.communicate(timeout=15.0)
    assert proc_a.returncode == 0, f"delayed-a failed ({proc_a.returncode}): stdout={out_a!r} stderr={err_a!r}"
    result_a = json.loads(result_a_path.read_text(encoding="utf-8"))
    store_after = json.loads(store_path.read_text(encoding="utf-8"))
    assert store_after["created_parts"] == ["part-1", "part-2"]
    assert [node["identifier"] for node in store_after["issues"]] == ["AUT-10", "AUT-11"]
    assert store_after["relations"] == [["child-10", "child-11"]]
    assert result_b == {
        "ok": True,
        "stopped_code": None,
        "stopped_part_id": None,
        "children": [
            ["part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", True],
            ["part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", False],
        ],
        "relations_added": ["relation-1"],
    }
    assert result_a == {
        "ok": True,
        "stopped_code": None,
        "stopped_part_id": None,
        "children": [
            ["part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", True],
            ["part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", True],
        ],
        "relations_added": [],
    }
    result_followup = run_worker(
        {"store_path": str(store_path), "result_path": str(tmp_path / "c.result.json")},
        "delayed-followup",
    )
    assert result_followup["ok"] is True
    assert result_followup["stopped_code"] is None

    # Case 2: Process B arrives while Process A is in-flight creating part-2 across processes.
    inflight_store_path = tmp_path / "inflight-store.json"
    inflight_store_path.write_text(
        json.dumps(
            {
                "source_reply": source_reply,
                "scope_reply": scope_reply,
                "issues": [part1_node],
                "created_parts": ["part-1"],
                "next_number": 11,
            }
        ),
        encoding="utf-8",
    )
    ready_inf = tmp_path / "inf.ready"
    release_inf = tmp_path / "inf.release"
    result_inf_a_path = tmp_path / "inf-a.result.json"
    proc_inf_a = spawn_worker(
        {
            "store_path": str(inflight_store_path),
            "result_path": str(result_inf_a_path),
            "pause_on_before_store_part": "part-2",
            "ready_path": str(ready_inf),
            "release_path": str(release_inf),
        },
        "inflight-a",
    )
    try:
        _wait_for_path(ready_inf, proc_inf_a)
        result_inf_b = run_worker(
            {"store_path": str(inflight_store_path), "result_path": str(tmp_path / "inf-b.result.json")},
            "inflight-b",
        )
    finally:
        release_inf.write_text("go\n", encoding="utf-8")
        out_ia, err_ia = proc_inf_a.communicate(timeout=15.0)
    assert proc_inf_a.returncode == 0, f"inflight-a failed ({proc_inf_a.returncode}): stdout={out_ia!r} stderr={err_ia!r}"
    result_inf_a = json.loads(result_inf_a_path.read_text(encoding="utf-8"))
    inflight_after = json.loads(inflight_store_path.read_text(encoding="utf-8"))
    assert inflight_after["created_parts"] == ["part-1", "part-2"]
    assert inflight_after["relations"] == [["child-10", "child-11"]]
    assert result_inf_b["ok"] is False
    assert (result_inf_b["stopped_code"], result_inf_b["stopped_part_id"]) == ("concurrent-child-create", "part-2")
    assert result_inf_a["ok"] is True

    # Case 3: SIGKILL crash while holding in-flight lock releases lock cleanly for the next process.
    crash_store_path = tmp_path / "crash-store.json"
    crash_store_path.write_text(
        json.dumps(
            {
                "source_reply": source_reply,
                "scope_reply": scope_reply,
                "issues": [part1_node],
                "created_parts": ["part-1"],
                "next_number": 11,
            }
        ),
        encoding="utf-8",
    )
    ready_crash = tmp_path / "crash.ready"
    release_crash = tmp_path / "crash.release"
    proc_crash = spawn_worker(
        {
            "store_path": str(crash_store_path),
            "result_path": str(tmp_path / "crash-a.result.json"),
            "pause_on_before_store_part": "part-2",
            "ready_path": str(ready_crash),
            "release_path": str(release_crash),
        },
        "crash-a",
    )
    _wait_for_path(ready_crash, proc_crash)
    os.kill(proc_crash.pid, signal.SIGKILL)
    proc_crash.wait(timeout=10.0)
    result_after_crash = run_worker(
        {"store_path": str(crash_store_path), "result_path": str(tmp_path / "crash-b.result.json")},
        "crash-b",
    )
    assert result_after_crash["ok"] is True
    assert json.loads(crash_store_path.read_text(encoding="utf-8"))["created_parts"] == ["part-1", "part-2"]

    # Case 4: Process B arrives while Process A is in-flight adding the part-1 -> part-2 blocker.
    part2_node = _child_node(proposal, 1, issue_id="child-11", identifier="AUT-11", branch="Max/AUT-11-part-2")
    edge_store_path = tmp_path / "edge-store.json"
    edge_store_path.write_text(
        json.dumps(
            {
                "source_reply": source_reply,
                "scope_reply": scope_reply,
                "issues": [part1_node, part2_node],
                "created_parts": ["part-1", "part-2"],
                "next_number": 12,
            }
        ),
        encoding="utf-8",
    )
    ready_edge = tmp_path / "edge.ready"
    release_edge = tmp_path / "edge.release"
    result_edge_a_path = tmp_path / "edge-a.result.json"
    proc_edge_a = spawn_worker(
        {
            "store_path": str(edge_store_path),
            "result_path": str(result_edge_a_path),
            "pause_on_before_relation": True,
            "ready_path": str(ready_edge),
            "release_path": str(release_edge),
        },
        "edge-a",
    )
    try:
        _wait_for_path(ready_edge, proc_edge_a)
        result_edge_b = run_worker(
            {"store_path": str(edge_store_path), "result_path": str(tmp_path / "edge-b.result.json")},
            "edge-b",
        )
        assert "relation_attempts" not in json.loads(edge_store_path.read_text(encoding="utf-8"))
    finally:
        release_edge.write_text("go\n", encoding="utf-8")
        out_ea, err_ea = proc_edge_a.communicate(timeout=15.0)
    assert proc_edge_a.returncode == 0, f"edge-a failed ({proc_edge_a.returncode}): stdout={out_ea!r} stderr={err_ea!r}"
    result_edge_a = json.loads(result_edge_a_path.read_text(encoding="utf-8"))
    edge_after = json.loads(edge_store_path.read_text(encoding="utf-8"))
    adopted_children = [
        ["part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", True],
        ["part-2", "child-11", "AUT-11", "Max/AUT-11-part-2", True],
    ]
    assert result_edge_b == {
        "ok": False,
        "stopped_code": "concurrent-blocker-create",
        "stopped_part_id": "part-2",
        "children": adopted_children,
        "relations_added": [],
    }
    assert result_edge_a == {
        "ok": True,
        "stopped_code": None,
        "stopped_part_id": None,
        "children": adopted_children,
        "relations_added": ["relation-1"],
    }
    assert edge_after["created_parts"] == ["part-1", "part-2"]
    assert edge_after["relations"] == [["child-10", "child-11"]]
    assert edge_after["relation_attempts"] == 1


def test_stale_epoch_retry_rechecks_proposal_and_write_scope() -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()

    # Exact f-3 replay: plan comment is edited after nested call returns write-refused,
    # before releasing the original call's captured [AUT-10] children reply.
    edited_source_reply = copy.deepcopy(source_reply)
    edited_retry_results: list[LinearSplitCreateResult] = []
    ran_edited_retry = False

    def run_refused_retry_then_edit_plan(reply: dict[str, Any]) -> None:
        nonlocal ran_edited_retry
        nodes = reply["data"]["issues"]["nodes"]
        if not ran_edited_retry and [node["identifier"] for node in nodes] == ["AUT-10"]:
            ran_edited_retry = True
            edited_retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(edited_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )
            edited_store.source_reply["comment"]["body"] += "\nEdited proposal"

    edited_store = _SharedLinearSplitStore(
        edited_source_reply,
        scope_reply,
        on_after_children_query=run_refused_retry_then_edit_plan,
        refuse_once_parts={"part-2"},
    )
    edited_original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(edited_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(edited_retry_results) == 1
    assert edited_retry_results[0].ok is False
    assert edited_retry_results[0].stopped is not None
    assert edited_retry_results[0].stopped.code == "write-refused"
    assert edited_original.ok is False
    assert edited_original.stopped is not None
    assert edited_original.stopped.code == "stale-proposal"
    assert edited_store.created_parts == ["part-1"]
    assert edited_original.children == (
        CreatedLinearChild("part-1", "child-10", "AUT-10", "Max/AUT-10-part-1", adopted=False),
    )

    # Fresh call with just AUT-10 and the same edited plan also stops with stale-proposal.
    fresh_edited = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(edited_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert fresh_edited.ok is False
    assert fresh_edited.stopped is not None and fresh_edited.stopped.code == "stale-proposal"
    assert edited_store.created_parts == ["part-1"]

    # Nearby case: target child state changes to completed during the refused retry window.
    closed_scope_reply = copy.deepcopy(scope_reply)
    scope_retry_results: list[LinearSplitCreateResult] = []
    ran_scope_retry = False

    def run_refused_retry_then_close_state(reply: dict[str, Any]) -> None:
        nonlocal ran_scope_retry
        nodes = reply["data"]["issues"]["nodes"]
        if not ran_scope_retry and [node["identifier"] for node in nodes] == ["AUT-10"]:
            ran_scope_retry = True
            scope_retry_results.append(
                create_linear_split_children(
                    proposal,
                    decision,
                    client=LinearIntakeClient(closed_scope_store, REPOS),
                    target=target,
                    approvals=approvals,
                    activate=True,
                )
            )
            for state in closed_scope_store.scope_reply["team"]["states"]["nodes"]:
                if state["name"] == target.target_child_state:
                    state["type"] = "completed"

    closed_scope_store = _SharedLinearSplitStore(
        copy.deepcopy(source_reply),
        closed_scope_reply,
        on_after_children_query=run_refused_retry_then_close_state,
        refuse_once_parts={"part-2"},
    )
    closed_scope_original = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(closed_scope_store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert len(scope_retry_results) == 1
    assert scope_retry_results[0].stopped is not None
    assert scope_retry_results[0].stopped.code == "write-refused"
    assert closed_scope_original.ok is False
    assert closed_scope_original.stopped is not None
    assert closed_scope_original.stopped.code == "child-state-closed"
    assert closed_scope_store.created_parts == ["part-1"]


@pytest.mark.parametrize(
    ("seed_children", "stopped"),
    [
        (False, ("coordination-lock-failed", "part-1", "create")),
        (True, ("coordination-lock-failed", "part-2", "blocker_edges")),
    ],
    ids=["children", "blockers"],
)
def test_coordination_fails_closed_when_lock_directory_is_unsafe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seed_children: bool, stopped: tuple[str, str, str]
) -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture()
    unsafe_state = tmp_path / "unsafe-state"
    unsafe_dir = unsafe_state / "linear-split-create"
    unsafe_dir.mkdir(parents=True)
    unsafe_dir.chmod(0o777)
    monkeypatch.setenv("ORCH_STATE_DIR", str(unsafe_state))

    store = _SharedLinearSplitStore(source_reply, scope_reply)
    if seed_children:
        store.issues = [
            _child_node(proposal, 0, issue_id="child-10", identifier="AUT-10", branch="Max/AUT-10-part-1"),
            _child_node(proposal, 1, issue_id="child-11", identifier="AUT-11", branch="Max/AUT-11-part-2"),
        ]
    result = create_linear_split_children(
        proposal,
        decision,
        client=LinearIntakeClient(store, REPOS),
        target=target,
        approvals=approvals,
        activate=True,
    )
    assert result.ok is False
    assert result.stopped is not None
    assert (result.stopped.code, result.stopped.part_id, result.stopped.field) == stopped
    assert store.created_parts == [] and store.relations == []
    assert LINEAR_ISSUE_RELATION_CREATE_MUTATION not in store.queries


EXTERNAL_BLOCKER = {"id": "ext-5", "identifier": "AUT-5"}
BLOCKER_PHASE_QUERIES = {LINEAR_ISSUE_ID_QUERY, LINEAR_BLOCKS_QUERY, LINEAR_ISSUE_RELATION_CREATE_MUTATION}


def _blocker_run(
    client_type: type[LinearIntakeClient] = LinearIntakeClient, **hooks: Any
) -> tuple[_SharedLinearSplitStore, Callable[[], LinearSplitCreateResult]]:
    fixture = _create_fixture(part2_depends="part 1, AUT-5")
    assert [(edge.blocker_part_id, edge.blocker_issue_key) for edge in fixture[3].blocker_edges] == [
        ("part-1", None), (None, "AUT-5"),
    ]
    return _fixture_run(fixture, client_type, **{"external_issue": EXTERNAL_BLOCKER, **hooks})


def _fixture_run(
    fixture: tuple[Any, ...],
    client_type: type[LinearIntakeClient] = LinearIntakeClient,
    store_type: type[_SharedLinearSplitStore] = _SharedLinearSplitStore,
    **hooks: Any,
) -> tuple[_SharedLinearSplitStore, Callable[[], LinearSplitCreateResult]]:
    source_reply, scope_reply, target, proposal, decision, approvals = fixture
    store = store_type(source_reply, scope_reply, **hooks)

    def run() -> LinearSplitCreateResult:
        store.queries.clear()
        return create_linear_split_children(
            proposal, decision, client=client_type(store, REPOS), target=target, approvals=approvals, activate=True
        )

    return store, run


def _raise_on(query: str, exc: BaseException, *, hit: int = 1) -> Callable[[str], None]:
    seen = 0

    def hook(sent: str) -> None:
        nonlocal seen
        seen += sent == query
        if sent == query and seen == hit:
            raise exc

    return hook


def _assert_blocker_stop(result: LinearSplitCreateResult, code: str) -> SplitDefect:
    assert [child.part_id for child in result.children] == ["part-1", "part-2"]
    assert result.stopped is not None and result.stopped.code == code
    assert "secret-echo" not in result.stopped.message
    return result.stopped


def test_blockers_added_once_after_all_endpoints_known() -> None:
    store, run = _blocker_run()

    first = run()

    assert first.ok is True
    assert first.relations_added == ("relation-1", "relation-2")
    assert store.relations == [["child-10", "child-11"], ["ext-5", "child-11"]]
    last_create = max(i for i, query in enumerate(store.queries) if query == LINEAR_ISSUE_CREATE_MUTATION)
    assert BLOCKER_PHASE_QUERIES.isdisjoint(store.queries[:last_create])
    assert store.queries[last_create + 1 :] == [
        LINEAR_ISSUE_ID_QUERY,
        LINEAR_BLOCKS_QUERY,
        LINEAR_SPLIT_SOURCE_QUERY,
        LINEAR_BLOCKS_QUERY,
        LINEAR_ISSUE_RELATION_CREATE_MUTATION,
        LINEAR_SPLIT_SOURCE_QUERY,
        LINEAR_BLOCKS_QUERY,
        LINEAR_ISSUE_RELATION_CREATE_MUTATION,
    ]

    rerun = run()
    assert rerun.ok is True and rerun.relations_added == ()
    assert store.queries == [LINEAR_SPLIT_CHILDREN_QUERY, LINEAR_ISSUE_ID_QUERY, LINEAR_BLOCKS_QUERY]

    store.relations.remove(["ext-5", "child-11"])
    partial = run()
    assert partial.ok is True and partial.relations_added == ("relation-2",)
    assert store.queries[3:] == [LINEAR_SPLIT_SOURCE_QUERY, LINEAR_BLOCKS_QUERY, LINEAR_ISSUE_RELATION_CREATE_MUTATION]
    assert store.relations == [["child-10", "child-11"], ["ext-5", "child-11"]]


@pytest.mark.parametrize("overlap", ["before-lookup", "stale", "inflight"])
def test_blockers_overlapping_writers_add_each_edge_once(overlap: str) -> None:
    edges = [("child-10", "child-11"), ("ext-5", "child-11")]
    attempts: list[tuple[str, str]] = []
    overlapped: list[tuple[LinearSplitCreateResult, list[tuple[str, str]]]] = []
    reads = 0

    def run_overlapping_writer() -> None:
        already_sent = len(attempts)
        overlapped.append((run(), attempts[already_sent:]))

    class Client(LinearIntakeClient):
        def linear_blocks(self, issue_id: str) -> Any:
            nonlocal reads
            reads += 1
            read = reads
            blocks = super().linear_blocks(issue_id)
            if read == {"before-lookup": 1, "stale": 2}.get(overlap):
                run_overlapping_writer()
            return blocks

        def create_linear_blocks(self, blocker_id: str, blocked_id: str) -> Any:
            attempts.append((blocker_id, blocked_id))
            if overlap == "inflight" and len(attempts) == 1:
                run_overlapping_writer()
            return super().create_linear_blocks(blocker_id, blocked_id)

    store, run = _blocker_run(Client)
    outer = run()

    [(nested, nested_attempts)] = overlapped
    assert outer.ok is True
    if overlap == "inflight":
        defect = _assert_blocker_stop(nested, "concurrent-blocker-create")
        assert (defect.part_id, defect.field) == ("part-2", "blocker_edges")
        assert all(child.adopted for child in nested.children)
        assert nested.relations_added == () and nested_attempts == []
        assert outer.relations_added == ("relation-1", "relation-2")
    else:
        assert nested.ok is True and nested.relations_added == ("relation-1", "relation-2")
        assert nested_attempts == edges
        assert outer.relations_added == ()
    assert attempts == edges
    assert store.relations == [list(edge) for edge in edges]


def test_blockers_keep_an_edge_claimed_while_its_write_is_unsettled() -> None:
    overlapped: list[LinearSplitCreateResult] = []
    attempts = 0

    class Client(LinearIntakeClient):
        def create_linear_blocks(self, blocker_id: str, blocked_id: str) -> Any:
            nonlocal attempts
            attempts += 1
            raise TimeoutError("secret-echo-write")

        def linear_blocks(self, issue_id: str) -> Any:
            if attempts and not overlapped:
                overlapped.append(LinearSplitCreateResult())
                overlapped[0] = run()
            return super().linear_blocks(issue_id)

    _, run = _blocker_run(Client)
    _assert_blocker_stop(run(), "write-unconfirmed")
    _assert_blocker_stop(overlapped[0], "concurrent-blocker-create")
    assert attempts == 1


@pytest.mark.parametrize("present", [["other-1"], ["other-1", "ext-5"]], ids=["unrelated", "required"])
def test_blockers_stop_when_a_required_blocker_is_gone_before_the_claim(present: list[str]) -> None:
    def remove_after_first_read(query: str) -> None:
        if query == LINEAR_SPLIT_SOURCE_QUERY and store.queries[-2] == LINEAR_BLOCKS_QUERY:
            store.relations.clear()

    store, run = _blocker_run(on_before_query=remove_after_first_read)
    store.relations.extend([blocker_id, "child-11"] for blocker_id in present)
    result = run()
    if "ext-5" in present:
        defect = _assert_blocker_stop(result, "reconcile-drift")
        assert (defect.part_id, defect.field) == ("part-2", "blocker_edges")
        assert result.relations_added == () and store.relations == []
        assert LINEAR_ISSUE_RELATION_CREATE_MUTATION not in store.queries
    else:
        assert result.ok is True


def test_blockers_skip_an_external_key_naming_a_blocker_already_added() -> None:
    store, run = _blocker_run(external_issue={"id": "child-10", "identifier": "AUT-5"})
    result = run()
    assert result.ok is True and result.relations_added == ("relation-1",)
    assert store.relations == [["child-10", "child-11"]]


@pytest.mark.parametrize(
    ("external_issue", "code"),
    [
        (None, "unresolved-external-blocker"),
        ({"id": "ext-6", "identifier": "AUT-6"}, "unresolved-external-blocker"),
        ({"id": "child-11", "identifier": "AUT-5"}, "self-blocker-edge"),
    ],
    ids=["unresolved", "mismatched", "resolves-to-blocked-child"],
)
def test_blockers_stop_before_any_blocks_read_on_a_bad_external_key(
    external_issue: dict[str, str] | None, code: str
) -> None:
    store, run = _blocker_run(external_issue=external_issue)
    result = run()
    _assert_blocker_stop(result, code)
    assert result.relations_added == ()
    assert store.queries.count(LINEAR_ISSUE_ID_QUERY) == 1
    assert LINEAR_BLOCKS_QUERY not in store.queries
    assert LINEAR_ISSUE_RELATION_CREATE_MUTATION not in store.queries


@pytest.mark.parametrize("blocks", [None, "child-10", ["child-10", " "], [" child-10"], [7]])
def test_blockers_stop_on_malformed_existing_blocks(blocks: Any) -> None:
    class Client(LinearIntakeClient):
        def linear_blocks(self, issue_id: str) -> Any:
            return blocks

    store, run = _blocker_run(Client)
    defect = _assert_blocker_stop(run(), "blocks-read-failed")
    assert (defect.part_id, defect.field) == ("part-2", "blocker_edges")
    assert store.relations == []


def test_blockers_stop_when_existing_blocks_cannot_be_read() -> None:
    store, run = _blocker_run(on_before_query=_raise_on(LINEAR_BLOCKS_QUERY, RuntimeError("secret-echo-blocks")))
    _assert_blocker_stop(run(), "blocks-read-failed")
    assert LINEAR_ISSUE_RELATION_CREATE_MUTATION not in store.queries


@pytest.mark.parametrize(
    ("field", "edit", "code"),
    [
        ("description", lambda text: f"{text}\nExtra.\n", "stale-proposal"),
        ("updatedAt", lambda _: "2026-12-29T12:10:00.000Z", "source-updated-after-plan"),
    ],
    ids=["description", "updated-at"],
)
def test_blockers_recheck_freshness_before_each_relation_write(
    field: str, edit: Callable[[str], str], code: str
) -> None:
    def edit_source(query: str) -> None:
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
            current = store.source_reply["issue"][field]
            store.source_reply = _changed(store.source_reply, f"issue.{field}", edit(current))

    store, run = _blocker_run(on_before_query=edit_source)
    result = run()
    _assert_blocker_stop(result, code)
    assert result.relations_added == ("relation-1",)
    assert store.relations == [["child-10", "child-11"]]
    assert store.queries[-1] == LINEAR_SPLIT_SOURCE_QUERY


def test_blockers_stop_on_a_refused_relation_write() -> None:
    refusal = ForeignTicketError("not written to AUT-10: foreign")
    store, run = _blocker_run(on_before_query=_raise_on(LINEAR_ISSUE_RELATION_CREATE_MUTATION, refusal))
    result = run()
    defect = _assert_blocker_stop(result, "write-refused")
    assert (defect.part_id, defect.field) == ("part-2", "blocker_edges")
    assert result.relations_added == () and store.relations == []
    assert store.queries[-1] == LINEAR_ISSUE_RELATION_CREATE_MUTATION


@pytest.mark.parametrize("failed_reconcile", [False, True], ids=["absent", "reconcile-read-failed"])
def test_blockers_stop_on_an_unsettled_relation_write_without_retry(failed_reconcile: bool) -> None:
    fail_write = _raise_on(LINEAR_ISSUE_RELATION_CREATE_MUTATION, TimeoutError("secret-echo-write"))
    fail_read = _raise_on(LINEAR_BLOCKS_QUERY, RuntimeError("secret-echo-read"), hit=3)

    def hook(query: str) -> None:
        fail_write(query)
        if failed_reconcile:
            fail_read(query)

    store, run = _blocker_run(on_before_query=hook)
    result = run()
    defect = _assert_blocker_stop(result, "write-unconfirmed")
    assert "TimeoutError" in defect.message
    assert result.relations_added == ()
    assert store.queries[-2:] == [LINEAR_ISSUE_RELATION_CREATE_MUTATION, LINEAR_BLOCKS_QUERY]
    assert store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == 1


def test_blockers_settle_an_unconfirmed_relation_found_on_reconcile() -> None:
    store, run = _blocker_run(unconfirm_relations=True)
    result = run()
    assert result.ok is True and result.relations_added == ()
    assert store.relations == [["child-10", "child-11"], ["ext-5", "child-11"]]
    assert store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == 2


def _remove_before_reconcile(store: _SharedLinearSplitStore, relation: list[str]) -> Callable[[str], None]:
    def hook(query: str) -> None:
        settling = store.queries[-2:] == [LINEAR_ISSUE_RELATION_CREATE_MUTATION, LINEAR_BLOCKS_QUERY]
        if settling and relation in store.relations:
            store.relations.remove(relation)

    return hook


@pytest.mark.parametrize("already_present", [True, False], ids=["pending-skip", "confirmed-write"])
def test_blockers_stop_when_reconcile_shows_a_required_blocker_gone(already_present: bool) -> None:
    store, run = _blocker_run()
    if already_present:
        assert run().ok is True
        store.relations.remove(["child-10", "child-11"])
        gone, unconfirmed_write = ["ext-5", "child-11"], 1
    else:
        gone, unconfirmed_write = ["child-10", "child-11"], 2
    remove = _remove_before_reconcile(store, gone)

    def hook(query: str) -> None:
        remove(query)
        store.unconfirm_relations = store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == unconfirmed_write

    store.on_before_query = hook
    drifted = run()
    defect = _assert_blocker_stop(drifted, "reconcile-drift")
    assert (defect.part_id, defect.field) == ("part-2", "blocker_edges")
    assert store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == unconfirmed_write
    assert gone not in store.relations

    store.on_before_query, store.unconfirm_relations = None, False
    assert run().ok is True
    assert sorted(store.relations) == [["child-10", "child-11"], ["ext-5", "child-11"]]


def test_blockers_ignore_an_unrelated_blocker_gone_on_reconcile() -> None:
    store, run = _blocker_run(unconfirm_relations=True)
    store.relations.append(["other-1", "child-11"])
    store.on_before_query = _remove_before_reconcile(store, ["other-1", "child-11"])
    assert run().ok is True
    assert store.relations == [["child-10", "child-11"], ["ext-5", "child-11"]]


@pytest.mark.parametrize(
    ("part1_depends", "part2_depends", "relations"),
    [
        ("AUT-12", "part 1", None),
        ("AUT-12", "AUT-11", None),
        ("AUT-12", "AUT-5", [["child-12", "child-11"], ["ext-5", "child-12"]]),
    ],
    ids=["part-and-key-cycle", "key-cycle", "acyclic"],
)
def test_blockers_stop_before_any_relation_write_on_a_cycle_among_resolved_children(
    part1_depends: str, part2_depends: str, relations: list[list[str]] | None
) -> None:
    class Client(LinearIntakeClient):
        def linear_issue_id(self, key: str) -> Any:
            return next((issue for issue in [*store.issues, EXTERNAL_BLOCKER] if issue["identifier"] == key), None)

    store, run = _fixture_run(_create_fixture(part1_depends=part1_depends, part2_depends=part2_depends), Client)
    store._next_number = 11
    result = run()
    assert [child.identifier for child in result.children] == ["AUT-11", "AUT-12"]
    if relations is not None:
        assert result.ok is True and store.relations == relations
        return
    defect = _assert_blocker_stop(result, "dependency-cycle")
    assert defect.field == "blocker_edges"
    assert "part-1" in defect.message and "part-2" in defect.message
    assert result.relations_added == () and store.relations == []
    assert {LINEAR_BLOCKS_QUERY, LINEAR_ISSUE_RELATION_CREATE_MUTATION}.isdisjoint(store.queries)


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (ForeignTicketError("secret-echo-foreign"), "write-refused"),
        (RuntimeError("secret-echo-raised"), "write-unconfirmed"),
        (" ", "write-unconfirmed"),
        (None, "write-unconfirmed"),
    ],
)
def test_blockers_classify_raised_and_unexpected_client_outcomes(outcome: Any, code: str) -> None:
    calls: list[tuple[str, str]] = []

    class Client(LinearIntakeClient):
        def create_linear_blocks(self, blocker_id: str, blocked_id: str) -> Any:
            calls.append((blocker_id, blocked_id))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    _, run = _blocker_run(Client)
    _assert_blocker_stop(run(), code)
    assert calls == [("child-10", "child-11")]


@pytest.mark.parametrize("query", sorted(BLOCKER_PHASE_QUERIES))
def test_blockers_propagate_base_exceptions(query: str) -> None:
    _, run = _blocker_run(on_before_query=_raise_on(query, KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        run()


MUTATION_QUERIES = frozenset({LINEAR_ISSUE_CREATE_MUTATION, LINEAR_ISSUE_RELATION_CREATE_MUTATION})


class _GatedSharedStore(_SharedLinearSplitStore):
    def __init__(self, gate: WriteGate, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.gate = gate

    def _linear_request(self, document: dict[str, Any]) -> Any:
        self.gate.linear(document)
        return super()._linear_request(document)


class _FlippingApprovals(Approvals):
    def __init__(self, base: Approvals, allow: Callable[[], bool]) -> None:
        super().__init__(
            app_trust=base.app_trust, logins=base.logins, gh_config_dir=base.gh_config_dir,
            app_logins=base.app_logins, linear_users=base.linear_users,
        )
        object.__setattr__(self, "_allow", allow)

    def may_approve_linear(self, author: str) -> bool:
        return self._allow() and super().may_approve_linear(author)


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("duplicate-child", "reconcile-duplicate-child"),
        ("foreign-fingerprint", "reconcile-foreign-fingerprint"),
        ("project-out-of-scope", "child-project-out-of-scope"),
        ("assignee-out-of-scope", "child-assignee-out-of-scope"),
        ("external-none", "unresolved-external-blocker"),
        ("external-mismatched", "unresolved-external-blocker"),
        ("external-blank-id", "unresolved-external-blocker"),
        ("external-malformed-reply", "unresolved-external-blocker"),
        ("external-exception", "unresolved-external-blocker"),
        ("external-self-block", "self-blocker-edge"),
        ("child-unconfirmed-settled", None),
        ("child-unconfirmed-unsettled", "write-unconfirmed"),
        ("relation-unconfirmed-settled", None),
        ("relation-unconfirmed-unsettled", "write-unconfirmed"),
        ("child-refused-store", "write-refused"),
        ("child-refused-gate", "write-refused"),
        ("relation-refused-gate", "write-refused"),
        ("stale-between-relations", "stale-proposal"),
        ("untrusted-between-relations", "untrusted-decision-author"),
        ("overlapping-blocker-writers", "concurrent-blocker-create"),
    ],
)
def test_ambiguous_results_stop_privately(case: str, expected_code: str | None, db: Database) -> None:
    source_reply, scope_reply, target, proposal, decision, approvals = _create_fixture(
        part2_depends="part 1, AUT-5"
    )
    part1 = _child_node(proposal, 0, issue_id="child-10", identifier="AUT-10", branch="Max/AUT-10-part-1")
    part2 = _child_node(proposal, 1, issue_id="child-11", identifier="AUT-11", branch="Max/AUT-11-part-2")
    foreign_marker = child_marker(proposal.binding.issue_id, "f" * 64, "part-1")
    dup_part1 = _child_node(proposal, 0, issue_id="child-10b", identifier="AUT-12", branch="Max/AUT-12-dup")
    foreign_part1 = _child_node(
        proposal, 0, issue_id="child-10", identifier="AUT-10", branch="Max/AUT-10-old", marker=foreign_marker
    )
    seeded_by_case: dict[str, list[dict[str, Any]]] = {
        "duplicate-child": [part1, dup_part1],
        "foreign-fingerprint": [foreign_part1],
        "project-out-of-scope": [{**part1, "project": {"id": "project-uuid-9"}}],
        "assignee-out-of-scope": [{**part1, "assignee": {"id": "user-uuid-9"}}],
        "relation-refused-gate": [part1, part2],
    }
    malformed_ext = _RawReply({"errors": ["secret-echo-malformed"], "data": {"issue": EXTERNAL_BLOCKER}})
    external_by_case: dict[str, Any] = {
        "external-none": None,
        "external-mismatched": {"id": "secret-echo-ext", "identifier": "AUT-6"},
        "external-blank-id": {"id": "   ", "identifier": "AUT-5"},
        "external-malformed-reply": malformed_ext,
        "external-self-block": {"id": "child-11", "identifier": "AUT-5"},
    }
    hooks_by_case: dict[str, dict[str, Any]] = {
        "external-exception": {
            "on_before_query": _raise_on(LINEAR_ISSUE_ID_QUERY, RuntimeError("secret-echo-external"))
        },
        "child-unconfirmed-settled": {"unconfirm_parts": {"part-1"}},
        "child-unconfirmed-unsettled": {
            "on_before_query": _raise_on(LINEAR_ISSUE_CREATE_MUTATION, TimeoutError("secret-echo-child"))
        },
        "relation-unconfirmed-settled": {"unconfirm_relations": True},
        "relation-unconfirmed-unsettled": {
            "on_before_query": _raise_on(LINEAR_ISSUE_RELATION_CREATE_MUTATION, TimeoutError("secret-echo-relation"))
        },
        "child-refused-store": {"refuse_once_parts": {"part-1"}},
    }
    store_kwargs = {"external_issue": external_by_case.get(case, EXTERNAL_BLOCKER), **hooks_by_case.get(case, {})}
    if case in ("child-refused-gate", "relation-refused-gate"):
        gate = WriteGate(db.connect, shared_config(linear=True))
        store: _SharedLinearSplitStore = _GatedSharedStore(gate, source_reply, scope_reply, **store_kwargs)
    else:
        store = _SharedLinearSplitStore(source_reply, scope_reply, **store_kwargs)
    store.issues.extend(seeded_by_case.get(case, []))

    nested_runs: list[tuple[LinearSplitCreateResult, list[str]]] = []
    ran_nested = False

    if case == "stale-between-relations":
        def edit_source(query: str) -> None:
            if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
                current = store.source_reply["issue"]["description"]
                store.source_reply = _changed(store.source_reply, "issue.description", f"{current}\nEdited.\n")

        store.on_before_query = edit_source
    elif case == "untrusted-between-relations":
        approvals = _FlippingApprovals(approvals, lambda: not store.relations)
    elif case == "overlapping-blocker-writers":
        def overlap_blocker(query: str) -> None:
            nonlocal ran_nested
            if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION and not ran_nested:
                ran_nested = True
                start = len(store.queries)
                nested = create_linear_split_children(
                    proposal, decision, client=LinearIntakeClient(store, REPOS),
                    target=target, approvals=approvals, activate=True,
                )
                nested_runs.append((nested, store.queries[start:]))

        store.on_before_query = overlap_blocker

    result = create_linear_split_children(
        proposal, decision, client=LinearIntakeClient(store, REPOS),
        target=target, approvals=approvals, activate=True,
    )

    if case in ("child-unconfirmed-settled", "relation-unconfirmed-settled"):
        assert result.ok is True and result.stopped is None
        assert store.created_parts == ["part-1", "part-2"]
        assert store.queries.count(LINEAR_ISSUE_CREATE_MUTATION) == 2
        assert store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == 2
        assert store.relations == [["child-10", "child-11"], ["ext-5", "child-11"]]
        if case == "child-unconfirmed-settled":
            assert [(c.part_id, c.adopted) for c in result.children] == [("part-1", True), ("part-2", False)]
            assert result.relations_added == ("relation-1", "relation-2")
        else:
            assert result.relations_added == ()
        return

    if case == "overlapping-blocker-writers":
        [(nested, nested_queries)] = nested_runs
        assert nested.ok is False and nested.stopped is not None
        assert (nested.stopped.code, nested.stopped.part_id, nested.stopped.field) == (
            expected_code, "part-2", "blocker_edges",
        )
        assert "secret-echo" not in nested.stopped.message
        assert nested.relations_added == () and MUTATION_QUERIES.isdisjoint(nested_queries)
        assert result.ok is True and result.relations_added == ("relation-1", "relation-2")
        assert store.relations == [["child-10", "child-11"], ["ext-5", "child-11"]]
        assert store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == 2
        return

    assert result.ok is False and result.stopped is not None
    assert result.stopped.code == expected_code
    assert "secret-echo" not in result.stopped.message

    if case in ("duplicate-child", "foreign-fingerprint", "project-out-of-scope", "assignee-out-of-scope"):
        assert store.queries == [LINEAR_SPLIT_CHILDREN_QUERY]
        assert store.created_parts == [] and store.relations == []
    elif case.startswith("external-"):
        assert store.queries[-1] == LINEAR_ISSUE_ID_QUERY
        assert store.relations == [] and result.relations_added == ()
        assert LINEAR_ISSUE_RELATION_CREATE_MUTATION not in store.queries
        if case == "external-exception":
            assert "RuntimeError" in result.stopped.message
    elif case == "child-unconfirmed-unsettled":
        assert store.queries[-2:] == [LINEAR_ISSUE_CREATE_MUTATION, LINEAR_SPLIT_CHILDREN_QUERY]
        assert store.queries.count(LINEAR_ISSUE_CREATE_MUTATION) == 1
        assert store.created_parts == [] and store.relations == []
    elif case == "relation-unconfirmed-unsettled":
        assert store.queries[-2:] == [LINEAR_ISSUE_RELATION_CREATE_MUTATION, LINEAR_BLOCKS_QUERY]
        assert store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == 1
        assert result.relations_added == () and store.relations == []
    elif case == "child-refused-store":
        assert store.queries[-1] == LINEAR_ISSUE_CREATE_MUTATION
        assert store.queries.count(LINEAR_ISSUE_CREATE_MUTATION) == 1
        assert store.created_parts == [] and store.relations == []
    elif case in ("child-refused-gate", "relation-refused-gate"):
        assert "no ticket this Factory took" in result.stopped.message
        assert MUTATION_QUERIES.isdisjoint(store.queries) and store.relations == []
        if case == "relation-refused-gate":
            assert (result.stopped.part_id, result.stopped.field) == ("part-2", "blocker_edges")
            assert all(c.adopted for c in result.children) and result.relations_added == ()
        else:
            assert store.created_parts == []
    elif case in ("stale-between-relations", "untrusted-between-relations"):
        assert store.queries[-1] == LINEAR_SPLIT_SOURCE_QUERY
        assert store.queries.count(LINEAR_ISSUE_RELATION_CREATE_MUTATION) == 1
        assert result.relations_added == ("relation-1",) and store.relations == [["child-10", "child-11"]]


_Fault = Callable[[Callable[[], Any]], Any]
SPLIT_WRITES = [
    ("issueCreate", "part-1"),
    ("issueCreate", "part-2"),
    ("issueRelationCreate", "child-41", "child-42"),
    ("issueRelationCreate", "ext-5", "child-42"),
]
EACH_WRITE = pytest.mark.parametrize("nth", range(1, len(SPLIT_WRITES) + 1))


class _ProcessCrash(BaseException):
    pass


class _FaultyLinear(_SharedLinearSplitStore):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._next_number = 41
        self.source_before = copy.deepcopy(self.source_reply)
        self.faults: dict[int, _Fault] = {}
        self.crash_after_writes: int | None = None
        self.writes: list[tuple[str, ...]] = []
        self.child_states: dict[str, str] = {}

    def _linear_request(self, document: dict[str, Any]) -> Any:
        if self.crash_after_writes == len(self.writes):
            self.crash_after_writes = None
            raise _ProcessCrash
        mutation = re.match(r"\s*mutation\b[^{]*\{\s*(\w+)", document["query"])
        if mutation is None:
            return super()._linear_request(document)
        variables = document["variables"]
        if mutation[1] == "issueCreate":
            markers, _ = find_child_markers(variables["input"]["description"])
            self.writes.append(("issueCreate", *(marker.part_id for marker in markers)))
        else:
            self.writes.append((mutation[1], *variables.values()))

        def apply() -> Any:
            reply = super(_FaultyLinear, self)._linear_request(document)
            if mutation[1] == "issueCreate":
                names = {state["id"]: state["name"] for state in self.scope_reply["team"]["states"]["nodes"]}
                child_id = reply["data"]["issueCreate"]["issue"]["id"]
                self.child_states[child_id] = names[variables["input"]["stateId"]]
            return reply

        fault = self.faults.pop(len(self.writes), None)
        return apply() if fault is None else fault(apply)


def _lose_ack(apply: Callable[[], Any]) -> Any:
    apply()
    raise TimeoutError("secret-echo-ack")


def _crash_before_ack(apply: Callable[[], Any]) -> Any:
    apply()
    raise _ProcessCrash


def _return_graphql_error(apply: Callable[[], Any]) -> Any:
    return {"data": None, "errors": [{"message": "secret-echo-permission"}]}


def _raise_foreign_ticket(apply: Callable[[], Any]) -> Any:
    raise ForeignTicketError("not written to AUT-10: foreign")


@pytest.fixture
def faulty_run(monkeypatch: pytest.MonkeyPatch) -> tuple[_FaultyLinear, Callable[[], LinearSplitCreateResult]]:
    store, run = _blocker_run(store_type=_FaultyLinear)
    assert isinstance(store, _FaultyLinear)

    def forbidden(*_: Any, **__: Any) -> None:
        pytest.fail("split creation left the Linear client")

    for owner, name in (
        (subprocess, "Popen"), (os, "system"), (os, "posix_spawn"), (os, "fork"),
        (sqlite3, "connect"), (socket, "socket"),
    ):
        monkeypatch.setattr(owner, name, forbidden)
    return store, run


def _assert_contained(store: _FaultyLinear, result: LinearSplitCreateResult) -> None:
    markers = [marker.part_id for issue in store.issues for marker in find_child_markers(issue["description"])[0]]
    assert len(markers) == len(store.issues) == len(set(markers))
    returned = {issue["id"]: issue["gitBranchName"] for issue in store.issues}
    assert all(child.branch == returned[child.linear_id] for child in result.children)
    assert {write[0] for write in store.writes} <= {"issueCreate", "issueRelationCreate"}
    assert store.source_reply == store.source_before
    assert not any(ISSUE_ID in write for write in store.writes)
    assert store.child_states == dict.fromkeys(returned, "Backlog")
    assert result.stopped is None or "secret-echo" not in result.stopped.message


def _assert_complete(store: _FaultyLinear, result: LinearSplitCreateResult) -> None:
    _assert_contained(store, result)
    assert result.ok is True
    assert [(child.part_id, child.linear_id) for child in result.children] == [
        ("part-1", "child-41"), ("part-2", "child-42"),
    ]
    assert len(store.issues) == 2
    assert store.relations == [["child-41", "child-42"], ["ext-5", "child-42"]]


@EACH_WRITE
def test_recovery_from_a_lost_ack_writes_nothing_twice(nth: int, faulty_run: Any) -> None:
    store, run = faulty_run
    store.faults[nth] = _lose_ack

    _assert_complete(store, run())

    assert store.faults == {} and store.writes == SPLIT_WRITES


@EACH_WRITE
@pytest.mark.parametrize("acknowledged", [True, False], ids=["acknowledged", "unacknowledged"])
def test_recovery_from_a_crash_mid_batch_writes_only_what_is_missing(
    nth: int, acknowledged: bool, faulty_run: Any
) -> None:
    store, run = faulty_run
    written = nth - 1 if acknowledged else nth
    if acknowledged:
        store.crash_after_writes = written
    else:
        store.faults[nth] = _crash_before_ack

    with pytest.raises(_ProcessCrash):
        run()
    assert store.writes == SPLIT_WRITES[:written]

    result = run()

    _assert_complete(store, result)
    assert store.writes == SPLIT_WRITES
    assert [child.adopted for child in result.children] == [written >= 1, written >= 2]


def test_duplicate_decision_after_completion_writes_nothing(faulty_run: Any) -> None:
    store, run = faulty_run
    first, second = run(), run()

    _assert_complete(store, first)
    _assert_complete(store, second)
    assert store.writes == SPLIT_WRITES
    assert second.relations_added == () and all(child.adopted for child in second.children)


@EACH_WRITE
@pytest.mark.parametrize("applied", [False, True], ids=["before-apply", "after-apply"])
def test_duplicate_decision_during_a_write_writes_nothing_twice(nth: int, applied: bool, faulty_run: Any) -> None:
    store, run = faulty_run
    duplicates: list[LinearSplitCreateResult] = []

    def redeliver(apply: Callable[[], Any]) -> Any:
        if applied:
            reply = apply()
            duplicates.append(run())
            return reply
        duplicates.append(run())
        return apply()

    store.faults[nth] = redeliver
    _assert_complete(store, run())

    [duplicate] = duplicates
    _assert_contained(store, duplicate)
    assert Counter(store.writes) == Counter(SPLIT_WRITES)
    if not applied:
        assert duplicate.stopped is not None
        assert duplicate.stopped.code == ("concurrent-child-create" if nth <= 2 else "concurrent-blocker-create")


@pytest.mark.parametrize("nth", [1, 2])
@pytest.mark.parametrize("branch", ["Max/AUT-{n} Export", "Max/AUT-{n}..Export", "Max/AUT-10-Export"])
def test_an_invalid_returned_branch_stops_every_run_without_a_guess(nth: int, branch: str, faulty_run: Any) -> None:
    store, run = faulty_run
    invalid = branch.format(n=40 + nth)

    def return_invalid_branch(apply: Callable[[], Any]) -> Any:
        reply = apply()
        reply["data"]["issueCreate"]["issue"]["gitBranchName"] = invalid
        return reply

    store.faults[nth] = return_invalid_branch
    for result in (run(), run()):
        _assert_contained(store, result)
        assert result.stopped is not None
        assert (result.stopped.code, result.stopped.part_id) == ("invalid-child-branch", f"part-{nth}")
        assert f"part-{nth}" not in [child.part_id for child in result.children]
        assert store.issues[-1]["gitBranchName"] == invalid
        assert store.writes == SPLIT_WRITES[:nth]


@EACH_WRITE
@pytest.mark.parametrize(
    ("refuse", "code"),
    [(_return_graphql_error, "write-unconfirmed"), (_raise_foreign_ticket, "write-refused")],
    ids=["graphql-error", "foreign-ticket"],
)
def test_a_permission_refusal_stops_and_a_later_run_completes(
    nth: int, refuse: _Fault, code: str, faulty_run: Any
) -> None:
    store, run = faulty_run
    store.faults[nth] = refuse

    refused = run()

    _assert_contained(store, refused)
    assert refused.stopped is not None
    assert (refused.stopped.code, refused.stopped.part_id) == (code, "part-1" if nth == 1 else "part-2")
    assert store.writes == SPLIT_WRITES[:nth]
    assert len(store.issues) + len(store.relations) == nth - 1

    _assert_complete(store, run())
    assert store.writes == SPLIT_WRITES[:nth] + SPLIT_WRITES[nth - 1 :]
