from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sqlite3
import statistics
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import epoch, eval_corpus, eval_report, eval_route_outcomes, experiment_score, review_cohort, reviewer_pilot
from lib.experiment_spec import UNPINNED_VERSION_TOKENS
from lib.load import load_yaml
from lib.review_calibration import APPROVE, BLOCK
from scripts import route_trial_report as trial
from scripts.review_cohort import _calibration
from scripts.reviewer_pilot import _unique_keys

STAGES = {
    "no_fallback": "fallback",
    "verified_execution": "unverified-execution",
    "resolved_review": "unresolved-review",
    "independent_judgment": "missing-judgment",
    "mature_outcome": "immature-outcome",
}
EXCLUSIONS = (
    "missing-type", "missing-model-version", "missing-prompt-version", "sibling", "retry", "same-family",
    "role-mismatch", *STAGES.values(),
)
SHORTFALLS = (
    "wrong-head", "missing-revision", "future-evidence", "missing-judgment", "synthetic", "shadow-only",
)
_JUDGMENT_FIELDS = frozenset({"case_id", "family", "blinded", "verdict", "disposition", "material_miss"})
_JUDGMENT_META_FIELDS = frozenset({"judged_at", "reviewed_head", "input_sha256"})
_ROW_TIMESTAMPS = (*reviewer_pilot._ROW_TIMESTAMP_FIELDS, "shipped_at")
_POST_SHIP_TIMESTAMPS = (*reviewer_pilot._ROW_TIMESTAMP_FIELDS, "shipped_at", "settled_at")
_BLOCKING_REPORT_PREFIXES = (
    "material-miss:", "mature-escape:", "missing-evidence:", "mixed-version-unit:", "immature-follow-up:",
)
_BLOCKING_REPORT_REASONS = frozenset({"disjoint-evidence", "same-family-review"})
_ASSUMPTION_KEYS = frozenset({
    "discordance", "alpha", "power", "useful_gain", "precision",
    "capacity_per_day", "price_per_pair_usd", "window_days", "as_of", "min_probability",
    "sample_rate", "maturity_days", "budget_usd",
})
_UNKNOWN_TOKENS = frozenset({"", "unknown", "tbd", "none", "unspecified"})
_EVIDENCE_SHORTFALLS = (
    *SHORTFALLS, "missing-assignment", "unverified-execution", "unresolved-review", "immature-outcome",
)
_ELIGIBILITY_SHORTFALLS = frozenset({
    "role-mismatch", "missing-type", "out-of-scope", "same-family", "builder-not-eligible",
    "sibling", "retry", "fallback", "conflicting-assignment",
    "missing-model-version", "missing-prompt-version", "unpinned-assignment",
})
_DEFAULT_ALPHA = round(1.0 - experiment_score.CONFIDENCE, 10)
_DEFAULT_MIN_PROBABILITY = 0.5
_MAX_TARGET_SEARCH = 1_000_000


def _cohort_reason(reason: str, review: review_cohort._FirstReview, families: set) -> str:
    if reason == "type-not-eligible" and not review.subject.ticket_type:
        return "missing-type"
    if reason == "builder-not-eligible" and trial.model_family(review.subject.harness) in families:
        return "same-family"
    return {"sibling-allocation": "sibling", "conflicting-retry": "retry"}.get(reason, reason)


def _review_rows(rows: list[dict]) -> list[dict]:
    return [
        row for row in rows
        if row.get("first_review_verdict") is not None or row.get("first_decision") is not None
    ]


def _first_attempt(spec: trial.TrialSpec, rows: list[dict], excluded: Counter) -> list[dict]:
    scoped = [r for r in rows if trial._in_scope(spec, r)]
    if not scoped:
        if not rows:
            excluded["missing-assignment"] += 1
        elif not any(r.get("task_class", r.get("work_type")) for r in rows):
            excluded["missing-type"] += 1
        elif not any(r.get("role") == spec.role for r in rows):
            excluded["role-mismatch"] += 1
        else:
            excluded["out-of-scope"] += 1
        return []
    first, retries = [], set()
    for row in scoped:
        if not reviewer_pilot._is_first_attempt(row):
            retries.add(row.get("attempt", 1))
        else:
            first.append(row)
    excluded["retry"] += len(retries)
    return first


def _assignment(spec: trial.TrialSpec, work: str, rows: list[dict]) -> dict | str:
    routes = {name for r in rows if (name := reviewer_pilot._assigned_route(r)) is not None}
    if not routes:
        return "missing-assignment"
    if len(routes) != 1:
        return "conflicting-assignment"
    route = routes.pop()
    assigned = [r for r in rows if r.get("status") == "assigned"] or rows
    if not any(reviewer_pilot._assigned_route(r) is not None for r in assigned):
        assigned = rows
    try:
        intake = reviewer_pilot._intake(spec, work, route, assigned)
    except ValueError:
        return "conflicting-assignment"
    assert intake is not None
    for field in ("model_version", "prompt_version"):
        value = intake[field]
        if not value or not value.strip() or value.strip().lower() in UNPINNED_VERSION_TOKENS:
            return "missing-" + field.replace("_", "-")
    verdicts = {
        r.get("first_review_verdict") if r.get("first_review_verdict") is not None else r.get("first_decision")
        for r in _review_rows(rows)
    }
    if len(verdicts) > 1:
        return "retry"
    if trial._version(intake) not in {pin.comparison for pin in spec.routes}:
        return "unpinned-assignment"
    return intake


def _route_state(row: dict) -> str:
    raw = row.get("route")
    return raw.strip().lower() if isinstance(raw, str) else ""


def _missing_execution(row: dict) -> bool:
    return (
        eval_route_outcomes._invalid_execution_route(row)
        or row.get("executed") is False
        or bool(row.get("missing_execution"))
        or _route_state(row) == "missing-execution"
    )


def _is_fallback(row: dict, route: str) -> bool:
    executed = reviewer_pilot._executed_route(row)
    if eval_route_outcomes._invalid_execution_route(row):
        # A distinct alias can disprove a match, but cannot prove execution.
        executed = eval_route_outcomes._alias_label(row)
    return (
        row.get("fallback") is True
        or _route_state(row) == "fallback"
        or (executed is not None and executed != route)
    )


def _builder_issue(case: dict, review: review_cohort._FirstReview, rows: list[dict], families: set) -> str | None:
    builders = {trial.model_family(r["builder_family"]) for r in rows if "builder_family" in r}
    if builders & families or "cross-family-ineligible" in case["challengers"].values():
        return "same-family"
    expected = trial.model_family(review.subject.harness)
    if None in builders or builders - {expected}:
        return "builder-not-eligible"
    return None


def _verified(assignment: dict, rows: list[dict], primary: tuple[str, str] | None) -> bool:
    route = assignment["route"]
    if primary != (assignment["work_key"], route.partition("/")[0]):
        return False
    if any(_missing_execution(row) for row in rows):
        return False
    executions = [
        row for row in rows
        if reviewer_pilot._executed_route(row) is not None
        or row.get("first_review_verdict") is not None
        or row.get("first_decision") is not None
    ]
    if not executions or not all(reviewer_pilot._executed_route(row) == route for row in executions):
        return False
    for row in rows:
        for key in ("model_version", "prompt_version"):
            if key in row and (row[key] is not None or row in executions) and row[key] != assignment[key]:
                return False
    return True


def _post_ship_records(outcomes: dict) -> list[dict]:
    records = outcomes.get("post_ship", [])
    if isinstance(records, dict):
        records = records.get("records")
    if not isinstance(records, list):
        raise ValueError("expected post_ship records")
    return records


def _case_of(spec: trial.TrialSpec, row: dict) -> tuple[str, str, str]:
    assert spec.shadow is not None
    if not isinstance(row, dict) or not row.get("project") or "work_key" not in row:
        raise ValueError("expected an outcome keyed by project and work_key")
    project, work = trial._key(row)
    case_id = review_cohort._case_id(spec.shadow, f"{project}#{work}")
    supplied = row.get("case_id", case_id)
    if not isinstance(supplied, str):
        raise ValueError("expected an opaque case id")
    if supplied != case_id:
        raise ValueError("outcome case id does not match work key")
    return project, work, case_id


