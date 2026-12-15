"""Replay QA-ownership disputes with a computed-style measurement standing in for QA coverage.

An offline counterfactual: no live verdict, gate or reviewer authority reads it.
Each dispute is a review criterion that the QA coverage gate blocked because no
QA lane owns it. The `measured` policy lets a revision-bound computed-style
receipt cover that criterion. Independent rulings, never approval rates, decide
which verdicts were right.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Literal, NamedTuple

from lib.evidence.receipt import EvidenceReceipt

Verdict = Literal["approve", "block"]
Rejection = Literal[
    "multi-step", "missing-provenance", "stale-intent", "wrong-head", "different-requirement", "wrong-viewport",
    "expired",
]
Delta = Literal["unchanged", "unchanged-head-resolution", "newly-caught", "missed-defect", "unknown"]
COVERAGE_GAP = "coverage-gap"
MEASURED_MISMATCH = "measured-mismatch"


@dataclass(frozen=True)
class StyleRequirement:
    id: str
    selector: str
    property: str
    expected: str
    viewport: tuple[int, int]
    multi_step: bool = False


@dataclass(frozen=True)
class Measurement:
    receipt: EvidenceReceipt | None
    selector: str
    property: str
    value: str
    viewport: tuple[int, int]


@dataclass(frozen=True)
class Ruling:
    source: str
    requirement_met: bool
    defects: frozenset[str] = frozenset()

    @property
    def verdict(self) -> Verdict:
        return "approve" if self.requirement_met and not self.defects else "block"


@dataclass(frozen=True)
class Dispute:
    case_id: str
    pr: int
    head: str
    intent_revision: str
    requirement: StyleRequirement
    now: int
    measurement: Measurement | None
    found: frozenset[str]
    ruling: Ruling | None

    @property
    def unit(self) -> tuple[int, str, str]:
        return self.pr, self.requirement.id, self.head


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    basis: tuple[str, ...]
    rejected: tuple[Rejection, ...] = ()


def rejections(dispute: Dispute) -> tuple[Rejection, ...]:
    requirement, measurement = dispute.requirement, dispute.measurement
    if requirement.multi_step:
        return ("multi-step",)
    if measurement is None or measurement.receipt is None:
        return ("missing-provenance",)
    receipt = measurement.receipt
    failed: tuple[tuple[Rejection, bool], ...] = (
        ("stale-intent", receipt.intent_revision != dispute.intent_revision),
        ("wrong-head", receipt.tested_head != dispute.head),
        ("different-requirement", receipt.requirement_id != requirement.id
         or (measurement.selector, measurement.property) != (requirement.selector, requirement.property)),
        ("wrong-viewport", measurement.viewport != requirement.viewport),
        ("expired", receipt.expires_at is not None and dispute.now >= receipt.expires_at),
    )
    return tuple(reason for reason, hit in failed if hit)


def current(dispute: Dispute) -> Decision:
    return Decision("block", (COVERAGE_GAP, *sorted(dispute.found)))


def measured(dispute: Dispute) -> Decision:
    rejected = rejections(dispute)
    if rejected or dispute.measurement is None:
        return replace(current(dispute), rejected=rejected)
    mismatch = (MEASURED_MISMATCH,) if dispute.measurement.value != dispute.requirement.expected else ()
    basis = (*mismatch, *sorted(dispute.found))
    return Decision("block" if basis else "approve", basis)


POLICIES: dict[str, Callable[[Dispute], Decision]] = {"current": current, "measured": measured}


def delta(dispute: Dispute) -> Delta:
    ruling = dispute.ruling
    if ruling is None:
        return "unknown"
    after = measured(dispute)
    if MEASURED_MISMATCH in after.basis and not ruling.requirement_met:
        return "newly-caught"
    if current(dispute).verdict == "block" and after.verdict == "approve":
        return "unchanged-head-resolution" if ruling.verdict == "approve" else "missed-defect"
    return "unchanged"


class Count(NamedTuple):
    numerator: int
    denominator: int

    def __str__(self) -> str:
        return f"{self.numerator}/{self.denominator}"


@dataclass(frozen=True)
class PolicyScore:
    false_blocks: Count
    false_approvals: Count
    abstentions: Count
    abstained_for: dict[Rejection, int]


@dataclass(frozen=True)
class Report:
    rounds: int
    units: int
    unknown: tuple[str, ...]
    policies: dict[str, PolicyScore]
    deltas: dict[Delta, int]


def independent(disputes: Iterable[Dispute]) -> tuple[Dispute, ...]:
    units: dict[tuple[int, str, str], Dispute] = {}
    for dispute in disputes:
        kept = units.setdefault(dispute.unit, dispute)
        if replace(dispute, case_id=kept.case_id) != kept:
            raise ValueError(f"round {dispute.case_id} disagrees with {kept.case_id} on the same dispute")
    return tuple(units.values())


def _score(policy: Callable[[Dispute], Decision], units: tuple[Dispute, ...]) -> PolicyScore:
    judged = [(policy(u), u.ruling) for u in units if u.ruling is not None]
    good = [d for d, r in judged if r.verdict == "approve"]
    bad = [d for d, r in judged if r.verdict == "block"]
    rejected = Counter(reason for u in units for reason in policy(u).rejected)
    return PolicyScore(
        false_blocks=Count(sum(d.verdict == "block" for d in good), len(good)),
        false_approvals=Count(sum(d.verdict == "approve" for d in bad), len(bad)),
        abstentions=Count(sum(bool(policy(u).rejected) for u in units), len(units)),
        abstained_for=dict(rejected),
    )


def score(disputes: Iterable[Dispute]) -> Report:
    rounds = list(disputes)
    units = independent(rounds)
    return Report(
        rounds=len(rounds),
        units=len(units),
        unknown=tuple(u.case_id for u in units if u.ruling is None),
        policies={name: _score(policy, units) for name, policy in POLICIES.items()},
        deltas=dict(Counter(delta(u) for u in units)),
    )


def render(report: Report) -> str:
    lines = [f"{report.rounds} rounds, {report.units} independent disputes, {len(report.unknown)} unadjudicated"]
    for name, s in report.policies.items():
        reasons = ", ".join(f"{reason} {n}" for reason, n in sorted(s.abstained_for.items()))
        lines.append(
            f"{name}: false blocks {s.false_blocks}, false approvals {s.false_approvals}, "
            f"abstentions {s.abstentions}" + (f" ({reasons})" if reasons else "")
        )
    lines.append("deltas: " + ", ".join(f"{kind} {n}" for kind, n in sorted(report.deltas.items())))
    return "\n".join(lines)
