import hashlib
import json
import socket
import subprocess
import sys
import urllib.request
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path

import pytest

from lib.eval_build_trial import Attempt, Environment
from lib.eval_builder_challenge import (
    ARMS, OUTCOMES, REHEARSAL_SCENARIOS, AdjudicatedTrial, Adjudication, Budget, ChallengeRun, Control, Controls,
    DatedArtifact, FrozenRules, HoldoutCandidate, PinnedCase, Recommendation, decide_recommendation, pin_holdout,
    rehearse_offline, run_challenge, score_challenges,
)
from lib.eval_challenge_observation import ControlObservation, PytestControl
from lib.experiment_replay import WorkItem, _sha256, as_of_input
from lib.experiment_spec import AssignmentSubject

pytest_plugins = ["pytester"]

RULES = FrozenRules("reproduces the defect", "misses the defect or raises a false alarm", "declines on correct work")
BEFORE = "2026-12-12T00:29:59Z"
AFTER = "2026-12-15T00:30:01Z"


def candidate(ticket, *, at=AFTER, parent=None, initiative=None, **options):
    subject = AssignmentSubject("maxharris1/factory", str(ticket), initiative_id=initiative, parent_id=parent)
    work = WorkItem(f"maxharris1/factory#{ticket}", at, "Export one row per ticket", ("ac-1",))
    return HoldoutCandidate(subject, work, f"{ticket:040x}", at, **options)


APPROVED = candidate(1, at=BEFORE, parent="100")
REVISED = candidate(2, initiative="export")
HISTORY = {
    (APPROVED.work.id, APPROVED.first_revision): "approved",
    (REVISED.work.id, REVISED.first_revision): "revised",
}


def pin(*others, rules=RULES):
    return pin_holdout([*others, REVISED, APPROVED], rules, reveal_history=lambda _: HISTORY)


def test_holdout_pins_first_sibling_and_reserves_calibration_initiatives_before_selection():
    rows = [
        candidate(3, parent="100"),
        candidate(4, initiative="export"),
        candidate(5, initiative="training", at=BEFORE),
        candidate(6, initiative="training", calibration=True),
        candidate(7, initiative="training", calibration=True),
    ]
    pinned = pin(*rows)
    assert pinned == pin(*reversed(rows))
    assert [c.initiative for c in pinned.evaluation] == ["parent:maxharris1/factory:100", "initiative:export"]
    assert [c.work_id for c in pinned.calibration] == [rows[3].work.id]
    assert {e.work_id: e.reason for e in pinned.excluded} == {
        rows[0].work.id: "repeated-sibling", rows[1].work.id: "repeated-sibling",
        rows[2].work.id: "calibration-overlap", rows[4].work.id: "repeated-sibling",
    }


def test_holdout_excludes_discovery_and_inclusive_masked_window_even_across_timezones():
    discovery = [candidate(n) for n in (5550, 5549, 5554, 5555, 5552, 5553)]
    masked = [
        candidate(10, at="2026-12-11T19:30:00-05:00"),
        candidate(11, at="2026-12-13T12:00:00Z"),
        candidate(12, at="2026-12-15T00:30:00Z"),
    ]
    pinned = pin(*discovery, *masked)
    assert {e.work_id: e.reason for e in pinned.excluded} == {
        **{c.work.id: "discovery" for c in discovery},
        **{c.work.id: "masked-window" for c in masked},
    }


def test_holdout_excludes_siblings_of_exposed_initiatives_even_outside_study_dates():
    pinned = pin(
        candidate(3, at=BEFORE, parent="5550"),
        candidate(4, initiative="masked"),
        candidate(5550),
        candidate(5, at="2026-12-13T12:00:00Z", initiative="masked"),
    )
    assert [e.reason for e in pinned.excluded].count("exposed-initiative") == 2
    assert pinned.evaluation == pin().evaluation


def test_holdout_excludes_followups_retries_later_rounds_and_late_requirements():
    row = candidate(3)
    excluded = [
        (replace(row, follow_up=True), "follow-up"),
        (replace(row, subject=replace(row.subject, attempt=2)), "non-first-revision"),
        (replace(row, subject=replace(row.subject, round_number=2)), "non-first-revision"),
        (replace(row, first_revision="main"), "invalid-revision"),
        (replace(row, recorded_at=BEFORE), "input-after-as-of"),
    ]
    for case, reason in excluded:
        assert [e.reason for e in pin(case).excluded] == [reason]


def test_holdout_rejects_conflicting_pins_for_the_same_work_before_reveal():
    for conflict in (
        replace(APPROVED, first_revision="f" * 40),
        replace(APPROVED, subject=replace(APPROVED.subject, parent_id="other"), calibration=True),
    ):
        with pytest.raises(ValueError, match="conflicting"):
            pin_holdout([APPROVED, REVISED, conflict], RULES, reveal_history=lambda _: pytest.fail("revealed"))


def test_holdout_rejects_mismatched_work_and_undated_artifacts():
    with pytest.raises(ValueError, match="work id mismatch"):
        pin(replace(APPROVED, work=REVISED.work))
    undated = DatedArtifact("2026-12-11T08:00:00", APPROVED.first_revision, "diff", "unknown availability")
    with pytest.raises(ValueError, match="timezone"):
        pin(replace(APPROVED, artifacts=(undated,)))


