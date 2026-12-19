#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, get_args

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from lib.qa_lane_progress import LAUNCH_FAILURE_PHASE, Milestone
from lib.qa_setup_readout import Evidence, Launch, SUPPORTED_RUNNERS, load_evidence, readout

ReaderKind = Literal["pause", "usage", "progress"]
ReaderStatus = Literal["available", "unavailable", "unknown"]
OwnerRole = Literal["host-operator", "product-owner", "none"]

READER_KINDS: tuple[ReaderKind, ...] = get_args(ReaderKind)
READER_STATUSES: tuple[ReaderStatus, ...] = get_args(ReaderStatus)
_READER_PRIORITY: Mapping[ReaderStatus, int] = {"available": 0, "unknown": 1, "unavailable": 2}
_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {"configured", "bindings", "runs", "persisted", "limits", "launches", "reports", "complete_from"}
)
_SAFE_REPO = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_TIME_FIELDS_BY_SECTION: Mapping[str, tuple[str, ...]] = {
    "runs": ("at",),
    "persisted": ("observed_at", "paused_until", "backoff_until"),
    "limits": ("at", "reset_at"),
    "launches": ("at",),
    "reports": ("at",),
    "readers": ("at",),
}

_ACTIONS: Mapping[str, tuple[OwnerRole, str]] = {
    "restore-unavailable-reader": (
        "host-operator",
        "Restore or verify the unavailable observation reader before treating this runner as healthy or launching again.",
    ),
    "escalate-accepted-stall": (
        "host-operator",
        "Escalate separately from setup refusals: the lane was accepted on the right binding without settling; "
        "inspect observer and startup milestones with scripts/qa_stage_watch.py.",
    ),
    "attended-workspace-trust": (
        "host-operator",
        "Authorized host operator inspects the matching machine, QA OS user, repo/base checkout, and selected Claude "
        "profile, then manually accepts folder-specific trust only; stop if any binding is ambiguous.",
    ),
    "map-qa-environment": (
        "host-operator",
        "Map qa.claude_cloud.environment in mode-0600 qa-cloud.env (ORCH_QA_CLAUDE_ENVIRONMENTS) and restart the QA worker.",
    ),
    "restore-base-branch": (
        "host-operator",
        "Restore the project's base branch on origin before retrying QA.",
    ),
    "wait-reset-or-owner-spending": (
        "product-owner",
        "Monthly usage refusal with a confirmed provider reset: wait for the confirmed reset or make an owner spending "
        "decision; do not probe.",
    ),
    "owner-spending-decision": (
        "product-owner",
        "Monthly usage refusal without a confirmed reset: escalate to the product owner for a spending decision; "
        "an expired worker retry does not prove usable balance.",
    ),
    "wait-confirmed-reset": (
        "host-operator",
        "Wait for the confirmed provider reset (distinct from the 5-minute worker retry); escalate to the product "
        "owner only if waiting is unacceptable.",
    ),
    "verify-usage-reset-or-spending": (
        "product-owner",
        "Usage refusal without a confirmed provider reset: verify trusted usage telemetry on the host or make an owner "
        "spending decision; do not probe or treat an expired worker retry as cleared.",
    ),
    "check-shared-pause": (
        "host-operator",
        "Runner-wide shared pause is active across projects; inspect the untagged failure or wait for expiry without "
        "spending another attempt.",
    ),
    "collect-missing-evidence": (
        "host-operator",
        "Evidence at cutoff is missing, overwritten, or later-only; collect a frozen snapshot covering the cutoff "
        "before acting.",
    ),
    "await-natural-run": (
        "host-operator",
        "Runner appears eligible without a settled proof on the current binding; wait for a naturally accepted run "
        "with boot, scenario evidence, and settlement before declaring recovery.",
    ),
    "none": (
        "none",
        "End-to-end recovery verified on the current binding (accepted, boot, scenario evidence, and settlement).",
    ),
}


@dataclass(frozen=True)
class ReaderObservation:
    at: float
    runner: str
    reader: ReaderKind
    status: ReaderStatus


