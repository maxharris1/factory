from dataclasses import replace

import pytest

from lib import initiative_acceptance, post_ship
from lib.evidence.receipt import EvidenceReceipt, Verification
from lib.initiative_requirements import Initiative, Outcome, ProofMethod, Slice
from lib.verified_delivery import AcceptanceSpec, HumanIntervention, ReleaseObservation, evaluate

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

    def outcome(records, cutoff=late, source_row=row):
        (unit,) = evaluate([source_row], acceptance=specs, post_ship_records=records, cutoff=cutoff).units
        return unit.outcome, unit.production

    escape = post_ship.Outcome((PROJECT, "order-flow"), MERGE + 3600, True, False, False)
    clean = post_ship.Outcome((PROJECT, "order-flow"), CUTOFF, False, False, False)
    assert outcome([]) == ("verified", "unknown")
    assert outcome([escape]) == ("failed", "escaped")
    assert outcome([escape, clean]) == ("failed", "escaped")
    assert outcome([clean, escape]) == ("failed", "escaped")
    assert outcome([escape._replace(settled_at=MERGE + 1)]) == ("failed", "escaped")
    assert outcome([escape._replace(settled_at=CUTOFF)]) == ("failed", "escaped")
    assert outcome([escape._replace(settled_at=MERGE - 1)], cutoff=CUTOFF) == ("verified", "unknown")
    assert outcome([escape._replace(settled_at=MERGE)], cutoff=CUTOFF) == ("verified", "unknown")
    assert outcome([post_ship.Outcome((PROJECT, "order-flow"), MERGE, False, True, False)], cutoff=CUTOFF) == (
        "verified",
        "unknown",
    )
    assert outcome([escape._replace(settled_at=CUTOFF + 1)]) == ("verified", "unknown")
    assert outcome([escape._replace(settled_at=CUTOFF + 1)], source_row={**row, "post_ship_source": None}) == (
        "missing_proof",
        "unknown",
    )
    assert outcome([escape._replace(key=(PROJECT, "other"))]) == ("verified", "unknown")
    assert outcome([escape._replace(key=("acme/other", "order-flow"))]) == ("verified", "unknown")
    unconfirmed = post_ship.Outcome((PROJECT, "order-flow"), CUTOFF, False, False, False, True)
    assert outcome([unconfirmed]) == ("missing_proof", "unknown")


def test_ac2_escape_cannot_mark_partially_merged_initiative_as_merged():
    one_slice = attempt("cart", "merged", 2, initiative_id="checkout")
    partial_spec = replace(acceptance("checkout", "cart", "billing"), merged_slices=("slice-cart",))
    no_head_spec = replace(partial_spec, integrated_head=None, checks=())
    cases = (
        ([one_slice], (), [ReleaseObservation(PROJECT, "cart", "escaped", MERGE + 3600)]),
        ([one_slice], (), [ReleaseObservation(PROJECT, "checkout", "escaped", MERGE + 3600)]),
        ([one_slice], (), [ReleaseObservation(PROJECT, "initiative:checkout", "escaped", MERGE + 3600)]),
        ([one_slice], [post_ship.Outcome((PROJECT, "cart"), MERGE + 3600, True, False, False)], ()),
        ([one_slice], [post_ship.Outcome((PROJECT, "cart"), MERGE + 3600, False, True, False)], ()),
        ([{**one_slice, "post_ship_source": "revert"}], (), ()),
        ([{**one_slice, "post_ship_source": "regression-fix"}], (), ()),
    )
    for spec in (partial_spec, no_head_spec):
        specs = {(PROJECT, "initiative:checkout"): spec}
        for rows, records, observations in cases:
            report = evaluate(
                rows,
                acceptance=specs,
                post_ship_records=records,
                release_observations=observations,
                cutoff=CUTOFF,
            )
            (unit,) = report.units
            assert (unit.merged, unit.outcome, unit.production) == (False, "pending", None)
            assert (report.counts.assigned, report.counts.merged, report.counts.pending, report.counts.failed) == (
                1,
                0,
                1,
                0,
            )

    parent_slice = attempt("cart", "merged", 2, initiative_id=None, parent_id="checkout")
    parent_report = evaluate(
        [parent_slice],
        acceptance={(PROJECT, f"parent:{PROJECT}:checkout"): partial_spec},
        release_observations=[ReleaseObservation(PROJECT, "cart", "escaped", MERGE + 3600)],
        cutoff=CUTOFF,
    )
    (parent_unit,) = parent_report.units
    assert (parent_unit.merged, parent_unit.outcome, parent_unit.production) == (False, "pending", None)
    assert parent_report.counts.merged == 0

    full_no_head = replace(acceptance("checkout", "cart", "billing"), integrated_head=None, checks=())
    both_slices = [one_slice, attempt("billing", "merged", 3, initiative_id="checkout")]
    escaped_merged = evaluate(
        both_slices,
        acceptance={(PROJECT, "initiative:checkout"): full_no_head},
        release_observations=[ReleaseObservation(PROJECT, "cart", "escaped", MERGE + 3600)],
        cutoff=CUTOFF,
    )
    (merged_unit,) = escaped_merged.units
    assert (merged_unit.merged, merged_unit.outcome, merged_unit.production) == (True, "failed", "escaped")
    assert escaped_merged.counts.merged == 1


