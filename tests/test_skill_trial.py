from __future__ import annotations

import copy
import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from lib.skill_trial import HYPOTHESES, changed, digest, freeze
from scripts import skill_trial as cli
from tests.test_experiment_spec import _valid_mapping

ROOT = Path(__file__).resolve().parents[1]


def _trial(hypothesis: str = "comment-pass") -> dict:
    role = HYPOTHESES[hypothesis].role
    experiment = _valid_mapping(mode="replay")
    experiment["eligibility"].update(harnesses=["claude"], roles=[role])
    experiment["sample_rule"]["min_units_per_arm"] = 2
    experiment["limits"]["max_budget_usd"] = 20.0
    return {
        "hypothesis": hypothesis,
        "environment": {"harness": "claude", "model": "claude-opus-5-5", "effort": "medium"},
        "repeats": 3,
        "max_draw_usd": 0.5,
        "development_ids": ["dev-1"],
        "cases": [
            {"id": "case-a", "input_sha256": "a" * 64, "eligibility": "eligible"},
            {"id": "case-b", "input_sha256": "b" * 64, "eligibility": "eligible"},
            {"id": "control-c", "input_sha256": "c" * 64, "eligibility": "control"},
            {"id": "case-d", "input_sha256": "d" * 64, "eligibility": "excluded:no-eligible-reviewer"},
        ],
        "experiment": experiment,
    }


def _checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    for hypothesis in HYPOTHESES.values():
        for path in hypothesis.skill_files:
            (checkout / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / path, checkout / path)
    return checkout


def _write(tmp_path: Path, trial: dict) -> Path:
    path = tmp_path / "trial.yaml"
    path.write_text(yaml.safe_dump(trial), encoding="utf-8")
    return path


