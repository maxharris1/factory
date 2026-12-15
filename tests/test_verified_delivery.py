from dataclasses import replace

import pytest

from lib import initiative_acceptance, post_ship
from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.initiative_requirements import Initiative, Outcome, ProofMethod, Slice
from lib.verified_delivery import AcceptanceSpec, evaluate

PROJECT = "acme/shop"
HEAD = "a" * 40
MERGE = 1_700_000_000
CUTOFF = MERGE + post_ship.OBSERVED_SECONDS
METHOD = ProofMethod("journey", "Place an order and open the receipt.")


def attempt(ticket, status, cost, *, attempt=1, **fields):
    row = {
        "project": PROJECT,
        "work_key": ticket,
        "initiative_id": ticket,
        "assigned_route": "codex",
        "attempt_id": f"{ticket}-{attempt}",
        "attempt": attempt,
        "at": MERGE - 100 + attempt,
        "status": status,
        "cost_usd": cost,
    }
    if status == "merged":
        row.update(shipped_at=MERGE, post_ship_source="clean-shipped", first_review_verdict="approve")
    return {**row, **fields}


def acceptance(name, *tickets, passed=True):
    slices = tuple(Slice(f"slice-{ticket}", ticket) for ticket in tickets)
    initiative = Initiative(
        name,
        1,
        slices,
        (Outcome("order", "Customers can view receipts.", "ac", slices[0].id, ("journey",)),),
        (METHOD,),
    )
    receipt = EvidenceReceipt(
        issue_key=initiative_acceptance.acceptance_key(initiative),
        intent_revision=initiative_acceptance.intent_revision(initiative),
        requirement_id="req-123456789abc",
        tested_head=HEAD,
        claim="Open receipt after checkout",
        observation="Receipt visible" if passed else "Receipt missing",
        environment="local",
        kind="test-result",
        object_key="evidence/checkout.txt",
        sha256="b" * 64,
        expires_at=None,
    )
    check = initiative_acceptance.Check("order", METHOD, (), HEAD, Verification("verified", receipt=receipt), passed)
    return AcceptanceSpec(initiative, HEAD, tuple(s.id for s in slices), checks=(check,))


@pytest.fixture
def frozen_rows():
    sibling = dict(parent_id="checkout", initiative_id="checkout", work_kind="sibling")
    retry = attempt("cart", "merged", 2, attempt=2, **sibling)
    return (
        attempt("cart", "failed", 1, **sibling),
        retry,
        retry,
        attempt("billing", "merged", 3, **sibling),
        attempt("unproven", "merged", 4),
        attempt("broken", "merged", 5),
        attempt("aborted", "abandoned", 6),
        attempt("open", "running", 7),
    )


def test_ac1_counts_original_assignments_and_every_attempt_once(frozen_rows):
    specs = {
        (PROJECT, "initiative:checkout"): acceptance("checkout", "cart", "billing"),
        (PROJECT, "initiative:broken"): acceptance("broken", "broken", passed=False),
    }
    report = evaluate(frozen_rows, acceptance=specs, cutoff=CUTOFF)
    assert report == evaluate(reversed(frozen_rows), acceptance=specs, cutoff=CUTOFF)
    units = {unit.allocation_key: unit for unit in report.units}
    checkout = units["initiative:checkout"]
    assert checkout.work_keys == ("billing", "cart")
    assert checkout.acceptance_run.head == HEAD
    assert checkout.distinct_attempts == 3
    assert checkout.cost_usd == 6
    assert report.total_cost_usd == 28
    assert {key: (unit.merged, unit.outcome) for key, unit in units.items()} == {
        "initiative:checkout": (True, "verified"),
        "initiative:unproven": (True, "missing_proof"),
        "initiative:broken": (True, "failed"),
        "initiative:aborted": (False, "failed"),
        "initiative:open": (False, "pending"),
    }
    counts = report.counts
    assert (counts.assigned, counts.merged, counts.merged_unverified) == (5, 3, 2)
    assert (counts.verified, counts.missing_proof, counts.failed, counts.pending) == (1, 1, 2, 1)
    assert report.verified_fraction == 1 / 5


