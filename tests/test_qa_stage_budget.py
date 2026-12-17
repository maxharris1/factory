from __future__ import annotations

import dataclasses
import random

import pytest

from lib.qa_lane_progress import Attempt, Milestone
from lib.qa_stage_budget import (
    BudgetQuery,
    PolicyError,
    TransitionRecord,
    Transition,
    check,
    decide,
    parse_policy,
    report_json,
)

PROJECT = "acme/private-repo"
CHECKOUT = Transition(Milestone.CHECKOUT_STARTED, Milestone.CHECKOUT_DONE)
SCENARIOS = Transition(Milestone.DOCTOR_PASSED, Milestone.CHECKPOINT)
CUTOFF = 1000.0


def entry(provider="claude-cloud", stage=("CHECKOUT_STARTED", "CHECKOUT_DONE"), **budget):
    return {
        "project": PROJECT,
        "provider": provider,
        "stage": list(stage),
        "lane_role": "head",
        "stratum": "first",
        **budget,
    }


def policy(*entries, version=1):
    return parse_policy({"name": "qa-stage-budgets", "version": version, "entries": list(entries)})


def query(runner="claude-cloud", stage=CHECKOUT, attempt=1, lane="lane-secret-eval", **extra):
    return BudgetQuery(
        project=PROJECT,
        attempt=Attempt(lane, "run-secret-eval", attempt, runner),
        lane_role="head",
        stage=stage,
        cutoff=CUTOFF,
        **extra,
    )


def done(work, wait, *, runner="claude-cloud", start=100.0, visible=None, product="pass", run="run-secret-1"):
    return TransitionRecord(
        attempt=Attempt(work, run, 1, runner),
        project=PROJECT,
        lane_role="head",
        stage=CHECKOUT,
        status="completed",
        started_at=start,
        ended_at=start + wait,
        visible_at=start + wait if visible is None else visible,
        product=product,
    )


def censored(work, status, *, runner="claude-cloud", start=100.0, visible=500.0):
    return TransitionRecord(
        attempt=Attempt(work, "run-secret-1", 1, runner),
        project=PROJECT,
        lane_role="head",
        stage=CHECKOUT,
        status=status,
        started_at=start,
        visible_at=visible,
    )


HISTORY = {"percentile": 0.8, "min_support": 4, "min_coverage": 0.8}


# ac-1: frozen, versioned policy; exact match or explicit abstention


def test_fixed_entry_returns_seconds_source_and_reason_for_exact_key():
    decision = decide(policy(entry(fixed_seconds=120)), query())
    assert (decision.seconds, decision.source, decision.reason, decision.experimental) == (120.0, "fixed", "fixed", False)
    assert decision.support is None


@pytest.mark.parametrize(
    "changed",
    [
        {"runner": "cursor-cloud"},
        {"stage": SCENARIOS},
        {"attempt": 2},
    ],
)
def test_no_cross_provider_stage_or_stratum_default(changed):
    decision = decide(policy(entry(fixed_seconds=120)), query(**changed))
    assert decision.abstained and decision.reason == "no-entry"


def test_other_project_and_lane_role_abstain():
    pol = policy(entry(fixed_seconds=120))
    other_project = dataclasses.replace(query(), project="acme/other")
    other_role = dataclasses.replace(query(), lane_role="regression")
    assert decide(pol, other_project).reason == "no-entry"
    assert decide(pol, other_role).reason == "no-entry"


def test_retry_stratum_matches_only_retry_entry():
    pol = policy(entry(fixed_seconds=120), {**entry(fixed_seconds=300), "stratum": "retry"})
    assert decide(pol, query(attempt=1)).seconds == 120.0
    assert decide(pol, query(attempt=3)).seconds == 300.0


def test_scope_and_profile_splits_stay_exact():
    pol = policy(
        entry(fixed_seconds=100, scope="smoke", profile="desktop"),
        entry(fixed_seconds=600, scope="full", profile="desktop"),
    )
    assert decide(pol, query(scope="smoke", profile="desktop")).seconds == 100.0
    assert decide(pol, query(scope="full", profile="desktop")).seconds == 600.0
    assert decide(pol, query(profile="desktop")).reason == "scope-missing"
    assert decide(pol, query(scope="smoke")).reason == "profile-missing"
    assert decide(pol, query(scope="other", profile="desktop")).reason == "no-entry"
    assert decide(pol, query(scope="smoke", profile="mobile")).reason == "no-entry"


