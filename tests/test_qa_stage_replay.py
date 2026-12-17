from __future__ import annotations

import dataclasses
import json

import pytest

from lib.qa_lane_progress import Attempt, Milestone, ProviderState, ReadTally, StopReply
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_clock import Observation, StageKey
from lib.qa_stage_replay import ReplaySpec, replay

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
