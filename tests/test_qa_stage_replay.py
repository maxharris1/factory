from __future__ import annotations

import dataclasses
import json

import pytest

from lib.qa_lane_progress import Attempt, Milestone, ProviderState, ReadTally, StopReply
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_clock import Observation, StageKey
from lib.qa_stage_replay import HeldOutcome, ReplaySpec, promotion, reconcile, replay

M = Milestone
PROJECT = "Owner/Project"
T0 = 1_800_000_000.0
LANE = Attempt("lane-secret", "run-secret", 1, "claude-cloud")
OTHER = Attempt("lane-other", "run-secret", 1, "claude-cloud")
POLICY = parse_policy({
    "name": "experimental",
    "version": 1,
    "entries": [{
        "project": PROJECT,
        "provider": "claude-cloud",
        "stage": ["CHECKOUT_DONE", "BOOT_STARTED"],
        "lane_role": "head",
        "stratum": "first",
        "shadow_seconds": 120,
    }],
})
SPEC = ReplaySpec(
    project=PROJECT, policy=POLICY, window_start=T0, window_stop=T0 + 900, poll_seconds=60, stale_after=90,
)
ROLES = {LANE: "head", OTHER: "head"}


def fact(attempt, offset, value, produced=None):
    return Observation(StageKey(PROJECT, attempt), T0 + offset, value, None if produced is None else T0 + produced)


def stuck_at_checkout(attempt=LANE, until=900):
    return [
        fact(attempt, 0, M.RUNNER_ACCEPTED),
        fact(attempt, 60, M.CHECKOUT_DONE),
        *(fact(attempt, offset, ReadTally(listed=True)) for offset in range(0, until + 1, 30)),
    ]


def ticks(*offsets):
    return [T0 + offset for offset in offsets]


def warnings(result):
    return [(w.rule, w.attempt, w.eligible_at - T0, w.warned_at - T0) for w in result.warnings]


def test_spec_is_frozen_and_its_digest_covers_policy_window_and_cadence():
    with pytest.raises(dataclasses.FrozenInstanceError):
        SPEC.poll_seconds = 30
    digests = {
        SPEC.digest,
        dataclasses.replace(SPEC, poll_seconds=30).digest,
        dataclasses.replace(SPEC, window_stop=T0 + 600).digest,
        dataclasses.replace(SPEC, fixed_seconds=300).digest,
        dataclasses.replace(SPEC, policy=parse_policy({"name": "experimental", "version": 2, "entries": []})).digest,
    }
    assert len(digests) == 5
    assert replay(SPEC, stuck_at_checkout(), ROLES, ticks(0)).report()["spec"]["digest"] == SPEC.digest


@pytest.mark.parametrize("bad", [
    {"poll_seconds": 0}, {"window_stop": T0}, {"fixed_seconds": float("inf")}, {"stale_after": -1},
])
def test_spec_rejects_an_unusable_window_or_cadence(bad):
    with pytest.raises(ValueError):
        dataclasses.replace(SPEC, **bad)


def test_both_rules_warn_once_from_the_same_ticks_and_keep_actual_gaps():
    polls = ticks(0, 60, 120, 180, 240, 300, 540, 600, 660)
    result = replay(SPEC, stuck_at_checkout(), ROLES, polls)

    assert warnings(result) == [
        ("stage", LANE, 180, 180),
        ("fixed", LANE, 420, 540),
    ]
    report = result.report()
    assert report["polls"] == {"observed": 9, "missed": 3, "largest_gap": 240.0}
    assert [w["poll_delay"] for w in report["warnings"]] == [0.0, 120.0]


def test_ticks_outside_the_frozen_window_are_not_polls():
    result = replay(SPEC, stuck_at_checkout(), ROLES, ticks(-60, 0, 960))

    assert result.ticks == (T0,)
    assert result.warnings == ()


def test_every_prefix_of_ticks_reproduces_the_earlier_warnings():
    facts = [*stuck_at_checkout(), *stuck_at_checkout(OTHER), fact(OTHER, 400, M.BOOT_STARTED)]
    polls = ticks(*range(0, 901, 60))
    full = replay(SPEC, facts, ROLES, polls).warnings

    for k in range(1, len(polls) + 1):
        prefix = replay(SPEC, facts, ROLES, polls[:k]).warnings
        assert prefix == tuple(w for w in full if w.warned_at <= polls[k - 1])


