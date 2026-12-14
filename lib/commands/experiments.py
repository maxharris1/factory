from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import statistics
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast, get_args

import yaml

from lib import epoch, eval_qa_attribution, eval_recovery, eval_report, experiment_score, experiment_shadow, job_detail
from lib.commands.common import _Parser
from lib.experiment_spec import ARMS, ExperimentSpec, ExperimentSpecError, SafetyMetric, load_experiment_spec
from lib.load import load_yaml
from lib.post_ship import UNKNOWN
from lib.qa_attribution import Attribution, Cause, Role
from lib.qa_audit import Gap, GapKind, RunIdentity

REPORT_SCHEMA_VERSION = 1
INTERPRETATION = (
    "offline release experiment comparison of matched outcomes, attribution mistakes, recovery costs "
    "and declared guardrails; recommendation for an operator, never applied automatically and never alters routing"
)

_ALLOWED_RUN_RESULTS = frozenset({"PASS", "FAIL", "PARTIAL", "BLOCKED", None})
_ALLOWED_RULING_RESULTS = frozenset({"PASS", "FAIL", None})
_ALLOWED_SCENARIO_LABELS = frozenset({*get_args(Cause), "verified"})
_ALLOWED_GAP_KINDS = frozenset(
    {
        "lane-commit",
        "lane-method",
        "scenario-missing",
        "artifact-missing",
        "artifact-mismatch",
        "evidence-malformed",
        "head-moved",
    }
)
_ATTRIBUTION_TOP_KEYS = frozenset({"baseline", "treatment", "rulings", "filters"})
_ATTRIBUTION_FILTER_KEYS = frozenset({"runner", "project", "scenario"})
_RECOVERY_TOP_KEYS = frozenset({"baseline", "treatment"})

_ATTRIBUTION_METRIC_ALIASES: dict[str, str] = {
    "qa_false_pass_rate": "false_pass_rate",
    "false_pass_rate": "false_pass_rate",
    "qa_false_failure_rate": "false_failure_rate",
    "false_failure_rate": "false_failure_rate",
    "qa_false_passes": "false_passes",
    "false_passes": "false_passes",
    "qa_false_failures": "false_failures",
    "false_failures": "false_failures",
}

_RECOVERY_FIELDS = tuple(f.name for f in fields(eval_recovery.Tally))
_RECOVERY_METRIC_ALIASES: dict[str, str] = {
    **{name: name for name in _RECOVERY_FIELDS},
    **{f"recovery_{name}": name for name in _RECOVERY_FIELDS if not name.startswith("recovery_")},
}


class ExperimentReportError(ValueError):
    pass


