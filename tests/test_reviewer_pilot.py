import hashlib
import json
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from lib import review_worker, reviewer_pilot
from lib.eval_prompt_cost import ProviderUsage
from lib.experiment_shadow import ModelDescriptor
from lib.experiment_spec import AssignmentSubject, assign_experiment, parse_experiment_spec
from lib.reviewer_trial import Assessment, ReviewAdapter
from scripts import reviewer_pilot as cli, route_trial_report
from scripts.route_trial_report import parse_spec
from tests.test_experiment_spec import _valid_mapping
from tests.test_review_cohort import PROJECT, recorded as recorded
from tests.test_route_trial_report import B, DAY, _pin, _spec, _unit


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


@pytest.fixture
def no_worker_calls(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("pilot attempted worker preflight or launch")

    monkeypatch.setattr(review_worker, "build_review_adapter", forbidden)
    monkeypatch.setattr(review_worker, "_run_worker", forbidden)


def test_default_preview_pins_decisions_without_calls(tmp_path, inputs, spec, no_worker_calls, capsys):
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


def test_prepare_worker_only_returns_pinned_config_without_calls(tmp_path, spec, inputs, no_worker_calls, monkeypatch):
    plan = _preview(tmp_path, spec)
    directory = tmp_path / "pilot"
    plan.pin(directory)
    cases = {row["action"]: row["case_id"] for row in plan.summary()["cases"]}
    config = review_worker.ReviewWorkerConfig(
        "claude", ModelDescriptor("claude-opus-4-6"), max_cost_usd=0.5, reviewed=True, isolated=True,
    )
    kwargs = dict(directory=directory, case_id=cases["would-run"], config=config, launch=True, spare_capacity=True)
    for change in ({"launch": False}, {"spare_capacity": False}, {"case_id": cases["skip"]},
                   {"config": replace(config, reviewed=False)}, {"config": replace(config, isolated=False)},
                   {"config": replace(config, max_cost_usd=1)},
                   {"config": replace(config, model=ModelDescriptor("claude-other"))}):
        with pytest.raises(PermissionError):
            plan.prepare_worker(**{**kwargs, **change})
    assert plan.prepare_worker(**kwargs) is config
    with monkeypatch.context() as patch:
        patch.setattr(review_worker, "REVIEW_RESPONSE_SCHEMA", {})
        with pytest.raises(PermissionError, match="prompt"):
            plan.prepare_worker(**kwargs)
    (directory / "plan.json").write_text("{}")
    with pytest.raises(PermissionError, match="plan"):
        plan.prepare_worker(**kwargs)


def _adapter(review, harness="claude"):
    model = "claude-opus-4-6" if harness == "claude" else "gpt-5"
    return ReviewAdapter(harness, ModelDescriptor(model), review, max_cost_usd=0.5, reviewed=True, isolated=True)


def _events(tmp_path):
    return [json.loads(line) for line in (tmp_path / "pilot" / "ledger.jsonl").read_bytes().splitlines()]


def _run(inputs, capsys, *adapters, flags=("--launch", "--spare-capacity")):
    assert cli.main(["run", *inputs, *flags], adapters=adapters) == 0
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def no_delivery(monkeypatch):
    from lib.github_actions import GitHubReviewActions
    from lib.queue import SQLiteJobQueue

    for owner, method in ((GitHubReviewActions, "post_issue_comment"), (GitHubReviewActions, "merge"),
                          (SQLiteJobQueue, "enqueue")):
        monkeypatch.setattr(owner, method, lambda *a, **kw: pytest.fail("unexpected delivery"))


def test_seeded_run_reserves_before_review_and_replay_cannot_spend_twice(tmp_path, inputs, capsys, no_delivery):
    assert cli.main(inputs) == 0
    preview = json.loads(capsys.readouterr().out)
    selected, = [row for row in preview["cases"] if row["action"] == "would-run"]
    snapshot = (tmp_path / "snapshot.db").read_bytes()
    calls = []

    def review(request):
        calls.append((_events(tmp_path)[-1], hashlib.sha256(request.payload.encode()).hexdigest()))
        return Assessment(request.model_id, "block", cost_usd=0.12, usage=ProviderUsage(100, 20, 10))

    result = _run(inputs, capsys, _adapter(review))
    assert result["skips"] == {"not_sampled": 1, "sibling-allocation": 1}
    assert result["spent_usd"] == 0.12 and result["completed"] == 1
    assert "block" not in json.dumps(result)
    reservation, digest = calls[0]
    assert reservation["event"] == "reserve" and reservation["case_id"] == selected["case_id"]
    assert digest == selected["input_sha256"]
    ledger = tmp_path / "pilot" / "ledger.jsonl"
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o600
    settled = _events(tmp_path)[-1]
    assert settled["event"] == "settle" and settled["record"]["verdict"] == "block"
    assert settled["record"]["usage"]["tokens_out"] == 10
    assert "Price item" not in ledger.read_text()
    again = _run(inputs, capsys, _adapter(review))
    assert again["skips"]["duplicate_case"] == 1 and again["spent_usd"] == 0.12
    assert len(calls) == 1 and (tmp_path / "snapshot.db").read_bytes() == snapshot


def _pin_pair(tmp_path, inputs, spec, capsys, **limits):
    shadow = spec["shadow_experiment"]
    shadow["sample_rule"]["salt"] = "pilot-14"
    shadow["limits"].update(limits)
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    assert cli.main(inputs) == 0
    assert json.loads(capsys.readouterr().out)["selected"] == 2


def test_refuses_before_launch_and_honors_actual_primary(tmp_path, spec, inputs, capsys):
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("UPDATE job_exposure SET harness='claude' WHERE job_id='9-review-1'")
    _pin_pair(tmp_path, inputs, spec, capsys)
    calls = []

    def review(request):
        calls.append(request.model_id)
        return Assessment(request.model_id, "approve", cost_usd=0)

    adapters = [_adapter(review, name) for name in ("claude", "codex")]
    for flags, reason in [(("--launch",), "no_spare_capacity"), (("--spare-capacity",), "launch_required")]:
        result = _run(inputs, capsys, *adapters, flags=flags)
        assert result["skips"][reason] == 2
    assert _run(inputs, capsys, replace(adapters[0], isolated=False))["skips"]["isolation_required"] == 2
    assert not calls
    assert _run(inputs, capsys, *adapters)["completed"] == 2
    assert sorted(calls) == ["claude-opus-4-6", "gpt-5"]


@pytest.mark.parametrize("answer,category", [
    (TimeoutError(), "incomplete"), (InterruptedError(), "incomplete"),
    (OSError("private error"), "failed"), (None, "completed"),
])
def test_exhaustion_counts_unknown_cost_at_ceiling_across_runs(tmp_path, spec, inputs, capsys, answer, category):
    _pin_pair(tmp_path, inputs, spec, capsys, max_budget_usd=0.5)
    calls = []

    def review(request):
        calls.append(request.model_id)
        if answer:
            raise answer
        return Assessment(request.model_id, "block")

    for _ in range(2):
        result = _run(inputs, capsys, _adapter(review))
        assert result[category] == 1 and result["spent_usd"] == 0.5
        assert result["skips"]["budget_exhausted:max_budget_usd"] == 1
    assert len(calls) == 1
    assert "private error" not in str(_events(tmp_path))


def test_breach_stops_remaining_reviews_and_survives_restart(tmp_path, spec, inputs, capsys):
    _pin_pair(tmp_path, inputs, spec, capsys)
    calls = []

    def overrun(request):
        calls.append(request.model_id)
        return Assessment(request.model_id, "approve", cost_usd=0.51)

    for _ in range(2):
        result = _run(inputs, capsys, _adapter(overrun))
        assert result["stopped"] and result["failed"] == 1 and result["spent_usd"] == 0.51
    assert len(calls) == 1
    assert _events(tmp_path)[-1]["event"] == "stop"


def test_process_crash_leaves_a_charged_reservation(tmp_path, spec, inputs, capsys):
    _pin_pair(tmp_path, inputs, spec, capsys, max_budget_usd=0.5)
    crash = """
import os
from tests.test_reviewer_pilot import _adapter, cli
cli.main(adapters=(_adapter(lambda request: os._exit(73)),))
"""
    child = subprocess.run([sys.executable, "-c", crash, "run", *inputs, "--launch", "--spare-capacity"])
    assert child.returncode == 73
    assert _events(tmp_path)[-1]["event"] == "reserve"
    result = _run(inputs, capsys, _adapter(lambda request: pytest.fail("spent twice")))
    assert result["incomplete"] == 1 and result["spent_usd"] == 0.5
    assert result["skips"] == {"duplicate_case": 1, "budget_exhausted:max_budget_usd": 1, "sibling-allocation": 1}


def test_disposable_workers_hold_the_ledger_lock_through_teardown(tmp_path, spec, inputs, capsys, monkeypatch):
    from tests.test_review_worker import _stream_lines

    _pin_pair(tmp_path, inputs, spec, capsys, max_budget_usd=0.6)
    directories = []
    response = "\n".join(_stream_lines("claude", "claude-opus-4-6", cost_usd=0.1))
    worker = """
import fcntl, sys
assert "Price item" in sys.stdin.read()
with open(sys.argv[1], "rb") as stream:
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(sys.argv[2])
    else:
        sys.exit("ledger was unlocked during review")
"""

    def disposable(argv, *, cwd, prompt, **kwargs):
        if "--help" in argv:
            return " ".join(review_worker.REQUIRED_FLAGS["claude"].values()).encode()
        assert prompt.startswith(review_worker.build_review_prompt(""))
        assert not any(path.exists() for path in directories)
        directories.append(Path(cwd))
        return subprocess.check_output(
            [sys.executable, "-I", "-S", "-c", worker, tmp_path / "pilot" / "ledger.jsonl", response],
            cwd=cwd, input=prompt.encode(), env={},
        )

    monkeypatch.setattr(review_worker, "_run_worker", disposable)
    config = review_worker.ReviewWorkerConfig(
        "claude", ModelDescriptor("claude-opus-4-6"), max_cost_usd=0.5, reviewed=True, isolated=True,
    )
    built = review_worker.build_review_adapter(config)
    assert not built.refused
    result = _run(inputs, capsys, built.adapter)
    assert result["completed"] == 2 and result["spent_usd"] == 0.2
    assert len(set(directories)) == 2 and not any(path.exists() for path in directories)


def test_thousand_subjects_run_only_the_seeded_sample_once(tmp_path, spec, inputs, capsys, monkeypatch):
    from tests.test_eval_review_inputs import _candidate

    shadow = spec["shadow_experiment"]
    shadow["limits"].update(max_units=1000, max_shadow_samples=1000)
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    candidates = {f"{PROJECT}#{i}": _candidate(str(i), opted_in=True) for i in range(1000)}
    monkeypatch.setattr(reviewer_pilot.review_cohort, "_resolve", lambda *args: candidates.copy())
    monkeypatch.setattr(reviewer_pilot, "_primaries", lambda *args: dict.fromkeys(candidates, "codex"))
    assert cli.main(inputs) == 0
    preview = json.loads(capsys.readouterr().out)
    selected = [row["case_id"] for row in preview["cases"] if row["action"] == "would-run"]
    experiment = parse_experiment_spec(shadow)
    assert len(selected) == sum(assign_experiment(experiment, c.subject).assigned for c in candidates.values()) == 213
    adapter = _adapter(lambda request: Assessment(request.model_id, "approve", cost_usd=0.01))
    result = _run(inputs, capsys, adapter)
    assert result["completed"] == 213 and result["skips"] == {"not_sampled": 787}
    assert _run(inputs, capsys, adapter)["skips"]["duplicate_case"] == 213
    assert [e["case_id"] for e in _events(tmp_path) if e["event"] == "settle"] == selected


def test_rejects_changed_sample_or_broken_ledger_before_retry(tmp_path, spec, inputs, capsys, recorded):
    _pin_pair(tmp_path, inputs, spec, capsys)
    history = tmp_path / "history.jsonl"
    original = history.read_bytes()
    recorded[2]["opted_in"] = False
    history.write_text("".join(json.dumps(row) + "\n" for row in recorded))
    worker = _adapter(lambda request: pytest.fail("unexpected launch"))
    with pytest.raises(SystemExit):
        _run(inputs, capsys, worker)
    assert "ledger does not match" in capsys.readouterr().err
    history.write_bytes(original)
    with (tmp_path / "pilot" / "ledger.jsonl").open("ab") as stream:
        stream.write(b'{"event":"reserve"}\n')
    with pytest.raises(SystemExit):
        _run(inputs, capsys, worker)
    assert "invalid ledger" in capsys.readouterr().err


def test_unavailable_worker_releases_without_using_sample_limit(tmp_path, spec, inputs, capsys):
    _pin_pair(tmp_path, inputs, spec, capsys, max_shadow_samples=1)
    adapter = _adapter(lambda request: pytest.fail("unavailable worker launched"))
    result = _run(inputs, capsys, replace(adapter, model=replace(adapter.model, available=False)))
    assert result["spent_usd"] == 0 and result["skips"]["model_unavailable"] == 2
    assert [row["event"] for row in _events(tmp_path)] == ["pin", "reserve", "release", "reserve", "release"]


def test_capacity_is_checked_per_case_and_sample_limit_survives_restart(tmp_path, inputs, spec, capsys):
    _pin_pair(tmp_path, inputs, spec, capsys, max_shadow_samples=1)
    capacity = iter([False, True])
    worker = _adapter(lambda request: Assessment(request.model_id, "approve", cost_usd=0))
    first = reviewer_pilot.run(
        parse_spec(spec), directory=tmp_path / "pilot", db=tmp_path / "snapshot.db",
        history=tmp_path / "history.jsonl", checkout=tmp_path / "checkout", max_cost_usd=0.5,
        adapters=(worker,), launch=True, capacity=lambda: next(capacity),
    )
    assert first["skips"]["no_spare_capacity"] == 1 and first["completed"] == 1
    again = _run(inputs, capsys, worker)
    assert again["skips"]["budget_exhausted:max_shadow_samples"] == 1 and again["completed"] == 1


def _production(spec, tickets):
    rows, post_ship, judgments = [], [], []
    shadow = spec["shadow_experiment"]
    for ticket, route in tickets.items():
        assignment, review = _unit(route, ticket)["rows"]
        assignment.update(project=PROJECT, model_version="m1", prompt_version="p1")
        review.update(project=PROJECT)
        post_ship.append(dict(project=PROJECT, work_key=ticket, source=review.pop("post_ship_source"),
                              shipped_at=review.pop("shipped_at")))
        rows.extend((assignment, review))
        key = "\x1f".join([shadow["experiment_id"], shadow["sample_rule"]["salt"], f"{PROJECT}#{ticket}"])
        judgments.append(dict(case_id=hashlib.sha256(key.encode()).hexdigest(), family="xai", blinded=True,
                              verdict="approve", disposition="correct", material_miss=False))
    return {"rows": rows, "post_ship": post_ship}, judgments


def _export(tmp_path, inputs, capsys, outcomes, judgments, name="decision"):
    source, labels, output = tmp_path / "outcomes.json", tmp_path / "judgments.jsonl", tmp_path / name
    source.write_text(json.dumps(outcomes))
    labels.write_text("".join(json.dumps(row) + "\n" for row in judgments))
    assert cli.main(["export", *inputs, "--outcomes", str(source), "--judgments", str(labels),
                     "--output", str(output)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert "verdict" not in str(summary) and "work_key" not in str(summary)
    return json.loads((output / "spec.json").read_bytes()), json.loads((output / "evidence.json").read_bytes())


@pytest.fixture
def paired(tmp_path, spec, inputs, capsys, monkeypatch):
    with closing(sqlite3.connect(tmp_path / "snapshot.db")) as db, db:
        db.execute("UPDATE job_exposure SET harness='claude' WHERE job_id='9-review-1'")
    _pin_pair(tmp_path, inputs, spec, capsys)

    def review(request):
        return Assessment(request.model_id, "approve" if request.model_id == "gpt-5" else "block", cost_usd=0.1)

    with monkeypatch.context() as patch:
        patch.setattr(reviewer_pilot.time, "time", lambda: B)
        assert _run(inputs, capsys, _adapter(review), _adapter(review, "codex"))["completed"] == 2
    return _production(spec, {"8": "codex/gpt-5", "9": "claude/claude-opus-4-6"})


def test_export_joins_sampled_agreements_disposition_and_mature_delivery(tmp_path, inputs, paired, capsys):
    outcomes, judgments = paired
    spec, evidence = _export(tmp_path, inputs, capsys, outcomes, judgments)
    assert spec == json.loads((tmp_path / "pilot/plan.json").read_bytes())["spec"]
    assert evidence["coverage"] == {
        "disagreements": {"required": 1, "judged": 1}, "agreements": {"required": 1, "judged": 1},
    }
    assert {j["case_id"]: j["work_key"] for j in evidence["judgments"]} == {
        judgments[0]["case_id"]: "8", judgments[1]["case_id"]: "9",
    }
    assert all(j["disposition"] == "correct" and not j["material_miss"] for j in evidence["judgments"])
    assert {r["builder_family"] for r in evidence["intake"]} == {"google"}
    report = route_trial_report.build(spec, evidence)
    assert report["rehearsal"]["complete"] == 2
    assert all(u["verified"] for u in report["units"])
    assert report["identical_case"]["pairs"] == 2
    assert report["identical_case"]["effect"] == -0.5
    spec, partial = _export(tmp_path, inputs, capsys, outcomes, judgments[:1], "partial")
    assert partial["coverage"]["agreements"] == {"required": 1, "judged": 0}
    assert "missing-evidence:independent_judgment" in route_trial_report.build(spec, partial)["reasons"]
    judgments[0].update(verdict="block", disposition="false-approval", material_miss=True)
    spec, missed = _export(tmp_path, inputs, capsys, outcomes, judgments, "missed")
    assert route_trial_report.build(spec, missed)["reasons"] == ["material-miss:codex/gpt-5"]


@pytest.mark.parametrize("change", [
    {"family": "google"}, {"family": "openai"}, {"family": "anthropic"}, {"family": "unknown"},
    {"blinded": False}, {"model": "gpt-5"}, {"reviewer_harness": "claude"}, {"disposition": "unadjudicated"},
    {"material_miss": "false"},
])
def test_export_refuses_conflicted_or_unblinded_judgments(tmp_path, inputs, paired, capsys, change):
    outcomes, judgments = paired
    judgments[0].update(change)
    with pytest.raises(SystemExit):
        _export(tmp_path, inputs, capsys, outcomes, judgments)
    assert "judgment" in capsys.readouterr().err
    assert not (tmp_path / "decision").exists()


@pytest.mark.parametrize("scenario,reason", [
    ("shadow-only", "missing-evidence:intake"), ("calibration", "missing-evidence:intake"),
    ("immature", "immature-follow-up:codex/gpt-5"),
    ("underpowered", "insufficient-independent-units:codex/gpt-5"),
])
def test_report_reads_export_and_withholds(tmp_path, inputs, paired, capsys, scenario, reason):
    outcomes, judgments = paired
    if scenario == "shadow-only":
        for row in outcomes["rows"]:
            del row["assigned_route"]
    elif scenario == "calibration":
        controls = tmp_path / "controls.json"
        controls.write_text(json.dumps([{"repo": PROJECT, "ticket_id": i} for i in ("8", "9")]))
        inputs = [*inputs[:-1], str(tmp_path / "control-pilot"), "--calibration", str(controls)]
        assert cli.main(inputs) == 0
        assert json.loads(capsys.readouterr().out)["eligible"] == 0
    elif scenario == "immature":
        outcomes["post_ship"][0].update(shipped_at=B + 59 * DAY, mature=True, observed_seconds=30 * DAY)
    _, evidence = _export(tmp_path, inputs, capsys, outcomes, judgments)
    if scenario == "calibration":
        assert not any(evidence[k] for k in ("rows", "intake", "judgments", "post_ship"))
        excluded = {row["case_id"]: row["reason"] for row in evidence["excluded"]}
        assert all(excluded[j["case_id"]] == "calibration" for j in judgments)
    script = Path(__file__).resolve().parents[1] / "scripts/route_trial_report.py"
    report = json.loads(subprocess.check_output([
        sys.executable, script, "--spec", tmp_path / "decision/spec.json",
        "--evidence", tmp_path / "decision/evidence.json", "--json",
    ]))
    if scenario == "shadow-only":
        assert report["identical_case"]["pairs"] == 2
    assert report["identical_case"]["changes_mix"] is False
    assert report["recommendation"] == "withhold" and reason in report["reasons"]
    assert report["applied"] is False and report["simulation"] is None
    print(scenario, report["recommendation"], reason, "applied", report["applied"])


def test_export_only_qualifying_production_can_propose_a_mix(tmp_path, spec, inputs, capsys, monkeypatch):
    from tests.test_eval_review_inputs import _candidate

    tickets = {str(i): "codex/gpt-5" if i < 30 else "claude/claude-opus-4-6" for i in range(60)}
    candidates = {f"{PROJECT}#{i}": _candidate(i, opted_in=True) for i in tickets}
    primaries = {f"{PROJECT}#{i}": route.split("/")[0] for i, route in tickets.items()}
    monkeypatch.setattr(reviewer_pilot.review_cohort, "_resolve", lambda *args: candidates.copy())
    monkeypatch.setattr(reviewer_pilot, "_primaries", lambda *args: primaries)
    _preview(tmp_path, spec).pin(tmp_path / "pilot")
    outcomes, judgments = _production(spec, tickets)
    for row in outcomes["rows"]:
        if row["status"] == "complete" and int(row["work_key"]) < 15:
            row["status"] = "failed"
    outcomes["post_ship"] = outcomes["post_ship"][15:]
    pins, evidence = _export(tmp_path, inputs, capsys, outcomes, judgments)
    report = route_trial_report.build(pins, evidence)
    assert report["recommendation"] == "propose-mix", report["reasons"]
    assert report["applied"] is False and report["rehearsal"]["complete"] == 60


def test_export_replay_is_private_and_inert(tmp_path, inputs, paired, capsys, no_worker_calls, no_delivery):
    def snapshot():
        config = Path(__file__).resolve().parents[1] / "config"
        return {p: p.read_bytes() for root in (config, tmp_path) for p in root.rglob("*") if p.is_file()}

    first = _export(tmp_path, inputs, capsys, *paired)
    before = snapshot()
    second = _export(tmp_path, inputs, capsys, *paired, "again")
    after = snapshot()
    assert {p: after[p] for p in before} == before
    assert after.keys() - before.keys() == {tmp_path / "again" / f for f in ("spec.json", "evidence.json")}
    for path in after.keys() - before.keys():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert after[path] == before[tmp_path / "decision" / path.name]
    assert stat.S_IMODE((tmp_path / "again").stat().st_mode) == 0o700
    report = route_trial_report.build(*second)
    assert route_trial_report.build(*first) == report
    assert report["applied"] is False


def test_export_uses_pinned_seed_and_filters_unrelated_work(tmp_path, inputs, spec, paired, capsys):
    outcomes, judgments = paired
    outcomes["rows"][1]["first_review_verdict"] = "revise"
    judgments[0].update(disposition="false-block")
    extra, labels = _production(spec, {"7": "codex/gpt-5", "99": "codex/gpt-5"})
    outcomes["rows"] = list(reversed(outcomes["rows"])) + extra["rows"]
    outcomes["post_ship"] = {"records": outcomes["post_ship"] + extra["post_ship"]}
    pins, evidence = _export(tmp_path, inputs, capsys, outcomes, judgments + labels)
    assert evidence["coverage"]["agreements"] == {"required": 1, "judged": 1}
    assert evidence["required_judgments"] == [judgments[1]["case_id"]]
    assert {j["case_id"] for j in labels} <= {row["case_id"] for row in evidence["excluded"]}
    assert all({r["work_key"] for r in evidence[k]} == {"8", "9"} for k in ("rows", "judgments", "post_ship"))
    assert route_trial_report.build(pins, evidence)["rehearsal"]["complete"] == 2


def test_export_refuses_changed_plan_or_mismatched_pair(tmp_path, inputs, paired, capsys):
    path = tmp_path / "pilot/plan.json"
    original = path.read_bytes()
    path.write_text("{}")
    with pytest.raises(SystemExit):
        _export(tmp_path, inputs, capsys, *paired)
    assert "plan changed" in capsys.readouterr().err
    path.write_bytes(original)
    ledger = tmp_path / "pilot/ledger.jsonl"
    events = _events(tmp_path)
    events[-1]["record"]["input_sha256"] = "0" * 64
    ledger.write_text("".join(json.dumps(e, sort_keys=True, separators=(",", ":")) + "\n" for e in events))
    with pytest.raises(SystemExit):
        _export(tmp_path, inputs, capsys, *paired)
    assert "pinned case" in capsys.readouterr().err
    assert not (tmp_path / "decision").exists()


def test_export_never_relabels_unpinned_production_as_pinned(tmp_path, inputs, paired, capsys):
    outcomes, judgments = paired
    outcomes["rows"][0]["model_version"] = "old"
    del outcomes["rows"][2]["prompt_version"]
    report = route_trial_report.build(*_export(tmp_path, inputs, capsys, outcomes, judgments))
    assert report["recommendation"] == "withhold"
    assert report["rehearsal"]["units"] == 0
    assert len(report["separate_comparisons"]) == 2
    outcomes["rows"][1]["model_version"] = "m1"
    with pytest.raises(SystemExit):
        _export(tmp_path, inputs, capsys, outcomes, judgments, "ambiguous")
    assert "conflicting" in capsys.readouterr().err


def test_export_filters_future_intake_rows_and_preserves_builder_family(tmp_path, inputs, spec, paired, capsys):
    outcomes, judgments = paired
    cutoff = parse_spec(spec).cutoff

    future = json.loads(json.dumps(outcomes))
    future["rows"][0].pop("at", None)
    future["rows"][0]["created_at"] = cutoff + 1
    pins, evidence = _export(tmp_path, inputs, capsys, future, judgments, "future-intake")
    by_work_future = {row["work_key"]: row for row in evidence["intake"]}
    assert by_work_future["8"]["model_version"] is None
    assert by_work_future["8"]["prompt_version"] is None
    assert route_trial_report.build(pins, evidence)["rehearsal"]["units"] == 1

    same_family = json.loads(json.dumps(outcomes))
    same_family["rows"][0]["builder_family"] = "openai"
    pins, evidence = _export(tmp_path, inputs, capsys, same_family, judgments, "same-family")
    by_work = {row["work_key"]: row["builder_family"] for row in evidence["intake"]}
    assert by_work == {"8": "openai", "9": "google"}
    report = route_trial_report.build(pins, evidence)
    assert report["recommendation"] == "withhold"
    assert "same-family-review" in report["reasons"]
