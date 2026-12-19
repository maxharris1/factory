from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

import yaml

from lib import job_detail
from lib.dispatch.qa import MixActivationInputs, _opt_in
from lib.factory_md import QA_RUNNERS, FactoryConfig, QaConfig, load_factory_md, parse_factory_md
from lib.load import Finding, load_yaml, split_front_matter
from lib.qa_cloud import LOCAL_DOCKER_RUNNER, OPEN, Assignment, _bounded_unserved, _circuit_open, _last_move_reason
from lib.qa_lane_diagnosis import parse_utc
from lib.qa_mixed_policy import (
    EffectivePreview, ProviderReadiness, QaProfile, ReaderSupport, SavedQaMix, WorkerSupport, resolve_activation,
)
from lib.qa_runner_policy import (
    MIXED_LANE_RUNNERS, MIXED_POLICY_SCHEME, ParsedAssignment, QaRunnerDecision, assignment_unit, decide_qa_runner,
    parse_assignment_record,
)
from lib.qa_runners.claude_cloud import ProjectSetupFailure
from lib.role_router import KNOWN_HARNESSES, ROUTING_PATH, RoutingConfig, load_routing_yml
from lib.routing_settings import live_routing


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite number")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _array(value: object) -> list:
    if not isinstance(value, list):
        raise ValueError("expected array")
    return value


def _pairs(value: object) -> list[tuple]:
    pairs = []
    for item in _array(value):
        first, second = _array(item)
        pairs.append((first, second))
    return pairs


