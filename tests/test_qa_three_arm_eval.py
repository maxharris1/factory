import copy
import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from lib.qa_provider_eval import AnalysisCriteria, QA_RUNNERS, format_criteria_digest, prospective_sample_budget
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


@pytest.mark.parametrize("grader, blinded", [
    ("auditor", False), ("Cursor", True), ("cursor-cloud", True), ("claude", True), ("Claude-Cloud", True),
])
def test_unblinded_or_self_grade_is_ignored(grader, blinded):
    ticket = _judged("fallback", "cursor", True, "FAIL")
    ticket["attempts"].append({"served": "claude", "disposition": "timeout", "cost_usd": 0.5})
    ticket["grade"].update(graded_by=grader, blinded=blinded)
    score = _score(ticket)
    assert score.correctness.total == score.detection.successes == score.verified_yield.verified_correct == 0
    assert score.cost_per_correct_eligible is score.time_to_verified_resolution.p50_seconds is None


@pytest.mark.parametrize("arm", three_arm.ARMS)
@pytest.mark.parametrize("variant", ["short", "short-mixed", "cloud", "cloud-mixed", "cloud-upper", "cloud-padded"])
def test_self_grade_under_provider_and_cloud_runner_aliases_earns_no_credit(arm, variant):
    labels = {
        "short": arm,
        "short-mixed": arm.capitalize(),
        "cloud": f"{arm}-cloud",
        "cloud-mixed": f"{arm.capitalize()}-Cloud",
        "cloud-upper": f"{arm.upper()}-CLOUD",
        "cloud-padded": f" {arm.capitalize()}-Cloud ",
    }
    self_graded = _judged("self", arm, False, "PASS", minutes=2)
    self_graded["grade"]["graded_by"] = labels[variant]
    solo = _score(self_graded)

    assert solo.verified_yield.independently_graded == 0
    assert solo.correctness.total == 0
    assert solo.verified_yield.verified_correct == 0
    assert solo.cost_per_correct_eligible is None
    assert solo.time_to_verified_resolution == three_arm.ResolutionTime(0, None, None)

    auditor_graded = _judged("audited", arm, False, "PASS", minutes=5)
    paired = _score(self_graded, auditor_graded)
    assert paired.verified_yield.independently_graded == 1
    assert paired.verified_yield.verified_correct == 1
    assert paired.total_metered_cost == pytest.approx(1.5)
    assert paired.cost_per_correct_eligible == pytest.approx(1.5)
    assert paired.time_to_verified_resolution == three_arm.ResolutionTime(1, 300.0, 300.0)


@pytest.mark.parametrize("grader, blinded, expected", [
    ("cursor", True, 0),
    ("cursor-cloud", True, 0),
    ("Cursor-Cloud", True, 0),
    ("claude", True, 0),
    ("claude-cloud", True, 0),
    ("CLAUDE-CLOUD", True, 0),
    ("gemini", True, 1),
    ("gemini-cloud", True, 1),
    ("Gemini-Cloud", True, 1),
    ("auditor", True, 1),
    ("gemini-cloud", False, 0),
    ("auditor", False, 0),
])
def test_retry_and_fallback_attempts_block_matching_providers_while_distinct_blinded_counts(grader, blinded, expected):
    ticket = _judged("retry-fallback", "cursor", True, "FAIL", minutes=3)
    ticket["attempts"].extend([
        {"served": None, "disposition": "launch-failed", "cost_usd": 0.0},
        {"served": "claude", "disposition": "timeout", "cost_usd": 0.5},
    ])
    ticket["grade"].update(graded_by=grader, blinded=blinded)
    score = _score(ticket)

    assert score.verified_yield.independently_graded == expected
    assert score.verified_yield.verified_correct == expected
    assert score.detection.successes == expected
    assert score.time_to_verified_resolution.timed == expected
    if expected:
        assert score.cost_per_correct_eligible == pytest.approx(1.25)
    else:
        assert score.cost_per_correct_eligible is None


@pytest.mark.parametrize("grader, blinded, eligible", [
    ("gemini", True, False),
    ("gemini-cloud", True, False),
    ("GeMiNi-ClOuD", True, False),
    ("cursor", True, False),
    ("cursor-cloud", True, False),
    ("claude", True, True),
    ("claude-cloud", True, True),
    ("claude-cloud", False, False),
])
def test_earlier_fallback_attempt_also_blocks_matching_grader_alias(grader, blinded, eligible):
    ticket = _judged("earlier-fallback", "cursor", True, "FAIL", minutes=3)
    ticket["attempts"].insert(0, {"served": "gemini", "disposition": "timeout", "cost_usd": 0.3})
    ticket["grade"].update(graded_by=grader, blinded=blinded)
    raw = {"criteria": three_arm.synthetic_cohort()["criteria"], "tickets": [ticket]}
    parsed = three_arm.cohort_from_mapping(raw).tickets[0]

    assert (parsed.independent_grade is not None) is eligible


@pytest.mark.parametrize("served_arm, grader, expected", [
    ("cursor", "gemini", 1),
    ("cursor", "gemini-cloud", 1),
    ("cursor", "Gemini-Cloud", 1),
    ("cursor", "cursor-cloud", 0),
    ("gemini", "cursor", 1),
    ("gemini", "cursor-cloud", 1),
    ("gemini", "cursor/gemini-4-neon", 1),
    ("gemini", "gemini-cloud", 0),
])
def test_cursor_hosted_gemini_stays_separate_from_independent_gemini_runner(served_arm, grader, expected):
    ticket = _judged("platform-split", served_arm, False, "PASS", minutes=2)
    ticket["grade"]["graded_by"] = grader
    score = _score(ticket)

    assert score.verified_yield.independently_graded == expected
    assert score.verified_yield.verified_correct == expected
    assert score.time_to_verified_resolution.timed == expected


