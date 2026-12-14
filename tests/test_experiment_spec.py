from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lib.experiment_spec import (
    SPEC_VERSION,
    AssignmentSubject,
    Eligibility,
    ExperimentSpec,
    ExperimentSpecError,
    PrimaryOutcome,
    RollbackPlan,
    SafetyMetric,
    SampleRule,
    StopCondition,
    TrialLimits,
    VersionedArtifact,
    allocation_key_for,
    assign_experiment,
    load_experiment_spec,
    load_experiment_spec_yaml,
    parse_experiment_spec,
)


def _baseline() -> VersionedArtifact:
    return VersionedArtifact(
        name="factory-builder-prompt",
        version="v1.0.0",
        ref="skills/factory/factory-builder/SKILL.md@1f05a0da",
        sha256="a" * 64,
    )


def _treatment() -> VersionedArtifact:
    return VersionedArtifact(
        name="factory-builder-prompt",
        version="v1.1.0",
        ref="skills/factory/factory-builder/SKILL.md@2a315564",
        sha256="b" * 64,
    )


def _valid_mapping(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema_version": SPEC_VERSION,
        "experiment_id": "p10-builder-prompt-v1",
        "description": "Compare concise builder initialization against pinned baseline.",
        "baseline": {
            "name": "factory-builder-prompt",
            "version": "v1.0.0",
            "ref": "skills/factory/factory-builder/SKILL.md@1f05a0da",
            "sha256": "a" * 64,
        },
        "treatment": {
            "name": "factory-builder-prompt",
            "version": "v1.1.0",
            "ref": "skills/factory/factory-builder/SKILL.md@2a315564",
            "sha256": "b" * 64,
        },
        "eligibility": {
            "include_repos": ["maxharris1/factory", "maxharris1/sandbox"],
            "exclude_repos": ["maxharris1/prod-critical"],
            "risks": ["low"],
            "ticket_types": ["feature", "bug-fix"],
            "harnesses": ["claude", "codex", "gemini"],
            "roles": ["builder"],
        },
        "allocation_unit": "initiative",
        "sample_rule": {
            "sample_rate": 1.0,
            "treatment_share": 0.5,
            "salt": "2026-12-13",
            "min_units_per_arm": 10,
        },
        "primary_outcome": {
            "metric": "first_review_approval_rate",
            "direction": "higher",
            "minimum_effect": 0.05,
            "maturity_window_hours": 72,
            "unit": "rate",
        },
        "safety_metrics": [
            {
                "metric": "escaped_defect_rate",
                "comparator": "max_increase",
                "threshold": 0.0,
                "required": True,
            },
            {
                "metric": "missing_mandatory_proof_count",
                "comparator": "max",
                "threshold": 0.0,
                "required": True,
            },
        ],
        "limits": {
            "max_units": 40,
            "max_duration_days": 14,
            "max_budget_usd": 25.0,
            "max_shadow_samples": 100,
        },
        "stop_conditions": [
            {
                "name": "any-escaped-defect-spike",
                "metric": "escaped_defect_rate",
                "comparator": "gt",
                "threshold": 0.02,
                "action": "rollback",
            },
            {
                "name": "missing-proof-halt",
                "metric": "missing_mandatory_proof_count",
                "comparator": "ge",
                "threshold": 1.0,
                "action": "halt",
            },
        ],
        "rollback": {
            "target": {
                "name": "factory-builder-prompt",
                "version": "v1.0.0",
                "ref": "skills/factory/factory-builder/SKILL.md@1f05a0da",
                "sha256": "a" * 64,
            },
            "procedure": "Set mode to off and restore pinned baseline artifact v1.0.0.",
        },
    }
    base.update(overrides)
    return base


def _valid_spec(**overrides: object) -> ExperimentSpec:
    return parse_experiment_spec(_valid_mapping(**overrides))


