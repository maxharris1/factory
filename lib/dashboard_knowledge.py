from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, NamedTuple, get_args

from lib import epoch
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimResolutionQuery,
    EvidenceKind,
    KnowledgeClaimError,
    SourceKind,
    WithheldReason,
    _authorize_query,
    resolve_claims,
)
from lib.knowledge_store import _build_read_query, _tuple_to_claim
from lib.project_identity import ProjectIdentityError, ProjectIdentityRegistry, RepoBinding, default_project_id
from lib.redact import redact
from lib.role_context import KnowledgeContext, KnowledgeFact, read_knowledge

if TYPE_CHECKING:
    from lib.orch_yml import OrchConfig

MAX_JOBS = 10
MAX_FACTS = 12
MAX_LINKS = 4
MAX_EVIDENCE = 4
SNIPPET_LIMIT = 300
LINE_LIMIT = 300
KNOWLEDGE_REASONS = ("required-policy", "retrieved", "trusted-fallback")
OTHER_PROJECT_MARK = "[other project]"
UNREADABLE_LINK = "[unreadable link]"
EMPTY: dict[str, object] = {"jobs": [], "more": 0}
PROJECT_SCOPES = ("project", "subsystem", "initiative", "ticket")
CLAIM_AUTHORITIES = tuple(item.value for item in ClaimAuthority)
SOURCE_KINDS = get_args(SourceKind)
EVIDENCE_KINDS = get_args(EvidenceKind)
WITHHELD_STATUS = {
    WithheldReason.SUPERSEDED: "historical",
    WithheldReason.EXPIRED: "expired",
    WithheldReason.CONFLICTING: "conflicting",
    WithheldReason.OVERRIDDEN_BY_AUTHORITY: "overridden",
    WithheldReason.REVOKED: "revoked",
}

_DIGEST = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_WAIT_REPO = r"[\w.-]{1,39}/[\w.-]{1,100}"
_REPO_NO_TRAILING_DOT = r"[\w.-]{1,39}/(?:[\w.-]{0,99}[\w-])"
_ANCHOR = re.compile(
    rf"^(?P<repo>{_WAIT_REPO})@(?P<sha>[0-9a-fA-F]{{7,64}}):(?P<path>[^#]+)#L(?P<line>[1-9][0-9]*)$",
    re.ASCII,
)
_URL_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_GITHUB_REF = re.compile(
    rf"(?<![\w.-])(?:https?://)?(?:www\.)?github\.com/(?P<repo>{_REPO_NO_TRAILING_DOT})(?:/[^\s'\"<>),;\]]*)?",
    re.ASCII | re.IGNORECASE,
)
_BARE_GITHUB_LINK = re.compile(
    rf"^(?:www\.)?github\.com/(?P<repo>{_REPO_NO_TRAILING_DOT})(?:/.*)?$",
    re.ASCII | re.IGNORECASE,
)
_ANCHOR_REF = re.compile(
    rf"(?<![\w./-])(?P<repo>{_WAIT_REPO})@[0-9a-fA-F]{{7,64}}:[^\s'\"<>),;\]]*",
    re.ASCII,
)
_ISSUE_REF = re.compile(
    rf"(?<![\w./-])(?P<repo>{_WAIT_REPO})#[1-9][0-9]{{0,9}}(?!\w)",
    re.ASCII,
)
_KNOWLEDGE_LOCATOR = re.compile(r"^knowledge:(?P<id>.+)@v(?P<version>[0-9]{1,9})$")


class _ClaimRow(NamedTuple):
    claim_id: str
    scope_kind: str
    project_id: str | None
    owner_id: str | None
    subsystem: str | None
    initiative_id: str | None
    ticket_id: str | None
    repo_key: str | None
    claim_key: str
    authority: str
    state: str
    expires_at: str | None
    superseded_by: str | None
    source_json: str
    revision_json: str
    evidence_json: str


@dataclass(frozen=True)
class _TicketScope:
    repo: str
    repos: frozenset[str]
    project_id: str | None
    registry: ProjectIdentityRegistry | None
    repo_by_key: Mapping[str, str]


