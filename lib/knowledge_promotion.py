"""Propose project lessons from repeated, proven ticket observations; nothing binds until a human accepts it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum

from lib.handoff import matching_head
from lib.knowledge_claims import (
    AuthorityViolationError,
    ClaimAuthority,
    ClaimEvidence,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    KnowledgeClaim,
    KnowledgeClaimError,
    _normalize_statement,
    claim_id,
    supersede_claim,
)
from lib.project_identity import ProjectId, RepoKey

MIN_TICKETS = 2
_AUTHORIZING_SOURCES = frozenset({"human_decision"})


class PromotionError(KnowledgeClaimError):
    pass


class LocalReason(str, Enum):
    UNSCOPED = "unscoped"
    INFERRED = "inferred"
    UNPROVEN = "unproven"
    INACTIVE = "inactive"
    STALE_CONTRACT = "stale-contract"
    ISOLATED = "isolated"
    CONFLICTING = "conflicting"


class ProposalStatus(str, Enum):
    PROPOSED = "proposed"
    INVALIDATED = "invalidated"


@dataclass(frozen=True)
class Sighting:
    """One ticket's observation of a behavior, its proof, and the contract digests it depended on."""

    lesson_key: str
    observation: KnowledgeClaim
    proof: KnowledgeClaim | None
    contracts: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class LessonProposal:
    proposal_id: str
    project_id: ProjectId
    repo_key: RepoKey | None
    lesson_key: str
    statement: str
    ticket_ids: tuple[str, ...]
    evidence: tuple[ClaimEvidence, ...]
    contracts: tuple[tuple[str, str], ...]
    status: ProposalStatus = ProposalStatus.PROPOSED


@dataclass(frozen=True)
class PromotionResult:
    proposals: tuple[LessonProposal, ...]
    local: tuple[tuple[Sighting, LocalReason], ...]


def _in_force(claim: KnowledgeClaim, now: datetime) -> bool:
    return claim.state is ClaimState.ACTIVE and not claim.is_expired(now)


def _local_reason(sighting: Sighting, contracts: Mapping[str, str], now: datetime) -> LocalReason | None:
    observation, proof = sighting.observation, sighting.proof
    if observation.scope.kind != "ticket":
        return LocalReason.UNSCOPED
    if observation.authority is ClaimAuthority.INFERRED_PREFERENCE:
        return LocalReason.INFERRED
    if (
        proof is None
        or proof.authority is not ClaimAuthority.VERIFIED_FACT
        or proof.scope != observation.scope
        or observation.revision.git_sha is None
        or matching_head(proof.revision.git_sha or "", observation.revision.git_sha) is None
    ):
        return LocalReason.UNPROVEN
    if not (_in_force(observation, now) and _in_force(proof, now)):
        return LocalReason.INACTIVE
    if any(contracts.get(name) != digest for name, digest in sighting.contracts):
        return LocalReason.STALE_CONTRACT
    return None


def _proposal_id(
    project: ProjectId, lesson_key: str, behavior: str, contracts: tuple[tuple[str, str], ...]
) -> str:
    identity = json.dumps([project, lesson_key, behavior, [list(pair) for pair in contracts]])
    return f"lesson-{hashlib.sha256(identity.encode()).hexdigest()[:32]}"


def _evidence(sighting: Sighting) -> ClaimEvidence:
    observation, proof = sighting.observation, sighting.proof
    assert proof is not None
    return ClaimEvidence(
        "pr_comment",
        observation.source.url or observation.source.ref,
        f"Ticket {observation.scope.ticket_id}: {observation.claim_id} proven by {proof.claim_id} "
        f"at {proof.revision.git_sha}",
        observed_at=observation.source.recorded_at,
    )


def _tickets(group: list[Sighting]) -> set[tuple[RepoKey | None, str | None]]:
    return {(s.observation.scope.repo_key, s.observation.scope.ticket_id) for s in group}


