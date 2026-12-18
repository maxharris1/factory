#!/usr/bin/env python3
"""Read-only QA lane health diagnosis and bounded recovery advice replay (#5532).

Usage (read-only; writes only to stdout, performs no retry, delivery, or mutation):

    python3 scripts/qa_lane_health.py \\
        --project maxharris1/factory \\
        --since 2026-12-08T00:00:00Z \\
        --until 2026-12-15T00:00:00Z \\
        --observations qa_lanes_snapshot.jsonl \\
        --progress qa-progress/

Pass `--db snapshot.db` instead of `--observations` to read a frozen Factory
SQLite snapshot in read-only mode. Omit `--since` to default to 7 days before
`--until`. Add `--format json` for deterministic JSON output.

Add `--slow-warning-seconds N` to also count accepted attempts that had no
bundle or finish N seconds after acceptance, evaluated at `--until`.

Add `--launch-spacing-seconds N` to also count, per cloud provider, accepted
attempts by whether their launch came within N seconds of another launch.
Add `--pool-breakdown` with it to also reconcile reported over settled launches
and accepted launches per provider and retry stratum.

Add `--observed-view` with `--progress` to also show, per attempt, what the
worker had read of its Claude heartbeat by `--until`, beside the event-time start.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import timedelta
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.eval_lane_health import EvalLaneHealthError  # noqa: E402
from lib.qa_lane_diagnosis import (  # noqa: E402
    build_diagnosis,
    load_heartbeats,
    load_observations,
    load_observations_from_db,
    load_progress,
    load_recovery_cases,
    parse_utc,
    render_text,
    report_to_dict,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--project", required=True, help="Repository slug (owner/repo).")
    parser.add_argument(
        "--since",
        help="Window start (UTC ISO-8601, e.g. 2026-12-08T00:00:00Z). Defaults to 7 days before --until.",
    )
    parser.add_argument(
        "--until",
        required=True,
        help="Frozen cutoff timestamp (UTC ISO-8601, e.g. 2026-12-15T00:00:00Z).",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--observations", type=Path, help="Frozen qa_lanes observations JSON or JSONL file.")
    source.add_argument("--db", type=Path, help="Frozen Factory SQLite snapshot opened read-only.")
    parser.add_argument(
        "--progress",
        type=Path,
        help="Optional qa-progress directory or JSON/JSONL file of milestone records.",
    )
    parser.add_argument(
        "--recovery-cases",
        type=Path,
        help="Optional JSON/JSONL file of recovery replay cases (defaults to the 7 canonical scenarios).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format written to stdout (default: text).",
    )
    parser.add_argument(
        "--slow-warning-seconds",
        type=float,
        help="Opt-in: seconds after runner acceptance without a bundle or finish before an attempt is flagged.",
    )
    parser.add_argument(
        "--launch-spacing-seconds",
        type=float,
        help="Opt-in: launches this many seconds apart or closer on one provider count as a group.",
    )
    parser.add_argument(
        "--pool-breakdown",
        action="store_true",
        help="Opt-in with --launch-spacing-seconds: reconcile launch and acceptance outcomes per retry stratum.",
    )
    parser.add_argument(
        "--observed-view",
        action="store_true",
        help="Opt-in with --progress: add what the worker had read of each Claude heartbeat by --until.",
    )
    args = parser.parse_args(argv)
    if args.observed_view and args.progress is None:
        parser.error("--observed-view requires --progress")
    if args.pool_breakdown and args.launch_spacing_seconds is None:
        parser.error("--pool-breakdown requires --launch-spacing-seconds")
    for flag, value in (
        ("--slow-warning-seconds", args.slow_warning_seconds),
        ("--launch-spacing-seconds", args.launch_spacing_seconds),
    ):
        if value is not None and not (math.isfinite(value) and value > 0):
            parser.error(f"{flag} must be a positive finite number")

    try:
        until = parse_utc(args.until)
        since = parse_utc(args.since) if args.since is not None else until - timedelta(days=7)
        if since >= until:
            raise ValueError("--since must be earlier than --until")
        observations = (
            load_observations(args.observations)
            if args.observations is not None
            else load_observations_from_db(args.db, repo=args.project, until=until)
        )
        progress = load_progress(args.progress) if args.progress is not None else ()
        recovery_cases = load_recovery_cases(args.recovery_cases) if args.recovery_cases is not None else None
        report = build_diagnosis(
            observations,
            progress,
            repo=args.project,
            since=since,
            until=until,
            recovery_cases=recovery_cases,
            slow_warning_seconds=args.slow_warning_seconds,
            launch_spacing_seconds=args.launch_spacing_seconds,
            pool_breakdown=args.pool_breakdown,
            heartbeat_records=load_heartbeats(args.progress) if args.observed_view else None,
        )
    except (OSError, ValueError, EvalLaneHealthError) as exc:
        parser.error(str(exc))

    if args.format == "json":
        print(json.dumps(report_to_dict(report), indent=2, sort_keys=True))
    else:
        sys.stdout.write(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
