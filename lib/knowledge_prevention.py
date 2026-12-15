from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum

from lib.knowledge_claims import (
    ClaimEvidence,
    KnowledgeClaimError,
    UnauthorizedScopeError,
)
from lib.knowledge_promotion import (
    MIN_TICKETS,
    LessonProposal,
    LocalReason,
    Sighting,
    propose as propose_lessons,
)
from lib.project_identity import ProjectId, ProjectIdentityRegistry, RepoKey, project_id
from lib.ticket_memory import AcceptedHandoff, Note, claims_from_handoff

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_OPAQUE_ID = re.compile(r"^[^\s\x00-\x1f\x7f-\x9f]{1,128}$")


class PreventionError(KnowledgeClaimError):
    """Raised when prevention inputs or state transitions violate contract invariants."""


class PreventionMechanism(str, Enum):
    """Supported prevention mechanisms; prompt or instruction edits are intentionally excluded."""

    SHARED_INTERFACE = "shared_interface"
    INVARIANT = "invariant"
    RUNTIME_TEST = "runtime_test"
    PRODUCT_JUDGMENT = "product_judgment"

    @property
    def demonstrable(self) -> bool:
        return self is not PreventionMechanism.PRODUCT_JUDGMENT

    @property
    def preference_rank(self) -> int:
        return _MECHANISM_RANK[self]


_MECHANISM_RANK: dict[PreventionMechanism, int] = {
    PreventionMechanism.SHARED_INTERFACE: 0,
    PreventionMechanism.INVARIANT: 1,
    PreventionMechanism.RUNTIME_TEST: 2,
    PreventionMechanism.PRODUCT_JUDGMENT: 3,
}


class PreventionStatus(str, Enum):
    PROPOSED = "proposed"
    DEMONSTRATED = "demonstrated"
    REOPENED = "reopened"
    INVALIDATED = "invalidated"


class ExclusionReason(str, Enum):
    UNSCOPED = "unscoped"
    INFERRED = "inferred"
    UNPROVEN = "unproven"
    INACTIVE = "inactive"
    MISSING_CONTRACT = "missing-contract"
    STALE_CONTRACT = "stale-contract"
    REPLAY = "replay"
    ISOLATED = "isolated"
    CONFLICTING = "conflicting"
    CONTRARY = "contrary"


_LOCAL_TO_EXCLUSION: dict[LocalReason, ExclusionReason] = {
    LocalReason.UNSCOPED: ExclusionReason.UNSCOPED,
    LocalReason.INFERRED: ExclusionReason.INFERRED,
    LocalReason.UNPROVEN: ExclusionReason.UNPROVEN,
    LocalReason.INACTIVE: ExclusionReason.INACTIVE,
    LocalReason.STALE_CONTRACT: ExclusionReason.STALE_CONTRACT,
    LocalReason.ISOLATED: ExclusionReason.ISOLATED,
    LocalReason.CONFLICTING: ExclusionReason.CONFLICTING,
}


def _require_line(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise PreventionError(f"{field} must be a non-empty single-line string")
    stripped = value.strip()
    if not stripped or _CONTROL.search(value) is not None:
        raise PreventionError(f"{field} must be a non-empty single-line string")
    return stripped


def _require_id(value: object, field: str) -> str:
    if not isinstance(value, str) or _OPAQUE_ID.fullmatch(value) is None:
        raise PreventionError(f"invalid {field} {value!r}")
    return value


def _require_utc(value: object, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise PreventionError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _normalize_pairs(pairs: Iterable[tuple[str, str]], field: str) -> tuple[tuple[str, str], ...]:
    normalized = tuple(sorted((_require_line(k, f"{field} key"), _require_line(v, f"{field} value")) for k, v in pairs))
    return normalized


@dataclass(frozen=True)
class CheckCase:
    case_id: str
    summary: str
    fixture: tuple[tuple[str, str], ...]
    expected: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "case_id", _require_id(self.case_id, "case_id"))
        object.__setattr__(self, "summary", _require_line(self.summary, "summary"))
        object.__setattr__(self, "fixture", _normalize_pairs(self.fixture, "fixture"))
        object.__setattr__(self, "expected", _require_line(self.expected, "expected"))


@dataclass(frozen=True)
class ProductJudgment:
    """Explicit human product decision that mechanical checks must not silently decide."""

    question: str
    options: tuple[str, ...]
    owner: str = "maintainer"
    blocks_demonstration: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "question", _require_line(self.question, "question"))
        cleaned = tuple(_require_line(opt, "option") for opt in self.options)
        if len(cleaned) < 2 or len(set(cleaned)) != len(cleaned):
            raise PreventionError("product judgment requires at least two distinct options")
        object.__setattr__(self, "options", cleaned)
        object.__setattr__(self, "owner", _require_line(self.owner, "owner"))
        if type(self.blocks_demonstration) is not bool:
            raise PreventionError("blocks_demonstration must be a bool")


def _fixture_key(case: CheckCase) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(set(case.fixture)))


def _validate_check_cases(old_case: CheckCase, revised_case: CheckCase, control_case: CheckCase) -> None:
    if control_case.case_id in {old_case.case_id, revised_case.case_id}:
        raise PreventionError("control_case must have a distinct case_id from old_case and revised_case")
    if _fixture_key(control_case) in {_fixture_key(old_case), _fixture_key(revised_case)}:
        raise PreventionError("control_case fixture must be distinct from old_case and revised_case")


def _normalize_judgments(judgments: Iterable[ProductJudgment]) -> tuple[ProductJudgment, ...]:
    return tuple(sorted(set(judgments), key=lambda j: (not j.blocks_demonstration, j.question, j.owner, j.options)))


def _failure_sort_key(failure: FailureExample) -> tuple[object, ...]:
    pj = failure.product_judgment
    pj_key = () if pj is None else (not pj.blocks_demonstration, pj.question, pj.owner, pj.options)
    return (
        failure.footprint,
        failure.affected_contract,
        failure.old_case.case_id,
        failure.old_case.fixture,
        failure.old_case.expected,
        failure.revised_case.case_id,
        failure.revised_case.fixture,
        failure.revised_case.expected,
        failure.control_case.case_id,
        failure.control_case.fixture,
        failure.control_case.expected,
        tuple(m.value for m in failure.proposed_mechanisms),
        pj_key,
    )


