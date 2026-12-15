from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

import yaml

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import epoch, eval_corpus, eval_report, eval_route_outcomes, review_cohort, reviewer_pilot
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
_BLOCKING_REPORT_PREFIXES = (
    "material-miss:", "mature-escape:", "missing-evidence:", "mixed-version-unit:", "immature-follow-up:",
)
_BLOCKING_REPORT_REASONS = frozenset({"disjoint-evidence", "same-family-review"})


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
    for row in rows:
        for key in fields:
            if key in row and row[key] is not None:
                ts = epoch.cell(row[key])
                if ts is None:
                    bad = True
                elif ts > cutoff:
                    future = True
    return future, bad


def _bucket_cases(
    spec: trial.TrialSpec, rows: list[dict], known_cases: set[str], synthetic_cases: set[str],
    *, filter_scope: bool = False,
) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        project, _, case_id = _case_of(spec, row)
        if project != spec.project:
            continue
        if row.get("synthetic") or case_id not in known_cases:
            synthetic_cases.add(case_id)
            continue
        if not filter_scope or trial._in_scope(spec, row):
            grouped[case_id].append(row)
    return grouped


def _open_ledger(spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, directory: Path) -> reviewer_pilot.PilotLedger:
    assert spec.shadow is not None
    fd = os.open(directory / "ledger.jsonl", os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        return reviewer_pilot.PilotLedger(stream, plan, spec.shadow.limits)


def _primary_verdict(row: dict) -> str | None:
    try:
        verdict = eval_route_outcomes._norm_verdict(row["first_review_verdict"])
    except ValueError:
        return None
    return {None: None, "approve": APPROVE, "revise": BLOCK}[verdict]


def reconcile(spec: trial.TrialSpec, plan: reviewer_pilot.PilotPlan, reviews: dict, outcomes: dict,
              judgments: list[dict]) -> dict:
    if not isinstance(outcomes, dict) or not isinstance(outcomes.get("rows"), list):
        raise ValueError("expected route outcome rows")
    non_synthetic = {
        "rows": [r for r in outcomes["rows"] if not (isinstance(r, dict) and r.get("synthetic"))],
        "post_ship": [r for r in _post_ship_records(outcomes) if not (isinstance(r, dict) and r.get("synthetic"))],
    }
    _, delivery = reviewer_pilot._outcome_rows(spec, plan, non_synthetic, {})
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
        judged_at = epoch.cell(label.get("judged_at"))
        if (label.get("synthetic") or label.get("blinded") is not True or label.get("family") != "xai"
                or (judged_at is not None and judged_at > spec.cutoff)):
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


def _check_ledger_record(
    spec: trial.TrialSpec, case: dict, ledger: reviewer_pilot.PilotLedger, primary_harness: str,
    routes: dict[str, str], issues: set[str],
) -> tuple[bool, bool]:
    case_id = case["case_id"]
    reserved = epoch.cell(ledger.reserved_at.get(case_id))
    record = ledger.recorded.get(case_id)
    if record is None:
        future = reserved is not None and reserved > spec.cutoff
        if case.get("action") == "would-run":
            issues.add("missing-revision")
            return False, future
        return not future, future
    as_of = epoch.cell(record.get("as_of"))
    secondary = "claude" if primary_harness == "codex" else "codex"
    future = (as_of is not None and as_of > spec.cutoff) or (reserved is not None and reserved > spec.cutoff)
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


def _check_review_revision(first_rows: list[dict], expected_head: str, synthetic: bool, issues: set[str]) -> list[dict]:
    review_rows = [r for r in first_rows if r.get("first_review_verdict") is not None]
    if any(isinstance(r.get("reviewed_head"), str) and r["reviewed_head"].strip()
           and r["reviewed_head"].strip() != expected_head for r in first_rows):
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
    first_rows: list[dict], review_rows: list[dict], ship_rows: list[dict], route: str,
    ledger_ok: bool, issues: set[str],
) -> str | None:
    if not ledger_ok or issues & {"wrong-head", "missing-revision", "future-evidence", "synthetic"}:
        return None
    if len(review_rows) != 1 or len(ship_rows) > 1:
        return None
    review = review_rows[0]
    if review.get("executed_route") != route or review.get("executed") is False or review.get("missing_execution"):
        return None
    assigned = [r["assigned_route"] for r in first_rows if r.get("assigned_route")]
    if any(name != route for name in assigned):
        return None
    for key in ("model_version", "prompt_version"):
        if len({r[key] for r in first_rows if isinstance(r.get(key), str)}) > 1:
            return None
    return _primary_verdict(review)


