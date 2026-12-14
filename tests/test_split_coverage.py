from dataclasses import FrozenInstanceError, replace

import pytest

from lib.feeder.template import parse_intake
from lib.followups import SplitPart, split_issue
from lib.initiative_requirements import (
    DesignAsset,
    Exclusion,
    Initiative,
    Outcome,
    ProofMethod,
    Slice,
)
from lib.split_coverage import Claim, CoverageReport, Deferral, check_coverage, claims_from_child

ISSUE = "https://github.com/maxharris1/factory/issues/4454"
BOARD_VERSION = "b806c13d6c3bf484a7ea19a506c86bf4e004bee1"
DECISION_URL = "https://github.com/maxharris1/factory/issues/4454#issuecomment-1001"


@pytest.fixture
def replay():
    return Initiative(
        id="live-qa",
        version=1,
        slices=(Slice("replay", ISSUE),),
        outcomes=(
            Outcome(
                id="seek",
                text="Selecting a scenario moves the scrubber to its start.",
                source=f"{ISSUE} / Acceptance criteria",
                owner_id="replay",
                proof_ids=("scrub",),
            ),
            Outcome(
                id="progress",
                text="Show elapsed time, the budget and a progress bar with one segment per scenario.",
                source=f"{ISSUE} / Design & UX Specification / Header",
                owner_id="replay",
                proof_ids=("header",),
                asset_ids=("lane-board",),
            ),
        ),
        exclusions=(Exclusion("phone", "The phone layout.", f"{ISSUE} / Out of scope"),),
        design_assets=(
            DesignAsset("lane-board", "docs/design/mission-control/live-qa/artboards/QaLane.dc.html", BOARD_VERSION),
        ),
        proof_methods=(
            ProofMethod("scrub", "Select qa-2 and check the scrubber position."),
            ProofMethod("header", "Compare the header to QaLane and count four segments for qa-1 to qa-4."),
        ),
        suggestions=("Render the segments with CSS grid.",),
    )


@pytest.fixture
def split_replay(replay):
    seek, progress = replay.outcomes
    return replace(
        replay,
        version=2,
        slices=(*replay.slices, Slice("lane-header", "https://github.com/maxharris1/factory/issues/4455")),
        outcomes=(seek, replace(progress, owner_id="lane-header")),
    )


def test_missing_progress_reported_by_id(replay):
    claims = (Claim("replay", "seek", ("scrub",), label="ac-1"),)
    report = check_coverage(replay, claims)
    assert not report.ok
    assert report.missing == ("progress",)
    assert report.downgraded == ()
    assert report.unassigned == ()
    assert report.unknown == ()


@pytest.mark.parametrize("proof_ids", [(), ("scrub",)])
def test_downgraded_progress_names_dropped_proof(replay, proof_ids):
    claims = (
        Claim("replay", "seek", ("scrub",), label="ac-1"),
        Claim("replay", "progress", proof_ids, label="ac-2"),
    )
    report = check_coverage(replay, claims)
    assert not report.ok
    assert report.missing == ()
    assert report.unassigned == ()
    assert report.downgraded == (("progress", ("header",)),)


def test_unassigned_progress_when_owner_slice_absent(split_replay):
    claims = (
        Claim("replay", "seek", ("scrub",), label="ac-1"),
        Claim("replay", "progress", ("header",), label="ac-2"),
    )
    report = check_coverage(split_replay, claims)
    assert not report.ok
    assert report.missing == ()
    assert report.downgraded == ()
    assert report.unassigned == ("progress",)


def test_local_ac_numbers_do_not_change_verdict(replay):
    first = (
        Claim("replay", "seek", ("scrub",), label="ac-1"),
        Claim("replay", "progress", ("header",), label="ac-2"),
    )
    renumbered = (
        Claim("replay", "seek", ("scrub",), label="ac-7"),
        Claim("replay", "progress", ("header",), label="ac-3"),
    )
    report = check_coverage(replay, first)
    assert report.ok
    assert report == check_coverage(replay, renumbered)

    downgraded_a = (
        Claim("replay", "seek", ("scrub",), label="ac-1"),
        Claim("replay", "progress", (), label="ac-2"),
    )
    downgraded_b = (
        Claim("replay", "seek", ("scrub",), label="ac-9"),
        Claim("replay", "progress", (), label="ac-4"),
    )
    assert check_coverage(replay, downgraded_a) == check_coverage(replay, downgraded_b)


