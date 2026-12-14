from dataclasses import replace

import pytest

from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.initiative_acceptance import Check, Remediation, accept, acceptance_key, intent_revision
from lib.initiative_evidence import Proof, rollup
from lib.initiative_requirements import DesignAsset, Initiative, Outcome, ProofMethod, ScopeDecision, Slice

BOARD = DesignAsset("lane-board", "docs/design/live-qa/QaLane.dc.html", "b806c13d6c3b")
SCRUB = ProofMethod("scrub", "Select qa-2 and check the scrubber position.")
HEADER = ProofMethod("header", "Compare the header to QaLane and count four segments for qa-1 to qa-4.")
JOURNEY = ProofMethod("journey", "Upload a file in the lane, then replay it from the scrubber.")

HEAD_A = "a" * 40
HEAD_B = "b" * 40
TICKETS = {"replay": "issue-4454", "upload": "issue-4455"}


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


def receipt(issue_key, *, head=HEAD_A, revision="0" * 16):
    return EvidenceReceipt(
        issue_key=issue_key,
        intent_revision=revision,
        requirement_id="req-" + "0" * 12,
        tested_head=head,
        claim="Integrated acceptance check executed.",
        observation="Observed expected UI behavior.",
        environment="local",
        kind="screenshot",
        object_key="evidence/acceptance.png",
        sha256="0" * 64,
        expires_at=None,
    )


def slice_proof(outcome_id, method, *, slice_id="replay", assets=(), passed=True):
    return Proof(
        outcome_id,
        slice_id,
        method,
        tuple(assets),
        Verification("verified", receipt=receipt(TICKETS[slice_id])),
        passed,
    )


def passing_slice_evidence():
    return (
        slice_proof("seek", SCRUB, slice_id="replay"),
        slice_proof("progress", HEADER, slice_id="replay", assets=(BOARD,)),
        slice_proof("upload-replay", JOURNEY, slice_id="upload"),
    )


def check(
    initiative,
    outcome_id,
    method,
    *,
    assets=(),
    head=HEAD_A,
    receipt_head=None,
    revision=None,
    issue_key=None,
    status="verified",
    passed=True,
):
    verified = (
        receipt(
            issue_key or acceptance_key(initiative),
            head=receipt_head or head,
            revision=revision or intent_revision(initiative),
        )
        if status == "verified"
        else None
    )
    return Check(outcome_id, method, tuple(assets), head, Verification(status, receipt=verified), passed)


def gaps(run):
    return {(v.obligation.outcome_id, v.obligation.proof.id): v.status for v in run.gaps}


def test_two_passing_slices_with_a_broken_combined_journey_fail_acceptance(initiative):
    slices = passing_slice_evidence()
    assert rollup(initiative, slices, merged={"replay", "upload"}).complete

    checks = (
        check(initiative, "seek", SCRUB, head=HEAD_A),
        check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_A),
        check(initiative, "upload-replay", JOURNEY, head=HEAD_A, passed=False),
    )
    (run,) = accept(initiative, slices, checks, head=HEAD_A, merged={"replay", "upload"})

    assert run.passed is False
    assert gaps(run) == {("upload-replay", "journey"): "failed"}
    (gap,) = run.gaps
    assert gap.slice_status == "satisfied"
    assert gap.checked_head == HEAD_A
    assert gap.remediation == Remediation(
        behavior="An uploaded file replays from the scrubber.",
        source="ac",
        owner_id="upload",
        evidence_needed=JOURNEY.method,
        assets=(),
    )
    satisfied = [v for v in run.verdicts if v.status == "satisfied"]
    assert len(satisfied) == 2
    assert all(v.remediation is None and v.checked_head == HEAD_A for v in satisfied)

    (asset_run,) = accept(
        initiative,
        slices,
        (check(initiative, "seek", SCRUB, head=HEAD_A), check(initiative, "upload-replay", JOURNEY, head=HEAD_A)),
        head=HEAD_A,
        merged={"replay", "upload"},
    )
    (asset_gap,) = asset_run.gaps
    assert asset_gap.remediation == Remediation(
        behavior="Show a progress bar with one segment per scenario.",
        source="Design & UX Specification / Header",
        owner_id="replay",
        evidence_needed=HEADER.method,
        assets=(BOARD,),
    )


