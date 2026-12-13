from dataclasses import FrozenInstanceError, replace

import pytest

from lib.initiative_requirements import (
    DesignAsset,
    Exclusion,
    Initiative,
    Outcome,
    ProofMethod,
    ScopeDecision,
    Slice,
    validate_revision,
)

ISSUE = "https://github.com/maxharris1/factory/issues/4454"
BOARD_VERSION = "b806c13d6c3bf484a7ea19a506c86bf4e004bee1"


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


def test_replay_4454_binds_header_progress_outside_acceptance_criteria(replay):
    outcomes = {item.id: item for item in replay.outcomes}
    assert outcomes["seek"].source.endswith("Acceptance criteria")
    progress = outcomes["progress"]
    assert progress.source == f"{ISSUE} / Design & UX Specification / Header"
    assert "progress bar with one segment per scenario" in progress.text
    assert progress.owner_id == replay.slices[0].id
    assert progress.asset_ids == (replay.design_assets[0].id,)
    assert replay.design_assets[0].version == BOARD_VERSION
    proofs = {proof.id: proof.method for proof in replay.proof_methods}
    assert "count four segments" in proofs[progress.proof_ids[0]]
    assert replay.exclusions[0].id == "phone"
    with pytest.raises(FrozenInstanceError):
        progress.id = "renamed"


def test_suggestions_and_order_do_not_change_intent(replay):
    revised = replace(replay, version=2, suggestions=("Use flexbox.",), outcomes=replay.outcomes[::-1])
    validate_revision(replay, revised)
    assert revised.intent_digest == replay.intent_digest
    asset = replace(replay.design_assets[0], version="new-board")
    assert replace(revised, design_assets=(asset,)).intent_digest != replay.intent_digest


def test_split_keeps_progress_id_and_changes_owner(replay):
    seek, progress = replay.outcomes
    revised = replace(
        replay,
        version=2,
        slices=(*replay.slices, Slice("lane-header", "child-ticket")),
        outcomes=(seek, replace(progress, owner_id="lane-header")),
    )
    validate_revision(replay, revised)
    assert revised.outcomes[1].id == progress.id
    assert progress.owner_id == "replay"


def test_removal_needs_a_sourced_decision_for_each_missing_outcome(replay):
    cut = replace(replay, version=2, outcomes=replay.outcomes[:1])
    with pytest.raises(ValueError, match="progress"):
        validate_revision(replay, cut)
    decision = ScopeDecision("progress", "Defer the bar to the next release", "planning-notes#decision-7")
    revised = replace(cut, removals=(decision,))
    validate_revision(replay, revised)
    assert revised.intent_digest != replay.intent_digest
    with pytest.raises(ValueError, match="seek"):
        validate_revision(replay, replace(revised, outcomes=()))
    with pytest.raises(ValueError, match="source"):
        validate_revision(replay, replace(cut, removals=(replace(decision, source="  "),)))
    with pytest.raises(ValueError, match="progress"):
        validate_revision(revised, replace(replay, version=3))


def test_same_id_cannot_hide_a_replaced_obligation(replay):
    seek, progress = replay.outcomes
    changed = replace(progress, text="Show elapsed time only.")
    with pytest.raises(ValueError, match="progress"):
        validate_revision(replay, replace(replay, version=2, outcomes=(seek, changed)))


def test_revision_cannot_weaken_a_linked_proof_in_place(replay):
    scrub, header = replay.proof_methods
    revised = replace(replay, version=2, proof_methods=(scrub, replace(header, method="Open the app.")))
    with pytest.raises(ValueError, match="header"):
        validate_revision(replay, revised)


def test_revision_cannot_swap_a_pinned_asset_in_place(replay):
    board = replace(replay.design_assets[0], path="other.html")
    with pytest.raises(ValueError, match="lane-board"):
        validate_revision(replay, replace(replay, version=2, design_assets=(board,)))


@pytest.mark.parametrize("edit", ["delete", "text", "source"])
def test_revision_cannot_silently_change_an_exclusion(replay, edit):
    phone = replay.exclusions[0]
    exclusions = () if edit == "delete" else (replace(phone, **{edit: "Changed"}),)
    with pytest.raises(ValueError, match="phone"):
        validate_revision(replay, replace(replay, version=2, exclusions=exclusions))


