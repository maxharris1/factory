from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable, NamedTuple

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import (
    epoch, eval_corpus, eval_handoff_usage, eval_report, eval_route_outcomes, eval_route_trace, report_measures,
)
from lib.handoff import matching_head

COMPARISON_VERSION = 2
FIRST_REVIEW_FOLLOWUP_SECONDS = 6 * 3600
MERGE_FOLLOWUP_SECONDS = 12 * 3600
ORCH_TABLES = frozenset({"jobs", "job_telemetry", "job_exposure", "decisions"})
INTAKE_RULE = (
    "Delivery: one row per assigned initiative (split parts folded) from route outcomes at the cutoff. "
    "PR-level: one row per (repo, ticket) whose first dated job falls in the window. "
    "Usage includes all attempts through cutoff for assigned initiatives, including their split parents."
)


def _verdicts(connection, tables: set[str], cutoff: float) -> dict[tuple[str, str], list[dict[str, Any]]]:
    accepted = eval_report._scorecard_verdicts(connection, tables)
    columns = eval_report._columns(connection, "verdict_heads")
    if not accepted or "posted_at" not in columns:
        return {}
    # _scorecard_verdicts numbers each row by its position in this ordering and returns no head.
    order = f"posted_at IS NULL, {epoch.sql('posted_at')}, rowid"
    fields = ", ".join(col if col in columns else "NULL" for col in ("head", "review_round"))
    rows = connection.execute(f"SELECT comment_id, {fields} FROM verdict_heads ORDER BY {order}").fetchall()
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
            comment_id, head, number = rows[v.sequence]
            if v.posted is None or v.posted > cutoff:
                continue
            if received is not None:
                received_at = received.get((*key, str(comment_id)))
                if received_at is None or received_at > cutoff:
                    continue
            kept.append({
                "comment_id": str(comment_id), "head": head, "approved": v.approved, "posted_at": v.posted,
                "round": number if isinstance(number, int) and number > 0 else len(kept) + 1,
            })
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
    if first_head is None or (first is not None and not first["head"]):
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


class _Job(NamedTuple):
    id: str
    action: str
    created: float | None
    head: str | None
    retry: bool | None


def _jobs(connection, schema, projects, cutoff, exclusions) -> dict[report_measures.Key, list[_Job]]:
    columns = schema.get("jobs", set())
    if not {"id", "repo", "ticket_id", "action"} <= columns:
        return {}
    optional = ", ".join(col if col in columns else "NULL" for col in ("head", "attempt", "detail"))
    created_col = "epoch(created_at)" if "created_at" in columns else "NULL"
    jobs = defaultdict(list)
    marks = ", ".join("?" for _ in projects)
    for repo, tid, jid, action, created, head, attempt, detail in connection.execute(
        f"SELECT lower(repo), ticket_id, id, action, {created_col} AS instant, {optional} FROM jobs "
        f"WHERE lower(repo) IN ({marks}) ORDER BY instant IS NULL, instant, id",
        projects,
    ):
        if action not in eval_route_trace.ROLES or (created is not None and created > cutoff):
            continue
        if created is None:
            exclusions["job-undated"] += 1
            retry = None
        else:
            retry = eval_route_trace._retry(attempt, eval_route_trace._detail(detail))
        job = _Job(str(jid), action, created, head, retry if isinstance(retry, bool) else None)
        jobs[str(repo), str(tid)].append(job)
    return jobs


def _pr_rows(jobs, moves, verdicts, window, cutoff: float) -> list[dict[str, Any]]:
    rows = []
    for key, attempts in sorted(jobs.items()):
        start = attempts[0].created
        if start is None or not window.contains(start):
            continue
        subs = [(j.created, j.head) for j in attempts if j.action == "review" and j.created is not None]
        accepted = [v for v in verdicts.get(key, []) if v["posted_at"] >= start]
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
            "merged_at": next((at for state, at in moves.get(key, []) if state == "merged"), None),
            "review_rounds": max((v["round"] for v in accepted), default=None),
        }
        row["first_review"], row["first_verdict"] = _first_review(subs, accepted, cutoff)
        row["merge"] = _merge(start, row["merged_at"], cutoff)
        rows.append(row)
    return rows


def _denominator(outcomes: list[str], hit: str, excluded: frozenset[str]) -> dict[str, Any]:
    counts = _counts(outcomes)
    eligible = sum(n for outcome, n in counts.items() if outcome not in excluded)
    return {"eligible": eligible, "numerator": counts.get(hit, 0), "outcomes": counts}


def _decisions(connection, cutoff: float):
    columns = eval_report._columns(connection, "decisions")
    if not {"repo", "ticket_id", "answerer", "answered_at"} <= columns:
        return None
    optional = ", ".join(col if col in columns else "NULL" for col in ("question_id", "answer_id", "position"))
    subjects = defaultdict(set)
    incomplete = set()
    for repo, ticket, actor, at, question, answer, position in connection.execute(
        f"SELECT lower(repo), ticket_id, answerer, epoch(answered_at), {optional} FROM decisions"
    ):
        if (at is not None and at > cutoff) or eval_route_outcomes._is_bot_answerer(actor):
            continue
        key = (repo, str(ticket))
        subject = eval_route_outcomes._norm_text(question) or eval_route_outcomes._norm_text(answer)
        if at is None or not subject or not eval_route_outcomes._norm_text(actor):
            incomplete.add(key)
        else:
            subjects[key].add((subject, position or 0))
    return subjects, incomplete


