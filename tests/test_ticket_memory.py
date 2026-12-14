from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from lib import knowledge_store, state_backup
from lib.commands.db import check_db_invariants
from lib.dispatch.schema import StateSchema
from lib.knowledge_claims import ClaimScope, ClaimState, DuplicateClaimError, KnowledgeClaim
from lib.knowledge_store import KnowledgeMigrationError, KnowledgeStore
from lib.project_identity import ProjectIdentityRegistry, UnknownRepoError
from lib.queue import SQLiteJobQueue
from lib.ticket_memory import (
    VERSION,
    AcceptedHandoff,
    Entry,
    Note,
    TicketMemory,
    claims_from_handoff,
    read_record,
    recall,
    record,
    to_record,
)

HEAD_A = "a" * 40
HEAD_B = "b" * 40
ACCEPTED = datetime(2026, 1, 1, tzinfo=timezone.utc)
HANDOFF = AcceptedHandoff("101", "builder", "https://github.com/acme/web/pull/7#issuecomment-101", ACCEPTED, HEAD_A)
NOTES = (
    Note("observation", "The parser drops empty rows"),
    Note("failed-approach", "Trimming whitespace lost quoted spaces"),
    Note("next-check", "Try a quoted newline"),
)


@pytest.fixture
def store(tmp_path: Path) -> KnowledgeStore:
    path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    StateSchema(state_path=path, connect=queue.connect).initialize()
    return KnowledgeStore(path)


@pytest.fixture
def registry() -> ProjectIdentityRegistry:
    reg = ProjectIdentityRegistry.empty().register_project("proj-alpha").register_project("proj-beta")
    reg = reg.bind_repo("proj-alpha", "acme/web", repo_id="gh-100")
    reg = reg.bind_repo("proj-alpha", "acme/api", repo_id="gh-101")
    return reg.bind_repo("proj-beta", "other/web", repo_id="gh-200")


@pytest.mark.parametrize("partial", [False, True])
def test_replaying_an_accepted_handoff_adds_nothing(
    store: KnowledgeStore, registry: ProjectIdentityRegistry, partial: bool
) -> None:
    claims = claims_from_handoff(registry, "acme/web", "7", HANDOFF, NOTES)
    if partial:
        assert record(store, claims[:2]) == 2
    assert record(store, claims) == (1 if partial else 3)
    before = recall(store, registry, "acme/web", "7", head=HEAD_A)
    assert before.entries == tuple(
        Entry(note.kind, note.text, HEAD_A, "builder", HANDOFF.url, ACCEPTED, "101", i, False)
        for i, note in enumerate(NOTES)
    )
    replay = claims_from_handoff(registry, "acme/web", "7", HANDOFF, NOTES)
    assert record(store, replay) == 0
    assert recall(store, registry, "acme/web", "7", head=HEAD_A) == before


def test_edited_accepted_handoff_is_refused(store: KnowledgeStore, registry: ProjectIdentityRegistry) -> None:
    record(store, claims_from_handoff(registry, "acme/web", "7", HANDOFF, NOTES))
    before = recall(store, registry, "acme/web", "7", head=HEAD_A)
    edited = (*NOTES[:2], Note("next-check", "Skip the newline case"))
    with pytest.raises(DuplicateClaimError):
        record(store, claims_from_handoff(registry, "acme/web", "7", HANDOFF, edited))
    assert recall(store, registry, "acme/web", "7", head=HEAD_A) == before