def _canonical_sha256(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _load_records_file(path: Path, label: str, *, container_key: str) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExperimentReportError(f"{path}: {exc}") from exc
    if not text.strip():
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        records: list[dict[str, Any]] = []
        for lineno, raw in enumerate(text.splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ExperimentReportError(f"{path}:{lineno}: invalid JSON in {label}: {exc.msg}") from None
            if not isinstance(item, Mapping):
                raise ExperimentReportError(f"{path}:{lineno}: {label} line must be a JSON object")
            records.append(dict(item))
        return records

    if isinstance(parsed, Mapping):
        if container_key in parsed:
            if not isinstance(parsed[container_key], list):
                raise ExperimentReportError(f"{path}: {label} {container_key!r} must be a list")
            items = parsed[container_key]
        elif len([line for line in text.splitlines() if line.strip()]) == 1:
            return [dict(parsed)]
        else:
            raise ExperimentReportError(f"{path}: {label} object must contain a list under {container_key!r}")
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ExperimentReportError(f"{path}: {label} must be a JSON list, JSONL, or object with {container_key!r}")

    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ExperimentReportError(f"{path}: {label}[{idx}] must be an object")
        out.append(dict(item))
    return out


def _load_mapping_file(path: Path, label: str) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExperimentReportError(f"{path}: {exc}") from exc
    try:
        parsed = load_yaml(text)
    except yaml.YAMLError as exc:
        raise ExperimentReportError(f"{path}: invalid {label}: {exc}") from None
    if not isinstance(parsed, Mapping):
        raise ExperimentReportError(f"{path}: {label} must decode to a mapping")
    return dict(parsed)


def _parse_identity(raw: object, context: str) -> RunIdentity:
    if not isinstance(raw, Mapping):
        raise ExperimentReportError(f"{context}.identity must be an object")
    values: dict[str, str] = {}
    for key in ("repo", "run_id", "head", "base_commit", "current_head"):
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ExperimentReportError(f"{context}.identity.{key} must be a non-empty string")
        values[key] = val
    return RunIdentity(**values)


def _parse_gap(raw: object, context: str) -> Gap:
    if not isinstance(raw, Mapping):
        raise ExperimentReportError(f"{context} must be an object")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _ALLOWED_GAP_KINDS:
        raise ExperimentReportError(f"{context}.kind must be a valid audit gap kind")
    scenario = raw.get("scenario")
    if scenario is not None and not isinstance(scenario, str):
        raise ExperimentReportError(f"{context}.scenario must be a string or null")
    lane = raw.get("lane")
    if lane is not None and (isinstance(lane, bool) or not isinstance(lane, int)):
        raise ExperimentReportError(f"{context}.lane must be an integer or null")
    detail = raw.get("detail", "")
    if not isinstance(detail, str):
        raise ExperimentReportError(f"{context}.detail must be a string")
    return Gap(kind=cast(GapKind, kind), scenario=scenario, lane=lane, detail=detail)


@dataclass(frozen=True)
class _ParsedRun:
    run: eval_qa_attribution.ClassifiedRun
    audit_unknown: bool
    raw_result: Literal["PASS", "FAIL", "PARTIAL", "BLOCKED"] | None


def _parse_classified_run(raw: object, context: str) -> _ParsedRun:
    if not isinstance(raw, Mapping):
        raise ExperimentReportError(f"{context} must be an object")
    identity = _parse_identity(raw.get("identity"), context)
    runner = raw.get("runner")
    if not isinstance(runner, str) or not runner.strip():
        raise ExperimentReportError(f"{context}.runner must be a non-empty string")
    result = raw.get("result")
    if result not in _ALLOWED_RUN_RESULTS:
        raise ExperimentReportError(f"{context}.result {result!r} is invalid")
    raw_result = cast(Literal["PASS", "FAIL", "PARTIAL", "BLOCKED"] | None, result)
    raw_scenarios = raw.get("scenarios")
    if not isinstance(raw_scenarios, Mapping):
        raise ExperimentReportError(f"{context}.scenarios must be a mapping")
    scenarios: dict[str, Attribution | Literal["verified"] | None] = {}
    for name, pred in raw_scenarios.items():
        if not isinstance(name, str) or not name.strip():
            raise ExperimentReportError(f"{context}.scenarios keys must be non-empty strings")
        if pred is None:
            scenarios[name] = None
        elif isinstance(pred, str):
            if pred not in _ALLOWED_SCENARIO_LABELS:
                raise ExperimentReportError(f"{context}.scenarios[{name!r}] has invalid QA cause")
            scenarios[name] = cast(Literal["verified"] | None, pred)
        elif isinstance(pred, Mapping):
            cause = pred.get("cause")
            role = pred.get("role", "qa")
            obs = pred.get("observation", "")
            if not isinstance(cause, str) or not isinstance(role, str) or not isinstance(obs, str):
                raise ExperimentReportError(f"{context}.scenarios[{name!r}] attribution fields must be strings")
            if cause not in _ALLOWED_SCENARIO_LABELS:
                raise ExperimentReportError(f"{context}.scenarios[{name!r}] has invalid QA cause")
            scenarios[name] = Attribution(cause=cast(Cause, cause), role=cast(Role, role), observation=obs)
        else:
            raise ExperimentReportError(f"{context}.scenarios[{name!r}] has unsupported type")

    audit_unknown = False
    if "audit" not in raw or raw["audit"] is None or raw["audit"] == "unknown":
        audit_unknown = True
        audit_val: Literal["clean"] | tuple[Gap, ...] = "clean"
        result = None
        scenarios = {name: Attribution(cause="unknown", role="qa", observation="") for name in scenarios}
    elif raw["audit"] == "clean":
        audit_val = "clean"
    elif isinstance(raw["audit"], list):
        gaps = tuple(_parse_gap(g, f"{context}.audit[{i}]") for i, g in enumerate(raw["audit"]))
        audit_val = gaps if gaps else "clean"
    else:
        raise ExperimentReportError(f"{context}.audit must be 'clean', 'unknown', null, or a list of gaps")
    return _ParsedRun(
        run=eval_qa_attribution.ClassifiedRun(
            identity=identity,
            runner=runner,
            result=cast(Literal["PASS", "FAIL", "PARTIAL", "BLOCKED"] | None, result),
            scenarios=scenarios,
            audit=audit_val,
        ),
        audit_unknown=audit_unknown,
        raw_result=raw_result,
    )


def _parse_operator_ruling(raw: object, context: str) -> eval_qa_attribution.OperatorRuling:
    if not isinstance(raw, Mapping):
        raise ExperimentReportError(f"{context} must be an object")
    identity = _parse_identity(raw.get("identity"), context)
    ruled_by = raw.get("ruled_by")
    if not isinstance(ruled_by, str):
        raise ExperimentReportError(f"{context}.ruled_by must be a string")
    result = raw.get("result")
    if result not in _ALLOWED_RULING_RESULTS:
        raise ExperimentReportError(f"{context}.result {result!r} is invalid")
    raw_scenarios = raw.get("scenarios", {})
    if not isinstance(raw_scenarios, Mapping):
        raise ExperimentReportError(f"{context}.scenarios must be a mapping")
    scenarios: dict[str, eval_qa_attribution.Label] = {}
    for name, label in raw_scenarios.items():
        if not isinstance(name, str) or not isinstance(label, str):
            raise ExperimentReportError(f"{context}.scenarios must map strings to label strings")
        scenarios[name] = cast(eval_qa_attribution.Label, label)
    return eval_qa_attribution.OperatorRuling(
        identity=identity,
        ruled_by=ruled_by,
        result=cast(Literal["PASS", "FAIL"] | None, result),
        scenarios=scenarios,
    )


def _count_dict(count: eval_qa_attribution.Count, *, include_rate: bool) -> dict[str, Any]:
    out: dict[str, Any] = {"numerator": count.numerator, "denominator": count.denominator}
    if include_rate:
        out["rate"] = (count.numerator / count.denominator) if count.denominator > 0 else None
    return out


@dataclass(frozen=True)
class _AttributionUncertainty:
    unknown_audit_runs: int
    audit_gap_runs: int
    missing_result_runs: int
    bounds: dict[str, tuple[float, float]]


def _analyze_attribution_uncertainty(
    parsed_runs: Sequence[_ParsedRun],
    rulings: Sequence[eval_qa_attribution.OperatorRuling],
    filters: Mapping[str, str | None],
    report: eval_qa_attribution.Report,
) -> _AttributionUncertainty:
    by_ruling_key: dict[tuple[str, str], list[eval_qa_attribution.OperatorRuling]] = {}
    for ruling in rulings:
        key = eval_qa_attribution._key(ruling.identity)
        by_ruling_key.setdefault(key, []).append(ruling)

    by_key: dict[tuple[str, str], list[_ParsedRun]] = {}
    for item in parsed_runs:
        key = eval_qa_attribution._key(item.run.identity)
        by_key.setdefault(key, []).append(item)

    unknown_audit_runs = 0
    audit_gap_runs = 0
    missing_result_runs = 0
    fp_add_true = fp_add_false = fp_either = 0
    ff_add_true = ff_add_false = ff_either = 0

    for (repo, run_id), group in sorted(by_key.items()):
        first = group[0].run
        if filters["runner"] is not None and filters["runner"] != first.runner:
            continue
        if filters["project"] is not None and filters["project"].lower() != repo:
            continue
        if any(item.run.moved for item in group):
            continue
        if filters["scenario"] is not None and not any(
            filters["scenario"] in item.run.scenarios
            or any(gap.scenario == filters["scenario"] for gap in item.run.gaps)
            for item in group
        ):
            continue

        expected, _ = eval_qa_attribution._ruling(first, by_ruling_key.get((repo, run_id), ()))
        has_unknown_audit = any(item.audit_unknown for item in group)
        has_audit_gap = any(bool(item.run.gaps) for item in group)
        has_missing_result = any(item.raw_result is None for item in group)
        if has_unknown_audit:
            unknown_audit_runs += 1
        if has_audit_gap:
            audit_gap_runs += 1
        if has_missing_result:
            missing_result_runs += 1

        if has_unknown_audit or has_audit_gap or has_missing_result:
            raw_results = {item.raw_result for item in group}
            if "PASS" in raw_results or None in raw_results:
                if expected == "FAIL":
                    fp_add_true += 1
                elif expected == "PASS":
                    fp_add_false += 1
                else:
                    fp_either += 1
            if "FAIL" in raw_results or None in raw_results:
                if expected == "PASS":
                    ff_add_true += 1
                elif expected == "FAIL":
                    ff_add_false += 1
                else:
                    ff_either += 1
        elif expected is None:
            if first.result == "PASS":
                fp_either += 1
            elif first.result == "FAIL":
                ff_either += 1

    bounds: dict[str, tuple[float, float]] = {}
    fp = report.false_passes
    if fp.denominator > 0:
        bounds["false_pass_rate"] = (
            fp.numerator / (fp.denominator + fp_add_false + fp_either),
            (fp.numerator + fp_add_true + fp_either) / (fp.denominator + fp_add_true + fp_either),
        )
        bounds["false_passes"] = (float(fp.numerator), float(fp.numerator + fp_add_true + fp_either))
    ff = report.false_failures
    if ff.denominator > 0:
        bounds["false_failure_rate"] = (
            ff.numerator / (ff.denominator + ff_add_false + ff_either),
            (ff.numerator + ff_add_true + ff_either) / (ff.denominator + ff_add_true + ff_either),
        )
        bounds["false_failures"] = (float(ff.numerator), float(ff.numerator + ff_add_true + ff_either))
    return _AttributionUncertainty(
        unknown_audit_runs=unknown_audit_runs,
        audit_gap_runs=audit_gap_runs,
        missing_result_runs=missing_result_runs,
        bounds=bounds,
    )


def _serialize_attribution_report(
    report: eval_qa_attribution.Report,
    *,
    unknown_audit_runs: int = 0,
    audit_gap_runs: int = 0,
    missing_result_runs: int = 0,
) -> dict[str, Any]:
    total_runs = report.unlabelled_runs.denominator
    ruled_runs = total_runs - report.unlabelled_runs.numerator
    audited_comparisons = report.false_passes.denominator + report.false_failures.denominator
    return {
        "measured": audited_comparisons > 0,
        "total_runs": total_runs,
        "ruled_runs": ruled_runs,
        "audited_comparisons": audited_comparisons,
        "unknown_audit_runs": unknown_audit_runs,
        "audit_gap_runs": audit_gap_runs,
        "missing_result_runs": missing_result_runs,
        "false_passes": _count_dict(report.false_passes, include_rate=True),
        "false_failures": _count_dict(report.false_failures, include_rate=True),
        "unlabelled_runs": _count_dict(report.unlabelled_runs, include_rate=False),
        "unlabelled_scenarios": _count_dict(report.unlabelled_scenarios, include_rate=False),
        "confusion": [
            {"operator": actual, "qa": predicted, "count": count}
            for (actual, predicted), count in sorted(report.confusion.items())
        ],
        "links": [
            {
                "project": link.project,
                "run_id": link.run_id,
                "head": link.head,
                "copies": link.copies,
                "moved_to": list(link.moved_to),
            }
            for link in report.links
        ],
    }


def _evaluate_attribution(
    data: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any], str | None, dict[str, dict[str, tuple[float, float]]]]:
    if data is None:
        empty = {
            "provided": False,
            "filters": {"runner": None, "project": None, "scenario": None},
            "baseline": None,
            "treatment": None,
            "comparison": None,
        }
        measured = {
            "provided": False,
            "measured": False,
            "baseline_runs": 0,
            "baseline_ruled_runs": 0,
            "baseline_audited_comparisons": 0,
            "baseline_unknown_audit_runs": 0,
            "baseline_audit_gap_runs": 0,
            "baseline_missing_result_runs": 0,
            "treatment_runs": 0,
            "treatment_ruled_runs": 0,
            "treatment_audited_comparisons": 0,
            "treatment_unknown_audit_runs": 0,
            "treatment_audit_gap_runs": 0,
            "treatment_missing_result_runs": 0,
            "filters": {"runner": None, "project": None, "scenario": None},
            "sha256": None,
        }
        return empty, measured, None, {}

    extra = sorted(set(data.keys()) - _ATTRIBUTION_TOP_KEYS)
    if extra:
        raise ExperimentReportError(f"attribution contains unknown keys: {', '.join(extra)}")

    raw_filters = data.get("filters") or {}
    if not isinstance(raw_filters, Mapping):
        raise ExperimentReportError("attribution.filters must be a mapping")
    extra_filters = sorted(set(raw_filters.keys()) - _ATTRIBUTION_FILTER_KEYS)
    if extra_filters:
        raise ExperimentReportError(f"attribution.filters contains unknown keys: {', '.join(extra_filters)}")
    filters: dict[str, str | None] = {}
    for key in ("runner", "project", "scenario"):
        val = raw_filters.get(key)
        if val is not None and not isinstance(val, str):
            raise ExperimentReportError(f"attribution.filters.{key} must be a string or null")
        filters[key] = val

    shared_rulings_raw = data.get("rulings", [])
    if not isinstance(shared_rulings_raw, list):
        raise ExperimentReportError("attribution.rulings must be a list")
    shared_rulings = [
        _parse_operator_ruling(item, f"attribution.rulings[{idx}]")
        for idx, item in enumerate(shared_rulings_raw)
    ]

    arms_out: dict[str, dict[str, Any] | None] = {}
    arm_bounds: dict[str, dict[str, tuple[float, float]]] = {}
    canonical_payload: dict[str, Any] = {"filters": filters, "arms": {}}
    for arm in ARMS:
        raw_arm = data.get(arm)
        if raw_arm is None:
            arms_out[arm] = None
            canonical_payload["arms"][arm] = None
            continue
        if not isinstance(raw_arm, Mapping):
            raise ExperimentReportError(f"attribution.{arm} must be a mapping")
        raw_runs = raw_arm.get("runs", [])
        raw_rulings = raw_arm.get("rulings", [])
        if not isinstance(raw_runs, list) or not isinstance(raw_rulings, list):
            raise ExperimentReportError(f"attribution.{arm}.runs and rulings must be lists")
        parsed_runs = [_parse_classified_run(r, f"attribution.{arm}.runs[{i}]") for i, r in enumerate(raw_runs)]
        runs = [item.run for item in parsed_runs]
        rulings = [
            *shared_rulings,
            *(_parse_operator_ruling(r, f"attribution.{arm}.rulings[{i}]") for i, r in enumerate(raw_rulings)),
        ]
        try:
            built = eval_qa_attribution.build(
                runs,
                rulings,
                runner=filters["runner"],
                project=filters["project"],
                scenario=filters["scenario"],
            )
        except ValueError as exc:
            raise ExperimentReportError(f"attribution.{arm}: {exc}") from None
        uncertainty = _analyze_attribution_uncertainty(parsed_runs, rulings, filters, built)
        serialized = _serialize_attribution_report(
            built,
            unknown_audit_runs=uncertainty.unknown_audit_runs,
            audit_gap_runs=uncertainty.audit_gap_runs,
            missing_result_runs=uncertainty.missing_result_runs,
        )
        arms_out[arm] = serialized
        arm_bounds[arm] = uncertainty.bounds
        canonical_payload["arms"][arm] = {"report": serialized, "bounds": uncertainty.bounds}

    digest = _canonical_sha256(canonical_payload)
    base, treat = arms_out["baseline"], arms_out["treatment"]
    comparison: dict[str, Any] | None = None
    if base is not None and treat is not None:
        base_fp_rate = base["false_passes"]["rate"]
        treat_fp_rate = treat["false_passes"]["rate"]
        base_ff_rate = base["false_failures"]["rate"]
        treat_ff_rate = treat["false_failures"]["rate"]
        comparison = {
            "false_passes_delta": (
                None
                if base["false_passes"]["denominator"] == 0 or treat["false_passes"]["denominator"] == 0
                else treat["false_passes"]["numerator"] - base["false_passes"]["numerator"]
            ),
            "false_failures_delta": (
                None
                if base["false_failures"]["denominator"] == 0 or treat["false_failures"]["denominator"] == 0
                else treat["false_failures"]["numerator"] - base["false_failures"]["numerator"]
            ),
            "false_pass_rate_delta": (
                None if base_fp_rate is None or treat_fp_rate is None else treat_fp_rate - base_fp_rate
            ),
            "false_failure_rate_delta": (
                None if base_ff_rate is None or treat_ff_rate is None else treat_ff_rate - base_ff_rate
            ),
        }

    section = {
        "provided": True,
        "filters": filters,
        "baseline": base,
        "treatment": treat,
        "comparison": comparison,
    }
    measured = {
        "provided": True,
        "measured": bool(base and base["measured"] and treat and treat["measured"]),
        "baseline_runs": 0 if base is None else base["total_runs"],
        "baseline_ruled_runs": 0 if base is None else base["ruled_runs"],
        "baseline_audited_comparisons": 0 if base is None else base["audited_comparisons"],
        "baseline_unknown_audit_runs": 0 if base is None else base["unknown_audit_runs"],
        "baseline_audit_gap_runs": 0 if base is None else base["audit_gap_runs"],
        "baseline_missing_result_runs": 0 if base is None else base["missing_result_runs"],
        "treatment_runs": 0 if treat is None else treat["total_runs"],
        "treatment_ruled_runs": 0 if treat is None else treat["ruled_runs"],
        "treatment_audited_comparisons": 0 if treat is None else treat["audited_comparisons"],
        "treatment_unknown_audit_runs": 0 if treat is None else treat["unknown_audit_runs"],
        "treatment_audit_gap_runs": 0 if treat is None else treat["audit_gap_runs"],
        "treatment_missing_result_runs": 0 if treat is None else treat["missing_result_runs"],
        "filters": filters,
        "sha256": digest,
    }
    return section, measured, digest, arm_bounds


def _tally_dict(tally: eval_recovery.Tally) -> dict[str, int | float]:
    return {name: getattr(tally, name) for name in _RECOVERY_FIELDS}


def _extract_recovery_events(raw_arm: object, arm: str) -> list[dict[str, Any]] | None:
    if raw_arm is None:
        return None
    if isinstance(raw_arm, Mapping):
        if "events" not in raw_arm or not isinstance(raw_arm["events"], list):
            raise ExperimentReportError(f"recovery.{arm} mapping must contain an 'events' list")
        items = raw_arm["events"]
    elif isinstance(raw_arm, list):
        items = raw_arm
    else:
        raise ExperimentReportError(f"recovery.{arm} must be a list of events or a mapping with 'events'")
    events: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ExperimentReportError(f"recovery.{arm}[{idx}] must be an object")
        events.append(dict(item))
    return events


def _evaluate_recovery(data: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    if data is None:
        empty = {"provided": False, "baseline": None, "treatment": None, "delta": None, "delta_by_cause": {}}
        measured = {
            "provided": False,
            "measured": False,
            "baseline_events": 0,
            "treatment_events": 0,
            "causes": [],
            "sha256": None,
        }
        return empty, measured, None

    extra = sorted(set(data.keys()) - _RECOVERY_TOP_KEYS)
    if extra:
        raise ExperimentReportError(f"recovery contains unknown keys: {', '.join(extra)}")

    arms_out: dict[str, dict[str, Any] | None] = {}
    event_counts: dict[str, int] = {"baseline": 0, "treatment": 0}
    all_causes: set[str] = set()
    for arm in ARMS:
        events = _extract_recovery_events(data.get(arm), arm)
        if events is None:
            arms_out[arm] = None
            continue
        event_counts[arm] = len(events)
        try:
            built = eval_recovery.build(events)
        except (eval_recovery.EvalRecoveryError, KeyError, TypeError, ValueError) as exc:
            raise ExperimentReportError(f"recovery.{arm}: {exc}") from None
        all_causes.update(built.causes.keys())
        arms_out[arm] = {
            "measured": len(events) > 0,
            "events": len(events),
            "total": _tally_dict(built.total),
            "by_cause": {cause: _tally_dict(built.causes[cause]) for cause in sorted(built.causes)},
        }

    base, treat = arms_out["baseline"], arms_out["treatment"]
    delta: dict[str, int | float] | None = None
    delta_by_cause: dict[str, dict[str, int | float]] = {}
    if base is not None and treat is not None and base["measured"] and treat["measured"]:
        delta = {name: treat["total"][name] - base["total"][name] for name in _RECOVERY_FIELDS}
        zero_tally = _tally_dict(eval_recovery.Tally())
        for cause in sorted(all_causes):
            b_row = base["by_cause"].get(cause, zero_tally)
            t_row = treat["by_cause"].get(cause, zero_tally)
            delta_by_cause[cause] = {name: t_row[name] - b_row[name] for name in _RECOVERY_FIELDS}

    digest = _canonical_sha256({"baseline": base, "treatment": treat})
    section = {
        "provided": True,
        "baseline": base,
        "treatment": treat,
        "delta": delta,
        "delta_by_cause": delta_by_cause,
    }
    measured = {
        "provided": True,
        "measured": bool(base and base["measured"] and treat and treat["measured"]),
        "baseline_events": event_counts["baseline"],
        "treatment_events": event_counts["treatment"],
        "causes": sorted(all_causes),
        "sha256": digest,
    }
    return section, measured, digest


def _numeric_summary(values: list[float], missing: int) -> dict[str, Any]:
    if not values:
        return {"count": 0, "missing": missing, "mean": None, "min": None, "max": None}
    return {
        "count": len(values),
        "missing": missing,
        "mean": statistics.fmean(values),
        "min": min(values),
        "max": max(values),
    }


def _evaluate_shadow(
    spec: ExperimentSpec, records: Sequence[Mapping[str, Any]] | None
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    if records is None:
        empty = {
            "provided": False,
            "submitted": 0,
            "matched": 0,
            "excluded_count": 0,
            "excluded": [],
            "by_source": {},
            "truncated_count": 0,
            "produced_delivery_count": 0,
            "prompt_bytes_delta": _numeric_summary([], 0),
            "estimated_tokens_delta": _numeric_summary([], 0),
            "new_obligations_missing": {"records": 0, "obligations": []},
            "total_cost_usd": 0.0,
            "interpretation": experiment_shadow.INTERPRETATION,
        }
        measured = {
            "provided": False,
            "measured": False,
            "matched_records": 0,
            "excluded_records": 0,
            "sha256": None,
        }
        return empty, measured, None

    expected_digest = spec.spec_digest()
    canonical_rows = sorted(
        (dict(row) for row in records),
        key=lambda row: (str(row.get("sample_id", "")), str(row.get("allocation_key", "")), _canonical_sha256(row)),
    )
    digest = _canonical_sha256(canonical_rows)

    matched = 0
    excluded: list[dict[str, str]] = []
    by_source: Counter[str] = Counter()
    truncated_count = 0
    produced_delivery_count = 0
    prompt_deltas: list[float] = []
    prompt_missing = 0
    token_deltas: list[float] = []
    token_missing = 0
    missing_obligation_records = 0
    missing_obligations: set[str] = set()
    total_cost_usd = 0.0

    for row in canonical_rows:
        sample_id = str(row.get("sample_id") or UNKNOWN)
        if row.get("experiment_id") != spec.experiment_id:
            excluded.append({"sample_id": sample_id, "reason": "experiment-id-mismatch"})
            continue
        if row.get("spec_sha256") != expected_digest:
            excluded.append({"sample_id": sample_id, "reason": "spec-sha256-mismatch"})
            continue
        if row.get("produced_delivery") is not False:
            produced_delivery_count += 1
            excluded.append({"sample_id": sample_id, "reason": "unexpected-delivery"})
            continue
        treatment = row.get("treatment")
        if not isinstance(treatment, Mapping):
            excluded.append({"sample_id": sample_id, "reason": "missing-treatment"})
            continue

        matched += 1
        by_source[str(row.get("source") or UNKNOWN)] += 1
        if row.get("truncated") is True:
            truncated_count += 1
        cost = _finite_number(treatment.get("cost_usd"))
        if cost is not None:
            total_cost_usd += cost

        comp = row.get("comparison") if isinstance(row.get("comparison"), Mapping) else {}
        p_delta = _finite_number(comp.get("prompt_bytes_delta"))
        if p_delta is None:
            prompt_missing += 1
        else:
            prompt_deltas.append(p_delta)
        t_delta = _finite_number(comp.get("estimated_tokens_delta"))
        if t_delta is None:
            token_missing += 1
        else:
            token_deltas.append(t_delta)
        new_missing = comp.get("new_obligations_missing")
        if isinstance(new_missing, list) and new_missing:
            missing_obligation_records += 1
            missing_obligations.update(str(item) for item in new_missing)

    section = {
        "provided": True,
        "submitted": len(canonical_rows),
        "matched": matched,
        "excluded_count": len(excluded),
        "excluded": excluded,
        "by_source": dict(sorted(by_source.items())),
        "truncated_count": truncated_count,
        "produced_delivery_count": produced_delivery_count,
        "prompt_bytes_delta": _numeric_summary(prompt_deltas, prompt_missing),
        "estimated_tokens_delta": _numeric_summary(token_deltas, token_missing),
        "new_obligations_missing": {
            "records": missing_obligation_records,
            "obligations": sorted(missing_obligations),
        },
        "total_cost_usd": round(total_cost_usd, 6),
        "interpretation": experiment_shadow.INTERPRETATION,
    }
    measured = {
        "provided": True,
        "measured": matched > 0,
        "matched_records": matched,
        "excluded_records": len(excluded),
        "sha256": digest,
    }
    return section, measured, digest


def _attribution_metric_value(arm_section: Mapping[str, Any] | None, metric: str) -> float | None:
    if arm_section is None:
        return None
    canonical = _ATTRIBUTION_METRIC_ALIASES.get(metric)
    if canonical == "false_pass_rate":
        return arm_section["false_passes"]["rate"]
    if canonical == "false_failure_rate":
        return arm_section["false_failures"]["rate"]
    if canonical == "false_passes":
        return float(arm_section["false_passes"]["numerator"]) if arm_section["false_passes"]["denominator"] > 0 else None
    if canonical == "false_failures":
        return (
            float(arm_section["false_failures"]["numerator"])
            if arm_section["false_failures"]["denominator"] > 0
            else None
        )
    return None


def _attribution_metric_bounds(
    arm_bounds: Mapping[str, tuple[float, float]] | None, metric: str
) -> tuple[float, float] | None:
    if arm_bounds is None:
        return None
    canonical = _ATTRIBUTION_METRIC_ALIASES.get(metric)
    return None if canonical is None else arm_bounds.get(canonical)


def _recovery_metric_value(arm_section: Mapping[str, Any] | None, metric: str) -> float | None:
    if arm_section is None or not arm_section.get("measured"):
        return None
    canonical = _RECOVERY_METRIC_ALIASES.get(metric)
    if canonical is None:
        return None
    return _finite_number(arm_section["total"].get(canonical))


def _guardrail_breaches(comparator: str, value: float, threshold: float) -> bool:
    return (value < threshold) if comparator == "min" else (value > threshold)


def _evaluate_arm_guardrail(
    guard: SafetyMetric,
    base_val: float | None,
    treat_val: float | None,
    source: str,
    *,
    base_bounds: tuple[float, float] | None = None,
    treat_bounds: tuple[float, float] | None = None,
) -> dict[str, Any]:
    missing = {
        "baseline": 0 if base_val is not None else 1,
        "treatment": 0 if treat_val is not None else 1,
    }
    observed: float | None
    worst_case: float | None = None
    if guard.comparator in ("max", "min"):
        observed = treat_val
        if treat_bounds is not None:
            worst_case = treat_bounds[1] if guard.comparator == "max" else treat_bounds[0]
    elif guard.comparator == "max_increase":
        observed = None if base_val is None or treat_val is None else treat_val - base_val
        if base_bounds is not None and treat_bounds is not None:
            worst_case = treat_bounds[1] - base_bounds[0]
    else:
        observed = None if base_val is None or treat_val is None else base_val - treat_val
        if base_bounds is not None and treat_bounds is not None:
            worst_case = base_bounds[1] - treat_bounds[0]

    if observed is None:
        status = "insufficient"
    elif _guardrail_breaches(guard.comparator, observed, guard.threshold):
        status = "fail"
    elif worst_case is not None and _guardrail_breaches(guard.comparator, worst_case, guard.threshold):
        status = "insufficient"
    else:
        status = "pass"
    return {
        **guard.to_dict(),
        "source": source,
        "observed": observed,
        "pairs": 1 if observed is not None else 0,
        "missing": missing,
        "status": status,
    }


_GUARDRAIL_SEVERITY = {"fail": 3, "insufficient": 2, "pass": 1}
_STOP_SEVERITY = {"triggered": 3, "insufficient": 2, "clear": 1}
_SOURCE_PRIORITY = {"attribution": 2, "recovery": 2, "matched_outcomes": 1}


def _sources_disagree(entries: Sequence[Mapping[str, Any]]) -> bool:
    if len(entries) < 2:
        return False
    first_obs = entries[0]["observed"]
    first_status = entries[0]["status"]
    for entry in entries[1:]:
        if entry["status"] != first_status:
            return True
        obs = entry["observed"]
        if (first_obs is None) != (obs is None):
            return True
        if first_obs is not None and obs is not None and not math.isclose(
            float(first_obs), float(obs), rel_tol=1e-9, abs_tol=1e-9
        ):
            return True
    return False


def _unify_guardrails(
    spec: ExperimentSpec,
    score_result: Mapping[str, Any],
    attribution: Mapping[str, Any],
    recovery: Mapping[str, Any],
    attribution_bounds: Mapping[str, Mapping[str, tuple[float, float]]] | None = None,
) -> list[dict[str, Any]]:
    attr_bounds = attribution_bounds or {}
    unified: list[dict[str, Any]] = []
    for guard, scored in zip(spec.safety_metrics, score_result["guardrails"]):
        candidates: list[dict[str, Any]] = []
        if scored["observed"] is not None:
            candidates.append({**scored, "source": "matched_outcomes"})
        attr_eval: dict[str, Any] | None = None
        if guard.metric in _ATTRIBUTION_METRIC_ALIASES:
            base_val = _attribution_metric_value(attribution.get("baseline"), guard.metric)
            treat_val = _attribution_metric_value(attribution.get("treatment"), guard.metric)
            base_bounds = _attribution_metric_bounds(attr_bounds.get("baseline"), guard.metric)
            treat_bounds = _attribution_metric_bounds(attr_bounds.get("treatment"), guard.metric)
            attr_eval = _evaluate_arm_guardrail(
                guard, base_val, treat_val, "attribution", base_bounds=base_bounds, treat_bounds=treat_bounds
            )
            if attr_eval["observed"] is not None or attribution.get("provided"):
                candidates.append(attr_eval)
        rec_eval: dict[str, Any] | None = None
        if guard.metric in _RECOVERY_METRIC_ALIASES:
            base_val = _recovery_metric_value(recovery.get("baseline"), guard.metric)
            treat_val = _recovery_metric_value(recovery.get("treatment"), guard.metric)
            rec_eval = _evaluate_arm_guardrail(guard, base_val, treat_val, "recovery")
            if rec_eval["observed"] is not None or recovery.get("provided"):
                candidates.append(rec_eval)

        if not candidates:
            fallback = attr_eval or rec_eval or {**scored, "source": "missing"}
            unified.append({**fallback, "conflict": False})
        elif len(candidates) == 1:
            unified.append({**candidates[0], "conflict": False})
        else:
            conflict = _sources_disagree(candidates)
            chosen = max(
                candidates,
                key=lambda item: (_GUARDRAIL_SEVERITY[item["status"]], _SOURCE_PRIORITY[item["source"]]),
            )
            unified.append(
                {
                    **chosen,
                    "conflict": conflict,
                    "sources": [
                        {
                            "source": item["source"],
                            "observed": item["observed"],
                            "status": item["status"],
                            "pairs": item["pairs"],
                        }
                        for item in candidates
                    ],
                }
            )
    return unified


def _valid_mature_pairs(spec: ExperimentSpec, pairs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    occurrences = Counter(str(pair.get("id")) for pair in pairs)
    window = spec.primary_outcome.maturity_window_hours
    valid: list[Mapping[str, Any]] = []
    for pair in sorted(pairs, key=lambda row: str(row.get("id"))):
        pair_id = str(pair.get("id"))
        if occurrences[pair_id] > 1:
            continue
        arms = [pair.get(arm) for arm in ARMS]
        if not all(isinstance(arm, Mapping) for arm in arms):
            continue
        identities_ok = True
        for key in ("project", "work_id", "work_type"):
            vals = [arm.get(key) for arm in arms]
            if any(not isinstance(v, str) or v.strip().lower() in ("", UNKNOWN) for v in vals) or vals[0] != vals[1]:
                identities_ok = False
                break
        if not identities_ok or arms[0]["work_id"] != pair_id:
            continue
        ages = [_finite_number(arm.get("observed_hours")) for arm in arms]
        if all(age is not None and age >= window for age in ages):
            valid.append(pair)
    return valid


def _stop_condition_triggered(comparator: str, observed: float, threshold: float) -> bool:
    if comparator == "gt":
        return observed > threshold
    if comparator == "ge":
        return observed >= threshold
    if comparator == "lt":
        return observed < threshold
    return observed <= threshold


def _evaluate_stop_conditions(
    spec: ExperimentSpec,
    valid_pairs: Sequence[Mapping[str, Any]],
    attribution: Mapping[str, Any],
    recovery: Mapping[str, Any],
    attribution_bounds: Mapping[str, Mapping[str, tuple[float, float]]] | None = None,
) -> list[dict[str, Any]]:
    attr_bounds = attribution_bounds or {}
    min_units = spec.sample_rule.min_units_per_arm
    results: list[dict[str, Any]] = []
    for cond in spec.stop_conditions:
        candidates: list[dict[str, Any]] = []
        treated = [
            _finite_number(outcomes.get(cond.metric))
            for pair in valid_pairs
            if isinstance(outcomes := pair["treatment"].get("outcomes"), Mapping)
        ]
        present = [v for v in treated if v is not None]
        if present:
            obs = statistics.fmean(present)
            trig = _stop_condition_triggered(cond.comparator, obs, cond.threshold)
            status = "triggered" if trig else ("clear" if len(present) >= min_units else "insufficient")
            candidates.append({"source": "matched_outcomes", "observed": obs, "status": status, "triggered": trig})
        if cond.metric in _ATTRIBUTION_METRIC_ALIASES:
            attr_obs = _attribution_metric_value(attribution.get("treatment"), cond.metric)
            if attr_obs is not None:
                trig = _stop_condition_triggered(cond.comparator, attr_obs, cond.threshold)
                treat_bounds = _attribution_metric_bounds(attr_bounds.get("treatment"), cond.metric)
                status = "triggered" if trig else "clear"
                if not trig and treat_bounds is not None:
                    worst = treat_bounds[1] if cond.comparator in ("gt", "ge") else treat_bounds[0]
                    if _stop_condition_triggered(cond.comparator, worst, cond.threshold):
                        status = "insufficient"
                candidates.append({"source": "attribution", "observed": attr_obs, "status": status, "triggered": trig})
            elif attribution.get("provided"):
                candidates.append({"source": "attribution", "observed": None, "status": "insufficient", "triggered": False})
        if cond.metric in _RECOVERY_METRIC_ALIASES:
            rec_obs = _recovery_metric_value(recovery.get("treatment"), cond.metric)
            if rec_obs is not None:
                trig = _stop_condition_triggered(cond.comparator, rec_obs, cond.threshold)
                candidates.append(
                    {"source": "recovery", "observed": rec_obs, "status": "triggered" if trig else "clear", "triggered": trig}
                )
            elif recovery.get("provided"):
                candidates.append({"source": "recovery", "observed": None, "status": "insufficient", "triggered": False})

        if not candidates:
            fallback_source = (
                "attribution"
                if cond.metric in _ATTRIBUTION_METRIC_ALIASES
                else ("recovery" if cond.metric in _RECOVERY_METRIC_ALIASES else "missing")
            )
            results.append(
                {
                    **cond.to_dict(),
                    "source": fallback_source,
                    "observed": None,
                    "status": "insufficient",
                    "triggered": False,
                    "conflict": False,
                }
            )
        elif len(candidates) == 1:
            results.append({**cond.to_dict(), **candidates[0], "conflict": False})
        else:
            conflict = _sources_disagree(candidates)
            chosen = max(
                candidates,
                key=lambda item: (_STOP_SEVERITY[item["status"]], _SOURCE_PRIORITY[item["source"]]),
            )
            results.append(
                {
                    **cond.to_dict(),
                    **chosen,
                    "conflict": conflict,
                    "sources": [
                        {"source": item["source"], "observed": item["observed"], "status": item["status"]}
                        for item in candidates
                    ],
                }
            )
    return results


def _missing_evidence(
    pairs_provided: bool,
    score_result: Mapping[str, Any],
    joint: Mapping[str, Any],
    attribution: Mapping[str, Any],
    recovery: Mapping[str, Any],
) -> list[str]:
    missing: list[str] = []
    if not pairs_provided or score_result["sample_sizes"]["submitted"] == 0:
        missing.append("matched_outcomes")
    elif score_result["sample_sizes"]["scored"] == 0:
        missing.append("matched_outcomes:no-eligible-pairs")
    elif score_result["primary_outcome"]["sample_size"]["pairs"] == 0:
        missing.append("matched_outcomes:primary")
    missing.extend(f"matched_outcomes:joint-safety:{metric}" for metric, count in joint["missing"].items() if count)
    if not attribution["provided"]:
        missing.append("attribution")
    else:
        for arm in ARMS:
            arm_data = attribution.get(arm)
            if arm_data is None or arm_data["total_runs"] == 0:
                missing.append(f"attribution:{arm}")
            elif arm_data["ruled_runs"] == 0:
                missing.append(f"attribution:{arm}-unruled")
            elif arm_data["audited_comparisons"] == 0:
                missing.append(f"attribution:{arm}-no-audited-comparisons")
            if arm_data is not None and arm_data.get("unknown_audit_runs", 0) > 0:
                missing.append(f"attribution:{arm}-unknown-audit")
            if arm_data is not None and arm_data.get("audit_gap_runs", 0) > 0:
                missing.append(f"attribution:{arm}-audit-gap")
            if arm_data is not None and arm_data.get("missing_result_runs", 0) > 0:
                missing.append(f"attribution:{arm}-missing-result")
    if not recovery["provided"]:
        missing.append("recovery")
    else:
        for arm in ARMS:
            arm_data = recovery.get(arm)
            if arm_data is None or not arm_data.get("measured"):
                missing.append(f"recovery:{arm}")
    return missing


def _decide_verdict(
    spec: ExperimentSpec,
    score_result: Mapping[str, Any],
    guardrails: Sequence[Mapping[str, Any]],
    stop_conditions: Sequence[Mapping[str, Any]],
    missing_evidence: Sequence[str],
    shadow: Mapping[str, Any],
) -> tuple[str, list[str]]:
    failed = [g for g in guardrails if g["status"] == "fail"]
    required_failed = [g for g in failed if g["required"]]
    triggered_stops = [s for s in stop_conditions if s["triggered"]]
    rollback_stops = [s for s in triggered_stops if s["action"] == "rollback"]
    hold_stops = [s for s in triggered_stops if s["action"] in ("halt", "pause")]

    rollback_reasons: list[str] = []
    if required_failed:
        rollback_reasons.extend(f"guardrail-failed:{g['metric']}" for g in failed)
    if rollback_stops:
        rollback_reasons.extend(f"stop-condition:{s['name']}" for s in rollback_stops)
    if shadow.get("produced_delivery_count", 0) > 0:
        rollback_reasons.append("shadow-unexpected-delivery")
    if rollback_reasons:
        return "rollback", list(dict.fromkeys(rollback_reasons))

    primary = score_result["primary_outcome"]
    if not primary["low_volume"] and primary["ci"] is not None:
        sign = 1.0 if spec.primary_outcome.direction == "higher" else -1.0
        _, high = sorted(sign * bound for bound in primary["ci"])
        if high < 0:
            return "rollback", ["primary-outcome-worse"]

    inconclusive_reasons: list[str] = [f"missing-evidence:{item}" for item in missing_evidence]
    inconclusive_reasons.extend(
        f"guardrail-insufficient:{g['metric']}" for g in guardrails if g["required"] and g["status"] == "insufficient"
    )
    inconclusive_reasons.extend(
        f"guardrail-source-conflict:{g['metric']}" for g in guardrails if g.get("conflict")
    )
    inconclusive_reasons.extend(
        f"stop-condition-insufficient:{s['name']}" for s in stop_conditions if s["status"] == "insufficient"
    )
    inconclusive_reasons.extend(
        f"stop-condition-source-conflict:{s['name']}" for s in stop_conditions if s.get("conflict")
    )
    inconclusive_reasons.extend(f"stop-condition:{s['name']}:{s['action']}" for s in hold_stops)
    if primary["low_volume"]:
        inconclusive_reasons.append("immature" if score_result["sample_sizes"]["immature"] else "low-volume")
    if primary["ci"] is None:
        inconclusive_reasons.append("no-uncertainty-estimate")
    if inconclusive_reasons:
        return "inconclusive", list(dict.fromkeys(inconclusive_reasons))

    sign = 1.0 if spec.primary_outcome.direction == "higher" else -1.0
    low, high = sorted(sign * bound for bound in primary["ci"])
    if failed:
        return "refine", [f"guardrail-failed:{g['metric']}" for g in failed]
    if high < spec.primary_outcome.minimum_effect:
        return "refine", ["effect-below-minimum"]
    if low > 0 and sign * primary["effect"] >= spec.primary_outcome.minimum_effect:
        return "retain", []
    return "inconclusive", ["effect-uncertain"]


def _snapshot_sidecar_summary(snapshot: Mapping[str, Any] | None) -> tuple[int, int, list[dict[str, Any]]]:
    job_detail_info = (
        snapshot.get("sidecars", {}).get("job_detail", {})
        if isinstance(snapshot, Mapping) and isinstance(snapshot.get("sidecars"), Mapping)
        else {}
    )
    return (
        int(job_detail_info.get("referenced") or 0),
        int(job_detail_info.get("present") or 0),
        list(job_detail_info.get("missing") or []),
    )


def _build_uncertainty(
    score_result: Mapping[str, Any],
    attribution: Mapping[str, Any],
    recovery: Mapping[str, Any],
    shadow: Mapping[str, Any],
    guardrails: Sequence[Mapping[str, Any]],
    stop_conditions: Sequence[Mapping[str, Any]],
    missing_evidence: Sequence[str],
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    primary = score_result["primary_outcome"]
    sample_sizes = score_result["sample_sizes"]
    insufficient_guardrails = [g["metric"] for g in guardrails if g["status"] == "insufficient"]
    insufficient_stops = [s["name"] for s in stop_conditions if s["status"] == "insufficient"]
    guardrail_conflicts = [g["metric"] for g in guardrails if g.get("conflict")]
    stop_conflicts = [s["name"] for s in stop_conditions if s.get("conflict")]

    attr_unlabelled: dict[str, dict[str, str] | None] = {}
    attr_links: dict[str, int] = {}
    attr_unknown_audits: dict[str, int | None] = {}
    attr_audit_gaps: dict[str, int | None] = {}
    attr_missing_results: dict[str, int | None] = {}
    for arm in ARMS:
        arm_data = attribution.get(arm)
        if arm_data is None:
            attr_unlabelled[arm] = None
            attr_links[arm] = 0
            attr_unknown_audits[arm] = None
            attr_audit_gaps[arm] = None
            attr_missing_results[arm] = None
        else:
            ur = arm_data["unlabelled_runs"]
            us = arm_data["unlabelled_scenarios"]
            attr_unlabelled[arm] = {
                "runs": f"{ur['numerator']}/{ur['denominator']}",
                "scenarios": f"{us['numerator']}/{us['denominator']}",
            }
            attr_links[arm] = len(arm_data["links"])
            attr_unknown_audits[arm] = int(arm_data.get("unknown_audit_runs", 0))
            attr_audit_gaps[arm] = int(arm_data.get("audit_gap_runs", 0))
            attr_missing_results[arm] = int(arm_data.get("missing_result_runs", 0))

    rec_in_flight: dict[str, dict[str, int] | None] = {}
    for arm in ARMS:
        arm_data = recovery.get(arm)
        if arm_data is None:
            rec_in_flight[arm] = None
        else:
            rec_in_flight[arm] = {
                "active": int(arm_data["total"]["active"]),
                "unrecovered": int(arm_data["total"]["unrecovered"]),
            }

    referenced_snapshot_sidecars, _present_snapshot_sidecars, missing_snapshot_sidecars = _snapshot_sidecar_summary(
        snapshot
    )

    items: list[str] = []
    for missing in missing_evidence:
        items.append(f"missing evidence: {missing}")
    if primary["low_volume"]:
        items.append(
            f"matched outcomes below minimum volume ({primary['sample_size']['pairs']}/{sample_sizes['min_units_per_arm']} pairs)"
        )
    if sample_sizes["immature"] > 0:
        items.append(f"matched outcomes: {sample_sizes['immature']} immature pair(s) excluded from scoring")
    if sample_sizes["excluded"] > 0:
        items.append(f"matched outcomes: {sample_sizes['excluded']} pair(s) excluded due to validation mismatches")
    if any(primary["missing"].values()):
        items.append(
            f"matched outcomes: missing primary metric values baseline={primary['missing']['baseline']}, "
            f"treatment={primary['missing']['treatment']}"
        )
    if primary["ci"] is None:
        items.append("matched outcomes: 95% confidence interval unavailable (fewer than 2 matched pairs)")
    for arm in ARMS:
        arm_data = attribution.get(arm)
        if arm_data is None:
            continue
        ur = arm_data["unlabelled_runs"]
        us = arm_data["unlabelled_scenarios"]
        if ur["numerator"] > 0 or us["numerator"] > 0:
            items.append(
                f"attribution: {arm} has {ur['numerator']}/{ur['denominator']} unlabelled runs "
                f"and {us['numerator']}/{us['denominator']} unlabelled scenarios"
            )
        unknown_audits = int(arm_data.get("unknown_audit_runs", 0))
        if unknown_audits > 0:
            items.append(
                f"attribution: {arm} has {unknown_audits}/{arm_data['total_runs']} run(s) with unknown audit status"
            )
        audit_gaps = int(arm_data.get("audit_gap_runs", 0))
        if audit_gaps > 0:
            items.append(
                f"attribution: {arm} has {audit_gaps}/{arm_data['total_runs']} run(s) with audit gaps"
            )
        missing_results = int(arm_data.get("missing_result_runs", 0))
        if missing_results > 0:
            items.append(
                f"attribution: {arm} has {missing_results}/{arm_data['total_runs']} run(s) with missing result"
            )
        if arm_data["links"]:
            items.append(f"attribution: {arm} has {len(arm_data['links'])} moved-head or replayed run link(s)")
    for arm in ARMS:
        arm_data = recovery.get(arm)
        if arm_data is None:
            continue
        unrec = int(arm_data["total"]["unrecovered"])
        active = int(arm_data["total"]["active"])
        if unrec > 0:
            items.append(f"recovery: {arm} has {unrec} unrecovered incident(s)")
        if active > 0:
            items.append(f"recovery: {arm} has {active} active in-flight attempt(s)")
    if shadow.get("provided"):
        if shadow["truncated_count"] > 0:
            items.append(f"shadow: {shadow['truncated_count']} record(s) were truncated to size bounds")
        if shadow["excluded_count"] > 0:
            items.append(f"shadow: {shadow['excluded_count']} record(s) excluded (mismatch or anomaly)")
    for metric in insufficient_guardrails:
        items.append(f"guardrail insufficient: {metric}")
    for guard in guardrails:
        if guard.get("conflict"):
            detail = ", ".join(
                f"{src['source']}={_fmt_num(src['observed'])} ({src['status']})" for src in guard.get("sources", [])
            )
            items.append(f"guardrail source conflict: {guard['metric']} ({detail})")
    for name in insufficient_stops:
        items.append(f"stop condition insufficient: {name}")
    for cond in stop_conditions:
        if cond.get("conflict"):
            detail = ", ".join(
                f"{src['source']}={_fmt_num(src['observed'])} ({src['status']})" for src in cond.get("sources", [])
            )
            items.append(f"stop condition source conflict: {cond['name']} ({detail})")
    if missing_snapshot_sidecars:
        sample = ", ".join(item["path"] for item in missing_snapshot_sidecars[:5])
        items.append(
            f"snapshot_db: {len(missing_snapshot_sidecars)}/{referenced_snapshot_sidecars} "
            f"referenced job-detail sidecar(s) missing or incomplete ({sample})"
        )

    return {
        "confidence": score_result["confidence"],
        "primary_ci": primary["ci"],
        "primary_standard_error": primary["standard_error"],
        "low_volume": primary["low_volume"],
        "immature_pairs": sample_sizes["immature"],
        "excluded_pairs": sample_sizes["excluded"],
        "missing_primary_outcomes": primary["missing"],
        "missing_evidence": list(missing_evidence),
        "attribution_unlabelled": attr_unlabelled,
        "attribution_unknown_audit_runs": attr_unknown_audits,
        "attribution_audit_gap_runs": attr_audit_gaps,
        "attribution_missing_result_runs": attr_missing_results,
        "attribution_moved_or_replayed_links": attr_links,
        "recovery_in_flight": rec_in_flight,
        "insufficient_guardrails": insufficient_guardrails,
        "guardrail_source_conflicts": guardrail_conflicts,
        "insufficient_stop_conditions": insufficient_stops,
        "stop_condition_source_conflicts": stop_conflicts,
        "missing_snapshot_sidecars": missing_snapshot_sidecars,
        "items": items,
    }


def _snapshot_latest_epoch(connection: sqlite3.Connection) -> float | None:
    epoch.register(connection)
    tables = {
        str(row[0]).lower()
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    latest: float | None = None
    candidates = (
        ("ticket_transitions", "at"),
        ("jobs", "created_at"),
        ("qa_runs", "started_at"),
        ("handled_times", "handled_at"),
        ("review_events", "at"),
    )
    for table, column in candidates:
        if table not in tables:
            continue
        cols = {str(row[1]).lower() for row in connection.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            continue
        row = connection.execute(
            f"SELECT MAX(epoch({column})) FROM {table} WHERE epoch({column}) IS NOT NULL"
        ).fetchone()
        if row and row[0] is not None:
            ts = float(row[0])
            if latest is None or ts > latest:
                latest = ts
    return latest


def _inspect_snapshot_sidecars(
    connection: sqlite3.Connection, db: Path, db_sha256: str
) -> tuple[dict[str, Any], str]:
    resolved_db = db.resolve()
    db_dir = resolved_db.parent
    sqlite_sidecars: dict[str, str] = {}
    for suffix, label in (("-wal", "wal"), ("-journal", "journal")):
        sidecar = Path(f"{resolved_db}{suffix}")
        if sidecar.is_file() and sidecar.stat().st_size > 0:
            sqlite_sidecars[label] = _file_sha256(sidecar)

    tables = {
        str(row[0]).lower()
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    job_detail_manifest: dict[str, dict[str, Any]] = {}
    missing_sidecars: list[dict[str, Any]] = []
    present_count = 0
    if "jobs" in tables:
        cols = {str(row[1]).lower() for row in connection.execute("PRAGMA table_info(jobs)")}
        if "id" in cols and "detail" in cols:
            rows = connection.execute(
                "SELECT id, detail FROM jobs WHERE detail IS NOT NULL ORDER BY rowid"
            ).fetchall()
            referenced: dict[str, set[str]] = {}
            for job_id, detail in rows:
                data = job_detail.as_object(detail)
                if data is None or job_detail.MARKER not in data:
                    continue
                marker = data[job_detail.MARKER]
                if not isinstance(marker, list) or not all(isinstance(name, str) for name in marker):
                    raise ValueError(f"job {job_id}: spilled marker is not a list of key names")
                referenced.setdefault(str(job_id), set()).update(marker)
            for job_id in sorted(referenced):
                expected_keys = sorted(referenced[job_id])
                rel_name = f"{job_detail.DIRECTORY}/{job_id}.json"
                sidecar_path = db_dir / job_detail.DIRECTORY / f"{job_id}.json"
                if not sidecar_path.is_file():
                    job_detail_manifest[rel_name] = {"status": "missing", "expected_keys": expected_keys}
                    missing_sidecars.append(
                        {"path": rel_name, "job_id": job_id, "reason": "missing-file", "missing_keys": expected_keys}
                    )
                    continue
                file_sha = _file_sha256(sidecar_path)
                try:
                    parsed = json.loads(sidecar_path.read_text(encoding="utf-8"))
                except ValueError as exc:
                    raise ValueError(f"job {job_id}: invalid spilled detail JSON: {exc}") from None
                if not isinstance(parsed, dict):
                    raise ValueError(f"job {job_id}: spilled detail is not a JSON object")
                absent_keys = [key for key in expected_keys if key not in parsed]
                if absent_keys:
                    job_detail_manifest[rel_name] = {
                        "status": "incomplete",
                        "sha256": file_sha,
                        "missing_keys": absent_keys,
                    }
                    missing_sidecars.append(
                        {"path": rel_name, "job_id": job_id, "reason": "missing-keys", "missing_keys": absent_keys}
                    )
                else:
                    present_count += 1
                    job_detail_manifest[rel_name] = {"status": "present", "sha256": file_sha}

    snapshot_sha256 = _canonical_sha256(
        {
            "db_sha256": db_sha256,
            "sqlite_sidecars": sqlite_sidecars,
            "job_detail": job_detail_manifest,
        }
    )
    sidecars_info = {
        "sqlite": sqlite_sidecars,
        "job_detail": {
            "referenced": len(job_detail_manifest),
            "present": present_count,
            "missing_count": len(missing_sidecars),
            "missing": missing_sidecars,
            "files": job_detail_manifest,
        },
    }
    return sidecars_info, snapshot_sha256


def _load_snapshot_context(db: Path, *, since: str | None, until: str | None) -> dict[str, Any]:
    effective_until = until
    try:
        with closing(eval_report.open_snapshot(db)) as connection:
            if effective_until is None:
                latest = _snapshot_latest_epoch(connection)
                cutoff = 0 if latest is None else math.ceil(latest)
                effective_until = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            db_sha256 = _file_sha256(db)
            sidecars_info, snapshot_sha256 = _inspect_snapshot_sidecars(connection, db, db_sha256)
        metrics = eval_report.build_metrics(db, since=since, until=effective_until)
        payload = json.loads(eval_report.render_metrics_json(metrics))
    except (eval_report.EvalError, OSError, sqlite3.Error, ValueError) as exc:
        raise ExperimentReportError(f"snapshot db: {exc}") from None
    return {
        "db_sha256": db_sha256,
        "sha256": snapshot_sha256,
        "sidecars": sidecars_info,
        "window": payload["window"],
        "metrics": payload["metrics"],
        "release_scorecard": payload["release_scorecard"],
        "outcome_work": payload["outcome_work"],
    }


def build_report(
    spec: ExperimentSpec,
    *,
    pairs: Sequence[Mapping[str, Any]] | None = None,
    attribution: Mapping[str, Any] | None = None,
    recovery: Mapping[str, Any] | None = None,
    shadow: Sequence[Mapping[str, Any]] | None = None,
    snapshot: Mapping[str, Any] | None = None,
    release: str | None = None,
) -> dict[str, Any]:
    pairs_provided = pairs is not None
    normalized_pairs = sorted(
        (dict(row) for row in (pairs or ())),
        key=lambda row: (str(row.get("id", "")), _canonical_sha256(row)),
    )
    pairs_digest = _canonical_sha256(normalized_pairs) if pairs_provided else None
    score_result = experiment_score.score(spec, normalized_pairs)
    valid_pairs = _valid_mature_pairs(spec, normalized_pairs)

    attribution_section, attribution_measured, _, attribution_bounds = _evaluate_attribution(attribution)
    recovery_section, recovery_measured, _ = _evaluate_recovery(recovery)
    shadow_section, shadow_measured, _ = _evaluate_shadow(spec, shadow)

    guardrails = _unify_guardrails(spec, score_result, attribution_section, recovery_section, attribution_bounds)
    stop_conditions = _evaluate_stop_conditions(
        spec, valid_pairs, attribution_section, recovery_section, attribution_bounds
    )
    joint = experiment_score.joint_coverage(
        valid_pairs, spec, skip=_ATTRIBUTION_METRIC_ALIASES.keys() | _RECOVERY_METRIC_ALIASES.keys()
    )
    missing = _missing_evidence(pairs_provided, score_result, joint, attribution_section, recovery_section)
    verdict, reasons = _decide_verdict(spec, score_result, guardrails, stop_conditions, missing, shadow_section)

    uncertainty = _build_uncertainty(
        score_result,
        attribution_section,
        recovery_section,
        shadow_section,
        guardrails,
        stop_conditions,
        missing,
        snapshot,
    )

    eligible_pairs = score_result["sample_sizes"]["scored"]
    measured_primary_pairs = score_result["primary_outcome"]["sample_size"]["pairs"]
    observed_guardrails = {g["metric"]: g["pairs"] for g in score_result["guardrails"] if g["observed"] is not None}

    referenced_snapshot_sidecars, present_snapshot_sidecars, missing_snapshot_sidecars = _snapshot_sidecar_summary(
        snapshot
    )
    snapshot_fingerprint = None if snapshot is None else (snapshot.get("sha256") or snapshot.get("db_sha256"))

    measured = {
        "spec": {"provided": True, "sha256": spec.spec_digest()},
        "matched_outcomes": {
            "provided": pairs_provided,
            "measured": pairs_provided and measured_primary_pairs > 0,
            "submitted_pairs": score_result["sample_sizes"]["submitted"],
            "eligible_pairs": eligible_pairs,
            "scored_pairs": measured_primary_pairs,
            "measured_primary_pairs": measured_primary_pairs,
            "observed_guardrails": observed_guardrails,
            "joint_pairs": joint["joint"],
            "joint_missing": joint["missing"],
            "immature_pairs": score_result["sample_sizes"]["immature"],
            "excluded_pairs": score_result["sample_sizes"]["excluded"],
            "primary_metric": spec.primary_outcome.metric,
            "task_mix": sorted(score_result["task_mix"].keys()),
            "sha256": pairs_digest,
        },
        "attribution": attribution_measured,
        "recovery": recovery_measured,
        "shadow": shadow_measured,
        "snapshot_db": {
            "provided": snapshot is not None,
            "measured": snapshot is not None and not missing_snapshot_sidecars,
            "window": None if snapshot is None else snapshot.get("window"),
            "db_sha256": None if snapshot is None else snapshot.get("db_sha256"),
            "sha256": snapshot_fingerprint,
            "referenced_sidecars": referenced_snapshot_sidecars,
            "present_sidecars": present_snapshot_sidecars,
            "missing_sidecars": len(missing_snapshot_sidecars),
        },
    }

    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "release": release,
        "experiment_id": spec.experiment_id,
        "description": spec.description,
        "spec_sha256": spec.spec_digest(),
        "mode": spec.mode,
        "experiment_enabled": spec.is_enabled,
        "routing_altered": False,
        "promoted": False,
        "baseline_revision": spec.baseline.to_dict(),
        "candidate_revision": spec.treatment.to_dict(),
        "rollback": spec.rollback.to_dict(),
        "verdict": verdict,
        "reasons": reasons,
        "measured": measured,
        "matched_outcomes": {
            "confidence": score_result["confidence"],
            "primary_outcome": score_result["primary_outcome"],
            "task_mix": score_result["task_mix"],
            "sample_sizes": {
                **score_result["sample_sizes"],
                "eligible": eligible_pairs,
                "measured_primary": measured_primary_pairs,
                "scored": measured_primary_pairs,
            },
            "immature": score_result["immature"],
            "excluded": score_result["excluded"],
        },
        "attribution": attribution_section,
        "recovery": recovery_section,
        "guardrails": guardrails,
        "stop_conditions": stop_conditions,
        "shadow": shadow_section,
        "snapshot": dict(snapshot) if snapshot is not None else None,
        "uncertainty": uncertainty,
        "interpretation": INTERPRETATION,
    }


def _artifact_label(artifact: Mapping[str, Any]) -> str:
    label = f"{artifact['name']}@{artifact['version']}"
    extras = [f"{k}={artifact[k]}" for k in ("ref", "sha256") if artifact.get(k)]
    return f"{label} ({', '.join(extras)})" if extras else label


def _fmt_num(value: float | int | None) -> str:
    if value is None:
        return UNKNOWN
    if isinstance(value, float):
        return f"{value:.4f}".rstrip("0").rstrip(".") or "0"
    return str(value)


def render_json(report: Mapping[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"


def render_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"experiment report: {report['experiment_id']}",
        f"release: {report['release'] or 'unspecified'}",
        f"spec sha256: {report['spec_sha256']}",
        f"mode: {report['mode']} (enabled={str(report['experiment_enabled']).lower()})",
        f"routing altered: {str(report['routing_altered']).lower()}",
        f"promoted: {str(report['promoted']).lower()}",
        f"baseline revision: {_artifact_label(report['baseline_revision'])}",
        f"candidate revision: {_artifact_label(report['candidate_revision'])}",
        f"rollback target: {_artifact_label(report['rollback']['target'])}",
        f"rollback procedure: {report['rollback']['procedure']}",
        f"verdict: {report['verdict']}",
        f"reasons: {', '.join(report['reasons']) if report['reasons'] else 'none'}",
        "",
        "measured:",
    ]
    for name in ("spec", "matched_outcomes", "attribution", "recovery", "shadow", "snapshot_db"):
        entry = report["measured"][name]
        state = "measured" if entry.get("measured", entry["provided"]) else ("provided-incomplete" if entry["provided"] else "not-provided")
        digest = entry.get("sha256") or "-"
        lines.append(f"  - {name}: {state} (sha256={digest})")

    primary = report["matched_outcomes"]["primary_outcome"]
    sizes = report["matched_outcomes"]["sample_sizes"]
    ci_text = (
        f"[{_fmt_num(primary['ci'][0])}, {_fmt_num(primary['ci'][1])}]"
        if primary["ci"] is not None
        else UNKNOWN
    )
    lines.extend(
        [
            "",
            "matched outcomes:",
            f"  metric: {primary['metric']} (direction={primary['direction']}, min_effect={_fmt_num(primary['minimum_effect'])})",
            f"  pairs: measured_primary={primary['sample_size']['pairs']} eligible={sizes.get('eligible', sizes['scored'])} submitted={sizes['submitted']} immature={sizes['immature']} excluded={sizes['excluded']} min_per_arm={sizes['min_units_per_arm']}",
            f"  effect: {_fmt_num(primary['effect'])} (95% CI {ci_text}, se={_fmt_num(primary['standard_error'])})",
        ]
    )

    lines.extend(["", "guardrails:"])
    for guard in report["guardrails"]:
        req = "required" if guard["required"] else "optional"
        conflict_tag = " [source-conflict]" if guard.get("conflict") else ""
        lines.append(
            f"  - {guard['metric']} [{guard['source']}] {guard['comparator']} {_fmt_num(guard['threshold'])}: "
            f"observed={_fmt_num(guard['observed'])} status={guard['status']} ({req}){conflict_tag}"
        )

    lines.extend(["", "stop conditions:"])
    if report["stop_conditions"]:
        for cond in report["stop_conditions"]:
            conflict_tag = " [source-conflict]" if cond.get("conflict") else ""
            lines.append(
                f"  - {cond['name']} ({cond['metric']} [{cond['source']}] {cond['comparator']} {_fmt_num(cond['threshold'])} -> {cond['action']}): "
                f"observed={_fmt_num(cond['observed'])} status={cond['status']}{conflict_tag}"
            )
    else:
        lines.append("  none")

    attr = report["attribution"]
    lines.extend(["", "attribution mistakes:"])
    if not attr["provided"]:
        lines.append("  not provided")
    else:
        for arm in ARMS:
            arm_data = attr.get(arm)
            if arm_data is None:
                lines.append(f"  {arm}: missing")
            else:
                fp = arm_data["false_passes"]
                ff = arm_data["false_failures"]
                ur = arm_data["unlabelled_runs"]
                us = arm_data["unlabelled_scenarios"]
                extra_parts = [
                    f"{field}={arm_data[field]}"
                    for field in ("unknown_audit_runs", "audit_gap_runs", "missing_result_runs")
                    if arm_data.get(field, 0) > 0
                ]
                extra_suffix = f" {' '.join(extra_parts)}" if extra_parts else ""
                lines.append(
                    f"  {arm}: false_passes={fp['numerator']}/{fp['denominator']} ({_fmt_num(fp['rate'])}) "
                    f"false_failures={ff['numerator']}/{ff['denominator']} ({_fmt_num(ff['rate'])}) "
                    f"unlabelled_runs={ur['numerator']}/{ur['denominator']} "
                    f"unlabelled_scenarios={us['numerator']}/{us['denominator']}{extra_suffix}"
                )
        if attr["comparison"] is not None:
            comp = attr["comparison"]
            lines.append(
                f"  delta: false_pass_rate={_fmt_num(comp['false_pass_rate_delta'])} "
                f"false_failure_rate={_fmt_num(comp['false_failure_rate_delta'])}"
            )

    rec = report["recovery"]
    lines.extend(["", "recovery costs:"])
    if not rec["provided"]:
        lines.append("  not provided")
    else:
        for arm in ARMS:
            arm_data = rec.get(arm)
            if arm_data is None or not arm_data.get("measured"):
                lines.append(f"  {arm}: missing")
            else:
                tot = arm_data["total"]
                lines.append(
                    f"  {arm}: unchanged={tot['unchanged_attempts']} recovered={tot['recovered']} "
                    f"unrecovered={tot['unrecovered']} recovery={_fmt_num(tot['recovery_seconds'])}s "
                    f"human_decisions={tot['human_decisions']} repeated_questions={tot['repeated_questions']} "
                    f"active={tot['active']} cancelled={tot['cancelled']}"
                )
        if rec["delta"] is not None:
            d = rec["delta"]
            lines.append(
                f"  delta: unchanged={d['unchanged_attempts']:+d} unrecovered={d['unrecovered']:+d} "
                f"recovery={_fmt_num(d['recovery_seconds'])}s human_decisions={d['human_decisions']:+d}"
            )

    shadow = report["shadow"]
    if shadow["provided"]:
        lines.extend(
            [
                "",
                "shadow comparisons:",
                f"  matched={shadow['matched']} excluded={shadow['excluded_count']} truncated={shadow['truncated_count']} "
                f"produced_delivery={shadow['produced_delivery_count']}",
                f"  prompt_bytes_delta_mean={_fmt_num(shadow['prompt_bytes_delta']['mean'])} "
                f"estimated_tokens_delta_mean={_fmt_num(shadow['estimated_tokens_delta']['mean'])} "
                f"new_obligations_missing={shadow['new_obligations_missing']['records']}",
            ]
        )

    if report["snapshot"] is not None:
        win = report["snapshot"]["window"]
        snap_measured = report["measured"]["snapshot_db"]
        snap_sha = report["snapshot"].get("sha256") or report["snapshot"]["db_sha256"]
        sidecar_text = ""
        if snap_measured.get("referenced_sidecars", 0) > 0:
            sidecar_text = (
                f" sidecars=present:{snap_measured['present_sidecars']}/"
                f"referenced:{snap_measured['referenced_sidecars']}"
                f" missing:{snap_measured['missing_sidecars']}"
            )
        lines.extend(
            [
                "",
                "snapshot context:",
                f"  sha256={snap_sha} db_sha256={report['snapshot']['db_sha256']} "
                f"window={win.get('since') or '*'}..{win.get('until') or '*'}{sidecar_text}",
            ]
        )

    lines.extend(["", "uncertainty:"])
    if report["uncertainty"]["items"]:
        for item in report["uncertainty"]["items"]:
            lines.append(f"  - {item}")
    else:
        lines.append("  none")

    lines.extend(["", f"interpretation: {report['interpretation']}"])
    return "\n".join(lines) + "\n"


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def experiments_command(argv: list[str]) -> int:
    parser = _Parser(prog="orch experiments", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    report_cmd = commands.add_parser("report", allow_abbrev=False)
    report_cmd.add_argument("--spec", type=Path, required=True)
    report_cmd.add_argument("--pairs", type=Path)
    report_cmd.add_argument("--attribution", type=Path)
    report_cmd.add_argument("--recovery", type=Path)
    report_cmd.add_argument("--shadow", type=Path)
    report_cmd.add_argument("--db", type=Path)
    report_cmd.add_argument("--since")
    report_cmd.add_argument("--until")
    report_cmd.add_argument("--release")
    report_cmd.add_argument("--out", type=Path)
    report_cmd.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if (args.since is not None or args.until is not None) and args.db is None:
        report_cmd.error("--since/--until require --db")

    inputs = [p for p in (args.spec, args.pairs, args.attribution, args.recovery, args.shadow, args.db) if p is not None]
    if args.out is not None and any(_same_file(args.out, inp) for inp in inputs):
        print(f"orch experiments report: --out {args.out} cannot be the same file as an input", file=sys.stderr)
        return 1

    try:
        spec = load_experiment_spec(args.spec)
        pairs = _load_records_file(args.pairs, "pairs", container_key="pairs") if args.pairs is not None else None
        attribution = _load_mapping_file(args.attribution, "attribution") if args.attribution is not None else None
        recovery = _load_mapping_file(args.recovery, "recovery") if args.recovery is not None else None
        shadow = _load_records_file(args.shadow, "shadow", container_key="records") if args.shadow is not None else None
        snapshot = (
            _load_snapshot_context(args.db, since=args.since, until=args.until) if args.db is not None else None
        )
        report = build_report(
            spec,
            pairs=pairs,
            attribution=attribution,
            recovery=recovery,
            shadow=shadow,
            snapshot=snapshot,
            release=args.release,
        )
        rendered = render_json(report) if args.json else render_text(report)
        if args.out is not None:
            _write_atomic(args.out, rendered)
        else:
            print(rendered, end="")
    except (ExperimentSpecError, ExperimentReportError, OSError) as exc:
        print(f"orch experiments report: {exc}", file=sys.stderr)
        return 1
    return 0