def test_changing_grader_identity_preserves_reconciliation_exposure_costs_and_honest_bounds():
    base = three_arm.synthetic_cohort()
    aliased = three_arm.synthetic_cohort()
    for ticket in aliased["tickets"]:
        if ticket["stream"] == "live" and ticket.get("grade") is not None:
            ticket["grade"]["graded_by"] = f"{ticket['assigned']}-cloud"

    base_rec = three_arm.reconcile(three_arm.cohort_from_mapping(base))
    aliased_rec = three_arm.reconcile(three_arm.cohort_from_mapping(aliased))

    assert aliased_rec.live.tickets == base_rec.live.tickets
    assert aliased_rec.live.unserved == base_rec.live.unserved
    assert aliased_rec.live.transitions == base_rec.live.transitions
    for arm in three_arm.ARMS:
        a_arm, b_arm = aliased_rec.live.arms[arm], base_rec.live.arms[arm]
        assert (a_arm.requested, a_arm.assigned, a_arm.served, a_arm.served_attempts) == (
            b_arm.requested, b_arm.assigned, b_arm.served, b_arm.served_attempts,
        )
        assert (a_arm.target_share, a_arm.assigned_share, a_arm.share_drift, a_arm.within_drift) == (
            b_arm.target_share, b_arm.assigned_share, b_arm.share_drift, b_arm.within_drift,
        )
        assert (a_arm.fallbacks, a_arm.attempts, a_arm.repeat_attempts) == (
            b_arm.fallbacks, b_arm.attempts, b_arm.repeat_attempts,
        )
        assert (a_arm.cost_usd, a_arm.repeat_attempt_cost_usd, a_arm.outcomes) == (
            b_arm.cost_usd, b_arm.repeat_attempt_cost_usd, b_arm.outcomes,
        )
        assert a_arm.score.first_return == b_arm.score.first_return
        assert a_arm.score.pass_rate == b_arm.score.pass_rate
        assert (a_arm.score.spend, a_arm.score.total_metered_cost) == (
            b_arm.score.spend, b_arm.score.total_metered_cost,
        )
        assert a_arm.score.verified_yield.independently_graded == 0
        assert a_arm.score.verified_yield.verified_correct == 0
        assert a_arm.score.cost_per_correct_eligible is None
        assert a_arm.score.time_to_verified_resolution == three_arm.ResolutionTime(0, None, None)
        assert a_arm.score.verified_yield.possible == b_arm.score.verified_yield.possible
        assert a_arm.score.verified_yield.ungraded_possible == b_arm.score.verified_yield.possible.successes

    audited_self = _judged("audited-self", "cursor", False, "PASS")
    audited_self["attempts"][0]["evidence_ok"] = True
    audited_self["grade"]["graded_by"] = "cursor-cloud"
    audited_missing = dict(_judged("audited-missing", "cursor", False, "PASS"), grade=None)
    audited_missing["attempts"][0]["evidence_ok"] = True
    assert _score(audited_self) == _score(audited_missing)

    unaudited_self = _judged("unaudited-self", "cursor", False, "PASS")
    unaudited_self["grade"]["graded_by"] = "cursor-cloud"
    unaudited_missing = dict(_judged("unaudited-missing", "cursor", False, "PASS"), grade=None)
    assert _score(unaudited_self) == _score(unaudited_missing)

    powered = _powered_cohort()
    tainted = 0
    for ticket in powered["tickets"]:
        if ticket["stream"] == "live" and ticket["assigned"] == "cursor" and tainted < 60:
            ticket["attempts"][0]["evidence_ok"] = True
            ticket["grade"]["graded_by"] = "Cursor-Cloud"
            tainted += 1
    report = three_arm.decide(three_arm.cohort_from_mapping(powered))
    assert report.conclusion.status == "insufficient-evidence"
    assert report.comparisons["cursor"].verdict == "inconclusive"
    assert "unverified" in report.comparisons["cursor"].reasons
    assert report.live.arms["cursor"].score.verified_yield.ungraded_possible == 60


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


def _powered_cohort(*, cursor_correct=114, claude_correct=45, gemini_correct=45, include_controls=True):
    criteria = dict(
        three_arm.synthetic_cohort()["criteria"],
        min_useful_effect=0.25,
        baseline_correct_rate=0.7,
        ticket_budget_per_arm=None,
    )
    specs = (("cursor", 120, cursor_correct), ("claude", 90, claude_correct), ("gemini", 90, gemini_correct))
    tickets = []
    for arm, total, wins in specs:
        for index in range(total):
            result = "FAIL" if index < wins else "PASS"
            tickets.append(_judged(f"{arm}-{index:03d}", arm, True, result))
    if include_controls:
        for arm in three_arm.ARMS:
            row = _judged(f"control-{arm}", arm, True, "FAIL")
            row["stream"] = "control"
            tickets.append(row)
    return {"criteria": criteria, "tickets": tickets}


def test_powered_verified_cohort_reaches_decisive_verdicts():
    report = three_arm.decide(three_arm.cohort_from_mapping(_powered_cohort()))

    assert report.conclusion.status == "difference"
    assert report.conclusion.reasons == ()
    assert (report.comparisons["cursor"].verdict, report.comparisons["cursor"].favors) == ("difference", "cursor")
    assert (report.comparisons["gemini"].verdict, report.comparisons["gemini"].favors) == ("no-difference", None)
    assert report.comparisons["cursor"].alpha == pytest.approx(0.025)
    assert report.comparisons["gemini"].alpha == pytest.approx(0.025)


@pytest.mark.parametrize("case, expected_reason", [
    ("underpowered", "under-budget"),
    ("drifted", "drifted"),
    ("unverified", "unverified"),
    ("unverified-partially-graded-all", "unverified"),
    ("unverified-partially-graded-control", "unverified"),
    ("unverified-disposition-only", "unverified"),
    ("unverified-tainted-grade", "unverified"),
    ("unverified-tainted-cloud-alias", "unverified"),
    ("incomplete-active", "incomplete"),
    ("incomplete-missing", "incomplete"),
    ("digest-mismatch", "criteria-mismatch"),
])
def test_underpowered_drifted_unverified_incomplete_are_inconclusive(case, expected_reason):
    raw = _powered_cohort()
    frozen_digest = None
    if case == "underpowered":
        raw = _first_live(raw, {"cursor": 40, "claude": 30, "gemini": 30})
    elif case == "drifted":
        moved = 0
        for ticket in raw["tickets"]:
            if ticket["stream"] == "live" and ticket["assigned"] == "cursor" and moved < 20:
                ticket["assigned"] = "gemini"
                ticket["requested"] = "gemini"
                ticket["attempts"][0]["served"] = "gemini"
                moved += 1
    elif case == "unverified":
        ungraded = 0
        for ticket in raw["tickets"]:
            if ticket["stream"] == "live" and ticket["assigned"] == "cursor" and ungraded < 60:
                ticket["attempts"][0]["evidence_ok"] = True
                ticket["grade"] = None
                ungraded += 1
    elif case in (
        "unverified-partially-graded-all",
        "unverified-disposition-only",
        "unverified-tainted-grade",
        "unverified-tainted-cloud-alias",
    ):
        kept = set()
        for ticket in raw["tickets"]:
            if ticket["stream"] != "live":
                continue
            arm = ticket["assigned"]
            if arm not in kept:
                kept.add(arm)
                continue
            ticket["defect_present"] = None
            ticket["attempts"][0]["evidence_ok"] = None
            if case == "unverified-disposition-only":
                ticket["attempts"][0]["result"] = None
                ticket["grade"] = None
            elif case == "unverified-tainted-grade":
                ticket["attempts"][0]["result"] = "PASS"
                ticket["grade"]["graded_by"] = arm
            elif case == "unverified-tainted-cloud-alias":
                ticket["attempts"][0]["result"] = "PASS"
                ticket["grade"]["graded_by"] = f"{arm.capitalize()}-Cloud"
            else:
                ticket["attempts"][0]["result"] = "PASS"
                ticket["grade"] = None
    elif case == "unverified-partially-graded-control":
        raw = _powered_cohort(cursor_correct=120, claude_correct=90, gemini_correct=90)
        kept_claude = False
        for ticket in raw["tickets"]:
            if ticket["stream"] == "live" and ticket["assigned"] == "claude":
                if not kept_claude:
                    kept_claude = True
                    continue
                ticket["defect_present"] = None
                ticket["attempts"][0]["result"] = "PASS"
                ticket["attempts"][0]["evidence_ok"] = None
                ticket["grade"] = None
    elif case == "incomplete-active":
        for ticket in raw["tickets"]:
            if ticket["stream"] == "live" and ticket["assigned"] == "claude":
                ticket["attempts"] = [{"served": "claude", "disposition": "active", "cost_usd": None}]
                ticket["grade"] = None
                break
    elif case == "incomplete-missing":
        for ticket in raw["tickets"]:
            if ticket["stream"] == "live" and ticket["assigned"] == "gemini":
                ticket["attempts"] = [{"served": "gemini", "disposition": "missing-observation", "cost_usd": None}]
                ticket["grade"] = None
                break
    elif case == "digest-mismatch":
        frozen_digest = "0" * 64

    report = three_arm.decide(three_arm.cohort_from_mapping(raw), frozen_digest=frozen_digest)

    assert report.conclusion.status == "insufficient-evidence"
    assert expected_reason in report.conclusion.reasons
    if case == "incomplete-missing":
        assert report.comparisons["gemini"].verdict == "inconclusive"
        assert expected_reason in report.comparisons["gemini"].reasons
    elif case == "unverified":
        assert report.comparisons["cursor"].verdict == "inconclusive"
        assert expected_reason in report.comparisons["cursor"].reasons
    else:
        for comparison in report.comparisons.values():
            assert comparison.verdict == "inconclusive"
            assert expected_reason in comparison.reasons


