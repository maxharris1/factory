from __future__ import annotations

import dataclasses
import json
import random
from collections import Counter
from datetime import datetime, timezone

import pytest

from lib.qa_lane_progress import Attempt, Milestone, ProviderState, ReadTally, StopReply
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_clock import Observation, StageKey
from lib.qa_stage_replay import HeldOutcome, ReplaySpec, load_snapshots, promotion, reconcile, replay
from scripts.qa_stage_replay import main as replay_cli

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
    assert dataclasses.replace(SPEC, poll_seconds=60.0, stale_after=90.0, window_start=T0).digest == SPEC.digest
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


FULL_DOC = {
    "name": "experimental",
    "version": 1,
    "entries": [{
        "project": PROJECT, "provider": "claude-cloud", "stage": stage, "lane_role": "head", "stratum": "first",
        "shadow_seconds": seconds,
    } for stage, seconds in ((["RUNNER_ACCEPTED", "CHECKOUT_DONE"], 300), (["CHECKOUT_DONE", "BOOT_STARTED"], 120))],
}
FULL = parse_policy(FULL_DOC)
FULL_SPEC = dataclasses.replace(SPEC, policy=FULL)
EVERY_MINUTE = ticks(*range(0, 901, 60))


def held(kind, launched=0, ended=None):
    return HeldOutcome(kind, None if launched is None else T0 + launched, None if ended is None else T0 + ended)


def watched(milestones, healthy, missed):
    return [
        *(fact(LANE, t, value) for t, value in milestones),
        *(fact(LANE, t, ReadTally(listed=True)) for t in healthy),
        *(fact(LANE, t, "poll-missed") for t in missed),
    ]


def stage_warnings(spec, facts, offsets):
    result = replay(spec, facts, {LANE: "head"}, ticks(*offsets))
    return [(w.stage, w.eligible_at - T0, w.warned_at - T0) for w in result.warnings if w.rule == "stage"]


CHECKOUT = [(0, M.RUNNER_ACCEPTED), (60, M.CHECKOUT_DONE)]
CHECKOUT_STAGE = "CHECKOUT_DONE>BOOT_STARTED"
MISSED_AFTER_CROSSING = watched(CHECKOUT, [*range(0, 181, 30), *range(290, 901, 30)], [200])
GAPS_BEFORE_CROSSING = watched(CHECKOUT, [0, 30, 60, 90, 130, 150, *range(200, 901, 30)], [100, 160])
GAPS_AFTER_CROSSING = watched(CHECKOUT, [*range(0, 181, 30), 290, 320, 350, 380, *range(500, 901, 30)], [200, 400])
MISSED_AT_CROSSING = watched(CHECKOUT, [*range(0, 151, 30), *range(240, 901, 30)], [180])
RECOVERED_AT_CROSSING = watched(CHECKOUT, [*range(0, 121, 30), *range(180, 901, 30)], [150])
SINGLE_STAGE = {
    "missed-after-crossing": (MISSED_AFTER_CROSSING, 180),
    "gaps-before-crossing": (GAPS_BEFORE_CROSSING, 250),
    "gaps-after-crossing": (GAPS_AFTER_CROSSING, 180),
    "missed-at-crossing": (MISSED_AT_CROSSING, 240),
    "recovered-at-crossing": (RECOVERED_AT_CROSSING, 210),
}
RESET_BY_CHECKOUT = watched(
    [(0, M.RUNNER_ACCEPTED), (400, M.CHECKOUT_DONE)],
    [0, 30, 60, 90, *range(150, 421, 30), *range(470, 901, 30)],
    [100, 430],
)


@pytest.mark.parametrize(("offsets", "warned"), [((180, 300), 180), ((300,), 300), ((0, 150, 210, 250, 300), 300)])
def test_blind_time_after_the_crossing_leaves_it_where_it_was(offsets, warned):
    assert stage_warnings(SPEC, MISSED_AFTER_CROSSING, offsets) == [(CHECKOUT_STAGE, 180, warned)]


@pytest.mark.parametrize("shape", SINGLE_STAGE)
def test_the_first_crossing_is_the_same_for_every_cadence_and_a_poll_on_it_warns_there(shape):
    facts, crossing = SINGLE_STAGE[shape]
    sparse = [stage_warnings(SPEC, facts, sorted(random.Random(seed).sample(range(901), 12))) for seed in range(40)]

    assert stage_warnings(SPEC, facts, range(901)) == [(CHECKOUT_STAGE, crossing, crossing)]
    assert stage_warnings(SPEC, facts, (crossing, 900)) == [(CHECKOUT_STAGE, crossing, crossing)]
    assert {eligible for found in sparse for _, eligible, _ in found} == {crossing}


