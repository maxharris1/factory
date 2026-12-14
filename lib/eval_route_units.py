from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal

from lib.experiment_spec import (
    ALLOCATION_UNITS,
    AllocationUnit,
    AssignmentSubject,
    ExperimentSpecError,
    allocation_key_for,
)
from lib.types import repo_slug

UnitStatus = Literal["complete", "pending", "lost", "unknown"]
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

_COMPLETE_STATUSES = frozenset({"complete", "completed", "delivered", "merged", "done", "passed", "succeeded"})
_PENDING_STATUSES = frozenset({"pending", "incomplete", "assigned", "queued", "running", "active", "in_progress", "open"})
_LOST_STATUSES = frozenset({"lost", "abandoned", "failed", "cancelled", "canceled", "refused", "dropped", "timed_out", "error"})
_UNKNOWN_STATUSES = frozenset({"", "unknown", "unadjudicated", "immature", "missing", "undated", "executed"})

_EXECUTED_STATUSES = frozenset(
    {
        "executed",
        "running",
        "active",
        "in_progress",
        "complete",
        "completed",
        "delivered",
        "merged",
        "done",
        "passed",
        "succeeded",
        "failed",
        "timed_out",
        "error",
    }
)
_ATTEMPT_STATUSES = _EXECUTED_STATUSES | _LOST_STATUSES
_STATUS_RANK = {
    "": 0,
    "unknown": 0,
    "unadjudicated": 0,
    "immature": 0,
    "missing": 0,
    "undated": 0,
    "assigned": 1,
    "queued": 2,
    "open": 2,
    "pending": 2,
    "incomplete": 2,
    "running": 3,
    "active": 3,
    "in_progress": 3,
    "executed": 4,
    "failed": 5,
    "timed_out": 5,
    "error": 5,
    "cancelled": 6,
    "canceled": 6,
    "refused": 6,
    "dropped": 6,
    "abandoned": 6,
    "lost": 6,
    "passed": 7,
    "done": 7,
    "succeeded": 7,
    "completed": 7,
    "complete": 7,
    "delivered": 8,
    "merged": 8,
}

_UNRESOLVED_TOKENS = frozenset({"unknown", "unresolved", "missing", "none", "null", "tbd", "?"})
_REQUIRES_PARENT_KINDS = frozenset({"sibling", "split", "repair", "followup", "follow-up"})
_SPLIT_PARENT_KINDS = frozenset({"split-parent", "split_parent"})
_REPAIR_KINDS = frozenset({"repair", "followup", "follow-up"})
_WORK_KINDS = frozenset({"primary", "retry"}) | _REQUIRES_PARENT_KINDS | _SPLIT_PARENT_KINDS


class EvalRouteUnitsError(ValueError):
    """Raised when route-unit inputs violate schema or replay invariants."""


@dataclass(frozen=True)
class UnitCounts:
    assigned: int = 0
    executed: int = 0
    complete: int = 0
    pending: int = 0
    lost: int = 0
    unknown: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class CostTotals:
    distinct_attempts: int = 0
    cost_usd: float = 0.0
    cost_usd_missing: int = 0
    tokens: int = 0
    tokens_missing: int = 0
    active_seconds: float = 0.0
    active_seconds_missing: int = 0
    queue_seconds: float = 0.0
    queue_seconds_missing: int = 0

    @property
    def cost_complete(self) -> bool:
        return self.distinct_attempts > 0 and self.cost_usd_missing == 0

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "cost_complete": self.cost_complete}


@dataclass(frozen=True)
class RouteRow:
    project: str | None = None
    work_key: str | int | None = None
    initiative_id: str | None = None
    parent_id: str | int | None = None
    repair_of: str | int | None = None
    parent_unresolved: bool = False
    unsettled_split: bool = False
    work_kind: str = "primary"
    event_id: str | int | None = None
    attempt_id: str | int | None = None
    attempt: int = 1
    role: str | None = None
    at: float | int | None = None
    assigned_route: str | None = None
    assigned_arm: str | None = None
    executed_route: str | None = None
    fallback: bool = False
    executed: bool | None = None
    status: str | None = None
    cost_usd: float | None = None
    tokens: int | None = None
    tokens_in: int | None = None
    tokens_cached: int | None = None
    tokens_out: int | None = None
    active_seconds: float | None = None
    queue_seconds: float | None = None


@dataclass(frozen=True)
class UnresolvedRow:
    reason: str
    project: str | None
    work_key: str | None
    event_id: str | None
    attempt_id: str | None

    def to_dict(self) -> dict[str, str | None]:
        return asdict(self)


@dataclass(frozen=True)
class RouteUnit:
    unit_id: str
    project: str
    allocation_key: str
    assigned: bool
    assigned_route: str | None
    assigned_arm: str | None
    executed: bool
    executed_routes: tuple[str, ...]
    executed_path: str
    fell_back: bool
    status: UnitStatus
    work_keys: tuple[str, ...]
    distinct_attempts: int
    retries: int
    repairs: int
    costs: CostTotals

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "executed_routes": list(self.executed_routes),
            "work_keys": list(self.work_keys),
            "costs": self.costs.to_dict(),
        }


@dataclass(frozen=True)
class GroupSummary:
    effective_units: int
    counts: UnitCounts
    costs: CostTotals
    fallback_units: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_units": self.effective_units,
            "counts": self.counts.to_dict(),
            "costs": self.costs.to_dict(),
            "fallback_units": self.fallback_units,
        }


@dataclass(frozen=True)
class RouteUnitsReport:
    allocation_unit: AllocationUnit
    effective_units: int
    counts: UnitCounts
    costs: CostTotals
    units: tuple[RouteUnit, ...]
    by_project: dict[str, GroupSummary]
    by_assigned_route: dict[str, GroupSummary]
    by_executed_path: dict[str, GroupSummary]
    unresolved: tuple[UnresolvedRow, ...]
    duplicate_events_ignored: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "allocation_unit": self.allocation_unit,
            "effective_units": self.effective_units,
            "counts": self.counts.to_dict(),
            "costs": self.costs.to_dict(),
            "units": [unit.to_dict() for unit in self.units],
            "by_project": {key: group.to_dict() for key, group in self.by_project.items()},
            "by_assigned_route": {key: group.to_dict() for key, group in self.by_assigned_route.items()},
            "by_executed_path": {key: group.to_dict() for key, group in self.by_executed_path.items()},
            "unresolved": [row.to_dict() for row in self.unresolved],
            "duplicate_events_ignored": self.duplicate_events_ignored,
        }


