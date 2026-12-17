import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import review_worker, reviewer_pilot
from lib.experiment_shadow import ModelDescriptor
from lib.github_actions import GitHubReviewActions
from lib.queue import SQLiteJobQueue
from lib.reviewer_trial import ReviewRequest
from scripts import reviewer_pilot_preflight, reviewer_pilot_rehearsal as rehearsal, route_trial_report
from tests.test_review_worker import launches

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reviewer_pilot_rehearsal.py"


@pytest.fixture
def offline(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("rehearsal contacted something outside the fixture")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    for owner, method in ((GitHubReviewActions, "post_issue_comment"), (GitHubReviewActions, "merge"),
                          (SQLiteJobQueue, "enqueue")):
        monkeypatch.setattr(owner, method, forbidden)
    monkeypatch.setenv("ORCH_DB", str(tmp_path / "live-orch.db"))
    launched = []
    popen = subprocess.Popen

    class Recording(popen):
        def __init__(self, args, *rest, **kwargs):
            launched.append(list(args))
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    return launched


def test_pair_parity_freezes_one_comparison_per_unit_and_runs_both_doubles(tmp_path, offline, monkeypatch):
    for name in ("build_review_adapter", "_run_worker"):
        monkeypatch.setattr(review_worker, name, lambda *a, **kw: pytest.fail("production worker used"))
    report = rehearsal.rehearse(tmp_path / "fixture")
    assert report["status"] == "passed", report["failure_reasons"]
    assert all(report["controls"].values())
    assert (report["simulated"], report["live_readiness"], report["applied"]) == (True, False, False)
    assert report["counts"] == {"eligible": 2, "selected": 2, "excluded": 2, "completed": 2, "failed": 0,
                                "incomplete": 0, "adapter_calls": {"claude": 1, "codex": 1}}
    assert report["exclusions"] == ["calibration", "sibling-allocation"]
    assert set(report["pins"]) == {"claude/claude-opus-4-6", "codex/gpt-5"}
    assert len(report["worker_prompt_sha256"]) == 64
    doubles = [argv for argv in offline if argv[0] == sys.executable]
    assert len(doubles) == 4 and all(argv[4] == rehearsal._DOUBLE for argv in doubles)
    assert {argv[0] for argv in offline} == {"git", sys.executable}
    assert set(report["negative_outcomes"]) == {
        "unavailable_adapter", "changed_inputs", "missing_judgment", "nonreturn", "repeat_run",
    }
    assert not (tmp_path / "live-orch.db").exists()
    assert str(tmp_path) not in json.dumps(report)


def test_rehearsal_replays_identically(tmp_path):
    assert rehearsal.rehearse(tmp_path / "one") == rehearsal.rehearse(tmp_path / "two")


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env).stdout


@pytest.mark.parametrize("hostile", ["GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_CONFIG_GLOBAL"])
def test_caller_git_environment_cannot_reach_outside_the_fixture(tmp_path, monkeypatch, hostile):
    clean = rehearsal.rehearse(tmp_path / "clean")
    foreign = tmp_path / "foreign"
    _git(tmp_path, "init", "-q", str(foreign))
    (foreign / "feature").write_text("pending\n")
    _git(foreign, "add", "feature")
    config = tmp_path / "gitconfig"
    config.write_text("[diff]\n\tnoprefix = true\n")
    value = {"GIT_DIR": foreign / ".git", "GIT_INDEX_FILE": foreign / ".git" / "index", "GIT_WORK_TREE": foreign,
             "GIT_CONFIG_GLOBAL": config}[hostile]
    files = sorted(foreign.rglob("*"))
    before = {path: path.read_bytes() for path in files if path.is_file()}
    monkeypatch.setenv(hostile, str(value))
    report = rehearsal.rehearse(tmp_path / "fixture")
    assert report["status"] == "passed", report["failure_reasons"]
    assert report["plan_sha256"] == clean["plan_sha256"]
    assert sorted(foreign.rglob("*")) == files
    assert {path: path.read_bytes() for path in files if path.is_file()} == before
    assert os.environ[hostile] == str(value)