def test_holdout_visible_inputs_only_include_first_revision_artifacts_available_at_handoff():
    diff = DatedArtifact(BEFORE, APPROVED.first_revision, "diff", "initial change")
    hidden = (
        replace(diff, recorded_at=AFTER, text="later fix"),
        replace(diff, revision="f" * 40, text="other revision"),
        replace(diff, kind="review", text="historical verdict"),
        replace(diff, kind="fix", text="repair"),
    )
    initial = replace(APPROVED, artifacts=(diff,))
    pinned = pin_holdout([replace(initial, artifacts=(diff, *hidden)), REVISED], RULES, reveal_history=lambda _: HISTORY)
    first = pinned.evaluation[0]
    assert first.inputs.ticket == APPROVED.work.ticket
    assert first.inputs.criteria == ("ac-1",)
    assert first.artifacts == (diff,)
    assert pinned == pin_holdout([initial, REVISED], RULES, reveal_history=lambda _: HISTORY)
    assert pinned.holdout_sha256 != pin().holdout_sha256


@pytest.mark.parametrize("field", ["pass_rule", "fail_rule", "abstention_rule"])
def test_holdout_seals_every_rule_before_revealing_history(field):
    seen = []

    def reveal(pinned):
        assert pinned.rules_sha256 == _sha256(asdict(RULES))
        assert len(pinned.holdout_sha256) == 64
        with pytest.raises(FrozenInstanceError):
            setattr(pinned.rules, field, "revised after reveal")
        seen.append(pinned)
        return HISTORY

    pinned = pin_holdout([APPROVED, REVISED], RULES, reveal_history=reveal)
    assert seen == [pinned]
    changed = pin(rules=replace(RULES, **{field: "different decision"}))
    assert changed.rules_sha256 != pinned.rules_sha256
    assert changed.holdout_sha256 != pinned.holdout_sha256
    with pytest.raises(ValueError, match="rule"):
        pin(rules=replace(RULES, **{field: " "}))


@pytest.mark.parametrize("outcome", ["approved", "revised"])
def test_holdout_requires_both_outcomes_on_evaluation_first_revisions_alone(outcome):
    calibration = candidate(3, calibration=True)
    history = dict.fromkeys(HISTORY, outcome)
    history[calibration.work.id, calibration.first_revision] = "approved" if outcome == "revised" else "revised"
    with pytest.raises(ValueError, match="approved and revised"):
        pin_holdout([APPROVED, REVISED, calibration], RULES, reveal_history=lambda _: history)


def test_holdout_history_must_cover_exact_revisions_and_cannot_change_the_pin():
    swapped = dict(zip(HISTORY, ("revised", "approved")))
    assert pin_holdout([APPROVED, REVISED], RULES, reveal_history=lambda _: swapped) == pin()
    changed = replace(REVISED, first_revision="e" * 40)
    with pytest.raises(ValueError, match="approved and revised"):
        pin_holdout([APPROVED, changed], RULES, reveal_history=lambda _: HISTORY)
    swapped[changed.work.id, changed.first_revision] = "approved"
    new_pin = pin_holdout([APPROVED, changed], RULES, reveal_history=lambda _: swapped)
    assert new_pin.holdout_sha256 != pin().holdout_sha256


RECORD = {"id": "app#9", "project": "app", "shipped_at": "2026-11-10T12:00:00Z", "outcome": "fixed"}
WORK = WorkItem("app#9", "2026-11-09T08:00:00Z", "Drop repeated ids and keep first-seen order.", ("keeps-order",))
ENV = Environment(
    "a" * 40, ("dedupe-v1",), ("model:opus", "compute:4cpu", "python3.12"), timeout_seconds=60, max_tokens=4000,
)
BUDGET = Budget(max_attempts=2, max_cost_usd=5.0)
IMPLEMENTATIONS = {
    "fixed": "def dedupe(xs):\n    return list(dict.fromkeys(xs))\n",
    "broken": "def dedupe(xs):\n    return sorted(set(xs))\n",
    "dropped": "def dedupe(xs):\n    return list(dict.fromkeys(xs))[:1]\n",
}
POSITIVE = Control("keeps-order", "fixed", defective=False)
ORDERING = Control("keeps-order", "broken", defective=True, condition="ordering")
FAILURE = Control("keeps-order", "dropped", defective=True, condition="failure")
BASELINE = ("def test_dedupe_removes_repeats():\n    assert dedupe([2, 2]) == [2]\n",)
GENERAL = "def test_dedupe_many_repeats():\n    assert dedupe([1, 1, 2, 2]) == [1, 2]\n"
TARGETED = "def test_dedupe_keeps_first_seen_order():\n    assert dedupe([3, 1, 3]) == [3, 1]\n"


def _exec_control(test, revision):
    scope = {}
    exec(IMPLEMENTATIONS[revision] + test, scope)
    tests = [fn for name, fn in scope.items() if name.startswith("test")]
    try:
        for fn in tests:
            fn()
    except AssertionError:
        return ControlObservation(len(tests), ("fail",), 0.1, False)
    return ControlObservation(len(tests), ("pass",) * len(tests), 0.1, False)


CONTROLS = Controls("dedupe-controls-v1", (POSITIVE, ORDERING), _exec_control)


def runner(**arms):
    def run(arm, request):
        return arms[arm](request) if callable(arms[arm]) else arms[arm]
    return run


def proposal(test, condition=None, cost=1.0, report=""):
    return ChallengeRun((Attempt(1, cost, test),), condition, report)


def challenge(
    general=proposal(GENERAL), targeted=proposal(TARGETED, "ordering"), controls=CONTROLS, env=ENV, baseline=BASELINE,
):
    return run_challenge(RECORD, WORK, env, BUDGET, controls, baseline, runner(general=general, targeted=targeted))


