"""Overlay independent journey evidence on the parent outcome row.

Results rows carry no obligation or transition, so each event is bound to both
through operator-frozen ``EvidenceMatch`` rows. Only independent, non-rehearsal
evidence counts: control and rehearsal runs stay visible but never change the
row or emit a cohort audit. Nothing here writes a register or ledger. See #7176.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from lib import eval_parent_cohort, initiative_acceptance, qa_attribution
from lib.initiative_outcome_report import Contradiction, OutcomeRow, ParentPromise, report

CONTROL_PROJECT = "journey-control"
Severity = Literal["critical", "major", "minor"]
EvidenceStatus = Literal["matched", "stale-head", "evaluator-error"]
JourneyStatus = Literal["no-run", "evaluator-error", "stale-head", "rehearsal-only", "matched"]
_OVERPRECISE = re.compile(r"[.,]\d{7,}")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_ATTRIBUTION = {
    "introduced": (True, "product-defect", "builder"),
    "inherited": (False, "pre-existing", "product-owner"),
}


@dataclass(frozen=True)
class ParentEntry:
    parent: str
    promise: ParentPromise
    intent_revision: str | None = None

    @property
    def revision(self) -> str:
        if self.intent_revision is not None:
            return self.intent_revision
        return initiative_acceptance.intent_revision(self.promise.spec.initiative)


@dataclass(frozen=True)
class EvidenceMatch:
    event_id: str
    parent: str
    journey: str
    outcome_id: str
    proof_id: str
    from_step: str
    to_step: str
    severity: Severity
    observed_at: str
    runtime_seconds: float | None = None
    cost_usd: float | None = None


@dataclass(frozen=True)
class MatchedEvidence:
    match: EvidenceMatch
    head: str | None
    base_head: str | None
    protocol: str | None
    artifacts_verified: int
    required_qa: str | None
    production: bool
    status: EvidenceStatus
    verdict: str | None
    attribution: str | None
    incomplete_reasons: tuple[str, ...]

    @property
    def material(self) -> bool:
        return _ATTRIBUTION.get(self.attribution or "", (True,))[0]


@dataclass(frozen=True)
class JourneyContradiction:
    evidence: MatchedEvidence
    owner_id: str
    outcome_text: str
    outcome_source: str
    proof_method: str
    attribution: qa_attribution.Attribution


@dataclass(frozen=True)
class ParentAssessment:
    parent: str
    outcome: OutcomeRow
    contradictions: tuple[JourneyContradiction, ...]
    evidence: tuple[MatchedEvidence, ...]
    required_qa: tuple[str, ...]
    journey_status: JourneyStatus
    audit_observations: tuple[dict, ...]


@dataclass(frozen=True)
class CohortReconciliation:
    register_digest: str
    enrollment: eval_parent_cohort.Enrollment
    cohort: eval_parent_cohort.CohortReport
    challenges: eval_parent_cohort.CohortReport
    assessments: dict[str, ParentAssessment]


def _refuse(reason: str, detail: str) -> ValueError:
    return ValueError(f"{reason}: {detail}")


def _instant(value: str, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise _refuse("invalid-timestamp", f"{name} is not an ISO timestamp") from None
    if _OVERPRECISE.search(value) or parsed.tzinfo is None:
        raise _refuse("invalid-timestamp", f"{name} needs a timezone and at most microseconds")
    return parsed.astimezone(UTC)


def _hex(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.replace(":", "")
    return raw if _HEX40.fullmatch(raw) else None


def _production(provenance: Mapping, entry: Mapping) -> bool:
    mode = provenance.get("mode")
    return (
        provenance.get("scope") == "independent"
        and provenance.get("rehearsal") is False
        and isinstance(mode, str)
        and bool(mode)
        and "rehearsal" not in mode.lower()
        and provenance.get("project_id") != CONTROL_PROJECT
        and entry.get("project") != CONTROL_PROJECT
        and entry.get("scope", "independent") == "independent"
        and entry.get("rehearsal", False) is False
    )


def _index(project: str, records: Iterable[Mapping]) -> dict[str, tuple[Mapping, Mapping]]:
    rows: dict[str, tuple[Mapping, Mapping]] = {}
    for record in records:
        provenance = record["provenance"]
        if provenance.get("project_id") != project:
            raise _refuse("mixed-project", f"results for {provenance.get('project_id')!r}, not {project!r}")
        for entry in record["entries"]:
            if entry.get("project") != project:
                raise _refuse("mixed-project", f"entry for {entry.get('project')!r}, not {project!r}")
            event = entry.get("event_id")
            if entry.get("status") == "duplicate" or not event:
                continue
            current = rows.get(event)
            if current and current[1].get("intent_revision") != entry.get("intent_revision"):
                raise _refuse("revision-drift", f"{event} has conflicting intent revisions")
            if current and current[1].get("completed") and entry.get("completed"):
                if _outcome(entry) != _outcome(current[1]):
                    raise _refuse("conflicting-event", f"{event} finished twice with different outcomes")
            if current is None or _rank(provenance, entry) > _rank(*current):
                rows[event] = (provenance, entry)
    return rows


def _rank(provenance: Mapping, entry: Mapping) -> tuple[bool, bool]:
    return bool(entry.get("completed")), _production(provenance, entry)


def _outcome(entry: Mapping) -> tuple:
    return tuple(entry.get(key) for key in ("verdict", "attribution", "head", "base", "protocol"))


def _evidence(match: EvidenceMatch, provenance: Mapping, entry: Mapping, head: str | None) -> MatchedEvidence:
    entry_head = _hex(entry.get("head"))
    verdict = entry.get("verdict")
    if (
        entry.get("execution") == "missing-adapter"
        or not entry.get("complete")
        or not entry.get("completed")
        or verdict not in ("supported", "contradicted")
    ):
        status: EvidenceStatus = "evaluator-error"
    elif entry_head != head:
        status = "stale-head"
    else:
        status = "matched"
    return MatchedEvidence(
        match=match,
        head=entry_head,
        base_head=_hex(entry.get("base")),
        protocol=entry.get("protocol"),
        artifacts_verified=entry.get("artifacts_verified") or 0,
        required_qa=entry.get("required_qa"),
        production=_production(provenance, entry),
        status=status,
        verdict=verdict,
        attribution=entry.get("attribution"),
        incomplete_reasons=tuple(entry.get("incomplete_reasons") or ()),
    )


def _qa_attribution(evidence: MatchedEvidence) -> qa_attribution.Attribution:
    match = evidence.match
    _, cause, role = _ATTRIBUTION.get(evidence.attribution or "", (True, "unknown", "qa"))
    return qa_attribution.Attribution(
        cause,
        role,
        f"journey {match.journey} {match.from_step} -> {match.to_step} contradicted at {evidence.head}",
    )


def _audit(project: str, evidence: MatchedEvidence) -> dict:
    match = evidence.match
    observation = {
        "parent": match.parent,
        "journey": match.journey,
        "project": project,
        "kind": "audit",
        "at": match.observed_at,
        "report": match.event_id.replace(":", ""),
        "result": "verified" if evidence.verdict == "supported" else "contradicted",
    }
    if evidence.verdict == "contradicted":
        observation.update(material=evidence.material, severity=match.severity)
    return observation


def _journey_status(evidence: tuple[MatchedEvidence, ...]) -> JourneyStatus:
    statuses = {(item.production, item.status) for item in evidence}
    if (True, "matched") in statuses:
        return "matched"
    if (False, "matched") in statuses:
        return "rehearsal-only"
    if any(status == "stale-head" for _, status in statuses):
        return "stale-head"
    return "evaluator-error" if statuses else "no-run"


def _assess(
    project: str,
    entry: ParentEntry,
    evidence: tuple[MatchedEvidence, ...],
    now: float,
) -> ParentAssessment:
    initiative = entry.promise.spec.initiative
    outcomes = {outcome.id: outcome for outcome in initiative.outcomes}
    methods = {method.id: method.method for method in initiative.proof_methods}
    row = report(entry.promise, now=now)
    owned = initiative.id == entry.promise.initiative_id
    counted = [item for item in evidence if owned and item.production and item.status == "matched"]
    contradictions = []
    for item in counted:
        if item.verdict != "contradicted":
            continue
        match = item.match
        outcome = outcomes[match.outcome_id]
        contradictions.append(
            JourneyContradiction(
                item, outcome.owner_id, outcome.text, outcome.source, methods[match.proof_id], _qa_attribution(item)
            )
        )
    if contradictions:
        overlay = [
            Contradiction(
                kind="transition",
                outcome_id=c.evidence.match.outcome_id,
                proof_id=c.evidence.match.proof_id,
                owner_id=c.owner_id,
                from_step=c.evidence.match.from_step,
                to_step=c.evidence.match.to_step,
                head=c.evidence.head,
                base_head=c.evidence.base_head,
                attribution=c.attribution,
            )
            for c in contradictions
        ]
        merged = tuple(
            sorted((*row.contradictions, *overlay), key=lambda item: (item.kind, item.outcome_id, item.proof_id))
        )
        verification = "failed" if row.verification != "pending" else row.verification
        row = replace(row, contradictions=merged, verification=verification)
    return ParentAssessment(
        parent=entry.parent,
        outcome=row,
        contradictions=tuple(contradictions),
        evidence=evidence,
        required_qa=tuple(item.required_qa for item in evidence if item.required_qa is not None),
        journey_status=_journey_status(evidence),
        audit_observations=tuple(_audit(project, item) for item in counted),
    )


def assess_parents(
    project: str,
    parents: Iterable[ParentEntry],
    results_records: Iterable[Mapping],
    matches: Iterable[EvidenceMatch],
    *,
    as_of: str,
) -> dict[str, ParentAssessment]:
    cutoff = _instant(as_of, "as_of")
    by_parent: dict[str, ParentEntry] = {}
    for entry in parents:
        if entry.promise.project_id != project:
            raise _refuse("mixed-project", f"parent {entry.parent} belongs to {entry.promise.project_id!r}")
        if entry.parent in by_parent:
            raise _refuse("duplicate-parent", entry.parent)
        by_parent[entry.parent] = entry
    rows = _index(project, results_records)

    collected: dict[str, list[MatchedEvidence]] = {parent: [] for parent in by_parent}
    seen: set[str] = set()
    for match in matches:
        if match.event_id in seen:
            raise _refuse("duplicate-match", match.event_id)
        seen.add(match.event_id)
        if match.event_id not in rows:
            raise _refuse("unknown-event", match.event_id)
        provenance, row = rows[match.event_id]
        if match.parent not in by_parent or row.get("parent") != match.parent or row.get("journey") != match.journey:
            raise _refuse("match-mismatch", f"{match.event_id} is not parent {match.parent} journey {match.journey}")
        parent = by_parent[match.parent]
        spec = parent.promise.spec
        outcome = next((o for o in spec.initiative.outcomes if o.id == match.outcome_id), None)
        if outcome is None or match.proof_id not in outcome.proof_ids:
            raise _refuse("unknown-obligation", f"({match.outcome_id}, {match.proof_id})")
        if row.get("intent_revision") != parent.revision:
            raise _refuse("revision-drift", f"{match.event_id} ran {row.get('intent_revision')}, not {parent.revision}")
        if match.severity not in ("critical", "major", "minor"):
            raise _refuse("invalid-severity", match.event_id)
        for value in (match.runtime_seconds, match.cost_usd):
            if value is not None and (type(value) not in (int, float) or not 0 <= value < math.inf):
                raise _refuse("invalid-cost", match.event_id)
        if _instant(match.observed_at, "observed_at") > cutoff:
            continue
        collected[match.parent].append(_evidence(match, provenance, row, spec.integrated_head))

    return {
        parent: _assess(project, by_parent[parent], tuple(items), cutoff.timestamp())
        for parent, items in collected.items()
    }


def reconcile_cohort(
    register: dict,
    expected_digest: str,
    observations: dict,
    parents: Iterable[ParentEntry],
    results_records: Iterable[Mapping],
    matches: Iterable[EvidenceMatch],
    *,
    as_of: str,
) -> CohortReconciliation:
    parsed = eval_parent_cohort.parse_register(register)
    enrollment = eval_parent_cohort.enroll(parsed)
    if enrollment.register_digest != expected_digest:
        raise ValueError("register-digest-mismatch")
    if observations.get("project") != parsed.project:
        raise _refuse("mixed-project", "observations and register disagree")

    journeys = {row.parent: row.journey for row in (*enrollment.enrolled, *enrollment.challenges)}
    entries = tuple(parents)
    for entry in entries:
        if entry.parent not in journeys:
            raise _refuse("unenrolled-parent", entry.parent)
        pinned = entry.intent_revision
        if pinned is not None and pinned != initiative_acceptance.intent_revision(entry.promise.spec.initiative):
            raise _refuse("revision-drift", entry.parent)
    if missing := journeys.keys() - {entry.parent for entry in entries}:
        raise _refuse("missing-parent", ", ".join(sorted(missing)))
    bindings = tuple(matches)
    for match in bindings:
        if journeys.get(match.parent) != match.journey:
            raise _refuse("match-mismatch", f"{match.event_id} disagrees with the registered journey")

    assessments = assess_parents(parsed.project, entries, results_records, bindings, as_of=as_of)
    records = observations.get("records")
    if not isinstance(records, list):
        raise ValueError("observations.records is not a list")
    audits = (audit for assessment in assessments.values() for audit in assessment.audit_observations)
    events = eval_parent_cohort.parse_observations({**observations, "records": [*records, *audits]}, parsed)
    return CohortReconciliation(
        register_digest=enrollment.register_digest,
        enrollment=enrollment,
        cohort=eval_parent_cohort.report(enrollment, events, as_of),
        challenges=eval_parent_cohort.report(replace(enrollment, enrolled=enrollment.challenges), events, as_of),
        assessments=assessments,
    )


def _fraction(numerator: int, denominator: int) -> dict:
    return asdict(eval_parent_cohort.Fraction(numerator, denominator, numerator / denominator if denominator else None))


def _measure(values: list[float | None]) -> dict:
    known = [value for value in values if value is not None]
    missing = len(values) - len(known)
    known_total = round(math.fsum(known), 6) if known else None
    total = None if missing else known_total
    return {
        "status": "measured" if total is not None else "unknown",
        "observed": len(known),
        "expected": len(values),
        "missing": missing,
        "known_total": known_total,
        "total": total,
    }


def _section(cohort: eval_parent_cohort.CohortReport, assessments: list[ParentAssessment], eligible: dict) -> dict:
    scoring = cohort.scoring
    evidence = [item for assessment in assessments for item in assessment.evidence]
    counted = [item for item in evidence if item.production and item.status == "matched"]
    return {
        "eligible": eligible,
        "reached": _fraction(sum(a.journey_status == "matched" for a in assessments), len(assessments)),
        "proved": _fraction(scoring.counts["verified"], scoring.denominator),
        "contradicted": _fraction(scoring.counts["contradicted"], scoring.denominator),
        "unknown": _fraction(scoring.counts["unknown"], scoring.denominator),
        "states": dict(scoring.counts),
        "audit_coverage": asdict(cohort.claimed_pass_audit_coverage),
        "errors": {
            "material_false_passes": sorted(list(miss) for miss in cohort.material_false_passes),
            "missing_proof": sorted(a.parent for a in assessments if a.outcome.verification == "missing_proof"),
            "inherited_failures": sorted(
                [a.parent, c.evidence.match.journey, c.evidence.match.event_id.replace(":", "")]
                for a in assessments
                for c in a.contradictions
                if not c.evidence.material
            ),
            "evaluator_errors": sorted(
                [a.parent, item.match.journey, item.match.event_id.replace(":", ""), list(item.incomplete_reasons)]
                for a in assessments
                for item in a.evidence
                if item.status == "evaluator-error"
            ),
        },
        "costs": {
            "runtime_seconds": _measure([item.match.runtime_seconds for item in counted]),
            "journey_spend_usd": _measure([item.match.cost_usd for item in counted]),
            "cohort_spend": asdict(cohort.spend),
        },
    }


def export_decision(reconciliation: CohortReconciliation) -> dict:
    enrollment = reconciliation.enrollment
    assessments = reconciliation.assessments
    enrolled = [assessments[row.parent] for row in enrollment.enrolled]
    challenges = [assessments[row.parent] for row in enrollment.challenges]
    cohort_eligible = _fraction(len(enrolled), eval_parent_cohort.COHORT_SIZE) | {
        "shortfall": enrollment.shortfall,
        "excluded": len(enrollment.excluded),
        "unresolved_before_boundary": len(enrollment.unresolved_before_boundary),
    }
    reasons = [
        *reconciliation.cohort.expansion_reasons,
        *(f"challenge: {reason}" for reason in reconciliation.challenges.expansion_reasons),
    ]
    return {
        "mode": "offline-read-only",
        "gate_effect": "none",
        "register_digest": reconciliation.register_digest,
        "as_of": reconciliation.cohort.scoring.as_of,
        "cohort": _section(reconciliation.cohort, enrolled, cohort_eligible),
        "challenges": _section(reconciliation.challenges, challenges, _fraction(len(challenges), len(challenges))),
        "recommendation": "paused" if reasons else "clear",
        "pause_reasons": reasons,
    }