def test_ac1_requires_original_intent_and_integrated_head():
    row = attempt("order-flow", "merged", 1)
    spec = acceptance("order-flow", "order-flow")
    (original,) = spec.initiative.outcomes
    edited = replace(original, text="The checkout page loads.")
    for invalid in (
        replace(spec, integrated_head="c" * 40),
        replace(spec, checks=()),
        replace(spec, initiative=replace(spec.initiative, outcomes=(edited,))),
        replace(spec, initiative=replace(spec.initiative, outcomes=())),
        acceptance("other", "other"),
    ):
        report = evaluate([row], acceptance={(PROJECT, "initiative:order-flow"): invalid}, cutoff=CUTOFF)
        assert report.counts.missing_proof == 1
        assert report.verified_fraction == 0


def test_ac1_observation_horizon_and_missing_report():
    row = attempt("order-flow", "merged", 1, finished_at=MERGE - 10)
    specs = {(PROJECT, "initiative:order-flow"): acceptance("order-flow", "order-flow")}
    before = evaluate([row], acceptance=specs, cutoff=MERGE - 1)
    assert (before.counts.merged, before.counts.pending) == (0, 1)
    assert before.total_cost_usd == 1
    later = {**row, "observed_seconds": post_ship.OBSERVED_SECONDS}
    immature = evaluate([later], acceptance=specs, cutoff=CUTOFF - 1)
    assert (immature.counts.merged, immature.counts.pending) == (1, 1)
    missing = evaluate([{**row, "post_ship_source": None}], acceptance=specs, cutoff=CUTOFF)
    assert (missing.counts.merged, missing.counts.missing_proof) == (1, 1)
    undated = evaluate([{**row, "shipped_at": None}], acceptance=specs, cutoff=CUTOFF)
    assert (undated.counts.merged, undated.counts.missing_proof) == (1, 1)
    clean = post_ship.Outcome((PROJECT, "order-flow"), CUTOFF, False, False, False)
    settled = evaluate([{**row, "post_ship_source": None}], acceptance=specs, post_ship_records=[clean], cutoff=CUTOFF)
    assert settled.verified_fraction == 1


def test_ac1_job_completion_and_partial_slices_are_not_a_merge():
    finished = attempt("build", "complete", 1)
    one_slice = attempt("cart", "merged", 2, initiative_id="checkout")
    spec = replace(acceptance("checkout", "cart", "billing"), merged_slices=("slice-cart",))
    report = evaluate([finished, one_slice], acceptance={(PROJECT, "initiative:checkout"): spec}, cutoff=CUTOFF)
    assert (report.counts.assigned, report.counts.merged, report.counts.pending) == (2, 0, 2)
    assert report.total_cost_usd == 3


def test_ac1_parent_assignment_includes_repair_cost_and_scopes_proof_by_project():
    merged = attempt("checkout", "merged", 1, initiative_id=None)
    repair = attempt("repair", "merged", 2, repair_of="checkout", work_kind="repair", initiative_id=None)
    other = {**merged, "project": "acme/other", "attempt_id": "other"}
    specs = {(PROJECT, f"parent:{PROJECT}:checkout"): acceptance("checkout", "checkout")}
    report = evaluate([merged, repair, other], acceptance=specs, cutoff=CUTOFF)
    assert (report.counts.assigned, report.counts.verified, report.counts.missing_proof) == (2, 1, 1)
    assert report.total_cost_usd == 4
    unrelated = {(PROJECT, f"parent:{PROJECT}:checkout"): acceptance("other", "other")}
    assert evaluate([merged], acceptance=unrelated, cutoff=CUTOFF).counts.missing_proof == 1


def test_ac1_excludes_unassigned_and_future_work_and_never_prices_missing_cost():
    excluded = (attempt("future", "running", 1, at=CUTOFF + 1), attempt("other", "merged", 2, assigned_route=None))
    empty = evaluate(excluded, cutoff=CUTOFF)
    assert empty.counts.assigned == 0
    assert empty.verified_fraction is None
    assert empty.total_cost_usd is None

    partial = {**attempt("partial", "running", 3), "cost_usd": None, "tokens_in": 200, "harness": "codex"}
    report = evaluate([*excluded, partial, attempt("aborted", "abandoned", 4)], cutoff=CUTOFF)
    assert report.counts.assigned == 2
    assert report.known_cost_usd == 4
    assert report.total_cost_usd is None


