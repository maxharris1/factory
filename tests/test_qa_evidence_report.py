from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

import tests.regenerate_brief_snapshots as snapshots
from lib import job_detail
from lib.brief import render_brief
from lib.cli import _retry_refusal
from lib.device_pool import DevicePool
from lib.dispatch import helpers as dispatch_helpers
from lib.dispatch.constants import STOPPED_POLL_SECONDS
from lib.dispatch.retry import _stopped_harness_job
from lib.dispatch.types import CIResult, Comment
from lib.dispatcher import ShipError
from lib.factory_md import QaLane, parse_factory_context
from lib.handoff import parse_comment
from lib.max_actions import ticket_wait
from lib.queue import SLOTS_TABLE, JobRequest
from tests.merge_queue_support import Board, sha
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
from tests.test_ci_fresh import AFTER, BEFORE
from tests.test_ci_fresh_run import RUN, FreshRunBoard, actions_row, gated
from tests.test_dispatcher import RETRY as BOARD_RETRY
from tests.test_qa_hold_wake import EVIDENCED, approve as approve_held, held
from tests.test_ready_ci_gate import on_base
from tests.test_remote_start import config_of, machines_file
from tests.test_review_before_ci import board_with

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

EVIDENCE_REVISE_BODY = "1. [blocking] f-1. Rule: QA must prove the happy path. Missing screenshot.\n"
RETRY_COMMENT = "<!-- orch:v1 kind=retry from=grok-bot role=orchestrator -->\nMax: try once more.\n"
REBASE_COMMENT = "<!-- orch:v1 kind=rebase from=grok-bot role=orchestrator -->\nRebase onto the base.\n"


def _slow_poll(run: Harness, cycles: int = 3) -> None:
    for _ in range(cycles):
        run.now[0] += STOPPED_POLL_SECONDS + 1
        run.poll()


def _approved_on_red_start_before_ci(tmp_path: Path) -> Harness:
    run = Harness(tmp_path, qa_config(gate="report"))
    run.thread.base = replace(
        run.thread.base, factory=replace(run.thread.base.factory, start_before_ci=True)
    )
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.thread.ci[HEAD_A] = CIResult("failure")
    approve = run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll(2)
    run.dispatcher.qa.enqueue(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, trigger="approve"
    )
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("fixing",)]
    return run


def _fail_fix_twice(run: Harness) -> None:
    for _ in range(2):
        job = run.queue.claim("claude")
        assert job is not None and job.request.action == "fix"
        run.queue.finish(job.id, owner="claude", handoff_comment_id=None)
        run.poll(2)
    assert run.rows("SELECT workflow_state, stuck, stuck_reason FROM ticket_state") == [
        ("fixing", 1, "job-failed-2")
    ]


def _outcome(run: Harness, comment_id: str) -> str | None:
    found = run.rows("SELECT outcome FROM handled_comments WHERE comment_id = ?", comment_id)
    return str(found[0][0]) if found else None


def _evidence_check_jobs(run: Harness) -> list[tuple[str, str, dict]]:
    with run.queue.connect() as connection:
        rows = connection.execute(
            "SELECT id, state, detail FROM jobs WHERE action = 'review' ORDER BY rowid"
        ).fetchall()
        found = []
        for row in rows:
            data = json.loads(job_detail.load_row(connection, row["id"], row["detail"]) or "{}")
            if data.get("source") == "qa-evidence":
                found.append((str(row["id"]), str(row["state"]), data))
        return found


def _approved_report_run(
    tmp_path: Path,
    *,
    qa=None,
    ship: str = "handoff",
    approved: str = HEAD_A,
) -> Harness:
    run = Harness(tmp_path, qa_config(gate="report") if qa is None else qa, ship=ship)
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(approved, "APPROVE"))
    run.poll()
    return run


def _pass_after_manual_qa(run: Harness, approve: Comment, head: str = HEAD_A) -> None:
    run.poll()
    run.dispatcher.qa.enqueue(
        run.thread.snapshot(), approve, head=head, review_round=1, trigger="approve"
    )
    _pass_and_queue_check(run, "q1", head)


def _pass_and_queue_check(run: Harness, report_id: str = "q1", head: str = HEAD_A) -> None:
    run.post(
        report_id,
        qa_report(head, "PASS", body=f"Evidence: https://evidence.example/run/{report_id}\n"),
    )
    run.finish("qa", report_id)
    run.poll(12)


def _queue_report_check(run: Harness, approve: Comment, report_id: str = "q1") -> None:
    run.post(
        report_id,
        qa_report(HEAD_A, "PASS", body=f"Evidence: https://evidence.example/run/{report_id}\n"),
    )
    run.finish("qa", report_id)
    run.poll(3)
    assert _evidence_check_jobs(run) == []
    queued, _answered = run.dispatcher._queue_evidence_check(
        run.thread.snapshot(), approve, head=HEAD_A, review_round=1, report_id=report_id
    )
    assert queued


