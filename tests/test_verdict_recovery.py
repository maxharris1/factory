"""An APPROVE that `orch job done` refused never approves, however its job ends."""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib import handoff_check
from lib.dashboard import collect_snapshot
from lib.dispatch.core import UnregisteredCause, classify_unregistered
from lib.dispatch.qa import EnvFailed, Running
from lib.dispatch.transitions import write_workflow_state
from lib.dispatcher import Dispatcher
from lib.orch_yml import Approvals
from lib.queue import MAX_INVALID_HANDOFFS, Job, JobRequest, Proof
from lib.status import SQLiteStatusReader
from tests.merge_queue_support import PR, Board, sha
from tests.pool_helpers import CLAIM_PROOF
from tests.qa_support import HEAD_A as QA_HEAD
from tests.qa_support import Harness, approve_evidence_check, qa_report, scenarios
from tests.qa_support import ready as qa_ready
from tests.qa_support import verdict as qa_verdict
from tests.test_approver_credential import APP_BOT, MAX, AppFlow
from tests.test_dispatcher import BRIEF, READY, VERDICT, comment, job_count
from tests.test_owner_stop import OWNER, StopBoard
from tests.test_qa_gate_table import blocking
from tests.test_repeat import F1, F1_AGAIN, F2, OVERRULE
from tests.test_rounds_and_caps import APPROVE, HEADS
from tests.test_unsatisfiable_criterion import revise

pytestmark = [pytest.mark.job_bound, pytest.mark.usefixtures("every_wake_reaches_grok")]
PROOF = Proof(CLAIM_PROOF)


def _in_review(board: Board) -> tuple[PR, Job]:
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    board.queue.finish(board.claim("claude").id, owner="claude", handoff_comment_id="r1")
    board.ready(pr, pr.head, "r1")
    board.poll()
    board.poll()
    return pr, board.claim("codex")


def _refuse(board: Board, job: Job, comment_id: str) -> None:
    board.queue.record_invalid_handoff(
        job.id, owner="codex", comment_id=comment_id, detail="names no ac-1", proof=PROOF
    )


