import argparse
import sqlite3
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_lane_diagnosis import parse_utc
from lib.qa_provider_eval import export, render


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export frozen QA provider cohorts as JSON.",
        epilog=(
            "Fixtures use Factory table columns and Unix seconds. jobs.detail can be an object or JSON text. "
            "Each qa_runs or qa_lanes row references jobs.id through job_id. "
            "Project, job and PR numbers in the output are local to this export."
        ),
    )
    parser.add_argument("mode", choices=("export",))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--db", type=Path, help="Read-only Factory SQLite snapshot")
    source.add_argument("--fixture", type=Path, help="JSON object with jobs, qa_runs and qa_lanes row arrays")
    parser.add_argument("--until", required=True, help="Inclusive ISO-8601 UTC cutoff")
    parser.add_argument("--limit", type=int, default=50, help="Latest QA jobs per project (default 50)")
    parser.add_argument("--format", choices=("json",), default="json")
    args = parser.parse_args(argv)
    try:
        until = parse_utc(args.until)
    except ValueError:
        parser.error("--until must be an ISO-8601 timestamp in UTC")
    if args.limit < 1:
        parser.error("--limit must be positive")
    try:
        report = export(until=until, limit=args.limit, db=args.db, fixture=args.fixture)
        print(render(report))
    except (OSError, sqlite3.Error):
        parser.error("cannot read the QA snapshot")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        parser.error("invalid QA snapshot or inconsistent attempts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