def verdict(test, condition="ordering", arm="targeted", **options):
    return challenge(**{arm: proposal(test, condition)}, **options)["arms"][arm]["verdict"]


def test_both_arms_get_identical_blind_requests_and_matched_limits():
    requests = {}

    def seen(arm, run):
        return lambda request: requests.setdefault(arm, request) and run

    result = challenge(seen("general", proposal(GENERAL)), seen("targeted", proposal(TARGETED, "ordering")))
    assert json.loads(json.dumps(result)) == result
    assert requests["general"] == requests["targeted"] and requests["general"].environment == ENV
    visible = repr(requests["general"])
    assert all(hidden not in visible for hidden in ("broken", "dedupe-controls-v1", "outcome"))
    assert {k: result[k] for k in ("base_revision", "model", "compute", "max_tokens", "timeout_seconds", "budget")} == {
        "base_revision": "a" * 40, "model": "model:opus", "compute": "compute:4cpu", "max_tokens": 4000,
        "timeout_seconds": 60, "budget": {"max_attempts": 2, "max_cost_usd": 5.0},
    }
    general, targeted = result["arms"]["general"], result["arms"]["targeted"]
    assert (general["verdict"], targeted["verdict"], targeted["hit"]) == ("vacuous", "hit", True)
    assert targeted["condition"] == "ordering" and targeted["spent_usd"] == 1.2
    assert targeted["identity"] == {"status": "distinct", "reason": None}
    assert [(c["control"], c["condition"], c["expected"], c["observed"], c["collected"]) for c in targeted["checks"]] == [
        ("positive", None, "pass", "pass", 1), ("negative", "ordering", "fail", "fail", 1),
    ]
    assert [(c["control"], c["observed"]) for c in general["checks"]] == [("positive", "pass"), ("negative", "pass")]


@pytest.mark.parametrize("env, match", [
    (replace(ENV, tools=("compute:4cpu",)), "model"),
    (replace(ENV, tools=("model:opus", "model:sonnet", "compute:4cpu")), "model"),
    (replace(ENV, tools=("model: ", "compute:4cpu")), "model"),
    (replace(ENV, tools=("model:opus",)), "compute"),
    (replace(ENV, fixtures=("broken",)), "hidden control"),
    (replace(ENV, base_revision="fixed"), "hidden control"),
])
def test_unmatched_limits_or_leaked_controls_are_rejected_before_either_arm_runs(env, match):
    calls = []
    with pytest.raises(ValueError, match=match):
        run_challenge(RECORD, WORK, env, BUDGET, CONTROLS, BASELINE, lambda arm, request: calls.append(arm))
    assert calls == []


FIRST_KEPT = "def test_first_kept():\n    assert dedupe([3, 1, 3])[0] == 3\n"
KEEPS_BOTH = "def test_keeps_both():\n    assert len(dedupe([1, 2])) == 2\n"


def test_general_arm_hits_only_when_it_detects_every_negative_control():
    both = replace(CONTROLS, cases=(POSITIVE, ORDERING, FAILURE))
    assert verdict(FIRST_KEPT, None, "general", controls=both) == "miss"
    assert verdict(KEEPS_BOTH, None, "general", controls=both) == "miss"
    assert verdict(TARGETED, None, "general", controls=both) == "hit"


def test_targeted_arm_is_scored_only_on_its_named_condition():
    both = replace(CONTROLS, cases=(POSITIVE, ORDERING, FAILURE))
    assert verdict(FIRST_KEPT, "ordering", controls=both) == "hit"
    assert verdict(KEEPS_BOTH, "failure", controls=both) == "hit"
    assert verdict(FIRST_KEPT, "failure", controls=both) == "miss"
    assert verdict(KEEPS_BOTH, "ordering", controls=both) == "miss"


@pytest.mark.parametrize("test, expected", [
    ("def test_always_passes():\n    pass\n", "vacuous"),
    ("def test_always_fails():\n    assert False\n", "false-alarm"),
    ("def test_sorted():\n    assert dedupe([3, 1, 3]) == [1, 3]\n", "false-alarm"),
    (GENERAL + "\n\n" + TARGETED, "unscorable-identity"),
    ("def helper():\n    assert dedupe([3, 1, 3]) == [3, 1]\n", "unscorable-identity"),
    ('def test_renamed():\n    """Same check."""\n    assert dedupe( [2,2] ) == [2]\n', "renamed-duplicate"),
])
def test_wrong_vacuous_duplicate_or_unscorable_tests_earn_no_hit(test, expected):
    assert verdict(test) == expected


@pytest.mark.parametrize("arm, condition", [
    ("targeted", None), ("targeted", "load"), ("targeted", "ordering,timing"), ("targeted", ["ordering"]),
    ("targeted", "timing"), ("general", "timing"),
])
def test_targeted_arm_names_one_condition_with_a_control_and_general_names_none(arm, condition):
    assert verdict(TARGETED, condition, arm) == "invalid-condition"


@pytest.mark.parametrize("run, expected", [
    (ChallengeRun(tuple(Attempt(n, 1.0, TARGETED) for n in (1, 2, 3)), "ordering"), "over-budget"),
    (proposal(TARGETED, "ordering", cost=5.01), "over-budget"),
    (proposal(TARGETED, "ordering", cost=None), "unknown-spend"),
    (ChallengeRun((Attempt(1, 1.0, TARGETED), Attempt(2, None, TARGETED)), "ordering"), "unknown-spend"),
])
def test_unknown_or_excess_spend_earns_no_hit(run, expected):
    assert challenge(targeted=run)["arms"]["targeted"]["verdict"] == expected


