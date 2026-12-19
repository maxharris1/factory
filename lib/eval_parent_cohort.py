from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, NoReturn, get_args

Route = Literal["direct", "factory"]
ROUTES: tuple[Route, ...] = ("direct", "factory")
COHORT_SIZE = 20
HORIZON = timedelta(hours=168)
Kind = Literal["started", "merged", "abandoned", "audit", "claim", "spend"]
AuditResult = Literal["verified", "contradicted"]
Severity = Literal["critical", "major", "minor"]
SEVERITY_ORDER: tuple[Severity, ...] = ("critical", "major", "minor")
State = Literal["immature", "verified", "contradicted", "unknown", "unfinished", "abandoned"]
UNIT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
OVERPRECISE = re.compile(r"[.,]\d{7,}")
ROW_FIELDS = {"parent", "journey", "project", "created_at", "route", "original", "user_facing", "challenge"}
ROW_REASONS = {"unresolved", "excluded"}


@dataclass(frozen=True)
class IntakeRow:
    parent: str
    journey: str
    project: str
    created_at: str
    route: Route
    original: bool
    user_facing: bool
    challenge: bool
    unresolved: str | None
    excluded: str | None


@dataclass(frozen=True)
class Register:
    project: str
    rows: tuple[IntakeRow, ...]
    schema_version: int = 1


@dataclass(frozen=True)
class Enrollment:
    enrolled: tuple[IntakeRow, ...]
    beyond_boundary: tuple[IntakeRow, ...]
    challenges: tuple[IntakeRow, ...]
    unresolved: tuple[tuple[str, str, str], ...]
    excluded: tuple[tuple[str, str, str], ...]
    unresolved_before_boundary: tuple[str, ...]
    routes: dict[str, int]
    shortfall: int
    register_digest: str


@dataclass(frozen=True)
class Observation:
    parent: str
    journey: str
    project: str
    kind: Kind
    at: str
    child: str | None = None
    pr: str | None = None
    report: str | None = None
    result: AuditResult | None = None
    material: bool | None = None
    severity: Severity | None = None
    cost_usd: float | None = None


@dataclass(frozen=True)
class ParentScore:
    parent: str
    journey: str
    route: Route
    created_at: str
    deadline: str
    state: State
    corrections: tuple[Observation, ...]


@dataclass(frozen=True)
class Scoring:
    as_of: str
    parents: tuple[ParentScore, ...]
    counts: dict[State, int]
    denominator: int

    @property
    def reconciled(self) -> bool:
        return sum(self.counts.values()) == self.denominator == len(self.parents)


@dataclass(frozen=True)
class Fraction:
    numerator: int
    denominator: int
    rate: float | None


@dataclass(frozen=True)
class Spend:
    observed: int
    expected: int
    missing: int
    known_total: float | None
    total: float | None
    per_verified: float | None
    status: Literal["measured", "unknown"]


@dataclass(frozen=True)
class CohortReport:
    scoring: Scoring
    verified_fraction: Fraction
    claimed_pass_audit_coverage: Fraction
    material_false_passes: tuple[tuple[str, str, Severity], ...]
    expansion: Literal["paused", "clear"]
    expansion_reasons: tuple[str, ...]
    spend: Spend


def _fail(reason: str) -> NoReturn:
    raise ValueError(reason)


