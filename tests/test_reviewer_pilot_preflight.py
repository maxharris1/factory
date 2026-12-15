import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from scripts import reviewer_pilot_preflight, route_trial_report as rtr
from tests.test_experiment_score import _cheaper
from tests.test_experiment_spec import _valid_mapping
from tests.test_review_cohort import PROJECT, _add_jobs, recorded as recorded
from tests.test_reviewer_pilot import (
    _production, inputs as inputs, no_worker_calls as no_worker_calls, paired as paired, spec as spec,
)
from tests.test_route_trial_report import B, DAY, ESTABLISHED, INCUMBENT, _cohort, _evidence, _spec, _unit

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/reviewer_pilot_preflight.py"
CODEX = "codex/gpt-5"
CLAUDE = "claude/claude-opus-4-6"


def _run(tmp_path, inputs, outcomes, judgments):
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))
    return subprocess.check_output([
        sys.executable, SCRIPT, *inputs[:-2], "--outcomes", source, "--judgments", labels,
    ], text=True, stderr=subprocess.PIPE)


def test_reconciliation_counts_each_exclusion_once(tmp_path, inputs, recorded, spec):
    head = recorded[0]["events"][-1]["head"]
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        for ticket in range(10, 20):
            _add_jobs(db, str(ticket), head, head, ticket_type=None if ticket == 10 else "feature")
            recorded.append({**recorded[0], "work": f"{PROJECT}#{ticket}", "initiative_id": str(ticket)})
    (tmp_path / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in recorded))
    outcomes, judgments = _production(spec, {str(i): CODEX for i in range(7, 20)})
    for row in outcomes["rows"]:
        match row["work_key"]:
            case "8":
                row.pop("model_version", None)
                row.pop("prompt_version", None)
            case "9":
                row["prompt_version"] = "unknown"
            case "11":
                row["attempt"] = 2
            case "12":
                row["builder_family"] = "anthropic"
            case "13":
                row["role"] = "builder"
            case "14" if "executed_route" in row:
                row["executed_route"] = CLAUDE
            case "15":
                row.pop("executed_route", None)
                row["bot"] = "codex-bot"
            case "16":
                row.pop("first_review_verdict", None)
    judgments[17 - 7]["family"] = "openai"
    outcomes["post_ship"][18 - 7]["shipped_at"] = B + 59 * DAY

    output = _run(tmp_path, inputs, outcomes, judgments)
    report = json.loads(output)
    assert report["applied"] is False
    assert report["scope"] == {"project": PROJECT, "role": "reviewer", "risk": "low", "work_type": "feature"}
    assert report["reconciliation"]["exclusions"] == {
        "missing-type": 1, "missing-model-version": 1, "missing-prompt-version": 1,
        "sibling": 1, "retry": 1, "same-family": 1, "role-mismatch": 1, "fallback": 1,
        "unverified-execution": 1, "unresolved-review": 1, "missing-judgment": 1, "immature-outcome": 1,
    }
    assert report["reconciliation"]["funnel"] == {
        "candidates": 13, "eligible_intake": 11, "independent_assignments": 6, "no_fallback": 5,
        "verified_execution": 4, "resolved_review": 3, "independent_judgment": 2, "mature_outcome": 1,
    }
    assert not (tmp_path / "pilot").exists()
    for rows in (outcomes["rows"], outcomes["post_ship"], judgments):
        rows.reverse()
    assert _run(tmp_path, inputs, outcomes, judgments) == output
    print(json.dumps(report["reconciliation"], sort_keys=True))


