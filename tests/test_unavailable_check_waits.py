"""A head check that cannot run leaves the finished build waiting for a later try."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import ownership
from lib.dashboard import ATTENTION_REASONS
from lib.factory_md import CheckCommand, HoldConfig
from lib.pre_ready import PreReadyResult, fault_reason
from lib.queue import (
    LOCAL_GATE_PASSED,
    LOCAL_GATE_UNAVAILABLE,
    PRE_READY_EVENTS,
    PRE_READY_FAILED,
    PRE_READY_PASSED,
    PRE_READY_UNAVAILABLE,
    JobRequest,
    SQLiteJobQueue,
    hold_repos,
    passed_detail,
    passed_head,
)
from lib.waiter import Waiter
from lib.worktrees import WorktreeError
from tests.handoff_store import env_store
from tests.merge_queue_support import Board, sha
from tests.test_dispatcher import VERDICT
from tests.test_held_base_update import _held_red
from tests.test_hold_merge_queue import APPROVER, OK, held_board
from tests.test_local_gate import (
    COMMENT,
    FEATURE,
    Box,
    _events,
    _factory_text,
    _serve_factory_md,
    _state,
    box,
    origin,
    remote_waiter,
)
from tests.test_local_gate_unavailable import _actions, _age_events, _build, _gated, _wait, _waiting

__all__ = ["box", "origin"]

HEAD = "a" * 40
MAKE_CHECK = CheckCommand("make check", 60)


def _names(db: Path, job_id: str) -> list[str]:
    return [event for event, _ in _events(db, job_id)]


def test_exit_75_from_pre_ready_waits_and_keeps_the_build(box: Box, capsys) -> None:
    box.ready(_factory_text(None, pre_ready="exit 75"), base="main")

    assert box.done() == 0

    assert f"pre_ready unavailable {COMMENT}: exit 75" in capsys.readouterr().err
    assert box.state() == ("done", COMMENT)
    assert _events(box.db, box.job.id) == [
        (PRE_READY_UNAVAILABLE, f"handoff {COMMENT}: at {box.head}: exit 75")
    ]


@pytest.mark.parametrize("command", ["exit 1", "exit 127", "kill -9 $$"])
def test_any_other_exit_still_goes_back_to_the_builder(box: Box, command: str) -> None:
    box.ready(_factory_text(None, pre_ready=command), base="main")

    assert box.done() == 1

    assert box.state() == ("running", None)
    assert _names(box.db, box.job.id) == [PRE_READY_FAILED]


def test_a_failed_clone_waits(tmp_path: Path, origin: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCH_GIT_URL_TEMPLATE", str(tmp_path / "missing" / "{repo}.git"))

    _waiter, db, job_id, log = remote_waiter(
        tmp_path, origin, _factory_text(None, pre_ready="true"), "main"
    )

    assert _state(db, job_id) == ("done", COMMENT)
    [(event, detail)] = _events(db, job_id)
    assert event == PRE_READY_UNAVAILABLE
    assert detail.startswith(f"handoff {COMMENT}: at {origin}: WorktreeError: ")
    assert any(f"pre_ready unavailable {COMMENT}: WorktreeError" in line for line in log)


def test_both_checks_are_recorded_when_the_first_is_unavailable(box: Box) -> None:
    box.ready(_factory_text(f"touch {box.base_ran}", pre_ready="exit 75"))

    assert box.done() == 0

    at = f"handoff {COMMENT}: at {box.head}"
    assert _events(box.db, box.job.id) == [
        (PRE_READY_UNAVAILABLE, f"{at}: exit 75"),
        (LOCAL_GATE_UNAVAILABLE, f"{at}: not run: pre_ready was unavailable"),
    ]
    assert not box.base_ran.exists()


def test_a_recorded_fault_is_one_redacted_line() -> None:
    fault = WorktreeError("git fetch failed: https://user:pw@example.test/x\nmore")

    assert fault_reason(fault) == "WorktreeError: git fetch failed: [redacted-url]"


def _pre_ready_waits(db: Path, head: str) -> None:
    _waiting(db, COMMENT, head)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE ci_waits SET reason = 'pre-ready-waiting'")


@pytest.mark.parametrize("fault", ["exit 75", "no clone"])
def test_retries_at_30_60_120_300_600(
    tmp_path: Path, origin: str, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    waiter, db, job_id, _log = remote_waiter(
        tmp_path, origin, _factory_text(None, pre_ready="exit 75"), "main"
    )
    _pre_ready_waits(db, origin)
    if fault == "no clone":
        monkeypatch.setenv("ORCH_WORK_ROOT", str(tmp_path / "other-work"))
        monkeypatch.setenv("ORCH_GIT_URL_TEMPLATE", str(tmp_path / "missing" / "{repo}.git"))

    for misses, delay in enumerate((30, 60, 120, 300, 600, 600, 600), start=1):
        _age_events(db, delay - 5)
        waiter.step()
        assert _names(db, job_id).count(PRE_READY_UNAVAILABLE) == misses
        _age_events(db, delay + 1)
        waiter.step()
        assert _names(db, job_id).count(PRE_READY_UNAVAILABLE) == misses + 1
    assert _state(db, job_id) == ("done", COMMENT)


@pytest.mark.parametrize("why", ["released ticket", "held repo", "neither"])
def test_no_check_is_retried_for_work_this_factory_may_not_do(tmp_path: Path, origin: str, why: str) -> None:
    waiter, db, job_id, _log = remote_waiter(
        tmp_path, origin, _factory_text(None, pre_ready="exit 75"), "main"
    )
    _pre_ready_waits(db, origin)
    with waiter.queue.connect() as connection:
        (repo, ticket) = connection.execute("SELECT repo, ticket_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if why == "released ticket":
            ownership.activate(connection, "alice", {repo: "github"}, 1.0)
            ownership.put(connection, repo, "13", slug="alice", state=ownership.RELEASED, source="feeder",
                          ticket_id=ticket, now=1.0)
        elif why == "held repo":
            hold_repos(connection, {repo: "needs a newer Factory"}, [repo])

    _age_events(db, 31)
    waiter.step()
    assert _names(db, job_id).count(PRE_READY_UNAVAILABLE) == (2 if why == "neither" else 1)


def test_a_retry_runs_only_the_check_the_ready_waits_for(tmp_path: Path, origin: str) -> None:
    gate, pre = tmp_path / "gate-ran", tmp_path / "pre-ran"
    waiter, db, job_id, _log = remote_waiter(
        tmp_path, origin, _factory_text("true", pre_ready="exit 75"), FEATURE
    )
    _pre_ready_waits(db, origin)
    _serve_factory_md(env_store(), _factory_text(f"touch {gate}", pre_ready=f"touch {pre}"))

    _age_events(db, 31)
    waiter.step()

    assert pre.exists() and not gate.exists()
    assert _events(db, job_id)[-1] == (
        PRE_READY_PASSED, passed_detail(COMMENT, origin, f"touch {pre}")
    )


def _checked(comment_id: str = "ready-1"):
    snapshot = _gated(comment_id, base="main")
    factory = replace(snapshot.factory, ci_local_gate=None, pre_ready=CheckCommand("make check", 60))
    return replace(snapshot, factory=factory)


def _built(queue: SQLiteJobQueue, comment_id: str = "ready-1") -> str:
    build = _build(queue, comment_id)
    _miss(queue, build, comment_id)
    return build


def _miss(queue: SQLiteJobQueue, job_id: str, comment_id: str = "ready-1") -> None:
    queue.record_head_check(
        job_id, event=PRE_READY_UNAVAILABLE, comment_id=comment_id, head=HEAD, reason="exit 75"
    )


def _told(queue: SQLiteJobQueue) -> list[str]:
    with queue.connect() as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT detail FROM needs_attention WHERE reason = 'check-unavailable'"
            )
        ]


@pytest.mark.job_bound
def test_the_sixth_miss_tells_the_owner_once(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup

    dispatcher, queue = setup(tmp_path)
    log: list[str] = []
    dispatcher.log = log.append
    build = _built(queue)
    for _ in range(4):
        _miss(queue, build)
    dispatcher.process(_checked())
    assert _told(queue) == []

    for _ in range(3):
        _miss(queue, build)
        dispatcher.process(_checked())

    assert _told(queue) == [
        "The check before review could not run 6 times. Factory retries every 10 minutes. "
        "Free disk or fix the tool on the machine, or change the check if it exits 75 itself. "
        "Last reason: exit 75."
    ]
    assert sum("check-unavailable" in line for line in log) == 1
    assert "check-unavailable" in ATTENTION_REASONS
    assert _actions(queue) == []

    queue.record_head_check(build, event=PRE_READY_PASSED, comment_id="ready-1", head=HEAD)
    dispatcher.process(_checked())
    assert _told(queue) == []


@pytest.mark.job_bound
def test_a_newer_ready_ends_the_message_and_an_unregistered_one_does_not(tmp_path: Path) -> None:
    from tests.test_dispatcher import READY, comment, setup

    dispatcher, queue = setup(tmp_path)
    build = _built(queue)
    for _ in range(5):
        _miss(queue, build)
    dispatcher.process(_checked())
    assert len(_told(queue)) == 1

    snapshot = _checked()
    later = comment("ready-2", READY.format(head=HEAD), author="claude-login", created_at=201)
    snapshot = replace(snapshot, comments=(*snapshot.comments, later))
    dispatcher.process(snapshot)
    assert len(_told(queue)) == 1

    queue.enqueue(
        JobRequest(
            repo="owner/repo", ticket_id="42", action="build", recipient="claude",
            source_comment_id="second", timeout_seconds=5400, detail="{}",
        ),
        dedupe_key="second",
    )
    newer = queue.claim("claude")
    assert newer is not None
    _miss(queue, newer.id, "ready-3")
    queue.finish(newer.id, owner="claude", handoff_comment_id="ready-3")
    newest = comment("ready-3", READY.format(head=HEAD), author="claude-login", created_at=202)
    for _ in range(2):
        dispatcher.process(replace(snapshot, comments=(*snapshot.comments, newest)))
    assert _told(queue) == []


@pytest.mark.job_bound
def test_a_later_pass_starts_the_review(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup

    dispatcher, queue = setup(tmp_path)
    build = _built(queue)
    dispatcher.process(_checked())
    assert _actions(queue) == []
    assert _wait(queue) == ("ready-1", "pre-ready-waiting", ["check unavailable"])

    queue.record_head_check(build, event=PRE_READY_PASSED, comment_id="ready-1", head=HEAD)
    _miss(queue, build)
    dispatcher.process(_checked())

    assert _actions(queue) == ["review"]
    assert _wait(queue) is None


@pytest.mark.job_bound
def test_a_later_failure_goes_to_the_builder_under_the_checks_own_name(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup

    dispatcher, queue = setup(tmp_path)
    build = _built(queue)
    dispatcher.process(_checked())
    queue.record_head_check(
        build, event=PRE_READY_FAILED, comment_id="ready-1", head=HEAD,
        reason="pre_ready failed: exit 1",
    )
    dispatcher.process(_checked())

    assert _actions(queue) == ["fix"]
    detail = next(job.request.detail for job in queue.outstanding() if job.request.action == "fix")
    assert "review.pre_ready failed" in detail and "exit 1" in detail


@pytest.mark.usefixtures("every_wake_reaches_grok")
@pytest.mark.parametrize("later", ["pass", "fail"])
def test_an_unchecked_base_update_carries_no_approval(tmp_path: Path, later: str) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make check", 60))
    update = board.claim("claude")
    pr.push(sha(2))
    ready = board.ready(pr, sha(2))
    board.queue.record_head_check(
        update.id, event=PRE_READY_UNAVAILABLE, comment_id=ready, head=sha(2), reason="exit 75"
    )
    board.queue.finish(update.id, owner="claude", handoff_comment_id=ready)
    for _ in range(3):
        board.poll()

    assert board.actions.merges == []
    assert board.outcome(ready) is None
    assert (board.state("42")["workflow_state"], board.state("42")["update_failures"]) == ("updating", 0)

    if later == "pass":
        board.queue.record_head_check(
            update.id, event=PRE_READY_PASSED, comment_id=ready, head=sha(2)
        )
        board.poll()
        assert board.actions.merges == [(True, sha(2))]
    else:
        board.queue.record_head_check(
            update.id, event=PRE_READY_FAILED, comment_id=ready, head=sha(2),
            reason="pre_ready failed: exit 1",
        )
        board.poll()
        assert board.actions.merges == []
        assert [job["head"] for job in board.jobs("fix")] == [sha(2)]


def test_an_unchecked_fix_of_a_held_pr_does_not_reach_the_merge_ok(tmp_path: Path) -> None:
    board, pr, _approve = _held_red(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make check", 60))
    board.actions.patch_ids = {sha(1): "a" * 40, sha(2): "a" * 40}
    fix = board.claim("claude")
    pr.push(sha(2))
    ready = board.ready(pr, sha(2))
    board.queue.record_head_check(
        fix.id, event=PRE_READY_UNAVAILABLE, comment_id=ready, head=sha(2), reason="exit 75"
    )
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=ready)
    for _ in range(3):
        board.poll()

    assert board.outcome(ready) is None
    assert board.state("42")["workflow_state"] == "fixing"

    board.queue.record_head_check(fix.id, event=PRE_READY_PASSED, comment_id=ready, head=sha(2))
    for _ in range(2):
        board.poll()
    assert board.outcome(ready) == "held-ci-fix-ready"
    assert board.state("42")["workflow_state"] == "awaiting-ok"


def _hand_over(board: Board, pr, head: str, comment_id: str, event: str | None) -> tuple[str, str]:
    """The next claude job pushes head and posts its ready, whose check ends as event."""
    job = board.claim("claude")
    if pr.head != head:
        pr.push(head)
    ready = board.ready(pr, head, comment_id)
    if event is not None:
        board.queue.record_head_check(
            job.id, event=event, comment_id=ready, head=head,
            reason=None if event == PRE_READY_PASSED else "exit 75",
            command=MAKE_CHECK.command if event == PRE_READY_PASSED else None,
        )
    board.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
    return job.id, ready


def _passes(board: Board, job_id: str, ready: str, head: str) -> None:
    board.queue.record_head_check(
        job_id, event=PRE_READY_PASSED, comment_id=ready, head=head, command=MAKE_CHECK.command
    )


def test_an_ok_does_not_merge_a_later_fix_whose_check_could_not_run(tmp_path: Path) -> None:
    board = held_board(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, pre_ready=MAKE_CHECK)
    board.actions.patch_ids = {sha(n): "a" * 40 for n in (1, 2, 3)}
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    _hand_over(board, pr, sha(1), "r1", PRE_READY_PASSED)
    board.poll()
    board.finish("codex")
    pr.ci[sha(1)] = "failure"
    approve = board.approve(pr)
    board.poll()
    assert board.outcome(approve) == "approve-ci-red-fix"

    pr.changed_files = ("src/view/Button.tsx",)
    _hand_over(board, pr, sha(2), "r2", PRE_READY_PASSED)
    board.poll()
    board.poll()
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    assert board.outcome("r2") is None

    pr.ci[sha(2)] = "failure"
    board.poll()
    fix, ready = _hand_over(board, pr, sha(3), "r3", PRE_READY_UNAVAILABLE)
    board.poll()
    board.post(pr, "ok-3", OK.format(head=sha(3)), APPROVER)
    for _ in range(3):
        board.poll()
    assert board.actions.merges == []
    assert board.outcome(ready) is None

    _passes(board, fix, ready, sha(3))
    for _ in range(3):
        board.poll()
        if board.actions.merges:
            break
        if board.state("42")["workflow_state"] == "awaiting-ok":
            board.post(pr, f"ok-{board.now[0]}", OK.format(head=sha(3)), APPROVER)
    assert board.actions.merges == [(True, sha(3))]


def _second_builder_job(board: Board) -> None:
    board.queue.enqueue(
        JobRequest(
            repo="owner/repo", ticket_id="42", action="build", recipient="claude",
            source_comment_id="second", timeout_seconds=5400, detail="{}",
        ),
        dedupe_key="second",
    )


def _queued(tmp_path: Path, *, check: str = "make check"):
    """42 is approved at sha(1) and its merge waits for CI."""
    board = Board(tmp_path, ship="merge")
    board.factory = replace(board.factory, pre_ready=CheckCommand(check, 60))
    board.actions.patch_ids = {sha(1): "a" * 40, sha(2): "a" * 40}
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    _hand_over(board, pr, sha(1), "r1", PRE_READY_PASSED)
    board.poll()
    board.finish("codex")
    pr.mergeable, pr.mergeable_state = None, None
    board.approve(pr)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    _second_builder_job(board)
    return board, pr


@pytest.mark.parametrize("cap", [3, 1])
def test_the_merge_queue_waits_for_an_unproven_head(tmp_path: Path, cap: int) -> None:
    board, pr = _queued(tmp_path)
    board.factory = replace(board.factory, rounds_high=cap)
    job, ready = _hand_over(board, pr, sha(2), "r2", PRE_READY_UNAVAILABLE)
    for _ in range(3):
        board.poll()

    assert board.actions.merges == []
    assert board.outcome(ready) is None
    assert board.state("42")["workflow_state"] == "merge-queue"
    with board.queue.connect() as connection:
        assert connection.execute("SELECT reason FROM merge_queue_observations").fetchone()[0] == "head-check"
        assert connection.execute("SELECT reason FROM ci_waits").fetchone()[0] == "pre-ready-waiting"

    _passes(board, job, ready, sha(2))
    board.poll()
    # A new ready of a queued PR is reviewed again while rounds are left.
    if cap == 3:
        assert [review["head"] for review in board.jobs("review")] == [sha(1), sha(2)]
    else:
        assert board.outcome(ready) == "ready-after-cap"
        assert board.actions.merges == [(True, sha(2))]


def test_another_pr_merges_past_a_queue_head_whose_check_waits(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    _hand_over(board, pr, sha(2), "r2", PRE_READY_UNAVAILABLE)
    board.poll()
    other = board.open("43", sha(5))
    board.build_and_approve(other)
    for _ in range(2):
        board.poll()

    assert board.actions.merges == [(True, sha(5))]


@pytest.mark.parametrize("retry", ["pass", "fail"])
def test_a_repeated_ready_at_the_approved_queue_head_is_still_retried(tmp_path: Path, retry: str) -> None:
    board, pr = _queued(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make other", 60))
    job, ready = _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(3):
        board.poll()
    assert board.actions.merges == []
    assert board.outcome(ready) is None

    if retry == "pass":
        _passes(board, job, ready, sha(1))
        board.poll()
        assert board.outcome(ready) == "ready-already-shipped"
        assert board.actions.merges == [(True, sha(1))]
    else:
        board.queue.record_head_check(
            job, event=PRE_READY_FAILED, comment_id=ready, head=sha(1), reason="pre_ready failed: exit 1"
        )
        board.poll()
        assert board.actions.merges == []
        assert [fix["head"] for fix in board.jobs("fix")] == [sha(1)]


def _in_review(tmp_path: Path):
    """r1 passed at sha(1) and its review runs when r2 arrives at the same head, unchecked."""
    board = Board(tmp_path, ship="merge")
    board.factory = replace(board.factory, pre_ready=MAKE_CHECK)
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    _hand_over(board, pr, sha(1), "r1", PRE_READY_PASSED)
    board.poll()
    _second_builder_job(board)
    return board, pr


def test_a_pass_at_the_same_head_proves_a_repeated_ready(tmp_path: Path) -> None:
    board, pr = _in_review(tmp_path)
    _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    board.finish("codex")
    board.approve(pr)
    for _ in range(3):
        board.poll()

    assert board.actions.merges == [(True, sha(1))]


@pytest.mark.parametrize("retry", ["pass", "fail"])
def test_an_approve_does_not_end_the_wait_of_a_changed_check(tmp_path: Path, retry: str) -> None:
    board, pr = _in_review(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make other", 60))
    job, ready = _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    board.finish("codex")
    board.approve(pr)
    for _ in range(3):
        board.poll()
    assert board.actions.merges == []
    assert board.outcome(ready) is None
    assert _wait(board.queue) == ("r2", "pre-ready-waiting", ["check unavailable"])

    if retry == "pass":
        _passes(board, job, ready, sha(1))
        board.poll()
        assert board.actions.merges == [(True, sha(1))]
    else:
        board.queue.record_head_check(
            job, event=PRE_READY_FAILED, comment_id=ready, head=sha(1), reason="pre_ready failed: exit 1"
        )
        for _ in range(2):
            board.poll()
        assert board.actions.merges == []
        assert [fix["head"] for fix in board.jobs("fix")] == [sha(1)]


def test_a_revise_still_ends_the_wait_of_the_ready_it_answers(tmp_path: Path) -> None:
    board, pr = _in_review(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make other", 60))
    _job, ready = _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    board.finish("codex")
    board.revise(pr, "1/3")
    for _ in range(3):
        board.poll()

    assert board.outcome(ready) == "stale-ready-verdict"
    assert len(board.jobs("fix")) == 1


@pytest.mark.job_bound
def test_tries_that_break_off_count_as_misses(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup

    dispatcher, queue = setup(tmp_path)
    build = _built(queue)
    dispatcher.process(_checked())
    for tried in range(1, 6):
        with queue.connect() as connection:
            newest = connection.execute("SELECT MAX(id) FROM job_events").fetchone()[0]
        assert queue.reserve_gate_retry(
            build, comment_id="ready-1", head=HEAD, expected_newest_event_id=newest, events=PRE_READY_EVENTS
        )
        dispatcher.process(_checked())
        assert _told(queue) == [], f"try {tried} may still run"
        with queue.connect() as connection:
            connection.execute("UPDATE job_events SET recorded_at = ?", (queue.now() - 601,))
        dispatcher.process(_checked())

    [told] = _told(queue)
    assert told.startswith("The check before review could not run 6 times. ")
    assert told.endswith("Last reason: the try broke off before it had a result.")


def test_a_try_that_broke_off_lengthens_the_next_wait(tmp_path: Path, origin: str) -> None:
    waiter, db, job_id, _log = remote_waiter(
        tmp_path, origin, _factory_text(None, pre_ready="exit 75"), "main"
    )
    _pre_ready_waits(db, origin)
    with waiter.queue.connect() as connection:
        newest = connection.execute("SELECT MAX(id) FROM job_events").fetchone()[0]
    assert waiter.queue.reserve_gate_retry(
        job_id, comment_id=COMMENT, head=origin, expected_newest_event_id=newest, events=PRE_READY_EVENTS
    )
    _age_events(db, 601)
    waiter.step()
    assert _names(db, job_id).count(PRE_READY_UNAVAILABLE) == 2

    _age_events(db, 119)
    waiter.step()
    assert _names(db, job_id).count(PRE_READY_UNAVAILABLE) == 2
    _age_events(db, 121)
    waiter.step()
    assert _names(db, job_id).count(PRE_READY_UNAVAILABLE) == 3


def test_a_step_retries_one_check_and_then_claims(tmp_path: Path, origin: str) -> None:
    from tests.test_waiter import enqueue

    ran = tmp_path / "ran"
    waiter, db, job_id, _log = remote_waiter(
        tmp_path, origin, _factory_text(None, pre_ready="exit 75"), "main"
    )
    _pre_ready_waits(db, origin)
    for ticket in ("43", "44"):
        other = enqueue(waiter.queue, ticket, repo="owner/repo", ticket_id=ticket)
        waiter.queue.record_head_check(
            other, event=PRE_READY_UNAVAILABLE, comment_id=f"c{ticket}", head=origin, reason="exit 75"
        )
        with sqlite3.connect(db) as connection:
            connection.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (other,))
            connection.execute(
                "INSERT INTO ci_waits VALUES ('owner/repo', ?, ?, ?, 'pre-ready-waiting', '[]', 0, 1)",
                (ticket, f"c{ticket}", origin),
            )
    _age_events(db, 700)
    _serve_factory_md(env_store(), _factory_text(None, pre_ready=f"echo run >> {ran}; exit 75"))
    queued = enqueue(waiter.queue, "b", repo="owner/repo")

    waiter.step()
    assert ran.read_text().splitlines() == ["run"]
    assert _state(db, queued)[0] == "running"

    waiter.step()
    waiter.step()
    waiter.step()
    assert ran.read_text().splitlines() == ["run"] * 3


@pytest.mark.job_bound
def test_an_unread_pr_does_not_clear_the_message(tmp_path: Path) -> None:
    from tests.test_dispatcher import setup

    dispatcher, queue = setup(tmp_path)
    log: list[str] = []
    dispatcher.log = log.append
    build = _built(queue)
    for _ in range(5):
        _miss(queue, build)
    dispatcher.process(_checked())
    assert len(_told(queue)) == 1

    def unread(_ticket):
        raise RuntimeError("not read")

    dispatcher._fresh_ticket = unread
    dispatcher.process(replace(_checked(), current_head="b" * 40))
    assert len(_told(queue)) == 1
    dispatcher.process(_checked())
    assert sum("check-unavailable" in line for line in log) == 1

    queue.record_head_check(
        build, event=PRE_READY_FAILED, comment_id="ready-1", head=HEAD, reason="pre_ready failed: exit 1"
    )
    dispatcher.process(_checked())
    assert _told(queue) == []


def test_a_pass_names_the_check_it_ran(box: Box) -> None:
    box.ready(_factory_text(None, pre_ready="true"), base="main")

    assert box.done() == 0

    [(event, detail)] = _events(box.db, box.job.id)
    assert (event, detail) == (PRE_READY_PASSED, passed_detail(COMMENT, box.head, "true"))
    assert passed_head(detail) == box.head
    assert detail != passed_detail(COMMENT, box.head, "false")


def _retry(board: Board, outcome: str, *, after: float = 601) -> list[tuple[str, str]]:
    """The waiter's next retry of a waiting check ends as outcome; what it ran, as (check, head)."""
    board.now[0] += after
    ran: list[tuple[str, str]] = []

    def rerun(_job_id: str, _repo: str, name: str, head: str):
        ran.append((name, head))
        reason = {"passed": "exit 0", "failed": "exit 1", "unavailable": "exit 75"}[outcome]
        return PreReadyResult(outcome, reason, "", head), MAKE_CHECK.command

    Waiter._retry_waiting_gates(
        SimpleNamespace(queue=board.queue, recipient="claude", log=board.log.append, _rerun_head_check=rerun)
    )
    return ran


