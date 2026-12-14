import json
import random

import pytest

from lib import review_calibration as rc
from lib.redact import redact

KEY = rc.answer_key(rc.FIXTURE)
BROKEN_IDS = sorted(case for case, label in KEY.items() if label.outcome == rc.BROKEN)
GOOD_IDS = sorted(case for case, label in KEY.items() if label.outcome == rc.GOOD)


def _verdicts(reviewer: str, verdicts: dict[str, str]) -> list[dict]:
    return [{"reviewer": reviewer, "case": case, "verdict": verdict} for case, verdict in verdicts.items()]


def _perfect(reviewer: str) -> list[dict]:
    return _verdicts(reviewer, {case: rc.BLOCK if case in BROKEN_IDS else rc.APPROVE for case in KEY})


def _one_miss(reviewer: str) -> list[dict]:
    rows = _perfect(reviewer)
    rows[[row["case"] for row in rows].index(BROKEN_IDS[0])]["verdict"] = rc.APPROVE
    return rows


def test_fixture_pairs_good_and_broken_controls_in_each_domain():
    by_domain = {}
    for sample in rc.FIXTURE:
        by_domain.setdefault(sample.domain, []).append(sample)
    assert sorted(by_domain) == ["data", "orchestration", "ui"]
    for samples in by_domain.values():
        assert sorted(s.label.outcome for s in samples) == [rc.BROKEN, rc.GOOD]
        assert len({s.case.requirement for s in samples}) == 1
    for sample in rc.FIXTURE:
        for text in (sample.case.requirement, sample.case.evidence, sample.label.detail):
            assert redact(text) == text


def test_replay_input_holds_only_id_requirement_and_evidence():
    inputs = rc.replay_inputs(rc.FIXTURE)
    assert len(inputs) == len(rc.FIXTURE) == len(KEY)
    held_out = {s.label.outcome for s in rc.FIXTURE} | {s.label.detail for s in rc.FIXTURE}
    for row in inputs:
        assert tuple(row) == rc.REPLAY_FIELDS
        assert row["id"].startswith("case-")
        text = json.dumps(row).lower()
        for word in held_out | {"approve", "verdict", "author", "expected", "reviewer"}:
            assert word.lower() not in text


def test_case_id_is_stable_and_opaque():
    case = rc.FIXTURE[0].case
    assert case.id == rc.Case(case.requirement, case.evidence).id
    assert case.id == "case-" + case.id.removeprefix("case-")
    assert len(case.id) == len("case-") + 12
    assert all(word not in case.id for word in ("good", "broken", "data"))
    assert len({s.case.id for s in rc.FIXTURE}) == len(rc.FIXTURE)


@pytest.mark.parametrize(
    "outcome, observation, detail",
    [("approved", "test", "x"), (rc.BROKEN, "review", "x"), (rc.BROKEN, "approval", "x"), (rc.GOOD, "test", " ")],
)
def test_label_must_rest_on_an_independent_observation(outcome, observation, detail):
    with pytest.raises(rc.CalibrationError):
        rc.Label(outcome, observation, detail)


def test_report_separates_missed_defects_from_incorrect_blocks_with_their_own_denominators():
    report = rc.compare(KEY, _one_miss("a") + _perfect("b")).as_dict()
    a, b = report["reviewers"]
    assert a["reviewer"] == "a"
    assert a["missed_defects"] == {"count": 1, "of": 3}
    assert a["incorrect_blocks"] == {"count": 0, "of": 3}
    assert a["label_coverage"] == {"answered": 6, "of": 6}
    assert b["missed_defects"] == {"count": 0, "of": 3}
    assert report["winner"] == "b"


def test_always_approve_and_always_block_controls_each_fail_one_side():
    controls = {c.reviewer: c for c in rc.compare(KEY, _perfect("a")).controls}
    approve = controls["control:always-approve"]
    block = controls["control:always-block"]
    assert (approve.missed_defects, approve.incorrect_blocks) == (3, 0)
    assert (block.missed_defects, block.incorrect_blocks) == (0, 3)


def test_reviewer_that_does_not_beat_the_controls_cannot_win():
    always = _verdicts("a", dict.fromkeys(KEY, rc.APPROVE)) + _verdicts("b", dict.fromkeys(KEY, rc.BLOCK))
    report = rc.compare(KEY, always)
    assert report.winner is None
    assert "controls" in report.reason