def test_reordering_does_not_change_verdict(split_replay):
    claims = (
        Claim("replay", "seek", ("scrub",), label="ac-1"),
        Claim("replay", "progress", (), label="ac-2"),
        Claim("replay", "extra-outcome", ("scrub",), label="ac-3"),
        Claim("ghost-slice", "seek", ("scrub",), label="ac-4"),
    )
    deferrals = (
        Deferral("progress", "", "#4500"),
        Deferral("unknown-deferred", DECISION_URL, "#4501"),
    )
    baseline = check_coverage(split_replay, claims, deferrals)
    assert not baseline.ok
    assert baseline.missing == ()
    assert baseline.unassigned == ("progress",)
    assert baseline.downgraded == (("progress", ("header",)),)
    assert baseline.unknown == ("extra-outcome", "ghost-slice")
    assert baseline.invalid_deferrals == ("progress", "unknown-deferred")
    assert baseline.deferred == ()
    permuted_initiative = replace(
        split_replay,
        slices=split_replay.slices[::-1],
        outcomes=split_replay.outcomes[::-1],
    )
    permuted = check_coverage(permuted_initiative, claims[::-1], deferrals[::-1])
    assert permuted == baseline


def test_claims_from_split_child_body(split_replay):
    replay_part = SplitPart(
        title="Replay scrubber slice",
        criteria=(
            "ac-7: Selecting a scenario moves the scrubber to its start (req: seek) proof: scrub",
            "ac-8: Show elapsed time, the budget and a progress bar with one segment per scenario.",
        ),
        estimate=120,
        depends=(),
    )
    header_part = SplitPart(
        title="Header progress slice",
        criteria=(
            "ac-3: Show elapsed time and segmented progress bar (req: progress) proof: header",
        ),
        estimate=120,
        depends=(1,),
    )
    _, replay_body = split_issue("4454", f"{ISSUE}#issuecomment-1", "1", 1, replay_part, "low", ())
    _, header_body = split_issue("4454", f"{ISSUE}#issuecomment-1", "1", 2, header_part, "low", (1,))

    assert parse_intake(replay_body, ()).defects == ()
    assert parse_intake(header_body, ()).defects == ()

    replay_claims = claims_from_child("replay", replay_body)
    header_claims = claims_from_child("lane-header", header_body)

    assert replay_claims == (Claim("replay", "seek", ("scrub",), label="ac-7"),)
    assert header_claims == (Claim("lane-header", "progress", ("header",), label="ac-3"),)
    assert check_coverage(split_replay, replay_claims).missing == ("progress",)

    combined = check_coverage(split_replay, (*replay_claims, *header_claims))
    assert combined.ok
    assert combined == check_coverage(split_replay, (*header_claims, *replay_claims))


def test_claims_from_child_supports_multiple_reqs_and_proof_forms():
    part = SplitPart(
        title="Combined slice",
        criteria=(
            "ac-1: Cover two outcomes (req: seek, progress) proof: scrub, header.",
            "Show fallback label without ac prefix (req: progress; proof: header)",
            "ac-4: Separate proof tags (req: progress) proof: header proof: segments waterproof: yes",
            "Untagged legacy criterion with proof: header only",
        ),
        estimate=60,
        depends=(),
    )
    _, body = split_issue("4454", f"{ISSUE}#issuecomment-1", "1", 1, part, "low", ())
    claims = claims_from_child("replay", body)
    assert claims == (
        Claim("replay", "seek", ("header", "scrub"), label="ac-1"),
        Claim("replay", "progress", ("header", "scrub"), label="ac-1"),
        Claim("replay", "progress", ("header",), label="ac-2"),
        Claim("replay", "progress", ("header", "segments"), label="ac-4"),
    )


def test_shared_invariant_proved_by_several_slices(split_replay):
    seek, progress = split_replay.outcomes
    shared_progress = replace(progress, proof_ids=("header", "segments"))
    initiative = replace(
        split_replay,
        outcomes=(seek, shared_progress),
        proof_methods=(
            *split_replay.proof_methods,
            ProofMethod("segments", "Count one segment per scenario in the live DOM."),
        ),
    )
    claims = (
        Claim("replay", "seek", ("scrub",), label="ac-1"),
        Claim("lane-header", "progress", ("header",), label="ac-1"),
        Claim("replay", "progress", ("segments",), label="ac-2"),
    )
    report = check_coverage(initiative, claims)
    assert report.ok
    assert report == CoverageReport()