def _normalize_failures(failures: Iterable[FailureExample]) -> tuple[FailureExample, ...]:
    return tuple(sorted(set(failures), key=_failure_sort_key))


@dataclass(frozen=True)
class FailureExample:
    summary: str
    affected_contract: str
    old_case: CheckCase
    revised_case: CheckCase
    control_case: CheckCase
    proposed_mechanisms: tuple[PreventionMechanism, ...] = (PreventionMechanism.RUNTIME_TEST,)
    product_judgment: ProductJudgment | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", _require_line(self.summary, "summary"))
        object.__setattr__(self, "affected_contract", _require_line(self.affected_contract, "affected_contract"))
        if not self.proposed_mechanisms or any(
            not isinstance(m, PreventionMechanism) for m in self.proposed_mechanisms
        ):
            raise PreventionError("proposed_mechanisms must contain at least one PreventionMechanism")
        _validate_check_cases(self.old_case, self.revised_case, self.control_case)
        if all(not m.demonstrable for m in self.proposed_mechanisms) and self.product_judgment is None:
            raise PreventionError("product_judgment mechanism requires an explicit ProductJudgment")

    @property
    def footprint(self) -> tuple[int, int, str, str]:
        return (
            len(self.old_case.fixture),
            len(self.old_case.summary) + len(self.summary),
            self.old_case.case_id,
            self.summary,
        )


@dataclass(frozen=True)
class CorrectionSighting:
    """One ticket's corroborated sighting paired with its failure example; private_prose is never exported."""

    sighting: Sighting
    failure: FailureExample
    contrary: bool = False
    replay_of: str | None = None
    private_prose: str | None = None


@dataclass(frozen=True)
class SourceReference:
    """Provenance pointer to an accepted observation and proof without private ticket prose."""

    project_id: ProjectId
    repo_key: RepoKey | None
    ticket_id: str
    observation_claim_id: str
    proof_claim_id: str
    locator: str
    git_sha: str
    observed_at: datetime
    proof_locator: str | None = None


@dataclass(frozen=True)
class ContraryEvidence:
    project_id: ProjectId
    lesson_key: str
    statement: str
    affected_contract: str
    reason: str
    reference: SourceReference


@dataclass(frozen=True)
class FalsifiableCheck:
    mechanism: PreventionMechanism
    affected_contract: str
    old_case: CheckCase
    revised_case: CheckCase
    control_case: CheckCase

    def __post_init__(self) -> None:
        _validate_check_cases(self.old_case, self.revised_case, self.control_case)


@dataclass(frozen=True)
class CaseOutcome:
    case_id: str
    passed: bool
    detail: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "case_id", _require_id(self.case_id, "case_id"))
        if type(self.passed) is not bool:
            raise PreventionError("passed must be a bool")
        object.__setattr__(self, "detail", _require_line(self.detail, "detail"))


@dataclass(frozen=True)
class DemonstrationRecord:
    """Recorded evidence that old failed, revised passed, and control passed under recorded contracts."""

    old_case: CaseOutcome
    revised_case: CaseOutcome
    control_case: CaseOutcome
    contracts: tuple[tuple[str, str], ...]
    demonstrated_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "contracts", _normalize_pairs(self.contracts, "contracts"))
        object.__setattr__(self, "demonstrated_at", _require_utc(self.demonstrated_at, "demonstrated_at"))


@dataclass(frozen=True)
class PreventionCandidate:
    """Reviewable prevention proposal anchored to knowledge_promotion's proposal identity."""

    proposal_id: str
    project_id: ProjectId
    repo_key: RepoKey | None
    lesson_key: str
    statement: str
    smallest_failure: FailureExample
    affected_contract: str
    contracts: tuple[tuple[str, str], ...]
    ticket_ids: tuple[str, ...]
    source_references: tuple[SourceReference, ...]
    evidence: tuple[ClaimEvidence, ...]
    mechanism: PreventionMechanism
    check: FalsifiableCheck
    product_judgment: ProductJudgment | None = None
    product_judgments: tuple[ProductJudgment, ...] = ()
    contrary_evidence: tuple[ContraryEvidence, ...] = ()
    status: PreventionStatus = PreventionStatus.PROPOSED
    demonstration: DemonstrationRecord | None = None
    reopened_by: tuple[SourceReference, ...] = ()
    supporting_failures: tuple[FailureExample, ...] = ()

    def __post_init__(self) -> None:
        combined = list(self.product_judgments)
        if self.product_judgment is not None:
            combined.append(self.product_judgment)
        ordered = _normalize_judgments(combined)
        object.__setattr__(self, "product_judgments", ordered)
        object.__setattr__(self, "product_judgment", ordered[0] if ordered else None)
        failures = _normalize_failures((*self.supporting_failures, self.smallest_failure))
        object.__setattr__(self, "supporting_failures", failures)


@dataclass(frozen=True)
class PreventionResult:
    candidates: tuple[PreventionCandidate, ...]
    excluded: tuple[tuple[CorrectionSighting, ExclusionReason], ...]
    contrary_evidence: tuple[ContraryEvidence, ...]


def _source_reference(item: CorrectionSighting) -> SourceReference:
    observation = item.sighting.observation
    proof = item.sighting.proof
    assert proof is not None
    assert observation.scope.project_id is not None
    assert observation.scope.ticket_id is not None
    assert proof.revision.git_sha is not None
    return SourceReference(
        project_id=observation.scope.project_id,
        repo_key=observation.scope.repo_key,
        ticket_id=observation.scope.ticket_id,
        observation_claim_id=str(observation.claim_id),
        proof_claim_id=str(proof.claim_id),
        locator=observation.source.url or observation.source.ref,
        git_sha=proof.revision.git_sha,
        observed_at=observation.source.recorded_at,
        proof_locator=proof.source.url or proof.source.ref,
    )


def _contrary_record(item: CorrectionSighting, reason: str) -> ContraryEvidence:
    observation = item.sighting.observation
    assert observation.scope.project_id is not None
    return ContraryEvidence(
        project_id=observation.scope.project_id,
        lesson_key=item.sighting.lesson_key,
        statement=observation.statement,
        affected_contract=item.failure.affected_contract,
        reason=reason,
        reference=_source_reference(item),
    )


