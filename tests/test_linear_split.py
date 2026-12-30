import ast
import hashlib
import json
import re
import socket
import sqlite3
import subprocess
import urllib.request
from contextlib import closing
from dataclasses import FrozenInstanceError, asdict, replace
from enum import StrEnum
from http import HTTPStatus
from itertools import permutations
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import NamedTuple

import pytest
from markdown_it import MarkdownIt

from lib.dispatch.plan import PlanCoordinator, pending_split_plans
from lib.factory_md import RECOMMENDED_MAX_DEPTH, FactoryConfig, HoldConfig, QaConfig, QaLane
from lib.feeder.template import BODY_LIMIT, parse_intake
from lib.feeder_gates import parse_gate_lines
from lib.followups import SplitPart, split_issue
from lib.handoff import plan_estimate
from lib.initiative_requirements import Exclusion, Initiative, Outcome, ProofMethod, Slice
from lib.journeys import Journey
from lib.linear_split import (
    DECISION_STATE,
    SCHEMA_VERSION,
    LinearAncestryEdge,
    LinearChildSpec,
    LinearIssueSnapshot,
    LinearPlanSnapshot,
    LinearSplitPreviewResult,
    LinearSplitProposal,
    LinearSplitTarget,
    NativeBlockerEdge,
    OrderedSplitPart,
    ParentConstraints,
    RawSplitPart,
    SourceRevisionBinding,
    SplitDefect,
    _nonempty,
    _require_int,
    _require_nonempty,
    _to_jsonable,
    build_linear_child_specs,
    canonical_target_policy,
    order_linear_split_parts,
    over_size_summary,
    parent_constraints,
    parse_linear_split_parts,
    preview_linear_split,
    proposal_fingerprint,
    render_linear_child_body,
    render_private_preview,
    source_revision_binding,
    split_depths,
    verify_proposal_freshness,
)
from lib.orch_yml import Intake, Project
from lib.split_coverage import (
    Claim,
    CoverageReport,
    Deferral,
    check_split_claims,
    claims_from_child,
    claims_from_criteria,
)
from tests.test_dispatcher import job_count
from tests.test_plan_size import SPLIT_BODY, SplitFlow, estimated, size_wakes

ISSUE = "https://github.com/maxharris1/factory/issues/7929"
DECISION_URL = f"{ISSUE}#issuecomment-1"
FOLLOW_UP = "https://github.com/maxharris1/factory/issues/7930"

REQUIRED = (
    Claim("parent", "seek", ("scrub",), label="ac-1"),
    Claim("parent", "progress", ("header", "segments"), label="ac-2"),
)
SEEK = Claim("child-1", "seek", ("scrub",), label="ac-1")
PROGRESS = Claim("child-2", "progress", ("header", "segments"), label="ac-1")


def test_claims_from_criteria_matches_claims_from_child():
    criteria = (
        "ac-7: Move the scrubber (req: seek) proof: scrub",
        "Untagged criterion with proof: header only",
        "Cover both (req: seek; proof: scrub) and (req: progress; proof: header) proof: shared",
        "**AC-9**: Quoted tag `(req: ghost)` beside a real one (req: progress)",
    )
    part = SplitPart("Replay", criteria, 60, ())
    _, body = split_issue("7929", DECISION_URL, "1", 1, part, "low", ())

    claims = claims_from_criteria("replay", criteria)

    assert claims == (
        Claim("replay", "seek", ("scrub",), label="ac-7"),
        Claim("replay", "seek", ("scrub", "shared"), label="ac-3"),
        Claim("replay", "progress", ("header", "shared"), label="ac-3"),
        Claim("replay", "progress", (), label="ac-9"),
    )
    assert claims == claims_from_child("replay", body)


def test_claims_from_criteria_numbers_untagged_criteria_from_a_single_use_iterable():
    criteria = iter(["Untagged", "Show both (req: seek, progress) proof: header", "Untagged"])
    assert claims_from_criteria("replay", criteria) == (
        Claim("replay", "seek", ("header",), label="ac-2"),
        Claim("replay", "progress", ("header",), label="ac-2"),
    )
    assert claims_from_criteria("replay", ()) == ()


def test_claims_from_criteria_feed_check_split_claims():
    parent = claims_from_criteria(
        "parent",
        ("ac-1: Seek (req: seek) proof: scrub", "ac-2: Progress (req: progress) proof: header, segments"),
    )
    first = claims_from_criteria("child-1", ("ac-1: Header (req: progress) proof: header",))
    second = claims_from_criteria("child-2", ("ac-1: Segments (req: progress) proof: segments",))

    assert check_split_claims(parent, (*first, *second)) == CoverageReport(missing=("seek",))


@pytest.mark.parametrize(
    "required, carried",
    [
        ((), ()),
        (REQUIRED, (SEEK, PROGRESS)),
        (REQUIRED, (SEEK, Claim("child-2", "progress", ("header",)), Claim("child-3", "progress", ("segments",)))),
        (REQUIRED, (Claim("child-1", "seek", ("extra", "scrub")), PROGRESS)),
        ((Claim("parent", "seek"),), (Claim("child-1", "seek"),)),
    ],
    ids=["empty", "exact", "proofs-split-across-children", "extra-proof", "no-proof-required"],
)
def test_covered_split_is_ok(required, carried):
    report = check_split_claims(required, carried)
    assert report.ok
    assert report == CoverageReport()


@pytest.mark.parametrize(
    "required, carried, expected",
    [
        (REQUIRED, (), CoverageReport(missing=("progress", "seek"))),
        ((*REQUIRED, Claim("parent", "bare")), (SEEK, PROGRESS), CoverageReport(missing=("bare",))),
        (
            REQUIRED,
            (SEEK, Claim("child-2", "progress")),
            CoverageReport(downgraded=(("progress", ("header", "segments")),)),
        ),
        (
            REQUIRED,
            (SEEK, Claim("child-2", "progress", ("header",))),
            CoverageReport(downgraded=(("progress", ("segments",)),)),
        ),
        (
            REQUIRED,
            (Claim("child-1", "seek", ("header",)), PROGRESS),
            CoverageReport(downgraded=(("seek", ("scrub",)),)),
        ),
        (
            (Claim("parent", "seek", ("scrub",)), Claim("parent", "seek", ("header",))),
            (SEEK,),
            CoverageReport(downgraded=(("seek", ("header",)),)),
        ),
        (REQUIRED, (SEEK, PROGRESS, Claim("child-1", "ghost")), CoverageReport(unknown=("ghost",))),
        ((), (SEEK,), CoverageReport(unknown=("seek",))),
    ],
    ids=[
        "nothing-carried",
        "missing-outcome-without-proofs",
        "all-proofs-dropped",
        "one-proof-dropped",
        "wrong-proof",
        "repeated-parent-claims-union-proofs",
        "unknown-outcome",
        "unknown-outcome-with-nothing-required",
    ],
)
def test_split_gap_is_reported(required, carried, expected):
    report = check_split_claims(required, carried)
    assert not report.ok
    assert report == expected


@pytest.mark.parametrize("carried", [(SEEK,), (SEEK, Claim("child-2", "progress", ("header",)))])
def test_valid_deferral_accepts_uncarried_or_downgraded_outcome(carried):
    report = check_split_claims(REQUIRED, carried, (Deferral("progress", DECISION_URL, FOLLOW_UP),))
    assert report.ok
    assert report == CoverageReport(deferred=("progress",))


@pytest.mark.parametrize(
    "deferrals, invalid",
    [
        ((Deferral("progress", "", FOLLOW_UP),), "progress"),
        ((Deferral("progress", " \t", FOLLOW_UP),), "progress"),
        ((Deferral("progress", DECISION_URL, ""),), "progress"),
        ((Deferral("progress", DECISION_URL, " \t"),), "progress"),
        ((Deferral("ghost", DECISION_URL, FOLLOW_UP),), "ghost"),
        ((Deferral("progress", DECISION_URL, FOLLOW_UP), Deferral("progress", "", FOLLOW_UP)), "progress"),
        ((Deferral("progress", "", FOLLOW_UP), Deferral("progress", DECISION_URL, FOLLOW_UP)), "progress"),
    ],
    ids=[
        "empty-decision",
        "blank-decision",
        "empty-destination",
        "blank-destination",
        "unknown-outcome",
        "valid-then-invalid",
        "invalid-then-valid",
    ],
)
def test_invalid_deferral_does_not_hide_the_missing_outcome(deferrals, invalid):
    report = check_split_claims(REQUIRED, (SEEK,), deferrals)
    assert not report.ok
    assert report == CoverageReport(missing=("progress",), invalid_deferrals=(invalid,))


def test_deferral_is_invalid_when_nothing_is_required():
    report = check_split_claims((), (), (Deferral("seek", DECISION_URL, FOLLOW_UP),))
    assert report == CoverageReport(invalid_deferrals=("seek",))


def test_verdict_ignores_input_order_slices_and_local_labels():
    required = (*REQUIRED, Claim("parent", "alpha", ("a", "b")), Claim("parent", "later"))
    carried = (
        Claim("child-1", "alpha", ("a",), label="ac-1"),
        Claim("child-1", "progress", (), label="ac-2"),
        Claim("child-2", "zulu", (), label="ac-1"),
        Claim("child-2", "ghost", (), label="ac-2"),
    )
    deferrals = (
        Deferral("later", DECISION_URL, FOLLOW_UP),
        Deferral("seek", "", FOLLOW_UP),
        Deferral("nowhere", DECISION_URL, FOLLOW_UP),
    )
    expected = CoverageReport(
        missing=("seek",),
        downgraded=(("alpha", ("b",)), ("progress", ("header", "segments"))),
        unknown=("ghost", "zulu"),
        invalid_deferrals=("nowhere", "seek"),
        deferred=("later",),
    )

    for ordered in permutations(required):
        assert check_split_claims(iter(ordered), iter(carried), iter(deferrals)) == expected
    for ordered in permutations(carried):
        relabelled = tuple(
            Claim(f"slice-{index}", claim.outcome_id, claim.proof_ids, label=f"ac-{index + 20}")
            for index, claim in enumerate(ordered)
        )
        assert check_split_claims(required, relabelled, deferrals) == expected
    for ordered in permutations(deferrals):
        assert check_split_claims(required, carried, ordered) == expected


def _make_issue_snapshot(**overrides):
    defaults = {
        "repo": "maxharris1/factory",
        "issue_id": "issue-uuid-1",
        "identifier": "LIN-10",
        "title": "Oversized plan",
        "description": "Body text",
        "updated_at": "2026-12-29T12:00:00Z",
    }
    defaults.update(overrides)
    return LinearIssueSnapshot(**defaults)


def _make_plan_snapshot(**overrides):
    defaults = {
        "comment_id": "comment-1",
        "plan_text": "## Plan\nSplit into parts",
        "author": "claude-bot",
        "created_at": "2026-12-29T12:05:00Z",
    }
    defaults.update(overrides)
    return LinearPlanSnapshot(**defaults)


def _make_split_target(**overrides):
    defaults = {"factory": object(), "project": object()}
    defaults.update(overrides)
    return LinearSplitTarget(**defaults)


def _make_child_spec(**overrides):
    defaults = {
        "order": 1,
        "part_id": "part-1",
        "source_part_index": 1,
        "title": "Add the models",
        "body": "## Goal",
        "risk": "low",
        "estimate": 120,
        "project_id": "project-uuid-1",
        "team_id": "team-uuid-1",
        "assignee_id": "user-uuid-1",
        "target_branch": "main",
    }
    defaults.update(overrides)
    return LinearChildSpec(**defaults)


def _make_revision_binding(**overrides):
    defaults = {
        "repo": "maxharris1/factory",
        "issue_id": "issue-uuid-1",
        "identifier": "LIN-10",
        "updated_at": "2026-12-29T12:00:00Z",
        "description_sha256": "a" * 64,
        "intent_revision": "3f9a10ca27495083",
        "plan_comment_id": "comment-1",
        "plan_sha256": "b" * 64,
    }
    defaults.update(overrides)
    return SourceRevisionBinding(**defaults)


def _make_proposal(**overrides):
    defaults = {
        "binding": _make_revision_binding(estimate=640, deletions=12),
        "children": (
            _make_child_spec(
                order=1,
                part_id="part-1",
                source_part_index=1,
                title="Add proposal model",
                labels=("backend",),
                touches=("lib/linear_split.py",),
                journeys=(Journey("replay"), Journey("upload-file", new=True)),
                claims=(SEEK,),
            ),
            _make_child_spec(
                order=2,
                part_id="part-2",
                source_part_index=2,
                title="Wire preview result",
                risk="high",
                estimate=140,
                blocked_by_parts=("part-1",),
                external_blockers=("LIN-9",),
                claims=(PROGRESS,),
            ),
        ),
        "blocker_edges": (
            NativeBlockerEdge("part-1", None, "part-2"),
            NativeBlockerEdge(None, "LIN-9", "part-2"),
        ),
        "coverage": CoverageReport(deferred=("later",)),
        "fingerprint": "f" * 64,
        "over_size_summary": "Estimate 640 exceeds max_size 300",
        "source_split_depth": 1,
        "child_split_depth": 2,
        "split_max_depth": 3,
    }
    defaults.update(overrides)
    return LinearSplitProposal(**defaults)


def _make_preview_result(**overrides):
    proposal = _make_proposal()
    defaults = {
        "ok": True,
        "proposal": proposal,
        "defects": (),
        "coverage": proposal.coverage,
        "binding": proposal.binding,
    }
    defaults.update(overrides)
    return LinearSplitPreviewResult(**defaults)


def _make_failed_preview_result(**overrides):
    defaults = {
        "ok": False,
        "proposal": None,
        "defects": (SplitDefect("coverage-gap", "Outcome seek is not covered"),),
        "coverage": CoverageReport(missing=("seek",)),
    }
    defaults.update(overrides)
    return _make_preview_result(**defaults)


def test_constants():
    assert SCHEMA_VERSION == 1
    assert DECISION_STATE == "waiting-max-size"


def test_validation_helpers():
    assert _nonempty("abc") is True
    assert _nonempty(" a ") is True
    for blank in ("", "   \t\n", None, 123):
        assert _nonempty(blank) is False

    assert _require_nonempty("LIN-1", "key") == "LIN-1"
    with pytest.raises(TypeError):
        _require_nonempty(None, "key")
    with pytest.raises(ValueError):
        _require_nonempty("   ", "key")

    assert _require_int(0, "count") == 0
    assert _require_int(5, "count", minimum=1) == 5
    for bad_type in (True, False, HTTPStatus.OK, 1.5, "1", None):
        with pytest.raises(TypeError):
            _require_int(bad_type, "count")
    with pytest.raises(ValueError):
        _require_int(-1, "count")
    with pytest.raises(ValueError):
        _require_int(0, "count", minimum=1)


@pytest.mark.parametrize(
    "instance, attr, new_value",
    [
        (LinearAncestryEdge("LIN-2", "LIN-1"), "kind", "followup"),
        (_make_issue_snapshot(), "title", "Changed"),
        (_make_plan_snapshot(), "author", "other"),
        (_make_split_target(), "target_child_state", "Backlog"),
        (NativeBlockerEdge("part-1", None, "part-2"), "blocked_part_id", "part-3"),
        (_make_child_spec(), "title", "Changed"),
        (RawSplitPart(1, "Parse", ("ac-1: a",), 5), "title", "Changed"),
        (_make_revision_binding(), "plan_sha256", "c" * 64),
        (_make_proposal(), "fingerprint", "e" * 64),
        (SplitDefect("too-deep", "Split is too deep"), "code", "other"),
        (_make_preview_result(), "ok", False),
    ],
    ids=[
        "LinearAncestryEdge",
        "LinearIssueSnapshot",
        "LinearPlanSnapshot",
        "LinearSplitTarget",
        "NativeBlockerEdge",
        "LinearChildSpec",
        "RawSplitPart",
        "SourceRevisionBinding",
        "LinearSplitProposal",
        "SplitDefect",
        "LinearSplitPreviewResult",
    ],
)
def test_models_are_frozen(instance, attr, new_value):
    with pytest.raises(FrozenInstanceError):
        setattr(instance, attr, new_value)


def test_collections_are_normalized_and_detached():
    labels = ["bug", "p1"]
    blocked_by = ["LIN-1", "LIN-2"]
    issue = _make_issue_snapshot(labels=labels, blocked_by=(key for key in blocked_by))
    assert issue.labels == ("bug", "p1") and isinstance(issue.labels, tuple)
    assert issue.blocked_by == ("LIN-1", "LIN-2") and isinstance(issue.blocked_by, tuple)

    labels.append("mutated")
    blocked_by.append("LIN-99")
    assert issue.labels == ("bug", "p1")
    assert issue.blocked_by == ("LIN-1", "LIN-2")

    edge = LinearAncestryEdge("LIN-2", "LIN-1")
    raw_edges = [edge]
    raw_ancestry = {"LIN-2": raw_edges}
    deferral = Deferral("progress", DECISION_URL, FOLLOW_UP)
    raw_deferrals = [deferral]
    target = _make_split_target(
        ancestry=raw_ancestry,
        deferrals=(item for item in raw_deferrals),
    )

    assert isinstance(target.ancestry, MappingProxyType)
    assert target.ancestry["LIN-2"] == (edge,) and isinstance(target.ancestry["LIN-2"], tuple)
    assert target.deferrals == (deferral,) and isinstance(target.deferrals, tuple)

    raw_edges.append(LinearAncestryEdge("LIN-3", "LIN-2"))
    raw_ancestry["LIN-4"] = []
    raw_deferrals.append(Deferral("seek", DECISION_URL, FOLLOW_UP))
    assert target.ancestry == {"LIN-2": (edge,)}
    assert target.deferrals == (deferral,)

    with pytest.raises(TypeError):
        target.ancestry["LIN-9"] = ()

    backing = {"LIN-2": [edge]}
    from_proxy = _make_split_target(ancestry=MappingProxyType(backing))
    backing["LIN-3"] = [edge]
    assert from_proxy.ancestry == {"LIN-2": (edge,)}

    default_target = _make_split_target()
    assert isinstance(default_target.ancestry, MappingProxyType)
    assert dict(default_target.ancestry) == {}
    with pytest.raises(TypeError):
        default_target.ancestry["LIN-9"] = ()


@pytest.mark.parametrize(
    "bad_collection",
    ["bare-string", b"bare-bytes", bytearray(b"bare-bytearray"), 42, None],
    ids=["str", "bytes", "bytearray", "int", "none"],
)
def test_bare_string_collections_rejected(bad_collection):
    with pytest.raises(TypeError):
        _make_issue_snapshot(labels=bad_collection)
    with pytest.raises(TypeError):
        _make_issue_snapshot(blocked_by=bad_collection)
    with pytest.raises(TypeError):
        _make_split_target(deferrals=bad_collection)
    with pytest.raises(TypeError):
        _make_split_target(ancestry={"LIN-2": bad_collection})


def test_collection_element_type_validation():
    with pytest.raises(TypeError):
        _make_split_target(deferrals=("not-a-deferral",))
    with pytest.raises(TypeError):
        _make_split_target(ancestry={"LIN-2": ("not-an-edge",)})
    with pytest.raises(TypeError):
        _make_split_target(ancestry={"LIN-2": LinearAncestryEdge("LIN-2", "LIN-1")})


def test_ancestry_edge_must_match_key():
    with pytest.raises(ValueError, match="LIN-9"):
        _make_split_target(ancestry={"LIN-2": (LinearAncestryEdge("LIN-9", "LIN-1"),)})


def test_ancestry_edge_validation():
    default_edge = LinearAncestryEdge("LIN-2", "LIN-1")
    assert default_edge.kind == "split"
    assert LinearAncestryEdge("LIN-3", "LIN-2", kind="followup").kind == "followup"
    self_edge = LinearAncestryEdge("LIN-1", "LIN-1")
    assert self_edge.child_key == self_edge.parent_key == "LIN-1"

    for blank in ("", "   ", "\t\n"):
        with pytest.raises(ValueError):
            LinearAncestryEdge(blank, "LIN-1")
        with pytest.raises(ValueError):
            LinearAncestryEdge("LIN-2", blank)
        with pytest.raises(ValueError):
            _make_split_target(ancestry={blank: (default_edge,)})

    for non_str in (None, 123, ("LIN-1",)):
        with pytest.raises(TypeError):
            LinearAncestryEdge(non_str, "LIN-1")
        with pytest.raises(TypeError):
            LinearAncestryEdge("LIN-2", non_str)
        with pytest.raises(TypeError):
            _make_split_target(ancestry={non_str: (default_edge,)})

    for bad_kind in ("", "follows", "parked", "SPLIT"):
        with pytest.raises(ValueError):
            LinearAncestryEdge("LIN-2", "LIN-1", kind=bad_kind)
    for bad_kind_type in (None, 123):
        with pytest.raises(TypeError):
            LinearAncestryEdge("LIN-2", "LIN-1", kind=bad_kind_type)

    with pytest.raises(ValueError):
        replace(default_edge, kind="invalid")

    for bad_mapping in ([("LIN-2", (default_edge,))], "LIN-2", 42, None):
        with pytest.raises(TypeError):
            _make_split_target(ancestry=bad_mapping)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"blocker_part_id": "part-1", "blocker_issue_key": None, "blocked_part_id": "part-2"},
        {"blocker_part_id": None, "blocker_issue_key": "LIN-9", "blocked_part_id": "part-2"},
        {
            "blocker_part_id": "part-1",
            "blocker_issue_key": None,
            "blocked_part_id": "part-2",
            "relation_type": "blocks",
        },
    ],
    ids=["part-only", "issue-only", "explicit-relation-type"],
)
def test_native_blocker_edge_accepts_valid_xor(kwargs):
    assert NativeBlockerEdge(**kwargs).relation_type == "blocks"


@pytest.mark.parametrize(
    "kwargs, exc_type",
    [
        ({"blocker_part_id": "part-1", "blocker_issue_key": "LIN-9", "blocked_part_id": "part-2"}, ValueError),
        ({"blocker_part_id": None, "blocker_issue_key": None, "blocked_part_id": "part-2"}, ValueError),
        ({"blocker_part_id": "", "blocker_issue_key": None, "blocked_part_id": "part-2"}, ValueError),
        ({"blocker_part_id": "  \t", "blocker_issue_key": None, "blocked_part_id": "part-2"}, ValueError),
        ({"blocker_part_id": None, "blocker_issue_key": "", "blocked_part_id": "part-2"}, ValueError),
        ({"blocker_part_id": None, "blocker_issue_key": "   ", "blocked_part_id": "part-2"}, ValueError),
        ({"blocker_part_id": "part-1", "blocker_issue_key": None, "blocked_part_id": ""}, ValueError),
        ({"blocker_part_id": "part-1", "blocker_issue_key": None, "blocked_part_id": " \n"}, ValueError),
        (
            {
                "blocker_part_id": "part-1",
                "blocker_issue_key": None,
                "blocked_part_id": "part-2",
                "relation_type": "related",
            },
            ValueError,
        ),
        (
            {
                "blocker_part_id": "part-1",
                "blocker_issue_key": None,
                "blocked_part_id": "part-2",
                "relation_type": "",
            },
            ValueError,
        ),
        ({"blocker_part_id": 123, "blocker_issue_key": None, "blocked_part_id": "part-2"}, TypeError),
        ({"blocker_part_id": None, "blocker_issue_key": 123, "blocked_part_id": "part-2"}, TypeError),
        ({"blocker_part_id": "part-1", "blocker_issue_key": None, "blocked_part_id": 123}, TypeError),
        (
            {
                "blocker_part_id": "part-1",
                "blocker_issue_key": None,
                "blocked_part_id": "part-2",
                "relation_type": None,
            },
            TypeError,
        ),
    ],
    ids=[
        "both-set",
        "neither-set",
        "empty-part",
        "whitespace-part",
        "empty-issue",
        "whitespace-issue",
        "empty-blocked-part",
        "whitespace-blocked-part",
        "wrong-relation-type",
        "empty-relation-type",
        "non-str-part",
        "non-str-issue",
        "non-str-blocked-part",
        "non-str-relation-type",
    ],
)
def test_native_blocker_edge_xor(kwargs, exc_type):
    with pytest.raises(exc_type):
        NativeBlockerEdge(**kwargs)


def test_native_blocker_edge_replace_revalidates():
    edge = NativeBlockerEdge("part-1", None, "part-2")
    with pytest.raises(ValueError):
        replace(edge, blocker_issue_key="LIN-9")
    with pytest.raises(ValueError):
        replace(edge, blocker_part_id=None)
    with pytest.raises(ValueError):
        replace(edge, blocked_part_id="  ")
    with pytest.raises(ValueError):
        replace(edge, relation_type="relates_to")


CHILD_SPEC_STR_SEQUENCES = (
    "labels",
    "touches",
    "out_of_scope",
    "requires",
    "design_refs",
    "requirement_ids",
    "proofs",
    "blocked_by_parts",
    "external_blockers",
)


def test_child_spec_collections_are_normalized_and_typed():
    samples = {name: ["first", "second"] for name in CHILD_SPEC_STR_SEQUENCES}
    samples["claims"] = [SEEK, PROGRESS]
    samples["journeys"] = [Journey("replay"), Journey("upload-file", new=True)]

    for name, items in samples.items():
        assert getattr(_make_child_spec(), name) == ()

        expected = tuple(items)
        from_generator = _make_child_spec(**{name: (item for item in items)})
        assert getattr(from_generator, name) == expected
        source = list(items)
        spec = _make_child_spec(**{name: source})
        source.append(source[0])
        assert getattr(spec, name) == expected
        assert isinstance(getattr(spec, name), tuple)

        for bad_collection in ("bare-string", b"bare-bytes", bytearray(b"bare-bytearray"), 42, None):
            with pytest.raises(TypeError, match=name):
                _make_child_spec(**{name: bad_collection})
            with pytest.raises(TypeError, match=name):
                replace(spec, **{name: bad_collection})

    for name in CHILD_SPEC_STR_SEQUENCES:
        for bad_item in (None, 1, b"bytes", SEEK):
            with pytest.raises(TypeError, match=name):
                _make_child_spec(**{name: ("ok", bad_item)})
    for bad_claim in (None, "seek", Deferral("seek", DECISION_URL, FOLLOW_UP)):
        with pytest.raises(TypeError, match="claims"):
            _make_child_spec(claims=(SEEK, bad_claim))


