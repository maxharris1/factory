from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence, Set as AbstractSet
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from lib import config_home
from lib.commands import common
from lib.knowledge_claims import (
    _ALLOWED_AUTHORITY_BY_SOURCE,
    _GIT_SHA,
    _OPAQUE_ID,
    AuthorityViolationError,
    ClaimAuthority,
    ClaimEvidence,
    ClaimId,
    ClaimResolutionQuery,
    ClaimResolutionResult,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    InvalidClaimError,
    InvalidScopeError,
    InvalidSupersessionError,
    KnowledgeClaim,
    SourceKind,
    UnauthorizedScopeError,
    WithheldReason,
    _authorize_query,
    _evaluate_scope,
    _truncate_text,
    _validate_claim_key,
    _validate_line,
    _validate_text,
    _validate_utc,
    resolve_claims,
    supersede_claim,
)
from lib.knowledge_claims import claim_id as validate_claim_id
from lib.knowledge_sources import GuidanceEntry, index_guidance
from lib.knowledge_store import (
    DEFAULT_BUSY_TIMEOUT_SECONDS,
    LATEST_VERSION,
    _INSERT_CLAIM_SQL,
    KnowledgeMigrationError,
    KnowledgeStore,
    KnowledgeStoreError,
    _build_read_query,
    _claim_columns,
    _claim_payload,
    _immediate_transaction,
    _iso,
    _tuple_to_claim,
    claim_fingerprint,
    schema_version,
)
from lib.orch_yml import APP_BOTS, OrchConfig, Project, approvals
from lib.project_identity import (
    ProjectId,
    ProjectIdentityError,
    ProjectIdentityRegistry,
    RepoBinding,
    RepoKey,
    normalize_repo,
)
from lib.project_identity import project_id as validate_project_id
from lib.project_manifest import ProjectManifest
from lib.project_rules import FactoryRead
from lib.wait import WaitError

CallerRole = Literal["operator", "driver"]
ErrorCode = Literal[
    "untrusted-caller",
    "foreign-project",
    "foreign-owner",
    "invalid-scope",
    "store-unavailable",
    "schema-mismatch",
    "guidance-unavailable",
    "stale-edit",
    "claim-unavailable",
    "invalid-edit",
    "unsupported-policy-change",
]
FreshnessState = Literal["no-expiry", "valid-until-expiry", "expired"]
PolicyProtection = tuple[str, ...]
_LINEAR_PREFIX = "linear:"
_PROTECTED_KEY_PREFIXES: tuple[str, ...] = (
    "policy.",
    "trust.",
    "approval.",
    "approver.",
    "hold.",
    "gate.",
    "workflow.",
    "rule_engine",
    "factory_md.",
    "orch_yml.",
    "credential.",
    "redaction.",
)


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
class KnowledgeEdit:
    project_id: ProjectId
    prior: KnowledgeClaim
    prior_fingerprint: str
    record: KnowledgeClaim
    record_fingerprint: str
    target_state: ClaimState
    human_review_required: bool = False
    protected_reasons: PolicyProtection = ()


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
    protected_reasons: PolicyProtection = ()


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


def _unsupported_policy_change() -> KnowledgeCommandError:
    return KnowledgeCommandError("unsupported-policy-change", "policy change is not supported")


def _protection_reasons(
    authority: ClaimAuthority,
    source_kind: SourceKind,
    scope: ClaimScope,
    claim_key: str,
) -> PolicyProtection:
    reasons: list[str] = []
    if authority is ClaimAuthority.APPROVED_INTENT:
        reasons.append("approved-intent")
    if source_kind == "approved_doc":
        reasons.append("approved-doc")
    if scope.kind == "global":
        reasons.append("global-scope")
    for prefix in _PROTECTED_KEY_PREFIXES:
        if claim_key.startswith(prefix):
            reasons.append(f"protected-key:{prefix}")
            break
    return tuple(sorted(reasons))


def assess_policy_protection(claim: KnowledgeClaim) -> PolicyProtection:
    """Return sorted protection reason tokens; key namespaces use dotted prefixes plus rule_engine."""
    return _protection_reasons(claim.authority, claim.source.kind, claim.scope, claim.claim_key)


