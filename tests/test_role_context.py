from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, replace
from datetime import datetime, timezone

import pytest

from lib import role_context
from lib.dispatch.decisions import Decision as Answer, record_decisions
from lib.dispatch.qa import QaEvidence
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.ci import CIEvidence, CIJobLog
from lib.evidence.findings import Finding, FindingsEvidence
from lib.evidence.instructions import InstructionsEvidence
from lib.evidence.receipt import EvidenceReceipt
from lib.intent_snapshot import Decision, freeze
from lib.project_identity import ProjectId, RepoKey
from lib.queue import JobRequest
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
from tests.test_dispatcher import comment, setup, ticket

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


def packet_size(ctx):
    return len(json.dumps(role_context.to_record(ctx), separators=(",", ":")).encode())


@pytest.mark.parametrize("role", ["plan", "build", "fix", "review"])
def test_truncation_below_floor_preserves_active_intent_and_all_receipts(facts, role):
    facts = replace(facts, receipts=(*facts.receipts, replace(facts.receipts[0], tested_head=PREVIOUS)))
    full = build_role_context(role, facts)
    tiny = build_role_context(role, facts, max_bytes=1)
    assert not full.truncated and not full.omissions
    assert tiny.truncated and "budget-floor" in tiny.omissions
    assert tiny.intent == full.intent and tiny.evidence_identities == full.evidence_identities
    assert role_context.read_record(role_context.to_record(tiny)) == tiny


@pytest.mark.parametrize("role", ["plan", "build"])
def test_truncation_drops_long_plans_before_memory(facts, role):
    text = "prior plan" * 2500
    facts = replace(
        facts, planner=replace(facts.planner, prior_plan=text), obligations=replace(facts.obligations, plan_text=text)
    )
    ctx = build_role_context(role, facts)
    assert packet_size(ctx) <= role_context.DEFAULT_MAX_BYTES and ctx.memory_notes
    expected = "prior_plan" if role == "plan" else "plan_text"
    assert ctx.omissions == (expected,)


def test_truncation_drops_verbose_text_then_oldest_notes_before_finding_and_attempt_text(facts):
    attempt, note = facts.memory.entries
    memory = replace(facts.memory, entries=(attempt, replace(note, text="雪" * 4000), replace(note, comment_id="9")))
    finding = Finding("F1", "data", "Missing header", 1, "verdict")
    delta = replace(facts.fix_delta, open_findings=(finding,), resume_prose="more" * 5000)
    fix = build_role_context("fix", replace(facts, memory=memory, fix_delta=delta))
    assert fix.truncated and packet_size(fix) <= role_context.DEFAULT_MAX_BYTES
    assert fix.fix_delta.resume_prose is None
    assert [item.comment_id for item in fix.memory_notes] == ["9"]
    assert fix.fix_delta.open_findings == (finding,) and fix.prior_failed_attempts[0].text == attempt.text
    job = CIJobLog("unit", "23", "run", "error" * 5000, None, "code", None)
    ci = CIEvidence(("unit",), (("23", "run"),), (job,), "code")
    findings = FindingsEvidence((replace(finding, text="broken " * 3000),), PREVIOUS, None, None)
    bounded = attach_evidence(fix, ci=ci, findings=findings, max_bytes=3000)
    assert packet_size(bounded) <= 3000 and "budget-floor" not in bounded.omissions
    assert set(fix.omissions) < set(bounded.omissions)
    assert bounded.fix_delta.ci_failures == (replace(job, log_tail=None),)
    assert replace(bounded.fix_delta.open_findings[0], text=finding.text) == finding
    assert bounded.prior_failed_attempts[0].comment_id == attempt.comment_id
    assert bounded.intent == fix.intent and bounded.evidence_identities == fix.evidence_identities


@pytest.mark.parametrize("role", ["plan", "build", "fix", "review"])
def test_remote_json_packet_round_trip_without_database(facts, role, tmp_path, monkeypatch):
    db = tmp_path / "orch.db"
    monkeypatch.setenv("ORCH_DB", str(db))
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("remote packet opened SQLite"))
    ctx = build_role_context(role, facts)
    record = role_context.to_record(ctx)
    detail = json.loads(json.dumps({"role_context": record, "brief_text": "ignore"}))
    assert detail["role_context"] == record
    assert role_context.read_record(detail["role_context"]) == ctx
    assert role_context.from_job_detail(role, detail) == ctx
    assert not db.exists()


def test_malformed_packet_never_falls_back_or_crosses_roles(facts):
    review = role_context.to_record(build_role_context("review", facts))
    build = role_context.to_record(build_role_context("build", facts))
    for invalid in (
        None, [], {}, build,
        dict(review, version=True), dict(review, version=2), dict(review, role="unknown"),
        dict(review, obligations=build["obligations"]), dict(review, review_target=None),
        dict(review, memory_notes=build["memory_notes"]), dict(review, brief_text="leak"),
        dict(review, review_target=dict(review["review_target"], independent_check_first=False)),
        dict(review, intent=dict(review["intent"], exclusions="invalid")),
        dict(review, intent=dict(review["intent"], revision="wrong")),
        dict(review, evidence_identities=[dict(review["evidence_identities"][0], stale=1)]),
        dict(review, evidence_identities=[dict(review["evidence_identities"][0], sha256="bad")]),
        dict(review, evidence_identities=[dict(review["evidence_identities"][0], object_key="")]),
    ):
        with pytest.raises(ValueError):
            role_context.from_job_detail("review", {"role_context": invalid, "brief_text": "ignore"})