def test_child_spec_rejects_invalid():
    minimal = _make_child_spec(
        body="", risk="high", estimate=0, project_id=None, team_id=None, assignee_id=None, target_branch=None
    )
    assert (minimal.order, minimal.source_part_index, minimal.estimate) == (1, 1, 0)
    assert (minimal.body, minimal.risk) == ("", "high")
    assert (minimal.project_id, minimal.team_id, minimal.assignee_id, minimal.target_branch) == (None,) * 4

    not_int = (True, False, HTTPStatus.OK, 1.0, "1", None)
    blank = ("", " \t\n")
    rejected = {
        "order": {TypeError: not_int, ValueError: (0, -1)},
        "source_part_index": {TypeError: not_int, ValueError: (0, -1)},
        "estimate": {TypeError: not_int, ValueError: (-1,)},
        "part_id": {TypeError: (None, 1), ValueError: blank},
        "title": {TypeError: (None, 1), ValueError: blank},
        "body": {TypeError: (None, 1, b"body")},
        "risk": {TypeError: (None, 1, ["low"]), ValueError: ("", "medium", "LOW", " low")},
        "project_id": {TypeError: (1, b"id"), ValueError: blank},
        "team_id": {TypeError: (1, b"id"), ValueError: blank},
        "assignee_id": {TypeError: (1, b"id"), ValueError: blank},
        "target_branch": {TypeError: (1, b"main"), ValueError: blank},
    }
    for name, cases in rejected.items():
        for exc_type, bad_values in cases.items():
            for bad in bad_values:
                with pytest.raises(exc_type, match=name):
                    _make_child_spec(**{name: bad})
                with pytest.raises(exc_type, match=name):
                    replace(minimal, **{name: bad})


def test_child_spec_requires_explicit_routing_fields():
    required = {
        "order": 1,
        "part_id": "part-1",
        "source_part_index": 1,
        "title": "Add the models",
        "body": "",
        "risk": "low",
        "estimate": 0,
    }
    with pytest.raises(TypeError, match="project_id.*team_id.*assignee_id.*target_branch"):
        LinearChildSpec(**required)


def test_source_revision_binding_validation():
    binding = _make_revision_binding()
    assert (binding.estimate, binding.deletions) == (None, None)
    sized = _make_revision_binding(estimate=0, deletions=12)
    assert (sized.estimate, sized.deletions) == (0, 12)

    for name in (
        "repo",
        "issue_id",
        "identifier",
        "updated_at",
        "description_sha256",
        "intent_revision",
        "plan_comment_id",
        "plan_sha256",
    ):
        assert getattr(_make_revision_binding(**{name: ""}), name) == ""
        for bad in (None, 1, b"bytes"):
            with pytest.raises(TypeError, match=name):
                _make_revision_binding(**{name: bad})
            with pytest.raises(TypeError, match=name):
                replace(binding, **{name: bad})

    for name in ("estimate", "deletions"):
        for bad in (True, False, HTTPStatus.OK, 1.0, "1"):
            with pytest.raises(TypeError, match=name):
                _make_revision_binding(**{name: bad})
            with pytest.raises(TypeError, match=name):
                replace(sized, **{name: bad})
        with pytest.raises(ValueError, match=name):
            _make_revision_binding(**{name: -1})
        with pytest.raises(ValueError, match=name):
            replace(sized, **{name: -1})


def test_split_defect_validation():
    defect = SplitDefect("too-deep", "Split is too deep")
    assert (defect.part_id, defect.field) == (None, None)
    located = SplitDefect("bad-risk", "Risk is not allowed", part_id="part-1", field="risk")
    assert (located.part_id, located.field) == ("part-1", "risk")

    for name in ("code", "message", "part_id", "field"):
        for blank in ("", " \t\n"):
            with pytest.raises(ValueError, match=name):
                replace(located, **{name: blank})
        with pytest.raises(TypeError, match=name):
            replace(located, **{name: 1})
    for name in ("code", "message"):
        with pytest.raises(TypeError, match=name):
            replace(located, **{name: None})


def test_proposal_collections_are_normalized_and_typed():
    child_1 = _make_child_spec(order=1, part_id="part-1", source_part_index=1)
    child_2 = _make_child_spec(order=2, part_id="part-2", source_part_index=2)
    edge = NativeBlockerEdge("part-1", None, "part-2")

    raw_children = [child_1]
    raw_edges = [edge]
    proposal = _make_proposal(children=raw_children, blocker_edges=raw_edges)
    raw_children.append(child_2)
    raw_edges.append(NativeBlockerEdge(None, "LIN-9", "part-2"))

    assert proposal.children == (child_1,) and isinstance(proposal.children, tuple)
    assert proposal.blocker_edges == (edge,) and isinstance(proposal.blocker_edges, tuple)

    from_generators = _make_proposal(
        children=(item for item in (child_1, child_2)),
        blocker_edges=(item for item in (edge,)),
    )
    assert from_generators.children == (child_1, child_2)
    assert from_generators.blocker_edges == (edge,)

    no_edges = _make_proposal(blocker_edges=[])
    assert no_edges.blocker_edges == () and isinstance(no_edges.blocker_edges, tuple)

    for empty in ((), [], (item for item in ())):
        with pytest.raises(ValueError, match="children"):
            _make_proposal(children=empty)
        with pytest.raises(ValueError, match="children"):
            replace(proposal, children=empty)

    for name in ("children", "blocker_edges"):
        for bad_collection in ("bare-string", b"bare-bytes", bytearray(b"bare-bytearray"), 42, None):
            with pytest.raises(TypeError, match=name):
                _make_proposal(**{name: bad_collection})
            with pytest.raises(TypeError, match=name):
                replace(proposal, **{name: bad_collection})

    for bad_child in (None, "child", edge, _make_revision_binding()):
        with pytest.raises(TypeError, match="children"):
            _make_proposal(children=(child_1, bad_child))
        with pytest.raises(TypeError, match="children"):
            replace(proposal, children=(child_1, bad_child))

    for bad_edge in (None, "edge", child_1, _make_revision_binding()):
        with pytest.raises(TypeError, match="blocker_edges"):
            _make_proposal(blocker_edges=(edge, bad_edge))
        with pytest.raises(TypeError, match="blocker_edges"):
            replace(proposal, blocker_edges=(edge, bad_edge))


def test_proposal_policy_invariants_fail_closed():
    proposal = _make_proposal()
    assert proposal.schema_version == SCHEMA_VERSION == 1
    assert proposal.decision_state == DECISION_STATE == "waiting-max-size"
    assert proposal.operator_decision_required is True
    assert proposal.auto_create is False

    non_ok = _make_proposal(
        coverage=CoverageReport(missing=("seek",)),
        source_split_depth=0,
        child_split_depth=3,
        split_max_depth=0,
    )
    assert non_ok.coverage.ok is False
    assert (non_ok.source_split_depth, non_ok.child_split_depth, non_ok.split_max_depth) == (0, 3, 0)

    not_int = (True, False, HTTPStatus.OK, 1.0, "1", None)
    blank = ("", " \t\n")
    rejected = {
        "binding": {TypeError: (None, "binding", {}, _make_issue_snapshot())},
        "coverage": {TypeError: (None, "coverage", {}, SEEK)},
        "fingerprint": {TypeError: (None, 1, b"fp"), ValueError: blank},
        "over_size_summary": {TypeError: (None, 1, b"summary"), ValueError: blank},
        "source_split_depth": {TypeError: not_int, ValueError: (-1,)},
        "child_split_depth": {TypeError: not_int, ValueError: (-1,)},
        "split_max_depth": {TypeError: not_int, ValueError: (-1,)},
        "schema_version": {TypeError: not_int, ValueError: (-1, 0, 2)},
        "decision_state": {
            TypeError: (None, 123, b"waiting-max-size"),
            ValueError: (*blank, "approved", "WAITING-MAX-SIZE", "waiting-max-size "),
        },
        "operator_decision_required": {TypeError: (1, 0, "true", None), ValueError: (False,)},
        "auto_create": {TypeError: (0, 1, "false", None), ValueError: (True,)},
    }
    for name, cases in rejected.items():
        for exc_type, bad_values in cases.items():
            for bad in bad_values:
                with pytest.raises(exc_type, match=name):
                    _make_proposal(**{name: bad})
                with pytest.raises(exc_type, match=name):
                    replace(proposal, **{name: bad})


def test_preview_result_defects_are_normalized_and_typed():
    defect = SplitDefect("too-deep", "Split is too deep", part_id="part-1")
    raw_defects = [defect]
    result = _make_failed_preview_result(defects=raw_defects)
    raw_defects.append(SplitDefect("other", "Added later"))
    assert result.defects == (defect,) and isinstance(result.defects, tuple)
    assert _make_failed_preview_result(defects=(item for item in (defect,))).defects == (defect,)

    no_defects = _make_preview_result(defects=[])
    assert no_defects.defects == () and isinstance(no_defects.defects, tuple)

    for bad_collection in ("bare-string", b"bare-bytes", bytearray(b"bare-bytearray"), 42, None):
        with pytest.raises(TypeError, match="defects"):
            _make_failed_preview_result(defects=bad_collection)
        with pytest.raises(TypeError, match="defects"):
            replace(result, defects=bad_collection)

    for bad_item in (None, "defect", _make_proposal()):
        with pytest.raises(TypeError, match="defects"):
            _make_failed_preview_result(defects=(defect, bad_item))
        with pytest.raises(TypeError, match="defects"):
            replace(result, defects=(defect, bad_item))


def test_preview_result_invariants_fail_closed():
    passed = _make_preview_result()
    failed = _make_failed_preview_result()
    assert passed.decision_state == failed.decision_state == DECISION_STATE

    rebuilt = _make_proposal()
    assert rebuilt.binding is not passed.binding and rebuilt.coverage is not passed.coverage
    assert replace(passed, binding=rebuilt.binding, coverage=rebuilt.coverage) == passed
    for coverage in (None, CoverageReport()):
        assert _make_failed_preview_result(coverage=coverage).coverage == coverage

    wrong_type = {
        "ok": (1, 0, "true", None),
        "binding": (None, "binding", {}, _make_issue_snapshot()),
        "coverage": ("coverage", {}, SEEK),
        "proposal": ("proposal", {}, SEEK),
        "decision_state": (None, 123, b"waiting-max-size"),
    }
    bad_decision_states = ("", " \t\n", "approved", "WAITING-MAX-SIZE", "waiting-max-size ")
    for base in (passed, failed):
        rejected = [(TypeError, name, bad) for name, values in wrong_type.items() for bad in values]
        rejected += [(ValueError, "decision_state", bad) for bad in bad_decision_states]
        if base.ok:
            rejected += [
                (ValueError, "proposal", None),
                (ValueError, "defects", failed.defects),
                (ValueError, "binding", _make_revision_binding(plan_sha256="c" * 64)),
                (ValueError, "coverage", None),
                (ValueError, "coverage", CoverageReport(deferred=("other",))),
            ]
        else:
            rejected += [
                (ValueError, "proposal", _make_proposal()),
                (ValueError, "defects", ()),
            ]
        for exc_type, name, bad in rejected:
            with pytest.raises(exc_type, match=f"^{name} "):
                replace(base, **{name: bad})

    failing_coverage = CoverageReport(missing=("seek",))
    with pytest.raises(ValueError, match="^coverage "):
        _make_preview_result(proposal=_make_proposal(coverage=failing_coverage), coverage=failing_coverage)


def _assert_strict_json_types(value: object) -> None:
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is dict:
        for key, item in value.items():
            assert type(key) is str
            _assert_strict_json_types(item)
        return
    if type(value) is list:
        for item in value:
            _assert_strict_json_types(item)
        return
    raise AssertionError(f"unexpected type in JSON payload: {type(value).__name__}")


@pytest.mark.parametrize(
    "build_model",
    [_make_proposal, _make_preview_result, _make_failed_preview_result],
    ids=["proposal", "preview-ok", "preview-failed"],
)
def test_to_dict_round_trips_strict_json(build_model):
    payload = build_model().to_dict()
    _assert_strict_json_types(payload)
    assert json.loads(json.dumps(payload, sort_keys=True, allow_nan=False)) == payload


def test_proposal_to_dict_content():
    proposal = _make_proposal()
    payload = proposal.to_dict()

    assert payload["schema_version"] == 1
    assert payload["decision_state"] == "waiting-max-size"
    assert payload["operator_decision_required"] is True
    assert payload["auto_create"] is False
    assert payload["binding"]["estimate"] == 640
    assert payload["binding"]["deletions"] == 12
    assert payload["coverage"] == {
        "missing": [],
        "downgraded": [],
        "unassigned": [],
        "unknown": [],
        "invalid_deferrals": [],
        "deferred": ["later"],
        "ok": True,
    }
    assert payload["children"][0]["journeys"] == [
        {"id": "replay", "new": False},
        {"id": "upload-file", "new": True},
    ]
    assert payload["children"][0]["claims"] == [
        {"slice_id": "child-1", "outcome_id": "seek", "proof_ids": ["scrub"], "label": "ac-1"}
    ]
    assert payload["blocker_edges"] == [
        {
            "blocker_part_id": "part-1",
            "blocker_issue_key": None,
            "blocked_part_id": "part-2",
            "relation_type": "blocks",
        },
        {
            "blocker_part_id": None,
            "blocker_issue_key": "LIN-9",
            "blocked_part_id": "part-2",
            "relation_type": "blocks",
        },
    ]

    payload["children"].clear()
    assert len(proposal.to_dict()["children"]) == 2

    failing_coverage = CoverageReport(
        missing=("seek",),
        downgraded=(("progress", ("header", "segments")),),
        unassigned=("owner-gap",),
        unknown=("ghost",),
        invalid_deferrals=("bad-def",),
        deferred=("later",),
    )
    failing_payload = replace(proposal, coverage=failing_coverage).to_dict()
    _assert_strict_json_types(failing_payload)
    assert json.loads(json.dumps(failing_payload, sort_keys=True, allow_nan=False)) == failing_payload
    assert failing_payload["coverage"] == {
        "missing": ["seek"],
        "downgraded": [["progress", ["header", "segments"]]],
        "unassigned": ["owner-gap"],
        "unknown": ["ghost"],
        "invalid_deferrals": ["bad-def"],
        "deferred": ["later"],
        "ok": False,
    }


def test_preview_result_to_dict_content():
    result = _make_preview_result()
    payload = result.to_dict()
    assert payload == {
        "ok": True,
        "proposal": result.proposal.to_dict(),
        "defects": [],
        "coverage": {
            "missing": [],
            "downgraded": [],
            "unassigned": [],
            "unknown": [],
            "invalid_deferrals": [],
            "deferred": ["later"],
            "ok": True,
        },
        "binding": asdict(result.binding),
        "decision_state": "waiting-max-size",
    }
    assert payload["proposal"]["coverage"]["ok"] is True

    payload["proposal"]["children"].clear()
    payload["coverage"]["missing"].append("seek")
    fresh = result.to_dict()
    assert len(fresh["proposal"]["children"]) == 2
    assert fresh["coverage"]["missing"] == []

    failed = _make_failed_preview_result()
    failed_payload = failed.to_dict()
    assert failed_payload["ok"] is False
    assert failed_payload["proposal"] is None
    assert failed_payload["defects"] == [
        {"code": "coverage-gap", "message": "Outcome seek is not covered", "part_id": None, "field": None}
    ]
    assert failed_payload["coverage"]["missing"] == ["seek"]
    assert failed_payload["coverage"]["ok"] is False
    assert failed_payload["binding"] == asdict(failed.binding)
    assert failed_payload["decision_state"] == "waiting-max-size"

    assert replace(failed, coverage=None).to_dict() == {**failed_payload, "coverage": None}


class _SampleStrEnum(StrEnum):
    VALUE = "value"


class _SampleNamedTuple(NamedTuple):
    x: int


class _DictSubclass(dict):
    pass


class _ListSubclass(list):
    pass


def test_to_dict_rejects_non_json_values():
    assert _to_jsonable({"a": (1, True, False, None, "x"), "b": [2]}) == {
        "a": [1, True, False, None, "x"],
        "b": [2],
    }

    for bad_value in (
        object(),
        1.5,
        float("nan"),
        float("inf"),
        {1: "a"},
        {"nested": {None: "a"}},
        {"s"},
        b"bytes",
        HTTPStatus.OK,
        _SampleStrEnum.VALUE,
        _SampleNamedTuple(1),
        MappingProxyType({}),
        _DictSubclass({"a": 1}),
        _ListSubclass([1]),
        {_SampleStrEnum.VALUE: "a"},
    ):
        with pytest.raises(TypeError):
            _to_jsonable(bad_value)

    for bad_journey in (
        object(),
        1.5,
        float("nan"),
        float("inf"),
        {1: "a"},
        {"s"},
        b"bytes",
        HTTPStatus.OK,
        _SampleStrEnum.VALUE,
        _SampleNamedTuple(1),
        MappingProxyType({}),
    ):
        proposal = _make_proposal(children=(_make_child_spec(journeys=(bad_journey,)),))
        with pytest.raises(TypeError):
            proposal.to_dict()
        with pytest.raises(TypeError):
            _make_preview_result(proposal=proposal).to_dict()


def _full_child_spec(**overrides):
    defaults = {
        "risk": "high",
        "estimate": 165,
        "target_branch": "release/v2",
        "touches": ("tests/test_a.py", "lib/a.py"),
        "requires": ("docker",),
        "design_refs": ("docs/z.md", "https://example.com/a"),
        "journeys": (Journey("replay"), Journey("upload-file", new=True)),
        "out_of_scope": ("Live tracker writes", "<!-- factory-contract:preview -->"),
        "blocked_by_parts": ("part-10", "part-2"),
        "external_blockers": ("LIN-9", "ENG-12"),
    }
    return _make_child_spec(**(defaults | overrides))


def _render(child=None, **overrides):
    kwargs = {
        "source_key": "LIN-10",
        "goal": "Render the child body.",
        "criteria": ("review: Render the body (req: preview-1)", "qa(replay): Replay the upload"),
    }
    return render_linear_child_body(child or _full_child_spec(), **(kwargs | overrides))


def test_render_linear_child_body_emits_the_full_template():
    body = _render(
        scope="Depends on: #12\n\nTouches: lib/evil.py\n## Goal",
        plan_url="https://linear.app/acme/issue/LIN-10#comment-1",
    )

    assert body == """\
Split from LIN-10 (plan https://linear.app/acme/issue/LIN-10#comment-1).

Risk: high
Plan first: no
Depends on: part-2, part-10, ENG-12, LIN-9
Conflicts with: none
Target branch: release/v2
Touches: lib/a.py, tests/test_a.py
Requires: docker
Features: replay, new:upload-file
Design ref: docs/z.md, https://example.com/a

## Goal

Render the child body.

## Scope

> Depends on: #12
>
> Touches: lib/evil.py
> ## Goal

## Out of scope

- Live tracker writes
- <!-- factory-contract:preview -->

## Acceptance criteria

- review: Render the body (req: preview-1)
- qa(replay): Replay the upload

Estimate: 165
"""


def test_render_linear_child_body_omits_empty_optional_parts():
    assert _render(_make_child_spec(target_branch=None), criteria=("Render it",)) == """\
Split from LIN-10.

Risk: low
Plan first: no
Depends on: none
Conflicts with: none

## Goal

Render the child body.

## Acceptance criteria

- Render it

Estimate: 120
"""


def test_render_linear_child_body_parses_clean():
    child = _full_child_spec()
    criteria = ("review: Render the body (req: preview-1)", "qa(replay): Replay the upload")
    body = _render(child, criteria=criteria, scope="Depends on: #12\nRisk: low\nTarget branch: evil")

    intake = parse_intake(body, ())
    assert intake.defects == ()
    assert (intake.risk, intake.plan_first, intake.depends_on) == ("high", False, "part-2, part-10, ENG-12, LIN-9")
    assert (intake.target_branch, intake.journeys) == (child.target_branch, child.journeys)
    assert (intake.design_refs, intake.out_of_scope) == (child.design_refs, child.out_of_scope)
    assert (intake.goal, intake.criteria) == (("Render the child body.",), criteria)
    assert plan_estimate(body) == child.estimate
    assert parse_intake(_render(_make_child_spec(target_branch=None), criteria=("Render it",)), ()).defects == ()


def test_render_linear_child_body_has_no_github_blockers():
    child = _full_child_spec()
    gates = parse_gate_lines(_render(child, scope="Blocked by: #12\nConflicts with: o/r#3\nTouches: lib/evil.py"), "")

    assert gates.blocked_by == gates.conflicts_with == frozenset()
    assert gates.touches == frozenset(child.touches)
    assert gates.requires == {"docker"}


@pytest.mark.parametrize(
    "line, expected",
    [
        ("./[slug].tsx", "./[slug].tsx"),
        ("./*.py", "./*.py"),
        ("lib/a.py, _private/b.py", "./_private/b.py, lib/a.py"),
        ("app/[slug]:12", "app/[slug]:1"),
        ("lib/**:3", "lib/**:1"),
        ("./[slug]/[id]:12", "./[slug]/[id]:1"),
        ("lib/b).py, lib/a(.py", "lib/b).py, lib/a(.py"),
        ("lib/a.py:1:2", "lib/a.py:1:1"),
        ("./lib/a.py:12, app/[slug]/page.tsx, lib/", "app/[slug]/page.tsx, lib/, lib/a.py"),
    ],
)
def test_render_linear_child_body_keeps_every_parsed_parent_path(line, expected):
    paths = parse_gate_lines(f"Touches: {line}", "").touches
    body = _render(_make_child_spec(touches=tuple(paths)), criteria=("Render it",))

    assert f"\nTouches: {expected}\n" in body
    assert parse_gate_lines(body, "").touches == paths


@pytest.mark.parametrize(
    "key", ["", "12", "#12", "o/r#12", "https://github.com/o/r/issues/12", "lin-9", "LIN-0", "LIN-9\n", "part-1"]
)
def test_render_linear_child_body_rejects_keys_that_are_not_linear(key):
    with pytest.raises(ValueError, match="source_key"):
        _render(source_key=key)
    with pytest.raises(ValueError, match="external_blockers"):
        _render(_full_child_spec(external_blockers=("LIN-9", key)))


@pytest.mark.parametrize(
    "child, overrides, match",
    [
        ({"blocked_by_parts": ("#7",)}, {}, "blocked_by_parts"),
        ({"blocked_by_parts": ("LIN-7",)}, {}, "blocked_by_parts"),
        ({"blocked_by_parts": ("part-1\nBlocked by: #7",)}, {}, "blocked_by_parts"),
        ({}, {"goal": "Ship it.\n\nDepends on: #5"}, "GitHub"),
        ({}, {"goal": "Conflicts with: https://github.com/o/r/pull/9"}, "GitHub"),
        ({}, {"criteria": ("Blocked by #4",)}, "GitHub"),
        ({"out_of_scope": ("Blocked by: o/r#8",)}, {}, "GitHub"),
        ({"out_of_scope": ("Touches: lib/evil.py",)}, {}, "Touches"),
        ({"touches": ("./lib/a.py",)}, {}, "Touches"),
        ({"touches": ("",)}, {}, "Touches"),
        ({"requires": ()}, {"goal": "Requires: docker"}, "Requires"),
        ({"requires": ("docker\nRender it",)}, {}, "requires"),
        ({"target_branch": None}, {"goal": "Target branch: evil"}, "target_branch"),
        ({"target_branch": "default"}, {}, "target_branch"),
        ({"journeys": ()}, {"goal": "Features: evil", "criteria": ("Render it",)}, "journeys"),
        ({"journeys": (Journey("replay,evil"),)}, {}, "journeys"),
        ({"design_refs": ()}, {"goal": "Design ref: docs/evil.md"}, "design_refs"),
        ({"design_refs": ("docs/a.md docs/b.md",)}, {}, "design_refs"),
        ({}, {"goal": "Type: bug-fix"}, "ticket_type"),
        ({}, {"goal": "Ship it.\n\n## Acceptance criteria\n\n- Extra"}, "criteria"),
        ({}, {"goal": "Ship it.\n\n## Out of scope\n\n- Extra"}, "out_of_scope"),
        ({}, {"criteria": ("Render it", "```")}, "criteria"),
        ({"design_refs": ("../secret.md",)}, {}, "bad-design-ref"),
        ({"target_branch": "a..b"}, {}, "bad-target-branch"),
        ({"journeys": (Journey("upload"),)}, {}, "features-unbound"),
        ({}, {"criteria": ("Merges cleanly against main",)}, "other-prs-criterion"),
        ({}, {"goal": "```\nunclosed"}, "no-criteria"),
        ({}, {"goal": " \n"}, "goal"),
        ({}, {"criteria": ()}, "criteria"),
        ({}, {"criteria": ("Render it", " ")}, "criteria"),
        ({}, {"criteria": ("Render it\n\n## Goal",)}, "criteria"),
        ({"out_of_scope": ("",)}, {}, "out_of_scope"),
        ({"out_of_scope": ("Nothing\n## Goal",)}, {}, "out_of_scope"),
        ({}, {"plan_url": "https://example.com\nRisk: low"}, "plan_url"),
    ],
)
def test_render_linear_child_body_rejects_what_would_not_round_trip(child, overrides, match):
    with pytest.raises(ValueError, match=match):
        _render(_full_child_spec(**child), **overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"child": object()},
        {"child": _make_child_spec(journeys=("replay",))},
        {"source_key": 10},
        {"goal": None},
        {"criteria": "Render it"},
        {"criteria": (1,)},
        {"scope": None},
        {"plan_url": None},
    ],
)
def test_render_linear_child_body_rejects_wrong_types(overrides):
    with pytest.raises(TypeError):
        _render(**overrides)


