import json
from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from lib.eval_build_trial import Attempt, Environment, Observation
from lib.eval_builder_challenge import (
    Budget, ChallengeRun, Control, Controls, DatedArtifact, FrozenRules, HoldoutCandidate, pin_holdout, run_challenge,
)
from lib.experiment_replay import WorkItem, _sha256
from lib.experiment_spec import AssignmentSubject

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


RECORD = {"id": "app#9", "project": "app", "shipped_at": "2026-11-10T12:00:00Z"}
WORK = WorkItem("app#9", "2026-11-09T08:00:00Z", "Drop repeated ids and keep first-seen order.", ("keeps-order",))
ENV = Environment("a" * 40, ("dedupe-v1",), ("model:opus", "python3.12"), timeout_seconds=60, max_tokens=4000)
BUDGET = Budget(max_attempts=2, max_cost_usd=5.0)
IMPLEMENTATIONS = {
    "fixed": "def dedupe(xs):\n    return list(dict.fromkeys(xs))",
    "broken": "def dedupe(xs):\n    return sorted(set(xs))",
}
CONTROLS = Controls(
    "dedupe-controls-v1",
    (Control("keeps-order", "fixed", defective=False), Control("keeps-order", "broken", defective=True, condition="ordering")),
    lambda test, revision: Observation(_run_pytest_source(IMPLEMENTATIONS[revision], test), 0.1),
)
BASELINE = ("def test_dedupe_removes_repeats():\n    assert dedupe([2, 2]) == [2]\n",)
GENERAL = "def test_dedupe_many_repeats():\n    assert dedupe([1, 1, 2, 2]) == [1, 2]\n"
TARGETED = "def test_dedupe_keeps_first_seen_order():\n    assert dedupe([3, 1, 3]) == [3, 1]\n"


def _run_pytest_source(implementation, test):
    scope = {}
    exec(implementation + "\n" + test, scope)
    try:
        for name, fn in scope.items():
            if name.startswith("test_"):
                fn()
    except AssertionError:
        return "fail"
    return "pass"


def runner(**arms):
    def run(arm, request):
        return arms[arm](request) if callable(arms[arm]) else arms[arm]
    return run


def proposal(test, condition=None, cost=1.0, report=""):
    return ChallengeRun((Attempt(1, cost, test),), condition, report)


def challenge(general=proposal(GENERAL), targeted=proposal(TARGETED, "ordering"), controls=CONTROLS, env=ENV):
    return run_challenge(RECORD, WORK, env, BUDGET, controls, BASELINE, runner(general=general, targeted=targeted))


def test_challenge_hits_only_on_a_test_that_splits_hidden_positive_and_negative_controls():
    requests = []

    def seen(run):
        return lambda request: requests.append(request) or run

    result = challenge(seen(proposal(GENERAL)), seen(proposal(TARGETED, "ordering")))
    assert json.loads(json.dumps(result)) == result
    assert requests[0] == requests[1] and requests[0].environment == ENV
    assert "broken" not in repr(requests[0])
    assert result["model"] == "model:opus" and result["base_revision"] == ENV.base_revision
    assert result["budget"] == {"max_attempts": 2, "max_cost_usd": 5.0}
    general, targeted = result["arms"]["general"], result["arms"]["targeted"]
    assert (general["verdict"], targeted["verdict"]) == ("vacuous", "hit")
    assert targeted["condition"] == "ordering" and targeted["spent_usd"] == 1.0
    assert [(c["control"], c["expected"], c["observed"]) for c in targeted["checks"]] == [
        ("positive", "pass", "pass"), ("negative", "fail", "fail"),
    ]
    assert [(c["control"], c["observed"]) for c in general["checks"]] == [("positive", "pass"), ("negative", "pass")]


