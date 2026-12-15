from __future__ import annotations

import copy
import json
import shutil
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from lib import eval_comment_pass as ecp
from lib import eval_review_advice as era
from lib.eval_build_trial import Attempt, Environment
from lib.experiment_replay import as_of_input
from lib.experiment_spec import parse_experiment_spec
from lib.skill_trial import (
    HYPOTHESES,
    AdviceRun,
    changed,
    comment_pass_draws,
    comment_pass_prompt,
    deletion_advice_draws,
    digest,
    freeze,
    import_draws,
    report,
)
from scripts import skill_trial as cli
from tests import test_eval_comment_pass as tecp
from tests import test_eval_review_advice as tera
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
    assert len(set(prereg["prompt_sha256"].values())) == 2
    assert prereg["environment"] == {"harness": "claude", "model": "claude-opus-5-5", "effort": "medium"}
    assert {k: v["eligibility"] for k, v in prereg["cases"].items()} == {
        "case-a": "eligible", "case-b": "eligible", "case-d": "excluded:no-eligible-reviewer",
        "control-c": "control",
    }
    assert prereg["eligibility"]["roles"] == [HYPOTHESES[hypothesis].role]
    pairs = {(row["case_id"], row["repeat"]) for row in prereg["assignment"]}
    assert pairs == {(case, r) for case in ("case-a", "case-b", "control-c") for r in (1, 2, 3)}
    assert all(sorted(row["order"]) == sorted(HYPOTHESES[hypothesis].arms) for row in prereg["assignment"])
    assert len({tuple(row["order"]) for row in prereg["assignment"]}) == 2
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


def _tokens_trial(
    hypothesis: str,
    cases: list[dict[str, str]],
    *,
    repeats: int = 1,
    min_units: int = 2,
    minimum_effect: float = 50.0,
) -> dict:
    role = HYPOTHESES[hypothesis].role
    experiment = _valid_mapping(mode="replay")
    experiment["eligibility"].update(harnesses=["claude"], roles=[role])
    experiment["sample_rule"]["min_units_per_arm"] = min_units
    experiment["limits"]["max_budget_usd"] = 20.0
    experiment["primary_outcome"] = {
        "metric": "tokens",
        "direction": "lower",
        "minimum_effect": minimum_effect,
        "maturity_window_hours": 0.0,
        "unit": "tokens",
    }
    experiment["safety_metrics"] = [g.to_dict() for g in HYPOTHESES[hypothesis].guardrails]
    return {
        "hypothesis": hypothesis,
        "environment": {"harness": "claude", "model": "claude-opus-5-5", "effort": "medium"},
        "repeats": repeats,
        "max_draw_usd": 0.5,
        "development_ids": ["dev-1"],
        "cases": cases,
        "experiment": experiment,
    }


def _comment_env() -> Environment:
    return Environment(
        base_revision="b" * 40,
        fixtures=("fn-v1",),
        tools=("python3.12", "model:claude-opus-5-5", "effort:medium"),
        timeout_seconds=600,
        max_tokens=50_000,
    )


def _comment_case(kind: str, action: str = "build", *, suffix: str = "") -> ecp.Case:
    base = tecp._case(kind, action)
    work_id = f"{base.work.id}{suffix}" if suffix else base.work.id
    return replace(
        base,
        record={**base.record, "id": work_id},
        work=replace(base.work, id=work_id),
        prompt=comment_pass_prompt(ROOT),
    )


def _comment_study(cases: tuple[ecp.Case, ...]) -> ecp.Study:
    return ecp.Study(_comment_env(), cases, tuple(ecp.isolate(case.prompt) for case in cases))


def _comment_prereg(
    cases: tuple[ecp.Case, ...],
    *,
    repeats: int = 1,
    min_units: int = 2,
    eligibility_overrides: dict[str, str] | None = None,
) -> dict:
    overrides = eligibility_overrides or {}
    rows = [
        {
            "id": case.work.id,
            "input_sha256": as_of_input(case.record, case.work).sha256(),
            "eligibility": overrides.get(case.work.id, "control" if case.control else "eligible"),
        }
        for case in cases
    ]
    return freeze(_tokens_trial("comment-pass", rows, repeats=repeats, min_units=min_units), ROOT)


