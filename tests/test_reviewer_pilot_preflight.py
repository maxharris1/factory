import copy
import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from scripts import reviewer_pilot_preflight, route_trial_report
from tests.test_experiment_score import _cheaper
from tests.test_experiment_spec import _valid_mapping
from tests.test_review_cohort import PROJECT, _add_jobs, recorded as recorded
from tests.test_reviewer_pilot import (
    _events, _production, inputs as inputs, no_worker_calls as no_worker_calls, paired as paired, spec as spec,
)
from tests.test_route_trial_report import B, DAY, ESTABLISHED, INCUMBENT, _cohort, _evidence, _spec, _unit

rtr = route_trial_report

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/reviewer_pilot_preflight.py"
CODEX = "codex/gpt-5"
CLAUDE = "claude/claude-opus-4-6"
NO_SHADOW_SALT = "no-shadow-62310"


def _run(tmp_path, inputs, outcomes, judgments, *, include_private=False):
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))
    cli_inputs = inputs if include_private else inputs[:-2]
    return subprocess.check_output([
        sys.executable, SCRIPT, *cli_inputs, "--outcomes", source, "--judgments", labels,
    ], text=True, stderr=subprocess.PIPE)


def _with_coverage_fields(outcomes, judgments, head, *, judged_at=B + 2, bind_head=True):
    for row in outcomes["rows"]:
        if row.get("first_review_verdict") is not None:
            row["reviewed_head"] = head
    for label in judgments:
        label["judged_at"] = judged_at
        if bind_head:
            label["reviewed_head"] = head
    return outcomes, judgments


def _rewrite_ledger(tmp_path, events):
    ledger = tmp_path / "pilot" / "ledger.jsonl"
    ledger.write_text("".join(json.dumps(e, sort_keys=True, separators=(",", ":")) + "\n" for e in events))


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


def test_no_call_export_end_to_end_reports_full_coverage(tmp_path, inputs, recorded, paired, capsys, no_worker_calls):
    head = recorded[0]["events"][-1]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)
    private = tmp_path / "pilot"
    before = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(private.iterdir())
    }
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))

    assert reviewer_pilot_preflight.main([*inputs, "--outcomes", str(source), "--judgments", str(labels)]) == 0
    in_process_output = capsys.readouterr().out
    report = json.loads(in_process_output)
    assert report["applied"] is False
    assert report["readiness"] == "ready"
    assert report["reasons"] == []
    cov = report["coverage"]
    assert cov["required"] == 2
    assert cov["complete"] == 2
    assert cov["production_comparisons"] == 2
    assert cov["shortfalls"] == {
        "future-evidence": 0, "missing-judgment": 0, "missing-revision": 0,
        "shadow-only": 0, "synthetic": 0, "wrong-head": 0,
    }
    assert cov["export"]["coverage"] == {
        "disagreements": {"required": 1, "judged": 1},
        "agreements": {"required": 1, "judged": 1},
    }
    assert cov["export"]["intake"] == 2
    assert cov["export"]["shadow_pairs"] == 2
    assert cov["report"]["rehearsal"]["complete"] == 2
    assert cov["report"]["identical_case"]["pairs"] == 2
    assert cov["report"]["applied"] is False
    assert {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(private.iterdir())
    } == before

    cli_output = _run(tmp_path, inputs, outcomes, judgments, include_private=True)
    assert cli_output == in_process_output
    for rows in (outcomes["rows"], outcomes["post_ship"], judgments):
        rows.reverse()
    assert _run(tmp_path, inputs, outcomes, judgments, include_private=True) == cli_output
    print(json.dumps({"readiness": report["readiness"], "reasons": report["reasons"], "coverage": cov}, sort_keys=True))


@pytest.mark.parametrize("scenario,shortfall", [
    ("wrong-head-review", "wrong-head"),
    ("wrong-head-ledger-input", "wrong-head"),
    ("missing-revision-head", "missing-revision"),
    ("missing-revision-ledger", "missing-revision"),
    ("future-row-at", "future-evidence"),
    ("future-shipped-at", "future-evidence"),
    ("future-judged-at", "future-evidence"),
    ("future-ledger-as-of", "future-evidence"),
    ("missing-judgment", "missing-judgment"),
    ("missing-judged-at", "missing-judgment"),
    ("non-independent-judgment", "missing-judgment"),
])
def test_withholds_on_wrong_head_missing_revision_or_future_evidence(
    tmp_path, inputs, spec, recorded, paired, scenario, shortfall,
):
    head = recorded[0]["events"][-1]["head"]
    stale = recorded[0]["events"][0]["head"]
    cutoff = route_trial_report.parse_spec(spec).cutoff
    outcomes, judgments = _with_coverage_fields(*paired, head)

    if scenario == "wrong-head-review":
        outcomes["rows"][1]["reviewed_head"] = stale
    elif scenario == "wrong-head-ledger-input":
        events = _events(tmp_path)
        events[-1]["record"]["input_sha256"] = "0" * 64
        _rewrite_ledger(tmp_path, events)
    elif scenario == "missing-revision-head":
        del outcomes["rows"][1]["reviewed_head"]
    elif scenario == "missing-revision-ledger":
        events = _events(tmp_path)
        _rewrite_ledger(tmp_path, events[:3])
    elif scenario == "future-row-at":
        outcomes["rows"][1]["at"] = cutoff + 1
    elif scenario == "future-shipped-at":
        outcomes["post_ship"][0]["shipped_at"] = cutoff + 1
    elif scenario == "future-judged-at":
        judgments[0]["judged_at"] = cutoff + 1
    elif scenario == "future-ledger-as-of":
        events = _events(tmp_path)
        events[-1]["record"]["as_of"] = cutoff + 1
        _rewrite_ledger(tmp_path, events)
    elif scenario == "missing-judgment":
        judgments.pop(0)
    elif scenario == "missing-judged-at":
        del judgments[0]["judged_at"]
    elif scenario == "non-independent-judgment":
        judgments[0]["family"] = "openai"

    report = json.loads(_run(tmp_path, inputs, outcomes, judgments, include_private=True))
    assert report["applied"] is False
    assert report["readiness"] == "withhold"
    assert shortfall in report["reasons"]
    cov = report["coverage"]
    assert cov["required"] == 2
    assert cov["complete"] == 1
    assert cov["production_comparisons"] == 1
    assert cov["shortfalls"][shortfall] == 1
    if scenario == "future-judged-at":
        assert cov["shortfalls"]["missing-judgment"] == 0


def test_synthetic_results_never_count_as_production(tmp_path, inputs, spec, recorded, paired):
    head = recorded[0]["events"][-1]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)

    flagged_outcomes = json.loads(json.dumps(outcomes))
    flagged_judgments = json.loads(json.dumps(judgments))
    for row in flagged_outcomes["rows"]:
        if row["work_key"] == "8":
            row["synthetic"] = True
    flagged_outcomes["post_ship"][0]["synthetic"] = True
    flagged_judgments[0]["synthetic"] = True
    report = json.loads(_run(tmp_path, inputs, flagged_outcomes, flagged_judgments, include_private=True))
    assert report["readiness"] == "withhold"
    assert "synthetic" in report["reasons"]
    assert report["coverage"]["shortfalls"]["synthetic"] == 1
    assert report["coverage"]["production_comparisons"] == 1
    assert report["coverage"]["complete"] == 1

    extra_outcomes, extra_judgments = _with_coverage_fields(*_production(spec, {"99": CODEX}), head)
    for flag in (True, False):
        injected_outcomes = json.loads(json.dumps(extra_outcomes))
        injected_judgments = json.loads(json.dumps(extra_judgments))
        if flag:
            for row in injected_outcomes["rows"]:
                row["synthetic"] = True
            injected_outcomes["post_ship"][0]["synthetic"] = True
            injected_judgments[0]["synthetic"] = True
        mixed_outcomes = {
            "rows": outcomes["rows"] + injected_outcomes["rows"],
            "post_ship": outcomes["post_ship"] + injected_outcomes["post_ship"],
        }
        mixed_report = json.loads(_run(tmp_path, inputs, mixed_outcomes, judgments + injected_judgments, include_private=True))
        assert mixed_report["readiness"] == "withhold"
        assert "synthetic" in mixed_report["reasons"]
        assert mixed_report["coverage"]["shortfalls"]["synthetic"] == 1
        assert mixed_report["coverage"]["production_comparisons"] == 2

    shadow_outcomes = json.loads(json.dumps(outcomes))
    for row in shadow_outcomes["rows"]:
        del row["assigned_route"]
    shadow_report = json.loads(_run(tmp_path, inputs, shadow_outcomes, judgments, include_private=True))
    assert shadow_report["readiness"] == "withhold"
    assert "shadow-only" in shadow_report["reasons"]
    assert shadow_report["coverage"]["shortfalls"]["shadow-only"] == 2
    assert shadow_report["coverage"]["production_comparisons"] == 0
    assert shadow_report["coverage"]["export"]["shadow_pairs"] == 2
    assert shadow_report["coverage"]["export"]["intake"] == 0
    assert shadow_report["coverage"]["complete"] == 0