def _normalize_supporting_evidence(value: object) -> tuple[ClaimEvidence, ...]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid")
    items = tuple(value)
    if any(not isinstance(item, ClaimEvidence) for item in items):
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid")
    return items


def _check_requested_scope(scoped: ScopedKnowledgeQuery, scope: ClaimScope | None) -> None:
    if scope is None:
        return
    if not isinstance(scope, ClaimScope):
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid")
    if (
        scope.kind == "global"
        or scope.project_id != scoped.project_id
        or (scope.repo_key is not None and scope.repo_key != scoped.repo_key)
    ):
        raise _unsupported_policy_change()


def _validate_policy_inputs(
    scoped: ScopedKnowledgeQuery,
    authority: ClaimAuthority | None,
    scope: ClaimScope | None,
    supporting_evidence: Sequence[ClaimEvidence],
) -> tuple[ClaimEvidence, ...]:
    if authority is not None and not isinstance(authority, ClaimAuthority):
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid")
    extra_evidence = _normalize_supporting_evidence(supporting_evidence)
    _check_requested_scope(scoped, scope)
    return extra_evidence


def _resolve_policy_bindings(
    scoped: ScopedKnowledgeQuery,
    binding: RepoBinding | None,
    target: KnowledgeClaim,
) -> tuple[RepoBinding, ...]:
    if binding is not None:
        try:
            registered = scoped.registry.resolve_binding(binding.normalized_repo)
        except ProjectIdentityError as exc:
            raise _unsupported_policy_change() from exc
        if (
            registered != binding
            or binding.project_id != scoped.project_id
            or (scoped.repo is not None and binding.normalized_repo != scoped.repo)
            or (target.scope.repo_key is not None and binding.repo_key != target.scope.repo_key)
        ):
            raise _unsupported_policy_change()
        return (binding,)

    if scoped.repo is not None:
        try:
            resolved = scoped.registry.resolve_binding(scoped.repo)
        except ProjectIdentityError as exc:
            raise _unsupported_policy_change() from exc
        if resolved.project_id != scoped.project_id or (
            target.scope.repo_key is not None and resolved.repo_key != target.scope.repo_key
        ):
            raise _unsupported_policy_change()
        return (resolved,)

    project = scoped.registry.get_project(scoped.project_id)
    if project is None or not project.repos:
        raise _unsupported_policy_change()
    if target.scope.repo_key is not None:
        matched = tuple(item for item in project.repos if item.repo_key == target.scope.repo_key)
        if not matched:
            raise _unsupported_policy_change()
        return matched
    return project.repos


def _validate_policy_change(
    scoped: ScopedKnowledgeQuery,
    binding: RepoBinding | None,
    target: KnowledgeClaim,
    *,
    authority: ClaimAuthority | None,
    scope: ClaimScope | None,
    base_revision: str | None,
    extra_evidence: tuple[ClaimEvidence, ...],
) -> PolicyProtection:
    if binding is not None and not isinstance(binding, RepoBinding):
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid")
    if target.scope.project_id is not None and target.scope.project_id != scoped.project_id:
        raise _unsupported_policy_change()

    next_scope = target.scope if scope is None else scope
    if target.scope.kind == "personal" and (
        next_scope.kind != "personal" or next_scope.owner_id != target.scope.owner_id
    ):
        raise _unsupported_policy_change()

    next_authority = _record_authority(target, scoped.caller.source_kind) if authority is None else authority
    reasons = tuple(
        sorted(
            set(assess_policy_protection(target))
            | set(_protection_reasons(next_authority, scoped.caller.source_kind, next_scope, target.claim_key))
        )
    )

    if reasons:
        if (
            not isinstance(base_revision, str)
            or _GIT_SHA.fullmatch(base_revision) is None
            or target.revision.git_sha is None
            or base_revision.casefold() != target.revision.git_sha.casefold()
        ):
            raise _unsupported_policy_change()
        bindings = _resolve_policy_bindings(scoped, binding, target)
        if any(item.trusted_ref is not None for item in bindings) and any(
            item.trusted_ref != target.revision.ref for item in bindings
        ):
            raise _unsupported_policy_change()

    elevates_to_policy = (
        next_authority.rank > target.authority.rank and next_authority is ClaimAuthority.APPROVED_INTENT
    )
    elevates_inferred = (
        target.authority is ClaimAuthority.INFERRED_PREFERENCE and next_authority.rank > target.authority.rank
    )
    if (elevates_to_policy or elevates_inferred) and not extra_evidence:
        raise _unsupported_policy_change()

    return reasons