def test_unaudited_bounds_stay_decisive_when_outcome_cannot_flip():
    raw = _powered_cohort()
    unaudited_one = False
    rejected_one = False
    for ticket in raw["tickets"]:
        if ticket["stream"] != "live":
            continue
        if ticket["assigned"] == "cursor" and not unaudited_one:
            unaudited_one = True
            ticket["defect_present"] = None
            ticket["attempts"][0]["evidence_ok"] = None
            ticket["grade"] = None
        elif ticket["assigned"] == "cursor" and ticket["attempts"][0]["result"] == "PASS":
            ticket["attempts"][0]["evidence_ok"] = None
            ticket["grade"] = None
        elif ticket["assigned"] == "claude" and ticket["attempts"][0]["result"] == "PASS" and not rejected_one:
            rejected_one = True
            ticket["attempts"][0]["evidence_ok"] = False
            ticket["grade"] = None

    report = three_arm.decide(three_arm.cohort_from_mapping(raw))

    assert report.conclusion.status == "difference"
    assert report.conclusion.reasons == ()
    assert (report.comparisons["cursor"].verdict, report.comparisons["cursor"].favors) == ("difference", "cursor")
    assert (report.comparisons["gemini"].verdict, report.comparisons["gemini"].favors) == ("no-difference", None)


def _live(raw, arm):
    return [ticket for ticket in raw["tickets"] if ticket["stream"] == "live" and ticket["assigned"] == arm]


def _equal_performance_cohort(case="intact"):
    raw = _powered_cohort(cursor_correct=114, claude_correct=84, gemini_correct=84)
    claude = _live(raw, "claude")
    if case == "no-run":
        for ticket in claude:
            ticket["attempts"], ticket["grade"] = [], None
    for ticket in claude[1:] if case.startswith("one-audited") else ():
        first = ticket["attempts"][0]
        if case == "one-audited-unblinded":
            ticket["grade"]["blinded"] = False
            continue
        ticket["grade"] = None
        if case == "one-audited-no-verdict":
            first["result"] = None
        elif case == "one-audited-invalid":
            first["evidence_ok"] = False
        elif case == "one-audited-awaiting-grade":
            first["evidence_ok"] = True
    return raw


def _decide_frozen(raw):
    cohort = three_arm.cohort_from_mapping(raw)
    return three_arm.decide(cohort, frozen_digest=three_arm.criteria_digest(cohort.criteria))


def test_retry_chronology_cannot_promote_a_graded_later_return():
    raw = _equal_performance_cohort()
    for ticket in _live(raw, "claude"):
        ticket["attempts"].insert(0, {
            "served": "claude", "disposition": "timeout", "cost_usd": 1,
            "created_at": "2026-12-01T23:20:00+00:00",
        })

    report = _decide_frozen(raw)
    claude = report.live.arms["claude"]
    assert (claude.assigned, claude.attempts, claude.repeat_attempts) == (90, 180, 90)
    assert (claude.cost_usd, claude.repeat_attempt_cost_usd) == (157.5, 67.5)
    assert (claude.score.first_return.successes, claude.score.first_return.total) == (0, 90)
    assert claude.score.verified_yield.independently_graded == claude.score.verified_yield.verified_correct == 0
    for treatment, comparison in report.comparisons.items():
        assert comparison.exposure["claude"].intended_service == 90
        assert (comparison.verdict, comparison.favors) == ("difference", treatment)

    raw["tickets"].reverse()
    assert _decide_frozen(raw) == report
    for ticket in _live(raw, "claude"):
        ticket["attempts"].reverse()
    with pytest.raises(ValueError, match="attempt order"):
        _decide_frozen(raw)


@pytest.mark.parametrize("returned, start", [
    (None, "2026-12-02T00:00:00+00:00"),
    (None, "2026-12-01T23:59:59Z"),
    ("2026-12-02T00:00:30Z", "2026-12-02T00:00:10Z"),
])
def test_retry_chronology_checks_known_times_across_untimed_attempts(returned, start):
    ticket = _judged("retry", "claude", True, "FAIL")
    ticket["attempts"][0]["returned_at"] = returned
    ticket["attempts"].extend([
        {"served": None, "disposition": "launch-failed", "cost_usd": 0},
        {"served": "claude", "disposition": "timeout", "cost_usd": 1, "created_at": start},
    ])
    with pytest.raises(ValueError, match="attempt order"):
        _score(ticket)


@pytest.mark.parametrize("index, returns, verified", [(0, 119, 113), (1, 120, 114)])
def test_untimed_retry_chronology_keeps_listed_order_descriptive(index, returns, verified):
    raw = _equal_performance_cohort()
    ticket = _live(raw, "cursor")[0]
    ticket["attempts"].insert(index, {"served": "cursor", "disposition": "timeout", "cost_usd": 1})

    report = _decide_frozen(raw)
    cursor = report.live.arms["cursor"]
    assert (cursor.score.first_return.successes, cursor.score.verified_yield.verified_correct) == (returns, verified)
    assert cursor.cost_usd == 91
    assert report.conclusion == three_arm.Conclusion("insufficient-evidence", ("incomplete-timing",))


