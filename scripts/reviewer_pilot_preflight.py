from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

import yaml

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import epoch, eval_corpus, eval_report, review_cohort, reviewer_pilot
from lib.experiment_spec import UNPINNED_VERSION_TOKENS
from lib.load import load_yaml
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


def _cohort_reason(reason: str, review: review_cohort._FirstReview, families: set) -> str:
    if reason == "type-not-eligible" and not review.subject.ticket_type:
        return "missing-type"
    if reason == "builder-not-eligible" and trial.model_family(review.subject.harness) in families:
        return "same-family"
    return {"sibling-allocation": "sibling", "conflicting-retry": "retry"}.get(reason, reason)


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
        attempt = row.get("attempt", 1)
        if attempt != 1 or row.get("work_kind") == "retry" or row.get("retry") is True:
            retries.add(attempt)
        else:
            first.append(row)
    excluded["retry"] += len(retries)
    return first


def _assignment(spec: trial.TrialSpec, work: str, rows: list[dict]) -> dict | str:
    assigned = [r for r in rows if r.get("status") == "assigned"] or rows
    routes = {r["assigned_route"] for r in assigned if r.get("assigned_route")}
    if not routes:
        return "missing-assignment"
    if len(routes) != 1:
        return "conflicting-assignment"
    intake = reviewer_pilot._intake(spec, work, routes.pop(), assigned)
    for field in ("model_version", "prompt_version"):
        value = intake[field]
        if not value or not value.strip() or value.strip().lower() in UNPINNED_VERSION_TOKENS:
            return "missing-" + field.replace("_", "-")
    verdicts = {r["first_review_verdict"] for r in rows if r.get("first_review_verdict") is not None}
    if len(verdicts) > 1:
        return "retry"
    if trial._version(intake) not in {pin.comparison for pin in spec.routes}:
        return "unpinned-assignment"
    return intake


def _verified(assignment: dict, rows: list[dict], primary: tuple[str, str] | None) -> bool:
    route = assignment["route"]
    if primary != (assignment["work_key"], route.partition("/")[0]):
        return False
    executions = [row for row in rows if row.get("executed_route") or row.get("first_review_verdict") is not None]
    return bool(executions) and all(
        row.get("executed_route") == route and row.get("executed") is not False
        and not row.get("missing_execution") and row.get("route") != "missing-execution"
        and all(row.get(key, assignment[key]) == assignment[key] for key in ("model_version", "prompt_version"))
        for row in executions
    )