def test_ac2_unobserved_production_stays_unknown():
    row = attempt("order-flow", "merged", 1)
    specs = {(PROJECT, "initiative:order-flow"): acceptance("order-flow", "order-flow")}
    (verified,) = evaluate([row], acceptance=specs, cutoff=CUTOFF).units
    assert (verified.merged, verified.outcome, verified.production) == (True, "verified", "unknown")
    clean = post_ship.Outcome((PROJECT, "order-flow"), CUTOFF, False, False, False)
    (post_ship_only,) = evaluate(
        [{**row, "post_ship_source": None}], acceptance=specs, post_ship_records=[clean], cutoff=CUTOFF
    ).units
    assert (post_ship_only.merged, post_ship_only.outcome, post_ship_only.production) == (True, "verified", "unknown")
    for unobserved in (
        {**row, "post_ship_source": None},
        {**row, "post_ship_source": "missing"},
        {**row, "shipped_at": None},
    ):
        (unit,) = evaluate([unobserved], acceptance=specs, cutoff=CUTOFF).units
        assert (unit.merged, unit.outcome, unit.production) == (True, "missing_proof", "unknown")
    (immature,) = evaluate([row], acceptance=specs, cutoff=CUTOFF - 1).units
    assert (immature.outcome, immature.production) == ("pending", "unknown")
    (observing,) = evaluate(
        [row],
        acceptance=specs,
        release_observations=[ReleaseObservation(PROJECT, "order-flow", "observing", CUTOFF - 1)],
        cutoff=CUTOFF - 1,
    ).units
    assert (observing.outcome, observing.production) == ("pending", "observing")
    (clean_prod,) = evaluate(
        [row],
        acceptance=specs,
        release_observations=[ReleaseObservation(PROJECT, "order-flow", "clean", CUTOFF, head=HEAD)],
        cutoff=CUTOFF,
    ).units
    assert (clean_prod.outcome, clean_prod.production) == ("verified", "clean")
    for ignored_obs, obs_cutoff in (
        (ReleaseObservation(PROJECT, "order-flow", "clean", MERGE), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "clean", CUTOFF + 1), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "clean", CUTOFF, confirmed=False), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "clean", CUTOFF, independent=False), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "clean", CUTOFF, relevant=False), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "clean", CUTOFF, head="c" * 40), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "escaped", MERGE), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "escaped", MERGE - 1), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "escaped", CUTOFF + 1, occurred_at=CUTOFF + 1), CUTOFF + 86400),
        (ReleaseObservation(PROJECT, "order-flow", "escaped", MERGE + 3600, confirmed=False), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "escaped", MERGE + 3600, independent=False), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "escaped", MERGE + 3600, relevant=False), CUTOFF),
        (ReleaseObservation(PROJECT, "order-flow", "escaped", MERGE + 3600, head="c" * 40), CUTOFF),
    ):
        (unit,) = evaluate([row], acceptance=specs, release_observations=[ignored_obs], cutoff=obs_cutoff).units
        assert (unit.outcome, unit.production) == ("verified", "unknown")
    (prod_escaped,) = evaluate(
        [row],
        acceptance=specs,
        release_observations=[
            ReleaseObservation(PROJECT, "order-flow", "escaped", CUTOFF + 100, occurred_at=MERGE + 3600)
        ],
        cutoff=CUTOFF + 100,
    ).units
    assert (prod_escaped.outcome, prod_escaped.production) == ("failed", "escaped")
    (late_confirmed_before_cutoff,) = evaluate(
        [row],
        acceptance=specs,
        release_observations=[
            ReleaseObservation(PROJECT, "order-flow", "escaped", CUTOFF + 100, occurred_at=MERGE + 3600)
        ],
        cutoff=CUTOFF,
    ).units
    assert (late_confirmed_before_cutoff.outcome, late_confirmed_before_cutoff.production) == ("verified", "unknown")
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
    future_obs = [
        ReleaseObservation(PROJECT, "cart", "clean", cutoff + 1),
        ReleaseObservation(PROJECT, "billing", "clean", cutoff + 1),
        ReleaseObservation(PROJECT, "checkout", "escaped", cutoff + 1, occurred_at=MERGE + 3600),
    ]
    assert (
        evaluate(
            (*frozen_rows, *future),
            acceptance=specs,
            post_ship_records=escapes,
            release_observations=future_obs,
            cutoff=cutoff,
        )
        == prior
    )

    partial_obs = evaluate(
        frozen_rows,
        acceptance=specs,
        release_observations=[ReleaseObservation(PROJECT, "cart", "clean", CUTOFF)],
        cutoff=CUTOFF,
    )
    checkout_partial = {u.allocation_key: u for u in partial_obs.units}["initiative:checkout"]
    assert (checkout_partial.outcome, checkout_partial.production) == ("verified", "unknown")
    full_obs = evaluate(
        frozen_rows,
        acceptance=specs,
        release_observations=[
            ReleaseObservation(PROJECT, "cart", "clean", CUTOFF),
            ReleaseObservation(PROJECT, "billing", "clean", CUTOFF),
        ],
        cutoff=CUTOFF,
    )
    checkout_full = {u.allocation_key: u for u in full_obs.units}["initiative:checkout"]
    assert (checkout_full.outcome, checkout_full.production) == ("verified", "clean")

    row = {**attempt("order-flow", "merged", 1), "post_ship_source": None}
    order_specs = {(PROJECT, "initiative:order-flow"): acceptance("order-flow", "order-flow")}
    missing_prior = evaluate([row], acceptance=order_specs, cutoff=CUTOFF)
    assert (missing_prior.units[0].outcome, missing_prior.units[0].production) == ("missing_proof", "unknown")
    for future_record in (
        post_ship.Outcome((PROJECT, "order-flow"), CUTOFF + 1, True, True, False),
        post_ship.Outcome((PROJECT, "order-flow"), CUTOFF + 1, False, False, False),
        post_ship.Outcome((PROJECT, "order-flow"), CUTOFF + 1, False, False, False, True),
    ):
        assert evaluate([row], acceptance=order_specs, post_ship_records=[future_record], cutoff=CUTOFF) == missing_prior

    clean_row = attempt("order-flow", "merged", 1)
    boundary_escape = post_ship.Outcome((PROJECT, "order-flow"), CUTOFF, True, False, False)
    escaped_prior = evaluate([clean_row], acceptance=order_specs, post_ship_records=[boundary_escape], cutoff=CUTOFF)
    assert (escaped_prior.units[0].outcome, escaped_prior.units[0].production) == ("failed", "escaped")
    future_row = attempt("order-flow", "merged", 2, attempt=2, at=CUTOFF + 1, shipped_at=MERGE - 10)
    assert (
        evaluate([clean_row, future_row], acceptance=order_specs, post_ship_records=[boundary_escape], cutoff=CUTOFF)
        == escaped_prior
    )