def test_deferral_with_decision_and_destination_is_accepted(split_replay):
    claims = (Claim("replay", "seek", ("scrub",), label="ac-1"),)
    deferral = Deferral(
        outcome_id="progress",
        decision=DECISION_URL,
        destination="https://github.com/maxharris1/factory/issues/4500",
    )
    report = check_coverage(split_replay, claims, deferrals=(deferral,))
    assert report.ok
    assert report.deferred == ("progress",)
    assert report.missing == ()
    assert report.unassigned == ()
    assert report.downgraded == ()
    assert report.invalid_deferrals == ()

    partial_claims = (*claims, Claim("replay", "progress", (), label="ac-2"))
    assert check_coverage(split_replay, partial_claims, deferrals=(deferral,)) == report


@pytest.mark.parametrize(
    "deferral, expected_invalid, expected_missing",
    [
        (Deferral("progress", "", "#4500"), ("progress",), ("progress",)),
        (Deferral("progress", "   ", "#4500"), ("progress",), ("progress",)),
        (Deferral("progress", DECISION_URL, ""), ("progress",), ("progress",)),
        (Deferral("progress", DECISION_URL, "  \t "), ("progress",), ("progress",)),
        (Deferral("nonexistent", DECISION_URL, "#4500"), ("nonexistent",), ("progress",)),
    ],
)
def test_deferral_without_decision_or_destination_is_rejected(
    replay, deferral, expected_invalid, expected_missing
):
    claims = (Claim("replay", "seek", ("scrub",), label="ac-1"),)
    report = check_coverage(replay, claims, deferrals=(deferral,))
    assert not report.ok
    assert report.invalid_deferrals == expected_invalid
    assert report.deferred == ()
    assert report.missing == expected_missing


def test_unknown_outcome_and_unknown_slice_claims_are_reported(replay):
    claims = (
        Claim("replay", "seek", ("scrub",), label="ac-1"),
        Claim("ghost-slice", "progress", ("header",), label="ac-2"),
        Claim("replay", "unknown-outcome", ("header",), label="ac-3"),
    )
    report = check_coverage(replay, claims)
    assert not report.ok
    assert report.unknown == ("ghost-slice", "unknown-outcome")
    assert report.missing == ("progress",)


def test_records_are_frozen_and_normalize_proof_ids():
    proof_ids = ["scrub", "header", "scrub"]
    claim = Claim("replay", "progress", proof_ids, label="ac-1")
    proof_ids.clear()
    assert claim.proof_ids == ("header", "scrub")
    with pytest.raises(FrozenInstanceError):
        claim.outcome_id = "other"
    with pytest.raises(FrozenInstanceError):
        Deferral("progress", DECISION_URL, "#4500").destination = "#4501"
    with pytest.raises(FrozenInstanceError):
        CoverageReport().missing = ("progress",)


def _child_body(*criteria: str) -> str:
    part = SplitPart("Replay", criteria, 60, ())
    _, body = split_issue("4454", f"{ISSUE}#issuecomment-1", "1", 1, part, "low", ())
    assert parse_intake(body, ()).defects == ()
    return body


def test_requirement_tag_proofs_stay_scoped_to_outcomes_in_that_tag(replay):
    swapped_body = _child_body(
        "Show bar (req: progress; proof: scrub) and seek (req: seek; proof: header)"
    )
    swapped_claims = claims_from_child("replay", swapped_body)
    assert swapped_claims == (
        Claim("replay", "progress", ("scrub",), label="ac-1"),
        Claim("replay", "seek", ("header",), label="ac-1"),
    )
    swapped_report = check_coverage(replay, swapped_claims)
    assert not swapped_report.ok
    assert swapped_report.downgraded == (("progress", ("header",)), ("seek", ("scrub",)))

    reordered_body = _child_body(
        "Seek (proof: header; req: seek) and show bar (proof: scrub; req: progress)"
    )
    assert check_coverage(replay, claims_from_child("replay", reordered_body)) == swapped_report

    partial_body = _child_body("Show bar (req: progress; proof: header) and seek (req: seek)")
    partial_claims = claims_from_child("replay", partial_body)
    assert partial_claims == (
        Claim("replay", "progress", ("header",), label="ac-1"),
        Claim("replay", "seek", (), label="ac-1"),
    )
    assert check_coverage(replay, partial_claims).downgraded == (("seek", ("scrub",)),)

    shared_body = _child_body(
        "Show bar (req: progress; proof: header) and seek (req: seek; proof: scrub) proof: shared",
        "Merge same outcome (req: progress; proof: header) and (req: progress; proof: segments) and (req: seek)",
    )
    assert claims_from_child("replay", shared_body) == (
        Claim("replay", "progress", ("header", "shared"), label="ac-1"),
        Claim("replay", "seek", ("scrub", "shared"), label="ac-1"),
        Claim("replay", "progress", ("header", "segments"), label="ac-2"),
        Claim("replay", "seek", (), label="ac-2"),
    )