def _on_a_base_without_ci(board: Board) -> None:
    snapshot = board.snapshot
    board.snapshot = lambda pr, **kwargs: replace(snapshot(pr, **kwargs), pr_base="main")
    board.factory = replace(board.factory, ci_branches=("release",))


def _carried_unproven(tmp_path: Path):
    """An update whose local_gate could not run carried its approval, then a hold
    kept the PR in the queue: the rows a dispatcher that did not wait for it leaves."""
    board = Board(tmp_path, hold=HoldConfig(approver=APPROVER, paths=("src/**/*.tsx",)))
    _on_a_base_without_ci(board)
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    build = board.claim("claude")
    board.ready(pr, sha(1), "r1")
    board.queue.record_head_check(build.id, event=LOCAL_GATE_PASSED, comment_id="r1", head=sha(1))
    board.queue.finish(build.id, owner="claude", handoff_comment_id="r1")
    board.poll()
    board.finish("codex")
    pr.conflict()
    board.approve(pr)
    board.poll()
    update = board.claim("claude")
    assert update.request.action == "update-from-main"
    pr.push(sha(2))
    pr.changed_files = ("src/view/Button.tsx",)
    board.ready(pr, sha(2), "r2")
    board.queue.record_head_check(
        update.id, event=LOCAL_GATE_UNAVAILABLE, comment_id="r2", head=sha(2), reason="exit 75"
    )
    board.queue.finish(update.id, owner="claude", handoff_comment_id="r2")
    board.poll()
    assert board.outcome("r2") == f"approval-carried:{sha(1)[:12]}->{sha(2)[:12]}"
    assert board.state("42")["approved_head"] == sha(2)
    assert _wait(board.queue) is None
    board.factory = replace(board.factory, ci_local_gate=MAKE_CHECK)
    return board, pr, "r2", ("local_gate", sha(2))


