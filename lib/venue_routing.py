"""Execution venue routing (`local` vs. `cloud`) with audited live settings.

Resolves where a Factory role job executes orthogonally to model/harness
selection (`lib/role_router.py`). Supports:

- Fleet-wide per-role cloud shares (0..100%) and spillover policy
  (`cloud-first-local-fallback`, `local-first-cloud-overflow`, `cloud-only`,
  `local-only`), defaulting to 0% cloud for dev roles until dialed up.
- Per-repository overrides (e.g. `maxharris1/factory`, `maxharris1/Cleffy`,
  `aut0-code/aut0`) and one-click per-ticket overrides (`auto`/`local`/`cloud`)
  stored in SQLite with approver checks, optimistic concurrency, and
  idempotent request handling matching `lib/routing_settings.py`.
- Deterministic per-ticket stickiness via SHA-256 so retries and restarts do
  not flap venues, with `fix` optionally inheriting its ticket's `build` venue.
- Fail-closed local pinning for fast git-maintenance actions
  (`update-from-main`, `rebase`, `merge-only`), repos without a verified cloud
  environment, jobs needing an unverified host capability, and paths listed in `local_only_paths`.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal, get_args
from unicodedata import category

from lib import epoch
from lib.dashboard_config import is_approver
from lib.feeder_gates import matches_at_or_under

Venue = Literal["local", "cloud"]
VenueRole = Literal["plan", "build", "fix", "review", "qa"]
VenuePolicy = Literal[
    "cloud-first-local-fallback",
    "local-first-cloud-overflow",
    "cloud-only",
    "local-only",
]
TicketOverride = Literal["auto", "local", "cloud"]
EditAction = Literal["save", "reset"]
EditReason = Literal[
    "not-approver",
    "changed",
    "bad-shape",
    "unknown-role",
    "bad-share",
    "unknown-policy",
    "bad-repo",
    "bad-ticket",
    "unknown-override",
    "bad-name",
]
VenueReason = Literal[
    "maintenance-local",
    "repo-not-cloud-ready",
    "review-cross-family-not-ready",
    "local-only-path",
    "missing-cloud-capability",
    "ticket-override-local",
    "ticket-override-cloud",
    "ticket-override-cloud-fallback",
    "ticket-override-cloud-held",
    "policy-local-only",
    "inherited-build-venue",
    "inherited-build-cloud-fallback",
    "inherited-build-cloud-held",
    "prefer-cloud-path",
    "weighted-draw-cloud",
    "weighted-draw-local",
    "local-overflow-cloud",
    "local-capacity-available",
    "cloud-fallback-local",
    "cloud-held-unavailable",
]

VENUES: tuple[Venue, ...] = get_args(Venue)
ROLES: tuple[VenueRole, ...] = get_args(VenueRole)
POLICIES: tuple[VenuePolicy, ...] = get_args(VenuePolicy)
TICKET_OVERRIDES: tuple[TicketOverride, ...] = get_args(TicketOverride)
MAINTENANCE_ACTIONS: frozenset[str] = frozenset({"update-from-main", "rebase", "merge-only"})

DEFAULT_POLICY: VenuePolicy = "cloud-first-local-fallback"
DEFAULT_ROLE_SHARES: Mapping[VenueRole, int | None] = MappingProxyType(
    {
        "plan": 0,
        "build": 0,
        "fix": None,  # None means inherit the ticket's build venue
        "review": 0,
        "qa": 100,
    }
)

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_TICKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_OTHER_ACTOR = "(other)"
_TEXT_MAX = 80
_NAME_MAX = 120
_AUDIT_LIMIT = 10

_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS venue_settings_audit (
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

_OVERRIDES_SCHEMA = """
CREATE TABLE IF NOT EXISTS venue_ticket_overrides (
    repo TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    override TEXT NOT NULL CHECK (override IN ('local', 'cloud')),
    updated_at REAL NOT NULL,
    actor TEXT NOT NULL,
    PRIMARY KEY (repo, ticket_id)
)
"""

_OVERRIDE_AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS venue_override_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    actor TEXT NOT NULL,
    repo TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    override TEXT NOT NULL CHECK (override IN ('auto', 'local', 'cloud')),
    request_id TEXT NOT NULL UNIQUE,
    result TEXT NOT NULL CHECK (result IN ('applied', 'refused')),
    error TEXT,
    CHECK ((result = 'refused') = (error IS NOT NULL))
)
"""

