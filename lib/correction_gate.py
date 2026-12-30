import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import ClassVar, Literal, TypeGuard, get_args

from lib.feeder.runner import validate_linear_branch
from lib.feeder_gates import ATTENTION_CYCLE, GateLines, Ref, RefStatus, Wait, blocker_waits
from lib.project_identity import InvalidRepoError, normalize_repo
from lib.verified_dependency import (
    VerifiedDependencyEvidence, VerifiedDependencyPolicy, VerifiedDependencyResult, evaluate_blocker_waits, is_full_sha,
    is_sha256_digest,
)

CorrectionGateReason = Literal[
    "correction-disabled", "correction-unpaired", "correction-unauthorized", "correction-blocker-missing",
    "correction-cycle", "correction-conflict", "correction-stale", "correction-unverified",
    "correction-inherited-approval",
]
CORRECTION_GATE_REASONS = frozenset(get_args(CorrectionGateReason))
Files = tuple[tuple[str, str], ...]
_TICKET_KEY = {"github": re.compile(r"[1-9][0-9]*"), "linear": re.compile(r"[A-Za-z][A-Za-z0-9]{0,9}-[1-9][0-9]*")}
_STALE_RESULT_CODES = frozenset({"moved-head", "moved-base", "stale-read", "stale-evidence", "contract-digest-mismatch"})
_NATIVE_COMPLETION_RELEASES = frozenset({"correction-disabled", "correction-unverified"})


class CorrectionRefused(ValueError):
    """A refusal that carries only a fixed reason code, never a source detail."""

    def __init__(self, reason: CorrectionGateReason) -> None:
        if reason not in CORRECTION_GATE_REASONS:
            raise ValueError("unknown correction gate reason")
        super().__init__(reason)
        self.reason = reason
        self.__suppress_context__ = True


@dataclass(frozen=True)
class PreparedCorrection:
    source: Ref
    correction: Ref
    branch: str
    source_head_sha: str = field(repr=False)
    base_sha: str = field(repr=False)
    source_artifact_digest: str = field(repr=False)
    files: Files = field(repr=False)
    plan_branch: str | None = field(default=None, repr=False)
    plan_source_sha: str | None = field(default=None, repr=False)
    plan_base_sha: str | None = field(default=None, repr=False)
    plan_files: Files | None = field(default=None, repr=False)


@dataclass(frozen=True)
class CorrectionPairing:
    consumer: Ref
    prepared: PreparedCorrection
    correction_pr: int
    correction_head_sha: str = field(repr=False)
    correction_artifact_digest: str = field(repr=False)
    operator: str = field(repr=False)
    private: bool = False
    authorized: bool = False


@dataclass(frozen=True)
class SelectedCorrection:
    """The correction's own revision. It is eligible for work, not cleared to merge."""

    human_reconciliation: ClassVar[Literal[True]] = True
    correction: Ref
    repo: str
    head_sha: str = field(repr=False)
    base_sha: str = field(repr=False)
    artifact_digest: str = field(repr=False)
    files: Files = field(repr=False)


@dataclass(frozen=True)
class CorrectionDecision:
    consumer: Ref
    reasons: tuple[CorrectionGateReason, ...]
    selected: SelectedCorrection | None = None


@dataclass(frozen=True)
class RelationshipReport:
    decisions: Mapping[Ref, CorrectionDecision]
    resolved: Mapping[Ref, CorrectionPairing]
    untouched: frozenset[Ref]


def _canon_ref(ref: object) -> Ref | None:
    if not isinstance(ref, Ref) or not isinstance(ref.key, str) or ref.tracker not in _TICKET_KEY:
        return None
    if _TICKET_KEY[ref.tracker].fullmatch(ref.key) is None:
        return None
    try:
        return Ref(ref.tracker, normalize_repo(ref.repo), ref.key.upper())
    except InvalidRepoError:
        return None


def _valid_files(files: object) -> TypeGuard[Files]:
    return (
        type(files) is tuple and bool(files)
        and all(
            type(item) is tuple and len(item) == 2 and isinstance(item[0], str) and bool(item[0].strip())
            and is_sha256_digest(item[1])
            for item in files
        )
        and len({path for path, _ in files}) == len(files)
    )