@pytest.mark.parametrize("case", ["one-missing-start", "all-starts-missing", "one-timed-ticket", "resolution-only"])
def test_freeze_needs_live_assignment_times(case):
    raw = _equal_performance_cohort()
    live = [ticket for ticket in raw["tickets"] if ticket["stream"] == "live"]
    if case == "one-missing-start":
        live = live[:1]
    elif case == "one-timed-ticket":
        live = live[1:]
    for ticket in live:
        del ticket["attempts"][0]["created_at"]
        if case in ("one-timed-ticket", "resolution-only"):
            del ticket["attempts"][0]["returned_at"]
        if case == "one-timed-ticket":
            del ticket["grade"]["resolved_at"]

    report = _decide_frozen(raw)
    assert report.conclusion.status == "insufficient-evidence"
    for comparison in report.comparisons.values():
        assert (comparison.verdict, comparison.reasons) == ("inconclusive", ("incomplete-timing",))
    assert (report.live.tickets, report.control.tickets) == (300, 3)
    for arm in report.live.arms.values():
        assert arm.score.first_return.successes == arm.assigned
    assert report.live.arms["claude"].score.verified_yield.verified_correct == 84


def test_freeze_requires_only_live_starts_strictly_after_freeze():
    raw = _equal_performance_cohort()
    raw["criteria"]["frozen_at"] = "2026-12-01T23:59:59.999999+00:00"
    for ticket in raw["tickets"]:
        del ticket["grade"]["resolved_at"]
        del ticket["attempts"][0]["returned_at"]
        if ticket["stream"] == "control":
            del ticket["attempts"][0]["created_at"]

    assert _decide_frozen(raw).conclusion.status == "no-difference"
    raw["criteria"]["frozen_at"] = "2026-12-02T00:00:00+00:00"
    assert _decide_frozen(raw).conclusion.reasons == ("criteria-after-collection",)


def _resolve_unknowns(raw, arm, win):
    raw = copy.deepcopy(raw)
    for index, ticket in enumerate(raw["tickets"]):
        if ticket["stream"] != "live" or ticket["assigned"] != arm:
            continue
        first = ticket["attempts"][0] if ticket["attempts"] else {}
        observed = ((ticket.get("grade") or {}).get("blinded") or first.get("evidence_ok") is False
                    or first.get("result") == "PASS")
        if not observed:
            row = _judged(ticket["ticket"], arm, True, "FAIL")
            if not win:
                row["attempts"][0]["evidence_ok"] = False
            raw["tickets"][index] = row
    return raw


def _verdicts(raw):
    report = three_arm.decide(three_arm.cohort_from_mapping(raw))
    return {arm: (c.verdict, c.favors) for arm, c in report.comparisons.items()}


@pytest.mark.parametrize("case, verdict, reasons, exposure", [
    ("intact", ("no-difference", None), (), (90, 90, 90, 0, 0)),
    ("no-run", ("inconclusive", None), ("incomplete-timing", "under-budget", "unexposed"), (90, 0, 0, 0, 0)),
    ("one-audited", ("inconclusive", None), ("unverified",), (90, 90, 1, 89, 0)),
    ("one-audited-no-verdict", ("inconclusive", None), ("unverified",), (90, 90, 1, 89, 0)),
    ("one-audited-unblinded", ("inconclusive", None), ("unverified",), (90, 90, 1, 89, 0)),
    ("one-audited-awaiting-grade", ("inconclusive", None), ("unverified",), (90, 90, 90, 0, 0)),
    ("one-audited-invalid", ("difference", "alternative"), (), (90, 90, 1, 0, 89)),
])
def test_claude_reproductions_need_observed_exposure_and_evidence(case, verdict, reasons, exposure):
    raw = _equal_performance_cohort(case)

    report = _decide_frozen(raw)

    claude = report.live.arms["claude"]
    assert (claude.assigned, claude.assigned_share, claude.within_drift) == (90, 0.3, True)
    for treatment, comparison in report.comparisons.items():
        favors = treatment if verdict[1] == "alternative" else verdict[1]
        assert (comparison.verdict, comparison.favors, comparison.reasons) == (verdict[0], favors, reasons)
        seen = comparison.exposure["claude"]
        assert (seen.assigned, seen.intended_service, seen.usable_evidence, seen.unknown_evidence,
                seen.invalid_evidence) == exposure
        assert comparison.exposure[treatment].intended_service == comparison.exposure[treatment].assigned
    if verdict[0] == "inconclusive":
        assert _verdicts(_resolve_unknowns(raw, "claude", True)) != _verdicts(_resolve_unknowns(raw, "claude", False))
    else:
        assert _verdicts(_resolve_unknowns(raw, "claude", True)) == _verdicts(raw)
        assert _verdicts(_resolve_unknowns(raw, "claude", False)) == _verdicts(raw)


@pytest.mark.parametrize("unserved", [
    pytest.param([], id="no-run"),
    pytest.param([{"served": None, "disposition": "cancelled", "cost_usd": 0.1}], id="cancelled-before-service"),
    pytest.param([{"served": None, "disposition": "launch-failed", "cost_usd": 0.0}], id="launch-failed"),
    pytest.param([{"served": "cursor", "disposition": "returned", "cost_usd": 0.5, "result": "FAIL"}],
                 id="fallback"),
    pytest.param([{"served": "claude", "disposition": "timeout", "cost_usd": 0.8}], id="accepted-timeout"),
])
@pytest.mark.parametrize("returned", [0, 1, 90])
def test_only_accepted_intended_service_counts_as_exposure(unserved, returned):
    raw = _equal_performance_cohort()
    for ticket in _live(raw, "claude")[returned:]:
        start = ticket["attempts"][0]["created_at"]
        ticket["attempts"], ticket["grade"] = [dict(attempt, created_at=start) for attempt in unserved], None
    timeout = bool(unserved) and unserved[0]["disposition"] == "timeout"

    report = three_arm.decide(three_arm.cohort_from_mapping(raw))

    claude = report.live.arms["claude"]
    outcome = unserved[0]["disposition"] if unserved else "no-run"
    assert (claude.assigned, claude.assigned_share, claude.attempts) == (90, 0.3, returned + (90 - returned) * len(unserved))
    assert (claude.outcomes["returned"], claude.outcomes[outcome]) == (
        (90, 90) if outcome == "returned" else (returned, 90 - returned))
    assert claude.cost_usd == pytest.approx(0.75 * returned + (90 - returned) * sum(
        a["cost_usd"] for a in unserved))
    assert claude.fallbacks == (90 - returned if unserved and unserved[0]["served"] == "cursor" else 0)
    service = 90 if timeout else returned
    for treatment, comparison in report.comparisons.items():
        assert comparison.exposure["claude"].intended_service == service
        if returned == 90:
            assert (comparison.verdict, comparison.reasons) == ("no-difference", ())
        elif timeout:
            assert (comparison.verdict, comparison.favors, comparison.reasons) == ("difference", treatment, ())
        else:
            assert comparison.verdict == "inconclusive"
            assert {"under-budget", "unexposed"} <= set(comparison.reasons)


