from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from lib import eval_comment_pass, eval_review_advice, experiment_score
from lib import review_disposition as rd
from lib.eval_build_trial import Builder, BuildRequest, run_trial
from lib.experiment_replay import as_of_input
from lib.experiment_spec import (
    UNPINNED_VERSION_TOKENS,
    VALID_HARNESSES,
    Eligibility,
    ExperimentSpec,
    PrimaryOutcome,
    RollbackPlan,
    SafetyMetric,
    SampleRule,
    StopCondition,
    TrialLimits,
    VersionedArtifact,
    _hash_unit_interval,
    parse_experiment_spec,
)
from lib.load import is_strict_int
from lib.review_calibration import BROKEN, GOOD, VERDICTS, Label
from lib.reviewer_pilot import _canonical, _write_private

FORMAT = "skill-trial/1"
_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._#/:-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_KEYS = frozenset({"hypothesis", "environment", "repeats", "max_draw_usd", "development_ids", "cases", "experiment"})
DrawStatus = Literal["passed", "failed", "setup_failure", "timeout", "non_adherent", "unknown"]
DrawSource = Literal["double", "captured"]
DRAW_STATUSES: tuple[DrawStatus, ...] = ("passed", "failed", "setup_failure", "timeout", "non_adherent", "unknown")
DRAW_SOURCES: tuple[DrawSource, ...] = ("double", "captured")
_REQUIRED_USAGE_TOKEN_KEYS = ("input_tokens", "output_tokens")
_OPTIONAL_USAGE_TOKEN_KEYS = ("cache_creation_input_tokens", "cache_read_input_tokens")
_USAGE_FIELDS = ("tokens", "cost_usd", "seconds")
_RULING_KEYS = frozenset({"item_id", "case_id", "repeat", "text"})


@dataclass(frozen=True)
class Hypothesis:
    name: str
    role: str
    arms: tuple[str, str]
    skill_files: tuple[str, ...]
    prompts: Callable[[Mapping[str, str]], tuple[str, str]]
    needs_blind_judgment: bool
    guardrails: tuple[SafetyMetric, ...]


def _comment_pass_baseline(skills: Mapping[str, str]) -> eval_comment_pass.Prompt:
    brief = f"- `/factory/{eval_comment_pass.HELPER_FILE}`\n"
    return eval_comment_pass.Prompt(brief, skills)


def comment_pass_prompt(checkout: Path) -> eval_comment_pass.Prompt:
    skills = {path: (checkout / path).read_text(encoding="utf-8") for path in HYPOTHESES["comment-pass"].skill_files}
    return _comment_pass_baseline(skills)


def _comment_pass_prompts(skills: Mapping[str, str]) -> tuple[str, str]:
    baseline = _comment_pass_baseline(skills)
    return baseline.sha256(), eval_comment_pass.isolate(baseline).sha256()


def _deletion_advice_prompts(skills: Mapping[str, str]) -> tuple[str, str]:
    router = str(eval_review_advice.ROUTER.relative_to(eval_review_advice.ROOT))
    sources = {**eval_review_advice.production_sources(), "router": skills[router]}
    variants = eval_review_advice.build_variants(sources)
    control, omission = (eval_review_advice.render_input(arm).encode() for arm in (variants.control, variants.omission))
    return hashlib.sha256(control).hexdigest(), hashlib.sha256(omission).hexdigest()


HYPOTHESES = {
    "comment-pass": Hypothesis(
        "comment-pass", "builder", (eval_comment_pass.BASELINE, eval_comment_pass.VARIANT),
        (eval_comment_pass.ROUTER, eval_comment_pass.HELPER_FILE), _comment_pass_prompts,
        False,
        (
            SafetyMetric("correct", "max_decrease", 0.0, required=True),
            SafetyMetric("comment_errors", "max_increase", 0.0, required=True),
        ),
    ),
    "deletion-advice": Hypothesis(
        "deletion-advice", "reviewer", ("control", "omission"),
        ("skills/factory/factory-reviewer/SKILL.md",), _deletion_advice_prompts,
        True,
        (
            SafetyMetric("correct", "max_decrease", 0.0, required=True),
            SafetyMetric("missed_defects", "max_increase", 0.0, required=True),
            SafetyMetric("false_approvals", "max_increase", 0.0, required=True),
        ),
    ),
}


def _environment(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping) or set(raw) != {"harness", "model", "effort"}:
        raise ValueError("environment must pin exactly one harness, model and effort for both arms")
    if raw["harness"] not in VALID_HARNESSES:
        raise ValueError(f"unsupported harness {raw['harness']!r}")
    for key in ("model", "effort"):
        value = raw[key]
        if not isinstance(value, str) or not value.strip() or value.strip().lower() in UNPINNED_VERSION_TOKENS:
            raise ValueError(f"environment.{key} must be pinned")
    return {key: raw[key] for key in ("harness", "model", "effort")}