def test_builder_filters_but_never_compares(tmp_path, inputs, spec):
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("UPDATE job_exposure SET harness='claude' WHERE job_id='8-review-1'")
        db.execute("UPDATE job_exposure SET harness='codex' WHERE job_id LIKE '9-build-%'")
    outcomes, judgments = _production(spec, {"8": CLAUDE, "9": CLAUDE})
    outcomes["rows"].append({**outcomes["rows"][1], "role": "builder", "executed_route": "gemini/pro"})
    result = json.loads(_run(tmp_path, inputs, outcomes, judgments))["reconciliation"]
    assert result["exclusions"]["same-family"] == 1
    assert result["funnel"]["independent_assignments"] == result["funnel"]["mature_outcome"] == 1
    assert result["exclusions"]["fallback"] == 0

    spec["role"] = "builder"
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    with pytest.raises(subprocess.CalledProcessError) as error:
        _run(tmp_path, inputs, outcomes, judgments)
    assert error.value.returncode == 2
    assert "pilot requires low-risk Factory feature reviews" in error.value.stderr


def test_retry_cannot_supply_first_execution_or_verdict(tmp_path, inputs, spec):
    outcomes, judgments = _production(spec, {"8": CODEX, "9": CODEX})
    outcomes["rows"].extend({**row, "attempt": 2, "attempt_id": "retry"} for row in outcomes["rows"][:2])
    outcomes["rows"][1].pop("executed_route")
    outcomes["rows"][3].pop("first_review_verdict")
    outcomes["rows"].append({**outcomes["rows"][3], "work_kind": "retry", "first_review_verdict": "approve"})
    result = json.loads(_run(tmp_path, inputs, outcomes, judgments))["reconciliation"]
    assert result["exclusions"]["retry"] == 2
    assert result["exclusions"]["unverified-execution"] == result["exclusions"]["unresolved-review"] == 1
    assert result["funnel"]["independent_assignments"] == 2
    assert result["funnel"]["resolved_review"] == 0


def test_bot_name_and_route_claim_cannot_replace_snapshot_exposure(tmp_path, inputs, spec):
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("DELETE FROM job_exposure WHERE job_id='8-review-1'")
        db.execute("UPDATE jobs SET detail=? WHERE ticket_id='9' AND action='build'",
                   (json.dumps({"ticket_type": "bug-fix"}),))
    outcomes, judgments = _production(spec, {"8": CLAUDE, "9": CODEX})
    result = json.loads(_run(tmp_path, inputs, outcomes, judgments))["reconciliation"]
    assert result["exclusions"]["type-not-eligible"] == 1
    assert result["exclusions"]["missing-type"] == 0
    assert result["exclusions"]["unverified-execution"] == 1
    assert result["funnel"]["verified_execution"] == 0


def test_outcome_siblings_cannot_supply_each_others_evidence(tmp_path, inputs, spec):
    outcomes, judgments = _production(spec, {"8": CODEX, "9": CODEX})
    for row in outcomes["rows"]:
        row.update(initiative_id="shared")
    outcomes["post_ship"].pop(0)
    result = json.loads(_run(tmp_path, inputs, outcomes, judgments[:1]))["reconciliation"]
    assert result["exclusions"]["sibling"] == 2
    assert result["funnel"]["independent_assignments"] == 1
    assert result["funnel"]["mature_outcome"] == 0


def test_assignment_pin_and_execution_must_describe_the_same_review(tmp_path, inputs, spec):
    outcomes, judgments = _production(spec, {"8": CODEX, "9": CODEX})
    outcomes["rows"][1]["model_version"] = "different"
    outcomes["rows"][3]["executed"] = False
    result = json.loads(_run(tmp_path, inputs, outcomes, judgments))["reconciliation"]
    assert result["exclusions"]["unverified-execution"] == 2
    assert result["funnel"]["verified_execution"] == 0


def test_excludes_unassigned_and_unpinned_work_before_counting_assignments(tmp_path, inputs, spec):
    outcomes, judgments = _production(spec, {"8": CODEX})
    outcomes["rows"][0]["prompt_version"] = "p2"
    result = json.loads(_run(tmp_path, inputs, outcomes, judgments))["reconciliation"]
    assert result["exclusions"]["missing-assignment"] == result["exclusions"]["unpinned-assignment"] == 1
    assert result["funnel"]["eligible_intake"] == 2
    assert result["funnel"]["independent_assignments"] == 0


