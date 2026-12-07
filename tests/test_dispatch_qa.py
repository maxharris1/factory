from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.queue import SQLiteJobQueue, job_from_row
from tests.qa_support import HEAD_A, Harness, approve_evidence_check, qa_config, ready, scenarios, verdict
from tests.test_qa_cloud import Lab
from tests.test_qa_ruling import OLD_QA_RUNS

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")


def _partial_comment(tmp_path: Path, outcomes: dict[str, str]) -> str:
    lab = Lab(tmp_path / "lab", lanes=2)
    lab.evidence.update({repo: replace(entry, evidence_url="https://dash.test") for repo, entry in lab.evidence.items()})
    lab.enqueue(ids=3)
    lab.head_outcome.update(outcomes)
    lab.tick(6)
    return lab.only_comment()


@pytest.mark.parametrize(
    "outcomes",
    [{"qa-1": "needs-human", "qa-2": "needs-human", "qa-3": "needs-human"}, {"qa-2": "needs-human"}],
    ids=["all-needs-human", "mixed"],
)
def test_a_partial_report_covers_the_gate_and_keeps_partial(tmp_path: Path, outcomes: dict[str, str]) -> None:
    body = _partial_comment(tmp_path, outcomes)
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2", "qa-3")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.post("q1", body)
    run.poll(2)

    assert run.rows("SELECT result FROM qa_runs WHERE comment_id = 'q1'") == [("PARTIAL",)]
    assert run.dispatcher.qa.evidence(run.thread.snapshot(), "q1").result == "PARTIAL"
    with run.queue.connect() as connection:
        row = connection.execute("SELECT * FROM jobs WHERE action = 'review' AND state = 'queued'").fetchone()
        check = job_from_row(row, connection)
    assert json.loads(check.request.detail)["evidence"]["qa"]["result"] == "PARTIAL"
    assert run.actions.handoffs == []

    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [HEAD_A]


def test_an_old_qa_runs_table_is_widened_to_accept_partial_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    with sqlite3.connect(path) as connection:
        connection.execute(OLD_QA_RUNS)
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id,"
            " state, result, comment_id, started_at, finished_at)"
            " VALUES ('run-1', 'maxharris1/factory', '763', ?, 1, 'full', 'claude-cloud', 'primary',"
            " 'job-1', 'reported', 'PASS', 'q1', 1000.0, 1030.0)",
            (HEAD_A,),
        )

    Harness(tmp_path, qa_config())

    with SQLiteJobQueue(path, clock=lambda: 0.0).connect() as connection:
        connection.execute("UPDATE qa_runs SET result = 'PARTIAL'")
        rows = connection.execute("SELECT run_id, result, comment_id, visual FROM qa_runs").fetchall()
        indexes = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'qa_runs'"
        ).fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE qa_runs SET result = 'MAYBE'")
    assert [tuple(row) for row in rows] == [("run-1", "PARTIAL", "q1", 0)]
    assert "qa_runs_live" in {row[0] for row in indexes}
