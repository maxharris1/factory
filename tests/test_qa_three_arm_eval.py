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
    assert json.loads(synthetic)["live"]["arms"]["cursor"]["fallbacks"] == 1
