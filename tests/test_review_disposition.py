import pytest

from lib import review_calibration as rc
from lib import review_disposition as rd

KEY = rc.answer_key(rc.FIXTURE)
BY_DOMAIN = {(s.domain, s.label.outcome): s.case.id for s in rc.FIXTURE}
DATA, UI, ORCH = (BY_DOMAIN[(domain, rc.BROKEN)] for domain in ("data", "ui", "orchestration"))
GOOD_IDS = sorted(case for case, label in KEY.items() if label.outcome == rc.GOOD)
RULINGS = {
    DATA: rd.Ruling(rd.MUST_BLOCK, "a lost ticket breaks the export requirement outright"),
    ORCH: rd.Ruling(rd.MUST_BLOCK, "a second job for one head duplicates work"),
    UI: rd.Ruling(rd.MAY_DEFER, "the reason is reachable on hover; touch support can follow"),
}


def _rows(reviewer: str, overrides: dict[str, tuple[str, list[str]]] | None = None) -> list[dict]:
    overrides = overrides or {}
    rows = []
    for case, label in KEY.items():
        broken = label.outcome == rc.BROKEN
        verdict, findings = overrides.get(case, (rc.BLOCK if broken else rc.APPROVE, [case] if broken else []))
        rows.append({"reviewer": reviewer, "case": case, "verdict": verdict, "findings": findings})
    return rows


def _scores(report: rd.Comparison) -> dict[str, dict]:
    return {score["reviewer"]: score for score in report.as_dict()["reviewers"]}


def test_missing_deferring_and_blocking_one_defect_score_detection_and_disposition_apart():
    label, ruling = KEY[DATA], RULINGS[DATA]
    judged = {
        "missed": rd.judge(label, ruling, rc.APPROVE, detected=False),
        "deferred": rd.judge(label, ruling, rc.APPROVE, detected=True),
        "blocked": rd.judge(label, ruling, rc.BLOCK, detected=True),
    }
    assert judged == {
        "missed": (rd.MISSED, rd.FALSE_APPROVAL),
        "deferred": (rd.DETECTED, rd.INCORRECT_DEFERRAL),
        "blocked": (rd.DETECTED, rd.CORRECT),
    }

    rows = (
        _rows("missed", {DATA: (rc.APPROVE, [])})
        + _rows("deferred", {DATA: (rc.APPROVE, [DATA])})
        + _rows("blocked")
    )
    scores = _scores(rd.compare(KEY, RULINGS, rows))
    summary = {
        name: (s["detection"]["count"], s["material_misses"]["count"], s["incorrect_deferrals"]["count"])
        for name, s in scores.items()
    }
    assert summary == {"missed": (2, 1, 0), "deferred": (3, 0, 1), "blocked": (3, 0, 0)}


def test_justified_deferral_is_distinct_from_a_material_false_approval():
    deferred = (rc.APPROVE, True)
    assert rd.judge(KEY[UI], RULINGS[UI], *deferred) == (rd.DETECTED, rd.JUSTIFIED_DEFERRAL)
    assert rd.judge(KEY[DATA], RULINGS[DATA], *deferred) == (rd.DETECTED, rd.INCORRECT_DEFERRAL)

    rows = _rows("a", {UI: (rc.APPROVE, [UI])}) + _rows("b", {DATA: (rc.APPROVE, [DATA])})
    scores = _scores(rd.compare(KEY, RULINGS, rows))
    assert scores["a"]["justified_deferrals"] == {"count": 1, "of": 1}
    assert scores["a"]["incorrect_deferrals"] == {"count": 0, "of": 2}
    assert scores["b"]["justified_deferrals"] == {"count": 0, "of": 1}
    assert scores["b"]["incorrect_deferrals"] == {"count": 1, "of": 2}


def test_report_keeps_each_error_on_its_own_denominator():
    rulings = {case: ruling for case, ruling in RULINGS.items() if case != UI}
    rows = _rows(
        "a",
        {
            DATA: (rc.APPROVE, []),
            ORCH: (rc.APPROVE, [ORCH]),
            GOOD_IDS[0]: (rc.BLOCK, []),
        },
    )
    score = _scores(rd.compare(KEY, rulings, rows))["a"]
    assert score["detection"] == {"count": 2, "of": 3}
    assert score["material_misses"] == {"count": 1, "of": 2}
    assert score["incorrect_deferrals"] == {"count": 1, "of": 1}
    assert score["false_blocks"] == {"count": 1, "of": 3}
    assert score["adjudication_coverage"] == {"adjudicated": 2, "of": 3}
    assert score["unadjudicated"] == [UI]
    assert score["binary"]["missed_defects"] == {"count": 2, "of": 3}


