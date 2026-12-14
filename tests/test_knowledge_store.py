import hashlib
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import knowledge_store, state_backup
from lib.commands.db import check_db_invariants
from lib.dispatch.schema import StateSchema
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
    KnowledgeClaim,
    SourceKind,
    UnauthorizedScopeError,
    WithheldReason,
    claim_id,
    supersede_claim,
)
from lib.project_identity import (
    ProjectIdentityRegistry,
    RepoKey,
    UnknownProjectError,
    UnknownRepoError,
    project_id,
)
from lib.queue import JobRequest, SQLiteJobQueue

KNOWLEDGE_OBJECTS = {
    ("table", "knowledge_schema"),
    ("table", "knowledge_claims"),
    ("index", "idx_knowledge_claims_scope"),
}
LOCK_BUDGET_SECONDS = 0.5


def populated_fixture(tmp_path: Path, *, jobs: int = 20, name: str = "orch.db") -> tuple[Path, StateSchema]:
    path = tmp_path / name
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    schema = StateSchema(state_path=path, connect=queue.connect)
    schema.initialize()
    queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="build",
            recipient="claude",
            source_comment_id="go-seed",
            timeout_seconds=5400,
        ),
        dedupe_key="seed:0",
    )
    with closing(sqlite3.connect(path)) as conn:
        knowledge_store.downgrade(conn)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(jobs)")]
        copied = ", ".join(
            {"id": "'job-' || n.value", "dedupe_key": "'seed:' || n.value"}.get(c, c) for c in columns
        )
        with conn:
            conn.execute(
                f"""
                INSERT INTO jobs ({", ".join(columns)})
                SELECT {copied} FROM jobs,
                    (WITH RECURSIVE s(value) AS (SELECT 1 UNION ALL SELECT value + 1 FROM s WHERE value < ?)
                     SELECT value FROM s) AS n
                """,
                (jobs - 1,),
            )
            conn.execute(
                "INSERT INTO handled_comments (repo, ticket_id, comment_id, outcome) "
                "VALUES ('owner/repo', '42', 'c1', 'handled')"
            )
            conn.execute(
                "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES ('owner/repo', '42', NULL)"
            )
    return path, schema


def unrelated_digest(conn: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    objects = conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE tbl_name NOT LIKE 'knowledge\\_%' ESCAPE '\\' "
        "ORDER BY type, name"
    ).fetchall()
    for kind, name, _table, sql in objects:
        digest.update(repr((kind, name, sql)).encode())
        if kind == "table" and not name.startswith("sqlite_"):
            rows = sorted(repr(tuple(row)) for row in conn.execute(f'SELECT * FROM "{name}"'))
            digest.update(repr((name, rows)).encode())
    return digest.hexdigest()