def test_both_units_review_the_same_pre_fix_patch_not_the_later_repair(tmp_path):
    fixtures, requests = [], []

    def observed(fixture):
        fixtures.append(fixture)
        return tuple(rehearsal._observed(adapter, requests) for adapter in rehearsal.local_doubles(fixture))

    assert rehearsal.rehearse(tmp_path, adapter_factory=observed)["status"] == "passed"
    fixture, = fixtures
    assert fixture.git("rev-parse", "HEAD").strip() == fixture.repair
    first, second = (json.loads(payload) for _, payload in requests)
    assert sorted(harness for harness, _ in requests) == ["claude", "codex"]
    assert (first["base"], first["head"], first["diff"]) == (second["base"], second["head"], second["diff"])
    assert (first["base"], first["head"]) == (fixture.base, fixture.head)
    assert "+reviewed" in first["diff"] and "repair" not in first["diff"]


def test_local_doubles_run_the_worker_prompt_argv_env_and_stream_contracts(monkeypatch):
    used = []
    contracts = ("build_review_prompt", "build_worker_env", "build_claude_argv", "build_codex_argv",
                 "parse_claude_stream", "parse_codex_stream")
    for name in contracts:
        def spy(*args, _real=getattr(review_worker, name), _name=name, **kwargs):
            used.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(review_worker, name, spy)
    for harness, verdict in (("claude", "block"), ("codex", "approve")):
        adapter = rehearsal.local_double(harness, verdict)
        request = ReviewRequest("frozen payload", rehearsal.MODELS[harness], 0.5, threading.Event())
        answer = adapter.review(request)
        assert (answer.model_id, answer.verdict) == (rehearsal.MODELS[harness], verdict)
    assert answer.cost_usd is None and answer.usage.tokens_out == 1
    assert set(used) == set(contracts)


def test_a_double_refuses_argv_that_breaks_the_review_contract(monkeypatch):
    schema = {**review_worker.REVIEW_RESPONSE_SCHEMA, "required": ["verdict"]}
    monkeypatch.setattr(review_worker, "REVIEW_RESPONSE_SCHEMA", schema)
    request = ReviewRequest("frozen payload", "gpt-5", 0.5, threading.Event())
    with pytest.raises(subprocess.CalledProcessError):
        rehearsal.local_double("codex").review(request)


def test_a_missing_adapter_path_fails_the_rehearsal(tmp_path):
    report = rehearsal.rehearse(tmp_path, adapter_factory=lambda f: (rehearsal.local_double("claude"),))
    assert report["status"] == "failed"
    assert report["failure_reasons"] == [
        "adjudication_replay", "blinded_adjudication", "both_adapter_paths", "pre_fix_patch",
    ]
    assert report["counts"]["adapter_calls"] == {"claude": 1}
    assert report["simulated"] is True and report["live_readiness"] is False


