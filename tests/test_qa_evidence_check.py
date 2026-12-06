from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import tests.regenerate_brief_snapshots as snapshots
from lib import handoff_check
from lib.brief import render_brief
from lib.dispatch.types import Comment
from lib.factory_md import parse_factory_context
from lib.handoff_check import body_problems, expected_for, expected_from_brief, expected_from_db
from tests.qa_support import (
    HEAD_A,
    HEAD_B,
    REPO,
    TICKET,
    Harness,
    qa_config,
    qa_report,
    ready,
    scenarios,
    verdict,
)

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")


def _evidence_approve(head: str, round_: str = "1/3", *, ac: str = "met", body: str = "") -> str:
    return (
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round={round_} head={head}"
        f" ac={ac} verdict=APPROVE risk=high check=qa-evidence -->\n{body}"
    )


def _outcome(run: Harness, comment_id: str) -> str | None:
    found = run.rows("SELECT outcome FROM handled_comments WHERE comment_id = ?", comment_id)
    return str(found[0][0]) if found else None


def _state(run: Harness) -> tuple[str | None, int]:
    found = run.rows("SELECT workflow_state, review_round FROM ticket_state")
    assert len(found) == 1
    return found[0][0], int(found[0][1])


def _waiting_approve(
    tmp_path: Path, *, ship: str = "handoff", finish_line: str = "ready-for-review"
) -> tuple[Harness, Comment]:
    run = Harness(tmp_path, replace(qa_config(), gate="block"), ship=ship)
    if finish_line != "ready-for-review":
        run.thread.base = replace(
            run.thread.base, factory=replace(run.thread.base.factory, finish_line=finish_line)
        )
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    approve = run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    return run, approve


def _queue_and_claim(run: Harness, approve: Comment, report_id: str):
    run.post(
        report_id,
        qa_report(
            HEAD_A,
            "PASS",
            arm="shootout",
            runner="cursor-cloud",
            body=f"Evidence: https://evidence.example/run/{report_id}\n",
        ),
    )
    queued, answered = run.dispatcher._queue_evidence_check(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id=report_id
    )
    assert (queued, answered) == (True, None)
    job = run.queue.claim("codex")
    assert job is not None
    return job


def _review_brief(job) -> str:
    context, findings = parse_factory_context(snapshots.FACTORY_MD)
    assert context is not None, findings
    return render_brief(
        job, bot="codex-bot", context=context, context_ref="dev", factory_root=snapshots.BOX_FACTORY_ROOT
    )


