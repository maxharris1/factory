from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from lib.feeder.template import parse_intake
from lib.initiative_requirements import Initiative

_ID = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?"
_ID_LIST = rf"`?{_ID}`?(?:\s*,\s*`?{_ID}`?)*"
_REQ_TAG = re.compile(rf"\(\s*req\s*:\s*(?P<ids>{_ID_LIST})\s*(?:;[^)]*)?\)", re.IGNORECASE)
_PROOF_TAG = re.compile(rf"(?<!\w)proof\s*:\s*(?P<ids>{_ID_LIST})(?![A-Za-z0-9_-])", re.IGNORECASE)
_AC_PREFIX = re.compile(r"^(?:\*\*|__|`)?(ac-\d+)(?:\*\*|__|`)?\s*:\s*", re.IGNORECASE)


@dataclass(frozen=True)
class Claim:
    slice_id: str
    outcome_id: str
    proof_ids: tuple[str, ...] = ()
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "proof_ids", tuple(sorted(set(self.proof_ids))))


@dataclass(frozen=True)
class Deferral:
    outcome_id: str
    decision: str
    destination: str


@dataclass(frozen=True)
class CoverageReport:
    missing: tuple[str, ...] = ()
    downgraded: tuple[tuple[str, tuple[str, ...]], ...] = ()
    unassigned: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()
    invalid_deferrals: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not (
            self.missing
            or self.downgraded
            or self.unassigned
            or self.unknown
            or self.invalid_deferrals
        )


def _nonempty(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _extract_ids(pattern: re.Pattern[str], text: str) -> tuple[str, ...]:
    found: list[str] = []
    for match in pattern.finditer(text):
        for token in match.group("ids").split(","):
            cleaned = token.strip().strip("`")
            if cleaned:
                found.append(cleaned)
    return tuple(dict.fromkeys(found))


def claims_from_child(slice_id: str, body: str) -> tuple[Claim, ...]:
    """Parse explicit `(req: <id>[, <id>])` and optional `proof: <id>` tags from a child ticket body."""
    intake = parse_intake(body, ())
    claims: list[Claim] = []
    for position, criterion in enumerate(intake.criteria, start=1):
        req_ids = _extract_ids(_REQ_TAG, criterion)
        if not req_ids:
            continue
        proof_ids = _extract_ids(_PROOF_TAG, criterion)
        prefix = _AC_PREFIX.match(criterion)
        label = prefix.group(1).lower() if prefix else f"ac-{position}"
        for outcome_id in req_ids:
            claims.append(Claim(slice_id=slice_id, outcome_id=outcome_id, proof_ids=proof_ids, label=label))
    return tuple(claims)


def check_coverage(
    initiative: Initiative,
    claims: Iterable[Claim],
    deferrals: Iterable[Deferral] = (),
) -> CoverageReport:
    slices = {item.id for item in initiative.slices}
    outcomes = {item.id: item for item in initiative.outcomes}

    invalid_deferrals: set[str] = set()
    valid_deferrals: set[str] = set()
    for deferral in deferrals:
        if (
            deferral.outcome_id in outcomes
            and _nonempty(deferral.decision)
            and _nonempty(deferral.destination)
        ):
            valid_deferrals.add(deferral.outcome_id)
        else:
            invalid_deferrals.add(deferral.outcome_id)
    deferred = valid_deferrals - invalid_deferrals

    unknown: set[str] = set()
    claiming_slices: dict[str, set[str]] = {}
    claimed_proofs: dict[str, set[str]] = {}
    for claim in claims:
        known_slice = claim.slice_id in slices
        known_outcome = claim.outcome_id in outcomes
        if not known_slice:
            unknown.add(claim.slice_id)
        if not known_outcome:
            unknown.add(claim.outcome_id)
        if known_slice and known_outcome:
            claiming_slices.setdefault(claim.outcome_id, set()).add(claim.slice_id)
            claimed_proofs.setdefault(claim.outcome_id, set()).update(claim.proof_ids)

    missing: list[str] = []
    downgraded: list[tuple[str, tuple[str, ...]]] = []
    unassigned: list[str] = []
    for outcome_id in sorted(outcomes):
        if outcome_id in deferred:
            continue
        claimants = claiming_slices.get(outcome_id)
        if not claimants:
            missing.append(outcome_id)
            continue
        outcome = outcomes[outcome_id]
        if outcome.owner_id not in claimants:
            unassigned.append(outcome_id)
        dropped = tuple(sorted(set(outcome.proof_ids) - claimed_proofs.get(outcome_id, set())))
        if dropped:
            downgraded.append((outcome_id, dropped))

    return CoverageReport(
        missing=tuple(missing),
        downgraded=tuple(downgraded),
        unassigned=tuple(unassigned),
        unknown=tuple(sorted(unknown)),
        invalid_deferrals=tuple(sorted(invalid_deferrals)),
        deferred=tuple(sorted(deferred)),
    )