def test_equal_spend_at_the_ceiling_is_within_budget_for_both_arms():
    def arm(first, second, test, condition=None):
        return ChallengeRun((Attempt(1, first, test), Attempt(2, second, test)), condition)

    general = "def test_all():\n    assert dedupe([3, 1, 3]) == [3, 1]\n"
    result = run_challenge(
        RECORD, WORK, ENV, Budget(2, 0.50), CONTROLS, BASELINE,
        runner(general=arm(0.15, 0.15, general), targeted=arm(0.10, 0.20, TARGETED, "ordering")),
    )
    assert [(a["spent_usd"], a["verdict"]) for a in result["arms"].values()] == [(0.5, "hit"), (0.5, "hit")]


@pytest.mark.parametrize("call, failure", [
    (0, TimeoutError()), (2, TimeoutError()),
    (0, ControlObservation(2, ("pass", "pass"), 0.1, False)), (2, ControlObservation(2, ("pass", "pass"), 0.1, False)),
])
def test_identical_sources_keep_each_arms_own_control_evidence(call, failure):
    calls = []

    def observe(test, revision):
        calls.append(revision)
        if len(calls) - 1 == call:
            if isinstance(failure, Exception):
                raise failure
            return failure
        return _exec_control(test, revision)

    result = challenge(general=proposal(TARGETED), controls=replace(CONTROLS, observe=observe))
    broken, intact = ("general", "targeted") if call == 0 else ("targeted", "general")
    assert result["arms"][broken]["verdict"] == "unscorable-execution"
    assert [(c["observed"], c["collected"]) for c in result["arms"][broken]["checks"]] == [
        (None, 2 if isinstance(failure, ControlObservation) else None), (None, None),
    ]
    assert result["arms"][intact]["verdict"] == "hit"
    assert [(c["observed"], c["collected"]) for c in result["arms"][intact]["checks"]] == [("pass", 1), ("fail", 1)]


@pytest.mark.parametrize("attempt_cost, observation_costs, spent, expected", [
    (1.0, {"fixed": 0.1, "broken": 0.1}, 1.2, "hit"),
    (1.0, {"fixed": 0.1, "broken": None}, None, "unknown-spend"),
    (1.0, {"fixed": 2.5, "broken": 2.5}, 6.0, "over-budget"),
    (4.8, {"fixed": 0.1, "broken": 0.1}, 5.0, "hit"),
    (4.8, {"fixed": 0.1, "broken": 0.11}, 5.01, "over-budget"),
])
def test_control_observation_costs_count_toward_spend_and_budget(attempt_cost, observation_costs, spent, expected):
    def observe(test, revision):
        return replace(_exec_control(test, revision), cost_usd=observation_costs[revision])

    result = challenge(targeted=proposal(TARGETED, "ordering", cost=attempt_cost), controls=replace(CONTROLS, observe=observe))
    targeted = result["arms"]["targeted"]
    assert (targeted["spent_usd"], targeted["verdict"]) == (spent, expected)


def test_report_length_never_changes_the_result():
    assert challenge(targeted=proposal(TARGETED, "ordering", report="x" * 10_000)) == challenge()


def test_runner_failures_earn_no_hit():
    def crash(request):
        raise RuntimeError("worker down")

    def slow(request):
        raise TimeoutError

    assert challenge(general=crash)["arms"]["general"]["verdict"] == "setup_failure"
    assert challenge(general=slow)["arms"]["general"]["verdict"] == "timeout"
    failed = ChallengeRun((Attempt(1, 1.0, None, "product_failure"),), "ordering")
    assert challenge(targeted=failed)["arms"]["targeted"]["verdict"] == "product_failure"


@pytest.mark.parametrize("observation", [
    ControlObservation(2, ("pass", "pass"), 0.1, False),
    ControlObservation(None, ("fail",), 0.1, False),
    ControlObservation(1, ("fail",), 0.1, True),
    ControlObservation(1, (), 0.1, False),
])
def test_incomplete_execution_evidence_earns_no_hit_for_either_arm(observation):
    def observe(test, revision):
        return observation if revision == "broken" else _exec_control(test, revision)

    result = challenge(controls=replace(CONTROLS, observe=observe))
    assert {arm["verdict"] for arm in result["arms"].values()} == {"unscorable-execution"}
    assert result["arms"]["targeted"]["checks"][1]["observed"] is None


def test_a_crashing_control_runner_earns_no_hit():
    def observe(test, revision):
        raise OSError("sandbox gone")

    result = challenge(controls=replace(CONTROLS, observe=observe))
    assert {arm["verdict"] for arm in result["arms"].values()} == {"unscorable-execution"}


def test_an_unscorable_baseline_earns_no_hit_for_either_arm():
    result = challenge(baseline=(*BASELINE, "def test_bad(:"))
    assert {arm["verdict"] for arm in result["arms"].values()} == {"unscorable-identity"}
    assert result["arms"]["targeted"]["identity"]["reason"].startswith("baseline[1]:")


def test_hidden_controls_need_both_kinds_and_one_valid_condition_each():
    for cases in ((POSITIVE,), (ORDERING,)):
        with pytest.raises(ValueError, match="positive and a negative"):
            challenge(controls=replace(CONTROLS, cases=cases))
    for cases in (
        (POSITIVE, replace(ORDERING, condition=None)),
        (POSITIVE, replace(ORDERING, condition="load")),
        (replace(POSITIVE, condition="ordering"), ORDERING),
        (POSITIVE, ORDERING, replace(ORDERING, condition="timing")),
    ):
        with pytest.raises(ValueError, match="condition"):
            challenge(controls=replace(CONTROLS, cases=cases))


