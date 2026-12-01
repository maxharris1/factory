"""#130: an approved PR that conflicts with base gets a Claude
update-from-main job. A trivial update keeps the approval and merges; any
other update goes back to cross-family review; two failed updates stop and
ask Max."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.brief import brief_kind
from lib.device_monitor import DeviceMonitor
from lib.device_pool import DevicePool
from lib.dispatch.core import DispatcherBase
from lib.dispatch.types import CIChange, CIResult, ci_fresh
from lib.factory_md import CheckCommand
from lib.github_actions import _comment
from lib.pre_ready import run as run_pre_ready
from lib.queue import PRE_READY_FAILED, _job
from lib.update_check import UpdateClass, UpdateScope, classify
from tests.merge_queue_support import Board, sha
from tests.test_update_check import Repo
from tests.test_dispatcher import READY
from tests.test_remote_start import FakeTransport, config_of, machines_file


pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")
REGISTRATION = DispatcherBase._registration


def conflicted(tmp_path: Path, **options) -> tuple[Board, object, str]:
    board = Board(tmp_path, **options)
    pr = board.open("42", sha(1))
    approve = board.build_and_approve(pr, mergeable=False)
    return board, pr, approve


def test_a_conflicting_queue_head_gets_one_update_job(tmp_path: Path) -> None:
    board, pr, approve = conflicted(tmp_path)

    [job] = board.jobs("update-from-main")
    assert job["recipient"] == "claude"
    assert job["head"] == sha(1)
    assert job["source_comment_id"] == approve
    assert job["state"] == "queued"
    detail = json.loads(job["detail"])
    assert detail["round"] == "1/3"
    assert detail["base_branch"] == "main"
    assert brief_kind(_job(job, board.queue.connect())) == "merge-only"
    row = board.state("42")
    assert row["workflow_state"] == "updating"
    assert row["update_from_head"] == sha(1)
    assert board.actions.states[-1] == "updating"

    board.poll()
    board.poll()
    assert len(board.jobs("update-from-main")) == 1


def test_a_behind_queue_head_is_updated_too(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.mergeable, pr.mergeable_state = True, "behind"
    board.poll()
    assert len(board.jobs("update-from-main")) == 1


def test_trivial_update_carries_the_approval_and_merges(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2))
    ready = board.ready(pr, sha(2))
    board.poll()

    assert board.outcome(ready) == f"approval-carried:{sha(1)[:12]}->{sha(2)[:12]}"
    assert board.classified == [("owner/repo", "main", sha(1), sha(2))]
    assert [job["action"] for job in board.jobs("review")] == ["review"]
    assert board.actions.merges == [(True, sha(2))]
    row = board.state("42")
    assert row["workflow_state"] == "merged"
    assert row["approved_head"] == sha(2)
    [wake] = board.wakes("done")
    assert wake["outcome"] == "merged"


def test_trivial_update_waits_for_green_ci_before_it_is_classified(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2), ci="pending")
    ready = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready) is None
    assert board.classified == []

    pr.ci[sha(2)] = "success"
    board.poll()
    assert board.outcome(ready).startswith("approval-carried:")
    assert board.actions.merges == [(True, sha(2))]


def test_non_trivial_update_is_re_reviewed_at_the_approved_round(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.verdict = UpdateClass(False, "a conflict hunk was not resolved to exactly one side")
    board.finish("claude")
    pr.push(sha(2))
    ready = board.ready(pr, sha(2))
    board.poll()

    assert board.outcome(ready) == "queued-review"
    review = board.jobs("review")[-1]
    assert review["recipient"] == "codex"
    assert review["head"] == sha(2)
    assert json.loads(review["detail"])["round"] == "1/3"
    row = board.state("42")
    assert row["workflow_state"] == "review"
    assert row["approved_head"] is None
    board.poll()
    assert board.actions.merges == []

    board.finish("codex")
    approve = board.approve(pr, "1/3", comment_id="approve-again")
    board.poll()
    assert board.outcome(approve) == "merge-queue"
    assert board.actions.merges == [(True, sha(2))]
    assert board.state("42")["workflow_state"] == "merged"


def test_no_update_check_fails_closed_to_re_review(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path, classifier=False)
    board.finish("claude")
    pr.push(sha(2))
    ready = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready) == "queued-review"
    assert board.actions.merges == []


def test_a_raising_update_check_fails_closed_to_re_review(tmp_path: Path) -> None:
    def broken(*args):
        raise RuntimeError("clone unavailable")

    board, pr, _approve = conflicted(tmp_path, classifier=broken)
    board.finish("claude")
    pr.push(sha(2))
    ready = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready) == "queued-review"


def test_red_ci_on_the_update_goes_to_a_ci_fix_and_leaves_the_queue(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2), ci="failure")
    ready = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready) == "queued-ci-fix"
    assert board.classified == []
    row = board.state("42")
    assert row["workflow_state"] == "fixing"
    assert row["approved_head"] is None


def test_two_failed_update_jobs_stop_and_ask_max(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.fail("claude")
    board.poll()
    row = board.state("42")
    assert row["update_failures"] == 1
    assert row["stuck"] == 0
    assert row["workflow_state"] == "merge-queue"
    board.poll()
    row = board.state("42")
    second = board.jobs("update-from-main")
    assert len(second) == 2
    assert second[-1]["state"] == "queued"
    assert row["workflow_state"] == "updating"

    board.fail("claude")
    board.poll()
    row = board.state("42")
    assert row["stuck"] == 1
    assert row["stuck_reason"] == "update-failed-2"
    stuck = [job for job in board.jobs("stuck") if job["recipient"] == "grok"]
    assert len(stuck) == 1
    assert "ask Max" in json.loads(stuck[0]["detail"])["detail"]

    for _ in range(3):
        board.poll()
    assert len(board.jobs("update-from-main")) == 2
    assert [job["attempt"] for job in board.jobs("update-from-main")] == [1, 1]


def test_a_ready_that_still_conflicts_counts_as_a_failed_update(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2), state="dirty")
    first = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(first) == "update-failed-1"
    assert board.state("42")["update_failures"] == 1
    assert len(board.jobs("update-from-main")) == 2

    board.finish("claude")
    pr.push(sha(3), state="dirty")
    second = board.ready(pr, sha(3))
    board.poll()
    assert board.outcome(second) == "stuck-update-failed-2"
    assert board.state("42")["stuck_reason"] == "update-failed-2"
    assert len(board.jobs("update-from-main")) == 2


def test_a_conflict_from_a_later_merge_is_not_a_failed_update(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    younger = board.open("50", sha(50))
    board.build_and_approve(pr, mergeable=None)
    board.build_and_approve(younger, mergeable=None)
    pr.conflict()
    board.poll()
    board.finish("claude")
    pr.push(sha(2), ci="pending")
    ready = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready) is None

    younger.mergeable, younger.mergeable_state = True, "clean"
    board.poll()
    assert board.actions.merges == [(True, sha(50))]
    pr.conflict()
    board.poll()

    assert board.outcome(ready) == "update-conflicts-anew"
    row = board.state("42")
    assert (row["stuck"], row["update_failures"]) == (0, 0)
    assert row["workflow_state"] == "updating"
    assert [job["head"] for job in board.jobs("update-from-main")] == [sha(1), sha(2)]


def stale_after_base_workflow(board: Board) -> CIResult:
    return CIResult("pending", stale=(CIChange("base-workflow", board.now[0]),))


def transitions(board: Board, number: str) -> list[tuple[str | None, str, str]]:
    with board.queue.connect() as connection:
        return [
            (row["from_state"], row["to_state"], row["source"])
            for row in connection.execute(
                "SELECT from_state, to_state, source FROM ticket_transitions "
                "WHERE ticket_id = ? ORDER BY id",
                (number,),
            )
        ]


def test_an_update_stale_after_a_main_workflow_change_queues_one_more_update(
    tmp_path: Path,
) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = stale_after_base_workflow(board)
    ready = board.ready(pr, sha(2))
    board.poll()

    assert board.outcome(ready) == "update-base-workflow-anew"
    row = board.state("42")
    assert (row["stuck"], row["update_failures"]) == (0, 0)
    assert row["approved_head"] == sha(1)
    assert row["workflow_state"] == "updating"
    jobs = board.jobs("update-from-main")
    assert [job["head"] for job in jobs] == [sha(1), sha(2)]
    assert "changed a CI workflow" in jobs[-1]["detail"]
    assert transitions(board, "42")[-2:] == [
        ("updating", "merge-queue", "update-base-workflow-anew"),
        ("merge-queue", "updating", "update-queued"),
    ]

    for _ in range(3):
        board.poll()
    assert board.jobs("update-from-main") == jobs

    board.finish("claude")
    pr.push(sha(3))
    board.ready(pr, sha(3))
    board.poll()
    assert board.actions.merges == [(True, sha(3))]
    assert board.state("42")["workflow_state"] == "merged"


def ci_waits(board: Board, number: str) -> list[tuple[str, str, str]]:
    with board.queue.connect() as connection:
        return [
            (row["reason"], row["head"], row["comment_id"])
            for row in connection.execute(
                "SELECT reason, head, comment_id FROM ci_waits WHERE ticket_id = ?", (number,)
            )
        ]


def test_an_update_stale_after_a_main_workflow_change_shows_its_ci_wait_until_fresh(
    tmp_path: Path,
) -> None:
    board, pr, approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = stale_after_base_workflow(board)
    board.ready(pr, sha(2))
    board.poll()

    assert ci_waits(board, "42") == [("ci-behind-base-workflow", sha(2), approve)]
    for _ in range(3):
        board.poll()
    assert ci_waits(board, "42") == [("ci-behind-base-workflow", sha(2), approve)]

    board.finish("claude")
    pr.push(sha(3), ci="pending")
    ready = board.ready(pr, sha(3))
    board.poll()
    assert ci_waits(board, "42") == [("ci-pending", sha(3), ready)]

    pr.ci[sha(3)] = "success"
    board.poll()
    assert board.actions.merges == [(True, sha(3))]
    assert ci_waits(board, "42") == []


def test_a_queue_ci_wait_never_replaces_a_readys_own_ci_wait(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = stale_after_base_workflow(board)
    ready = board.ready(pr, sha(2))
    board.poll()
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE ci_waits SET reason = 'ci-pending', comment_id = ? WHERE ticket_id = '42'",
            (ready,),
        )

    board.poll()

    assert ci_waits(board, "42") == [("ci-pending", sha(2), ready)]


def test_a_stalled_update_on_a_stale_base_workflow_unsticks_on_the_next_poll(
    tmp_path: Path,
) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2), ci="pending")
    ready = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready) is None
    row = board.state("42")
    assert (row["workflow_state"], row["stuck"]) == ("updating", 0)

    pr.ci[sha(2)] = stale_after_base_workflow(board)
    board.poll()

    assert board.outcome(ready) == "update-base-workflow-anew"
    assert board.state("42")["workflow_state"] == "updating"
    assert [job["head"] for job in board.jobs("update-from-main")] == [sha(1), sha(2)]


def published_states(board: Board) -> dict[str, list[str]]:
    published: dict[str, list[str]] = {}
    write = board.actions.set_state

    def set_state(ticket, state: str) -> None:
        write(ticket, state)
        published.setdefault(ticket.ticket_id, []).append(state)

    board.actions.set_state = set_state
    return published


def after_next_fresh_read(board: Board, number: str, change) -> None:
    read = board.fresh_ticket
    pending = [change]

    def fresh_ticket(ref):
        ticket = read(ref)
        if ref.ticket_id == number and pending:
            pending.pop()()
        return ticket

    board.fresh_ticket = fresh_ticket


def test_an_update_stale_then_red_before_the_queue_reads_it_gets_its_ci_fix(
    tmp_path: Path,
) -> None:
    board, pr, _approve = conflicted(tmp_path)
    published = published_states(board)
    board.finish("claude")
    pr.push(sha(2))
    pr.ci[sha(2)] = stale_after_base_workflow(board)
    ready = board.ready(pr, sha(2))
    after_next_fresh_read(board, "42", lambda: pr.ci.update({sha(2): "failure"}))
    board.poll()

    assert board.outcome(ready) == "update-base-workflow-anew"
    assert published["42"][-1] == board.state("42")["workflow_state"] == "merge-queue"

    for _ in range(4):
        board.poll()
        assert published["42"][-1] == board.state("42")["workflow_state"]

    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("fixing", None)
    assert [job["head"] for job in board.jobs("update-from-main")] == [sha(1)]
    [fix] = board.jobs("fix")
    assert fix["head"] == sha(2)


def test_an_update_stale_then_red_at_a_head_its_approval_covers_gets_its_ci_fix(
    tmp_path: Path,
) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.finish("claude")
    pr.push(sha(2), ci="pending")
    ready = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready) is None

    board.actions.patch_ids = {sha(1): "a" * 40, sha(2): "a" * 40}
    pr.ci[sha(2)] = ci_fresh(
        CIResult("success"), (CIChange("base-workflow", board.now[0]),), ("pytest",)
    )
    after_next_fresh_read(board, "42", lambda: pr.ci.update({sha(2): CIResult("failure")}))
    for _ in range(5):
        board.poll()

    assert board.outcome(ready) == "update-base-workflow-anew"
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("fixing", None)
    assert [job["head"] for job in board.jobs("update-from-main")] == [sha(1)]
    [fix] = board.jobs("fix")
    assert fix["head"] == sha(2)


def test_an_update_that_conflicts_anew_then_comes_clean_is_settled_at_its_head(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    younger = board.open("50", sha(50))
    board.build_and_approve(pr, mergeable=None)
    board.build_and_approve(younger, mergeable=None)
    pr.conflict()
    board.poll()
    board.finish("claude")
    pr.push(sha(2), ci="pending")
    ready = board.ready(pr, sha(2))
    board.poll()
    younger.mergeable, younger.mergeable_state = True, "clean"
    board.poll()
    assert board.actions.merges == [(True, sha(50))]
    published = published_states(board)

    pr.conflict()
    pr.ci[sha(2)] = "success"
    after_next_fresh_read(board, "42", lambda: pr.push(sha(2)))
    board.poll()

    assert board.outcome(ready) == "update-conflicts-anew"
    assert (published["42"][0], published["42"][-1]) == ("merge-queue", "merged")
    assert board.actions.merges == [(True, sha(50)), (True, sha(2))]
    assert board.state("42")["workflow_state"] == "merged"
    assert [job["head"] for job in board.jobs("update-from-main")] == [sha(1)]


def test_a_first_failed_update_publishes_its_return_to_the_queue(tmp_path: Path) -> None:
    board, _pr, _approve = conflicted(tmp_path)
    published = published_states(board)
    board.fail("claude")
    board.poll()

    assert board.state("42")["workflow_state"] == "merge-queue"
    assert published["42"][-1] == "merge-queue"


def test_a_successful_update_resets_the_failure_count(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.fail("claude")
    board.poll()
    assert board.state("42")["update_failures"] == 1
    board.poll()

    board.finish("claude")
    pr.push(sha(2), state="unstable")
    pr.mergeable = None
    board.ready(pr, sha(2))
    board.poll()
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    row = board.state("42")
    assert row["update_failures"] == 0
    assert row["workflow_state"] == "merged"


def test_replay_an_approved_pr_conflicts_is_updated_and_merges_with_no_human(
    tmp_path: Path,
) -> None:
    """The #111 shape: approved, base moves, the PR conflicts. No human
    comment follows the APPROVE; only bots and the poller act."""
    board = Board(tmp_path)
    pr = board.open("111", sha(11))
    approve = board.build_and_approve(pr, mergeable=None)
    assert board.outcome(approve) == "merge-queue"
    humans = len([c for c in pr.comments if c.author == "grok-login"])

    pr.conflict()
    board.poll()
    job = board.claim("claude")
    assert job.request.action == "update-from-main"
    pr.push(sha(12), ci="pending")
    board.ready(pr, sha(12))
    board.queue.finish(job.id, owner="claude", handoff_comment_id="ready")
    board.poll()
    assert board.state("111")["workflow_state"] == "updating"
    pr.ci[sha(12)] = "success"
    board.poll()

    assert board.actions.merges == [(True, sha(12))]
    assert board.state("111")["workflow_state"] == "merged"
    assert len([c for c in pr.comments if c.author == "grok-login"]) == humans


def finish_with(board: Board, pr, body: str | None) -> None:
    """The update job finishes done; body, when given, is its handoff comment."""
    job = board.claim("claude")
    handoff = f"handoff-{job.id}"
    if body is not None:
        board.post(pr, handoff, body, "claude-login")
    board.queue.finish(job.id, owner="claude", handoff_comment_id=handoff)


def test_a_done_update_with_no_ready_counts_once_the_grace_runs_out(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    finish_with(board, pr, None)
    board.poll()
    assert board.state("42")["update_failures"] == 0
    assert board.state("42")["workflow_state"] == "updating"

    board.now[0] += 600
    board.poll()
    row = board.state("42")
    assert (row["update_failures"], row["workflow_state"]) == (1, "merge-queue")
    board.poll()
    assert len(board.jobs("update-from-main")) == 2

    finish_with(board, pr, None)
    board.now[0] += 600
    board.poll()
    row = board.state("42")
    assert (row["stuck"], row["stuck_reason"]) == (1, "update-failed-2")
    for _ in range(3):
        board.poll()
    assert len(board.jobs("update-from-main")) == 2


def test_a_done_update_whose_handoff_is_not_a_ready_counts_at_once(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    finish_with(board, pr, "Merged main; nothing else to report.")
    board.poll()
    assert board.state("42")["update_failures"] == 1


def test_a_done_update_that_asks_a_question_pauses_and_does_not_count(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    finish_with(
        board, pr, "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\nWhich side?"
    )
    board.now[0] += 3600
    board.poll()
    row = board.state("42")
    assert (row["update_failures"], row["workflow_state"]) == (0, "waiting-max")


def test_a_done_update_whose_ready_was_stale_counts(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    finish_with(board, pr, READY.format(head=sha(9)))
    board.poll()
    assert board.state("42")["update_failures"] == 1


def test_a_done_update_whose_ready_waits_for_ci_does_not_count(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    pr.push(sha(2), ci="pending")
    finish_with(board, pr, READY.format(head=sha(2)))
    board.now[0] += 3600
    board.poll()
    row = board.state("42")
    assert (row["update_failures"], row["workflow_state"]) == (0, "updating")


@pytest.mark.parametrize("exit_before_poll", [False, True])
def test_one_failed_update_counts_once_and_its_retry_still_runs(
    tmp_path: Path, exit_before_poll: bool
) -> None:
    board, pr, _approve = conflicted(tmp_path)
    first = board.claim("claude")
    board.ready(pr, sha(1), "old-ready")
    if exit_before_poll:
        board.queue.finish(first.id, owner="claude", handoff_comment_id=None)
    board.poll()
    if not exit_before_poll:
        assert [job["state"] for job in board.jobs("update-from-main")] == ["running"]
        board.queue.finish(first.id, owner="claude", handoff_comment_id=None)
        board.poll()
    board.poll()

    jobs = board.jobs("update-from-main")
    row = board.state("42")
    assert [job["state"] for job in jobs] == ["failed", "queued"]
    assert row["update_failures"] == 1
    assert row["stuck"] == 0
    retry = board.queue.claim("claude")
    assert retry is not None and retry.request.action == "update-from-main"


def test_the_retrys_own_old_head_ready_is_the_second_failure(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    first = board.claim("claude")
    board.ready(pr, sha(1), "first-old-ready")
    board.poll()
    assert board.queue.claim("claude") is None
    board.queue.finish(first.id, owner="claude", handoff_comment_id="first-old-ready")
    board.poll()
    board.claim("claude")
    board.ready(pr, sha(1), "retry-old-ready")
    board.poll()

    row = board.state("42")
    assert (row["update_failures"], row["stuck"], row["stuck_reason"]) == (
        2,
        1,
        "update-failed-2",
    )


def test_a_retry_that_still_conflicts_stops_with_nothing_left_to_run(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.fail("claude")
    board.poll()
    board.poll()
    assert board.jobs("update-from-main")[-1]["state"] == "queued"
    board.claim("claude")
    pr.push(sha(2), state="dirty")
    late = board.ready(pr, sha(2))
    board.poll()

    assert board.outcome(late) == "stuck-update-failed-2"
    assert board.queue.claim("claude") is None


def test_a_failed_update_whose_ready_waits_on_ci_is_done_from_that_ready(
    tmp_path: Path,
) -> None:
    board, pr, _approve = conflicted(tmp_path)
    pr.push(sha(2), ci="pending")
    ready = board.ready(pr, sha(2))
    board.fail("claude")
    board.poll()
    pr.ci[sha(2)] = "success"
    board.poll()

    [job] = board.jobs("update-from-main")
    assert (job["state"], job["handoff_comment_id"]) == ("done", ready)
    assert board.outcome(ready) == f"approval-carried:{sha(1)[:12]}->{sha(2)[:12]}"
    row = board.state("42")
    assert (row["approved_head"], row["update_failures"]) == (sha(2), 0)
    assert len(board.jobs("review")) == 1


def died_after_push(tmp_path: Path, *, ci: str = "success", **options) -> tuple[Board, object]:
    board, pr, _approve = conflicted(tmp_path, **options)
    job = board.claim("claude")
    pr.push(sha(2), ci=ci)
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    return board, pr


def test_an_update_that_dies_after_pushing_queues_one_scoped_review_there(
    tmp_path: Path,
) -> None:
    scope = UpdateScope(sha(1), sha(2), ())
    board, pr = died_after_push(tmp_path)
    board.verdict = UpdateClass(False, "edits outside conflict resolution", scope)
    board.poll()

    [review] = [job for job in board.jobs("review") if job["head"] == sha(2)]
    assert review["recipient"] == "codex"
    detail = json.loads(review["detail"])
    assert (detail["round"], detail["kind"], detail["update_merge"]) == ("1/3", "update", sha(2))
    assert board.classified == [("owner/repo", "main", sha(1), sha(2))]
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"], row["update_from_head"]) == (
        "review",
        None,
        None,
    )

    for _ in range(3):
        board.poll()
    assert [job["head"] for job in board.jobs("review")] == [sha(1), sha(2)]
    assert len(board.jobs("update-from-main")) == 1
    assert board.actions.merges == []
    assert not [line for line in board.log if "does not cover" in line]


def test_an_update_that_dies_after_pushing_red_ci_queues_one_ci_fix(tmp_path: Path) -> None:
    board, pr = died_after_push(tmp_path, ci="failure")
    for _ in range(4):
        board.poll()

    [fix] = [job for job in board.jobs("fix") if job["head"] == sha(2)]
    assert fix["recipient"] == "claude"
    assert board.classified == []
    assert [job["head"] for job in board.jobs("review")] == [sha(1)]
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("fixing", None)
    assert not [line for line in board.log if "does not cover" in line]


def lost_after_push(tmp_path: Path, *, ci: str) -> tuple[Board, object]:
    """The update job runs on the pc, pushes sha(2), and the pc stops answering."""
    board, pr, _approve = conflicted(tmp_path)
    board.verdict = UpdateClass(
        False, "edits outside conflict resolution", UpdateScope(sha(1), sha(2), ())
    )
    config = config_of(machines_file(tmp_path, box_enabled=False))
    pool = DevicePool(board.queue, config)
    board.dispatcher.devices = DeviceMonitor(
        pool, config, FakeTransport(check=255), alive=lambda *_: True
    )
    job, placement = pool.claim("claude")
    assert (job.request.action, placement.device) == ("update-from-main", "pc")
    pool.attach_runner(job.id, owner="claude", pid=11, start="r", alive=lambda *_: False)
    pool.attach_worker(job.id, owner="claude", remote=True)
    pr.push(sha(2), ci=ci)
    board.poll()
    board.now[0] += 600
    board.poll()
    with board.queue.connect() as connection:
        lost = connection.execute(
            "SELECT COUNT(*) FROM job_events WHERE job_id = ? AND event = 'device-lost'",
            (job.id,),
        ).fetchone()[0]
    assert lost == 1
    assert pool.used() == {}
    return board, pr


def test_an_update_lost_with_its_device_after_pushing_queues_one_scoped_review_there(
    tmp_path: Path,
) -> None:
    board, pr = lost_after_push(tmp_path, ci="success")

    [review] = [job for job in board.jobs("review") if job["head"] == sha(2)]
    assert json.loads(review["detail"])["kind"] == "update"
    for _ in range(3):
        board.poll()
    assert [job["head"] for job in board.jobs("review")] == [sha(1), sha(2)]
    assert len(board.jobs("update-from-main")) == 1
    assert not [line for line in board.log if "does not cover" in line]


def test_an_update_lost_with_its_device_after_pushing_red_ci_queues_one_ci_fix(
    tmp_path: Path,
) -> None:
    board, pr = lost_after_push(tmp_path, ci="failure")
    for _ in range(4):
        board.poll()

    assert [job["head"] for job in board.jobs("fix")] == [sha(2)]
    assert len(board.jobs("update-from-main")) == 1
    assert not [line for line in board.log if "does not cover" in line]


def test_an_update_that_dies_after_pushing_waits_for_ci_first(tmp_path: Path) -> None:
    board, pr = died_after_push(tmp_path, ci="pending")
    board.poll()
    board.poll()
    assert board.classified == []
    assert board.state("42")["workflow_state"] == "merge-queue"

    pr.ci[sha(2)] = "success"
    board.poll()
    assert board.classified == [("owner/repo", "main", sha(1), sha(2))]


def test_a_trivial_update_that_dies_after_pushing_carries_the_approval(tmp_path: Path) -> None:
    board, pr = died_after_push(tmp_path)
    board.poll()
    board.poll()

    assert [job["head"] for job in board.jobs("review")] == [sha(1)]
    assert board.actions.merges == [(True, sha(2))]
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("merged", sha(2))


def test_a_done_update_with_no_ready_after_pushing_queues_one_review(tmp_path: Path) -> None:
    board, pr, _approve = conflicted(tmp_path)
    board.verdict = UpdateClass(False, "edits outside conflict resolution")
    pr.push(sha(2))
    finish_with(board, pr, "Merged main; nothing else to report.")
    board.poll()

    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("review", None)
    for _ in range(3):
        board.poll()
    assert [job["head"] for job in board.jobs("review")] == [sha(1), sha(2)]


def test_a_refused_pre_ready_gate_cannot_carry_the_approval(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "git")
    approved, _ = repo.branches(
        [("app.py", "line 5\n", "ours\n")],
        [("app.py", "line 5\n", "theirs\n")],
    )
    pushed = repo.merge_main(lambda r: r.git("checkout", "--ours", "app.py"))
    verdict = classify(repo.gitdir, approved, pushed, "refs/heads/main")
    assert verdict.trivial
    board = Board(tmp_path, classifier=lambda *args: verdict)
    pr = board.open("42", approved)
    board.build_and_approve(pr, mergeable=False)
    spec = CheckCommand("exit 1", 60)
    board.factory = replace(board.factory, pre_ready=spec)
    board.dispatcher._registration = REGISTRATION.__get__(board.dispatcher)
    update = board.claim("claude")
    pr.push(pushed)
    ready = board.ready(pr, pushed, "refused-ready")
    result = run_pre_ready(spec, repo.root, pushed, dict(os.environ))
    assert (result.passed, result.reason) == (False, "exit 1")
    board.queue.record_invalid_handoff(
        update.id, owner="claude", comment_id=ready,
        detail=f"pre_ready failed: {result.reason}", event=PRE_READY_FAILED,
    )
    board.queue.finish(update.id, owner="claude", handoff_comment_id=None)
    board.poll()
    assert board.outcome(ready) == "rejected-unregistered-ready"
    board.poll()
    board.poll()

    assert board.actions.merges == []
    [fix] = [job for job in board.jobs("fix") if job["head"] == pushed]
    assert fix["recipient"] == "claude"
    assert "exit 1" in json.loads(fix["detail"])["instruction"]
    assert [job["head"] for job in board.jobs("review")] == [approved]
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("fixing", None)


def test_an_unpassed_pre_ready_gate_routes_a_dead_update_to_a_fix(tmp_path: Path) -> None:
    board, pr = died_after_push(tmp_path)
    board.factory = replace(board.factory, pre_ready=CheckCommand("make check", 60))
    for _ in range(3):
        board.poll()

    assert board.actions.merges == []
    assert board.classified == []
    [fix] = [job for job in board.jobs("fix") if job["head"] == sha(2)]
    assert "never passed" in json.loads(fix["detail"])["instruction"]
    assert [job["head"] for job in board.jobs("review")] == [sha(1)]
    assert board.state("42")["workflow_state"] == "fixing"


@pytest.mark.parametrize("ci,action", [("success", "review"), ("failure", "fix")])
def test_a_dead_update_behind_a_new_queue_head_settles_once_ci_finishes(
    tmp_path: Path, ci: str, action: str
) -> None:
    board = Board(tmp_path)
    older = board.open("43", sha(3))
    board.go(older, "go43")
    board.poll()
    board.finish("claude")
    board.ready(older, older.head)
    board.poll()
    board.finish("codex")
    board.approve(older)
    older.ci[older.head] = "pending"
    older.mergeable, older.mergeable_state = None, None
    board.poll()
    current = board.open("42", sha(1))
    board.build_and_approve(current, mergeable=False)
    update = board.claim("claude")
    current.push(sha(2), ci="pending")
    board.queue.finish(update.id, owner="claude", handoff_comment_id=None)
    board.poll()

    def members() -> list[str]:
        return [str(row["ticket_id"]) for row in board.dispatcher._merge_queue_members()]

    assert members() == ["42"]
    assert board.state("42")["update_failures"] == 1
    older.ci[older.head] = "success"
    board.poll()
    assert members() == ["43", "42"]
    board.verdict = UpdateClass(False, "nontrivial")
    older.conflict()
    current.ci[sha(2)] = ci
    for _ in range(4):
        board.poll()

    assert len([job for job in board.jobs(action) if job["head"] == sha(2)]) == 1
    assert board.state("42")["workflow_state"] == ("review" if ci == "success" else "fixing")
    assert members() == ["43"]


@pytest.mark.parametrize("ci", ["success", "failure"])
@pytest.mark.parametrize("ci_at_opt_out", ["pending", "done"])
def test_a_dead_update_settles_nothing_once_finish_line_leaves_merge(
    tmp_path: Path, ci: str, ci_at_opt_out: str
) -> None:
    board, pr = died_after_push(tmp_path, ci="pending")
    if ci_at_opt_out == "pending":
        board.poll()
        assert board.state("42")["update_failures"] == 1
    board.factory = replace(board.factory, finish_line="ready-for-review")
    pr.ci[sha(2)] = ci
    for _ in range(3):
        board.poll()

    assert [job["head"] for job in board.jobs("review")] == [sha(1)]
    assert board.jobs("fix") == []
    assert board.classified == []
    assert board.actions.merges == []
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("merge-queue", sha(1))
