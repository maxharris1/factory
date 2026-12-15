"""Aggregate handoff usage by format, role and attempt from a frozen Factory snapshot, offline.

Usage, by a trusted operator with access to the database:

    sqlite3 "$ORCH_DB" ".backup /tmp/orch-snapshot.db"
    python3 scripts/handoff_usage.py --db /tmp/orch-snapshot.db --project OWNER/REPO \\
        --since 2026-12-01T00:00:00Z --until 2026-12-15T00:00:00Z --out handoff-usage.json

The snapshot is opened read-only and immutable; a snapshot with a pending WAL is refused.
Output is sorted JSON: totals, coverage, groups by stratum (harness, model, effort, risk,
task type, revision, role, initial or later attempt) and format, unmatched strata and the
count of work with both compact and legacy attempts. Share the JSON, never the database.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.eval_handoff_usage import collect  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    text = json.dumps(collect(args.db, args.project, args.since, args.until), sort_keys=True, indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