def _failed_launch(ticket):
    ticket["attempts"] = [{
        "served": None, "disposition": "launch-failed", "cost_usd": 0,
        "created_at": ticket["attempts"][0]["created_at"],
    }]
    ticket["grade"] = None


@pytest.mark.parametrize("arm", ["claude", "cursor", "gemini"])
def test_one_arm_exposure_deficit_above_budget_cannot_flip_a_verdict(arm):
    raw = _equal_performance_cohort()
    for ticket in _live(raw, arm)[:16]:
        _failed_launch(ticket)

    report = three_arm.decide(three_arm.cohort_from_mapping(raw))

    assert report.live.arms[arm].outcomes["launch-failed"] == 16
    for treatment, comparison in report.comparisons.items():
        if arm in comparison.exposure:
            assert comparison.exposure[arm].intended_service == report.live.arms[arm].assigned - 16
            assert comparison.exposure[arm].intended_service >= report.budget.tickets_per_arm
            assert (comparison.verdict, comparison.reasons) == ("inconclusive", ("unexposed",))
        else:
            assert (comparison.verdict, comparison.reasons) == ("no-difference", ())


@pytest.mark.parametrize("rejected_by", ["grade", "attempt", None])
def test_audited_invalid_verdictless_return_is_not_unknown(rejected_by):
    raw = _powered_cohort()
    tickets = {ticket["ticket"]: ticket for ticket in raw["tickets"]}
    _failed_launch(tickets["claude-088"])
    del tickets["claude-089"]["attempts"][0]["result"]
    if rejected_by == "grade":
        tickets["claude-089"]["grade"]["evidence_ok"] = False
    elif rejected_by == "attempt":
        tickets["claude-089"]["attempts"][0]["evidence_ok"] = False
    cohort = three_arm.cohort_from_mapping(raw)

    report = three_arm.decide(cohort, frozen_digest=three_arm.criteria_digest(cohort.criteria))

    cursor = report.comparisons["cursor"]
    seen = cursor.exposure["claude"]
    if rejected_by:
        assert (seen.intended_service, seen.usable_evidence, seen.invalid_evidence, seen.unknown_evidence) == (
            89, 88, 1, 0)
        assert (cursor.verdict, cursor.favors, cursor.reasons) == ("difference", "cursor", ())
    else:
        assert (seen.intended_service, seen.usable_evidence, seen.invalid_evidence, seen.unknown_evidence) == (
            89, 88, 0, 1)
        assert (cursor.verdict, cursor.favors) == ("inconclusive", None)
        assert "unexposed" in cursor.reasons


@pytest.mark.parametrize("claude_correct, cursor_correct, favors", [
    (90, 50, "claude"), (45, 114, "cursor"),
])
def test_known_differences_stay_decisive_in_both_directions(claude_correct, cursor_correct, favors):
    raw = _powered_cohort(cursor_correct=cursor_correct, claude_correct=claude_correct,
                          gemini_correct=claude_correct)

    report = three_arm.decide(three_arm.cohort_from_mapping(raw))

    cursor = report.comparisons["cursor"]
    assert (cursor.verdict, cursor.favors, cursor.reasons) == ("difference", favors, ())
    assert (report.comparisons["gemini"].verdict, report.comparisons["gemini"].reasons) == ("no-difference", ())


def _swap_arms(value, mapping):
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, list):
        return [_swap_arms(item, mapping) for item in value]
    if isinstance(value, dict):
        return {mapping.get(key, key): _swap_arms(item, mapping) for key, item in value.items()}
    return value


def _normalize_swapped_report(payload, mapping):
    mapped = _swap_arms(payload, mapping)
    for stream in ("live", "control"):
        mapped[stream]["transitions"] = sorted(
            mapped[stream]["transitions"],
            key=lambda item: (item["requested"], item["assigned"], item["served"] or ""),
        )
    mapped["budget"]["limiting_arms"] = sorted(mapped["budget"]["limiting_arms"])
    mapped["criteria"]["treatments"] = sorted(mapped["criteria"]["treatments"])
    mapped.pop("criteria_digest")
    mapped["budget"].pop("criteria_digest")
    return mapped


@pytest.mark.parametrize("unserved", [0, 20])
def test_relabeling_arms_permutes_report(unserved):
    swap = {"cursor": "gemini", "gemini": "cursor"}
    raw = _powered_cohort(cursor_correct=114, claude_correct=45, gemini_correct=80)
    raw["tickets"][0]["requested"] = "gemini"
    for ticket in _live(raw, "gemini")[:unserved]:
        ticket["attempts"], ticket["grade"] = [], None
    swapped = {
        "criteria": {
            **raw["criteria"],
            "target_shares": {swap.get(k, k): v for k, v in raw["criteria"]["target_shares"].items()},
            "treatments": [swap.get(arm, arm) for arm in raw["criteria"]["treatments"]],
        },
        "tickets": [
            {
                **ticket,
                "requested": swap.get(ticket["requested"], ticket["requested"]),
                "assigned": swap.get(ticket["assigned"], ticket["assigned"]),
                "attempts": [
                    {**attempt, "served": swap.get(attempt["served"], attempt["served"])}
                    for attempt in ticket["attempts"]
                ],
            }
            for ticket in raw["tickets"]
        ],
    }

    original = json.loads(three_arm.render(three_arm.decide(three_arm.cohort_from_mapping(raw))))
    relabeled = json.loads(three_arm.render(three_arm.decide(three_arm.cohort_from_mapping(swapped))))

    assert _normalize_swapped_report(relabeled, swap) == _normalize_swapped_report(original, {})


def test_matched_controls_do_not_enter_live_comparison():
    base = _powered_cohort(include_controls=False)
    with_controls = _powered_cohort(include_controls=False)
    for index in range(100):
        with_controls["tickets"].append({
            "ticket": f"ctrl-active-{index}", "stream": "control", "requested": "cursor", "assigned": "cursor",
            "defect_present": True,
            "attempts": [{"served": "claude", "disposition": "active", "cost_usd": None,
                          "created_at": "2026-11-01T00:00:00Z"}],
            "grade": None,
        })
    for arm in three_arm.ARMS:
        bad = _judged(f"ctrl-wrong-{arm}", arm, True, "PASS")
        bad["stream"] = "control"
        bad["attempts"][0]["created_at"] = "2026-11-15T00:00:00Z"
        bad["attempts"][0]["returned_at"] = "2026-11-15T00:01:00Z"
        bad["grade"]["resolved_at"] = "2026-11-15T00:02:00Z"
        with_controls["tickets"].append(bad)

    clean = three_arm.decide(three_arm.cohort_from_mapping(base))
    polluted = three_arm.decide(three_arm.cohort_from_mapping(with_controls))

    assert polluted.live == clean.live
    assert polluted.comparisons == clean.comparisons
    assert polluted.conclusion == clean.conclusion
    assert polluted.conclusion.status == "difference"
    assert polluted.control.tickets == 103
    assert polluted.control.arms["cursor"].outcomes["active"] == 100


