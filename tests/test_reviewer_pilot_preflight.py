import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from scripts import route_trial_report
from tests.test_review_cohort import PROJECT, _add_jobs, recorded as recorded
from tests.test_reviewer_pilot import (
    _events, _production, inputs as inputs, no_worker_calls as no_worker_calls, paired as paired, spec as spec,
)
from tests.test_route_trial_report import B, DAY

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/reviewer_pilot_preflight.py"
CODEX = "codex/gpt-5"
CLAUDE = "claude/claude-opus-4-6"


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
    from scripts import reviewer_pilot_preflight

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


@pytest.mark.parametrize("scenario,shortfall", [
    ("conflicting-review-assigned-route", "conflicting-assignment"),
    ("conflicting-review-requested-alias", "conflicting-assignment"),
    ("conflicting-review-route-alias", "conflicting-assignment"),
    ("executed-alias-fallback", "fallback"),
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