@pytest.fixture
def no_calls(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a dry run must not start a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


@pytest.mark.parametrize("hypothesis", sorted(HYPOTHESES))
def test_default_dry_run_freezes_every_preregistered_field_without_calls(tmp_path, capsys, no_calls, hypothesis):
    private = tmp_path / "private"
    assert cli.main(["--trial", str(_write(tmp_path, _trial(hypothesis))), "--checkout", str(ROOT),
                     "--private", str(private)]) == 0

    report = json.loads(capsys.readouterr().out)
    prereg = report["prereg"]
    assert report["mode"] == "preview" and report["prereg_sha256"] == digest(prereg)
    assert prereg["hypothesis"] == hypothesis and prereg["role"] == HYPOTHESES[hypothesis].role
    assert set(prereg["skill_sha256"]) == set(HYPOTHESES[hypothesis].skill_files)
    assert set(prereg["prompt_sha256"]) == set(HYPOTHESES[hypothesis].arms)
    assert len(set(prereg["prompt_sha256"].values())) == 2, "the arms must differ by the rule"
    assert prereg["environment"] == {"harness": "claude", "model": "claude-opus-5-5", "effort": "medium"}
    assert {k: v["eligibility"] for k, v in prereg["cases"].items()} == {
        "case-a": "eligible", "case-b": "eligible", "case-d": "excluded:no-eligible-reviewer",
        "control-c": "control",
    }
    assert prereg["eligibility"]["roles"] == [HYPOTHESES[hypothesis].role]
    pairs = {(row["case_id"], row["repeat"]) for row in prereg["assignment"]}
    assert pairs == {(case, r) for case in ("case-a", "case-b", "control-c") for r in (1, 2, 3)}
    assert all(sorted(row["order"]) == sorted(HYPOTHESES[hypothesis].arms) for row in prereg["assignment"])
    assert len({tuple(row["order"]) for row in prereg["assignment"]}) == 2, "first arm is counterbalanced"
    assert prereg["repeats"] == 3
    assert prereg["min_independent_units"] == {"cases": 2, "eligible": 2, "powered": True}
    assert prereg["cost_ceiling"] == {"max_budget_usd": 20.0, "max_draw_usd": 0.5, "worst_case_usd": 9.0}
    assert [c["name"] for c in prereg["stop_conditions"]]
    assert prereg["promotion_threshold"] == {"metric": "first_review_approval_rate", "direction": "higher",
                                             "minimum_effect": 0.05}

    pinned = private / "prereg.json"
    assert stat.S_IMODE(pinned.stat().st_mode) == 0o600
    assert json.loads(pinned.read_bytes())["prereg_sha256"] == report["prereg_sha256"]


def test_repeats_do_not_count_as_independent_units():
    trial = _trial()
    trial["repeats"] = 50
    trial["experiment"]["sample_rule"]["min_units_per_arm"] = 3

    assert freeze(trial, ROOT)["min_independent_units"] == {"cases": 3, "eligible": 2, "powered": False}


def _set(path: str, value: object):
    def apply(trial: dict) -> None:
        *parents, leaf = (int(key) if key.isdigit() else key for key in path.split("."))
        target = trial
        for key in parents:
            target = target[key]
        target[leaf] = value

    return apply


@pytest.mark.parametrize("mutate, message", [
    (_set("experiment.eligibility.harnesses", ["claude", "codex"]), "only the pinned harness"),
    (_set("environment.model", "latest"), "environment.model must be pinned"),
    (_set("development_ids", ["case-a"]), "not held out"),
    (_set("repeats", 0), "repeats"),
    (_set("experiment.mode", "shadow"), "replay"),
    (_set("experiment.limits.max_budget_usd", None), "max_budget_usd"),
    (_set("max_draw_usd", 25.0), "within max_budget_usd"),
    (_set("experiment.eligibility.roles", ["builder", "reviewer"]), "only the builder role"),
    (_set("hypothesis", "both"), "hypothesis must be one of"),
])
def test_freeze_rejects_an_unsound_preregistration(mutate, message):
    trial = _trial()
    mutate(trial)

    with pytest.raises(ValueError, match=message):
        freeze(trial, ROOT)


@pytest.mark.parametrize("hypothesis", sorted(HYPOTHESES))
@pytest.mark.parametrize("edit, expected", [
    ("skill", ["prompt_sha256.{baseline}", "prompt_sha256.{treatment}", "skill_sha256.{skill}"]),
    (_set("cases.0.input_sha256", "e" * 64), ["cases.case-a"]),
    (_set("environment.model", "claude-sonnet-5-5"), ["environment.model"]),
    (_set("repeats", 4), ["assignment", "cost_ceiling.worst_case_usd", "repeats"]),
    (_set("experiment.primary_outcome.minimum_effect", 0.01), ["promotion_threshold.minimum_effect", "spec_sha256"]),
    (_set("development_ids", ["dev-2"]), ["development_sha256"]),
])
def test_any_changed_input_makes_the_trial_incomparable(tmp_path, capsys, no_calls, hypothesis, edit, expected):
    checkout = _checkout(tmp_path)
    trial = _trial(hypothesis)
    trial_path = _write(tmp_path, trial)
    private = tmp_path / "private"
    args = ["--trial", str(trial_path), "--checkout", str(checkout), "--private", str(private)]
    assert cli.main(args) == 0
    assert cli.main(["check", *args]) == 0
    capsys.readouterr()

    arms = HYPOTHESES[hypothesis].arms
    skill = HYPOTHESES[hypothesis].skill_files[0]
    if edit == "skill":
        path = checkout / skill
        path.write_text(path.read_text(encoding="utf-8") + "\nOne more rule.\n", encoding="utf-8")
    else:
        edit(trial)
        _write(tmp_path, trial)

    assert cli.main(["check", *args]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["comparable"] is False
    assert report["changed"] == [
        field.format(baseline=arms[0], treatment=arms[1], skill=skill) for field in expected
    ]


def test_changed_names_nested_and_top_level_fields():
    pinned = freeze(_trial(), ROOT)
    current = copy.deepcopy(pinned)
    current["prompt_sha256"]["no-comment-pass"] = "0" * 64
    current["format"] = "skill-trial/2"

    assert changed(pinned, pinned) == []
    assert changed(pinned, current) == ["format", "prompt_sha256.no-comment-pass"]


def test_a_tampered_pin_is_refused(tmp_path, capsys):
    private = tmp_path / "private"
    args = ["--trial", str(_write(tmp_path, _trial())), "--checkout", str(ROOT), "--private", str(private)]
    assert cli.main(args) == 0
    pinned = json.loads((private / "prereg.json").read_bytes())
    pinned["repeats"] = 1
    (private / "prereg.json").write_text(json.dumps(pinned), encoding="utf-8")

    with pytest.raises(SystemExit) as raised:
        cli.main(["check", *args])
    assert raised.value.code == 2
    assert "does not match its digest" in capsys.readouterr().err
