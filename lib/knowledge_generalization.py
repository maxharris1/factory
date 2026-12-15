"""Sanitize one verified local engineering lesson into a reviewable general proposal, and publish it once approved.

A proposal carries no origin identifiers, private copy, evidence URLs or user
data; provenance lives only in the separate OriginAuditLink. Publishing needs a
trusted reviewer's approval of the exact proposal digest, and writes the
provenance as an audit claim scoped to the origin project alone.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
import unicodedata
import urllib.parse
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, get_args

from lib.commands.knowledge import _open_rw, assess_policy_protection
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimId,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    KnowledgeClaim,
    KnowledgeClaimError,
)
from lib.knowledge_store import (
    _INSERT_CLAIM_SQL,
    _SELECT_CLAIM_COLUMNS,
    LATEST_VERSION,
    KnowledgeMigrationError,
    KnowledgeStore,
    _claim_columns,
    _immediate_transaction,
    _tuple_to_claim,
    claim_fingerprint,
    schema_version,
)
from lib.project_identity import ProjectId, ProjectIdentityError, ProjectRecord, RepoKey, project_id
from lib.project_manifest import MANIFEST_VERSION, ProjectManifest, TrustedSettings, recheck_manifest
from lib.redact import DECODE_ROUNDS, redact
from lib.secret_scan import PATTERNS as SECRET_PATTERNS

GENERALIZATION_VERSION = 1
GENERAL_KEY_PREFIX = "general."
PROPOSAL_ID_PREFIX = "general-prop-"
LESSON_ID_PREFIX = "general-"
AUDIT_ID_PREFIX = "general-audit-"
AUDIT_KEY_PREFIX = "audit.generalization."
PUBLISHER_ACTOR = "knowledge-generalization"

LessonKind = Literal["engineering_technique", "product_preference"]

_BLOCKED_KEY_SEGMENTS = frozenset({
    "product", "preference", "preferences", "ux", "copy", "branding",
    "pricing", "persona", "vision", "onboarding",
})
_PREFERENCE_AUTHORITIES = frozenset({ClaimAuthority.INFERRED_PREFERENCE, ClaimAuthority.APPROVED_INTENT})
_CLAIM_KEY = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,199}$")
_KEY_SEPARATORS = "._:/-"
_SEGMENT_BOUNDARY = re.compile(r"[.:/]")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_ID_SUFFIX = re.compile(r"^[0-9a-f]{32}$")
_PROTECTED_REASON = re.compile(r"^(?:approved-intent|approved-doc|global-scope|protected-key:[a-z_.]+)$")

_MARKDOWN_LINK = re.compile(r"\[([^\]\n]*)\]\([^)\n]*\)")
_URL = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+.\-]*://(?:\[[0-9a-f:.%]+\])?|\bgit@|\b(?:www\.)?(?:github\.com|linear\.app)/)"
    r"[^\s'\"<>)\]]*"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_WIN_HOME = r"[A-Za-z]:[\\/](?i:users)"
_PATH_WORD = r"[^\\/\s'\"`<>|*?]*[^\\/\s'\"`<>|*?.,;:!)\]]"
_USER_DIR = rf"(?:{_PATH_WORD}(?: {_PATH_WORD}){{0,2}}[\\/])?"
_HOME_PATH = re.compile(
    rf"(?<=([\"'`]))(?:/Users/|/home/|~/|{_WIN_HOME}[\\/])[^\r\n\"'`]*(?=\1)"
    rf"|{_WIN_HOME}\\{_USER_DIR}(?:{_PATH_WORD}(?: {_PATH_WORD})*\\|{_PATH_WORD}/)*(?:{_PATH_WORD})?"
    rf"|(?:/Users/|/home/|{_WIN_HOME}/){_USER_DIR}[^\s'\"`<>)\]]*"
    rf"|~/[^\s'\"`<>)\]]*"
)
_REPO_REF = re.compile(r"\b[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:#\d+|@[0-9a-fA-F]{7,64}(?::[^\s'\"<>)\]]*)?)")
_HANDLE = re.compile(r"(?<![\w.@/])@[A-Za-z0-9][A-Za-z0-9_-]*(?:\[bot\])?")
_SHA = re.compile(r"(?<![A-Za-z0-9])(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,64}(?![A-Za-z0-9])")
_HASH_TICKET = re.compile(r"(?<![\w&])#\d+\b")
_KEYED_TICKET = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-\d+\b")
_NON_TRACKER_STANDARDS = frozenset({"AES", "CVE", "HTTP", "ISO", "MD", "RFC", "SHA", "TLS", "UTF"})
_HEX = re.compile(r"(?<![0-9A-Fa-f])[0-9a-fA-F]{7,}(?![0-9A-Fa-f])")
_IPV6 = re.compile(
    r"(?<![\w:.%])(?:[0-9A-Fa-f]{0,4}:){2,7}(?:[0-9A-Fa-f]{1,4}|\d{1,3}(?:\.\d{1,3}){3})?(?:%[\w.]+)?(?![\w:])"
)
_IPV4 = re.compile(r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\w]|\.\d)")
_PHONE = re.compile(
    r"(?<![\w+])\+\d{1,3}(?:[\s.-]?(?:\(\d{1,4}\)|\d{1,5})){2,6}(?!\w)"
    r"|(?<![\w.+-])(?:\(\d{3}\)[\s.-]?|\d{3}[\s.-])\d{3}[\s.-]?\d{4}(?![\w]|[.-]\d)"
    r"|(?<![\w.+-])0\d{1,4}[\s.-]\d{3,4}[\s.-]?\d{3,4}(?![\w]|[.-]\d)"
)
_CATEGORIES = frozenset({
    "url", "email", "home-path", "handle", "repo-ref", "private-copy",
    "user-data", "origin-identifier", "commit-sha", "ticket-ref",
})
_SURROGATE = re.compile("[\ud800-\udfff]")
_ESCAPE = re.compile(
    r"\\u\{([0-9A-Fa-f]{1,6})\}|\\u([0-9A-Fa-f]{4})|\\U([0-9A-Fa-f]{8})|\\x([0-9A-Fa-f]{2})"
    r"|&#[xX]([0-9A-Fa-f]{1,6});|&#(\d{1,7});|\\([/\"'])"
)


class GeneralizationError(KnowledgeClaimError):
    """Base error for a lesson that cannot become a general proposal."""


class EligibilityError(GeneralizationError):
    """The origin project or source claim is not trusted, verified and current."""


class PreferenceNotGeneralizableError(EligibilityError):
    """Product, personal or preference knowledge never generalizes across projects."""


class SanitizationError(GeneralizationError):
    """The lesson holds secrets, encoded content, or origin data that survived scrubbing."""


class RevokedLessonError(EligibilityError):
    """A revoked general lesson cannot be republished by an approval given before its revocation."""


class RevocationConflictError(GeneralizationError):
    """The stored row is not an active lesson this module published, or changed while being revoked."""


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


def _unescape(match: re.Match[str]) -> str:
    *hex_codes, decimal, literal = match.groups()
    if literal:
        return literal
    code = int(decimal) if decimal else int(next(c for c in hex_codes if c), 16)
    return chr(code) if code <= 0x10FFFF else match[0]


def _decode_or_none(text: str) -> str | None:
    current = text
    for _ in range(DECODE_ROUNDS):
        decoded = _ESCAPE.sub(_unescape, urllib.parse.unquote(current))
        decoded = decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
        if decoded == current:
            return current
        current = decoded
    return None


def _normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")


def _term_patterns(terms: Iterable[str]) -> tuple[re.Pattern[str], ...]:
    """One pattern per declared term, so every term matches at every start, overlaps included, in text whose
    Markdown links are unwrapped; a shared alternation would stop at the first term that fits, not the longest."""
    normalized = {_normalize(t).strip() for t in terms if t and t.strip()}
    unique = sorted({v for t in normalized for v in (t, _MARKDOWN_LINK.sub(r"\1", t))})
    bodies = (r"\s+".join(map(re.escape, t.split())) for t in unique)
    return tuple(re.compile(rf"(?i)(?<![A-Za-z0-9])(?=(?P<term>{body})(?![A-Za-z0-9]))") for body in bodies)


@dataclass(frozen=True)
class _Forbidden:
    origin: tuple[re.Pattern[str], ...]
    private: tuple[re.Pattern[str], ...]
    user: tuple[re.Pattern[str], ...]
    shas: tuple[str, ...]


def _forbidden(
    record: ProjectRecord, claim: KnowledgeClaim, privacy: OriginPrivacyContext, reviewers: Iterable[str]
) -> _Forbidden:
    origin: list[str] = [record.project_id]
    for binding in record.repos:
        origin += [binding.repo, binding.normalized_repo, binding.owner, binding.name, binding.repo_key]
        origin += [binding.repo_id or "", *binding.linear_project_ids]
        for previous in binding.previous_repos:
            owner, _, name = previous.partition("/")
            origin += [previous, owner, name]
    user: list[str] = [claim.source.actor, *reviewers, *privacy.user_identifiers]
    manifest = privacy.manifest
    if manifest is not None:
        origin += [manifest.project_id, manifest.name or "", manifest.product_source.location]
        origin += list(manifest.tracker.linear_project_ids)
        user += list(manifest.review_owners)
        for entry in manifest.repos:
            owner, _, name = entry.repo.partition("/")
            origin += [entry.repo, owner, name, entry.repo_id or ""]
    scope = claim.scope
    origin += [claim.claim_id, scope.project_id or "", scope.repo_key or "", scope.ticket_id or ""]
    origin += [scope.initiative_id or "", scope.owner_id or "", scope.subsystem or ""]
    origin += [claim.source.ref, claim.source.url or ""]
    origin += [claim.revision.content_hash or ""]
    origin += [item.locator for item in claim.evidence]
    shas = tuple(sha for sha in (claim.revision.git_sha,) if sha)
    return _Forbidden(_term_patterns(origin), _term_patterns(privacy.private_copy), _term_patterns(user), shas)


_Rule = tuple[str, re.Pattern[str], Callable[[re.Match[str]], bool]]


def _always(_match: re.Match[str]) -> bool:
    return True


def _is_ip(match: re.Match[str]) -> bool:
    try:
        ipaddress.ip_address(match[0])
    except ValueError:
        return False
    return any(ch.isalnum() for ch in match[0])


def _rules(forbidden: _Forbidden, *, fold_case: bool) -> list[_Rule]:
    keyed_ticket = re.compile(_KEYED_TICKET.pattern, re.IGNORECASE if fold_case else 0)
    rules: list[_Rule] = [
        ("url", _URL, _always),
        ("email", _EMAIL, _always),
        ("home-path", _HOME_PATH, _always),
        ("handle", _HANDLE, _always),
        ("repo-ref", _REPO_REF, _always),
        ("ticket-ref", _HASH_TICKET, _always),
        ("ticket-ref", keyed_ticket, lambda m: m[1].upper() not in _NON_TRACKER_STANDARDS),
        *(("private-copy", pattern, _always) for pattern in forbidden.private),
        *(("user-data", pattern, _always) for pattern in forbidden.user),
        *(("origin-identifier", pattern, _always) for pattern in forbidden.origin),
        ("user-data", _IPV6, _is_ip),
        ("user-data", _IPV4, _always),
        ("user-data", _PHONE, lambda m: sum(ch.isdigit() for ch in m[0]) >= 7),
        ("commit-sha", _SHA, _always),
        ("commit-sha", _HEX, lambda m: any(sha[:7] in m[0].lower() for sha in forbidden.shas)),
    ]
    return rules


def _matches(text: str, forbidden: _Forbidden, *, fold_case: bool) -> list[tuple[int, int, str]]:
    return [
        (*match.span("term" if "term" in pattern.groupindex else 0), category)
        for category, pattern, applies in _rules(forbidden, fold_case=fold_case)
        for match in pattern.finditer(text)
        if applies(match)
    ]


def _scrub(text: str, forbidden: _Forbidden, applied: set[str], *, placeholder: bool) -> str:
    """Replace each union of overlapping matches whole, so no partial match splits a longer private span."""
    text = _MARKDOWN_LINK.sub(r"\1", _normalize(text))
    merged: list[tuple[int, int, str]] = []
    matches = sorted(_matches(text, forbidden, fold_case=not placeholder), key=lambda m: (m[0], -m[1]))
    for start, end, category in matches:
        applied.add(category)
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]), merged[-1][2])
        else:
            merged.append((start, end, category))
    out, cursor = [], 0
    for start, end, category in merged:
        out += [text[cursor:start], f"[{category}]" if placeholder else ""]
        cursor = end
    return "".join(out) + text[cursor:]


def _leaks(text: str, forbidden: _Forbidden, *, fold_case: bool) -> set[str]:
    return {category for _, _, category in _matches(_normalize(text), forbidden, fold_case=fold_case)}


def _has_secret(text: str) -> bool:
    data = text.encode("utf-8")
    return any(pattern.search(data) for _, pattern in SECRET_PATTERNS)


def _check_content(name: str, value: str, forbidden: _Forbidden, *, fold_case: bool) -> None:
    if _decode_or_none(value) != value:
        raise SanitizationError(f"{name} holds percent or JSON-escaped content")
    if _has_secret(value) or redact(value) != value:
        raise SanitizationError(f"{name} holds secret-like content")
    leaks = _leaks(value, forbidden, fold_case=fold_case)
    if leaks:
        raise SanitizationError(f"{name} still holds {', '.join(sorted(leaks))}")


def _reject_surrogates(name: str, text: str) -> None:
    if _SURROGATE.search(text):
        raise SanitizationError(f"{name} holds an unpaired or escaped surrogate")


def _check_proposal(proposal: GeneralizationProposal, forbidden: _Forbidden) -> None:
    if not isinstance(proposal, GeneralizationProposal):
        raise SanitizationError(f"expected GeneralizationProposal, got {type(proposal).__name__}")
    for name in ("lesson_key", "statement"):
        _reject_surrogates(name, str(getattr(proposal, name)))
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
    _check_proposal(proposal, _Forbidden(_term_patterns(forbidden_terms), (), (), shas))


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise EligibilityError("now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def _bare_key(key: str) -> str:
    key = key.lower()
    while key.startswith(GENERAL_KEY_PREFIX):
        key = key.removeprefix(GENERAL_KEY_PREFIX)
    return key


def _blocked_key(key: str) -> bool:
    """A preference word anywhere in the key blocks it, so no project, repo or general prefix hides it."""
    return any(segment in _BLOCKED_KEY_SEGMENTS for segment in _SEGMENT_BOUNDARY.split(key.lower()))


def _trusted_reviewer(trusted: TrustedSettings, login: str) -> bool:
    """The factory approver boundary: a human login, compared case-insensitively; an app's [bot] login never approves."""
    folded = login.casefold()
    return not folded.endswith("[bot]") and folded in {reviewer.casefold() for reviewer in trusted.reviewers}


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
    key = _scrub(_bare_key(raw), forbidden, applied, placeholder=False)
    key = re.sub(rf"([{re.escape(_KEY_SEPARATORS)}])[{re.escape(_KEY_SEPARATORS)}]+", r"\1", key)
    key = _bare_key(key.strip(_KEY_SEPARATORS)).strip(_KEY_SEPARATORS)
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
    """Assess the key from every segment boundary, so a protected namespace under any prefix still needs review."""
    reasons: set[str] = set(assess_policy_protection(claim))
    bare = _bare_key(lesson_key)
    keys = (lesson_key, bare, *(bare[m.end():] for m in _SEGMENT_BOUNDARY.finditer(bare)))
    for key in keys:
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
        _reject_surrogates(name, raw)
        _reject_surrogates(name, _decode_or_none(raw) or "")
        if _has_secret(raw) or _has_secret(_decode_or_none(raw) or ""):
            raise SanitizationError(f"{name} holds a secret")

    forbidden = _forbidden(record, claim, candidate.privacy, trusted.reviewers)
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