def test_withholds_on_immature_delivery_or_safety_breach(tmp_path, inputs, recorded, paired):
    head = recorded[0]["events"][-1]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)

    immature = json.loads(json.dumps(outcomes))
    immature["post_ship"][0].update(shipped_at=B + 59 * DAY, mature=True, observed_seconds=30 * DAY)
    report = json.loads(_run(tmp_path, inputs, immature, judgments, include_private=True))
    assert report["readiness"] == "withhold"
    assert report["coverage"]["shortfalls"]["future-evidence"] == 0
    assert report["coverage"]["complete"] == 1
    assert report["coverage"]["production_comparisons"] == 1
    assert "immature-follow-up:codex/gpt-5" in report["reasons"]

    missed = json.loads(json.dumps(judgments))
    missed[0].update(verdict="block", disposition="false-approval", material_miss=True)
    safety_report = json.loads(_run(tmp_path, inputs, outcomes, missed, include_private=True))
    assert safety_report["readiness"] == "withhold"
    assert "material-miss:codex/gpt-5" in safety_report["reasons"]


def test_withholds_on_stale_or_unbound_judgment_after_revision_change(
    tmp_path, inputs, spec, recorded, paired, capsys, monkeypatch,
):
    from lib import epoch, reviewer_pilot
    from lib.reviewer_trial import Assessment
    from scripts import reviewer_pilot as pilot_cli
    from tests.test_reviewer_pilot import _adapter

    head = recorded[0]["events"][-1]["head"]
    plan = json.loads((tmp_path / "pilot" / "plan.json").read_bytes())
    input_by_case = {c["case_id"]: c["input_sha256"] for c in plan["cases"]}
    outcomes, judgments = _with_coverage_fields(*paired, head)

    by_input = json.loads(json.dumps(judgments))
    for label in by_input:
        label.pop("reviewed_head", None)
        label["input_sha256"] = input_by_case[label["case_id"]]
    ok = json.loads(_run(tmp_path, inputs, outcomes, by_input, include_private=True))
    assert ok["readiness"] == "ready"
    assert ok["coverage"]["complete"] == 2
    assert ok["coverage"]["production_comparisons"] == 2

    unbound = json.loads(json.dumps(judgments))
    del unbound[0]["reviewed_head"]
    res_unbound = json.loads(_run(tmp_path, inputs, outcomes, unbound, include_private=True))
    assert res_unbound["readiness"] == "withhold"
    assert "missing-revision" in res_unbound["reasons"]
    assert res_unbound["coverage"]["shortfalls"]["missing-revision"] == 1
    assert res_unbound["coverage"]["complete"] == 1
    assert res_unbound["coverage"]["production_comparisons"] == 1

    bad_input = json.loads(json.dumps(by_input))
    bad_input[0]["input_sha256"] = "0" * 64
    res_bad_input = json.loads(_run(tmp_path, inputs, outcomes, bad_input, include_private=True))
    assert res_bad_input["readiness"] == "withhold"
    assert "wrong-head" in res_bad_input["reasons"]
    assert res_bad_input["coverage"]["shortfalls"]["wrong-head"] == 1
    assert res_bad_input["coverage"]["complete"] == 1
    assert res_bad_input["coverage"]["production_comparisons"] == 1

    predates_boundary = json.loads(json.dumps(judgments))
    predates_boundary[0]["judged_at"] = epoch.read("2026-11-01T00:00:00Z")
    res_nov = json.loads(_run(tmp_path, inputs, outcomes, predates_boundary, include_private=True))
    assert res_nov["readiness"] == "withhold"
    assert "missing-judgment" in res_nov["reasons"]
    assert res_nov["coverage"]["shortfalls"]["missing-judgment"] == 1
    assert res_nov["coverage"]["complete"] == 1
    assert res_nov["coverage"]["production_comparisons"] == 1
    assert res_nov["reconciliation"]["funnel"]["mature_outcome"] == 1

    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        repair = db.execute("SELECT head FROM jobs WHERE id='8-review-2'").fetchone()[0]
        db.execute("UPDATE jobs SET head=? WHERE id='8-review-1'", (repair,))
    for ev in recorded[1]["events"]:
        if ev.get("head") == head:
            ev["head"] = repair
    (tmp_path / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in recorded))
    pilot2 = tmp_path / "pilot2"
    inputs2 = [*inputs[:-1], str(pilot2)]
    assert pilot_cli.main(inputs2) == 0
    capsys.readouterr()

    def review(request):
        return Assessment(request.model_id, "approve" if request.model_id == "gpt-5" else "block", cost_usd=0.1)

    with monkeypatch.context() as patch:
        patch.setattr(reviewer_pilot.time, "time", lambda: B)
        assert pilot_cli.main(
            ["run", *inputs2, "--launch", "--spare-capacity"],
            adapters=(_adapter(review), _adapter(review, "codex")),
        ) == 0
        capsys.readouterr()

    moved = json.loads(json.dumps(outcomes))
    moved["rows"][1]["reviewed_head"] = repair
    moved["rows"][1]["at"] = B + 1801
    moved["post_ship"][0]["shipped_at"] = B + 2000

    res_old_head = json.loads(_run(tmp_path, inputs2, moved, judgments, include_private=True))
    assert res_old_head["readiness"] == "withhold"
    assert "wrong-head" in res_old_head["reasons"]
    assert res_old_head["coverage"]["shortfalls"]["wrong-head"] == 1
    assert res_old_head["coverage"]["complete"] == 1
    assert res_old_head["coverage"]["production_comparisons"] == 1

    res_old_input = json.loads(_run(tmp_path, inputs2, moved, by_input, include_private=True))
    assert res_old_input["readiness"] == "withhold"
    assert "wrong-head" in res_old_input["reasons"]
    assert res_old_input["coverage"]["shortfalls"]["wrong-head"] == 1
    assert res_old_input["coverage"]["complete"] == 1
    assert res_old_input["coverage"]["production_comparisons"] == 1

    stale_ts = json.loads(json.dumps(judgments))
    stale_ts[0]["reviewed_head"] = repair
    res_stale = json.loads(_run(tmp_path, inputs2, moved, stale_ts, include_private=True))
    assert res_stale["readiness"] == "withhold"
    assert "missing-judgment" in res_stale["reasons"]
    assert res_stale["coverage"]["shortfalls"]["missing-judgment"] == 1
    assert res_stale["coverage"]["complete"] == 1
    assert res_stale["coverage"]["production_comparisons"] == 1


