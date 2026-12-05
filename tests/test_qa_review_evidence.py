from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib import job_detail
from lib.update_check import HeadDiff
from tests.qa_support import HEAD_A, HEAD_B, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.test_qa_scope_table import SRC, FakeDiff

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

EVIDENCE = "https://example.test/run/7"
REPORT_BODY = f"Evidence: {EVIDENCE}\n| qa-1 | ac-1 | Passed | {EVIDENCE} |\n"


def _review_evidence(run: Harness) -> list[dict]:
    with run.queue.connect() as connection:
        reviews = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'review' ORDER BY rowid"
        ).fetchall()
        return [
            json.loads(job_detail.load_row(connection, row["id"], row["detail"]))["evidence"]
            for row in reviews
        ]


def _report_url(comment_id: str) -> str:
    return f"https://github.com/maxharris1/factory/pull/812#issuecomment-{comment_id}"


def _first_review(run: Harness, head: str = HEAD_A) -> None:
    run.post("r1", ready(head, body=scenarios("qa-1")), head=head)
    run.poll()


def _revise_and_ready(run: Harness, verdict_id: str, ready_id: str, head: str, round_: str) -> None:
    prior = f"{int(round_[0]) - 1}/3"
    run.finish("codex", verdict_id)
    run.post(verdict_id, verdict(run.thread.head, "REVISE", prior))
    run.poll()
    run.finish("claude", ready_id)
    run.post(ready_id, ready(head, round_, body=scenarios("qa-1")), head=head)
    run.poll()


def test_a_review_queued_after_the_lane_reports_carries_the_report(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    _first_review(run)
    run.post("q1", qa_report(HEAD_A, "PASS", body=REPORT_BODY))
    run.finish("qa", "q1")
    _revise_and_ready(run, "v1", "r2", HEAD_A, "2/3")

    first, second = _review_evidence(run)
    assert "qa" not in first
    assert second["qa"] == {
        "report_id": "q1",
        "result": "PASS",
        "report_url": _report_url("q1"),
        "evidence_url": EVIDENCE,
    }


def test_a_shootout_report_alone_is_not_review_evidence(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block", shootout=True))
    _first_review(run)
    run.post("s1", qa_report(HEAD_A, "PASS", arm="shootout", runner="cursor-cloud", body=REPORT_BODY))
    [(shootout_job,)] = run.rows("SELECT job_id FROM qa_runs WHERE arm = 'shootout'")
    for job in (run.queue.claim("qa"), run.queue.claim("qa")):
        run.queue.finish(job.id, owner="qa", handoff_comment_id="s1" if job.id == shootout_job else None)
    run.poll()
    assert run.rows("SELECT arm, state, result FROM qa_runs ORDER BY rowid") == [
        ("primary", "cancelled", None),
        ("shootout", "reported", "PASS"),
    ]
    _revise_and_ready(run, "v1", "r2", HEAD_A, "2/3")

    assert [("qa" in evidence) for evidence in _review_evidence(run)] == [False, False]


def test_a_report_at_another_head_is_not_review_evidence(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    _first_review(run)
    run.post("q1", qa_report(HEAD_A, "PASS", body=REPORT_BODY))
    run.finish("qa", "q1")
    _revise_and_ready(run, "v1", "r2", HEAD_B, "2/3")

    assert [("qa" in evidence) for evidence in _review_evidence(run)] == [False, False]


def test_a_carried_pass_resolves_to_the_source_report(tmp_path: Path) -> None:
    diff = FakeDiff({(None, HEAD_A): HeadDiff("p1", SRC), (HEAD_A, HEAD_B): HeadDiff("p1", SRC)})
    run = Harness(tmp_path, replace(qa_config(paths=("src/",)), gate="block"), qa_diff=diff)
    _first_review(run)
    run.post("q1", qa_report(HEAD_A, "PASS", body=REPORT_BODY))
    run.finish("qa", "q1")
    _revise_and_ready(run, "v1", "r2", HEAD_B, "2/3")
    run_a = run.rows("SELECT run_id FROM qa_runs WHERE head = ?", HEAD_A)[0][0]
    assert run.rows("SELECT comment_id, result, reason FROM qa_runs WHERE head = ?", HEAD_B) == [
        (None, "PASS", f"carried:{run_a}")
    ]
    _revise_and_ready(run, "v2", "r3", HEAD_B, "3/3")

    *earlier, last = _review_evidence(run)
    assert [("qa" in evidence) for evidence in earlier] == [False, False]
    assert last["qa"] == {
        "report_id": "q1",
        "result": "PASS",
        "report_url": _report_url("q1"),
        "evidence_url": EVIDENCE,
    }