def receipt_check(spec, **receipt_fields):
    (check,) = spec.checks
    receipt = replace(check.verification.receipt, **receipt_fields)
    return replace(spec, checks=(replace(check, verification=Verification("verified", receipt=receipt)),))


def test_ac2_sibling_or_stale_receipt_cannot_certify_the_combined_change(frozen_rows):
    spec = acceptance("checkout", "cart", "billing")
    (check,) = spec.checks
    for invalid in (
        receipt_check(spec, issue_key="cart"),
        replace(spec, checks=(replace(check, head="c" * 40),)),
        receipt_check(spec, tested_head="c" * 40),
        receipt_check(spec, intent_revision="0" * 16),
        receipt_check(spec, expires_at=CUTOFF),
    ):
        report = evaluate(frozen_rows, acceptance={(PROJECT, "initiative:checkout"): invalid}, cutoff=CUTOFF)
        (checkout,) = [unit for unit in report.units if unit.allocation_key == "initiative:checkout"]
        assert checkout.outcome == "missing_proof"
    unexpired = receipt_check(spec, expires_at=CUTOFF + 1)
    report = evaluate(frozen_rows, acceptance={(PROJECT, "initiative:checkout"): unexpired}, cutoff=CUTOFF)
    assert report.counts.verified == 1


def test_ac2_confirmed_escape_rescinds_clean_delivery_only_inside_the_window():
    row = attempt("order-flow", "merged", 1)
    specs = {(PROJECT, "initiative:order-flow"): acceptance("order-flow", "order-flow")}
    late = CUTOFF + 86400

    def outcome(records, cutoff=late):
        (unit,) = evaluate([row], acceptance=specs, post_ship_records=records, cutoff=cutoff).units
        return unit.outcome, unit.production

    escape = post_ship.Outcome((PROJECT, "order-flow"), MERGE + 3600, True, False, False)
    assert outcome([]) == ("verified", "clean")
    assert outcome([escape]) == ("failed", "escaped")
    assert outcome([escape._replace(settled_at=CUTOFF)]) == ("failed", "escaped")
    assert outcome([escape._replace(settled_at=CUTOFF + 1)]) == ("verified", "clean")
    assert outcome([escape._replace(key=(PROJECT, "other"))]) == ("verified", "clean")
    assert outcome([escape._replace(key=("acme/other", "order-flow"))]) == ("verified", "clean")
    unconfirmed = post_ship.Outcome((PROJECT, "order-flow"), CUTOFF, False, False, False, True)
    assert outcome([unconfirmed]) == ("missing_proof", "unknown")


def test_ac2_unobserved_production_stays_unknown():
    row = attempt("order-flow", "merged", 1)
    specs = {(PROJECT, "initiative:order-flow"): acceptance("order-flow", "order-flow")}
    for unobserved in (
        {**row, "post_ship_source": None},
        {**row, "post_ship_source": "missing"},
        {**row, "shipped_at": None},
    ):
        (unit,) = evaluate([unobserved], acceptance=specs, cutoff=CUTOFF).units
        assert (unit.merged, unit.outcome, unit.production) == (True, "missing_proof", "unknown")
    (observing,) = evaluate([row], acceptance=specs, cutoff=CUTOFF - 1).units
    assert (observing.outcome, observing.production) == ("pending", "observing")
    (running,) = evaluate([attempt("open", "running", 1)], cutoff=CUTOFF).units
    assert running.production is None


def test_ac2_future_events_do_not_rewrite_a_prior_snapshot(frozen_rows):
    specs = {(PROJECT, "initiative:checkout"): acceptance("checkout", "cart", "billing")}
    cutoff = CUTOFF + 86400
    prior = evaluate(frozen_rows, acceptance=specs, cutoff=cutoff)
    future = (
        attempt("cart", "merged", 9, attempt=3, at=cutoff + 1, parent_id="checkout", initiative_id="checkout"),
        attempt("unproven", "merged", 9, attempt=2, at=cutoff + 1, shipped_at=cutoff + 1),
        attempt("later", "merged", 9, at=cutoff + 1),
    )
    escapes = [
        post_ship.Outcome((PROJECT, key), cutoff + 1, True, True, False) for key in ("cart", "billing", "unproven")
    ]
    assert evaluate((*frozen_rows, *future), acceptance=specs, post_ship_records=escapes, cutoff=cutoff) == prior
