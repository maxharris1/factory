from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.dispatch.constants import CI_SILENT_SECONDS, STOPPED_POLL_SECONDS
from lib.dispatch.types import CheckRow, ParentClosed, RouteError
from lib.dispatcher import CIResult, Dispatcher
from lib.github_actions import GhResult
from lib.grok_delivery import PullDriverDelivery
from lib.orch_yml import Approvals, DriverInbox, Project
from lib.orchestrator_pull import ack_wake, claim_next, release_wake
from lib.poll_source import HTTPResult, LivePollSource
from lib.queue import STOPPED_BY_APPROVER
from tests.merge_queue_support import REPO, Board, BoardActions, PR, sha
from tests.test_ci_silence_lock import watch_errors
from tests.test_live_poll import FACTORY, FakeGh, config, linear_issue, linear_transport_for
from tests.test_ready_ci_gate import NO_CI_BASE, ci_silent, needs_attention, on_base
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


def silence_rows(board: Board) -> list[tuple[str, float]]:
    with board.queue.connect() as connection:
        rows = connection.execute("SELECT head, since FROM ci_silence").fetchall()
    return [tuple(row) for row in rows]


def reviewed_on_dev(tmp_path: Path) -> tuple[Board, PR, str, set[str]]:
    board = board_with(tmp_path, on=True)
    reported = on_base(board, "dev")
    pr = built_with_ci_pending(board, sha(1))
    reported.add(pr.head)
    ready = board.ready(pr, pr.head)
    board.poll()
    assert board.outcome(ready) == "queued-review"
    assert board.state("42")["workflow_state"] == "review"
    assert silence_rows(board) == []
    board.finish("codex")
    return board, pr, ready, reported


def remove_comment(pr: PR, comment_id: str) -> None:
    pr.comments = [comment for comment in pr.comments if comment.id != comment_id]


def test_an_unhandled_approve_arms_the_grace_without_a_ready(tmp_path: Path) -> None:
    board, pr, ready, reported = reviewed_on_dev(tmp_path)
    remove_comment(pr, ready)
    reported.remove(pr.head)
    approve = board.approve(pr)
    board.poll()

    assert board.outcome(approve) is None
    assert board.state("42")["workflow_state"] == "review"
    assert silence_rows(board) == [(pr.head, board.now[0])]
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()
    assert board.actions.pull_events == []

    board.now[0] += 20
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]
    assert board.outcome(approve) is None


def test_a_held_approve_arms_the_grace_without_a_ready(tmp_path: Path) -> None:
    board, pr, ready, reported = reviewed_on_dev(tmp_path)
    with board.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET workflow_state = 'awaiting-ok'")
    remove_comment(pr, ready)
    reported.remove(pr.head)
    approve = board.approve(pr)
    board.poll()

    assert board.outcome(approve) is None
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    assert silence_rows(board) == [(pr.head, board.now[0])]
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]


def test_a_later_approve_keeps_the_silence_since(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "dev")
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    assert board.outcome(ready) == "queued-review"
    board.finish("codex")
    since = board.now[0]
    assert silence_rows(board) == [(pr.head, since)]

    board.now[0] += CI_SILENT_SECONDS - 40
    remove_comment(pr, ready)
    approve = board.approve(pr)
    board.poll()
    assert board.outcome(approve) is None
    assert silence_rows(board) == [(pr.head, since)]
    assert board.actions.pull_events == []

    board.now[0] += 30
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]


def test_a_deleted_approval_disarms_the_grace(tmp_path: Path) -> None:
    board, pr, ready, reported = reviewed_on_dev(tmp_path)
    remove_comment(pr, ready)
    reported.remove(pr.head)
    approve = board.approve(pr)
    board.poll()
    assert silence_rows(board) == [(pr.head, board.now[0])]

    remove_comment(pr, approve)
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert silence_rows(board) == []
    assert board.actions.pull_events == []


def test_heads_a_b_and_back_to_a_restart_once_each(tmp_path: Path) -> None:
    board, pr, ready, reported = reviewed_on_dev(tmp_path)
    events: list[str] = []
    for round_number, head, next_head in ((1, sha(1), sha(2)), (2, sha(2), sha(1))):
        assert pr.head == head
        remove_comment(pr, ready)
        reported.remove(head)
        approve = board.approve(pr, f"{round_number}/3", f"approve-{round_number}")
        board.poll()
        assert board.outcome(approve) is None
        assert silence_rows(board) == [(head, board.now[0])]

        board.now[0] += CI_SILENT_SECONDS
        board.poll()
        events += ["close", "reopen"]
        assert board.actions.pull_events == events
        with board.queue.connect() as connection:
            phase = connection.execute(
                "SELECT phase FROM ci_head_restart WHERE head = ?", (head,)
            ).fetchone()
        assert phase is not None and phase[0] == "reopened"

        remove_comment(pr, approve)
        pr.ci[head] = "success"
        revise = board.revise(pr, f"{round_number}/3")
        board.poll()
        assert board.outcome(revise) == "queued-review-fix"
        board.finish("claude")

        pr.push(next_head, ci="pending")
        reported.add(next_head)
        ready = board.ready(pr, next_head, f"ready-round-{round_number + 1}")
        board.poll()
        assert board.outcome(ready) == "queued-review"
        board.finish("codex")
        assert board.jobs("review")[-1]["head"] == next_head

    remove_comment(pr, ready)
    reported.remove(pr.head)
    approve = board.approve(pr, "3/3", "approve-returned")
    board.poll()
    assert board.outcome(approve) is None
    assert silence_rows(board) == [(sha(1), board.now[0])]
    board.now[0] += CI_SILENT_SECONDS
    board.poll()

    assert board.outcome(approve) is None
    assert board.actions.pull_events == ["close", "reopen", "close", "reopen"]


@pytest.mark.parametrize("result", ["reported-pending", "success", "short-read", "non-ci"])
def test_an_approve_on_reported_pending_success_short_read_or_non_ci_does_not_restart(
    tmp_path: Path, result: str
) -> None:
    board = board_with(tmp_path, on=True)
    reported = on_base(board, NO_CI_BASE if result == "non-ci" else "dev")
    pr = built_with_ci_pending(board, sha(1))
    if result == "reported-pending":
        reported.add(pr.head)
    elif result == "success":
        pr.ci[pr.head] = "success"
    elif result == "short-read":
        snapshot = board.snapshot

        def short(pr, *, fresh: bool = False):
            ticket = snapshot(pr, fresh=fresh)
            return replace(
                ticket,
                ci={head: CIResult("pending", reported=True) for head in ticket.ci},
            )

        board.snapshot = short
    ready = board.ready(pr, pr.head)
    board.poll()
    assert board.outcome(ready) == "queued-review"
    assert silence_rows(board) == []
    board.finish("codex")

    remove_comment(pr, ready)
    approve = board.approve(pr)
    board.poll()
    assert silence_rows(board) == []
    board.now[0] += CI_SILENT_SECONDS + 60
    board.poll()

    assert silence_rows(board) == []
    assert ci_silent(board) == []
    assert board.actions.pull_events == []
    if result in ("reported-pending", "short-read"):
        assert board.outcome(approve) is None
    else:
        assert board.outcome(approve) == "merge-queue"
        assert board.state("42")["workflow_state"] == "merged"
        assert board.actions.merges == [(True, pr.head)]