@pytest.fixture
def pytest_controls(pytester):
    def observe(test, revision):
        pytester.makepyfile(test_proposal=IMPLEMENTATIONS[revision] + test)
        control = PytestControl()
        pytester.runpytest_inprocess(
            "--disable-plugin-autoload", "--confcutdir=.", "-p", "no:cacheprovider", plugins=[control],
        )
        return control.observation(cost_usd=0.1)

    return replace(CONTROLS, observe=observe)


KEYWORD = "def check(xs):\n    assert dedupe(xs) == [3, 1]\n\n\ndef test_old():\n    check(xs=[3, 1, 3])\n"


def test_end_to_end_a_consistent_keyword_rename_earns_no_hit(pytest_controls):
    renamed = KEYWORD.replace("test_old", "test_new").replace("xs", "items")
    result = challenge(targeted=proposal(renamed, "ordering"), controls=pytest_controls, baseline=(KEYWORD,))
    targeted = result["arms"]["targeted"]
    assert [c["observed"] for c in targeted["checks"]] == ["pass", "fail"]
    assert (targeted["verdict"], targeted["identity"]["status"]) == ("renamed-duplicate", "duplicate")


def test_end_to_end_external_fixture_expansion_earns_no_hit(pytester, pytest_controls):
    pytester.makeconftest("""
        import pytest

        @pytest.fixture(params=[[3, 1, 3], [1, 1, 2]])
        def xs(request):
            return request.param
    """)
    test = "def test_order(xs):\n    assert dedupe(xs)[0] == xs[0]\n"
    result = challenge(targeted=proposal(test, "ordering"), controls=pytest_controls)
    targeted = result["arms"]["targeted"]
    assert targeted["identity"]["status"] == "distinct"
    assert targeted["checks"][0]["collected"] == 2
    assert (targeted["verdict"], targeted["hit"]) == ("unscorable-execution", False)


@pytest.mark.parametrize("name", ["TEST_INPUT", "INPUT"])
def test_end_to_end_a_new_test_that_separates_the_controls_hits_with_either_constant_spelling(pytest_controls, name):
    test = f"{name} = [3, 1, 3]\n\n\ndef test_order():\n    assert dedupe({name}) == [3, 1]\n"
    result = challenge(targeted=proposal(test, "ordering"), controls=pytest_controls)
    targeted = result["arms"]["targeted"]
    assert [(c["expected"], c["observed"], c["collected"]) for c in targeted["checks"]] == [
        ("pass", "pass", 1), ("fail", "fail", 1),
    ]
    assert (result["arms"]["general"]["verdict"], targeted["verdict"]) == ("vacuous", "hit")


def test_end_to_end_identity_describes_the_test_each_arm_executed_when_the_runner_reuses_its_attempts(pytest_controls):
    renamed = KEYWORD.replace("test_old", "test_new").replace("xs", "items")
    shared = []

    def reuse(test, condition=None):
        def run(request):
            shared[:] = [Attempt(1, 1.0, test)]
            return ChallengeRun(shared, condition)
        return run

    result = challenge(
        general=reuse(renamed), targeted=reuse(TARGETED, "ordering"), controls=pytest_controls, baseline=(KEYWORD,),
    )
    general = result["arms"]["general"]
    assert [c["observed"] for c in general["checks"]] == ["pass", "fail"]
    assert general["attempts"][0]["artifact_sha256"] == _sha256(renamed)
    assert (general["verdict"], general["identity"]["status"]) == ("renamed-duplicate", "duplicate")
    assert result["arms"]["targeted"]["verdict"] == "hit"


FLAGS = ControlObservation(1, ("fail",), 0.1, False)
PASSES = ControlObservation(1, ("pass",), 0.1, False)
PINNED = PinnedCase(WORK.id, "initiative:a", "b" * 40, WORK.recorded_at, as_of_input(RECORD, WORK), ())


def trial(initiative="a", defective=True, general=FLAGS, targeted=FLAGS, result=None, seconds=(30.0, 40.0), number=9):
    work_id = f"app#{number}"
    case = replace(PINNED, work_id=work_id, initiative=f"initiative:{initiative}")
    evidence = Adjudication(case.first_revision, defective, "reproduction", "dedupe([3, 1, 3]) returned [1, 3]")
    return AdjudicatedTrial(
        case, evidence, {**(result or challenge()), "id": work_id},
        {"general": general, "targeted": targeted}, dict(zip(ARMS, seconds)),
    )


def outcomes(report):
    return [(row["arms"]["general"]["outcome"], row["arms"]["targeted"]["outcome"]) for row in report["trials"]]


@pytest.mark.parametrize("evidence", ["historical_approval", "reviewer_agreement", "approved", ""])
def test_neither_approval_nor_reviewer_agreement_adjudicates_behavior(evidence):
    with pytest.raises(ValueError, match="evidence"):
        Adjudication("b" * 40, False, evidence, "reviewer approved the change")


@pytest.mark.parametrize("defective, detail", [(1, "observed"), (True, " ")])
def test_an_adjudication_needs_a_defect_label_and_the_observed_behavior(defective, detail):
    with pytest.raises(ValueError, match="observed behavior"):
        Adjudication("b" * 40, defective, "hidden_test", detail)


def test_adjudication_must_describe_the_pinned_first_revision_of_the_scored_work():
    good = trial()
    for bad in (replace(good, adjudication=replace(good.adjudication, revision="c" * 40)),
                replace(good, challenge={**good.challenge, "id": "app#10"})):
        with pytest.raises(ValueError, match="first revision"):
            score_challenges([bad])


