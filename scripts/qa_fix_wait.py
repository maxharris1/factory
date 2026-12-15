from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import eval_corpus, eval_qa_fix_wait

OPERATOR_HELP = """
A trusted operator can run these commands from the Factory checkout.
Set PROJECT to OWNER/REPO, give each builder harness its configured slot count,
and keep the standalone snapshot private.

    umask 077
    SNAPSHOT=$(mktemp)
    OUT=qa-fix-wait.json
    sqlite3 -readonly "$ORCH_DB" ".backup '$SNAPSHOT'"
    python3 scripts/qa_fix_wait.py --db "$SNAPSHOT" --project "$PROJECT" \\
        --since 2026-12-01T00:00:00Z --until 2026-12-15T00:00:00Z --slots claude=2 --out "$OUT"

The report reads the snapshot offline and refuses a pending WAL. Share only the JSON.
recommendation.decision is warranted, not-warranted or withheld; reasons name what
is missing. --controls prints only the known-answer controls and refuses snapshot arguments.
"""


def _slots(value: str) -> tuple[str, int]:
    harness, _, count = value.partition("=")
    if not harness or not count.isdigit():
        raise argparse.ArgumentTypeError("use HARNESS=N with N >= 0")
    return harness, int(count)


def _write(text: str, out: Path | None) -> None:
    if out:
        out.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Estimate whether a shorter QA wait after REVISE warrants a prospective test.",
        epilog=OPERATOR_HELP, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", type=Path)
    parser.add_argument("--project")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--slots", type=_slots, action="append", default=[], metavar="HARNESS=N")
    parser.add_argument("--controls", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.controls:
        if given := [flag for flag in ("db", "project", "since", "until", "slots") if getattr(args, flag)]:
            parser.error("--controls takes no snapshot arguments: " + ", ".join(f"--{flag}" for flag in given))
        _write(json.dumps(eval_qa_fix_wait.controls(), sort_keys=True, indent=2) + "\n", args.out)
        return 0
    if missing := [flag for flag in ("db", "project", "since", "until") if getattr(args, flag) is None]:
        parser.error("required without --controls: " + ", ".join(f"--{flag}" for flag in missing))
    try:
        if args.out and args.out.exists() and args.out.samefile(args.db):
            parser.error("--out must be separate from the snapshot")
        result = eval_qa_fix_wait.collect(args.db, args.project, args.since, args.until, dict(args.slots))
        _write(json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n", args.out)
    except eval_corpus.EvalCorpusError:
        parser.error("use a standalone snapshot without a pending WAL")
    except (OSError, sqlite3.Error, ValueError):
        parser.error("check the snapshot, project, UTC bounds and output destination")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
