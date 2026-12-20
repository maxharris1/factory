from dataclasses import replace

import pytest

from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.feeder import IssueRecord
from lib.initiative_acceptance import AcceptanceRun, Check, accept, acceptance_key, intent_revision
from lib.initiative_evidence import Proof
from lib.initiative_findings import DeferredFinding, Exposure, FindingSource, Recheck
from lib.initiative_outcome_report import (
    ChildNode,
    Contradiction,
    Dependency,
    DependencyRun,
    ParentPromise,
    TransitionRun,
    report,
    rows,
)
from lib.initiative_requirements import Initiative, Outcome, ProofMethod, Slice
from lib.qa_attribution import Attribution, Check as LaneCheck, LaneChecks, ScenarioResult
from lib.verified_delivery import AcceptanceSpec

HEAD = "c" * 40
BASE_HEAD = "b" * 40
OLD_HEAD = "d" * 40
NOW = 1_800_000_000
PARENT = 6940
CHILD_A, CHILD_B = 7014, 7015
PROJECT = "inventory-app"
SCAN = ProofMethod("scan", "Scan a label and read the stored count.")
SYNC = ProofMethod("sync", "Edit offline, reconnect and read the synced count.")
TICKETS = {"scanner": "issue-7014", "syncer": "issue-7015"}
FINDING_SOURCE = FindingSource("acme/inventory", 7014, "901", "f-1")


def initiative():
    return Initiative(
        id="stock-count",
        version=1,
        slices=(Slice("scanner", TICKETS["scanner"]), Slice("syncer", TICKETS["syncer"])),
        outcomes=(
            Outcome("scan-count", "Scanning a label stores the count.", "ac", "scanner", ("scan",)),
            Outcome("offline-sync", "An offline edit syncs on reconnect.", "ac", "syncer", ("sync",)),
        ),
        proof_methods=(SCAN, SYNC),
    )


def receipt(
    issue_key,
    *,
    head=HEAD,
    revision=None,
    expires_at=None,
    claim="Synthetic acceptance check executed.",
    environment="local",
):
    return EvidenceReceipt(
        issue_key=issue_key,
        intent_revision=revision or intent_revision(initiative()),
        requirement_id="req-" + "0" * 12,
        tested_head=head,
        claim=claim,
        observation="Observed the expected count.",
        environment=environment,
        kind="test-result",
        object_key="evidence/synthetic.json",
        sha256="0" * 64,
        expires_at=expires_at,
    )


def slice_evidence():
    return (
        Proof("scan-count", "scanner", SCAN, (), Verification("verified", receipt=receipt(TICKETS["scanner"])), True),
        Proof("offline-sync", "syncer", SYNC, (), Verification("verified", receipt=receipt(TICKETS["syncer"])), True),
    )


def check(outcome_id, method, *, passed=True, head=HEAD, status="verified", **receipt_fields):
    issue_key = receipt_fields.pop("issue_key", acceptance_key(initiative()))
    verified = receipt(issue_key, head=head, **receipt_fields) if status == "verified" else None
    return Check(outcome_id, method, (), head, Verification(status, receipt=verified), passed)


def passing_checks():
    return (check("scan-count", SCAN), check("offline-sync", SYNC))


def spec(checks=(), *, head=HEAD, merged=("scanner", "syncer"), history=(), slice_evidence=slice_evidence()):
    return AcceptanceSpec(initiative(), head, tuple(merged), slice_evidence, tuple(checks), tuple(history))


def issue(number, state="closed", reason="completed"):
    return IssueRecord(number, state, reason, f"Split from #{PARENT}")


def promise(
    checks=(),
    *,
    children=None,
    parent_state="closed",
    merged_issues=(),
    initiative_id="stock-count",
    dependencies=(),
    dependency_runs=(),
    **spec_fields,
):
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B))) if children is None else children
    return ParentPromise(
        IssueRecord(PARENT, parent_state, "completed" if parent_state == "closed" else None, ""),
        initiative_id,
        children,
        spec(checks, **spec_fields),
        frozenset(merged_issues),
        dependencies=tuple(dependencies),
        dependency_runs=tuple(dependency_runs),
    )


SYNC_API = Dependency("offline-sync", "sync-api")


def sync_api_run(*, live, head=HEAD):
    return DependencyRun("offline-sync", "sync-api", head, live)


