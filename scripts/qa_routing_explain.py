from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

import yaml

from lib import job_detail
from lib.factory_md import QA_RUNNERS, FactoryConfig, QaConfig, load_factory_md, parse_factory_md
from lib.load import Finding, load_yaml, split_front_matter
from lib.qa_cloud import ReconciledJob, reconcile_assignments
from lib.qa_runner_policy import QaRunnerDecision, assignment_unit, decide_qa_runner
from lib.role_router import KNOWN_HARNESSES, ROUTING_PATH, RoutingConfig, load_routing_yml
from lib.routing_settings import live_routing


def _runners(qa: QaConfig | None, allocated: bool) -> list[dict]:
    rows = []
    cloud = {name.removesuffix("-cloud"): name for name in QA_RUNNERS if name.endswith("-cloud")}
    configured = qa.runners if qa else ()
    weights = dict(qa.allocation.weights) if qa and qa.allocation and allocated else {}
    for position, runner in enumerate(configured, 1):
        if weights:
            eligibility = "eligible" if weights[runner.name] else "fallback"
        elif position == 1:
            eligibility = "primary"
        else:
            eligibility = "shootout" if qa and qa.shootout else "fallback"
        harness = runner.name.removesuffix("-cloud")
        rows.append({
            "harness": harness if harness in cloud else None,
            "runner": runner.name, "position": position, "eligibility": eligibility, "model": "unknown",
        })
    for harness in KNOWN_HARNESSES:
        name = cloud.get(harness)
        if any(runner.name == name for runner in configured):
            continue
        rows.append({
            "harness": harness, "runner": name, "position": None,
            "eligibility": "not-configured" if name else "unsupported", "model": "unknown",
        })
    return rows


def _decisions(
    qa: QaConfig | None, repo: str, tickets: list[str],
) -> tuple[list[QaRunnerDecision | None], str | None]:
    try:
        return [decide_qa_runner(qa, repo, ticket) for ticket in tickets], None
    except ValueError as exc:
        return [None] * len(tickets), f"qa-allocation:{type(exc).__name__}"


def _prediction(qa: QaConfig | None, decision: QaRunnerDecision | None) -> dict:
    if decision:
        return {"primary": decision.selected, "fallbacks": [runner.name for runner in decision.fallbacks]}
    if not qa:
        return {"primary": None, "fallbacks": []}
    return {
        "primary": qa.runners[0].name,
        "fallbacks": [] if qa.shootout else [runner.name for runner in qa.runners[1:]],
    }


def _latest(connection: sqlite3.Connection, repo: str) -> dict[str, ReconciledJob | None] | None:
    latest: dict[str, str] = {}
    try:
        jobs = {job.job_id: job for job in reconcile_assignments(connection).jobs}
        rows = connection.execute(
            "SELECT id, ticket_id, detail FROM jobs WHERE action = 'qa' AND lower(repo) = ? ORDER BY created_at, rowid",
            (repo.lower(),),
        ).fetchall()
        for job_id, ticket_id, raw in rows:
            if json.loads(job_detail.load_row(connection, job_id, raw) or "{}").get("arm", "primary") == "primary":
                latest[str(ticket_id)] = job_id
    except (ValueError, sqlite3.Error):
        return None
    return {ticket: jobs.get(job_id) for ticket, job_id in latest.items()}


def _recorded(
    latest: dict[str, ReconciledJob | None] | None, ticket: str, decision: QaRunnerDecision | None,
) -> dict | str | None:
    if latest is None:
        return "unreadable"
    job = latest.get(ticket)
    if job is None:
        return None
    return {
        "assigned": job.assigned, "actual": job.actual, "reason": job.move_reason, "state": job.state,
        "same_policy": decision is not None and decision.assignment_id == job.assignment_id,
    }


def explain(
    qa: QaConfig | None, routing: RoutingConfig, connection: sqlite3.Connection, repo: str, tickets: list[str],
    policy_findings: tuple[str, ...] = (),
) -> dict:
    _, table = live_routing(connection, routing)
    requested = {entry.harness: round(entry.share * 100) for entry in table.qa if entry.harness in KNOWN_HARNESSES}
    if policy_findings:
        decisions, error = [None] * len(tickets), "qa-allocation:config"
    else:
        decisions, error = _decisions(qa, repo, tickets)
    policy = "qa.runners order" if qa else "disabled"
    if error:
        policy = "invalid"
    elif qa and qa.allocation:
        policy = f"qa.allocation r{qa.allocation.revision}"
    latest = _latest(connection, repo)
    return {
        "requested": {"source": f"routing v{table.version}" if requested else "defaults", "percent": requested},
        "policy": policy,
        "policy_error": error,
        "policy_findings": list(policy_findings),
        "blocking": qa.gate if qa else "disabled",
        "note": "The saved QA shares do not select the cloud QA runner.",
        "runners": _runners(qa, allocated=error is None),
        "tickets": [
            {"prediction": _prediction(qa, decision), "recorded": _recorded(latest, ticket, decision)}
            for ticket, decision in zip(tickets, decisions)
        ],
    }