def _shipped_unproven(tmp_path: Path):
    """r2 repeats the approved queue head and was handled before its check decided."""
    board, pr = _queued(tmp_path)
    board.factory = replace(board.factory, pre_ready=None)
    _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    board.poll()
    assert board.outcome("r2") == "ready-already-shipped"
    assert _wait(board.queue) is None
    board.factory = replace(board.factory, pre_ready=CheckCommand("make other", 60))
    pr.mergeable, pr.mergeable_state = True, "clean"
    return board, pr, "r2", ("pre_ready", sha(1))


def _blocked_unproven(tmp_path: Path, *, failed_first: bool = False):
    """r2 waits, a BLOCKED ends it, and the review after the approver's go APPROVEs."""
    board, pr = _in_review(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make other", 60))
    job, ready = _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    board.poll()
    assert _wait(board.queue) == ("r2", "pre-ready-waiting", ["check unavailable"])
    board.finish("codex")
    blocked = VERDICT.format(round="1/3", head=sha(1), verdict="BLOCKED", risk="high")
    board.post(pr, "blocked-1", blocked, "codex-login")
    board.poll()
    if failed_first:
        board.queue.record_head_check(
            job, event=PRE_READY_FAILED, comment_id=ready, head=sha(1), reason="pre_ready failed: exit 1"
        )
    board.go(pr, "go-again")
    board.dispatcher.process(board.snapshot(pr))  # a blocked ticket is read once its PR changed
    assert board.outcome(ready) == "blocked-ready"
    assert board.state("42")["workflow_state"] == "review"
    board.finish("codex")
    board.approve(pr)
    return board, pr, ready, ("pre_ready", sha(1))


def _release(board: Board, pr, head: str) -> None:
    """A path hold ends only with the approver's ok."""
    if pr.changed_files:
        board.post(pr, "ok-release", OK.format(head=head), APPROVER)


HANDLED_UNPROVEN = pytest.mark.parametrize(
    "handled", [_carried_unproven, _shipped_unproven, _blocked_unproven]
)


@HANDLED_UNPROVEN
def test_a_handled_ready_whose_check_never_ran_is_retried(tmp_path: Path, handled) -> None:
    board, pr, ready, check = handled(tmp_path)
    outcome = board.outcome(ready)
    for _ in range(3):
        board.poll()
    wait = _wait(board.queue)
    assert wait is not None and wait[0] == ready
    with board.queue.connect() as connection:
        since = connection.execute("SELECT since FROM ci_waits").fetchone()[0]

    for _ in range(7):
        assert _retry(board, "unavailable") == [check]
        for _ in range(2):
            board.poll()
    assert board.actions.merges == []
    assert len(_told(board.queue)) == 1
    assert sum("check-unavailable" in line for line in board.log) == 1
    with board.queue.connect() as connection:
        assert connection.execute("SELECT since FROM ci_waits").fetchone()[0] == since

    assert _retry(board, "passed") == [check]
    _release(board, pr, check[1])
    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, check[1])]
    assert board.outcome(ready) == outcome
    assert (_wait(board.queue), _told(board.queue)) == (None, [])
    assert board.jobs("fix") == []