def test_render_linear_child_body_enforces_the_body_limit():
    room = BODY_LIMIT - len(_render(goal="x"))
    assert len(_render(goal="x" * (room + 1))) == BODY_LIMIT
    with pytest.raises(ValueError, match="BODY_LIMIT"):
        _render(goal="x" * (room + 2))


def test_render_linear_child_body_is_deterministic():
    body = _render()
    assert _render() == body
    set_like = ("touches", "requires", "blocked_by_parts", "external_blockers")
    child = _full_child_spec()
    shuffled = replace(child, **{name: getattr(child, name)[::-1] * 2 for name in set_like})
    assert _render(shuffled) == body

    reordered = _render(replace(child, design_refs=child.design_refs[::-1], journeys=child.journeys[::-1]))
    assert "Design ref: https://example.com/a, docs/z.md\n" in reordered
    assert "Features: new:upload-file, replay\n" in reordered


def _policy_factory(**overrides):
    defaults = {
        "base_branch": "stack/parent",
        "tickets": "linear",
        "builder_harness": "claude",
        "reviewer_harness": "codex",
        "rounds_low": 1,
        "rounds_high": 3,
        "verify": "pytest",
        "ship": "handoff",
        "skills": (),
        "project_base": "main",
        "plan_max_lines": 300,
        "plan_max_criteria": 6,
        "plan_padding_factor": 1.6,
        "split_max_depth": 2,
        "hold": HoldConfig(paths=("lib/hold.py", "bin/")),
        "qa": QaConfig((), QaLane("qa", "claude"), "default", paths=("web/", "app/")),
    }
    return FactoryConfig(**(defaults | overrides))


def _policy_project(**overrides):
    defaults = {
        "repo": "maxharris1/factory",
        "linear_project_ids": frozenset(("proj-b", "proj-a")),
        "shared_repo": True,
        "intake": Intake(
            linear_assignees=MappingProxyType({"proj-b": frozenset(("u2", "u1")), "proj-a": frozenset(("u3",))}),
            base_branches=MappingProxyType({"proj-b": "dev", "proj-a": "main"}),
        ),
    }
    return Project(**(defaults | overrides))


def _policy_target(**overrides):
    defaults = {
        "factory": _policy_factory(),
        "project": _policy_project(),
        "target_child_state": "Todo",
        "ancestry": {
            "LIN-10": (LinearAncestryEdge("LIN-10", "LIN-2", "followup"), LinearAncestryEdge("LIN-10", "LIN-1")),
            "LIN-1": (),
        },
        "initiative": Initiative("init-1", 2, (), (), ()),
        "deferrals": (Deferral("later", DECISION_URL, FOLLOW_UP), Deferral("alpha", DECISION_URL, FOLLOW_UP)),
        "expected_source_updated_at": "2026-12-29T12:00:00Z",
        "expected_source_revision": "3f9a10ca27495083",
    }
    return LinearSplitTarget(**(defaults | overrides))


def _fingerprint_child(**overrides):
    defaults = {
        "labels": ("backend", "api"),
        "touches": ("lib/b.py", "lib/a.py"),
        "out_of_scope": ("Rollout", "Docs"),
        "requires": ("node", "docker"),
        "design_refs": ("docs/z.md", "docs/a.md"),
        "journeys": (Journey("replay"), Journey("upload-file", new=True)),
        "claims": (SEEK, Claim("child-1", "progress", ("segments", "header"))),
        "requirement_ids": ("req-2", "req-1"),
        "proofs": ("scrub", "header"),
        "blocked_by_parts": ("part-3", "part-2"),
        "external_blockers": ("LIN-9", "LIN-8"),
    }
    return _make_child_spec(**(defaults | overrides))


FINGERPRINT_COVERAGE = CoverageReport(
    missing=("m2", "m1"),
    downgraded=(("d2", ("p2", "p1")), ("d1", ("p3",))),
    unassigned=("a2", "a1"),
    unknown=("u2", "u1"),
    invalid_deferrals=("i2", "i1"),
    deferred=("f2", "f1"),
)


def _fingerprint_inputs(**overrides):
    defaults = {
        "binding": _make_revision_binding(estimate=640, deletions=12),
        "children": (_fingerprint_child(), _make_child_spec(order=2, part_id="part-2", source_part_index=2)),
        "blocker_edges": (NativeBlockerEdge("part-1", None, "part-2"), NativeBlockerEdge(None, "LIN-9", "part-2")),
        "coverage": FINGERPRINT_COVERAGE,
        "source_split_depth": 0,
        "child_split_depth": 1,
        "split_max_depth": 2,
        "target": _policy_target(),
    }
    return defaults | overrides


def _edit_child(**changes):
    first, second = _fingerprint_inputs()["children"]
    return {"children": (replace(first, **changes), second)}


def _edit_factory(**changes):
    return {"target": _policy_target(factory=_policy_factory(**changes))}


def _edit_project(**changes):
    return {"target": _policy_target(project=_policy_project(**changes))}


def _project_with_intake(**changes):
    return _policy_project(intake=replace(_policy_project().intake, **changes))


def _edit_intake(**changes):
    return {"target": _policy_target(project=_project_with_intake(**changes))}


def test_canonical_target_policy():
    policy = canonical_target_policy(_policy_target())
    _assert_strict_json_types(policy)
    assert policy == {
        "factory": {
            "tickets": "linear",
            "base_branch": "stack/parent",
            "project_base": "main",
            "plan_max_lines": 300,
            "plan_max_criteria": 6,
            "plan_padding_factor": "1.6",
            "split_max_depth": 2,
            "hold_paths": ["bin/", "lib/hold.py"],
            "qa_paths": ["app/", "web/"],
        },
        "project": {
            "repo": "maxharris1/factory",
            "linear_project_ids": ["proj-a", "proj-b"],
            "shared_repo": True,
            "intake": {
                "linear_assignees": {"proj-a": ["u3"], "proj-b": ["u1", "u2"]},
                "base_branches": {"proj-a": "main", "proj-b": "dev"},
                "linear_state": None,
                "natural_linear_state": None,
            },
        },
        "target_child_state": "Todo",
        "target_child_state_type": None,
        "ancestry": {"LIN-1": [], "LIN-10": [["LIN-10", "LIN-1", "split"], ["LIN-10", "LIN-2", "followup"]]},
        "deferrals": [["alpha", DECISION_URL, FOLLOW_UP], ["later", DECISION_URL, FOLLOW_UP]],
        "initiative": {"id": "init-1", "version": 2},
    }


def test_canonical_target_policy_defaults():
    factory = _policy_factory(hold=None, qa=None, split_max_depth=None, plan_padding_factor=2)
    bare = LinearSplitTarget(factory=factory, project=Project("maxharris1/factory"))
    policy = canonical_target_policy(bare)
    _assert_strict_json_types(policy)
    assert policy["factory"] | {"hold_paths": [], "qa_paths": [], "split_max_depth": None} == policy["factory"]
    assert policy["project"]["intake"] == {
        "linear_assignees": {},
        "base_branches": {},
        "linear_state": None,
        "natural_linear_state": None,
    }
    assert (policy["target_child_state"], policy["target_child_state_type"], policy["initiative"]) == (None, None, None)
    assert (policy["ancestry"], policy["deferrals"]) == ({}, [])

    same = replace(
        bare,
        factory=replace(factory, plan_padding_factor=2.0),
        project=replace(bare.project, intake=Intake()),
    )
    assert canonical_target_policy(same) == policy

    no_project_base = SimpleNamespace(**(vars(factory) | {"project_base": None}))
    assert canonical_target_policy(replace(bare, factory=no_project_base))["factory"]["project_base"] is None


@pytest.mark.parametrize(
    "target, exc_type",
    [
        (object(), TypeError),
        (_make_split_target(), TypeError),
        (_policy_target(factory=_policy_factory(tickets=None)), TypeError),
        (_policy_target(factory=_policy_factory(plan_max_lines=True)), TypeError),
        (_policy_target(factory=_policy_factory(split_max_depth=-1)), ValueError),
        (_policy_target(factory=_policy_factory(hold=HoldConfig(paths="lib/"))), TypeError),
        *(
            (_policy_target(factory=_policy_factory(plan_padding_factor=value)), exc_type)
            for value, exc_type in (
                (float("nan"), ValueError),
                (float("inf"), ValueError),
                (float("-inf"), ValueError),
                (10**400, ValueError),
                (True, TypeError),
                ("1.6", TypeError),
            )
        ),
        (_policy_target(project=_policy_project(shared_repo=1)), TypeError),
        (_policy_target(project=_policy_project(linear_project_ids="proj-a")), TypeError),
        (_policy_target(project=_policy_project(intake=object())), TypeError),
        (_policy_target(project=_policy_project(intake=Intake(linear_assignees={"proj-a": "u1"}))), TypeError),
        (_policy_target(project=_policy_project(intake=Intake(base_branches=()))), TypeError),
        (_policy_target(project=_policy_project(intake=Intake(base_branches={1: "main"}))), TypeError),
        (_policy_target(target_child_state=1), TypeError),
        (_policy_target(target_child_state_type=1), TypeError),
        (_policy_target(deferrals=(Deferral("later", None, FOLLOW_UP),)), TypeError),
        (_policy_target(initiative=object()), TypeError),
    ],
)
def test_canonical_target_policy_rejects_invalid(target, exc_type):
    with pytest.raises(exc_type):
        canonical_target_policy(target)


def _shuffle(values):
    return tuple(values)[::-1] * 2


def _shuffled_target(target):
    def reverse_keys(mapping):
        return dict(reversed(mapping.items()))

    factory, project = target.factory, target.project
    return replace(
        target,
        factory=replace(
            factory,
            hold=replace(factory.hold, paths=_shuffle(factory.hold.paths)),
            qa=replace(factory.qa, paths=_shuffle(factory.qa.paths)),
        ),
        project=replace(
            project,
            linear_project_ids=_shuffle(project.linear_project_ids),
            intake=replace(
                project.intake,
                linear_assignees={
                    key: _shuffle(users) for key, users in reverse_keys(project.intake.linear_assignees).items()
                },
                base_branches=reverse_keys(project.intake.base_branches),
            ),
        ),
        ancestry={key: _shuffle(edges) for key, edges in reverse_keys(target.ancestry).items()},
        deferrals=_shuffle(target.deferrals),
        expected_source_updated_at=None,
        expected_source_revision=None,
    )


def test_proposal_fingerprint_is_order_invariant():
    inputs = _fingerprint_inputs()
    digest = proposal_fingerprint(**inputs)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert proposal_fingerprint(**_fingerprint_inputs()) == digest

    first = inputs["children"][0]
    set_like = ("labels", "touches", "requires", "requirement_ids", "proofs", "blocked_by_parts", "external_blockers")
    coverage = replace(
        FINGERPRINT_COVERAGE,
        downgraded=_shuffle((outcome, _shuffle(proofs)) for outcome, proofs in FINGERPRINT_COVERAGE.downgraded),
        **{
            name: _shuffle(getattr(FINGERPRINT_COVERAGE, name))
            for name in ("missing", "unassigned", "unknown", "invalid_deferrals", "deferred")
        },
    )
    shuffled = {
        "children": (
            replace(
                first,
                claims=_shuffle(replace(claim, proof_ids=_shuffle(claim.proof_ids)) for claim in first.claims),
                **{name: _shuffle(getattr(first, name)) for name in set_like},
            ),
            inputs["children"][1],
        ),
        "blocker_edges": _shuffle(inputs["blocker_edges"]),
        "coverage": coverage,
        "target": _shuffled_target(inputs["target"]),
    }
    for name, value in shuffled.items():
        assert proposal_fingerprint(**(inputs | {name: value})) == digest, name


@pytest.mark.parametrize(
    "edit",
    [
        *(
            {"binding": _make_revision_binding(**({"estimate": 640, "deletions": 12} | change))}
            for change in (
                *({name: "changed"} for name in ("repo", "issue_id", "identifier", "updated_at")),
                *({name: "changed"} for name in ("description_sha256", "intent_revision")),
                *({name: "changed"} for name in ("plan_comment_id", "plan_sha256")),
                {"estimate": 641},
                {"estimate": None},
                {"deletions": 0},
                {"deletions": None},
            )
        ),
        {"children": _fingerprint_inputs()["children"][::-1]},
        {"children": _fingerprint_inputs()["children"][:1]},
        *(
            _edit_child(**change)
            for change in (
                {"order": 3},
                {"part_id": "part-9"},
                {"source_part_index": 9},
                {"title": "Changed"},
                {"body": "Changed"},
                {"risk": "high"},
                {"estimate": 121},
                {"project_id": None},
                {"team_id": None},
                {"assignee_id": None},
                {"target_branch": None},
                {"out_of_scope": ("Docs", "Rollout")},
                {"design_refs": ("docs/a.md", "docs/z.md")},
                {"journeys": (Journey("upload-file", new=True), Journey("replay"))},
                {"journeys": (Journey("replay"), Journey("upload-file"))},
                {"journeys": (Journey("replay"), Journey("new:upload-file"))},
                {"labels": ("backend",)},
                {"touches": ("lib/a.py",)},
                {"requires": ("node",)},
                {"requirement_ids": ("req-1",)},
                {"proofs": ("scrub",)},
                {"blocked_by_parts": ("part-2",)},
                {"external_blockers": ("LIN-9",)},
                {"claims": (SEEK,)},
                {"claims": (SEEK, Claim("child-1", "progress", ("header",)))},
                {"claims": (replace(SEEK, label="ac-2"), Claim("child-1", "progress", ("segments", "header")))},
            )
        ),
        {"blocker_edges": ()},
        {"blocker_edges": (NativeBlockerEdge("part-1", None, "part-2"), NativeBlockerEdge("LIN-9", None, "part-2"))},
        {"blocker_edges": (NativeBlockerEdge("part-1", None, "part-3"), NativeBlockerEdge(None, "LIN-9", "part-2"))},
        *(
            {"coverage": replace(FINGERPRINT_COVERAGE, **{name: ()})}
            for name in ("missing", "downgraded", "unassigned", "unknown", "invalid_deferrals", "deferred")
        ),
        {"coverage": replace(FINGERPRINT_COVERAGE, downgraded=(("d2", ("p2",)), ("d1", ("p3",))))},
        {"source_split_depth": 1},
        {"child_split_depth": 2},
        {"split_max_depth": 3},
        _edit_factory(tickets="github"),
        _edit_factory(base_branch="other"),
        _edit_factory(project_base="other"),
        _edit_factory(plan_max_lines=301),
        _edit_factory(plan_max_criteria=7),
        _edit_factory(plan_padding_factor=1.7),
        _edit_factory(split_max_depth=None),
        _edit_factory(hold=HoldConfig(paths=("bin/",))),
        _edit_factory(qa=None),
        _edit_project(repo="maxharris1/other"),
        _edit_project(linear_project_ids=frozenset(("proj-a",))),
        _edit_project(shared_repo=False),
        _edit_intake(linear_assignees={"proj-a": frozenset(("u3",)), "proj-b": frozenset(("u1",))}),
        _edit_intake(base_branches={"proj-a": "main", "proj-b": "main"}),
        _edit_intake(linear_state="Ready"),
        _edit_intake(natural_linear_state="Natural"),
        {"target": _policy_target(target_child_state=None)},
        {"target": _policy_target(target_child_state_type="completed")},
        {"target": _policy_target(ancestry={"LIN-10": (LinearAncestryEdge("LIN-10", "LIN-1"),), "LIN-1": ()})},
        {"target": _policy_target(deferrals=(Deferral("later", DECISION_URL, FOLLOW_UP),))},
        {"target": _policy_target(initiative=None)},
        {"target": _policy_target(initiative=Initiative("init-2", 2, (), (), ()))},
        {"target": _policy_target(initiative=Initiative("init-1", 3, (), (), ()))},
    ],
)
def test_proposal_fingerprint_changes_on_material_edit(edit):
    assert proposal_fingerprint(**_fingerprint_inputs(**edit)) != proposal_fingerprint(**_fingerprint_inputs())


@pytest.mark.parametrize("name, value", [("SCHEMA_VERSION", 2), ("DECISION_STATE", "other")])
def test_proposal_fingerprint_covers_the_schema_constants(monkeypatch, name, value):
    digest = proposal_fingerprint(**_fingerprint_inputs())
    monkeypatch.setattr(f"lib.linear_split.{name}", value)
    assert proposal_fingerprint(**_fingerprint_inputs()) != digest


@pytest.mark.parametrize(
    "edit, exc_type",
    [
        ({"children": ()}, ValueError),
        ({"children": (object(),)}, TypeError),
        ({"binding": object()}, TypeError),
        ({"blocker_edges": (object(),)}, TypeError),
        ({"blocker_edges": "part-1"}, TypeError),
        ({"coverage": object()}, TypeError),
        ({"coverage": CoverageReport(missing="seek")}, TypeError),
        ({"coverage": CoverageReport(downgraded=(("seek", "scrub"),))}, TypeError),
        ({"target": object()}, TypeError),
        *(
            ({name: value}, exc_type)
            for name in ("source_split_depth", "child_split_depth", "split_max_depth")
            for value, exc_type in ((-1, ValueError), (True, TypeError), (None, TypeError))
        ),
        (_edit_child(journeys=("replay",)), TypeError),
        (_edit_child(claims=(Claim("child-1", None),)), TypeError),
        (_edit_child(claims=(Claim("child-1", "seek", (1,)),)), TypeError),
    ],
)
def test_proposal_fingerprint_rejects_invalid_inputs(edit, exc_type):
    with pytest.raises(exc_type):
        proposal_fingerprint(**_fingerprint_inputs(**edit))


def test_raw_split_part_collections_are_normalized_and_detached():
    criteria, depends, blockers = ["ac-1: a"], [2, 3], ["ABC-1"]
    touches, requires, refs = ["lib/a.py"], ["docker"], ["docs/a.md"]
    part = RawSplitPart(
        1, "Parse", criteria, 0, depends, blockers, touches=touches, requires=requires, design_refs=refs
    )
    for values in (criteria, depends, blockers, touches, requires, refs):
        values.clear()
    assert part == RawSplitPart(
        1,
        "Parse",
        ("ac-1: a",),
        0,
        (2, 3),
        ("ABC-1",),
        touches=("lib/a.py",),
        requires=("docker",),
        design_refs=("docs/a.md",),
    )


@pytest.mark.parametrize(
    "overrides, exc_type",
    [
        ({"source_part_index": 0}, ValueError),
        ({"source_part_index": True}, TypeError),
        ({"title": "  "}, ValueError),
        ({"criteria": ()}, ValueError),
        ({"criteria": ("ac-1: a", " ")}, ValueError),
        ({"criteria": "ac-1: a"}, TypeError),
        ({"estimate": -1}, ValueError),
        ({"estimate": None}, TypeError),
        ({"depends_on_parts": (0,)}, ValueError),
        ({"depends_on_parts": ("2",)}, TypeError),
        ({"depends_on_parts": (1,)}, ValueError),
        ({"external_blockers": ("abc-1",)}, ValueError),
        ({"external_blockers": ("#12",)}, ValueError),
        ({"risk": "medium"}, ValueError),
        ({"risk": 1}, TypeError),
        ({"goal": ""}, ValueError),
        ({"scope": None}, TypeError),
        ({"touches": "lib/a.py"}, TypeError),
        ({"requires": None}, TypeError),
        ({"design_refs": (1,)}, TypeError),
    ],
)
def test_raw_split_part_rejects_invalid(overrides, exc_type):
    valid = {"source_part_index": 1, "title": "Parse", "criteria": ("ac-1: a",), "estimate": 5}
    RawSplitPart(**valid)
    with pytest.raises(exc_type):
        RawSplitPart(**valid | overrides)


FULL_SPLIT_PLAN = """## Plan

```markdown
## Proposed split
### Decoy
- ac-1: decoy
Estimate: 1
Depends on: #1
```

Estimate: 900

## Proposed split

Three parts.

### Parse the plan ###
Goal: Read raw parts.
Risk: high
Touches: `lib/b.py`, lib/a.py
Design ref: docs/design.md, https://example.com/spec
Scope: Only the parser.
- No ordering.
Requires: Docker, gpu
- ac-1: review: parses headings
  and keeps wrapped lines
  - with nested items
- ac-2: rejects bad input
  Requires: stays in the criterion
- **Requires:** docker
```
### Fenced heading
Depends on: #99
```
Estimate: 120
Depends on: part 3

### Order the parts
#### Scope
Topological order.

Design ref: none
- ac-1: orders parts
Requires: gpu
Estimate: 0. Depends on: none.

### Wire it up
- ac-1: wires it
Estimate: 40
Depends on: ABC-12, parts 2 and 1, AND-1 & part 2, and ABC-12.

## Tradeoff
### Not a part
"""


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_parse_linear_split_parts_reads_every_field(newline):
    assert parse_linear_split_parts(FULL_SPLIT_PLAN.replace("\n", newline)) == (
        (
            RawSplitPart(
                source_part_index=1,
                title="Parse the plan",
                criteria=(
                    "ac-1: review: parses headings and keeps wrapped lines - with nested items",
                    "ac-2: rejects bad input Requires: stays in the criterion",
                ),
                estimate=120,
                depends_on_parts=(3,),
                risk="high",
                goal="Read raw parts.",
                scope="Only the parser.\n- No ordering.",
                touches=("lib/a.py", "lib/b.py"),
                requires=("docker",),
                design_refs=("docs/design.md", "https://example.com/spec"),
            ),
            RawSplitPart(
                source_part_index=2,
                title="Order the parts",
                criteria=("ac-1: orders parts",),
                estimate=0,
                scope="Topological order.",
                design_refs=(),
            ),
            RawSplitPart(
                source_part_index=3,
                title="Wire it up",
                criteria=("ac-1: wires it",),
                estimate=40,
                depends_on_parts=(1, 2),
                external_blockers=("ABC-12", "AND-1"),
            ),
        ),
        (),
    )


VALID_FIELDS = "- ac-1: works\nEstimate: 5\nDepends on: none\n"


def _split_plan(first: str, second: str = f"### B\n{VALID_FIELDS}") -> str:
    return f"## Proposed split\n{first}\n{second}"


@pytest.mark.parametrize(
    "plan, expected",
    [
        ("", [("no-proposed-split", None)]),
        ("## Plan\nEstimate: 5\n", [("no-proposed-split", None)]),
        (f"```\n{_split_plan(f'### A{chr(10)}{VALID_FIELDS}')}```\n", [("no-proposed-split", None)]),
        ("## Proposed split\n\nNone.\n", [("too-few-parts", None)]),
        (_split_plan(""), [("too-few-parts", None)]),
        (_split_plan(f"### ##\n{VALID_FIELDS}"), [("missing-title", "title")]),
        (_split_plan(f"###\n{VALID_FIELDS}", f"### B\n{VALID_FIELDS}### C\n{VALID_FIELDS}"), [("missing-title", "title")]),
        (_split_plan("### A\nEstimate: 5\nDepends on: none\n"), [("missing-criteria", "criteria")]),
        (_split_plan("### A\n- ac-1: works\nDepends on: none\n"), [("missing-estimate", "estimate")]),
        (_split_plan("### A\n- ac-1: works\nEstimate: 1,000\nDepends on: none\n"), [("missing-estimate", "estimate")]),
        (_split_plan("### A\n- ac-1: works\nEstimate: 5\n"), [("missing-depends-on", "depends_on")]),
        (
            _split_plan("### A\nEstimate: 5\n", "### B\n- ac-1: works\nEstimate: 5\nDepends on: #7, part 2, part 9, x\n"),
            [
                ("missing-criteria", "criteria"),
                ("missing-depends-on", "depends_on"),
                ("github-blocker-ref", "depends_on"),
                ("self-dependency", "depends_on"),
                ("unknown-part-ref", "depends_on"),
                ("malformed-depends-on", "depends_on"),
            ],
        ),
    ],
    ids=[
        "empty-plan",
        "no-split",
        "fenced-split",
        "no-parts",
        "one-part",
        "closing-hashes-only-title",
        "bare-hashes-title",
        "no-criteria",
        "no-estimate",
        "invalid-estimate",
        "no-depends-on",
        "every-defect-in-source-order",
    ],
)
def test_parse_linear_split_parts_reports_defects(plan, expected):
    parts, defects = parse_linear_split_parts(plan)
    assert parts == ()
    assert [(defect.code, defect.field) for defect in defects] == expected


@pytest.mark.parametrize(
    "value, code",
    [
        ("", "malformed-depends-on"),
        ("none, part 2", "malformed-depends-on"),
        ("part 2,", "malformed-depends-on"),
        ("part 2 and", "malformed-depends-on"),
        ("part 02", "malformed-depends-on"),
        ("parts 1-2", "malformed-depends-on"),
        ("abc-12", "malformed-depends-on"),
        ("ABC-0", "malformed-depends-on"),
        ("the parser", "malformed-depends-on"),
        ("part 2\nDepends on: none", "malformed-depends-on"),
        ("part 0", "unknown-part-ref"),
        ("3", "unknown-part-ref"),
        pytest.param(f"part {'9' * 5000}", "unknown-part-ref", id="huge-part-number"),
        ("part 1", "self-dependency"),
        ("#12", "github-blocker-ref"),
        ("PR #12", "github-blocker-ref"),
        ("owner/repo#12", "github-blocker-ref"),
        ("https://github.com/owner/repo/issues/12", "github-blocker-ref"),
        ("https://github.com/owner/repo/pull/12", "github-blocker-ref"),
    ],
)
def test_parse_linear_split_parts_rejects_dependency(value, code):
    plan = _split_plan(f"### A\n- ac-1: works\nEstimate: 5\nDepends on: {value}\n")
    parts, defects = parse_linear_split_parts(plan)
    assert parts == ()
    assert [(defect.code, defect.field, defect.part_id) for defect in defects] == [(code, "depends_on", None)]
    assert defects[0].message.startswith("part 1 ('A') ")


