from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import epoch, eval_corpus, eval_report, eval_route_outcomes, eval_route_trace, report_measures
from lib.handoff import matching_head

COMPARISON_VERSION = 1
FIRST_REVIEW_FOLLOWUP_SECONDS = 6 * 3600
MERGE_FOLLOWUP_SECONDS = 12 * 3600
ORCH_TABLES = frozenset({"jobs", "job_telemetry", "job_exposure", "decisions"})
INTAKE_RULE = (
    "Delivery: one row per assigned initiative (split parts folded) from route outcomes at the cutoff. "
    "PR-level: one row per (repo, ticket) whose first dated job falls in the window."
)


def _verdicts(connection, tables: set[str], cutoff: float) -> dict[tuple[str, str], list[dict[str, Any]]]:
    accepted = eval_report._scorecard_verdicts(connection, tables)
    if not accepted or not {"head", "posted_at"} <= eval_report._columns(connection, "verdict_heads"):
        return {}
    # _scorecard_verdicts numbers each row by its position in this ordering and returns no head.
    order = f"posted_at IS NULL, {epoch.sql('posted_at')}, rowid"
    rows = connection.execute(f"SELECT comment_id, head FROM verdict_heads ORDER BY {order}").fetchall()
    receipts = [
        f"SELECT lower(repo), ticket_id, comment_id, {epoch.sql(column)} FROM {table}"
        for table, column in (("handled_times", "handled_at"), ("verdict_acceptances", "accepted_at"))
        if table in tables
    ]
    received: dict[tuple[str, str, str], float] | None = None
    if receipts:
        received = {}
        for repo, tid, cid, at in connection.execute(" UNION ALL ".join(receipts)):
            if at is not None:
                key = (str(repo), str(tid), str(cid))
                received[key] = min(at, received.get(key, at))
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, verdicts in accepted.items():
        kept = []
        for v in verdicts:
            comment_id, head = rows[v.sequence]
            if v.posted is None or v.posted > cutoff:
                continue
            if received is not None:
                received_at = received.get((*key, str(comment_id)))
                if received_at is None or received_at > cutoff:
                    continue
            kept.append({"comment_id": str(comment_id), "head": head, "approved": v.approved, "posted_at": v.posted})
        out[key] = kept
    return out


def _first_review(
    submissions: list[tuple[float, str | None]], verdicts: list[dict[str, Any]], cutoff: float
) -> tuple[str, dict[str, Any] | None]:
    if not submissions:
        return "not-submitted", None
    first_at, first_head = submissions[0]
    deadline = first_at + FIRST_REVIEW_FOLLOWUP_SECONDS
    if deadline > cutoff:
        return "censored", None
    first = next((v for v in verdicts if first_at <= v["posted_at"] <= deadline), None)
    if first_head is None:
        return "unknown", first
    if first is not None and matching_head(first["head"], first_head):
        return "exact-head", first
    if first is not None or any(
        at <= deadline and not matching_head(head or "", first_head) for at, head in submissions[1:]
    ):
        return "head-changed", first
    return "no-timely-verdict", None


def _merge(start: float, merged_at: float | None, cutoff: float) -> str:
    deadline = start + MERGE_FOLLOWUP_SECONDS
    if deadline > cutoff:
        return "censored"
    return "merged" if merged_at is not None and merged_at <= deadline else "not-merged"


