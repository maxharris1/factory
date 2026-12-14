from __future__ import annotations

import copy

import pytest

from lib.experiment_score import score
from lib.experiment_spec import ExperimentSpec, parse_experiment_spec
from tests.test_experiment_spec import _valid_mapping

APPROVAL = {"feature": [(0, 1), (1, 1), (0, 1), (1, 1), (0, 1), (1, 1)], "bug-fix": [(1, 1), (0, 1), (0, 1), (1, 1)]}


def _spec(**primary: object) -> ExperimentSpec:
    mapping = _valid_mapping(mode="replay")
    mapping["sample_rule"]["min_units_per_arm"] = 5
    mapping["primary_outcome"].update(primary)
    return parse_experiment_spec(mapping)


def _arm(work_id: str, work_type: str, outcomes: dict, project: str = "acme/app", hours: float = 96) -> dict:
    return {"project": project, "work_id": work_id, "work_type": work_type, "observed_hours": hours,
            "outcomes": outcomes}


def _pair(work_id: str, work_type: str, baseline: dict, treatment: dict, **arm: object) -> dict:
    return {"id": work_id, "baseline": _arm(work_id, work_type, baseline, **arm),
            "treatment": _arm(work_id, work_type, treatment, **arm)}


def _safe(metric: str, value: float) -> dict:
    return {metric: value, "escaped_defect_rate": 0, "missing_mandatory_proof_count": 0}


def _fixture(metric: str = "first_review_approval_rate", rows=APPROVAL) -> list[dict]:
    return [
        _pair(f"acme/app#{work_type}-{i}", work_type, _safe(metric, before), _safe(metric, after))
        for work_type, values in rows.items()
        for i, (before, after) in enumerate(values)
    ]


def test_matched_fixture_reports_effect_uncertainty_sample_sizes_and_missing_data_by_task_mix():
    pairs = _fixture()
    del pairs[0]["treatment"]["outcomes"]["first_review_approval_rate"]
    result = score(_spec(), pairs)

    primary = result["primary_outcome"]
    assert primary["sample_size"] == {"pairs": 9, "baseline": 9, "treatment": 9}
    assert primary["missing"] == {"baseline": 0, "treatment": 1}
    assert primary["effect"] == pytest.approx(4 / 9)
    low, high = primary["ci"]
    assert low < 0 < primary["effect"] < high, "four discordant wins cannot pass an exact paired test"
    feature, bug_fix = result["task_mix"]["feature"], result["task_mix"]["bug-fix"]
    assert feature["sample_size"]["pairs"] == 5 and feature["missing"] == {"baseline": 0, "treatment": 1}
    assert feature["effect"] == pytest.approx(2 / 5) and len(feature["ci"]) == 2
    assert bug_fix["sample_size"]["pairs"] == 4 and bug_fix["missing"] == {"baseline": 0, "treatment": 0}
    assert bug_fix["effect"] == pytest.approx(2 / 4) and bug_fix["low_volume"] is True
    assert result["sample_sizes"] == {"submitted": 10, "scored": 10, "immature": 0, "excluded": 0,
                                      "min_units_per_arm": 5}
    assert result["verdict"] == "inconclusive" and result["reasons"] == ["effect-uncertain"]
    assert result["promoted"] is False


def test_low_volume_result_stays_inconclusive_even_with_a_large_effect():
    result = score(_spec(), _fixture(rows={"feature": [(0, 1), (0, 1), (0, 1), (1, 1)]}))

    assert result["primary_outcome"]["effect"] == pytest.approx(0.75)
    assert result["verdict"] == "inconclusive"
    assert "low-volume" in result["reasons"]