@pytest.mark.parametrize(("offsets", "expected"), [
    ((600,), ("CHECKOUT_DONE>BOOT_STARTED", 560, 600)),
    ((410, 600), ("CHECKOUT_DONE>BOOT_STARTED", 560, 600)),
    ((360, 600), ("RUNNER_ACCEPTED>CHECKOUT_DONE", 350, 360)),
    (range(901), ("RUNNER_ACCEPTED>CHECKOUT_DONE", 350, 350)),
])
def test_a_forward_stage_resets_the_wait_and_drops_the_earlier_stage_blind_time(offsets, expected):
    assert stage_warnings(FULL_SPEC, RESET_BY_CHECKOUT, offsets) == [expected]


def test_a_blind_tick_never_warns_and_later_facts_leave_the_crossing_alone():
    polls = ticks(0, 150, 210, 250, 300)
    later = [
        fact(LANE, 330, "poll-missed"),
        fact(LANE, 700, M.BOOT_STARTED, produced=100),
        fact(LANE, 720, M.BUNDLE, produced=150),
    ]
    alone = replay(SPEC, MISSED_AFTER_CROSSING, {LANE: "head"}, polls)
    extended = replay(SPEC, [*MISSED_AFTER_CROSSING, *later], {LANE: "head"}, polls)
    dense = replay(SPEC, MISSED_AFTER_CROSSING, {LANE: "head"}, ticks(*range(901)))
    blind = [v for t, v in zip(dense.ticks, dense.verdicts[LANE, "stage"]) if T0 + 200 <= t < T0 + 290]

    assert alone.verdicts[LANE, "stage"] == ("unknown", "quiet", "unknown", "unknown", "warned")
    assert extended.warnings == alone.warnings
    assert set(blind) == {"unknown"}


def test_lead_time_and_poll_delay_count_from_the_actual_warning():
    result = replay(SPEC, MISSED_AFTER_CROSSING, {LANE: "head"}, ticks(300))
    total = reconcile([result], {StageKey(PROJECT, LANE): held("timeout", ended=840)}).report()["total"]

    assert [w["poll_delay"] for w in result.report()["warnings"]] == [120.0]
    assert total["rules"]["stage"]["lead_to_timeout"] == {"median": 540.0, "min": 540.0, "max": 540.0}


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


def covered(boot_seconds):
    entry = {**FULL_DOC["entries"][0], "stage": ["BOOT_STARTED", "APP_READY"], "shadow_seconds": boot_seconds}
    return FULL_DOC | {"entries": [*FULL_DOC["entries"], entry]}


COVERED_DOC = covered(420)
COVERED_SPEC = dataclasses.replace(SPEC, policy=parse_policy(COVERED_DOC))


def slow_boot(attempt, bundle_at, reads_until=None):
    return [
        fact(attempt, 0, M.RUNNER_ACCEPTED), fact(attempt, 60, M.CHECKOUT_DONE), fact(attempt, 120, M.BOOT_STARTED),
        *(fact(attempt, offset, ReadTally(listed=True)) for offset in range(0, reads_until or bundle_at, 30)),
        fact(attempt, bundle_at, M.BUNDLE),
    ]


def blind_at_checkout(attempt):
    return [fact(attempt, 0, M.RUNNER_ACCEPTED), fact(attempt, 60, M.CHECKOUT_DONE),
            fact(attempt, 60, ReadTally(listed=True))]


SHAPES = {
    "stall": (stuck_at_checkout, "timeout", 840),
    "blind-stall": (blind_at_checkout, "timeout", 840),
    "slow-boot-pass": (lambda a: slow_boot(a, 500), "pass", 600),
    "unread-slow-boot-pass": (lambda a: slow_boot(a, 500, reads_until=150), "pass", 600),
    "slow-checkout-pass": (lambda a: [*stuck_at_checkout(a, until=390), fact(a, 400, M.BUNDLE)], "pass", 600),
    "progress-then-stall": (lambda a: [*stuck_at_checkout(a), fact(a, 300, M.BOOT_STARTED)], "timeout", 840),
    "progress-after-last-poll": (lambda a: [*stuck_at_checkout(a), fact(a, 800, M.BOOT_STARTED)], "timeout", 840),
    "progress-at-timeout": (lambda a: [*stuck_at_checkout(a), fact(a, 840, M.BOOT_STARTED)], "timeout", 840),
}


def cohort_inputs(*cohorts: tuple[str, int, int]):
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
    return facts, roles, ledger, prs


def judge(*cohorts: tuple[str, int, int], spec=COVERED_SPEC, source="held-out"):
    facts, roles, ledger, prs = cohort_inputs(*cohorts)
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


