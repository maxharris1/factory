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
from lib.queue import JobRequest, Proof
from lib.secret_scan import ScanResult
from lib.status import SQLiteStatusReader, build_status, render
from lib.update_check import MovedHead
from tests.merge_queue_support import APPROVE, Board, BoardActions, sha
from tests.pool_helpers import CLAIM_PROOF
from tests.qa_support import evidence_verdict, qa_config, qa_report, scenarios
from tests.test_dispatcher import VERDICT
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
from tests.test_unfinished_review_approve import _in_review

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


def _queued_then(board: Board, *late: tuple[str, str]):
    """An approved PR waiting in the queue, then late (id, verdict) comments,
    then a mergeable answer from GitHub."""
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    assert board.state("42")["workflow_state"] == "merge-queue"
    for comment_id, verdict in late:
        body = VERDICT.format(round="1/3", head=pr.head, verdict=verdict, risk="high")
        board.post(pr, comment_id, body, "codex-login")
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(3):
        board.poll()
    return pr


@pytest.mark.parametrize("hold", [None, HoldConfig(approver=APPROVER)], ids=["no-hold", "hold"])
@pytest.mark.parametrize("verdict", ["REVISE", "BLOCKED"])
def test_a_late_objection_holds_the_queued_pr_until_the_approver_oks_it(
    tmp_path: Path, verdict: str, hold: HoldConfig | None
) -> None:
    board = Board(tmp_path, hold=hold)
    pr = _queued_then(board, ("late", verdict))

    assert board.actions.merges == []
    assert board.state("42")["queue_hold_head"] == pr.head
    (wake,) = board.wakes("awaiting-ok")
    assert (wake["reasons"], wake["verdict"]) == (["late-verdict"], "late")

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    for _ in range(2):
        board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_an_objection_whose_approve_can_no_longer_be_read_still_holds(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    approve = board.build_and_approve(pr, mergeable=None)
    pr.comments = [item for item in pr.comments if item.id != approve]
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high"), "codex-login")
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(3):
        board.poll()

    assert board.actions.merges == []


def test_a_verdict_nobody_trusted_posted_does_not_hold_the_queue(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high"), "stranger")
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(2):
        board.poll()

    assert board.actions.merges == [(True, sha(1))]


def test_an_evidence_check_approve_does_not_answer_a_late_objection(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high"), "codex-login")
    evidence = APPROVE.format(round="1/3", head=pr.head).replace(" -->", " check=qa-evidence -->")
    board.post(pr, "evidence", evidence, "codex-login")
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(3):
        board.poll()

    assert board.actions.merges == []


def _object(board: Board, pr, comment_id: str, *, head: str | None = None, verdict: str = "REVISE") -> None:
    body = VERDICT.format(round="1/3", head=head or pr.head, verdict=verdict, risk="high")
    board.post(pr, comment_id, body, "codex-login")


def _answer(board: Board, pr, comment_id: str, *, body: str = "", job: str = "finished") -> None:
    """An APPROVE posted while the PR is queued, from a review job of its own."""
    if job != "none":
        board.queue.enqueue(
            JobRequest(
                repo=pr.repo,
                ticket_id=pr.number,
                action="review",
                recipient="codex",
                source_comment_id=comment_id,
                timeout_seconds=600,
                head=pr.head,
            ),
            dedupe_key=f"review-{comment_id}",
        )
        claimed = board.claim("codex")
    board.post(pr, comment_id, APPROVE.format(round="1/3", head=pr.head) + body, "codex-login")
    if job == "finished":
        board.queue.finish(claimed.id, owner="codex", handoff_comment_id=comment_id, proof=Proof(CLAIM_PROOF))


def _queued(tmp_path: Path, *, rule_engine: str = "off", **options):
    options.setdefault("hold", HoldConfig(approver=APPROVER, paths=("src/**",)))
    board = Board(tmp_path, **options)
    board.factory = replace(board.factory, rule_engine=rule_engine)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.mergeable, pr.mergeable_state = True, "clean"
    return board, pr


def _reviewed(tmp_path: Path):
    """_queued, with every handoff registered by its own job."""
    board = Board(tmp_path, hold=HoldConfig(approver=APPROVER, paths=("src/**",)))
    pr, job = _in_review(board)
    pr.mergeable, pr.mergeable_state = None, None
    approve = board.approve(pr)
    board.queue.finish(job.id, owner="codex", handoff_comment_id=approve, proof=Proof(CLAIM_PROOF))
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    pr.mergeable, pr.mergeable_state = True, "clean"
    return board, pr


def _polls(board: Board, times: int = 3) -> list[dict]:
    for _ in range(times):
        board.poll()
    return board.wakes("awaiting-ok")


@pytest.mark.parametrize("rule_engine", ["off", "on"])
def test_a_late_objection_and_held_paths_are_reported_together(tmp_path: Path, rule_engine: str) -> None:
    board, pr = _queued(tmp_path, rule_engine=rule_engine)
    pr.changed_files = ("src/app.py",)
    _object(board, pr, "late")

    (wake,) = _polls(board)

    assert (wake["reasons"], wake["held_paths"], wake["verdict"]) == (
        ["paths", "late-verdict"], ["src/app.py"], "late",
    )
    assert any("held (paths,late-verdict, paths: src/app.py, verdict: late)" in line for line in board.log)
    with board.queue.connect() as connection:
        assert connection.execute("SELECT reasons FROM ship_holds").fetchone()[0] == "paths,late-verdict"

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    assert len(_polls(board, 2)) == 1
    assert board.actions.merges == [(True, sha(1))]


@pytest.mark.job_bound
@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_a_later_approve_answers_the_objection_but_not_the_held_paths(tmp_path: Path) -> None:
    board, pr = _reviewed(tmp_path)
    pr.changed_files = ("src/app.py",)
    _object(board, pr, "late")
    assert len(_polls(board)) == 1

    _answer(board, pr, "approve-2")
    assert len(_polls(board)) == 1
    assert board.actions.merges == []
    assert board.state("42")["queue_hold_head"] == pr.head
    with board.queue.connect() as connection:
        assert connection.execute("SELECT reasons FROM ship_holds").fetchone()[0] == "paths"

    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


@pytest.mark.job_bound
@pytest.mark.usefixtures("every_wake_reaches_grok")
@pytest.mark.parametrize(
    ("body", "job", "merges"),
    [
        ("", "finished", 1),
        ("- [blocking] f-1. Still broken.\n", "finished", 0),
        ("", "running", 0),
        ("", "none", 0),
    ],
    ids=["accepted", "refused", "unfinished", "no-job"],
)
def test_only_an_accepted_approve_answers_an_objection(
    tmp_path: Path, body: str, job: str, merges: int
) -> None:
    board, pr = _reviewed(tmp_path)
    _object(board, pr, "late")
    _answer(board, pr, "approve-2", body=body, job=job)

    _polls(board)

    assert len(board.actions.merges) == merges


def test_an_ok_from_before_the_objection_releases_only_the_paths(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    pr.changed_files = ("src/app.py",)
    assert len(_polls(board)) == 1
    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    _object(board, pr, "late")

    wakes = _polls(board)

    assert [wake["reasons"] for wake in wakes] == [["paths"], ["late-verdict"]]
    assert board.actions.merges == []
    board.post(pr, "ok-2", f"/ok {pr.head}", APPROVER)
    board.poll()
    assert board.actions.merges == [(True, sha(1))]


def test_an_objection_beside_an_unread_hold_waits_until_the_hold_is_read(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    pr.changed_files = None
    _object(board, pr, "late")
    assert _polls(board) == []
    assert board.actions.merges == []

    pr.changed_files = ("src/app.py",)
    (wake,) = _polls(board)
    assert wake["held_paths"] == ["src/app.py"]


def test_each_new_reason_or_objection_wakes_once_and_a_cleared_one_does_not(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    _object(board, pr, "late-1")
    assert [wake["reasons"] for wake in _polls(board)] == [["late-verdict"]]

    pr.changed_files = ("src/app.py",)
    pr.labels = ("factory:hold",)
    pr.label_events = (relabel(board, "e1"),)
    assert [wake["reasons"] for wake in _polls(board)[1:]] == [["label", "paths", "late-verdict"]]

    pr.labels = ()
    pr.label_events += (unlabel(board, "e2", APPROVER),)
    assert len(_polls(board)) == 2

    _object(board, pr, "late-2", verdict="BLOCKED")
    wakes = _polls(board)
    assert (len(wakes), wakes[-1]["verdict"]) == (3, "late-2")
    assert board.actions.merges == []


def test_a_visual_qa_hold_is_reported_with_the_objection(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge")
    board.factory = replace(board.factory, qa=replace(qa_config(), visual_hold=True))
    pr = board.open("1", sha(1))
    pr.mergeable, pr.mergeable_state = None, None
    board.go(pr, "go-1")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1), body=scenarios("qa-1"))
    board.poll()
    board.finish("codex")
    board.approve(pr)
    board.poll()
    board.finish("qa")
    board.post(pr, "qa-1", qa_report(sha(1), "PASS"), "grok-login")
    board.poll()
    assert board.state("1")["workflow_state"] == "merge-queue"
    with board.queue.connect() as connection:
        connection.execute("UPDATE qa_runs SET visual = 1, evidence_dir = 'evidence'")
    _object(board, pr, "late")
    pr.mergeable, pr.mergeable_state = True, "clean"

    (wake,) = _polls(board)

    assert wake["reasons"] == ["visual-qa-review", "late-verdict"]
    assert (wake["qa"]["result"], wake["verdict"]) == ("PASS", "late")
    assert board.actions.merges == []


@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_an_objection_cannot_be_withdrawn_by_changing_its_comment(tmp_path: Path, change: str) -> None:
    board, pr = _queued(tmp_path)
    _object(board, pr, "late")
    _polls(board)
    late = pr.comments.pop()
    if change == "edited":
        pr.comments.append(replace(late, body="Never mind.", edited_at=board.now[0]))

    _polls(board)

    assert board.actions.merges == []


@pytest.mark.parametrize("case", ["edited", "same-second", "before-the-edit"])
def test_an_ok_that_cannot_answer_the_objection_does_not_release_it(tmp_path: Path, case: str) -> None:
    board, pr = _queued(tmp_path)
    _object(board, pr, "100")
    board.post(pr, "101", OK.format(head=pr.head), APPROVER)
    late, ok = pr.comments[-2:]
    if case == "edited":
        ok = replace(ok, edited_at=ok.created_at + 1)
    elif case == "same-second":
        ok = replace(ok, created_at=late.created_at)
    else:
        late = replace(late, edited_at=ok.created_at + 1)
    pr.comments[-2:] = [late, ok]

    _polls(board)

    assert board.actions.merges == []


def test_an_approve_edited_into_an_objection_holds_despite_an_earlier_ok(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    index = next(i for i, item in enumerate(pr.comments) if item.id.startswith("approve-"))
    body = VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high")
    pr.comments[index] = replace(pr.comments[index], body=body, edited_at=board.now[0] + 1)

    _polls(board)

    assert board.actions.merges == []


def test_an_objection_at_a_head_between_two_updates_still_holds(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    pr.labels = ("factory:hold",)
    for number in (2, 3):
        pr.conflict()
        board.poll()
        board.finish("claude")
        pr.push(sha(number))
        board.ready(pr, sha(number))
        board.poll()
        assert board.state("42")["approved_head"] == sha(number)
        if number == 2:
            _object(board, pr, "late")
    pr.labels = ()

    wakes = _polls(board)

    assert board.actions.merges == []
    assert (wakes[-1]["head"], wakes[-1]["verdict"]) == (sha(3), "late")


def test_a_verdict_on_a_head_replaced_before_the_approve_does_not_hold(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1))
    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()
    board.finish("codex")
    board.approve(pr)
    _object(board, pr, "late", head=sha(1))
    _polls(board)

    assert board.actions.merges == [(True, sha(2))]


def test_an_objection_under_ship_after_wakes_its_approver_once(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path, hold=None, ship="after:tracy-site")
    _object(board, pr, "late")

    (wake,) = _polls(board)

    assert (wake["approver"], wake["verdict"]) == ("tracy-site", "late")
    assert wake["clears_with"] == f"<!-- orch:v1 kind=ok from=tracy-site role=approver head={sha(1)} -->"
    assert board.state("42")["workflow_state"] == "waiting-external"
    assert (board.actions.merges, board.actions.fast_forwards) == ([], [])


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_an_evidence_check_that_passes_on_its_second_run_answers_its_first(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge")
    board.factory = replace(board.factory, qa=replace(qa_config(), gate="block"))
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    board.finish("codex")
    board.post(pr, "qa-1", qa_report(sha(1), "PASS"), "grok-login")
    board.finish("qa")
    board.approve(pr)
    board.poll()
    for comment_id, verdict in (("evidence-1", "BLOCKED"), ("evidence-2", "APPROVE")):
        job = board.claim("codex")
        board.post(pr, comment_id, evidence_verdict(sha(1), verdict_=verdict), "codex-login")
        board.queue.finish(job.id, owner="codex", handoff_comment_id=comment_id)
        board.poll()
        if verdict == "BLOCKED":
            assert board.state("42")["workflow_state"] == "blocked"
            board.go(pr, "go-again")
            board.now[0] += 600
            board.poll()
    _polls(board)

    assert board.actions.merges == [(True, sha(1))]


def test_an_answered_objection_stays_answered_across_a_trivial_base_update(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    board.dispatcher._approval_covers = lambda ticket, approved, head: True
    _object(board, pr, "late")
    assert len(_polls(board)) == 1
    board.post(pr, "ok-1", OK.format(head=pr.head), APPROVER)
    pr.conflict()
    board.poll()
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))

    assert len(_polls(board)) == 1
    assert board.actions.merges == [(True, sha(2))]


def test_a_second_reason_without_an_id_wakes_again(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    pr.changed_files = ("src/app.py",)
    assert len(_polls(board)) == 1
    pr.labels = ("factory:hold",)

    assert [wake["reasons"] for wake in _polls(board)] == [["paths"], ["label", "paths"]]


def test_a_settled_revise_at_the_approved_head_does_not_hold_when_the_approve_is_gone(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1))
    board.poll()
    board.finish("codex")
    board.revise(pr, "1/3")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1), "ready-again")
    board.poll()
    board.finish("codex")
    pr.mergeable, pr.mergeable_state = None, None
    approve = board.approve(pr, "2/3")
    board.poll()
    pr.comments = [item for item in pr.comments if item.id != approve]
    pr.mergeable, pr.mergeable_state = True, "clean"

    assert _polls(board) == []
    assert board.actions.merges == [(True, sha(1))]