def test_immature_pairs_are_counted_but_never_scored():
    pairs = _fixture()
    for pair in pairs[:6]:
        pair["treatment"]["observed_hours"] = 24
    result = score(_spec(), pairs)

    assert result["sample_sizes"]["immature"] == 6 and result["primary_outcome"]["sample_size"]["pairs"] == 4
    assert result["task_mix"]["feature"]["immature"] == 6
    assert result["verdict"] == "inconclusive" and "immature" in result["reasons"]


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [("project", "acme/other", "project-mismatch"), ("work_id", "acme/app#other", "work-id-mismatch"),
     ("work_type", None, "ambiguous-work-type")],
)
def test_excluded_or_ambiguous_rows_cannot_improve_a_treatment(field, value, reason):
    pairs = _fixture()
    bad = copy.deepcopy(pairs[0])
    bad["id"] = "acme/app#bad"
    for arm in ("baseline", "treatment"):
        bad[arm]["work_id"] = "acme/app#bad"
    bad["treatment"][field] = value
    bad["baseline"]["outcomes"]["first_review_approval_rate"] = 0
    bad["treatment"]["outcomes"]["first_review_approval_rate"] = 100

    before, after = score(_spec(), pairs), score(_spec(), [*pairs, bad])

    assert after["excluded"] == [{"id": "acme/app#bad", "reason": reason}]
    assert after["primary_outcome"]["effect"] == before["primary_outcome"]["effect"]
    assert after["task_mix"] == before["task_mix"]


@pytest.mark.parametrize(("field", "value"), [("work_type", "unknown"), ("project", " "), ("work_id", "")])
def test_unknown_or_blank_identity_cannot_satisfy_the_volume_minimum(field, value):
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    pairs = _cheaper()[:5]
    assert score(spec, pairs[:4])["verdict"] == "inconclusive"
    for arm in ("baseline", "treatment"):
        pairs[4][arm][field] = value

    result = score(spec, pairs)

    assert result["sample_sizes"]["scored"] == 4 and result["sample_sizes"]["excluded"] == 1
    assert result["excluded"][0]["reason"] == f"ambiguous-{field.replace('_', '-')}"
    assert result["verdict"] == "inconclusive" and "low-volume" in result["reasons"]


def test_duplicate_pair_ids_are_excluded():
    pairs = _fixture()
    result = score(_spec(), [*pairs, copy.deepcopy(pairs[0])])

    assert [row["reason"] for row in result["excluded"]] == ["duplicate-pair-id", "duplicate-pair-id"]
    assert result["primary_outcome"]["sample_size"]["pairs"] == 9


def _cheaper(**treatment_override: float) -> list[dict]:
    pairs = _fixture(metric="cost_usd", rows={"feature": [(2.0, 1.0)] * 10})
    for pair in pairs:
        pair["baseline"]["outcomes"]["cost_usd"] += 0.1 * len(pair["id"]) % 3
    for pair in pairs[:3]:
        pair["treatment"]["outcomes"].update(treatment_override)
    return pairs


@pytest.mark.parametrize(
    ("override", "metric"),
    [({"escaped_defect_rate": 1}, "escaped_defect_rate"),
     ({"missing_mandatory_proof_count": 1}, "missing_mandatory_proof_count")],
)
def test_cheaper_variant_that_breaks_a_guardrail_rolls_back_to_the_recorded_baseline(override, metric):
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    cheaper = score(spec, _cheaper())
    assert cheaper["verdict"] == "retain" and cheaper["primary_outcome"]["effect"] < 0

    result = score(spec, _cheaper(**override))

    assert {g["metric"]: g["status"] for g in result["guardrails"]}[metric] == "fail"
    assert result["verdict"] == "rollback" and result["reasons"] == [f"guardrail-failed:{metric}"]
    assert result["promoted"] is False
    assert result["rollback"]["target"] == spec.baseline.to_dict()


def test_absolute_guardrail_counts_a_treatment_value_whose_baseline_is_missing():
    metric = "missing_mandatory_proof_count"
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    pairs = _cheaper()
    pairs[0]["treatment"]["outcomes"][metric] = 1
    del pairs[0]["baseline"]["outcomes"][metric]

    result = score(spec, pairs)

    guard = {g["metric"]: g for g in result["guardrails"]}[metric]
    assert guard["status"] == "fail" and guard["pairs"] == 10 and guard["observed"] > 0
    assert guard["missing"] == {"baseline": 1, "treatment": 0}
    assert result["verdict"] == "rollback" and result["promoted"] is False