def test_unsplit_entry_applies_whatever_the_scope():
    pol = policy(entry(fixed_seconds=120))
    assert decide(pol, query(scope="smoke")).seconds == 120.0
    assert decide(pol, query()).seconds == 120.0


@pytest.mark.parametrize(
    "entries",
    [
        [entry(fixed_seconds=0)],
        [entry(fixed_seconds=-5)],
        [entry(fixed_seconds=float("nan"))],
        [entry(fixed_seconds=float("inf"))],
        [entry(fixed_seconds=True)],
        [entry(fixed_seconds="120")],
        [entry(shadow_seconds=float("-inf"))],
        [entry(provider="*", fixed_seconds=120)],
        [entry(provider="default", fixed_seconds=120)],
        [{**entry(fixed_seconds=120), "project": ""}],
        [{k: v for k, v in entry(fixed_seconds=120).items() if k != "provider"}],
        [{**entry(fixed_seconds=120), "lane_role": "any"}],
        [{**entry(fixed_seconds=120), "stratum": None}],
        [entry(fixed_seconds=120), entry(fixed_seconds=200)],
        [entry(fixed_seconds=120), entry(fixed_seconds=120)],
        [entry(fixed_seconds=120), entry(fixed_seconds=200, scope="smoke")],
        [entry(fixed_seconds=120, history=HISTORY)],
        [entry(fixed_seconds=120, shadow_seconds=60)],
        [entry()],
        [entry(history={**HISTORY, "percentile": 1.0})],
        [entry(history={**HISTORY, "percentile": 0})],
        [entry(history={**HISTORY, "percentile": float("nan")})],
        [entry(history={**HISTORY, "min_support": 0})],
        [entry(history={**HISTORY, "min_coverage": 1.5})],
        [entry(history={"percentile": 0.9})],
        [entry(stage=("CHECKOUT_DONE", "CHECKOUT_STARTED"), fixed_seconds=120)],
        [entry(stage=("CHECKOUT_STARTED", "NOPE"), fixed_seconds=120)],
        [{**entry(fixed_seconds=120), "fallback": "global"}],
    ],
)
def test_rejects_ambiguous_nonpositive_nonfinite_or_conflicting_entries(entries):
    with pytest.raises(PolicyError):
        policy(*entries)


@pytest.mark.parametrize("version", [0, -1, True, "1"])
def test_rejects_unversioned_policy(version):
    with pytest.raises(PolicyError):
        policy(entry(fixed_seconds=120), version=version)


def test_policy_is_frozen_and_identity_tracks_content():
    pol = policy(entry(fixed_seconds=120))
    with pytest.raises(dataclasses.FrozenInstanceError):
        pol.version = 2
    assert pol.digest == policy(entry(fixed_seconds=120)).digest
    assert pol.digest != policy(entry(fixed_seconds=120), version=2).digest
    assert pol.digest != policy(entry(fixed_seconds=121)).digest


# ac-2: history-based entries


def history_records():
    return [
        done("lane-a", 30),
        done("lane-b", 50, product="fail"),
        done("lane-c", 40),
        done("lane-d", 90, product="fail"),
        done("lane-e", 60),
        done("lane-a", 75, start=110.0, visible=400.0),
    ]


def test_history_percentile_matches_hand_calculation():
    # Units: lane-a 30 (earliest visible of two), lane-b 50, lane-c 40, lane-d 90, lane-e 60.
    # Sorted 30 40 50 60 90; nearest rank ceil(0.8 * 5) = 4 -> 60.
    decision = decide(policy(entry(history=HISTORY)), query(), history_records())
    assert (decision.seconds, decision.source, decision.reason) == (60.0, "history", "history-percentile")
    support = decision.support
    assert (support.units, support.completed, support.grouped_records) == (5, 5, 1)
    assert (support.passes, support.product_failures) == (3, 2)


