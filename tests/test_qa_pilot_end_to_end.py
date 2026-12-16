from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import cli, qa_cloud, qa_exploration
from lib.dispatch import qa as dispatch_qa
from lib.handoff import parse_comment
from lib.journeys import Journey
from lib.orch_yml import load_orch_yml
from lib.qa_cloud import Detail, ExplorationBinding, decide, exploration_status
from lib.qa_lane_diagnosis import build_diagnosis, load_observations_from_db
from lib.qa_run_detail import read_qa_run_detail
from lib.queue import job_from_row
from tests.dashboard_test_support import CHROME, needs_chrome
from tests.qa_fakes import FakeRunner
from tests.qa_support import HEAD_B, Harness, ready
from tests.qa_support import REPO as QA_REPO
from tests.regenerate_brief_snapshots import HEAD
from tests.test_qa_exploration_dispatch import _brief_and_issue
from tests.test_qa_pilot_worker import (
    _ADVISORY,
    _SELECTION_CRITERION,
    _RowsPage,
    _RuntimeHarness,
    _no_pilot_baseline,
    _run_delivered_command,
    server as server,
)
from tests.test_verify_dashboard_handoff import ROOT, command

_CAPTURES = "exploration/selection-rapid-switch.json"
_RANDOM_IDS = ("run_id", "lane")


class _DelayedRowPage(_RowsPage):
    def __init__(self, *, defective: bool) -> None:
        super().__init__()
        self.defective = defective
        self.pending: list[str] = []
        self.detail = ""

    def click(self, selector, *, no_wait_after, timeout):
        super().click(selector, no_wait_after=no_wait_after, timeout=timeout)
        self.pending.append(self.selected)

    def wait_for_load_state(self, state, *, timeout):
        super().wait_for_load_state(state, timeout=timeout)
        for row in reversed(self.pending):
            if self.defective or row == self.selected:
                self.detail = row
        self.pending.clear()

    def get_attribute(self, selector, name, *, timeout):
        if (selector, name) == ("[data-qa-detail]", "data-qa-detail"):
            self.timeouts.append(timeout)
            return self.detail
        return super().get_attribute(selector, name, timeout=timeout)


def _pilot_run(root: Path, server: str, *, defective: bool, seeded: bool = True, restart: bool = False) -> dict:
    root.mkdir()
    runners: dict[str, FakeRunner] = {}
    with pytest.MonkeyPatch.context() as patch:
        fx = _RuntimeHarness(
            root, patch, server, _DelayedRowPage(defective=defective), repo=QA_REPO,
            make_runner=lambda name: runners.setdefault(name, FakeRunner(name)),
        )
        brief, issue_body = _brief_and_issue((Journey("details"),), (("ac-1", _SELECTION_CRITERION),))
        dispatch = Harness(root, replace(fx.factory.qa, gate="block"), brief=brief, issue_body=issue_body)
        fx.factory = dispatch.thread.base.factory
        dispatch.post("r1", ready(HEAD), head=HEAD)
        dispatch.poll()
        [queued] = dispatch.qa_jobs()

        fx.worker.tick()
        [lane] = fx.runners["claude-cloud"].launched
        [row] = fx.rows()
        folder = root / "worker-1"
        fx.write_result(row, folder)
        if seeded:
            fx.seed_lane(row.lane_id)
        _run_delivered_command(lane.brief, folder)
        fx.upload(row, folder)
        if restart:
            with fx.worker.queue.connect() as conn:
                job = job_from_row(conn.execute("SELECT * FROM jobs WHERE id = ?", (row.job_id,)).fetchone(), conn)
            assert fx.worker._intake(fx.worker._plan(job), row) is not None
            assert not fx.posted
            orch_cfg, _ = load_orch_yml(root / "orch.yml")
            restarted = cli._qa_runtime(root / "orch.db", orch_cfg)
            restarted.tick()
            restarted.tick()
        else:
            fx.worker.tick()

    [(_, body)] = fx.posted
    response = parse_comment(body).as_dict()
    dispatch.post("q1", body)
    dispatch.poll()

    [(run_id, state, result, evidence_dir)] = dispatch.rows("SELECT run_id, state, result, evidence_dir FROM qa_runs")
    with closing(sqlite3.connect(root / "orch.db")) as conn:
        conn.row_factory = sqlite3.Row
        status = dispatch_qa._status(conn, QA_REPO, dispatch.thread.base.ticket_id, HEAD)
        run = read_qa_run_detail(conn, run_id, evidence_root=(root / "evidence").resolve())
    [block] = [part for part in body.split("\n\n") if part.startswith(_ADVISORY)]
    exploration = run["evidence"]["exploratory"]
    stored = Path(evidence_dir) / "lane-1"
    return {
        "required": {
            "response": {key: value for key, value in response.items() if key != "head"},
            "durable": (state, result),
            "decision": decide(fx.rows(), Detail.of(queued)).result,
            "gate": type(dispatch_qa.decide_gate("APPROVE", status, checked=True)).__name__,
            "verdict": run["verdict"],
            "scenarios": [scenario["result"] for scenario in run["scenarios"]],
        },
        "head": response["head"],
        "advisory": block,
        "exploration": exploration,
        "captures": json.loads((stored / _CAPTURES).read_bytes()) if seeded else None,
        "stored": stored,
        "run_id": run_id,
        "lane_id": row.lane_id,
        "root": root,
        "replay": lambda commit: _replay(fx, queued, row, stored, commit),
    }