@dataclass(frozen=True)
class GeneralizationApproval:
    """A trusted reviewer's sign-off on one exact proposal digest and the protections it raises."""

    proposal_id: str
    proposal_digest: str
    reviewer: str
    approved_at: datetime
    acknowledged_protections: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.proposal_digest, str) or _DIGEST.fullmatch(self.proposal_digest) is None:
            raise EligibilityError("approval names an invalid proposal_digest")
        if self.proposal_id != f"{PROPOSAL_ID_PREFIX}{self.proposal_digest[:32]}":
            raise EligibilityError("approval proposal_id does not match its digest")
        if not isinstance(self.reviewer, str) or not self.reviewer.strip():
            raise EligibilityError("approval requires a reviewer")
        if not isinstance(self.approved_at, datetime) or self.approved_at.utcoffset() is None:
            raise EligibilityError("approved_at must be a timezone-aware datetime")
        object.__setattr__(self, "approved_at", _utc_now(self.approved_at))
        acknowledged = _strings(self.acknowledged_protections, "acknowledged_protections")
        if any(_PROTECTED_REASON.fullmatch(reason) is None for reason in acknowledged):
            raise EligibilityError("approval acknowledges an unknown protection")
        object.__setattr__(self, "acknowledged_protections", tuple(sorted(set(acknowledged))))