def test_new_head_marks_proof_stale_and_keeps_history(store: KnowledgeStore, registry: ProjectIdentityRegistry) -> None:
    notes = (Note("proof", "Parser tests passed"), *NOTES, Note("decision", "Keep quoted spaces"))
    record(store, claims_from_handoff(registry, "acme/web", "7", HANDOFF, notes))
    original = recall(store, registry, "acme/web", "7", head=HEAD_A)
    assert [(e.kind, e.text, e.head, e.stale) for e in original.entries] == [
        (n.kind, n.text, HEAD_A, False) for n in notes
    ]
    assert recall(store, registry, "acme/web", "7", head=HEAD_A[:7]).entries == original.entries
    moved = recall(store, registry, "acme/web", "7", head=HEAD_B)
    assert moved.entries == (replace(original.entries[0], stale=True), *original.entries[1:])
    assert recall(store, registry, "acme/web", "7", head=HEAD_A) == original

    later = replace(
        HANDOFF,
        comment_id="100",
        url=HANDOFF.url.replace("101", "100"),
        accepted_at=ACCEPTED + timedelta(seconds=1),
        head=HEAD_B,
    )
    record(store, claims_from_handoff(registry, "acme/web", "7", later, notes[:1]))
    entries = recall(store, registry, "acme/web", "7", head=HEAD_B).entries
    assert entries[:-1] == moved.entries
    assert (entries[-1].kind, entries[-1].head, entries[-1].stale) == ("proof", HEAD_B, False)


def test_simultaneous_handoffs_keep_comment_and_note_order(
    store: KnowledgeStore, registry: ProjectIdentityRegistry
) -> None:
    for comment_id in ("102", "101"):
        source = replace(HANDOFF, comment_id=comment_id, url=HANDOFF.url.replace("101", comment_id))
        record(store, claims_from_handoff(registry, "acme/web", "7", source, NOTES[:2]))
    entries = recall(store, registry, "acme/web", "7", head=None).entries
    assert [(e.comment_id, e.position) for e in entries] == [("101", 0), ("101", 1), ("102", 0), ("102", 1)]


def test_projects_cannot_read_each_others_entries(store: KnowledgeStore, registry: ProjectIdentityRegistry) -> None:
    alpha = claims_from_handoff(registry, "acme/web", "7", HANDOFF, NOTES)
    other = replace(HANDOFF, url="https://github.com/other/web/pull/7#issuecomment-101")
    beta = claims_from_handoff(registry, "other/web", "7", other, [Note("decision", "Beta only")])
    assert all(c.scope.project_id == "proj-beta" for c in beta)
    assert record(store, (*alpha, *beta)) == 4
    web = recall(store, registry, "acme/web", "7", head=HEAD_A)
    assert [e.text for e in web.entries] == [n.text for n in NOTES]
    assert [e.text for e in recall(store, registry, "other/web", "7", head=HEAD_A).entries] == ["Beta only"]
    assert not recall(store, registry, "acme/api", "7", head=HEAD_A).entries
    assert not recall(store, registry, "acme/web", "8", head=HEAD_A).entries
    with pytest.raises(UnknownRepoError):
        recall(store, registry, "unknown/web", "7", head=HEAD_A)
    renamed = registry.rename_repo("acme/web", "acme/site")
    assert recall(store, renamed, "acme/site", "7", head=HEAD_A) == web
    assert record(store, claims_from_handoff(renamed, "acme/site", "7", HANDOFF, NOTES)) == 0


def test_recall_ignores_unrelated_and_inactive_claims(store: KnowledgeStore, registry: ProjectIdentityRegistry) -> None:
    one, two, three = claims_from_handoff(registry, "acme/web", "7", HANDOFF, NOTES)
    project = ClaimScope.for_project(registry.resolve_project_id("acme/web"))
    record(
        store,
        (
            replace(one, claim_key="other.notes"),
            replace(two, scope=project),
            replace(three, state=ClaimState.REVOKED),
        ),
    )
    assert not recall(store, registry, "acme/web", "7", head=HEAD_A).entries


def test_handoff_bounds_and_missing_head(registry: ProjectIdentityRegistry) -> None:
    handoff = replace(HANDOFF, head=None)
    assert len(claims_from_handoff(registry, "acme/web", "7", handoff, NOTES[:1] * 20)) == 20
    with pytest.raises(ValueError, match="20"):
        claims_from_handoff(registry, "acme/web", "7", handoff, NOTES * 7)
    with pytest.raises(ValueError, match="head"):
        claims_from_handoff(registry, "acme/web", "7", handoff, [Note("proof", "Tests passed")])


def _init_state_db(path: Path) -> KnowledgeStore:
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    StateSchema(state_path=path, connect=queue.connect).initialize()
    return KnowledgeStore(path)