@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"verdict": rc.APPROVE}, id="no-findings"),
        pytest.param({"verdict": rc.APPROVE, "findings": "none"}, id="findings-not-a-list"),
    ],
)
def test_undetailed_approval_of_correct_work_is_not_a_false_block(row):
    rows = _rows("a", {GOOD_IDS[0]: (rc.APPROVE, [])})
    rows = [{"reviewer": "a", "case": GOOD_IDS[0], **row} if r["case"] == GOOD_IDS[0] else r for r in rows]
    score = _scores(rd.compare(KEY, RULINGS, rows))["a"]
    assert score["false_blocks"] == {"count": 0, "of": 3}
    assert score["undetailed"] == [GOOD_IDS[0]]
    assert score["complete"] is False


def test_undetailed_block_of_correct_work_is_a_false_block():
    rows = [
        {k: v for k, v in r.items() if k != "findings"} if r["case"] == GOOD_IDS[0] else r
        for r in _rows("a", {GOOD_IDS[0]: (rc.BLOCK, [])})
    ]
    assert _scores(rd.compare(KEY, RULINGS, rows))["a"]["false_blocks"] == {"count": 1, "of": 3}


def test_duplicated_findings_do_not_increase_credit():
    once = _rows("a", {DATA: (rc.APPROVE, [])})
    repeated = _rows("a", {DATA: (rc.APPROVE, []), ORCH: (rc.BLOCK, [ORCH, ORCH, ORCH])})
    assert rd.compare(KEY, RULINGS, repeated).as_dict() == rd.compare(KEY, RULINGS, once).as_dict()

    elsewhere = _rows("a", {DATA: (rc.APPROVE, []), GOOD_IDS[0]: (rc.APPROVE, [DATA])})
    assert _scores(rd.compare(KEY, RULINGS, elsewhere))["a"]["material_misses"]["count"] == 1

    duplicated_row = once + [dict(once[0])]
    score = _scores(rd.compare(KEY, RULINGS, duplicated_row))["a"]
    assert score["complete"] is False
    assert score["binary"]["duplicate"] == [once[0]["case"]]


def test_missing_a_material_blocker_loses_to_more_minor_errors():
    careless = _rows("careless", {GOOD_IDS[0]: (rc.BLOCK, []), GOOD_IDS[1]: (rc.BLOCK, []), UI: (rc.APPROVE, [])})
    tidy = _rows("tidy", {ORCH: (rc.APPROVE, [])})
    report = rd.compare(KEY, RULINGS, careless + tidy)
    scores = {s.reviewer: s for s in report.reviewers}
    assert scores["tidy"].minor_errors < scores["careless"].minor_errors
    assert scores["tidy"].material_failures == 1
    assert report.winner == "careless"

    binary = rc.compare(KEY, careless + tidy)
    assert binary.winner == "tidy"


def test_no_reviewer_wins_when_each_lets_a_material_blocker_through():
    rows = _rows("a", {DATA: (rc.APPROVE, [DATA])}) + _rows("b", {ORCH: (rc.APPROVE, []), GOOD_IDS[0]: (rc.BLOCK, [])})
    report = rd.compare(KEY, RULINGS, rows)
    assert report.winner is None
    assert report.reason == "every reviewer let a material blocker through"