@pytest.mark.parametrize("shares, icc, cluster_size, alpha, delta, baseline", [
    ({"cursor": 0.4, "claude": 0.3, "gemini": 0.3}, 0.0, 1.0, 0.05, 0.1, 0.8),
    ({"cursor": 0.5, "claude": 0.3, "gemini": 0.2}, 0.15, 2.5, 0.05, 0.15, 0.75),
])
def test_budget_reuses_prospective_sample_budget(shares, icc, cluster_size, alpha, delta, baseline, tmp_path):
    raw_criteria = dict(
        three_arm.synthetic_cohort()["criteria"],
        target_shares=shares,
        family_alpha=alpha,
        min_useful_effect=delta,
        baseline_correct_rate=baseline,
        icc=icc,
        mean_cluster_size=cluster_size,
        ticket_budget_per_arm=None,
    )
    criteria = three_arm.criteria_from_mapping(raw_criteria)
    carrier = AnalysisCriteria(
        frozen_at=criteria.frozen_at,
        baseline=QA_RUNNERS[0],
        exploration=QA_RUNNERS[1],
        min_reliability=baseline,
        min_accuracy=baseline,
        noninferiority_margin=delta,
        min_useful_effect=delta,
        alpha=alpha / 2,
        power=criteria.power,
        icc=icc,
        mean_cluster_size=cluster_size,
        baseline_reliability=baseline,
        baseline_accuracy=baseline,
    )
    expected = prospective_sample_budget(carrier)

    budget = three_arm.sample_budget(criteria)

    assert budget.alpha_per_comparison == pytest.approx(alpha / 2)
    assert budget.design_effect == pytest.approx(expected.design_effect)
    assert budget.assignments_per_arm == expected.assignments_per_arm
    assert budget.planned_tickets_per_arm == expected.prs_per_arm
    assert budget.tickets_per_arm == expected.prs_per_arm
    assert budget.limiting_arm_share == min(shares.values())
    assert budget.total_tickets == math.ceil(expected.prs_per_arm / min(shares.values()))

    criteria_path = tmp_path / "criteria.json"
    criteria_path.write_text(json.dumps(raw_criteria), encoding="utf-8")
    cli = json.loads(subprocess.check_output(
        [sys.executable, "-B", ROOT / "scripts/qa_three_arm_eval.py", "budget", "--criteria", criteria_path,
         "--format", "json"],
        cwd=tmp_path, text=True,
    ))
    assert cli["tickets_per_arm"] == expected.prs_per_arm
    assert cli["total_tickets"] == budget.total_tickets
    assert cli["criteria_digest"] == format_criteria_digest(budget.criteria_digest)


@pytest.mark.parametrize("frozen_at", ["2026-12-02T00:00:00Z", "2026-12-03T00:00:00Z"])
def test_criteria_after_collection_is_inconclusive(frozen_at):
    raw = _powered_cohort()
    raw["criteria"]["frozen_at"] = frozen_at

    report = three_arm.decide(three_arm.cohort_from_mapping(raw))

    assert report.conclusion.status == "insufficient-evidence"
    assert "criteria-after-collection" in report.conclusion.reasons
    for comparison in report.comparisons.values():
        assert comparison.verdict == "inconclusive"
        assert "criteria-after-collection" in comparison.reasons


@pytest.mark.parametrize("scale, graded", [(1, False), (12, False), (12, True)])
def test_all_claude_fallbacks_stay_inconclusive_even_above_budget(scale, graded):
    base = three_arm.synthetic_cohort()
    tickets = []
    for copy in range(scale):
        for ticket in base["tickets"]:
            if ticket["stream"] != "live":
                continue
            row = {
                "ticket": f"{ticket['ticket']}-c{copy}",
                "stream": "live",
                "requested": ticket["assigned"],
                "assigned": ticket["assigned"],
                "attempts": [{
                    "served": "claude",
                    "disposition": "returned",
                    "cost_usd": 0.8,
                    "created_at": "2026-12-02T00:00:00Z",
                    "returned_at": "2026-12-02T00:01:00Z",
                }],
            }
            if graded:
                row["defect_present"] = False
                row["attempts"][0].update(result="PASS", evidence_ok=True)
                row["grade"] = {
                    "graded_by": "auditor", "blinded": True, "correct": True, "evidence_ok": True,
                    "detected": False, "false_findings": False, "resolved_at": "2026-12-02T00:02:00Z",
                }
            tickets.append(row)
    tickets.extend(ticket for ticket in base["tickets"] if ticket["stream"] == "control")
    raw = {"criteria": base["criteria"], "tickets": tickets}

    report = three_arm.decide(three_arm.cohort_from_mapping(raw))

    if scale == 12:
        assert all(report.live.arms[arm].assigned >= report.budget.tickets_per_arm for arm in three_arm.ARMS)
    assert all(report.live.arms[arm].within_drift is True for arm in three_arm.ARMS)
    assert report.live.arms["cursor"].fallbacks == 40 * scale
    assert report.live.arms["gemini"].fallbacks == 30 * scale
    assert report.live.arms["claude"].fallbacks == 0
    assert (report.live.arms["cursor"].served, report.live.arms["gemini"].served) == (0, 0)
    assert report.live.arms["claude"].served == 100 * scale

    for arm, count in (("cursor", 40 * scale), ("gemini", 30 * scale)):
        score = report.live.arms[arm].score
        assert score.first_return.rate == 1.0
        assert score.total_metered_cost == pytest.approx(0.8 * count)
        assert score.verified_yield.verified_correct == 0
        assert score.verified_yield.ungraded_possible == 0
        assert score.correctness.total == 0

    assert report.control.tickets == 3
    assert {arm: report.control.arms[arm].served for arm in three_arm.ARMS} == {
        "claude": 1, "cursor": 1, "gemini": 1,
    }
    assert report.conclusion.status == "insufficient-evidence"
    for treatment, comparison in report.comparisons.items():
        assert comparison.verdict == "inconclusive"
        assert {"provider-swap", "unexposed"} <= set(comparison.reasons)
        assert comparison.exposure[treatment].intended_service == 0
        assert comparison.exposure["claude"].intended_service == 30 * scale


