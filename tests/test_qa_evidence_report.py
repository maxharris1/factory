from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import tests.regenerate_brief_snapshots as snapshots
from lib import job_detail
from lib.brief import render_brief
from lib.dispatch.types import CIResult
from lib.factory_md import QaLane, parse_factory_context
from lib.handoff import parse_comment
from lib.queue import JobRequest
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

EVIDENCE_REVISE_BODY = "1. [blocking] f-1. Rule: QA must prove the happy path. Missing screenshot.\n"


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
) -> Harness:
    run = Harness(tmp_path, qa_config(gate="report") if qa is None else qa, ship=ship)
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    return run


def _pass_and_queue_check(run: Harness, report_id: str = "q1") -> None:
    run.post(
        report_id,
        qa_report(HEAD_A, "PASS", body=f"Evidence: https://evidence.example/run/{report_id}\n"),
    )
    run.finish("qa", report_id)
    run.poll(12)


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
                run.post("q1", qa_report(HEAD_A, "PASS", body="Evidence: https://evidence.example/run/q1\n"))
                run.finish("qa", "q1")
                run.poll()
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
        _pass_and_queue_check(q_run, "q1")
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
        _pass_and_queue_check(fail_run, "q1")
        for _ in range(2):
            fail_run.finish("codex", None)
            fail_run.poll(3)
        assert fail_run.rows("SELECT stuck FROM ticket_state") == [(0,)]
        assert fail_run.rows("SELECT id FROM jobs WHERE action = 'stuck'") == []
        fail_run.thread.ci[HEAD_A] = CIResult("success")
        fail_run.poll(3)
        assert fail_run.actions.handoffs == [HEAD_A]
        assert fail_run.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]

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
        _pass_and_queue_check(run, "q1")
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
        elif case == "untrusted-approve":
            run = Harness(tmp_path, qa_config(gate="report"))
            run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
            run.poll()
            run.finish("codex", "v1")
            untrusted = run.post("v1", verdict(HEAD_A, "APPROVE"), author="stranger")
            run.poll()
            run.dispatcher.qa.enqueue(
                run.thread.snapshot(), untrusted, head=HEAD_A, review_round=1, trigger="approve"
            )
            _pass_and_queue_check(run, "q1")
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
