r"""Weekly factory outcome scorecard from a frozen orch snapshot.

Input: the poller's weekly copy, ~/.local/share/factory/backup/weekly/orch-<Monday>.db,
taken on its first cycle each week in America/New_York. Keep every bound at
or before the copy was taken:

  python3 scripts/factory_outcome_scorecard.py \
    --db ~/.local/share/factory/backup/weekly/orch-2026-12-14.db \
    --since 2026-12-07T00:00:00Z --until 2026-12-14T00:00:00Z \
    --cutoff 2026-12-14T00:00:00Z --format text

Gunzip a .db.gz copy first. The run opens the file read-only and immutable,
sends no messages and needs no orch database or credentials, so the same file
and arguments give the same bytes. Activity after the copy reaches only later
weekly copies. The source sha256 and ledger_sha256 in the output identify the
input and the report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import (
    epoch, eval_corpus, eval_handoff_usage, eval_report, eval_route_outcomes, eval_route_trace,
    job_detail, report_measures,
)
from lib.followups import split_parent
from lib.handoff import matching_head

COMPARISON_VERSION = 2
CONFIDENCE = 0.95
_Z = statistics.NormalDist().inv_cdf(0.5 + CONFIDENCE / 2)
MIN_N = 10
FIRST_REVIEW_FOLLOWUP_SECONDS = 6 * 3600
MERGE_FOLLOWUP_SECONDS = 12 * 3600
ORCH_TABLES = frozenset({"jobs", "job_telemetry", "job_exposure", "decisions"})
_FIRST_REVIEW_EXCLUDED = frozenset({"not-submitted", "censored", "unknown"})
_MERGE_EXCLUDED = frozenset({"censored", "unknown"})
_UNAVAILABLE_DELIVERY = frozenset({"pending", "unadjudicated", "immature"})
_REPLAY_PRE_START_STATES = frozenset({"intake", "questions", "refused"})
_REPLAY_START_STATES = frozenset({"planning", "building"})
INTAKE_RULE = (
    "Delivery: one row per assigned initiative (split parts folded) from route outcomes at the cutoff. "
    "PR-level: one row per (repo, ticket) whose first dated job falls in the window. "
    "Usage includes all attempts through cutoff for assigned initiatives, including their split parents."
)
REPLAY_INTAKE_RULE = (
    "Replay (no jobs table): Delivery includes one row per initiative (split parts folded) from route outcomes "
    "at the cutoff without requiring job assignment. PR-level includes one row per (repo, ticket) with a "
    "transition in the window; merge_within_followup requires an initial planning or building start transition "
    "and excludes PRs without start evidence as unknown. Job, review-submission, execution and usage metrics remain unknown."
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


def _merge(start: float | None, merged_at: float | None, cutoff: float) -> str:
    if start is None or (merged_at is not None and merged_at < start):
        return "unknown"
    deadline = start + MERGE_FOLLOWUP_SECONDS
    if deadline > cutoff:
        return "censored"
    return "merged" if merged_at is not None and merged_at <= deadline else "not-merged"


def _replay_start(ticket_moves: list[tuple[str, float]], merged_at: float | None) -> float | None:
    pre_start_seen = False
    for state, at in ticket_moves:
        if merged_at is not None and at > merged_at:
            break
        normalized = state.strip().lower()
        if normalized in _REPLAY_START_STATES:
            return at
        if normalized in _REPLAY_PRE_START_STATES:
            pre_start_seen = True
            continue
        if normalized == "waiting-max" and pre_start_seen:
            continue
        return None
    return None


def _counts(values: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for value in values:
        counts[value] += 1
    return dict(sorted(counts.items()))


def _bot_label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def _wilson_bounds(successes: int, trials: int) -> tuple[float, float]:
    if trials <= 0:
        return 0.0, 1.0
    p = successes / trials
    z2 = _Z * _Z
    denom = 1.0 + z2 / trials
    center = (p + z2 / (2.0 * trials)) / denom
    half = _Z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * trials)) / trials) / denom
    return max(0.0, center - half), min(1.0, center + half)


def _wilson_interval(successes: int, trials: int) -> dict[str, Any] | None:
    if trials <= 0:
        return None
    low, high = _wilson_bounds(successes, trials)
    return {
        "method": "wilson",
        "confidence": CONFIDENCE,
        "n": trials,
        "low": round(low, 6),
        "high": round(high, 6),
    }


def _cluster_ratio_interval(
    clusters: list[tuple[float, float]], *, upper: float | None = None
) -> dict[str, Any] | None:
    count = len(clusters)
    denom = math.fsum(d for _, d in clusters)
    if count < 2 or denom <= 0:
        return None
    ratio = math.fsum(y for y, _ in clusters) / denom
    ss = math.fsum((y - ratio * d) ** 2 for y, d in clusters)
    se = math.sqrt((count / (count - 1)) * ss) / denom
    low = max(0.0, ratio - _Z * se)
    high = ratio + _Z * se
    if upper is not None:
        high = min(upper, high)
    return {
        "method": "cluster-robust-normal",
        "cluster_unit": "initiative",
        "confidence": CONFIDENCE,
        "clusters": count,
        "standard_error": round(se, 6),
        "low": round(low, 6),
        "high": round(high, 6),
    }


class _Job(NamedTuple):
    id: str
    action: str
    created: float | None
    head: str | None
    retry: bool | None
    recipient: str | None
    split_parent: str | None


def _jobs(connection, schema, projects, cutoff, exclusions) -> dict[report_measures.Key, list[_Job]]:
    columns = schema.get("jobs", set())
    if not {"id", "repo", "ticket_id", "action"} <= columns:
        return {}
    optional = ", ".join(col if col in columns else "NULL" for col in ("head", "attempt", "detail", "recipient"))
    created_col = "epoch(created_at)" if "created_at" in columns else "NULL"
    jobs = defaultdict(list)
    marks = ", ".join("?" for _ in projects)
    for repo, tid, jid, action, created, head, attempt, detail, recipient in connection.execute(
        f"SELECT lower(repo), ticket_id, id, action, {created_col} AS instant, {optional} FROM jobs "
        f"WHERE lower(repo) IN ({marks}) ORDER BY instant IS NULL, instant, id",
        projects,
    ):
        if action not in eval_route_trace.ROLES or (created is not None and created > cutoff):
            continue
        parsed_detail = job_detail.as_object(detail) if detail else None
        if created is None:
            exclusions["job-undated"] += 1
            retry = None
        else:
            retry = eval_route_trace._retry(attempt, parsed_detail)
        brief = parsed_detail.get("brief_text") if parsed_detail else None
        parent = split_parent(brief) if isinstance(brief, str) else None
        job = _Job(
            str(jid),
            action,
            created,
            head,
            retry if isinstance(retry, bool) else None,
            _bot_label(recipient),
            None if parent is None else str(parent),
        )
        jobs[str(repo), str(tid)].append(job)
    return jobs


def _exposures(connection, tables: set[str], cutoff: float) -> dict[str, dict[str, str]] | None:
    if "job_exposure" not in tables:
        return None
    columns = eval_report._columns(connection, "job_exposure")
    if not {"job_id", "model", "recorded_at"} <= columns:
        return None
    harness_col = "harness" if "harness" in columns else "NULL"
    effort_col = "effort" if "effort" in columns else "NULL"
    out: dict[str, dict[str, str]] = {}
    for jid, model, harness, effort, recorded_at in connection.execute(
        f"SELECT job_id, model, {harness_col}, {effort_col}, epoch(recorded_at) FROM job_exposure"
    ):
        if recorded_at is None or recorded_at > cutoff:
            continue
        h = eval_route_trace._harness(harness)
        m = eval_route_trace._model(model)
        out[str(jid)] = {
            "harness": h,
            "model": m,
            "effort": eval_route_trace._effort(effort, h, m),
        }
    return out


def _pr_rows(
    jobs,
    moves,
    verdicts,
    window,
    cutoff: float,
    *,
    has_jobs: bool,
    has_verdicts: bool,
    has_transitions: bool,
    selected: list[str],
    cluster_by_ticket: dict[report_measures.Key, str],
) -> list[dict[str, Any]]:
    rows = []
    if has_jobs:
        for key, attempts in sorted(jobs.items()):
            start = attempts[0].created
            if start is None or not window.contains(start):
                continue
            subs = [(j.created, j.head) for j in attempts if j.action == "review" and j.created is not None]
            accepted = [v for v in verdicts.get(key, []) if v["posted_at"] >= start]
            row: dict[str, Any] = {
                "repo": key[0],
                "ticket": key[1],
                "initiative": cluster_by_ticket.get(key, f"work:{key[0]}:{key[1]}"),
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
            row["first_review"], row["first_verdict"] = (
                _first_review(subs, accepted, cutoff) if has_verdicts else ("unknown", None)
            )
            row["merge"] = _merge(start, row["merged_at"], cutoff) if has_transitions else "unknown"
            rows.append(row)
        return rows

    selected_set = set(selected)
    for key, ticket_moves in sorted(moves.items()):
        if key[0] not in selected_set or not ticket_moves:
            continue
        merged_at = next((at for state, at in ticket_moves if state == "merged"), None)
        start = _replay_start(ticket_moves, merged_at)
        anchor = start if start is not None else (merged_at if merged_at is not None else ticket_moves[-1][1])
        if anchor > cutoff or not window.contains(anchor):
            continue
        accepted = (
            [v for v in verdicts.get(key, []) if v["posted_at"] >= start]
            if start is not None
            else list(verdicts.get(key, []))
        )
        rows.append({
            "repo": key[0],
            "ticket": key[1],
            "initiative": cluster_by_ticket.get(key, f"work:{key[0]}:{key[1]}"),
            "link": f"https://github.com/{key[0]}/pull/{key[1]}",
            "start_at": start,
            "first_head": None,
            "first_submitted_at": None,
            "latest_head": None,
            "latest_submitted_at": None,
            "submissions": 0,
            "merged_at": merged_at,
            "review_rounds": max((v["round"] for v in accepted), default=None),
            "first_review": "unknown",
            "first_verdict": None,
            "merge": _merge(start, merged_at, cutoff),
        })
    return rows


def _cluster_by_ticket(
    connection,
    schema,
    tables: set[str],
    selected: list[str],
    initiatives: list[dict[str, Any]],
    jobs: dict[report_measures.Key, list[_Job]],
    moves: report_measures.Moves,
    cutoff: float,
    maturity_seconds: int,
) -> dict[report_measures.Key, str]:
    clusters = {
        (row["project"], ticket): row["initiative"]
        for row in initiatives
        for ticket in row["attempt_tickets"]
    }
    feeder_links = eval_route_outcomes._snapshot_feeder_links(connection, schema, selected)
    active_at_cutoff: set[report_measures.Key] = set(moves)
    parent_by_ticket: dict[report_measures.Key, str] = {}
    for key, attempts in jobs.items():
        _, tid = key
        for job in attempts:
            if job.created is not None:
                active_at_cutoff.add(key)
            if job.split_parent is not None and job.split_parent != tid:
                parent_by_ticket[key] = job.split_parent
    for item in feeder_links:
        if item.ticket_id is None or item.split_parent in (None, item.ticket_id):
            continue
        if (
            item.split_parent_at is not None
            and item.split_parent_at <= cutoff
            and (item.issue_created_at is None or item.issue_created_at <= cutoff)
        ):
            parent_by_ticket.setdefault((item.repo, item.ticket_id), item.split_parent)

    active_parents = {key: parent for key, parent in parent_by_ticket.items() if key in active_at_cutoff}
    split_parent_issues = {(repo, parent) for (repo, _), parent in active_parents.items()}

    issue_to_ticket: dict[report_measures.Key, str] = {}
    ticket_to_issue: dict[report_measures.Key, str] = {}
    for item in feeder_links:
        if item.ticket_id is not None and (item.issue_created_at is None or item.issue_created_at <= cutoff):
            issue_to_ticket.setdefault((item.repo, item.issue), item.ticket_id)
            ticket_to_issue[(item.repo, item.ticket_id)] = item.issue

    active_filing_links: list[tuple[str, str, str]] = []
    if "followup_filings" in tables:
        ff_cols = eval_report._columns(connection, "followup_filings")
        if {"repo", "ticket_id", "status", "issue_number"} <= ff_cols:
            feeder_by_issue = {(item.repo, item.issue): item for item in feeder_links}
            created_col = "epoch(created_at)" if "created_at" in ff_cols else "NULL"
            filed_col = "epoch(filed_at)" if "filed_at" in ff_cols else "NULL"
            selected_set = set(selected)
            for repo, tid, status, issue_no, created_at, filed_at in connection.execute(
                f"SELECT lower(repo), ticket_id, status, issue_number, {created_col}, {filed_col} FROM followup_filings"
            ):
                repo_str = str(repo)
                if repo_str not in selected_set or issue_no is None:
                    continue
                if status is not None and not (
                    isinstance(status, str)
                    and status.strip().lower() in eval_route_outcomes._FOLLOWUP_ACTIVE_STATUSES
                ):
                    continue
                issue_str = str(issue_no)
                f_item = feeder_by_issue.get((repo_str, issue_str))
                issue_created = f_item.issue_created_at if f_item is not None else None
                issue_seen = f_item.seen_at if f_item is not None else None
                if any(ts is not None and ts > cutoff for ts in (created_at, filed_at, issue_created)):
                    continue
                if filed_at is not None or issue_created is not None or (issue_seen is not None and issue_seen <= cutoff):
                    active_filing_links.append((repo_str, str(tid), issue_str))

    ships = report_measures.ship_times(moves)
    repair_of = eval_route_outcomes._snapshot_repair_links(
        feeder_links, active_filing_links, ships, active_parents, cutoff, maturity_seconds,
    )

    def resolve(key: report_measures.Key) -> str:
        if key in clusters:
            return clusters[key]
        repo, tid = key
        cur = tid
        seen = {cur}
        while (repo, cur) in repair_of:
            nxt = repair_of[(repo, cur)]
            if nxt in seen:
                break
            seen.add(nxt)
            cur = nxt
            if (repo, cur) in clusters:
                return clusters[(repo, cur)]
        root_issue: str | None = None
        while (repo, cur) in active_parents:
            parent_issue = active_parents[(repo, cur)]
            root_issue = parent_issue
            parent_tid = issue_to_ticket.get((repo, parent_issue))
            if parent_tid is None or parent_tid in seen:
                break
            seen.add(parent_tid)
            cur = parent_tid
            if (repo, cur) in clusters:
                return clusters[(repo, cur)]
        if root_issue is not None:
            return f"{repo}::parent:{repo}:{root_issue}"
        own_issue = ticket_to_issue.get((repo, cur))
        if own_issue is not None and (repo, own_issue) in split_parent_issues:
            return f"{repo}::parent:{repo}:{own_issue}"
        return f"{repo}::parent:{repo}:{cur}"

    for key in sorted(active_at_cutoff):
        clusters.setdefault(key, resolve(key))
    return clusters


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


def _initiative_rows(
    connection,
    schema,
    projects,
    units,
    jobs,
    moves,
    exposures,
    cutoff,
    maturity_seconds,
    *,
    has_jobs: bool,
):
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
        unit_jobs = [j for k in keys for j in jobs.get(k, [])]
        start = min((j.created for j in unit_jobs if j.created is not None), default=None) if has_jobs else None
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
        links = [f"https://github.com/{unit.project}/pull/{ticket}" for ticket in sorted(tickets)]
        if parent is not None:
            links = [f"https://github.com/{unit.project}/issues/{parent.issue}", *links]
        bot_labels = _counts(j.recipient for j in unit_jobs if j.recipient is not None) if has_jobs else None
        if has_jobs and exposures is not None:
            model_executions: dict[str, int] | None = _counts(
                exp["model"]
                for j in unit_jobs
                if (exp := exposures.get(j.id)) is not None and exp["model"] != "unknown"
            )
        else:
            model_executions = None
        rows.append({
            "project": unit.project,
            "initiative": unit.unit_id,
            "risk": unit.risk,
            "task_class": unit.task_class,
            "work_keys": sorted(unit.work_keys),
            "attempt_tickets": sorted(tickets),
            "links": links,
            "delivery_status": delivery,
            "verified_delivery": delivery == "verified",
            "escape_status": escape,
            "mature_confirmed_escape": unit.mature_confirmed_escape,
            "duration_seconds": end - start if start is not None and end is not None and start <= end else None,
            "censored": delivery != "verified",
            "human_interventions": interventions,
            "known_human_interventions": known,
            "bot_labels": bot_labels,
            "model_executions": model_executions,
        })
    return rows


def _metric(
    value, expected: int, reasons: Iterable[str], *, coverage_unit="initiative", interval=None, **details
) -> dict[str, Any]:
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
        "interval": interval,
        **details,
    }


def _source_unknown(expected: int, *, coverage_unit: str, **details) -> dict[str, Any]:
    return _metric(
        None, expected, ("source" for _ in range(expected)),
        coverage_unit=coverage_unit, interval=None, **details,
    )


def _total_metric(
    values: list[float | None], reason: str, *, coverage_unit: str = "attempt",
    known: list[float | None] | None = None, verified: int | None = None, interval=None,
) -> dict[str, Any]:
    available = [x for x in (known if known is not None else values) if x is not None]
    subtotal = round(math.fsum(available), 6) if available else None
    total = subtotal if None not in values else None
    metric = _metric(
        total, len(values), (reason for value in values if value is None),
        coverage_unit=coverage_unit, interval=interval, known_total=subtotal,
    )
    if verified is not None:
        metric["per_verified"] = round(total / verified, 6) if verified and total is not None else None
        metric["denominator"] = verified
    return metric


def _delivery_time(rows: list[dict[str, Any]], *, has_jobs: bool) -> dict[str, Any]:
    if not has_jobs:
        return _source_unknown(
            len(rows), coverage_unit="initiative",
            method="kaplan-meier-median", event="first job to verified shipment",
            censored=0, events=0,
        )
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


def _usage(
    connection,
    schema,
    initiatives: list[dict[str, Any]],
    jobs: dict[report_measures.Key, list[_Job]],
    attempts: list[_Job],
    cutoff: float,
    verified: int,
    *,
    has_jobs: bool,
    has_telemetry: bool,
) -> dict[str, Any]:
    if not has_jobs:
        cost = _source_unknown(
            len(initiatives), coverage_unit="initiative", known_total=None,
            per_verified=None, denominator=verified, estimated_attempts=0,
        )
        runtime = _source_unknown(
            len(initiatives), coverage_unit="initiative", known_total=None,
            per_verified=None, denominator=verified,
        )
        return {"cost_usd": cost, "active_seconds": runtime}
    if not has_telemetry:
        cost = _source_unknown(
            len(attempts), coverage_unit="attempt", known_total=None,
            per_verified=None, denominator=verified, estimated_attempts=0,
        )
        runtime = _source_unknown(
            len(attempts), coverage_unit="attempt", known_total=None,
            per_verified=None, denominator=verified,
        )
        return {"cost_usd": cost, "active_seconds": runtime}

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

    def cluster_interval(parts: dict[str, list[float | None]], per_verified: float | None):
        if per_verified is None:
            return None
        clusters: list[tuple[float, float]] = []
        for row in initiatives:
            init_attempts = [j for t in row["attempt_tickets"] for j in jobs.get((row["project"], t), [])]
            totals = [eval_handoff_usage._total(parts[j.id]) for j in init_attempts]
            if any(v is None for v in totals):
                return None
            clusters.append((math.fsum(totals), 1.0 if row["verified_delivery"] else 0.0))
        return _cluster_ratio_interval(clusters)

    def summarize(parts: dict[str, list[float | None]], reason: str):
        metric = _total_metric(
            [eval_handoff_usage._total(parts[j.id]) for j in attempts], reason,
            known=[v for values in parts.values() for v in values], verified=verified,
        )
        metric["interval"] = cluster_interval(parts, metric["per_verified"])
        return metric

    cost = summarize(costs, "cost")
    cost["estimated_attempts"] = len(estimated)
    if estimated and cost["value"] is not None:
        cost["status"] = "estimated"
    return {"cost_usd": cost, "active_seconds": summarize(runtimes, "runtime")}


def _pr_rate_metric(
    prs: list[dict[str, Any]],
    *,
    field: str,
    hit: str,
    excluded: frozenset[str],
    available: bool,
) -> dict[str, Any]:
    if not available:
        return _source_unknown(len(prs), coverage_unit="pr", numerator=0, denominator=0)
    eligible = [p for p in prs if p[field] not in excluded]
    numerator = sum(p[field] == hit for p in eligible)
    value = round(numerator / len(eligible), 6) if eligible else None
    by_cluster: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pr in eligible:
        by_cluster[pr["initiative"]].append(pr)
    clusters = [
        (float(sum(p[field] == hit for p in group)), float(len(group)))
        for _, group in sorted(by_cluster.items())
    ]
    return _metric(
        value,
        len(prs),
        (p[field] for p in prs if p[field] in excluded),
        coverage_unit="pr",
        numerator=numerator,
        denominator=len(eligible),
        interval=_cluster_ratio_interval(clusters, upper=1.0) if value is not None else None,
    )


def _coverage_block(
    observed: int, expected: int, reason: str, *, coverage_unit: str, counts: dict[str, int], **extra
) -> dict[str, Any]:
    missing = expected - observed
    return {
        "status": "measured" if observed > 0 else "unknown",
        "counts": counts,
        "coverage_unit": coverage_unit,
        "observed": observed,
        "expected": expected,
        "missing": missing,
        "missing_reasons": {reason: missing} if missing else {},
        **extra,
    }


def _executions(
    attempts: list[_Job],
    exposures: dict[str, dict[str, str]] | None,
    *,
    has_jobs: bool,
    initiative_count: int,
) -> dict[str, Any]:
    if not has_jobs:
        return {
            "status": "unknown",
            "attempts": 0,
            "bot_labels": _coverage_block(0, initiative_count, "source", coverage_unit="initiative", counts={}),
            "models": _coverage_block(0, initiative_count, "source", coverage_unit="initiative", counts={}, by_harness={}),
            "by_bot_and_model": [],
        }
    bot_observed = [j.recipient for j in attempts if j.recipient is not None]
    bot_block = _coverage_block(
        len(bot_observed), len(attempts), "recipient", coverage_unit="attempt", counts=_counts(bot_observed),
    )
    pair_counts: dict[tuple[str, str, str], int] = defaultdict(int)
    if exposures is None:
        for j in attempts:
            pair_counts[(j.recipient or "unknown", "unknown", "unknown")] += 1
        model_block = _coverage_block(0, len(attempts), "source", coverage_unit="attempt", counts={}, by_harness={})
    else:
        known_models, known_harnesses = [], []
        for j in attempts:
            exp = exposures.get(j.id)
            model = exp["model"] if exp is not None else "unknown"
            harness = exp["harness"] if exp is not None else "unknown"
            if model != "unknown":
                known_models.append(model)
            if harness != "unknown":
                known_harnesses.append(harness)
            pair_counts[(j.recipient or "unknown", model, harness)] += 1
        model_block = _coverage_block(
            len(known_models), len(attempts), "exposure", coverage_unit="attempt",
            counts=_counts(known_models), by_harness=_counts(known_harnesses),
        )
    return {
        "status": model_block["status"],
        "attempts": len(attempts),
        "bot_labels": bot_block,
        "models": model_block,
        "by_bot_and_model": [
            {"bot_label": bot, "executed_model": model, "executed_harness": harness, "attempts": count}
            for (bot, model, harness), count in sorted(pair_counts.items())
        ],
    }


def _case_mix(initiatives: list[dict[str, Any]]) -> dict[str, Any]:
    strata: dict[tuple[str, str], int] = defaultdict(int)
    for row in initiatives:
        strata[(row["risk"], row["task_class"])] += 1
    return {
        "initiatives": len(initiatives),
        "by_project": _counts(row["project"] for row in initiatives),
        "by_risk": _counts(row["risk"] for row in initiatives),
        "by_task_class": _counts(row["task_class"] for row in initiatives),
        "strata": [
            {"risk": risk, "task_class": task_class, "initiatives": count}
            for (risk, task_class), count in sorted(strata.items())
        ],
    }


def _metrics(
    connection,
    schema,
    tables: set[str],
    initiatives: list[dict[str, Any]],
    prs: list[dict[str, Any]],
    jobs: dict[report_measures.Key, list[_Job]],
    cutoff: float,
    *,
    has_jobs: bool,
    has_decisions: bool,
    has_verdicts: bool,
    has_transitions: bool,
):
    count = len(initiatives)
    verified = sum(r["verified_delivery"] for r in initiatives)
    escapes = sum(r["mature_confirmed_escape"] for r in initiatives)
    settled = escapes + sum(r["escape_status"] == "clean" for r in initiatives)
    unavailable = [
        r["delivery_status"] for r in initiatives if r["delivery_status"] in _UNAVAILABLE_DELIVERY
    ]
    keys = {(r["project"], t) for r in initiatives for t in r["attempt_tickets"]}
    attempts = [j for key in sorted(keys) for j in jobs.get(key, [])]

    vd_val = verified / count if count > len(unavailable) else None
    esc_val = escapes / settled if settled else None

    review_rounds = (
        _total_metric([p["review_rounds"] for p in prs], "no-accepted-verdict", coverage_unit="pr")
        if has_verdicts
        else _source_unknown(len(prs), coverage_unit="pr", known_total=None)
    )
    retries = (
        _total_metric([j.retry for j in attempts], "attempt")
        if has_jobs
        else _source_unknown(count, coverage_unit="initiative", known_total=None)
    )
    human_interventions = (
        _total_metric(
            [r["human_interventions"] for r in initiatives], "decisions", coverage_unit="initiative",
            known=[r["known_human_interventions"] for r in initiatives],
        )
        if has_decisions
        else _source_unknown(count, coverage_unit="initiative", known_total=None)
    )
    return {
        "verified_delivery": _metric(
            vd_val, count, unavailable,
            numerator=verified, denominator=count,
            interval=_wilson_interval(verified, count) if vd_val is not None else None,
        ),
        "escaped_defects": _metric(
            esc_val, count,
            (r["escape_status"] for r in initiatives if not r["mature_confirmed_escape"] and r["escape_status"] != "clean"),
            numerator=escapes, denominator=settled,
            interval=_wilson_interval(escapes, settled) if esc_val is not None else None,
        ),
        "first_review_exact_head": _pr_rate_metric(
            prs, field="first_review", hit="exact-head",
            excluded=_FIRST_REVIEW_EXCLUDED, available=has_jobs and has_verdicts,
        ),
        "merge_within_followup": _pr_rate_metric(
            prs, field="merge", hit="merged",
            excluded=_MERGE_EXCLUDED, available=has_transitions,
        ),
        "time_to_delivery_seconds": _delivery_time(initiatives, has_jobs=has_jobs),
        "review_rounds": review_rounds,
        "retries": retries,
        "human_interventions": human_interventions,
        **_usage(
            connection, schema, initiatives, jobs, attempts, cutoff, verified,
            has_jobs=has_jobs, has_telemetry="job_telemetry" in tables,
        ),
    }


def _hold_reasons(
    cur_counts: dict[tuple[str, str], int],
    pri_counts: dict[tuple[str, str], int],
    *,
    prior_window: dict[str, Any] | None,
    min_n: int,
) -> tuple[list[tuple[str, str]], int, int, list[str]]:
    matched = sorted(s for s in (set(cur_counts) & set(pri_counts)) if "unknown" not in s)
    matched_cur = sum(cur_counts[s] for s in matched)
    matched_pri = sum(pri_counts[s] for s in matched)
    if prior_window is None:
        return matched, matched_cur, matched_pri, ["no-prior-window"]
    cur_total = sum(cur_counts.values())
    pri_total = sum(pri_counts.values())
    reasons: list[str] = []
    if not matched:
        if cur_total > 0 and pri_total > 0:
            has_known = any("unknown" not in s for s in cur_counts) and any("unknown" not in s for s in pri_counts)
            reasons.append("disjoint-strata" if has_known else "unknown-strata")
        if cur_total < min_n or pri_total < min_n:
            reasons.append("sparse-cohort")
    elif matched_cur < min_n or matched_pri < min_n:
        reasons.append("sparse-cohort")
    return matched, matched_cur, matched_pri, sorted(reasons)


def _compare_rate(
    cur_rows: list[dict[str, Any]],
    pri_rows: list[dict[str, Any]],
    *,
    prior_window: dict[str, Any] | None,
    min_n: int,
    selector: Callable[[dict[str, Any]], bool],
    hit: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    cur_by: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    pri_by: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in cur_rows:
        if selector(row):
            cur_by[(row["risk"], row["task_class"])].append(row)
    for row in pri_rows:
        if selector(row):
            pri_by[(row["risk"], row["task_class"])].append(row)

    matched, matched_cur, matched_pri, reasons = _hold_reasons(
        {s: len(v) for s, v in cur_by.items()},
        {s: len(v) for s, v in pri_by.items()},
        prior_window=prior_window,
        min_n=min_n,
    )
    if reasons:
        return {
            "status": "held", "delta": None, "interval": None,
            "current_n": sum(len(v) for v in cur_by.values()) if prior_window is None else matched_cur,
            "prior_n": 0 if prior_window is None else matched_pri,
            "held_reasons": reasons,
        }

    weights = {s: (len(cur_by[s]) * len(pri_by[s])) / (len(cur_by[s]) + len(pri_by[s])) for s in matched}
    total_w = math.fsum(weights.values())
    delta = var_low = var_high = 0.0
    for s in matched:
        w = weights[s] / total_w
        n1, n0 = len(cur_by[s]), len(pri_by[s])
        x1 = sum(1 for r in cur_by[s] if hit(r))
        x0 = sum(1 for r in pri_by[s] if hit(r))
        p1, p0 = x1 / n1, x0 / n0
        l1, u1 = _wilson_bounds(x1, n1)
        l0, u0 = _wilson_bounds(x0, n0)
        delta += w * (p1 - p0)
        var_low += (w * w) * ((p1 - l1) ** 2 + (u0 - p0) ** 2)
        var_high += (w * w) * ((u1 - p1) ** 2 + (p0 - l0) ** 2)

    low = max(-1.0, delta - math.sqrt(var_low))
    high = min(1.0, delta + math.sqrt(var_high))
    return {
        "status": "measured",
        "delta": round(delta, 6),
        "interval": {
            "method": "stratum-paired-newcombe-wilson",
            "confidence": CONFIDENCE,
            "strata": len(matched),
            "low": round(low, 6),
            "high": round(high, 6),
        },
        "current_n": matched_cur,
        "prior_n": matched_pri,
        "held_reasons": [],
    }


def _comparison(
    cur_initiatives: list[dict[str, Any]],
    pri_initiatives: list[dict[str, Any]],
    *,
    prior_window: dict[str, Any] | None,
    min_n: int,
) -> dict[str, Any]:
    cur_counts: dict[tuple[str, str], int] = defaultdict(int)
    pri_counts: dict[tuple[str, str], int] = defaultdict(int)
    for row in cur_initiatives:
        cur_counts[(row["risk"], row["task_class"])] += 1
    for row in pri_initiatives:
        pri_counts[(row["risk"], row["task_class"])] += 1

    matched_keys, matched_cur, matched_pri, held_reasons = _hold_reasons(
        cur_counts, pri_counts, prior_window=prior_window, min_n=min_n,
    )
    all_keys = sorted(set(cur_counts) | set(pri_counts))
    matched_set = set(matched_keys)

    def entry(key: tuple[str, str]) -> dict[str, Any]:
        return {"risk": key[0], "task_class": key[1], "current": cur_counts.get(key, 0), "prior": pri_counts.get(key, 0)}

    metric_comparisons = {
        "verified_delivery": _compare_rate(
            cur_initiatives, pri_initiatives,
            prior_window=prior_window, min_n=min_n,
            selector=lambda r: r["delivery_status"] not in _UNAVAILABLE_DELIVERY,
            hit=lambda r: bool(r["verified_delivery"]),
        ),
        "escaped_defects": _compare_rate(
            cur_initiatives, pri_initiatives,
            prior_window=prior_window, min_n=min_n,
            selector=lambda r: bool(r["mature_confirmed_escape"]) or r["escape_status"] == "clean",
            hit=lambda r: bool(r["mature_confirmed_escape"]),
        ),
    }

    if held_reasons:
        status = "held"
    elif any(m["status"] == "measured" for m in metric_comparisons.values()):
        status = "measured"
    elif any(m["status"] == "held" for m in metric_comparisons.values()):
        status = "held"
        held_reasons = sorted({r for m in metric_comparisons.values() for r in m["held_reasons"]})
    else:
        status = "unknown"

    return {
        "status": status,
        "method": "stratum-paired",
        "stratum_fields": ["risk", "task_class"],
        "min_n": min_n,
        "prior_window": prior_window,
        "current_n": len(cur_initiatives),
        "prior_n": len(pri_initiatives),
        "matched_current_n": matched_cur,
        "matched_prior_n": matched_pri,
        "matched_strata": [entry(k) for k in matched_keys],
        "unmatched_strata": [entry(k) for k in all_keys if k not in matched_set],
        "held_reasons": held_reasons,
        "metrics": metric_comparisons,
    }


def _evaluate_window(
    db: Path,
    projects: list[str] | None,
    *,
    since: str | None,
    until: str | None,
    cutoff: str,
    clock: float,
    maturity_seconds: int,
    until_exclusive: bool = False,
) -> dict[str, Any]:
    window = eval_report.metric_window(since, until, until_exclusive=until_exclusive)
    report = eval_route_outcomes.from_snapshot(
        db, projects, since=since, until=until, cutoff=cutoff,
        allocation_unit="initiative", maturity_seconds=maturity_seconds,
        until_exclusive=until_exclusive,
    )
    exclusions: dict[str, int] = defaultdict(int)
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
        has_jobs = {"id", "repo", "ticket_id", "action"} <= schema.get("jobs", set())
        has_decisions = (
            "decisions" in tables
            and {"repo", "ticket_id", "answerer", "answered_at"} <= eval_report._columns(connection, "decisions")
        )
        has_verdicts = (
            "verdict_heads" in tables
            and "posted_at" in eval_report._columns(connection, "verdict_heads")
        )
        has_transitions = {"repo", "ticket_id", "to_state", "at", "id"} <= schema.get("ticket_transitions", set())
        if has_jobs:
            units = sorted((u for u in report.units if u.assigned), key=lambda u: (u.project, u.unit_id))
            if len(units) < len(report.units):
                exclusions["initiative-unassigned"] = len(report.units) - len(units)
        else:
            units = sorted(report.units, key=lambda u: (u.project, u.unit_id))
        moves = {
            key: bounded
            for key, rows in report_measures.ticket_moves(connection, schema).items()
            if (bounded := [m for m in rows if m[1] <= clock])
        }
        jobs = _jobs(connection, schema, selected, clock, exclusions)
        exposures = _exposures(connection, tables, clock)
        initiatives = _initiative_rows(
            connection, schema, selected, units, jobs, moves, exposures, clock, maturity_seconds,
            has_jobs=has_jobs,
        )
        cluster_by_ticket = _cluster_by_ticket(
            connection, schema, tables, selected, initiatives, jobs, moves, clock, maturity_seconds,
        )
        prs = _pr_rows(
            jobs, moves, _verdicts(connection, tables, clock), window, clock,
            has_jobs=has_jobs, has_verdicts=has_verdicts, has_transitions=has_transitions,
            selected=selected, cluster_by_ticket=cluster_by_ticket,
        )
        metrics = _metrics(
            connection, schema, tables, initiatives, prs, jobs, clock,
            has_jobs=has_jobs, has_decisions=has_decisions, has_verdicts=has_verdicts,
            has_transitions=has_transitions,
        )
        keys = {(r["project"], t) for r in initiatives for t in r["attempt_tickets"]}
        attempts = [j for key in sorted(keys) for j in jobs.get(key, [])]
        executions = _executions(attempts, exposures, has_jobs=has_jobs, initiative_count=len(initiatives))
    return {
        "selected": selected,
        "tables": tables,
        "has_jobs": has_jobs,
        "exclusions": exclusions,
        "initiatives": initiatives,
        "prs": prs,
        "metrics": metrics,
        "executions": executions,
    }


def build(
    db: Path,
    projects: list[str] | None,
    *,
    since: str | None,
    until: str | None,
    cutoff: str,
    maturity_seconds: int = eval_route_outcomes.DEFAULT_MATURITY_SECONDS,
    min_n: int = MIN_N,
) -> dict[str, Any]:
    window = eval_report.metric_window(since, until)
    clock = eval_report._bound(cutoff, "--cutoff").timestamp()
    if window.until is not None and clock < window.until:
        raise eval_report.EvalError("--cutoff must not be before --until")
    if min_n < 1:
        raise eval_report.EvalError("--min-n must be at least 1")

    current = _evaluate_window(
        db, projects, since=since, until=until, cutoff=cutoff, clock=clock, maturity_seconds=maturity_seconds,
    )

    prior_window: dict[str, Any] | None = None
    if window.since is not None and window.until is not None and window.until > window.since:
        span = window.until - window.since
        prior_since = eval_corpus._iso(window.since - span)
        prior_until = eval_corpus._iso(window.since)
        prior_window = {"since": prior_since, "until": prior_until, "until_exclusive": True}
        prior = _evaluate_window(
            db, projects, since=prior_since, until=prior_until, cutoff=cutoff,
            clock=clock, maturity_seconds=maturity_seconds, until_exclusive=True,
        )
        prior_initiatives = prior["initiatives"]
    else:
        prior_initiatives = []

    initiatives = current["initiatives"]
    prs = current["prs"]
    metrics = current["metrics"]
    tables = current["tables"]
    exclusions = current["exclusions"]
    intake_rule = INTAKE_RULE if current["has_jobs"] else REPLAY_INTAKE_RULE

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
            "projects": current["selected"],
            "comparison_version": COMPARISON_VERSION,
            "maturity_seconds": maturity_seconds,
            "first_review_followup_seconds": FIRST_REVIEW_FOLLOWUP_SECONDS,
            "merge_followup_seconds": MERGE_FOLLOWUP_SECONDS,
            "intake": {"rule": intake_rule, "initiatives": len(initiatives), "prs": len(prs)},
            "exclusions": [{"reason": r, "count": n} for r, n in sorted(exclusions.items())],
        },
        "denominators": {
            "delivery": {
                "initiatives": len(initiatives),
                "verified": metrics["verified_delivery"]["numerator"],
                "by_status": _counts(row["delivery_status"] for row in initiatives),
            },
            "first_review": _denominator(
                [row["first_review"] for row in prs], "exact-head", _FIRST_REVIEW_EXCLUDED,
            ),
            "merge": _denominator([row["merge"] for row in prs], "merged", _MERGE_EXCLUDED),
        },
        "case_mix": _case_mix(initiatives),
        "executions": current["executions"],
        "metrics": metrics,
        "comparison": _comparison(
            initiatives, prior_initiatives, prior_window=prior_window, min_n=min_n,
        ),
        "initiatives": initiatives,
        "prs": prs,
    }
    ledger["manifest"]["ledger_sha256"] = hashlib.sha256(_canonical(ledger).encode()).hexdigest()
    return ledger


def _canonical(ledger: dict[str, Any]) -> str:
    return json.dumps(ledger, sort_keys=True, allow_nan=False, separators=(",", ":"))


def render_json(ledger: dict[str, Any]) -> str:
    return json.dumps(ledger, sort_keys=True, allow_nan=False, indent=2) + "\n"


def _fmt_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in counts.items()) if counts else "none"


def _fmt_interval(interval: dict[str, Any] | None) -> str:
    if not interval:
        return ""
    return f" [{interval['low']:.4f}, {interval['high']:.4f}] ({interval['method']})"


def render_text(ledger: dict[str, Any]) -> str:
    manifest = ledger["manifest"]
    source = manifest["source"]
    denoms = ledger["denominators"]
    case_mix = ledger["case_mix"]
    executions = ledger["executions"]
    metrics = ledger["metrics"]
    comparison = ledger["comparison"]

    lines = [
        "Factory Outcome Scorecard",
        f"Source: {source['file']} ({source['kind']}, sha256={source['sha256'][:12]})",
        f"Clock: {manifest['clock']} | Window: {manifest['since']} .. {manifest['until']}",
        f"Projects: {', '.join(manifest['projects']) or 'none'} | Maturity: {manifest['maturity_seconds']}s",
        f"Ledger sha256: {manifest['ledger_sha256']}",
    ]
    if manifest["exclusions"]:
        excl = ", ".join(f"{e['reason']}={e['count']}" for e in manifest["exclusions"])
        lines.append(f"Exclusions: {excl}")

    lines.extend([
        "",
        "Denominators",
        f"  delivery: {denoms['delivery']['verified']}/{denoms['delivery']['initiatives']} verified "
        f"({_fmt_counts(denoms['delivery']['by_status'])})",
        f"  first_review: {denoms['first_review']['numerator']}/{denoms['first_review']['eligible']} exact-head "
        f"({_fmt_counts(denoms['first_review']['outcomes'])})",
        f"  merge: {denoms['merge']['numerator']}/{denoms['merge']['eligible']} merged "
        f"({_fmt_counts(denoms['merge']['outcomes'])})",
        "",
        "Metrics",
    ])
    for name, metric in metrics.items():
        val = "unknown" if metric["value"] is None else f"{metric['value']}"
        extra = ""
        if "per_verified" in metric:
            pv = "unknown" if metric["per_verified"] is None else f"{metric['per_verified']}"
            extra = f", per_verified={pv}"
        ci = _fmt_interval(metric.get("interval"))
        cov = f"coverage={metric['observed']}/{metric['expected']} {metric['coverage_unit']}"
        if metric["missing"]:
            cov += f" (missing: {_fmt_counts(metric['missing_reasons'])})"
        lines.append(f"  {name}: {val} [{metric['status']}]{extra}{ci} | {cov}")

    strata_text = ", ".join(
        f"{s['risk']}/{s['task_class']}={s['initiatives']}" for s in case_mix["strata"]
    ) or "none"
    lines.extend([
        "",
        "Case mix",
        f"  initiatives: {case_mix['initiatives']}",
        f"  by_risk: {_fmt_counts(case_mix['by_risk'])}",
        f"  by_task_class: {_fmt_counts(case_mix['by_task_class'])}",
        f"  strata: {strata_text}",
        "",
        "Bot labels vs executed models",
        f"  Bot labels (jobs.recipient): {_fmt_counts(executions['bot_labels']['counts'])} "
        f"[{executions['bot_labels']['status']}] "
        f"(observed={executions['bot_labels']['observed']}/{executions['bot_labels']['expected']})",
        f"  Executed models (job_exposure): {_fmt_counts(executions['models']['counts'])} "
        f"[{executions['models']['status']}] "
        f"(observed={executions['models']['observed']}/{executions['models']['expected']})",
    ])
    if executions["models"]["missing"]:
        lines.append(f"  Missing model exposure: {_fmt_counts(executions['models']['missing_reasons'])}")
    for pair in executions["by_bot_and_model"]:
        lines.append(
            f"  pair: bot={pair['bot_label']} -> model={pair['executed_model']} "
            f"(harness={pair['executed_harness']}, attempts={pair['attempts']})"
        )

    pw = comparison["prior_window"]
    if not pw:
        pw_text = "none"
    elif pw.get("until_exclusive"):
        pw_text = f"[{pw['since']}, {pw['until']})"
    else:
        pw_text = f"{pw['since']} .. {pw['until']}"
    lines.extend([
        "",
        "Comparison (stratum-paired vs prior window)",
        f"  prior_window: {pw_text} | status: {comparison['status']} | "
        f"current={comparison['current_n']}, prior={comparison['prior_n']}, "
        f"matched={comparison['matched_current_n']}/{comparison['matched_prior_n']} (min_n={comparison['min_n']})",
    ])
    if comparison["held_reasons"]:
        lines.append(f"  held_reasons: {', '.join(comparison['held_reasons'])}")
    for name, comp in comparison["metrics"].items():
        if comp["status"] == "measured":
            lines.append(
                f"  {name}: delta={comp['delta']:+.6f}{_fmt_interval(comp['interval'])} "
                f"(current={comp['current_n']}, prior={comp['prior_n']})"
            )
        elif comp["status"] == "held":
            lines.append(f"  {name}: held ({', '.join(comp['held_reasons'])})")
        else:
            lines.append(f"  {name}: unknown")

    lines.extend(["", "Source links"])
    for row in ledger["initiatives"]:
        links = ", ".join(row["links"]) or "none"
        lines.append(
            f"  initiative {row['initiative']} ({row['risk']}/{row['task_class']}, {row['delivery_status']}): {links}"
        )
    for row in ledger["prs"]:
        lines.append(
            f"  pr {row['repo']}#{row['ticket']} (first_review={row['first_review']}, merge={row['merge']}): {row['link']}"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--project", action="append")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--maturity-seconds", type=int, default=eval_route_outcomes.DEFAULT_MATURITY_SECONDS)
    parser.add_argument("--min-n", type=int, default=MIN_N)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    args = parser.parse_args(argv)
    try:
        ledger = build(
            args.db, args.project, since=args.since, until=args.until, cutoff=args.cutoff,
            maturity_seconds=args.maturity_seconds, min_n=args.min_n,
        )
    except (eval_report.EvalError, eval_corpus.EvalCorpusError, eval_route_outcomes.EvalRouteOutcomesError) as exc:
        print(exc, file=sys.stderr)
        return 2
    sys.stdout.write(render_text(ledger) if args.format == "text" else render_json(ledger))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