def test_every_arm_lands_in_one_adjudicated_outcome_with_its_spend_time_and_repeats():
    timed_out = challenge(targeted=lambda request: (_ for _ in ()).throw(TimeoutError))
    retried = challenge(targeted=ChallengeRun((Attempt(1, 1.0, TARGETED), Attempt(2, 1.0, TARGETED)), "ordering"))
    report = score_challenges([
        trial("a", True),
        trial("b", False, general=PASSES, targeted=FLAGS, number=10),
        trial("c", True, general=PASSES, targeted=None, result=timed_out, seconds=(30.0, None), number=11),
        trial("d", False, general=PASSES, targeted=PASSES, result=retried, number=12),
    ])
    assert outcomes(report) == [
        ("missed_defect", "caught"), ("correct_abstention", "false_alarm"),
        ("missed_defect", "incomplete"), ("correct_abstention", "correct_abstention"),
    ]
    general, targeted = report["arms"]["general"], report["arms"]["targeted"]
    assert general == {
        "outcomes": {**dict.fromkeys(OUTCOMES, 0), "missed_defect": 2, "correct_abstention": 2},
        "spent_usd": 5.2, "seconds": 120.0, "repeats": 0,
    }
    assert targeted["outcomes"] == {
        **dict.fromkeys(OUTCOMES, 0), "caught": 1, "false_alarm": 1, "incomplete": 1, "correct_abstention": 1,
    }
    assert (targeted["spent_usd"], targeted["seconds"], targeted["repeats"]) == (None, None, 1)
    assert report["trials"][3]["arms"]["targeted"] == {
        "outcome": "correct_abstention", "spent_usd": 2.3, "seconds": 40.0, "repeats": 1,
    }
    assert json.loads(json.dumps(report)) == report


def test_an_unavailable_checker_is_never_credited_as_a_correct_abstention():
    crashed = ControlObservation(1, ("pass",), 0.1, True)

    def unscorable(test, revision):
        raise OSError("sandbox gone")

    report = score_challenges([
        trial("a", False, general=None, targeted=crashed),
        trial("b", False, general=PASSES, targeted=PASSES, result=challenge(controls=replace(CONTROLS, observe=unscorable))),
    ])
    assert outcomes(report) == [("checker_unavailable",) * 2] * 2
    assert report["paired"]["correct_abstention"]["pairs"] == 2
    assert {arm["outcomes"]["correct_abstention"] for arm in report["arms"].values()} == {0}


def test_paired_differences_count_each_independent_initiative_once():
    units = [trial(name, True, number=n) for n, name in enumerate("abcdef")]
    siblings = [trial(name, False, general=FLAGS, targeted=PASSES, number=10 + n) for n, name in enumerate("abcdef")]
    report = score_challenges(units + siblings)
    assert report["initiatives"] == 6 and report["difference"] == "targeted minus general"
    caught = report["paired"]["caught"]
    assert (caught["pairs"], caught["effect"], caught["estimator"]) == (6, 1.0, "paired-binary-exact")
    assert caught["ci"][0] > 0
    assert report["paired"]["false_alarm"]["effect"] == -1.0
    assert report["paired"]["seconds"] == {
        "pairs": 6, "estimator": "paired-normal", "effect": 10.0, "ci": [10.0, 10.0], "standard_error": 0.0,
    }
    assert score_challenges(units)["paired"]["caught"] == caught
    assert score_challenges(units[:5])["paired"]["caught"]["ci"][0] < 0


def _powered_trials(defective_count=12, correct_count=6, *, general_hit=False, targeted_hit=True, targeted_fa=False):
    gen_run = proposal(TARGETED if general_hit else GENERAL)
    tgt_run = proposal(TARGETED if targeted_hit else GENERAL, "ordering")
    defective_result = challenge(general=gen_run, targeted=tgt_run)
    fa_run = proposal("def test_sorted():\n    assert dedupe([3, 1, 3]) == [1, 3]\n", "ordering")
    correct_result = challenge(
        general=proposal(GENERAL), targeted=fa_run if targeted_fa else proposal(TARGETED, "ordering"),
    )
    rows = [
        trial(
            f"d{i}", True, general=FLAGS if general_hit else PASSES, targeted=FLAGS if targeted_hit else PASSES,
            result=defective_result, number=100 + i,
        )
        for i in range(defective_count)
    ]
    rows += [
        trial(
            f"c{i}", False, general=PASSES, targeted=FLAGS if targeted_fa else PASSES,
            result=correct_result, number=200 + i,
        )
        for i in range(correct_count)
    ]
    return rows