def statuses(row):
    return {o.outcome_id: (o.slice_status, o.status) for o in row.obligations}


def test_parent_with_two_nested_children_gets_one_row():
    (row,) = rows([promise(passing_checks())], now=NOW)

    assert row.parent == PARENT
    assert (row.implementation.done, row.implementation.total) == (2, 2)
    assert row.implementation.complete
    assert row.implementation.open == ()
    assert row.implementation.tracker == "closed/completed"
    assert row.verification == "verified"
    assert row.head == HEAD


def test_merged_child_counts_as_done_while_its_issue_is_still_open():
    children = (ChildNode(issue(CHILD_A, "open", None)), ChildNode(issue(CHILD_B)))
    row = report(promise(children=children, merged_issues={CHILD_A}), now=NOW)

    assert row.implementation.complete


@pytest.mark.parametrize(
    ("checks", "spec_fields", "verification", "obligations"),
    [
        (
            (),
            {},
            "missing_proof",
            {"scan-count": ("satisfied", "missing"), "offline-sync": ("satisfied", "missing")},
        ),
        (
            passing_checks(),
            {},
            "verified",
            {"scan-count": ("satisfied", "satisfied"), "offline-sync": ("satisfied", "satisfied")},
        ),
        (
            (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False)),
            {},
            "failed",
            {"scan-count": ("satisfied", "satisfied"), "offline-sync": ("satisfied", "failed")},
        ),
        (
            passing_checks(),
            {"merged": ("scanner",)},
            "pending",
            {"scan-count": ("satisfied", "satisfied"), "offline-sync": ("satisfied", "satisfied")},
        ),
        (
            passing_checks(),
            {"head": None},
            "missing_proof",
            {"scan-count": ("satisfied", "missing"), "offline-sync": ("satisfied", "missing")},
        ),
    ],
    ids=["no-integrated-check", "passing", "one-failing", "unmerged-slice", "no-composed-head"],
)
def test_implementation_complete_is_separate_from_verification_at_composed_head(
    checks, spec_fields, verification, obligations
):
    row = report(promise(checks, **spec_fields), now=NOW)

    assert row.implementation.complete
    assert row.implementation.tracker == "closed/completed"
    assert row.verification == verification
    assert statuses(row) == obligations


@pytest.mark.parametrize(
    ("sync_checks", "spec_fields", "reasons", "verification"),
    [
        ((), {}, ("missing", "unobserved"), "missing_proof"),
        ((), {"slice_evidence": slice_evidence()[:1]}, ("missing",), "missing_proof"),
        ((check("offline-sync", SYNC, head=OLD_HEAD),), {}, ("stale",), "missing_proof"),
        ((check("offline-sync", SYNC, expires_at=NOW),), {}, ("stale",), "missing_proof"),
        ((check("offline-sync", SYNC, status="unverified"),), {}, ("unverified",), "missing_proof"),
        ((check("offline-sync", SYNC, issue_key=TICKETS["syncer"]),), {}, ("foreign", "stale"), "missing_proof"),
        ((check("offline-sync", SYNC, issue_key="other@acceptance"),), {}, ("foreign", "stale"), "missing_proof"),
        ((check("offline-sync", SYNC),), {"merged": ("scanner",)}, ("pending",), "pending"),
        (
            (check("offline-sync", SYNC),),
            {"dependencies": (SYNC_API,), "dependency_runs": (sync_api_run(live=False),)},
            ("mocked-dependency",),
            "missing_proof",
        ),
        ((check("offline-sync", SYNC),), {"dependencies": (SYNC_API,)}, ("unobserved-dependency",), "missing_proof"),
        (
            (check("offline-sync", SYNC),),
            {"dependencies": (SYNC_API,), "dependency_runs": (sync_api_run(live=True, head=OLD_HEAD),)},
            ("unobserved-dependency",),
            "missing_proof",
        ),
    ],
    ids=[
        "missing-unobserved-step",
        "missing-no-slice-proof",
        "stale-head",
        "stale-expired",
        "unverified",
        "foreign-slice-receipt",
        "foreign-initiative-receipt",
        "pending-work",
        "mocked-dependency",
        "unobserved-dependency",
        "dependency-at-old-head",
    ],
)
def test_evidence_gap_stays_explicit_and_in_denominator(sync_checks, spec_fields, reasons, verification):
    row = report(promise((check("scan-count", SCAN), *sync_checks), **spec_fields), now=NOW)

    assert row.verification == verification
    assert {o.outcome_id: o.reasons for o in row.obligations} == {"scan-count": (), "offline-sync": reasons}
    assert (row.verified_obligations, len(row.obligations)) == (1, 2)


