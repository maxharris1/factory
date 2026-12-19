"""Enroll the first twenty eligible parents from a sealed, redacted intake register.

Enrollment reads intake facts only, so no outcome can change which parents are in the cohort.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal, NoReturn

Route = Literal["direct", "factory"]
ROUTES: tuple[Route, ...] = ("direct", "factory")
COHORT_SIZE = 20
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
