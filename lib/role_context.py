from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime
from functools import cache
from types import UnionType
from typing import TYPE_CHECKING, Literal, get_args, get_origin, get_type_hints

from lib import intent_snapshot
from lib.dispatch.qa import QaEvidence
from lib.dispatch.types import StackedOn
from lib.evidence.ci import CIJobLog
from lib.evidence.findings import Finding
from lib.factory_md import CheckCommand
from lib.intent_snapshot import IntentSnapshot
from lib.ticket_memory import Kind as MemoryKind
from lib.update_check import RebaseScope, UpdateScope

if TYPE_CHECKING:
    from lib.evidence.ci import CIEvidence
    from lib.evidence.findings import FindingsEvidence
    from lib.evidence.instructions import InstructionsEvidence
    from lib.evidence.receipt import EvidenceReceipt
    from lib.ticket_memory import TicketMemory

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
    truncated: bool = False
    omissions: tuple[str, ...] = ()


@dataclass(frozen=True)
class LegacyFallback:
    brief_text: str | None
    evidence: dict[str, object] | None
    decisions: list[dict[str, object]]
    proof: list[dict[str, object]]
    plan_text: str | None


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


def build_role_context(
    role: Role, facts: CanonicalFacts, *, now: int | None = None, max_bytes: int = DEFAULT_MAX_BYTES
) -> RoleContext:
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
    return attach_evidence(context, receipts=facts.receipts, now=now, max_bytes=max_bytes)


