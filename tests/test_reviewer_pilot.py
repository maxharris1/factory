import hashlib
import json
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from lib import review_worker, reviewer_pilot
from lib.experiment_shadow import ModelDescriptor
from lib.experiment_spec import AssignmentSubject, assign_experiment, parse_experiment_spec
from scripts import reviewer_pilot as cli
from scripts.route_trial_report import parse_spec
from tests.test_experiment_spec import _valid_mapping
from tests.test_review_cohort import PROJECT, recorded as recorded
from tests.test_route_trial_report import _pin, _spec


@pytest.fixture
def spec():
    shadow = _valid_mapping(mode="shadow", sample_rule={"sample_rate": 0.2, "salt": "pilot-2"})
    return _spec(project=PROJECT, incumbent=_pin("codex/gpt-5"),
                 challengers=[_pin("claude/claude-opus-4-6", tier="established")],
                 shadow_experiment=shadow)


@pytest.fixture
def inputs(tmp_path, recorded, spec):
    history = tmp_path / "history.jsonl"
    history.write_text("".join(json.dumps(row) + "\n" for row in recorded))
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    return ["--spec", str(tmp_path / "spec.json"), "--db", str(tmp_path / "snapshot.db"),
            "--history", str(history), "--checkout", str(tmp_path / "checkout"),
            "--max-cost-usd", "0.5", "--private", str(tmp_path / "pilot")]