def test_queue_evidence_check_carries_qa_evidence_dedupes_and_keeps_state(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    run.post(
        "9001",
        qa_report(
            HEAD_A,
            "PASS",
            body=(
                "Evidence: https://evidence.example/run/9001\n"
                "| qa-1 | ac-1 | Verified | https://evidence.example/run/9001 |\n"
            ),
        ),
    )
    snapshot = run.thread.snapshot()
    before_state, before_qa_runs = _state(run), run.qa_runs()

    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=1, report_id="9001"
    ) == (True, None)
    assert _state(run) == before_state
    assert run.qa_runs() == before_qa_runs

    job = run.queue.claim("codex")
    assert job is not None
    assert job.dedupe_key == f"review:{REPO.lower()}\x1f{TICKET}:{HEAD_A}:r1:qa-9001"
    detail = json.loads(job.request.detail or "{}")
    assert (detail["source"], detail["round"]) == ("qa-evidence", "1/3")
    assert detail["evidence"]["qa"] == {
        "report_id": "9001",
        "result": "PASS",
        "report_url": f"https://github.com/{REPO}/pull/812#issuecomment-9001",
        "evidence_url": "https://evidence.example/run/9001",
    }

    brief = _review_brief(job)
    assert "Mode: `evidence-check`." in brief
    assert f"QA report `9001` reported `PASS` at https://github.com/{REPO}/pull/812#issuecomment-9001." in brief
    assert "Its evidence is at https://evidence.example/run/9001." in brief
    assert "The job data carries no QA report" not in brief

    run.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=1, report_id="9001"
    ) == (False, None)
    assert run.rows("SELECT reason FROM needs_attention") == []

    run.post("9002", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    assert run.dispatcher._queue_evidence_check(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id="9002"
    ) == (True, None)
    assert [row[0] for row in run.rows("SELECT dedupe_key FROM jobs WHERE action = 'review' ORDER BY rowid")] == [
        f"review:{REPO.lower()}\x1f{TICKET}:{HEAD_A}:r1",
        f"review:{REPO.lower()}\x1f{TICKET}:{HEAD_A}:r1:qa-9001",
        f"review:{REPO.lower()}\x1f{TICKET}:{HEAD_A}:r1:qa-9002",
    ]
    assert _state(run) == before_state
    assert run.qa_runs() == before_qa_runs


def test_queue_evidence_check_without_evidence_line_keeps_none_evidence_url(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    run.post("9003", qa_report(HEAD_A, "PASS", body="| qa-1 | ac-1 | Verified | local |\n"))
    assert run.dispatcher._queue_evidence_check(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id="9003"
    ) == (True, None)

    job = run.queue.claim("codex")
    assert job is not None
    assert json.loads(job.request.detail or "{}")["evidence"]["qa"] == {
        "report_id": "9003",
        "result": "PASS",
        "report_url": f"https://github.com/{REPO}/pull/812#issuecomment-9003",
        "evidence_url": None,
    }
    brief = _review_brief(job)
    assert "Mode: `evidence-check`." in brief
    assert "The report links no evidence." in brief
    assert "The job data carries no QA report" not in brief


def test_evidence_check_approve_recorded_without_shipping_and_hidden_from_latest(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    job1 = _queue_and_claim(run, approve, "9001")
    run.post("e1", _evidence_approve(HEAD_A, "1/3"))
    run.queue.finish(job1.id, owner="codex", handoff_comment_id="e1")
    run.poll()

    assert _outcome(run, "e1") == "evidence-check-approved"
    assert run.rows("SELECT * FROM ship_intents") == []
    assert run.actions.handoffs == []
    assert _state(run) == ("review", 0)
    latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
    assert latest is not None and latest[0].id == "v1"

    run.post(
        "9002",
        qa_report(HEAD_A, "PASS", arm="shootout", runner="cursor-cloud", body="Evidence: https://evidence.example/run/9002\n"),
    )
    assert run.dispatcher._queue_evidence_check(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id="9002"
    ) == (True, None)
    run.poll()

    assert _state(run) == ("review", 0)
    assert run.rows("SELECT * FROM ship_intents") == []
    assert run.rows(
        "SELECT state FROM jobs WHERE dedupe_key = ?",
        f"review:{REPO.lower()}\x1f{TICKET}:{HEAD_A}:r1:qa-9002",
    ) == [("queued",)]


def test_evidence_check_approve_recorded_in_merge_queue(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path, ship="handoff", finish_line="merge")
    run.post("9001", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"))
    run.finish("qa", "9001")
    run.poll(2)
    assert _state(run) == ("merge-queue", 0)
    ship_intents_before = run.rows("SELECT comment_id, status FROM ship_intents ORDER BY rowid")

    assert run.dispatcher._queue_evidence_check(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id="9001"
    ) == (True, None)
    job = run.queue.claim("codex")
    assert job is not None
    run.post("e1", _evidence_approve(HEAD_A, "1/3"))
    run.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
    run.poll()

    assert _outcome(run, "e1") == "evidence-check-approved"
    assert _state(run) == ("merge-queue", 0)
    assert run.rows("SELECT comment_id, status FROM ship_intents ORDER BY rowid") == ship_intents_before
    latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
    assert latest is not None and latest[0].id == "v1"


def test_evidence_check_approve_from_other_job_or_wrong_head_round_rejected(tmp_path: Path) -> None:
    normal = Harness(tmp_path / "normal", replace(qa_config(), gate="block"))
    normal.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    normal.poll()
    normal.post("e-normal", _evidence_approve(HEAD_A, "1/3"))
    normal.finish("codex", "e-normal")
    normal.poll()
    assert _outcome(normal, "e-normal") == "rejected-evidence-check-job"
    assert normal.rows("SELECT * FROM ship_intents") == []
    assert normal.dispatcher._latest_review_verdict(normal.thread.snapshot()) is None

    for name, report_id, comment_id, body, expected in (
        ("wrong-head", "9001", "e-head", _evidence_approve(HEAD_B, "1/3"), "rejected-evidence-check-job"),
        ("wrong-round", "9002", "e-round", _evidence_approve(HEAD_A, "2/3"), "rejected-evidence-check-job"),
        (
            "blocking",
            "9004",
            "e-blocking",
            _evidence_approve(HEAD_A, "1/3", body="1. [blocking] f-1. Rule: QA must show state. Missing screenshot.\n"),
            "rejected-approve-open-blocking",
        ),
    ):
        case, approve = _waiting_approve(tmp_path / name)
        job = _queue_and_claim(case, approve, report_id)
        case.post(comment_id, body)
        case.queue.finish(job.id, owner="codex", handoff_comment_id=comment_id)
        case.poll()
        assert _outcome(case, comment_id) == expected

    unreg, _approve = _waiting_approve(tmp_path / "unregistered")
    unreg.post("e-unreg", _evidence_approve(HEAD_A, "1/3"))
    unreg.poll()
    assert _outcome(unreg, "e-unreg") == "rejected-unregistered-verdict"

    pending, approve = _waiting_approve(tmp_path / "pending")
    running_job = _queue_and_claim(pending, approve, "9003")
    pending.post("e-pending", _evidence_approve(HEAD_A, "1/3"))
    pending.poll()
    assert _outcome(pending, "e-pending") is None
    pending.queue.finish(running_job.id, owner="codex", handoff_comment_id="e-pending")
    pending.poll()
    assert _outcome(pending, "e-pending") == "evidence-check-approved"


def test_ordinary_review_replay_answered_while_second_evidence_job_stays_claimable(
    tmp_path: Path,
) -> None:
    ordinary = Harness(tmp_path / "ordinary", replace(qa_config(), gate="block"))
    ordinary.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    ordinary.post("v1", verdict(HEAD_A, "REVISE"))
    ordinary.poll()
    assert _outcome(ordinary, "r1") == "answered-review"
    assert ordinary.queue.claim("codex") is None

    evidence, approve = _waiting_approve(tmp_path / "evidence")
    job1 = _queue_and_claim(evidence, approve, "9001")
    evidence.post("e1", _evidence_approve(HEAD_A, "1/3"))
    evidence.queue.finish(job1.id, owner="codex", handoff_comment_id="e1")
    evidence.poll()
    assert _outcome(evidence, "e1") == "evidence-check-approved"
    evidence.post(
        "9002",
        qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9002\n"),
    )
    assert evidence.dispatcher._queue_evidence_check(
        evidence.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id="9002"
    ) == (True, None)
    job2 = evidence.queue.claim("codex")
    assert job2 is not None and job2.id != job1.id


def test_evidence_job_unmarked_verdict_rejected_by_handoff_check_and_dispatcher(
    tmp_path: Path,
) -> None:
    run, approve = _waiting_approve(tmp_path)
    run.post("9001", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"))
    run.finish("qa", "9001")
    assert run.dispatcher._queue_evidence_check(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id="9001"
    ) == (True, None)
    job = run.queue.claim("codex")
    assert job is not None
    unmarked_body = verdict(HEAD_A, "APPROVE")
    run.post("9002", unmarked_body)

    expected = expected_for(job, "codex-bot")
    assert expected.check == "qa-evidence"
    assert expected_from_brief(_review_brief(job), job.id) == expected

    def fake_read(endpoint: str) -> dict[str, object]:
        assert endpoint == f"repos/{REPO}/issues/comments/9002"
        return {
            "issue_url": f"https://api.github.com/repos/{REPO}/issues/812",
            "user": {"login": "codex-login"},
            "body": unmarked_body,
        }

    found = handoff_check.problems(expected, "9002", fake_read, {"codex-login": ("codex-bot",)})
    assert any("check" in problem and "qa-evidence" in problem for problem in found), found
    assert body_problems(expected, _evidence_approve(HEAD_A, "1/3")) == []

    normal_id = run.rows(
        "SELECT id FROM jobs WHERE dedupe_key = ?",
        f"review:{REPO.lower()}\x1f{TICKET}:{HEAD_A}:r1",
    )[0][0]
    normal_expected = expected_from_db(run.queue.path, str(normal_id))
    assert normal_expected.check is None
    normal_problems = body_problems(normal_expected, _evidence_approve(HEAD_A, "1/3"))
    assert any("check" in problem and "qa-evidence" in problem for problem in normal_problems), normal_problems

    run.queue.finish(job.id, owner="codex", handoff_comment_id="9002")
    run.poll()

    assert _outcome(run, "9002") == "rejected-evidence-check-job"
    assert run.rows("SELECT comment_id, status FROM ship_intents") == []
    assert _state(run) == ("review", 0)
    latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
    assert latest is not None and latest[0].id == "v1"
    assert run.rows("SELECT comment_id FROM verdict_heads WHERE comment_id = '9002'") == []

    run.poll()
    assert _outcome(run, "v1") == "handed-off"
    assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v1", "completed")]


def test_evidence_job_unmarked_revise_rejected_without_spending_round(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    job = _queue_and_claim(run, approve, "9001")
    run.post("9002", verdict(HEAD_A, "REVISE"))
    run.queue.finish(job.id, owner="codex", handoff_comment_id="9002")
    run.poll()

    assert _outcome(run, "9002") == "rejected-evidence-check-job"
    assert _state(run) == ("review", 0)
    assert run.rows("SELECT * FROM jobs WHERE action = 'fix'") == []
    latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
    assert latest is not None and latest[0].id == "v1"


@pytest.mark.job_bound
def test_running_evidence_job_does_not_hold_unmarked_verdict_pending(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    job = _queue_and_claim(run, approve, "9001")
    run.post("9002", verdict(HEAD_A, "APPROVE"))
    run.poll()

    assert _outcome(run, "9002") == "rejected-unregistered-verdict"
    assert run.rows("SELECT comment_id, status FROM ship_intents") == []
    assert _state(run) == ("review", 0)
    assert run.rows("SELECT state FROM jobs WHERE id = ?", job.id) == [("running",)]
    latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
    assert latest is not None and latest[0].id == "v1"