def _reject_constant(_value: str) -> None:
    raise ValueError("non-finite number")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_cutoff(value: str) -> float:
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("expected a UTC ISO-8601 cutoff") from exc
    if dt.utcoffset() != timedelta(0):
        raise ValueError("expected a UTC ISO-8601 cutoff")
    return dt.astimezone(timezone.utc).timestamp()


def _parse_time_value(value: object) -> float:
    if type(value) in (int, float) and value == value and value not in (float("inf"), float("-inf")):
        return float(value)
    if isinstance(value, str):
        return _parse_cutoff(value)
    raise ValueError("invalid timestamp")


def _normalize_times(raw: Mapping[str, object]) -> dict[str, object]:
    normalized = dict(raw)
    if "complete_from" in normalized and normalized["complete_from"] is not None:
        normalized["complete_from"] = _parse_time_value(normalized["complete_from"])
    for section, keys in _TIME_FIELDS_BY_SECTION.items():
        if section not in normalized:
            continue
        items = normalized[section]
        if not isinstance(items, list):
            raise ValueError("expected array")
        updated = []
        for item in items:
            if not isinstance(item, Mapping):
                raise ValueError("expected object")
            row = dict(item)
            for key in keys:
                if key in row and row[key] is not None:
                    row[key] = _parse_time_value(row[key])
            updated.append(row)
        normalized[section] = updated
    return normalized