def _initiative_rows(connection, schema, projects, units, jobs, moves, cutoff, maturity_seconds):
    observed = report_measures.observed_through(connection, schema, cutoff)
    ships = report_measures.ship_times(moves)
    parents = {
        f"parent:{item.repo}:{item.issue}": item
        for item in eval_route_outcomes._snapshot_feeder_links(connection, schema, projects)
        if item.ticket_id and item.issue_created_at is not None and item.issue_created_at <= cutoff
    }
    decisions = _decisions(connection, cutoff)
    rows = []
    for unit in units:
        tickets = set(unit.work_keys)
        parent = parents.get(unit.allocation_key)
        if parent and parent.issue not in tickets:
            tickets.add(parent.ticket_id)
        keys = [(unit.project, ticket) for ticket in sorted(tickets)]
        start = min((j.created for k in keys for j in jobs.get(k, []) if j.created is not None), default=None)
        last_ship = max((ships[unit.project, t] for t in unit.work_keys if (unit.project, t) in ships), default=None)
        delivery, escape = unit.delivery_status, unit.escape_status
        if delivery == "escaped" and escape == "immature-escape":
            delivery = "immature"
        if last_ship is not None and observed.get(unit.project, -math.inf) < last_ship + maturity_seconds:
            if delivery == "verified":
                delivery = "unadjudicated"
            if escape == "clean":
                escape = "unadjudicated"
        end = cutoff
        if delivery == "verified":
            end = last_ship
        elif delivery == "lost":
            losses = (
                at for k in keys for state, at in moves.get(k, [])
                if state in {"abandoned", "refused", "failed", "cancelled", "canceled"}
            )
            end = max(losses, default=cutoff)
        known = interventions = None
        if decisions is not None:
            subjects, incomplete = decisions
            known = sum(len(subjects.get(k, ())) for k in keys)
            if incomplete.isdisjoint(keys):
                interventions = known
        rows.append({
            "project": unit.project,
            "initiative": unit.unit_id,
            "work_keys": sorted(unit.work_keys),
            "attempt_tickets": sorted(tickets),
            "delivery_status": delivery,
            "verified_delivery": delivery == "verified",
            "escape_status": escape,
            "mature_confirmed_escape": unit.mature_confirmed_escape,
            "duration_seconds": end - start if start is not None and end is not None and start <= end else None,
            "censored": delivery != "verified",
            "human_interventions": interventions,
            "known_human_interventions": known,
        })
    return rows


def _metric(value, expected: int, reasons: Iterable[str], *, coverage_unit="initiative", **details) -> dict[str, Any]:
    missing_reasons = _counts(reasons)
    missing = sum(missing_reasons.values())
    return {
        "value": value,
        "status": "measured" if value is not None else "unknown",
        "coverage_unit": coverage_unit,
        "observed": expected - missing,
        "expected": expected,
        "missing": missing,
        "missing_reasons": missing_reasons,
        **details,
    }


def _total_metric(
    values: list[float | None], reason: str, *, coverage_unit: str = "attempt",
    known: list[float | None] | None = None, verified: int | None = None,
) -> dict[str, Any]:
    available = [x for x in (known if known is not None else values) if x is not None]
    subtotal = round(math.fsum(available), 6) if available else None
    total = subtotal if None not in values else None
    metric = _metric(
        total, len(values), (reason for value in values if value is None),
        coverage_unit=coverage_unit, known_total=subtotal,
    )
    if verified is not None:
        metric["per_verified"] = round(total / verified, 6) if verified and total is not None else None
        metric["denominator"] = verified
    return metric


def _delivery_time(rows: list[dict[str, Any]]) -> dict[str, Any]:
    events = defaultdict(int)
    removed = defaultdict(int)
    for row in rows:
        duration = row["duration_seconds"]
        if duration is not None:
            events[duration] += int(not row["censored"])
            removed[duration] += 1
    observed = sum(removed.values())
    at_risk = observed
    survival = 1.0
    median = None
    for duration in sorted(removed):
        survival *= (at_risk - events[duration]) / at_risk
        if survival <= 0.5 or math.isclose(survival, 0.5, rel_tol=1e-12):
            median = duration
            break
        at_risk -= removed[duration]
    return _metric(
        median, len(rows), ("timestamps" for r in rows if r["duration_seconds"] is None),
        method="kaplan-meier-median", event="first job to verified shipment",
        censored=observed - sum(events.values()), events=sum(events.values()),
    )