def validate_policy_change(
    scoped: ScopedKnowledgeQuery,
    binding: RepoBinding | None,
    target: KnowledgeClaim,
    *,
    authority: ClaimAuthority | None = None,
    scope: ClaimScope | None = None,
    base_revision: str | None = None,
    supporting_evidence: Sequence[ClaimEvidence] = (),
) -> PolicyProtection:
    """Validate a policy promotion or supersession and return combined protection reasons.

    Protected targets without a git_sha anchor (e.g. ref-only ticket-decision claims) fail closed.
    """
    if not isinstance(scoped, ScopedKnowledgeQuery) or scoped.caller.role != "operator":
        raise _untrusted()
    extra_evidence = _validate_policy_inputs(scoped, authority, scope, supporting_evidence)
    return _validate_policy_change(
        scoped,
        binding,
        target,
        authority=authority,
        scope=scope,
        base_revision=base_revision,
        extra_evidence=extra_evidence,
    )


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


def _in_scope_ids(result: ClaimResolutionResult) -> frozenset[ClaimId]:
    return frozenset(claim.claim_id for claim in result.active) | frozenset(
        item.claim.claim_id for item in result.withheld if item.reason is not WithheldReason.FOREIGN
    )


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
    except (ValueError, OSError) as exc:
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
    in_scope_ids = _in_scope_ids(result)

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
                protected_reasons=assess_policy_protection(claim),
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
                protected_reasons=assess_policy_protection(claim),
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


def _edit_record_id(kind: str, prior_claim_id: ClaimId, prior_fingerprint: str) -> ClaimId:
    key = f"{prior_claim_id}\0{prior_fingerprint}".encode("utf-8")
    return validate_claim_id(f"{kind}:{hashlib.sha256(key).hexdigest()[:32]}")


_EVIDENCE_SUMMARY_MAX = 1024
_MIN_PRIOR_EXCERPT = 128


def _split_reason(reason: str, first_cap: int, next_cap: int) -> tuple[str, ...]:
    chunks: list[str] = []
    pos = 0
    total_len = len(reason)
    while pos < total_len:
        cap = first_cap if not chunks else next_cap
        end = pos + cap
        if end >= total_len:
            chunks.append(reason[pos:])
            break
        split_at = end
        if not reason[end].isspace():
            ws = end - 1
            while ws >= pos and not reason[ws].isspace():
                ws -= 1
            if ws >= pos:
                word_start = ws + 1
                word_end = end
                while word_end < total_len and not reason[word_end].isspace():
                    word_end += 1
                if word_start > pos and word_end - word_start <= next_cap:
                    split_at = word_start
        chunks.append(reason[pos:split_at])
        pos = split_at
    return tuple(chunks)