@dataclass(frozen=True)
class PublishedLesson:
    lesson: KnowledgeClaim
    audit_claim: KnowledgeClaim
    human_review_flags: tuple[str, ...]


def _audit_claim(draft: GeneralizationDraft, approval: GeneralizationApproval, lesson_id: str) -> KnowledgeClaim:
    link = draft.origin_link
    digest = link.proposal_digest
    revision = link.source_revision
    record = {
        "version": link.version,
        "lesson_claim_id": lesson_id,
        "reviewer": approval.reviewer,
        "approved_at": approval.approved_at.isoformat(),
        "proposal_id": link.proposal_id,
        "proposal_digest": digest,
        "origin_project_id": link.origin_project_id,
        "origin_repo_key": link.origin_repo_key,
        "source_claim_id": link.source_claim_id,
        "source_claim_key": link.source_claim_key,
        "source_url": link.source_url,
        "source_recorded_at": link.source_recorded_at.isoformat(),
        "source_revision": {
            "version": revision.version,
            "git_sha": revision.git_sha,
            "ref": revision.ref,
            "content_hash": revision.content_hash,
        },
    }
    return KnowledgeClaim(
        claim_id=ClaimId(f"{AUDIT_ID_PREFIX}{digest[:32]}"),
        scope=ClaimScope.for_project(link.origin_project_id),
        claim_key=f"{AUDIT_KEY_PREFIX}{digest[:32]}",
        statement=json.dumps(record, sort_keys=True),
        source=ClaimSource(
            kind="human_decision", actor=approval.reviewer, ref=link.proposal_id, recorded_at=approval.approved_at
        ),
        authority=ClaimAuthority.VERIFIED_FACT,
        revision=revision,
        evidence=(
            *link.source_evidence,
            ClaimEvidence(
                kind="decision_record",
                locator=link.proposal_id,
                summary="general lesson publication approved",
                digest=f"sha256:{digest}",
                observed_at=approval.approved_at,
            ),
        ),
    )


