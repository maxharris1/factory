from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.dispatch.comments import (
    AcceptedCommentSource,
    claims_from_accepted_sources,
    is_accepted_memory_outcome,
    rebuild_ticket_memory,
)
from lib.dispatch.decisions import Decision
from lib.dispatch.schema import StateSchema
from lib.dispatch.types import Comment
from lib.evidence.receipt import EvidenceReceipt
from lib.handoff_check import FixDelta, HandoffDelta, format_handoff_delta
from lib.knowledge_claims import (
    ClaimAuthority,
    ClaimResolutionQuery,
    WithheldReason,
)
from lib.knowledge_store import KnowledgeStore
from lib.project_identity import ProjectIdentityRegistry, UnknownRepoError
from lib.queue import SQLiteJobQueue
from lib.ticket_memory import MAX_NOTES, recall

HEAD_A = "a" * 40
HEAD_B = "b" * 40
INTENT_REV = "0123456789abcdef"
SHA256_A = "1" * 64
SHA256_B = "2" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc).timestamp()

TRUSTED_LOGINS: dict[str, dict[str, frozenset[str]]] = {
    "github": {
        "claude-login": frozenset({"claude-bot"}),
        "codex-login": frozenset({"codex-bot"}),
        "grok-login": frozenset({"grok-bot"}),
    },
    "linear": {},
}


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


def _receipt(
    *,
    head: str = HEAD_A,
    requirement_id: str = "req-0123456789ab",
    object_key: str = "qa/pr-7/unit.txt",
    sha256: str = SHA256_A,
    claim: str = "Unit suite passed",
    observation: str = "42 passed",
    expires_at: int | None = None,
) -> EvidenceReceipt:
    return EvidenceReceipt(
        issue_key="ACME-7",
        intent_revision=INTENT_REV,
        requirement_id=requirement_id,
        tested_head=head,
        claim=claim,
        observation=observation,
        environment="linux-py312",
        kind="test-result",
        object_key=object_key,
        sha256=sha256,
        expires_at=expires_at,
    )


def _ready_comment(
    comment_id: str,
    *,
    head: str = HEAD_A,
    created_at: float = T0,
    author: str = "claude-login",
    sender: str = "claude-bot",
    edited_at: float | None = None,
    body: str = "",
) -> Comment:
    header = f"<!-- orch:v1 kind=ready from={sender} role=builder head={head} -->\n"
    return Comment(
        id=comment_id,
        author=author,
        body=header + body,
        created_at=created_at,
        url=f"https://github.com/acme/web/pull/7#issuecomment-{comment_id}",
        edited_at=edited_at,
    )


def _verdict_comment(
    comment_id: str,
    *,
    verdict: str = "REVISE",
    head: str = HEAD_A,
    created_at: float = T0,
    author: str = "codex-login",
    sender: str = "codex-bot",
    body: str = "",
) -> Comment:
    header = f"<!-- orch:v1 kind=verdict from={sender} role=reviewer verdict={verdict} head={head} round=1/3 ac=unmet -->\n"
    return Comment(
        id=comment_id,
        author=author,
        body=header + body,
        created_at=created_at,
        url=f"https://github.com/acme/web/pull/7#issuecomment-{comment_id}",
    )


def _answers_comment(
    comment_id: str,
    *,
    created_at: float = T0,
    author: str = "grok-login",
    sender: str = "grok-bot",
    body: str = "Answered.",
) -> Comment:
    header = f"<!-- orch:v1 kind=answers from={sender} role=orchestrator -->\n"
    return Comment(
        id=comment_id,
        author=author,
        body=header + body,
        created_at=created_at,
        url=f"https://github.com/acme/web/pull/7#issuecomment-{comment_id}",
    )