def _usage(connection, schema, attempts: list[_Job], cutoff: float, verified: int) -> dict[str, Any]:
    costs = defaultdict(list)
    runtimes = defaultdict(list)
    estimated = set()
    owners = {j.id for j in attempts if j.created is not None}
    for job, row in eval_route_outcomes._read_snapshot_telemetry(connection, schema):
        if job not in owners or (row["started_at"] is not None and row["started_at"] > cutoff):
            continue
        stamps = [row[k] for k in ("finished_at", "updated_at", "last_event_at") if row[k] is not None]
        if not stamps or max(stamps) > cutoff:
            costs[job].append(None)
            runtimes[job].append(None)
            continue
        usage = eval_handoff_usage._row_usage(
            row["harness"], row["tokens_in"], row["tokens_cached"], row["tokens_out"],
            row["tokens_unknown"], row["cost_usd"], row["cost_estimated"],
        )
        if "estimated" in usage.cost_basis:
            estimated.add(job)
        costs[job].append(eval_handoff_usage._total([usage.cost_usd_measured, usage.cost_usd_estimated]))
        runtimes[job].append(row["elapsed_seconds"])

    def summarize(parts: dict[str, list[float | None]], reason: str):
        return _total_metric(
            [eval_handoff_usage._total(parts[j.id]) for j in attempts], reason,
            known=[v for values in parts.values() for v in values], verified=verified,
        )

    cost = summarize(costs, "cost")
    cost["estimated_attempts"] = len(estimated)
    if estimated and cost["value"] is not None:
        cost["status"] = "estimated"
    return {"cost_usd": cost, "active_seconds": summarize(runtimes, "runtime")}


def _metrics(connection, schema, initiatives, prs, jobs, cutoff):
    count = len(initiatives)
    verified = sum(r["verified_delivery"] for r in initiatives)
    escapes = sum(r["mature_confirmed_escape"] for r in initiatives)
    settled = escapes + sum(r["escape_status"] == "clean" for r in initiatives)
    unavailable = [
        r["delivery_status"] for r in initiatives if r["delivery_status"] in {"pending", "unadjudicated", "immature"}
    ]
    keys = {(r["project"], t) for r in initiatives for t in r["attempt_tickets"]}
    attempts = [j for key in sorted(keys) for j in jobs.get(key, [])]
    return {
        "verified_delivery": _metric(
            verified / count if count > len(unavailable) else None, count, unavailable,
            numerator=verified, denominator=count,
        ),
        "escaped_defects": _metric(
            escapes / settled if settled else None, count,
            (r["escape_status"] for r in initiatives if not r["mature_confirmed_escape"] and r["escape_status"] != "clean"),
            numerator=escapes, denominator=settled,
        ),
        "time_to_delivery_seconds": _delivery_time(initiatives),
        "review_rounds": _total_metric([p["review_rounds"] for p in prs], "no-accepted-verdict", coverage_unit="pr"),
        "retries": _total_metric([j.retry for j in attempts], "attempt"),
        "human_interventions": _total_metric(
            [r["human_interventions"] for r in initiatives], "decisions", coverage_unit="initiative",
            known=[r["known_human_interventions"] for r in initiatives],
        ),
        **_usage(connection, schema, attempts, cutoff, verified),
    }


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
    units = sorted((u for u in report.units if u.assigned), key=lambda u: (u.project, u.unit_id))
    if len(units) < len(report.units):
        exclusions["initiative-unassigned"] = len(report.units) - len(units)
    for item in report.unresolved:
        exclusions[f"unresolved-{item.reason}"] += 1
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        epoch.register(connection)
        schema = report_measures.snapshot_schema(connection)
        selected = (
            sorted({p.lower() for p in projects})
            if projects is not None
            else eval_route_outcomes._snapshot_projects(connection, schema)
        )
        tables = {str(r[0]) for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        moves = {
            key: bounded
            for key, rows in report_measures.ticket_moves(connection, schema).items()
            if (bounded := [m for m in rows if m[1] <= clock])
        }
        jobs = _jobs(connection, schema, selected, clock, exclusions)
        prs = _pr_rows(jobs, moves, _verdicts(connection, tables, clock), window, clock)
        initiatives = _initiative_rows(connection, schema, selected, units, jobs, moves, clock, maturity_seconds)
        metrics = _metrics(connection, schema, initiatives, prs, jobs, clock)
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
                "verified": metrics["verified_delivery"]["numerator"],
                "by_status": _counts(row["delivery_status"] for row in initiatives),
            },
            "first_review": _denominator(
                [row["first_review"] for row in prs], "exact-head", frozenset({"not-submitted", "censored", "unknown"})
            ),
            "merge": _denominator([row["merge"] for row in prs], "merged", frozenset({"censored"})),
        },
        "metrics": metrics,
        "initiatives": initiatives,
        "prs": prs,
    }
    ledger["manifest"]["ledger_sha256"] = hashlib.sha256(_canonical(ledger).encode()).hexdigest()
    return ledger


def _canonical(ledger: dict[str, Any]) -> str:
    return json.dumps(ledger, sort_keys=True, allow_nan=False, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report factory delivery, rework and usage from a standalone snapshot.")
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
