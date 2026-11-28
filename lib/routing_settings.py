from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, get_args

from lib.dashboard_config import is_approver
from lib.role_router import (
    KNOWN_HARNESSES,
    ROLE_SLOTS,
    BuildShare,
    Difficulty,
    DrawRole,
    ReviewShare,
    RoutingConfig,
    ShareTable,
    central_pool,
    defaults_table,
    family_for,
)

ROLES: tuple[DrawRole, ...] = get_args(DrawRole)
DIFFICULTIES: tuple[Difficulty, ...] = get_args(Difficulty)
Reason = Literal[
    "bad-shape",
    "unknown-role",
    "unknown-difficulty",
    "bad-share",
    "unknown-harness",
    "empty-pool",
    "build-total",
    "review-total",
    "no-cross-family-reviewer",
]
REASONS: tuple[Reason, ...] = get_args(Reason)
_TOTALS: dict[DrawRole, Reason] = {"build": "build-total", "review": "review-total"}
_BLOCK_KEYS = frozenset({"difficulty", *ROLES})
_ROLE_POOLS = {role: tuple(slot for slot in ROLE_SLOTS if slot.split(":")[0] == role) for role in ROLES}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS routing_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('save', 'reset')),
    request_id TEXT NOT NULL UNIQUE,
    result TEXT NOT NULL CHECK (result IN ('applied', 'refused')),
    error TEXT,
    previous TEXT NOT NULL,
    new TEXT NOT NULL,
    CHECK ((result = 'refused') = (error IS NOT NULL)),
    CHECK ((result = 'refused') = (new = 'refused'))
)
"""
_LIVE_QUERY = (
    "SELECT id, action, new FROM routing_audit WHERE result = 'applied'"
    " AND (:through IS NULL OR id <= :through) ORDER BY id DESC LIMIT 1"
)
_INSERT = (
    "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
Version = int | None
Action = Literal["save", "reset"]
ACTIONS: tuple[Action, ...] = get_args(Action)
_OTHER_ACTOR = "(other)"


def label(version: Version) -> str:
    return "defaults" if version is None else f"v{version}"


@dataclass(frozen=True)
class Seat:
    model: str | None
    family: str | None


@dataclass(frozen=True)
class HarnessRow:
    harness: str
    build: Seat | None
    review: Seat | None


def _seat(config: RoutingConfig, role: DrawRole, harness: str) -> Seat | None:
    for slot in _ROLE_POOLS[role]:
        for candidate in central_pool(config, slot):
            if candidate.harness == harness:
                return Seat(candidate.model, family_for(harness, candidate.model)[0])
    return None


def editable_harnesses(config: RoutingConfig) -> tuple[HarnessRow, ...]:
    rows = (HarnessRow(h, _seat(config, "build", h), _seat(config, "review", h)) for h in KNOWN_HARNESSES)
    return tuple(row for row in rows if row.build or row.review)


class OverrideRefused(ValueError):
    def __init__(self, reason: Reason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class HarnessSetting:
    difficulty: Difficulty
    build: int | None
    review: int | None


@dataclass(frozen=True)
class Override:
    settings: Mapping[str, HarnessSetting]
    build_off: frozenset[str]
    review_off: frozenset[str]

    def table(self, *, version: int) -> ShareTable:
        settings = self.settings.items()
        return ShareTable(
            build=tuple(BuildShare(h, s.build / 100, s.difficulty) for h, s in settings if s.build is not None),
            review=tuple(ReviewShare(h, s.review / 100) for h, s in settings if s.review is not None),
            build_off=self.build_off,
            review_off=self.review_off,
            version=version,
        )


def parse_override(value: object, config: RoutingConfig) -> Override:
    try:
        return _parse(value, config)
    except OverrideRefused as refused:
        reason = refused.reason
    except Exception:
        reason = "bad-shape"
    # Raised outside the except blocks so the refusal chains no exception that could carry the value.
    raise OverrideRefused(reason)


def _parse_shape(value: object) -> Mapping[str, HarnessSetting]:
    if not isinstance(value, dict):
        raise OverrideRefused("bad-shape")
    pairs = list(value.items())
    if not all(isinstance(h, str) and isinstance(b, dict) for h, b in pairs):
        raise OverrideRefused("bad-shape")
    blocks: dict[str, dict[str, object]] = {h: dict(b.items()) for h, b in pairs}
    if any("difficulty" not in b or not all(isinstance(k, str) for k in b) for b in blocks.values()):
        raise OverrideRefused("bad-shape")
    if any(k not in _BLOCK_KEYS for b in blocks.values() for k in b):
        raise OverrideRefused("unknown-role")
    if not all(isinstance(b["difficulty"], str) and b["difficulty"] in DIFFICULTIES for b in blocks.values()):
        raise OverrideRefused("unknown-difficulty")
    if any(type(b[r]) is not int or not 0 <= b[r] <= 100 for b in blocks.values() for r in ROLES if r in b):
        raise OverrideRefused("bad-share")
    rank = {h: i for i, h in enumerate(KNOWN_HARNESSES)}
    ordered = sorted(blocks.items(), key=lambda item: rank.get(item[0], len(rank)))
    return MappingProxyType({
        h: HarnessSetting(b["difficulty"], b.get("build"), b.get("review")) for h, b in ordered
    })


def _seats(config: RoutingConfig) -> dict[DrawRole, frozenset[str]]:
    rows = editable_harnesses(config)
    return {role: frozenset(row.harness for row in rows if getattr(row, role)) for role in ROLES}


def _on(settings: Mapping[str, HarnessSetting]) -> dict[DrawRole, frozenset[str]]:
    return {role: frozenset(h for h, s in settings.items() if getattr(s, role) is not None) for role in ROLES}


def _parse(value: object, config: RoutingConfig) -> Override:
    settings = _parse_shape(value)
    seats = _seats(config)
    on = _on(settings)
    if any(not on[role] <= seats[role] for role in ROLES):
        raise OverrideRefused("unknown-harness")
    pools = [(role, central_pool(config, slot)) for role in ROLES for slot in _ROLE_POOLS[role]]
    if any(pool and {c.harness for c in pool}.isdisjoint(on[role]) for role, pool in pools):
        raise OverrideRefused("empty-pool")
    for role in ROLES:
        if seats[role] and sum(getattr(s, role) for s in settings.values() if getattr(s, role) is not None) != 100:
            raise OverrideRefused(_TOTALS[role])
    review_pool = central_pool(config, "review")
    reviewers = {family_for(c.harness, c.model)[0] for c in review_pool if c.harness in on["review"]}
    builders = {h for h, s in settings.items() if (s.build or 0) > 0}
    built = {family_for(c.harness, c.model)[0] for r, p in pools if r == "build" for c in p if c.harness in builders}
    if review_pool and any(not reviewers - {f} for f in built):
        raise OverrideRefused("no-cross-family-reviewer")
    return Override(settings, build_off=seats["build"] - on["build"], review_off=seats["review"] - on["review"])


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(_SCHEMA)


Live = tuple[int, Mapping[str, HarnessSetting]] | None


def _live(connection: sqlite3.Connection, through: int | None = None) -> Live:
    row = connection.execute(_LIVE_QUERY, {"through": through}).fetchone()
    if row is None:
        return None
    row_id, action, raw = row
    if action != "save" or not isinstance(raw, str):
        return None
    try:
        settings = _parse_shape(json.loads(raw))
    except (ValueError, RecursionError):
        return None
    return row_id, settings


def live_table(connection: sqlite3.Connection, config: RoutingConfig) -> ShareTable:
    try:
        live = _live(connection)
    except sqlite3.Error:
        return defaults_table(config)
    if live is None:
        return defaults_table(config)
    version, settings = live
    seats = _seats(config)
    on = _on(settings)
    return Override(
        settings,
        build_off=seats["build"] - on["build"],
        review_off=seats["review"] - on["review"],
    ).table(version=version)


@dataclass(frozen=True)
class Outcome:
    row: int
    result: Literal["applied", "refused"]
    error: str | None
    previous: Version
    new: Version
    actor: str


@dataclass(frozen=True)
class _Decision:
    actor: str
    result: Literal["applied", "refused"]
    error: str | None
    new: str

    @classmethod
    def applied(cls, actor: str, new: str) -> _Decision:
        return cls(actor=actor, result="applied", error=None, new=new)

    @classmethod
    def refused(cls, actor: str, error: str) -> _Decision:
        return cls(actor=actor, result="refused", error=error, new="refused")


def _version(live: Live) -> Version:
    return None if live is None else live[0]


def _canonical(settings: Mapping[str, HarnessSetting]) -> str:
    return json.dumps(
        {
            harness: {"difficulty": s.difficulty, **{r: getattr(s, r) for r in ROLES if getattr(s, r) is not None}}
            for harness, s in settings.items()
            if harness in KNOWN_HARNESSES
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _outcome(connection: sqlite3.Connection, request_id: str) -> Outcome | None:
    found = connection.execute(
        "SELECT id, actor, result, error FROM routing_audit WHERE request_id = ?", (request_id,)
    ).fetchone()
    if found is None:
        return None
    row, actor, result, error = found
    return Outcome(row, result, error, _version(_live(connection, row - 1)), _version(_live(connection, row)), actor)


def _decide(
    live: Live,
    config: RoutingConfig,
    *,
    actor: str,
    approver: str,
    action: Action,
    expect: Version,
    value: object,
) -> _Decision:
    if not is_approver(actor, approver):
        return _Decision.refused(_OTHER_ACTOR, "not-approver")
    version = _version(live)
    if type(expect) is not type(version) or expect != version:
        return _Decision.refused(approver, "changed")
    if action == "reset":
        return _Decision.applied(approver, "defaults")
    try:
        return _Decision.applied(approver, _canonical(parse_override(value, config).settings))
    except OverrideRefused as refused:
        return _Decision.refused(approver, refused.reason)


def change(
    db: Path,
    config: RoutingConfig,
    *,
    request_id: str,
    actor: str,
    approver: str,
    action: Action,
    expect: Version,
    value: object = None,
    now: float,
) -> Outcome:
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ensure_table(connection)
        outcome = _outcome(connection, request_id)
        if outcome is None:
            live = _live(connection)
            decision = _decide(
                live,
                config,
                actor=actor,
                approver=approver,
                action=action,
                expect=expect,
                value=value,
            )
            previous = "defaults" if live is None else _canonical(live[1])
            connection.execute(
                _INSERT,
                (now, decision.actor, action, request_id, decision.result, decision.error, previous, decision.new),
            )
            outcome = _outcome(connection, request_id)
        connection.execute("COMMIT")
        return outcome
