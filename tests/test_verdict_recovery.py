"""An APPROVE that `orch job done` refused never approves, however its job ends."""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from lib.dispatch.core import UnregisteredCause, classify_unregistered
from lib.dispatch.transitions import write_workflow_state
from lib.queue import MAX_INVALID_HANDOFFS, Job, JobRequest, Proof
from lib.status import SQLiteStatusReader
from tests.merge_queue_support import PR, Board, sha
from tests.pool_helpers import CLAIM_PROOF
from tests.test_approver_credential import MAX, AppFlow
from tests.test_dispatcher import BRIEF, READY, VERDICT, comment, job_count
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
        f"Safe recovery: an approver should start one fresh independent review at {flow.head[:12]}. "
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
