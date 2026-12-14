from __future__ import annotations

import hashlib
from dataclasses import asdict, replace
from datetime import datetime, timezone

import pytest

from lib.dispatch.qa import QaEvidence
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.ci import CIEvidence, CIJobLog
from lib.evidence.findings import Finding, FindingsEvidence
from lib.evidence.instructions import InstructionsEvidence
from lib.evidence.receipt import EvidenceReceipt
from lib.intent_snapshot import Decision, freeze
from lib.project_identity import ProjectId, RepoKey
from lib.role_context import (
    BuilderObligations,
    CanonicalFacts,
    FixDelta,
    PlannerConstraints,
    ProofObligation,
    ReviewTarget,
    attach_evidence,
    build_role_context,
)
from lib.ticket_memory import Entry, TicketMemory

HEAD = "ab" * 20
PREVIOUS = "cd" * 20
ARTIFACTS = {"tests/export.txt": b"test_export passed\n"}
AT = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture
def facts():
    intent = freeze(
        CriteriaEvidence(
            issue_key="17",
            issue_url=None,
            source="issue",
            source_url=None,
            text="Original ticket",
            criteria=(Criterion("ac-1", "Export rows"), Criterion("ac-2", "Show download")),
            cut=None,
            qa_criteria=("ac-2",),
        ),
        exclusions=("No imports",),
        decisions=(
            Decision("1", "Format?", "XML", "owner", None),
            Decision("2", "Format?", "CSV", "owner", None, supersedes=("1",)),
            Decision("3", "Header?", "Yes", "owner", None),
            Decision("4", "Header?", "No", "owner", None),
            Decision("5", "Scope?", "Include imports", "builder", None),
        ),
        authorities={"owner"},
    )
    receipt = EvidenceReceipt(
        issue_key=intent.issue_key,
        intent_revision=intent.revision,
        requirement_id=intent.requirements[0].id,
        tested_head=HEAD,
        claim="Builder says export works",
        observation="Builder saw two rows",
        environment="Linux",
        kind="test-result",
        object_key="tests/export.txt",
        sha256=hashlib.sha256(ARTIFACTS["tests/export.txt"]).hexdigest(),
        expires_at=200,
    )
    memory = TicketMemory(
        ProjectId("export"),
        RepoKey("org/export"),
        "17",
        HEAD,
        (
            Entry("failed-approach", "Buffering timed out", PREVIOUS, "builder", "url", AT, "8", 0, False),
            Entry("proof", "Old test passed", PREVIOUS, "builder", "url", AT, "8", 1, True),
        ),
    )
    return CanonicalFacts(
        intent=intent,
        receipts=(receipt,),
        memory=memory,
        planner=PlannerConstraints(plan_mode="light", max_lines=240, touches=("export.py",), dependencies=("12",)),
        obligations=BuilderObligations(
            proof=(ProofObligation("ac-1", "review"), ProofObligation("ac-2", "qa", ("download",))),
            branch="export-csv",
            base_branch="main",
            start_head=PREVIOUS,
            plan_text="Stream the rows",
        ),
        fix_delta=FixDelta(head=HEAD, round="2/3", qa_failures=("download",)),
        review_target=ReviewTarget(head=HEAD, base_branch="main", round="2/3", changed_lines=35),
        brief_text="Builder brief",
        builder_conclusion="Ready to ship",
    )


def test_role_fixtures_share_only_active_intent_and_select_one_role(facts):
    plan, build, fix, review = (build_role_context(role, facts) for role in ("plan", "build", "fix", "review"))
    for ctx in (plan, build, fix, review):
        assert ctx.version == 1
        assert ctx.intent == replace(facts.intent, decisions=facts.intent.decisions[1:4])
        assert [r.status for r in ctx.intent.decisions] == ["accepted", "conflict", "conflict"]
        assert sum(part is not None for part in (ctx.planner, ctx.obligations, ctx.fix_delta, ctx.review_target)) == 1
    assert plan.planner == facts.planner
    assert build.obligations == facts.obligations
    assert build.evidence_identities[0].stale
    assert not fix.evidence_identities[0].stale
    assert fix.fix_delta == facts.fix_delta
    assert review.review_target == facts.review_target
    assert not plan.prior_failed_attempts and not build.prior_failed_attempts
    (attempt,) = fix.prior_failed_attempts
    assert (attempt.kind, attempt.text, attempt.head) == ("failed-approach", "Buffering timed out", PREVIOUS)
    assert (attempt.author, attempt.comment_id, attempt.url, attempt.accepted_at) == ("builder", "8", "url", AT)
    (note,) = fix.memory_notes
    assert note.kind == "proof" and note.stale