def test_replays_existing_pin_without_writing_or_starting_workers(tmp_path, inputs, spec, capsys, no_worker_calls):
    from scripts import reviewer_pilot, reviewer_pilot_preflight

    assert reviewer_pilot.main(inputs) == 0
    plan = json.loads(capsys.readouterr().out)
    private = tmp_path / "pilot"
    before = {p: p.read_bytes() for p in private.iterdir()}
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text('{"rows":[]}')
    labels.write_text("")
    args = [*inputs, "--outcomes", str(source), "--judgments", str(labels)]
    assert reviewer_pilot_preflight.main(args) == 0
    assert json.loads(capsys.readouterr().out)["plan_sha256"] == plan["plan_sha256"]
    spec["independent_units"] += 1
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    with pytest.raises(SystemExit):
        reviewer_pilot_preflight.main(args)
    assert "plan changed" in capsys.readouterr().err
    assert {p: p.read_bytes() for p in private.iterdir()} == before


def test_repeated_first_review_cannot_resolve_conflicting_evidence(tmp_path, inputs, spec):
    outcomes, judgments = _production(spec, {"8": CODEX, "9": CODEX})
    outcomes["rows"].append({**outcomes["rows"][1], "first_review_verdict": "revise", "attempt_id": "other"})
    outcomes["rows"][3]["fallback"] = True
    result = json.loads(_run(tmp_path, inputs, outcomes, judgments))["reconciliation"]
    assert result["exclusions"]["fallback"] == 1
    assert result["exclusions"]["retry"] == 1
    assert result["funnel"]["mature_outcome"] == 0