@pytest.mark.parametrize("test, verdict", [
    ('def test_renamed():\n    """Same check."""\n    # reworded\n    assert dedupe( [2,2] ) == [2]\n', "renamed-duplicate"),
    ("def test_always_passes():\n    pass\n", "vacuous"),
    ("def test_always_fails():\n    assert False\n", "false-alarm"),
    ("def test_sorted():\n    assert dedupe([3, 1, 3]) == [1, 3]\n", "false-alarm"),
])
def test_renamed_vacuous_or_wrong_tests_earn_no_hit(test, verdict):
    assert challenge(targeted=proposal(test, "ordering"))["arms"]["targeted"]["verdict"] == verdict


@pytest.mark.parametrize("arm, condition", [
    ("targeted", None), ("targeted", "load"), ("targeted", "ordering,timing"), ("general", "timing"),
])
def test_targeted_arm_varies_exactly_one_named_condition_and_general_varies_none(arm, condition):
    test = TARGETED if arm == "targeted" else GENERAL
    result = challenge(**{arm: proposal(test, condition)})
    assert result["arms"][arm]["verdict"] == "invalid-condition"


@pytest.mark.parametrize("run", [
    ChallengeRun((Attempt(1, 1.0, TARGETED), Attempt(2, 1.0, TARGETED), Attempt(3, 1.0, TARGETED)), "ordering"),
    proposal(TARGETED, "ordering", cost=5.01),
    proposal(TARGETED, "ordering", cost=None),
])
def test_an_arm_past_or_without_a_known_equal_budget_earns_no_hit(run):
    assert challenge(targeted=run)["arms"]["targeted"]["verdict"] == "over-budget"


def test_report_length_never_changes_the_result():
    assert challenge(targeted=proposal(TARGETED, "ordering", report="x" * 10_000)) == challenge()


def test_runner_or_checker_failure_is_recorded_without_a_hit():
    def crash(request):
        raise RuntimeError("worker down")

    assert challenge(general=crash)["arms"]["general"]["verdict"] == "setup_failure"
    garbled = replace(CONTROLS, observe=lambda test, revision: Observation("maybe", 0.1))
    assert {arm["verdict"] for arm in challenge(controls=garbled)["arms"].values()} == {"setup_failure"}


def test_challenge_requires_both_control_kinds_and_a_pinned_model():
    for cases in (CONTROLS.cases[:1], CONTROLS.cases[1:]):
        with pytest.raises(ValueError, match="positive and a negative"):
            challenge(controls=replace(CONTROLS, cases=cases))
    with pytest.raises(ValueError, match="model"):
        challenge(env=replace(ENV, tools=("python3.12",)))


RENAMED_LOCALS = "def test_old():\n    got = dedupe([3, 1, 3])\n    assert got == [3, 1]\n"


@pytest.mark.parametrize("baseline, test", [
    (RENAMED_LOCALS, RENAMED_LOCALS.replace("test_old", "test_new").replace("got", "actual")),
    (
        "class TestA:\n    def test_x(self):\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
        "class TestB:\n    def test_x(me):\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
    ),
    (
        "def test_a():\n    assert dedupe([2, 2]) == [2]\n\n\ndef test_b():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
        TARGETED,
    ),
])
def test_a_baseline_test_with_renamed_function_locals_or_class_earns_no_hit(baseline, test):
    result = run_challenge(
        RECORD, WORK, ENV, BUDGET, CONTROLS, (baseline,),
        runner(general=proposal(GENERAL), targeted=proposal(test, "ordering")),
    )
    assert result["arms"]["targeted"]["verdict"] == "renamed-duplicate"


@pytest.mark.parametrize("test", [GENERAL + "\n\n" + TARGETED, "def helper():\n    assert dedupe([3, 1, 3]) == [3, 1]\n"])
def test_each_arm_proposes_exactly_one_test(test):
    assert challenge(targeted=proposal(test, "ordering"))["arms"]["targeted"]["verdict"] == "not-one-test"