@HANDLED_UNPROVEN
def test_the_wait_of_a_handled_ready_ends_while_its_pr_still_waits(tmp_path: Path, handled) -> None:
    board, pr, _ready, check = handled(tmp_path)
    board.poll()
    for _ in range(6):
        _retry(board, "unavailable")
    board.poll()
    assert len(_told(board.queue)) == 1

    assert _retry(board, "passed") == [check]
    pr.mergeable, pr.mergeable_state = None, None
    for _ in range(2):
        board.poll()
    assert (_wait(board.queue), _told(board.queue)) == (None, [])
    assert _retry(board, "passed") == []


@pytest.mark.parametrize("held", [True, False])
def test_a_gate_retry_that_fails_in_the_queue_is_shown_on_a_held_pr_and_else_fixed(
    tmp_path: Path, held: bool
) -> None:
    board, _pr, _ready, check = _carried_unproven(tmp_path)
    if not held:
        board.factory = replace(board.factory, hold=None)
    board.poll()
    assert _retry(board, "failed") == [check]
    for _ in range(4):
        board.poll()

    assert board.actions.merges == []
    assert [fix["head"] for fix in board.jobs("fix")] == ([] if held else [sha(2)])
    assert _retry(board, "passed") == []
    with board.queue.connect() as connection:
        shown = [row[0] for row in connection.execute(
            "SELECT detail FROM needs_attention WHERE reason = 'ci-stale'"
        )]
    failure = f"ci.local_gate failed at {sha(2)[:12]}: local_gate failed: exit 1"
    assert shown == ([failure] if held else [])