def _cases(raw: object, development: set[str]) -> dict[str, dict[str, str]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or not raw:
        raise ValueError("cases must be a non-empty list of held-out cases")
    cases: dict[str, dict[str, str]] = {}
    for row in raw:
        if not isinstance(row, Mapping) or set(row) != {"id", "input_sha256", "eligibility"}:
            raise ValueError("each case needs exactly id, input_sha256 and eligibility")
        case_id, digest, eligibility = row["id"], row["input_sha256"], row["eligibility"]
        if not isinstance(case_id, str) or not _CASE_ID.fullmatch(case_id):
            raise ValueError(f"invalid case id {case_id!r}")
        if case_id in cases:
            raise ValueError(f"duplicate case {case_id}")
        if case_id in development:
            raise ValueError(f"case {case_id} is in the development set, not held out")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError(f"case {case_id} needs a 64-character input_sha256")
        if eligibility not in ("eligible", "control") and not (
            isinstance(eligibility, str) and eligibility.startswith("excluded:") and eligibility != "excluded:"
        ):
            raise ValueError(f"case {case_id} eligibility must be eligible, control or excluded:<reason>")
        cases[case_id] = {"input_sha256": digest, "eligibility": eligibility}
    return dict(sorted(cases.items()))


def _scope(spec: ExperimentSpec, hypothesis: Hypothesis, harness: str) -> None:
    if spec.mode != "replay":
        raise ValueError("a skill trial freezes a replay experiment; it never runs shadow or live")
    roles, harnesses = spec.eligibility.roles, spec.eligibility.harnesses
    if roles != (hypothesis.role,):
        raise ValueError(f"experiment eligibility must name only the {hypothesis.role} role")
    if harnesses and harnesses != (harness,):
        raise ValueError("experiment eligibility must name only the pinned harness")


def _require_limits(experiment: Mapping[str, Any], repeats: object, max_draw: object) -> None:
    limits = experiment.get("limits")
    if not isinstance(limits, Mapping):
        raise ValueError("blocked: missing-limit:limits")
    for name, value in (
        ("max_units", limits.get("max_units")), ("max_duration_days", limits.get("max_duration_days")),
        ("repeats", repeats),
    ):
        if not is_strict_int(value) or value < 1:
            raise ValueError(f"blocked: missing-limit:{name}")
    budget = limits.get("max_budget_usd")
    for name, value in (("max_budget_usd", budget), ("max_draw_usd", max_draw)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"blocked: missing-limit:{name}")
    if max_draw > budget:
        raise ValueError("max_draw_usd must be positive and within max_budget_usd")
    stops = experiment.get("stop_conditions")
    if not isinstance(stops, list) or not stops:
        raise ValueError("blocked: missing-limit:stop_conditions")


def freeze(raw: Mapping[str, object], checkout: Path) -> dict:
    if not isinstance(raw, Mapping):
        raise ValueError("expected a trial mapping")
    experiment = raw.get("experiment")
    if not isinstance(experiment, Mapping):
        raise ValueError("experiment must be a mapping")
    repeats, max_draw = raw.get("repeats"), raw.get("max_draw_usd")
    _require_limits(experiment, repeats, max_draw)
    if set(raw) != _KEYS:
        raise ValueError(f"trial must hold exactly: {', '.join(sorted(_KEYS))}")
    hypothesis = HYPOTHESES.get(str(raw["hypothesis"]))
    if hypothesis is None:
        raise ValueError(f"hypothesis must be one of {', '.join(HYPOTHESES)}")
    environment = _environment(raw["environment"])
    spec = parse_experiment_spec(experiment)
    _scope(spec, hypothesis, environment["harness"])
    budget = spec.limits.max_budget_usd
    development = raw["development_ids"]
    if not isinstance(development, list) or not all(isinstance(item, str) for item in development):
        raise ValueError("development_ids must be a list of case ids")
    cases = _cases(raw["cases"], set(development))

    skills = {path: (checkout / path).read_text(encoding="utf-8") for path in hypothesis.skill_files}
    prompts = dict(zip(hypothesis.arms, hypothesis.prompts(skills), strict=True))
    baseline, treatment = hypothesis.arms
    rule = spec.sample_rule
    assignment = []
    for case_id, case in cases.items():
        if case["eligibility"].startswith("excluded:"):
            continue
        for repeat in range(1, repeats + 1):
            first = _hash_unit_interval(spec.experiment_id, rule.salt, "order", case_id, str(repeat)) < 0.5
            order = [baseline, treatment] if first else [treatment, baseline]
            assignment.append({"case_id": case_id, "repeat": repeat, "order": order})
    eligible = sum(case["eligibility"] == "eligible" for case in cases.values())
    return {
        "format": FORMAT,
        "hypothesis": hypothesis.name,
        "role": hypothesis.role,
        "arms": {"baseline": baseline, "treatment": treatment},
        "environment": environment,
        "skill_sha256": {path: hashlib.sha256(text.encode()).hexdigest() for path, text in skills.items()},
        "prompt_sha256": prompts,
        "cases": cases,
        "development_sha256": hashlib.sha256(_canonical(sorted(set(development)))).hexdigest(),
        "eligibility": spec.eligibility.to_dict(),
        "assignment": assignment,
        "repeats": repeats,
        "min_independent_units": {"cases": rule.min_units_per_arm, "eligible": eligible,
                                  "powered": eligible >= rule.min_units_per_arm},
        "cost_ceiling": {"max_budget_usd": budget, "max_draw_usd": max_draw,
                         "worst_case_usd": len(assignment) * 2 * max_draw},
        "limits": spec.limits.to_dict(),
        "stop_conditions": [condition.to_dict() for condition in spec.stop_conditions],
        "promotion_threshold": {
            key: spec.primary_outcome.to_dict()[key] for key in ("metric", "direction", "minimum_effect")
        },
        "spec_sha256": spec.spec_digest(),
    }


def digest(prereg: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical(prereg)).hexdigest()


def changed(pinned: Mapping[str, object], current: Mapping[str, object]) -> list[str]:
    fields = []
    for key in sorted(set(pinned) | set(current)):
        before, after = pinned.get(key), current.get(key)
        if before == after:
            continue
        if isinstance(before, Mapping) and isinstance(after, Mapping):
            fields += [f"{key}.{sub}" for sub in sorted(set(before) | set(after)) if before.get(sub) != after.get(sub)]
        else:
            fields.append(key)
    return fields


def pin(prereg: Mapping[str, object], directory: Path) -> None:
    _write_private(directory, {"prereg.json": _canonical({**prereg, "prereg_sha256": digest(prereg)}) + b"\n"})


def load_pin(directory: Path) -> dict:
    pinned = json.loads((directory / "prereg.json").read_bytes())
    claimed = pinned.pop("prereg_sha256", None)
    if claimed != digest(pinned):
        raise ValueError("pinned preregistration does not match its digest")
    return pinned


_DRAW_REQUIRED = (
    "hypothesis", "case_id", "repeat", "arm", "status", "retries", "outcomes",
    "tokens", "cost_usd", "seconds", "input_sha256", "prompt_sha256", "harness", "model", "source",
)


def _finite_number(value: object, name: str, *, nonneg: bool = False, strict_int: bool = False) -> Any:
    if value is None:
        return None
    if strict_int:
        if not is_strict_int(value) or (nonneg and value < 0):
            raise ValueError(f"{name} must be a non-negative integer or null")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or (nonneg and value < 0):
        raise ValueError(f"{name} must be a valid finite number or null")
    return float(value) if nonneg else value


def _normalize_ruling(
    raw: Mapping[str, Any], *, case_id: str | None = None, repeat: int | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping) or set(raw) != _RULING_KEYS:
        raise ValueError("pending ruling must contain exactly item_id, case_id, repeat and text")
    item_id, item_case, item_repeat, text = raw["item_id"], raw["case_id"], raw["repeat"], raw["text"]
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError("pending ruling item_id must be a non-empty string")
    if not isinstance(item_case, str) or not _CASE_ID.fullmatch(item_case):
        raise ValueError(f"invalid pending ruling case_id {item_case!r}")
    if case_id is not None and item_case != case_id:
        raise ValueError(f"pending ruling case_id {item_case!r} does not match draw case_id {case_id!r}")
    if not is_strict_int(item_repeat) or item_repeat < 1:
        raise ValueError("pending ruling repeat must be an integer >= 1")
    if repeat is not None and item_repeat != repeat:
        raise ValueError(f"pending ruling repeat {item_repeat} does not match draw repeat {repeat}")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("pending ruling text must be a non-empty string")
    return {"item_id": item_id, "case_id": item_case, "repeat": item_repeat, "text": text}


@dataclass(frozen=True)
class Draw:
    hypothesis: str
    case_id: str
    repeat: int
    arm: str
    status: DrawStatus
    retries: int
    outcomes: Mapping[str, float | int | None]
    tokens: int | None
    cost_usd: float | None
    seconds: float | None
    input_sha256: str
    prompt_sha256: str
    harness: str
    model: str
    source: DrawSource
    reason: str | None = None
    effort: str | None = None
    audit_reasons: tuple[str, ...] = ()
    pending_rulings: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        hypothesis = HYPOTHESES.get(self.hypothesis)
        if hypothesis is None:
            raise ValueError(f"unknown draw hypothesis {self.hypothesis!r}")
        if self.arm not in hypothesis.arms:
            raise ValueError(f"arm {self.arm!r} does not belong to {self.hypothesis}")
        if not isinstance(self.case_id, str) or not _CASE_ID.fullmatch(self.case_id):
            raise ValueError(f"invalid draw case_id {self.case_id!r}")
        if not is_strict_int(self.repeat) or self.repeat < 1:
            raise ValueError("draw repeat must be an integer >= 1")
        if self.status not in DRAW_STATUSES or self.source not in DRAW_SOURCES:
            raise ValueError(f"invalid draw status/source {self.status!r}/{self.source!r}")
        if not is_strict_int(self.retries) or self.retries < 0:
            raise ValueError("draw retries must be a non-negative integer")
        if not isinstance(self.outcomes, Mapping):
            raise ValueError("draw outcomes must be a mapping")
        cleaned = {str(k): _finite_number(v, f"outcome {k}") for k, v in self.outcomes.items()}
        object.__setattr__(self, "tokens", _finite_number(self.tokens, "tokens", nonneg=True, strict_int=True))
        object.__setattr__(self, "cost_usd", _finite_number(self.cost_usd, "cost_usd", nonneg=True))
        object.__setattr__(self, "seconds", _finite_number(self.seconds, "seconds", nonneg=True))
        for field in _USAGE_FIELDS:
            top = getattr(self, field)
            if field in cleaned and cleaned[field] != top:
                raise ValueError(f"draw outcomes[{field!r}] must match draw {field}")
            cleaned[field] = top
        object.__setattr__(self, "outcomes", MappingProxyType(cleaned))
        for field in ("input_sha256", "prompt_sha256"):
            val = getattr(self, field)
            if not isinstance(val, str) or not _SHA256.fullmatch(val):
                raise ValueError(f"draw {field} must be a 64-character hex digest")
        if self.harness not in VALID_HARNESSES or not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("draw harness and model must be valid and non-empty")
        if self.effort is not None and (not isinstance(self.effort, str) or not self.effort.strip()):
            raise ValueError("draw effort must be non-empty when set")
        if isinstance(self.audit_reasons, (str, bytes)) or not isinstance(self.audit_reasons, Sequence):
            raise ValueError("draw audit_reasons must be a sequence of strings")
        cleaned_audit = tuple(dict.fromkeys(self.audit_reasons))
        if any(not isinstance(r, str) or not r.strip() for r in cleaned_audit):
            raise ValueError("draw audit_reasons entries must be non-empty strings")
        object.__setattr__(self, "audit_reasons", cleaned_audit)
        if isinstance(self.pending_rulings, (str, bytes)) or not isinstance(self.pending_rulings, Sequence):
            raise ValueError("draw pending_rulings must be a sequence of ruling mappings")
        cleaned_rulings = [
            _normalize_ruling(item, case_id=self.case_id, repeat=self.repeat) for item in self.pending_rulings
        ]
        if len({item["item_id"] for item in cleaned_rulings}) != len(cleaned_rulings):
            raise ValueError("draw pending_rulings has duplicate item_id")
        if cleaned_rulings and not hypothesis.needs_blind_judgment:
            raise ValueError(f"hypothesis {self.hypothesis!r} does not accept pending_rulings")
        cleaned_rulings.sort(key=lambda item: item["item_id"])
        object.__setattr__(self, "pending_rulings", tuple(MappingProxyType(item) for item in cleaned_rulings))
        if self.status == "passed" and self.reason is not None:
            raise ValueError("passed draw must not carry a failure reason")
        if self.status == "passed" and cleaned_audit:
            raise ValueError("passed draw must not carry audit reasons")
        if self.status != "passed" and (not isinstance(self.reason, str) or not self.reason.strip()):
            object.__setattr__(self, "reason", self.status)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):
            val = getattr(self, f.name)
            if f.name == "outcomes":
                out[f.name] = dict(val)
            elif f.name == "audit_reasons":
                out[f.name] = list(val)
            elif f.name == "pending_rulings":
                out[f.name] = [dict(item) for item in val]
            else:
                out[f.name] = val
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Draw:
        if not isinstance(raw, Mapping):
            raise ValueError("draw row must be a mapping")
        missing = [key for key in _DRAW_REQUIRED if key not in raw]
        if missing:
            raise ValueError(f"draw row missing fields: {', '.join(missing)}")
        return cls(
            **{key: raw[key] for key in _DRAW_REQUIRED},
            reason=raw.get("reason"),
            effort=raw.get("effort"),
            audit_reasons=raw.get("audit_reasons", ()),
            pending_rulings=raw.get("pending_rulings", ()),
        )


