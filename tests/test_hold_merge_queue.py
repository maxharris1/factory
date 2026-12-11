from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from lib.dashboard_pages.inbox import waiting_rows
from lib.dispatcher import LabelEvent, TrackedTicket
from lib.factory_md import HoldConfig
from lib.github_actions import GitHubReviewActions
from lib.secret_scan import ScanResult
from lib.status import SQLiteStatusReader, build_status, render
from lib.update_check import MovedHead
from tests.merge_queue_support import Board, BoardActions, sha
from tests.qa_support import qa_config, qa_report, scenarios
from tests.test_github_actions import (
    HEAD,
    MARK_READY,
    MERGE,
    PR_COMMITS,
    PULL,
    adapter,
    draft_pull,
    served,
)

APPROVER = "grok-login"
OK = "<!-- orch:v1 kind=ok head={head} -->\nOK after UI QA.\n"


def held_board(tmp_path: Path) -> Board:
    return Board(
        tmp_path,
        ship="merge",
        hold=HoldConfig(approver=APPROVER, paths=("src/**/*.tsx",)),
    )


def open_held(board: Board, head: str = sha(1)):
    pr = board.open("42", head)
    pr.changed_files = ("src/view/Button.tsx",)
    board.build_and_approve(pr)
    return pr


def test_a_paths_hold_with_an_ok_merges_from_the_queue(tmp_path: Path) -> None:
    board = held_board(tmp_path)
    pr = open_held(board)
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    assert board.actions.merges == []

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()

    assert board.actions.merges == [(True, sha(1))]
    assert board.state("42")["workflow_state"] == "merged"


def test_a_paths_hold_without_an_ok_stays_held(tmp_path: Path) -> None:
    board = held_board(tmp_path)
    open_held(board)

    for _ in range(3):
        board.poll()

    assert board.actions.merges == []
    assert board.state("42")["workflow_state"] == "awaiting-ok"


