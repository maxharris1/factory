import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import qa_three_arm_eval as three_arm

ROOT = Path(__file__).resolve().parents[1]


def _outcomes(**counts):
    return {outcome: counts.get(outcome.replace("-", "_"), 0) for outcome in three_arm.OUTCOMES}


def test_reconciles_frozen_40_30_30_cohort():
    live = three_arm.reconcile(three_arm.cohort_from_mapping(three_arm.synthetic_cohort())).live

    assert live.tickets == 100
    assert live.unserved == 2
    cursor, claude, gemini = (live.arms[arm] for arm in ("cursor", "claude", "gemini"))
    assert [(a.requested, a.assigned, a.served) for a in (cursor, claude, gemini)] == [
        (40, 40, 38), (30, 30, 31), (30, 30, 29),
    ]
    assert [(a.target_share, a.assigned_share, a.share_drift, a.within_drift) for a in (cursor, claude, gemini)] == [
        (0.4, 0.4, 0.0, True), (0.3, 0.3, 0.0, True), (0.3, 0.3, 0.0, True),
    ]

    assert cursor.fallbacks == 1
    assert cursor.outcomes == _outcomes(returned=38, no_run=1, cancelled=1)
    assert (cursor.attempts, cursor.repeat_attempts, cursor.cost_usd, cursor.repeat_attempt_cost_usd) == (
        39, 0, 19.4, 0.0,
    )

    assert claude.fallbacks == 0
    assert claude.outcomes == _outcomes(returned=28, active=1, setup_fault=1)
    assert (claude.attempts, claude.repeat_attempts, claude.cost_usd, claude.repeat_attempt_cost_usd) == (
        32, 2, None, 0.8,
    )

    assert gemini.fallbacks == 0
    assert gemini.outcomes == _outcomes(returned=27, timeout=1, launch_failed=1, missing_observation=1)
    assert (gemini.attempts, gemini.repeat_attempts, gemini.cost_usd, gemini.repeat_attempt_cost_usd) == (
        30, 0, None, 0.0,
    )

    assert [(t.requested, t.assigned, t.served, t.tickets) for t in live.transitions] == [
        ("claude", "claude", "claude", 30),
        ("cursor", "cursor", None, 1),
        ("cursor", "cursor", "cursor", 38),
        ("cursor", "gemini", "gemini", 1),
        ("gemini", "cursor", "claude", 1),
        ("gemini", "gemini", None, 1),
        ("gemini", "gemini", "gemini", 28),
    ]


def test_matched_controls_are_counted_apart_from_traffic_shares():
    report = three_arm.reconcile(three_arm.cohort_from_mapping(three_arm.synthetic_cohort()))

    assert report.control.tickets == 3
    assert {arm: (a.assigned, a.target_share, a.within_drift) for arm, a in report.control.arms.items()} == {
        "claude": (1, None, None), "cursor": (1, None, None), "gemini": (1, None, None),
    }


def test_share_drift_beyond_tolerance_is_flagged():
    raw = three_arm.synthetic_cohort()
    for ticket in raw["tickets"]:
        if ticket["ticket"] in ("cursor-39", "cursor-40"):
            ticket["assigned"] = "gemini"
    raw["criteria"]["max_share_drift"] = 0.01

    arms = three_arm.reconcile(three_arm.cohort_from_mapping(raw)).live.arms

    assert (arms["cursor"].requested, arms["cursor"].assigned, arms["cursor"].within_drift) == (40, 38, False)
    assert (arms["gemini"].assigned, arms["gemini"].share_drift, arms["gemini"].within_drift) == (32, 0.02, False)
    assert arms["claude"].within_drift is True


def test_a_fallback_on_an_earlier_attempt_is_counted_and_keeps_its_assignment():
    raw = three_arm.synthetic_cohort()
    for ticket in raw["tickets"]:
        if ticket["ticket"] == "claude-01":
            ticket["attempts"][0]["served"] = "gemini"

    live = three_arm.reconcile(three_arm.cohort_from_mapping(raw)).live
    baseline = three_arm.reconcile(three_arm.cohort_from_mapping(three_arm.synthetic_cohort())).live

    claude, gemini = live.arms["claude"], live.arms["gemini"]
    assert (claude.assigned, claude.fallbacks, claude.served) == (30, 1, 31)
    assert (gemini.served, gemini.served_attempts) == (29, baseline.arms["gemini"].served_attempts + 1)
    assert claude.served_attempts == baseline.arms["claude"].served_attempts - 1
    assert baseline.arms["claude"].fallbacks == 0


def _first_live(raw, counts):
    kept = []
    for ticket in raw["tickets"]:
        if ticket["stream"] == "live" and counts[ticket["assigned"]] > 0:
            counts[ticket["assigned"]] -= 1
            kept.append(ticket)
    raw["tickets"] = kept
    return raw