def _provenance(
    scoped: ScopedKnowledgeQuery, prior: KnowledgeClaim, prior_fingerprint: str, edit_now: datetime,
    *, reason: str, ref: str, url: str | None, protected_reasons: PolicyProtection = (),
) -> tuple[ClaimSource, tuple[ClaimEvidence, ...]]:
    source = ClaimSource(scoped.caller.source_kind, scoped.caller.caller, ref, edit_now, url)
    locator = f"knowledge:{prior.claim_id}@v{prior.revision.version}"
    digest = f"sha256:{prior_fingerprint}"
    suffix = f" | Protected: {','.join(protected_reasons)}" if protected_reasons else ""
    budget = _EVIDENCE_SUMMARY_MAX - len("Prior:  | Reason: ") - len(suffix)
    min_statement = _truncate_text(prior.statement, _MIN_PRIOR_EXCERPT)
    if len(reason) <= budget - len(min_statement):
        statement = _truncate_text(prior.statement, budget - len(reason))
        evidence = ClaimEvidence(
            kind="decision_record",
            locator=locator,
            summary=f"Prior: {statement} | Reason: {reason}{suffix}",
            digest=digest,
            observed_at=edit_now,
        )
        return source, (evidence,)

    statement = min_statement
    digits = 1
    while True:
        part_tag_len = len(" | Part /") + 2 * digits
        first_cap = budget - len(statement) - part_tag_len
        next_cap = _EVIDENCE_SUMMARY_MAX - len("Reason: ") - part_tag_len
        chunks = _split_reason(reason, first_cap, next_cap)
        if len(str(len(chunks))) <= digits:
            break
        digits = len(str(len(chunks)))

    total = len(chunks)
    entries = (
        ClaimEvidence(
            kind="decision_record",
            locator=locator,
            summary=f"Prior: {statement} | Reason: {chunks[0]} | Part 1/{total}{suffix}",
            digest=digest,
            observed_at=edit_now,
        ),
        *(
            ClaimEvidence(
                kind="decision_record",
                locator=f"{locator}#reason-{idx}",
                summary=f"Reason: {chunk} | Part {idx}/{total}",
                digest=digest,
                observed_at=edit_now,
            )
            for idx, chunk in enumerate(chunks[1:], start=2)
        ),
    )
    return source, entries


def _open_rw(store: KnowledgeStore) -> sqlite3.Connection:
    if not isinstance(store, KnowledgeStore):
        raise KnowledgeCommandError("store-unavailable", "knowledge store is not available")
    if store._connect_fn is not None:
        conn = store._connect_fn()
        if conn.in_transaction:
            raise KnowledgeStoreError("knowledge store transaction already open")
        return conn
    return sqlite3.connect(
        f"{store.path.resolve().as_uri()}?mode=rw", uri=True, timeout=DEFAULT_BUSY_TIMEOUT_SECONDS
    )


def _stale_edit() -> KnowledgeCommandError:
    return KnowledgeCommandError("stale-edit", "claim is no longer current")


def _edit_target(result: ClaimResolutionResult, target_id: ClaimId) -> KnowledgeClaim:
    for claim in result.active:
        if claim.claim_id == target_id:
            if claim.state is not ClaimState.ACTIVE:
                raise _stale_edit()
            return claim
    if any(item.claim.claim_id == target_id and item.reason is not WithheldReason.FOREIGN for item in result.withheld):
        raise _stale_edit()
    raise KnowledgeCommandError("claim-unavailable", "claim is not available in this scope")