@dataclass(frozen=True)
class AdviceRun:
    delivery: eval_review_advice.Delivery
    output: eval_review_advice.ReviewOutput | None
    retries: int = 0
    cost_usd: float | None = None
    seconds: float | None = None
    status: Literal["completed", "setup_failure", "timeout"] = "completed"

    def __post_init__(self) -> None:
        if not is_strict_int(self.retries) or self.retries < 0:
            raise ValueError("retries must be a non-negative integer")
        if self.status not in ("completed", "setup_failure", "timeout"):
            raise ValueError(f"invalid advice run status {self.status!r}")
        object.__setattr__(self, "cost_usd", _finite_number(self.cost_usd, "cost_usd", nonneg=True))
        object.__setattr__(self, "seconds", _finite_number(self.seconds, "seconds", nonneg=True))


AdviceRunner = Callable[[eval_review_advice.Arm, int], AdviceRun]


@dataclass(frozen=True)
class AdviceEvaluation:
    draws: tuple[Draw, ...]
    packet: eval_review_advice.BlindPacket
    human_rulings_needed: tuple[dict[str, Any], ...]


def _transcript_usage(transcript: Sequence[Mapping[str, Any]] | None) -> tuple[int | None, float | None]:
    result = next((e for e in reversed(tuple(transcript or ())) if isinstance(e, Mapping) and e.get("type") == "result"), None)
    if result is None:
        return None, None
    tokens: int | None = None
    usage = result.get("usage")
    if isinstance(usage, Mapping):
        if "total_tokens" in usage and usage["total_tokens"] is not None:
            total = usage["total_tokens"]
            if is_strict_int(total) and total >= 0:
                tokens = total
        elif all(k in usage for k in _REQUIRED_USAGE_TOKEN_KEYS):
            parts = [usage[k] for k in _REQUIRED_USAGE_TOKEN_KEYS] + [
                usage[k] for k in _OPTIONAL_USAGE_TOKEN_KEYS if k in usage
            ]
            if all(is_strict_int(v) and v >= 0 for v in parts):
                tokens = sum(parts)
    ms = result.get("duration_ms")
    seconds = float(ms) / 1000.0 if not isinstance(ms, bool) and isinstance(ms, (int, float)) and math.isfinite(ms) and ms >= 0 else None
    return tokens, seconds