def test_paired_win_warrants_only_a_primary_trial():
    shadow = _valid_mapping(mode="replay")
    shadow["sample_rule"]["min_units_per_arm"] = 5
    shadow["primary_outcome"].update(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    spec_raw = _spec(shadow_experiment=shadow)
    report = rtr.build(spec_raw, {"shadow_pairs": _cheaper()})
    result = reviewer_pilot_preflight.decision(report, rtr.parse_spec(spec_raw))

    assert result["applied"] is False
    assert result["recommendation"] == "withhold"
    assert result["reasons"] == report["reasons"]
    assert "missing-evidence:intake" in result["reasons"]
    assert result["promotion_rehearsal"] is None
    assert result["identical_case"]["kind"] == "identical-case"
    assert result["identical_case"]["verdict"] == "retain"
    assert result["identical_case"]["warrants"] == "primary-trial"
    assert result["identical_case"]["supports_promotion"] is False
    assert result["identical_case"]["changes_mix"] is False

    inconclusive = rtr.build(spec_raw, {"shadow_pairs": []})
    inconclusive_result = reviewer_pilot_preflight.decision(inconclusive, rtr.parse_spec(spec_raw))
    assert inconclusive_result["identical_case"]["warrants"] is None
    assert inconclusive_result["identical_case"]["supports_promotion"] is False
    assert inconclusive_result["promotion_rehearsal"] is None


def test_promotion_rehearsal_names_new_incumbent_and_rollback():
    shadow = _valid_mapping(mode="replay")
    shadow["sample_rule"]["min_units_per_arm"] = 5
    shadow["primary_outcome"].update(metric="cost_usd", direction="lower", minimum_effect=0.25, unit="usd")
    spec_raw = _spec(shadow_experiment=shadow)
    evidence = {**_evidence(*_cohort()), "shadow_pairs": _cheaper()}
    report = rtr.build(spec_raw, evidence)
    result = reviewer_pilot_preflight.decision(report, rtr.parse_spec(spec_raw))

    assert result["applied"] is False
    assert result["recommendation"] == "propose-mix"
    assert result["reasons"] == []
    assert result["identical_case"]["warrants"] == "primary-trial"
    assert result["identical_case"]["supports_promotion"] is False
    assert result["identical_case"]["changes_mix"] is False

    rehearsal = result["promotion_rehearsal"]
    assert rehearsal is not None
    assert rehearsal["applied"] is False
    assert rehearsal["proposed_incumbent"] == ESTABLISHED
    assert rehearsal["prior_incumbent"] == INCUMBENT
    assert rehearsal["rollback"] == {
        "route": INCUMBENT,
        "comparison": f"{INCUMBENT}|m1|p1",
        "target": INCUMBENT,
        "procedure": spec_raw["rollback"]["procedure"],
    }
    assert rehearsal["planned"] == {"incumbent": 0.8, "established": 0.15, "new": 0.05}
    assert rehearsal["realized"]["incumbent"] == pytest.approx(0.8, abs=0.02)
    assert rehearsal["realized"]["established"] == pytest.approx(0.15, abs=0.02)
    assert rehearsal["realized"]["new"] == pytest.approx(0.05, abs=0.02)
    assert rehearsal["realized"]["unassigned"] == 0.0
    assert rehearsal["routes"][ESTABLISHED] > rehearsal["routes"][INCUMBENT]
    assert rehearsal["fallback"] == 0
    assert rehearsal["cross_family_violations"] == 0
    assert rehearsal["drift_exceeds"] == []
    assert rehearsal["feasible"] is True
    assert rehearsal["infeasible_reasons"] == []

    breach_report = rtr.build(spec_raw, _evidence(*_cohort(), _unit(ESTABLISHED, "miss", material=True)))
    breach = reviewer_pilot_preflight.decision(breach_report, rtr.parse_spec(spec_raw))
    assert breach["recommendation"] == "rollback"
    assert breach["promotion_rehearsal"] is None
    assert breach["reasons"] == [f"material-miss:{ESTABLISHED}"]

    tied_report = rtr.build(_spec(minimum_gain=0.15), _evidence(*_cohort(incumbent=(30, 0), established=(30, 0))))
    tied = reviewer_pilot_preflight.decision(tied_report, rtr.parse_spec(_spec(minimum_gain=0.15)))
    assert tied["recommendation"] == "keep-incumbent"
    assert tied["promotion_rehearsal"] is None
    assert tied["reasons"] == ["no-useful-gain"]


def test_promotion_rehearsal_reports_infeasible_shares_under_cross_family():
    spec_raw = _spec()
    incumbent_units = [
        _unit(INCUMBENT, f"inc-{i}", delivery="verified" if i < 15 else "lost", builder="claude")
        for i in range(30)
    ]
    challenger_units = [
        _unit(ESTABLISHED, f"est-{i}", delivery="verified" if i < 29 else "lost", builder="cursor/grok-4")
        for i in range(30)
    ]
    report = rtr.build(spec_raw, _evidence(*incumbent_units, *challenger_units))
    assert report["recommendation"] == "propose-mix", report["reasons"]

    result = reviewer_pilot_preflight.decision(report, rtr.parse_spec(spec_raw))
    rehearsal = result["promotion_rehearsal"]
    assert rehearsal is not None
    assert rehearsal["proposed_incumbent"] == ESTABLISHED
    assert rehearsal["rollback"]["route"] == INCUMBENT
    assert rehearsal["cross_family_violations"] == 0
    assert rehearsal["fallback"] > 0
    assert rehearsal["realized"]["incumbent"] == pytest.approx(0.4, abs=0.02)
    assert rehearsal["realized"]["established"] == pytest.approx(0.55, abs=0.02)
    assert set(rehearsal["drift_exceeds"]) == {"established", "incumbent"}
    assert rehearsal["feasible"] is False
    assert "drift-exceeds:incumbent" in rehearsal["infeasible_reasons"]
    assert "drift-exceeds:established" in rehearsal["infeasible_reasons"]

    unassigned_report = {
        **report,
        "units": [{**u, "builder_families": ["unknown"]} for u in report["units"]],
    }
    unassigned = reviewer_pilot_preflight.decision(unassigned_report, rtr.parse_spec(spec_raw))["promotion_rehearsal"]
    assert unassigned["realized"]["unassigned"] == 1.0
    assert unassigned["feasible"] is False
    assert "unassigned-units" in unassigned["infeasible_reasons"]


def test_preflight_cli_decision_preserves_private_dir_and_distinguishes_shadow_from_promotion(
    tmp_path, inputs, paired, no_worker_calls,
):
    outcomes, judgments = paired
    for row in outcomes["rows"]:
        row.pop("assigned_route", None)
    private = tmp_path / "pilot"
    before = {p: p.read_bytes() for p in private.iterdir()}
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))

    output = subprocess.check_output([
        sys.executable, SCRIPT, *inputs, "--outcomes", source, "--judgments", labels,
    ], text=True, stderr=subprocess.PIPE)
    report = json.loads(output)

    assert {p: p.read_bytes() for p in private.iterdir()} == before
    assert report["applied"] is False
    dec = report["decision"]
    assert dec["applied"] is False
    assert dec["recommendation"] == "withhold"
    assert "missing-evidence:intake" in dec["reasons"]
    assert dec["promotion_rehearsal"] is None
    assert dec["identical_case"]["kind"] == "identical-case"
    assert dec["identical_case"]["pairs"] == 2
    assert dec["identical_case"]["supports_promotion"] is False
    assert dec["identical_case"]["changes_mix"] is False
    print(json.dumps(dec, sort_keys=True))