def _subject(
    *,
    repo: str = "maxharris1/factory",
    ticket_id: str = "4887",
    initiative_id: str | None = "factory-intelligence-v1",
    parent_id: str | None = "4800",
    risk: str | None = "low",
    ticket_type: str | None = "feature",
    harness: str | None = "gemini",
    role: str | None = "builder",
    attempt: int = 1,
    round_number: int = 1,
    opted_in: bool = False,
) -> AssignmentSubject:
    return AssignmentSubject(
        repo=repo,
        ticket_id=ticket_id,
        initiative_id=initiative_id,
        parent_id=parent_id,
        risk=risk,
        ticket_type=ticket_type,
        harness=harness,
        role=role,
        attempt=attempt,
        round_number=round_number,
        opted_in=opted_in,
    )


class TestSpecValidationAndSerialization:
    def test_valid_spec_parses_all_required_fields_and_round_trips(self) -> None:
        spec = _valid_spec()
        assert spec.experiment_id == "p10-builder-prompt-v1"
        assert spec.baseline == _baseline()
        assert spec.treatment == _treatment()
        assert spec.rollback.target == spec.baseline
        assert spec.rollback_target == spec.baseline
        assert spec.allocation_unit == "initiative"
        assert spec.sample_rule.sample_rate == 1.0
        assert spec.sample_rule.treatment_share == 0.5
        assert spec.primary_outcome.metric == "first_review_approval_rate"
        assert len(spec.safety_metrics) == 2
        assert spec.limits.max_units == 40
        assert len(spec.stop_conditions) == 2
        assert spec.mode == "off"
        assert not spec.is_enabled
        assert not spec.exercises_live_changes

        round_tripped = parse_experiment_spec(spec.to_dict())
        assert round_tripped == spec
        assert round_tripped.spec_digest() == spec.spec_digest()

    def test_load_yaml_file_and_reject_duplicate_keys(self, tmp_path: Path) -> None:
        yaml_text = """
experiment_id: yaml-trial-1
baseline:
  name: prompt-a
  version: "1.0.0"
treatment:
  name: prompt-a
  version: "1.1.0"
eligibility:
  include_repos:
    - maxharris1/factory
  exclude_repos:
    - maxharris1/private
allocation_unit: parent
sample_rule:
  sample_rate: 0.5
  treatment_share: 0.5
  min_units_per_arm: 5
primary_outcome:
  metric: first_review_approval_rate
  direction: higher
  minimum_effect: 0.05
safety_metrics:
  - metric: escaped_defect_rate
    comparator: max_increase
    threshold: 0.0
limits:
  max_units: 20
  max_duration_days: 7
stop_conditions:
  - name: defect-rollback
    metric: escaped_defect_rate
    comparator: gt
    threshold: 0.01
    action: rollback
rollback:
  target:
    name: prompt-a
    version: "1.0.0"
  procedure: Disable trial and restore prompt-a 1.0.0.
"""
        path = tmp_path / "trial.yml"
        path.write_text(yaml_text, encoding="utf-8")
        spec = load_experiment_spec(path)
        assert spec.experiment_id == "yaml-trial-1"
        assert spec.mode == "off"
        assert spec == load_experiment_spec_yaml(yaml_text)

        duplicate_yaml = yaml_text + "mode: off\nmode: live\n"
        with pytest.raises(ExperimentSpecError, match="YAML"):
            load_experiment_spec_yaml(duplicate_yaml)

    @pytest.mark.parametrize(
        "bad_baseline",
        [
            None,
            {},
            {"name": "factory-builder-prompt", "version": ""},
            {"name": "factory-builder-prompt", "version": "   "},
            {"name": "", "version": "v1.0.0"},
            {"name": "factory-builder-prompt", "version": "latest"},
            {"name": "factory-builder-prompt", "version": "HEAD"},
            {"name": "factory-builder-prompt", "version": "main"},
            {"name": "factory-builder-prompt", "version": "current"},
            {"name": "factory-builder-prompt", "version": "default"},
            {"name": "factory-builder-prompt", "version": "unspecified"},
            {"name": "factory-builder-prompt", "version": "tbd"},
            {"name": "factory-builder-prompt", "version": " v1.0.0 "},
            {"name": "factory-builder-prompt", "version": "v1.0.0", "sha256": "not-a-sha"},
        ],
    )
    def test_unspecified_or_unpinned_baseline_fails_validation(self, bad_baseline: object) -> None:
        raw = _valid_mapping()
        if bad_baseline is None:
            raw.pop("baseline")
        else:
            raw["baseline"] = bad_baseline
        with pytest.raises(ExperimentSpecError, match="baseline"):
            parse_experiment_spec(raw)

    def test_direct_constructor_rejects_unspecified_baseline(self) -> None:
        missing_baseline: Any = None
        with pytest.raises(ExperimentSpecError, match="baseline"):
            ExperimentSpec(
                experiment_id="direct-bad",
                baseline=missing_baseline,
                treatment=_treatment(),
                eligibility=Eligibility(include_repos=("maxharris1/factory",)),
                allocation_unit="parent",
                sample_rule=SampleRule(sample_rate=1.0, treatment_share=0.5, min_units_per_arm=2),
                primary_outcome=PrimaryOutcome(
                    metric="first_review_approval_rate",
                    direction="higher",
                    minimum_effect=0.05,
                ),
                safety_metrics=(SafetyMetric(metric="escaped_defect_rate", comparator="max", threshold=0.01),),
                limits=TrialLimits(max_units=10, max_duration_days=7),
                stop_conditions=(
                    StopCondition(name="stop-1", metric="escaped_defect_rate", comparator="gt", threshold=0.02),
                ),
                rollback=RollbackPlan(target=_baseline(), procedure="revert"),
            )

    def test_treatment_must_differ_from_baseline_and_rollback_must_match_baseline(self) -> None:
        same = _valid_mapping(treatment=_valid_mapping()["baseline"])
        with pytest.raises(ExperimentSpecError, match="treatment"):
            parse_experiment_spec(same)

        bad_rollback = _valid_mapping(
            rollback={
                "target": _valid_mapping()["treatment"],
                "procedure": "revert",
            }
        )
        with pytest.raises(ExperimentSpecError, match="rollback"):
            parse_experiment_spec(bad_rollback)

        empty_proc = _valid_mapping(
            rollback={
                "target": _valid_mapping()["baseline"],
                "procedure": "   ",
            }
        )
        with pytest.raises(ExperimentSpecError, match="rollback"):
            parse_experiment_spec(empty_proc)

    @pytest.mark.parametrize("unit", ["ticket", "pr", "job", "round", "attempt", ""])
    def test_finer_than_parent_allocation_unit_fails_validation(self, unit: str) -> None:
        with pytest.raises(ExperimentSpecError, match="allocation_unit"):
            parse_experiment_spec(_valid_mapping(allocation_unit=unit))

    @pytest.mark.parametrize(
        ("field", "value", "match"),
        [
            ("eligibility", {}, "eligibility"),
            (
                "eligibility",
                {"include_repos": ["MaxHarris1/Factory"], "exclude_repos": ["maxharris1/factory"]},
                "overlap",
            ),
            ("eligibility", {"include_repos": ["not a repo"]}, "repo"),
            ("eligibility", {"include_repos": ["maxharris1/factory"], "risks": ["critical"]}, "risk"),
            ("eligibility", {"include_repos": ["maxharris1/factory"], "ticket_types": ["epic"]}, "ticket_type"),
            ("eligibility", {"include_repos": ["maxharris1/factory"], "harnesses": ["unknown"]}, "harness"),
            ("eligibility", {"include_repos": ["maxharris1/factory"], "roles": ["admin"]}, "role"),
            ("sample_rule", {"sample_rate": 0.0, "treatment_share": 0.5}, "sample_rate"),
            ("sample_rule", {"sample_rate": float("nan"), "treatment_share": 0.5}, "sample_rate"),
            ("sample_rule", {"sample_rate": float("inf"), "treatment_share": 0.5}, "sample_rate"),
            ("sample_rule", {"sample_rate": 1.5, "treatment_share": 0.5}, "sample_rate"),
            ("sample_rule", {"sample_rate": True, "treatment_share": 0.5}, "sample_rate"),
            ("sample_rule", {"sample_rate": 0.5, "treatment_share": 0.0}, "treatment_share"),
            ("sample_rule", {"sample_rate": 0.5, "treatment_share": 1.0}, "treatment_share"),
            ("sample_rule", {"sample_rate": 0.5, "treatment_share": 0.5, "min_units_per_arm": 0}, "min_units_per_arm"),
            (
                "primary_outcome",
                {"metric": "first_review_approval_rate", "direction": "sideways", "minimum_effect": 0.05},
                "direction",
            ),
            (
                "primary_outcome",
                {"metric": "first_review_approval_rate", "direction": "higher", "minimum_effect": 0.0},
                "minimum_effect",
            ),
            (
                "primary_outcome",
                {
                    "metric": "first_review_approval_rate",
                    "direction": "higher",
                    "minimum_effect": 0.05,
                    "maturity_window_hours": -1,
                },
                "maturity_window_hours",
            ),
            ("safety_metrics", [], "safety_metrics"),
            (
                "safety_metrics",
                [{"metric": "escaped_defect_rate", "comparator": "max_increase", "threshold": -0.1}],
                "threshold",
            ),
            (
                "safety_metrics",
                [
                    {"metric": "escaped_defect_rate", "comparator": "max", "threshold": 0.01},
                    {"metric": "escaped_defect_rate", "comparator": "max", "threshold": 0.02},
                ],
                "duplicate",
            ),
            ("limits", {"max_units": 0, "max_duration_days": 7}, "max_units"),
            ("limits", {"max_units": 10, "max_duration_days": 0}, "max_duration_days"),
            ("limits", {"max_units": 10, "max_duration_days": 7}, "min_units_per_arm"),
            ("limits", {"max_units": 40, "max_duration_days": 7, "max_budget_usd": -1.0}, "max_budget_usd"),
            ("limits", {"max_units": 40, "max_duration_days": 7, "max_shadow_samples": -1}, "max_shadow_samples"),
            ("stop_conditions", [], "stop_conditions"),
            (
                "stop_conditions",
                [
                    {
                        "name": "s1",
                        "metric": "escaped_defect_rate",
                        "comparator": "gt",
                        "threshold": 0.01,
                        "action": "promote",
                    }
                ],
                "action",
            ),
            (
                "stop_conditions",
                [
                    {"name": "dup", "metric": "m1", "comparator": "gt", "threshold": 1.0, "action": "rollback"},
                    {"name": "dup", "metric": "m2", "comparator": "gt", "threshold": 2.0, "action": "halt"},
                ],
                "duplicate",
            ),
            ("mode", "auto", "mode"),
            ("experiment_id", "Bad ID!", "experiment_id"),
            ("schema_version", 99, "schema_version"),
        ],
    )
    def test_invalid_required_sections_fail_validation(self, field: str, value: object, match: str) -> None:
        with pytest.raises(ExperimentSpecError, match=match):
            parse_experiment_spec(_valid_mapping(**{field: value}))

    def test_unknown_top_level_key_fails_validation(self) -> None:
        with pytest.raises(ExperimentSpecError, match="unknown"):
            parse_experiment_spec(_valid_mapping(unexpected_field=True))


