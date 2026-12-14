import pytest

from lib import eval_quality

REPO = "acme/app"

COHORT = {
    "cutoff": "2026-12-01T00:00:00Z",
    "maturity_seconds": 7 * 86400,
    "records": [
        {"id": f"{REPO}#1", "source": "revert", "expected": "reversion"},
        {"id": f"{REPO}#2", "source": "main-fix", "expected": "verified-regression"},
        {"id": f"{REPO}#3", "source": "regression-fix", "expected": "verified-regression"},
        {"id": f"{REPO}#4", "source": "immature", "expected": "unadjudicated"},
        {"id": f"{REPO}#5", "source": "undated", "expected": "unadjudicated"},
        {"id": f"{REPO}#6", "source": "clean-shipped", "expected": None},
        {"id": f"{REPO}#7", "source": "overruled-false-positive", "expected": None},
    ],
}


def _finding(ticket: str, path: str, summary: str, outcome: str, **extra: object) -> dict:
    return {"repo": REPO, "ticket": ticket, "path": path, "rule": "correctness", "summary": summary,
            "outcome": outcome, **extra}


FINDINGS = [
    (_finding("10", "lib/a.py", "Off-by-one in loop at line 42", "fixed"), "genuine-defect"),
    (_finding("11", "lib/b.py", "Missing test for the retry path", "overruled", adjudication="coverage"),
     "coverage-dispute"),
    (_finding("12", "lib/c.py", "Lock is never released", "overruled", adjudication="false-positive"),
     "confirmed-false-positive"),
    (_finding("13", "lib/d.py", "Token may leak into logs", "overruled"), "unadjudicated"),
    (_finding("14", "lib/e.py", "Cache key ignores head", "open"), "unadjudicated"),
]

EVENTS = [
    {"actor": "human", "kind": "decision", "repo": REPO, "ticket": "11", "subject": "overrule finding"},
    {"actor": "human", "kind": "decision", "repo": REPO, "ticket": "11", "subject": "overrule finding"},
    {"actor": "human", "kind": "answer", "repo": REPO, "ticket": "12", "subject": "scope question"},
    {"actor": "bot", "kind": "answer", "repo": REPO, "ticket": "12", "subject": "scope question"},
    {"actor": "bot", "kind": "decision", "repo": REPO, "ticket": "13", "subject": "another round"},
    {"actor": "bot", "kind": "wake", "repo": REPO, "ticket": "13", "subject": "qa-failed"},
    {"actor": "bot", "kind": "wake", "repo": REPO, "ticket": "13", "subject": "qa-failed"},
    {"actor": "bot", "kind": "wake", "repo": REPO, "ticket": "13", "subject": "qa-failed"},
    {"actor": "bot", "kind": "wake", "repo": REPO, "ticket": "14", "subject": "ci-failed"},
]


def test_labelled_fixture_separates_each_kind_of_evidence():
    escapes = {record["id"]: eval_quality.escape_label(record) for record in COHORT["records"]}
    findings = {finding["ticket"]: eval_quality.finding_label(finding) for finding, _ in FINDINGS}

    assert escapes == {record["id"]: record["expected"] for record in COHORT["records"]}
    assert findings == {finding["ticket"]: expected for finding, expected in FINDINGS}
    assert set(escapes.values()) | set(findings.values()) == {*eval_quality.LABELS, None}


def test_overrule_without_adjudication_is_not_a_false_positive():
    assert eval_quality.finding_label(_finding("1", "x.py", "s", "overruled")) == "unadjudicated"


def test_repeat_finding_keeps_identity_across_rounds_and_takes_latest_outcome():
    first = _finding("10", "lib/a.py", "Off-by-one in loop at line 42 on abc1234", "open", round=1)
    again = _finding("10", "lib/a.py", "off-by-one in  loop at line 57 on def5678", "fixed", round=2)
    other = _finding("10", "lib/a.py", "Lock is never released", "open", round=1)

    quality = eval_quality.build({}, [again, first, other], [])

    assert eval_quality.finding_id(first) == eval_quality.finding_id(again) != eval_quality.finding_id(other)
    assert quality.findings[eval_quality.finding_id(first)] == "genuine-defect"
    assert quality.occurrences == {eval_quality.finding_id(first): 2, eval_quality.finding_id(other): 1}