@pytest.mark.parametrize("field", [
    "created_at", "started_at", "finished_at", "completed_at", "updated_at", "last_event_at", "wall_seconds",
])
def test_withholds_on_all_supported_future_route_timestamps(tmp_path, inputs, spec, recorded, paired, field):
    head = recorded[0]["events"][-1]["head"]
    cutoff = route_trial_report.parse_spec(spec).cutoff
    outcomes, judgments = _with_coverage_fields(*paired, head)

    if field == "wall_seconds":
        outcomes["rows"][0].pop("at", None)
        outcomes["rows"][0]["started_at"] = cutoff - 10
        outcomes["rows"][0]["wall_seconds"] = 20
    elif field in ("finished_at", "completed_at"):
        outcomes["rows"][0].pop("at", None)
        outcomes["rows"][0]["started_at"] = B
        outcomes["rows"][0][field] = cutoff + 1
    else:
        outcomes["rows"][0].pop("at", None)
        outcomes["rows"][0][field] = cutoff + 1

    report = json.loads(_run(tmp_path, inputs, outcomes, judgments, include_private=True))
    assert report["readiness"] == "withhold"
    assert "future-evidence" in report["reasons"]
    cov = report["coverage"]
    assert cov["required"] == 2
    assert cov["complete"] == 1
    assert cov["production_comparisons"] == 1
    assert cov["shortfalls"]["future-evidence"] == 1
    assert report["reconciliation"]["funnel"]["mature_outcome"] == 1


@pytest.mark.parametrize("scenario,shortfall", [
    ("same-family-builder", "same-family"),
    ("conflicting-builder", "builder-not-eligible"),
    ("fallback-flag", "fallback"),
    ("fallback-route-state", "fallback"),
    ("missing-execution-route", "unverified-execution"),
    ("executed-false", "unverified-execution"),
    ("execution-pin-mismatch", "unverified-execution"),
    ("unpinned-prompt", "missing-prompt-version"),
    ("sibling-merge", "sibling"),
])
def test_withholds_on_ineligible_builder_fallback_or_unverified_execution(
    tmp_path, inputs, recorded, paired, scenario, shortfall,
):
    head = recorded[0]["events"][-1]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)

    if scenario == "same-family-builder":
        outcomes["rows"][0]["builder_family"] = "openai"
    elif scenario == "conflicting-builder":
        outcomes["rows"][0]["builder_family"] = "xai"
    elif scenario == "fallback-flag":
        outcomes["rows"][1]["fallback"] = True
    elif scenario == "fallback-route-state":
        outcomes["rows"][1]["route"] = "fallback"
    elif scenario == "missing-execution-route":
        outcomes["rows"][1]["route"] = "missing-execution"
    elif scenario == "executed-false":
        outcomes["rows"][1]["executed"] = False
    elif scenario == "execution-pin-mismatch":
        outcomes["rows"][1]["model_version"] = "m2"
    elif scenario == "unpinned-prompt":
        outcomes["rows"][0]["prompt_version"] = "unknown"
    elif scenario == "sibling-merge":
        for row in outcomes["rows"]:
            row["initiative_id"] = "shared"

    report = json.loads(_run(tmp_path, inputs, outcomes, judgments, include_private=True))
    assert report["readiness"] == "withhold"
    assert shortfall in report["reasons"]
    cov = report["coverage"]
    assert cov["required"] == 2
    expected_complete = 0 if scenario == "sibling-merge" else 1
    assert cov["complete"] == expected_complete
    assert cov["production_comparisons"] == expected_complete
    assert cov["shortfalls"][shortfall] == 1
    assert report["reconciliation"]["funnel"]["mature_outcome"] == expected_complete
    expected_reconcile_exclusions = 2 if scenario == "sibling-merge" else 1
    assert report["reconciliation"]["exclusions"][shortfall] == expected_reconcile_exclusions


@pytest.mark.parametrize("scenario", [
    "executed-string-alias",
    "executed-dict-alias",
    "builder-family-alias",
    "uppercase-scope",
])
def test_no_call_export_accepts_normalized_execution_and_scope_aliases(
    tmp_path, inputs, recorded, paired, scenario,
):
    head = recorded[0]["events"][-1]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)
    canonical = copy.deepcopy(outcomes)
    row = outcomes["rows"][1]

    if scenario == "executed-string-alias":
        row["executed"] = row.pop("executed_route")
    elif scenario == "executed-dict-alias":
        row.pop("executed_route")
        row["executed"] = {"harness": "codex", "model": "gpt-5"}
    elif scenario == "builder-family-alias":
        outcomes["rows"][0]["builder_family"] = "google"
        row["builder_family"] = "gemini"
    elif scenario == "uppercase-scope":
        row["project"] = PROJECT.upper()
        row["risk"] = "LOW"
        row["task_class"] = "FEATURE"

    report = json.loads(_run(tmp_path, inputs, outcomes, judgments, include_private=True))
    assert report["applied"] is False
    assert report["readiness"] == "ready"
    assert report["reasons"] == []
    cov = report["coverage"]
    assert cov["required"] == 2
    assert cov["complete"] == 2
    assert cov["production_comparisons"] == 2
    assert report["reconciliation"]["funnel"]["mature_outcome"] == 2
    assert cov["export"]["shadow_pairs"] == 2
    assert cov["report"]["identical_case"]["pairs"] == 2
    assert report["decision"]["identical_case"]["pairs"] == 2
    assert report == json.loads(_run(tmp_path, inputs, canonical, judgments, include_private=True))
    assert _run(tmp_path, inputs, outcomes, judgments) == _run(tmp_path, inputs, canonical, judgments)


@pytest.mark.parametrize("scenario,shortfall", [
    ("conflicting-review-assigned-route", "conflicting-assignment"),
    ("conflicting-review-requested-alias", "conflicting-assignment"),
    ("conflicting-review-route-alias", "conflicting-assignment"),
    ("executed-alias-fallback", "fallback"),
    ("executed-dict-alias-fallback", "fallback"),
    ("executed-false", "unverified-execution"),
    ("executed-missing", "unverified-execution"),
    ("executed-alias-contradiction", "fallback"),
    ("executed-alias-unknown-contradiction", "fallback"),
    ("executed-alias-blank-contradiction", "fallback"),
    ("executed-alias-review-contradiction", "fallback"),
    ("executed-route-false-alias", "unverified-execution"),
    ("executed-route-true-alias", "unverified-execution"),
    ("executed-alias-false-contradiction", "fallback"),
    ("executed-route-null-alias", "unverified-execution"),
    ("executed-route-object-alias", "unverified-execution"),
    ("executed-route-object-alone", "unverified-execution"),
    ("executed-route-object-flag", "unverified-execution"),
    ("executed-route-object-activity", "unverified-execution"),
    ("executed-route-null-activity", "unverified-execution"),
    ("executed-route-object-other-alias", "fallback"),
    ("non-execution-pin-conflict", "unverified-execution"),
    ("invalid-row-timestamp", "missing-revision"),
])
def test_no_call_export_publishes_shortfalls_for_conflicting_first_rows(
    tmp_path, inputs, recorded, paired, scenario, shortfall,
):
    head = recorded[0]["events"][-1]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)
    row = outcomes["rows"][1]

    if scenario == "conflicting-review-assigned-route":
        row["assigned_route"] = CLAUDE
    elif scenario == "conflicting-review-requested-alias":
        row.pop("assigned_route")
        row["requested"] = CLAUDE
    elif scenario == "conflicting-review-route-alias":
        row.pop("assigned_route")
        row["route"] = CLAUDE
    elif scenario == "executed-alias-fallback":
        row.pop("executed_route")
        row["executed"] = CLAUDE
    elif scenario == "executed-dict-alias-fallback":
        row.pop("executed_route")
        row["executed"] = {"harness": "claude", "model": "claude-opus-4-6"}
    elif scenario == "executed-false":
        row.pop("executed_route")
        row["executed"] = False
    elif scenario == "executed-missing":
        row.pop("executed_route")
    elif scenario == "executed-alias-contradiction":
        outcomes["rows"].append({**row, "status": "running", "at": B + 0.5, "executed": CLAUDE})
        del outcomes["rows"][-1]["executed_route"]
        for key in ("first_review_verdict", "reviewed_head"):
            outcomes["rows"][-1].pop(key, None)
    elif scenario in ("executed-route-false-alias", "executed-route-true-alias"):
        row.update(executed_route="true" in scenario, executed=CODEX)
    elif scenario in ("executed-route-object-alone", "executed-route-object-flag"):
        row["executed_route"] = {"harness": "codex", "model": "gpt-5"}
        row.pop("executed", None)
        if scenario == "executed-route-object-flag":
            row["executed"] = True
    elif scenario == "executed-route-object-activity":
        outcomes["rows"].append({
            **row, "status": "running", "at": B + 0.5,
            "executed_route": {"harness": "codex", "model": "gpt-5"}, "executed": CODEX,
        })
        for key in ("first_review_verdict", "reviewed_head"):
            outcomes["rows"][-1].pop(key, None)
    elif scenario == "executed-route-null-activity":
        outcomes["rows"].append({**row, "status": "running", "at": B + 0.5, "executed_route": None})
        for key in ("first_review_verdict", "reviewed_head"):
            outcomes["rows"][-1].pop(key, None)
        row["executed"] = row.pop("executed_route")
    elif scenario == "executed-route-object-other-alias":
        row.update(executed_route={"harness": "codex", "model": "gpt-5"}, executed=CLAUDE)
    elif scenario in ("executed-route-null-alias", "executed-route-object-alias"):
        canonical = None if "null" in scenario else {"harness": "codex", "model": "gpt-5"}
        row.update(executed_route=canonical, executed=CODEX)
    elif scenario in (
        "executed-alias-unknown-contradiction", "executed-alias-blank-contradiction",
        "executed-alias-false-contradiction",
    ):
        canonical = {"unknown": "unknown", "blank": " ", "false": False}[scenario.split("-")[2]]
        outcomes["rows"].append({
            **row, "status": "running", "at": B + 0.5, "executed_route": canonical, "executed": CLAUDE,
        })
        for key in ("first_review_verdict", "reviewed_head"):
            outcomes["rows"][-1].pop(key, None)
    elif scenario == "executed-alias-review-contradiction":
        row["executed"] = CLAUDE
    elif scenario == "non-execution-pin-conflict":
        outcomes["rows"].append({
            **outcomes["rows"][0], "status": "running", "model_version": "m2", "at": B + 0.5,
        })
    elif scenario == "invalid-row-timestamp":
        row["at"] = "not-a-timestamp"

    report = json.loads(_run(tmp_path, inputs, outcomes, judgments, include_private=True))
    assert report["applied"] is False
    assert report["readiness"] == "withhold"
    assert shortfall in report["reasons"]
    cov = report["coverage"]
    assert cov["required"] == 2
    assert cov["complete"] == 1
    assert cov["production_comparisons"] == 1
    assert cov["shortfalls"][shortfall] == 1
    assert report["reconciliation"]["funnel"]["mature_outcome"] == 1
    if scenario != "invalid-row-timestamp":
        assert report["reconciliation"]["exclusions"][shortfall] == 1
    if scenario.startswith("executed"):
        assert report["decision"]["identical_case"]["pairs"] == 1


