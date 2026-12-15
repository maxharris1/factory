from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from lib.experiment_replay import WorkItem
from lib.experiment_spec import AssignmentSubject, ExperimentSpec, allocation_key_for, assign_experiment
from lib.orchestrate import RouteError, assert_cross_family

_REVIEWERS = ("claude", "codex")
_SHA = re.compile(r"[0-9a-f]{40}")
_CONTAMINATION = re.compile(
    r"orch:v1|\b[\w-]+-bot\b|\b(?:answer[ _-]?key|request[ _-]?changes|original[ _-]?verdict)\b|"
    r"\b(?:actor|author|builder|reviewer|co-authored-by|verdict|later[ _-]?fix)\b[\s\"']*[:=]|"
    r"^\s*APPROVE\s*$",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class ReviewEvent:
    """One observation at its availability time. A review-start pins both revisions.

    Supply plain diff, proof and check bodies separately from handoff metadata.
    Mark any unseparated discussion, identity or outcome data as contaminated.
    """

    kind: str
    recorded_at: str
    head: str
    base: str = ""
    text: str = ""
    actor: str = ""
    contaminated: bool = False
    round_number: int = 1


@dataclass(frozen=True)
class ReviewCandidate:
    subject: AssignmentSubject
    requirements: WorkItem | None
    events: tuple[ReviewEvent, ...]
    builder_model: str | None = None
    calibration: bool = False
    contaminated: bool = False


@dataclass(frozen=True)
class Challenger:
    model: str | None
    status: Literal["available", "skipped", "unavailable"] = "available"


@dataclass(frozen=True)
class ChallengerInput:
    harness: str
    status: str
    payload: str | None = None


@dataclass(frozen=True)
class FrozenCase:
    case_id: str
    as_of: str
    input_sha256: str
    challengers: tuple[ChallengerInput, ...]


@dataclass(frozen=True)
class Exclusion:
    case_id: str
    reason: str


@dataclass(frozen=True)
class ReviewSample:
    cases: tuple[FrozenCase, ...]
    excluded: tuple[Exclusion, ...]


class _Ineligible(ValueError):
    pass


def _at(value: str) -> datetime:
    try:
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            raise ValueError
        return at.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise _Ineligible("invalid-timestamp") from None


def _boundary(events: tuple[ReviewEvent, ...]) -> tuple[datetime, str, str]:
    starts = [(_at(e.recorded_at), e) for e in events if e.kind == "review-start" and e.round_number == 1]
    if not starts:
        raise _Ineligible("missing-review")
    first = min(at for at, _ in starts)
    revisions = {(e.base, e.head) for at, e in starts if at == first}
    if len(revisions) != 1:
        raise _Ineligible("ambiguous-revision")
    base, head = revisions.pop()
    if not _SHA.fullmatch(base or "") or not _SHA.fullmatch(head or "") or base == head:
        raise _Ineligible("ambiguous-revision")
    return first, base, head


def _reviewed(event: ReviewEvent, base: str, head: str) -> bool:
    return event.head == head and (not event.base or event.base == base)


def _artifacts(
    events: tuple[ReviewEvent, ...], boundary: datetime, base: str, head: str,
) -> tuple[str, list[dict[str, str]], set[str]]:
    diffs: set[str] = set()
    evidence: set[tuple[datetime, str, str]] = set()
    actors: set[str] = set()
    for event in events:
        if event.round_number != 1 or event.kind not in ("ready", "review-start", "diff", "proof", "check"):
            continue
        at = _at(event.recorded_at)
        if at > boundary:
            continue
        if event.actor:
            actors.add(event.actor)
        if event.kind == "ready" or not _reviewed(event, base, head):
            continue
        if event.contaminated:
            raise _Ineligible("contaminated-input")
        if event.kind == "diff" and event.base == base:
            diffs.add(event.text)
        elif event.kind in ("proof", "check"):
            evidence.add((at, event.kind, event.text))

    if len(diffs) > 1:
        raise _Ineligible("ambiguous-diff")
    diff = next(iter(diffs), "")
    if not diff.strip():
        raise _Ineligible("missing-diff")
    if not evidence or any(not text.strip() for _, _, text in evidence):
        raise _Ineligible("missing-evidence")
    return diff, [{"kind": kind, "text": text} for _, kind, text in sorted(evidence)], actors


def _snapshot(candidate: ReviewCandidate, work_id: str) -> tuple[str, str]:
    boundary, base, head = _boundary(candidate.events)
    work = candidate.requirements
    if not work or not work.ticket.strip() or not work.criteria or not all(c.strip() for c in work.criteria):
        raise _Ineligible("missing-requirements")
    if work.id != work_id:
        raise _Ineligible("work-id-mismatch")
    if _at(work.recorded_at) > boundary:
        raise _Ineligible("input-after-as-of")

    diff, evidence, actors = _artifacts(candidate.events, boundary, base, head)
    identities = [re.compile(rf"(?<!\w){re.escape(actor)}(?!\w)", re.I) for actor in actors]
    for text in (work.ticket, *work.criteria, diff, *(item["text"] for item in evidence)):
        if _CONTAMINATION.search(text) or any(identity.search(text) for identity in identities):
            raise _Ineligible("contaminated-input")
    payload = {
        "ticket": work.ticket,
        "criteria": work.criteria,
        "base": base,
        "head": head,
        "diff": diff,
        "evidence": evidence,
    }
    return boundary.isoformat().replace("+00:00", "Z"), json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _challenger_input(
    harness: str, challenger: Challenger | None, builder_model: str | None, payload: str,
) -> ChallengerInput:
    if challenger is None:
        return ChallengerInput(harness, "unavailable")
    if challenger.status != "available":
        return ChallengerInput(harness, challenger.status)
    try:
        assert_cross_family("gemini", builder_model, harness, challenger.model)
    except RouteError:
        return ChallengerInput(harness, "cross-family-ineligible")
    return ChallengerInput(harness, "eligible", payload)


def _freeze(
    spec: ExperimentSpec, candidate: ReviewCandidate, work_id: str, case_id: str,
    challengers: Mapping[str, Challenger], calibration: set[str],
) -> FrozenCase:
    subject = candidate.subject
    if subject.risk != "low":
        raise _Ineligible("risk-not-eligible")
    if subject.harness != "gemini" or subject.role != "builder":
        raise _Ineligible("builder-not-eligible")
    if allocation_key_for(spec.allocation_unit, subject) in calibration:
        raise _Ineligible("calibration")
    if candidate.contaminated:
        raise _Ineligible("contaminated-input")
    assignment = assign_experiment(spec, subject)
    if not assignment.assigned:
        raise _Ineligible(assignment.reason)
    as_of, payload = _snapshot(candidate, work_id)
    return FrozenCase(
        case_id, as_of, hashlib.sha256(payload.encode()).hexdigest(),
        tuple(_challenger_input(name, challengers.get(name), candidate.builder_model, payload) for name in _REVIEWERS),
    )


def freeze_review_inputs(
    spec: ExperimentSpec, candidates: Sequence[ReviewCandidate], *, challengers: Mapping[str, Challenger],
) -> ReviewSample:
    """Freeze a held-out sample from complete ticket histories and initial WorkItems.

    WorkItem ids use the cohort's lowercase repo#ticket format. Include calibration
    candidates so their allocation units stay out of the sample. Only payload is
    reviewer-visible. A missing challenger entry means unavailable.
    """
    calibration = {
        allocation_key_for(spec.allocation_unit, c.subject) for c in candidates if c.calibration
    }
    results: dict[str, FrozenCase | Exclusion] = {}
    for candidate in candidates:
        subject = candidate.subject
        work_id = f"{subject.repo.strip().lower()}#{subject.ticket_id.strip()}"
        case_id = hashlib.sha256(f"{spec.experiment_id}\x1f{spec.sample_rule.salt}\x1f{work_id}".encode()).hexdigest()
        try:
            result: FrozenCase | Exclusion = _freeze(spec, candidate, work_id, case_id, challengers, calibration)
        except _Ineligible as error:
            result = Exclusion(case_id, str(error))
        if case_id in results and results[case_id] != result:
            result = Exclusion(case_id, "conflicting-retry")
        results[case_id] = result
    ordered = [results[key] for key in sorted(results)]
    return ReviewSample(
        tuple(row for row in ordered if isinstance(row, FrozenCase)),
        tuple(row for row in ordered if isinstance(row, Exclusion)),
    )