def _cas_edit(
    scoped: ScopedKnowledgeQuery,
    store: KnowledgeStore,
    *,
    claim_id: str,
    expected_fingerprint: str,
    expected_version: int | None,
    now: datetime | None,
    build: Callable[[KnowledgeClaim, str, datetime], tuple[KnowledgeClaim | None, KnowledgeClaim, bool, PolicyProtection]],
) -> KnowledgeEdit:
    if not isinstance(scoped, ScopedKnowledgeQuery):
        raise _untrusted()
    try:
        target_id = validate_claim_id(claim_id)
        if not isinstance(expected_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_fingerprint):
            raise InvalidClaimError("invalid fingerprint")
        if expected_version is not None and (type(expected_version) is not int or expected_version < 1):
            raise InvalidClaimError("invalid version")
        if now is not None:
            now = _validate_utc(now, "now")
        resolved = _authorize_query(scoped.registry, scoped.query)
        if resolved != (scoped.project_id, scoped.repo, scoped.repo_key):
            raise UnauthorizedScopeError("project binding mismatch")
    except (ProjectIdentityError, UnauthorizedScopeError) as exc:
        raise KnowledgeCommandError("foreign-project", "project is not available to this caller") from exc
    except InvalidScopeError as exc:
        raise KnowledgeCommandError("invalid-scope", "query scope is invalid") from exc
    except InvalidClaimError as exc:
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid") from exc

    try:
        with closing(_open_rw(store)) as conn, _immediate_transaction(conn):
            if schema_version(conn) != LATEST_VERSION:
                raise KnowledgeMigrationError("knowledge store schema does not match")
            sql, params = _build_read_query(scoped.project_id, scoped.query)
            result = resolve_claims(
                (_tuple_to_claim(row) for row in conn.execute(sql, params)),
                registry=scoped.registry, query=scoped.query, now=now,
            )
            target = _edit_target(result, target_id)
            prior_fp = claim_fingerprint(target)
            if prior_fp != expected_fingerprint or (
                expected_version is not None and target.revision.version != expected_version
            ):
                raise _stale_edit()

            updated, record, review, protected_reasons = build(target, prior_fp, result.evaluated_at)
            if conn.execute("SELECT 1 FROM knowledge_claims WHERE claim_id = ?", (record.claim_id,)).fetchone():
                raise _stale_edit()
            if updated is not None:
                cursor = conn.execute(
                    "UPDATE knowledge_claims SET state = ?, superseded_by = ?, fingerprint = ? "
                    "WHERE claim_id = ? AND fingerprint = ?",
                    (updated.state.value, updated.superseded_by, claim_fingerprint(updated), target_id, prior_fp),
                )
                if cursor.rowcount != 1:
                    raise _stale_edit()
            if conn.execute(_INSERT_CLAIM_SQL, _claim_columns(record)).rowcount != 1:
                raise _stale_edit()
            return KnowledgeEdit(
                project_id=scoped.project_id,
                prior=_sanitize_claim_links(target, _in_scope_ids(result)),
                prior_fingerprint=prior_fp,
                record=record,
                record_fingerprint=claim_fingerprint(record),
                target_state=updated.state if updated is not None else target.state,
                human_review_required=review,
                protected_reasons=protected_reasons,
            )
    except KnowledgeMigrationError as exc:
        raise KnowledgeCommandError("schema-mismatch", "knowledge store schema does not match") from exc
    except sqlite3.IntegrityError as exc:
        raise _stale_edit() from exc
    except (KnowledgeStoreError, sqlite3.Error, OSError) as exc:
        raise KnowledgeCommandError("store-unavailable", "knowledge store is not available") from exc
    except (InvalidClaimError, InvalidScopeError, AuthorityViolationError, InvalidSupersessionError) as exc:
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid") from exc


def _record_authority(target: KnowledgeClaim, source_kind: SourceKind) -> ClaimAuthority:
    allowed = _ALLOWED_AUTHORITY_BY_SOURCE[source_kind]
    if target.authority in allowed:
        return target.authority
    return min(allowed, key=lambda authority: authority.rank)


def _edit_text(statement: str, reason: str, ref: str, url: str | None) -> tuple[str, str, str, str | None]:
    try:
        return (
            _validate_text(statement, "statement"),
            _validate_text(reason, "reason"),
            _validate_line(ref, "ref"),
            None if url is None else _validate_line(url, "url", max_len=2048),
        )
    except InvalidClaimError as exc:
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid") from exc


def supersede_knowledge(
    scoped: ScopedKnowledgeQuery,
    store: KnowledgeStore,
    *,
    claim_id: str,
    expected_fingerprint: str,
    expected_version: int | None = None,
    statement: str,
    reason: str,
    ref: str,
    url: str | None = None,
    now: datetime | None = None,
    authority: ClaimAuthority | None = None,
    scope: ClaimScope | None = None,
    base_revision: str | None = None,
    supporting_evidence: Sequence[ClaimEvidence] = (),
) -> KnowledgeEdit:
    if not isinstance(scoped, ScopedKnowledgeQuery) or scoped.caller.role != "operator":
        raise _untrusted()
    statement, reason, ref, url = _edit_text(statement, reason, ref, url)
    extra_evidence = _validate_policy_inputs(scoped, authority, scope, supporting_evidence)

    def build(
        target: KnowledgeClaim, prior_fp: str, edit_now: datetime,
    ) -> tuple[KnowledgeClaim, KnowledgeClaim, bool, PolicyProtection]:
        protected_reasons = _validate_policy_change(
            scoped,
            None,
            target,
            authority=authority,
            scope=scope,
            base_revision=base_revision,
            extra_evidence=extra_evidence,
        )
        source, provenance = _provenance(
            scoped, target, prior_fp, edit_now, reason=reason, ref=ref, url=url,
            protected_reasons=protected_reasons,
        )
        replacement = KnowledgeClaim(
            claim_id=_edit_record_id("supersede", target.claim_id, prior_fp),
            scope=target.scope if scope is None else scope,
            claim_key=target.claim_key,
            statement=statement,
            source=source,
            authority=_record_authority(target, source.kind) if authority is None else authority,
            revision=ClaimRevision(target.revision.version + 1, target.revision.git_sha, target.revision.ref),
            evidence=(*provenance, *extra_evidence),
            expires_at=target.expires_at,
        )
        updated, linked = supersede_claim(target, replacement)
        return updated, linked, bool(protected_reasons), protected_reasons

    return _cas_edit(
        scoped, store, claim_id=claim_id, expected_fingerprint=expected_fingerprint,
        expected_version=expected_version, now=now, build=build,
    )


