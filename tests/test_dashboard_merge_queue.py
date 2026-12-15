"""The visual merge queue uses dispatch order, survives live refresh, and cannot authorize work."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, render_pages, render_static_assets
from lib.dashboard_pages.tickets import merge_rows
from lib.dispatch.constants import STACK_PARENT_CLOSED, UPDATE_CI_WAIT_SECONDS
from lib.dispatch.qa import Wait
from lib.factory_md import HoldConfig
from tests.dashboard_test_support import POLL_HARNESS, needs_node, run_harness
from tests.merge_queue_support import Board, sha
from tests.test_ci_rerun import RerunBoard
from tests.test_dashboard import NOW, add_feeder_item, add_ticket, make_db
from tests.test_merge_queue import _queue_of

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")


def snapshot(board: Board) -> dict:
    log = board.queue.path.with_suffix(".log")
    log.touch()
    return collect_snapshot(board.queue.path, log, now=board.now[0])


def test_long_wait_restarts_on_blocker_change_and_merge_removes_observation(tmp_path: Path) -> None:
    board = Board(tmp_path, hold=HoldConfig(approver="grok-login"))
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    board.now[0] += UPDATE_CI_WAIT_SECONDS
    board.poll()
    [row] = merge_rows(snapshot(board))
    q = row["merge_queue"]
    assert (q["reason"], q["long_wait"], q["ci"], q["base"]) == ("mergeability", True, "success", "Checking")
    assert q["wait_seconds"] == UPDATE_CI_WAIT_SECONDS + 1

    pr.mergeable, pr.mergeable_state = True, "clean"
    pr.labels = ("factory:hold",)
    board.poll()
    [row] = merge_rows(snapshot(board))
    q = row["merge_queue"]
    assert (q["reason"], q["label"]) == ("held", "Waiting for grok-login")
    assert q["age_seconds"] >= UPDATE_CI_WAIT_SECONDS and not q["long_wait"] and q["wait_seconds"] == 0
    pr.labels = ()
    board.poll()
    assert board.actions.merges == [(True, pr.head)]
    assert not merge_rows(snapshot(board))
    with board.queue.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM merge_queue_observations").fetchone()[0] == 0


def test_approved_head_uses_one_ci_rerun_and_merges_only_on_green(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    [pr] = _queue_of(board, "1")
    board.red(pr, pr.head, "17")
    for _ in range(3):
        board.poll()
    assert len(board.reruns) == 1
    assert not board.actions.merges and not board.jobs("fix")
    assert merge_rows(snapshot(board))[0]["merge_queue"]["reason"] == "ci-rerun"
    pr.ci[pr.head] = "success"
    board.poll()
    assert board.actions.merges == [(True, pr.head)]


def test_shared_base_failure_waits_without_charging_a_retry_or_repair(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True)
    [pr] = _queue_of(board, "1")
    board.base_red("pytest-11")
    board.red(pr, pr.head, "11", cause="code")
    board.poll()
    assert merge_rows(snapshot(board))[0]["merge_queue"]["reason"] == "ci-base-red"
    assert not board.reruns and not board.jobs("fix") and not board.actions.merges
    board.base.clear()
    board.poll()
    assert len(board.reruns) == 1
    pr.ci[pr.head] = "success"
    board.poll()
    assert board.actions.merges == [(True, pr.head)]


@pytest.mark.parametrize("held", [True, False])
def test_ci_still_red_after_rerun_respects_holds_and_retires_approval_before_repair(tmp_path: Path, held: bool) -> None:
    board = RerunBoard(tmp_path, hold=HoldConfig())
    board.factory = replace(board.factory, start_before_ci=True)
    [pr] = _queue_of(board, "1")
    if held:
        pr.labels = ("factory:hold",)
    board.red(pr, pr.head, "17")
    board.poll()
    assert not board.jobs("fix")
    board.red(pr, pr.head, "18")
    board.poll()
    board.poll()
    assert len(board.reruns) == 1 and not board.actions.merges
    if held:
        assert not board.jobs("fix")
        assert board.state("1")["workflow_state"] == "merge-queue"
    else:
        assert [job["head"] for job in board.jobs("fix")] == [pr.head]
        assert board.state("1")["workflow_state"] == "fixing"
        assert board.state("1")["approved_head"] is None
        assert not merge_rows(snapshot(board))


@pytest.mark.parametrize("conflict", [True, False])
def test_a_changed_head_cannot_use_the_queue_approval(tmp_path: Path, conflict: bool) -> None:
    board = RerunBoard(tmp_path)
    [pr] = _queue_of(board, "1")
    pr.push(sha(2))
    if conflict:
        pr.conflict()
    board.poll()
    assert not board.actions.merges and not board.jobs("update-from-main")
    assert merge_rows(snapshot(board))[0]["merge_queue"]["reason"] == "approval"


@pytest.mark.parametrize("case", ["untrusted", "other-head", "duplicate"])
def test_only_a_trusted_ready_for_the_new_conflicting_head_can_request_repair(tmp_path: Path, case: str) -> None:
    board = Board(tmp_path)
    [pr] = _queue_of(board, "1")
    pr.push(sha(2), state="dirty")
    del pr.ci[pr.head]
    board.ready(pr, sha(3) if case == "other-head" else pr.head)
    if case == "untrusted":
        pr.comments[-1] = replace(pr.comments[-1], author="other-user")
    if case == "duplicate":
        board.ready(pr, pr.head, comment_id="second-ready")
    board.poll()
    updates = [job["head"] for job in board.jobs("update-from-main")]
    assert updates == ([pr.head] if case == "duplicate" else [])
    assert board.state("1")["approved_head"] == sha(1)
    assert not board.actions.merges


def test_unavailable_fresh_read_hides_cached_green_checks(tmp_path: Path, monkeypatch) -> None:
    board = Board(tmp_path)
    _queue_of(board, "1")
    monkeypatch.setattr(board, "fresh_ticket", lambda ref: None)
    board.poll()
    q = merge_rows(snapshot(board))[0]["merge_queue"]
    assert (q["reason"], q["ci"], q["base"]) == ("unread", "unknown", "Unknown")


def test_incomplete_checks_never_start_recovery(tmp_path: Path) -> None:
    board = RerunBoard(tmp_path)
    board.factory = replace(board.factory, start_before_ci=True)
    [pr] = _queue_of(board, "1")
    board.red(pr, pr.head, "17")
    board.results[pr.head] = replace(board.results[pr.head], observation_complete=False)
    board.poll()
    assert not board.reruns and not board.jobs("fix") and not board.actions.merges


def test_update_job_progress_is_visible_without_waiting_for_a_new_poll(tmp_path: Path) -> None:
    board = Board(tmp_path)
    [pr] = _queue_of(board, "1")
    pr.conflict()
    board.poll()

    def step() -> str:
        return merge_rows(snapshot(board))[0]["merge_queue"]["label"]

    assert step() == "Base update queued · claude"
    board.claim("claude")
    assert step() == "Updating base · claude"
    board.now[0] += 180
    assert step() == "Update heartbeat stale · claude"


def test_old_or_unrecognized_observations_do_not_leak_into_snapshot(tmp_path: Path) -> None:
    board = Board(tmp_path)
    _queue_of(board, "1")
    with board.queue.connect() as db:
        db.execute("UPDATE merge_queue_observations SET ci='unsafe-ci', base='unsafe-base', reason='unsafe-text'")
    assert "unsafe-" not in json.dumps(snapshot(board))
    with board.queue.connect() as db:
        db.execute("UPDATE ticket_state SET approved_head = ?", (sha(2),))
    q = merge_rows(snapshot(board))[0]["merge_queue"]
    assert (q["reason"], q["wait_seconds"], q["ci"]) == ("poll", None, "unknown")
    with board.queue.connect() as db:
        db.execute("DROP TABLE merge_queue_observations")
    assert merge_rows(snapshot(board))[0]["merge_queue"] == q


@pytest.mark.parametrize("check", ["ci", "qa"])
def test_prepare_one_conflict_while_checks_run_without_skipping_a_gate(
    tmp_path: Path, monkeypatch, check: str,
) -> None:
    board = Board(tmp_path, hold=HoldConfig())
    first, second, third = _queue_of(board, "11", "22", "33")
    if check == "ci":
        first.ci[first.head] = "pending"
    else:
        gate = board.dispatcher.qa.gate

        def pending(ticket, *args, **kwargs):
            return Wait("approve-qa-running") if ticket.ticket_id == "11" else gate(ticket, *args, **kwargs)

        monkeypatch.setattr(board.dispatcher.qa, "gate", pending)
    second.conflict()
    third.conflict()
    board.poll()
    board.poll()
    assert [r["ticket_id"] for r in board.jobs("update-from-main")] == ["22"]
    assert board.actions.merges == []
    rows = merge_rows(snapshot(board))
    assert [r["merge_queue"]["reason"] for r in rows] == [check, "updating", "update"]
    assert rows[1]["merge_queue"]["base"] == "Conflict"
    third.push(third.head)
    board.poll()
    assert board.actions.merges == [(True, third.head)]
    assert board.state("11")["workflow_state"] == "merge-queue"


def populated(root: Path) -> dict:
    db, log = root / "orch.db", root / "orch.log"
    log.touch()
    queue = make_db(db)
    with queue.connect() as connection:
        for repo, number, state, age in (
            ("owner/a", "8", "merge-queue", 120),
            ("owner/a", "4", "updating", 120),
            ("owner/a", "9", "waiting-external", 400),
            ("owner/a", "2", "waiting-external", 70),
            ("owner/b", "3", "merge-queue", 200),
            ("owner/b", "5", "merge-queue", 90),
            ("owner/b", "6", "updating", 100),
            ("owner/b", "7", "handed-off", 150),
        ):
            add_ticket(connection, repo, number, state=state, stuck=int(number == "5"))
            connection.execute(
                "UPDATE ticket_state SET approved_at = ?, approved_head = ?, approve_comment_id = ? "
                "WHERE ticket_id = ?", (NOW - age, None if number == "2" else sha(int(number)), number, number),
            )
        connection.execute(
            "INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at) VALUES (?, ?, ?, ?, ?)",
            ("owner/b", "6", STACK_PARENT_CLOSED, "parent closed", NOW - 20),
        )
        add_feeder_item(connection, "owner/a", "8", "Searchable <img src=x> & title")
    return collect_snapshot(db, log, now=NOW)


def test_dashboard_positions_match_dispatcher_even_before_first_observation(tmp_path: Path) -> None:
    snap = populated(tmp_path)
    assert [(r["repo"], r["ticket_id"], r["merge_queue"]["position"], r["merge_queue"]["size"])
            for r in merge_rows(snap)] == [
        ("owner/a", "9", 1, 3), ("owner/a", "4", 2, 3), ("owner/a", "8", 3, 3), ("owner/b", "3", 1, 1),
    ]
    pages = render_pages(snap)
    assert 'href="tickets.html#merge-queue">Merge queue (4)' in pages["index.html"]
    assert "Searchable &lt;img src=x&gt; &amp; title" in pages["tickets.html"]
    assert "Waiting for approver" in pages["tickets.html"]
    assert sha(8) not in json.dumps(snap)


@needs_node
def test_queue_refresh_and_search_preserve_real_position(tmp_path: Path) -> None:
    snap = populated(tmp_path)
    script = render_static_assets(snap)["app.js"]
    ids = ["mc-tk-body", "mc-tk-search", "mc-tk-mq-body", "mc-tk-mq-summary", "merge-queue"]
    live = run_harness(tmp_path, POLL_HARNESS, script, snap, "tickets", ids, [])
    assert f'<div id="mc-tk-mq-body">{live["html"]["mc-tk-mq-body"]}</div>' in render_pages(snap)["tickets.html"]
    filtered = run_harness(
        tmp_path, POLL_HARNESS, script, snap, "tickets", ids,
        [["focus", ["id", "mc-tk-search"]], ["type", "searchable"], ["poll", {**snap, "generated_at_epoch": NOW + 5}]],
    )
    html = filtered["html"]["mc-tk-mq-body"]
    assert 'aria-label="Position 3 of 3"' in html and "owner/b" not in html and "<img" not in html
    empty = {**snap, "tickets": [], "generated_at_epoch": NOW + 5}
    refreshed = run_harness(tmp_path, POLL_HARNESS, script, snap, "tickets", ids, [["poll", empty]])
    assert "No approved tickets" in refreshed["html"]["mc-tk-mq-body"]
