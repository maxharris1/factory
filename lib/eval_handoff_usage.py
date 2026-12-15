from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypeVar

from lib import epoch, eval_corpus, eval_report, eval_route_trace, job_detail, queue, report_measures, types
from lib.post_ship import UNKNOWN
from lib.pricing import resolve_cost, tokens_known
from lib.telemetry import owner_job

FORMATS = ("compact", "legacy", "not_applicable")
UNRECORDED = "unrecorded"
_ACTIONS = frozenset(queue.ACTIONS)
STRATUM = ("harness", "model", "effort", "risk", "task_type", "revision", "role", "attempt")
INCLUSION = (
    "Attempts are the project's jobs created inside the UTC bounds, whatever their outcome.",
    "attempt is initial for the work's first job of that role and later for every other one, "
    "counting the work's jobs before the bounds too.",
    "format is the handoff format recorded when the brief was rendered, else unrecorded; it is never "
    "inferred from a date.",
    "harness, model and effort are what a dated job_exposure row recorded; risk and task_type come from the "
    "feeder row; revision is the factory revision that rendered the brief; anything unrecorded is unknown.",
    "A stratum is matched when it holds both compact and legacy attempts and none of its dimensions is unknown; "
    "mixed work has attempts in both.",
)


@dataclass(frozen=True)
class Usage:
    tokens_in_uncached: int | None
    tokens_cached: int | None
    tokens_out: int | None
    cost_usd_measured: float | None
    cost_usd_estimated: float | None


@dataclass(frozen=True)
class Attempt:
    job_id: str
    ticket: str
    format: str
    stratum: tuple[str, ...]
    estimated_tokens: int | None
    rendered_bytes: int | None
    usage: Usage


Number = TypeVar("Number", int, float)


def _total(values: Iterable[Number | None]) -> Number | None:
    total = None
    for value in values:
        if value is None:
            return None
        total = value if total is None else total + value
    return total


def _sum_usage(rows: list[Usage]) -> Usage:
    return Usage(
        _total(row.tokens_in_uncached for row in rows),
        _total(row.tokens_cached for row in rows),
        _total(row.tokens_out for row in rows),
        _total(row.cost_usd_measured for row in rows),
        _total(row.cost_usd_estimated for row in rows),
    )


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _row_usage(
    harness: str | None, tokens_in: int | None, tokens_cached: int | None, tokens_out: int | None,
    tokens_unknown: int | None, cost_usd: float | None, cost_estimated: int | None,
) -> Usage:
    if any(_count(value) is None for value in (tokens_in, tokens_cached, tokens_out)):
        tokens_unknown = 1
    total, uncached, cached, out = eval_report._normalize_tokens(harness, tokens_in, tokens_cached, tokens_out)
    counts = dict(tokens_in=total, tokens_cached=cached, tokens_out=out)
    usd = resolve_cost(harness or "", cost_usd, cost_estimated=cost_estimated, tokens_unknown=tokens_unknown, **counts)
    measured = estimated = None
    if usd.cost_usd is not None:
        measured, estimated = (0.0, usd.cost_usd) if usd.estimated else (usd.cost_usd, 0.0)
    if not tokens_known(tokens_unknown, **counts):
        return Usage(None, None, None, measured, estimated)
    return Usage(uncached, cached, out, measured, estimated)


def _usage(db: sqlite3.Connection, owners: set[str]) -> dict[str, Usage]:
    columns = eval_report._columns(db, "job_telemetry")
    rows: dict[str, list[Usage]] = defaultdict(list)
    if owners and "job_id" in columns:
        fields = ", ".join(
            name if name in columns else "NULL"
            for name in ("harness", "tokens_in", "tokens_cached", "tokens_out", "tokens_unknown",
                         "cost_usd", "cost_estimated")
        )
        for job, *values in db.execute(f"SELECT {owner_job(columns, 't')}, {fields} FROM job_telemetry t"):
            if job in owners:
                rows[job].append(_row_usage(*values))
    return {job: _sum_usage(rows[job]) for job in owners}


def _format(prompt: dict) -> str:
    value = prompt.get("handoff_format")
    return value if value in FORMATS else UNRECORDED