def test_cli_prints_a_simulated_json_report():
    completed = subprocess.run([sys.executable, SCRIPT, "run", "--format", "json"], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "passed"
    assert (report["source"], report["gate_effect"], report["applied"]) == ("offline-synthetic-rehearsal", "none", False)
    assert "reviewer-pilot-rehearsal-" not in completed.stdout
    negative = report["negative_outcomes"]
    assert set(negative) == {"unavailable_adapter", "changed_inputs", "missing_judgment", "nonreturn", "repeat_run"}
    assert all(not entry["synthesized_judgment"] and not entry["synthesized_approval"] for entry in negative.values())
    assert negative["repeat_run"]["ledger_unchanged"] is True and negative["repeat_run"]["new_reservations"] == 0
    adjudication = report["adjudication"]
    assert (adjudication["simulated"], adjudication["live_readiness"], adjudication["applied"]) == (True, False, False)
    assert adjudication["export"]["coverage"] == {
        "agreements": {"required": 1, "judged": 1},
        "disagreements": {"required": 1, "judged": 1},
    }
    assert adjudication["replay_matches"] is True and adjudication["aggregates_match"] is True


def test_negative_outcomes_report_separate_refused_and_incomplete_categories(tmp_path, offline):
    report = rehearsal.rehearse(tmp_path / "fixture")
    assert report["status"] == "passed", report["failure_reasons"]
    negative = report["negative_outcomes"]
    keys = ("unavailable_adapter", "changed_inputs", "missing_judgment", "nonreturn", "repeat_run")
    assert set(negative) == set(keys)
    assert all(report["controls"][key] is True for key in keys)
    assert len({negative[key]["reason"] for key in keys}) == len(keys)
    assert {key: negative[key]["outcome"] for key in keys} == {
        "unavailable_adapter": "refused",
        "changed_inputs": "refused",
        "missing_judgment": "incomplete",
        "nonreturn": "incomplete",
        "repeat_run": "refused",
    }
    assert all(not negative[key]["synthesized_judgment"] and not negative[key]["synthesized_approval"] for key in keys)

    unavailable = negative["unavailable_adapter"]
    assert unavailable["model_unavailable_skips"] == 2
    assert unavailable["isolation_required_skips"] == 2
    assert unavailable["ledger_events"] == ["pin", "reserve", "release", "reserve", "release"]
    assert unavailable["completed"] == unavailable["adapter_calls"] == unavailable["recorded_verdicts"] == 0
    assert unavailable["spent_usd"] == 0.0

    changed = negative["changed_inputs"]
    assert changed["history_refused"] is True and changed["plan_refused"] is True
    assert changed["adapter_calls"] == changed["reservations"] == changed["recorded_verdicts"] == 0

    missing = negative["missing_judgment"]
    assert missing["export_coverage"]["disagreements"] == {"required": 1, "judged": 0}
    assert missing["report_recommendation"] == "withhold"
    assert "missing-evidence:independent_judgment" in missing["report_reasons"]
    assert missing["preflight_readiness"] == "withhold"
    assert "missing-judgment" in missing["preflight_reasons"]
    assert missing["preflight_shortfall"] == 1 and missing["reconciliation_excluded"] == 1
    assert missing["decision_recommendation"] == "withhold"

    nonreturn = negative["nonreturn"]
    assert (nonreturn["incomplete"], nonreturn["failed"], nonreturn["completed"]) == (1, 1, 0)
    assert nonreturn["recorded_verdicts"] == nonreturn["shadow_pairs"] == nonreturn["export_judgments"] == 0
    assert (nonreturn["timeout"]["status"], nonreturn["timeout"]["reason"]) == ("timed_out", "timeout")
    assert (nonreturn["malformed_stream"]["status"], nonreturn["malformed_stream"]["reason"]) == (
        "error", "candidate_error",
    )

    repeat = negative["repeat_run"]
    assert repeat["duplicate_skips"] == 2
    assert repeat["new_reservations"] == repeat["extra_adapter_calls"] == 0
    assert repeat["ledger_unchanged"] is True and repeat["spent_usd_delta"] == 0.0


@pytest.mark.parametrize("harness,mode,bucket", [
    ("claude", "timeout", "incomplete"),
    ("codex", "timeout", "incomplete"),
    ("claude", "malformed_stream", "failed"),
    ("codex", "malformed_stream", "failed"),
    ("claude", "empty_stream", "failed"),
    ("codex", "empty_stream", "failed"),
])
def test_nonreturn_modes_never_synthesize_verdict_or_approval(tmp_path, harness, mode, bucket):
    fixture = rehearsal.build_fixture(tmp_path / "fixture")
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)
    plan.pin(fixture.private)
    adapter = rehearsal.local_double(harness, mode=mode, timeout=0.25 if mode == "timeout" else 30.0)
    result = reviewer_pilot.run(**inputs, directory=fixture.private, adapters=(adapter,), launch=True,
                                capacity=lambda: True)
    assert result["completed"] == 0 and result[bucket] == 1
    events = [json.loads(line) for line in (fixture.private / "ledger.jsonl").read_bytes().splitlines()]
    settles = [row for row in events if row.get("event") == "settle"]
    assert len(settles) == 1 and settles[0]["record"] is None
    outcomes, _ = rehearsal._synthetic_outcomes(fixture, plan, events)
    exported = reviewer_pilot.export(
        inputs["spec"], plan=plan, directory=fixture.private, outcomes=outcomes, judgments=(),
        output=tmp_path / "export",
    )
    assert exported["shadow_pairs"] == 0
    evidence = json.loads((tmp_path / "export" / "evidence.json").read_bytes())
    assert evidence["shadow_pairs"] == [] and evidence["judgments"] == []


def test_unavailable_adapter_and_changed_inputs_refuse_before_launch(tmp_path):
    fixture = rehearsal.build_fixture(tmp_path / "fixture")
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)

    unavail_dir = tmp_path / "unavailable"
    plan.pin(unavail_dir)
    calls = []
    unavailable = tuple(
        rehearsal._observed(rehearsal.local_double(h, available=False), calls) for h in ("claude", "codex")
    )
    res = reviewer_pilot.run(**inputs, directory=unavail_dir, adapters=unavailable, launch=True, capacity=lambda: True)
    assert res["skips"]["model_unavailable"] == 2 and res["completed"] == 0 and res["spent_usd"] == 0.0
    assert not calls
    events = [json.loads(line) for line in (unavail_dir / "ledger.jsonl").read_bytes().splitlines()]
    assert [row["event"] for row in events] == ["pin", "reserve", "release", "reserve", "release"]

    changed_dir = tmp_path / "changed"
    plan.pin(changed_dir)
    header = (changed_dir / "ledger.jsonl").read_bytes()
    (changed_dir / "plan.json").write_text("{}\n", encoding="utf-8")
    live = tuple(rehearsal._observed(adapter, calls) for adapter in rehearsal.local_doubles(fixture))
    with pytest.raises(PermissionError, match="plan changed"):
        reviewer_pilot.run(**inputs, directory=changed_dir, adapters=live, launch=True, capacity=lambda: True)
    assert not calls and (changed_dir / "ledger.jsonl").read_bytes() == header