def test_future_outcomes_and_late_arrivals_with_earlier_source_times_leave_prior_warnings_alone():
    polls = ticks(*range(0, 901, 60))
    before = replay(SPEC, stuck_at_checkout(), ROLES, polls)
    later = [
        fact(LANE, 700, M.BOOT_STARTED, produced=100),
        fact(LANE, 720, M.BUNDLE, produced=150),
        fact(LANE, 780, ProviderState("failed", T0 + 780)),
    ]
    after = replay(SPEC, [*stuck_at_checkout(), *later], ROLES, polls)

    assert warnings(after) == warnings(before) == [
        ("stage", LANE, 180, 180),
        ("fixed", LANE, 420, 420),
    ]


@pytest.mark.parametrize("end", [M.BUNDLE, ProviderState("failed", 0), StopReply("acknowledged", 0)])
def test_an_end_visible_before_either_deadline_clears_both_rules(end):
    facts = [*stuck_at_checkout(until=150), fact(LANE, 150, end)]
    result = replay(SPEC, facts, ROLES, ticks(*range(0, 901, 60)))

    assert result.warnings == ()


def test_unobserved_wait_keeps_the_stage_rule_quiet_but_not_the_fixed_rule():
    facts = [fact(LANE, 0, M.RUNNER_ACCEPTED), fact(LANE, 60, M.CHECKOUT_DONE), fact(LANE, 60, ReadTally(listed=True))]
    result = replay(SPEC, facts, ROLES, ticks(*range(0, 901, 60)))

    assert warnings(result) == [("fixed", LANE, 420, 420)]


def test_ticks_must_be_consecutive():
    with pytest.raises(ValueError):
        replay(SPEC, [], ROLES, ticks(120, 60))


def test_report_names_no_lane_or_run():
    report = replay(SPEC, stuck_at_checkout(), ROLES, ticks(*range(0, 901, 60))).report()
    text = json.dumps(report)

    assert "secret" not in text
    assert report["warnings"][0] | {"eligible_at": None, "warned_at": None} == {
        "ordinal": 1, "runner": "claude-cloud", "attempt": 1, "lane_role": "head", "rule": "stage",
        "stage": "CHECKOUT_DONE>BOOT_STARTED", "eligible_at": None, "warned_at": None, "poll_delay": 0.0,
    }


@pytest.mark.parametrize("end", [
    M.BUNDLE, ProviderState("finished", 0), ProviderState("failed", 0), StopReply("acknowledged", 0),
])
def test_an_end_between_the_fixed_deadline_and_the_next_poll_raises_no_late_warning(end):
    facts = [*stuck_at_checkout(until=450), fact(LANE, 450, end)]

    assert warnings(replay(SPEC, facts, ROLES, ticks(0, 300, 600))) == [("stage", LANE, 180, 300)]
    assert warnings(replay(SPEC, facts, ROLES, ticks(0, 300, 420, 600))) == [
        ("stage", LANE, 180, 300),
        ("fixed", LANE, 420, 420),
    ]


@pytest.mark.parametrize("terminal", [M.BOOT_REFUSED, M.DOCTOR_FAILED])
def test_a_terminal_milestone_ends_the_attempt_for_both_rules(terminal):
    ended = [*stuck_at_checkout(), fact(LANE, 90, terminal)]
    still_booting = [*stuck_at_checkout(), fact(LANE, 90, M.BOOT_STARTED)]

    assert replay(SPEC, ended, ROLES, ticks(*range(0, 901, 60))).warnings == ()
    assert warnings(replay(SPEC, still_booting, ROLES, ticks(*range(0, 901, 60))))[-1] == ("fixed", LANE, 420, 420)


FULL = parse_policy({
    "name": "experimental",
    "version": 1,
    "entries": [{
        "project": PROJECT, "provider": "claude-cloud", "stage": stage, "lane_role": "head", "stratum": "first",
        "shadow_seconds": seconds,
    } for stage, seconds in ((["RUNNER_ACCEPTED", "CHECKOUT_DONE"], 300), (["CHECKOUT_DONE", "BOOT_STARTED"], 120))],
})
FULL_SPEC = dataclasses.replace(SPEC, policy=FULL)
EVERY_MINUTE = ticks(*range(0, 901, 60))


def held(kind, launched=0, ended=None):
    return HeldOutcome(kind, None if launched is None else T0 + launched, None if ended is None else T0 + ended)