def _recorded_text(recorded: dict | str | None) -> str:
    if not isinstance(recorded, dict):
        return recorded or "none"
    return (
        f"assigned {recorded['assigned']} | actual {recorded['actual'] or 'not observed'}"
        f" | reason {recorded['reason'] or 'none'} | state {recorded['state']}"
        f" | same policy: {'yes' if recorded['same_policy'] else 'no'}"
    )


def _text(report: dict) -> str:
    requested = report["requested"]
    shares = ", ".join(f"{name} {value}%" for name, value in requested["percent"].items())
    error = ": ".join(filter(None, [report["policy_error"], "; ".join(report["policy_findings"])]))
    policy = report["policy"] + (f" ({error})" if error else "")
    lines = [
        f"Requested QA shares ({requested['source']}): {shares or 'none'}",
        report["note"],
        f"Policy: {policy} | qa.gate: {report['blocking']}",
    ]
    for row in report["runners"]:
        prefix = f"{row['position']}. " if row["position"] else ""
        name = row["runner"] or row["harness"]
        model = f" (model {row['model']})" if row["position"] else ""
        lines.append(f"{prefix}{name}: {row['eligibility']}{model}")
    for index, ticket in enumerate(report["tickets"], 1):
        prediction = ticket["prediction"]
        fallbacks = ", ".join(prediction["fallbacks"]) or "none"
        lines.append(f"Ticket {index} predicted primary: {prediction['primary'] or 'none'} | fallbacks: {fallbacks}")
        lines.append(f"Ticket {index} recorded: {_recorded_text(ticket['recorded'])}")
    return "\n".join(lines)


def _without_allocation(path: Path, findings: list[Finding]) -> tuple[FactoryConfig | None, tuple[str, ...]]:
    errors = tuple(item.message for item in findings if item.severity == "error")
    if not errors or not all("qa.allocation" in message for message in errors):
        return None, ()
    data = load_yaml(split_front_matter(path.read_text(encoding="utf-8"))[0])
    qa = data.get("qa") if isinstance(data, dict) else None
    if not isinstance(qa, dict) or "allocation" not in qa:
        return None, ()
    del qa["allocation"]
    config, _ = parse_factory_md(f"---\n{yaml.safe_dump(data, sort_keys=False)}---\n")
    return config, _redacted(errors) if config else ()


def _redacted(errors: tuple[str, ...], shown: int = 5) -> tuple[str, ...]:
    redacted = list(dict.fromkeys(
        "qa.allocation has an unknown field" if message.startswith("unknown field ") else message
        for message in errors
    ))
    hidden = len(redacted) - shown
    return (*redacted[:shown], *([f"{hidden} more qa.allocation findings"] if hidden > 0 else []))


class SnapshotError(ValueError):
    pass


def _snapshot(path: Path) -> sqlite3.Connection:
    path = path.resolve(strict=True)
    live = os.getenv("ORCH_DB")
    if live and Path(live).exists() and path.samefile(live):
        raise SnapshotError("refusing ORCH_DB, supply a disposable snapshot")
    if not path.is_file() or not path.stat().st_size:
        raise SnapshotError("expected a nonempty SQLite snapshot")
    if any(Path(f"{path}-{suffix}").exists() for suffix in ("wal", "shm", "journal")):
        raise SnapshotError("supply a standalone SQLite backup without sidecar files")
    return sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Explain new QA runner assignments offline from trusted config.")
    parser.add_argument("--factory-md", type=Path, required=True)
    parser.add_argument("--routing", type=Path, default=ROOT / ROUTING_PATH)
    parser.add_argument("--db", type=Path, required=True, help="Standalone SQLite snapshot, never the worker database")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ticket", required=True, action="append", help="Repeat for up to 20 new tickets")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    if len(args.ticket) > 20:
        parser.error("at most 20 tickets")
    try:
        for ticket in args.ticket:
            assignment_unit(args.repo, ticket)
    except ValueError:
        parser.error("invalid repository or ticket")
    try:
        factory, findings = load_factory_md(args.factory_md)
        policy_findings: tuple[str, ...] = ()
        if not factory:
            factory, policy_findings = _without_allocation(args.factory_md, findings)
        routing, _ = load_routing_yml(args.routing)
    except (OSError, ValueError, yaml.YAMLError):
        parser.error("cannot read project or routing configuration")
    if not factory or not routing:
        parser.error("invalid project or routing configuration")
    try:
        with closing(_snapshot(args.db)) as connection:
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
            report = explain(factory.qa, routing, connection, args.repo, args.ticket, policy_findings)
    except SnapshotError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error):
        parser.error("cannot read SQLite snapshot")
    print(json.dumps(report) if args.format == "json" else _text(report))
    return 1 if report["policy_error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
