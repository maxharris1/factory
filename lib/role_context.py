from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from lib.dispatch.qa import QaEvidence
    from lib.dispatch.types import StackedOn
    from lib.evidence.ci import CIEvidence, CIJobLog
    from lib.evidence.findings import Finding, FindingsEvidence
    from lib.evidence.instructions import InstructionsEvidence
    from lib.evidence.receipt import EvidenceReceipt
    from lib.factory_md import CheckCommand
    from lib.intent_snapshot import IntentSnapshot
    from lib.ticket_memory import Kind as MemoryKind, TicketMemory
    from lib.update_check import RebaseScope, UpdateScope

VERSION = 1
DEFAULT_MAX_BYTES = 20_000
Role = Literal["plan", "build", "fix", "review"]


@dataclass(frozen=True)
class EvidenceIdentity:
    issue_key: str
    intent_revision: str
    requirement_id: str
    tested_head: str
    kind: Literal["test-result", "screenshot"]
    object_key: str
    sha256: str
    expires_at: int | None
    environment: str
    stale: bool


@dataclass(frozen=True)
class PlannerConstraints:
    plan_mode: Literal["light", "full"]
    plan_round: int | None = None
    unmapped: str | None = None
    risk: str | None = None
    base_branch: str | None = None
    ticket_type: str | None = None
    touches: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    qa_journeys: tuple[str, ...] = ()
    max_lines: int | None = None
    padding_factor: float | None = None
    max_criteria: int | None = None
    prior_plan: str | None = None


@dataclass(frozen=True)
class ProofObligation:
    id: str
    kind: Literal["review", "qa"]
    journeys: tuple[str, ...] | None = ()


@dataclass(frozen=True)
class BuilderObligations:
    branch: str | None
    base_branch: str
    proof: tuple[ProofObligation, ...] = ()
    start_head: str | None = None
    risk: str | None = None
    ticket_type: str | None = None
    plan_url: str | None = None
    plan_text: str | None = None
    no_ci_base: str | None = None
    local_checks: tuple[str, ...] = ()
    local_gate: CheckCommand | None = None
    stack: StackedOn | None = None


@dataclass(frozen=True)
class FixDelta:
    head: str
    round: str
    workflow_state: str = "fixing"
    reviewed_head: str | None = None
    reviewed_base: str | None = None
    verdict_url: str | None = None
    open_findings: tuple[Finding, ...] = ()
    ci_failures: tuple[CIJobLog, ...] = ()
    qa_failures: tuple[str, ...] = ()
    instruction: str | None = None
    resume_cause: str | None = None
    resume_prose: str | None = None
    retry_of: str | None = None


@dataclass(frozen=True)
class AttemptRecord:
    kind: MemoryKind
    text: str
    head: str | None
    author: str
    url: str | None
    accepted_at: datetime
    comment_id: str
    stale: bool


@dataclass(frozen=True)
class ReviewTarget:
    head: str
    base_branch: str
    round: str
    risk: str | None = None
    changed_lines: int | None = None
    source: str | None = None
    break_glass: bool = False
    local_gate_head: str | None = None
    update: UpdateScope | None = None
    rebase: RebaseScope | None = None
    stack: StackedOn | None = None
    reviewed_head: str | None = None
    reviewed_base: str | None = None
    verdict_url: str | None = None
    open_findings: tuple[Finding, ...] = ()
    qa_report: QaEvidence | None = None
    ci_status: str | None = None
    independent_check_first: bool = field(default=True, init=False)


@dataclass(frozen=True)
class CanonicalFacts:
    intent: IntentSnapshot
    memory: TicketMemory | None = None
    receipts: tuple[EvidenceReceipt, ...] = ()
    planner: PlannerConstraints | None = None
    obligations: BuilderObligations | None = None
    fix_delta: FixDelta | None = None
    review_target: ReviewTarget | None = None
    brief_text: str | None = None
    builder_conclusion: str | None = None


