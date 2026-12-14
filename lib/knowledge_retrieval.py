"""Scoped retrieval of bounded, source-linked fact packets from a derived SQLite FTS5 index."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Literal, get_args

from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimResolutionQuery,
    ClaimScope,
    DuplicateClaimError,
    EvidenceKind,
    InvalidClaimError,
    InvalidScopeError,
    KnowledgeClaim,
    _authorize_query,
    _evaluate_scope,
    _validate_utc,
)
from lib.knowledge_sources import GuidanceEntry, GuidanceIndex
from lib.knowledge_store import KnowledgeMigrationError, KnowledgeStore, KnowledgeStoreError, claim_fingerprint
from lib.project_identity import ProjectId, ProjectIdentityRegistry, RepoKey, normalize_repo

Role = Literal["builder", "reviewer", "qa"]
FactKind = Literal["claim", "guidance"]

INDEX_FORMAT_VERSION = 1
DEFAULT_MAX_SNIPPET_CHARS = 240
DEFAULT_BUSY_TIMEOUT_SECONDS = 2.0
MAX_QUERY_TOKENS = 64

_VALID_ROLES = frozenset(get_args(Role))
_VALID_FACT_KINDS = frozenset(get_args(FactKind))
_WORD_TOKEN = re.compile(r"[^\W_]+", flags=re.UNICODE)
_DIRECT_EVIDENCE_KINDS: frozenset[EvidenceKind] = frozenset(
    {"commit", "file_span", "test_run", "qa_artifact"}
)

_ROLE_SOURCE_BOOST: dict[Role, Mapping[str, float]] = {
    "builder": {
        "code_observation": 0.60,
        "test_proof": 0.50,
        "ticket_decision": 0.35,
        "approved_doc": 0.30,
        "human_decision": 0.30,
        "qa_evidence": 0.15,
        "agent_inference": 0.00,
    },
    "reviewer": {
        "approved_doc": 0.60,
        "human_decision": 0.55,
        "ticket_decision": 0.50,
        "test_proof": 0.40,
        "qa_evidence": 0.35,
        "code_observation": 0.25,
        "agent_inference": 0.00,
    },
    "qa": {
        "qa_evidence": 0.70,
        "test_proof": 0.45,
        "approved_doc": 0.30,
        "human_decision": 0.25,
        "ticket_decision": 0.25,
        "code_observation": 0.15,
        "agent_inference": 0.00,
    },
}

_ROLE_EVIDENCE_BOOST: dict[Role, Mapping[str, float]] = {
    "builder": {
        "file_span": 0.30,
        "test_run": 0.25,
        "commit": 0.20,
        "decision_record": 0.15,
        "document_section": 0.10,
        "qa_artifact": 0.05,
        "pr_comment": 0.05,
        "issue_comment": 0.05,
    },
    "reviewer": {
        "decision_record": 0.30,
        "document_section": 0.25,
        "commit": 0.20,
        "test_run": 0.20,
        "pr_comment": 0.15,
        "file_span": 0.15,
        "qa_artifact": 0.15,
        "issue_comment": 0.10,
    },
    "qa": {
        "qa_artifact": 0.35,
        "test_run": 0.30,
        "document_section": 0.15,
        "decision_record": 0.10,
        "file_span": 0.10,
        "commit": 0.05,
        "pr_comment": 0.05,
        "issue_comment": 0.05,
    },
}

_SCHEMA_SQL: tuple[str, ...] = (
    """
    CREATE TABLE index_meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        format_version INTEGER NOT NULL,
        built_at TEXT NOT NULL,
        claim_count INTEGER NOT NULL,
        guidance_count INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE docs (
        doc_id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('claim', 'guidance')),
        scope_kind TEXT NOT NULL,
        project_id TEXT,
        owner_id TEXT,
        subsystem TEXT,
        initiative_id TEXT,
        ticket_id TEXT,
        repo_key TEXT,
        repo TEXT,
        ref_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        revision_sha TEXT,
        authority TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        evidence_kinds TEXT NOT NULL,
        recorded_at TEXT,
        headings TEXT NOT NULL,
        text TEXT NOT NULL,
        links_json TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_docs_scope
    ON docs (project_id, scope_kind, owner_id)
    """,
    """
    CREATE VIRTUAL TABLE docs_fts USING fts5(
        headings,
        text,
        content='docs',
        content_rowid='doc_id'
    )
    """,
)

_INSERT_DOC_SQL = """
    INSERT INTO docs (
        kind, scope_kind, project_id, owner_id, subsystem, initiative_id,
        ticket_id, repo_key, repo, ref_id, fingerprint, revision_sha,
        authority, source_kind, evidence_kinds, recorded_at, headings, text, links_json
    ) VALUES (
        ?, ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?, ?,
        ?, ?, ?, ?, ?, ?, ?
    )