def standings(report):
    return {rule: {k: v for k, v in counts.items() if k in ("warned", "quiet", "unknown", "censored")}
            for rule, counts in report["rules"].items()}


def test_a_fixed_deadline_between_polls_is_no_warning_once_the_bundle_is_visible():
    facts = [*stuck_at_checkout(until=480), fact(LANE, 500, M.BUNDLE)]
    result = replay(FULL_SPEC, facts, {LANE: "head"}, ticks(0, 300, 600))
    total = reconcile([result], {StageKey(PROJECT, LANE): held("pass", ended=900)}).report()["total"]

    assert standings(total) == {
        "stage": {"warned": 1, "quiet": 0, "unknown": 0, "censored": 0},
        "fixed": {"warned": 0, "quiet": 1, "unknown": 0, "censored": 0},
    }
    assert total["rules"]["fixed"]["active_polls"] == 3
    assert total["paired"]["useful"]["cells"]["warned/quiet"] == 1


def test_paired_reconciliation_groups_attempts_and_separates_outcomes():
    stall, healthy, slow_pass, blind = LANE, OTHER, Attempt("lane-slow", "run-secret", 1, "claude-cloud"), \
        Attempt("lane-blind", "run-secret", 1, "claude-cloud")
    retry = Attempt("lane-stall", "run-secret", 2, "claude-cloud")
    regression = Attempt("lane-regression", "run-secret", 1, "claude-cloud")
    never, refused = Attempt("lane-never", "run-secret", 1, "claude-cloud"), \
        Attempt("lane-refused", "run-secret", 1, "claude-cloud")
    facts = [
        *stuck_at_checkout(stall),
        *stuck_at_checkout(healthy, until=90), fact(healthy, 90, M.BUNDLE),
        *stuck_at_checkout(slow_pass, until=390), fact(slow_pass, 400, M.BUNDLE),
        fact(blind, 0, M.RUNNER_ACCEPTED), fact(blind, 60, M.CHECKOUT_DONE), fact(blind, 60, ReadTally(listed=True)),
        *stuck_at_checkout(retry), *stuck_at_checkout(regression),
    ]
    roles = {a: "head" for a in (stall, healthy, slow_pass, blind, retry, never, refused)} | {regression: "regression"}
    ledger = {StageKey(PROJECT, a): o for a, o in {
        stall: held("timeout", ended=840),
        healthy: held("pass", ended=600),
        slow_pass: held("product-fail", ended=400),
        blind: held("timeout", ended=840),
        retry: held("cancelled", ended=500),
        regression: held("active"),
        never: held("never-launched", launched=None),
        refused: held("launch-refused", launched=None, ended=0),
    }.items()}
    report = reconcile([replay(FULL_SPEC, facts, roles, EVERY_MINUTE)], ledger).report()
    first, retried, regression_row = report["groups"]

    assert [(g["project"], g["provider"], g["lane_role"], g["stratum"]) for g in report["groups"]] == [
        (1, "claude-cloud", "head", "first"),
        (1, "claude-cloud", "head", "retry"),
        (1, "claude-cloud", "regression", "first"),
    ]
    assert first["attempts"] == 6 and first["eligible"] == 4
    assert {k: v for k, v in first["outcomes"].items() if v} == {
        "pass": 1, "product-fail": 1, "timeout": 2, "launch-refused": 1, "never-launched": 1,
    }
    assert standings(first) == {
        "stage": {"warned": 2, "quiet": 1, "unknown": 1, "censored": 0},
        "fixed": {"warned": 2, "quiet": 2, "unknown": 0, "censored": 0},
    }
    stage, fixed = first["rules"]["stage"], first["rules"]["fixed"]
    assert (stage["coverage"], fixed["coverage"]) == (0.75, 1.0)
    assert (stage["warned_on_useful"], fixed["warned_on_useful"]) == (1, 0)
    assert (stage["timeout_recall"], fixed["timeout_recall"]) == (0.5, 1.0)
    assert stage["lead_to_timeout"] == {"median": 660.0, "min": 660.0, "max": 660.0}
    assert fixed["lead_to_timeout"] == {"median": 420.0, "min": 420.0, "max": 420.0}
    assert stage["missing_polls"] > 0 and fixed["missing_polls"] == 0
    assert first["paired"] == {
        "useful": {"cells": {**dict.fromkeys(first["paired"]["useful"]["cells"], 0), "warned/quiet": 1,
                             "quiet/quiet": 1}, "warned_difference": 1},
        "timeout": {"cells": {**dict.fromkeys(first["paired"]["timeout"]["cells"], 0), "warned/warned": 1,
                              "unknown/warned": 1}, "warned_difference": -1},
    }
    for group in (retried, regression_row):
        assert group["eligible"] == 1
        assert {rule: counts["censored"] for rule, counts in group["rules"].items()} == {"stage": 1, "fixed": 1}
    assert retried["outcomes"]["cancelled"] == 1 and regression_row["outcomes"]["active"] == 1
    total = report["total"]
    assert total["attempts"] == sum(g["attempts"] for g in report["groups"]) == 8
    for counts in total["rules"].values():
        assert sum(counts[k] for k in ("warned", "quiet", "unknown", "censored")) == total["eligible"] == 6
    assert "secret" not in json.dumps(report) and PROJECT not in json.dumps(report)


