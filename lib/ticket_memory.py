import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast

from lib.handoff import matching_head
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimResolutionQuery,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    KnowledgeClaim,
    SourceKind,
    claim_id,
)
from lib.knowledge_store import KnowledgeStore
from lib.project_identity import ProjectId, ProjectIdentityRegistry, RepoKey

MAX_NOTES = 20
Kind = Literal["decision", "observation", "failed-approach", "next-check", "proof"]
_SOURCES: dict[Kind, tuple[SourceKind, ClaimAuthority]] = {
    "decision": ("agent_inference", ClaimAuthority.INFERRED_PREFERENCE),
    "observation": ("code_observation", ClaimAuthority.CODE_OBSERVATION),
    "failed-approach": ("code_observation", ClaimAuthority.CODE_OBSERVATION),
    "next-check": ("agent_inference", ClaimAuthority.INFERRED_PREFERENCE),
    "proof": ("test_proof", ClaimAuthority.VERIFIED_FACT),
}
_ENTRY_KEY = re.compile(r"ticket-memory\.[0-9a-f]{16}\.(?P<position>\d{3})\.(?P<kind>[a-z-]+)")


@dataclass(frozen=True)
class AcceptedHandoff:
    comment_id: str
    author: str
    url: str
    accepted_at: datetime
    head: str | None


@dataclass(frozen=True)
class Note:
    kind: Kind
    text: str


@dataclass(frozen=True)
class Entry:
    kind: Kind
    text: str
    head: str | None
    author: str
    url: str | None
    accepted_at: datetime
    comment_id: str
    position: int
    stale: bool


@dataclass(frozen=True)
class TicketMemory:
    project_id: ProjectId
    repo_key: RepoKey
    ticket_id: str
    head: str | None
    entries: tuple[Entry, ...]


def claims_from_handoff(
    registry: ProjectIdentityRegistry,
    repo: str,
    ticket_id: str,
    handoff: AcceptedHandoff,
    notes: Sequence[Note],
) -> tuple[KnowledgeClaim, ...]:
    binding = registry.resolve_binding(repo)
    scope = ClaimScope.for_ticket(binding.project_id, ticket_id, repo_key=binding.repo_key)
    if len(notes) > MAX_NOTES:
        raise ValueError(f"a handoff accepts at most {MAX_NOTES} notes")
    revision = ClaimRevision(version=1, git_sha=handoff.head)
    claims = []
    for position, note in enumerate(notes):
        if note.kind == "proof" and handoff.head is None:
            raise ValueError("proof requires a handoff head")
        source_kind, authority = _SOURCES[note.kind]
        source = ClaimSource(source_kind, handoff.author, handoff.comment_id, handoff.accepted_at, handoff.url)
        identity = (binding.project_id, binding.repo_key, ticket_id, source.ref, position)
        digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        claims.append(
            KnowledgeClaim(
                claim_id=claim_id(f"tm-{digest[:32]}"),
                scope=scope,
                claim_key=f"ticket-memory.{digest[:16]}.{position:03d}.{note.kind}",
                statement=note.text,
                source=source,
                authority=authority,
                revision=revision,
                evidence=(ClaimEvidence("pr_comment", handoff.url, f"Accepted handoff {note.kind}"),),
            )
        )
    return tuple(claims)


def record(store: KnowledgeStore, claims: Iterable[KnowledgeClaim]) -> int:
    return sum(store.record(claim) for claim in claims)


def recall(
    store: KnowledgeStore,
    registry: ProjectIdentityRegistry,
    repo: str,
    ticket_id: str,
    *,
    head: str | None,
) -> TicketMemory:
    query = ClaimResolutionQuery(requester_repo=repo, ticket_id=ticket_id, include_global=False)
    result = store.read(query, registry=registry)
    assert result.repo_key is not None
    entries = []
    for claim in result.active:
        if claim.scope.kind != "ticket" or claim.scope.repo_key != result.repo_key:
            continue
        match = _ENTRY_KEY.fullmatch(claim.claim_key)
        if not match or match["kind"] not in _SOURCES:
            continue
        kind = cast(Kind, match["kind"])
        observed = claim.revision.git_sha
        entries.append(
            Entry(
                kind=kind,
                text=claim.statement,
                head=observed,
                author=claim.source.actor,
                url=claim.source.url,
                accepted_at=claim.source.recorded_at,
                comment_id=claim.source.ref,
                position=int(match["position"]),
                stale=kind == "proof" and matching_head(observed or "", head) is None,
            )
        )
    entries.sort(key=lambda entry: (entry.accepted_at, entry.comment_id, entry.position))
    return TicketMemory(result.project_id, result.repo_key, ticket_id, head, tuple(entries))