def _replay(fx: _RuntimeHarness, queued: dict, row: qa_cloud.LaneRow, stored: Path, commit: str):
    detail = Detail.of(queued)
    root = stored.resolve()
    return exploration_status(
        qa_exploration.config(queued["exploration"]),
        tuple(qa_cloud._scenario(detail.live[item]) for item in row.scenarios),
        binding=ExplorationBinding(commit, row.run_id, row.lane_id, row.lane_no, row.attempt, row.runner, row.kind),
        timeout_minutes=fx.factory.qa.timeout_minutes,
        reset=fx.factory.qa.fixtures_load,
        measurement=qa_cloud._read_measurement(stored),
        record=qa_exploration._load_record(stored),
        resolve_artifact=lambda item: qa_exploration._artifact(stored, root, item),
        read_artifact=lambda path: qa_cloud._read_exploration_artifact(stored, root, path),
    )


def test_same_required_check_passes_healthy_and_stale_proof(tmp_path: Path, server: str) -> None:
    _, baseline = _no_pilot_baseline(tmp_path, server, _RowsPage())
    healthy = _pilot_run(tmp_path / "healthy", server, defective=False)
    stale = _pilot_run(tmp_path / "stale", server, defective=True)

    assert healthy["required"] == stale["required"] == {
        "response": {key: value for key, value in baseline.items() if key != "head"},
        "durable": ("reported", "PASS"),
        "decision": "PASS",
        "gate": "Proceed",
        "verdict": "PASS",
        "scenarios": ["verified"],
    }
    assert healthy["head"] == stale["head"] == HEAD

    assert healthy["captures"] == [{"previous": "1", "requested": "2", "selected": "2", "shown": "2"}] * 2
    assert stale["captures"] == [{"previous": "1", "requested": "2", "selected": "2", "shown": "1"}] * 2
    for case in (healthy, stale):
        assert "`selection-rapid-switch`" in case["advisory"] and "reset confirmed" in case["advisory"]
        exp = case["exploration"]
        assert (exp["advisory"], exp["affects_verdict"]) == (True, False)
        assert exp["lanes"][0]["stage"] == "reset-confirmed"
    assert "Counterevidence:" not in healthy["advisory"]
    assert "Counterevidence: previous=1 requested=2 selected=2 shown=1" in stale["advisory"]
    [ok] = healthy["exploration"]["findings"]
    [contrary] = stale["exploration"]["findings"]
    assert ok["counterevidence"] is None
    assert contrary["counterevidence"].startswith("previous=1 requested=2 selected=2 shown=1")


def test_stale_proof_counterexample_reproduces_and_stays_on_its_head(tmp_path: Path, server: str) -> None:
    first = _pilot_run(tmp_path / "first", server, defective=True)
    second = _pilot_run(tmp_path / "second", server, defective=True)
    assert first["captures"] == second["captures"]
    [finding] = first["exploration"]["findings"]
    assert finding["counterevidence"] == second["exploration"]["findings"][0]["counterevidence"]

    bound = first["replay"](HEAD)
    assert (bound.stage, bound.reason) == ("reset-confirmed", None)
    [observation] = bound.record.observations
    assert observation.counterevidence == "\n".join(["previous=1 requested=2 selected=2 shown=1"] * 2)

    moved = first["replay"](HEAD_B)
    assert (moved.stage, moved.reason, moved.record) == ("eligible", "stale measurement (revision)", None)



def _measured_dashboard(out: Path, chrome: str) -> tuple[dict, subprocess.CompletedProcess]:
    out.mkdir()
    lane = out / "lane"
    script = command(False).replace("--out-dir", f"--scratch-dir {lane} --out-dir")
    subprocess.run(
        ["bash", "-c", script], cwd=ROOT, timeout=480, check=False,
        env={**os.environ, "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
             "EVIDENCE": str(out), "CHROME_BIN": chrome},
    )
    report = json.loads((out / "pass-test-output.txt").read_bytes())
    reset = subprocess.run(
        [sys.executable, "scripts/qa_dashboard_reset.py", "reset", "--root", str(lane),
         "--lane", "lane-1", "--run-id", report.get("qa_run", "none")],
        cwd=ROOT, capture_output=True, text=True, timeout=120, check=False,
    )
    return report, reset