def test_product_failures_count_as_completed_transitions():
    passes = [dataclasses.replace(r, product="pass") for r in history_records()]
    decision = decide(policy(entry(history=HISTORY)), query(), passes)
    assert decision.seconds == 60.0
    assert (decision.support.completed, decision.support.passes, decision.support.product_failures) == (5, 5, 0)


def test_min_support_counts_independent_work_not_repeated_observations():
    records = [done("lane-a", 30), done("lane-a", 31), done("lane-a", 32), done("lane-b", 40)]
    decision = decide(policy(entry(history=HISTORY)), query(), records)
    assert decision.abstained and decision.reason == "insufficient-support"
    assert (decision.support.completed, decision.support.grouped_records) == (2, 2)


def test_completion_visible_only_after_cutoff_counts_as_open():
    # The lane-f wait ends at 950 but is visible at 1005: at the cutoff it was still open.
    # Units 6, completed 5, coverage 5/6 >= 0.8, rank ceil(0.8 * 6) = 5 -> 90 (not 60).
    records = history_records() + [done("lane-f", 50, start=900.0, visible=1005.0)]
    decision = decide(policy(entry(history=HISTORY)), query(), records)
    assert decision.seconds == 90.0
    assert (decision.support.units, decision.support.open) == (6, 1)


def test_held_out_outcomes_cannot_change_the_budget():
    pol = policy(entry(history=HISTORY))
    baseline = report_json(decide(pol, query(), history_records()).report())
    for evaluated_wait, late_wait, late_status in ((1.0, 1.0, "completed"), (5000.0, 9000.0, "timed-out")):
        held_out = [
            done("lane-secret-eval", evaluated_wait, run="run-secret-eval"),
            done("lane-late", late_wait, start=CUTOFF + 1),
            censored("lane-late-2", late_status, start=CUTOFF + 5, visible=CUTOFF + 6)
            if late_status != "completed"
            else done("lane-late-2", late_wait, start=CUTOFF + 5),
        ]
        assert report_json(decide(pol, query(), history_records() + held_out).report()) == baseline


# ac-3: censoring and coverage


def tail(*statuses):
    return [done(f"lane-{i}", wait) for i, wait in enumerate(range(10, 80, 10))] + [
        censored(f"lane-c{i}", status) for i, status in enumerate(statuses)
    ]


def test_censored_tail_makes_percentile_unidentifiable():
    # 7 completed (10..70) + 3 censored = 10 units; rank ceil(0.9 * 10) = 9 > 7 completed.
    # Fitting survivors only would have returned 70.
    rule = {"percentile": 0.9, "min_support": 5, "min_coverage": 0.6}
    decision = decide(policy(entry(history=rule)), query(), tail("timed-out", "interrupted", "open"))
    assert decision.abstained and decision.reason == "percentile-unidentifiable"
    s = decision.support
    assert (s.units, s.completed, s.timed_out, s.interrupted, s.open, s.missing) == (10, 7, 1, 1, 1, 0)


def test_censored_units_stay_in_the_rank():
    # 9 completed (10..90) + 1 timed-out; rank ceil(0.75 * 10) = 8 -> 80. Survivors only: ceil(0.75 * 9) = 7 -> 70.
    records = [done(f"lane-{w}", w) for w in range(10, 100, 10)] + [censored("lane-t", "timed-out")]
    rule = {"percentile": 0.75, "min_support": 5, "min_coverage": 0.8}
    assert decide(policy(entry(history=rule)), query(), records).seconds == 80.0


def test_missing_observations_lower_coverage_and_abstain():
    rule = {"percentile": 0.5, "min_support": 5, "min_coverage": 0.8}
    decision = decide(policy(entry(history=rule)), query(), tail("missing", "missing", "missing", "missing"))
    assert decision.abstained and decision.reason == "inadequate-coverage"
    assert (decision.support.missing, decision.support.completed, decision.support.units) == (4, 7, 11)