def test_row_without_composed_head_keeps_every_obligation_missing():
    row = report(promise(passing_checks(), head=None, merged=("scanner",)), now=NOW)

    assert row.verification == "pending"
    assert {o.outcome_id: o.reasons for o in row.obligations} == {
        "scan-count": ("missing", "unobserved"),
        "offline-sync": ("missing", "pending", "unobserved"),
    }
    assert all(o.status == "missing" and o.checked_head is None for o in row.obligations)
    assert (row.verified_obligations, len(row.obligations)) == (0, 2)


def test_foreign_receipt_only_marks_its_outcome_and_proof_without_a_head():
    item = promise((check("scan-count", SYNC, issue_key="other@acceptance"),), head=None)
    scan, sync = item.spec.initiative.outcomes
    expanded = replace(item.spec.initiative, outcomes=(replace(scan, proof_ids=("scan", "sync")), sync))

    row = report(replace(item, spec=replace(item.spec, initiative=expanded)), now=NOW)

    assert {(o.outcome_id, o.proof_id): o.reasons for o in row.obligations} == {
        ("scan-count", "scan"): ("missing", "unobserved"),
        ("scan-count", "sync"): ("foreign", "missing"),
        ("offline-sync", "sync"): ("missing", "unobserved"),
    }
    assert (row.verified_obligations, len(row.obligations)) == (0, 3)


def test_full_current_independent_evidence_clears_every_reason():
    gaps = (check("scan-count", SCAN, head=OLD_HEAD), check("offline-sync", SYNC, issue_key=TICKETS["syncer"]))
    mocked = (sync_api_run(live=False),)
    pending = report(
        promise(gaps, merged=("scanner",), dependencies=(SYNC_API,), dependency_runs=mocked), now=NOW
    )
    full = report(
        promise(
            (*gaps, *passing_checks()),
            dependencies=(SYNC_API,),
            dependency_runs=(*mocked, sync_api_run(live=True)),
        ),
        now=NOW,
    )

    assert pending.verification == "pending"
    assert {o.outcome_id: o.reasons for o in pending.obligations} == {
        "scan-count": ("stale",),
        "offline-sync": ("foreign", "mocked-dependency", "pending", "stale"),
    }
    assert (pending.verified_obligations, len(pending.obligations)) == (0, 2)
    assert full.verification == "verified"
    assert all(o.reasons == () for o in full.obligations)
    assert (full.verified_obligations, len(full.obligations)) == (2, 2)


def test_obligation_rows_carry_the_checked_head_and_owner():
    row = report(promise(passing_checks()), now=NOW)

    assert {(o.outcome_id, o.proof_id, o.owner_id, o.checked_head) for o in row.obligations} == {
        ("scan-count", "scan", "scanner", HEAD),
        ("offline-sync", "sync", "syncer", HEAD),
    }


def test_open_child_keeps_implementation_incomplete_independent_of_verification():
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B, "open", None)))
    row = report(promise(passing_checks(), children=children, parent_state="open"), now=NOW)

    assert row.verification == "verified"
    assert not row.implementation.complete
    assert (row.implementation.done, row.implementation.total) == (1, 2)
    assert row.implementation.open == (CHILD_B,)
    assert row.implementation.tracker == "open/None"


def test_closed_not_planned_child_is_not_done():
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B, "closed", "not_planned")))
    row = report(promise(passing_checks(), children=children), now=NOW)

    assert not row.implementation.complete
    assert row.implementation.open == (CHILD_B,)


def test_deeper_split_counts_leaves_in_one_parent_row():
    grandchildren = (ChildNode(issue(7101)), ChildNode(issue(7102, "open", None)))
    children = (ChildNode(issue(CHILD_A)), ChildNode(issue(CHILD_B), grandchildren))

    (row,) = rows([promise(passing_checks(), children=children)], now=NOW)

    assert (row.implementation.done, row.implementation.total) == (2, 3)
    assert row.implementation.open == (7102,)
    assert not row.implementation.complete


