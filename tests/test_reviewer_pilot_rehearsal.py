import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from lib import review_worker
from lib.experiment_shadow import ModelDescriptor
from lib.github_actions import GitHubReviewActions
from lib.queue import SQLiteJobQueue
from lib.reviewer_trial import ReviewRequest
from scripts import reviewer_pilot_rehearsal as rehearsal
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
    assert len(doubles) == 2 and all(argv[4] == rehearsal._DOUBLE for argv in doubles)
    assert {argv[0] for argv in offline} == {"git", sys.executable}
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
    assert report["failure_reasons"] == ["both_adapter_paths", "pre_fix_patch"]
    assert report["counts"]["adapter_calls"] == {"claude": 1}
    assert report["simulated"] is True and report["live_readiness"] is False


def test_cli_prints_a_simulated_json_report():
    completed = subprocess.run([sys.executable, SCRIPT, "run", "--format", "json"], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "passed"
    assert (report["source"], report["gate_effect"], report["applied"]) == ("offline-synthetic-rehearsal", "none", False)
    assert "reviewer-pilot-rehearsal-" not in completed.stdout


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
