from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_cloud
from lib.dispatch.qa import NOT_QA_REASON, _live_from_detail, _not_live_payload
from lib.dispatcher import Comment
from lib.evidence.scenarios import LiveScenarios, NotLive
from lib.queue import SQLiteJobQueue, job_from_row
from tests.qa_support import HEAD_A, Harness, approve_evidence_check, qa_config, qa_report, ready, scenarios, verdict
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


def _qa_job(
    tmp_path: Path, brief: Comment, *, issue_body: str | None = NEW_JOURNEY_ISSUE
) -> dict:
    run = Harness(tmp_path, qa_config(gate="block"), brief=brief, issue_body=issue_body)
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


MULTI_CRITERIA_ISSUE = (
    "## Acceptance criteria\n"
    "- qa(bulk-export): export works\n"
    "- unit tests cover payload bounds\n"
    "- docs mention the new field\n"
)


def test_qa_job_detail_persists_legacy_not_live(tmp_path: Path) -> None:
    body = (
        "\n## Verify, live\n"
        "- qa-1 (ac-1): open the page. Pass: tests/test_x.py\n"
        "- Not live: ac-2 (unit tests cover it), ac-3 (docs only)\n"
    )
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=body), head=HEAD_A)
    run.poll()
    [job] = run.qa_jobs()
    assert job["not_live"] == [
        {"criterion": "ac-2", "reason": "unit tests cover it"},
        {"criterion": "ac-3", "reason": "docs only"},
    ]
    assert qa_cloud.Detail.of(job).ids == ("qa-1",)


def test_qa_job_detail_lists_non_qa_criteria_as_not_live(tmp_path: Path) -> None:
    job = _qa_job(tmp_path, NEW_JOURNEY_BRIEF, issue_body=MULTI_CRITERIA_ISSUE)
    assert job["live"][0]["criterion"] == "ac-1"
    assert job["not_live"] == [
        {"criterion": "ac-2", "reason": NOT_QA_REASON},
        {"criterion": "ac-3", "reason": NOT_QA_REASON},
    ]
    assert all(item["criterion"] != job["live"][0]["criterion"] for item in job["not_live"])
    assert qa_cloud.Detail.of(job).ids == ("qa-1",)


@pytest.mark.parametrize(
    "issue_body",
    [NEW_JOURNEY_ISSUE, None, "No acceptance criteria section\n"],
    ids=["all-live", "missing-issue-body", "no-ac-section"],
)
def test_qa_job_detail_has_empty_not_live_when_every_criterion_is_live(
    tmp_path: Path, issue_body: str | None
) -> None:
    job = _qa_job(tmp_path, NEW_JOURNEY_BRIEF, issue_body=issue_body)
    assert job["not_live"] == []


def test_env_retry_keeps_not_live(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block")
    body = [MULTI_CRITERIA_ISSUE]
    lab.run.thread.base = replace(
        lab.run.thread.base,
        brief_comment=NEW_JOURNEY_BRIEF,
        issue_body=MULTI_CRITERIA_ISSUE,
        read_issue_body=lambda: body[0],
    )
    lab.run.post("r1", ready(HEAD_A), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    lab.run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    lab.run.finish("qa", "q1")
    body[0] = "## Acceptance criteria\n- export works\n"
    lab.run.poll(2)

    first, retry = lab.run.qa_jobs()
    assert retry["not_live"] == first["not_live"] == [
        {"criterion": "ac-2", "reason": NOT_QA_REASON},
        {"criterion": "ac-3", "reason": NOT_QA_REASON},
    ]


def test_not_live_payload_is_bounded() -> None:
    entries = tuple(
        NotLive(f"ac-{i}-" + "x" * 40, f"reason-{i}-" + "y" * 300)
        for i in range(1, 26)
    )
    payload = _not_live_payload(LiveScenarios(not_live=entries))
    assert len(payload) == 20
    assert len(payload[0]["criterion"]) == 32
    assert len(payload[0]["reason"]) == 200
    assert _not_live_payload(None) == []


def test_live_from_detail_handles_missing_not_live() -> None:
    rebuilt = _live_from_detail({"live": [], "regression": ["qa-1"], "new": []})
    assert rebuilt.not_live == ()
    assert rebuilt.regression == ("qa-1",)