def test_missing_judgment_withholds_without_synthesizing_clean_judgment(tmp_path):
    fixture = rehearsal.build_fixture(tmp_path / "fixture")
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)
    plan.pin(fixture.private)
    assert reviewer_pilot.run(**inputs, directory=fixture.private, adapters=rehearsal.local_doubles(fixture),
                              launch=True, capacity=lambda: True)["completed"] == 2
    events = [json.loads(line) for line in (fixture.private / "ledger.jsonl").read_bytes().splitlines()]
    outcomes, judgments = rehearsal._synthetic_outcomes(fixture, plan, events)
    missing_case_id = next(cid for cid, (wk, _) in plan.primary_by_case.items() if wk == "8")
    kept_export = [row for ticket, (row, _) in judgments.items() if ticket != "8"]
    kept_preflight = [row for ticket, (_, row) in judgments.items() if ticket != "8"]

    exported = reviewer_pilot.export(
        inputs["spec"], plan=plan, directory=fixture.private, outcomes=outcomes, judgments=kept_export,
        output=tmp_path / "export",
    )
    assert exported["coverage"]["disagreements"] == {"required": 1, "judged": 0}
    evidence = json.loads((tmp_path / "export" / "evidence.json").read_bytes())
    assert missing_case_id not in {row["case_id"] for row in evidence["judgments"]}
    trial_report = route_trial_report.build(json.loads((tmp_path / "export" / "spec.json").read_bytes()), evidence)
    assert trial_report["recommendation"] == "withhold"
    assert "missing-evidence:independent_judgment" in trial_report["reasons"]

    pf = reviewer_pilot_preflight.preflight(**inputs, outcomes=outcomes, judgments=kept_preflight,
                                            private=fixture.private)
    assert pf["readiness"] == "withhold" and "missing-judgment" in pf["reasons"]
    assert pf["coverage"]["shortfalls"]["missing-judgment"] == 1
    assert pf["decision"]["recommendation"] == "withhold"


def test_repeat_run_creates_no_duplicate_reservation(tmp_path):
    fixture = rehearsal.build_fixture(tmp_path / "fixture")
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)
    plan.pin(fixture.private)
    first = reviewer_pilot.run(**inputs, directory=fixture.private, adapters=rehearsal.local_doubles(fixture),
                               launch=True, capacity=lambda: True)
    assert first["completed"] == 2
    before = (fixture.private / "ledger.jsonl").read_bytes()
    calls = []
    adapters = tuple(rehearsal._observed(adapter, calls) for adapter in rehearsal.local_doubles(fixture))
    second = reviewer_pilot.run(**inputs, directory=fixture.private, adapters=adapters, launch=True,
                                capacity=lambda: True)
    assert second["skips"]["duplicate_case"] == 2
    assert not calls and (fixture.private / "ledger.jsonl").read_bytes() == before
    assert second["spent_usd"] == first["spent_usd"]


@launches
def test_review_worker_adapters_accept_the_local_doubles(tmp_path, offline):
    built = {}

    def workers(fixture):
        for harness in ("claude", "codex"):
            config = review_worker.ReviewWorkerConfig(
                harness, ModelDescriptor(rehearsal.MODELS[harness]), max_cost_usd=rehearsal.MAX_COST_USD,
                command=rehearsal.double_command(harness), reviewed=True, isolated=True,
            )
            built[harness] = review_worker.build_review_adapter(config)
        return tuple(result.adapter for result in built.values())

    report = rehearsal.rehearse(tmp_path, adapter_factory=workers)
    assert all(not result.refused for result in built.values()), {h: r.refused for h, r in built.items()}
    assert report["status"] == "passed", report["failure_reasons"]
    assert {h: len(r.observations()) for h, r in built.items()} == {"claude": 1, "codex": 1}


