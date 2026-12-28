from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimId,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    DuplicateClaimError,
    EvidenceKind,
    KnowledgeClaim,
    KnowledgeClaimError,
    WithheldReason,
    claim_id,
)
from lib.knowledge_store import KnowledgeStore, claim_fingerprint
from lib.markdown_fences import non_fenced_lines
from lib.project_identity import ProjectId, ProjectIdentityError, normalize_repo
from lib.project_manifest import MANIFEST_VERSION, ProjectManifest, TrustedSettings, recheck_manifest
from lib.redact import redact
from lib.secret_scan import PATTERNS as SECRET_PATTERNS
from lib.ticket_check_git import resolve_trusted_revision

SEED_VERSION = 1
_SECTIONS = ("vision", "users", "exclusions", "proof journeys", "open decisions")


class SeedError(ValueError):
    def __init__(self, findings: tuple[str, ...]):
        self.findings = findings
        super().__init__("\n".join(findings))


class SeedConflictError(SeedError):
    pass


@dataclass(frozen=True)
class SourceRevision:
    repo: str
    ref: str
    git_sha: str


@dataclass(frozen=True)
class OnboardingApproval:
    approver: str
    approved_at: datetime
    record_sha256: str


@dataclass(frozen=True)
class OnboardingRecord:
    version: int
    manifest: ProjectManifest
    record_text: str
    source_revisions: tuple[SourceRevision, ...]


@dataclass(frozen=True)
class SeedPlan:
    project_id: ProjectId
    record_digest: str
    approved: tuple[KnowledgeClaim, ...]
    provisional: tuple[KnowledgeClaim, ...]


@dataclass(frozen=True)
class SeedResult:
    project_id: ProjectId
    recorded: tuple[ClaimId, ...]
    skipped: tuple[ClaimId, ...]


def source_revision_from_checkout(checkout: Path, repo: str, ref: str) -> SourceRevision:
    return SourceRevision(repo, ref, resolve_trusted_revision(checkout, ref))


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def onboarding_digest(record: OnboardingRecord) -> str:
    manifest = record.manifest
    return _digest({
        "version": record.version,
        "project_id": manifest.project_id,
        "trusted_ref": manifest.trusted_ref,
        "journeys": manifest.verification.journeys,
        "record_text": record.record_text,
        "source_revisions": [asdict(rev) for rev in record.source_revisions],
    })


@dataclass(frozen=True)
class _Entry:
    section: str
    behavior: bool
    statement: str


def _sensitive(text: str) -> bool:
    if not isinstance(text, str) or not text.strip():
        return True
    encoded = text.encode()
    return any(pattern.search(encoded) for _, pattern in SECRET_PATTERNS) or redact(text) != text


def _discovery(text: str, findings: list[str]) -> list[_Entry]:
    section = None
    entries = []
    for line in non_fenced_lines(text):
        heading = re.fullmatch(r"#{1,6}\s+(.+?)(?:\s+#+)?", line.strip())
        label, colon, inline = (heading[1] if heading else line).partition(":")
        name = label.strip().lower()
        if name in _SECTIONS and (heading or colon):
            section = name
            line = inline
        elif heading:
            section = None
        if not section or not line.strip():
            continue
        line = re.sub(r"^[-*+](?:\s+|$)", "", line.strip())
        tag, colon, body = line.partition(":")
        tag = tag.strip().lower()
        if colon and tag in ("intent", "behavior"):
            statement = body.strip()
        elif section == "open decisions":
            statement = line
        else:
            findings.append(f"{section} entry needs intent: or behavior:")
            continue
        if not statement:
            findings.append(f"empty entry in {section}")
            continue
        if _sensitive(statement):
            findings.append(f"secret or sensitive text in {section}")
        entries.append(_Entry(section, bool(colon) and tag == "behavior", statement))
    for name in _SECTIONS:
        if not any(entry.section == name for entry in entries):
            findings.append(f"missing or empty section: {name}")
    return entries


