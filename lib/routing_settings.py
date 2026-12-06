from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, get_args
from unicodedata import category

from lib import epoch, harness_report
from lib.dashboard_config import is_approver
from lib.role_router import (
    KNOWN_HARNESSES,
    ROLE_SLOTS,
    BuildShare,
    Candidate,
    Difficulty,
    DrawRole,
    ReviewShare,
    RoutingConfig,
    ShareTable,
    central_pool,
    defaults_table,
    family_for,
    parse_routing_yml,
)
from lib.schema import EFFORTS, MODEL_TOKEN

ROLES: tuple[DrawRole, ...] = get_args(DrawRole)
_CORE_ROLES: tuple[DrawRole, ...] = ("build", "review")
_EXTRA_ROLES: tuple[DrawRole, ...] = ("plan", "orchestrate", "qa")
_OBSERVED_ROLES: tuple[DrawRole, ...] = ("build", "review")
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
    "plan-total",
    "orchestrate-total",
    "qa-total",
    "no-cross-family-reviewer",
    "bad-model",
    "model-family-mismatch",
    "bad-effort",
    "bad-name",
    "duplicate-harness",
    "model-in-use",
]
REASONS: tuple[Reason, ...] = get_args(Reason)
_TOTALS: dict[DrawRole, Reason] = {
    "build": "build-total",
    "review": "review-total",
    "plan": "plan-total",
    "orchestrate": "orchestrate-total",
    "qa": "qa-total",
}
_POOL_ROLES = ("build", "review", "plan", "orchestrate", "qa")
_BLOCK_KEYS = frozenset({"difficulty", *ROLES})
_ROLE_POOLS = {
    "build": tuple(slot for slot in ROLE_SLOTS if slot == "build" or slot.startswith("build:")),
    "review": ("review",),
    "plan": ("plan",),
    "orchestrate": ("orchestrate",),
    "qa": ("qa",),
}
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
    "SELECT id, action, new, at FROM routing_audit WHERE result = 'applied'"
    " AND (:through IS NULL OR id <= :through) ORDER BY id DESC LIMIT 1"
)
_INSERT = (
    "INSERT INTO routing_audit (at, actor, action, request_id, result, error, previous, new)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
_AUDIT_QUERY = "SELECT id, at, actor, action, result, error, previous, new FROM routing_audit ORDER BY id DESC LIMIT 10"
_TEXT_MAX = 80
Version = int | None
Action = Literal["save", "reset"]
ACTIONS: tuple[Action, ...] = get_args(Action)
_OTHER_ACTOR = "(other)"
OBSERVED_WINDOW = 7 * 86400
OBSERVED_FRESH = 900
OBSERVED_STALE = 3600
_OBSERVED_SCHEMA = """
CREATE TABLE IF NOT EXISTS routing_live (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    since REAL NOT NULL,
    computed_at REAL NOT NULL,
    shares TEXT NOT NULL
)
"""
_OBSERVED_STAMP = "SELECT computed_at FROM routing_live WHERE id = 1"
_OBSERVED_KEYS = frozenset({"tickets", "risk_high", "plan_first", "overlap", "rows"})
_OBSERVED_ROW_KEYS = frozenset({"harness", "model", "tickets", "risk_high", "plan_first"})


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
    plan: Seat | None = None
    orchestrate: Seat | None = None
    qa: Seat | None = None


def _seat(config: RoutingConfig, role: DrawRole, harness: str) -> Seat | None:
    for slot in _ROLE_POOLS[role]:
        for candidate in central_pool(config, slot):
            if candidate.harness == harness:
                return Seat(candidate.model, family_for(harness, candidate.model)[0])
    return None


def editable_harnesses(config: RoutingConfig) -> tuple[HarnessRow, ...]:
    rows = (
        HarnessRow(
            h,
            _seat(config, "build", h),
            _seat(config, "review", h),
            _seat(config, "plan", h),
            _seat(config, "orchestrate", h),
            _seat(config, "qa", h),
        )
        for h in KNOWN_HARNESSES
    )
    return tuple(row for row in rows if any(getattr(row, role) for role in ROLES))


class OverrideRefused(ValueError):
    def __init__(self, reason: Reason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class HarnessSetting:
    difficulty: Difficulty
    build: int | None
    review: int | None
    plan: int | None = None
    orchestrate: int | None = None
    qa: int | None = None


@dataclass(frozen=True)
class SavedMix:
    settings: Mapping[str, HarnessSetting] | None
    pools: Mapping[str, tuple[Candidate, ...]]
    name: str | None

    def apply_pools(self, config: RoutingConfig) -> RoutingConfig:
        return replace(config, saved_pools=self.pools) if self.pools else config

    def with_seats(self, config: RoutingConfig) -> Override:
        if self.settings is None:
            return Override(self.settings, self.pools, self.name, frozenset(), frozenset(), defaults_table(config))
        seats = _seats(config)
        on = _on(self.settings)
        return Override(
            self.settings,
            self.pools,
            self.name,
            build_off=seats["build"] - on["build"],
            review_off=seats["review"] - on["review"],
            plan_off=(seats["plan"] - on["plan"]) if on["plan"] else frozenset(),
            orchestrate_off=(seats["orchestrate"] - on["orchestrate"]) if on["orchestrate"] else frozenset(),
            qa_off=(seats["qa"] - on["qa"]) if on["qa"] else frozenset(),
        )


@dataclass(frozen=True)
class Override(SavedMix):
    build_off: frozenset[str]
    review_off: frozenset[str]
    tracked: ShareTable | None = None
    plan_off: frozenset[str] = frozenset()
    orchestrate_off: frozenset[str] = frozenset()
    qa_off: frozenset[str] = frozenset()

    def table(self, *, version: int) -> ShareTable:
        if self.tracked is not None:
            return replace(self.tracked, version=version, shares_defaults=True)
        assert self.settings is not None
        settings = list(self.settings.items())
        return ShareTable(
            build=tuple(BuildShare(h, s.build / 100, s.difficulty) for h, s in settings if s.build is not None),
            review=tuple(ReviewShare(h, s.review / 100) for h, s in settings if s.review is not None),
            build_off=self.build_off,
            review_off=self.review_off,
            version=version,
            plan=tuple(ReviewShare(h, s.plan / 100) for h, s in settings if s.plan is not None),
            orchestrate=tuple(ReviewShare(h, s.orchestrate / 100) for h, s in settings if s.orchestrate is not None),
            qa=tuple(ReviewShare(h, s.qa / 100) for h, s in settings if s.qa is not None),
            plan_off=self.plan_off,
            orchestrate_off=self.orchestrate_off,
            qa_off=self.qa_off,
        )


def parse_override(value: object, config: RoutingConfig, *, previous: SavedMix | None = None) -> Override:
    try:
        return _parse(_parse_mix(value, previous), config)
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
        h: HarnessSetting(
            b["difficulty"],
            b.get("build"),
            b.get("review"),
            b.get("plan"),
            b.get("orchestrate"),
            b.get("qa"),
        )
        for h, b in ordered
    })