def _lesson_claim(proposal: GeneralizationProposal, approval: GeneralizationApproval) -> KnowledgeClaim:
    content_hash = f"sha256:{proposal.proposal_digest}"
    return KnowledgeClaim(
        claim_id=ClaimId(f"{LESSON_ID_PREFIX}{proposal.proposal_digest[:32]}"),
        scope=ClaimScope.for_global(),
        claim_key=proposal.lesson_key,
        statement=proposal.statement,
        source=ClaimSource(
            kind="human_decision", actor=PUBLISHER_ACTOR, ref=proposal.proposal_id, recorded_at=approval.approved_at
        ),
        authority=ClaimAuthority.VERIFIED_FACT,
        revision=ClaimRevision(version=1, content_hash=content_hash),
        evidence=(
            ClaimEvidence(
                kind="decision_record",
                locator=proposal.proposal_id,
                summary="approved general lesson",
                digest=content_hash,
                observed_at=approval.approved_at,
            ),
        ),
    )


def _published_lesson_row(claim: KnowledgeClaim) -> bool:
    return (
        claim.scope.kind == "global"
        and claim.source.actor == PUBLISHER_ACTOR
        and claim.claim_id.startswith(LESSON_ID_PREFIX)
        and _ID_SUFFIX.fullmatch(claim.claim_id.removeprefix(LESSON_ID_PREFIX)) is not None
    )


