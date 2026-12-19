"""Enroll or report the seven-day parent cohort from a sealed register, offline and read-only."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib.eval_parent_cohort import enroll, parse_observations, parse_register, register_digest, report
from lib.redact import redact


class _DuplicateField(ValueError):
    pass


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise _DuplicateField
    return record


def _load(path: str, name: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    except _DuplicateField:
        raise ValueError(f"{name} has a duplicate JSON field") from None
    except (OSError, UnicodeError, ValueError):
        raise ValueError(f"{name} is unreadable") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="parent_cohort.py", description="Enroll or report the parent cohort.")
    commands = parser.add_subparsers(dest="command", required=True)
    enroll_parser = commands.add_parser("enroll", help="print the enrolled cohort and the register digest")
    report_parser = commands.add_parser("report", help="score the cohort against independent observations")
    for sub in (enroll_parser, report_parser):
        sub.add_argument("--register", required=True, help="sealed redacted intake register JSON")
        sub.add_argument("--digest", help="refuse unless the register hashes to this digest")
    report_parser.add_argument("--observations", required=True, help="independent observations JSON")
    report_parser.add_argument("--as-of", required=True, help="ISO timestamp to score at")
    args = parser.parse_args(argv)
    try:
        register = parse_register(_load(args.register, "register"))
        digest = register_digest(register)
        if (args.command == "report" or args.digest is not None) and digest != args.digest:
            print("register-digest-mismatch", file=sys.stderr)
            return 2
        enrollment = enroll(register)
        if args.command == "enroll":
            result = asdict(enrollment)
        else:
            observations = parse_observations(_load(args.observations, "observations"), register)
            result = {"register_digest": digest, "report": asdict(report(enrollment, observations, args.as_of))}
        text = json.dumps(result, sort_keys=True, indent=2, allow_nan=False)
    except ValueError as exc:
        print(f"invalid input: {exc}", file=sys.stderr)
        return 2
    if redact(text) != text:
        print("unsafe cohort output", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