def _validate_prereg(prereg: Mapping[str, Any], expected: str | None = None) -> Hypothesis:
    if prereg.get("format") != FORMAT:
        raise ValueError(f"expected preregistration format {FORMAT}")
    name = str(prereg.get("hypothesis"))
    hypothesis = HYPOTHESES.get(name)
    if hypothesis is None:
        raise ValueError(f"unknown preregistered hypothesis {name!r}")
    if expected is not None and name != expected:
        raise ValueError(f"expected hypothesis {expected!r}, got {name!r}")
    ceiling = prereg.get("cost_ceiling")
    if not isinstance(ceiling, Mapping):
        raise ValueError("blocked: missing-limit:max_draw_usd")
    _require_limits(prereg, prereg.get("repeats"), ceiling.get("max_draw_usd"))
    if ceiling.get("max_budget_usd") is None:
        raise ValueError("blocked: missing-limit:max_budget_usd")
    if ceiling["max_budget_usd"] != prereg["limits"]["max_budget_usd"]:
        raise ValueError("blocked: cost ceiling does not match max_budget_usd")
    return hypothesis


def _validate_draws(prereg: Mapping[str, Any], hypothesis: Hypothesis, draws: Sequence[Draw]) -> None:
    cases, prompts, env, repeats = prereg["cases"], prereg["prompt_sha256"], prereg["environment"], prereg["repeats"]
    seen: set[tuple[str, int, str]] = set()
    for draw in draws:
        if draw.hypothesis != hypothesis.name:
            raise ValueError(f"draw belongs to hypothesis {draw.hypothesis!r}, not {hypothesis.name!r}")
        if draw.case_id not in cases:
            raise ValueError(f"draw references unpinned case {draw.case_id!r}")
        if draw.input_sha256 != cases[draw.case_id]["input_sha256"]:
            raise ValueError(f"draw for {draw.case_id} does not match pinned input_sha256")
        if draw.prompt_sha256 != prompts[draw.arm]:
            raise ValueError(f"draw for {draw.case_id}/{draw.arm} does not match pinned prompt_sha256")
        for field in ("harness", "model", "effort"):
            val = getattr(draw, field)
            if val is not None and val != env[field]:
                raise ValueError(f"draw {field} {val!r} does not match pinned {env[field]!r}")
        if draw.repeat > repeats:
            raise ValueError(f"draw repeat {draw.repeat} exceeds preregistered repeats {repeats}")
        key = (draw.case_id, draw.repeat, draw.arm)
        if key in seen:
            raise ValueError(f"duplicate draw for {draw.case_id} repeat {draw.repeat} arm {draw.arm}")
        seen.add(key)


def _assignment_rows(
    prereg: Mapping[str, Any], hypothesis: Hypothesis, active_case_ids: Sequence[str], repeat: int,
) -> list[tuple[str, tuple[str, str]]]:
    expected_arms = set(hypothesis.arms)
    rows: list[tuple[str, tuple[str, str]]] = []
    seen: set[str] = set()
    for row in prereg["assignment"]:
        if row["repeat"] != repeat:
            continue
        case_id = str(row["case_id"])
        order = tuple(str(arm) for arm in row["order"])
        if case_id in seen:
            raise ValueError(f"duplicate assignment for {case_id} repeat {repeat}")
        if len(order) != 2 or set(order) != expected_arms:
            raise ValueError(f"invalid assignment order {order!r} for {hypothesis.name}")
        seen.add(case_id)
        rows.append((case_id, (order[0], order[1])))
    if seen != set(active_case_ids):
        raise ValueError(f"preregistered assignment for repeat {repeat} does not match active cases")
    return rows


def _comment_pass_audit(arm: str, helper: Mapping[str, Any]) -> tuple[str, ...]:
    reasons: list[str] = []
    if helper["crossover"]:
        reasons.append("crossover")
    if helper["unconfirmed"]:
        reasons.append("unconfirmed-helper")
    if arm == eval_comment_pass.BASELINE and helper["eligible"] and helper["status"] in ("omitted", "unknown"):
        reasons.append(f"helper-{helper['status']}")
    elif helper["status"] == "unknown":
        reasons.append("helper-unknown")
    return tuple(dict.fromkeys(reasons))


def _comment_pass_status(
    arm: str, raw_status: str, helper: Mapping[str, Any],
) -> tuple[DrawStatus, str | None, tuple[str, ...]]:
    audit_reasons = _comment_pass_audit(arm, helper)
    if raw_status in ("timeout", "setup_failure"):
        return raw_status, raw_status, audit_reasons
    if raw_status == "product_failure":
        return "failed", "product_failure", audit_reasons
    is_non_adherent = (
        helper["crossover"]
        or helper["unconfirmed"]
        or (arm == eval_comment_pass.BASELINE and helper["eligible"] and helper["status"] in ("omitted", "unknown"))
    )
    if is_non_adherent:
        return "non_adherent", ",".join(audit_reasons), audit_reasons
    if audit_reasons:
        return "unknown", audit_reasons[0], audit_reasons
    return "passed", None, ()