def _parse_readers(raw: object) -> tuple[ReaderObservation, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("readers must be an array")
    observations: list[ReaderObservation] = []
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != {"at", "runner", "reader", "status"}:
            raise ValueError("invalid reader observation")
        at = _parse_time_value(item["at"])
        runner = item["runner"]
        reader = item["reader"]
        status = item["status"]
        if not isinstance(runner, str) or runner not in SUPPORTED_RUNNERS:
            raise ValueError("unsupported runner")
        if not isinstance(reader, str) or reader not in READER_KINDS:
            raise ValueError("unsupported reader")
        if not isinstance(status, str) or status not in READER_STATUSES:
            raise ValueError("unsupported reader status")
        observations.append(ReaderObservation(at=at, runner=runner, reader=reader, status=status))
    return tuple(observations)


def load_fixture(path: Path) -> tuple[Evidence, tuple[ReaderObservation, ...]]:
    resolved = path.resolve(strict=True)
    if not resolved.is_file():
        raise ValueError("fixture is not a regular file")
    data = json.loads(resolved.read_bytes(), parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    if not isinstance(data, Mapping) or not set(data) <= (_EVIDENCE_KEYS | {"readers"}):
        raise ValueError("fixture has unknown fields")
    normalized = _normalize_times(data)
    readers = _parse_readers(normalized.pop("readers", None))
    return load_evidence(normalized), readers


def _validate_project(project: str) -> str:
    if not _SAFE_REPO.fullmatch(project) or ".." in project:
        raise ValueError("invalid project")
    return project.lower()


def _reader_states_at(
    readers: Sequence[ReaderObservation], runner: str, cutoff: float,
) -> dict[ReaderKind, ReaderStatus]:
    states: dict[ReaderKind, ReaderStatus] = {kind: "unknown" for kind in READER_KINDS}
    for kind in READER_KINDS:
        seen = [obs for obs in readers if obs.runner == runner and obs.reader == kind and obs.at <= cutoff]
        if not seen:
            continue
        latest_at = max(obs.at for obs in seen)
        at_latest = [obs.status for obs in seen if obs.at == latest_at]
        states[kind] = max(at_latest, key=lambda status: _READER_PRIORITY[status])
    return states


def _has_history_at_cutoff(
    evidence: Evidence, repo: str, runner: str, cutoff: float, pause: Mapping[str, object],
) -> bool:
    if evidence.complete_from is not None and evidence.complete_from <= cutoff:
        return True
    if pause["source"] == "persisted" and pause["unknown"] is None:
        return True
    if any(run.repo.lower() == repo and run.runner == runner and run.at <= cutoff for run in evidence.runs):
        return True
    if any(
        row.runner == runner and row.observed_at <= cutoff
        and (row.repo.lower() == repo or row.backoff_until is not None)
        for row in evidence.persisted
    ):
        return True
    if any(limit.runner == runner and limit.at <= cutoff for limit in evidence.limits):
        return True
    if any(launch.repo.lower() == repo and launch.runner == runner and launch.at <= cutoff for launch in evidence.launches):
        return True
    if any(report.repo.lower() == repo and report.runner == runner and report.at <= cutoff for report in evidence.reports):
        return True
    return False


def _is_pre_submission_refusal(launch: Launch) -> bool:
    return launch.failure is not None and LAUNCH_FAILURE_PHASE[launch.failure] == "pre-invocation"


def _is_accepted(launch: Launch) -> bool:
    return launch.failure is None and launch.reached is not None and launch.reached >= Milestone.RUNNER_ACCEPTED


def _action(code: str) -> dict[str, str]:
    owner, guidance = _ACTIONS[code]
    return {"code": code, "owner": owner, "guidance": guidance}


def _refusal_summary(
    pause: Mapping[str, object],
    limit: Mapping[str, object],
    service: Mapping[str, object],
    *,
    has_history: bool,
    unavailable_readers: Sequence[str],
    cutoff: float,
) -> dict[str, object]:
    launch_refusal = service["refused_before_submission"]
    limit_refusal = limit["kind"]
    pause_cause = pause["cause"]
    categories: list[str] = []
    for candidate in (
        launch_refusal,
        None if limit_refusal == "none" else limit_refusal,
        None if pause_cause in (None, "unknown") else pause_cause,
    ):
        if isinstance(candidate, str) and candidate not in categories:
            categories.append(candidate)

    limit_active = limit["capped"] == "yes" or (
        isinstance(limit["retry_at"], (int, float)) and limit["retry_at"] > cutoff
    )
    if categories:
        if isinstance(launch_refusal, str) and service["refusal_open"]:
            category = launch_refusal
        elif limit_refusal != "none" and (limit_active or launch_refusal is None):
            category = str(limit_refusal)
        else:
            category = categories[0]
    elif pause_cause == "unknown" or unavailable_readers or not has_history or pause["scope"] == "unknown":
        category = "unknown"
    else:
        category = "none"

    return {
        "category": category,
        "categories": categories,
        "launch_refusal": launch_refusal,
        "limit_refusal": limit_refusal,
        "pause_cause": pause_cause,
    }


def _next_retry(
    pause: Mapping[str, object],
    limit: Mapping[str, object],
    service: Mapping[str, object],
    *,
    unavailable_readers: Sequence[str],
    cutoff: float,
) -> dict[str, object]:
    project_raw = pause["project_until"]
    shared_raw = pause["shared_until"]
    retry_raw = limit["retry_at"]
    reset_raw = limit["reset_at"]

    project_until = _utc(project_raw) if isinstance(project_raw, (int, float)) and project_raw > cutoff else None
    shared_until = _utc(shared_raw) if isinstance(shared_raw, (int, float)) and shared_raw > cutoff else None
    worker_retry_at = _utc(retry_raw) if isinstance(retry_raw, (int, float)) else None
    if isinstance(retry_raw, (int, float)):
        worker_retry_state = "active" if retry_raw > cutoff else "expired"
    else:
        worker_retry_state = "none"

    if isinstance(reset_raw, (int, float)):
        provider_reset_at: str | None = _utc(reset_raw)
    else:
        provider_reset_at = reset_raw if isinstance(reset_raw, str) else None

    active_times = [
        value
        for value in (project_raw, shared_raw, retry_raw, reset_raw if isinstance(reset_raw, (int, float)) else None)
        if isinstance(value, (int, float)) and value > cutoff
    ]
    if unavailable_readers or service["eligible"] == "unknown":
        earliest: str = "unknown"
    elif active_times:
        earliest = _utc(max(active_times))
    elif service["eligible"] == "yes":
        earliest = "now"
    else:
        earliest = "unknown"

    return {
        "earliest_eligible_at": earliest,
        "project_pause_until": project_until,
        "shared_pause_until": shared_until,
        "worker_retry_at": worker_retry_at,
        "worker_retry_state": worker_retry_state,
        "provider_reset_at": provider_reset_at,
        "provider_reset_window": limit["reset_window"],
    }


def _recovery_checks(
    launches: Sequence[Launch],
    current_binding: str | None,
    *,
    after_time: float | None,
    service: Mapping[str, object],
) -> tuple[dict[str, bool], bool, bool]:
    scoped = [launch for launch in launches if after_time is None or launch.at > after_time]
    refusals = [launch for launch in scoped if _is_pre_submission_refusal(launch)]
    last_refusal_at = max((launch.at for launch in refusals), default=None)
    accepted = [
        launch for launch in scoped
        if _is_accepted(launch) and (last_refusal_at is None or launch.at > last_refusal_at)
    ]
    right_binding = [
        launch for launch in accepted if current_binding is not None and launch.binding == current_binding
    ]
    latest = right_binding[-1] if right_binding else None
    boot = latest is not None and latest.reached is not None and latest.reached >= Milestone.BOOT_STARTED
    scenario_evidence = latest is not None and latest.reached is not None and latest.reached >= Milestone.BUNDLE
    run_settled = scenario_evidence and latest is not None and latest.outcome in ("pass", "fail")
    settlement = (
        run_settled
        and not service["refusal_open"]
        and service["eligible"] == "yes"
        and service["reports_without_receipt"] == 0
    )
    checks = {
        "accepted_on_right_binding": latest is not None,
        "boot": boot,
        "scenario_evidence": scenario_evidence,
        "settlement": settlement,
    }
    return checks, latest is not None and not run_settled, bool(refusals)


def _select_next_action(
    *,
    unavailable_readers: Sequence[str],
    recovery_status: str,
    refusal: Mapping[str, object],
    pause: Mapping[str, object],
    limit: Mapping[str, object],
    service: Mapping[str, object],
    evidence_quality: Mapping[str, object],
    next_retry: Mapping[str, object],
) -> dict[str, str]:
    if unavailable_readers:
        return _action("restore-unavailable-reader")
    if recovery_status == "accepted-stall":
        return _action("escalate-accepted-stall")
    category = refusal["category"]
    if category == "workspace-refused" and (service["refusal_open"] or pause["cause"] == "workspace-refused"):
        return _action("attended-workspace-trust")
    if category == "environment-unmapped":
        return _action("map-qa-environment")
    if category == "base-missing":
        return _action("restore-base-branch")
    if category == "monthly-usage":
        if limit["capped"] == "yes" and limit["reset_at"] not in (None, "unknown"):
            return _action("wait-reset-or-owner-spending")
        return _action("owner-spending-decision")
    if category in ("rate-limit", "unclassified") and (
        limit["capped"] in ("yes", "unknown") or next_retry["worker_retry_state"] == "active"
    ):
        if limit["capped"] == "yes" and limit["reset_at"] not in (None, "unknown"):
            return _action("wait-confirmed-reset")
        return _action("verify-usage-reset-or-spending")
    if pause["scope"] in ("shared", "both"):
        return _action("check-shared-pause")
    if evidence_quality["status"] == "unknown" or service["eligible"] == "unknown":
        return _action("collect-missing-evidence")
    if recovery_status == "recovered":
        return _action("none")
    return _action("await-natural-run")


def diagnose_project(
    evidence: Evidence,
    readers: Sequence[ReaderObservation],
    project: str,
    cutoff: float,
) -> dict[str, object]:
    repo = _validate_project(project)
    base = readout(evidence, repo, cutoff)
    route = list(base["runners"].keys())
    runners_out: dict[str, dict[str, object]] = {}

    for position, runner in enumerate(route, 1):
        entry = base["runners"][runner]
        pause = dict(entry["pause"])
        limit = dict(entry["limit"])
        service = dict(entry["service"])

        reader_states = _reader_states_at(readers, runner, cutoff)
        unavailable = sorted(kind for kind, status in reader_states.items() if status == "unavailable")
        has_history = _has_history_at_cutoff(evidence, repo, runner, cutoff, pause)

        if reader_states["pause"] == "unavailable" and pause["scope"] == "none":
            pause["scope"] = "unknown"
        if reader_states["usage"] == "unavailable":
            if limit["capped"] is None:
                limit["capped"] = "unknown"
            if limit["reset_at"] is None:
                limit["reset_at"] = "unknown"
            if limit["reset_window"] is None:
                limit["reset_window"] = "unknown"
            if limit["account"] is None:
                limit["account"] = "unknown"
        if (unavailable or not has_history) and service["eligible"] == "yes":
            service["eligible"] = "unknown"

        refusal = _refusal_summary(
            pause, limit, service, has_history=has_history, unavailable_readers=unavailable, cutoff=cutoff,
        )

        if reader_states["usage"] == "unavailable":
            limit_trust = "unavailable"
        elif limit["kind"] == "none":
            limit_trust = "none" if (reader_states["usage"] == "available" or has_history) else "unknown"
        elif limit["reset_at"] != "unknown" or limit["capped"] == "yes":
            limit_trust = "provider-usage"
        else:
            limit_trust = "error-text"

        if unavailable:
            quality_status = "unavailable"
        elif not has_history or pause["scope"] == "unknown":
            quality_status = "unknown"
        elif (
            limit_trust == "error-text"
            or pause["cause"] == "unknown"
            or (
                service["binding"] in ("changed", "unknown")
                and (service["accepted"] or service["refused_before_submission"] is not None)
            )
            or service["reports_without_receipt"] != 0
            or any(status == "unknown" for status in reader_states.values())
        ):
            quality_status = "partial"
        else:
            quality_status = "complete"

        evidence_quality = {
            "status": quality_status,
            "history": "present" if has_history else "missing-or-later-only",
            "pause_source": pause["source"],
            "pause_unknown": pause["unknown"],
            "limit_trust": limit_trust,
            "binding": service["binding"],
            "readers": dict(reader_states),
            "unavailable_readers": unavailable,
            "reports_without_receipt": service["reports_without_receipt"],
        }

        scope = {
            "pause": pause["scope"],
            "cause": pause["cause"],
            "account": limit["account"],
        }
        next_retry = _next_retry(pause, limit, service, unavailable_readers=unavailable, cutoff=cutoff)

        runner_launches = sorted(
            (
                launch for launch in evidence.launches
                if launch.repo.lower() == repo and launch.runner == runner and launch.at <= cutoff
            ),
            key=lambda launch: launch.at,
        )
        current_binding = dict(evidence.bindings).get((repo, runner))
        checks, accepted_stall, _had_refusal = _recovery_checks(
            runner_launches, current_binding, after_time=None, service=service,
        )
        escalation: str | None = None
        if unavailable:
            recovery_status = "unavailable"
        elif all(checks.values()):
            recovery_status = "recovered"
        elif accepted_stall:
            recovery_status = "accepted-stall"
            escalation = "escalate-accepted-stall"
        elif service["proved"] == "recorded-only":
            recovery_status = "recorded-only"
        elif not has_history or (refusal["category"] == "unknown" and service["proved"] == "no"):
            recovery_status = "unknown"
        elif (
            service["refusal_open"]
            or pause["scope"] in ("project", "shared", "both")
            or limit["kind"] != "none"
            or refusal["category"] not in ("none", "unknown")
        ):
            recovery_status = "unrecovered"
        else:
            recovery_status = "unknown"

        recovery = {
            "status": recovery_status,
            "proved": service["proved"],
            "proved_at": _utc(service["proved_at"]) if isinstance(service["proved_at"], (int, float)) else None,
            "checks": checks,
            "escalation": escalation,
        }
        next_action = _select_next_action(
            unavailable_readers=unavailable,
            recovery_status=recovery_status,
            refusal=refusal,
            pause=pause,
            limit=limit,
            service=service,
            evidence_quality=evidence_quality,
            next_retry=next_retry,
        )

        runners_out[runner] = {
            "position": position,
            "role": "primary" if position == 1 else "fallback",
            "refusal": refusal,
            "evidence_quality": evidence_quality,
            "scope": scope,
            "next_retry": next_retry,
            "recovery": recovery,
            "next_action": next_action,
            "pause": pause,
            "limit": limit,
            "service": service,
        }

    return {
        "as_of": _utc(cutoff),
        "route_status": "configured" if route else "unknown",
        "route": route,
        "runners": runners_out,
    }


def compare_recovery(
    before_evidence: Evidence,
    before_readers: Sequence[ReaderObservation],
    before_cutoff: float,
    after_evidence: Evidence,
    after_readers: Sequence[ReaderObservation],
    after_cutoff: float,
    project: str,
) -> dict[str, object]:
    if after_cutoff <= before_cutoff:
        raise ValueError("after cutoff must be strictly later than before cutoff")
    repo = _validate_project(project)
    before = diagnose_project(before_evidence, before_readers, project, before_cutoff)
    after = diagnose_project(after_evidence, after_readers, project, after_cutoff)

    checklist: dict[str, dict[str, object]] = {}
    after_runners = after["runners"]
    assert isinstance(after_runners, dict)
    for runner, after_runner in after_runners.items():
        launches = sorted(
            (
                launch for launch in after_evidence.launches
                if launch.repo.lower() == repo and launch.runner == runner and launch.at <= after_cutoff
            ),
            key=lambda launch: launch.at,
        )
        current_binding = dict(after_evidence.bindings).get((repo, runner))
        checks, accepted_stall, had_later_refusal = _recovery_checks(
            launches, current_binding, after_time=before_cutoff, service=after_runner["service"],
        )
        unavailable = after_runner["evidence_quality"]["unavailable_readers"]
        if unavailable:
            status = "reader-unavailable"
            declared_recovered = False
            escalation: str | None = "restore-unavailable-reader"
            next_action = _action("restore-unavailable-reader")
        elif all(checks.values()):
            status = "recovered"
            declared_recovered = True
            escalation = None
            next_action = _action("none")
        elif accepted_stall:
            status = "accepted-stall"
            declared_recovered = False
            escalation = "escalate-accepted-stall"
            next_action = _action("escalate-accepted-stall")
        elif had_later_refusal or after_runner["service"]["refusal_open"]:
            status = "still-refused"
            declared_recovered = False
            escalation = None
            next_action = after_runner["next_action"]
        else:
            status = "unverified"
            declared_recovered = False
            escalation = None
            next_action = after_runner["next_action"]

        checklist[runner] = {
            "status": status,
            "declared_recovered": declared_recovered,
            "checks": checks,
            "missing": [name for name, ok in checks.items() if not ok],
            "escalation": escalation,
            "next_action": next_action,
        }

    return {
        "before_as_of": _utc(before_cutoff),
        "after_as_of": _utc(after_cutoff),
        "route_changed": before["route"] != after["route"],
        "before": before,
        "after": after,
        "checklist": checklist,
    }


def _render_single_text(report: Mapping[str, object]) -> str:
    route = report["route"]
    assert isinstance(route, list)
    lines = [
        f"QA setup readout (read-only) as of {report['as_of']}",
        f"Ordered route ({report['route_status']}): {', '.join(route) if route else 'unknown'}",
    ]
    runners = report["runners"]
    assert isinstance(runners, Mapping)
    for runner, item in runners.items():
        refusal = item["refusal"]
        quality = item["evidence_quality"]
        scope = item["scope"]
        retry = item["next_retry"]
        recovery = item["recovery"]
        action = item["next_action"]
        service = item["service"]
        unavailable = ", ".join(quality["unavailable_readers"]) or "none"
        lines.extend(
            [
                f"{item['position']}. {runner} ({item['role']})",
                f"   refusal: {refusal['category']} | scope: pause={scope['pause']} (cause={scope['cause'] or 'none'}), account={scope['account'] or 'none'}",
                f"   evidence quality: {quality['status']} (history={quality['history']}, pause_source={quality['pause_source']}, limit_trust={quality['limit_trust']}, binding={quality['binding']}, unavailable_readers={unavailable})",
                f"   next retry: earliest={retry['earliest_eligible_at']} | worker_retry={retry['worker_retry_at'] or 'none'} ({retry['worker_retry_state']}) | provider_reset={retry['provider_reset_at'] or 'none'} ({retry['provider_reset_window'] or 'none'})",
                f"   known recovery: {recovery['status']} | eligible={service['eligible']} | proved={recovery['proved']} | escalation={recovery['escalation'] or 'none'}",
                f"   next action [{action['owner']}]: {action['code']} — {action['guidance']}",
            ]
        )
    return "\n".join(lines)


def _render_compare_text(report: Mapping[str, object]) -> str:
    after = report["after"]
    assert isinstance(after, Mapping)
    lines = [
        f"QA recovery checklist (read-only) before={report['before_as_of']} -> after={report['after_as_of']} (route_changed={report['route_changed']})",
        "",
        "After snapshot:",
        _render_single_text(after),
        "",
        "Recovery checklist:",
    ]
    checklist = report["checklist"]
    assert isinstance(checklist, Mapping)
    for runner, item in checklist.items():
        checks = item["checks"]
        flags = ", ".join(f"{name}={'ok' if ok else 'missing'}" for name, ok in checks.items())
        action = item["next_action"]
        lines.extend(
            [
                f"- {runner}: {item['status']} (declared_recovered={item['declared_recovered']}) | {flags}",
                f"  escalation: {item['escalation'] or 'none'} | next action [{action['owner']}]: {action['code']} — {action['guidance']}",
            ]
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only QA setup readiness readout and offline before/after recovery checklist."
    )
    parser.add_argument("--evidence", type=Path, required=True, help="Redacted JSON observation fixture.")
    parser.add_argument("--project", "--repo", dest="project", required=True, help="Repository slug (owner/repo).")
    parser.add_argument("--as-of", "--cutoff", dest="as_of", required=True, help="UTC ISO-8601 observation cutoff.")
    parser.add_argument(
        "--after-evidence", type=Path, help="Optional redacted JSON observation fixture for recovery verification.",
    )
    parser.add_argument(
        "--after-as-of", "--after-cutoff", dest="after_as_of", help="UTC ISO-8601 cutoff for --after-evidence.",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)

    if (args.after_evidence is None) != (args.after_as_of is None):
        parser.error("--after-evidence and --after-as-of must be provided together")
    try:
        _validate_project(args.project)
    except ValueError:
        parser.error("invalid project")
    try:
        cutoff = _parse_cutoff(args.as_of)
    except ValueError:
        parser.error("expected a UTC ISO-8601 cutoff")
    after_cutoff: float | None = None
    if args.after_as_of is not None:
        try:
            after_cutoff = _parse_cutoff(args.after_as_of)
        except ValueError:
            parser.error("expected a UTC ISO-8601 after cutoff")
        if after_cutoff <= cutoff:
            parser.error("after cutoff must be strictly later than cutoff")

    try:
        evidence, readers = load_fixture(args.evidence)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        parser.error("cannot read redacted evidence fixture")

    if args.after_evidence is not None:
        assert after_cutoff is not None
        try:
            after_evidence, after_readers = load_fixture(args.after_evidence)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            parser.error("cannot read after evidence fixture")
        report = compare_recovery(
            evidence, readers, cutoff, after_evidence, after_readers, after_cutoff, args.project,
        )
        print(json.dumps(report) if args.format == "json" else _render_compare_text(report))
        return 0

    report = diagnose_project(evidence, readers, args.project, cutoff)
    print(json.dumps(report) if args.format == "json" else _render_single_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