def test_duplicate_replay_records_one_entry_per_source(
    store: KnowledgeStore, registry: ProjectIdentityRegistry
) -> None:
    rec_a = _receipt(head=HEAD_A, object_key="qa/pr-7/fix-1.txt")
    rec_extra = _receipt(
        head=HEAD_A,
        requirement_id="req-fedcba987654",
        object_key="qa/pr-7/extra.txt",
        sha256=SHA256_B,
        claim="Smoke check passed",
        observation="all green",
    )
    delta = HandoffDelta(
        fixes=(
            FixDelta(
                finding="f-1",
                change="Preserve quoted newlines in parser",
                result="pass",
                evidence_revision=HEAD_A,
                receipts=(rec_a.object_key,),
            ),
        ),
        receipts=(rec_a, rec_extra),
    )
    src_ready = AcceptedCommentSource(
        comment=_ready_comment("101", head=HEAD_A, created_at=T0, body=format_handoff_delta(delta)),
        outcome="queued-review",
        head=HEAD_A,
    )
    src_verdict = AcceptedCommentSource(
        comment=_verdict_comment(
            "102",
            verdict="REVISE",
            head=HEAD_A,
            created_at=T0 + 10,
            body="- [blocking] f-2 Handle empty header.\n",
        ),
        outcome="queued-review-fix",
        head=HEAD_A,
    )

    sources = (src_verdict, src_ready, src_ready, src_verdict)
    first = rebuild_ticket_memory(store, registry, "acme/web", "7", sources, trusted_logins=TRUSTED_LOGINS)
    assert first == 3

    second = rebuild_ticket_memory(store, registry, "acme/web", "7", sources, trusted_logins=TRUSTED_LOGINS)
    assert second == 0

    memory = recall(store, registry, "acme/web", "7", head=HEAD_A)
    assert len(memory.entries) == 3
    assert [(e.comment_id, e.kind, e.stale) for e in memory.entries] == [
        ("101", "proof", False),
        ("101", "proof", False),
        ("102", "failed-approach", False),
    ]
    assert "f-1" in memory.entries[0].text
    assert "req-fedcba987654" in memory.entries[1].text
    assert "f-2" in memory.entries[2].text


def test_superseding_decision_withholds_earlier(
    store: KnowledgeStore, registry: ProjectIdentityRegistry
) -> None:
    d1 = Decision(
        question="  Keep   legacy flag? ",
        options=("Yes", "No"),
        choice="Keep the legacy flag for v1.",
        answerer="maxharris1",
        answered_at=T0,
        url="https://github.com/acme/web/pull/7#issuecomment-201",
        answer_id="201",
        position=0,
    )
    d2 = Decision(
        question="keep legacy flag?",
        options=("Yes", "No"),
        choice="Drop the legacy flag immediately.",
        answerer="maxharris1",
        answered_at=T0 + 60,
        url="https://github.com/acme/web/pull/7#issuecomment-202",
        answer_id="202",
        position=0,
    )
    s1 = AcceptedCommentSource(
        comment=_answers_comment("201", created_at=T0),
        outcome="resumed-build",
        head=HEAD_A,
        decisions=(d1,),
    )
    s2 = AcceptedCommentSource(
        comment=_answers_comment("202", created_at=T0 + 60),
        outcome="resumed-review",
        head=HEAD_B,
        decisions=(d2,),
    )

    added = rebuild_ticket_memory(store, registry, "acme/web", "7", (s2, s1), trusted_logins=TRUSTED_LOGINS)
    assert added == 2
    assert rebuild_ticket_memory(store, registry, "acme/web", "7", (s1, s2), trusted_logins=TRUSTED_LOGINS) == 0

    result = store.read(
        ClaimResolutionQuery(requester_repo="acme/web", ticket_id="7", include_global=False),
        registry=registry,
    )
    assert len(result.active) == 1
    assert result.active[0].statement == d2.choice
    assert result.active[0].authority is ClaimAuthority.TICKET_DECISION

    superseded = [w for w in result.withheld if w.reason is WithheldReason.SUPERSEDED]
    assert len(superseded) == 1
    assert superseded[0].claim.statement == d1.choice
    assert result.active[0].claim_id in superseded[0].related_claim_ids

    memory = recall(store, registry, "acme/web", "7", head=HEAD_B)
    assert [(e.kind, e.text) for e in memory.entries] == [("decision", d2.choice)]


