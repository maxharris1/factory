import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, is_dataclass, replace
from math import isfinite
from types import MappingProxyType
from typing import ClassVar, Literal, Protocol, TypeGuard, TypeVar, get_args

from lib.feeder.runner import validate_linear_branch
from lib.feeder_gates import ATTENTION_CYCLE, GateLines, Ref, RefStatus, Wait, blocker_waits
from lib.project_identity import InvalidRepoError, normalize_repo
from lib.verified_dependency import (
    ReviewRecord, VerifiedDependencyEvidence, VerifiedDependencyPolicy, VerifiedDependencyResult,
    evaluate_blocker_waits, evaluate_verified_dependency, is_full_sha, is_sha256_digest,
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
    correction_files: Files = field(default=(), repr=False)


@dataclass(frozen=True)
class CorrectionDiff:
    """Every file the correction's PR changes, read at its head rather than declared in the pairing."""

    head_sha: str = field(repr=False)
    base_sha: str = field(repr=False)
    files: Files = field(repr=False)
    complete: bool = False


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


def _ordered(found: Collection[CorrectionGateReason]) -> tuple[CorrectionGateReason, ...]:
    return tuple(code for code in get_args(CorrectionGateReason) if code in found)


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


def _covers_prepared(files: Files, prepared: Files) -> bool:
    return files != prepared and {path for path, _ in prepared} <= {path for path, _ in files}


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
    corrected = pairing.correction_files
    return replace(
        pairing, consumer=consumer, prepared=prepared,
        correction_files=tuple(sorted(corrected)) if _valid_files(corrected) else corrected,
    )


def _canon_pairings(pairings: object) -> list[CorrectionPairing]:
    if not isinstance(pairings, Sequence):
        raise CorrectionRefused("correction-unpaired")
    return [_canon_pairing(pairing) for pairing in pairings]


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
        or not _valid_files(prepared.files) or not _valid_files(pairing.correction_files)
        or not _covers_prepared(pairing.correction_files, prepared.files)
    ):
        found.add("correction-unpaired")
    if pairing.correction_head_sha == prepared.source_head_sha:
        found.add("correction-inherited-approval")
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
        (left.correction_pr, left.correction_head_sha, left.correction_artifact_digest, left.correction_files)
        != (right.correction_pr, right.correction_head_sha, right.correction_artifact_digest, right.correction_files)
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


def _known_corrections(canonical: Sequence[CorrectionPairing], known_corrections: Collection[Ref]) -> set[Ref]:
    return {_canon_ref(ref) or ref for ref in known_corrections} | {
        pairing.prepared.correction for pairing in canonical
        if isinstance(pairing.prepared, PreparedCorrection) and isinstance(pairing.prepared.correction, Ref)
    }


def check_relationships(
    pairings: Sequence[CorrectionPairing],
    gated: Mapping[Ref, GateLines],
    *,
    results: Mapping[tuple[Ref, Ref], VerifiedDependencyResult] | None = None,
    known_corrections: Collection[Ref] = (),
    enabled: bool = False,
) -> RelationshipReport:
    """Check each consumer's correction pairing. No reasons means well formed, not eligible or mergeable."""
    canonical = _canon_pairings(pairings)
    linked = [pairing for pairing in canonical if _has_refs(pairing)]
    known = _known_corrections(canonical, known_corrections)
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
        reasons = _ordered(found)
        for ref in names.get(consumer, [consumer]):
            decisions[ref] = CorrectionDecision(ref, reasons)
            if not reasons:
                resolved[ref] = mine[0]
    return RelationshipReport(MappingProxyType(decisions), MappingProxyType(resolved), untouched)


Edge = tuple[Ref, Ref]
_T = TypeVar("_T")


def _canon_edge(edge: Edge) -> Edge:
    consumer, blocker = edge
    return _canon_ref(consumer) or consumer, _canon_ref(blocker) or blocker