def _fields(raw, name: str, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(raw, dict):
        _fail(f"{name} is not an object")
    if missing := required - raw.keys():
        _fail(f"{name} lacks {', '.join(sorted(missing))}")
    if extra := raw.keys() - required - optional:
        _fail(f"{name} has unknown {', '.join(sorted(extra))}")
    return raw


def _text(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{name} is not a non-empty string")
    return value


def _id(value, name: str) -> str:
    if not isinstance(value, str) or not UNIT_ID.fullmatch(value):
        _fail(f"{name} is not an id")
    return value


def _flag(value, name: str) -> bool:
    if type(value) is not bool:
        _fail(f"{name} is not a boolean")
    return value


def _reason(value, name: str) -> str | None:
    return None if value is None else _text(value, name)


def _instant(value, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(_text(value, name).replace("Z", "+00:00"))
    except ValueError:
        _fail(f"{name} is not an ISO timestamp")
    if OVERPRECISE.search(value):
        _fail(f"{name} is finer than microseconds")
    if parsed.tzinfo is None:
        _fail(f"{name} has no timezone")
    return parsed.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if value.microsecond else "%Y-%m-%dT%H:%M:%SZ")


def _row(raw, index: int, project: str) -> tuple[datetime, IntakeRow]:
    name = f"rows[{index}]"
    _fields(raw, name, ROW_FIELDS, ROW_REASONS)
    parent = _id(raw["parent"], f"{name}.parent")
    journey = _id(raw["journey"], f"{name}.journey")
    if parent == journey:
        _fail(f"{name} parent equals its journey")
    if raw["project"] != project:
        _fail(f"{name} is mixed-project")
    if raw["route"] not in ROUTES:
        _fail(f"{name}.route is not one of {', '.join(ROUTES)}")
    created = _instant(raw["created_at"], f"{name}.created_at")
    return created, IntakeRow(
        parent=parent,
        journey=journey,
        project=project,
        created_at=_iso(created),
        route=raw["route"],
        original=_flag(raw["original"], f"{name}.original"),
        user_facing=_flag(raw["user_facing"], f"{name}.user_facing"),
        challenge=_flag(raw["challenge"], f"{name}.challenge"),
        unresolved=_reason(raw.get("unresolved"), f"{name}.unresolved"),
        excluded=_reason(raw.get("excluded"), f"{name}.excluded"),
    )


def parse_register(raw) -> Register:
    _fields(raw, "register", {"schema_version", "project", "rows"})
    if raw["schema_version"] != 1:
        _fail("register schema_version is not 1")
    project = _text(raw["project"], "register.project")
    if not isinstance(raw["rows"], list):
        _fail("register.rows is not a list")
    rows = sorted((_row(r, i, project) for i, r in enumerate(raw["rows"])), key=lambda c: (c[0], c[1].parent))
    seen: set[str] = set()
    for _, row in rows:
        if row.parent in seen:
            _fail(f"register repeats parent {row.parent}")
        seen.add(row.parent)
    return Register(project=project, rows=tuple(row for _, row in rows))


def register_digest(register: Register) -> str:
    dump = json.dumps(asdict(register), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(dump.encode()).digest().hex(":", 8)


def _exclusion(row: IntakeRow) -> str | None:
    if row.excluded:
        return row.excluded
    if not row.original:
        return "not an original request"
    if not row.user_facing:
        return "not user-facing"
    return None


def enroll(register: Register) -> Enrollment:
    challenges, unresolved, excluded, eligible = [], [], [], []
    for position, row in enumerate(register.rows):
        if row.challenge:
            challenges.append(row)
        elif row.unresolved:
            unresolved.append((position, row))
        elif reason := _exclusion(row):
            excluded.append((row.parent, row.journey, reason))
        else:
            eligible.append((position, row))
    enrolled = eligible[:COHORT_SIZE]
    boundary = enrolled[-1][0] if len(enrolled) == COHORT_SIZE else len(register.rows)
    return Enrollment(
        enrolled=tuple(row for _, row in enrolled),
        beyond_boundary=tuple(row for _, row in eligible[COHORT_SIZE:]),
        challenges=tuple(challenges),
        unresolved=tuple((row.parent, row.journey, row.unresolved) for _, row in unresolved),
        excluded=tuple(excluded),
        unresolved_before_boundary=tuple(row.parent for position, row in unresolved if position < boundary),
        routes={route: sum(row.route == route for _, row in enrolled) for route in ROUTES},
        shortfall=COHORT_SIZE - len(enrolled),
        register_digest=register_digest(register),
    )


def _optional_id(value, name: str) -> str | None:
    return None if value is None else _id(value, name)


def _observation(raw, index: int, project: str, journeys: dict[str, str]) -> Observation:
    name = f"records[{index}]"
    _fields(
        raw, name, {"parent", "journey", "project", "kind", "at"},
        {"child", "pr", "report", "result", "material", "severity", "cost_usd"},
    )
    if raw["project"] != project:
        _fail(f"{name} is mixed-project")
    parent = _id(raw["parent"], f"{name}.parent")
    journey = _id(raw["journey"], f"{name}.journey")
    if parent not in journeys:
        _fail(f"{name} names unregistered parent {parent}")
    if journeys[parent] != journey:
        _fail(f"{name} journey {journey} is not parent {parent}'s journey")
    kind = raw["kind"]
    if kind not in get_args(Kind):
        _fail(f"{name}.kind is invalid")
    report = _optional_id(raw.get("report"), f"{name}.report")
    result = raw.get("result")
    if kind in ("audit", "spend") and report is None:
        _fail(f"{name} {kind} lacks report")
    if kind == "audit":
        if result not in get_args(AuditResult):
            _fail(f"{name} audit requires a verified or contradicted result")
    elif "result" in raw:
        _fail(f"{name} has a result without an audit")
    material = raw.get("material")
    severity = raw.get("severity")
    if result == "contradicted":
        _flag(material, f"{name}.material")
        if severity not in SEVERITY_ORDER:
            _fail(f"{name}.severity is invalid")
    elif "material" in raw or "severity" in raw:
        _fail(f"{name} material and severity require a contradicted audit")
    cost = raw.get("cost_usd")
    if kind == "spend":
        if type(cost) not in (int, float) or not 0 <= cost <= sys.float_info.max:
            _fail(f"{name}.cost_usd must be a finite non-negative number")
    elif "cost_usd" in raw:
        _fail(f"{name} has cost_usd without spend")
    return Observation(
        parent=parent,
        journey=journey,
        project=project,
        kind=kind,
        at=_iso(_instant(raw["at"], f"{name}.at")),
        child=_optional_id(raw.get("child"), f"{name}.child"),
        pr=_optional_id(raw.get("pr"), f"{name}.pr"),
        report=report,
        result=result,
        material=material,
        severity=severity,
        cost_usd=cost,
    )


def parse_observations(raw, register: Register) -> tuple[Observation, ...]:
    _fields(raw, "observations", {"schema_version", "project", "records"})
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        _fail("observations schema_version is not 1")
    if raw["project"] != register.project:
        _fail("observations are mixed-project")
    if not isinstance(raw["records"], list):
        _fail("observations.records is not a list")
    journeys = {row.parent: row.journey for row in register.rows}
    reports: dict[str, Observation] = {}
    observations = []
    for index, record in enumerate(raw["records"]):
        event = _observation(record, index, register.project, journeys)
        if event.report is not None:
            content = replace(event, child=None, pr=None)
            if event.report in reports:
                if reports[event.report] != content:
                    _fail(f"report {event.report} conflicts")
                continue
            reports[event.report] = content
        observations.append(event)
    return tuple(observations)


def _mature_state(events: list[Observation]) -> State:
    results = {event.result for event in events if event.kind == "audit"}
    if "contradicted" in results:
        return "contradicted"
    if "verified" in results:
        return "verified"
    kinds = {event.kind for event in events}
    if "abandoned" in kinds:
        return "abandoned"
    return "unknown" if "merged" in kinds else "unfinished"


_Window = tuple[IntakeRow, datetime, list[Observation], tuple[Observation, ...]]


def _windows(enrollment: Enrollment, observations: tuple[Observation, ...], cutoff: datetime) -> Iterator[_Window]:
    by_parent: dict[tuple[str, str, str], list[tuple[datetime, Observation]]] = {
        (r.project, r.parent, r.journey): [] for r in enrollment.enrolled
    }
    for event in observations:
        key = (event.project, event.parent, event.journey)
        if key not in by_parent:
            continue
        at = _instant(event.at, "at")
        if at <= cutoff:
            by_parent[key].append((at, event))

    for row in enrollment.enrolled:
        deadline = _instant(row.created_at, "created_at") + HORIZON
        events = by_parent[row.project, row.parent, row.journey]
        primary = [event for at, event in events if at <= deadline]
        corrections = tuple(event for at, event in events if at > deadline)
        yield row, deadline, primary, corrections


def _score(windows: tuple[_Window, ...], cutoff: datetime) -> Scoring:
    parents = []
    counts = dict.fromkeys(get_args(State), 0)
    for row, deadline, primary, corrections in windows:
        state: State = "immature" if cutoff < deadline else _mature_state(primary)
        counts[state] += 1
        parents.append(ParentScore(
            parent=row.parent,
            journey=row.journey,
            route=row.route,
            created_at=row.created_at,
            deadline=_iso(deadline),
            state=state,
            corrections=corrections,
        ))
    return Scoring(_iso(cutoff), tuple(parents), counts, len(parents))


def score(enrollment: Enrollment, observations: tuple[Observation, ...], as_of: str) -> Scoring:
    cutoff = _instant(as_of, "as_of")
    return _score(tuple(_windows(enrollment, observations, cutoff)), cutoff)


def report(enrollment: Enrollment, observations: tuple[Observation, ...], as_of: str) -> CohortReport:
    cutoff = _instant(as_of, "as_of")
    windows = tuple(_windows(enrollment, observations, cutoff))
    scoring = _score(windows, cutoff)
    claimed = audited = observed = 0
    costs = []
    false_passes = []
    reasons = []
    for row, deadline, primary, _ in windows:
        receipts = [event.cost_usd for event in primary if event.kind == "spend" and event.cost_usd is not None]
        if receipts:
            observed += 1
            costs.extend(receipts)
        if cutoff < deadline or not any(event.kind == "claim" for event in primary):
            continue
        claimed += 1
        audits = [event for event in primary if event.kind == "audit"]
        if not audits:
            continue
        audited += 1
        misses = [a.severity for a in audits if a.result == "contradicted" and a.material and a.severity is not None]
        if misses:
            severity = min(misses, key=SEVERITY_ORDER.index)
            false_passes.append((row.parent, row.journey, severity))
            if severity == "critical":
                reasons.append(f"Critical material false pass for parent {row.parent}, journey {row.journey}")

    expected = scoring.denominator
    verified = scoring.counts["verified"]
    missing = expected - observed
    known_total = round(math.fsum(costs), 6) if costs else None
    total = None if missing else known_total
    return CohortReport(
        scoring=scoring,
        verified_fraction=Fraction(verified, expected, verified / expected if expected else None),
        claimed_pass_audit_coverage=Fraction(audited, claimed, audited / claimed if claimed else None),
        material_false_passes=tuple(false_passes),
        expansion="paused" if reasons else "clear",
        expansion_reasons=tuple(reasons),
        spend=Spend(
            observed=observed,
            expected=expected,
            missing=missing,
            known_total=known_total,
            total=total,
            per_verified=total / verified if total is not None and verified else None,
            status="measured" if total is not None else "unknown",
        ),
    )