def comment_pass_draws(
    prereg: Mapping[str, Any], study: eval_comment_pass.Study, runner: eval_comment_pass.Runner, *, source: DrawSource = "double",
) -> tuple[Draw, ...]:
    hypothesis = _validate_prereg(prereg, "comment-pass")
    env = prereg["environment"]
    for key in ("model", "effort"):
        if [pin for pin in study.environment.tools if pin.startswith(f"{key}:")] != [f"{key}:{env[key]}"]:
            raise ValueError(f"study environment must pin {key}:{env[key]}")
    by_id = {case.work.id: (case, variant) for case, variant in zip(study.cases, study.variants, strict=True)}
    active_by_id: dict[str, tuple[eval_comment_pass.Case, eval_comment_pass.Prompt]] = {}
    for case_id, meta in sorted(prereg["cases"].items()):
        eligibility = meta["eligibility"]
        if eligibility.startswith("excluded:"):
            continue
        if case_id not in by_id:
            raise ValueError(f"missing study case {case_id!r}")
        case, variant = by_id[case_id]
        if case.control != (eligibility == "control"):
            raise ValueError(f"case {case_id} control flag disagrees with preregistered eligibility {eligibility!r}")
        if as_of_input(case.record, case.work).sha256() != meta["input_sha256"]:
            raise ValueError(f"case {case_id} input_sha256 does not match preregistration")
        eval_comment_pass.check_isolation(case.prompt, variant)
        active_by_id[case_id] = (case, variant)

    draws: list[Draw] = []
    for repeat in range(1, prereg["repeats"] + 1):
        for case_id, order in _assignment_rows(prereg, hypothesis, list(active_by_id), repeat):
            case, variant = active_by_id[case_id]
            runs: dict[str, eval_comment_pass.Run] = {}
            telemetry: dict[str, tuple[int | None, float | None]] = {}

            def make_builder(name: str, prompt: eval_comment_pass.Prompt) -> Builder:
                def build(request: BuildRequest) -> tuple[Any, ...]:
                    run = runner(prompt, request)
                    runs[name] = run
                    telemetry[name] = _transcript_usage(run.transcript)
                    return run.attempts

                return Builder(name, build)

            prompts_by_arm = {eval_comment_pass.BASELINE: case.prompt, eval_comment_pass.VARIANT: variant}
            builders = {arm: make_builder(arm, prompt) for arm, prompt in prompts_by_arm.items()}
            trial = run_trial(
                case.record, case.work, study.environment, builders[order[0]], builders[order[1]], case.suite,
            )
            for arm in hypothesis.arms:
                scored = trial["arms"][arm]
                run = runs.get(arm)
                first = next((a for a in run.attempts if a.number == 1), None) if run else None
                raw_status = scored["status"]
                helper = eval_comment_pass.classify(run.transcript if run else None, eligible=case.eligible, arm=arm)
                comments = eval_comment_pass._comments(case, first.artifact if first else None)
                status, reason, audit_reasons = _comment_pass_status(arm, raw_status, helper)
                tokens, seconds = telemetry.get(arm, (None, None))
                cost_usd = scored["cost_usd"]
                failed_attempts = sum(a["status"] != "built" for a in scored["attempts"])
                correct = 1.0 if raw_status == "passed" else (0.0 if raw_status == "product_failure" else None)
                outcomes = {
                    "correct": correct,
                    "comment_errors": None if comments is None else comments["false_removals"] + comments["missed"],
                    "false_removals": None if comments is None else comments["false_removals"],
                    "missed_comments": None if comments is None else comments["missed"],
                    "corrections": None if comments is None else comments["corrections"],
                    "tokens": tokens, "cost_usd": cost_usd, "seconds": seconds,
                }
                draws.append(Draw(
                    "comment-pass", case_id, repeat, arm, status, failed_attempts, outcomes,
                    tokens, cost_usd, seconds, trial["input_sha256"], prompts_by_arm[arm].sha256(),
                    env["harness"], env["model"], source, reason, env["effort"], audit_reasons,
                ))
    _validate_draws(prereg, hypothesis, draws)
    return tuple(draws)


def _advice_prompt_sha256(arm: eval_review_advice.Arm) -> str:
    return hashlib.sha256(eval_review_advice.render_input(arm.instructions).encode()).hexdigest()


def _deterministic_verdict(adjudication: eval_review_advice.Adjudication, verdict: str) -> tuple[int, int]:
    if not adjudication.defects:
        _, disp = rd.judge(Label(GOOD, "inspection", adjudication.case_id), None, verdict, False)
        return 0, int(disp == rd.FALSE_BLOCK)
    approvals = sum(
        rd.judge(Label(BROKEN, "inspection", defect), ruling, verdict, False)[1] in (rd.FALSE_APPROVAL, rd.INCORRECT_DEFERRAL)
        for defect, ruling in sorted(adjudication.defects.items())
    )
    return approvals, 0


def _score_advice_outcomes(
    adj: eval_review_advice.Adjudication,
    output: eval_review_advice.ReviewOutput | None,
    status: DrawStatus,
    arm_items: Sequence[eval_review_advice.BlindItem],
    parsed: Mapping[str, tuple[str, str | None]],
    repeat: int,
    usage: tuple[int | None, float | None, float | None],
) -> tuple[dict[str, float | int | None], list[dict[str, Any]]]:
    tokens, cost_usd, seconds = usage
    base: dict[str, float | int | None] = {
        "correct": None, "missed_defects": None, "defects": len(adj.defects), "false_approvals": None,
        "false_blocks": None, "useful_deletions": None, "deletions": len(adj.deletions),
        "spurious_advice": None, "advice": None, "tokens": tokens, "cost_usd": cost_usd, "seconds": seconds,
    }
    if output is None or output.verdict not in VERDICTS:
        return base, []
    false_approvals, false_blocks = _deterministic_verdict(adj, output.verdict)
    unassessed = [item for item in arm_items if item.item_id not in parsed]
    rulings = [
        {"item_id": item.item_id, "case_id": item.case_id, "repeat": repeat, "text": item.text}
        for item in unassessed
    ] if status == "passed" else []
    found = [parsed[item.item_id] for item in arm_items if item.item_id in parsed]
    detected = {ref for kind, ref in found if kind == "defect"}
    missed: int | None = None
    if not adj.defects or set(adj.defects) <= detected:
        missed = 0
    elif not unassessed:
        missed = sum(
            rd.judge(Label(BROKEN, "inspection", d), r, output.verdict, d in detected)[0] == rd.MISSED
            for d, r in sorted(adj.defects.items())
        )
    useful = len(adj.deletions & {ref for kind, ref in found if kind == "deletion"}) if not unassessed and status == "passed" else None
    spurious = sum(kind in ("spurious", "style") for kind, _ in found) if not unassessed and status == "passed" else None
    correct = 0.0 if (false_approvals > 0 or false_blocks > 0 or (missed is not None and missed > 0)) else (1.0 if missed is not None else None)
    base.update(
        correct=correct, missed_defects=missed, false_approvals=false_approvals, false_blocks=false_blocks,
        useful_deletions=useful, spurious_advice=spurious, advice=len(arm_items),
    )
    return base, rulings


def _advice_audit_reasons(audit: eval_review_advice.DeliveryAudit) -> tuple[str, ...]:
    if audit.status == "valid":
        return ()
    return tuple(
        f"{'contaminated' if reason.startswith('deletion-request-') else 'missing-proof'}:{reason}"
        for reason in audit.reasons
    )


