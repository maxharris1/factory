"""Scoped project knowledge claims with authority, provenance, supersession, and expiry."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Literal, NewType, get_args

from lib.project_identity import (
    InvalidProjectIdError,
    ProjectId,
    ProjectIdentityRegistry,
    RepoKey,
    project_id,
)

if TYPE_CHECKING:
    from lib.dispatch.decisions import Decision

ClaimId = NewType("ClaimId", str)

ScopeKind = Literal["global", "personal", "project", "subsystem", "initiative", "ticket"]
SourceKind = Literal[
    "approved_doc",
    "human_decision",
    "ticket_decision",
    "test_proof",
    "qa_evidence",
    "code_observation",
    "agent_inference",
]
EvidenceKind = Literal[
    "commit",
    "file_span",
    "test_run",
    "qa_artifact",
    "pr_comment",
    "issue_comment",
    "document_section",
    "decision_record",
]

_OPAQUE_ID = re.compile(r"^[^\s\x00-\x1f\x7f-\x9f]{1,128}$")
_CLAIM_KEY = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,199}$")
_GIT_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_CONTENT_HASH = re.compile(r"^(?:[a-z0-9_-]+:)?[0-9a-fA-F]{8,128}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_WHITESPACE = re.compile(r"\s+")

_VALID_SCOPE_KINDS = frozenset(get_args(ScopeKind))
_VALID_SOURCE_KINDS = frozenset(get_args(SourceKind))
_VALID_EVIDENCE_KINDS = frozenset(get_args(EvidenceKind))
_SCOPE_ORDER: dict[ScopeKind, int] = {
    "global": 0,
    "project": 1,
    "subsystem": 2,
    "initiative": 3,
    "ticket": 4,
    "personal": 5,
}


class KnowledgeClaimError(ValueError):
    """Base error for fail-closed claim validation, authorization, and lineage rules."""


class InvalidScopeError(KnowledgeClaimError):
    """Raised when a claim scope has invalid or incompatible scope fields."""


class InvalidClaimError(KnowledgeClaimError):
    """Raised when a claim, source, revision, or evidence record fails validation."""


class AuthorityViolationError(KnowledgeClaimError):
    """Raised when a lower-authority source or claim attempts to claim or override higher authority."""


class InvalidSupersessionError(KnowledgeClaimError):
    """Raised when a supersession link violates scope or lineage invariants."""


class UnauthorizedScopeError(KnowledgeClaimError):
    """Raised when a resolution query does not identify a permitted stable project."""


class DuplicateClaimError(KnowledgeClaimError):
    """Raised when multiple claims share the same claim_id in a resolution input."""


class ClaimAuthority(str, Enum):
    """Ordered authority levels; lower authority can never override higher authority."""

    INFERRED_PREFERENCE = "inferred_preference"
    CODE_OBSERVATION = "code_observation"
    VERIFIED_FACT = "verified_fact"
    TICKET_DECISION = "ticket_decision"
    APPROVED_INTENT = "approved_intent"

    @property
    def rank(self) -> int:
        return _AUTHORITY_RANK[self]


_AUTHORITY_RANK: dict[ClaimAuthority, int] = {
    ClaimAuthority.INFERRED_PREFERENCE: 5,
    ClaimAuthority.CODE_OBSERVATION: 10,
    ClaimAuthority.VERIFIED_FACT: 20,
    ClaimAuthority.TICKET_DECISION: 30,
    ClaimAuthority.APPROVED_INTENT: 40,
}

_ALLOWED_AUTHORITY_BY_SOURCE: dict[SourceKind, frozenset[ClaimAuthority]] = {
    "approved_doc": frozenset({ClaimAuthority.APPROVED_INTENT, ClaimAuthority.VERIFIED_FACT}),
    "human_decision": frozenset(
        {ClaimAuthority.APPROVED_INTENT, ClaimAuthority.TICKET_DECISION, ClaimAuthority.VERIFIED_FACT}
    ),
    "ticket_decision": frozenset({ClaimAuthority.TICKET_DECISION}),
    "test_proof": frozenset({ClaimAuthority.VERIFIED_FACT, ClaimAuthority.CODE_OBSERVATION}),
    "qa_evidence": frozenset({ClaimAuthority.VERIFIED_FACT, ClaimAuthority.CODE_OBSERVATION}),
    "code_observation": frozenset({ClaimAuthority.CODE_OBSERVATION}),
    "agent_inference": frozenset({ClaimAuthority.INFERRED_PREFERENCE}),
}


class ClaimState(str, Enum):
    """Lifecycle state stored on a claim."""

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    CONFLICTING = "conflicting"
    EXPIRED = "expired"
    REVOKED = "revoked"


class WithheldReason(str, Enum):
    """Distinguishable reasons a claim is withheld from active resolution results."""

    FOREIGN = "foreign"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"
    CONFLICTING = "conflicting"
    OVERRIDDEN_BY_AUTHORITY = "overridden_by_authority"
    REVOKED = "revoked"


def claim_id(value: str) -> ClaimId:
    """Validate and wrap a canonical claim identifier."""
    if not isinstance(value, str) or _OPAQUE_ID.fullmatch(value) is None:
        raise InvalidClaimError(f"invalid claim_id {value!r}")
    return ClaimId(value)


def _validate_opaque(value: object, field_name: str, *, error_cls: type[KnowledgeClaimError]) -> str:
    if not isinstance(value, str) or _OPAQUE_ID.fullmatch(value) is None:
        raise error_cls(f"invalid {field_name} {value!r}")
    return value


def _validate_line(value: object, field_name: str, *, max_len: int = 512) -> str:
    if not isinstance(value, str) or len(value) > max_len:
        raise InvalidClaimError(f"invalid {field_name} {value!r}")
    stripped = value.strip()
    if not stripped or _CONTROL.search(value) is not None:
        raise InvalidClaimError(f"invalid {field_name} {value!r}")
    return stripped


def _validate_text(value: object, field_name: str, *, max_len: int = 4096) -> str:
    if not isinstance(value, str) or len(value) > max_len:
        raise InvalidClaimError(f"invalid {field_name} {value!r}")
    stripped = value.strip()
    if not stripped or _TEXT_CONTROL.search(value) is not None:
        raise InvalidClaimError(f"invalid {field_name} {value!r}")
    return stripped


def _validate_utc(value: object, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise InvalidClaimError(f"{field_name} must be a timezone-aware datetime")
    if value.tzinfo is timezone.utc:
        return value
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidClaimError(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _validate_claim_key(value: object) -> str:
    if not isinstance(value, str) or _CLAIM_KEY.fullmatch(value) is None:
        raise InvalidClaimError(f"invalid claim_key {value!r}")
    return value


def _validate_subsystem(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 200
        or "\\" in value
        or value.startswith("/")
        or value.endswith("/")
        or _CONTROL.search(value) is not None
        or _WHITESPACE.search(value) is not None
    ):
        raise InvalidScopeError(f"invalid subsystem {value!r}")
    segments = value.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise InvalidScopeError(f"invalid subsystem {value!r}")
    return value


def _validate_project_id_for_scope(value: object) -> ProjectId:
    if not isinstance(value, str):
        raise InvalidScopeError(f"invalid project id {value!r}")
    try:
        return project_id(value)
    except InvalidProjectIdError as exc:
        raise InvalidScopeError(str(exc)) from exc


def _validate_repo_key_for_scope(value: object) -> RepoKey:
    validated = _validate_opaque(value, "repo_key", error_cls=InvalidScopeError)
    return RepoKey(validated)


def _normalize_statement(statement: str) -> str:
    return _WHITESPACE.sub(" ", statement.strip()).lower()


def _subsystem_matches(claim_subsystem: str, query_subsystem: str) -> bool:
    return query_subsystem == claim_subsystem or query_subsystem.startswith(f"{claim_subsystem}/")


@dataclass(frozen=True, slots=True)
class ClaimScope:
    """Explicit scope binding a claim to global, personal, project, subsystem, initiative, or ticket context."""

    kind: ScopeKind
    project_id: ProjectId | None = None
    owner_id: str | None = None
    subsystem: str | None = None
    initiative_id: str | None = None
    ticket_id: str | None = None
    repo_key: RepoKey | None = None

    def __post_init__(self) -> None:
        kind = self.kind
        if kind not in _VALID_SCOPE_KINDS:
            raise InvalidScopeError(f"invalid scope kind {kind!r}")
        if self.project_id is not None:
            validated_pid = _validate_project_id_for_scope(self.project_id)
            if validated_pid is not self.project_id:
                object.__setattr__(self, "project_id", validated_pid)
        if self.owner_id is not None:
            validated_owner = _validate_opaque(self.owner_id, "owner_id", error_cls=InvalidScopeError)
            if validated_owner is not self.owner_id:
                object.__setattr__(self, "owner_id", validated_owner)
        if self.subsystem is not None:
            validated_sub = _validate_subsystem(self.subsystem)
            if validated_sub is not self.subsystem:
                object.__setattr__(self, "subsystem", validated_sub)
        if self.initiative_id is not None:
            validated_init = _validate_opaque(self.initiative_id, "initiative_id", error_cls=InvalidScopeError)
            if validated_init is not self.initiative_id:
                object.__setattr__(self, "initiative_id", validated_init)
        if self.ticket_id is not None:
            validated_ticket = _validate_opaque(self.ticket_id, "ticket_id", error_cls=InvalidScopeError)
            if validated_ticket is not self.ticket_id:
                object.__setattr__(self, "ticket_id", validated_ticket)
        if self.repo_key is not None:
            if self.project_id is None:
                raise InvalidScopeError("repo_key requires project_id")
            validated_rk = _validate_repo_key_for_scope(self.repo_key)
            if validated_rk is not self.repo_key:
                object.__setattr__(self, "repo_key", validated_rk)

        if kind == "project":
            if (
                self.project_id is not None
                and self.owner_id is None
                and self.subsystem is None
                and self.initiative_id is None
                and self.ticket_id is None
            ):
                return
        elif kind == "subsystem":
            if (
                self.project_id is not None
                and self.subsystem is not None
                and self.owner_id is None
                and self.initiative_id is None
                and self.ticket_id is None
            ):
                return
        elif kind == "ticket":
            if (
                self.project_id is not None
                and self.ticket_id is not None
                and self.owner_id is None
                and self.subsystem is None
                and self.initiative_id is None
            ):
                return
        elif kind == "initiative":
            if (
                self.project_id is not None
                and self.initiative_id is not None
                and self.owner_id is None
                and self.subsystem is None
                and self.ticket_id is None
            ):
                return
        elif kind == "personal":
            if (
                self.owner_id is not None
                and self.subsystem is None
                and self.initiative_id is None
                and self.ticket_id is None
            ):
                return
        elif kind == "global":
            if (
                self.project_id is None
                and self.owner_id is None
                and self.subsystem is None
                and self.initiative_id is None
                and self.ticket_id is None
                and self.repo_key is None
            ):
                return

        required, allowed = _SCOPE_FIELD_RULES[kind]
        present = {
            name
            for name in ("project_id", "owner_id", "subsystem", "initiative_id", "ticket_id", "repo_key")
            if getattr(self, name) is not None
        }
        missing = required - present
        if missing:
            raise InvalidScopeError(f"scope {kind!r} missing required fields: {', '.join(sorted(missing))}")
        disallowed = present - allowed
        if disallowed:
            raise InvalidScopeError(f"scope {kind!r} forbids fields: {', '.join(sorted(disallowed))}")

    @classmethod
    def for_global(cls) -> ClaimScope:
        return cls(kind="global")

    @classmethod
    def for_personal(
        cls,
        owner_id: str,
        *,
        project_id: ProjectId | None = None,
        repo_key: RepoKey | None = None,
    ) -> ClaimScope:
        return cls(kind="personal", owner_id=owner_id, project_id=project_id, repo_key=repo_key)

    @classmethod
    def for_project(cls, project_id: ProjectId, *, repo_key: RepoKey | None = None) -> ClaimScope:
        return cls(kind="project", project_id=project_id, repo_key=repo_key)

    @classmethod
    def for_subsystem(cls, project_id: ProjectId, subsystem: str, *, repo_key: RepoKey | None = None) -> ClaimScope:
        return cls(kind="subsystem", project_id=project_id, subsystem=subsystem, repo_key=repo_key)

    @classmethod
    def for_initiative(
        cls, project_id: ProjectId, initiative_id: str, *, repo_key: RepoKey | None = None
    ) -> ClaimScope:
        return cls(kind="initiative", project_id=project_id, initiative_id=initiative_id, repo_key=repo_key)

    @classmethod
    def for_ticket(cls, project_id: ProjectId, ticket_id: str, *, repo_key: RepoKey | None = None) -> ClaimScope:
        return cls(kind="ticket", project_id=project_id, ticket_id=ticket_id, repo_key=repo_key)


_SCOPE_FIELD_RULES: dict[ScopeKind, tuple[frozenset[str], frozenset[str]]] = {
    "global": (frozenset(), frozenset()),
    "personal": (frozenset({"owner_id"}), frozenset({"owner_id", "project_id", "repo_key"})),
    "project": (frozenset({"project_id"}), frozenset({"project_id", "repo_key"})),
    "subsystem": (frozenset({"project_id", "subsystem"}), frozenset({"project_id", "subsystem", "repo_key"})),
    "initiative": (
        frozenset({"project_id", "initiative_id"}),
        frozenset({"project_id", "initiative_id", "repo_key"}),
    ),
    "ticket": (frozenset({"project_id", "ticket_id"}), frozenset({"project_id", "ticket_id", "repo_key"})),
}


@dataclass(frozen=True, slots=True)
class ClaimSource:
    """Origin and attribution metadata for a claim."""

    kind: SourceKind
    actor: str
    ref: str
    recorded_at: datetime
    url: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _VALID_SOURCE_KINDS:
            raise InvalidClaimError(f"invalid source kind {self.kind!r}")
        actor = _validate_opaque(self.actor, "actor", error_cls=InvalidClaimError)
        if actor is not self.actor:
            object.__setattr__(self, "actor", actor)
        ref = _validate_line(self.ref, "source.ref")
        if ref is not self.ref:
            object.__setattr__(self, "ref", ref)
        recorded_at = _validate_utc(self.recorded_at, "source.recorded_at")
        if recorded_at is not self.recorded_at:
            object.__setattr__(self, "recorded_at", recorded_at)
        if self.url is not None:
            url = _validate_line(self.url, "source.url", max_len=2048)
            if url is not self.url:
                object.__setattr__(self, "url", url)


@dataclass(frozen=True, slots=True)
class ClaimRevision:
    """Version and repository revision anchor for a claim."""

    version: int
    git_sha: str | None = None
    ref: str | None = None
    content_hash: str | None = None

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version < 1:
            raise InvalidClaimError("revision.version must be a positive integer")
        if self.git_sha is not None:
            if not isinstance(self.git_sha, str) or _GIT_SHA.fullmatch(self.git_sha) is None:
                raise InvalidClaimError(f"invalid revision.git_sha {self.git_sha!r}")
            lowered_sha = self.git_sha.lower()
            if lowered_sha != self.git_sha:
                object.__setattr__(self, "git_sha", lowered_sha)
        if self.ref is not None:
            ref = _validate_line(self.ref, "revision.ref", max_len=255)
            if ref is not self.ref:
                object.__setattr__(self, "ref", ref)
        if self.content_hash is not None:
            if not isinstance(self.content_hash, str) or _CONTENT_HASH.fullmatch(self.content_hash) is None:
                raise InvalidClaimError(f"invalid revision.content_hash {self.content_hash!r}")
            lowered_hash = self.content_hash.lower()
            if lowered_hash != self.content_hash:
                object.__setattr__(self, "content_hash", lowered_hash)


@dataclass(frozen=True, slots=True)
class ClaimEvidence:
    """Supporting evidence anchor backing a claim."""

    kind: EvidenceKind
    locator: str
    summary: str
    digest: str | None = None
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.kind not in _VALID_EVIDENCE_KINDS:
            raise InvalidClaimError(f"invalid evidence kind {self.kind!r}")
        locator = _validate_line(self.locator, "evidence.locator", max_len=1024)
        if locator is not self.locator:
            object.__setattr__(self, "locator", locator)
        summary = _validate_text(self.summary, "evidence.summary", max_len=1024)
        if summary is not self.summary:
            object.__setattr__(self, "summary", summary)
        if self.digest is not None:
            if not isinstance(self.digest, str) or _CONTENT_HASH.fullmatch(self.digest) is None:
                raise InvalidClaimError(f"invalid evidence.digest {self.digest!r}")
            lowered_digest = self.digest.lower()
            if lowered_digest != self.digest:
                object.__setattr__(self, "digest", lowered_digest)
        if self.observed_at is not None:
            observed_at = _validate_utc(self.observed_at, "evidence.observed_at")
            if observed_at is not self.observed_at:
                object.__setattr__(self, "observed_at", observed_at)


@dataclass(frozen=True, slots=True)
class KnowledgeClaim:
    """A scoped, attributable claim with authority, revision, evidence, state, expiry, and lineage."""

    claim_id: ClaimId
    scope: ClaimScope
    claim_key: str
    statement: str
    source: ClaimSource
    authority: ClaimAuthority
    revision: ClaimRevision
    evidence: tuple[ClaimEvidence, ...]
    state: ClaimState = ClaimState.ACTIVE
    expires_at: datetime | None = None
    supersedes: tuple[ClaimId, ...] = ()
    superseded_by: ClaimId | None = None

    def __post_init__(self) -> None:
        cid = claim_id(self.claim_id)
        if cid is not self.claim_id:
            object.__setattr__(self, "claim_id", cid)
        if not isinstance(self.scope, ClaimScope):
            raise InvalidScopeError(f"expected ClaimScope, got {type(self.scope).__name__}")
        validated_key = _validate_claim_key(self.claim_key)
        if validated_key is not self.claim_key:
            object.__setattr__(self, "claim_key", validated_key)
        validated_stmt = _validate_text(self.statement, "statement")
        if validated_stmt is not self.statement:
            object.__setattr__(self, "statement", validated_stmt)
        if not isinstance(self.source, ClaimSource):
            raise InvalidClaimError(f"expected ClaimSource, got {type(self.source).__name__}")
        if not isinstance(self.authority, ClaimAuthority):
            raise InvalidClaimError(f"expected ClaimAuthority, got {type(self.authority).__name__}")
        if not isinstance(self.revision, ClaimRevision):
            raise InvalidClaimError(f"expected ClaimRevision, got {type(self.revision).__name__}")
        if not isinstance(self.state, ClaimState):
            raise InvalidClaimError(f"expected ClaimState, got {type(self.state).__name__}")

        allowed_authorities = _ALLOWED_AUTHORITY_BY_SOURCE[self.source.kind]
        if self.authority not in allowed_authorities:
            raise AuthorityViolationError(
                f"source kind {self.source.kind!r} cannot establish authority {self.authority.value!r}"
            )
        if self.authority is ClaimAuthority.TICKET_DECISION and self.scope.kind != "ticket":
            raise AuthorityViolationError("ticket_decision authority requires ticket scope")

        if isinstance(self.evidence, (str, bytes)):
            raise InvalidClaimError("evidence must be a sequence of ClaimEvidence")
        ev_tuple = self.evidence if type(self.evidence) is tuple else tuple(self.evidence)
        if not ev_tuple:
            raise InvalidClaimError("claim requires at least one ClaimEvidence entry")
        for item in ev_tuple:
            if not isinstance(item, ClaimEvidence):
                raise InvalidClaimError(f"expected ClaimEvidence, got {type(item).__name__}")
        if ev_tuple is not self.evidence:
            object.__setattr__(self, "evidence", ev_tuple)

        if self.expires_at is not None:
            exp = _validate_utc(self.expires_at, "expires_at")
            if exp <= self.source.recorded_at:
                raise InvalidClaimError("expires_at must be strictly after source.recorded_at")
            if exp is not self.expires_at:
                object.__setattr__(self, "expires_at", exp)

        if isinstance(self.supersedes, (str, bytes)):
            raise InvalidClaimError("supersedes must be a sequence of ClaimId values")
        seen_sup: set[ClaimId] = set()
        if self.supersedes:
            validated_sup: list[ClaimId] = []
            for target in self.supersedes:
                target_id = claim_id(target)
                if target_id == cid:
                    raise InvalidClaimError(f"claim {cid!r} cannot supersede itself")
                if target_id in seen_sup:
                    raise InvalidClaimError(f"duplicate supersedes target {target_id!r} on claim {cid!r}")
                seen_sup.add(target_id)
                validated_sup.append(target_id)
            object.__setattr__(self, "supersedes", tuple(validated_sup))
        elif type(self.supersedes) is not tuple:
            object.__setattr__(self, "supersedes", ())

        if self.superseded_by is not None:
            sup_by = claim_id(self.superseded_by)
            if sup_by == cid:
                raise InvalidClaimError(f"claim {cid!r} cannot be superseded_by itself")
            if sup_by in seen_sup:
                raise InvalidClaimError(f"claim {cid!r} cannot both supersede and be superseded_by {sup_by!r}")
            if sup_by is not self.superseded_by:
                object.__setattr__(self, "superseded_by", sup_by)

        if self.state is ClaimState.SUPERSEDED and self.superseded_by is None:
            raise InvalidClaimError("claim with state='superseded' must set superseded_by")
        if self.superseded_by is not None and self.state is not ClaimState.SUPERSEDED:
            raise InvalidClaimError("claim with superseded_by must have state='superseded'")

    def is_expired(self, at: datetime) -> bool:
        """Return whether this claim is expired at the given timezone-aware timestamp."""
        eval_at = _validate_utc(at, "at")
        return self.state is ClaimState.EXPIRED or (self.expires_at is not None and eval_at >= self.expires_at)


@dataclass(frozen=True)
class ClaimResolutionQuery:
    """Caller context resolved against a ProjectIdentityRegistry before selecting claims."""

    requester_repo: str | None = None
    project_id: ProjectId | None = None
    owner_id: str | None = None
    subsystems: tuple[str, ...] = ()
    initiative_id: str | None = None
    ticket_id: str | None = None
    include_global: bool = True

    def __post_init__(self) -> None:
        if self.owner_id is not None:
            object.__setattr__(
                self,
                "owner_id",
                _validate_opaque(self.owner_id, "owner_id", error_cls=InvalidScopeError),
            )
        if isinstance(self.subsystems, (str, bytes)):
            raise InvalidScopeError("subsystems must be a sequence of subsystem paths, not a string")
        object.__setattr__(self, "subsystems", tuple(_validate_subsystem(item) for item in self.subsystems))
        if self.initiative_id is not None:
            object.__setattr__(
                self,
                "initiative_id",
                _validate_opaque(self.initiative_id, "initiative_id", error_cls=InvalidScopeError),
            )
        if self.ticket_id is not None:
            object.__setattr__(
                self, "ticket_id", _validate_opaque(self.ticket_id, "ticket_id", error_cls=InvalidScopeError)
            )


@dataclass(frozen=True)
class ScopeResolution:
    """Result of resolving one ClaimScope against a stable permitted project."""

    scope: ClaimScope
    permitted: bool
    resolved_project_id: ProjectId
    reason: str
    repo: str | None = None
    repo_key: RepoKey | None = None


@dataclass(frozen=True, slots=True)
class WithheldClaim:
    """A claim withheld from default active resolution with a distinguishable reason."""

    claim: KnowledgeClaim
    reason: WithheldReason
    detail: str
    related_claim_ids: tuple[ClaimId, ...] = ()


@dataclass(frozen=True)
class ClaimResolutionResult:
    """Outcome of resolving claims for an authorized project scope at a specific point in time."""

    project_id: ProjectId
    evaluated_at: datetime
    active: tuple[KnowledgeClaim, ...]
    withheld: tuple[WithheldClaim, ...]
    repo: str | None = None
    repo_key: RepoKey | None = None

    def by_reason(self, reason: WithheldReason) -> tuple[WithheldClaim, ...]:
        return tuple(item for item in self.withheld if item.reason is reason)

    @property
    def superseded(self) -> tuple[WithheldClaim, ...]:
        return self.by_reason(WithheldReason.SUPERSEDED)

    @property
    def conflicting(self) -> tuple[WithheldClaim, ...]:
        return self.by_reason(WithheldReason.CONFLICTING)

    @property
    def expired(self) -> tuple[WithheldClaim, ...]:
        return self.by_reason(WithheldReason.EXPIRED)

    @property
    def foreign(self) -> tuple[WithheldClaim, ...]:
        return self.by_reason(WithheldReason.FOREIGN)

    @property
    def overridden(self) -> tuple[WithheldClaim, ...]:
        return self.by_reason(WithheldReason.OVERRIDDEN_BY_AUTHORITY)

    @property
    def revoked(self) -> tuple[WithheldClaim, ...]:
        return self.by_reason(WithheldReason.REVOKED)

    def effective_for(self, claim_key: str) -> KnowledgeClaim | None:
        """Return the highest-authority active claim for claim_key, or None if absent or withheld."""
        validated = _validate_claim_key(claim_key)
        for claim in self.active:
            if claim.claim_key == validated:
                return claim
        return None

    def claims(
        self,
        *,
        include_superseded: bool = False,
        include_expired: bool = False,
        include_conflicting: bool = False,
        include_overridden: bool = False,
        include_revoked: bool = False,
    ) -> tuple[KnowledgeClaim, ...]:
        """Return active claims by default; non-foreign withheld buckets require explicit opt-in."""
        opted_in: set[WithheldReason] = set()
        if include_superseded:
            opted_in.add(WithheldReason.SUPERSEDED)
        if include_expired:
            opted_in.add(WithheldReason.EXPIRED)
        if include_conflicting:
            opted_in.add(WithheldReason.CONFLICTING)
        if include_overridden:
            opted_in.add(WithheldReason.OVERRIDDEN_BY_AUTHORITY)
        if include_revoked:
            opted_in.add(WithheldReason.REVOKED)
        if not opted_in:
            return self.active
        extra = tuple(item.claim for item in self.withheld if item.reason in opted_in)
        return self.active + extra


def scope_covers(broader: ClaimScope, narrower: ClaimScope) -> bool:
    """Return True if a claim in broader scope is permitted to supersede a claim in narrower scope."""
    if narrower.kind == "personal":
        if broader.kind != "personal" or broader.owner_id != narrower.owner_id:
            return False
        if broader.project_id is not None and broader.project_id != narrower.project_id:
            return False
        if broader.repo_key is not None and broader.repo_key != narrower.repo_key:
            return False
        return True

    if broader.kind == "personal":
        return False
    if broader.kind == "global":
        return True
    if narrower.kind == "global":
        return False
    if broader.project_id != narrower.project_id:
        return False
    if broader.repo_key is not None and broader.repo_key != narrower.repo_key:
        return False

    if broader.kind == "project":
        return True
    if broader.kind == "subsystem":
        return (
            narrower.kind == "subsystem"
            and broader.subsystem is not None
            and narrower.subsystem is not None
            and _subsystem_matches(broader.subsystem, narrower.subsystem)
        )
    if broader.kind == "initiative":
        return narrower.kind == "initiative" and broader.initiative_id == narrower.initiative_id
    if broader.kind == "ticket":
        return narrower.kind == "ticket" and broader.ticket_id == narrower.ticket_id
    return False


def can_supersede(challenger: KnowledgeClaim, target: KnowledgeClaim) -> tuple[bool, str]:
    """Check whether challenger has sufficient authority and scope to supersede target."""
    if challenger.claim_id == target.claim_id:
        return False, "cannot-supersede-self"
    if challenger.authority.rank < target.authority.rank:
        return False, f"{challenger.authority.value}-cannot-supersede-{target.authority.value}"
    if not scope_covers(challenger.scope, target.scope):
        return False, "scope-does-not-cover-target"
    return True, "ok"


def supersede_claim(
    existing: KnowledgeClaim,
    replacement: KnowledgeClaim,
) -> tuple[KnowledgeClaim, KnowledgeClaim]:
    """Link replacement as the authorized successor to existing, failing closed on authority or scope violations."""
    if existing.claim_id == replacement.claim_id:
        raise InvalidSupersessionError(f"claim {existing.claim_id!r} cannot supersede itself")
    if replacement.authority.rank < existing.authority.rank:
        raise AuthorityViolationError(
            f"{replacement.authority.value} cannot supersede {existing.authority.value}"
        )
    if not scope_covers(replacement.scope, existing.scope):
        raise InvalidSupersessionError(
            f"scope {replacement.scope.kind!r} cannot supersede scope {existing.scope.kind!r}"
        )
    if replacement.state is ClaimState.REVOKED:
        raise InvalidSupersessionError(f"revoked claim {replacement.claim_id!r} cannot supersede another claim")
    if existing.superseded_by is not None and existing.superseded_by != replacement.claim_id:
        raise InvalidSupersessionError(
            f"claim {existing.claim_id!r} is already superseded by {existing.superseded_by!r}"
        )

    new_supersedes = (
        replacement.supersedes
        if existing.claim_id in replacement.supersedes
        else (*replacement.supersedes, existing.claim_id)
    )
    updated_existing = replace(existing, state=ClaimState.SUPERSEDED, superseded_by=replacement.claim_id)
    updated_replacement = replace(replacement, supersedes=new_supersedes)
    return updated_existing, updated_replacement


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _decision_evidence_summary(question: str, choice: str, *, max_len: int = 1024) -> str:
    clean_q = _TEXT_CONTROL.sub(" ", question).strip()
    clean_a = _TEXT_CONTROL.sub(" ", choice).strip()
    prefix = "Q: "
    sep = " -> A: "
    full = f"{prefix}{clean_q}{sep}{clean_a}"
    if len(full) <= max_len:
        return full
    budget = max_len - len(prefix) - len(sep)
    half = budget // 2
    if len(clean_q) <= half:
        q_part = clean_q
        a_part = _truncate_text(clean_a, budget - len(q_part))
    elif len(clean_a) <= half:
        a_part = clean_a
        q_part = _truncate_text(clean_q, budget - len(a_part))
    else:
        q_part = _truncate_text(clean_q, half)
        a_part = _truncate_text(clean_a, budget - len(q_part))
    return f"{prefix}{q_part}{sep}{a_part}"


def claim_from_ticket_decision(
    decision: Decision,
    *,
    registry: ProjectIdentityRegistry,
    repo: str,
    ticket_id: str,
    claim_key: str,
    claim_id_value: str | None = None,
    revision: ClaimRevision | None = None,
    expires_at: datetime | None = None,
) -> KnowledgeClaim:
    """Wrap an existing ticket Decision as a ticket-scoped claim without promoting it to product policy."""
    binding = registry.resolve_binding(repo)
    recorded_at = datetime.fromtimestamp(decision.answered_at, tz=timezone.utc)
    locator = f"{binding.normalized_repo}#{ticket_id}:answer:{decision.answer_id}:{decision.position}"
    default_cid = f"decision:{binding.project_id}:{ticket_id}:{decision.answer_id}:{decision.position}"
    cid = claim_id(claim_id_value or default_cid)
    url = decision.url.strip() or None if decision.url is not None else None
    return KnowledgeClaim(
        claim_id=cid,
        scope=ClaimScope.for_ticket(binding.project_id, ticket_id, repo_key=binding.repo_key),
        claim_key=claim_key,
        statement=decision.choice,
        source=ClaimSource(
            kind="ticket_decision",
            actor=decision.answerer,
            ref=locator,
            recorded_at=recorded_at,
            url=url,
        ),
        authority=ClaimAuthority.TICKET_DECISION,
        revision=revision or ClaimRevision(version=1, ref=binding.trusted_ref),
        evidence=(
            ClaimEvidence(
                kind="decision_record",
                locator=locator,
                summary=_decision_evidence_summary(decision.question, decision.choice),
                observed_at=recorded_at,
            ),
        ),
        state=ClaimState.ACTIVE,
        expires_at=expires_at,
    )


def _authorize_query(
    registry: ProjectIdentityRegistry,
    query: ClaimResolutionQuery,
) -> tuple[ProjectId, str | None, RepoKey | None]:
    if query.requester_repo is not None:
        binding = registry.resolve_binding(query.requester_repo)
        if query.project_id is not None:
            decision = registry.authorize_access(query.requester_repo, query.project_id, scope="product")
            if not decision.allowed:
                raise UnauthorizedScopeError(
                    f"repository {query.requester_repo!r} is not authorized for project {query.project_id!r} "
                    f"({decision.reason})"
                )
        return binding.project_id, binding.normalized_repo, binding.repo_key
    if query.project_id is not None:
        record = registry.require_project(query.project_id)
        return record.project_id, None, None
    raise UnauthorizedScopeError("claim resolution requires a permitted requester_repo or project_id")


def _evaluate_scope(
    scope: ClaimScope,
    *,
    resolved_project_id: ProjectId,
    resolved_repo_key: RepoKey | None,
    query: ClaimResolutionQuery,
) -> tuple[bool, str]:
    if scope.kind == "global":
        if not query.include_global:
            return False, "global-scope-excluded"
        return True, "permitted-global"

    if scope.kind == "personal":
        if query.owner_id is None or scope.owner_id != query.owner_id:
            return False, "foreign-personal-owner"
        if scope.project_id is not None and scope.project_id != resolved_project_id:
            return False, "foreign-project"
        if scope.repo_key is not None and scope.repo_key != resolved_repo_key:
            return False, "foreign-repo"
        return True, "permitted-personal"

    if scope.project_id != resolved_project_id:
        return False, "foreign-project"
    if scope.repo_key is not None and scope.repo_key != resolved_repo_key:
        return False, "foreign-repo"

    if scope.kind == "project":
        return True, "permitted-project"
    if scope.kind == "subsystem":
        if scope.subsystem is not None and any(
            _subsystem_matches(scope.subsystem, item) for item in query.subsystems
        ):
            return True, "permitted-subsystem"
        return False, "foreign-subsystem"
    if scope.kind == "initiative":
        if query.initiative_id is not None and scope.initiative_id == query.initiative_id:
            return True, "permitted-initiative"
        return False, "foreign-initiative"
    if scope.kind == "ticket":
        if query.ticket_id is not None and scope.ticket_id == query.ticket_id:
            return True, "permitted-ticket"
        return False, "foreign-ticket"
    return False, "unknown-scope"


def resolve_scope(
    scope: ClaimScope,
    *,
    registry: ProjectIdentityRegistry,
    query: ClaimResolutionQuery,
) -> ScopeResolution:
    """Resolve one ClaimScope against a stable permitted project in registry."""
    if not isinstance(scope, ClaimScope):
        raise InvalidScopeError(f"expected ClaimScope, got {type(scope).__name__}")
    resolved_project_id, resolved_repo, resolved_repo_key = _authorize_query(registry, query)
    permitted, reason = _evaluate_scope(
        scope,
        resolved_project_id=resolved_project_id,
        resolved_repo_key=resolved_repo_key,
        query=query,
    )
    return ScopeResolution(
        scope=scope,
        permitted=permitted,
        resolved_project_id=resolved_project_id,
        reason=reason,
        repo=resolved_repo,
        repo_key=resolved_repo_key,
    )


def _find_cycle_nodes(edges: dict[ClaimId, tuple[ClaimId, ...]]) -> set[ClaimId]:
    index_counter = 0
    indices: dict[ClaimId, int] = {}
    lowlink: dict[ClaimId, int] = {}
    stack: list[ClaimId] = []
    on_stack: set[ClaimId] = set()
    cycle_nodes: set[ClaimId] = set()

    def strongconnect(node: ClaimId) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)

        for nxt in edges.get(node, ()):
            if nxt not in edges:
                continue
            if nxt not in indices:
                strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])

        if lowlink[node] == indices[node]:
            component: list[ClaimId] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1 or node in edges.get(node, ()):
                cycle_nodes.update(component)

    for node in edges:
        if node not in indices:
            strongconnect(node)
    return cycle_nodes


def resolve_claims(
    claims: Iterable[KnowledgeClaim],
    *,
    registry: ProjectIdentityRegistry,
    query: ClaimResolutionQuery,
    now: datetime | None = None,
) -> ClaimResolutionResult:
    """Resolve active claims while distinguishing and withholding foreign, expired, superseded, and conflicting ones."""
    resolved_project_id, resolved_repo, resolved_repo_key = _authorize_query(registry, query)
    eval_at = datetime.now(timezone.utc) if now is None else _validate_utc(now, "now")

    all_claims: list[KnowledgeClaim] = []
    seen_ids: set[ClaimId] = set()
    for claim in claims:
        if not isinstance(claim, KnowledgeClaim):
            raise InvalidClaimError(f"expected KnowledgeClaim, got {type(claim).__name__}")
        if claim.claim_id in seen_ids:
            raise DuplicateClaimError(f"duplicate claim_id {claim.claim_id!r}")
        seen_ids.add(claim.claim_id)
        all_claims.append(claim)

    withheld: list[WithheldClaim] = []
    in_scope: dict[ClaimId, KnowledgeClaim] = {}

    for claim in all_claims:
        permitted, reason = _evaluate_scope(
            claim.scope,
            resolved_project_id=resolved_project_id,
            resolved_repo_key=resolved_repo_key,
            query=query,
        )
        if not permitted:
            withheld.append(WithheldClaim(claim=claim, reason=WithheldReason.FOREIGN, detail=reason))
            continue
        if claim.state is ClaimState.REVOKED:
            withheld.append(WithheldClaim(claim=claim, reason=WithheldReason.REVOKED, detail="claim-revoked"))
            continue
        in_scope[claim.claim_id] = claim

    valid_edges: dict[ClaimId, list[ClaimId]] = {cid: [] for cid in in_scope}
    invalid_superseders: dict[ClaimId, tuple[str, tuple[ClaimId, ...]]] = {}

    for cid, claim in in_scope.items():
        rejected_targets: list[ClaimId] = []
        rejected_reason = ""
        accepted_targets: list[ClaimId] = []
        for target_id in claim.supersedes:
            target = in_scope.get(target_id)
            if target is None:
                continue
            ok, reason = can_supersede(claim, target)
            if not ok:
                rejected_targets.append(target_id)
                if not rejected_reason:
                    rejected_reason = reason
            else:
                accepted_targets.append(target_id)
        if rejected_targets:
            invalid_superseders[cid] = (rejected_reason, tuple(sorted(rejected_targets)))
        else:
            valid_edges[cid] = accepted_targets

    for cid, (reason, targets) in invalid_superseders.items():
        withheld.append(
            WithheldClaim(
                claim=in_scope[cid],
                reason=WithheldReason.OVERRIDDEN_BY_AUTHORITY,
                detail=reason,
                related_claim_ids=targets,
            )
        )

    for cid, claim in in_scope.items():
        if cid in invalid_superseders or claim.superseded_by is None:
            continue
        superseder = in_scope.get(claim.superseded_by)
        if superseder is None or superseder.claim_id in invalid_superseders:
            continue
        ok, _ = can_supersede(superseder, claim)
        if not ok:
            continue
        if cid not in valid_edges[superseder.claim_id]:
            valid_edges[superseder.claim_id].append(cid)

    active_graph = {
        cid: tuple(targets) for cid, targets in valid_edges.items() if targets and cid not in invalid_superseders
    }
    cycle_nodes = _find_cycle_nodes(active_graph) if active_graph else set()
    conflicting_by_key: dict[str, list[KnowledgeClaim]] = {}
    if cycle_nodes:
        sorted_cycle = tuple(sorted(cycle_nodes))
        for cid in sorted_cycle:
            others = tuple(other for other in sorted_cycle if other != cid)
            cycle_claim = in_scope[cid]
            withheld.append(
                WithheldClaim(
                    claim=cycle_claim,
                    reason=WithheldReason.CONFLICTING,
                    detail="supersession-cycle",
                    related_claim_ids=others,
                )
            )
            if not cycle_claim.is_expired(eval_at):
                conflicting_by_key.setdefault(cycle_claim.claim_key, []).append(cycle_claim)

    superseded_by_map: dict[ClaimId, list[ClaimId]] = {}
    for cid, targets in active_graph.items():
        if cid in cycle_nodes:
            continue
        for target_id in targets:
            if target_id not in cycle_nodes:
                superseded_by_map.setdefault(target_id, []).append(cid)

    remaining: list[KnowledgeClaim] = []
    for cid, claim in in_scope.items():
        if cid in invalid_superseders or cid in cycle_nodes:
            continue
        superseders = superseded_by_map.get(cid, ())
        if superseders:
            withheld.append(
                WithheldClaim(
                    claim=claim,
                    reason=WithheldReason.SUPERSEDED,
                    detail="superseded-by-newer-claim",
                    related_claim_ids=tuple(sorted(superseders)),
                )
            )
            continue
        if claim.is_expired(eval_at):
            withheld.append(
                WithheldClaim(
                    claim=claim,
                    reason=WithheldReason.EXPIRED,
                    detail="claim-expired",
                )
            )
            continue
        if claim.state is ClaimState.CONFLICTING:
            withheld.append(
                WithheldClaim(
                    claim=claim,
                    reason=WithheldReason.CONFLICTING,
                    detail="explicitly-conflicting",
                )
            )
            conflicting_by_key.setdefault(claim.claim_key, []).append(claim)
            continue
        remaining.append(claim)

    by_key: dict[str, list[KnowledgeClaim]] = {}
    for claim in remaining:
        by_key.setdefault(claim.claim_key, []).append(claim)

    active: list[KnowledgeClaim] = []
    for key, group in by_key.items():
        prior_conflicts = conflicting_by_key.get(key, ())
        if not prior_conflicts and len(group) == 1:
            active.append(group[0])
            continue
        if prior_conflicts:
            max_conflict_rank = max(item.authority.rank for item in prior_conflicts)
            blocker_ids = tuple(
                sorted(item.claim_id for item in prior_conflicts if item.authority.rank == max_conflict_rank)
            )
            unblocked: list[KnowledgeClaim] = []
            for item in group:
                if item.authority.rank < max_conflict_rank:
                    withheld.append(
                        WithheldClaim(
                            claim=item,
                            reason=WithheldReason.CONFLICTING,
                            detail="blocked-by-higher-authority-conflict",
                            related_claim_ids=blocker_ids,
                        )
                    )
                else:
                    unblocked.append(item)
            group = unblocked
            if not group:
                continue

        max_rank = max(item.authority.rank for item in group)
        top = [item for item in group if item.authority.rank == max_rank]
        lower = [item for item in group if item.authority.rank < max_rank]
        top_statements = {_normalize_statement(item.statement) for item in top}

        if len(top_statements) > 1:
            top_ids = tuple(sorted(item.claim_id for item in top))
            for item in top:
                norm = _normalize_statement(item.statement)
                opponents = tuple(
                    sorted(other.claim_id for other in top if _normalize_statement(other.statement) != norm)
                )
                withheld.append(
                    WithheldClaim(
                        claim=item,
                        reason=WithheldReason.CONFLICTING,
                        detail="conflicting-same-authority",
                        related_claim_ids=opponents,
                    )
                )
            for item in lower:
                withheld.append(
                    WithheldClaim(
                        claim=item,
                        reason=WithheldReason.CONFLICTING,
                        detail="blocked-by-higher-authority-conflict",
                        related_claim_ids=top_ids,
                    )
                )
            continue

        winning_statement = next(iter(top_statements))
        winning_ids = tuple(sorted(item.claim_id for item in top))
        winning_authority = top[0].authority.value
        active.extend(top)
        for item in lower:
            if _normalize_statement(item.statement) != winning_statement:
                withheld.append(
                    WithheldClaim(
                        claim=item,
                        reason=WithheldReason.OVERRIDDEN_BY_AUTHORITY,
                        detail=f"{item.authority.value}-cannot-override-{winning_authority}",
                        related_claim_ids=winning_ids,
                    )
                )
            else:
                active.append(item)

    active.sort(key=lambda c: (-c.authority.rank, _SCOPE_ORDER[c.scope.kind], c.claim_key, c.claim_id))
    withheld.sort(key=lambda w: (w.reason.value, w.claim.claim_key, w.claim.claim_id))

    return ClaimResolutionResult(
        project_id=resolved_project_id,
        evaluated_at=eval_at,
        active=tuple(active),
        withheld=tuple(withheld),
        repo=resolved_repo,
        repo_key=resolved_repo_key,
    )