def test_ac3_reconciles_all_assigned_work_per_verified_result(frozen_rows):
    rows = [
        {**row, "tokens": 10 * row["cost_usd"], "wall_seconds": 20, "active_seconds": 5, "events_observed": True}
        for row in frozen_rows
    ]
    rows.append(attempt("outside", "merged", 99, assigned_route=None, tokens=100, wall_seconds=99))
    specs = {
        (PROJECT, "initiative:checkout"): acceptance("checkout", "cart", "billing"),
        (PROJECT, "initiative:unproven"): acceptance("unproven", "unproven"),
    }
    events = [
        dict(repo=PROJECT, ticket=ticket, actor="human", kind="decision", subject="review", at=CUTOFF, minutes=minutes)
        for ticket, minutes in (("cart", 1.5), ("billing", 2), ("aborted", 4), ("open", 0))
    ]
    events += [
        events[0],
        dict(events[0], actor="bot", kind="wake", subject="escalated:review", minutes=None),
        dict(events[0], actor="bot", kind="answer", subject="automated", minutes=None),
    ]
    report = evaluate(rows, acceptance=specs, cutoff=CUTOFF, events=events)
    assert report.counts.verified == 2
    assert report.reconciliation.reconciled
    assert report.reconciliation.route.reconciled
    assert report == evaluate(reversed(rows), acceptance=specs, cutoff=CUTOFF, events=reversed(events))
    checkout = next(u for u in report.units if u.allocation_key == "initiative:checkout")
    assert (checkout.human_interventions, checkout.escalations, checkout.human_minutes) == (2, 1, 3.5)
    assert (checkout.elapsed_seconds, checkout.active_seconds, checkout.tokens, checkout.cost_usd) == (60, 15, 60, 6)
    metrics = report.metrics
    for metric, total in (
        (metrics.human_interventions, 4),
        (metrics.escalations, 1),
        (metrics.human_minutes, 7.5),
        (metrics.elapsed_seconds, 140),
        (metrics.active_seconds, 35),
        (metrics.tokens, 280),
        (metrics.cost_usd, 28),
    ):
        assert (metric.observed, metric.expected, metric.missing, metric.coverage) == (5, 5, 0, 1)
        assert metric.known_total == metric.total == total
        assert metric.per_verified == total / 2
        assert metric.status == "measured"