def deletion_advice_draws(
    prereg: Mapping[str, Any],
    arms: Sequence[eval_review_advice.Arm],
    adjudications: Sequence[eval_review_advice.Adjudication],
    runner: AdviceRunner,
    *,
    salt: str,
    assessments: Mapping[str, str] | None = None,
    source: DrawSource = "double",
) -> AdviceEvaluation:
    hypothesis = _validate_prereg(prereg, "deletion-advice")
    env, prompts = prereg["environment"], prereg["prompt_sha256"]
    known = {item.case_id: item for item in adjudications}
    by_cv: dict[tuple[str, str], eval_review_advice.Arm] = {}
    for arm in arms:
        if (arm.case_id, arm.variant) in by_cv:
            raise ValueError(f"duplicate arm for {arm.case_id}/{arm.variant}")
        by_cv[(arm.case_id, arm.variant)] = arm

    active_arms: list[eval_review_advice.Arm] = []
    active_case_ids: list[str] = []
    for case_id, meta in sorted(prereg["cases"].items()):
        eligibility = meta["eligibility"]
        if eligibility.startswith("excluded:"):
            continue
        if case_id not in known:
            raise ValueError(f"missing adjudication for {case_id!r}")
        adj = known[case_id]
        if (adj.kind == "clean-minimal") != (eligibility == "control"):
            raise ValueError(f"case {case_id} kind {adj.kind!r} (null-control={adj.kind == 'clean-minimal'}) disagrees with {eligibility!r}")
        active_case_ids.append(case_id)
        for variant in eval_review_advice.VARIANTS:
            arm = by_cv.get((case_id, variant))
            if arm is None:
                raise ValueError(f"missing {variant} arm for {case_id!r}")
            if not eval_review_advice._frozen(arm.payload, arm.input_sha256) or arm.input_sha256 != meta["input_sha256"]:
                raise ValueError(f"arm {case_id}/{variant} input_sha256 does not match preregistration")
            if _advice_prompt_sha256(arm) != prompts[variant]:
                raise ValueError(f"arm {case_id}/{variant} prompt_sha256 does not match preregistration")
            diff = json.loads(arm.payload).get("diff", "")
            if unanchored := sorted(ref for ref, line in adj.anchors.items() if line not in diff):
                raise eval_review_advice.AdviceError(f"{case_id} rules on {', '.join(unanchored)}, which its diff does not contain")
            active_arms.append(arm)

    labels_in = dict(assessments or {})
    draws: list[Draw] = []
    all_items: list[eval_review_advice.BlindItem] = []
    all_arm_by_item: dict[str, str] = {}
    rulings_needed: list[dict[str, Any]] = []

    for repeat in range(1, prereg["repeats"] + 1):
        state: dict[
            str,
            tuple[AdviceRun | None, eval_review_advice.DeliveryAudit | None, DrawStatus, str | None, tuple[str, ...], int],
        ] = {}
        valid_outputs: list[eval_review_advice.ReviewOutput] = []
        for case_id, order in _assignment_rows(prereg, hypothesis, active_case_ids, repeat):
            for variant in order:
                arm = by_cv[(case_id, variant)]
                try:
                    run = runner(arm, repeat)
                except TimeoutError:
                    state[arm.arm_id] = (None, None, "timeout", "timeout", (), 1)
                    continue
                except Exception:
                    state[arm.arm_id] = (None, None, "setup_failure", "setup_failure", (), 1)
                    continue
                if run.output is not None and run.output.arm_id != arm.arm_id:
                    raise eval_review_advice.AdviceError("output belongs to another arm")
                audit = eval_review_advice.audit_delivery(arm, run.delivery)
                audit_reasons = _advice_audit_reasons(audit)
                if run.status in ("timeout", "setup_failure"):
                    state[arm.arm_id] = (run, audit, run.status, run.status, audit_reasons, run.retries)
                elif run.output is None:
                    state[arm.arm_id] = (run, audit, "failed", "missing-output", audit_reasons, run.retries)
                elif run.output.verdict not in VERDICTS:
                    state[arm.arm_id] = (run, audit, "failed", f"invalid-verdict:{run.output.verdict}", audit_reasons, run.retries)
                elif audit.status != "valid":
                    state[arm.arm_id] = (run, audit, "non_adherent", f"{audit.status}:{','.join(audit.reasons)}", audit_reasons, run.retries)
                else:
                    state[arm.arm_id] = (run, audit, "passed", None, (), run.retries)
                    valid_outputs.append(run.output)

        packet = eval_review_advice.blind(active_arms, valid_outputs, salt=salt if repeat == 1 else f"{salt}\x1frepeat={repeat}")
        all_items.extend(packet.items)
        all_arm_by_item.update(packet.arm_by_item)
        assessed = tuple(item for item in packet.items if item.item_id in labels_in)
        assessed_packet = eval_review_advice.BlindPacket(assessed, {i.item_id: packet.arm_by_item[i.item_id] for i in assessed})
        parsed = eval_review_advice._labels(assessed_packet, {i.item_id: labels_in[i.item_id] for i in assessed}, known)
        items_by_arm: dict[str, list[eval_review_advice.BlindItem]] = {}
        for item in packet.items:
            items_by_arm.setdefault(packet.arm_by_item[item.item_id], []).append(item)

        for arm in active_arms:
            run, audit, status, reason, audit_reasons, retries = state[arm.arm_id]
            tokens = audit.tokens if audit is not None else None
            cost_usd, seconds = (run.cost_usd, run.seconds) if run is not None else (None, None)
            outcomes, pending = _score_advice_outcomes(
                known[arm.case_id], run.output if run else None, status,
                items_by_arm.get(arm.arm_id, ()), parsed, repeat, (tokens, cost_usd, seconds),
            )
            rulings_needed.extend(pending)
            draws.append(Draw(
                "deletion-advice", arm.case_id, repeat, arm.variant, status, retries, outcomes,
                tokens, cost_usd, seconds, arm.input_sha256, _advice_prompt_sha256(arm),
                env["harness"], env["model"], source, reason, env["effort"], audit_reasons, tuple(pending),
            ))

    _validate_draws(prereg, hypothesis, draws)
    rulings_needed.sort(key=lambda item: (item["case_id"], item["repeat"], item["item_id"]))
    combined = eval_review_advice.BlindPacket(tuple(sorted(all_items, key=lambda i: i.item_id)), all_arm_by_item)
    return AdviceEvaluation(tuple(draws), combined, tuple(rulings_needed))