def _read_mix_evidence(path: Path) -> MixActivationInputs:
    data = json.loads(path.read_bytes(), parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    saved = data["saved_mix"]
    saved["profiles"] = tuple(QaProfile(**p) for p in _array(saved["profiles"]))
    saved["shares"] = _pairs(saved["shares"])
    saved["off"] = _array(saved.get("off", []))
    data["saved_mix"] = SavedQaMix(**saved)
    readiness = _array(data["readiness"])
    if any(not isinstance(r["capabilities"], dict) for r in readiness):
        raise ValueError("expected capabilities object")
    data["readiness"] = tuple(ProviderReadiness(**r) for r in readiness)
    for reader in _array(data["readers"]):
        reader["schemes"] = frozenset(_array(reader["schemes"]))
    data["readers"] = tuple(ReaderSupport(**r) for r in data["readers"])
    for worker in _array(data["workers"]):
        worker["profiles"] = frozenset(_pairs(worker["profiles"]))
    data["workers"] = tuple(WorkerSupport(**w) for w in data["workers"])
    return MixActivationInputs(**data)


def _mix_preview(qa: QaConfig, inputs: MixActivationInputs, repo: str, ticket: str) -> EffectivePreview:
    assert qa.mix is not None
    return resolve_activation(
        repo=repo, ticket=ticket, qa=qa, saved_mix=inputs.saved_mix, opt_in=_opt_in(qa.mix),
        readiness=inputs.readiness, readers=inputs.readers, workers=inputs.workers, now=inputs.now,
    )


def _redacted_record(record: dict) -> dict:
    return {
        "scheme": record["scheme"], "requested": record["requested"],
        "profile": record["profile"], "selected": record["selected"],
        "fallbacks": [item["runner"] for item in record["fallbacks"]],
    }


def _mix_report(
    connection: sqlite3.Connection, qa: QaConfig, inputs: MixActivationInputs, repo: str, ticket: str,
) -> dict:
    new: bool | str
    try:
        new = connection.execute(
            "SELECT 1 FROM qa_runs JOIN jobs ON jobs.id = qa_runs.job_id "
            "WHERE qa_runs.repo = ? AND qa_runs.ticket_id = ? AND qa_runs.arm = 'primary' LIMIT 1",
            (repo.lower(), ticket),
        ).fetchone() is None
    except sqlite3.Error:
        new = "unreadable"
    try:
        preview = _mix_preview(qa, inputs, repo, ticket)
    except Exception as exc:
        return {"new": new, "status": f"error:{type(exc).__name__}"}
    if preview.status == "mixed":
        assert preview.assignment_record is not None
        return {
            "new": new, "status": "mixed", "runner": preview.runner,
            "record": _redacted_record(preview.assignment_record),
        }
    return {
        "new": new, "status": preview.status, "codes": sorted({r.code for r in preview.refusals}),
        "current": {"status": "weighted" if preview.assignment_record else "ordered", "runner": preview.runner},
    }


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


@dataclass(frozen=True)
class SnapshotJob:
    job_id: str
    state: str
    created_at: float
    kind: str
    runner: str
    assignment: Assignment | None
    primary_run_id: str | None


def _latest(connection: sqlite3.Connection, repo: str, ticket: str) -> SnapshotJob | None:
    rows = connection.execute(
        "SELECT id, detail, state, created_at, attempt, head FROM jobs "
        "WHERE action = 'qa' AND lower(repo) = ? AND ticket_id = ? ORDER BY created_at DESC, rowid DESC",
        (repo.lower(), ticket),
    )
    for job_id, raw, state, created, attempt, head in rows:
        detail = job_detail.as_object(raw)
        if not detail:
            raise ValueError("missing QA job detail")
        spilled = detail.get(job_detail.MARKER, [])
        if not isinstance(spilled, list) or {"arm", "assignment", "runner"}.intersection(spilled):
            raise ValueError("incomplete QA job detail")
        if detail.get("arm", "primary") != "primary":
            continue
        assignment = Assignment.of(detail.get("assignment"))
        runner = assignment.selected if assignment else detail.get("runner")
        if runner not in QA_RUNNERS or ("assignment" in detail and not assignment):
            raise ValueError("unknown QA runner")
        if state == "queued" and "live" not in detail:
            raise ValueError("missing QA plan")
        head = head or detail.get("head")
        kind = "retry" if attempt > 1 else "new"
        if state == "queued" and attempt == 1 and head:
            for _, previous_raw, _, _, _, previous_head in rows:
                previous = job_detail.as_object(previous_raw)
                if not previous or previous.get("arm", "primary") != "primary":
                    continue
                if (previous_head or previous.get("head")) == head:
                    kind = "retry"
                    break
        run_id = detail.get("run_id") if detail.get("arm") == "primary" else None
        return SnapshotJob(job_id, state, created, kind, runner, assignment, run_id if isinstance(run_id, str) else None)
    return None


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _backoff(connection: sqlite3.Connection, runner: str, cutoff: float) -> dict:
    try:
        row = connection.execute("SELECT until FROM qa_runner_backoff WHERE runner = ?", (runner,)).fetchone()
        if row is None:
            return {"backoff": "missing"}
        until = row[0]
        return {
            "backoff": "active" if until > cutoff else "expired",
            "remaining_seconds": max(0, until - cutoff), "until": _utc(until),
        }
    except (sqlite3.Error, TypeError, ValueError, OverflowError, OSError):
        return {"backoff": "unknown"}


_SETUP_ACTIONS = {
    ProjectSetupFailure.ENVIRONMENT_UNMAPPED: "Map this project's QA environment for the runner.",
    ProjectSetupFailure.BASE_MISSING: "Restore this project's base branch.",
    ProjectSetupFailure.WORKSPACE_REFUSED: (
        "An operator reviews the workspace trust prompt by hand. Factory never accepts it automatically."
    ),
    "unknown": "Check the QA circuit flag on the dashboard.",
}


def _project_pause(connection: sqlite3.Connection, repo: str, runner: str, cutoff: float) -> dict:
    try:
        row = connection.execute(
            "SELECT paused_until, setup_failure FROM qa_runner_failures WHERE repo = lower(?) AND runner = ?",
            (repo, runner),
        ).fetchone()
        if row is None or row[0] is None:
            return {"state": "missing"}
        until, tag = row
        cause = tag if tag in set(ProjectSetupFailure) else "unknown"
        return {
            "state": "active" if until > cutoff else "expired",
            "remaining_seconds": max(0, until - cutoff), "until": _utc(until),
            "cause": cause, "action": f"{_SETUP_ACTIONS[cause]} A passing run clears the pause.",
        }
    except (sqlite3.Error, TypeError, ValueError, OverflowError, OSError):
        return {"state": "unknown"}


def _queue(
    connection: sqlite3.Connection, job: SnapshotJob | None, qa: QaConfig | None, repo: str, cutoff: float,
) -> dict | str:
    if job is None:
        return "not observed"
    if not isinstance(job.created_at, (float, int)) or not 0 <= job.created_at <= cutoff:
        return "unknown"
    if job.state != "queued":
        return "not queued"
    pause = _backoff(connection, job.runner, cutoff)
    project = _project_pause(connection, repo, job.runner, cutoff)
    held = pause["backoff"] == "active" or project["state"] == "active"
    fallback = bool(job.assignment and job.assignment.fallbacks and qa and not qa.shootout)
    if not job.assignment and qa and not qa.shootout and not qa.allocation and held:
        order = tuple(runner.name for runner in qa.runners)
        fallback = bool(
            job.primary_run_id and len(order) == 2 and order[0] == job.runner and LOCAL_DOCKER_RUNNER not in order
            and _circuit_open(connection, repo, job.runner)
            and not connection.execute("SELECT 1 FROM qa_lanes WHERE run_id = ?", (job.primary_run_id,)).fetchone()
        )
    return {
        "kind": job.kind, "age_seconds": cutoff - job.created_at,
        "source": "persisted assignment" if job.assignment else "project order", "runner": job.runner,
        "fallback_at_claim": fallback,
        **pause,
        "project_pause": project,
    }


@dataclass
class _AuditTicket:
    runner: str
    job_id: str
    state: str
    conflicting: bool = False


@dataclass
class _AuditPolicy:
    requested: tuple[tuple[str, int], ...]
    tickets: dict[str, _AuditTicket] = field(default_factory=dict)


def _observation(
    connection: sqlite3.Connection, job: SnapshotJob | _AuditTicket, runners: tuple[str, ...],
) -> dict | None:
    try:
        accepted = connection.execute(
            "SELECT runner FROM qa_lanes WHERE job_id = ? AND agent_id IS NOT NULL AND agent_id != '' "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (job.job_id,),
        ).fetchone()
        actual = accepted[0] if accepted else None
        if actual is not None and actual not in runners:
            return None
        reason = _last_move_reason(connection, job.job_id, actual) if actual and actual != job.runner else None
        if job.state == "running" or connection.execute(
            "SELECT 1 FROM qa_lanes WHERE job_id = ? AND state IN (?, ?)", (job.job_id, *OPEN),
        ).fetchone():
            state = "active"
        elif job.state in ("done", "failed", "cancelled") or connection.execute(
            "SELECT 1 FROM qa_runs WHERE job_id = ? AND state IN ('reported', 'cancelled', 'stale')", (job.job_id,),
        ).fetchone():
            state = "terminal"
        else:
            event = connection.execute(
                "SELECT event, detail FROM job_events WHERE job_id = ? "
                "AND event IN ('qa-unserved', 'qa-runner-moved', 'qa-requeued') ORDER BY id DESC LIMIT 1",
                (job.job_id,),
            ).fetchone()
            unserved = event and event[0] == "qa-unserved" and _bounded_unserved(event[1])
            state = "unserved" if job.state == "queued" and unserved else "unreconciled"
    except (sqlite3.Error, TypeError, ValueError):
        return None
    return {"assigned": job.runner, "actual": actual, "reason": reason, "state": state}


def _recorded(
    connection: sqlite3.Connection, job: SnapshotJob | None, decision: QaRunnerDecision | None,
) -> dict | str | None:
    if job is None or job.assignment is None:
        return None
    observation = _observation(connection, job, QA_RUNNERS)
    if observation is None:
        return "unreadable"
    observation["same_policy"] = decision is not None and decision.assignment_id == job.assignment.assignment_id
    return observation


_AUDIT_RUNNERS = (*QA_RUNNERS, *MIXED_LANE_RUNNERS.values())
_AUDIT_LIMIT = 5


def _audit_summary(connection: sqlite3.Connection, label: str, policy: _AuditPolicy) -> dict:
    total = len(policy.tickets)
    assigned = Counter(ticket.runner for ticket in policy.tickets.values())
    actual = Counter()
    states = Counter()
    moved = unreadable = 0
    for ticket in policy.tickets.values():
        observation = _observation(connection, ticket, _AUDIT_RUNNERS)
        if observation is None:
            unreadable += 1
            continue
        unreadable += ticket.conflicting
        states[observation["state"]] += 1
        runner = observation["actual"]
        if runner is not None:
            actual[runner] += 1
            moved += runner != ticket.runner

    def share(count: int) -> dict:
        return {"count": count, "percent": round(100 * count / total)}

    requested = dict(policy.requested)
    providers = dict(MIXED_LANE_RUNNERS)
    if actual[LOCAL_DOCKER_RUNNER]:
        providers[LOCAL_DOCKER_RUNNER] = LOCAL_DOCKER_RUNNER
    return {
        "label": label, "tickets": total, "moved": moved, "unserved": states["unserved"],
        "unreconciled": states["unreconciled"], "unreadable": unreadable,
        "not_observed": share(total - actual.total()),
        "runners": [
            {"provider": provider, "requested": requested.get(provider, 0),
             "assigned": share(assigned[runner]), "actual": share(actual[runner])}
            for provider, runner in providers.items()
        ],
    }


def _audit_assignment(raw: str | None) -> ParsedAssignment | None:
    detail = job_detail.as_object(raw)
    if detail is None:
        raise ValueError("missing QA job detail")
    spilled = detail.get(job_detail.MARKER, [])
    if not isinstance(spilled, list) or "arm" in spilled:
        raise ValueError("unknown QA arm")
    if detail.get("arm", "primary") != "primary":
        return None
    if "assignment" in spilled or "runner" in spilled:
        raise ValueError("incomplete QA job detail")
    record = detail.get("assignment")
    if not isinstance(record, dict):
        return None
    version = record.get("policy_version")
    mixed_version = isinstance(version, str) and version.partition(":")[0] == MIXED_POLICY_SCHEME
    if not mixed_version and record.get("scheme") != MIXED_POLICY_SCHEME:
        return None
    return parse_assignment_record(record)


def _audit(connection: sqlite3.Connection, repo: str) -> dict:
    policies: dict[str, _AuditPolicy] = {}
    hidden: set[str] = set()
    unreadable = 0
    rows = connection.execute(
        "SELECT id, state, detail FROM jobs WHERE action = 'qa' AND lower(repo) = ? ORDER BY created_at, rowid",
        (repo.lower(),),
    )
    for job_id, state, raw in rows:
        try:
            parsed = _audit_assignment(raw)
        except (TypeError, ValueError, RecursionError):
            unreadable += 1
            continue
        if parsed is None:
            continue
        version = parsed.policy_version
        if version not in policies:
            if len(policies) == _AUDIT_LIMIT:
                hidden.add(version)
                continue
            policies[version] = _AuditPolicy(parsed.requested)
        policy = policies[version]
        ticket = policy.tickets.get(parsed.unit)
        if ticket is None:
            policy.tickets[parsed.unit] = _AuditTicket(parsed.selected.runner, job_id, state)
        else:
            ticket.conflicting |= ticket.runner != parsed.selected.runner
            ticket.job_id, ticket.state = job_id, state

    summaries = []
    labels = Counter()
    for version, policy in policies.items():
        label = " ".join(version.split(":")[1:3])
        labels[label] += 1
        if labels[label] > 1:
            label += f" (policy {labels[label]})"
        summaries.append(_audit_summary(connection, label, policy))
    return {"policies": summaries, "more_policies": len(hidden), "unreadable": unreadable}


def explain(
    qa: QaConfig | None, routing: RoutingConfig, connection: sqlite3.Connection, repo: str, tickets: list[str],
    policy_findings: tuple[str, ...] = (), *, as_of: float | None = None,
    mix: MixActivationInputs | None = None, audit: bool = False,
) -> dict:
    _, table = live_routing(connection, routing)
    requested = {entry.harness: round(entry.share * 100) for entry in table.qa if entry.harness in KNOWN_HARNESSES}
    decisions: list[QaRunnerDecision | None]
    error: str | None
    if policy_findings:
        decisions, error = [None] * len(tickets), "qa-allocation:config"
    else:
        decisions, error = _decisions(qa, repo, tickets)
    policy = "qa.runners order" if qa else "disabled"
    if error:
        policy = "invalid"
    elif qa and qa.allocation:
        policy = f"qa.allocation r{qa.allocation.revision}"
    entries = []
    for ticket, decision in zip(tickets, decisions):
        entry: dict = {"prediction": _prediction(qa, decision)}
        if qa and qa.mix and mix:
            entry["mix"] = _mix_report(connection, qa, mix, repo, ticket)
        try:
            job = _latest(connection, repo, ticket)
            entry["recorded"] = _recorded(connection, job, decision)
            if as_of is not None:
                entry["queue"] = _queue(connection, job, qa, repo, as_of)
        except (ValueError, TypeError, sqlite3.Error):
            entry["recorded"] = "unreadable"
            if as_of is not None:
                entry["queue"] = "unreadable"
        entries.append(entry)
    report = {
        "requested": {"source": f"routing v{table.version}" if requested else "defaults", "percent": requested},
        "policy": policy,
        "policy_error": error,
        "policy_findings": list(policy_findings),
        "blocking": qa.gate if qa else "disabled",
        "note": "The saved QA shares do not select the cloud QA runner.",
        "runners": _runners(qa, allocated=error is None),
        "tickets": entries,
    }
    if qa and qa.mix and mix:
        report["note"] = (
            "The runner list and predictions show the project policy. The mix preview applies only to new tickets."
        )
    if as_of is not None:
        report["as_of"] = _utc(as_of)
        report["queue_note"] = (
            "runner-wide backoff (cause unknown) and this project's setup pause | fallback availability unknown"
        )
    if audit:
        report["audit"] = _audit(connection, repo)
    return report


def _recorded_text(recorded: dict | str | None) -> str:
    if not isinstance(recorded, dict):
        return recorded or "none"
    return (
        f"assigned {recorded['assigned']} | actual {recorded['actual'] or 'not observed'}"
        f" | reason {recorded['reason'] or 'none'} | state {recorded['state']}"
        f" | same policy: {'yes' if recorded['same_policy'] else 'no'}"
    )


def _queue_text(queue: dict | str) -> str:
    if isinstance(queue, str):
        return queue
    pause = f"{queue['runner']} backoff {queue['backoff']}"
    if queue["backoff"] == "active":
        pause = f"{queue['runner']} paused for {queue['remaining_seconds']:g}s until {queue['until']}"
    project = queue["project_pause"]
    if project["state"] == "active":
        pause += (
            f" | project setup paused for {project['remaining_seconds']:g}s until {project['until']}"
            f" ({project['cause']}): {project['action']}"
        )
    elif project["state"] != "missing":
        pause += f" | project setup pause {project['state']}"
    return (
        f"queued {queue['kind']} ({queue['source']}) | age {queue['age_seconds']:g}s | {pause}"
        f" | fallback at claim: {'possible' if queue['fallback_at_claim'] else 'no'}"
    )


def _mix_text(mix: dict) -> str:
    age = {True: "new", False: "existing", "unreadable": "unreadable"}[mix["new"]]
    if mix["status"] == "mixed":
        record = mix["record"]
        profile = record["profile"]
        shares = ", ".join(f"{item['runner']} {item['weight']}%" for item in record["requested"])
        return (
            f"{age} | mixed {mix['runner']} (model {profile['model']}, effort {profile['effort']})"
            f" | requested {shares}"
        )
    if mix["status"] == "refused":
        current = mix["current"]
        return (
            f"{age} | refused ({', '.join(mix['codes'])})"
            f" | current policy {current['status']} {current['runner']}"
        )
    return f"{age} | {mix['status']}"


def _audit_text(audit: dict) -> list[str]:
    def share(value: dict) -> str:
        return f"{value['count']} ({value['percent']}%)"

    lines = []
    for policy in audit["policies"]:
        total = policy["tickets"]
        lines.append(
            f"Audit {policy['label']}: {total} ticket{'s' if total != 1 else ''} | moved {policy['moved']}"
            f" | unserved {policy['unserved']} | unreconciled {policy['unreconciled']} | unreadable {policy['unreadable']}"
        )
        for row in policy["runners"]:
            lines.append(
                f"  {row['provider']}: requested {row['requested']}% | assigned {share(row['assigned'])}"
                f" | actual {share(row['actual'])}"
            )
        lines.append(f"  not observed: actual {share(policy['not_observed'])}")
    if audit["more_policies"]:
        lines.append(f"Audit more policies: {audit['more_policies']}")
    lines.append(f"Audit unreadable QA jobs: {audit['unreadable']}")
    return lines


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
    if "as_of" in report:
        lines.append(f"Queue as of {report['as_of']} | {report['queue_note']}")
    for index, ticket in enumerate(report["tickets"], 1):
        prediction = ticket["prediction"]
        fallbacks = ", ".join(prediction["fallbacks"]) or "none"
        lines.append(f"Ticket {index} predicted primary: {prediction['primary'] or 'none'} | fallbacks: {fallbacks}")
        lines.append(f"Ticket {index} recorded: {_recorded_text(ticket['recorded'])}")
        if "mix" in ticket:
            lines.append(f"Ticket {index} mix: {_mix_text(ticket['mix'])}")
        if "queue" in ticket:
            lines.append(f"Ticket {index} queue: {_queue_text(ticket['queue'])}")
    if "audit" in report:
        lines.extend(_audit_text(report["audit"]))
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
    parser = argparse.ArgumentParser(description="Explain QA runner assignments and queue waits offline.")
    parser.add_argument("--factory-md", type=Path, required=True)
    parser.add_argument("--routing", type=Path, default=ROOT / ROUTING_PATH)
    parser.add_argument("--db", type=Path, required=True, help="Standalone SQLite snapshot, never the worker database")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ticket", required=True, action="append", help="Repeat for up to 20 tickets")
    parser.add_argument("--as-of", help="Explain the snapshot queue at this UTC ISO-8601 cutoff")
    parser.add_argument("--mix-evidence", type=Path, metavar="FILE", help="Preview enabled qa.mix with offline JSON")
    parser.add_argument("--audit", action="store_true", help="Audit mixed QA shares for all tickets in this repo")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    if len(args.ticket) > 20:
        parser.error("at most 20 tickets")
    try:
        as_of = parse_utc(args.as_of).timestamp() if args.as_of is not None else None
    except ValueError:
        parser.error("expected a UTC ISO-8601 cutoff")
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
    mix = None
    if args.mix_evidence is not None:
        if policy_findings or not factory.qa or not factory.qa.mix:
            parser.error("--mix-evidence requires an enabled qa.mix")
        try:
            mix = _read_mix_evidence(args.mix_evidence)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            parser.error("cannot read mix evidence")
    try:
        with closing(_snapshot(args.db)) as connection:
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
            report = explain(
                factory.qa, routing, connection, args.repo, args.ticket, policy_findings,
                as_of=as_of, mix=mix, audit=args.audit,
            )
    except SnapshotError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error):
        parser.error("cannot read SQLite snapshot")
    print(json.dumps(report) if args.format == "json" else _text(report))
    return 1 if report["policy_error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