def _model(harness: object, model: object) -> tuple[str, str]:
    if type(harness) is not str or harness not in KNOWN_HARNESSES:
        raise OverrideRefused("unknown-harness")
    if type(model) is not str or MODEL_TOKEN.fullmatch(model) is None:
        raise OverrideRefused("bad-model")
    family, hint = family_for(harness, model)
    if family is None or (hint is not None and family != hint):
        raise OverrideRefused("model-family-mismatch")
    return harness, model


def _pool(raw: object) -> tuple[Candidate, ...]:
    if not isinstance(raw, list):
        raise OverrideRefused("bad-shape")
    if not raw:
        raise OverrideRefused("empty-pool")
    candidates = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"harness", "model", "effort"}:
            raise OverrideRefused("bad-shape")
        harness, model = _model(item["harness"], item["model"])
        effort = item["effort"]
        if not isinstance(effort, str) or effort not in EFFORTS:
            raise OverrideRefused("bad-effort")
        if harness in seen:
            raise OverrideRefused("duplicate-harness")
        seen.add(harness)
        candidates.append(Candidate(harness, model, effort))
    return tuple(candidates)


def _parse_mix(value: object, previous: SavedMix | None = None) -> SavedMix:
    if not isinstance(value, dict) or "shares" not in value:
        settings = _parse_shape(value)
        if previous is not None:
            return replace(previous, settings=settings)
        return SavedMix(settings, MappingProxyType({}), None)
    if set(value) - {"shares", "pools", "name"}:
        raise OverrideRefused("bad-shape")
    pools = value.get("pools", {})
    if value["shares"] is None:
        if not pools:
            raise OverrideRefused("bad-shape")
        settings = None if previous is None else previous.settings
    else:
        settings = _parse_shape(value["shares"])
    if not isinstance(pools, dict):
        raise OverrideRefused("bad-shape")
    if any(role not in _POOL_ROLES for role in pools):
        raise OverrideRefused("unknown-role")
    name = value.get("name")
    if "name" in value and (
        not isinstance(name, str) or len(name) > 120 or any(category(c) == "Cc" for c in name)
    ):
        raise OverrideRefused("bad-name")
    return SavedMix(settings, MappingProxyType({role: _pool(raw) for role, raw in pools.items()}), name)