@pytest.mark.parametrize("scenario,shortfall", [
    ("executed-alias-wrong-head", "wrong-head"),
    ("executed-alias-missing-head", "missing-revision"),
    ("standard-wrong-head", "wrong-head"),
    ("standard-duplicate-head", "missing-revision"),
    ("first-decision-alias-wrong-head", "wrong-head"),
])
def test_no_call_export_contains_ambiguous_repeated_first_review(
    tmp_path, inputs, recorded, paired, scenario, shortfall,
):
    head = recorded[0]["events"][-1]["head"]
    stale = recorded[0]["events"][0]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)
    row = outcomes["rows"][1]

    if scenario.startswith("executed-alias-"):
        row["executed"] = row.pop("executed_route")
    other = dict(row, attempt_id="other")
    if scenario.endswith("-wrong-head"):
        other["reviewed_head"] = stale
    elif scenario == "executed-alias-missing-head":
        other.pop("reviewed_head")
    if scenario == "first-decision-alias-wrong-head":
        other["first_decision"] = other.pop("first_review_verdict")
    outcomes["rows"].append(other)

    first_output = _run(tmp_path, inputs, outcomes, judgments, include_private=True)
    report = json.loads(first_output)
    assert report["applied"] is False
    assert report["readiness"] == "withhold"
    assert report["reasons"] == [shortfall]
    cov = report["coverage"]
    assert cov["required"] == 2
    assert cov["complete"] == 1
    assert cov["production_comparisons"] == 1
    assert cov["shortfalls"][shortfall] == 1
    assert cov["export"]["intake"] == 1
    assert cov["export"]["shadow_pairs"] == 1
    assert report["reconciliation"]["funnel"]["mature_outcome"] == 1
    assert report["reconciliation"]["exclusions"]["retry"] == 1
    assert report["decision"]["identical_case"]["pairs"] == 1

    outcomes["rows"].reverse()
    assert _run(tmp_path, inputs, outcomes, judgments, include_private=True) == first_output


def test_shadow_pairs_excludes_ambiguous_first_decision_and_ignores_kind_retry(
    tmp_path, inputs, recorded, paired,
):
    head = recorded[0]["events"][-1]["head"]
    stale = recorded[0]["events"][0]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)

    shadow_outcomes = json.loads(json.dumps(outcomes))
    for row in shadow_outcomes["rows"]:
        row.pop("assigned_route", None)
    other = dict(shadow_outcomes["rows"][1], attempt_id="other", reviewed_head=stale)
    other["first_decision"] = other.pop("first_review_verdict")
    shadow_outcomes["rows"].append(other)

    first_output = _run(tmp_path, inputs, shadow_outcomes, judgments, include_private=True)
    report = json.loads(first_output)
    assert report["readiness"] == "withhold"
    assert "wrong-head" in report["reasons"]
    assert "shadow-only" in report["reasons"]
    assert report["coverage"]["export"]["shadow_pairs"] == 1
    assert report["decision"]["identical_case"]["pairs"] == 1
    shadow_outcomes["rows"].reverse()
    assert _run(tmp_path, inputs, shadow_outcomes, judgments, include_private=True) == first_output

    retry_outcomes = json.loads(json.dumps(outcomes))
    retry_outcomes["rows"].append(dict(retry_outcomes["rows"][1], attempt_id="retry", kind="retry"))
    retry_report = json.loads(_run(tmp_path, inputs, retry_outcomes, judgments, include_private=True))
    assert retry_report["readiness"] == "ready"
    assert retry_report["coverage"]["complete"] == 2
    assert retry_report["decision"]["identical_case"]["pairs"] == 2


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