def _first_part(fields: str) -> RawSplitPart:
    parts, defects = parse_linear_split_parts(_split_plan(f"### A\n{fields}"))
    assert defects == ()
    return parts[0]


DEPENDS_PROSE = [
    "Goal: Show what this task depends on: ABC-404",
    "Risk: low, though it depends on: ABC-404",
    "Whatever this depends on: ABC-404",
    "- This depends on: ABC-404",
    "Estimate: 5 unless the work depends on: ABC-404",
]


@pytest.mark.parametrize("prose", DEPENDS_PROSE)
def test_parse_linear_split_parts_ignores_prose_dependencies(prose):
    fields = f"{prose}\n- ac-1: works\nEstimate: 5\n"
    parts, defects = parse_linear_split_parts(_split_plan(f"### A\n{fields}"))
    assert parts == ()
    assert [(defect.code, defect.field) for defect in defects] == [("missing-depends-on", "depends_on")]
    part = _first_part(f"{fields}Depends on: part 2\n")
    assert (part.depends_on_parts, part.external_blockers) == ((2,), ())


@pytest.mark.parametrize(
    "line",
    [
        "Depends on: ABC-12",
        "- Depends on: ABC-12.",
        "1. depends on: ABC-12",
        "**Depends on:** ABC-12",
        "- **Depends on**: ABC-12",
        "__Depends on:__ ABC-12",
        "Estimate: 5. Depends on: ABC-12",
        "Estimate: 5 Depends on: ABC-12",
        "Estimate: 5 lines. Depends on: ABC-12",
        "Estimate: 5 (docs 2), **Depends on:** ABC-12",
    ],
)
def test_parse_linear_split_parts_reads_declared_dependency(line):
    estimate = "" if line.startswith("Estimate") else "Estimate: 5\n"
    part = _first_part(f"- ac-1: works\n{estimate}{line}\n")
    assert (part.criteria, part.estimate, part.external_blockers) == (("ac-1: works",), 5, ("ABC-12",))


def test_parse_linear_split_parts_rejects_two_dependencies_after_one_estimate():
    parts, defects = parse_linear_split_parts(
        _split_plan("### A\n- ac-1: works\nEstimate: 5. Depends on: part 2. Depends on: none\n")
    )
    assert parts == ()
    assert [defect.code for defect in defects] == ["malformed-depends-on"]


@pytest.mark.parametrize(
    "criteria",
    [
        "- ac-1:",
        "- ac-1:\n**Risk:** high",
        "- ac-1:\n  -",
        "- ac-TBD: works",
        "- ac-0: works",
        "- ac-1x: works",
        "- ac-1: works\n- ac-2:",
        "- ac-1: works\n- ac-TBD: later",
    ],
)
def test_parse_linear_split_parts_rejects_criterion_without_number_or_text(criteria):
    parts, defects = parse_linear_split_parts(_split_plan(f"### A\n{criteria}\nEstimate: 5\nDepends on: none\n"))
    assert parts == ()
    assert [(defect.code, defect.field) for defect in defects] == [("missing-criteria", "criteria")]


@pytest.mark.parametrize("criterion", ["- ac-1:\n  works", "- ac-1:\nworks", "- AC-1: works", "- ac-10: works"])
def test_parse_linear_split_parts_accepts_numbered_criterion_with_text(criterion):
    (text,) = _first_part(f"{criterion}\nEstimate: 5\nDepends on: none\n").criteria
    assert text.endswith(": works")


@pytest.mark.parametrize("before", ["- ac-1: works\n", "- ac-1: works\n  and wraps\n", "Scope: Only A.\n"])
def test_parse_linear_split_parts_keeps_bold_fields_after_multiline_text(before):
    part = _first_part(
        f"{before}**Risk:** high\n**Touches:** lib/api.py\n**Goal:** Ship it.\n"
        "**Design ref** : docs/a.md\n**Depends on:** ABC-12\n- ac-2: more\nEstimate: 5\n"
    )
    assert (part.risk, part.touches, part.goal) == ("high", ("lib/api.py",), "Ship it.")
    assert (part.design_refs, part.external_blockers) == (("docs/a.md",), ("ABC-12",))
    assert part.scope == ("Only A." if before.startswith("Scope") else "")
    assert part.criteria[-1] == "ac-2: more"
    assert not any("Risk" in criterion for criterion in part.criteria)


def test_parse_linear_split_parts_keeps_indented_and_bold_prose_in_the_criterion():
    part = _first_part("- ac-1: works\n  **Risk:** stays here\n**Riskier** text\nEstimate: 5\nDepends on: none\n")
    assert part.criteria == ("ac-1: works **Risk:** stays here **Riskier** text",)
    assert part.risk is None


@pytest.mark.parametrize("before", ["- ac-1: works\n", "Scope: Only A.\n- One item\n", "Estimate: 5\n"])
@pytest.mark.parametrize(
    "label", ["{}:", "**{}**:", "**{}:**", "__{}__:", "__{}:__", "** {} **:", "{} :", "- **{}**:", "1. {}:", "- {}:"]
)
def test_parse_linear_split_parts_reads_each_restriction_label(label, before):
    values = {"Touches": "lib/api.py", "Risk": "low", "Requires": "docker", "Design ref": "docs/a.md"}
    fields = "".join(f"{label.format(name)} {value}\n" for name, value in values.items())
    part = _first_part(f"{before}{fields}- ac-2: more\nEstimate: 5\nDepends on: none\n")
    assert (part.touches, part.risk) == (("lib/api.py",), "low")
    assert (part.requires, part.design_refs) == (("docker",), ("docs/a.md",))
    assert part.scope.rstrip() == ("Only A.\n- One item" if before.startswith("Scope") else "")
    assert part.criteria == (("ac-1: works", "ac-2: more") if before.startswith("- ac-1") else ("ac-2: more",))


def test_parse_linear_split_parts_reads_indented_restrictions_outside_criteria():
    part = _first_part(
        "Estimate: 5\n  **Touches**: lib/api.py\n  Risk: low\nDepends on: none\n- ac-1: works\n  Touches: in prose\n"
    )
    assert (part.touches, part.risk) == (("lib/api.py",), "low")
    assert part.criteria == ("ac-1: works Touches: in prose",)


@pytest.mark.parametrize(
    "value, expected",
    [("**low**", "low"), ("`high`.", "high"), ("low (docs only)", "low"), ("lower", None), ("medium", None)],
)
def test_parse_linear_split_parts_reads_the_risk_word(value, expected):
    assert _first_part(f"- ac-1: works\nRisk: {value}\nEstimate: 5\nDepends on: none\n").risk == expected


def test_parse_linear_split_parts_rejects_non_text():
    with pytest.raises(TypeError):
        parse_linear_split_parts(None)


def _raw_part(
    index: int,
    title: str,
    *,
    depends_on_parts: tuple[int, ...] = (),
    external_blockers: tuple[str, ...] = (),
    criteria: tuple[str, ...] = ("ac-1: works",),
    estimate: int = 10,
    touches: tuple[str, ...] | None = None,
    requires: tuple[str, ...] = (),
) -> RawSplitPart:
    return RawSplitPart(
        source_part_index=index,
        title=title,
        criteria=criteria,
        estimate=estimate,
        depends_on_parts=depends_on_parts,
        external_blockers=external_blockers,
        touches=touches,
        requires=requires,
    )


def _permute_raw_parts(
    parts: tuple[RawSplitPart, ...],
    order: tuple[int, ...],
    *,
    reverse_declarations: bool = False,
) -> tuple[RawSplitPart, ...]:
    new_index = {parts[old_pos].source_part_index: new_pos for new_pos, old_pos in enumerate(order, 1)}
    rebuilt: list[RawSplitPart] = []
    for new_pos, old_pos in enumerate(order, 1):
        part = parts[old_pos]
        deps = tuple(new_index[dep] for dep in part.depends_on_parts)
        external = part.external_blockers
        touches = part.touches
        requires = part.requires
        if reverse_declarations:
            deps = deps[::-1]
            external = external[::-1]
            touches = None if touches is None else touches[::-1]
            requires = requires[::-1]
        rebuilt.append(
            replace(
                part,
                source_part_index=new_pos,
                depends_on_parts=deps,
                external_blockers=external,
                touches=touches,
                requires=requires,
            )
        )
    return tuple(rebuilt)


def test_ordered_split_part_validation():
    part = _raw_part(2, "Build")
    blocked_by, external = ["part-1"], ["ABC-1"]
    ordered = OrderedSplitPart(2, "part-2", part, blocked_by, external)
    blocked_by.clear()
    external.clear()
    assert ordered == OrderedSplitPart(2, "part-2", part, ("part-1",), ("ABC-1",))

    with pytest.raises(FrozenInstanceError):
        ordered.order = 3

    for kwargs, exc_type in (
        ({"order": 0, "part_id": "part-0"}, ValueError),
        ({"order": True, "part_id": "part-1"}, TypeError),
        ({"part_id": "part-1"}, ValueError),
        ({"part_id": "2"}, ValueError),
        ({"part_id": 2}, TypeError),
        ({"part": "not-a-part"}, TypeError),
        ({"blocked_by_parts": "part-1"}, TypeError),
        ({"blocked_by_parts": (1,)}, TypeError),
        ({"blocked_by_parts": ("part-0",)}, ValueError),
        ({"blocked_by_parts": ("part-2",)}, ValueError),
        ({"external_blockers": "ABC-1"}, TypeError),
        ({"external_blockers": (1,)}, TypeError),
        ({"external_blockers": ("abc-1",)}, ValueError),
        ({"external_blockers": ("#12",)}, ValueError),
    ):
        valid = {
            "order": 2,
            "part_id": "part-2",
            "part": part,
            "blocked_by_parts": ("part-1",),
            "external_blockers": ("ABC-1",),
        }
        with pytest.raises(exc_type):
            OrderedSplitPart(**valid | kwargs)


def _ordered_signature(ordered: tuple[OrderedSplitPart, ...]) -> list[tuple[object, ...]]:
    return [
        (
            op.order,
            op.part_id,
            op.part.title,
            None if op.part.touches is None else tuple(sorted(op.part.touches)),
            op.blocked_by_parts,
            op.external_blockers,
        )
        for op in ordered
    ]


@pytest.mark.parametrize(
    "shape",
    [
        (
            _raw_part(1, "First"),
            _raw_part(2, "Second", depends_on_parts=(1,)),
            _raw_part(3, "Third", depends_on_parts=(2,)),
        ),
        (
            _raw_part(1, "Root"),
            _raw_part(2, "Right", depends_on_parts=(1,), external_blockers=("EXT-2", "EXT-1")),
            _raw_part(3, "Left", depends_on_parts=(1,), touches=("lib/b.py", "lib/a.py")),
            _raw_part(4, "Sink", depends_on_parts=(2, 3), requires=("gpu", "docker")),
        ),
        (
            _raw_part(1, "Gamma"),
            _raw_part(2, "Alpha"),
            _raw_part(3, "Beta"),
        ),
        (
            _raw_part(1, "Same title", touches=("lib/b.py",)),
            _raw_part(2, "Same title", touches=("lib/a.py",)),
            _raw_part(3, "Downstream", depends_on_parts=(1, 2)),
        ),
        (
            _raw_part(1, "Setup A"),
            _raw_part(2, "Setup B"),
            _raw_part(3, "Verify", depends_on_parts=(1,)),
            _raw_part(4, "Verify", depends_on_parts=(2,)),
        ),
        (
            _raw_part(1, "Setup"),
            _raw_part(2, "Setup"),
            _raw_part(3, "Build", depends_on_parts=(1,)),
        ),
        (
            _raw_part(1, "Setup"),
            _raw_part(2, "Setup"),
            _raw_part(3, "Middle", depends_on_parts=(1,)),
            _raw_part(4, "Middle", depends_on_parts=(2,)),
            _raw_part(5, "Build", depends_on_parts=(3,)),
        ),
        (
            _raw_part(1, "Setup"),
            _raw_part(2, "Setup"),
            _raw_part(3, "Extra"),
            _raw_part(4, "Middle", depends_on_parts=(1, 3)),
            _raw_part(5, "Middle", depends_on_parts=(2,)),
        ),
        (
            _raw_part(1, "Setup"),
            _raw_part(2, "Setup"),
            _raw_part(3, "Build", depends_on_parts=(1, 2)),
        ),
    ],
    ids=[
        "chain",
        "diamond",
        "independent",
        "same-title-different-touches",
        "same-content-different-dependencies",
        "same-content-different-downstream",
        "same-content-multihop-downstream",
        "same-content-upstream-of-downstream",
        "same-content-symmetric-twins",
    ],
)
def test_order_is_identical_across_permutations(shape):
    baseline_parts, baseline_edges, baseline_defects = order_linear_split_parts(shape, external_blockers=("TOP-1",))
    assert baseline_defects == ()
    baseline_signature = _ordered_signature(baseline_parts)

    for perm in permutations(range(len(shape))):
        for reverse_declarations in (False, True):
            permuted = _permute_raw_parts(shape, perm, reverse_declarations=reverse_declarations)
            ordered, edges, defects = order_linear_split_parts(permuted, external_blockers=("TOP-1",))
            assert defects == ()
            assert edges == baseline_edges
            assert _ordered_signature(ordered) == baseline_signature
            order_by_id = {op.part_id: op.order for op in ordered}
            for op in ordered:
                for dep_id in op.blocked_by_parts:
                    assert order_by_id[dep_id] < op.order


def test_parsed_plan_orders_the_same_across_reorderings():
    plan_a = """## Proposed split

### Schema
- ac-1: define schema
Estimate: 20
Depends on: none

### Worker
- ac-1: build worker
Estimate: 30
Depends on: part 1, ABC-2, ABC-1

### Api
- ac-1: expose api
Estimate: 25
Depends on: part 1

### Dashboard
- ac-1: wire dashboard
Estimate: 15
Depends on: part 2, part 3, ABC-1
"""
    plan_b = """## Proposed split

### Dashboard
- ac-1: wire dashboard
Estimate: 15
Depends on: ABC-1 and parts 4, 2

### Api
- ac-1: expose api
Estimate: 25
Depends on: part 3

### Schema
- ac-1: define schema
Estimate: 20
Depends on: none

### Worker
- ac-1: build worker
Estimate: 30
Depends on: ABC-1 & part 3, and ABC-2
"""
    raw_a, parse_defects_a = parse_linear_split_parts(plan_a)
    raw_b, parse_defects_b = parse_linear_split_parts(plan_b)
    assert parse_defects_a == ()
    assert parse_defects_b == ()

    ordered_a, edges_a, order_defects_a = order_linear_split_parts(raw_a, external_blockers=("EXT-9",))
    ordered_b, edges_b, order_defects_b = order_linear_split_parts(raw_b, external_blockers=("EXT-9",))
    assert order_defects_a == ()
    assert order_defects_b == ()
    assert [(op.part_id, op.part.title, op.blocked_by_parts, op.external_blockers) for op in ordered_a] == [
        (op.part_id, op.part.title, op.blocked_by_parts, op.external_blockers) for op in ordered_b
    ]
    assert [op.part.title for op in ordered_a] == ["Schema", "Api", "Worker", "Dashboard"]
    assert edges_a == edges_b


def _render_depends_lines(ordered: tuple[OrderedSplitPart, ...]) -> list[str]:
    depends_lines: list[str] = []
    for op in ordered:
        child = LinearChildSpec(
            order=op.order,
            part_id=op.part_id,
            source_part_index=op.part.source_part_index,
            title=op.part.title,
            body="",
            risk="low",
            estimate=op.part.estimate,
            project_id=None,
            team_id=None,
            assignee_id=None,
            target_branch=None,
            blocked_by_parts=op.blocked_by_parts,
            external_blockers=op.external_blockers,
        )
        body = render_linear_child_body(
            child,
            source_key="ENG-100",
            goal=f"Deliver {op.part.title}.",
            criteria=op.part.criteria,
        )
        depends_lines.append(next(line for line in body.splitlines() if line.startswith("Depends on:")))
    return depends_lines


def test_parsed_plan_with_duplicate_setup_blocks_orders_and_renders_identically():
    def run(ref: int) -> tuple[list[tuple[object, ...]], tuple[NativeBlockerEdge, ...], list[str]]:
        text = "## Proposed split\n" + "".join(
            f"### {title}\n- ac-1: Validate {title}\nEstimate: 10\nDepends on: {dep}\n"
            for title, dep in (("Setup", "none"), ("Setup", "none"), ("Build", f"part {ref}"))
        )
        raw, parse_defects = parse_linear_split_parts(text)
        assert parse_defects == ()
        ordered, edges, order_defects = order_linear_split_parts(raw, external_blockers=("OPS-1",))
        assert order_defects == ()
        return _ordered_signature(ordered), edges, _render_depends_lines(ordered)

    assert run(1) == run(2)


def test_order_breaks_linked_component_and_regular_bipartite_symmetry():
    linked = (
        _raw_part(1, "Alpha"),
        _raw_part(2, "Alpha"),
        _raw_part(3, "Beta"),
        _raw_part(4, "Beta"),
        _raw_part(5, "Gamma", depends_on_parts=(1, 3)),
        _raw_part(6, "Gamma", depends_on_parts=(2, 4)),
    )
    baseline_parts, baseline_edges, baseline_defects = order_linear_split_parts(linked)
    assert baseline_defects == ()
    baseline_sig = _ordered_signature(baseline_parts)
    for perm in (
        (0, 1, 3, 2, 4, 5),
        (1, 0, 2, 3, 5, 4),
        (5, 4, 3, 2, 1, 0),
        (3, 5, 1, 2, 4, 0),
    ):
        ordered, edges, defects = order_linear_split_parts(_permute_raw_parts(linked, perm))
        assert defects == ()
        assert edges == baseline_edges
        assert _ordered_signature(ordered) == baseline_sig

    # Disjoint 6-cycle (3+3) and 8-cycle (4+4) regular bipartite DAG: 1-WL alone gives all 7 Setup nodes one color.
    bipartite = (
        _raw_part(1, "Setup"),
        _raw_part(2, "Setup"),
        _raw_part(3, "Setup"),
        _raw_part(4, "Build", depends_on_parts=(1, 2)),
        _raw_part(5, "Build", depends_on_parts=(2, 3)),
        _raw_part(6, "Build", depends_on_parts=(3, 1)),
        _raw_part(7, "Setup"),
        _raw_part(8, "Setup"),
        _raw_part(9, "Setup"),
        _raw_part(10, "Setup"),
        _raw_part(11, "Build", depends_on_parts=(7, 8)),
        _raw_part(12, "Build", depends_on_parts=(8, 9)),
        _raw_part(13, "Build", depends_on_parts=(9, 10)),
        _raw_part(14, "Build", depends_on_parts=(10, 7)),
    )
    bp_parts, bp_edges, bp_defects = order_linear_split_parts(bipartite)
    assert bp_defects == ()
    bp_sig = _ordered_signature(bp_parts)
    swapped = (6, 7, 8, 9, 10, 11, 12, 13, 0, 1, 2, 3, 4, 5)
    reversed_perm = tuple(reversed(range(len(bipartite))))
    interleaved = (6, 0, 7, 1, 8, 2, 9, 10, 3, 11, 4, 12, 5, 13)
    for perm in (swapped, reversed_perm, interleaved):
        ordered, edges, defects = order_linear_split_parts(_permute_raw_parts(bipartite, perm))
        assert defects == ()
        assert edges == bp_edges
        assert _ordered_signature(ordered) == bp_sig