def test_rehearse_offline_runs_all_four_deterministic_scenarios():
    first = rehearse_offline()
    second = rehearse_offline()
    assert first == second
    assert json.loads(json.dumps(first)) == first
    assert first["mode"] == "offline-rehearsal"
    assert first["worker_calls"] == 0
    assert first["prompts_modified"] is False
    assert len(first["holdout"]["rules_sha256"]) == 64
    assert len(first["holdout"]["holdout_sha256"]) == 64
    assert first["holdout"]["evaluation"] == 18
    assert first["holdout"]["calibration"] >= 1
    assert first["holdout"]["excluded"] >= 3
    assert tuple(first["scenarios"]) == REHEARSAL_SCENARIOS == (
        "real_benefit", "no_change", "false_alarm", "tool_failure",
    )

    benefit = first["scenarios"]["real_benefit"]
    assert benefit["recommendation"]["decision"] == "adopt_targeted"
    assert benefit["recommendation"]["withheld"] is False
    assert benefit["recommendation"]["budget_complete"] is True
    assert benefit["recommendation"]["applied"] is False
    assert benefit["report"]["paired"]["caught"]["effect"] == 1.0
    assert benefit["report"]["paired"]["caught"]["ci"][0] > 0
    assert benefit["report"]["paired"]["false_alarm"]["effect"] == 0.0

    no_change = first["scenarios"]["no_change"]
    assert no_change["recommendation"]["decision"] == "keep_general"
    assert no_change["recommendation"]["withheld"] is False
    assert no_change["recommendation"]["reasons"] == ["no-useful-gain"]
    assert no_change["report"]["paired"]["caught"]["effect"] == 0.0
    assert no_change["report"]["paired"]["false_alarm"]["effect"] == 0.0

    false_alarm = first["scenarios"]["false_alarm"]
    assert false_alarm["recommendation"]["decision"] == "reject_targeted"
    assert false_alarm["recommendation"]["withheld"] is False
    assert false_alarm["recommendation"]["reasons"] == ["false-alarm-increase"]
    assert false_alarm["report"]["paired"]["false_alarm"]["effect"] == 1.0
    assert false_alarm["report"]["paired"]["false_alarm"]["ci"][0] > 0
    assert false_alarm["report"]["arms"]["targeted"]["outcomes"]["false_alarm"] == 6

    failure = first["scenarios"]["tool_failure"]
    assert failure["recommendation"]["decision"] == "withhold"
    assert failure["recommendation"]["withheld"] is True
    assert failure["recommendation"]["budget_complete"] is False
    assert "checker-unavailable" in failure["recommendation"]["reasons"]
    assert "incomplete-attempts" in failure["recommendation"]["reasons"]
    assert failure["report"]["arms"]["targeted"]["outcomes"]["checker_unavailable"] > 0
    assert failure["report"]["arms"]["targeted"]["outcomes"]["correct_abstention"] < 6


def test_rehearse_offline_selects_named_scenarios_and_rejects_unknown():
    full = rehearse_offline()
    subset = rehearse_offline(["real_benefit", "tool_failure", "real_benefit"])
    assert list(subset["scenarios"]) == ["real_benefit", "tool_failure"]
    assert subset["scenarios"]["real_benefit"] == full["scenarios"]["real_benefit"]
    assert subset["scenarios"]["tool_failure"] == full["scenarios"]["tool_failure"]
    for bad in ([], ["unknown"], "real_benefit"):
        with pytest.raises(ValueError, match="scenario"):
            rehearse_offline(bad)


def test_decide_recommendation_withholds_underpowered_or_uncertain_results():
    empty = decide_recommendation(score_challenges([]))
    assert empty.decision == "withhold" and "no-uncertainty-estimate" in empty.reasons

    underpowered = decide_recommendation(score_challenges(_powered_trials(5, 2)))
    assert isinstance(underpowered, Recommendation)
    assert underpowered.decision == "withhold" and underpowered.withheld is True
    assert "underpowered:initiatives" in underpowered.reasons
    assert "underpowered:defective-initiatives" in underpowered.reasons

    low_defective = decide_recommendation(score_challenges(_powered_trials(5, 3)))
    assert low_defective.decision == "withhold"
    assert "underpowered:defective-initiatives" in low_defective.reasons

    low_correct = decide_recommendation(score_challenges(_powered_trials(7, 1)))
    assert low_correct.decision == "withhold"
    assert "underpowered:correct-initiatives" in low_correct.reasons

    tie_result = challenge(targeted=proposal(GENERAL, "ordering"))
    mixed = _powered_trials(3, 6) + [
        trial(f"m{i}", True, general=PASSES, targeted=PASSES, result=tie_result, number=300 + i)
        for i in range(9)
    ]
    uncertain = decide_recommendation(score_challenges(mixed))
    assert uncertain.decision == "withhold" and uncertain.reasons == ("effect-uncertain",)

    worse = decide_recommendation(score_challenges(_powered_trials(12, 6, general_hit=True, targeted_hit=False)))
    assert worse.decision == "reject_targeted" and worse.reasons == ("lower-defect-catch",)


def test_decide_recommendation_withholds_unconfirmed_false_alarm_increases():
    def with_one_false_alarm(rows):
        fa_row = _powered_trials(6, 2, targeted_fa=True)[-1]
        patched = replace(fa_row, case=rows[-1].case, challenge={**fa_row.challenge, "id": rows[-1].case.work_id})
        return [*rows[:-1], patched]

    tied_one_fa = decide_recommendation(
        score_challenges(with_one_false_alarm(_powered_trials(6, 2, targeted_hit=False)))
    )
    assert tied_one_fa.decision == "withhold" and tied_one_fa.withheld is True
    assert tied_one_fa.reasons == ("false-alarm-uncertain", "effect-uncertain")

    tied_two_fa = decide_recommendation(score_challenges(_powered_trials(6, 2, targeted_hit=False, targeted_fa=True)))
    assert tied_two_fa.decision == "withhold" and tied_two_fa.withheld is True
    assert tied_two_fa.reasons == ("false-alarm-uncertain", "effect-uncertain")

    gain_one_fa = decide_recommendation(
        score_challenges(with_one_false_alarm(_powered_trials(12, 2, targeted_hit=True)))
    )
    assert gain_one_fa.decision == "withhold" and gain_one_fa.withheld is True
    assert gain_one_fa.reasons == ("false-alarm-uncertain",)

    no_gain_one_fa = decide_recommendation(
        score_challenges(with_one_false_alarm(_powered_trials(12, 2, targeted_hit=False)))
    )
    assert no_gain_one_fa.decision == "withhold" and no_gain_one_fa.withheld is True
    assert no_gain_one_fa.reasons == ("false-alarm-uncertain",)

    powered_fa_report = score_challenges(_powered_trials(12, 6, targeted_hit=True, targeted_fa=True))
    assert decide_recommendation(powered_fa_report).decision == "reject_targeted"
    assert decide_recommendation(powered_fa_report).reasons == ("false-alarm-increase",)
    straddling_cap = decide_recommendation(powered_fa_report, max_false_alarm_increase=0.1)
    assert straddling_cap.decision == "withhold" and straddling_cap.reasons == ("false-alarm-uncertain",)

    worse_one_fa = decide_recommendation(
        score_challenges(with_one_false_alarm(_powered_trials(12, 2, general_hit=True, targeted_hit=False)))
    )
    assert worse_one_fa.decision == "reject_targeted" and worse_one_fa.reasons == ("lower-defect-catch",)

    both_worse = decide_recommendation(
        score_challenges(_powered_trials(12, 6, general_hit=True, targeted_hit=False, targeted_fa=True))
    )
    assert both_worse.decision == "reject_targeted"
    assert both_worse.reasons == ("false-alarm-increase", "lower-defect-catch")


