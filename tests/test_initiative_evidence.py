from dataclasses import replace

import pytest

from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.initiative_evidence import Proof, rollup
from lib.initiative_requirements import (
    DesignAsset,
    Initiative,
    Outcome,
    ProofMethod,
    ScopeDecision,
    Slice,
)

BOARD = DesignAsset("lane-board", "docs/design/live-qa/QaLane.dc.html", "b806c13d6c3b")
SCRUB = ProofMethod("scrub", "Select qa-2 and check the scrubber position.")
HEADER = ProofMethod("header", "Compare the header to QaLane and count four segments for qa-1 to qa-4.")
JOURNEY = ProofMethod("journey", "Upload a file in the lane, then replay it from the scrubber.")


@pytest.fixture
def initiative():
    return Initiative(
        id="live-qa",
        version=1,
        slices=(Slice("replay", "issue-4454"), Slice("upload", "issue-4455")),
        outcomes=(
            Outcome("seek", "Selecting a scenario moves the scrubber.", "ac", "replay", ("scrub",)),
            Outcome(
                "progress",
                "Show a progress bar with one segment per scenario.",
                "Design & UX Specification / Header",
                "replay",
                ("header",),
                ("lane-board",),
            ),
            Outcome("upload-replay", "An uploaded file replays from the scrubber.", "ac", "upload", ("journey",)),
        ),
        proof_methods=(SCRUB, HEADER, JOURNEY),
        design_assets=(BOARD,),
    )


TICKETS = {"replay": "issue-4454", "upload": "issue-4455"}


def receipt(issue_key):
    return EvidenceReceipt(
        issue_key=issue_key,
        intent_revision="0" * 16,
        requirement_id="req-" + "0" * 12,
        tested_head="0" * 40,
        claim="The header shows four segments.",
        observation="Four segments rendered.",
        environment="local",
        kind="screenshot",
        object_key="evidence/header.png",
        sha256="0" * 64,
        expires_at=None,
    )


def proof(outcome_id, method, *, slice_id="replay", assets=(), status="verified", passed=True, ticket=None):
    verified = receipt(ticket or TICKETS.get(slice_id, "issue-0000")) if status == "verified" else None
    return Proof(outcome_id, slice_id, method, tuple(assets), Verification(status, receipt=verified), passed)


def merged_proofs():
    return (
        proof("seek", SCRUB),
        proof("upload-replay", JOURNEY, slice_id="replay"),
        proof("upload-replay", JOURNEY, slice_id="upload"),
    )


def gaps(report):
    return {(f.obligation.outcome_id, f.obligation.proof.id): f.status for f in report.gaps}


def test_merged_initiative_stays_incomplete_until_the_missing_progress_receipt_arrives(initiative):
    report = rollup(initiative, merged_proofs(), merged={"replay", "upload"})

    assert report.unmerged == ()
    assert not report.complete
    (gap,) = report.gaps
    assert gap.status == "missing"
    assert gap.obligation.outcome_id == "progress"
    assert gap.obligation.owner_id == "replay"
    assert gap.obligation.proof == HEADER
    assert gap.obligation.assets == (BOARD,)

    closed = rollup(initiative, (*merged_proofs(), proof("progress", HEADER, assets=[BOARD])), merged={"replay"})

    assert closed.complete
    assert closed.unmerged == ("upload",)
    assert {f.obligation.outcome_id: f.status for f in closed.findings} == {
        "seek": "satisfied",
        "progress": "satisfied",
        "upload-replay": "satisfied",
    }


@pytest.mark.parametrize(
    ("evidence", "status"),
    [
        ((), "missing"),
        ((proof("progress", HEADER, assets=[BOARD], status="expired"),), "stale"),
        ((proof("progress", HEADER, assets=[BOARD], status="wrong-revision"),), "stale"),
        ((proof("progress", HEADER, assets=[replace(BOARD, version="0c1d2e3f4a5b")]),), "stale"),
        ((proof("progress", HEADER, assets=[replace(BOARD, path="docs/design/old.html")]),), "stale"),
        ((proof("progress", replace(HEADER, method="Look at the header.")),), "stale"),
        ((proof("progress", HEADER, assets=[BOARD], status="digest-mismatch"),), "unverified"),
        ((proof("progress", HEADER, assets=[BOARD], status="absent"),), "unverified"),
        ((proof("progress", HEADER, assets=[BOARD], slice_id="ghost"),), "unknown-owner"),
        ((proof("progress", HEADER, assets=[BOARD], passed=False),), "failed"),
        (
            (proof("progress", HEADER, assets=[BOARD]), proof("progress", HEADER, assets=[BOARD], passed=False)),
            "conflict",
        ),
        ((proof("progress", HEADER, assets=[BOARD], ticket="issue-4455"),), "stale"),
        ((Proof("progress", "replay", HEADER, (BOARD,), Verification("verified"), True),), "unverified"),
    ],
)
def test_each_gap_keeps_its_own_status(initiative, evidence, status):
    report = rollup(initiative, (*merged_proofs(), *evidence), merged={"replay", "upload"})
    assert gaps(report) == {("progress", "header"): status}


