from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from lib import epoch, eval_corpus, eval_report, eval_route_trace, job_detail, queue, report_measures, types
from lib.post_ship import UNKNOWN
from lib.pricing import resolve_cost, tokens_known
from lib.telemetry import owner_job

FORMATS = ("compact", "legacy", "not_applicable")
UNRECORDED = "unrecorded"
_ACTIONS = frozenset(queue.ACTIONS)
_MODEL = re.compile(
    r"(?:gpt-[0-9]+(?:\.[0-9]+)?(?:-astra|-sol|-luna|-codex|-mini|-nano)?"
    r"|claude-(?:haiku|sonnet|opus)-[0-9]+(?:-[0-9]+)?"
    r"|gemini-[0-9]+(?:\.[0-9]+)?-(?:pro|flash|neon|hydrogen)"
    r"|grok-[0-9]+(?:\.[0-9]+)?(?:-xhigh)?)"
)
_MEASURES = (
    "estimated_tokens", "rendered_bytes", "tokens_in_uncached", "tokens_cached", "tokens_out",
    "cost_usd_measured", "cost_usd_estimated",
)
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
    "Coverage counts attempts with a complete measure, including secondary telemetry. "
    "Missing amounts may be estimated from complete counters at known rates.",
    "Deltas are compact minus legacy per distinct work item within each matched stratum. "
    "They require complete measures, a common cost basis and no mixed or unrecorded work. "
    "They describe observed differences only.",
    "Sequence comparisons count every in-window handoff attempt for work with one recorded format "
    "and the same set of known strata on both sides. Repeated later attempts count in full. "
    "Jobs marked not_applicable contribute only to the descriptive aggregates.",
)


@dataclass(frozen=True)
class Usage:
    tokens_in_uncached: int | None
    tokens_cached: int | None
    tokens_out: int | None
    cost_usd_measured: float | None
    cost_usd_estimated: float | None
    cost_basis: frozenset[str]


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
        frozenset(basis for row in rows for basis in row.cost_basis),
    )


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _row_usage(
    harness: str | None, tokens_in: int | None, tokens_cached: int | None, tokens_out: int | None,
    tokens_unknown: int | None, cost_usd: float | None, cost_estimated: int | None,
) -> Usage:
    total, uncached, cached, out = eval_report._normalize_tokens(harness, tokens_in, tokens_cached, tokens_out)
    if cached > total or any(_count(value) is None for value in (tokens_in, tokens_cached, tokens_out)):
        tokens_unknown = 1
    counts = dict(tokens_in=total, tokens_cached=cached, tokens_out=out)
    usd = resolve_cost(harness or "", cost_usd, cost_estimated=cost_estimated, tokens_unknown=tokens_unknown, **counts)
    measured = estimated = None
    basis = frozenset()
    if usd.cost_usd is not None:
        measured, estimated = (0.0, usd.cost_usd) if usd.estimated else (usd.cost_usd, 0.0)
        basis = frozenset({"estimated" if usd.estimated else "measured"})
    if not tokens_known(tokens_unknown, **counts):
        return Usage(None, None, None, measured, estimated, basis)
    return Usage(uncached, cached, out, measured, estimated, basis)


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
        if not _MODEL.fullmatch(model):
            model = UNKNOWN
        feeder = tickets.get((project, ticket))
        stratum = (
            harness, model, eval_route_trace._effort(ran.get("effort"), harness, model),
            feeder.risk if feeder and feeder.risk in ("low", "medium", "high") else UNKNOWN,
            feeder.work_type if feeder else UNKNOWN,
            eval_route_trace._fingerprint(prompt.get("factory_revision")), role, position,
        )
        attempts.append(Attempt(
            job, ticket, _format(prompt), stratum, _count(prompt.get("estimated_tokens")),
            _count(rendered.get("total_bytes")) if isinstance(rendered, dict) else None,
            usage[job],
        ))
    return attempts


