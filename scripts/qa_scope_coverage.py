#!/usr/bin/env python3
"""Read-only QA scope coverage for one repository and one UTC interval (#6229).

Usage (read-only; writes only to stdout):

    python3 scripts/qa_scope_coverage.py \\
        --project maxharris1/factory \\
        --db snapshot.db \\
        --since 2026-12-08T00:00:00Z \\
        --until 2026-12-15T00:00:00Z

Add `--as-of <UTC>` to read exposure observed before another cutoff than
`--until`, and `--format json` for deterministic JSON output. See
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
from typing import NamedTuple

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.qa_cloud import BRIEF_REFUSED  # noqa: E402
from lib.qa_lane_diagnosis import parse_utc  # noqa: E402

UNAVAILABLE = "unavailable"
SHORT_HEAD = 10
PR_NUMBER = re.compile(r"[1-9][0-9]*")
FULL_HEAD = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
Key = tuple[str, str, str]
REPORT_KEYS = (
    "categories", "decisions", "expected_attempts", "exposure", "exposure_as_of", "in_window_heads", "join",
    "unjoined_heads", "withheld_heads",
)


DECISION_COLUMNS = {"repo", "ticket_id", "head", "started_at"}
READY_COLUMNS = {"repo", "ticket_id", "head", "created_at", "action"}
WAIVER_COLUMNS = {"repo", "ticket_id", "head"}
LANE_COLUMNS = {"run_id", "launch_called_at", "reason"}
EXPOSURE_COLUMNS = LANE_COLUMNS | {"runner", "state"}
LAUNCHED_LANE = (
    "qa_lanes.launch_called_at IS NOT NULL"
    " AND (qa_lanes.reason IS NULL OR qa_lanes.reason NOT LIKE 'launch-failed:%')"
)
LAUNCHED = f"EXISTS (SELECT 1 FROM qa_lanes WHERE qa_lanes.run_id = qa_runs.run_id AND {LAUNCHED_LANE})"
LANE_OUTCOMES = {"reported": "succeeded", "gap": "failed", "dropped": "failed", "timed-out": "failed"}
PROVIDER_NAME = re.compile(r"[a-z]+(-[a-z]+)*")
UNLISTED_PROVIDER = "unlisted"


class Snapshot(NamedTuple):
    decisions: list[tuple] | None
    readies: list[tuple] | None
    waivers: list[tuple] | None
    lanes: list[tuple] | None
    missing: frozenset[str]


def _read(db_path: Path, repo: str) -> Snapshot:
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


def _query(uri: str, repo: str) -> Snapshot:
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        columns = {
            table: {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for table in ("qa_runs", "qa_lanes", "jobs", "qa_waivers")
        }
        runs = columns["qa_runs"]
        missing = frozenset(name for name in ("scope", "reason", "patch_id", "state") if name not in runs) | (
            {"finished_at"} - columns["qa_lanes"]
        )
        decisions = None
        if DECISION_COLUMNS <= runs:
            launched = LAUNCHED if "run_id" in runs and LANE_COLUMNS <= columns["qa_lanes"] else "NULL"
            optional = ", ".join(name if name in runs else "NULL" for name in ("scope", "reason", "patch_id", "state"))
            decisions = conn.execute(
                f"SELECT repo, ticket_id, head, started_at, {optional}, {launched}"
                " FROM qa_runs WHERE lower(repo) = lower(?)",
                (repo,),
            ).fetchall()
        readies = None
        if READY_COLUMNS <= columns["jobs"]:
            readies = conn.execute(
                "SELECT repo, ticket_id, head, created_at FROM jobs"
                " WHERE action = 'review' AND head IS NOT NULL AND lower(repo) = lower(?)",
                (repo,),
            ).fetchall()
        waivers = None
        if WAIVER_COLUMNS <= columns["qa_waivers"]:
            waivers = conn.execute(
                "SELECT repo, ticket_id, head FROM qa_waivers WHERE lower(repo) = lower(?)", (repo,)
            ).fetchall()
        lanes = None
        if DECISION_COLUMNS | {"run_id"} <= runs and EXPOSURE_COLUMNS <= columns["qa_lanes"]:
            finished = "qa_lanes.finished_at" if "finished_at" in columns["qa_lanes"] else "NULL"
            agent = "qa_lanes.agent_id IS NOT NULL" if "agent_id" in columns["qa_lanes"] else "NULL"
            lanes = conn.execute(
                "SELECT qa_runs.repo, qa_runs.ticket_id, qa_runs.head, qa_lanes.runner, qa_lanes.state,"
                f" qa_lanes.launch_called_at, qa_lanes.reason, {finished}, {agent}"
                " FROM qa_lanes JOIN qa_runs ON qa_lanes.run_id = qa_runs.run_id"
                " WHERE lower(qa_runs.repo) = lower(?)",
                (repo,),
            ).fetchall()
        return Snapshot(decisions, readies, waivers, lanes, missing)
    finally:
        conn.close()


def _key(repo: object, ticket: object, head: object) -> Key:
    return str(repo).lower(), str(ticket), str(head).lower()


def _by_head(rows: Iterable[tuple]) -> dict[Key, list[tuple]]:
    grouped: dict[Key, list[tuple]] = {}
    for repo, ticket, head, at, *rest in rows:
        grouped.setdefault(_key(repo, ticket, head), []).append((float(at), *rest))
    return {key: sorted(items, key=lambda item: item[0]) for key, items in grouped.items()}


def _category(rows: list[tuple], missing: frozenset[str]) -> str:
    _, scope, reason, patch_id, _, _ = rows[0]
    if "scope" in missing:
        return "scope-unavailable"
    if scope == "none":
        if "reason" in missing:
            return "scope-unavailable"
        if reason == "qa-no-scenarios":
            if "patch_id" in missing:
                return "no-scenarios-unavailable"
            return "no-scenarios-scope-changed" if patch_id else "no-scenarios-diff-unavailable"
        if reason == "qa-not-required":
            return reason
        if reason is not None and reason.startswith("carried:"):
            return "carried"
        return "other"
    runs = [row for row in rows if row[1] != "none"]
    if "state" in missing:
        return "launch-unavailable"
    if all(state in ("cancelled", "stale") for *_, state, _ in runs):
        return "cancelled"
    if any(launched is None for *_, launched in runs):
        return "launch-unavailable"
    if any(launched for *_, launched in runs):
        return "launched"
    if any(state in ("queued", "running") for *_, state, _ in runs):
        return "pending"
    return "launch-failed"


def _interval(at: float, since: float, until: float) -> str:
    if at < since:
        return "carried_in"
    return "in_window" if at < until else "after_window"


def _counts(grouped: dict[Key, list[tuple]], since: float, until: float) -> dict[str, int]:
    counts = {"carried_in": 0, "in_window": 0, "after_window": 0}
    for rows in grouped.values():
        counts[_interval(rows[0][0], since, until)] += 1
    return counts


def _in_window(grouped: dict[Key, list[tuple]], since: float, until: float) -> set[Key]:
    return {key for key, rows in grouped.items() if _interval(rows[0][0], since, until) == "in_window"}


def _listable(key: Key) -> bool:
    _, ticket, head = key
    return bool(PR_NUMBER.fullmatch(ticket) and FULL_HEAD.fullmatch(head))


def _join(decisions: dict, readies: dict, waiver_rows: list[tuple] | None, since: float, until: float) -> tuple:
    ready_keys = _in_window(readies, since, until)
    decision_keys = _in_window(decisions, since, until)
    ready_only = ready_keys - decisions.keys()
    waived = set() if waiver_rows is None else ready_only & {_key(*row) for row in waiver_rows}
    buckets = {
        "ready_and_decision": (ready_keys | decision_keys) & readies.keys() & decisions.keys(),
        "ready_without_decision": ready_only - waived,
        "decision_without_ready": decision_keys - readies.keys(),
    }
    counts: dict = {name: len(keys) for name, keys in buckets.items()}
    counts["waived"] = UNAVAILABLE if waiver_rows is None else len(waived)
    unjoined = [
        {"pr": key[1], "head": key[2][:SHORT_HEAD], "bucket": bucket}
        for key, bucket in sorted(
            (key, bucket) for bucket in ("ready_without_decision", "decision_without_ready") for key in buckets[bucket]
        )
        if _listable(key)
    ]
    return counts, unjoined


def _provider(runner: object) -> str:
    name = str(runner)
    return name if len(name) <= 32 and PROVIDER_NAME.fullmatch(name) else UNLISTED_PROVIDER


def _failed_launch(reason: object) -> bool:
    return isinstance(reason, str) and reason.lower().startswith("launch-failed:")


def _tally(attempts: Iterable[tuple[object, str]]) -> dict:
    providers: dict[str, dict] = {}
    for runner, outcome in attempts:
        row = providers.setdefault(_provider(runner), {"attempts": 0, "succeeded": 0, "failed": 0, "unsettled": 0})
        row["attempts"] += 1
        row[outcome] += 1
    for row in providers.values():
        settled = row["succeeded"] + row["failed"]
        row["success_rate"] = round(row["succeeded"] / settled, 4) if settled else None
        row["failure_rate"] = round(row["failed"] / settled, 4) if settled else None
    launches = sum(row["attempts"] for row in providers.values())
    return {"launches": launches, "providers": dict(sorted(providers.items())), "winner": None}


def _exposure(lanes: list[tuple], launched: set[Key]) -> dict:
    return _tally(
        (runner, LANE_OUTCOMES.get(state, "unsettled"))
        for repo, ticket, head, runner, state, called, reason, _, _ in lanes
        if called is not None and _key(repo, ticket, head) in launched and not _failed_launch(reason)
    )


def _never_launched(state: object, reason: object, agent: object, finished: object, cutoff: float) -> bool:
    if reason == BRIEF_REFUSED:
        return True
    if _failed_launch(reason):
        return finished is not None and float(finished) < cutoff
    return state == "launching" or (agent == 0 and state != "reported")


def _exposure_as_of(lanes: list[tuple], cohort: set[Key], cutoff: float) -> dict:
    attempts = []
    unavailable = 0
    for repo, ticket, head, runner, state, called, reason, finished, agent in lanes:
        if _key(repo, ticket, head) not in cohort:
            continue
        if called is None:
            unavailable += not _never_launched(state, reason, agent, finished, cutoff)
            continue
        if float(called) >= cutoff:
            continue
        if finished is None:
            if _failed_launch(reason) or state in LANE_OUTCOMES:
                unavailable += 1
            else:
                attempts.append((runner, "unsettled"))
        elif float(finished) >= cutoff:
            attempts.append((runner, "unsettled"))
        elif not _failed_launch(reason):
            attempts.append((runner, LANE_OUTCOMES.get(state, "unsettled")))
    exposure = _tally(attempts)
    exposure["timing_unavailable"] = unavailable
    return exposure


def build_report(db_path: Path, *, repo: str, since: datetime, until: datetime,
                 as_of: datetime | None = None) -> dict:
    snapshot = _read(db_path, repo)
    lo, hi = since.timestamp(), until.timestamp()
    cutoff = hi if as_of is None else as_of.timestamp()
    report: dict = dict.fromkeys(REPORT_KEYS, UNAVAILABLE)
    decisions = readies = None
    if snapshot.decisions is not None:
        decisions = _by_head(snapshot.decisions)
        in_window = sorted((key, _category(decisions[key], snapshot.missing)) for key in _in_window(decisions, lo, hi))
        categories: dict[str, int] = {}
        for _, category in in_window:
            categories[category] = categories.get(category, 0) + 1
        report["decisions"] = _counts(decisions, lo, hi)
        report["categories"] = dict(sorted(categories.items()))
        listed = [
            {"pr": key[1], "head": key[2][:SHORT_HEAD], "category": category}
            for key, category in in_window
            if _listable(key)
        ]
        report["in_window_heads"] = listed
        report["withheld_heads"] = len(in_window) - len(listed)
        if snapshot.lanes is not None and categories.keys().isdisjoint({"launch-unavailable", "scope-unavailable"}):
            launched = {key for key, category in in_window if category == "launched"}
            report["exposure"] = _exposure(snapshot.lanes, launched)
        if snapshot.lanes is not None and "finished_at" not in snapshot.missing:
            report["exposure_as_of"] = _exposure_as_of(snapshot.lanes, {key for key, _ in in_window}, cutoff)
    if snapshot.readies is not None:
        readies = _by_head(snapshot.readies)
        report["expected_attempts"] = _counts(readies, lo, hi)
    if decisions is not None and readies is not None:
        report["join"], report["unjoined_heads"] = _join(decisions, readies, snapshot.waivers, lo, hi)
    return report


def _detail(items: object, label: str) -> list[str]:
    if not isinstance(items, list):
        return []
    return [f"  #{item['pr']} {item['head']} {item[label]}" for item in items]


def _rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def _exposure_lines(label: str, exposure: object) -> list[str]:
    if not isinstance(exposure, dict):
        return [f"{label}: {exposure}"]
    unavailable = exposure.get("timing_unavailable")
    timing = f" timing_unavailable={unavailable}" if unavailable else ""
    if not exposure["launches"] and not timing:
        return [f"{label}: no exposure (0 launches)"]
    lines = [f"{label}: launches={exposure['launches']}{timing}"]
    for name, row in exposure["providers"].items():
        lines.append(
            f"  {name} attempts={row['attempts']} reported={row['succeeded']} not_reported={row['failed']}"
            f" unsettled={row['unsettled']} reported_rate={_rate(row['success_rate'])}"
            f" not_reported_rate={_rate(row['failure_rate'])}"
        )
    return lines


def render_text(report: dict) -> str:
    lines = ["QA scope coverage"]
    for section in ("decisions", "expected_attempts", "categories", "withheld_heads", "join"):
        value = report[section]
        if isinstance(value, dict):
            value = ", ".join(f"{name}={count}" for name, count in value.items()) or "none"
        lines.append(f"{section}: {value}")
        if section == "withheld_heads":
            lines.extend(_detail(report["in_window_heads"], "category"))
    lines.extend(_detail(report["unjoined_heads"], "bucket"))
    lines.extend(_exposure_lines("exposure (cohort)", report["exposure"]))
    lines.extend(_exposure_lines("exposure (as of cutoff)", report["exposure_as_of"]))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True, help="Repository slug (owner/repo).")
    parser.add_argument("--db", type=Path, required=True, help="Frozen Factory SQLite snapshot opened read-only.")
    parser.add_argument("--since", required=True, help="Window start, inclusive (UTC ISO-8601).")
    parser.add_argument("--until", required=True, help="Window end, exclusive (UTC ISO-8601).")
    parser.add_argument("--as-of", help="Exposure cutoff, exclusive (UTC ISO-8601); defaults to --until.")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        since, until = parse_utc(args.since), parse_utc(args.until)
        if since >= until:
            raise ValueError("--since must be earlier than --until")
        as_of = None if args.as_of is None else parse_utc(args.as_of)
        report = build_report(args.db, repo=args.project, since=since, until=until, as_of=as_of)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.format == "json":
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