def test_overhead_counts_distinct_human_decisions_apart_from_bot_answers_and_repeat_wakes():
    assert eval_quality.overhead(EVENTS) == eval_quality.Overhead(
        human_decisions=2, bot_answers=2, wakes=4, repeated_wakes=2
    )


def test_rates_carry_adjudicated_denominator_and_maturity_window():
    quality = eval_quality.build(COHORT, [finding for finding, _ in FINDINGS], EVENTS)
    rates = {rate.name: rate for rate in quality.rates}

    assert rates["escape rate"] == eval_quality.Rate("escape rate", 3, 5, 2, "estimated")
    assert rates["false-positive rate"] == eval_quality.Rate("false-positive rate", 1, 3, 2, "estimated")
    assert eval_quality.render(quality).splitlines() == [
        "Escaped defects",
        "  verified-regression: 2",
        "  reversion: 1",
        "  unadjudicated: 2",
        "Review findings",
        "  genuine-defect: 1",
        "  coverage-dispute: 1",
        "  confirmed-false-positive: 1",
        "  unadjudicated: 2",
        "  distinct: 5, repeats: 0",
        "Rates",
        "  escape rate: 60.0% (3/5 adjudicated, 2 unadjudicated; maturity 7d, cutoff 2026-12-01T00:00:00Z)"
        " [estimated]",
        "  genuine-defect rate: 33.3% (1/3 adjudicated, 2 unadjudicated; maturity 7d, cutoff 2026-12-01T00:00:00Z)"
        " [estimated]",
        "  false-positive rate: 33.3% (1/3 adjudicated, 2 unadjudicated; maturity 7d, cutoff 2026-12-01T00:00:00Z)"
        " [estimated]",
        "  coverage-dispute rate: 33.3% (1/3 adjudicated, 2 unadjudicated; maturity 7d, cutoff 2026-12-01T00:00:00Z)"
        " [estimated]",
        "Operator overhead",
        "  human decisions: 2",
        "  bot answers: 2",
        "  wakes: 4 (2 repeated)",
    ]


def test_rate_status_is_measured_or_unavailable_by_what_was_adjudicated():
    clean = {"records": [{"id": "a#1", "source": "clean-shipped"}]}
    quality = eval_quality.build(clean, [_finding("1", "x.py", "s", "open")], [])
    rates = {rate.name: rate for rate in quality.rates}

    assert rates["escape rate"].status == "measured"
    assert rates["escape rate"].value == 0
    assert rates["false-positive rate"].status == "unavailable"
    assert rates["false-positive rate"].value is None
    assert "  false-positive rate: - (0/0 adjudicated, 1 unadjudicated;" in eval_quality.render(quality)


@pytest.mark.parametrize(
    "bad",
    [
        lambda: eval_quality.escape_label({"source": "nope"}),
        lambda: eval_quality.finding_label(_finding("1", "x.py", "s", "dismissed")),
        lambda: eval_quality.finding_label(_finding("1", "x.py", "s", "overruled", adjudication="maybe")),
        lambda: eval_quality.overhead([{"actor": "alien", "kind": "wake", "repo": REPO, "ticket": "1", "subject": ""}]),
    ],
)
def test_unknown_values_are_refused(bad):
    with pytest.raises(eval_quality.EvalQualityError):
        bad()


def _http(finding_id: str, round_: int, summary: str, outcome: str, **extra: object) -> dict:
    return {"repo": "org/p", "ticket": "24", "path": "http.py", "rule": "retry", "id": finding_id,
            "round": round_, "summary": summary, "outcome": outcome, **extra}


def test_each_distinct_finding_counts_once_across_rounds_whatever_its_wording():
    first = _http("f-1", 1, "Retries HTTP 400", "fixed")
    other = _http("f-2", 1, "Retries HTTP 429", "overruled", adjudication="false-positive")
    reworded = _http("f-1", 2, "Still retries HTTP 400", "fixed")

    for rows in ([first, other], [other, first]):
        quality = eval_quality.build({}, rows, [])
        rates = {rate.name: rate for rate in quality.rates}
        assert len(quality.findings) == 2
        assert rates["false-positive rate"] == eval_quality.Rate("false-positive rate", 1, 2, 0, "measured")
    quality = eval_quality.build({}, [first, reworded], [])
    assert quality.occurrences == {eval_quality.finding_id(first): 2}
    assert "  distinct: 1, repeats: 1" in eval_quality.render(quality)


