"""Judge repeatable user harm on a journey separately from which change introduced it.

Base observations decide attribution only, never the outcome.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from lib.evidence.receipt import Verification

REPEATS = 2

Kind = Literal["screen", "transition", "style"]
Result = Literal["passed", "failed", "unobserved", "infrastructure"]
Status = Literal[
    "passed",
    "failed",
    "conflict",
    "unrepeated",
    "simulated",
    "stale",
    "wrong-criterion",
    "wrong-environment",
    "expired",
    "unverified",
    "unobserved",
    "infrastructure",
    "missing",
]
Attribution = Literal["introduced", "inherited", "unknown"]
Outcome = Literal["verified", "contradicted", "inconclusive"]
_FALLBACK: tuple[Status, ...] = (
    "simulated",
    "stale",
    "wrong-criterion",
    "wrong-environment",
    "expired",
    "unverified",
    "unobserved",
    "infrastructure",
)


@dataclass(frozen=True)
class Obligation:
    id: str
    kind: Kind
    requirement_id: str
    critical: bool = True

    @property
    def blocking(self) -> bool:
        return self.critical and self.kind != "style"


@dataclass(frozen=True)
class Conditions:
    inputs: str
    reset: str
    environment: str
    challenge: str


@dataclass(frozen=True)
class Subject:
    project: str
    issue_key: str
    intent_revision: str
    revision: str
    base_revision: str
    author: str
    verifier: str


@dataclass(frozen=True)
class Step:
    obligation_id: str
    result: Result
    verification: Verification
    simulated: bool = False
    dead_end: bool = False


@dataclass(frozen=True)
class Observation:
    id: str
    role: Literal["subject", "base"]
    project: str
    actor: str
    intent_revision: str
    revision: str
    conditions: Conditions
    steps: tuple[Step, ...]
    persisted_access: bool = False


@dataclass(frozen=True)
class Refusal:
    observation_id: str
    reason: Literal["self-attestation", "replay", "mismatched-base"]


@dataclass(frozen=True)
class Finding:
    obligation_id: str
    revision: str
    status: Status
    material: bool = False
    attribution: Attribution | None = None
    discrepancy: tuple[tuple[str, Result], ...] = ()


@dataclass(frozen=True)
class Assessment:
    subject: Subject
    outcome: Outcome
    cited: str | None
    findings: tuple[Finding, ...]
    refused: tuple[Refusal, ...]
    prior_findings: tuple[Finding, ...]

    @property
    def credited(self) -> tuple[str, ...]:
        return tuple(f.obligation_id for f in self.findings if f.status == "passed")

    @property
    def advisories(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.status == "failed" and not f.material)


def _refusal(observation: Observation, subject: Subject) -> Refusal | None:
    if observation.actor == subject.author:
        return Refusal(observation.id, "self-attestation")
    if (observation.project, observation.actor, observation.intent_revision) != (
        subject.project,
        subject.verifier,
        subject.intent_revision,
    ):
        return Refusal(observation.id, "replay")
    if observation.role == "subject" and observation.revision != subject.revision:
        return Refusal(observation.id, "replay")
    if observation.role == "base" and observation.revision != subject.base_revision:
        return Refusal(observation.id, "mismatched-base")
    return None


def _evidence(step: Step, obligation: Obligation, observation: Observation, subject: Subject) -> Status | Result:
    if step.simulated:
        return "simulated"
    status = step.verification.status
    receipt = step.verification.receipt
    requirement = step.verification.requirement
    if status == "wrong-revision":
        return "stale"
    if status == "wrong-criterion":
        return "wrong-criterion"
    if status == "expired":
        return "expired"
    if status == "absent":
        return "missing"
    if status != "verified" or receipt is None or requirement is None:
        return "unverified"
    if receipt.tested_head != observation.revision or receipt.intent_revision != observation.intent_revision:
        return "stale"
    if receipt.issue_key != subject.issue_key:
        return "wrong-criterion"
    if not receipt.requirement_id == requirement.id == obligation.requirement_id:
        return "wrong-criterion"
    if receipt.environment != observation.conditions.environment:
        return "wrong-environment"
    return step.result


def _settle(
    obligation: Obligation, subject: Subject, observations: Sequence[Observation]
) -> tuple[Status, tuple[tuple[str, Result], ...], tuple[tuple[Observation, bool], ...]]:
    """Grade each observation once; `failing` pairs each failed observation with whether it hit a dead end."""
    decided: list[tuple[str, Result]] = []
    failing: dict[str, tuple[Observation, bool]] = {}
    fallbacks: set[Status] = set()
    for observation in observations:
        for step in observation.steps:
            if step.obligation_id != obligation.id:
                continue
            grade = _evidence(step, obligation, observation, subject)
            if grade not in ("passed", "failed"):
                fallbacks.add(grade)
                continue
            if (observation.id, grade) not in decided:
                decided.append((observation.id, grade))
            if grade == "failed":
                dead_end = failing.get(observation.id, (observation, False))[1] or step.dead_end
                failing[observation.id] = (observation, dead_end)
    results = {result for _, result in decided}
    if len(results) > 1:
        status: Status = "conflict"
    elif results:
        status = results.pop() if len(decided) >= REPEATS else "unrepeated"
    else:
        status = next((s for s in _FALLBACK if s in fallbacks), "missing")
    return status, tuple(decided), tuple(failing.values())


def _matching(observation: Observation) -> tuple[Conditions, bool]:
    return observation.conditions, observation.persisted_access


def _attribute(
    obligation: Obligation,
    subject: Subject,
    failing: Sequence[tuple[Observation, bool]],
    bases: Sequence[Observation],
) -> Attribution:
    conditions = {_matching(o) for o, _ in failing}
    if len(conditions) != 1:
        return "unknown"
    matched = [o for o in bases if _matching(o) in conditions]
    base_status, _, _ = _settle(obligation, subject, matched)
    return {"passed": "introduced", "failed": "inherited"}.get(base_status, "unknown")


def _finding(
    obligation: Obligation, subject: Subject, subjects: Sequence[Observation], bases: Sequence[Observation]
) -> tuple[Finding, bool]:
    """Return the finding and whether it keeps the journey from verifying."""
    status, decided, failing = _settle(obligation, subject, subjects)
    blocking = obligation.blocking and status != "passed"
    if status not in ("failed", "conflict"):
        return Finding(obligation.id, subject.revision, status), blocking
    dead_ends = sum(1 for observation, dead_end in failing if dead_end and observation.persisted_access)
    repeated_dead_end = obligation.kind != "style" and dead_ends >= REPEATS
    discrepancy = decided if status == "conflict" else ()
    if status == "conflict":
        persisted = {o.id for o in subjects if o.persisted_access}
        if not repeated_dead_end or any(r == "passed" and i in persisted for i, r in decided):
            return Finding(obligation.id, subject.revision, status, discrepancy=discrepancy), blocking or repeated_dead_end
        status = "failed"
    material = obligation.kind != "style" and (obligation.critical or repeated_dead_end)
    attribution = _attribute(obligation, subject, failing, bases)
    return Finding(obligation.id, subject.revision, status, material, attribution, discrepancy), material or blocking


def assess(
    journey: Sequence[Obligation],
    observations: Iterable[Observation],
    *,
    subject: Subject,
    history: Sequence[Assessment] = (),
) -> tuple[Assessment, ...]:
    if any(prior.subject.project != subject.project for prior in history):
        raise ValueError(f"history contains assessments for another project (expected {subject.project})")
    known = {o.id for o in journey}
    distinct: dict[str, Observation] = {}
    for observation in observations:
        if distinct.setdefault(observation.id, observation) != observation:
            raise ValueError(f"observation id {observation.id} names two different observations")
    accepted: list[Observation] = []
    refused: list[Refusal] = []
    for observation in distinct.values():
        unknown = {s.obligation_id for s in observation.steps} - known
        if unknown:
            raise ValueError(f"observation {observation.id} names unknown obligation {sorted(unknown)[0]}")
        refusal = _refusal(observation, subject)
        if refusal is None:
            accepted.append(observation)
        else:
            refused.append(refusal)

    subjects = [o for o in accepted if o.role == "subject"]
    bases = [o for o in accepted if o.role == "base"]
    graded = [_finding(o, subject, subjects, bases) for o in journey]
    findings = tuple(f for f, _ in graded)
    gaps = [f for f, gap in graded if gap]
    if any(f.material for f in gaps):
        outcome: Outcome = "contradicted"
    elif gaps:
        outcome = "inconclusive"
    else:
        outcome = "verified"

    prior_findings: tuple[Finding, ...] = ()
    if history:
        previous = history[-1]
        prior_findings = previous.prior_findings
        if previous.subject.revision != subject.revision:
            prior_findings += tuple(f for f in previous.findings if f.status != "passed")

    assessment = Assessment(
        subject,
        outcome,
        gaps[0].obligation_id if gaps else None,
        findings,
        tuple(refused),
        prior_findings,
    )
    return (*history, assessment)
