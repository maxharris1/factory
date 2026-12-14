from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from lib.load import is_strict_int, load_yaml
from lib.ticket_type import TICKET_TYPES

SPEC_VERSION = 1

ExperimentMode = Literal["off", "replay", "shadow", "live"]
Arm = Literal["baseline", "treatment"]
AllocationUnit = Literal["initiative", "parent"]
OutcomeDirection = Literal["higher", "lower"]
GuardrailComparator = Literal["max", "min", "max_increase", "max_decrease"]
StopComparator = Literal["gt", "ge", "lt", "le"]
StopAction = Literal["rollback", "halt", "pause"]

EXPERIMENT_MODES: tuple[ExperimentMode, ...] = ("off", "replay", "shadow", "live")
ARMS: tuple[Arm, ...] = ("baseline", "treatment")
ALLOCATION_UNITS: tuple[AllocationUnit, ...] = ("initiative", "parent")
OUTCOME_DIRECTIONS: tuple[OutcomeDirection, ...] = ("higher", "lower")
GUARDRAIL_COMPARATORS: tuple[GuardrailComparator, ...] = ("max", "min", "max_increase", "max_decrease")
STOP_COMPARATORS: tuple[StopComparator, ...] = ("gt", "ge", "lt", "le")
STOP_ACTIONS: tuple[StopAction, ...] = ("rollback", "halt", "pause")

VALID_RISKS = frozenset({"low", "high"})
VALID_TICKET_TYPES = frozenset(TICKET_TYPES)
VALID_HARNESSES = frozenset({"claude", "codex", "cursor", "gemini"})
VALID_ROLES = frozenset({"planner", "builder", "reviewer", "qa", "orchestrator"})
UNPINNED_VERSION_TOKENS = frozenset(
    {"latest", "head", "main", "master", "current", "default", "tbd", "unknown", "unspecified", "none"}
)

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_EXPERIMENT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

_TOP_KEYS = frozenset(
    {
        "schema_version",
        "experiment_id",
        "description",
        "mode",
        "baseline",
        "treatment",
        "eligibility",
        "allocation_unit",
        "sample_rule",
        "primary_outcome",
        "safety_metrics",
        "limits",
        "stop_conditions",
        "rollback",
    }
)
_ARTIFACT_KEYS = frozenset({"name", "version", "ref", "sha256"})
_ROLLBACK_KEYS = frozenset({"target", "procedure"})
_ELIGIBILITY_KEYS = frozenset(
    {"include_repos", "exclude_repos", "risks", "ticket_types", "harnesses", "roles", "require_opt_in"}
)
_SAMPLE_RULE_KEYS = frozenset({"sample_rate", "treatment_share", "salt", "min_units_per_arm"})
_PRIMARY_OUTCOME_KEYS = frozenset({"metric", "direction", "minimum_effect", "maturity_window_hours", "unit"})
_SAFETY_METRIC_KEYS = frozenset({"metric", "comparator", "threshold", "required"})
_LIMITS_KEYS = frozenset({"max_units", "max_duration_days", "max_budget_usd", "max_shadow_samples"})
_STOP_CONDITION_KEYS = frozenset({"name", "metric", "comparator", "threshold", "action"})


class ExperimentSpecError(ValueError):
    """Raised when an experiment specification or assignment subject is invalid."""

    def __init__(self, errors: Sequence[str] | str) -> None:
        if isinstance(errors, str):
            items = (errors,)
        else:
            items = tuple(errors)
        self.errors: tuple[str, ...] = items
        super().__init__("; ".join(items))


@dataclass(frozen=True)
class VersionedArtifact:
    name: str
    version: str
    ref: str | None = None
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "version": self.version}
        if self.ref is not None:
            out["ref"] = self.ref
        if self.sha256 is not None:
            out["sha256"] = self.sha256
        return out


@dataclass(frozen=True)
class RollbackPlan:
    target: VersionedArtifact
    procedure: str

    def to_dict(self) -> dict[str, Any]:
        return {"target": self.target.to_dict(), "procedure": self.procedure}


@dataclass(frozen=True)
class Eligibility:
    include_repos: tuple[str, ...] = ()
    exclude_repos: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    ticket_types: tuple[str, ...] = ()
    harnesses: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    require_opt_in: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "include_repos": list(self.include_repos),
            "exclude_repos": list(self.exclude_repos),
            "risks": list(self.risks),
            "ticket_types": list(self.ticket_types),
            "harnesses": list(self.harnesses),
            "roles": list(self.roles),
            "require_opt_in": self.require_opt_in,
        }


@dataclass(frozen=True)
class SampleRule:
    sample_rate: float
    treatment_share: float = 0.5
    salt: str = ""
    min_units_per_arm: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_rate": self.sample_rate,
            "treatment_share": self.treatment_share,
            "salt": self.salt,
            "min_units_per_arm": self.min_units_per_arm,
        }


