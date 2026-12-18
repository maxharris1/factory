#!/usr/bin/env python3
"""Offline comparison of the QA stage watch with the fixed 420-second slow-attempt rule.

Usage (read-only; writes one JSON report to stdout, opens no database, network or provider):

    python3 scripts/qa_stage_replay.py \\
        --project maxharris1/factory \\
        --policy stage-budgets.json \\
        --snapshots snapshots/ \\
        --outcomes held-outcomes.json \\
        --window-start 2026-12-01T00:00:00Z --window-stop 2026-12-15T00:00:00Z \\
        --poll-seconds 300 --stale-after-seconds 60 \\
        --source held-out --frozen-digest 0123456789abcdef

`--snapshot FILE` (repeatable) replaces `--snapshots DIR`. Run without
`--frozen-digest` before collection to print the spec digest to freeze. Only
`--source held-out` can recommend promotion.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import get_args

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.eval_lane_health import EvalLaneHealthError  # noqa: E402
from lib.qa_lane_diagnosis import parse_utc  # noqa: E402
from lib.qa_stage_budget import PolicyError, parse_policy, report_json  # noqa: E402
from lib.qa_stage_replay import MIN_PRS, ReplaySpec, Source, frozen_report, load_outcomes, load_snapshots  # noqa: E402


def _read(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True, help="Repository slug (owner/repo).")
    parser.add_argument("--policy", type=Path, required=True, help="Stage budget policy JSON file.")
    snapshots = parser.add_mutually_exclusive_group(required=True)
    snapshots.add_argument("--snapshot", type=Path, action="append", help="One redacted snapshot JSON file.")
    snapshots.add_argument("--snapshots", type=Path, help="Directory of redacted snapshot *.json files.")
    parser.add_argument("--outcomes", type=Path, required=True, help="Separately held outcome ledger JSON file.")
    parser.add_argument("--window-start", required=True, help="First poll counted (UTC ISO-8601).")
    parser.add_argument("--window-stop", required=True, help="Last poll counted (UTC ISO-8601).")
    parser.add_argument("--poll-seconds", type=float, required=True, help="Intended seconds between snapshots.")
    parser.add_argument("--stale-after-seconds", type=float, required=True, help="Seconds before a wait is unobserved.")
    parser.add_argument("--fixed-seconds", type=float, default=420.0, help="Fixed-rule threshold (default: 420).")
    parser.add_argument("--source", choices=get_args(Source), default="fixture", help="Evidence source (default: fixture).")
    parser.add_argument("--min-prs", type=int, default=MIN_PRS, help=f"Independent PR floor (at least {MIN_PRS}).")
    parser.add_argument("--frozen-digest", help="Spec digest frozen before collection; a mismatch exits 2.")
    args = parser.parse_args(argv)
    if args.min_prs < MIN_PRS:
        parser.error(f"--min-prs cannot be below {MIN_PRS}")
    if not all(math.isfinite(n) for n in (args.poll_seconds, args.stale_after_seconds, args.fixed_seconds)):
        parser.error("cadence, staleness and threshold must be finite")

    try:
        start, stop = parse_utc(args.window_start), parse_utc(args.window_stop)
    except EvalLaneHealthError:
        parser.error("--window-start and --window-stop must be UTC ISO-8601 timestamps")
    try:
        policy = parse_policy(_read(args.policy))
    except PolicyError as exc:
        parser.error(f"invalid policy: {exc}")
    except (OSError, UnicodeDecodeError, ValueError, TypeError, AttributeError):
        parser.error("cannot read the policy file")
    try:
        spec = ReplaySpec(
            args.project, policy, start.timestamp(), stop.timestamp(),
            args.poll_seconds, args.stale_after_seconds, args.fixed_seconds,
        )
    except ValueError:
        parser.error("the window must move forward and cadence, staleness and threshold must be positive")
    if args.frozen_digest is not None and args.frozen_digest != spec.digest:
        parser.error("the spec does not match the frozen digest")

    paths = args.snapshot or sorted(args.snapshots.glob("*.json"))
    try:
        snaps = load_snapshots((_read(p) for p in paths), args.project)
    except (OSError, UnicodeDecodeError, ValueError):
        parser.error("cannot read the snapshots")
    try:
        ledger = load_outcomes(_read(args.outcomes), args.project)
    except (OSError, UnicodeDecodeError, ValueError):
        parser.error("cannot read the outcome ledger")
    try:
        report = frozen_report(spec, snaps, ledger, args.source, args.min_prs)
    except ValueError:
        parser.error("the snapshots and the outcome ledger do not name the same attempts")
    sys.stdout.write(report_json(report) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
