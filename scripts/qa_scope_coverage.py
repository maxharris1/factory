#!/usr/bin/env python3
"""Read-only QA scope coverage for one repository and one UTC interval (#6229).

Usage (read-only; writes only to stdout):

    python3 scripts/qa_scope_coverage.py \\
        --project maxharris1/factory \\
        --db snapshot.db \\
        --since 2026-12-08T00:00:00Z \\
        --until 2026-12-15T00:00:00Z

Add `--format json` for deterministic JSON output. See
docs/architecture/qa-scope-coverage.md for the counting and redaction contract.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.qa_lane_diagnosis import parse_utc  # noqa: E402

UNAVAILABLE = "unavailable"
SHORT_HEAD = 10
PR_NUMBER = re.compile(r"[1-9][0-9]*")
FULL_HEAD = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
Key = tuple[str, str, str]


def _read(db_path: Path, repo: str) -> tuple[list[tuple] | None, list[tuple] | None]:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"database snapshot not found: {db_path}")
    sidecars = [Path(f"{resolved}-{suffix}") for suffix in ("wal", "shm", "journal")]
    if not any(path.exists() for path in sidecars):
        return _query(f"{resolved.as_uri()}?mode=ro&immutable=1", repo)
    with tempfile.TemporaryDirectory(prefix="qa-scope-coverage-db-") as tmp:
        copy = Path(tmp) / resolved.name
        shutil.copyfile(resolved, copy)
        for suffix in ("wal", "journal"):
            source = Path(f"{resolved}-{suffix}")
            if source.exists():
                shutil.copyfile(source, Path(f"{copy}-{suffix}"))
        return _query(copy.as_uri(), repo)


def _query(uri: str, repo: str) -> tuple[list[tuple] | None, list[tuple] | None]:
    conn = sqlite3.connect(uri, uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.execute("PRAGMA query_only = ON")
        decisions = None
        if "qa_runs" in tables:
            decisions = conn.execute(
                "SELECT repo, ticket_id, head, started_at, scope, reason FROM qa_runs"
                " WHERE lower(repo) = lower(?)",
                (repo,),
            ).fetchall()
        readies = None
        if "jobs" in tables:
            readies = conn.execute(
                "SELECT repo, ticket_id, head, created_at FROM jobs"
                " WHERE action = 'review' AND head IS NOT NULL AND lower(repo) = lower(?)",
                (repo,),
            ).fetchall()
        return decisions, readies
    finally:
        conn.close()


def _category(scope: str, reason: str | None) -> str:
    if scope != "none":
        return "run"
    if reason in ("qa-not-required", "qa-no-scenarios"):
        return reason
    if reason is not None and reason.startswith("carried:"):
        return "carried"
    return "other"


def _earliest_per_head(rows: Iterable[tuple]) -> dict[Key, tuple]:
    first: dict[Key, tuple] = {}
    for repo, ticket, head, at, *rest in rows:
        key = (str(repo).lower(), str(ticket), str(head))
        if key not in first or float(at) < first[key][0]:
            first[key] = (float(at), *rest)
    return first


def _interval(at: float, since: float, until: float) -> str:
    if at < since:
        return "carried_in"
    return "in_window" if at < until else "after_window"


def _counts(first: dict[Key, tuple], since: float, until: float) -> dict[str, int]:
    counts = {"carried_in": 0, "in_window": 0, "after_window": 0}
    for at, *_ in first.values():
        counts[_interval(at, since, until)] += 1
    return counts


def build_report(db_path: Path, *, repo: str, since: datetime, until: datetime) -> dict:
    decision_rows, ready_rows = _read(db_path, repo)
    lo, hi = since.timestamp(), until.timestamp()
    report: dict = {
        "decisions": UNAVAILABLE,
        "categories": UNAVAILABLE,
        "in_window_heads": UNAVAILABLE,
        "withheld_heads": UNAVAILABLE,
        "expected_attempts": UNAVAILABLE,
    }
    if decision_rows is not None:
        decisions = _earliest_per_head(decision_rows)
        in_window = sorted(
            (key, _category(scope, reason))
            for key, (at, scope, reason) in decisions.items()
            if _interval(at, lo, hi) == "in_window"
        )
        categories: dict[str, int] = {}
        for _, category in in_window:
            categories[category] = categories.get(category, 0) + 1
        report["decisions"] = _counts(decisions, lo, hi)
        report["categories"] = dict(sorted(categories.items()))
        listed = [
            {"pr": ticket, "head": head.lower()[:SHORT_HEAD], "category": category}
            for (_, ticket, head), category in in_window
            if PR_NUMBER.fullmatch(ticket) and FULL_HEAD.fullmatch(head.lower())
        ]
        report["in_window_heads"] = listed
        report["withheld_heads"] = len(in_window) - len(listed)
    if ready_rows is not None:
        report["expected_attempts"] = _counts(_earliest_per_head(ready_rows), lo, hi)
    return report


def render_text(report: dict) -> str:
    lines = ["QA scope coverage"]
    for section in ("decisions", "expected_attempts", "categories", "withheld_heads"):
        value = report[section]
        if isinstance(value, dict):
            value = ", ".join(f"{name}={count}" for name, count in value.items()) or "none"
        lines.append(f"{section}: {value}")
    heads = report["in_window_heads"]
    if isinstance(heads, list):
        lines.extend(f"  #{item['pr']} {item['head']} {item['category']}" for item in heads)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True, help="Repository slug (owner/repo).")
    parser.add_argument("--db", type=Path, required=True, help="Frozen Factory SQLite snapshot opened read-only.")
    parser.add_argument("--since", required=True, help="Window start, inclusive (UTC ISO-8601).")
    parser.add_argument("--until", required=True, help="Window end, exclusive (UTC ISO-8601).")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        since, until = parse_utc(args.since), parse_utc(args.until)
        if since >= until:
            raise ValueError("--since must be earlier than --until")
        report = build_report(args.db, repo=args.project, since=since, until=until)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