def reconcile(spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, reviews: dict, outcomes: dict,
              judgments: list[dict]) -> dict:
    _, delivery = reviewer_pilot._outcome_rows(spec, plan, outcomes, {})
    summary = plan.summary()
    excluded = Counter(dict.fromkeys(EXCLUSIONS, 0))
    rejected = {row["case_id"]: row["reason"] for row in summary["exclusions"]}
    cases = {row["case_id"]: row for row in summary["cases"]}
    families = {route.family for route in spec.routes}
    by_work = defaultdict(list)
    for row in outcomes["rows"]:
        project, work = trial._key(row)
        at = epoch.cell(row.get("at"))
        if project != spec.project or (at is not None and at > spec.cutoff) or row.get("synthetic"):
            continue
        if "case_id" in row and row["case_id"] != review_cohort._case_id(spec.shadow, f"{project}#{work}"):
            raise ValueError("outcome case id does not match work key")
        by_work[work].append(reviewer_pilot._delivery(row, spec.cutoff) if row.get("post_ship_source") else row)

    intake, first, verified = [], {}, set()
    for key, review in reviews.items():
        case = review_cohort._case_id(spec.shadow, key)
        if case in rejected:
            excluded[_cohort_reason(rejected[case], review, families)] += 1
            continue
        work = review.subject.ticket_id
        rows = _first_attempt(spec, by_work[work], excluded)
        if not rows:
            continue
        assignment = _assignment(spec, work, rows)
        if isinstance(assignment, str):
            excluded[assignment] += 1
            continue
        builders = {trial.model_family(r["builder_family"]) for r in rows if "builder_family" in r}
        if builders & families or "cross-family-ineligible" in cases[case]["challengers"].values():
            excluded["same-family"] += 1
            continue
        if builders - {assignment["builder_family"]}:
            excluded["builder-not-eligible"] += 1
            continue
        intake.append(assignment)
        first[work] = rows
        if _verified(assignment, rows, plan.primary_by_case.get(case)):
            verified.add(work)

    labels = []
    for label in judgments:
        if not isinstance(label, dict) or not isinstance(label.get("case_id"), str):
            raise ValueError("expected a judgment keyed by opaque case id")
        primary = plan.primary_by_case.get(label["case_id"])
        if label.get("synthetic") or label.get("blinded") is not True or label.get("family") != "xai":
            continue
        if primary and primary[0] in first:
            labels.append({**label, "project": spec.project, "work_key": primary[0]})
    units, _, _ = trial._units(spec, {
        "intake": intake, "judgments": labels, "post_ship": [r for r in delivery.values() if not r.get("synthetic")],
        "rows": [row for rows in first.values() for row in rows],
    })
    funnel = {
        "candidates": len(reviews), "eligible_intake": len(cases), "independent_assignments": len(units),
        **dict.fromkeys(STAGES, 0),
    }
    for unit in units:
        excluded["sibling"] += len(unit["work_keys"]) - 1
        passed = {
            "no_fallback": not unit["fell_back"],
            "verified_execution": unit["pinned"] and verified.issuperset(unit["work_keys"]),
            "resolved_review": unit["stages"]["first_review"],
            "independent_judgment": unit["stages"]["independent_judgment"],
            "mature_outcome": unit["stages"]["mature_delivery"],
        }
        for stage, reason in STAGES.items():
            if not passed[stage]:
                excluded[reason] += 1
                break
            funnel[stage] += 1
    return {"funnel": funnel, "exclusions": dict(sorted(excluded.items()))}


def preflight(spec: trial.TrialSpec, *, db: Path, history: Path, checkout: Path, max_cost_usd: float,
              outcomes: dict, judgments: list[dict], private: Path | None = None,
              calibration=(), since=None, until=None) -> dict:
    plan = reviewer_pilot.preview(spec, db=db, history=history, checkout=checkout, max_cost_usd=max_cost_usd,
                                  calibration=calibration, since=since, until=until)
    if private is not None and (private / "plan.json").read_bytes() != plan._artifact():
        raise ValueError("pilot plan changed")
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        reviews = review_cohort._first_reviews(connection, spec.project, eval_report.metric_window(since, until))
    return {
        "applied": False, "plan_sha256": plan.sha256,
        "scope": {"project": spec.project, "role": spec.role, "risk": spec.risk, "work_type": spec.work_type},
        "reconciliation": reconcile(spec, plan, reviews, outcomes, judgments),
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
    args = parser.parse_args(argv)
    try:
        raw = load_yaml(args.spec.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("expected a route trial spec")
        spec = trial.parse_spec(raw)
        outcomes = json.loads(args.outcomes.read_bytes(), object_pairs_hook=_unique_keys)
        with args.judgments.open(encoding="utf-8") as stream:
            judgments = [json.loads(line, object_pairs_hook=_unique_keys) for line in stream if line.strip()]
        report = preflight(
            spec, db=args.db, history=args.history, checkout=args.checkout, max_cost_usd=args.max_cost_usd,
            calibration=_calibration(args.calibration), since=args.since, until=args.until,
            outcomes=outcomes, judgments=judgments, private=args.private,
        )
    except (eval_corpus.EvalCorpusError, OSError, ValueError, sqlite3.Error, yaml.YAMLError) as error:
        parser.error(str(error))
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
