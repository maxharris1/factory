from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict, replace
from types import MappingProxyType

import pytest

from lib.linear_split import (
    LinearChildMarker,
    LinearChildSpec,
    LinearSplitDecision,
    LinearSplitProposal,
    ReturnedLinearChild,
    SourceRevisionBinding,
    SplitDefect,
    child_marker,
    child_marker_prefix,
    decision_defects,
    find_child_markers,
    parse_child_marker,
    verify_linear_child,
)
from lib.orch_yml import Approvals, Intake, Project
from lib.split_coverage import CoverageReport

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