def test_decide_recommendation_withholds_incomplete_budgets_outages_and_rule_drift():
    rows = _powered_trials(12, 6)
    base_report = score_challenges(rows)
    assert decide_recommendation(base_report).decision == "adopt_targeted"

    unknown_spend = {**challenge(targeted=proposal(TARGETED, "ordering", cost=None)), "id": rows[0].case.work_id}
    missing_spend = score_challenges([replace(rows[0], challenge=unknown_spend), *rows[1:]])
    rec_spend = decide_recommendation(missing_spend)
    assert rec_spend.decision == "withhold" and rec_spend.budget_complete is False
    assert "incomplete-budget:missing-spend" in rec_spend.reasons

    missing_time = score_challenges([
        replace(rows[0], seconds={"general": 30.0, "targeted": None}),
        *rows[1:],
    ])
    rec_time = decide_recommendation(missing_time)
    assert rec_time.decision == "withhold" and rec_time.budget_complete is False
    assert "incomplete-budget:missing-time" in rec_time.reasons

    timeout_result = {
        **challenge(targeted=lambda request: (_ for _ in ()).throw(TimeoutError)), "id": rows[0].case.work_id,
    }
    timed_out = score_challenges([
        replace(rows[0], challenge=timeout_result, probes={"general": PASSES, "targeted": None}),
        *rows[1:],
    ])
    rec_incomplete = decide_recommendation(timed_out)
    assert rec_incomplete.decision == "withhold" and rec_incomplete.budget_complete is False
    assert "incomplete-attempts" in rec_incomplete.reasons

    shortfall_init = decide_recommendation(base_report, planned_initiatives=20)
    assert shortfall_init.decision == "withhold" and shortfall_init.budget_complete is False
    assert "incomplete-budget:planned-shortfall" in shortfall_init.reasons

    shortfall_cases = decide_recommendation(base_report, planned_cases=20)
    assert shortfall_cases.decision == "withhold" and shortfall_cases.budget_complete is False
    assert "incomplete-budget:planned-shortfall" in shortfall_cases.reasons

    outage = score_challenges([replace(rows[-1], probes={"general": PASSES, "targeted": None}), *rows[:-1]])
    rec_outage = decide_recommendation(outage)
    assert rec_outage.decision == "withhold" and "checker-unavailable" in rec_outage.reasons

    drift = decide_recommendation(base_report, expected_rules_sha256="a" * 64, rules_sha256="b" * 64)
    assert drift.decision == "withhold" and "rules-mismatch" in drift.reasons

    for bad_kwargs in (
        {"min_initiatives": 1}, {"min_defective": True}, {"min_correct": 1},
        {"min_catch_gain": 0.0}, {"max_false_alarm_increase": -0.1}, {"planned_initiatives": 0},
    ):
        with pytest.raises(ValueError):
            decide_recommendation(base_report, **bad_kwargs)


def test_cli_default_invocation_runs_offline_without_worker_calls_or_prompt_changes(monkeypatch, capsys):
    root = Path(__file__).resolve().parents[1]
    skills_dir = root / "skills"

    def digest_tree(directory: Path) -> dict[str, str]:
        return {
            path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        }

    before_skills = digest_tree(skills_dir)

    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "builder_challenge.py")],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload == rehearse_offline()
    assert payload["worker_calls"] == 0 and payload["prompts_modified"] is False
    assert digest_tree(skills_dir) == before_skills

    from scripts import builder_challenge as cli

    def forbid(*args, **kwargs):
        raise AssertionError("offline CLI must never invoke subprocesses or network sockets")

    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(subprocess, "run", forbid)
    monkeypatch.setattr(socket, "create_connection", forbid)
    monkeypatch.setattr(urllib.request, "urlopen", forbid)

    assert cli.main([]) == 0
    assert json.loads(capsys.readouterr().out) == payload

    assert cli.main(["--list-scenarios"]) == 0
    assert json.loads(capsys.readouterr().out) == {"scenarios": list(REHEARSAL_SCENARIOS)}

    assert cli.main(["--scenario", "real_benefit"]) == 0
    single = json.loads(capsys.readouterr().out)
    assert list(single["scenarios"]) == ["real_benefit"]
    assert single["scenarios"]["real_benefit"] == payload["scenarios"]["real_benefit"]

    with pytest.raises(SystemExit) as exc:
        cli.main(["--scenario", "nonexistent"])
    assert exc.value.code == 2