def _by_edge(items: Mapping[Edge, _T]) -> dict[Edge, _T]:
    return {_canon_edge(edge): item for edge, item in items.items()}


def _at_edge(items: Mapping[Edge, _T], edge: Edge) -> list[_T]:
    """Every item for the edge. Two spellings of one ref can each hold one, and neither replaces the other."""
    return [item for named, item in items.items() if _canon_edge(named) == edge]


def _exact_policy(
    result: VerifiedDependencyResult | None, blocker: Ref, pairing: CorrectionPairing,
) -> VerifiedDependencyPolicy | None:
    if (
        result is None or result.satisfied is not True or result.reason_code is not None
        or result.mode != "verified-review-head" or type(result.pr_number) is not int or result.pr_number < 1
        or (result.pr_number == pairing.correction_pr) is not (blocker == pairing.prepared.correction)
    ):
        return None
    policy = result.verified_policy
    exact = (
        policy is not None and policy.mode == "verified-review-head" and policy.authorized is True
        and policy.state_mapping is not None and policy.state_mapping.trusted is True
        and _canon_ref(policy.dependency) == blocker
        and (policy.expected_pr_repo or "").lower() == blocker.repo
        and (policy.expected_pr_number, policy.expected_source_sha, policy.expected_base_sha)
        == (result.pr_number, result.source_sha, result.base_sha)
        and (policy.expected_base_ref or "").strip() and (policy.expected_artifact_id or "").strip()
        and type(policy.required_checks) is tuple and policy.required_checks
        and all(isinstance(name, str) and name.strip() for name in policy.required_checks)
    )
    return policy if exact else None


def _pair_proves(pairing: CorrectionPairing, results: Mapping[Edge, VerifiedDependencyResult]) -> bool:
    source, correction = (
        _exact_policy(results.get((pairing.consumer, blocker)), blocker, pairing)
        for blocker in (pairing.prepared.source, pairing.prepared.correction)
    )
    return (
        source is not None and correction is not None
        and source.expected_base_ref == correction.expected_base_ref
        and set(source.required_checks) <= set(correction.required_checks)
    )


def _names_other_side_or_tracker(
    pairing: CorrectionPairing, source: VerifiedDependencyPolicy, correction: VerifiedDependencyPolicy,
) -> bool:
    sides = pairing.prepared.source, pairing.prepared.correction
    for policy, own in zip((source, correction), sides, strict=True):
        named = _canon_ref(policy.dependency) or policy.dependency
        if named != own and (named in sides or named.tracker != own.tracker):
            return True
    pr, head = source.expected_pr_number, source.expected_source_sha
    return (
        pr is not None and pr in (correction.expected_pr_number, pairing.correction_pr)
        or head is not None and head in (correction.expected_source_sha, pairing.correction_head_sha)
        or correction.expected_source_sha == pairing.prepared.source_head_sha
    )


def _same_repo_and_key(left: Ref, right: Ref) -> bool:
    return (left.repo.casefold(), left.key.casefold()) == (right.repo.casefold(), right.key.casefold())


def _review_key(review: ReviewRecord) -> tuple[str, float | None, str | None]:
    return review.reviewer.strip().casefold(), review.submitted_at, review.head_sha


def _source_reviews(
    pairing: CorrectionPairing, evidence: Mapping[Edge, VerifiedDependencyEvidence],
) -> set[tuple[str, float | None, str | None]]:
    """The source's reviews of the commit now at the correction's head. A review record does not name its own PR."""
    return {
        _review_key(review) for (_, blocker), proof in evidence.items()
        if _canon_ref(blocker) == pairing.prepared.source and proof.reviews is not None
        for review in proof.reviews.reviews if review.head_sha == pairing.correction_head_sha
    }


