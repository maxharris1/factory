"""Compare verified delivery and complete cost by assigned route and actual executed path (#5325, R08).

Joins the attempt projection (`eval_route_trace`), independent work units (`eval_route_units`),
post-ship observation (`post_ship`), and quality evidence (`eval_quality`) for a fixed offline
cohort. Never declares causality from historical traffic and never mutates live routing.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from lib import (
    epoch,
    eval_corpus,
    eval_quality,
    eval_report,
    eval_route_trace,
    eval_route_units,
    job_detail,
    post_ship,
    pricing as pricing_lib,
    report_measures,
    types,
)
from lib.eval_report import NoRatio, percentile
from lib.experiment_spec import ALLOCATION_UNITS, AllocationUnit
from lib.followups import split_parent
from lib.post_ship import UNKNOWN
from lib.telemetry import owner_job

DEFAULT_MATURITY_SECONDS = post_ship.OBSERVED_SECONDS
VALID_RISKS = frozenset({"low", "medium", "high"})
INTERPRETATION = (
    "offline historical route outcome comparison; observed differences are not causal "
    "and never change live routing"
)

RateStatus = Literal["measured", "estimated", "unavailable"]
DeliveryStatus = Literal["verified", "escaped", "lost", "pending", "immature", "unadjudicated"]
FirstApprovalBucket = Literal["with-followup", "without-followup", "not-first-approved", "pending", "unadjudicated"]
EscapeStatus = Literal[
    "clean",
    "reversion",
    "verified-regression",
    "immature-escape",
    "pending",
    "immature",
    "unadjudicated",
    "not-shipped",
]

_FOLLOWUP_ACTIVE_STATUSES = frozenset({"filed", "commented", "auto_closed"})
_CLEAN_POST_SHIP = frozenset({"clean-shipped", "overruled-false-positive"})
_UNKNOWN_POST_SHIP = frozenset({"immature", "missing", "undated"})
_ALL_POST_SHIP = eval_corpus.POSITIVE_SOURCES | _CLEAN_POST_SHIP | _UNKNOWN_POST_SHIP
_REPAIR_KINDS = frozenset({"repair", "followup", "follow-up"})
_SPLIT_PARENT_KINDS = frozenset({"split-parent", "split_parent"})
_APPROVE_VALUES = frozenset({"approve", "approved"})
_REVISE_VALUES = frozenset({"revise", "revised", "block", "blocked", "changes_requested", "reject", "rejected"})
_ROUTE_ROW_KEYS = (
    "project",
    "work_key",
    "initiative_id",
    "parent_id",
    "repair_of",
    "parent_unresolved",
    "unsettled_split",
    "work_kind",
    "event_id",
    "attempt_id",
    "attempt",
    "role",
    "at",
    "assigned_route",
    "assigned_arm",
    "executed_route",
    "fallback",
    "executed",
    "status",
    "cost_usd",
    "tokens",
    "tokens_in",
    "tokens_cached",
    "tokens_out",
    "active_seconds",
    "queue_seconds",
)


class EvalRouteOutcomesError(ValueError):
    """Raised when route-outcome inputs violate schema or invariants."""


@dataclass(frozen=True)
class EvidenceRate:
    numerator: int
    denominator: int
    pending: int = 0
    unadjudicated: int = 0
    status: RateStatus = "unavailable"
    value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DurationSummary:
    measured: int
    missing_telemetry: int
    pending: int
    unadjudicated: int
    p50_seconds: float | None
    p90_seconds: float | None
    total_seconds: float | None
    known_seconds: float
    status: RateStatus

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CostSummary:
    distinct_attempts: int
    repair_attempts: int
    retries: int
    repairs: int
    missing_execution_attempts: int
    unknown_price_attempts: int
    cost_usd_missing: int
    tokens_missing: int
    active_seconds_missing: int
    cost_complete: bool
    tokens_complete: bool
    active_complete: bool
    known_cost_usd: float
    total_cost_usd: float | None
    known_tokens: int
    total_tokens: int | None
    cost_per_verified_delivery_usd: float | None
    cost_per_verified_delivery_status: RateStatus
    tokens_per_verified_delivery: float | None
    tokens_per_verified_delivery_status: RateStatus
    cost_estimated_attempts: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HumanDecisionSummary:
    human_decisions: int
    units_with_human_decision: int
    denominator: int
    pending: int
    unadjudicated: int
    per_unit: float | None
    unit_share: float | None
    bot_answers: int
    wakes: int
    repeated_wakes: int
    status: RateStatus

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OutcomeSummary:
    effective_units: int
    counts: eval_route_units.UnitCounts
    fallback_units: int
    verified_deliveries: int
    immature_units: int
    unadjudicated_units: int
    verified_deliveries_per_assigned_unit: EvidenceRate
    verified_deliveries_per_adjudicated_unit: EvidenceRate
    first_approvals_total: int
    first_approval_with_followup: EvidenceRate
    first_approval_without_followup: EvidenceRate
    mature_confirmed_escapes: EvidenceRate
    immature_confirmed_escapes: int
    reversions: int
    verified_regressions: int
    false_blocks: EvidenceRate
    distinct_findings: int
    finding_repeats: int
    human_decisions: HumanDecisionSummary
    wall_time: DurationSummary
    active_time: DurationSummary
    costs: CostSummary

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_units": self.effective_units,
            "counts": self.counts.to_dict(),
            "fallback_units": self.fallback_units,
            "verified_deliveries": self.verified_deliveries,
            "immature_units": self.immature_units,
            "unadjudicated_units": self.unadjudicated_units,
            "verified_deliveries_per_assigned_unit": self.verified_deliveries_per_assigned_unit.to_dict(),
            "verified_deliveries_per_adjudicated_unit": self.verified_deliveries_per_adjudicated_unit.to_dict(),
            "first_approvals_total": self.first_approvals_total,
            "first_approval_with_followup": self.first_approval_with_followup.to_dict(),
            "first_approval_without_followup": self.first_approval_without_followup.to_dict(),
            "mature_confirmed_escapes": self.mature_confirmed_escapes.to_dict(),
            "immature_confirmed_escapes": self.immature_confirmed_escapes,
            "reversions": self.reversions,
            "verified_regressions": self.verified_regressions,
            "false_blocks": self.false_blocks.to_dict(),
            "distinct_findings": self.distinct_findings,
            "finding_repeats": self.finding_repeats,
            "human_decisions": self.human_decisions.to_dict(),
            "wall_time": self.wall_time.to_dict(),
            "active_time": self.active_time.to_dict(),
            "costs": self.costs.to_dict(),
        }


@dataclass(frozen=True)
class UnitOutcome:
    unit_id: str
    project: str
    allocation_key: str
    risk: str
    task_class: str
    assigned: bool
    assigned_route: str | None
    assigned_arm: str | None
    executed: bool
    executed_routes: tuple[str, ...]
    executed_path: str
    fell_back: bool
    status: eval_route_units.UnitStatus
    work_keys: tuple[str, ...]
    distinct_attempts: int
    repair_attempts: int
    retries: int
    repairs: int
    missing_execution_attempts: int
    unknown_price_attempts: int
    delivery_status: DeliveryStatus
    verified_delivery: bool
    first_review_verdict: Literal["approve", "revise", "unknown"]
    first_review_work_key: str | None
    has_filed_followup: bool
    first_approval_bucket: FirstApprovalBucket
    escape_status: EscapeStatus
    mature_confirmed_escape: bool
    false_blocks: int
    adjudicated_findings: int
    unadjudicated_findings: int
    human_decisions: int
    events_observed: bool
    wall_seconds: float | None
    repair_wall_seconds: float | None
    active_seconds: float | None
    known_active_seconds: float
    repair_active_seconds: float | None
    active_seconds_missing: int
    tokens: int | None
    known_tokens: int
    tokens_missing: int
    cost_usd: float | None
    known_cost_usd: float
    cost_usd_missing: int
    cost_estimated_attempts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "executed_routes": list(self.executed_routes),
            "work_keys": list(self.work_keys),
        }


@dataclass(frozen=True)
class SegmentSummary:
    project: str
    risk: str
    task_class: str
    overall: OutcomeSummary
    by_assigned_route: dict[str, OutcomeSummary]
    by_executed_path: dict[str, OutcomeSummary]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "risk": self.risk,
            "task_class": self.task_class,
            "overall": self.overall.to_dict(),
            "by_assigned_route": {k: v.to_dict() for k, v in self.by_assigned_route.items()},
            "by_executed_path": {k: v.to_dict() for k, v in self.by_executed_path.items()},
        }


@dataclass(frozen=True)
class Reconciliation:
    source_rows: int
    duplicate_events_ignored: int
    unique_rows: int
    resolved_rows: int
    unresolved_rows: int
    unresolved_entries: int
    effective_units: int
    source_distinct_attempts: int
    sum_unit_attempts: int
    sum_assigned_route_attempts: int
    sum_executed_path_attempts: int
    sum_segment_attempts: int
    known_cost_usd: float
    sum_assigned_route_cost_usd: float
    sum_executed_path_cost_usd: float
    sum_segment_cost_usd: float
    known_tokens: int
    sum_assigned_route_tokens: int
    sum_executed_path_tokens: int
    sum_segment_tokens: int
    known_active_seconds: float
    sum_assigned_route_active_seconds: float
    sum_executed_path_active_seconds: float
    sum_segment_active_seconds: float
    findings_submitted: int
    findings_distinct: int
    findings_unmatched: int
    events_submitted: int
    events_unmatched: int
    post_ship_submitted: int
    post_ship_unmatched: int
    reconciled: bool
    discrepancies: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "discrepancies": list(self.discrepancies)}


@dataclass(frozen=True)
class RouteOutcomesReport:
    allocation_unit: AllocationUnit
    since: str | None
    until: str | None
    cutoff: str | None
    maturity_seconds: int
    interpretation: str
    overall: OutcomeSummary
    by_assigned_route: dict[str, OutcomeSummary]
    by_executed_path: dict[str, OutcomeSummary]
    by_segment: dict[str, SegmentSummary]
    units: tuple[UnitOutcome, ...]
    unresolved: tuple[eval_route_units.UnresolvedRow, ...]
    reconciliation: Reconciliation

    def to_dict(self) -> dict[str, Any]:
        return {
            "allocation_unit": self.allocation_unit,
            "since": self.since,
            "until": self.until,
            "cutoff": self.cutoff,
            "maturity_seconds": self.maturity_seconds,
            "interpretation": self.interpretation,
            "overall": self.overall.to_dict(),
            "by_assigned_route": {k: v.to_dict() for k, v in self.by_assigned_route.items()},
            "by_executed_path": {k: v.to_dict() for k, v in self.by_executed_path.items()},
            "by_segment": {k: v.to_dict() for k, v in self.by_segment.items()},
            "units": [unit.to_dict() for unit in self.units],
            "unresolved": [row.to_dict() for row in self.unresolved],
            "reconciliation": self.reconciliation.to_dict(),
        }


@dataclass(frozen=True)
class _ParsedRow:
    event_id: str | None
    project: str | None
    work_key: str | None
    work_kind: str
    repair_of: str | None
    role: str | None
    attempt: int
    attempt_id: str | None
    assigned_route: str | None
    executed_route: str | None
    route_state: str | None
    fallback: bool
    risk: str | None
    task_class: str | None
    started_at: float | None
    finished_at: float | None
    at: float | None
    wall_seconds: float | None
    active_seconds: float | None
    known_active_seconds: float | None
    cost_usd: float | None
    known_cost_usd: float | None
    tokens: int | None
    known_tokens: int | None
    cost_estimated: bool
    unknown_price: bool
    missing_execution: bool
    first_review_verdict: Literal["approve", "revise"] | None
    filed_followup: bool
    post_ship_source: str | None
    shipped_at: float | None
    observed_seconds: float | None
    mature_flag: bool | None
    events_observed: bool
    route_payload: tuple[tuple[str, Any], ...]


@dataclass(frozen=True)
class _PostShipItem:
    source: str
    mature: bool


def _first_present(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _parse_timestamp(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise EvalRouteOutcomesError(f"{field} must be a timestamp or number")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise EvalRouteOutcomesError(f"{field} must be finite")
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            numeric = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError as exc:
                raise EvalRouteOutcomesError(f"invalid {field}: {value!r}") from exc
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        if not math.isfinite(numeric):
            raise EvalRouteOutcomesError(f"{field} must be finite")
        return numeric
    raise EvalRouteOutcomesError(f"{field} must be a timestamp or number")


def _iso_or_none(value: float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _opt_non_negative_float(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise EvalRouteOutcomesError(f"{field} must be a finite non-negative number")
    return float(value)


def _opt_non_negative_int(value: object, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EvalRouteOutcomesError(f"{field} must be a non-negative integer")
    return value


def _opt_flag(value: object, field: str) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise EvalRouteOutcomesError(f"{field} must be a boolean or 0/1")


def _norm_text(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or text.lower() == UNKNOWN:
        return None
    return text


def _norm_project(value: object) -> str | None:
    text = _norm_text(value)
    if text is None:
        return None
    try:
        return types.repo_slug(text).lower()
    except ValueError:
        return None


def _norm_risk(value: object) -> str | None:
    text = _norm_text(value)
    if text is None:
        return None
    lower = text.lower()
    return lower if lower in VALID_RISKS else None


def _norm_task_class(value: object) -> str | None:
    text = _norm_text(value)
    return text.lower() if text is not None else None


def _norm_verdict(value: object) -> Literal["approve", "revise"] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "approve" if value else "revise"
    if not isinstance(value, str):
        raise EvalRouteOutcomesError(f"invalid verdict: {value!r}")
    lower = value.strip().lower()
    if not lower or lower == UNKNOWN:
        return None
    if lower in _APPROVE_VALUES:
        return "approve"
    if lower in _REVISE_VALUES:
        return "revise"
    raise EvalRouteOutcomesError(f"unknown review verdict: {value!r}")


def _route_label(spec: object) -> str | None:
    if isinstance(spec, str):
        return _norm_text(spec)
    if isinstance(spec, Mapping):
        harness = _norm_text(spec.get("harness"))
        if harness is None:
            return None
        model = _norm_text(spec.get("model"))
        return f"{harness}/{model}" if model else harness
    return None


def _invalid_execution_route(row: Mapping[str, Any]) -> bool:
    """A present canonical route, null included, must be a real route string."""
    if "executed_route" not in row:
        return False
    value = row["executed_route"]
    return not isinstance(value, str) or _norm_text(value) is None


def _alias_label(row: Mapping[str, Any]) -> str | None:
    alias = row.get("executed")
    return None if isinstance(alias, bool) else _route_label(alias)


def _execution_labels(row: Mapping[str, Any]) -> set[str | None]:
    if _invalid_execution_route(row):
        return {None}
    return {
        _route_label(row[key])
        for key in ("executed_route", "executed")
        if row.get(key) is not None and not (key == "executed" and isinstance(row[key], bool))
    }


def _routes_match(assigned: str | None, executed: str | None) -> bool:
    if assigned is None or executed is None:
        return True
    if assigned == executed:
        return True
    return "/" not in assigned and executed.startswith(f"{assigned}/")


def _is_bot_answerer(answerer: object) -> bool:
    text = _norm_text(answerer)
    if text is None:
        return False
    lower = text.lower()
    return (
        lower in {"bot", "orchestrator", "grok-bot", "claude-bot", "codex-bot", "cursor-bot", "gemini-bot"}
        or lower.endswith("[bot]")
        or lower.endswith("-bot")
    )


def _harness_from(row: Mapping[str, Any], executed_route: str | None) -> str | None:
    explicit = _norm_text(row.get("harness"))
    if explicit is not None:
        return explicit.lower()
    executed_obj = row.get("executed")
    if isinstance(executed_obj, Mapping):
        from_obj = _norm_text(executed_obj.get("harness"))
        if from_obj is not None:
            return from_obj.lower()
    if executed_route is not None:
        return executed_route.split("/", 1)[0].lower()
    return None


def _make_rate(numerator: int, denominator: int, *, pending: int = 0, unadjudicated: int = 0) -> EvidenceRate:
    if denominator <= 0:
        return EvidenceRate(numerator, 0, pending, unadjudicated, "unavailable", None)
    status: RateStatus = "estimated" if (pending > 0 or unadjudicated > 0) else "measured"
    return EvidenceRate(numerator, denominator, pending, unadjudicated, status, round(numerator / denominator, 4))


def _pct(values: list[float], pct: float) -> float | None:
    result = percentile(values, pct)
    return None if isinstance(result, NoRatio) else round(float(result), 4)


def _flatten_trace(trace_attempts: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if trace_attempts is None:
        return []
    items = [trace_attempts] if isinstance(trace_attempts, Mapping) else list(trace_attempts)
    flat: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise EvalRouteOutcomesError("trace_attempts entries must be mappings")
        if "attempts" in item and isinstance(item["attempts"], list):
            project = _norm_project(_first_present(item, "project", "repo"))
            for attempt in item["attempts"]:
                if not isinstance(attempt, Mapping):
                    raise EvalRouteOutcomesError("trace attempt must be a mapping")
                merged = dict(attempt)
                if project is not None and "project" not in merged and "repo" not in merged:
                    merged["project"] = project
                flat.append(merged)
        else:
            flat.append(dict(item))
    return flat


def _is_after_cutoff(
    started_at: float | None,
    finished_at: float | None,
    at: float | None,
    cutoff_ts: float | None,
) -> bool:
    if cutoff_ts is None:
        return False
    if started_at is not None:
        return started_at > cutoff_ts
    if finished_at is not None:
        return finished_at > cutoff_ts
    if at is not None:
        return at > cutoff_ts
    return False


def _trace_after_cutoff(entry: Mapping[str, Any], cutoff_ts: float | None) -> bool:
    started_at = _parse_timestamp(_first_present(entry, "started_at", "created_at"), "started_at")
    finished_at = _parse_timestamp(_first_present(entry, "finished_at", "completed_at"), "finished_at")
    if started_at is not None and finished_at is not None and finished_at < started_at:
        raise EvalRouteOutcomesError("finished_at must not be earlier than started_at")
    at = _parse_timestamp(entry.get("at"), "at")
    return _is_after_cutoff(started_at, finished_at, at, cutoff_ts)


def _merge_trace_into_rows(
    raw_rows: list[Mapping[str, Any]],
    trace_entries: list[dict[str, Any]],
    cutoff_ts: float | None = None,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], set[tuple[str, int]]]]:
    rows = [dict(row) for row in raw_rows]
    index: dict[tuple[str, str, str, int], list[int]] = defaultdict(list)
    known_work: set[tuple[str, str]] = set()
    for idx, row in enumerate(rows):
        proj = _norm_project(_first_present(row, "project", "repo"))
        wk = _norm_text(_first_present(row, "work_key", "ticket_id", "ticket", "work_id"))
        if proj is not None and wk is not None:
            known_work.add((proj, wk))
            role = (_norm_text(row.get("role")) or "").lower()
            attempt = row.get("attempt", 1)
            if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 1:
                index[(proj, wk, role, attempt)].append(idx)

    missing_exec_by_work: dict[tuple[str, str], set[tuple[str, int]]] = defaultdict(set)

    for entry in trace_entries:
        if _trace_after_cutoff(entry, cutoff_ts):
            continue
        proj = _norm_project(_first_present(entry, "project", "repo"))
        wk = _norm_text(_first_present(entry, "work_key", "ticket_id", "ticket"))
        role = (_norm_text(entry.get("role")) or "").lower()
        attempt_val = entry.get("attempt", 1)
        attempt = attempt_val if isinstance(attempt_val, int) and not isinstance(attempt_val, bool) and attempt_val >= 1 else 1
        route_state = (_norm_text(entry.get("route")) or UNKNOWN).lower()
        req_label = _route_label(entry.get("requested"))
        exec_label = _route_label(entry.get("executed"))
        is_fallback = route_state == "fallback"
        is_missing_exec = route_state == "missing-execution"

        if proj is not None and wk is not None and is_missing_exec:
            missing_exec_by_work[(proj, wk)].add((role, attempt))

        matched = index.get((proj or "", wk or "", role, attempt), [])
        if matched:
            for idx in matched:
                row = rows[idx]
                if _first_present(row, "assigned_route", "route") is None and req_label is not None:
                    row["assigned_route"] = req_label
                if row.get("executed_route") is None and exec_label is not None:
                    row["executed_route"] = exec_label
                if route_state in eval_route_trace.ROUTES and row.get("route") is None:
                    row["route"] = route_state
                if is_fallback:
                    row["fallback"] = True
                if is_missing_exec:
                    row["missing_execution"] = True
                if entry.get("retry") is True and row.get("attempt", 1) == 1 and row.get("work_kind") is None:
                    row["work_kind"] = "retry"
        elif proj is not None and wk is not None and not is_missing_exec:
            synth: dict[str, Any] = {
                "project": proj,
                "work_key": wk,
                "role": role or None,
                "attempt": attempt,
                "assigned_route": req_label,
                "executed_route": exec_label,
                "route": route_state if route_state in eval_route_trace.ROUTES else None,
                "fallback": is_fallback,
                "status": "executed" if exec_label is not None else "unknown",
            }
            if entry.get("retry") is True and attempt == 1:
                synth["work_kind"] = "retry"
            for ts_key in ("at", "started_at", "created_at", "finished_at", "completed_at"):
                if entry.get(ts_key) is not None:
                    synth[ts_key] = entry[ts_key]
            rows.append(synth)
        elif proj is not None and wk is not None and is_missing_exec and (proj, wk) not in known_work:
            missing_row: dict[str, Any] = {
                "project": proj,
                "work_key": wk,
                "role": role or None,
                "attempt": attempt,
                "assigned_route": req_label,
                "executed": False,
                "missing_execution": True,
                "status": "unknown",
            }
            for ts_key in ("at", "started_at", "created_at", "finished_at", "completed_at"):
                if entry.get(ts_key) is not None:
                    missing_row[ts_key] = entry[ts_key]
            rows.append(missing_row)
    return rows, missing_exec_by_work


def _resolve_row_cost_and_tokens(
    row: Mapping[str, Any],
    executed_route: str | None,
    active_pricing: Mapping[str, tuple[float, float, float, float]],
) -> tuple[float | None, int | None, int | None, int | None, int | None, bool, bool]:
    tokens_unknown = bool(_opt_flag(row.get("tokens_unknown"), "tokens_unknown"))
    price_unknown = bool(_opt_flag(row.get("price_unknown"), "price_unknown"))
    cost_estimated_in = _opt_flag(row.get("cost_estimated"), "cost_estimated")

    tokens = _opt_non_negative_int(row.get("tokens"), "tokens")
    tokens_in = _opt_non_negative_int(row.get("tokens_in"), "tokens_in")
    tokens_cached = _opt_non_negative_int(row.get("tokens_cached"), "tokens_cached")
    tokens_cache_write = _opt_non_negative_int(row.get("tokens_cache_write"), "tokens_cache_write")
    tokens_out = _opt_non_negative_int(row.get("tokens_out"), "tokens_out")

    if tokens_unknown:
        tokens = tokens_in = tokens_cached = tokens_cache_write = tokens_out = None
    elif tokens is None and (tokens_in is not None or tokens_out is not None):
        tokens = (tokens_in or 0) + (tokens_out or 0)

    raw_cost = _opt_non_negative_float(row.get("cost_usd"), "cost_usd")
    if price_unknown:
        return None, tokens, tokens_in, tokens_cached, tokens_out, False, True
    if raw_cost is not None:
        return raw_cost, tokens, tokens_in, tokens_cached, tokens_out, bool(cost_estimated_in), False

    has_split = tokens_in is not None or tokens_out is not None
    if not tokens_unknown and has_split:
        harness = _harness_from(row, executed_route)
        if harness is not None and harness in active_pricing:
            resolution = pricing_lib.resolve_cost(
                harness,
                None,
                tokens_unknown=0,
                tokens_in=tokens_in or 0,
                tokens_cached=tokens_cached or 0,
                tokens_out=tokens_out or 0,
                tokens_cache_write=tokens_cache_write or 0,
                pricing=active_pricing,
            )
            if resolution.cost_usd is not None:
                return resolution.cost_usd, tokens, tokens_in, tokens_cached, tokens_out, True, False
        return None, tokens, tokens_in, tokens_cached, tokens_out, False, True

    if not tokens_unknown and tokens is not None:
        return None, tokens, tokens_in, tokens_cached, tokens_out, False, True

    return None, tokens, tokens_in, tokens_cached, tokens_out, False, False


def _parse_row(
    raw: eval_route_units.RouteRow | Mapping[str, Any],
    active_pricing: Mapping[str, tuple[float, float, float, float]],
    default_events_observed: bool,
    cutoff_ts: float | None = None,
) -> _ParsedRow:
    if isinstance(raw, eval_route_units.RouteRow):
        data: Mapping[str, Any] = raw.__dict__
    elif isinstance(raw, Mapping):
        data = raw
    else:
        raise EvalRouteOutcomesError("each row must be a RouteRow or mapping")

    assigned_route = _route_label(_first_present(data, "assigned_route", "requested"))
    if assigned_route is None and isinstance(data.get("route"), str):
        raw_route = data["route"].strip().lower()
        if raw_route not in ("assigned", "fallback", "missing-execution", UNKNOWN):
            assigned_route = data["route"].strip()
    invalid_route = _invalid_execution_route(data)
    executed_route = None if invalid_route else _route_label(_first_present(data, "executed_route", "executed"))

    raw_route_state = data.get("route")
    route_state = raw_route_state.strip().lower() if isinstance(raw_route_state, str) else ""
    fallback = (
        bool(_opt_flag(data.get("fallback", False), "fallback")) or route_state == "fallback"
        or len(_execution_labels(data)) > 1
        or (invalid_route and not _routes_match(assigned_route, _alias_label(data)))
    )
    missing_execution = bool(_opt_flag(data.get("missing_execution", False), "missing_execution")) or (
        route_state == "missing-execution"
    )

    started_at = _parse_timestamp(_first_present(data, "started_at", "created_at"), "started_at")
    finished_at = _parse_timestamp(_first_present(data, "finished_at", "completed_at"), "finished_at")
    if started_at is not None and finished_at is not None and finished_at < started_at:
        raise EvalRouteOutcomesError("finished_at must not be earlier than started_at")
    wall_seconds = _opt_non_negative_float(data.get("wall_seconds"), "wall_seconds")
    active_seconds = _opt_non_negative_float(
        _first_present(data, "active_seconds", "elapsed_seconds"), "active_seconds"
    )
    at = _parse_timestamp(data.get("at"), "at")
    if at is None:
        at = started_at if started_at is not None else finished_at

    cost_usd, tokens, tokens_in, tokens_cached, tokens_out, cost_estimated, unknown_price = (
        _resolve_row_cost_and_tokens(data, executed_route, active_pricing)
    )
    known_cost_usd = cost_usd if cost_usd is not None else _opt_non_negative_float(data.get("known_cost_usd"), "known_cost_usd")
    known_tokens = tokens if tokens is not None else _opt_non_negative_int(data.get("known_tokens"), "known_tokens")
    known_active_seconds = (
        active_seconds
        if active_seconds is not None
        else _opt_non_negative_float(data.get("known_active_seconds"), "known_active_seconds")
    )

    post_ship_source_raw = _first_present(data, "post_ship_source")
    post_ship_source: str | None = None
    if post_ship_source_raw is not None:
        if not isinstance(post_ship_source_raw, str):
            raise EvalRouteOutcomesError(f"invalid post_ship_source: {post_ship_source_raw!r}")
        post_ship_source = post_ship_source_raw.strip().lower()
        if post_ship_source not in _ALL_POST_SHIP:
            raise EvalRouteOutcomesError(f"unknown post_ship_source: {post_ship_source_raw!r}")

    shipped_at = _parse_timestamp(data.get("shipped_at"), "shipped_at")
    observed_seconds = _opt_non_negative_float(data.get("observed_seconds"), "observed_seconds")
    mature_flag = _opt_flag(data.get("mature"), "mature")
    filed_followup = bool(_opt_flag(data.get("filed_followup", False), "filed_followup"))
    first_verdict = _norm_verdict(_first_present(data, "first_review_verdict", "first_decision"))
    events_observed = _opt_flag(data.get("events_observed"), "events_observed")
    if events_observed is None:
        events_observed = default_events_observed

    row_status: Any = data.get("status")
    updated_at = _parse_timestamp(_first_present(data, "updated_at", "last_event_at"), "updated_at")
    inferred_finish = (
        finished_at
        if finished_at is not None
        else (started_at + wall_seconds if started_at is not None and wall_seconds is not None else None)
    )
    crossed_cutoff = (
        cutoff_ts is not None
        and started_at is not None
        and started_at <= cutoff_ts
        and (
            (inferred_finish is not None and inferred_finish > cutoff_ts)
            or (finished_at is None and updated_at is not None and updated_at > cutoff_ts)
        )
    )
    if crossed_cutoff:
        finished_at = None
        wall_seconds = None
        active_seconds = None
        known_active_seconds = None
        cost_usd = None
        known_cost_usd = None
        tokens = tokens_in = tokens_cached = tokens_out = None
        known_tokens = None
        cost_estimated = False
        unknown_price = False
        row_status = "running"
        if shipped_at is not None and cutoff_ts is not None and shipped_at > cutoff_ts:
            shipped_at = None
            post_ship_source = None

    work_kind_raw = _first_present(data, "work_kind", "kind", "relation", default="primary")
    work_kind = (_norm_text(work_kind_raw) or "primary").lower()
    attempt_raw = data.get("attempt", 1)
    if isinstance(attempt_raw, bool) or not isinstance(attempt_raw, int) or attempt_raw < 1:
        raise EvalRouteOutcomesError("attempt must be an integer >= 1")

    executed_flag = data.get("executed")
    executed_bool: bool | None = None
    if isinstance(executed_flag, bool):
        executed_bool = executed_flag
    elif missing_execution:
        executed_bool = False

    route_dict: dict[str, Any] = {
        "project": _first_present(data, "project", "repo"),
        "work_key": _first_present(data, "work_key", "ticket_id", "ticket", "work_id"),
        "initiative_id": _first_present(data, "initiative_id", "initiative"),
        "parent_id": _first_present(data, "parent_id", "parent"),
        "repair_of": data.get("repair_of"),
        "parent_unresolved": bool(_opt_flag(data.get("parent_unresolved", False), "parent_unresolved")),
        "unsettled_split": bool(_opt_flag(data.get("unsettled_split", False), "unsettled_split")),
        "work_kind": work_kind,
        "event_id": _first_present(data, "event_id", "id"),
        "attempt_id": _first_present(data, "attempt_id", "job_id"),
        "attempt": attempt_raw,
        "role": data.get("role"),
        "at": at,
        "assigned_route": assigned_route,
        "assigned_arm": _first_present(data, "assigned_arm", "arm"),
        "executed_route": executed_route,
        "fallback": fallback,
        "executed": executed_bool,
        "status": row_status,
        "cost_usd": cost_usd,
        "tokens": tokens,
        "tokens_in": tokens_in,
        "tokens_cached": tokens_cached,
        "tokens_out": tokens_out,
        "active_seconds": active_seconds,
        "queue_seconds": _opt_non_negative_float(data.get("queue_seconds"), "queue_seconds"),
    }

    event_id_text = _norm_text(route_dict["event_id"])
    return _ParsedRow(
        event_id=event_id_text,
        project=_norm_project(route_dict["project"]),
        work_key=_norm_text(route_dict["work_key"]),
        work_kind=work_kind,
        repair_of=_norm_text(route_dict["repair_of"]),
        role=_norm_text(route_dict["role"]),
        attempt=attempt_raw,
        attempt_id=_norm_text(route_dict["attempt_id"]),
        assigned_route=assigned_route,
        executed_route=executed_route,
        route_state=route_state if route_state in eval_route_trace.ROUTES else None,
        fallback=fallback,
        risk=_norm_risk(data.get("risk")),
        task_class=_norm_task_class(_first_present(data, "task_class", "work_type")),
        started_at=started_at,
        finished_at=finished_at,
        at=at,
        wall_seconds=wall_seconds,
        active_seconds=active_seconds,
        known_active_seconds=known_active_seconds,
        cost_usd=cost_usd,
        known_cost_usd=known_cost_usd,
        tokens=tokens,
        known_tokens=known_tokens,
        cost_estimated=cost_estimated,
        unknown_price=unknown_price,
        missing_execution=missing_execution,
        first_review_verdict=first_verdict,
        filed_followup=filed_followup,
        post_ship_source=post_ship_source,
        shipped_at=shipped_at,
        observed_seconds=observed_seconds,
        mature_flag=mature_flag,
        events_observed=events_observed,
        route_payload=tuple((k, route_dict[k]) for k in _ROUTE_ROW_KEYS),
    )


def _deduplicate_parsed(rows: list[_ParsedRow]) -> tuple[list[_ParsedRow], int]:
    by_event_id: dict[str, _ParsedRow] = {}
    anonymous: set[_ParsedRow] = set()
    unique: list[_ParsedRow] = []
    duplicates = 0
    for row in rows:
        if row.event_id is not None:
            existing = by_event_id.get(row.event_id)
            if existing is None:
                by_event_id[row.event_id] = row
                unique.append(row)
            elif existing == row:
                duplicates += 1
            else:
                raise EvalRouteOutcomesError(f"replayed event {row.event_id!r} differs from its first copy")
        elif row in anonymous:
            duplicates += 1
        else:
            anonymous.add(row)
            unique.append(row)
    return unique, duplicates


def _row_to_route_dict(row: _ParsedRow) -> dict[str, Any]:
    payload = dict(row.route_payload)
    if payload["event_id"] is None:
        digest = hashlib.sha256(repr(row).encode("utf-8")).hexdigest()[:16]
        payload["event_id"] = f"anon-{digest}"
    return payload


def _normalize_post_ship_source(
    source: str,
    *,
    shipped_at: float | None,
    observed_seconds: float | None,
    mature_flag: bool | None,
    cutoff_ts: float | None,
    maturity_seconds: int,
) -> _PostShipItem:
    if source not in _ALL_POST_SHIP:
        raise EvalRouteOutcomesError(f"unknown post_ship source: {source!r}")
    obs = observed_seconds
    if obs is None and cutoff_ts is not None and shipped_at is not None:
        obs = max(0.0, cutoff_ts - shipped_at)
    if source in _UNKNOWN_POST_SHIP:
        return _PostShipItem(source=source, mature=False)
    is_immature = (mature_flag is False) or (obs is not None and obs < maturity_seconds)
    if source in _CLEAN_POST_SHIP:
        return _PostShipItem(source="immature", mature=False) if is_immature else _PostShipItem(source=source, mature=True)
    return _PostShipItem(source=source, mature=not is_immature)


def _extract_post_ship_records(
    post_ship_records: Mapping[str, Any] | Iterable[Any] | None,
    cutoff_ts: float | None,
    maturity_seconds: int,
    row_shipped_at: Mapping[tuple[str, str], float] | None = None,
) -> tuple[dict[tuple[str, str], _PostShipItem], int]:
    if post_ship_records is None:
        return {}, 0
    if isinstance(post_ship_records, Mapping):
        raw_items = post_ship_records.get("records", [])
        if not isinstance(raw_items, list):
            raise EvalRouteOutcomesError("post_ship cohort 'records' must be a list")
        cohort_cutoff = _parse_timestamp(post_ship_records.get("cutoff"), "cutoff")
        if cutoff_ts is None:
            cutoff_ts = cohort_cutoff
        cohort_mat = post_ship_records.get("maturity_seconds")
        if isinstance(cohort_mat, int) and not isinstance(cohort_mat, bool) and cohort_mat > 0:
            maturity_seconds = cohort_mat
    else:
        raw_items = list(post_ship_records)

    ship_lookup = row_shipped_at or {}
    parsed: dict[tuple[str, str], _PostShipItem] = {}
    for item in raw_items:
        if isinstance(item, post_ship.Outcome):
            proj = _norm_project(item.key[0])
            wk = _norm_text(item.key[1])
            if proj is None or wk is None:
                continue
            shipped_at = ship_lookup.get((proj, wk))
            if cutoff_ts is not None and item.settled_at > cutoff_ts:
                src = "immature"
                mature_flag: bool | None = False
            else:
                if item.revert:
                    src = "revert"
                elif item.main_break:
                    src = "main-fix"
                elif item.regressed:
                    src = "regression-fix"
                elif item.undated:
                    src = "undated"
                else:
                    src = "clean-shipped"
                if shipped_at is None and not item.regressed:
                    shipped_at = item.settled_at - post_ship.OBSERVED_SECONDS
                mature_flag = False if (item.regressed and shipped_at is None and cutoff_ts is not None) else None
            parsed[(proj, wk)] = _normalize_post_ship_source(
                src,
                shipped_at=shipped_at,
                observed_seconds=None,
                mature_flag=mature_flag,
                cutoff_ts=cutoff_ts,
                maturity_seconds=maturity_seconds,
            )
            continue
        if not isinstance(item, Mapping):
            raise EvalRouteOutcomesError("post_ship record must be a mapping or post_ship.Outcome")
        proj = _norm_project(_first_present(item, "project", "repo"))
        wk = _norm_text(_first_present(item, "work_key", "ticket_id", "ticket"))
        if (proj is None or wk is None) and isinstance(item.get("id"), str) and "#" in item["id"]:
            raw_repo, _, raw_ticket = item["id"].partition("#")
            proj = proj or _norm_project(raw_repo)
            wk = wk or _norm_text(raw_ticket)
        if proj is None or wk is None:
            continue
        src_raw = item.get("source")
        if not isinstance(src_raw, str):
            raise EvalRouteOutcomesError(f"post_ship record missing source for {proj}#{wk}")
        shipped_at = _parse_timestamp(item.get("shipped_at"), "shipped_at")
        if shipped_at is None:
            shipped_at = ship_lookup.get((proj, wk))
        parsed[(proj, wk)] = _normalize_post_ship_source(
            src_raw.strip().lower(),
            shipped_at=shipped_at,
            observed_seconds=_opt_non_negative_float(item.get("observed_seconds"), "observed_seconds"),
            mature_flag=_opt_flag(item.get("mature"), "mature"),
            cutoff_ts=cutoff_ts,
            maturity_seconds=maturity_seconds,
        )
    return parsed, len(raw_items)


def _normalize_finding(finding: Mapping[str, Any]) -> tuple[tuple[str, str] | None, dict[str, Any]]:
    if not isinstance(finding, Mapping):
        raise EvalRouteOutcomesError("each finding must be a mapping")
    proj = _norm_project(_first_present(finding, "repo", "project"))
    wk = _norm_text(_first_present(finding, "ticket", "ticket_id", "work_key"))
    normalized = dict(finding)
    if proj is not None:
        normalized["repo"] = proj
    if wk is not None:
        normalized["ticket"] = wk
    return ((proj, wk) if proj is not None and wk is not None else None), normalized


def _normalize_event(event: Mapping[str, Any]) -> tuple[tuple[str, str] | None, dict[str, Any]]:
    if not isinstance(event, Mapping):
        raise EvalRouteOutcomesError("each event must be a mapping")
    proj = _norm_project(_first_present(event, "repo", "project"))
    wk = _norm_text(_first_present(event, "ticket", "ticket_id", "work_key"))
    normalized = dict(event)
    if proj is not None:
        normalized["repo"] = proj
    if wk is not None:
        normalized["ticket"] = wk
    return ((proj, wk) if proj is not None and wk is not None else None), normalized


def _extract_followups(
    followups: Iterable[Mapping[str, Any]] | None,
    cutoff_ts: float | None = None,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    filed: set[tuple[str, str]] = set()
    unknown: set[tuple[str, str]] = set()
    if followups is None:
        return filed, unknown
    for item in followups:
        if not isinstance(item, Mapping):
            raise EvalRouteOutcomesError("each followup must be a mapping")
        proj = _norm_project(_first_present(item, "repo", "project"))
        wk = _norm_text(_first_present(item, "ticket", "ticket_id", "work_key"))
        if proj is None or wk is None:
            continue
        status = item.get("status")
        if status is not None and not (isinstance(status, str) and status.strip().lower() in _FOLLOWUP_ACTIVE_STATUSES):
            continue
        queued_at = _parse_timestamp(item.get("queued_at"), "queued_at")
        created_at = _parse_timestamp(item.get("created_at"), "created_at")
        filed_at = _parse_timestamp(item.get("filed_at"), "filed_at")
        issue_created_at = _parse_timestamp(item.get("issue_created_at"), "issue_created_at")
        seen_at = _parse_timestamp(item.get("seen_at"), "seen_at")
        at = _parse_timestamp(item.get("at"), "at")
        lower_bounds = [ts for ts in (queued_at, created_at, filed_at, issue_created_at, at) if ts is not None]
        if cutoff_ts is not None and any(ts > cutoff_ts for ts in lower_bounds):
            continue
        require_dated = bool(item.get("require_dated")) or queued_at is not None
        if cutoff_ts is not None:
            if require_dated:
                has_evidence = (
                    filed_at is not None
                    or issue_created_at is not None
                    or at is not None
                    or (seen_at is not None and seen_at <= cutoff_ts)
                )
                if not has_evidence:
                    unknown.add((proj, wk))
                    continue
            elif (
                filed_at is None
                and issue_created_at is None
                and created_at is None
                and at is None
                and seen_at is not None
                and seen_at > cutoff_ts
            ):
                unknown.add((proj, wk))
                continue
        filed.add((proj, wk))
    return filed, unknown


def _extract_verdicts(
    verdicts: Iterable[Mapping[str, Any]] | None,
    cutoff_ts: float | None = None,
) -> dict[tuple[str, str], list[tuple[int, float, Literal["approve", "revise"]]]]:
    found: dict[tuple[str, str], list[tuple[int, float, Literal["approve", "revise"]]]] = defaultdict(list)
    if verdicts is None:
        return found
    for item in verdicts:
        if not isinstance(item, Mapping):
            raise EvalRouteOutcomesError("each verdict must be a mapping")
        proj = _norm_project(_first_present(item, "repo", "project"))
        wk = _norm_text(_first_present(item, "ticket", "ticket_id", "work_key"))
        if proj is None or wk is None:
            continue
        verdict = _norm_verdict(_first_present(item, "verdict", "approved", "first_decision"))
        if verdict is None:
            continue
        round_raw = item.get("round", item.get("review_round", 1))
        round_no = round_raw if isinstance(round_raw, int) and not isinstance(round_raw, bool) and round_raw > 0 else 1
        posted = _parse_timestamp(_first_present(item, "posted_at", "at"), "posted_at")
        if cutoff_ts is not None and posted is not None and posted > cutoff_ts:
            continue
        found[(proj, wk)].append((round_no, posted if posted is not None else math.inf, verdict))
    return found


def _is_repair_row(row: _ParsedRow) -> bool:
    return row.work_kind in _REPAIR_KINDS or row.repair_of is not None


def _unit_risk_and_task_class(unit_rows: list[_ParsedRow]) -> tuple[str, str]:
    primary = [row for row in unit_rows if not _is_repair_row(row)]
    pool = primary or unit_rows
    risks = {row.risk for row in pool if row.risk is not None}
    tasks = {row.task_class for row in pool if row.task_class is not None}
    risk = next(iter(risks)) if len(risks) == 1 else UNKNOWN
    task_class = next(iter(tasks)) if len(tasks) == 1 else UNKNOWN
    return risk, task_class


def _unit_wall_time(
    unit_rows: list[_ParsedRow],
    required_keys: list[str],
    repair_keys: set[str],
) -> tuple[float | None, float | None]:
    by_work: dict[str, list[_ParsedRow]] = defaultdict(list)
    for row in unit_rows:
        if row.work_key is not None:
            by_work[row.work_key].append(row)

    def _work_span(rows: list[_ParsedRow]) -> tuple[float, float] | None:
        by_attempt: dict[tuple[str, ...], list[_ParsedRow]] = defaultdict(list)
        for r in rows:
            key: tuple[str, ...] = ("id", r.attempt_id) if r.attempt_id is not None else ("a", r.role or "", str(r.attempt))
            by_attempt[key].append(r)
        starts: list[float] = []
        ends: list[float] = []
        for group in by_attempt.values():
            g_starts = [r.started_at for r in group if r.started_at is not None]
            g_ends: list[float] = []
            for r in group:
                if r.finished_at is not None:
                    g_ends.append(r.finished_at)
                elif r.started_at is not None and r.wall_seconds is not None:
                    g_ends.append(r.started_at + r.wall_seconds)
            if not g_starts or not g_ends:
                return None
            starts.append(min(g_starts))
            ends.append(max(g_ends))
        if starts and ends:
            lo, hi = min(starts), max(ends)
            if hi >= lo:
                return lo, hi
        return None

    checked_keys = required_keys or sorted(by_work)
    spans = {wk: _work_span(by_work[wk]) for wk in checked_keys}
    if checked_keys and all(spans[wk] is not None for wk in checked_keys):
        all_starts = [s[0] for s in spans.values() if s is not None]
        for wk, rows in by_work.items():
            if wk not in spans:
                extra = _work_span(rows)
                if extra is not None:
                    all_starts.append(extra[0])
        all_ends = [s[1] for s in spans.values() if s is not None]
        unit_wall = round(max(all_ends) - min(all_starts), 6)
        repair_spans = [span for wk in repair_keys if (span := spans.get(wk)) is not None]
        repair_wall = (
            round(max(s[1] for s in repair_spans) - min(s[0] for s in repair_spans), 6)
            if repair_spans
            else (0.0 if not repair_keys else None)
        )
        return unit_wall, repair_wall

    attempt_wall: dict[tuple[str, ...], float | None] = {}
    attempt_is_repair: dict[tuple[str, ...], bool] = {}
    for row in unit_rows:
        if row.work_key not in checked_keys:
            continue
        if row.attempt_id is not None:
            key: tuple[str, ...] = ("id", row.attempt_id)
        else:
            key = ("work", row.work_key or "", row.role or "", str(row.attempt))
        if row.wall_seconds is not None:
            existing = attempt_wall.get(key)
            if existing is not None and existing != row.wall_seconds:
                raise EvalRouteOutcomesError(f"conflicting wall_seconds on attempt {key!r}")
            attempt_wall[key] = row.wall_seconds
        else:
            attempt_wall.setdefault(key, None)
        attempt_is_repair[key] = attempt_is_repair.get(key, False) or _is_repair_row(row)

    if attempt_wall and all(val is not None for val in attempt_wall.values()):
        unit_wall = round(math.fsum(val for val in attempt_wall.values() if val is not None), 6)
        repair_vals = [val for key, val in attempt_wall.items() if attempt_is_repair.get(key) and val is not None]
        repair_wall = round(math.fsum(repair_vals), 6) if repair_vals else (0.0 if not repair_keys else None)
        return unit_wall, repair_wall

    return None, None


def _attempt_metrics(unit_rows: list[_ParsedRow]) -> tuple[int, float | None, int, int, float, int, float]:
    repair_attempts: dict[tuple[str, ...], list[_ParsedRow]] = defaultdict(list)
    all_attempts: dict[tuple[str, ...], list[_ParsedRow]] = defaultdict(list)
    for row in unit_rows:
        if row.missing_execution:
            continue
        if row.attempt_id is not None:
            key: tuple[str, ...] = ("id", row.attempt_id)
        else:
            key = ("work", row.work_key or "", row.role or "", str(row.attempt))
        all_attempts[key].append(row)
        if _is_repair_row(row):
            repair_attempts[key].append(row)

    unknown_price = sum(
        1 for group in all_attempts.values() if any(r.unknown_price for r in group) and not any(r.cost_usd is not None for r in group)
    )
    estimated_cost = sum(
        1 for group in all_attempts.values() if any(r.cost_estimated for r in group) and any(r.cost_usd is not None for r in group)
    )
    partial_cost_vals: list[float] = []
    partial_tokens = 0
    partial_active_vals: list[float] = []
    for group in all_attempts.values():
        if not any(r.cost_usd is not None for r in group):
            k_costs = [r.known_cost_usd for r in group if r.known_cost_usd is not None]
            if k_costs:
                partial_cost_vals.append(k_costs[-1])
        if not any(r.tokens is not None for r in group):
            k_toks = [r.known_tokens for r in group if r.known_tokens is not None]
            if k_toks:
                partial_tokens += k_toks[-1]
        if not any(r.active_seconds is not None for r in group):
            k_acts = [r.known_active_seconds for r in group if r.known_active_seconds is not None]
            if k_acts:
                partial_active_vals.append(k_acts[-1])
    partial_cost = round(math.fsum(partial_cost_vals), 6) if partial_cost_vals else 0.0
    partial_active = round(math.fsum(partial_active_vals), 6) if partial_active_vals else 0.0

    if not repair_attempts:
        return 0, 0.0, unknown_price, estimated_cost, partial_cost, partial_tokens, partial_active
    repair_actives: list[float] = []
    for group in repair_attempts.values():
        vals = [r.active_seconds for r in group if r.active_seconds is not None]
        if not vals:
            return len(repair_attempts), None, unknown_price, estimated_cost, partial_cost, partial_tokens, partial_active
        repair_actives.append(vals[-1])
    return (
        len(repair_attempts),
        round(math.fsum(repair_actives), 6),
        unknown_price,
        estimated_cost,
        partial_cost,
        partial_tokens,
        partial_active,
    )


def _unit_fell_back(unit: eval_route_units.RouteUnit, unit_rows: list[_ParsedRow]) -> bool:
    if any(r.fallback or r.route_state == "fallback" for r in unit_rows):
        return True
    executed_rows = [r for r in unit_rows if r.executed_route is not None or r.route_state is not None]
    if not executed_rows:
        return unit.fell_back
    for row in executed_rows:
        if row.route_state in ("assigned", "missing-execution", UNKNOWN):
            continue
        expected = row.assigned_route or unit.assigned_route
        if not _routes_match(expected, row.executed_route):
            return True
    return False


def _evaluate_unit(
    unit: eval_route_units.RouteUnit,
    unit_rows: list[_ParsedRow],
    post_ship_map: Mapping[tuple[str, str], _PostShipItem],
    unit_findings: list[dict[str, Any]],
    unit_events: list[dict[str, Any]],
    followup_keys: set[tuple[str, str]],
    unknown_followup_keys: set[tuple[str, str]],
    verdicts_map: Mapping[tuple[str, str], list[tuple[int, float, Literal["approve", "revise"]]]],
    missing_exec_by_work: Mapping[tuple[str, str], set[tuple[str, int]]],
    cutoff_ts: float | None,
    maturity_seconds: int,
) -> UnitOutcome:
    risk, task_class = _unit_risk_and_task_class(unit_rows)
    by_work: dict[str, list[_ParsedRow]] = defaultdict(list)
    for row in unit_rows:
        if row.work_key is not None:
            by_work[row.work_key].append(row)

    split_parents = {
        wk for wk, members in by_work.items() if any(r.work_kind in _SPLIT_PARENT_KINDS for r in members)
    }
    required_keys = [wk for wk in unit.work_keys if wk not in split_parents] or list(unit.work_keys)
    repair_keys = {wk for wk, members in by_work.items() if any(_is_repair_row(r) for r in members)}
    repaired_targets = {row.repair_of for row in unit_rows if row.repair_of is not None}

    work_post_ship: dict[str, _PostShipItem] = {}
    for wk in required_keys:
        key = (unit.project, wk)
        if key in post_ship_map:
            work_post_ship[wk] = post_ship_map[key]
            continue
        inline_rows = [r for r in by_work.get(wk, []) if r.post_ship_source is not None]
        if inline_rows:
            chosen = inline_rows[-1]
            assert chosen.post_ship_source is not None
            work_post_ship[wk] = _normalize_post_ship_source(
                chosen.post_ship_source,
                shipped_at=chosen.shipped_at,
                observed_seconds=chosen.observed_seconds,
                mature_flag=chosen.mature_flag,
                cutoff_ts=cutoff_ts,
                maturity_seconds=maturity_seconds,
            )

    mature_escapes = [
        item for item in work_post_ship.values() if item.source in eval_corpus.POSITIVE_SOURCES and item.mature
    ]
    immature_escapes = [
        item for item in work_post_ship.values() if item.source in eval_corpus.POSITIVE_SOURCES and not item.mature
    ]
    if mature_escapes:
        mature_confirmed_escape = True
        escape_status: EscapeStatus = (
            "reversion" if any(i.source == "revert" for i in mature_escapes) else "verified-regression"
        )
    elif immature_escapes:
        mature_confirmed_escape = False
        escape_status = "immature-escape"
    elif unit.status == "pending":
        mature_confirmed_escape = False
        escape_status = "pending"
    elif unit.status == "lost":
        mature_confirmed_escape = False
        if not work_post_ship:
            escape_status = "not-shipped"
        elif any(i.source == "immature" for i in work_post_ship.values()):
            escape_status = "immature"
        elif all(i.source in _CLEAN_POST_SHIP and i.mature for i in work_post_ship.values()):
            escape_status = "clean"
        else:
            escape_status = "unadjudicated"
    elif unit.status == "unknown":
        mature_confirmed_escape = False
        escape_status = "unadjudicated"
    elif any(work_post_ship.get(wk) is not None and work_post_ship[wk].source == "immature" for wk in required_keys):
        mature_confirmed_escape = False
        escape_status = "immature"
    elif any(wk not in work_post_ship or work_post_ship[wk].source in _UNKNOWN_POST_SHIP for wk in required_keys):
        mature_confirmed_escape = False
        escape_status = "unadjudicated"
    else:
        mature_confirmed_escape = False
        escape_status = "clean"

    if unit.status == "pending":
        delivery_status: DeliveryStatus = "pending"
    elif unit.status == "lost":
        delivery_status = "lost"
    elif unit.status == "unknown":
        delivery_status = "unadjudicated"
    else:
        terminal_keys = [wk for wk in required_keys if wk not in repaired_targets] or required_keys
        terminal_items = [work_post_ship.get(wk) for wk in terminal_keys]
        if all(item is not None and item.source in _CLEAN_POST_SHIP and item.mature for item in terminal_items):
            delivery_status = "verified"
        elif any(item is not None and item.source in eval_corpus.POSITIVE_SOURCES for item in terminal_items):
            delivery_status = "escaped"
        elif any(item is not None and item.source == "immature" for item in terminal_items):
            delivery_status = "immature"
        else:
            delivery_status = "unadjudicated"

    primary_keys = [wk for wk in required_keys if wk not in repair_keys] or required_keys
    verdict_candidates: list[tuple[int, float, str, Literal["approve", "revise"]]] = []
    for wk in primary_keys:
        for rnd, posted, verdict in verdicts_map.get((unit.project, wk), []):
            verdict_candidates.append((rnd, posted, wk, verdict))
    if verdict_candidates:
        verdict_candidates.sort()
        first_review_verdict: Literal["approve", "revise", "unknown"] = verdict_candidates[0][3]
        first_review_work_key: str | None = verdict_candidates[0][2]
    else:
        inline_verdicts = [
            (r.attempt, r.started_at if r.started_at is not None else math.inf, r.work_key or "", r.first_review_verdict)
            for wk in primary_keys
            for r in by_work.get(wk, [])
            if r.first_review_verdict is not None
        ]
        if inline_verdicts:
            inline_verdicts.sort()
            first_review_verdict = inline_verdicts[0][3]
            first_review_work_key = inline_verdicts[0][2] or None
        else:
            first_review_verdict = "unknown"
            first_review_work_key = None

    has_filed_followup = (
        any((unit.project, wk) in followup_keys for wk in unit.work_keys)
        or any(r.filed_followup for r in unit_rows)
    )
    has_unknown_followup = (
        not has_filed_followup
        and any((unit.project, wk) in unknown_followup_keys for wk in unit.work_keys)
    )

    if unit.status == "pending" and not (first_review_verdict == "approve" and has_filed_followup):
        first_approval_bucket: FirstApprovalBucket = "pending"
    elif first_review_verdict == "unknown":
        first_approval_bucket = "unadjudicated"
    elif first_review_verdict == "revise":
        first_approval_bucket = "not-first-approved"
    elif has_filed_followup:
        first_approval_bucket = "with-followup"
    elif has_unknown_followup:
        first_approval_bucket = "unadjudicated"
    elif delivery_status == "verified" or escape_status in ("clean", "reversion", "verified-regression"):
        first_approval_bucket = "without-followup"
    elif delivery_status == "pending":
        first_approval_bucket = "pending"
    else:
        first_approval_bucket = "unadjudicated"

    unit_quality = eval_quality.build({"records": [], "maturity_seconds": maturity_seconds}, unit_findings, unit_events)
    finding_labels = list(unit_quality.findings.values())
    false_blocks = sum(label == "confirmed-false-positive" for label in finding_labels)
    unadjudicated_findings = sum(label == "unadjudicated" for label in finding_labels)
    adjudicated_findings = len(finding_labels) - unadjudicated_findings

    missing_exec_keys: set[tuple[str, str, int]] = set()
    for wk in unit.work_keys:
        for role, attempt in missing_exec_by_work.get((unit.project, wk), ()):
            missing_exec_keys.add((wk, role, attempt))
    for r in unit_rows:
        if r.missing_execution:
            missing_exec_keys.add((r.work_key or "", (r.role or "").lower(), r.attempt))
    missing_execution_attempts = len(missing_exec_keys)

    (
        repair_attempts,
        repair_active_seconds,
        unknown_price_attempts,
        cost_estimated_attempts,
        partial_known_cost,
        partial_known_tokens,
        partial_known_active,
    ) = _attempt_metrics(unit_rows)
    if missing_execution_attempts > 0 and repair_attempts > 0 and any(
        r.missing_execution and _is_repair_row(r) for r in unit_rows
    ):
        repair_active_seconds = None

    wall_seconds, repair_wall_seconds = _unit_wall_time(unit_rows, required_keys, repair_keys)
    if missing_execution_attempts > 0:
        wall_seconds = None

    has_exec_gap = missing_execution_attempts > 0 or (unit.status == "complete" and unit.distinct_attempts == 0)
    active_complete = unit.distinct_attempts > 0 and unit.costs.active_seconds_missing == 0 and not has_exec_gap
    tokens_complete = unit.distinct_attempts > 0 and unit.costs.tokens_missing == 0 and not has_exec_gap
    cost_complete = unit.costs.cost_complete and not has_exec_gap

    events_observed = all(r.events_observed for r in unit_rows) if unit_rows else True

    return UnitOutcome(
        unit_id=unit.unit_id,
        project=unit.project,
        allocation_key=unit.allocation_key,
        risk=risk,
        task_class=task_class,
        assigned=unit.assigned,
        assigned_route=unit.assigned_route,
        assigned_arm=unit.assigned_arm,
        executed=unit.executed,
        executed_routes=unit.executed_routes,
        executed_path=unit.executed_path,
        fell_back=_unit_fell_back(unit, unit_rows),
        status=unit.status,
        work_keys=unit.work_keys,
        distinct_attempts=unit.distinct_attempts,
        repair_attempts=repair_attempts,
        retries=unit.retries,
        repairs=unit.repairs,
        missing_execution_attempts=missing_execution_attempts,
        unknown_price_attempts=unknown_price_attempts,
        delivery_status=delivery_status,
        verified_delivery=delivery_status == "verified",
        first_review_verdict=first_review_verdict,
        first_review_work_key=first_review_work_key,
        has_filed_followup=has_filed_followup,
        first_approval_bucket=first_approval_bucket,
        escape_status=escape_status,
        mature_confirmed_escape=mature_confirmed_escape,
        false_blocks=false_blocks,
        adjudicated_findings=adjudicated_findings,
        unadjudicated_findings=unadjudicated_findings,
        human_decisions=unit_quality.overhead.human_decisions,
        events_observed=events_observed,
        wall_seconds=wall_seconds,
        repair_wall_seconds=repair_wall_seconds,
        active_seconds=unit.costs.active_seconds if active_complete else None,
        known_active_seconds=round(unit.costs.active_seconds + partial_known_active, 6),
        repair_active_seconds=repair_active_seconds,
        active_seconds_missing=unit.costs.active_seconds_missing + missing_execution_attempts,
        tokens=unit.costs.tokens if tokens_complete else None,
        known_tokens=unit.costs.tokens + partial_known_tokens,
        tokens_missing=unit.costs.tokens_missing + missing_execution_attempts,
        cost_usd=unit.costs.cost_usd if cost_complete else None,
        known_cost_usd=round(unit.costs.cost_usd + partial_known_cost, 6),
        cost_usd_missing=unit.costs.cost_usd_missing + missing_execution_attempts,
        cost_estimated_attempts=cost_estimated_attempts,
    )


def _summarize_duration(
    verified_units: list[UnitOutcome],
    all_units: list[UnitOutcome],
    *,
    field: Literal["wall_seconds", "active_seconds"],
    complete_all: bool,
    known_total: float,
) -> DurationSummary:
    measured_vals: list[float] = []
    missing_telemetry = 0
    for unit in verified_units:
        val = getattr(unit, field)
        if val is None:
            missing_telemetry += 1
        else:
            measured_vals.append(val)
    pending = sum(unit.status == "pending" for unit in all_units)
    unadjudicated = sum(unit.delivery_status in ("immature", "unadjudicated") for unit in all_units)
    if not measured_vals:
        status: RateStatus = "unavailable"
    elif missing_telemetry > 0 or pending > 0 or unadjudicated > 0:
        status = "estimated"
    else:
        status = "measured"
    return DurationSummary(
        measured=len(measured_vals),
        missing_telemetry=missing_telemetry,
        pending=pending,
        unadjudicated=unadjudicated,
        p50_seconds=_pct(measured_vals, 0.50),
        p90_seconds=_pct(measured_vals, 0.90),
        total_seconds=round(known_total, 6) if complete_all else None,
        known_seconds=round(known_total, 6),
        status=status,
    )


def _summarize_units(
    units: list[UnitOutcome],
    findings_by_unit: Mapping[str, list[dict[str, Any]]],
    events_by_unit: Mapping[str, list[dict[str, Any]]],
    *,
    maturity_seconds: int,
    cutoff_iso: str | None,
    extra_unknown: int = 0,
) -> OutcomeSummary:
    ordered = sorted(units, key=lambda u: u.unit_id)
    counts = eval_route_units.UnitCounts(
        assigned=sum(u.assigned for u in ordered),
        executed=sum(u.executed for u in ordered),
        complete=sum(u.status == "complete" for u in ordered),
        pending=sum(u.status == "pending" for u in ordered),
        lost=sum(u.status == "lost" for u in ordered),
        unknown=sum(u.status == "unknown" for u in ordered) + extra_unknown,
    )
    verified = [u for u in ordered if u.verified_delivery]
    verified_assigned = sum(u.verified_delivery for u in ordered if u.assigned)
    pending_assigned = sum(u.delivery_status == "pending" for u in ordered if u.assigned)
    unadjudicated_assigned = sum(
        u.delivery_status in ("immature", "unadjudicated") for u in ordered if u.assigned
    )
    adjudicated_assigned = counts.assigned - pending_assigned - unadjudicated_assigned

    immature_units = sum(u.delivery_status == "immature" for u in ordered)
    unadjudicated_units = sum(u.delivery_status in ("immature", "unadjudicated") for u in ordered)

    fa_with = sum(u.first_approval_bucket == "with-followup" for u in ordered)
    fa_without = sum(u.first_approval_bucket == "without-followup" for u in ordered)
    fa_not = sum(u.first_approval_bucket == "not-first-approved" for u in ordered)
    fa_pending = sum(u.first_approval_bucket == "pending" for u in ordered)
    fa_unadj = sum(u.first_approval_bucket == "unadjudicated" for u in ordered)
    fa_denom = fa_with + fa_without + fa_not
    fa_total = sum(u.first_review_verdict == "approve" for u in ordered)

    reversions = sum(u.escape_status == "reversion" for u in ordered)
    verified_regressions = sum(u.escape_status == "verified-regression" for u in ordered)
    mature_clean = sum(u.escape_status == "clean" for u in ordered)
    immature_escapes = sum(u.escape_status == "immature-escape" for u in ordered)
    esc_pending = sum(u.escape_status == "pending" for u in ordered)
    esc_unadj = sum(u.escape_status in ("immature", "unadjudicated", "immature-escape") for u in ordered)
    esc_denom = mature_clean + reversions + verified_regressions

    cohort_records = []
    for u in ordered:
        if u.escape_status == "reversion":
            cohort_records.append({"id": u.unit_id, "source": "revert"})
        elif u.escape_status == "verified-regression":
            cohort_records.append({"id": u.unit_id, "source": "regression-fix"})
        elif u.escape_status == "clean":
            cohort_records.append({"id": u.unit_id, "source": "clean-shipped"})
        elif u.escape_status in ("immature", "unadjudicated", "immature-escape"):
            cohort_records.append({"id": u.unit_id, "source": "immature" if "immature" in u.escape_status else "missing"})

    hd_pending = sum(u.status == "pending" for u in ordered)
    hd_unadj = sum(u.status != "pending" and not u.events_observed for u in ordered)
    eligible_hd_units = [u for u in ordered if u.status != "pending" and u.events_observed]
    hd_denom = len(eligible_hd_units)
    hd_units = sum(u.human_decisions > 0 for u in eligible_hd_units)

    group_findings = [f for u in ordered for f in findings_by_unit.get(u.unit_id, [])]
    group_events = [e for u in eligible_hd_units for e in events_by_unit.get(u.unit_id, [])]
    quality = eval_quality.build(
        {"records": cohort_records, "maturity_seconds": maturity_seconds, "cutoff": cutoff_iso},
        group_findings,
        group_events,
    )
    fp_rate = next(rate for rate in quality.rates if rate.name == "false-positive rate")
    false_blocks = _make_rate(fp_rate.numerator, fp_rate.denominator, unadjudicated=fp_rate.unadjudicated)
    finding_repeats = sum(quality.occurrences.values()) - len(quality.occurrences)

    hd_status: RateStatus = (
        "unavailable" if hd_denom <= 0 else ("estimated" if (hd_pending > 0 or hd_unadj > 0) else "measured")
    )
    human_decisions = HumanDecisionSummary(
        human_decisions=quality.overhead.human_decisions,
        units_with_human_decision=hd_units,
        denominator=hd_denom,
        pending=hd_pending,
        unadjudicated=hd_unadj,
        per_unit=round(quality.overhead.human_decisions / hd_denom, 4) if hd_denom > 0 else None,
        unit_share=round(hd_units / hd_denom, 4) if hd_denom > 0 else None,
        bot_answers=quality.overhead.bot_answers,
        wakes=quality.overhead.wakes,
        repeated_wakes=quality.overhead.repeated_wakes,
        status=hd_status,
    )

    distinct_attempts = sum(u.distinct_attempts for u in ordered)
    repair_attempts = sum(u.repair_attempts for u in ordered)
    retries = sum(u.retries for u in ordered)
    repairs = sum(u.repairs for u in ordered)
    missing_exec = sum(u.missing_execution_attempts for u in ordered)
    unknown_price = sum(u.unknown_price_attempts for u in ordered)
    cost_missing = sum(u.cost_usd_missing for u in ordered)
    tokens_missing = sum(u.tokens_missing for u in ordered)
    active_missing = sum(u.active_seconds_missing for u in ordered)
    cost_estimated = sum(u.cost_estimated_attempts for u in ordered)
    unattempted_complete = any(u.status == "complete" and u.distinct_attempts == 0 for u in ordered)

    cost_complete = distinct_attempts > 0 and cost_missing == 0 and missing_exec == 0 and not unattempted_complete
    tokens_complete = distinct_attempts > 0 and tokens_missing == 0 and missing_exec == 0 and not unattempted_complete
    active_complete = distinct_attempts > 0 and active_missing == 0 and missing_exec == 0 and not unattempted_complete

    known_cost = round(math.fsum(u.known_cost_usd for u in ordered), 6)
    known_tokens = sum(u.known_tokens for u in ordered)
    known_active = round(math.fsum(u.known_active_seconds for u in ordered), 6)
    known_wall = round(math.fsum(u.wall_seconds for u in ordered if u.wall_seconds is not None), 6)
    wall_complete_all = bool(ordered) and all(u.wall_seconds is not None for u in ordered)

    if verified and cost_complete:
        cost_per_vd = round(known_cost / len(verified), 6)
        cost_vd_status: RateStatus = (
            "estimated"
            if (counts.pending > 0 or unadjudicated_units > 0 or cost_estimated > 0)
            else "measured"
        )
    else:
        cost_per_vd = None
        cost_vd_status = "unavailable"

    if verified and tokens_complete:
        tokens_per_vd = round(known_tokens / len(verified), 4)
        tokens_vd_status: RateStatus = (
            "estimated" if (counts.pending > 0 or unadjudicated_units > 0) else "measured"
        )
    else:
        tokens_per_vd = None
        tokens_vd_status = "unavailable"

    costs = CostSummary(
        distinct_attempts=distinct_attempts,
        repair_attempts=repair_attempts,
        retries=retries,
        repairs=repairs,
        missing_execution_attempts=missing_exec,
        unknown_price_attempts=unknown_price,
        cost_usd_missing=cost_missing,
        tokens_missing=tokens_missing,
        active_seconds_missing=active_missing,
        cost_complete=cost_complete,
        tokens_complete=tokens_complete,
        active_complete=active_complete,
        known_cost_usd=known_cost,
        total_cost_usd=known_cost if cost_complete else None,
        known_tokens=known_tokens,
        total_tokens=known_tokens if tokens_complete else None,
        cost_per_verified_delivery_usd=cost_per_vd,
        cost_per_verified_delivery_status=cost_vd_status,
        tokens_per_verified_delivery=tokens_per_vd,
        tokens_per_verified_delivery_status=tokens_vd_status,
        cost_estimated_attempts=cost_estimated,
    )

    return OutcomeSummary(
        effective_units=len(ordered),
        counts=counts,
        fallback_units=sum(u.fell_back for u in ordered),
        verified_deliveries=len(verified),
        immature_units=immature_units,
        unadjudicated_units=unadjudicated_units,
        verified_deliveries_per_assigned_unit=_make_rate(
            verified_assigned, counts.assigned, pending=pending_assigned, unadjudicated=unadjudicated_assigned
        ),
        verified_deliveries_per_adjudicated_unit=_make_rate(
            verified_assigned, adjudicated_assigned, pending=pending_assigned, unadjudicated=unadjudicated_assigned
        ),
        first_approvals_total=fa_total,
        first_approval_with_followup=_make_rate(fa_with, fa_denom, pending=fa_pending, unadjudicated=fa_unadj),
        first_approval_without_followup=_make_rate(fa_without, fa_denom, pending=fa_pending, unadjudicated=fa_unadj),
        mature_confirmed_escapes=_make_rate(
            reversions + verified_regressions, esc_denom, pending=esc_pending, unadjudicated=esc_unadj
        ),
        immature_confirmed_escapes=immature_escapes,
        reversions=reversions,
        verified_regressions=verified_regressions,
        false_blocks=false_blocks,
        distinct_findings=len(quality.findings),
        finding_repeats=finding_repeats,
        human_decisions=human_decisions,
        wall_time=_summarize_duration(
            verified, ordered, field="wall_seconds", complete_all=wall_complete_all, known_total=known_wall
        ),
        active_time=_summarize_duration(
            verified, ordered, field="active_seconds", complete_all=active_complete, known_total=known_active
        ),
        costs=costs,
    )


def _reconcile(
    *,
    source_rows: int,
    duplicate_events_ignored: int,
    unique_rows: int,
    resolved_rows: int,
    unresolved_rows: int,
    unresolved_entries: int,
    units_report: eval_route_units.RouteUnitsReport,
    unit_outcomes: tuple[UnitOutcome, ...],
    overall: OutcomeSummary,
    by_assigned_route: Mapping[str, OutcomeSummary],
    by_executed_path: Mapping[str, OutcomeSummary],
    by_segment: Mapping[str, SegmentSummary],
    findings_submitted: int,
    findings_unmatched: int,
    events_submitted: int,
    events_unmatched: int,
    post_ship_submitted: int,
    post_ship_unmatched: int,
    source_known_cost: float,
    source_known_tokens: int,
    source_known_active: float,
) -> Reconciliation:
    discrepancies: list[str] = []

    if resolved_rows + unresolved_rows != unique_rows:
        discrepancies.append("row-count-mismatch")
    if source_rows - duplicate_events_ignored != unique_rows:
        discrepancies.append("dedup-count-mismatch")

    source_attempts = units_report.costs.distinct_attempts
    sum_unit_attempts = sum(u.distinct_attempts for u in unit_outcomes)
    sum_assigned_attempts = sum(g.costs.distinct_attempts for g in by_assigned_route.values())
    sum_executed_attempts = sum(g.costs.distinct_attempts for g in by_executed_path.values())
    sum_segment_attempts = sum(s.overall.costs.distinct_attempts for s in by_segment.values())
    if len({source_attempts, sum_unit_attempts, sum_assigned_attempts, sum_executed_attempts, sum_segment_attempts}) != 1:
        discrepancies.append("attempt-count-mismatch")

    if not (
        len(unit_outcomes)
        == overall.effective_units
        == sum(g.effective_units for g in by_assigned_route.values())
        == sum(g.effective_units for g in by_executed_path.values())
        == sum(s.overall.effective_units for s in by_segment.values())
    ):
        discrepancies.append("unit-count-mismatch")

    vd = overall.verified_deliveries_per_assigned_unit
    if vd.denominator != overall.counts.assigned:
        discrepancies.append("assigned-denominator-mismatch")
    vd_adj = overall.verified_deliveries_per_adjudicated_unit
    if vd_adj.denominator + vd_adj.pending + vd_adj.unadjudicated != overall.counts.assigned:
        discrepancies.append("assigned-partition-mismatch")

    known_cost = round(source_known_cost, 6)
    sum_unit_cost = round(math.fsum(u.known_cost_usd for u in unit_outcomes), 6)
    sum_assigned_cost = round(math.fsum(g.costs.known_cost_usd for g in by_assigned_route.values()), 6)
    sum_executed_cost = round(math.fsum(g.costs.known_cost_usd for g in by_executed_path.values()), 6)
    sum_segment_cost = round(math.fsum(s.overall.costs.known_cost_usd for s in by_segment.values()), 6)
    if any(
        abs(val - known_cost) > 1e-6
        for val in (sum_unit_cost, overall.costs.known_cost_usd, sum_assigned_cost, sum_executed_cost, sum_segment_cost)
    ):
        discrepancies.append("cost-sum-mismatch")

    known_tokens = source_known_tokens
    sum_unit_tokens = sum(u.known_tokens for u in unit_outcomes)
    sum_assigned_tokens = sum(g.costs.known_tokens for g in by_assigned_route.values())
    sum_executed_tokens = sum(g.costs.known_tokens for g in by_executed_path.values())
    sum_segment_tokens = sum(s.overall.costs.known_tokens for s in by_segment.values())
    if len({known_tokens, sum_unit_tokens, overall.costs.known_tokens, sum_assigned_tokens, sum_executed_tokens, sum_segment_tokens}) != 1:
        discrepancies.append("token-sum-mismatch")

    known_active = round(source_known_active, 6)
    sum_unit_active = round(math.fsum(u.known_active_seconds for u in unit_outcomes), 6)
    sum_assigned_active = round(math.fsum(g.active_time.known_seconds for g in by_assigned_route.values()), 6)
    sum_executed_active = round(math.fsum(g.active_time.known_seconds for g in by_executed_path.values()), 6)
    sum_segment_active = round(math.fsum(s.overall.active_time.known_seconds for s in by_segment.values()), 6)
    if any(
        abs(val - known_active) > 1e-6
        for val in (sum_unit_active, overall.active_time.known_seconds, sum_assigned_active, sum_executed_active, sum_segment_active)
    ):
        discrepancies.append("active-seconds-sum-mismatch")

    for seg_key, seg in by_segment.items():
        if (
            seg.overall.effective_units != sum(g.effective_units for g in seg.by_assigned_route.values())
            or seg.overall.effective_units != sum(g.effective_units for g in seg.by_executed_path.values())
        ):
            discrepancies.append(f"segment-unit-mismatch:{seg_key}")
        if (
            seg.overall.costs.distinct_attempts != sum(g.costs.distinct_attempts for g in seg.by_assigned_route.values())
            or seg.overall.costs.distinct_attempts != sum(g.costs.distinct_attempts for g in seg.by_executed_path.values())
        ):
            discrepancies.append(f"segment-attempt-mismatch:{seg_key}")
        if (
            abs(seg.overall.costs.known_cost_usd - math.fsum(g.costs.known_cost_usd for g in seg.by_assigned_route.values())) > 1e-6
            or abs(seg.overall.costs.known_cost_usd - math.fsum(g.costs.known_cost_usd for g in seg.by_executed_path.values())) > 1e-6
        ):
            discrepancies.append(f"segment-cost-mismatch:{seg_key}")

    return Reconciliation(
        source_rows=source_rows,
        duplicate_events_ignored=duplicate_events_ignored,
        unique_rows=unique_rows,
        resolved_rows=resolved_rows,
        unresolved_rows=unresolved_rows,
        unresolved_entries=unresolved_entries,
        effective_units=len(unit_outcomes),
        source_distinct_attempts=source_attempts,
        sum_unit_attempts=sum_unit_attempts,
        sum_assigned_route_attempts=sum_assigned_attempts,
        sum_executed_path_attempts=sum_executed_attempts,
        sum_segment_attempts=sum_segment_attempts,
        known_cost_usd=known_cost,
        sum_assigned_route_cost_usd=sum_assigned_cost,
        sum_executed_path_cost_usd=sum_executed_cost,
        sum_segment_cost_usd=sum_segment_cost,
        known_tokens=known_tokens,
        sum_assigned_route_tokens=sum_assigned_tokens,
        sum_executed_path_tokens=sum_executed_tokens,
        sum_segment_tokens=sum_segment_tokens,
        known_active_seconds=known_active,
        sum_assigned_route_active_seconds=sum_assigned_active,
        sum_executed_path_active_seconds=sum_executed_active,
        sum_segment_active_seconds=sum_segment_active,
        findings_submitted=findings_submitted,
        findings_distinct=overall.distinct_findings,
        findings_unmatched=findings_unmatched,
        events_submitted=events_submitted,
        events_unmatched=events_unmatched,
        post_ship_submitted=post_ship_submitted,
        post_ship_unmatched=post_ship_unmatched,
        reconciled=not discrepancies,
        discrepancies=tuple(discrepancies),
    )


def build(
    rows: Iterable[eval_route_units.RouteRow | Mapping[str, Any]],
    *,
    trace_attempts: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None = None,
    post_ship_records: Mapping[str, Any] | Iterable[Any] | None = None,
    findings: Iterable[Mapping[str, Any]] | None = None,
    events: Iterable[Mapping[str, Any]] | None = None,
    followups: Iterable[Mapping[str, Any]] | None = None,
    verdicts: Iterable[Mapping[str, Any]] | None = None,
    allocation_unit: AllocationUnit = "initiative",
    since: str | float | None = None,
    until: str | float | None = None,
    cutoff: str | float | None = None,
    maturity_seconds: int = DEFAULT_MATURITY_SECONDS,
    pricing: Mapping[str, tuple[float, float, float, float]] | None = None,
    events_observed: bool = True,
) -> RouteOutcomesReport:
    if allocation_unit not in ALLOCATION_UNITS:
        raise EvalRouteOutcomesError(f"allocation_unit must be one of {', '.join(ALLOCATION_UNITS)}")
    if isinstance(maturity_seconds, bool) or not isinstance(maturity_seconds, int) or maturity_seconds <= 0:
        raise EvalRouteOutcomesError("maturity_seconds must be a positive integer")

    since_ts = _parse_timestamp(since, "since")
    until_ts = _parse_timestamp(until, "until")
    cutoff_ts = _parse_timestamp(cutoff, "cutoff")
    if cutoff_ts is None and isinstance(post_ship_records, Mapping):
        cutoff_ts = _parse_timestamp(post_ship_records.get("cutoff"), "cutoff")
    if cutoff_ts is None:
        cutoff_ts = until_ts

    active_pricing = pricing_lib.DEFAULT_PRICING if pricing is None else pricing
    raw_list = [r.__dict__ if isinstance(r, eval_route_units.RouteRow) else r for r in rows]
    for item in raw_list:
        if not isinstance(item, Mapping):
            raise EvalRouteOutcomesError("each row must be a RouteRow or mapping")

    trace_list = _flatten_trace(trace_attempts)
    merged_rows, missing_exec_by_work = _merge_trace_into_rows(raw_list, trace_list, cutoff_ts=cutoff_ts)
    parsed_all: list[_ParsedRow] = []
    for row in merged_rows:
        parsed = _parse_row(row, active_pricing, events_observed, cutoff_ts=cutoff_ts)
        if _is_after_cutoff(parsed.started_at, parsed.finished_at, parsed.at, cutoff_ts):
            continue
        parsed_all.append(parsed)
    unique_parsed, duplicate_events_ignored = _deduplicate_parsed(parsed_all)

    route_dicts = [_row_to_route_dict(row) for row in unique_parsed]
    try:
        units_report = eval_route_units.build(route_dicts, allocation_unit=allocation_unit)
    except eval_route_units.EvalRouteUnitsError as exc:
        raise EvalRouteOutcomesError(str(exc)) from exc

    work_to_unit: dict[tuple[str, str], str] = {}
    for unit in units_report.units:
        for wk in unit.work_keys:
            work_to_unit[(unit.project, wk)] = unit.unit_id

    rows_by_unit: dict[str, list[_ParsedRow]] = defaultdict(list)
    resolved_rows = 0
    for row in unique_parsed:
        uid = work_to_unit.get((row.project or "", row.work_key or ""))
        if uid is not None:
            rows_by_unit[uid].append(row)
            resolved_rows += 1
    unresolved_rows = len(unique_parsed) - resolved_rows

    row_shipped_at: dict[tuple[str, str], float] = {}
    for row in unique_parsed:
        if row.project is not None and row.work_key is not None and row.shipped_at is not None:
            key = (row.project, row.work_key)
            existing_ship = row_shipped_at.get(key)
            if existing_ship is None or row.shipped_at < existing_ship:
                row_shipped_at[key] = row.shipped_at

    post_ship_map, post_ship_submitted = _extract_post_ship_records(
        post_ship_records, cutoff_ts, maturity_seconds, row_shipped_at=row_shipped_at
    )
    post_ship_unmatched = sum(1 for key in post_ship_map if key not in work_to_unit)

    findings_by_unit: dict[str, list[dict[str, Any]]] = defaultdict(list)
    findings_submitted = 0
    findings_unmatched = 0
    for finding in findings or ():
        key, normalized = _normalize_finding(finding)
        if cutoff_ts is not None:
            f_at = _parse_timestamp(_first_present(normalized, "posted_at", "created_at", "at"), "finding timestamp")
            if f_at is not None and f_at > cutoff_ts:
                continue
        findings_submitted += 1
        uid = work_to_unit.get(key) if key is not None else None
        if uid is None:
            findings_unmatched += 1
        else:
            findings_by_unit[uid].append(normalized)

    events_by_unit: dict[str, list[dict[str, Any]]] = defaultdict(list)
    events_submitted = 0
    events_unmatched = 0
    for event in events or ():
        key, normalized = _normalize_event(event)
        if cutoff_ts is not None:
            ev_at = _parse_timestamp(_first_present(normalized, "answered_at", "decided_at", "at"), "event timestamp")
            if ev_at is not None and ev_at > cutoff_ts:
                continue
        events_submitted += 1
        uid = work_to_unit.get(key) if key is not None else None
        if uid is None:
            events_unmatched += 1
        else:
            events_by_unit[uid].append(normalized)

    followup_keys, unknown_followup_keys = _extract_followups(followups, cutoff_ts)
    verdicts_map = _extract_verdicts(verdicts, cutoff_ts)

    unit_outcomes = tuple(
        _evaluate_unit(
            unit,
            rows_by_unit.get(unit.unit_id, []),
            post_ship_map,
            findings_by_unit.get(unit.unit_id, []),
            events_by_unit.get(unit.unit_id, []),
            followup_keys,
            unknown_followup_keys,
            verdicts_map,
            missing_exec_by_work,
            cutoff_ts,
            maturity_seconds,
        )
        for unit in units_report.units
    )

    cutoff_iso = _iso_or_none(cutoff_ts)
    by_assigned_units: dict[str, list[UnitOutcome]] = defaultdict(list)
    by_executed_units: dict[str, list[UnitOutcome]] = defaultdict(list)
    by_segment_units: dict[tuple[str, str, str], list[UnitOutcome]] = defaultdict(list)
    for outcome in unit_outcomes:
        by_assigned_units[outcome.assigned_route or UNKNOWN].append(outcome)
        by_executed_units[outcome.executed_path].append(outcome)
        by_segment_units[(outcome.project, outcome.risk, outcome.task_class)].append(outcome)

    overall = _summarize_units(
        list(unit_outcomes),
        findings_by_unit,
        events_by_unit,
        maturity_seconds=maturity_seconds,
        cutoff_iso=cutoff_iso,
        extra_unknown=len(units_report.unresolved),
    )
    by_assigned_route = {
        route: _summarize_units(members, findings_by_unit, events_by_unit, maturity_seconds=maturity_seconds, cutoff_iso=cutoff_iso)
        for route, members in sorted(by_assigned_units.items())
    }
    by_executed_path = {
        path: _summarize_units(members, findings_by_unit, events_by_unit, maturity_seconds=maturity_seconds, cutoff_iso=cutoff_iso)
        for path, members in sorted(by_executed_units.items())
    }
    by_segment: dict[str, SegmentSummary] = {}
    for (project, risk, task_class), members in sorted(by_segment_units.items()):
        seg_assigned: dict[str, list[UnitOutcome]] = defaultdict(list)
        seg_executed: dict[str, list[UnitOutcome]] = defaultdict(list)
        for member in members:
            seg_assigned[member.assigned_route or UNKNOWN].append(member)
            seg_executed[member.executed_path].append(member)
        seg_key = f"{project}|{risk}|{task_class}"
        by_segment[seg_key] = SegmentSummary(
            project=project,
            risk=risk,
            task_class=task_class,
            overall=_summarize_units(members, findings_by_unit, events_by_unit, maturity_seconds=maturity_seconds, cutoff_iso=cutoff_iso),
            by_assigned_route={
                route: _summarize_units(group, findings_by_unit, events_by_unit, maturity_seconds=maturity_seconds, cutoff_iso=cutoff_iso)
                for route, group in sorted(seg_assigned.items())
            },
            by_executed_path={
                path: _summarize_units(group, findings_by_unit, events_by_unit, maturity_seconds=maturity_seconds, cutoff_iso=cutoff_iso)
                for path, group in sorted(seg_executed.items())
            },
        )

    source_partial_cost_vals: list[float] = []
    source_partial_tokens = 0
    source_partial_active_vals: list[float] = []
    for uid_rows in rows_by_unit.values():
        _, _, _, _, p_cost, p_toks, p_act = _attempt_metrics(uid_rows)
        if p_cost:
            source_partial_cost_vals.append(p_cost)
        source_partial_tokens += p_toks
        if p_act:
            source_partial_active_vals.append(p_act)
    source_known_cost = round(units_report.costs.cost_usd + math.fsum(source_partial_cost_vals), 6)
    source_known_tokens = units_report.costs.tokens + source_partial_tokens
    source_known_active = round(units_report.costs.active_seconds + math.fsum(source_partial_active_vals), 6)

    reconciliation = _reconcile(
        source_rows=len(parsed_all),
        duplicate_events_ignored=duplicate_events_ignored,
        unique_rows=len(unique_parsed),
        resolved_rows=resolved_rows,
        unresolved_rows=unresolved_rows,
        unresolved_entries=len(units_report.unresolved),
        units_report=units_report,
        unit_outcomes=unit_outcomes,
        overall=overall,
        by_assigned_route=by_assigned_route,
        by_executed_path=by_executed_path,
        by_segment=by_segment,
        findings_submitted=findings_submitted,
        findings_unmatched=findings_unmatched,
        events_submitted=events_submitted,
        events_unmatched=events_unmatched,
        post_ship_submitted=post_ship_submitted,
        post_ship_unmatched=post_ship_unmatched,
        source_known_cost=source_known_cost,
        source_known_tokens=source_known_tokens,
        source_known_active=source_known_active,
    )

    return RouteOutcomesReport(
        allocation_unit=allocation_unit,
        since=_iso_or_none(since_ts),
        until=_iso_or_none(until_ts),
        cutoff=cutoff_iso,
        maturity_seconds=maturity_seconds,
        interpretation=INTERPRETATION,
        overall=overall,
        by_assigned_route=by_assigned_route,
        by_executed_path=by_executed_path,
        by_segment=by_segment,
        units=unit_outcomes,
        unresolved=units_report.unresolved,
        reconciliation=reconciliation,
    )


def _snapshot_projects(connection: sqlite3.Connection, schema: post_ship.Schema) -> list[str]:
    repos: set[str] = set()
    for table in ("ticket_transitions", "jobs"):
        if "repo" in schema.get(table, set()):
            for (repo,) in connection.execute(f"SELECT DISTINCT lower(repo) FROM {table} WHERE repo IS NOT NULL"):
                norm = _norm_project(repo)
                if norm is not None:
                    repos.add(norm)
    return sorted(repos)


def _read_snapshot_telemetry(
    connection: sqlite3.Connection,
    schema: post_ship.Schema,
) -> list[tuple[str, dict[str, Any]]]:
    cols = schema.get("job_telemetry", set())
    if "job_id" not in cols:
        return []
    owner = owner_job(cols, "t")
    fields = (
        ("harness", "t.harness"),
        ("started_at", "epoch(t.started_at)"),
        ("finished_at", "epoch(t.finished_at)"),
        ("updated_at", "epoch(t.updated_at)"),
        ("last_event_at", "epoch(t.last_event_at)"),
        ("elapsed_seconds", "t.elapsed_seconds"),
        ("tokens_in", "t.tokens_in"),
        ("tokens_cached", "t.tokens_cached"),
        ("tokens_cache_write", "t.tokens_cache_write"),
        ("tokens_out", "t.tokens_out"),
        ("tokens_unknown", "t.tokens_unknown"),
        ("cost_usd", "t.cost_usd"),
        ("cost_estimated", "t.cost_estimated"),
    )
    selected = ", ".join(expr if name in cols else "NULL" for name, expr in fields)
    names = tuple(name for name, _ in fields)
    return [
        (str(row[0]), dict(zip(names, row[1:])))
        for row in connection.execute(f"SELECT {owner} AS job_id, {selected} FROM job_telemetry t")
    ]


def _aggregate_telemetry(
    raw_telemetry: list[tuple[str, dict[str, Any]]],
    active_pricing: Mapping[str, tuple[float, float, float, float]],
    cutoff_bound: float | None = None,
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for job_id, values in raw_telemetry:
        started = values["started_at"]
        finished = values["finished_at"]
        if cutoff_bound is not None:
            if started is not None and started > cutoff_bound:
                continue
            if started is None and finished is not None and finished > cutoff_bound:
                continue
        grouped[job_id].append(values)

    telemetry: dict[str, dict[str, Any]] = {}
    for job_id, job_rows_tel in grouped.items():
        first_harness = next((r["harness"] for r in job_rows_tel if r["harness"] is not None), None)
        starts = [r["started_at"] for r in job_rows_tel if r["started_at"] is not None]
        finishes: list[float] = []
        elapsed_vals: list[float] = []

        any_post_cutoff = False
        any_missing_elapsed = False
        any_tokens_unknown = False
        any_known_tokens = False
        total_in = 0
        total_cached = 0
        total_cache_write = 0
        total_out = 0
        row_costs: list[float] = []
        any_missing_cost = False
        any_unknown_price = False
        any_cost_estimated = False

        for r in job_rows_tel:
            finished = r["finished_at"]
            updated_at = r["updated_at"]
            last_event_at = r["last_event_at"]
            post_cutoff_totals = False
            if cutoff_bound is not None:
                if finished is not None:
                    post_cutoff_totals = finished > cutoff_bound
                else:
                    post_cutoff_totals = (
                        (updated_at is not None and updated_at > cutoff_bound)
                        or (last_event_at is not None and last_event_at > cutoff_bound)
                    )
            if post_cutoff_totals:
                any_post_cutoff = True
                any_missing_elapsed = True
                any_tokens_unknown = True
                any_missing_cost = True
                continue

            if finished is not None:
                finishes.append(finished)
            if r["elapsed_seconds"] is not None:
                elapsed_vals.append(r["elapsed_seconds"])
            else:
                any_missing_elapsed = True

            raw_tu = r["tokens_unknown"]
            t_in = r["tokens_in"]
            t_cached = r["tokens_cached"]
            t_cw = r["tokens_cache_write"]
            t_out = r["tokens_out"]
            if bool(raw_tu) or (t_in is None and t_out is None):
                row_tokens_known = False
            else:
                row_tokens_known = pricing_lib.tokens_known(
                    raw_tu,
                    tokens_in=int(t_in or 0),
                    tokens_cached=int(t_cached or 0),
                    tokens_out=int(t_out or 0),
                    tokens_cache_write=int(t_cw or 0),
                )
            if not row_tokens_known:
                any_tokens_unknown = True
            else:
                any_known_tokens = True
                total_in += int(t_in or 0)
                total_cached += int(t_cached or 0)
                total_cache_write += int(t_cw or 0)
                total_out += int(t_out or 0)

            stored = pricing_lib.reported_cost(r["cost_usd"])
            if stored is not None:
                row_costs.append(stored)
                if r["cost_estimated"]:
                    any_cost_estimated = True
            elif row_tokens_known:
                harness_norm = (_norm_text(r["harness"]) or "").lower()
                resolved_cost: float | None = None
                if harness_norm and harness_norm in active_pricing:
                    resolution = pricing_lib.resolve_cost(
                        harness_norm,
                        None,
                        tokens_unknown=0,
                        tokens_in=int(t_in or 0),
                        tokens_cached=int(t_cached or 0),
                        tokens_out=int(t_out or 0),
                        tokens_cache_write=int(t_cw or 0),
                        pricing=active_pricing,
                    )
                    resolved_cost = resolution.cost_usd
                if resolved_cost is not None:
                    row_costs.append(resolved_cost)
                    any_cost_estimated = True
                else:
                    any_missing_cost = True
                    any_unknown_price = True
            else:
                any_missing_cost = True

        telemetry[job_id] = {
            "harness": first_harness,
            "started_at": min(starts) if starts else None,
            "finished_at": None if any_post_cutoff else (max(finishes) if finishes else None),
            "elapsed_seconds": None if (any_missing_elapsed or not elapsed_vals) else round(math.fsum(elapsed_vals), 6),
            "known_active_seconds": round(math.fsum(elapsed_vals), 6) if elapsed_vals else None,
            "tokens_in": None if any_tokens_unknown else total_in,
            "tokens_cached": None if any_tokens_unknown else total_cached,
            "tokens_cache_write": None if any_tokens_unknown else total_cache_write,
            "tokens_out": None if any_tokens_unknown else total_out,
            "tokens_unknown": 1 if any_tokens_unknown else 0,
            "known_tokens": (total_in + total_out) if any_known_tokens else None,
            "cost_usd": None if (any_missing_cost or any_unknown_price) else round(math.fsum(row_costs), 6),
            "known_cost_usd": round(math.fsum(row_costs), 6) if row_costs else None,
            "cost_estimated": 0 if (any_missing_cost or any_unknown_price) else (1 if any_cost_estimated else 0),
            "price_unknown": 1 if any_unknown_price else 0,
            "crossed_cutoff": any_post_cutoff,
        }
    return telemetry


@dataclass(frozen=True)
class _FeederLinkRow:
    repo: str
    issue: str
    ticket_id: str | None
    title: str
    bug: bool
    issue_created_at: float | None
    pr_number: str | None
    seen_at: float | None
    split_parent: str | None
    split_parent_at: float | None


def _snapshot_feeder_links(
    connection: sqlite3.Connection,
    schema: post_ship.Schema,
    selected_projects: list[str],
) -> list[_FeederLinkRow]:
    cols = schema.get("feeder_items", set())
    if not {"repo", "issue"} <= cols:
        return []
    ticket_col = "ticket_id" if "ticket_id" in cols else "NULL"
    title_col = "title" if "title" in cols else "''"
    bug_col = "bug" if "bug" in cols else "0"
    created_col = "epoch(issue_created_at)" if "issue_created_at" in cols else "NULL"
    pr_col = "pr_number" if "pr_number" in cols else "NULL"
    seen_col = "epoch(seen_at)" if "seen_at" in cols else "NULL"
    if "split_origin_at" in cols:
        parent_col, parent_at_col = "split_origin", "epoch(split_origin_at)"
    else:
        parent_col = "split_parent" if "split_parent" in cols else "NULL"
        parent_at_col = seen_col
    selected = set(selected_projects)
    found: list[_FeederLinkRow] = []
    for repo, issue, ticket, title, bug, created, pr, seen, parent, parent_at in connection.execute(
        f"SELECT lower(repo), issue, {ticket_col}, {title_col}, {bug_col}, {created_col}, {pr_col}, {seen_col}, "
        f"{parent_col}, {parent_at_col} FROM feeder_items"
    ):
        repo_str = str(repo)
        if repo_str not in selected or issue is None:
            continue
        found.append(
            _FeederLinkRow(
                repo=repo_str,
                issue=str(issue),
                ticket_id=None if ticket is None else str(ticket),
                title=str(title or ""),
                bug=bool(bug),
                issue_created_at=created,
                pr_number=None if pr is None else str(pr),
                seen_at=seen,
                split_parent=None if parent is None else str(parent),
                split_parent_at=parent_at,
            )
        )
    return found


def _snapshot_repair_links(
    feeder_rows: list[_FeederLinkRow],
    filing_links: list[tuple[str, str, str]],
    ships_at_cutoff: Mapping[post_ship.Key, float],
    parent_by_ticket: Mapping[tuple[str, str], str],
    cutoff_bound: float | None,
    maturity_seconds: int,
) -> dict[tuple[str, str], str]:
    issue_to_ticket: dict[tuple[str, str], str] = {}
    feeder_by_ticket: dict[tuple[str, str], _FeederLinkRow] = {}
    for item in feeder_rows:
        if item.ticket_id is not None:
            if cutoff_bound is None or item.issue_created_at is None or item.issue_created_at <= cutoff_bound:
                issue_to_ticket.setdefault((item.repo, item.issue), item.ticket_id)
                feeder_by_ticket[(item.repo, item.ticket_id)] = item

    def _creates_cycle(repo: str, child: str, target: str, mapping: Mapping[tuple[str, str], str]) -> bool:
        cur: str | None = target
        seen: set[str] = {child}
        while cur is not None:
            if cur in seen:
                return True
            seen.add(cur)
            cur = mapping.get((repo, cur))
        return False

    repair_of: dict[tuple[str, str], str] = {}
    sources_by_issue: dict[tuple[str, str], set[str]] = defaultdict(set)
    for repo, orig_tid, issue_str in filing_links:
        sources_by_issue[(repo, issue_str)].add(orig_tid)

    for (repo, issue_str), orig_tids in sorted(sources_by_issue.items()):
        repair_tid = issue_to_ticket.get((repo, issue_str))
        if repair_tid is None:
            continue
        candidates = sorted(tid for tid in orig_tids if tid != repair_tid)
        if len(candidates) == 1 and not _creates_cycle(repo, repair_tid, candidates[0], repair_of):
            repair_of[(repo, repair_tid)] = candidates[0]

    for item in feeder_rows:
        if item.ticket_id is None:
            continue
        key = (item.repo, item.ticket_id)
        if key in repair_of or key in parent_by_ticket:
            continue
        if item.issue_created_at is None:
            continue
        if cutoff_bound is not None:
            if item.issue_created_at > cutoff_bound:
                continue
            if item.seen_at is None or item.seen_at > cutoff_bound:
                continue
        fu = post_ship.FollowUp(
            item.repo,
            item.issue,
            item.ticket_id,
            item.title,
            item.bug,
            item.issue_created_at,
            item.pr_number,
            frozenset(),
            item.seen_at,
        )
        if post_ship._kind(fu) not in ("revert", "fix"):
            continue
        refs = post_ship._references(item.title, item.repo)
        if not refs:
            continue
        matched_targets: set[str] = set()
        for orig_key, ship_at in ships_at_cutoff.items():
            if orig_key[0] != item.repo or orig_key[1] == item.ticket_id:
                continue
            if not (ship_at < item.issue_created_at <= ship_at + maturity_seconds):
                continue
            orig_row = feeder_by_ticket.get(orig_key)
            own = {orig_key[1]}
            if orig_row is not None:
                own.add(orig_row.issue)
                if orig_row.pr_number is not None:
                    own.add(orig_row.pr_number)
            if item.issue in own:
                continue
            if own & refs:
                matched_targets.add(orig_key[1])
        if len(matched_targets) == 1:
            target = next(iter(matched_targets))
            if not _creates_cycle(item.repo, item.ticket_id, target, repair_of):
                repair_of[key] = target

    return repair_of


def from_snapshot(
    db: Path,
    projects: Iterable[str] | None = None,
    *,
    since: str | None = None,
    until: str | None = None,
    cutoff: str | None = None,
    allocation_unit: AllocationUnit = "initiative",
    maturity_seconds: int = DEFAULT_MATURITY_SECONDS,
    pricing: Mapping[str, tuple[float, float, float, float]] | None = None,
    until_exclusive: bool = False,
) -> RouteOutcomesReport:
    """Build a route-outcomes report from a standalone read-only factory SQLite snapshot."""
    window = eval_report.metric_window(since, until, until_exclusive=until_exclusive)
    active_pricing = pricing_lib.DEFAULT_PRICING if pricing is None else pricing
    initial_cutoff_bound = _parse_timestamp(cutoff, "cutoff")
    if initial_cutoff_bound is None:
        initial_cutoff_bound = window.until

    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        epoch.register(connection)
        schema = report_measures.snapshot_schema(connection)
        if projects is None:
            selected_projects = _snapshot_projects(connection, schema)
        else:
            selected_projects = []
            for proj in projects:
                norm = _norm_project(proj)
                if norm is None:
                    raise EvalRouteOutcomesError(f"invalid project slug: {proj!r}")
                selected_projects.append(norm)
            selected_projects = sorted(set(selected_projects))

        moves = report_measures.ticket_moves(connection, schema)
        if initial_cutoff_bound is not None:
            moves_at_cutoff = {
                key: bounded
                for key, rows_m in moves.items()
                if (bounded := [m for m in rows_m if m[1] <= initial_cutoff_bound])
            }
        else:
            moves_at_cutoff = moves
        ships_at_cutoff = report_measures.ship_times(moves_at_cutoff)
        raw_telemetry = _read_snapshot_telemetry(connection, schema)
        tables = {str(r[0]) for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        verdicts_by_ticket = eval_report._scorecard_verdicts(connection, tables)
        feeder_tickets = eval_corpus._tickets(connection, schema)
        feeder_links = _snapshot_feeder_links(connection, schema, selected_projects)
        feeder_by_issue: dict[tuple[str, str], _FeederLinkRow] = {
            (item.repo, item.issue): item for item in feeder_links
        }
        current_states = report_measures._current_states(connection, schema)

        job_rows: dict[str, tuple[str, str, str, str, int | None, float | None, str | None]] = {}
        jobs_by_ticket: dict[tuple[str, str], list[str]] = defaultdict(list)
        if {"id", "repo", "ticket_id", "action"} <= schema.get("jobs", set()):
            state_col = "state" if "state" in schema["jobs"] else "NULL"
            attempt_col = "attempt" if "attempt" in schema["jobs"] else "NULL"
            created_col = "epoch(created_at)" if "created_at" in schema["jobs"] else "NULL"
            detail_col = "detail" if "detail" in schema["jobs"] else "NULL"
            for jid, repo, tid, action, state, attempt_no, created, detail in connection.execute(
                f"SELECT id, lower(repo), ticket_id, action, {state_col}, {attempt_col}, {created_col}, {detail_col} "
                f"FROM jobs ORDER BY coalesce({created_col}, 0), id"
            ):
                jid_str, repo_str, tid_str = str(jid), str(repo), str(tid)
                job_rows[jid_str] = (repo_str, tid_str, str(action), str(state or ""), attempt_no, created, detail)
                if repo_str in selected_projects and action in eval_route_trace.ROLES:
                    jobs_by_ticket[(repo_str, tid_str)].append(jid_str)

        raw_followups: list[
            tuple[str, str, str | None, str | None, float | None, float | None, float | None, float | None]
        ] = []
        if "followup_filings" in tables:
            ff_cols = eval_report._columns(connection, "followup_filings")
            if {"repo", "ticket_id", "status"} <= ff_cols:
                has_issue_col = "issue_number" in ff_cols
                issue_col = "issue_number" if has_issue_col else "NULL"
                ff_created_col = "epoch(created_at)" if "created_at" in ff_cols else "NULL"
                ff_filed_col = "epoch(filed_at)" if "filed_at" in ff_cols else "NULL"
                for repo, tid, status, issue_no, created_at, filed_at in connection.execute(
                    f"SELECT lower(repo), ticket_id, status, {issue_col}, {ff_created_col}, {ff_filed_col} FROM followup_filings"
                ):
                    repo_str = str(repo)
                    if repo_str not in selected_projects:
                        continue
                    if status is not None and not (
                        isinstance(status, str) and status.strip().lower() in _FOLLOWUP_ACTIVE_STATUSES
                    ):
                        continue
                    issue_str = None if issue_no is None else str(issue_no)
                    if has_issue_col and issue_str is None:
                        continue
                    feeder_item = feeder_by_issue.get((repo_str, issue_str)) if issue_str is not None else None
                    issue_created = feeder_item.issue_created_at if feeder_item is not None else None
                    issue_seen = feeder_item.seen_at if feeder_item is not None else None
                    raw_followups.append(
                        (repo_str, str(tid), status, issue_str, created_at, filed_at, issue_created, issue_seen)
                    )

        raw_decisions: list[tuple[str, str, str | None, int | None, str | None, str | None, str | None, float | None, bool, int]] = []
        events_observed = False
        if "decisions" in tables:
            dec_cols = eval_report._columns(connection, "decisions")
            if {"repo", "ticket_id"} <= dec_cols:
                events_observed = True
                has_answered_at = "answered_at" in dec_cols
                ans_id_col = "answer_id" if "answer_id" in dec_cols else "NULL"
                pos_col = "position" if "position" in dec_cols else "NULL"
                qid_col = "question_id" if "question_id" in dec_cols else "NULL"
                q_col = "question" if "question" in dec_cols else "NULL"
                answerer_col = "answerer" if "answerer" in dec_cols else "NULL"
                answered_col = "epoch(answered_at)" if has_answered_at else "NULL"
                for idx, (repo, tid, ans_id, pos, qid, qtext, answerer, answered_at) in enumerate(
                    connection.execute(
                        f"SELECT lower(repo), ticket_id, {ans_id_col}, {pos_col}, {qid_col}, {q_col}, "
                        f"{answerer_col}, {answered_col} FROM decisions"
                    )
                ):
                    if str(repo) in selected_projects:
                        raw_decisions.append(
                            (str(repo), str(tid), ans_id, pos, qid, qtext, answerer, answered_at, has_answered_at, idx)
                        )

        raw_escalations: list[tuple[str, str, str | None, str | None, float | None, bool, int]] = []
        if "engine_decisions" in tables:
            eng_cols = eval_report._columns(connection, "engine_decisions")
            if {"repo", "ticket_id", "outcome"} <= eng_cols:
                has_decided_at = "decided_at" in eng_cols
                site_col = "site" if "site" in eng_cols else "NULL"
                subj_col = "subject" if "subject" in eng_cols else "NULL"
                decided_col = "epoch(decided_at)" if has_decided_at else "NULL"
                for idx, (repo, tid, site, subj, decided) in enumerate(
                    connection.execute(
                        f"SELECT lower(repo), ticket_id, {site_col}, {subj_col}, {decided_col} "
                        "FROM engine_decisions WHERE outcome = 'escalated'"
                    )
                ):
                    if str(repo) in selected_projects:
                        raw_escalations.append((str(repo), str(tid), site, subj, decided, has_decided_at, idx))

        findings: list[dict[str, Any]] = []
        if "review_events" in tables:
            rev_cols = schema.get("review_events", set())
            if {"repo", "ticket_id", "comment_id", "outcome"} <= rev_cols:
                adj_col = "adjudication" if "adjudication" in rev_cols else "NULL"
                for repo, tid, cid, outcome, adjudication in connection.execute(
                    f"SELECT lower(repo), ticket_id, comment_id, outcome, {adj_col} FROM review_events"
                ):
                    if str(repo) not in selected_projects:
                        continue
                    if outcome == "overruled-finding":
                        finding: dict[str, Any] = {
                            "repo": str(repo),
                            "ticket": str(tid),
                            "id": str(cid or f"{tid}-overruled"),
                            "outcome": "overruled",
                        }
                        adj = _norm_text(adjudication)
                        if adj is not None and adj.lower() in eval_quality.ADJUDICATIONS:
                            finding["adjudication"] = adj.lower()
                        findings.append(finding)

        non_shipped_trace_jobs = eval_route_trace._jobs(
            connection,
            sorted({jid for key, jids in jobs_by_ticket.items() if key not in ships_at_cutoff for jid in jids}),
        )
        non_shipped_sources: dict[str, dict[str, dict | None]] = {
            proj: eval_route_trace._sources(
                connection,
                {jid: row for jid, row in non_shipped_trace_jobs.items() if job_rows[jid][0] == proj},
                proj,
            )
            for proj in selected_projects
        }

    resolved_since: str | None = since
    resolved_until: str | None = until
    resolved_cutoff: str | None = cutoff
    cohort_by_project: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for project in selected_projects:
        frozen = eval_corpus.cohort(
            db, since, until, cutoff, attempts_for=project, until_exclusive=until_exclusive,
        )
        traced = eval_route_trace.trace(
            db, project, since, until, cutoff, until_exclusive=until_exclusive,
        )
        resolved_since = resolved_since or frozen["since"]
        resolved_until = resolved_until or frozen["until"]
        resolved_cutoff = resolved_cutoff or frozen["cutoff"]
        cohort_by_project[project] = (frozen, traced)

    cutoff_bound = _parse_timestamp(resolved_cutoff, "cutoff")
    if cutoff_bound is not None and cutoff_bound != initial_cutoff_bound:
        moves_at_cutoff = {
            key: bounded
            for key, rows_m in moves.items()
            if (bounded := [m for m in rows_m if m[1] <= cutoff_bound])
        }
        ships_at_cutoff = report_measures.ship_times(moves_at_cutoff)
    telemetry = _aggregate_telemetry(raw_telemetry, active_pricing, cutoff_bound)

    active_at_cutoff = set(moves_at_cutoff)
    parent_by_ticket: dict[tuple[str, str], str] = {}
    for repo, tid, action, _, _, created, detail in job_rows.values():
        if repo not in selected_projects:
            continue
        if cutoff_bound is not None and created is not None and created > cutoff_bound:
            continue
        if created is not None and action in eval_route_trace.ROLES:
            active_at_cutoff.add((repo, tid))
        if not detail:
            continue
        parsed_detail = job_detail.as_object(detail)
        brief = parsed_detail.get("brief_text") if parsed_detail else None
        if isinstance(brief, str):
            parent = split_parent(brief)
            if parent is not None and str(parent) != tid:
                parent_by_ticket[(repo, tid)] = str(parent)
    for item in feeder_links:
        if item.ticket_id is None or item.split_parent in (None, item.ticket_id):
            continue
        if cutoff_bound is None or (
            item.split_parent_at is not None
            and item.split_parent_at <= cutoff_bound
            and (item.issue_created_at is None or item.issue_created_at <= cutoff_bound)
        ):
            parent_by_ticket.setdefault((item.repo, item.ticket_id), item.split_parent)
    split_parent_issues = {
        (repo, parent) for (repo, tid), parent in parent_by_ticket.items() if (repo, tid) in active_at_cutoff
    }
    split_parent_tickets = {
        (item.repo, item.ticket_id)
        for item in feeder_links
        if item.ticket_id is not None and (item.repo, item.issue) in split_parent_issues
    }

    followup_records: list[dict[str, Any]] = []
    active_filing_links: list[tuple[str, str, str]] = []
    for repo, tid, status, issue_str, created_at, filed_at, issue_created, issue_seen in raw_followups:
        if cutoff_bound is not None:
            if any(ts is not None and ts > cutoff_bound for ts in (created_at, filed_at, issue_created)):
                continue
            has_filing_evidence = (
                filed_at is not None
                or issue_created is not None
                or (issue_seen is not None and issue_seen <= cutoff_bound)
            )
        else:
            has_filing_evidence = True
        record_fu: dict[str, Any] = {
            "repo": repo,
            "ticket": tid,
            "status": status,
            "queued_at": created_at,
            "filed_at": filed_at,
            "issue_created_at": issue_created,
            "seen_at": issue_seen,
            "require_dated": True,
        }
        if issue_str is not None:
            record_fu["issue_number"] = issue_str
        followup_records.append(record_fu)
        if has_filing_evidence and issue_str is not None:
            active_filing_links.append((repo, tid, issue_str))

    repair_of_by_ticket = _snapshot_repair_links(
        feeder_links,
        active_filing_links,
        ships_at_cutoff,
        parent_by_ticket,
        cutoff_bound,
        maturity_seconds,
    )

    rows: list[dict[str, Any]] = []
    post_ship_records: list[dict[str, Any]] = []
    verdict_records: list[dict[str, Any]] = []
    included_tickets: set[tuple[str, str]] = set()

    for project in selected_projects:
        frozen, traced = cohort_by_project[project]
        trace_by_key: dict[tuple[str, str, int], dict[str, Any]] = {
            (str(a["ticket_id"]), str(a["role"]), int(a["attempt"])): a for a in traced["attempts"]
        }

        for record in frozen["records"]:
            tid = str(record["ticket_id"])
            included_tickets.add((project, tid))
            post_ship_records.append(record)
            for v in verdicts_by_ticket.get((project, tid), []):
                if cutoff_bound is not None and v.posted is not None and v.posted > cutoff_bound:
                    continue
                verdict_records.append(
                    {
                        "repo": project,
                        "ticket": tid,
                        "round": v.round,
                        "approved": v.approved,
                        "posted_at": v.posted,
                    }
                )
            move_rows = moves_at_cutoff.get((project, tid), [])
            ticket_start = move_rows[0][1] if move_rows else None
            ship_ts = _parse_timestamp(record.get("shipped_at"), "shipped_at")
            repair_target = repair_of_by_ticket.get((project, tid))
            parent_id = None if repair_target is not None else parent_by_ticket.get((project, tid))
            work_kind = "repair" if repair_target is not None else ("split" if parent_id else "primary")

            role_seen: dict[str, int] = defaultdict(int)
            raw_attempts = record.get("attempts", [])
            if not raw_attempts:
                rows.append(
                    {
                        "project": project,
                        "work_key": tid,
                        "parent_id": parent_id,
                        "repair_of": repair_target,
                        "work_kind": work_kind,
                        "risk": record.get("risk"),
                        "task_class": record.get("work_type"),
                        "status": "complete",
                        "started_at": ticket_start,
                        "finished_at": ship_ts,
                        "shipped_at": ship_ts,
                    }
                )
                continue

            for raw_attempt in raw_attempts:
                role = str(raw_attempt["role"])
                role_seen[role] += 1
                pos = role_seen[role]
                traced_attempt = trace_by_key.get((tid, role, pos), {})
                jid = str(raw_attempt["job_id"])
                tel = telemetry.get(jid, {})
                jinfo = job_rows.get(jid)
                jstate = jinfo[3] if jinfo else ""
                jcreated = jinfo[5] if jinfo else None
                if cutoff_bound is not None and jcreated is not None and jcreated > cutoff_bound:
                    continue
                route_state = traced_attempt.get("route", UNKNOWN)
                crossed = bool(tel.get("crossed_cutoff"))
                status = "running" if crossed else ("failed" if jstate == "failed" else "complete")
                started = tel.get("started_at") if tel.get("started_at") is not None else (jcreated or ticket_start)
                finished = None if crossed else (tel.get("finished_at") if tel.get("finished_at") is not None else ship_ts)
                if started is not None and finished is not None and finished < started:
                    finished = started
                rows.append(
                    {
                        "event_id": f"{project}:{tid}:{jid}:{pos}",
                        "project": project,
                        "work_key": tid,
                        "parent_id": parent_id,
                        "repair_of": repair_target,
                        "work_kind": work_kind,
                        "attempt_id": None if jid == UNKNOWN else jid,
                        "role": role,
                        "attempt": pos,
                        "risk": record.get("risk"),
                        "task_class": record.get("work_type"),
                        "requested": traced_attempt.get("requested"),
                        "executed": traced_attempt.get("executed"),
                        "route": route_state,
                        "fallback": route_state == "fallback",
                        "missing_execution": route_state == "missing-execution",
                        "status": status,
                        "harness": tel.get("harness"),
                        "started_at": ticket_start if pos == 1 and ticket_start is not None and (started is None or ticket_start < started) else started,
                        "finished_at": None if crossed else (ship_ts if ship_ts is not None and (finished is None or ship_ts > finished) else finished),
                        "active_seconds": tel.get("elapsed_seconds"),
                        "known_active_seconds": tel.get("known_active_seconds"),
                        "tokens_in": tel.get("tokens_in"),
                        "tokens_cached": tel.get("tokens_cached"),
                        "tokens_cache_write": tel.get("tokens_cache_write"),
                        "tokens_out": tel.get("tokens_out"),
                        "tokens_unknown": tel.get("tokens_unknown"),
                        "known_tokens": tel.get("known_tokens"),
                        "cost_usd": tel.get("cost_usd"),
                        "known_cost_usd": tel.get("known_cost_usd"),
                        "cost_estimated": tel.get("cost_estimated"),
                        "price_unknown": tel.get("price_unknown"),
                        "shipped_at": ship_ts,
                    }
                )

        candidate_non_shipped = sorted(
            {
                key[1]
                for key in (*moves_at_cutoff, *jobs_by_ticket, *current_states)
                if key[0] == project and key not in ships_at_cutoff and key not in included_tickets
            }
        )
        for tid in candidate_non_shipped:
            key = (project, tid)
            if key in split_parent_tickets:
                continue
            f_item = feeder_tickets.get(key)
            f_item_pre_cutoff = f_item is not None and (
                cutoff_bound is None or (f_item.seen_at is not None and f_item.seen_at <= cutoff_bound)
            )
            move_rows = moves_at_cutoff.get(key, [])
            jids = [
                jid
                for jid in jobs_by_ticket.get(key, [])
                if cutoff_bound is None or ((created_at := job_rows[jid][5]) is None or created_at <= cutoff_bound)
            ]
            activity: list[float] = [m[1] for m in move_rows]
            for jid in jids:
                created_at = job_rows[jid][5]
                if created_at is not None:
                    activity.append(created_at)
            if not activity:
                continue
            last_at = max(activity)
            if not window.contains(last_at):
                continue
            if cutoff_bound is not None and last_at > cutoff_bound:
                continue
            fallback_state = "" if moves.get(key) else current_states.get(key, "")
            state_str = (move_rows[-1][0] if move_rows else fallback_state).lower()
            is_lost = state_str in ("abandoned", "refused", "failed", "cancelled", "canceled") or (
                f_item_pre_cutoff and f_item is not None and f_item.state == "abandoned"
            )
            ticket_status = "failed" if is_lost else "pending"
            risk = f_item.risk if (f_item_pre_cutoff and f_item is not None and f_item.risk in VALID_RISKS) else UNKNOWN
            task_class = f_item.work_type if (f_item_pre_cutoff and f_item is not None) else UNKNOWN
            repair_target = repair_of_by_ticket.get(key)
            parent_id = None if repair_target is not None else parent_by_ticket.get(key)
            work_kind = "repair" if repair_target is not None else ("split" if parent_id else "primary")
            ticket_start = min(activity)

            for v in verdicts_by_ticket.get(key, []):
                if cutoff_bound is not None and v.posted is not None and v.posted > cutoff_bound:
                    continue
                verdict_records.append(
                    {
                        "repo": project,
                        "ticket": tid,
                        "round": v.round,
                        "approved": v.approved,
                        "posted_at": v.posted,
                    }
                )

            if not jids:
                rows.append(
                    {
                        "project": project,
                        "work_key": tid,
                        "parent_id": parent_id,
                        "repair_of": repair_target,
                        "work_kind": work_kind,
                        "risk": risk,
                        "task_class": task_class,
                        "status": ticket_status,
                        "started_at": ticket_start,
                        "finished_at": last_at if is_lost else None,
                    }
                )
                continue

            role_seen = defaultdict(int)
            for jid in jids:
                _, _, role, jstate, attempt_no, jcreated, _ = job_rows[jid]
                role_seen[role] += 1
                pos = role_seen[role]
                traced_attempt = eval_route_trace._attempt(
                    tid,
                    role,
                    pos,
                    {"attempt": attempt_no},
                    non_shipped_trace_jobs.get(jid),
                    non_shipped_sources[project],
                )
                tel = telemetry.get(jid, {})
                route_state = traced_attempt.get("route", UNKNOWN)
                started = tel.get("started_at") if tel.get("started_at") is not None else (jcreated or ticket_start)
                raw_finished = tel.get("finished_at")
                finished_after_cutoff = bool(tel.get("crossed_cutoff")) or (
                    cutoff_bound is not None and raw_finished is not None and raw_finished > cutoff_bound
                )
                finished = None if finished_after_cutoff else raw_finished
                if started is not None and finished is not None and finished < started:
                    finished = started
                if is_lost or (jstate == "failed" and not finished_after_cutoff):
                    row_status = "failed"
                elif tel.get("started_at") is not None and finished is None:
                    row_status = "running"
                else:
                    row_status = "pending"
                rows.append(
                    {
                        "event_id": f"{project}:{tid}:{jid}:{pos}",
                        "project": project,
                        "work_key": tid,
                        "parent_id": parent_id,
                        "repair_of": repair_target,
                        "work_kind": work_kind,
                        "attempt_id": jid,
                        "role": role,
                        "attempt": pos,
                        "risk": risk,
                        "task_class": task_class,
                        "requested": traced_attempt.get("requested"),
                        "executed": traced_attempt.get("executed"),
                        "route": route_state,
                        "fallback": route_state == "fallback",
                        "missing_execution": route_state == "missing-execution",
                        "status": row_status,
                        "harness": tel.get("harness"),
                        "started_at": started,
                        "finished_at": finished,
                        "active_seconds": tel.get("elapsed_seconds"),
                        "known_active_seconds": tel.get("known_active_seconds"),
                        "tokens_in": tel.get("tokens_in"),
                        "tokens_cached": tel.get("tokens_cached"),
                        "tokens_cache_write": tel.get("tokens_cache_write"),
                        "tokens_out": tel.get("tokens_out"),
                        "tokens_unknown": tel.get("tokens_unknown"),
                        "known_tokens": tel.get("known_tokens"),
                        "cost_usd": tel.get("cost_usd"),
                        "known_cost_usd": tel.get("known_cost_usd"),
                        "cost_estimated": tel.get("cost_estimated"),
                        "price_unknown": tel.get("price_unknown"),
                    }
                )

    events: list[dict[str, Any]] = []
    for repo, tid, ans_id, pos, qid, qtext, answerer, answered_at, has_answered_at, idx in raw_decisions:
        if cutoff_bound is not None and has_answered_at:
            if answered_at is None or answered_at > cutoff_bound:
                continue
        actor = "bot" if _is_bot_answerer(answerer) else "human"
        kind = "answer" if actor == "bot" else "decision"
        if _norm_text(qid) is not None:
            subject = f"{qid}:{pos if pos is not None else 0}"
        elif _norm_text(ans_id) is not None:
            subject = f"{ans_id}:{pos if pos is not None else 0}"
        else:
            subject = str(qtext or idx)
        events.append(
            {
                "repo": repo,
                "ticket": tid,
                "actor": actor,
                "kind": kind,
                "subject": subject,
            }
        )
    for repo, tid, site, subj, decided, has_decided_at, idx in raw_escalations:
        if cutoff_bound is not None and has_decided_at:
            if decided is None or decided > cutoff_bound:
                continue
        events.append(
            {
                "repo": repo,
                "ticket": tid,
                "actor": "bot",
                "kind": "wake",
                "subject": f"escalated:{site or ''}:{subj or (decided if decided is not None else idx)}",
            }
        )

    return build(
        rows,
        post_ship_records={"records": post_ship_records, "cutoff": resolved_cutoff, "maturity_seconds": maturity_seconds},
        findings=findings,
        events=events,
        followups=followup_records,
        verdicts=verdict_records,
        allocation_unit=allocation_unit,
        since=resolved_since,
        until=resolved_until,
        cutoff=resolved_cutoff,
        maturity_seconds=maturity_seconds,
        pricing=pricing,
        events_observed=events_observed,
    )


def export(report: RouteOutcomesReport, out: Path) -> None:
    out.write_text(json.dumps(report.to_dict(), sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n")


def export_snapshot(
    db: Path,
    out: Path,
    projects: Iterable[str] | None = None,
    *,
    since: str | None = None,
    until: str | None = None,
    cutoff: str | None = None,
    allocation_unit: AllocationUnit = "initiative",
    maturity_seconds: int = DEFAULT_MATURITY_SECONDS,
    pricing: Mapping[str, tuple[float, float, float, float]] | None = None,
) -> RouteOutcomesReport:
    if out.exists() and out.samefile(db):
        raise EvalRouteOutcomesError("--out must differ from --db")
    report = from_snapshot(
        db,
        projects=projects,
        since=since,
        until=until,
        cutoff=cutoff,
        allocation_unit=allocation_unit,
        maturity_seconds=maturity_seconds,
        pricing=pricing,
    )
    export(report, out)
    return report


def controls() -> dict[str, RouteOutcomesReport]:
    """Return built-in complete and missing-data control cohorts for invariant checking."""
    base = 1_700_000_000.0
    cutoff = base + 14 * 86400.0
    complete_rows = [
        {
            "event_id": "ctrl-c-1",
            "project": "control/complete",
            "work_key": "1",
            "risk": "low",
            "task_class": "feature",
            "attempt_id": "ctrl-a-1",
            "role": "build",
            "attempt": 1,
            "assigned_route": "route-steady",
            "executed_route": "route-steady",
            "status": "complete",
            "started_at": base,
            "finished_at": base + 200.0,
            "active_seconds": 80.0,
            "tokens": 3000,
            "cost_usd": 1.00,
            "first_review_verdict": "approve",
            "post_ship_source": "clean-shipped",
            "shipped_at": base + 200.0,
        },
        {
            "event_id": "ctrl-c-2",
            "project": "control/complete",
            "work_key": "2",
            "risk": "low",
            "task_class": "feature",
            "attempt_id": "ctrl-a-2",
            "role": "build",
            "attempt": 1,
            "assigned_route": "route-fast",
            "executed_route": "route-fast",
            "status": "complete",
            "started_at": base,
            "finished_at": base + 80.0,
            "active_seconds": 30.0,
            "tokens": 1200,
            "cost_usd": 0.40,
            "first_review_verdict": "approve",
            "post_ship_source": "regression-fix",
            "shipped_at": base + 80.0,
        },
        {
            "event_id": "ctrl-c-2-rep",
            "project": "control/complete",
            "work_key": "3",
            "work_kind": "repair",
            "repair_of": "2",
            "risk": "low",
            "task_class": "bug-fix",
            "attempt_id": "ctrl-a-3",
            "role": "build",
            "attempt": 1,
            "assigned_route": "route-steady",
            "executed_route": "route-steady",
            "status": "complete",
            "started_at": base + 400.0,
            "finished_at": base + 700.0,
            "active_seconds": 120.0,
            "tokens": 3800,
            "cost_usd": 1.60,
            "post_ship_source": "clean-shipped",
            "shipped_at": base + 700.0,
        },
    ]
    complete_findings = [
        {"repo": "control/complete", "ticket": "1", "id": "f-1", "round": 1, "outcome": "fixed"},
        {
            "repo": "control/complete",
            "ticket": "2",
            "id": "f-2",
            "round": 1,
            "outcome": "overruled",
            "adjudication": "false-positive",
        },
    ]
    complete_events = [
        {"repo": "control/complete", "ticket": "2", "actor": "human", "kind": "decision", "subject": "repair-route"},
    ]
    complete_followups = [
        {"repo": "control/complete", "ticket": "2", "status": "filed", "created_at": base + 200.0},
    ]
    complete_report = build(
        complete_rows,
        findings=complete_findings,
        events=complete_events,
        followups=complete_followups,
        cutoff=cutoff,
    )

    missing_rows = [
        {
            "event_id": "ctrl-m-1",
            "project": "control/missing",
            "work_key": "1",
            "risk": "low",
            "task_class": "feature",
            "attempt_id": "ctrl-ma-1",
            "role": "build",
            "attempt": 1,
            "assigned_route": "route-unpriced",
            "executed_route": "route-unpriced",
            "harness": "unpriced-harness",
            "status": "complete",
            "started_at": cutoff - 2 * 86400.0 - 60.0,
            "finished_at": cutoff - 2 * 86400.0,
            "active_seconds": 30.0,
            "tokens_in": 4000,
            "tokens_out": 1000,
            "cost_usd": None,
            "first_review_verdict": "approve",
            "post_ship_source": "clean-shipped",
            "shipped_at": cutoff - 2 * 86400.0,
        },
        {
            "event_id": "ctrl-m-2",
            "project": "control/missing",
            "work_key": "2",
            "risk": "low",
            "task_class": "feature",
            "attempt_id": "ctrl-ma-2",
            "role": "build",
            "attempt": 1,
            "assigned_route": "route-unpriced",
            "executed_route": "route-unpriced",
            "status": "failed",
            "started_at": base,
            "finished_at": base + 90.0,
            "active_seconds": None,
            "tokens": None,
            "tokens_unknown": 1,
            "cost_usd": None,
        },
    ]
    missing_report = build(missing_rows, cutoff=cutoff, events_observed=False)
    return {"complete": complete_report, "missing_data": missing_report}


def _fmt_opt(value: float | None, *, prefix: str = "", suffix: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{prefix}{value:g}{suffix}"


def _render_row(label: str, summary: OutcomeSummary) -> str:
    vd = summary.verified_deliveries_per_assigned_unit
    esc = summary.mature_confirmed_escapes
    fb = summary.false_blocks
    return " | ".join(
        [
            label,
            str(summary.effective_units),
            f"{vd.numerator}/{vd.denominator} (p:{vd.pending},u:{vd.unadjudicated})",
            f"{summary.first_approval_without_followup.numerator}/{summary.first_approval_with_followup.numerator}",
            f"{esc.numerator}/{esc.denominator}",
            f"{fb.numerator}/{fb.denominator}",
            str(summary.human_decisions.human_decisions),
            f"{_fmt_opt(summary.wall_time.p50_seconds, suffix='s')}/{_fmt_opt(summary.wall_time.p90_seconds, suffix='s')}",
            f"{_fmt_opt(summary.active_time.p50_seconds, suffix='s')}/{_fmt_opt(summary.active_time.p90_seconds, suffix='s')}",
            _fmt_opt(summary.costs.cost_per_verified_delivery_usd, prefix="$"),
        ]
    )


def render(report: RouteOutcomesReport) -> str:
    lines = [
        "scope | units | verified/assigned | first_ok/with_fu | escapes | false_blocks | human_dec | wall_p50/p90 | active_p50/p90 | usd/verified"
    ]
    for route, group in sorted(report.by_assigned_route.items()):
        lines.append(_render_row(f"assigned:{route}", group))
    for path, group in sorted(report.by_executed_path.items()):
        lines.append(_render_row(f"actual:{path}", group))
    for seg_key, seg in sorted(report.by_segment.items()):
        lines.append(_render_row(f"segment:{seg_key}", seg.overall))
    lines.append(_render_row("overall", report.overall))
    lines.append(
        f"reconciled={'true' if report.reconciliation.reconciled else 'false'} "
        f"rows={report.reconciliation.source_rows} "
        f"attempts={report.reconciliation.source_distinct_attempts} "
        f"known_usd=${report.reconciliation.known_cost_usd:.4f}"
    )
    return "\n".join(lines) + "\n"