def _qualifying_production(tmp_path, recorded, spec, *, claude_count=30):
    from lib import reviewer_pilot

    head = recorded[0]["events"][-1]["head"]
    spec["mix"] = {"incumbent": 0.8, "established": 0.2, "new": 0.0}
    tickets = {str(i): CODEX if i < 30 else CLAUDE for i in range(30 + claude_count)}
    history_rows = []
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("DELETE FROM jobs")
        db.execute("DELETE FROM job_exposure")
        for ticket, route in tickets.items():
            _add_jobs(db, ticket, head, head)
            if route == CLAUDE:
                db.execute("UPDATE job_exposure SET harness='claude' WHERE job_id=?", (f"{ticket}-review-1",))
            history_rows.append({**recorded[0], "work": f"{PROJECT}#{ticket}", "initiative_id": f"init-{ticket}"})
    (tmp_path / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in history_rows))
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    parsed = rtr.parse_spec(spec)
    private = tmp_path / "pilot"
    reviewer_pilot.preview(
        parsed, db=tmp_path / "snapshot.db", history=tmp_path / "history.jsonl",
        checkout=tmp_path / "checkout", max_cost_usd=0.5,
    ).pin(private)
    outcomes, judgments = _production(spec, tickets)
    for row in outcomes["rows"]:
        if row["status"] == "complete" and int(row["work_key"]) < 15:
            row["status"] = "failed"
    outcomes["post_ship"] = outcomes["post_ship"][15:]
    return parsed, private, outcomes, judgments


def test_preflight_promotes_qualifying_production_without_applying(
    tmp_path, inputs, recorded, spec, no_worker_calls,
):
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec)
    before = {p: p.read_bytes() for p in private.iterdir()}

    for priv in (None, private):
        report = reviewer_pilot_preflight.preflight(
            parsed, db=tmp_path / "snapshot.db", history=tmp_path / "history.jsonl",
            checkout=tmp_path / "checkout", max_cost_usd=0.5,
            outcomes=outcomes, judgments=judgments, private=priv,
        )
        rehearsal = report["decision"]["promotion_rehearsal"]
        assert report["applied"] is False
        assert report["reconciliation"]["funnel"]["mature_outcome"] == 60
        assert report["decision"]["recommendation"] == "propose-mix"
        assert rehearsal["proposed_incumbent"] == CLAUDE
        assert rehearsal["rollback"]["route"] == CODEX
        assert rehearsal["feasible"] is True
        assert rehearsal["routes"][CLAUDE] > rehearsal["routes"][CODEX]
    assert {p: p.read_bytes() for p in private.iterdir()} == before


