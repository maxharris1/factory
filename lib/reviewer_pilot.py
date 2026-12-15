from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from lib import harnesses, review_worker
from lib.eval_review_inputs import Challenger
from lib.experiment_spec import UNPINNED_VERSION_TOKENS, AssignmentSubject, _hash_unit_interval
from lib.review_cohort import select_pilot_cohort
from lib.schema import MODEL_TOKEN

if TYPE_CHECKING:
    from scripts.route_trial_report import TrialSpec


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _worker_prompt_sha256() -> str:
    prompt = [review_worker.build_review_prompt(""), review_worker.REVIEW_RESPONSE_SCHEMA]
    return hashlib.sha256(_canonical(prompt)).hexdigest()


@dataclass(frozen=True)
class PilotPlan:
    canonical: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical).hexdigest()

    def _artifact(self) -> bytes:
        return _canonical({**json.loads(self.canonical), "plan_sha256": self.sha256}) + b"\n"

    def pin(self, directory: Path) -> None:
        directory.mkdir(mode=0o700)
        fd = os.open(directory / "plan.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(self._artifact())
            stream.flush()
            os.fsync(stream.fileno())

    def summary(self) -> dict:
        plan = json.loads(self.canonical)
        return {
            "mode": "preview", "plan_sha256": self.sha256,
            "eligible": len(plan["cases"]), "excluded": len(plan["exclusions"]),
            "selected": sum(row["action"] == "would-run" for row in plan["cases"]),
            "cases": plan["cases"], "exclusions": plan["exclusions"],
        }

    def prepare_worker(
        self, *, directory: Path, case_id: str, config: review_worker.ReviewWorkerConfig,
        launch: bool = False, spare_capacity: bool = False,
    ) -> review_worker.AdapterBuildResult:
        if launch is not True or spare_capacity is not True:
            raise PermissionError("explicit launch and spare capacity required")
        if (directory / "plan.json").read_bytes() != self._artifact():
            raise PermissionError("pilot plan changed")
        plan = json.loads(self.canonical)
        if plan["worker_prompt_sha256"] != _worker_prompt_sha256():
            raise PermissionError("worker prompt changed")
        if not any(row["case_id"] == case_id and row["action"] == "would-run" for row in plan["cases"]):
            raise PermissionError("case outside the pinned sample")
        spec = plan["spec"]
        routes = {r["route"] for r in [spec["incumbent"], *spec["challengers"]]}
        if f"{config.harness}/{config.model.model_id}" not in routes or config.max_cost_usd != plan["max_cost_usd"]:
            raise PermissionError("worker differs from pinned model or ceiling")
        result = review_worker.build_review_adapter(config)
        if result.refused:
            raise PermissionError(", ".join(result.refused))
        return result


def _comparison(spec: TrialSpec) -> dict[str, Challenger]:
    if (spec.project, spec.role, spec.risk, spec.work_type) != ("maxharris1/factory", "reviewer", "low", "feature"):
        raise ValueError("pilot requires low-risk Factory feature reviews")
    models = {}
    cursor = harnesses.find("cursor")
    for route in spec.routes:
        harness, _, model = route.route.partition("/")
        if not MODEL_TOKEN.fullmatch(model) or not cursor or cursor.family_for_model(model) != route.family:
            raise ValueError("expected a matching harness/model route")
        if any(v.lower() in UNPINNED_VERSION_TOKENS for v in (route.model_version, route.prompt_version)):
            raise ValueError("model and prompt versions must be pinned")
        models[harness] = Challenger(model)
    if len(spec.routes) != 2 or set(models) != {"claude", "codex"}:
        raise ValueError("pilot compares only Claude and Codex")
    return models


def _report_spec(spec: TrialSpec) -> dict:
    assert spec.shadow is not None
    incumbent, challenger = (asdict(route) for route in spec.routes)
    incumbent.pop("tier")
    for route in (incumbent, challenger):
        route["pinned_since"] = route["pinned_since"].isoformat()
    return {
        "project": spec.project, "role": spec.role, "risk": spec.risk, "work_type": spec.work_type,
        "decision_date": spec.decision_date.isoformat(), "minimum_gain": spec.minimum_gain,
        "independent_units": spec.independent_units, "maturity_days": spec.maturity_days,
        "max_interval_width": spec.max_interval_width, "min_version_age_days": spec.min_version_age_days,
        "max_drift": spec.max_drift, "rollback": spec.rollback, "mix": spec.mix,
        "safety": {"max_escape_rate": spec.max_escape_rate, "max_material_misses": spec.max_material_misses},
        "incumbent": incumbent, "challengers": [challenger], "salt": spec.salt,
        "simulation_units": spec.simulation_units, "shadow_experiment": spec.shadow.to_dict(),
    }


def preview(
    spec: TrialSpec, *, db: Path, history: Path, checkout: Path, max_cost_usd: float,
    calibration: Sequence[AssignmentSubject] = (), since: str | None = None, until: str | None = None,
) -> PilotPlan:
    models = _comparison(spec)
    shadow = spec.shadow
    if shadow is None or shadow.mode != "shadow":
        raise ValueError("pilot requires a shadow experiment")
    rule = shadow.sample_rule
    if rule.sample_rate != 0.2 or not rule.salt.strip():
        raise ValueError("pilot requires a seeded 20% sample")
    budget = shadow.limits.max_budget_usd
    if not budget or isinstance(max_cost_usd, bool) or not math.isfinite(max_cost_usd) or not 0 < max_cost_usd <= budget:
        raise ValueError("a positive per-review ceiling within max_budget_usd is required")

    cohort = select_pilot_cohort(
        replace(shadow, sample_rule=replace(rule, sample_rate=1.0)),
        project=spec.project, db=db, history=history, checkout=checkout,
        challengers=models, calibration=calibration, since=since, until=until,
    )
    summary = cohort.summary()
    cases = summary["cases"]
    for row, pin in zip(cases, cohort.pins, strict=True):
        bucket = _hash_unit_interval(shadow.experiment_id, rule.salt, "sample", pin.allocation_key)
        if bucket >= rule.sample_rate:
            row.update(action="skip", reason="not_sampled")
        elif set(row["challengers"].values()) != {"eligible"}:
            row.update(action="skip", reason="challenger_ineligible")
        else:
            row.update(action="would-run")
    return PilotPlan(_canonical({
        "format": "reviewer-pilot/1", "spec": _report_spec(spec),
        "worker_prompt_sha256": _worker_prompt_sha256(),
        "max_cost_usd": max_cost_usd, "window": {"since": since, "until": until},
        "cohort_sha256": summary["cohort_sha256"], "history_sha256": cohort.history_sha256,
        "cases": cases, "exclusions": [asdict(row) for row in cohort.sample.excluded],
    }))
