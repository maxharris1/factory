"""Requested and executed routes for each attempt on one project's frozen cohort.

Execution comes only from job_exposure and job_telemetry rows, never from the
queued recipient, a bot name or intake; anything unrecorded stays unknown.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import get_args

from lib import epoch, eval_corpus, eval_report, exposure, job_detail
from lib.post_ship import UNKNOWN
from lib.redact import redact
from lib.role_router import SkipReason
from lib.schema import EFFORTS, HARNESSES, routed_effort_applies

ROLES = ("plan", "build", "review", "fix")
ROUTES = ("assigned", "fallback", "missing-execution", "unknown")
_SKIP_REASONS = frozenset(get_args(SkipReason))
_DRAW_ROLE = {"build": "build", "fix": "build", "review": "review"}
_VERSION = re.compile(
    r"(?:(?:codex-cli|codex|gemini|cursor-agent|claude) )?v?\d+(?:\.\d+){1,3}"
    r"(?:-(?:alpha|beta|rc|preview|nightly)(?:\.?\d+)?|-[0-9a-f]{7,40})?(?: \(Claude Code\))?"
)
_FINGERPRINT = re.compile(r"[0-9a-f]{7,64}")
_EXECUTED = ("harness", "model", "effort", "cli_version", "brief_template_hash")
INCLUSION = (
    "Eligible work and its plan, build, review and fix attempts are the frozen cohort's for one project; "
    "attempt is the attempt's position among its role's attempts on that work.",
    "requested is the route the job's recorded routing named; planned is the harness it was queued to; "
    "executed is what a dated job_exposure row recorded when the job started.",
    "For a dispatcher failover replacement, requested is the original job's route. "
    "route is assigned when the executed harness is the requested one, fallback when it differs "
    "or the dispatcher rerouted the job, "
    "missing-execution when neither job_exposure nor job_telemetry holds a row for the job, "
    "and unknown otherwise.",
)


def _harness(value: object) -> str:
    return value if value in HARNESSES else UNKNOWN


def _model(value: object) -> str:
    model = exposure.reported_model(value)
    if model is None or "/" in model or "@" in model or redact(model) != model:
        return UNKNOWN
    return model


def _effort(value: object, harness: str, model: str) -> str:
    if value not in EFFORTS or not routed_effort_applies(harness, None if model == UNKNOWN else model):
        return UNKNOWN
    return value


def _version(value: object) -> str:
    if isinstance(value, str) and _VERSION.fullmatch(value) and redact(value) == value:
        return value
    return UNKNOWN


def _fingerprint(value: object) -> str:
    return value if isinstance(value, str) and _FINGERPRINT.fullmatch(value) else UNKNOWN


def _stored(directory: Path | None, job: str, raw: object) -> dict | None:
    """A cold job's large keys, such as `routing`, are read back from its job-detail sidecar."""
    try:
        raw = job_detail.load(directory, job, raw) if isinstance(raw, str) else raw
    except ValueError:
        pass
    return _detail(raw)


def _detail(raw: object) -> dict | None:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _requested(role: str, routing: dict | None, plan_mode: object) -> dict[str, str]:
    if routing is None:
        return dict.fromkeys(("harness", "model", "effort"), UNKNOWN)
    side = "reviewer" if role == "review" else "builder"
    if role == "plan" and "planner" in routing:
        side = "plan"
        harness = _harness(routing["planner"])
    else:
        harness = _harness(routing.get(side))
    model, effort = routing.get(f"{side}_model"), routing.get(f"{side}_effort")
    if role == "plan" and side == "builder" and plan_mode == "light":
        model = effort = None
    model = _model(model)
    return {"harness": harness, "model": model, "effort": _effort(effort, harness, model)}


def _draw(role: str, routing: dict | None) -> dict[str, str | None]:
    if routing is None:
        return {"status": UNKNOWN, "harness": UNKNOWN, "skipped_reason": None}
    sample = routing.get("sample")
    entry = sample.get(_DRAW_ROLE.get(role, "")) if isinstance(sample, dict) else None
    if not isinstance(entry, dict):
        return {"status": "none", "harness": UNKNOWN, "skipped_reason": None}
    status = _draw_status(entry.get("picked"), entry.get("skipped_reason"), entry.get("landed"), "landed" in entry)
    return {
        "status": status,
        "harness": (
            _harness(entry.get("harness")) if status in ("picked", "skipped") else None if status == "missed" else UNKNOWN
        ),
        "skipped_reason": entry["skipped_reason"] if status == "skipped" else None,
    }