def challenge_knowledge(
    scoped: ScopedKnowledgeQuery,
    store: KnowledgeStore,
    *,
    claim_id: str,
    expected_fingerprint: str,
    expected_version: int | None = None,
    statement: str,
    reason: str,
    ref: str,
    url: str | None = None,
    now: datetime | None = None,
) -> KnowledgeEdit:
    if not isinstance(scoped, ScopedKnowledgeQuery) or scoped.caller.role not in ("operator", "driver"):
        raise _untrusted()
    statement, reason, ref, url = _edit_text(statement, reason, ref, url)

    def build(
        target: KnowledgeClaim, prior_fp: str, edit_now: datetime,
    ) -> tuple[KnowledgeClaim | None, KnowledgeClaim, bool, PolicyProtection]:
        protected_reasons = assess_policy_protection(target)
        source, evidence = _provenance(
            scoped, target, prior_fp, edit_now, reason=reason, ref=ref, url=url,
            protected_reasons=protected_reasons,
        )
        record = KnowledgeClaim(
            claim_id=_edit_record_id("challenge", target.claim_id, prior_fp),
            scope=target.scope,
            claim_key=target.claim_key,
            statement=statement,
            source=source,
            authority=_record_authority(target, source.kind),
            revision=ClaimRevision(target.revision.version + 1, target.revision.git_sha, target.revision.ref),
            evidence=evidence,
            state=ClaimState.CONFLICTING,
            expires_at=target.expires_at,
        )
        if scoped.caller.role == "driver" and protected_reasons:
            return None, record, True, protected_reasons
        if record.authority.rank >= target.authority.rank:
            return replace(target, state=ClaimState.CONFLICTING), record, bool(protected_reasons), protected_reasons
        return None, record, True, protected_reasons

    return _cas_edit(
        scoped, store, claim_id=claim_id, expected_fingerprint=expected_fingerprint,
        expected_version=expected_version, now=now, build=build,
    )


_INCLUDE_FLAGS = {
    "superseded": "include_superseded",
    "expired": "include_expired",
    "conflicting": "include_conflicting",
    "overridden": "include_overridden",
    "revoked": "include_revoked",
}


def _scope_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--caller", required=True)
    parser.add_argument("--role", choices=("operator", "driver"))
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--repo")
    target.add_argument("--project")
    parser.add_argument("--owner")
    parser.add_argument("--subsystem", action="append", default=[])
    parser.add_argument("--initiative")
    parser.add_argument("--ticket")
    parser.add_argument("--include-global", action="store_true")
    parser.add_argument("--orch", type=Path, default=config_home.orch_yml())
    parser.add_argument("--db", type=Path)
    parser.add_argument("--json", action="store_true")


def _scoped(args: argparse.Namespace, config: OrchConfig) -> ScopedKnowledgeQuery:
    return build_scoped_query(
        config,
        caller=args.caller,
        role=args.role,
        repo=args.repo,
        project_id=args.project,
        owner_id=args.owner,
        subsystems=tuple(args.subsystem),
        initiative_id=args.initiative,
        ticket_id=args.ticket,
        include_global=args.include_global,
    )