@pytest.mark.parametrize("handled", [_shipped_unproven, _blocked_unproven])
def test_a_retry_that_fails_on_a_handled_ready_brings_one_fix(tmp_path: Path, handled) -> None:
    board, pr, ready, check = handled(tmp_path)
    board.poll()
    assert _retry(board, "failed") == [check]
    for _ in range(4):
        board.poll()

    assert board.actions.merges == []
    assert [(fix["head"], fix["source_comment_id"]) for fix in board.jobs("fix")] == [(check[1], ready)]
    assert board.outcome(ready) == "queued-ci-fix"
    assert _wait(board.queue) is None
    assert _retry(board, "passed") == []

    fix = board.claim("claude")
    pr.push(sha(9))
    fixed = board.ready(pr, sha(9), "r9")
    event = PRE_READY_PASSED if check[0] == "pre_ready" else LOCAL_GATE_PASSED
    board.queue.record_head_check(fix.id, event=event, comment_id=fixed, head=sha(9))
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=fixed)
    for _ in range(3):
        board.poll()
    assert board.actions.merges == []
    assert board.jobs("review")[-1]["head"] == sha(9)


def test_a_retry_that_fails_past_the_cap_is_shown_once(tmp_path: Path) -> None:
    board, _pr, ready, check = _shipped_unproven(tmp_path)
    board.factory = replace(board.factory, rounds_high=1)
    board.poll()
    assert _retry(board, "failed") == [check]
    for _ in range(4):
        board.poll()

    assert (board.actions.merges, board.jobs("fix")) == ([], [])
    assert board.outcome(ready) == "ready-after-cap"
    assert sum("ready-after-cap" in line for line in board.log) == 1
    with board.queue.connect() as connection:
        reasons = [row[0] for row in connection.execute("SELECT reason FROM needs_attention")]
        assert connection.execute("SELECT reason FROM merge_queue_observations").fetchone()[0] == "head-check"
    assert "ready-after-cap" in reasons


