from __future__ import annotations

import sqlite3
import subprocess
from collections import deque
from collections.abc import Iterable, Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from lib.knowledge_claims import (
    _OPAQUE_ID,
    ClaimAuthority,
    ClaimId,
    ClaimResolutionQuery,
    ClaimResolutionResult,
    ClaimRevision,
    ClaimState,
    InvalidClaimError,
    InvalidScopeError,
    KnowledgeClaim,
    UnauthorizedScopeError,
    WithheldReason,
    _authorize_query,
    _evaluate_scope,
    _validate_claim_key,
    _validate_utc,
)
from lib.knowledge_claims import claim_id as validate_claim_id
from lib.knowledge_sources import GuidanceEntry, index_guidance
from lib.knowledge_store import (
    KnowledgeMigrationError,
    KnowledgeStore,
    KnowledgeStoreError,
    claim_fingerprint,
)
from lib.orch_yml import APP_BOTS, OrchConfig, Project, approvals
from lib.project_identity import (
    ProjectId,
    ProjectIdentityError,
    ProjectIdentityRegistry,
    RepoKey,
    normalize_repo,
)
from lib.project_identity import project_id as validate_project_id
from lib.project_manifest import ProjectManifest
from lib.project_rules import FactoryRead

CallerRole = Literal["operator", "driver"]
ErrorCode = Literal[
    "untrusted-caller",
    "foreign-project",
    "foreign-owner",
    "invalid-scope",
    "store-unavailable",
    "schema-mismatch",
    "guidance-unavailable",
]
FreshnessState = Literal["no-expiry", "valid-until-expiry", "expired"]
_LINEAR_PREFIX = "linear:"