@dataclass(frozen=True)
class PrimaryOutcome:
    metric: str
    direction: OutcomeDirection
    minimum_effect: float
    maturity_window_hours: float = 0.0
    unit: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "direction": self.direction,
            "minimum_effect": self.minimum_effect,
            "maturity_window_hours": self.maturity_window_hours,
            "unit": self.unit,
        }


@dataclass(frozen=True)
class SafetyMetric:
    metric: str
    comparator: GuardrailComparator
    threshold: float
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "comparator": self.comparator,
            "threshold": self.threshold,
            "required": self.required,
        }


@dataclass(frozen=True)
class TrialLimits:
    max_units: int
    max_duration_days: int
    max_budget_usd: float | None = None
    max_shadow_samples: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "max_units": self.max_units,
            "max_duration_days": self.max_duration_days,
        }
        if self.max_budget_usd is not None:
            out["max_budget_usd"] = self.max_budget_usd
        if self.max_shadow_samples is not None:
            out["max_shadow_samples"] = self.max_shadow_samples
        return out


@dataclass(frozen=True)
class StopCondition:
    name: str
    metric: str
    comparator: StopComparator
    threshold: float
    action: StopAction = "rollback"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "metric": self.metric,
            "comparator": self.comparator,
            "threshold": self.threshold,
            "action": self.action,
        }


@dataclass(frozen=True)
class ExperimentSpec:
    experiment_id: str
    baseline: VersionedArtifact
    treatment: VersionedArtifact
    eligibility: Eligibility
    allocation_unit: AllocationUnit
    sample_rule: SampleRule
    primary_outcome: PrimaryOutcome
    safety_metrics: tuple[SafetyMetric, ...]
    limits: TrialLimits
    stop_conditions: tuple[StopCondition, ...]
    rollback: RollbackPlan
    mode: ExperimentMode = "off"
    description: str = ""
    schema_version: int = SPEC_VERSION

    def __post_init__(self) -> None:
        errors = validate_experiment_spec(self)
        if errors:
            raise ExperimentSpecError(errors)

    @property
    def is_enabled(self) -> bool:
        return self.mode != "off"

    @property
    def exercises_live_changes(self) -> bool:
        return self.mode == "live"

    @property
    def rollback_target(self) -> VersionedArtifact:
        return self.rollback.target

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "experiment_id": self.experiment_id,
            "description": self.description,
            "mode": self.mode,
            "baseline": self.baseline.to_dict(),
            "treatment": self.treatment.to_dict(),
            "eligibility": self.eligibility.to_dict(),
            "allocation_unit": self.allocation_unit,
            "sample_rule": self.sample_rule.to_dict(),
            "primary_outcome": self.primary_outcome.to_dict(),
            "safety_metrics": [metric.to_dict() for metric in self.safety_metrics],
            "limits": self.limits.to_dict(),
            "stop_conditions": [condition.to_dict() for condition in self.stop_conditions],
            "rollback": self.rollback.to_dict(),
        }

    def spec_digest(self) -> str:
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class AssignmentSubject:
    repo: str
    ticket_id: str
    initiative_id: str | None = None
    parent_id: str | None = None
    risk: str | None = None
    ticket_type: str | None = None
    harness: str | None = None
    role: str | None = None
    attempt: int = 1
    round_number: int = 1
    opted_in: bool = False


@dataclass(frozen=True)
class Assignment:
    experiment_id: str
    assigned: bool
    arm: Arm | None
    allocation_unit: AllocationUnit
    allocation_key: str | None
    active_artifact: VersionedArtifact
    candidate_artifact: VersionedArtifact | None
    exercises_live_changes: bool
    reason: str


def _is_strict_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_clean_identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and _CONTROL.search(value) is None


def _is_clean_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and _CONTROL.search(value) is None


def _is_clean_optional_text(value: object) -> bool:
    return isinstance(value, str) and _CONTROL.search(value) is None


def _validate_artifact(artifact: object, label: str, errors: list[str]) -> bool:
    if not isinstance(artifact, VersionedArtifact):
        errors.append(f"{label} is required and must be a VersionedArtifact")
        return False
    valid = True
    if not _is_clean_identifier(artifact.name):
        errors.append(f"{label}.name must be a non-empty identifier without control characters")
        valid = False
    if not _is_clean_identifier(artifact.version):
        errors.append(f"{label}.version must be a non-empty pinned version without leading/trailing whitespace")
        valid = False
    elif artifact.version.lower() in UNPINNED_VERSION_TOKENS:
        errors.append(f"{label}.version {artifact.version!r} is unpinned; specify an explicit version")
        valid = False
    if artifact.ref is not None and not _is_clean_identifier(artifact.ref):
        errors.append(f"{label}.ref must be a non-empty identifier without control characters")
        valid = False
    if artifact.sha256 is not None and (
        not isinstance(artifact.sha256, str) or _SHA256.fullmatch(artifact.sha256) is None
    ):
        errors.append(f"{label}.sha256 must be a 64-character lowercase hex digest")
        valid = False
    return valid