def test_targeted_hit_needs_a_failing_negative_control_for_its_named_condition():
    assert challenge(targeted=proposal(TARGETED, "timing"))["arms"]["targeted"]["verdict"] == "invalid-condition"
    for condition in (None, "load"):
        with pytest.raises(ValueError, match="condition"):
            challenge(controls=replace(CONTROLS, cases=(CONTROLS.cases[0], replace(CONTROLS.cases[1], condition=condition))))
    with pytest.raises(ValueError, match="condition"):
        challenge(controls=replace(CONTROLS, cases=(replace(CONTROLS.cases[0], condition="ordering"), CONTROLS.cases[1])))


@pytest.mark.parametrize("pin", ["model:", "model:   ", "model:\t"])
def test_an_empty_model_pin_is_rejected_before_either_arm_runs(pin):
    calls = []
    with pytest.raises(ValueError, match="model"):
        run_challenge(
            RECORD, WORK, replace(ENV, tools=(pin,)), BUDGET, CONTROLS, BASELINE,
            lambda arm, request: calls.append(arm) or proposal(TARGETED, "ordering"),
        )
    assert calls == []


def test_equal_spend_at_the_cost_ceiling_is_within_budget_for_both_arms():
    def arm(first, second, condition=None):
        return ChallengeRun((Attempt(1, first, TARGETED), Attempt(2, second, TARGETED)), condition)

    result = run_challenge(
        RECORD, WORK, ENV, Budget(2, 0.30), CONTROLS, BASELINE,
        runner(general=arm(0.15, 0.15), targeted=arm(0.10, 0.20, "ordering")),
    )
    assert [(a["spent_usd"], a["verdict"]) for a in result["arms"].values()] == [(0.3, "hit"), (0.3, "hit")]


MODULE_BOUND = "XS = [3, 1, 3]\nWANT = [3, 1]\n\n\ndef test_old():\n    assert dedupe(XS) == WANT\n"


def score(test, baseline, controls=CONTROLS):
    result = run_challenge(
        RECORD, WORK, ENV, BUDGET, controls, (baseline,),
        runner(general=proposal(GENERAL), targeted=proposal(test, "ordering")),
    )
    return result["arms"]["targeted"]["verdict"]


def test_a_baseline_test_with_renamed_module_bindings_earns_no_hit():
    renamed = MODULE_BOUND.replace("test_old", "test_new").replace("XS", "INPUT")
    assert score(renamed, MODULE_BOUND) == "renamed-duplicate"
    helper = "def make():\n    return [3, 1, 3]\n\n\ndef test_new():\n    assert dedupe(make()) == [3, 1]\n"
    assert score(helper.replace("make", "build"), helper) == "renamed-duplicate"


def test_a_test_whose_module_bindings_hold_other_values_is_not_a_baseline_duplicate():
    other_order = MODULE_BOUND.replace("[3, 1, 3]", "[1, 1, 3]").replace("[3, 1]", "[1, 3]")
    assert score(MODULE_BOUND, other_order) == "hit"


@pytest.mark.parametrize("test", [
    GENERAL.replace("test_dedupe_many_repeats", "check_repeats") + "test_repeats = check_repeats\n" + TARGETED,
    "import pytest\n\n\n@pytest.mark.parametrize('xs, want', [([3, 1, 3], [3, 1]), ([1, 1], [1])])\n"
    "def test_order(xs, want):\n    assert dedupe(xs) == want\n",
    "import pytest\n\n\n@pytest.fixture(params=[[3, 1, 3], [2, 1, 2]])\ndef xs(request):\n    return request.param\n\n\n"
    "def test_order(xs):\n    assert dedupe(xs)[0] == xs[0]\n",
    "from helpers import test_more\n\n\n" + TARGETED,
    TARGETED + "\n\ndef pytest_generate_tests(metafunc):\n    pass\n",
    "import unittest\n\n\nclass Order(unittest.TestCase):\n    def test_a(self):\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
    TARGETED + "test_dedupe_keeps_first_seen_order.__test__ = False\n",
])
def test_an_arm_whose_source_may_collect_other_than_one_test_earns_no_hit(test):
    splits = replace(CONTROLS, observe=lambda test, revision: Observation("pass" if revision == "fixed" else "fail", 0.1))
    assert score(test, BASELINE[0], splits) == "not-one-test"
