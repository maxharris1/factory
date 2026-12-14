"""#763 ac-5: one qa-failed wake for a blocking primary FAIL at an approved head."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.types import CIResult
from lib.queue import JobRequest
from tests.qa_support import HEAD_A, HEAD_B, REPO, TICKET, Harness, qa_config, qa_report, ready, scenarios, verdict

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

BLOCKING = "- [blocking] f-1 the saved draft is gone after reload\nEvidence: https://example.test/run/1\n"


def _approved(run: Harness) -> None:
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()


def _wakes(run: Harness) -> list[tuple]:
    return run.rows(
        "SELECT recipient, head, source_comment_id, detail FROM jobs WHERE action = 'qa-failed'"
    )


def test_a_blocking_primary_fail_at_an_approved_head_wakes_the_driver_once(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(shootout=True))
    _approved(run)
    run.post("q1", qa_report(HEAD_A, "FAIL", body=BLOCKING))
    run.poll(12)

    wakes = _wakes(run)
    assert [row[:3] for row in wakes] == [("grok", HEAD_A, "q1")]
    detail = json.loads(wakes[0][3])
    assert detail["finding"] == "[blocking] f-1 the saved draft is gone after reload"
    assert detail["evidence_link"] == "https://example.test/run/1"


def test_a_replay_of_the_same_comment_queues_no_second_wake(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config())
    _approved(run)
    run.post("q1", qa_report(HEAD_A, "FAIL", body=BLOCKING))
    run.poll()
    with run.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'q1'")
    run.poll(12)

    assert len(_wakes(run)) == 1


def test_the_same_fail_on_the_shootout_arm_wakes_nobody(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(shootout=True))
    _approved(run)
    run.post("q1", qa_report(HEAD_A, "FAIL", arm="shootout", runner="cursor-cloud", body=BLOCKING))
    run.poll(12)

    assert run.rows("SELECT arm, state, result FROM qa_runs WHERE arm = 'shootout'") == [
        ("shootout", "reported", "FAIL")
    ]
    assert _wakes(run) == []


def test_an_approve_after_the_fail_still_wakes_once(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.post("q1", qa_report(HEAD_A, "FAIL", body=BLOCKING))
    run.poll()
    assert _wakes(run) == []
    run.thread.base = replace(
        run.thread.base, factory=replace(run.thread.base.factory, qa=qa_config(gate="report"))
    )
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll(12)

    assert [row[:3] for row in _wakes(run)] == [("grok", HEAD_A, "q1")]


@pytest.mark.parametrize("approved", [HEAD_A, HEAD_A[:12]], ids=["full", "short"])
def test_a_stale_approve_after_the_fail_wakes_nobody(tmp_path: Path, approved: str) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.post("q1", qa_report(HEAD_A, "FAIL", body=BLOCKING))
    run.poll()
    run.thread.base = replace(
        run.thread.base, factory=replace(run.thread.base.factory, qa=qa_config(gate="report"))
    )
    run.finish("codex", "v1")
    run.post("v1", verdict(approved, "APPROVE", "2/3"))
    run.poll(12)

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v1'") == [
        ("stale-approve",)
    ]
    assert _wakes(run) == []


@pytest.mark.parametrize("approved", [HEAD_A, HEAD_A[:12]], ids=["full", "short"])
def test_a_deferred_approve_after_the_fail_wakes_nobody(tmp_path: Path, approved: str) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.post("q1", qa_report(HEAD_A, "FAIL", body=BLOCKING))
    run.poll()
    run.thread.base = replace(
        run.thread.base, factory=replace(run.thread.base.factory, qa=qa_config(gate="report"))
    )
    run.thread.ci[HEAD_A] = CIResult("pending")
    run.finish("codex", "v1")
    run.post("v1", verdict(approved, "APPROVE"))
    run.poll(12)

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v1'") == []
    assert _wakes(run) == []

    run.thread.ci[HEAD_A] = CIResult("success")
    run.poll(12)

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v1'") == [
        ("handed-off",)
    ]
    assert [row[:3] for row in _wakes(run)] == [("grok", HEAD_A, "q1")]


def test_a_drift_fail_wakes_skill_maintenance_and_not_qa_failed(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config())
    _approved(run)
    drift = "[drift] qa-1 (ac-1): the verify skill or its map no longer matches the app"
    run.post("q1", qa_report(HEAD_A, "FAIL", body=f"- {drift}\nEvidence: https://example.test/run/1\n", cause="drift"))
    run.poll(12)

    assert _wakes(run) == []
    wakes = run.rows("SELECT recipient, head, source_comment_id, detail FROM jobs WHERE action = 'qa-skill-drift'")
    assert [row[:3] for row in wakes] == [("grok", HEAD_A, "q1")]
    assert json.loads(wakes[0][3])["drift"] == [drift]


def test_a_mixed_fail_wakes_qa_failed_and_skill_maintenance_once_each(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config())
    _approved(run)
    drift = "[drift] qa-2 (ac-2): the verify skill or its map no longer matches the app"
    run.post("q1", qa_report(HEAD_A, "FAIL", body=f"{BLOCKING}- {drift}\n", cause="product"))
    run.poll(12)

    failed = _wakes(run)
    assert [row[:3] for row in failed] == [("grok", HEAD_A, "q1")]
    assert json.loads(failed[0][3])["finding"] == "[blocking] f-1 the saved draft is gone after reload"
    wakes = run.rows("SELECT recipient, head, source_comment_id, detail FROM jobs WHERE action = 'qa-skill-drift'")
    assert [row[:3] for row in wakes] == [("grok", HEAD_A, "q1")]
    assert json.loads(wakes[0][3])["drift"] == [drift]


def test_a_fail_without_a_blocking_line_wakes_nobody(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config())
    _approved(run)
    run.post("q1", qa_report(HEAD_A, "FAIL", body="[follow-up] f-1 a slow load\n"))
    run.poll(12)

    assert _wakes(run) == []


@pytest.mark.parametrize("merge_before_report", [False, True])
def test_a_running_lane_fail_reported_after_the_merge_wakes_once(
    tmp_path: Path, merge_before_report: bool
) -> None:
    run = Harness(tmp_path, qa_config(), ship="merge")
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("merged",)]
    assert run.rows("SELECT head, state FROM jobs WHERE action = 'qa'") == [(HEAD_A, "queued")]
    assert [ref.ticket_id for ref in run.dispatcher._tracked_refs()] == ["763"]
    lane = run.queue.claim("qa")
    assert lane is not None
    if merge_before_report:
        run.poll()
        assert run.rows("SELECT state FROM qa_runs") == [("running",)]
    run.post("q1", qa_report(HEAD_A, "FAIL", body=BLOCKING))
    run.queue.finish(lane.id, owner="qa", handoff_comment_id="q1")
    run.poll(12)

    assert run.rows("SELECT state, result FROM qa_runs") == [("reported", "FAIL")]
    assert [row[:3] for row in _wakes(run)] == [("grok", HEAD_A, "q1")]
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("merged",)]
    assert run.dispatcher._tracked_refs() == ()


def test_enter_merged_keeps_merged_head_qa_and_cancels_stale_and_non_qa_jobs(
    tmp_path: Path,
) -> None:
    run = Harness(tmp_path, qa_config(gate="report"), ship="merge")
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")

    stale_qa = run.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id=TICKET,
            action="qa",
            recipient="qa",
            source_comment_id="r1",
            timeout_seconds=600,
            head=HEAD_B,
            detail="{}",
        ),
        dedupe_key="stale-qa-job",
    )
    null_head_qa = run.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id=TICKET,
            action="qa",
            recipient="qa",
            source_comment_id="r1",
            timeout_seconds=600,
            head=None,
            detail="{}",
        ),
        dedupe_key="null-head-qa-job",
    )
    harness_job = run.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id=TICKET,
            action="fix",
            recipient="claude",
            source_comment_id="r1",
            timeout_seconds=600,
            head=HEAD_A,
            detail="{}",
        ),
        dedupe_key="queued-claude-job",
    )

    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("merged",)]
    assert run.rows(
        "SELECT head, state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_A
    ) == [(HEAD_A, "queued")]
    assert run.rows("SELECT state FROM jobs WHERE id = ?", stale_qa.id) == [("cancelled",)]
    assert run.rows("SELECT state FROM jobs WHERE id = ?", null_head_qa.id) == [("cancelled",)]
    assert run.rows("SELECT state FROM jobs WHERE id = ?", harness_job.id) == [("cancelled",)]

    run.dispatcher._polled.clear()
    run.dispatcher.record_terminal(REPO, TICKET, "merged", ticket=None)
    assert run.rows(
        "SELECT head, state FROM jobs WHERE action = 'qa' AND head = ?", HEAD_A
    ) == [(HEAD_A, "queued")]