def test_sparse_new_provider_falls_back_to_experimental_shadow_without_borrowing():
    rule = {"percentile": 0.9, "min_support": 5, "min_coverage": 0.8}
    pol = policy(
        entry(history=rule),
        entry(provider="cursor-cloud", history=rule, shadow_seconds=240),
    )
    records = tail() + [done("lane-x", 500, runner="cursor-cloud"), done("lane-y", 700, runner="cursor-cloud")]
    decision = decide(pol, query(runner="cursor-cloud"), records)
    assert (decision.seconds, decision.source, decision.experimental) == (240.0, "shadow", True)
    assert decision.history_reason == "insufficient-support"
    assert (decision.support.units, decision.support.completed) == (2, 2)


def test_shadow_budget_is_usable_without_any_history():
    decision = decide(policy(entry(provider="cursor-cloud", shadow_seconds=240)), query(runner="cursor-cloud"))
    assert (decision.seconds, decision.source, decision.reason, decision.experimental) == (240.0, "shadow", "shadow", True)
    assert decision.report()["experimental"] is True


def test_history_without_records_abstains():
    decision = decide(policy(entry(history=HISTORY)), query())
    assert decision.abstained and decision.reason == "no-history"


def test_records_reject_completion_without_order_or_open_with_end():
    with pytest.raises(ValueError):
        done("lane-a", 30, visible=110.0)
    with pytest.raises(ValueError):
        dataclasses.replace(censored("lane-a", "open"), ended_at=200.0)
    with pytest.raises(ValueError):
        done("lane-a", float("nan"))


# ac-4: use against a stage age and the hard lane deadline


def use_policy():
    return policy(
        entry(fixed_seconds=120),
        entry(stage=("DOCTOR_PASSED", "CHECKPOINT"), fixed_seconds=900),
        entry(provider="cursor-cloud", fixed_seconds=400),
    )


def test_same_age_gives_different_decisions_per_stage_and_provider():
    pol = use_policy()
    cases = {
        ("claude-cloud", CHECKOUT): ("over-budget", 320.0, 1480.0),
        ("claude-cloud", SCENARIOS): ("within-budget", 1100.0, 700.0),
        ("cursor-cloud", CHECKOUT): ("within-budget", 600.0, 1200.0),
        ("cursor-cloud", SCENARIOS): ("abstained", None, None),
    }
    for (runner, stage), expected in cases.items():
        result = check(decide(pol, query(runner=runner, stage=stage)), stage_age=300, lane_age=500, deadline=1800)
        assert (result.state, result.fires_at, result.warning_window) == expected
        assert result.deadline == 1800


def test_budget_that_cannot_fire_before_deadline_has_no_warning_window():
    decision = decide(use_policy(), query(stage=SCENARIOS))
    result = check(decision, stage_age=300, lane_age=500, deadline=1000)
    assert (result.state, result.fires_at, result.warning_window, result.deadline) == (
        "no-warning-window", 1100.0, None, 1000,
    )


def test_past_deadline_keeps_the_deadline():
    result = check(decide(use_policy(), query()), stage_age=10, lane_age=1800, deadline=1800)
    assert (result.state, result.deadline, result.warning_window) == ("past-deadline", 1800, None)


def test_report_is_deterministic_redacted_and_freezes_policy_and_assumptions():
    pol = policy(entry(history=HISTORY))
    records = history_records()
    first = report_json(check(decide(pol, query(), records), stage_age=30, lane_age=200, deadline=1800).report())
    random.Random(7).shuffle(records)
    second = report_json(check(decide(pol, query(), records), stage_age=30, lane_age=200, deadline=1800).report())
    assert first == second
    for secret in ("lane-", "run-secret", PROJECT, "acme"):
        assert secret not in first
    report = decide(pol, query(), records).report()
    assert report["policy"] == {"name": "qa-stage-budgets", "version": 1, "digest": pol.digest}
    assert report["assumptions"]["percentile"] == "4/5"
    assert report["assumptions"]["min_support"] == 4
    assert report["assumptions"]["cutoff"] == CUTOFF
    assert report["stage"] == "CHECKOUT_STARTED>CHECKOUT_DONE"