def _multi_handoff_claims(registry: ProjectIdentityRegistry) -> tuple[KnowledgeClaim, ...]:
    handoff_102 = replace(HANDOFF, comment_id="102", url=HANDOFF.url.replace("101", "102"))
    handoff_101 = HANDOFF
    handoff_103 = replace(
        HANDOFF,
        comment_id="103",
        url=HANDOFF.url.replace("101", "103"),
        accepted_at=ACCEPTED + timedelta(seconds=10),
        head=HEAD_B,
    )
    return (
        *claims_from_handoff(
            registry,
            "acme/web",
            "7",
            handoff_102,
            (Note("observation", "The parser drops empty rows"), Note("failed-approach", "Trimming lost spaces")),
        ),
        *claims_from_handoff(
            registry,
            "acme/web",
            "7",
            handoff_101,
            (Note("proof", "Head A parser tests passed"), Note("decision", "Preserve quoted spaces")),
        ),
        *claims_from_handoff(
            registry,
            "acme/web",
            "7",
            handoff_103,
            (Note("next-check", "Test quoted newlines"), Note("proof", "Head B parser tests passed")),
        ),
    )


def test_restore_from_rolling_and_weekly_snapshots_keeps_order(
    tmp_path: Path, registry: ProjectIdentityRegistry
) -> None:
    db_path = tmp_path / "live" / "orch.db"
    db_path.parent.mkdir()
    store = _init_state_db(db_path)
    claims = _multi_handoff_claims(registry)
    rolling = tmp_path / "rolling" / "orch.db"
    weekly_dir = tmp_path / "weekly"
    weekly_dir.mkdir()
    wal_path = Path(f"{db_path}-wal")

    with closing(sqlite3.connect(db_path)) as holder:
        assert holder.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert record(store, claims) == len(claims)
        assert wal_path.exists() and wal_path.stat().st_size > 0
        original = recall(store, registry, "acme/web", "7", head=HEAD_B)
        assert [(e.comment_id, e.position, e.kind, e.head, e.stale) for e in original.entries] == [
            ("101", 0, "proof", HEAD_A, True),
            ("101", 1, "decision", HEAD_A, False),
            ("102", 0, "observation", HEAD_A, False),
            ("102", 1, "failed-approach", HEAD_A, False),
            ("103", 0, "next-check", HEAD_B, False),
            ("103", 1, "proof", HEAD_B, False),
        ]
        original_packet = to_record(original)
        state_backup.backup(db_path, rolling)
        weekly = state_backup.weekly_snapshot(db_path, weekly_dir, ACCEPTED + timedelta(days=1))

    for name, snapshot in (("rolling", rolling), ("weekly", weekly)):
        restored_db = tmp_path / f"restored-{name}" / "orch.db"
        restored_db.parent.mkdir()
        state_backup.restore(snapshot, restored_db)
        restored_store = KnowledgeStore(restored_db)
        recalled = recall(restored_store, registry, "acme/web", "7", head=HEAD_B)
        assert recalled == original
        assert to_record(recalled) == original_packet
        assert record(restored_store, claims) == 0
        with closing(sqlite3.connect(restored_db)) as conn:
            assert check_db_invariants(conn) == []


def test_restore_of_a_pre_memory_snapshot_is_empty_not_broken(
    tmp_path: Path, registry: ProjectIdentityRegistry
) -> None:
    db_path = tmp_path / "live" / "orch.db"
    db_path.parent.mkdir()
    _init_state_db(db_path)
    rolling = tmp_path / "rolling" / "orch.db"
    weekly_dir = tmp_path / "weekly"
    weekly_dir.mkdir()
    state_backup.backup(db_path, rolling)
    weekly = state_backup.weekly_snapshot(db_path, weekly_dir, ACCEPTED + timedelta(days=1))

    binding = registry.resolve_binding("acme/web")
    expected_empty = TicketMemory(binding.project_id, binding.repo_key, "7", HEAD_A, ())
    for name, snapshot in (("rolling", rolling), ("weekly", weekly)):
        restored_db = tmp_path / f"restored-{name}" / "orch.db"
        restored_db.parent.mkdir()
        state_backup.restore(snapshot, restored_db)
        recalled = recall(KnowledgeStore(restored_db), registry, "acme/web", "7", head=HEAD_A)
        assert recalled == expected_empty
        assert read_record(json.loads(json.dumps(to_record(recalled)))) == expected_empty
        with closing(sqlite3.connect(restored_db)) as conn:
            assert check_db_invariants(conn) == []