def test_parser_preserves_exact_stable_ids_without_crediting_prefixes(replay):
    initiative = replace(
        replay,
        proof_methods=(
            *replay.proof_methods,
            ProofMethod("header/mobile", "Check mobile header layout."),
            ProofMethod("header:mobile", "Check namespaced header layout."),
            ProofMethod("header+mobile", "Check combined header layout."),
            ProofMethod("header(mobile)", "Check parenthesized header layout."),
        ),
    )
    seek = "Move scrubber (req: seek) proof: scrub"

    for token in ("header/mobile", "header:mobile", "header+mobile", "header(mobile)"):
        body = _child_body(f"Show bar (req: progress) proof: {token}", seek)
        claims = claims_from_child("replay", body)
        assert claims[0] == Claim("replay", "progress", (token,), label="ac-1")
        report = check_coverage(initiative, claims)
        assert not report.ok
        assert report.downgraded == (("progress", ("header",)),)

    for malformed in ("`header`/mobile", "header:"):
        body = _child_body(f"Show bar (req: progress) proof: {malformed}", seek)
        claims = claims_from_child("replay", body)
        assert claims[0] == Claim("replay", "progress", (), label="ac-1")
        assert check_coverage(initiative, claims).downgraded == (("progress", ("header",)),)

    slash_req_body = _child_body("Show bar (req: progress/mobile) proof: header", seek)
    slash_req_claims = claims_from_child("replay", slash_req_body)
    assert slash_req_claims[0] == Claim("replay", "progress/mobile", ("header",), label="ac-1")
    slash_report = check_coverage(initiative, slash_req_claims)
    assert not slash_report.ok
    assert slash_report.missing == ("progress",)
    assert slash_report.unknown == ("progress/mobile",)

    exact_slash = replace(
        initiative,
        outcomes=(
            initiative.outcomes[0],
            replace(initiative.outcomes[1], id="progress/mobile", proof_ids=("header/mobile",)),
        ),
    )
    exact_body = _child_body("Show bar (req: progress/mobile) proof: header/mobile", seek)
    assert check_coverage(exact_slash, claims_from_child("replay", exact_body)).ok


def test_comma_separated_tags_stop_before_next_tag_and_are_order_independent(replay):
    seek = "Move scrubber (req: seek) proof: scrub"
    first_body = _child_body("Show bar (req: progress) proof: scrub, proof: header", seek)
    second_body = _child_body("Show bar (req: progress) proof: header, proof: scrub", seek)

    first_claims = claims_from_child("replay", first_body)
    second_claims = claims_from_child("replay", second_body)
    assert first_claims == second_claims
    assert first_claims[0] == Claim("replay", "progress", ("header", "scrub"), label="ac-1")

    first_report = check_coverage(replay, first_claims)
    assert first_report.ok
    assert check_coverage(replay, second_claims) == first_report

    variants = _child_body(
        "ac-1: Compact comma before tag (req: progress) proof: scrub,proof: header",
        "ac-2: Spaced colon (req: progress) proof: scrub, proof : header",
        "ac-3: Scoped comma proofs (req: progress; proof: scrub, proof: header)",
        "ac-4: Scoped comma proofs reversed (req: progress; proof: header, proof: scrub)",
        "ac-5: Comma req and proof (req: progress, proof: header)",
        "ac-6: Comma proof and req (proof: header, req: progress)",
        "ac-7: Multiple req tags (req: seek, req: progress) proof: scrub, header",
        "ac-8: Non-tag keys ignored (req: progress) proof: header, waterproof: yes non-proof: scrub",
        "ac-9: Parenthesized proof after comma (req: progress) proof: scrub, (proof: header)",
        "ac-10: Parenthesized proof after comma reversed (req: progress) proof: header, (proof: scrub)",
    )
    assert claims_from_child("replay", variants) == (
        Claim("replay", "progress", ("header", "scrub"), label="ac-1"),
        Claim("replay", "progress", ("header", "scrub"), label="ac-2"),
        Claim("replay", "progress", ("header", "scrub"), label="ac-3"),
        Claim("replay", "progress", ("header", "scrub"), label="ac-4"),
        Claim("replay", "progress", ("header",), label="ac-5"),
        Claim("replay", "progress", ("header",), label="ac-6"),
        Claim("replay", "seek", ("header", "scrub"), label="ac-7"),
        Claim("replay", "progress", ("header", "scrub"), label="ac-7"),
        Claim("replay", "progress", ("header",), label="ac-8"),
        Claim("replay", "progress", ("header", "scrub"), label="ac-9"),
        Claim("replay", "progress", ("header", "scrub"), label="ac-10"),
    )


