"""Reversible, versioned knowledge-store schema migrations in the state DB."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence, Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimEvidence,
    ClaimResolutionQuery,
    ClaimResolutionResult,
    ClaimRevision,
    ClaimScope,
    ClaimSource,
    ClaimState,
    DuplicateClaimError,
    KnowledgeClaim,
    _authorize_query,
    resolve_claims,
)
from lib.project_identity import ProjectId, ProjectIdentityRegistry


class KnowledgeMigrationError(RuntimeError):
    pass


class KnowledgeStoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    up_sql: tuple[str, ...]
    down_sql: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        up_sql=(
            """
            CREATE TABLE knowledge_claims (
                claim_id TEXT PRIMARY KEY,
                scope_kind TEXT NOT NULL,
                project_id TEXT,
                owner_id TEXT,
                subsystem TEXT,
                initiative_id TEXT,
                ticket_id TEXT,
                repo_key TEXT,
                claim_key TEXT NOT NULL,
                statement TEXT NOT NULL,
                authority TEXT NOT NULL,
                state TEXT NOT NULL,
                expires_at TEXT,
                superseded_by TEXT,
                source_json TEXT NOT NULL,
                revision_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                supersedes_json TEXT NOT NULL,
                fingerprint TEXT NOT NULL UNIQUE,
                recorded_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX idx_knowledge_claims_scope
            ON knowledge_claims (project_id, scope_kind, ticket_id)
            """,
        ),
        down_sql=(
            "DROP INDEX idx_knowledge_claims_scope",
            "DROP TABLE knowledge_claims",
        ),
    ),
)
LATEST_VERSION = MIGRATIONS[-1].version
_BY_VERSION = {migration.version: migration for migration in MIGRATIONS}
DEFAULT_BUSY_TIMEOUT_SECONDS = 2.0
_INSERT_CLAIM_SQL = """
    INSERT INTO knowledge_claims (
        claim_id, scope_kind, project_id, owner_id, subsystem, initiative_id,
        ticket_id, repo_key, claim_key, statement, authority, state, expires_at,
        superseded_by, source_json, revision_json, evidence_json, supersedes_json,
        fingerprint, recorded_at
    ) VALUES (
        :claim_id, :scope_kind, :project_id, :owner_id, :subsystem, :initiative_id,
        :ticket_id, :repo_key, :claim_key, :statement, :authority, :state, :expires_at,
        :superseded_by, :source_json, :revision_json, :evidence_json, :supersedes_json,
        :fingerprint, :recorded_at
    ) ON CONFLICT(fingerprint) DO NOTHING
"""
_SELECT_CLAIM_COLUMNS = (
    "claim_id, scope_kind, project_id, owner_id, subsystem, initiative_id, "
    "ticket_id, repo_key, claim_key, statement, authority, state, expires_at, "
    "superseded_by, source_json, revision_json, evidence_json, supersedes_json"
)


def _build_read_query(
    resolved_project_id: ProjectId,
    query: ClaimResolutionQuery,
) -> tuple[str, tuple[str, ...]]:
    select = f"SELECT {_SELECT_CLAIM_COLUMNS} FROM knowledge_claims WHERE "
    branches: list[str] = [f"{select}project_id = ? AND scope_kind = 'project'"]
    params: list[str] = [resolved_project_id]

    if query.ticket_id is not None:
        branches.append(f"{select}project_id = ? AND scope_kind = 'ticket' AND ticket_id = ?")
        params.extend((resolved_project_id, query.ticket_id))

    if query.subsystems:
        branches.append(f"{select}project_id = ? AND scope_kind = 'subsystem'")
        params.append(resolved_project_id)

    if query.initiative_id is not None:
        branches.append(f"{select}project_id = ? AND scope_kind = 'initiative' AND initiative_id = ?")
        params.extend((resolved_project_id, query.initiative_id))

    if query.owner_id is not None:
        branches.append(f"{select}project_id = ? AND scope_kind = 'personal' AND owner_id = ?")
        params.extend((resolved_project_id, query.owner_id))
        branches.append(f"{select}project_id IS NULL AND scope_kind = 'personal' AND owner_id = ?")
        params.append(query.owner_id)

    if query.include_global:
        branches.append(f"{select}project_id IS NULL AND scope_kind = 'global'")

    return " UNION ALL ".join(branches), tuple(params)


_SORTED_JSON_ENCODE = json.JSONEncoder(sort_keys=False, separators=(",", ":")).encode


def _iso(value: datetime) -> str:
    if value.tzinfo is timezone.utc:
        return value.isoformat()
    return value.astimezone(timezone.utc).isoformat()


def _claim_payload(claim: KnowledgeClaim) -> dict[str, Any]:
    return {
        "authority": claim.authority.value,
        "claim_key": claim.claim_key,
        "evidence": [
            {
                "digest": item.digest,
                "kind": item.kind,
                "locator": item.locator,
                "observed_at": None if item.observed_at is None else _iso(item.observed_at),
                "summary": item.summary,
            }
            for item in claim.evidence
        ],
        "expires_at": None if claim.expires_at is None else _iso(claim.expires_at),
        "revision": {
            "content_hash": claim.revision.content_hash,
            "git_sha": claim.revision.git_sha,
            "ref": claim.revision.ref,
            "version": claim.revision.version,
        },
        "scope": {
            "initiative_id": claim.scope.initiative_id,
            "kind": claim.scope.kind,
            "owner_id": claim.scope.owner_id,
            "project_id": claim.scope.project_id,
            "repo_key": claim.scope.repo_key,
            "subsystem": claim.scope.subsystem,
            "ticket_id": claim.scope.ticket_id,
        },
        "source": {
            "actor": claim.source.actor,
            "kind": claim.source.kind,
            "recorded_at": _iso(claim.source.recorded_at),
            "ref": claim.source.ref,
            "url": claim.source.url,
        },
        "state": claim.state.value,
        "statement": claim.statement,
        "superseded_by": claim.superseded_by,
        "supersedes": list(claim.supersedes),
    }


def claim_fingerprint(claim: KnowledgeClaim) -> str:
    """Return the SHA-256 hex digest of all semantic claim fields except claim_id."""
    return hashlib.sha256(_SORTED_JSON_ENCODE(_claim_payload(claim)).encode("utf-8")).hexdigest()


def _claim_columns(claim: KnowledgeClaim) -> dict[str, str | None]:
    payload = _claim_payload(claim)
    scope = payload["scope"]
    source = payload["source"]
    return {
        "claim_id": claim.claim_id,
        "scope_kind": scope["kind"],
        "project_id": scope["project_id"],
        "owner_id": scope["owner_id"],
        "subsystem": scope["subsystem"],
        "initiative_id": scope["initiative_id"],
        "ticket_id": scope["ticket_id"],
        "repo_key": scope["repo_key"],
        "claim_key": payload["claim_key"],
        "statement": payload["statement"],
        "authority": payload["authority"],
        "state": payload["state"],
        "expires_at": payload["expires_at"],
        "superseded_by": payload["superseded_by"],
        "source_json": _SORTED_JSON_ENCODE(source),
        "revision_json": _SORTED_JSON_ENCODE(payload["revision"]),
        "evidence_json": _SORTED_JSON_ENCODE(payload["evidence"]),
        "supersedes_json": _SORTED_JSON_ENCODE(payload["supersedes"]),
        "fingerprint": hashlib.sha256(_SORTED_JSON_ENCODE(payload).encode("utf-8")).hexdigest(),
        "recorded_at": source["recorded_at"],
    }


def _tuple_to_claim(row: Sequence[Any]) -> KnowledgeClaim:
    (
        raw_claim_id,
        scope_kind,
        raw_project_id,
        owner_id,
        subsystem,
        initiative_id,
        ticket_id,
        raw_repo_key,
        claim_key,
        statement,
        authority,
        state,
        expires_at,
        raw_superseded_by,
        source_json,
        revision_json,
        evidence_json,
        supersedes_json,
    ) = row
    source = json.loads(source_json)
    revision = json.loads(revision_json)
    evidence = json.loads(evidence_json)
    supersedes = () if supersedes_json == "[]" else tuple(json.loads(supersedes_json))
    return KnowledgeClaim(
        claim_id=raw_claim_id,
        scope=ClaimScope(
            kind=scope_kind,
            project_id=raw_project_id,
            owner_id=owner_id,
            subsystem=subsystem,
            initiative_id=initiative_id,
            ticket_id=ticket_id,
            repo_key=raw_repo_key,
        ),
        claim_key=claim_key,
        statement=statement,
        source=ClaimSource(
            kind=source["kind"],
            actor=source["actor"],
            ref=source["ref"],
            recorded_at=datetime.fromisoformat(source["recorded_at"]),
            url=source.get("url"),
        ),
        authority=ClaimAuthority(authority),
        revision=ClaimRevision(
            version=revision["version"],
            git_sha=revision.get("git_sha"),
            ref=revision.get("ref"),
            content_hash=revision.get("content_hash"),
        ),
        evidence=tuple(
            ClaimEvidence(
                kind=item["kind"],
                locator=item["locator"],
                summary=item["summary"],
                digest=item.get("digest"),
                observed_at=(
                    None if item.get("observed_at") is None else datetime.fromisoformat(item["observed_at"])
                ),
            )
            for item in evidence
        ),
        state=ClaimState(state),
        expires_at=None if expires_at is None else datetime.fromisoformat(expires_at),
        supersedes=supersedes,
        superseded_by=raw_superseded_by,
    )


def _row_claim_fingerprint(row: Sequence[Any]) -> str:
    (
        _cid,
        scope_kind,
        project_id,
        owner_id,
        subsystem,
        initiative_id,
        ticket_id,
        repo_key,
        claim_key,
        statement,
        authority,
        state,
        expires_at,
        superseded_by,
        source_json,
        revision_json,
        evidence_json,
        supersedes_json,
    ) = row
    scope_json = _SORTED_JSON_ENCODE(
        {
            "initiative_id": initiative_id,
            "kind": scope_kind,
            "owner_id": owner_id,
            "project_id": project_id,
            "repo_key": repo_key,
            "subsystem": subsystem,
            "ticket_id": ticket_id,
        }
    )
    payload_json = (
        f'{{"authority":{_SORTED_JSON_ENCODE(authority)},'
        f'"claim_key":{_SORTED_JSON_ENCODE(claim_key)},'
        f'"evidence":{evidence_json},'
        f'"expires_at":{_SORTED_JSON_ENCODE(expires_at)},'
        f'"revision":{revision_json},'
        f'"scope":{scope_json},'
        f'"source":{source_json},'
        f'"state":{_SORTED_JSON_ENCODE(state)},'
        f'"statement":{_SORTED_JSON_ENCODE(statement)},'
        f'"superseded_by":{_SORTED_JSON_ENCODE(superseded_by)},'
        f'"supersedes":{supersedes_json}}}'
    )
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _candidate_closure_rows(
    rows: list[Sequence[Any]],
    candidate_ids: AbstractSet[str],
) -> list[Sequence[Any]]:
    relevant_keys = {row[8] for row in rows if row[0] in candidate_ids}
    if not relevant_keys:
        return []
    relevant_ids = {row[0] for row in rows if row[8] in relevant_keys}
    edges: dict[str, list[str]] = {}
    for row in rows:
        sup_json = row[17]
        sup_by = row[13]
        if sup_json != "[]":
            cid = row[0]
            for target in json.loads(sup_json):
                edges.setdefault(cid, []).append(target)
                edges.setdefault(target, []).append(cid)
        if sup_by is not None:
            cid = row[0]
            edges.setdefault(cid, []).append(sup_by)
            edges.setdefault(sup_by, []).append(cid)
    if edges:
        stack = [cid for cid in relevant_ids if cid in edges]
        while stack:
            current = stack.pop()
            for neighbor in edges.get(current, ()):
                if neighbor not in relevant_ids:
                    relevant_ids.add(neighbor)
                    stack.append(neighbor)
    return [row for row in rows if row[0] in relevant_ids]


def _row_to_claim(row: sqlite3.Row | Mapping[str, Any]) -> KnowledgeClaim:
    return _tuple_to_claim(
        (
            row["claim_id"],
            row["scope_kind"],
            row["project_id"],
            row["owner_id"],
            row["subsystem"],
            row["initiative_id"],
            row["ticket_id"],
            row["repo_key"],
            row["claim_key"],
            row["statement"],
            row["authority"],
            row["state"],
            row["expires_at"],
            row["superseded_by"],
            row["source_json"],
            row["revision_json"],
            row["evidence_json"],
            row["supersedes_json"],
        )
    )


def _execute_cleanup_sql(conn: sqlite3.Connection, sql: str) -> None:
    needed = len(sql.encode("utf-8"))
    getlimit = getattr(conn, "getlimit", None)
    setlimit = getattr(conn, "setlimit", None)
    limit_const = getattr(sqlite3, "SQLITE_LIMIT_SQL_LENGTH", None)
    previous_limit: int | None = None
    if callable(getlimit) and callable(setlimit) and limit_const is not None:
        current = getlimit(limit_const)
        if 0 <= current < needed:
            previous_limit = setlimit(limit_const, needed)
    try:
        conn.execute(sql)
    finally:
        if previous_limit is not None:
            setlimit(limit_const, previous_limit)


def _owns_transaction(conn: sqlite3.Connection, savepoint: str) -> bool:
    if not conn.in_transaction:
        return False
    try:
        _execute_cleanup_sql(conn, f"ROLLBACK TO {savepoint}")
    except sqlite3.OperationalError as error:
        if f"no such savepoint: {savepoint}" in str(error):
            return False
        raise
    return True


@contextmanager
def _immediate_transaction(
    conn: sqlite3.Connection,
    *,
    error_cls: type[RuntimeError] = KnowledgeStoreError,
) -> Iterator[None]:
    savepoint = f"_knowledge_tx_{secrets.token_hex(8)}"
    conn.execute("BEGIN IMMEDIATE")
    savepoint_set = False
    try:
        conn.execute(f"SAVEPOINT {savepoint}")
        savepoint_set = True
        yield
        conn.execute("COMMIT")
        if _owns_transaction(conn, savepoint):
            _execute_cleanup_sql(conn, "ROLLBACK")
            raise error_cls("transaction remained open after COMMIT")
    except BaseException:
        if conn.in_transaction and (not savepoint_set or _owns_transaction(conn, savepoint)):
            _execute_cleanup_sql(conn, "ROLLBACK")
        raise


class KnowledgeStore:
    def __init__(
        self,
        path: Path | str,
        *,
        connect: Callable[[], sqlite3.Connection] | None = None,
    ) -> None:
        self.path = Path(path)
        self._connect_fn = connect

    def _connect(self) -> sqlite3.Connection:
        if self._connect_fn is not None:
            return self._connect_fn()
        conn = sqlite3.connect(self.path, timeout=DEFAULT_BUSY_TIMEOUT_SECONDS)
        conn.row_factory = sqlite3.Row
        return conn

    def _connect_readonly(self, *, row_factory: Any = sqlite3.Row) -> sqlite3.Connection:
        if self._connect_fn is not None:
            return self._connect_fn()
        try:
            conn = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=DEFAULT_BUSY_TIMEOUT_SECONDS,
            )
        except sqlite3.OperationalError as error:
            raise KnowledgeStoreError(f"cannot open knowledge store {self.path}: {error}") from error
        if row_factory is not None:
            conn.row_factory = row_factory
        return conn

    def read(
        self,
        query: ClaimResolutionQuery,
        *,
        registry: ProjectIdentityRegistry,
        now: datetime | None = None,
    ) -> ClaimResolutionResult:
        """Read and resolve claims for an authorized project scope without acquiring a write lock."""
        resolved_project_id, _repo, _repo_key = _authorize_query(registry, query)
        sql, params = _build_read_query(resolved_project_id, query)
        claims = self._read_claims(sql, params)
        return resolve_claims(claims, registry=registry, query=query, now=now)

    def _read_active_for_candidates(
        self,
        query: ClaimResolutionQuery,
        candidate_ids: AbstractSet[str],
        *,
        registry: ProjectIdentityRegistry,
        now: datetime | None = None,
    ) -> dict[str, tuple[KnowledgeClaim, str]]:
        resolved_project_id, _repo, _repo_key = _authorize_query(registry, query)
        if not candidate_ids:
            return {}
        sql, params = _build_read_query(resolved_project_id, query)
        rows = self._read_raw_rows(sql, params)
        kept_rows = _candidate_closure_rows(rows, candidate_ids)
        if not kept_rows:
            return {}
        row_by_id = {row[0]: row for row in kept_rows}
        claims = [_tuple_to_claim(row) for row in kept_rows]
        resolution = resolve_claims(claims, registry=registry, query=query, now=now)
        return {
            claim.claim_id: (claim, _row_claim_fingerprint(row_by_id[claim.claim_id]))
            for claim in resolution.active
            if claim.claim_id in candidate_ids
        }

    def all_claims(self) -> list[KnowledgeClaim]:
        """Export every stored claim, in claim_id order, for rebuilding derived indexes."""
        return self._read_claims(f"SELECT {_SELECT_CLAIM_COLUMNS} FROM knowledge_claims ORDER BY claim_id", ())

    def _read_raw_rows(self, sql: str, params: tuple[str, ...]) -> list[Sequence[Any]]:
        conn = self._connect_readonly(row_factory=None)
        if conn.in_transaction:
            raise KnowledgeStoreError("commit the open transaction before reading claims")
        try:
            conn.execute("BEGIN")
            try:
                version = schema_version(conn)
                if version != LATEST_VERSION:
                    raise KnowledgeMigrationError(
                        f"knowledge schema version {version} does not match expected {LATEST_VERSION}"
                    )
                return conn.execute(sql, params).fetchall()
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        finally:
            conn.close()

    def _read_claims(self, sql: str, params: tuple[str, ...]) -> list[KnowledgeClaim]:
        return [_tuple_to_claim(row) for row in self._read_raw_rows(sql, params)]

    def record(self, claim: KnowledgeClaim) -> bool:
        """Persist claim once; return False on duplicate observation, raise on conflicting claim_id."""
        columns = _claim_columns(claim)
        conn = self._connect()
        if conn.in_transaction:
            raise KnowledgeStoreError("commit the open transaction before recording a claim")
        try:
            with _immediate_transaction(conn):
                version = schema_version(conn)
                if version != LATEST_VERSION:
                    raise KnowledgeMigrationError(
                        f"knowledge schema version {version} does not match expected {LATEST_VERSION}"
                    )
                existing = conn.execute(
                    "SELECT fingerprint FROM knowledge_claims WHERE claim_id = ?",
                    (columns["claim_id"],),
                ).fetchone()
                if existing is not None:
                    if existing[0] == columns["fingerprint"]:
                        return False
                    raise DuplicateClaimError(
                        f"claim_id {claim.claim_id!r} already exists with a different fingerprint"
                    )
                cursor = conn.execute(_INSERT_CLAIM_SQL, columns)
                return cursor.rowcount == 1
        finally:
            conn.close()


def schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT version FROM knowledge_schema WHERE id = 1").fetchone()
    except sqlite3.OperationalError as error:
        if "no such table: knowledge_schema" not in str(error):
            raise
        return 0
    return 0 if row is None else int(row[0])


def upgrade(conn: sqlite3.Connection, *, to_version: int = LATEST_VERSION) -> int:
    return _migrate(conn, to_version, upward=True)


def downgrade(conn: sqlite3.Connection, *, to_version: int = 0) -> int:
    return _migrate(conn, to_version, upward=False)


def _check_migration_connection(conn: sqlite3.Connection) -> None:
    legacy = getattr(sqlite3, "LEGACY_TRANSACTION_CONTROL", None)
    autocommit = getattr(conn, "autocommit", legacy)
    if autocommit is not True and autocommit != legacy:
        raise KnowledgeMigrationError(
            f"unsupported sqlite autocommit mode {autocommit!r}; use default or autocommit=True"
        )
    if conn.in_transaction:
        raise KnowledgeMigrationError("commit the open transaction before migrating")


def _migrate(conn: sqlite3.Connection, target: int, *, upward: bool) -> int:
    _check_migration_connection(conn)
    if not 0 <= target <= LATEST_VERSION:
        raise KnowledgeMigrationError(f"version {target} is outside 0..{LATEST_VERSION}")
    current = _checked_version(conn, target, upward=upward)
    while current != target:
        _check_migration_connection(conn)
        with _immediate_transaction(conn, error_cls=KnowledgeMigrationError):
            current = _checked_version(conn, target, upward=upward)
            if current != target:
                _step(conn, current, upward=upward)
                current += 1 if upward else -1
    return current


def _checked_version(conn: sqlite3.Connection, target: int, *, upward: bool) -> int:
    current = schema_version(conn)
    if not 0 <= current <= LATEST_VERSION:
        raise KnowledgeMigrationError(f"knowledge schema version {current} is outside 0..{LATEST_VERSION}")
    if upward and current > target or not upward and current < target:
        direction = "upgrade" if upward else "downgrade"
        raise KnowledgeMigrationError(f"cannot {direction} from version {current} to {target}")
    return current


def _step(conn: sqlite3.Connection, current: int, *, upward: bool) -> None:
    if upward:
        migration = _BY_VERSION[current + 1]
        statements = migration.up_sql
        new_version = migration.version
    else:
        statements = _BY_VERSION[current].down_sql
        new_version = current - 1
    for statement in statements:
        conn.execute(statement)
    if new_version == 0:
        conn.execute("DROP TABLE knowledge_schema")
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_schema (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            version INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO knowledge_schema (id, version) VALUES (1, ?) "
        "ON CONFLICT (id) DO UPDATE SET version = excluded.version",
        (new_version,),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lib.knowledge_store")
    parser.add_argument("command", choices=("upgrade", "downgrade", "status"))
    parser.add_argument("--db", required=True)
    parser.add_argument("--to", type=int)
    args = parser.parse_args(argv)
    try:
        literal = os.stat(args.db)
        path = Path(args.db).resolve(strict=True)
        if not os.path.samestat(literal, path.stat()):
            raise FileNotFoundError(f"resolves to a different file: {path}")
    except (OSError, RuntimeError) as error:
        print(f"error: {args.db}: {error}", file=sys.stderr)
        return 1
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=2.0)
    except sqlite3.OperationalError as error:
        print(f"error: {args.db}: {error}", file=sys.stderr)
        return 1
    try:
        if args.command == "status":
            version = schema_version(conn)
        elif args.command == "upgrade":
            version = upgrade(conn, to_version=LATEST_VERSION if args.to is None else args.to)
        else:
            version = downgrade(conn, to_version=0 if args.to is None else args.to)
    except KnowledgeMigrationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"knowledge schema version {version} (latest {LATEST_VERSION})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