def _validate_single_sighting(
    item: CorrectionSighting, contracts: Mapping[str, str], now: datetime
) -> ExclusionReason | None:
    if item.replay_of is not None:
        return ExclusionReason.REPLAY
    contract_map = dict(item.sighting.contracts)
    if not contract_map or item.failure.affected_contract not in contract_map:
        return ExclusionReason.MISSING_CONTRACT
    result = propose_lessons([item.sighting], contracts=contracts, now=now)
    if result.local:
        reason = result.local[0][1]
        if reason is not LocalReason.ISOLATED:
            return _LOCAL_TO_EXCLUSION[reason]
    return None


def _source_identity(item: CorrectionSighting) -> tuple[str, str, str | None]:
    src = item.sighting.observation.source
    return (src.kind, src.ref, src.url)


def _ticket_key(item: CorrectionSighting) -> tuple[ProjectId | None, RepoKey | None, str | None]:
    scope = item.sighting.observation.scope
    return (scope.project_id, scope.repo_key, scope.ticket_id)


def _examples_conflict(left: FailureExample, right: FailureExample) -> bool:
    if left.affected_contract != right.affected_contract:
        return True
    if left.revised_case.expected != right.revised_case.expected:
        return True
    left_ctrl = _fixture_key(left.control_case)
    right_ctrl = _fixture_key(right.control_case)
    if left_ctrl == right_ctrl and left.control_case.expected != right.control_case.expected:
        return True
    left_old = _fixture_key(left.old_case)
    right_old = _fixture_key(right.old_case)
    if left_old == right_old and left.old_case.expected != right.old_case.expected:
        return True
    left_affected = {left_old, _fixture_key(left.revised_case)}
    right_affected = {right_old, _fixture_key(right.revised_case)}
    return left_ctrl in right_affected or right_ctrl in left_affected


def _partition_consistent_subgroups(
    group: list[CorrectionSighting],
) -> list[tuple[bool, list[CorrectionSighting]]]:
    """Split a group into conflict-free subgroups; boolean marks neutral stances touching no conflicted fixture."""
    primary: dict[tuple[str, str], list[CorrectionSighting]] = {}
    for item in group:
        primary.setdefault((item.failure.affected_contract, item.failure.revised_case.expected), []).append(item)

    subgroups: list[tuple[bool, list[CorrectionSighting]]] = []
    for sub in primary.values():
        control_expected: dict[tuple[tuple[str, str], ...], set[str]] = {}
        old_expected: dict[tuple[tuple[str, str], ...], set[str]] = {}
        affected_fixtures: set[tuple[tuple[str, str], ...]] = set()
        for item in sub:
            ctrl_fx = _fixture_key(item.failure.control_case)
            old_fx = _fixture_key(item.failure.old_case)
            rev_fx = _fixture_key(item.failure.revised_case)
            control_expected.setdefault(ctrl_fx, set()).add(item.failure.control_case.expected)
            old_expected.setdefault(old_fx, set()).add(item.failure.old_case.expected)
            affected_fixtures.add(old_fx)
            affected_fixtures.add(rev_fx)

        conflicting_fixtures = sorted(
            {fx for fx, exps in control_expected.items() if len(exps) > 1}
            | {fx for fx, exps in old_expected.items() if len(exps) > 1}
            | (set(control_expected) & affected_fixtures)
        )
        if not conflicting_fixtures:
            subgroups.append((False, sub))
            continue

        by_stance: dict[tuple[tuple[str, str] | None, ...], list[CorrectionSighting]] = {}
        for item in sub:
            ctrl_fx = _fixture_key(item.failure.control_case)
            old_fx = _fixture_key(item.failure.old_case)
            rev_fx = _fixture_key(item.failure.revised_case)
            stance: list[tuple[str, str] | None] = []
            for fx in conflicting_fixtures:
                if ctrl_fx == fx:
                    stance.append(("control", item.failure.control_case.expected))
                elif old_fx == fx and len(old_expected.get(fx, set())) > 1:
                    stance.append(("old", item.failure.old_case.expected))
                elif old_fx == fx or rev_fx == fx:
                    stance.append(("affected", ""))
                else:
                    stance.append(None)
            by_stance.setdefault(tuple(stance), []).append(item)
        for stance_key, items in by_stance.items():
            subgroups.append((all(entry is None for entry in stance_key), items))
    return subgroups


def _select_mechanism(
    group: list[CorrectionSighting],
) -> tuple[PreventionMechanism, tuple[ProductJudgment, ...]]:
    judgments = _normalize_judgments(
        item.failure.product_judgment for item in group if item.failure.product_judgment is not None
    )
    if any(j.blocks_demonstration for j in judgments):
        return PreventionMechanism.PRODUCT_JUDGMENT, judgments

    mechanisms = {m for item in group for m in item.failure.proposed_mechanisms}
    demonstrable = [m for m in mechanisms if m.demonstrable]
    if demonstrable:
        best = min(demonstrable, key=lambda m: m.preference_rank)
        return best, judgments
    return PreventionMechanism.PRODUCT_JUDGMENT, judgments


def _build_candidate(
    lesson_proposal: LessonProposal,
    group: list[CorrectionSighting],
    contrary_items: list[ContraryEvidence],
) -> PreventionCandidate:
    ordered = sorted(
        group,
        key=lambda item: (item.sighting.observation.source.recorded_at, item.sighting.observation.claim_id),
    )
    smallest = min((item.failure for item in ordered), key=lambda f: f.footprint)
    mechanism, judgments = _select_mechanism(ordered)
    check = FalsifiableCheck(
        mechanism=mechanism,
        affected_contract=smallest.affected_contract,
        old_case=smallest.old_case,
        revised_case=smallest.revised_case,
        control_case=smallest.control_case,
    )
    contrary_sorted = tuple(
        sorted(
            contrary_items,
            key=lambda c: (c.reference.observed_at, c.reference.observation_claim_id),
        )
    )
    return PreventionCandidate(
        proposal_id=lesson_proposal.proposal_id,
        project_id=lesson_proposal.project_id,
        repo_key=lesson_proposal.repo_key,
        lesson_key=lesson_proposal.lesson_key,
        statement=lesson_proposal.statement,
        smallest_failure=smallest,
        supporting_failures=tuple(item.failure for item in ordered),
        affected_contract=smallest.affected_contract,
        contracts=lesson_proposal.contracts,
        ticket_ids=lesson_proposal.ticket_ids,
        source_references=tuple(_source_reference(item) for item in ordered),
        evidence=lesson_proposal.evidence,
        mechanism=mechanism,
        check=check,
        product_judgments=judgments,
        contrary_evidence=contrary_sorted,
    )