def test_default_preview_pins_decisions_without_calls(tmp_path, inputs, spec, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("preview attempted worker preflight or launch")

    monkeypatch.setattr(review_worker, "build_review_adapter", forbidden)
    monkeypatch.setattr(review_worker, "_run_worker", forbidden)
    assert cli.main(inputs) == 0
    report = json.loads(capsys.readouterr().out)
    path = tmp_path / "pilot" / "plan.json"
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    plan = json.loads(path.read_bytes())
    digest = plan.pop("plan_sha256")
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    assert digest == report["plan_sha256"] == hashlib.sha256(canonical).hexdigest()
    assert report["mode"] == "preview"
    assert (report["eligible"], report["selected"], report["excluded"]) == (2, 1, 1)
    assert plan["max_cost_usd"] == 0.5
    assert len(plan["worker_prompt_sha256"]) == 64
    for key in ("incumbent", "challengers", "safety", "independent_units", "maturity_days", "decision_date"):
        assert plan["spec"][key] == spec[key]
    shadow = plan["spec"]["shadow_experiment"]
    assert shadow["limits"]["max_budget_usd"] == 25
    assert shadow["sample_rule"]["salt"] == "pilot-2"
    assert shadow["sample_rule"]["sample_rate"] == 0.2
    assert len(plan["cohort_sha256"]) == len(plan["history_sha256"]) == 64
    assert len(plan["cases"]) == 2
    assert [row["reason"] for row in plan["exclusions"]] == ["sibling-allocation"]
    assert report["cases"] == plan["cases"]
    assert sorted(row["action"] for row in report["cases"]) == ["skip", "would-run"]
    assert "Price item" not in json.dumps(plan)
    assert "billing" not in json.dumps(plan)
    assert all(len(row["input_sha256"]) == 64 for row in report["cases"])
    assert [row["reason"] for row in report["cases"] if row["action"] == "skip"] == ["not_sampled"]


def _preview(tmp_path, spec, cost=0.5):
    return reviewer_pilot.preview(
        parse_spec(spec), db=tmp_path / "snapshot.db", history=tmp_path / "history.jsonl",
        checkout=tmp_path / "checkout", max_cost_usd=cost,
    )


def test_opt_out_and_calibration_stay_out_even_when_sampled(tmp_path, inputs, recorded, capsys):
    recorded[0]["opted_in"] = False
    recorded[1]["private"] = True
    (tmp_path / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in recorded))
    controls = tmp_path / "calibration.json"
    controls.write_text(json.dumps([{"repo": PROJECT, "ticket_id": "9"}]))
    assert cli.main([*inputs, "--calibration", str(controls)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["cases"] == []
    assert sorted(row["reason"] for row in report["exclusions"]) == [
        "calibration", "not_opted_in", "sensitive-input",
    ]


def test_ambiguous_budget_cannot_be_pinned(tmp_path, inputs, capsys):
    path = tmp_path / "spec.json"
    path.write_text(path.read_text().replace('"max_budget_usd":', '"max_budget_usd": 1, "max_budget_usd":'))
    with pytest.raises(SystemExit):
        cli.main(inputs)
    assert "duplicate key" in capsys.readouterr().err
    assert not (tmp_path / "pilot").exists()


def test_cli_replays_the_pinned_sample_and_refuses_replacement(tmp_path, inputs, spec, recorded):
    script = Path(__file__).resolve().parents[1] / "scripts/reviewer_pilot.py"
    command = [sys.executable, str(script), "preview", *inputs]
    report = json.loads(subprocess.check_output(command, text=True))
    plan = tmp_path / "pilot" / "plan.json"
    original = plan.read_bytes()
    pinned = json.loads(original)
    assert _preview(tmp_path, pinned["spec"]).sha256 == report["plan_sha256"]
    shadow = parse_experiment_spec(spec["shadow_experiment"])
    expected = {}
    for record in recorded:
        subject = AssignmentSubject(PROJECT, record["work"].split("#")[1], record["initiative_id"],
                                    risk="low", ticket_type="feature", harness="gemini", role="builder", opted_in=True)
        key = "\x1f".join([shadow.experiment_id, shadow.sample_rule.salt, record["work"]])
        expected[hashlib.sha256(key.encode()).hexdigest()] = assign_experiment(shadow, subject).assigned
    for row in report["cases"]:
        assert (row["action"] == "would-run") == expected[row["case_id"]]
    spec["independent_units"] += 1
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    assert subprocess.run(command, capture_output=True).returncode == 2
    assert plan.read_bytes() == original
    assert _preview(tmp_path, spec).sha256 != report["plan_sha256"]


@pytest.mark.parametrize("change", [
    {"project": "acme/app"}, {"risk": "high"}, {"role": "builder"}, {"work_type": "bug-fix"},
    {"challengers": [_pin("gemini/pro", tier="new")]}, {"incumbent": _pin("codex/gpt-5", prompt_version="latest")},
    {"incumbent": _pin("codex/gpt-5", model_version="unknown")}, {"shadow_experiment": None},
])
def test_refuses_out_of_scope_or_unpinned_comparisons(tmp_path, spec, change):
    with pytest.raises(ValueError):
        _preview(tmp_path, {**spec, **change})


@pytest.mark.parametrize("mode,rate,salt,budget,cost", [
    ("live", 0.2, "x", 1, 1), ("shadow", 1, "x", 1, 1), ("shadow", 0.2, "", 1, 1),
    ("shadow", 0.2, "x", None, 1), ("shadow", 0.2, "x", 0, 1), ("shadow", 0.2, "x", 1, 2),
    ("shadow", 0.2, "x", 1, float("nan")),
])
def test_requires_seeded_shadow_and_bounded_spend(tmp_path, spec, mode, rate, salt, budget, cost):
    shadow = spec["shadow_experiment"]
    shadow.update(mode=mode, sample_rule={"sample_rate": rate, "salt": salt})
    if budget is None:
        del shadow["limits"]["max_budget_usd"]
    else:
        shadow["limits"]["max_budget_usd"] = budget
    with pytest.raises(ValueError, match="shadow|sample|max_budget_usd"):
        _preview(tmp_path, spec, cost)


def test_only_pinned_selected_cases_can_pass_worker_preflight(tmp_path, spec, inputs, monkeypatch):
    plan = _preview(tmp_path, spec)
    directory = tmp_path / "pilot"
    plan.pin(directory)
    cases = {row["action"]: row["case_id"] for row in plan.summary()["cases"]}
    config = review_worker.ReviewWorkerConfig(
        "claude", ModelDescriptor("claude-opus-4-6"), max_cost_usd=0.5, reviewed=True, isolated=True,
    )
    probe = Mock(return_value=review_worker.BoundReport((), ("cost_ceiling",)))
    monkeypatch.setattr(review_worker, "probe_worker_bounds", probe)
    kwargs = dict(directory=directory, case_id=cases["would-run"], config=config, launch=True, spare_capacity=True)
    for change in ({"launch": False}, {"spare_capacity": False}, {"case_id": cases["skip"]},
                   {"config": replace(config, reviewed=False)}, {"config": replace(config, isolated=False)},
                   {"config": replace(config, max_cost_usd=1)},
                   {"config": replace(config, model=ModelDescriptor("claude-other"))}):
        with pytest.raises(PermissionError):
            plan.prepare_worker(**{**kwargs, **change})
    probe.assert_not_called()
    with pytest.raises(PermissionError, match="cost_ceiling"):
        plan.prepare_worker(**kwargs)
    probe.return_value = review_worker.BoundReport(tuple(review_worker.REQUIRED_FLAGS["claude"]), ())
    assert plan.prepare_worker(**kwargs).adapter.isolated
    assert probe.call_count == 2
    with monkeypatch.context() as patch:
        patch.setattr(review_worker, "REVIEW_RESPONSE_SCHEMA", {})
        with pytest.raises(PermissionError, match="prompt"):
            plan.prepare_worker(**kwargs)
    (directory / "plan.json").write_text("{}")
    with pytest.raises(PermissionError, match="plan"):
        plan.prepare_worker(**kwargs)
    assert probe.call_count == 2
