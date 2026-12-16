from __future__ import annotations

import json
import os
import re
import shlex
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
from tests.cursor_api_fake import CursorApiFake
from tests.dashboard_test_support import CHROME, needs_chrome
from tests.qa_support import HEAD_B, Harness, ready
from tests.qa_support import REPO as QA_REPO
from tests.regenerate_brief_snapshots import HEAD
from tests.test_qa_claude_cloud import CANNED_OK, _CannedOpTransport, _requests
from tests.test_qa_exploration_dispatch import _brief_and_issue
from tests.test_qa_pilot_worker import (
    _ADVISORY,
    _SELECTION_CRITERION,
    _RowsPage,
    _RuntimeHarness,
    _cloud_runner,
    _no_pilot_baseline,
    _run_delivered_command,
    server as server,
)
from tests.test_verify_dashboard_handoff import ROOT, command

_CAPTURES = "exploration/selection-rapid-switch.json"
_RANDOM_IDS = ("run_id", "lane")
_RUNNERS = ("claude-cloud", "cursor-cloud")
_CONTROLS = ("healthy", "stale-proof", "unavailable-reset")
_DECLINED = {"stage": "eligible", "reason": "declined: fixture reset is not measured", "confirmed": None}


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


def _pilot_run(
    root: Path, server: str, *, defective: bool, seeded: bool = True, restart: bool = False, runner: str = "claude-cloud",
) -> dict:
    root.mkdir()
    helper = _CannedOpTransport(CANNED_OK)
    with pytest.MonkeyPatch.context() as patch, CursorApiFake() as api:
        fx = _RuntimeHarness(
            root, patch, server, _DelayedRowPage(defective=defective), repo=QA_REPO,
            runners=(runner,), make_runner=_cloud_runner(root, helper, api),
        )
        brief, issue_body = _brief_and_issue((Journey("details"),), (("ac-1", _SELECTION_CRITERION),))
        dispatch = Harness(root, replace(fx.factory.qa, gate="block"), brief=brief, issue_body=issue_body)
        fx.factory = dispatch.thread.base.factory
        dispatch.post("r1", ready(HEAD), head=HEAD)
        dispatch.poll()
        [queued] = dispatch.qa_jobs()

        fx.worker.tick()
        [row] = fx.rows()
        assert queued["runner"] == row.runner == runner
        if runner == "claude-cloud":
            [launch] = _requests(helper, "launch")
            delivered = launch["brief"]
        else:
            [post] = [r.json_body for r in api.requests if (r.method, r.path) == ("POST", "/v1/agents")]
            delivered = post["prompt"]["text"]
        folder = root / "worker-1"
        fx.write_result(row, folder)
        if seeded:
            fx.seed_lane(row.lane_id)
        _run_delivered_command(delivered, folder)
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


def test_doc_matches_controls_and_commands() -> None:
    guide = (ROOT / "docs/architecture/dashboard-pilot.md").read_text()
    rows = re.findall(r"^\| (\S+-cloud) \| (\S+) \| PASS \|", guide, re.M)
    assert sorted(rows) == sorted((runner, case) for runner in _RUNNERS for case in _CONTROLS)
    commands = re.findall(r"```sh\n(.*?)```", guide, re.S)
    assert len(commands) == 2
    for script, marker in zip(commands, ("'not browser'", "browser"), strict=True):
        assert f"-m {marker} tests/{Path(__file__).name}" in script
        assert "--basetemp=" in script


def _advisory_matches(case: str, run: dict) -> bool:
    exp = run["exploration"]
    if not exp["advisory"] or exp["affects_verdict"] or len(exp["lanes"]) != 1:
        return False
    [lane] = exp["lanes"]
    block = run["advisory"]
    if case == "unavailable-reset":
        return (
            block == f"{_ADVISORY} {_DECLINED['reason']}"
            and lane["stage"] == _DECLINED["stage"]
            and lane["stage_reason"] == _DECLINED["reason"]
            and lane["reset_confirmed"] is None
            and exp["findings"] == []
        )

    stale = case == "stale-proof"
    capture = {"previous": "1", "requested": "2", "selected": "2", "shown": "1" if stale else "2"}
    if not (
        run["captures"] == [capture] * 2
        and lane["stage"] == "reset-confirmed"
        and lane["reset_confirmed"]
        and "`selection-rapid-switch`" in block
        and "reset confirmed" in block
        and len(exp["findings"]) == 1
        and exp["findings"][0]["probe"] == "selection-rapid-switch"
    ):
        return False
    counter = exp["findings"][0]["counterevidence"]
    if stale:
        mismatch = "previous=1 requested=2 selected=2 shown=1"
        return f"Counterevidence: {mismatch}" in block and (counter or "").startswith(mismatch)
    return "Counterevidence:" not in block and counter is None


def _recommendation(runner: str, runs: dict, required: dict) -> str:
    for case in _CONTROLS:
        run = runs.get(case)
        if run is None or run["head"] != HEAD or run["required"] != required or not _advisory_matches(case, run):
            return f"blocked: {case}/{runner}"
    return "inconclusive: live evidence missing"


@pytest.mark.parametrize("runner", _RUNNERS)
def test_same_required_check_passes_healthy_and_stale_proof(
    tmp_path_factory: pytest.TempPathFactory, server: str, runner: str,
) -> None:
    root = tmp_path_factory.mktemp(runner)
    _, baseline = _no_pilot_baseline(root, server, _RowsPage(), runner=runner)
    runs = {
        case: _pilot_run(
            root / case, server, runner=runner, defective=case == "stale-proof", seeded=case != "unavailable-reset",
        )
        for case in _CONTROLS
    }
    required = {
        "response": {key: value for key, value in baseline.items() if key != "head"},
        "durable": ("reported", "PASS"),
        "decision": "PASS",
        "gate": "Proceed",
        "verdict": "PASS",
        "scenarios": ["verified"],
    }
    decision = _recommendation(runner, runs, required)
    report = {
        "source": "transport-simulation",
        "runner": runner,
        "recommendation": decision,
        "controls": {
            case: {key: run[key] for key in ("head", "required", "advisory", "exploration", "captures")}
            for case, run in runs.items()
        },
    }
    (root / "controls.json").write_text(json.dumps(report, indent=2))
    assert decision == "inconclusive: live evidence missing"

    for case in _CONTROLS:
        partial = {key: run for key, run in runs.items() if key != case}
        wrong = runs["stale-proof" if case == "healthy" else "healthy"]
        blocked = _recommendation(runner, {**partial, case: wrong}, required)
        assert blocked == f"blocked: {case}/{runner}"
        assert _recommendation(runner, partial, required) == blocked
        print(f"{runner} {case} {runs[case]['required']['verdict']}, wrong or missing observation {blocked}")
    print(f"{runner} {decision}")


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
    script = command(False).replace("--out-dir", f"--scratch-dir {shlex.quote(str(lane))} --out-dir")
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


@needs_chrome
def test_pilot_record_survives_restart_and_unavailable_reset(
    tmp_path_factory: pytest.TempPathFactory, server: str,
) -> None:
    tmp_path = tmp_path_factory.mktemp("pilot")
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
    assert (record["environment"]["proof_scenario_id"], record["environment"]["proof_criterion_id"]) == ("qa-2", "ac-2")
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
