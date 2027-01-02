from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import cli
from lib.brief import render_brief
from lib.ci_lane import ci_lane
from lib.dashboard import collect_snapshot
from lib.dashboard_pages import floor, tickets
from lib.device_monitor import DeviceMonitor
from lib.device_pool import DevicePool
from lib.dispatch.constants import (
    BASE_UPDATE_GRACE_SECONDS,
    CI_INFRA_BLOCKED_REASON,
    CI_INFRA_WAIT_SECONDS,
    CI_SILENT_REASON,
    CI_SILENT_SECONDS,
    MAIN_FIX_PROOF_UNAVAILABLE,
    RETRY_REJECTION_NOTES,
    SHIP_ERROR_LIMIT,
)
from lib.dispatch.transitions import is_allowed_transition, load_model_transitions
from lib.dispatch.types import BaseCheck, RunJob, ci_on_base
from lib.dispatcher import CIResult, Dispatcher, TicketRef
from lib.factory_md import HoldConfig, parse_factory_md
from lib.github_actions import CheckFacts, GhResult, GitHubAdapterError, GitHubReviewActions
from lib.grok_delivery import PullDriverDelivery
from lib.job_state import LINK_DROP, LINK_DROP_BACKOFF_SECONDS, record_job_event
from lib.orch_yml import Project
from lib.orchestrator_pull import claim_next, finish_wake
from lib.poll.github import _required_checks_for
from lib.poll.graphql import PullSnapshot
from lib.poll_source import FedPulls, HTTPResult, LivePollSource
from lib.queue import STOPPED_BY_APPROVER
from lib.state_backup import RESTORED
from tests.merge_queue_support import APPROVE, PR, READY, BoardActions, sha
from tests.qa_support import evidence_verdict, qa_config, qa_report, scenarios
from tests.test_ci_rerun import RerunBoard, built, feed_main_fix
from tests.test_ci_workflow_dispatch import _DispatchPollGh, check_run, wf_run
from tests.test_remote_start import FakeTransport, config_of, machines_file
from tests.test_dispatcher import RETRY, TRUSTED_LOGINS, FakeGrokDelivery
from tests.test_github_actions import HEAD
from tests.test_hold_merge_queue import APPROVER, OK, relabel
from tests.test_live_poll import FACTORY, config as live_config, linear_issue
from tests.test_poll_tracked_read_cost import (
    REPAIR_FACTORY,
    REPO as POLLED_REPO,
    DispatchedRuns,
    GitHub,
    Poller,
    dispatched_shards,
    repair_pull,
)
from tests.test_ready_after_approve import approved_on_red_ci
from tests.test_review_before_ci import (
    board_with,
    built_with_ci_pending,
    ci_failure,
    reviewed_at_pending_ci,
)


def claims(board) -> list[tuple[str, int]]:
    claimed = []
    while (job := board.queue.claim("claude")) is not None:
        claimed.append((job.request.source_comment_id, job.request.attempt))
    return claimed


def test_a_ready_back_on_an_old_red_head_queues_its_fix(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=True)
    pr = built_with_ci_pending(board, sha(1))
    reviewed_at_pending_ci(board, pr, pr.head)
    pr.push(sha(2), ci="failure")
    board.post(pr, "approve-a", APPROVE.format(round="1/3", head=sha(1)), "codex-login")
    board.poll()
    assert board.outcome("approve-a") == "approve-ci-red-fix"
    board.finish("claude")
    pr.push(sha(1), ci="failure")
    ready = board.ready(pr, pr.head, "ready-back-to-a")
    board.poll()
    board.poll()

    assert board.outcome(ready) == "queued-ci-fix"
    assert claims(board) == [(ready, 1)]


def test_a_late_revise_after_a_failed_review_leaves_one_fix(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=True)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    board.poll()
    board.fail("codex")
    pr.ci[pr.head] = "failure"
    board.ready(pr, pr.head, "ready-after-review-process-failed")
    board.poll()
    revise = board.revise(pr, "1/3")
    board.poll()

    assert claims(board) == [(revise, 1)]


@pytest.mark.parametrize("verdict", ["revise", "approve"])
def test_a_red_ready_before_t6_retries_a_failed_fix_leaves_one_fix(
    tmp_path: Path, verdict: str
) -> None:
    board = board_with(tmp_path, on=True)
    pr = built_with_ci_pending(board, sha(1))
    reviewed_at_pending_ci(board, pr, pr.head)
    pr.ci[pr.head] = "failure"
    verdict_id = getattr(board, verdict)(pr, "1/3")
    board.poll()
    board.fail("claude")
    board.ready(pr, pr.head, "ready-before-fix-t6")
    board.poll()
    board.now[0] += 600
    board.poll()

    assert claims(board) == [(verdict_id, 2)]


@pytest.mark.parametrize("verdict", ["revise", "approve"])
def test_a_red_ready_after_a_failed_fix_readied_another_head_queues_a_fix(
    tmp_path: Path, verdict: str
) -> None:
    board = board_with(tmp_path, on=True)
    pr = built_with_ci_pending(board, sha(1))
    reviewed_at_pending_ci(board, pr, pr.head)
    pr.ci[pr.head] = "failure"
    getattr(board, verdict)(pr, "1/3")
    board.poll()
    fix = board.claim("claude")
    pr.push(sha(2), ci="pending")
    board.ready(pr, pr.head, "ready-b")
    board.poll()
    assert board.outcome("ready-b") == "queued-review"
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=None)
    pr.push(sha(1), ci="failure")
    board.ready(pr, pr.head, "ready-back-on-a")
    board.poll()
    board.now[0] += 600
    board.poll()

    assert board.outcome("ready-back-on-a") == "queued-ci-fix"
    assert claims(board) == [("ready-back-on-a", 1)]


@pytest.mark.parametrize("verdict", ["revise", "approve"])
def test_a_red_ready_waits_while_a_failed_fixs_ready_is_unread(
    tmp_path: Path, verdict: str
) -> None:
    board = board_with(tmp_path, on=True)
    pr = built_with_ci_pending(board, sha(1))
    reviewed_at_pending_ci(board, pr, pr.head)
    pr.ci[pr.head] = "failure"
    verdict_id = getattr(board, verdict)(pr, "1/3")
    board.poll()
    fix = board.claim("claude")
    pr.push(sha(2), ci="pending")
    board.ready(pr, pr.head, "ready-b")
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=None)
    pr.push(sha(1), ci="failure")
    board.ready(pr, pr.head, "ready-back-on-a")
    fresh_ticket = board.fresh_ticket

    def unavailable(ref):
        raise RuntimeError("temporary PR read failure")

    board.fresh_ticket = unavailable
    board.poll()
    assert board.outcome("ready-back-on-a") is None
    board.fresh_ticket = fresh_ticket
    board.now[0] += 600
    board.poll()
    board.poll()

    assert board.outcome("ready-b") == "stale-ready-head"
    assert board.outcome("ready-back-on-a") == "ci-red-in-flight"
    assert claims(board) == [(verdict_id, 2)]


CHECKS = ("build", "lint")


def naming_pending_checks(board) -> None:
    snapshot = board.snapshot

    def named(pr, *, fresh: bool = False):
        ticket = snapshot(pr, fresh=fresh)
        ci = {
            head: replace(result, pending=CHECKS) if result.status == "pending" else result
            for head, result in ticket.ci.items()
        }
        return replace(ticket, ci=ci)

    board.snapshot = named


def ci_waits(board) -> list[dict]:
    with board.queue.connect() as connection:
        rows = connection.execute("SELECT * FROM ci_waits").fetchall()
    return [{**dict(row), "checks": json.loads(row["checks"])} for row in rows]


def test_a_ready_held_for_pending_ci_is_recorded_until_it_is_handled(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    naming_pending_checks(board)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    since = board.now[0]
    board.poll()

    assert board.outcome(ready) is None
    assert ci_waits(board) == [{
        "repo": "owner/repo", "ticket_id": "42", "comment_id": ready, "head": sha(1),
        "reason": "ci-pending", "checks": list(CHECKS), "since": since, "next_round": 1,
    }]

    pr.ci[pr.head] = "success"
    board.poll()
    assert board.outcome(ready) == "queued-review"
    assert ci_waits(board) == []


def approved_then_pushed_pending(tmp_path: Path):
    board = board_with(tmp_path, on=False)
    pr = built_with_ci_pending(board, sha(1))
    pr.ci[sha(1)] = "success"
    board.ready(pr, sha(1))
    board.poll()
    board.finish("codex")
    pr.mergeable, pr.mergeable_state = None, None
    board.approve(pr)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    pr.push(sha(2), ci="pending")
    board.ready(pr, sha(2))
    board.poll()
    return board, pr


def test_a_ready_held_for_ci_after_an_approval_records_the_round_re_entry_queues(tmp_path: Path) -> None:
    board, pr = approved_then_pushed_pending(tmp_path)
    assert [(w["reason"], w["next_round"]) for w in ci_waits(board)] == [("ci-pending", 2)]

    pr.ci[sha(2)] = "success"
    board.poll()
    assert json.loads(board.jobs("review")[-1]["detail"])["round"] == "2/3"


def test_a_covered_ready_held_for_pending_ci_is_recorded_until_it_ships(tmp_path: Path) -> None:
    board, pr = approved_on_red_ci(tmp_path)
    naming_pending_checks(board)
    pr.ci[pr.head] = "pending"
    ready = board.ready(pr, pr.head, "ready-pending")
    board.poll()

    assert [(w["comment_id"], w["reason"], w["checks"]) for w in ci_waits(board)] == [
        (ready, "approved-ci-pending", list(CHECKS))
    ]

    pr.ci[pr.head] = "success"
    board.poll()
    assert board.outcome(ready) == "approval-covers:merge-queue"
    assert ci_waits(board) == []


def test_the_wait_clock_runs_from_the_first_ready_on_a_head_and_restarts_on_a_new_head(
    tmp_path: Path,
) -> None:
    board = board_with(tmp_path, on=False)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head, "ready-a")
    board.poll()
    since = board.now[0]
    board.ready(pr, pr.head, "ready-a-again")
    board.poll()
    board.poll()
    assert [(w["comment_id"], w["since"], w["checks"]) for w in ci_waits(board)] == [
        ("ready-a-again", since, [])
    ]

    pr.push(sha(2), ci="pending")
    board.ready(pr, pr.head, "ready-b")
    board.poll()
    assert [(w["comment_id"], w["head"], w["since"]) for w in ci_waits(board)] == [
        ("ready-b", sha(2), board.now[0])
    ]


CI_ENTRY = 'data-ci="'


def ci_html(snapshot: dict) -> str:
    html = floor.ci_row(snapshot)
    assert html.startswith('<div class="fl-dev fl-ci" id="fl-ci"')
    return html


def _cards_html(snapshot: dict) -> str:
    return "".join(
        tickets._card_html(tickets._card_model(card))
        for column in tickets.board(snapshot)["columns"]
        for card in column["cards"]
    )


def board_cards(board, tmp_path: Path) -> tuple[dict, str]:
    snapshot = collect_snapshot(board.queue.path, tmp_path / "log", now=board.now[0])
    return snapshot, _cards_html(snapshot) + ci_html(snapshot)