class _Resolved(NamedTuple):
    status: str
    superseded_by: str | None
    query: ClaimResolutionQuery | None


def _clean(value: object, limit: int = LINE_LIMIT) -> str:
    text = redact(str(value))
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _enum(value: object, allowed: Iterable[str]) -> str:
    text = str(value)
    return text if text in tuple(allowed) else "other"


def _digest(value: str) -> list[str]:
    low = value.lower()
    if not _DIGEST.fullmatch(low):
        return [_clean(value)]
    return [low[i : i + 16] for i in range(0, len(low), 16)]


def _id_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _project_registry(
    orch: OrchConfig | ProjectIdentityRegistry | None,
    registry: ProjectIdentityRegistry | None,
) -> ProjectIdentityRegistry | None:
    if registry is not None:
        return registry
    if isinstance(orch, ProjectIdentityRegistry):
        return orch
    if orch is None:
        return None
    return ProjectIdentityRegistry.from_orch_config(orch)


def _ticket_scope(repo: str, registry: ProjectIdentityRegistry | None) -> _TicketScope:
    own = repo.casefold()
    if registry is not None:
        try:
            binding = registry.resolve_binding(repo)
        except ProjectIdentityError:
            pass
        else:
            project = registry.get_project(binding.project_id)
            bindings = (binding,) if project is None else project.repos
            return _TicketScope(
                repo,
                frozenset({own, *(item.normalized_repo for item in bindings)}),
                str(binding.project_id),
                registry,
                {item.repo_key: item.normalized_repo for item in bindings},
            )
    try:
        binding = RepoBinding(project_id=default_project_id(repo), repo=repo)
    except ProjectIdentityError:
        return _TicketScope(repo, frozenset({own}), None, None, {})
    return _TicketScope(
        repo,
        frozenset({own}),
        str(binding.project_id),
        ProjectIdentityRegistry.from_bindings([binding]),
        {binding.repo_key: binding.normalized_repo},
    )


def _load_claims(
    connection: sqlite3.Connection, tables: set[str], claim_ids: set[str]
) -> dict[str, _ClaimRow]:
    if not claim_ids or "knowledge_claims" not in tables:
        return {}
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(knowledge_claims)")}
    if not columns.issuperset(_ClaimRow._fields):
        return {}
    rows = connection.execute(
        f"SELECT {', '.join(_ClaimRow._fields)} FROM knowledge_claims "
        "WHERE claim_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(claim_ids)),),
    )
    return {str(row[0]): _ClaimRow(*row) for row in rows}


def _parse_anchor(value: str) -> tuple[str, str, str, int] | None:
    match = _ANCHOR.fullmatch(value)
    if match is None:
        return None
    return match.group("repo"), match.group("sha"), match.group("path"), int(match.group("line"))


def _publish_anchor(
    repo: str, sha: str, path: str, line: int, allowed_repos: frozenset[str]
) -> dict[str, object]:
    return {
        "repo": _clean(repo),
        "sha": _digest(sha),
        "path": _clean(_scrub_cross_project(path, allowed_repos)),
        "line": line,
    }


def _scrub_cross_project(text: str, allowed_repos: frozenset[str]) -> str:
    def _replace(match: re.Match[str]) -> str:
        if match.group("repo").casefold() in allowed_repos:
            return match.group(0)
        trailing = "." if match.group(0).endswith(".") else ""
        return OTHER_PROJECT_MARK + trailing

    result = _GITHUB_REF.sub(_replace, text)
    result = _ANCHOR_REF.sub(_replace, result)
    return _ISSUE_REF.sub(_replace, result)