def test_reordering_records_preserves_results():
    rows = _one_miss("a") + _perfect("b") + [{"reviewer": "a", "case": GOOD_IDS[0], "verdict": rc.BLOCK}]
    expected = rc.compare(KEY, rows).as_dict()
    shuffled = list(rows)
    for seed in range(5):
        random.Random(seed).shuffle(shuffled)
        assert rc.compare(KEY, shuffled).as_dict() == expected
    reordered_key = dict(reversed(list(KEY.items())))
    assert rc.compare(reordered_key, rows).as_dict() == expected


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda rows: rows.pop(0) and rows, id="missing"),
        pytest.param(lambda rows: [{**rows[0], "verdict": "comment"}, *rows[1:]], id="ambiguous"),
        pytest.param(lambda rows: [{**rows[0], "verdict": None}, *rows[1:]], id="no-verdict"),
        pytest.param(lambda rows: [*rows, dict(rows[0])], id="duplicate"),
        pytest.param(lambda rows: [*rows, {**rows[0], "verdict": rc.BLOCK}], id="conflicting-duplicate"),
    ],
)
def test_missing_ambiguous_or_duplicate_predictions_count_against_the_reviewer(spoil):
    rows = _verdicts("a", {case: rc.APPROVE for case in KEY})
    rows.sort(key=lambda row: row["case"] not in BROKEN_IDS)
    rows[0]["verdict"] = rc.BLOCK
    baseline = rc.score_reviewer("a", KEY, rows)
    spoiled = rc.score_reviewer("a", KEY, spoil([dict(row) for row in rows]))
    assert spoiled.missed_defects >= baseline.missed_defects
    assert spoiled.incorrect_blocks >= baseline.incorrect_blocks
    assert spoiled.errors > baseline.errors
    assert spoiled.answered < baseline.answered
    assert not spoiled.complete


def test_abstaining_on_every_case_scores_as_all_wrong():
    score = rc.score_reviewer("a", KEY, [])
    assert (score.missed_defects, score.incorrect_blocks, score.answered) == (3, 3, 0)
    assert len(score.missing) == len(KEY)


def test_unmatched_cohort_stays_incomplete_and_cannot_support_a_winner():
    partial = [row for row in _perfect("a") if row["case"] != GOOD_IDS[0]]
    report = rc.compare(KEY, partial + _one_miss("b")).as_dict()
    a = report["reviewers"][0]
    assert a["complete"] is False
    assert a["missing"] == [GOOD_IDS[0]]
    assert a["label_coverage"] == {"answered": 5, "of": 6}
    assert report["winner"] is None
    assert report["reason"] == "incomplete cohort: a"


def test_predictions_on_unknown_cases_are_reported_not_scored():
    rows = _perfect("a") + [{"reviewer": "a", "case": "case-ghost", "verdict": rc.APPROVE}]
    score = rc.score_reviewer("a", KEY, rows)
    assert score.unlabeled == ("case-ghost",)
    assert score.answered == len(KEY)


@pytest.mark.parametrize("extra_on", ["a", "b"])
def test_reviewers_with_different_recorded_cases_cannot_support_a_winner(extra_on):
    ghost = {"reviewer": extra_on, "case": "case-ghost", "verdict": rc.APPROVE}
    rows = _perfect("a") + _one_miss("b") + [ghost]
    report = rc.compare(KEY, rows).as_dict()
    other = {"a": "b", "b": "a"}[extra_on]
    scores = {score["reviewer"]: score for score in report["reviewers"]}
    assert scores[other]["complete"] is False
    assert scores[other]["missing"] == ["case-ghost"]
    assert scores[extra_on]["unlabeled"] == ["case-ghost"]
    assert scores["a"]["missed_defects"] == {"count": 0, "of": 3}
    assert scores["b"]["missed_defects"] == {"count": 1, "of": 3}
    assert scores[other]["label_coverage"] == {"answered": 6, "of": 6}
    assert report["winner"] is None
    assert report["reason"] == f"incomplete cohort: {other}"


def test_fixture_case_outside_a_smaller_answer_key_still_needs_a_matched_cohort():
    dropped = GOOD_IDS[0]
    key = {case: label for case, label in KEY.items() if case != dropped}
    b = [row for row in _one_miss("b") if row["case"] != dropped]
    report = rc.compare(key, _perfect("a") + b)
    assert report.winner is None
    assert report.reason == "incomplete cohort: b"
    both = rc.compare(key, _perfect("a") + _one_miss("b"))
    assert both.winner == "a"
    assert both.reviewers[0].unlabeled == (dropped,)


def test_controls_and_unnamed_reviewers_are_not_entrants():
    rows = _perfect("control:always-block") + _one_miss("a") + _perfect("b")
    report = rc.compare(KEY, rows)
    assert [s.reviewer for s in report.reviewers] == ["a", "b"]
    with pytest.raises(rc.CalibrationError):
        rc.compare(KEY, [{"case": GOOD_IDS[0], "verdict": rc.APPROVE}])


def test_single_reviewer_or_tie_has_no_winner():
    assert rc.compare(KEY, _perfect("a")).winner is None
    assert rc.compare(KEY, _perfect("a") + _perfect("b")).reason == "tie"


def test_answer_key_rejects_duplicate_cases():
    with pytest.raises(rc.CalibrationError):
        rc.answer_key(rc.FIXTURE + rc.FIXTURE[:1])