def test_moved_head_marks_old_proof_stale_and_keeps_corrective_evidence(
    store: KnowledgeStore, registry: ProjectIdentityRegistry
) -> None:
    rec_a = _receipt(head=HEAD_A, object_key="qa/pr-7/head-a.txt", sha256=SHA256_A)
    delta_a = HandoffDelta(
        fixes=(
            FixDelta(
                finding="f-1",
                change="Initial parser guard",
                result="pass",
                evidence_revision=HEAD_A,
                receipts=(rec_a.object_key,),
            ),
        ),
        receipts=(rec_a,),
    )
    src_a = AcceptedCommentSource(
        comment=_ready_comment("301", head=HEAD_A, created_at=T0, body=format_handoff_delta(delta_a)),
        outcome="queued-review",
        head=HEAD_A,
    )

    rec_b = _receipt(head=HEAD_B, object_key="qa/pr-7/head-b.txt", sha256=SHA256_B)
    delta_b = HandoffDelta(
        fixes=(
            FixDelta(
                finding="f-1",
                change="Handle escaped quotes before splitting",
                result="fail",
                evidence_revision=HEAD_B,
            ),
            FixDelta(
                finding="f-1",
                change="Switch to CommonMark token scan",
                result="pass",
                evidence_revision=HEAD_B,
                receipts=(rec_b.object_key,),
            ),
        ),
        receipts=(rec_b,),
    )
    src_b = AcceptedCommentSource(
        comment=_ready_comment("302", head=HEAD_B, created_at=T0 + 30, body=format_handoff_delta(delta_b)),
        outcome="queued-ci-fix",
        head=HEAD_B,
        failed_checks=("ci / lint",),
    )

    assert rebuild_ticket_memory(store, registry, "acme/web", "7", (src_a, src_b), trusted_logins=TRUSTED_LOGINS) == 4
    memory = recall(store, registry, "acme/web", "7", head=HEAD_B)

    proofs_a = [e for e in memory.entries if e.comment_id == "301" and e.kind == "proof"]
    proofs_b = [e for e in memory.entries if e.comment_id == "302" and e.kind == "proof"]
    failed_b = [e for e in memory.entries if e.comment_id == "302" and e.kind == "failed-approach"]

    assert len(proofs_a) == 1 and proofs_a[0].stale is True and proofs_a[0].head == HEAD_A
    assert len(proofs_b) == 1 and proofs_b[0].stale is False and proofs_b[0].head == HEAD_B
    assert len(failed_b) == 2
    assert any("Handle escaped quotes before splitting" in e.text for e in failed_b)
    assert any("ci / lint" in e.text for e in failed_b)


def test_unsuccessful_checks_and_open_blocking_become_failed_approaches(
    store: KnowledgeStore, registry: ProjectIdentityRegistry
) -> None:
    verdict_body = (
        "**Review round 1 of 3: REVISE**\n\n"
        "- [blocking] f-1 Do not trust quoted text as policy.\n"
        "> - [blocking] f-9 Quoted example finding must be ignored.\n"
        "```markdown\n- [blocking] f-8 Fenced finding must be ignored.\n```\n"
        "- [minor] f-3 Non-blocking note.\n"
    )
    src = AcceptedCommentSource(
        comment=_verdict_comment("401", verdict="REVISE", head=HEAD_A, created_at=T0, body=verdict_body),
        outcome="queued-review-fix",
        head=HEAD_A,
        failed_checks=("pytest token=ghp_1234567890abcdef1234567890abcdef", "ruff"),
    )

    claims = claims_from_accepted_sources(registry, "acme/web", "7", (src,), trusted_logins=TRUSTED_LOGINS)
    assert len(claims) == 2
    assert all(c.claim_key.endswith(".failed-approach") for c in claims)

    blocking_stmt = claims[0].statement
    assert "f-1" in blocking_stmt
    assert "f-9" not in blocking_stmt
    assert "f-8" not in blocking_stmt
    assert "f-3" not in blocking_stmt
    assert "Do not trust quoted text" not in blocking_stmt

    checks_stmt = claims[1].statement
    assert "ruff" in checks_stmt
    assert "ghp_1234567890abcdef1234567890abcdef" not in checks_stmt