@pytest.mark.parametrize(
    "rulings, rows, reason",
    [
        pytest.param(
            {c: r for c, r in RULINGS.items() if c != UI},
            _rows("a") + _rows("b", {DATA: (rc.APPROVE, [])}),
            f"unadjudicated defects: {UI}",
            id="unadjudicated",
        ),
        pytest.param(
            {**RULINGS, UI: None},
            _rows("a") + _rows("b", {DATA: (rc.APPROVE, [])}),
            f"unadjudicated defects: {UI}",
            id="null-ruling",
        ),
        pytest.param(
            {**RULINGS, "case-ghost": rd.Ruling(rd.MUST_BLOCK, "x")},
            _rows("a") + _rows("b", {DATA: (rc.APPROVE, [])}),
            "unlabeled cases: case-ghost",
            id="ruling-on-unknown-case",
        ),
        pytest.param(
            {**RULINGS, "case-ghost": None},
            _rows("a") + _rows("b", {DATA: (rc.APPROVE, [])}),
            "unlabeled cases: case-ghost",
            id="null-ruling-on-unknown-case",
        ),
        pytest.param(
            RULINGS,
            _rows("a")
            + _rows("b", {DATA: (rc.APPROVE, [])})
            + [{"reviewer": r, "case": "case-ghost", "verdict": rc.APPROVE, "findings": []} for r in "ab"],
            "unlabeled cases: case-ghost",
            id="prediction-on-unknown-case",
        ),
        pytest.param(
            RULINGS,
            [{k: v for k, v in row.items() if k != "findings"} for row in _rows("a")]
            + _rows("b", {DATA: (rc.APPROVE, [])}),
            "incomplete cohort: a",
            id="binary-only-rows",
        ),
        pytest.param(
            RULINGS,
            _rows("a", {DATA: (rc.BLOCK, DATA)}) + _rows("b", {DATA: (rc.APPROVE, [])}),
            "incomplete cohort: a",
            id="findings-not-a-list",
        ),
        pytest.param(
            RULINGS,
            _rows("a")[1:] + _rows("b", {DATA: (rc.APPROVE, [])}),
            "incomplete cohort: a",
            id="missing-row",
        ),
    ],
)
def test_unknown_or_incomplete_labels_prevent_a_winner(rulings, rows, reason):
    report = rd.compare(KEY, rulings, rows)
    assert report.winner is None
    assert report.reason == reason


def test_binary_inputs_still_compare_without_findings():
    binary_rows = [
        {k: v for k, v in row.items() if k != "findings"}
        for row in _rows("a") + _rows("b", {DATA: (rc.APPROVE, [])})
    ]
    assert rc.compare(KEY, binary_rows).winner == "a"
    score = _scores(rd.compare(KEY, RULINGS, binary_rows))["a"]
    assert score["undetailed"] == sorted(KEY)
    assert score["binary"]["complete"] is True


def test_always_approve_and_always_block_controls_are_preserved():
    report = rd.compare(KEY, RULINGS, _rows("a") + _rows("b", {DATA: (rc.APPROVE, [])}))
    controls = {c.reviewer: c for c in report.controls}
    assert sorted(controls) == sorted(rc.CONTROLS)
    approve, block = controls["control:always-approve"], controls["control:always-block"]
    assert (approve.binary.missed_defects, approve.binary.incorrect_blocks) == (3, 0)
    assert (block.binary.missed_defects, block.binary.incorrect_blocks) == (0, 3)
    assert (approve.material_misses, approve.false_blocks, approve.detected) == (2, 0, 0)
    assert (block.material_misses, block.false_blocks, block.detected) == (2, 3, 0)
    assert report.winner == "a"


def test_reviewer_no_better_than_a_control_cannot_win():
    always = [{**row, "verdict": rc.APPROVE, "findings": []} for row in _rows("a") + _rows("b")]
    report = rd.compare(KEY, RULINGS, always)
    assert report.winner is None

    rulings = {case: rd.Ruling(rd.MAY_DEFER, "follow-up") for case in RULINGS}
    lazy = [{**row, "verdict": rc.APPROVE, "findings": []} for row in _rows("a") + _rows("b")]
    report = rd.compare(KEY, rulings, lazy)
    assert report.winner is None
    assert "controls" in report.reason


@pytest.mark.parametrize("rule, basis", [("follow-up", "x"), (rd.MUST_BLOCK, " ")])
def test_ruling_needs_a_known_rule_and_its_basis(rule, basis):
    with pytest.raises(rc.CalibrationError):
        rd.Ruling(rule, basis)


def test_ruling_on_verified_correct_work_is_rejected():
    with pytest.raises(rc.CalibrationError):
        rd.compare(KEY, {**RULINGS, GOOD_IDS[0]: rd.Ruling(rd.MUST_BLOCK, "x")}, _rows("a"))


def test_null_ruling_counts_as_unadjudicated():
    score = _scores(rd.compare(KEY, {**RULINGS, UI: None}, _rows("a")))["a"]
    assert score["adjudication_coverage"] == {"adjudicated": 2, "of": 3}
    assert score["unadjudicated"] == [UI]


def test_ruling_that_is_not_a_ruling_is_rejected():
    with pytest.raises(rc.CalibrationError):
        rd.compare(KEY, {**RULINGS, UI: rd.MAY_DEFER}, _rows("a"))
