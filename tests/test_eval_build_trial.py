import hashlib
import json
import re
from dataclasses import replace

import pytest

from lib.eval_build_trial import Attempt, Builder, Case, Environment, Observation, Suite, run_trial
from lib.experiment_replay import WorkItem, as_of_input

RECORD = {
    "id": "app#7", "project": "app", "shipped_at": "2026-11-10T12:00:00Z",
    "review": "approved", "qa": "PASS", "revision": "later-patch",
}
WORK = WorkItem("app#7", "2026-11-09T08:00:00Z", "Match five ASCII digits.", ("valid", "ascii-only"))
ENV = Environment(
    base_revision="a" * 40, fixtures=("postal-v1",), tools=("python3.12",), timeout_seconds=60, max_tokens=4000,
)
GOOD = r"[0-9]{5}"
BROKEN = r"\d{5}"
CASES = (Case("valid", "02139", "yes"), Case("ascii-only", "０2139", "no"))


def _match(pattern, value):
    return Observation("yes" if re.fullmatch(pattern, value) else "no", cost_usd=0.25)


SUITE = Suite("fullmatch-v1", CASES, _match)


def _recorded(name, *attempts):
    return Builder(name, lambda request: attempts)


LEFT = _recorded("strict", Attempt(1, 2, GOOD))
RIGHT = _recorded("loose", Attempt(1, 3, BROKEN))


def _trial(left=LEFT, right=RIGHT, suite=SUITE, record=RECORD):
    return run_trial(record, WORK, ENV, left, right, suite)


def test_hidden_checks_identify_the_broken_requirement_in_either_order():
    trial = _trial()
    assert trial == _trial(RIGHT, LEFT)
    assert trial == _trial(record={**RECORD, "review": "rejected", "qa": "FAIL"})
    assert json.loads(json.dumps(trial)) == trial
    assert trial["input_sha256"] == as_of_input(RECORD, WORK).sha256()
    assert trial["base_revision"] == ENV.base_revision
    assert trial["arms"]["strict"]["status"] == "passed"
    loose = trial["arms"]["loose"]
    assert loose["status"] == "product_failure"
    assert loose["attempts"][0]["artifact_sha256"] == hashlib.sha256(BROKEN.encode()).hexdigest()
    assert [(c["requirement"], c["passed"]) for c in loose["checks"]] == [("valid", True), ("ascii-only", False)]
    assert loose["checks"][1]["actual_sha256"] == hashlib.sha256(b"yes").hexdigest()
    changed = replace(SUITE, cases=(CASES[0], replace(CASES[1], expected="yes")))
    assert _trial(suite=changed)["suite_sha256"] != trial["suite_sha256"]
    assert _trial(suite=changed)["arms"]["loose"]["status"] == "passed"


def test_case_list_is_frozen_before_either_build_starts():
    cases = list(CASES)

    def build(request):
        cases.pop()
        return [Attempt(1, 2, GOOD)]

    assert _trial(Builder("strict", build), RIGHT, replace(SUITE, cases=cases)) == _trial()


def test_rejects_late_or_mismatched_ticket_and_mutable_replay_metadata():
    with pytest.raises(ValueError, match="after"):
        _trial(record={**RECORD, "shipped_at": "2026-11-08T00:00:00Z"})
    with pytest.raises(ValueError, match="mismatch"):
        _trial(record={**RECORD, "id": "app#8"})
    with pytest.raises(ValueError, match="scalar"):
        _trial(record={**RECORD, "work_type": ([],)})


def test_setup_and_timeout_keep_assignments_and_cost_even_after_a_retry():
    failed = _recorded("setup", Attempt(1, 1, status="setup_failure"))
    late = _recorded("slow", Attempt(1, 4, status="timeout"), Attempt(2, 5, GOOD))
    trial = _trial(failed, late)
    assert trial["arms"]["setup"]["status"] == "setup_failure"
    assert trial["arms"]["slow"]["status"] == "timeout"
    assert trial["arms"]["slow"]["checks"] == []
    assert trial["summary"] == {
        "assigned": 2, "passed": 0, "product_failure": 0, "setup_failure": 1, "timeout": 1,
        "first_build_pass_rate": 0, "total_cost_usd": 10, "cost_per_verified_outcome_usd": None,
    }