def attach_evidence(
    context: RoleContext,
    *,
    receipts: Sequence[EvidenceReceipt] = (),
    findings: FindingsEvidence | None = None,
    ci: CIEvidence | None = None,
    qa: QaEvidence | None = None,
    instructions: InstructionsEvidence | None = None,
    now: int | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> RoleContext:
    target = context.fix_delta or context.review_target
    if receipts:
        head = target.head if target else None
        if context.obligations:
            head = context.obligations.start_head
        identities = tuple(evidence_identity(r, intent=context.intent, head=head, now=now) for r in receipts)
        context = replace(context, evidence_identities=context.evidence_identities + identities)
    if target is None:
        return _fit_budget(context, max_bytes)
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
        return _fit_budget(replace(context, review_target=target), max_bytes)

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
    return _fit_budget(replace(context, fix_delta=target), max_bytes)


def _json_value(value):
    if isinstance(value, IntentSnapshot):
        return intent_snapshot.to_record(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return {item.name: getattr(value, item.name) for item in fields(value)}


def _encoded(value: RoleContext | AttemptRecord) -> bytes:
    return json.dumps(value, default=_json_value, separators=(",", ":"), allow_nan=False).encode()


def to_record(context: RoleContext) -> dict[str, object]:
    if type(context) is not RoleContext:
        raise TypeError("expected a RoleContext")
    return json.loads(_encoded(context))


def _fit_budget(context: RoleContext, max_bytes: int) -> RoleContext:
    def omit(name: str, **changes) -> RoleContext:
        omissions = context.omissions if name in context.omissions else (*context.omissions, name)
        return replace(context, truncated=True, omissions=omissions, **changes)

    def fits() -> bool:
        return len(_encoded(context)) <= max_bytes

    if fits():
        return context

    if context.planner and context.planner.prior_plan:
        context = omit("prior_plan", planner=replace(context.planner, prior_plan=None))
    if context.obligations and context.obligations.plan_text:
        context = omit("plan_text", obligations=replace(context.obligations, plan_text=None))
    delta = context.fix_delta
    if delta and any(job.log_tail for job in delta.ci_failures):
        jobs = tuple(replace(job, log_tail=None) for job in delta.ci_failures)
        context = omit("log_tail", fix_delta=replace(delta, ci_failures=jobs))
    if context.fix_delta and context.fix_delta.resume_prose and not fits():
        context = omit("resume_prose", fix_delta=replace(context.fix_delta, resume_prose=None))
    if context.fix_delta and context.fix_delta.instruction and not fits():
        context = omit("instruction", fix_delta=replace(context.fix_delta, instruction=None))

    if context.memory_notes and not fits():
        notes = context.memory_notes
        context = omit("memory_notes", memory_notes=())
        remaining = max_bytes - len(_encoded(context))
        first = len(notes)
        for note in reversed(notes):
            comma_bytes = 0 if first == len(notes) else 1
            remaining -= len(_encoded(note)) + comma_bytes
            if remaining < 0:
                break
            first -= 1
        context = replace(context, memory_notes=notes[first:])

    for limit in (160, 0):
        if fits():
            return context
        target = context.fix_delta or context.review_target
        if target and any(len(f.text) > limit for f in target.open_findings):
            findings = tuple(replace(f, text=f.text[:limit]) for f in target.open_findings)
            key = "fix_delta" if context.fix_delta else "review_target"
            context = omit("open_findings.text", **{key: replace(target, open_findings=findings)})
        if any(len(a.text) > limit for a in context.prior_failed_attempts):
            attempts = tuple(replace(a, text=a.text[:limit]) for a in context.prior_failed_attempts)
            context = omit("prior_failed_attempts.text", prior_failed_attempts=attempts)

    return context if fits() else omit("budget-floor")


_schema = cache(get_type_hints)


def _decode(expected, value: object):
    origin = get_origin(expected)
    args = get_args(expected)
    if origin is UnionType and len(args) == 2 and args[1] is type(None):
        return None if value is None else _decode(args[0], value)
    if origin is tuple and isinstance(value, list):
        return tuple(_decode(args[0], item) for item in value)
    if origin is Literal and value in args:
        return value
    if expected is datetime and isinstance(value, str):
        at = datetime.fromisoformat(value)
        if at.tzinfo is not None:
            return at
    if expected is float and (type(value) is int or type(value) is float and math.isfinite(value)):
        return value
    if expected in (str, int, bool) and type(value) is expected:
        return value
    if is_dataclass(expected) and isinstance(value, dict):
        schema = _schema(expected)
        if value.keys() != schema.keys():
            raise ValueError(f"invalid {expected.__name__} fields")
        data = {}
        for item in fields(expected):
            field_value = _decode(schema[item.name], value[item.name])
            if item.init:
                data[item.name] = field_value
            elif field_value != item.default:
                raise ValueError(f"invalid {item.name}")
        return expected(**data)
    raise ValueError(f"invalid value for {expected}")


def read_record(record: Mapping[str, object]) -> RoleContext:
    if not isinstance(record, Mapping) or type(record.get("version")) is not int or record["version"] != VERSION:
        raise ValueError("unsupported role context version")
    intent = record.get("intent")
    if not isinstance(intent, dict) or type(intent.get("version")) is not int:
        raise ValueError("missing versioned intent")
    raw = dict(intent)
    del raw["version"]
    context = _decode(RoleContext, {**record, "intent": raw})
    if context.intent != intent_snapshot.read_record(intent):
        raise ValueError("invalid intent revision")
    if any(r.status not in ("accepted", "conflict") for r in context.intent.decisions):
        raise ValueError("inactive decision")
    parts = {
        "plan": context.planner, "build": context.obligations,
        "fix": context.fix_delta, "review": context.review_target,
    }
    if [role for role, part in parts.items() if part is not None] != [context.role]:
        raise ValueError("incorrect role context inputs")
    if (context.role != "fix" and context.prior_failed_attempts) or (context.role == "review" and context.memory_notes):
        raise ValueError("unexpected role memory")
    if any(a.kind != "failed-approach" for a in context.prior_failed_attempts) or any(
        a.kind == "failed-approach" for a in context.memory_notes
    ):
        raise ValueError("invalid memory grouping")
    if context.truncated != bool(context.omissions):
        raise ValueError("inconsistent truncation status")
    for identity in context.evidence_identities:
        if not (
            identity.issue_key.strip() and identity.environment.strip()
            and re.fullmatch(r"[0-9a-f]{16}", identity.intent_revision)
            and re.fullmatch(r"req-[0-9a-f]{12}(?:-[0-9]+)?", identity.requirement_id)
            and re.fullmatch(r"[0-9a-f]{40}", identity.tested_head)
            and re.fullmatch(r"[0-9a-f]{64}", identity.sha256)
            and re.fullmatch(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", identity.object_key)
            and ".." not in identity.object_key and "." not in identity.object_key.split("/")
        ):
            raise ValueError("invalid evidence identity")
    return context


def from_job_detail(action: str, detail: Mapping[str, object]) -> RoleContext | LegacyFallback:
    if "role_context" in detail:
        context = read_record(detail["role_context"])
        if context.role != action:
            raise ValueError("role context does not match job action")
        return context
    has_evidence = action in ("review", "fix", "resume") or detail.get("resume") is True
    return LegacyFallback(
        brief_text=detail.get("brief_text") if action in ("plan", "build") else None,
        evidence=detail.get("evidence") if has_evidence else None,
        decisions=detail.get("decisions", []),
        proof=detail.get("proof", []) if action in ("build", "fix") else [],
        plan_text=detail.get("plan_text") if action in ("plan", "build", "fix") else None,
    )