def test_adjudication_replays_blinded_xai_aggregates_and_reversed_inputs(tmp_path, offline):
    report = rehearsal.rehearse(tmp_path / "fixture")
    assert report["status"] == "passed", report["failure_reasons"]
    assert report["controls"]["blinded_adjudication"] is True
    assert report["controls"]["adjudication_replay"] is True

    adj = report["adjudication"]
    for block in (report, adj, adj["export"], adj["route_trial"], adj["preflight"]):
        assert block["simulated"] is True
        assert block["source"] == "offline-synthetic-rehearsal"
        assert block["live_readiness"] is False
        assert block["applied"] is False
        assert block["gate_effect"] == "none"

    assert (adj["adjudicator_family"], adj["blinded"], adj["judged_pairs"]) == ("xai", True, 2)
    assert adj["replay_matches"] is True
    assert adj["aggregates_match"] is True
    assert adj["export"]["coverage"] == {
        "agreements": {"required": 1, "judged": 1},
        "disagreements": {"required": 1, "judged": 1},
    }
    assert (adj["export"]["intake"], adj["export"]["shadow_pairs"], adj["export"]["excluded"]) == (2, 2, 2)
    assert adj["route_trial"]["recommendation"] == "withhold"
    assert adj["route_trial"]["rehearsal"]["complete"] == 2
    assert adj["route_trial"]["identical_case"]["pairs"] == 2
    assert adj["preflight"]["contract_readiness"] == "ready"
    assert adj["preflight"]["reasons"] == []
    assert (adj["preflight"]["required"], adj["preflight"]["complete"],
            adj["preflight"]["production_comparisons"]) == (2, 2, 2)
    assert all(count == 0 for count in adj["preflight"]["shortfalls"].values())
    assert adj["preflight"]["reconciliation"]["funnel"]["independent_judgment"] == 2
    assert adj["preflight"]["reconciliation"]["exclusions"]["calibration"] == 1
    assert adj["preflight"]["reconciliation"]["exclusions"]["sibling"] == 1
    assert adj["preflight"]["decision_recommendation"] == "withhold"

    fixture = rehearsal.build_fixture(tmp_path / "independent")
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)
    plan.pin(fixture.private)
    assert reviewer_pilot.run(**inputs, directory=fixture.private, adapters=rehearsal.local_doubles(fixture),
                              launch=True, capacity=lambda: True)["completed"] == 2
    events = [json.loads(line) for line in (fixture.private / "ledger.jsonl").read_bytes().splitlines()]
    outcomes, judgments = rehearsal._synthetic_outcomes(fixture, plan, events)
    rev_outcomes = {"rows": list(reversed(outcomes["rows"])), "post_ship": list(reversed(outcomes["post_ship"]))}
    rev_export_j = list(reversed([row for row, _ in judgments.values()]))
    rev_preflight_j = list(reversed([row for _, row in judgments.values()]))

    exported = reviewer_pilot.export(
        inputs["spec"], plan=plan, directory=fixture.private, outcomes=rev_outcomes, judgments=rev_export_j,
        output=tmp_path / "independent-export",
    )
    spec_doc = json.loads((tmp_path / "independent-export" / "spec.json").read_bytes())
    evidence_doc = json.loads((tmp_path / "independent-export" / "evidence.json").read_bytes())
    trial_doc = route_trial_report.build(spec_doc, evidence_doc)
    pf_doc = reviewer_pilot_preflight.preflight(**inputs, outcomes=rev_outcomes, judgments=rev_preflight_j,
                                                private=fixture.private)

    assert exported["coverage"] == adj["export"]["coverage"]
    assert exported["plan_sha256"] == adj["export"]["plan_sha256"] == report["plan_sha256"]
    assert trial_doc["rehearsal"] == adj["route_trial"]["rehearsal"]
    assert trial_doc["identical_case"] == adj["route_trial"]["identical_case"]
    assert trial_doc["recommendation"] == adj["route_trial"]["recommendation"]
    assert pf_doc["reconciliation"] == adj["preflight"]["reconciliation"]
    assert pf_doc["coverage"]["shortfalls"] == adj["preflight"]["shortfalls"]
    assert pf_doc["decision"]["recommendation"] == adj["preflight"]["decision_recommendation"]