def _without_source_approvals(
    pairings: Sequence[CorrectionPairing], evidence: Mapping[Edge, VerifiedDependencyEvidence],
) -> dict[Edge, VerifiedDependencyEvidence]:
    own = dict(evidence)
    for pairing in filter(_has_refs, _canon_pairings(pairings)):
        source_reviews = _source_reviews(pairing, evidence)
        for edge, proof in own.items():
            if _canon_edge(edge) == (pairing.consumer, pairing.prepared.correction) and proof.reviews is not None:
                own[edge] = replace(proof, reviews=replace(proof.reviews, reviews=tuple(
                    review for review in proof.reviews.reviews
                    if review.state != "APPROVED" or _review_key(review) not in source_reviews
                )))
    return own


def _proved_edges(
    pairings: Sequence[CorrectionPairing],
    results: Mapping[Edge, VerifiedDependencyResult],
    evidence: Mapping[Edge, VerifiedDependencyEvidence],
    now: float | None,
) -> set[Edge]:
    """The paired edges whose result every read still gives once the source's approvals are removed."""
    if now is None:
        return set()
    own = _without_source_approvals(pairings, evidence)
    paired = {
        (pairing.consumer, side) for pairing in filter(_has_refs, _canon_pairings(pairings))
        for side in (pairing.prepared.source, pairing.prepared.correction)
    }
    return {
        edge for edge, result in results.items()
        if edge in paired and isinstance(result, VerifiedDependencyResult)
        and result.satisfied is True and result.verified_policy is not None
        and (reads := _at_edge(own, edge))
        and all(evaluate_verified_dependency(result.verified_policy, read, now=now) == result for read in reads)
    }


def _inherited_approval(
    pairing: CorrectionPairing,
    results: Mapping[Edge, VerifiedDependencyResult],
    policies: Mapping[Edge, VerifiedDependencyPolicy],
    evidence: Mapping[Edge, VerifiedDependencyEvidence],
    proved: Collection[Edge],
) -> bool:
    prepared, consumer = pairing.prepared, pairing.consumer
    if prepared.source == prepared.correction:
        return False
    approved = {
        edge: replace(
            result.verified_policy or VerifiedDependencyPolicy(edge[1]),
            expected_pr_number=result.pr_number, expected_source_sha=result.source_sha,
        )
        for edge, result in results.items()
        if isinstance(result, VerifiedDependencyResult) and result.satisfied is True
    }
    source, correction = (consumer, prepared.source), (consumer, prepared.correction)
    other_tracker = any(
        edge not in (source, correction) and _same_repo_and_key(edge[0], consumer)
        and (_same_repo_and_key(edge[1], prepared.source) or _same_repo_and_key(edge[1], prepared.correction))
        for edge in map(_canon_edge, approved)
    )
    source_reviews = _source_reviews(pairing, evidence)
    return (
        other_tracker or any(
            _names_other_side_or_tracker(pairing, on_source, on_correction)
            for items in (approved, policies)
            for on_source in _at_edge(items, source) or [VerifiedDependencyPolicy(prepared.source)]
            for on_correction in _at_edge(items, correction) or [VerifiedDependencyPolicy(prepared.correction)]
        )
        or correction not in proved and any(
            review.trusted is True and review.state == "APPROVED"
            and (review.head_sha == prepared.source_head_sha or _review_key(review) in source_reviews)
            for proof in _at_edge(evidence, correction) if proof.reviews is not None
            for review in proof.reviews.reviews
        )
    )


def _diff_reason(pairing: CorrectionPairing, diffs: Mapping[Ref, CorrectionDiff]) -> CorrectionGateReason | None:
    read = [diff for ref, diff in diffs.items() if _canon_ref(ref) == pairing.prepared.correction]
    if not read or not all(isinstance(diff, CorrectionDiff) and diff.complete is True for diff in read):
        return "correction-unverified"
    declared = pairing.correction_head_sha, pairing.prepared.base_sha, pairing.correction_files
    if any(
        not _valid_files(diff.files) or (diff.head_sha, diff.base_sha, tuple(sorted(diff.files))) != declared
        for diff in read
    ):
        return "correction-stale"
    return None