def test_a_green_ready_held_for_its_stack_is_no_longer_waiting_on_ci(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    assert [w["reason"] for w in ci_waits(board)] == ["ci-pending"]

    class StackHold:
        def feed_once(self):
            return None

        def review_base_unless_stacked(self, ticket, head, recover=None):
            return None

        def stacked_parent_facts(self, ticket):
            return None

        def pending_retarget(self, connection, ticket):
            return None

    board.dispatcher.feeder = StackHold()
    pr.ci[pr.head] = "success"
    board.poll()

    snapshot, markup = board_cards(board, tmp_path)
    assert board.outcome(ready) is None
    assert ci_waits(board) == []
    assert not snapshot["running"] and not snapshot["queued"]
    assert "waiting on CI" not in markup and CI_ENTRY not in markup


def test_a_deleted_ready_leaves_no_ci_wait(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    assert [w["comment_id"] for w in ci_waits(board)] == [ready]

    pr.comments = [comment for comment in pr.comments if comment.id != ready]
    board.poll()

    assert ci_waits(board) == []
    assert "waiting on CI" not in board_cards(board, tmp_path)[1]
    assert CI_ENTRY not in board_cards(board, tmp_path)[1]


def test_a_merged_ticket_leaves_no_ci_wait(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    board.poll()
    assert len(ci_waits(board)) == 1

    pr.closed = True
    pr.merged = True
    board.poll()

    assert board.state("42")["workflow_state"] == "merged"
    assert ci_waits(board) == []
    assert "waiting on CI" not in board_cards(board, tmp_path)[1]
    assert CI_ENTRY not in board_cards(board, tmp_path)[1]


def test_a_conflicting_ready_in_its_base_update_grace_is_waiting_on_ci(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    naming_pending_checks(board)
    pr = built_with_ci_pending(board, sha(1))
    snapshot = board.snapshot

    def unreported(pr, *, fresh: bool = False):
        ticket = snapshot(pr, fresh=fresh)
        return replace(ticket, ci={head: replace(ci, reported=False) for head, ci in ticket.ci.items()})

    board.snapshot = unreported
    pr.conflict()
    ready = board.ready(pr, pr.head)
    board.poll()

    shown, markup = board_cards(board, tmp_path)
    assert board.outcome(ready) is None
    assert [(w["comment_id"], w["reason"]) for w in ci_waits(board)] == [(ready, "ci-pending")]
    assert not shown["running"] and not shown["queued"]
    assert "waiting on CI" in markup and CI_ENTRY in markup

    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert board.jobs("fix")
    assert ci_waits(board) == []


def stale_head_ready(board, pr) -> None:
    board.ready(pr, sha(1), "ready-other")


def reviewer_ready(board, pr) -> None:
    board.post(pr, "ready-other", READY.format(head=pr.head), "codex-login")


@pytest.mark.parametrize(
    ("post_other", "other_outcome"),
    [
        (stale_head_ready, "stale-ready-head"),
        (reviewer_ready, "rejected-ready-author"),
    ],
)
def test_a_handled_ready_does_not_hide_another_pending_ready(
    tmp_path: Path, post_other, other_outcome: str
) -> None:
    board = board_with(tmp_path, on=False)
    pr = built_with_ci_pending(board, sha(2))
    current = board.ready(pr, pr.head, "ready-current")
    board.poll()
    assert board.outcome(current) is None
    post_other(board, pr)
    outcomes = []
    original = board.dispatcher._t2

    def traced(*args):
        result = original(*args)
        outcomes.append((args[1].id, result))
        return result

    board.dispatcher._t2 = traced
    board.poll()
    snapshot = collect_snapshot(board.queue.path, tmp_path / "log", now=board.now[0])
    cards = _cards_html(snapshot)
    lane = ci_html(snapshot)
    assert outcomes == [
        ("ready-current", (False, "ci-pending")),
        ("ready-other", (True, other_outcome)),
    ]
    assert [w["comment_id"] for w in ci_waits(board)] == ["ready-current"]
    assert not snapshot["running"] and not snapshot["queued"]
    assert "waiting on CI" in cards
    assert CI_ENTRY in lane
    assert ci_lane(snapshot)["cards"]["owner/repo#42"]["wait"]["step"] == "review"


NO_CI_BASE = "feature/upload-only-intake"


def on_base(board, base: str, *, ci_branches: tuple[str, ...] | None = ("dev", "main")) -> set[str]:
    board.factory = replace(board.factory, base_branch=base, ci_branches=ci_branches)
    reported: set[str] = set()
    snapshot = board.snapshot

    def based(pr, *, fresh: bool = False):
        ticket = replace(snapshot(pr, fresh=fresh), pr_base=base)
        ci = {
            head: ci_on_base(
                replace(result, reported=head in reported or result.status != "pending"),
                ticket.no_ci_base,
            )
            for head, result in ticket.ci.items()
        }
        return replace(ticket, ci=ci)

    board.snapshot = based
    return reported


def ci_events(board) -> list[tuple[str, str]]:
    with board.queue.connect() as connection:
        rows = connection.execute("SELECT head, status FROM ci_events").fetchall()
    return [tuple(row) for row in rows]


def ci_silent(board) -> list[tuple[str, str]]:
    with board.queue.connect() as connection:
        rows = connection.execute(
            "SELECT ticket_id, detail FROM needs_attention WHERE reason = ?", (CI_SILENT_REASON,)
        ).fetchall()
    return [tuple(row) for row in rows]


def test_a_ready_on_a_base_ci_never_runs_on_goes_to_review(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    on_base(board, NO_CI_BASE)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()

    assert board.outcome(ready) == "queued-review"
    assert [(job["recipient"], job["head"]) for job in board.jobs("review")] == [("codex", sha(1))]
    assert ci_waits(board) == []
    assert ci_events(board) == []
    board.now[0] += CI_SILENT_SECONDS * 3
    board.poll()
    assert ci_silent(board) == []


@pytest.mark.parametrize("on", [True, False])
def test_a_revise_on_a_base_ci_never_runs_on_queues_a_plain_fix(tmp_path: Path, on: bool) -> None:
    board = board_with(tmp_path, on=on)
    on_base(board, NO_CI_BASE)
    pr = built_with_ci_pending(board, sha(1))
    reviewed_at_pending_ci(board, pr, pr.head)
    revise = board.revise(pr, "1/3")
    board.poll()

    [fix] = [job for job in board.jobs("fix") if job["source_comment_id"] == revise]
    assert ci_failure(fix) is None
    assert ci_events(board) == []


@pytest.mark.parametrize("on", [True, False])
def test_an_approve_on_a_base_ci_never_runs_on_ships_without_recording_green(
    tmp_path: Path, on: bool
) -> None:
    board = board_with(tmp_path, on=on)
    on_base(board, NO_CI_BASE)
    pr = built_with_ci_pending(board, sha(1))
    reviewed_at_pending_ci(board, pr, pr.head)
    approve = board.approve(pr)
    board.poll()

    assert board.outcome(approve) == "merge-queue"
    assert ci_events(board) == []


@pytest.mark.parametrize(
    ("base", "ci_branches"),
    [("dev", ("dev", "main")), (NO_CI_BASE, None)],
    ids=["ci-base", "ci-branches-absent"],
)
def test_a_ready_with_unreported_ci_waits_where_ci_runs(
    tmp_path: Path, base: str, ci_branches: tuple[str, ...] | None
) -> None:
    board = board_with(tmp_path, on=False)
    on_base(board, base, ci_branches=ci_branches)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()

    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert [(w["comment_id"], w["reason"]) for w in ci_waits(board)] == [(ready, "ci-pending")]


SILENT_BASES = pytest.mark.parametrize(
    ("ci_branches", "where"),
    [
        (("dev", "main"), "on CI base dev"),
        (None, "on base dev (factory.md sets no ci.branches)"),
    ],
    ids=["ci-base", "ci-branches-absent"],
)


@SILENT_BASES
@pytest.mark.parametrize("reports", ["pending", "success"])
def test_ci_silent_raises_one_flag_until_ci_reports(
    tmp_path: Path, reports: str, ci_branches: tuple[str, ...] | None, where: str
) -> None:
    board = board_with(tmp_path, on=False)
    reported = on_base(board, "dev", ci_branches=ci_branches)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()
    assert ci_silent(board) == []

    board.now[0] += 20
    for _ in range(3):
        board.poll()
    assert ci_silent(board) == [
        ("42", f"no check run or status on {sha(1)[:12]} after 10 minutes {where}")
    ]
    assert [(w["comment_id"], w["reason"]) for w in ci_waits(board)] == [(ready, "ci-pending")]

    reported.add(pr.head)
    pr.ci[pr.head] = reports
    board.poll()
    assert ci_silent(board) == []
    assert board.outcome(ready) == (None if reports == "pending" else "queued-review")


def test_ci_without_ci_branches_that_reports_in_time_waits_then_reviews(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    reported = on_base(board, "dev", ci_branches=None)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    reported.add(pr.head)
    board.now[0] += CI_SILENT_SECONDS * 2
    for _ in range(3):
        board.poll()
    assert ci_silent(board) == []
    assert [(w["comment_id"], w["reason"]) for w in ci_waits(board)] == [(ready, "ci-pending")]

    pr.ci[pr.head] = "success"
    board.poll()
    assert ci_silent(board) == []
    assert board.outcome(ready) == "queued-review"


@SILENT_BASES
@pytest.mark.parametrize("verdict", ["approve", "revise"])
def test_ci_silent_after_an_early_review_raises_one_flag_until_ci_reports(
    tmp_path: Path, verdict: str, ci_branches: tuple[str, ...] | None, where: str
) -> None:
    board = board_with(tmp_path, on=True)
    reported = on_base(board, "dev", ci_branches=ci_branches)
    pr = built_with_ci_pending(board, sha(1))
    ready = board.ready(pr, pr.head)
    board.poll()
    assert board.outcome(ready) == "queued-review"
    board.finish("codex")
    getattr(board, verdict)(pr, "1/3")
    board.poll()
    board.now[0] += CI_SILENT_SECONDS - 20
    board.poll()
    assert ci_silent(board) == []

    board.now[0] += 20
    for _ in range(3):
        board.poll()
    assert ci_silent(board) == [
        ("42", f"no check run or status on {sha(1)[:12]} after 10 minutes {where}")
    ]

    reported.add(pr.head)
    board.poll()
    assert ci_silent(board) == []


def test_ci_silent_restarts_its_clock_on_a_new_head(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=False)
    on_base(board, "dev")
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head)
    board.poll()
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert len(ci_silent(board)) == 1

    pr.push(sha(2), ci="pending")
    board.ready(pr, sha(2))
    board.poll()
    assert ci_silent(board) == []
    board.now[0] += CI_SILENT_SECONDS
    board.poll()
    assert ci_silent(board) == [
        ("42", f"no check run or status on {sha(2)[:12]} after 10 minutes on CI base dev")
    ]


def needs_attention(board) -> list[tuple[str, str]]:
    with board.queue.connect() as connection:
        rows = connection.execute(
            "SELECT reason, detail FROM needs_attention WHERE reason != 'unverified-handoff'"
        ).fetchall()
    return [tuple(row) for row in rows]


def after_a_ci_fix(
    tmp_path: Path, *, steps: int | None, log: str | None = None
) -> tuple[RerunBoard, PR, str]:
    board, pr = built(tmp_path)
    if log is not None:
        board.dispatcher.ci_logs = lambda repo, run_id: {
            f"pytest-{job}": log for job in ("11", "21", "31")
        }
    board.dispatcher.ci_runs = lambda repo, run_id: (
        RunJob("31", "pytest-31", "completed", steps=steps),
    )
    board.red(pr, pr.head, "11")
    board.ready(pr, pr.head, "ready-red")
    board.poll()
    board.red(pr, pr.head, "21")
    board.poll()
    assert board.outcome("ready-red") == "queued-ci-fix"
    fix = board.claim("claude")
    board.red(pr, pr.head, "31")
    ready = board.ready(pr, pr.head, "ready-after-ci-fix")
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=ready)
    board.poll()
    return board, pr, ready


def test_a_same_head_ready_after_a_ci_fix_on_an_infra_red_waits_then_reviews_on_green(
    tmp_path: Path,
) -> None:
    board, pr, ready = after_a_ci_fix(tmp_path, steps=0)
    board.poll()
    jobs = [(job["action"], job["state"]) for job in board.jobs()]

    assert jobs == [("build", "done"), ("fix", "done")]
    assert needs_attention(board) == []
    assert board.outcome(ready) is None
    assert [(row["head"], row["reason"]) for row in ci_waits(board)] == [
        (pr.head, "ci-infra-wait")
    ]

    comments = list(pr.comments)
    pr.ci[pr.head] = "success"
    board.poll()
    board.poll()

    assert [(job["action"], job["head"]) for job in board.jobs("review")] == [("review", pr.head)]
    assert board.outcome(ready) == "queued-review"
    assert pr.comments == comments
    assert board.actions.notices == []
    assert ci_waits(board) == []


def test_an_infra_wait_past_its_limit_raises_one_flag_naming_the_cause_and_head(
    tmp_path: Path,
) -> None:
    board, pr, ready = after_a_ci_fix(tmp_path, steps=0)
    board.now[0] += CI_INFRA_WAIT_SECONDS - 60
    board.poll()
    assert needs_attention(board) == []

    board.now[0] += 60
    board.poll()
    board.poll()
    [(reason, detail)] = needs_attention(board)

    assert reason == CI_INFRA_BLOCKED_REASON
    assert pr.head in detail and "job not started" in detail
    assert board.outcome(ready) is None
    assert [job["action"] for job in board.jobs()] == ["build", "fix"]
    assert [row["reason"] for row in ci_waits(board)] == ["ci-infra-wait"]

    pr.ci[pr.head] = "success"
    board.poll()

    assert board.outcome(ready) == "queued-review"
    assert [job["head"] for job in board.jobs("review")] == [pr.head]
    assert needs_attention(board) == []


def test_a_rejected_ready_keeps_the_infra_flag_of_the_active_wait(tmp_path: Path) -> None:
    board, pr, ready = after_a_ci_fix(tmp_path, steps=0)
    board.now[0] += CI_INFRA_WAIT_SECONDS
    board.poll()
    board.poll()
    with board.queue.connect() as connection:
        raised = connection.execute("SELECT raised_at FROM needs_attention").fetchall()
    flagged = needs_attention(board)
    assert [reason for reason, _ in flagged] == [CI_INFRA_BLOCKED_REASON]

    reviewer_ready(board, pr)
    board.now[0] += 60
    board.poll()

    assert board.outcome("ready-other") == "rejected-ready-author"
    assert needs_attention(board) == flagged
    board.poll()
    with board.queue.connect() as connection:
        assert connection.execute("SELECT raised_at FROM needs_attention").fetchall() == raised
    assert [row["reason"] for row in ci_waits(board)] == ["ci-infra-wait"]

    pr.ci[pr.head] = "success"
    board.poll()

    assert board.outcome(ready) == "queued-review"
    assert needs_attention(board) == []


@pytest.mark.parametrize(
    ("steps", "log"),
    [(3, "test\tRun tests\t2026-11-18T10:00:00.0000000Z FAILED tests/test_x.py::test_y - assert 1\n"),
     (None, None)],
    ids=["code", "unknown"],
)
def test_a_same_head_ready_after_a_ci_fix_on_a_non_infra_red_is_dedupe_dropped_as_before(
    tmp_path: Path, steps: int | None, log: str | None
) -> None:
    board, pr, ready = after_a_ci_fix(tmp_path, steps=steps, log=log)

    assert board.outcome(ready) == "queued-ci-fix"
    assert [job["action"] for job in board.jobs()] == ["build", "fix"]
    assert [reason for reason, _ in needs_attention(board)] == ["dedupe-dropped"]
    assert ci_waits(board) == []


FACTORY_REPO = "maxharris1/factory"
MAIN_REPAIR_FACTORY_MD = (
    FACTORY.format(tickets="github", ship="handoff")
    .replace("  verify: none\n", "  verify: none\n  start_before_ci: true\n")
    .replace("skills: []\n---", "skills: []\nfeeder:\n  required_checks: ['test (*)']\n---")
)


def _repo_check_run(
    check_id: int,
    name: str,
    conclusion: str | None,
    started_at: str | None,
    workflow_run_id: int,
    *,
    repo: str = FACTORY_REPO,
    head: str = HEAD,
    status: str | None = None,
) -> dict:
    run = check_run(check_id, name, conclusion, started_at, workflow_run_id, status=status)
    run["head_sha"] = head
    run["details_url"] = f"https://github.com/{repo}/actions/runs/{workflow_run_id}/job/{check_id}"
    return run


def _routine_pr_checks(
    *,
    repo: str = FACTORY_REPO,
    head: str = HEAD,
    plan_conclusion: str | None = "success",
) -> tuple[list[dict], list[dict]]:
    checks = [
        _repo_check_run(10, "plan", plan_conclusion, "2026-11-25T01:38:00Z", 100, repo=repo, head=head),
        *(
            _repo_check_run(10 + idx, f"ci ({idx})", "success", "2026-11-25T01:38:05Z", 100, repo=repo, head=head)
            for idx in range(1, 6)
        ),
    ]
    workflows = [wf_run(100, "pull_request", ".github/workflows/ci.yml", "2026-11-25T01:37:55Z")]
    return checks, workflows


def _recorded_shard_pages(
    *,
    shard_job_id: int = 20,
    plan_conclusion: str | None = "success",
    repo: str = FACTORY_REPO,
    head: str = HEAD,
) -> tuple[list[dict], list[dict]]:
    checks = [
        _repo_check_run(10, "plan", plan_conclusion, "2026-11-25T01:38:00Z", 100, repo=repo, head=head),
        _repo_check_run(11, "ci", "success", "2026-11-25T01:38:05Z", 100, repo=repo, head=head),
        _repo_check_run(shard_job_id, "test (6)", "failure", "2026-11-25T01:40:00Z", 200, repo=repo, head=head),
    ]
    workflows = [
        wf_run(100, "pull_request", ".github/workflows/ci.yml", "2026-11-25T01:37:55Z"),
        wf_run(200, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:39:55Z"),
    ]
    return checks, workflows


def _dispatched_shard_pages(
    *,
    repo: str = FACTORY_REPO,
    head: str = HEAD,
    running_shards: tuple[int, ...] = (),
    run_id: int = 200,
) -> tuple[list[dict], list[dict]]:
    checks, workflows = _routine_pr_checks(repo=repo, head=head)
    for shard in range(1, 9):
        conclusion = None if shard in running_shards else "success"
        checks.append(
            _repo_check_run(
                200 + shard,
                f"test ({shard}/8)",
                conclusion,
                "2026-11-25T01:40:00Z",
                run_id,
                repo=repo,
                head=head,
            )
        )
    workflows.append(wf_run(run_id, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:39:55Z"))
    return checks, workflows


def _poll_ci(
    db_path: Path,
    checks: list[dict],
    workflows: list[dict],
    *,
    repo: str = FACTORY_REPO,
    number: str = "42",
    head: str = HEAD,
    branch: str = "factory/issue-900",
    labels: tuple[str, ...] = (),
) -> tuple[CIResult, _DispatchPollGh]:
    gh = _DispatchPollGh(MAIN_REPAIR_FACTORY_MD, checks, workflows)
    gh.head = head
    gh.pull = {
        "state": "open",
        "head": {"sha": head, "ref": branch},
        "base": {"ref": "main", "sha": "b" * 40},
        "labels": [{"name": label} for label in labels],
    }
    gh.issues = [
        {"number": int(number), "pull_request": {}, "labels": [{"name": label} for label in labels]}
    ]
    orch = replace(live_config(), projects=(Project(repo, factory_ref="main"),))
    source = LivePollSource(orch, gh_runner=gh, fed_pulls=FedPulls(db_path))
    try:
        (ticket,) = source.tracked_tickets((TicketRef(repo, number, "github"),))
    finally:
        source.close()
    return ticket.ci[head], gh


def _assert_no_dispatch_calls(calls: list[list[str]]) -> None:
    assert not any(
        "dispatches" in part or "workflow_dispatch" in part or part == "POST"
        for call in calls
        for part in call
    )


def _wire_proof_dispatch(
    board: RerunBoard,
    *,
    base_run_id: str = "900",
    workflow_id: int = 555,
    workflow_path: str = ".github/workflows/main.yml",
    outcome: str = "requested",
) -> list[tuple[str, int, str, str]]:
    dispatches: list[tuple[str, int, str, str]] = []
    board.base = {
        f"test ({shard}/8)": BaseCheck(
            f"test ({shard}/8)",
            "failure" if shard == 6 else "success",
            base_run_id,
            str(9000 + shard),
            sha(9),
        )
        for shard in range(1, 9)
    }
    board.dispatcher.ci_base_checks = board.base_checks
    board.dispatcher.ci_proof_workflow = lambda repo, run_id: (workflow_id, workflow_path)

    def dispatch(repo: str, wf_id: int, branch: str, head: str):
        dispatches.append((repo, wf_id, branch, head))
        return outcome

    board.dispatcher.ci_dispatch = dispatch
    return dispatches


def test_a_red_dispatched_shard_gates_a_main_repair_and_reaches_ci_repair(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42")

    checks, workflows = _recorded_shard_pages(shard_job_id=20, repo=FACTORY_REPO, head=pr.head)
    first_ci, first_gh = _poll_ci(board.queue.path, checks, workflows, repo=FACTORY_REPO, head=pr.head)
    _assert_no_dispatch_calls(first_gh.calls)
    assert first_ci.status == "failure"
    assert [(check.name, check.run_id, check.run_url) for check in first_ci.failed] == [
        ("test (6)", "200", f"https://github.com/{FACTORY_REPO}/actions/runs/200")
    ]

    pr.ci[pr.head] = first_ci
    ready = board.ready(pr, pr.head)
    board.poll()

    assert board.outcome(ready) is None
    assert board.reruns == [(FACTORY_REPO, "200")]
    assert board.ci_wait() == ["ci-rerun"]
    assert board.jobs("review") == []
    assert board.jobs("fix") == []

    rerun_checks, rerun_workflows = _recorded_shard_pages(shard_job_id=21, repo=FACTORY_REPO, head=pr.head)
    rerun_ci, rerun_gh = _poll_ci(board.queue.path, rerun_checks, rerun_workflows, repo=FACTORY_REPO, head=pr.head)
    _assert_no_dispatch_calls(rerun_gh.calls)
    assert rerun_ci.status == "failure"
    assert [(check.name, check.run_id, check.job_id) for check in rerun_ci.failed] == [
        ("test (6)", "200", "21")
    ]

    pr.ci[pr.head] = rerun_ci
    board.poll()

    assert board.outcome(ready) == "queued-ci-fix"
    assert board.jobs("review") == []
    [fix] = board.jobs("fix")
    evidence = json.loads(fix["detail"])["evidence"]["ci"]
    assert [(job["check"], job["run_id"]) for job in evidence["jobs"]] == [("test (6)", "200")]


def test_main_repair_dispatches_proof_once_holds_pending_and_delivers_evidence_before_review(
    tmp_path: Path,
) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    dispatches = _wire_proof_dispatch(board)

    routine_checks, routine_workflows = _routine_pr_checks(repo=FACTORY_REPO, head=pr.head)
    routine_ci, routine_gh = _poll_ci(board.queue.path, routine_checks, routine_workflows, repo=FACTORY_REPO, head=pr.head)
    _assert_no_dispatch_calls(routine_gh.calls)
    pr.ci[pr.head] = routine_ci

    ready = board.ready(pr, pr.head)
    board.poll()
    board.poll()

    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.state("42", repo=FACTORY_REPO)["review_round"] == 0
    assert board.ci_wait() == ["ci-pending"]
    assert board.actions.notices == []

    # Poller restart on the same DB must not dispatch a second time or queue review.
    restarted = Dispatcher(
        board.queue.path,
        board.queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=board.actions,
        grok_delivery=FakeGrokDelivery(),
        feeder=board.dispatcher.feeder,
        ci_base_checks=board.base_checks,
        ci_proof_workflow=board.dispatcher.ci_proof_workflow,
        ci_dispatch=board.dispatcher.ci_dispatch,
    )
    restarted.process(board.snapshot(pr))
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.jobs("review") == []
    assert board.state("42", repo=FACTORY_REPO)["review_round"] == 0

    # Seven green shards and one still running stay pending with no extra dispatch.
    running_checks, running_workflows = _dispatched_shard_pages(
        repo=FACTORY_REPO, head=pr.head, running_shards=(8,)
    )
    running_ci, _ = _poll_ci(board.queue.path, running_checks, running_workflows, repo=FACTORY_REPO, head=pr.head)
    pr.ci[pr.head] = running_ci
    board.poll()

    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.state("42", repo=FACTORY_REPO)["review_round"] == 0
    assert board.actions.notices == []

    # All eight shards green on dispatched run 200: deliver evidence before queuing review.
    review_jobs_at_comment: list[int] = []
    real_comment_once = board.actions.comment_once

    def spy_comment_once(ticket, body, marker):
        review_jobs_at_comment.append(len(board.jobs("review")))
        return real_comment_once(ticket, body, marker)

    board.actions.comment_once = spy_comment_once

    green_checks, green_workflows = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head, run_id=200)
    green_ci, _ = _poll_ci(board.queue.path, green_checks, green_workflows, repo=FACTORY_REPO, head=pr.head)
    pr.ci[pr.head] = green_ci
    board.poll()

    assert review_jobs_at_comment == [0]
    assert board.outcome(ready) == "queued-review"
    [review] = board.jobs("review")
    assert review["head"] == pr.head
    assert json.loads(review["detail"])["round"] == "1/3"
    assert len(board.actions.notices) == 1
    notice = board.actions.notices[0]
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/200" in notice
    assert pr.head in notice
    for shard in range(1, 9):
        assert f"test ({shard}/8)" in notice
        assert f"https://github.com/{FACTORY_REPO}/actions/runs/200/job/{200 + shard}" in notice

    # A repeat poll posts no duplicate evidence comment or dispatch.
    board.poll()
    assert len(board.actions.notices) == 1
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert len(board.jobs("review")) == 1


class WarmRepair:
    def __init__(self, tmp_path: Path):
        self.board = RerunBoard(tmp_path)
        self.board.factory = replace(
            self.board.factory, start_before_ci=True, required_checks=("test (*)",)
        )
        self.pr = self.board.open("42", HEAD, repo=POLLED_REPO)
        self.board.go(self.pr, "go")
        self.board.poll()
        self.board.finish("claude")
        feed_main_fix(self.board, tmp_path, repo=POLLED_REPO, ticket_id="42", issue=900)
        self.dispatches = _wire_proof_dispatch(self.board)
        self.github = GitHub(repair_pull(42, HEAD), factory=REPAIR_FACTORY)
        self.poller = Poller(self.github, "42", fed_pulls=FedPulls(self.board.queue.path))

    def push(self, head: str) -> None:
        self.github.pulls["42"].head = head
        self.pr.head = head

    def poll(self, times: int = 1) -> None:
        for _ in range(times):
            self.pr.ci = self.poller.cycle()["42"].ci
            self.board.poll()


def test_main_repair_ready_replay_through_a_warm_rollup_posts_proof_and_review_once(
    tmp_path: Path,
) -> None:
    repair = WarmRepair(tmp_path)
    board, pr = repair.board, repair.pr
    review_jobs_at_comment: list[int] = []
    comment_once = board.actions.comment_once

    def spy_comment_once(ticket, body, marker):
        review_jobs_at_comment.append(len(board.jobs("review")))
        return comment_once(ticket, body, marker)

    board.actions.comment_once = spy_comment_once
    ready = board.ready(pr, HEAD)
    repair.poll(times=4)

    assert repair.dispatches == [(POLLED_REPO, 555, "factory/issue-900", HEAD)]
    assert board.ci_wait() == ["ci-pending"]
    assert board.outcome(ready) is None
    assert board.jobs("review") == []

    repair.github.dispatched[HEAD] = dispatched_shards(HEAD)
    repair.poll()

    assert review_jobs_at_comment == [0]
    assert board.outcome(ready) == "queued-review"
    [review] = board.jobs("review")
    assert review["head"] == HEAD
    assert json.loads(review["detail"])["round"] == "1/3"
    [notice] = board.actions.notices
    for shard in range(1, 9):
        assert f"test ({shard}/8)" in notice
        assert f"https://github.com/{POLLED_REPO}/actions/runs/200/job/{200 + shard}" in notice

    repair.poll(times=3)

    assert board.actions.notices == [notice]
    assert len(board.jobs("review")) == 1
    assert repair.dispatches == [(POLLED_REPO, 555, "factory/issue-900", HEAD)]


def _two_half_runs(head: str) -> DispatchedRuns:
    first, second = dispatched_shards(head), dispatched_shards(head, run_id=300)
    return DispatchedRuns(
        first.check_runs[:4] + second.check_runs[4:], first.workflow_runs + second.workflow_runs
    )


@pytest.mark.parametrize(
    "proof",
    [
        lambda head: dispatched_shards(head, shard_8=None),
        lambda head: replace(dispatched_shards(head), unlisted=1),
        lambda head: DispatchedRuns([], []),
        _two_half_runs,
    ],
    ids=["pending-shard", "short-read", "missing-proof", "two-half-runs"],
)
def test_main_repair_hidden_shards_never_false_succeed(tmp_path: Path, proof) -> None:
    repair = WarmRepair(tmp_path)
    board = repair.board
    ready = board.ready(repair.pr, HEAD)
    repair.poll(times=3)

    repair.github.dispatched[HEAD] = proof(HEAD)
    repair.poll(times=3)

    assert board.outcome(ready) is None
    assert board.ci_wait() == ["ci-pending"]
    assert board.jobs("review") == []
    assert board.actions.notices == []
    assert repair.dispatches == [(POLLED_REPO, 555, "factory/issue-900", HEAD)]


def test_main_repair_hidden_red_shard_is_rerun_once_then_reaches_ci_repair(tmp_path: Path) -> None:
    repair = WarmRepair(tmp_path)
    board = repair.board
    ready = board.ready(repair.pr, HEAD)
    repair.poll(times=3)

    repair.github.dispatched[HEAD] = red = dispatched_shards(HEAD, shard_3="failure")
    repair.poll(times=2)
    assert board.outcome(ready) is None
    assert board.reruns == [(POLLED_REPO, "200")]

    job_url = f"https://github.com/{POLLED_REPO}/actions/runs/200/job/213"
    red.check_runs[2] |= {"id": 213, "details_url": job_url}
    repair.poll(times=2)

    assert board.outcome(ready) == "queued-ci-fix"
    assert board.reruns == [(POLLED_REPO, "200")]
    assert board.jobs("review") == []
    assert board.actions.notices == []
    assert repair.dispatches == [(POLLED_REPO, 555, "factory/issue-900", HEAD)]


def test_main_repair_proof_on_a_stale_revision_does_not_cover_the_new_head(tmp_path: Path) -> None:
    repair = WarmRepair(tmp_path)
    board, pr = repair.board, repair.pr
    board.ready(pr, HEAD)
    repair.poll(times=3)

    repair.github.dispatched[HEAD] = dispatched_shards(HEAD)
    repair.push(sha(2))
    ready = board.ready(pr, sha(2))
    repair.poll(times=4)

    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.actions.notices == []
    assert repair.dispatches == [
        (POLLED_REPO, 555, "factory/issue-900", HEAD),
        (POLLED_REPO, 555, "factory/issue-900", sha(2)),
    ]


def test_main_repair_with_running_shard_holds_review_without_dispatching(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    dispatches = _wire_proof_dispatch(board)

    checks, workflows = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head, running_shards=(8,))
    ci, _ = _poll_ci(board.queue.path, checks, workflows, repo=FACTORY_REPO, head=pr.head)
    pr.ci[pr.head] = ci
    ready = board.ready(pr, pr.head)
    board.poll()

    assert dispatches == []
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.state("42", repo=FACTORY_REPO)["review_round"] == 0
    assert board.ci_wait() == ["ci-pending"]


def test_main_repair_unannounced_green_holds_until_shards_pass_and_posts_evidence(
    tmp_path: Path,
) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    dispatches = _wire_proof_dispatch(board)

    pr.head = sha(2)
    routine_checks, routine_workflows = _routine_pr_checks(repo=FACTORY_REPO, head=pr.head)
    routine_ci, _ = _poll_ci(board.queue.path, routine_checks, routine_workflows, repo=FACTORY_REPO, head=pr.head)
    pr.ci[pr.head] = routine_ci
    board.poll()
    board.poll()

    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.jobs("review") == []
    assert board.actions.notices == []

    green_checks, green_workflows = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head, run_id=200)
    green_ci, _ = _poll_ci(board.queue.path, green_checks, green_workflows, repo=FACTORY_REPO, head=pr.head)
    pr.ci[pr.head] = green_ci
    board.poll()

    [review] = board.jobs("review")
    assert review["head"] == pr.head
    assert len(board.actions.notices) == 1
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/200" in board.actions.notices[0]
    assert pr.head in board.actions.notices[0]


@pytest.mark.parametrize(
    "case",
    ["ordinary", "label-only", "other-repo", "moved-ref", "stale-ready", "ambiguous-workflow", "evidence-retry"],
)
def test_main_repair_dispatch_guards(tmp_path: Path, case: str) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")

    if case == "other-repo":
        feed_main_fix(board, tmp_path, repo="other/repo", ticket_id="42")
    elif case in ("moved-ref", "stale-ready", "ambiguous-workflow", "evidence-retry"):
        feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)

    dispatches = _wire_proof_dispatch(board)
    gh_dispatch_calls: list[list[str]] = []
    if case == "moved-ref":
        def fake_dispatch_gh(argv, timeout):
            del timeout
            gh_dispatch_calls.append(list(argv))
            if any("/git/ref/heads/factory/issue-900" in part for part in argv):
                return GhResult(
                    0,
                    json.dumps(
                        {"ref": "refs/heads/factory/issue-900", "object": {"type": "commit", "sha": sha(8)}}
                    ),
                    "",
                )
            raise AssertionError(f"unexpected gh call: {argv}")

        board.dispatcher.ci_dispatch = GitHubReviewActions(runner=fake_dispatch_gh).dispatch_workflow
    elif case == "ambiguous-workflow":
        board.base = {
            "test (1/8)": BaseCheck("test (1/8)", "success", "900", "9001", sha(9)),
            "test (2/8)": BaseCheck("test (2/8)", "failure", "901", "9002", sha(9)),
        }
        board.dispatcher.ci_proof_workflow = lambda repo, run_id: (
            (555, ".github/workflows/main.yml") if run_id == "900" else (556, ".github/workflows/other.yml")
        )

    if case == "evidence-retry":
        failed_once = [False]
        real_comment_once = board.actions.comment_once

        def flaky_comment_once(ticket, body, marker):
            if not failed_once[0]:
                failed_once[0] = True
                raise RuntimeError("transient comment API failure")
            return real_comment_once(ticket, body, marker)

        board.actions.comment_once = flaky_comment_once
        green_checks, green_workflows = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head, run_id=200)
        pr.ci[pr.head], _ = _poll_ci(board.queue.path, green_checks, green_workflows, repo=FACTORY_REPO, head=pr.head)
        ready = board.ready(pr, pr.head)
        board.poll()
        assert board.outcome(ready) is None
        assert board.jobs("review") == []
        assert board.actions.notices == []

        board.poll()
        assert board.outcome(ready) == "queued-review"
        assert len(board.jobs("review")) == 1
        assert len(board.actions.notices) == 1
        return

    checks, workflows = _routine_pr_checks(
        repo=FACTORY_REPO,
        head=pr.head,
        plan_conclusion=None if case in ("ordinary", "label-only", "other-repo") else "success",
    )
    labels = ("main-fix",) if case == "label-only" else ()
    pr.ci[pr.head], gh = _poll_ci(
        board.queue.path, checks, workflows, repo=FACTORY_REPO, head=pr.head, labels=labels
    )
    _assert_no_dispatch_calls(gh.calls)

    ready_head = sha(2) if case == "stale-ready" else pr.head
    ready = board.ready(pr, ready_head)
    board.poll()
    board.poll()

    if case in ("ordinary", "label-only", "other-repo"):
        assert dispatches == []
        assert board.outcome(ready) == "queued-review"
        assert [job["head"] for job in board.jobs("review")] == [pr.head]
    elif case == "moved-ref":
        _assert_no_dispatch_calls(gh_dispatch_calls)
        assert len(gh_dispatch_calls) == 1
        assert board.outcome(ready) is None
        assert board.jobs("review") == []
        with board.queue.connect() as connection:
            outcomes = [
                row["outcome"]
                for row in connection.execute(
                    "SELECT outcome FROM ci_fresh_runs WHERE trigger = 'main-fix-proof'"
                ).fetchall()
            ]
        assert outcomes == ["moved"]
    elif case == "stale-ready":
        assert dispatches == []
        assert board.outcome(ready) == "stale-ready-head"
        assert board.jobs("review") == []
    elif case == "ambiguous-workflow":
        assert dispatches == []
        assert board.outcome(ready) is None
        assert board.jobs("review") == []


@pytest.mark.parametrize("case", ["ordinary", "label-only", "other-repo"])
def test_only_a_recorded_main_repair_gates_dispatched_shards(tmp_path: Path, case: str) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")

    labels: tuple[str, ...] = ()
    if case == "label-only":
        labels = ("main-fix",)
    elif case == "other-repo":
        feed_main_fix(board, tmp_path, repo="other/repo", ticket_id="42")

    checks, workflows = _recorded_shard_pages(repo=FACTORY_REPO, head=pr.head)
    polled_ci, gh = _poll_ci(board.queue.path, checks, workflows, repo=FACTORY_REPO, head=pr.head, labels=labels)
    _assert_no_dispatch_calls(gh.calls)
    assert polled_ci.status == "success"
    assert polled_ci.failed == ()

    pending_checks, pending_workflows = _recorded_shard_pages(plan_conclusion=None, repo=FACTORY_REPO, head=pr.head)
    pending_ci, pending_gh = _poll_ci(
        board.queue.path, pending_checks, pending_workflows, repo=FACTORY_REPO, head=pr.head, labels=labels
    )
    _assert_no_dispatch_calls(pending_gh.calls)
    assert pending_ci.status == "pending"
    assert pending_ci.failed == ()

    pr.ci[pr.head] = pending_ci
    ready = board.ready(pr, pr.head)
    board.poll()

    assert board.outcome(ready) == "queued-review"
    assert [job["head"] for job in board.jobs("review")] == [pr.head]
    assert board.jobs("fix") == []
    assert board.reruns == []


def test_last_read_cache_invalidates_when_pr_becomes_a_main_repair(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    checks, workflows = _recorded_shard_pages(repo=FACTORY_REPO, head=HEAD)
    gh = _DispatchPollGh(MAIN_REPAIR_FACTORY_MD, checks, workflows)
    gh.head = HEAD
    gh.pull = {"state": "open", "head": {"sha": HEAD}, "base": {"ref": "main", "sha": "b" * 40}}
    orch = replace(live_config(), projects=(Project(FACTORY_REPO, factory_ref="main"),))
    source = LivePollSource(orch, gh_runner=gh, fed_pulls=FedPulls(board.queue.path))
    try:
        project = orch.projects[0]
        factory = source._factory(project)
        pull = source._github_pull(project.repo, "42")
        snapshot = PullSnapshot(
            "42", "fp-1", pull, (), CheckFacts(HEAD, tuple(checks), {"total_count": 0})
        )
        before = source._github_ticket(project, factory, "42", snapshot=snapshot)
        assert before.ci[HEAD].status == "success"

        feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42")
        source._ticket_cache.clear()
        after = source._github_ticket(project, factory, "42", snapshot=snapshot)
        assert after.ci[HEAD].status == "failure"
        assert [check.name for check in after.ci[HEAD].failed] == ["test (6)"]
    finally:
        source.close()


def test_required_checks_for_main_fix_dedupes_and_respects_no_ci_base() -> None:
    factory_text = (
        FACTORY.format(tickets="github", ship="handoff")
        .replace(
            "skills: []\n---",
            "skills: []\nci:\n  branches: [main]\n  required_checks: [ci, 'test (*)']\n"
            "feeder:\n  required_checks: ['test (*)', lint]\n---",
        )
    )
    factory, findings = parse_factory_md(factory_text)
    assert factory is not None and not [f for f in findings if f.severity == "error"]
    main_pull = {"base": {"ref": "main"}}
    no_ci_pull = {"base": {"ref": "docs-only"}}

    assert _required_checks_for(factory, main_pull) == ("ci", "test (*)")
    assert _required_checks_for(factory, main_pull, main_fix=True) == ("ci", "test (*)", "lint")
    assert _required_checks_for(factory, no_ci_pull, main_fix=True) == ()

    fed_pulls = FedPulls()
    try:
        assert fed_pulls.main_fix(FACTORY_REPO, "42") is False
    finally:
        fed_pulls.close()


def test_linear_main_repair_gates_dispatched_shards_by_identifier(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    linear_factory_md = (
        FACTORY.format(tickets="linear", ship="handoff")
        .replace("skills: []\n---", "skills: []\nfeeder:\n  required_checks: ['test (*)']\n---")
    )
    checks, workflows = _recorded_shard_pages(repo="acme/widgets", head=HEAD)
    gh = _DispatchPollGh(linear_factory_md, checks, workflows)
    gh.head = HEAD
    gh.pull = {"state": "open", "head": {"sha": HEAD}, "base": {"ref": "main", "sha": "b" * 40}}

    def transport(url, headers, body, timeout):
        del url, headers, body, timeout
        return HTTPResult(200, json.dumps({"data": {"issue": linear_issue(identifier="AUT-42")}}))

    orch = live_config(linear=True)
    source = LivePollSource(
        orch,
        environ={"LINEAR_KEY": "secret-linear-key"},
        gh_runner=gh,
        linear_transport=transport,
        fed_pulls=FedPulls(board.queue.path),
    )
    try:
        (before,) = source.tracked_tickets((TicketRef("acme/widgets", "AUT-42", "linear"),))
        assert before.ci[HEAD].status == "success"

        feed_main_fix(
            board,
            tmp_path,
            repo="acme/widgets",
            ticket_id="AUT-42",
            issue=900,
            tracker="linear",
            pr_number="12",
        )
        source._ticket_cache.clear()
        (after,) = source.tracked_tickets((TicketRef("acme/widgets", "AUT-42", "linear"),))
        assert after.ci[HEAD].status == "failure"
        assert [check.name for check in after.ci[HEAD].failed] == ["test (6)"]
    finally:
        source.close()


def test_superseded_red_dispatched_shard_on_main_repair_reads_success(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42")
    checks = [
        _repo_check_run(10, "plan", "success", "2026-11-25T01:38:00Z", 100),
        _repo_check_run(11, "ci", "success", "2026-11-25T01:38:05Z", 100),
        _repo_check_run(20, "test (6)", "failure", "2026-11-25T01:40:00Z", 200),
        _repo_check_run(30, "test (6)", "success", "2026-11-25T01:45:00Z", 201),
    ]
    workflows = [
        wf_run(100, "pull_request", ".github/workflows/ci.yml", "2026-11-25T01:37:55Z"),
        wf_run(200, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:39:55Z"),
        wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z"),
    ]

    polled_ci, gh = _poll_ci(board.queue.path, checks, workflows)
    _assert_no_dispatch_calls(gh.calls)
    assert polled_ci.status == "success"
    assert polled_ci.failed == ()


def test_main_repair_partial_shards_hold_pending_and_later_red_shard_reaches_ci_repair(
    tmp_path: Path,
) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    dispatches = _wire_proof_dispatch(board)

    routine_checks, routine_workflows = _routine_pr_checks()
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, routine_checks, routine_workflows)
    ready = board.ready(pr, pr.head)
    board.poll()
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) is None

    # Complete check-runs page containing only shards 1-6 of 8 must not post proof or start review.
    rows, workflows = _dispatched_shard_pages()
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, rows[:-2], workflows)
    board.poll()

    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.state("42", repo=FACTORY_REPO)["review_round"] == 0
    assert board.actions.notices == []
    assert board.ci_wait() == ["ci-pending"]

    # When all 8 shards appear with shard 8 red, it reaches rerun and then CI repair.
    red_rows, red_workflows = _dispatched_shard_pages()
    red_rows[-1] = _repo_check_run(208, "test (8/8)", "failure", "2026-11-25T01:40:00Z", 200)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, red_rows, red_workflows)
    board.poll()

    assert board.outcome(ready) is None
    assert board.reruns == [(FACTORY_REPO, "200")]
    assert board.ci_wait() == ["ci-rerun"]
    assert board.jobs("review") == []
    assert board.jobs("fix") == []

    rerun_rows, rerun_workflows = _dispatched_shard_pages()
    rerun_rows[-1] = _repo_check_run(218, "test (8/8)", "failure", "2026-11-25T01:45:00Z", 200)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, rerun_rows, rerun_workflows)
    board.poll()

    assert board.outcome(ready) == "queued-ci-fix"
    assert board.jobs("review") == []
    [fix] = board.jobs("fix")
    evidence = json.loads(fix["detail"])["evidence"]["ci"]
    assert [(job["check"], job["run_id"]) for job in evidence["jobs"]] == [("test (8/8)", "200")]


def test_main_repair_incomplete_shards_hold_on_skipped_unannounced_and_unreadable_base(
    tmp_path: Path,
) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    _wire_proof_dispatch(board)

    # A skipped required shard is not a successful full shard set.
    skipped_rows, skipped_workflows = _dispatched_shard_pages()
    skipped_rows[-1] = _repo_check_run(208, "test (8/8)", "skipped", "2026-11-25T01:40:00Z", 200)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, skipped_rows, skipped_workflows)
    ready = board.ready(pr, pr.head)
    board.poll()

    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.actions.notices == []

    # An unannounced head with only shards 1-6 green must also stay held until all 8 pass.
    pr.head = sha(2)
    partial_rows, partial_workflows = _dispatched_shard_pages(head=pr.head)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, partial_rows[:-2], partial_workflows, head=pr.head)
    board.poll()

    assert board.jobs("review") == []
    assert board.actions.notices == []

    # When base checks fail transiently, hold until the shard inventory can be verified.
    base_failed = [False]
    real_base_checks = board.base_checks

    def flaky_base_checks(repo: str, branch: str):
        if not base_failed[0]:
            base_failed[0] = True
            raise GitHubAdapterError("temporary failure", http_status=503)
        return real_base_checks(repo, branch)

    board.dispatcher.ci_base_checks = flaky_base_checks
    full_rows, full_workflows = _dispatched_shard_pages(head=pr.head)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, full_rows, full_workflows, head=pr.head)
    board.poll()

    assert board.jobs("review") == []
    assert board.actions.notices == []

    board.poll()

    [review] = board.jobs("review")
    assert review["head"] == pr.head
    assert len(board.actions.notices) == 1
    for shard in range(1, 9):
        assert f"test ({shard}/8)" in board.actions.notices[0]