def _counts(values: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for value in values:
        counts[value] += 1
    return dict(sorted(counts.items()))


def _pr_rows(connection, projects: list[str], window, cutoff: float, exclusions: dict[str, int]) -> list[dict[str, Any]]:
    tables = {str(r[0]) for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    schema = report_measures.snapshot_schema(connection)
    moves = {
        key: bounded
        for key, rows in report_measures.ticket_moves(connection, schema).items()
        if (bounded := [m for m in rows if m[1] <= cutoff])
    }
    merges = {key: next((at for state, at in rows if state == "merged"), None) for key, rows in moves.items()}
    verdicts = _verdicts(connection, tables, cutoff)
    head_col = "head" if "head" in schema.get("jobs", set()) else "NULL"
    starts: dict[tuple[str, str], float] = {}
    submissions: dict[tuple[str, str], list[tuple[float, str | None]]] = defaultdict(list)
    marks = ", ".join("?" for _ in projects)
    for repo, tid, action, created, head in connection.execute(
        f"SELECT lower(repo), ticket_id, action, epoch(created_at), {head_col} FROM jobs "
        f"WHERE lower(repo) IN ({marks}) ORDER BY epoch(created_at) IS NULL, epoch(created_at), id",
        projects,
    ):
        if created is None:
            exclusions["job-undated"] += 1
            continue
        if created > cutoff or action not in eval_route_trace.ROLES:
            continue
        key = (str(repo), str(tid))
        starts.setdefault(key, created)
        if action == "review":
            submissions[key].append((created, head))
    rows = []
    for key, start in sorted(starts.items()):
        if not window.contains(start):
            continue
        subs = submissions.get(key, [])
        row: dict[str, Any] = {
            "repo": key[0],
            "ticket": key[1],
            "link": f"https://github.com/{key[0]}/pull/{key[1]}",
            "start_at": start,
            "first_head": subs[0][1] if subs else None,
            "first_submitted_at": subs[0][0] if subs else None,
            "latest_head": subs[-1][1] if subs else None,
            "latest_submitted_at": subs[-1][0] if subs else None,
            "submissions": len(subs),
            "merged_at": merges.get(key),
        }
        row["first_review"], row["first_verdict"] = _first_review(subs, verdicts.get(key, []), cutoff)
        row["merge"] = _merge(start, row["merged_at"], cutoff)
        rows.append(row)
    return rows


def _denominator(outcomes: list[str], hit: str, excluded: frozenset[str]) -> dict[str, Any]:
    counts = _counts(outcomes)
    eligible = sum(n for outcome, n in counts.items() if outcome not in excluded)
    return {"eligible": eligible, "numerator": counts.get(hit, 0), "outcomes": counts}


def build(
    db: Path,
    projects: list[str] | None,
    *,
    since: str | None,
    until: str | None,
    cutoff: str,
    maturity_seconds: int = eval_route_outcomes.DEFAULT_MATURITY_SECONDS,
) -> dict[str, Any]:
    window = eval_report.metric_window(since, until)
    clock = eval_report._bound(cutoff, "--cutoff").timestamp()
    if window.until is not None and clock < window.until:
        raise eval_report.EvalError("--cutoff must not be before --until")
    report = eval_route_outcomes.from_snapshot(
        db, projects, since=since, until=until, cutoff=cutoff,
        allocation_unit="initiative", maturity_seconds=maturity_seconds,
    )
    exclusions: dict[str, int] = defaultdict(int)
    initiatives = []
    for unit in sorted(report.units, key=lambda u: (u.project, u.unit_id)):
        if not unit.assigned:
            exclusions["initiative-unassigned"] += 1
            continue
        initiatives.append({
            "project": unit.project,
            "initiative": unit.unit_id,
            "work_keys": sorted(unit.work_keys),
            "delivery_status": unit.delivery_status,
            "verified_delivery": unit.verified_delivery,
        })
    for item in report.unresolved:
        exclusions[f"unresolved-{item.reason}"] += 1
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        epoch.register(connection)
        selected = (
            sorted({p.lower() for p in projects})
            if projects is not None
            else eval_route_outcomes._snapshot_projects(connection, report_measures.snapshot_schema(connection))
        )
        tables = {str(r[0]) for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        prs = _pr_rows(connection, selected, window, clock, exclusions) if "jobs" in tables else []
    ledger: dict[str, Any] = {
        "manifest": {
            "source": {
                "file": db.name,
                "sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
                "kind": "orch-snapshot" if ORCH_TABLES <= tables else "github-replay",
            },
            "clock": cutoff,
            "since": since,
            "until": until,
            "projects": selected,
            "comparison_version": COMPARISON_VERSION,
            "maturity_seconds": maturity_seconds,
            "first_review_followup_seconds": FIRST_REVIEW_FOLLOWUP_SECONDS,
            "merge_followup_seconds": MERGE_FOLLOWUP_SECONDS,
            "intake": {"rule": INTAKE_RULE, "initiatives": len(initiatives), "prs": len(prs)},
            "exclusions": [{"reason": r, "count": n} for r, n in sorted(exclusions.items())],
        },
        "denominators": {
            "delivery": {
                "initiatives": len(initiatives),
                "verified": sum(1 for row in initiatives if row["verified_delivery"]),
                "by_status": _counts(row["delivery_status"] for row in initiatives),
            },
            "first_review": _denominator(
                [row["first_review"] for row in prs], "exact-head", frozenset({"not-submitted", "censored", "unknown"})
            ),
            "merge": _denominator([row["merge"] for row in prs], "merged", frozenset({"censored"})),
        },
        "initiatives": initiatives,
        "prs": prs,
    }
    ledger["manifest"]["ledger_sha256"] = hashlib.sha256(_canonical(ledger).encode()).hexdigest()
    return ledger


def _canonical(ledger: dict[str, Any]) -> str:
    return json.dumps(ledger, sort_keys=True, allow_nan=False, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freeze the factory outcome scorecard cohort from a standalone snapshot.")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--project", action="append")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--maturity-seconds", type=int, default=eval_route_outcomes.DEFAULT_MATURITY_SECONDS)
    args = parser.parse_args(argv)
    try:
        ledger = build(
            args.db, args.project, since=args.since, until=args.until, cutoff=args.cutoff,
            maturity_seconds=args.maturity_seconds,
        )
    except (eval_report.EvalError, eval_corpus.EvalCorpusError, eval_route_outcomes.EvalRouteOutcomesError) as exc:
        print(exc, file=sys.stderr)
        return 2
    print(json.dumps(ledger, sort_keys=True, allow_nan=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