def knowledge_objects(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    return {
        (kind, name)
        for kind, name in conn.execute(
            "SELECT type, name FROM sqlite_master WHERE tbl_name LIKE 'knowledge\\_%' ESCAPE '\\' "
            "AND name NOT LIKE 'sqlite\\_autoindex\\_%' ESCAPE '\\'"
        )
    }


def test_upgrade_populated_fixture_twice_preserves_unrelated_state(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.schema_version(conn) == 0
        assert knowledge_objects(conn) == set()
        assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 20
        before = unrelated_digest(conn)

        assert knowledge_store.upgrade(conn) == knowledge_store.LATEST_VERSION
        assert knowledge_objects(conn) == KNOWLEDGE_OBJECTS
        assert unrelated_digest(conn) == before

        assert knowledge_store.upgrade(conn) == knowledge_store.LATEST_VERSION
        assert knowledge_objects(conn) == KNOWLEDGE_OBJECTS
        assert unrelated_digest(conn) == before

    schema.initialize()
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.schema_version(conn) == knowledge_store.LATEST_VERSION
        assert unrelated_digest(conn) == before


def test_downgrade_and_reupgrade_round_trip_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    with closing(sqlite3.connect(path)) as conn:
        before = unrelated_digest(conn)
        assert knowledge_objects(conn) == KNOWLEDGE_OBJECTS

    assert knowledge_store.main(["downgrade", "--db", str(path), "--to", "0"]) == 0
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.schema_version(conn) == 0
        assert knowledge_objects(conn) == set()
        assert unrelated_digest(conn) == before
        assert check_db_invariants(conn) == []

    assert knowledge_store.main(["downgrade", "--db", str(path), "--to", "0"]) == 0
    assert knowledge_store.main(["upgrade", "--db", str(path), "--to", "7"]) == 1
    assert knowledge_store.main(["status", "--db", str(tmp_path / "missing.db")]) == 1
    assert not (tmp_path / "missing.db").exists()
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.schema_version(conn) == 0
        assert knowledge_objects(conn) == set()

    assert knowledge_store.main(["upgrade", "--db", str(path)]) == 0
    assert knowledge_store.main(["status", "--db", str(path)]) == 0
    assert knowledge_store.main(["downgrade", "--db", str(path), "--to", "2"]) == 1
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.schema_version(conn) == knowledge_store.LATEST_VERSION
        assert knowledge_objects(conn) == KNOWLEDGE_OBJECTS
        assert unrelated_digest(conn) == before
    out = capsys.readouterr()
    assert f"knowledge schema version {knowledge_store.LATEST_VERSION}" in out.out
    assert "outside 0..1" in out.err


@pytest.mark.parametrize("name", ["case#1.db", "case?2.db", "case%201.db", "case 1.db"])
def test_cli_migrates_exactly_the_named_file(
    tmp_path: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path, schema = populated_fixture(tmp_path, name=name)
    schema.initialize()
    assert knowledge_store.main(["downgrade", "--db", str(path), "--to", "0"]) == 0
    with closing(sqlite3.connect(path)) as conn:
        before = unrelated_digest(conn)
    listing = sorted(os.listdir(tmp_path))

    def assert_version(version: int) -> None:
        with closing(sqlite3.connect(path)) as conn:
            assert knowledge_store.schema_version(conn) == version
            assert knowledge_objects(conn) == (KNOWLEDGE_OBJECTS if version else set())
            assert unrelated_digest(conn) == before
            assert check_db_invariants(conn) == []

    assert knowledge_store.main(["upgrade", "--db", str(path)]) == 0
    assert_version(knowledge_store.LATEST_VERSION)
    capsys.readouterr()
    assert knowledge_store.main(["status", "--db", str(path)]) == 0
    assert f"knowledge schema version {knowledge_store.LATEST_VERSION}" in capsys.readouterr().out
    assert knowledge_store.main(["downgrade", "--db", str(path), "--to", "0"]) == 0
    assert_version(0)
    assert knowledge_store.main(["upgrade", "--db", str(path)]) == 0
    assert_version(knowledge_store.LATEST_VERSION)
    assert sorted(os.listdir(tmp_path)) == listing


def test_cli_resolves_a_relative_encoded_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, _schema = populated_fixture(tmp_path, name="case#1.db")
    listing = sorted(os.listdir(tmp_path))
    monkeypatch.chdir(tmp_path)

    assert knowledge_store.main(["upgrade", "--db", "case#1.db"]) == 0
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.schema_version(conn) == knowledge_store.LATEST_VERSION
    assert sorted(os.listdir(tmp_path)) == listing


@pytest.mark.parametrize(
    ("name", "neighbor"),
    [("absent#1.db", "absent"), ("absent?1.db", "absent"), ("absent%201.db", "absent 1.db")],
)
@pytest.mark.parametrize("command", ["status", "upgrade", "downgrade"])
def test_cli_absent_path_leaves_neighbors_untouched(
    tmp_path: Path, name: str, neighbor: str, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    neighbor_path, _schema = populated_fixture(tmp_path, name=neighbor)
    neighbor_bytes = neighbor_path.read_bytes()
    listing = sorted(os.listdir(tmp_path))
    absent = tmp_path / name

    assert knowledge_store.main([command, "--db", str(absent)]) == 1

    err = capsys.readouterr().err
    assert err.startswith(f"error: {absent}: ")
    assert "No such file or directory" in err
    assert not absent.exists()
    assert neighbor_path.read_bytes() == neighbor_bytes
    assert sorted(os.listdir(tmp_path)) == listing


@pytest.mark.parametrize(
    "supplied", ["missing/../case%201.db", "loop/../case%201.db", "plain.db/../case%201.db"]
)
@pytest.mark.parametrize("command", ["status", "upgrade", "downgrade"])
def test_cli_unresolvable_path_does_not_reach_an_existing_db(
    tmp_path: Path, supplied: str, command: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    target, _schema = populated_fixture(tmp_path, name="case%201.db")
    knowledge_store.main(["upgrade", "--db", str(target)])
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "plain.db").write_bytes(b"")
    target_bytes = target.read_bytes()
    listing = sorted(os.listdir(tmp_path))
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()

    assert knowledge_store.main([command, "--db", supplied]) == 1

    assert capsys.readouterr().err.startswith(f"error: {supplied}: ")
    assert target.read_bytes() == target_bytes
    assert sorted(os.listdir(tmp_path)) == listing


def test_cli_waits_bounded_time_on_locked_db(tmp_path: Path) -> None:
    path, _schema = populated_fixture(tmp_path, name="case#1.db")
    with closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            knowledge_store.main(["upgrade", "--db", str(path)])
        elapsed = time.monotonic() - started
        holder.execute("ROLLBACK")
    assert 1.5 <= elapsed < 10


def test_a_failing_step_rolls_back_its_ddl_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, _schema = populated_fixture(tmp_path)
    broken = knowledge_store.Migration(
        version=1,
        up_sql=(*knowledge_store.MIGRATIONS[0].up_sql, "CREATE TABLE knowledge_claims (x)"),
        down_sql=knowledge_store.MIGRATIONS[0].down_sql,
    )
    monkeypatch.setattr(knowledge_store, "_BY_VERSION", {1: broken})
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            knowledge_store.upgrade(conn)
        assert not conn.in_transaction
        assert knowledge_store.schema_version(conn) == 0
        assert knowledge_objects(conn) == set()


def test_migrating_inside_an_open_transaction_is_refused(tmp_path: Path) -> None:
    path, _schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE jobs SET recipient = recipient")
        assert conn.in_transaction
        with pytest.raises(knowledge_store.KnowledgeMigrationError, match="open transaction"):
            knowledge_store.upgrade(conn)
        conn.rollback()
        assert knowledge_store.schema_version(conn) == 0


def test_migration_lock_time_bounded_with_busy_reader(tmp_path: Path) -> None:
    path, _schema = populated_fixture(tmp_path, jobs=5000)
    stop = threading.Event()
    reading = threading.Event()
    reads: list[float] = []
    errors: list[BaseException] = []

    def reader() -> None:
        conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        try:
            while not stop.is_set():
                conn.execute("BEGIN DEFERRED")
                assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 5000
                conn.execute("COMMIT")
                reads.append(time.perf_counter())
                reading.set()
        except BaseException as error:
            errors.append(error)
        finally:
            conn.close()

    thread = threading.Thread(target=reader)
    thread.start()
    timings: dict[str, float] = {}
    try:
        assert reading.wait(5)
        with closing(sqlite3.connect(path, timeout=2.0)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            for label, run in (
                ("upgrade 0->1", knowledge_store.upgrade),
                ("upgrade 1->1", knowledge_store.upgrade),
                ("downgrade 1->0", knowledge_store.downgrade),
                ("re-upgrade 0->1", knowledge_store.upgrade),
            ):
                started = time.perf_counter()
                run(conn)
                timings[label] = time.perf_counter() - started
        time.sleep(0.05)
    finally:
        stop.set()
        thread.join(10)

    gaps = [later - earlier for earlier, later in zip(reads, reads[1:])]
    print()
    for label, seconds in timings.items():
        print(f"{label}: {seconds * 1000:.2f} ms")
    print(f"reader: {len(reads)} reads, max gap {max(gaps) * 1000:.2f} ms")
    assert errors == []
    assert max(timings.values()) < LOCK_BUDGET_SECONDS
    assert max(gaps) < LOCK_BUDGET_SECONDS


def test_upgrade_at_latest_takes_no_write_lock(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(path, timeout=0.05)) as conn:
            assert knowledge_store.upgrade(conn) == knowledge_store.LATEST_VERSION
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                knowledge_store.downgrade(conn)
            assert knowledge_store.schema_version(conn) == knowledge_store.LATEST_VERSION
        writer.execute("ROLLBACK")


def set_version(path: Path, version: int) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE knowledge_schema SET version = ?", (version,))


def commit_after_first_read(monkeypatch: pytest.MonkeyPatch, concurrent) -> None:
    read = knowledge_store.schema_version
    calls = []

    def stale_then_concurrent(conn: sqlite3.Connection) -> int:
        version = read(conn)
        if not calls:
            calls.append(version)
            concurrent()
        return version

    monkeypatch.setattr(knowledge_store, "schema_version", stale_then_concurrent)


def test_a_version_outside_the_known_range_is_refused(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    set_version(path, knowledge_store.LATEST_VERSION + 1)
    with closing(sqlite3.connect(path)) as conn:
        for run in (knowledge_store.downgrade, knowledge_store.upgrade):
            with pytest.raises(knowledge_store.KnowledgeMigrationError, match="outside 0..1"):
                run(conn, to_version=0 if run is knowledge_store.downgrade else 1)
            assert not conn.in_transaction
        assert knowledge_objects(conn) == KNOWLEDGE_OBJECTS


def test_a_concurrent_advance_past_the_target_is_refused_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, _schema = populated_fixture(tmp_path)

    def newer_process() -> None:
        with closing(sqlite3.connect(path)) as other:
            knowledge_store.upgrade(other)
        set_version(path, knowledge_store.LATEST_VERSION + 1)

    commit_after_first_read(monkeypatch, newer_process)
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(knowledge_store.KnowledgeMigrationError, match="outside 0..1"):
            knowledge_store.upgrade(conn, to_version=1)
        assert not conn.in_transaction
        assert knowledge_objects(conn) == KNOWLEDGE_OBJECTS


def test_a_concurrent_downgrade_below_the_target_is_not_overshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = knowledge_store.MIGRATIONS[0]
    migrations = (
        base,
        knowledge_store.Migration(2, ("CREATE TABLE knowledge_two (x)",), ("DROP TABLE knowledge_two",)),
        knowledge_store.Migration(3, ("CREATE TABLE knowledge_three (x)",), ("DROP TABLE knowledge_three",)),
    )
    monkeypatch.setattr(knowledge_store, "MIGRATIONS", migrations)
    monkeypatch.setattr(knowledge_store, "LATEST_VERSION", 3)
    monkeypatch.setattr(knowledge_store, "_BY_VERSION", {m.version: m for m in migrations})
    path, _schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.upgrade(conn, to_version=3) == 3

    def other_downgrade() -> None:
        with closing(sqlite3.connect(path)) as other:
            knowledge_store.downgrade(other, to_version=1)

    commit_after_first_read(monkeypatch, other_downgrade)
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(knowledge_store.KnowledgeMigrationError, match="cannot downgrade from version 1 to 2"):
            knowledge_store.downgrade(conn, to_version=2)
        assert not conn.in_transaction
        assert knowledge_store.schema_version(conn) == 1
        assert knowledge_objects(conn) == KNOWLEDGE_OBJECTS


def test_reading_the_version_while_a_downgrade_drops_the_schema(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    dropped = []

    def drop_before_the_version_read(statement: str) -> None:
        if not dropped and "FROM knowledge_schema" in statement:
            dropped.append(statement)
            with closing(sqlite3.connect(path)) as other:
                knowledge_store.downgrade(other)

    with closing(sqlite3.connect(path)) as conn:
        conn.set_trace_callback(drop_before_the_version_read)
        assert knowledge_store.schema_version(conn) == 0
    assert dropped


def test_rollback_restore_moves_the_wal_and_shm_aside() -> None:
    doc = (Path(__file__).resolve().parents[1] / "docs/architecture/knowledge-store.md").read_text()
    restore = next(line for line in doc.splitlines() if "orch restore-db" in line)
    assert "<path>-wal" in restore and "<path>-shm" in restore


_T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
_T1 = _T0 + timedelta(hours=2)


def _claim(
    cid: str,
    *,
    project: str = "proj-alpha",
    ticket_id: str = "42",
    scope: ClaimScope | None = None,
    claim_key: str = "dispatch.retry_backoff",
    statement: str = "Retry backoff must stay capped at 30s.",
    authority: ClaimAuthority = ClaimAuthority.TICKET_DECISION,
    source_kind: SourceKind = "ticket_decision",
    recorded_at: datetime = _T0,
    expires_at: datetime | None = _T1,
    observed_at: datetime | None = _T0,
    supersedes: tuple[ClaimId, ...] = (),
) -> KnowledgeClaim:
    return KnowledgeClaim(
        claim_id=claim_id(cid),
        scope=scope or ClaimScope.for_ticket(project_id(project), ticket_id, repo_key=RepoKey("gh-100")),
        claim_key=claim_key,
        statement=statement,
        source=ClaimSource(
            kind=source_kind,
            actor="maxharris1",
            ref="acme/web#42:answer:a1:0",
            recorded_at=recorded_at,
            url="https://github.com/acme/web/issues/42#issuecomment-1",
        ),
        authority=authority,
        revision=ClaimRevision(
            version=1,
            git_sha="abcdef1234567",
            ref="main",
            content_hash="sha256:0123456789abcdef",
        ),
        evidence=(
            ClaimEvidence(
                kind="decision_record",
                locator="acme/web#42:answer:a1:0",
                summary="Keep retry backoff capped at 30s.",
                digest="sha256:fedcba9876543210",
                observed_at=observed_at,
            ),
        ),
        state=ClaimState.ACTIVE,
        expires_at=expires_at,
        supersedes=supersedes,
    )


def test_record_duplicate_observation_is_idempotent(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    store = knowledge_store.KnowledgeStore(path)
    claim = _claim("claim-1", supersedes=(claim_id("claim-0"),))

    assert store.record(claim) is True
    assert store.record(claim) is False

    plus_five = timezone(timedelta(hours=5))
    offset_copy = _claim(
        "claim-1",
        recorded_at=_T0.astimezone(plus_five),
        expires_at=_T1.astimezone(plus_five),
        observed_at=_T0.astimezone(plus_five),
        supersedes=(claim_id("claim-0"),),
    )
    assert store.record(offset_copy) is False

    fresh_id_copy = _claim("claim-2", supersedes=(claim_id("claim-0"),))
    assert store.record(fresh_id_copy) is False

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0] == 1
        row = conn.execute("SELECT * FROM knowledge_claims").fetchone()
        assert row is not None
        assert row["fingerprint"] == knowledge_store.claim_fingerprint(claim)
        assert row["recorded_at"] == claim.source.recorded_at.isoformat()
        assert knowledge_store._row_to_claim(row) == claim


def test_record_conflicting_body_same_id_rejected(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    tracked: list[tuple[bool, int]] = []

    class _TrackedConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.rollbacks = 0

        def execute(self, sql: str, parameters=()):  # type: ignore[override]
            if sql.strip().upper() == "ROLLBACK":
                self.rollbacks += 1
            return super().execute(sql, parameters)

        def rollback(self) -> None:
            self.rollbacks += 1
            super().rollback()

        def close(self) -> None:
            tracked.append((self.in_transaction, self.rollbacks))
            super().close()

    store = knowledge_store.KnowledgeStore(
        path,
        connect=lambda: sqlite3.connect(path, timeout=2.0, factory=_TrackedConnection),
    )
    original = _claim("claim-1", project="proj-alpha", ticket_id="42")
    assert store.record(original) is True

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        before = dict(conn.execute("SELECT * FROM knowledge_claims WHERE claim_id = 'claim-1'").fetchone())

    different_statement = _claim(
        "claim-1",
        project="proj-alpha",
        ticket_id="42",
        statement="Retry backoff must stay capped at 60s.",
    )
    with pytest.raises(DuplicateClaimError):
        store.record(different_statement)
    assert tracked[-1] == (False, 1)

    other_project = _claim("claim-1", project="proj-beta", ticket_id="42")
    with pytest.raises(DuplicateClaimError):
        store.record(other_project)
    assert tracked[-1] == (False, 1)

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0] == 1
        after = dict(conn.execute("SELECT * FROM knowledge_claims WHERE claim_id = 'claim-1'").fetchone())
        assert after == before
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()


def test_record_fails_closed_on_missing_schema_or_open_transaction(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    store = knowledge_store.KnowledgeStore(path)
    claim = _claim("claim-1")

    with pytest.raises(knowledge_store.KnowledgeMigrationError):
        store.record(claim)
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.schema_version(conn) == 0
        assert knowledge_objects(conn) == set()

    schema.initialize()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE jobs SET recipient = recipient")
        assert conn.in_transaction
        injected_store = knowledge_store.KnowledgeStore(path, connect=lambda: conn)
        with pytest.raises(knowledge_store.KnowledgeStoreError, match="open transaction"):
            injected_store.record(claim)
        assert conn.in_transaction
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0] == 0


@pytest.mark.parametrize(
    "connect_kwargs",
    [
        {},
        {"isolation_level": None},
        {"autocommit": True},
    ],
    ids=["default", "isolation_level_none", "autocommit_true"],
)
def test_record_persists_and_rolls_back_across_sqlite_modes(
    tmp_path: Path, connect_kwargs: dict[str, object]
) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    in_tx_at_close: list[bool] = []

    class _ModeConnection(sqlite3.Connection):
        def close(self) -> None:
            in_tx_at_close.append(self.in_transaction)
            super().close()

    store = knowledge_store.KnowledgeStore(
        path,
        connect=lambda: sqlite3.connect(path, factory=_ModeConnection, **connect_kwargs),
    )
    claim = _claim("claim-mode")

    first = store.record(claim)
    second = store.record(claim)
    with closing(sqlite3.connect(path)) as check:
        count = check.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0]

    assert (first, second, count) == (True, False, 1)
    assert in_tx_at_close == [False, False]

    with pytest.raises(DuplicateClaimError):
        store.record(_claim("claim-mode", statement="Conflicting statement."))
    assert in_tx_at_close[-1] is False

    with closing(sqlite3.connect(path)) as check:
        assert check.execute("SELECT COUNT(*) FROM knowledge_claims").fetchone()[0] == 1


def _assert_write_lock_available(
    path: Path,
    *,
    expected_version: int,
    expected_objects: set[tuple[str, str]],
) -> None:
    with closing(sqlite3.connect(path, timeout=0.0, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        try:
            assert knowledge_store.schema_version(other) == expected_version
            assert knowledge_objects(other) == expected_objects
        finally:
            if other.in_transaction:
                other.execute("ROLLBACK")


class _FailOnCommitConnection(sqlite3.Connection):
    def execute(self, sql: str, parameters=()):
        if sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("injected commit failure")
        return super().execute(sql, parameters)


class _NoopCommitConnection(sqlite3.Connection):
    def execute(self, sql: str, parameters=()):
        if sql.strip().upper() == "COMMIT":
            return self.cursor()
        return super().execute(sql, parameters)


_SUPPORTED_MODES = (
    pytest.param({}, id="default"),
    pytest.param({"isolation_level": None}, id="isolation_level_none"),
    pytest.param({"autocommit": True}, id="autocommit_true"),
)


@pytest.mark.parametrize("connect_kwargs", _SUPPORTED_MODES)
def test_migrate_persists_and_releases_lock_across_sqlite_modes(
    tmp_path: Path,
    connect_kwargs: dict[str, object],
) -> None:
    path, _schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as baseline:
        before = unrelated_digest(baseline)

    with closing(sqlite3.connect(path, **connect_kwargs)) as conn:
        assert knowledge_store.upgrade(conn) == knowledge_store.LATEST_VERSION
        assert not conn.in_transaction
        _assert_write_lock_available(
            path,
            expected_version=knowledge_store.LATEST_VERSION,
            expected_objects=KNOWLEDGE_OBJECTS,
        )
    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == knowledge_store.LATEST_VERSION
        assert knowledge_objects(reopened) == KNOWLEDGE_OBJECTS
        assert unrelated_digest(reopened) == before

    with closing(sqlite3.connect(path, **connect_kwargs)) as conn:
        assert knowledge_store.downgrade(conn, to_version=0) == 0
        assert not conn.in_transaction
        _assert_write_lock_available(path, expected_version=0, expected_objects=set())
    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == 0
        assert knowledge_objects(reopened) == set()
        assert unrelated_digest(reopened) == before


@pytest.mark.parametrize(
    ("commit_before_migrate", "direction"),
    [
        (False, "upgrade"),
        (False, "downgrade"),
        (True, "upgrade"),
        (True, "downgrade"),
    ],
    ids=["fresh_upgrade", "fresh_downgrade", "post_commit_upgrade", "post_commit_downgrade"],
)
def test_migrate_refuses_autocommit_false_before_mutation(
    tmp_path: Path,
    commit_before_migrate: bool,
    direction: str,
) -> None:
    path, schema = populated_fixture(tmp_path)
    if direction == "downgrade":
        schema.initialize()
    with closing(sqlite3.connect(path)) as baseline:
        expected_version = knowledge_store.schema_version(baseline)
        expected_objects = knowledge_objects(baseline)
        before = unrelated_digest(baseline)

    with closing(sqlite3.connect(path, autocommit=False)) as conn:
        if commit_before_migrate:
            conn.execute("COMMIT")
            assert not conn.in_transaction
        run = knowledge_store.upgrade if direction == "upgrade" else knowledge_store.downgrade
        with pytest.raises(knowledge_store.KnowledgeMigrationError, match=r"unsupported.*autocommit"):
            run(conn)
        assert conn.in_transaction is (not commit_before_migrate)
        if conn.in_transaction:
            conn.execute("ROLLBACK")

    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == expected_version
        assert knowledge_objects(reopened) == expected_objects
        assert unrelated_digest(reopened) == before


@pytest.mark.parametrize("bad_autocommit", [1, "custom"], ids=["int_one", "str_custom"])
def test_migrate_refuses_unrecognized_autocommit_value_before_mutation(
    tmp_path: Path,
    bad_autocommit: object,
) -> None:
    path, _schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as baseline:
        before = unrelated_digest(baseline)

    class _CustomAutocommitConnection(sqlite3.Connection):
        @property
        def autocommit(self) -> object:
            return bad_autocommit

    with closing(sqlite3.connect(path, factory=_CustomAutocommitConnection)) as conn:
        with pytest.raises(knowledge_store.KnowledgeMigrationError, match=r"unsupported.*autocommit"):
            knowledge_store.upgrade(conn)
        assert not conn.in_transaction

    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == 0
        assert knowledge_objects(reopened) == set()
        assert unrelated_digest(reopened) == before


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migrate_rolls_back_and_raises_if_commit_leaves_transaction_open(
    tmp_path: Path,
    direction: str,
) -> None:
    path, schema = populated_fixture(tmp_path)
    claim = _claim("claim-keep")
    if direction == "downgrade":
        schema.initialize()
        assert knowledge_store.KnowledgeStore(path).record(claim) is True
    with closing(sqlite3.connect(path)) as baseline:
        expected_version = knowledge_store.schema_version(baseline)
        expected_objects = knowledge_objects(baseline)
        before = unrelated_digest(baseline)

    with closing(sqlite3.connect(path, factory=_NoopCommitConnection)) as conn:
        run = knowledge_store.upgrade if direction == "upgrade" else knowledge_store.downgrade
        with pytest.raises(
            knowledge_store.KnowledgeMigrationError,
            match=r"remained open after COMMIT",
        ):
            run(conn)
        assert not conn.in_transaction
        _assert_write_lock_available(
            path,
            expected_version=expected_version,
            expected_objects=expected_objects,
        )

    with closing(sqlite3.connect(path)) as reopened:
        reopened.row_factory = sqlite3.Row
        assert knowledge_store.schema_version(reopened) == expected_version
        assert knowledge_objects(reopened) == expected_objects
        assert unrelated_digest(reopened) == before
        if direction == "downgrade":
            row = reopened.execute("SELECT * FROM knowledge_claims").fetchone()
            assert row is not None
            assert knowledge_store._row_to_claim(row) == claim


@pytest.mark.parametrize("connect_kwargs", _SUPPORTED_MODES)
@pytest.mark.parametrize("failure_phase", ["ddl", "commit"])
def test_upgrade_midway_failure_restores_state_and_releases_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connect_kwargs: dict[str, object],
    failure_phase: str,
) -> None:
    path, _schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as baseline:
        before = unrelated_digest(baseline)

    kwargs = dict(connect_kwargs)
    if failure_phase == "ddl":
        broken = knowledge_store.Migration(
            version=1,
            up_sql=(*knowledge_store.MIGRATIONS[0].up_sql, "CREATE TABLE knowledge_claims (x)"),
            down_sql=knowledge_store.MIGRATIONS[0].down_sql,
        )
        monkeypatch.setattr(knowledge_store, "_BY_VERSION", {1: broken})
        expected_match = "already exists"
    else:
        kwargs["factory"] = _FailOnCommitConnection
        expected_match = "injected commit failure"

    with closing(sqlite3.connect(path, **kwargs)) as conn:
        with pytest.raises(sqlite3.OperationalError, match=expected_match):
            knowledge_store.upgrade(conn)
        assert not conn.in_transaction
        _assert_write_lock_available(path, expected_version=0, expected_objects=set())

    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == 0
        assert knowledge_objects(reopened) == set()
        assert unrelated_digest(reopened) == before


@pytest.mark.parametrize("connect_kwargs", _SUPPORTED_MODES)
@pytest.mark.parametrize("failure_phase", ["ddl", "commit"])
def test_downgrade_midway_failure_restores_claims_and_releases_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connect_kwargs: dict[str, object],
    failure_phase: str,
) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    claim = _claim("claim-keep")
    assert knowledge_store.KnowledgeStore(path).record(claim) is True
    with closing(sqlite3.connect(path)) as baseline:
        before = unrelated_digest(baseline)

    kwargs = dict(connect_kwargs)
    if failure_phase == "ddl":
        broken = knowledge_store.Migration(
            version=1,
            up_sql=knowledge_store.MIGRATIONS[0].up_sql,
            down_sql=(*knowledge_store.MIGRATIONS[0].down_sql, "DROP TABLE nonexistent_knowledge_table"),
        )
        monkeypatch.setattr(knowledge_store, "_BY_VERSION", {1: broken})
        expected_match = "no such table"
    else:
        kwargs["factory"] = _FailOnCommitConnection
        expected_match = "injected commit failure"

    with closing(sqlite3.connect(path, **kwargs)) as conn:
        with pytest.raises(sqlite3.OperationalError, match=expected_match):
            knowledge_store.downgrade(conn, to_version=0)
        assert not conn.in_transaction
        _assert_write_lock_available(
            path,
            expected_version=knowledge_store.LATEST_VERSION,
            expected_objects=KNOWLEDGE_OBJECTS,
        )

    with closing(sqlite3.connect(path)) as reopened:
        reopened.row_factory = sqlite3.Row
        assert knowledge_store.schema_version(reopened) == knowledge_store.LATEST_VERSION
        assert knowledge_objects(reopened) == KNOWLEDGE_OBJECTS
        assert unrelated_digest(reopened) == before
        row = reopened.execute("SELECT * FROM knowledge_claims").fetchone()
        assert row is not None
        assert knowledge_store._row_to_claim(row) == claim


@pytest.mark.parametrize(
    ("connect_kwargs", "explicit_begin"),
    [
        ({}, False),
        ({"isolation_level": None}, True),
        ({"autocommit": True}, True),
        ({"autocommit": False}, False),
    ],
    ids=["default", "isolation_level_none", "autocommit_true", "autocommit_false"],
)
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("caller_finishes_with", ["COMMIT", "ROLLBACK"])
def test_migrate_preserves_caller_owned_transaction(
    tmp_path: Path,
    connect_kwargs: dict[str, object],
    explicit_begin: bool,
    direction: str,
    caller_finishes_with: str,
) -> None:
    path, schema = populated_fixture(tmp_path)
    if direction == "downgrade":
        schema.initialize()
    with closing(sqlite3.connect(path)) as baseline:
        expected_version = knowledge_store.schema_version(baseline)
        expected_objects = knowledge_objects(baseline)
        original_recipient = baseline.execute(
            "SELECT recipient FROM jobs WHERE id = 'job-1'"
        ).fetchone()[0]

    with closing(sqlite3.connect(path, **connect_kwargs)) as conn:
        if explicit_begin:
            conn.execute("BEGIN")
        conn.execute("UPDATE jobs SET recipient = 'caller-pending' WHERE id = 'job-1'")
        assert conn.in_transaction

        run = knowledge_store.upgrade if direction == "upgrade" else knowledge_store.downgrade
        with pytest.raises(knowledge_store.KnowledgeMigrationError):
            run(conn)

        assert conn.in_transaction
        assert (
            conn.execute("SELECT recipient FROM jobs WHERE id = 'job-1'").fetchone()[0]
            == "caller-pending"
        )
        with closing(sqlite3.connect(path)) as observer:
            assert (
                observer.execute("SELECT recipient FROM jobs WHERE id = 'job-1'").fetchone()[0]
                == original_recipient
            )
            assert knowledge_store.schema_version(observer) == expected_version
            assert knowledge_objects(observer) == expected_objects

        conn.execute(caller_finishes_with)
        assert not conn.in_transaction

    expected_recipient = "caller-pending" if caller_finishes_with == "COMMIT" else original_recipient
    with closing(sqlite3.connect(path)) as reopened:
        assert (
            reopened.execute("SELECT recipient FROM jobs WHERE id = 'job-1'").fetchone()[0]
            == expected_recipient
        )
        assert knowledge_store.schema_version(reopened) == expected_version
        assert knowledge_objects(reopened) == expected_objects


class _InterleavingConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.after_commit: Callable[[sqlite3.Connection], None] | None = None
        self.after_abort: Callable[[sqlite3.Connection], None] | None = None

    def execute(self, sql: str, parameters=()):  # type: ignore[override]
        was_in_transaction = self.in_transaction
        try:
            cursor = super().execute(sql, parameters)
        except sqlite3.Error:
            if was_in_transaction and not self.in_transaction and self.after_abort is not None:
                hook = self.after_abort
                self.after_abort = None
                hook(self)
            raise
        if sql.strip().upper() == "COMMIT" and self.after_commit is not None:
            hook = self.after_commit
            self.after_commit = None
            hook(self)
        return cursor


def _start_caller_tx_on_other_thread(conn: sqlite3.Connection) -> None:
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            assert not conn.in_transaction
            conn.execute("BEGIN")
            conn.execute("INSERT INTO caller VALUES (1)")
            assert conn.in_transaction
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []


@pytest.mark.parametrize("connect_kwargs", _SUPPORTED_MODES)
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migrate_preserves_caller_transaction_started_after_commit(
    tmp_path: Path,
    connect_kwargs: dict[str, object],
    direction: str,
) -> None:
    path, schema = populated_fixture(tmp_path)
    if direction == "downgrade":
        schema.initialize()
    with closing(sqlite3.connect(path)) as setup:
        setup.execute("CREATE TABLE caller (x INTEGER)")
        setup.commit()

    expected_version = knowledge_store.LATEST_VERSION if direction == "upgrade" else 0
    expected_objects = KNOWLEDGE_OBJECTS if direction == "upgrade" else set()

    with closing(
        sqlite3.connect(
            path,
            check_same_thread=False,
            factory=_InterleavingConnection,
            **connect_kwargs,
        )
    ) as conn:
        conn.after_commit = _start_caller_tx_on_other_thread
        run = knowledge_store.upgrade if direction == "upgrade" else knowledge_store.downgrade
        assert run(conn) == expected_version

        assert conn.in_transaction
        assert conn.execute("SELECT x FROM caller").fetchall() == [(1,)]
        with closing(sqlite3.connect(path)) as observer:
            assert knowledge_store.schema_version(observer) == expected_version
            assert knowledge_objects(observer) == expected_objects
            assert observer.execute("SELECT x FROM caller").fetchall() == []

        conn.execute("COMMIT")
        assert not conn.in_transaction

    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == expected_version
        assert knowledge_objects(reopened) == expected_objects
        assert reopened.execute("SELECT x FROM caller").fetchall() == [(1,)]


@pytest.mark.parametrize("connect_kwargs", _SUPPORTED_MODES)
def test_migrate_cleanup_preserves_caller_transaction_after_auto_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connect_kwargs: dict[str, object],
) -> None:
    path, _schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as setup:
        setup.execute("CREATE TABLE caller (x INTEGER)")
        setup.commit()

    broken = knowledge_store.Migration(
        version=1,
        up_sql=(
            *knowledge_store.MIGRATIONS[0].up_sql,
            "UPDATE OR ROLLBACK jobs SET id = 'job-1' WHERE id = 'job-2'",
        ),
        down_sql=knowledge_store.MIGRATIONS[0].down_sql,
    )
    monkeypatch.setattr(knowledge_store, "_BY_VERSION", {1: broken})

    with closing(
        sqlite3.connect(
            path,
            check_same_thread=False,
            factory=_InterleavingConnection,
            **connect_kwargs,
        )
    ) as conn:
        conn.after_abort = _start_caller_tx_on_other_thread
        with pytest.raises(sqlite3.IntegrityError):
            knowledge_store.upgrade(conn)

        assert conn.in_transaction
        assert conn.execute("SELECT x FROM caller").fetchall() == [(1,)]
        with closing(sqlite3.connect(path)) as observer:
            assert knowledge_store.schema_version(observer) == 0
            assert knowledge_objects(observer) == set()
            assert observer.execute("SELECT x FROM caller").fetchall() == []

        conn.execute("COMMIT")
        assert not conn.in_transaction

    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == 0
        assert knowledge_objects(reopened) == set()
        assert reopened.execute("SELECT x FROM caller").fetchall() == [(1,)]


def test_multistep_migrate_preserves_caller_transaction_opened_between_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migrations = (
        knowledge_store.MIGRATIONS[0],
        knowledge_store.Migration(2, ("CREATE TABLE knowledge_two (x)",), ("DROP TABLE knowledge_two",)),
    )
    monkeypatch.setattr(knowledge_store, "MIGRATIONS", migrations)
    monkeypatch.setattr(knowledge_store, "LATEST_VERSION", 2)
    monkeypatch.setattr(knowledge_store, "_BY_VERSION", {m.version: m for m in migrations})

    path, _schema = populated_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as setup:
        setup.execute("CREATE TABLE caller (x INTEGER)")
        setup.commit()

    with closing(
        sqlite3.connect(path, check_same_thread=False, factory=_InterleavingConnection)
    ) as conn:
        conn.after_commit = _start_caller_tx_on_other_thread
        with pytest.raises(knowledge_store.KnowledgeMigrationError, match="open transaction"):
            knowledge_store.upgrade(conn, to_version=2)

        assert conn.in_transaction
        assert conn.execute("SELECT x FROM caller").fetchall() == [(1,)]
        conn.execute("COMMIT")
        assert not conn.in_transaction

    with closing(sqlite3.connect(path)) as reopened:
        assert knowledge_store.schema_version(reopened) == 1
        assert reopened.execute("SELECT x FROM caller").fetchall() == [(1,)]


@pytest.mark.parametrize("connect_kwargs", _SUPPORTED_MODES)
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("sql_limit", [50, 20, 5], ids=["limit_50", "limit_20", "limit_5"])
def test_migrate_midway_sql_length_limit_restores_state_and_releases_lock(
    tmp_path: Path,
    connect_kwargs: dict[str, object],
    direction: str,
    sql_limit: int,
) -> None:
    path, schema = populated_fixture(tmp_path)
    claim = _claim("claim-keep")
    if direction == "downgrade":
        schema.initialize()
        assert knowledge_store.KnowledgeStore(path).record(claim) is True
    with closing(sqlite3.connect(path)) as baseline:
        expected_version = knowledge_store.schema_version(baseline)
        expected_objects = knowledge_objects(baseline)
        before = unrelated_digest(baseline)

    trigger = "CREATE TABLE knowledge_claims" if direction == "upgrade" else "DROP INDEX"

    class _SqlLimitConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters=()):  # type: ignore[override]
            cursor = super().execute(sql, parameters)
            if trigger in sql:
                self.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, sql_limit)
            return cursor

    with closing(sqlite3.connect(path, factory=_SqlLimitConnection, **connect_kwargs)) as conn:
        original_limit = conn.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH)
        run = knowledge_store.upgrade if direction == "upgrade" else knowledge_store.downgrade
        with pytest.raises(sqlite3.DataError):
            run(conn)
        assert conn.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH) == sql_limit
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, original_limit)
        assert not conn.in_transaction
        _assert_write_lock_available(
            path,
            expected_version=expected_version,
            expected_objects=expected_objects,
        )

    with closing(sqlite3.connect(path)) as reopened:
        reopened.row_factory = sqlite3.Row
        assert knowledge_store.schema_version(reopened) == expected_version
        assert knowledge_objects(reopened) == expected_objects
        assert unrelated_digest(reopened) == before
        if direction == "downgrade":
            row = reopened.execute("SELECT * FROM knowledge_claims").fetchone()
            assert row is not None
            assert knowledge_store._row_to_claim(row) == claim


