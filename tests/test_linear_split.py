import ast
from dataclasses import FrozenInstanceError, replace
from itertools import permutations
from pathlib import Path
from types import MappingProxyType

import pytest

from lib.followups import SplitPart, split_issue
from lib.linear_split import (
    DECISION_STATE,
    SCHEMA_VERSION,
    LinearAncestryEdge,
    LinearIssueSnapshot,
    LinearPlanSnapshot,
    LinearSplitTarget,
    NativeBlockerEdge,
    _nonempty,
    _require_int,
    _require_nonempty,
)
from lib.split_coverage import (
    Claim,
    CoverageReport,
    Deferral,
    check_split_claims,
    claims_from_child,
    claims_from_criteria,
)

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
    for bad_type in (True, False, 1.5, "1", None):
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
    ],
    ids=[
        "LinearAncestryEdge",
        "LinearIssueSnapshot",
        "LinearPlanSnapshot",
        "LinearSplitTarget",
        "NativeBlockerEdge",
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


def test_module_is_pure():
    source = (Path(__file__).resolve().parents[1] / "lib" / "linear_split.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_runtime = {
        "__future__",
        "collections.abc",
        "dataclasses",
        "types",
        "typing",
        "lib.load",
        "lib.split_coverage",
    }
    allowed_symbols = {
        "lib.load": {"is_strict_int"},
        "lib.split_coverage": {"Deferral"},
        "types": {"MappingProxyType"},
    }
    allowed_type_checking = {"lib.factory_md", "lib.orch_yml", "lib.initiative_requirements"}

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

