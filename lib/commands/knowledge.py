"""Caller authorization and project-scoped queries for the knowledge commands."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from lib.knowledge_claims import (
    _OPAQUE_ID,
    ClaimResolutionQuery,
    InvalidScopeError,
    UnauthorizedScopeError,
    _authorize_query,
)
from lib.orch_yml import APP_BOTS, OrchConfig, approvals
from lib.project_identity import (
    ProjectId,
    ProjectIdentityError,
    ProjectIdentityRegistry,
    RepoKey,
)
from lib.project_identity import project_id as validate_project_id

CallerRole = Literal["operator", "driver"]
ErrorCode = Literal["untrusted-caller", "foreign-project", "foreign-owner", "invalid-scope"]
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


def _untrusted() -> KnowledgeCommandError:
    return KnowledgeCommandError("untrusted-caller", "caller is not authorized for knowledge commands")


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