def test_a_waiting_approve_merges_on_green_after_one_restart(tmp_path: Path) -> None:
    board, pr, ready, reported = reviewed_on_dev(tmp_path)
    remove_comment(pr, ready)
    reported.remove(pr.head)
    approve = board.approve(pr)
    board.poll()
    assert board.outcome(approve) is None

    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]
    assert board.outcome(approve) is None

    pr.ci[pr.head] = "success"
    board.poll()
    assert board.outcome(approve) == "merge-queue"
    assert board.state("42")["workflow_state"] == "merged"
    assert board.actions.merges == [(True, pr.head)]
    assert silence_rows(board) == []
    assert board.actions.pull_events == ["close", "reopen"]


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


def restart_claim(board) -> tuple[str | None, str | None]:
    with board.queue.connect() as connection:
        phase = connection.execute("SELECT phase FROM ci_head_restart").fetchone()
        step = connection.execute("SELECT own_close_step FROM ticket_state").fetchone()
    return (
        None if phase is None else phase[0],
        None if step is None or step[0] is None else step[0],
    )


def miss_close(board) -> None:
    def close_pull(ticket) -> None:
        raise RuntimeError("close failed before the pull changed")

    board.actions.close_pull = close_pull


def retarget(board, base: str) -> None:
    snapshot = board.snapshot

    def based(pr, *, fresh: bool = False):
        return replace(snapshot(pr, fresh=fresh), pr_base=base)

    board.snapshot = based


def replaced_pull_source(
    head: str, *, identifier: str = "42", reported: bool = False
) -> LivePollSource:
    gh = FakeGh(FACTORY.format(tickets="linear", ship="handoff"))
    gh.head = head
    branch = "factory/issue-42" if identifier == "42" else f"max/{identifier.lower()}-fixture"
    gh.branch_pulls = [
        {"number": 42, "state": "closed"},
        {"number": 43, "state": "open"},
    ]
    gh.pull = {
        "number": 43,
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "t",
        "body": "",
        "base": {"ref": "dev", "sha": "b" * 40},
        "head": {"sha": head, "ref": branch},
    }

    def runner(argv, timeout):
        endpoint = next((part for part in argv if part.startswith(("repos/", "search/"))), "")
        if not reported and endpoint.endswith("/check-runs?per_page=100"):
            body = {"total_count": 0, "check_runs": []}
            return GhResult(0, json.dumps(body), "")
        if not reported and endpoint.endswith("/status?per_page=100"):
            body = {"total_count": 0, "statuses": [], "state": "pending"}
            return GhResult(0, json.dumps(body), "")
        return gh(argv, timeout)

    issue = {**linear_issue(identifier=identifier), "gitBranchName": branch}
    base_transport = linear_transport_for(issue)

    def transport(url, headers, body, timeout):
        request = json.loads(body)
        query = str(request.get("query", ""))
        if query.startswith(("query FactoryPoll", "query FactoryIssue")):
            return base_transport(url, headers, body, timeout)
        return HTTPResult(
            200,
            json.dumps(
                {
                    "data": {
                        "issues": {
                            "nodes": [
                                {
                                    "identifier": identifier,
                                    "branchName": issue["gitBranchName"],
                                    "state": {"name": "In Progress", "type": "started"},
                                }
                            ]
                        }
                    }
                }
            ),
        )

    source = LivePollSource(
        replace(
            config(linear=True),
            projects=(
                Project(REPO, factory_ref="main", linear_project_ids=frozenset({"project-1"})),
            ),
        ),
        environ={"LINEAR_KEY": "test-placeholder"},
        gh_runner=runner,
        linear_transport=transport,
    )
    source.fake_gh = gh
    return source


def test_a_fresh_open_pull_does_not_authorize_closing_the_cached_one(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE tracked_tickets SET tracker = 'linear' WHERE ticket_id = ?",
            ("42",),
        )
    seen: list = []
    live = replaced_pull_source(pr.head)

    def read(ref):
        fresh = live.fresh_ticket(ref)
        seen.append(fresh)
        return fresh

    board.fresh_ticket = read
    targets: list[str | None] = []
    saved = board.actions.close_pull

    def close_pull(ticket) -> None:
        targets.append(ticket.pr_number)
        saved(ticket)

    board.actions.close_pull = close_pull
    board.now[0] += 60
    board.poll()

    assert [ticket.pr_number for ticket in seen] == ["43"]
    assert seen[0].closed is False and seen[0].current_head == pr.head
    assert targets == []
    assert pr.closed is False