def _pilot_record(report: dict, reset: subprocess.CompletedProcess, pilot: dict) -> dict:
    binding = json.loads((pilot["stored"] / "exploration/measurement.json").read_bytes())["receipt"]["binding"]
    [lane] = pilot["exploration"]["lanes"]
    until = datetime.now(timezone.utc)
    observations = load_observations_from_db(pilot["root"] / "orch.db", repo=QA_REPO, until=until)
    diagnosis = build_diagnosis(observations, repo=QA_REPO, since=until - timedelta(hours=1), until=until)
    cost = diagnosis.runners[binding["runner"]].delay_finding
    if report["ok"]:
        measured = {"source": "measured-browser"}
        environment = {**measured, **{key: report[key] for key in (
            "url", "viewport", "revision", "tested_revision", "proof_scenario_id", "proof_criterion_id")}}
        browser = {**measured, "errors": report["browser_errors"]["count"], "events": report["browser_events"]}
        first = {**measured, "seconds": report["time_to_first_proof_seconds"]}
    else:
        environment = browser = first = {"source": "unverified", "error": report["message"]}
    return {
        "proof": {"source": "pilot-runtime", **{key: binding[key] for key in (
            "revision", "run_id", "lane", "attempt", "runner")}, "verdict": pilot["required"]["verdict"]},
        "environment": environment,
        "browser": browser,
        "first_observation": first,
        "reset": {
            "dashboard": {"exit": reset.returncode, "detail": (reset.stdout + reset.stderr).strip()},
            "pilot": {"stage": lane["stage"], "reason": lane["stage_reason"], "confirmed": lane["reset_confirmed"]},
        },
        "cost": {"source": "pilot-runtime", "measured_seconds": cost.measured_cost_seconds,
                 "covered": cost.sample_size, "total": cost.total_attempts, "reason": cost.reason},
    }


def _without_random_ids(record: dict) -> dict:
    return {**record, "proof": {key: value for key, value in record["proof"].items() if key not in _RANDOM_IDS}}


_DECLINED = {"stage": "eligible", "reason": "declined: fixture reset is not measured", "confirmed": None}


@needs_chrome
def test_pilot_record_survives_restart_and_unavailable_reset(tmp_path: Path, server: str) -> None:
    report, reset = _measured_dashboard(tmp_path / "browser", CHROME)
    steady = _pilot_run(tmp_path / "steady", server, defective=False, seeded=False)
    restarted = _pilot_run(tmp_path / "restarted", server, defective=False, seeded=False, restart=True)
    assert restarted["required"] == steady["required"]

    path = tmp_path / "pilot-record.json"
    path.write_text(json.dumps(_pilot_record(report, reset, restarted), indent=2))
    print(path.read_text())
    record = json.loads(path.read_text())
    assert _without_random_ids(record) == _without_random_ids(_pilot_record(report, reset, steady))

    assert record["proof"] == {
        "source": "pilot-runtime", "revision": HEAD, "run_id": restarted["run_id"],
        "lane": restarted["lane_id"], "attempt": 1, "runner": "claude-cloud", "verdict": "PASS",
    }
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assert record["environment"]["source"] == "measured-browser"
    assert (record["environment"]["revision"], record["environment"]["viewport"]) == (checkout, "1440x900")
    assert record["environment"]["tested_revision"] != checkout
    assert record["browser"]["errors"] == 0
    assert json.loads(Path(record["browser"]["events"]).read_bytes()) == []
    assert record["first_observation"]["seconds"] > 0
    assert record["reset"] == {
        "dashboard": {"exit": 2, "detail": "refused: no isolation: missing lane marker"},
        "pilot": _DECLINED,
    }
    assert (record["cost"]["measured_seconds"], record["cost"]["covered"], record["cost"]["total"]) == (None, 0, 1)
    assert record["cost"]["reason"].startswith("withheld: sparse observations (0/1 attempts")


def test_missing_browser_leaves_environment_unverified(tmp_path: Path, server: str) -> None:
    report, reset = _measured_dashboard(tmp_path / "browser", str(tmp_path / "no-chrome"))
    pilot = _pilot_run(tmp_path / "pilot", server, defective=False, seeded=False, restart=True)
    record = _pilot_record(report, reset, pilot)

    unverified = {"source": "unverified", "error": "No Chrome or Chromium found; pass --chrome or set CHROME_BIN"}
    assert [record[key] for key in ("environment", "browser", "first_observation")] == [unverified] * 3
    assert (record["proof"]["revision"], record["proof"]["verdict"]) == (HEAD, "PASS")
    assert record["reset"]["dashboard"]["exit"] == 2
    assert record["reset"]["dashboard"]["detail"].startswith("refused: no isolation: lane root ")
    assert record["reset"]["pilot"] == _DECLINED
