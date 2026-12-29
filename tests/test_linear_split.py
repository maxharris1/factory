from itertools import permutations

import pytest

from lib.followups import SplitPart, split_issue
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