@pytest.mark.parametrize(("shape", "preceded"), [("progress-after-last-poll", 20), ("progress-at-timeout", 0)])
def test_progress_between_the_last_active_poll_and_the_timeout_is_not_useful_lead(shape, preceded):
    _, result = judge((shape, 20, 1), ("slow-boot-pass", 20, 1))

    for rule in ("stage", "fixed"):
        found = result["rules"][rule]
        assert (found["detected"]["prs"], found["preceded_progress"]) == (20 - preceded, preceded)


def test_identical_early_warnings_with_opposite_outcomes_withhold_the_stage_claim():
    total, result = judge(*BETTER, ("slow-checkout-pass", 1, 1))
    stage = result["rules"]["stage"]

    assert (result["decision"], result["reasons"]) == ("hold", ["ambiguous-early-warnings"])
    assert stage["ambiguous_attempts"] == 21 and result["rules"]["fixed"]["ambiguous_attempts"] == 0
    assert stage["detected"]["prs"] == 20 and stage["false_warning"]["prs"] == 1
    assert total["rules"]["stage"]["warned"] == 21


ABSTAINED = [
    "worse-timeout-coverage", "no-useful-lead", "lost-useful-coverage", "lost-timeout-coverage",
    "too-few-matched-useful-prs", "too-few-matched-timeout-prs",
]


def test_always_abstain_rule_cannot_pass():
    abstain = dataclasses.replace(COVERED_SPEC, policy=parse_policy({"name": "experimental", "version": 1, "entries": []}))
    total, result = judge(*BETTER, spec=abstain)

    assert total["rules"]["stage"]["warned"] == 0
    assert result["decision"] == "hold"
    assert result["reasons"] == ABSTAINED


def test_missing_observation_time_is_not_a_detection():
    total, result = judge(("blind-stall", 20, 1), ("slow-boot-pass", 20, 1))
    stage, fixed = result["rules"]["stage"], result["rules"]["fixed"]

    assert total["paired"]["timeout"]["cells"]["unknown/warned"] == 20
    assert stage["detected"]["prs"] == 0 and fixed["detected"]["prs"] == 20
    assert result["support"]["timeout"]["lost_prs"] == {"stage": 20, "fixed": 0}
    assert result["decision"] == "hold"
    assert result["reasons"] == [
        "worse-timeout-coverage", "no-useful-lead", "lost-timeout-coverage", "too-few-matched-timeout-prs",
    ]



TIGHT_BOOT = dataclasses.replace(SPEC, policy=parse_policy(covered(120)))


@pytest.mark.parametrize(("cohorts", "spec", "paired"), [
    ((("unread-slow-boot-pass", 19, 1), ("slow-boot-pass", 1, 1)), TIGHT_BOOT, {"warned/warned": 1, "unknown/warned": 19}),
    ((("slow-boot-pass", 20, 1),), FULL_SPEC, {"unknown/warned": 20}),
])
def test_a_stage_rule_blind_on_healthy_returns_cannot_win_the_warning_comparison(cohorts, spec, paired):
    total, result = judge(("stall", 20, 1), *cohorts, spec=spec)
    useful = result["support"]["useful"]

    assert {k: v for k, v in total["paired"]["useful"]["cells"].items() if v} == paired
    assert useful == {"attempts": 20, "prs": 20, "matched_prs": 20 - paired["unknown/warned"],
                      "lost_prs": {"stage": paired["unknown/warned"], "fixed": 0}}
    assert result["support"]["timeout"]["matched_prs"] == 20
    assert result["rules"]["stage"]["detected"]["prs"] == result["rules"]["fixed"]["detected"]["prs"] == 20
    assert result["rules"]["stage"]["false_warning"]["of"] == useful["matched_prs"]
    assert (result["decision"], result["reasons"]) == ("hold", ["lost-useful-coverage", "too-few-matched-useful-prs"])


def test_healthy_reads_with_a_tight_boot_budget_warn_both_rules_on_every_return():
    total, result = judge(("stall", 20, 1), ("slow-boot-pass", 20, 1), spec=TIGHT_BOOT)

    assert total["paired"]["useful"]["cells"]["warned/warned"] == 20
    assert result["support"]["useful"]["matched_prs"] == 20
    assert (result["decision"], result["reasons"]) == ("hold", ["not-fewer-false-warnings"])


def test_promotion_support_keeps_repeated_prs_and_censored_or_missing_polls_visible():
    total, result = judge(("stall", 19, 1), ("stall", 1, 3), ("slow-boot-pass", 19, 1), ("slow-checkout-pass", 1, 5),
                          ("unread-slow-boot-pass", 1, 1))

    assert result["support"]["timeout"] == {"attempts": 22, "prs": 20, "matched_prs": 20,
                                            "lost_prs": {"stage": 0, "fixed": 0}}
    assert result["support"]["useful"] == {"attempts": 25, "prs": 21, "matched_prs": 20,
                                           "lost_prs": {"stage": 1, "fixed": 0}}
    assert result["reasons"] == ["lost-useful-coverage"]
    assert total["rules"]["stage"]["missing_polls"] > 0 and total["rules"]["stage"]["unknown"] == 1