def test_preflight_withholds_same_family_challenger_in_both_modes(
    tmp_path, inputs, recorded, spec, no_worker_calls,
):
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec)
    for row in outcomes["rows"]:
        if row.get("executed_route") == CLAUDE:
            row["builder_family"] = "anthropic"
    before = {p: p.read_bytes() for p in private.iterdir()}
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))

    for cli_args in (inputs[:-2], inputs):
        report = json.loads(subprocess.check_output([
            sys.executable, SCRIPT, *cli_args, "--outcomes", source, "--judgments", labels,
        ], text=True, stderr=subprocess.PIPE))
        assert report["reconciliation"]["exclusions"]["same-family"] == 30
        assert report["reconciliation"]["funnel"]["mature_outcome"] == 30
        assert report["decision"]["recommendation"] == "withhold"
        assert f"insufficient-independent-units:{CLAUDE}" in report["decision"]["reasons"]
        assert report["decision"]["promotion_rehearsal"] is None
    assert {p: p.read_bytes() for p in private.iterdir()} == before


@pytest.mark.parametrize(("mutation", "expected_exclusion"), [
    ({"fallback": True}, "fallback"),
    ({"executed_route": CODEX}, "fallback"),
    ({"executed": False}, "unverified-execution"),
    ({"missing_execution": True}, "unverified-execution"),
])
def test_preflight_withholds_fallback_and_unverified_challengers_in_both_modes(
    tmp_path, inputs, recorded, spec, no_worker_calls, mutation, expected_exclusion,
):
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec)
    for row in outcomes["rows"]:
        if row.get("executed_route") == CLAUDE:
            row.update(mutation)

    for priv in (None, private):
        report = reviewer_pilot_preflight.preflight(
            parsed, db=tmp_path / "snapshot.db", history=tmp_path / "history.jsonl",
            checkout=tmp_path / "checkout", max_cost_usd=0.5,
            outcomes=outcomes, judgments=judgments, private=priv,
        )
        assert report["reconciliation"]["exclusions"][expected_exclusion] == 30
        assert report["reconciliation"]["funnel"]["mature_outcome"] == 30
        assert report["decision"]["recommendation"] == "withhold"
        assert "disjoint-evidence" not in report["decision"]["reasons"]
        assert f"insufficient-independent-units:{CLAUDE}" in report["decision"]["reasons"]
        assert report["decision"]["promotion_rehearsal"] is None


@pytest.mark.parametrize(("mutation", "expected_exclusion"), [
    ({"fallback": True}, "fallback"),
    ({"executed": False}, "unverified-execution"),
])
def test_preflight_excludes_single_ineligible_unit_without_disjoint_evidence(
    tmp_path, inputs, recorded, spec, no_worker_calls, mutation, expected_exclusion,
):
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec, claude_count=31)
    for row in outcomes["rows"]:
        if row["work_key"] == "60" and row.get("executed_route") == CLAUDE:
            row.update(mutation)

    for priv in (None, private):
        report = reviewer_pilot_preflight.preflight(
            parsed, db=tmp_path / "snapshot.db", history=tmp_path / "history.jsonl",
            checkout=tmp_path / "checkout", max_cost_usd=0.5,
            outcomes=outcomes, judgments=judgments, private=priv,
        )
        assert report["reconciliation"]["exclusions"][expected_exclusion] == 1
        assert report["reconciliation"]["funnel"]["mature_outcome"] == 60
        assert report["decision"]["recommendation"] == "propose-mix"
        assert report["decision"]["promotion_rehearsal"]["proposed_incumbent"] == CLAUDE
        assert report["decision"]["promotion_rehearsal"]["feasible"] is True