def test_new_asset_version_can_pin_a_new_path(replay):
    board = replace(
        replay.design_assets[0],
        version="4122e126d946663b39498fb675713c6732437508",
        path="docs/design/mission-control/live-qa/artboards/QaRun.dc.html",
    )
    revised = replace(replay, version=2, design_assets=(board,))
    validate_revision(replay, revised)
    assert revised.intent_digest != replay.intent_digest


def test_replacing_a_required_proof_needs_a_sourced_outcome_change(replay):
    seek, progress = replay.outcomes
    proof = ProofMethod("header-v2", "Measure one segment per scenario in the running replay.")
    source = "planning-notes#decision-8"
    changed = replace(progress, id="progress-v2", source=source, proof_ids=(proof.id,))
    proposed = replace(replay, version=2, outcomes=(seek, changed), proof_methods=(replay.proof_methods[0], proof))
    with pytest.raises(ValueError, match="progress"):
        validate_revision(replay, proposed)
    decision = ScopeDecision(progress.id, "Measure the live replay instead of the mockup.", source)
    validate_revision(replay, replace(proposed, removals=(decision,)))


def test_replacing_an_exclusion_needs_a_sourced_decision(replay):
    source = "planning-notes#decision-9"
    narrower = Exclusion("phone-v2", "The landscape phone layout.", source)
    proposed = replace(replay, version=2, exclusions=(narrower,))
    with pytest.raises(ValueError, match="phone"):
        validate_revision(replay, proposed)
    decision = ScopeDecision("phone", "Include portrait phone layouts.", source)
    revised = replace(proposed, removals=(decision,))
    validate_revision(replay, revised)
    assert revised.intent_digest != replay.intent_digest
    follow_up = replace(revised, version=3, suggestions=())
    validate_revision(revised, follow_up)
    assert follow_up.intent_digest == revised.intent_digest
    with pytest.raises(ValueError, match="phone"):
        validate_revision(revised, replace(follow_up, removals=()))


@pytest.mark.parametrize("field", ["slices", "outcomes", "exclusions", "design_assets", "proof_methods"])
def test_reject_duplicate_ids(replay, field):
    items = getattr(replay, field)
    with pytest.raises(ValueError, match="duplicate"):
        replace(replay, **{field: (*items, items[0])})


@pytest.mark.parametrize("field, value", [
    ("owner_id", "missing"),
    ("asset_ids", ("missing",)),
    ("proof_ids", ("missing",)),
])
def test_reject_unknown_references(replay, field, value):
    with pytest.raises(ValueError, match="missing"):
        replace(replay, outcomes=(replace(replay.outcomes[0], **{field: value}),))


def test_caller_cannot_mutate_approved_records_after_validation(replay):
    proof_ids = ["header"]
    outcomes = [replace(replay.outcomes[1], proof_ids=proof_ids)]
    approved = replace(replay, outcomes=outcomes)
    original = approved.intent_digest
    proof_ids.clear()
    assert approved.intent_digest == original
    outcomes.clear()
    assert approved.intent_digest == original


def test_revision_cannot_drop_required_proof_or_design_links(replay):
    seek, progress = replay.outcomes
    for changed in (replace(progress, proof_ids=("scrub",)), replace(progress, asset_ids=())):
        with pytest.raises(ValueError, match="progress"):
            validate_revision(replay, replace(replay, version=2, outcomes=(seek, changed)))


def test_reject_reused_id_across_kinds(replay):
    with pytest.raises(ValueError, match="duplicate id progress"):
        replace(replay, exclusions=(replace(replay.exclusions[0], id="progress"),))


def test_revision_requires_same_initiative_and_newer_version(replay):
    for invalid in (replay, replace(replay, id="another", version=2)):
        with pytest.raises(ValueError, match="version"):
            validate_revision(replay, invalid)


def test_scope_decision_cannot_preapprove_a_future_removal(replay):
    decision = ScopeDecision("other", "Defer a future outcome", "planning-notes#decision-8")
    with pytest.raises(ValueError, match="other"):
        validate_revision(replay, replace(replay, version=2, removals=(decision,)))


def test_outcome_needs_proof_and_pinned_design_references(replay):
    with pytest.raises(ValueError, match="proof"):
        replace(replay, outcomes=(replace(replay.outcomes[0], proof_ids=()),))
    with pytest.raises(ValueError, match="version"):
        replace(replay, design_assets=(replace(replay.design_assets[0], version=""),))