def test_ac3_separates_escalations_from_measured_minutes_at_cutoff():
    rows = [attempt("order-flow", "merged", 1, events_observed=True)]
    specs = {(PROJECT, "initiative:order-flow"): acceptance("order-flow", "order-flow")}
    event = HumanIntervention(PROJECT, "order-flow", "decision", "human", "review", CUTOFF, is_escalation=True)

    def snapshot(*events):
        return evaluate(rows, cutoff=CUTOFF, acceptance=specs, events=events)

    report = snapshot(event)
    assert snapshot(event, replace(event, at=CUTOFF + 1, minutes=10)) == report
    assert report.metrics.escalations.per_verified == report.metrics.human_interventions.per_verified == 1
    minutes = report.metrics.human_minutes
    assert (minutes.observed, minutes.missing, minutes.coverage) == (0, 1, 0)
    assert minutes.known_total is minutes.total is minutes.per_verified is None
    assert minutes.status == "unavailable"
    assert snapshot().metrics.human_minutes.per_verified == 0
    assert snapshot(replace(event, minutes=0)).metrics.human_minutes.per_verified == 0
    unmatched = snapshot(replace(event, project="elsewhere/shop"))
    assert unmatched.reconciliation.route.events_unmatched == 1
    assert not unmatched.reconciliation.reconciled
    with pytest.raises(ValueError, match="minutes"):
        snapshot(replace(event, minutes=-1))


def test_ac3_partial_observations_keep_known_usage_without_imputing_totals():
    rows = [
        attempt("order-flow", "merged", 1, tokens=5, active_seconds=2, wall_seconds=10, events_observed=True),
        attempt("retry", "failed", 2, tokens=10, active_seconds=4, events_observed=True),
        attempt("retry", "merged", None, attempt=2),
    ]
    specs = {(PROJECT, "initiative:order-flow"): acceptance("order-flow", "order-flow")}
    report = evaluate(rows, cutoff=CUTOFF, acceptance=specs)
    assert report.counts.verified == 1
    assert report.reconciliation.reconciled
    metrics = report.metrics
    for metric, known in (
        (metrics.human_interventions, 0),
        (metrics.escalations, 0),
        (metrics.human_minutes, 0),
        (metrics.elapsed_seconds, 10),
        (metrics.active_seconds, 6),
        (metrics.tokens, 15),
        (metrics.cost_usd, 3),
    ):
        assert (metric.observed, metric.expected, metric.missing, metric.coverage) == (1, 2, 1, 0.5)
        assert metric.known_total == known
        assert metric.total is metric.per_verified is None
        assert metric.status == "unavailable"
    assert report.known_cost_usd == 3
    assert report.total_cost_usd is None


def test_ac3_missing_observations_and_zero_denominators_are_unavailable():
    empty = evaluate([], cutoff=CUTOFF)
    unknown = evaluate([attempt("open", "running", None)], cutoff=CUTOFF)
    for report in (empty, unknown):
        for metric in vars(report.metrics).values():
            assert metric.known_total is metric.total is metric.per_verified is None
            assert metric.coverage == (0 if report.counts.assigned else None)
            assert metric.status == "unavailable"
        assert report.known_cost_usd is report.total_cost_usd is None

    row = attempt("aborted", "abandoned", 3, tokens=10, wall_seconds=8, active_seconds=4, events_observed=True)
    failed = evaluate([row], cutoff=CUTOFF)
    assert failed.counts.verified == 0
    assert failed.total_cost_usd == 3
    for metric in vars(failed.metrics).values():
        assert metric.coverage == 1
        assert metric.per_verified is None
        assert metric.status == "unavailable"