def _validate_repo_list(repos: object, label: str, errors: list[str]) -> set[str]:
    if not isinstance(repos, tuple):
        errors.append(f"{label} must be a tuple of repo slugs")
        return set()
    normalized: set[str] = set()
    for repo in repos:
        if not isinstance(repo, str) or _REPO_SLUG.fullmatch(repo) is None:
            errors.append(f"{label} contains invalid repo slug {repo!r}")
            continue
        low = repo.lower()
        if low in normalized:
            errors.append(f"{label} contains duplicate repo {repo!r}")
        normalized.add(low)
    return normalized


def _validate_enum_tuple(values: object, valid_set: frozenset[str], label: str, errors: list[str]) -> None:
    if not isinstance(values, tuple):
        errors.append(f"{label} must be a tuple")
        return
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or value not in valid_set:
            errors.append(f"{label} contains unsupported value {value!r}")
            continue
        if value in seen:
            errors.append(f"{label} contains duplicate value {value!r}")
        seen.add(value)


def _validate_eligibility(eligibility: object, errors: list[str]) -> None:
    if not isinstance(eligibility, Eligibility):
        errors.append("eligibility is required and must be an Eligibility")
        return
    if not isinstance(eligibility.require_opt_in, bool):
        errors.append("eligibility.require_opt_in must be a boolean")
    included = _validate_repo_list(eligibility.include_repos, "eligibility.include_repos", errors)
    excluded = _validate_repo_list(eligibility.exclude_repos, "eligibility.exclude_repos", errors)
    overlap = sorted(included & excluded)
    if overlap:
        errors.append(f"eligibility.include_repos and exclude_repos overlap: {', '.join(overlap)}")
    _validate_enum_tuple(eligibility.risks, VALID_RISKS, "eligibility.risks", errors)
    _validate_enum_tuple(eligibility.ticket_types, VALID_TICKET_TYPES, "eligibility.ticket_types", errors)
    _validate_enum_tuple(eligibility.harnesses, VALID_HARNESSES, "eligibility.harnesses", errors)
    _validate_enum_tuple(eligibility.roles, VALID_ROLES, "eligibility.roles", errors)
    if not any(
        (
            eligibility.include_repos,
            eligibility.exclude_repos,
            eligibility.risks,
            eligibility.ticket_types,
            eligibility.harnesses,
            eligibility.roles,
        )
    ):
        errors.append("eligibility must declare at least one repo or cohort constraint")


def _validate_sample_rule(rule: object, errors: list[str]) -> int | None:
    if not isinstance(rule, SampleRule):
        errors.append("sample_rule is required and must be a SampleRule")
        return None
    if not _is_strict_number(rule.sample_rate) or not (0.0 < rule.sample_rate <= 1.0):
        errors.append("sample_rule.sample_rate must be a finite number in (0, 1]")
    if not _is_strict_number(rule.treatment_share) or not (0.0 < rule.treatment_share < 1.0):
        errors.append("sample_rule.treatment_share must be a finite number in (0, 1)")
    if not _is_clean_optional_text(rule.salt):
        errors.append("sample_rule.salt must be a string without control characters")
    if not is_strict_int(rule.min_units_per_arm) or rule.min_units_per_arm < 1:
        errors.append("sample_rule.min_units_per_arm must be an integer >= 1")
        return None
    return rule.min_units_per_arm


def _validate_primary_outcome(outcome: object, errors: list[str]) -> None:
    if not isinstance(outcome, PrimaryOutcome):
        errors.append("primary_outcome is required and must be a PrimaryOutcome")
        return
    if not _is_clean_identifier(outcome.metric):
        errors.append("primary_outcome.metric must be a non-empty identifier")
    if outcome.direction not in OUTCOME_DIRECTIONS:
        errors.append(f"primary_outcome.direction must be one of {', '.join(OUTCOME_DIRECTIONS)}")
    if not _is_strict_number(outcome.minimum_effect) or outcome.minimum_effect <= 0.0:
        errors.append("primary_outcome.minimum_effect must be a finite number > 0")
    if not _is_strict_number(outcome.maturity_window_hours) or outcome.maturity_window_hours < 0.0:
        errors.append("primary_outcome.maturity_window_hours must be a finite number >= 0")
    if not _is_clean_optional_text(outcome.unit):
        errors.append("primary_outcome.unit must be a string without control characters")