def _draw_status(picked: object, reason: object, landed: object, recorded: bool) -> str:
    """A sample without `landed` keeps the last entry on a miss, so its guard reason stays unclassified."""
    known_reason = reason is None or reason in _SKIP_REASONS
    if not isinstance(picked, bool) or not known_reason or (recorded and not isinstance(landed, bool)):
        return UNKNOWN
    if picked:
        return UNKNOWN if landed is False else "picked"
    if not recorded:
        return "missed" if reason is None else "unclassified"
    if landed:
        return UNKNOWN if reason is None else "skipped"
    return "missed"


def _retry(number: object, detail: dict | None) -> bool | str:
    if detail is not None and detail.get("retry_of"):
        return True
    if isinstance(number, int) and not isinstance(number, bool) and number > 0:
        return number > 1
    return UNKNOWN


def _jobs(connection: sqlite3.Connection, ids: list[str]) -> dict[str, dict]:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    jobs = eval_report._columns(connection, "jobs")
    exp = eval_report._columns(connection, "job_exposure") if "job_exposure" in tables else set()
    tel = eval_report._columns(connection, "job_telemetry") if "job_telemetry" in tables else set()
    exp_join = "LEFT JOIN job_exposure e ON e.job_id = j.id" if "job_id" in exp else ""
    tel_join = "LEFT JOIN job_telemetry t ON t.job_id = j.id" if "job_id" in tel else ""
    fields = ", ".join(f"e.{name}" if exp_join and name in exp else "NULL" for name in _EXECUTED)
    dated = "epoch(e.recorded_at) IS NOT NULL" if exp_join and "recorded_at" in exp else "0"
    directory = job_detail.root(connection)
    found: dict[str, dict] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for job, detail, recipient, has_exposure, has_telemetry, is_dated, *executed in connection.execute(
            f"SELECT j.id, {'j.detail' if 'detail' in jobs else 'NULL'}, "
            f"{'j.recipient' if 'recipient' in jobs else 'NULL'}, "
            f"{'e.job_id IS NOT NULL' if exp_join else 'NULL'}, {'t.job_id IS NOT NULL' if tel_join else 'NULL'}, "
            f"{dated}, "
            f"{fields} FROM jobs j {exp_join} {tel_join} WHERE j.id IN ({', '.join('?' * len(chunk))})",
            chunk,
        ):
            found[str(job)] = {
                "detail": _stored(directory, str(job), detail),
                "planned": _harness(recipient),
                "recorded": None if has_exposure is None and has_telemetry is None else bool(has_exposure or has_telemetry),
                "executed": dict(zip(_EXECUTED, executed)) if has_exposure and is_dated else None,
            }
    return found


def _failover_of(detail: dict | None) -> str | None:
    source = detail.get("failover_of") if detail else None
    return source if isinstance(source, str) and source else None


def _sources(connection: sqlite3.Connection, jobs: dict[str, dict], project: str) -> dict[str, dict | None]:
    details = {job: row["detail"] for job, row in jobs.items()}
    pending = {source for row in jobs.values() if (source := _failover_of(row["detail"]))} - details.keys()
    if not {"detail", "repo"} <= eval_report._columns(connection, "jobs"):
        return details
    directory = job_detail.root(connection)
    while pending:
        chunk = sorted(pending)[:500]
        rows = dict(connection.execute(
            f"SELECT id, detail FROM jobs WHERE lower(repo) = ? AND id IN ({', '.join('?' * len(chunk))})",
            (project, *chunk),
        ))
        for job in chunk:
            details[job] = _stored(directory, job, rows.get(job))
        pending = (pending - set(chunk)) | {
            source for job in chunk if (source := _failover_of(details[job]))
        } - details.keys()
    return details


