#!/usr/bin/env python3
"""Read-only QA stage watch: separate a long wait at one step from an observation outage.

Usage (read-only; writes only to stdout, performs no retry, alert, stop or mutation):

    python3 scripts/qa_stage_watch.py \\
        --project maxharris1/factory \\
        --observations qa_lanes_snapshot.jsonl \\
        --progress qa-progress/ \\
        --policy stage-budgets.json \\
        --until 2026-12-10T12:00:00Z \\
        --stale-after-seconds 60

Pass `--db snapshot.db` instead of `--observations` to read a frozen Factory
SQLite snapshot in read-only mode. `--snapshot-at` names when the inputs were
frozen and defaults to `--until`. Add `--format json` for deterministic JSON.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from datetime import datetime, timezone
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
from lib.qa_stage_watch import InputStatus, StageStatus, StageWatch, classify, load_watch_inputs  # noqa: E402

_COLUMNS = (
    ("#", "ordinal"),
    ("attempt", "attempt"),
    ("runner", "runner"),
    ("step", "boundary"),
    ("entered", "entered_at"),
    ("age", "age"),
    ("observed", "observed_age"),
    ("visibility", "visibility"),
    ("budget", "budget"),
    ("status", "status"),
    ("reason", "reason"),
)


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(value: float) -> str:
    return f"{value:g}s"


def _cell(row: dict[str, object], key: str) -> str:
    if key == "budget":
        if row["budget_source"] is None:
            return "-"
        return f"{row['budget_source']} {_seconds(row['budget_seconds'])}"
    value = row[key]
    if value is None:
        return "-"
    if key == "entered_at":
        return _utc(value)
    if key in ("age", "observed_age"):
        return _seconds(value)
    return str(value)


def render_text(watch: StageWatch) -> str:
    report = watch.report()
    policy = report["policy"]
    lines = [
        "QA stage watch (read-only)",
        f"cutoff: {_utc(report['cutoff'])}  snapshot: {_utc(report['snapshot_at'])}",
        f"policy: {policy['name']} v{policy['version']} ({policy['digest']})"
        f"  stale after: {_seconds(report['stale_after'])}",
        "",
    ]
    table = [[header for header, _ in _COLUMNS]]
    table += [[_cell(row, key) for _, key in _COLUMNS] for row in report["rows"]]
    widths = [max(len(line[i]) for line in table) for i in range(len(_COLUMNS))]
    lines += ["  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip() for line in table]
    counts, inputs = report["counts"], report["input_counts"]
    lines += [
        "",
        f"rows: {counts['rows']} = " + " + ".join(f"{s} {counts[s]}" for s in get_args(StageStatus)),
        f"inputs: {inputs['rows']} = " + " + ".join(f"{s} {inputs[s]}" for s in get_args(InputStatus)),
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True, help="Repository slug (owner/repo).")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--observations", type=Path, help="Frozen qa_lanes observations JSON or JSONL file.")
    source.add_argument("--db", type=Path, help="Frozen Factory SQLite snapshot opened read-only.")
    parser.add_argument("--progress", type=Path, required=True, help="Frozen qa-progress directory.")
    parser.add_argument("--policy", type=Path, required=True, help="Stage budget policy JSON file.")
    parser.add_argument("--until", required=True, help="Cutoff the stages are timed at (UTC ISO-8601).")
    parser.add_argument("--snapshot-at", help="When the inputs were frozen (UTC ISO-8601). Defaults to --until.")
    parser.add_argument(
        "--stale-after-seconds",
        type=float,
        required=True,
        help="Seconds without a healthy read before a waiting stage counts as unobserved.",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text", help="Output format (default: text).")
    args = parser.parse_args(argv)
    if not (math.isfinite(args.stale_after_seconds) and args.stale_after_seconds > 0):
        parser.error("--stale-after-seconds must be a positive finite number")

    try:
        until = parse_utc(args.until)
        snapshot_at = parse_utc(args.snapshot_at) if args.snapshot_at is not None else until
    except EvalLaneHealthError:
        parser.error("--until and --snapshot-at must be UTC ISO-8601 timestamps")
    if snapshot_at > until:
        parser.error("--snapshot-at must not be later than --until")
    try:
        policy = parse_policy(json.loads(args.policy.read_text(encoding="utf-8")))
    except PolicyError as exc:
        parser.error(f"invalid policy: {exc}")
    except (OSError, UnicodeDecodeError, ValueError):
        parser.error("cannot read the policy file")
    try:
        inputs = load_watch_inputs(
            project=args.project,
            progress=args.progress,
            cutoff=until,
            snapshot_at=snapshot_at,
            policy=policy,
            observations=args.observations,
            db=args.db,
        )
    except (OSError, UnicodeDecodeError, ValueError, sqlite3.Error):
        parser.error("cannot read the lane snapshot")

    watch = classify(inputs, stale_after=args.stale_after_seconds)
    sys.stdout.write(report_json(watch.report()) + "\n" if args.format == "json" else render_text(watch))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