def test_parent_without_children_is_not_complete():
    row = report(promise(passing_checks(), children=()), now=NOW)

    assert (row.implementation.done, row.implementation.total) == (0, 0)
    assert not row.implementation.complete


EXPIRING = check("scan-count", SCAN, expires_at=NOW)


@pytest.mark.parametrize(
    ("checks", "graded", "expected"),
    [
        ((), None, "missing"),
        ((check("scan-count", SCAN, issue_key=TICKETS["scanner"]),), None, "stale"),
        ((check("scan-count", SCAN, head=OLD_HEAD),), None, "stale"),
        ((check("scan-count", SCAN, revision="f" * 16),), None, "stale"),
        ((EXPIRING,), (replace(EXPIRING, verification=Verification("expired")),), "stale"),
        ((check("scan-count", SCAN, status="unverified"),), None, "unverified"),
    ],
    ids=["slice-receipts-only", "slice-ticket-key", "older-head", "wrong-intent", "expired", "unverified"],
)
def test_existing_receipt_checks_still_apply_at_composed_head(checks, graded, expected):
    row = report(promise(checks), now=NOW)
    (run,) = accept(initiative(), slice_evidence(), graded or checks, head=HEAD, merged=("scanner", "syncer"))

    assert row.verification == "missing_proof"
    assert statuses(row) == {"scan-count": ("satisfied", expected), "offline-sync": ("satisfied", "missing")}
    assert {o.outcome_id: o.status for o in row.obligations} == {
        v.obligation.outcome_id: v.status for v in run.verdicts
    }


def test_unexpired_receipt_still_verifies():
    checks = (check("scan-count", SCAN, expires_at=NOW + 1), check("offline-sync", SYNC))

    assert report(promise(checks), now=NOW).verification == "verified"


def test_existing_scope_checks_still_raise():
    foreign = AcceptanceRun("other", 1, "0" * 64, HEAD, frozenset(), ())
    unknown = replace(check("scan-count", SCAN), outcome_id="no-such-outcome")

    with pytest.raises(ValueError, match="40-character"):
        report(promise(passing_checks(), head="abc123"), now=NOW)
    with pytest.raises(ValueError, match="another initiative"):
        report(promise(passing_checks(), history=(foreign,)), now=NOW)
    with pytest.raises(ValueError, match="unknown outcome"):
        report(promise((unknown,)), now=NOW)
    with pytest.raises(ValueError, match=f"#{PARENT}"):
        rows([promise(), promise()], now=NOW)


def test_spec_for_another_initiative_does_not_verify_the_parent():
    foreign = replace(promise(passing_checks()), initiative_id="other-initiative")

    row = report(foreign, now=NOW)

    assert row.parent == PARENT
    assert row.verification == "missing_proof"
    assert row.head is None
    assert row.obligations == ()
    assert row.implementation.complete
    assert report(promise(passing_checks()), now=NOW).verification == "verified"


def test_rows_sort_by_parent_number():
    later = replace(promise(), parent=IssueRecord(PARENT + 1, "open", None, ""))

    assert [row.parent for row in rows([later, promise()], now=NOW)] == [PARENT, PARENT + 1]


def lane_checks(result, observed, *, cause=None):
    return LaneChecks(
        boot=LaneCheck(True, "GET /health returned 200"),
        fixture=LaneCheck(True, "Synthetic stock fixture loaded"),
        app=ScenarioResult("scan-to-sync", result, observed, cause),
        artifact=LaneCheck(True, "scan-to-sync/after.png matches manifest"),
    )


def transition_run(
    *,
    head=HEAD,
    base_head=BASE_HEAD,
    head_checks=None,
    base_checks=None,
    outcome_id="offline-sync",
    proof_id="sync",
):
    return TransitionRun(
        outcome_id=outcome_id,
        proof_id=proof_id,
        from_step="scan-screen",
        to_step="sync-reconnect",
        head=head,
        base_head=base_head,
        head_checks=head_checks or lane_checks("failed", "Reconnect dropped scanned count", cause="product"),
        base_checks=base_checks,
    )


def deferred_finding(*, kind="material", outcome_id="offline-sync", owner_id="syncer", proof_id="sync"):
    return DeferredFinding(
        source=FINDING_SOURCE,
        project_id=PROJECT,
        initiative_id=initiative().id,
        intent_revision=intent_revision(initiative()),
        outcome_id=outcome_id,
        owner_id=owner_id,
        proof_id=proof_id,
        counterexample="Offline reconnect overwrites local scan count with stale server count.",
        kind=kind,
    )