def _registry() -> ProjectIdentityRegistry:
    reg = ProjectIdentityRegistry.empty().register_project("proj-alpha")
    reg = reg.bind_repo("proj-alpha", "acme/web", trusted_ref="main", repo_id="gh-100")
    reg = reg.bind_repo("proj-alpha", "acme/api", trusted_ref="main", repo_id="gh-101")
    reg = reg.register_project("proj-beta")
    reg = reg.bind_repo("proj-beta", "other/web", trusted_ref="main", repo_id="gh-200")
    return reg


def test_read_without_project_scope_rejected(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    registry = _registry()
    connect_calls = 0

    def recording_connect() -> sqlite3.Connection:
        nonlocal connect_calls
        connect_calls += 1
        return sqlite3.connect(path)

    store = knowledge_store.KnowledgeStore(path, connect=recording_connect)

    for query in (
        ClaimResolutionQuery(),
        ClaimResolutionQuery(ticket_id="42"),
        ClaimResolutionQuery(owner_id="maxharris1"),
        ClaimResolutionQuery(requester_repo="acme/web", project_id=project_id("proj-beta"), ticket_id="42"),
    ):
        with pytest.raises(UnauthorizedScopeError):
            store.read(query, registry=registry, now=_T0)

    with pytest.raises(UnknownProjectError):
        store.read(ClaimResolutionQuery(project_id=project_id("proj-unknown")), registry=registry, now=_T0)

    with pytest.raises(UnknownRepoError):
        store.read(ClaimResolutionQuery(requester_repo="ghost/repo"), registry=registry, now=_T0)

    assert connect_calls == 0

    missing = tmp_path / "missing.db"
    with pytest.raises(knowledge_store.KnowledgeStoreError):
        knowledge_store.KnowledgeStore(missing).read(
            ClaimResolutionQuery(project_id=project_id("proj-alpha")),
            registry=registry,
            now=_T0,
        )
    assert not missing.exists()

    unmigrated_dir = tmp_path / "unmigrated"
    unmigrated_dir.mkdir()
    unmigrated_path, _ = populated_fixture(unmigrated_dir)
    with pytest.raises(knowledge_store.KnowledgeMigrationError):
        knowledge_store.KnowledgeStore(unmigrated_path).read(
            ClaimResolutionQuery(project_id=project_id("proj-alpha")),
            registry=registry,
            now=_T0,
        )

    with closing(sqlite3.connect(path)) as open_conn:
        open_conn.execute("UPDATE jobs SET recipient = recipient")
        assert open_conn.in_transaction
        injected = knowledge_store.KnowledgeStore(path, connect=lambda: open_conn)
        with pytest.raises(knowledge_store.KnowledgeStoreError, match="open transaction"):
            injected.read(ClaimResolutionQuery(project_id=project_id("proj-alpha")), registry=registry, now=_T0)
        assert open_conn.in_transaction
        open_conn.rollback()

    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            result = knowledge_store.KnowledgeStore(path).read(
                ClaimResolutionQuery(project_id=project_id("proj-alpha")),
                registry=registry,
                now=_T0,
            )
            assert result.active == ()
            assert result.withheld == ()
        finally:
            writer.execute("ROLLBACK")


def test_read_rejects_second_project_with_same_ticket_id(tmp_path: Path) -> None:
    path, schema = populated_fixture(tmp_path)
    schema.initialize()
    registry = _registry()
    store = knowledge_store.KnowledgeStore(path)

    alpha = project_id("proj-alpha")
    beta = project_id("proj-beta")

    alpha_ticket = _claim(
        "claim-alpha-ticket",
        scope=ClaimScope.for_ticket(alpha, "42"),
        claim_key="dispatch.alpha_ticket",
        statement="Alpha ticket 42 rule.",
    )
    beta_ticket = _claim(
        "claim-beta-ticket",
        scope=ClaimScope.for_ticket(beta, "42"),
        claim_key="dispatch.beta_ticket",
        statement="Beta ticket 42 rule.",
    )
    alpha_project = _claim(
        "claim-alpha-project",
        scope=ClaimScope.for_project(alpha),
        claim_key="policy.alpha_project",
        statement="Alpha project rule.",
        authority=ClaimAuthority.APPROVED_INTENT,
        source_kind="approved_doc",
    )
    global_claim = _claim(
        "claim-global",
        scope=ClaimScope.for_global(),
        claim_key="policy.global_rule",
        statement="Global policy rule.",
        authority=ClaimAuthority.APPROVED_INTENT,
        source_kind="approved_doc",
    )
    alpha_personal = _claim(
        "claim-alpha-personal",
        scope=ClaimScope.for_personal("maxharris1", project_id=alpha),
        claim_key="pref.alpha_style",
        statement="Alpha personal preference.",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
        source_kind="agent_inference",
    )
    unscoped_personal = _claim(
        "claim-unscoped-personal",
        scope=ClaimScope.for_personal("maxharris1"),
        claim_key="pref.global_style",
        statement="Unscoped personal preference.",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
        source_kind="agent_inference",
    )
    beta_personal = _claim(
        "claim-beta-personal",
        scope=ClaimScope.for_personal("maxharris1", project_id=beta),
        claim_key="pref.beta_style",
        statement="Beta personal preference.",
        authority=ClaimAuthority.INFERRED_PREFERENCE,
        source_kind="agent_inference",
    )
    alpha_subsystem = _claim(
        "claim-alpha-subsystem",
        scope=ClaimScope.for_subsystem(alpha, "lib/dispatch"),
        claim_key="eng.dispatch_fact",
        statement="Dispatch subsystem fact.",
        authority=ClaimAuthority.VERIFIED_FACT,
        source_kind="test_proof",
    )
    alpha_other_subsystem = _claim(
        "claim-alpha-billing",
        scope=ClaimScope.for_subsystem(alpha, "lib/billing"),
        claim_key="eng.billing_fact",
        statement="Billing subsystem fact.",
        authority=ClaimAuthority.VERIFIED_FACT,
        source_kind="test_proof",
    )
    alpha_initiative = _claim(
        "claim-alpha-initiative",
        scope=ClaimScope.for_initiative(alpha, "P07"),
        claim_key="init.p07_goal",
        statement="Initiative P07 goal.",
        authority=ClaimAuthority.APPROVED_INTENT,
        source_kind="approved_doc",
    )
    web_key = registry.resolve_binding("acme/web").repo_key
    api_key = registry.resolve_binding("acme/api").repo_key
    alpha_web_local = _claim(
        "claim-alpha-web",
        scope=ClaimScope.for_ticket(alpha, "42", repo_key=web_key),
        claim_key="eng.web_local",
        statement="Web-repo local ticket rule.",
    )
    alpha_api_local = _claim(
        "claim-alpha-api",
        scope=ClaimScope.for_ticket(alpha, "42", repo_key=api_key),
        claim_key="eng.api_local",
        statement="API-repo local ticket rule.",
    )

    for claim in (
        alpha_ticket,
        beta_ticket,
        alpha_project,
        global_claim,
        alpha_personal,
        unscoped_personal,
        beta_personal,
        alpha_subsystem,
        alpha_other_subsystem,
        alpha_initiative,
        alpha_web_local,
        alpha_api_local,
    ):
        assert store.record(claim) is True

    alpha_res = store.read(
        ClaimResolutionQuery(project_id=alpha, ticket_id="42"),
        registry=registry,
        now=_T0,
    )
    assert {c.claim_id for c in alpha_res.active} == {
        claim_id("claim-alpha-ticket"),
        claim_id("claim-alpha-project"),
        claim_id("claim-global"),
    }
    all_alpha_ids = {c.claim_id for c in alpha_res.active} | {w.claim.claim_id for w in alpha_res.withheld}
    assert {claim_id("claim-beta-ticket"), claim_id("claim-beta-personal")}.isdisjoint(all_alpha_ids)
    assert {(w.claim.claim_id, w.reason, w.detail) for w in alpha_res.foreign} == {
        (claim_id("claim-alpha-web"), WithheldReason.FOREIGN, "foreign-repo"),
        (claim_id("claim-alpha-api"), WithheldReason.FOREIGN, "foreign-repo"),
    }

    with pytest.raises(UnauthorizedScopeError):
        store.read(
            ClaimResolutionQuery(requester_repo="acme/web", project_id=beta, ticket_id="42"),
            registry=registry,
            now=_T0,
        )

    beta_res = store.read(
        ClaimResolutionQuery(project_id=beta, ticket_id="42", include_global=False),
        registry=registry,
        now=_T0,
    )
    assert [c.claim_id for c in beta_res.active] == [claim_id("claim-beta-ticket")]
    assert beta_res.withheld == ()

    no_global = store.read(
        ClaimResolutionQuery(project_id=alpha, ticket_id="42", include_global=False),
        registry=registry,
        now=_T0,
    )
    assert {c.claim_id for c in no_global.active} == {
        claim_id("claim-alpha-ticket"),
        claim_id("claim-alpha-project"),
    }

    with_owner = store.read(
        ClaimResolutionQuery(
            requester_repo="acme/web",
            ticket_id="42",
            owner_id="maxharris1",
            subsystems=("lib/dispatch/verdict",),
            initiative_id="P07",
            include_global=False,
        ),
        registry=registry,
        now=_T0,
    )
    assert {c.claim_id for c in with_owner.active} == {
        claim_id("claim-alpha-ticket"),
        claim_id("claim-alpha-web"),
        claim_id("claim-alpha-project"),
        claim_id("claim-alpha-personal"),
        claim_id("claim-unscoped-personal"),
        claim_id("claim-alpha-subsystem"),
        claim_id("claim-alpha-initiative"),
    }
    assert {(w.claim.claim_id, w.detail) for w in with_owner.foreign} == {
        (claim_id("claim-alpha-api"), "foreign-repo"),
        (claim_id("claim-alpha-billing"), "foreign-subsystem"),
    }
    assert claim_id("claim-beta-personal") not in {
        c.claim_id for c in with_owner.active
    } | {w.claim.claim_id for w in with_owner.withheld}

    wrong_owner = store.read(
        ClaimResolutionQuery(project_id=alpha, owner_id="someone-else", include_global=False),
        registry=registry,
        now=_T0,
    )
    assert [c.claim_id for c in wrong_owner.active] == [claim_id("claim-alpha-project")]


def test_backup_restore_preserves_lineage(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    backup_path = tmp_path / "backup" / "orch.db"
    path, _schema = populated_fixture(state_dir)
    with closing(sqlite3.connect(path)) as conn:
        assert knowledge_store.upgrade(conn) == knowledge_store.LATEST_VERSION

    registry = _registry()
    web_key = registry.resolve_binding("acme/web").repo_key
    ticket_scope = ClaimScope.for_ticket(project_id("proj-alpha"), "42", repo_key=web_key)
    store = knowledge_store.KnowledgeStore(path)
    query = ClaimResolutionQuery(requester_repo="acme/web", ticket_id="42")

    c1_base = _claim(
        "claim-1",
        scope=ticket_scope,
        statement="Retry backoff capped at 15s.",
        recorded_at=_T0,
        expires_at=None,
    )
    c2_base = _claim(
        "claim-2",
        scope=ticket_scope,
        statement="Retry backoff capped at 30s.",
        recorded_at=_T0 + timedelta(minutes=10),
        expires_at=None,
    )
    c1, c2 = supersede_claim(c1_base, c2_base)
    c3 = _claim(
        "claim-3",
        scope=ticket_scope,
        statement="Retry backoff capped at 45s.",
        recorded_at=_T0 + timedelta(minutes=20),
        expires_at=None,
        supersedes=(claim_id("claim-2"),),
    )
    c_expired = _claim(
        "claim-expired",
        scope=ticket_scope,
        claim_key="dispatch.max_retries",
        statement="Max retries is 2.",
        recorded_at=_T0,
        expires_at=_T0 + timedelta(minutes=30),
    )
    claims = (c1, c2, c3, c_expired)
    fixed_now = _T1

    wal_path = Path(f"{path}-wal")
    shm_path = Path(f"{path}-shm")
    with closing(sqlite3.connect(path)) as holder:
        assert holder.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        for claim in claims:
            assert store.record(claim) is True
        assert wal_path.exists() and wal_path.stat().st_size > 0
        before = store.read(query, registry=registry, now=fixed_now)
        assert [c.claim_id for c in before.active] == [claim_id("claim-3")]
        assert {w.claim.claim_id for w in before.superseded} == {claim_id("claim-1"), claim_id("claim-2")}
        assert [w.claim.claim_id for w in before.expired] == [claim_id("claim-expired")]
        state_backup.backup(path, backup_path)

    path.unlink()
    wal_path.unlink(missing_ok=True)
    shm_path.unlink(missing_ok=True)
    state_backup.restore(backup_path, path)

    after = store.read(query, registry=registry, now=fixed_now)
    assert after == before
    for claim in claims:
        assert store.record(claim) is False
    with closing(sqlite3.connect(path)) as conn:
        assert check_db_invariants(conn) == []
