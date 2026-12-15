from __future__ import annotations

import json
import math
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import eval_lane_health
from lib.eval_report import QA_RESULTS, QA_SCOPES
from lib.factory_md import QA_RUNNERS
from lib.job_detail import as_object
from lib.redact import redact


@dataclass(frozen=True)
class FrozenAttempt:
    kind: str
    runner: str
    attempt: int
    state: str


@dataclass(frozen=True)
class FrozenJob:
    job_ref: int
    project: int
    pr_cluster: int
    scope: str
    assigned: str
    assignment_source: str
    served: str
    fallback: bool
    state: str
    result: str | None
    superseded: bool
    attempts: tuple[FrozenAttempt, ...]


@dataclass(frozen=True)
class FrozenExport:
    until: str
    limit: int
    jobs: tuple[FrozenJob, ...]
    zero_lane_jobs: int
    assigned: dict[str, int]
    served: dict[str, int]
    transitions: dict[str, dict[str, int]]
    attempts: dict[str, int]
    lane_health: tuple[dict, ...]
    reconciled: bool


def _latest(rows, cutoff: float, limit: int) -> list[dict]:
    projects = defaultdict(list)
    for row in rows:
        if row["action"] == "qa" and row["created_at"] <= cutoff:
            projects[row["repo"].lower()].append(dict(row))
    return [
        job for _, jobs in sorted(projects.items())
        for job in sorted(jobs, key=lambda j: (j["created_at"], j["id"]), reverse=True)[:limit]
    ]


def _read_db(uri: str, cutoff: float, limit: int):
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        headers = db.execute("SELECT id, repo, action, created_at FROM jobs WHERE action = 'qa'")
        selected = _latest(headers, cutoff, limit)
        ids = json.dumps([row["id"] for row in selected])

        def rows(fields, table, key):
            query = f"SELECT {fields} FROM {table} WHERE {key} IN (SELECT value FROM json_each(?))"
            return [dict(row) for row in db.execute(query, (ids,))]

        jobs = rows("id, repo, ticket_id, head, state, finished_at, detail", "jobs", "id")
        by_id = {job["id"]: job for job in jobs}
        runs = rows("job_id, head, round, scope, runner, state, result, reason, started_at, finished_at",
                    "qa_runs", "job_id")
        lanes = rows("job_id, lane_id, kind, slice, runner, attempt, state, reason, started_at, finished_at",
                     "qa_lanes", "job_id")
        return [by_id[row["id"]] for row in selected], runs, lanes


def _snapshot(path: Path, cutoff: float, limit: int):
    source = path.resolve(strict=True)
    wal = Path(f"{source}-wal")
    journal = Path(f"{source}-journal")
    if not wal.exists() and not journal.exists():
        return _read_db(f"{source.as_uri()}?mode=ro&immutable=1", cutoff, limit)
    with tempfile.TemporaryDirectory(prefix="qa-provider-") as tmp:
        copy = Path(tmp) / source.name
        shutil.copyfile(source, copy)
        for sidecar in (wal, journal):
            if sidecar.exists():
                shutil.copyfile(sidecar, Path(tmp) / sidecar.name)
        uri = copy.as_uri() if journal.exists() else f"{copy.as_uri()}?mode=ro"
        return _read_db(uri, cutoff, limit)


def _runner(name: object) -> str:
    return name if name in QA_RUNNERS else "unknown"


def _assignment(detail: dict, run: dict) -> tuple[str, str]:
    decision = detail.get("assignment")
    if decision is None:
        return _runner(detail.get("runner") or run.get("runner")), "legacy-unallocated"
    selected = decision.get("selected") if isinstance(decision, dict) else None
    if not isinstance(selected, dict):
        return "unknown", "unknown"
    return _runner(selected.get("runner")), "allocation"


def _finished(row: dict, cutoff: float) -> bool:
    finish = row.get("finished_at")
    return finish is not None and finish <= cutoff


def _status(job: dict, run: dict, cutoff: float) -> tuple[str, str | None]:
    if _finished(run, cutoff):
        if run["state"] == "reported" and run.get("result") in QA_RESULTS:
            return "reported", run["result"]
        if run["state"] == "cancelled":
            return "cancelled", None
        return "unreported", None
    if run.get("finished_at") is not None or not _finished(job, cutoff):
        return "open", None
    return ("cancelled" if job["state"] == "cancelled" else "unreported"), None


def _observation(lane: dict, repo: str, pr: int, head: str | None, cutoff: float) -> dict:
    if lane["kind"] not in ("head", "regression", "base-check"):
        raise ValueError("invalid lane kind")
    finish = lane.get("finished_at")
    state = lane["state"]
    if finish is not None and finish > cutoff:
        state, finish = "running", None
    active = state in ("running", "launching", "pending")
    if not active and (finish is None or finish < lane["started_at"]):
        state = "unknown"
    return {
        "repo": repo, "pr": pr, "head": head, "lane_id": lane["lane_id"],
        "kind": lane["kind"], "slice": lane["slice"], "runner": _runner(lane["runner"]),
        "started_at": lane["started_at"], "finished_at": finish, "at": cutoff if active else finish,
        "state": state, "reason": None if active else lane.get("reason"),
    }


def _attempt(obs: dict, number: int) -> FrozenAttempt:
    if type(number) is not int or number not in (1, 2):
        raise ValueError("invalid lane attempt")
    states = ("pending", "launching", "running", "reported", "cancelled", "dropped", "gap", "timed-out")
    state = obs["state"] if obs["state"] in states else "unknown"
    return FrozenAttempt(obs["kind"], obs["runner"], number, state)


