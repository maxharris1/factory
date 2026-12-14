"""Roll up child evidence against an approved initiative, independent of merges.

Each (outcome, proof method) pair is one obligation. Evidence counts only when
it carries the approved proof method and asset pins by value, so a reused ID
for a replaced method or a revised asset reads as stale. A receipt counts only
for the current ticket of the slice that reports it. See #5006.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Literal

from lib.evidence.receipt import Verification
from lib.initiative_requirements import DesignAsset, Initiative, ProofMethod, ScopeDecision

Status = Literal["satisfied", "missing", "stale", "unverified", "unknown-owner", "failed", "conflict"]
_FALLBACK: tuple[Status, ...] = ("stale", "unverified", "unknown-owner")


@dataclass(frozen=True)
class Proof:
    outcome_id: str
    slice_id: str
    proof: ProofMethod
    assets: tuple[DesignAsset, ...]
    verification: Verification
    passed: bool


@dataclass(frozen=True)
class Obligation:
    outcome_id: str
    owner_id: str
    proof: ProofMethod
    assets: tuple[DesignAsset, ...]


@dataclass(frozen=True)
class Finding:
    obligation: Obligation
    status: Status


@dataclass(frozen=True)
class Rollup:
    initiative_id: str
    version: int
    findings: tuple[Finding, ...]
    deferred: tuple[ScopeDecision, ...]
    unmerged: tuple[str, ...]

    @property
    def gaps(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.status != "satisfied")

    @property
    def complete(self) -> bool:
        return not self.gaps


def _classify(item: Proof, obligation: Obligation, tickets: dict[str, str]) -> Status | None:
    if item.slice_id not in tickets:
        return "unknown-owner"
    if item.proof != obligation.proof or set(item.assets) != set(obligation.assets):
        return "stale"
    if item.verification.status in ("wrong-revision", "expired"):
        return "stale"
    if item.verification.status != "verified" or item.verification.receipt is None:
        return "unverified"
    if item.verification.receipt.issue_key != tickets[item.slice_id]:
        return "stale"
    return None


def _status(obligation: Obligation, evidence: list[Proof], tickets: dict[str, str]) -> Status:
    results = set()
    fallbacks = set()
    for item in evidence:
        if item.proof.id != obligation.proof.id:
            continue
        if (problem := _classify(item, obligation, tickets)) is None:
            results.add(item.passed)
        else:
            fallbacks.add(problem)
    if results == {True}:
        return "satisfied"
    if results == {False}:
        return "failed"
    if results:
        return "conflict"
    return next((s for s in _FALLBACK if s in fallbacks), "missing")


def rollup(initiative: Initiative, evidence: Iterable[Proof], *, merged: Collection[str]) -> Rollup:
    deferred = {d.outcome_id for d in initiative.removals}
    by_outcome: dict[str, list[Proof]] = {o.id: [] for o in initiative.outcomes}
    for item in evidence:
        if item.outcome_id in by_outcome:
            by_outcome[item.outcome_id].append(item)
        elif item.outcome_id not in deferred:
            raise ValueError(f"evidence names unknown outcome {item.outcome_id}")

    tickets = {s.id: s.ticket for s in initiative.slices}
    proofs = {p.id: p for p in initiative.proof_methods}
    assets = {a.id: a for a in initiative.design_assets}
    findings = []
    for outcome in initiative.outcomes:
        pins = tuple(assets[a] for a in outcome.asset_ids)
        for proof_id in outcome.proof_ids:
            obligation = Obligation(outcome.id, outcome.owner_id, proofs[proof_id], pins)
            findings.append(Finding(obligation, _status(obligation, by_outcome[outcome.id], tickets)))

    return Rollup(
        initiative.id,
        initiative.version,
        tuple(findings),
        initiative.removals,
        tuple(s.id for s in initiative.slices if s.id not in merged),
    )