def _check_unpublished(
    stored_claims: Iterable[KnowledgeClaim],
    lesson: KnowledgeClaim,
    audit: KnowledgeClaim,
    approval: GeneralizationApproval,
    eval_at: datetime,
) -> None:
    """A global lesson resolves in every scope, so any other unrevoked, unexpired claim on its key, in any
    scope or lifecycle state, would withhold it or be withheld by it; only revoked or expired rows step aside.

    A revoked published lesson on the key steps aside only for an approval given after its revocation time,
    which revocation stores as expires_at; an undated revocation blocks every approval."""
    wanted = {claim.claim_id: claim_fingerprint(claim) for claim in (lesson, audit)}
    keys = {lesson.claim_key, audit.claim_key}
    for stored in stored_claims:
        if stored.claim_id == lesson.claim_id and stored.state is ClaimState.REVOKED:
            raise RevokedLessonError(f"{stored.claim_id} was revoked")
        if (
            stored.claim_key == lesson.claim_key
            and stored.state is ClaimState.REVOKED
            and _published_lesson_row(stored)
            and (stored.expires_at is None or approval.approved_at <= stored.expires_at)
        ):
            raise RevokedLessonError(f"approval predates the revocation of {stored.claim_id}")
        if stored.claim_id in wanted:
            if claim_fingerprint(stored) != wanted[stored.claim_id]:
                raise EligibilityError(f"{stored.claim_id} already holds a different, revoked or edited claim")
        elif (
            stored.claim_key in keys
            and stored.state is not ClaimState.REVOKED
            and not stored.is_expired(eval_at)
        ):
            raise EligibilityError(f"another live claim already holds {stored.claim_key}")