@pytest.mark.parametrize(
    "case",
    [
        "proof-workflow-503",
        "base-checks-503",
        "pre-post-ref-read-503",
        "ambiguous-post-not-retried",
        "permanent-workflow-404",
    ],
)
def test_main_repair_retries_transient_pre_dispatch_reads_without_duplicating_post(
    tmp_path: Path, case: str
) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    dispatches = _wire_proof_dispatch(board)

    lookups: list[tuple[str, str]] = []
    if case == "proof-workflow-503":
        def flaky_proof_workflow(repo: str, run_id: str) -> tuple[int, str]:
            lookups.append((repo, run_id))
            if len(lookups) == 1:
                raise GitHubAdapterError("temporary failure", http_status=503)
            return (555, ".github/workflows/main.yml")

        board.dispatcher.ci_proof_workflow = flaky_proof_workflow
    elif case == "base-checks-503":
        base_calls = [0]
        real_base_checks = board.base_checks

        def flaky_base_checks(repo: str, branch: str):
            base_calls[0] += 1
            if base_calls[0] == 1:
                raise GitHubAdapterError("temporary failure", http_status=503)
            return real_base_checks(repo, branch)

        board.dispatcher.ci_base_checks = flaky_base_checks
    elif case == "permanent-workflow-404":
        def missing_proof_workflow(repo: str, run_id: str) -> tuple[int, str]:
            lookups.append((repo, run_id))
            raise GitHubAdapterError("not found", http_status=404)

        board.dispatcher.ci_proof_workflow = missing_proof_workflow

    gh_calls: list[list[str]] = []
    if case in ("pre-post-ref-read-503", "ambiguous-post-not-retried"):
        ref_reads = [0]

        def fake_dispatch_gh(argv, timeout):
            del timeout
            gh_calls.append(list(argv))
            if any("/git/ref/heads/factory/issue-900" in part for part in argv):
                ref_reads[0] += 1
                if case == "pre-post-ref-read-503" and ref_reads[0] == 1:
                    return GhResult(1, "", "gh: Service Unavailable (HTTP 503)")
                return GhResult(
                    0,
                    json.dumps(
                        {"ref": "refs/heads/factory/issue-900", "object": {"type": "commit", "sha": pr.head}}
                    ),
                    "",
                )
            if any("/actions/workflows/555/dispatches" in part for part in argv):
                if case == "ambiguous-post-not-retried":
                    return GhResult(1, "", "gh: Service Unavailable (HTTP 503)")
                return GhResult(0, "", "")
            raise AssertionError(f"unexpected gh call: {argv}")

        board.dispatcher.ci_dispatch = GitHubReviewActions(runner=fake_dispatch_gh).dispatch_workflow

    routine_checks, routine_workflows = _routine_pr_checks()
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, routine_checks, routine_workflows)
    ready = board.ready(pr, pr.head)

    for _ in range(4):
        board.now[0] += 60
        board.poll()

    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.ci_wait() == ["ci-pending"]
    with board.queue.connect() as connection:
        outcomes = [
            row["outcome"]
            for row in connection.execute(
                "SELECT outcome FROM ci_fresh_runs WHERE trigger = 'main-fix-proof'"
            ).fetchall()
        ]

    if case == "proof-workflow-503":
        assert lookups == [(FACTORY_REPO, "900"), (FACTORY_REPO, "900")]
        assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
        assert outcomes == ["requested"]
    elif case == "base-checks-503":
        assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
        assert outcomes == ["requested"]
    elif case == "pre-post-ref-read-503":
        posts = [call for call in gh_calls if "POST" in call]
        ref_gets = [call for call in gh_calls if any("/git/ref/heads/" in part for part in call)]
        assert len(ref_gets) == 2
        assert len(posts) == 1
        assert outcomes == ["requested"]
    elif case == "ambiguous-post-not-retried":
        posts = [call for call in gh_calls if "POST" in call]
        assert len(posts) == 1
        assert outcomes == ["ambiguous"]
    elif case == "permanent-workflow-404":
        assert lookups == [(FACTORY_REPO, "900")]
        assert dispatches == []
        assert outcomes == ["unavailable"]


