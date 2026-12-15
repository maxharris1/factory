from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import yaml

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.eval_corpus import EvalCorpusError
from lib.load import load_yaml
from lib.reviewer_pilot import preview, run
from lib.reviewer_trial import ReviewAdapter
from scripts.review_cohort import _calibration, _check_outputs
from scripts.route_trial_report import parse_spec


def main(argv: list[str] | None = None, *, adapters: tuple[ReviewAdapter, ...] = ()) -> int:
    parser = argparse.ArgumentParser(description="Pin a reviewer pilot or run it with caller-supplied review adapters.")
    parser.add_argument("action", nargs="?", choices=["preview", "run"], default="preview")
    parser.add_argument("--launch", action="store_true", help="allow reviews on run (no production adapters enabled)")
    parser.add_argument("--spare-capacity", action="store_true", help="attest spare review capacity")
    parser.add_argument("--spec", type=Path, required=True,
                        help="route trial YAML or JSON with Claude and Codex harness/model routes and shadow_experiment")
    parser.add_argument("--db", type=Path, required=True, help="standalone Factory snapshot")
    parser.add_argument("--history", type=Path, required=True, help="first-review history JSONL")
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--calibration", type=Path, help="JSON list of controls to exclude")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--max-cost-usd", type=float, required=True, help="per-review ceiling")
    parser.add_argument("--private", type=Path, required=True, help="private pilot directory, new for preview")
    args = parser.parse_args(argv)
    try:
        _check_outputs(args.checkout, args.db, args.private, None)
        raw = load_yaml(args.spec.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("expected a route trial spec")
        inputs = dict(
            spec=parse_spec(raw), db=args.db, history=args.history, checkout=args.checkout,
            max_cost_usd=args.max_cost_usd, calibration=_calibration(args.calibration),
            since=args.since, until=args.until,
        )
        if args.action == "run":
            report = run(**inputs, directory=args.private, adapters=adapters, launch=args.launch,
                         capacity=lambda: args.spare_capacity)
        else:
            plan = preview(**inputs)
            plan.pin(args.private)
            report = plan.summary()
    except (EvalCorpusError, OSError, ValueError, sqlite3.Error, yaml.YAMLError) as error:
        parser.error(str(error))
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