@dataclass(frozen=True)
class _NormalizedRow:
    project_raw: str | None
    project: str | None
    work_key: str | None
    initiative_id: str | None
    initiative_invalid: bool
    parent_id: str | None
    parent_invalid: bool
    repair_of: str | None
    repair_invalid: bool
    parent_unresolved: bool
    unsettled_split: bool
    work_kind: str
    event_id: str | None
    attempt_id: str | None
    attempt: int
    role: str | None
    at: float | None
    assigned_route: str | None
    assigned_arm: str | None
    executed_route: str | None
    fallback: bool
    executed: bool | None
    raw_status: str
    status: UnitStatus
    cost_usd: float | None
    tokens: int | None
    active_seconds: float | None
    queue_seconds: float | None


@dataclass(frozen=True)
class _AttemptSummary:
    key: tuple[str, ...]
    work_key: str
    role: str | None
    is_repair: bool
    is_split_parent: bool
    is_retry: bool
    attempt_num: int
    fallback: bool
    first_at: float | None
    status_rank: int
    executed_routes: tuple[str, ...]
    cost_usd: float | None
    tokens: int | None
    active_seconds: float | None
    queue_seconds: float | None
    tiebreak: tuple[Any, ...]


@dataclass(frozen=True)
class _AssignmentCandidate:
    work_is_repair: bool
    work_is_split_parent: bool
    is_referenced_parent: bool
    has_present_parent: bool
    is_retry: bool
    attempt: int
    fallback: bool
    status_rank: int
    at: float | None
    assigned_route: str | None
    assigned_arm: str | None
    tiebreak: tuple[Any, ...]


def _first_present(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _opt_bool(value: object, field: str, *, allow_none: bool = False) -> bool | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, bool):
        raise EvalRouteUnitsError(f"{field} must be a boolean")
    return value