def _seats(config: RoutingConfig) -> dict[DrawRole, frozenset[str]]:
    rows = editable_harnesses(config)
    return {role: frozenset(row.harness for row in rows if getattr(row, role)) for role in ROLES}


def _on(settings: Mapping[str, HarnessSetting]) -> dict[DrawRole, frozenset[str]]:
    return {role: frozenset(h for h, s in settings.items() if getattr(s, role) is not None) for role in ROLES}


def _parse(saved: SavedMix, config: RoutingConfig) -> Override:
    settings = saved.settings
    config = saved.apply_pools(config)
    if settings is None:
        if saved.pools.keys() & {"build", "review"}:
            reviewers = {family_for(c.harness, c.model)[0] for c in central_pool(config, "review")}
            builders = {
                family_for(c.harness, c.model)[0]
                for slot in _ROLE_POOLS["build"] for c in central_pool(config, slot)
            }
            if reviewers and any(not reviewers - {family} for family in builders):
                raise OverrideRefused("no-cross-family-reviewer")
        return saved.with_seats(config)
    seats = _seats(config)
    on = _on(settings)
    if any(h not in KNOWN_HARNESSES for h in settings) or any(not on[role] <= seats[role] for role in ROLES):
        raise OverrideRefused("unknown-harness")
    pools = [(role, central_pool(config, slot)) for role in ROLES for slot in _ROLE_POOLS[role]]
    if any(
        pool and (role in _CORE_ROLES or on[role]) and {c.harness for c in pool}.isdisjoint(on[role])
        for role, pool in pools
    ):
        raise OverrideRefused("empty-pool")
    for role in ROLES:
        required = bool(seats[role]) if role in _CORE_ROLES else bool(on[role])
        if required and sum(getattr(s, role) for s in settings.values() if getattr(s, role) is not None) != 100:
            raise OverrideRefused(_TOTALS[role])
    review_pool = central_pool(config, "review")
    reviewers = {family_for(c.harness, c.model)[0] for c in review_pool if c.harness in on["review"]}
    builders = {h for h, s in settings.items() if (s.build or 0) > 0}
    built = {family_for(c.harness, c.model)[0] for r, p in pools if r == "build" for c in p if c.harness in builders}
    if review_pool and any(not reviewers - {f} for f in built):
        raise OverrideRefused("no-cross-family-reviewer")
    return saved.with_seats(config)


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute(_SCHEMA)