def _gate_results(
    gated: Mapping[Ref, GateLines],
    results: Mapping[Edge, VerifiedDependencyResult],
    pairings: Sequence[CorrectionPairing],
    policies: Mapping[Edge, VerifiedDependencyPolicy],
    evidence: Mapping[Edge, VerifiedDependencyEvidence],
    *,
    now: float | None,
    known_corrections: Collection[Ref],
    correction_diffs: Mapping[Ref, CorrectionDiff],
    enabled: bool,
) -> tuple[Mapping[Edge, VerifiedDependencyResult], Mapping[Ref, CorrectionDecision]]:
    report = check_relationships(
        pairings, gated, results=results, known_corrections=known_corrections, enabled=enabled,
    )
    decisions = dict(report.decisions)
    if enabled is True:
        by_edge = _by_edge(results)
        proved = _proved_edges(pairings, by_edge, evidence, now)
        inheriting = {
            pairing.consumer for pairing in _canon_pairings(pairings)
            if _has_refs(pairing) and _inherited_approval(pairing, results, policies, evidence, proved)
        }
        for ref, decision in report.decisions.items():
            if (_canon_ref(ref) or ref) in inheriting:
                decisions[ref] = CorrectionDecision(ref, _ordered({*decision.reasons, "correction-inherited-approval"}))
            elif ref in report.resolved:
                pairing = report.resolved[ref]
                correction = pairing.prepared.correction
                sides = {(pairing.consumer, side) for side in (pairing.prepared.source, correction)}
                reason = _diff_reason(pairing, correction_diffs)
                if reason is None and not (sides <= proved and _pair_proves(pairing, by_edge)):
                    reason = "correction-unverified"
                decisions[ref] = CorrectionDecision(ref, (), SelectedCorrection(
                    correction, correction.repo, pairing.correction_head_sha, pairing.prepared.base_sha,
                    pairing.correction_artifact_digest, pairing.correction_files,
                )) if reason is None else CorrectionDecision(ref, (reason,))
    refused = {_canon_ref(ref) or ref for ref, decision in decisions.items() if decision.reasons}
    kept = {edge: result for edge, result in results.items() if (_canon_ref(edge[0]) or edge[0]) not in refused}
    return MappingProxyType(kept), MappingProxyType(decisions)


def gate_verified_results(
    gated: Mapping[Ref, GateLines],
    results: Mapping[Edge, VerifiedDependencyResult],
    pairings: Sequence[CorrectionPairing],
    *,
    evidence: Mapping[Edge, VerifiedDependencyEvidence] = MappingProxyType({}),
    now: float | None = None,
    known_corrections: Collection[Ref] = (),
    correction_diffs: Mapping[Ref, CorrectionDiff] = MappingProxyType({}),
    enabled: bool = False,
) -> tuple[Mapping[Edge, VerifiedDependencyResult], Mapping[Ref, CorrectionDecision]]:
    """Drop every result of a paired consumer unless the source and the correction each have their own exact one.

    A consumer that passes selects only the correction's bytes, as `correction_diffs` read them at its head.
    Results do not carry their reviews, so each must follow again from `evidence` at `now`, without the source's
    approvals. Leaving out either one proves nothing.
    """
    return _gate_results(
        gated, results, pairings, {}, evidence,
        now=now, known_corrections=known_corrections, correction_diffs=correction_diffs, enabled=enabled,
    )