def _measures(attempts: list[Attempt]) -> dict:
    usage = _sum_usage([row.usage for row in attempts])
    return {
        "attempts": len(attempts),
        "independent_work": len({row.ticket for row in attempts}),
        "estimated_tokens": _total(row.estimated_tokens for row in attempts),
        "rendered_bytes": _total(row.rendered_bytes for row in attempts),
        "tokens_in_uncached": usage.tokens_in_uncached,
        "tokens_cached": usage.tokens_cached,
        "tokens_out": usage.tokens_out,
        "cost_usd_measured": usage.cost_usd_measured,
        "cost_usd_estimated": usage.cost_usd_estimated,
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


def _group(rows: list[Attempt], work: dict[str, set[str]]) -> dict:
    counts = _coverage(rows)
    counts["estimated_tokens"] = sum(row.estimated_tokens is not None for row in rows)
    total = counts.pop("attempts")
    tickets = {row.ticket for row in rows}
    basis = UNKNOWN
    if counts["cost"] == total:
        bases = {name for row in rows for name in row.usage.cost_basis}
        basis = next(iter(bases)) if len(bases) == 1 else "mixed"
    return {
        **_measures(rows),
        "mixed_work": sum({"compact", "legacy"} <= work[ticket] for ticket in tickets),
        "unrecorded_work": sum(UNRECORDED in work[ticket] for ticket in tickets),
        "cost_basis": basis,
        "coverage": {key: {"covered": count, "total": total} for key, count in counts.items()},
    }


def _comparison(compact: dict, legacy: dict) -> dict:
    missing = {
        name for group in (compact, legacy) for name, count in group["coverage"].items()
        if count["covered"] < count["total"]
    }
    for key in ("mixed_work", "unrecorded_work"):
        if compact[key] or legacy[key]:
            missing.add(key)
    if "cost" not in missing and (compact["cost_basis"] == "mixed" or compact["cost_basis"] != legacy["cost_basis"]):
        missing.add("cost_basis")
    if missing:
        return {"claim": "insufficient", "missing": sorted(missing)}
    return {
        "claim": "comparable",
        "cost_basis": compact["cost_basis"],
        "delta_per_work": {
            name: compact[name] / compact["independent_work"] - legacy[name] / legacy["independent_work"]
            for name in _MEASURES
        },
    }


def _sequences(attempts: list[Attempt], work: dict[str, set[str]]) -> list[dict]:
    tickets: dict[str, list[Attempt]] = defaultdict(list)
    for row in attempts:
        if row.format in ("compact", "legacy"):
            tickets[row.ticket].append(row)
    cohorts = defaultdict(lambda: defaultdict(list))
    for ticket, rows in tickets.items():
        if work[ticket] - {"not_applicable"} != {rows[0].format}:
            continue
        strata = tuple(sorted({row.stratum for row in rows}))
        if all(UNKNOWN not in stratum for stratum in strata):
            cohorts[strata][rows[0].format].extend(rows)
    results = []
    for strata, sides in sorted(cohorts.items()):
        if len(sides) < 2:
            continue
        compact, legacy = _group(sides["compact"], work), _group(sides["legacy"], work)
        results.append({
            "strata": [dict(zip(STRATUM, stratum)) for stratum in strata],
            "compact_work": compact["independent_work"],
            "legacy_work": legacy["independent_work"],
            **_comparison(compact, legacy),
        })
    return results


def reproduce(since: str | None, until: str | None) -> str:
    since = since or '"$SINCE"'
    until = until or '"$UNTIL"'
    return (
        'python3 scripts/handoff_usage.py --db "$SNAPSHOT" --project "$PROJECT" '
        f'--since {since} --until {until} --out "$OUT"'
    )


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
    groups = {key: _group(rows, work) for key, rows in sorted(cells.items())}
    comparisons = [
        {
            **dict(zip(STRATUM, stratum)),
            **_comparison(groups[stratum, "compact"], groups[stratum, "legacy"]),
        }
        for stratum, found in sorted(formats.items()) if _matched(stratum, found)
    ]
    return {
        "reproduce": reproduce(since, until),
        "since": since,
        "until": until,
        "inclusion": list(INCLUSION),
        "totals": _measures(attempts),
        "coverage": _coverage(attempts),
        "groups": [
            {**dict(zip(STRATUM, stratum)), "format": format, **group}
            for (stratum, format), group in groups.items()
        ],
        "matched_strata": len(comparisons),
        "comparisons": comparisons,
        "sequence_comparisons": _sequences(attempts, work),
        "unmatched": [
            {**dict(zip(STRATUM, stratum)), "formats": sorted(found)}
            for stratum, found in sorted(formats.items())
            if not _matched(stratum, found)
        ],
        "mixed_work": sum({"compact", "legacy"} <= found for found in work.values()),
    }
