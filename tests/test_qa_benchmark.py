from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from lib.redact import redact
from scripts import qa_benchmark, qa_provider_trial as trial

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, str(ROOT / "scripts/qa_benchmark.py"), "run", "--format", "json"]
DIGEST = ROOT / "tests/fixtures/qa_provider_trial/manifest.sha256"
CONTROLS = (
    "synthetic-trial", "blind-report-window", "blind-repository-inbox", "blind-ticket-tree",
    "blind-set-390", "blind-set-1365", "replay-pass", "replay-truncated", "replay-overflow", "replay-setup-outage",
)


@pytest.mark.timeout(360)
def test_synthetic_trial_repeat_and_redaction_with_blind_controls_and_outcome_replay(tmp_path):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    live = tmp_path / "state" / "orch.db"
    live.parent.mkdir()
    live.write_bytes(b"untouched")
    before = live.stat().st_mtime_ns
    cwd = tmp_path / "scratch"
    cwd.mkdir()
    env = dict(PATH=os.environ["PATH"], TMPDIR=str(cwd), ORCH_DB=str(live), GIT_DIR=str(tmp_path / "foreign"))
    reports = []
    for _ in range(2):
        run = subprocess.run(CLI, cwd=cwd, env=env, capture_output=True, text=True)
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert run.stderr == ""
        assert redact(run.stdout) == run.stdout
        report = json.loads(run.stdout)
        start, end = (report.pop(key) for key in ("started_at_utc", "finished_at_utc"))
        assert start.endswith("Z") and end.endswith("Z")
        assert datetime.fromisoformat(start) <= datetime.fromisoformat(end) <= datetime.now(UTC)
        assert report.pop("elapsed_seconds") >= 0
        reports.append(report)
    assert not list(cwd.iterdir())
    assert live.read_bytes() == b"untouched" and live.stat().st_mtime_ns == before
    assert reports[0] == reports[1] == {
        "schema_version": 1,
        "source": "offline-control-suite",
        "status": "passed",
        "revision": bytes.fromhex(revision).hex(":", 4),
        "manifest_digest": DIGEST.read_text().strip(),
        "digest_valid": True,
        "routing_verdict": "inconclusive",
        "routing_favors": None,
        "gate_effect": "none",
        "controls": dict.fromkeys(CONTROLS, "passed"),
        "failure_reasons": [],
        "counts": {
            "controls_required": 10, "controls_passed": 10, "controls_failed": 0,
            "controls_skipped": 0, "controls_missing": 0,
            "synthetic_arms": 6, "stopped_synthetic_arms": 6,
            "comparable_pairs": 2, "agreed_pairs": 2, "disagreed_pairs": 0,
            "setup_exclusions": 2, "provider_launches": 0, "github_comments": 0,
            "blind_control_checks": 5, "outcome_replay_checks": 4,
        },
    }


@pytest.mark.parametrize("fault", ["changed", "missing", "manifest"])
def test_digest_fails_before_rehearsal_or_scoring(tmp_path, monkeypatch, capsys, fault):
    digest = tmp_path / "private-file"
    if fault == "changed":
        digest.write_text("0" * 16 + DIGEST.read_text()[16:])
    elif fault == "manifest":
        digest = DIGEST
        altered = replace(trial.build_manifest(), schema_version=2)
        monkeypatch.setattr(trial, "build_manifest", lambda: altered)
    monkeypatch.setattr(trial, "rehearse", lambda *a, **kw: pytest.fail("rehearsal started"))
    monkeypatch.setattr(trial, "evaluate", lambda *a, **kw: pytest.fail("scoring started"))
    assert qa_benchmark.main(["run", "--digest-file", str(digest)]) == 1
    out, err = capsys.readouterr()
    assert err == "" and str(tmp_path) not in out
    report = json.loads(out)
    assert report["status"] == "failed"
    assert report["digest_valid"] is False
    assert report["controls"] == dict.fromkeys(CONTROLS, "not-run")
    assert report["counts"]["synthetic_arms"] == report["counts"]["comparable_pairs"] == 0
    assert report["routing_verdict"] is report["gate_effect"] is None
    expected = "manifest-digest-unreadable" if fault == "missing" else "manifest-digest-mismatch"
    assert report["failure_reasons"] == [expected]