def _publish_link(link: str, allowed_repos: frozenset[str]) -> dict[str, object] | str | None:
    anchor = _parse_anchor(link)
    if anchor is not None:
        repo, sha, path, line = anchor
        if repo.casefold() not in allowed_repos:
            return None
        return _publish_anchor(repo, sha, path, line, allowed_repos)
    if link.startswith("claim:"):
        return {"kind": "claim", "id_hash": _id_hash(link[len("claim:") :])}
    if _URL_SCHEME.match(link):
        try:
            parsed = urllib.parse.urlsplit(link)
            host = (parsed.hostname or "").lower()
        except ValueError:
            return UNREADABLE_LINK
        if parsed.scheme.lower() in ("http", "https") and host in ("github.com", "www.github.com"):
            segments = [segment for segment in parsed.path.split("/") if segment]
            if len(segments) >= 2 and ".." not in segments:
                repo = f"{segments[0]}/{segments[1]}"
                if re.fullmatch(_WAIT_REPO, repo, re.ASCII):
                    if repo.casefold() not in allowed_repos:
                        return None
                    rest = "/".join(segments[2:])
                    if parsed.fragment:
                        rest = f"{rest}#{parsed.fragment}" if rest else f"#{parsed.fragment}"
                    return {"repo": _clean(repo), "path": _clean(_scrub_cross_project(rest, allowed_repos))}
        return _clean(link)
    bare = _BARE_GITHUB_LINK.fullmatch(link)
    if bare is not None and bare.group("repo").casefold() not in allowed_repos:
        return None
    return _clean(_scrub_cross_project(link, allowed_repos))


def _publish_locator(locator: str, allowed_repos: frozenset[str]) -> dict[str, object] | str | None:
    match = _KNOWLEDGE_LOCATOR.fullmatch(locator)
    if match is not None:
        return {"kind": "claim", "id_hash": _id_hash(match.group("id")), "version": int(match.group("version"))}
    return _publish_link(locator, allowed_repos)


def _claim_visible(row: _ClaimRow, project_id: str | None) -> bool:
    if row.owner_id is not None:
        return False
    if row.scope_kind == "global":
        return row.project_id is None
    return row.scope_kind in PROJECT_SCOPES and project_id is not None and row.project_id == project_id


def _claim_query(row: _ClaimRow, scope: _TicketScope) -> ClaimResolutionQuery | None:
    repo = scope.repo if row.repo_key is None else scope.repo_by_key.get(row.repo_key)
    if repo is None:
        return None
    if row.scope_kind == "global":
        return ClaimResolutionQuery(requester_repo=repo, include_global=True)
    return ClaimResolutionQuery(
        requester_repo=repo,
        subsystems=() if row.subsystem is None else (row.subsystem,),
        initiative_id=row.initiative_id,
        ticket_id=row.ticket_id,
        include_global=False,
    )


def _resolve_scope(
    connection: sqlite3.Connection, registry: ProjectIdentityRegistry, query: ClaimResolutionQuery, now: float
) -> dict[str, tuple[str, str | None]]:
    project_id, _repo, _repo_key = _authorize_query(registry, query)
    sql, params = _build_read_query(project_id, query)
    result = resolve_claims(
        (_tuple_to_claim(row) for row in connection.execute(sql, params)),
        registry=registry,
        query=query,
        now=datetime.fromtimestamp(now, tz=timezone.utc),
    )
    outcomes: dict[str, tuple[str, str | None]] = {claim.claim_id: ("current", None) for claim in result.active}
    for item in result.withheld:
        superseded = item.reason is WithheldReason.SUPERSEDED and item.related_claim_ids
        successor = item.related_claim_ids[0] if superseded else None
        outcomes[item.claim.claim_id] = (WITHHELD_STATUS.get(item.reason, "unknown"), successor)
    return outcomes


def _resolve_claim(
    connection: sqlite3.Connection,
    row: _ClaimRow,
    scope: _TicketScope,
    now: float,
    cache: dict[ClaimResolutionQuery, dict[str, tuple[str, str | None]] | None],
) -> _Resolved:
    try:
        query = _claim_query(row, scope)
    except KnowledgeClaimError:
        query = None
    if query is None or scope.registry is None:
        return _Resolved("unknown", None, None)
    if query not in cache:
        try:
            cache[query] = _resolve_scope(connection, scope.registry, query, now)
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            cache[query] = None
    outcomes = cache[query]
    status, successor = ("unknown", None) if outcomes is None else outcomes.get(row.claim_id, ("unknown", None))
    return _Resolved(status, successor, query)


