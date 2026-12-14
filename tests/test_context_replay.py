"""Replay one ticket's intent across harnesses with no database on the remote worker.

See docs/architecture/handoff-replay.md for the journey and the gaps the xfail tests pin."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, replace

import pytest

from lib import intent_snapshot, role_context
from lib.brief import render_brief
from lib.brief.build import ReadyProofEntry
from lib.brief.fix import render_fix_handoff
from lib.brief.review import CriterionVerdict, VerdictFinding, render_verdict_handoff
from lib.dispatcher import Comment
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.findings import FindingsEvidence, findings_evidence
from lib.evidence.receipt import EvidenceReceipt
from lib.handoff_check import FixDelta as HandoffFixDelta, ReusedReceiptRef, validate_handoff_delta
from lib.intent_snapshot import Decision, freeze
from lib.role_context import (
    BuilderObligations,
    CanonicalFacts,
    FixDelta,
    PlannerConstraints,
    ProofObligation,
    ReviewTarget,
    RoleContext,
    attach_evidence,
    build_role_context,
)
from tests.regenerate_brief_snapshots import _job

HEAD_1 = "1" * 40
HEAD_2 = "2" * 40
VERDICT_URL = "https://github.com/owner/repo/pull/42#issuecomment-201"
DECISION_URL = "https://github.com/owner/repo/issues/4944#issuecomment-200"
TRANSCRIPT = "TRANSCRIPT-SENTINEL: the builder's private reasoning"
NOW = 1_900_000_000
EXPIRED_AT = NOW - 1
ARTIFACT = b"pytest: 3 passed\n"

INTENT = freeze(
    CriteriaEvidence(
        issue_key="4944",
        issue_url="https://github.com/owner/repo/issues/4944",
        source="issue",
        source_url="https://github.com/owner/repo/issues/4944",
        text="Replay intent across harness changes and a fix round",
        criteria=(
            Criterion("ac-1", "Retain decisions, obligations, proof and supersession"),
            Criterion("ac-2", "A moved head and expired evidence prevent a stale success"),
            Criterion("ac-3", "The upload journey still works"),
        ),
        cut=None,
        qa_criteria=("ac-3",),
    ),
    decisions=(
        Decision("d-1", "Keep the legacy handoff?", "Keep it forever", "maxharris1", DECISION_URL),
        Decision("d-2", "Keep the legacy handoff?", "Keep it as a fallback", "maxharris1", DECISION_URL, ("d-1",)),
        Decision("d-3", "Quote raw CI logs?", "Quote them", "maxharris1", DECISION_URL),
        Decision("d-4", "Quote raw CI logs?", "Link them", "maxharris1", DECISION_URL),
        Decision("d-5", "Skip review?", "Skip it", "stranger", DECISION_URL),
    ),
    authorities={"maxharris1"},
)
TRUSTED = {"github": {"codex-app[bot]": frozenset({"codex-bot"})}}


def _receipt(req: int, head: str, key: str, *, expires_at: int | None = None) -> EvidenceReceipt:
    return EvidenceReceipt(
        issue_key=INTENT.issue_key,
        intent_revision=INTENT.revision,
        requirement_id=INTENT.requirements[req].id,
        tested_head=head,
        claim="Replay tests pass",
        observation="3 passed",
        environment="linux",
        kind="test-result",
        object_key=key,
        sha256=hashlib.sha256(ARTIFACT).hexdigest(),
        expires_at=expires_at,
    )


BUILT = _receipt(0, HEAD_1, "proof/ac1-head1.txt")
FIXED = _receipt(0, HEAD_2, "proof/ac1-head2.txt")
EXPIRED = _receipt(1, HEAD_2, "proof/ac2-expired.txt", expires_at=EXPIRED_AT)
RECEIPTS = {r.object_key: r for r in (BUILT, FIXED, EXPIRED)}

VERDICT = Comment(
    id="201",
    author="codex-app[bot]",
    body=render_verdict_handoff(
        bot="codex-bot",
        round_text="1/3",
        head=HEAD_1,
        ac="unmet",
        verdict="REVISE",
        risk="low",
        criteria=(
            CriterionVerdict("ac-1", "met", "review", "Packet keeps intent"),
            CriterionVerdict("ac-2", "unmet", "review", "Stale receipt accepted"),
        ),
        findings=(
            VerdictFinding("f-1", "blocking", "A receipt from the old head passes", rule="moved head is stale", url=VERDICT_URL),
        ),
        decisions=INTENT.decisions,
    ),
    created_at=1_700_000_100.0,
    url=VERDICT_URL,
)


@dataclass(frozen=True)
class Stage:
    name: str
    action: str
    harness: str
    head: str
    facts: CanonicalFacts
    detail: dict
    round: int | None = None


def _facts(**part) -> CanonicalFacts:
    return CanonicalFacts(intent=INTENT, brief_text=TRANSCRIPT, builder_conclusion=TRANSCRIPT, **part)


PROOF = (ProofObligation("ac-1", "review"), ProofObligation("ac-2", "review"), ProofObligation("ac-3", "qa", ("upload",)))
STAGES = (
    Stage("plan", "plan", "claude", HEAD_1, _facts(planner=PlannerConstraints(plan_mode="full", risk="low")), {"plan_mode": "full"}),
    Stage(
        "build",
        "build",
        "cursor",
        HEAD_1,
        _facts(
            receipts=(BUILT,),
            obligations=BuilderObligations(branch="factory/issue-4944", base_branch="main", start_head=HEAD_1, proof=PROOF),
        ),
        {
            "gitBranchName": "factory/issue-4944",
            "proof": [{"id": p.id, "kind": p.kind, "journeys": list(p.journeys)} for p in PROOF],
        },
    ),
    Stage(
        "review",
        "review",
        "codex",
        HEAD_1,
        _facts(receipts=(BUILT,), review_target=ReviewTarget(head=HEAD_1, base_branch="main", round="1/3", risk="low")),
        {"round": "1/3", "risk": "low"},
    ),
    Stage(
        "fix",
        "fix",
        "gemini",
        HEAD_1,
        _facts(receipts=(BUILT,), fix_delta=FixDelta(head=HEAD_1, round="2/3")),
        {"round": "2/3", "instruction": VERDICT_URL},
        round=2,
    ),
    Stage(
        "verification",
        "review",
        "claude",
        HEAD_2,
        _facts(
            receipts=(BUILT, FIXED, EXPIRED),
            review_target=ReviewTarget(head=HEAD_2, base_branch="main", round="2/3", risk="low"),
        ),
        {"round": "2/3", "risk": "low"},
        round=2,
    ),
)


@pytest.fixture(autouse=True)
def remote_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_database(*args, **kwargs):
        raise AssertionError(f"remote worker opened a database: {args!r}")

    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setattr(sqlite3, "connect", no_database)


def _investigation(round_number: int) -> FindingsEvidence:
    return findings_evidence(
        comments=(VERDICT,), trusted_logins=TRUSTED, reviewers={"codex-bot"}, current_round=round_number, bases={1: "base1"}
    )


def _dispatch(stage: Stage) -> tuple[RoleContext, str, str]:
    ctx = build_role_context(stage.action, stage.facts, now=NOW)
    if stage.round is not None:
        ctx = attach_evidence(ctx, findings=_investigation(stage.round))
    job = _job(stage.action, stage.harness, 1, stage.head, {**stage.detail, "role_context": role_context.to_record(ctx)})
    brief = render_brief(job, bot=f"{stage.harness}-bot", context=None, factory_root="/srv/orch/factory", remote_device="pc")
    return ctx, job.request.detail, brief


def _remote(stage: Stage, wire: str) -> tuple[RoleContext, str]:
    detail = json.loads(wire)
    ctx = role_context.from_job_detail(stage.action, detail)
    job = _job(stage.action, stage.harness, 1, stage.head, detail)
    return ctx, render_brief(job, bot=f"{stage.harness}-bot", context=None, factory_root="/srv/orch/factory", remote_device="pc")


def _journey() -> dict[str, tuple[RoleContext, str, str]]:
    return {stage.name: _dispatch(stage) for stage in STAGES}


def _receipt_lines(brief: str) -> dict[str, str]:
    return {
        key: next(line for line in brief.splitlines() if line.startswith("- [") and key in line)
        for key in RECEIPTS
        if key in brief
    }


def test_harness_changes_keep_decisions_obligations_proof_and_supersession_without_the_transcript() -> None:
    harnesses = [stage.harness for stage in STAGES]
    assert all(a != b for a, b in zip(harnesses, harnesses[1:]))

    journey = _journey()
    active = [(r.decision.id, r.status) for r in INTENT.decisions if r.status in ("accepted", "conflict")]
    assert active == [("d-2", "accepted"), ("d-3", "conflict"), ("d-4", "conflict")]

    for stage in STAGES:
        ctx, wire, dispatched = journey[stage.name]
        remote_ctx, remote_brief = _remote(stage, wire)
        assert remote_ctx == ctx, stage.name
        assert remote_brief == dispatched, stage.name
        assert TRANSCRIPT not in wire and TRANSCRIPT not in remote_brief, stage.name

        assert remote_ctx.intent.revision == INTENT.revision
        assert remote_ctx.intent.requirements == INTENT.requirements
        assert [(r.decision.id, r.status) for r in remote_ctx.intent.decisions] == active
        assert "Keep it forever" not in remote_brief, stage.name
        if stage.action != "plan":
            assert "[conflict] decision d-3" in remote_brief and "[conflict] decision d-4" in remote_brief
            assert "d-5" not in remote_brief

    assert journey["build"][0].obligations.proof == PROOF
    assert [f.id for f in journey["fix"][0].fix_delta.open_findings] == ["f-1"]
    verification = journey["verification"][0].review_target
    assert (verification.reviewed_head, verification.verdict_url) == (HEAD_1, VERDICT_URL)
    assert [f.id for f in verification.open_findings] == ["f-1"]

    at_head_1 = {_receipt_lines(journey[name][2])[BUILT.object_key] for name in ("build", "review", "fix")}
    assert len(at_head_1) == 1 and "[valid]" in at_head_1.pop()
    assert "[valid]" in _receipt_lines(journey["verification"][2])[FIXED.object_key]

    frozen = intent_snapshot.read_record(json.loads(json.dumps(intent_snapshot.to_record(INTENT))))
    assert [(r.decision.id, r.status, r.superseded_by) for r in frozen.decisions][:2] == [
        ("d-1", "superseded", "d-2"),
        ("d-2", "accepted", None),
    ]
    unlinked = (*(r.decision for r in INTENT.decisions[:1]), replace(INTENT.decisions[1].decision, supersedes=()))
    assert freeze(_criteria(), decisions=unlinked, authorities={"maxharris1"}).revision != INTENT.revision


def _criteria() -> CriteriaEvidence:
    return CriteriaEvidence(
        issue_key=INTENT.issue_key,
        issue_url=INTENT.issue_url,
        source=INTENT.source,
        source_url=INTENT.source_url,
        text="Replay intent across harness changes and a fix round",
        criteria=tuple(Criterion(r.ac, r.outcome) for r in INTENT.requirements),
        cut=None,
        qa_criteria=("ac-3",),
    )


def _fix_handoff(receipt: EvidenceReceipt) -> str:
    return render_fix_handoff(
        bot="gemini-bot",
        head=HEAD_2,
        summary="Reject receipts from a moved head.",
        proofs=(ReadyProofEntry(id="ac-1", kind="review", command="pytest -q tests/test_context_replay.py", output="3 passed"),),
        fixes=(
            HandoffFixDelta(
                finding="f-1",
                change="Mark receipts from a moved head stale",
                result="pass",
                evidence_revision=receipt.tested_head,
                receipts=(receipt.object_key,),
                intent_revision=INTENT.revision,
            ),
        ),
        reused_receipts=(
            ReusedReceiptRef(
                object_key=receipt.object_key,
                sha256=receipt.sha256,
                requirement_id=receipt.requirement_id,
                tested_head=receipt.tested_head,
                intent_revision=receipt.intent_revision,
                issue_key=receipt.issue_key,
            ),
        ),
        intent_revision=INTENT.revision,
        decisions=INTENT.decisions,
    )


def _merge_gate(receipt: EvidenceReceipt) -> set[str]:
    validation = validate_handoff_delta(
        _fix_handoff(receipt),
        snapshot=INTENT,
        head=HEAD_2,
        fetch=lambda key: ARTIFACT if key in RECEIPTS else None,
        now=NOW,
        known_receipts=tuple(RECEIPTS.values()),
        expected_findings=("f-1",),
        require_fix=True,
    )
    return {d.code for d in validation.diagnostics}


def test_moved_head_and_expired_evidence_block_a_stale_success_and_replay_is_byte_identical() -> None:
    verification = _journey()["verification"]
    stale = {i.object_key: i.stale for i in verification[0].evidence_identities}
    assert stale == {BUILT.object_key: True, FIXED.object_key: False, EXPIRED.object_key: True}
    lines = _receipt_lines(verification[2])
    assert "[stale]" in lines[BUILT.object_key] and "re-verify" in lines[BUILT.object_key]
    assert "[stale]" in lines[EXPIRED.object_key]

    assert "stale-receipt" in _merge_gate(BUILT)
    assert "expired-receipt" in _merge_gate(EXPIRED)
    assert _merge_gate(FIXED) == set()

    original = _journey()
    replayed = _journey()
    for stage in STAGES:
        (ctx_a, wire_a, brief_a), (ctx_b, wire_b, brief_b) = original[stage.name], replayed[stage.name]
        assert wire_b.encode() == wire_a.encode(), stage.name
        assert brief_b.encode() == brief_a.encode(), stage.name
        assert ctx_b == ctx_a
    again = _investigation(2)
    inputs = (again.findings, again.reviewed_head, again.reviewed_base, again.verdict_url)
    fix = original["fix"][0].fix_delta
    review = original["verification"][0].review_target
    assert (fix.open_findings, fix.reviewed_head, fix.reviewed_base, fix.verdict_url) == inputs
    assert (review.open_findings, review.reviewed_head, review.reviewed_base, review.verdict_url) == inputs


@pytest.mark.xfail(strict=True, reason="gap 1 in docs/architecture/handoff-replay.md")
def test_gap_brief_rechecks_expiry_when_the_worker_runs() -> None:
    stage = replace(STAGES[4], facts=replace(STAGES[4].facts, receipts=(EXPIRED,)))
    ctx = build_role_context(stage.action, stage.facts, now=EXPIRED_AT - 60)
    job = _job(stage.action, stage.harness, 1, stage.head, {**stage.detail, "role_context": role_context.to_record(ctx)})
    brief = render_brief(job, bot="claude-bot", context=None, factory_root="/srv/orch/factory", remote_device="pc")
    assert "[stale]" in _receipt_lines(brief)[EXPIRED.object_key]


@pytest.mark.xfail(strict=True, reason="gap 2 in docs/architecture/handoff-replay.md")
def test_gap_plan_brief_shows_open_decisions() -> None:
    assert "[conflict] decision d-3" in _journey()["plan"][2]