def _opt_non_negative_float(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise EvalRouteUnitsError(f"{field} must be a finite non-negative number")
    return float(value)


def _opt_finite_float(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise EvalRouteUnitsError(f"{field} must be a finite number")
    return float(value)


def _opt_non_negative_int(value: object, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EvalRouteUnitsError(f"{field} must be a non-negative integer")
    return value


def _parse_attempt_number(value: object) -> int:
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EvalRouteUnitsError("attempt must be an integer >= 1")
    return value


def _opt_clean_text(value: object, field: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise EvalRouteUnitsError(f"{field} must be a string or integer")
    text = str(value).strip()
    if not text:
        return None
    if _CONTROL.search(text) is not None:
        raise EvalRouteUnitsError(f"{field} must not contain control characters")
    return text


def _opt_known_route(value: object, field: str) -> str | None:
    text = _opt_clean_text(value, field)
    if text is None or text.lower() in _UNRESOLVED_TOKENS:
        return None
    return text


def _parse_identity_token(value: object) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None, True
    text = str(value).strip()
    if not text:
        return None, False
    if _CONTROL.search(text) is not None or text.lower() in _UNRESOLVED_TOKENS:
        return None, True
    return text, False


def _is_valid_project(text: str) -> bool:
    try:
        repo_slug(text)
    except ValueError:
        return False
    return True


def _parse_project(value: object) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, str):
        return str(value), None
    text = value.strip()
    if not text or text.lower() in _UNRESOLVED_TOKENS or not _is_valid_project(text):
        return text or None, None
    return text.lower(), text.lower()


def _parse_status(value: object) -> tuple[str, UnitStatus]:
    if value is None:
        return "", "unknown"
    if not isinstance(value, str):
        raise EvalRouteUnitsError(f"unknown status: {value!r}")
    raw = value.strip().lower()
    if raw in _COMPLETE_STATUSES:
        return raw, "complete"
    if raw in _PENDING_STATUSES:
        return raw, "pending"
    if raw in _LOST_STATUSES:
        return raw, "lost"
    if raw in _UNKNOWN_STATUSES:
        return raw, "unknown"
    raise EvalRouteUnitsError(f"unknown status: {value!r}")


def _normalize_row(raw: RouteRow | Mapping[str, Any]) -> _NormalizedRow:
    if isinstance(raw, RouteRow):
        data: Mapping[str, Any] = raw.__dict__
    elif isinstance(raw, Mapping):
        data = raw
    else:
        raise EvalRouteUnitsError("each row must be a RouteRow or mapping")

    project_raw, project = _parse_project(_first_present(data, "project", "repo"))
    work_key, _ = _parse_identity_token(_first_present(data, "work_key", "ticket_id", "ticket", "work_id"))
    initiative_id, initiative_invalid = _parse_identity_token(_first_present(data, "initiative_id", "initiative"))
    parent_id, parent_invalid = _parse_identity_token(_first_present(data, "parent_id", "parent"))
    repair_of, repair_invalid = _parse_identity_token(data.get("repair_of"))

    work_kind_raw = _first_present(data, "work_kind", "kind", "relation", default="primary")
    work_kind = (_opt_clean_text(work_kind_raw, "work_kind") or "primary").lower()
    if work_kind not in _WORK_KINDS:
        raise EvalRouteUnitsError(f"unknown work_kind: {work_kind_raw!r}")
    raw_status, status = _parse_status(data.get("status"))

    tokens = _opt_non_negative_int(data.get("tokens"), "tokens")
    tokens_in = _opt_non_negative_int(data.get("tokens_in"), "tokens_in")
    _opt_non_negative_int(data.get("tokens_cached"), "tokens_cached")
    tokens_out = _opt_non_negative_int(data.get("tokens_out"), "tokens_out")
    if tokens is None and (tokens_in is not None or tokens_out is not None):
        tokens = (tokens_in or 0) + (tokens_out or 0)

    return _NormalizedRow(
        project_raw=project_raw,
        project=project,
        work_key=work_key,
        initiative_id=initiative_id,
        initiative_invalid=initiative_invalid,
        parent_id=parent_id,
        parent_invalid=parent_invalid,
        repair_of=repair_of,
        repair_invalid=repair_invalid,
        parent_unresolved=bool(_opt_bool(data.get("parent_unresolved", False), "parent_unresolved")),
        unsettled_split=bool(_opt_bool(data.get("unsettled_split", False), "unsettled_split")),
        work_kind=work_kind,
        event_id=_opt_clean_text(_first_present(data, "event_id", "id"), "event_id"),
        attempt_id=_opt_clean_text(_first_present(data, "attempt_id", "job_id"), "attempt_id"),
        attempt=_parse_attempt_number(data.get("attempt")),
        role=_opt_clean_text(data.get("role"), "role"),
        at=_opt_finite_float(data.get("at"), "at"),
        assigned_route=_opt_known_route(_first_present(data, "assigned_route", "route"), "assigned_route"),
        assigned_arm=_opt_known_route(_first_present(data, "assigned_arm", "arm"), "assigned_arm"),
        executed_route=_opt_known_route(data.get("executed_route"), "executed_route"),
        fallback=bool(_opt_bool(data.get("fallback", False), "fallback")),
        executed=_opt_bool(data.get("executed"), "executed", allow_none=True),
        raw_status=raw_status,
        status=status,
        cost_usd=_opt_non_negative_float(data.get("cost_usd"), "cost_usd"),
        tokens=tokens,
        active_seconds=_opt_non_negative_float(_first_present(data, "active_seconds", "elapsed_seconds"), "active_seconds"),
        queue_seconds=_opt_non_negative_float(data.get("queue_seconds"), "queue_seconds"),
    )


def _deduplicate(rows: Iterable[RouteRow | Mapping[str, Any]]) -> tuple[list[_NormalizedRow], int]:
    by_event_id: dict[str, _NormalizedRow] = {}
    anonymous: set[_NormalizedRow] = set()
    unique: list[_NormalizedRow] = []
    duplicates = 0
    for raw in rows:
        row = _normalize_row(raw)
        if row.event_id is not None:
            existing = by_event_id.get(row.event_id)
            if existing is None:
                by_event_id[row.event_id] = row
                unique.append(row)
            elif existing == row:
                duplicates += 1
            else:
                raise EvalRouteUnitsError(f"replayed event {row.event_id!r} differs from its first copy")
        elif row in anonymous:
            duplicates += 1
        else:
            anonymous.add(row)
            unique.append(row)
    return unique, duplicates


def _is_retry_row(row: _NormalizedRow) -> bool:
    return row.attempt > 1 or row.work_kind == "retry"


def _is_repair_row(row: _NormalizedRow) -> bool:
    return row.work_kind in _REPAIR_KINDS or row.repair_of is not None


def _row_tiebreak_key(row: _NormalizedRow) -> tuple[Any, ...]:
    return (
        row.work_key or "",
        row.role or "",
        row.work_kind,
        row.attempt,
        row.fallback,
        -1 if row.executed is None else int(row.executed),
        row.raw_status,
        row.attempt_id or "",
        row.event_id or "",
        row.assigned_route or "",
        row.assigned_arm or "",
        row.executed_route or "",
        row.cost_usd is None,
        row.cost_usd if row.cost_usd is not None else 0.0,
        row.tokens is None,
        row.tokens if row.tokens is not None else 0,
        row.active_seconds is None,
        row.active_seconds if row.active_seconds is not None else 0.0,
        row.queue_seconds is None,
        row.queue_seconds if row.queue_seconds is not None else 0.0,
        row.at is None,
        row.at if row.at is not None else 0.0,
    )


def _row_sort_key(row: _NormalizedRow) -> tuple[Any, ...]:
    return (
        row.at is None,
        row.at if row.at is not None else 0.0,
        row.attempt,
        _STATUS_RANK.get(row.raw_status, 0),
        _row_tiebreak_key(row),
    )


def _is_effective_fallback_row(
    row: _NormalizedRow,
    *,
    fallback_routes: set[str],
    fallback_min_at: float | None,
    has_fallback_active_or_complete: bool,
    has_fallback_lost: bool,
    has_non_fallback_executed_lost: bool,
) -> bool:
    if row.fallback:
        return True
    if row.raw_status == "assigned":
        return False
    is_executed_lost = row.raw_status in _LOST_STATUSES and row.raw_status in _EXECUTED_STATUSES
    if row.executed_route is not None:
        if row.executed_route not in fallback_routes:
            return False
        if row.at is not None and fallback_min_at is not None and row.at < fallback_min_at:
            return False
        if is_executed_lost and not has_fallback_lost:
            return False
        return True
    if row.at is not None and fallback_min_at is not None:
        if row.at < fallback_min_at:
            return False
        if is_executed_lost and not has_fallback_lost:
            return False
        return True
    if row.raw_status in _COMPLETE_STATUSES and has_fallback_active_or_complete:
        return True
    if (
        row.raw_status in _LOST_STATUSES
        and not is_executed_lost
        and has_fallback_lost
        and not has_non_fallback_executed_lost
    ):
        return True
    return False


def _annotate_tier_fallback(tier: list[_NormalizedRow]) -> list[tuple[_NormalizedRow, bool]]:
    fallback_rows = [r for r in tier if r.fallback]
    if not fallback_rows:
        return [(r, False) for r in tier]
    fallback_routes = {r.executed_route for r in fallback_rows if r.executed_route is not None}
    fallback_min_at = min((r.at for r in fallback_rows if r.at is not None), default=None)
    has_fallback_active_or_complete = any(
        r.raw_status in _PENDING_STATUSES or r.raw_status in _COMPLETE_STATUSES or r.raw_status == "executed"
        for r in fallback_rows
    )
    has_fallback_lost = any(r.raw_status in _LOST_STATUSES for r in fallback_rows)
    has_non_fallback_executed_lost = any(
        not r.fallback
        and r.raw_status in _LOST_STATUSES
        and r.raw_status in _EXECUTED_STATUSES
        and (r.executed_route is None or r.executed_route not in fallback_routes)
        for r in tier
    )
    return [
        (
            r,
            _is_effective_fallback_row(
                r,
                fallback_routes=fallback_routes,
                fallback_min_at=fallback_min_at,
                has_fallback_active_or_complete=has_fallback_active_or_complete,
                has_fallback_lost=has_fallback_lost,
                has_non_fallback_executed_lost=has_non_fallback_executed_lost,
            ),
        )
        for r in tier
    ]


def _order_same_role_rows_annotated(rows: list[_NormalizedRow]) -> list[tuple[_NormalizedRow, bool]]:
    tiers: dict[tuple[bool, int], list[_NormalizedRow]] = defaultdict(list)
    for row in rows:
        tiers[(_is_retry_row(row), row.attempt)].append(row)
    ordered: list[tuple[_NormalizedRow, bool]] = []
    for tier_key in sorted(tiers):
        annotated = _annotate_tier_fallback(tiers[tier_key])
        if all(row.at is not None for row, _ in annotated):
            annotated.sort(
                key=lambda item: (
                    item[0].at,
                    item[1],
                    _STATUS_RANK.get(item[0].raw_status, 0),
                    item[0].fallback,
                    _row_tiebreak_key(item[0]),
                )
            )
        else:
            annotated.sort(
                key=lambda item: (
                    item[1],
                    _STATUS_RANK.get(item[0].raw_status, 0),
                    item[0].at is None,
                    item[0].at if item[0].at is not None else 0.0,
                    item[0].fallback,
                    _row_tiebreak_key(item[0]),
                )
            )
        ordered.extend(annotated)
    return ordered


def _order_same_role_rows(rows: list[_NormalizedRow]) -> list[_NormalizedRow]:
    return [row for row, _ in _order_same_role_rows_annotated(rows)]


def _latest_work_status(rows: list[_NormalizedRow]) -> UnitStatus:
    by_role: dict[str, list[_NormalizedRow]] = defaultdict(list)
    for row in rows:
        by_role[row.role or ""].append(row)
    latest_per_role = [_order_same_role_rows(group)[-1] for group in by_role.values()]
    if len(latest_per_role) == 1:
        return latest_per_role[0].status
    if all(row.at is not None for row in latest_per_role):
        latest_per_role.sort(
            key=lambda row: (
                row.at,
                _STATUS_RANK.get(row.raw_status, 0),
                _row_tiebreak_key(row),
            )
        )
    else:
        latest_per_role.sort(
            key=lambda row: (
                _is_retry_row(row),
                row.attempt,
                row.fallback,
                _STATUS_RANK.get(row.raw_status, 0),
                row.at is None,
                row.at if row.at is not None else 0.0,
                _row_tiebreak_key(row),
            )
        )
    return latest_per_role[-1].status


def _record_unresolved(
    bucket: dict[tuple[Any, ...], UnresolvedRow],
    reason: str,
    row: _NormalizedRow,
) -> None:
    if row.project is not None and row.work_key is not None:
        key: tuple[Any, ...] = (reason, row.project, row.work_key)
    else:
        key = (
            reason,
            row.project_raw or "",
            row.work_key or "",
            row.attempt_id or row.event_id or _row_sort_key(row),
        )
    entry = UnresolvedRow(reason, row.project or row.project_raw, row.work_key, row.event_id, row.attempt_id)
    existing = bucket.get(key)
    if existing is None or (entry.event_id or "", entry.attempt_id or "") < (existing.event_id or "", existing.attempt_id or ""):
        bucket[key] = entry


def _resolve_identities(
    rows: list[_NormalizedRow],
    allocation_unit: AllocationUnit,
) -> tuple[dict[tuple[str, str], list[_NormalizedRow]], tuple[UnresolvedRow, ...]]:
    unresolved: dict[tuple[Any, ...], UnresolvedRow] = {}
    candidates: list[_NormalizedRow] = []
    node_unresolved_reason: dict[tuple[str, str], str] = {}

    for row in rows:
        if row.project is None:
            _record_unresolved(unresolved, "missing-project", row)
            continue
        if row.work_key is None:
            _record_unresolved(unresolved, "missing-identity", row)
            continue
        if row.initiative_invalid:
            node_unresolved_reason.setdefault((row.project, row.work_key), "missing-identity")
            _record_unresolved(unresolved, "missing-identity", row)
            continue
        if row.parent_unresolved or row.parent_invalid or row.repair_invalid:
            node_unresolved_reason.setdefault((row.project, row.work_key), "unresolved-parent")
            _record_unresolved(unresolved, "unresolved-parent", row)
            continue
        candidates.append(row)

    direct_parents: dict[tuple[str, str], set[str]] = defaultdict(set)
    node_requires_parent: set[tuple[str, str]] = set()
    own_initiatives: dict[tuple[str, str], set[str]] = defaultdict(set)
    repair_parent_claims: list[tuple[tuple[str, str], str, str, str, str | None]] = []

    for row in candidates:
        assert row.project is not None and row.work_key is not None
        node = (row.project, row.work_key)
        if row.work_kind in _REQUIRES_PARENT_KINDS:
            node_requires_parent.add(node)
        has_repair_parent_claim = (
            row.repair_of is not None and row.parent_id is not None and row.parent_id != row.repair_of
        )
        if row.repair_of is not None:
            if row.repair_of == row.work_key:
                node_unresolved_reason.setdefault(node, "parent-cycle")
            else:
                direct_parents[node].add(row.repair_of)
            if has_repair_parent_claim:
                assert row.parent_id is not None
                repair_parent_claims.append((node, row.project, row.repair_of, row.parent_id, row.initiative_id))
        elif row.parent_id is not None:
            if row.parent_id == row.work_key:
                if row.work_kind in _REQUIRES_PARENT_KINDS:
                    node_unresolved_reason.setdefault(node, "parent-cycle")
            else:
                direct_parents[node].add(row.parent_id)
        if row.initiative_id is not None and not has_repair_parent_claim:
            own_initiatives[node].add(row.initiative_id)

    parents: dict[tuple[str, str], str] = {}
    for node, targets in direct_parents.items():
        if len(targets) > 1:
            node_unresolved_reason.setdefault(node, "conflicting-parent")
        else:
            parents[node] = next(iter(targets))

    def _trace(
        project: str,
        start: str,
        extra_parents: Mapping[tuple[str, str], str] | None = None,
    ) -> tuple[str | None, str | None]:
        cur = start
        visited: set[str] = set()
        while True:
            node = (project, cur)
            if node in node_unresolved_reason:
                return None, node_unresolved_reason[node]
            if cur in visited:
                return None, "parent-cycle"
            visited.add(cur)
            if node in parents:
                cur = parents[node]
                continue
            if extra_parents is not None and node in extra_parents:
                cur = extra_parents[node]
                continue
            return cur, None

    base_tree_initiatives: dict[tuple[str, str], set[str]] = defaultdict(set)
    for node, inits in own_initiatives.items():
        if not inits or node in node_unresolved_reason:
            continue
        root, err = _trace(node[0], node[1])
        if root is not None and err is None:
            base_tree_initiatives[(node[0], root)] |= inits

    implied_candidates: dict[tuple[str, str], set[str]] = defaultdict(set)
    for node, project, repair_of, parent_id, row_init in repair_parent_claims:
        if node in node_unresolved_reason:
            continue
        target_node = (project, repair_of)
        if target_node in node_unresolved_reason or target_node in parents:
            continue
        parent_root, parent_err = _trace(project, parent_id)
        if parent_err is not None or parent_root is None:
            continue
        cur = parent_id
        seen: set[str] = set()
        creates_cycle = False
        while cur not in seen:
            if cur == node[1] or cur == repair_of:
                creates_cycle = True
                break
            seen.add(cur)
            nxt = parents.get((project, cur))
            if nxt is None:
                break
            cur = nxt
        if creates_cycle:
            continue
        merged_inits = set(base_tree_initiatives.get(target_node, set())) | set(
            base_tree_initiatives.get((project, parent_root), set())
        )
        if row_init is not None:
            merged_inits.add(row_init)
        if len(merged_inits) > 1:
            continue
        implied_candidates[target_node].add(parent_id)

    implied_parents: dict[tuple[str, str], str] = {
        target_node: next(iter(targets))
        for target_node, targets in implied_candidates.items()
        if len(targets) == 1
    }
    if implied_parents:
        cyclic_implied = {
            target_node
            for target_node in implied_parents
            if _trace(target_node[0], target_node[1], implied_parents)[1] == "parent-cycle"
        }
        for target_node in cyclic_implied:
            implied_parents.pop(target_node, None)

    for node in node_requires_parent:
        if node in node_unresolved_reason:
            continue
        root, err = _trace(node[0], node[1], implied_parents)
        if err is not None:
            continue
        if root == node[1] and (allocation_unit == "parent" or not own_initiatives.get(node)):
            node_unresolved_reason[node] = "unresolved-parent"

    while True:
        added_conflict = False
        for node, project, repair_of, parent_id, _ in repair_parent_claims:
            if node in node_unresolved_reason:
                continue
            repair_root, repair_err = _trace(project, repair_of, implied_parents)
            if repair_err is not None:
                continue
            parent_root, parent_err = _trace(project, parent_id, implied_parents)
            if parent_err is not None or parent_root != repair_root:
                node_unresolved_reason[node] = "conflicting-parent"
                added_conflict = True
        if not added_conflict:
            break

    resolved_roots: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    for row in candidates:
        assert row.project is not None and row.work_key is not None
        node = (row.project, row.work_key)
        if node not in resolved_roots:
            resolved_roots[node] = _trace(row.project, row.work_key, implied_parents)

    link_valid_rows: list[tuple[_NormalizedRow, str]] = []
    for row in candidates:
        assert row.project is not None and row.work_key is not None
        root, reason = resolved_roots[(row.project, row.work_key)]
        if reason is not None or root is None:
            _record_unresolved(unresolved, reason or "unresolved-parent", row)
            continue
        link_valid_rows.append((row, root))

    component_initiatives: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row, root in link_valid_rows:
        assert row.project is not None
        if row.initiative_id is not None:
            component_initiatives[(row.project, root)].add(row.initiative_id)

    grouped: dict[tuple[str, str], list[_NormalizedRow]] = defaultdict(list)
    for row, root in link_valid_rows:
        assert row.project is not None
        initiatives = component_initiatives.get((row.project, root), set())
        if len(initiatives) > 1:
            _record_unresolved(unresolved, "conflicting-initiative", row)
            continue
        initiative_id = next(iter(initiatives)) if initiatives else None
        try:
            allocation_key = allocation_key_for(
                allocation_unit,
                AssignmentSubject(
                    repo=row.project,
                    ticket_id=root,
                    parent_id=root,
                    initiative_id=initiative_id,
                ),
            )
        except ExperimentSpecError:
            _record_unresolved(unresolved, "missing-identity", row)
            continue
        grouped[(row.project, allocation_key)].append(row)

    ordered_unresolved = tuple(
        sorted(
            unresolved.values(),
            key=lambda item: (
                item.reason,
                item.project or "",
                item.work_key or "",
                item.event_id or "",
                item.attempt_id or "",
            ),
        )
    )
    return grouped, ordered_unresolved


def _is_attempt_row(row: _NormalizedRow) -> bool:
    return (
        row.attempt_id is not None
        or row.executed_route is not None
        or row.executed is True
        or row.cost_usd is not None
        or row.tokens is not None
        or row.active_seconds is not None
        or row.queue_seconds is not None
        or row.attempt > 1
        or row.work_kind == "retry"
        or row.raw_status in _ATTEMPT_STATUSES
    )


def _row_has_any_usage(row: _NormalizedRow) -> bool:
    return row.cost_usd is not None or row.tokens is not None or row.active_seconds is not None


def _row_has_positive_usage(row: _NormalizedRow) -> bool:
    return (
        (row.cost_usd is not None and row.cost_usd > 0)
        or (row.tokens is not None and row.tokens > 0)
        or (row.active_seconds is not None and row.active_seconds > 0)
    )


def _event_executed(row: _NormalizedRow) -> bool:
    if row.executed is True:
        return True
    if row.executed is False:
        return _row_has_positive_usage(row)
    return (
        row.executed_route is not None
        or _row_has_positive_usage(row)
        or row.raw_status in _EXECUTED_STATUSES
    )


def _starts_new_anonymous_attempt(prev_events: list[_NormalizedRow], event: _NormalizedRow) -> bool:
    prev = prev_events[-1]
    if _is_retry_row(event) != _is_retry_row(prev):
        return True
    prev_routes = {e.executed_route for e in prev_events if e.executed_route is not None}
    route_conflict = (
        event.executed_route is not None and bool(prev_routes) and event.executed_route not in prev_routes
    )
    prev_has_usage = any(_row_has_any_usage(e) for e in prev_events)
    event_has_usage = _row_has_any_usage(event)
    prev_has_positive_usage = any(_row_has_positive_usage(e) for e in prev_events)
    event_has_positive_usage = _row_has_positive_usage(event)
    prev_any_fallback = any(e.fallback for e in prev_events)
    same_timestamp = prev.at is not None and event.at is not None and prev.at == event.at
    if prev.raw_status in _LOST_STATUSES:
        if event.raw_status not in _LOST_STATUSES:
            return True
        if route_conflict:
            return True
        if (
            any(e.raw_status in _EXECUTED_STATUSES for e in prev_events)
            and event.raw_status in _EXECUTED_STATUSES
            and prev_has_usage
            and event_has_usage
            and not same_timestamp
        ):
            return True
        return False
    if prev.raw_status in _COMPLETE_STATUSES:
        if event.raw_status not in _COMPLETE_STATUSES:
            return True
        if route_conflict:
            return True
        return False
    if prev_has_positive_usage and event_has_positive_usage:
        if route_conflict:
            return True
        if event.fallback and not prev_any_fallback and not (
            event.executed_route is not None and event.executed_route in prev_routes
        ):
            return True
    return False


def _can_join_attempt_id(base_events: list[_NormalizedRow], row: _NormalizedRow) -> bool:
    combined = _order_same_role_rows([*base_events, row])
    for idx in range(1, len(combined)):
        if _starts_new_anonymous_attempt(combined[:idx], combined[idx]):
            return False
    for attr in ("cost_usd", "tokens", "active_seconds", "queue_seconds"):
        try:
            _merge_metric(combined, attr)
        except EvalRouteUnitsError:
            return False
    return True


def _merge_metric(events: list[_NormalizedRow], attr: str) -> Any:
    chosen: Any = None
    chosen_at: float | None = None
    for event in events:
        value = getattr(event, attr)
        if value is None:
            continue
        if chosen is not None and event.at == chosen_at and value != chosen:
            raise EvalRouteUnitsError(f"conflicting {attr} on attempt {event.attempt_id or event.work_key!r}")
        chosen = value
        chosen_at = event.at
    return chosen


def _summarize_attempts(rows: list[_NormalizedRow]) -> list[_AttemptSummary]:
    by_id: dict[str, list[_NormalizedRow]] = defaultdict(list)
    anon_rows: list[_NormalizedRow] = []
    for row in rows:
        if not _is_attempt_row(row):
            continue
        if row.attempt_id is not None:
            by_id[row.attempt_id].append(row)
        else:
            anon_rows.append(row)

    numbered_ids: dict[tuple[str, str, int], set[str]] = defaultdict(set)
    role_attempt_ids: dict[tuple[str, str, bool, int], set[str]] = defaultdict(set)
    explicitly_numbered_roles: set[tuple[str, str]] = set()
    for attempt_id, events in by_id.items():
        for event in events:
            role_key = (event.work_key or "", event.role or "")
            role_attempt_ids[(role_key[0], role_key[1], _is_retry_row(event), event.attempt)].add(attempt_id)
            if event.attempt > 1:
                explicitly_numbered_roles.add(role_key)
                numbered_ids[(role_key[0], role_key[1], event.attempt)].add(attempt_id)

    base_events_by_id = {attempt_id: list(events) for attempt_id, events in by_id.items()}
    by_anon: dict[tuple[str, str, int], list[_NormalizedRow]] = defaultdict(list)
    for row in anon_rows:
        role_key = (row.work_key or "", row.role or "")
        if row.attempt > 1:
            explicitly_numbered_roles.add(role_key)
            matching_ids = numbered_ids.get((role_key[0], role_key[1], row.attempt))
            if matching_ids is not None and len(matching_ids) == 1:
                by_id[next(iter(matching_ids))].append(row)
                continue
        else:
            matching_ids = role_attempt_ids.get((role_key[0], role_key[1], _is_retry_row(row), row.attempt))
            if matching_ids:
                compatible = [aid for aid in matching_ids if _can_join_attempt_id(base_events_by_id[aid], row)]
                if len(compatible) == 1:
                    by_id[compatible[0]].append(row)
                    continue
        by_anon[(role_key[0], role_key[1], row.attempt)].append(row)

    grouped_attempts: list[tuple[tuple[str, ...], list[_NormalizedRow]]] = []
    for attempt_id, events in by_id.items():
        grouped_attempts.append((("id", attempt_id), _order_same_role_rows(events)))
    for (work_key, role, attempt_num), events in by_anon.items():
        ordered_bucket = _order_same_role_rows(events)
        if attempt_num > 1:
            key = ("work", work_key, role, str(attempt_num), "1", "0")
            grouped_attempts.append((key, ordered_bucket))
            continue
        has_numbered_retries = (work_key, role) in explicitly_numbered_roles
        chunks: list[list[_NormalizedRow]] = []
        for event in ordered_bucket:
            if not chunks:
                chunks.append([event])
            elif (
                has_numbered_retries
                and not _is_retry_row(event)
                and not _is_retry_row(chunks[-1][-1])
                and not (chunks[-1][-1].raw_status in _LOST_STATUSES and event.raw_status not in _LOST_STATUSES)
                and not (
                    event.executed_route is not None
                    and any(e.executed_route is not None for e in chunks[-1])
                    and event.executed_route not in {e.executed_route for e in chunks[-1] if e.executed_route is not None}
                )
            ):
                chunks[-1].append(event)
            elif _starts_new_anonymous_attempt(chunks[-1], event):
                chunks.append([event])
            else:
                chunks[-1].append(event)
        for idx, chunk in enumerate(chunks):
            chunk_is_retry = any(_is_retry_row(e) for e in chunk)
            key = ("work", work_key, role, str(attempt_num), "1" if chunk_is_retry else "0", str(idx))
            grouped_attempts.append((key, chunk))

    summaries: list[_AttemptSummary] = []
    for key, ordered in grouped_attempts:
        executed_events = [e for e in ordered if _event_executed(e)]
        if not executed_events:
            continue
        first = ordered[0]
        executed_routes = tuple(dict.fromkeys(e.executed_route for e in executed_events if e.executed_route is not None))
        usage_events = [e for e in ordered if e.executed is not False or _row_has_positive_usage(e)]
        first_at = min((e.at for e in ordered if e.at is not None), default=None)
        summaries.append(
            _AttemptSummary(
                key=key,
                work_key=first.work_key or "",
                role=first.role,
                is_repair=any(_is_repair_row(e) for e in ordered),
                is_split_parent=any(e.work_kind in _SPLIT_PARENT_KINDS for e in ordered),
                is_retry=any(_is_retry_row(e) for e in ordered),
                attempt_num=min(e.attempt for e in ordered),
                fallback=any(e.fallback for e in ordered),
                first_at=first_at,
                status_rank=_STATUS_RANK.get(first.raw_status, 0),
                executed_routes=executed_routes,
                cost_usd=_merge_metric(usage_events, "cost_usd"),
                tokens=_merge_metric(usage_events, "tokens"),
                active_seconds=_merge_metric(usage_events, "active_seconds"),
                queue_seconds=_merge_metric(ordered, "queue_seconds"),
                tiebreak=_row_tiebreak_key(first),
            )
        )
    if all(item.first_at is not None for item in summaries):
        summaries.sort(
            key=lambda item: (
                item.first_at,
                item.is_repair,
                not item.is_split_parent,
                item.is_retry,
                item.attempt_num,
                item.fallback,
                item.tiebreak,
                item.key,
            )
        )
    else:
        summaries.sort(
            key=lambda item: (
                item.is_repair,
                not item.is_split_parent,
                item.is_retry,
                item.attempt_num,
                item.fallback,
                item.first_at is None,
                item.first_at if item.first_at is not None else 0.0,
                item.status_rank,
                item.tiebreak,
                item.key,
            )
        )
    return summaries


def _sum_attempt_costs(attempts: list[_AttemptSummary]) -> CostTotals:
    ordered = sorted(attempts, key=lambda item: (item.work_key, item.key))
    costs = [a.cost_usd for a in ordered if a.cost_usd is not None]
    tokens = [a.tokens for a in ordered if a.tokens is not None]
    active = [a.active_seconds for a in ordered if a.active_seconds is not None]
    queued = [a.queue_seconds for a in ordered if a.queue_seconds is not None]
    total = len(ordered)
    return CostTotals(
        distinct_attempts=total,
        cost_usd=round(math.fsum(costs), 6) if costs else 0.0,
        cost_usd_missing=total - len(costs),
        tokens=sum(tokens),
        tokens_missing=total - len(tokens),
        active_seconds=round(math.fsum(active), 6) if active else 0.0,
        active_seconds_missing=total - len(active),
        queue_seconds=round(math.fsum(queued), 6) if queued else 0.0,
        queue_seconds_missing=total - len(queued),
    )


def _select_original_assignment(
    rows: list[_NormalizedRow],
    by_work: Mapping[str, list[_NormalizedRow]],
) -> tuple[str | None, str | None]:
    candidates = [row for row in rows if row.assigned_route is not None or row.assigned_arm is not None]
    if not candidates:
        return None, None

    present_keys = set(by_work)
    work_is_repair: dict[str, bool] = {}
    work_is_split_parent: dict[str, bool] = {}
    work_has_present_parent: dict[str, bool] = {}
    referenced_parents: set[str] = set()

    for wk, members in by_work.items():
        work_is_repair[wk] = any(_is_repair_row(r) for r in members)
        work_is_split_parent[wk] = any(r.work_kind in _SPLIT_PARENT_KINDS for r in members)

    for wk, members in by_work.items():
        has_present = False
        if not work_is_repair[wk]:
            for r in members:
                if r.parent_id is not None and r.parent_id != wk:
                    referenced_parents.add(r.parent_id)
                    if r.parent_id in present_keys:
                        has_present = True
        else:
            for r in members:
                if r.repair_of is not None and r.repair_of != wk and work_is_repair.get(r.repair_of, False):
                    referenced_parents.add(r.repair_of)
                    if r.repair_of in present_keys:
                        has_present = True
        work_has_present_parent[wk] = has_present

    by_attempt_group: dict[tuple[Any, ...], list[_NormalizedRow]] = defaultdict(list)
    for row in candidates:
        group_key: tuple[Any, ...] = (row.work_key or "", row.role or "", _is_retry_row(row), row.attempt)
        by_attempt_group[group_key].append(row)

    grouped_candidates: list[_AssignmentCandidate] = []
    for group_rows in by_attempt_group.values():
        ordered_annotated = _order_same_role_rows_annotated(group_rows)
        ordered = [row for row, _ in ordered_annotated]
        first, first_fallback = ordered_annotated[0]
        wk = first.work_key or ""
        grouped_candidates.append(
            _AssignmentCandidate(
                work_is_repair=work_is_repair.get(wk, _is_repair_row(first)),
                work_is_split_parent=work_is_split_parent.get(wk, first.work_kind in _SPLIT_PARENT_KINDS),
                is_referenced_parent=wk in referenced_parents,
                has_present_parent=work_has_present_parent.get(wk, False),
                is_retry=_is_retry_row(first),
                attempt=first.attempt,
                fallback=first_fallback,
                status_rank=_STATUS_RANK.get(first.raw_status, 0),
                at=first.at,
                assigned_route=next((r.assigned_route for r in ordered if r.assigned_route is not None), None),
                assigned_arm=next((r.assigned_arm for r in ordered if r.assigned_arm is not None), None),
                tiebreak=_row_tiebreak_key(first),
            )
        )

    tiers: dict[tuple[bool, bool, int], list[_AssignmentCandidate]] = defaultdict(list)
    for cand in grouped_candidates:
        tiers[(cand.work_is_repair, cand.is_retry, cand.attempt)].append(cand)
    pool: list[_AssignmentCandidate] = []
    for tier_key in sorted(tiers):
        tier = tiers[tier_key]
        if all(cand.at is not None for cand in tier):
            tier.sort(
                key=lambda cand: (
                    cand.at,
                    cand.fallback,
                    not cand.work_is_split_parent,
                    not cand.is_referenced_parent,
                    cand.has_present_parent,
                    cand.status_rank,
                    cand.tiebreak,
                )
            )
        else:
            tier.sort(
                key=lambda cand: (
                    cand.fallback,
                    not cand.work_is_split_parent,
                    not cand.is_referenced_parent,
                    cand.has_present_parent,
                    cand.status_rank,
                    cand.at is None,
                    cand.at if cand.at is not None else 0.0,
                    cand.tiebreak,
                )
            )
        pool.extend(tier)
    first_cand = pool[0]
    assigned_route = first_cand.assigned_route
    assigned_arm = first_cand.assigned_arm
    if assigned_route is None:
        assigned_route = next((cand.assigned_route for cand in pool if cand.assigned_route is not None), None)
    if assigned_arm is None:
        assigned_arm = next((cand.assigned_arm for cand in pool if cand.assigned_arm is not None), None)
    return assigned_route, assigned_arm


def _build_unit(project: str, allocation_key: str, rows: list[_NormalizedRow]) -> RouteUnit:
    ordered = sorted(rows, key=_row_sort_key)
    by_work: dict[str, list[_NormalizedRow]] = defaultdict(list)
    for row in ordered:
        assert row.work_key is not None
        by_work[row.work_key].append(row)

    assigned_route, assigned_arm = _select_original_assignment(ordered, by_work)
    assigned = (
        assigned_route is not None
        or assigned_arm is not None
        or any(row.raw_status == "assigned" for row in ordered)
    )

    attempts = _summarize_attempts(ordered)
    executed_routes = tuple(dict.fromkeys(route for attempt in attempts for route in attempt.executed_routes))
    executed = bool(attempts)
    fell_back = any(row.fallback for row in ordered) or (
        assigned_route is not None and any(route != assigned_route for route in executed_routes)
    )

    split_parents = {
        work_key
        for work_key, members in by_work.items()
        if any(row.work_kind in _SPLIT_PARENT_KINDS for row in members)
    }
    required_keys = [work_key for work_key in sorted(by_work) if work_key not in split_parents]
    evaluated_keys = required_keys or sorted(by_work)

    item_statuses = {work_key: _latest_work_status(by_work[work_key]) for work_key in evaluated_keys}
    unsettled = any(row.unsettled_split for row in ordered)
    if not required_keys:
        if any(status == "lost" for status in item_statuses.values()):
            unit_status: UnitStatus = "lost"
        elif unsettled or any(status in ("pending", "complete") for status in item_statuses.values()):
            unit_status = "pending"
        else:
            unit_status = "unknown"
    elif unsettled or any(status == "pending" for status in item_statuses.values()):
        unit_status = "pending"
    elif all(item_statuses[work_key] == "complete" for work_key in required_keys):
        unit_status = "complete"
    elif any(status == "lost" for status in item_statuses.values()):
        unit_status = "lost"
    else:
        unit_status = "unknown"

    attempts_by_work_role: dict[tuple[str, str], list[_AttemptSummary]] = defaultdict(list)
    for attempt in attempts:
        attempts_by_work_role[(attempt.work_key, attempt.role or "")].append(attempt)
    retries = sum(
        len(group) - (1 if any(not attempt.is_retry for attempt in group) else 0)
        for group in attempts_by_work_role.values()
    )
    repairs = sum(
        1
        for members in by_work.values()
        if any(row.work_kind in _REPAIR_KINDS or row.repair_of is not None for row in members)
    )

    return RouteUnit(
        unit_id=f"{project}::{allocation_key}",
        project=project,
        allocation_key=allocation_key,
        assigned=assigned,
        assigned_route=assigned_route,
        assigned_arm=assigned_arm,
        executed=executed,
        executed_routes=executed_routes,
        executed_path=" -> ".join(executed_routes) if executed_routes else "none",
        fell_back=fell_back,
        status=unit_status,
        work_keys=tuple(sorted(by_work)),
        distinct_attempts=len(attempts),
        retries=retries,
        repairs=repairs,
        costs=_sum_attempt_costs(attempts),
    )


def _summarize_group(units: list[RouteUnit], *, extra_unknown: int = 0) -> GroupSummary:
    counts = UnitCounts(
        assigned=sum(unit.assigned for unit in units),
        executed=sum(unit.executed for unit in units),
        complete=sum(unit.status == "complete" for unit in units),
        pending=sum(unit.status == "pending" for unit in units),
        lost=sum(unit.status == "lost" for unit in units),
        unknown=sum(unit.status == "unknown" for unit in units) + extra_unknown,
    )
    ordered = sorted(units, key=lambda unit: unit.unit_id)
    costs = CostTotals(
        distinct_attempts=sum(unit.costs.distinct_attempts for unit in ordered),
        cost_usd=round(math.fsum(unit.costs.cost_usd for unit in ordered), 6),
        cost_usd_missing=sum(unit.costs.cost_usd_missing for unit in ordered),
        tokens=sum(unit.costs.tokens for unit in ordered),
        tokens_missing=sum(unit.costs.tokens_missing for unit in ordered),
        active_seconds=round(math.fsum(unit.costs.active_seconds for unit in ordered), 6),
        active_seconds_missing=sum(unit.costs.active_seconds_missing for unit in ordered),
        queue_seconds=round(math.fsum(unit.costs.queue_seconds for unit in ordered), 6),
        queue_seconds_missing=sum(unit.costs.queue_seconds_missing for unit in ordered),
    )
    return GroupSummary(
        effective_units=len(ordered),
        counts=counts,
        costs=costs,
        fallback_units=sum(unit.fell_back for unit in ordered),
    )


def build(
    rows: Iterable[RouteRow | Mapping[str, Any]],
    *,
    allocation_unit: AllocationUnit = "initiative",
) -> RouteUnitsReport:
    """Group route events into project-scoped independent work units."""
    if allocation_unit not in ALLOCATION_UNITS:
        raise EvalRouteUnitsError(f"allocation_unit must be one of {', '.join(ALLOCATION_UNITS)}")

    unique_rows, duplicate_events_ignored = _deduplicate(rows)
    grouped, unresolved = _resolve_identities(unique_rows, allocation_unit)
    units = tuple(
        _build_unit(project, allocation_key, members)
        for (project, allocation_key), members in sorted(grouped.items())
    )

    by_project_units: dict[str, list[RouteUnit]] = defaultdict(list)
    by_assigned_units: dict[str, list[RouteUnit]] = defaultdict(list)
    by_executed_units: dict[str, list[RouteUnit]] = defaultdict(list)
    for unit in units:
        by_project_units[unit.project].append(unit)
        by_assigned_units[unit.assigned_route or "unknown"].append(unit)
        by_executed_units[unit.executed_path].append(unit)

    unresolved_by_project: dict[str, int] = defaultdict(int)
    for item in unresolved:
        if item.project is not None and _is_valid_project(item.project):
            unresolved_by_project[item.project] += 1

    project_keys = sorted(set(by_project_units) | set(unresolved_by_project))
    by_project = {
        project: _summarize_group(
            by_project_units.get(project, []),
            extra_unknown=unresolved_by_project.get(project, 0),
        )
        for project in project_keys
    }
    by_assigned_route = {
        route: _summarize_group(members) for route, members in sorted(by_assigned_units.items())
    }
    by_executed_path = {
        path: _summarize_group(members) for path, members in sorted(by_executed_units.items())
    }
    overall = _summarize_group(list(units), extra_unknown=len(unresolved))

    return RouteUnitsReport(
        allocation_unit=allocation_unit,
        effective_units=overall.effective_units,
        counts=overall.counts,
        costs=overall.costs,
        units=units,
        by_project=by_project,
        by_assigned_route=by_assigned_route,
        by_executed_path=by_executed_path,
        unresolved=unresolved,
        duplicate_events_ignored=duplicate_events_ignored,
    )


def _render_row(label: str, group: GroupSummary) -> str:
    c = group.counts
    return " | ".join(
        [
            label,
            str(group.effective_units),
            str(c.assigned),
            str(c.executed),
            str(c.complete),
            str(c.pending),
            str(c.lost),
            str(c.unknown),
            f"${group.costs.cost_usd:.4f}",
        ]
    )


def render(report: RouteUnitsReport) -> str:
    lines = ["scope | units | assigned | executed | complete | pending | lost | unknown | cost_usd"]
    for project, group in sorted(report.by_project.items()):
        lines.append(_render_row(project, group))
    for route, group in sorted(report.by_assigned_route.items()):
        lines.append(_render_row(f"route:{route}", group))
    total_group = GroupSummary(report.effective_units, report.counts, report.costs)
    lines.append(_render_row("total", total_group))
    return "\n".join(lines) + "\n"