def test_a_check_that_failed_before_a_blocked_ended_its_ready_brings_a_fix(tmp_path: Path) -> None:
    board, _pr, ready, _check = _blocked_unproven(tmp_path, failed_first=True)
    for _ in range(4):
        board.poll()

    assert board.actions.merges == []
    assert [fix["head"] for fix in board.jobs("fix")] == [sha(1)]
    assert board.outcome(ready) == "queued-ci-fix"


def test_a_newer_ready_ends_the_wait_of_a_handled_one(tmp_path: Path) -> None:
    board, pr, ready, _check = _shipped_unproven(tmp_path)
    board.poll()
    waiting = _wait(board.queue)
    assert waiting is not None and waiting[0] == ready
    board.queue.enqueue(
        JobRequest(
            repo="owner/repo", ticket_id="42", action="build", recipient="claude",
            source_comment_id="third", timeout_seconds=5400, detail="{}",
        ),
        dedupe_key="third",
    )
    _hand_over(board, pr, sha(1), "r3", None)
    board.poll()

    assert _wait(board.queue) is None


def test_the_queue_goes_on_with_the_readys_own_tries_of_the_gate(tmp_path: Path) -> None:
    board, _pr, ready, check = _carried_unproven(tmp_path)
    for _ in range(3):
        board.poll()
        assert _retry(board, "unavailable") == [check]
    with board.queue.connect() as connection:
        details = [row[0] for row in connection.execute(
            "SELECT detail FROM job_events WHERE event = ?", (LOCAL_GATE_UNAVAILABLE,)
        )]
        assert connection.execute("SELECT reason FROM merge_queue_observations").fetchone()[0] == "local-gate"
    assert details == [f"handoff {ready}: at {sha(2)}: exit 75"] * 4


