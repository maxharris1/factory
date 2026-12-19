"""Pin matched review cases: several reviewer arms on identical work, free of contamination."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass


class MatchError(ValueError):
    pass


@dataclass(frozen=True)
class Work:
    project: str
    parent: str
    intent: str
    base: str
    head: str


@dataclass(frozen=True)
class MatchedCase:
    case_id: str
    work: Work
    writer: str
    evidence: str


@dataclass(frozen=True)
class ArmReview:
    case_id: str
    arm: str
    reviewer: str
    work: Work
    verdict: str
    findings: tuple[str, ...]
    rounds: int
    merged: bool | None
    served_model: str | None = None


@dataclass(frozen=True)
class Manifest:
    payload: bytes
    digest: str


def _identity(name: str) -> str:
    return name.strip().casefold()


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def pin(cases: Iterable[MatchedCase], reviews: Iterable[ArmReview], *, calibration_ids: Iterable[str]) -> Manifest:
    """Raise MatchError unless every case has two or more clean arms on its exact work.

    `calibration_ids` holds calibration case ids and calibration parents alike.
    """
    calibration = set(calibration_ids)
    by_id: dict[str, MatchedCase] = {}
    for case in cases:
        if case.case_id in by_id:
            raise MatchError(f"{case.case_id}: duplicate case")
        if case.case_id in calibration or case.work.parent in calibration:
            raise MatchError(f"{case.case_id}: reused calibration case or parent")
        by_id[case.case_id] = case

    arms: dict[str, dict[str, ArmReview]] = {case_id: {} for case_id in by_id}
    for review in reviews:
        case = by_id.get(review.case_id)
        if case is None:
            raise MatchError(f"{review.case_id}: unknown case")
        case_arms = arms[case.case_id]
        if review.arm in case_arms:
            raise MatchError(f"{case.case_id}: duplicate arm {review.arm}")
        if review.work != case.work:
            raise MatchError(f"{case.case_id}: changed input in arm {review.arm}")
        reviewer = _identity(review.reviewer)
        if reviewer == _identity(case.writer):
            raise MatchError(f"{case.case_id}: reviewer is the writer in arm {review.arm}")
        if any(_identity(other.reviewer) == reviewer for other in case_arms.values()):
            raise MatchError(f"{case.case_id}: reviewer in two arms")
        case_arms[review.arm] = review

    for case_id, case_arms in arms.items():
        if len(case_arms) < 2:
            raise MatchError(f"{case_id}: fewer than two arms")

    payload = _canonical(
        {
            "cases": [
                {**asdict(by_id[case_id]), "arms": [asdict(arms[case_id][arm]) for arm in sorted(arms[case_id])]}
                for case_id in sorted(by_id)
            ]
        }
    )
    return Manifest(payload=payload, digest=hashlib.sha256(payload).hexdigest())