_LIVE_QUERY = (
    "SELECT id, action, new, at FROM venue_settings_audit WHERE result = 'applied'"
    " AND (:through IS NULL OR id <= :through) ORDER BY id DESC LIMIT 1"
)
_INSERT_SETTINGS = (
    "INSERT INTO venue_settings_audit (at, actor, action, request_id, result, error, previous, new)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
_AUDIT_QUERY = (
    "SELECT id, at, actor, action, result, error, previous, new"
    " FROM venue_settings_audit ORDER BY id DESC LIMIT ?"
)


class VenueSettingRefused(ValueError):
    def __init__(self, reason: EditReason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RepoVenueSettings:
    policy: VenuePolicy | None = None
    roles: Mapping[VenueRole, int | None] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class VenueSettings:
    policy: VenuePolicy = DEFAULT_POLICY
    roles: Mapping[VenueRole, int | None] = field(default_factory=lambda: DEFAULT_ROLE_SHARES)
    repos: Mapping[str, RepoVenueSettings] = field(default_factory=lambda: MappingProxyType({}))
    name: str | None = None
    version: int | None = None

    def effective_policy(self, repo: str) -> VenuePolicy:
        override = self.repos.get(normalize_repo(repo))
        if override is not None and override.policy is not None:
            return override.policy
        return self.policy

    def effective_share(self, repo: str, role: VenueRole) -> int | None:
        override = self.repos.get(normalize_repo(repo))
        if override is not None and role in override.roles:
            return override.roles[role]
        return self.roles.get(role, DEFAULT_ROLE_SHARES[role])


@dataclass(frozen=True)
class VenueRequest:
    repo: str
    ticket_id: str | int
    role: VenueRole
    action: str | None = None
    touched_paths: tuple[str, ...] = ()
    repo_cloud_ready: bool = False
    cross_family_cloud_review_ready: bool = False
    cloud_healthy: bool = True
    cloud_has_capacity: bool = True
    local_has_capacity: bool = True
    local_only_paths: tuple[str, ...] = ()
    prefer_cloud_paths: tuple[str, ...] = ()
    prior_build_venue: Venue | None = None
    required_capabilities: tuple[str, ...] = ()
    cloud_capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class VenueDecision:
    venue: Venue
    reason: VenueReason
    held: bool
    policy: VenuePolicy
    policy_version: int | None
    share: int | None = None
    draw: float | None = None
    fallback_from: Venue | None = None

    def to_job_detail(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "venue": self.venue,
            "reason": self.reason,
            "held": self.held,
            "policy": self.policy,
            "policy_version": "defaults" if self.policy_version is None else self.policy_version,
        }
        if self.share is not None:
            payload["share"] = self.share
        if self.draw is not None:
            payload["draw"] = round(self.draw, 6)
        if self.fallback_from is not None:
            payload["fallback_from"] = self.fallback_from
        return payload


@dataclass(frozen=True)
class SettingsOutcome:
    row: int
    result: Literal["applied", "refused"]
    error: str | None
    previous: int | None
    new: int | None
    actor: str


@dataclass(frozen=True)
class OverrideOutcome:
    row: int
    result: Literal["applied", "refused"]
    error: str | None
    repo: str
    ticket_id: str
    override: TicketOverride
    actor: str


def normalize_repo(repo: str) -> str:
    return repo.strip().lower()


def _validate_repo(value: object) -> str:
    if type(value) is not str:
        raise VenueSettingRefused("bad-repo")
    cleaned = value.strip()
    if not _REPO_RE.fullmatch(cleaned) or ".." in cleaned:
        raise VenueSettingRefused("bad-repo")
    return cleaned.lower()


def _validate_ticket_id(value: object) -> str:
    if isinstance(value, bool):
        raise VenueSettingRefused("bad-ticket")
    raw = str(value).strip() if isinstance(value, (int, str)) else ""
    if not _TICKET_RE.fullmatch(raw):
        raise VenueSettingRefused("bad-ticket")
    return raw


def _validate_share(role: VenueRole, value: object) -> int | None:
    if value is None and role == "fix":
        return None
    if type(value) is not int or not 0 <= value <= 100:
        raise VenueSettingRefused("bad-share")
    return value


def _validate_roles_map(raw: object) -> Mapping[VenueRole, int | None]:
    if not isinstance(raw, dict):
        raise VenueSettingRefused("bad-shape")
    parsed: dict[VenueRole, int | None] = {}
    for key, val in raw.items():
        if type(key) is not str or key not in ROLES:
            raise VenueSettingRefused("unknown-role")
        parsed[key] = _validate_share(key, val)
    return MappingProxyType(parsed)


def _validate_policy(value: object) -> VenuePolicy:
    if type(value) is not str or value not in POLICIES:
        raise VenueSettingRefused("unknown-policy")
    return value


def _validate_name(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str or len(value) > _NAME_MAX or any(category(ch) == "Cc" for ch in value):
        raise VenueSettingRefused("bad-name")
    return value


def parse_settings(value: object, *, previous: VenueSettings | None = None) -> VenueSettings:
    """Validate a Mission Control live venue settings payload."""
    if not isinstance(value, dict):
        raise VenueSettingRefused("bad-shape")
    allowed_top = frozenset({"policy", "roles", "repos", "name"})
    if set(value) - allowed_top or not value:
        raise VenueSettingRefused("bad-shape")
    base = previous if previous is not None else VenueSettings()

    policy = _validate_policy(value["policy"]) if "policy" in value else base.policy
    if "roles" in value:
        merged_roles: dict[VenueRole, int | None] = dict(DEFAULT_ROLE_SHARES)
        merged_roles.update(base.roles)
        merged_roles.update(_validate_roles_map(value["roles"]))
        roles: Mapping[VenueRole, int | None] = MappingProxyType(merged_roles)
    else:
        roles = base.roles

    repos: dict[str, RepoVenueSettings]
    if "repos" in value:
        raw_repos = value["repos"]
        if not isinstance(raw_repos, dict):
            raise VenueSettingRefused("bad-shape")
        repos = {}
        seen_repos: set[str] = set()
        for raw_repo, raw_cfg in raw_repos.items():
            repo_key = _validate_repo(raw_repo)
            if repo_key in seen_repos:
                raise VenueSettingRefused("bad-repo")
            seen_repos.add(repo_key)
            if not isinstance(raw_cfg, dict):
                raise VenueSettingRefused("bad-shape")
            if set(raw_cfg) - {"policy", "roles"}:
                raise VenueSettingRefused("bad-shape")
            repo_policy = _validate_policy(raw_cfg["policy"]) if raw_cfg.get("policy") is not None else None
            repo_roles = _validate_roles_map(raw_cfg["roles"]) if "roles" in raw_cfg else MappingProxyType({})
            if repo_policy is not None or repo_roles:
                repos[repo_key] = RepoVenueSettings(policy=repo_policy, roles=repo_roles)
    else:
        repos = dict(base.repos)

    name = _validate_name(value["name"]) if "name" in value else base.name
    return VenueSettings(
        policy=policy,
        roles=roles,
        repos=MappingProxyType(repos),
        name=name,
        version=base.version,
    )


def _canonical_settings(settings: VenueSettings) -> str:
    payload: dict[str, object] = {
        "policy": settings.policy,
        "roles": {role: settings.roles.get(role, DEFAULT_ROLE_SHARES[role]) for role in ROLES},
        "repos": {
            repo: {
                **({"policy": cfg.policy} if cfg.policy is not None else {}),
                **({"roles": {r: cfg.roles[r] for r in ROLES if r in cfg.roles}} if cfg.roles else {}),
            }
            for repo, cfg in sorted(settings.repos.items())
        },
    }
    if settings.name is not None:
        payload["name"] = settings.name
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def ensure_tables(connection: sqlite3.Connection) -> None:
    connection.execute(_SETTINGS_SCHEMA)
    connection.execute(_OVERRIDES_SCHEMA)
    connection.execute(_OVERRIDE_AUDIT_SCHEMA)


def _live_row(connection: sqlite3.Connection, through: int | None = None) -> tuple[int, VenueSettings] | None:
    if not _has_table(connection, "venue_settings_audit"):
        return None
    row = connection.execute(_LIVE_QUERY, {"through": through}).fetchone()
    if row is None:
        return None
    row_id, action, raw, _ = row
    if action != "save" or not isinstance(raw, str):
        return None
    try:
        parsed = parse_settings(json.loads(raw))
    except (ValueError, RecursionError, VenueSettingRefused):
        return None
    return row_id, VenueSettings(
        policy=parsed.policy,
        roles=parsed.roles,
        repos=parsed.repos,
        name=parsed.name,
        version=row_id,
    )


def live_settings(connection: sqlite3.Connection) -> VenueSettings:
    """Read the current applied venue settings, falling back to safe 0% defaults."""
    try:
        live = _live_row(connection)
    except sqlite3.Error:
        live = None
    return VenueSettings() if live is None else live[1]


def _settings_outcome(connection: sqlite3.Connection, request_id: str) -> SettingsOutcome | None:
    found = connection.execute(
        "SELECT id, actor, result, error FROM venue_settings_audit WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if found is None:
        return None
    row_id, actor, result, error = found
    prev_live = _live_row(connection, row_id - 1)
    curr_live = _live_row(connection, row_id)
    return SettingsOutcome(
        row=row_id,
        result=result,
        error=error,
        previous=None if prev_live is None else prev_live[0],
        new=None if curr_live is None else curr_live[0],
        actor=actor,
    )


def change_settings(
    db: Path,
    *,
    request_id: str,
    actor: str,
    approver: str,
    action: EditAction,
    expect: int | None,
    value: object = None,
    now: float,
) -> SettingsOutcome:
    """Apply or refuse a Mission Control venue routing save/reset atomically."""
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ensure_tables(connection)
        existing = _settings_outcome(connection, request_id)
        if existing is None:
            live = _live_row(connection)
            version = None if live is None else live[0]
            previous = "defaults" if live is None else _canonical_settings(live[1])
            if not is_approver(actor, approver):
                rec_actor, res, err, new_val = _OTHER_ACTOR, "refused", "not-approver", "refused"
            elif type(expect) is not type(version) or expect != version:
                rec_actor, res, err, new_val = approver, "refused", "changed", "refused"
            elif action == "reset":
                rec_actor, res, err, new_val = approver, "applied", None, "defaults"
            else:
                try:
                    parsed = parse_settings(value, previous=None if live is None else live[1])
                except VenueSettingRefused as refused:
                    rec_actor, res, err, new_val = approver, "refused", refused.reason, "refused"
                else:
                    rec_actor, res, err, new_val = approver, "applied", None, _canonical_settings(parsed)
            connection.execute(
                _INSERT_SETTINGS,
                (now, rec_actor, action, request_id, res, err, previous, new_val),
            )
            existing = _settings_outcome(connection, request_id)
        connection.execute("COMMIT")
        assert existing is not None
        return existing


def read_ticket_override(connection: sqlite3.Connection, repo: str, ticket_id: str | int) -> TicketOverride:
    if not _has_table(connection, "venue_ticket_overrides"):
        return "auto"
    row = connection.execute(
        "SELECT override FROM venue_ticket_overrides WHERE repo = ? AND ticket_id = ?",
        (normalize_repo(repo), str(ticket_id).strip()),
    ).fetchone()
    if row is None or row[0] not in ("local", "cloud"):
        return "auto"
    return row[0]


def list_ticket_overrides(connection: sqlite3.Connection) -> list[dict[str, object]]:
    if not _has_table(connection, "venue_ticket_overrides"):
        return []
    rows = connection.execute(
        "SELECT repo, ticket_id, override, updated_at, actor"
        " FROM venue_ticket_overrides ORDER BY updated_at DESC, repo ASC, ticket_id ASC"
    ).fetchall()
    return [
        {
            "repo": repo,
            "ticket_id": ticket_id,
            "override": override,
            "updated_at": epoch.cell(updated_at),
            "actor": _trim_text(actor),
        }
        for repo, ticket_id, override, updated_at, actor in rows
    ]


def set_ticket_override(
    db: Path,
    *,
    request_id: str,
    actor: str,
    approver: str,
    repo: str,
    ticket_id: str | int,
    override: object,
    now: float,
) -> OverrideOutcome:
    """Apply or clear a one-click per-ticket Local/Cloud override from Mission Control."""
    with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ensure_tables(connection)
        found = connection.execute(
            "SELECT id, actor, repo, ticket_id, override, result, error"
            " FROM venue_override_audit WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if found is None:
            error: str | None = None
            rec_actor = approver if is_approver(actor, approver) else _OTHER_ACTOR
            norm_repo = ""
            norm_ticket = ""
            norm_override: TicketOverride = "auto"
            if not is_approver(actor, approver):
                error = "not-approver"
            else:
                try:
                    norm_repo = _validate_repo(repo)
                    norm_ticket = _validate_ticket_id(ticket_id)
                    if type(override) is not str or override not in TICKET_OVERRIDES:
                        raise VenueSettingRefused("unknown-override")
                    norm_override = override
                except VenueSettingRefused as refused:
                    error = refused.reason
            result: Literal["applied", "refused"] = "applied" if error is None else "refused"
            if result == "applied":
                if norm_override == "auto":
                    connection.execute(
                        "DELETE FROM venue_ticket_overrides WHERE repo = ? AND ticket_id = ?",
                        (norm_repo, norm_ticket),
                    )
                else:
                    connection.execute(
                        "INSERT INTO venue_ticket_overrides (repo, ticket_id, override, updated_at, actor)"
                        " VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(repo, ticket_id) DO UPDATE SET"
                        " override = excluded.override, updated_at = excluded.updated_at, actor = excluded.actor",
                        (norm_repo, norm_ticket, norm_override, now, rec_actor),
                    )
            cursor = connection.execute(
                "INSERT INTO venue_override_audit (at, actor, repo, ticket_id, override, request_id, result, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (now, rec_actor, norm_repo, norm_ticket, norm_override, request_id, result, error),
            )
            row_id = int(cursor.lastrowid or 0)
            outcome = OverrideOutcome(row_id, result, error, norm_repo, norm_ticket, norm_override, rec_actor)
        else:
            row_id, rec_actor, norm_repo, norm_ticket, norm_override, result, error = found
            outcome = OverrideOutcome(row_id, result, error, norm_repo, norm_ticket, norm_override, rec_actor)
        connection.execute("COMMIT")
        return outcome


def _trim_text(value: object) -> str:
    text = str(value)
    return "[long value omitted]" if len(text) > _TEXT_MAX else text


def editor_snapshot(connection: sqlite3.Connection) -> dict[str, object]:
    """Read-only Mission Control snapshot of live venue routing dials and audit history."""
    live = _live_row(connection)
    settings = VenueSettings() if live is None else live[1]
    saved_meta = None
    audit_rows: list[tuple[object, ...]] = []
    if _has_table(connection, "venue_settings_audit"):
        if live is not None:
            saved_meta = connection.execute(
                "SELECT actor, at FROM venue_settings_audit WHERE id = ?", (live[0],)
            ).fetchone()
        audit_rows = connection.execute(_AUDIT_QUERY, (_AUDIT_LIMIT,)).fetchall()
    return {
        "version": settings.version,
        "policy": settings.policy,
        "name": settings.name,
        "roles": {role: settings.roles.get(role, DEFAULT_ROLE_SHARES[role]) for role in ROLES},
        "repos": {
            repo: {
                "policy": cfg.policy,
                "roles": {r: cfg.roles[r] for r in ROLES if r in cfg.roles},
            }
            for repo, cfg in sorted(settings.repos.items())
        },
        "saved_by": None if saved_meta is None else _trim_text(saved_meta[0]),
        "saved_at": None if saved_meta is None else epoch.cell(saved_meta[1]),
        "ticket_overrides": list_ticket_overrides(connection),
        "audit": [
            {
                "id": row_id,
                "at": epoch.cell(at),
                "actor": _trim_text(actor),
                "action": _trim_text(action),
                "result": _trim_text(result),
                "error": None if error is None else _trim_text(error),
            }
            for row_id, at, actor, action, result, error, _, _ in audit_rows
        ],
    }


def _matches_any(touched: Sequence[str], patterns: Sequence[str]) -> bool:
    return bool(touched and patterns and any(matches_at_or_under(patterns, path) for path in touched))


def _ticket_draw(repo: str, ticket_id: str | int, role: VenueRole) -> float:
    """Monotonic per-ticket draw seed (excludes global version so ramps never flap tickets)."""
    seed = f"{normalize_repo(repo)}#{str(ticket_id).strip()}:venue:{role}"
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _apply_cloud_availability(
    *,
    policy: VenuePolicy,
    policy_version: int | None,
    cloud_available: bool,
    primary_reason: VenueReason,
    fallback_reason: VenueReason,
    held_reason: VenueReason,
    share: int | None = None,
    draw: float | None = None,
) -> VenueDecision:
    if cloud_available:
        return VenueDecision(
            venue="cloud",
            reason=primary_reason,
            held=False,
            policy=policy,
            policy_version=policy_version,
            share=share,
            draw=draw,
        )
    if policy == "cloud-only":
        return VenueDecision(
            venue="cloud",
            reason=held_reason,
            held=True,
            policy=policy,
            policy_version=policy_version,
            share=share,
            draw=draw,
        )
    return VenueDecision(
        venue="local",
        reason=fallback_reason,
        held=False,
        policy=policy,
        policy_version=policy_version,
        share=share,
        draw=draw,
        fallback_from="cloud",
    )


def resolve_venue(
    request: VenueRequest,
    settings: VenueSettings | None = None,
    *,
    ticket_override: TicketOverride = "auto",
) -> VenueDecision:
    """Resolve whether a job executes locally or in the cloud, deterministically."""
    cfg = settings if settings is not None else VenueSettings()
    policy = cfg.effective_policy(request.repo)
    cloud_available = request.cloud_healthy and request.cloud_has_capacity

    # 1. Fast git maintenance jobs always stay local fail-closed (cloud sandboxes have no git push/merge creds).
    if request.action in MAINTENANCE_ACTIONS:
        return VenueDecision("local", "maintenance-local", False, policy, cfg.version)

    # 2. Explicit local ticket override wins immediately.
    if ticket_override == "local":
        return VenueDecision("local", "ticket-override-local", False, policy, cfg.version)

    # 3. Fail closed to local when repo lacks a verified cloud env, review lacks cross-family cloud support,
    #    touched paths intersect local-only paths (including directory touches), or no cloud env is
    #    verified to have a host capability the job needs.
    if not request.repo_cloud_ready:
        return VenueDecision("local", "repo-not-cloud-ready", False, policy, cfg.version)
    if request.role == "review" and not request.cross_family_cloud_review_ready:
        return VenueDecision("local", "review-cross-family-not-ready", False, policy, cfg.version)
    if _matches_any(request.touched_paths, request.local_only_paths):
        return VenueDecision("local", "local-only-path", False, policy, cfg.version)
    if not request.cloud_capabilities.issuperset(request.required_capabilities):
        return VenueDecision("local", "missing-cloud-capability", False, policy, cfg.version)

    # 4. Explicit cloud ticket override.
    if ticket_override == "cloud":
        return _apply_cloud_availability(
            policy=policy,
            policy_version=cfg.version,
            cloud_available=cloud_available,
            primary_reason="ticket-override-cloud",
            fallback_reason="ticket-override-cloud-fallback",
            held_reason="ticket-override-cloud-held",
        )

    # 5. Policy hard local-only mode.
    if policy == "local-only":
        return VenueDecision("local", "policy-local-only", False, policy, cfg.version)

    # 6. `fix` inherits the ticket's `build` venue when its dial is set to inherit (None),
    #    while still honoring `build == 0` kill-switches, `cloud-only` policy, and correlated draws.
    draw_role: VenueRole = request.role
    share = cfg.effective_share(request.repo, request.role)
    if request.role == "fix" and share is None:
        build_share = cfg.effective_share(request.repo, "build") or 0
        if build_share == 0:
            return VenueDecision("local", "weighted-draw-local", False, policy, cfg.version, share=0)
        if policy == "cloud-only" and build_share == 100:
            return _apply_cloud_availability(
                policy=policy,
                policy_version=cfg.version,
                cloud_available=cloud_available,
                primary_reason="weighted-draw-cloud",
                fallback_reason="cloud-fallback-local",
                held_reason="cloud-held-unavailable",
                share=100,
                draw=0.0,
            )
        if request.prior_build_venue == "cloud":
            return _apply_cloud_availability(
                policy=policy,
                policy_version=cfg.version,
                cloud_available=cloud_available,
                primary_reason="inherited-build-venue",
                fallback_reason="inherited-build-cloud-fallback",
                held_reason="inherited-build-cloud-held",
                share=build_share,
            )
        if request.prior_build_venue == "local":
            return VenueDecision("local", "inherited-build-venue", False, policy, cfg.version, share=build_share)
        share = build_share
        draw_role = "build"

    assert share is not None

    # 7. Zero share always resolves local across all spillover policies.
    if share == 0:
        return VenueDecision("local", "weighted-draw-local", False, policy, cfg.version, share=0)

    # 8. Local-first overflow policy: keep local busy first, burst overflow to cloud when share > 0.
    if policy == "local-first-cloud-overflow":
        if request.local_has_capacity:
            return VenueDecision("local", "local-capacity-available", False, policy, cfg.version, share=share)
        return _apply_cloud_availability(
            policy=policy,
            policy_version=cfg.version,
            cloud_available=cloud_available,
            primary_reason="local-overflow-cloud",
            fallback_reason="cloud-fallback-local",
            held_reason="cloud-held-unavailable",
            share=share,
        )

    # 9. UI / prefer-cloud paths promote directly to cloud whenever cloud share is enabled (> 0).
    if _matches_any(request.touched_paths, request.prefer_cloud_paths):
        return _apply_cloud_availability(
            policy=policy,
            policy_version=cfg.version,
            cloud_available=cloud_available,
            primary_reason="prefer-cloud-path",
            fallback_reason="cloud-fallback-local",
            held_reason="cloud-held-unavailable",
            share=share,
        )

    # 10. Deterministic monotonic per-ticket weighted draw against 1..100% cloud share.
    if share == 100:
        return _apply_cloud_availability(
            policy=policy,
            policy_version=cfg.version,
            cloud_available=cloud_available,
            primary_reason="weighted-draw-cloud",
            fallback_reason="cloud-fallback-local",
            held_reason="cloud-held-unavailable",
            share=100,
            draw=0.0,
        )

    value = _ticket_draw(request.repo, request.ticket_id, draw_role)
    if value < share / 100.0:
        return _apply_cloud_availability(
            policy=policy,
            policy_version=cfg.version,
            cloud_available=cloud_available,
            primary_reason="weighted-draw-cloud",
            fallback_reason="cloud-fallback-local",
            held_reason="cloud-held-unavailable",
            share=share,
            draw=value,
        )
    return VenueDecision(
        venue="local",
        reason="weighted-draw-local",
        held=False,
        policy=policy,
        policy_version=cfg.version,
        share=share,
        draw=value,
    )
