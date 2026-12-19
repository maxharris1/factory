from __future__ import annotations

import dataclasses
import random

import pytest

from lib.eval_matched_reviews import ArmReview, MatchedCase, MatchError, Work, pin


def _work(case_id: str) -> Work:
    return Work(
        project="proj-zeta",
        parent=f"parent-{case_id}",
        intent=f"intent-{case_id}",
        base=f"base-{case_id}",
        head=f"head-{case_id}",
    )


def _fixture() -> tuple[list[MatchedCase], list[ArmReview]]:
    cases = [
        MatchedCase(case_id=case_id, work=_work(case_id), writer="Writer-Q", evidence=f"evidence-{case_id}")
        for case_id in ("case-a", "case-b")
    ]
    reviews = [
        ArmReview(
            case_id=case.case_id,
            arm=arm,
            reviewer=reviewer,
            work=case.work,
            verdict="APPROVE" if arm == "arm-1" else "REQUEST_CHANGES",
            findings=() if arm == "arm-1" else (f"finding-{case.case_id}",),
            rounds=1 if arm == "arm-1" else 2,
            merged=True,
            served_model=f"model-{arm}",
        )
        for case in cases
        for arm, reviewer in (("arm-1", "reviewer-x"), ("arm-2", "reviewer-y"))
    ]
    return cases, reviews


def _replace_review(reviews: list[ArmReview], index: int, **changes: object) -> list[ArmReview]:
    return [dataclasses.replace(r, **changes) if i == index else r for i, r in enumerate(reviews)]


def test_pin_rejects_writer_overlap_calibration_reuse_and_changed_input() -> None:
    cases, reviews = _fixture()

    manifest = pin(cases, reviews, calibration_ids={"calib-case", "calib-parent"})
    shuffled_cases, shuffled_reviews = cases[::-1], reviews[:]
    random.Random(7).shuffle(shuffled_reviews)
    again = pin(shuffled_cases, shuffled_reviews, calibration_ids={"calib-parent", "calib-case"})
    assert again == manifest
    assert len(manifest.digest) == 64
    assert b"finding-case-b" in manifest.payload and b"model-arm-2" in manifest.payload

    def rejects(
        match: str, cases_: list[MatchedCase], reviews_: list[ArmReview], calibration: frozenset[str] = frozenset()
    ) -> None:
        with pytest.raises(MatchError, match=match):
            pin(cases_, reviews_, calibration_ids=calibration)

    rejects("case-a: reviewer is the writer", cases, _replace_review(reviews, 0, reviewer="writer-q "))
    rejects("case-a: reviewer in two arms", cases, _replace_review(reviews, 1, reviewer="Reviewer-X"))

    rejects("case-b: reused calibration", cases, reviews, frozenset({"case-b"}))
    rejects("case-a: reused calibration", cases, reviews, frozenset({"parent-case-a"}))

    for field in ("project", "parent", "intent", "base", "head"):
        changed = dataclasses.replace(reviews[3].work, **{field: "changed"})
        rejects("case-b: changed input", cases, _replace_review(reviews, 3, work=changed))

    rejects("case-z: unknown case", cases, [*reviews, dataclasses.replace(reviews[0], case_id="case-z")])
    rejects("case-a: duplicate arm", cases, [*reviews, dataclasses.replace(reviews[0], reviewer="reviewer-w")])
    rejects("case-a: duplicate case", [*cases, cases[0]], reviews)
    rejects("case-b: fewer than two arms", cases, reviews[:3])
    rejects("case-b: fewer than two arms", cases, reviews[:2])