def test_main_repair_newer_partial_run_holds_pending_instead_of_borrowing_prior_run(
    tmp_path: Path,
) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    dispatches = _wire_proof_dispatch(board)

    routine_checks, routine_workflows = _routine_pr_checks()
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, routine_checks, routine_workflows)
    ready = board.ready(pr, pr.head)
    board.poll()
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) is None

    # Failed run 200 (shard 1 red, shards 2-8 green) plus a newer workflow_dispatch
    # run 201 with only shards 1-6 green must not borrow shards 7-8 from run 200.
    rows, workflows = _dispatched_shard_pages()
    rows[-8]["conclusion"] = "failure"
    run_201_partial = [
        _repo_check_run(300 + shard, f"test ({shard}/8)", "success", "2026-11-25T01:45:00Z", 201)
        for shard in range(1, 7)
    ]
    workflows_201 = [
        *workflows,
        wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z"),
    ]
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, [*rows, *run_201_partial], workflows_201)
    board.poll()

    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.state("42", repo=FACTORY_REPO)["review_round"] == 0
    assert board.actions.notices == []
    assert board.ci_wait() == ["ci-pending"]

    # Adding green shard 7 and red shard 8 to run 201 reaches rerun and CI repair.
    run_201_red = [
        *run_201_partial,
        _repo_check_run(307, "test (7/8)", "success", "2026-11-25T01:45:00Z", 201),
        _repo_check_run(308, "test (8/8)", "failure", "2026-11-25T01:45:00Z", 201),
    ]
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, [*rows, *run_201_red], workflows_201)
    board.poll()

    assert board.outcome(ready) is None
    assert board.reruns == [(FACTORY_REPO, "201")]
    assert board.ci_wait() == ["ci-rerun"]
    assert board.jobs("review") == []
    assert board.jobs("fix") == []

    run_201_rerun_red = [
        *run_201_partial,
        _repo_check_run(307, "test (7/8)", "success", "2026-11-25T01:45:00Z", 201),
        _repo_check_run(318, "test (8/8)", "failure", "2026-11-25T01:50:00Z", 201),
    ]
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, [*rows, *run_201_rerun_red], workflows_201)
    board.poll()

    assert board.outcome(ready) == "queued-ci-fix"
    assert board.jobs("review") == []
    [fix] = board.jobs("fix")
    evidence = json.loads(fix["detail"])["evidence"]["ci"]
    assert [(job["check"], job["run_id"]) for job in evidence["jobs"]] == [("test (8/8)", "201")]