def finding_exposure(*, event_id="exp-1", change="issue-7015", head=HEAD):
    return Exposure(
        event_id=event_id,
        project_id=PROJECT,
        initiative_id=initiative().id,
        intent_revision=intent_revision(initiative()),
        source=FINDING_SOURCE,
        change=change,
        head=head,
    )


def finding_recheck(exposure, *, event_id=None, passed=False, expires_at=None):
    verified = Verification(
        "verified",
        receipt=receipt(acceptance_key(initiative()), head=exposure.head, expires_at=expires_at),
    )
    return Recheck(
        event_id=event_id or f"recheck-{exposure.event_id}",
        project_id=exposure.project_id,
        initiative_id=exposure.initiative_id,
        intent_revision=exposure.intent_revision,
        source=exposure.source,
        change=exposure.change,
        head=exposure.head,
        verification=verified,
        passed=passed,
    )


def test_working_screen_with_broken_next_step_supported_at_screen_scope_contradicts_parent():
    checks = (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False))
    run = transition_run(base_checks=lane_checks("verified", "Reconnect preserved scanned count"))
    row = report(replace(promise(checks), transitions=(run,)), now=NOW)

    assert statuses(row) == {
        "scan-count": ("satisfied", "satisfied"),
        "offline-sync": ("satisfied", "failed"),
    }
    assert row.verification == "failed"
    assert len(row.contradictions) == 1
    assert row.contradictions[0].kind == "transition"
    assert row.contradictions[0].outcome_id == "offline-sync"
    assert row.contradictions[0].proof_id == "sync"


@pytest.mark.parametrize(
    ("base_checks", "expected_cause", "expected_role"),
    [
        (lane_checks("verified", "Reconnect preserved scanned count"), "product-defect", "builder"),
        (
            lane_checks("failed", "Reconnect dropped scanned count", cause="product"),
            "pre-existing",
            "product-owner",
        ),
    ],
    ids=["verified-base-product-defect", "same-failure-pre-existing"],
)
def test_contradiction_records_transition_base_comparison_attribution_and_owner(
    base_checks, expected_cause, expected_role
):
    checks = (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False))
    run = transition_run(base_checks=base_checks)
    row = report(replace(promise(checks), transitions=(run,)), now=NOW)

    (contradiction,) = row.contradictions
    assert contradiction.kind == "transition"
    assert (contradiction.from_step, contradiction.to_step) == ("scan-screen", "sync-reconnect")
    assert contradiction.head == HEAD
    assert contradiction.base_head == BASE_HEAD
    assert contradiction.owner_id == "syncer"
    assert contradiction.finding is None
    assert isinstance(contradiction.attribution, Attribution)
    assert (contradiction.attribution.cause, contradiction.attribution.role) == (expected_cause, expected_role)
    assert "Reconnect dropped scanned count" in contradiction.attribution.observation


def test_contradiction_without_base_observation_stays_visible_as_unknown():
    checks = (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False))
    run = transition_run(base_head=None, base_checks=None)
    row = report(replace(promise(checks), transitions=(run,)), now=NOW)

    assert row.verification == "failed"
    (contradiction,) = row.contradictions
    assert contradiction.base_head is None
    assert contradiction.attribution is not None
    assert contradiction.attribution.cause == "unknown"
    assert contradiction.attribution.role == "qa"
    assert "no base observation" in contradiction.attribution.observation


def test_transition_at_another_head_is_not_attributed():
    checks = (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False))
    stale_run = transition_run(head=OLD_HEAD, base_checks=lane_checks("verified", "Reconnect preserved scanned count"))
    row = report(replace(promise(checks), transitions=(stale_run,)), now=NOW)

    assert row.verification == "failed"
    assert row.contradictions == (
        Contradiction(
            kind="transition",
            outcome_id="offline-sync",
            proof_id="sync",
            owner_id="syncer",
            from_step="",
            to_step="",
            head=HEAD,
            base_head=None,
            attribution=None,
            finding=None,
        ),
    )