@pytest.mark.parametrize("target", ["outcomes", "judgments"])
def test_preflight_still_rejects_synthetic_tagged_inputs_as_non_live(tmp_path, target):
    fixture = rehearsal.build_fixture(tmp_path / "fixture")
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)
    plan.pin(fixture.private)
    assert reviewer_pilot.run(**inputs, directory=fixture.private, adapters=rehearsal.local_doubles(fixture),
                              launch=True, capacity=lambda: True)["completed"] == 2
    events = [json.loads(line) for line in (fixture.private / "ledger.jsonl").read_bytes().splitlines()]
    outcomes, judgments = rehearsal._synthetic_outcomes(fixture, plan, events)
    pf_judgments = [row for _, row in judgments.values()]
    if target == "outcomes":
        outcomes = {
            "rows": [{**row, "synthetic": True} for row in outcomes["rows"]],
            "post_ship": outcomes["post_ship"],
        }
    else:
        pf_judgments = [{**row, "synthetic": True} for row in pf_judgments]

    pf = reviewer_pilot_preflight.preflight(**inputs, outcomes=outcomes, judgments=pf_judgments,
                                            private=fixture.private)
    assert pf["readiness"] == "withhold"
    assert "synthetic" in pf["reasons"]
    assert pf["coverage"]["shortfalls"]["synthetic"] == 2
    assert pf["decision"]["recommendation"] == "withhold"


@pytest.fixture(scope="module")
def sample_report(tmp_path_factory):
    return rehearsal.rehearse(tmp_path_factory.mktemp("sample-report"))


@pytest.mark.parametrize("tamper", [
    lambda r: r.__setitem__("simulated", False),
    lambda r: r.__setitem__("live_readiness", True),
    lambda r: r.__setitem__("applied", True),
    lambda r: r.__setitem__("gate_effect", "merge"),
    lambda r: r["adjudication"]["preflight"].__setitem__("simulated", False),
    lambda r: r["adjudication"]["export"].__setitem__("live_readiness", True),
    lambda r: r.__setitem__("plan_sha256", "ghp_" + "a" * 36),
    lambda r: r.__setitem__("leaked_secret", "ghp_" + "a" * 36),
    lambda r: r.__setitem__("leaked_url", "https://example.invalid/token"),
    lambda r: r.__setitem__("leaked_path", "/tmp/reviewer-pilot-rehearsal-123/checkout"),
    lambda r: r.__setitem__("checkout", "/workspace/checkout"),
    lambda r: r.__setitem__("checkout", "/srv/example/checkout"),
    lambda r: r.__setitem__("checkout", "/équipe/checkout"),
    lambda r: r.__setitem__("checkout", "/@workspace/checkout"),
    lambda r: r.__setitem__("checkout", "/ space/checkout"),
    lambda r: r.__setitem__("checkout", "/"),
    lambda r: r.__setitem__("checkout", r"C:\workspace\checkout"),
    lambda r: r.__setitem__("checkout", "C:/workspace/checkout"),
    lambda r: r.__setitem__("checkout", r"\équipe\checkout"),
    lambda r: r.__setitem__("checkout", r"\@workspace"),
    lambda r: r.__setitem__("checkout", r"\\fileserver\share\checkout"),
    lambda r: r.__setitem__("checkout", r"\\équipe\share"),
    lambda r: r.__setitem__("checkout", r"\\?\C:\checkout"),
    lambda r: r.__setitem__("note", "fixture at /workspace/checkout"),
    lambda r: r.__setitem__("note", "fixture at /équipe/checkout"),
    lambda r: r.__setitem__("note", "fixture at /@workspace/checkout"),
    lambda r: r.__setitem__("note", r"fixture at \\?\C:\checkout"),
    lambda r: r.__setitem__("/workspace/checkout", "ok"),
    lambda r: r.__setitem__("/équipe/checkout", "ok"),
    lambda r: r.__setitem__("leaked_diff", "diff --git a/price b/price"),
])
def test_report_validation_enforces_simulated_markers_redaction_and_no_leaks(sample_report, tamper):
    assert json.loads(rehearsal.validate_report(sample_report)) == sample_report
    bad = json.loads(json.dumps(sample_report))
    tamper(bad)
    with pytest.raises(ValueError, match="unsafe rehearsal output"):
        rehearsal.validate_report(bad)


def test_report_validation_allows_relative_paths_and_route_names(sample_report):
    allowed = json.loads(json.dumps(sample_report))
    allowed["route_label"] = "codex/gpt-5"
    allowed["relative_doc"] = "docs/architecture/reviewer-pilot-rehearsal.md"
    allowed["reason_sample"] = "insufficient-independent-units:claude/claude-opus-4-6"
    allowed["unicode_label"] = "équipe"
    allowed["unicode_relative"] = "équipe/checkout"
    allowed["scoped_relative"] = "@workspace/checkout"
    assert json.loads(rehearsal.validate_report(allowed)) == allowed