def _canon_pairing(pairing: object) -> CorrectionPairing:
    consumer = _canon_ref(pairing.consumer) if isinstance(pairing, CorrectionPairing) else None
    if not isinstance(pairing, CorrectionPairing) or consumer is None:
        raise CorrectionRefused("correction-unpaired")
    prepared = pairing.prepared
    if isinstance(prepared, PreparedCorrection):
        files, plan_files = prepared.files, prepared.plan_files
        prepared = replace(
            prepared,
            source=_canon_ref(prepared.source) or prepared.source,
            correction=_canon_ref(prepared.correction) or prepared.correction,
            files=tuple(sorted(files)) if _valid_files(files) else files,
            plan_files=tuple(sorted(plan_files)) if _valid_files(plan_files) else plan_files,
        )
    return replace(pairing, consumer=consumer, prepared=prepared)


def _has_refs(pairing: CorrectionPairing) -> bool:
    prepared = pairing.prepared
    return (
        isinstance(prepared, PreparedCorrection)
        and _canon_ref(prepared.source) is not None and _canon_ref(prepared.correction) is not None
    )


def _pairing_reasons(pairing: CorrectionPairing) -> set[CorrectionGateReason]:
    found: set[CorrectionGateReason] = set()
    if (
        pairing.private is not True or pairing.authorized is not True
        or not isinstance(pairing.operator, str) or not pairing.operator.strip()
    ):
        found.add("correction-unauthorized")
    if not _has_refs(pairing):
        return found | {"correction-unpaired"}
    prepared = pairing.prepared
    if (
        prepared.source.repo != prepared.correction.repo
        or validate_linear_branch(prepared.branch, issue_key=prepared.correction.key) is not None
        or type(pairing.correction_pr) is not int or pairing.correction_pr < 1
        or not _valid_files(prepared.files)
    ):
        found.add("correction-unpaired")
    plan_drift = any(planned is not None and planned != bound for planned, bound in (
        (prepared.plan_branch, prepared.branch), (prepared.plan_source_sha, prepared.source_head_sha),
        (prepared.plan_base_sha, prepared.base_sha), (prepared.plan_files, prepared.files),
    ))
    if (
        plan_drift
        or not all(map(is_full_sha, (prepared.source_head_sha, prepared.base_sha, pairing.correction_head_sha)))
        or not all(map(is_sha256_digest, (prepared.source_artifact_digest, pairing.correction_artifact_digest)))
    ):
        found.add("correction-stale")
    return found


def _with_plan(pairing: CorrectionPairing) -> CorrectionPairing:
    """Fill each omitted plan field with its bound value, so leaving one out is not a difference."""
    prepared = pairing.prepared
    if not isinstance(prepared, PreparedCorrection):
        return pairing
    return replace(pairing, prepared=replace(
        prepared,
        plan_branch=prepared.branch if prepared.plan_branch is None else prepared.plan_branch,
        plan_source_sha=prepared.source_head_sha if prepared.plan_source_sha is None else prepared.plan_source_sha,
        plan_base_sha=prepared.base_sha if prepared.plan_base_sha is None else prepared.plan_base_sha,
        plan_files=prepared.files if prepared.plan_files is None else prepared.plan_files,
    ))


def _conflicts(left: CorrectionPairing, right: CorrectionPairing) -> bool:
    same_repo = left.prepared.correction.repo == right.prepared.correction.repo
    if not (
        left.prepared.source == right.prepared.source or left.prepared.correction == right.prepared.correction
        or same_repo and (left.correction_pr == right.correction_pr or left.prepared.branch == right.prepared.branch)
    ):
        return False
    return _with_plan(left).prepared != _with_plan(right).prepared or (
        (left.correction_pr, left.correction_head_sha, left.correction_artifact_digest)
        != (right.correction_pr, right.correction_head_sha, right.correction_artifact_digest)
    )


def _stale_result(result: object, expected: tuple[str, str, str]) -> bool:
    if not isinstance(result, VerifiedDependencyResult) or result.reason_code in _STALE_RESULT_CODES:
        return True
    actual = (result.source_sha, result.base_sha, result.artifact_digest)
    return any(
        seen != pinned and (seen is not None or result.satisfied is not False)
        for seen, pinned in zip(actual, expected, strict=True)
    )