def _inspection_payload(result: InspectionResult) -> dict[str, object]:
    claims = []
    for item in sorted(result.claims, key=lambda inspection: inspection.claim.claim_id):
        why = item.why_current
        claims.append({
            "claim_id": item.claim.claim_id,
            "fingerprint": item.fingerprint,
            "status": item.status,
            "withheld_reason": None if item.withheld_reason is None else item.withheld_reason.value,
            "withheld_detail": item.withheld_detail,
            "related_claim_ids": sorted(item.related_claim_ids),
            "protected_reasons": sorted(item.protected_reasons),
            "claim": _claim_payload(item.claim),
            "why_current": None if why is None else {
                "scope_match": why.scope_match,
                "authority": why.authority.value,
                "authority_rank": why.authority_rank,
                "overridden_claim_ids": sorted(why.overridden_claim_ids),
                "supersedes": list(why.supersedes),
                "freshness": why.freshness,
                "expires_at": None if why.expires_at is None else _iso(why.expires_at),
                "evaluated_at": _iso(why.evaluated_at),
                "conflicts": sorted(why.conflicts),
                "revision_anchor": why.revision_anchor,
                "summary": why.summary,
            },
        })
    return {
        "ok": True,
        "command": "inspect",
        "project_id": result.project_id,
        "repo": result.repo,
        "evaluated_at": _iso(result.evaluated_at),
        "claims": claims,
    }


def _render_inspection(payload: dict[str, object]) -> str:
    claims = payload["claims"]
    if not claims:
        return f"no claims in scope for {payload['project_id']}\n"
    blocks = []
    for item in claims:
        claim = item["claim"]
        source = claim["source"]
        why = item["why_current"]
        if why is not None:
            reason = why["summary"]
        else:
            reason = f"withheld ({item['withheld_reason']}): {item['withheld_detail']}"
        lines = [
            f"{item['claim_id']}  {item['status']}  {claim['claim_key']}  "
            f"{claim['authority']} v{claim['revision']['version']}",
            f"  statement: {claim['statement']}",
            f"  why: {reason}",
            f"  source: {source['kind']} by {source['actor']} ({source['ref']})",
        ]
        lines.extend(f"  evidence: {evidence['summary']}" for evidence in claim["evidence"])
        if item["protected_reasons"]:
            lines.append(f"  protected: {', '.join(item['protected_reasons'])}")
        lines.append(f"  fingerprint: {item['fingerprint']}")
        blocks.append("\n".join(lines) + "\n")
    return "\n".join(blocks)