def _claim_provenance(row: _ClaimRow, allowed_repos: frozenset[str]) -> dict[str, object] | None:
    try:
        source = json.loads(row.source_json)
        revision = json.loads(row.revision_json)
        evidence = json.loads(row.evidence_json)
    except (TypeError, ValueError):
        return None
    if not (
        isinstance(source, Mapping)
        and isinstance(revision, Mapping)
        and isinstance(evidence, list)
        and all(isinstance(item, Mapping) for item in evidence)
    ):
        return None
    kept_evidence: list[dict[str, object]] = []
    for item in evidence:
        locator = _publish_locator(str(item.get("locator")), allowed_repos)
        if locator is not None:
            kept_evidence.append({"kind": _enum(item.get("kind"), EVIDENCE_KINDS), "locator": locator})
    version = revision.get("version")
    git_sha = revision.get("git_sha")
    revision_ref = revision.get("ref")
    return {
        "kind": "claim",
        "claim_key": _clean(_scrub_cross_project(row.claim_key, allowed_repos)),
        "scope": row.scope_kind,
        "authority": _enum(row.authority, CLAIM_AUTHORITIES),
        "source": {
            "kind": _enum(source.get("kind"), SOURCE_KINDS),
            "ref": _publish_locator(str(source.get("ref")), allowed_repos) or OTHER_PROJECT_MARK,
            "recorded_at": _clean(source.get("recorded_at"), 64),
        },
        "revision": {
            "version": version if isinstance(version, int) and not isinstance(version, bool) else None,
            "git_sha": _digest(git_sha) if isinstance(git_sha, str) else None,
            "ref": _clean(_scrub_cross_project(revision_ref, allowed_repos)) if isinstance(revision_ref, str) else None,
        },
        "evidence": kept_evidence[:MAX_EVIDENCE],
        "more_evidence": max(0, len(kept_evidence) - MAX_EVIDENCE),
    }


def _key_survives_scrub(claim_key: str) -> bool:
    return "[redacted" not in claim_key and OTHER_PROJECT_MARK not in claim_key


def _claim_correct(query: ClaimResolutionQuery, claim_key: str) -> dict[str, object]:
    flags = ["--repo", _clean(query.requester_repo)]
    for subsystem in query.subsystems:
        flags += ["--subsystem", _clean(subsystem)]
    if query.initiative_id is not None:
        flags += ["--initiative", _clean(query.initiative_id)]
    if query.ticket_id is not None:
        flags += ["--ticket", _clean(query.ticket_id)]
    if query.include_global:
        flags.append("--include-global")
    if _key_survives_scrub(claim_key):
        flags += ["--claim-key", claim_key]
    return {
        "via": "orch knowledge",
        "inspect": ["orch", "knowledge", "inspect", "--caller", "<caller>", *flags],
        "then": ["challenge", "supersede"],
    }


def _explain_claim(row: _ClaimRow | None, resolved: _Resolved | None, scope: _TicketScope) -> dict[str, object]:
    provenance = None if row is None else _claim_provenance(row, scope.repos)
    if resolved is None or provenance is None:
        return {"kind": "claim", "status": "unknown", "superseded_by": None, "provenance": None, "correct": None}
    query = resolved.query if resolved.status == "current" else None
    return {
        "kind": "claim",
        "status": resolved.status,
        "superseded_by": (
            None if resolved.superseded_by is None else {"kind": "claim", "id_hash": _id_hash(resolved.superseded_by)}
        ),
        "provenance": provenance,
        "correct": None if query is None else _claim_correct(query, str(provenance["claim_key"])),
    }