@dataclass(frozen=True)
class RoleContext:
    role: Role
    intent: IntentSnapshot
    version: int = VERSION
    evidence_identities: tuple[EvidenceIdentity, ...] = ()
    planner: PlannerConstraints | None = None
    obligations: BuilderObligations | None = None
    fix_delta: FixDelta | None = None
    review_target: ReviewTarget | None = None
    prior_failed_attempts: tuple[AttemptRecord, ...] = ()
    memory_notes: tuple[AttemptRecord, ...] = ()


def evidence_identity(
    receipt: EvidenceReceipt, *, intent: IntentSnapshot, head: str | None, now: int | None = None
) -> EvidenceIdentity:
    stale = (
        receipt.issue_key != intent.issue_key
        or receipt.intent_revision != intent.revision
        or not any(req.id == receipt.requirement_id for req in intent.requirements)
        or (head is not None and receipt.tested_head != head)
        or (now is not None and receipt.expires_at is not None and now >= receipt.expires_at)
    )
    return EvidenceIdentity(
        issue_key=receipt.issue_key,
        intent_revision=receipt.intent_revision,
        requirement_id=receipt.requirement_id,
        tested_head=receipt.tested_head,
        kind=receipt.kind,
        object_key=receipt.object_key,
        sha256=receipt.sha256,
        expires_at=receipt.expires_at,
        environment=receipt.environment,
        stale=stale,
    )


def build_role_context(role: Role, facts: CanonicalFacts, *, now: int | None = None) -> RoleContext:
    active = tuple(r for r in facts.intent.decisions if r.status in ("accepted", "conflict"))
    intent = replace(facts.intent, decisions=active)
    attempts: list[AttemptRecord] = []
    notes: list[AttemptRecord] = []
    entries = facts.memory.entries if role != "review" and facts.memory else ()
    for entry in entries:
        if entry.kind == "failed-approach" and role != "fix":
            continue
        records = attempts if entry.kind == "failed-approach" else notes
        records.append(
            AttemptRecord(
                kind=entry.kind,
                text=entry.text,
                head=entry.head,
                author=entry.author,
                url=entry.url,
                accepted_at=entry.accepted_at,
                comment_id=entry.comment_id,
                stale=entry.stale,
            )
        )

    context = RoleContext(
        role=role,
        intent=intent,
        planner=facts.planner if role == "plan" else None,
        obligations=facts.obligations if role == "build" else None,
        fix_delta=facts.fix_delta if role == "fix" else None,
        review_target=facts.review_target if role == "review" else None,
        prior_failed_attempts=tuple(attempts),
        memory_notes=tuple(notes),
    )
    if not (context.planner or context.obligations or context.fix_delta or context.review_target):
        raise ValueError(f"missing role inputs for {role!r}")
    return attach_evidence(context, receipts=facts.receipts, now=now)


def attach_evidence(
    context: RoleContext,
    *,
    receipts: Sequence[EvidenceReceipt] = (),
    findings: FindingsEvidence | None = None,
    ci: CIEvidence | None = None,
    qa: QaEvidence | None = None,
    instructions: InstructionsEvidence | None = None,
    now: int | None = None,
) -> RoleContext:
    target = context.fix_delta or context.review_target
    if receipts:
        head = target.head if target else None
        if context.obligations:
            head = context.obligations.start_head
        identities = tuple(evidence_identity(r, intent=context.intent, head=head, now=now) for r in receipts)
        context = replace(context, evidence_identities=context.evidence_identities + identities)
    if target is None:
        return context
    if findings is not None:
        target = replace(
            target,
            reviewed_head=findings.reviewed_head,
            reviewed_base=findings.reviewed_base,
            verdict_url=findings.verdict_url,
            open_findings=findings.findings,
        )
    if isinstance(target, ReviewTarget):
        if qa is not None:
            target = replace(target, qa_report=qa)
        if ci is not None and ci.failed_checks:
            target = replace(target, ci_status="failure")
        return replace(context, review_target=target)

    if ci is not None:
        target = replace(target, ci_failures=ci.jobs)
    if instructions is not None:
        target = replace(
            target,
            instruction=target.instruction or instructions.prior_instruction,
            resume_cause=instructions.cause,
            resume_prose=instructions.prose,
            retry_of=instructions.retry_of,
        )
    return replace(context, fix_delta=target)
