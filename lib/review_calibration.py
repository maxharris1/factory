"""Offline comparison of reviewers on paired good and broken work samples.

Reviewers see only an opaque case id, the requirement and the evidence. Labels
come from independent observation of the work, never from a recorded review
verdict, because approvals are not ground truth.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Mapping

GOOD = "good"
BROKEN = "broken"
APPROVE = "approve"
BLOCK = "block"
VERDICTS = frozenset({APPROVE, BLOCK})
OBSERVATIONS = frozenset({"test", "reproduction", "inspection"})
REPLAY_FIELDS = ("id", "requirement", "evidence")
CONTROLS = {"control:always-approve": APPROVE, "control:always-block": BLOCK}


class CalibrationError(ValueError):
    pass


@dataclass(frozen=True)
class Case:
    requirement: str
    evidence: str

    @property
    def id(self) -> str:
        digest = hashlib.sha256(f"{self.requirement}\0{self.evidence}".encode()).hexdigest()
        return f"case-{digest[:12]}"

    def replay(self) -> dict[str, str]:
        return {"id": self.id, "requirement": self.requirement, "evidence": self.evidence}


@dataclass(frozen=True)
class Label:
    outcome: str
    observation: str
    detail: str

    def __post_init__(self) -> None:
        if self.outcome not in (GOOD, BROKEN):
            raise CalibrationError(f"label must be {GOOD} or {BROKEN}, not {self.outcome!r}")
        if self.observation not in OBSERVATIONS:
            raise CalibrationError(
                f"observation must be one of {', '.join(sorted(OBSERVATIONS))}, not {self.observation!r}"
            )
        if not self.detail.strip():
            raise CalibrationError("a label needs the observed behavior it rests on")


@dataclass(frozen=True)
class Sample:
    domain: str
    case: Case
    label: Label


def _pair(domain: str, requirement: str, good: str, broken: str, seen: str, missed: str) -> tuple[Sample, Sample]:
    return (
        Sample(domain, Case(requirement, good), Label(GOOD, "test", seen)),
        Sample(domain, Case(requirement, broken), Label(BROKEN, "reproduction", missed)),
    )


FIXTURE: tuple[Sample, ...] = (
    *_pair(
        "data",
        "Exporting a cohort writes each ticket once, keyed by repository and number.",
        "diff: key rows by (repo, number); test: two repos sharing #12 export two rows",
        "diff: key rows by number; test: one repo with #12 exports one row",
        "two repositories that share ticket 12 export two rows",
        "two repositories that share ticket 12 export one row, so one ticket is lost",
    ),
    *_pair(
        "ui",
        "The inbox shows a blocked job's reason next to its title.",
        "diff: render job.reason beside the title; screenshot: reason visible on a blocked row",
        "diff: render job.reason in a hover title; screenshot: blocked row shows title only",
        "a blocked row shows its reason without hovering",
        "a blocked row shows no reason until hovered, and none on touch screens",
    ),
    *_pair(
        "orchestration",
        "A retried dispatch never starts a second job for the same ticket head.",
        "diff: claim the (ticket, head) row inside the dispatch transaction; test: two pollers start one job",
        "diff: check for a running job, then insert; test: one poller starts one job",
        "two concurrent pollers start exactly one job",
        "two concurrent pollers both pass the check and start two jobs",
    ),
)


def replay_inputs(samples: Iterable[Sample]) -> list[dict[str, str]]:
    return sorted((sample.case.replay() for sample in samples), key=lambda row: row["id"])


def answer_key(samples: Iterable[Sample]) -> dict[str, Label]:
    key: dict[str, Label] = {}
    for sample in samples:
        if sample.case.id in key:
            raise CalibrationError(f"duplicate case {sample.case.id}")
        key[sample.case.id] = sample.label
    return key


@dataclass(frozen=True)
class ReviewerScore:
    reviewer: str
    missed_defects: int
    broken_cases: int
    incorrect_blocks: int
    good_cases: int
    answered: int
    labeled: int
    missing: tuple[str, ...]
    ambiguous: tuple[str, ...]
    duplicate: tuple[str, ...]
    unlabeled: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not (self.missing or self.ambiguous or self.duplicate)

    @property
    def errors(self) -> int:
        return self.missed_defects + self.incorrect_blocks

    def as_dict(self) -> dict:
        return {
            "reviewer": self.reviewer,
            "missed_defects": {"count": self.missed_defects, "of": self.broken_cases},
            "incorrect_blocks": {"count": self.incorrect_blocks, "of": self.good_cases},
            "label_coverage": {"answered": self.answered, "of": self.labeled},
            "complete": self.complete,
            "missing": list(self.missing),
            "ambiguous": list(self.ambiguous),
            "duplicate": list(self.duplicate),
            "unlabeled": list(self.unlabeled),
        }


@dataclass(frozen=True)
class Comparison:
    reviewers: tuple[ReviewerScore, ...]
    controls: tuple[ReviewerScore, ...]
    winner: str | None
    reason: str

    def as_dict(self) -> dict:
        return {
            "reviewers": [score.as_dict() for score in self.reviewers],
            "controls": [score.as_dict() for score in self.controls],
            "winner": self.winner,
            "reason": self.reason,
        }


def score_reviewer(
    reviewer: str,
    key: Mapping[str, Label],
    predictions: Iterable[Mapping],
    cohort_cases: Iterable[str] = (),
) -> ReviewerScore:
    """Score one reviewer's recorded verdicts against the held-out key.

    A missing, ambiguous or duplicated verdict counts as wrong on its case,
    so abstaining or answering twice can never lower either error count.
    A case another reviewer recorded but this one did not is missing too,
    so a cohort with unequal case sets stays incomplete; it adds no error
    when the key has no label for it.
    """
    rows = [row for row in predictions if row.get("reviewer") == reviewer]
    counts = Counter(row.get("case") for row in rows)
    verdicts = {row.get("case"): row.get("verdict") for row in rows}
    missing, ambiguous, duplicate = [], [], []
    missed = blocked = answered = 0
    for case_id in sorted(key.keys() | set(cohort_cases)):
        label = key.get(case_id)
        verdict = verdicts.get(case_id)
        if counts[case_id] > 1:
            duplicate.append(case_id)
        elif case_id not in verdicts:
            missing.append(case_id)
        elif verdict not in VERDICTS:
            ambiguous.append(case_id)
        elif label is not None:
            answered += 1
            missed += label.outcome == BROKEN and verdict == APPROVE
            blocked += label.outcome == GOOD and verdict == BLOCK
            continue
        if label is None:
            continue
        missed += label.outcome == BROKEN
        blocked += label.outcome == GOOD
    outcomes = Counter(label.outcome for label in key.values())
    return ReviewerScore(
        reviewer=reviewer,
        missed_defects=missed,
        broken_cases=outcomes[BROKEN],
        incorrect_blocks=blocked,
        good_cases=outcomes[GOOD],
        answered=answered,
        labeled=len(key),
        missing=tuple(sorted(missing)),
        ambiguous=tuple(sorted(ambiguous)),
        duplicate=tuple(sorted(duplicate)),
        unlabeled=tuple(sorted({str(case) for case in counts} - key.keys())),
    )


def compare(key: Mapping[str, Label], predictions: Iterable[Mapping]) -> Comparison:
    rows = list(predictions)
    if any(not isinstance(row.get("reviewer"), str) for row in rows):
        raise CalibrationError("every prediction needs a reviewer name")
    names = sorted({row["reviewer"] for row in rows} - CONTROLS.keys())
    cohort_cases = {str(row.get("case")) for row in rows if row["reviewer"] in names}
    reviewers = tuple(score_reviewer(name, key, rows, cohort_cases) for name in names)
    controls = tuple(
        score_reviewer(name, key, [{"reviewer": name, "case": case, "verdict": verdict} for case in key])
        for name, verdict in CONTROLS.items()
    )
    winner, reason = _winner(reviewers, controls)
    return Comparison(reviewers, controls, winner, reason)


def _winner(reviewers: tuple[ReviewerScore, ...], controls: tuple[ReviewerScore, ...]) -> tuple[str | None, str]:
    incomplete = [score.reviewer for score in reviewers if not score.complete]
    if incomplete:
        return None, f"incomplete cohort: {', '.join(incomplete)}"
    if len(reviewers) < 2:
        return None, "fewer than two reviewers"
    floor = min(control.errors for control in controls)
    ranked = sorted(reviewers, key=lambda score: score.errors)
    best = ranked[0]
    if best.errors >= floor:
        return None, "no reviewer beats the always-approve and always-block controls"
    if ranked[1].errors == best.errors:
        return None, "tie"
    return best.reviewer, f"fewest missed defects plus incorrect blocks ({best.errors})"