def add_model(db: Path, harness: str, model: str) -> None:
    pair = _model(harness, model)
    with closing(sqlite3.connect(db, timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS routing_models (harness TEXT NOT NULL, model TEXT NOT NULL,"
            " PRIMARY KEY (harness, model))"
        )
        connection.execute(
            "INSERT INTO routing_models (harness, model) VALUES (?, ?) ON CONFLICT(harness, model) DO NOTHING", pair,
        )
        if _has_table(connection, "routing_models_hidden"):
            connection.execute("DELETE FROM routing_models_hidden WHERE harness = ? AND model = ?", pair)


def _active_models(connection: sqlite3.Connection, config: RoutingConfig) -> set[tuple[str, str]]:
    effective, table = live_routing(connection, config)
    active: set[tuple[str, str]] = set()
    for role in _POOL_ROLES:
        off = table.off_for(role)
        for slot in _ROLE_POOLS[role]:
            for candidate in central_pool(effective, slot):
                if candidate.model is not None and candidate.harness not in off:
                    active.add((candidate.harness, candidate.model))
    return active


def remove_model(db: Path, config: RoutingConfig, harness: str, model: str) -> None:
    pair = _model(harness, model)
    with closing(sqlite3.connect(db, timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if pair in _active_models(connection, config):
            raise OverrideRefused("model-in-use")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS routing_models_hidden (harness TEXT NOT NULL, model TEXT NOT NULL,"
            " PRIMARY KEY (harness, model))"
        )
        connection.execute(
            "INSERT INTO routing_models_hidden (harness, model) VALUES (?, ?) ON CONFLICT(harness, model) DO NOTHING",
            pair,
        )
        if _has_table(connection, "routing_models"):
            connection.execute("DELETE FROM routing_models WHERE harness = ? AND model = ?", pair)


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def catalog(connection: sqlite3.Connection, config: RoutingConfig) -> dict[str, dict[str, tuple[str, ...]]]:
    models = {harness: set() for harness in KNOWN_HARNESSES}
    for roles in (config.roles, *config.budget_overrides.values()):
        for pool in roles.values():
            if pool == "inherit":
                continue
            for candidate in pool:
                if candidate.model is not None:
                    models[candidate.harness].add(candidate.model)
    if _has_table(connection, "routing_models"):
        for harness, model in connection.execute("SELECT harness, model FROM routing_models"):
            models[harness].add(model)
    if _has_table(connection, "routing_models_hidden"):
        active = _active_models(connection, config)
        for harness, model in connection.execute("SELECT harness, model FROM routing_models_hidden"):
            if (harness, model) not in active and harness in models:
                models[harness].discard(model)
    return {h: {model: EFFORTS for model in sorted(slugs)} for h, slugs in models.items()}


Live = tuple[int, SavedMix] | None


def _live(connection: sqlite3.Connection, through: int | None = None) -> Live:
    row = connection.execute(_LIVE_QUERY, {"through": through}).fetchone()
    return _live_row(row)


def _live_row(row: tuple | None) -> Live:
    if row is None:
        return None
    row_id, action, raw, _ = row
    if action != "save" or not isinstance(raw, str):
        return None
    try:
        saved = _parse_mix(json.loads(raw))
    except (ValueError, RecursionError):
        return None
    return row_id, saved


def live_override(connection: sqlite3.Connection) -> SavedMix | None:
    live = _live(connection) if _has_table(connection, "routing_audit") else None
    return None if live is None else live[1]


def live_routing(connection: sqlite3.Connection, config: RoutingConfig) -> tuple[RoutingConfig, ShareTable]:
    """Read the candidate pools and share table from one applied audit entry."""
    try:
        live = _live(connection)
    except sqlite3.Error:
        live = None
    return _effective_routing(live, config)


def _effective_routing(live: Live, config: RoutingConfig) -> tuple[RoutingConfig, ShareTable]:
    if live is None:
        return config, defaults_table(config)
    version, saved = live
    config = saved.apply_pools(config)
    return config, saved.with_seats(config).table(version=version)


def live_table(connection: sqlite3.Connection, config: RoutingConfig) -> ShareTable:
    return live_routing(connection, config)[1]


def _omit_if_long(value: object) -> str:
    text = str(value)
    return "[long value omitted]" if len(text) > _TEXT_MAX else text


def _summary(raw: object) -> str:
    if not isinstance(raw, str):
        return "unreadable"
    if raw in ("defaults", "refused"):
        return raw
    try:
        settings = _parse_mix(json.loads(raw)).settings
    except (ValueError, RecursionError):
        return "unreadable"
    if settings is None:
        return "defaults"
    parts = []
    for role in ROLES:
        entries = [
            f"{h} {getattr(s, role)}" + (f" {s.difficulty}" if role == "build" and s.difficulty != "any" else "")
            for h, s in settings.items()
            if h in KNOWN_HARNESSES and getattr(s, role) is not None
        ]
        if entries:
            parts.append(f"{role}: {', '.join(entries)}")
    return "; ".join(parts) or "empty"


def _flag(settings: Mapping[str, HarnessSetting] | None, harness: str, seat: Seat | None, role: DrawRole) -> str | None:
    if settings is None:
        return None
    if seat is None:
        setting = settings.get(harness)
        return "unlisted" if setting is not None and getattr(setting, role) is not None else None
    return None if harness in settings else "unmentioned"


def _rows(live: Live, config: RoutingConfig) -> list[dict]:
    config, table = _effective_routing(live, config)
    seats = {row.harness: row for row in editable_harnesses(config)}
    settings = None if live is None else live[1].settings
    entries = {role: {e.harness: e for e in getattr(table, role)} for role in ROLES}
    extra_explicit = {
        role: settings is not None and any(getattr(s, role) is not None for s in settings.values())
        for role in _EXTRA_ROLES
    }
    extra_first = {
        role: next((c.harness for slot in _ROLE_POOLS[role] for c in central_pool(config, slot)), None)
        for role in _EXTRA_ROLES
    }
    rows = []
    for harness in KNOWN_HARNESSES:
        if harness not in seats and (settings is None or harness not in settings):
            continue
        build = entries["build"].get(harness)
        if settings is not None and harness in settings:
            difficulty = settings[harness].difficulty
        else:
            difficulty = build.difficulty if build is not None else "any"
        row = {"harness": harness, "difficulty": difficulty}
        for role in ROLES:
            seat = getattr(seats[harness], role) if harness in seats else None
            if role in _EXTRA_ROLES and not extra_explicit[role]:
                row[role] = {
                    "model": seat.model if seat is not None else None,
                    "listed": seat is not None,
                    "on": seat is not None,
                    "share": (100 if harness == extra_first[role] else 0) if seat is not None else None,
                    "flag": None,
                }
                continue
            entry = entries[role].get(harness)
            row[role] = {
                "model": seat.model if seat is not None else None,
                "listed": seat is not None,
                "on": seat is not None and harness not in getattr(table, f"{role}_off"),
                "share": None if entry is None else round(entry.share * 100),
                "flag": _flag(settings, harness, seat, role),
            }
        rows.append(row)
    return rows


def _routing(path: Path) -> tuple[str, RoutingConfig | None]:
    if not path.is_file():
        return "missing", None
    config, _ = parse_routing_yml(path.read_text(encoding="utf-8"))
    return ("invalid", None) if config is None else ("ok", config)


def _count(value: object, cap: int | None = None) -> bool:
    return type(value) is int and value >= 0 and (cap is None or value <= cap)


def _observed_row_ok(row: object) -> bool:
    return (
        isinstance(row, dict) and set(row) == _OBSERVED_ROW_KEYS
        and isinstance(row["harness"], str) and (row["model"] is None or isinstance(row["model"], str))
        and _count(row["tickets"]) and row["tickets"] >= 1
        and _count(row["risk_high"], row["tickets"]) and _count(row["plan_first"], row["tickets"])
    )


def _observed_role_ok(role: object) -> bool:
    if not isinstance(role, dict) or set(role) != _OBSERVED_KEYS or not isinstance(role["rows"], list):
        return False
    rows = role["rows"]
    if not all(map(_observed_row_ok, rows)) or len({(row["harness"], row["model"]) for row in rows}) != len(rows):
        return False
    keys = ("tickets", "risk_high", "plan_first")
    if not _count(role["overlap"]) or not all(_count(role[key]) for key in keys):
        return False
    return role["overlap"] == sum(row["tickets"] for row in rows) - role["tickets"] and all(
        max((row[key] for row in rows), default=0) <= role[key] <= min(role["tickets"], sum(row[key] for row in rows))
        and sum(row[key] for row in rows) - role[key] <= role["overlap"]
        for key in keys
    )


def _observed_roles(raw: object) -> dict | None:
    try:
        roles = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(roles, dict) or set(roles) != set(_OBSERVED_ROLES) or not all(map(_observed_role_ok, roles.values())):
        return None
    return roles


def _observed_state(connection: sqlite3.Connection, now: float) -> dict:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'routing_live'"
    ).fetchone()
    row = None
    if exists:
        row = connection.execute("SELECT since, computed_at, shares FROM routing_live WHERE id = 1").fetchone()
    if row is None:
        return {"state": "missing", "since": None, "computed_at": None, "roles": None}
    since, computed_at, roles = epoch.cell(row[0]), epoch.cell(row[1]), _observed_roles(row[2])
    if since is None or computed_at is None or since > computed_at or roles is None:
        return {"state": "invalid", "since": None, "computed_at": None, "roles": None}
    if now - computed_at > OBSERVED_STALE:
        return {"state": "stale", "since": since, "computed_at": computed_at, "roles": None}
    return {"state": "ok", "since": since, "computed_at": computed_at, "roles": roles}


def editor(connection: sqlite3.Connection, routing_path: Path, *, now: float) -> dict:
    exists = _has_table(connection, "routing_audit")
    live = _live(connection) if exists else None
    saved = None
    if live is not None:
        saved = connection.execute("SELECT actor, at FROM routing_audit WHERE id = ?", (live[0],)).fetchone()
    audit = connection.execute(_AUDIT_QUERY).fetchall() if exists else []
    state, config = _routing(routing_path)
    return {
        "state": state,
        "version": _version(live),
        **({"shares_defaults": True} if live is not None and live[1].settings is None else {}),
        **({"shares": _shares(live[1].settings)} if live is not None and live[1].settings is not None else {}),
        "name": None if live is None else live[1].name,
        "pools": {} if live is None else {
            role: [asdict(candidate) for candidate in pool] for role, pool in live[1].pools.items()
        },
        "catalog": {} if config is None else {
            harness: [{"model": model, "efforts": list(efforts)} for model, efforts in models.items()]
            for harness, models in catalog(connection, config).items()
        },
        "saved_by": None if saved is None else _omit_if_long(saved[0]),
        "saved_at": None if saved is None else epoch.cell(saved[1]),
        "rows": [] if config is None else _rows(live, config),
        "audit": [
            {
                "id": row_id,
                "at": epoch.cell(at),
                "actor": _omit_if_long(actor),
                "action": _omit_if_long(action),
                "result": _omit_if_long(result),
                "error": None if error is None else _omit_if_long(error),
                "previous": _summary(previous),
                "new": _summary(new),
            }
            for row_id, at, actor, action, result, error, previous, new in audit
        ],
        "live": _observed_state(connection, now),
    }


def mix(connection: sqlite3.Connection) -> dict:
    row = None
    if _has_table(connection, "routing_audit"):
        row = connection.execute(_LIVE_QUERY, {"through": None}).fetchone()
    live = _live_row(row)
    return {
        "version": _version(live),
        "name": None if live is None else live[1].name,
        "saved_at": None if row is None else epoch.cell(row[3]),
    }


def observed(db: Path, *, now: float) -> dict:
    report = harness_report.rows(db, since=now - OBSERVED_WINDOW)
    return {role: _observed_role([row for row in report if row.role == role]) for role in _OBSERVED_ROLES}


def _distinct(report: list[harness_report.Row]) -> dict:
    return {
        "tickets": len(frozenset().union(*(row.members for row in report))),
        "risk_high": len(frozenset().union(*(row.members for row in report if row.risk == "high"))),
        "plan_first": len(frozenset().union(*(row.members for row in report if row.plan_first))),
    }


def _observed_role(report: list[harness_report.Row]) -> dict:
    groups: dict[tuple[str, str | None], list[harness_report.Row]] = {}
    for row in report:
        groups.setdefault((row.harness, row.model), []).append(row)
    rows = [{"harness": harness, "model": model, **_distinct(group)} for (harness, model), group in groups.items()]
    role = _distinct(report)
    return {**role, "overlap": sum(row["tickets"] for row in rows) - role["tickets"], "rows": rows}


def _observed_stamp(db: Path) -> float | None:
    uri = f"{db.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)) as connection:
        try:
            row = connection.execute(_OBSERVED_STAMP).fetchone()
        except sqlite3.OperationalError as error:
            if not str(error).startswith("no such table"):
                raise
            return None
    return None if row is None else epoch.cell(row[0])


def refresh_observed(db: Path, *, now: float) -> bool:
    if not db.is_file():
        return False
    stamp = _observed_stamp(db)
    if stamp is not None and 0 <= now - stamp < OBSERVED_FRESH:
        return False
    shares = json.dumps(observed(db, now=now), separators=(",", ":"))
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(_OBSERVED_SCHEMA)
        connection.execute(
            "INSERT OR REPLACE INTO routing_live (id, since, computed_at, shares) VALUES (1, ?, ?, ?)",
            (now - OBSERVED_WINDOW, now, shares),
        )
        connection.execute("COMMIT")
    return True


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


def _shares(settings: Mapping[str, HarnessSetting]) -> dict:
    return {
        harness: {"difficulty": s.difficulty, **{r: getattr(s, r) for r in ROLES if getattr(s, r) is not None}}
        for harness, s in settings.items()
        if harness in KNOWN_HARNESSES
    }


def _canonical(saved: SavedMix) -> str:
    shares = None if saved.settings is None else _shares(saved.settings)
    value = shares
    if saved.pools or saved.name is not None:
        pools = {role: [asdict(c) for c in pool] for role, pool in saved.pools.items()}
        value = {"shares": shares, "pools": pools}
        if saved.name is not None:
            value["name"] = saved.name
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _outcome(connection: sqlite3.Connection, request_id: str) -> Outcome | None:
    found = connection.execute(
        "SELECT id, actor, result, error FROM routing_audit WHERE request_id = ?", (request_id,)
    ).fetchone()
    if found is None:
        return None
    row, actor, result, error = found
    return Outcome(row, result, error, _version(_live(connection, row - 1)), _version(_live(connection, row)), actor)


def recorded_outcome(db: Path, request_id: str) -> Outcome | None:
    uri = f"{db.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN")
        return _outcome(connection, request_id) if _has_table(connection, "routing_audit") else None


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
        parsed = parse_override(value, config, previous=None if live is None else live[1])
        return _Decision.applied(approver, _canonical(parsed))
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