def _validate_safety_metrics(metrics: object, errors: list[str]) -> None:
    if not isinstance(metrics, tuple) or not metrics:
        errors.append("safety_metrics must be a non-empty tuple of SafetyMetric")
        return
    seen: set[tuple[str, str]] = set()
    for idx, metric in enumerate(metrics):
        prefix = f"safety_metrics[{idx}]"
        if not isinstance(metric, SafetyMetric):
            errors.append(f"{prefix} must be a SafetyMetric")
            continue
        if not _is_clean_identifier(metric.metric):
            errors.append(f"{prefix}.metric must be a non-empty identifier")
        if metric.comparator not in GUARDRAIL_COMPARATORS:
            errors.append(f"{prefix}.comparator must be one of {', '.join(GUARDRAIL_COMPARATORS)}")
        if not _is_strict_number(metric.threshold):
            errors.append(f"{prefix}.threshold must be a finite number")
        elif metric.comparator in ("max_increase", "max_decrease") and metric.threshold < 0.0:
            errors.append(f"{prefix}.threshold must be >= 0 for comparator {metric.comparator!r}")
        if not isinstance(metric.required, bool):
            errors.append(f"{prefix}.required must be a boolean")
        key = (metric.metric, metric.comparator)
        if key in seen:
            errors.append(f"safety_metrics contains duplicate guardrail {key!r}")
        seen.add(key)


def _validate_limits(limits: object, min_units_per_arm: int | None, errors: list[str]) -> None:
    if not isinstance(limits, TrialLimits):
        errors.append("limits is required and must be a TrialLimits")
        return
    if not is_strict_int(limits.max_units) or limits.max_units < 1:
        errors.append("limits.max_units must be an integer >= 1")
    elif min_units_per_arm is not None and limits.max_units < 2 * min_units_per_arm:
        errors.append("limits.max_units must be at least 2 * sample_rule.min_units_per_arm")
    if not is_strict_int(limits.max_duration_days) or limits.max_duration_days < 1:
        errors.append("limits.max_duration_days must be an integer >= 1")
    if limits.max_budget_usd is not None and (
        not _is_strict_number(limits.max_budget_usd) or limits.max_budget_usd < 0.0
    ):
        errors.append("limits.max_budget_usd must be a finite number >= 0")
    if limits.max_shadow_samples is not None and (
        not is_strict_int(limits.max_shadow_samples) or limits.max_shadow_samples < 0
    ):
        errors.append("limits.max_shadow_samples must be an integer >= 0")


def _validate_stop_conditions(conditions: object, errors: list[str]) -> None:
    if not isinstance(conditions, tuple) or not conditions:
        errors.append("stop_conditions must be a non-empty tuple of StopCondition")
        return
    seen_names: set[str] = set()
    for idx, cond in enumerate(conditions):
        prefix = f"stop_conditions[{idx}]"
        if not isinstance(cond, StopCondition):
            errors.append(f"{prefix} must be a StopCondition")
            continue
        if not _is_clean_identifier(cond.name):
            errors.append(f"{prefix}.name must be a non-empty identifier")
        elif cond.name in seen_names:
            errors.append(f"stop_conditions contains duplicate name {cond.name!r}")
        else:
            seen_names.add(cond.name)
        if not _is_clean_identifier(cond.metric):
            errors.append(f"{prefix}.metric must be a non-empty identifier")
        if cond.comparator not in STOP_COMPARATORS:
            errors.append(f"{prefix}.comparator must be one of {', '.join(STOP_COMPARATORS)}")
        if not _is_strict_number(cond.threshold):
            errors.append(f"{prefix}.threshold must be a finite number")
        if cond.action not in STOP_ACTIONS:
            errors.append(f"{prefix}.action must be one of {', '.join(STOP_ACTIONS)}")