def propose(
    sightings: Iterable[Sighting], *, contracts: Mapping[str, str], now: datetime | None = None
) -> PromotionResult:
    """Group proven, in-force sightings by project, lesson and behavior; only a behavior that several tickets
    agree on becomes a candidate, and a lesson with more than one recurring behavior stays local."""
    now = now or datetime.now(timezone.utc)
    local: list[tuple[Sighting, LocalReason]] = []
    lessons: dict[tuple[ProjectId, str], dict[str, list[Sighting]]] = {}
    for sighting in sightings:
        reason = _local_reason(sighting, contracts, now)
        if reason is not None:
            local.append((sighting, reason))
            continue
        scope = sighting.observation.scope
        assert scope.project_id is not None
        behaviors = lessons.setdefault((scope.project_id, sighting.lesson_key), {})
        behaviors.setdefault(_normalize_statement(sighting.observation.statement), []).append(sighting)

    proposals = []
    for (project, lesson_key), behaviors in sorted(lessons.items()):
        recurring = {b: g for b, g in behaviors.items() if len(_tickets(g)) >= MIN_TICKETS}
        for behavior, group in behaviors.items():
            if behavior not in recurring:
                local.extend((sighting, LocalReason.ISOLATED) for sighting in group)
        if len(recurring) > 1:
            local.extend((s, LocalReason.CONFLICTING) for g in recurring.values() for s in g)
        if len(recurring) != 1:
            continue
        [(behavior, group)] = recurring.items()
        tickets = _tickets(group)
        group.sort(key=lambda s: (s.observation.source.recorded_at, s.observation.claim_id))
        repo_keys = {repo_key for repo_key, _ in tickets}
        depends = tuple(sorted({pair for s in group for pair in s.contracts}))
        proposals.append(
            LessonProposal(
                proposal_id=_proposal_id(project, lesson_key, behavior, depends),
                project_id=project,
                repo_key=repo_keys.pop() if len(repo_keys) == 1 else None,
                lesson_key=lesson_key,
                statement=group[0].observation.statement,
                ticket_ids=tuple(sorted({str(ticket) for _, ticket in tickets})),
                evidence=tuple(_evidence(s) for s in group),
                contracts=depends,
            )
        )
    return PromotionResult(tuple(proposals), tuple(local))


def invalidate(proposals: Iterable[LessonProposal], *, contracts: Mapping[str, str]) -> tuple[LessonProposal, ...]:
    return tuple(
        replace(proposal, status=ProposalStatus.INVALIDATED)
        if any(contracts.get(name) != digest for name, digest in proposal.contracts)
        else proposal
        for proposal in proposals
    )


def _require_authorized(authorization: ClaimSource) -> None:
    if authorization.kind not in _AUTHORIZING_SOURCES:
        raise AuthorityViolationError(f"source kind {authorization.kind!r} cannot authorize project memory")


def accept(proposal: LessonProposal, authorization: ClaimSource) -> KnowledgeClaim:
    """Turn a reviewed proposal into a project claim; only a human decision can make it binding."""
    _require_authorized(authorization)
    if proposal.status is not ProposalStatus.PROPOSED:
        raise PromotionError(f"proposal {proposal.proposal_id!r} is {proposal.status.value}")
    return KnowledgeClaim(
        claim_id=claim_id(proposal.proposal_id),
        scope=ClaimScope.for_project(proposal.project_id, repo_key=proposal.repo_key),
        claim_key=proposal.lesson_key,
        statement=proposal.statement,
        source=authorization,
        authority=ClaimAuthority.VERIFIED_FACT,
        revision=ClaimRevision(version=1),
        evidence=proposal.evidence,
    )


def correct(
    existing: KnowledgeClaim,
    statement: str,
    authorization: ClaimSource,
    *,
    claim_id_value: str,
) -> tuple[KnowledgeClaim, KnowledgeClaim]:
    """Supersede existing with an authorized correction; returns (superseded existing, correction)."""
    _require_authorized(authorization)
    authority = existing.authority
    if authority.rank < ClaimAuthority.VERIFIED_FACT.rank:
        authority = ClaimAuthority.VERIFIED_FACT
    correction = KnowledgeClaim(
        claim_id=claim_id(claim_id_value),
        scope=existing.scope,
        claim_key=existing.claim_key,
        statement=statement,
        source=authorization,
        authority=authority,
        revision=replace(existing.revision, version=existing.revision.version + 1),
        evidence=(
            ClaimEvidence(
                "decision_record",
                authorization.url or authorization.ref,
                f"Correction of {existing.claim_id}",
                observed_at=authorization.recorded_at,
            ),
        ),
    )
    return supersede_claim(existing, correction)