def test_recording_memory_leaves_the_schema_unchanged(
    tmp_path: Path, registry: ProjectIdentityRegistry
) -> None:
    db_path = tmp_path / "orch.db"
    store = _init_state_db(db_path)
    schema_query = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
    with closing(sqlite3.connect(db_path)) as conn:
        before_schema = conn.execute(schema_query).fetchall()
        before_version = knowledge_store.schema_version(conn)
    assert before_version == knowledge_store.LATEST_VERSION

    claims = _multi_handoff_claims(registry)
    assert record(store, claims) == len(claims)
    assert len(recall(store, registry, "acme/web", "7", head=HEAD_B).entries) == len(claims)

    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute(schema_query).fetchall() == before_schema
        assert knowledge_store.schema_version(conn) == knowledge_store.LATEST_VERSION


def test_knowledge_rollback_fails_closed_and_replay_rebuilds(
    tmp_path: Path, registry: ProjectIdentityRegistry
) -> None:
    db_path = tmp_path / "orch.db"
    store = _init_state_db(db_path)
    claims = _multi_handoff_claims(registry)
    assert record(store, claims) == len(claims)
    before = recall(store, registry, "acme/web", "7", head=HEAD_B)
    before_packet = to_record(before)

    with closing(sqlite3.connect(db_path)) as conn:
        assert knowledge_store.downgrade(conn, to_version=0) == 0

    with pytest.raises(KnowledgeMigrationError):
        recall(store, registry, "acme/web", "7", head=HEAD_B)
    with pytest.raises(KnowledgeMigrationError):
        record(store, claims)

    with closing(sqlite3.connect(db_path)) as conn:
        assert knowledge_store.upgrade(conn) == knowledge_store.LATEST_VERSION

    assert recall(store, registry, "acme/web", "7", head=HEAD_B).entries == ()
    assert record(store, claims) == len(claims)
    after = recall(store, registry, "acme/web", "7", head=HEAD_B)
    assert after == before
    assert to_record(after) == before_packet