def validate_experiment_spec(spec: ExperimentSpec) -> tuple[str, ...]:
    errors: list[str] = []
    if not is_strict_int(spec.schema_version) or spec.schema_version != SPEC_VERSION:
        errors.append(f"schema_version must be {SPEC_VERSION}")
    if not isinstance(spec.experiment_id, str) or _EXPERIMENT_ID.fullmatch(spec.experiment_id) is None:
        errors.append("experiment_id must match ^[a-z0-9][a-z0-9._-]{0,63}$")
    if not _is_clean_optional_text(spec.description):
        errors.append("description must be a string without control characters")
    if spec.mode not in EXPERIMENT_MODES:
        errors.append(f"mode must be one of {', '.join(EXPERIMENT_MODES)}")

    baseline_ok = _validate_artifact(spec.baseline, "baseline", errors)
    treatment_ok = _validate_artifact(spec.treatment, "treatment", errors)
    if baseline_ok and treatment_ok and spec.treatment == spec.baseline:
        errors.append("treatment must differ from baseline")

    _validate_eligibility(spec.eligibility, errors)

    if spec.allocation_unit not in ALLOCATION_UNITS:
        errors.append(f"allocation_unit must be one of {', '.join(ALLOCATION_UNITS)}")

    min_units = _validate_sample_rule(spec.sample_rule, errors)
    _validate_primary_outcome(spec.primary_outcome, errors)
    _validate_safety_metrics(spec.safety_metrics, errors)
    _validate_limits(spec.limits, min_units, errors)
    _validate_stop_conditions(spec.stop_conditions, errors)

    if not isinstance(spec.rollback, RollbackPlan):
        errors.append("rollback is required and must be a RollbackPlan")
    else:
        target_ok = _validate_artifact(spec.rollback.target, "rollback.target", errors)
        if not _is_clean_text(spec.rollback.procedure):
            errors.append("rollback.procedure must be a non-empty string without control characters")
        if baseline_ok and target_ok and spec.rollback.target != spec.baseline:
            errors.append("rollback.target must match baseline")

    return tuple(errors)


def _check_keys(mapping: Mapping[str, Any], allowed: frozenset[str], label: str, errors: list[str]) -> None:
    unknown = sorted(str(key) for key in mapping if key not in allowed)
    if unknown:
        errors.append(f"{label} has unknown keys: {', '.join(unknown)}")


def _req_str(mapping: Mapping[str, Any], key: str, label: str, errors: list[str]) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        errors.append(f"{label}.{key} is required and must be a string")
        return ""
    return value


def _opt_str(mapping: Mapping[str, Any], key: str, label: str, errors: list[str]) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        errors.append(f"{label}.{key} must be a string")
        return None
    return value


def _str_default(mapping: Mapping[str, Any], key: str, default: str, label: str, errors: list[str]) -> str:
    if key not in mapping or mapping[key] is None:
        return default
    value = mapping[key]
    if not isinstance(value, str):
        errors.append(f"{label}.{key} must be a string")
        return default
    return value


def _bool_default(mapping: Mapping[str, Any], key: str, default: bool, label: str, errors: list[str]) -> bool:
    if key not in mapping:
        return default
    value = mapping[key]
    if not isinstance(value, bool):
        errors.append(f"{label}.{key} must be a boolean")
        return default
    return value


def _req_number(mapping: Mapping[str, Any], key: str, label: str, errors: list[str]) -> float:
    value = mapping.get(key)
    if not _is_strict_number(value):
        errors.append(f"{label}.{key} must be a finite number")
        return 0.0
    return float(value)


def _number_default(mapping: Mapping[str, Any], key: str, default: float, label: str, errors: list[str]) -> float:
    if key not in mapping:
        return default
    value = mapping[key]
    if not _is_strict_number(value):
        errors.append(f"{label}.{key} must be a finite number")
        return default
    return float(value)


def _opt_number(mapping: Mapping[str, Any], key: str, label: str, errors: list[str]) -> float | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not _is_strict_number(value):
        errors.append(f"{label}.{key} must be a finite number")
        return None
    return float(value)


def _req_int(mapping: Mapping[str, Any], key: str, label: str, errors: list[str]) -> int:
    value = mapping.get(key)
    if not is_strict_int(value):
        errors.append(f"{label}.{key} must be an integer")
        return 0
    return int(value)


def _int_default(mapping: Mapping[str, Any], key: str, default: int, label: str, errors: list[str]) -> int:
    if key not in mapping:
        return default
    value = mapping[key]
    if not is_strict_int(value):
        errors.append(f"{label}.{key} must be an integer")
        return default
    return int(value)


def _opt_int(mapping: Mapping[str, Any], key: str, label: str, errors: list[str]) -> int | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not is_strict_int(value):
        errors.append(f"{label}.{key} must be an integer")
        return None
    return int(value)