def _cyclic_refs(blockers: Mapping[Ref, set[Ref]], pairings: Sequence[CorrectionPairing]) -> set[Ref]:
    edges = {ref: set(named) for ref, named in blockers.items()}
    for pairing in pairings:
        source, correction = pairing.prepared.source, pairing.prepared.correction
        edges.setdefault(pairing.consumer, set()).update((source, correction))
        edges.setdefault(correction, set()).add(source)
        edges.setdefault(source, set())
    waits = blocker_waits({ref: GateLines(blocked_by=frozenset(named)) for ref, named in edges.items()}, {})
    in_both_roles = {item.prepared.source for item in pairings} & {item.prepared.correction for item in pairings}
    return in_both_roles | {ref for ref, wait in waits.items() if wait.attention == ATTENTION_CYCLE}


def check_relationships(
    pairings: Sequence[CorrectionPairing],
    gated: Mapping[Ref, GateLines],
    *,
    results: Mapping[tuple[Ref, Ref], VerifiedDependencyResult] | None = None,
    known_corrections: Collection[Ref] = (),
    enabled: bool = False,
) -> RelationshipReport:
    """Check each consumer's correction pairing. No reasons means well formed, not eligible or mergeable."""
    if not isinstance(pairings, Sequence):
        raise CorrectionRefused("correction-unpaired")
    canonical = [_canon_pairing(pairing) for pairing in pairings]
    linked = [pairing for pairing in canonical if _has_refs(pairing)]
    known = {_canon_ref(ref) or ref for ref in known_corrections} | {
        pairing.prepared.correction for pairing in canonical
        if isinstance(pairing.prepared, PreparedCorrection) and isinstance(pairing.prepared.correction, Ref)
    }
    names: dict[Ref, list[Ref]] = {}
    blockers: dict[Ref, set[Ref]] = {}
    for ref, lines in gated.items():
        consumer = _canon_ref(ref) or ref
        names.setdefault(consumer, []).append(ref)
        blockers.setdefault(consumer, set()).update(_canon_ref(item) or item for item in lines.blocked_by)
    scope = {pairing.consumer for pairing in canonical} | {ref for ref, named in blockers.items() if named & known}
    untouched = frozenset(ref for consumer, refs in names.items() if consumer not in scope for ref in refs)

    if enabled is not True:
        off = {
            ref: CorrectionDecision(ref, ("correction-disabled",))
            for consumer in scope for ref in names.get(consumer, [consumer])
        }
        return RelationshipReport(MappingProxyType(off), MappingProxyType({}), untouched)

    verified: dict[tuple[Ref, Ref], list[VerifiedDependencyResult]] = {}
    for (consumer, blocker), result in (results or {}).items():
        verified.setdefault((_canon_ref(consumer) or consumer, _canon_ref(blocker) or blocker), []).append(result)
    cyclic = _cyclic_refs(blockers, linked)
    decisions: dict[Ref, CorrectionDecision] = {}
    resolved: dict[Ref, CorrectionPairing] = {}
    for consumer in scope:
        found: set[CorrectionGateReason] = set()
        mine = [pairing for pairing in canonical if pairing.consumer == consumer]
        paired = {pairing.prepared.correction for pairing in mine if _has_refs(pairing)}
        if not mine or (blockers.get(consumer, set()) & known) - paired:
            found.add("correction-unpaired")
        if len(names.get(consumer, ())) > 1 or any(_with_plan(pairing) != _with_plan(mine[0]) for pairing in mine):
            found.add("correction-conflict")
        for pairing in mine:
            found |= _pairing_reasons(pairing)
            if not _has_refs(pairing):
                continue
            prepared = pairing.prepared
            pinned = {
                prepared.source: (prepared.source_head_sha, prepared.base_sha, prepared.source_artifact_digest),
                prepared.correction: (
                    pairing.correction_head_sha, prepared.base_sha, pairing.correction_artifact_digest,
                ),
            }
            if not pinned.keys() <= blockers.get(consumer, set()):
                found.add("correction-blocker-missing")
            if {consumer, *pinned} & cyclic:
                found.add("correction-cycle")
            if any(_conflicts(pairing, other) for other in linked):
                found.add("correction-conflict")
            for blocker, expected in pinned.items():
                seen = verified.get((consumer, blocker), [])
                if len(seen) > 1:
                    found.add("correction-conflict")
                if any(_stale_result(result, expected) for result in seen):
                    found.add("correction-stale")
        reasons = tuple(code for code in get_args(CorrectionGateReason) if code in found)
        for ref in names.get(consumer, [consumer]):
            decisions[ref] = CorrectionDecision(ref, reasons)
            if not reasons:
                resolved[ref] = mine[0]
    return RelationshipReport(MappingProxyType(decisions), MappingProxyType(resolved), untouched)


