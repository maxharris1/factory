"""Sanitize one verified local engineering lesson into a pending, reviewable general proposal.

A proposal carries no origin identifiers, private copy, evidence URLs or user
data; provenance lives only in the separate OriginAuditLink. Nothing here
writes to a KnowledgeStore: publishing a proposal is a later, human-reviewed step.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, get_args

from lib.commands.knowledge import assess_policy_protection
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimId,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimState,
    KnowledgeClaim,
    KnowledgeClaimError,
)
from lib.knowledge_store import KnowledgeStore, claim_fingerprint
from lib.project_identity import ProjectId, ProjectIdentityError, ProjectRecord, RepoKey, project_id
from lib.project_manifest import MANIFEST_VERSION, ProjectManifest, TrustedSettings, recheck_manifest
from lib.redact import DECODE_ROUNDS, redact
from lib.secret_scan import PATTERNS as SECRET_PATTERNS

GENERALIZATION_VERSION = 1
GENERAL_KEY_PREFIX = "general."
PROPOSAL_ID_PREFIX = "general-prop-"

LessonKind = Literal["engineering_technique", "product_preference"]

_BLOCKED_KEY_PREFIXES = (
    "product.", "preference.", "preferences.", "ux.", "copy.", "branding.",
    "pricing.", "persona.", "vision.", "onboarding.",
)
_PREFERENCE_AUTHORITIES = frozenset({ClaimAuthority.INFERRED_PREFERENCE, ClaimAuthority.APPROVED_INTENT})
_CLAIM_KEY = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,199}$")
_KEY_SEPARATORS = "._:/-"
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_PROTECTED_REASON = re.compile(r"^(?:approved-intent|approved-doc|global-scope|protected-key:[a-z_.]+)$")

_MARKDOWN_LINK = re.compile(r"\[([^\]\n]*)\]\([^)\n]*\)")
_URL = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+.\-]*://|\bgit@|\b(?:www\.)?(?:github\.com|linear\.app)/)[^\s'\"<>)\]]*"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_HOME_PATH = re.compile(r"(?:/Users/|/home/|~/|[A-Za-z]:\\Users\\)[^\s'\"<>)\]]*")
_REPO_REF = re.compile(r"\b[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:#\d+|@[0-9a-fA-F]{7,64}(?::[^\s'\"<>)\]]*)?)")
_HANDLE = re.compile(r"(?<![\w.@/])@[A-Za-z0-9][A-Za-z0-9-]*(?:\[bot\])?")
_SHA = re.compile(r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,64}\b")
_HASH_TICKET = re.compile(r"(?<![\w&])#\d+\b")
_KEYED_TICKET = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-\d+\b")
# Standards and algorithms read like tracker keys (SHA-256, UTF-8) but name no project.
_STANDARD_PREFIXES = frozenset({"AES", "CVE", "HTTP", "ISO", "MD", "RFC", "SHA", "TLS", "UTF"})
_HEX = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
_CATEGORIES = frozenset({
    "url", "email", "home-path", "handle", "repo-ref", "private-copy",
    "user-data", "origin-identifier", "commit-sha", "ticket-ref",
})
_JSON_ESCAPE = re.compile(r"\\(?:u00([0-7][0-9A-Fa-f])|([/\"']))")


class GeneralizationError(KnowledgeClaimError):
    """Base error for a lesson that cannot become a general proposal."""


class EligibilityError(GeneralizationError):
    """The origin project or source claim is not trusted, verified and current."""


class PreferenceNotGeneralizableError(EligibilityError):
    """Product, personal or preference knowledge never generalizes across projects."""


class SanitizationError(GeneralizationError):
    """The lesson holds secrets, encoded content, or origin data that survived scrubbing."""


class ProposalStatus(str, Enum):
    PENDING_REVIEW = "pending_review"
    PUBLISHED = "published"
    REVOKED = "revoked"


def _strings(value: object, field_name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise GeneralizationError(f"{field_name} must be a sequence of strings")
    items = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise GeneralizationError(f"{field_name} entries must be non-empty strings")
        items.append(item.strip())
    return tuple(items)


@dataclass(frozen=True)
class OriginPrivacyContext:
    """Origin-only data the sanitizer must strip: the trusted manifest, private copy and user identifiers."""

    manifest: ProjectManifest | None = None
    private_copy: tuple[str, ...] = ()
    user_identifiers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.manifest is not None and not isinstance(self.manifest, ProjectManifest):
            raise GeneralizationError(f"expected ProjectManifest, got {type(self.manifest).__name__}")
        object.__setattr__(self, "private_copy", _strings(self.private_copy, "private_copy"))
        object.__setattr__(self, "user_identifiers", _strings(self.user_identifiers, "user_identifiers"))


@dataclass(frozen=True)
class GeneralizationCandidate:
    """One local claim offered for generalization, with optional reviewer-proposed wording."""

    origin_project_id: ProjectId
    source_claim: KnowledgeClaim
    version: int = GENERALIZATION_VERSION
    kind: LessonKind = "engineering_technique"
    proposed_key: str | None = None
    proposed_statement: str | None = None
    privacy: OriginPrivacyContext = field(default_factory=OriginPrivacyContext)

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != GENERALIZATION_VERSION:
            raise GeneralizationError(f"unsupported generalization version {self.version!r}")
        try:
            object.__setattr__(self, "origin_project_id", project_id(self.origin_project_id))
        except (ProjectIdentityError, TypeError) as exc:
            raise EligibilityError(str(exc)) from exc
        if not isinstance(self.source_claim, KnowledgeClaim):
            raise GeneralizationError(f"expected KnowledgeClaim, got {type(self.source_claim).__name__}")
        if self.kind not in get_args(LessonKind):
            raise GeneralizationError(f"invalid lesson kind {self.kind!r}")
        for name in ("proposed_key", "proposed_statement"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise GeneralizationError(f"{name} must be a non-empty string")
        if not isinstance(self.privacy, OriginPrivacyContext):
            raise GeneralizationError(f"expected OriginPrivacyContext, got {type(self.privacy).__name__}")


@dataclass(frozen=True)
class GeneralizationProposal:
    """The public review artifact. Its digest covers only sanitized content, so it reveals nothing of the origin."""

    version: int
    proposal_id: str
    proposal_digest: str
    lesson_key: str
    statement: str
    protected_reasons: tuple[str, ...]
    redactions_applied: tuple[str, ...]
    status: ProposalStatus = ProposalStatus.PENDING_REVIEW
    human_review_required: bool = True

    def to_public_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "proposal_id": self.proposal_id,
            "proposal_digest": self.proposal_digest,
            "lesson_key": self.lesson_key,
            "statement": self.statement,
            "status": self.status.value,
            "human_review_required": self.human_review_required,
            "protected_reasons": list(self.protected_reasons),
            "redactions_applied": list(self.redactions_applied),
        }


@dataclass(frozen=True)
class OriginAuditLink:
    """Origin-only provenance for a proposal; never shared beyond the origin project."""

    version: int
    proposal_id: str
    proposal_digest: str
    origin_project_id: ProjectId
    origin_repo_key: RepoKey | None
    source_claim_id: ClaimId
    source_claim_key: str
    source_revision: ClaimRevision
    source_evidence: tuple[ClaimEvidence, ...]
    source_url: str | None
    source_recorded_at: datetime


@dataclass(frozen=True)
class GeneralizationDraft:
    proposal: GeneralizationProposal
    origin_link: OriginAuditLink


def proposal_digest(version: int, lesson_key: str, statement: str) -> str:
    payload = json.dumps(
        {"version": version, "lesson_key": lesson_key, "statement": statement},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _decode(text: str) -> tuple[str, bool]:
    """Undo percent and JSON escapes until stable; False when DECODE_ROUNDS is not enough."""
    current = text
    for _ in range(DECODE_ROUNDS):
        decoded = _JSON_ESCAPE.sub(lambda m: chr(int(m[1], 16)) if m[1] else m[2], urllib.parse.unquote(current))
        if decoded == current:
            return current, True
        current = decoded
    return current, False


def _normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")


def _term_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    unique = sorted({_normalize(t).strip() for t in terms if t and t.strip()}, key=lambda t: (-len(t), t))
    if not unique:
        return None
    body = "|".join(re.escape(t) for t in unique)
    return re.compile(rf"(?i)(?<![A-Za-z0-9])(?:{body})(?![A-Za-z0-9])")


@dataclass(frozen=True)
class _Forbidden:
    origin: re.Pattern[str] | None
    private: re.Pattern[str] | None
    user: re.Pattern[str] | None
    shas: tuple[str, ...]


def _forbidden(record: ProjectRecord, claim: KnowledgeClaim, privacy: OriginPrivacyContext) -> _Forbidden:
    origin: list[str] = [record.project_id]
    for binding in record.repos:
        origin += [binding.repo, binding.normalized_repo, binding.owner, binding.name, binding.repo_key]
        origin += [binding.repo_id or "", *binding.linear_project_ids]
        for previous in binding.previous_repos:
            owner, _, name = previous.partition("/")
            origin += [previous, owner, name]
    manifest = privacy.manifest
    if manifest is not None:
        origin += [manifest.project_id, manifest.name or "", manifest.product_source.location]
        origin += list(manifest.tracker.linear_project_ids)
        for entry in manifest.repos:
            owner, _, name = entry.repo.partition("/")
            origin += [entry.repo, owner, name, entry.repo_id or ""]
    scope = claim.scope
    origin += [claim.claim_id, scope.project_id or "", scope.repo_key or "", scope.ticket_id or ""]
    origin += [scope.initiative_id or "", scope.owner_id or "", claim.source.ref, claim.source.url or ""]
    origin += [claim.revision.content_hash or ""]
    origin += [item.locator for item in claim.evidence]
    user = [claim.source.actor, *privacy.user_identifiers]
    shas = tuple(sha for sha in (claim.revision.git_sha,) if sha)
    return _Forbidden(_term_pattern(origin), _term_pattern(privacy.private_copy), _term_pattern(user), shas)


_Rule = tuple[str, re.Pattern[str], Callable[[re.Match[str]], bool]]


def _always(_match: re.Match[str]) -> bool:
    return True


def _rules(forbidden: _Forbidden, *, fold_case: bool) -> list[_Rule]:
    """Ordered (category, pattern, applies) rules shared by scrubbing and leak verification."""
    keyed_ticket = re.compile(_KEYED_TICKET.pattern, re.IGNORECASE if fold_case else 0)
    rules: list[tuple[str, re.Pattern[str] | None, Callable[[re.Match[str]], bool]]] = [
        ("url", _URL, _always),
        ("email", _EMAIL, _always),
        ("home-path", _HOME_PATH, _always),
        ("handle", _HANDLE, _always),
        ("repo-ref", _REPO_REF, _always),
        ("ticket-ref", _HASH_TICKET, _always),
        ("ticket-ref", keyed_ticket, lambda m: m[1].upper() not in _STANDARD_PREFIXES),
        ("private-copy", forbidden.private, _always),
        ("user-data", forbidden.user, _always),
        ("origin-identifier", forbidden.origin, _always),
        ("commit-sha", _SHA, _always),
        ("commit-sha", _HEX, lambda m: any(sha.startswith(m[0].lower()) for sha in forbidden.shas)),
    ]
    return [(category, pattern, applies) for category, pattern, applies in rules if pattern is not None]


def _scrub(text: str, forbidden: _Forbidden, applied: set[str], *, placeholder: bool) -> str:
    text = _MARKDOWN_LINK.sub(r"\1", _normalize(text))
    for category, pattern, applies in _rules(forbidden, fold_case=not placeholder):

        def replace_match(match: re.Match[str], category: str = category, applies=applies) -> str:
            if not applies(match):
                return match[0]
            applied.add(category)
            return f"[{category}]" if placeholder else ""

        text = pattern.sub(replace_match, text)
    return text


def _leaks(text: str, forbidden: _Forbidden, *, fold_case: bool) -> set[str]:
    text = _normalize(text)
    return {
        category
        for category, pattern, applies in _rules(forbidden, fold_case=fold_case)
        if any(applies(match) for match in pattern.finditer(text))
    }


def _has_secret(text: str) -> bool:
    data = text.encode("utf-8")
    return any(pattern.search(data) for _, pattern in SECRET_PATTERNS)


def _check_content(name: str, value: str, forbidden: _Forbidden, *, fold_case: bool) -> None:
    decoded, settled = _decode(value)
    if not settled or decoded != value:
        raise SanitizationError(f"{name} holds percent or JSON-escaped content")
    if _has_secret(value) or redact(value) != value:
        raise SanitizationError(f"{name} holds secret-like content")
    leaks = _leaks(value, forbidden, fold_case=fold_case)
    if leaks:
        raise SanitizationError(f"{name} still holds {', '.join(sorted(leaks))}")


def _check_proposal(proposal: GeneralizationProposal, forbidden: _Forbidden) -> None:
    if not isinstance(proposal, GeneralizationProposal):
        raise SanitizationError(f"expected GeneralizationProposal, got {type(proposal).__name__}")
    if proposal.version != GENERALIZATION_VERSION:
        raise SanitizationError(f"unsupported proposal version {proposal.version!r}")
    if _DIGEST.fullmatch(proposal.proposal_digest) is None or proposal.proposal_digest != proposal_digest(
        proposal.version, proposal.lesson_key, proposal.statement
    ):
        raise SanitizationError("proposal_digest does not match the sanitized content")
    if proposal.proposal_id != f"{PROPOSAL_ID_PREFIX}{proposal.proposal_digest[:32]}":
        raise SanitizationError("proposal_id does not match proposal_digest")
    if (
        not proposal.lesson_key.startswith(GENERAL_KEY_PREFIX)
        or _CLAIM_KEY.fullmatch(proposal.lesson_key) is None
        or not proposal.statement.strip()
    ):
        raise SanitizationError("proposal has an empty or invalid lesson_key or statement")
    if not proposal.human_review_required or proposal.status is not ProposalStatus.PENDING_REVIEW:
        raise SanitizationError("a new proposal must be pending human review")
    if "global-scope" not in proposal.protected_reasons or any(
        _PROTECTED_REASON.fullmatch(reason) is None for reason in proposal.protected_reasons
    ):
        raise SanitizationError("protected_reasons holds an unknown reason")
    if not set(proposal.redactions_applied) <= _CATEGORIES:
        raise SanitizationError("redactions_applied holds an unknown category")
    _check_content("lesson_key", proposal.lesson_key, forbidden, fold_case=True)
    _check_content("statement", proposal.statement, forbidden, fold_case=False)


def verify_sanitized(
    proposal: GeneralizationProposal,
    *,
    forbidden_terms: Iterable[str] = (),
    forbidden_shas: Iterable[str] = (),
) -> None:
    """Raise SanitizationError unless the proposal is well-formed and holds no secret, encoding or listed term."""
    shas = tuple(sha.lower() for sha in forbidden_shas)
    _check_proposal(proposal, _Forbidden(_term_pattern(forbidden_terms), None, None, shas))


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise EligibilityError("now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def _blocked_key(key: str) -> bool:
    bare = key.removeprefix(GENERAL_KEY_PREFIX)
    return any(k.startswith(prefix) for k in (key, bare) for prefix in _BLOCKED_KEY_PREFIXES)


def _check_eligible(
    candidate: GeneralizationCandidate,
    trusted: TrustedSettings,
    eval_at: datetime,
    store: KnowledgeStore | None,
) -> ProjectRecord:
    if not isinstance(trusted, TrustedSettings):
        raise EligibilityError("generalization requires trusted settings")
    try:
        record = trusted.registry.require_project(candidate.origin_project_id)
    except ProjectIdentityError as exc:
        raise EligibilityError(f"origin project is not registered: {exc}") from exc
    manifest = candidate.privacy.manifest
    if manifest is not None:
        if manifest.version != MANIFEST_VERSION or manifest.project_id != record.project_id:
            raise EligibilityError("manifest does not describe the origin project at the current version")
        findings = recheck_manifest(manifest, trusted)
        if findings:
            raise EligibilityError(f"manifest fails trusted checks: {', '.join(f.code for f in findings)}")

    claim = candidate.source_claim
    if candidate.kind == "product_preference":
        raise PreferenceNotGeneralizableError("product preferences never generalize")
    if claim.scope.kind == "personal":
        raise PreferenceNotGeneralizableError("personal claims never generalize")
    if claim.scope.kind == "global":
        raise EligibilityError("claim is already global")
    if claim.scope.project_id != record.project_id:
        raise EligibilityError("source claim belongs to another project")
    if claim.scope.repo_key is not None and all(b.repo_key != claim.scope.repo_key for b in record.repos):
        raise EligibilityError("source claim names a repo the origin project does not own")
    if claim.authority in _PREFERENCE_AUTHORITIES:
        raise PreferenceNotGeneralizableError(f"{claim.authority.value} claims never generalize")
    if claim.authority is not ClaimAuthority.VERIFIED_FACT:
        raise EligibilityError(f"only verified_fact claims generalize, not {claim.authority.value}")
    if claim.state is not ClaimState.ACTIVE or claim.is_expired(eval_at):
        raise EligibilityError("source claim is not active")
    if _blocked_key(claim.claim_key) or (candidate.proposed_key and _blocked_key(candidate.proposed_key)):
        raise PreferenceNotGeneralizableError("product, preference and onboarding keys never generalize")
    if store is not None:
        _check_stored(claim, record, trusted, store, eval_at)
    return record


def _check_stored(
    claim: KnowledgeClaim,
    record: ProjectRecord,
    trusted: TrustedSettings,
    store: KnowledgeStore,
    eval_at: datetime,
) -> None:
    scope = claim.scope
    repo = next((b.repo for b in record.repos if b.repo_key == scope.repo_key), None)
    query = ClaimResolutionQuery(
        requester_repo=repo,
        project_id=record.project_id,
        subsystems=(scope.subsystem,) if scope.subsystem else (),
        initiative_id=scope.initiative_id,
        ticket_id=scope.ticket_id,
        include_global=False,
    )
    result = store.read(query, registry=trusted.registry, now=eval_at)
    stored = next((c for c in result.active if c.claim_id == claim.claim_id), None)
    if stored is None or claim_fingerprint(stored) != claim_fingerprint(claim):
        raise EligibilityError("source claim is not the current active claim in the store")


def _sanitize_key(raw: str, forbidden: _Forbidden, applied: set[str]) -> str:
    key = _scrub(raw.lower().removeprefix(GENERAL_KEY_PREFIX), forbidden, applied, placeholder=False)
    key = re.sub(rf"([{re.escape(_KEY_SEPARATORS)}])[{re.escape(_KEY_SEPARATORS)}]+", r"\1", key)
    key = key.strip(_KEY_SEPARATORS)
    lesson_key = f"{GENERAL_KEY_PREFIX}{key}"
    if not key or _CLAIM_KEY.fullmatch(lesson_key) is None or _blocked_key(lesson_key):
        raise SanitizationError("lesson key is empty or invalid after sanitization")
    return lesson_key


def _sanitize_statement(raw: str, forbidden: _Forbidden, applied: set[str]) -> str:
    text = re.sub(r"\s+", " ", _scrub(raw, forbidden, applied, placeholder=True)).strip()
    if not re.sub(r"\[[a-z-]+\]", "", text).strip(" .,;:-()"):
        raise SanitizationError("statement is empty after sanitization")
    return text


def _protected_reasons(lesson_key: str, claim: KnowledgeClaim) -> tuple[str, ...]:
    reasons: set[str] = set(assess_policy_protection(claim))
    for key in (lesson_key, lesson_key.removeprefix(GENERAL_KEY_PREFIX)):
        reasons.update(assess_policy_protection(replace(claim, scope=ClaimScope.for_global(), claim_key=key)))
    return tuple(sorted(reasons))


def propose_generalization(
    candidate: GeneralizationCandidate,
    *,
    trusted: TrustedSettings,
    store: KnowledgeStore | None = None,
    now: datetime | None = None,
) -> GeneralizationDraft:
    """Build a sanitized, pending proposal and its origin link from one eligible claim; writes nothing."""
    if not isinstance(candidate, GeneralizationCandidate):
        raise GeneralizationError(f"expected GeneralizationCandidate, got {type(candidate).__name__}")
    eval_at = _utc_now(now)
    record = _check_eligible(candidate, trusted, eval_at, store)
    claim = candidate.source_claim
    raw_key = candidate.proposed_key or claim.claim_key
    raw_statement = candidate.proposed_statement or claim.statement
    for name, raw in (("lesson key", raw_key), ("statement", raw_statement)):
        if _has_secret(raw) or _has_secret(_decode(raw)[0]):
            raise SanitizationError(f"{name} holds a secret")

    forbidden = _forbidden(record, claim, candidate.privacy)
    applied: set[str] = set()
    lesson_key = _sanitize_key(raw_key, forbidden, applied)
    statement = _sanitize_statement(raw_statement, forbidden, applied)
    digest = proposal_digest(GENERALIZATION_VERSION, lesson_key, statement)
    proposal = GeneralizationProposal(
        version=GENERALIZATION_VERSION,
        proposal_id=f"{PROPOSAL_ID_PREFIX}{digest[:32]}",
        proposal_digest=digest,
        lesson_key=lesson_key,
        statement=statement,
        protected_reasons=_protected_reasons(lesson_key, claim),
        redactions_applied=tuple(sorted(applied)),
    )
    _check_proposal(proposal, forbidden)
    origin_link = OriginAuditLink(
        version=GENERALIZATION_VERSION,
        proposal_id=proposal.proposal_id,
        proposal_digest=digest,
        origin_project_id=record.project_id,
        origin_repo_key=claim.scope.repo_key,
        source_claim_id=claim.claim_id,
        source_claim_key=claim.claim_key,
        source_revision=claim.revision,
        source_evidence=claim.evidence,
        source_url=claim.source.url,
        source_recorded_at=claim.source.recorded_at,
    )
    return GeneralizationDraft(proposal=proposal, origin_link=origin_link)