def _timestamp_issues(rows: list[dict], fields: tuple[str, ...], cutoff: float) -> tuple[bool, bool]:
    future = bad = False
    check_span = "started_at" in fields or "created_at" in fields
    for row in rows:
        for key in fields:
            if key in row and row[key] is not None:
                ts = epoch.cell(row[key])
                if ts is None:
                    bad = True
                elif ts > cutoff:
                    future = True
        if check_span:
            started = epoch.cell(row.get("started_at"))
            if started is None:
                started = epoch.cell(row.get("created_at"))
            finished = epoch.cell(row.get("finished_at"))
            if finished is None:
                finished = epoch.cell(row.get("completed_at"))
            if started is not None and finished is not None and finished < started:
                bad = True
            wall = row.get("wall_seconds")
            if wall is not None:
                if isinstance(wall, bool) or not isinstance(wall, (int, float)) or not math.isfinite(wall) or wall < 0:
                    bad = True
                elif started is not None and started + wall > cutoff:
                    future = True
    return future, bad


def _delivery_at(row: dict, cutoff: float) -> dict:
    shipped = epoch.cell(row.get("shipped_at"))
    if shipped is None:
        return {**row, "mature": False}
    elapsed = max(0.0, cutoff - shipped)
    observed = eval_route_outcomes._opt_non_negative_float(row.get("observed_seconds"), "observed_seconds")
    return {**row, "observed_seconds": elapsed if observed is None else min(observed, elapsed)}


def _min_judged_at(
    spec: trial.TrialSpec, boundary: float, rows: list[dict], *, cutoff: float | None = None,
) -> float:
    effective_cutoff = spec.cutoff if cutoff is None else min(spec.cutoff, cutoff)
    times = [boundary]
    for row in rows:
        for key in reviewer_pilot._ROW_TIMESTAMP_FIELDS:
            if key in row and row[key] is not None:
                ts = epoch.cell(row[key])
                if ts is not None and ts <= effective_cutoff:
                    times.append(ts)
        started = epoch.cell(row.get("started_at"))
        if started is None:
            started = epoch.cell(row.get("created_at"))
        wall = row.get("wall_seconds")
        if (started is not None and not isinstance(wall, bool)
                and isinstance(wall, (int, float)) and math.isfinite(wall) and wall >= 0):
            inferred = started + wall
            if inferred <= effective_cutoff:
                times.append(inferred)
    return max(times)


def _bucket_cases(
    spec: trial.TrialSpec, rows: list[dict], known_cases: set[str], synthetic_cases: set[str],
) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        project, _, case_id = _case_of(spec, row)
        if project != spec.project:
            continue
        if row.get("synthetic") or case_id not in known_cases:
            synthetic_cases.add(case_id)
            continue
        grouped[case_id].append(row)
    return grouped


