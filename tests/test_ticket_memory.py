from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib.dispatch.schema import StateSchema
from lib.knowledge_claims import ClaimScope, ClaimState, DuplicateClaimError
from lib.knowledge_store import KnowledgeStore
from lib.project_identity import ProjectIdentityRegistry, UnknownRepoError
from lib.queue import SQLiteJobQueue
from lib.ticket_memory import AcceptedHandoff, Entry, Note, claims_from_handoff, recall, record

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
