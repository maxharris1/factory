"""Report one row per split parent: child progress beside integrated verification.

Implementation progress reads only the split tree, with a leaf done by the same
rule that closes the parent tracker. Verification reads only the acceptance
spec, is withheld unless that spec is for the parent's own initiative, and
grades through ``initiative_acceptance.accept`` at the composed head, so a
closed tracker without integrated proof stays visible. See #7014.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from lib import initiative_acceptance, split_parent, verified_delivery
from lib.feeder import IssueRecord
from lib.initiative_acceptance import AcceptanceRun, Status
from lib.initiative_evidence import Status as SliceStatus
from lib.verified_delivery import AcceptanceSpec, DeliveryOutcome


@dataclass(frozen=True)
class ChildNode:
    record: IssueRecord
    children: tuple[ChildNode, ...] = ()


@dataclass(frozen=True)
class ParentPromise:
    parent: IssueRecord
    initiative_id: str
    children: tuple[ChildNode, ...]
    spec: AcceptanceSpec
    merged: frozenset[int] = frozenset()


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


@dataclass(frozen=True)
class OutcomeRow:
    parent: int
    implementation: Progress
    verification: DeliveryOutcome
    head: str | None
    obligations: tuple[ObligationRow, ...]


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


def _verification(spec: AcceptanceSpec, now: float) -> tuple[DeliveryOutcome, AcceptanceRun | None]:
    if set(spec.merged_slices) != {s.id for s in spec.initiative.slices}:
        return "pending", None
    if spec.integrated_head is None or not spec.initiative.outcomes:
        return "missing_proof", None
    run = initiative_acceptance.accept(
        spec.initiative,
        spec.slice_evidence,
        [verified_delivery._unexpired(check, now) for check in spec.checks],
        head=spec.integrated_head,
        merged=spec.merged_slices,
        history=spec.history,
    )[-1]
    if any(v.status in ("failed", "conflict") for v in run.gaps):
        return "failed", run
    if not run.passed:
        return "missing_proof", run
    return "verified", run


def report(promise: ParentPromise, *, now: float) -> OutcomeRow:
    if promise.spec.initiative.id != promise.initiative_id:
        return OutcomeRow(promise.parent.number, _progress(promise), "missing_proof", None, ())
    verification, run = _verification(promise.spec, now)
    obligations = tuple(
        ObligationRow(
            v.obligation.outcome_id,
            v.obligation.proof.id,
            v.obligation.owner_id,
            v.slice_status,
            v.status,
            v.checked_head,
        )
        for v in (run.verdicts if run else ())
    )
    return OutcomeRow(
        promise.parent.number,
        _progress(promise),
        verification,
        promise.spec.integrated_head,
        obligations,
    )


def rows(promises: Iterable[ParentPromise], *, now: float) -> tuple[OutcomeRow, ...]:
    by_parent: dict[int, OutcomeRow] = {}
    for promise in promises:
        number = promise.parent.number
        if number in by_parent:
            raise ValueError(f"parent #{number} appears more than once")
        by_parent[number] = report(promise, now=now)
    return tuple(by_parent[number] for number in sorted(by_parent))