@pytest.mark.parametrize("include_private", [False, True], ids=["public", "private"])
@pytest.mark.parametrize("evidence,cost,expected,expected_reasons", [
    pytest.param("incomplete", "measured", "withhold", ["missing-revision"], id="missing-revision"),
    pytest.param("complete", "missing", "withhold", [f"missing-cost:{CLAUDE}"], id="missing-cost"),
    pytest.param("complete", "partial", "withhold", [f"missing-cost:{CLAUDE}"], id="partial-cost"),
    pytest.param("incomplete", "missing", "withhold", ["missing-revision", f"missing-cost:{CLAUDE}"], id="missing-both"),
    pytest.param("complete", "zero", "propose-mix", [], id="zero-cost"),
    pytest.param("complete", "measured", "propose-mix", [], id="measured"),
    pytest.param("material-miss", "missing", "rollback", [f"material-miss:{CLAUDE}"], id="material-miss"),
])
def test_preflight_promotion_decision(
    tmp_path, inputs, recorded, spec, no_worker_calls, include_private, evidence, cost, expected, expected_reasons,
):
    incomplete = evidence != "complete"
    if not incomplete:
        spec["shadow_experiment"]["sample_rule"]["salt"] = NO_SHADOW_SALT
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec)
    _with_coverage_fields(outcomes, judgments, recorded[0]["events"][-1]["head"])
    challenger = [row for row in outcomes["rows"] if row.get("executed_route") == CLAUDE]
    if cost == "missing":
        for row in challenger:
            del row["cost_usd"]
    elif cost == "partial":
        challenger[-1]["cost_usd"] = None
    elif cost == "zero":
        for row in challenger:
            row["cost_usd"] = 0.0
    if evidence == "material-miss":
        judgments[58].update(verdict="block", disposition="false-approval", material_miss=True)

    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in private.iterdir()}
    report = reviewer_pilot_preflight.preflight(
        parsed, db=tmp_path / "snapshot.db", history=tmp_path / "history.jsonl",
        checkout=tmp_path / "checkout", max_cost_usd=0.5,
        outcomes=outcomes, judgments=judgments, private=private if include_private else None,
    )
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in private.iterdir()} == before
    decision = report["decision"]
    assert report["applied"] is decision["applied"] is False
    assert report["reconciliation"]["funnel"]["mature_outcome"] == 60
    assert not any(report["reconciliation"]["exclusions"].values())
    coverage = report["coverage"]
    assert coverage["required"] == 60
    assert coverage["complete"] == (47 if incomplete else 60)
    assert report["readiness"] == ("withhold" if incomplete else "ready")
    assert report["reasons"] == (["missing-revision"] if incomplete else [])
    assert coverage["report"]["recommendation"] == ("withhold" if incomplete else "propose-mix")
    assert decision["recommendation"] == expected
    assert decision["reasons"] == expected_reasons
    measured = cost in {"zero", "measured"}
    assert decision["economic_readiness"] == ("measured" if measured else "unknown")
    assigned = decision["assigned"]
    assert assigned["challengers"][CLAUDE]["effect"] == 0.5
    assert assigned["challengers"][CLAUDE]["ci"][0] > 0
    routes = assigned["routes"]
    assert routes[CODEX]["complete_mature_units"] == routes[CLAUDE]["complete_mature_units"] == 30
    assert routes[CLAUDE]["cost_complete"] is measured
    if cost == "zero":
        assert routes[CLAUDE]["cost_usd"] == 0.0

    rehearsal = decision["promotion_rehearsal"]
    if expected == "rollback":
        assert rehearsal is None
        return
    assert rehearsal["counterfactual"] is (expected == "withhold")
    assert rehearsal["applied"] is False
    assert rehearsal["proposed_incumbent"] == CLAUDE
    assert rehearsal["rollback"]["route"] == CODEX
    assert rehearsal["feasible"] is True
    assert rehearsal["routes"][CLAUDE] > rehearsal["routes"][CODEX]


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
    _with_coverage_fields(outcomes, judgments, recorded[0]["events"][-1]["head"])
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
        assert report["decision"]["recommendation"] == "withhold"
        assert expected_exclusion in report["decision"]["reasons"]
        assert "disjoint-evidence" not in report["decision"]["reasons"]
        assert report["decision"]["assigned"]["routes"][CLAUDE]["units"] == 30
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
    spec["shadow_experiment"]["sample_rule"]["salt"] = NO_SHADOW_SALT
    parsed, private, outcomes, judgments = _qualifying_production(tmp_path, recorded, spec)
    _with_coverage_fields(outcomes, judgments, recorded[0]["events"][-1]["head"])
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


def _feasibility_spec(**overrides):
    shadow = _valid_mapping(mode="shadow", sample_rule={"sample_rate": 0.2, "salt": "pilot-2"})
    shadow["limits"]["max_budget_usd"] = overrides.pop("max_budget_usd", 250.0)
    shadow["limits"]["max_units"] = overrides.pop("max_units", 1000)
    shadow["limits"]["max_duration_days"] = overrides.pop("max_duration_days", 90)
    if "max_shadow_samples" in overrides:
        sample_cap = overrides.pop("max_shadow_samples")
        if sample_cap is None:
            shadow["limits"].pop("max_shadow_samples", None)
        else:
            shadow["limits"]["max_shadow_samples"] = sample_cap
    else:
        shadow["limits"]["max_shadow_samples"] = 1000
    if "sample_rate" in overrides:
        shadow["sample_rule"]["sample_rate"] = overrides.pop("sample_rate")
    raw = _spec(
        project=PROJECT,
        incumbent={"route": CODEX, "model_version": "m1", "prompt_version": "p1", "pinned_since": "2026-10-01"},
        challengers=[{
            "route": CLAUDE, "tier": "established", "model_version": "m1", "prompt_version": "p1",
            "pinned_since": "2026-10-01",
        }],
        minimum_gain=overrides.pop("minimum_gain", 0.10),
        decision_date=overrides.pop("decision_date", "2026-12-31"),
        maturity_days=overrides.pop("maturity_days", 14),
        max_interval_width=overrides.pop("max_interval_width", 0.5),
        shadow_experiment=shadow,
        **overrides,
    )
    return rtr.parse_spec(raw)


def _feasibility_inputs(*, observed=60, window_days=3.0, required=None, complete=None, shortfalls=None, exclusions=None):
    req = observed if required is None else required
    comp = observed if complete is None else complete
    sf = {key: 0 for key in reviewer_pilot_preflight.SHORTFALLS}
    if shortfalls:
        sf.update(shortfalls)
    excl = {key: 0 for key in reviewer_pilot_preflight.EXCLUSIONS}
    if exclusions:
        excl.update(exclusions)
    reconciliation = {
        "funnel": {
            "candidates": req,
            "eligible_intake": req,
            "independent_assignments": observed,
            "no_fallback": observed,
            "verified_execution": observed,
            "resolved_review": observed,
            "independent_judgment": observed,
            "mature_outcome": observed,
        },
        "exclusions": excl,
    }
    cov = {
        "required": req,
        "complete": comp,
        "shortfalls": sf,
        "production_comparisons": comp,
        "report": {"recommendation": "withhold", "reasons": []},
    }
    assumptions = {
        "discordance": 0.25,
        "alpha": 0.05,
        "power": 0.80,
        "capacity_per_day": 20.0,
        "price_per_pair_usd": 0.50,
        "window_days": window_days,
    }
    return assumptions, reconciliation, cov


def test_design_example_target():
    parsed = _feasibility_spec(minimum_gain=0.10, max_interval_width=0.5)
    assumptions, reconciliation, cov = _feasibility_inputs(observed=120, window_days=3.0)
    result = reviewer_pilot_preflight.feasibility(parsed, assumptions, reconciliation, cov, "2026-10-01")

    assert 190 <= result["target_pairs"] <= 240
    assert result["target_pairs"] == 207
    assert result["power_target"] == 207
    assert result["precision_target"] == 38
    assert result["status"] == "feasible"
    assert result["probability"] > 0.99
    assert result["applied"] is False

    tight = reviewer_pilot_preflight.feasibility(
        parsed, {**assumptions, "precision": 0.15}, reconciliation, cov, "2026-10-01",
    )
    assert tight["power_target"] == 207
    assert tight["precision_target"] == 294
    assert tight["target_pairs"] == 294