def test_missing_mandatory_proof_data_blocks_retaining_the_treatment():
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    pairs = _cheaper()
    for pair in pairs:
        del pair["treatment"]["outcomes"]["missing_mandatory_proof_count"]

    result = score(spec, pairs)

    guard = {g["metric"]: g for g in result["guardrails"]}["missing_mandatory_proof_count"]
    assert guard["status"] == "insufficient" and guard["missing"] == {"baseline": 0, "treatment": 10}
    assert result["verdict"] == "inconclusive" and result["promoted"] is False


def test_scoring_never_changes_the_spec_or_its_mode():
    spec = _spec()
    digest = spec.spec_digest()
    result = score(spec, _fixture())

    assert spec.mode == "replay" and spec.spec_digest() == digest == result["spec_sha256"]


SAFETY = ("escaped_defect_rate", "missing_mandatory_proof_count")


def _disjoint() -> list[dict]:
    originals = _fixture()
    copies = copy.deepcopy(originals)
    for pair in originals:
        for arm in ("baseline", "treatment"):
            for metric in SAFETY:
                del pair[arm]["outcomes"][metric]
    for pair in copies:
        pair["id"] = pair["id"].replace("#", "#safety-")
        for arm in ("baseline", "treatment"):
            pair[arm]["work_id"] = pair["id"]
            del pair[arm]["outcomes"]["first_review_approval_rate"]
    return [*originals, *copies]


def test_disjoint_primary_and_safety_rows_have_zero_joint_coverage():
    pairs = _disjoint()

    result = score(_spec(), pairs)

    assert result["verdict"] == "inconclusive"
    assert result["reasons"] == [f"joint-evidence-missing:{metric}" for metric in SAFETY]
    assert result["joint_coverage"] == {
        "credited": 10, "joint": 0, "required_metrics": list(SAFETY), "missing": {metric: 10 for metric in SAFETY},
    }
    reversed_result = score(_spec(), pairs[::-1])
    assert (reversed_result["verdict"], reversed_result["reasons"], reversed_result["joint_coverage"]) == (
        result["verdict"], result["reasons"], result["joint_coverage"]
    )


@pytest.mark.parametrize("remove", [lambda outcomes: outcomes.pop("missing_mandatory_proof_count"),
                                    lambda outcomes: outcomes.update(missing_mandatory_proof_count=None)])
def test_one_credited_treatment_missing_mandatory_proof_blocks_retain(remove):
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    assert score(spec, _cheaper())["verdict"] == "retain"
    pairs = _cheaper()
    remove(pairs[4]["treatment"]["outcomes"])

    result = score(spec, pairs)

    assert result["verdict"] == "inconclusive"
    assert result["reasons"] == ["joint-evidence-missing:missing_mandatory_proof_count"]
    assert result["joint_coverage"]["missing"] == {"escaped_defect_rate": 0, "missing_mandatory_proof_count": 1}
    assert result["joint_coverage"]["joint"] == 9