@pytest.mark.parametrize("cursor, within", [(7, True), (8, False)])
def test_largest_share_gap_is_inclusive(cursor, within):
    raw = _first_live(three_arm.synthetic_cohort(), {"cursor": cursor, "claude": 4, "gemini": 4})
    raw["criteria"]["max_share_drift"] = 1 / 15

    arm = three_arm.reconcile(three_arm.cohort_from_mapping(raw)).live.arms["cursor"]

    assert arm.within_drift is within


@pytest.mark.parametrize("edit, message", [
    (lambda raw: raw["tickets"].append(dict(raw["tickets"][0])), "duplicate ticket"),
    (lambda raw: raw["tickets"][0]["attempts"][0].update(served=None), "returned attempt"),
    (lambda raw: raw["tickets"][0]["attempts"][0].update(disposition="retried"), "disposition"),
    (lambda raw: raw["tickets"][0].update(assigned="codex"), "assigned"),
    (lambda raw: raw["criteria"]["target_shares"].update(cursor=0.5), "sum to one"),
])
def test_rejects_an_unreconcilable_cohort(edit, message):
    raw = three_arm.synthetic_cohort()
    edit(raw)
    with pytest.raises(ValueError, match=message):
        three_arm.cohort_from_mapping(raw)


def test_report_cli_reads_a_cohort_file_like_the_synthetic_one(tmp_path):
    cohort = tmp_path / "cohort.json"
    cohort.write_text(json.dumps(three_arm.synthetic_cohort()), encoding="utf-8")
    script = ROOT / "scripts/qa_three_arm_eval.py"

    synthetic = subprocess.check_output(
        [sys.executable, "-B", script, "report", "--synthetic", "--format", "json"], cwd=tmp_path, text=True,
    )
    from_file = subprocess.check_output(
        [sys.executable, "-B", script, "report", "--cohort", cohort, "--format", "json"], cwd=tmp_path, text=True,
    )

    assert synthetic == from_file
    report = json.loads(synthetic)
    cursor = report["live"]["arms"]["cursor"]
    assert cursor["fallbacks"] == 1
    bounds = cursor["score"]["verified_yield"]
    assert (bounds["verified_correct"], bounds["ungraded_possible"], bounds["eligible"]) == (36, 1, 40)
    assert report["control"]["arms"]["cursor"]["score"]["first_return"]["total"] == 1
    assert "graded_by" not in synthetic


def _judged(ticket, arm, defect, result, minutes=1):
    correct = (result == "FAIL") == defect
    return {
        "ticket": ticket, "stream": "live", "requested": arm, "assigned": arm, "defect_present": defect,
        "attempts": [{"served": arm, "disposition": "returned", "cost_usd": 0.75, "result": result,
                      "created_at": "2026-12-02T00:00:00Z", "returned_at": "2026-12-02T00:00:30Z"}],
        "grade": {"graded_by": "auditor", "blinded": True, "correct": correct, "evidence_ok": True,
                  "detected": defect and correct, "false_findings": not defect and not correct,
                  "resolved_at": f"2026-12-02T00:{minutes:02d}:00Z"},
    }


def _score(*tickets):
    raw = {"criteria": three_arm.synthetic_cohort()["criteria"], "tickets": list(tickets)}
    return three_arm.score_arm(three_arm.cohort_from_mapping(raw).tickets)


def test_pass_rate_and_correctness_rank_opposite():
    cursor, gemini = (
        _score(_judged("bug1", arm, True, defect_result, 1), _judged("bug2", arm, True, defect_result, 3),
               _judged("clean1", arm, False, "PASS", 5), _judged("clean2", arm, False, clean_result, 9))
        for arm, defect_result, clean_result in (("cursor", "PASS", "PASS"), ("gemini", "FAIL", "FAIL"))
    )

    assert (cursor.pass_rate.rate, gemini.pass_rate.rate) == (1, 0.25)
    assert (cursor.correctness.rate, gemini.correctness.rate) == (0.5, 0.75)
    assert (cursor.detection.rate, gemini.detection.rate) == (0, 1)
    assert (cursor.clean_false_findings.rate, gemini.clean_false_findings.rate) == (0, 0.5)
    for score in (cursor, gemini):
        assert score.first_return.successes == score.evidence_valid.successes == score.correctness.total == 4
        assert score.detection.total == score.clean_false_findings.total == 2
        assert score.verified_yield.confirmed == score.verified_yield.possible == score.correctness
        assert score.total_metered_cost == 3
    assert (cursor.cost_per_correct_eligible, gemini.cost_per_correct_eligible) == (1.5, 1)
    timing = gemini.time_to_verified_resolution
    assert (timing.timed, timing.p50_seconds, timing.p90_seconds) == (3, 180, 276)