def test_report_cli_reports_insufficient_evidence_on_synthetic_and_checks_frozen_digest(tmp_path):
    script = ROOT / "scripts/qa_three_arm_eval.py"
    budget = json.loads(subprocess.check_output(
        [sys.executable, "-B", script, "budget", "--synthetic", "--format", "json"],
        cwd=tmp_path, text=True,
    ))
    matched = json.loads(subprocess.check_output(
        [sys.executable, "-B", script, "report", "--synthetic", "--frozen-digest", budget["criteria_digest"],
         "--format", "json"],
        cwd=tmp_path, text=True,
    ))
    mismatched = json.loads(subprocess.check_output(
        [sys.executable, "-B", script, "report", "--synthetic", "--frozen-digest", "0" * 64, "--format", "json"],
        cwd=tmp_path, text=True,
    ))

    assert matched["conclusion"]["status"] == "insufficient-evidence"
    assert "criteria-mismatch" not in matched["conclusion"]["reasons"]
    assert "criteria-mismatch" in mismatched["conclusion"]["reasons"]


@pytest.mark.parametrize("edit, message", [
    (lambda c: c.update(control="codex"), "control"),
    (lambda c: c.update(treatments=["cursor", "claude"]), "treatments"),
    (lambda c: c.update(family_alpha=1.0), "family_alpha"),
    (lambda c: c.update(primary_outcome="pass_rate"), "primary_outcome"),
    (lambda c: c.update(secondary_outcomes=["bogus"]), "secondary_outcomes"),
    (lambda c: c.update(ticket_budget_per_arm=10), "prospective sample budget"),
])
def test_rejects_invalid_frozen_criteria(edit, message):
    raw = three_arm.synthetic_cohort()
    edit(raw["criteria"])
    with pytest.raises(ValueError, match=message):
        three_arm.cohort_from_mapping(raw)


def _enumerated_coverage(total, per_arm, shares):
    from fractions import Fraction
    exact = [Fraction(share).limit_denominator(1000) for share in shares]
    coverage = Fraction(0)
    for first in range(per_arm, total + 1):
        for second in range(per_arm, total - first + 1):
            third = total - first - second
            if third >= per_arm:
                ways = math.factorial(total) // (math.factorial(first) * math.factorial(second) * math.factorial(third))
                coverage += ways * exact[0] ** first * exact[1] ** second * exact[2] ** third
    return float(coverage)


@pytest.mark.parametrize("shares", [(0.5, 0.3, 0.2), (0.2, 0.5, 0.3), (0.3, 0.2, 0.5), (0.6, 0.2, 0.2), (0.1, 0.1, 0.8)])
@pytest.mark.parametrize("per_arm", [1, 2, 4])
def test_joint_assignment_coverage_matches_exact_enumeration(shares, per_arm):
    for total in range(0, 3 * per_arm + 15):
        expected = _enumerated_coverage(total, per_arm, shares)
        assert three_arm.joint_assignment_coverage(total, per_arm, shares) == pytest.approx(expected, abs=1e-12)


def _rational_enumeration(total, per_arm, shares):
    from fractions import Fraction
    exact = [Fraction(repr(share)) for share in shares]
    exact = [share / sum(exact) for share in exact]
    return sum(
        Fraction(math.factorial(total), math.factorial(a) * math.factorial(b) * math.factorial(total - a - b))
        * exact[0] ** a * exact[1] ** b * exact[2] ** (total - a - b)
        for a in range(per_arm, total + 1) for b in range(per_arm, total - a + 1) if total - a - b >= per_arm
    )


@pytest.mark.parametrize("shares", [(0.25, 0.25, 0.5), (0.4, 0.3, 0.3), (0.1, 0.7, 0.2), (1 / 3, 1 / 3, 1 / 3)])
@pytest.mark.parametrize("per_arm", [1, 2, 3])
def test_exact_joint_assignment_coverage_equals_rational_enumeration(shares, per_arm):
    for total in range(0, 3 * per_arm + 10):
        assert three_arm.exact_joint_assignment_coverage(total, per_arm, shares) == _rational_enumeration(
            total, per_arm, shares,
        )


def test_coverage_search_settles_close_calls_exactly():
    from fractions import Fraction
    assert three_arm.joint_assignment_coverage(4, 1, (0.25, 0.25, 0.5)) < 0.375
    assert three_arm.exact_joint_assignment_coverage(4, 1, (0.25, 0.25, 0.5)) == Fraction(96, 256)
    assert three_arm._tickets_for_coverage(1, (0.25, 0.25, 0.5), 0.375, 4) == 4
    assert three_arm._tickets_for_coverage(1, (0.25, 0.25, 0.5), 0.3750001, 4) == 5

    target = 0.99999999999
    coverage = three_arm.plan_budget(_synthetic_criteria(), target).assignment_coverage
    assert coverage.total_tickets_for_coverage_target == 1589
    assert three_arm.exact_joint_assignment_coverage(1588, 356, (0.4, 0.3, 0.3)) < Fraction(repr(target))
    assert three_arm.exact_joint_assignment_coverage(1589, 356, (0.4, 0.3, 0.3)) >= Fraction(repr(target))


def test_coverage_withholds_a_minimum_it_cannot_verify_exactly():
    shares = {"cursor": 0.98, "claude": 0.01, "gemini": 0.01}
    criteria = _synthetic_criteria(target_shares=shares, ticket_budget_per_arm=None)
    near = three_arm.joint_assignment_coverage(39362, 356, (0.98, 0.01, 0.01))

    coverage = three_arm.plan_budget(criteria, near).assignment_coverage

    assert 39362 > three_arm.MAX_EXACT_VERIFIED_TICKETS
    assert coverage.total_tickets_for_coverage_target is None
    assert coverage.unavailable == "close-call-beyond-exact-verification-limit"
    assert three_arm.plan_budget(criteria, 0.95).assignment_coverage.total_tickets_for_coverage_target == 39362


def _synthetic_criteria(**overrides):
    return three_arm.criteria_from_mapping(dict(three_arm.synthetic_cohort()["criteria"], **overrides))


def test_nominal_40_30_30_volume_covers_all_arms_only_a_fifth_of_the_time():
    criteria = _synthetic_criteria()
    budget = three_arm.sample_budget(criteria)

    plan = three_arm.plan_budget(criteria, coverage_target=0.95)
    coverage = plan.assignment_coverage

    assert (plan.tickets_per_arm, plan.total_tickets) == (356, 1187)
    assert {f: getattr(plan, f) for f in three_arm.TrialBudget.__dataclass_fields__} == budget.__dict__
    assert coverage.target_shares == {"claude": 0.3, "cursor": 0.4, "gemini": 0.3}
    assert (coverage.tickets_per_arm, coverage.nominal_total_tickets) == (356, 1187)
    assert coverage.nominal_joint_coverage == pytest.approx(0.1933, abs=5e-5)
    assert coverage.total_tickets_for_coverage_target == 1292
    assert three_arm.joint_assignment_coverage(1291, 356, (0.4, 0.3, 0.3)) < 0.95
    assert three_arm.joint_assignment_coverage(1292, 356, (0.4, 0.3, 0.3)) >= 0.95
    assert coverage.estimate == "conditional-forecast"
    assert coverage.method == "exact-multinomial"
    assert set(coverage.distinct_from) == {"statistical-power", "actual-service", "grading", "authorization"}
    assert coverage.assumptions
    assert coverage.unavailable is None