def test_slice_receipts_alone_never_pass_acceptance(initiative):
    slices = passing_slice_evidence()
    assert rollup(initiative, slices, merged={"replay", "upload"}).complete

    (run,) = accept(initiative, slices, (), head=HEAD_A, merged={"replay", "upload"})
    assert run.passed is False
    assert gaps(run) == {("seek", "scrub"): "missing", ("progress", "header"): "missing", ("upload-replay", "journey"): "missing"}
    assert all(v.slice_status == "satisfied" and v.checked_head is None for v in run.verdicts)

    borrowed = (
        check(initiative, "seek", SCRUB, head=HEAD_A, issue_key="issue-4454"),
        check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_A, issue_key="issue-4454"),
        check(initiative, "upload-replay", JOURNEY, head=HEAD_A, issue_key="issue-4455"),
    )
    (borrowed_run,) = accept(initiative, slices, borrowed, head=HEAD_A, merged={"replay", "upload"})
    assert borrowed_run.passed is False
    assert gaps(borrowed_run) == {("seek", "scrub"): "stale", ("progress", "header"): "stale", ("upload-replay", "journey"): "stale"}


@pytest.mark.parametrize(
    ("make_checks", "expected_status", "expected_checked_head"),
    [
        (lambda i: (), "missing", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_A),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, receipt_head=HEAD_A),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, revision="f" * 16),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, issue_key="issue-4454"),), "stale", None),
        (lambda i: (check(i, "progress", replace(HEADER, method="Look at the header."), assets=(BOARD,), head=HEAD_B),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(replace(BOARD, version="0c1d2e3f4a5b"),), head=HEAD_B),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(replace(BOARD, path="docs/design/old.html"),), head=HEAD_B),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, status="expired"),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, status="wrong-revision"),), "stale", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, status="digest-mismatch"),), "unverified", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, status="absent"),), "unverified", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, status="wrong-criterion"),), "unverified", None),
        (lambda i: (Check("progress", HEADER, (BOARD,), HEAD_B, Verification("verified"), True),), "unverified", None),
        (lambda i: (check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, passed=False),), "failed", HEAD_B),
        (
            lambda i: (
                check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, passed=True),
                check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, passed=False),
            ),
            "conflict",
            HEAD_B,
        ),
        (
            lambda i: (
                check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_B, status="absent"),
                check(i, "progress", HEADER, assets=(BOARD,), head=HEAD_A),
            ),
            "stale",
            None,
        ),
    ],
)
def test_integrated_check_statuses(initiative, make_checks, expected_status, expected_checked_head):
    base = (check(initiative, "seek", SCRUB, head=HEAD_B), check(initiative, "upload-replay", JOURNEY, head=HEAD_B))
    (run,) = accept(initiative, passing_slice_evidence(), (*base, *make_checks(initiative)), head=HEAD_B, merged={"replay", "upload"})
    assert gaps(run) == {("progress", "header"): expected_status}
    assert run.gaps[0].checked_head == expected_checked_head


def test_current_head_check_outranks_stale_attempts(initiative):
    checks = (
        check(initiative, "seek", SCRUB, head=HEAD_B),
        check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_A),
        check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_B, status="absent"),
        check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_B),
        check(initiative, "upload-replay", JOURNEY, head=HEAD_B),
    )
    (run,) = accept(initiative, passing_slice_evidence(), checks, head=HEAD_B, merged={"replay", "upload"})
    assert run.passed is True


