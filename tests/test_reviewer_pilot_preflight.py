import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tests.test_review_cohort import PROJECT, _add_jobs, recorded as recorded
from tests.test_reviewer_pilot import _production, inputs as inputs, no_worker_calls as no_worker_calls, spec as spec
from tests.test_route_trial_report import B, DAY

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