def _publish_fact(
    fact: KnowledgeFact, scope: _TicketScope, claims: Mapping[str, _ClaimRow], resolved: Mapping[str, _Resolved]
) -> dict[str, object] | None:
    anchor = _parse_anchor(fact.ref_id)
    if anchor is not None:
        repo, sha, path, line = anchor
        if repo.casefold() not in scope.repos:
            return None
        ref = _publish_anchor(repo, sha, path, line, scope.repos)
        explained: dict[str, object] = {
            "kind": "guidance",
            "status": "current",
            "superseded_by": None,
            "provenance": {"kind": "guidance", **ref},
            "correct": {"via": "pull-request", "repo": ref["repo"], "path": ref["path"], "line": line},
        }
    else:
        cid = fact.ref_id.removeprefix("claim:")
        row = claims.get(cid)
        if row is not None and not _claim_visible(row, scope.project_id):
            return None
        ref = {"kind": "claim", "id_hash": _id_hash(cid)}
        explained = _explain_claim(row, resolved.get(cid), scope)
    kept_links: list[dict[str, object] | str] = []
    for raw_link in fact.links:
        published = _publish_link(raw_link, scope.repos)
        if published is not None:
            kept_links.append(published)
    return {
        "ref": ref,
        "kind": explained.pop("kind"),
        "reason": _enum(fact.reason, KNOWLEDGE_REASONS),
        "snippet": _clean(_scrub_cross_project(fact.snippet, scope.repos), SNIPPET_LIMIT),
        "links": kept_links[:MAX_LINKS],
        "more_links": max(0, len(kept_links) - MAX_LINKS),
        **explained,
    }


def _decode_packet(kind: str, raw: object) -> tuple[str, str | None, KnowledgeContext | None]:
    if kind == "null":
        return "none", None, None
    if kind != "object" or not isinstance(raw, str):
        return "unavailable", "unreadable", None
    try:
        packet = read_knowledge(json.loads(raw))
    except (ValueError, TypeError):
        return "unavailable", "unreadable", None
    if packet is None:
        return "none", None, None
    return "available", None, packet


def _decode_row(
    detail_valid: object,
    rc_type: object,
    rc_k_type: object,
    rc_k: object,
    qa_k_type: object,
    qa_k: object,
) -> tuple[str, str | None, KnowledgeContext | None]:
    if not detail_valid:
        return "unavailable", "not-recorded", None
    if rc_type is not None:
        if rc_type == "null":
            if qa_k_type is None:
                return "unavailable", "not-recorded", None
        elif rc_type != "object":
            return "unavailable", "unreadable", None
        elif rc_k_type is not None:
            return _decode_packet(str(rc_k_type), rc_k)
        elif qa_k_type is None:
            return "unavailable", "not-recorded", None
    if qa_k_type is not None:
        return _decode_packet(str(qa_k_type), qa_k)
    return "unavailable", "not-recorded", None


def _job_entry(
    raw_job_id: str,
    action: str,
    state: str,
    reason: str | None,
    packet: KnowledgeContext | None,
    scope: _TicketScope,
    claims: Mapping[str, _ClaimRow],
    resolved: Mapping[str, _Resolved],
) -> dict[str, object]:
    job_id = _clean(raw_job_id[:8], 8)
    if packet is None:
        return {
            "job": job_id,
            "action": action,
            "state": state,
            "reason": reason,
            "fallback": None,
            "omitted": 0,
            "withheld": 0,
            "foreign": 0,
            "more": 0,
            "facts": [],
        }
    kept: list[dict[str, object]] = []
    foreign = 0
    for fact in packet.facts:
        published = _publish_fact(fact, scope, claims, resolved)
        if published is None:
            foreign += 1
        else:
            kept.append(published)
    return {
        "job": job_id,
        "action": action,
        "state": state,
        "reason": reason,
        "fallback": None if packet.fallback is None else _clean(packet.fallback),
        "omitted": max(0, int(packet.omitted)),
        "withheld": max(0, int(packet.withheld)),
        "foreign": foreign,
        "more": max(0, len(kept) - MAX_FACTS),
        "facts": kept[:MAX_FACTS],
    }


