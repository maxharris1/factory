#!/usr/bin/env python3
"""Replay recurring builder failures through Claude Code and grade them with hidden checks."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.eval_agent_replay import CASES, ROOT, SPLITS, Arm, ClaudeRunner, load_cases, run_live, verify_cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["verify", "run"],
                        help="verify checks the graders without a model, run calls the signed-in claude CLI")
    parser.add_argument("--cases", type=Path, default=CASES, help="directory of case files")
    parser.add_argument("--case", action="append", default=[], help="case id (repeatable)")
    parser.add_argument("--split", choices=SPLITS, help="only this split")
    parser.add_argument("--baseline", type=Path, default=ROOT, help="factory checkout for the baseline arm")
    parser.add_argument("--candidate", type=Path, help="second factory checkout with edited skills or brief")
    parser.add_argument("--model", help="exact model id, required by run")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=4, help="cases run at the same time")
    parser.add_argument("--max-runs", type=int, default=60, help="refuse a plan with more model runs than this")
    parser.add_argument("--max-draw-usd", type=float, default=2.0, help="spending limit for one model run")
    parser.add_argument("--timeout", type=int, default=900, help="seconds for one model run")
    args = parser.parse_args(argv)
    if args.action == "run" and not args.model:
        parser.error("run requires --model")
    try:
        cases = load_cases(args.cases, args.case, args.split)
        if args.action == "verify":
            result = verify_cases(cases)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 1 if result["invalid"] else 0
        runner = ClaudeRunner(args.model, args.effort, args.timeout, args.max_draw_usd)
        candidate = Arm("candidate", args.candidate.resolve()) if args.candidate else None
        result = run_live(
            cases, runner, Arm("baseline", args.baseline.resolve()), candidate,
            repeats=args.repeats, jobs=args.jobs, max_runs=args.max_runs,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