DELIVERY = parse_policy({
    "name": "experimental",
    "version": 1,
    "entries": [{
        "project": PROJECT, "provider": "claude-cloud", "stage": stage, "lane_role": "head", "stratum": "first",
        "shadow_seconds": 420,
    } for stage in (["RUNNER_ACCEPTED", "CHECKOUT_DONE"], ["CHECKOUT_DONE", "DOCTOR_PASSED"],
                    ["DOCTOR_PASSED", "CHECKPOINT"], ["CHECKPOINT", "BUNDLE"])],
})
CADENCE = ReplaySpec(
    project=PROJECT, policy=DELIVERY, window_start=T0, window_stop=T0 + 1800, poll_seconds=300, stale_after=60,
)
HEALTHY_DOCTOR = ((0, M.RUNNER_ACCEPTED), (45, M.CHECKOUT_DONE), (120, M.DOCTOR_PASSED))
FAILED_READ = ReadTally(listed=True, fetch_failed=1)


def lane(attempt, milestones, reads_until, start=0, failed=range(0)):
    reads = (fact(attempt, t, FAILED_READ if t in failed else ReadTally(listed=True))
             for t in range(start, reads_until + 1, 30))
    return [*(fact(attempt, start + t, value) for t, value in milestones), *reads]


def every_phase(facts, roles):
    return [replay(CADENCE, facts, roles, ticks(*range(phase, 1801, 300))) for phase in range(300)]


def first_warnings(results):
    return Counter((w.rule, w.stage) for result in results for w in result.warnings)


def scored(results, ledger):
    standing = Counter()
    for result in results:
        for score in reconcile([result], ledger).scores:
            for rule, counts in score.rules.items():
                standing[score.attempt, rule, counts.standing] += 1
    return standing


def test_cadence_hand_count_on_time_bundle_warns_on_exactly_one_hundred_phases():
    results = every_phase(lane(LANE, [(0, M.RUNNER_ACCEPTED), (520, M.BUNDLE)], 1800), {LANE: "head"})
    fixed = [w for result in results for w in result.warnings if w.rule == "fixed"]

    assert len(fixed) == 100
    assert {w.eligible_at - T0 for w in fixed} == {420}
    assert sorted(w.warned_at - T0 for w in fixed) == list(range(420, 520))


@pytest.mark.parametrize("end", [M.BUNDLE, ProviderState("failed", 0), StopReply("acknowledged", 0)])
def test_an_end_seen_at_the_poll_wins_the_tie(end):
    facts = [*lane(LANE, [(0, M.RUNNER_ACCEPTED)], 1800), fact(LANE, 520, end)]
    on_the_end = replay(CADENCE, facts, {LANE: "head"}, ticks(220, 520, 820))
    just_before = replay(CADENCE, facts, {LANE: "head"}, ticks(219, 519, 819))

    assert warnings(on_the_end) == []
    assert [(rule, at) for rule, _, _, at in warnings(just_before)] == [("stage", 519), ("fixed", 519)]


def test_a_late_bundle_with_an_earlier_producer_time_keeps_observed_warnings():
    facts = [*lane(LANE, [(0, M.RUNNER_ACCEPTED)], 1800), fact(LANE, 600, M.BUNDLE, produced=500)]
    results = every_phase(facts, {LANE: "head"})

    assert first_warnings(results)["fixed", "accepted-without-activity"] == 180
    assert scored(results, {StageKey(PROJECT, LANE): held("pass", ended=900)})[LANE, "fixed", "warned"] == 180


@pytest.mark.parametrize(("bundled", "reads_until", "delivery_warnings"), [
    (True, 1800, Counter()),
    (False, 1800, Counter({("stage", "CHECKPOINT>BUNDLE"): 60})),
    (False, 780, Counter()),
])
def test_a_late_checkpoint_stall_is_distinguished_only_by_delivery_warnings(bundled, reads_until, delivery_warnings):
    milestones = [*HEALTHY_DOCTOR, (780, M.CHECKPOINT), *([(810, M.BUNDLE)] if bundled else [])]
    results = every_phase(lane(LANE, milestones, reads_until), {LANE: "head"})
    before_checkpoint = Counter({
        ("fixed", "doctor-without-checkpoint"): 300, ("stage", "DOCTOR_PASSED>CHECKPOINT"): 240,
    })

    assert first_warnings(results) == before_checkpoint + delivery_warnings
    assert all(w.warned_at < T0 + 780 for r in results for w in r.warnings if w.stage != "CHECKPOINT>BUNDLE")