def test_main_repair_multi_run_evidence_unannounced_rerun_and_non_fraction_groups(
    tmp_path: Path,
) -> None:
    # 1. Control: all 8 shards green on run 201 after failed run 200 links only run 201.
    board = RerunBoard(tmp_path / "control")
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", HEAD, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, tmp_path / "control", repo=FACTORY_REPO, ticket_id="42", issue=900)
    _wire_proof_dispatch(board)

    rows, workflows = _dispatched_shard_pages()
    rows[-8]["conclusion"] = "failure"
    run_201_green = [
        _repo_check_run(300 + shard, f"test ({shard}/8)", "success", "2026-11-25T01:45:00Z", 201)
        for shard in range(1, 9)
    ]
    workflows_201 = [
        *workflows,
        wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z"),
    ]
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, [*rows, *run_201_green], workflows_201)
    ready = board.ready(pr, pr.head)
    board.poll()

    assert board.outcome(ready) == "queued-review"
    [review] = board.jobs("review")
    assert json.loads(review["detail"])["round"] == "1/3"
    assert len(board.actions.notices) == 1
    notice = board.actions.notices[0]
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/201" in notice
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/200" not in notice
    for shard in range(1, 9):
        assert f"https://github.com/{FACTORY_REPO}/actions/runs/201/job/{300 + shard}" in notice

    # 2. Unannounced green head: failed run 200 + partial run 201 holds; complete run 201 proves.
    board.finish("codex")
    pr.head = sha(2)
    rows2, wf2 = _dispatched_shard_pages(head=pr.head)
    rows2[-8]["conclusion"] = "failure"
    run_201_partial_2 = [
        _repo_check_run(
            300 + shard, f"test ({shard}/8)", "success", "2026-11-25T01:45:00Z", 201, head=pr.head
        )
        for shard in range(1, 7)
    ]
    wf2_201 = [
        *wf2,
        wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z"),
    ]
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, [*rows2, *run_201_partial_2], wf2_201, head=pr.head)
    board.poll()

    assert [job["head"] for job in board.jobs("review")] == [HEAD]
    assert len(board.actions.notices) == 1

    run_201_green_2 = [
        *run_201_partial_2,
        _repo_check_run(307, "test (7/8)", "success", "2026-11-25T01:45:00Z", 201, head=pr.head),
        _repo_check_run(308, "test (8/8)", "success", "2026-11-25T01:45:00Z", 201, head=pr.head),
    ]
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, [*rows2, *run_201_green_2], wf2_201, head=pr.head)
    board.poll()

    assert [job["head"] for job in board.jobs("review")] == [HEAD, pr.head]
    assert len(board.actions.notices) == 2
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/201" in board.actions.notices[1]
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/200" not in board.actions.notices[1]

    # 3. Post-CI-failure rerun path: partial run 201 must not reset recorded ci_events failure.
    rerun_board = RerunBoard(tmp_path / "rerun")
    rerun_board.factory = replace(
        rerun_board.factory, start_before_ci=True, required_checks=("test (*)",)
    )
    rpr = rerun_board.open("42", HEAD, repo=FACTORY_REPO)
    rerun_board.go(rpr, "go")
    rerun_board.poll()
    rerun_board.finish("claude")
    feed_main_fix(rerun_board, tmp_path / "rerun", repo=FACTORY_REPO, ticket_id="42", issue=900)
    _wire_proof_dispatch(rerun_board)

    r_rows, r_wf = _dispatched_shard_pages()
    r_rows[-8]["conclusion"] = "failure"
    rpr.ci[rpr.head], _ = _poll_ci(rerun_board.queue.path, r_rows, r_wf)
    r_ready = rerun_board.ready(rpr, rpr.head)
    rerun_board.poll()
    assert rerun_board.reruns == [(FACTORY_REPO, "200")]

    r_rows_rerun, _ = _dispatched_shard_pages()
    r_rows_rerun[-8] = _repo_check_run(211, "test (1/8)", "failure", "2026-11-25T01:42:00Z", 200)
    rpr.ci[rpr.head], _ = _poll_ci(rerun_board.queue.path, r_rows_rerun, r_wf)
    rerun_board.poll()
    assert rerun_board.outcome(r_ready) == "queued-ci-fix"
    rerun_board.finish("claude")

    r_wf_201 = [
        *r_wf,
        wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z"),
    ]
    rpr.ci[rpr.head], _ = _poll_ci(
        rerun_board.queue.path, [*r_rows_rerun, *run_201_green[:6]], r_wf_201
    )
    rerun_board.poll()

    assert rerun_board.jobs("review") == []
    assert rerun_board.actions.notices == []
    with rerun_board.queue.connect() as connection:
        ci_row = connection.execute(
            "SELECT status, gate_count_after FROM ci_events WHERE ticket_id = '42' AND head = ?",
            (rpr.head,),
        ).fetchone()
    assert (ci_row["status"], ci_row["gate_count_after"]) == ("failure", 1)

    # 4. Non-fraction shards sharing a base run and multi-workflow required checks.
    multi_board = RerunBoard(tmp_path / "multi")
    multi_board.factory = replace(
        multi_board.factory, start_before_ci=True, required_checks=("test (*)", "plan")
    )
    mpr = multi_board.open("42", HEAD, repo=FACTORY_REPO)
    multi_board.go(mpr, "go")
    multi_board.poll()
    multi_board.finish("claude")
    feed_main_fix(multi_board, tmp_path / "multi", repo=FACTORY_REPO, ticket_id="42", issue=900)
    _wire_proof_dispatch(multi_board)
    multi_board.base = {
        **{
            f"test ({shard})": BaseCheck(
                f"test ({shard})", "success", "900", str(9000 + shard), sha(9)
            )
            for shard in range(1, 5)
        },
        "plan": BaseCheck("plan", "success", "901", "9101", sha(9)),
    }

    routine_m, wf_m = _routine_pr_checks()
    nf_200 = [
        _repo_check_run(201, "test (1)", "failure", "2026-11-25T01:40:00Z", 200),
        _repo_check_run(202, "test (2)", "success", "2026-11-25T01:40:00Z", 200),
        _repo_check_run(203, "test (3)", "success", "2026-11-25T01:40:00Z", 200),
        _repo_check_run(204, "test (4)", "success", "2026-11-25T01:40:00Z", 200),
    ]
    nf_201_partial = [
        _repo_check_run(301, "test (1)", "success", "2026-11-25T01:45:00Z", 201),
        _repo_check_run(302, "test (2)", "success", "2026-11-25T01:45:00Z", 201),
    ]
    wf_m_201 = [
        *wf_m,
        wf_run(200, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:39:55Z"),
        wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z"),
    ]
    mpr.ci[mpr.head], _ = _poll_ci(
        multi_board.queue.path, [*routine_m, *nf_200, *nf_201_partial], wf_m_201
    )
    m_ready = multi_board.ready(mpr, mpr.head)
    multi_board.poll()

    assert multi_board.outcome(m_ready) is None
    assert multi_board.jobs("review") == []
    assert multi_board.actions.notices == []

    nf_201_full = [
        *nf_201_partial,
        _repo_check_run(303, "test (3)", "success", "2026-11-25T01:45:00Z", 201),
        _repo_check_run(304, "test (4)", "success", "2026-11-25T01:45:00Z", 201),
    ]
    mpr.ci[mpr.head], _ = _poll_ci(
        multi_board.queue.path, [*routine_m, *nf_200, *nf_201_full], wf_m_201
    )
    multi_board.poll()

    assert multi_board.outcome(m_ready) == "queued-review"
    assert len(multi_board.actions.notices) == 1
    m_notice = multi_board.actions.notices[0]
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/100" in m_notice
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/201" in m_notice
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/200" not in m_notice


def _setup_main_repair_board(
    path: Path, *, head: str = HEAD, outcome: str = "requested"
) -> tuple[RerunBoard, PR, list[tuple[str, int, str, str]]]:
    board = RerunBoard(path)
    board.factory = replace(board.factory, start_before_ci=True, required_checks=("test (*)",))
    pr = board.open("42", head, repo=FACTORY_REPO)
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    feed_main_fix(board, path, repo=FACTORY_REPO, ticket_id="42", issue=900)
    dispatches = _wire_proof_dispatch(board, outcome=outcome)
    return board, pr, dispatches


def _restarted_dispatcher(board: RerunBoard) -> Dispatcher:
    return Dispatcher(
        board.queue.path,
        board.queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=board.actions,
        grok_delivery=FakeGrokDelivery(),
        feeder=board.dispatcher.feeder,
        ci_base_checks=board.base_checks,
        ci_proof_workflow=board.dispatcher.ci_proof_workflow,
        ci_dispatch=board.dispatcher.ci_dispatch,
    )


def test_main_repair_proof_survives_restart_in_flight_ambiguity_and_head_change(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    d_board, d_pr, d_dispatches = _setup_main_repair_board(tmp_path / "dispatching")
    dispatched_at = d_board.now[0]
    dispatched_iso = datetime.fromtimestamp(dispatched_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with d_board.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO ci_fresh_runs
                (repo, ticket_id, head, trigger, outcome, run_ids, requested_at, detail)
            VALUES (?, ?, ?, 'main-fix-proof', 'dispatching', ?, ?, NULL)
            """,
            (
                FACTORY_REPO.lower(),
                "42",
                d_pr.head,
                json.dumps({"path": ".github/workflows/main.yml", "workflow_id": 555}, sort_keys=True),
                dispatched_at,
            ),
        )
    routine_checks, routine_workflows = _routine_pr_checks(repo=FACTORY_REPO, head=d_pr.head)
    d_pr.ci[d_pr.head], _ = _poll_ci(d_board.queue.path, routine_checks, routine_workflows, head=d_pr.head)
    d_ready = d_board.ready(d_pr, d_pr.head)
    d_board.poll()
    d_board.now[0] = dispatched_at + CI_SILENT_SECONDS - 1
    _restarted_dispatcher(d_board).process(d_board.snapshot(d_pr))

    assert d_dispatches == []
    assert d_board.attention(reason) == []
    assert d_board.jobs(reason) == []
    assert d_board.outcome(d_ready) is None
    assert d_board.jobs("review") == []

    d_board.now[0] = dispatched_at + CI_SILENT_SECONDS
    d_board.poll()
    d_board.poll()
    _restarted_dispatcher(d_board).process(d_board.snapshot(d_pr))

    assert d_dispatches == []
    [d_flag] = d_board.attention(reason)
    assert len(d_flag) <= SHIP_ERROR_LIMIT
    for token in (
        "dispatching",
        dispatched_iso,
        d_pr.head[:12],
        ".github/workflows/main.yml",
        "factory/issue-900",
        "10m",
        "dispatch .github/workflows/main.yml on factory/issue-900 by hand, or push a new head",
    ):
        assert token in d_flag
    [d_wake] = d_board.jobs(reason)
    assert d_wake["head"] == d_pr.head
    assert json.loads(d_wake["detail"])["detail"] == d_flag

    a_board, a_pr, a_dispatches = _setup_main_repair_board(tmp_path / "ambiguous", outcome="ambiguous")
    a_checks, a_wf = _routine_pr_checks(repo=FACTORY_REPO, head=a_pr.head)
    a_pr.ci[a_pr.head], _ = _poll_ci(a_board.queue.path, a_checks, a_wf, head=a_pr.head)
    a_ready = a_board.ready(a_pr, a_pr.head)
    a_board.poll()
    with a_board.queue.connect() as connection:
        ambiguous_at = float(
            connection.execute(
                "SELECT requested_at FROM ci_fresh_runs WHERE trigger = 'main-fix-proof' AND head = ?",
                (a_pr.head,),
            ).fetchone()["requested_at"]
        )
    ambiguous_iso = datetime.fromtimestamp(ambiguous_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    a_board.now[0] = ambiguous_at + CI_SILENT_SECONDS - 60
    a_board.poll()

    assert a_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", a_pr.head)]
    assert a_board.attention(reason) == []
    assert a_board.jobs(reason) == []

    a_board.now[0] = ambiguous_at + CI_SILENT_SECONDS
    a_board.poll()
    a_board.poll()

    assert a_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", a_pr.head)]
    [a_flag] = a_board.attention(reason)
    assert len(a_flag) <= SHIP_ERROR_LIMIT
    for token in (
        "ambiguous",
        ambiguous_iso,
        a_pr.head[:12],
        ".github/workflows/main.yml",
        "factory/issue-900",
        "10m",
        "dispatch .github/workflows/main.yml on factory/issue-900 by hand, or push a new head",
    ):
        assert token in a_flag
    [a_wake] = a_board.jobs(reason)
    assert a_wake["head"] == a_pr.head

    a_pr.ci[a_pr.head] = CIResult("pending", reported=True, observation_complete=False)
    a_board.poll()
    assert a_board.attention(reason) == [a_flag]

    run_checks, run_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=a_pr.head, running_shards=(8,))
    a_pr.ci[a_pr.head], _ = _poll_ci(a_board.queue.path, run_checks, run_wf, head=a_pr.head)
    a_board.poll()
    assert a_board.attention(reason) == []
    assert a_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", a_pr.head)]
    assert a_board.jobs("review") == []

    green_checks, green_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=a_pr.head, run_id=200)
    a_pr.ci[a_pr.head], _ = _poll_ci(a_board.queue.path, green_checks, green_wf, head=a_pr.head)
    a_board.poll()
    assert a_board.attention(reason) == []
    assert a_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", a_pr.head)]
    assert a_board.outcome(a_ready) == "queued-review"
    assert len(a_board.actions.notices) == 1
    assert [job["head"] for job in a_board.jobs("review")] == [a_pr.head]

    g_board, g_pr, g_dispatches = _setup_main_repair_board(tmp_path / "preexisting-green")
    g_checks, g_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=g_pr.head, run_id=300)
    g_pr.ci[g_pr.head], _ = _poll_ci(g_board.queue.path, g_checks, g_wf, head=g_pr.head)
    g_ready = g_board.ready(g_pr, g_pr.head)
    g_board.poll()
    assert g_dispatches == []
    assert g_board.outcome(g_ready) == "queued-review"
    assert len(g_board.actions.notices) == 1
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/300" in g_board.actions.notices[0]

    inf_board, inf_pr, inf_dispatches = _setup_main_repair_board(tmp_path / "preexisting-inflight")
    inf_run_checks, inf_run_wf = _dispatched_shard_pages(
        repo=FACTORY_REPO, head=inf_pr.head, running_shards=(8,), run_id=301
    )
    inf_pr.ci[inf_pr.head], _ = _poll_ci(inf_board.queue.path, inf_run_checks, inf_run_wf, head=inf_pr.head)
    inf_ready = inf_board.ready(inf_pr, inf_pr.head)
    inf_board.poll()
    assert inf_dispatches == []
    assert inf_board.outcome(inf_ready) is None
    assert inf_board.jobs("review") == []

    inf_done_checks, inf_done_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=inf_pr.head, run_id=301)
    inf_pr.ci[inf_pr.head], _ = _poll_ci(inf_board.queue.path, inf_done_checks, inf_done_wf, head=inf_pr.head)
    inf_board.poll()
    assert inf_dispatches == []
    assert inf_board.outcome(inf_ready) == "queued-review"
    assert len(inf_board.actions.notices) == 1
    assert f"https://github.com/{FACTORY_REPO}/actions/runs/301" in inf_board.actions.notices[0]

    h_board, h_pr, h_dispatches = _setup_main_repair_board(tmp_path / "head-change", outcome="ambiguous")
    head_a = h_pr.head
    ha_checks, ha_wf = _routine_pr_checks(repo=FACTORY_REPO, head=head_a)
    h_pr.ci[head_a], _ = _poll_ci(h_board.queue.path, ha_checks, ha_wf, head=head_a)
    ready_a = h_board.ready(h_pr, head_a)
    h_board.poll()
    h_board.now[0] += CI_SILENT_SECONDS
    h_board.poll()
    assert len(h_board.attention(reason)) == 1
    assert head_a[:12] in h_board.attention(reason)[0]
    assert len(h_board.jobs(reason)) == 1

    head_b = sha(2)
    h_pr.head = head_b
    h_pr.ci[head_b] = CIResult("pending", reported=False)
    ha_green_checks, ha_green_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=head_a, run_id=400)
    h_pr.ci[head_a], _ = _poll_ci(h_board.queue.path, ha_green_checks, ha_green_wf, head=head_a)
    h_board.poll()
    assert h_board.outcome(ready_a) == "stale-ready-head"
    assert h_board.attention(reason) == []
    assert h_board.jobs("review") == []

    hb_checks, hb_wf = _routine_pr_checks(repo=FACTORY_REPO, head=head_b)
    h_pr.ci[head_b], _ = _poll_ci(h_board.queue.path, hb_checks, hb_wf, head=head_b)
    ready_b = h_board.ready(h_pr, head_b, "ready-b")
    h_board.poll()
    h_board.poll()
    assert h_dispatches == [
        (FACTORY_REPO, 555, "factory/issue-900", head_a),
        (FACTORY_REPO, 555, "factory/issue-900", head_b),
    ]
    assert h_board.outcome(ready_b) is None
    assert h_board.jobs("review") == []
    assert h_board.actions.notices == []

    hb_green_checks, hb_green_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=head_b, run_id=401)
    h_pr.ci[head_b], _ = _poll_ci(h_board.queue.path, hb_green_checks, hb_green_wf, head=head_b)
    h_board.poll()
    assert h_board.outcome(ready_b) == "queued-review"
    assert [job["head"] for job in h_board.jobs("review")] == [head_b]
    assert len(h_board.actions.notices) == 1
    assert head_b in h_board.actions.notices[0]
    assert head_a not in h_board.actions.notices[0]


def test_main_repair_bad_results_cannot_satisfy_and_unavailable_exposes_one_reason(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    s_board, s_pr, _ = _setup_main_repair_board(tmp_path / "superseded")
    run_200_green, wf_200 = _dispatched_shard_pages(repo=FACTORY_REPO, head=s_pr.head, run_id=200)
    run_201_partial = [
        _repo_check_run(300 + shard, f"test ({shard}/8)", "success", "2026-11-25T01:45:00Z", 201, head=s_pr.head)
        for shard in range(1, 7)
    ]
    wf_201 = [*wf_200, wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z")]
    s_pr.ci[s_pr.head], _ = _poll_ci(s_board.queue.path, [*run_200_green, *run_201_partial], wf_201, head=s_pr.head)
    s_ready = s_board.ready(s_pr, s_pr.head)
    s_board.poll()
    assert s_board.outcome(s_ready) is None
    assert s_board.jobs("review") == []
    assert s_board.actions.notices == []

    run_201_skipped = [
        *run_201_partial,
        _repo_check_run(307, "test (7/8)", "success", "2026-11-25T01:45:00Z", 201, head=s_pr.head),
        _repo_check_run(308, "test (8/8)", "skipped", "2026-11-25T01:45:00Z", 201, head=s_pr.head),
    ]
    s_pr.ci[s_pr.head], _ = _poll_ci(s_board.queue.path, [*run_200_green, *run_201_skipped], wf_201, head=s_pr.head)
    s_board.poll()
    assert s_board.outcome(s_ready) is None
    assert s_board.jobs("review") == []
    assert s_board.actions.notices == []

    for case_name, include_prior_green in (("cancelled-alone", False), ("cancelled-superseding-green", True)):
        c_board, c_pr, _ = _setup_main_repair_board(tmp_path / case_name)
        prior_rows, prior_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=c_pr.head, run_id=200)
        if include_prior_green:
            target_run = 201
            cancelled_rows = [
                *prior_rows,
                *(
                    _repo_check_run(
                        300 + shard,
                        f"test ({shard}/8)",
                        "cancelled" if shard == 8 else "success",
                        "2026-11-25T01:45:00Z",
                        201,
                        head=c_pr.head,
                    )
                    for shard in range(1, 9)
                ),
            ]
            cancelled_wf = [
                *prior_wf,
                wf_run(201, "workflow_dispatch", ".github/workflows/main.yml", "2026-11-25T01:44:55Z"),
            ]
        else:
            target_run = 200
            cancelled_rows = list(prior_rows)
            cancelled_rows[-1] = _repo_check_run(
                208, "test (8/8)", "cancelled", "2026-11-25T01:40:00Z", 200, head=c_pr.head
            )
            cancelled_wf = prior_wf
        c_pr.ci[c_pr.head], _ = _poll_ci(c_board.queue.path, cancelled_rows, cancelled_wf, head=c_pr.head)
        c_ready = c_board.ready(c_pr, c_pr.head)
        c_board.poll()
        assert c_board.outcome(c_ready) is None
        assert c_board.reruns == [(FACTORY_REPO, str(target_run))]
        assert c_board.jobs("review") == []
        assert c_board.actions.notices == []

        rerun_rows = list(cancelled_rows)
        rerun_rows[-1] = _repo_check_run(
            target_run * 10 + 8, "test (8/8)", "cancelled", "2026-11-25T01:50:00Z", target_run, head=c_pr.head
        )
        c_pr.ci[c_pr.head], _ = _poll_ci(c_board.queue.path, rerun_rows, cancelled_wf, head=c_pr.head)
        c_board.poll()
        assert c_board.outcome(c_ready) == "queued-ci-fix"
        assert c_board.jobs("review") == []
        assert c_board.actions.notices == []

    w_board, w_pr, _ = _setup_main_repair_board(tmp_path / "wrong-head")
    wrong_head = sha(7)
    wrong_checks, wrong_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=wrong_head, run_id=250)
    w_pr.ci[wrong_head], _ = _poll_ci(w_board.queue.path, wrong_checks, wrong_wf, head=wrong_head)
    absent_checks, absent_wf = _routine_pr_checks(repo=FACTORY_REPO, head=w_pr.head)
    w_pr.ci[w_pr.head], _ = _poll_ci(w_board.queue.path, absent_checks, absent_wf, head=w_pr.head)
    w_ready = w_board.ready(w_pr, w_pr.head)
    w_board.poll()
    assert w_board.outcome(w_ready) is None
    assert w_board.jobs("review") == []
    assert w_board.actions.notices == []

    partial_checks, partial_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=w_pr.head, run_id=251)
    w_pr.ci[w_pr.head], _ = _poll_ci(w_board.queue.path, partial_checks[:-2], partial_wf, head=w_pr.head)
    w_board.poll()
    assert w_board.outcome(w_ready) is None
    assert w_board.jobs("review") == []
    assert w_board.actions.notices == []

    fixture_path = (
        Path(__file__).resolve().parent
        / "fixtures"
        / "github"
        / "gh-transcripts"
        / "dispatch-422-no-trigger.json"
    )
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    r_board, r_pr, _ = _setup_main_repair_board(tmp_path / "refused-422")
    post_calls: list[list[str]] = []

    def fake_refused_gh(argv, timeout):
        del timeout
        if any("/git/ref/heads/factory/issue-900" in part for part in argv):
            return GhResult(
                0,
                json.dumps({"ref": "refs/heads/factory/issue-900", "object": {"type": "commit", "sha": r_pr.head}}),
                "",
            )
        if any("/actions/workflows/555/dispatches" in part for part in argv):
            post_calls.append(list(argv))
            return GhResult(fixture["returncode"], fixture["stdout"], fixture["stderr"])
        raise AssertionError(f"unexpected gh call: {argv}")

    r_board.dispatcher.ci_dispatch = GitHubReviewActions(runner=fake_refused_gh).dispatch_workflow
    r_checks, r_wf = _routine_pr_checks(repo=FACTORY_REPO, head=r_pr.head)
    r_pr.ci[r_pr.head], _ = _poll_ci(r_board.queue.path, r_checks, r_wf, head=r_pr.head)
    r_ready = r_board.ready(r_pr, r_pr.head)
    r_board.poll()
    r_board.poll()
    _restarted_dispatcher(r_board).process(r_board.snapshot(r_pr))

    assert len(post_calls) == 1
    assert r_board.outcome(r_ready) is None
    assert r_board.jobs("review") == []
    assert r_board.actions.notices == []
    [r_flag] = r_board.attention(reason)
    assert len(r_flag) <= SHIP_ERROR_LIMIT
    for token in (
        "refused",
        r_pr.head[:12],
        "422",
        "workflow_dispatch",
        ".github/workflows/main.yml",
        "factory/issue-900",
        "dispatch .github/workflows/main.yml on factory/issue-900 by hand, or push a new head",
    ):
        assert token in r_flag
    [r_wake] = r_board.jobs(reason)
    assert r_wake["head"] == r_pr.head
    assert json.loads(r_wake["detail"])["detail"] == r_flag

    r_pr.closed = True
    r_board.poll()
    assert r_board.attention(reason) == []

    for unavail_case, expected_why in (
        ("zero-workflows", "no main run matching test (*)"),
        ("two-workflows", "expected 1 proof workflow, got 2"),
        ("lookup-404", "HTTP 404"),
    ):
        u_board, u_pr, u_dispatches = _setup_main_repair_board(tmp_path / unavail_case)
        lookups: list[str] = []
        if unavail_case == "zero-workflows":
            u_board.base = {}
        elif unavail_case == "two-workflows":
            u_board.base = {
                "test (1/8)": BaseCheck("test (1/8)", "success", "900", "9001", sha(9)),
                "test (2/8)": BaseCheck("test (2/8)", "failure", "901", "9002", sha(9)),
            }
            u_board.dispatcher.ci_proof_workflow = lambda repo, run_id: (
                (555, ".github/workflows/main.yml") if run_id == "900" else (556, ".github/workflows/other.yml")
            )
        elif unavail_case == "lookup-404":
            def missing_workflow(repo: str, run_id: str) -> tuple[int, str]:
                lookups.append(run_id)
                raise GitHubAdapterError("not found", http_status=404)

            u_board.dispatcher.ci_proof_workflow = missing_workflow

        u_checks, u_wf = _routine_pr_checks(repo=FACTORY_REPO, head=u_pr.head)
        u_pr.ci[u_pr.head], _ = _poll_ci(u_board.queue.path, u_checks, u_wf, head=u_pr.head)
        u_ready = u_board.ready(u_pr, u_pr.head)
        u_board.poll()
        u_board.poll()
        _restarted_dispatcher(u_board).process(u_board.snapshot(u_pr))

        assert u_dispatches == []
        if unavail_case == "lookup-404":
            assert lookups == ["900"]
        assert u_board.outcome(u_ready) is None
        assert u_board.jobs("review") == []
        assert u_board.actions.notices == []
        [u_flag] = u_board.attention(reason)
        assert len(u_flag) <= SHIP_ERROR_LIMIT
        for token in (
            "unavailable",
            u_pr.head[:12],
            "factory/issue-900",
            expected_why,
            "fix test (*) workflow on base or push a new head",
        ):
            assert token in u_flag
        [u_wake] = u_board.jobs(reason)
        assert u_wake["head"] == u_pr.head
        assert json.loads(u_wake["detail"])["detail"] == u_flag


def test_main_repair_terminal_incomplete_proof_exposes_actionable_reason(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    # 1. Ambiguous dispatch followed immediately by 7 green + 1 skipped shard stays pending
    #    with one actionable reason and one wake across restarts and a full day.
    s_board, s_pr, s_dispatches = _setup_main_repair_board(
        tmp_path / "skipped-after-ambiguous", outcome="ambiguous"
    )
    routine_checks, routine_wf = _routine_pr_checks(repo=FACTORY_REPO, head=s_pr.head)
    s_pr.ci[s_pr.head], _ = _poll_ci(s_board.queue.path, routine_checks, routine_wf, head=s_pr.head)
    s_ready = s_board.ready(s_pr, s_pr.head)
    s_board.poll()

    skipped_checks, skipped_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=s_pr.head)
    skipped_checks[-1]["conclusion"] = "skipped"
    s_pr.ci[s_pr.head], _ = _poll_ci(s_board.queue.path, skipped_checks, skipped_wf, head=s_pr.head)
    s_board.poll()
    s_board.now[0] += 86400
    _restarted_dispatcher(s_board).process(s_board.snapshot(s_pr))

    assert s_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", s_pr.head)]
    assert s_board.ci_wait() == ["ci-pending"]
    assert s_board.outcome(s_ready) is None
    assert s_board.jobs("review") == []
    assert s_board.actions.notices == []
    [s_flag] = s_board.attention(reason)
    assert len(s_flag) <= SHIP_ERROR_LIMIT
    for token in (
        s_pr.head[:12],
        "test (8/8) skipped",
        ".github/workflows/main.yml",
        "factory/issue-900",
        "dispatch .github/workflows/main.yml on factory/issue-900 by hand, or push a new head",
    ):
        assert token in s_flag
    [s_wake] = s_board.jobs(reason)
    assert s_wake["head"] == s_pr.head
    assert json.loads(s_wake["detail"])["detail"] == s_flag

    # 2. Waiting past CI_SILENT_SECONDS before supplying skipped rows must keep an actionable
    #    reason rather than deleting the flag.
    w_board, w_pr, w_dispatches = _setup_main_repair_board(
        tmp_path / "skipped-after-silent-flag", outcome="ambiguous"
    )
    w_checks, w_wf = _routine_pr_checks(repo=FACTORY_REPO, head=w_pr.head)
    w_pr.ci[w_pr.head], _ = _poll_ci(w_board.queue.path, w_checks, w_wf, head=w_pr.head)
    w_board.ready(w_pr, w_pr.head)
    w_board.poll()
    w_board.now[0] += CI_SILENT_SECONDS + 1
    w_board.poll()
    assert len(w_board.attention(reason)) == 1
    assert len(w_board.jobs(reason)) == 1

    w_skipped, w_skipped_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=w_pr.head)
    w_skipped[-1]["conclusion"] = "skipped"
    w_pr.ci[w_pr.head], _ = _poll_ci(w_board.queue.path, w_skipped, w_skipped_wf, head=w_pr.head)
    w_board.poll()

    assert w_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", w_pr.head)]
    [w_flag] = w_board.attention(reason)
    assert "test (8/8) skipped" in w_flag
    assert len(w_board.jobs(reason)) == 1
    assert w_board.jobs("review") == []

    # 3. All required shards concluding skipped (verdict pending with "(no success)", nothing
    #    running) also exposes one actionable reason instead of clearing and hanging.
    ns_board, ns_pr, ns_dispatches = _setup_main_repair_board(
        tmp_path / "all-shards-skipped", outcome="ambiguous"
    )
    ns_checks, ns_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=ns_pr.head)
    for row in ns_checks:
        if row["name"].startswith("test ("):
            row["conclusion"] = "skipped"
    ns_pr.ci[ns_pr.head], _ = _poll_ci(ns_board.queue.path, ns_checks, ns_wf, head=ns_pr.head)
    ns_board.ready(ns_pr, ns_pr.head)
    ns_board.poll()
    ns_board.poll()

    assert ns_dispatches == []
    assert ns_board.jobs("review") == []
    [ns_flag] = ns_board.attention(reason)
    assert len(ns_flag) <= SHIP_ERROR_LIMIT
    assert ns_pr.head[:12] in ns_flag
    assert "skipped" in ns_flag
    assert "factory/issue-900" in ns_flag
    assert len(ns_board.jobs(reason)) == 1

    # 4. Partial terminal run (shards 1-6 green, 7-8 absent, nothing running) exposes missing shards.
    p_board, p_pr, p_dispatches = _setup_main_repair_board(
        tmp_path / "partial-terminal", outcome="ambiguous"
    )
    p_checks, p_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=p_pr.head)
    p_pr.ci[p_pr.head], _ = _poll_ci(p_board.queue.path, p_checks[:-2], p_wf, head=p_pr.head)
    p_board.ready(p_pr, p_pr.head)
    p_board.poll()

    assert p_dispatches == []
    assert p_board.jobs("review") == []
    [p_flag] = p_board.attention(reason)
    assert "test (7/8)" in p_flag
    assert "test (8/8)" in p_flag
    assert len(p_board.jobs(reason)) == 1


def test_main_repair_recovery_head_change_and_close_retire_unclaimed_advice(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    def setup_pull(name: str, *, with_ready: bool = True):
        board, pr, dispatches = _setup_main_repair_board(tmp_path / name, outcome="ambiguous")
        board.dispatcher.grok_delivery = PullDriverDelivery()
        if not with_ready:
            pr.head = sha(2)
        checks, wf = _routine_pr_checks(repo=FACTORY_REPO, head=pr.head)
        pr.ci[pr.head], _ = _poll_ci(board.queue.path, checks, wf, head=pr.head)
        ready = board.ready(pr, pr.head) if with_ready else None
        board.poll()
        board.now[0] += CI_SILENT_SECONDS + 1
        board.poll()
        assert len(board.attention(reason)) == 1
        return board, pr, dispatches, ready

    # 1. Recovery to 8 green shards retires the unclaimed pull wake and flag.
    g_board, g_pr, _, g_ready = setup_pull("recover-green")
    green_checks, green_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=g_pr.head, run_id=200)
    g_pr.ci[g_pr.head], _ = _poll_ci(g_board.queue.path, green_checks, green_wf, head=g_pr.head)
    g_board.poll()
    assert g_board.outcome(g_ready) == "queued-review"
    assert g_board.attention(reason) == []
    assert claim_next(g_board.queue.path, claimer="local", now=lambda: g_board.now[0]) is None

    # 2. Head change retires the unclaimed pull wake and flag.
    h_board, h_pr, _, _ = setup_pull("head-change-pull")
    h_pr.head = sha(2)
    h_pr.ci[h_pr.head] = CIResult("pending", reported=False)
    h_board.poll()
    assert h_board.attention(reason) == []
    assert claim_next(h_board.queue.path, claimer="local", now=lambda: h_board.now[0]) is None

    # 3. PR close retires the unclaimed pull wake and flag.
    c_board, c_pr, _, _ = setup_pull("close-pull")
    c_pr.closed = True
    c_board.poll()
    assert c_board.attention(reason) == []
    assert claim_next(c_board.queue.path, claimer="local", now=lambda: c_board.now[0]) is None

    # 4. Two successive unannounced heads: A's flag and wake retire immediately while B runs shards.
    u_board, u_pr, _, _ = setup_pull("two-unannounced-heads", with_ready=False)
    head_a = u_pr.head
    assert head_a[:12] in u_board.attention(reason)[0]

    head_b = sha(3)
    u_pr.head = head_b
    hb_run_checks, hb_run_wf = _dispatched_shard_pages(
        repo=FACTORY_REPO, head=head_b, running_shards=(8,), run_id=210
    )
    u_pr.ci[head_b], _ = _poll_ci(u_board.queue.path, hb_run_checks, hb_run_wf, head=head_b)
    u_board.poll()
    u_board.now[0] += 300
    u_board.poll()

    assert u_board.attention(reason) == []
    assert claim_next(u_board.queue.path, claimer="local", now=lambda: u_board.now[0]) is None

    # 5. Same unannounced head: running shards retire the unclaimed wake; if a shard later
    #    concludes skipped, one fresh actionable flag and pull wake are exposed.
    r_board, r_pr, _, _ = setup_pull("unannounced-running-then-skipped", with_ready=False)
    run_checks, run_wf = _dispatched_shard_pages(
        repo=FACTORY_REPO, head=r_pr.head, running_shards=(8,), run_id=220
    )
    r_pr.ci[r_pr.head], _ = _poll_ci(r_board.queue.path, run_checks, run_wf, head=r_pr.head)
    r_board.poll()
    assert r_board.attention(reason) == []
    assert claim_next(r_board.queue.path, claimer="local", now=lambda: r_board.now[0]) is None

    skip_checks, skip_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=r_pr.head, run_id=220)
    skip_checks[-1]["conclusion"] = "skipped"
    r_pr.ci[r_pr.head], _ = _poll_ci(r_board.queue.path, skip_checks, skip_wf, head=r_pr.head)
    r_board.poll()
    [r_flag] = r_board.attention(reason)
    assert "test (8/8) skipped" in r_flag
    claimed = claim_next(r_board.queue.path, claimer="local", now=lambda: r_board.now[0])
    assert claimed is not None
    assert "test (8/8) skipped" in json.dumps(claimed.wake)

    # 6. A claimed pull wake whose lease expires after recovery is not redelivered.
    e_board, e_pr, _, _ = setup_pull("expired-claim-after-recovery")
    lease_wake = claim_next(
        e_board.queue.path, claimer="local", lease_seconds=60, now=lambda: e_board.now[0]
    )
    assert lease_wake is not None
    e_green, e_green_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=e_pr.head, run_id=230)
    e_pr.ci[e_pr.head], _ = _poll_ci(e_board.queue.path, e_green, e_green_wf, head=e_pr.head)
    e_board.poll()
    assert e_board.attention(reason) == []
    e_board.now[0] += 120
    assert claim_next(e_board.queue.path, claimer="local", now=lambda: e_board.now[0]) is None


def test_main_repair_retires_obsolete_unclaimed_advice_on_reason_change_and_base_error(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    def setup_pull(name: str):
        board, pr, dispatches = _setup_main_repair_board(tmp_path / name, outcome="ambiguous")
        board.dispatcher.grok_delivery = PullDriverDelivery()
        checks, wf = _routine_pr_checks(repo=FACTORY_REPO, head=pr.head)
        pr.ci[pr.head], _ = _poll_ci(board.queue.path, checks, wf, head=pr.head)
        ready = board.ready(pr, pr.head)
        board.poll()
        board.now[0] += CI_SILENT_SECONDS + 1
        board.poll()
        assert len(board.attention(reason)) == 1
        assert "no required checks after 10m" in board.attention(reason)[0]
        return board, pr, dispatches, ready

    # 1. Missing base workflow replaces obsolete dispatch advice in both flag and unclaimed wake.
    b_board, b_pr, _, _ = setup_pull("missing-base-replaces-unclaimed-wake")
    b_board.base = {}
    b_green, b_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=b_pr.head, run_id=200)
    b_pr.ci[b_pr.head], _ = _poll_ci(b_board.queue.path, b_green, b_wf, head=b_pr.head)
    b_board.poll()
    b_board.poll()
    [b_flag] = b_board.attention(reason)
    assert "no main run matching test (*)" in b_flag
    assert "fix test (*) workflow on base or push a new head" in b_flag
    b_claimed = claim_next(b_board.queue.path, claimer="local", now=lambda: b_board.now[0])
    assert b_claimed is not None
    b_payload = json.dumps(b_claimed.wake)
    assert "no main run matching test (*)" in b_payload
    assert "fix test (*) workflow on base or push a new head" in b_payload
    assert "no required checks after 10m" not in b_payload
    assert "dispatch .github/workflows/main.yml" not in b_payload
    assert claim_next(b_board.queue.path, claimer="local", now=lambda: b_board.now[0]) is None

    # 2. Transient HTTP 503 on base check read retires obsolete dispatch advice once checks arrive.
    e_board, e_pr, _, e_ready = setup_pull("base-503-retires-dispatch-advice")
    real_base_checks = e_board.base_checks

    def failing_base_checks(repo: str, branch: str):
        del repo, branch
        raise GitHubAdapterError("service unavailable", http_status=503)

    e_board.dispatcher.ci_base_checks = failing_base_checks
    e_green, e_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=e_pr.head, run_id=201)
    e_pr.ci[e_pr.head], _ = _poll_ci(e_board.queue.path, e_green, e_wf, head=e_pr.head)
    e_board.poll()
    assert e_board.attention(reason) == []
    assert claim_next(e_board.queue.path, claimer="local", now=lambda: e_board.now[0]) is None
    assert e_board.jobs("review") == []

    e_board.dispatcher.ci_base_checks = real_base_checks
    e_board.poll()
    assert e_board.outcome(e_ready) == "queued-review"

    # 3. Multiple unclaimed reason transitions keep only the current reason in the pull inbox.
    m_board, m_pr, _, _ = setup_pull("multi-transition-unclaimed-wake")
    m_skip, m_skip_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=m_pr.head, run_id=202)
    m_skip[-1]["conclusion"] = "skipped"
    m_pr.ci[m_pr.head], _ = _poll_ci(m_board.queue.path, m_skip, m_skip_wf, head=m_pr.head)
    m_board.poll()
    assert "test (8/8) skipped" in m_board.attention(reason)[0]

    m_board.base = {}
    m_board.poll()
    [m_flag] = m_board.attention(reason)
    assert "fix test (*) workflow on base or push a new head" in m_flag
    m_claimed = claim_next(m_board.queue.path, claimer="local", now=lambda: m_board.now[0])
    assert m_claimed is not None
    m_payload = json.dumps(m_claimed.wake)
    assert "fix test (*) workflow on base or push a new head" in m_payload
    assert "test (8/8) skipped" not in m_payload
    assert "no required checks after 10m" not in m_payload
    assert claim_next(m_board.queue.path, claimer="local", now=lambda: m_board.now[0]) is None

    # 4. A claimed wake whose lease expires after the reason changed on the same head is not redelivered.
    x_board, x_pr, _, _ = setup_pull("expired-lease-after-reason-change")
    old_lease = claim_next(
        x_board.queue.path, claimer="local", lease_seconds=60, now=lambda: x_board.now[0]
    )
    assert old_lease is not None
    assert "no required checks after 10m" in json.dumps(old_lease.wake)
    x_board.base = {}
    x_green, x_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=x_pr.head, run_id=203)
    x_pr.ci[x_pr.head], _ = _poll_ci(x_board.queue.path, x_green, x_wf, head=x_pr.head)
    x_board.poll()
    assert "fix test (*) workflow on base or push a new head" in x_board.attention(reason)[0]
    x_board.now[0] += 120
    assert claim_next(x_board.queue.path, claimer="local", now=lambda: x_board.now[0]) is None
    x_board.poll()
    refreshed = claim_next(x_board.queue.path, claimer="local", now=lambda: x_board.now[0])
    assert refreshed is not None
    assert "fix test (*) workflow on base or push a new head" in json.dumps(refreshed.wake)


def test_main_repair_reuses_in_flight_workflow_run_before_advising_dispatch(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    # 1. Partial shards from an in_progress workflow run hold silently and reuse the run.
    board, pr, dispatches = _setup_main_repair_board(tmp_path / "inflight-partial", outcome="ambiguous")
    board.dispatcher.grok_delivery = PullDriverDelivery()
    routine_checks, routine_wf = _routine_pr_checks(repo=FACTORY_REPO, head=pr.head)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, routine_checks, routine_wf, head=pr.head)
    ready = board.ready(pr, pr.head)
    board.poll()
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]

    rows, runs = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head)
    runs[-1].update(status="in_progress", conclusion=None, head_sha=pr.head)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, rows[:-1], runs, head=pr.head)
    board.poll()

    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.attention(reason) == []
    assert claim_next(board.queue.path, claimer="local", now=lambda: board.now[0]) is None
    assert board.outcome(ready) is None
    assert board.jobs("review") == []

    # Once shard 8 finishes green on the same run, proof reuses that run and queues review.
    done_rows, done_runs = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head)
    done_runs[-1].update(status="completed", conclusion="success", head_sha=pr.head)
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, done_rows, done_runs, head=pr.head)
    board.poll()
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) == "queued-review"
    assert board.attention(reason) == []

    # 2. Once the workflow run ends with shard 8 still absent, manual dispatch advice is exposed.
    e_board, e_pr, e_dispatches = _setup_main_repair_board(
        tmp_path / "ended-partial", outcome="ambiguous"
    )
    e_board.dispatcher.grok_delivery = PullDriverDelivery()
    e_routine, e_routine_wf = _routine_pr_checks(repo=FACTORY_REPO, head=e_pr.head)
    e_pr.ci[e_pr.head], _ = _poll_ci(e_board.queue.path, e_routine, e_routine_wf, head=e_pr.head)
    e_board.ready(e_pr, e_pr.head)
    e_board.poll()
    e_board.now[0] += CI_SILENT_SECONDS + 1
    e_board.poll()
    assert len(e_board.attention(reason)) == 1

    e_rows, e_runs = _dispatched_shard_pages(repo=FACTORY_REPO, head=e_pr.head)
    e_runs[-1].update(status="queued", conclusion=None, head_sha=e_pr.head)
    e_pr.ci[e_pr.head], _ = _poll_ci(e_board.queue.path, e_rows[:-1], e_runs, head=e_pr.head)
    e_board.poll()
    assert e_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", e_pr.head)]
    assert e_board.attention(reason) == []
    assert claim_next(e_board.queue.path, claimer="local", now=lambda: e_board.now[0]) is None

    e_runs[-1].update(status="completed", conclusion="success", head_sha=e_pr.head)
    e_pr.ci[e_pr.head], _ = _poll_ci(e_board.queue.path, e_rows[:-1], e_runs, head=e_pr.head)
    e_board.poll()
    [e_flag] = e_board.attention(reason)
    assert "missing test (8/8)" in e_flag
    e_claimed = claim_next(e_board.queue.path, claimer="local", now=lambda: e_board.now[0])
    assert e_claimed is not None
    assert "missing test (8/8)" in json.dumps(e_claimed.wake)

    # 3. All reported shards skipped while the workflow run is still in_progress holds silently.
    s_board, s_pr, _ = _setup_main_repair_board(tmp_path / "inflight-skipped", outcome="ambiguous")
    s_board.dispatcher.grok_delivery = PullDriverDelivery()
    s_rows, s_runs = _dispatched_shard_pages(repo=FACTORY_REPO, head=s_pr.head)
    for row in s_rows:
        if row["name"].startswith("test ("):
            row["conclusion"] = "skipped"
    s_runs[-1].update(status="in_progress", conclusion=None, head_sha=s_pr.head)
    s_pr.ci[s_pr.head], _ = _poll_ci(s_board.queue.path, s_rows[:-1], s_runs, head=s_pr.head)
    s_board.ready(s_pr, s_pr.head)
    s_board.poll()
    assert s_board.attention(reason) == []
    assert claim_next(s_board.queue.path, claimer="local", now=lambda: s_board.now[0]) is None

    s_runs[-1].update(status="completed", conclusion="skipped", head_sha=s_pr.head)
    s_pr.ci[s_pr.head], _ = _poll_ci(s_board.queue.path, s_rows[:-1], s_runs, head=s_pr.head)
    s_board.poll()
    assert "skipped" in s_board.attention(reason)[0]
    assert claim_next(s_board.queue.path, claimer="local", now=lambda: s_board.now[0]) is not None

    # 4. Unreadable workflow-runs page (HTTP 503) holds partial shards without advising dispatch,
    #    while still accepting a complete 8-shard green proof.
    u_board, u_pr, _ = _setup_main_repair_board(tmp_path / "unread-workflow-runs", outcome="ambiguous")
    u_board.dispatcher.grok_delivery = PullDriverDelivery()
    u_rows, _ = _dispatched_shard_pages(repo=FACTORY_REPO, head=u_pr.head)

    class _FailingWorkflowRunsGh(_DispatchPollGh):
        def __call__(self, argv, timeout):
            if any("/actions/runs?head_sha=" in part for part in argv):
                self.calls.append(list(argv))
                return GhResult(1, "", "gh: Service Unavailable (HTTP 503)")
            return super().__call__(argv, timeout)

    def poll_with_503(checks: list[dict]) -> CIResult:
        gh = _FailingWorkflowRunsGh(MAIN_REPAIR_FACTORY_MD, checks, [])
        gh.head = u_pr.head
        gh.pull = {
            "state": "open",
            "head": {"sha": u_pr.head, "ref": "factory/issue-900"},
            "base": {"ref": "main", "sha": "b" * 40},
            "labels": [],
        }
        gh.issues = [{"number": 42, "pull_request": {}, "labels": []}]
        orch = replace(live_config(), projects=(Project(FACTORY_REPO, factory_ref="main"),))
        source = LivePollSource(orch, gh_runner=gh, fed_pulls=FedPulls(u_board.queue.path))
        try:
            (ticket,) = source.tracked_tickets((TicketRef(FACTORY_REPO, "42", "github"),))
        finally:
            source.close()
        return ticket.ci[u_pr.head]

    u_pr.ci[u_pr.head] = poll_with_503(u_rows[:-1])
    u_ready = u_board.ready(u_pr, u_pr.head)
    u_board.poll()
    assert u_board.attention(reason) == []
    assert claim_next(u_board.queue.path, claimer="local", now=lambda: u_board.now[0]) is None
    assert u_board.outcome(u_ready) is None

    u_pr.ci[u_pr.head] = poll_with_503(u_rows)
    u_board.poll()
    assert u_board.outcome(u_ready) == "queued-review"


def test_main_repair_retires_obsolete_advice_on_workflow_runs_short_read_and_reports_persistent_short_read(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    def setup_pull(name: str):
        board, pr, dispatches = _setup_main_repair_board(tmp_path / name, outcome="ambiguous")
        board.dispatcher.grok_delivery = PullDriverDelivery()
        checks, wf = _routine_pr_checks(repo=FACTORY_REPO, head=pr.head)
        pr.ci[pr.head], _ = _poll_ci(board.queue.path, checks, wf, head=pr.head)
        ready = board.ready(pr, pr.head)
        board.poll()
        board.now[0] += CI_SILENT_SECONDS + 1
        board.poll()
        assert len(board.attention(reason)) == 1
        assert "no required checks after 10m" in board.attention(reason)[0]
        return board, pr, dispatches, ready

    class _ShortWorkflowRunsGh(_DispatchPollGh):
        def __call__(self, argv, timeout):
            if any("/actions/runs?head_sha=" in part for part in argv):
                self.calls.append(list(argv))
                return GhResult(
                    0,
                    json.dumps(
                        {"total_count": len(self._workflows) + 1, "workflow_runs": self._workflows}
                    ),
                    "",
                )
            return super().__call__(argv, timeout)

    def poll_short_workflow_runs(db_path: Path, head: str, checks: list[dict], workflows: list[dict]) -> CIResult:
        gh = _ShortWorkflowRunsGh(MAIN_REPAIR_FACTORY_MD, checks, workflows)
        gh.head = head
        gh.pull = {
            "state": "open",
            "head": {"sha": head, "ref": "factory/issue-900"},
            "base": {"ref": "main", "sha": "b" * 40},
            "labels": [],
        }
        gh.issues = [{"number": 42, "pull_request": {}, "labels": []}]
        orch = replace(live_config(), projects=(Project(FACTORY_REPO, factory_ref="main"),))
        source = LivePollSource(orch, gh_runner=gh, fed_pulls=FedPulls(db_path))
        try:
            (ticket,) = source.tracked_tickets((TicketRef(FACTORY_REPO, "42", "github"),))
        finally:
            source.close()
        return ticket.ci[head]

    # 1. All 8 green shards arriving with a short workflow-runs read keep review pending
    #    and retire the obsolete "no required checks after 10m" advice immediately.
    board, pr, dispatches, ready = setup_pull("short-read-retires-obsolete-advice")
    green, wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head, run_id=200)
    pr.ci[pr.head] = poll_short_workflow_runs(board.queue.path, pr.head, green, wf)
    board.poll()

    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    assert board.attention(reason) == []
    assert claim_next(board.queue.path, claimer="local", now=lambda: board.now[0]) is None

    # Recovery on the next poll queues review with no stale advice.
    pr.ci[pr.head], _ = _poll_ci(board.queue.path, green, wf, head=pr.head)
    board.poll()
    assert board.outcome(ready) == "queued-review"
    assert board.attention(reason) == []
    assert claim_next(board.queue.path, claimer="local", now=lambda: board.now[0]) is None

    # 2. A persistent short workflow-runs read reports one read failure after the grace period
    #    without suggesting another dispatch, and does not spin across later polls.
    p_board, p_pr, p_dispatches, p_ready = setup_pull("persistent-short-read")
    p_green, p_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=p_pr.head, run_id=201)
    p_pr.ci[p_pr.head] = poll_short_workflow_runs(p_board.queue.path, p_pr.head, p_green, p_wf)
    p_board.poll()
    assert p_board.attention(reason) == []
    assert claim_next(p_board.queue.path, claimer="local", now=lambda: p_board.now[0]) is None

    p_board.now[0] += CI_SILENT_SECONDS + 1
    p_pr.ci[p_pr.head] = poll_short_workflow_runs(p_board.queue.path, p_pr.head, p_green, p_wf)
    p_board.poll()
    [p_flag] = p_board.attention(reason)
    assert "read failed" in p_flag.lower()
    assert "dispatch" not in p_flag.lower()
    assert "by hand" not in p_flag.lower()
    p_wake = claim_next(p_board.queue.path, claimer="local", now=lambda: p_board.now[0])
    assert p_wake is not None
    p_payload = json.dumps(p_wake.wake)
    assert "read failed" in p_payload.lower()
    assert "dispatch" not in p_payload.lower()
    assert "no required checks after 10m" not in p_payload
    assert finish_wake(
        p_board.queue.path,
        p_wake.job_id,
        lease_token=p_wake.lease_token,
        now=lambda: p_board.now[0],
    )
    wake_count = len(p_board.jobs(reason))

    p_board.now[0] += 86400
    p_pr.ci[p_pr.head] = poll_short_workflow_runs(p_board.queue.path, p_pr.head, p_green, p_wf)
    p_board.poll()
    assert p_dispatches == [(FACTORY_REPO, 555, "factory/issue-900", p_pr.head)]
    assert p_board.jobs("review") == []
    assert p_board.attention(reason) == [p_flag]
    assert len(p_board.jobs(reason)) == wake_count
    assert claim_next(p_board.queue.path, claimer="local", now=lambda: p_board.now[0]) is None

    p_pr.ci[p_pr.head], _ = _poll_ci(p_board.queue.path, p_green, p_wf, head=p_pr.head)
    p_board.poll()
    assert p_board.outcome(p_ready) == "queued-review"
    assert p_board.attention(reason) == []


def test_main_repair_reports_persistent_read_failures_once_without_dispatch_advice(
    tmp_path: Path,
) -> None:
    reason = MAIN_FIX_PROOF_UNAVAILABLE

    def setup_pull(name: str):
        board, pr, dispatches = _setup_main_repair_board(tmp_path / name, outcome="ambiguous")
        board.dispatcher.grok_delivery = PullDriverDelivery()
        checks, wf = _routine_pr_checks(repo=FACTORY_REPO, head=pr.head)
        pr.ci[pr.head], _ = _poll_ci(board.queue.path, checks, wf, head=pr.head)
        ready = board.ready(pr, pr.head)
        board.poll()
        board.now[0] += CI_SILENT_SECONDS + 1
        board.poll()
        assert len(board.attention(reason)) == 1
        assert "no required checks after 10m" in board.attention(reason)[0]
        return board, pr, dispatches, ready

    class _Http403WorkflowRunsGh(_DispatchPollGh):
        def __init__(self, factory: str, checks: list[dict], workflows: list[dict], counter: list[int]):
            super().__init__(factory, checks, workflows)
            self._counter = counter

        def __call__(self, argv, timeout):
            if any("/actions/runs?head_sha=" in part for part in argv):
                self._counter[0] += 1
                self.calls.append(list(argv))
                return GhResult(1, "", "gh: Forbidden (HTTP 403)")
            return super().__call__(argv, timeout)

    def poll_with_403(db_path: Path, head: str, checks: list[dict], counter: list[int]) -> CIResult:
        gh = _Http403WorkflowRunsGh(MAIN_REPAIR_FACTORY_MD, checks, [], counter)
        gh.head = head
        gh.pull = {
            "state": "open",
            "head": {"sha": head, "ref": "factory/issue-900"},
            "base": {"ref": "main", "sha": "b" * 40},
            "labels": [],
        }
        gh.issues = [{"number": 42, "pull_request": {}, "labels": []}]
        orch = replace(live_config(), projects=(Project(FACTORY_REPO, factory_ref="main"),))
        source = LivePollSource(orch, gh_runner=gh, fed_pulls=FedPulls(db_path))
        try:
            (ticket,) = source.tracked_tickets((TicketRef(FACTORY_REPO, "42", "github"),))
        finally:
            source.close()
        return ticket.ci[head]

    # 1. Seven green shards with HTTP 403 on /actions/runs?head_sha=... retires obsolete
    #    dispatch advice during the grace period, then reports the read failure once at +601s
    #    without suggesting another dispatch, and does not spin at +86400s.
    board, pr, dispatches, ready = setup_pull("workflow-runs-403-seven-shards")
    rows, wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=pr.head, run_id=200)
    failed_reads = [0]

    pr.ci[pr.head] = poll_with_403(board.queue.path, pr.head, rows[:-1], failed_reads)
    board.poll()
    assert failed_reads == [1]
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.jobs("review") == []
    assert board.attention(reason) == []
    assert claim_next(board.queue.path, claimer="local", now=lambda: board.now[0]) is None

    board.now[0] += CI_SILENT_SECONDS + 1
    pr.ci[pr.head] = poll_with_403(board.queue.path, pr.head, rows[:-1], failed_reads)
    board.poll()
    assert failed_reads == [2]
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.jobs("review") == []
    [flag] = board.attention(reason)
    assert "403" in flag
    assert "read failed" in flag.lower()
    assert "dispatch" not in flag.lower()
    assert "by hand" not in flag.lower()
    claimed = claim_next(board.queue.path, claimer="local", now=lambda: board.now[0])
    assert claimed is not None
    payload = json.dumps(claimed.wake)
    assert "403" in payload
    assert "dispatch" not in payload.lower()
    assert "by hand" not in payload.lower()
    assert finish_wake(
        board.queue.path,
        claimed.job_id,
        lease_token=claimed.lease_token,
        now=lambda: board.now[0],
    )
    wake_count = len(board.jobs(reason))

    board.now[0] += 86400
    pr.ci[pr.head] = poll_with_403(board.queue.path, pr.head, rows[:-1], failed_reads)
    board.poll()
    assert failed_reads == [3]
    assert dispatches == [(FACTORY_REPO, 555, "factory/issue-900", pr.head)]
    assert board.jobs("review") == []
    assert board.attention(reason) == [flag]
    assert len(board.jobs(reason)) == wake_count
    assert claim_next(board.queue.path, claimer="local", now=lambda: board.now[0]) is None

    # Recovery to 8 green shards (even while workflow-runs still 403s) clears the alert and queues review.
    pr.ci[pr.head] = poll_with_403(board.queue.path, pr.head, rows, failed_reads)
    board.poll()
    assert board.outcome(ready) == "queued-review"
    assert board.attention(reason) == []

    # 2. All reported required shards skipped with HTTP 403 on /actions/runs?head_sha=...
    #    also reports the read failure once after the grace period without suggesting dispatch.
    s_board, s_pr, _, _ = setup_pull("workflow-runs-403-skipped-shards")
    s_rows, _ = _dispatched_shard_pages(repo=FACTORY_REPO, head=s_pr.head, run_id=202)
    for row in s_rows:
        if row["name"].startswith("test ("):
            row["conclusion"] = "skipped"
    s_reads = [0]
    s_pr.ci[s_pr.head] = poll_with_403(s_board.queue.path, s_pr.head, s_rows[:-1], s_reads)
    s_board.poll()
    assert s_board.attention(reason) == []
    assert claim_next(s_board.queue.path, claimer="local", now=lambda: s_board.now[0]) is None

    s_board.now[0] += CI_SILENT_SECONDS + 1
    s_pr.ci[s_pr.head] = poll_with_403(s_board.queue.path, s_pr.head, s_rows[:-1], s_reads)
    s_board.poll()
    [s_flag] = s_board.attention(reason)
    assert "403" in s_flag
    assert "dispatch" not in s_flag.lower()
    s_wake = claim_next(s_board.queue.path, claimer="local", now=lambda: s_board.now[0])
    assert s_wake is not None
    assert "403" in json.dumps(s_wake.wake)
    assert "dispatch" not in json.dumps(s_wake.wake).lower()

    # 3. Persistent HTTP 503 on base checks retires obsolete dispatch advice on poll 1,
    #    then reports the read failure once after the grace period without suggesting dispatch.
    b_board, b_pr, _, b_ready = setup_pull("persistent-base-checks-503")
    real_base = b_board.base_checks

    def always_503(repo: str, branch: str):
        del repo, branch
        raise GitHubAdapterError("service unavailable", http_status=503)

    b_board.dispatcher.ci_base_checks = always_503
    b_green, b_wf = _dispatched_shard_pages(repo=FACTORY_REPO, head=b_pr.head, run_id=203)
    b_pr.ci[b_pr.head], _ = _poll_ci(b_board.queue.path, b_green, b_wf, head=b_pr.head)
    b_board.poll()
    assert b_board.attention(reason) == []
    assert claim_next(b_board.queue.path, claimer="local", now=lambda: b_board.now[0]) is None

    b_board.now[0] += CI_SILENT_SECONDS + 1
    b_board.poll()
    [b_flag] = b_board.attention(reason)
    assert "503" in b_flag
    assert "dispatch" not in b_flag.lower()
    b_wake = claim_next(b_board.queue.path, claimer="local", now=lambda: b_board.now[0])
    assert b_wake is not None
    assert "503" in json.dumps(b_wake.wake)
    assert "dispatch" not in json.dumps(b_wake.wake).lower()

    b_board.dispatcher.ci_base_checks = real_base
    b_board.poll()
    assert b_board.outcome(b_ready) == "queued-review"
    assert b_board.attention(reason) == []


def _rebuild_dispatcher(board) -> BoardActions:
    actions = BoardActions(board)
    actions.patch_ids.update(board.actions.patch_ids)
    actions.patch_errors.update(board.actions.patch_errors)
    actions.merges.extend(board.actions.merges)
    board.actions = actions
    board.dispatcher = Dispatcher(
        board.queue.path,
        board.queue,
        trusted_logins=board.dispatcher.trusted_logins,
        approvals=board.dispatcher.approvals,
        review_actions=actions,
        grok_delivery=board.grok,
        update_classifier=board.dispatcher.update_classifier,
        log=board.log.append,
    )
    return actions


def _merge_only_fix_jobs(board) -> list:
    return [
        row
        for row in board.jobs("fix", "42")
        if json.loads(row["detail"]).get("kind") == "merge-only"
    ]


def _assert_modeled_transitions_and_invariants(board) -> list[tuple[str | None, str, str]]:
    model_edges = load_model_transitions()
    with board.queue.connect() as connection:
        rows = [
            (row["from_state"], str(row["to_state"]), str(row["source"]))
            for row in connection.execute(
                "SELECT from_state, to_state, source FROM ticket_transitions ORDER BY id"
            ).fetchall()
        ]
    for from_state, to_state, source in rows:
        if from_state is not None:
            assert (from_state, to_state) in model_edges or is_allowed_transition(
                from_state, to_state, source=source
            ), (from_state, to_state, source)
    assert cli.main(["db", "check-invariants", "--db", str(board.queue.path)]) == 0
    return rows


def _approve_conflict_repaired(
    tmp_path: Path,
    *,
    with_qa: bool = False,
    with_hold: bool = False,
) -> tuple:
    board = board_with(tmp_path, on=True)
    if with_qa:
        board.factory = replace(board.factory, qa=qa_config(gate="block"))
    if with_hold:
        board.factory = replace(board.factory, hold=HoldConfig(approver=APPROVER))
    reported = on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))
    if with_hold:
        pr.labels = ("factory:hold",)
        pr.label_events = (relabel(board, "e1"),)
    ready_body = scenarios("qa-1") if with_qa else ""
    board.ready(pr, sha(1), "ready-1", body=ready_body)
    board.poll()
    review = board.claim("codex")
    pr.conflict()
    approve = board.approve(pr, "1/3", "approve-1")
    board.queue.finish(review.id, owner="codex", handoff_comment_id=approve)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert board.outcome(approve) == "approve-ci-base-update"
    assert board.state("42")["workflow_state"] == "fixing"
    assert len(_merge_only_fix_jobs(board)) == 1
    return board, pr, reported, approve


@pytest.mark.parametrize(
    ("mergeable", "mergeable_state"),
    [(True, "clean"), (None, None), (None, "unknown")],
    ids=["clean", "unknown-none", "unknown-str"],
)
def test_conflict_controls_clean_and_unknown_mergeability_preserve_silent_ci_recovery(
    tmp_path: Path, mergeable: bool | None, mergeable_state: str | None
) -> None:
    board = board_with(tmp_path, on=True)
    on_base(board, "dev")
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, sha(1))
    board.poll()
    board.finish("codex")
    pr.mergeable = mergeable
    pr.mergeable_state = mergeable_state
    approve = board.approve(pr)
    board.poll()

    board.now[0] += BASE_UPDATE_GRACE_SECONDS + 10
    board.poll()
    assert _merge_only_fix_jobs(board) == []
    assert board.outcome(approve) is None
    assert board.state("42")["workflow_state"] == "review"

    board.now[0] += CI_SILENT_SECONDS - BASE_UPDATE_GRACE_SECONDS - 30
    board.poll()
    assert ci_silent(board) == []
    assert board.actions.pull_events == []

    board.now[0] += 30
    board.poll()
    assert len(ci_silent(board)) == 1
    assert board.actions.pull_events == ["close", "reopen"]
    assert _merge_only_fix_jobs(board) == []


def test_conflict_controls_reported_ci_moved_head_queue_owned_and_stale_snapshot(
    tmp_path: Path,
) -> None:
    board = board_with(tmp_path / "reported", on=True)
    reported = on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, sha(1))
    board.poll()
    board.finish("codex")
    pr.conflict()
    reported.add(sha(1))
    approve = board.approve(pr)
    board.now[0] += CI_SILENT_SECONDS + 20
    board.poll()
    assert _merge_only_fix_jobs(board) == []
    assert board.outcome(approve) is None
    assert board.state("42")["workflow_state"] == "review"
    assert board.actions.pull_events == []
    assert ci_silent(board) == []

    board2 = board_with(tmp_path / "moved", on=True)
    on_base(board2, "main")
    pr2 = built_with_ci_pending(board2, sha(1))
    board2.ready(pr2, sha(1))
    board2.poll()
    board2.finish("codex")
    approve2 = board2.approve(pr2)
    pr2.push(sha(2), ci="pending", state="dirty")
    board2.now[0] += BASE_UPDATE_GRACE_SECONDS + 20
    board2.poll()
    assert _merge_only_fix_jobs(board2) == []
    assert board2.outcome(approve2) is None
    assert board2.state("42")["workflow_state"] == "review"
    assert board2.actions.merges == []

    board3 = board_with(tmp_path / "queue-owned", on=False)
    on_base(board3, "main")
    pr3 = built_with_ci_pending(board3, sha(1))
    pr3.ci[sha(1)] = "success"
    pr3.mergeable, pr3.mergeable_state = None, None
    board3.ready(pr3, sha(1))
    board3.poll()
    board3.finish("codex")
    board3.approve(pr3)
    board3.poll()
    assert board3.state("42")["workflow_state"] == "merge-queue"
    pr3.push(sha(2), ci="pending", state="dirty")
    board3.ready(pr3, sha(2))
    board3.now[0] += BASE_UPDATE_GRACE_SECONDS + 20
    board3.poll()
    assert _merge_only_fix_jobs(board3) == []
    assert [row["action"] for row in board3.jobs("update-from-main", "42")] == ["update-from-main"]

    board4 = board_with(tmp_path / "stale-snapshot", on=False)
    on_base(board4, "dev")
    pr4 = built_with_ci_pending(board4, sha(1))
    board4.ready(pr4, sha(1))
    board4.poll()
    base_snapshot = board4.snapshot

    def stale_clean_fresh_dirty(pr_obj, *, fresh: bool = False):
        ticket = base_snapshot(pr_obj, fresh=fresh)
        if fresh:
            return replace(ticket, mergeable=False, mergeable_state="dirty")
        return replace(ticket, mergeable=True, mergeable_state="clean")

    board4.snapshot = stale_clean_fresh_dirty
    board4.now[0] += CI_SILENT_SECONDS + 20
    board4.poll()
    assert board4.actions.pull_events == []


def test_post_repair_unchanged_patch_enforces_ci_qa_hold_and_merge_rules_after_restart(
    tmp_path: Path,
) -> None:
    board, pr, reported, _approve = _approve_conflict_repaired(
        tmp_path, with_qa=True, with_hold=True
    )
    board.actions.patch_ids.update({sha(1): "a" * 40, sha(2): "a" * 40})
    board.finish("claude")
    pr.push(sha(2), ci="pending", state="clean")
    reported.add(sha(2))
    ready2 = board.ready(pr, sha(2), "ready-2", body=scenarios("qa-1"))

    _rebuild_dispatcher(board)
    board.poll()
    assert board.outcome(ready2) is None
    assert [(w["comment_id"], w["reason"]) for w in ci_waits(board)] == [
        (ready2, "approved-ci-pending")
    ]
    assert len(board.jobs("review", "42")) == 1
    assert board.actions.merges == []

    pr.ci[sha(2)] = "success"
    _rebuild_dispatcher(board)
    board.poll()
    assert board.outcome(ready2) is None
    assert [row["head"] for row in board.jobs("qa", "42") if row["head"] == sha(2)] == [sha(2)]
    assert board.actions.merges == []
    assert board.state("42")["workflow_state"] == "fixing"

    while True:
        qa_job = board.claim("qa")
        if qa_job.request.head == sha(2):
            break
        board.queue.finish(qa_job.id, owner="qa", handoff_comment_id="qa-old-1")
    board.post(pr, "qa-pass-2", qa_report(sha(2), "PASS"), "grok-login")
    board.queue.finish(qa_job.id, owner="qa", handoff_comment_id="qa-pass-2")
    _rebuild_dispatcher(board)
    board.poll()
    board.poll()
    assert board.outcome("qa-pass-2") == "qa-reported"
    evidence_job = board.claim("codex")
    evidence_detail = json.loads(evidence_job.request.detail or "{}")
    assert evidence_detail["source"] == "qa-evidence"
    assert evidence_job.request.head == sha(2)
    board.post(
        pr,
        "evidence-ok-2",
        evidence_verdict(sha(2), evidence_detail["round"]),
        "codex-login",
    )
    board.queue.finish(evidence_job.id, owner="codex", handoff_comment_id="evidence-ok-2")
    _rebuild_dispatcher(board)
    board.poll()
    board.poll()
    assert board.outcome("evidence-ok-2") == "evidence-check-approved"
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    assert board.outcome(ready2) is None
    assert board.actions.merges == []

    board.post(pr, "ok-2", OK.format(head=sha(2)), APPROVER)
    _rebuild_dispatcher(board)
    board.poll()
    assert board.outcome(ready2) == "approval-covers:merge-queue"
    assert board.state("42")["workflow_state"] == "merged"
    assert board.actions.merges == [(True, sha(2))]
    code_reviews = [
        row
        for row in board.jobs("review", "42")
        if json.loads(row["detail"]).get("source") != "qa-evidence"
    ]
    assert len(code_reviews) == 1

    transitions = _assert_modeled_transitions_and_invariants(board)
    edges = {(src, dst) for src, dst, _ in transitions if src is not None}
    assert ("review", "fixing") in edges
    assert ("fixing", "awaiting-ok") in edges
    assert ("merge-queue", "merged") in edges


@pytest.mark.parametrize("patch_case", ["changed", "unreadable"])
def test_post_repair_changed_or_unreadable_patch_cannot_ship_on_stale_approval(
    tmp_path: Path, patch_case: str
) -> None:
    board, pr, _reported, _approve = _approve_conflict_repaired(tmp_path)
    board.actions.patch_ids[sha(1)] = "a" * 40
    if patch_case == "changed":
        board.actions.patch_ids[sha(2)] = "b" * 40
    else:
        board.actions.patch_errors.add(sha(2))
    board.finish("claude")
    pr.push(sha(2), ci="success", state="clean")
    ready2 = board.ready(pr, sha(2), "ready-2")

    _rebuild_dispatcher(board)
    board.poll()
    assert board.outcome(ready2) == "queued-review"
    assert board.state("42")["workflow_state"] == "review"
    assert len(board.jobs("review", "42")) == 2
    assert board.jobs("review", "42")[-1]["head"] == sha(2)
    assert board.actions.merges == []

    board.finish("codex")
    approve2 = board.approve(pr, "1/3", "approve-2")
    _rebuild_dispatcher(board)
    board.poll()
    assert board.outcome(approve2) == "merge-queue"
    assert board.state("42")["workflow_state"] == "merged"
    assert board.actions.merges == [(True, sha(2))]

    transitions = _assert_modeled_transitions_and_invariants(board)
    edges = {(src, dst) for src, dst, _ in transitions if src is not None}
    assert ("review", "fixing") in edges
    assert ("fixing", "review") in edges
    assert ("merge-queue", "merged") in edges


def test_post_repair_unresolved_conflict_follows_bounded_recovery_after_restart(
    tmp_path: Path,
) -> None:
    board, _pr, _reported, _approve = _approve_conflict_repaired(tmp_path / "failed")
    board.fail("claude")
    board.poll()
    attempts = [(row["attempt"], row["state"]) for row in _merge_only_fix_jobs(board)]
    assert attempts == [(1, "failed"), (2, "queued")]

    _rebuild_dispatcher(board)
    board.fail("claude")
    board.poll()
    assert board.state("42")["stuck"] == 1
    assert board.state("42")["stuck_reason"] == "job-failed-2"
    assert len(_merge_only_fix_jobs(board)) == 2

    board.now[0] += CI_SILENT_SECONDS + 20
    rebuilt_actions = _rebuild_dispatcher(board)
    board.poll()
    assert len(_merge_only_fix_jobs(board)) == 2
    assert rebuilt_actions.pull_events == []
    assert ci_silent(board) == []
    _assert_modeled_transitions_and_invariants(board)

    board2, pr2, _reported2, _approve2 = _approve_conflict_repaired(tmp_path / "still-dirty")
    board2.finish("claude")
    ready2 = board2.ready(pr2, sha(1), "ready-still-dirty")
    board2.now[0] += BASE_UPDATE_GRACE_SECONDS + 20
    _rebuild_dispatcher(board2)
    board2.poll()
    board2.now[0] += CI_SILENT_SECONDS + 20
    rebuilt_actions2 = _rebuild_dispatcher(board2)
    board2.poll()

    assert len(_merge_only_fix_jobs(board2)) == 1
    assert board2.outcome(ready2) is None
    assert board2.actions.merges == []
    assert rebuilt_actions2.pull_events == []
    assert ci_silent(board2) == []
    assert [reason for reason, _ in needs_attention(board2)] == ["dedupe-dropped"]
    _assert_modeled_transitions_and_invariants(board2)


@pytest.mark.parametrize("start", ["after_approve", "at_ready"])
def test_consecutive_unsuccessful_conflict_repairs_across_heads_stop_bounded(
    tmp_path: Path, start: str
) -> None:
    if start == "after_approve":
        board, pr, _reported, _approve = _approve_conflict_repaired(tmp_path)
    else:
        board = board_with(tmp_path, on=True)
        on_base(board, "main")
        pr = built_with_ci_pending(board, sha(1))
        pr.conflict()
        board.ready(pr, sha(1), "ready-1")
        board.now[0] += BASE_UPDATE_GRACE_SECONDS
        board.poll()
        assert len(_merge_only_fix_jobs(board)) == 1

    fix1 = board.claim("claude")
    pr.push(sha(2), ci="pending", state="dirty")
    ready2 = board.ready(pr, sha(2), "ready-2")
    board.queue.finish(fix1.id, owner="claude", handoff_comment_id=ready2)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    _rebuild_dispatcher(board)
    board.poll()

    assert len(_merge_only_fix_jobs(board)) == 2
    assert board.state("42")["stuck"] == 0

    fix2 = board.claim("claude")
    assert fix2.request.head == sha(2)
    pr.push(sha(3), ci="pending", state="dirty")
    ready3 = board.ready(pr, sha(3), "ready-3")
    board.queue.finish(fix2.id, owner="claude", handoff_comment_id=ready3)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    rebuilt_actions = _rebuild_dispatcher(board)
    board.poll()

    assert len(_merge_only_fix_jobs(board)) == 2
    assert board.state("42")["stuck"] == 1
    assert board.state("42")["stuck_reason"] == "base-update-failed-2"
    assert board.outcome(ready3) == "stuck-base-update-failed-2"
    assert board.queue.claim("claude") is None
    assert rebuilt_actions.pull_events == []
    assert ci_silent(board) == []
    _assert_modeled_transitions_and_invariants(board)

    board.now[0] += CI_SILENT_SECONDS + 20
    rebuilt_actions = _rebuild_dispatcher(board)
    board.poll()
    assert len(_merge_only_fix_jobs(board)) == 2
    assert board.state("42")["stuck"] == 1
    assert rebuilt_actions.pull_events == []
    assert ci_silent(board) == []


def test_base_movement_resets_consecutive_conflict_repair_limit(tmp_path: Path) -> None:
    board, pr, _reported, _approve = _approve_conflict_repaired(tmp_path)

    fix1 = board.claim("claude")
    pr.push(sha(2), ci="pending", state="dirty")
    ready2 = board.ready(pr, sha(2), "ready-2")
    board.queue.finish(fix1.id, owner="claude", handoff_comment_id=ready2)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    _rebuild_dispatcher(board)
    board.poll()
    assert len(_merge_only_fix_jobs(board)) == 2

    fix2 = board.claim("claude")
    with board.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source)
            VALUES ('owner/repo', '99', 'merge-queue', 'merged', ?, 'merge-queue')
            """,
            (board.now[0] + 1,),
        )
        connection.commit()
    pr.push(sha(3), ci="pending", state="dirty")
    ready3 = board.ready(pr, sha(3), "ready-3")
    board.queue.finish(fix2.id, owner="claude", handoff_comment_id=ready3)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    _rebuild_dispatcher(board)
    board.poll()

    assert len(_merge_only_fix_jobs(board)) == 3
    assert board.state("42")["stuck"] == 0


@pytest.mark.parametrize("patch_case", ["changed", "unreadable"])
def test_consecutive_conflict_repairs_stay_bounded_across_intervening_reviews(
    tmp_path: Path, patch_case: str
) -> None:
    board, pr, _reported, _approve = _approve_conflict_repaired(tmp_path)
    board.actions.patch_ids[sha(1)] = "a" * 40

    def push_unreported_unknown(head: str, patch_char: str) -> None:
        if patch_case == "changed":
            board.actions.patch_ids[head] = patch_char * 40
        else:
            board.actions.patch_errors.add(head)
        pr.push(head, ci="pending", state="unknown")
        pr.mergeable = None

    fix1 = board.claim("claude")
    push_unreported_unknown(sha(2), "b")
    ready2 = board.ready(pr, sha(2), "ready-2")
    board.queue.finish(fix1.id, owner="claude", handoff_comment_id=ready2)
    _rebuild_dispatcher(board)
    board.poll()
    review2 = board.claim("codex")
    assert review2.request.head == sha(2)
    pr.conflict()
    approve2 = board.approve(pr, "1/3", "approve-2")
    board.queue.finish(review2.id, owner="codex", handoff_comment_id=approve2)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    _rebuild_dispatcher(board)
    board.poll()
    assert board.outcome(approve2) == "approve-ci-base-update"
    assert len(_merge_only_fix_jobs(board)) == 2
    assert board.state("42")["stuck"] == 0

    fix2 = board.claim("claude")
    assert fix2.request.head == sha(2)
    push_unreported_unknown(sha(3), "c")
    ready3 = board.ready(pr, sha(3), "ready-3")
    board.queue.finish(fix2.id, owner="claude", handoff_comment_id=ready3)
    _rebuild_dispatcher(board)
    board.poll()
    review3 = board.claim("codex")
    assert review3.request.head == sha(3)
    pr.conflict()
    approve3 = board.approve(pr, "1/3", "approve-3")
    board.queue.finish(review3.id, owner="codex", handoff_comment_id=approve3)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    rebuilt_actions = _rebuild_dispatcher(board)
    board.poll()

    assert len(_merge_only_fix_jobs(board)) == 2
    assert board.state("42")["stuck"] == 1
    assert board.state("42")["stuck_reason"] == "base-update-failed-2"
    assert board.outcome(approve3) == "stuck-base-update-failed-2"
    assert board.queue.claim("claude") is None
    assert rebuilt_actions.pull_events == []
    assert ci_silent(board) == []
    _assert_modeled_transitions_and_invariants(board)


def _stop_after_two_conflict_repairs(tmp_path: Path, start: str) -> tuple:
    if start == "after_approve":
        board, pr, reported, _approve = _approve_conflict_repaired(tmp_path)
    else:
        board = board_with(tmp_path, on=True)
        reported = on_base(board, "main")
        pr = built_with_ci_pending(board, sha(1))
        pr.conflict()
        board.ready(pr, sha(1), "ready-1")
        board.now[0] += BASE_UPDATE_GRACE_SECONDS
        board.poll()
    fix1 = board.claim("claude")
    pr.push(sha(2), ci="pending", state="dirty")
    ready2 = board.ready(pr, sha(2), "ready-2")
    board.queue.finish(fix1.id, owner="claude", handoff_comment_id=ready2)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    _rebuild_dispatcher(board)
    board.poll()
    fix2 = board.claim("claude")
    pr.push(sha(3), ci="pending", state="dirty")
    ready3 = board.ready(pr, sha(3), "ready-3")
    board.queue.finish(fix2.id, owner="claude", handoff_comment_id=ready3)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    _rebuild_dispatcher(board)
    board.poll()
    assert board.state("42")["stuck_reason"] == "base-update-failed-2"
    return board, pr, reported


@pytest.mark.parametrize("start", ["after_approve", "at_ready"])
def test_retry_after_base_update_failed_2_targets_current_head_and_bounds_next_conflict(
    tmp_path: Path, start: str
) -> None:
    board, pr, _reported = _stop_after_two_conflict_repairs(tmp_path, start)

    board.post(pr, "retry-conflict", RETRY.format(reason="Max: retry."), "grok-login")
    board.now[0] += 600
    _rebuild_dispatcher(board)
    board.poll()

    assert board.outcome("retry-conflict") == "queued-retry-fix"
    assert board.state("42")["stuck"] == 0
    retried = board.claim("claude")
    assert retried.request.action == "fix"
    assert retried.request.head == sha(3)
    detail = json.loads(retried.request.detail or "{}")
    assert detail["kind"] == "merge-only"
    assert detail["head"] == sha(3)
    rendered = render_brief(retried, bot="claude-bot", context=None)
    assert f"1. Check out the PR branch at {sha(3)} and run `git fetch origin main`." in rendered
    assert f"Check out the PR branch at {sha(2)}" not in rendered

    pr.push(sha(4), ci="pending", state="dirty")
    ready4 = board.ready(pr, sha(4), "ready-4")
    board.queue.finish(retried.id, owner="claude", handoff_comment_id=ready4)
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    _rebuild_dispatcher(board)
    board.poll()

    assert len(_merge_only_fix_jobs(board)) == 3
    assert board.state("42")["stuck"] == 1
    assert board.state("42")["stuck_reason"] == "base-update-failed-2"
    assert board.outcome(ready4) == "stuck-base-update-failed-2"
    assert board.queue.claim("claude") is None
    _assert_modeled_transitions_and_invariants(board)


@pytest.mark.parametrize(
    ("case", "expected_outcome"),
    [
        ("clean", "rejected-retry-not-conflicting"),
        ("unknown", "rejected-retry-not-conflicting"),
        ("reported-pending", "rejected-retry-not-conflicting"),
        ("already-repaired", "rejected-retry-already-repaired"),
        ("queue-owned", "rejected-retry-not-conflicting"),
        ("no-head", "rejected-retry-no-head"),
    ],
)
def test_retry_after_base_update_failed_2_rechecks_eligibility(
    tmp_path: Path, case: str, expected_outcome: str
) -> None:
    board, pr, reported = _stop_after_two_conflict_repairs(tmp_path, "after_approve")

    if case == "clean":
        pr.mergeable, pr.mergeable_state = True, "clean"
    elif case == "unknown":
        pr.mergeable, pr.mergeable_state = None, "unknown"
    elif case == "reported-pending":
        reported.add(sha(3))
    elif case == "already-repaired":
        pr.head = sha(2)
        pr.ci[sha(2)] = "pending"
        pr.conflict()
    elif case == "queue-owned":
        with board.queue.connect() as connection:
            connection.execute(
                "UPDATE ticket_state SET workflow_state = 'merge-queue', approved_head = ? "
                "WHERE repo = 'owner/repo' AND ticket_id = '42'",
                (sha(3),),
            )
            connection.commit()
    elif case == "no-head":
        base_snapshot = board.snapshot
        board.snapshot = lambda pull, *, fresh=False: replace(
            base_snapshot(pull, fresh=fresh), current_head=None
        )

    board.post(pr, "retry-ineligible", RETRY.format(reason="Max: retry."), "grok-login")
    board.now[0] += 600
    _rebuild_dispatcher(board)
    board.poll()

    assert board.outcome("retry-ineligible") == expected_outcome
    assert board.state("42")["stuck"] == 1
    assert board.state("42")["stuck_reason"] == "base-update-failed-2"
    assert len(_merge_only_fix_jobs(board)) == 2
    assert board.queue.claim("claude") is None
    assert expected_outcome in RETRY_REJECTION_NOTES


def test_retry_stopped_merge_only_fix_rechecks_eligibility_and_targets_moved_head(
    tmp_path: Path,
) -> None:
    board, pr, _reported, _approve = _approve_conflict_repaired(tmp_path / "moved")
    fix1 = board.claim("claude")
    assert fix1.request.head == sha(1)
    assert board.queue.stop(fix1.id, actor="max").outcome == "stopped"
    assert board.state("42")["stuck_reason"] == STOPPED_BY_APPROVER

    pr.push(sha(2), ci="pending", state="dirty")
    board.post(pr, "retry-moved", RETRY.format(reason="Max: retry."), "grok-login")
    board.now[0] += 600
    _rebuild_dispatcher(board)
    board.poll()

    assert board.outcome("retry-moved") == "queued-retry-fix"
    replayed = board.claim("claude")
    assert replayed.request.head == sha(2)
    detail = json.loads(replayed.request.detail or "{}")
    assert detail["kind"] == "merge-only"
    assert detail["head"] == sha(2)
    rendered = render_brief(replayed, bot="claude-bot", context=None)
    assert f"1. Check out the PR branch at {sha(2)} and run `git fetch origin main`." in rendered

    board2, pr2, _reported2, _approve2 = _approve_conflict_repaired(tmp_path / "clean")
    fix2 = board2.claim("claude")
    assert board2.queue.stop(fix2.id, actor="max").outcome == "stopped"
    pr2.mergeable, pr2.mergeable_state = True, "clean"
    board2.post(pr2, "retry-clean", RETRY.format(reason="Max: retry."), "grok-login")
    board2.now[0] += 600
    _rebuild_dispatcher(board2)
    board2.poll()

    assert board2.outcome("retry-clean") == "rejected-retry-not-conflicting"
    assert board2.state("42")["stuck"] == 1
    assert board2.queue.claim("claude") is None
    assert len(_merge_only_fix_jobs(board2)) == 1


def _start_conflict_repair(tmp_path: Path, start: str) -> tuple:
    if start == "after_approve":
        board, pr, reported, _approve = _approve_conflict_repaired(tmp_path)
        return board, pr, reported
    board = board_with(tmp_path, on=True)
    reported = on_base(board, "main")
    pr = built_with_ci_pending(board, sha(1))
    pr.conflict()
    board.ready(pr, sha(1), "ready-1")
    board.now[0] += BASE_UPDATE_GRACE_SECONDS
    board.poll()
    assert len(_merge_only_fix_jobs(board)) == 1
    return board, pr, reported


@pytest.mark.parametrize("start", ["after_approve", "at_ready"])
@pytest.mark.parametrize("failure_mode", ["lost_handoff", "link_drop"])
def test_failed_merge_only_reconciles_moved_clean_head_without_replaying_old_head(
    tmp_path: Path, start: str, failure_mode: str
) -> None:
    board, pr, _reported = _start_conflict_repair(tmp_path, start)
    fix = board.claim("claude")
    assert fix.request.head == sha(1)

    pr.push(sha(2), ci="success", state="clean")
    board.queue.finish(fix.id, owner="claude", handoff_comment_id=None)
    if failure_mode == "link_drop":
        (tmp_path / "ld").mkdir()
        DevicePool(board.queue, config_of(machines_file(tmp_path / "ld", box_enabled=False)))
        with board.queue.connect() as connection:
            record_job_event(connection, fix.id, LINK_DROP, "ssh link dropped", board.now[0])
            connection.commit()
        board.now[0] += max(LINK_DROP_BACKOFF_SECONDS)

    _rebuild_dispatcher(board)
    board.poll()
    board.poll()

    assert board.queue.claim("claude") is None
    assert len(_merge_only_fix_jobs(board)) == 1
    assert board.state("42")["workflow_state"] == "review"
    review = board.claim("codex")
    assert review.request.head == sha(2)
    _assert_modeled_transitions_and_invariants(board)


def test_failed_merge_only_reconciles_moved_pending_unknown_and_dirty_heads(
    tmp_path: Path,
) -> None:
    board_pending, pr_pending, _ = _start_conflict_repair(tmp_path / "pending", "after_approve")
    fix_pending = board_pending.claim("claude")
    pr_pending.push(sha(2), ci="pending", state="clean")
    board_pending.queue.finish(fix_pending.id, owner="claude", handoff_comment_id=None)
    _rebuild_dispatcher(board_pending)
    board_pending.poll()
    board_pending.poll()
    assert board_pending.queue.claim("claude") is None
    assert len(_merge_only_fix_jobs(board_pending)) == 1
    pr_pending.ci[sha(2)] = "success"
    board_pending.poll()
    assert board_pending.claim("codex").request.head == sha(2)

    board_unknown, pr_unknown, _ = _start_conflict_repair(tmp_path / "unknown", "after_approve")
    fix_unknown = board_unknown.claim("claude")
    pr_unknown.push(sha(2), ci="pending", state="unknown")
    pr_unknown.mergeable = None
    board_unknown.queue.finish(fix_unknown.id, owner="claude", handoff_comment_id=None)
    _rebuild_dispatcher(board_unknown)
    board_unknown.poll()
    board_unknown.poll()
    assert board_unknown.queue.claim("claude") is None
    assert len(_merge_only_fix_jobs(board_unknown)) == 1
    pr_unknown.mergeable, pr_unknown.mergeable_state = True, "clean"
    board_unknown.poll()
    assert board_unknown.queue.claim("claude") is None
    assert len(_merge_only_fix_jobs(board_unknown)) == 1

    board_dirty, pr_dirty, _ = _start_conflict_repair(tmp_path / "dirty", "after_approve")
    fix1 = board_dirty.claim("claude")
    pr_dirty.push(sha(2), ci="pending", state="dirty")
    board_dirty.queue.finish(fix1.id, owner="claude", handoff_comment_id=None)
    _rebuild_dispatcher(board_dirty)
    board_dirty.poll()
    board_dirty.poll()

    retried = board_dirty.claim("claude")
    assert retried.request.head == sha(2)
    detail = json.loads(retried.request.detail or "{}")
    assert detail["kind"] == "merge-only"
    assert detail["head"] == sha(2)
    rendered = render_brief(retried, bot="claude-bot", context=None)
    assert f"1. Check out the PR branch at {sha(2)} and run `git fetch origin main`." in rendered
    assert f"Check out the PR branch at {sha(1)}" not in rendered

    pr_dirty.push(sha(3), ci="pending", state="dirty")
    board_dirty.queue.finish(retried.id, owner="claude", handoff_comment_id=None)
    _rebuild_dispatcher(board_dirty)
    board_dirty.poll()
    board_dirty.poll()

    assert board_dirty.queue.claim("claude") is None
    assert board_dirty.state("42")["stuck"] == 1
    assert board_dirty.state("42")["stuck_reason"] == "base-update-failed-2"
    assert len(_merge_only_fix_jobs(board_dirty)) == 2


def test_failed_merge_only_keeps_bounded_retry_on_still_conflicting_original_head(
    tmp_path: Path,
) -> None:
    board, _pr, _reported, _approve = _approve_conflict_repaired(tmp_path)
    fix1 = board.claim("claude")
    assert fix1.request.head == sha(1)
    assert fix1.request.attempt == 1
    board.queue.finish(fix1.id, owner="claude", handoff_comment_id=None)
    _rebuild_dispatcher(board)
    board.poll()

    fix2 = board.claim("claude")
    assert fix2.request.head == sha(1)
    assert fix2.request.attempt == 2
    rendered = render_brief(fix2, bot="claude-bot", context=None)
    assert f"1. Check out the PR branch at {sha(1)} and run `git fetch origin main`." in rendered
    board.queue.finish(fix2.id, owner="claude", handoff_comment_id=None)
    _rebuild_dispatcher(board)
    board.poll()

    assert board.queue.claim("claude") is None
    assert board.state("42")["stuck"] == 1
    assert board.state("42")["stuck_reason"] == "job-failed-2"
    assert len(_merge_only_fix_jobs(board)) == 2


def test_stranded_and_cancelled_merge_only_do_not_replay_moved_clean_head(
    tmp_path: Path,
) -> None:
    board, pr, _reported, _approve = _approve_conflict_repaired(tmp_path / "stranded")
    (tmp_path / "m1").mkdir()
    pool = DevicePool(board.queue, config_of(machines_file(tmp_path / "m1", box_enabled=False)))
    claimed = pool.claim("claude")
    assert claimed is not None
    fix = claimed[0]
    pool.attach_runner(fix.id, owner="claude", pid=11, start="r", alive=lambda *_: False)
    pool.attach_worker(fix.id, owner="claude", remote=True, tag="e" * 32)
    (tmp_path / "m2").mkdir()
    now_config = config_of(machines_file(tmp_path / "m2", box_enabled=False))
    board.dispatcher.devices = board.dispatcher.retry.devices = DeviceMonitor(
        pool, now_config, FakeTransport(check=255), alive=lambda *_: True
    )
    board.poll()
    pr.push(sha(2), ci="success", state="clean")
    board.post(pr, "retry-stranded-moved", RETRY.format(reason="Max: retry."), "grok-login")
    board.poll()
    board.poll()

    assert board.outcome("retry-stranded-moved") == "rejected-retry-not-conflicting"
    assert board.queue.claim("claude") is None
    assert len(_merge_only_fix_jobs(board)) == 1
    assert board.claim("codex").request.head == sha(2)

    board2, pr2, _reported2, _approve2 = _approve_conflict_repaired(tmp_path / "cancelled")
    [job_row] = _merge_only_fix_jobs(board2)
    assert board2.queue.cancel(job_row["id"], RESTORED)
    pr2.push(sha(2), ci="success", state="clean")
    _rebuild_dispatcher(board2)
    board2.poll()
    board2.poll()

    assert board2.queue.claim("claude") is None
    assert len(_merge_only_fix_jobs(board2)) == 1
    assert board2.claim("codex").request.head == sha(2)