def test_rerun_on_a_changed_head_rechecks_proof_and_keeps_history(initiative):
    slices = passing_slice_evidence()
    head_a_passing = (
        check(initiative, "seek", SCRUB, head=HEAD_A),
        check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_A),
    )
    history1 = accept(
        initiative,
        slices,
        (*head_a_passing, check(initiative, "upload-replay", JOURNEY, head=HEAD_A, passed=False)),
        head=HEAD_A,
        merged={"replay", "upload"},
    )
    run1 = history1[0]
    assert run1.passed is False
    assert run1.head == HEAD_A

    history2 = accept(
        initiative,
        slices,
        (*head_a_passing, check(initiative, "upload-replay", JOURNEY, head=HEAD_B, passed=True)),
        head=HEAD_B,
        merged={"replay", "upload"},
        history=history1,
    )
    assert len(history2) == 2
    assert history2[0] is run1
    assert history2[0] == run1
    assert history2[0].passed is False
    assert history2[0].head == HEAD_A

    run2 = history2[1]
    assert run2.passed is False
    assert run2.head == HEAD_B
    assert gaps(run2) == {("seek", "scrub"): "stale", ("progress", "header"): "stale"}

    history3 = accept(
        initiative,
        slices,
        (
            check(initiative, "seek", SCRUB, head=HEAD_B),
            check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_B),
            check(initiative, "upload-replay", JOURNEY, head=HEAD_B),
        ),
        head=HEAD_B,
        merged={"replay", "upload"},
        history=history2,
    )
    assert len(history3) == 3
    assert history3[0] is run1 and history3[1] is run2
    assert history3[2].passed is True and history3[2].head == HEAD_B
    assert all(v.checked_head == HEAD_B for v in history3[2].verdicts)


def test_same_head_rerun_rechecks_only_unsatisfied_verdicts_and_respects_intent_revision(initiative):
    slices = passing_slice_evidence()
    history1 = accept(
        initiative,
        slices,
        (
            check(initiative, "seek", SCRUB, head=HEAD_A),
            check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_A),
            check(initiative, "upload-replay", JOURNEY, head=HEAD_A, passed=False),
        ),
        head=HEAD_A,
        merged={"replay", "upload"},
    )
    history2 = accept(
        initiative,
        slices,
        (check(initiative, "upload-replay", JOURNEY, head=HEAD_A, passed=True),),
        head=HEAD_A,
        merged={"replay", "upload"},
        history=history1,
    )
    assert history2[0] is history1[0] and history2[0].passed is False
    assert history2[1].passed is True

    history3 = accept(
        initiative,
        slices,
        (check(initiative, "seek", SCRUB, head=HEAD_A, passed=False),),
        head=HEAD_A,
        merged={"replay", "upload"},
        history=history2,
    )
    assert history3[1].passed is True
    assert gaps(history3[2]) == {("seek", "scrub"): "failed"}

    revised = replace(initiative, version=2, design_assets=(replace(BOARD, version="0c1d2e3f4a5b"),))
    history4 = accept(revised, slices, (), head=HEAD_A, merged={"replay", "upload"}, history=history2)
    assert history4[2].passed is False
    assert gaps(history4[2]) == {("seek", "scrub"): "missing", ("progress", "header"): "missing", ("upload-replay", "journey"): "missing"}