@pytest.mark.parametrize(("reads_until", "stage"), [
    (1800, {"warned": 300}),
    (780, {"warned": 240, "unknown": 60}),
])
def test_earlier_warnings_stay_in_timeout_recall_and_blind_phases_stay_unknown(reads_until, stage):
    results = every_phase(lane(LANE, [*HEALTHY_DOCTOR, (780, M.CHECKPOINT)], reads_until), {LANE: "head"})
    standing = scored(results, {StageKey(PROJECT, LANE): held("timeout", ended=1800)})

    assert standing == Counter({(LANE, "fixed", "warned"): 300, **{(LANE, "stage", k): n for k, n in stage.items()}})


def test_long_healthy_run_warns_only_the_fixed_rule():
    milestones = [*HEALTHY_DOCTOR, (500, M.CHECKPOINT), (800, M.BUNDLE)]
    results = every_phase(lane(LANE, milestones, 1800), {LANE: "head"})

    assert first_warnings(results) == Counter({("fixed", "doctor-without-checkpoint"): 300})
    assert scored(results, {StageKey(PROJECT, LANE): held("pass", ended=1000)}) == Counter({
        (LANE, "stage", "quiet"): 300, (LANE, "fixed", "warned"): 300,
    })


def test_an_early_stall_warns_both_rules_on_every_phase_with_uniform_poll_delay():
    results = every_phase(lane(LANE, HEALTHY_DOCTOR[:2], 1800), {LANE: "head"})
    by_rule = {rule: [w for r in results for w in r.warnings if w.rule == rule] for rule in ("stage", "fixed")}

    assert {rule: {w.eligible_at - T0 for w in found} for rule, found in by_rule.items()} == {
        "stage": {465}, "fixed": {420},
    }
    for found in by_rule.values():
        assert sorted(w.warned_at - w.eligible_at for w in found) == list(range(300))


def test_a_blind_interval_leaves_the_healthy_run_unknown_rather_than_quiet():
    milestones = [*HEALTHY_DOCTOR, (500, M.CHECKPOINT), (800, M.BUNDLE)]
    results = every_phase(lane(LANE, milestones, 1800, failed=range(300, 601)), {LANE: "head"})

    assert first_warnings(results) == Counter({("fixed", "doctor-without-checkpoint"): 300})
    assert scored(results, {StageKey(PROJECT, LANE): held("pass", ended=1000)}) == Counter({
        (LANE, "stage", "unknown"): 300, (LANE, "fixed", "warned"): 300,
    })


def test_a_retry_that_passes_scores_apart_and_its_unsupported_stage_stays_unknown():
    retry = dataclasses.replace(LANE, attempt=2)
    facts = [*lane(LANE, HEALTHY_DOCTOR[:2], 600), *lane(retry, [*HEALTHY_DOCTOR, (300, M.BUNDLE)], 1800, start=600)]
    results = every_phase(facts, {LANE: "head", retry: "head"})
    ledger = {StageKey(PROJECT, LANE): held("cancelled", ended=600), StageKey(PROJECT, retry): held(
        "pass", launched=600, ended=1000)}
    report = reconcile(results[:1], ledger).report()

    assert scored(results, ledger) == Counter({
        (LANE, "stage", "censored"): 300, (LANE, "fixed", "censored"): 300,
        (retry, "stage", "unknown"): 300, (retry, "fixed", "quiet"): 300,
    })
    assert [g["stratum"] for g in report["groups"]] == ["first", "retry"]


def test_a_report_delayed_after_the_bundle_counts_as_quiet_returned_work():
    results = every_phase(lane(LANE, [*HEALTHY_DOCTOR, (300, M.CHECKPOINT), (400, M.BUNDLE)], 1800), {LANE: "head"})
    ledger = {StageKey(PROJECT, LANE): held("product-fail", ended=1500)}
    totals = [reconcile([r], ledger).report()["total"] for r in results]

    assert first_warnings(results) == Counter()
    assert scored(results, ledger) == Counter({
        (LANE, "stage", "quiet"): 300, (LANE, "fixed", "quiet"): 300,
    })
    assert {t["rules"]["fixed"]["active_polls"] for t in totals} == {5}
    assert {(t["outcomes"]["product-fail"], t["paired"]["useful"]["cells"]["quiet/quiet"]) for t in totals} == {(1, 1)}


def test_repeated_heads_on_one_pr_score_each_head_on_its_own_outcome():
    first_head, second_head = LANE, Attempt("lane-next", "run-next", 1, "claude-cloud")
    facts = [
        *lane(first_head, HEALTHY_DOCTOR[:2], 600),
        *lane(second_head, [*HEALTHY_DOCTOR, (300, M.CHECKPOINT), (400, M.BUNDLE)], 1800, start=600),
    ]
    results = every_phase(facts, {first_head: "head", second_head: "head"})
    ledger = {StageKey(PROJECT, first_head): held("cancelled", ended=600),
              StageKey(PROJECT, second_head): held("pass", launched=600, ended=1200)}

    assert first_warnings(results) == Counter({
        ("fixed", "checkout-without-boot"): 300, ("stage", "CHECKOUT_DONE>DOCTOR_PASSED"): 196,
    })
    assert scored(results, ledger) == Counter({
        (first_head, "stage", "censored"): 300, (first_head, "fixed", "censored"): 300,
        (second_head, "stage", "quiet"): 300, (second_head, "fixed", "quiet"): 300,
    })