class TestAssignmentDeterminismAndSafety:
    def test_default_mode_exercises_no_live_changes(self) -> None:
        spec = _valid_spec()
        assert spec.mode == "off"
        assert not spec.exercises_live_changes

        result = assign_experiment(spec, _subject())
        assert result.assigned is False
        assert result.arm is None
        assert result.exercises_live_changes is False
        assert result.active_artifact == spec.baseline
        assert result.candidate_artifact is None
        assert result.reason == "experiment_off"

    @pytest.mark.parametrize("mode", ["replay", "shadow"])
    def test_replay_and_shadow_modes_never_exercise_live_changes(self, mode: str) -> None:
        spec = _valid_spec(mode=mode)
        assert spec.is_enabled
        assert not spec.exercises_live_changes

        arms_seen: set[str] = set()
        for idx in range(40):
            result = assign_experiment(spec, _subject(initiative_id=f"init-{idx}", ticket_id=str(1000 + idx)))
            assert result.assigned is True
            assert result.arm in ("baseline", "treatment")
            assert result.exercises_live_changes is False
            assert result.active_artifact == spec.baseline
            if result.arm == "treatment":
                assert result.candidate_artifact == spec.treatment
            else:
                assert result.candidate_artifact is None
            arms_seen.add(result.arm)
        assert arms_seen == {"baseline", "treatment"}

    def test_live_mode_only_exercises_live_changes_on_treatment_arm(self) -> None:
        spec = _valid_spec(mode="live")
        assert spec.exercises_live_changes

        saw_baseline = False
        saw_treatment = False
        for idx in range(40):
            result = assign_experiment(spec, _subject(initiative_id=f"init-{idx}", ticket_id=str(2000 + idx)))
            assert result.assigned is True
            if result.arm == "treatment":
                saw_treatment = True
                assert result.exercises_live_changes is True
                assert result.active_artifact == spec.treatment
                assert result.candidate_artifact == spec.treatment
            else:
                saw_baseline = True
                assert result.exercises_live_changes is False
                assert result.active_artifact == spec.baseline
                assert result.candidate_artifact is None
        assert saw_baseline and saw_treatment

    def test_assignment_is_stable_across_retries_and_rounds(self) -> None:
        spec = _valid_spec(mode="live")
        first = assign_experiment(spec, _subject(attempt=1, round_number=1))
        assert first.assigned is True
        for attempt in (1, 2, 3, 5):
            for round_number in (1, 2, 3):
                again = assign_experiment(spec, _subject(attempt=attempt, round_number=round_number))
                assert again == first

    def test_assignment_is_stable_across_siblings_and_parent_under_parent_unit(self) -> None:
        spec = _valid_spec(mode="live", allocation_unit="parent")
        parent = assign_experiment(spec, _subject(ticket_id="4800", parent_id=None, initiative_id=None))
        child_a = assign_experiment(spec, _subject(ticket_id="4887", parent_id="4800", initiative_id=None))
        child_b = assign_experiment(
            spec,
            _subject(ticket_id="4906", parent_id="4800", initiative_id=None, attempt=3, round_number=2),
        )
        assert parent.assigned is True
        assert parent.allocation_key == "parent:maxharris1/factory:4800"
        assert child_a.allocation_key == parent.allocation_key
        assert child_b.allocation_key == parent.allocation_key
        assert child_a.arm == parent.arm
        assert child_b.arm == parent.arm

        other_repo_same_parent = allocation_key_for(
            "parent",
            _subject(repo="maxharris1/sandbox", ticket_id="4887", parent_id="4800", initiative_id=None),
        )
        assert other_repo_same_parent != parent.allocation_key

    def test_assignment_is_stable_across_related_tickets_in_same_initiative(self) -> None:
        spec = _valid_spec(mode="live", allocation_unit="initiative")
        t1 = assign_experiment(spec, _subject(ticket_id="4887", parent_id="4800", initiative_id="init-p10"))
        t2 = assign_experiment(spec, _subject(ticket_id="4906", parent_id="4801", initiative_id="init-p10"))
        t3 = assign_experiment(
            spec,
            _subject(repo="maxharris1/sandbox", ticket_id="12", parent_id="10", initiative_id="init-p10"),
        )
        assert t1.assigned is True
        assert t1.allocation_key == "initiative:init-p10"
        assert t2.allocation_key == t1.allocation_key
        assert t3.allocation_key == t1.allocation_key
        assert t1.arm == t2.arm == t3.arm

        no_init_a = assign_experiment(spec, _subject(ticket_id="5001", parent_id="5000", initiative_id=None))
        no_init_b = assign_experiment(spec, _subject(ticket_id="5002", parent_id="5000", initiative_id=None))
        assert no_init_a.allocation_key == "parent:maxharris1/factory:5000"
        assert no_init_b.allocation_key == no_init_a.allocation_key
        assert no_init_b.arm == no_init_a.arm

    def test_excluded_repo_remains_unassigned_case_insensitively(self) -> None:
        spec = _valid_spec(
            mode="live",
            eligibility={
                "exclude_repos": ["maxharris1/prod-critical"],
            },
        )
        for repo in ("maxharris1/prod-critical", "MaxHarris1/Prod-Critical"):
            result = assign_experiment(spec, _subject(repo=repo))
            assert result.assigned is False
            assert result.arm is None
            assert result.allocation_key is None
            assert result.exercises_live_changes is False
            assert result.active_artifact == spec.baseline
            assert result.candidate_artifact is None
            assert result.reason == "repo_excluded"

    def test_eligibility_filters_leave_ineligible_work_unassigned(self) -> None:
        spec = _valid_spec(
            mode="live",
            eligibility={
                "include_repos": ["maxharris1/factory"],
                "exclude_repos": ["maxharris1/prod-critical"],
                "risks": ["low"],
                "ticket_types": ["feature"],
                "harnesses": ["gemini"],
                "roles": ["builder"],
                "require_opt_in": True,
            },
        )
        cases = [
            (_subject(repo="maxharris1/other", opted_in=True), "repo_not_included"),
            (_subject(risk="high", opted_in=True), "risk_not_eligible"),
            (_subject(ticket_type="bug-fix", opted_in=True), "ticket_type_not_eligible"),
            (_subject(harness="codex", opted_in=True), "harness_not_eligible"),
            (_subject(role="reviewer", opted_in=True), "role_not_eligible"),
            (_subject(opted_in=False), "not_opted_in"),
        ]
        for subj, expected_reason in cases:
            result = assign_experiment(spec, subj)
            assert result.assigned is False
            assert result.arm is None
            assert result.exercises_live_changes is False
            assert result.active_artifact == spec.baseline
            assert result.reason == expected_reason

        eligible = assign_experiment(spec, _subject(opted_in=True))
        assert eligible.assigned is True

    def test_expanding_sample_rate_preserves_existing_arm_assignments(self) -> None:
        narrow = _valid_spec(
            mode="shadow",
            sample_rule={"sample_rate": 0.3, "treatment_share": 0.5, "salt": "s1", "min_units_per_arm": 5},
        )
        wide = _valid_spec(
            mode="shadow",
            sample_rule={"sample_rate": 0.8, "treatment_share": 0.5, "salt": "s1", "min_units_per_arm": 5},
        )
        sampled_narrow = 0
        sampled_wide = 0
        for idx in range(100):
            subj = _subject(initiative_id=f"cohort-{idx}", ticket_id=str(idx + 1))
            r_narrow = assign_experiment(narrow, subj)
            r_wide = assign_experiment(wide, subj)
            if r_narrow.assigned:
                sampled_narrow += 1
                assert r_wide.assigned is True
                assert r_wide.arm == r_narrow.arm
            if r_wide.assigned:
                sampled_wide += 1
        assert 0 < sampled_narrow < sampled_wide < 100

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"repo": "not-a-repo"}, "repo"),
            ({"ticket_id": ""}, "ticket_id"),
            ({"initiative_id": "bad\ninit"}, "initiative_id"),
            ({"initiative_id": None, "parent_id": "bad\nparent"}, "parent_id"),
        ],
    )
    def test_invalid_assignment_subject_fails_validation(self, overrides: dict[str, Any], match: str) -> None:
        spec = _valid_spec(mode="shadow")
        with pytest.raises(ExperimentSpecError, match=match):
            assign_experiment(spec, _subject(**overrides))
