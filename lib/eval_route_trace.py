"""Requested and executed routes for each attempt on one project's frozen cohort.

Offline and read-only: the eligible work and its attempts come from the
#5300 cohort export, and each attempt is joined by job id to its recorded
routing (with routing.sample), job_exposure and job_telemetry rows. A field
nothing recorded stays unknown; execution is never inferred from the queued
recipient, a bot name or intake.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import get_args

from lib import eval_corpus, eval_report, exposure
from lib.post_ship import UNKNOWN
from lib.redact import redact
from lib.role_router import SkipReason
from lib.schema import EFFORTS, HARNESSES

ROLES = ("plan", "build", "review", "fix")
ROUTES = ("assigned", "fallback", "missing-execution", "unknown")
_SKIP_REASONS = frozenset(get_args(SkipReason))
_DRAW_ROLE = {"build": "build", "fix": "build", "review": "review"}
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z .()+_-]{0,79}")
_FINGERPRINT = re.compile(r"[0-9a-f]{7,64}")
_EXECUTED = ("harness", "model", "effort", "cli_version", "brief_template_hash")
INCLUSION = (
    "Eligible work and its plan, build, review and fix attempts are the frozen cohort's for one project; "
    "attempt is the attempt's position among its role's attempts on that work.",
    "requested is the route the job's recorded routing named; planned is the harness it was queued to; "
    "executed is what job_exposure recorded when the job started.",
    "route is assigned when the executed harness is the requested one, fallback when it differs, "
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


def _effort(value: object) -> str:
    return value if value in EFFORTS else UNKNOWN


def _version(value: object) -> str:
    if isinstance(value, str) and _VERSION.fullmatch(value) and redact(value) == value:
        return value
    return UNKNOWN


def _fingerprint(value: object) -> str:
    return value if isinstance(value, str) and _FINGERPRINT.fullmatch(value) else UNKNOWN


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
    return {"harness": harness, "model": _model(model), "effort": _effort(effort)}


def _draw(role: str, routing: dict | None) -> dict[str, str | None]:
    if routing is None:
        return {"status": UNKNOWN, "harness": UNKNOWN, "skipped_reason": None}
    sample = routing.get("sample")
    entry = sample.get(_DRAW_ROLE.get(role, "")) if isinstance(sample, dict) else None
    if not isinstance(entry, dict):
        return {"status": "none", "harness": UNKNOWN, "skipped_reason": None}
    picked, reason = entry.get("picked"), entry.get("skipped_reason")
    if picked is True:
        status = "picked"
    elif picked is False and reason in _SKIP_REASONS:
        status = "skipped"
    elif picked is False and reason is None:
        status = "not-picked"
    else:
        status = UNKNOWN
    return {
        "status": status,
        "harness": _harness(entry.get("harness")),
        "skipped_reason": reason if status == "skipped" else None,
    }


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
    found: dict[str, dict] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for job, detail, recipient, has_exposure, has_telemetry, *executed in connection.execute(
            f"SELECT j.id, {'j.detail' if 'detail' in jobs else 'NULL'}, "
            f"{'j.recipient' if 'recipient' in jobs else 'NULL'}, "
            f"{'e.job_id IS NOT NULL' if exp_join else 'NULL'}, {'t.job_id IS NOT NULL' if tel_join else 'NULL'}, "
            f"{fields} FROM jobs j {exp_join} {tel_join} WHERE j.id IN ({', '.join('?' * len(chunk))})",
            chunk,
        ):
            found[str(job)] = {
                "detail": _detail(detail),
                "planned": _harness(recipient),
                "recorded": None if has_exposure is None and has_telemetry is None else bool(has_exposure or has_telemetry),
                "executed": dict(zip(_EXECUTED, executed)) if has_exposure else None,
            }
    return found


def _route(requested: str, executed: str, recorded: bool | None) -> str:
    if recorded is False:
        return "missing-execution"
    if recorded is None or UNKNOWN in (requested, executed):
        return UNKNOWN
    return "assigned" if requested == executed else "fallback"


def _attempt(ticket: str, role: str, number: int, raw: dict, job: dict | None) -> dict:
    detail = job["detail"] if job else None
    row = (job or {}).get("executed") or {}
    executed = {
        "harness": _harness(row.get("harness")),
        "model": _model(row.get("model")),
        "effort": _effort(row.get("effort")),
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
        "retry": _retry(raw.get("attempt"), detail),
        "requested": requested,
        "draw": _draw(role, routing),
        "planned": {"harness": job["planned"] if job else UNKNOWN},
        "executed": executed,
        "route": _route(requested["harness"], executed["harness"], job["recorded"] if job else None),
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
            "retry": sum(row["retry"] is True for row in rows),
            "work_without_attempt": len(set(tickets) - {row["ticket_id"] for row in rows}),
        }
    return counts


def trace(db: Path, project: str, since: str | None = None, until: str | None = None,
          cutoff: str | None = None) -> dict:
    frozen = eval_corpus.cohort(db, since, until, cutoff, attempts_for=project)
    records = frozen["records"]
    ids = sorted({a["job_id"] for r in records for a in r["attempts"] if a["job_id"] != UNKNOWN})
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        jobs = _jobs(connection, ids)
    attempts = []
    for record in records:
        seen: Counter[str] = Counter()
        for raw in record["attempts"]:
            seen[raw["role"]] += 1
            attempts.append(
                _attempt(record["ticket_id"], raw["role"], seen[raw["role"]], raw, jobs.get(raw["job_id"]))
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