def propose(
    sightings: Iterable[CorrectionSighting],
    *,
    contracts: Mapping[str, str],
    now: datetime | None = None,
) -> PreventionResult:
    """Group corroborated, non-replay ticket corrections into reviewable prevention candidates."""
    now = now or datetime.now(timezone.utc)
    ordered_input = list(sightings)

    excluded: list[tuple[CorrectionSighting, ExclusionReason]] = []
    contrary_by_lesson: dict[tuple[ProjectId, str], list[ContraryEvidence]] = {}
    positive_valid: list[CorrectionSighting] = []

    seen_obs_ids: set[tuple[ProjectId, str, str]] = set()
    seen_proof_ids: set[tuple[ProjectId, str, str]] = set()
    seen_source_ticket: dict[tuple[ProjectId, str, str, str, str | None], tuple[RepoKey | None, str | None]] = {}
    seen_url_ticket: dict[tuple[ProjectId, str, str], tuple[RepoKey | None, str | None]] = {}
    seen_proof_source_ticket: dict[
        tuple[ProjectId, str, str, str, str | None], tuple[RepoKey | None, str | None]
    ] = {}
    seen_proof_url_ticket: dict[tuple[ProjectId, str, str], tuple[RepoKey | None, str | None]] = {}
    seen_tickets_by_lesson: set[tuple[ProjectId, RepoKey | None, str | None, str, str, bool]] = set()

    indexed = list(enumerate(ordered_input))
    indexed.sort(
        key=lambda pair: (
            pair[1].sighting.observation.source.recorded_at,
            str(pair[1].sighting.observation.claim_id),
            pair[0],
        )
    )

    for _, item in indexed:
        pre_reason = _validate_single_sighting(item, contracts, now)
        if pre_reason is not None:
            excluded.append((item, pre_reason))
            continue

        scope = item.sighting.observation.scope
        assert scope.project_id is not None
        proof = item.sighting.proof
        assert proof is not None
        pid = scope.project_id
        lesson_key = item.sighting.lesson_key
        obs_id = (pid, lesson_key, str(item.sighting.observation.claim_id))
        proof_id = (pid, lesson_key, str(proof.claim_id))
        src_kind, src_ref, src_url = _source_identity(item)
        src_id = (pid, lesson_key, src_kind, src_ref, src_url)
        url_id = None if src_url is None else (pid, lesson_key, src_url)
        proof_src = proof.source
        proof_src_id = (pid, lesson_key, proof_src.kind, proof_src.ref, proof_src.url)
        proof_url_id = None if proof_src.url is None else (pid, lesson_key, proof_src.url)
        ticket_ref = (scope.repo_key, scope.ticket_id)
        ticket_slot = (
            pid,
            scope.repo_key,
            scope.ticket_id,
            lesson_key,
            item.sighting.observation.statement,
            item.contrary,
        )

        if (
            obs_id in seen_obs_ids
            or proof_id in seen_proof_ids
            or (src_id in seen_source_ticket and seen_source_ticket[src_id] != ticket_ref)
            or (url_id is not None and url_id in seen_url_ticket and seen_url_ticket[url_id] != ticket_ref)
            or (proof_src_id in seen_proof_source_ticket and seen_proof_source_ticket[proof_src_id] != ticket_ref)
            or (
                proof_url_id is not None
                and proof_url_id in seen_proof_url_ticket
                and seen_proof_url_ticket[proof_url_id] != ticket_ref
            )
            or ticket_slot in seen_tickets_by_lesson
        ):
            excluded.append((item, ExclusionReason.REPLAY))
            continue

        seen_obs_ids.add(obs_id)
        seen_proof_ids.add(proof_id)
        seen_source_ticket.setdefault(src_id, ticket_ref)
        if url_id is not None:
            seen_url_ticket.setdefault(url_id, ticket_ref)
        seen_proof_source_ticket.setdefault(proof_src_id, ticket_ref)
        if proof_url_id is not None:
            seen_proof_url_ticket.setdefault(proof_url_id, ticket_ref)
        seen_tickets_by_lesson.add(ticket_slot)

        if item.contrary:
            excluded.append((item, ExclusionReason.CONTRARY))
            contrary_by_lesson.setdefault((scope.project_id, item.sighting.lesson_key), []).append(
                _contrary_record(item, "contrary-example")
            )
            continue

        positive_valid.append(item)

    by_sighting_id: dict[int, CorrectionSighting] = {id(item.sighting): item for item in positive_valid}
    promo = propose_lessons([item.sighting for item in positive_valid], contracts=contracts, now=now)

    positive_by_key: dict[tuple[ProjectId, str, str], list[CorrectionSighting]] = {}
    for item in positive_valid:
        pid = item.sighting.observation.scope.project_id
        assert pid is not None
        positive_by_key.setdefault(
            (pid, item.sighting.lesson_key, item.sighting.observation.statement), []
        ).append(item)

    isolated_by_lesson: dict[tuple[ProjectId, str], list[CorrectionSighting]] = {}
    for base_sighting, local_reason in promo.local:
        item = by_sighting_id[id(base_sighting)]
        pid = base_sighting.observation.scope.project_id
        assert pid is not None
        lesson_slot = (pid, base_sighting.lesson_key)
        if local_reason is LocalReason.CONFLICTING:
            excluded.append((item, ExclusionReason.CONFLICTING))
            contrary_by_lesson.setdefault(lesson_slot, []).append(
                _contrary_record(item, "conflicting-recurring-behavior")
            )
        elif local_reason is LocalReason.ISOLATED:
            isolated_by_lesson.setdefault(lesson_slot, []).append(item)
        else:
            excluded.append((item, _LOCAL_TO_EXCLUSION[local_reason]))

    proposed_lessons = {(p.project_id, p.lesson_key) for p in promo.proposals}
    for lesson_slot, items in isolated_by_lesson.items():
        distinct_statements = {i.sighting.observation.statement for i in items}
        if lesson_slot in proposed_lessons:
            for item in items:
                excluded.append((item, ExclusionReason.ISOLATED))
                contrary_by_lesson.setdefault(lesson_slot, []).append(
                    _contrary_record(item, "disagreeing-observation")
                )
        elif len(distinct_statements) > 1:
            for item in items:
                excluded.append((item, ExclusionReason.CONFLICTING))
                contrary_by_lesson.setdefault(lesson_slot, []).append(
                    _contrary_record(item, "conflicting-observation")
                )
        else:
            for item in items:
                excluded.append((item, ExclusionReason.ISOLATED))

    candidates: list[PreventionCandidate] = []
    for lesson_proposal in promo.proposals:
        lesson_slot = (lesson_proposal.project_id, lesson_proposal.lesson_key)
        group = positive_by_key[(lesson_proposal.project_id, lesson_proposal.lesson_key, lesson_proposal.statement)]
        subgroups = _partition_consistent_subgroups(group)
        if len(subgroups) == 1:
            candidates.append(_build_candidate(lesson_proposal, group, contrary_by_lesson.get(lesson_slot, [])))
            continue

        recurring_indices = [
            idx for idx, (_, sub) in enumerate(subgroups) if len({_ticket_key(item) for item in sub}) >= MIN_TICKETS
        ]
        if len(recurring_indices) != 1:
            for item in group:
                excluded.append((item, ExclusionReason.CONFLICTING))
                contrary_by_lesson.setdefault(lesson_slot, []).append(
                    _contrary_record(item, "conflicting-expected-behavior")
                )
            continue

        winning_idx = recurring_indices[0]
        base_winning = subgroups[winning_idx][1]
        winning_group = list(base_winning)
        for idx, (is_neutral, sub) in enumerate(subgroups):
            if idx == winning_idx:
                continue
            for item in sub:
                if is_neutral and all(not _examples_conflict(item.failure, w.failure) for w in base_winning):
                    winning_group.append(item)
                else:
                    excluded.append((item, ExclusionReason.CONFLICTING))
                    contrary_by_lesson.setdefault(lesson_slot, []).append(
                        _contrary_record(item, "conflicting-expected-behavior")
                    )

        [narrowed_proposal] = propose_lessons(
            [item.sighting for item in winning_group], contracts=contracts, now=now
        ).proposals
        candidates.append(
            _build_candidate(narrowed_proposal, winning_group, contrary_by_lesson.get(lesson_slot, []))
        )

    all_contrary = tuple(
        sorted(
            (record for records in contrary_by_lesson.values() for record in records),
            key=lambda c: (c.project_id, c.lesson_key, c.reference.observed_at, c.reference.observation_claim_id),
        )
    )
    candidates.sort(key=lambda c: (c.project_id, c.lesson_key, c.proposal_id))
    return PreventionResult(tuple(candidates), tuple(excluded), all_contrary)