def publish_general_lesson(
    candidate: GeneralizationCandidate,
    approval: GeneralizationApproval,
    *,
    trusted: TrustedSettings,
    store: KnowledgeStore,
    now: datetime | None = None,
) -> PublishedLesson:
    """Re-run every proposal gate, then record the origin-only audit claim and the global lesson.

    The key's revocation and liveness checks and both inserts share one write transaction, so a revocation
    can never commit between the check and the insert; retrying the same approval is idempotent.
    """
    if not isinstance(approval, GeneralizationApproval):
        raise EligibilityError(f"expected GeneralizationApproval, got {type(approval).__name__}")
    if not isinstance(store, KnowledgeStore):
        raise EligibilityError("publishing requires a KnowledgeStore")
    eval_at = _utc_now(now)
    if not isinstance(trusted, TrustedSettings) or not _trusted_reviewer(trusted, approval.reviewer):
        raise EligibilityError("approval reviewer is not trusted")
    if not candidate.source_claim.source.recorded_at <= approval.approved_at <= eval_at:
        raise EligibilityError("approval must fall between the source recording and now")
    draft = propose_generalization(candidate, trusted=trusted, store=store, now=eval_at)
    proposal = draft.proposal
    if (approval.proposal_id, approval.proposal_digest) != (proposal.proposal_id, proposal.proposal_digest):
        raise EligibilityError("approval does not cover the current proposal")
    if set(approval.acknowledged_protections) != set(proposal.protected_reasons):
        raise EligibilityError("approval must acknowledge exactly the proposal's protected reasons")

    lesson = _lesson_claim(proposal, approval)
    audit = _audit_claim(draft, approval, lesson.claim_id)
    with closing(_open_rw(store)) as conn, _immediate_transaction(conn):
        if schema_version(conn) != LATEST_VERSION:
            raise KnowledgeMigrationError("knowledge store schema does not match")
        rows = conn.execute(f"SELECT {_SELECT_CLAIM_COLUMNS} FROM knowledge_claims").fetchall()
        stored = [_tuple_to_claim(row) for row in rows]
        _check_unpublished(stored, lesson, audit, approval, eval_at)
        present = {claim.claim_id for claim in stored}
        for claim in (audit, lesson):
            if claim.claim_id not in present:
                conn.execute(_INSERT_CLAIM_SQL, _claim_columns(claim))
    return PublishedLesson(lesson=lesson, audit_claim=audit, human_review_flags=proposal.protected_reasons)


@dataclass(frozen=True)
class OriginAuditRecord:
    link: OriginAuditLink
    lesson_claim_id: ClaimId
    audit_claim_id: ClaimId
    reviewer: str
    approved_at: datetime


