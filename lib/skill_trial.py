from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from lib import eval_comment_pass, eval_review_advice
from lib.experiment_spec import (
    UNPINNED_VERSION_TOKENS, VALID_HARNESSES, ExperimentSpec, _hash_unit_interval, parse_experiment_spec,
)
from lib.load import is_strict_int
from lib.reviewer_pilot import _canonical, _write_private

FORMAT = "skill-trial/1"
_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._#/:-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_KEYS = frozenset({"hypothesis", "environment", "repeats", "max_draw_usd", "development_ids", "cases", "experiment"})


@dataclass(frozen=True)
class Hypothesis:
    """One rule under test. The treatment arm is always the prompt without the rule."""

    name: str
    role: str
    arms: tuple[str, str]
    skill_files: tuple[str, ...]
    prompts: Callable[[Mapping[str, str]], tuple[str, str]]


def _comment_pass_prompts(skills: Mapping[str, str]) -> tuple[str, str]:
    brief = f"- `/factory/{eval_comment_pass.HELPER_FILE}`\n"
    baseline = eval_comment_pass.Prompt(brief, skills)
    return baseline.sha256(), eval_comment_pass.isolate(baseline).sha256()


def _deletion_advice_prompts(skills: Mapping[str, str]) -> tuple[str, str]:
    router = str(eval_review_advice.ROUTER.relative_to(eval_review_advice.ROOT))
    sources = {**eval_review_advice.production_sources(), "router": skills[router]}
    variants = eval_review_advice.build_variants(sources)
    return tuple(  # type: ignore[return-value]
        hashlib.sha256(eval_review_advice.render_input(arm).encode()).hexdigest()
        for arm in (variants.control, variants.omission)
    )


HYPOTHESES = {
    "comment-pass": Hypothesis(
        "comment-pass", "builder", (eval_comment_pass.BASELINE, eval_comment_pass.VARIANT),
        (eval_comment_pass.ROUTER, eval_comment_pass.HELPER_FILE), _comment_pass_prompts,
    ),
    "deletion-advice": Hypothesis(
        "deletion-advice", "reviewer", ("control", "omission"),
        ("skills/factory/factory-reviewer/SKILL.md",), _deletion_advice_prompts,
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
    if spec.limits.max_budget_usd is None:
        raise ValueError("experiment limits must set max_budget_usd")


def freeze(raw: Mapping[str, object], checkout: Path) -> dict:
    """Freeze one hypothesis and its inputs from the checkout. Makes no runner or provider call."""
    if not isinstance(raw, Mapping) or set(raw) != _KEYS:
        raise ValueError(f"trial must hold exactly: {', '.join(sorted(_KEYS))}")
    hypothesis = HYPOTHESES.get(raw["hypothesis"])  # type: ignore[arg-type]
    if hypothesis is None:
        raise ValueError(f"hypothesis must be one of {', '.join(HYPOTHESES)}")
    environment = _environment(raw["environment"])
    spec = parse_experiment_spec(raw["experiment"])  # type: ignore[arg-type]
    _scope(spec, hypothesis, environment["harness"])
    repeats, max_draw = raw["repeats"], raw["max_draw_usd"]
    if not is_strict_int(repeats) or repeats < 1:
        raise ValueError("repeats must be an integer >= 1")
    budget = spec.limits.max_budget_usd
    assert budget is not None
    if isinstance(max_draw, bool) or not isinstance(max_draw, (int, float)) or not 0 < max_draw <= budget:
        raise ValueError("max_draw_usd must be positive and within max_budget_usd")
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
    """Name every frozen field that differs; any entry makes the two trials incomparable."""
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
