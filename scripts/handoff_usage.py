from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import eval_corpus, eval_handoff_usage

OPERATOR_HELP = f"""
A trusted operator can run these commands from the Factory checkout.
Set PROJECT to OWNER/REPO and keep the standalone snapshot private.

    umask 077
    SNAPSHOT=$(mktemp)
    OUT=handoff-usage.json
    sqlite3 -readonly "$ORCH_DB" ".backup '$SNAPSHOT'"
    {eval_handoff_usage.reproduce("2026-12-01T00:00:00Z", "2026-12-15T00:00:00Z")}

The report reads the snapshot offline and refuses a pending WAL. Share only the JSON.
Use comparisons for individual strata and sequence_comparisons for work with matching
sets of strata. Negative deltas mean lower observed usage per work item for compact
handoffs. Incomplete coverage yields no delta.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Aggregate handoff usage by format, role and attempt from a frozen Factory snapshot.",
        epilog=OPERATOR_HELP, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.out and args.out.exists() and args.out.samefile(args.db):
            parser.error("--out must be separate from the snapshot")
        result = eval_handoff_usage.collect(args.db, args.project, args.since, args.until)
        text = json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n"
        if args.out:
            args.out.write_text(text, encoding="utf-8", newline="\n")
        else:
            sys.stdout.write(text)
    except eval_corpus.EvalCorpusError:
        parser.error("use a standalone snapshot without a pending WAL")
    except (OSError, sqlite3.Error, ValueError):
        parser.error("check the snapshot, project, UTC bounds and output destination")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