def _parse_iso_utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _parse_audit_record(
    audit: KnowledgeClaim,
    lesson_claim_id: str,
    suffix: str,
    resolved_project_id: ProjectId,
) -> OriginAuditRecord | None:
    if (
        audit.scope.kind != "project"
        or audit.scope.project_id != resolved_project_id
        or audit.scope.repo_key is not None
        or audit.source.kind != "human_decision"
        or audit.claim_key != f"{AUDIT_KEY_PREFIX}{suffix}"
        or len(audit.evidence) < 2
        or audit.evidence[-1].kind != "decision_record"
    ):
        return None
    try:
        record = json.loads(audit.statement)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict) or "origin_repo_key" not in record or "source_url" not in record:
        return None
    version = record.get("version")
    digest = record.get("proposal_digest")
    proposal_id = f"{PROPOSAL_ID_PREFIX}{suffix}"
    decision = audit.evidence[-1]
    expected_revision = {
        "version": audit.revision.version,
        "git_sha": audit.revision.git_sha,
        "ref": audit.revision.ref,
        "content_hash": audit.revision.content_hash,
    }
    if (
        type(version) is not int
        or version != GENERALIZATION_VERSION
        or not isinstance(digest, str)
        or _DIGEST.fullmatch(digest) is None
        or digest[:32] != suffix
        or record.get("proposal_id") != proposal_id
        or record.get("lesson_claim_id") != lesson_claim_id
        or record.get("origin_project_id") != resolved_project_id
        or record.get("source_revision") != expected_revision
        or decision.locator != proposal_id
        or decision.digest != f"sha256:{digest}"
    ):
        return None
    reviewer = _non_empty_str(record.get("reviewer"))
    source_claim_id = _non_empty_str(record.get("source_claim_id"))
    source_claim_key = _non_empty_str(record.get("source_claim_key"))
    approved_at = _parse_iso_utc(record.get("approved_at"))
    source_recorded_at = _parse_iso_utc(record.get("source_recorded_at"))
    if (
        reviewer is None
        or reviewer != audit.source.actor
        or source_claim_id is None
        or source_claim_key is None
        or approved_at is None
        or approved_at != audit.source.recorded_at
        or decision.observed_at != approved_at
        or source_recorded_at is None
    ):
        return None
    raw_repo_key = record.get("origin_repo_key")
    if raw_repo_key is not None and _non_empty_str(raw_repo_key) is None:
        return None
    raw_source_url = record.get("source_url")
    if raw_source_url is not None and _non_empty_str(raw_source_url) is None:
        return None
    link = OriginAuditLink(
        version=version,
        proposal_id=proposal_id,
        proposal_digest=digest,
        origin_project_id=resolved_project_id,
        origin_repo_key=RepoKey(raw_repo_key) if raw_repo_key is not None else None,
        source_claim_id=ClaimId(source_claim_id),
        source_claim_key=source_claim_key,
        source_revision=audit.revision,
        source_evidence=audit.evidence[:-1],
        source_url=raw_source_url,
        source_recorded_at=source_recorded_at,
    )
    return OriginAuditRecord(
        link=link,
        lesson_claim_id=ClaimId(lesson_claim_id),
        audit_claim_id=audit.claim_id,
        reviewer=reviewer,
        approved_at=approved_at,
    )


def lookup_origin_link(
    lesson_claim_id: str,
    *,
    query: ClaimResolutionQuery,
    trusted: TrustedSettings,
    store: KnowledgeStore,
    now: datetime | None = None,
) -> OriginAuditRecord | None:
    """Return a published lesson's origin audit record for the origin project only, else None."""
    if not isinstance(query, ClaimResolutionQuery):
        raise EligibilityError(f"expected ClaimResolutionQuery, got {type(query).__name__}")
    if not isinstance(trusted, TrustedSettings):
        raise EligibilityError("origin audit lookup requires trusted settings")
    if not isinstance(store, KnowledgeStore):
        raise EligibilityError("origin audit lookup requires a KnowledgeStore")
    eval_at = _utc_now(now)
    result = store.read(replace(query, include_global=False), registry=trusted.registry, now=eval_at)
    if not isinstance(lesson_claim_id, str) or not lesson_claim_id.startswith(LESSON_ID_PREFIX):
        return None
    suffix = lesson_claim_id.removeprefix(LESSON_ID_PREFIX)
    if _ID_SUFFIX.fullmatch(suffix) is None:
        return None
    audit_id = f"{AUDIT_ID_PREFIX}{suffix}"
    audit = next((claim for claim in result.active if claim.claim_id == audit_id), None)
    if audit is None:
        return None
    return _parse_audit_record(audit, lesson_claim_id, suffix, result.project_id)


