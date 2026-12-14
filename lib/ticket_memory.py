import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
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
from lib.project_identity import ProjectId, ProjectIdentityRegistry, RepoKey, project_id

VERSION = 1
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
_RECORD_KEYS = frozenset({"version", "project_id", "repo_key", "ticket_id", "head", "entries"})
_ENTRY_KEYS = frozenset({"kind", "text", "head", "author", "url", "accepted_at", "comment_id", "position", "stale"})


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


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _optional_text(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _require_text(value, field)


def _format_utc(value: object) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("accepted_at must be a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat()


def _parse_utc(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("accepted_at must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("accepted_at must be an ISO-8601 string") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("accepted_at must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _read_entry(raw: object) -> Entry:
    if not isinstance(raw, Mapping) or set(raw.keys()) != _ENTRY_KEYS:
        raise ValueError("invalid ticket memory entry fields")
    raw_kind = raw["kind"]
    if not isinstance(raw_kind, str) or raw_kind not in _SOURCES:
        raise ValueError(f"unknown ticket memory kind {raw_kind!r}")
    kind = cast(Kind, raw_kind)
    head = _optional_text(raw["head"], "head")
    if kind == "proof" and head is None:
        raise ValueError("proof entry requires a head")
    position = raw["position"]
    if type(position) is not int or position < 0:
        raise ValueError("position must be a non-negative int")
    stale = raw["stale"]
    if type(stale) is not bool:
        raise ValueError("stale must be a bool")
    return Entry(
        kind=kind,
        text=_require_text(raw["text"], "text"),
        head=head,
        author=_require_text(raw["author"], "author"),
        url=_optional_text(raw["url"], "url"),
        accepted_at=_parse_utc(raw["accepted_at"]),
        comment_id=_require_text(raw["comment_id"], "comment_id"),
        position=position,
        stale=stale,
    )


def to_record(memory: TicketMemory) -> dict[str, object]:
    if type(memory) is not TicketMemory:
        raise TypeError("expected a TicketMemory")
    entries: list[dict[str, object]] = []
    for entry in memory.entries:
        if type(entry) is not Entry:
            raise TypeError("expected Entry instances in TicketMemory.entries")
        entries.append(
            {
                "kind": entry.kind,
                "text": entry.text,
                "head": entry.head,
                "author": entry.author,
                "url": entry.url,
                "accepted_at": _format_utc(entry.accepted_at),
                "comment_id": entry.comment_id,
                "position": entry.position,
                "stale": entry.stale,
            }
        )
    return {
        "version": VERSION,
        "project_id": str(memory.project_id),
        "repo_key": str(memory.repo_key),
        "ticket_id": memory.ticket_id,
        "head": memory.head,
        "entries": entries,
    }


def read_record(record: Mapping[str, object]) -> TicketMemory:
    if not isinstance(record, Mapping):
        raise ValueError("ticket memory record must be a mapping")
    version = record.get("version")
    if type(version) is not int or version != VERSION:
        raise ValueError(f"unsupported ticket memory version {version!r}")
    if set(record.keys()) != _RECORD_KEYS:
        raise ValueError("invalid ticket memory record fields")
    raw_entries = record["entries"]
    if not isinstance(raw_entries, Sequence) or isinstance(raw_entries, (str, bytes, bytearray)):
        raise ValueError("ticket memory entries must be a sequence")
    return TicketMemory(
        project_id=project_id(cast(str, record["project_id"])),
        repo_key=RepoKey(_require_text(record["repo_key"], "repo_key")),
        ticket_id=_require_text(record["ticket_id"], "ticket_id"),
        head=_optional_text(record["head"], "head"),
        entries=tuple(_read_entry(item) for item in raw_entries),
    )