def test_blinded_adjudication_ruling_stays_fixed_when_reviewer_arm_changes(tmp_path):
    observed = {}
    for verdict in ("block", "approve"):
        root = tmp_path / verdict
        report = rehearsal.rehearse(
            root,
            adapter_factory=lambda f, _v=verdict: (
                rehearsal.local_double("claude", _v),
                rehearsal.local_double("codex", "approve"),
            ),
        )
        assert report["status"] == "passed", report["failure_reasons"]
        assert report["controls"]["blinded_adjudication"] is True
        evidence = json.loads((root / "adjudication-export" / "evidence.json").read_bytes())
        by_ticket = {row["work_key"]: row for row in evidence["judgments"]}
        pairs = {row["id"]: row for row in evidence["shadow_pairs"]}
        observed[verdict] = (report["plan_sha256"], by_ticket, pairs)

    plan_block, judgments_block, pairs_block = observed["block"]
    plan_approve, judgments_approve, pairs_approve = observed["approve"]
    assert plan_block == plan_approve

    j8_block, j8_approve = judgments_block["8"], judgments_approve["8"]
    assert j8_block["case_id"] == j8_approve["case_id"]
    case8 = j8_block["case_id"]
    assert pairs_block[case8]["baseline"]["outcomes"]["first_review_approval_rate"] == 1
    assert pairs_approve[case8]["baseline"]["outcomes"]["first_review_approval_rate"] == 0
    assert j8_block["verdict"] == j8_approve["verdict"] == "approve"
    assert (j8_block["disposition"], j8_block["material_miss"]) == ("correct", False)
    assert (j8_approve["disposition"], j8_approve["material_miss"]) == ("false-block", False)

    j9_block, j9_approve = judgments_block["9"], judgments_approve["9"]
    assert j9_block["verdict"] == j9_approve["verdict"] == "approve"
    assert (j9_block["disposition"], j9_approve["disposition"]) == ("correct", "correct")


def test_adjudication_control_rejects_verdict_copied_from_primary(tmp_path):
    fixture = rehearsal.build_fixture(tmp_path / "fixture")
    inputs = fixture.inputs()
    plan = reviewer_pilot.preview(**inputs)
    plan.pin(fixture.private)
    adapters = (rehearsal.local_double("claude", "approve"), rehearsal.local_double("codex", "approve"))
    assert reviewer_pilot.run(**inputs, directory=fixture.private, adapters=adapters, launch=True,
                              capacity=lambda: True)["completed"] == 2
    events = [json.loads(line) for line in (fixture.private / "ledger.jsonl").read_bytes().splitlines()]
    outcomes, judgments = rehearsal._synthetic_outcomes(fixture, plan, events)
    export8, pf8 = judgments["8"]
    copied = {
        **judgments,
        "8": (
            {**export8, "verdict": "block", "disposition": "correct", "material_miss": False},
            {**pf8, "verdict": "block", "disposition": "correct", "material_miss": False},
        ),
    }
    check_dir = tmp_path / "check"
    check_dir.mkdir()
    blinded_ok, _, _ = rehearsal._check_adjudication(check_dir, fixture, inputs, plan, outcomes, copied)
    assert blinded_ok is False
    assert rehearsal._derive_disposition("approve", "approve") == ("correct", False)
    assert rehearsal._derive_disposition("block", "approve") == ("false-block", False)
    assert rehearsal._derive_disposition("approve", "block") == ("false-approval", True)
    assert rehearsal._derive_disposition("block", "block") == ("correct", False)


def test_cli_exits_2_on_unsafe_output_or_live_flag(sample_report, monkeypatch, capsys):
    bad = json.loads(json.dumps(sample_report))
    bad["leaked_secret"] = "ghp_" + "b" * 36
    monkeypatch.setattr(rehearsal, "rehearse", lambda root: bad)
    rc = rehearsal.main(["run", "--format", "json"])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "unsafe rehearsal output" in captured.err
    assert "ghp_" not in captured.err

    completed = subprocess.run([sys.executable, SCRIPT, "run", "--live"], capture_output=True, text=True)
    assert completed.returncode == 2
    assert completed.stdout == ""