def invalidate(
    candidates: Iterable[PreventionCandidate], *, contracts: Mapping[str, str]
) -> tuple[PreventionCandidate, ...]:
    """Invalidate candidates whose recorded contract digests no longer match current contracts."""
    return tuple(
        replace(candidate, status=PreventionStatus.INVALIDATED)
        if any(contracts.get(name) != digest for name, digest in candidate.contracts)
        else candidate
        for candidate in candidates
    )


def mark_demonstrated(
    candidate: PreventionCandidate,
    demonstration: DemonstrationRecord,
    *,
    contracts: Mapping[str, str],
) -> PreventionCandidate:
    """Mark demonstrated only when old fails, revised passes, and control passes under recorded contracts."""
    if candidate.status not in (PreventionStatus.PROPOSED, PreventionStatus.REOPENED):
        raise PreventionError(
            f"candidate {candidate.proposal_id!r} cannot be marked demonstrated from status {candidate.status.value!r}"
        )
    if not candidate.mechanism.demonstrable or any(j.blocks_demonstration for j in candidate.product_judgments):
        raise PreventionError(
            f"candidate {candidate.proposal_id!r} requires explicit product judgment and cannot be marked demonstrated"
        )
    _validate_check_cases(candidate.check.old_case, candidate.check.revised_case, candidate.check.control_case)
    if not candidate.contracts or any(contracts.get(name) != digest for name, digest in candidate.contracts):
        raise PreventionError(f"candidate {candidate.proposal_id!r} has a stale or missing contract")
    demo_contracts = dict(demonstration.contracts)
    if any(demo_contracts.get(name) != digest for name, digest in candidate.contracts):
        raise PreventionError(f"demonstration for {candidate.proposal_id!r} did not run under the recorded contract")

    if (
        demonstration.old_case.case_id != candidate.check.old_case.case_id
        or demonstration.revised_case.case_id != candidate.check.revised_case.case_id
        or demonstration.control_case.case_id != candidate.check.control_case.case_id
    ):
        raise PreventionError("demonstration case ids do not match the candidate check")
    if demonstration.old_case.passed:
        raise PreventionError("old case must fail before the prevention to be falsifiable")
    if not demonstration.revised_case.passed:
        raise PreventionError("revised case must pass after the prevention")
    if not demonstration.control_case.passed:
        raise PreventionError("nearby unaffected control must pass")
    if candidate.reopened_by:
        latest_recurrence = max(ref.observed_at for ref in candidate.reopened_by)
        if demonstration.demonstrated_at <= latest_recurrence:
            raise PreventionError("reopened candidate requires fresh demonstration dated after the latest recurrence")
    if candidate.demonstration is not None and demonstration.demonstrated_at <= candidate.demonstration.demonstrated_at:
        raise PreventionError("new demonstration must be dated after the previous demonstration")

    return replace(candidate, status=PreventionStatus.DEMONSTRATED, demonstration=demonstration)


def run_demonstration(
    candidate: PreventionCandidate,
    *,
    run_old: Callable[[CheckCase], tuple[bool, str]],
    run_revised: Callable[[CheckCase], tuple[bool, str]],
    run_control: Callable[[CheckCase], tuple[bool, str]],
    contracts: Mapping[str, str],
    observed_at: datetime | None = None,
) -> PreventionCandidate:
    """Execute old, revised, and control check callables under current contracts and mark demonstrated if valid."""
    old_passed, old_detail = run_old(candidate.check.old_case)
    revised_passed, revised_detail = run_revised(candidate.check.revised_case)
    control_passed, control_detail = run_control(candidate.check.control_case)
    recorded_contracts = tuple(
        (name, contracts[name]) for name, _ in candidate.contracts if name in contracts
    )
    record = DemonstrationRecord(
        old_case=CaseOutcome(candidate.check.old_case.case_id, old_passed, old_detail),
        revised_case=CaseOutcome(candidate.check.revised_case.case_id, revised_passed, revised_detail),
        control_case=CaseOutcome(candidate.check.control_case.case_id, control_passed, control_detail),
        contracts=recorded_contracts,
        demonstrated_at=observed_at or datetime.now(timezone.utc),
    )
    return mark_demonstrated(candidate, record, contracts=contracts)