def correction_blocker_waits(
    gated: Mapping[Ref, GateLines],
    statuses: Mapping[Ref, RefStatus],
    policies: Mapping[tuple[Ref, Ref], VerifiedDependencyPolicy],
    evidence: Mapping[tuple[Ref, Ref], VerifiedDependencyEvidence],
    pairings: Sequence[CorrectionPairing],
    *,
    now: float,
    known_corrections: Collection[Ref] = (),
    correction_diffs: Mapping[Ref, CorrectionDiff] = MappingProxyType({}),
    enabled: bool = False,
) -> tuple[dict[Ref, Wait], Mapping[tuple[Ref, Ref], VerifiedDependencyResult], Mapping[Ref, CorrectionDecision]]:
    """`evaluate_blocker_waits`, with each paired consumer's results gated first.

    An invalid relationship or inherited approval holds its consumer even when the native blockers have all completed.
    """
    own = _without_source_approvals(pairings, evidence)
    _, results = evaluate_blocker_waits(gated, statuses, policies, own, now=now)
    kept, decisions = _gate_results(
        gated, results, pairings, policies, evidence,
        now=now, known_corrections=known_corrections, correction_diffs=correction_diffs, enabled=enabled,
    )
    waits = blocker_waits(gated, statuses, verified_review_heads=kept)
    for ref, decision in decisions.items():
        if not _NATIVE_COMPLETION_RELEASES.issuperset(decision.reasons):
            waits.setdefault(ref, Wait("waiting on its paired correction"))
    return waits, kept, decisions


class _PinPort(Protocol):
    @property
    def policies(self) -> Mapping[Edge, VerifiedDependencyPolicy]: ...

    @property
    def read_evidence(self) -> Callable[[Edge, VerifiedDependencyPolicy], VerifiedDependencyEvidence]: ...

    @property
    def paired(self) -> Callable[[Edge], bool]: ...

    @property
    def refuses(self) -> Callable[[Ref, GateLines], bool]: ...


_Pins = TypeVar("_Pins", bound=_PinPort)


def _require_clear(decisions: Mapping[Ref, CorrectionDecision], consumer: Ref) -> None:
    mine = [decision for ref, decision in decisions.items() if (_canon_ref(ref) or ref) == consumer]
    if not mine:
        raise CorrectionRefused("correction-unpaired")
    for decision in mine:
        if decision.reasons:
            raise CorrectionRefused(decision.reasons[0])