def test_a_label_hold_with_an_ok_merges_and_a_label_put_back_after_the_ok_holds_again(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    pr = board.open("42", sha(1))
    pr.labels = ("factory:hold",)
    pr.label_events = (relabel(board, "e1"),)
    board.build_and_approve(pr, mergeable=None)
    assert board.state("42")["workflow_state"] == "awaiting-ok"

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    pr.label_events += (relabel(board, "e2"),)
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(2):
        board.poll()
    assert board.actions.merges == []
    assert f"merge-queue: owner/repo#42 waits at {sha(1)[:12]}: held (label)" in board.log
    assert len(board.wakes("awaiting-ok")) == 2

    board.post(pr, "ok-2", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_an_old_ok_does_not_clear_a_label_put_back_then_removed_by_someone_else(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    pr = board.open("42", sha(1))
    pr.labels = ("factory:hold",)
    pr.label_events = (relabel(board, "e1"),)
    board.build_and_approve(pr, mergeable=None)
    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"

    pr.label_events += (unlabel(board, "e2", "codex-login"), relabel(board, "e3"))
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    pr.labels = ()
    pr.label_events += (unlabel(board, "e4", "codex-login"),)
    board.poll()
    assert board.actions.merges == []

    pr.label_events += (unlabel(board, "e5", APPROVER),)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_the_queue_logs_each_wait_reason_once_per_head(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    pr.labels = ("factory:hold",)
    pr.mergeable, pr.mergeable_state = True, "clean"

    for _ in range(3):
        board.poll()
    pr.mergeable, pr.mergeable_state = None, None
    board.poll()
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    pr.push(sha(2))
    for _ in range(3):
        board.poll()

    assert board.actions.merges == []
    assert [line for line in board.log if " waits at " in line] == [
        f"merge-queue: owner/repo#42 waits at {sha(1)[:12]}: not mergeable (pending)",
        f"merge-queue: owner/repo#42 waits at {sha(1)[:12]}: held (label)",
        f"merge-queue: owner/repo#42 waits at {sha(2)[:12]}: "
        f"approval at {sha(1)[:12]} does not cover {sha(2)[:12]}",
    ]


class GitHubMergeActions(BoardActions):
    def __init__(self, board: Board, github: GitHubReviewActions):
        super().__init__(board)
        self.github = github

    def merge(self, ticket: TrackedTicket, *, squash: bool, match_head_commit: str) -> None:
        self.github.merge(ticket, squash=squash, match_head_commit=match_head_commit)
        super().merge(ticket, squash=squash, match_head_commit=match_head_commit)


def test_a_draft_queue_head_is_marked_ready_then_merged_at_the_head(tmp_path: Path) -> None:
    board = held_board(tmp_path)
    pr = open_held(board, head=HEAD)
    github, gh = adapter()
    gh.route(PULL, draft_pull())
    gh.route(MARK_READY, served("graphql-mark-ready.json"))
    gh.route(PR_COMMITS, served("pull-42-commits.json"))
    gh.route(MERGE, served("merge-squash-200.json"))
    board.actions = board.dispatcher.review_actions = GitHubMergeActions(board, github)

    board.post(pr, "ok-1", OK.format(head=HEAD), APPROVER)
    board.poll()

    assert gh.keys() == [PULL, MARK_READY, PR_COMMITS, MERGE]
    assert f"sha={HEAD}" in gh.calls[-1]
    assert board.state("42")["workflow_state"] == "merged"


def unlabel(board: Board, event_id: str, actor: str) -> LabelEvent:
    board.now[0] += 1
    return LabelEvent(
        id=event_id,
        action="unlabeled",
        label="factory:hold",
        actor=actor,
        created_at=board.now[0],
    )


def relabel(board: Board, event_id: str) -> LabelEvent:
    board.now[0] += 1
    return LabelEvent(
        id=event_id,
        action="labeled",
        label="factory:hold",
        actor="codex-login",
        created_at=board.now[0],
    )


def test_moved_head_hold_after_update_from_main_wakes_surfaces_and_unblocks_behind(
    tmp_path: Path,
) -> None:
    board = Board(
        tmp_path,
        ship="handoff",
        finish_line="merge",
        hold=HoldConfig(approver=APPROVER, paths=(".github/**",)),
    )
    board.factory = replace(board.factory, rule_engine="on")
    main_head = sha(99)
    board.dispatcher.moved_head = lambda repo, base, ok_head, head: MovedHead(
        parents=(ok_head, main_head),
        second_parent_on_base=True,
        remerge_empty=True,
        paths=frozenset({".github/workflows/ci.yml"}),
        scan=ScanResult("clean", ()),
    )

    pr1 = board.open("1", sha(1))
    pr1.changed_files = (".github/workflows/ci.yml",)
    board.build_and_approve(pr1, mergeable=None)
    assert board.state("1")["workflow_state"] == "awaiting-ok"
    board.post(pr1, "ok-1", OK.format(head=sha(1)), APPROVER)
    board.poll()
    assert board.state("1")["workflow_state"] == "merge-queue"
    assert board.actions.handoffs == [sha(1)]

    pr2 = board.open("2", sha(20))
    pr2.changed_files = ("lib/other.py",)
    board.build_and_approve(pr2, mergeable=None)
    pr3 = board.open("3", sha(30))
    pr3.changed_files = (".github/workflows/ci.yml",)
    board.build_and_approve(pr3, mergeable=None)
    board.post(pr3, "ok-3", OK.format(head=sha(30)), APPROVER)
    board.poll()
    assert board.state("3")["workflow_state"] == "merge-queue"

    pr1.conflict()
    board.poll()
    assert board.state("1")["workflow_state"] == "updating"
    board.finish("claude")
    pr1.push(sha(2))
    board.ready(pr1, sha(2))
    pr2.mergeable, pr2.mergeable_state = True, "clean"
    pr3.mergeable, pr3.mergeable_state = True, "clean"
    board.poll()

    assert board.state("1")["workflow_state"] == "merge-queue"
    assert board.state("1")["queue_hold_head"] == sha(2)
    assert board.actions.merges == [(True, sha(20))]
    assert board.state("2")["workflow_state"] == "merged"

    wakes = [wake for wake in board.wakes("awaiting-ok") if wake["head"] == sha(2)]
    assert len(wakes) == 1
    assert wakes[0]["approver"] == APPROVER
    assert wakes[0]["reasons"] == ["paths"]
    assert wakes[0]["held_paths"] == [".github/workflows/ci.yml"]

    with board.queue.connect() as connection:
        hold_row = connection.execute(
            "SELECT head, approver, reasons FROM ship_holds WHERE ticket_id = '1'"
        ).fetchone()
    assert (hold_row["head"], hold_row["approver"], hold_row["reasons"]) == (
        sha(2),
        APPROVER,
        "paths",
    )

    log_path = tmp_path / "events.jsonl"
    log_path.write_text("", encoding="utf-8")
    snap = collect_snapshot(tmp_path / "d.db", log_path, now=board.now[0])
    t1 = next(row for row in snap["tickets"] if row["ticket_id"] == "1")
    assert t1["state"] == "merge-queue"
    assert t1["waiting_on"] == APPROVER
    assert t1["wait"]["why"] == "awaiting-ok"
    assert t1["actions"] == ["ok", "close"]
    assert [row["ticket_id"] for row in waiting_rows(snap)] == ["1"]

    source = SQLiteStatusReader(tmp_path / "d.db")
    rendered = render(build_status(source, source, clock=lambda: board.now[0]))
    assert f"owner/repo#1 merge-queue waiting on {APPROVER}" in rendered

    # Second poll merges #3 past held #1 without firing a duplicate wake.
    board.poll()
    assert board.actions.merges == [(True, sha(20)), (True, sha(30))]
    assert len([wake for wake in board.wakes("awaiting-ok") if wake["head"] == sha(2)]) == 1

    # Max posts /ok at the updated head: #1 clears queue_hold_head and merges without double handoff.
    board.post(pr1, "ok-2", OK.format(head=sha(2)), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(20)), (True, sha(30)), (True, sha(2))]
    assert board.state("1")["workflow_state"] == "merged"
    assert board.state("1")["queue_hold_head"] is None
    assert board.actions.handoffs.count(sha(1)) == 1
    assert sha(2) not in board.actions.handoffs


def test_relabeling_a_merge_queue_pr_at_same_head_wakes_once_per_relabel(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    pr = board.open("42", sha(1))
    pr.labels = ("factory:hold",)
    pr.label_events = (relabel(board, "e1"),)
    board.build_and_approve(pr, mergeable=None)
    assert len(board.wakes("awaiting-ok")) == 1

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert board.state("42")["queue_hold_head"] is None

    pr.label_events += (relabel(board, "e2"),)
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(3):
        board.poll()

    assert board.actions.merges == []
    assert board.state("42")["queue_hold_head"] == sha(1)
    assert len(board.wakes("awaiting-ok")) == 2
    assert json.loads(
        board.queue.connect().execute(
            "SELECT detail FROM jobs WHERE action = 'awaiting-ok' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()[0]
    )["reasons"] == ["label"]

    board.post(pr, "ok-2", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]
    assert board.state("42")["queue_hold_head"] is None


def test_behind_held_pr_also_wakes_while_third_pr_merges_past_both(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    pr1 = board.open("1", sha(1))
    pr2 = board.open("2", sha(2))
    pr3 = board.open("3", sha(3))
    for pr in (pr1, pr2, pr3):
        board.build_and_approve(pr, mergeable=None)
    for pr in (pr1, pr2, pr3):
        pr.mergeable, pr.mergeable_state = True, "clean"
    pr1.labels = ("factory:hold",)
    pr1.label_events = (relabel(board, "e1"),)
    pr2.labels = ("factory:hold",)
    pr2.label_events = (relabel(board, "e2"),)

    board.poll()
    board.poll()

    assert board.actions.merges == [(True, sha(3))]
    assert board.state("1")["queue_hold_head"] == sha(1)
    assert board.state("2")["queue_hold_head"] == sha(2)
    assert sorted(wake["head"] for wake in board.wakes("awaiting-ok")) == sorted([sha(1), sha(2)])


def test_a_readable_hold_behind_a_head_waiting_on_ci_is_recorded_and_wakes(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    pr1, pr2, pr3 = (board.open(n, sha(int(n))) for n in ("1", "2", "3"))
    for pr in (pr1, pr2, pr3):
        board.build_and_approve(pr, mergeable=None)
    for pr in (pr1, pr2, pr3):
        pr.mergeable, pr.mergeable_state = True, "clean"
    pr1.ci[pr1.head] = "pending"
    pr2.labels = ("factory:hold",)
    pr2.label_events = (relabel(board, "e1"),)

    board.poll()

    assert board.actions.merges == [(True, sha(3))]
    assert board.state("2")["queue_hold_head"] == sha(2)
    assert [wake["head"] for wake in board.wakes("awaiting-ok")] == [sha(2)]
    with board.queue.connect() as connection:
        hold_row = connection.execute(
            "SELECT head FROM ship_holds WHERE ticket_id = '2'"
        ).fetchone()
    assert hold_row["head"] == sha(2)

    pr2.labels = ()
    pr2.label_events += (unlabel(board, "e2", APPROVER),)
    pr2.ci[pr2.head] = "failure"
    board.poll()

    assert board.state("2")["queue_hold_head"] is None
    assert board.actions.merges == [(True, sha(3))]


@pytest.mark.parametrize("release", ["approver-unlabels", "approver-oks"])
def test_releasing_a_queue_hold_clears_its_marker_while_ci_still_blocks(
    tmp_path: Path, release: str
) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.mergeable, pr.mergeable_state = True, "clean"
    pr.labels = ("factory:hold",)
    pr.label_events = (relabel(board, "e1"),)
    board.poll()
    assert board.state("42")["queue_hold_head"] == sha(1)

    if release == "approver-unlabels":
        pr.labels = ()
        pr.label_events += (unlabel(board, "e2", APPROVER),)
        pr.ci[pr.head] = "failure"
    else:
        pr.ci[pr.head] = "pending"
        board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()

    assert board.actions.merges == []
    assert board.state("42")["queue_hold_head"] is None
    log_path = tmp_path / "events.jsonl"
    log_path.write_text("", encoding="utf-8")
    snap = collect_snapshot(tmp_path / "d.db", log_path, now=board.now[0])
    row = next(row for row in snap["tickets"] if row["ticket_id"] == "42")
    assert "ok" not in row["actions"]
    assert row.get("waiting_on") != APPROVER
    assert (row.get("wait") or {}).get("why") != "awaiting-ok"


def test_removing_the_label_from_a_path_held_head_does_not_wake_again(
    tmp_path: Path,
) -> None:
    board = Board(
        tmp_path,
        ship="handoff",
        finish_line="merge",
        hold=HoldConfig(approver=APPROVER, paths=(".github/**",)),
    )
    board.factory = replace(board.factory, rule_engine="on")
    board.dispatcher.moved_head = lambda repo, base, ok_head, head: MovedHead(
        parents=(ok_head, sha(99)),
        second_parent_on_base=True,
        remerge_empty=True,
        paths=frozenset({".github/workflows/ci.yml"}),
        scan=ScanResult("clean", ()),
    )
    pr = board.open("1", sha(1))
    pr.changed_files = (".github/workflows/ci.yml",)
    board.build_and_approve(pr, mergeable=None)
    board.post(pr, "ok-1", OK.format(head=sha(1)), APPROVER)
    board.poll()
    pr.conflict()
    board.poll()
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    pr.labels = ("factory:hold",)
    pr.label_events = (relabel(board, "e1"),)
    board.poll()
    held = [wake for wake in board.wakes("awaiting-ok") if wake["head"] == sha(2)]
    assert [wake["reasons"] for wake in held] == [["label", "paths"]]

    pr.labels = ()
    pr.label_events += (unlabel(board, "e2", APPROVER),)
    board.poll()
    board.poll()

    assert board.actions.merges == []
    assert board.state("1")["queue_hold_head"] == sha(2)
    held = [wake for wake in board.wakes("awaiting-ok") if wake["head"] == sha(2)]
    assert len(held) == 1


def test_a_held_queue_head_with_qa_wakes_once_with_qa_detail_and_updates_behind(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="merge", hold=HoldConfig(approver=APPROVER))
    board.factory = replace(board.factory, qa=qa_config())
    pr1 = board.open("1", sha(1))
    pr1.mergeable, pr1.mergeable_state = None, None
    board.go(pr1, "go-1")
    board.poll()
    board.finish("claude")
    board.ready(pr1, sha(1), body=scenarios("qa-1"))
    board.poll()
    board.finish("codex")
    board.approve(pr1)
    board.poll()
    board.finish("qa")
    board.post(pr1, "qa-1", qa_report(sha(1), "PASS"), "grok-login")
    board.poll()
    pr2 = board.open("2", sha(2))
    board.build_and_approve(pr2, mergeable=None)

    pr1.labels = ("factory:hold",)
    pr1.label_events = (relabel(board, "e1"),)
    pr1.mergeable, pr1.mergeable_state = True, "clean"
    pr2.conflict()
    board.poll()

    with board.queue.connect() as connection:
        errors = [row["error"] for row in connection.execute("SELECT error FROM poll_errors")]
    assert "merge-queue:AttributeError" not in errors
    [wake] = board.wakes("awaiting-ok")
    assert wake["head"] == sha(1)
    assert wake["qa"]["result"] == "PASS"
    assert board.state("1")["queue_hold_head"] == sha(1)
    assert board.actions.merges == []
    assert [job["ticket_id"] for job in board.jobs("update-from-main")] == ["2"]
    assert board.state("2")["workflow_state"] == "updating"

    board.poll()
    assert len(board.wakes("awaiting-ok")) == 1