def test_rollback_to_earlier_head_or_intent_does_not_carry_forward_older_runs(initiative):
    slices = passing_slice_evidence()
    head_a_passing = (
        check(initiative, "seek", SCRUB, head=HEAD_A),
        check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_A),
        check(initiative, "upload-replay", JOURNEY, head=HEAD_A),
    )
    history1 = accept(initiative, slices, head_a_passing, head=HEAD_A, merged={"replay", "upload"})
    assert history1[0].passed is True

    history2 = accept(
        initiative,
        slices,
        (
            check(initiative, "seek", SCRUB, head=HEAD_B),
            check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_B),
            check(initiative, "upload-replay", JOURNEY, head=HEAD_B, passed=False),
        ),
        head=HEAD_B,
        merged={"replay", "upload"},
        history=history1,
    )
    assert history2[1].passed is False

    rollback_head = accept(initiative, slices, (), head=HEAD_A, merged={"replay", "upload"}, history=history2)
    assert len(rollback_head) == 3
    assert rollback_head[0] is history1[0] and rollback_head[1] is history2[1]
    assert rollback_head[0].passed is True and rollback_head[1].passed is False
    assert rollback_head[2].passed is False
    assert gaps(rollback_head[2]) == {
        ("seek", "scrub"): "missing",
        ("progress", "header"): "missing",
        ("upload-replay", "journey"): "missing",
    }
    assert all(v.checked_head is None for v in rollback_head[2].verdicts)

    revised = replace(initiative, version=2, design_assets=(replace(BOARD, version="0c1d2e3f4a5b"),))
    intent_changed = accept(revised, slices, (), head=HEAD_A, merged={"replay", "upload"}, history=history1)
    rollback_intent = accept(initiative, slices, (), head=HEAD_A, merged={"replay", "upload"}, history=intent_changed)
    assert len(rollback_intent) == 3
    assert rollback_intent[0] is history1[0] and rollback_intent[1] is intent_changed[1]
    assert rollback_intent[2].passed is False
    assert gaps(rollback_intent[2]) == {
        ("seek", "scrub"): "missing",
        ("progress", "header"): "missing",
        ("upload-replay", "journey"): "missing",
    }
    assert all(v.checked_head is None for v in rollback_intent[2].verdicts)


def test_successful_combined_run_is_distinct_from_merges(initiative):
    slices = passing_slice_evidence()
    merged = {"replay", "upload"}
    assert rollup(initiative, slices, merged=merged).complete

    (untested,) = accept(initiative, slices, (), head=HEAD_B, merged=merged)
    assert untested.kind == "integrated"
    assert untested.head == HEAD_B
    assert untested.intent_digest == initiative.intent_digest
    assert untested.merged == frozenset(merged)
    assert untested.passed is False

    (verified,) = accept(
        initiative,
        slices,
        (
            check(initiative, "seek", SCRUB, head=HEAD_B),
            check(initiative, "progress", HEADER, assets=(BOARD,), head=HEAD_B),
            check(initiative, "upload-replay", JOURNEY, head=HEAD_B),
        ),
        head=HEAD_B,
        merged=merged,
    )
    assert verified.kind == "integrated"
    assert verified.head == HEAD_B
    assert verified.intent_digest == initiative.intent_digest
    assert verified.merged == frozenset(merged)
    assert verified.passed is True
    assert acceptance_key(initiative) not in {s.ticket for s in initiative.slices}


def test_deferred_outcomes_and_boundary_validation(initiative):
    decision = ScopeDecision("progress", "Defer the bar to the next release", "planning-notes#decision-7")
    deferred = replace(initiative, version=2, outcomes=initiative.outcomes[::2], removals=(decision,))
    checks = (
        check(deferred, "seek", SCRUB, head=HEAD_A),
        check(deferred, "progress", HEADER, assets=(BOARD,), head=HEAD_A),
        check(deferred, "upload-replay", JOURNEY, head=HEAD_A),
    )
    (run,) = accept(deferred, passing_slice_evidence(), checks, head=HEAD_A, merged={"replay", "upload"})
    assert run.passed is True
    assert run.deferred == (decision,)
    assert "progress" not in {v.obligation.outcome_id for v in run.verdicts}

    with pytest.raises(ValueError, match="unknown outcome"):
        accept(initiative, (), (check(initiative, "teleport", SCRUB, head=HEAD_A),), head=HEAD_A, merged=())

    with pytest.raises(ValueError, match="40-character"):
        accept(initiative, (), (), head="not-a-sha", merged=())

    other = Initiative(
        id="other-initiative",
        version=1,
        slices=(Slice("s1", "issue-9000"),),
        outcomes=(Outcome("o1", "Something works.", "ac", "s1", ("p1",)),),
        proof_methods=(ProofMethod("p1", "Check it."),),
    )
    other_history = accept(other, (), (), head=HEAD_A, merged=())
    with pytest.raises(ValueError, match="history"):
        accept(initiative, (), (), head=HEAD_A, merged=(), history=other_history)