def test_comparator_arms_and_optional_metrics_shape_joint_coverage():
    mapping = _valid_mapping(mode="replay")
    mapping["sample_rule"]["min_units_per_arm"] = 5
    mapping["primary_outcome"].update(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    mapping["safety_metrics"].append({"metric": "rework_rate", "comparator": "max", "threshold": 0.0,
                                      "required": False})
    spec = parse_experiment_spec(mapping)

    baseline_proof_absent = _cheaper()
    del baseline_proof_absent[4]["baseline"]["outcomes"]["missing_mandatory_proof_count"]
    baseline_defect_absent = _cheaper()
    del baseline_defect_absent[4]["baseline"]["outcomes"]["escaped_defect_rate"]

    assert score(spec, _cheaper())["verdict"] == "retain"
    assert score(spec, _cheaper())["joint_coverage"]["required_metrics"] == list(SAFETY)
    assert score(spec, baseline_proof_absent)["verdict"] == "retain"
    absent_defect = score(spec, baseline_defect_absent)
    assert absent_defect["verdict"] == "inconclusive"
    assert absent_defect["reasons"] == ["joint-evidence-missing:escaped_defect_rate"]


def test_required_failure_on_row_without_primary_still_rolls_back():
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    pairs = _cheaper()
    extra = copy.deepcopy(pairs[0])
    extra["id"] = "acme/app#no-primary"
    for arm in ("baseline", "treatment"):
        extra[arm]["work_id"] = extra["id"]
        del extra[arm]["outcomes"]["cost_usd"]
    extra["treatment"]["outcomes"]["missing_mandatory_proof_count"] = 1

    result = score(spec, [*pairs, extra])

    assert result["verdict"] == "rollback"
    assert result["reasons"] == ["guardrail-failed:missing_mandatory_proof_count"]


def test_missing_joint_evidence_keeps_a_conclusive_primary_loss_a_rollback():
    pairs = _fixture(rows={"feature": [(1, 0)] * 6, "bug-fix": [(1, 0)] * 4})
    del pairs[0]["treatment"]["outcomes"]["missing_mandatory_proof_count"]

    result = score(_spec(), pairs)

    low, high = result["primary_outcome"]["ci"]
    assert -1 <= low < high < 0
    assert result["joint_coverage"]["missing"]["missing_mandatory_proof_count"] == 1
    assert result["verdict"] == "rollback" and result["reasons"] == ["primary-outcome-worse"]


def test_joint_coverage_counts_a_pair_once_per_metric_across_its_required_guards():
    mapping = _valid_mapping(mode="replay")
    mapping["sample_rule"]["min_units_per_arm"] = 5
    mapping["safety_metrics"].append({"metric": "escaped_defect_rate", "comparator": "max", "threshold": 0.0,
                                      "required": True})
    spec = parse_experiment_spec(mapping)
    one_missing = _fixture()
    del one_missing[0]["treatment"]["outcomes"]["escaped_defect_rate"]

    one = score(spec, one_missing)["joint_coverage"]
    disjoint = score(spec, _disjoint())["joint_coverage"]

    assert one["required_metrics"] == list(SAFETY)
    assert (one["joint"], one["missing"]["escaped_defect_rate"]) == (9, 1)
    assert (disjoint["credited"], disjoint["joint"]) == (10, 0)
    assert disjoint["missing"] == {metric: 10 for metric in SAFETY}


def _approval(rows: dict) -> dict:
    return score(_spec(), _fixture(rows=rows))["primary_outcome"]


def test_five_unanimous_binary_wins_stay_inconclusive_without_claiming_an_exact_effect():
    result = score(_spec(), _fixture(rows={"feature": [(0, 1)] * 5}))

    primary = result["primary_outcome"]
    assert primary["estimator"] == "paired-binary-exact"
    assert primary["effect"] == 1.0 and primary["standard_error"] is None
    low, high = primary["ci"]
    assert low < 0 < high and high == 1.0
    assert result["verdict"] == "inconclusive" and result["reasons"] == ["effect-uncertain"]


def test_reversed_arms_mirror_the_paired_binary_interval():
    wins = _approval({"feature": [(0, 1)] * 7 + [(1, 0)] * 2 + [(1, 1)] * 3})
    losses = _approval({"feature": [(1, 0)] * 7 + [(0, 1)] * 2 + [(1, 1)] * 3})

    assert losses["effect"] == pytest.approx(-wins["effect"])
    assert losses["ci"] == pytest.approx([-wins["ci"][1], -wins["ci"][0]])


@pytest.mark.parametrize(
    "rows",
    [{"feature": [(1, 1)] * 6 + [(0, 0)] * 6}, {"feature": [(0, 0)] * 29 + [(0, 1)]},
     {"feature": [(0, 0)] * 28 + [(0, 1), (1, 0)]}],
    ids=["ties-only", "one-sparse-event", "balanced-sparse-events"],
)
def test_ties_and_sparse_events_report_coherent_bounds_around_the_observed_effect(rows):
    primary = _approval(rows)

    low, high = primary["ci"]
    assert -1 <= low <= 0 <= high <= 1
    assert low <= primary["effect"] <= high
    assert high > 0, "no discordance is not proof of no effect"


def test_a_single_binary_pair_is_explicitly_insufficient():
    result = score(_spec(), _fixture(rows={"feature": [(0, 1)]}))

    assert result["primary_outcome"]["ci"] is None
    assert result["verdict"] == "inconclusive" and "no-uncertainty-estimate" in result["reasons"]


def test_a_large_decisive_binary_improvement_is_retained():
    result = score(_spec(), _fixture(rows={"feature": [(0, 1)] * 30 + [(1, 1)] * 10}))

    low, high = result["primary_outcome"]["ci"]
    assert 0.05 < low < 0.75 < high <= 1
    assert result["verdict"] == "retain"


def test_continuous_outcomes_keep_the_normal_paired_estimator():
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")

    primary = score(spec, _cheaper())["primary_outcome"]

    assert primary["estimator"] == "paired-normal" and primary["standard_error"] is not None


def test_a_continuous_outcome_that_happens_to_take_zero_or_one_stays_continuous_in_every_task_group():
    spec = _spec(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    dollars = {"feature": [(1.0, 0.0)] * 4 + [(0.0, 0.0)] * 4}

    only = score(spec, _fixture(metric="cost_usd", rows=dollars))
    mixed = score(spec, _fixture(metric="cost_usd", rows={**dollars, "bug-fix": [(0.5, 0.25)] * 5}))

    assert only["primary_outcome"]["ci"] == pytest.approx([-0.8704, -0.1296], abs=1e-4)
    assert only["verdict"] == "retain"
    for result in (only, mixed):
        for primary in (result["primary_outcome"], *result["task_mix"].values()):
            assert primary["estimator"] == "paired-normal" and primary["standard_error"] is not None


def test_a_rate_outcome_uses_one_estimator_across_task_groups():
    result = score(_spec(), _fixture(rows={"feature": [(0, 1)] * 6, "bug-fix": [(0, 0.5)] * 5}))

    assert {g["estimator"] for g in result["task_mix"].values()} == {result["primary_outcome"]["estimator"]}
    assert result["primary_outcome"]["estimator"] == "paired-normal"


@pytest.mark.parametrize("unit", ["binary", "boolean", "indicator", "ratio", "rate", ""])
def test_an_explicitly_binary_unit_keeps_the_exact_paired_binary_interval(unit):
    spec = _spec(unit=unit)

    wins = score(spec, _fixture(rows={"feature": [(0, 1)] * 5}))
    ties = score(spec, _fixture(rows={"feature": [(0, 0)] * 6 + [(1, 1)] * 6}))

    assert wins["primary_outcome"]["estimator"] == "paired-binary-exact"
    assert wins["primary_outcome"]["ci"] == pytest.approx([-0.04365, 1], abs=1e-4)
    assert wins["verdict"] == "inconclusive"
    assert ties["primary_outcome"]["estimator"] == "paired-binary-exact"
    assert ties["primary_outcome"]["ci"] == pytest.approx([-0.2646, 0.2646], abs=1e-4)


@pytest.mark.parametrize("unit", ["usd", "ratio"])
def test_a_continuous_ratio_that_happens_to_take_zero_or_one_keeps_the_normal_paired_estimator(unit):
    metric = "cost_to_baseline_ratio"
    spec = _spec(metric=metric, direction="lower", minimum_effect=0.25, unit=unit)

    result = score(spec, _fixture(metric=metric, rows={"feature": [(1.0, 0.0)] * 4 + [(1.0, 1.0)] * 4}))

    assert result["primary_outcome"]["estimator"] == "paired-normal"
    assert result["primary_outcome"]["ci"] == pytest.approx([-0.8704, -0.1296], abs=1e-4)
    assert result["primary_outcome"]["standard_error"] == pytest.approx(0.1890, abs=1e-4)
    assert result["verdict"] == "retain"