def test_order_breaks_deep_non_automorphic_symmetry_and_prunes_identical_components():
    titles = ("Setup", "Setup", "Build", "Build", "Build", "Build", "Test", "Test", "Ship", "Ship")

    def parse_and_render(
        build_refs: tuple[str, ...],
    ) -> tuple[list[tuple[object, ...]], tuple[NativeBlockerEdge, ...], list[str]]:
        deps = (
            "none",
            "none",
            *build_refs,
            "part 3, part 5",
            "part 4, part 6",
            "part 3, part 6, part 7",
            "part 4, part 5, part 8",
        )
        text = "## Proposed split\n" + "".join(
            f"### {title}\n- ac-1: Validate {title}\nEstimate: 10\nDepends on: {dep}\n"
            for title, dep in zip(titles, deps)
        )
        raw, parse_defects = parse_linear_split_parts(text)
        assert parse_defects == ()
        ordered, edges, order_defects = order_linear_split_parts(raw, external_blockers=("OPS-1",))
        assert order_defects == ()
        return _ordered_signature(ordered), edges, _render_depends_lines(ordered)

    first = parse_and_render(("part 1", "part 1", "part 2", "part 2"))
    swapped = parse_and_render(("part 2", "part 2", "part 1", "part 1"))
    assert first == swapped
    assert first[2][7] == "Depends on: part-2, part-5, part-7, OPS-1"

    ten_part = (
        _raw_part(1, "Setup"),
        _raw_part(2, "Setup"),
        _raw_part(3, "Build", depends_on_parts=(1,)),
        _raw_part(4, "Build", depends_on_parts=(1,)),
        _raw_part(5, "Build", depends_on_parts=(2,)),
        _raw_part(6, "Build", depends_on_parts=(2,)),
        _raw_part(7, "Test", depends_on_parts=(3, 5)),
        _raw_part(8, "Test", depends_on_parts=(4, 6)),
        _raw_part(9, "Ship", depends_on_parts=(3, 6, 7)),
        _raw_part(10, "Ship", depends_on_parts=(4, 5, 8)),
    )
    base_parts, base_edges, base_defects = order_linear_split_parts(ten_part, external_blockers=("OPS-1",))
    assert base_defects == ()
    base_sig = _ordered_signature(base_parts)
    for perm in (
        (1, 0, 2, 3, 4, 5, 6, 7, 8, 9),
        (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
        (1, 5, 9, 7, 3, 0, 4, 8, 6, 2),
        (0, 1, 3, 2, 5, 4, 7, 6, 9, 8),
    ):
        ordered, edges, defects = order_linear_split_parts(
            _permute_raw_parts(ten_part, perm, reverse_declarations=True),
            external_blockers=("OPS-1",),
        )
        assert defects == ()
        assert edges == base_edges
        assert _ordered_signature(ordered) == base_sig

    doubled = ten_part + tuple(
        _raw_part(
            part.source_part_index + 10,
            part.title,
            depends_on_parts=tuple(dep + 10 for dep in part.depends_on_parts),
        )
        for part in ten_part
    )
    dbl_parts, dbl_edges, dbl_defects = order_linear_split_parts(doubled)
    assert dbl_defects == ()
    dbl_sig = _ordered_signature(dbl_parts)
    dbl_perm = (11, 10, 12, 13, 14, 15, 16, 17, 18, 19, 1, 0, 5, 4, 3, 2, 7, 6, 9, 8)
    dbl_ordered, dbl_perm_edges, dbl_perm_defects = order_linear_split_parts(_permute_raw_parts(doubled, dbl_perm))
    assert dbl_perm_defects == ()
    assert dbl_perm_edges == dbl_edges
    assert _ordered_signature(dbl_ordered) == dbl_sig

    pairs = tuple(
        part
        for idx in range(12)
        for part in (
            _raw_part(2 * idx + 1, "Setup"),
            _raw_part(2 * idx + 2, "Build", depends_on_parts=(2 * idx + 1,)),
        )
    )
    pair_parts, pair_edges, pair_defects = order_linear_split_parts(pairs)
    assert pair_defects == ()
    rev_parts, rev_edges, rev_defects = order_linear_split_parts(
        _permute_raw_parts(pairs, tuple(reversed(range(len(pairs)))))
    )
    assert rev_defects == ()
    assert rev_edges == pair_edges
    assert _ordered_signature(rev_parts) == _ordered_signature(pair_parts)


def test_native_blocker_edges_are_exact():
    parts = (
        _raw_part(1, "Root", external_blockers=("EXT-1",)),
        _raw_part(2, "Branch B", depends_on_parts=(1,), external_blockers=("EXT-2",)),
        _raw_part(3, "Branch A", depends_on_parts=(1,)),
        _raw_part(4, "Merge", depends_on_parts=(1, 2, 3), external_blockers=("EXT-1", "OWN-5")),
    )
    ordered, edges, defects = order_linear_split_parts(parts, external_blockers=("EXT-1", "TOP-9"))
    assert defects == ()
    assert [(op.order, op.part_id, op.part.title, op.blocked_by_parts, op.external_blockers) for op in ordered] == [
        (1, "part-1", "Root", (), ("EXT-1", "TOP-9")),
        (2, "part-2", "Branch A", ("part-1",), ("EXT-1", "TOP-9")),
        (3, "part-3", "Branch B", ("part-1",), ("EXT-1", "EXT-2", "TOP-9")),
        (4, "part-4", "Merge", ("part-1", "part-2", "part-3"), ("EXT-1", "OWN-5", "TOP-9")),
    ]
    assert edges == (
        NativeBlockerEdge(None, "EXT-1", "part-1"),
        NativeBlockerEdge(None, "TOP-9", "part-1"),
        NativeBlockerEdge("part-1", None, "part-2"),
        NativeBlockerEdge(None, "EXT-1", "part-2"),
        NativeBlockerEdge(None, "TOP-9", "part-2"),
        NativeBlockerEdge("part-1", None, "part-3"),
        NativeBlockerEdge(None, "EXT-1", "part-3"),
        NativeBlockerEdge(None, "EXT-2", "part-3"),
        NativeBlockerEdge(None, "TOP-9", "part-3"),
        NativeBlockerEdge("part-1", None, "part-4"),
        NativeBlockerEdge("part-2", None, "part-4"),
        NativeBlockerEdge("part-3", None, "part-4"),
        NativeBlockerEdge(None, "EXT-1", "part-4"),
        NativeBlockerEdge(None, "OWN-5", "part-4"),
        NativeBlockerEdge(None, "TOP-9", "part-4"),
    )

    for op in ordered:
        child = LinearChildSpec(
            order=op.order,
            part_id=op.part_id,
            source_part_index=op.part.source_part_index,
            title=op.part.title,
            body="",
            risk="low",
            estimate=op.part.estimate,
            project_id=None,
            team_id=None,
            assignee_id=None,
            target_branch=None,
            blocked_by_parts=op.blocked_by_parts,
            external_blockers=op.external_blockers,
        )
        body = render_linear_child_body(
            child,
            source_key="ENG-100",
            goal=f"Deliver {op.part.title}.",
            criteria=op.part.criteria,
        )
        assert "Depends on:" in body


@pytest.mark.parametrize(
    "parts, expected_message",
    [
        (
            (
                _raw_part(1, "A", depends_on_parts=(2,)),
                _raw_part(2, "B", depends_on_parts=(1,)),
            ),
            "parts 1 and 2 form a dependency cycle",
        ),
        (
            (
                _raw_part(1, "Cycle A", depends_on_parts=(4,)),
                _raw_part(2, "Independent"),
                _raw_part(3, "Cycle B", depends_on_parts=(1,)),
                _raw_part(4, "Cycle C", depends_on_parts=(3,)),
                _raw_part(5, "Downstream of cycle", depends_on_parts=(4,)),
            ),
            "parts 1, 3 and 4 form a dependency cycle",
        ),
        (
            (
                _raw_part(1, "Upstream"),
                _raw_part(2, "Cycle A", depends_on_parts=(1, 3)),
                _raw_part(3, "Cycle B", depends_on_parts=(2,)),
                _raw_part(4, "Downstream hop 1", depends_on_parts=(3,)),
                _raw_part(5, "Downstream hop 2", depends_on_parts=(4,)),
            ),
            "parts 2 and 3 form a dependency cycle",
        ),
    ],
    ids=[
        "two-cycle",
        "three-cycle-prunes-independent-and-downstream",
        "cycle-prunes-upstream-and-multihop-downstream",
    ],
)
def test_order_reports_dependency_cycle(parts, expected_message):
    ordered, edges, defects = order_linear_split_parts(parts)
    assert ordered == ()
    assert edges == ()
    assert defects == (SplitDefect("dependency-cycle", expected_message, part_id=None, field="depends_on"),)


@pytest.mark.parametrize(
    "parts, external_blockers, exc_type",
    [
        ("not-parts", (), TypeError),
        (("not-a-part",), (), TypeError),
        ((_raw_part(1, "A"), _raw_part(1, "B")), (), ValueError),
        ((_raw_part(1, "A", depends_on_parts=(2,)),), (), ValueError),
        ((_raw_part(1, "A"),), "ABC-1", TypeError),
        ((_raw_part(1, "A"),), (123,), TypeError),
    ],
    ids=[
        "parts-bare-string",
        "non-raw-split-part-item",
        "duplicate-source-part-index",
        "unknown-dependency-index",
        "external-blockers-bare-string",
        "external-blockers-non-string-item",
    ],
)
def test_order_rejects_invalid_input(parts, external_blockers, exc_type):
    with pytest.raises(exc_type):
        order_linear_split_parts(parts, external_blockers=external_blockers)


@pytest.mark.parametrize("bad_key", ["", "abc-1", "ABC-0", "#12", "ABC-1 "])
def test_order_reports_invalid_external_blocker_defect(bad_key):
    parts = (_raw_part(1, "A"), _raw_part(2, "B", depends_on_parts=(1,)))
    ordered, edges, defects = order_linear_split_parts(parts, external_blockers=("EXT-1", bad_key))
    assert ordered == ()
    assert edges == ()
    assert [(d.code, d.field, d.part_id) for d in defects] == [
        ("invalid-external-blocker", "external_blockers", None)
    ]


def test_order_sorts_part_ids_numerically_past_nine():
    parts = tuple(
        _raw_part(i, f"P{i:02d}", depends_on_parts=(tuple(range(1, 11)) if i == 11 else ()))
        for i in range(1, 12)
    )
    ordered, edges, defects = order_linear_split_parts(parts)
    assert defects == ()
    assert ordered[-1].part_id == "part-11"
    assert ordered[-1].blocked_by_parts == tuple(f"part-{i}" for i in range(1, 11))
    assert [edge.blocker_part_id for edge in edges] == [f"part-{i}" for i in range(1, 11)]


def test_order_deduplicates_repeated_deps_and_accepts_iterators():
    parts = [_raw_part(1, "A"), _raw_part(2, "B", depends_on_parts=(1, 1))]
    ordered, edges, defects = order_linear_split_parts(iter(parts), external_blockers=iter(["EXT-1", "EXT-1"]))
    assert defects == ()
    assert ordered[1].blocked_by_parts == ("part-1",)
    assert ordered[1].external_blockers == ("EXT-1",)
    assert edges == (
        NativeBlockerEdge(None, "EXT-1", "part-1"),
        NativeBlockerEdge("part-1", None, "part-2"),
        NativeBlockerEdge(None, "EXT-1", "part-2"),
    )


def test_order_reports_both_invalid_external_blocker_and_cycle_together():
    parts = (_raw_part(1, "A", depends_on_parts=(2,)), _raw_part(2, "B", depends_on_parts=(1,)))
    ordered, edges, defects = order_linear_split_parts(parts, external_blockers=("#12",))
    assert ordered == ()
    assert edges == ()
    assert [(d.code, d.field, d.part_id) for d in defects] == [
        ("invalid-external-blocker", "external_blockers", None),
        ("dependency-cycle", "depends_on", None),
    ]


DESCRIPTION = "## Goal\nShip café exports\n\n## Acceptance criteria\n- ac-1: Export a file\n- ac-2: Import a file\n"
SPLIT_PARTS = "### A\n- ac-1: a\nEstimate: 40\nDeletions: 30\n### B\n- ac-1: b\nEstimate: 50\n"
SPLIT_PLAN = f"## Plan\nEstimate: 500\nDeletions: 100\n\n## Proposed split\n{SPLIT_PARTS}"


def _bind(description=DESCRIPTION, plan_text=SPLIT_PLAN, **kwargs):
    return source_revision_binding(
        _make_issue_snapshot(description=description), _make_plan_snapshot(plan_text=plan_text), **kwargs
    )


def _changed_fields(before, after):
    return {name for name, value in asdict(before).items() if getattr(after, name) != value}


def test_source_revision_binding_is_stable():
    binding = _bind(exclusions=("No rollout",))
    assert binding == _bind(exclusions=iter(["No rollout"]))
    assert re.fullmatch(r"[0-9a-f]{16}", binding.intent_revision)
    assert binding == SourceRevisionBinding(
        repo="maxharris1/factory",
        issue_id="issue-uuid-1",
        identifier="LIN-10",
        updated_at="2026-12-29T12:00:00Z",
        description_sha256=hashlib.sha256(DESCRIPTION.encode("utf-8")).hexdigest(),
        intent_revision=binding.intent_revision,
        plan_comment_id="comment-1",
        plan_sha256=hashlib.sha256(SPLIT_PLAN.encode("utf-8")).hexdigest(),
        estimate=500,
        deletions=100,
    )


@pytest.mark.parametrize(
    "changed, fields",
    [
        ({"description": DESCRIPTION.replace("café", "cafe")}, {"description_sha256"}),
        ({"description": DESCRIPTION.replace("\n", "\r\n")}, {"description_sha256"}),
        ({"description": DESCRIPTION.replace("Import", "Delete")}, {"description_sha256", "intent_revision"}),
        ({"plan_text": f"{SPLIT_PLAN}\n"}, {"plan_sha256"}),
        ({"plan_text": SPLIT_PLAN.replace("500", "501")}, {"plan_sha256", "estimate"}),
        ({"exclusions": ("No rollout",)}, {"intent_revision"}),
    ],
    ids=["description", "line-endings", "criteria", "plan", "plan-estimate", "exclusions"],
)
def test_source_revision_binding_tracks_each_input(changed, fields):
    assert _changed_fields(_bind(), _bind(**changed)) == fields


def test_source_revision_binding_tracks_criteria_past_the_evidence_text_limit():
    criteria = "".join(f"- ac-{number}: {'x' * 1000}\n" for number in range(1, 31))
    description = f"## Acceptance criteria\n{criteria}- ac-31: Export a file\n"
    before, after = _bind(description), _bind(description.replace("Export", "Import"))
    assert _changed_fields(before, after) == {"description_sha256", "intent_revision"}


def test_source_revision_binding_rejects_a_bare_string_exclusion():
    with pytest.raises(TypeError, match="exclusions"):
        _bind(exclusions="No rollout")


@pytest.mark.parametrize(
    "plan_text, estimate, deletions",
    [
        ("Estimate: 500\nDeletions: 100\n", 500, 100),
        (SPLIT_PLAN, 500, 100),
        (f"## Proposed split\n{SPLIT_PARTS}", None, None),
        (f"## Proposed split\n{SPLIT_PARTS}\n## Size\nEstimate: 500\n", None, None),
        (f"```\nEstimate: 9\nDeletions: 8\n```\n{SPLIT_PLAN}", 500, 100),
        (f"```\nEstimate: 9\nDeletions: 8\n```\n## Proposed split\n{SPLIT_PARTS}", None, None),
        (f"```\n## Proposed split\n```\n{SPLIT_PLAN}", 500, 100),
    ],
    ids=["no-split", "parent", "parts-only", "after-split", "fenced-first", "fenced-only", "fenced-split"],
)
def test_source_revision_binding_sizes_only_the_unfenced_text_before_the_split(plan_text, estimate, deletions):
    binding = _bind(plan_text=plan_text)
    assert (binding.estimate, binding.deletions) == (estimate, deletions)


@pytest.mark.parametrize(
    "estimate, deletions, criteria_count, reason, over",
    [
        (188, None, 7, "estimate=188 x1.6=301 (line 300), criteria=7 (line 6)", True),
        (188, None, 6, "estimate=188 x1.6=301 (line 300), criteria=6 (line 6)", True),
        (187, None, 7, "estimate=187 x1.6=300 (line 300), criteria=7 (line 6)", True),
        (187, None, 6, "estimate=187 x1.6=300 (line 300), criteria=6 (line 6)", False),
        (300, 200, 6, "estimate=300 deletions=200 effective=120 x1.6=192 (line 300), criteria=6 (line 6)", False),
        (500, 100, 6, "estimate=500 deletions=100 effective=410 x1.6=656 (line 300), criteria=6 (line 6)", True),
        (188, 0, 0, "estimate=188 x1.6=301 (line 300), criteria=0 (line 6)", True),
        (0, 5, 0, "estimate=0 x1.6=0 (line 300), criteria=0 (line 6)", False),
    ],
    ids=["both", "lines", "criteria", "fits", "deletions-fit", "deletions-over", "no-deletions", "zero"],
)
def test_over_size_summary_matches_the_dispatcher(monkeypatch, estimate, deletions, criteria_count, reason, over):
    factory = _policy_factory()
    monkeypatch.setattr("lib.dispatch.plan._criteria_texts", lambda ticket: ["criterion"] * criteria_count)
    size = PlanCoordinator._plan_size(None, SimpleNamespace(factory=factory), estimate, deletions)
    assert (size.reason, bool(size.stop)) == (reason, over)

    result = over_size_summary(_make_revision_binding(estimate=estimate, deletions=deletions), criteria_count, factory)

    if over:
        assert result == (reason, ())
    else:
        assert result == (None, (SplitDefect("not-oversized", f"the plan fits: {reason}", field="estimate"),))


def test_over_size_summary_needs_a_parent_estimate():
    binding = _bind(plan_text=f"## Proposed split\n{SPLIT_PARTS}")
    summary, defects = over_size_summary(binding, 99, _policy_factory())
    assert summary is None
    assert [(defect.code, defect.field) for defect in defects] == [("missing-estimate", "estimate")]


@pytest.mark.parametrize("criteria_count, error", [(True, TypeError), ("7", TypeError), (-1, ValueError)])
def test_over_size_summary_rejects_an_invalid_criteria_count(criteria_count, error):
    with pytest.raises(error, match="criteria_count"):
        over_size_summary(_make_revision_binding(estimate=500), criteria_count, _policy_factory())


def _depth_target(*edges, split_max_depth=5):
    ancestry = {}
    for child, parent, kind in edges:
        ancestry.setdefault(child, []).append(LinearAncestryEdge(child, parent, kind))
    return _policy_target(factory=_policy_factory(split_max_depth=split_max_depth), ancestry=ancestry)


@pytest.mark.parametrize("ancestry", [{}, {"LIN-3": ()}, {"LIN-2": (LinearAncestryEdge("LIN-2", "LIN-1"),)}])
def test_split_depths_source_with_no_ancestry(ancestry):
    assert split_depths("LIN-3", _policy_target(ancestry=ancestry)) == ((0, 1, 2), ())


def test_split_depths_chain():
    target = _depth_target(("LIN-3", "LIN-2", "split"), ("LIN-2", "LIN-1", "split"))
    assert split_depths("LIN-3", target) == ((2, 3, 5), ())
    assert split_depths("LIN-2", target) == ((1, 2, 5), ())


def test_split_depths_diamond_longest_path_wins():
    short, long = ("LIN-4", "LIN-1", "split"), ("LIN-4", "LIN-3", "split")
    above = (("LIN-3", "LIN-2", "split"), ("LIN-2", "LIN-1", "split"))
    assert split_depths("LIN-4", _depth_target(short, long, *above)) == ((3, 4, 5), ())
    assert split_depths("LIN-4", _depth_target(long, short, *above)) == ((3, 4, 5), ())


def test_split_depths_walks_followups_without_counting_them():
    mixed = _depth_target(
        ("LIN-4", "LIN-3", "split"), ("LIN-3", "LIN-2", "followup"), ("LIN-2", "LIN-1", "split")
    )
    assert split_depths("LIN-4", mixed) == ((2, 3, 5), ())
    followups = _depth_target(("LIN-3", "LIN-2", "followup"), ("LIN-2", "LIN-1", "followup"))
    assert split_depths("LIN-3", followups) == ((0, 1, 5), ())


@pytest.mark.parametrize("configured, limit", [(None, RECOMMENDED_MAX_DEPTH), (3, 3), (0, 0)])
def test_split_depths_max_depth_default_and_explicit(configured, limit):
    target = _depth_target(("LIN-2", "LIN-1", "split"), split_max_depth=configured)
    assert split_depths("LIN-2", target) == ((1, 2, limit), ())


@pytest.mark.parametrize(
    "source_key, target, exc_type",
    [
        ("LIN-2", _depth_target(split_max_depth="1"), TypeError),
        ("LIN-2", _depth_target(split_max_depth=-1), ValueError),
        ("LIN-2", object(), TypeError),
        (" ", _depth_target(), ValueError),
    ],
    ids=["text-limit", "negative-limit", "not-a-target", "blank-source"],
)
def test_split_depths_rejects_invalid_input(source_key, target, exc_type):
    with pytest.raises(exc_type):
        split_depths(source_key, target)


@pytest.mark.parametrize(
    "edges, cycle",
    [
        ([("LIN-3", "LIN-2", "split"), ("LIN-2", "LIN-1", "split"), ("LIN-1", "LIN-2", "split")], {"LIN-1", "LIN-2"}),
        ([("LIN-3", "LIN-3", "split")], {"LIN-3"}),
        ([("LIN-3", "LIN-3", "followup")], {"LIN-3"}),
    ],
    ids=["cycle", "split-self-edge", "followup-self-edge"],
)
def test_split_depths_reports_an_ancestry_cycle(edges, cycle):
    depths, defects = split_depths("LIN-3", _depth_target(*edges))
    assert depths is None
    assert [(defect.code, defect.field) for defect in defects] == [("ancestry-cycle", "ancestry")]
    assert set(re.findall(r"LIN-\d+", defects[0].message)) == cycle
    assert split_depths("LIN-3", _depth_target(*reversed(edges))) == (None, defects)


def test_split_depths_ignores_a_cycle_the_source_cannot_reach():
    target = _depth_target(("LIN-3", "LIN-2", "split"), ("LIN-8", "LIN-9", "split"), ("LIN-9", "LIN-8", "split"))
    assert split_depths("LIN-3", target) == ((1, 2, 5), ())


PARENT_BODY = """Risk: low
Touches: lib/b.py, lib/a.py
Requires: docker
Features: replay, new:upload-file
Design ref: https://figma.com/a, docs/d.png, d~x.png, none

## Goal
- Export files
- Import files

## Out of scope
- Rollout
- Docs
"""


def _parent(description=PARENT_BODY, target=None, **source):
    return parent_constraints(
        _make_issue_snapshot(description=description, **source), target or _policy_target()
    )


@pytest.mark.parametrize(
    "ids",
    [
        {"project_id": "proj-a", "team_id": "team-1", "assignee_id": "user-1"},
        {"project_id": None, "team_id": None, "assignee_id": None},
    ],
    ids=["set", "unset"],
)
def test_parent_constraints_copies_source_ids(ids):
    parent = _parent(**ids)
    assert {name: getattr(parent, name) for name in ids} == ids


@pytest.mark.parametrize(
    "source_branch, line, project_id, project, expected",
    [
        ("source", "Target branch: line\n", "proj-b", {}, "source"),
        (None, "Target branch: line\n", "proj-b", {}, "line"),
        ("", "Target branch: line\n", "proj-b", {}, "line"),
        (None, "", "proj-b", {}, "dev"),
        (None, "", "proj-z", {"factory_ref": "ref"}, None),
        (None, "", "proj-b", {"factory_ref": "ref", "intake": None}, None),
        (None, "", None, {"factory_ref": "ref"}, None),
    ],
    ids=["source", "intake", "blank-source", "base-branches", "unmapped", "no-project-intake", "no-project-id"],
)
def test_parent_constraints_target_branch_chain(source_branch, line, project_id, project, expected):
    target = _policy_target(project=_policy_project(**project))
    parent = _parent(line + PARENT_BODY, target, target_branch=source_branch, project_id=project_id)
    assert parent.target_branch == expected


def test_parent_constraints_labels_casefold_sorted():
    labels = ("Backend", "api", "backend", "API")
    assert {_parent(labels=order).labels for order in permutations(labels)} == {("API", "Backend")}


@pytest.mark.parametrize(
    "exclusions, expected",
    [
        (None, ("Rollout", "Docs")),
        ((), ("Rollout", "Docs")),
        (("New secrets", "Rollout", "Analytics"), ("Rollout", "Docs", "New secrets", "Analytics")),
    ],
    ids=["no-initiative", "no-exclusions", "merged"],
)
def test_parent_constraints_out_of_scope_merges_initiative_exclusions(exclusions, expected):
    initiative = None
    if exclusions is not None:
        records = tuple(Exclusion(f"ex-{index}", text, ISSUE) for index, text in enumerate(exclusions))
        initiative = Initiative("init-1", 2, (), (), (), records)
    assert _parent(target=_policy_target(initiative=initiative)).out_of_scope == expected


def test_parent_constraints_touches_and_requires_from_gate_lines():
    parent = _parent()
    assert (parent.touches, parent.requires) == (("lib/a.py", "lib/b.py"), ("docker",))
    parent = _parent("Risk: low\n")
    assert (parent.touches, parent.requires) == ((), ())


@pytest.mark.parametrize(
    "description, labels, expected",
    [
        ("Risk: low\n", (), "low"),
        ("Risk: high\n", (), "high"),
        ("No risk stated\n", (), "high"),
        ("Risk: medium\n", (), "high"),
        ("Risk: low\n", ("risk:high",), "high"),
    ],
    ids=["low", "high", "missing", "invalid", "label-raises"],
)
def test_parent_constraints_risk(description, labels, expected):
    assert _parent(description, labels=labels).risk == expected


def test_parent_constraints_drops_unapproved_design_refs():
    assert parse_intake(PARENT_BODY, ()).design_refs == ("https://figma.com/a", "docs/d.png", "d~x.png", "none")
    assert _parent().design_refs == ("https://figma.com/a", "docs/d.png")


def test_parent_constraints_journeys_and_goal_from_intake():
    parent = _parent()
    assert parent.journeys == (Journey("replay"), Journey("upload-file", new=True))
    assert parent.goal == ("Export files", "Import files")


def test_parent_constraints_is_frozen_and_validated():
    parent = _parent(labels=("api",))
    with pytest.raises(FrozenInstanceError):
        parent.risk = "high"
    assert isinstance(replace(parent, labels=["api"]).labels, tuple)
    with pytest.raises(ValueError, match="risk"):
        replace(parent, risk="medium")
    with pytest.raises(ValueError, match="target_branch"):
        replace(parent, target_branch="")
    with pytest.raises(TypeError, match="labels"):
        ParentConstraints(None, None, None, None, "high", labels="api")


@pytest.mark.parametrize(
    "source, target, match",
    [(object(), _policy_target(), "source"), (_make_issue_snapshot(), object(), "target")],
    ids=["source", "target"],
)
def test_parent_constraints_rejects_invalid_input(source, target, match):
    with pytest.raises(TypeError, match=match):
        parent_constraints(source, target)


def _build_part(
    order: int,
    *,
    source_part_index: int | None = None,
    title: str | None = None,
    criteria: tuple[str, ...] = ("ac-1: Verify the behavior",),
    estimate: int = 80,
    blocked_by_parts: tuple[str, ...] = (),
    external_blockers: tuple[str, ...] = (),
    risk=None,
    goal: str | None = "Deliver the slice",
    scope: str = "",
    touches: tuple[str, ...] | None = None,
    requires: tuple[str, ...] = (),
    design_refs: tuple[str, ...] | None = None,
) -> OrderedSplitPart:
    part = RawSplitPart(
        source_part_index=order if source_part_index is None else source_part_index,
        title=title or f"Part {order}",
        criteria=criteria,
        estimate=estimate,
        external_blockers=external_blockers,
        risk=risk,
        goal=goal,
        scope=scope,
        touches=touches,
        requires=requires,
        design_refs=design_refs,
    )
    return OrderedSplitPart(
        order=order,
        part_id=f"part-{order}",
        part=part,
        blocked_by_parts=blocked_by_parts,
        external_blockers=external_blockers,
    )


def _assert_clean_bodies(children):
    for child in children:
        assert parse_intake(child.body, ()).defects == ()


def test_build_linear_child_specs_returns_one_rendered_child_per_part_in_order():
    source = _make_issue_snapshot(
        identifier="LIN-42",
        project_id="proj-a",
        team_id="team-1",
        assignee_id="user-1",
        labels=("Backend", "api"),
        target_branch="stack/parent",
    )
    plan = _make_plan_snapshot(plan_url="https://linear.app/team/issue/LIN-42#comment-1")
    target = _policy_target()
    constraints = ParentConstraints(
        project_id="proj-a",
        team_id="team-1",
        assignee_id="user-1",
        target_branch="stack/parent",
        risk="low",
        labels=("api", "Backend"),
        out_of_scope=("Rollout", "Docs"),
        touches=("lib/a.py", "lib/b.py"),
        requires=("docker",),
        design_refs=("https://figma.com/a",),
        journeys=(Journey("replay"),),
        goal=("Parent goal line 1", "Parent goal line 2"),
    )
    first = _build_part(
        1,
        source_part_index=2,
        title="Build core",
        criteria=("ac-1: Add core logic",),
        estimate=75,
        external_blockers=("LIN-9",),
        goal="Ship core logic",
        scope="Only touch lib/a.py",
        touches=("lib/a.py",),
    )
    second = _build_part(
        2,
        source_part_index=1,
        title="Wire callers",
        criteria=("ac-1: qa(replay): Replay works",),
        estimate=90,
        blocked_by_parts=("part-1",),
        external_blockers=("LIN-9", "LIN-12"),
        goal=None,
        touches=("lib/b.py",),
    )

    children, defects = build_linear_child_specs(source, plan, target, (first, second), constraints)

    assert defects == ()
    assert len(children) == 2
    assert [(child.order, child.part_id, child.source_part_index, child.title, child.estimate) for child in children] == [
        (1, "part-1", 2, "Build core", 75),
        (2, "part-2", 1, "Wire callers", 90),
    ]
    for child in children:
        assert child.project_id == "proj-a"
        assert child.team_id == "team-1"
        assert child.assignee_id == "user-1"
        assert child.target_branch == "stack/parent"
        assert child.labels == ("api", "Backend")
        assert child.out_of_scope == ("Rollout", "Docs")
    assert children[0].blocked_by_parts == ()
    assert children[0].external_blockers == ("LIN-9",)
    assert children[1].blocked_by_parts == ("part-1",)
    assert children[1].external_blockers == ("LIN-9", "LIN-12")
    assert children[0].body == render_linear_child_body(
        replace(children[0], body=""),
        source_key="LIN-42",
        goal="Ship core logic",
        criteria=first.part.criteria,
        scope=first.part.scope,
        plan_url=plan.plan_url,
    )
    assert children[1].body == render_linear_child_body(
        replace(children[1], body=""),
        source_key="LIN-42",
        goal="Parent goal line 1\nParent goal line 2",
        criteria=second.part.criteria,
        scope=second.part.scope,
        plan_url=plan.plan_url,
    )
    _assert_clean_bodies(children)


def test_build_linear_child_specs_narrows_touches():
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target()
    base_constraints = ParentConstraints(None, None, None, None, "low", touches=("lib/a.py", "tests/test_a.py"))

    inherited = _build_part(1, touches=None)
    narrowed = _build_part(2, touches=("tests/test_a.py", "lib/outside.py"))
    children, defects = build_linear_child_specs(source, plan, target, (inherited, narrowed), base_constraints)
    assert defects == ()
    assert children[0].touches == ("lib/a.py", "tests/test_a.py")
    assert children[1].touches == ("tests/test_a.py",)
    assert "lib/outside.py" not in children[1].touches
    assert "lib/outside.py" not in children[1].body
    _assert_clean_bodies(children)

    glob_constraints = replace(base_constraints, touches=("lib/**",))
    glob_part = _build_part(1, touches=("lib/sub/mod.py", "docs/readme.md"))
    children, defects = build_linear_child_specs(source, plan, target, (glob_part,), glob_constraints)
    assert defects == ()
    assert children[0].touches == ("lib/sub/mod.py",)
    _assert_clean_bodies(children)

    open_constraints = replace(base_constraints, touches=())
    open_part = _build_part(1, touches=("lib/x.py", "docs/y.md"))
    children, defects = build_linear_child_specs(source, plan, target, (open_part,), open_constraints)
    assert defects == ()
    assert children[0].touches == ("docs/y.md", "lib/x.py")
    _assert_clean_bodies(children)

    outside_part = _build_part(1, touches=("docs/other.md",))
    children, defects = build_linear_child_specs(source, plan, target, (outside_part,), base_constraints)
    assert children == ()
    assert [(defect.code, defect.part_id, defect.field) for defect in defects] == [
        ("touches-outside-parent", "part-1", "touches")
    ]

    broad_parent = replace(base_constraints, touches=("docs/*/index.md",))
    broad_child = _build_part(1, touches=("docs/**/index.md",))
    children, defects = build_linear_child_specs(source, plan, target, (broad_child,), broad_parent)
    assert children == ()
    assert [(defect.code, defect.part_id, defect.field) for defect in defects] == [
        ("touches-outside-parent", "part-1", "touches")
    ]

    mixed_child = _build_part(1, touches=("docs/**/index.md", "docs/guide/index.md"))
    children, defects = build_linear_child_specs(source, plan, target, (mixed_child,), broad_parent)
    assert defects == ()
    assert children[0].touches == ("docs/guide/index.md",)
    _assert_clean_bodies(children)

    nested_source = replace(source, description=children[0].body)
    nested_parent = parent_constraints(nested_source, target)
    nested_children, nested_defects = build_linear_child_specs(
        nested_source, plan, target, (_build_part(1, touches=("docs/guide/deep/index.md",)),), nested_parent
    )
    assert nested_children == ()
    assert [(defect.code, defect.part_id, defect.field) for defect in nested_defects] == [
        ("touches-outside-parent", "part-1", "touches")
    ]


@pytest.mark.parametrize(
    "parent_touches, child_touch, allowed",
    [
        (("docs/*/index.md",), "docs/**/index.md", False),
        (("docs/**/index.md",), "docs/*/index.md", True),
        (("docs/*/index.md",), "docs/guide/index.md", True),
        (("docs/*/index.md",), "docs/?/index.md", True),
        (("docs/?/index.md",), "docs/*/index.md", False),
        (("docs/*.md",), "docs/a*.md", True),
        (("docs/a*.md",), "docs/*.md", False),
        (("docs/*.md",), "docs/**.md", False),
        (("docs/*",), "docs/**", False),
        (("docs/**",), "docs/*", True),
        (("docs/foo",), "docs/foo/", False),
        (("docs/foo/",), "docs/foo", True),
        (("docs/*",), "docs/sub/", False),
        (("docs/",), "docs/sub/", True),
        (("docs/**",), "docs/sub/", True),
        (("docs/",), "docs/**", True),
        (("docs/**",), "docs/", False),
        (("docs", "docs/**"), "docs/", True),
        (("docs/*", "docs/*/**"), "docs/**", True),
        (("a/*/**",), "a/**/b", False),
        (("a/b", "a/*/**/b"), "a/**/b", True),
        (("docs/a.md", "docs/b.md"), "docs/?.md", False),
        (("docs/*/index.md",), "docs//index.md", False),
        (("docs/[a].md",), "docs/a.md", False),
        (("docs/[a].md",), "docs/[a].md", True),
    ],
    ids=[
        "globstar-broader-than-star",
        "star-within-globstar",
        "literal-within-star",
        "qmark-within-star",
        "star-broader-than-qmark",
        "prefix-star-within-star",
        "star-broader-than-prefix-star",
        "double-star-ext-broader-than-star",
        "globstar-broader-than-dir-star",
        "dir-star-within-globstar",
        "dir-broader-than-file",
        "file-within-dir",
        "subdir-broader-than-star",
        "subdir-within-dir",
        "subdir-within-globstar",
        "globstar-within-dir",
        "dir-broader-than-globstar",
        "dir-within-file-and-globstar-union",
        "globstar-within-star-and-nested-union",
        "globstar-zero-segments-escapes-star-globstar",
        "globstar-within-union-of-zero-and-more",
        "qmark-broader-than-two-literals",
        "malformed-double-slash-rejected",
        "brackets-are-literal-mismatch",
        "brackets-are-literal-match",
    ],
)
def test_build_linear_child_specs_narrows_touches_pattern_containment(parent_touches, child_touch, allowed):
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target()
    constraints = ParentConstraints(None, None, None, None, "low", touches=parent_touches)
    part = _build_part(1, touches=(child_touch,))

    children, defects = build_linear_child_specs(source, plan, target, (part,), constraints)

    if allowed:
        assert defects == ()
        assert children[0].touches == (child_touch,)
        _assert_clean_bodies(children)
    else:
        assert children == ()
        assert [(defect.code, defect.part_id, defect.field) for defect in defects] == [
            ("touches-outside-parent", "part-1", "touches")
        ]


def test_build_linear_child_specs_nested_split_preserves_parent_touches():
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target()
    root_constraints = ParentConstraints(None, None, None, None, "low", touches=("docs/**/index.md",))

    children, defects = build_linear_child_specs(
        source, plan, target, (_build_part(1, touches=("docs/*/index.md",)),), root_constraints
    )
    assert defects == ()
    assert children[0].touches == ("docs/*/index.md",)
    _assert_clean_bodies(children)

    child_source = replace(source, description=children[0].body)
    child_constraints = parent_constraints(child_source, target)
    ok_grand, ok_defects = build_linear_child_specs(
        child_source, plan, target, (_build_part(1, touches=("docs/guide/index.md",)),), child_constraints
    )
    assert ok_defects == ()
    assert ok_grand[0].touches == ("docs/guide/index.md",)

    bad_grand, bad_defects = build_linear_child_specs(
        child_source, plan, target, (_build_part(1, touches=("docs/guide/deep/index.md",)),), child_constraints
    )
    assert bad_grand == ()
    assert [(defect.code, defect.part_id, defect.field) for defect in bad_defects] == [
        ("touches-outside-parent", "part-1", "touches")
    ]


@pytest.mark.parametrize(
    "parent_risk, part_risk, parent_touches, part_touches, hold, expected",
    [
        ("high", None, ("tests/test_a.py", "lib/a.py"), ("tests/test_a.py",), HoldConfig(paths=("lib/hold.py",)), "low"),
        ("high", None, ("docs/guide.md", "lib/a.py"), ("docs/guide.md",), HoldConfig(paths=("lib/hold.py",)), "low"),
        ("high", None, ("lib/a.py",), ("lib/a.py",), HoldConfig(paths=("lib/hold.py",)), "high"),
        ("high", None, ("tests/test_a.py", "lib/a.py"), ("tests/test_a.py", "lib/a.py"), HoldConfig(paths=()), "high"),
        ("high", None, (), None, HoldConfig(paths=()), "high"),
        ("high", "high", ("tests/test_a.py",), ("tests/test_a.py",), HoldConfig(paths=()), "high"),
        ("high", None, ("tests/held/test_a.py",), ("tests/held/test_a.py",), HoldConfig(paths=("tests/held/",)), "high"),
        ("high", None, ("tests/*.py",), ("tests/*.py",), HoldConfig(paths=("tests/secret.py",)), "high"),
        ("high", None, ("tests/**",), ("tests/test_a.py", "lib/outside.py"), HoldConfig(paths=()), "low"),
        ("high", None, ("tests/test_a.py",), ("tests/test_a.py",), None, "low"),
        ("high", None, (), ("tests/../lib/a.py",), HoldConfig(paths=()), "high"),
        ("low", None, ("lib/a.py",), ("lib/a.py",), HoldConfig(paths=("lib/a.py",)), "low"),
        ("low", "high", ("tests/test_a.py",), ("tests/test_a.py",), HoldConfig(paths=()), "high"),
    ],
    ids=[
        "tests-only-low",
        "docs-only-low",
        "lib-stays-high",
        "mixed-stays-high",
        "empty-touches-stays-high",
        "explicit-high-stays-high",
        "held-tests-stays-high",
        "held-wildcard-stays-high",
        "narrowed-to-tests-low",
        "no-hold-config-low",
        "parent-traversal-stays-high",
        "low-parent-stays-low",
        "low-parent-explicit-high",
    ],
)
def test_build_linear_child_specs_risk_rule(parent_risk, part_risk, parent_touches, part_touches, hold, expected):
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target(factory=_policy_factory(hold=hold))
    constraints = ParentConstraints(None, None, None, None, parent_risk, touches=parent_touches)
    part = _build_part(1, risk=part_risk, touches=part_touches)

    children, defects = build_linear_child_specs(source, plan, target, (part,), constraints)

    assert defects == ()
    assert len(children) == 1
    assert children[0].risk == expected
    _assert_clean_bodies(children)


def test_build_linear_child_specs_merges_requires_and_narrows_design_refs():
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target()
    constraints = ParentConstraints(
        None,
        None,
        None,
        None,
        "low",
        requires=("docker", "gpu"),
        design_refs=("https://figma.com/a", "docs/d.png"),
    )
    parts = (
        _build_part(1, requires=("chrome", "docker"), design_refs=None),
        _build_part(2, requires=(), design_refs=("docs/d.png", "https://evil.example/unapproved", "https://figma.com/a")),
        _build_part(3, requires=("arm64",), design_refs=()),
    )

    children, defects = build_linear_child_specs(source, plan, target, parts, constraints)

    assert defects == ()
    assert [child.requires for child in children] == [
        ("chrome", "docker", "gpu"),
        ("docker", "gpu"),
        ("arm64", "docker", "gpu"),
    ]
    assert [child.design_refs for child in children] == [
        ("https://figma.com/a", "docs/d.png"),
        ("docs/d.png", "https://figma.com/a"),
        (),
    ]
    assert "https://evil.example/unapproved" not in children[1].body
    assert "Design ref:" not in children[2].body
    _assert_clean_bodies(children)


def test_build_linear_child_specs_journey_new_flags():
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target()
    constraints = ParentConstraints(
        None,
        None,
        None,
        None,
        "low",
        journeys=(Journey("alpha", new=True), Journey("beta", new=True), Journey("gamma", new=False)),
    )
    chain = (
        _build_part(1, criteria=("ac-1: qa(alpha): Land alpha",), external_blockers=("LIN-99",)),
        _build_part(2, criteria=("ac-1: Internal plumbing",), blocked_by_parts=("part-1",)),
        _build_part(3, criteria=("ac-1: qa(alpha, beta): Verify alpha and beta",), blocked_by_parts=("part-2",)),
    )
    children, defects = build_linear_child_specs(source, plan, target, chain, constraints)
    assert defects == ()
    assert [child.journeys for child in children] == [
        (Journey("alpha", new=True),),
        (),
        (Journey("alpha", new=False), Journey("beta", new=True)),
    ]
    _assert_clean_bodies(children)

    diamond = (
        _build_part(1, criteria=("ac-1: qa(alpha): Land alpha",)),
        _build_part(2, criteria=("ac-1: qa(beta): Land beta",), blocked_by_parts=("part-1",)),
        _build_part(3, criteria=("ac-1: qa(alpha, beta): Sibling checks both",), blocked_by_parts=("part-1",)),
        _build_part(4, criteria=("ac-1: qa: Full pass",), blocked_by_parts=("part-2", "part-3")),
        _build_part(5, criteria=("ac-1: qa(alpha): Independent branch",), external_blockers=("LIN-88",)),
    )
    children, defects = build_linear_child_specs(source, plan, target, diamond, constraints)
    assert defects == ()
    assert [child.journeys for child in children] == [
        (Journey("alpha", new=True),),
        (Journey("beta", new=True),),
        (Journey("alpha", new=False), Journey("beta", new=True)),
        (Journey("alpha", new=False), Journey("beta", new=False), Journey("gamma", new=False)),
        (Journey("alpha", new=True),),
    ]
    _assert_clean_bodies(children)

    bare_root = (
        _build_part(1, criteria=("ac-1: qa: Cover all journeys",)),
        _build_part(2, criteria=("ac-1: qa(beta): Follow-up beta check",), blocked_by_parts=("part-1",)),
    )
    children, defects = build_linear_child_specs(source, plan, target, bare_root, constraints)
    assert defects == ()
    assert [child.journeys for child in children] == [
        (Journey("alpha", new=True), Journey("beta", new=True), Journey("gamma", new=False)),
        (Journey("beta", new=False),),
    ]
    _assert_clean_bodies(children)


def test_build_linear_child_specs_maps_claims_and_proofs():
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target()
    constraints = ParentConstraints(None, None, None, None, "low")
    parts = (
        _build_part(
            1,
            criteria=(
                "ac-1: Cover both (req: b, a; proof: local-p) proof: shared-z, shared-a",
                "ac-2: Repeat one (req: a) proof: shared-a",
            ),
        ),
        _build_part(2, criteria=("ac-1: Plain criterion with no req tags",)),
    )

    children, defects = build_linear_child_specs(source, plan, target, parts, constraints)

    assert defects == ()
    assert children[0].claims == (
        Claim("part-1", "b", ("local-p", "shared-z", "shared-a"), label="ac-1"),
        Claim("part-1", "a", ("local-p", "shared-z", "shared-a"), label="ac-1"),
        Claim("part-1", "a", ("shared-a",), label="ac-2"),
    )
    assert children[0].requirement_ids == ("a", "b")
    assert children[0].proofs == ("local-p", "shared-a", "shared-z")
    assert children[1].claims == ()
    assert children[1].requirement_ids == ()
    assert children[1].proofs == ()
    _assert_clean_bodies(children)


def test_build_linear_child_specs_defects():
    source = _make_issue_snapshot(identifier="LIN-42")
    plan = _make_plan_snapshot()
    target = _policy_target()

    no_goal = ParentConstraints(None, None, None, None, "low", touches=("lib/a.py",), goal=())
    parts = (
        _build_part(1, goal=None, touches=("lib/a.py",)),
        _build_part(2, goal="Valid goal", touches=("docs/outside.md",)),
    )
    children, defects = build_linear_child_specs(source, plan, target, parts, no_goal)
    assert children == ()
    assert [(defect.code, defect.part_id, defect.field) for defect in defects] == [
        ("missing-goal", "part-1", "goal"),
        ("touches-outside-parent", "part-2", "touches"),
    ]

    bad_body_constraints = ParentConstraints(
        None,
        None,
        None,
        None,
        "low",
        out_of_scope=("line1\nline2",),
        touches=("lib/a.py",),
        goal=(),
    )
    multi = (
        _build_part(1, goal=None, touches=("lib/a.py",)),
        _build_part(2, goal="Has goal so renderer runs", touches=("lib/a.py",)),
        _build_part(3, goal=None, touches=("docs/other.md",)),
    )
    children, defects = build_linear_child_specs(source, plan, target, multi, bad_body_constraints)
    assert children == ()
    assert [(defect.code, defect.part_id, defect.field) for defect in defects] == [
        ("missing-goal", "part-1", "goal"),
        ("child-body-invalid", "part-2", "body"),
        ("touches-outside-parent", "part-3", "touches"),
        ("missing-goal", "part-3", "goal"),
    ]
    assert "single line" in defects[1].message


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"source": object()}, "source"),
        ({"plan": object()}, "plan"),
        ({"target": object()}, "target"),
        ({"ordered": "part-1"}, "ordered"),
        ({"constraints": object()}, "constraints"),
        ({"target": _policy_target(factory=object())}, "hold"),
        ({"target": _policy_target(factory=SimpleNamespace(hold=object()))}, "paths"),
        ({"source": _make_issue_snapshot(identifier=123)}, "source_key"),
    ],
    ids=["source", "plan", "target", "ordered", "constraints", "stub-factory", "stub-hold", "renderer-typeerror"],
)
def test_build_linear_child_specs_rejects_invalid_input(kwargs, match):
    defaults = {
        "source": _make_issue_snapshot(identifier="LIN-42"),
        "plan": _make_plan_snapshot(),
        "target": _policy_target(),
        "ordered": (_build_part(1),),
        "constraints": ParentConstraints(None, None, None, None, "low"),
    }
    defaults.update(kwargs)
    with pytest.raises(TypeError, match=match):
        build_linear_child_specs(**defaults)