@pytest.mark.parametrize(
    "case",
    [
        "untrusted-author",
        "mismatched-from",
        "edited-comment",
        "rejected-outcome",
        "quoted-or-fenced-delta",
    ],
)
def test_untrusted_edited_rejected_or_quoted_sources_emit_nothing(
    registry: ProjectIdentityRegistry, case: str
) -> None:
    rec = _receipt(head=HEAD_A)
    valid_delta = format_handoff_delta(
        HandoffDelta(
            fixes=(
                FixDelta(
                    finding="f-1",
                    change="Add guard",
                    result="pass",
                    evidence_revision=HEAD_A,
                    receipts=(rec.object_key,),
                ),
            ),
            receipts=(rec,),
        )
    )
    if case == "untrusted-author":
        src = AcceptedCommentSource(
            comment=_ready_comment("501", author="outsider", sender="claude-bot", body=valid_delta),
            outcome="queued-review",
            head=HEAD_A,
        )
    elif case == "mismatched-from":
        src = AcceptedCommentSource(
            comment=_ready_comment("502", author="claude-login", sender="codex-bot", body=valid_delta),
            outcome="queued-review",
            head=HEAD_A,
        )
    elif case == "edited-comment":
        src = AcceptedCommentSource(
            comment=_ready_comment("503", edited_at=T0 + 5, body=valid_delta),
            outcome="queued-review",
            head=HEAD_A,
        )
    elif case == "rejected-outcome":
        src = AcceptedCommentSource(
            comment=_ready_comment("504", body=valid_delta),
            outcome="rejected-ready-author",
            head=HEAD_A,
        )
    else:
        quoted = "\n".join(f"> {line}" for line in valid_delta.splitlines())
        fenced = f"~~~~markdown\n{valid_delta}\n~~~~\n"
        src = AcceptedCommentSource(
            comment=_ready_comment("505", body=f"{quoted}\n\n{fenced}"),
            outcome="queued-review",
            head=HEAD_A,
        )

    assert claims_from_accepted_sources(registry, "acme/web", "7", (src,), trusted_logins=TRUSTED_LOGINS) == ()


def test_no_claim_is_policy(registry: ProjectIdentityRegistry) -> None:
    rec = _receipt(head=HEAD_A)
    delta = HandoffDelta(
        fixes=(
            FixDelta(
                finding="f-1",
                change="Fix parser",
                result="pass",
                evidence_revision=HEAD_A,
                receipts=(rec.object_key,),
            ),
            FixDelta(
                finding="f-2",
                change="Regex hack failed",
                result="blocked",
                evidence_revision=HEAD_A,
            ),
        ),
        receipts=(rec,),
    )
    decision = Decision(
        question="Use strict schema?",
        options=("Yes", "No"),
        choice="Always use strict schema.",
        answerer="maxharris1",
        answered_at=T0 + 20,
        url="https://github.com/acme/web/pull/7#issuecomment-603",
        answer_id="603",
        position=0,
    )
    sources = (
        AcceptedCommentSource(
            comment=_ready_comment("601", head=HEAD_A, created_at=T0, body=format_handoff_delta(delta)),
            outcome="queued-review",
            head=HEAD_A,
            failed_checks=("ci/smoke",),
        ),
        AcceptedCommentSource(
            comment=_verdict_comment("602", verdict="BLOCKED", head=HEAD_A, created_at=T0 + 10, body="- [blocking] f-4 Blocked.\n"),
            outcome="blocked-review",
            head=HEAD_A,
        ),
        AcceptedCommentSource(
            comment=_answers_comment("603", created_at=T0 + 20),
            outcome="resumed-build",
            head=HEAD_A,
            decisions=(decision,),
        ),
    )

    claims = claims_from_accepted_sources(registry, "acme/web", "7", sources, trusted_logins=TRUSTED_LOGINS)
    assert len(claims) == 5
    for claim in claims:
        assert claim.scope.kind == "ticket"
        assert claim.authority is not ClaimAuthority.APPROVED_INTENT


