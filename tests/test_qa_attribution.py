from dataclasses import replace

import pytest

from lib.qa_attribution import Check, LaneChecks, ScenarioResult, attribute_failure, failure_match
from lib.qa_audit import AskedScenario, Gap, LaneEvidence, audit

FAILURE = ScenarioResult("s-1", "failed", "Cart stayed empty after adding a book", "product")
SUCCESS = ScenarioResult("s-1", "verified", "Cart shows one book")
HEAD = LaneChecks(
    boot=Check(True, "GET /health returned 200"),
    fixture=Check(True, "Books pack loaded"),
    app=FAILURE,
    artifact=Check(True, "s-1/after.png matches its manifest"),
)
BASE = replace(HEAD, app=SUCCESS)


def test_product_defect_cites_the_head_failure_and_verified_base() -> None:
    result = attribute_failure(HEAD, BASE)

    assert (result.cause, result.role, result.inconclusive) == ("product-defect", "builder", False)
    assert FAILURE.observed in result.observation
    assert SUCCESS.observed in result.observation


def test_same_failure_on_base_is_pre_existing() -> None:
    result = attribute_failure(HEAD, replace(BASE, app=FAILURE))

    assert (result.cause, result.role, result.inconclusive) == ("pre-existing", "product-owner", False)
    assert FAILURE.observed in result.observation
    assert "base" in result.observation


@pytest.mark.parametrize(
    ("head", "base", "match", "cause"),
    [
        (FAILURE, replace(FAILURE, observed=f" {FAILURE.observed} "), "same", "pre-existing"),
        (FAILURE, replace(FAILURE, observed="Cart never opened"), "different", "unknown"),
        (replace(FAILURE, observed=" "), FAILURE, "incomplete", "unknown"),
        (FAILURE, replace(FAILURE, observed=" "), "incomplete", "unknown"),
        (FAILURE, replace(FAILURE, cause=None), "incomplete", "unknown"),
        (replace(FAILURE, cause="drift"), FAILURE, "incomplete", "unknown"),
        (FAILURE, replace(FAILURE, id="s-2"), "incomplete", "unknown"),
        (replace(FAILURE, id=""), replace(FAILURE, id=""), "incomplete", "unknown"),
    ],
)
def test_decide_rule_matches_attribute_failure(head, base, match, cause) -> None:
    assert failure_match(head, base) == match
    assert attribute_failure(replace(HEAD, app=head), replace(BASE, app=base)).cause == cause


@pytest.mark.parametrize(
    ("checks", "cause", "role", "detail"),
    [
        (LaneChecks(boot=Check(False, "Runner offline")), "setup-failure", "lane-operator", "Runner offline"),
        (
            LaneChecks(boot=HEAD.boot, fixture=Check(False, "Books pack returned 404")),
            "fixture-unavailable", "fixture-owner", "Books pack returned 404",
        ),
        (
            replace(HEAD, artifact=Check(False, "s-1/after.png digest mismatch")),
            "invalid-evidence", "qa", "s-1/after.png digest mismatch",
        ),
        (LaneChecks(), "unknown", "qa", "boot"),
    ],
)
def test_lane_problems_name_the_observation_and_owner(checks, cause, role, detail) -> None:
    result = attribute_failure(checks)

    assert (result.cause, result.role, result.inconclusive) == (cause, role, True)
    assert detail in result.observation


def test_missing_artifact_from_audit_invalidates_a_verified_claim() -> None:
    scenario = AskedScenario("s-1", "s-1/after.png", "s-1/pass.txt")
    lane = LaneEvidence(
        1, "abc", "browser",
        {"commit": "abc", "method": "browser", "scenarios": [{"id": "s-1", "result": "verified", "artifacts": []}]},
        {"files": [{"path": scenario.pass_output}], "mismatches": []},
    )
    gaps = audit([lane], [scenario], start_commit="abc", current_head="abc")
    assert gaps != "clean"

    result = attribute_failure(replace(BASE, artifact=None, gaps=gaps))

    assert (result.cause, result.role, result.inconclusive) == ("invalid-evidence", "qa", True)
    assert gaps[0].detail in result.observation


def test_unreported_scenario_does_not_hide_a_runner_outage() -> None:
    missing = Gap("scenario-missing", "s-1", None, "No lane reports s-1")
    result = attribute_failure(HEAD, LaneChecks(boot=Check(False, "Runner unavailable"), gaps=(missing,)))

    assert (result.cause, result.role, result.inconclusive) == ("setup-failure", "lane-operator", True)
    assert "base" in result.observation and "Runner unavailable" in result.observation


def test_competing_lane_failures_leave_the_cause_open() -> None:
    result = attribute_failure(LaneChecks(boot=Check(False, "Boot timeout"), fixture=Check(False, "Pack 404")))

    assert (result.cause, result.role, result.inconclusive) == ("unknown", "qa", True)
    assert "Boot timeout" in result.observation and "Pack 404" in result.observation


@pytest.mark.parametrize("app", [SUCCESS, FAILURE])
def test_an_outage_conflicts_with_a_reported_app_result(app) -> None:
    result = attribute_failure(replace(HEAD, boot=Check(False, "Doctor timed out"), app=app), BASE)

    assert result.inconclusive and result.cause == "unknown"
    assert "Doctor timed out" in result.observation
    assert app.observed in result.observation


@pytest.mark.parametrize("field", ["boot", "fixture", "app", "artifact"])
def test_each_check_is_required_on_both_revisions(field) -> None:
    for head, base in [(replace(HEAD, **{field: None}), BASE), (HEAD, replace(BASE, **{field: None}))]:
        result = attribute_failure(head, base)

        assert result.inconclusive and result.cause == "unknown"
        assert field in result.observation


@pytest.mark.parametrize(
    "base",
    [
        None,
        replace(BASE, app=replace(SUCCESS, id="s-2")),
        replace(BASE, app=replace(SUCCESS, observed=FAILURE.observed)),
        replace(BASE, app=replace(SUCCESS, cause="product")),
        replace(BASE, app=replace(FAILURE, observed="Checkout returned 500")),
        replace(BASE, app=replace(SUCCESS, result="inconclusive")),
        replace(BASE, app=replace(SUCCESS, observed="  ")),
        replace(BASE, app=replace(FAILURE, cause="drift")),
        replace(BASE, gaps=(Gap("head-moved", None, None, "Head changed after launch"),)),
    ],
)
def test_absent_or_incomparable_base_cannot_establish_a_regression(base) -> None:
    result = attribute_failure(HEAD, base)

    assert result.inconclusive and result.cause == "unknown"
    assert result.role == "qa" and "base" in result.observation


@pytest.mark.parametrize(
    "app",
    [
        SUCCESS,
        replace(FAILURE, cause=None),
        replace(FAILURE, cause="drift"),
        replace(FAILURE, observed="  "),
        ScenarioResult("s-1", "needs-human", "Requires real payment"),
    ],
)
def test_only_an_observed_product_failure_can_implicate_the_app(app) -> None:
    result = attribute_failure(replace(HEAD, app=app), BASE)

    assert result.inconclusive and result.cause == "unknown"
    assert result.observation.strip()
