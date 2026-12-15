#!/usr/bin/env python3
"""Run deterministic offline builder-challenge rehearsals with zero worker calls and no prompt changes."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.eval_builder_challenge import REHEARSAL_SCENARIOS, rehearse_offline  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--scenario",
        action="append",
        choices=REHEARSAL_SCENARIOS,
        help="Rehearsal scenario to run (repeatable; defaults to all offline scenarios).",
    )
    mode.add_argument(
        "--list-scenarios",
        action="store_true",
        help="List available offline rehearsal scenarios as JSON and exit.",
    )
    args = parser.parse_args(argv)
    if args.list_scenarios:
        print(json.dumps({"scenarios": list(REHEARSAL_SCENARIOS)}, indent=2, sort_keys=True))
        return 0
    payload = rehearse_offline(args.scenario)
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
