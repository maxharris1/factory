from dataclasses import replace

import pytest

from lib import eval_qa_attribution as calibration
from lib.qa_attribution import Attribution, Check, LaneChecks, attribute_failure
from lib.qa_audit import AskedScenario, RunIdentity, audit

HEAD = "a" * 40
BASE = "b" * 40
MOVED = "c" * 40
TRACE = "private browser trace /tmp/cart.png"
DEFECT = Attribution("product-defect", "builder", TRACE)
SETUP = attribute_failure(LaneChecks(boot=Check(False, TRACE)))


def _run(run_id, result, prediction):
    identity = RunIdentity("shop/cart", run_id, HEAD, BASE, HEAD)
    return calibration.ClassifiedRun(identity, "codex", result, {"checkout": prediction}, "clean")


def _ruling(run, result, cause):
    return calibration.OperatorRuling(run.identity, "operator-1", result, {"checkout": cause})


def test_operator_verdicts_score_runs_once_and_causes_per_scenario():
    escaped = _run("escaped", "PASS", "verified")
    passing = _run("passing", "PASS", "verified")
    noise = _run("noise", "FAIL", DEFECT)
    failed = replace(_run("failed", "FAIL", DEFECT), scenarios={"checkout": DEFECT, "refund": DEFECT})
    blocked = _run("blocked", "BLOCKED", SETUP)
    unrated = _run("unrated", "FAIL", DEFECT)
    rulings = [
        _ruling(escaped, "FAIL", "product-defect"),
        _ruling(passing, "PASS", "verified"),
        _ruling(noise, "PASS", "verified"),
        calibration.OperatorRuling(
            failed.identity, "operator-1", "FAIL", {"checkout": "pre-existing", "refund": "product-defect"},
        ),
        _ruling(blocked, None, "fixture-unavailable"),
    ]

    report = calibration.build([escaped, passing, noise, failed, blocked, unrated], rulings)

    refund = calibration.build([failed], rulings, scenario="refund")
    assert refund.confusion == {("product-defect", "product-defect"): 1}
    assert refund.false_failures == (0, 1)
    assert report.false_passes == (1, 2)
    assert report.false_failures == (1, 2)
    assert report.unlabelled_runs == (2, 6)
    assert report.unlabelled_scenarios == (1, 7)
    assert report.confusion == {
        ("product-defect", "verified"): 1,
        ("verified", "verified"): 1,
        ("verified", "product-defect"): 1,
        ("pre-existing", "product-defect"): 1,
        ("product-defect", "product-defect"): 1,
        ("fixture-unavailable", "setup-failure"): 1,
    }
    assert calibration.render(report).splitlines() == [
        "False passes 1/2 ruled passes",
        "False failures 1/2 ruled failures",
        "Unlabelled runs 2/6",
        "Unlabelled scenarios 1/7",
        "Operator | QA | count / operator total",
        "fixture-unavailable | setup-failure | 1/1",
        "pre-existing | product-defect | 1/1",
        "product-defect | product-defect | 1/2",
        "product-defect | verified | 1/2",
        "verified | product-defect | 1/2",
        "verified | verified | 1/2",
    ]


def test_no_classifier_label_or_absent_observation_can_supply_a_negative():
    failed = _run("failed", "FAIL", DEFECT)
    missing = _run("missing", None, None)
    unknown = _run("unknown", "PARTIAL", attribute_failure(LaneChecks()))
    gaps = audit([], [AskedScenario("checkout", TRACE, TRACE)], start_commit=HEAD, current_head=HEAD)
    incomplete = replace(_run("incomplete", "PASS", "verified"), audit=gaps)
    report = calibration.build(
        [failed, missing, unknown, incomplete],
        [
            _ruling(missing, "FAIL", "product-defect"),
            _ruling(unknown, "FAIL", "product-defect"),
            _ruling(incomplete, "FAIL", "product-defect"),
        ],
    )

    assert report.false_passes == report.false_failures == (0, 0)
    assert report.unlabelled_runs == (1, 4)
    assert report.unlabelled_scenarios == (1, 4)
    assert report.confusion == {("product-defect", "missing"): 2, ("product-defect", "unknown"): 1}
    assert TRACE not in repr(report) + calibration.render(report)


def test_replays_and_moved_heads_keep_links_without_inheriting_rulings():
    old = _run("old", "PASS", "verified")
    moved = replace(
        old, identity=replace(old.identity, current_head=MOVED),
        audit=audit([], [], start_commit=HEAD, current_head=MOVED),
    )
    new = _run("new", "FAIL", DEFECT)
    new = replace(new, identity=replace(new.identity, head=MOVED, current_head=MOVED))
    stale_label = replace(_ruling(old, "PASS", "verified"), identity=replace(old.identity, run_id="new"))
    runs = [old, moved, new, new]
    rulings = [_ruling(old, "PASS", "verified"), stale_label]

    report = calibration.build(runs, rulings)

    assert report == calibration.build(reversed(runs), reversed(rulings))
    assert report.unlabelled_runs == (1, 1)
    assert report.confusion == {}
    assert report.links == (
        calibration.RunLink("shop/cart", "new", MOVED, 2, ()),
        calibration.RunLink("shop/cart", "old", HEAD, 2, (MOVED,)),
    )