@dataclass(frozen=True)
class RevocationRequest:
    """A trusted reviewer's request to withdraw one published general lesson from every future retrieval."""

    lesson_claim_id: str
    proposal_digest: str
    reviewer: str
    requested_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.proposal_digest, str) or _DIGEST.fullmatch(self.proposal_digest) is None:
            raise EligibilityError("revocation names an invalid proposal_digest")
        if self.lesson_claim_id != f"{LESSON_ID_PREFIX}{self.proposal_digest[:32]}":
            raise EligibilityError("revocation lesson_claim_id does not match its digest")
        if not isinstance(self.reviewer, str) or not self.reviewer.strip():
            raise EligibilityError("revocation requires a reviewer")
        if not isinstance(self.requested_at, datetime) or self.requested_at.utcoffset() is None:
            raise EligibilityError("requested_at must be a timezone-aware datetime")
        object.__setattr__(self, "requested_at", _utc_now(self.requested_at))


@dataclass(frozen=True)
class RevocationResult:
    lesson_claim_id: ClaimId
    previous_fingerprint: str
    revoked_fingerprint: str
    revoked_at: datetime


def _check_revocable(claim: KnowledgeClaim | None, request: RevocationRequest) -> KnowledgeClaim:
    if (
        claim is None
        or not _published_lesson_row(claim)
        or not claim.claim_key.startswith(GENERAL_KEY_PREFIX)
        or claim.source.ref != f"{PROPOSAL_ID_PREFIX}{request.proposal_digest[:32]}"
        or claim.revision.content_hash != f"sha256:{request.proposal_digest}"
        or claim.expires_at is not None
        or claim.state is not ClaimState.ACTIVE
    ):
        raise RevocationConflictError(f"{request.lesson_claim_id} is not an active published general lesson")
    if request.requested_at <= claim.source.recorded_at:
        raise EligibilityError("revocation must come after the approval it revokes")
    return claim


def revoke_general_lesson(
    request: RevocationRequest,
    *,
    trusted: TrustedSettings,
    store: KnowledgeStore,
    now: datetime | None = None,
) -> RevocationResult:
    """Revoke one published lesson by compare-and-swap under the store's write lock; the origin audit claim stays."""
    if not isinstance(request, RevocationRequest):
        raise EligibilityError(f"expected RevocationRequest, got {type(request).__name__}")
    if not isinstance(store, KnowledgeStore):
        raise EligibilityError("revoking requires a KnowledgeStore")
    eval_at = _utc_now(now)
    if not isinstance(trusted, TrustedSettings) or not _trusted_reviewer(trusted, request.reviewer):
        raise EligibilityError("revocation reviewer is not trusted")
    if request.requested_at > eval_at:
        raise EligibilityError("revocation cannot be dated in the future")
    try:
        with closing(_open_rw(store)) as conn, _immediate_transaction(conn):
            if schema_version(conn) != LATEST_VERSION:
                raise KnowledgeMigrationError("knowledge store schema does not match")
            row = conn.execute(
                f"SELECT {_SELECT_CLAIM_COLUMNS} FROM knowledge_claims WHERE claim_id = ?",
                (request.lesson_claim_id,),
            ).fetchone()
            claim = _check_revocable(_tuple_to_claim(row) if row is not None else None, request)
            previous = claim_fingerprint(claim)
            columns = _claim_columns(replace(claim, state=ClaimState.REVOKED, expires_at=request.requested_at))
            cursor = conn.execute(
                "UPDATE knowledge_claims SET state = ?, expires_at = ?, fingerprint = ? "
                "WHERE claim_id = ? AND fingerprint = ? AND state = 'active'",
                (columns["state"], columns["expires_at"], columns["fingerprint"], claim.claim_id, previous),
            )
            if cursor.rowcount != 1:
                raise RevocationConflictError(f"{claim.claim_id} changed during revocation")
    except sqlite3.IntegrityError as exc:
        raise RevocationConflictError(f"{request.lesson_claim_id} could not be revoked") from exc
    return RevocationResult(
        lesson_claim_id=claim.claim_id,
        previous_fingerprint=previous,
        revoked_fingerprint=columns["fingerprint"],
        revoked_at=request.requested_at,
    )