@pytest.mark.parametrize("ends", ["no-handoff", "third-refusal", "timed-out"])
def test_a_refused_approve_is_not_adopted_when_its_job_fails(tmp_path: Path, ends: str) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    refused = board.approve(pr)
    _refuse(board, job, refused)
    if ends == "third-refusal":
        for _ in range(MAX_INVALID_HANDOFFS - 1):
            _refuse(board, job, refused)
    elif ends == "timed-out":
        assert board.queue.mark_timed_out(job)
    else:
        board.queue.finish(job.id, owner="codex", handoff_comment_id=None, proof=PROOF)

    for _ in range(4):
        board.poll()

    assert board.actions.merges == []
    assert [row["state"] for row in board.jobs("review")] == ["failed", "queued"]

    retried = board.claim("codex")
    fixed = board.approve(pr, comment_id="approve-fixed")
    board.queue.finish(retried.id, owner="codex", handoff_comment_id=fixed, proof=PROOF)
    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_a_comment_refused_once_and_then_accepted_still_approves(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    approve = board.approve(pr)
    _refuse(board, job, approve)
    board.queue.finish(job.id, owner="codex", handoff_comment_id=approve, proof=PROOF)

    for _ in range(2):
        board.poll()

    assert board.actions.merges == [(True, sha(1))]


@pytest.mark.parametrize(("verdict", "state"), [("REVISE", "fixing"), ("BLOCKED", "blocked")])
def test_a_refused_objection_still_counts_when_its_job_fails(tmp_path: Path, verdict: str, state: str) -> None:
    board = Board(tmp_path)
    pr, job = _in_review(board)
    body = VERDICT.format(round="1/3", head=pr.head, verdict=verdict, risk="high")
    board.post(pr, "objection", body, "codex-login")
    _refuse(board, job, "objection")
    assert board.queue.mark_timed_out(job)

    for _ in range(3):
        board.poll()

    assert board.state("42")["workflow_state"] == state
    assert [row["state"] for row in board.jobs("review")] == ["done"]


UNREGISTERED = "rejected-unregistered-verdict"
ALERT = "unregistered-review"


def _hand_off(flow: AppFlow, recipient: str, comment_id: str) -> None:
    job = flow.queue.claim(recipient)
    assert job is not None
    flow.queue.finish(job.id, owner=recipient, handoff_comment_id=comment_id)


def _overruled(tmp_path: Path) -> AppFlow:
    flow = AppFlow(tmp_path, enabled=True)
    flow.comments.append(comment("brief-1", BRIEF, author="grok-login", created_at=flow.now[0]))
    assert flow.go("go-1") == "queued-build"
    for number, findings, outcome in (
        (1, F1 + F2, "queued-review-fix"),
        (2, F1_AGAIN, "waiting-max-repeat"),
    ):
        flow.head = HEADS[number]
        _hand_off(flow, "claude", f"ready-{number}")
        ready = READY.format(head=flow.head)
        assert flow.post(f"ready-{number}", ready, "claude-login") == "queued-review"
        _hand_off(flow, "codex", f"revise-{number}")
        assert revise(flow, f"{number}/3", f"revise-{number}", body=findings) == outcome
    assert flow.post("go-overrule", OVERRULE, MAX) == "overruled-finding"
    return flow


def _stranded(tmp_path: Path) -> AppFlow:
    flow = _overruled(tmp_path)
    _hand_off(flow, "codex", "unrelated")
    return flow


def _approve(flow: AppFlow, comment_id: str, round_text: str = "2/3", head: str | None = None) -> str:
    body = APPROVE.format(round=round_text, head=head or flow.head)
    return flow.post(comment_id, body, "codex-login")


def _queue_review(flow: AppFlow, key: str) -> None:
    flow.queue.enqueue(
        JobRequest(
            repo="owner/repo", ticket_id="42", action="review", recipient="codex",
            source_comment_id="go-overrule", timeout_seconds=60, head=flow.head,
            detail=json.dumps({"round": "2/3"}),
        ),
        dedupe_key=key,
    )


def _poll(flow: AppFlow, times: int = 1) -> None:
    for _ in range(times):
        flow.now[0] += 10
        flow.dispatcher.process(flow.snapshot())


def _alerts(flow: AppFlow) -> list[sqlite3.Row]:
    with flow.queue.connect() as connection:
        return connection.execute("SELECT * FROM needs_attention WHERE reason = ?", (ALERT,)).fetchall()


def _remediation(flow: AppFlow) -> str:
    return (
        f"Safe recovery: an approver may post /go to start one fresh independent review at {flow.head[:12]}. "
        "Leave every rejected verdict rejected; do not re-post, edit or replay one, or edit orch.db by hand. "
    )


def test_three_unregistered_approvals_after_an_overrule_are_rejected_and_diagnosed(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    lines: list[str] = []
    flow.dispatcher.log = lines.append

    assert _approve(flow, "a1") == UNREGISTERED
    assert _approve(flow, "a2") == UNREGISTERED
    assert _approve(flow, "a3", round_text="3/3") == UNREGISTERED
    assert _approve(flow, "a4", head=HEADS[0]) == UNREGISTERED

    assert [line for line in lines if line.startswith("unregistered verdict")] == [
        "unregistered verdict a1 on owner/repo#42: stale",
        "unregistered verdict a2 on owner/repo#42: stale",
        "unregistered verdict a3 on owner/repo#42: wrong-round",
        "unregistered verdict a4 on owner/repo#42: wrong-head",
    ]
    assert flow.state()["workflow_state"] == "review"
    assert flow.state()["review_round"] == 1


HEAD_A, HEAD_B = HEADS[1], HEADS[2]


@pytest.mark.parametrize(
    ("jobs", "cause"),
    [
        ([], "missing"),
        ([("queued", 0, HEAD_A, "2/3")], "race"),
        ([("running", 0, HEAD_A, "2/3")], "race"),
        ([("running", 0, HEAD_A, None)], "race"),
        ([("failed", 0, HEAD_A, "2/3")], "race"),
        ([("running", 0, HEAD_A, "1/3")], "wrong-round"),
        ([("queued", 0, HEAD_B, "2/3")], "wrong-head"),
        ([("failed", 0, HEAD_B, "1/3")], "stale"),
        ([("done", 0, HEAD_A, "2/3"), ("running", 0, HEAD_B, "2/3")], "stale"),
        ([("failed", 1, HEAD_A, "2/3")], "stale"),
        ([("done", 0, HEAD_A, "2/3")], "stale"),
        ([("done", 0, HEAD_A, None)], "stale"),
        ([("done", 0, HEAD_A, "1/3"), ("done", 0, HEAD_A, "2/3")], "stale"),
        ([("done", 0, HEAD_A, "1/3")], "wrong-round"),
        ([("done", 0, HEAD_B, "2/3")], "wrong-head"),
        ([("done", 0, HEAD_B, "1/3")], "stale"),
    ],
)
def test_unregistered_cause_distinguishes_race_round_head_stale_missing(
    jobs: list[tuple[str, int, str, str | None]], cause: str
) -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    rows = [
        connection.execute(
            "SELECT ? AS state, ? AS failure_handled, ? AS head, ? AS detail",
            (state, handled, head, json.dumps({"round": round_text} if round_text else {})),
        ).fetchone()
        for state, handled, head, round_text in jobs
    ]
    connection.close()

    assert classify_unregistered(rows, {"head": HEAD_A, "round": "2/3"}) == UnregisteredCause(cause)


@pytest.mark.parametrize(
    ("source", "check", "cause"),
    [
        ("qa-evidence", None, "stale"),
        (None, "qa-evidence", "stale"),
        ("qa-evidence", "qa-evidence", "race"),
    ],
)
def test_a_running_review_of_the_other_kind_is_no_race(
    source: str | None, check: str | None, cause: str
) -> None:
    detail = {"round": "2/3", **({"source": source} if source else {})}
    row = {"state": "running", "failure_handled": 0, "head": HEAD_A, "detail": json.dumps(detail)}
    fields = {"head": HEAD_A, "round": "2/3", **({"check": check} if check else {})}

    assert classify_unregistered([row], fields) == UnregisteredCause(cause)


def test_an_incompatible_running_review_does_not_mask_the_cause(tmp_path: Path) -> None:
    flow = _overruled(tmp_path)
    assert flow.queue.claim("codex") is not None
    lines: list[str] = []
    flow.dispatcher.log = lines.append

    assert _approve(flow, "a1", round_text="3/3") == UNREGISTERED
    assert _approve(flow, "a2", head=HEADS[0]) == UNREGISTERED

    assert [line for line in lines if line.startswith("unregistered verdict")] == [
        "unregistered verdict a1 on owner/repo#42: wrong-round",
        "unregistered verdict a2 on owner/repo#42: wrong-head",
    ]


def test_only_the_senders_review_jobs_explain_its_verdict(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    ticket = flow.snapshot()
    fields = {"head": flow.head, "round": "2/3"}

    assert flow.dispatcher._diagnose_unregistered(ticket, {**fields, "from": "codex-bot"}) == "stale"
    assert flow.dispatcher._diagnose_unregistered(ticket, {**fields, "from": "gemini-bot"}) == "missing"


def test_persistent_unregistered_verdicts_raise_one_alert_with_remediation(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    lines: list[str] = []
    flow.dispatcher.log = lines.append
    reviews = job_count(flow.queue, "review")

    _approve(flow, "a1")
    assert _alerts(flow) == []
    _approve(flow, "a2")
    [raised] = _alerts(flow)
    _approve(flow, "a3")
    _poll(flow, 4)

    [alert] = _alerts(flow)
    assert alert["raised_at"] == raised["raised_at"]
    assert alert["detail"].startswith(_remediation(flow))
    assert alert["detail"].endswith("3 unregistered verdicts, no job pending: a1: stale, a2: stale, a3: stale")
    assert lines.count(f"needs attention: owner/repo#42 {ALERT}") == 1
    assert job_count(flow.queue, "review") == reviews
    assert flow.state()["workflow_state"] == "review"


@pytest.mark.parametrize(
    ("ids", "round_text", "shown"),
    [
        (["8157214120", "8157214121", "8157214122"], "2/3", "8157214122: stale"),
        ([f"815721412{n}" for n in range(8)], "3/3", "8157214127: wrong-round"),
        ([f"0b9d7f3e-52c1-4a86-9e1f-7c44d2a1b6e{n}" for n in range(5)], "3/3", "b6e4: wrong-round"),
        ([f"{n}" * 200 for n in range(2)], "3/3", "2 earlier"),
    ],
)
def test_every_surface_shows_the_whole_remediation(
    tmp_path: Path, ids: list[str], round_text: str, shown: str
) -> None:
    flow = _stranded(tmp_path)
    for comment_id in ids:
        assert _approve(flow, comment_id, round_text=round_text) == UNREGISTERED

    [status] = [row for row in SQLiteStatusReader(flow.queue.path).attention() if row.reason == ALERT]
    snapshot = collect_snapshot(flow.queue.path, tmp_path / "missing.log", now=flow.now[0], alive=None)
    [inbox] = [row for row in snapshot["driver_inbox"] if row["reason"] == ALERT]

    assert status.detail is not None
    assert status.detail.startswith(_remediation(flow))
    assert f"{len(ids)} unregistered verdicts" in status.detail
    assert shown in status.detail
    assert inbox["detail"].startswith(_remediation(flow))
    assert "…" not in inbox["detail"]


def test_a_running_review_holds_the_alert(tmp_path: Path) -> None:
    flow = _overruled(tmp_path)
    assert flow.queue.claim("codex") is not None
    lines: list[str] = []
    flow.dispatcher.log = lines.append

    assert _approve(flow, "a1", round_text="3/3") == UNREGISTERED
    assert _approve(flow, "a2", round_text="3/3") == UNREGISTERED
    flow.comments.append(
        comment("a3", APPROVE.format(round="2/3", head=flow.head), author="codex-login", created_at=flow.now[0])
    )
    _poll(flow, 2)

    assert "unregistered verdict a1 on owner/repo#42: wrong-round" in lines
    with flow.queue.connect() as connection:
        assert connection.execute("SELECT 1 FROM handled_comments WHERE comment_id = 'a3'").fetchone() is None
    assert _alerts(flow) == []


def test_a_queued_job_holds_and_then_clears_the_alert(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    _approve(flow, "a1")
    _approve(flow, "a2")
    assert len(_alerts(flow)) == 1
    flow.queue.enqueue(
        JobRequest(
            repo="owner/repo", ticket_id="42", action="fix", recipient="claude",
            source_comment_id="go-overrule", timeout_seconds=60, head=flow.head,
        ),
        dedupe_key="pending-fix",
    )

    _poll(flow)

    assert _alerts(flow) == []


@pytest.mark.parametrize(("ci", "outcome"), [("pending", None), ("failure", "approve-ci-red")])
def test_a_registered_approve_that_waits_on_ci_clears_the_alert(
    tmp_path: Path, ci: str, outcome: str | None
) -> None:
    flow = _stranded(tmp_path)
    _approve(flow, "a1")
    _approve(flow, "a2")
    assert len(_alerts(flow)) == 1
    _queue_review(flow, "fresh-review")
    flow.ci = ci
    _hand_off(flow, "codex", "registered")
    body = APPROVE.format(round="2/3", head=flow.head)
    flow.comments.append(comment("registered", body, author="codex-login", created_at=flow.now[0]))

    _poll(flow, 2)

    assert flow.state()["workflow_state"] == "review"
    with flow.queue.connect() as connection:
        row = connection.execute(
            "SELECT outcome FROM handled_comments WHERE comment_id = 'registered'"
        ).fetchone()
    assert (row and row["outcome"]) == outcome
    assert _alerts(flow) == []


def test_an_untrusted_login_raises_no_alert(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    body = APPROVE.format(round="2/3", head=flow.head)

    for comment_id in ("a1", "a2", "a3"):
        assert flow.post(comment_id, body, "stranger") == "rejected-approve-author"
    _poll(flow)

    assert _alerts(flow) == []


def test_a_new_head_clears_the_alert_and_ignores_old_head_rejections(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    _approve(flow, "a1")
    _approve(flow, "a2")
    assert len(_alerts(flow)) == 1

    flow.head = HEADS[3]
    _poll(flow, 2)

    assert _alerts(flow) == []


def test_an_approve_ignored_while_blocked_does_not_hide_the_alert(tmp_path: Path) -> None:
    flow = AppFlow(tmp_path, enabled=True)
    assert flow.go("go-1") == "queued-build"
    flow.head = HEADS[1]
    _hand_off(flow, "claude", "ready-1")
    assert flow.post("ready-1", READY.format(head=flow.head), "claude-login") == "queued-review"
    _hand_off(flow, "codex", "blocked-1")
    blocked = VERDICT.format(round="1/3", head=flow.head, verdict="BLOCKED", risk="high")
    assert flow.post("blocked-1", blocked, "codex-login") == "blocked-review"
    assert _approve(flow, "ignored", round_text="1/3") == "verdict-while-blocked"
    assert flow.post("go-2", "/go", MAX) == "queued-blocked-review"
    _hand_off(flow, "codex", "unrelated")

    assert _approve(flow, "a1", round_text="1/3") == UNREGISTERED
    assert _alerts(flow) == []
    assert _approve(flow, "a2", round_text="1/3") == UNREGISTERED
    _poll(flow, 2)

    [alert] = _alerts(flow)
    assert "2 unregistered verdicts" in alert["detail"]


def test_an_accepted_approve_from_an_earlier_review_does_not_hide_the_alert(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    _queue_review(flow, "accepted-review")
    _hand_off(flow, "codex", "accepted")
    flow.ci = "failure"
    assert _approve(flow, "accepted") == "approve-ci-red"
    _approve(flow, "a1")
    _approve(flow, "a2")
    assert _alerts(flow) == []

    _queue_review(flow, "later-review")
    _hand_off(flow, "codex", "unrelated-2")
    _poll(flow)

    assert len(_alerts(flow)) == 1


def test_closing_the_pull_request_clears_the_alert(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    _approve(flow, "a1")
    _approve(flow, "a2")
    assert len(_alerts(flow)) == 1

    flow.dispatcher.process(replace(flow.snapshot(), closed=True, closed_at=flow.now[0]))

    assert flow.state()["workflow_state"] == "abandoned"
    assert not flow.dispatcher._tracked_refs()
    assert _alerts(flow) == []


@pytest.mark.parametrize(("state", "held"), [("review", 1), ("blocked", 0), ("fixing", 0)])
def test_only_leaving_review_drops_the_alert(tmp_path: Path, state: str, held: int) -> None:
    flow = _stranded(tmp_path)
    _approve(flow, "a1")
    _approve(flow, "a2")

    with flow.queue.connect() as connection:
        write_workflow_state(
            connection, "owner/repo", "42", state, source="test", at=flow.now[0]
        )

    assert len(_alerts(flow)) == held


def test_a_new_head_on_the_wrong_base_drops_the_old_heads_alert(tmp_path: Path) -> None:
    flow = _stranded(tmp_path)
    _approve(flow, "a1")
    _approve(flow, "a2")

    flow.dispatcher.process(replace(flow.snapshot(), pr_base="other"))
    assert len(_alerts(flow)) == 1

    flow.head = HEADS[3]
    flow.dispatcher.process(replace(flow.snapshot(), pr_base="other"))
    assert _alerts(flow) == []


RECOVERED = "queued-stranded-review"


def _alerted(tmp_path: Path) -> AppFlow:
    flow = _stranded(tmp_path)
    assert _approve(flow, "a1") == UNREGISTERED
    assert _approve(flow, "a2") == UNREGISTERED
    assert len(_alerts(flow)) == 1
    return flow


def _recoveries(flow: AppFlow) -> list[sqlite3.Row]:
    with flow.queue.connect() as connection:
        return connection.execute(
            "SELECT * FROM jobs WHERE dedupe_key LIKE 'review-recover:%' ORDER BY rowid"
        ).fetchall()


def _outcomes(flow: AppFlow, *comment_ids: str) -> list[str | None]:
    with flow.queue.connect() as connection:
        rows = dict(connection.execute("SELECT comment_id, outcome FROM handled_comments").fetchall())
    return [rows.get(comment_id) for comment_id in comment_ids]


def test_an_approver_go_queues_one_fresh_review_for_a_stranded_ticket(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)
    reviews = job_count(flow.queue, "review")

    assert flow.post("go-recover", "/go", MAX) == RECOVERED

    [job] = _recoveries(flow)
    assert (job["action"], job["recipient"], job["state"], job["head"], job["source_comment_id"]) == (
        "review", "codex", "queued", flow.head, "go-recover",
    )
    assert json.loads(job["detail"])["round"] == "2/3"
    assert "comment:a1" not in job["detail"]
    assert "comment:a2" not in job["detail"]
    assert '"a1"' not in job["detail"]
    assert '"a2"' not in job["detail"]
    assert job_count(flow.queue, "review") == reviews + 1
    assert _alerts(flow) == []

    _poll(flow, 3)
    assert _outcomes(flow, "a1", "a2") == [UNREGISTERED, UNREGISTERED]
    claimed = flow.queue.claim("codex")
    assert claimed is not None and claimed.id == job["id"]
    with flow.queue.connect() as connection:
        assert handoff_check.turned_down(connection, claimed, "a1") is not None
        assert handoff_check.turned_down(connection, claimed, "fresh") is None


@pytest.mark.parametrize(
    ("action", "recipient", "state"),
    [("fix", "claude", "running"), ("qa", "qa", "queued"), ("review", "codex", "failed")],
)
def test_stranded_recovery_refuses_while_a_job_writer_or_qa_is_pending(
    tmp_path: Path, action: str, recipient: str, state: str
) -> None:
    flow = _alerted(tmp_path)
    flow.queue.enqueue(
        JobRequest(
            repo="owner/repo", ticket_id="42", action=action, recipient=recipient,
            source_comment_id="go-overrule", timeout_seconds=60, head=flow.head,
            detail=json.dumps({"round": "2/3"}),
        ),
        dedupe_key="pending",
    )
    with flow.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = ? WHERE dedupe_key = 'pending'", (state,))
        connection.commit()

    assert flow.post("go-recover", "/go", MAX) == "slash-go-no-target"
    assert _recoveries(flow) == []


def test_stranded_recovery_keeps_the_cap(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)
    flow.factory = replace(flow.factory, rounds_high=1)
    reviews = job_count(flow.queue, "review")

    assert flow.post("go-recover", "/go", MAX) == "rejected-stranded-review-cap"

    assert flow.state()["cap_extra"] == 0
    assert flow.state()["workflow_state"] == "review"
    assert job_count(flow.queue, "review") == reviews


@pytest.mark.parametrize(
    ("author", "outcome"),
    [("stranger", "ignored-slash-go-author"), (APP_BOT, "go-not-from-approver"),
     ("codex-login", "go-not-from-approver")],
)
def test_only_an_approver_recovers_a_stranded_review(tmp_path: Path, author: str, outcome: str) -> None:
    flow = _alerted(tmp_path)

    assert flow.post("go-recover", "/go", author) == outcome

    assert _recoveries(flow) == []
    assert len(_alerts(flow)) == 1


def test_a_second_stranding_at_the_same_head_is_spent(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)
    assert flow.post("go-recover", "/go", MAX) == RECOVERED
    _hand_off(flow, "codex", "unrelated-again")
    assert _approve(flow, "a3") == UNREGISTERED
    assert _approve(flow, "a4") == UNREGISTERED
    assert len(_alerts(flow)) == 1

    assert flow.post("go-again", "/go", MAX) == "rejected-stranded-review-spent"

    assert len(_recoveries(flow)) == 1
    assert len(_alerts(flow)) == 1


def test_repeated_polling_after_recovery_queues_no_second_review(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)
    assert flow.post("go-recover", "/go", MAX) == RECOVERED
    reviews = job_count(flow.queue, "review")

    for _ in range(6):
        _poll(flow)
        assert _alerts(flow) == []

    assert [row["state"] for row in _recoveries(flow)] == ["queued"]
    assert job_count(flow.queue, "review") == reviews
    assert _outcomes(flow, "a1", "a2", "go-recover") == [UNREGISTERED, UNREGISTERED, RECOVERED]


def test_two_gos_in_one_snapshot_queue_one_review(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)
    flow.now[0] += 10
    flow.comments += [
        comment(comment_id, "/go", author=MAX, created_at=flow.now[0]) for comment_id in ("go-a", "go-b")
    ]

    _poll(flow)

    assert _outcomes(flow, "go-a", "go-b") == [RECOVERED, "slash-go-no-target"]
    assert len(_recoveries(flow)) == 1


@pytest.mark.parametrize(
    ("first", "second", "outcome"),
    [("go-a", "go-b", "stranded-review-already-queued"), ("go-a", "go-a", RECOVERED)],
)
def test_a_second_dispatcher_past_the_gate_queues_no_second_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, second: str, outcome: str
) -> None:
    flow = _alerted(tmp_path)
    winner = flow.dispatcher
    loser = _rival(flow)
    flow.now[0] += 10
    before = flow.snapshot()

    def with_go(comment_id: str):
        go = comment(comment_id, "/go", author=MAX, created_at=flow.now[0])
        return replace(before, comments=(*before.comments, go))

    routed = loser._require_cross_family_review

    def let_the_winner_commit(*args, **kwargs):
        winner.process(with_go(first))
        return routed(*args, **kwargs)

    monkeypatch.setattr(loser, "_require_cross_family_review", let_the_winner_commit)
    loser.process(with_go(second))

    assert _outcomes(flow, first, second) == [RECOVERED, outcome]
    [job] = _recoveries(flow)
    assert (job["state"], job["source_comment_id"]) == ("queued", first)


def test_a_writer_that_starts_past_the_gate_stops_the_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = _alerted(tmp_path)
    routed = flow.dispatcher._require_cross_family_review

    def let_a_fix_queue(*args, **kwargs):
        flow.queue.enqueue(
            JobRequest(
                repo="owner/repo", ticket_id="42", action="fix", recipient="claude",
                source_comment_id="go-overrule", timeout_seconds=60, head=flow.head,
            ),
            dedupe_key="late-fix",
        )
        return routed(*args, **kwargs)

    monkeypatch.setattr(flow.dispatcher, "_require_cross_family_review", let_a_fix_queue)

    assert flow.post("go-recover", "/go", MAX) == "slash-go-no-target"
    assert _recoveries(flow) == []


def _rival(flow: AppFlow) -> Dispatcher:
    own = flow.dispatcher
    return Dispatcher(
        flow.queue.path,
        flow.queue,
        trusted_logins=own.trusted_logins,
        review_actions=own.review_actions,
        grok_delivery=own.grok_delivery,
        approvals=own.approvals,
    )


@pytest.mark.parametrize("rival_reads_the_go", [True, False])
def test_a_head_another_dispatcher_saw_move_past_the_gate_stops_the_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rival_reads_the_go: bool
) -> None:
    flow = _alerted(tmp_path)
    rival = _rival(flow)
    routed = flow.dispatcher._require_cross_family_review

    def let_the_head_move(*args, **kwargs):
        flow.head, flow.ci = HEADS[3], "pending"
        moved = flow.snapshot()
        if not rival_reads_the_go:
            moved = replace(moved, comments=moved.comments[:-1])
        rival.process(moved)
        assert _outcomes(flow, "go-recover") == ["slash-go-no-target" if rival_reads_the_go else None]
        return routed(*args, **kwargs)

    monkeypatch.setattr(flow.dispatcher, "_require_cross_family_review", let_the_head_move)

    assert flow.post("go-recover", "/go", MAX) == "slash-go-no-target"
    _poll(flow, 2)
    assert _recoveries(flow) == []
    assert _alerts(flow) == []


@pytest.mark.parametrize(
    ("changed", "outcome", "queued"),
    [
        ({"current_head": HEADS[3]}, "slash-go-no-target", 0),
        ({"merged": True}, "slash-go-no-target", 0),
        ({"closed": True, "closed_at": 1.0}, "slash-go-no-target", 0),
        ({}, RECOVERED, 1),
    ],
)
def test_recovery_reads_the_pull_request_again_before_it_queues(
    tmp_path: Path, changed: dict[str, object], outcome: str, queued: int
) -> None:
    flow = _alerted(tmp_path)
    flow.dispatcher._fresh_reader = lambda ref: replace(flow.snapshot(), **changed)

    assert flow.post("go-recover", "/go", MAX) == outcome

    assert len(_recoveries(flow)) == queued


def test_an_unreadable_pull_request_leaves_the_go_for_the_next_poll(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)

    def unreadable(ref):
        raise OSError("github is down")

    flow.dispatcher._fresh_reader = unreadable
    with pytest.raises(OSError, match="github is down"):
        flow.post("go-recover", "/go", MAX)
    assert (_outcomes(flow, "go-recover"), _recoveries(flow)) == ([None], [])

    flow.dispatcher._fresh_reader = lambda ref: flow.snapshot()
    _poll(flow)
    assert _outcomes(flow, "go-recover") == [RECOVERED]
    assert len(_recoveries(flow)) == 1


def test_a_superseded_head_has_nothing_to_recover(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)
    flow.head = HEADS[3]

    assert flow.post("go-recover", "/go", MAX) == "slash-go-no-target"

    assert _recoveries(flow) == []
    assert _alerts(flow) == []


def test_a_recovered_review_of_a_superseded_head_approves_nothing(tmp_path: Path) -> None:
    flow = _alerted(tmp_path)
    old_head = flow.head
    assert flow.post("go-recover", "/go", MAX) == RECOVERED
    job = flow.queue.claim("codex")
    assert job is not None and job.request.head == old_head

    flow.head = HEADS[3]
    flow.queue.finish(job.id, owner="codex", handoff_comment_id="late")
    _approve(flow, "late", head=old_head)
    _poll(flow, 2)

    assert flow.dispatcher.review_actions.merges == []
    assert flow.state()["workflow_state"] == "review"
    assert flow.state()["approved_head"] is None
    assert _alerts(flow) == []


def _stranded_board(tmp_path: Path, *, stopped: bool) -> tuple[StopBoard, PR]:
    board = StopBoard(tmp_path)
    board.dispatcher.approvals = Approvals(app_trust=True, logins=frozenset({OWNER, MAX}))
    board.dispatcher.holds.approvals = board.dispatcher.approvals
    pr = board.open("42", sha(1))
    pr.changed_files = ("README.md",)
    board.go(pr, "go")
    board.poll()
    board.queue.finish(board.claim("claude").id, owner="claude", handoff_comment_id="r1")
    board.ready(pr, pr.head, "r1")
    board.poll()
    board.queue.finish(board.claim("codex").id, owner="codex", handoff_comment_id="unrelated")
    for comment_id in ("a1", "a2"):
        board.approve(pr, comment_id=comment_id)
        board.poll()
        assert board.outcome(comment_id) == UNREGISTERED
    if stopped:
        board.stop(pr, "comment")
    board.post(pr, "go-recover", "/go", MAX)
    board.poll()
    assert board.outcome("go-recover") == RECOVERED
    board.queue.finish(board.claim("codex").id, owner="codex", handoff_comment_id="fresh")
    board.approve(pr, comment_id="fresh")
    board.mergeable(pr)
    return board, pr


def test_another_approvers_recovery_go_keeps_an_owner_stop(tmp_path: Path) -> None:
    board, pr = _stranded_board(tmp_path, stopped=True)

    assert not str(board.outcome("fresh")).startswith("rejected-")
    assert (pr.merged, board.actions.merges) == (False, [])
    assert "owner-stop" in board.hold_reasons()


def test_a_recovered_approve_merges_when_nobody_stopped_it(tmp_path: Path) -> None:
    board, pr = _stranded_board(tmp_path, stopped=False)

    assert pr.merged
    assert board.outcome("a1") == UNREGISTERED


def _qa_heads(run: Harness) -> list[str]:
    return [head for (head,) in run.rows("SELECT head FROM jobs WHERE action = 'qa'")]


def _strand_with_qa(tmp_path: Path, *, qa_ran: bool) -> Harness:
    run = Harness(tmp_path, blocking() if qa_ran else None)
    run.post("r1", qa_ready(QA_HEAD, body=scenarios("qa-1")), head=QA_HEAD)
    run.poll()
    run.finish("codex", "unrelated")
    if qa_ran:
        run.finish("qa", "q1")
        run.post("q1", qa_report(QA_HEAD, "PASS"))
        run.poll()
    else:
        run.thread.base = replace(run.thread.base, factory=replace(run.thread.base.factory, qa=blocking()))
    for comment_id in ("a1", "a2"):
        run.post(comment_id, qa_verdict(QA_HEAD, "APPROVE"))
        run.poll()
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id IN ('a1', 'a2')") == [
        (UNREGISTERED,), (UNREGISTERED,)
    ]
    return run


def test_recovered_review_registers_and_reaches_qa(tmp_path: Path) -> None:
    run = _strand_with_qa(tmp_path, qa_ran=False)
    assert _qa_heads(run) == []

    run.post("go-recover", "/go")
    run.poll(3)
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'go-recover'") == [(RECOVERED,)]
    assert _qa_heads(run) == [QA_HEAD]

    run.finish("codex", "r-new")
    run.post("r-new", qa_verdict(QA_HEAD, "APPROVE"))
    run.poll(3)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.actions.handoffs == []

    run.post("q1", qa_report(QA_HEAD, "PASS"))
    run.poll(3)
    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [QA_HEAD]
    assert _qa_heads(run) == [QA_HEAD]


def test_recovery_keeps_the_qa_result_already_reported_at_the_head(tmp_path: Path) -> None:
    run = _strand_with_qa(tmp_path, qa_ran=True)
    runs = run.qa_runs()

    run.post("go-recover", "/go")
    run.poll(2)
    run.finish("codex", "r-new")
    run.post("r-new", qa_verdict(QA_HEAD, "APPROVE"))
    run.poll(3)
    approve_evidence_check(run)
    run.poll()

    assert run.qa_runs() == runs
    assert _qa_heads(run) == [QA_HEAD]
    assert run.actions.handoffs == [QA_HEAD]


def _outcome(run: Harness, comment_id: str) -> str | None:
    rows = run.rows("SELECT outcome FROM handled_comments WHERE comment_id = ?", comment_id)
    return rows[0][0] if rows else None


def _alert_count(run: Harness) -> int:
    return len(run.rows("SELECT 1 FROM needs_attention WHERE reason = ?", ALERT))


def _review_count(run: Harness) -> int:
    return len(run.rows("SELECT 1 FROM jobs WHERE action = 'review'"))


def _strand_with_qa_running(tmp_path: Path) -> tuple[Harness, Job]:
    run = Harness(tmp_path, blocking())
    run.post("r1", qa_ready(QA_HEAD, body=scenarios("qa-1")), head=QA_HEAD)
    run.poll()
    run.finish("codex", "unrelated")
    for comment_id in ("a1", "a2"):
        run.post(comment_id, qa_verdict(QA_HEAD, "APPROVE"))
        run.poll()
        assert _outcome(run, comment_id) == UNREGISTERED
    qa = run.queue.claim("qa")
    assert qa is not None
    run.poll()
    return run, qa


@pytest.mark.parametrize("delayed", [False, True])
def test_recovery_waits_for_the_report_of_a_finished_qa_job(tmp_path: Path, delayed: bool) -> None:
    run, qa = _strand_with_qa_running(tmp_path)

    run.post("go-early", "/go")
    if not delayed:
        run.post("q1", qa_report(QA_HEAD, "PASS"))
    run.queue.finish(qa.id, owner="qa", handoff_comment_id="q1")
    run.poll()
    assert _outcome(run, "go-early") == "slash-go-no-target"
    assert _review_count(run) == 1
    if delayed:
        run.poll(2)
        assert (_review_count(run), _alert_count(run)) == (1, 0)
        run.post("q1", qa_report(QA_HEAD, "PASS"))
        run.poll()
    assert _outcome(run, "q1") == "qa-reported"
    assert _alert_count(run) == 1

    run.post("go-recover", "/go")
    run.poll()
    assert _outcome(run, "go-recover") == RECOVERED
    run.finish("codex", "r-new")
    run.post("r-new", qa_verdict(QA_HEAD, "APPROVE"))
    run.poll(3)
    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [QA_HEAD]
    assert _qa_heads(run) == [QA_HEAD]


def test_a_qa_run_that_opens_past_the_gate_stops_the_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _strand_with_qa(tmp_path, qa_ran=True)
    routed = run.dispatcher._require_cross_family_review

    def let_a_run_open(*args, **kwargs):
        with run.queue.connect() as connection:
            connection.execute("UPDATE qa_runs SET state = 'running'")
            connection.commit()
        return routed(*args, **kwargs)

    monkeypatch.setattr(run.dispatcher, "_require_cross_family_review", let_a_run_open)
    run.post("go-recover", "/go")
    run.poll()

    assert _outcome(run, "go-recover") == "slash-go-no-target"
    assert _review_count(run) == 1


def test_recovery_reads_a_waiting_report_first_however_late_the_poll(tmp_path: Path) -> None:
    run, qa = _strand_with_qa_running(tmp_path)
    run.post("go-early", "/go")
    run.post("q1", qa_report(QA_HEAD, "PASS"))
    run.queue.finish(qa.id, owner="qa", handoff_comment_id="q1")
    run.now[0] += blocking().timeout_minutes * 60 + 1
    run.poll()

    assert [_outcome(run, name) for name in ("go-early", "q1")] == ["slash-go-no-target", "qa-reported"]
    assert (_review_count(run), _alert_count(run)) == (1, 1)


def test_a_qa_report_that_never_lands_settles_the_run_and_the_approval(tmp_path: Path) -> None:
    run, qa = _strand_with_qa_running(tmp_path)
    timeout = blocking().timeout_minutes * 60
    run.now[0] += 2 * timeout
    run.queue.finish(qa.id, owner="qa", handoff_comment_id="q1")
    run.now[0] += timeout - 1
    run.poll()
    assert _alert_count(run) == 0
    assert run.dispatcher.qa.status(run.thread.snapshot(), QA_HEAD) == Running()

    run.now[0] += 1
    run.post("go-early", "/go")
    run.poll()
    assert _outcome(run, "go-early") == "slash-go-no-target"
    assert run.dispatcher.qa.status(run.thread.snapshot(), QA_HEAD) == EnvFailed(1)
    assert _alert_count(run) == 1

    run.post("go-recover", "/go")
    run.poll()
    assert _outcome(run, "go-recover") == RECOVERED
    run.finish("codex", "r-new")
    run.post("r-new", qa_verdict(QA_HEAD, "APPROVE"))
    run.poll(3)
    assert _qa_heads(run) == [QA_HEAD, QA_HEAD]
    run.finish("qa", "q2")
    run.post("q2", qa_report(QA_HEAD, "PASS"))
    run.poll(3)
    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [QA_HEAD]


def test_a_crash_before_qa_is_queued_replays_the_same_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _strand_with_qa(tmp_path, qa_ran=False)
    run.post("go-recover", "/go")

    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(run.dispatcher.qa, "enqueue", crash)
        with pytest.raises(KeyboardInterrupt):
            run.poll()
    assert _qa_heads(run) == []
    run.poll(2)

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'go-recover'") == [(RECOVERED,)]
    assert run.rows("SELECT count(*) FROM jobs WHERE source_comment_id = 'go-recover' AND action = 'review'") == [(1,)]
    assert _qa_heads(run) == [QA_HEAD]


def test_a_normal_registered_review_reaches_qa_with_no_alert_or_recovery(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    run.post("r1", qa_ready(QA_HEAD, body=scenarios("qa-1")), head=QA_HEAD)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", qa_verdict(QA_HEAD, "APPROVE"))
    run.poll(3)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert _qa_heads(run) == [QA_HEAD]
    assert run.rows("SELECT 1 FROM needs_attention WHERE reason = ?", ALERT) == []

    run.post("go-early", "/go")
    run.poll()
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'go-early'") == [
        ("slash-go-no-target",)
    ]
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'review'") == [(1,)]

    run.post("q1", qa_report(QA_HEAD, "PASS"))
    run.poll(3)
    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [QA_HEAD]