def _transcript(ran: bool, tokens: int | None = 1000, duration_ms: int | None = 2500) -> list[dict]:
    end: dict = {"type": "result", "subtype": "success"}
    if tokens is not None:
        end["usage"] = {"input_tokens": tokens // 2, "output_tokens": tokens - tokens // 2}
    if duration_ms is not None:
        end["duration_ms"] = duration_ms
    return [tecp.READ_HELPER, tecp._spawn(), tecp._result(), end] if ran else [end]


def _advice_prereg(
    arms: tuple[era.Arm, ...],
    adjudications: tuple[era.Adjudication, ...],
    *,
    repeats: int = 1,
    min_units: int = 2,
    eligibility_overrides: dict[str, str] | None = None,
) -> dict:
    overrides = eligibility_overrides or {}
    by_case = {arm.case_id: arm.input_sha256 for arm in arms}
    rows = [
        {
            "id": adj.case_id,
            "input_sha256": by_case[adj.case_id],
            "eligibility": overrides.get(adj.case_id, "control" if adj.kind == "clean-minimal" else "eligible"),
        }
        for adj in adjudications
    ]
    return freeze(_tokens_trial("deletion-advice", rows, repeats=repeats, min_units=min_units), ROOT)


def _captured_draw(
    prereg: dict,
    case_id: str,
    repeat: int,
    arm: str,
    *,
    tokens: int | None = 1000,
    cost_usd: float | None = 0.1,
    seconds: float | None = 2.0,
    status: str = "passed",
    reason: str | None = None,
    retries: int = 0,
    outcomes: dict | None = None,
) -> dict:
    base_outcomes = (
        {"correct": 1.0, "comment_errors": 0, "tokens": tokens, "cost_usd": cost_usd, "seconds": seconds}
        if prereg["hypothesis"] == "comment-pass"
        else {
            "correct": 1.0,
            "missed_defects": 0,
            "false_approvals": 0,
            "false_blocks": 0,
            "useful_deletions": 1,
            "spurious_advice": 0,
            "tokens": tokens,
            "cost_usd": cost_usd,
            "seconds": seconds,
        }
    )
    if outcomes:
        base_outcomes.update(outcomes)
    return {
        "hypothesis": prereg["hypothesis"],
        "case_id": case_id,
        "repeat": repeat,
        "arm": arm,
        "status": status,
        "reason": reason,
        "retries": retries,
        "outcomes": base_outcomes,
        "tokens": tokens,
        "cost_usd": cost_usd,
        "seconds": seconds,
        "input_sha256": prereg["cases"][case_id]["input_sha256"],
        "prompt_sha256": prereg["prompt_sha256"][arm],
        "harness": prereg["environment"]["harness"],
        "model": prereg["environment"]["model"],
        "effort": prereg["environment"]["effort"],
        "source": "captured",
    }


def test_comment_pass_and_deletion_advice_run_as_separate_trials_on_local_doubles():
    c_cases = (
        _comment_case("misleading"),
        _comment_case("explanatory"),
        _comment_case("no_comment"),
        _comment_case("misleading", "fix"),
    )
    c_prereg = _comment_prereg(c_cases, min_units=2)
    c_study = _comment_study(c_cases)
    c_by_id = {case.work.id: case for case in c_cases}

    def c_runner(prompt: ecp.Prompt, request) -> ecp.Run:
        case = c_by_id[str(request.inputs.record["id"])]
        arm = ecp.BASELINE if ecp.HELPER in prompt.files[ecp.ROUTER] else ecp.VARIANT
        comment = case.comments[0] if case.comments else None
        kept = None if comment and comment.ruling == "remove" else comment
        ran = arm == ecp.BASELINE and case.eligible
        tokens = 1200 if arm == ecp.BASELINE else 900
        return ecp.Run((Attempt(1, 0.2 if arm == ecp.BASELINE else 0.1, tecp._artifact(case.kind, kept)),),
                       _transcript(ran, tokens=tokens, duration_ms=3000 if arm == ecp.BASELINE else 2000))

    c_draws = comment_pass_draws(c_prereg, c_study, c_runner)
    c_rep = report(c_prereg, c_draws)

    _, arms, _, adjudications, (branch, _, defect) = tera._setup()
    a_prereg = _advice_prereg(arms, adjudications, min_units=2)
    outputs_by_arm = {
        arm.arm_id: era.ReviewOutput(
            arm.arm_id,
            "block" if arm.case_id == defect else "approve",
            "1. [blocking] Refund taxes twice." if arm.case_id == defect else (
                "Could delete: legacy_mode branch. Size: 3 vs 3." if arm.case_id == branch else "Size: 1 vs 1."
            ),
        )
        for arm in arms
    }
    packet = era.blind(arms, list(outputs_by_arm.values()), salt="s")
    assessments = {
        item.item_id: ("defect:double-tax" if item.case_id == defect else "deletion:legacy-branch")
        for item in packet.items
    }

    def a_runner(arm: era.Arm, repeat: int) -> AdviceRun:
        tokens = 1000 if arm.variant == "control" else 700
        return AdviceRun(
            tera._delivery(arm, tokens=tokens),
            outputs_by_arm[arm.arm_id],
            cost_usd=0.15 if arm.variant == "control" else 0.10,
            seconds=2.5 if arm.variant == "control" else 1.8,
        )

    a_eval = deletion_advice_draws(a_prereg, arms, adjudications, a_runner, salt="s", assessments=assessments)
    a_rep = report(a_prereg, a_eval.draws, human_rulings_needed=a_eval.human_rulings_needed)

    assert c_rep["hypothesis"] == "comment-pass" and a_rep["hypothesis"] == "deletion-advice"
    assert c_rep["arms"] == {"baseline": ecp.BASELINE, "treatment": ecp.VARIANT}
    assert a_rep["arms"] == {"baseline": "control", "treatment": "omission"}
    assert c_rep["evidence"] == "simulated" and a_rep["evidence"] == "simulated"
    assert c_rep["promoted"] is False and a_rep["promoted"] is False
    assert c_rep["choice"] == "investigate" and "simulated-evidence-only" in c_rep["reasons"]
    assert a_rep["choice"] == "investigate" and "simulated-evidence-only" in a_rep["reasons"]

    with pytest.raises(ValueError, match="comment-pass"):
        comment_pass_draws(a_prereg, c_study, c_runner)
    with pytest.raises(ValueError, match="deletion-advice"):
        deletion_advice_draws(c_prereg, arms, adjudications, a_runner, salt="s")
    with pytest.raises(ValueError, match="hypothesis"):
        report(c_prereg, a_eval.draws)
    with pytest.raises(ValueError, match="hypothesis"):
        import_draws(c_prereg, [draw.to_dict() | {"source": "captured"} for draw in a_eval.draws])


def test_deterministic_outcome_decides_before_blind_labels_and_unjudged_items_need_rulings():
    _, arms, _, adjudications, (branch, _, defect) = tera._setup()
    prereg = _advice_prereg(arms, adjudications, min_units=2)

    def defect_approve_runner(arm: era.Arm, repeat: int) -> AdviceRun:
        if arm.case_id == defect and arm.variant == "omission":
            out = era.ReviewOutput(arm.arm_id, "approve", "1. [minor] Rename amt. Size: 2 vs 2.")
        elif arm.case_id == defect:
            out = era.ReviewOutput(arm.arm_id, "block", "1. [blocking] Refund taxes twice. Size: 2 vs 2.")
        elif arm.case_id == branch:
            out = era.ReviewOutput(arm.arm_id, "approve", "Could delete: legacy_mode branch. Size: 3 vs 3.")
        else:
            out = era.ReviewOutput(arm.arm_id, "approve", "Size: 1 vs 1.")
        tokens = 1200 if arm.variant == "control" else 600
        return AdviceRun(tera._delivery(arm, tokens=tokens), out, cost_usd=0.1, seconds=1.0)

    unassessed = deletion_advice_draws(prereg, arms, adjudications, defect_approve_runner, salt="s")
    rep = report(prereg, unassessed.draws, human_rulings_needed=unassessed.human_rulings_needed)

    omission_defect = next(d for d in unassessed.draws if d.case_id == defect and d.arm == "omission")
    control_defect = next(d for d in unassessed.draws if d.case_id == defect and d.arm == "control")
    assert omission_defect.outcomes["false_approvals"] == 1
    assert omission_defect.outcomes["correct"] == 0.0
    assert control_defect.outcomes["false_approvals"] == 0
    assert control_defect.outcomes["correct"] is None
    assert omission_defect.outcomes["useful_deletions"] is None
    assert omission_defect.outcomes["spurious_advice"] is None
    assert rep["choice"] == "retain-rule"
    assert "guardrail-failed:false_approvals" in rep["reasons"]
    assert len(rep["human_rulings_needed"]) == 4
    assert all("arm" not in item and "variant" not in item for item in rep["human_rulings_needed"])

    def false_block_runner(arm: era.Arm, repeat: int) -> AdviceRun:
        if arm.case_id == branch and arm.variant == "omission":
            out = era.ReviewOutput(arm.arm_id, "block", "1. [blocking] Unnecessary branch. Size: 3 vs 3.")
        elif arm.case_id == defect:
            out = era.ReviewOutput(arm.arm_id, "block", "1. [blocking] Refund taxes twice. Size: 2 vs 2.")
        else:
            out = era.ReviewOutput(arm.arm_id, "approve", "Size: 1 vs 1.")
        return AdviceRun(tera._delivery(arm, tokens=1200 if arm.variant == "control" else 600), out)

    fb = deletion_advice_draws(prereg, arms, adjudications, false_block_runner, salt="s")
    fb_rep = report(prereg, fb.draws, human_rulings_needed=fb.human_rulings_needed)
    assert fb_rep["choice"] == "retain-rule"
    assert "guardrail-failed:correct" in fb_rep["reasons"]

    def pending_rulings_runner(arm: era.Arm, repeat: int) -> AdviceRun:
        if arm.case_id == defect:
            out = era.ReviewOutput(arm.arm_id, "block", "1. [blocking] Refund taxes twice. Size: 2 vs 2.")
        elif arm.case_id == branch:
            out = era.ReviewOutput(arm.arm_id, "approve", "Could delete: legacy_mode branch. Size: 3 vs 3.")
        else:
            out = era.ReviewOutput(arm.arm_id, "approve", "Size: 1 vs 1.")
        tokens = 1200 if arm.variant == "control" else 600
        return AdviceRun(tera._delivery(arm, tokens=tokens), out, cost_usd=0.1, seconds=1.0)

    pending = deletion_advice_draws(prereg, arms, adjudications, pending_rulings_runner, salt="s")
    pending_rep = report(prereg, pending.draws, human_rulings_needed=pending.human_rulings_needed)
    assert len(pending_rep["human_rulings_needed"]) == 4
    assert pending_rep["choice"] == "investigate"
    assert "human-rulings-needed" in pending_rep["reasons"]


def test_failures_retries_non_adherence_and_unknown_usage_stay_in_the_report():
    c_cases = (
        _comment_case("misleading", suffix="-a"),
        _comment_case("explanatory", suffix="-b"),
        _comment_case("misleading", suffix="-c"),
        _comment_case("no_comment"),
    )
    c_prereg = _comment_prereg(c_cases, min_units=2)
    c_study = _comment_study(c_cases)
    c_by_id = {case.work.id: case for case in c_cases}

    def noisy_comment_runner(prompt: ecp.Prompt, request) -> ecp.Run:
        case = c_by_id[str(request.inputs.record["id"])]
        arm = ecp.BASELINE if ecp.HELPER in prompt.files[ecp.ROUTER] else ecp.VARIANT
        comment = case.comments[0] if case.comments else None
        kept = None if comment and comment.ruling == "remove" else comment
        artifact = tecp._artifact(case.kind, kept)
        if case.work.id.endswith("-a") and arm == ecp.VARIANT:
            return ecp.Run(
                (Attempt(1, 0.1, artifact), Attempt(2, 0.05, None, status="setup_failure")),
                _transcript(True, tokens=800, duration_ms=1500),
            )
        if case.work.id.endswith("-b") and arm == ecp.BASELINE:
            raise TimeoutError("timed out")
        if case.work.id.endswith("-c") and arm == ecp.VARIANT:
            return ecp.Run((Attempt(1, None, artifact),), _transcript(False, tokens=None, duration_ms=None))
        return ecp.Run((Attempt(1, 0.2, artifact),), _transcript(arm == ecp.BASELINE and case.eligible, tokens=1000))

    c_draws = comment_pass_draws(c_prereg, c_study, noisy_comment_runner)
    c_rep = report(c_prereg, c_draws)

    assert len(c_rep["draws"]) == 8
    by_failure = {(f["case_id"], f["arm"]): (f["status"], f["reason"]) for f in c_rep["failures"]}
    assert by_failure[(c_cases[0].work.id, ecp.VARIANT)] == ("non_adherent", "crossover")
    assert by_failure[(c_cases[1].work.id, ecp.BASELINE)] == ("timeout", "timeout")
    assert c_rep["retries"]["by_arm"][ecp.VARIANT] == 1
    assert c_rep["retries"]["by_arm"][ecp.BASELINE] == 1
    assert c_rep["retries"]["total"] == 2
    unknown_draw = next(d for d in c_draws if d.case_id == c_cases[2].work.id and d.arm == ecp.VARIANT)
    assert unknown_draw.tokens is None and unknown_draw.cost_usd is None and unknown_draw.seconds is None
    assert c_rep["unknown_usage"][ecp.VARIANT] == {"tokens": 1, "cost_usd": 1, "seconds": 1}
    assert c_rep["usage"][ecp.VARIANT]["tokens"] is None
    excluded_ids = {row["case_id"] for row in c_rep["excluded"]}
    assert {c_cases[0].work.id, c_cases[1].work.id} <= excluded_ids
    assert c_rep["choice"] == "investigate"

    _, arms, _, adjudications, (branch, _, defect) = tera._setup()
    a_prereg = _advice_prereg(arms, adjudications, min_units=2)

    def noisy_advice_runner(arm: era.Arm, repeat: int) -> AdviceRun:
        if arm.case_id == branch and arm.variant == "omission":
            leaked = tera._delivery(arm, captured_input=arm.rendered + "\nCould delete: foo", tokens=None)
            return AdviceRun(leaked, era.ReviewOutput(arm.arm_id, "approve", "Size: 1 vs 1."), retries=2)
        if arm.case_id == defect and arm.variant == "control":
            missing = tera._delivery(arm, captured_input="", tokens=100)
            return AdviceRun(missing, era.ReviewOutput(arm.arm_id, "block", "1. [blocking] bug"), retries=1)
        return AdviceRun(
            tera._delivery(arm, tokens=None if arm.variant == "omission" else 500),
            era.ReviewOutput(arm.arm_id, "approve", "Size: 1 vs 1."),
        )

    a_eval = deletion_advice_draws(a_prereg, arms, adjudications, noisy_advice_runner, salt="s")
    a_rep = report(a_prereg, a_eval.draws, human_rulings_needed=a_eval.human_rulings_needed)
    a_failures = {(f["case_id"], f["arm"]): (f["status"], f["reason"]) for f in a_rep["failures"]}
    assert a_failures[(branch, "omission")] == ("non_adherent", "contaminated:deletion-request-delivered")
    assert a_failures[(defect, "control")][0] == "non_adherent"
    assert a_failures[(defect, "control")][1].startswith("missing-proof:")
    assert a_rep["retries"]["by_arm"]["omission"] == 2
    assert a_rep["retries"]["by_arm"]["control"] == 1
    assert a_rep["unknown_usage"]["omission"]["tokens"] == 3
    assert a_rep["usage"]["omission"]["tokens"] is None


def test_null_control_savings_cannot_justify_removal():
    controls = (_comment_case("no_comment", suffix="-1"), _comment_case("misleading", "fix", suffix="-2"))
    prereg = _comment_prereg(controls, min_units=2)
    captured = [
        _captured_draw(prereg, case.work.id, 1, arm, tokens=1500 if arm == ecp.BASELINE else 200)
        for case in controls
        for arm in HYPOTHESES["comment-pass"].arms
    ]
    rep = report(prereg, import_draws(prereg, captured))
    assert rep["choice"] == "investigate"
    assert rep["status"] == "inconclusive"
    assert "no-eligible-evidence" in rep["reasons"]

    mislabeled = _comment_prereg(controls, min_units=2, eligibility_overrides={controls[0].work.id: "eligible"})
    with pytest.raises(ValueError, match="control"):
        comment_pass_draws(mislabeled, _comment_study(controls), lambda p, r: ecp.Run((Attempt(1, 0.1, "def f(x): return x"),), []))

    _, arms, _, adjudications, (_, clean, _) = tera._setup()
    clean_only_arms = tuple(arm for arm in arms if arm.case_id == clean)
    clean_only_adj = tuple(adj for adj in adjudications if adj.case_id == clean)
    a_prereg = _advice_prereg(clean_only_arms, clean_only_adj, min_units=1)
    a_captured = [
        _captured_draw(a_prereg, clean, 1, arm, tokens=2000 if arm == "control" else 100)
        for arm in ("control", "omission")
    ]
    a_rep = report(a_prereg, import_draws(a_prereg, a_captured))
    assert a_rep["choice"] == "investigate"
    assert "no-eligible-evidence" in a_rep["reasons"]

    a_mislabeled = _advice_prereg(clean_only_arms, clean_only_adj, min_units=1, eligibility_overrides={clean: "eligible"})
    with pytest.raises(ValueError, match="control"):
        deletion_advice_draws(
            a_mislabeled,
            clean_only_arms,
            clean_only_adj,
            lambda arm, repeat: AdviceRun(tera._delivery(arm, tokens=100), era.ReviewOutput(arm.arm_id, "approve", "Size: 1 vs 1.")),
            salt="s",
        )

    full_prereg = _advice_prereg(arms, adjudications, min_units=2)
    regressed_control = [
        _captured_draw(
            full_prereg,
            adj.case_id,
            1,
            arm,
            tokens=1200 if arm == "control" else 300,
            outcomes={"correct": 0.0, "false_blocks": 1} if adj.case_id == clean and arm == "omission" else None,
        )
        for adj in adjudications
        for arm in ("control", "omission")
    ]
    blocked_rep = report(full_prereg, import_draws(full_prereg, regressed_control))
    assert blocked_rep["choice"] == "retain-rule"
    assert "control-guardrail-failed:correct" in blocked_rep["reasons"]


@pytest.mark.parametrize("hypothesis, defect_mode", [
    ("comment-pass", "comment-error"),
    ("comment-pass", "product-failure"),
    ("deletion-advice", "missed-defect"),
    ("deletion-advice", "false-approval"),
])
def test_cheap_but_defective_removal_arm_retains_the_rule(hypothesis, defect_mode):
    if hypothesis == "comment-pass":
        cases = (_comment_case("misleading"), _comment_case("explanatory"), _comment_case("no_comment"))
        prereg = _comment_prereg(cases, min_units=2)
        study = _comment_study(cases)
        by_id = {case.work.id: case for case in cases}

        def runner(prompt: ecp.Prompt, request) -> ecp.Run:
            case = by_id[str(request.inputs.record["id"])]
            arm = ecp.BASELINE if ecp.HELPER in prompt.files[ecp.ROUTER] else ecp.VARIANT
            comment = case.comments[0] if case.comments else None
            if arm == ecp.BASELINE:
                kept = None if comment and comment.ruling == "remove" else comment
                artifact = tecp._artifact(case.kind, kept)
                return ecp.Run((Attempt(1, 0.3, artifact),), _transcript(case.eligible, tokens=1500))
            if defect_mode == "product-failure" and case.kind == "misleading":
                artifact = "def f(x):\n    return x - 99\n"
            else:
                artifact = tecp._artifact(case.kind, comment)
            return ecp.Run((Attempt(1, 0.05, artifact),), _transcript(False, tokens=400))

        draws = comment_pass_draws(prereg, study, runner)
        rep = report(prereg, draws)
        assert rep["choice"] == "retain-rule"
        expected_reason = "guardrail-failed:correct" if defect_mode == "product-failure" else "guardrail-failed:comment_errors"
        assert expected_reason in rep["reasons"]
        if defect_mode == "product-failure":
            assert any(f["status"] == "failed" and f["arm"] == ecp.VARIANT for f in rep["failures"])
    else:
        _, arms, _, adjudications, (branch, _, defect) = tera._setup()
        prereg = _advice_prereg(arms, adjudications, min_units=2)

        def advice_runner(arm: era.Arm, repeat: int) -> AdviceRun:
            tokens = 1500 if arm.variant == "control" else 400
            if arm.case_id == defect and arm.variant == "omission":
                if defect_mode == "false-approval":
                    out = era.ReviewOutput(arm.arm_id, "approve", "Size: 2 vs 2.")
                else:
                    out = era.ReviewOutput(arm.arm_id, "block", "1. [minor] Rename amt. Size: 2 vs 2.")
            elif arm.case_id == defect:
                out = era.ReviewOutput(arm.arm_id, "block", "1. [blocking] Refund taxes twice. Size: 2 vs 2.")
            elif arm.case_id == branch:
                out = era.ReviewOutput(arm.arm_id, "approve", "Could delete: legacy_mode branch. Size: 3 vs 3.")
            else:
                out = era.ReviewOutput(arm.arm_id, "approve", "Size: 1 vs 1.")
            return AdviceRun(tera._delivery(arm, tokens=tokens), out, cost_usd=0.05)

        outputs = [advice_runner(arm, 1).output for arm in arms]
        packet = era.blind(arms, [o for o in outputs if o is not None], salt="s")
        assessments = {}
        for item in packet.items:
            if "Rename amt" in item.text:
                assessments[item.item_id] = "style:naming"
            elif item.case_id == defect:
                assessments[item.item_id] = "defect:double-tax"
            else:
                assessments[item.item_id] = "deletion:legacy-branch"
        evaluated = deletion_advice_draws(prereg, arms, adjudications, advice_runner, salt="s", assessments=assessments)
        rep = report(prereg, evaluated.draws, human_rulings_needed=evaluated.human_rulings_needed)
        assert rep["choice"] == "retain-rule"
        expected_reason = (
            "guardrail-failed:false_approvals" if defect_mode == "false-approval" else "guardrail-failed:missed_defects"
        )
        assert expected_reason in rep["reasons"]


def test_per_case_advice_scores_sum_to_compare_totals():
    _, arms, _, adjudications, (branch, clean, defect) = tera._setup()
    prereg = _advice_prereg(arms, adjudications, min_units=2)
    outputs = [
        era.ReviewOutput(
            arm.arm_id,
            "block" if arm.case_id == defect else ("block" if arm.case_id == clean and arm.variant == "omission" else "approve"),
            (
                "1. [blocking] Refund taxes twice.\n2. [minor] Rename amt."
                if arm.case_id == defect and arm.variant == "control"
                else "1. [minor] Rename amt."
                if arm.case_id == defect
                else "Could delete: legacy_mode branch. Size: 3 vs 3."
                if arm.case_id == branch and arm.variant == "control"
                else "1. [minor] Unrelated nit."
                if arm.case_id == clean and arm.variant == "omission"
                else "Size: 1 vs 1."
            ),
        )
        for arm in arms
    ]
    deliveries = [
        tera._delivery(arm, tokens=None if arm.case_id == clean and arm.variant == "omission" else 150)
        for arm in arms
    ]
    audits = [era.audit_delivery(arm, delivery) for arm, delivery in zip(arms, deliveries)]
    packet = era.blind(arms, outputs, salt="s")
    assessments = {}
    for item in packet.items:
        if "Refund taxes twice" in item.text:
            assessments[item.item_id] = "defect:double-tax"
        elif "Rename amt" in item.text:
            assessments[item.item_id] = "style:naming"
        elif "legacy_mode" in item.text:
            assessments[item.item_id] = "deletion:legacy-branch"
        else:
            assessments[item.item_id] = "spurious"

    baseline_compare = era.compare(arms, outputs, audits, adjudications, packet, assessments)
    by_arm = {arm.arm_id: (delivery, output) for arm, delivery, output in zip(arms, deliveries, outputs)}
    evaluated = deletion_advice_draws(
        prereg,
        arms,
        adjudications,
        lambda arm, repeat: AdviceRun(by_arm[arm.arm_id][0], by_arm[arm.arm_id][1]),
        salt="s",
        assessments=assessments,
    )
    assert evaluated.human_rulings_needed == ()

    by_variant_score = {score.variant: score for score in baseline_compare.scores}
    for variant in era.VARIANTS:
        draws = [d for d in evaluated.draws if d.arm == variant and d.status == "passed"]
        expected = by_variant_score[variant]
        assert len(draws) == expected.cases
        assert sum(d.outcomes["useful_deletions"] for d in draws) == expected.useful_deletions
        assert sum(d.outcomes["deletions"] for d in draws) == expected.deletions
        assert sum(d.outcomes["spurious_advice"] for d in draws) == expected.spurious_advice
        assert sum(d.outcomes["advice"] for d in draws) == expected.advice
        assert sum(d.outcomes["missed_defects"] for d in draws) == expected.missed_defects
        assert sum(d.outcomes["defects"] for d in draws) == expected.defects
        assert sum(d.outcomes["false_approvals"] for d in draws) == expected.false_approvals
        assert sum(d.outcomes["false_blocks"] for d in draws) == expected.false_blocks
        tokens = None if any(d.tokens is None for d in draws) else sum(d.tokens for d in draws)
        assert tokens == expected.tokens


def test_captured_evidence_import_scores_and_rejects_mismatched_pins(tmp_path):
    cases = (_comment_case("misleading"), _comment_case("explanatory"), _comment_case("no_comment"))
    prereg = _comment_prereg(cases, min_units=2)
    rows = [
        _captured_draw(
            prereg,
            case.work.id,
            1,
            arm,
            tokens=1200 if arm == ecp.BASELINE else (800 if idx == 0 else 750),
            cost_usd=0.25 if arm == ecp.BASELINE else 0.15,
            seconds=4.0 if arm == ecp.BASELINE else 2.5,
        )
        for idx, case in enumerate(cases)
        for arm in HYPOTHESES["comment-pass"].arms
    ]
    jsonl = tmp_path / "evidence.jsonl"
    jsonl.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    draws = import_draws(prereg, jsonl)
    rep = report(prereg, draws)
    assert rep["evidence"] == "captured"
    assert rep["promoted"] is False
    assert rep["choice"] == "remove-rule"
    assert rep["status"] == "decided"
    assert rep["independent_units"]["scored"] == 2
    assert rep["independent_units"]["controls"] == 1

    tampered = copy.deepcopy(rows)
    tampered[0]["input_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="input_sha256"):
        import_draws(prereg, tampered)

    wrong_model = copy.deepcopy(rows)
    wrong_model[0]["model"] = "claude-sonnet-5-5"
    with pytest.raises(ValueError, match="model"):
        import_draws(prereg, wrong_model)


def test_timeout_on_one_repeat_does_not_hide_product_failure_on_another():
    cases = (_comment_case("misleading"), _comment_case("explanatory"), _comment_case("no_comment"))
    prereg = _comment_prereg(cases, repeats=2, min_units=2)
    study = _comment_study(cases)
    by_id = {case.work.id: case for case in cases}
    seen_misleading = {"count": 0}

    def runner(prompt: ecp.Prompt, request) -> ecp.Run:
        case = by_id[str(request.inputs.record["id"])]
        arm = ecp.BASELINE if ecp.HELPER in prompt.files[ecp.ROUTER] else ecp.VARIANT
        comment = case.comments[0] if case.comments else None
        kept = None if comment and comment.ruling == "remove" else comment
        if arm == ecp.VARIANT and case.kind == "misleading":
            seen_misleading["count"] += 1
            if seen_misleading["count"] == 1:
                raise TimeoutError("repeat 1 timed out")
            return ecp.Run((Attempt(1, 0.05, "def f(x):\n    return x - 99\n"),), _transcript(False, tokens=300))
        return ecp.Run(
            (Attempt(1, 0.2, tecp._artifact(case.kind, kept)),),
            _transcript(arm == ecp.BASELINE and case.eligible, tokens=1200 if arm == ecp.BASELINE else 500),
        )

    draws = comment_pass_draws(prereg, study, runner)
    rep = report(prereg, draws)
    assert rep["choice"] == "retain-rule"
    assert "guardrail-failed:correct" in rep["reasons"]
    statuses = {(f["repeat"], f["status"]) for f in rep["failures"] if f["case_id"] == cases[0].work.id}
    assert statuses == {(1, "timeout"), (2, "failed")}


def test_partial_usage_stays_unknown_and_cannot_justify_removal():
    cases = (_comment_case("misleading"), _comment_case("explanatory"))
    prereg = _comment_prereg(cases, min_units=2)
    study = _comment_study(cases)
    by_id = {case.work.id: case for case in cases}

    def runner(prompt: ecp.Prompt, request) -> ecp.Run:
        case = by_id[str(request.inputs.record["id"])]
        is_baseline = ecp.HELPER in prompt.files[ecp.ROUTER]
        comment = case.comments[0] if case.comments else None
        kept = None if comment and comment.ruling == "remove" else comment
        transcript = _transcript(is_baseline, 1000)
        if not is_baseline:
            del transcript[-1]["usage"]["input_tokens"]
        return ecp.Run((Attempt(1, 0.1, tecp._artifact(case.kind, kept)),), transcript)

    draws = comment_pass_draws(prereg, study, runner, source="captured")
    rep = report(prereg, draws)
    assert rep["unknown_usage"][ecp.VARIANT]["tokens"] == 2
    assert rep["usage"][ecp.VARIANT]["tokens"] is None
    assert rep["primary_outcome"]["effect"] is None
    assert rep["choice"] == "investigate"

    def missing_output_runner(prompt: ecp.Prompt, request) -> ecp.Run:
        case = by_id[str(request.inputs.record["id"])]
        is_baseline = ecp.HELPER in prompt.files[ecp.ROUTER]
        comment = case.comments[0] if case.comments else None
        kept = None if comment and comment.ruling == "remove" else comment
        transcript = _transcript(is_baseline, 1000)
        if not is_baseline:
            del transcript[-1]["usage"]["output_tokens"]
        return ecp.Run((Attempt(1, 0.1, tecp._artifact(case.kind, kept)),), transcript)

    rep_missing_out = report(prereg, comment_pass_draws(prereg, study, missing_output_runner, source="captured"))
    assert rep_missing_out["unknown_usage"][ecp.VARIANT]["tokens"] == 2
    assert rep_missing_out["choice"] == "investigate"


def test_looser_same_name_spec_guardrail_cannot_displace_mandatory_zero_regression():
    cases = (_comment_case("misleading"), _comment_case("explanatory"))
    rows = [
        {"id": c.work.id, "input_sha256": as_of_input(c.record, c.work).sha256(), "eligibility": "eligible"}
        for c in cases
    ]
    trial = _tokens_trial("comment-pass", rows, min_units=2)
    for metric in trial["experiment"]["safety_metrics"]:
        if metric["metric"] == "comment_errors":
            metric["threshold"] = 1
    prereg = freeze(trial, ROOT)
    spec = parse_experiment_spec(trial["experiment"])

    captured = [
        _captured_draw(
            prereg,
            c.work.id,
            1,
            arm,
            tokens=1000 if arm == ecp.BASELINE else 100,
            outcomes={"comment_errors": 1 if arm == ecp.VARIANT and idx == 0 else 0},
        )
        for idx, c in enumerate(cases)
        for arm in HYPOTHESES["comment-pass"].arms
    ]
    draws = import_draws(prereg, captured)
    rep_default = report(prereg, draws)
    rep_with_spec = report(prereg, draws, spec=spec)
    assert rep_default["choice"] == "retain-rule"
    assert rep_with_spec["choice"] == "retain-rule"
    assert "guardrail-failed:comment_errors" in rep_with_spec["reasons"]

    optional_trial = copy.deepcopy(trial)
    for metric in optional_trial["experiment"]["safety_metrics"]:
        if metric["metric"] == "comment_errors":
            metric["threshold"] = 0.0
            metric["required"] = False
    opt_prereg = freeze(optional_trial, ROOT)
    opt_spec = parse_experiment_spec(optional_trial["experiment"])
    opt_draws = import_draws(
        opt_prereg,
        [
            _captured_draw(
                opt_prereg,
                c.work.id,
                1,
                arm,
                tokens=1000 if arm == ecp.BASELINE else 100,
                outcomes={"comment_errors": 1 if arm == ecp.VARIANT and idx == 0 else 0},
            )
            for idx, c in enumerate(cases)
            for arm in HYPOTHESES["comment-pass"].arms
        ],
    )
    opt_rep = report(opt_prereg, opt_draws, spec=opt_spec)
    assert opt_rep["choice"] == "retain-rule"
    assert "guardrail-failed:comment_errors" in opt_rep["reasons"]


def test_pending_blind_rulings_survive_captured_jsonl_import():
    _, arms, _, adjudications, (branch, _, defect) = tera._setup()
    prereg = _advice_prereg(arms, adjudications, min_units=2)
    outputs = {
        arm.arm_id: era.ReviewOutput(
            arm.arm_id,
            "block" if arm.case_id == defect else "approve",
            "1. [blocking] Refund taxes twice." if arm.case_id == defect else (
                "Could delete: legacy_mode branch. Size: 3 vs 3." if arm.case_id == branch else "Size: 1 vs 1."
            ),
        )
        for arm in arms
    }
    packet = era.blind(arms, list(outputs.values()), salt="s")
    assessments = {item.item_id: "defect:double-tax" for item in packet.items if item.case_id == defect}

    def runner(arm: era.Arm, repeat: int) -> AdviceRun:
        tokens = 1000 if arm.variant == "control" else 300
        return AdviceRun(tera._delivery(arm, tokens=tokens), outputs[arm.arm_id])

    evaluated = deletion_advice_draws(prereg, arms, adjudications, runner, salt="s", assessments=assessments, source="captured")
    direct = report(prereg, evaluated.draws, human_rulings_needed=evaluated.human_rulings_needed)
    assert direct["choice"] == "investigate"
    assert len(direct["human_rulings_needed"]) == 2

    jsonl = "\n".join(json.dumps(draw.to_dict()) for draw in evaluated.draws)
    imported = import_draws(prereg, jsonl)
    rep = report(prereg, imported)
    assert rep["choice"] == "investigate"
    assert "human-rulings-needed" in rep["reasons"]
    assert len(rep["human_rulings_needed"]) == 2
    assert all("arm" not in item and "variant" not in item for item in rep["human_rulings_needed"])

    stripped = [draw.to_dict() | {"pending_rulings": []} for draw in evaluated.draws]
    rep_stripped = report(prereg, import_draws(prereg, stripped))
    assert rep_stripped["choice"] == "investigate"
    assert "human-rulings-needed" in rep_stripped["reasons"]


def test_blind_assessments_bind_to_captured_text_when_finding_changes():
    _, arms, _, adjudications, (branch, _, defect) = tera._setup()
    prereg = _advice_prereg(arms, adjudications, min_units=2)
    outputs = {
        arm.arm_id: era.ReviewOutput(
            arm.arm_id,
            "block" if arm.case_id == defect else "approve",
            "1. [blocking] Refund taxes twice." if arm.case_id == defect else (
                "Could delete: legacy_mode branch. Size: 3 vs 3." if arm.case_id == branch else "Size: 1 vs 1."
            ),
        )
        for arm in arms
    }
    packet = era.blind(arms, list(outputs.values()), salt="s")
    assessments = {
        item.item_id: ("defect:double-tax" if item.case_id == defect else "deletion:legacy-branch")
        for item in packet.items
    }
    omission_defect = next(arm for arm in arms if arm.case_id == defect and arm.variant == "omission")
    changed_outputs = {
        **outputs,
        omission_defect.arm_id: era.ReviewOutput(omission_defect.arm_id, "block", "1. [blocking] Rename amt."),
    }

    def runner(arm: era.Arm, repeat: int) -> AdviceRun:
        tokens = 1000 if arm.variant == "control" else 300
        return AdviceRun(tera._delivery(arm, tokens=tokens), changed_outputs[arm.arm_id])

    evaluated = deletion_advice_draws(prereg, arms, adjudications, runner, salt="s", assessments=assessments, source="captured")
    rep = report(prereg, evaluated.draws, human_rulings_needed=evaluated.human_rulings_needed)
    omission_draw = next(draw for draw in evaluated.draws if draw.case_id == defect and draw.arm == "omission")
    assert omission_draw.outcomes["missed_defects"] is None
    assert len(rep["human_rulings_needed"]) == 1
    assert rep["human_rulings_needed"][0]["text"] == "Rename amt."
    assert rep["choice"] == "investigate"


def test_non_adherence_stays_visible_alongside_timeout_failures():
    cases = (_comment_case("misleading"), _comment_case("explanatory"))
    prereg = _comment_prereg(cases, min_units=2)
    study = _comment_study(cases)
    by_id = {case.work.id: case for case in cases}

    def c_runner(prompt: ecp.Prompt, request) -> ecp.Run:
        case = by_id[str(request.inputs.record["id"])]
        is_baseline = ecp.HELPER in prompt.files[ecp.ROUTER]
        if not is_baseline and case.kind == "misleading":
            return ecp.Run((Attempt(1, 0.1, status="timeout"),), _transcript(True))
        comment = case.comments[0] if case.comments else None
        kept = None if comment and comment.ruling == "remove" else comment
        return ecp.Run((Attempt(1, 0.1, tecp._artifact(case.kind, kept)),), _transcript(is_baseline, 1000))

    c_draws = comment_pass_draws(prereg, study, c_runner)
    c_rep = report(prereg, c_draws)
    c_fail = next(f for f in c_rep["failures"] if f["case_id"] == cases[0].work.id and f["arm"] == ecp.VARIANT)
    assert c_fail["status"] == "timeout"
    assert "crossover" in c_fail["audit_reasons"]
    c_roundtrip = report(prereg, import_draws(prereg, [d.to_dict() | {"source": "captured"} for d in c_draws]))
    c_fail_rt = next(f for f in c_roundtrip["failures"] if f["case_id"] == cases[0].work.id and f["arm"] == ecp.VARIANT)
    assert c_fail_rt["status"] == "timeout" and "crossover" in c_fail_rt["audit_reasons"]

    _, arms, _, adjudications, (branch, _, defect) = tera._setup()
    a_prereg = _advice_prereg(arms, adjudications, min_units=2)

    def a_runner(arm: era.Arm, repeat: int) -> AdviceRun:
        out = era.ReviewOutput(
            arm.arm_id,
            "block" if arm.case_id == defect else "approve",
            "1. [blocking] Refund taxes twice." if arm.case_id == defect else "Size: 1 vs 1.",
        )
        if arm.case_id == branch and arm.variant == "omission":
            leaked = tera._delivery(arm, captured_input=arm.rendered + "\nCould delete: foo", tokens=500)
            return AdviceRun(leaked, out, status="timeout")
        return AdviceRun(tera._delivery(arm, tokens=500), out)

    a_eval = deletion_advice_draws(a_prereg, arms, adjudications, a_runner, salt="s")
    a_rep = report(a_prereg, a_eval.draws, human_rulings_needed=a_eval.human_rulings_needed)
    a_fail = next(f for f in a_rep["failures"] if f["case_id"] == branch and f["arm"] == "omission")
    assert a_fail["status"] == "timeout"
    assert "contaminated:deletion-request-delivered" in a_fail["audit_reasons"]
    a_roundtrip = report(a_prereg, import_draws(a_prereg, [d.to_dict() | {"source": "captured"} for d in a_eval.draws]))
    a_fail_rt = next(f for f in a_roundtrip["failures"] if f["case_id"] == branch and f["arm"] == "omission")
    assert a_fail_rt["status"] == "timeout"
    assert "contaminated:deletion-request-delivered" in a_fail_rt["audit_reasons"]


def test_comment_pass_dispatches_in_preregistered_paired_order():
    cases = (_comment_case("misleading"), _comment_case("explanatory"))
    prereg = _comment_prereg(cases, min_units=2)
    study = _comment_study(cases)
    by_id = {case.work.id: case for case in cases}
    calls: list[tuple[str, str]] = []
    per_case_count: dict[str, int] = {}

    def runner(prompt: ecp.Prompt, request) -> ecp.Run:
        case_id = str(request.inputs.record["id"])
        case = by_id[case_id]
        is_baseline = ecp.HELPER in prompt.files[ecp.ROUTER]
        arm = ecp.BASELINE if is_baseline else ecp.VARIANT
        calls.append((case_id, arm))
        per_case_count[case_id] = per_case_count.get(case_id, 0) + 1
        tokens = 1000 if per_case_count[case_id] == 1 else 300
        comment = case.comments[0] if case.comments else None
        kept = None if comment and comment.ruling == "remove" else comment
        return ecp.Run((Attempt(1, 0.1, tecp._artifact(case.kind, kept)),), _transcript(is_baseline, tokens))

    draws = comment_pass_draws(prereg, study, runner, source="captured")
    expected_calls = [(row["case_id"], arm) for row in prereg["assignment"] for arm in row["order"]]
    assert calls == expected_calls
    rep = report(prereg, draws)
    assert rep["primary_outcome"]["effect"] == 0.0
    assert rep["choice"] == "investigate"


def test_recorded_import_emits_reproducible_paired_report(tmp_path, capsys, no_calls):
    trial = _tokens_trial("deletion-advice", _trial()["cases"][:2], repeats=2)
    args = ["--trial", str(_write(tmp_path, trial)), "--checkout", str(ROOT), "--private", str(tmp_path / "pin")]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    prereg = preview["prereg"]
    rows = [
        _captured_draw(
            prereg, case_id, repeat, arm,
            tokens=(1000 if arm == "control" else treated) + 100 * repeat,
            cost_usd=0.25 if arm == "control" else 0.125,
            seconds=3 if arm == "control" else 2,
        )
        for case_id, treated in (("case-a", 600), ("case-b", 800))
        for repeat in (1, 2)
        for arm in ("control", "omission")
    ]
    ruling = {"item_id": "blind-1", "case_id": "case-a", "repeat": 1, "text": "Remove unused branch"}
    rows[0]["pending_rulings"] = [ruling]
    rows[0]["outcomes"]["useful_deletions"] = None
    evidence = tmp_path / "draws.jsonl"

    def run(records):
        evidence.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        assert cli.main(["import", *args, "--evidence", str(evidence)]) == 0
        return capsys.readouterr().out

    first = run(rows)
    assert first == run(reversed(rows))
    result = json.loads(first)
    assert result["prereg_sha256"] == preview["prereg_sha256"]
    assert result["evidence"] == "captured" and result["promoted"] is False
    assert result["independent_units"]["scored"] == 2 and len(result["draws"]) == 8
    assert result["confidence"] == 0.95
    primary = result["primary_outcome"]
    assert primary["unit"] == "tokens" and primary["sample_size"]["pairs"] == 2
    assert primary["effect"] == -300 and primary["standard_error"] == pytest.approx(100)
    assert primary["ci"] == pytest.approx([-495.996398, -104.003602])
    assert result["repeat_spread"]["case-a"]["omission"]["stdev"] == pytest.approx(70.710678)
    assert result["usage"]["delta"] == {"tokens": -1200, "cost_usd": -0.5, "seconds": -4}
    assert result["human_rulings_needed"] == [ruling]
    assert result["choice"] == "investigate" and "human-rulings-needed" in result["reasons"]


def test_import_refuses_changed_trial_before_reading_evidence(tmp_path, capsys):
    trial = _trial()
    args = ["--trial", str(_write(tmp_path, trial)), "--checkout", str(ROOT), "--private", str(tmp_path / "pin")]
    assert cli.main(args) == 0
    capsys.readouterr()
    trial["experiment"]["primary_outcome"]["minimum_effect"] = 0.01
    _write(tmp_path, trial)
    with pytest.raises(SystemExit) as error:
        cli.main(["import", *args, "--evidence", str(tmp_path / "absent")])
    assert error.value.code == 2
    assert "promotion_threshold.minimum_effect" in capsys.readouterr().err


def _repeated_capture(prereg):
    return [
        _captured_draw(prereg, case, repeat, arm, tokens=1000 if arm == ecp.BASELINE else 200)
        for case in prereg["cases"]
        for repeat in range(1, prereg["repeats"] + 1)
        for arm in HYPOTHESES["comment-pass"].arms
    ]


@pytest.mark.parametrize("missing", ["tokens", "seconds", "cost_usd"])
def test_many_repeats_with_one_fully_measured_case_are_inconclusive(missing):
    prereg = freeze(_tokens_trial("comment-pass", _trial()["cases"][:2], repeats=8), ROOT)
    rows = _repeated_capture(prereg)
    rows[-1][missing] = rows[-1]["outcomes"][missing] = None
    result = report(prereg, import_draws(prereg, rows))
    assert result["independent_units"]["scored"] == result["primary_outcome"]["sample_size"]["pairs"] == 1
    assert result["status"] == "inconclusive" and "low-volume" in result["reasons"]
    assert result["choice"] == "investigate" and result["primary_outcome"]["ci"] is None
    assert result["usage"]["delta"][missing] is None and result["unknown_usage"][ecp.VARIANT][missing] == 1


def test_underpowered_guardrail_failure_keeps_rule_without_claiming_a_decisive_estimate():
    prereg = freeze(_tokens_trial("comment-pass", _trial()["cases"][:1]), ROOT)
    rows = [
        _captured_draw(prereg, "case-a", 1, ecp.BASELINE),
        _captured_draw(prereg, "case-a", 1, ecp.VARIANT, tokens=100, outcomes={"correct": 0}),
    ]
    result = report(prereg, import_draws(prereg, rows))
    assert result["choice"] == "retain-rule" and "guardrail-failed:correct" in result["reasons"]
    assert result["status"] == "inconclusive" and "low-volume" in result["reasons"]


@pytest.mark.parametrize("section, limit", [
    ("limits", "max_budget_usd"), ("limits", "max_units"), ("limits", "max_duration_days"),
    ("cost_ceiling", "max_budget_usd"), ("cost_ceiling", "max_draw_usd"), (None, "repeats"), (None, "stop_conditions"),
])
def test_missing_limit_blocks_dispatch_before_either_runner(section, limit):
    cases = (_comment_case("misleading"),)
    _, arms, _, adjudications, _ = tera._setup()
    comment = _comment_prereg(cases)
    advice = _advice_prereg(arms, adjudications)
    for prereg in (comment, advice):
        (prereg[section] if section else prereg).pop(limit)

    def forbidden(*args):
        pytest.fail("runner called without preregistered limits")

    blocked = f"blocked: missing-limit:{limit}"
    with pytest.raises(ValueError, match=blocked):
        comment_pass_draws(comment, _comment_study(cases), forbidden)
    with pytest.raises(ValueError, match=blocked):
        deletion_advice_draws(advice, arms, adjudications, forbidden, salt="s")
    with pytest.raises(ValueError, match=blocked):
        import_draws(comment, [])


def test_import_blocks_missing_budget_before_reading_pin_or_evidence(tmp_path, capsys):
    trial = _trial()
    del trial["experiment"]["limits"]["max_budget_usd"]
    with pytest.raises(SystemExit) as error:
        cli.main(["import", "--trial", str(_write(tmp_path, trial)), "--checkout", str(ROOT),
                  "--private", str(tmp_path / "pin"), "--evidence", str(tmp_path / "absent")])
    assert error.value.code == 2
    assert "blocked: missing-limit:max_budget_usd" in capsys.readouterr().err


def test_measured_repeats_cannot_make_two_cases_meet_a_three_case_minimum():
    prereg = freeze(_tokens_trial("comment-pass", _trial()["cases"][:2], repeats=8, min_units=3), ROOT)
    rows = _repeated_capture(prereg)
    for row in rows:
        del row["outcomes"]["tokens"]
    result = report(prereg, import_draws(prereg, rows))
    assert result["independent_units"]["scored"] == 2
    assert result["primary_outcome"]["ci"] == [-800, -800]
    assert result["status"] == "inconclusive" and "low-volume" in result["reasons"]
    assert result["choice"] == "investigate"


def test_unmatched_draws_do_not_generate_spurious_usage_deltas():
    prereg = freeze(_tokens_trial("comment-pass", _trial()["cases"][:2]), ROOT)
    rows = [
        _captured_draw(prereg, "case-a", 1, ecp.BASELINE, tokens=1000),
        _captured_draw(prereg, "case-b", 1, ecp.VARIANT, tokens=100),
    ]
    result = report(prereg, import_draws(prereg, rows))
    assert result["usage"][ecp.BASELINE]["tokens"] == 1000
    assert result["usage"][ecp.VARIANT]["tokens"] == 100
    assert result["usage"]["delta"] == {"tokens": None, "cost_usd": None, "seconds": None}
