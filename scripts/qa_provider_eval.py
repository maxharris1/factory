import argparse
import sqlite3
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_lane_diagnosis import parse_utc
from lib.qa_provider_eval import (
    EvaluationReport,
    compare_unpaired,
    criteria_digest,
    evaluate_exploration_retention,
    export,
    format_criteria_digest,
    load_criteria,
    load_evidence,
    load_truth,
    prospective_sample_budget,
    provider_report,
    render,
)


def _evaluate(args: argparse.Namespace) -> EvaluationReport:
    criteria = load_criteria(args.criteria)
    digest = criteria_digest(criteria)
    frozen = args.frozen_digest
    if frozen is None or frozen == format_criteria_digest(digest):
        frozen = digest
    report = provider_report(
        until=args.until, limit=args.limit, db=args.db, fixture=args.fixture,
        min_useful_effect=criteria.min_useful_effect if args.min_useful_effect is None else args.min_useful_effect,
        evidence=load_evidence(args.evidence) if args.evidence else (),
        truth=load_truth(args.truth) if args.truth else (),
    )
    decision = evaluate_exploration_retention(report, criteria, frozen_digest=frozen)
    comparison = compare_unpaired(report, criteria.exploration, criteria.baseline)
    return EvaluationReport(criteria, digest, decision.budget, report, decision, comparison)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate frozen QA provider cohorts as JSON.")
    modes = parser.add_subparsers(dest="mode", required=True)
    snapshot_help = (
        "Fixtures use Factory table columns and Unix seconds. jobs.detail can be an object or JSON text. "
        "Each qa_runs or qa_lanes row references jobs.id through job_id. "
        "Project, job and PR numbers in the output are local to this export."
    )
    cohort = modes.add_parser("export", help="Export a frozen cohort", epilog=snapshot_help)
    report = modes.add_parser("report", help="Score a frozen cohort", epilog=snapshot_help)
    budget = modes.add_parser("budget", help="Plan sample sizes before collection")
    for mode in (cohort, report):
        source = mode.add_mutually_exclusive_group(required=True)
        source.add_argument("--db", type=Path, help="Read-only Factory SQLite snapshot")
        source.add_argument("--fixture", type=Path, help="JSON object with jobs, qa_runs and qa_lanes row arrays")
        mode.add_argument("--until", required=True, help="Inclusive ISO-8601 UTC cutoff")
        mode.add_argument("--limit", type=int, default=50, help="Latest QA jobs per project (default 50)")
    for mode in (budget, report):
        mode.add_argument("--criteria", type=Path, required=True, help="Frozen analysis criteria JSON")
    for mode in (cohort, report, budget):
        mode.add_argument("--format", choices=("json",), default="json")
    report.add_argument("--frozen-digest", help="Criteria SHA-256 from the pre-collection budget")
    report.add_argument("--min-useful-effect", type=float, help="Override the frozen effect for sensitivity analysis")
    report.add_argument("--truth", type=Path, help="JSON array of independent scenario rulings")
    report.add_argument("--evidence", type=Path, help="JSON array of classified QA runs")
    args = parser.parse_args(argv)
    if args.mode != "budget":
        try:
            args.until = parse_utc(args.until)
        except ValueError:
            parser.error("--until must be an ISO-8601 timestamp in UTC")
        if args.limit < 1:
            parser.error("--limit must be positive")
    try:
        if args.mode == "budget":
            result = prospective_sample_budget(load_criteria(args.criteria))
        elif args.mode == "report":
            result = _evaluate(args)
        else:
            result = export(until=args.until, limit=args.limit, db=args.db, fixture=args.fixture)
        print(render(result))
    except (OSError, sqlite3.Error):
        parser.error("cannot read the QA snapshot or analysis inputs")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        parser.error("invalid QA snapshot or analysis inputs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
