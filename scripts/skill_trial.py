from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.experiment_spec import parse_experiment_spec
from lib.load import load_yaml
from lib.skill_trial import changed, digest, freeze, import_draws, load_pin, pin, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freeze or score a skill comparison without calling a model.")
    parser.add_argument("action", nargs="?", choices=["preview", "check", "import"], default="preview",
                        help="preview freezes the trial, check verifies the pin, import scores captured draws")
    parser.add_argument("--trial", type=Path, required=True,
                        help="YAML with hypothesis, environment, repeats, max_draw_usd, development_ids, cases and "
                             "a replay experiment spec")
    parser.add_argument("--checkout", type=Path, required=True, help="checkout whose skills are digested")
    parser.add_argument("--private", type=Path, help="new pin directory for preview, existing pin for check or import")
    parser.add_argument("--evidence", type=Path, help="captured draws in JSONL format for import")
    args = parser.parse_args(argv)
    if args.action != "preview" and args.private is None:
        parser.error(f"{args.action} requires --private")
    if args.action == "import" and args.evidence is None:
        parser.error("import requires --evidence")
    if args.action != "import" and args.evidence is not None:
        parser.error("--evidence requires import")
    try:
        raw = load_yaml(args.trial.read_text(encoding="utf-8"))
        prereg = freeze(raw, args.checkout)
        if args.action == "preview":
            if args.private is not None:
                pin(prereg, args.private)
            print(json.dumps({"mode": "preview", "prereg_sha256": digest(prereg), "prereg": prereg}, indent=2))
            return 0

        pinned = load_pin(args.private)
        fields = changed(pinned, prereg)
        if args.action == "check":
            print(json.dumps({"mode": "check", "comparable": not fields, "changed": fields}, indent=2))
            return 1 if fields else 0
        if fields:
            parser.error(f"blocked: changed preregistration: {', '.join(fields)}")
        draws = import_draws(pinned, args.evidence)
        result = report(pinned, draws, spec=parse_experiment_spec(raw["experiment"]))
        print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
