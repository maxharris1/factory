from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import tests.regenerate_brief_snapshots as snapshots
from lib import handoff_check, job_detail
from lib.brief import render_brief
from lib.dispatch.types import CIResult, Comment, FailedCheck
from lib.factory_md import HoldConfig, QaLane, parse_factory_context
from lib.handoff import parse_comment
from lib.handoff_check import body_problems, expected_for, expected_from_brief, expected_from_db
from lib.queue import JobRequest, Proof
from tests.pool_helpers import CLAIM_PROOF
from tests.qa_support import (
    EVIDENCE_CHECK_FACTORY_MD,
    HEAD_A,
    HEAD_B,
    REPO,
    TICKET,
    Harness,
    approve_evidence_check,
    evidence_verdict,
    qa_config,
    qa_report,
    ready,
    scenarios,
    verdict,
)

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")


def _evidence_approve(
    head: str, round_: str = "1/3", *, ac: str = "met", body: str = "**Review round 1 of 3: APPROVE**\n"
) -> str:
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


def test_a_cancelled_evidence_check_queues_again_but_a_live_one_dedupes(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    run.post("9001", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"))
    snapshot = run.thread.snapshot()

    def queue() -> tuple[bool, Comment | None]:
        return run.dispatcher._queue_evidence_check(
            snapshot, approve, head=HEAD_A, review_round=1, report_id="9001"
        )

    assert queue() == (True, None)
    [(first,)] = run.rows("SELECT id FROM jobs WHERE dedupe_key = ?", _check_key("9001"))
    run.queue.cancel(first, "paused-by:question")
    assert queue() == (True, None)
    assert queue() == (False, None)

    assert _evidence_checks(run) == [
        (_check_key("9001"), "1/3", "cancelled"),
        (f"{_check_key('9001')}:1", "1/3", "queued"),
    ]


def test_a_failed_evidence_check_whose_retry_was_cancelled_queues_again(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    run.post("9001", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"))
    snapshot = run.thread.snapshot()

    def queue() -> tuple[bool, Comment | None]:
        return run.dispatcher._queue_evidence_check(
            snapshot, approve, head=HEAD_A, review_round=1, report_id="9001"
        )

    assert queue() == (True, None)
    first = run.queue.claim("codex")
    assert first is not None
    run.queue.finish(first.id, owner="codex", handoff_comment_id=None)
    assert queue() == (False, None)
    retry, _inserted = run.queue.enqueue_retry(
        first.id, replace(first.request, attempt=2), dedupe_key=f"t6-retry:{first.id}:g2"
    )
    assert queue() == (False, None)
    run.queue.cancel(retry.id, "paused-by:question")

    assert queue() == (True, None)
    assert queue() == (False, None)
    assert _evidence_checks(run) == [
        (_check_key("9001"), "1/3", "failed"),
        (f"t6-retry:{first.id}:g2", "1/3", "cancelled"),
        (f"{_check_key('9001')}:1", "1/3", "queued"),
    ]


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


def test_evidence_check_approve_releases_the_waiting_approve_into_the_merge_queue(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path, ship="handoff", finish_line="merge")
    run.post("9001", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"))
    run.finish("qa", "9001")
    run.poll(2)
    assert _state(run) == ("review", 0)
    assert run.rows("SELECT * FROM ship_intents") == []

    approve_evidence_check(run)
    assert _outcome(run, "e1") == "evidence-check-approved"
    run.poll()

    assert _state(run) == ("merge-queue", 0)
    assert [row[0] for row in run.rows("SELECT comment_id FROM ship_intents ORDER BY rowid")] == ["v1"]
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
    assert _outcome(run, "v1") is None
    assert run.rows("SELECT comment_id, status FROM ship_intents") == []
    assert run.actions.handoffs == []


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


def _evidence_checks(run: Harness) -> list[tuple]:
    return run.rows(
        "SELECT dedupe_key, json_extract(detail, '$.round'), state FROM jobs "
        "WHERE action = 'review' AND json_extract(detail, '$.source') = 'qa-evidence' ORDER BY rowid"
    )


def _check_key(report_id: str) -> str:
    return f"review:{REPO.lower()}\x1f{TICKET}:{HEAD_A}:r1:qa-{report_id}"


def _qa_passes(run: Harness, report_id: str) -> None:
    run.post(report_id, qa_report(HEAD_A, "PASS", body=f"Evidence: https://evidence.example/run/{report_id}\n"))
    run.finish("qa", report_id)


def _reported_again(run: Harness, report_id: str, body: str) -> None:
    run.post(report_id, body)
    with run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runs (run_id, repo, ticket_id, head, patch_id, round, attempt, scope, runner, arm,
                                 job_id, state, result, cause, reason, comment_id, started_at, finished_at)
            SELECT ?, repo, ticket_id, head, patch_id, round, attempt + 1, scope, ?, arm,
                   job_id, 'reported', ?, ?, NULL, ?, started_at, finished_at
            FROM qa_runs WHERE head = ? AND arm = 'primary' ORDER BY rowid DESC LIMIT 1
            """,
            (
                f"run-{report_id}",
                f"runner-{report_id}",
                "FAIL" if "result=FAIL" in body else "PASS",
                "product" if "result=FAIL" in body else None,
                report_id,
                HEAD_A,
            ),
        )
        connection.commit()


def test_pass_after_approve_queues_one_evidence_check_and_releases_waiting_approve(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _qa_passes(run, "q1")
    run.poll(3)

    assert _evidence_checks(run) == [(_check_key("q1"), "1/3", "queued")]
    assert _state(run) == ("review", 0)
    assert run.actions.handoffs == []
    assert _outcome(run, "v1") is None

    approve_evidence_check(run)
    assert _outcome(run, "e1") == "evidence-check-approved"
    assert run.actions.handoffs == []

    run.poll()
    assert run.actions.handoffs == [HEAD_A]
    assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v1", "completed")]
    latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
    assert latest is not None and latest[0].id == "v1"
    assert len(_evidence_checks(run)) == 1


def _failed_ship_to_redrive(run: Harness) -> None:
    with run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status, redrive) "
            "VALUES (?, ?, 'v1', ?, 'handoff', 'failed', 'eligible')",
            (REPO.lower(), TICKET, HEAD_A),
        )
        connection.execute(
            "INSERT INTO handled_comments (repo, ticket_id, comment_id, outcome) "
            "VALUES (?, ?, 'v1', 'failed-verdict-GitHubAdapterError')",
            (REPO.lower(), TICKET),
        )
        connection.commit()


def test_redrive_path_waits_for_evidence_check_then_ships_waiting_approve(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _failed_ship_to_redrive(run)
    _qa_passes(run, "q1")
    run.poll(3)

    assert _evidence_checks(run) == [(_check_key("q1"), "1/3", "queued")]
    assert run.rows("SELECT status, redrive FROM ship_intents") == [("failed", "eligible")]
    assert run.actions.handoffs == []

    approve_evidence_check(run)
    run.poll()

    assert run.actions.handoffs == [HEAD_A]
    assert run.rows("SELECT status, redrive FROM ship_intents") == [("completed", "spent")]


def test_second_pass_queues_distinct_check_and_fail_after_check_does_not_ship(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _qa_passes(run, "q1")
    run.poll(2)
    _reported_again(run, "q2", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/q2\n"))
    run.poll(3)

    assert _evidence_checks(run) == [
        (_check_key("q1"), "1/3", "queued"),
        (_check_key("q2"), "1/3", "queued"),
    ]

    approve_evidence_check(run, "e1")
    run.poll()
    assert _outcome(run, "e1") == "evidence-check-approved"
    assert run.actions.handoffs == []

    _reported_again(
        run,
        "q3",
        qa_report(
            HEAD_A,
            "FAIL",
            cause="product",
            body="- [blocking] f-1 broken\nEvidence: https://evidence.example/run/q3\n| qa-1 | ac-1 | Failed | x |\n",
        ),
    )
    run.poll(3)

    assert run.actions.handoffs == []
    assert run.rows("SELECT * FROM ship_intents") == []
    assert [row[:2] for row in run.rows("SELECT action, head FROM jobs WHERE action = 'fix'")] == [("fix", HEAD_A)]
    assert len(_evidence_checks(run)) == 2


def test_approving_review_carrying_report_ships_without_evidence_check(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    with run.queue.connect() as connection:
        [(job_id, detail)] = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'review' AND handoff_comment_id = 'v1'"
        ).fetchall()
        data = json.loads(job_detail.load_row(connection, job_id, detail) or "{}")
        data["evidence"]["qa"] = {"report_id": "q1", "result": "PASS", "report_url": None, "evidence_url": None}
        slim, spill = job_detail.split(json.dumps(data))
        assert spill is not None
        job_detail.write(job_detail.root(connection), job_id, spill)
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (slim, job_id))
        connection.commit()
    _qa_passes(run, "q1")
    run.poll(3)

    assert run.actions.handoffs == [HEAD_A]
    assert _evidence_checks(run) == []


def test_retried_evidence_check_job_releases_waiting_approve(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _qa_passes(run, "q1")
    run.poll(2)
    failed = run.queue.claim("codex")
    assert failed is not None
    run.queue.finish(failed.id, owner="codex", handoff_comment_id=None)
    run.poll()

    retried = [row for row in _evidence_checks(run) if row[2] == "queued"]
    assert len(retried) == 1 and retried[0][0].startswith("t6-retry:")

    approve_evidence_check(run)
    run.poll()

    assert _outcome(run, "e1") == "evidence-check-approved"
    assert run.actions.handoffs == [HEAD_A]


@pytest.mark.job_bound
def test_a_refused_evidence_approve_is_not_adopted_when_its_check_fails(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _qa_passes(run, "q1")
    run.poll(2)
    check = run.queue.claim("codex")
    assert check is not None
    run.post("e-lost", _evidence_approve(HEAD_A, "1/3"))
    run.queue.record_invalid_handoff(
        check.id, owner="codex", comment_id="e-lost", detail="no round line", proof=Proof(CLAIM_PROOF)
    )
    run.queue.finish(check.id, owner="codex", handoff_comment_id=None)
    run.poll(3)

    assert run.actions.handoffs == []
    assert [row[2] for row in _evidence_checks(run)] == ["failed", "queued"]


def test_a_later_review_reusing_the_approve_id_does_not_carry_its_report_for_the_approve(
    tmp_path: Path,
) -> None:
    run, _approve = _waiting_approve(tmp_path)
    run.queue.enqueue(
        JobRequest(
            repo=REPO, ticket_id=TICKET, action="review", recipient="codex",
            source_comment_id="r1", timeout_seconds=600, head=HEAD_A,
            detail=json.dumps(
                {
                    "action": "review",
                    "round": "2/3",
                    "evidence": {
                        "qa": {"report_id": "q1", "result": "PASS", "report_url": None, "evidence_url": None}
                    },
                }
            ),
        ),
        dedupe_key="later-review",
    )
    later = run.queue.claim("codex")
    assert later is not None
    run.queue.finish(later.id, owner="codex", handoff_comment_id="v1")
    _qa_passes(run, "q1")
    run.poll(3)

    assert run.actions.handoffs == []
    assert _evidence_checks(run) == [(_check_key("q1"), "1/3", "queued")]


@pytest.mark.parametrize("path", ["verdict", "redrive", "merge-queue"])
def test_question_pause_in_evidence_check_keeps_waiting_approve_for_release(tmp_path: Path, path: str) -> None:
    run, _approve = _waiting_approve(tmp_path, finish_line="merge" if path == "merge-queue" else "ready-for-review")
    if path == "redrive":
        _failed_ship_to_redrive(run)
    _qa_passes(run, "q1")
    run.poll(3)
    run.finish("codex", "question")
    run.post(
        "question",
        "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n"
        "## Questions\n1. Does the evidence cover the empty state?\n",
    )
    run.poll(3)
    assert _state(run) == ("waiting-max", 0)
    assert _outcome(run, "v1") == (None if path != "redrive" else "failed-verdict-GitHubAdapterError")

    run.post("answers", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nAnswers.\n")
    run.poll(2)
    assert run.actions.handoffs == []

    approve_evidence_check(run)
    run.poll(3)

    assert _outcome(run, "e1") == "evidence-check-approved"
    if path == "merge-queue":
        assert _state(run) == ("merge-queue", 0)
        assert [row[0] for row in run.rows("SELECT comment_id FROM ship_intents")] == ["v1"]
    else:
        assert run.actions.handoffs == [HEAD_A]
        assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v1", "completed")]


QUESTION = (
    "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n"
    "## Questions\n1. Does the evidence cover the empty state?\n"
)
ANSWER = "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nAnswers.\n"


def test_repeated_question_pause_in_evidence_check_keeps_waiting_approve_for_release(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _qa_passes(run, "q1")
    run.poll(3)
    for n in (1, 2):
        run.finish("codex", f"question{n}")
        run.post(f"question{n}", QUESTION)
        run.poll(3)
        assert _state(run) == ("waiting-max", 0)
        assert _outcome(run, "v1") is None
        run.post(f"answer{n}", ANSWER)
        run.poll(2)

    approve_evidence_check(run)
    run.poll(3)

    assert _outcome(run, "e1") == "evidence-check-approved"
    assert run.actions.handoffs == [HEAD_A]
    assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v1", "completed")]


def test_question_posted_before_evidence_check_registers_keeps_waiting_approve(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _qa_passes(run, "q1")
    run.poll(3)
    asking = run.queue.claim("codex")
    assert asking is not None
    run.post("question", QUESTION)
    run.poll(3)
    assert _state(run) == ("waiting-max", 0)
    assert _outcome(run, "v1") is None

    run.queue.finish(asking.id, owner="codex", handoff_comment_id="question")
    run.post("answers", ANSWER)
    run.poll(2)
    approve_evidence_check(run)
    run.poll(3)

    assert _outcome(run, "e1") == "evidence-check-approved"
    assert run.actions.handoffs == [HEAD_A]


EVIDENCE_REVISE_BODY = "1. [blocking] f-1. Rule: QA must prove the happy path. Missing screenshot.\n"


def _claim_and_revise_evidence(
    run: Harness, comment_id: str = "e1", *, body: str = EVIDENCE_REVISE_BODY
) -> None:
    job = run.queue.claim("codex")
    assert job is not None
    detail = json.loads(job.request.detail or "{}")
    assert detail["source"] == "qa-evidence", detail.get("source")
    assert job.request.head is not None
    run.post(
        comment_id,
        evidence_verdict(job.request.head, detail["round"], verdict_="REVISE", body=body),
    )
    run.queue.finish(job.id, owner="codex", handoff_comment_id=comment_id)


def test_evidence_check_revise_starts_fix_round_and_supersedes_waiting_approve(tmp_path: Path) -> None:
    run, _approve = _waiting_approve(tmp_path)
    _qa_passes(run, "9001")
    run.poll(2)

    _claim_and_revise_evidence(run, "e1")
    run.poll(3)

    assert _outcome(run, "e1") == "queued-review-fix"
    assert _state(run) == ("fixing", 1)
    fixes = run.rows("SELECT source_comment_id, head, detail FROM jobs WHERE action = 'fix' ORDER BY rowid")
    assert len(fixes) == 1
    assert fixes[0][:2] == ("e1", HEAD_A)
    assert json.loads(fixes[0][2])["round"] == "2/3"
    assert _outcome(run, "v1") == "superseded-approve"
    assert run.rows("SELECT action FROM jobs WHERE recipient = 'grok'") == []
    assert run.actions.handoffs == []
    latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
    assert latest is not None and latest[0].id == "e1"
    assert run.rows("SELECT comment_id, verdict FROM verdict_heads WHERE comment_id = 'e1'") == [("e1", "REVISE")]

    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE", round_="2/3"))
    run.poll()
    run.post("9002", qa_report(HEAD_B, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    run.finish("qa", "9002")
    run.poll(2)
    approve_evidence_check(run, "e2")
    run.poll()

    assert run.actions.handoffs == [HEAD_B]
    assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v2", "completed")]


def test_evidence_check_revise_paths_and_mismatched_job_rejection(tmp_path: Path) -> None:
    mq, mq_approve = _waiting_approve(tmp_path / "merge-queue", ship="handoff", finish_line="merge")
    _qa_passes(mq, "9001")
    mq.poll(2)
    approve_evidence_check(mq, "e0")
    mq.poll()
    assert _state(mq) == ("merge-queue", 0)
    assert mq.rows("SELECT approved_head FROM ticket_state") == [(HEAD_A,)]
    _reported_again(mq, "9002", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    assert mq.dispatcher._queue_evidence_check(
        mq.thread.snapshot(), mq_approve, head=HEAD_A, review_round=1, report_id="9002"
    ) == (True, None)
    _claim_and_revise_evidence(mq, "e1")
    mq.poll(3)
    assert _outcome(mq, "e1") == "queued-review-fix"
    assert _state(mq) == ("fixing", 1)
    assert mq.rows("SELECT approved_head FROM ticket_state") == [(None,)]
    mq_fixes = mq.rows("SELECT source_comment_id, head, detail FROM jobs WHERE action = 'fix'")
    assert len(mq_fixes) == 1
    assert mq_fixes[0][:2] == ("e1", HEAD_A)
    assert json.loads(mq_fixes[0][2])["round"] == "2/3"

    redrive, _redrive_approve = _waiting_approve(tmp_path / "redrive")
    _failed_ship_to_redrive(redrive)
    _qa_passes(redrive, "9001")
    redrive.poll(3)
    _claim_and_revise_evidence(redrive, "e1")
    redrive.poll(3)
    assert _outcome(redrive, "e1") == "queued-review-fix"
    assert _state(redrive) == ("fixing", 1)
    assert redrive.rows("SELECT status, redrive FROM ship_intents") == [("failed", "spent")]
    assert redrive.actions.handoffs == []

    hold_run = Harness(tmp_path / "hold", replace(qa_config(), gate="block"))
    hold_run.thread.base = replace(
        hold_run.thread.base,
        factory=replace(
            hold_run.thread.base.factory,
            hold=HoldConfig(label="factory:hold", approver="maxharris1"),
        ),
        labels=("factory:hold",),
        changed_files=(),
        label_events=(),
        factory_md_trust_changed=False,
    )
    hold_run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    hold_run.poll()
    hold_run.finish("codex", "v1")
    hold_run.post("v1", verdict(HEAD_A, "APPROVE"))
    hold_run.poll()
    _qa_passes(hold_run, "9001")
    hold_run.poll(2)
    approve_evidence_check(hold_run, "e0")
    hold_run.poll(2)
    assert _state(hold_run) == ("awaiting-ok", 0)
    assert _outcome(hold_run, "v1") is None
    _reported_again(hold_run, "9002", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    hold_run.poll(2)
    _claim_and_revise_evidence(hold_run, "e1")
    hold_run.poll(3)
    assert _outcome(hold_run, "e1") == "queued-review-fix"
    assert _state(hold_run) == ("fixing", 1)
    assert _outcome(hold_run, "v1") == "superseded-approve"
    assert hold_run.rows("SELECT action FROM jobs WHERE recipient = 'grok' AND action IN ('stale', 'rejected')") == []

    mismatch, _mismatch_approve = _waiting_approve(tmp_path / "mismatch")
    mismatch.queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id=TICKET,
            action="review",
            recipient="codex",
            source_comment_id="r1",
            timeout_seconds=600,
            head=HEAD_A,
            detail=json.dumps({"action": "review", "round": "1/3"}),
        ),
        dedupe_key="normal-review-extra",
    )
    normal_job = mismatch.queue.claim("codex")
    assert normal_job is not None
    mismatch.post("e-normal", evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY))
    mismatch.queue.finish(normal_job.id, owner="codex", handoff_comment_id="e-normal")
    mismatch.poll(2)
    assert _outcome(mismatch, "e-normal") == "rejected-evidence-check-job"
    assert _state(mismatch) == ("review", 0)
    assert _outcome(mismatch, "v1") is None
    assert mismatch.rows("SELECT * FROM jobs WHERE action = 'fix'") == []
    assert mismatch.rows("SELECT comment_id FROM verdict_heads WHERE comment_id = 'e-normal'") == []
    latest = mismatch.dispatcher._latest_review_verdict(mismatch.thread.snapshot())
    assert latest is not None and latest[0].id == "v1"


def test_duplicate_verdict_compares_check_key(tmp_path: Path) -> None:
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    full_approve = run.post("v-approve", verdict(HEAD_A, "APPROVE"), head=HEAD_A)
    ev_approve = run.post("e-approve", evidence_verdict(HEAD_A, "1/3", verdict_="APPROVE"))
    full_revise = run.post("v-revise", verdict(HEAD_A, "REVISE"))
    ev_revise_1 = run.post("e-revise-1", evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY))
    ev_revise_2 = run.post("e-revise-2", evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY))
    snapshot = run.thread.snapshot()
    comments = list(snapshot.comments)

    run.dispatcher._mark_handled(snapshot, full_approve.id, "handed-off")
    run.dispatcher._mark_handled(snapshot, full_revise.id, "queued-review-fix")
    assert run.dispatcher._duplicate_verdict(
        snapshot, ev_approve, parse_comment(ev_approve.body).as_dict(), comments
    ) is False
    assert run.dispatcher._duplicate_verdict(
        snapshot, ev_revise_1, parse_comment(ev_revise_1.body).as_dict(), comments
    ) is False

    run.dispatcher._mark_handled(snapshot, ev_revise_1.id, "queued-review-fix")
    assert run.dispatcher._duplicate_verdict(
        snapshot, ev_revise_2, parse_comment(ev_revise_2.body).as_dict(), comments
    ) is True


def test_evidence_check_end_to_end_renders_brief_and_ships_only_after_evidence_approve(tmp_path: Path) -> None:
    qa = replace(
        qa_config(gate="block"),
        lane=QaLane(
            boot="bash scripts/qa/boot-lane.sh",
            doctor=("bash scripts/qa/doctor.sh",),
            base_url="http://127.0.0.1:8080",
        ),
        verify="verify-demo",
    )
    context, findings = parse_factory_context(EVIDENCE_CHECK_FACTORY_MD)
    assert context is not None and not [f for f in findings if f.severity == "error"], findings

    run = Harness(tmp_path, qa)
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    report_url = "https://github.com/owner/repo/pull/812#issuecomment-9001"
    run.post(
        "9001",
        qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"),
        url=report_url,
    )
    run.finish("qa", "9001")
    run.poll(3)

    assert run.actions.handoffs == []
    assert _outcome(run, "v1") is None

    job = run.queue.claim("codex")
    assert job is not None
    brief = render_brief(
        job, bot="codex-bot", context=context, context_ref="dev", factory_root=snapshots.BOX_FACTORY_ROOT
    )
    for expected in (
        "Mode: `evidence-check`.",
        report_url,
        "https://evidence.example/run/9001",
        "check=qa-evidence",
        "Do not boot or drive the app",
    ):
        assert expected in brief, expected
    for forbidden in (
        "The job data carries no QA report",
        "bash scripts/qa/boot-lane.sh",
        "Run the boot command",
        "bash scripts/qa/doctor.sh",
        "doctor",
        "http://127.0.0.1:8080",
        "base_url",
        "- verify skill:",
        ".claude/skills/verify-demo/SKILL.md",
        "verify-demo",
        "Run the verify skill",
        "verify result",
    ):
        assert forbidden not in brief, forbidden

    run.post("e1", evidence_verdict(HEAD_A, "1/3"))
    run.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
    run.poll()
    assert _outcome(run, "e1") == "evidence-check-approved"
    assert run.actions.handoffs == []

    run.poll()
    assert run.actions.handoffs == [HEAD_A]
    assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v1", "completed")]


@pytest.mark.parametrize("stop_on", ["rounds", "convergence"])
def test_evidence_check_revise_at_round_two_reusing_f1_starts_fix_round(
    tmp_path: Path, stop_on: str
) -> None:
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.thread.base = replace(
        run.thread.base,
        factory=replace(run.thread.base.factory, stop_on=stop_on),
    )
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    _qa_passes(run, "9001")
    run.finish("codex", "v1")
    run.post(
        "v1",
        verdict(HEAD_A, "REVISE", round_="1/3")
        + "1. [blocking] f-1. Rule: the parser must reject prose.\n",
    )
    run.poll(2)
    assert _outcome(run, "v1") == "queued-review-fix"

    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE", round_="2/3"))
    run.poll()
    run.post("9002", qa_report(HEAD_B, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    run.finish("qa", "9002")
    run.poll(2)

    _claim_and_revise_evidence(run, "e2")
    run.poll(3)

    assert _outcome(run, "e2") == "queued-review-fix"
    assert _state(run) == ("fixing", 2)
    assert _outcome(run, "v2") == "superseded-approve"
    assert run.rows("SELECT action, detail FROM jobs WHERE recipient = 'grok'") == []
    fixes = run.rows(
        "SELECT id, source_comment_id, head, detail FROM jobs WHERE action = 'fix' ORDER BY rowid"
    )
    assert len(fixes) == 2
    assert fixes[1][1:3] == ("e2", HEAD_B)
    with run.queue.connect() as connection:
        fix_detail = json.loads(job_detail.load_row(connection, fixes[1][0], fixes[1][3]) or "{}")
    assert fix_detail["round"] == "3/3"
    assert [item["id"] for item in fix_detail["evidence"]["findings"]["findings"]] == ["f-1"]
    assert fix_detail["evidence"]["findings"]["findings"][0]["rule"] == "QA must prove the happy path"


def test_evidence_check_revise_fix_findings_drop_closed_earlier_findings(tmp_path: Path) -> None:
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    _qa_passes(run, "9001")
    run.finish("codex", "v1")
    run.post(
        "v1",
        verdict(HEAD_A, "REVISE", round_="1/3")
        + "1. [blocking] f-1. Rule: the parser must reject prose.\n"
        + "2. [blocking] f-2. Rule: empty input must return None.\n",
    )
    run.poll(2)
    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE", round_="2/3"))
    run.poll()
    run.post("9002", qa_report(HEAD_B, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    run.finish("qa", "9002")
    run.poll(2)

    _claim_and_revise_evidence(run, "e2")
    run.poll(3)

    assert _outcome(run, "e2") == "queued-review-fix"
    fixes = run.rows("SELECT id, detail FROM jobs WHERE action = 'fix' ORDER BY rowid")
    with run.queue.connect() as connection:
        fix_detail = json.loads(job_detail.load_row(connection, fixes[1][0], fixes[1][1]) or "{}")
    assert [item["id"] for item in fix_detail["evidence"]["findings"]["findings"]] == ["f-1"]


def test_evidence_check_revise_retires_covering_ready_without_extra_review_or_stale_wake(
    tmp_path: Path,
) -> None:
    def _red_ci_covered_setup(name: str) -> Harness:
        run = Harness(tmp_path / name, replace(qa_config(), gate="block"))
        run.thread.base = replace(
            run.thread.base,
            factory=replace(run.thread.base.factory, start_before_ci=True),
        )
        run.thread.ci[HEAD_A] = CIResult("pending")
        run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        run.poll()
        run.thread.ci[HEAD_A] = CIResult(
            "failure", failed=(FailedCheck("test", cause="code"),)
        )
        run.finish("codex", "v1")
        run.post("v1", verdict(HEAD_A, "APPROVE", round_="1/3"))
        run.poll(2)
        assert _outcome(run, "v1") == "approve-ci-red-fix"
        assert _state(run) == ("fixing", 0)

        run.thread.ci[HEAD_A] = CIResult("success")
        run.finish("claude", "r2")
        run.post("r2", ready(HEAD_A, round_="1/3", body=scenarios("qa-1")), head=HEAD_A)
        run.poll(2)
        _qa_passes(run, "9001")
        run.poll(2)
        assert _outcome(run, "r2") is None
        return run

    run = _red_ci_covered_setup("revise")
    job = run.queue.claim("codex")
    assert job is not None
    detail = json.loads(job.request.detail or "{}")
    assert detail["source"] == "qa-evidence"
    run.post(
        "e1",
        evidence_verdict(HEAD_A, detail["round"], verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
    )
    run.poll(2)
    assert run.rows("SELECT action, state, source_comment_id FROM jobs WHERE state = 'queued'") == []
    assert _outcome(run, "r2") is None

    run.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
    run.poll(3)

    assert _outcome(run, "e1") == "queued-review-fix"
    assert _outcome(run, "r2") == "stale-ready-verdict"
    assert _state(run) == ("fixing", 1)
    queued = [
        (action, recipient, state, source, json.loads(raw)["round"])
        for action, recipient, state, source, raw in run.rows(
            "SELECT action, recipient, state, source_comment_id, detail FROM jobs WHERE state = 'queued' ORDER BY rowid"
        )
    ]
    assert queued == [("fix", "claude", "queued", "e1", "2/3")]
    assert run.rows("SELECT action FROM jobs WHERE recipient = 'grok'") == []

    run.finish("claude", "r3")
    run.post("r3", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE", round_="2/3"))
    run.poll()
    run.post("9002", qa_report(HEAD_B, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    run.finish("qa", "9002")
    run.poll(2)
    approve_evidence_check(run, "e2")
    run.poll()
    assert run.actions.handoffs == [HEAD_B]

    paused = _red_ci_covered_setup("question-pause")
    paused.finish("codex", "q1")
    paused.post("q1", QUESTION)
    paused.poll(3)
    assert _state(paused) == ("waiting-max", 0)
    assert paused.rows("SELECT action, source_comment_id FROM jobs WHERE state = 'queued' AND action = 'review'") == []
    paused.post("a1", ANSWER)
    paused.poll(2)
    _claim_and_revise_evidence(paused, "e1")
    paused.poll(3)
    assert _outcome(paused, "e1") == "queued-review-fix"
    assert _outcome(paused, "r2") == "stale-ready-verdict"
    assert _state(paused) == ("fixing", 1)
    assert [
        (action, source, json.loads(raw)["round"])
        for action, source, raw in paused.rows(
            "SELECT action, source_comment_id, detail FROM jobs WHERE state = 'queued' ORDER BY rowid"
        )
    ] == [("fix", "e1", "2/3")]
    assert paused.rows("SELECT action FROM jobs WHERE recipient = 'grok' AND action = 'stale'") == []


def _evidence_round(
    run: Harness,
    *,
    number: int,
    head: str,
    body: str = EVIDENCE_REVISE_BODY,
) -> None:
    if number > 1:
        run.finish("claude", f"r{number}")
    run.post(f"r{number}", ready(head, round_=f"{number}/3", body=scenarios("qa-1")), head=head)
    run.poll()
    run.finish("codex", f"v{number}")
    run.post(f"v{number}", verdict(head, "APPROVE", round_=f"{number}/3"))
    run.poll()
    report_id = str(9000 + number)
    run.post(
        report_id,
        qa_report(head, "PASS", body=f"Evidence: https://evidence.example/run/{report_id}\n"),
    )
    run.finish("qa", report_id)
    run.poll(2)
    _claim_and_revise_evidence(run, f"e{number}", body=body)
    run.poll(3)


@pytest.mark.parametrize("stop_on", ["rounds", "convergence"])
def test_consecutive_evidence_check_revises_with_same_finding_park_on_repeat(
    tmp_path: Path, stop_on: str
) -> None:
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.thread.base = replace(
        run.thread.base,
        factory=replace(run.thread.base.factory, stop_on=stop_on),
    )

    _evidence_round(run, number=1, head=HEAD_A)
    assert _outcome(run, "e1") == "queued-review-fix"
    assert _state(run) == ("fixing", 1)

    _evidence_round(run, number=2, head=HEAD_B)
    assert _outcome(run, "e2") == "waiting-max-repeat"
    assert _state(run) == ("waiting-max", 2)
    assert run.rows("SELECT cap_extra FROM ticket_state") == [(0,)]
    assert _outcome(run, "v2") == "superseded-approve"
    assert run.rows("SELECT action, source_comment_id FROM jobs WHERE recipient = 'grok'") == [
        ("clarify", "e2")
    ]


def test_consecutive_flat_evidence_check_revises_with_fresh_ids_stall_under_convergence(
    tmp_path: Path,
) -> None:
    head_c = "c" * 40
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.thread.base = replace(
        run.thread.base,
        factory=replace(run.thread.base.factory, stop_on="convergence"),
    )

    _evidence_round(
        run,
        number=1,
        head=HEAD_A,
        body="1. [blocking] f-1. Rule: QA must prove login. Missing screenshot.\n",
    )
    assert _outcome(run, "e1") == "queued-review-fix"

    _evidence_round(
        run,
        number=2,
        head=HEAD_B,
        body="1. [blocking] f-2. Rule: QA must prove logout. Missing screenshot.\n",
    )
    assert _outcome(run, "e2") == "queued-review-fix"
    assert _state(run) == ("fixing", 2)

    _evidence_round(
        run,
        number=3,
        head=head_c,
        body="1. [blocking] f-3. Rule: QA must prove settings. Missing screenshot.\n",
    )
    assert _outcome(run, "e3") == "capped-review"
    assert _state(run) == ("capped", 3)
    assert run.rows("SELECT cap_extra FROM ticket_state") == [(0,)]
    assert run.rows("SELECT stop FROM review_events WHERE comment_id = 'e3'") == [("stalled",)]
    assert _outcome(run, "v3") == "superseded-approve"
    assert run.rows("SELECT action, source_comment_id FROM jobs WHERE recipient = 'grok'") == [
        ("capped", "e3")
    ]


def test_flat_full_reviews_then_evidence_check_revise_stalls_under_convergence(
    tmp_path: Path,
) -> None:
    head_c = "c" * 40
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.thread.base = replace(
        run.thread.base,
        factory=replace(run.thread.base.factory, stop_on="convergence"),
    )
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    _qa_passes(run, "9001")
    run.finish("codex", "v1")
    run.post(
        "v1",
        verdict(HEAD_A, "REVISE", round_="1/3")
        + "1. [blocking] f-1. Rule: the parser must reject prose.\n",
    )
    run.poll(2)
    assert _outcome(run, "v1") == "queued-review-fix"

    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.post("9002", qa_report(HEAD_B, "PASS", body="Evidence: https://evidence.example/run/9002\n"))
    run.finish("qa", "9002")
    run.finish("codex", "v2")
    run.post(
        "v2",
        verdict(HEAD_B, "REVISE", round_="2/3")
        + "1. [blocking] f-2. Rule: empty input must return None.\n",
    )
    run.poll(2)
    assert _outcome(run, "v2") == "queued-review-fix"

    _evidence_round(run, number=3, head=head_c)
    assert _outcome(run, "e3") == "capped-review"
    assert _state(run) == ("capped", 3)
    assert run.rows("SELECT cap_extra FROM ticket_state") == [(0,)]
    assert run.rows("SELECT stop FROM review_events WHERE comment_id = 'e3'") == [("stalled",)]
    assert _outcome(run, "v3") == "superseded-approve"
    assert run.rows("SELECT action, source_comment_id FROM jobs WHERE recipient = 'grok'") == [
        ("capped", "e3")
    ]


def test_full_revise_then_two_evidence_check_revises_parks_and_quotes_evidence_only(
    tmp_path: Path,
) -> None:
    head_c = "c" * 40
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.thread.base = replace(
        run.thread.base,
        factory=replace(run.thread.base.factory, stop_on="convergence"),
    )
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    _qa_passes(run, "9001")
    run.finish("codex", "v1")
    run.post(
        "v1",
        verdict(HEAD_A, "REVISE", round_="1/3")
        + "1. [blocking] f-1. Rule: the parser must reject prose.\n",
    )
    run.poll(2)
    assert _outcome(run, "v1") == "queued-review-fix"

    _evidence_round(run, number=2, head=HEAD_B)
    assert _outcome(run, "e2") == "queued-review-fix"
    assert _state(run) == ("fixing", 2)

    _evidence_round(run, number=3, head=head_c)
    assert _outcome(run, "e3") == "waiting-max-repeat"
    assert _state(run) == ("waiting-max", 3)
    assert run.rows("SELECT cap_extra FROM ticket_state") == [(0,)]
    assert _outcome(run, "v3") == "superseded-approve"
    wakes = run.rows("SELECT action, source_comment_id, detail FROM jobs WHERE recipient = 'grok'")
    assert len(wakes) == 1
    assert wakes[0][:2] == ("clarify", "e3")
    payload = json.loads(wakes[0][2])
    assert "repeat-block: f-1" in payload["detail"]
    assert "e2" in payload["question"]
    assert "e3" in payload["question"]
    assert "the parser must reject prose" not in payload["question"]


def test_qa_pass_without_evidence_url_skips_evidence_check_and_ships(tmp_path: Path) -> None:
    run = Harness(tmp_path / "block", replace(qa_config(), gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE", round_="1/3"))
    run.poll()
    run.post("9001", qa_report(HEAD_A, "PASS", body="| qa-1 | ac-1 | Verified |\n"))
    run.finish("qa", "9001")
    run.poll(3)

    assert _evidence_checks(run) == []
    assert run.actions.handoffs == [HEAD_A]

    report_run = Harness(tmp_path / "report", replace(qa_config(), gate="report"))
    report_run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    report_run.poll()
    report_run.finish("codex", "v1")
    report_run.post("v1", verdict(HEAD_A, "APPROVE", round_="1/3"))
    report_run.poll()
    report_run.post("9001", qa_report(HEAD_A, "PASS", body="| qa-1 | ac-1 | Verified |\n"))
    report_run.finish("qa", "9001")
    report_run.poll(3)

    assert _evidence_checks(report_run) == []


def _same_head_round2_approve(
    tmp_path: Path,
    *,
    hold: HoldConfig | None = None,
    labels: tuple[str, ...] = (),
) -> Harness:
    run, _approve = _waiting_approve(tmp_path)
    if hold is not None or labels:
        run.thread.base = replace(
            run.thread.base,
            factory=replace(run.thread.base.factory, hold=hold),
            labels=labels,
            changed_files=(),
            label_events=(),
            factory_md_trust_changed=False,
        )
    _qa_passes(run, "9001")
    run.poll(2)
    _claim_and_revise_evidence(run, "e1")
    run.poll(3)
    assert _outcome(run, "e1") == "queued-review-fix"
    assert _state(run) == ("fixing", 1)

    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_A, round_="2/3", body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_A, "APPROVE", round_="2/3"))
    return run


def _check_key_for(head: str, review_round: int, report_id: str) -> str:
    return f"review:{REPO.lower()}\x1f{TICKET}:{head}:r{review_round}:qa-{report_id}"


def test_same_head_evidence_revise_resumes_round_two_evidence_check_and_ships(
    tmp_path: Path,
) -> None:
    run = _same_head_round2_approve(tmp_path)
    run.poll(3)

    assert _evidence_checks(run) == [
        (_check_key_for(HEAD_A, 1, "9001"), "1/3", "done"),
        (_check_key_for(HEAD_A, 2, "9001"), "2/3", "queued"),
    ]
    assert _state(run) == ("review", 1)
    assert _outcome(run, "v2") is None
    assert run.actions.handoffs == []
    assert run.rows("SELECT * FROM ship_intents") == []

    reviews_before = run.rows("SELECT id FROM jobs WHERE action = 'review'")
    fixes_before = run.rows("SELECT id FROM jobs WHERE action = 'fix'")
    run.post("r2-dup", ready(HEAD_A, round_="2/3", body=scenarios("qa-1")), head=HEAD_A)
    run.post("v2-dup", verdict(HEAD_A, "APPROVE", round_="2/3"))
    run.poll(5)

    assert run.rows("SELECT id FROM jobs WHERE action = 'review'") == reviews_before
    assert run.rows("SELECT id FROM jobs WHERE action = 'fix'") == fixes_before
    assert run.actions.handoffs == []

    approve_evidence_check(run, "e2")
    run.post("e2-dup", evidence_verdict(HEAD_A, "2/3"))
    run.poll(3)

    assert _outcome(run, "e2") == "evidence-check-approved"
    assert _outcome(run, "v2") == "handed-off"
    assert _state(run) == ("handed-off", 1)
    assert run.actions.handoffs == [HEAD_A]
    assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v2", "completed")]
    assert run.rows("SELECT id FROM jobs WHERE action = 'review'") == reviews_before
    assert run.rows("SELECT id FROM jobs WHERE action = 'fix'") == fixes_before


def test_same_head_round_two_evidence_revise_reaches_actionable_stop_or_fix(
    tmp_path: Path,
) -> None:
    repeat = _same_head_round2_approve(tmp_path / "repeat")
    repeat.poll(2)
    _claim_and_revise_evidence(repeat, "e2")
    repeat.poll(3)

    assert _outcome(repeat, "e2") == "waiting-max-repeat"
    assert _state(repeat) == ("waiting-max", 2)
    assert _outcome(repeat, "v2") == "superseded-approve"
    assert repeat.rows("SELECT action, source_comment_id FROM jobs WHERE recipient = 'grok'") == [
        ("clarify", "e2")
    ]
    assert repeat.actions.handoffs == []

    fresh = _same_head_round2_approve(tmp_path / "fresh")
    fresh.poll(2)
    _claim_and_revise_evidence(
        fresh,
        "e2",
        body="1. [blocking] f-2. Rule: QA must prove logout. Missing screenshot.\n",
    )
    fresh.poll(3)

    assert _outcome(fresh, "e2") == "queued-review-fix"
    assert _state(fresh) == ("fixing", 2)
    assert _outcome(fresh, "v2") == "superseded-approve"
    fixes = fresh.rows(
        "SELECT source_comment_id, head, detail FROM jobs WHERE action = 'fix' ORDER BY rowid"
    )
    assert len(fixes) == 2
    assert fixes[1][:2] == ("e2", HEAD_A)
    assert json.loads(fixes[1][2])["round"] == "3/3"
    assert fresh.actions.handoffs == []


def test_queue_evidence_check_dedupes_within_round_and_allows_next_round(tmp_path: Path) -> None:
    run, approve = _waiting_approve(tmp_path)
    run.post("9001", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"))
    snapshot = run.thread.snapshot()

    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=1, report_id="9001"
    ) == (True, None)
    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=1, report_id="9001"
    ) == (False, None)
    job1 = run.queue.claim("codex")
    assert job1 is not None
    run.queue.finish(job1.id, owner="codex", handoff_comment_id="e1")
    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=1, report_id="9001"
    ) == (False, None)

    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=2, report_id="9001"
    ) == (True, None)
    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=2, report_id="9001"
    ) == (False, None)
    job2 = run.queue.claim("codex")
    assert job2 is not None
    run.queue.finish(job2.id, owner="codex", handoff_comment_id="e2")
    assert run.dispatcher._queue_evidence_check(
        snapshot, approve, head=HEAD_A, review_round=2, report_id="9001"
    ) == (False, None)

    assert _evidence_checks(run) == [
        (_check_key_for(HEAD_A, 1, "9001"), "1/3", "done"),
        (_check_key_for(HEAD_A, 2, "9001"), "2/3", "done"),
    ]


def test_changed_head_control_cannot_reuse_prior_qa_or_evidence_proof(tmp_path: Path) -> None:
    after_revise, _approve = _waiting_approve(tmp_path / "after-revise")
    _qa_passes(after_revise, "9001")
    after_revise.poll(2)
    _claim_and_revise_evidence(after_revise, "e1")
    after_revise.poll(3)

    after_revise.finish("claude", "r2")
    after_revise.post("r2", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
    after_revise.poll()
    after_revise.finish("codex", "v2")
    after_revise.post("v2", verdict(HEAD_B, "APPROVE", round_="2/3"))
    after_revise.poll(3)

    assert [row[0] for row in after_revise.qa_runs()] == [HEAD_A, HEAD_B]
    assert after_revise.qa_runs()[1][4] == "queued"
    assert _evidence_checks(after_revise) == [
        (_check_key_for(HEAD_A, 1, "9001"), "1/3", "done"),
    ]
    assert after_revise.actions.handoffs == []

    after_revise.post(
        "9002", qa_report(HEAD_B, "PASS", body="Evidence: https://evidence.example/run/9002\n")
    )
    after_revise.finish("qa", "9002")
    after_revise.poll(2)
    assert _evidence_checks(after_revise) == [
        (_check_key_for(HEAD_A, 1, "9001"), "1/3", "done"),
        (_check_key_for(HEAD_B, 2, "9002"), "2/3", "queued"),
    ]

    bad_job = after_revise.queue.claim("codex")
    assert bad_job is not None
    after_revise.post("e-stale", evidence_verdict(HEAD_A, "1/3"))
    after_revise.queue.finish(bad_job.id, owner="codex", handoff_comment_id="e-stale")
    after_revise.poll(2)
    assert _outcome(after_revise, "e-stale") == "rejected-evidence-check-job"
    assert after_revise.actions.handoffs == []
    assert after_revise.rows("SELECT * FROM ship_intents") == []

    after_approve, _approve2 = _waiting_approve(
        tmp_path / "after-approve", ship="handoff", finish_line="merge"
    )
    _qa_passes(after_approve, "9001")
    after_approve.poll(2)
    approve_evidence_check(after_approve, "e1")
    after_approve.poll()
    assert _state(after_approve) == ("merge-queue", 0)
    assert after_approve.rows(
        "SELECT comment_id, report_id FROM qa_evidence_approvals"
    ) == [("e1", "9001")]

    after_approve.post("r2", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
    after_approve.poll()
    after_approve.finish("codex", "v2")
    after_approve.post("v2", verdict(HEAD_B, "APPROVE", round_="2/3"))
    after_approve.poll(3)

    assert [row[0] for row in after_approve.qa_runs()] == [HEAD_A, HEAD_B]
    assert after_approve.qa_runs()[1][4] == "queued"
    assert after_approve.rows("SELECT comment_id FROM ship_intents WHERE comment_id = 'v2'") == []

    after_approve.post(
        "9002", qa_report(HEAD_B, "PASS", body="Evidence: https://evidence.example/run/9002\n")
    )
    after_approve.finish("qa", "9002")
    after_approve.poll(2)
    assert _evidence_checks(after_approve) == [
        (_check_key_for(HEAD_A, 1, "9001"), "1/3", "done"),
        (_check_key_for(HEAD_B, 2, "9002"), "2/3", "queued"),
    ]
    assert after_approve.rows("SELECT comment_id FROM ship_intents WHERE comment_id = 'v2'") == []

    approve_evidence_check(after_approve, "e2")
    after_approve.poll()
    assert _outcome(after_approve, "e2") == "evidence-check-approved"
    assert _state(after_approve) == ("merge-queue", 1)
    assert after_approve.rows("SELECT comment_id FROM ship_intents WHERE comment_id = 'v2'") == [
        ("v2",)
    ]


def test_same_head_round_two_preserves_hold_waiver_and_ci_gates(tmp_path: Path) -> None:
    held = _same_head_round2_approve(
        tmp_path / "hold",
        hold=HoldConfig(label="factory:hold", approver="maxharris1"),
        labels=("factory:hold",),
    )
    held.poll(2)
    assert _evidence_checks(held) == [
        (_check_key_for(HEAD_A, 1, "9001"), "1/3", "done"),
        (_check_key_for(HEAD_A, 2, "9001"), "2/3", "queued"),
    ]
    approve_evidence_check(held, "e2")
    held.poll(2)
    assert _state(held) == ("awaiting-ok", 1)
    assert _outcome(held, "v2") is None
    assert held.actions.handoffs == []
    assert held.rows("SELECT * FROM ship_intents") == []

    held.post("ok1", f"/ok {HEAD_A}", author="maxharris1")
    held.poll(2)
    assert _outcome(held, "v2") == "handed-off"
    assert _state(held) == ("handed-off", 1)
    assert held.actions.handoffs == [HEAD_A]
    assert held.rows("SELECT comment_id, status FROM ship_intents") == [("v2", "completed")]

    waive = _same_head_round2_approve(tmp_path / "waive")
    waive.poll(2)
    waive.post("w-open", f"/qa waive {HEAD_A}\nmanual check", author="maxharris1")
    waive.poll(2)
    assert _outcome(waive, "w-open") == "rejected-qa-waive-not-paused"
    assert waive.actions.handoffs == []

    waive.finish("codex", "q-ev")
    waive.post("q-ev", QUESTION)
    waive.poll(2)
    assert _state(waive) == ("waiting-max", 1)
    waive.post("w-paused", f"/qa waive {HEAD_A}\nmanual check", author="maxharris1")
    waive.poll(2)
    assert _outcome(waive, "w-paused") == "rejected-qa-waive-evidence-check"
    assert waive.rows("SELECT * FROM qa_waivers") == []

    waive.post("a-ev", ANSWER)
    waive.poll(2)
    assert [row[1:] for row in _evidence_checks(waive) if row[1] == "2/3"] == [
        ("2/3", "done"),
        ("2/3", "queued"),
    ]
    approve_evidence_check(waive, "e2")
    waive.poll()
    assert _outcome(waive, "v2") == "handed-off"
    assert waive.actions.handoffs == [HEAD_A]

    waived_other = Harness(tmp_path / "waived-other", replace(qa_config(), gate="block"))
    with waived_other.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason) "
            "VALUES (?, ?, ?, 'w-head-a', 'maxharris1', 900.0, 'old head')",
            (REPO.lower(), TICKET, HEAD_A),
        )
        connection.commit()
    waived_other.post("r1", ready(HEAD_B, body=scenarios("qa-1")), head=HEAD_B)
    waived_other.poll()
    waived_other.finish("codex", "v1")
    waived_other.post("v1", verdict(HEAD_B, "APPROVE"))
    waived_other.poll(3)
    assert [row[0] for row in waived_other.qa_runs()] == [HEAD_B]
    assert waived_other.qa_runs()[0][4] == "queued"
    assert waived_other.actions.handoffs == []

    ci_pending = _same_head_round2_approve(tmp_path / "ci-pending")
    ci_pending.thread.ci[HEAD_A] = CIResult("pending")
    ci_pending.poll(3)
    assert _evidence_checks(ci_pending) == [(_check_key_for(HEAD_A, 1, "9001"), "1/3", "done")]
    assert _outcome(ci_pending, "v2") is None
    assert ci_pending.actions.handoffs == []

    ci_pending.thread.ci[HEAD_A] = CIResult("success")
    ci_pending.poll(2)
    assert _evidence_checks(ci_pending) == [
        (_check_key_for(HEAD_A, 1, "9001"), "1/3", "done"),
        (_check_key_for(HEAD_A, 2, "9001"), "2/3", "queued"),
    ]
    ci_pending.thread.ci[HEAD_A] = CIResult("pending")
    approve_evidence_check(ci_pending, "e2")
    ci_pending.poll(2)
    assert _outcome(ci_pending, "e2") == "evidence-check-approved"
    assert _outcome(ci_pending, "v2") is None
    assert ci_pending.actions.handoffs == []

    ci_pending.thread.ci[HEAD_A] = CIResult("success")
    ci_pending.poll()
    assert _outcome(ci_pending, "v2") == "handed-off"
    assert ci_pending.actions.handoffs == [HEAD_A]
    assert ci_pending.rows("SELECT comment_id, status FROM ship_intents") == [("v2", "completed")]

    ci_red = _same_head_round2_approve(tmp_path / "ci-red")
    ci_red.thread.ci[HEAD_A] = CIResult("failure", failed=(FailedCheck("test", cause="code"),))
    ci_red.poll(2)
    assert _outcome(ci_red, "v2") == "approve-ci-red"
    assert _evidence_checks(ci_red) == [(_check_key_for(HEAD_A, 1, "9001"), "1/3", "done")]
    assert ci_red.actions.handoffs == []
    assert ci_red.rows("SELECT action, source_comment_id FROM jobs WHERE recipient = 'grok'") == [
        ("blocked", "v2")
    ]