def encode(value):
    if isinstance(value, Milestone):
        return value.name
    if isinstance(value, ReadTally):
        return {"read": dataclasses.asdict(value)}
    if isinstance(value, ProviderState):
        return {"provider": value.state, "at": value.observed_at}
    if isinstance(value, StopReply):
        return {"stop": value.reply_class, "at": value.observed_at}
    return value


def snapshot_documents(facts, roles, offsets=range(0, 901, 60)):
    documents, previous = [], -1
    for offset in offsets:
        at = T0 + offset
        documents.append({"at": at, "attempts": [{
            "attempt": dataclasses.asdict(attempt),
            "role": role,
            "facts": [{"seen_at": o.seen_at, "fact": encode(o.fact)}
                      | ({} if o.produced_at is None else {"produced_at": o.produced_at})
                      for o in facts if o.key.attempt == attempt and previous < o.seen_at <= at],
        } for attempt, role in roles.items()]})
        previous = at
    return documents


def utc(offset):
    return datetime.fromtimestamp(T0 + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bundle(tmp_path, *cohorts, policy=COVERED_DOC):
    facts, roles, ledger, prs = cohort_inputs(*cohorts)
    folder = tmp_path / "snapshots"
    folder.mkdir()
    for n, document in enumerate(snapshot_documents(facts, roles)):
        (folder / f"{n:03}.json").write_text(json.dumps(document))
    (tmp_path / "policy.json").write_text(json.dumps(policy))
    (tmp_path / "outcomes.json").write_text(json.dumps([{
        "attempt": dataclasses.asdict(key.attempt), "pr": prs[key], "kind": outcome.kind,
        "launched_at": outcome.launched_at, "ended_at": outcome.ended_at,
    } for key, outcome in ledger.items()]))
    return [
        "--project", PROJECT, "--policy", str(tmp_path / "policy.json"), "--outcomes", str(tmp_path / "outcomes.json"),
        "--window-start", utc(0), "--window-stop", utc(900), "--poll-seconds", "60", "--stale-after-seconds", "90",
    ], sorted(folder.glob("*.json"))


def run_cli(capsys, argv):
    assert replay_cli(argv) == 0
    return capsys.readouterr().out


def snapshot_args(paths):
    return [arg for path in paths for arg in ("--snapshot", str(path))]


def test_cli_report_is_byte_identical_across_runs_and_snapshot_order(tmp_path, capsys):
    argv, paths = bundle(tmp_path, *BETTER)
    by_folder = run_cli(capsys, [*argv, "--snapshots", str(tmp_path / "snapshots")])
    shuffled = paths[:]
    random.Random(7).shuffle(shuffled)

    assert shuffled != paths
    assert run_cli(capsys, [*argv, *snapshot_args(paths)]) == by_folder
    assert run_cli(capsys, [*argv, *snapshot_args(shuffled)]) == by_folder
    report = json.loads(by_folder)
    assert set(report) == {"inputs", "replay", "reconciliation", "promotion"}
    assert report["replay"]["spec"]["digest"] == COVERED_SPEC.digest
    assert report["replay"]["polls"] == {"observed": 16, "missed": 0, "largest_gap": 60.0}


def test_cli_frozen_digest_mismatch_exits_nonzero(tmp_path, capsys):
    argv, _ = bundle(tmp_path, *BETTER)
    argv += ["--snapshots", str(tmp_path / "snapshots")]

    assert json.loads(run_cli(capsys, [*argv, "--frozen-digest", COVERED_SPEC.digest]))["inputs"]
    with pytest.raises(SystemExit) as exit_:
        replay_cli([*argv, "--frozen-digest", dataclasses.replace(COVERED_SPEC, poll_seconds=30).digest])
    assert exit_.value.code == 2
    assert "frozen digest" in capsys.readouterr().err


def test_cli_report_redacts_lanes_runs_prs_and_project(tmp_path, capsys):
    argv, _ = bundle(tmp_path, *BETTER, ("slow-checkout-pass", 1, 1))
    text = run_cli(capsys, [*argv, "--snapshots", str(tmp_path / "snapshots"), "--source", "held-out"])

    for leak in ("lane-", "run-", "pr-", "secret", PROJECT, str(tmp_path)):
        assert leak not in text
    assert json.loads(text)["promotion"]["reasons"] == ["ambiguous-early-warnings"]


def test_cli_fixture_source_and_tiny_sample_are_insufficient(tmp_path, capsys):
    argv, _ = bundle(tmp_path, ("stall", 19, 2), *BETTER[1:])
    argv += ["--snapshots", str(tmp_path / "snapshots")]
    fixture = json.loads(run_cli(capsys, argv))["promotion"]
    held_out = json.loads(run_cli(capsys, [*argv, "--source", "held-out"]))["promotion"]

    assert (fixture["source"], fixture["decision"]) == ("fixture", "insufficient")
    assert fixture["reasons"] == ["fixture", "too-few-timeout-prs"]
    assert (held_out["decision"], held_out["reasons"]) == ("insufficient", ["too-few-timeout-prs"])
    assert held_out["prs"] == {"timeout": 19, "useful": 20}
    assert held_out["rules"]["stage"]["detected"] == {"prs": 19, "of": 19, "rate": 1.0, "wilson": [0.8318, 1.0]}
    assert held_out["rules"]["stage"]["false_warning"]["wilson"] == [0.0, 0.1611]


def test_cli_held_out_better_rule_promotes_and_abstain_holds(tmp_path, capsys):
    argv, _ = bundle(tmp_path, *BETTER)
    argv += ["--snapshots", str(tmp_path / "snapshots"), "--source", "held-out"]
    better = json.loads(run_cli(capsys, argv))["promotion"]
    (tmp_path / "policy.json").write_text(json.dumps(COVERED_DOC | {"entries": []}))
    abstain = json.loads(run_cli(capsys, argv))["promotion"]

    assert better == json.loads(json.dumps(judge(*BETTER)[1]))
    assert (better["decision"], better["reasons"]) == ("promote", [])
    assert (abstain["decision"], abstain["reasons"]) == ("hold", ABSTAINED)


@pytest.mark.parametrize(("blind", "policy"), [(19, covered(120)), (20, FULL_DOC)])
def test_cli_stage_rule_blind_on_healthy_returns_holds(tmp_path, capsys, blind, policy):
    cohorts = [("stall", 20, 1), ("unread-slow-boot-pass", 19, 1), ("slow-boot-pass", 1, 1)]
    if blind == 20:
        cohorts[1:] = [("slow-boot-pass", 20, 1)]
    argv, _ = bundle(tmp_path, *cohorts, policy=policy)
    argv += ["--snapshots", str(tmp_path / "snapshots")]
    held_out = json.loads(run_cli(capsys, [*argv, "--source", "held-out"]))["promotion"]
    fixture = json.loads(run_cli(capsys, argv))["promotion"]

    assert held_out["support"]["useful"]["lost_prs"] == {"stage": blind, "fixed": 0}
    assert (held_out["decision"], held_out["reasons"]) == ("hold", ["lost-useful-coverage", "too-few-matched-useful-prs"])
    assert (fixture["decision"], fixture["reasons"]) == ("insufficient", ["fixture"])

@pytest.mark.parametrize("seen_at", [61, 0])
def test_snapshot_fact_outside_its_snapshot_interval_is_rejected(seen_at):
    roles = {LANE: "head"}
    documents = snapshot_documents([fact(LANE, 0, M.RUNNER_ACCEPTED)], roles, offsets=(0, 60))
    documents[1]["attempts"][0]["facts"].append({"seen_at": T0 + seen_at, "fact": "CHECKOUT_DONE"})

    with pytest.raises(ValueError):
        load_snapshots(documents, PROJECT)


def test_snapshots_accept_repeated_facts_and_reject_conflicting_roles_or_times():
    roles = {LANE: "head"}
    documents = snapshot_documents(stuck_at_checkout(until=120), roles, offsets=(0, 60, 120))
    cumulative = [doc | {"attempts": [entry | {"facts": [f for d in documents[:n + 1] for f in d["attempts"][0]["facts"]]}
                                      for entry in doc["attempts"]]} for n, doc in enumerate(documents)]
    delta, repeated = load_snapshots(documents, PROJECT), load_snapshots(cumulative, PROJECT)

    assert delta == repeated and delta.ticks == tuple(ticks(0, 60, 120)) and len(delta.observations) == 7
    with pytest.raises(ValueError):
        load_snapshots([*documents, documents[0]], PROJECT)
    documents[1]["attempts"][0]["role"] = "regression"
    with pytest.raises(ValueError):
        load_snapshots(documents, PROJECT)


def test_cli_rejects_a_leaky_snapshot_without_echoing_paths(tmp_path, capsys):
    argv, paths = bundle(tmp_path, *BETTER)
    document = json.loads(paths[0].read_text())
    document["attempts"][0]["facts"].append({"seen_at": T0 + 30, "fact": "BUNDLE"})
    paths[0].write_text(json.dumps(document))

    with pytest.raises(SystemExit) as exit_:
        replay_cli([*argv, "--snapshots", str(tmp_path / "snapshots")])
    assert exit_.value.code == 2
    assert str(tmp_path) not in capsys.readouterr().err


def timeout_and_pass_replays(project_b=PROJECT):
    a = replay(FULL_SPEC, stuck_at_checkout(LANE), {LANE: "head"}, EVERY_MINUTE)
    b_spec = dataclasses.replace(FULL_SPEC, project=project_b)
    b_facts = [dataclasses.replace(o, key=StageKey(project_b, OTHER)) for o in stuck_at_checkout(OTHER, until=90)]
    b = replay(b_spec, [*b_facts, Observation(StageKey(project_b, OTHER), T0 + 90, M.BUNDLE)], {OTHER: "head"},
               EVERY_MINUTE)
    ledger = {StageKey(PROJECT, LANE): held("timeout", ended=840), StageKey(project_b, OTHER): held("pass", ended=600)}
    return a, b, ledger


def outcome_counts(reconciled):
    return {k: v for k, v in reconciled.report()["total"]["outcomes"].items() if v}


THIRD = Attempt("lane-third", "run-secret", 1, "claude-cloud")


@pytest.mark.parametrize("arrange", [
    lambda a, both: [a, a],
    lambda a, both: (r for r in [a, a]),
    lambda a, both: [a, both],
    lambda a, both: [both, a],
    lambda a, both: (r for r in [both, a]),
])
def test_a_duplicate_or_overlapping_replay_cannot_stand_in_for_a_missing_attempt(arrange):
    a, _, ledger = timeout_and_pass_replays()
    both = replay(FULL_SPEC, stuck_at_checkout(LANE), {LANE: "head", OTHER: "head"}, EVERY_MINUTE)
    ledger[StageKey(PROJECT, THIRD)] = held("active")
    replayed = sum(len(r.roles) for r in arrange(a, both))
    same_length = dict(list(ledger.items())[:replayed])

    with pytest.raises(ValueError) as caught:
        reconcile(arrange(a, both), same_length)
    assert "secret" not in str(caught.value) and PROJECT not in str(caught.value)


@pytest.mark.parametrize("order", [lambda a, b: [a, b], lambda a, b: [b, a], lambda a, b: (r for r in [b, a])])
def test_disjoint_replays_score_one_timeout_and_one_pass_in_any_order(order):
    a, b, ledger = timeout_and_pass_replays()

    assert outcome_counts(reconcile(order(a, b), ledger)) == {"timeout": 1, "pass": 1}


def test_the_same_attempt_in_separate_projects_or_sharing_components_stays_distinct():
    a, b, ledger = timeout_and_pass_replays(project_b="Owner/Elsewhere")
    assert outcome_counts(reconcile([b, a], ledger)) == {"timeout": 1, "pass": 1}

    siblings = [dataclasses.replace(LANE, attempt=2), dataclasses.replace(LANE, run_id="run-secret-2"),
                dataclasses.replace(LANE, runner="codex-cloud")]
    results = [replay(FULL_SPEC, stuck_at_checkout(LANE), {s: "head"}, EVERY_MINUTE) for s in [LANE, *siblings]]
    shared = {StageKey(PROJECT, s): held("timeout", ended=840) for s in [LANE, *siblings]}
    assert outcome_counts(reconcile(results, shared)) == {"timeout": 4}


def test_a_ledger_key_missing_or_surplus_is_rejected_even_when_totals_balance():
    a, b, ledger = timeout_and_pass_replays()
    wrong_project = {StageKey(PROJECT, LANE): ledger[StageKey(PROJECT, LANE)],
                     StageKey("Owner/Elsewhere", OTHER): ledger[StageKey(PROJECT, OTHER)]}
    other_attempt = {StageKey(PROJECT, LANE): ledger[StageKey(PROJECT, LANE)],
                     StageKey(PROJECT, dataclasses.replace(OTHER, attempt=2)): ledger[StageKey(PROJECT, OTHER)]}

    for bad in (wrong_project, other_attempt):
        with pytest.raises(ValueError) as caught:
            reconcile([a, b], bad)
        assert "secret" not in str(caught.value) and "Owner" not in str(caught.value)


def test_split_replays_report_the_same_groups_and_total_as_one_replay():
    a, b, ledger = timeout_and_pass_replays()
    facts = [*stuck_at_checkout(LANE), *stuck_at_checkout(OTHER, until=90), fact(OTHER, 90, M.BUNDLE)]
    joint = replay(FULL_SPEC, facts, {LANE: "head", OTHER: "head"}, EVERY_MINUTE)

    assert reconcile([a, b], ledger).report() == reconcile([joint], ledger).report()