"""

_SELECT_CANDIDATE_COLUMNS = (
    "d.doc_id, d.kind, d.scope_kind, d.project_id, d.owner_id, d.subsystem, "
    "d.initiative_id, d.ticket_id, d.repo_key, d.repo, d.ref_id, d.fingerprint, "
    "d.revision_sha, d.authority, d.source_kind, d.evidence_kinds, d.recorded_at, "
    "d.headings, d.text, d.links_json, bm25(docs_fts, 2.0, 1.0) AS bm25_score"
)


class KnowledgeRetrievalError(RuntimeError):
    """Base error for retrieval index access and validation failures."""


class KnowledgeIndexMissingError(KnowledgeRetrievalError):
    """Raised when the derived retrieval index file does not exist."""


class KnowledgeIndexFormatError(KnowledgeRetrievalError):
    """Raised when the retrieval index metadata is unreadable or has an unexpected version."""


@dataclass(frozen=True)
class IndexStats:
    """Summary returned after atomically writing a derived retrieval index."""

    path: Path
    format_version: int
    built_at: datetime
    claim_count: int
    guidance_count: int


@dataclass(frozen=True)
class RetrievalRequest:
    """Authorized query parameters, role, search text, character budget, and trusted guidance SHAs."""

    query: ClaimResolutionQuery
    role: Role
    text: str
    budget_chars: int
    trusted_revisions: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.query, ClaimResolutionQuery):
            raise ValueError(f"expected ClaimResolutionQuery, got {type(self.query).__name__}")
        if self.role not in _VALID_ROLES:
            raise ValueError(f"invalid role {self.role!r}")
        if not isinstance(self.text, str):
            raise ValueError(f"expected str text, got {type(self.text).__name__}")
        if type(self.budget_chars) is not int or self.budget_chars < 0:
            raise ValueError("budget_chars must be a non-negative integer")
        if not isinstance(self.trusted_revisions, Mapping):
            raise ValueError("trusted_revisions must be a mapping of repo to git sha")
        normalized: dict[str, str] = {}
        for repo, sha in self.trusted_revisions.items():
            if not isinstance(repo, str) or not isinstance(sha, str) or not sha.strip():
                raise ValueError(f"invalid trusted revision entry ({repo!r}, {sha!r})")
            normalized[normalize_repo(repo)] = sha.strip().lower()
        object.__setattr__(self, "trusted_revisions", MappingProxyType(normalized))


@dataclass(frozen=True, slots=True)
class Fact:
    """One verified, source-linked fact included in a retrieval packet."""

    kind: FactKind
    ref_id: str
    snippet: str
    links: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.kind not in _VALID_FACT_KINDS:
            raise ValueError(f"invalid fact kind {self.kind!r}")
        if not isinstance(self.ref_id, str) or not self.ref_id:
            raise ValueError("ref_id must be a non-empty string")
        if not isinstance(self.snippet, str):
            raise ValueError("snippet must be a string")
        links_tuple = tuple(self.links)
        if not links_tuple or any(not isinstance(item, str) or not item for item in links_tuple):
            raise ValueError("fact requires at least one non-empty link")
        object.__setattr__(self, "links", links_tuple)


@dataclass(frozen=True, slots=True)
class FactPacket:
    """Budget-bounded packet of verified facts and exact count of omitted authorized current hits."""

    facts: tuple[Fact, ...]
    omitted: int

    @property
    def rendered_chars(self) -> int:
        return len(render_packet(self))


@dataclass(frozen=True, slots=True)
class _RankedCandidate:
    doc_id: int
    score: float
    fact: Fact


def render_fact(fact: Fact) -> str:
    """Render one fact with its snippet and source links for budget accounting."""
    return f"{fact.snippet} ({', '.join(fact.links)})"


def render_packet(packet: FactPacket) -> str:
    """Render a full fact packet into text whose length never exceeds budget_chars."""
    return "\n".join(render_fact(fact) for fact in packet.facts)


def _truncate_snippet(text: str, max_chars: int = DEFAULT_MAX_SNIPPET_CHARS) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 1].rstrip() + "…"


def _claim_links(claim: KnowledgeClaim) -> tuple[str, ...]:
    if claim.source.url:
        return (claim.source.url,)
    locators = tuple(dict.fromkeys(item.locator for item in claim.evidence if item.locator))
    if locators:
        return locators
    return (f"claim:{claim.claim_id}",)


def _collect_claims(claims: Iterable[KnowledgeClaim]) -> list[KnowledgeClaim]:
    collected: list[KnowledgeClaim] = []
    seen_ids: set[str] = set()
    for claim in claims:
        if not isinstance(claim, KnowledgeClaim):
            raise InvalidClaimError(f"expected KnowledgeClaim, got {type(claim).__name__}")
        if claim.claim_id in seen_ids:
            raise DuplicateClaimError(f"duplicate claim_id {claim.claim_id!r}")
        seen_ids.add(claim.claim_id)
        collected.append(claim)
    collected.sort(key=lambda item: item.claim_id)
    return collected


def _collect_guidance(
    guidance: GuidanceIndex | Iterable[GuidanceEntry | GuidanceIndex],
) -> list[GuidanceEntry]:
    raw_entries: list[GuidanceEntry] = []
    if isinstance(guidance, GuidanceIndex):
        raw_entries.extend(guidance.entries)
    else:
        for item in guidance:
            if isinstance(item, GuidanceIndex):
                raw_entries.extend(item.entries)
            elif isinstance(item, GuidanceEntry):
                raw_entries.append(item)
            else:
                raise TypeError(f"expected GuidanceEntry or GuidanceIndex, got {type(item).__name__}")
    deduped: list[GuidanceEntry] = []
    seen: set[tuple[object, ...]] = set()
    for entry in raw_entries:
        key = (normalize_repo(entry.repo), entry.anchor, entry.scope, entry.revision.content_hash)
        if key not in seen:
            seen.add(key)
            deduped.append(entry)
    deduped.sort(key=lambda item: (normalize_repo(item.repo), item.anchor, item.revision.content_hash or ""))
    return deduped


def write_index(
    path: Path | str,
    claims: Iterable[KnowledgeClaim] = (),
    guidance: GuidanceIndex | Iterable[GuidanceEntry | GuidanceIndex] = (),
    *,
    built_at: datetime | None = None,
) -> IndexStats:
    """Build a derived SQLite FTS5 retrieval index into a temp file and atomically replace path."""
    target = Path(path)
    timestamp = datetime.now(timezone.utc) if built_at is None else _validate_utc(built_at, "built_at")
    claim_list = _collect_claims(claims)
    guidance_list = _collect_guidance(guidance)

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(tmp_path, timeout=DEFAULT_BUSY_TIMEOUT_SECONDS)
        for statement in _SCHEMA_SQL:
            conn.execute(statement)

        doc_rows: list[tuple[object, ...]] = []
        for claim in claim_list:
            doc_rows.append(
                (
                    "claim",
                    claim.scope.kind,
                    claim.scope.project_id,
                    claim.scope.owner_id,
                    claim.scope.subsystem,
                    claim.scope.initiative_id,
                    claim.scope.ticket_id,
                    claim.scope.repo_key,
                    None,
                    claim.claim_id,
                    claim_fingerprint(claim),
                    claim.revision.git_sha,
                    claim.authority.value,
                    claim.source.kind,
                    json.dumps([ev.kind for ev in claim.evidence]),
                    claim.source.recorded_at.astimezone(timezone.utc).isoformat(),
                    claim.claim_key,
                    claim.statement,
                    json.dumps(list(_claim_links(claim))),
                )
            )
        for entry in guidance_list:
            doc_rows.append(
                (
                    "guidance",
                    entry.scope.kind,
                    entry.scope.project_id,
                    entry.scope.owner_id,
                    entry.scope.subsystem,
                    entry.scope.initiative_id,
                    entry.scope.ticket_id,
                    entry.scope.repo_key,
                    normalize_repo(entry.repo),
                    entry.anchor,
                    entry.revision.content_hash or "",
                    entry.revision.git_sha,
                    ClaimAuthority.APPROVED_INTENT.value,
                    "approved_doc",
                    json.dumps(["document_section"]),
                    None,
                    " ".join(entry.headings),
                    entry.text,
                    json.dumps([entry.anchor]),
                )
            )

        conn.executemany(_INSERT_DOC_SQL, doc_rows)
        conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
        conn.execute(
            "INSERT INTO index_meta (id, format_version, built_at, claim_count, guidance_count) "
            "VALUES (1, ?, ?, ?, ?)",
            (
                INDEX_FORMAT_VERSION,
                timestamp.astimezone(timezone.utc).isoformat(),
                len(claim_list),
                len(guidance_list),
            ),
        )
        conn.commit()
        conn.close()
        conn = None
        os.replace(tmp_path, target)
    except BaseException:
        if conn is not None:
            conn.close()
        for suffix in ("", "-journal", "-wal", "-shm"):
            candidate = Path(f"{tmp_path}{suffix}")
            if candidate.exists():
                candidate.unlink()
        raise

    return IndexStats(
        path=target,
        format_version=INDEX_FORMAT_VERSION,
        built_at=timestamp,
        claim_count=len(claim_list),
        guidance_count=len(guidance_list),
    )


def _fts_match_expression(text: str) -> str | None:
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _WORD_TOKEN.findall(text):
        lowered = match.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        tokens.append(f'"{match}"')
        if len(tokens) >= MAX_QUERY_TOKENS:
            break
    if not tokens:
        return None
    return " OR ".join(tokens)


def _build_candidate_query(
    fts_expr: str,
    resolved_project_id: ProjectId,
    resolved_repo_key: RepoKey | None,
    query: ClaimResolutionQuery,
) -> tuple[str, tuple[object, ...]]:
    params: list[object] = [fts_expr]
    if resolved_repo_key is not None:
        repo_clause = "(d.repo_key IS NULL OR d.repo_key = ?)"
        params.append(resolved_repo_key)
    else:
        repo_clause = "d.repo_key IS NULL"

    scope_branches: list[str] = ["(d.project_id = ? AND d.scope_kind = 'project')"]
    params.append(resolved_project_id)

    if query.ticket_id is not None:
        scope_branches.append("(d.project_id = ? AND d.scope_kind = 'ticket' AND d.ticket_id = ?)")
        params.extend((resolved_project_id, query.ticket_id))

    if query.subsystems:
        scope_branches.append("(d.project_id = ? AND d.scope_kind = 'subsystem')")
        params.append(resolved_project_id)

    if query.initiative_id is not None:
        scope_branches.append("(d.project_id = ? AND d.scope_kind = 'initiative' AND d.initiative_id = ?)")
        params.extend((resolved_project_id, query.initiative_id))

    if query.owner_id is not None:
        scope_branches.append("(d.project_id = ? AND d.scope_kind = 'personal' AND d.owner_id = ?)")
        params.extend((resolved_project_id, query.owner_id))
        scope_branches.append("(d.project_id IS NULL AND d.scope_kind = 'personal' AND d.owner_id = ?)")
        params.append(query.owner_id)

    if query.include_global:
        scope_branches.append("(d.project_id IS NULL AND d.scope_kind = 'global')")

    sql = (
        f"SELECT {_SELECT_CANDIDATE_COLUMNS} "
        "FROM docs_fts "
        "JOIN docs AS d ON d.doc_id = docs_fts.rowid "
        "WHERE docs_fts MATCH ? "
        f"AND {repo_clause} "
        f"AND ({' OR '.join(scope_branches)})"
    )
    return sql, tuple(params)


def _open_index_readonly(
    index_path: Path,
    connect: Callable[[], sqlite3.Connection] | None,
) -> sqlite3.Connection:
    if connect is not None:
        conn = connect()
        if conn.row_factory is None:
            conn.row_factory = sqlite3.Row
        return conn
    if not index_path.is_file():
        raise KnowledgeIndexMissingError(f"knowledge retrieval index not found: {index_path}")
    try:
        conn = sqlite3.connect(
            f"{index_path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=DEFAULT_BUSY_TIMEOUT_SECONDS,
        )
    except sqlite3.OperationalError as error:
        if not index_path.exists():
            raise KnowledgeIndexMissingError(f"knowledge retrieval index not found: {index_path}") from error
        raise KnowledgeIndexFormatError(f"cannot open knowledge retrieval index {index_path}: {error}") from error
    conn.row_factory = sqlite3.Row
    return conn


def _verify_index_format(conn: sqlite3.Connection) -> None:
    try:
        row = conn.execute("SELECT format_version FROM index_meta WHERE id = 1").fetchone()
    except sqlite3.DatabaseError as error:
        raise KnowledgeIndexFormatError(f"invalid knowledge retrieval index metadata: {error}") from error
    if row is None:
        raise KnowledgeIndexFormatError("knowledge retrieval index metadata row is missing")
    version = int(row["format_version"])
    if version != INDEX_FORMAT_VERSION:
        raise KnowledgeIndexFormatError(
            f"knowledge retrieval index format version {version} does not match expected {INDEX_FORMAT_VERSION}"
        )


def _scope_from_row(row: sqlite3.Row) -> ClaimScope | None:
    try:
        return ClaimScope(
            kind=row["scope_kind"],
            project_id=None if row["project_id"] is None else ProjectId(row["project_id"]),
            owner_id=row["owner_id"],
            subsystem=row["subsystem"],
            initiative_id=row["initiative_id"],
            ticket_id=row["ticket_id"],
            repo_key=None if row["repo_key"] is None else RepoKey(row["repo_key"]),
        )
    except InvalidScopeError:
        return None


def _scope_specificity(scope: ClaimScope) -> float:
    if scope.kind == "ticket":
        return 2.5
    if scope.kind == "initiative":
        return 2.0
    if scope.kind == "subsystem" and scope.subsystem is not None:
        segments = scope.subsystem.count("/") + 1
        prefix_metric = segments + len(scope.subsystem) / 1000.0
        return 1.5 + 0.45 * (prefix_metric / (prefix_metric + 2.0))
    if scope.kind == "personal":
        return 1.2 if scope.project_id is not None else 0.5
    if scope.kind == "project":
        return 1.0
    return 0.0


def _role_boost(role: Role, source_kind: str, evidence_kinds: Iterable[str]) -> float:
    source_score = _ROLE_SOURCE_BOOST[role].get(source_kind, 0.0)
    ev_table = _ROLE_EVIDENCE_BOOST[role]
    ev_score = max((ev_table.get(kind, 0.0) for kind in evidence_kinds), default=0.0)
    return source_score + ev_score


def _freshness_score(recorded_at: datetime | None, eval_at: datetime) -> float:
    if recorded_at is None:
        return 0.5
    age_days = max(0.0, (eval_at - recorded_at.astimezone(timezone.utc)).total_seconds() / 86400.0)
    return 0.5 ** (age_days / 30.0)


def _evidence_score(authority: ClaimAuthority, evidence_kinds: Iterable[str]) -> float:
    direct_count = sum(1 for kind in evidence_kinds if kind in _DIRECT_EVIDENCE_KINDS)
    direct_bonus = 0.6 * (direct_count / (direct_count + 2.0))
    return (authority.rank / 20.0) + direct_bonus


def _score_candidate(
    *,
    bm25_score: float,
    scope: ClaimScope,
    role: Role,
    source_kind: str,
    evidence_kinds: tuple[str, ...],
    authority: ClaimAuthority,
    recorded_at: datetime | None,
    eval_at: datetime,
) -> float:
    text_score = max(0.0, -float(bm25_score))
    return (
        text_score
        + _scope_specificity(scope)
        + _role_boost(role, source_kind, evidence_kinds)
        + _freshness_score(recorded_at, eval_at)
        + _evidence_score(authority, evidence_kinds)
    )


def retrieve(
    request: RetrievalRequest,
    *,
    index_path: Path | str,
    store: KnowledgeStore,
    registry: ProjectIdentityRegistry,
    now: datetime | None = None,
    connect: Callable[[], sqlite3.Connection] | None = None,
) -> FactPacket:
    """Retrieve a scoped, verified, budget-bounded packet of current facts and source links."""
    if not isinstance(request, RetrievalRequest):
        raise ValueError(f"expected RetrievalRequest, got {type(request).__name__}")

    resolved_project_id, _repo, resolved_repo_key = _authorize_query(registry, request.query)
    eval_at = datetime.now(timezone.utc) if now is None else _validate_utc(now, "now")

    fts_expr = _fts_match_expression(request.text)
    conn = _open_index_readonly(Path(index_path), connect)
    try:
        _verify_index_format(conn)
        if fts_expr is None:
            return FactPacket(facts=(), omitted=0)
        sql, params = _build_candidate_query(fts_expr, resolved_project_id, resolved_repo_key, request.query)
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.DatabaseError as error:
            raise KnowledgeIndexFormatError(f"failed to query knowledge retrieval index: {error}") from error
    finally:
        conn.close()

    if not rows:
        return FactPacket(facts=(), omitted=0)

    candidate_claim_ids = {row["ref_id"] for row in rows if row["kind"] == "claim"}
    active_claims = (
        store._read_active_for_candidates(request.query, candidate_claim_ids, registry=registry, now=eval_at)
        if candidate_claim_ids
        else {}
    )

    ranked: list[_RankedCandidate] = []
    for row in rows:
        kind = row["kind"]
        if kind == "claim":
            entry = active_claims.get(row["ref_id"])
            if entry is None:
                continue
            live_claim, row_fp = entry
            expected_fp = row["fingerprint"]
            if row_fp != expected_fp and claim_fingerprint(live_claim) != expected_fp:
                continue
            evidence_kinds = tuple(ev.kind for ev in live_claim.evidence)
            score = _score_candidate(
                bm25_score=row["bm25_score"],
                scope=live_claim.scope,
                role=request.role,
                source_kind=live_claim.source.kind,
                evidence_kinds=evidence_kinds,
                authority=live_claim.authority,
                recorded_at=live_claim.source.recorded_at,
                eval_at=eval_at,
            )
            fact = Fact(
                kind="claim",
                ref_id=live_claim.claim_id,
                snippet=_truncate_snippet(live_claim.statement),
                links=_claim_links(live_claim),
            )
            ranked.append(_RankedCandidate(doc_id=int(row["doc_id"]), score=score, fact=fact))
        elif kind == "guidance":
            scope = _scope_from_row(row)
            if scope is None:
                continue
            permitted, _reason = _evaluate_scope(
                scope,
                resolved_project_id=resolved_project_id,
                resolved_repo_key=resolved_repo_key,
                query=request.query,
            )
            if not permitted:
                continue
            row_repo = row["repo"]
            row_sha = row["revision_sha"]
            if (
                not isinstance(row_repo, str)
                or not isinstance(row_sha, str)
                or request.trusted_revisions.get(normalize_repo(row_repo)) != row_sha.lower()
            ):
                continue
            try:
                authority = ClaimAuthority(row["authority"])
                parsed_evidence = json.loads(row["evidence_kinds"])
                parsed_links = json.loads(row["links_json"])
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            if (
                not isinstance(parsed_evidence, list)
                or not all(isinstance(item, str) for item in parsed_evidence)
                or not isinstance(parsed_links, list)
                or not parsed_links
                or not all(isinstance(item, str) and item for item in parsed_links)
            ):
                continue
            evidence_kinds = tuple(parsed_evidence)
            links = tuple(parsed_links)
            score = _score_candidate(
                bm25_score=row["bm25_score"],
                scope=scope,
                role=request.role,
                source_kind=row["source_kind"],
                evidence_kinds=evidence_kinds,
                authority=authority,
                recorded_at=None,
                eval_at=eval_at,
            )
            fact = Fact(
                kind="guidance",
                ref_id=row["ref_id"],
                snippet=_truncate_snippet(row["text"]),
                links=links,
            )
            ranked.append(_RankedCandidate(doc_id=int(row["doc_id"]), score=score, fact=fact))

    ranked.sort(key=lambda item: (-item.score, item.doc_id))

    packed: list[Fact] = []
    used_chars = 0
    omitted = 0
    for candidate in ranked:
        entry_len = len(render_fact(candidate.fact)) + (1 if packed else 0)
        if used_chars + entry_len <= request.budget_chars:
            packed.append(candidate.fact)
            used_chars += entry_len
        else:
            omitted += 1
    return FactPacket(facts=tuple(packed), omitted=omitted)


def rebuild_index(
    index_path: Path | str,
    *,
    store: KnowledgeStore,
    guidance: GuidanceIndex | Iterable[GuidanceEntry | GuidanceIndex] = (),
    built_at: datetime | None = None,
) -> IndexStats:
    """Re-derive the retrieval index from every stored claim plus trusted guidance, replacing it atomically."""
    return write_index(index_path, store.all_claims(), guidance, built_at=built_at)


@dataclass(frozen=True)
class EvalCase:
    """A fixed query with the ids it must return and the stale ids it must never return."""

    name: str
    request: RetrievalRequest
    expected_ids: frozenset[str]
    stale_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EvalCaseResult:
    name: str
    returned_ids: tuple[str, ...]
    omitted: int
    missed_ids: frozenset[str]
    stale_hit_ids: frozenset[str]
    latency_ms: float


@dataclass(frozen=True)
class EvalReport:
    """Recall over expected ids, total stale hits, p95 retrieve latency, and whether every empty case stayed empty."""

    cases: tuple[EvalCaseResult, ...]
    recall: float
    stale_hits: int
    p95_ms: float
    empty_ok: bool


def evaluate(
    cases: Sequence[EvalCase],
    *,
    index_path: Path | str,
    store: KnowledgeStore,
    registry: ProjectIdentityRegistry,
    now: datetime | None = None,
) -> EvalReport:
    """Run each case through retrieve and score recall, stale hits, latency and empty cases."""
    results: list[EvalCaseResult] = []
    for case in cases:
        started = time.perf_counter()
        packet = retrieve(case.request, index_path=index_path, store=store, registry=registry, now=now)
        latency_ms = (time.perf_counter() - started) * 1000.0
        returned = tuple(fact.ref_id for fact in packet.facts)
        results.append(
            EvalCaseResult(
                name=case.name,
                returned_ids=returned,
                omitted=packet.omitted,
                missed_ids=case.expected_ids.difference(returned),
                stale_hit_ids=case.stale_ids.intersection(returned),
                latency_ms=latency_ms,
            )
        )

    expected_total = sum(len(case.expected_ids) for case in cases)
    found = sum(len(case.expected_ids) - len(result.missed_ids) for case, result in zip(cases, results))
    latencies = sorted(result.latency_ms for result in results)
    p95_ms = latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else 0.0
    return EvalReport(
        cases=tuple(results),
        recall=found / expected_total if expected_total else 1.0,
        stale_hits=sum(len(result.stale_hit_ids) for result in results),
        p95_ms=p95_ms,
        empty_ok=all(
            not result.returned_ids and result.omitted == 0
            for case, result in zip(cases, results)
            if not case.expected_ids
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lib.knowledge_retrieval")
    parser.add_argument("command", choices=("rebuild",))
    parser.add_argument("--db", required=True)
    parser.add_argument("--index", required=True)
    args = parser.parse_args(argv)
    try:
        stats = rebuild_index(args.index, store=KnowledgeStore(args.db))
    except (KnowledgeStoreError, KnowledgeMigrationError, sqlite3.DatabaseError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"rebuilt {stats.path}: {stats.claim_count} claims, {stats.guidance_count} guidance sections")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