def reopen_on_recurrence(
    candidate: PreventionCandidate,
    sightings: Iterable[CorrectionSighting],
    *,
    contracts: Mapping[str, str],
    now: datetime | None = None,
) -> PreventionCandidate:
    """Reopen a demonstrated candidate on a later corroborated non-replay recurrence under the same contract."""
    if (
        candidate.status not in (PreventionStatus.DEMONSTRATED, PreventionStatus.REOPENED)
        or candidate.demonstration is None
    ):
        return candidate
    if any(contracts.get(name) != digest for name, digest in candidate.contracts):
        return candidate
    now = now or datetime.now(timezone.utc)

    all_known_refs = (
        *candidate.source_references,
        *candidate.reopened_by,
        *(record.reference for record in candidate.contrary_evidence),
    )
    known_obs = {ref.observation_claim_id for ref in all_known_refs}
    known_proofs = {ref.proof_claim_id for ref in all_known_refs}
    known_locators = {ref.locator for ref in all_known_refs}
    known_proof_locators = {ref.proof_locator or ref.locator for ref in all_known_refs}
    known_tickets = {(ref.repo_key, ref.ticket_id) for ref in all_known_refs}

    pending_recurrences: list[CorrectionSighting] = []
    new_contrary: list[ContraryEvidence] = []
    ordered = sorted(
        sightings,
        key=lambda item: (item.sighting.observation.source.recorded_at, str(item.sighting.observation.claim_id)),
    )

    def _mark_seen(ref: SourceReference, proof_locator: str, ticket_slot: tuple[RepoKey | None, str]) -> None:
        known_obs.add(ref.observation_claim_id)
        known_proofs.add(ref.proof_claim_id)
        known_locators.add(ref.locator)
        known_proof_locators.add(proof_locator)
        known_tickets.add(ticket_slot)

    for item in ordered:
        if _validate_single_sighting(item, contracts, now) is not None:
            continue
        obs = item.sighting.observation
        proof = item.sighting.proof
        assert proof is not None
        if obs.scope.project_id != candidate.project_id or item.sighting.lesson_key != candidate.lesson_key:
            continue
        ref = _source_reference(item)
        proof_locator = ref.proof_locator or ref.locator
        ticket_slot = (ref.repo_key, ref.ticket_id)
        if (
            ref.observation_claim_id in known_obs
            or ref.proof_claim_id in known_proofs
            or ref.locator in known_locators
            or proof_locator in known_proof_locators
            or ticket_slot in known_tickets
        ):
            continue
        if item.contrary:
            _mark_seen(ref, proof_locator, ticket_slot)
            new_contrary.append(_contrary_record(item, "contrary-example"))
            continue
        if obs.statement != candidate.statement:
            _mark_seen(ref, proof_locator, ticket_slot)
            new_contrary.append(_contrary_record(item, "disagreeing-observation"))
            continue
        if any(_examples_conflict(item.failure, existing) for existing in candidate.supporting_failures):
            _mark_seen(ref, proof_locator, ticket_slot)
            new_contrary.append(_contrary_record(item, "conflicting-expected-behavior"))
            continue
        if obs.source.recorded_at <= candidate.demonstration.demonstrated_at:
            continue
        _mark_seen(ref, proof_locator, ticket_slot)
        pending_recurrences.append(item)

    accepted_items: list[CorrectionSighting]
    if len(pending_recurrences) <= 1:
        accepted_items = pending_recurrences
    else:
        subgroups = _partition_consistent_subgroups(pending_recurrences)
        if len(subgroups) == 1:
            accepted_items = pending_recurrences
        else:
            neutral_items = [item for is_neutral, sub in subgroups if is_neutral for item in sub]
            non_neutral = [sub for is_neutral, sub in subgroups if not is_neutral]
            recurring_non_neutral = [
                sub for sub in non_neutral if len({_ticket_key(item) for item in sub}) >= MIN_TICKETS
            ]
            if len(recurring_non_neutral) == 1:
                winning_sub = recurring_non_neutral[0]
                accepted_items = sorted(
                    (*neutral_items, *winning_sub),
                    key=lambda item: (
                        item.sighting.observation.source.recorded_at,
                        str(item.sighting.observation.claim_id),
                    ),
                )
                winning_ids = {id(item) for item in winning_sub}
                for sub in non_neutral:
                    for item in sub:
                        if id(item) not in winning_ids:
                            new_contrary.append(_contrary_record(item, "conflicting-expected-behavior"))
            else:
                accepted_items = neutral_items
                for sub in non_neutral:
                    for item in sub:
                        new_contrary.append(_contrary_record(item, "conflicting-expected-behavior"))

    if not accepted_items and not new_contrary:
        return candidate

    merged_contrary = tuple(
        sorted(
            (*candidate.contrary_evidence, *new_contrary),
            key=lambda c: (c.reference.observed_at, c.reference.observation_claim_id),
        )
    )
    if not accepted_items:
        return replace(candidate, contrary_evidence=merged_contrary)

    recurrences = [_source_reference(item) for item in accepted_items]
    new_judgments = [item.failure.product_judgment for item in accepted_items if item.failure.product_judgment is not None]
    merged_judgments = _normalize_judgments((*candidate.product_judgments, *new_judgments))
    merged_failures = _normalize_failures((*candidate.supporting_failures, *(item.failure for item in accepted_items)))
    mechanism = candidate.mechanism
    check = candidate.check
    if any(j.blocks_demonstration for j in merged_judgments):
        mechanism = PreventionMechanism.PRODUCT_JUDGMENT
        check = replace(check, mechanism=mechanism)
    return replace(
        candidate,
        status=PreventionStatus.REOPENED,
        mechanism=mechanism,
        check=check,
        product_judgment=None,
        product_judgments=merged_judgments,
        contrary_evidence=merged_contrary,
        supporting_failures=merged_failures,
        ticket_ids=tuple(sorted({*candidate.ticket_ids, *(ref.ticket_id for ref in recurrences)})),
        source_references=(*candidate.source_references, *recurrences),
        reopened_by=(*candidate.reopened_by, *recurrences),
    )