def _pinned_result_proves(result: VerifiedDependencyResult | None, blocker: Ref, pairing: CorrectionPairing) -> bool:
    if result is None or result.satisfied is not True or result.mode != "verified-review-head":
        return False
    policy = result.verified_policy
    return (
        policy is not None and _canon_ref(policy.dependency) == blocker
        and (policy.expected_pr_repo or "").lower() == blocker.repo
        and type(result.pr_number) is int
        and (result.pr_number == pairing.correction_pr) is (blocker == pairing.prepared.correction)
    )


def gate_verified_results(
    gated: Mapping[Ref, GateLines],
    results: Mapping[tuple[Ref, Ref], VerifiedDependencyResult],
    pairings: Sequence[CorrectionPairing],
    *,
    known_corrections: Collection[Ref] = (),
    enabled: bool = False,
) -> tuple[Mapping[tuple[Ref, Ref], VerifiedDependencyResult], Mapping[Ref, CorrectionDecision]]:
    """Drop every result of a paired consumer unless the source and the correction each have an exact one."""
    report = check_relationships(
        pairings, gated, results=results, known_corrections=known_corrections, enabled=enabled,
    )
    by_edge = {
        (_canon_ref(consumer) or consumer, _canon_ref(blocker) or blocker): result
        for (consumer, blocker), result in results.items()
    }
    decisions = dict(report.decisions)
    for ref, pairing in report.resolved.items():
        edges = (pairing.prepared.source, pairing.prepared.correction)
        if not all(
            _pinned_result_proves(by_edge.get((pairing.consumer, blocker)), blocker, pairing) for blocker in edges
        ):
            decisions[ref] = CorrectionDecision(ref, ("correction-unverified",))
    refused = {_canon_ref(ref) or ref for ref, decision in decisions.items() if decision.reasons}
    kept = {edge: result for edge, result in results.items() if (_canon_ref(edge[0]) or edge[0]) not in refused}
    return MappingProxyType(kept), MappingProxyType(decisions)


def correction_blocker_waits(
    gated: Mapping[Ref, GateLines],
    statuses: Mapping[Ref, RefStatus],
    policies: Mapping[tuple[Ref, Ref], VerifiedDependencyPolicy],
    evidence: Mapping[tuple[Ref, Ref], VerifiedDependencyEvidence],
    pairings: Sequence[CorrectionPairing],
    *,
    now: float,
    known_corrections: Collection[Ref] = (),
    enabled: bool = False,
) -> tuple[dict[Ref, Wait], Mapping[tuple[Ref, Ref], VerifiedDependencyResult], Mapping[Ref, CorrectionDecision]]:
    """`evaluate_blocker_waits`, with each paired consumer's results gated first.

    An invalid relationship holds its consumer even when the native blockers have all completed.
    """
    _, results = evaluate_blocker_waits(gated, statuses, policies, evidence, now=now)
    kept, decisions = gate_verified_results(
        gated, results, pairings, known_corrections=known_corrections, enabled=enabled,
    )
    waits = blocker_waits(gated, statuses, verified_review_heads=kept)
    for ref, decision in decisions.items():
        if not _NATIVE_COMPLETION_RELEASES.issuperset(decision.reasons):
            waits.setdefault(ref, Wait("waiting on its paired correction"))
    return waits, kept, decisions