def _edit_args(parser: argparse.ArgumentParser) -> None:
    _scope_args(parser)
    parser.add_argument("--claim-id", required=True)
    parser.add_argument("--expected-fingerprint", required=True)
    parser.add_argument("--expected-version", type=int)
    parser.add_argument("--statement", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--url")


def _parse_evidence(items: Sequence[Sequence[str]]) -> tuple[ClaimEvidence, ...]:
    try:
        return tuple(ClaimEvidence(kind=kind, locator=locator, summary=summary) for kind, locator, summary in items)
    except InvalidClaimError as exc:
        raise KnowledgeCommandError("invalid-edit", "knowledge edit is invalid") from exc


def _edit_payload(command: Literal["challenge", "supersede"], edit: KnowledgeEdit) -> dict[str, object]:
    return {
        "ok": True,
        "command": command,
        "project_id": edit.project_id,
        "prior": {
            "claim_id": edit.prior.claim_id,
            "fingerprint": edit.prior_fingerprint,
            "version": edit.prior.revision.version,
            "statement": edit.prior.statement,
        },
        "record": {"claim_id": edit.record.claim_id, **_claim_payload(edit.record)},
        "record_fingerprint": edit.record_fingerprint,
        "target_state": edit.target_state.value,
        "human_review_required": edit.human_review_required,
        "protected_reasons": sorted(edit.protected_reasons),
    }


def _render_edit(payload: dict[str, object]) -> str:
    prior = payload["prior"]
    record = payload["record"]
    source = record["source"]
    source_line = f"  source: {source['kind']} by {source['actor']} ({source['ref']})"
    if source["url"]:
        source_line += f" {source['url']}"
    reasons = payload["protected_reasons"]
    if payload["human_review_required"]:
        review = f"yes ({', '.join(reasons)})" if reasons else "yes"
    else:
        review = "no"
    lines = [
        f"{payload['command']}  {prior['claim_id']} v{prior['version']} -> "
        f"{record['claim_id']} v{record['revision']['version']}  "
        f"{record['claim_key']}  {record['authority']}  target={payload['target_state']}",
        f"  prior: {prior['statement']}",
        f"  statement: {record['statement']}",
        source_line,
    ]
    lines.extend(f"  evidence: {evidence['summary']}" for evidence in record["evidence"])
    lines.append(f"  human review required: {review}")
    lines.append(f"  fingerprint: {payload['record_fingerprint']}")
    return "\n".join(lines) + "\n"


def _inspect(args: argparse.Namespace, config: OrchConfig, db: Path) -> dict[str, object]:
    included = {_INCLUDE_FLAGS[name]: True for name in args.include}
    result = inspect_knowledge(
        _scoped(args, config),
        KnowledgeStore(db),
        claim_key=args.claim_key,
        claim_id=args.claim_id,
        **included,
    )
    return _inspection_payload(result)


def _challenge(args: argparse.Namespace, config: OrchConfig, db: Path) -> dict[str, object]:
    edit = challenge_knowledge(
        _scoped(args, config),
        KnowledgeStore(db),
        claim_id=args.claim_id,
        expected_fingerprint=args.expected_fingerprint,
        expected_version=args.expected_version,
        statement=args.statement,
        reason=args.reason,
        ref=args.ref,
        url=args.url,
    )
    return _edit_payload("challenge", edit)


def _supersede(args: argparse.Namespace, config: OrchConfig, db: Path) -> dict[str, object]:
    scoped = _scoped(args, config)
    if scoped.caller.role != "operator":
        raise _untrusted()
    authority = None if args.authority is None else ClaimAuthority(args.authority)
    edit = supersede_knowledge(
        scoped,
        KnowledgeStore(db),
        claim_id=args.claim_id,
        expected_fingerprint=args.expected_fingerprint,
        expected_version=args.expected_version,
        statement=args.statement,
        reason=args.reason,
        ref=args.ref,
        url=args.url,
        authority=authority,
        base_revision=args.base_revision,
        supporting_evidence=_parse_evidence(args.evidence),
    )
    return _edit_payload("supersede", edit)


_COMMANDS: dict[
    str,
    tuple[
        Callable[[argparse.Namespace, OrchConfig, Path], dict[str, object]],
        Callable[[dict[str, object]], str],
    ],
] = {
    "inspect": (_inspect, _render_inspection),
    "challenge": (_challenge, _render_edit),
    "supersede": (_supersede, _render_edit),
}


def knowledge_command(argv: list[str]) -> int:
    parser = common._Parser(prog="orch knowledge")
    sub = parser.add_subparsers(dest="command", required=True)

    inspect = sub.add_parser("inspect", allow_abbrev=False)
    _scope_args(inspect)
    claim = inspect.add_mutually_exclusive_group()
    claim.add_argument("--claim-key")
    claim.add_argument("--claim-id")
    inspect.add_argument("--include", action="append", choices=tuple(_INCLUDE_FLAGS), default=[])

    challenge = sub.add_parser("challenge", allow_abbrev=False)
    _edit_args(challenge)

    supersede = sub.add_parser("supersede", allow_abbrev=False)
    _edit_args(supersede)
    supersede.add_argument("--authority", choices=tuple(a.value for a in ClaimAuthority))
    supersede.add_argument("--base-revision")
    supersede.add_argument("--evidence", action="append", nargs=3, metavar=("KIND", "LOCATOR", "SUMMARY"), default=[])

    args = parser.parse_args(argv)

    config = common._runtime_config(args.orch)
    try:
        db = common._db_path(args.db)
    except WaitError as exc:
        print(f"orch knowledge {args.command}: {exc}", file=sys.stderr)
        return 2
    handler, render = _COMMANDS[args.command]
    try:
        payload = handler(args, config, db)
    except KnowledgeCommandError as exc:
        if args.json:
            refusal = {"ok": False, "command": args.command, "error": {"code": exc.code, "message": exc.message}}
            print(json.dumps(refusal, sort_keys=True, indent=2))
        else:
            print(f"orch knowledge {args.command}: refused ({exc.code}): {exc.message}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        print(render(payload), end="")
    return 0