def test_role_fixtures_attach_findings_and_failures_to_fix(facts):
    finding = Finding("F1", "data", "Missing header", 1, "verdict")
    findings = FindingsEvidence((finding,), PREVIOUS, "base", "verdict")
    job = CIJobLog("unit", "23", "run", "Header missing", None, "code", None)
    ci = CIEvidence(("unit",), (("23", "run"),), (job,), "code")
    instructions = InstructionsEvidence("answers", "Add header", None, "Fix export", None, "job-3", (finding,))
    fix = build_role_context("fix", facts)
    updated = attach_evidence(fix, findings=findings, ci=ci, instructions=instructions)
    assert updated.fix_delta == FixDelta(
        head=HEAD,
        round="2/3",
        reviewed_head=PREVIOUS,
        reviewed_base="base",
        verdict_url="verdict",
        open_findings=(finding,),
        ci_failures=(job,),
        qa_failures=("download",),
        instruction="Fix export",
        resume_cause="answers",
        resume_prose="Add header",
        retry_of="job-3",
    )
    assert fix.fix_delta == facts.fix_delta
    assert updated.prior_failed_attempts == fix.prior_failed_attempts
    assert updated.evidence_identities == fix.evidence_identities


def test_reviewer_independence_from_builder_prose_and_memory(facts):
    review = build_role_context("review", facts)
    (receipt,) = facts.receipts
    stripped = CanonicalFacts(
        intent=facts.intent,
        review_target=facts.review_target,
        receipts=(replace(receipt, claim="Contrary claim", observation="Different result"),),
    )
    assert review == build_role_context("review", stripped)
    assert not review.memory_notes and not review.prior_failed_attempts
    assert review.review_target.independent_check_first
    (identity,) = review.evidence_identities
    assert identity.issue_key == review.intent.issue_key
    assert identity.intent_revision == review.intent.revision
    assert identity.requirement_id == review.intent.requirements[0].id
    assert identity.tested_head == review.review_target.head == HEAD
    assert (identity.kind, identity.environment, identity.expires_at) == ("test-result", "Linux", 200)
    assert not identity.stale
    assert hashlib.sha256(ARTIFACTS[identity.object_key]).hexdigest() == identity.sha256
    assert {"claim", "observation"}.isdisjoint(asdict(identity))


def test_reviewer_independence_requires_a_target_even_with_builder_inputs(facts):
    with pytest.raises(ValueError, match="review"):
        build_role_context("review", replace(facts, review_target=None))


def test_reviewer_independence_when_evidence_arrives_later(facts):
    review = build_role_context("review", replace(facts, receipts=()))
    finding = Finding("F1", "data", "Missing header", 1, "verdict")
    job = CIJobLog("unit", "23", "run", facts.builder_conclusion, None, "code", None)
    report = QaEvidence("42", "pass", "report", None)
    updated = attach_evidence(
        review,
        receipts=facts.receipts,
        findings=FindingsEvidence((finding,), PREVIOUS, "base", "verdict"),
        qa=report,
        ci=CIEvidence(("unit",), (("23", "run"),), (job,), "code"),
        instructions=InstructionsEvidence("go", facts.builder_conclusion, None, facts.brief_text, None, None, ()),
    )
    expected = replace(
        facts.review_target,
        reviewed_head=PREVIOUS,
        reviewed_base="base",
        verdict_url="verdict",
        open_findings=(finding,),
        qa_report=report,
        ci_status="failure",
    )
    assert updated == build_role_context("review", replace(facts, review_target=expected))


@pytest.mark.parametrize(
    "changes",
    [
        {"tested_head": PREVIOUS},
        {"issue_key": "18"},
        {"intent_revision": "0" * 16},
        {"requirement_id": "req-000000000000"},
        {"expires_at": 100},
    ],
)
def test_reviewer_independence_flags_stale_receipts_without_losing_identity(facts, changes):
    receipt = replace(facts.receipts[0], **changes)
    review = build_role_context("review", replace(facts, receipts=(receipt,)), now=100)
    (identity,) = review.evidence_identities
    assert identity.stale
    assert identity.object_key == receipt.object_key and identity.sha256 == receipt.sha256