def _open_ledger(spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, directory: Path) -> reviewer_pilot.PilotLedger:
    assert spec.shadow is not None
    fd = os.open(directory / "ledger.jsonl", os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        return reviewer_pilot.PilotLedger(stream, plan, spec.shadow.limits)


def _primary_verdict(row: dict) -> str | None:
    raw = row.get("first_review_verdict")
    if raw is None:
        raw = row.get("first_decision")
    try:
        verdict = eval_route_outcomes._norm_verdict(raw)
    except ValueError:
        return None
    return {None: None, "approve": APPROVE, "revise": BLOCK}[verdict]


def _reconcile(spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, reviews: dict, outcomes: dict,
               judgments: list[dict], *, cutoff: float | None = None) -> tuple[dict, dict]:
    if not isinstance(outcomes, dict) or not isinstance(outcomes.get("rows"), list):
        raise ValueError("expected route outcome rows")
    effective_cutoff = spec.cutoff if cutoff is None else min(spec.cutoff, cutoff)
    post_ship_records = [
        _delivery_at(r, effective_cutoff) if isinstance(r, dict) else r
        for r in _post_ship_records(outcomes)
        if not (isinstance(r, dict) and r.get("synthetic"))
        and not (isinstance(r, dict) and any(_timestamp_issues([r], _POST_SHIP_TIMESTAMPS, effective_cutoff)))
    ]
    _, delivery = reviewer_pilot._outcome_rows(
        spec, plan,
        {"rows": [], "post_ship": post_ship_records},
        {},
    )
    summary = plan.summary()
    excluded = Counter(dict.fromkeys(EXCLUSIONS, 0))
    rejected = {row["case_id"]: row["reason"] for row in summary["exclusions"]}
    cases = {row["case_id"]: row for row in summary["cases"]}
    review_by_case = {review_cohort._case_id(spec.shadow, key): review for key, review in reviews.items()}
    families = {route.family for route in spec.routes}
    by_work = defaultdict(list)
    for row in outcomes["rows"]:
        project, work, _ = _case_of(spec, row)
        row_future, row_bad = _timestamp_issues([row], _ROW_TIMESTAMPS, effective_cutoff)
        if project != spec.project or row_future or row_bad or row.get("synthetic"):
            continue
        by_work[work].append(_delivery_at(row, effective_cutoff) if row.get("post_ship_source") else row)

    intake, first, verified, first_verdicts = [], {}, set(), {}
    for key, review in reviews.items():
        if review.boundary.timestamp() > effective_cutoff:
            continue
        case = review_cohort._case_id(spec.shadow, key)
        if case in rejected:
            excluded[_cohort_reason(rejected[case], review, families)] += 1
            continue
        work = review.subject.ticket_id
        rows = _first_attempt(spec, by_work[work], excluded)
        if not rows:
            continue
        builder_issue = _builder_issue(cases[case], review, rows, families)
        if builder_issue is not None:
            excluded[builder_issue] += 1
            continue
        assignment = _assignment(spec, work, rows)
        if isinstance(assignment, str):
            excluded[assignment] += 1
            continue
        if len(_review_rows(rows)) > 1:
            excluded["retry"] += 1
            continue
        intake.append(assignment)
        first[work] = rows
        if _verified(assignment, rows, plan.primary_by_case.get(case)):
            verified.add(work)
            primary_verdict, _ = reviewer_pilot._first_review(rows, assignment["route"])
            if primary_verdict is not None:
                first_verdicts[work] = primary_verdict

    labels = []
    seen_cases: set[str] = set()
    for label in judgments:
        if not isinstance(label, dict) or not isinstance(label.get("case_id"), str):
            raise ValueError("expected a judgment keyed by opaque case id")
        case_id = label["case_id"]
        primary = plan.primary_by_case.get(case_id)
        judged_at = epoch.cell(label.get("judged_at"))
        if (label.get("synthetic") or label.get("blinded") is not True or label.get("family") != "xai"
                or ("judged_at" in label and label["judged_at"] is not None and judged_at is None)
                or (cutoff is not None and judged_at is None)
                or (judged_at is not None and judged_at > effective_cutoff)):
            continue
        if not primary or primary[0] not in first_verdicts:
            continue
        review = review_by_case.get(case_id)
        case = cases.get(case_id)
        if "reviewed_head" in label:
            rh = label["reviewed_head"]
            if not isinstance(rh, str) or not review or rh.strip() != review.head:
                continue
        if "input_sha256" in label:
            ih = label["input_sha256"]
            if not isinstance(ih, str) or not case or ih.strip() != case["input_sha256"]:
                continue
        if judged_at is not None and review is not None:
            if judged_at < _min_judged_at(spec, review.boundary.timestamp(), first[primary[0]], cutoff=effective_cutoff):
                continue
        if case_id in seen_cases:
            raise ValueError("duplicate judgment")
        seen_cases.add(case_id)
        if label.get("verdict") not in (APPROVE, BLOCK) or not isinstance(label.get("material_miss"), bool):
            raise ValueError("invalid judgment verdict or material miss")
        if "disposition" not in label:
            raise ValueError("inconsistent judgment disposition")
        reviewer_pilot._check_disposition(label, first_verdicts[primary[0]])
        labels.append({**label, "project": spec.project, "work_key": primary[0]})
    evidence = {
        "intake": intake, "judgments": labels, "post_ship": [r for r in delivery.values() if not r.get("synthetic")],
        "rows": [row for rows in first.values() for row in rows],
    }
    units, _, _ = trial._units(spec, evidence)
    funnel = {
        "candidates": len(reviews), "eligible_intake": len(cases), "independent_assignments": len(units),
        **dict.fromkeys(STAGES, 0),
    }
    eligible_works: set[str] = set()
    for unit in units:
        excluded["sibling"] += len(unit["work_keys"]) - 1
        passed = {
            "no_fallback": not unit["fell_back"],
            "verified_execution": unit["pinned"] and verified.issuperset(unit["work_keys"]),
            "resolved_review": unit["stages"]["first_review"],
            "independent_judgment": unit["stages"]["independent_judgment"],
            "mature_outcome": unit["stages"]["mature_delivery"],
        }
        if passed["no_fallback"] and passed["verified_execution"] and unit["cross_family"]:
            eligible_works.update(unit["work_keys"])
        for stage, reason in STAGES.items():
            if not passed[stage]:
                excluded[reason] += 1
                break
            funnel[stage] += 1
    return {"funnel": funnel, "exclusions": dict(sorted(excluded.items()))}, {
        "intake": [row for row in intake if row["work_key"] in eligible_works],
        "judgments": [row for row in labels if row["work_key"] in eligible_works],
        "post_ship": [row for row in evidence["post_ship"] if str(row.get("work_key", "")) in eligible_works],
        "rows": [row for work, rows in first.items() if work in eligible_works for row in rows],
    }


def reconcile(spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, reviews: dict, outcomes: dict,
              judgments: list[dict]) -> dict:
    return _reconcile(spec, plan, reviews, outcomes, judgments)[0]


def _winning_challengers(report: Mapping[str, Any], spec: trial.TrialSpec) -> list[trial.Route]:
    challengers = report.get("assigned", {}).get("challengers") or {}
    favorable = []
    for route in spec.tier("established"):
        diff = challengers.get(route.route)
        if not isinstance(diff, Mapping):
            continue
        ci, effect = diff.get("ci"), diff.get("effect")
        if ci and ci[0] > 0 and effect is not None and effect >= spec.minimum_gain:
            favorable.append((route, float(effect), float(ci[0])))
    favorable.sort(key=lambda item: (-item[1], -item[2], item[0].route))
    return [route for route, _, _ in favorable]


def decision(
    report: Mapping[str, Any], spec: trial.TrialSpec, *, coverage_reasons: Sequence[str] = (),
) -> dict[str, Any]:
    assigned = report["assigned"]
    comparisons = {
        route.route: assigned["routes"][route.route]
        for route in (spec.incumbent, *spec.tier("established"))
    }
    missing_cost = [f"missing-cost:{route}" for route, stats in comparisons.items() if not stats["cost_complete"]]
    measured = not missing_cost and all(stats["units"] for stats in comparisons.values())
    recommendation = report["recommendation"]
    reasons = list(report["reasons"])
    if recommendation != "rollback" and (coverage_reasons or missing_cost):
        recommendation = "withhold"
        reasons = list(dict.fromkeys([*reasons, *coverage_reasons, *missing_cost]))

    shadow = report.get("identical_case")
    identical_case = None
    if isinstance(shadow, Mapping):
        identical_case = {
            "kind": "identical-case",
            "verdict": shadow.get("verdict"),
            "reasons": list(shadow.get("reasons") or ()),
            "effect": shadow.get("effect"),
            "ci": shadow.get("ci"),
            "pairs": shadow.get("pairs", 0),
            "warrants": "primary-trial" if shadow.get("verdict") == "retain" else None,
            "supports_promotion": False,
            "changes_mix": False,
        }

    promotion_rehearsal = None
    if report["recommendation"] == "propose-mix":
        winners = _winning_challengers(report, spec)
        if winners:
            winner = winners[0]
            prior_incumbent = spec.incumbent
            swapped = tuple(
                replace(r, tier="incumbent") if r.route == winner.route
                else replace(r, tier="established") if r.route == prior_incumbent.route
                else r
                for r in spec.routes
            )
            rehearsal_spec = replace(spec, routes=swapped)
            winner_names = {r.route for r in winners}
            established = [
                r for r in rehearsal_spec.tier("established")
                if r.route == prior_incumbent.route or r.route in winner_names
            ]
            pinned_units = [u for u in report.get("units", ()) if u.get("pinned")]
            observed_builders = [f for u in pinned_units for f in u.get("builder_families", ())]
            simulation = trial.simulate_mix(rehearsal_spec, established, observed_builders)
            infeasible_reasons: list[str] = []
            if simulation["realized"].get("unassigned", 0.0) > 0 or sum(simulation["routes"].values()) < simulation["units"]:
                infeasible_reasons.append("unassigned-units")
            if simulation["cross_family_violations"] > 0:
                infeasible_reasons.append("cross-family-violation")
            infeasible_reasons.extend(f"drift-exceeds:{tier}" for tier in simulation["drift_exceeds"])
            promotion_rehearsal = {
                "counterfactual": recommendation != "propose-mix",
                "proposed_incumbent": winner.route,
                "prior_incumbent": prior_incumbent.route,
                "rollback": {
                    **spec.rollback,
                    "route": prior_incumbent.route,
                    "comparison": prior_incumbent.comparison,
                },
                "planned": simulation["planned"],
                "realized": simulation["realized"],
                "drift": simulation["drift"],
                "drift_exceeds": simulation["drift_exceeds"],
                "fallback": simulation["fallback"],
                "routes": simulation["routes"],
                "cross_family_violations": simulation["cross_family_violations"],
                "units": simulation["units"],
                "builder_families": sorted(set(observed_builders)),
                "feasible": not infeasible_reasons,
                "infeasible_reasons": infeasible_reasons,
                "applied": False,
            }

    return {
        "recommendation": recommendation,
        "reasons": reasons,
        "economic_readiness": "measured" if measured else "unknown",
        "assigned": assigned,
        "identical_case": identical_case,
        "promotion_rehearsal": promotion_rehearsal,
        "applied": False,
    }


def _shadow_pairs(
    spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, private: Path, outcomes: dict,
) -> list[dict]:
    pinned = json.loads(plan.canonical)
    shadow = spec.shadow
    assert shadow is not None
    ledger = _open_ledger(spec, plan, private)
    if ledger.stopped:
        raise ValueError("pilot stopped after safety breach")
    if not ledger.recorded:
        return []
    clean_rows = [
        row for row in outcomes.get("rows", ())
        if isinstance(row, dict)
        and not row.get("synthetic")
        and not any(_timestamp_issues([row], _ROW_TIMESTAMPS, spec.cutoff))
    ]
    by_case, _ = reviewer_pilot._outcome_rows(spec, plan, {"rows": clean_rows, "post_ship": []}, {})
    routes = {route.route.split("/")[0]: route.route for route in spec.routes}
    families = {route.family for route in spec.routes}
    pairs: list[dict] = []
    for case in pinned["cases"]:
        case_id = case["case_id"]
        if case_id not in ledger.recorded or case_id not in plan.primary_by_case:
            continue
        if "cross-family-ineligible" in case.get("challengers", {}).values():
            continue
        _, harness = plan.primary_by_case[case_id]
        if ledger.recorded[case_id].get("synthetic"):
            continue
        if not _check_ledger_record(spec, case, ledger, harness, routes, set())[0]:
            continue
        route = routes[harness]
        rows = [row for row in by_case[case_id] if reviewer_pilot._is_first_attempt(row)]
        if not rows:
            continue
        builders = {trial.model_family(row["builder_family"]) for row in rows if "builder_family" in row}
        if builders & families or builders - {"google"}:
            continue
        if any(bool(row.get("fallback")) or _missing_execution(row) or _is_fallback(row, route) for row in rows):
            continue
        verdicts = _review_rows(rows)
        if len(verdicts) != 1 or reviewer_pilot._executed_route(verdicts[0]) != route:
            continue
        primary, cost = reviewer_pilot._first_review(rows, route)
        if primary:
            pairs.append(reviewer_pilot._pair(spec, case, ledger, primary, cost, routes))
    return pairs


def _trial_report(
    spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, evidence: dict,
    outcomes: dict, private: Path | None,
) -> dict:
    report_evidence = (
        {**evidence, "shadow_pairs": _shadow_pairs(spec, plan, private, outcomes)}
        if private is not None else evidence
    )
    return trial.build(reviewer_pilot._report_spec(spec), report_evidence)


def _check_ledger_record(
    spec: trial.TrialSpec, case: dict, ledger: reviewer_pilot.PilotLedger, primary_harness: str,
    routes: dict[str, str], issues: set[str], *, cutoff: float | None = None,
) -> tuple[bool, bool]:
    effective_cutoff = spec.cutoff if cutoff is None else min(spec.cutoff, cutoff)
    case_id = case["case_id"]
    reserved = epoch.cell(ledger.reserved_at.get(case_id))
    record = ledger.recorded.get(case_id)
    if record is None:
        future = reserved is not None and reserved > effective_cutoff
        if case.get("action") == "would-run":
            issues.add("missing-revision")
            return False, future
        return not future, future
    as_of = epoch.cell(record.get("as_of"))
    secondary = "claude" if primary_harness == "codex" else "codex"
    future = (as_of is not None and as_of > effective_cutoff) or (reserved is not None and reserved > effective_cutoff)
    ledger_ok = not future
    if as_of is None:
        issues.add("missing-revision")
        ledger_ok = False
    rec_sha = record.get("input_sha256")
    if not isinstance(rec_sha, str) or not rec_sha.strip():
        issues.add("missing-revision")
        ledger_ok = False
    elif (rec_sha != case["input_sha256"] or record.get("harness") != secondary
          or f"{secondary}/{record.get('model_id')}" != routes[secondary]):
        issues.add("wrong-head")
        ledger_ok = False
    return ledger_ok, future


def _check_review_revision(
    first_rows: list[dict], ship_rows: list[dict], expected_head: str, synthetic: bool, issues: set[str],
) -> list[dict]:
    review_rows = _review_rows(first_rows)
    for row in (*first_rows, *ship_rows):
        if "reviewed_head" in row and row["reviewed_head"] is not None:
            raw_head = row["reviewed_head"]
            if not isinstance(raw_head, str) or not raw_head.strip():
                issues.add("missing-revision")
            elif raw_head.strip() != expected_head:
                issues.add("wrong-head")
    if not review_rows:
        if not synthetic:
            issues.add("missing-revision")
    elif len(review_rows) > 1:
        if "wrong-head" not in issues:
            issues.add("missing-revision")
    else:
        actual_head = review_rows[0].get("reviewed_head")
        if not isinstance(actual_head, str) or not actual_head.strip():
            issues.add("missing-revision")
    return review_rows


def _exportable_primary(
    review_rows: list[dict], ship_rows: list[dict], route: str, ledger_ok: bool, issues: set[str],
    *, verified: bool,
) -> str | None:
    if not ledger_ok or (issues - {"shadow-only"}):
        return None
    if len(review_rows) != 1 or len(ship_rows) > 1:
        return None
    review = review_rows[0]
    if not verified and (
        reviewer_pilot._executed_route(review) != route or _missing_execution(review) or _is_fallback(review, route)
    ):
        return None
    return _primary_verdict(review)


def _check_judgment(
    spec: trial.TrialSpec, label_rows: list[dict], review_rows: list[dict], first_rows: list[dict],
    primary: str | None, expected_head: str, expected_input_sha256: str, review_boundary: float,
    synthetic: bool, issues: set[str], *, cutoff: float | None = None,
) -> dict | None:
    effective_cutoff = spec.cutoff if cutoff is None else min(spec.cutoff, cutoff)
    if _timestamp_issues(label_rows, ("judged_at",), effective_cutoff)[0]:
        issues.add("future-evidence")
        return None
    if len(label_rows) != 1:
        if not (synthetic and not label_rows):
            issues.add("missing-judgment")
        return None
    label = label_rows[0]
    keys = set(label)
    valid_body = (
        _JUDGMENT_FIELDS <= keys <= (_JUDGMENT_FIELDS | _JUDGMENT_META_FIELDS)
        and label.get("blinded") is True
        and label.get("family") == "xai"
        and label.get("verdict") in (APPROVE, BLOCK)
        and isinstance(label.get("material_miss"), bool)
    )
    judged_at = epoch.cell(label.get("judged_at")) if "judged_at" in label else None
    if not valid_body or judged_at is None:
        issues.add("missing-judgment")
        return None
    has_head = "reviewed_head" in label
    has_input = "input_sha256" in label
    if not has_head and not has_input:
        issues.add("missing-revision")
        return None
    if has_head:
        raw_head = label["reviewed_head"]
        if not isinstance(raw_head, str) or not raw_head.strip():
            issues.add("missing-revision")
            return None
        if raw_head.strip() != expected_head:
            issues.add("wrong-head")
            return None
    if has_input:
        raw_input = label["input_sha256"]
        if not isinstance(raw_input, str) or not raw_input.strip():
            issues.add("missing-revision")
            return None
        if raw_input.strip() != expected_input_sha256:
            issues.add("wrong-head")
            return None
    if judged_at < _min_judged_at(spec, review_boundary, first_rows, cutoff=effective_cutoff):
        issues.add("missing-judgment")
        return None
    check_primary = primary or (_primary_verdict(review_rows[0]) if len(review_rows) == 1 else None)
    if check_primary is None:
        return None
    try:
        reviewer_pilot._check_disposition(label, check_primary)
    except ValueError:
        issues.add("missing-judgment")
        return None
    return {k: label[k] for k in _JUDGMENT_FIELDS} if primary is not None else None


def coverage(
    spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, reviews: dict, outcomes: dict,
    judgments: list[dict], *, private: Path | None = None, cutoff: float | None = None,
) -> tuple[dict, str, list[str]]:
    assert spec.shadow is not None
    if not isinstance(outcomes, dict) or not isinstance(outcomes.get("rows"), list):
        raise ValueError("expected route outcome rows")
    effective_cutoff = spec.cutoff if cutoff is None else min(spec.cutoff, cutoff)
    pinned = json.loads(plan.canonical)
    routes = {r.route.split("/")[0]: r.route for r in spec.routes}
    families = {route.family for route in spec.routes}
    review_by_case = {review_cohort._case_id(spec.shadow, work): review for work, review in reviews.items()}
    known_cases = set(review_by_case)

    synthetic_cases: set[str] = set()
    all_rows_by_case = _bucket_cases(spec, outcomes["rows"], known_cases, synthetic_cases)
    rows_by_case = {
        case_id: [row for row in rows if trial._in_scope(spec, row)]
        for case_id, rows in all_rows_by_case.items()
    }
    post_ship_by_case = _bucket_cases(spec, _post_ship_records(outcomes), known_cases, synthetic_cases)
    judgments_by_case: dict[str, list[dict]] = defaultdict(list)
    for label in judgments:
        if not isinstance(label, dict) or not isinstance(label.get("case_id"), str):
            raise ValueError("expected a judgment keyed by opaque case id")
        case_id = label["case_id"]
        if label.get("synthetic") or case_id not in known_cases:
            synthetic_cases.add(case_id)
            continue
        judgments_by_case[case_id].append(label)

    scratch = Path(tempfile.mkdtemp(prefix="pilot-preflight-"))
    os.chmod(scratch, 0o700)
    try:
        pilot_dir = private
        if pilot_dir is None:
            pilot_dir = scratch / "pilot"
            plan.pin(pilot_dir)
        ledger = _open_ledger(spec, plan, pilot_dir)
        for case_id, record in ledger.recorded.items():
            if record.get("synthetic"):
                synthetic_cases.add(case_id)

        shortfalls = Counter(dict.fromkeys(SHORTFALLS, 0))
        shortfalls["synthetic"] = len(synthetic_cases)
        case_failed: dict[str, set[str]] = {}
        export_rows: list[dict] = []
        export_post_ship: list[dict] = []
        export_judgments: list[dict] = []

        for case in pinned["cases"]:
            case_id = case["case_id"]
            issues: set[str] = set()
            is_synthetic = case_id in synthetic_cases
            if is_synthetic:
                issues.add("synthetic")
            primary_info = plan.primary_by_case.get(case_id)
            review = review_by_case.get(case_id)
            if primary_info is None or review is None or not review.head:
                issues.add("missing-revision")
                case_failed[case_id] = issues
                shortfalls["missing-revision"] += 1
                continue
            work, primary_harness = primary_info
            route = routes[primary_harness]
            rows = rows_by_case.get(case_id, [])
            all_rows = all_rows_by_case.get(case_id, [])
            ship_rows = post_ship_by_case[case_id]
            label_rows = judgments_by_case[case_id]
            if is_synthetic and not rows and not ship_rows and not label_rows:
                case_failed[case_id] = issues
                continue
            if not rows and all_rows and not is_synthetic:
                all_future, _ = _timestamp_issues(all_rows, _ROW_TIMESTAMPS, effective_cutoff)
                label_future, _ = _timestamp_issues(label_rows, ("judged_at",), effective_cutoff)
                if review.boundary.timestamp() > effective_cutoff or all_future or label_future:
                    issues.add("future-evidence")
                if not any(r.get("task_class", r.get("work_type")) for r in all_rows):
                    issues.add("missing-type")
                elif not any(r.get("role") == spec.role for r in all_rows):
                    issues.add("role-mismatch")
                else:
                    issues.add("out-of-scope")
                for issue in issues:
                    shortfalls[issue] += 1
                case_failed[case_id] = issues
                continue

            row_future, row_bad = _timestamp_issues(rows, _ROW_TIMESTAMPS, effective_cutoff)
            ship_future, ship_bad = _timestamp_issues(ship_rows, _POST_SHIP_TIMESTAMPS, effective_cutoff)
            ledger_ok, ledger_future = _check_ledger_record(
                spec, case, ledger, primary_harness, routes, issues, cutoff=effective_cutoff,
            )
            if review.boundary.timestamp() > effective_cutoff or row_future or ship_future or ledger_future:
                issues.add("future-evidence")
            if row_bad or ship_bad:
                issues.add("missing-revision")

            first_rows = [r for r in rows if reviewer_pilot._is_first_attempt(r)]
            review_rows = _check_review_revision(first_rows, ship_rows, review.head, is_synthetic, issues)
            has_assignment = any(reviewer_pilot._assigned_route(r) is not None for r in first_rows)
            if not has_assignment and (case_id in ledger.recorded or bool(review_rows)) and not is_synthetic:
                issues.add("shadow-only")

            builder_issue = _builder_issue(case, review, first_rows, families)
            if builder_issue is not None:
                issues.add(builder_issue)
            if has_assignment:
                assignment = _assignment(spec, work, first_rows)
                if isinstance(assignment, str):
                    if not is_synthetic:
                        issues.add(assignment)
                elif assignment["route"] != route:
                    issues.add("conflicting-assignment")
                elif any(_is_fallback(r, route) for r in first_rows):
                    issues.add("fallback")
                elif not _verified(assignment, first_rows, primary_info):
                    issues.add("unverified-execution")

            primary = _exportable_primary(review_rows, ship_rows, route, ledger_ok, issues, verified=has_assignment)
            if primary is not None:
                export_rows.extend(_delivery_at(r, effective_cutoff) if r.get("post_ship_source") else r for r in first_rows)
                export_post_ship.extend(_delivery_at(r, effective_cutoff) for r in ship_rows)

            clean_label = _check_judgment(
                spec, label_rows, review_rows, first_rows, primary,
                review.head, case["input_sha256"], review.boundary.timestamp(), is_synthetic, issues,
                cutoff=effective_cutoff,
            )
            if clean_label is not None:
                export_judgments.append(clean_label)

            for issue in issues:
                if issue != "synthetic":
                    shortfalls[issue] += 1
            case_failed[case_id] = issues

        export_dir = scratch / "export"
        export_summary = reviewer_pilot.export(
            spec, plan=plan, directory=pilot_dir,
            outcomes={"rows": export_rows, "post_ship": export_post_ship},
            judgments=export_judgments, output=export_dir,
        )
        exported_spec = json.loads((export_dir / "spec.json").read_bytes())
        exported_evidence = json.loads((export_dir / "evidence.json").read_bytes())
        export_report = trial.build(exported_spec, exported_evidence)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    sibling_count = sum(max(0, len(u["work_keys"]) - 1) for u in export_report["units"])
    if sibling_count:
        shortfalls["sibling"] += sibling_count
    for unit in export_report["units"]:
        if unit["fell_back"]:
            shortfalls["fallback"] += 1
        if not unit["cross_family"]:
            shortfalls["same-family"] += 1

    complete_units = [
        u for u in export_report["units"]
        if u["pinned"] and u["cross_family"] and not u["fell_back"] and all(u["stages"].values())
    ]
    work_to_case = {wk: cid for cid, (wk, _) in plan.primary_by_case.items()}
    complete = sum(
        bool(u["work_keys"])
        and all(wk in work_to_case and not case_failed.get(work_to_case[wk]) for wk in u["work_keys"])
        for u in complete_units
    )
    required = len(pinned["cases"])
    shortfall_keys = set(SHORTFALLS) | {k for k, v in shortfalls.items() if v > 0}
    shortfalls_dict = {key: shortfalls[key] for key in sorted(shortfall_keys)}

    ordered_shortfalls = [*SHORTFALLS, *sorted(shortfall_keys - set(SHORTFALLS))]
    reasons = [key for key in ordered_shortfalls if shortfalls_dict[key] > 0]
    if required == 0:
        reasons.append("no-eligible-cases")
    for reason in export_report["reasons"]:
        if (reason in _BLOCKING_REPORT_REASONS or reason.startswith(_BLOCKING_REPORT_PREFIXES)) and reason not in reasons:
            reasons.append(reason)
    if (complete < required or len(complete_units) < required) and not reasons:
        reasons.append("incomplete-coverage")
    readiness = "ready" if not reasons else "withhold"

    return {
        "required": required,
        "complete": complete,
        "shortfalls": shortfalls_dict,
        "production_comparisons": len(complete_units),
        "export": {k: export_summary[k] for k in ("coverage", "intake", "shadow_pairs", "excluded")},
        "report": {k: export_report[k] for k in ("recommendation", "reasons", "rehearsal", "identical_case", "applied")},
    }, readiness, reasons


def _finite_number(
    value: object, name: str, *, allow_zero: bool = False, upper: float | None = None, upper_inclusive: bool = True,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"feasibility assumption {name} must be a finite number")
    num = float(value)
    if num < 0.0 or (not allow_zero and num == 0.0):
        bound = ">= 0" if allow_zero else "> 0"
        raise ValueError(f"feasibility assumption {name} must be {bound}")
    if upper is not None and (num > upper if upper_inclusive else num >= upper):
        op = "<=" if upper_inclusive else "<"
        raise ValueError(f"feasibility assumption {name} must be {op} {upper}")
    return num


def _as_of_epoch(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc).timestamp()
    ts = epoch.cell(value)
    if ts is None:
        raise ValueError("as_of must be an ISO date/timestamp or finite epoch seconds")
    return ts


def _resolve_as_of(as_of: object, assumptions: Mapping[str, Any], *, default: object = None) -> float | None:
    explicit = _as_of_epoch(as_of)
    from_assumptions = _as_of_epoch(assumptions.get("as_of"))
    if (explicit is not None and from_assumptions is not None
            and not math.isclose(explicit, from_assumptions, rel_tol=0.0, abs_tol=1e-6)):
        raise ValueError("as_of disagrees with assumptions as_of")
    chosen = explicit if explicit is not None else from_assumptions
    return chosen if chosen is not None else _as_of_epoch(default)


def _mcnemar_critical(k: int, tail: float) -> int:
    log_k = math.lgamma(k + 1)
    log_half = -k * math.log(2.0)
    hi = k if k <= 200 else min(k, math.ceil(k * 0.5 + 6.0 * math.sqrt(k)))
    cum = 0.0
    crit = k + 1
    for g in range(hi, k // 2, -1):
        p = math.exp(log_k - math.lgamma(g + 1) - math.lgamma(k - g + 1) + log_half)
        if cum + p <= tail:
            cum += p
            crit = g
        else:
            break
    return crit


def _mcnemar_power(n: int, discordance: float, q: float, alpha: float, cache: dict[int, float]) -> float:
    tail = alpha / 2.0

    def cond(k: int) -> float:
        if k in cache:
            return cache[k]
        crit = _mcnemar_critical(k, tail)
        if crit > k:
            val = 0.0
        elif q >= 1.0:
            val = 1.0
        else:
            log_k = math.lgamma(k + 1)
            log_q = math.log(q)
            log_1_q = math.log1p(-q)
            sd_g = math.sqrt(k * q * (1.0 - q))
            lo_g = max(crit, math.floor(k * q - 10.0 * sd_g))
            hi_g = min(k, math.ceil(k * q + 10.0 * sd_g))
            val = sum(
                math.exp(log_k - math.lgamma(g + 1) - math.lgamma(k - g + 1) + g * log_q + (k - g) * log_1_q)
                for g in range(lo_g, hi_g + 1)
            )
        cache[k] = val
        return val

    if discordance >= 1.0:
        return cond(n)
    mu = n * discordance
    sd = math.sqrt(n * discordance * (1.0 - discordance))
    lo_k = max(1, math.floor(mu - 10.0 * sd))
    hi_k = min(n, math.ceil(mu + 10.0 * sd))
    log_n = math.lgamma(n + 1)
    log_d = math.log(discordance)
    log_1_d = math.log1p(-discordance)
    total = 0.0
    for k in range(lo_k, hi_k + 1):
        pk = math.exp(log_n - math.lgamma(k + 1) - math.lgamma(n - k + 1) + k * log_d + (n - k) * log_1_d)
        if pk > 0.0:
            total += pk * cond(k)
    return total


def _power_target(gain: float, discordance: float, alpha: float, power: float) -> int:
    q = (discordance + gain) / (2.0 * discordance)
    cache: dict[int, float] = {}
    nd = statistics.NormalDist()
    z_a = nd.inv_cdf(1.0 - alpha / 2.0)
    z_b = nd.inv_cdf(power)
    est = max(2, math.ceil(((z_a * math.sqrt(discordance) + z_b * math.sqrt(max(1e-12, discordance - gain * gain))) / gain) ** 2))
    hi = min(_MAX_TARGET_SEARCH, est)
    while _mcnemar_power(hi, discordance, q, alpha, cache) < power:
        if hi >= _MAX_TARGET_SEARCH:
            raise ValueError("power target exceeds search bound")
        hi = min(_MAX_TARGET_SEARCH, max(hi + 1, int(hi * 1.5)))
    lo = 2
    while lo < hi:
        mid = (lo + hi) // 2
        if _mcnemar_power(mid, discordance, q, alpha, cache) >= power:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _expected_ci_width(n: int, discordance: float, gain: float, alpha: float) -> float:
    if n < 2:
        return 2.0
    conf = 1.0 - alpha
    ed = n * discordance
    k0 = math.floor(ed)
    k1 = min(n, math.ceil(ed))
    wk = ed - k0
    q = (discordance + gain) / (2.0 * discordance)

    def at_k(k: int) -> float:
        rl, rh = experiment_score._clopper_pearson(k, n, conf)
        if k == 0:
            return 2.0 * rh
        eg = k * q
        g0 = math.floor(eg)
        g1 = min(k, math.ceil(eg))
        wg = eg - g0

        def width_for(g: int) -> float:
            sl, sh = experiment_score._clopper_pearson(g, k, conf)
            low = (2.0 * sl - 1.0) * (rh if sl < 0.5 else rl)
            high = (2.0 * sh - 1.0) * (rh if sh > 0.5 else rl)
            return high - low

        w0 = width_for(g0)
        return w0 if g0 == g1 else (1.0 - wg) * w0 + wg * width_for(g1)

    w0 = at_k(k0)
    return w0 if k0 == k1 else (1.0 - wk) * w0 + wk * at_k(k1)


def _precision_target(gain: float, discordance: float, alpha: float, precision: float) -> int:
    if precision >= 2.0:
        return 2
    z_a = statistics.NormalDist().inv_cdf(1.0 - alpha / 2.0)
    est = max(2, math.ceil((2.0 * z_a / precision) ** 2 * discordance))
    hi = min(_MAX_TARGET_SEARCH, est)
    while _expected_ci_width(hi, discordance, gain, alpha) > precision:
        if hi >= _MAX_TARGET_SEARCH:
            raise ValueError("precision target exceeds search bound")
        hi = min(_MAX_TARGET_SEARCH, max(hi + 1, int(hi * 1.5)))
    lo = 2
    while lo < hi:
        mid = (lo + hi) // 2
        if _expected_ci_width(mid, discordance, gain, alpha) <= precision:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _poisson_tail(lam: float, target: int) -> float:
    if target <= 0:
        return 1.0
    if lam <= 0.0:
        return 0.0
    if target > lam:
        log_p = target * math.log(lam) - lam - math.lgamma(target + 1)
        if log_p < -745.0:
            return 0.0
        term = math.exp(log_p)
        total = term
        k = target
        while term > total * 1e-15:
            k += 1
            term *= lam / k
            total += term
        return min(1.0, max(0.0, total))
    start = target - 1
    log_p = start * math.log(lam) - lam - math.lgamma(start + 1)
    if log_p < -745.0:
        return 1.0
    term = math.exp(log_p)
    lower = term
    k = start
    while k > 0 and term > lower * 1e-15:
        term *= k / lam
        lower += term
        k -= 1
    return min(1.0, max(0.0, 1.0 - lower))


def _check_pinned_assumptions(spec: trial.TrialSpec, assumptions: Mapping[str, Any]) -> None:
    extra = sorted(set(assumptions) - _ASSUMPTION_KEYS)
    if extra:
        raise ValueError(f"unsupported or scope-expanding feasibility assumptions: {', '.join(extra)}")
    pinned_checks = (
        ("sample_rate", spec.shadow.sample_rule.sample_rate if spec.shadow else None),
        ("maturity_days", spec.maturity_days),
        ("budget_usd", spec.shadow.limits.max_budget_usd if spec.shadow else None),
    )
    for key, pinned in pinned_checks:
        if key in assumptions:
            supplied = _finite_number(assumptions[key], key, allow_zero=True)
            if pinned is None or not math.isclose(supplied, float(pinned), rel_tol=0.0, abs_tol=1e-12):
                raise ValueError(f"feasibility assumption {key} must match pinned spec")


def _coverage_evidence_gaps(cov: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(cov, Mapping):
        return ["missing-evidence:coverage"]
    required, complete, shortfalls = cov.get("required"), cov.get("complete"), cov.get("shortfalls")
    if (isinstance(required, bool) or not isinstance(required, int) or required < 0
            or isinstance(complete, bool) or not isinstance(complete, int) or complete < 0
            or not isinstance(shortfalls, Mapping)):
        return ["missing-evidence:coverage"]
    gaps = [f"missing-evidence:{key}" for key in _EVIDENCE_SHORTFALLS if shortfalls.get(key, 0) > 0]
    eligibility_excluded = sum(
        count for key, count in shortfalls.items()
        if key in _ELIGIBILITY_SHORTFALLS and isinstance(count, int) and not isinstance(count, bool) and count > 0
    )
    if required > eligibility_excluded:
        report_reasons = (cov.get("report") or {}).get("reasons") or () if isinstance(cov.get("report"), Mapping) else ()
        for reason in report_reasons:
            if isinstance(reason, str) and reason.startswith("immature-follow-up:"):
                if "missing-evidence:immature-follow-up" not in gaps:
                    gaps.append("missing-evidence:immature-follow-up")
            elif isinstance(reason, str) and reason.startswith("missing-evidence:") and reason not in gaps:
                gaps.append(reason)
    if complete + eligibility_excluded < required and not gaps:
        gaps.append("missing-evidence:incomplete-coverage")
    return gaps


def _resolve_assumption(
    assumptions: Mapping[str, Any], key: str, unknown: list[str], *, default: object = None,
    allow_zero: bool = False, upper: float | None = None, upper_inclusive: bool = True,
) -> float | None:
    raw = assumptions[key] if key in assumptions else default
    if raw is None or (key == "useful_gain" and key not in assumptions and raw == 0):
        unknown.append(f"missing-assumption:{key}")
        return None
    return _finite_number(raw, key, allow_zero=allow_zero, upper=upper, upper_inclusive=upper_inclusive)


def feasibility(
    spec: trial.TrialSpec,
    assumptions: Mapping[str, Any],
    reconciliation: Mapping[str, Any] | None,
    cov: Mapping[str, Any] | None,
    as_of: object,
    *,
    window_days: float | None = None,
    evidence_gaps: Sequence[str] = (),
) -> dict[str, Any]:
    if not isinstance(assumptions, Mapping):
        raise ValueError("expected a feasibility assumptions mapping")
    _check_pinned_assumptions(spec, assumptions)

    scope = {"project": spec.project, "role": spec.role, "risk": spec.risk, "work_type": spec.work_type}
    unknown: list[str] = []

    useful_gain = _resolve_assumption(assumptions, "useful_gain", unknown, default=spec.minimum_gain, upper=1.0)
    precision = _resolve_assumption(assumptions, "precision", unknown, default=spec.max_interval_width, upper=2.0)
    discordance = _resolve_assumption(assumptions, "discordance", unknown, upper=1.0)
    alpha = _resolve_assumption(assumptions, "alpha", unknown, default=_DEFAULT_ALPHA, upper=1.0, upper_inclusive=False)
    power = _resolve_assumption(assumptions, "power", unknown, upper=1.0, upper_inclusive=False)
    if useful_gain is not None and discordance is not None and useful_gain > discordance:
        raise ValueError("useful_gain cannot exceed discordance")
    capacity_per_day = _resolve_assumption(assumptions, "capacity_per_day", unknown, allow_zero=True)
    min_probability = _finite_number(
        assumptions.get("min_probability", _DEFAULT_MIN_PROBABILITY),
        "min_probability", upper=1.0, upper_inclusive=False,
    )

    sample_rate = spec.shadow.sample_rule.sample_rate if spec.shadow is not None else None
    budget_usd = spec.shadow.limits.max_budget_usd if spec.shadow is not None else None
    max_units = spec.shadow.limits.max_units if spec.shadow is not None else None
    max_shadow_samples = spec.shadow.limits.max_shadow_samples if spec.shadow is not None else None
    max_duration_days = spec.shadow.limits.max_duration_days if spec.shadow is not None else None
    if sample_rate is None:
        unknown.append("missing-assumption:sample_rate")
    if budget_usd is None:
        unknown.append("missing-assumption:budget_usd")

    raw_price = assumptions.get("price_per_pair_usd")
    price_per_pair_usd: float | None = None
    if raw_price is None or (isinstance(raw_price, str) and raw_price.strip().lower() in _UNKNOWN_TOKENS):
        unknown.append("unknown-price")
    else:
        price_per_pair_usd = _finite_number(raw_price, "price_per_pair_usd", allow_zero=True)

    as_of_ts = _resolve_as_of(as_of, assumptions)
    if as_of_ts is None:
        unknown.append("missing-assumption:as_of")

    assumption_window = assumptions.get("window_days")
    resolved_window: float | None = None
    if window_days is not None:
        resolved_window = _finite_number(window_days, "window_days")
        if assumption_window is not None:
            supplied_window = _finite_number(assumption_window, "window_days")
            if not math.isclose(supplied_window, resolved_window, rel_tol=0.0, abs_tol=1e-6):
                raise ValueError("assumptions window_days disagrees with observed window")
    elif assumption_window is not None:
        resolved_window = _finite_number(assumption_window, "window_days")
    else:
        unknown.append("missing-evidence:observed-window")

    observed_units: int | None = None
    funnel = reconciliation.get("funnel") if isinstance(reconciliation, Mapping) else None
    mature = funnel.get("mature_outcome") if isinstance(funnel, Mapping) else None
    if isinstance(mature, bool) or not isinstance(mature, int) or mature < 0:
        unknown.append("missing-evidence:reconciliation")
    else:
        observed_units = mature

    unknown.extend(_coverage_evidence_gaps(cov))
    recon_exclusions = reconciliation.get("exclusions") if isinstance(reconciliation, Mapping) else None
    if (isinstance(recon_exclusions, Mapping)
            and isinstance(recon_exclusions.get("immature-outcome"), int)
            and not isinstance(recon_exclusions.get("immature-outcome"), bool)
            and recon_exclusions["immature-outcome"] > 0
            and "missing-evidence:immature-follow-up" not in unknown):
        unknown.append("missing-evidence:immature-outcome")
    unknown.extend(evidence_gaps)
    if observed_units is not None and isinstance(cov, Mapping):
        cov_complete = cov.get("complete")
        if isinstance(cov_complete, int) and not isinstance(cov_complete, bool) and cov_complete >= 0:
            observed_units = min(observed_units, cov_complete)
    unknown = list(dict.fromkeys(unknown))

    power_target = precision_target = target_pairs = None
    if None not in (useful_gain, precision, discordance, alpha, power):
        assert useful_gain is not None and precision is not None and discordance is not None
        assert alpha is not None and power is not None
        power_target = _power_target(useful_gain, discordance, alpha, power)
        precision_target = _precision_target(useful_gain, discordance, alpha, precision)
        target_pairs = max(power_target, precision_target)

    days_to_decision = (spec.cutoff - as_of_ts) / 86400.0 if as_of_ts is not None else None
    horizon_intake_days = max(0.0, days_to_decision - spec.maturity_days) if days_to_decision is not None else None
    duration_capped = (
        horizon_intake_days is not None
        and max_duration_days is not None
        and float(max_duration_days) < horizon_intake_days
    )
    intake_days = (
        min(horizon_intake_days, float(max_duration_days))
        if horizon_intake_days is not None and max_duration_days is not None
        else horizon_intake_days
    )
    arrival_rate = (observed_units / resolved_window) if (observed_units is not None and resolved_window is not None) else None
    arrivals_pairs = (
        arrival_rate * sample_rate * intake_days
        if arrival_rate is not None and sample_rate is not None and intake_days is not None
        else None
    )
    capacity_pairs = (
        math.floor(capacity_per_day * intake_days + 1e-12)
        if capacity_per_day is not None and intake_days is not None
        else None
    )
    budget_pairs = (
        int(Decimal(str(budget_usd)) // Decimal(str(price_per_pair_usd)))
        if budget_usd is not None and price_per_pair_usd is not None and price_per_pair_usd > 0.0
        else None
    )

    limits = {
        "arrivals": round(arrivals_pairs, 6) if arrivals_pairs is not None else None,
        "capacity": capacity_pairs,
        "budget": budget_pairs,
        "max_units": max_units,
        "max_shadow_samples": max_shadow_samples,
        "max_duration_days": max_duration_days,
        "maturity_days": spec.maturity_days,
        "days_to_decision": round(days_to_decision, 6) if days_to_decision is not None else None,
        "horizon_intake_days": round(horizon_intake_days, 6) if horizon_intake_days is not None else None,
        "intake_days": round(intake_days, 6) if intake_days is not None else None,
        "observed_units": observed_units,
        "window_days": round(resolved_window, 6) if resolved_window is not None else None,
        "arrival_rate_per_day": round(arrival_rate, 6) if arrival_rate is not None else None,
        "sample_rate": sample_rate,
        "capacity_per_day": capacity_per_day,
        "budget_usd": budget_usd,
        "price_per_pair_usd": price_per_pair_usd,
    }
    pinned = {
        "useful_gain": useful_gain,
        "precision": precision,
        "discordance": discordance,
        "alpha": alpha,
        "power": power,
        "sample_rate": sample_rate,
        "maturity_days": spec.maturity_days,
        "decision_date": spec.decision_date.isoformat(),
        "as_of": datetime.fromtimestamp(as_of_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z") if as_of_ts is not None else None,
        "budget_usd": budget_usd,
        "max_units": max_units,
        "max_shadow_samples": max_shadow_samples,
        "max_duration_days": max_duration_days,
    }

    if unknown:
        status, reasons, binding_limit, expected_pairs, probability = "unknown", unknown, None, None, None
    else:
        assert target_pairs is not None and horizon_intake_days is not None and intake_days is not None
        assert arrivals_pairs is not None and capacity_pairs is not None and observed_units is not None
        assert arrival_rate is not None and sample_rate is not None and capacity_per_day is not None
        if horizon_intake_days <= 0.0:
            status, reasons, binding_limit = "infeasible", ["maturity-exceeds-horizon"], "maturity"
            expected_pairs, probability = 0.0, 0.0
        else:
            hard_caps = [
                cap for cap in (capacity_pairs, budget_pairs, max_units, max_shadow_samples)
                if cap is not None
            ]
            expected_raw = min([arrivals_pairs, *(float(cap) for cap in hard_caps)])
            candidates: list[tuple[float, int, str]] = [
                (arrivals_pairs, 0 if observed_units == 0 else 5, "arrivals"),
                (float(capacity_pairs), 4, "capacity"),
            ]
            if budget_pairs is not None:
                candidates.append((float(budget_pairs), 3, "budget"))
            if max_shadow_samples is not None:
                candidates.append((float(max_shadow_samples), 2, "max_shadow_samples"))
            if max_units is not None:
                candidates.append((float(max_units), 1, "max_units"))
            binding_limit = min(candidates)[2]

            capped_below = any(cap < target_pairs for cap in hard_caps)
            prob_raw = 0.0 if capped_below else _poisson_tail(expected_raw, target_pairs)
            expected_pairs = round(expected_raw, 6)
            probability = round(prob_raw, 6)

            horizon_arrivals = arrival_rate * sample_rate * horizon_intake_days
            horizon_capacity = math.floor(capacity_per_day * horizon_intake_days + 1e-12)
            duration_limits_arrivals = (
                duration_capped
                and observed_units > 0
                and _poisson_tail(arrivals_pairs, target_pairs) < min_probability
                and _poisson_tail(horizon_arrivals, target_pairs) >= min_probability
            )
            duration_limits_capacity = (
                duration_capped
                and capacity_pairs < target_pairs
                and horizon_capacity >= target_pairs
            )
            if (binding_limit == "arrivals" and duration_limits_arrivals) or (
                binding_limit == "capacity" and duration_limits_capacity
            ):
                binding_limit = "max_duration_days"

            reasons = []
            if observed_units == 0:
                reasons.append("zero-arrivals")
            elif _poisson_tail(arrivals_pairs, target_pairs) < min_probability:
                reasons.append("insufficient-arrivals")
            if budget_pairs is not None and budget_pairs < target_pairs:
                reasons.append("budget-below-target")
            if capacity_pairs < target_pairs:
                reasons.append("capacity-below-target")
            if max_units is not None and max_units < target_pairs:
                reasons.append("max-units-below-target")
            if max_shadow_samples is not None and max_shadow_samples < target_pairs:
                reasons.append("max-shadow-samples-below-target")
            if duration_limits_arrivals or duration_limits_capacity:
                reasons.append("max-duration-below-target")
            if prob_raw < min_probability and not reasons:
                reasons.append(f"below-target:{binding_limit}")
            status = "infeasible" if reasons else "feasible"

    return {
        "target_pairs": target_pairs,
        "power_target": power_target,
        "precision_target": precision_target,
        "expected_pairs": expected_pairs,
        "probability": probability,
        "status": status,
        "reasons": reasons,
        "binding_limit": binding_limit,
        "limits": limits,
        "pinned": pinned,
        "scope": scope,
        "applied": False,
    }


def preflight(spec: trial.TrialSpec, *, db: Path, history: Path, checkout: Path, max_cost_usd: float,
              outcomes: dict, judgments: list[dict], private: Path | None = None,
              calibration=(), since=None, until=None,
              assumptions: Mapping[str, Any] | None = None, as_of: object = None) -> dict:
    plan = reviewer_pilot.preview(spec, db=db, history=history, checkout=checkout, max_cost_usd=max_cost_usd,
                                  calibration=calibration, since=since, until=until)
    if private is not None and (private / "plan.json").read_bytes() != plan._artifact():
        raise ValueError("pilot plan changed")
    window = eval_report.metric_window(since, until)
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        reviews = review_cohort._first_reviews(connection, spec.project, window)
    reconciliation, evidence = _reconcile(spec, plan, reviews, outcomes, judgments)
    cov, cov_readiness, cov_reasons = coverage(spec, plan, reviews, outcomes, judgments, private=private)
    report = _trial_report(spec, plan, evidence, outcomes, private)

    feas = None
    readiness = cov_readiness
    reasons = cov_reasons
    if assumptions is not None:
        if not isinstance(assumptions, Mapping):
            raise ValueError("expected a feasibility assumptions mapping")
        window_days = None
        if window.since is not None and window.until is not None:
            if window.until <= window.since:
                raise ValueError("observed window --until must be after --since")
            window_days = (window.until - window.since) / 86400.0
        as_of_ts = _resolve_as_of(as_of, assumptions, default=window.until)
        assumption_window = (
            _finite_number(assumptions["window_days"], "window_days")
            if assumptions.get("window_days") is not None else None
        )
        obs_window: eval_report.MetricWindow | None = None
        if window.since is not None and window.until is not None:
            obs_window = window
        elif window.until is not None and assumption_window is not None:
            obs_window = eval_report.MetricWindow(window.until - assumption_window * 86400.0, window.until)
        elif window.since is not None and assumption_window is not None:
            obs_window = eval_report.MetricWindow(window.since, window.since + assumption_window * 86400.0)
        elif as_of_ts is not None and assumption_window is not None:
            obs_window = eval_report.MetricWindow(as_of_ts - assumption_window * 86400.0, as_of_ts)

        evidence_gaps: list[str] = []
        if obs_window is not None and as_of_ts is not None and obs_window.until is not None and obs_window.until > as_of_ts:
            evidence_gaps.append("missing-evidence:future-evidence")

        forecast_reconciliation = reconciliation
        forecast_cov = cov
        if as_of_ts is not None:
            forecast_cutoff = min(spec.cutoff, as_of_ts)
            forecast_reviews = reviews
            if obs_window is not None:
                outside_window = any(
                    not obs_window.contains(r.boundary.timestamp()) and r.boundary.timestamp() <= forecast_cutoff
                    for r in reviews.values()
                )
                if outside_window:
                    evidence_gaps.append("missing-evidence:observed-window")
                forecast_reviews = {
                    k: r for k, r in reviews.items() if obs_window.contains(r.boundary.timestamp())
                }
            if forecast_cutoff < spec.cutoff or len(forecast_reviews) < len(reviews):
                forecast_reconciliation, _ = _reconcile(
                    spec, plan, forecast_reviews, outcomes, judgments, cutoff=forecast_cutoff,
                )
                forecast_cov, _, _ = coverage(
                    spec, plan, reviews, outcomes, judgments, private=private, cutoff=forecast_cutoff,
                )
                if len(forecast_reviews) < len(reviews):
                    forecast_cov = {
                        **forecast_cov,
                        "complete": min(forecast_cov["complete"], forecast_reconciliation["funnel"]["mature_outcome"]),
                    }

        feas = feasibility(
            spec, assumptions, forecast_reconciliation, forecast_cov, as_of_ts,
            window_days=window_days, evidence_gaps=evidence_gaps,
        )
        if feas["status"] == "infeasible":
            readiness = "infeasible"
        elif cov_readiness == "withhold":
            readiness = "withhold"
        elif feas["status"] == "unknown":
            readiness = "unknown"
        else:
            readiness = "ready"
        reasons = list(dict.fromkeys([*cov_reasons, *feas["reasons"]]))

    return {
        "applied": False, "plan_sha256": plan.sha256,
        "scope": {"project": spec.project, "role": spec.role, "risk": spec.risk, "work_type": spec.work_type},
        "readiness": readiness, "reasons": reasons,
        "reconciliation": reconciliation, "coverage": cov,
        "feasibility": feas,
        "decision": decision(report, spec, coverage_reasons=cov_reasons),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reconcile reviewer pilot assignments and outcomes offline.")
    parser.add_argument("--spec", type=Path, required=True, help="reviewer pilot trial YAML or JSON")
    parser.add_argument("--db", type=Path, required=True, help="standalone Factory snapshot")
    parser.add_argument("--history", type=Path, required=True, help="first-review history JSONL")
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--max-cost-usd", type=float, required=True, help="per-review ceiling for the preview")
    parser.add_argument("--private", type=Path, help="check against an existing pilot plan in this directory")
    parser.add_argument("--calibration", type=Path, help="JSON list of controls to exclude")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--outcomes", type=Path, required=True, help="pilot route rows and post_ship records (JSON)")
    parser.add_argument("--judgments", type=Path, required=True, help="blinded pilot judgments by case_id (JSONL)")
    parser.add_argument("--assumptions", type=Path, help="pinned feasibility assumptions (YAML or JSON)")
    parser.add_argument("--as-of", help="reference ISO date or timestamp for feasibility horizon")
    args = parser.parse_args(argv)
    try:
        raw = load_yaml(args.spec.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("expected a route trial spec")
        spec = trial.parse_spec(raw)
        outcomes = json.loads(args.outcomes.read_bytes(), object_pairs_hook=_unique_keys)
        with args.judgments.open(encoding="utf-8") as stream:
            judgments = [json.loads(line, object_pairs_hook=_unique_keys) for line in stream if line.strip()]
        assumptions = None
        if args.assumptions is not None:
            raw_assumptions = load_yaml(args.assumptions.read_text(encoding="utf-8"))
            if not isinstance(raw_assumptions, dict):
                raise ValueError("expected a feasibility assumptions mapping")
            assumptions = raw_assumptions
        report = preflight(
            spec, db=args.db, history=args.history, checkout=args.checkout, max_cost_usd=args.max_cost_usd,
            calibration=_calibration(args.calibration), since=args.since, until=args.until,
            outcomes=outcomes, judgments=judgments, private=args.private,
            assumptions=assumptions, as_of=args.as_of,
        )
    except (eval_corpus.EvalCorpusError, OSError, ValueError, sqlite3.Error, yaml.YAMLError) as error:
        parser.error(str(error))
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