def _attempts(db: sqlite3.Connection, project: str, window: eval_report.MetricWindow) -> list[Attempt]:
    columns = eval_report._columns(db, "jobs")
    action = "action" if "action" in columns else "NULL"
    jobs = db.execute(
        f"SELECT id, ticket_id, {action}, epoch(created_at) FROM jobs WHERE lower(repo) = ? "
        "ORDER BY epoch(created_at) IS NULL, epoch(created_at), id",
        (project,),
    ).fetchall()
    seen: set[tuple[str, str]] = set()
    selected = []
    for job, ticket, role, created in jobs:
        role = role if role in _ACTIONS else UNKNOWN
        if role == UNKNOWN or created is None:
            position = UNKNOWN
        else:
            position = "later" if (str(ticket), role) in seen else "initial"
            seen.add((str(ticket), role))
        if window.contains(created):
            selected.append((str(job), str(ticket), role, position))
    ids = [job for job, *_ in selected]
    usage = _usage(db, set(ids))
    executed = eval_route_trace._jobs(db, ids)
    tickets = eval_corpus._tickets(db, report_measures.snapshot_schema(db))
    attempts = []
    for job, ticket, role, position in selected:
        prompt = (job_detail.prompt_inputs(db, job) or {}) if "detail" in columns else {}
        rendered = prompt.get("rendered")
        ran = executed[job]["executed"] or {}
        harness = eval_route_trace._harness(ran.get("harness"))
        model = eval_route_trace._model(ran.get("model"))
        feeder = tickets.get((project, ticket))
        stratum = (
            harness, model, eval_route_trace._effort(ran.get("effort"), harness, model),
            feeder.risk if feeder else UNKNOWN, feeder.work_type if feeder else UNKNOWN,
            eval_route_trace._fingerprint(prompt.get("factory_revision")), role, position,
        )
        attempts.append(Attempt(
            job, ticket, _format(prompt), stratum, _count(prompt.get("estimated_tokens")),
            _count(rendered.get("total_bytes")) if isinstance(rendered, dict) else None,
            usage[job],
        ))
    return attempts


def _measures(attempts: list[Attempt]) -> dict:
    return {
        "attempts": len(attempts),
        "independent_work": len({row.ticket for row in attempts}),
        "estimated_tokens": _total(row.estimated_tokens for row in attempts),
        "rendered_bytes": _total(row.rendered_bytes for row in attempts),
        **asdict(_sum_usage([row.usage for row in attempts])),
    }


def _coverage(attempts: list[Attempt]) -> dict[str, int]:
    return {
        "attempts": len(attempts),
        "format": sum(row.format != UNRECORDED for row in attempts),
        "exposure": sum(UNKNOWN not in row.stratum[:3] for row in attempts),
        "tokens": sum(row.usage.tokens_out is not None for row in attempts),
        "cost": sum(row.usage.cost_usd_measured is not None for row in attempts),
        "rendered_bytes": sum(row.rendered_bytes is not None for row in attempts),
    }


def _matched(stratum: tuple[str, ...], found: set[str]) -> bool:
    return UNKNOWN not in stratum and {"compact", "legacy"} <= found


def collect(db: Path, project: str, since: str | None = None, until: str | None = None) -> dict:
    window = eval_report.metric_window(since, until)
    slug = types.repo_slug(project).lower()
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        epoch.register(connection)
        attempts = _attempts(connection, slug, window)
    cells: dict[tuple[tuple[str, ...], str], list[Attempt]] = defaultdict(list)
    formats: dict[tuple[str, ...], set[str]] = defaultdict(set)
    work: dict[str, set[str]] = defaultdict(set)
    for row in attempts:
        cells[row.stratum, row.format].append(row)
        formats[row.stratum].add(row.format)
        work[row.ticket].add(row.format)
    return {
        "project": slug,
        "since": since,
        "until": until,
        "inclusion": list(INCLUSION),
        "totals": _measures(attempts),
        "coverage": _coverage(attempts),
        "groups": [
            {**dict(zip(STRATUM, stratum)), "format": format, **_measures(rows)}
            for (stratum, format), rows in sorted(cells.items())
        ],
        "matched_strata": sum(_matched(stratum, found) for stratum, found in formats.items()),
        "unmatched": [
            {**dict(zip(STRATUM, stratum)), "formats": sorted(found)}
            for stratum, found in sorted(formats.items())
            if not _matched(stratum, found)
        ],
        "mixed_work": sum({"compact", "legacy"} <= found for found in work.values()),
    }