def test_budget_cli_adds_coverage_without_changing_the_frozen_budget_or_digest(tmp_path):
    script = ROOT / "scripts/qa_three_arm_eval.py"

    def budget(*extra):
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", script, "budget", "--synthetic", *extra, "--format", "json"], cwd=tmp_path, text=True,
        ))

    plain, targeted = budget(), budget("--coverage-target", "0.95")
    coverage = targeted.pop("assignment_coverage")

    assert plain.pop("assignment_coverage")["total_tickets_for_coverage_target"] is None
    assert plain == targeted
    assert targeted["criteria_digest"] == format_criteria_digest(three_arm.criteria_digest(_synthetic_criteria()))
    assert (targeted["tickets_per_arm"], targeted["total_tickets"]) == (356, 1187)
    assert (coverage["coverage_target"], coverage["total_tickets_for_coverage_target"]) == (0.95, 1292)
    assert "criteria_digest" not in coverage

    report = json.loads(subprocess.check_output(
        [sys.executable, "-B", script, "report", "--synthetic", "--frozen-digest", targeted["criteria_digest"],
         "--format", "json"],
        cwd=tmp_path, text=True,
    ))
    assert "assignment_coverage" not in report["budget"]
    assert "criteria-mismatch" not in report["conclusion"]["reasons"]

    rejected = subprocess.run(
        [sys.executable, "-B", script, "budget", "--synthetic", "--coverage-target", "1", "--format", "json"],
        cwd=tmp_path, text=True, capture_output=True,
    )
    assert rejected.returncode == 2


@pytest.mark.parametrize("order", [("cursor", "claude", "gemini"), ("claude", "gemini", "cursor"), ("gemini", "cursor", "claude")])
def test_coverage_is_invariant_to_which_arm_holds_each_share(order):
    shares = dict(zip(order, (0.5, 0.3, 0.2)))
    plan = three_arm.plan_budget(_synthetic_criteria(target_shares=shares, ticket_budget_per_arm=None), coverage_target=0.9)
    baseline = three_arm.plan_budget(
        _synthetic_criteria(target_shares={"cursor": 0.5, "claude": 0.3, "gemini": 0.2}, ticket_budget_per_arm=None),
        coverage_target=0.9,
    )

    assert plan.assignment_coverage.target_shares == shares
    assert plan.assignment_coverage.nominal_joint_coverage == pytest.approx(
        baseline.assignment_coverage.nominal_joint_coverage, abs=1e-12,
    )
    assert plan.assignment_coverage.total_tickets_for_coverage_target == (
        baseline.assignment_coverage.total_tickets_for_coverage_target
    )


@pytest.mark.parametrize("shares, target", [
    ({"cursor": 0.98, "claude": 0.01, "gemini": 0.01}, 0.95),
    ({"cursor": 0.998, "claude": 0.001, "gemini": 0.001}, 0.95),
    ({"cursor": 1 / 3, "claude": 1 / 3, "gemini": 1 / 3}, 0.999999),
    ({"cursor": 1 / 3, "claude": 1 / 3, "gemini": 1 / 3}, 1e-9),
])
def test_coverage_stays_bounded_at_extreme_inputs(shares, target):
    from fractions import Fraction
    plan = three_arm.plan_budget(_synthetic_criteria(target_shares=shares, ticket_budget_per_arm=None), target)
    coverage = plan.assignment_coverage

    if coverage.nominal_total_tickets > three_arm.MAX_ENUMERATED_TICKETS:
        assert (coverage.nominal_joint_coverage, coverage.total_tickets_for_coverage_target) == (None, None)
        assert coverage.unavailable == "beyond-exact-enumeration-limit"
        return
    assert 0 <= coverage.nominal_joint_coverage <= 1
    volume = coverage.total_tickets_for_coverage_target
    assert 3 * plan.tickets_per_arm <= volume <= three_arm.MAX_ENUMERATED_TICKETS
    shares_in_order = tuple(shares.values())
    if volume <= three_arm.MAX_EXACT_VERIFIED_TICKETS:
        exact_target = Fraction(repr(target))
        assert three_arm.exact_joint_assignment_coverage(volume, plan.tickets_per_arm, shares_in_order) >= exact_target
        if volume > 3 * plan.tickets_per_arm:
            below = three_arm.exact_joint_assignment_coverage(volume - 1, plan.tickets_per_arm, shares_in_order)
            assert below < exact_target
    else:
        assert three_arm.joint_assignment_coverage(volume, plan.tickets_per_arm, shares_in_order) >= target
        assert three_arm.joint_assignment_coverage(volume - 1, plan.tickets_per_arm, shares_in_order) < target


def test_coverage_normalizes_shares_that_sum_just_short_of_one():
    from fractions import Fraction
    shares = {"claude": 0.998383329, "cursor": 0.000808335, "gemini": 0.000808335}
    criteria = _synthetic_criteria(target_shares=shares, ticket_budget_per_arm=None, mean_cluster_size=400)
    in_order = tuple(shares.values())

    plan = three_arm.plan_budget(criteria, 0.95)

    assert plan.tickets_per_arm == 1
    assert plan.assignment_coverage.target_shares == shares
    assert plan.assignment_coverage.total_tickets_for_coverage_target == 4547
    assert three_arm.exact_joint_assignment_coverage(4546, 1, in_order) < Fraction(95, 100)
    assert three_arm.exact_joint_assignment_coverage(4547, 1, in_order) >= Fraction(95, 100)
    assert three_arm.joint_assignment_coverage(4546, 1, in_order) < 0.95
    assert three_arm.joint_assignment_coverage(4547, 1, in_order) >= 0.95


def test_neither_a_forecast_nor_extra_tickets_can_satisfy_an_arm_below_its_minimum():
    raw = _powered_cohort()
    criteria = three_arm.criteria_from_mapping(raw["criteria"])
    plan = three_arm.plan_budget(criteria, coverage_target=0.99)
    frozen = three_arm.decide(three_arm.cohort_from_mapping(raw))
    assert three_arm.decide(three_arm.cohort_from_mapping(copy.deepcopy(raw))) == frozen

    short = plan.tickets_per_arm - 1
    claude = _live(raw, "claude")
    raw["tickets"] = [t for t in raw["tickets"] if t not in claude[short:]]
    extra = plan.assignment_coverage.total_tickets_for_coverage_target
    for index in range(extra):
        raw["tickets"].append(_judged(f"extra-cursor-{index:04d}", "cursor", True, "FAIL"))

    report = three_arm.decide(three_arm.cohort_from_mapping(raw), frozen_digest=plan.criteria_digest)

    assert report.live.tickets > extra
    assert report.criteria_digest == plan.criteria_digest
    assert report.budget == three_arm.sample_budget(criteria)
    assert report.conclusion.status == "insufficient-evidence"
    for comparison in report.comparisons.values():
        assert comparison.verdict == "inconclusive"
        assert "under-budget" in comparison.reasons