def _census(observations: dict, projects: dict, until: datetime) -> tuple[dict, ...]:
    groups = []
    for repo, rows in observations.items():
        health = eval_lane_health.build(
            rows, repo=repo, since=datetime.min.replace(tzinfo=timezone.utc),
            until=until + timedelta(microseconds=1),
        )
        expected = Counter((row["runner"], row["kind"]) for row in rows)
        if {key: tally.attempts for key, tally in health.groups.items()} != expected:
            raise ValueError("physical attempts do not reconcile with lane health")
        for (runner, kind), tally in sorted(health.groups.items()):
            groups.append({"project": projects[repo], "runner": runner, "kind": kind, **asdict(tally)})
    return tuple(groups)


def _index_runs(runs: list[dict], cutoff: float) -> dict[str, dict]:
    by_job = {}
    for run in runs:
        if run["started_at"] <= cutoff:
            if run["job_id"] in by_job:
                raise ValueError("ambiguous QA run")
            by_job[run["job_id"]] = run
    return by_job


def _freeze(jobs: list[dict], runs: list[dict], lanes: list[dict], until: datetime, limit: int) -> FrozenExport:
    cutoff = until.timestamp()
    by_job = _index_runs(runs, cutoff)
    attempts = defaultdict(list)
    for lane in lanes:
        if not math.isfinite(lane["started_at"]):
            raise ValueError("invalid lane start")
        if lane["started_at"] <= cutoff:
            attempts[lane["job_id"]].append(lane)

    projects, clusters = {}, {}
    heads = defaultdict(set)
    rounds = defaultdict(int)
    observations = defaultdict(list)
    transitions = defaultdict(Counter)
    frozen = []
    for ref, job in enumerate(jobs, 1):
        repo = job["repo"].lower()
        project = projects.setdefault(repo, len(projects) + 1)
        run = by_job.get(job["id"], {})
        detail = job.get("detail")
        if not isinstance(detail, dict):
            detail = as_object(detail) or {}
        key = (repo, detail.get("pr_number") or job["ticket_id"])
        cluster = clusters.setdefault(key, len(clusters) + 1)
        head = job.get("head") or detail.get("head") or run.get("head")
        if head is not None:
            heads[cluster].add(head)
        review_round = run.get("round")
        if review_round is not None:
            rounds[cluster] = max(rounds[cluster], review_round)
        superseded = (
            (_finished(run, cutoff) and (run["state"] == "stale" or run.get("reason") == "new-head"))
            or (head is not None and len(heads[cluster]) > 1)
            or (review_round is not None and rounds[cluster] > review_round)
        )

        physical = []
        for lane in sorted(attempts[job["id"]], key=lambda l: (l["started_at"], l["lane_id"])):
            obs = _observation(lane, repo, cluster, head, cutoff)
            observations[repo].append(obs)
            physical.append(_attempt(obs, lane["attempt"]))
        assigned, source = _assignment(detail, run)
        providers = {a.runner for a in physical}
        state, result = _status(job, run, cutoff)
        if not providers and state == "reported":
            providers.add(_runner(run.get("runner")))
        served = "mixed" if len(providers) > 1 else next(iter(providers), "unserved")
        fallback = assigned != "unknown" and bool(providers - {assigned, "unknown"})
        transitions[assigned][served] += 1
        scope = detail.get("scope", run.get("scope"))
        frozen.append(FrozenJob(
            job_ref=ref, project=project, pr_cluster=cluster,
            scope=scope if scope in (*QA_SCOPES, "none") else "unknown",
            assigned=assigned, assignment_source=source, served=served, fallback=fallback,
            state=state, result=result, superseded=superseded, attempts=tuple(physical),
        ))

    groups = _census(observations, projects, until)
    totals = {"head": 0, "base": 0}
    for group in groups:
        totals["head" if group["kind"] == "head" else "base"] += group["attempts"]
    return FrozenExport(
        until=until.isoformat().replace("+00:00", "Z"), limit=limit, jobs=tuple(frozen),
        zero_lane_jobs=sum(not j.attempts for j in frozen),
        assigned=dict(Counter(j.assigned for j in frozen)),
        served=dict(Counter(j.served for j in frozen)),
        transitions={k: dict(v) for k, v in transitions.items()},
        attempts=totals, lane_health=groups,
        reconciled=sum(totals.values()) == sum(len(rows) for rows in attempts.values()),
    )


def export(*, until: datetime, limit: int, db: Path | None = None, fixture: Path | None = None) -> FrozenExport:
    if until.utcoffset() != timedelta(0) or type(limit) is not int or limit < 1:
        raise ValueError("expected a UTC cutoff and a positive limit")
    if db is not None and fixture is None:
        jobs, runs, lanes = _snapshot(db, until.timestamp(), limit)
    elif fixture is not None and db is None:
        data = json.loads(fixture.read_text(encoding="utf-8"))
        jobs = _latest(data["jobs"], until.timestamp(), limit)
        ids = {job["id"] for job in jobs}
        if len(ids) != len(jobs):
            raise ValueError("duplicate QA job")
        runs = [r for r in data.get("qa_runs", []) if r.get("job_id") in ids]
        lanes = [l for l in data.get("qa_lanes", []) if l["job_id"] in ids]
    else:
        raise ValueError("expected exactly one snapshot")
    return _freeze(jobs, runs, lanes, until, limit)


def render(report: FrozenExport) -> str:
    output = json.dumps(asdict(report), sort_keys=True, allow_nan=False)
    if redact(output) != output:
        raise ValueError("unsafe export")
    return output
