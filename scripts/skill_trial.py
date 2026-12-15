from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.load import load_yaml
from lib.skill_trial import changed, digest, freeze, load_pin, pin


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freeze a preregistered skill comparison without calling a model.")
    parser.add_argument("action", nargs="?", choices=["preview", "check"], default="preview",
                        help="preview freezes and prints; check compares against a pinned preregistration")
    parser.add_argument("--trial", type=Path, required=True,
                        help="YAML with hypothesis, environment, repeats, max_draw_usd, development_ids, cases and "
                             "a replay experiment spec")
    parser.add_argument("--checkout", type=Path, required=True, help="checkout whose skills are digested")
    parser.add_argument("--private", type=Path, help="new private directory for prereg.json; required for check")
    args = parser.parse_args(argv)
    try:
        raw = load_yaml(args.trial.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("expected a trial mapping")
        prereg = freeze(raw, args.checkout)
        if args.action == "check":
            if args.private is None:
                parser.error("check requires --private")
            fields = changed(load_pin(args.private), prereg)
            print(json.dumps({"mode": "check", "comparable": not fields, "changed": fields}, indent=2))
            return 1 if fields else 0
        if args.private is not None:
            pin(prereg, args.private)
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))
    print(json.dumps({"mode": "preview", "prereg_sha256": digest(prereg), "prereg": prereg}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
