"""Report one row per split parent: child progress beside integrated verification.

Implementation progress reads only the split tree, with a leaf done by the same
rule that closes the parent tracker. Verification reads only the acceptance
spec, is withheld unless that spec is for the parent's own initiative, and
grades through ``initiative_acceptance.accept`` at the composed head, so a
closed tracker without integrated proof stays visible. Failing integrated
verdicts become transition contradictions attributed against an immediate base
via ``qa_attribution.attribute_failure``, and reproduced material deferred
findings from ``initiative_findings.assess`` prevent a verified outcome. A
declared external dependency needs a live run at the composed head.
See #7014, #7015 and #7052.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Literal

from lib import initiative_acceptance, initiative_findings, qa_attribution, split_parent, verified_delivery
from lib.evidence.receipt import Verification
from lib.feeder import IssueRecord
from lib.initiative_acceptance import AcceptanceRun, Status, Verdict
from lib.initiative_evidence import Status as SliceStatus, rollup
from lib.initiative_findings import Assessment, DeferredFinding, Exposure, Recheck
from lib.qa_attribution import Attribution, LaneChecks
from lib.verified_delivery import AcceptanceSpec, DeliveryOutcome

ContradictionKind = Literal["transition", "deferred-finding"]
Reason = Literal[
    "missing",
    "stale",
    "unverified",
    "failed",
    "conflict",
    "foreign",
    "unobserved",
    "pending",
    "mocked-dependency",
    "unobserved-dependency",
]


@dataclass(frozen=True)
class ChildNode:
    record: IssueRecord
    children: tuple[ChildNode, ...] = ()


@dataclass(frozen=True)
class TransitionRun:
    outcome_id: str
    proof_id: str
    from_step: str
    to_step: str
    head: str
    base_head: str | None
    head_checks: LaneChecks
    base_checks: LaneChecks | None = None


@dataclass(frozen=True)
class Dependency:
    outcome_id: str
    name: str


@dataclass(frozen=True)
class DependencyRun:
    outcome_id: str
    name: str
    head: str
    live: bool


@dataclass(frozen=True)
class ParentPromise:
    parent: IssueRecord
    initiative_id: str
    children: tuple[ChildNode, ...]
    spec: AcceptanceSpec
    merged: frozenset[int] = frozenset()
    project_id: str = ""
    transitions: tuple[TransitionRun, ...] = ()
    findings: tuple[DeferredFinding, ...] = ()
    exposures: tuple[Exposure, ...] = ()
    rechecks: tuple[Recheck, ...] = ()
    dependencies: tuple[Dependency, ...] = ()
    dependency_runs: tuple[DependencyRun, ...] = ()


@dataclass(frozen=True)
class Progress:
    done: int
    total: int
    open: tuple[int, ...]
    tracker: str

    @property
    def complete(self) -> bool:
        return self.total > 0 and self.done == self.total


@dataclass(frozen=True)
class ObligationRow:
    outcome_id: str
    proof_id: str
    owner_id: str
    slice_status: SliceStatus
    status: Status
    checked_head: str | None
    reasons: tuple[Reason, ...] = ()


@dataclass(frozen=True)
class Contradiction:
    kind: ContradictionKind
    outcome_id: str
    proof_id: str
    owner_id: str
    from_step: str = ""
    to_step: str = ""
    head: str | None = None
    base_head: str | None = None
    attribution: Attribution | None = None
    finding: Assessment | None = None


@dataclass(frozen=True)
class OutcomeRow:
    parent: int
    implementation: Progress
    verification: DeliveryOutcome
    head: str | None
    obligations: tuple[ObligationRow, ...]
    contradictions: tuple[Contradiction, ...] = ()

    @property
    def verified_obligations(self) -> int:
        return sum(not obligation.reasons for obligation in self.obligations)


def _leaves(nodes: Iterable[ChildNode]) -> Iterator[IssueRecord]:
    for node in nodes:
        if node.children:
            yield from _leaves(node.children)
        else:
            yield node.record


def _progress(promise: ParentPromise) -> Progress:
    leaves = list(_leaves(promise.children))
    open_ = tuple(sorted(leaf.number for leaf in leaves if not split_parent._done(leaf, promise.merged)))
    parent = promise.parent
    return Progress(len(leaves) - len(open_), len(leaves), open_, f"{parent.state}/{parent.reason}")


def _run(spec: AcceptanceSpec, now: float) -> AcceptanceRun | None:
    if spec.integrated_head is None or not spec.initiative.outcomes:
        return None
    return initiative_acceptance.accept(
        spec.initiative,
        spec.slice_evidence,
        [verified_delivery._unexpired(check, now) for check in spec.checks],
        head=spec.integrated_head,
        merged=spec.merged_slices,
        history=spec.history,
    )[-1]


def _verification(spec: AcceptanceSpec, run: AcceptanceRun | None) -> DeliveryOutcome:
    if set(spec.merged_slices) != {s.id for s in spec.initiative.slices}:
        return "pending"
    if run is None:
        return "missing_proof"
    if any(v.status in ("failed", "conflict") for v in run.gaps):
        return "failed"
    return "verified" if run.passed else "missing_proof"


def _verdicts(spec: AcceptanceSpec, run: AcceptanceRun | None) -> tuple[Verdict, ...]:
    if run is not None:
        return run.verdicts
    evidence = rollup(spec.initiative, spec.slice_evidence, merged=spec.merged_slices)
    outcomes = {outcome.id: outcome for outcome in spec.initiative.outcomes}
    verdicts = []
    for finding in evidence.findings:
        outcome = outcomes[finding.obligation.outcome_id]
        verdicts.append(Verdict(finding.obligation, outcome.text, outcome.source, "missing", finding.status, None))
    return tuple(verdicts)


def _dependency_reasons(promise: ParentPromise) -> dict[str, tuple[Reason, ...]]:
    outcomes = {outcome.id for outcome in promise.spec.initiative.outcomes}
    declared: set[tuple[str, str]] = set()
    for dependency in promise.dependencies:
        if dependency.outcome_id not in outcomes:
            raise ValueError(f"dependency names unknown outcome {dependency.outcome_id}")
        if not dependency.name:
            raise ValueError(f"dependency for {dependency.outcome_id} needs a name")
        declared.add((dependency.outcome_id, dependency.name))
    head = promise.spec.integrated_head
    observed: dict[tuple[str, str], bool] = {}
    for run in promise.dependency_runs:
        key = (run.outcome_id, run.name)
        if key not in declared:
            raise ValueError(f"dependency run names undeclared dependency ({run.outcome_id}, {run.name})")
        if head is not None and run.head == head:
            observed[key] = observed.get(key, False) or run.live
    reasons: dict[str, set[Reason]] = {}
    for key in declared:
        if key not in observed:
            reasons.setdefault(key[0], set()).add("unobserved-dependency")
        elif not observed[key]:
            reasons.setdefault(key[0], set()).add("mocked-dependency")
    return {outcome_id: tuple(sorted(found)) for outcome_id, found in reasons.items()}


def _reasons(
    spec: AcceptanceSpec,
    verdict: Verdict,
    foreign: set[tuple[str, str]],
    dependency: tuple[Reason, ...],
) -> tuple[Reason, ...]:
    reasons: list[Reason] = list(dependency)
    obligation = verdict.obligation
    if verdict.status != "satisfied":
        reasons.append(verdict.status)
        if verdict.status == "missing" and verdict.slice_status == "satisfied":
            reasons.append("unobserved")
        if (obligation.outcome_id, obligation.proof.id) in foreign:
            reasons.append("foreign")
    if obligation.owner_id not in spec.merged_slices:
        reasons.append("pending")
    return tuple(sorted(reasons))


def _unexpired_recheck(recheck: Recheck, now: float) -> Recheck:
    receipt = recheck.verification.receipt
    if receipt is not None and receipt.expires_at is not None and receipt.expires_at <= now:
        return replace(recheck, verification=Verification("expired"))
    return recheck


def _transition_contradictions(
    spec: AcceptanceSpec,
    run: AcceptanceRun | None,
    transitions: Iterable[TransitionRun],
) -> list[Contradiction]:
    valid = {
        (outcome.id, proof_id)
        for outcome in spec.initiative.outcomes
        for proof_id in outcome.proof_ids
    }
    by_obligation: dict[tuple[str, str], list[TransitionRun]] = {}
    for item in transitions:
        key = (item.outcome_id, item.proof_id)
        if key not in valid:
            raise ValueError(f"transition names unknown obligation ({item.outcome_id}, {item.proof_id})")
        if spec.integrated_head is not None and item.head == spec.integrated_head:
            by_obligation.setdefault(key, []).append(item)

    if run is None:
        return []
    contradictions: list[Contradiction] = []
    for verdict in run.verdicts:
        if verdict.status not in ("failed", "conflict"):
            continue
        key = (verdict.obligation.outcome_id, verdict.obligation.proof.id)
        matched = sorted(by_obligation.get(key, ()), key=lambda item: (item.from_step, item.to_step))
        if not matched:
            contradictions.append(
                Contradiction(
                    kind="transition",
                    outcome_id=verdict.obligation.outcome_id,
                    proof_id=verdict.obligation.proof.id,
                    owner_id=verdict.obligation.owner_id,
                    head=verdict.checked_head,
                )
            )
            continue
        for item in matched:
            contradictions.append(
                Contradiction(
                    kind="transition",
                    outcome_id=verdict.obligation.outcome_id,
                    proof_id=verdict.obligation.proof.id,
                    owner_id=verdict.obligation.owner_id,
                    from_step=item.from_step,
                    to_step=item.to_step,
                    head=item.head,
                    base_head=item.base_head,
                    attribution=qa_attribution.attribute_failure(item.head_checks, item.base_checks),
                )
            )
    return contradictions


def _finding_head(assessment: Assessment, integrated_head: str | None) -> str | None:
    failing = [recheck.head for recheck in assessment.counted if not recheck.passed]
    if integrated_head in failing:
        return integrated_head
    return failing[-1] if failing else None


def _finding_contradictions(promise: ParentPromise, now: float) -> list[Contradiction]:
    if not promise.findings:
        return []
    assessments = initiative_findings.assess(
        promise.spec.initiative,
        promise.project_id,
        promise.findings,
        promise.exposures,
        (_unexpired_recheck(recheck, now) for recheck in promise.rechecks),
    )
    return [
        Contradiction(
            kind="deferred-finding",
            outcome_id=assessment.finding.outcome_id,
            proof_id=assessment.finding.proof_id,
            owner_id=assessment.finding.owner_id,
            head=_finding_head(assessment, promise.spec.integrated_head),
            finding=assessment,
        )
        for assessment in assessments
        if assessment.finding.kind == "material" and assessment.status in ("reproduced", "conflict")
    ]


def report(promise: ParentPromise, *, now: float) -> OutcomeRow:
    if promise.spec.initiative.id != promise.initiative_id:
        return OutcomeRow(promise.parent.number, _progress(promise), "missing_proof", None, ())
    dependency = _dependency_reasons(promise)
    run = _run(promise.spec, now)
    verification = _verification(promise.spec, run)
    contradictions = tuple(
        sorted(
            (
                *_transition_contradictions(promise.spec, run, promise.transitions),
                *_finding_contradictions(promise, now),
            ),
            key=lambda item: (item.kind, item.outcome_id, item.proof_id),
        )
    )
    if contradictions and verification != "pending":
        verification = "failed"
    key = initiative_acceptance.acceptance_key(promise.spec.initiative)
    foreign = {
        (check.outcome_id, check.proof.id)
        for check in promise.spec.checks
        if check.verification.receipt is not None and check.verification.receipt.issue_key != key
    }
    obligations = tuple(
        ObligationRow(
            v.obligation.outcome_id,
            v.obligation.proof.id,
            v.obligation.owner_id,
            v.slice_status,
            v.status,
            v.checked_head,
            _reasons(promise.spec, v, foreign, dependency.get(v.obligation.outcome_id, ())),
        )
        for v in _verdicts(promise.spec, run)
    )
    if verification == "verified" and any(obligation.reasons for obligation in obligations):
        verification = "missing_proof"
    return OutcomeRow(
        promise.parent.number,
        _progress(promise),
        verification,
        promise.spec.integrated_head,
        obligations,
        contradictions,
    )


def rows(promises: Iterable[ParentPromise], *, now: float) -> tuple[OutcomeRow, ...]:
    by_parent: dict[int, OutcomeRow] = {}
    for promise in promises:
        number = promise.parent.number
        if number in by_parent:
            raise ValueError(f"parent #{number} appears more than once")
        by_parent[number] = report(promise, now=now)
    return tuple(by_parent[number] for number in sorted(by_parent))