def test_findings_without_an_id_keep_numbers_that_tell_them_apart():
    first = {key: value for key, value in _http("", 1, "Retries HTTP 400 at http.py:12", "fixed").items() if key != "id"}
    moved = dict(first, summary="Retries HTTP 400 at http.py:30")
    other = dict(first, summary="Retries HTTP 429 at http.py:12")

    assert eval_quality.finding_id(first) == eval_quality.finding_id(moved) != eval_quality.finding_id(other)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("at line 12", "at line 30"),
        ("at lines 12-14", "at lines 30-33"),
        ("at http.py:12", "at http.py:30"),
        ("at lib/http.py:12-14", "at lib/http.py:30-31"),
        ("at https://github.com/org/p/blob/main/http.py#L12", "at https://github.com/org/p/blob/main/http.py#L30"),
        ("at https://github.com/org/p/blob/main/http.py#L12-L14", "at https://github.com/org/p/blob/main/http.py#L30-L31"),
    ],
)
def test_a_finding_without_an_id_keeps_identity_when_its_line_reference_moves(before, after):
    first = {key: value for key, value in _http("", 1, f"Retries HTTP 400 {before}", "open").items() if key != "id"}
    moved = dict(first, round=2, summary=f"Retries HTTP 400 {after}", outcome="fixed")

    quality = eval_quality.build({}, [first, moved], [])

    assert quality.occurrences == {eval_quality.finding_id(first): 2}
    assert quality.findings == {eval_quality.finding_id(first): "genuine-defect"}


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("Cannot bind localhost:8080", "Cannot bind localhost:8443"),
        ("Cannot reach http://example.com:8080", "Cannot reach http://example.com:8443"),
        ("Cannot reach example.com:8080", "Cannot reach example.com:8443"),
        ("Cannot reach https://api.example.com:8080", "Cannot reach https://api.example.com:8443"),
        ("Cannot reach 127.0.0.1:8080", "Cannot reach 127.0.0.1:8443"),
    ],
)
def test_findings_without_an_id_that_differ_only_by_a_port_stay_distinct(one, two):
    fixed = {key: value for key, value in _http("", 1, one, "fixed").items() if key != "id"}
    wrong = dict(fixed, summary=two, outcome="overruled", adjudication="false-positive")

    for rows in ([fixed, wrong], [wrong, fixed]):
        rates = {rate.name: rate for rate in eval_quality.build({}, rows, []).rates}
        assert rates["false-positive rate"] == eval_quality.Rate("false-positive rate", 1, 2, 0, "measured")


def _absolute(summary: str, round_: int, outcome: str, **extra: object) -> dict:
    return {"repo": "org/p", "ticket": "24", "path": "lib/http.py", "rule": "retry", "round": round_,
            "summary": summary, "outcome": outcome, **extra}


def test_a_finding_without_an_id_keeps_identity_when_its_absolute_line_reference_moves():
    opened = _absolute("Retries HTTP 400 at /workspace/lib/http.py:12", 1, "open")
    fixed = _absolute("Retries HTTP 400 at /workspace/lib/http.py:30", 2, "fixed")

    for rows in ([opened, fixed], [fixed, opened]):
        quality = eval_quality.build({}, rows, [])
        assert quality.occurrences == {eval_quality.finding_id(opened): 2}
        assert quality.findings == {eval_quality.finding_id(opened): "genuine-defect"}


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("Retries HTTP 400 at /workspace/lib/http.py:12", "Retries HTTP 429 at /workspace/lib/http.py:12"),
        ("Retries HTTP 400 at /workspace/lib/other.py:12", "Retries HTTP 400 at /workspace/lib/other.py:30"),
        ("Cannot reach http://example.com/lib/http.py:8080", "Cannot reach http://example.com/lib/http.py:8443"),
    ],
)
def test_absolute_findings_that_differ_by_code_port_or_unrelated_file_stay_distinct(one, two):
    fixed = _absolute(one, 1, "fixed")
    wrong = _absolute(two, 1, "overruled", adjudication="false-positive")

    for rows in ([fixed, wrong], [wrong, fixed]):
        rates = {rate.name: rate for rate in eval_quality.build({}, rows, []).rates}
        assert rates["false-positive rate"] == eval_quality.Rate("false-positive rate", 1, 2, 0, "measured")
