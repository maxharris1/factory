from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from lib.dispatch.constants import CI_SILENT_SECONDS
from lib.dispatcher import CIResult, Dispatcher
from tests.merge_queue_support import BoardActions, sha
from tests.test_ci_silence_lock import watch_errors
from tests.test_ready_ci_gate import NO_CI_BASE, ci_silent, on_base
from tests.test_review_before_ci import board_with, built_with_ci_pending


def ready_on_dev(tmp_path: Path, *, grace: int | None = None):
    board = board_with(tmp_path, on=False)
    on_base(board, "dev")
    if grace is not None:
        board.factory = replace(board.factory, ci_silence_grace_minutes=grace)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    return board, pr


def test_no_close_inside_the_default_grace(tmp_path: Path) -> None:
    board, _pr = ready_on_dev(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()

    assert board.actions.pull_events == []


def test_one_close_after_the_grace_survives_a_repeat_and_a_new_dispatcher(
    tmp_path: Path,
) -> None:
    board, _pr = ready_on_dev(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()
    assert board.actions.pull_events == []

    board.now[0] += 20
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]
    for _ in range(2):
        board.poll()
    assert board.actions.pull_events == ["close", "reopen"]

    second_actions = BoardActions(board)
    board.dispatcher = Dispatcher(
        board.queue.path,
        board.queue,
        trusted_logins=board.dispatcher.trusted_logins,
        review_actions=second_actions,
        grok_delivery=board.grok,
    )
    board.poll()

    assert second_actions.pull_events == []
    assert board.actions.pull_events == ["close", "reopen"]


def test_a_new_head_restarts_once_on_its_own_since(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]

    pr.push(sha(2), ci="pending")
    board.ready(pr, sha(2))
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]

    board.now[0] += 20
    board.poll()
    assert board.actions.pull_events == ["close", "reopen", "close", "reopen"]


def test_a_failed_fresh_read_does_not_restart(tmp_path: Path) -> None:
    board, _pr = ready_on_dev(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()

    def fail(_ref):
        raise RuntimeError("fresh read failed")

    board.fresh_ticket = fail
    board.now[0] += 20
    board.poll()

    assert board.actions.pull_events == []
    assert watch_errors(board) == []


def test_a_one_minute_grace_restarts_before_the_flag(tmp_path: Path) -> None:
    board, _pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()

    assert board.actions.pull_events == ["close", "reopen"]
    assert ci_silent(board) == []


def test_a_sixty_minute_grace_flags_at_600_seconds_and_restarts_later(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=60)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()
    assert ci_silent(board) == []
    assert board.actions.pull_events == []

    board.now[0] += 20
    board.poll()
    assert ci_silent(board) == [
        ("42", f"no check run or status on {pr.head[:12]} after 10 minutes on CI base dev")
    ]
    assert board.actions.pull_events == []

    board.now[0] += 60 * 60 - CI_SILENT_SECONDS
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]
    assert ci_silent(board) == [
        ("42", f"no check run or status on {pr.head[:12]} after 10 minutes on CI base dev")
    ]


def test_reported_pending_success_short_read_and_non_ci_base_do_not_restart(
    tmp_path: Path,
) -> None:
    reported_pending = tmp_path / "reported-pending"
    success = tmp_path / "success"
    short_read = tmp_path / "short-read"
    non_ci = tmp_path / "non-ci"
    for path in (reported_pending, success, short_read, non_ci):
        path.mkdir()

    pending_board = board_with(reported_pending, on=False)
    reported = on_base(pending_board, "dev")
    pending_pr = built_with_ci_pending(pending_board, sha(1))
    reported.add(pending_pr.head)
    pending_pr.ci[pending_pr.head] = "pending"
    pending_board.ready(pending_pr, pending_pr.head)
    pending_board.poll()

    success_board = board_with(success, on=False)
    on_base(success_board, "dev")
    success_pr = built_with_ci_pending(success_board, sha(1))
    success_pr.ci[success_pr.head] = "success"
    success_board.ready(success_pr, success_pr.head)
    success_board.poll()

    short_board = board_with(short_read, on=False)
    short_board.factory = replace(
        short_board.factory, base_branch="dev", ci_branches=("dev", "main")
    )
    snapshot = short_board.snapshot

    def short(pr, *, fresh: bool = False):
        ticket = replace(snapshot(pr, fresh=fresh), pr_base="dev")
        return replace(
            ticket,
            ci={head: CIResult("pending", reported=True) for head in ticket.ci},
        )

    short_board.snapshot = short
    short_pr = built_with_ci_pending(short_board, sha(1))
    short_board.ready(short_pr, short_pr.head)
    short_board.poll()

    quiet = board_with(non_ci, on=False)
    on_base(quiet, NO_CI_BASE)
    quiet_pr = built_with_ci_pending(quiet, sha(1))
    quiet.ready(quiet_pr, quiet_pr.head)
    quiet.poll()

    for board in (pending_board, success_board, short_board, quiet):
        board.now[0] += CI_SILENT_SECONDS + 60
        board.poll()
        assert board.actions.pull_events == []
        assert ci_silent(board) == []