class TestAc1:
    def test_pass_after_approve_queues_one_evidence_check(self, tmp_path: Path) -> None:
        run = _approved_report_run(tmp_path)
        assert run.actions.handoffs == [HEAD_A]

        _pass_and_queue_check(run, "q1")

        checks = _evidence_check_jobs(run)
        assert len(checks) == 1
        assert checks[0][1] == "queued"
        assert checks[0][2]["evidence"]["qa"]["report_id"] == "q1"

        with run.queue.connect() as connection:
            connection.execute("DELETE FROM handled_comments WHERE comment_id = 'q1'")
            connection.commit()
        run.poll(12)

        assert len(_evidence_check_jobs(run)) == 1

    @pytest.mark.parametrize("approved", [HEAD_A, HEAD_A[:12]], ids=["full", "short"])
    def test_short_and_full_approve_each_queue_one_check(
        self, tmp_path: Path, approved: str
    ) -> None:
        run = _approved_report_run(tmp_path, approved=approved)
        assert _outcome(run, "v1") == "handed-off"
        assert run.actions.handoffs == [HEAD_A]

        _pass_and_queue_check(run, "q1")
        _slow_poll(run)

        [(job_id, state, data)] = _evidence_check_jobs(run)
        assert state == "queued"
        assert data["evidence"]["qa"]["report_id"] == "q1"
        assert run.rows("SELECT head, source_comment_id FROM jobs WHERE id = ?", job_id) == [
            (HEAD_A, "v1")
        ]
        assert run.actions.handoffs == [HEAD_A]

    @pytest.mark.parametrize("approved", [HEAD_A, HEAD_A[:12]], ids=["full", "short"])
    def test_stale_approve_after_gate_switch_queues_no_check(
        self, tmp_path: Path, approved: str
    ) -> None:
        run = Harness(tmp_path, qa_config(gate="block"))
        run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        run.poll()
        run.thread.base = replace(
            run.thread.base,
            factory=replace(run.thread.base.factory, qa=qa_config(gate="report")),
        )
        run.finish("codex", "v1")
        run.post("v1", verdict(approved, "APPROVE", "2/3"))
        run.poll()
        assert _outcome(run, "v1") == "stale-approve"

        _pass_and_queue_check(run, "q1")

        assert _evidence_check_jobs(run) == []
        assert run.actions.handoffs == []

    @pytest.mark.parametrize("late", [HEAD_A, HEAD_A[:12]], ids=["full", "short"])
    def test_ignored_late_approve_leaves_check_on_accepted_approve(
        self, tmp_path: Path, late: str
    ) -> None:
        run = _approved_report_run(tmp_path)
        run.post("late", verdict(late, "APPROVE", "2/3"))

        _pass_and_queue_check(run, "q1")

        assert _outcome(run, "late") == "after-handoff"

        [(job_id, _state, data)] = _evidence_check_jobs(run)
        assert run.rows("SELECT source_comment_id FROM jobs WHERE id = ?", job_id) == [("v1",)]
        assert data["round"] == "1/3"
        assert run.actions.handoffs == [HEAD_A]

    @pytest.mark.parametrize("late", [HEAD_A, HEAD_A[:12]], ids=["full", "short"])
    def test_approve_on_stuck_ticket_queues_no_check(self, tmp_path: Path, late: str) -> None:
        run = Harness(tmp_path, qa_config(gate="block"))
        run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        run.poll()
        for _ in range(2):
            run.finish("codex", None)
            run.poll(3)
        assert run.rows("SELECT stuck, stuck_reason FROM ticket_state") == [(1, "job-failed-2")]
        run.thread.base = replace(
            run.thread.base,
            factory=replace(run.thread.base.factory, qa=qa_config(gate="report")),
        )
        run.post("late", verdict(late, "APPROVE", "2/3"))
        run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
        run.finish("qa", "q1")
        _slow_poll(run, 5)

        assert _outcome(run, "late") == "ticket-stuck"
        assert _evidence_check_jobs(run) == []
        assert run.actions.handoffs == []

    @pytest.mark.parametrize("late", [HEAD_A, HEAD_A[:12]], ids=["full", "short"])
    def test_approve_on_stuck_ticket_leaves_check_on_accepted_approve(
        self, tmp_path: Path, late: str
    ) -> None:
        run = _approved_on_red_start_before_ci(tmp_path)
        _fail_fix_twice(run)
        run.post("late", verdict(late, "APPROVE", "2/3"))
        run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
        run.finish("qa", "q1")
        _slow_poll(run, 5)

        assert _outcome(run, "late") == "ticket-stuck"
        [(job_id, _state, data)] = _evidence_check_jobs(run)
        assert run.rows("SELECT source_comment_id FROM jobs WHERE id = ?", job_id) == [("v1",)]
        assert data["round"] == "1/3"

    @pytest.mark.parametrize("case", ["restored-head", "late-approve", "carried-late"])
    def test_round_change_does_not_requeue_approved_report_check(
        self, tmp_path: Path, case: str
    ) -> None:
        run = _approved_report_run(tmp_path / case)
        if case == "carried-late":
            with run.queue.connect() as connection:
                [(job_id, detail)] = connection.execute(
                    "SELECT id, detail FROM jobs WHERE action = 'review' AND handoff_comment_id = 'v1'"
                ).fetchall()
                data = json.loads(job_detail.load_row(connection, job_id, detail) or "{}")
                data["evidence"]["qa"] = {
                    "report_id": "q1",
                    "result": "PASS",
                    "report_url": None,
                    "evidence_url": None,
                }
                slim, spill = job_detail.split(json.dumps(data))
                if spill is not None:
                    job_detail.write(job_detail.root(connection), job_id, spill)
                connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (slim, job_id))
                connection.commit()
            _pass_and_queue_check(run, "q1")
            assert _evidence_check_jobs(run) == []
            run.post("v2", verdict(HEAD_A, "APPROVE", round_="2/3"))
            run.poll(12)
            assert _outcome(run, "v2") == "after-handoff"
            assert run.queue.claim("codex") is None
            assert _evidence_check_jobs(run) == []
            return

        _pass_and_queue_check(run, "q1")
        approve_evidence_check(run, "e1")
        run.poll(12)
        assert [state for _id, state, _data in _evidence_check_jobs(run)] == ["done"]

        if case == "restored-head":
            run.thread.ci[HEAD_B] = CIResult("success")
            run.post("r2", ready(HEAD_B, round_="2/3", body=scenarios("qa-1")), head=HEAD_B)
            _slow_poll(run, 1)
            run.finish("codex", "v2")
            run.post(
                "v2",
                verdict(HEAD_B, "REVISE", round_="2/3") + "- [blocking] f-1 revert change\n",
            )
            run.poll(3)
            run.finish("claude", "r3")
            run.post("r3", ready(HEAD_A, round_="3/3", body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v3")
            run.post("v3", verdict(HEAD_A, "APPROVE", round_="3/3"))
            run.poll(12)
        else:
            run.post("v2", verdict(HEAD_A, "APPROVE", round_="2/3"))
            run.poll(12)
            assert _outcome(run, "v2") == "after-handoff"

        assert run.queue.claim("codex") is None
        assert len(_evidence_check_jobs(run)) == 1

    @pytest.mark.parametrize("ship", ["handoff", "merge"])
    @pytest.mark.parametrize("check_verdict", ["queued", "REVISE", "BLOCKED"])
    def test_report_check_never_holds_ship(
        self, tmp_path: Path, ship: str, check_verdict: str
    ) -> None:
        with_pass = Harness(tmp_path / "with-pass", qa_config(gate="report"), ship=ship)
        without_pass = Harness(tmp_path / "without-pass", qa_config(gate="report"), ship=ship)
        for run in (with_pass, without_pass):
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            run.thread.ci[HEAD_A] = CIResult("pending")
            approve = run.post("v1", verdict(HEAD_A, "APPROVE"))
            run.poll()
            assert run.actions.handoffs == [] and run.actions.merges == []
            if run is with_pass:
                run.dispatcher.qa.enqueue(
                    run.thread.snapshot(), approve, head=HEAD_A, review_round=1, trigger="approve"
                )
                _queue_report_check(run, approve)
                checks = _evidence_check_jobs(run)
                assert len(checks) == 1 and checks[0][1] == "queued"
                assert run.actions.handoffs == [] and run.actions.merges == []

        if check_verdict != "queued":
            job = with_pass.queue.claim("codex")
            assert job is not None
            body = EVIDENCE_REVISE_BODY if check_verdict == "REVISE" else "Evidence link unreachable.\n"
            with_pass.post(
                "e1",
                evidence_verdict(HEAD_A, "1/3", verdict_=check_verdict, body=body),
            )
            with_pass.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
            with_pass.poll(12)

        def shipped(target: Harness) -> list:
            return target.actions.handoffs if ship == "handoff" else target.actions.merges
        expected_shipped = [HEAD_A] if ship == "handoff" else [(True, HEAD_A)]
        polls = {}
        for name, run in (("with-pass", with_pass), ("without-pass", without_pass)):
            run.thread.ci[HEAD_A] = CIResult("success")
            count = 0
            while not shipped(run) and count < 12:
                run.poll()
                count += 1
            polls[name] = count

        assert polls["with-pass"] == polls["without-pass"] == 1
        assert shipped(with_pass) == expected_shipped
        assert shipped(without_pass) == expected_shipped
        expected_state = "handed-off" if ship == "handoff" else "merged"
        assert with_pass.rows("SELECT workflow_state FROM ticket_state") == [(expected_state,)]
        assert _outcome(with_pass, "v1") == expected_state
        if check_verdict == "queued":
            if ship == "handoff":
                assert [(state, data["evidence"]["qa"]["report_id"]) for _id, state, data in _evidence_check_jobs(with_pass)] == [
                    ("queued", "q1")
                ]
                job = with_pass.queue.claim("codex")
                assert job is not None
                with_pass.post(
                    "e1",
                    evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
                )
                with_pass.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
                with_pass.poll(12)
                assert _outcome(with_pass, "e1") == "evidence-check-revise-reported"
            else:
                assert [(state, data["evidence"]["qa"]["report_id"]) for _id, state, data in _evidence_check_jobs(with_pass)] == [
                    ("cancelled", "q1")
                ]
        else:
            assert _outcome(with_pass, "e1") == (
                "evidence-check-revise-reported" if check_verdict == "REVISE" else "evidence-check-blocked"
            )
        latest = with_pass.dispatcher._latest_review_verdict(with_pass.thread.snapshot())
        assert latest is not None and latest[0].id == "v1"
        assert with_pass.rows("SELECT comment_id, status FROM ship_intents") == [("v1", "completed")]
        assert with_pass.rows("SELECT comment_id FROM verdict_heads WHERE comment_id = 'e1'") == []
        assert with_pass.rows("SELECT id FROM jobs WHERE action = 'blocked'") == []

    def test_report_check_blocked_guards(self, tmp_path: Path) -> None:
        guards = _approved_report_run(tmp_path / "guards")
        _pass_and_queue_check(guards, "q1")
        guards.post(
            "e-unreg",
            evidence_verdict(HEAD_A, "1/3", verdict_="BLOCKED", body="Blocked.\n"),
        )
        guards.post(
            "e-untrusted",
            evidence_verdict(HEAD_A, "1/3", verdict_="BLOCKED", body="Blocked.\n"),
            author="stranger",
        )
        guards.poll(12)
        assert _outcome(guards, "e-unreg") == "rejected-unregistered-verdict"
        assert _outcome(guards, "e-untrusted") == "rejected-blocked-author"

        mismatch_job = guards.queue.claim("codex")
        assert mismatch_job is not None
        guards.post(
            "e-wrong-round",
            evidence_verdict(HEAD_A, "2/3", verdict_="BLOCKED", body="Blocked.\n"),
        )
        guards.queue.finish(mismatch_job.id, owner="codex", handoff_comment_id="e-wrong-round")
        guards.poll(12)
        assert _outcome(guards, "e-wrong-round") == "rejected-evidence-check-job"

        stale_run = _approved_report_run(tmp_path / "stale")
        _pass_and_queue_check(stale_run, "q1")
        stale_job = stale_run.queue.claim("codex")
        assert stale_job is not None
        stale_run.post(
            "e-stale",
            evidence_verdict(HEAD_A, "1/3", verdict_="BLOCKED", body="Blocked.\n"),
        )
        stale_run.queue.finish(stale_job.id, owner="codex", handoff_comment_id="e-stale")
        stale_run.thread.head = HEAD_B
        stale_run.poll(12)
        assert _outcome(stale_run, "e-stale") == "stale-blocked"
        assert guards.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]
        assert stale_run.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]
        assert guards.rows("SELECT id FROM jobs WHERE action = 'blocked'") == []
        assert stale_run.rows("SELECT id FROM jobs WHERE action = 'blocked'") == []

    def test_report_check_questions_and_failures_never_hold_ship(self, tmp_path: Path) -> None:
        question_body = (
            "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n"
            "## Questions\n1. Does the evidence cover the empty state?\n"
        )
        q_run = Harness(tmp_path / "questions", qa_config(gate="report"))
        q_run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        q_run.poll()
        q_run.finish("codex", "v1")
        q_run.thread.ci[HEAD_A] = CIResult("pending")
        approve = q_run.post("v1", verdict(HEAD_A, "APPROVE"))
        q_run.poll()
        q_run.dispatcher.qa.enqueue(
            q_run.thread.snapshot(), approve, head=HEAD_A, review_round=1, trigger="approve"
        )
        _queue_report_check(q_run, approve)
        check = q_run.queue.claim("codex")
        assert check is not None
        q_run.post("eq1", question_body)
        q_run.poll(3)
        assert _outcome(q_run, "eq1") == "evidence-check-questions-ignored"
        assert q_run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
        q_run.queue.finish(check.id, owner="codex", handoff_comment_id="eq1")
        q_run.thread.ci[HEAD_A] = CIResult("success")
        q_run.poll(3)
        assert q_run.actions.handoffs == [HEAD_A]
        assert q_run.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]

        fail_run = Harness(tmp_path / "failed-twice", qa_config(gate="report"))
        fail_run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        fail_run.poll()
        fail_run.finish("codex", "v1")
        fail_run.thread.ci[HEAD_A] = CIResult("pending")
        approve = fail_run.post("v1", verdict(HEAD_A, "APPROVE"))
        fail_run.poll()
        fail_run.dispatcher.qa.enqueue(
            fail_run.thread.snapshot(), approve, head=HEAD_A, review_round=1, trigger="approve"
        )
        _queue_report_check(fail_run, approve)
        for _ in range(2):
            fail_run.finish("codex", None)
            fail_run.poll(3)
        fail_run.poll(3)
        assert fail_run.rows("SELECT stuck FROM ticket_state") == [(0,)]
        assert fail_run.rows("SELECT id FROM jobs WHERE action = 'stuck'") == []
        assert [(state, data["source"]) for _id, state, data in _evidence_check_jobs(fail_run)] == [
            ("failed", "qa-evidence"),
            ("failed", "qa-evidence"),
        ]
        assert fail_run.queue.claim("codex") is None
        fail_run.thread.ci[HEAD_A] = CIResult("success")
        fail_run.poll(3)
        assert fail_run.actions.handoffs == [HEAD_A]
        assert fail_run.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]
        assert len(_evidence_check_jobs(fail_run)) == 2

    def test_failed_twice_and_lagging_report_checks_are_not_queued_again(
        self, tmp_path: Path
    ) -> None:
        run = _approved_report_run(tmp_path / "handed-off")
        assert run.actions.handoffs == [HEAD_A]
        _pass_and_queue_check(run, "q1")
        assert [state for _id, state, _data in _evidence_check_jobs(run)] == ["queued"]
        for _cycle in range(3):
            for _attempt in range(2):
                job = run.queue.claim("codex")
                if job is None:
                    break
                run.queue.finish(job.id, owner="codex", handoff_comment_id=None)
                run.poll(12)
            run.poll(12)
        assert run.rows("SELECT workflow_state, stuck FROM ticket_state") == [("handed-off", 0)]
        assert [state for _id, state, _data in _evidence_check_jobs(run)] == ["failed", "failed"]

        handled_run = _approved_report_run(tmp_path / "handled-failure")
        _pass_and_queue_check(handled_run, "q1")
        job = handled_run.queue.claim("codex")
        assert job is not None
        handled_run.queue.finish(job.id, owner="codex", handoff_comment_id=None)
        handled_run.queue.mark_failure_handled(job.id)
        handled_run.poll(12)
        assert [state for _id, state, _data in _evidence_check_jobs(handled_run)] == ["failed"]

    @pytest.mark.parametrize("check_state", ["queued", "running"])
    def test_stale_green_in_merge_queue_gets_fresh_run_with_report_check(
        self, tmp_path: Path, check_state: str
    ) -> None:
        board = FreshRunBoard(tmp_path)
        board.factory = replace(board.factory, ship="merge", qa=qa_config(gate="report"))
        pr = board.open("42", sha(1))
        pr.mergeable, pr.mergeable_state = None, None
        board.go(pr, "go-42")
        board.poll()
        board.finish("claude")
        board.ready(pr, pr.head, body=scenarios("qa-1"))
        board.poll()
        board.finish("codex")
        board.approve(pr)
        board.poll()
        assert board.state("42")["workflow_state"] == "merge-queue"

        def checks() -> list[str]:
            return [
                str(r["state"])
                for r in board.jobs("review")
                if json.loads(r["detail"] or "{}").get("source") == "qa-evidence"
            ]

        qa = board.claim("qa")
        assert qa is not None
        board.post(
            pr,
            "q1",
            qa_report(sha(1), "PASS", body="Evidence: https://evidence.example/run/q1\n"),
            "grok-login",
        )
        board.queue.finish(qa.id, owner="qa", handoff_comment_id="q1")
        board.poll()
        assert checks() == ["queued"]
        if check_state == "running":
            assert board.claim("codex") is not None
            assert checks() == ["running"]

        pr.mergeable, pr.mergeable_state = True, "clean"
        board.raw[sha(1)] = gated(actions_row("ci-ok", BEFORE))
        for _ in range(10):
            board.poll()
        assert board.full_reruns == [[RUN]], (board.full_reruns, checks())
        board.raw[sha(1)] = gated(actions_row("ci-ok", AFTER))
        board.poll()
        assert board.actions.merges == [(True, sha(1))]

    @pytest.mark.parametrize("check_state", ["queued", "running", "cancelled-slot"])
    def test_max_can_hand_off_held_ticket_while_report_check_is_active(
        self, tmp_path: Path, check_state: str
    ) -> None:
        run = held(tmp_path, qa_config(gate="report"))
        run.thread.base = replace(
            run.thread.base, factory=replace(run.thread.base.factory, ship="handoff")
        )
        approve_held(run, scenarios("qa-1"))
        run.poll()
        approve = next(comment for comment in run.thread.comments if comment.id == "v1")
        _queue_report_check(run, approve)
        assert [state for _id, state, _data in _evidence_check_jobs(run)] == ["queued"]
        assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
        if check_state in ("running", "cancelled-slot"):
            claimed = run.queue.claim("codex")
            assert claimed is not None
            if check_state == "cancelled-slot":
                with run.queue.connect() as connection:
                    connection.execute(
                        f"""
                        CREATE TABLE IF NOT EXISTS {SLOTS_TABLE} (
                            job_id TEXT PRIMARY KEY,
                            device TEXT NOT NULL,
                            harness TEXT NOT NULL,
                            placed_at REAL NOT NULL
                        )
                        """
                    )
                    connection.execute(
                        f"INSERT INTO {SLOTS_TABLE} (job_id, device, harness, placed_at) VALUES (?, 'pc', 'codex', 1.0)",
                        (claimed.id,),
                    )
                    connection.execute(
                        "UPDATE jobs SET state = 'cancelled' WHERE id = ?",
                        (claimed.id,),
                    )
                    connection.commit()
        with run.queue.connect() as connection:
            wait = ticket_wait(connection, REPO, TICKET)
        assert wait is not None and "hand-off" in wait.actions
        run.post(
            "h1",
            "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator state=handed-off -->\n"
            "I'll QA it myself.\n",
        )
        run.poll(3)
        assert _outcome(run, "h1") == "handed-off"
        assert run.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]

    def test_reconcile_handoff_and_open_job_guards_skip_report_check(
        self, tmp_path: Path
    ) -> None:
        run = _approved_report_run(tmp_path / "report")
        _pass_and_queue_check(run, "q1")
        snapshot = run.thread.snapshot()
        assert run.dispatcher._open_job_at(snapshot, HEAD_A) is False
        assert run.dispatcher._ci_failure_carried(snapshot, HEAD_A) is False

        with run.queue.connect() as connection:
            connection.execute(
                "UPDATE ticket_state SET workflow_state = 'building' WHERE repo = ? AND ticket_id = ?",
                (REPO.lower(), TICKET),
            )
            connection.commit()
        run.thread.base = replace(run.thread.base, draft=False)
        assert run.dispatcher.ship.reconcile_handoff(
            run.thread.snapshot(), reading_comment_id="v1"
        ) is True
        assert run.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]

        block = Harness(tmp_path / "block", qa_config(gate="block"))
        block.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        block.poll()
        block.finish("codex", "v1")
        block.post("v1", verdict(HEAD_A, "APPROVE"))
        block.post("q1", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/q1\n"))
        block.finish("qa", "q1")
        block.poll(12)
        assert block.dispatcher._open_job_at(block.thread.snapshot(), HEAD_A) is True

    def test_report_check_revise_does_not_block_ready_or_count_as_round(self, tmp_path: Path) -> None:
        run = Harness(tmp_path, qa_config(gate="report"))
        ready_comment = run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        run.poll()
        run.finish("codex", "v1")
        run.thread.ci[HEAD_A] = CIResult("pending")
        approve = run.post("v1", verdict(HEAD_A, "APPROVE"))
        run.poll()
        run.dispatcher.qa.enqueue(
            run.thread.snapshot(), approve, head=HEAD_A, review_round=1, trigger="approve"
        )
        _queue_report_check(run, approve)
        later_ready = run.post("r2", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        check = run.queue.claim("codex")
        assert check is not None
        run.post(
            "e1",
            evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
        )
        run.queue.finish(check.id, owner="codex", handoff_comment_id="e1")
        snapshot = run.thread.snapshot()
        assert run.dispatcher._pending_evidence_revise(snapshot, ready_comment, HEAD_A, 0) is False
        assert run.dispatcher._verdict_after(snapshot, later_ready, HEAD_A, 0) == set()

    @pytest.mark.parametrize(
        "case",
        [
            "approving-carried",
            "shootout-pass",
            "fail",
            "untrusted-approve",
            "no-approve",
            "merged-ticket",
            "merged-state",
            "closed-pr",
            "no-pr",
            "gate-block",
            "unrelated-short-approve",
            "stale-short-approve",
            "ambiguous-short-approve",
            "edited-short-approve",
            "untrusted-short-approve",
            "evidence-check-short-approve",
        ],
    )
    def test_no_check_when(self, tmp_path: Path, case: str) -> None:
        if case == "approving-carried":
            run = _approved_report_run(tmp_path)
            with run.queue.connect() as connection:
                [(job_id, detail)] = connection.execute(
                    "SELECT id, detail FROM jobs WHERE action = 'review' AND handoff_comment_id = 'v1'"
                ).fetchall()
                data = json.loads(job_detail.load_row(connection, job_id, detail) or "{}")
                data["evidence"]["qa"] = {
                    "report_id": "q1",
                    "result": "PASS",
                    "report_url": None,
                    "evidence_url": None,
                }
                slim, spill = job_detail.split(json.dumps(data))
                if spill is not None:
                    job_detail.write(job_detail.root(connection), job_id, spill)
                connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (slim, job_id))
                connection.commit()
            _pass_and_queue_check(run, "q1")
        elif case == "shootout-pass":
            run = _approved_report_run(tmp_path, qa=qa_config(gate="report", shootout=True))
            run.post(
                "q1",
                qa_report(
                    HEAD_A,
                    "PASS",
                    arm="shootout",
                    runner="cursor-cloud",
                    body="Evidence: https://evidence.example/run/q1\n",
                ),
            )
            run.poll(12)
            assert run.rows("SELECT arm, state, result FROM qa_runs WHERE arm = 'shootout'") == [
                ("shootout", "reported", "PASS")
            ]
        elif case == "fail":
            run = _approved_report_run(tmp_path)
            run.post(
                "q1",
                qa_report(
                    HEAD_A,
                    "FAIL",
                    cause="product",
                    body="- [blocking] f-1 broken\nEvidence: https://evidence.example/run/q1\n",
                ),
            )
            run.finish("qa", "q1")
            run.poll(12)
        elif case in ("untrusted-approve", "untrusted-short-approve"):
            approved = HEAD_A if case == "untrusted-approve" else HEAD_A[:12]
            run = Harness(tmp_path, qa_config(gate="report"))
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            untrusted = run.post("v1", verdict(approved, "APPROVE"), author="stranger")
            run.poll()
            run.dispatcher.qa.enqueue(
                run.thread.snapshot(), untrusted, head=HEAD_A, review_round=1, trigger="approve"
            )
            _pass_and_queue_check(run, "q1")
        elif case == "unrelated-short-approve":
            run = Harness(tmp_path, qa_config(gate="report"))
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            approve = run.post("v1", verdict(HEAD_B[:12], "APPROVE"))
            _pass_after_manual_qa(run, approve)
        elif case == "stale-short-approve":
            run = _approved_report_run(tmp_path, approved=HEAD_A[:12])
            approve = next(comment for comment in run.thread.comments if comment.id == "v1")
            run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1")), head=HEAD_B)
            _pass_after_manual_qa(run, approve, HEAD_B)
        elif case == "ambiguous-short-approve":
            twin = HEAD_A[:12] + "b" * 28
            run = Harness(tmp_path, qa_config(gate="report"))
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            run.post("v1", verdict(HEAD_A, "REVISE"))
            run.post("r2", ready(twin, "2/3", body=scenarios("qa-1")), head=twin)
            run.poll()
            run.finish("codex", "v2")
            assert sorted(run.rows("SELECT DISTINCT head FROM jobs WHERE action = 'review'")) == [
                (HEAD_A,),
                (twin,),
            ]
            approve = run.post("v2", verdict(HEAD_A[:12], "APPROVE", "2/3"))
            _pass_after_manual_qa(run, approve, twin)
        elif case == "edited-short-approve":
            run = Harness(tmp_path, qa_config(gate="report"))
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            approve = run.thread.post(
                "v1", verdict(HEAD_A[:12], "APPROVE"), at=run.now[0], edited_at=run.now[0]
            )
            _pass_after_manual_qa(run, approve)
        elif case == "evidence-check-short-approve":
            run = Harness(tmp_path, qa_config(gate="report"))
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            approve = run.post("v1", evidence_verdict(HEAD_A[:12]))
            _pass_after_manual_qa(run, approve)
        elif case == "no-approve":
            run = Harness(tmp_path, qa_config(gate="report"))
            ready_comment = run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.dispatcher.qa.enqueue(
                run.thread.snapshot(), ready_comment, head=HEAD_A, review_round=1, trigger="approve"
            )
            _pass_and_queue_check(run, "q1")
        elif case == "merged-ticket":
            run = _approved_report_run(tmp_path)
            run.thread.base = replace(run.thread.base, merged=True)
            _pass_and_queue_check(run, "q1")
            run.dispatcher.qa.follow(run.thread.snapshot())
        elif case == "merged-state":
            run = _approved_report_run(tmp_path, ship="merge")
            assert run.rows("SELECT workflow_state FROM ticket_state") == [("merged",)]
            _pass_and_queue_check(run, "q1")
            run.dispatcher.qa.follow(run.thread.snapshot())
        elif case == "closed-pr":
            run = _approved_report_run(tmp_path)
            report = run.post(
                "q1",
                qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/q1\n"),
            )
            run.finish("qa", "q1")
            assert run.dispatcher.qa.record(
                run.thread.snapshot(), report, parse_comment(report.body).as_dict()
            ) == "qa-reported"
            run.thread.base = replace(run.thread.base, closed=True)
            run.poll(12)
            run.dispatcher.qa.follow(run.thread.snapshot())
        elif case == "no-pr":
            run = _approved_report_run(tmp_path)
            run.thread.base = replace(run.thread.base, pr_number=None)
            _pass_and_queue_check(run, "q1")
            run.dispatcher.qa.follow(run.thread.snapshot())
        elif case == "gate-block":
            run = Harness(tmp_path, qa_config(gate="block"))
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            run.post("v1", verdict(HEAD_A, "APPROVE"))
            report = run.post("q1", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/q1\n"))
            assert run.dispatcher.qa.record(
                run.thread.snapshot(), report, parse_comment(report.body).as_dict()
            ) == "qa-reported"
            run.dispatcher.qa.follow(run.thread.snapshot())

        if case not in ("shootout-pass", "fail"):
            assert run.rows(
                "SELECT arm, state, result FROM qa_runs WHERE arm = 'primary' AND state = 'reported' AND result = 'PASS'"
            ) == [("primary", "reported", "PASS")]
        assert _evidence_check_jobs(run) == []

    def test_retry_after_merge_failed_ignores_twice_failed_report_check_and_merges(
        self, tmp_path: Path
    ) -> None:
        board = Board(tmp_path)
        board.factory = replace(board.factory, ship="merge", qa=qa_config(gate="report"))
        pr = board.open("42", sha(1))
        pr.mergeable, pr.mergeable_state = None, None
        board.go(pr, "go-42")
        board.poll()
        board.finish("claude")
        board.ready(pr, pr.head, body=scenarios("qa-1"))
        board.poll()
        board.finish("codex")
        board.approve(pr)
        board.poll()
        assert board.state("42")["workflow_state"] == "merge-queue"

        qa = board.claim("qa")
        assert qa is not None
        board.post(pr, "q1", qa_report(sha(1), "PASS", body=EVIDENCED), "grok-login")
        board.queue.finish(qa.id, owner="qa", handoff_comment_id="q1")
        board.poll()
        for _ in range(2):
            board.fail("codex")
            for _ in range(3):
                board.poll()

        pr.mergeable, pr.mergeable_state = True, "clean"
        board.actions.merge_error = ShipError("merge refused: 422")
        board.poll()
        assert (board.state("42")["stuck"], board.state("42")["stuck_reason"]) == (
            1,
            "merge-failed",
        )

        board.actions.merge_error = None
        board.post(
            pr,
            "retry-1",
            BOARD_RETRY.format(reason="Max: branch protection fixed.\n"),
            "grok-login",
        )
        for _ in range(6):
            board.now[0] += STOPPED_POLL_SECONDS + 1
            board.poll()

        with board.queue.connect() as connection:
            retries = [
                tuple(r)
                for r in connection.execute("SELECT resumed_action, outcome FROM ticket_retries")
            ]
            checks = [
                (r["state"], r["attempt"])
                for r in connection.execute(
                    "SELECT state, attempt, detail FROM jobs WHERE action = 'review' ORDER BY rowid"
                )
                if json.loads(r["detail"] or "{}").get("source") == "qa-evidence"
            ]
        assert retries == [(None, "retried-no-job")]
        assert len(checks) == 2
        assert board.state("42")["workflow_state"] == "merged"
        assert board.actions.merges == [(True, sha(1))]

    @pytest.mark.parametrize("check_state", ["queued", "running"])
    def test_retry_replays_stuck_fix_and_cli_preflight_allows_it_with_active_report_check(
        self, tmp_path: Path, check_state: str
    ) -> None:
        run = _approved_on_red_start_before_ci(tmp_path)
        _fail_fix_twice(run)
        run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
        run.finish("qa", "q1")
        _slow_poll(run)
        assert [state for _id, state, _data in _evidence_check_jobs(run)] == ["queued"]
        if check_state == "running":
            claimed = run.queue.claim("codex")
            assert claimed is not None

        assert (
            _retry_refusal(
                run.queue.path, REPO, int(TICKET), "orch retry", tmp_path / "no-machines.yml"
            )
            is None
        )
        run.post("retry-1", RETRY_COMMENT)
        _slow_poll(run)

        assert run.rows("SELECT resumed_action, outcome FROM ticket_retries") == [
            ("fix", "queued-retry-fix")
        ]
        assert run.rows("SELECT workflow_state, stuck FROM ticket_state") == [("fixing", 0)]
        assert len(_evidence_check_jobs(run)) == 1

    def test_retry_and_cli_preflight_ignore_stranded_report_check_on_failing_device(
        self, tmp_path: Path
    ) -> None:
        run = _approved_on_red_start_before_ci(tmp_path / "stuck")
        _fail_fix_twice(run)
        run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
        run.finish("qa", "q1")
        _slow_poll(run)

        machines = machines_file(tmp_path / "stuck", box_enabled=False)
        pool = DevicePool(run.queue, config_of(machines))
        claimed = pool.claim("codex")
        assert claimed is not None
        claimed_job, _placement = claimed
        assert json.loads(claimed_job.request.detail or "{}")["source"] == "qa-evidence"
        pool.attach_runner(
            claimed_job.id,
            owner="codex",
            pid=os.getpid(),
            start=None,
            alive=lambda _pid, _start: True,
        )
        pool.attach_worker(claimed_job.id, owner="codex", remote=True)
        pool.record_contact("pc", ok=False, at=100.0)
        run.dispatcher.devices = pool

        assert _retry_refusal(run.queue.path, REPO, int(TICKET), "orch retry", machines) is None
        run.post("retry-1", RETRY_COMMENT)
        _slow_poll(run)

        assert run.rows("SELECT resumed_action, outcome FROM ticket_retries") == [
            ("fix", "queued-retry-fix")
        ]
        assert [state for _id, state, _data in _evidence_check_jobs(run)] == ["running"]

        unstuck = _approved_report_run(tmp_path / "unstuck")
        _pass_and_queue_check(unstuck, "q1")
        unstuck_machines = machines_file(tmp_path / "unstuck", box_enabled=False)
        unstuck_pool = DevicePool(unstuck.queue, config_of(unstuck_machines))
        assert unstuck_pool.claim("codex") is not None
        unstuck_pool.record_contact("pc", ok=False, at=100.0)
        refusal = _retry_refusal(
            unstuck.queue.path, REPO, int(TICKET), "orch retry", unstuck_machines
        )
        assert refusal is not None and "not stuck" in refusal

    def test_post_rebase_review_keeps_source_rebase_with_report_check(
        self, tmp_path: Path
    ) -> None:
        run = Harness(tmp_path, qa_config(gate="report"))
        run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
        run.poll()
        run.finish("codex", "v1")
        run.thread.ci[HEAD_A] = CIResult("pending")
        approve = run.post("v1", verdict(HEAD_A, "APPROVE"))
        run.poll(2)
        run.dispatcher.qa.enqueue(
            run.thread.snapshot(), approve, head=HEAD_A, review_round=1, trigger="approve"
        )
        run.post("rebase-1", REBASE_COMMENT)
        run.poll(2)
        assert _outcome(run, "rebase-1") == "queued-rebase"

        _queue_report_check(run, approve)
        assert [state for _id, state, _data in _evidence_check_jobs(run)] == ["queued"]

        fix = run.queue.claim("claude")
        assert fix is not None and json.loads(fix.request.detail)["kind"] == "rebase"
        run.thread.ci[HEAD_B] = CIResult("success")
        run.post("r2", ready(HEAD_B, "1/3", body=scenarios("qa-1")), head=HEAD_B)
        run.queue.finish(fix.id, owner="claude", handoff_comment_id="r2")
        run.poll(3)

        with run.queue.connect() as connection:
            [row] = connection.execute(
                "SELECT id, detail FROM jobs WHERE action = 'review' AND source_comment_id = 'r2'"
            ).fetchall()
            source = json.loads(job_detail.load_row(connection, row["id"], row["detail"])).get(
                "source"
            )
        assert source == "rebase"

    def test_stopped_resumed_and_ci_fix_dedupe_helpers_skip_report_check(
        self, tmp_path: Path
    ) -> None:
        run = _approved_on_red_start_before_ci(tmp_path)
        snapshot = run.thread.snapshot()
        key = (REPO.lower(), TICKET)

        fix = run.queue.claim("claude")
        assert fix is not None
        run.queue.stop(fix.id, actor="max")

        before_key = run.dispatcher._ci_fix_dedupe_key(snapshot, HEAD_A, 1)
        run.queue.enqueue(
            JobRequest(
                repo=REPO,
                ticket_id=TICKET,
                action="fix",
                recipient="claude",
                source_comment_id="r1",
                timeout_seconds=600,
                head=HEAD_A,
                generation=1,
            ),
            dedupe_key=before_key,
        )
        t2_fix = run.queue.claim("claude")
        assert t2_fix is not None
        run.queue.finish(t2_fix.id, owner="claude", handoff_comment_id="r1")
        assert run.dispatcher._ci_fix_dedupe_key(snapshot, HEAD_A, 1) == before_key

        run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
        run.finish("qa", "q1")
        _slow_poll(run)
        [(check_id, _state, _data)] = _evidence_check_jobs(run)

        assert run.dispatcher._ci_fix_dedupe_key(snapshot, HEAD_A, 1) == before_key

        run.queue.stop(check_id, actor="max")
        with run.queue.connect() as connection:
            stopped = _stopped_harness_job(connection, key, None, None)
            resumed = run.dispatcher._resumed_step_detail(
                connection, snapshot, run.thread.comments[-1], "review", None
            )
        assert stopped is not None and stopped.id == fix.id
        assert resumed is not None and resumed.get("source") != "qa-evidence"


class TestAc2:
    def test_evidence_revise_wakes_the_driver_once(self, tmp_path: Path) -> None:
        run = _approved_report_run(tmp_path)
        _pass_and_queue_check(run, "q1")

        job = run.queue.claim("codex")
        assert job is not None
        revise_url = f"https://github.com/{REPO}/pull/812#issuecomment-e1"
        run.post(
            "e1",
            evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
            url=revise_url,
        )
        run.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
        run.poll(12)

        assert _outcome(run, "e1") == "evidence-check-revise-reported"
        assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 0)]
        assert run.rows("SELECT * FROM jobs WHERE action = 'fix'") == []
        wakes = run.rows(
            "SELECT action, recipient, source_comment_id, head, detail FROM jobs WHERE action = 'qa-evidence-revise'"
        )
        assert len(wakes) == 1
        assert wakes[0][:4] == ("qa-evidence-revise", "grok", "e1", HEAD_A)
        assert json.loads(wakes[0][4]) == {
            "head": HEAD_A,
            "link": revise_url,
            "project_bot": "grok-bot",
            "report_id": "q1",
        }

        with run.queue.connect() as connection:
            connection.execute("DELETE FROM handled_comments WHERE comment_id = 'e1'")
            connection.commit()
        run.poll(12)
        assert len(run.rows("SELECT id FROM jobs WHERE action = 'qa-evidence-revise'")) == 1

        run.queue.enqueue(
            JobRequest(
                repo=REPO,
                ticket_id=TICKET,
                action="review",
                recipient="codex",
                source_comment_id="v1",
                timeout_seconds=600,
                head=HEAD_A,
                detail=json.dumps(
                    {
                        "action": "review",
                        "round": "1/3",
                        "source": "qa-evidence",
                        "evidence": {
                            "qa": {
                                "report_id": "q1",
                                "result": "PASS",
                                "report_url": None,
                                "evidence_url": None,
                            }
                        },
                    }
                ),
            ),
            dedupe_key="retry-evidence-check-q1",
        )
        retry_job = run.queue.claim("codex")
        assert retry_job is not None
        run.post(
            "e2",
            evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
            url=f"https://github.com/{REPO}/pull/812#issuecomment-e2",
        )
        run.queue.finish(retry_job.id, owner="codex", handoff_comment_id="e2")
        run.poll(12)

        assert _outcome(run, "e2") == "evidence-check-revise-reported"
        assert len(run.rows("SELECT id FROM jobs WHERE action = 'qa-evidence-revise'")) == 1
        assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 0)]
        assert run.rows("SELECT * FROM jobs WHERE action = 'fix'") == []

        guards = _approved_report_run(tmp_path / "guards")
        _pass_and_queue_check(guards, "q1")
        guards.post(
            "e-unreg",
            evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
        )
        guards.post(
            "e-untrusted",
            evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
            author="stranger",
        )
        guards.poll(12)
        assert _outcome(guards, "e-unreg") == "rejected-unregistered-verdict"
        assert _outcome(guards, "e-untrusted") == "rejected-revise-author"

        mismatch_job = guards.queue.claim("codex")
        assert mismatch_job is not None
        guards.post(
            "e-wrong-round",
            evidence_verdict(HEAD_A, "2/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
        )
        guards.queue.finish(mismatch_job.id, owner="codex", handoff_comment_id="e-wrong-round")
        guards.poll(12)
        assert _outcome(guards, "e-wrong-round") == "rejected-evidence-check-job"

        stale_run = _approved_report_run(tmp_path / "stale")
        _pass_and_queue_check(stale_run, "q1")
        stale_job = stale_run.queue.claim("codex")
        assert stale_job is not None
        stale_run.post(
            "e-stale",
            evidence_verdict(HEAD_A, "1/3", verdict_="REVISE", body=EVIDENCE_REVISE_BODY),
        )
        stale_run.queue.finish(stale_job.id, owner="codex", handoff_comment_id="e-stale")
        stale_run.thread.head = HEAD_B
        stale_run.poll(12)
        assert _outcome(stale_run, "e-stale") == "stale-revise"

        assert guards.rows("SELECT id FROM jobs WHERE action = 'qa-evidence-revise'") == []
        assert stale_run.rows("SELECT id FROM jobs WHERE action = 'qa-evidence-revise'") == []

    def test_evidence_approve_is_only_recorded(self, tmp_path: Path) -> None:
        run = _approved_report_run(tmp_path)
        _pass_and_queue_check(run, "q1")

        approve_evidence_check(run, "e1")
        run.poll(12)

        assert _outcome(run, "e1") == "evidence-check-approved"
        assert run.rows(
            "SELECT comment_id, report_id FROM qa_evidence_approvals"
        ) == [("e1", "q1")]
        assert run.rows("SELECT comment_id, status FROM ship_intents") == [("v1", "completed")]
        assert run.rows("SELECT * FROM jobs WHERE action = 'fix'") == []
        assert run.rows("SELECT action FROM jobs WHERE recipient = 'grok' ORDER BY rowid") == [
            ("done",)
        ]
        assert run.actions.handoffs == [HEAD_A]
        latest = run.dispatcher._latest_review_verdict(run.thread.snapshot())
        assert latest is not None and latest[0].id == "v1"

    def test_report_check_brief_has_no_boot_or_verify_text(self, tmp_path: Path) -> None:
        qa = replace(
            qa_config(gate="report"),
            lane=QaLane(
                boot="bash scripts/qa/boot-lane.sh",
                doctor=("bash scripts/qa/doctor.sh",),
                base_url="http://127.0.0.1:8080",
            ),
            verify="verify-demo",
        )
        context, findings = parse_factory_context(
            EVIDENCE_CHECK_FACTORY_MD.replace("gate: block", "gate: report")
        )
        assert context is not None and not [f for f in findings if f.severity == "error"], findings

        run = _approved_report_run(tmp_path, qa=qa)
        report_url = f"https://github.com/{REPO}/pull/812#issuecomment-9001"
        run.post(
            "9001",
            qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/9001\n"),
            url=report_url,
        )
        run.finish("qa", "9001")
        run.poll(12)

        job = run.queue.claim("codex")
        assert job is not None
        brief = render_brief(
            job,
            bot="codex-bot",
            context=context,
            context_ref="dev",
            factory_root=snapshots.BOX_FACTORY_ROOT,
        )
        for expected in (
            "Mode: `evidence-check`.",
            report_url,
            "https://evidence.example/run/9001",
            "check=qa-evidence",
        ):
            assert expected in brief, expected
        for forbidden in (
            "The job data carries no QA report",
            "boot-lane.sh",
            "Run the boot command",
            "doctor",
            "base_url",
            "- verify skill:",
            "verify-demo",
            "Run the verify skill",
        ):
            assert forbidden not in brief, forbidden


@pytest.mark.parametrize(
    ("outcome", "accepted"),
    [
        ("handed-off", True),
        ("handed-off-reconciled", True),
        ("merge-queue", True),
        ("merged", True),
        ("approve-ci-red-fix", True),
        (None, False),
        ("stale-approve", False),
        ("after-handoff", False),
        ("ticket-stuck", False),
        ("superseded-approve", False),
        ("rejected-over-cap", False),
        ("verdict-while-blocked", False),
        ("approve-ci-not-green", False),
        ("ticket-abandoned", False),
        ("duplicate-verdict", False),
    ],
)
def test_accepted_approve_outcomes(outcome: str | None, accepted: bool) -> None:
    assert dispatch_helpers._accepted_approve(outcome) is accepted


@pytest.mark.job_bound
@pytest.mark.parametrize("late_head", [sha(1), sha(1)[:12]], ids=["full", "short"])
def test_ci_silence_deferred_late_approve_never_sources_check(
    tmp_path: Path, late_head: str
) -> None:
    board = board_with(tmp_path, on=True)
    reported = on_base(board, "dev")
    board.factory = replace(
        board.factory, qa=qa_config(gate="report"), ci_silence_grace_minutes=1
    )
    pr = board.open("42", sha(1))
    pr.ci[sha(1)] = "pending"
    board.go(pr, "go-42")
    board.poll()
    build = board.claim("claude")
    board.ready(pr, sha(1), "r1", body=scenarios("qa-1"))
    board.queue.finish(build.id, owner="claude", handoff_comment_id="r1")
    board.poll()
    review = board.claim("codex")
    board.post(pr, "v1", verdict(sha(1), "APPROVE"), "codex-login")
    v1_comment = pr.comments[-1]
    board.queue.finish(review.id, owner="codex", handoff_comment_id="v1")
    board.poll()

    for _ in range(10):
        if board.state("42")["stuck_reason"] == "ci-never-started":
            break
        board.now[0] += 60
        board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"

    board.post(pr, "late", verdict(late_head, "APPROVE", "2/3"), "codex-login")
    board.dispatcher.qa.enqueue(
        board.snapshot(pr), v1_comment, head=sha(1), review_round=1, trigger="approve"
    )
    qa = board.claim("qa")
    board.post(pr, "q1", qa_report(sha(1), "PASS", body=EVIDENCED), "grok-login")
    board.queue.finish(qa.id, owner="qa", handoff_comment_id="q1")
    for _ in range(2):
        board.now[0] += STOPPED_POLL_SECONDS + 1
        board.poll()

    assert (board.outcome("q1"), board.outcome("v1"), board.outcome("late")) == (
        "qa-reported",
        None,
        None,
    )
    machines = machines_file(tmp_path, box_enabled=False)
    pool = DevicePool(board.queue, config_of(machines))
    assert pool.claim("codex") is None

    pr.mergeable, pr.mergeable_state = None, None
    reported.add(sha(1))
    pr.ci[sha(1)] = "success"
    for _ in range(2):
        board.now[0] += STOPPED_POLL_SECONDS + 1
        board.poll()

    assert (board.outcome("v1"), board.outcome("late")) == ("merge-queue", "after-handoff")
    claimed = pool.claim("codex")
    assert claimed is not None
    job, _placement = claimed
    detail = json.loads(job.request.detail or "{}")
    assert (detail.get("source"), job.request.source_comment_id, detail.get("round")) == (
        "qa-evidence",
        "v1",
        "1/3",
    )