def test_conflict_verdict_without_transition_run_still_emits_contradiction():
    checks = (
        check("scan-count", SCAN),
        check("offline-sync", SYNC, passed=True),
        check("offline-sync", SYNC, passed=False),
    )
    row = report(promise(checks), now=NOW)

    assert row.verification == "failed"
    assert statuses(row)["offline-sync"] == ("satisfied", "conflict")
    assert row.obligations[1].reasons == ("conflict",)
    assert row.contradictions == (
        Contradiction(
            kind="transition",
            outcome_id="offline-sync",
            proof_id="sync",
            owner_id="syncer",
            from_step="",
            to_step="",
            head=HEAD,
            base_head=None,
            attribution=None,
            finding=None,
        ),
    )


def test_failed_transition_stays_visible_while_owner_is_pending():
    checks = (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False))
    row = report(promise(checks, merged=("scanner",)), now=NOW)

    assert row.verification == "pending"
    assert row.obligations[1].reasons == ("failed", "pending")
    assert (row.verified_obligations, len(row.obligations)) == (1, 2)
    assert [(c.kind, c.proof_id) for c in row.contradictions] == [("transition", "sync")]


def test_transition_for_unknown_obligation_raises():
    bad_outcome = transition_run(outcome_id="no-such-outcome")
    bad_proof = transition_run(proof_id="no-such-proof")

    with pytest.raises(ValueError, match="unknown obligation"):
        report(replace(promise(passing_checks()), transitions=(bad_outcome,)), now=NOW)
    with pytest.raises(ValueError, match="unknown obligation"):
        report(replace(promise(passing_checks()), transitions=(bad_proof,)), now=NOW)


@pytest.mark.parametrize(
    ("recheck_outcomes", "expected_status"),
    [
        ((False,), "reproduced"),
        ((True, False), "conflict"),
    ],
    ids=["reproduced", "conflict"],
)
def test_reproduced_material_deferred_finding_prevents_verified(recheck_outcomes, expected_status):
    found = deferred_finding()
    exp = finding_exposure()
    rechecks = tuple(
        finding_recheck(exp, event_id=f"recheck-{idx}", passed=passed)
        for idx, passed in enumerate(recheck_outcomes, start=1)
    )
    item = replace(
        promise(passing_checks()),
        project_id=PROJECT,
        findings=(found,),
        exposures=(exp,),
        rechecks=rechecks,
    )

    row = report(item, now=NOW)

    assert row.verification == "failed"
    assert statuses(row) == {
        "scan-count": ("satisfied", "satisfied"),
        "offline-sync": ("satisfied", "satisfied"),
    }
    (contradiction,) = row.contradictions
    assert contradiction.kind == "deferred-finding"
    assert contradiction.outcome_id == "offline-sync"
    assert contradiction.proof_id == "sync"
    assert contradiction.owner_id == "syncer"
    assert contradiction.head == HEAD
    assert contradiction.base_head is None
    assert contradiction.attribution is None
    assert contradiction.finding is not None
    assert contradiction.finding.status == expected_status


def test_deferred_finding_contradiction_stays_listed_while_pending_keeps_precedence():
    found = deferred_finding()
    exp = finding_exposure()
    item = replace(
        promise(passing_checks(), merged=("scanner",)),
        project_id=PROJECT,
        findings=(found,),
        exposures=(exp,),
        rechecks=(finding_recheck(exp, passed=False),),
    )

    row = report(item, now=NOW)

    assert row.verification == "pending"
    assert len(row.contradictions) == 1
    assert row.contradictions[0].kind == "deferred-finding"


def test_expired_recheck_receipt_does_not_count_as_reproduced():
    found = deferred_finding()
    exp = finding_exposure()
    item = replace(
        promise(passing_checks()),
        project_id=PROJECT,
        findings=(found,),
        exposures=(exp,),
        rechecks=(finding_recheck(exp, passed=False, expires_at=NOW),),
    )

    row = report(item, now=NOW)

    assert row.verification == "verified"
    assert row.contradictions == ()


@pytest.mark.parametrize(
    ("kind", "exposures"),
    [
        ("polish", (finding_exposure(),)),
        ("material", ()),
    ],
    ids=["polish-advisory", "unexposed-deferred"],
)
def test_polish_or_unexposed_finding_does_not_block(kind, exposures):
    found = deferred_finding(kind=kind)
    rechecks = tuple(finding_recheck(exp, passed=False) for exp in exposures)
    item = replace(
        promise(passing_checks()),
        project_id=PROJECT,
        findings=(found,),
        exposures=exposures,
        rechecks=rechecks,
    )

    row = report(item, now=NOW)

    assert row.verification == "verified"
    assert row.contradictions == ()


