"""Evaluate standalone integrated acceptance runs against an approved initiative.

Each (outcome, proof method) obligation is graded solely from integrated checks
verified for the combined head, approved intent revision, and initiative
acceptance key. Per-slice rollup status is preserved beside each verdict so
individually passing slices with a broken combined journey remain visible with
remediation details, and acceptance history is append-only. See #4946.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from lib.evidence.receipt import Verification
from lib.initiative_evidence import Obligation, Proof, Status as SliceStatus, rollup
from lib.initiative_requirements import DesignAsset, Initiative, ProofMethod, ScopeDecision

Status = Literal["satisfied", "failed", "missing", "stale", "unverified", "conflict"]
_FALLBACK: tuple[Status, ...] = ("stale", "unverified")
_HEAD = re.compile(r"[0-9a-f]{40}")


def acceptance_key(initiative: Initiative) -> str:
    return f"{initiative.id}@acceptance"


def intent_revision(initiative: Initiative) -> str:
    return initiative.intent_digest[:16]


@dataclass(frozen=True)
class Check:
    outcome_id: str
    proof: ProofMethod
    assets: tuple[DesignAsset, ...]
    head: str
    verification: Verification
    passed: bool


@dataclass(frozen=True)
class Remediation:
    behavior: str
    source: str
    owner_id: str
    evidence_needed: str
    assets: tuple[DesignAsset, ...]


@dataclass(frozen=True)
class Verdict:
    obligation: Obligation
    outcome_text: str
    source: str
    status: Status
    slice_status: SliceStatus
    checked_head: str | None

    @property
    def remediation(self) -> Remediation | None:
        if self.status == "satisfied":
            return None
        return Remediation(
            self.outcome_text,
            self.source,
            self.obligation.owner_id,
            self.obligation.proof.method,
            self.obligation.assets,
        )


@dataclass(frozen=True)
class AcceptanceRun:
    initiative_id: str
    version: int
    intent_digest: str
    head: str
    merged: frozenset[str]
    verdicts: tuple[Verdict, ...]
    deferred: tuple[ScopeDecision, ...] = ()
    kind: Literal["integrated"] = "integrated"

    @property
    def gaps(self) -> tuple[Verdict, ...]:
        return tuple(v for v in self.verdicts if v.status != "satisfied")

    @property
    def passed(self) -> bool:
        return not self.gaps


def _classify(
    item: Check,
    obligation: Obligation,
    *,
    head: str,
    key: str,
    revision: str,
    slice_tickets: frozenset[str],
) -> Status | None:
    if item.head != head:
        return "stale"
    if item.proof != obligation.proof or set(item.assets) != set(obligation.assets):
        return "stale"
    if item.verification.status in ("wrong-revision", "expired"):
        return "stale"
    if item.verification.status != "verified" or item.verification.receipt is None:
        return "unverified"
    receipt = item.verification.receipt
    if (
        receipt.tested_head != head
        or receipt.intent_revision != revision
        or receipt.issue_key != key
        or receipt.issue_key in slice_tickets
    ):
        return "stale"
    return None


def _grade(
    obligation: Obligation,
    checks: list[Check],
    *,
    head: str,
    key: str,
    revision: str,
    slice_tickets: frozenset[str],
    carried: bool,
) -> tuple[Status, str | None]:
    matching = [item for item in checks if item.proof.id == obligation.proof.id]
    if not matching:
        return ("satisfied", head) if carried else ("missing", None)
    results = set()
    fallbacks = set()
    for item in matching:
        problem = _classify(item, obligation, head=head, key=key, revision=revision, slice_tickets=slice_tickets)
        if problem is None:
            results.add(item.passed)
        else:
            fallbacks.add(problem)
    if results == {True}:
        return "satisfied", head
    if results == {False}:
        return "failed", head
    if results:
        return "conflict", head
    return next((s for s in _FALLBACK if s in fallbacks), "missing"), None


def _prior_satisfied(history: Sequence[AcceptanceRun], *, head: str, intent_digest: str) -> frozenset[Obligation]:
    if not history:
        return frozenset()
    previous = history[-1]
    if previous.head == head and previous.intent_digest == intent_digest:
        return frozenset(v.obligation for v in previous.verdicts if v.status == "satisfied")
    return frozenset()


def accept(
    initiative: Initiative,
    slice_evidence: Iterable[Proof],
    checks: Iterable[Check],
    *,
    head: str,
    merged: Collection[str],
    history: Sequence[AcceptanceRun] = (),
) -> tuple[AcceptanceRun, ...]:
    if not isinstance(head, str) or not _HEAD.fullmatch(head):
        raise ValueError("head must be a 40-character commit SHA")
    prior_runs = tuple(history)
    if any(run.initiative_id != initiative.id for run in prior_runs):
        raise ValueError(f"history contains runs for another initiative (expected {initiative.id})")

    report = rollup(initiative, slice_evidence, merged=merged)
    deferred = {d.outcome_id for d in initiative.removals}
    by_outcome: dict[str, list[Check]] = {o.id: [] for o in initiative.outcomes}
    for item in checks:
        if item.outcome_id in by_outcome:
            by_outcome[item.outcome_id].append(item)
        elif item.outcome_id not in deferred:
            raise ValueError(f"check names unknown outcome {item.outcome_id}")

    digest = initiative.intent_digest
    key = acceptance_key(initiative)
    revision = intent_revision(initiative)
    slice_tickets = frozenset(s.ticket for s in initiative.slices)
    outcomes = {o.id: o for o in initiative.outcomes}
    carried = _prior_satisfied(prior_runs, head=head, intent_digest=digest)

    verdicts = []
    for finding in report.findings:
        obligation = finding.obligation
        outcome = outcomes[obligation.outcome_id]
        status, checked_head = _grade(
            obligation,
            by_outcome[obligation.outcome_id],
            head=head,
            key=key,
            revision=revision,
            slice_tickets=slice_tickets,
            carried=obligation in carried,
        )
        verdicts.append(Verdict(obligation, outcome.text, outcome.source, status, finding.status, checked_head))

    run = AcceptanceRun(
        initiative.id,
        initiative.version,
        digest,
        head,
        frozenset(merged),
        tuple(verdicts),
        report.deferred,
    )
    return (*prior_runs, run)
