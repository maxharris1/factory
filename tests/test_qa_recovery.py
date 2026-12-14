import ast
import itertools
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_recovery
from lib.qa_recovery import QaFailure, recommend

HEAD = "a" * 40
OTHER = "b" * 40
REQUIRED = frozenset({"ci", "qa-evidence", "review"})
APP = QaFailure("run-1", HEAD, "product-defect")
FIXTURE = QaFailure("run-1", HEAD, "fixture-unavailable", "pack demo-store missing")
BOOT = QaFailure("run-1", HEAD, "setup-failure", "Lane doctor: Chrome did not start")


def _recommend(current, history=(), *, head=HEAD, proof=True, attempts_left=2):
    return recommend(current, history, head=head, proof=proof, attempts_left=attempts_left, required=REQUIRED)


def test_deterministic_app_failure_requests_product_repair():
    result = _recommend(APP)
    assert (result.action, result.owner, result.repeats, result.health_check) == ("product-repair", "builder", 0, None)


@pytest.mark.parametrize("failure", [FIXTURE, BOOT])
def test_temporary_setup_failure_proposes_one_repeat_gated_by_a_health_check(failure):
    result = _recommend(failure, attempts_left=3)
    assert (result.action, result.repeats) == ("repeat", 1)
    assert result.health_check
    assert result.owner == ("fixture-owner" if failure is FIXTURE else "lane-operator")


@pytest.mark.parametrize("failure", [FIXTURE, BOOT])
def test_same_broken_setup_repeated_stops_the_recommendation(failure):
    again = replace(failure, id="run-2", setup=failure.setup.upper() + ".")
    result = _recommend(again, [failure])
    assert (result.action, result.repeats, result.health_check) == ("stop", 0, None)
    assert failure.setup.casefold() in result.reason.casefold()


def test_a_different_broken_setup_is_still_temporary():
    result = _recommend(replace(FIXTURE, id="run-2", setup="pack crm missing"), [FIXTURE])
    assert result.action == "repeat"


def test_replaying_the_same_run_is_idempotent():
    first = _recommend(FIXTURE)
    assert _recommend(FIXTURE, [FIXTURE, FIXTURE]) == first
    second = replace(FIXTURE, id="run-2")
    assert _recommend(second, [FIXTURE]) == _recommend(second, [FIXTURE, FIXTURE, second])


def test_conflicting_replay_of_a_run_keeps_review():
    conflicting = replace(FIXTURE, setup="pack crm missing")
    assert _recommend(FIXTURE, [conflicting]).action == "review"


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"proof": False}, "proof"),
        ({"head": OTHER}, "head"),
        ({"attempts_left": 0}, "budget"),
    ],
)
@pytest.mark.parametrize("failure", [APP, FIXTURE, BOOT])
def test_missing_proof_changed_head_and_exhausted_budget_keep_required_review(failure, kwargs, reason):
    result = _recommend(failure, **kwargs)
    assert (result.action, result.repeats, result.health_check) == ("review", 0, None)
    assert reason in result.reason
    assert result.required == REQUIRED


@pytest.mark.parametrize("cause", ["pre-existing", "invalid-evidence", "unknown"])
def test_failures_without_a_recovery_keep_review(cause):
    assert _recommend(QaFailure("run-1", HEAD, cause)).action == "review"


def test_setup_failure_without_a_named_setup_keeps_review():
    assert _recommend(replace(FIXTURE, setup=" ")).action == "review"


def test_no_recommendation_drops_a_required_check_or_exceeds_the_budget():
    failures = [APP, FIXTURE, BOOT, replace(BOOT, id="run-2"), QaFailure("run-1", HEAD, "unknown")]
    for current, history, head, proof, left in itertools.product(
        failures, ([], [FIXTURE], [BOOT]), (HEAD, OTHER), (True, False), (0, 1, 5)
    ):
        result = recommend(current, history, head=head, proof=proof, attempts_left=left, required=REQUIRED)
        assert result.required == REQUIRED
        assert 0 <= result.repeats <= min(left, 1)


def test_recommender_cannot_start_a_job_or_write_state():
    tree = ast.parse(Path(qa_recovery.__file__).read_text())
    imported = {
        name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for name in ([node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names])
    }
    assert imported <= {"__future__", "re", "collections.abc", "dataclasses", "typing", "lib.qa_attribution"}