def test_quoted_and_nested_tags_keep_proofs_scoped_and_ignore_code_spans(replay):
    seek = "Move scrubber (req: seek) proof: scrub"
    for criterion in (
        "Show bar (req: progress; proof: scrub) and seek `(req: seek; proof: header)`",
        "Show bar (req: progress; proof: scrub) and seek ``(req: seek; proof: header)``",
        "Show bar (req: progress; proof: scrub) and mention `proof: header`",
        "Show bar (req: progress; proof: scrub) and mention ``proof: header``",
        "Seek `(req: seek; proof: header)` and show bar (req: progress; proof: scrub)",
        "Show bar (req: progress; proof: scrub) (`proof: header`)",
        "Show bar (req: progress; proof: scrub) and (req: seek; proof: header",
    ):
        body = _child_body(criterion, seek)
        claims = claims_from_child("replay", body)
        assert claims[0] == Claim("replay", "progress", ("scrub",), label="ac-1")
        report = check_coverage(replay, claims)
        assert not report.ok
        assert report.downgraded == (("progress", ("header",)),)

    quoted_only = _child_body("Show bar `(req: progress; proof: header)`", seek)
    assert check_coverage(replay, claims_from_child("replay", quoted_only)).missing == ("progress",)

    quoted_inner_proof = _child_body("Show bar (req: progress; `proof: header`)", seek)
    assert claims_from_child("replay", quoted_inner_proof)[0] == Claim("replay", "progress", (), label="ac-1")
    assert check_coverage(replay, claims_from_child("replay", quoted_inner_proof)).downgraded == (
        ("progress", ("header",)),
    )

    quoted_value = _child_body("Show bar (req: progress) proof: `header`", seek)
    assert check_coverage(replay, claims_from_child("replay", quoted_value)).ok

    nested_body = _child_body(
        "Show bar (req: progress; proof: scrub) and ((req: seek); proof: header)"
    )
    nested_claims = claims_from_child("replay", nested_body)
    assert nested_claims == (
        Claim("replay", "progress", ("scrub",), label="ac-1"),
        Claim("replay", "seek", ("header",), label="ac-1"),
    )
    assert check_coverage(replay, nested_claims).downgraded == (
        ("progress", ("header",)),
        ("seek", ("scrub",)),
    )


