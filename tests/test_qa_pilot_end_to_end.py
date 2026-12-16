from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_cloud, qa_exploration
from lib.dispatch import qa as dispatch_qa
from lib.handoff import parse_comment
from lib.journeys import Journey
from lib.qa_cloud import Detail, ExplorationBinding, decide, exploration_status
from lib.qa_run_detail import read_qa_run_detail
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

_CAPTURES = "exploration/selection-rapid-switch.json"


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


def _pilot_run(root: Path, server: str, *, defective: bool) -> dict:
    root.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        fx = _RuntimeHarness(root, patch, server, _DelayedRowPage(defective=defective), repo=QA_REPO)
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
        fx.seed_lane(row.lane_id)
        _run_delivered_command(lane.brief, folder)
        fx.upload(row, folder)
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
        "captures": json.loads((stored / _CAPTURES).read_bytes()),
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