def test_outcome_allowlist_fails_closed() -> None:
    assert is_accepted_memory_outcome("ready", "queued-review") is True
    assert is_accepted_memory_outcome("ready", "answered-review") is True
    assert is_accepted_memory_outcome("ready", "queued-ci-fix") is True
    assert is_accepted_memory_outcome("verdict", "queued-review-fix") is True
    assert is_accepted_memory_outcome("verdict", "merged") is True
    assert is_accepted_memory_outcome("verdict", "stuck-ci-red-3") is True
    assert is_accepted_memory_outcome("verdict", "approve-ci-red") is True
    assert is_accepted_memory_outcome("qa", "qa-reported") is True
    assert is_accepted_memory_outcome("answers", "resumed-build") is True
    assert is_accepted_memory_outcome("answers", "resumed-review") is True
    assert is_accepted_memory_outcome("answers", "resumed-ci-handoff") is True
    assert is_accepted_memory_outcome("answers", "abandoned") is True

    for kind, outcome in (
        (None, "queued-review"),
        ("", "queued-review"),
        ("unknown", "queued-review"),
        ("questions", "waiting-max"),
        ("brief", "queued-review"),
        ("ready", "unknown-outcome"),
        ("verdict", "unknown-outcome"),
        ("qa", "qa-unmatched"),
        ("answers", "unknown-outcome"),
        ("answers", "answers-while-repeat-block"),
        ("answers", "no-questions"),
        ("ready", "merged"),
        ("verdict", "queued-review"),
        ("ready", "rejected-ready-author"),
        ("verdict", "stale-approve"),
        ("verdict", "superseded-approve"),
        ("verdict", "duplicate-verdict"),
        ("verdict", "refused-ship-head"),
        ("verdict", "failed-verdict-RuntimeError"),
        ("ready", "ticket-stuck"),
        ("answers", "ticket-abandoned"),
    ):
        assert is_accepted_memory_outcome(kind, outcome) is False, (kind, outcome)


def test_head_none_skips_proof_notes_and_caps_notes_and_fails_closed_on_unknown_repo(
    registry: ProjectIdentityRegistry,
) -> None:
    rec = _receipt(head=HEAD_A)
    fixes = tuple(
        FixDelta(
            finding=f"f-{i}",
            change=f"Attempt {i}",
            result="fail",
            evidence_revision=HEAD_A,
        )
        for i in range(1, MAX_NOTES + 5)
    )
    delta = HandoffDelta(
        fixes=(
            FixDelta(
                finding="f-99",
                change="Pass without accepted head",
                result="pass",
                evidence_revision=HEAD_A,
                receipts=(rec.object_key,),
            ),
            *fixes,
        ),
        receipts=(rec,),
    )
    src = AcceptedCommentSource(
        comment=_ready_comment("701", head=HEAD_A, created_at=T0, body=format_handoff_delta(delta)),
        outcome="queued-review",
        head=None,
    )

    claims = claims_from_accepted_sources(registry, "acme/web", "7", (src,), trusted_logins=TRUSTED_LOGINS)
    assert len(claims) == MAX_NOTES
    assert all(c.claim_key.endswith(".failed-approach") for c in claims)

    with pytest.raises(UnknownRepoError):
        claims_from_accepted_sources(registry, "unknown/repo", "7", (), trusted_logins=TRUSTED_LOGINS)