def _check_revisions(record: OnboardingRecord, trusted: TrustedSettings, findings: list[str]) -> None:
    manifest = record.manifest
    if not record.source_revisions:
        findings.append("missing source revision")
    elif record.source_revisions[0].ref != manifest.trusted_ref:
        findings.append("primary source ref differs from manifest")
    for i, rev in enumerate(record.source_revisions):
        try:
            binding = trusted.registry.resolve_binding(rev.repo)
        except ProjectIdentityError:
            findings.append(f"source {i}: unregistered repository")
        else:
            if binding.project_id != manifest.project_id or binding.trusted_ref != rev.ref:
                findings.append(f"source {i}: project or trusted ref mismatch")
        if _sensitive(rev.repo) or _sensitive(rev.ref):
            findings.append(f"source {i}: sensitive repository or ref")
        if not isinstance(rev.git_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", rev.git_sha):
            findings.append(f"source {i}: invalid commit SHA")


def _check(
    record: OnboardingRecord, approval: OnboardingApproval, trusted: TrustedSettings,
) -> tuple[list[_Entry], tuple[str, ...]]:
    manifest = record.manifest
    findings = []
    if type(record.version) is not int or record.version != SEED_VERSION:
        findings.append("unsupported onboarding version")
    if type(manifest.version) is not int or manifest.version != MANIFEST_VERSION:
        findings.append("unsupported manifest version")
    try:
        findings.extend(f"{f.field}: {f.code}" for f in recheck_manifest(manifest, trusted))
        trusted.registry.require_project(manifest.project_id)
    except ProjectIdentityError:
        findings.append("invalid manifest repository or unregistered project")
    if any(_sensitive(value) for value in (manifest.project_id, *manifest.verification.journeys)):
        findings.append("sensitive project or journey identifier")
    _check_revisions(record, trusted, findings)
    entries = _discovery(record.record_text, findings)
    reviewers = {login.lower() for login in trusted.reviewers}
    if _sensitive(approval.approver) or approval.approver.lower() not in reviewers:
        findings.append("untrusted approver")
    if not isinstance(approval.approved_at, datetime) or approval.approved_at.utcoffset() != timedelta(0):
        findings.append("approval time must be UTC")
    if approval.record_sha256 != onboarding_digest(record):
        findings.append("approval digest mismatch")
    return entries, tuple(findings)


def validate(record: OnboardingRecord, approval: OnboardingApproval, trusted: TrustedSettings) -> tuple[str, ...]:
    return _check(record, approval, trusted)[1]


def plan_seed(record: OnboardingRecord, approval: OnboardingApproval, trusted: TrustedSettings) -> SeedPlan:
    entries, findings = _check(record, approval, trusted)
    if findings:
        raise SeedError(findings)

    pid = record.manifest.project_id
    primary = record.source_revisions[0]
    digest = approval.record_sha256
    reference = f"onboarding:{digest}"
    revision = ClaimRevision(1, primary.git_sha, record.manifest.trusted_ref, "sha256:" + digest)
    scope = ClaimScope.for_project(pid)
    approved: list[KnowledgeClaim] = []
    provisional: list[KnowledgeClaim] = []

    def add(
        key: str, statement: str, locator: str, authority: ClaimAuthority = ClaimAuthority.VERIFIED_FACT,
        evidence: EvidenceKind = "document_section",
    ) -> None:
        key = "onboarding." + key
        cid = _digest((SEED_VERSION, pid, key, statement, primary.git_sha))[:32]
        observed = authority == ClaimAuthority.CODE_OBSERVATION
        source = ClaimSource(
            "code_observation" if observed else "human_decision",
            approval.approver, reference, approval.approved_at,
        )
        if evidence != "commit":
            locator = f"{reference}#{locator.replace(' ', '-')}"
        claim = KnowledgeClaim(
            claim_id("seed:" + cid), scope, key, statement, source, authority, revision,
            (ClaimEvidence(evidence, locator, key),),
        )
        (provisional if observed else approved).append(claim)

    try:
        for entry in entries:
            text = entry.statement
            suffix = sha256(text.encode()).hexdigest()[:12]
            section = entry.section.replace(" ", "_")
            if entry.behavior:
                add(f"provisional.{section}.{suffix}", text, entry.section, ClaimAuthority.CODE_OBSERVATION)
            elif entry.section == "open decisions":
                add(f"question.{suffix}", text, entry.section, evidence="decision_record")
            elif entry.section == "proof journeys":
                add(f"journey.intent.{suffix}", text, entry.section)
            else:
                add(f"constraint.{section}.{suffix}", text, entry.section, ClaimAuthority.APPROVED_INTENT)
        for journey in record.manifest.verification.journeys:
            add(f"journey.{journey}", f"Verification journey: {journey}", "verification.journeys")
        for rev in record.source_revisions:
            repo = normalize_repo(rev.repo)
            add(
                f"source_revision.{repo.replace('/', '.')}", f"{repo} {rev.ref} at {rev.git_sha}",
                f"{repo}@{rev.git_sha}", evidence="commit",
            )
    except KnowledgeClaimError:
        raise SeedError(("invalid onboarding claim",)) from None
    return SeedPlan(pid, digest, tuple(approved), tuple(provisional))


def _existing_claims(
    store: KnowledgeStore, pid: ProjectId, trusted: TrustedSettings,
) -> tuple[dict[ClaimId, KnowledgeClaim], dict[str, set[str]], set[str]]:
    existing: dict[ClaimId, KnowledgeClaim] = {}
    active_by_key: dict[str, set[str]] = {}
    unresolved: set[str] = set()
    project = trusted.registry.require_project(pid)
    for repo in (None, *(binding.repo for binding in project.repos)):
        query = ClaimResolutionQuery(project_id=pid, requester_repo=repo, include_global=False)
        result = store.read(query, registry=trusted.registry)
        top_rank: dict[str, int] = {}
        for claim in result.active:
            existing[claim.claim_id] = claim
            active_by_key.setdefault(claim.claim_key, set()).add(claim.statement)
            top_rank[claim.claim_key] = max(top_rank.get(claim.claim_key, 0), claim.authority.rank)
        for item in result.withheld:
            if item.reason is WithheldReason.FOREIGN:
                continue
            claim = item.claim
            existing[claim.claim_id] = claim
            # Only a stronger active claim in this scope can outweigh a challenge.
            if item.reason is WithheldReason.CONFLICTING and claim.authority.rank >= top_rank.get(claim.claim_key, 0):
                unresolved.add(claim.claim_key)
    return existing, active_by_key, unresolved


def seed_project(
    store: KnowledgeStore, record: OnboardingRecord, approval: OnboardingApproval, trusted: TrustedSettings,
) -> SeedResult:
    plan = plan_seed(record, approval, trusted)
    claims = plan.approved + plan.provisional
    existing, active_by_key, unresolved = _existing_claims(store, plan.project_id, trusted)
    conflicts = tuple(
        f"active claim conflicts: {claim.claim_key}"
        for claim in claims
        if claim.claim_id not in existing
        and (
            claim.claim_key in unresolved
            or any(statement != claim.statement for statement in active_by_key.get(claim.claim_key, ()))
        )
    )
    if conflicts:
        raise SeedConflictError(conflicts)

    # store.record commits claim by claim, so refuse a changed claim before the first write.
    pending: list[KnowledgeClaim] = []
    skipped: list[ClaimId] = []
    for claim in claims:
        prior = existing.get(claim.claim_id)
        if prior is None:
            pending.append(claim)
            continue
        original = replace(prior, state=ClaimState.ACTIVE, superseded_by=None)
        if claim_fingerprint(original) != claim_fingerprint(claim):
            raise DuplicateClaimError(
                f"claim_id {claim.claim_id!r} already exists with a different fingerprint"
            )
        skipped.append(claim.claim_id)

    recorded: list[ClaimId] = []
    for claim in pending:
        (recorded if store.record(claim) else skipped).append(claim.claim_id)
    return SeedResult(plan.project_id, tuple(recorded), tuple(skipped))
