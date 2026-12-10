from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatcher import Comment
from lib.queue import SQLiteJobQueue, job_from_row
from tests.qa_support import HEAD_A, Harness, approve_evidence_check, qa_config, ready, scenarios, verdict
from tests.test_qa_cloud import NEW_JOURNEY_BRIEF, NEW_JOURNEY_ISSUE, Lab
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


DESIGN_REFS = ["https://design.example.com/p/1", "docs/design/pricing.png"]


def _brief_with_refs(*refs: str) -> Comment:
    section = "\n### Design reference\n" + "".join(f"- {ref}\n" for ref in refs)
    return replace(NEW_JOURNEY_BRIEF, body=NEW_JOURNEY_BRIEF.body + section)


def _qa_job(tmp_path: Path, brief: Comment) -> dict:
    run = Harness(tmp_path, qa_config(gate="block"), brief=brief, issue_body=NEW_JOURNEY_ISSUE)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()
    [job] = run.qa_jobs()
    return job


def test_qa_job_detail_carries_design_refs_from_the_brief(tmp_path: Path) -> None:
    assert _qa_job(tmp_path, _brief_with_refs(*DESIGN_REFS))["design_refs"] == DESIGN_REFS


def test_qa_job_detail_omits_design_refs_without_a_design_reference(tmp_path: Path) -> None:
    assert "design_refs" not in _qa_job(tmp_path, NEW_JOURNEY_BRIEF)


def test_qa_job_detail_drops_design_refs_the_brief_renderer_refuses(tmp_path: Path) -> None:
    brief = _brief_with_refs("http://x.test/a", "../secret.png", "docs/design/pricing.png")
    assert _qa_job(tmp_path, brief)["design_refs"] == ["docs/design/pricing.png"]


def test_design_refs_reach_the_lane_brief(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    lab.run.thread.base = replace(
        lab.run.thread.base, brief_comment=_brief_with_refs(*DESIGN_REFS), issue_body=NEW_JOURNEY_ISSUE,
    )
    lab.run.post("r1", ready(HEAD_A), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    lab.tick(2)

    briefs = [lane.brief for lane in lab.launched()]
    assert briefs
    for brief in briefs:
        visual = brief.split("## Visual reference\n", 1)[1].split("\n## ", 1)[0]
        assert all(ref in visual for ref in DESIGN_REFS)
