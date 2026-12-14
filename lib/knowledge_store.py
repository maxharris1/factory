"""Reversible, versioned knowledge-store schema migrations in the state DB."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass


class KnowledgeMigrationError(RuntimeError):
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


def _migrate(conn: sqlite3.Connection, target: int, *, upward: bool) -> int:
    if conn.in_transaction:
        raise KnowledgeMigrationError("commit the open transaction before migrating")
    if not 0 <= target <= LATEST_VERSION:
        raise KnowledgeMigrationError(f"version {target} is outside 0..{LATEST_VERSION}")
    current = _checked_version(conn, target, upward=upward)
    while current != target:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _checked_version(conn, target, upward=upward)
            if current != target:
                _step(conn, current, upward=upward)
                current += 1 if upward else -1
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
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
        conn = sqlite3.connect(f"file:{args.db}?mode=rw", uri=True, timeout=2.0)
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