def ticket_knowledge(
    connection: sqlite3.Connection,
    keys: set[tuple[str, str]],
    tables: set[str],
    orch: OrchConfig | ProjectIdentityRegistry | None = None,
    *,
    registry: ProjectIdentityRegistry | None = None,
    actions: Iterable[str] | None = None,
    now: float | None = None,
) -> dict[tuple[str, str], dict[str, object]]:
    """Read bounded, scrubbed per-job supplied knowledge for each ticket key.

    Only `$.role_context.knowledge` and `$.knowledge` are extracted from `jobs.detail`;
    supplied claims are explained from `knowledge_claims` rows, read but never written.
    """
    if not keys or "jobs" not in tables:
        return {}
    if actions is None:
        from lib.dashboard import ACTIONS

        allowed_actions: tuple[str, ...] = tuple(ACTIONS)
    else:
        allowed_actions = tuple(actions)

    epoch.register(connection)
    resolved_registry = _project_registry(orch, registry)
    scope_cache: dict[str, _TicketScope] = {}
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(jobs)")}
    has_detail = "detail" in columns
    detail_select = (
        "CASE WHEN json_valid(detail) THEN 1 ELSE 0 END, "
        "CASE WHEN json_valid(detail) THEN json_type(detail, '$.role_context') END, "
        "CASE WHEN json_valid(detail) THEN json_type(detail, '$.role_context.knowledge') END, "
        "CASE WHEN json_valid(detail) THEN json_extract(detail, '$.role_context.knowledge') END, "
        "CASE WHEN json_valid(detail) THEN json_type(detail, '$.knowledge') END, "
        "CASE WHEN json_valid(detail) THEN json_extract(detail, '$.knowledge') END"
        if has_detail
        else "0, NULL, NULL, NULL, NULL, NULL"
    )

    rows_by_ticket: dict[tuple[str, str], list[tuple[str, str, str, str | None, KnowledgeContext | None]]] = {}
    claim_ids: set[str] = set()
    more_by_ticket: dict[tuple[str, str], int] = {}
    for (
        raw_id,
        raw_repo,
        raw_ticket,
        raw_action,
        detail_valid,
        rc_type,
        rc_k_type,
        rc_k,
        qa_k_type,
        qa_k,
    ) in connection.execute(
        f"SELECT jobs.id, jobs.repo, jobs.ticket_id, jobs.action, {detail_select} "
        f"FROM jobs ORDER BY {epoch.sql('jobs.created_at')} DESC, jobs.rowid DESC"
    ):
        repo = str(raw_repo)
        key = (repo.casefold(), str(raw_ticket))
        if key not in keys:
            continue
        rows = rows_by_ticket.setdefault(key, [])
        if len(rows) >= MAX_JOBS:
            more_by_ticket[key] = more_by_ticket.get(key, 0) + 1
            continue
        if key[0] not in scope_cache:
            scope_cache[key[0]] = _ticket_scope(repo, resolved_registry)
        state, reason, packet = _decode_row(detail_valid, rc_type, rc_k_type, rc_k, qa_k_type, qa_k)
        if packet is not None:
            claim_ids.update(
                fact.ref_id.removeprefix("claim:") for fact in packet.facts if _parse_anchor(fact.ref_id) is None
            )
        rows.append((str(raw_id), _enum(raw_action, allowed_actions), state, reason, packet))

    claims = _load_claims(connection, tables, claim_ids)
    at = time.time() if now is None else now
    cache: dict[ClaimResolutionQuery, dict[str, tuple[str, str | None]] | None] = {}
    snapshot: dict[tuple[str, str], dict[str, object]] = {}
    for key, rows in rows_by_ticket.items():
        scope = scope_cache[key[0]]
        resolved = {
            cid: _resolve_claim(connection, claims[cid], scope, at, cache)
            for *_head, packet in rows
            if packet is not None
            for cid in (fact.ref_id.removeprefix("claim:") for fact in packet.facts)
            if cid in claims and _claim_visible(claims[cid], scope.project_id)
        }
        snapshot[key] = {
            "jobs": [_job_entry(*row, scope, claims, resolved) for row in rows],
            "more": more_by_ticket.get(key, 0),
        }
    return snapshot