def test_namespaced_ids_starting_with_tag_keywords_are_preserved(replay):
    initiative = replace(
        replay,
        proof_methods=(
            *replay.proof_methods,
            ProofMethod("proof:header", "Check mobile."),
            ProofMethod("req:header", "Check req-prefixed proof."),
            ProofMethod("proof: header", "Check spaced proof-prefixed ID."),
        ),
    )
    seek = "Move scrubber (req: seek) proof: scrub"

    for token in ("proof:header", "req:header"):
        body = _child_body(f"Show bar (req: progress) proof: {token}", seek)
        claims = claims_from_child("replay", body)
        assert claims[0] == Claim("replay", "progress", (token,), label="ac-1")
        report = check_coverage(initiative, claims)
        assert not report.ok
        assert report.downgraded == (("progress", ("header",)),)

    for criterion in (
        "Show bar (req: progress) proof: proof:header, scrub",
        "Show bar (req: progress) proof: scrub, proof:header",
        "Show bar (req: progress) proof: scrub,proof:header",
        "Show bar (req: progress) proof: scrub, proof: proof:header",
        "Show bar (req: progress) proof: proof:header, proof: scrub",
    ):
        body = _child_body(criterion, seek)
        claims = claims_from_child("replay", body)
        assert claims[0] == Claim("replay", "progress", ("proof:header", "scrub"), label="ac-1")
        assert check_coverage(initiative, claims).downgraded == (("progress", ("header",)),)

    spaced_quoted = _child_body("Show bar (req: progress) proof: `proof: header`", seek)
    assert claims_from_child("replay", spaced_quoted)[0] == Claim(
        "replay", "progress", ("proof: header",), label="ac-1"
    )
    assert check_coverage(initiative, claims_from_child("replay", spaced_quoted)).downgraded == (
        ("progress", ("header",)),
    )

    prose_mention = _child_body("Show bar (req: progress) mentions proof:header", seek)
    assert claims_from_child("replay", prose_mention)[0] == Claim("replay", "progress", (), label="ac-1")
    assert check_coverage(initiative, claims_from_child("replay", prose_mention)).downgraded == (
        ("progress", ("header",)),
    )

    for req_id in ("req:progress", "proof:progress"):
        body = _child_body(f"Show bar (req: {req_id}) proof: header", seek)
        claims = claims_from_child("replay", body)
        assert claims[0] == Claim("replay", req_id, ("header",), label="ac-1")
        report = check_coverage(initiative, claims)
        assert report.missing == ("progress",)
        assert report.unknown == (req_id,)

    exact_namespaced = replace(
        initiative,
        outcomes=(
            initiative.outcomes[0],
            replace(initiative.outcomes[1], id="req:progress", proof_ids=("proof:header",)),
        ),
    )
    exact_body = _child_body("Show bar (req: req:progress) proof: proof:header", seek)
    assert check_coverage(exact_namespaced, claims_from_child("replay", exact_body)).ok


def test_non_req_and_compact_parenthesized_groups_do_not_leak_proofs(replay):
    seek = "Move scrubber (req: seek) proof: scrub"
    for criterion in (
        "Show bar (req: progress) and seek (req:seek; proof: header)",
        "Seek (req:seek; proof: header) and show bar (req: progress)",
        "Show bar (req: progress) and seek (proof: header; req:seek)",
        "Show bar (req: progress) and seek (req:seek, proof: header)",
        "Show bar (req: progress) and seek (proof: header, req:seek)",
        "Show bar (req: progress) and seek (proof: header, (req:seek))",
        "Show bar (req: progress) and seek (req:seek proof: header)",
        "Show bar (req: progress) and seek (req:`seek`; proof: header)",
        "Show bar (req: progress) and seek (REQ:seek; proof: header)",
        "Show bar (req: progress) and seek (`req: seek`; proof: header)",
        "Show bar (req: progress) and seek (**req: seek**; proof: header)",
        "Show bar (req: progress) and seek (seek; proof: header)",
        "Show bar (req: progress) and seek (other: seek; proof: header)",
        "Show bar (req: progress) and seek ((req:seek); proof: header)",
        "Show bar (req: progress) and seek (req:seek; (proof: header))",
        "Show bar ((req: progress) and (req:seek; proof: header))",
        "Show bar ((req: progress) and req:seek; proof: header)",
        "Show bar (req: progress) and seek (req:seek; proof: header",
        "Show bar (req: progress) and ((req: seek); proof: header",
    ):
        body = _child_body(criterion, seek)
        claims = claims_from_child("replay", body)
        progress_claims = [c for c in claims if c.outcome_id == "progress"]
        assert progress_claims == [Claim("replay", "progress", (), label="ac-1")], criterion
        report = check_coverage(replay, claims)
        assert not report.ok, criterion
        assert report.downgraded == (("progress", ("header",)),), criterion

    with_shared_outside = _child_body(
        "Show bar (req: progress) and seek (req:seek; proof: header) proof: scrub",
        seek,
    )
    assert claims_from_child("replay", with_shared_outside)[0] == Claim(
        "replay", "progress", ("scrub",), label="ac-1"
    )
    assert check_coverage(replay, claims_from_child("replay", with_shared_outside)).downgraded == (
        ("progress", ("header",)),
    )

    pure_paren_proof = _child_body("Show bar (req: progress) (proof: header)", seek)
    assert check_coverage(replay, claims_from_child("replay", pure_paren_proof)).ok

    namespaced_paren_proof = _child_body("Show bar (req: progress) (proof: req:header)", seek)
    assert claims_from_child("replay", namespaced_paren_proof)[0] == Claim(
        "replay", "progress", ("req:header",), label="ac-1"
    )
    assert check_coverage(replay, claims_from_child("replay", namespaced_paren_proof)).downgraded == (
        ("progress", ("header",)),
    )