def import_draws(prereg: Mapping[str, Any], source: Path | str | Sequence[Mapping[str, Any]]) -> tuple[Draw, ...]:
    hypothesis = _validate_prereg(prereg)
    if isinstance(source, (Path, str)):
        text = source.read_text(encoding="utf-8") if isinstance(source, Path) else source
        raw_rows: Sequence[Mapping[str, Any]] = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        raw_rows = source
    draws = tuple(Draw.from_dict(row) for row in raw_rows)
    if any(draw.source != "captured" for draw in draws):
        raise ValueError("import_draws accepts only captured evidence draws")
    _validate_draws(prereg, hypothesis, draws)
    return draws


def _merge_guardrails(
    existing: Sequence[SafetyMetric], mandatory: Sequence[SafetyMetric],
) -> tuple[SafetyMetric, ...]:
    merged: dict[tuple[str, str], SafetyMetric] = {(m.metric, m.comparator): m for m in existing}
    for guard in mandatory:
        key = (guard.metric, guard.comparator)
        cur = merged.get(key)
        if cur is None:
            merged[key] = guard
        else:
            tighter = max(cur.threshold, guard.threshold) if guard.comparator == "min" else min(cur.threshold, guard.threshold)
            merged[key] = SafetyMetric(guard.metric, guard.comparator, tighter, required=cur.required or guard.required)
    return tuple(merged.values())


def _scoring_spec(prereg: Mapping[str, Any], hypothesis: Hypothesis, spec: ExperimentSpec | None) -> ExperimentSpec:
    if spec is not None:
        if spec.spec_digest() != prereg["spec_sha256"]:
            raise ValueError("experiment spec does not match preregistered spec_sha256")
        guardrails = _merge_guardrails(spec.safety_metrics, hypothesis.guardrails)
        return replace(spec, safety_metrics=guardrails) if guardrails != spec.safety_metrics else spec

    baseline_arm, treatment_arm = hypothesis.arms
    prompts, elig, limits, promo = prereg["prompt_sha256"], prereg["eligibility"], prereg["limits"], prereg["promotion_threshold"]
    baseline = VersionedArtifact(baseline_arm, "v1", hypothesis.skill_files[0], prompts[baseline_arm])
    treatment = VersionedArtifact(treatment_arm, "v2", hypothesis.skill_files[0], prompts[treatment_arm])
    stops = tuple(
        StopCondition(str(c["name"]), str(c["metric"]), c["comparator"], float(c["threshold"]), c.get("action", "rollback"))
        for c in prereg["stop_conditions"]
    )
    return ExperimentSpec(
        experiment_id=f"skill-trial-{hypothesis.name}",
        baseline=baseline, treatment=treatment,
        eligibility=Eligibility(
            tuple(elig["include_repos"]), tuple(elig.get("exclude_repos", ())), tuple(elig["risks"]),
            tuple(elig["ticket_types"]), tuple(elig.get("harnesses", ())), tuple(elig.get("roles", ())),
        ),
        allocation_unit="initiative",
        sample_rule=SampleRule(1.0, 0.5, "skill-trial", int(prereg["min_independent_units"]["cases"])),
        primary_outcome=PrimaryOutcome(str(promo["metric"]), promo["direction"], float(promo["minimum_effect"]), 0.0),
        safety_metrics=hypothesis.guardrails,
        limits=TrialLimits(int(limits["max_units"]), int(limits["max_duration_days"]), limits.get("max_budget_usd"), limits.get("max_shadow_samples")),
        stop_conditions=stops,
        rollback=RollbackPlan(baseline, "Retain the baseline skill instruction."),
        mode="replay",
    )


def _case_outcomes(arm_draws: Sequence[Draw]) -> dict[str, float | None]:
    keys = sorted({key for draw in arm_draws for key in draw.outcomes})
    out: dict[str, float | None] = {}
    for key in keys:
        vals = [draw.outcomes.get(key) for draw in arm_draws]
        out[key] = None if not vals or any(v is None for v in vals) else statistics.fmean(float(v) for v in vals)
    return out


def _make_pair(
    case_id: str, project: str, work_type: str, window: float, baseline_draws: Sequence[Draw], treatment_draws: Sequence[Draw],
) -> dict[str, Any]:
    return {
        "id": case_id,
        "baseline": {"project": project, "work_id": case_id, "work_type": work_type, "observed_hours": window, "outcomes": _case_outcomes(baseline_draws)},
        "treatment": {"project": project, "work_id": case_id, "work_type": work_type, "observed_hours": window, "outcomes": _case_outcomes(treatment_draws)},
    }


