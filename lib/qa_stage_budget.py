"""Read-only per-stage time budgets for QA lanes, chosen from a frozen, versioned policy."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal, get_args

from lib.brief.qa import LaneKind
from lib.qa_lane_progress import Attempt, Milestone

Stratum = Literal["first", "retry"]
Source = Literal["fixed", "shadow", "history"]
RecordStatus = Literal["completed", "missing", "interrupted", "timed-out", "open"]
ProductOutcome = Literal["pass", "fail"]
CheckState = Literal["abstained", "past-deadline", "no-warning-window", "within-budget", "over-budget"]

_WILDCARDS = frozenset({"", "*", "any", "all", "default"})
_ENTRY_KEYS = frozenset({
    "project", "provider", "stage", "lane_role", "stratum", "scope", "profile",
    "fixed_seconds", "shadow_seconds", "history",
})
_HISTORY_KEYS = frozenset({"percentile", "min_support", "min_coverage"})
_ASSUMPTIONS = {
    "censoring": "non-completed units rank above every completed wait",
    "grouping": "one unit per lane run: its earliest visible completion, else its latest visible status",
    "visibility": "records count only as visible before the cutoff; later completions count as open",
    "evaluated-work": "excluded",
}


class PolicyError(ValueError):
    pass


def stratum_of(attempt: Attempt) -> Stratum:
    return "first" if attempt.attempt == 1 else "retry"


@dataclass(frozen=True)
class Transition:
    start: Milestone
    end: Milestone

    def __post_init__(self) -> None:
        if not isinstance(self.start, Milestone) or not isinstance(self.end, Milestone) or self.end <= self.start:
            raise ValueError("transition must move forward between milestones")

    @property
    def label(self) -> str:
        return f"{self.start.name}>{self.end.name}"


@dataclass(frozen=True)
class HistoryRule:
    percentile: Fraction
    min_support: int
    min_coverage: Fraction


@dataclass(frozen=True)
class EntryKey:
    project: str
    provider: str
    stage: Transition
    lane_role: LaneKind
    stratum: Stratum
    scope: str | None
    profile: str | None


@dataclass(frozen=True)
class BudgetEntry:
    key: EntryKey
    fixed_seconds: float | None = None
    shadow_seconds: float | None = None
    history: HistoryRule | None = None


@dataclass(frozen=True)
class BudgetPolicy:
    name: str
    version: int
    digest: str
    entries: tuple[BudgetEntry, ...]

    def identity(self) -> dict[str, object]:
        return {"name": self.name, "version": self.version, "digest": self.digest}


def _label(raw: Mapping[str, object], field: str, *, optional: bool = False) -> str | None:
    value = raw.get(field)
    if value is None and optional:
        return None
    if not isinstance(value, str) or value.strip().lower() in _WILDCARDS:
        raise PolicyError(f"ambiguous {field}")
    return value


def _seconds(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError(f"{field} must be a number")
    if not math.isfinite(value) or value <= 0:
        raise PolicyError(f"{field} must be positive and finite")
    return float(value)


def _fraction(value: object, field: str, *, closed: bool) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PolicyError(f"{field} must be a finite number")
    result = Fraction(str(value))
    if not (0 < result < 1 or (closed and result == 1)):
        raise PolicyError(f"{field} out of range")
    return result


def _history(raw: object) -> HistoryRule:
    if not isinstance(raw, Mapping) or set(raw) != _HISTORY_KEYS:
        raise PolicyError("history needs exactly percentile, min_support and min_coverage")
    support = raw["min_support"]
    if isinstance(support, bool) or not isinstance(support, int) or support < 1:
        raise PolicyError("min_support must be a positive integer")
    return HistoryRule(
        percentile=_fraction(raw["percentile"], "percentile", closed=False),
        min_support=support,
        min_coverage=_fraction(raw["min_coverage"], "min_coverage", closed=True),
    )


def _stage(raw: object) -> Transition:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise PolicyError("stage must name two milestones")
    try:
        return Transition(Milestone[raw[0]], Milestone[raw[1]])
    except (KeyError, TypeError, ValueError):
        raise PolicyError("stage must move forward between known milestones") from None


def _entry(raw: object) -> BudgetEntry:
    if not isinstance(raw, Mapping) or not set(raw) <= _ENTRY_KEYS:
        raise PolicyError("entry has unknown fields")
    lane_role = raw.get("lane_role")
    if lane_role not in get_args(LaneKind):
        raise PolicyError("ambiguous lane_role")
    stratum = raw.get("stratum")
    if stratum not in get_args(Stratum):
        raise PolicyError("ambiguous stratum")
    key = EntryKey(
        project=_label(raw, "project"),
        provider=_label(raw, "provider"),
        stage=_stage(raw.get("stage")),
        lane_role=lane_role,
        stratum=stratum,
        scope=_label(raw, "scope", optional=True),
        profile=_label(raw, "profile", optional=True),
    )
    fixed = None if raw.get("fixed_seconds") is None else _seconds(raw["fixed_seconds"], "fixed_seconds")
    shadow = None if raw.get("shadow_seconds") is None else _seconds(raw["shadow_seconds"], "shadow_seconds")
    history = None if raw.get("history") is None else _history(raw["history"])
    if fixed is not None and (shadow is not None or history is not None):
        raise PolicyError("ambiguous entry: a fixed budget cannot carry a shadow or history budget")
    if fixed is None and shadow is None and history is None:
        raise PolicyError("entry declares no budget")
    return BudgetEntry(key, fixed, shadow, history)


def _base(key: EntryKey) -> tuple[object, ...]:
    return (key.project, key.provider, key.stage, key.lane_role, key.stratum)


def parse_policy(raw: Mapping[str, object]) -> BudgetPolicy:
    if not isinstance(raw, Mapping) or set(raw) != {"name", "version", "entries"}:
        raise PolicyError("policy needs exactly name, version and entries")
    name, version, raw_entries = raw["name"], raw["version"], raw["entries"]
    if not isinstance(name, str) or not name:
        raise PolicyError("policy name missing")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise PolicyError("policy version must be a positive integer")
    if not isinstance(raw_entries, (list, tuple)):
        raise PolicyError("entries must be a list")
    entries = tuple(_entry(item) for item in raw_entries)
    seen: set[EntryKey] = set()
    splits: dict[tuple[object, ...], tuple[bool, bool]] = {}
    for entry in entries:
        if entry.key in seen:
            raise PolicyError("conflicting entries for the same key")
        seen.add(entry.key)
        split = (entry.key.scope is not None, entry.key.profile is not None)
        if splits.setdefault(_base(entry.key), split) != split:
            raise PolicyError("ambiguous entries: scope or profile split is not declared consistently")
    canonical = json.dumps(
        {"name": name, "version": version, "entries": raw_entries}, sort_keys=True, separators=(",", ":")
    )
    return BudgetPolicy(name, version, hashlib.sha256(canonical.encode()).hexdigest()[:16], entries)


@dataclass(frozen=True)
class TransitionRecord:
    attempt: Attempt
    project: str
    lane_role: LaneKind
    stage: Transition
    status: RecordStatus
    started_at: float
    visible_at: float
    ended_at: float | None = None
    product: ProductOutcome | None = None
    scope: str | None = None
    profile: str | None = None

    def __post_init__(self) -> None:
        if self.status not in get_args(RecordStatus):
            raise ValueError("invalid record status")
        times = [self.started_at, self.visible_at] + ([] if self.ended_at is None else [self.ended_at])
        if any(isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) for t in times):
            raise ValueError("record times must be finite")
        if (self.status == "completed") != (self.ended_at is not None):
            raise ValueError("only completed records carry an end time")
        if self.ended_at is not None and not self.started_at <= self.ended_at <= self.visible_at:
            raise ValueError("completed record times out of order")


@dataclass(frozen=True)
class BudgetQuery:
    project: str
    attempt: Attempt
    lane_role: LaneKind
    stage: Transition
    cutoff: float
    scope: str | None = None
    profile: str | None = None


@dataclass(frozen=True)
class Support:
    units: int
    completed: int
    passes: int
    product_failures: int
    timed_out: int
    interrupted: int
    open: int
    missing: int
    grouped_records: int
    coverage: Fraction | None

    def report(self) -> dict[str, object]:
        return {
            "units": self.units,
            "completed": self.completed,
            "passes": self.passes,
            "product_failures": self.product_failures,
            "timed_out": self.timed_out,
            "interrupted": self.interrupted,
            "open": self.open,
            "missing": self.missing,
            "grouped_records": self.grouped_records,
            "coverage": None if self.coverage is None else round(float(self.coverage), 4),
        }


@dataclass(frozen=True)
class BudgetDecision:
    policy: Mapping[str, object]
    provider: str
    stage: Transition
    lane_role: LaneKind
    stratum: Stratum
    reason: str
    seconds: float | None = None
    source: Source | None = None
    entry: BudgetEntry | None = None
    support: Support | None = None
    history_reason: str | None = None
    cutoff: float | None = None

    @property
    def abstained(self) -> bool:
        return self.seconds is None

    @property
    def experimental(self) -> bool:
        return self.source == "shadow"

    def report(self) -> dict[str, object]:
        assumptions: dict[str, object] = {}
        if self.entry is not None and self.entry.history is not None:
            rule = self.entry.history
            assumptions = {
                **_ASSUMPTIONS,
                "percentile": str(rule.percentile),
                "min_support": rule.min_support,
                "min_coverage": str(rule.min_coverage),
                "cutoff": self.cutoff,
            }
        split = [] if self.entry is None else [
            name for name, value in (("scope", self.entry.key.scope), ("profile", self.entry.key.profile))
            if value is not None
        ]
        return {
            "policy": dict(self.policy),
            "provider": self.provider,
            "stage": self.stage.label,
            "lane_role": self.lane_role,
            "stratum": self.stratum,
            "split": split,
            "seconds": self.seconds,
            "source": self.source,
            "experimental": self.experimental,
            "reason": self.reason,
            "history_reason": self.history_reason,
            "support": None if self.support is None else self.support.report(),
            "assumptions": assumptions,
        }


def _select(policy: BudgetPolicy, query: BudgetQuery) -> BudgetEntry | str:
    base = (query.project, query.attempt.runner, query.stage, query.lane_role, stratum_of(query.attempt))
    candidates = [entry for entry in policy.entries if _base(entry.key) == base]
    if not candidates:
        return "no-entry"
    scoped, profiled = candidates[0].key.scope is not None, candidates[0].key.profile is not None
    if scoped and query.scope is None:
        return "scope-missing"
    if profiled and query.profile is None:
        return "profile-missing"
    for entry in candidates:
        if (not scoped or entry.key.scope == query.scope) and (not profiled or entry.key.profile == query.profile):
            return entry
    return "no-entry"


def _as_of(record: TransitionRecord, cutoff: float) -> RecordStatus | None:
    if record.started_at >= cutoff:
        return None
    return record.status if record.visible_at < cutoff else "open"


def _fit(
    key: EntryKey, rule: HistoryRule, query: BudgetQuery, records: Iterable[TransitionRecord],
) -> tuple[float | None, str, Support]:
    evaluated = (query.attempt.lane_id, query.attempt.run_id)
    units: dict[tuple[str, str], list[tuple[float, RecordStatus, TransitionRecord]]] = {}
    for record in records:
        work = (record.attempt.lane_id, record.attempt.run_id)
        if (
            work == evaluated
            or record.project != key.project
            or record.attempt.runner != key.provider
            or record.stage != key.stage
            or record.lane_role != key.lane_role
            or stratum_of(record.attempt) != key.stratum
            or (key.scope is not None and record.scope != key.scope)
            or (key.profile is not None and record.profile != key.profile)
        ):
            continue
        status = _as_of(record, query.cutoff)
        if status is not None:
            units.setdefault(work, []).append((min(record.visible_at, query.cutoff), status, record))
    waits: list[float] = []
    statuses: list[RecordStatus] = []
    products: list[ProductOutcome | None] = []
    for observations in units.values():
        completed = [record for _, status, record in observations if status == "completed"]
        if completed:
            first = min(completed, key=lambda r: (r.visible_at, r.started_at, r.ended_at))
            statuses.append("completed")
            waits.append(first.ended_at - first.started_at)
            products.append(first.product)
        else:
            statuses.append(max((visible, status) for visible, status, _ in observations)[1])
    total = len(units)
    support = Support(
        units=total,
        completed=len(waits),
        passes=products.count("pass"),
        product_failures=products.count("fail"),
        timed_out=statuses.count("timed-out"),
        interrupted=statuses.count("interrupted"),
        open=statuses.count("open"),
        missing=statuses.count("missing"),
        grouped_records=sum(len(o) for o in units.values()) - total,
        coverage=Fraction(len(waits), total) if total else None,
    )
    if not total:
        return None, "no-history", support
    if len(waits) < rule.min_support:
        return None, "insufficient-support", support
    if support.coverage < rule.min_coverage:
        return None, "inadequate-coverage", support
    rank = math.ceil(rule.percentile * total)
    if rank > len(waits):
        return None, "percentile-unidentifiable", support
    return sorted(waits)[rank - 1], "history-percentile", support


def decide(policy: BudgetPolicy, query: BudgetQuery, records: Iterable[TransitionRecord] = ()) -> BudgetDecision:
    common = {
        "policy": policy.identity(),
        "provider": query.attempt.runner,
        "stage": query.stage,
        "lane_role": query.lane_role,
        "stratum": stratum_of(query.attempt),
    }
    selected = _select(policy, query)
    if isinstance(selected, str):
        return BudgetDecision(**common, reason=selected)
    if selected.fixed_seconds is not None:
        return BudgetDecision(**common, reason="fixed", seconds=selected.fixed_seconds, source="fixed", entry=selected)
    if selected.history is None:
        return BudgetDecision(
            **common, reason="shadow", seconds=selected.shadow_seconds, source="shadow", entry=selected,
        )
    seconds, reason, support = _fit(selected.key, selected.history, query, records)
    if seconds is not None:
        return BudgetDecision(
            **common, reason=reason, seconds=seconds, source="history", entry=selected,
            support=support, cutoff=query.cutoff,
        )
    if selected.shadow_seconds is not None:
        return BudgetDecision(
            **common, reason="shadow", seconds=selected.shadow_seconds, source="shadow", entry=selected,
            support=support, history_reason=reason, cutoff=query.cutoff,
        )
    return BudgetDecision(**common, reason=reason, entry=selected, support=support, cutoff=query.cutoff)


@dataclass(frozen=True)
class StageCheck:
    decision: BudgetDecision
    state: CheckState
    stage_age: float
    deadline: float
    fires_at: float | None
    warning_window: float | None

    def report(self) -> dict[str, object]:
        return {
            "decision": self.decision.report(),
            "state": self.state,
            "stage_age": self.stage_age,
            "deadline": self.deadline,
            "fires_at": self.fires_at,
            "warning_window": self.warning_window,
        }


def check(decision: BudgetDecision, *, stage_age: float, lane_age: float, deadline: float) -> StageCheck:
    """Compare one stage's age with its budget; lane ages and the deadline are seconds since lane start."""
    stage_start = lane_age - stage_age
    if lane_age >= deadline:
        return StageCheck(decision, "past-deadline", stage_age, deadline, None, None)
    if decision.seconds is None:
        return StageCheck(decision, "abstained", stage_age, deadline, None, None)
    fires_at = stage_start + decision.seconds
    if fires_at >= deadline:
        return StageCheck(decision, "no-warning-window", stage_age, deadline, fires_at, None)
    state: CheckState = "over-budget" if stage_age >= decision.seconds else "within-budget"
    return StageCheck(decision, state, stage_age, deadline, fires_at, deadline - fires_at)


def report_json(report: Mapping[str, object]) -> str:
    return json.dumps(report, sort_keys=True, separators=(",", ":"))