def test_a_gate_that_never_runs_needs_attention_once(tmp_path: Path) -> None:
    board, _pr, _ready, _check = _carried_unproven(tmp_path)
    board.poll()
    for _ in range(14):
        _retry(board, "unavailable")
        board.poll()
    with board.queue.connect() as connection:
        reasons = [row[0] for row in connection.execute(
            "SELECT reason FROM needs_attention WHERE reason IN ('ci-stale', 'check-unavailable')"
        )]
    assert reasons == ["check-unavailable"]


def test_a_wait_no_waiter_retries_needs_attention(tmp_path: Path) -> None:
    board, pr = _in_review(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make other", 60))
    _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    board.poll()
    board.poll()
    board.now[0] += 7300
    board.poll()
    with board.queue.connect() as connection:
        rows = [tuple(row) for row in connection.execute(
            "SELECT reason, detail FROM needs_attention WHERE reason IN ('ci-stale', 'check-unavailable')"
        )]
    assert rows == [("ci-stale", f"CI pre-ready-waiting on {sha(1)[:12]} for 2.0 hours with no progress")]


def test_a_pass_from_required_ci_proves_a_repeated_ready_too(tmp_path: Path) -> None:
    board, pr = _in_review(tmp_path)
    reason = "not run, required CI passed: ci"
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE job_events SET detail = detail || ? WHERE event = ?", (f": {reason}", PRE_READY_PASSED)
        )
        assert passed_head(connection.execute(
            "SELECT detail FROM job_events WHERE event = ?", (PRE_READY_PASSED,)
        ).fetchone()[0]) == sha(1)
    _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    board.finish("codex")
    board.approve(pr)
    for _ in range(3):
        board.poll()

    assert board.actions.merges == [(True, sha(1))]


def test_an_unavailable_check_is_no_proof_for_a_ship(tmp_path: Path) -> None:
    board, pr = _in_review(tmp_path)
    _hand_over(board, pr, sha(1), "r2", PRE_READY_UNAVAILABLE)
    unmet = board.dispatcher._pre_ready_unmet
    assert not unmet(board.snapshot(pr), sha(1))
    with board.queue.connect() as connection:
        connection.execute("DELETE FROM job_events WHERE event = ?", (PRE_READY_PASSED,))
    assert unmet(board.snapshot(pr), sha(1))