def test_contradictions_sort_by_kind_outcome_and_proof():
    found = deferred_finding(outcome_id="offline-sync", owner_id="syncer", proof_id="sync")
    exp = finding_exposure()
    checks = (check("scan-count", SCAN, passed=False), check("offline-sync", SYNC, passed=False))
    item = replace(
        promise(checks),
        project_id=PROJECT,
        findings=(found,),
        exposures=(exp,),
        rechecks=(finding_recheck(exp, passed=False),),
    )

    row = report(item, now=NOW)

    assert [(c.kind, c.outcome_id, c.proof_id) for c in row.contradictions] == [
        ("deferred-finding", "offline-sync", "sync"),
        ("transition", "offline-sync", "sync"),
        ("transition", "scan-count", "scan"),
    ]


def test_foreign_initiative_early_return_skips_findings_and_transitions():
    found = deferred_finding()
    exp = finding_exposure()
    foreign = replace(
        promise(passing_checks()),
        initiative_id="other-initiative",
        project_id="wrong-project",
        transitions=(transition_run(outcome_id="unknown-outcome"),),
        findings=(found,),
        exposures=(exp,),
        rechecks=(finding_recheck(exp, passed=False),),
        dependencies=(Dependency("unknown-outcome", "sync-api"),),
        dependency_runs=(DependencyRun("unknown-outcome", "other-api", HEAD, True),),
    )

    row = report(foreign, now=NOW)

    assert row.verification == "missing_proof"
    assert row.contradictions == ()


def test_dependency_for_unknown_outcome_or_undeclared_run_raises():
    cases = [
        ((Dependency("no-such-outcome", "sync-api"),), (), "unknown outcome"),
        ((Dependency("offline-sync", ""),), (), "name"),
        ((SYNC_API,), (DependencyRun("offline-sync", "other-api", HEAD, True),), "undeclared"),
        ((SYNC_API,), (DependencyRun("scan-count", "sync-api", HEAD, True),), "undeclared"),
        ((), (sync_api_run(live=True),), "undeclared"),
    ]
    for dependencies, runs, match in cases:
        with pytest.raises(ValueError, match=match):
            report(promise(passing_checks(), dependencies=dependencies, dependency_runs=runs), now=NOW)


def test_receipt_prose_never_infers_or_clears_a_dependency_gap():
    live_prose = (
        check("scan-count", SCAN),
        check("offline-sync", SYNC, environment="live", claim="Ran against the live sync-api."),
    )
    mocked_prose = (
        check("scan-count", SCAN),
        check("offline-sync", SYNC, environment="mocked", claim="Ran against a mocked sync-api."),
    )
    dependencies = (SYNC_API, Dependency("offline-sync", "push-service"))

    declared = report(
        promise(live_prose, dependencies=dependencies, dependency_runs=(sync_api_run(live=False),)), now=NOW
    )
    undeclared = report(promise(mocked_prose), now=NOW)

    assert declared.verification == "missing_proof"
    assert {o.outcome_id: o.reasons for o in declared.obligations} == {
        "scan-count": (),
        "offline-sync": ("mocked-dependency", "unobserved-dependency"),
    }
    assert undeclared.verification == "verified"
    assert all(o.reasons == () for o in undeclared.obligations)


def test_dependency_gap_keeps_failed_and_pending_precedence_and_needs_a_head():
    mocked = {"dependencies": (SYNC_API,), "dependency_runs": (sync_api_run(live=False),)}
    failing = (check("scan-count", SCAN), check("offline-sync", SYNC, passed=False))

    failed = report(promise(failing, **mocked), now=NOW)
    pending = report(promise(passing_checks(), merged=("scanner",), **mocked), now=NOW)
    headless = report(promise(passing_checks(), head=None, **mocked), now=NOW)

    assert failed.verification == "failed"
    assert failed.obligations[1].reasons == ("failed", "mocked-dependency")
    assert pending.verification == "pending"
    assert pending.obligations[1].reasons == ("mocked-dependency", "pending")
    assert headless.verification == "missing_proof"
    assert headless.obligations[1].reasons == ("missing", "unobserved", "unobserved-dependency")