def test_replaced_proof_method_cannot_be_certified_by_reusing_its_id(initiative):
    old = proof("progress", HEADER, assets=[BOARD])
    revised = replace(
        initiative,
        version=2,
        proof_methods=(SCRUB, JOURNEY, replace(HEADER, method="Count one segment per scenario at 320px.")),
    )
    assert rollup(initiative, (*merged_proofs(), old), merged=()).complete
    assert gaps(rollup(revised, (*merged_proofs(), old), merged=())) == {("progress", "header"): "stale"}

    reboard = replace(initiative, version=2, design_assets=(replace(BOARD, version="0c1d2e3f4a5b"),))
    assert gaps(rollup(reboard, (*merged_proofs(), old), merged=())) == {("progress", "header"): "stale"}


def test_stale_evidence_outranks_weaker_attempts_and_current_proof_outranks_all(initiative):
    attempts = (
        proof("progress", HEADER, assets=[BOARD], slice_id="ghost"),
        proof("progress", HEADER, assets=[BOARD], status="absent"),
        proof("progress", HEADER, assets=[BOARD], status="expired"),
    )
    assert gaps(rollup(initiative, (*merged_proofs(), *attempts), merged=())) == {("progress", "header"): "stale"}
    current = (*attempts, proof("progress", HEADER, assets=[BOARD]))
    assert rollup(initiative, (*merged_proofs(), *current), merged=()).complete


def test_explicit_deferral_is_reported_apart_from_gaps_and_ignores_late_evidence(initiative):
    decision = ScopeDecision("progress", "Defer the bar to the next release", "planning-notes#decision-7")
    deferred = replace(initiative, version=2, outcomes=initiative.outcomes[::2], removals=(decision,))

    report = rollup(deferred, (*merged_proofs(), proof("progress", HEADER, assets=[BOARD])), merged=())

    assert report.complete
    assert report.deferred == (decision,)
    assert "progress" not in {f.obligation.outcome_id for f in report.findings}


def test_integrated_journey_spanning_two_slices(initiative):
    by_slice = {
        "upload": proof("upload-replay", JOURNEY, slice_id="upload"),
        "replay": proof("upload-replay", JOURNEY, slice_id="replay", passed=False),
    }
    base = (proof("seek", SCRUB), proof("progress", HEADER, assets=[BOARD]))

    assert gaps(rollup(initiative, base, merged={"replay", "upload"})) == {("upload-replay", "journey"): "missing"}
    assert rollup(initiative, (*base, by_slice["upload"]), merged=()).complete
    assert gaps(rollup(initiative, (*base, *by_slice.values()), merged=())) == {
        ("upload-replay", "journey"): "conflict"
    }


def test_only_receipts_for_the_reporting_slices_current_ticket_count(initiative):
    old = proof("progress", HEADER, assets=[BOARD])
    retargeted = replace(initiative, version=2, slices=(Slice("replay", "issue-5000"), initiative.slices[1]))
    assert gaps(rollup(retargeted, (*merged_proofs(), old), merged=())) == {
        ("progress", "header"): "stale",
        ("seek", "scrub"): "stale",
    }
    current = proof("progress", HEADER, assets=[BOARD], ticket="issue-5000")
    assert gaps(rollup(retargeted, (*merged_proofs(), old, current), merged=())) == {("seek", "scrub"): "stale"}

    base = (proof("seek", SCRUB), proof("progress", HEADER, assets=[BOARD]))
    borrowed = proof("upload-replay", JOURNEY, slice_id="replay", ticket="issue-4455", passed=False)
    assert rollup(initiative, (*base, proof("upload-replay", JOURNEY, slice_id="upload"), borrowed), merged=()).complete
    assert gaps(rollup(initiative, (*base, borrowed), merged=())) == {("upload-replay", "journey"): "stale"}


def test_every_required_proof_is_its_own_obligation(initiative):
    both = replace(initiative.outcomes[1], proof_ids=("header", "scrub"))
    revised = replace(initiative, version=2, outcomes=(initiative.outcomes[0], both, initiative.outcomes[2]))
    report = rollup(revised, (*merged_proofs(), proof("progress", HEADER, assets=[BOARD])), merged=())
    assert gaps(report) == {("progress", "scrub"): "missing"}


def test_evidence_for_an_outcome_the_initiative_never_had_is_rejected(initiative):
    with pytest.raises(ValueError, match="unknown outcome"):
        rollup(initiative, (proof("teleport", SCRUB),), merged=())