class KnowledgeCommandError(ValueError):
    """A refusal whose message never reveals foreign projects, owners or claims."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CallerAuth:
    caller: str
    role: CallerRole
    source_kind: Literal["human_decision", "code_observation"]
    tracker: Literal["github", "linear"]
    identities: tuple[str, ...]


@dataclass(frozen=True)
class ScopedKnowledgeQuery:
    caller: CallerAuth
    registry: ProjectIdentityRegistry
    query: ClaimResolutionQuery
    project_id: ProjectId
    repo: str | None
    repo_key: RepoKey | None


@dataclass(frozen=True)
class WhyCurrent:
    scope_match: str
    authority: ClaimAuthority
    authority_rank: int
    overridden_claim_ids: tuple[ClaimId, ...]
    supersedes: tuple[ClaimId, ...]
    freshness: FreshnessState
    expires_at: datetime | None
    evaluated_at: datetime
    conflicts: tuple[ClaimId, ...]
    revision_anchor: str
    summary: str


@dataclass(frozen=True)
class ClaimInspection:
    claim: KnowledgeClaim
    status: Literal["current", "withheld"]
    withheld_reason: WithheldReason | None
    withheld_detail: str | None
    related_claim_ids: tuple[ClaimId, ...]
    fingerprint: str
    why_current: WhyCurrent | None


def _normalize_guidance_paths(value: object, field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise KnowledgeCommandError("invalid-scope", f"{field} must be an iterable of strings")
    items = list(value)
    if any(not isinstance(item, str) for item in items):
        raise KnowledgeCommandError("invalid-scope", f"{field} must be an iterable of strings")
    if isinstance(value, AbstractSet):
        return tuple(sorted(items))
    return tuple(items)


@dataclass(frozen=True)
class GuidanceRequest:
    checkout: Path
    project: Project
    factory: FactoryRead
    manifest: ProjectManifest
    changed_files: tuple[str, ...] = ()
    documents: tuple[str, ...] = ()
    permitted_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field in ("changed_files", "documents", "permitted_paths"):
            object.__setattr__(self, field, _normalize_guidance_paths(getattr(self, field), field))


@dataclass(frozen=True)
class GuidanceInspection:
    entry: GuidanceEntry
    anchor: str
    scope_match: str
    factory_ref: str
    git_sha: str


@dataclass(frozen=True)
class InspectionResult:
    project_id: ProjectId
    repo: str | None
    evaluated_at: datetime
    claims: tuple[ClaimInspection, ...]
    guidance: tuple[GuidanceInspection, ...] = ()
    guidance_findings: tuple[tuple[str, str], ...] = ()


def _untrusted() -> KnowledgeCommandError:
    return KnowledgeCommandError("untrusted-caller", "caller is not authorized for knowledge commands")


def _guidance_unavailable() -> KnowledgeCommandError:
    return KnowledgeCommandError("guidance-unavailable", "trusted guidance is not available")


def _eligibility(config: OrchConfig, caller: str) -> tuple[
    Literal["github", "linear"], tuple[str, ...] | None, tuple[str, ...] | None
]:
    """The tracker, then operator and driver identities; None where the caller is not eligible."""
    approval = approvals(config)
    driver_bots = frozenset(APP_BOTS) | {project.grok_bot for project in config.projects}
    if caller.startswith(_LINEAR_PREFIX):
        mapped = config.trusted_linear_users.get(caller, frozenset())
        operator = tuple(sorted(mapped)) if approval.may_approve_linear(caller) else None
        drivers = mapped & driver_bots
        return "linear", operator, tuple(sorted(drivers)) if drivers else None

    folded = caller.casefold()
    trusted_keys = [login for login in config.trusted_logins if login.casefold() == folded]
    mapped = frozenset().union(*(config.trusted_logins[login] for login in trusted_keys))

    operator: tuple[str, ...] | None = None
    if not (folded.endswith("[bot]") or folded in approval.app_logins):
        if approval.app_trust or config.approver_logins is not None:
            eligible = approval.may_approve(caller)
        else:
            eligible = bool(trusted_keys)
        operator = tuple(sorted(mapped)) if eligible else None

    app_bot = approval.app_bot(caller)
    if app_bot is not None:
        driver = None if trusted_keys and app_bot not in mapped else (app_bot,)
    else:
        drivers = mapped & driver_bots
        driver = tuple(sorted(drivers)) if drivers else None
    return "github", operator, driver


def authorize_caller(config: OrchConfig, caller: str, *, role: CallerRole | None = None) -> CallerAuth:
    """Resolve caller to an operator or driver from orch.yml trust roots, failing closed."""
    if (
        not isinstance(caller, str)
        or _OPAQUE_ID.fullmatch(caller) is None
        or caller == _LINEAR_PREFIX
        or role not in (None, "operator", "driver")
    ):
        raise _untrusted()
    tracker, operator, driver = _eligibility(config, caller)
    if role in (None, "operator") and operator is not None:
        return CallerAuth(caller, "operator", "human_decision", tracker, operator)
    if role in (None, "driver") and driver is not None:
        return CallerAuth(caller, "driver", "code_observation", tracker, driver)
    raise _untrusted()


def build_scoped_query(
    config: OrchConfig,
    *,
    caller: str,
    role: CallerRole | None = None,
    repo: str | None = None,
    project_id: str | None = None,
    registry: ProjectIdentityRegistry | None = None,
    owner_id: str | None = None,
    subsystems: Sequence[str] = (),
    initiative_id: str | None = None,
    ticket_id: str | None = None,
    include_global: bool = False,
) -> ScopedKnowledgeQuery:
    """Authorize caller, then build a private-by-default query bound to one registered project."""
    auth = authorize_caller(config, caller, role=role)
    if repo is None and project_id is None:
        raise KnowledgeCommandError("foreign-project", "a repo or project id is required")
    if not isinstance(include_global, bool):
        raise KnowledgeCommandError("invalid-scope", "include_global must be a boolean")
    if owner_id is not None:
        if auth.tracker == "linear":
            same_owner = owner_id == auth.caller
        else:
            same_owner = isinstance(owner_id, str) and owner_id.casefold() == auth.caller.casefold()
        if not same_owner:
            raise KnowledgeCommandError("foreign-owner", "owner_id must be the caller")

    try:
        resolved_registry = registry if registry is not None else ProjectIdentityRegistry.from_orch_config(config)
        pid = validate_project_id(project_id) if project_id is not None else None
    except ProjectIdentityError as exc:
        raise KnowledgeCommandError("foreign-project", "project is not available to this caller") from exc
    try:
        raw_query = ClaimResolutionQuery(
            requester_repo=repo,
            project_id=pid,
            owner_id=owner_id,
            subsystems=subsystems,
            initiative_id=initiative_id,
            ticket_id=ticket_id,
            include_global=include_global,
        )
    except InvalidScopeError as exc:
        raise KnowledgeCommandError("invalid-scope", "query scope is invalid") from exc
    try:
        resolved_pid, resolved_repo, resolved_repo_key = _authorize_query(resolved_registry, raw_query)
    except (ProjectIdentityError, UnauthorizedScopeError) as exc:
        raise KnowledgeCommandError("foreign-project", "project is not available to this caller") from exc

    query = ClaimResolutionQuery(
        requester_repo=resolved_repo,
        project_id=resolved_pid,
        owner_id=raw_query.owner_id,
        subsystems=raw_query.subsystems,
        initiative_id=raw_query.initiative_id,
        ticket_id=raw_query.ticket_id,
        include_global=include_global,
    )
    return ScopedKnowledgeQuery(auth, resolved_registry, query, resolved_pid, resolved_repo, resolved_repo_key)


def _format_revision_anchor(revision: ClaimRevision) -> str:
    if revision.ref is not None and revision.git_sha is not None:
        return f"{revision.ref}@{revision.git_sha} (v{revision.version})"
    anchor = revision.ref or revision.git_sha or revision.content_hash
    if anchor is not None:
        return f"{anchor} (v{revision.version})"
    return f"v{revision.version}"


def _freshness(claim: KnowledgeClaim, evaluated_at: datetime) -> FreshnessState:
    if claim.is_expired(evaluated_at):
        return "expired"
    if claim.expires_at is None:
        return "no-expiry"
    return "valid-until-expiry"


def _collect_supersedes_lineage(
    start_id: ClaimId,
    direct_edges: Mapping[ClaimId, Sequence[ClaimId]],
) -> tuple[ClaimId, ...]:
    seen: set[ClaimId] = {start_id}
    queue: deque[ClaimId] = deque([start_id])
    lineage: list[ClaimId] = []
    while queue:
        current = queue.popleft()
        for target in sorted(direct_edges.get(current, ())):
            if target not in seen:
                seen.add(target)
                lineage.append(target)
                queue.append(target)
    return tuple(lineage)


def _sanitize_claim_links(
    claim: KnowledgeClaim,
    in_scope_ids: frozenset[ClaimId],
) -> KnowledgeClaim:
    supersedes = tuple(cid for cid in claim.supersedes if cid in in_scope_ids)
    drop_superseded_by = claim.superseded_by is not None and claim.superseded_by not in in_scope_ids
    if supersedes == claim.supersedes and not drop_superseded_by:
        return claim
    if drop_superseded_by:
        return replace(claim, supersedes=supersedes, superseded_by=None, state=ClaimState.ACTIVE)
    return replace(claim, supersedes=supersedes)


def _format_why_summary(
    claim: KnowledgeClaim,
    *,
    scope_match: str,
    revision_anchor: str,
    freshness: FreshnessState,
    supersedes: tuple[ClaimId, ...],
    overridden_claim_ids: tuple[ClaimId, ...],
    conflicts: tuple[ClaimId, ...],
) -> str:
    parts = [
        f"Current {claim.authority.value} claim ({scope_match}) from {claim.source.kind} "
        f"by {claim.source.actor} ({claim.source.ref}) at {revision_anchor}, {freshness}"
    ]
    if supersedes:
        parts.append(f"supersedes {len(supersedes)}")
    if overridden_claim_ids:
        parts.append(f"overrides {len(overridden_claim_ids)}")
    if conflicts:
        parts.append(f"conflicts with {len(conflicts)}")
    return "; ".join(parts) + "."


def _inspect_guidance(
    scoped: ScopedKnowledgeQuery,
    result: ClaimResolutionResult,
    guidance: GuidanceRequest,
) -> tuple[tuple[GuidanceInspection, ...], tuple[tuple[str, str], ...]]:
    if (
        not isinstance(guidance.checkout, Path)
        or not isinstance(guidance.project, Project)
        or not isinstance(guidance.factory, FactoryRead)
        or not isinstance(guidance.manifest, ProjectManifest)
        or result.repo is None
        or scoped.repo != result.repo
        or scoped.project_id != result.project_id
        or scoped.repo_key != result.repo_key
    ):
        raise _guidance_unavailable()
    try:
        project_repo = normalize_repo(guidance.project.repo)
        binding = scoped.registry.resolve_binding(result.repo)
    except ProjectIdentityError as exc:
        raise _guidance_unavailable() from exc
    if (
        project_repo != result.repo
        or guidance.manifest.project_id != result.project_id
        or binding.project_id != result.project_id
        or binding.trusted_ref is None
        or guidance.project.factory_ref != binding.trusted_ref
    ):
        raise _guidance_unavailable()
    try:
        index = index_guidance(
            guidance.checkout,
            guidance.project,
            guidance.factory,
            guidance.manifest,
            changed_files=guidance.changed_files,
            documents=guidance.documents,
            permitted_paths=guidance.permitted_paths,
        )
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise _guidance_unavailable() from exc

    inspections: list[GuidanceInspection] = []
    for entry in index.entries:
        permitted, scope_match = _evaluate_scope(
            entry.scope,
            resolved_project_id=result.project_id,
            resolved_repo_key=result.repo_key,
            query=scoped.query,
        )
        if not permitted:
            continue
        if entry.revision.ref is None or entry.revision.git_sha is None:
            raise _guidance_unavailable()
        inspections.append(
            GuidanceInspection(
                entry=entry,
                anchor=entry.anchor,
                scope_match=scope_match,
                factory_ref=entry.revision.ref,
                git_sha=entry.revision.git_sha,
            )
        )
    return tuple(inspections), index.findings


def inspect_knowledge(
    scoped: ScopedKnowledgeQuery,
    store: KnowledgeStore,
    *,
    now: datetime | None = None,
    claim_key: str | None = None,
    claim_id: str | None = None,
    include_superseded: bool = False,
    include_expired: bool = False,
    include_conflicting: bool = False,
    include_overridden: bool = False,
    include_revoked: bool = False,
    guidance: GuidanceRequest | None = None,
) -> InspectionResult:
    """Inspect active claims, optional in-scope history, and optional trusted guidance."""
    if not isinstance(scoped, ScopedKnowledgeQuery):
        raise _untrusted()

    flag_reasons: tuple[tuple[str, object, WithheldReason], ...] = (
        ("include_superseded", include_superseded, WithheldReason.SUPERSEDED),
        ("include_expired", include_expired, WithheldReason.EXPIRED),
        ("include_conflicting", include_conflicting, WithheldReason.CONFLICTING),
        ("include_overridden", include_overridden, WithheldReason.OVERRIDDEN_BY_AUTHORITY),
        ("include_revoked", include_revoked, WithheldReason.REVOKED),
    )
    included_reasons: set[WithheldReason] = set()
    for name, value, reason in flag_reasons:
        if not isinstance(value, bool):
            raise KnowledgeCommandError("invalid-scope", f"{name} must be a boolean")
        if value:
            included_reasons.add(reason)

    if guidance is not None and not isinstance(guidance, GuidanceRequest):
        raise KnowledgeCommandError("invalid-scope", "guidance must be a GuidanceRequest")

    try:
        eval_now = None if now is None else _validate_utc(now, "now")
        target_key = None if claim_key is None else _validate_claim_key(claim_key)
        target_id = None if claim_id is None else validate_claim_id(claim_id)
    except InvalidClaimError as exc:
        raise KnowledgeCommandError("invalid-scope", "inspection filter is invalid") from exc

    try:
        result = store.read(scoped.query, registry=scoped.registry, now=eval_now)
    except KnowledgeMigrationError as exc:
        raise KnowledgeCommandError("schema-mismatch", "knowledge store schema does not match") from exc
    except (KnowledgeStoreError, sqlite3.Error) as exc:
        raise KnowledgeCommandError("store-unavailable", "knowledge store is not available") from exc
    except (ProjectIdentityError, UnauthorizedScopeError) as exc:
        raise KnowledgeCommandError("foreign-project", "project is not available to this caller") from exc
    except (InvalidClaimError, InvalidScopeError) as exc:
        raise KnowledgeCommandError("invalid-scope", "inspection query is invalid") from exc

    guidance_inspections, guidance_findings = (
        _inspect_guidance(scoped, result, guidance) if guidance is not None else ((), ())
    )

    non_foreign = tuple(item for item in result.withheld if item.reason is not WithheldReason.FOREIGN)
    in_scope_ids = frozenset(claim.claim_id for claim in result.active) | frozenset(
        item.claim.claim_id for item in non_foreign
    )

    supersedes_direct: dict[ClaimId, list[ClaimId]] = {}
    overridden_by: dict[ClaimId, list[ClaimId]] = {}
    conflicts_by_key: dict[str, list[ClaimId]] = {}
    conflicts_by_related: dict[ClaimId, list[ClaimId]] = {}

    for item in non_foreign:
        cid = item.claim.claim_id
        related = tuple(rel for rel in item.related_claim_ids if rel in in_scope_ids and rel != cid)
        if item.reason is WithheldReason.SUPERSEDED:
            for superseder_id in related:
                supersedes_direct.setdefault(superseder_id, []).append(cid)
        elif item.reason is WithheldReason.OVERRIDDEN_BY_AUTHORITY:
            for winner_id in related:
                overridden_by.setdefault(winner_id, []).append(cid)
        elif item.reason is WithheldReason.CONFLICTING:
            conflicts_by_key.setdefault(item.claim.claim_key, []).append(cid)
            for rel in related:
                conflicts_by_related.setdefault(rel, []).append(cid)

    inspections: list[ClaimInspection] = []
    for claim in result.active:
        if target_key is not None and claim.claim_key != target_key:
            continue
        if target_id is not None and claim.claim_id != target_id:
            continue
        _permitted, scope_match = _evaluate_scope(
            claim.scope,
            resolved_project_id=result.project_id,
            resolved_repo_key=result.repo_key,
            query=scoped.query,
        )
        supersedes = _collect_supersedes_lineage(claim.claim_id, supersedes_direct)
        overridden = tuple(sorted(set(overridden_by.get(claim.claim_id, ()))))
        conflicts = tuple(
            sorted(
                {
                    cid
                    for cid in (
                        *conflicts_by_key.get(claim.claim_key, ()),
                        *conflicts_by_related.get(claim.claim_id, ()),
                    )
                    if cid != claim.claim_id
                }
            )
        )
        freshness = _freshness(claim, result.evaluated_at)
        revision_anchor = _format_revision_anchor(claim.revision)
        why = WhyCurrent(
            scope_match=scope_match,
            authority=claim.authority,
            authority_rank=claim.authority.rank,
            overridden_claim_ids=overridden,
            supersedes=supersedes,
            freshness=freshness,
            expires_at=claim.expires_at,
            evaluated_at=result.evaluated_at,
            conflicts=conflicts,
            revision_anchor=revision_anchor,
            summary=_format_why_summary(
                claim,
                scope_match=scope_match,
                revision_anchor=revision_anchor,
                freshness=freshness,
                supersedes=supersedes,
                overridden_claim_ids=overridden,
                conflicts=conflicts,
            ),
        )
        inspections.append(
            ClaimInspection(
                claim=_sanitize_claim_links(claim, in_scope_ids),
                status="current",
                withheld_reason=None,
                withheld_detail=None,
                related_claim_ids=(),
                fingerprint=claim_fingerprint(claim),
                why_current=why,
            )
        )

    for item in non_foreign:
        if item.reason not in included_reasons:
            continue
        claim = item.claim
        if target_key is not None and claim.claim_key != target_key:
            continue
        if target_id is not None and claim.claim_id != target_id:
            continue
        related = tuple(rel for rel in item.related_claim_ids if rel in in_scope_ids and rel != claim.claim_id)
        inspections.append(
            ClaimInspection(
                claim=_sanitize_claim_links(claim, in_scope_ids),
                status="withheld",
                withheld_reason=item.reason,
                withheld_detail=item.detail,
                related_claim_ids=related,
                fingerprint=claim_fingerprint(claim),
                why_current=None,
            )
        )

    return InspectionResult(
        project_id=result.project_id,
        repo=result.repo,
        evaluated_at=result.evaluated_at,
        claims=tuple(inspections),
        guidance=guidance_inspections,
        guidance_findings=guidance_findings,
    )