def test_filters_separate_runners_projects_and_scenarios_without_traces():
    first = _run("one", "FAIL", DEFECT)
    other = replace(first, identity=replace(first.identity, repo="shop/other"))
    second = replace(_run("two", "PASS", "verified"), runner="cursor")
    third = replace(_run("three", "BLOCKED", SETUP), scenarios={"refund": SETUP})
    runs = [first, other, second, third, first]
    label = _ruling(first, "PASS", "verified")
    rulings = [label, label, _ruling(second, "PASS", "verified")]

    assert calibration.build(runs, rulings, runner="cursor").false_passes == (0, 1)
    assert calibration.build(runs, rulings, project="shop/other").unlabelled_runs == (1, 1)
    assert calibration.build(runs, rulings, scenario="refund").unlabelled_runs == (1, 1)
    report = calibration.build(runs, rulings, runner="codex", project="SHOP/CART", scenario="checkout")
    assert report.false_failures == (1, 1)
    assert report.unlabelled_runs == (0, 1)
    assert report.confusion == {("verified", "product-defect"): 1}
    assert TRACE not in repr(report) + calibration.render(report)


def test_conflicting_replays_and_unrecognised_labels_do_not_silently_change_counts():
    run = _run("one", "FAIL", DEFECT)
    ruling = _ruling(run, "PASS", "verified")
    with pytest.raises(ValueError, match="conflicting"):
        calibration.build([run, replace(run, result="PASS")], [])
    with pytest.raises(ValueError, match="conflicting"):
        calibration.build([run], [ruling, _ruling(run, "FAIL", "product-defect")])
    with pytest.raises(ValueError, match="cause") as error:
        calibration.build([run], [_ruling(run, "FAIL", TRACE)])
    assert TRACE not in str(error.value)


def test_only_independent_rulings_for_the_tested_revision_count():
    run = _run("one", "FAIL", DEFECT)
    label = _ruling(run, "PASS", "verified")
    for ruling in (
        run,
        replace(label, ruled_by=" "),
        replace(label, ruled_by=run.runner),
        replace(label, identity=replace(run.identity, base_commit=MOVED)),
        replace(label, identity=replace(run.identity, current_head=MOVED)),
    ):
        report = calibration.build([run], [ruling])
        assert report.unlabelled_runs == (1, 1)
        assert report.confusion == {}
    with pytest.raises(ValueError, match="conflicting"):
        calibration.build([run, replace(run, identity=replace(run.identity, base_commit=MOVED))], [])


def test_scenario_gap_counts_even_when_absent_from_the_classifier_output():
    gaps = audit([], [AskedScenario("checkout", TRACE, TRACE)], start_commit=HEAD, current_head=HEAD)
    run = replace(_run("one", "PASS", "verified"), scenarios={}, audit=gaps)
    ruling = _ruling(run, "FAIL", "product-defect")
    report = calibration.build([run], [ruling], scenario="checkout")
    assert report.confusion == {("product-defect", "missing"): 1}
    assert report.false_passes == (0, 0)


def test_head_identity_detects_moves_even_without_a_gap_and_accepts_unambiguous_prefixes():
    run = _run("one", "FAIL", DEFECT)
    short = replace(run, identity=replace(run.identity, current_head=HEAD[:12]))
    moved = replace(run, identity=replace(run.identity, current_head=MOVED))
    ruling = _ruling(run, "FAIL", "product-defect")
    assert calibration.build([short], [ruling]).false_failures == (0, 1)
    report = calibration.build([moved], [ruling])
    assert report.links == (calibration.RunLink("shop/cart", "one", HEAD, 1, (MOVED,)),)
    assert report.unlabelled_runs == (0, 0)


def test_missing_app_result_preserves_an_observed_setup_failure():
    gaps = audit([], [AskedScenario("checkout", TRACE, TRACE)], start_commit=HEAD, current_head=HEAD)
    run = replace(_run("one", "BLOCKED", SETUP), audit=gaps)
    ruling = _ruling(run, None, "fixture-unavailable")
    report = calibration.build([run], [ruling])
    assert report.confusion == {("fixture-unavailable", "setup-failure"): 1}


def test_a_moved_copy_without_scenarios_does_not_erase_the_filtered_link():
    old = _run("one", "PASS", "verified")
    moved = replace(old, identity=replace(old.identity, current_head=MOVED), scenarios={})
    report = calibration.build([moved, old], [], scenario="checkout")
    assert report == calibration.build([old, moved], [], scenario="checkout")
    assert report.links == (calibration.RunLink("shop/cart", "one", HEAD, 2, (MOVED,)),)