def _check_judgment(
    spec: trial.TrialSpec, label_rows: list[dict], review_rows: list[dict], primary: str | None,
    synthetic: bool, issues: set[str],
) -> dict | None:
    if _timestamp_issues(label_rows, ("judged_at",), spec.cutoff)[0]:
        issues.add("future-evidence")
        return None
    if len(label_rows) != 1:
        if not (synthetic and not label_rows):
            issues.add("missing-judgment")
        return None
    label = label_rows[0]
    keys = set(label)
    valid_body = (
        keys in (_JUDGMENT_FIELDS, _JUDGMENT_FIELDS | {"judged_at"})
        and label.get("blinded") is True
        and label.get("family") == "xai"
        and label.get("verdict") in (APPROVE, BLOCK)
        and isinstance(label.get("material_miss"), bool)
    )
    judged_at = epoch.cell(label.get("judged_at")) if "judged_at" in label else None
    if not valid_body or judged_at is None:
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
    judgments: list[dict], *, private: Path | None = None,
) -> tuple[dict, str, list[str]]:
    assert spec.shadow is not None
    if not isinstance(outcomes, dict) or not isinstance(outcomes.get("rows"), list):
        raise ValueError("expected route outcome rows")
    pinned = json.loads(plan.canonical)
    routes = {r.route.split("/")[0]: r.route for r in spec.routes}
    review_by_case = {review_cohort._case_id(spec.shadow, work): review for work, review in reviews.items()}
    known_cases = set(review_by_case)

    synthetic_cases: set[str] = set()
    rows_by_case = _bucket_cases(spec, outcomes["rows"], known_cases, synthetic_cases, filter_scope=True)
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
            _, primary_harness = primary_info
            route = routes[primary_harness]
            rows = rows_by_case[case_id]
            ship_rows = post_ship_by_case[case_id]
            label_rows = judgments_by_case[case_id]
            if is_synthetic and not rows and not ship_rows and not label_rows:
                case_failed[case_id] = issues
                continue

            row_future, row_bad = _timestamp_issues(rows, ("at", "as_of", "shipped_at"), spec.cutoff)
            ship_future, ship_bad = _timestamp_issues(ship_rows, ("shipped_at", "at", "as_of"), spec.cutoff)
            ledger_ok, ledger_future = _check_ledger_record(spec, case, ledger, primary_harness, routes, issues)
            if review.boundary.timestamp() > spec.cutoff or row_future or ship_future or ledger_future:
                issues.add("future-evidence")
            if row_bad or ship_bad:
                issues.add("missing-revision")

            first_rows = [
                r for r in rows
                if r.get("attempt", 1) == 1 and r.get("work_kind") != "retry" and r.get("retry") is not True
            ]
            review_rows = _check_review_revision(first_rows, review.head, is_synthetic, issues)
            if not any(r.get("assigned_route") for r in first_rows) and (case_id in ledger.recorded or bool(review_rows)) and not is_synthetic:
                issues.add("shadow-only")

            primary = _exportable_primary(first_rows, review_rows, ship_rows, route, ledger_ok, issues)
            if primary is not None:
                export_rows.extend(first_rows)
                export_post_ship.extend(ship_rows)

            clean_label = _check_judgment(spec, label_rows, review_rows, primary, is_synthetic, issues)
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

    complete_units = [
        u for u in export_report["units"]
        if u["pinned"] and u["cross_family"] and all(u["stages"].values())
    ]
    complete_works = {wk for u in complete_units for wk in u["work_keys"]}
    complete = sum(
        not case_failed.get(case["case_id"])
        and case["case_id"] in plan.primary_by_case
        and plan.primary_by_case[case["case_id"]][0] in complete_works
        for case in pinned["cases"]
    )
    required = len(pinned["cases"])
    shortfalls_dict = {key: shortfalls[key] for key in sorted(SHORTFALLS)}

    reasons = [key for key in SHORTFALLS if shortfalls_dict[key] > 0]
    if required == 0:
        reasons.append("no-eligible-cases")
    for reason in export_report["reasons"]:
        if (reason in _BLOCKING_REPORT_REASONS or reason.startswith(_BLOCKING_REPORT_PREFIXES)) and reason not in reasons:
            reasons.append(reason)
    if complete < required and not reasons:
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


def preflight(spec: trial.TrialSpec, *, db: Path, history: Path, checkout: Path, max_cost_usd: float,
              outcomes: dict, judgments: list[dict], private: Path | None = None,
              calibration=(), since=None, until=None) -> dict:
    plan = reviewer_pilot.preview(spec, db=db, history=history, checkout=checkout, max_cost_usd=max_cost_usd,
                                  calibration=calibration, since=since, until=until)
    if private is not None and (private / "plan.json").read_bytes() != plan._artifact():
        raise ValueError("pilot plan changed")
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        reviews = review_cohort._first_reviews(connection, spec.project, eval_report.metric_window(since, until))
    reconciliation = reconcile(spec, plan, reviews, outcomes, judgments)
    cov, readiness, reasons = coverage(spec, plan, reviews, outcomes, judgments, private=private)
    return {
        "applied": False, "plan_sha256": plan.sha256,
        "scope": {"project": spec.project, "role": spec.role, "risk": spec.risk, "work_type": spec.work_type},
        "readiness": readiness, "reasons": reasons,
        "reconciliation": reconciliation, "coverage": cov,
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