def test_ac3_replayed_interventions_and_incomplete_minutes():
    row = attempt("flow", "merged", 0)
    specs = {(PROJECT, "initiative:flow"): acceptance("flow", "flow")}
    first = HumanIntervention(PROJECT, "flow", "decision", "human", "review", MERGE, minutes=2, event_id="first")
    second = replace(first, at=CUTOFF, minutes=3, event_id="second")

    def snapshot(*events):
        return evaluate([row], cutoff=CUTOFF, acceptance=specs, events=events, events_observed=True)

    report = snapshot(first, first, second)
    assert report.reconciliation.reconciled
    assert report.metrics.human_interventions.per_verified == 2
    assert report.metrics.human_minutes.per_verified == 5
    assert report.metrics.cost_usd.per_verified == 0
    partial = snapshot(first, replace(second, minutes=None))
    assert partial.reconciliation.reconciled
    assert partial.metrics.human_interventions.per_verified == 2
    assert partial.metrics.human_minutes.known_total == 2
    assert partial.metrics.human_minutes.per_verified is None
    with pytest.raises(ValueError, match="conflicting"):
        snapshot(first, replace(first, minutes=3))


def test_ac3_elapsed_uses_wall_span_and_censors_unfinished_usage():
    row = attempt("flow", "merged", 1, started_at=MERGE - 60, finished_at=MERGE, active_seconds=10, tokens=30)
    specs = {(PROJECT, "initiative:flow"): acceptance("flow", "flow")}
    report = evaluate([row], cutoff=CUTOFF, acceptance=specs)
    assert report.metrics.elapsed_seconds.per_verified == 60
    assert report.metrics.active_seconds.per_verified == 10
    crossing = attempt(
        "running", "merged", 9, started_at=CUTOFF - 1, finished_at=CUTOFF + 1, tokens=500, active_seconds=2
    )
    censored = evaluate([row, crossing], cutoff=CUTOFF, acceptance=specs)
    assert censored.reconciliation.reconciled
    assert censored.counts.pending == 1
    for metric, known in (
        (censored.metrics.elapsed_seconds, 60),
        (censored.metrics.active_seconds, 10),
        (censored.metrics.cost_usd, 1),
        (censored.metrics.tokens, 30),
    ):
        assert metric.known_total == known
        assert metric.coverage == 0.5
        assert metric.per_verified is None


@pytest.mark.parametrize(
    "timing", [{"finished_at": CUTOFF + 1}, {"wall_seconds": 2}, {"updated_at": CUTOFF + 1}],
    ids=["finish", "wall", "update"],
)
@pytest.mark.parametrize("sibling", [False, True], ids=["retry", "sibling"])
def test_ac3_crossing_cutoff_preserves_live_attempt_coverage(timing, sibling):
    specs = {(PROJECT, "initiative:flow"): acceptance("flow", "flow")}
    flow = attempt("flow", "merged", 1, started_at=MERGE - 60, finished_at=MERGE, tokens=30, active_seconds=10)
    first = attempt(
        "cart", "merged" if sibling else "failed", 2, initiative_id="checkout",
        started_at=MERGE - 50, finished_at=MERGE, tokens=20, active_seconds=5,
    )
    live = attempt(
        "billing" if sibling else "cart", "running", None, initiative_id="checkout",
        attempt=1 if sibling else 2, started_at=CUTOFF - 1,
    )
    later = dict(live, status="merged", cost_usd=9, tokens=500, active_seconds=2, shipped_at=CUTOFF + 1, **timing)
    before = evaluate([flow, first, live], cutoff=CUTOFF, acceptance=specs)
    after = evaluate([flow, first, later], cutoff=CUTOFF, acceptance=specs)

    assert after.counts.verified == after.counts.pending == 1
    assert after.reconciliation.reconciled
    metrics = after.metrics
    for metric, known in ((metrics.cost_usd, 3), (metrics.tokens, 50), (metrics.active_seconds, 15)):
        assert metric.known_total == known
        assert metric.coverage == 0.5
        assert metric.total is metric.per_verified is None
        assert metric.status == "unavailable"
    assert after.reconciliation.route.source_distinct_attempts == 3
    assert after == before


def test_ac3_zero_usage_on_one_attempt_does_not_price_a_missing_retry():
    first = attempt("retry", "failed", 0, tokens=0, active_seconds=0)
    retry = attempt("retry", "merged", None, attempt=2)
    report = evaluate([first, retry], cutoff=CUTOFF)
    assert report.reconciliation.reconciled
    for metric in (report.metrics.tokens, report.metrics.active_seconds, report.metrics.cost_usd):
        assert metric.known_total == 0
        assert metric.total is metric.per_verified is None
        assert metric.missing == 1