def test_only_attempt_one_is_checked_and_all_attempts_are_charged():
    retry = _recorded("loose", Attempt(2, 4, GOOD), Attempt(1, 3, BROKEN))
    trial = _trial(LEFT, retry)
    loose = trial["arms"]["loose"]
    assert loose["status"] == "product_failure"
    assert loose["checks"] == _trial()["arms"]["loose"]["checks"]
    assert [a["number"] for a in loose["attempts"]] == [1, 2]
    assert trial["summary"]["cost_per_verified_outcome_usd"] == 10


def test_timeout_counts_against_first_build_pass_rate_and_verified_cost():
    trial = _trial(right=_recorded("slow", Attempt(1, 4, status="timeout")))
    assert trial["summary"]["first_build_pass_rate"] == 0.5
    assert trial["summary"]["cost_per_verified_outcome_usd"] == 6.5


@pytest.mark.parametrize("error,status", [(TimeoutError, "timeout"), (OSError, "setup_failure")])
def test_runner_exception_preserves_the_other_result_and_marks_cost_unknown(error, status):
    def unavailable(request):
        raise error("runner unavailable")

    trial = _trial(Builder("unavailable", unavailable), LEFT)
    assert trial["arms"]["strict"]["status"] == "passed"
    assert trial["summary"][status] == 1
    assert trial["summary"]["first_build_pass_rate"] == 0.5
    assert trial["summary"]["cost_per_verified_outcome_usd"] is None


def test_isolated_fake_runners_and_full_cost_per_verified_outcome():
    requests = []
    observations = []

    def runner(name, pattern, cost):
        def build(request):
            requests.append(request)
            with pytest.raises(PermissionError):
                request.publish(pattern)
            with pytest.raises(PermissionError):
                request.dispatch(WORK.id)
            with pytest.raises(TypeError):
                request.inputs.record["patch"] = pattern
            return [Attempt(1, cost, pattern)]
        return Builder(name, build)

    def observe(pattern, value):
        observations.append((len(requests), pattern, value))
        return _match(pattern, value)

    trial = _trial(runner("strict", GOOD, 2), runner("loose", BROKEN, 3), replace(SUITE, observe=observe))
    a, b = requests
    assert a is not b and a == b
    assert a.environment == ENV
    assert a.inputs == as_of_input(RECORD, WORK)
    assert set(vars(a)) == {"environment", "inputs"}
    for request in requests:
        for private in (GOOD, BROKEN, "０2139", "later-patch", "approved"):
            assert private not in str(request)
    assert observations == [(2, pattern, case.probe) for pattern in (GOOD, BROKEN) for case in CASES]
    assert trial["summary"] == {
        "assigned": 2, "passed": 1, "product_failure": 1, "setup_failure": 0, "timeout": 0,
        "first_build_pass_rate": 0.5, "total_cost_usd": 6, "cost_per_verified_outcome_usd": 6,
    }


def test_verifier_outage_is_not_a_product_failure_or_free_work():
    def observe(pattern, value):
        if pattern == GOOD:
            raise OSError("fixture unavailable")
        return _match(pattern, value)

    trial = _trial(suite=replace(SUITE, observe=observe))
    assert trial["arms"]["strict"]["status"] == "setup_failure"
    assert trial["arms"]["loose"]["status"] == "product_failure"
    assert trial["summary"]["total_cost_usd"] is None


def test_trial_refuses_missing_checks_and_ambiguous_assignments():
    with pytest.raises(ValueError, match="requirement"):
        _trial(suite=replace(SUITE, cases=CASES[:1]))
    with pytest.raises(ValueError, match="distinct"):
        _trial(LEFT, LEFT)
    for numbers in [(), (True,), (2,), (1, 1), (1, 3)]:
        with pytest.raises(ValueError, match="attempt"):
            _trial(right=_recorded("retry", *(Attempt(n, 1, GOOD) for n in numbers)))
    with pytest.raises(ValueError, match="cost"):
        _trial(right=_recorded("missing", Attempt(1, float("nan"), GOOD)))