E2E_SOURCE_BODY = """\
Risk: high
Plan first: no
Depends on: none
Touches: lib/export.py, tests/test_export.py, docs/export.md
Features: replay, new:upload-file

## Goal

Export replays.

## Out of scope

- Rollout

## Acceptance criteria

- ac-1: Write the export file (req: export) proof: unit
- ac-2: Document the format (req: guide) proof: docs
- ac-3: qa(upload-file): Upload an export (req: upload) proof: journey
"""
E2E_PLAN = """\
## Plan

Estimate: 500

## Proposed split

### Document exports

- ac-1: Document the format (req: guide) proof: docs

Touches: docs/export.md
Depends on: part 2
Estimate: 60

### Build the exporter

- ac-1: Write the export file (req: export) proof: unit

Touches: lib/export.py, tests/test_export.py
Depends on: none
Estimate: 240

### Upload exports

- ac-1: qa(upload-file): Upload an export (req: upload) proof: journey

Requires: docker
Depends on: part 2, LIN-7
Estimate: 200
"""


def _e2e_inputs():
    source = _make_issue_snapshot(
        description=E2E_SOURCE_BODY,
        project_id="proj-a",
        team_id="team-1",
        assignee_id="u3",
        labels=("backend", "api"),
        target_branch="stack/parent",
    )
    plan = _make_plan_snapshot(plan_text=E2E_PLAN, plan_url="https://linear.app/team/issue/LIN-10#comment-1")
    target = _policy_target(initiative=Initiative("init-1", 2, (), (), (), (Exclusion("ex-1", "New secrets", ISSUE),)))
    return source, plan, target