def test_retry_and_failed_attempt_costs_count():
    retry = _judged("retry", "claude", True, "FAIL")
    retry["attempts"].insert(0, {"served": "cursor", "disposition": "timeout", "cost_usd": 1})
    failed = dict(retry, ticket="failed", grade=None,
                  attempts=[{"served": None, "disposition": "launch-failed", "cost_usd": 0.5}])
    score = _score(retry, failed, dict(failed, ticket="idle", attempts=[]), _judged("ok", "claude", True, "FAIL"))

    assert (score.first_return.successes, score.first_return.total, score.first_return.n_clusters) == (1, 4, 4)
    assert score.verified_yield.confirmed.rate == score.verified_yield.possible.rate == 0.25
    assert score.detection.rate == 0.25
    assert score.time_to_verified_resolution.timed == 1
    assert score.spend == "metered"
    assert score.total_metered_cost == score.cost_per_correct_eligible == 3


def test_missing_grade_bounds_yield():
    pending = dict(_judged("pending", "cursor", False, "PASS"), grade=None)
    pending["attempts"][0]["evidence_ok"] = True
    unsupported = _judged("unsupported", "cursor", False, "PASS")
    unsupported["grade"]["evidence_ok"] = False
    no_proof = dict(_judged("unknown", "cursor", False, "PASS"), grade=None)
    score = _score(_judged("ok", "cursor", False, "PASS"), pending, unsupported, no_proof)

    assert (score.correctness.successes, score.correctness.total) == (1, 2)
    assert (score.evidence_valid.successes, score.evidence_valid.total) == (2, 4)
    bounds = score.verified_yield
    assert (bounds.independently_graded, bounds.verified_correct, bounds.ungraded_possible) == (2, 1, 1)
    assert (bounds.confirmed.rate, bounds.possible.rate) == (0.25, 0.5)
    assert score.cost_per_correct_eligible == 3
    assert score.time_to_verified_resolution.timed == 1


def test_missing_spend_stays_unknown():
    ticket = _judged("ok", "gemini", False, "PASS")
    ticket["attempts"].append({"served": "gemini", "disposition": "timeout", "cost_usd": None})
    score = _score(ticket)
    assert score.verified_yield.verified_correct == 1
    assert score.spend == "unknown"
    assert score.total_metered_cost is score.cost_per_correct_eligible is None


@pytest.mark.parametrize("grader, blinded", [("auditor", False), ("Cursor", True), ("claude", True)])
def test_unblinded_or_self_grade_is_ignored(grader, blinded):
    ticket = _judged("fallback", "cursor", True, "FAIL")
    ticket["attempts"].append({"served": "claude", "disposition": "timeout", "cost_usd": 0.5})
    ticket["grade"].update(graded_by=grader, blinded=blinded)
    score = _score(ticket)
    assert score.correctness.total == score.detection.successes == score.verified_yield.verified_correct == 0
    assert score.cost_per_correct_eligible is score.time_to_verified_resolution.p50_seconds is None


def test_known_miss_cannot_increase_either_bound():
    miss = _judged("miss", "cursor", True, "PASS")
    miss["grade"]["correct"] = True
    miss["attempts"][0]["evidence_ok"] = True
    score = _score(miss, dict(miss, ticket="pending", grade=None))
    assert score.verified_yield.confirmed.rate == score.verified_yield.possible.rate == 0
    assert score.correctness.rate == 0


def test_matching_verdict_still_needs_an_affirmative_grade_and_evidence():
    rejected = _judged("wrong-reason", "cursor", True, "FAIL")
    rejected["grade"]["correct"] = False
    disputed = _judged("disputed", "cursor", True, "FAIL")
    disputed["attempts"][0]["evidence_ok"] = False
    untimed = _judged("untimed", "cursor", True, "FAIL")
    del untimed["grade"]["resolved_at"]
    score = _score(rejected, disputed, untimed)
    assert score.correctness.successes == score.detection.successes == 1
    assert score.verified_yield.possible.successes == 1
    assert score.time_to_verified_resolution.timed == 0


@pytest.mark.parametrize("edit, message", [
    (lambda t: t["grade"].update(blinded="false"), "boolean"),
    (lambda t: t["grade"].update(graded_by=" "), "graded_by"),
    (lambda t: t["grade"].update(resolved_at="2026-12-02T00:00:05Z"), "resolution"),
    (lambda t: t["attempts"][0].update(result="MAYBE"), "result"),
])
def test_rejects_invalid_scoring_data(edit, message):
    ticket = _judged("invalid", "cursor", False, "PASS")
    edit(ticket)
    with pytest.raises(ValueError, match=message):
        _score(ticket)