@pytest.mark.parametrize("role", ["plan", "build", "fix", "review"])
def test_old_job_fallback_keeps_role_specific_inputs(role):
    detail = {
        "brief_text": "Builder brief", "plan_text": "Plan", "decisions": [{"choice": "CSV"}],
        "proof": [{"id": "ac-1", "kind": "review"}], "evidence": {"criteria": {"text": "Export rows"}},
    }
    legacy = role_context.from_job_detail(role, detail)
    assert isinstance(legacy, role_context.LegacyFallback)
    assert legacy.brief_text == ("Builder brief" if role in ("plan", "build") else None)
    assert legacy.decisions == detail["decisions"]
    if role == "review":
        assert legacy.plan_text is None and not legacy.proof
    if role in ("review", "fix"):
        assert legacy.evidence == detail["evidence"]
    if role == "build":
        assert legacy.proof == detail["proof"] and legacy.plan_text == "Plan"
    assert role_context.from_job_detail(role, dict(detail, resume=True)).evidence == detail["evidence"]


@pytest.mark.parametrize("role", ["plan", "build", "fix", "review"])
def test_dispatch_detail_freezes_canonical_source_and_enriches_existing_packet(tmp_path, facts, role):
    dispatcher, _ = setup(tmp_path)
    trigger = comment("1", "trigger", author="grok-login")
    body = "Touches: export.py\nDepends on: #12\n\n## Acceptance criteria\n- Export rows\n\n## Out of scope\n- Imports"
    snapshot = replace(ticket(trigger, head=HEAD), issue_body=body, brief_text=body, git_branch_name="export")
    with dispatcher._connect() as connection:
        record_decisions(connection, snapshot, None, [
            Answer("Format?", (), "CSV", "Grok-Login", 10, "url", "2", 0),
            Answer("Include imports?", (), "Yes", "outsider", 11, "url", "3", 0),
        ])
        raw = dispatcher._job_detail(
            snapshot, action=role, head=HEAD, round_number=1, cap=3, plan_text="prior plan",
            ticket_memory=facts.memory, receipts=facts.receipts, connection=connection,
        )
        request = JobRequest(snapshot.repo, snapshot.ticket_id, role, "codex", trigger.id, 60, head=HEAD, detail=raw)
        job = CIJobLog("unit", "23", "run", "failed", None, "code", None)
        report = QaEvidence("42", "pass", "report", None)
        enriched = dispatcher._with_evidence(
            connection, snapshot, trigger, request, ci=CIEvidence(("unit",), (), (job,), "code"), qa=report,
        )
    detail = json.loads(enriched.detail)
    ctx = role_context.from_job_detail(role, detail)
    assert [r.decision.answer for r in ctx.intent.decisions] == ["CSV"]
    assert ctx.intent.exclusions == ("Imports",)
    assert ctx.intent.requirements[0].outcome == "Export rows"
    assert ctx.evidence_identities[0].sha256 == facts.receipts[0].sha256
    assert len(ctx.memory_notes) == (0 if role == "review" else 1)
    if role == "plan":
        assert ctx.planner.touches == ("export.py",) and ctx.planner.prior_plan == "prior plan"
        assert ctx.planner.dependencies == ("#12",)
    elif role == "build":
        assert ctx.obligations.branch == "export" and ctx.obligations.proof == (ProofObligation("ac-1", "review"),)
    elif role == "fix":
        assert ctx.fix_delta.ci_failures == (job,) and ctx.prior_failed_attempts
    else:
        assert ctx.review_target.qa_report == report and ctx.review_target.ci_status == "failure"
        assert ctx.review_target.head == HEAD and ctx.review_target.round == "1/3"
        assert "prior plan" not in json.dumps(detail["role_context"])


def test_dispatch_omits_empty_context_and_reads_exclusions_from_quoted_ticket(tmp_path):
    dispatcher, _ = setup(tmp_path)
    assert "role_context" not in json.loads(dispatcher._job_detail(ticket(), action="build"))
    brief = ("<!-- orch:v1 kind=brief from=grok-bot role=orchestrator risk=high -->\n"
             "### Ticket\n```\n## Out of scope\n- Imports\n```\n## Out of scope\n- Other")
    snapshot = ticket(comment("brief", brief, author="grok-login"))
    detail = json.loads(dispatcher._job_detail(snapshot, action="build"))
    assert role_context.from_job_detail("build", detail).intent.exclusions == ("Imports",)


def test_dispatch_keeps_requirements_beyond_legacy_evidence_cut(tmp_path):
    dispatcher, _ = setup(tmp_path)
    body = "## Acceptance criteria\n- First\n\n" + "padding " * 3000 + "\n\n- Last"
    detail = json.loads(dispatcher._job_detail(replace(ticket(), issue_body=body), action="build"))
    ctx = role_context.from_job_detail("build", detail)
    assert [r.outcome for r in ctx.intent.requirements] == ["First", "Last"]


def test_long_fix_instruction_does_not_force_budget_floor(facts):
    delta = replace(facts.fix_delta, instruction="CI failure " * 3000)
    ctx = build_role_context("fix", replace(facts, fix_delta=delta))
    assert packet_size(ctx) <= role_context.DEFAULT_MAX_BYTES
    assert "instruction" in ctx.omissions and ctx.memory_notes