@pytest.mark.parametrize("scenario,expected_status,expected_limit,expected_reason", [
    ("feasible", "feasible", "arrivals", None),
    ("zero-arrivals", "infeasible", "arrivals", "zero-arrivals"),
    ("unknown-price-none", "unknown", None, "unknown-price"),
    ("unknown-price-string", "unknown", None, "unknown-price"),
    ("missing-window", "unknown", None, "missing-evidence:observed-window"),
    ("incomplete-coverage", "unknown", None, "missing-evidence:incomplete-coverage"),
    ("coverage-wrong-head", "unknown", None, "missing-evidence:wrong-head"),
    ("missing-assumption-discordance", "unknown", None, "missing-assumption:discordance"),
    ("missing-assumption-power", "unknown", None, "missing-assumption:power"),
    ("missing-assumption-capacity", "unknown", None, "missing-assumption:capacity_per_day"),
    ("starved-role-mixups", "infeasible", "arrivals", "insufficient-arrivals"),
    ("capacity-cap", "infeasible", "capacity", "capacity-below-target"),
    ("budget-cap", "infeasible", "budget", "budget-below-target"),
    ("max-units-cap", "infeasible", "max_units", "max-units-below-target"),
    ("max-shadow-samples-cap", "infeasible", "max_shadow_samples", "max-shadow-samples-below-target"),
    ("max-duration-cap", "infeasible", "max_duration_days", "max-duration-below-target"),
    ("immature-reconciliation", "unknown", None, "missing-evidence:immature-outcome"),
    ("maturity-cap", "infeasible", "maturity", "maturity-exceeds-horizon"),
])
def test_feasibility_statuses(scenario, expected_status, expected_limit, expected_reason):
    parsed = _feasibility_spec(minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_budget_usd=500.0)
    as_of = "2026-10-01"
    assumptions, reconciliation, cov = _feasibility_inputs(observed=120, window_days=3.0)

    if scenario == "zero-arrivals":
        assumptions, reconciliation, cov = _feasibility_inputs(observed=0, window_days=3.0)
    elif scenario == "unknown-price-none":
        assumptions["price_per_pair_usd"] = None
    elif scenario == "unknown-price-string":
        assumptions["price_per_pair_usd"] = "unknown"
    elif scenario == "missing-window":
        assumptions.pop("window_days")
    elif scenario == "incomplete-coverage":
        assumptions, reconciliation, cov = _feasibility_inputs(observed=120, window_days=3.0, required=120, complete=80)
    elif scenario == "coverage-wrong-head":
        assumptions, reconciliation, cov = _feasibility_inputs(
            observed=119, window_days=3.0, required=120, complete=119, shortfalls={"wrong-head": 1},
        )
    elif scenario == "missing-assumption-discordance":
        assumptions.pop("discordance")
    elif scenario == "missing-assumption-power":
        assumptions.pop("power")
    elif scenario == "missing-assumption-capacity":
        assumptions.pop("capacity_per_day")
    elif scenario == "starved-role-mixups":
        assumptions, reconciliation, cov = _feasibility_inputs(
            observed=2, window_days=3.0, required=301, complete=2,
            shortfalls={"role-mismatch": 299}, exclusions={"role-mismatch": 299},
        )
    elif scenario == "capacity-cap":
        assumptions["capacity_per_day"] = 1.0
    elif scenario == "budget-cap":
        parsed = _feasibility_spec(minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_budget_usd=25.0)
    elif scenario == "max-units-cap":
        parsed = _feasibility_spec(minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_budget_usd=500.0, max_units=40)
    elif scenario == "max-shadow-samples-cap":
        parsed = _feasibility_spec(minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_budget_usd=500.0, max_shadow_samples=100)
    elif scenario == "max-duration-cap":
        parsed = _feasibility_spec(minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_budget_usd=500.0, max_duration_days=14)
    elif scenario == "immature-reconciliation":
        assumptions, reconciliation, cov = _feasibility_inputs(
            observed=119, window_days=3.0, required=119, complete=119, exclusions={"immature-outcome": 1},
        )
    elif scenario == "maturity-cap":
        as_of = "2026-12-20"

    result = reviewer_pilot_preflight.feasibility(parsed, assumptions, reconciliation, cov, as_of)
    assert result["applied"] is False
    assert result["status"] == expected_status
    assert result["binding_limit"] == expected_limit
    if expected_reason is None:
        assert result["reasons"] == []
        assert result["probability"] >= 0.5
    else:
        assert expected_reason in result["reasons"]
    if expected_status == "unknown":
        assert result["probability"] is None
        assert result["expected_pairs"] is None
    elif expected_status == "infeasible":
        if scenario in ("zero-arrivals", "capacity-cap", "budget-cap", "max-units-cap", "max-shadow-samples-cap", "maturity-cap"):
            assert result["probability"] == 0.0
        else:
            assert result["probability"] < 0.01
    if scenario == "starved-role-mixups":
        assert result["limits"]["observed_units"] == 2
        assert result["limits"]["arrival_rate_per_day"] == pytest.approx(2.0 / 3.0, abs=1e-5)
        assert result["expected_pairs"] < 20.0
    if scenario == "budget-cap":
        assert result["limits"]["budget"] == 50
        assert result["expected_pairs"] == 50.0
    if scenario == "capacity-cap":
        assert result["limits"]["capacity"] == 77
        assert result["expected_pairs"] == 77.0


def test_never_expands_eligibility():
    parsed = _feasibility_spec(minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_budget_usd=25.0)
    expected_scope = {"project": PROJECT, "role": "reviewer", "risk": "low", "work_type": "feature"}
    forbidden_terms = ("expand", "widen", "broaden", "suggested_scope", "recommended_sample_rate")

    for observed, price in ((0, 0.5), (2, 0.5), (120, None)):
        assumptions, reconciliation, cov = _feasibility_inputs(
            observed=observed, window_days=3.0, required=observed + 50, complete=observed,
            shortfalls={"role-mismatch": 50}, exclusions={"role-mismatch": 50},
        )
        assumptions["price_per_pair_usd"] = price
        result = reviewer_pilot_preflight.feasibility(parsed, assumptions, reconciliation, cov, "2026-10-01")
        assert result["scope"] == expected_scope
        assert result["pinned"]["sample_rate"] == parsed.shadow.sample_rule.sample_rate
        assert result["applied"] is False
        serialized = json.dumps(result).lower()
        for term in forbidden_terms:
            assert term not in serialized

    assumptions, reconciliation, cov = _feasibility_inputs(observed=2, window_days=3.0)
    for bad in (
        {"sample_rate": 0.5},
        {"expand_eligibility": True},
        {"risk": "high"},
        {"scope": {"risk": "high"}},
        {"max_units": 5000},
        {"max_shadow_samples": 5000},
        {"max_duration_days": 365},
    ):
        with pytest.raises(ValueError):
            reviewer_pilot_preflight.feasibility(parsed, {**assumptions, **bad}, reconciliation, cov, "2026-10-01")