def test_an_unfinished_close_does_not_skip_a_reported_fresh_read(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()

    assert restart_claim(board) == ("closing", "closing")
    assert pr.closed is False
    assert board.actions.pull_events == []

    saved_fresh = board.fresh_ticket

    def reported(ref):
        ticket = saved_fresh(ref)
        return replace(
            ticket,
            ci={head: CIResult("pending", reported=True) for head in ticket.ci},
        )

    board.actions.close_pull = saved
    board.fresh_ticket = reported
    board.poll()

    assert board.actions.pull_events == []
    assert pr.closed is False


def test_an_unfinished_close_still_restarts_while_the_pull_stays_silent(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")
    assert pr.closed is False

    board.actions.close_pull = saved
    board.poll()

    assert board.actions.pull_events == ["close", "reopen"]
    assert pr.closed is False


def test_a_claim_that_never_closed_is_retired_when_ci_reports(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")

    board.actions.close_pull = saved
    pr.ci[pr.head] = "success"
    for _ in range(3):
        board.now[0] += 600
        board.poll()

    assert restart_claim(board) == (None, None)
    assert board.actions.pull_events == []
    assert pr.closed is False


def feeder_hold(board, ticket_id: str = "42") -> set[tuple[str, str]]:
    from lib.feeder import Feeder

    feeder = Feeder.__new__(Feeder)
    feeder.queue = board.queue
    return feeder._own_closing({(REPO, ticket_id)})


def test_a_missed_close_does_not_hold_the_next_head_or_a_later_close_of_the_old_one(
    tmp_path: Path,
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    head_a = pr.head
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")
    assert pr.closed is False

    board.actions.close_pull = saved
    pr.push(sha(2), ci="success")
    board.ready(pr, sha(2))
    for _ in range(3):
        board.now[0] += 600
        board.poll()

    assert pr.closed is False
    assert board.actions.pull_events == []
    assert feeder_hold(board) == set()

    pr.head = head_a
    pr.closed = True
    board.now[0] += 600
    board.poll()

    assert pr.closed is True
    assert board.actions.pull_events == []


def test_a_missed_close_is_retired_on_a_base_mismatch(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    head_a = pr.head
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")
    assert pr.closed is False

    board.actions.close_pull = saved
    pr.push(sha(2), ci="success")
    ready = board.ready(pr, sha(2))
    retarget(board, "main")
    for _ in range(2):
        board.now[0] += 600
        board.poll()

    assert restart_claim(board) == (None, None)
    assert feeder_hold(board) == set()
    assert board.actions.pull_events == []
    assert pr.closed is False
    assert board.outcome(ready) is None
    assert board.jobs("review") == []

    pr.head = head_a
    pr.closed = True
    board.now[0] += 600
    board.poll()

    assert pr.closed is True
    assert board.actions.pull_events == []


@pytest.mark.parametrize("base", ["dev", "main"])
def test_a_held_stack_reconciles_an_open_restart_only_on_a_base_mismatch(
    tmp_path: Path, base: str
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")

    board.actions.close_pull = saved
    pr.ci[pr.head] = "success"
    retarget(board, base)
    board.dispatcher.feeder = SimpleNamespace(
        feed_once=lambda: None,
        stacked_parent_facts=lambda ticket: ParentClosed(41),
    )
    board.now[0] += 600
    board.poll()

    expected = (None, None) if base == "main" else ("closing", "closing")
    assert restart_claim(board) == expected
    assert feeder_hold(board) == (set() if base == "main" else {(REPO, "42")})
    assert "stack-parent-closed" in dict(needs_attention(board))
    assert ("base-mismatch" in dict(needs_attention(board))) == (base == "main")
    assert board.actions.pull_events == []
    assert board.jobs("review") == []


def test_a_fresh_base_mismatch_reconciles_an_open_restart(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    old_head = pr.head
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")

    board.actions.close_pull = saved
    pr.push(sha(2), ci="success")
    ready = board.ready(pr, pr.head)
    snapshot = board.snapshot

    def lagging(pr, *, fresh: bool = False):
        ticket = snapshot(pr, fresh=fresh)
        if fresh:
            return replace(ticket, pr_base="main")
        return replace(ticket, current_head=old_head)

    board.snapshot = lagging
    board.now[0] += 600
    board.poll()

    assert restart_claim(board) == (None, None)
    assert feeder_hold(board) == set()
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.actions.pull_events == []
    assert "base-mismatch" in dict(needs_attention(board))


@pytest.mark.parametrize("unconfirmed", ["failed-read", "other-pull"])
def test_a_base_mismatch_does_not_retire_an_unconfirmed_open_restart(
    tmp_path: Path, unconfirmed: str
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")

    board.actions.close_pull = saved
    pr.ci[pr.head] = "success"
    retarget(board, "main")
    fresh = board.fresh_ticket

    def unverified(ref):
        if unconfirmed == "failed-read":
            raise RuntimeError("fresh read failed")
        return replace(fresh(ref), pr_number="43")

    board.fresh_ticket = unverified
    board.now[0] += 600
    board.poll()

    assert restart_claim(board) == ("closing", "closing")
    assert feeder_hold(board) == {(REPO, "42")}
    assert board.actions.pull_events == []

    board.fresh_ticket = fresh
    board.now[0] += 600
    board.poll()

    assert restart_claim(board) == (None, None)
    assert feeder_hold(board) == set()
    assert board.actions.pull_events == []


def test_a_silent_pr_on_a_mismatched_base_does_not_restart(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    retarget(board, "main")
    for _ in range(2):
        board.now[0] += 600
        board.poll()

    assert restart_claim(board) == (None, None)
    assert board.actions.pull_events == []
    assert pr.closed is False
    assert "base-mismatch" in dict(needs_attention(board))


def test_a_missed_close_does_not_reopen_a_human_close_of_the_same_head(
    tmp_path: Path,
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    assert restart_claim(board) == ("closing", "closing")
    assert pr.closed is False

    board.actions.close_pull = saved
    pr.closed = True
    board.poll()

    assert pr.closed is True
    assert board.actions.pull_events == []


@pytest.mark.parametrize("base", ["dev", "main"])
def test_a_landed_close_that_loses_its_ack_still_reopens_once(
    tmp_path: Path, base: str
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull

    def close_pull(ticket) -> None:
        saved(ticket)
        raise RuntimeError("lost response before acknowledgement")

    board.actions.close_pull = close_pull
    board.now[0] += 60
    board.poll()
    assert pr.closed is True
    assert restart_claim(board)[0] == "closing"

    board.actions.close_pull = saved
    pr.ci[pr.head] = "success"
    retarget(board, base)
    board.now[0] += 600
    board.poll()

    assert pr.closed is False
    assert board.actions.pull_events == ["close", "reopen"]


def test_a_completed_restart_reconciles_when_ci_reports(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.reopen

    def reopen(ticket) -> None:
        saved(ticket)
        raise RuntimeError("lost response after reopen")

    board.actions.reopen = reopen
    board.now[0] += 60
    board.poll()
    assert pr.closed is False
    assert board.actions.pull_events == ["close", "reopen"]
    assert restart_claim(board) == ("closed", "closing")

    board.actions.reopen = saved
    pr.ci[pr.head] = "success"
    for _ in range(3):
        board.now[0] += 600
        board.poll()

    assert restart_claim(board) == ("reopened", "reopened")
    pr.closed = True
    board.now[0] += 600
    board.poll()

    assert pr.closed is True
    assert board.actions.pull_events == ["close", "reopen"]


def test_a_completed_restart_is_reconciled_on_a_base_mismatch(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.reopen

    def reopen(ticket) -> None:
        saved(ticket)
        raise RuntimeError("lost response after reopen")

    board.actions.reopen = reopen
    board.now[0] += 60
    board.poll()
    assert pr.closed is False
    assert board.actions.pull_events == ["close", "reopen"]
    assert restart_claim(board) == ("closed", "closing")

    board.actions.reopen = saved
    pr.ci[pr.head] = "success"
    retarget(board, "main")
    board.now[0] += 600
    board.poll()

    assert restart_claim(board) == ("reopened", "reopened")
    pr.closed = True
    board.now[0] += 600
    board.poll()

    assert pr.closed is True
    assert feeder_hold(board) == set()
    assert board.actions.pull_events == ["close", "reopen"]


def test_a_completed_restart_on_an_older_head_does_not_undo_a_later_human_close(
    tmp_path: Path,
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.reopen
    head_a = pr.head

    def reopen(ticket) -> None:
        saved(ticket)
        raise RuntimeError("lost response after reopen")

    board.actions.reopen = reopen
    board.now[0] += 60
    board.poll()
    assert pr.closed is False
    assert board.actions.pull_events == ["close", "reopen"]
    assert restart_claim(board) == ("closed", "closing")

    board.actions.reopen = saved
    pr.push(sha(2), ci="success")
    board.ready(pr, sha(2))
    board.now[0] += 600
    board.poll()

    assert restart_claim(board) == ("reopened", "reopened")
    pr.head = head_a
    pr.closed = True
    board.now[0] += 600
    board.poll()

    assert pr.closed is True
    assert board.actions.pull_events == ["close", "reopen"]


@pytest.mark.parametrize("base", ["dev", "main"])
def test_a_lost_reopen_still_recovers_while_the_pull_stays_closed(
    tmp_path: Path, base: str
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.reopen

    def reopen(ticket) -> None:
        raise RuntimeError("reopen failed before the request")

    board.actions.reopen = reopen
    board.now[0] += 60
    board.poll()
    assert pr.closed is True
    assert restart_claim(board) == ("closed", "closing")
    assert board.actions.pull_events == ["close"]

    board.actions.reopen = saved
    pr.ci[pr.head] = "success"
    retarget(board, base)
    board.now[0] += 600
    board.poll()

    assert pr.closed is False
    assert board.actions.pull_events == ["close", "reopen"]


def test_recovery_does_not_reopen_a_replacement_pull(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved_reopen = board.actions.reopen

    def reopen(ticket) -> None:
        raise RuntimeError("reopen failed before the request")

    board.actions.reopen = reopen
    board.now[0] += 60
    board.poll()
    assert pr.closed is True
    assert restart_claim(board) == ("closed", "closing")
    board.actions.reopen = saved_reopen

    with board.queue.connect() as connection:
        names = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for name in names:
            columns = [str(row[1]) for row in connection.execute(f"PRAGMA table_info({name})")]
            if "ticket_id" in columns:
                connection.execute(
                    f"UPDATE {name} SET ticket_id = ? WHERE ticket_id = ?",
                    ("AUT-42", "42"),
                )
        connection.execute(
            "UPDATE tracked_tickets SET tracker = 'linear' WHERE ticket_id = ?",
            ("AUT-42",),
        )
        connection.commit()

    targets: list[str | None] = []

    def record_reopen(ticket) -> None:
        targets.append(ticket.pr_number)

    board.actions.reopen = record_reopen
    live = replaced_pull_source(pr.head, identifier="AUT-42", reported=True)
    board.dispatcher.poll_once(live)
    live.fake_gh.pull["state"] = "closed"
    live.fake_gh.branch_pulls = [
        {"number": 42, "state": "closed"},
        {"number": 43, "state": "closed"},
    ]
    board.now[0] += 600
    board.dispatcher.poll_once(live)

    assert targets == []
    assert restart_claim(board)[0] == "closed"
    with board.queue.connect() as connection:
        recorded = connection.execute(
            "SELECT pr_number FROM ticket_sources WHERE ticket_id = ?",
            ("AUT-42",),
        ).fetchone()
    assert recorded is not None and recorded[0] == "43"


def test_a_human_close_after_an_unfinished_claim_stays_closed(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    saved = board.actions.close_pull
    miss_close(board)
    board.now[0] += 60
    board.poll()
    board.actions.close_pull = saved
    pr.ci[pr.head] = "success"
    board.now[0] += 600
    board.poll()
    assert restart_claim(board) == (None, None)

    pr.closed = True
    board.now[0] += 600
    board.poll()

    assert pr.closed is True
    assert board.actions.pull_events == []


def linear_ready(tmp_path: Path):
    board = board_with(tmp_path, on=False)
    on_base(board, "dev")
    board.factory = replace(board.factory, tickets="linear", ci_silence_grace_minutes=1)
    pr = board.open("AUT-42", sha(1))
    pr.ci[sha(1)] = "pending"
    shown = {"number": "42"}
    inner = board.snapshot

    def with_number(pr, *, fresh: bool = False):
        return replace(inner(pr, fresh=fresh), pr_number=shown["number"])

    board.snapshot = with_number
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE tracked_tickets SET tracker = 'linear' WHERE ticket_id = ?",
            ("AUT-42",),
        )
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head)
    return board, pr, shown


def test_a_replacement_pull_restarts_a_head_at_most_once(tmp_path: Path) -> None:
    board, pr, shown = linear_ready(tmp_path)
    events: list[tuple[str, str | None]] = []
    saved_close = board.actions.close_pull
    saved_reopen = board.actions.reopen

    def close_pull(ticket) -> None:
        events.append(("close", ticket.pr_number))
        saved_close(ticket)

    def reopen(ticket) -> None:
        events.append(("reopen", ticket.pr_number))
        saved_reopen(ticket)

    board.actions.close_pull = close_pull
    board.actions.reopen = reopen
    board.poll()
    board.now[0] += 60
    board.poll()

    assert events == [("close", "42"), ("reopen", "42")]
    assert restart_claim(board) == ("reopened", "reopened")

    shown["number"] = "43"
    board.ready(pr, pr.head, "ready-replacement")
    board.poll()
    board.now[0] += 60
    board.poll()
    board.poll()

    assert [event for event in events if event[1] == "43"] == []
    assert events == [("close", "42"), ("reopen", "42")]

    second = BoardActions(board)
    board.dispatcher = Dispatcher(
        board.queue.path,
        board.queue,
        trusted_logins=board.dispatcher.trusted_logins,
        review_actions=second,
        grok_delivery=board.grok,
    )
    board.now[0] += 60
    board.poll()

    assert second.pull_events == []
    assert events == [("close", "42"), ("reopen", "42")]


def test_a_superseded_closing_claim_releases_the_feeder_hold(tmp_path: Path) -> None:
    board, pr, shown = linear_ready(tmp_path)
    board.poll()
    saved = board.actions.reopen

    def reopen(ticket) -> None:
        raise RuntimeError("reopen failed before the pull changed")

    board.actions.reopen = reopen
    board.now[0] += 60
    board.poll()

    assert pr.closed is True
    assert restart_claim(board) == ("closed", "closing")

    board.actions.reopen = saved
    shown["number"] = "43"
    pr.closed = False
    pr.ci[pr.head] = "success"
    board.poll()
    board.now[0] += 600
    board.poll()

    assert pr.closed is False
    assert board.actions.pull_events == ["close"]
    assert restart_claim(board)[0] == "closed"
    assert feeder_hold(board, "AUT-42") == set()


def _other_pull_closing(board, pr, pull: str = "99") -> None:
    with board.queue.connect() as connection:
        updated = connection.execute(
            """
            UPDATE ticket_state
            SET own_close_head = ?, own_close_step = 'closing', own_close_at = ?
            WHERE repo = ? AND ticket_id = ?
            """,
            (pr.head, board.now[0], REPO.lower(), pr.number),
        ).rowcount
        assert updated == 1
        connection.execute(
            """
            INSERT INTO ci_head_restart (repo, ticket_id, head, phase, at, pull)
            VALUES (?, ?, ?, 'closed', ?, ?)
            ON CONFLICT (repo, ticket_id, head) DO UPDATE SET
                phase = excluded.phase, at = excluded.at, pull = excluded.pull
            """,
            (REPO.lower(), pr.number, pr.head, board.now[0], pull),
        )


def test_an_ordinary_poll_reads_the_provider_only_for_a_superseded_closing_hold(
    tmp_path: Path,
) -> None:
    board, pr = ready_on_dev(tmp_path)
    board.fresh_reads.clear()
    board.poll()
    assert board.fresh_reads == []

    quiet = board_with(tmp_path / "quiet", on=False)
    on_base(quiet, "dev")
    built_with_ci_pending(quiet, sha(1))
    quiet.fresh_reads.clear()
    quiet.poll()
    assert quiet.fresh_reads == []

    _other_pull_closing(board, pr)
    assert feeder_hold(board) == {(REPO, "42")}
    board.fresh_reads.clear()
    board.poll()
    assert board.fresh_reads == ["42"]
    assert feeder_hold(board) == set()

    _other_pull_closing(board, pr)
    saved = board.fresh_ticket

    def claim_returns_to_this_pull(ref):
        ticket = saved(ref)
        with board.queue.connect() as connection:
            connection.execute(
                """
                UPDATE ci_head_restart SET pull = ?
                WHERE repo = ? AND ticket_id = ?
                """,
                (ref.ticket_id, REPO.lower(), ref.ticket_id),
            )
        return ticket

    board.fresh_ticket = claim_returns_to_this_pull
    board.fresh_reads.clear()
    board.poll()
    assert board.fresh_reads == ["42"]
    assert feeder_hold(board) == {(REPO, "42")}


def restart_dispatcher(board: Board) -> None:
    board.dispatcher = Dispatcher(
        board.queue.path,
        board.queue,
        trusted_logins=board.dispatcher.trusted_logins,
        review_actions=board.actions,
        grok_delivery=board.grok,
        update_classifier=board.dispatcher.update_classifier,
    )


def approval_on_silent_dev(tmp_path: Path):
    board, pr, ready, reported = reviewed_on_dev(tmp_path)
    remove_comment(pr, ready)
    reported.remove(pr.head)
    approve = board.approve(pr)
    return board, pr, approve, reported


def completed_reopen_at(board: Board) -> float:
    with board.queue.connect() as connection:
        row = connection.execute(
            "SELECT at FROM ci_head_restart WHERE phase = 'reopened'"
        ).fetchone()
    assert row is not None
    return float(row[0])


@pytest.mark.parametrize("handoff", ["ready", "approve"])
def test_reopened_silent_ci_escalates_at_the_second_deadline(
    tmp_path: Path, handoff: str
) -> None:
    if handoff == "ready":
        board, pr = ready_on_dev(tmp_path)
        comment = pr.comments[-1].id
    else:
        board, pr, comment, _reported = approval_on_silent_dev(tmp_path)
    link = f"https://github.com/{REPO}/pull/42#issuecomment-{comment}"
    pr.comments[-1] = replace(pr.comments[-1], url=link)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS * 3
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]
    assert not board.state("42")["stuck"]
    assert board.jobs("stuck") == []
    reopened = completed_reopen_at(board)
    observed = silence_rows(board)
    with board.queue.connect() as connection:
        waits = [tuple(row) for row in connection.execute("SELECT * FROM ci_waits")]
    if handoff == "ready":
        assert len(waits) == 1 and comment in waits[0]
    restart_dispatcher(board)

    board.now[0] = reopened + CI_SILENT_SECONDS - 2
    board.poll()
    assert board.jobs("stuck") == []
    board.poll()

    state = board.state("42")
    assert state["stuck"] and state["stuck_reason"] == "ci-never-started"
    (wake,) = board.jobs("stuck")
    assert state["stuck_wake_job_id"] == wake["id"]
    detail = json.loads(wake["detail"])
    assert f"PR #42 at {pr.head}" in detail["detail"]
    assert str(reopened) in detail["detail"]
    assert detail["link"] == link
    restart_dispatcher(board)
    for _ in range(3):
        board.now[0] += STOPPED_POLL_SECONDS
        board.poll()
    assert [job["id"] for job in board.jobs("stuck")] == [wake["id"]]
    assert [job.id for job in board.grok.jobs if job.request.action == "stuck"] == [wake["id"]]
    assert len([key for key in board.grok.logical_keys if "ci-never-started" in key]) == 1
    assert board.outcome(comment) is None
    assert silence_rows(board) == observed
    with board.queue.connect() as connection:
        assert [tuple(row) for row in connection.execute("SELECT * FROM ci_waits")] == waits
    assert board.actions.pull_events == ["close", "reopen"]
    assert board.actions.merges == []


def test_reported_pending_ci_clears_only_the_silent_ci_stop(tmp_path: Path) -> None:
    board, pr, approve, reported = approval_on_silent_dev(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    reopened = completed_reopen_at(board)
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome(approve) is None

    snapshot = board.snapshot
    for incomplete in ({}, {pr.head: CIResult("pending", observation_complete=False)}):
        board.snapshot = lambda pr, *, fresh=False: replace(
            snapshot(pr, fresh=fresh), ci=incomplete
        )
        board.now[0] += STOPPED_POLL_SECONDS
        board.poll()
        assert board.state("42")["stuck_reason"] == "ci-never-started"
        assert board.outcome(approve) is None
    board.snapshot = snapshot
    with board.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET paused_action = 'fix'")
        connection.execute(
            "INSERT INTO needs_attention VALUES (?, ?, 'unrelated', 'preserve', ?)",
            (REPO, "42", board.now[0]),
        )
    reported.add(pr.head)
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.state("42")["paused_action"] == "fix"
    assert ("unrelated", "preserve") in needs_attention(board)
    assert board.outcome(approve) is None
    assert board.actions.merges == []
    assert completed_reopen_at(board) == reopened

    reported.remove(pr.head)
    board.poll()
    board.now[0] += 2 * CI_SILENT_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.outcome(approve) is None
    assert len(board.jobs("stuck")) == 1

    pr.ci[pr.head] = "success"
    board.poll()
    assert board.outcome(approve) == "merge-queue"
    assert board.actions.merges == [(True, pr.head)]
    assert board.actions.pull_events == ["close", "reopen"]
    assert len(board.jobs("stuck")) == 1


@pytest.mark.parametrize(
    "unconfirmed",
    ["failed", "missing", "short", "reported", "check", "status", "head", "short-head",
     "pull", "base", "non-ci"],
)
def test_post_reopen_escalation_requires_a_fresh_zero_check_read(
    tmp_path: Path, unconfirmed: str
) -> None:
    board, pr, approve, _reported = approval_on_silent_dev(tmp_path)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    fresh = board.fresh_ticket

    def no_confirmation(ref):
        if unconfirmed == "failed":
            raise RuntimeError("fresh read failed")
        ticket = fresh(ref)
        if unconfirmed == "missing":
            return replace(ticket, ci={})
        if unconfirmed == "head":
            return replace(ticket, current_head=sha(2))
        if unconfirmed == "short-head":
            return replace(ticket, current_head=pr.head[:12])
        if unconfirmed == "pull":
            return replace(ticket, pr_number="43")
        if unconfirmed in ("base", "non-ci"):
            return replace(ticket, pr_base="main" if unconfirmed == "base" else NO_CI_BASE)
        result = {
            "short": CIResult("pending", observation_complete=False),
            "reported": CIResult("pending"),
            "check": CIResult("pending", reported=False, checks=(CheckRow("test", "queued"),)),
            "status": CIResult("pending", reported=False, statuses=(CheckRow("test", "queued"),)),
        }[unconfirmed]
        return replace(ticket, ci={pr.head: result})

    board.fresh_ticket = no_confirmation
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.jobs("stuck") == []
    assert board.outcome(approve) is None
    assert board.actions.pull_events == ["close", "reopen"]

    board.fresh_ticket = fresh
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    assert len(board.jobs("stuck")) == 1


def test_silent_ci_escalation_rolls_back_with_wake_enqueue(tmp_path: Path) -> None:
    board, _pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    enqueue = board.dispatcher._ensure_stuck_wake_in_transaction

    def interrupted(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise RuntimeError("interrupted after enqueue")

    board.dispatcher._ensure_stuck_wake_in_transaction = interrupted
    board.now[0] += 60
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.jobs("stuck") == []
    with board.queue.connect() as connection:
        recovery = connection.execute("SELECT post_reopen_state FROM ci_head_restart").fetchone()
    assert tuple(recovery) == ("waiting",)

    board.dispatcher._ensure_stuck_wake_in_transaction = enqueue
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    assert len(board.jobs("stuck")) == 1


def test_lost_reopen_acknowledgment_starts_second_grace_at_confirmation(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    reopen = board.actions.reopen

    def lost_ack(ticket):
        reopen(ticket)
        raise RuntimeError("lost reopen response")

    board.actions.reopen = lost_ack
    board.now[0] += 60
    board.poll()
    assert not pr.closed
    assert restart_claim(board) == ("closed", "closing")
    board.now[0] += 300
    board.actions.reopen = reopen
    restart_dispatcher(board)
    board.poll()
    assert completed_reopen_at(board) == board.now[0]
    assert board.jobs("stuck") == []

    board.now[0] += 58
    board.poll()
    assert board.jobs("stuck") == []
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    assert board.actions.pull_events == ["close", "reopen"]


@pytest.mark.parametrize("covered", [True, False])
def test_new_head_resolves_the_old_silence_without_spending_its_restart_again(
    tmp_path: Path, covered: bool
) -> None:
    board, pr, approve, _reported = approval_on_silent_dev(tmp_path)
    old = pr.head
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    reopened = completed_reopen_at(board)
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"

    pr.push(sha(2), ci="pending")
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.outcome(approve) is None
    assert board.actions.merges == []

    pr.push(old, ci="pending")
    board.poll()
    board.now[0] += 3 * CI_SILENT_SECONDS
    board.poll()
    assert completed_reopen_at(board) == reopened
    assert len(board.jobs("stuck")) == 1
    assert board.actions.pull_events == ["close", "reopen"]
    assert not board.state("42")["stuck"]

    pr.push(sha(2), ci="success")
    board.actions.patch_ids[old] = sha(10)
    board.actions.patch_ids[pr.head] = sha(10) if covered else sha(11)
    board.poll()
    if covered:
        assert board.outcome(approve) == "merge-queue"
        assert board.actions.merges == [(True, sha(2))]
    else:
        assert board.outcome(approve) == "queued-patch-review"
        assert board.actions.merges == []
        board.finish("codex")
        covered_approve = board.approve(pr)
        board.poll()
        assert board.outcome(covered_approve) == "merge-queue"
        assert board.actions.merges == [(True, sha(2))]
    assert len(board.jobs("stuck")) == 1


def test_replacement_pull_resolves_without_waking_on_the_old_head(tmp_path: Path) -> None:
    board, pr, shown = linear_ready(tmp_path)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.now[0] += 60
    board.poll()
    assert board.state("AUT-42")["stuck_reason"] == "ci-never-started"
    (wake,) = board.jobs("stuck")
    assert f"PR #42 at {pr.head}" in json.loads(wake["detail"])["detail"]

    shown["number"] = "43"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("AUT-42")["stuck"]
    board.now[0] += 120
    board.poll()
    shown["number"] = "42"
    board.now[0] += 120
    board.poll()
    assert len(board.jobs("stuck")) == 1
    assert board.actions.pull_events == ["close", "reopen"]


@pytest.mark.parametrize("reason", ["other-stop", STOPPED_BY_APPROVER])
def test_silent_ci_does_not_replace_or_clear_an_unrelated_stop(tmp_path: Path, reason: str) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET stuck=1, stuck_reason=?, stuck_source_comment_id='other'",
            (reason,),
        )
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.state("42")["stuck_reason"] == reason
    assert all(job["source_comment_id"] == "other" for job in board.jobs("stuck"))

    pr.ci[pr.head] = "success"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.state("42")["stuck_reason"] == reason
    assert board.state("42")["stuck_source_comment_id"] == "other"
    assert board.actions.pull_events == ["close", "reopen"]


@pytest.mark.parametrize("resolved_by", ["reported", "merged"])
def test_ci_recovery_cancels_only_its_undelivered_wake(tmp_path: Path, resolved_by: str) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    deliver = board.dispatcher._deliver_grok_jobs
    board.dispatcher._deliver_grok_jobs = lambda _deferred: None
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")
    assert wake["state"] == "queued"

    if resolved_by == "merged":
        pr.merged = True
    else:
        pr.ci[pr.head] = "success"
    board.dispatcher._deliver_grok_jobs = deliver
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.jobs("stuck")[0]["state"] == "cancelled"
    assert not [job for job in board.grok.jobs if job.request.action == "stuck"]
    with board.queue.connect() as connection:
        assert connection.execute(
            "SELECT post_reopen_state FROM ci_head_restart"
        ).fetchone()[0] == "resolved"
    if resolved_by == "merged":
        assert board.state("42")["workflow_state"] == "merged"


@pytest.mark.parametrize("claimed", [False, True])
def test_ci_recovery_retires_unclaimed_pull_wakes_but_keeps_delivered_history(
    tmp_path: Path, claimed: bool,
) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.dispatcher.grok_delivery = PullDriverDelivery()
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")
    assert wake["state"] == "done"
    if claimed:
        pulled = claim_next(board.queue.path, claimer="orchestrator", now=lambda: board.now[0])
        assert pulled is not None and pulled.job_id == wake["id"]

    pr.ci[pr.head] = "success"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.jobs("stuck")[0]["state"] == "done"
    with board.queue.connect() as connection:
        row = connection.execute(
            "SELECT pull_state FROM driver_inbox WHERE job_id = ?", (wake["id"],)
        ).fetchone()
    if claimed:
        assert row[0] == "claimed"
    else:
        assert row is None


@pytest.mark.parametrize("history", ["matching", "unknown-pull", "other-pull", "new-observation"])
def test_legacy_reopened_history_needs_a_matching_ongoing_observation(
    tmp_path: Path, history: str
) -> None:
    board, _pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    reopened = completed_reopen_at(board)
    with board.queue.connect() as connection:
        connection.execute("ALTER TABLE ci_head_restart DROP COLUMN post_reopen_state")
        if history == "unknown-pull":
            connection.execute("UPDATE ci_head_restart SET pull = NULL")
        elif history == "other-pull":
            connection.execute("UPDATE ci_head_restart SET pull = '43'")
        elif history == "new-observation":
            connection.execute("UPDATE ci_silence SET since = ?", (reopened + 1,))
    restart_dispatcher(board)
    board.now[0] += 120
    board.poll()
    assert bool(board.state("42")["stuck"]) is (history == "matching")
    assert len(board.jobs("stuck")) == (1 if history == "matching" else 0)
    assert board.actions.pull_events == ["close", "reopen"]


def test_a_handled_ready_does_not_escalate_silence_during_review(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "dev")
    board.factory = replace(board.factory, ci_silence_grace_minutes=1)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    assert board.outcome(ready) == "queued-review"
    review = board.claim("codex")
    board.now[0] += 60
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]
    board.now[0] += 60
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.jobs("stuck") == []

    board.queue.finish(review.id, owner="codex", handoff_comment_id="reviewed")
    approve = board.approve(pr)
    board.poll()
    assert board.outcome(approve) is None
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    assert len(board.jobs("stuck")) == 1
    assert board.actions.pull_events == ["close", "reopen"]


@pytest.mark.parametrize("handoff", ["ready", "approve"])
def test_silent_ci_retry_does_not_replay_the_poster(tmp_path: Path, handoff: str) -> None:
    if handoff == "ready":
        board, pr = ready_on_dev(tmp_path, grace=1)
        comment = pr.comments[-1].id
    else:
        board, pr, comment, _reported = approval_on_silent_dev(tmp_path)
        board.factory = replace(board.factory, ci_silence_grace_minutes=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.dispatcher.grok_delivery = PullDriverDelivery()
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")
    assert board.state("42")["stuck"]
    before = [job["id"] for job in board.jobs() if job["recipient"] != "grok"]
    board.post(
        pr, "retry",
        "<!-- orch:v1 kind=retry from=grok-bot role=orchestrator -->\nTry again.",
        "grok-login",
    )
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert [job["id"] for job in board.jobs() if job["recipient"] != "grok"] == before
    assert board.outcome(comment) is None
    assert board.outcome("retry") == "retry-waiting-ci"
    assert [job["id"] for job in board.jobs("stuck")] == [wake["id"]]
    assert board.state("42")["stuck"]
    pr.ci[pr.head] = "success"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome(comment) == ("queued-review" if handoff == "ready" else "merge-queue")
    assert len(board.jobs("review")) == 1
    if handoff == "approve":
        assert board.jobs("review")[0]["state"] == "done"
    with board.queue.connect() as connection:
        assert connection.execute("SELECT 1 FROM driver_inbox WHERE job_id = ?", (wake["id"],)).fetchone() is None


@pytest.mark.parametrize("state", ["abandoned", "handed-off"])
def test_silent_ci_settlement_retires_the_recovery(tmp_path: Path, state: str) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.dispatcher.grok_delivery = PullDriverDelivery()
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")
    board.dispatcher.approvals = Approvals(logins=frozenset({"grok-login"}))
    board.post(
        pr, "settle",
        f"<!-- orch:v1 kind=answers from=grok-bot role=orchestrator state={state} -->\nMax settled it.",
        "grok-login",
    )
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome("settle") == state
    assert board.state("42")["workflow_state"] == state
    assert not board.state("42")["stuck"]
    with board.queue.connect() as connection:
        assert connection.execute("SELECT post_reopen_state FROM ci_head_restart").fetchone()[0] == "resolved"
        assert connection.execute("SELECT 1 FROM driver_inbox WHERE job_id = ?", (wake["id"],)).fetchone() is None
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert len(board.jobs("stuck")) == 1


def test_silent_ci_recovery_preserves_a_claimed_pending_wake(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.dispatcher.grok_delivery = PullDriverDelivery()
    board.dispatcher.wake_routes = {REPO.lower(): Project(REPO, driver_inbox=DriverInbox(REPO, 999))}
    board.dispatcher.inbox.drain = lambda: None
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")
    with board.queue.connect() as connection:
        assert connection.execute(
            "SELECT status, pull_state FROM driver_inbox WHERE job_id = ?", (wake["id"],)
        ).fetchone()[:] == ("pending", "queued")
    pulled = claim_next(
        board.queue.path, claimer="orchestrator", now=lambda: board.now[0], lease_seconds=1000
    )
    assert pulled is not None and pulled.job_id == wake["id"]
    pr.ci[pr.head] = "success"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert ack_wake(board.queue.path, wake["id"], lease_token=pulled.lease_token, now=lambda: board.now[0])


def test_a_question_is_not_swallowed_during_ci_silence(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.now[0] += 60
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    board.post(
        pr, "questions",
        "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\nWhat should CI do?",
        "claude-login",
    )
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome("questions") == "waiting-max"
    assert board.state("42")["workflow_state"] == "waiting-max"
    assert not board.state("42")["stuck"]
    assert len(board.jobs("clarify")) == 1


@pytest.mark.parametrize("handoff", ["ready", "approve"])
@pytest.mark.parametrize("answer_timing", ["same-poll", "before-green", "after-green", "after-new-head", "label-retry"])
def test_question_during_ci_stop_preserves_handoff(
    tmp_path: Path, handoff: str, answer_timing: str
) -> None:
    if handoff == "ready":
        board, pr = ready_on_dev(tmp_path, grace=1)
        comment = pr.comments[-1].id
        sender, role, login = "claude-bot", "builder", "claude-login"
    else:
        board, pr, comment, _reported = approval_on_silent_dev(tmp_path)
        board.factory = replace(board.factory, ci_silence_grace_minutes=1)
        sender, role, login = "codex-bot", "reviewer", "codex-login"
    board.poll()
    board.now[0] += 60
    board.poll()
    board.now[0] += 60
    board.poll()
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    assert board.outcome(comment) is None
    before = [job["id"] for job in board.jobs() if job["recipient"] != "grok"]
    board.post(
        pr, "questions",
        f"<!-- orch:v1 kind=questions from={sender} role={role} -->\nWhich option?",
        login,
    )

    def answer():
        board.post(
            pr, "answer",
            "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nOption A.",
            "grok-login",
        )

    if answer_timing == "same-poll":
        answer()
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome("questions") == "waiting-max"
    assert not board.state("42")["stuck"]
    assert len(board.jobs("clarify")) == 1
    board.poll()
    assert board.outcome(comment) is None
    assert [job["id"] for job in board.jobs() if job["recipient"] != "grok"] == before
    assert board.actions.merges == []
    latest = comment
    if answer_timing == "after-new-head":
        old = pr.head
        pr.push(sha(2), ci="success")
        if handoff == "ready":
            latest = board.ready(pr, pr.head)
        else:
            board.actions.patch_ids[old] = board.actions.patch_ids[pr.head] = sha(10)
    if answer_timing in ("after-green", "after-new-head"):
        pr.ci[pr.head] = "success"
        board.poll()
        assert board.state("42")["workflow_state"] == "waiting-max"
        assert board.outcome(comment) is None
        assert board.outcome(latest) is None
        assert board.actions.merges == []
        assert [job["id"] for job in board.jobs() if job["recipient"] != "grok"] == before
    restart_dispatcher(board)
    if answer_timing != "same-poll":
        answer()
        if answer_timing == "label-retry":
            set_state = board.actions.set_state

            def fail_label(*args, **kwargs):
                raise RuntimeError("state label write failed")

            board.actions.set_state = fail_label
            board.poll()
            assert board.outcome("answer") is None
            board.actions.set_state = set_state
            restart_dispatcher(board)
        board.poll()
    assert board.outcome("answer") == "resumed-ci-handoff"
    with board.queue.connect() as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT question_id, choice FROM decisions WHERE answer_id = 'answer'"
        )] == [("questions", "Option A.")]
    pr.ci[pr.head] = "success"
    board.poll()
    if handoff == "ready":
        assert board.outcome(latest) == "queued-review"
        if latest != comment:
            assert board.outcome(comment) == "stale-ready-head"
        assert len(board.jobs("review")) == 1
        assert len(board.jobs("build")) == 1
    else:
        assert board.outcome(comment) == "merge-queue"
        assert board.actions.merges == [(True, pr.head)]
        assert pr.merged
        assert [job["id"] for job in board.jobs() if job["recipient"] != "grok"] == before


@pytest.mark.parametrize("state", ["waiting-max", "blocked", "handed-off"])
def test_ci_silence_never_escalates_after_work_is_parked(tmp_path: Path, state: str) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "dev")
    board.factory = replace(board.factory, ci_silence_grace_minutes=1)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    board.poll()
    board.finish("codex")
    board.now[0] += 60
    board.poll()
    assert board.actions.pull_events == ["close", "reopen"]
    if state == "handed-off":
        board.dispatcher.record_terminal(REPO, "42", state)
    elif state == "waiting-max":
        board.post(
            pr, "question",
            "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\nWhich option?",
            "codex-login",
        )
    elif state == "blocked":
        board.post(
            pr, "blocked",
            f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=1/3 head={pr.head} "
            "verdict=BLOCKED risk=high -->\nNeeds Max.",
            "codex-login",
        )
    board.poll()
    assert board.state("42")["workflow_state"] == state
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    assert board.jobs("stuck") == []
    if state == "waiting-max":
        board.post(
            pr, "answer",
            "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nOption A.",
            "grok-login",
        )
        board.poll()
        assert board.outcome("answer") == "resumed-review"
    with board.queue.connect() as connection:
        assert connection.execute("SELECT post_reopen_state FROM ci_head_restart").fetchone()[0] == (
            "resolved" if state == "handed-off" else "waiting"
        )


@pytest.mark.parametrize("settled_by", ["closed-route-error", "linear-done", "linear-handoff"])
def test_other_settlement_paths_resolve_ci_incident(tmp_path: Path, settled_by: str) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.dispatcher.grok_delivery = PullDriverDelivery()
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")
    assert board.state("42")["stuck"]
    if settled_by == "closed-route-error":
        def bad_route(_ticket):
            raise RouteError("cannot route", "go")

        board.dispatcher._routed = bad_route
        pr.closed = True
        board.now[0] += STOPPED_POLL_SECONDS
        board.poll()
        expected = "abandoned"
    elif settled_by == "linear-done":
        assert board.dispatcher.linear_states._linear_done(REPO, "42", "building", True)
        expected = "done"
    else:
        assert board.dispatcher.linear_states._hand_off_externally(REPO, "42", "building", True)
        expected = "handed-off-externally"
    assert board.state("42")["workflow_state"] == expected
    assert not board.state("42")["stuck"]
    with board.queue.connect() as connection:
        assert connection.execute("SELECT post_reopen_state FROM ci_head_restart").fetchone()[0] == "resolved"
        assert connection.execute("SELECT 1 FROM driver_inbox WHERE job_id = ?", (wake["id"],)).fetchone() is None
    if settled_by == "linear-handoff":
        assert board.dispatcher.linear_states._resume_external(REPO, "42", expected, False)
        assert not board.state("42")["stuck"]


@pytest.mark.parametrize("relinquished", ["expired", "released"])
def test_resolved_ci_wake_is_not_claimed_again(tmp_path: Path, relinquished: str) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.dispatcher.grok_delivery = PullDriverDelivery()
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")
    pulled = claim_next(
        board.queue.path, claimer="orchestrator", now=lambda: board.now[0], lease_seconds=1000
    )
    assert pulled is not None and pulled.job_id == wake["id"]
    pr.ci[pr.head] = "success"
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert not board.state("42")["stuck"]
    if relinquished == "expired":
        board.now[0] += 1000
    else:
        assert release_wake(
            board.queue.path, wake["id"], lease_token=pulled.lease_token, now=lambda: board.now[0]
        )
    assert claim_next(board.queue.path, claimer="another", now=lambda: board.now[0]) is None


def test_failed_terminal_transition_keeps_ci_recovery_and_wake(tmp_path: Path) -> None:
    board, pr = ready_on_dev(tmp_path, grace=1)
    board.poll()
    board.now[0] += 60
    board.poll()
    board.dispatcher.grok_delivery = PullDriverDelivery()
    board.now[0] += 60
    board.poll()
    (wake,) = board.jobs("stuck")

    with board.queue.connect() as connection:
        connection.execute(
            """
            CREATE TRIGGER refuse_abandonment BEFORE UPDATE OF workflow_state ON ticket_state
            WHEN NEW.workflow_state = 'abandoned'
            BEGIN
                SELECT RAISE(ABORT, 'abandonment failed');
            END
            """
        )
    board.post(
        pr, "settle",
        "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator state=abandoned -->\nMax dropped it.",
        "grok-login",
    )
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome("settle") is None
    assert board.state("42")["workflow_state"] == "building"
    assert board.state("42")["stuck_reason"] == "ci-never-started"
    assert board.state("42")["stuck_wake_job_id"] == wake["id"]
    with board.queue.connect() as connection:
        assert connection.execute("SELECT post_reopen_state FROM ci_head_restart").fetchone()[0] == "escalated"
        assert connection.execute(
            "SELECT pull_state FROM driver_inbox WHERE job_id = ?", (wake["id"],)
        ).fetchone()[0] == "queued"
        connection.execute("DROP TRIGGER refuse_abandonment")
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome("settle") == "abandoned"
    assert not board.state("42")["stuck"]
    with board.queue.connect() as connection:
        assert connection.execute("SELECT post_reopen_state FROM ci_head_restart").fetchone()[0] == "resolved"
        assert connection.execute(
            "SELECT 1 FROM driver_inbox WHERE job_id = ?", (wake["id"],)
        ).fetchone() is None