def test_worker_packet_needs_no_database(
    tmp_path: Path, registry: ProjectIdentityRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCH_DB", str(tmp_path / "nonexistent" / "orch.db"))
    db_path = tmp_path / "orch.db"
    store = _init_state_db(db_path)
    claims = _multi_handoff_claims(registry)
    no_head_handoff = replace(
        HANDOFF,
        comment_id="104",
        url=HANDOFF.url.replace("101", "104"),
        accepted_at=ACCEPTED + timedelta(seconds=20),
        head=None,
    )
    extra_claim = claims_from_handoff(
        registry, "acme/web", "7", no_head_handoff, (Note("observation", "No head or url"),)
    )[0]
    no_url_claim = replace(extra_claim, source=replace(extra_claim.source, url=None))
    assert record(store, (*claims, no_url_claim)) == len(claims) + 1

    memory = recall(store, registry, "acme/web", "7", head=HEAD_B)
    memory_without_head = recall(store, registry, "acme/web", "7", head=None)
    assert any(e.url is None and e.head is None for e in memory.entries)
    assert any(e.url is not None and e.head is not None for e in memory.entries)
    assert any(e.kind == "proof" and e.stale for e in memory.entries)
    assert any(e.kind == "proof" and not e.stale for e in memory.entries)

    payload = json.dumps(to_record(memory))
    payload_without_head = json.dumps(to_record(memory_without_head))

    db_path.unlink()
    Path(f"{db_path}-wal").unlink(missing_ok=True)
    Path(f"{db_path}-shm").unlink(missing_ok=True)

    assert read_record(json.loads(payload)) == memory
    assert read_record(json.loads(payload_without_head)) == memory_without_head

    reordered_packet = to_record(memory)
    raw_entries = reordered_packet["entries"]
    assert isinstance(raw_entries, list)
    reversed_entries = list(reversed(raw_entries))
    reversed_entries[0] = {**reversed_entries[0], "stale": True}
    reordered = read_record({**reordered_packet, "entries": reversed_entries})
    assert [e.comment_id for e in reordered.entries] == [e.comment_id for e in reversed(memory.entries)]
    assert reordered.entries[0].stale is True

    offset_tz = timezone(timedelta(hours=2))
    offset_memory = replace(
        memory,
        entries=(replace(memory.entries[0], accepted_at=ACCEPTED.astimezone(offset_tz)),),
    )
    offset_packet = to_record(offset_memory)
    offset_entries = offset_packet["entries"]
    assert isinstance(offset_entries, list)
    assert offset_entries[0]["accepted_at"] == "2026-01-01T00:00:00+00:00"
    offset_entries[0]["accepted_at"] = "2026-01-01T02:00:00+02:00"
    reloaded = read_record(offset_packet)
    assert reloaded.entries[0].accepted_at == ACCEPTED
    assert reloaded.entries[0].accepted_at.tzinfo == timezone.utc


def test_read_record_rejects_invalid_packets(store: KnowledgeStore, registry: ProjectIdentityRegistry) -> None:
    record(store, claims_from_handoff(registry, "acme/web", "7", HANDOFF, (Note("proof", "Passed"),)))
    valid_memory = recall(store, registry, "acme/web", "7", head=HEAD_A)
    valid_packet = to_record(valid_memory)
    assert valid_packet["version"] == VERSION

    not_memory: Any = valid_packet
    with pytest.raises(TypeError):
        to_record(not_memory)
    naive_memory = replace(
        valid_memory,
        entries=(replace(valid_memory.entries[0], accepted_at=datetime(2026, 1, 1)),),
    )
    with pytest.raises(ValueError, match="timezone"):
        to_record(naive_memory)

    invalid_records: list[Any] = [
        [],
        "not-a-mapping",
        {k: v for k, v in valid_packet.items() if k != "version"},
        {**valid_packet, "version": VERSION + 1},
        {**valid_packet, "version": True},
        {**valid_packet, "version": "1"},
        {k: v for k, v in valid_packet.items() if k != "entries"},
        {**valid_packet, "extra": 1},
        {**valid_packet, "project_id": "BAD ID"},
        {**valid_packet, "project_id": ""},
        {**valid_packet, "repo_key": ""},
        {**valid_packet, "repo_key": "   "},
        {**valid_packet, "ticket_id": ""},
        {**valid_packet, "ticket_id": "   "},
        {**valid_packet, "head": ""},
        {**valid_packet, "head": 123},
        {**valid_packet, "entries": "not-a-list"},
        {**valid_packet, "entries": b"not-a-list"},
        {**valid_packet, "entries": {}},
        {**valid_packet, "entries": ["not-a-mapping"]},
    ]
    for bad in invalid_records:
        with pytest.raises(ValueError):
            read_record(bad)

    valid_entries = valid_packet["entries"]
    assert isinstance(valid_entries, list)
    valid_entry = dict(valid_entries[0])
    invalid_entries: list[dict[str, object]] = [
        {k: v for k, v in valid_entry.items() if k != "stale"},
        {**valid_entry, "extra": 1},
        {**valid_entry, "kind": "unknown"},
        {**valid_entry, "text": ""},
        {**valid_entry, "author": ""},
        {**valid_entry, "comment_id": ""},
        {**valid_entry, "head": None},
        {**valid_entry, "head": ""},
        {**valid_entry, "url": ""},
        {**valid_entry, "url": 123},
        {**valid_entry, "accepted_at": "2026-01-01T00:00:00"},
        {**valid_entry, "accepted_at": "2026-01-01"},
        {**valid_entry, "accepted_at": "not-a-timestamp"},
        {**valid_entry, "accepted_at": 123},
        {**valid_entry, "position": -1},
        {**valid_entry, "position": True},
        {**valid_entry, "position": "0"},
        {**valid_entry, "stale": 0},
        {**valid_entry, "stale": "false"},
    ]
    for bad_entry in invalid_entries:
        with pytest.raises(ValueError):
            read_record({**valid_packet, "entries": [bad_entry]})