def test_rehearsal_runbook_distinguishes_offline_pass_from_live_readiness():
    root = Path(__file__).resolve().parents[1]
    runbook = root / "docs" / "architecture" / "reviewer-pilot-rehearsal.md"
    assert runbook.is_file(), "missing rehearsal runbook"
    text = runbook.read_text(encoding="utf-8")
    assert "scripts/reviewer_pilot_rehearsal.py run --format json" in text
    assert "review-worker.md" in text
    assert "scripts/reviewer_pilot_preflight.py" in text
    assert (root / "docs" / "architecture" / "review-worker.md").is_file()
    assert (root / "scripts" / "reviewer_pilot_preflight.py").is_file()
    for required in (
        "Offline pass vs. live readiness",
        "simulated",
        "live_readiness",
        "applied",
        "gate_effect",
        "exit 0",
        "exit 1",
        "exit 2",
    ):
        assert required.lower() in text.lower(), f"runbook missing {required!r}"


def _doubles_with_failures(failing: tuple[str, ...], reverse: bool):
    def factory(fixture):
        doubles = tuple(
            rehearsal.local_double(harness, verdict, mode="empty_stream" if harness in failing else "ok")
            for harness, verdict in (("claude", "block"), ("codex", "approve"))
        )
        return doubles[::-1] if reverse else doubles

    return factory


@pytest.mark.parametrize("reverse", [False, True], ids=["claude-first", "codex-first"])
@pytest.mark.parametrize("failing", [(), ("codex",), ("claude",), ("claude", "codex")],
                         ids=["two-completed", "claude-completed", "codex-completed", "none-completed"])
def test_repeat_reuse_is_judged_by_reservations_not_completed_responses(tmp_path, failing, reverse):
    report = rehearsal.rehearse(tmp_path / "fixture", adapter_factory=_doubles_with_failures(failing, reverse))
    repeat = report["negative_outcomes"]["repeat_run"]
    assert report["controls"]["repeat_run"] is True
    assert (repeat["original_reservations"], repeat["duplicate_skips"]) == (2, 2)
    assert repeat["new_reservations"] == repeat["extra_adapter_calls"] == 0
    assert repeat["ledger_unchanged"] is True and repeat["spent_usd_delta"] == 0.0
    assert repeat["synthesized_judgment"] is False
    assert report["controls"]["nonreturn"] is True
    assert (report["counts"]["completed"], report["counts"]["failed"]) == (2 - len(failing), len(failing))
    if failing:
        assert report["status"] == "failed"
        assert "both_adapter_paths" in report["failure_reasons"]
        assert "repeat_run" not in report["failure_reasons"]
    else:
        assert report["status"] == "passed", report["failure_reasons"]


def test_repeat_control_fails_without_original_reservations(tmp_path):
    report = rehearsal.rehearse(tmp_path / "fixture", adapter_factory=lambda fixture: ())
    repeat = report["negative_outcomes"]["repeat_run"]
    assert repeat["original_reservations"] == repeat["duplicate_skips"] == repeat["new_reservations"] == 0
    assert report["controls"]["repeat_run"] is False and "repeat_run" in report["failure_reasons"]


@pytest.mark.parametrize("tamper", [None, "adapter_call", "ledger_append", "extra_reservation"])
def test_repeat_control_fails_when_the_repeat_launches_or_writes(tmp_path, monkeypatch, tamper):
    fixture = rehearsal.build_fixture(tmp_path / "fixture")
    inputs = fixture.inputs()
    reviewer_pilot.preview(**inputs).pin(fixture.private)
    adapters = rehearsal.local_doubles(fixture)
    primary = reviewer_pilot.run(**inputs, directory=fixture.private, adapters=adapters, launch=True,
                                 capacity=lambda: True)
    ledger = fixture.private / "ledger.jsonl"
    ledger_before = ledger.read_bytes()
    run = reviewer_pilot.run

    def misbehaving_repeat(*args, adapters, **kwargs):
        result = run(*args, adapters=adapters, **kwargs)
        if tamper == "adapter_call":
            with contextlib.suppress(AttributeError):
                adapters[0].review(SimpleNamespace(payload="{}"))
        elif tamper == "ledger_append":
            ledger.write_bytes(ledger.read_bytes() + b'{"event":"note"}\n')
        elif tamper == "extra_reservation":
            ledger.write_bytes(ledger.read_bytes() + b'{"case_id":"extra","event":"reserve"}\n')
        return result

    monkeypatch.setattr(rehearsal.reviewer_pilot, "run", misbehaving_repeat)
    passed, outcome = rehearsal._check_repeat_run(
        fixture, inputs, adapters, primary, ledger_before, rehearsal._ledger_events(fixture.private),
    )
    assert passed is (tamper is None), outcome