@pytest.mark.timeout(180)
def test_isolation_only_git_pytest_scratch_databases_and_loopback(tmp_path, monkeypatch, capsys):
    live = tmp_path / "state" / "orch.db"
    monkeypatch.setenv("ORCH_DB", str(live))
    monkeypatch.setenv("FACTORY_PROJECT", "private-project")
    monkeypatch.setenv("XDG_STATE_HOME", str(live.parent))
    popen, connect, database = subprocess.Popen, socket.socket.connect, sqlite3.connect
    scratch, hosts, databases = [], [], []

    def local_process(argv, *args, **kwargs):
        if argv[:3] == [sys.executable, "-m", "pytest"]:
            assert kwargs["cwd"] == ROOT
            assert "no:cacheprovider" in argv and "no:xdist" in argv
            for option in ("--basetemp", "--junitxml"):
                assert Path(argv[argv.index(option) + 1]).parent == scratch[0]
        elif argv[:2] != ["git", "rev-parse"]:
            pytest.fail("unexpected provider or tracker process")
        env = kwargs["env"]
        assert not {"ORCH_DB", "FACTORY_PROJECT", "XDG_STATE_HOME"} & env.keys()
        assert Path(env["HOME"]).is_relative_to(env["TMPDIR"])
        scratch.append(Path(env["TMPDIR"]).resolve())
        return popen(argv, *args, **kwargs)

    def loopback(sock, address):
        hosts.append(address[0])
        if address[0] != "127.0.0.1":
            pytest.fail("non-loopback connection")
        return connect(sock, address)

    def scratch_db(name, *args, **kwargs):
        path = Path(unquote(urlsplit(str(name)).path))
        databases.append(path)
        if path == live or not path.is_relative_to(scratch[0]):
            pytest.fail("opened database outside scratch")
        return database(name, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", local_process)
    monkeypatch.setattr(socket.socket, "connect", loopback)
    monkeypatch.setattr(sqlite3, "connect", scratch_db)
    assert qa_benchmark.main(["run"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(scratch) == 2 and scratch[0] == scratch[1] and hosts and databases
    assert not scratch[0].exists()
    assert report["counts"]["provider_launches"] == report["counts"]["github_comments"] == 0
    assert report["gate_effect"] == "none"


def test_isolation_rejects_scratch_in_production_state(tmp_path):
    env = dict(PATH=os.environ["PATH"], TMPDIR=str(tmp_path), ORCH_DB=str(tmp_path / "orch.db"))
    run = subprocess.run(CLI, env=env, capture_output=True, text=True)
    assert run.returncode == 1
    assert json.loads(run.stdout)["failure_reasons"] == ["unsafe-scratch"]
    assert not list(tmp_path.iterdir())


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    manifest = trial.build_manifest()
    ledger = trial.rehearse(manifest, root=tmp_path_factory.mktemp("baseline"))
    return ledger, trial.evaluate(manifest, ledger)


@pytest.mark.parametrize(("fault", "control", "status"), [
    ("remove", "blind-set-1365", "missing"),
    ("skip", "replay-setup-outage", "skipped"),
    ("break", "replay-truncated", "failed"),
    ("setup-error", "blind-ticket-tree", "failed"),
])
def test_required_control_failure(tmp_path, baseline, monkeypatch, capsys, fault, control, status):
    ledger, result = baseline
    monkeypatch.setattr(qa_benchmark, "_revision", lambda *args: "test")
    monkeypatch.setattr(trial, "rehearse", lambda *a, **kw: ledger)
    monkeypatch.setattr(trial, "evaluate", lambda *a: result)
    tests = tmp_path / "tests"
    tests.mkdir()
    sets = [390, 13650 if fault == "remove" else 1365]
    (tests / "test_qa_provider_trial.py").write_text(f"""
import pytest

@pytest.fixture(autouse=True)
def setup(request):
    if {fault == "setup-error"} and request.node.name.endswith("[ticket-tree]"):
        raise RuntimeError("private-setup")

@pytest.mark.parametrize("surface", ["report-window", "repository-inbox", "ticket-tree"])
def test_challenge_pairs_share_brief_and_exercise_each_surface(surface):
    pass

@pytest.mark.parametrize("set_id", {sets})
def test_challenge_blind_controls(set_id):
    pass
""")
    (tests / "test_qa_outcome_replay.py").write_text(f"""
import pytest

@pytest.mark.parametrize("case", [
    "pass-verified-parity-interaction-overflow0", "truncated-product-defect-parity-overflow1",
    "overflow-product-defect-parity-interaction-overflow2",
])
def test_note_replay(case):
    assert not ({fault == "break"} and case.startswith("truncated")), "private-output"

@pytest.mark.skipif({fault == "skip"}, reason="private-reason")
def test_setup_outage():
    pass
""")
    assert qa_benchmark.main(["run", "--repo-root", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert not err and "private-" not in out and str(tmp_path) not in out
    report = json.loads(out)
    assert report["status"] == "failed"
    assert report["controls"] == {**dict.fromkeys(CONTROLS, "passed"), control: status}
    assert report["counts"]["controls_passed"] == 9
    assert report["counts"][f"controls_{status}"] == 1
    assert report["failure_reasons"] == [f"control-{status}:{control}"]


@pytest.mark.parametrize("fault", ["stopped", "gate", "comments", "pair", "routing", "score"])
def test_synthetic_trial_rejects_broken_invariants(baseline, fault, monkeypatch, capsys):
    ledger, result = baseline
    if fault == "stopped":
        first, *rest = ledger.arm_records
        ledger = replace(ledger, arm_records=(replace(first, stopped=False), *rest))
    elif fault == "gate":
        ledger = replace(ledger, gate_effect="private-gate")
    elif fault == "comments":
        ledger = replace(ledger, github_comments=1)
    elif fault == "pair":
        result = replace(result, comparable_pairs=1)
    elif fault == "routing":
        result = replace(result, paired=replace(result.paired, favors="private-provider"))
    elif fault == "score":
        scores = dict(result.providers)
        scores["cursor-cloud"] = replace(scores["cursor-cloud"], detection="0/1")
        result = replace(result, providers=scores)
    monkeypatch.setattr(trial, "rehearse", lambda *a, **kw: ledger)
    monkeypatch.setattr(trial, "evaluate", lambda *a: result)
    assert qa_benchmark.main(["run"]) == 1
    out, err = capsys.readouterr()
    assert "private-" not in out and not err
    report = json.loads(out)
    assert report["status"] == "failed"
    assert report["counts"]["controls_failed"] == 1
    assert report["failure_reasons"] == ["control-failed:synthetic-trial"]
    if fault == "comments":
        assert report["counts"]["github_comments"] == 1
    if fault == "pair":
        assert report["counts"]["comparable_pairs"] == 1


def test_redaction_suppresses_fixture_diagnostics_and_invalid_arguments(monkeypatch, capsys):
    private = "/Users/private-host/run-01-claude-cloud"

    def noisy_fixture(*args, **kwargs):
        print("ticket title showed", private)
        print("agent_id", private, file=sys.stderr)
        raise ValueError(private)

    monkeypatch.setattr(trial, "rehearse", noisy_fixture)
    assert qa_benchmark.main(["run"]) == 1
    out, err = capsys.readouterr()
    assert not err and redact(out) == out
    assert all(value not in out for value in (private, "agent_id", "ticket title showed", "Traceback"))
    assert json.loads(out)["status"] == "failed"
    run = subprocess.run([*CLI, private], capture_output=True, text=True)
    assert run.returncode == 2 and not run.stdout and private not in run.stderr


@pytest.mark.parametrize("private", ["/home/private", "run-02-cursor-cloud", "https://private.example"])
def test_redaction_blocks_unsafe_output_before_printing(private, monkeypatch, capsys):
    monkeypatch.setattr(qa_benchmark, "run", lambda args: {"status": "passed", "detail": private})
    with pytest.raises(SystemExit) as exc:
        qa_benchmark.main(["run"])
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert not out and private not in err