def test_a_warning_after_the_held_out_end_is_not_an_active_opportunity():
    result = replay(FULL_SPEC, stuck_at_checkout(), {LANE: "head"}, EVERY_MINUTE)
    rules = reconcile([result], {StageKey(PROJECT, LANE): held("product-fail", ended=420)}).report()["total"]["rules"]

    assert (rules["stage"]["warned"], rules["fixed"]["quiet"]) == (1, 1)
    assert rules["fixed"]["active_polls"] == 7


def test_reconcile_needs_exactly_one_outcome_per_replayed_attempt():
    result = replay(FULL_SPEC, stuck_at_checkout(), {LANE: "head"}, EVERY_MINUTE)

    with pytest.raises(ValueError):
        reconcile([result], {})
    with pytest.raises(ValueError):
        reconcile([result], {StageKey(PROJECT, LANE): held("pass", ended=60), StageKey(PROJECT, OTHER): held("active")})


@pytest.mark.parametrize("bad", [
    ("pass", 0, None), ("never-launched", 0, None), ("active", 0, 60), ("timeout", 60, 0), ("lost", 0, 60),
])
def test_held_outcomes_reject_impossible_times(bad):
    with pytest.raises(ValueError):
        held(*bad)


def slow_boot(attempt, bundle_at):
    return [
        fact(attempt, 0, M.RUNNER_ACCEPTED), fact(attempt, 60, M.CHECKOUT_DONE), fact(attempt, 120, M.BOOT_STARTED),
        *(fact(attempt, offset, ReadTally(listed=True)) for offset in range(0, bundle_at, 30)),
        fact(attempt, bundle_at, M.BUNDLE),
    ]


def blind_at_checkout(attempt):
    return [fact(attempt, 0, M.RUNNER_ACCEPTED), fact(attempt, 60, M.CHECKOUT_DONE),
            fact(attempt, 60, ReadTally(listed=True))]


SHAPES = {
    "stall": (stuck_at_checkout, "timeout", 840),
    "blind-stall": (blind_at_checkout, "timeout", 840),
    "slow-boot-pass": (lambda a: slow_boot(a, 500), "pass", 600),
    "slow-checkout-pass": (lambda a: [*stuck_at_checkout(a, until=390), fact(a, 400, M.BUNDLE)], "pass", 600),
    "progress-then-stall": (lambda a: [*stuck_at_checkout(a), fact(a, 300, M.BOOT_STARTED)], "timeout", 840),
}


def judge(*cohorts, spec=FULL_SPEC, source="held-out"):
    """Each cohort is (shape, PR count, attempts per PR); returns the attempt report and the promotion."""
    facts, roles, ledger, prs = [], {}, {}, {}
    for c, (shape, count, per_pr) in enumerate(cohorts):
        build, kind, ended = SHAPES[shape]
        for n in range(count):
            for k in range(per_pr):
                attempt = Attempt(f"lane-{c}-{n}-{k}", "run-secret", 1, "claude-cloud")
                facts += build(attempt)
                roles[attempt] = "head"
                ledger[StageKey(PROJECT, attempt)] = held(kind, ended=ended)
                prs[StageKey(PROJECT, attempt)] = f"pr-{c}-{n}"
    reconciled = reconcile([replay(spec, facts, roles, EVERY_MINUTE)], ledger)
    return reconciled.report()["total"], promotion(reconciled, prs, source)


