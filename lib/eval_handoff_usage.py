from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypeVar

from lib import epoch, eval_corpus, eval_report, job_detail, types
from lib.pricing import resolve_cost, tokens_known
from lib.telemetry import owner_job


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


def _attempts(db: sqlite3.Connection, project: str, window: eval_report.MetricWindow) -> list[Attempt]:
    clause, bounds = window.sql("epoch(created_at)")
    jobs = db.execute(
        f"SELECT id, ticket_id FROM jobs WHERE lower(repo) = ? AND {clause} ORDER BY epoch(created_at), id",
        (project, *bounds),
    ).fetchall()
    usage = _usage(db, {job for job, _ in jobs})
    has_detail = "detail" in eval_report._columns(db, "jobs")
    attempts = []
    for job, ticket in jobs:
        prompt = (job_detail.prompt_inputs(db, job) or {}) if has_detail else {}
        rendered = prompt.get("rendered")
        attempts.append(Attempt(
            job, str(ticket), _count(prompt.get("estimated_tokens")),
            _count(rendered.get("total_bytes")) if isinstance(rendered, dict) else None,
            usage[job],
        ))
    return attempts


def collect(db: Path, project: str, since: str | None = None, until: str | None = None) -> dict:
    window = eval_report.metric_window(since, until)
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        epoch.register(connection)
        attempts = _attempts(connection, types.repo_slug(project).lower(), window)
    return {
        "attempts": len(attempts),
        "independent_work": len({row.ticket for row in attempts}),
        "estimated_tokens": _total(row.estimated_tokens for row in attempts),
        "rendered_bytes": _total(row.rendered_bytes for row in attempts),
        **asdict(_sum_usage([row.usage for row in attempts])),
    }