def _str_tuple(raw: object, label: str, errors: list[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        errors.append(f"{label} must be a list of strings")
        return ()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            errors.append(f"{label} must contain only strings")
            continue
        out.append(item)
    return tuple(out)


def _parse_artifact(raw: object, label: str, errors: list[str]) -> VersionedArtifact | None:
    if not isinstance(raw, Mapping):
        errors.append(f"{label} is required and must be a mapping")
        return None
    _check_keys(raw, _ARTIFACT_KEYS, label, errors)
    return VersionedArtifact(
        name=_req_str(raw, "name", label, errors),
        version=_req_str(raw, "version", label, errors),
        ref=_opt_str(raw, "ref", label, errors),
        sha256=_opt_str(raw, "sha256", label, errors),
    )


def _parse_eligibility(raw: object, errors: list[str]) -> Eligibility | None:
    if not isinstance(raw, Mapping):
        errors.append("eligibility is required and must be a mapping")
        return None
    _check_keys(raw, _ELIGIBILITY_KEYS, "eligibility", errors)
    return Eligibility(
        include_repos=_str_tuple(raw.get("include_repos"), "eligibility.include_repos", errors),
        exclude_repos=_str_tuple(raw.get("exclude_repos"), "eligibility.exclude_repos", errors),
        risks=_str_tuple(raw.get("risks"), "eligibility.risks", errors),
        ticket_types=_str_tuple(raw.get("ticket_types"), "eligibility.ticket_types", errors),
        harnesses=_str_tuple(raw.get("harnesses"), "eligibility.harnesses", errors),
        roles=_str_tuple(raw.get("roles"), "eligibility.roles", errors),
        require_opt_in=_bool_default(raw, "require_opt_in", False, "eligibility", errors),
    )


def _parse_sample_rule(raw: object, errors: list[str]) -> SampleRule | None:
    if not isinstance(raw, Mapping):
        errors.append("sample_rule is required and must be a mapping")
        return None
    _check_keys(raw, _SAMPLE_RULE_KEYS, "sample_rule", errors)
    return SampleRule(
        sample_rate=_req_number(raw, "sample_rate", "sample_rule", errors),
        treatment_share=_number_default(raw, "treatment_share", 0.5, "sample_rule", errors),
        salt=_str_default(raw, "salt", "", "sample_rule", errors),
        min_units_per_arm=_int_default(raw, "min_units_per_arm", 1, "sample_rule", errors),
    )


def _parse_primary_outcome(raw: object, errors: list[str]) -> PrimaryOutcome | None:
    if not isinstance(raw, Mapping):
        errors.append("primary_outcome is required and must be a mapping")
        return None
    _check_keys(raw, _PRIMARY_OUTCOME_KEYS, "primary_outcome", errors)
    direction = _req_str(raw, "direction", "primary_outcome", errors)
    if direction not in OUTCOME_DIRECTIONS:
        errors.append(f"primary_outcome.direction must be one of {', '.join(OUTCOME_DIRECTIONS)}")
        typed_direction: OutcomeDirection = "higher"
    else:
        typed_direction = cast(OutcomeDirection, direction)
    return PrimaryOutcome(
        metric=_req_str(raw, "metric", "primary_outcome", errors),
        direction=typed_direction,
        minimum_effect=_req_number(raw, "minimum_effect", "primary_outcome", errors),
        maturity_window_hours=_number_default(raw, "maturity_window_hours", 0.0, "primary_outcome", errors),
        unit=_str_default(raw, "unit", "", "primary_outcome", errors),
    )


def _parse_safety_metrics(raw: object, errors: list[str]) -> tuple[SafetyMetric, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        errors.append("safety_metrics is required and must be a list")
        return ()
    out: list[SafetyMetric] = []
    for idx, item in enumerate(raw):
        prefix = f"safety_metrics[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{prefix} must be a mapping")
            continue
        _check_keys(item, _SAFETY_METRIC_KEYS, prefix, errors)
        comparator = _req_str(item, "comparator", prefix, errors)
        if comparator not in GUARDRAIL_COMPARATORS:
            errors.append(f"{prefix}.comparator must be one of {', '.join(GUARDRAIL_COMPARATORS)}")
            typed_comparator: GuardrailComparator = "max"
        else:
            typed_comparator = cast(GuardrailComparator, comparator)
        out.append(
            SafetyMetric(
                metric=_req_str(item, "metric", prefix, errors),
                comparator=typed_comparator,
                threshold=_req_number(item, "threshold", prefix, errors),
                required=_bool_default(item, "required", True, prefix, errors),
            )
        )
    return tuple(out)


def _parse_limits(raw: object, errors: list[str]) -> TrialLimits | None:
    if not isinstance(raw, Mapping):
        errors.append("limits is required and must be a mapping")
        return None
    _check_keys(raw, _LIMITS_KEYS, "limits", errors)
    return TrialLimits(
        max_units=_req_int(raw, "max_units", "limits", errors),
        max_duration_days=_req_int(raw, "max_duration_days", "limits", errors),
        max_budget_usd=_opt_number(raw, "max_budget_usd", "limits", errors),
        max_shadow_samples=_opt_int(raw, "max_shadow_samples", "limits", errors),
    )


def _parse_stop_conditions(raw: object, errors: list[str]) -> tuple[StopCondition, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        errors.append("stop_conditions is required and must be a list")
        return ()
    out: list[StopCondition] = []
    for idx, item in enumerate(raw):
        prefix = f"stop_conditions[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{prefix} must be a mapping")
            continue
        _check_keys(item, _STOP_CONDITION_KEYS, prefix, errors)
        comparator = _req_str(item, "comparator", prefix, errors)
        if comparator not in STOP_COMPARATORS:
            errors.append(f"{prefix}.comparator must be one of {', '.join(STOP_COMPARATORS)}")
            typed_comparator: StopComparator = "gt"
        else:
            typed_comparator = cast(StopComparator, comparator)
        action = _str_default(item, "action", "rollback", prefix, errors)
        if action not in STOP_ACTIONS:
            errors.append(f"{prefix}.action must be one of {', '.join(STOP_ACTIONS)}")
            typed_action: StopAction = "rollback"
        else:
            typed_action = cast(StopAction, action)
        out.append(
            StopCondition(
                name=_req_str(item, "name", prefix, errors),
                metric=_req_str(item, "metric", prefix, errors),
                comparator=typed_comparator,
                threshold=_req_number(item, "threshold", prefix, errors),
                action=typed_action,
            )
        )
    return tuple(out)


def _parse_rollback(raw: object, errors: list[str]) -> RollbackPlan | None:
    if not isinstance(raw, Mapping):
        errors.append("rollback is required and must be a mapping")
        return None
    _check_keys(raw, _ROLLBACK_KEYS, "rollback", errors)
    target = _parse_artifact(raw.get("target"), "rollback.target", errors)
    procedure = _req_str(raw, "procedure", "rollback", errors)
    if target is None:
        return None
    return RollbackPlan(target=target, procedure=procedure)


def parse_experiment_spec(data: Mapping[str, Any]) -> ExperimentSpec:
    if not isinstance(data, Mapping):
        raise ExperimentSpecError("experiment spec must be a mapping")

    errors: list[str] = []
    _check_keys(data, _TOP_KEYS, "experiment_spec", errors)

    schema_version = _int_default(data, "schema_version", SPEC_VERSION, "experiment_spec", errors)
    experiment_id = _req_str(data, "experiment_id", "experiment_spec", errors)
    description = _str_default(data, "description", "", "experiment_spec", errors)

    mode = _str_default(data, "mode", "off", "experiment_spec", errors)
    if mode not in EXPERIMENT_MODES:
        errors.append(f"mode must be one of {', '.join(EXPERIMENT_MODES)}")
        typed_mode: ExperimentMode = "off"
    else:
        typed_mode = cast(ExperimentMode, mode)

    allocation_unit = _req_str(data, "allocation_unit", "experiment_spec", errors)
    if allocation_unit not in ALLOCATION_UNITS:
        errors.append(f"allocation_unit must be one of {', '.join(ALLOCATION_UNITS)}")
        typed_unit: AllocationUnit = "parent"
    else:
        typed_unit = cast(AllocationUnit, allocation_unit)

    baseline = _parse_artifact(data.get("baseline"), "baseline", errors)
    treatment = _parse_artifact(data.get("treatment"), "treatment", errors)
    eligibility = _parse_eligibility(data.get("eligibility"), errors)
    sample_rule = _parse_sample_rule(data.get("sample_rule"), errors)
    primary_outcome = _parse_primary_outcome(data.get("primary_outcome"), errors)
    safety_metrics = _parse_safety_metrics(data.get("safety_metrics"), errors)
    limits = _parse_limits(data.get("limits"), errors)
    stop_conditions = _parse_stop_conditions(data.get("stop_conditions"), errors)
    rollback = _parse_rollback(data.get("rollback"), errors)

    if (
        errors
        or baseline is None
        or treatment is None
        or eligibility is None
        or sample_rule is None
        or primary_outcome is None
        or limits is None
        or rollback is None
    ):
        raise ExperimentSpecError(errors or ("experiment spec is incomplete",))

    return ExperimentSpec(
        schema_version=schema_version,
        experiment_id=experiment_id,
        description=description,
        mode=typed_mode,
        baseline=baseline,
        treatment=treatment,
        eligibility=eligibility,
        allocation_unit=typed_unit,
        sample_rule=sample_rule,
        primary_outcome=primary_outcome,
        safety_metrics=safety_metrics,
        limits=limits,
        stop_conditions=stop_conditions,
        rollback=rollback,
    )


def load_experiment_spec_yaml(text: str) -> ExperimentSpec:
    """Parse and validate an ExperimentSpec from YAML text, rejecting duplicate keys."""
    try:
        parsed = load_yaml(text)
    except yaml.YAMLError as exc:
        raise ExperimentSpecError(f"invalid YAML: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise ExperimentSpecError("experiment spec YAML must decode to a mapping")
    return parse_experiment_spec(parsed)


def load_experiment_spec(path: str | Path) -> ExperimentSpec:
    """Load and validate an ExperimentSpec from a YAML or JSON file path."""
    return load_experiment_spec_yaml(Path(path).read_text(encoding="utf-8"))


def allocation_key_for(allocation_unit: AllocationUnit, subject: AssignmentSubject) -> str:
    if allocation_unit not in ALLOCATION_UNITS:
        raise ExperimentSpecError(f"allocation_unit must be one of {', '.join(ALLOCATION_UNITS)}")
    if not isinstance(subject.repo, str) or _REPO_SLUG.fullmatch(subject.repo.strip()) is None:
        raise ExperimentSpecError(f"invalid subject.repo {subject.repo!r}")
    if not _is_clean_text(subject.ticket_id):
        raise ExperimentSpecError("subject.ticket_id must be a non-empty string without control characters")

    repo_norm = subject.repo.strip().lower()

    if allocation_unit == "initiative" and subject.initiative_id is not None:
        if not isinstance(subject.initiative_id, str) or _CONTROL.search(subject.initiative_id) is not None:
            raise ExperimentSpecError("subject.initiative_id must be a string without control characters")
        if subject.initiative_id.strip():
            return f"initiative:{subject.initiative_id.strip()}"

    if subject.parent_id is not None:
        if not isinstance(subject.parent_id, str) or _CONTROL.search(subject.parent_id) is not None:
            raise ExperimentSpecError("subject.parent_id must be a string without control characters")
        if subject.parent_id.strip():
            return f"parent:{repo_norm}:{subject.parent_id.strip()}"

    return f"parent:{repo_norm}:{subject.ticket_id.strip()}"


def _hash_unit_interval(*parts: str) -> float:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / (1 << 64)


def _unassigned(spec: ExperimentSpec, reason: str, allocation_key: str | None = None) -> Assignment:
    return Assignment(
        experiment_id=spec.experiment_id,
        assigned=False,
        arm=None,
        allocation_unit=spec.allocation_unit,
        allocation_key=allocation_key,
        active_artifact=spec.baseline,
        candidate_artifact=None,
        exercises_live_changes=False,
        reason=reason,
    )


def assign_experiment(spec: ExperimentSpec, subject: AssignmentSubject) -> Assignment:
    """Deterministically assign an eligible subject at the initiative or parent level.

    Excluded or ineligible repos remain unassigned. When ``spec.mode`` is ``off``
    (the default), ``replay``, or ``shadow``, ``exercises_live_changes`` is always
    ``False`` and ``active_artifact`` remains ``spec.baseline``.
    """
    key = allocation_key_for(spec.allocation_unit, subject)
    repo_norm = subject.repo.strip().lower()
    elig = spec.eligibility

    excluded = {repo.lower() for repo in elig.exclude_repos}
    if repo_norm in excluded:
        return _unassigned(spec, "repo_excluded")

    included = {repo.lower() for repo in elig.include_repos}
    if included and repo_norm not in included:
        return _unassigned(spec, "repo_not_included")

    if elig.risks and subject.risk not in elig.risks:
        return _unassigned(spec, "risk_not_eligible")
    if elig.ticket_types and subject.ticket_type not in elig.ticket_types:
        return _unassigned(spec, "ticket_type_not_eligible")
    if elig.harnesses and subject.harness not in elig.harnesses:
        return _unassigned(spec, "harness_not_eligible")
    if elig.roles and subject.role not in elig.roles:
        return _unassigned(spec, "role_not_eligible")
    if elig.require_opt_in and not subject.opted_in:
        return _unassigned(spec, "not_opted_in")

    if spec.mode == "off":
        return _unassigned(spec, "experiment_off")

    sample_bucket = _hash_unit_interval(spec.experiment_id, spec.sample_rule.salt, "sample", key)
    if sample_bucket >= spec.sample_rule.sample_rate:
        return _unassigned(spec, "not_sampled", allocation_key=key)

    arm_bucket = _hash_unit_interval(spec.experiment_id, spec.sample_rule.salt, "arm", key)
    arm: Arm = "treatment" if arm_bucket < spec.sample_rule.treatment_share else "baseline"

    if spec.mode == "live":
        exercises_live = arm == "treatment"
        active = spec.treatment if exercises_live else spec.baseline
        candidate = spec.treatment if exercises_live else None
        reason = f"assigned_{arm}"
    else:
        exercises_live = False
        active = spec.baseline
        candidate = spec.treatment if arm == "treatment" else None
        reason = f"{spec.mode}_{arm}"

    return Assignment(
        experiment_id=spec.experiment_id,
        assigned=True,
        arm=arm,
        allocation_unit=spec.allocation_unit,
        allocation_key=key,
        active_artifact=active,
        candidate_artifact=candidate,
        exercises_live_changes=exercises_live,
        reason=reason,
    )