def _sanitize_excluded_for_project(item: CorrectionSighting, pid: ProjectId) -> CorrectionSighting:
    proof = item.sighting.proof
    if proof is not None and proof.scope.project_id != pid:
        return replace(item, sighting=replace(item.sighting, proof=None))
    return item


def for_project(result: PreventionResult, requester_project_id: ProjectId) -> PreventionResult:
    """Return a strictly project-scoped slice of a PreventionResult with zero foreign-project data."""
    pid = project_id(requester_project_id)
    return PreventionResult(
        candidates=tuple(c for c in result.candidates if c.project_id == pid),
        excluded=tuple(
            (_sanitize_excluded_for_project(s, pid), r)
            for s, r in result.excluded
            if s.sighting.observation.scope.project_id == pid
        ),
        contrary_evidence=tuple(c for c in result.contrary_evidence if c.project_id == pid),
    )


def _require_same_project(candidate: PreventionCandidate, requester_project_id: ProjectId) -> ProjectId:
    pid = project_id(requester_project_id)
    if candidate.project_id != pid:
        raise UnauthorizedScopeError(
            f"project {pid!r} cannot view prevention candidate belonging to {candidate.project_id!r}"
        )
    return pid


def _case_record(case: CheckCase) -> dict[str, object]:
    return {
        "case_id": case.case_id,
        "summary": case.summary,
        "fixture": dict(case.fixture),
        "expected": case.expected,
    }


def _outcome_record(outcome: CaseOutcome) -> dict[str, object]:
    return {"case_id": outcome.case_id, "passed": outcome.passed, "detail": outcome.detail}


def _judgment_record(judgment: ProductJudgment) -> dict[str, object]:
    return {
        "question": judgment.question,
        "options": list(judgment.options),
        "owner": judgment.owner,
        "blocks_demonstration": judgment.blocks_demonstration,
    }


def to_review_record(candidate: PreventionCandidate, *, requester_project_id: ProjectId) -> dict[str, object]:
    """Serialize a candidate for same-project maintainer review; fails closed on foreign projects."""
    _require_same_project(candidate, requester_project_id)
    return {
        "proposal_id": candidate.proposal_id,
        "project_id": str(candidate.project_id),
        "repo_key": None if candidate.repo_key is None else str(candidate.repo_key),
        "lesson_key": candidate.lesson_key,
        "status": candidate.status.value,
        "mechanism": candidate.mechanism.value,
        "affected_contract": candidate.affected_contract,
        "contracts": [list(pair) for pair in candidate.contracts],
        "statement": candidate.statement,
        "ticket_ids": list(candidate.ticket_ids),
        "smallest_failure": {
            "summary": candidate.smallest_failure.summary,
            "old_case": _case_record(candidate.check.old_case),
            "revised_case": _case_record(candidate.check.revised_case),
            "control_case": _case_record(candidate.check.control_case),
        },
        "source_references": [
            {
                "ticket_id": ref.ticket_id,
                "observation_claim_id": ref.observation_claim_id,
                "proof_claim_id": ref.proof_claim_id,
                "locator": ref.locator,
                "git_sha": ref.git_sha,
                "observed_at": ref.observed_at.isoformat(),
            }
            for ref in candidate.source_references
        ],
        "product_judgment": None
        if candidate.product_judgment is None
        else _judgment_record(candidate.product_judgment),
        "product_judgments": [_judgment_record(j) for j in candidate.product_judgments],
        "contrary_evidence": [
            {
                "ticket_id": c.reference.ticket_id,
                "reason": c.reason,
                "statement": c.statement,
                "locator": c.reference.locator,
            }
            for c in candidate.contrary_evidence
        ],
        "demonstration": None
        if candidate.demonstration is None
        else {
            "old_case": _outcome_record(candidate.demonstration.old_case),
            "revised_case": _outcome_record(candidate.demonstration.revised_case),
            "control_case": _outcome_record(candidate.demonstration.control_case),
            "demonstrated_at": candidate.demonstration.demonstrated_at.isoformat(),
        },
        "reopened_by": [ref.ticket_id for ref in candidate.reopened_by],
    }


def render_candidate(candidate: PreventionCandidate, *, requester_project_id: ProjectId) -> str:
    """Render a concise review summary for a maintainer in the same project."""
    _require_same_project(candidate, requester_project_id)
    fixture_pairs = ", ".join(f"{k}={v}" for k, v in candidate.check.old_case.fixture)
    control_pairs = ", ".join(f"{k}={v}" for k, v in candidate.check.control_case.fixture)
    lines = [
        f"proposal_id: {candidate.proposal_id}",
        f"project: {candidate.project_id}",
        f"status: {candidate.status.value}",
        f"mechanism: {candidate.mechanism.value}",
        f"contract: {candidate.affected_contract}",
        f"statement: {candidate.statement}",
        f"smallest_failure: {candidate.smallest_failure.summary} ({fixture_pairs})",
        f"tickets: {', '.join(candidate.ticket_ids)}",
        "sources:",
    ]
    for ref in candidate.source_references:
        lines.append(f"  - ticket #{ref.ticket_id} ({ref.observation_claim_id} / {ref.proof_claim_id}): {ref.locator}")
    lines.extend(
        [
            "check:",
            f"  - old_case ({candidate.check.old_case.case_id}): {candidate.check.old_case.summary} [{fixture_pairs}]",
            f"  - revised_case ({candidate.check.revised_case.case_id}): {candidate.check.revised_case.summary}",
            f"  - control_case ({candidate.check.control_case.case_id}): "
            f"{candidate.check.control_case.summary} [{control_pairs}]",
        ]
    )
    if candidate.demonstration is not None:
        demo = candidate.demonstration
        lines.extend(
            [
                "demonstration:",
                f"  - old_case: {'PASS' if demo.old_case.passed else 'FAIL'} ({demo.old_case.detail})",
                f"  - revised_case: {'PASS' if demo.revised_case.passed else 'FAIL'} ({demo.revised_case.detail})",
                f"  - control_case: {'PASS' if demo.control_case.passed else 'FAIL'} ({demo.control_case.detail})",
                f"  - demonstrated_at: {demo.demonstrated_at.isoformat()}",
            ]
        )
    if candidate.reopened_by:
        lines.append(
            "reopened_by: " + ", ".join(f"ticket #{ref.ticket_id} ({ref.locator})" for ref in candidate.reopened_by)
        )
    for judgment in candidate.product_judgments:
        lines.append(f"product_judgment ({judgment.owner}): {judgment.question}")
        for option in judgment.options:
            lines.append(f"  - option: {option}")
    if candidate.contrary_evidence:
        lines.append("contrary_evidence:")
        for item in candidate.contrary_evidence:
            lines.append(f"  - ticket #{item.reference.ticket_id} [{item.reason}]: {item.statement}")
    return "\n".join(lines)