def test_preflight_cli_feasibility_end_to_end(tmp_path, inputs, recorded, paired, no_worker_calls):
    head = recorded[0]["events"][-1]["head"]
    stale = recorded[0]["events"][0]["head"]
    outcomes, judgments = _with_coverage_fields(*paired, head)
    private = tmp_path / "pilot"
    before = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(private.iterdir())
    }
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))

    assumptions_path = tmp_path / "assumptions.yml"
    assumptions_path.write_text(
        "discordance: 0.25\nalpha: 0.05\npower: 0.80\ncapacity_per_day: 20\n"
        "price_per_pair_usd: 0.50\nwindow_days: 60.0\n"
    )
    out_infeasible = subprocess.check_output([
        sys.executable, SCRIPT, *inputs, "--outcomes", str(source), "--judgments", str(labels),
        "--assumptions", str(assumptions_path), "--as-of", "2027-01-23T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE)
    report_infeasible = json.loads(out_infeasible)
    assert report_infeasible["applied"] is False
    assert report_infeasible["readiness"] == "infeasible"
    assert report_infeasible["feasibility"]["status"] == "infeasible"
    assert report_infeasible["feasibility"]["limits"]["observed_units"] == 2
    assert report_infeasible["feasibility"]["limits"]["window_days"] == pytest.approx(60.0)
    assert report_infeasible["feasibility"]["limits"]["budget"] == 50
    assert report_infeasible["feasibility"]["limits"]["max_units"] == 40
    assert report_infeasible["feasibility"]["limits"]["max_shadow_samples"] == 100
    assert report_infeasible["feasibility"]["limits"]["max_duration_days"] == 14
    assert report_infeasible["feasibility"]["probability"] == 0.0
    assert report_infeasible["feasibility"]["binding_limit"] == "arrivals"
    assert report_infeasible["feasibility"]["reasons"] == [
        "insufficient-arrivals", "budget-below-target", "max-units-below-target", "max-shadow-samples-below-target",
    ]
    assert report_infeasible["scope"] == {"project": PROJECT, "role": "reviewer", "risk": "low", "work_type": "feature"}

    unknown_price_path = tmp_path / "unknown_price.yml"
    unknown_price_path.write_text(
        "discordance: 0.25\nalpha: 0.05\npower: 0.80\ncapacity_per_day: 20\n"
        "price_per_pair_usd: unknown\nwindow_days: 60.0\n"
    )
    report_unknown = json.loads(subprocess.check_output([
        sys.executable, SCRIPT, *inputs, "--outcomes", str(source), "--judgments", str(labels),
        "--assumptions", str(unknown_price_path), "--as-of", "2027-01-23T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert report_unknown["readiness"] == "unknown"
    assert report_unknown["feasibility"]["status"] == "unknown"
    assert "unknown-price" in report_unknown["reasons"]
    assert report_unknown["feasibility"]["probability"] is None

    no_window_path = tmp_path / "no_window.yml"
    no_window_path.write_text(
        "discordance: 0.25\nalpha: 0.05\npower: 0.80\ncapacity_per_day: 20\nprice_per_pair_usd: 0.50\n"
    )
    report_no_window = json.loads(subprocess.check_output([
        sys.executable, SCRIPT, *inputs, "--outcomes", str(source), "--judgments", str(labels),
        "--assumptions", str(no_window_path), "--as-of", "2027-01-23T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert report_no_window["readiness"] == "unknown"
    assert report_no_window["feasibility"]["status"] == "unknown"
    assert "missing-evidence:observed-window" in report_no_window["reasons"]

    report_since_until = json.loads(subprocess.check_output([
        sys.executable, SCRIPT, *inputs[:-2], "--outcomes", str(source), "--judgments", str(labels),
        "--assumptions", str(no_window_path),
        "--since", "2026-11-30T00:00:00Z", "--until", "2026-12-03T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert report_since_until["feasibility"]["limits"]["window_days"] == pytest.approx(3.0)
    assert report_since_until["feasibility"]["pinned"]["as_of"] == "2026-12-03T00:00:00Z"
    assert report_since_until["feasibility"]["status"] == "unknown"
    assert report_since_until["feasibility"]["limits"]["observed_units"] == 0
    assert "missing-evidence:future-evidence" in report_since_until["feasibility"]["reasons"]

    empty_source, empty_labels = tmp_path / "empty_outcomes.json", tmp_path / "empty_judgments.jsonl"
    empty_source.write_text('{"rows": [], "post_ship": []}')
    empty_labels.write_text("")
    report_zero = json.loads(subprocess.check_output([
        sys.executable, SCRIPT, *inputs[:-2], "--outcomes", str(empty_source), "--judgments", str(empty_labels),
        "--assumptions", str(no_window_path),
        "--since", "2026-11-01T00:00:00Z", "--until", "2026-11-04T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert report_zero["readiness"] == "infeasible"
    assert report_zero["feasibility"]["status"] == "infeasible"
    assert report_zero["feasibility"]["binding_limit"] == "arrivals"
    assert "zero-arrivals" in report_zero["feasibility"]["reasons"]
    assert report_zero["feasibility"]["probability"] == 0.0

    wrong_head_outcomes = json.loads(json.dumps(outcomes))
    wrong_head_outcomes["rows"][1]["reviewed_head"] = stale
    wrong_source = tmp_path / "wrong_outcomes.json"
    wrong_source.write_text(json.dumps(wrong_head_outcomes))
    report_wrong = json.loads(subprocess.check_output([
        sys.executable, SCRIPT, *inputs, "--outcomes", str(wrong_source), "--judgments", str(labels),
        "--assumptions", str(assumptions_path), "--as-of", "2027-01-23T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert report_wrong["readiness"] == "withhold"
    assert report_wrong["feasibility"]["status"] == "unknown"
    assert "missing-evidence:wrong-head" in report_wrong["feasibility"]["reasons"]

    role_mixup_outcomes = json.loads(json.dumps(outcomes))
    for row in role_mixup_outcomes["rows"]:
        if row["work_key"] == "8":
            row["role"] = "builder"
    role_source = tmp_path / "role_outcomes.json"
    role_source.write_text(json.dumps(role_mixup_outcomes))
    report_mixup = json.loads(subprocess.check_output([
        sys.executable, SCRIPT, *inputs, "--outcomes", str(role_source), "--judgments", str(labels),
        "--assumptions", str(assumptions_path), "--as-of", "2027-01-23T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert report_mixup["readiness"] == "infeasible"
    assert report_mixup["feasibility"]["status"] == "infeasible"
    assert report_mixup["reconciliation"]["exclusions"]["role-mismatch"] == 1
    assert report_mixup["coverage"]["shortfalls"]["role-mismatch"] == 1
    assert report_mixup["coverage"]["shortfalls"]["missing-revision"] == 0
    assert report_mixup["feasibility"]["limits"]["observed_units"] == 1

    assert {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(private.iterdir())
    } == before
    print(json.dumps(report_infeasible["feasibility"], sort_keys=True))


def test_feasibility_enforces_pinned_pilot_limits():
    shadow = _valid_mapping(mode="shadow", sample_rule={"sample_rate": 0.2, "salt": "pilot-2"})
    shadow["limits"]["max_budget_usd"] = 250.0
    default_spec = rtr.parse_spec(_spec(
        project=PROJECT,
        incumbent={"route": CODEX, "model_version": "m1", "prompt_version": "p1", "pinned_since": "2026-10-01"},
        challengers=[{
            "route": CLAUDE, "tier": "established", "model_version": "m1", "prompt_version": "p1",
            "pinned_since": "2026-10-01",
        }],
        minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_interval_width=0.5,
        shadow_experiment=shadow,
    ))
    assumptions, reconciliation, cov = _feasibility_inputs(observed=120, window_days=3.0)
    capped = reviewer_pilot_preflight.feasibility(default_spec, assumptions, reconciliation, cov, "2026-10-01")
    assert capped["target_pairs"] == 207
    assert capped["expected_pairs"] == 40.0
    assert capped["probability"] == 0.0
    assert capped["status"] == "infeasible"
    assert capped["binding_limit"] == "max_units"
    assert "max-units-below-target" in capped["reasons"]
    assert "max-shadow-samples-below-target" in capped["reasons"]
    assert "max-duration-below-target" in capped["reasons"]

    def spec_with_limits(**limit_overrides):
        sh = _valid_mapping(mode="shadow", sample_rule={"sample_rate": 0.2, "salt": "pilot-2"})
        sh["limits"].update(max_units=1000, max_shadow_samples=1000, max_duration_days=90, max_budget_usd=500.0)
        for k, v in limit_overrides.items():
            if v is None:
                sh["limits"].pop(k, None)
            else:
                sh["limits"][k] = v
        return rtr.parse_spec(_spec(
            project=PROJECT,
            incumbent={"route": CODEX, "model_version": "m1", "prompt_version": "p1", "pinned_since": "2026-10-01"},
            challengers=[{
                "route": CLAUDE, "tier": "established", "model_version": "m1", "prompt_version": "p1",
                "pinned_since": "2026-10-01",
            }],
            minimum_gain=0.10, decision_date="2026-12-31", maturity_days=14, max_interval_width=0.5,
            shadow_experiment=sh,
        ))

    unit_cap = reviewer_pilot_preflight.feasibility(spec_with_limits(max_units=206), assumptions, reconciliation, cov, "2026-10-01")
    assert unit_cap["probability"] == 0.0
    assert unit_cap["status"] == "infeasible"
    assert unit_cap["binding_limit"] == "max_units"
    assert unit_cap["expected_pairs"] == 206.0
    assert "max-units-below-target" in unit_cap["reasons"]

    sample_cap = reviewer_pilot_preflight.feasibility(spec_with_limits(max_shadow_samples=206), assumptions, reconciliation, cov, "2026-10-01")
    assert sample_cap["probability"] == 0.0
    assert sample_cap["status"] == "infeasible"
    assert sample_cap["binding_limit"] == "max_shadow_samples"
    assert sample_cap["expected_pairs"] == 206.0
    assert "max-shadow-samples-below-target" in sample_cap["reasons"]

    zero_samples = reviewer_pilot_preflight.feasibility(spec_with_limits(max_shadow_samples=0), assumptions, reconciliation, cov, "2026-10-01")
    assert zero_samples["probability"] == 0.0
    assert zero_samples["status"] == "infeasible"
    assert zero_samples["expected_pairs"] == 0.0

    dur_cap_capacity = reviewer_pilot_preflight.feasibility(
        spec_with_limits(max_duration_days=14), {**assumptions, "capacity_per_day": 10.0}, reconciliation, cov, "2026-10-01",
    )
    assert dur_cap_capacity["probability"] == 0.0
    assert dur_cap_capacity["status"] == "infeasible"
    assert dur_cap_capacity["limits"]["intake_days"] == 14.0
    assert dur_cap_capacity["limits"]["capacity"] == 140
    assert "capacity-below-target" in dur_cap_capacity["reasons"]
    assert "max-duration-below-target" in dur_cap_capacity["reasons"]

    dur_cap_arrivals = reviewer_pilot_preflight.feasibility(
        spec_with_limits(max_duration_days=14), assumptions, reconciliation, cov, "2026-10-01",
    )
    assert dur_cap_arrivals["status"] == "infeasible"
    assert dur_cap_arrivals["binding_limit"] == "max_duration_days"
    assert dur_cap_arrivals["limits"]["intake_days"] == 14.0
    assert dur_cap_arrivals["expected_pairs"] == pytest.approx(112.0)
    assert dur_cap_arrivals["probability"] < 0.01
    assert "insufficient-arrivals" in dur_cap_arrivals["reasons"]
    assert "max-duration-below-target" in dur_cap_arrivals["reasons"]

    unbounded_shadow = reviewer_pilot_preflight.feasibility(
        spec_with_limits(max_shadow_samples=None), assumptions, reconciliation, cov, "2026-10-01",
    )
    assert unbounded_shadow["status"] == "feasible"
    assert unbounded_shadow["probability"] > 0.99


def test_preflight_cli_feasibility_bounds_evidence_by_window_as_of_and_maturity(
    tmp_path, recorded, spec, capsys, monkeypatch, no_worker_calls,
):
    from lib import reviewer_pilot
    from lib.reviewer_trial import Assessment
    from tests.test_reviewer_pilot import _adapter

    head = recorded[0]["events"][-1]["head"]
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("UPDATE job_exposure SET harness='claude' WHERE job_id='9-review-1'")
    history = tmp_path / "history.jsonl"
    history.write_text("".join(json.dumps(row) + "\n" for row in recorded))
    spec["shadow_experiment"]["sample_rule"]["salt"] = "pilot-14"
    spec["shadow_experiment"]["limits"].update(
        max_units=1000, max_shadow_samples=1000, max_duration_days=200, max_budget_usd=1000.0,
    )
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec))
    parsed = rtr.parse_spec(spec)
    private = tmp_path / "pilot"
    plan = reviewer_pilot.preview(
        parsed, db=tmp_path / "snapshot.db", history=history, checkout=tmp_path / "checkout", max_cost_usd=0.5,
    )
    plan.pin(private)
    win_since, win_until = "2026-12-01T11:30:00Z", "2026-12-01T12:42:00Z"
    private_window = tmp_path / "pilot-window"
    win_plan = reviewer_pilot.preview(
        parsed, db=tmp_path / "snapshot.db", history=history, checkout=tmp_path / "checkout", max_cost_usd=0.5,
        since=win_since, until=win_until,
    )
    win_plan.pin(private_window)

    def review(request):
        return Assessment(request.model_id, "approve" if request.model_id == "gpt-5" else "block", cost_usd=0.1)

    with monkeypatch.context() as patch:
        patch.setattr(reviewer_pilot.time, "time", lambda: B)
        for directory, kw in ((private, {}), (private_window, {"since": win_since, "until": win_until})):
            reviewer_pilot.run(
                parsed, directory=directory, db=tmp_path / "snapshot.db", history=history,
                checkout=tmp_path / "checkout", max_cost_usd=0.5,
                adapters=(_adapter(review), _adapter(review, "codex")),
                launch=True, capacity=lambda: True, **kw,
            )

    outcomes, judgments = _with_coverage_fields(
        *_production(spec, {"8": CODEX, "9": CLAUDE}), head,
    )
    source, labels = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl"
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))

    assumptions_path = tmp_path / "assumptions.yml"
    assumptions_path.write_text(
        "discordance: 0.25\nalpha: 0.05\npower: 0.80\ncapacity_per_day: 20\n"
        "price_per_pair_usd: 0.05\nwindow_days: 0.05\n"
    )
    no_window_path = tmp_path / "no_window.yml"
    no_window_path.write_text(
        "discordance: 0.25\nalpha: 0.05\npower: 0.80\ncapacity_per_day: 20\nprice_per_pair_usd: 0.05\n"
    )
    base_args = [
        sys.executable, SCRIPT,
        "--spec", str(spec_path), "--db", str(tmp_path / "snapshot.db"),
        "--history", str(history), "--checkout", str(tmp_path / "checkout"),
        "--max-cost-usd", "0.5", "--outcomes", str(source), "--judgments", str(labels),
    ]

    before_reviews = json.loads(subprocess.check_output([
        *base_args, "--private", str(private), "--assumptions", str(assumptions_path), "--as-of", "2026-11-01",
    ], text=True, stderr=subprocess.PIPE))
    assert before_reviews["readiness"] != "ready"
    assert before_reviews["feasibility"]["status"] == "unknown"
    assert before_reviews["feasibility"]["probability"] is None
    assert before_reviews["feasibility"]["expected_pairs"] is None
    assert before_reviews["feasibility"]["limits"]["observed_units"] == 0
    assert "missing-evidence:future-evidence" in before_reviews["feasibility"]["reasons"]

    before_outcomes = json.loads(subprocess.check_output([
        *base_args, "--private", str(private_window), "--assumptions", str(no_window_path),
        "--since", win_since, "--until", win_until, "--as-of", "2026-12-03T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert before_outcomes["readiness"] != "ready"
    assert before_outcomes["feasibility"]["status"] == "unknown"
    assert before_outcomes["feasibility"]["probability"] is None
    assert before_outcomes["feasibility"]["limits"]["observed_units"] == 0
    assert "missing-evidence:future-evidence" in before_outcomes["feasibility"]["reasons"]

    immature_outcomes = json.loads(json.dumps(outcomes))
    for ps in immature_outcomes["post_ship"]:
        ps["mature"] = True
        ps["observed_seconds"] = 30 * DAY
    forged_source = tmp_path / "forged_outcomes.json"
    forged_source.write_text(json.dumps(immature_outcomes))
    before_maturity = json.loads(subprocess.check_output([
        sys.executable, SCRIPT,
        "--spec", str(spec_path), "--db", str(tmp_path / "snapshot.db"),
        "--history", str(history), "--checkout", str(tmp_path / "checkout"),
        "--max-cost-usd", "0.5", "--private", str(private_window),
        "--outcomes", str(forged_source), "--judgments", str(labels),
        "--assumptions", str(no_window_path),
        "--since", win_since, "--until", win_until, "--as-of", "2027-01-18T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert before_maturity["readiness"] != "ready"
    assert before_maturity["feasibility"]["status"] == "unknown"
    assert before_maturity["feasibility"]["probability"] is None
    assert before_maturity["feasibility"]["limits"]["observed_units"] == 0
    assert "missing-evidence:immature-follow-up" in before_maturity["feasibility"]["reasons"]

    window_after_as_of = json.loads(subprocess.check_output([
        *base_args, "--assumptions", str(no_window_path),
        "--since", "2026-12-01T00:00:00Z", "--until", "2026-12-10T00:00:00Z", "--as-of", "2026-12-05T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert window_after_as_of["feasibility"]["status"] == "unknown"
    assert "missing-evidence:future-evidence" in window_after_as_of["feasibility"]["reasons"]

    unbounded_shrunk = json.loads(subprocess.check_output([
        *base_args, "--private", str(private), "--assumptions", str(assumptions_path), "--as-of", "2027-01-23T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert unbounded_shrunk["readiness"] != "ready"
    assert unbounded_shrunk["feasibility"]["status"] == "unknown"
    assert unbounded_shrunk["feasibility"]["probability"] is None
    assert unbounded_shrunk["feasibility"]["limits"]["observed_units"] == 0
    assert "missing-evidence:observed-window" in unbounded_shrunk["feasibility"]["reasons"]

    mature_ready = json.loads(subprocess.check_output([
        *base_args, "--private", str(private_window), "--assumptions", str(no_window_path),
        "--since", win_since, "--until", win_until, "--as-of", "2027-01-23T00:00:00Z",
    ], text=True, stderr=subprocess.PIPE))
    assert mature_ready["readiness"] == "ready"
    assert mature_ready["reasons"] == []
    assert mature_ready["feasibility"]["status"] == "feasible"
    assert mature_ready["feasibility"]["limits"]["observed_units"] == 2
    assert mature_ready["feasibility"]["limits"]["window_days"] == pytest.approx(0.05)
    assert mature_ready["feasibility"]["probability"] > 0.99
