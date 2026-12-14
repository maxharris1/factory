"""Propose project lessons from repeated, proven ticket observations; nothing binds until a human accepts it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import Enum

from lib.knowledge_claims import (
    AuthorityViolationError,
    ClaimAuthority,
    ClaimEvidence,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    KnowledgeClaim,
    KnowledgeClaimError,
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
    STALE_CONTRACT = "stale-contract"
    ISOLATED = "isolated"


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


def _local_reason(sighting: Sighting, contracts: Mapping[str, str]) -> LocalReason | None:
    observation, proof = sighting.observation, sighting.proof
    if observation.scope.kind != "ticket":
        return LocalReason.UNSCOPED
    if observation.authority is ClaimAuthority.INFERRED_PREFERENCE:
        return LocalReason.INFERRED
    if (
        proof is None
        or proof.authority is not ClaimAuthority.VERIFIED_FACT
        or proof.scope != observation.scope
        or proof.revision.git_sha is None
    ):
        return LocalReason.UNPROVEN
    if any(contracts.get(name) != digest for name, digest in sighting.contracts):
        return LocalReason.STALE_CONTRACT
    return None


def _proposal_id(project: ProjectId, lesson_key: str, contracts: tuple[tuple[str, str], ...]) -> str:
    identity = json.dumps([project, lesson_key, [list(pair) for pair in contracts]])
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


def propose(sightings: Iterable[Sighting], *, contracts: Mapping[str, str]) -> PromotionResult:
    """Group proven sightings by project and lesson; only a behavior seen in several tickets becomes a candidate."""
    local: list[tuple[Sighting, LocalReason]] = []
    groups: dict[tuple[ProjectId, str], list[Sighting]] = {}
    for sighting in sightings:
        reason = _local_reason(sighting, contracts)
        if reason is not None:
            local.append((sighting, reason))
            continue
        scope = sighting.observation.scope
        assert scope.project_id is not None
        groups.setdefault((scope.project_id, sighting.lesson_key), []).append(sighting)

    proposals = []
    for (project, lesson_key), group in sorted(groups.items()):
        tickets = {(s.observation.scope.repo_key, s.observation.scope.ticket_id) for s in group}
        if len(tickets) < MIN_TICKETS:
            local.extend((sighting, LocalReason.ISOLATED) for sighting in group)
            continue
        group.sort(key=lambda s: (s.observation.source.recorded_at, s.observation.claim_id))
        repo_keys = {repo_key for repo_key, _ in tickets}
        depends = tuple(sorted({pair for s in group for pair in s.contracts}))
        proposals.append(
            LessonProposal(
                proposal_id=_proposal_id(project, lesson_key, depends),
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