@pytest.mark.parametrize("mutation", [
    {"disposition": "unadjudicated"},
    {"verdict": "block", "disposition": "false-approval", "material_miss": False},
])
def test_preflight_cli_rejects_unadjudicated_and_inconsistent_dispositions_in_both_modes(
    tmp_path, inputs, recorded, spec, no_worker_calls, mutation,
):
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec)
    judgments[-1].update(mutation)
    before = {p: p.read_bytes() for p in private.iterdir()}
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))

    for cli_args in (inputs[:-2], inputs):
        done = subprocess.run([
            sys.executable, SCRIPT, *cli_args, "--outcomes", source, "--judgments", labels,
        ], capture_output=True, text=True)
        assert done.returncode == 2
        assert "inconsistent judgment disposition" in done.stderr
    assert {p: p.read_bytes() for p in private.iterdir()} == before


def test_preflight_enforces_judgment_disposition_contract_across_all_paths(
    tmp_path, inputs, recorded, spec, no_worker_calls,
):
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec)
    kwargs = dict(
        db=tmp_path / "snapshot.db", history=tmp_path / "history.jsonl",
        checkout=tmp_path / "checkout", max_cost_usd=0.5,
    )

    cases = [
        ([{**row} if i < len(judgments) - 1 else {k: v for k, v in row.items() if k != "disposition"}
          for i, row in enumerate(judgments)], "inconsistent judgment disposition"),
        ([*judgments[:-1], {**judgments[-1], "verdict": "block", "disposition": "correct", "material_miss": False}],
         "inconsistent judgment disposition"),
        ([*judgments[:-1], {**judgments[-1], "material_miss": "false"}],
         "invalid judgment verdict or material miss"),
        ([*judgments, dict(judgments[-1])], "duplicate judgment"),
    ]
    for mutated_judgments, expected_error in cases:
        for priv in (None, private):
            with pytest.raises(ValueError, match=expected_error):
                reviewer_pilot_preflight.preflight(
                    parsed, outcomes=outcomes, judgments=mutated_judgments, private=priv, **kwargs,
                )

    for priv in (None, private):
        withheld = reviewer_pilot_preflight.preflight(
            parsed, outcomes=outcomes, judgments=judgments[:-1], private=priv, **kwargs,
        )
        assert withheld["reconciliation"]["exclusions"]["missing-judgment"] == 1
        assert withheld["reconciliation"]["funnel"]["independent_judgment"] == 59
        assert withheld["decision"]["recommendation"] == "withhold"
        assert "missing-evidence:independent_judgment" in withheld["decision"]["reasons"]
        assert f"insufficient-independent-units:{CLAUDE}" in withheld["decision"]["reasons"]
        assert withheld["decision"]["promotion_rehearsal"] is None

    miss_judgments = [
        *judgments[:-1],
        {**judgments[-1], "verdict": "block", "disposition": "false-approval", "material_miss": True},
    ]
    for priv in (None, private):
        rolled_back = reviewer_pilot_preflight.preflight(
            parsed, outcomes=outcomes, judgments=miss_judgments, private=priv, **kwargs,
        )
        assert rolled_back["decision"]["recommendation"] == "rollback"
        assert rolled_back["decision"]["reasons"] == [f"material-miss:{CLAUDE}"]
        assert rolled_back["decision"]["promotion_rehearsal"] is None

    revise_outcomes = {
        **outcomes,
        "rows": [
            {**row, "first_review_verdict": "revise"}
            if row["work_key"] == "59" and "first_review_verdict" in row else row
            for row in outcomes["rows"]
        ],
    }
    for priv in (None, private):
        with pytest.raises(ValueError, match="inconsistent judgment disposition"):
            reviewer_pilot_preflight.preflight(
                parsed, outcomes=revise_outcomes, judgments=judgments, private=priv, **kwargs,
            )
    false_block_judgments = [*judgments[:-1], {**judgments[-1], "disposition": "false-block"}]
    for priv in (None, private):
        valid = reviewer_pilot_preflight.preflight(
            parsed, outcomes=revise_outcomes, judgments=false_block_judgments, private=priv, **kwargs,
        )
        assert valid["decision"]["recommendation"] == "propose-mix"
        assert valid["decision"]["promotion_rehearsal"]["proposed_incumbent"] == CLAUDE
        assert valid["decision"]["promotion_rehearsal"]["feasible"] is True