def _original(detail: dict | None, details: dict[str, dict | None]) -> dict | None:
    seen: set[str] = set()
    while (source := _failover_of(detail)) is not None:
        if source in seen or source not in details:
            return None
        seen.add(source)
        detail = details[source]
    return detail


def _route(requested: str, executed: str, recorded: bool | None, failover: bool) -> str:
    if recorded is False:
        return "missing-execution"
    if recorded is None:
        return UNKNOWN
    if failover:
        return "fallback"
    if UNKNOWN in (requested, executed):
        return UNKNOWN
    return "assigned" if requested == executed else "fallback"


def _attempt(ticket: str, role: str, number: int, raw: dict, job: dict | None,
             details: dict[str, dict | None]) -> dict:
    own = job["detail"] if job else None
    failover = _failover_of(own) is not None
    detail = _original(own, details) if failover else own
    row = (job or {}).get("executed") or {}
    harness, model = _harness(row.get("harness")), _model(row.get("model"))
    executed = {
        "harness": harness,
        "model": model,
        "effort": _effort(row.get("effort"), harness, model),
        "cli_version": _version(row.get("cli_version")),
        "prompt_fingerprint": _fingerprint(row.get("brief_template_hash")),
    }
    routing = detail.get("routing") if detail else None
    routing = routing if isinstance(routing, dict) else None
    requested = _requested(role, routing, detail.get("plan_mode") if detail else None)
    return {
        "ticket_id": ticket,
        "role": role,
        "attempt": number,
        "retry": _retry(raw.get("attempt"), own),
        "requested": requested,
        "draw": _draw(role, routing),
        "planned": {"harness": job["planned"] if job else UNKNOWN},
        "executed": executed,
        "route": _route(requested["harness"], executed["harness"], job["recorded"] if job else None, failover),
    }


def _counts(attempts: list[dict], tickets: list[str]) -> dict[str, dict[str, int]]:
    counts = {}
    for role in ROLES:
        rows = [row for row in attempts if row["role"] == role]
        routes = Counter(row["route"] for row in rows)
        counts[role] = {
            "attempts": len(rows),
            **{route: routes[route] for route in ROUTES},
            "skipped_draw": sum(row["draw"]["status"] == "skipped" for row in rows),
            "missed_draw": sum(row["draw"]["status"] == "missed" for row in rows),
            "unclassified_draw": sum(row["draw"]["status"] == "unclassified" for row in rows),
            "retry": sum(row["retry"] is True for row in rows),
            "work_without_attempt": len(set(tickets) - {row["ticket_id"] for row in rows}),
        }
    return counts


def trace(db: Path, project: str, since: str | None = None, until: str | None = None,
          cutoff: str | None = None, *, until_exclusive: bool = False) -> dict:
    frozen = eval_corpus.cohort(
        db, since, until, cutoff, attempts_for=project, until_exclusive=until_exclusive,
    )
    records = frozen["records"]
    ids = sorted({a["job_id"] for r in records for a in r["attempts"] if a["job_id"] != UNKNOWN})
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        epoch.register(connection)
        jobs = _jobs(connection, ids)
        details = _sources(connection, jobs, project.lower())
    attempts = []
    for record in records:
        seen: Counter[str] = Counter()
        for raw in record["attempts"]:
            seen[raw["role"]] += 1
            attempts.append(
                _attempt(record["ticket_id"], raw["role"], seen[raw["role"]], raw, jobs.get(raw["job_id"]), details)
            )
    tickets = [record["ticket_id"] for record in records]
    return {
        "project": project.lower(),
        "since": frozen["since"],
        "until": frozen["until"],
        "cutoff": frozen["cutoff"],
        "inclusion": list(INCLUSION),
        "eligible_work": len(tickets),
        "work_without_attempt": len(set(tickets) - {row["ticket_id"] for row in attempts}),
        "counts": _counts(attempts, tickets),
        "attempts": attempts,
    }


def export(db: Path, out: Path, project: str, since: str | None = None, until: str | None = None,
           cutoff: str | None = None) -> None:
    traced = trace(db, project, since, until, cutoff)
    if out.exists() and out.samefile(db):
        raise eval_corpus.EvalCorpusError("--out must differ from --db")
    out.write_text(json.dumps(traced, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n")