def run_qa_ownership_fixture() -> str:
    base_time = datetime(2026, 2, 1, tzinfo=timezone.utc)
    contract_name = "lib/review_gate.py:evaluate_review_gate"
    contracts = {contract_name: "sha256:" + "a" * 64}
    depends = ((contract_name, contracts[contract_name]),)
    reg = (
        ProjectIdentityRegistry.empty()
        .register_project("proj-alpha")
        .register_project("proj-beta")
        .bind_repo("proj-alpha", "acme/factory", repo_id="gh-101")
        .bind_repo("proj-beta", "other/service", repo_id="gh-202")
    )

    def _sighting(
        ticket: str,
        *,
        repo: str,
        day: int,
        failure: FailureExample,
        proven: bool = True,
        replay_of: str | None = None,
        private_prose: str | None = None,
    ) -> CorrectionSighting:
        url = f"https://github.com/{repo}/pull/{ticket}#issuecomment-{ticket}00"
        handoff = AcceptedHandoff(f"{ticket}00", "reviewer", url, base_time + timedelta(days=day), "a" * 40)
        notes = [Note("observation", "Review verdict approved a QA-required PR without an independent QA report")]
        if proven:
            notes.append(Note("proof", "pytest tests/test_review_gate.py passed"))
        claims = claims_from_handoff(reg, repo, ticket, handoff, notes)
        return CorrectionSighting(
            sighting=Sighting("review.qa-ownership", claims[0], claims[1] if proven else None, depends),
            failure=failure,
            replay_of=replay_of,
            private_prose=private_prose,
        )

    control = CheckCase(
        case_id="control-review-only",
        summary="review-only PR without QA requirement stays approved",
        fixture=(("qa_required", "false"), ("review_approved", "true")),
        expected="allow",
    )
    larger_failure = FailureExample(
        summary="review approved QA-required PR across two lanes without QA report",
        affected_contract=contract_name,
        old_case=CheckCase(
            case_id="old-missing-qa",
            summary="qa_required=true with missing QA report on local lane",
            fixture=(("lane", "local"), ("qa_report", "missing"), ("qa_required", "true")),
            expected="block",
        ),
        revised_case=CheckCase(
            case_id="revised-missing-qa",
            summary="qa_required=true blocked until independent QA report passes",
            fixture=(("lane", "local"), ("qa_report", "missing"), ("qa_required", "true")),
            expected="block",
        ),
        control_case=control,
        proposed_mechanisms=(PreventionMechanism.RUNTIME_TEST, PreventionMechanism.INVARIANT),
    )
    minimal_failure = FailureExample(
        summary="review approved QA-required PR without independent QA report",
        affected_contract=contract_name,
        old_case=CheckCase(
            case_id="old-missing-qa",
            summary="qa_required=true with missing QA report",
            fixture=(("qa_report", "missing"), ("qa_required", "true")),
            expected="block",
        ),
        revised_case=CheckCase(
            case_id="revised-missing-qa",
            summary="qa_required=true blocked until independent QA report passes",
            fixture=(("qa_report", "missing"), ("qa_required", "true")),
            expected="block",
        ),
        control_case=control,
        proposed_mechanisms=(PreventionMechanism.RUNTIME_TEST, PreventionMechanism.SHARED_INTERFACE),
    )

    sightings = [
        _sighting("401", repo="acme/factory", day=1, failure=larger_failure, private_prose="CONFIDENTIAL alpha note"),
        _sighting("419", repo="acme/factory", day=4, failure=minimal_failure),
        _sighting("4190", repo="acme/factory", day=5, failure=minimal_failure, replay_of="419"),
        _sighting("420", repo="acme/factory", day=6, failure=minimal_failure, proven=False),
        _sighting("901", repo="other/service", day=7, failure=minimal_failure, private_prose="CONFIDENTIAL beta note"),
    ]
    alpha_result = for_project(
        propose(sightings, contracts=contracts, now=base_time + timedelta(days=10)),
        project_id("proj-alpha"),
    )
    [candidate] = alpha_result.candidates

    def _old_gate(case: CheckCase) -> tuple[bool, str]:
        data = dict(case.fixture)
        decision = "allow" if data.get("review_approved", "true") == "true" else "block"
        return decision == case.expected, f"old_gate returned {decision!r} (expected {case.expected!r})"

    def _revised_gate(case: CheckCase) -> tuple[bool, str]:
        data = dict(case.fixture)
        decision = "block" if data.get("qa_required") == "true" and data.get("qa_report") != "passed" else "allow"
        return decision == case.expected, f"revised_gate returned {decision!r} (expected {case.expected!r})"

    demonstrated = run_demonstration(
        candidate,
        run_old=_old_gate,
        run_revised=_revised_gate,
        run_control=_revised_gate,
        contracts=contracts,
        observed_at=base_time + timedelta(days=12),
    )

    later_recurrence = _sighting("455", repo="acme/factory", day=20, failure=minimal_failure)
    reopened = reopen_on_recurrence(
        demonstrated,
        [later_recurrence],
        contracts=contracts,
        now=base_time + timedelta(days=25),
    )

    sections = [
        "=== Stage 1: Proposed ===",
        render_candidate(candidate, requester_project_id=project_id("proj-alpha")),
        "",
        "=== Stage 2: Demonstrated ===",
        render_candidate(demonstrated, requester_project_id=project_id("proj-alpha")),
        "",
        "=== Stage 3: Reopened ===",
        render_candidate(reopened, requester_project_id=project_id("proj-alpha")),
    ]
    return "\n".join(sections)


if __name__ == "__main__":
    print(run_qa_ownership_fixture())