def _arm_usage_summary(arm_draws: Sequence[Draw]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    unknown: dict[str, int] = {}
    for field in _USAGE_FIELDS:
        values = [getattr(draw, field) for draw in arm_draws]
        missing = sum(value is None for value in values)
        unknown[field] = missing
        summary[field] = None if not values or missing else (sum(values) if field == "tokens" else math.fsum(values))
    summary["unknown"] = unknown
    return summary


def report(
    prereg: Mapping[str, Any],
    draws: Sequence[Draw],
    *,
    spec: ExperimentSpec | None = None,
    human_rulings_needed: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    hypothesis = _validate_prereg(prereg)
    _validate_draws(prereg, hypothesis, draws)
    baseline_arm, treatment_arm = hypothesis.arms
    sources = {draw.source for draw in draws}
    if len(sources) > 1:
        raise ValueError("cannot mix simulated doubles and captured evidence in one trial")
    evidence = "simulated" if sources == {"double"} else "captured"

    ordered = sorted(draws, key=lambda d: (d.case_id, d.repeat, d.arm))
    scoring_spec = _scoring_spec(prereg, hypothesis, spec)
    project = scoring_spec.eligibility.include_repos[0] if scoring_spec.eligibility.include_repos else "skill-trial"
    window, repeats, primary_metric = scoring_spec.primary_outcome.maturity_window_hours, prereg["repeats"], scoring_spec.primary_outcome.metric

    by_case_arm: dict[tuple[str, str], dict[int, Draw]] = {}
    for draw in ordered:
        by_case_arm.setdefault((draw.case_id, draw.arm), {})[draw.repeat] = draw

    eligible_pairs, defective_pairs, control_pairs, excluded_pairs = [], [], [], []
    repeat_spread: dict[str, dict[str, dict[str, float | None]]] = {}
    eligible_cases = control_cases = 0

    for case_id, meta in sorted(prereg["cases"].items()):
        eligibility = meta["eligibility"]
        if eligibility.startswith("excluded:"):
            excluded_pairs.append({"case_id": case_id, "reason": eligibility})
            continue
        b_map, t_map = by_case_arm.get((case_id, baseline_arm), {}), by_case_arm.get((case_id, treatment_arm), {})
        b_list = [b_map[r] for r in range(1, repeats + 1) if r in b_map]
        t_list = [t_map[r] for r in range(1, repeats + 1) if r in t_map]
        if repeats >= 2:
            repeat_spread[case_id] = {}
            for arm_name, arm_draws in ((baseline_arm, b_list), (treatment_arm, t_list)):
                known_vals = [float(v) for d in arm_draws if (v := d.outcomes.get(primary_metric)) is not None]
                repeat_spread[case_id][arm_name] = {
                    "min": min(known_vals) if known_vals else None,
                    "max": max(known_vals) if known_vals else None,
                    "stdev": statistics.stdev(known_vals) if len(known_vals) >= 2 else None,
                }
        if eligibility == "control":
            control_cases += 1
            control_pairs.extend(
                _make_pair(f"{case_id}#r{r}", project, hypothesis.name, window, [b_map[r]], [t_map[r]])
                for r in range(1, repeats + 1) if r in b_map and r in t_map
            )
            continue

        eligible_cases += 1
        bad = [
            f"repeat-{r}:incomplete-pair" if r not in b_map or r not in t_map else
            "; ".join(
                f"repeat-{r}:{d.arm}:{d.status}:{d.reason}"
                + (f"[{','.join(d.audit_reasons)}]" if d.audit_reasons and d.status != "non_adherent" else "")
                for d in (b_map[r], t_map[r]) if d.status != "passed"
            )
            for r in range(1, repeats + 1)
        ]
        exclusion_reasons = [reason for reason in bad if reason]
        for draw in (*b_list, *t_list):
            missing = [field for field in _USAGE_FIELDS if getattr(draw, field) is None]
            if missing:
                exclusion_reasons.append(f"repeat-{draw.repeat}:{draw.arm}:unknown-usage:{','.join(missing)}")
        if exclusion_reasons:
            excluded_pairs.append({"case_id": case_id, "reason": "; ".join(exclusion_reasons)})
            defective_pairs.extend(
                _make_pair(f"{case_id}#r{r}", project, hypothesis.name, window, [b_map[r]], [t_map[r]])
                for r in range(1, repeats + 1) if r in b_map and r in t_map
            )
        else:
            eligible_pairs.append(_make_pair(case_id, project, hypothesis.name, window, b_list, t_list))

    scored = experiment_score.score(scoring_spec, eligible_pairs)
    verdict, reasons = scored["verdict"], list(dict.fromkeys(scored["reasons"]))
    control_guardrails = [experiment_score._guardrail(control_pairs, g, min_units=1) for g in scoring_spec.safety_metrics]
    extra_failed = [
        f"guardrail-failed:{g.metric}"
        for g in scoring_spec.safety_metrics
        if g.required and defective_pairs and experiment_score._guardrail(defective_pairs, g, min_units=1)["status"] == "fail"
    ] + [
        f"control-guardrail-failed:{g['metric']}" for g in control_guardrails if g["required"] and g["status"] == "fail"
    ]
    if extra_failed:
        verdict = "rollback"
        reasons = list(dict.fromkeys([r for r in reasons if r.startswith("guardrail-failed:")] + extra_failed))
    elif eligible_cases == 0:
        verdict = "inconclusive"
        reasons = list(dict.fromkeys(["no-eligible-evidence", *reasons]))

    merged_rulings: dict[tuple[str, int, str], dict[str, Any]] = {}
    for source_items in (*(d.pending_rulings for d in ordered), human_rulings_needed):
        for raw_item in source_items:
            item = _normalize_ruling(raw_item)
            key = (item["case_id"], item["repeat"], item["item_id"])
            if key in merged_rulings and merged_rulings[key]["text"] != item["text"]:
                raise ValueError(f"conflicting pending ruling text for {item['item_id']}")
            merged_rulings[key] = item
    rulings = [merged_rulings[key] for key in sorted(merged_rulings)]
    unresolved_blind = hypothesis.needs_blind_judgment and any(
        d.status == "passed"
        and (
            d.outcomes.get("useful_deletions") is None
            or d.outcomes.get("spurious_advice") is None
            or d.outcomes.get("missed_defects") is None
        )
        for d in ordered
    )
    if verdict in ("rollback", "refine"):
        choice, status = "retain-rule", "decided"
    elif verdict == "retain" and not rulings and not unresolved_blind and evidence == "captured":
        choice, status = "remove-rule", "decided"
    else:
        choice, status = "investigate", "inconclusive"
        if rulings or unresolved_blind:
            reasons = list(dict.fromkeys([*reasons, "human-rulings-needed"]))
        elif verdict == "retain" and evidence == "simulated":
            reasons = list(dict.fromkeys([*reasons, "simulated-evidence-only"]))

    primary = scored["primary_outcome"]
    if primary["low_volume"]:
        status = "inconclusive"
        if "low-volume" not in reasons:
            reasons.append("low-volume")

    by_arm = {arm: [d for d in ordered if d.arm == arm] for arm in (baseline_arm, treatment_arm)}
    usage = {arm: _arm_usage_summary(arm_draws) for arm, arm_draws in by_arm.items()}
    baseline_keys, treatment_keys = (
        {(d.case_id, d.repeat) for d in by_arm[arm]} for arm in hypothesis.arms
    )
    usage["delta"] = {}
    for field in _USAGE_FIELDS:
        before, after = usage[baseline_arm][field], usage[treatment_arm][field]
        paired = baseline_keys == treatment_keys and before is not None and after is not None
        usage["delta"][field] = after - before if paired else None
    failures = [
        {
            "case_id": d.case_id, "repeat": d.repeat, "arm": d.arm,
            "status": d.status, "reason": d.reason, "audit_reasons": list(d.audit_reasons),
            "retries": d.retries,
        }
        for d in ordered if d.status != "passed"
    ]
    retries_by_arm = {arm: sum(d.retries for d in arm_draws) for arm, arm_draws in by_arm.items()}
    return {
        "format": FORMAT, "hypothesis": hypothesis.name, "role": hypothesis.role,
        "arms": {"baseline": baseline_arm, "treatment": treatment_arm}, "prereg_sha256": digest(prereg),
        "evidence": evidence, "choice": choice, "status": status, "verdict": verdict, "reasons": reasons,
        "promoted": False,
        "independent_units": {
            "required": scoring_spec.sample_rule.min_units_per_arm, "eligible_cases": eligible_cases,
            "scored": primary["sample_size"]["pairs"], "controls": control_cases, "excluded": len(excluded_pairs),
        },
        "primary_outcome": primary, "confidence": scored["confidence"],
        "guardrails": scored["guardrails"], "control_guardrails": control_guardrails,
        "human_rulings_needed": rulings, "usage": usage,
        "unknown_usage": {arm: usage[arm]["unknown"] for arm in (baseline_arm, treatment_arm)},
        "retries": {"by_arm": retries_by_arm, "total": sum(retries_by_arm.values())},
        "repeat_spread": repeat_spread, "draws": [d.to_dict() for d in ordered],
        "failures": failures, "excluded": excluded_pairs,
    }
