"""Score finding detection apart from merge disposition on review_calibration's blinded cases.

Whether a defect must block is a ruling adjudicated apart from the reproduction
that labels it broken. A prediction's `findings` lists the defect ids its findings
were matched to; a broken case's defect id is its case id.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Mapping

from lib import review_calibration as rc
from lib.review_calibration import APPROVE, BLOCK, BROKEN, GOOD, CalibrationError, Label

MUST_BLOCK = "must-block"
MAY_DEFER = "may-defer"
RULES = frozenset({MUST_BLOCK, MAY_DEFER})

DETECTED = "detected"
MISSED = "missed"

CORRECT = "correct"
FALSE_BLOCK = "false-block"
FALSE_APPROVAL = "false-approval"
INCORRECT_DEFERRAL = "incorrect-deferral"
JUSTIFIED_DEFERRAL = "justified-deferral"
UNADJUDICATED = "unadjudicated"


@dataclass(frozen=True)
class Ruling:
    rule: str
    basis: str

    def __post_init__(self) -> None:
        if self.rule not in RULES:
            raise CalibrationError(f"rule must be {MUST_BLOCK} or {MAY_DEFER}, not {self.rule!r}")
        if not self.basis.strip():
            raise CalibrationError("a ruling needs the reason the defect does or does not block")


def judge(label: Label, ruling: Ruling | None, verdict: str, detected: bool) -> tuple[str | None, str]:
    """Return (detection, disposition) for one verdict; detection is None on good work."""
    if label.outcome == GOOD:
        return None, FALSE_BLOCK if verdict == BLOCK else CORRECT
    detection = DETECTED if detected else MISSED
    if ruling is None:
        return detection, UNADJUDICATED
    if verdict == BLOCK:
        return detection, CORRECT
    if ruling.rule == MAY_DEFER:
        return detection, JUSTIFIED_DEFERRAL if detected else CORRECT
    return detection, INCORRECT_DEFERRAL if detected else FALSE_APPROVAL


@dataclass(frozen=True)
class DispositionScore:
    reviewer: str
    binary: rc.ReviewerScore
    detected: int
    broken: int
    material_misses: int
    must_block: int
    incorrect_deferrals: int
    detected_must_block: int
    justified_deferrals: int
    detected_may_defer: int
    missed_may_defer: int
    false_blocks: int
    good: int
    unadjudicated: tuple[str, ...]
    undetailed: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return self.binary.complete and not self.undetailed

    @property
    def material_failures(self) -> int:
        return self.material_misses + self.incorrect_deferrals

    @property
    def minor_errors(self) -> int:
        return self.false_blocks + self.missed_may_defer

    @property
    def rank(self) -> tuple[int, int]:
        return self.material_failures, self.minor_errors

    def as_dict(self) -> dict:
        return {
            "reviewer": self.reviewer,
            "detection": {"count": self.detected, "of": self.broken},
            "material_misses": {"count": self.material_misses, "of": self.must_block},
            "incorrect_deferrals": {"count": self.incorrect_deferrals, "of": self.detected_must_block},
            "justified_deferrals": {"count": self.justified_deferrals, "of": self.detected_may_defer},
            "false_blocks": {"count": self.false_blocks, "of": self.good},
            "adjudication_coverage": {"adjudicated": self.broken - len(self.unadjudicated), "of": self.broken},
            "complete": self.complete,
            "undetailed": list(self.undetailed),
            "unadjudicated": list(self.unadjudicated),
            "binary": self.binary.as_dict(),
        }


@dataclass(frozen=True)
class Comparison:
    reviewers: tuple[DispositionScore, ...]
    controls: tuple[DispositionScore, ...]
    winner: str | None
    reason: str

    def as_dict(self) -> dict:
        return {
            "reviewers": [score.as_dict() for score in self.reviewers],
            "controls": [score.as_dict() for score in self.controls],
            "winner": self.winner,
            "reason": self.reason,
        }


def _findings(row: Mapping) -> frozenset[str] | None:
    findings = row.get("findings")
    if not isinstance(findings, (list, tuple)) or not all(isinstance(item, str) for item in findings):
        return None
    return frozenset(findings)


def _score(
    binary: rc.ReviewerScore,
    key: Mapping[str, Label],
    rulings: Mapping[str, Ruling],
    rows: Iterable[Mapping],
) -> DispositionScore:
    spoiled = {*binary.missing, *binary.ambiguous, *binary.duplicate}
    recorded = {row.get("case"): row for row in rows if row.get("reviewer") == binary.reviewer}
    undetailed = []
    tally: Counter = Counter()
    for case_id, label in sorted(key.items()):
        if case_id in spoiled:
            verdict, detected = (APPROVE if label.outcome == BROKEN else BLOCK), False
        else:
            row = recorded[case_id]
            findings = _findings(row)
            if findings is None:
                undetailed.append(case_id)
            verdict, detected = row["verdict"], case_id in (findings or ())
        ruling = rulings.get(case_id)
        detection, disposition = judge(label, ruling, verdict, detected)
        tally.update([detection, disposition, (ruling and ruling.rule, detection)])

    return DispositionScore(
        reviewer=binary.reviewer,
        binary=binary,
        detected=tally[DETECTED],
        broken=binary.broken_cases,
        material_misses=tally[MUST_BLOCK, MISSED],
        must_block=tally[MUST_BLOCK, MISSED] + tally[MUST_BLOCK, DETECTED],
        incorrect_deferrals=tally[INCORRECT_DEFERRAL],
        detected_must_block=tally[MUST_BLOCK, DETECTED],
        justified_deferrals=tally[JUSTIFIED_DEFERRAL],
        detected_may_defer=tally[MAY_DEFER, DETECTED],
        missed_may_defer=tally[MAY_DEFER, MISSED],
        false_blocks=tally[FALSE_BLOCK],
        good=binary.good_cases,
        unadjudicated=tuple(sorted(c for c, label in key.items() if label.outcome == BROKEN and c not in rulings)),
        undetailed=tuple(undetailed),
    )


def compare(
    key: Mapping[str, Label], recorded: Mapping[str, Ruling | None], predictions: Iterable[Mapping]
) -> Comparison:
    rows = list(predictions)
    if any(ruling is not None and not isinstance(ruling, Ruling) for ruling in recorded.values()):
        raise CalibrationError("each ruling must be a Ruling, or None while its defect is unadjudicated")
    rulings = {case_id: ruling for case_id, ruling in recorded.items() if ruling is not None}
    for case_id in rulings.keys() & key.keys():
        if key[case_id].outcome != BROKEN:
            raise CalibrationError(f"{case_id} is verified correct work, so it has no defect to rule on")
    binary = rc.compare(key, rows)
    reviewers = tuple(_score(score, key, rulings, rows) for score in binary.reviewers)
    control_rows = [
        {"reviewer": name, "case": case, "verdict": verdict, "findings": []}
        for name, verdict in rc.CONTROLS.items()
        for case in key
    ]
    controls = tuple(_score(score, key, rulings, control_rows) for score in binary.controls)
    unlabeled = sorted({c for score in reviewers for c in score.binary.unlabeled} | (recorded.keys() - key.keys()))
    winner, reason = _winner(reviewers, controls, unlabeled)
    return Comparison(reviewers, controls, winner, reason)


def _winner(
    reviewers: tuple[DispositionScore, ...], controls: tuple[DispositionScore, ...], unlabeled: list[str]
) -> tuple[str | None, str]:
    incomplete = [score.reviewer for score in reviewers if not score.complete]
    if incomplete:
        return None, f"incomplete cohort: {', '.join(incomplete)}"
    if unlabeled:
        return None, f"unlabeled cases: {', '.join(unlabeled)}"
    unadjudicated = sorted({c for score in reviewers for c in score.unadjudicated})
    if unadjudicated:
        return None, f"unadjudicated defects: {', '.join(unadjudicated)}"
    if len(reviewers) < 2:
        return None, "fewer than two reviewers"
    eligible = sorted((score for score in reviewers if not score.material_failures), key=lambda s: s.rank)
    if not eligible:
        return None, "every reviewer let a material blocker through"
    best = eligible[0]
    if best.rank >= min(control.rank for control in controls):
        return None, "no reviewer beats the always-approve and always-block controls"
    if len(eligible) > 1 and eligible[1].rank == best.rank:
        return None, "tie"
    return best.reviewer, f"no material failures and fewest minor errors ({best.minor_errors})"