BETTER = (("stall", 20, 1), ("slow-boot-pass", 20, 1))


def test_held_out_better_rule_is_recommended():
    _, result = judge(*BETTER)
    stage, fixed = result["rules"]["stage"], result["rules"]["fixed"]

    assert (result["decision"], result["reasons"]) == ("promote", [])
    assert result["prs"] == {"timeout": 20, "useful": 20}
    assert stage["detected"] == fixed["detected"] == {"prs": 20, "of": 20, "rate": 1.0, "wilson": (0.8389, 1.0)}
    assert (stage["useful_lead"]["median"], fixed["useful_lead"]["median"]) == (660.0, 420.0)
    assert stage["false_warning"] == {"prs": 0, "of": 20, "rate": 0.0, "wilson": (0.0, 0.1611)}
    assert fixed["false_warning"]["prs"] == 20
    assert "secret" not in json.dumps(result) and PROJECT not in json.dumps(result)


def test_promotion_counts_prs_not_attempts():
    total, result = judge(("stall", 19, 1), ("stall", 1, 3), ("slow-boot-pass", 19, 1), ("slow-checkout-pass", 1, 5))
    stage = result["rules"]["stage"]

    assert total["outcomes"]["timeout"] == 22 and total["rules"]["stage"]["warned_on_useful"] == 5
    assert result["prs"] == {"timeout": 20, "useful": 20}
    assert stage["detected"]["prs"] == 20 and stage["useful_lead"]["prs"] == 20
    assert stage["false_warning"]["prs"] == 1


def test_fixture_or_tiny_sample_is_insufficient():
    assert judge(*BETTER, source="fixture")[1]["reasons"] == ["fixture"]
    _, tiny = judge(("stall", 19, 3), ("slow-boot-pass", 20, 1))
    assert (tiny["decision"], tiny["reasons"]) == ("insufficient", ["too-few-timeout-prs"])
    reconciled = reconcile([], {})
    for bad in ({"source": "replayed"}, {"source": "held-out", "min_prs": 5}):
        with pytest.raises(ValueError):
            promotion(reconciled, {}, **bad)


def test_warning_followed_by_progress_is_not_useful_lead():
    total, result = judge(("progress-then-stall", 20, 1), ("slow-boot-pass", 20, 1))
    stage, fixed = result["rules"]["stage"], result["rules"]["fixed"]

    assert total["rules"]["stage"]["warned"] == 20
    assert (stage["detected"]["prs"], stage["preceded_progress"], stage["useful_lead"]) == (0, 20, None)
    assert (fixed["detected"]["prs"], fixed["preceded_progress"]) == (20, 0)
    assert result["decision"] == "hold"
    assert result["reasons"] == ["worse-timeout-coverage", "no-useful-lead"]


def test_identical_early_warnings_with_opposite_outcomes_withhold_the_stage_claim():
    total, result = judge(*BETTER, ("slow-checkout-pass", 1, 1))
    stage = result["rules"]["stage"]

    assert (result["decision"], result["reasons"]) == ("hold", ["ambiguous-early-warnings"])
    assert stage["ambiguous_attempts"] == 21 and result["rules"]["fixed"]["ambiguous_attempts"] == 0
    assert stage["detected"]["prs"] == 20 and stage["false_warning"]["prs"] == 1
    assert total["rules"]["stage"]["warned"] == 21


def test_always_abstain_rule_cannot_pass():
    abstain = dataclasses.replace(FULL_SPEC, policy=parse_policy({"name": "experimental", "version": 1, "entries": []}))
    total, result = judge(*BETTER, spec=abstain)

    assert total["rules"]["stage"]["warned"] == 0
    assert result["decision"] == "hold"
    assert result["reasons"] == ["worse-timeout-coverage", "no-useful-lead"]


def test_missing_observation_time_is_not_a_detection():
    total, result = judge(("blind-stall", 20, 1), ("slow-boot-pass", 20, 1))
    stage, fixed = result["rules"]["stage"], result["rules"]["fixed"]

    assert total["paired"]["timeout"]["cells"]["unknown/warned"] == 20
    assert stage["detected"]["prs"] == 0 and fixed["detected"]["prs"] == 20
    assert result["decision"] == "hold"
    assert result["reasons"] == ["worse-timeout-coverage", "no-useful-lead"]