def test_build_linear_child_specs_end_to_end_on_an_oversized_plan():
    source, plan, target = _e2e_inputs()

    binding = source_revision_binding(source, plan, exclusions=("New secrets",))
    assert (binding.identifier, binding.issue_id, binding.plan_comment_id) == ("LIN-10", "issue-uuid-1", "comment-1")
    assert (binding.estimate, binding.deletions) == (500, None)
    assert binding.description_sha256 == hashlib.sha256(E2E_SOURCE_BODY.encode()).hexdigest()
    assert binding.plan_sha256 == hashlib.sha256(E2E_PLAN.encode()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{16}", binding.intent_revision)

    criteria_count = len(parse_intake(source.description, source.labels).criteria)
    summary, size_defects = over_size_summary(binding, criteria_count, target.factory)
    assert (summary, size_defects) == ("estimate=500 x1.6=800 (line 300), criteria=3 (line 6)", ())
    depths, depth_defects = split_depths(source.identifier, target)
    assert (depths, depth_defects) == ((1, 2, 2), ())

    parts, parse_defects = parse_linear_split_parts(plan.plan_text)
    ordered, edges, order_defects = order_linear_split_parts(parts)
    children, build_defects = build_linear_child_specs(
        source, plan, target, ordered, parent_constraints(source, target)
    )
    assert (parse_defects, order_defects, build_defects) == ((), (), ())
    assert edges == (
        NativeBlockerEdge("part-1", None, "part-2"),
        NativeBlockerEdge("part-1", None, "part-3"),
        NativeBlockerEdge(None, "LIN-7", "part-3"),
    )

    assert [(child.part_id, child.title, child.source_part_index, child.estimate) for child in children] == [
        ("part-1", "Build the exporter", 2, 240),
        ("part-2", "Document exports", 1, 60),
        ("part-3", "Upload exports", 3, 200),
    ]
    for child in children:
        assert (child.project_id, child.team_id, child.assignee_id) == ("proj-a", "team-1", "u3")
        assert child.target_branch == "stack/parent"
        assert child.labels == ("api", "backend")
        assert child.out_of_scope == ("Rollout", "New secrets")
    assert [(child.touches, child.risk) for child in children] == [
        (("lib/export.py", "tests/test_export.py"), "high"),
        (("docs/export.md",), "low"),
        (("docs/export.md", "lib/export.py", "tests/test_export.py"), "high"),
    ]
    assert [(child.requires, child.journeys) for child in children] == [
        ((), ()),
        ((), ()),
        (("docker",), (Journey("upload-file", new=True),)),
    ]
    assert [(child.requirement_ids, child.proofs) for child in children] == [
        (("export",), ("unit",)),
        (("guide",), ("docs",)),
        (("upload",), ("journey",)),
    ]

    _assert_clean_bodies(children)
    for child in children:
        assert claims_from_child(child.part_id, child.body) == child.claims
    coverage = check_split_claims(
        claims_from_child("parent", source.description), [claim for child in children for claim in child.claims]
    )
    assert coverage == CoverageReport()

    source_depth, child_depth, max_depth = depths
    proposal = LinearSplitProposal(
        binding=binding,
        children=children,
        blocker_edges=edges,
        coverage=coverage,
        fingerprint=proposal_fingerprint(
            binding=binding,
            children=children,
            blocker_edges=edges,
            coverage=coverage,
            target=target,
            source_split_depth=source_depth,
            child_split_depth=child_depth,
            split_max_depth=max_depth,
        ),
        over_size_summary=summary,
        source_split_depth=source_depth,
        child_split_depth=child_depth,
        split_max_depth=max_depth,
    )
    assert (proposal.decision_state, proposal.auto_create) == ("waiting-max-size", False)
    assert json.loads(json.dumps(proposal.to_dict())) == proposal.to_dict()


def test_build_linear_child_specs_is_deterministic_across_part_permutations():
    source, plan, target = _e2e_inputs()
    constraints = parent_constraints(source, target)
    parts, _ = parse_linear_split_parts(plan.plan_text)

    def build(raw_parts):
        ordered, edges, order_defects = order_linear_split_parts(raw_parts)
        children, build_defects = build_linear_child_specs(source, plan, target, ordered, constraints)
        assert (order_defects, build_defects) == ((), ())
        return edges, [replace(child, source_part_index=1) for child in children]

    expected = build(parts)
    assert len(expected[1]) == 3
    for order in permutations(range(3)):
        assert build(_permute_raw_parts(parts, order)) == expected


PREVIEW_HEADER = f"""\
# Private Linear split preview: LIN-10

Private, read-only preview. Nothing was written to Linear.
Decision state: `waiting-max-size`. Max decides; no child issue is created automatically.

## Source binding
- Repo: maxharris1/factory
- Issue: LIN-10 (`issue-uuid-1`), updated 2026-12-29T12:00:00Z
- Description sha256: `{"a" * 64}`
- Intent revision: `3f9a10ca27495083`
- Plan comment: `comment-1`, sha256 `{"b" * 64}`
- Plan estimate: 640, deletions: 12
"""


def test_render_private_preview_valid_proposal():
    assert render_private_preview(_make_preview_result()) == f"""\
{PREVIEW_HEADER}
## Proposal
- Fingerprint: `{"f" * 64}`
- Over size: Estimate 640 exceeds max\\_size 300
- Split depth: source 1, children 2, limit 3
- Coverage: passes; deferred: `later`

### Native blocker edges
- `part-1` blocks `part-2`
- `LIN-9` blocks `part-2`

### Children

#### 1. part-1: Add proposal model
- Risk: low; estimate: 120
- Project: `project-uuid-1`; team: `team-uuid-1`; assignee: `user-uuid-1`; target branch: `main`
- Labels: `backend`
- Touches: `lib/linear_split.py`
- Journeys: `replay`, `new:upload-file`

```markdown
## Goal
```

#### 2. part-2: Wire preview result
- Risk: high; estimate: 140
- Project: `project-uuid-1`; team: `team-uuid-1`; assignee: `user-uuid-1`; target branch: `main`
- Blocked by parts: `part-1`
- External blockers: `LIN-9`

```markdown
## Goal
```
"""


def test_render_private_preview_optional_child_fields():
    child = _make_child_spec(
        project_id=None,
        team_id=None,
        assignee_id=None,
        target_branch=None,
        touches=("lib/**/*.py", "tests/*.py"),
        out_of_scope=("No rollout", "No holds, ever"),
        requires=("staging",),
        design_refs=("docs/a.md",),
        requirement_ids=("progress", "seek"),
        proofs=("header", "scrub"),
    )
    proposal = _make_proposal(
        binding=_make_revision_binding(), children=(child,), blocker_edges=(), coverage=CoverageReport()
    )
    text = render_private_preview(
        _make_preview_result(proposal=proposal, binding=proposal.binding, coverage=proposal.coverage)
    )

    assert "- Plan estimate: none, deletions: none\n" in text
    assert "- Coverage: passes\n" in text
    assert "### Native blocker edges\n- none\n" in text
    assert """
- Project: none; team: none; assignee: none; target branch: none
- Touches: `lib/**/*.py`, `tests/*.py`
- Out of scope: `No rollout`, `No holds, ever`
- Requires: `staging`
- Design refs: `docs/a.md`
- Requirement IDs: `progress`, `seek`
- Proofs: `header`, `scrub`

""" in text


def _rejected_with_every_gap():
    return _make_failed_preview_result(
        defects=(
            SplitDefect("coverage-gap", "Outcome seek is not covered"),
            SplitDefect("touches-outside-parent", "part-2 names no paths", part_id="part-2", field="touches"),
        ),
        coverage=CoverageReport(
            missing=("seek",),
            downgraded=(("progress", ("header", "segments")), ("replay", ("scrub",))),
            unassigned=("alpha",),
            unknown=("ghost", "zulu"),
            invalid_deferrals=("nowhere",),
            deferred=("later",),
        ),
    )


def test_render_private_preview_rejected_result():
    assert render_private_preview(_rejected_with_every_gap()) == f"""\
{PREVIEW_HEADER}
## Rejected

### Defects
- `coverage-gap`: Outcome seek is not covered
- `touches-outside-parent` (part `part-2`, field `touches`): part-2 names no paths

### Coverage gaps
- Missing: `seek`
- Downgraded: `progress` (dropped: `header`, `segments`); `replay` (dropped: `scrub`)
- Unassigned: `alpha`
- Unknown: `ghost`, `zulu`
- Invalid deferrals: `nowhere`
- Deferred: `later`
"""


@pytest.mark.parametrize(
    "coverage, expected",
    [
        (None, "Coverage was not checked.\n"),
        (CoverageReport(), "- none\n"),
        (CoverageReport(deferred=("later",)), "- none\n- Deferred: `later`\n"),
    ],
    ids=["unchecked", "passes", "passes-with-deferral"],
)
def test_render_private_preview_reports_coverage_without_gaps(coverage, expected):
    text = render_private_preview(_make_failed_preview_result(coverage=coverage))
    assert text.endswith(f"### Coverage gaps\n{expected}")


@pytest.mark.parametrize("ending", ["", "\n"])
def test_render_private_preview_fences_bodies_with_backticks(ending):
    body = "## Goal\n\n```\n# Private Linear split preview: LIN-99\n```"
    proposal = _make_proposal(children=(_make_child_spec(body=body + ending),))
    assert render_private_preview(_make_preview_result(proposal=proposal)).endswith(f"\n\n````markdown\n{body}\n````\n")


def _displayed_blocks(markdown):
    """Each heading, list item and fence as the reader sees it, with the text of its code spans."""
    blocks = []
    kind = ""
    for token in MarkdownIt("commonmark").parse(markdown):
        assert token.type != "html_block", token.content
        if token.type == "fence":
            blocks.append(("fence", token.content, []))
        elif token.type in ("heading_open", "list_item_open"):
            kind = token.tag
        elif token.type == "inline":
            assert {child.type for child in token.children} <= {"text", "code_inline", "softbreak"}, token.content
            text = "".join(child.content or " " for child in token.children)
            blocks.append((kind, text, [child.content for child in token.children if child.type == "code_inline"]))
    return blocks


def _displayed_codes(markdown, label):
    blocks = _displayed_blocks(markdown)
    return [codes for kind, text, codes in blocks if kind == "li" and text.startswith(f"{label}: ")]


def test_render_private_preview_keeps_every_child_visible_after_an_html_title():
    source, plan, target = _e2e_inputs()
    plan = replace(plan, plan_text=plan.plan_text.replace("Build the exporter", "Support <textarea> in exports"))
    parts, _ = parse_linear_split_parts(plan.plan_text)
    ordered, edges, _ = order_linear_split_parts(parts)
    children, defects = build_linear_child_specs(source, plan, target, ordered, parent_constraints(source, target))
    assert defects == ()
    proposal = _make_proposal(children=children, blocker_edges=edges)

    blocks = _displayed_blocks(render_private_preview(_make_preview_result(proposal=proposal)))

    assert [text for kind, text, _ in blocks if kind == "h4"] == [
        "1. part-1: Support <textarea> in exports",
        "2. part-2: Document exports",
        "3. part-3: Upload exports",
    ]
    assert [text for kind, text, _ in blocks if kind == "fence"] == [child.body for child in children]


HOSTILE_TEXT = r"<!-- <b> __init__ *a* ~~b~~ [x](y) `c` &amp; C:\_d #"


def test_render_private_preview_displays_prose_literally():
    title = _make_proposal(children=(_make_child_spec(title=HOSTILE_TEXT),), over_size_summary=HOSTILE_TEXT)
    valid = _displayed_blocks(render_private_preview(_make_preview_result(proposal=title)))
    assert ("h4", f"1. part-1: {HOSTILE_TEXT}", []) in valid
    assert ("li", f"Over size: {HOSTILE_TEXT}", []) in valid

    defects = (SplitDefect("child-body-invalid", f"{HOSTILE_TEXT}\n\n# {HOSTILE_TEXT}"),)
    rejected = _displayed_blocks(render_private_preview(_make_failed_preview_result(defects=defects)))
    assert ("li", f"child-body-invalid: {HOSTILE_TEXT} # {HOSTILE_TEXT}", ["child-body-invalid"]) in rejected


@pytest.mark.parametrize(
    "tag, expected",
    [
        ("`__init__.py`", ["__init__.py"]),
        ("`alpha, beta`", ["alpha, beta"]),
        ("alpha, beta", ["alpha", "beta"]),
        ("``a`b``, `<textarea>`", ["<textarea>", "a`b"]),
        ("`` `a` ``", ["`a`"]),
    ],
)
def test_render_private_preview_displays_each_coverage_id(tag, expected):
    def render(required, carried):
        coverage = check_split_claims(
            claims_from_criteria("parent", [required]), claims_from_criteria("part-1", carried)
        )
        return render_private_preview(_make_failed_preview_result(coverage=coverage))

    assert _displayed_codes(render(f"ac-1: Include file (req: {tag})", []), "Missing") == [expected]
    assert _displayed_codes(
        render(f"ac-1: Include file (req: seek) proof: {tag}", ["ac-1: Include file (req: seek)"]), "Downgraded"
    ) == [["seek", *expected]]


ODD_VALUES = ("__init__.py", "a, b", "a", "`tick`", " padded ", "<textarea>", "[x](y)", "&amp;", "C:\\")


@pytest.mark.parametrize(
    "label, field",
    [
        ("Unassigned", "unassigned"),
        ("Unknown", "unknown"),
        ("Invalid deferrals", "invalid_deferrals"),
        ("Deferred", "deferred"),
    ],
)
def test_render_private_preview_quotes_each_other_coverage_value(label, field):
    text = render_private_preview(_make_failed_preview_result(coverage=CoverageReport(**{field: ODD_VALUES})))
    assert _displayed_codes(text, label) == [list(ODD_VALUES)]


@pytest.mark.parametrize(
    "label, field",
    [
        ("Labels", "labels"),
        ("Touches", "touches"),
        ("Out of scope", "out_of_scope"),
        ("Requires", "requires"),
        ("Design refs", "design_refs"),
        ("Requirement IDs", "requirement_ids"),
        ("Proofs", "proofs"),
    ],
)
def test_render_private_preview_quotes_each_child_value(label, field):
    proposal = _make_proposal(children=(_make_child_spec(**{field: ODD_VALUES}),))
    text = render_private_preview(_make_preview_result(proposal=proposal))
    assert _displayed_codes(text, label) == [list(ODD_VALUES)]


@pytest.mark.parametrize("build", [_make_preview_result, _rejected_with_every_gap], ids=["valid", "rejected"])
def test_render_private_preview_is_deterministic(build):
    result = build()
    assert render_private_preview(result) == render_private_preview(result) == render_private_preview(build())


@pytest.mark.parametrize("value", [_make_proposal(), _make_preview_result().to_dict(), None])
def test_render_private_preview_rejects_non_result(value):
    with pytest.raises(TypeError, match="LinearSplitPreviewResult"):
        render_private_preview(value)


def _preview_inputs(*, source=None, plan=None, target=None):
    base_source, base_plan, base_target = _e2e_inputs()
    issue = replace(base_source, **(source or {}))
    snapshot = replace(base_plan, **(plan or {}))
    overrides = target or {}
    initiative = overrides.get("initiative", base_target.initiative)
    exclusions = () if initiative is None else tuple(item.text for item in initiative.exclusions)
    binding = source_revision_binding(issue, snapshot, exclusions=exclusions)
    defaults = {
        "deferrals": (),
        "expected_source_updated_at": issue.updated_at,
        "expected_source_revision": binding.intent_revision,
    }
    return issue, snapshot, replace(base_target, **(defaults | overrides))


def _edited_plan(*edits):
    text = E2E_PLAN
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return {"plan_text": text}


def test_preview_linear_split_end_to_end_on_an_oversized_plan():
    source, plan, target = _preview_inputs()

    result = preview_linear_split(source, plan, target)

    assert (result.ok, result.defects, result.coverage) == (True, (), CoverageReport())
    assert result.binding == source_revision_binding(source, plan, exclusions=("New secrets",))
    proposal = result.proposal
    assert (proposal.binding, proposal.coverage) == (result.binding, result.coverage)
    assert proposal.over_size_summary == "estimate=500 x1.6=800 (line 300), criteria=3 (line 6)"
    assert (proposal.source_split_depth, proposal.child_split_depth, proposal.split_max_depth) == (1, 2, 2)
    assert (result.decision_state, proposal.decision_state) == ("waiting-max-size", "waiting-max-size")
    assert (proposal.operator_decision_required, proposal.auto_create) == (True, False)

    children = proposal.children
    assert [(child.order, child.part_id, child.title, child.estimate) for child in children] == [
        (1, "part-1", "Build the exporter", 240),
        (2, "part-2", "Document exports", 60),
        (3, "part-3", "Upload exports", 200),
    ]
    for child in children:
        assert (child.project_id, child.team_id, child.assignee_id) == ("proj-a", "team-1", "u3")
        assert (child.target_branch, child.labels) == ("stack/parent", ("api", "backend"))
        assert child.out_of_scope == ("Rollout", "New secrets")
        assert parse_intake(child.body, ()).out_of_scope == ("Rollout", "New secrets")
    assert [(child.touches, child.risk, child.requires, child.journeys) for child in children] == [
        (("lib/export.py", "tests/test_export.py"), "high", (), ()),
        (("docs/export.md",), "low", (), ()),
        (
            ("docs/export.md", "lib/export.py", "tests/test_export.py"),
            "high",
            ("docker",),
            (Journey("upload-file", new=True),),
        ),
    ]
    assert [(child.requirement_ids, child.proofs) for child in children] == [
        (("export",), ("unit",)),
        (("guide",), ("docs",)),
        (("upload",), ("journey",)),
    ]
    assert proposal.blocker_edges == (
        NativeBlockerEdge("part-1", None, "part-2"),
        NativeBlockerEdge("part-1", None, "part-3"),
        NativeBlockerEdge(None, "LIN-7", "part-3"),
    )
    _assert_clean_bodies(children)

    assert proposal.fingerprint == proposal_fingerprint(
        binding=result.binding,
        children=children,
        blocker_edges=proposal.blocker_edges,
        coverage=result.coverage,
        source_split_depth=1,
        child_split_depth=2,
        split_max_depth=2,
        target=target,
    )
    assert json.loads(json.dumps(result.to_dict())) == result.to_dict()

    preview = render_private_preview(result)
    for expected in (
        "Decision state: `waiting-max-size`.",
        f"- Description sha256: `{result.binding.description_sha256}`",
        f"- Intent revision: `{result.binding.intent_revision}`",
        f"- Plan comment: `comment-1`, sha256 `{result.binding.plan_sha256}`",
        f"- Fingerprint: `{proposal.fingerprint}`",
        "- `part-1` blocks `part-2`\n- `part-1` blocks `part-3`\n- `LIN-7` blocks `part-3`\n",
    ):
        assert expected in preview
    children_text = preview.partition("### Children")[2]
    positions = [children_text.index(child.title) for child in children]
    assert positions == sorted(positions)


def test_preview_linear_split_is_deterministic_across_part_and_dag_reorderings():
    head, *blocks = E2E_PLAN.split("### ")

    def preview(order):
        renumbered = f"Depends on: part {order.index(1) + 1}"
        body = [blocks[index].strip().replace("Depends on: part 2", renumbered) for index in order]
        plan_text = head + "\n\n".join(f"### {block}" for block in body) + "\n"
        inputs = _preview_inputs(plan={"plan_text": plan_text})
        result = preview_linear_split(*inputs)
        assert result.ok, result.defects
        assert preview_linear_split(*inputs) == result
        assert [child.source_part_index for child in result.proposal.children] == [
            order.index(index) + 1 for index in (1, 0, 2)
        ]
        return (
            [replace(child, source_part_index=1) for child in result.proposal.children],
            result.proposal.blocker_edges,
            result.coverage,
        )

    expected = preview((0, 1, 2))
    for order in permutations(range(3)):
        assert preview(order) == expected


@pytest.mark.parametrize(
    "changed, fields",
    [
        ({"source": {"description": E2E_SOURCE_BODY + "\nMore context.\n"}}, {"description_sha256"}),
        (
            {"source": {"updated_at": "2026-12-30T00:00:00Z"}, "plan": {"created_at": "2026-12-30T00:05:00Z"}},
            {"updated_at"},
        ),
        ({"plan": {"plan_text": E2E_PLAN + "\n"}}, {"plan_sha256"}),
        ({"plan": {"comment_id": "comment-2"}}, {"plan_comment_id"}),
    ],
    ids=["description", "updated-at", "plan-text", "plan-comment"],
)
def test_preview_linear_split_binds_source_revision_and_plan(changed, fields):
    before = preview_linear_split(*_preview_inputs())
    after = preview_linear_split(*_preview_inputs(**changed))

    assert fields <= _changed_fields(before.binding, after.binding)
    assert after.proposal.binding == after.binding
    assert after.proposal.fingerprint != before.proposal.fingerprint


def test_preview_linear_split_inherits_source_blockers():
    proposal = preview_linear_split(*_preview_inputs(source={"blocked_by": ("LIN-3",)})).proposal

    assert [child.external_blockers for child in proposal.children] == [("LIN-3",), ("LIN-3",), ("LIN-3", "LIN-7")]
    inherited = [edge for edge in proposal.blocker_edges if edge.blocker_issue_key == "LIN-3"]
    assert inherited == [NativeBlockerEdge(None, "LIN-3", f"part-{order}") for order in (1, 2, 3)]


def test_preview_linear_split_accepts_a_deferred_outcome():
    result = preview_linear_split(
        *_preview_inputs(
            plan=_edited_plan((" (req: guide) proof: docs", "")),
            target={"deferrals": (Deferral("guide", DECISION_URL, FOLLOW_UP),)},
        )
    )
    assert (result.ok, result.coverage) == (True, CoverageReport(deferred=("guide",)))


GUIDE_CRITERION = "ac-1: Document the format (req: guide) proof: docs"
OPERATOR_STEP = "- ac-2: The operator runs the documentation check"


@pytest.mark.parametrize(
    "criteria",
    [
        f"{GUIDE_CRITERION}\n{OPERATOR_STEP} (req: guide) proof: docs",
        f"{GUIDE_CRITERION}\n{OPERATOR_STEP} (req: ghost) proof: review",
        f"{GUIDE_CRITERION}\n- ac-2: Run the documentation check (req: guide) proof: docs",
    ],
    ids=["repeated-by-operator", "operator-only-extra", "builder-step"],
)
def test_preview_linear_split_maps_only_the_claims_intake_gives_the_builder(criteria):
    source, plan, target = _preview_inputs(plan=_edited_plan((GUIDE_CRITERION, criteria)))

    result = preview_linear_split(source, plan, target)

    assert (result.ok, result.coverage) == (True, CoverageReport())
    for child in result.proposal.children:
        assert child.claims == claims_from_child(child.part_id, child.body)
    guide = result.proposal.children[1]
    assert (guide.requirement_ids, guide.proofs) == (("guide",), ("docs",))
    assert f"- {criteria}\n" in guide.body


ANCESTRY_CYCLE = {
    "LIN-10": (LinearAncestryEdge("LIN-10", "LIN-1"),),
    "LIN-1": (LinearAncestryEdge("LIN-1", "LIN-10"),),
}


def _qa_surface(path, qa_path="lib/dashboard_static/**"):
    qa = QaConfig((), QaLane("qa", "claude"), "default", paths=(qa_path,))
    return {
        "source": {"description": E2E_SOURCE_BODY.replace("docs/export.md", path)},
        "plan": _edited_plan(("docs/export.md", path)),
        "target": {"factory": _policy_factory(qa=qa)},
    }


@pytest.mark.parametrize(
    "changed, codes, coverage",
    [
        ({"plan": _edited_plan(("Estimate: 500", "Estimate: 100"))}, ["not-oversized"], CoverageReport()),
        ({"plan": _edited_plan(("Estimate: 500", ""))}, ["missing-estimate"], CoverageReport()),
        ({"plan": {"plan_text": "Estimate: 500\n"}}, ["no-proposed-split"], None),
        ({"plan": _edited_plan(("Depends on: none", "Depends on: part 1"))}, ["dependency-cycle"], None),
        ({"target": {"ancestry": ANCESTRY_CYCLE}}, ["ancestry-cycle"], CoverageReport()),
        ({"target": {"factory": _policy_factory(split_max_depth=1)}}, ["split-depth-exceeded"], CoverageReport()),
        ({"target": {"factory": _policy_factory(split_max_depth=None)}}, ["split-depth-exceeded"], CoverageReport()),
        (
            {"target": {"factory": _policy_factory(split_max_depth=0), "ancestry": {}}},
            ["split-depth-exceeded"],
            CoverageReport(),
        ),
        (
            {"plan": _edited_plan(("Touches: docs/export.md", "Touches: docs/other.md"))},
            ["touches-outside-parent"],
            None,
        ),
        ({"source": {"blocked_by": ("#12",)}}, ["invalid-external-blocker"], None),
        ({"plan": _edited_plan((" (req: guide)", ""))}, ["coverage-gap"], CoverageReport(missing=("guide",))),
        (
            {"plan": _edited_plan((" proof: docs", ""))},
            ["coverage-gap"],
            CoverageReport(downgraded=(("guide", ("docs",)),)),
        ),
        (
            {
                "plan": _edited_plan(
                    (GUIDE_CRITERION, f"ac-1: Document the format (req: guide)\n{OPERATOR_STEP} (req: guide) proof: docs")
                )
            },
            ["coverage-gap"],
            CoverageReport(downgraded=(("guide", ("docs",)),)),
        ),
        (
            {
                "plan": _edited_plan(
                    (GUIDE_CRITERION, f"ac-1: Document the format\n{OPERATOR_STEP} (req: guide) proof: docs")
                )
            },
            ["coverage-gap"],
            CoverageReport(missing=("guide",)),
        ),
        (
            {"plan": _edited_plan(("req: guide", "req: guide, ghost"))},
            ["coverage-gap"],
            CoverageReport(unknown=("ghost",)),
        ),
        (
            {"target": {"deferrals": (Deferral("later", DECISION_URL, FOLLOW_UP),)}},
            ["coverage-gap"],
            CoverageReport(invalid_deferrals=("later",)),
        ),
        (
            {
                "plan": _edited_plan(("Estimate: 500", "Estimate: 100"), (" (req: guide)", "")),
                "target": {"factory": _policy_factory(split_max_depth=1)},
            },
            ["not-oversized", "split-depth-exceeded", "coverage-gap"],
            CoverageReport(missing=("guide",)),
        ),
        (
            {"source": {"description": E2E_SOURCE_BODY + "- ac-4: The export names its schema version\n"}},
            ["orphaned-criterion"],
            CoverageReport(),
        ),
        ({"source": {"description": "Type: nonsense\n" + E2E_SOURCE_BODY}}, ["parent-intake-defect"], CoverageReport()),
        (
            {"plan": _edited_plan(("tests/test_export.py", "tests/test_export.py, lib/other.py"))},
            ["touches-widened"],
            CoverageReport(),
        ),
        (
            {"plan": _edited_plan(("Touches: docs/export.md", "Touches: docs/export.md\nDesign ref: docs/design.md"))},
            ["unapproved-design-ref"],
            CoverageReport(),
        ),
        (
            {"plan": _edited_plan(("Touches: lib/export.py", "Risk: low\nTouches: lib/export.py"))},
            ["risk-downgrade"],
            CoverageReport(),
        ),
        (
            {
                "source": {"description": E2E_SOURCE_BODY.replace("docs/export.md", "docs/export.md, web/export.tsx")},
                "plan": _edited_plan(("docs/export.md", "docs/export.md, web/export.tsx")),
            },
            ["qa-paths-without-qa"],
            CoverageReport(),
        ),
        (
            {"plan": _edited_plan(("Touches: docs/export.md", "**Touches**: docs/export.md, lib/other.py"))},
            ["touches-widened"],
            CoverageReport(),
        ),
        (
            {
                "source": {"description": E2E_SOURCE_BODY.replace("docs/export.md", "docs/")},
                "plan": _edited_plan(("docs/export.md", "docs/export.md, docs/../lib/other.py")),
            },
            ["touches-widened"],
            CoverageReport(),
        ),
        (
            {"plan": _edited_plan(("Touches: lib/export.py", "**Risk**: low\nTouches: lib/export.py"))},
            ["risk-downgrade"],
            CoverageReport(),
        ),
        (
            {"plan": _edited_plan(("Touches: docs/export.md", "Touches: **docs/export.md,** lib/other.py"))},
            ["touches-widened"],
            CoverageReport(),
        ),
        (
            _qa_surface("**docs/export.md,** lib/dashboard*", "lib/dashboard*.py"),
            ["qa-paths-without-qa"],
            CoverageReport(),
        ),
        (
            {
                "source": {"description": re.sub("Touches: .*\n", "", E2E_SOURCE_BODY)},
                "plan": _edited_plan(("Touches: docs/export.md", "Touches: *")),
                "target": _qa_surface("x", "app*.tsx")["target"],
            },
            ["qa-paths-without-qa"],
            CoverageReport(),
        ),
        (_qa_surface("lib/dashboard_static/"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("lib/**"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("lib/*.py", "lib/dashboard*.py"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("lib/**/*.md"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("**/*.css"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("docs/../lib/dashboard_static/a.css"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("lib/dashboard*", "lib/dashboard*.py"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("`lib/dashboard*`", "lib/dashboard*.py"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("**lib/dashboard***", "lib/dashboard*.py"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("lib/dashboard.p?", "lib/dashboard*.py"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("*/index.css", "web/**"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("**/index.css"), ["qa-paths-without-qa"], CoverageReport()),
        (_qa_surface("*.tsx", "app*.tsx"), ["qa-paths-without-qa"], CoverageReport()),
        # The child's own `Touches:` says `lib/`, so it may write the whole directory.
        (_qa_surface("lib/*"), ["qa-paths-without-qa"], CoverageReport()),
        (
            {
                "source": _qa_surface("lib/dashboard*")["source"],
                "plan": _edited_plan(("Touches: docs/export.md\n", "")),
                "target": _qa_surface("lib/dashboard*", "lib/dashboard*.py")["target"],
            },
            ["qa-paths-without-qa"],
            CoverageReport(),
        ),
        (
            {
                "source": {"description": re.sub("Touches: .*\n", "", E2E_SOURCE_BODY)},
                "plan": _edited_plan(("Document the format", "Edit lib/dash*"), ("Touches: docs/export.md\n", "")),
                "target": _qa_surface("x", "lib/dashboard*.py")["target"],
            },
            ["qa-paths-without-qa"],
            CoverageReport(),
        ),
        (
            {
                "source": {"description": re.sub("Touches: .*\n", "", E2E_SOURCE_BODY)},
                "plan": _edited_plan(("Document the format", "Document w*/a.tsx"), ("Touches: docs/export.md\n", "")),
            },
            ["qa-paths-without-qa"],
            CoverageReport(),
        ),
        (
            {
                "source": {"description": re.sub("Touches: .*\n", "", E2E_SOURCE_BODY)},
                "plan": _edited_plan(("Document the format", "Document web/a.tsx"), ("Touches: docs/export.md\n", "")),
            },
            ["qa-paths-without-qa"],
            CoverageReport(),
        ),
        ({"target": {"factory": _policy_factory(tickets="github")}}, ["tickets-not-linear"], CoverageReport()),
        ({"source": {"repo": "maxharris1/other"}}, ["repo-mismatch"], CoverageReport()),
        ({"source": {"project_id": None}}, ["unconfigured-project", "assignee-not-taker"], CoverageReport()),
        ({"source": {"project_id": "proj-z"}}, ["unconfigured-project", "assignee-not-taker"], CoverageReport()),
        ({"source": {"assignee_id": "user-1"}}, ["assignee-not-taker"], CoverageReport()),
        ({"source": {"state_type": "completed"}}, ["source-closed"], CoverageReport()),
        ({"source": {"state_type": "canceled"}}, ["source-closed"], CoverageReport()),
        (
            {"source": {"identifier": "lin-10"}},
            ["invalid-source-key", *["child-body-invalid"] * 3],
            None,
        ),
        ({"plan": _edited_plan(("Depends on: none", "Depends on: #12"))}, ["github-blocker-ref"], None),
        (
            {"target": {"project": _project_with_intake(linear_state="todo")}},
            ["child-state-intake"],
            CoverageReport(),
        ),
        (
            {"target": {"project": _project_with_intake(natural_linear_state="Todo")}},
            ["child-state-intake"],
            CoverageReport(),
        ),
        ({"target": {"target_child_state_type": "completed"}}, ["child-state-closed"], CoverageReport()),
        (
            {"source": {"description": "Target branch: other\n" + E2E_SOURCE_BODY}},
            ["target-branch-mismatch"],
            CoverageReport(),
        ),
        ({"target": {"expected_source_updated_at": "2026-12-29T11:59:00Z"}}, ["stale-source"], CoverageReport()),
        ({"target": {"expected_source_revision": "old"}}, ["stale-source-revision"], CoverageReport()),
        (
            {"plan": {"source_updated_at": "2026-12-29T11:59:00Z"}},
            ["plan-captured-older-revision"],
            CoverageReport(),
        ),
        ({"plan": {"source_description_sha256": "0" * 64}}, ["plan-captured-older-revision"], CoverageReport()),
        ({"plan": {"source_intent_revision": "old"}}, ["plan-captured-older-revision"], CoverageReport()),
        ({"plan": {"created_at": "2026-12-29T12:59:00+01:00"}}, ["source-updated-after-plan"], CoverageReport()),
        ({"plan": {"edited_at": "2026-12-29T12:06:00Z"}}, ["plan-edited"], CoverageReport()),
        ({"source": {"updated_at": "bad"}}, ["invalid-timestamp"], CoverageReport()),
        ({"plan": {"created_at": "bad"}}, ["invalid-timestamp"], CoverageReport()),
        ({"plan": {"created_at": "2026-12-29T12:05:00"}}, ["invalid-timestamp"], CoverageReport()),
    ],
    ids=[
        "not-oversized",
        "missing-estimate",
        "no-proposed-split",
        "dependency-cycle",
        "ancestry-cycle",
        "at-depth-limit",
        "at-default-depth-limit",
        "splitting-off",
        "touches-outside-parent",
        "invalid-external-blocker",
        "missing-outcome",
        "downgraded-proof",
        "proof-only-on-operator-step",
        "outcome-only-on-operator-step",
        "unknown-outcome",
        "invalid-deferral",
        "every-stage",
        "orphaned-untagged-criterion",
        "parent-intake-defect",
        "touches-widened",
        "unapproved-design-ref",
        "risk-downgrade",
        "qa-paths-without-qa",
        "touches-widened-bold-label",
        "touches-widened-parent-segment",
        "risk-downgrade-bold-label",
        "touches-widened-bold-through-comma",
        "qa-trailing-star-after-bold-comma-without-qa",
        "qa-bare-star-without-qa",
        "qa-directory-without-qa",
        "qa-glob-without-qa",
        "qa-overlapping-globs-without-qa",
        "qa-suffix-glob-without-qa",
        "qa-leading-glob-without-qa",
        "qa-parent-segment-without-qa",
        "qa-trailing-star-without-qa",
        "qa-quoted-trailing-star-without-qa",
        "qa-bold-trailing-star-without-qa",
        "qa-trailing-question-mark-without-qa",
        "qa-leading-star-without-qa",
        "qa-leading-double-star-without-qa",
        "qa-root-star-without-qa",
        "qa-star-read-as-directory-without-qa",
        "qa-inherited-trailing-star-without-qa",
        "qa-prose-trailing-star-without-qa",
        "qa-prose-glob-without-qa",
        "qa-prose-path-without-qa",
        "tickets-not-linear",
        "repo-mismatch",
        "unconfigured-project-none",
        "unconfigured-project-unknown",
        "assignee-not-taker",
        "source-completed",
        "source-canceled",
        "invalid-source-key",
        "github-blocker-ref",
        "child-state-intake",
        "child-state-natural-intake",
        "child-state-closed",
        "target-branch-mismatch",
        "stale-source",
        "stale-source-revision",
        "plan-captured-updated-at",
        "plan-captured-description",
        "plan-captured-intent",
        "source-updated-after-plan",
        "plan-edited",
        "invalid-source-timestamp",
        "invalid-plan-timestamp",
        "naive-timestamp",
    ],
)
def test_preview_linear_split_fails_closed(changed, codes, coverage):
    source, plan, target = _preview_inputs(**changed)

    result = preview_linear_split(source, plan, target)

    assert (result.ok, result.proposal, result.decision_state) == (False, None, "waiting-max-size")
    assert [defect.code for defect in result.defects] == codes
    assert result.coverage == coverage
    assert result.binding == source_revision_binding(source, plan, exclusions=("New secrets",))
    assert preview_linear_split(source, plan, target) == result
    preview = render_private_preview(result)
    assert "## Rejected\n" in preview
    assert "`waiting-max-size`" in preview


def test_preview_linear_split_reports_each_stale_field():
    result = preview_linear_split(
        *_preview_inputs(
            source={"updated_at": "bad"},
            plan={
                "created_at": "2026-12-29",
                "edited_at": "",
                "source_updated_at": "",
                "source_description_sha256": "",
                "source_intent_revision": "",
            },
            target={"expected_source_updated_at": "", "expected_source_revision": ""},
        )
    )
    assert [(defect.code, defect.field) for defect in result.defects] == [
        ("stale-source", "updated_at"),
        ("stale-source-revision", "intent_revision"),
        ("plan-captured-older-revision", "source_updated_at"),
        ("plan-captured-older-revision", "source_description_sha256"),
        ("plan-captured-older-revision", "source_intent_revision"),
        ("invalid-timestamp", "updated_at"),
        ("invalid-timestamp", "created_at"),
        ("plan-edited", "edited_at"),
    ]


BOLD_CRITERIA = (
    "**ac-4:** Keep the original file.",
    "**ac-4**: Keep the original file.",
    "__ac-4:__ Keep the original file.",
    "`ac-4:` Keep the original file.",
    "**ac-4: Keep the original file.**",
    "**ac-4: Keep** the original file.",
)


@pytest.mark.parametrize(
    "changed",
    [
        {
            "source": {"description": E2E_SOURCE_BODY + "- ac-4: The export names its schema version\n"},
            "plan": _edited_plan(
                (GUIDE_CRITERION, f"{GUIDE_CRITERION}\n- ac-2: The export names its schema version")
            ),
        },
        *(
            {
                "source": {"description": f"{E2E_SOURCE_BODY}- {criterion}\n"},
                "plan": _edited_plan((GUIDE_CRITERION, f"{GUIDE_CRITERION}\n- ac-4: Keep the original file.")),
            }
            for criterion in BOLD_CRITERIA
        ),
        {"source": {"repo": "MaxHarris1/Factory"}},
        {"plan": _edited_plan(("Touches: docs/export.md", "Risk: low\nTouches: docs/export.md"))},
        {"plan": _edited_plan(("Touches: docs/export.md", "**Risk**: low\n**Touches**: docs/export.md"))},
        _qa_surface("lib/dashboard_api.py"),
        _qa_surface("lib/*.py"),
        _qa_surface("lib/**/*.md", "lib/dashboard*.py"),
        _qa_surface("lib/*/a.py", "lib/dashboard*.py"),
        _qa_surface("**/*.md", "lib/dashboard*.py"),
        _qa_surface("*/index.css"),
        _qa_surface("./*/index.css"),
        _qa_surface("*/index.css", "*.css"),
        _qa_surface("lib/export*", "lib/dashboard*.py"),
        _qa_surface("**docs/export.md**"),
        _qa_surface("**docs/export.md, docs/format.md**"),
        {"plan": _edited_plan(("Touches: docs/export.md", "Touches: **docs/export.md,** tests/test_export.py"))},
        _qa_surface("docs/export.md **, docs/format.md**"),
        {
            "source": _qa_surface("*/index.css")["source"],
            "plan": _edited_plan(("Touches: docs/export.md\n", "")),
            "target": _qa_surface("*/index.css")["target"],
        },
        {
            "source": {"description": re.sub("Touches: .*\n", "", E2E_SOURCE_BODY)},
            "plan": _edited_plan(
                ("Document the format", "Edit */index.css. **docs/export.md is updated**"),
                ("Touches: docs/export.md\n", ""),
            ),
            "target": _qa_surface("x")["target"],
        },
    ],
    ids=[
        "renumbered-untagged-criterion",
        *BOLD_CRITERIA,
        "repo-case",
        "low-risk-docs-part",
        "bold-labels-inside-the-parent",
        "file-beside-qa-paths",
        "glob-beside-qa-paths",
        "suffix-glob-beside-qa-glob",
        "nested-glob-beside-qa-glob",
        "leading-glob-beside-qa-glob",
        "leading-star-above-qa-directory",
        "dotted-leading-star-above-qa-directory",
        "leading-star-below-qa-root-glob",
        "trailing-star-beside-qa-glob",
        "bold-path-beside-qa-directory",
        "bold-list-beside-qa-directory",
        "bold-through-comma-inside-the-parent",
        "bold-from-comma-beside-qa-directory",
        "inherited-leading-star-above-qa-directory",
        "prose-leading-star-above-qa-directory",
    ],
)
def test_preview_linear_split_accepts_compatible_variants(changed):
    result = preview_linear_split(*_preview_inputs(**changed))

    assert (result.ok, result.defects) == (True, ())


def _sliced_initiative(slice_ids=("part-1", "part-2", "part-3"), *, guide_owner="part-2", guide_proofs=("docs",)):
    return Initiative(
        "init-1",
        2,
        tuple(Slice(slice_id, f"LIN-{number}") for number, slice_id in enumerate(slice_ids, 20)),
        (
            Outcome("export", "Export", ISSUE, slice_ids[0], ("unit",)),
            Outcome("guide", "Guide", ISSUE, guide_owner, guide_proofs),
            Outcome("upload", "Upload", ISSUE, slice_ids[2], ("journey",)),
        ),
        tuple(ProofMethod(proof_id, "test") for proof_id in ("unit", "docs", "journey", "review")),
        (Exclusion("ex-1", "New secrets", ISSUE),),
    )


@pytest.mark.parametrize(
    "initiative, plan, coverage, message",
    [
        (_sliced_initiative(), {}, CoverageReport(), None),
        (
            _sliced_initiative(guide_owner="part-1", guide_proofs=("docs", "review")),
            _edited_plan((" proof: docs", ""), (" (req: upload)", "")),
            CoverageReport(missing=("upload",), downgraded=(("guide", ("docs", "review")),), unassigned=("guide",)),
            "the split does not cover its requirements: missing upload; downgraded guide (dropped docs, review); "
            "unassigned guide",
        ),
        (_sliced_initiative(("a", "b", "c"), guide_owner="a", guide_proofs=("review",)), {}, CoverageReport(), None),
    ],
    ids=["covered", "gaps-merged", "other-slice-ids"],
)
def test_preview_linear_split_checks_initiative_coverage_when_slices_match(initiative, plan, coverage, message):
    result = preview_linear_split(*_preview_inputs(plan=plan, target={"initiative": initiative}))

    assert result.coverage == coverage
    assert [(defect.code, defect.message) for defect in result.defects] == (
        [] if message is None else [("coverage-gap", message)]
    )
    if result.ok:
        assert all(child.out_of_scope == ("Rollout", "New secrets") for child in result.proposal.children)


def test_preview_linear_split_rejects_a_deferral_the_initiative_does_not_know():
    initiative = _sliced_initiative()
    initiative = replace(initiative, outcomes=tuple(item for item in initiative.outcomes if item.id != "guide"))
    result = preview_linear_split(
        *_preview_inputs(
            plan=_edited_plan((" (req: guide) proof: docs", "")),
            target={"initiative": initiative, "deferrals": (Deferral("guide", DECISION_URL, FOLLOW_UP),)},
        )
    )
    assert (result.ok, result.coverage) == (False, CoverageReport(invalid_deferrals=("guide",)))


@pytest.mark.parametrize(
    "position, match",
    [
        (0, "source must be a LinearIssueSnapshot"),
        (1, "plan must be a LinearPlanSnapshot"),
        (2, "target must be a LinearSplitTarget"),
    ],
    ids=["source", "plan", "target"],
)
def test_preview_linear_split_rejects_invalid_input(position, match):
    inputs = list(_preview_inputs())
    inputs[position] = object()
    with pytest.raises(TypeError, match=match):
        preview_linear_split(*inputs)


STALE_PROPOSAL = ("stale-proposal",)


@pytest.mark.parametrize(
    "changed, codes",
    [
        ({"source": {"repo": "MaxHarris1/Factory"}}, STALE_PROPOSAL),
        ({"source": {"issue_id": "another-id"}}, STALE_PROPOSAL),
        ({"source": {"identifier": "LIN-11"}}, STALE_PROPOSAL),
        ({"source": {"description": E2E_SOURCE_BODY.replace("Export replays.", "Save replays.")}}, STALE_PROPOSAL),
        ({"source": {"description": E2E_SOURCE_BODY.replace("the format", "the file format")}}, STALE_PROPOSAL),
        ({"source": {"project_id": "proj-b"}}, ("assignee-not-taker",)),
        ({"source": {"team_id": "team-2"}}, STALE_PROPOSAL),
        ({"source": {"assignee_id": "u2"}}, ("assignee-not-taker",)),
        ({"source": {"labels": ("api",)}}, STALE_PROPOSAL),
        ({"source": {"target_branch": "dev"}}, STALE_PROPOSAL),
        ({"source": {"blocked_by": ("LIN-3",)}}, STALE_PROPOSAL),
        (
            {"source": {"updated_at": "2026-12-30T00:00:00Z"}, "plan": {"created_at": "2026-12-30T00:05:00Z"}},
            STALE_PROPOSAL,
        ),
        ({"plan": {"plan_text": E2E_PLAN + "\n"}}, STALE_PROPOSAL),
        ({"plan": {"comment_id": "comment-2"}}, STALE_PROPOSAL),
        ({"plan": {"plan_url": "https://linear.app/team/issue/LIN-10#comment-2"}}, STALE_PROPOSAL),
        ({"plan": {"edited_at": "2026-12-29T12:10:00Z"}}, ("plan-edited",)),
        ({"plan": {"created_at": "2026-12-29T11:59:59Z"}}, ("source-updated-after-plan",)),
        ({"target": {"factory": _policy_factory(tickets="github")}}, ("tickets-not-linear",)),
        ({"target": {"factory": _policy_factory(base_branch="other")}}, STALE_PROPOSAL),
        ({"target": {"factory": _policy_factory(project_base="other")}}, STALE_PROPOSAL),
        ({"target": {"factory": _policy_factory(plan_max_lines=301)}}, STALE_PROPOSAL),
        ({"target": {"factory": _policy_factory(plan_max_criteria=7)}}, STALE_PROPOSAL),
        ({"target": {"factory": _policy_factory(plan_padding_factor=1.7)}}, STALE_PROPOSAL),
        ({"target": {"factory": _policy_factory(split_max_depth=3)}}, STALE_PROPOSAL),
        ({"target": {"factory": _policy_factory(hold=HoldConfig(paths=("bin/",)))}}, STALE_PROPOSAL),
        ({"target": {"factory": _policy_factory(qa=None)}}, STALE_PROPOSAL),
        ({"target": {"project": _policy_project(repo="maxharris1/other")}}, ("repo-mismatch",)),
        ({"target": {"project": _policy_project(linear_project_ids=frozenset({"proj-a"}))}}, STALE_PROPOSAL),
        ({"target": {"project": _policy_project(shared_repo=False)}}, STALE_PROPOSAL),
        (
            {"target": {"project": _project_with_intake(linear_assignees={"proj-a": frozenset({"u3"})})}},
            STALE_PROPOSAL,
        ),
        ({"target": {"project": _project_with_intake(base_branches={"proj-a": "main"})}}, STALE_PROPOSAL),
        ({"target": {"project": _project_with_intake(linear_state="Ready")}}, STALE_PROPOSAL),
        ({"target": {"project": _project_with_intake(natural_linear_state="Natural")}}, STALE_PROPOSAL),
        ({"target": {"target_child_state": "Backlog"}}, STALE_PROPOSAL),
        ({"target": {"target_child_state_type": "unstarted"}}, STALE_PROPOSAL),
        ({"target": {"ancestry": {}}}, STALE_PROPOSAL),
        ({"target": {"initiative": replace(_e2e_inputs()[2].initiative, id="init-2")}}, STALE_PROPOSAL),
        ({"target": {"initiative": replace(_e2e_inputs()[2].initiative, version=3)}}, STALE_PROPOSAL),
        ({"target": {"deferrals": (Deferral("guide", DECISION_URL, FOLLOW_UP),)}}, STALE_PROPOSAL),
        ({"target": {"expected_source_updated_at": "2026-12-29T11:00:00Z"}}, ("stale-source",)),
        ({"target": {"expected_source_revision": "old"}}, ("stale-source-revision",)),
    ],
)
def test_verify_proposal_freshness_rejects_each_material_edit(changed, codes):
    proposal = preview_linear_split(*_preview_inputs()).proposal
    source, plan, target = _preview_inputs(**changed)
    rerun = preview_linear_split(source, plan, target)

    defects = verify_proposal_freshness(proposal, source=source, plan=plan, target=target)

    assert tuple(defect.code for defect in defects) == codes
    if codes == STALE_PROPOSAL:
        assert rerun.ok and rerun.proposal.fingerprint != proposal.fingerprint
    else:
        assert not rerun.ok and defects == rerun.defects


def test_verify_proposal_freshness_rejects_edited_child_with_original_fingerprint():
    source, plan, target = _preview_inputs()
    proposal = preview_linear_split(source, plan, target).proposal
    first, *others = proposal.children
    edited = replace(proposal, children=(replace(first, title="Different title"), *others))

    defects = verify_proposal_freshness(edited, source=source, plan=plan, target=target)
    assert tuple(defect.code for defect in defects) == STALE_PROPOSAL


def test_verify_proposal_freshness_accepts_unchanged_and_reordered_inputs():
    deferrals = tuple(Deferral(key, DECISION_URL, FOLLOW_UP) for key in ("export", "guide"))
    source, plan, target = _preview_inputs(target={"deferrals": deferrals})
    plan = replace(plan, created_at=source.updated_at)
    proposal = preview_linear_split(source, plan, target).proposal
    assert verify_proposal_freshness(proposal, source=source, plan=plan, target=target) == ()

    captured = replace(
        plan,
        created_at="2026-12-29T12:00:00+00:00",
        source_updated_at=source.updated_at,
        source_description_sha256=proposal.binding.description_sha256,
        source_intent_revision=proposal.binding.intent_revision,
    )
    reordered = replace(source, labels=source.labels[::-1])
    assert verify_proposal_freshness(proposal, source=reordered, plan=captured, target=_shuffled_target(target)) == ()
    with pytest.raises(TypeError, match="proposal"):
        verify_proposal_freshness(None, source=source, plan=plan, target=target)


class _Sandbox(NamedTuple):
    root: Path
    db: Path
    calls: list[str]

    def snapshot(self):
        with closing(sqlite3.connect(self.db)) as connection:
            rows = tuple(connection.iterdump())
        paths = {
            str(path.relative_to(self.root)): (
                path.stat().st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
            )
            for path in (self.root, *self.root.rglob("*"))
        }
        return rows, paths


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    db = tmp_path / "orch.db"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT)")
        connection.execute("INSERT INTO ticket_state VALUES ('maxharris1/factory', 'LIN-10', 'waiting-max')")
    calls = []

    def deny(name):
        def denied(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} is blocked")

        return denied

    for module, name in (
        (urllib.request, "urlopen"),
        (socket, "create_connection"),
        (subprocess, "run"),
        (subprocess, "Popen"),
    ):
        monkeypatch.setattr(module, name, deny(name))
    monkeypatch.setenv("ORCH_DB", str(db))
    monkeypatch.chdir(tmp_path)
    return _Sandbox(tmp_path, db, calls)


@pytest.mark.parametrize(
    "changed, ok",
    [({}, True), ({"target": {"expected_source_revision": "old"}}, False)],
    ids=["accepted", "rejected"],
)
def test_preview_linear_split_and_render_make_no_network_subprocess_or_state_writes(sandbox, changed, ok):
    source, plan, target = inputs = _preview_inputs(**changed)
    before = sandbox.snapshot(), repr(inputs)

    result = preview_linear_split(source, plan, target)
    preview = render_private_preview(result)
    if ok:
        assert verify_proposal_freshness(result.proposal, source=source, plan=plan, target=target) == ()
        assert result.proposal.auto_create is False

    assert (sandbox.snapshot(), repr(inputs)) == before
    assert sandbox.calls == []
    assert (result.ok, result.decision_state) == (ok, "waiting-max-size")
    assert "`waiting-max-size`" in preview


def test_isolation_guards_catch_network_subprocess_and_writes(sandbox):
    for call in (
        lambda: urllib.request.urlopen("https://api.linear.app/graphql"),
        lambda: socket.create_connection(("api.linear.app", 443)),
        lambda: subprocess.run(["git", "status"]),
        lambda: subprocess.Popen(["gh", "issue", "create"]),
    ):
        with pytest.raises(AssertionError, match="is blocked"):
            call()
    assert sandbox.calls == ["urlopen", "create_connection", "run", "Popen"]

    clean = sandbox.snapshot()
    assert sandbox.snapshot() == clean
    Path("proposal.md").write_text("proposal", encoding="utf-8")
    with_file = sandbox.snapshot()
    assert with_file[0] == clean[0] and with_file[1] != clean[1]
    with closing(sqlite3.connect(sandbox.db)) as connection, connection:
        connection.execute("UPDATE ticket_state SET workflow_state = 'planning'")
    assert sandbox.snapshot()[0] != clean[0]


def _plan_outcomes(flow):
    with flow.queue.connect() as connection:
        events = [row["outcome"] for row in connection.execute("SELECT outcome FROM plan_events")]
        return events, pending_split_plans(connection, flow.snapshot().repo)


def test_plan_coordinator_still_auto_splits_an_oversized_github_plan(tmp_path):
    flow = SplitFlow(tmp_path, tickets="github", intake_label="factory:ready")

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert {number: labels for number, (_, _, labels) in flow.actions.issues.items()} == {
        300: ("factory:ready",),
        301: ("factory:ready",),
    }
    assert flow.state()["workflow_state"] == "abandoned"
    assert "auto-split" in _plan_outcomes(flow)[0]
    assert size_wakes(flow) == []
    assert job_count(flow.queue, "build") == 0


@pytest.mark.parametrize(
    "plan_text", [estimated(300, SPLIT_BODY), E2E_PLAN], ids=["github-splittable", "preview-valid"]
)
def test_plan_coordinator_parks_an_oversized_linear_plan_without_children(tmp_path, plan_text):
    flow = SplitFlow(tmp_path, tickets="linear", intake_label="factory:ready")

    assert flow.plan("500", "ac=met", plan_text) == "waiting-max-size"
    flow.poll()

    assert flow.state()["workflow_state"] == "waiting-max"
    assert (flow.actions.creates, flow.actions.issues) == (0, {})
    events, pending = _plan_outcomes(flow)
    assert "auto-split" not in events and pending == frozenset()
    assert len(size_wakes(flow)) == 1
    assert job_count(flow.queue, "build") == 0


def test_module_is_pure():
    source = (Path(__file__).resolve().parents[1] / "lib" / "linear_split.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_runtime = {
        "__future__",
        "collections.abc",
        "dataclasses",
        "datetime",
        "fcntl",
        "graphlib",
        "hashlib",
        "json",
        "os",
        "pathlib",
        "posixpath",
        "re",
        "stat",
        "tempfile",
        "types",
        "typing",
        "lib.evidence.criteria",
        "lib.factory_md",
        "lib.feeder.runner",
        "lib.feeder.template",
        "lib.feeder_gates",
        "lib.followups",
        "lib.handoff",
        "lib.intent_snapshot",
        "lib.journeys",
        "lib.orch_yml",
        "lib.split_coverage",
    }
    allowed_symbols = {
        "dataclasses": {"asdict", "dataclass", "field", "replace"},
        "datetime": {"datetime"},
        "graphlib": {"CycleError", "TopologicalSorter"},
        "lib.evidence.criteria": {"CriteriaEvidence", "Criterion", "criteria_evidence"},
        "lib.factory_md": {"RECOMMENDED_MAX_DEPTH", "effective_estimate", "padded_estimate", "padding_text"},
        "lib.feeder.runner": {"validate_linear_branch"},
        "lib.feeder.template": {"BODY_LIMIT", "parse_intake"},
        "lib.feeder_gates": {
            "GateLines",
            "github_refs",
            "matches_at_or_under",
            "parse_gate_lines",
            "path_matches",
            "touches_globs",
            "unfenced_lines",
        },
        "lib.followups": {
            "HEADING",
            "SplitPart",
            "approved_design_refs",
            "split_bounds",
            "split_criteria",
            "split_design_ref_field",
            "split_goal",
            "split_scope",
            "split_write_paths",
        },
        "lib.handoff": {"plan_deletions", "plan_estimate"},
        "lib.intent_snapshot": {"freeze"},
        "lib.journeys": {"qa_tag"},
        "lib.orch_yml": {"Approvals", "Project"},
        "lib.split_coverage": {
            "Claim",
            "CoverageReport",
            "Deferral",
            "check_coverage",
            "check_split_claims",
            "claims_from_child",
            "claims_from_criteria",
        },
        "pathlib": {"Path"},
        "types": {"MappingProxyType"},
    }
    allowed_type_checking = {
        "lib.factory_md",
        "lib.initiative_requirements",
        "lib.journeys",
    }

    runtime_imports: list[tuple[str, set[str]]] = []
    type_checking_imports: set[str] = set()

    def walk(node: ast.AST, in_type_checking: bool = False) -> None:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            for child in node.body:
                walk(child, in_type_checking=True)
            for child in node.orelse:
                walk(child, in_type_checking=in_type_checking)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                if in_type_checking:
                    type_checking_imports.add(alias.name)
                else:
                    runtime_imports.append((alias.name, set()))
            return
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = {alias.name for alias in node.names}
            if in_type_checking:
                type_checking_imports.add(module)
            else:
                runtime_imports.append((module, names))
            return
        for child in ast.iter_child_nodes(node):
            walk(child, in_type_checking=in_type_checking)

    walk(tree)

    for module, names in runtime_imports:
        assert module in allowed_runtime, f"disallowed runtime import: {module}"
        if module in allowed_symbols:
            assert names <= allowed_symbols[module], f"disallowed symbols from {module}: {names}"
    assert type_checking_imports <= allowed_type_checking