def correction_pins(
    pins: _Pins,
    pairings: Sequence[CorrectionPairing],
    *,
    native: Mapping[Ref, GateLines] | Callable[[], Mapping[Ref, GateLines]],
    clock: Callable[[], float],
    known_corrections: Collection[Ref] = (),
    correction_diffs: Mapping[Ref, CorrectionDiff] | Callable[[Ref], CorrectionDiff] = MappingProxyType({}),
    enabled: bool = False,
) -> _Pins:
    """The same pins, whose reader refuses either edge of a paired consumer unless the gate passes both.

    Each read of such an edge reads all of that consumer's edges again, and every other enrolled read of the source
    for its review history, so a change on one side refuses the other side too. The two pins go stale together. A
    consumer that waits on a known correction without a pairing is refused, and every other consumer keeps the
    original reader. `refuses` holds a consumer whose blockers all completed, as `correction_blocker_waits` does.
    `native` and `correction_diffs` are fixed here when given as mappings and read again each time when given as
    callables.
    """
    if not (
        is_dataclass(pins) and isinstance(pins.policies, Mapping)
        and callable(pins.read_evidence) and callable(clock)
        and all(callable(port) or isinstance(port, Mapping) for port in (native, correction_diffs))
    ):
        raise CorrectionRefused("correction-unpaired")
    policies, raw_read = MappingProxyType(dict(pins.policies)), pins.read_evidence
    canonical = tuple(_canon_pairings(pairings))
    known = _known_corrections(canonical, known_corrections)
    fixed_native = None if callable(native) else dict(native)
    fixed_diffs = None if callable(correction_diffs) else dict(correction_diffs)

    def read_native() -> Mapping[Ref, GateLines]:
        if fixed_native is not None:
            return fixed_native
        try:
            gated = native()
        except Exception:
            gated = None
        if not isinstance(gated, Mapping):
            raise CorrectionRefused("correction-unpaired")
        return gated

    def read_diffs(correction: Ref) -> Mapping[Ref, CorrectionDiff]:
        if fixed_diffs is not None:
            return fixed_diffs
        try:
            return {correction: correction_diffs(correction)}
        except Exception:
            return {}

    def read_edges(edges: Mapping[Edge, VerifiedDependencyPolicy]) -> dict[Edge, VerifiedDependencyEvidence]:
        found: dict[Edge, VerifiedDependencyEvidence] = {}
        for edge, item in edges.items():
            try:
                proof = raw_read(edge, item)
            except Exception:
                continue
            if isinstance(proof, VerifiedDependencyEvidence):
                found[edge] = proof
        return found

    def is_gated(consumer: Ref, blockers: Collection[Ref]) -> bool:
        return any(_same_repo_and_key(pairing.consumer, consumer) for pairing in canonical) or not known.isdisjoint(
            _canon_ref(item) or item for item in blockers
        )

    def edges_of(consumer: Ref) -> dict[Edge, VerifiedDependencyPolicy]:
        return {edge: item for edge, item in policies.items() if _same_repo_and_key(_canon_edge(edge)[0], consumer)}

    def gate(consumer: Ref, gated: Mapping[Ref, GateLines]) -> tuple[
        CorrectionPairing, Mapping[Edge, VerifiedDependencyEvidence], Mapping[Edge, VerifiedDependencyResult],
    ]:
        report = check_relationships(canonical, gated, known_corrections=known, enabled=True)
        _require_clear(report.decisions, consumer)
        pairing = next(pairing for pairing in canonical if pairing.consumer == consumer)
        held = edges_of(consumer)
        history = {
            edge: item for edge, item in policies.items()
            if edge not in held and _canon_edge(edge)[1] == pairing.prepared.source
        }
        evidence = read_edges({**held, **history})
        diffs = read_diffs(pairing.prepared.correction)
        now = clock()
        if type(now) not in (int, float) or not isfinite(now):
            raise CorrectionRefused("correction-stale")

        own = _without_source_approvals(canonical, evidence)
        _, results = evaluate_blocker_waits(gated, {}, held, own, now=now)
        kept, decisions = _gate_results(
            gated, results, canonical, held, evidence,
            now=now, known_corrections=known, correction_diffs=diffs, enabled=True,
        )
        _require_clear(decisions, consumer)
        if not all(
            edge in evidence and (reviews := evidence[edge].reviews) is not None and reviews.read.complete is True
            for edge in history
        ):
            raise CorrectionRefused("correction-unverified")
        return pairing, own, kept

    def read(pair: Edge, policy: VerifiedDependencyPolicy) -> VerifiedDependencyEvidence:
        gated = read_native()
        consumer, blocker = _canon_edge(pair)
        held = edges_of(consumer)
        native_blockers = {
            item for ref, lines in gated.items() if (_canon_ref(ref) or ref) == consumer for item in lines.blocked_by
        }
        if not is_gated(consumer, {blocker, *(edge[1] for edge in held), *native_blockers}):
            return raw_read(pair, policy)
        if enabled is not True:
            raise CorrectionRefused("correction-disabled")
        if held.get(pair) != policy:
            raise CorrectionRefused("correction-unverified")
        pairing, own, kept = gate(consumer, gated)
        side = blocker in (pairing.prepared.source, pairing.prepared.correction)
        if pair not in own or side and not (pair in kept and kept[pair].satisfied):
            raise CorrectionRefused("correction-unverified")
        return own[pair]

    def paired(edge: Edge) -> bool:
        consumer, blocker = _canon_edge(edge)
        return any(
            _same_repo_and_key(pairing.consumer, consumer)
            and blocker in (pairing.prepared.source, pairing.prepared.correction)
            for pairing in filter(_has_refs, canonical)
        )

    def refuses(ref: Ref, lines: GateLines) -> bool:
        consumer = _canon_ref(ref) or ref
        if enabled is not True or not is_gated(consumer, lines.blocked_by):
            return False
        try:
            gate(consumer, read_native())
        except CorrectionRefused as refusal:
            return refusal.reason not in _NATIVE_COMPLETION_RELEASES
        return False

    return replace(pins, policies=policies, read_evidence=read, paired=paired, refuses=refuses)
