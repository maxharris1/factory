import sqlite3
from dataclasses import replace

import pytest

from lib import verify_upkeep
from lib.dispatcher import CIResult
from lib.orch_yml import Project
from tests.merge_queue_support import sha
from tests.qa_support import qa_config, qa_report, scenarios
from tests.test_dispatcher import READY, comment, seed_builder_job, setup as setup_dispatcher, ticket, track
from tests.test_hold_merge_queue import relabel
from tests.test_qa_gate_merge_queue import QA_FAILURE
from tests.test_ready_after_approve import approved_on_red_ci, held_at_the_gate


HEAD = "a" * 40
BASE = "b" * 40


def test_fresh_ready_event_survives_interruption_after_review_enqueue(tmp_path, monkeypatch):
    dispatcher, queue = setup_dispatcher(tmp_path)
    track(queue)
    dispatcher.wake_routes["owner/repo"] = Project("owner/repo", factory_ref="main")
    ready = comment("1", READY.format(head=HEAD[:12]), author="claude-login")
    cached = replace(ticket(ready, head="c" * 40), pr_number="71", ready_starts_review=True)
    fresh = replace(cached, current_head=HEAD, pr_base_sha=BASE, ci={HEAD: CIResult("success")})
    dispatcher._fresh_reader = lambda ref: fresh

    def crash(*args, **kwargs):
        raise SystemExit("power loss")

    monkeypatch.setattr(dispatcher.qa, "enqueue", crash)
    with pytest.raises(SystemExit, match="power loss"):
        dispatcher.process(cached)
    review, = queue.outstanding()
    assert review.request.head == HEAD
    event, = verify_upkeep.pending_events(queue)
    assert (event.pr_number, event.head, event.base_sha, event.merged) == (71, HEAD, BASE, False)


def test_ci_replay_captures_previously_handled_ready(tmp_path):
    dispatcher, queue = setup_dispatcher(tmp_path)
    seed_builder_job(queue)
    ready = comment("ready-seed", READY.format(head=HEAD), author="claude-login")
    red = replace(
        ticket(ready, head=HEAD, ci={HEAD: CIResult("failure", "lint failed")}),
        pr_number="42", pr_base_sha=BASE, changed_files_count=7,
    )
    dispatcher.process(red)
    fix = queue.claim("claude")
    assert fix is not None and fix.request.action == "fix"
    queue.finish(fix.id, owner="claude", handoff_comment_id="rerun-finished")
    assert not verify_upkeep.pending_events(queue)

    dispatcher.wake_routes["owner/repo"] = Project("owner/repo", factory_ref="main")
    dispatcher.process(replace(red, ci={HEAD: CIResult("success")}))
    event, = verify_upkeep.pending_events(queue)
    assert (event.head, event.base_sha, event.changed_files_count) == (HEAD, BASE, 7)
    assert not event.merged


def test_ready_covered_by_previous_approval_captures_the_new_head_before_merge(tmp_path):
    board, pr = approved_on_red_ci(tmp_path)
    board.dispatcher.wake_routes[pr.repo] = Project(pr.repo, factory_ref="main")
    board.actions.patch_ids.update({pr.head: BASE, sha(2): BASE})
    pr.push(sha(2), ci="success")
    ready = board.ready(pr, pr.head)
    board.dispatcher.process(replace(board.snapshot(pr), pr_base_sha=BASE))

    assert board.outcome(ready) == "approval-covers:merge-queue"
    event, = verify_upkeep.pending_events(board.queue)
    assert (event.head, event.base_sha, event.merged) == (sha(2), BASE, False)


def assert_ready_event(board, pr):
    event, = verify_upkeep.pending_events(board.queue)
    assert (event.head, event.base_sha, event.merged) == (pr.head, BASE, False)


def test_covered_ready_that_queues_a_qa_fix_captures_its_head(tmp_path):
    board, pr = approved_on_red_ci(tmp_path)
    board.factory = replace(board.factory, qa=qa_config(gate="block"))
    board.actions.patch_ids.update({pr.head: BASE, sha(2): BASE})
    pr.push(sha(2))
    ready = board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.dispatcher.wake_routes[pr.repo] = Project(pr.repo, factory_ref="main")
    board.dispatcher.process(replace(board.snapshot(pr), pr_base_sha=BASE))
    assert board.outcome(ready) is None
    assert not verify_upkeep.pending_events(board.queue)
    board.post(pr, "qa-failed", qa_report(pr.head, "FAIL", body=QA_FAILURE), "grok-login")
    board.finish("qa")
    snapshot = replace(board.snapshot(pr), pr_base_sha=BASE)
    board.dispatcher.process(snapshot)
    with board.queue.connect() as db:
        db.execute("""CREATE TRIGGER fail_upkeep BEFORE INSERT ON verify_upkeep_events
                      BEGIN SELECT RAISE(ABORT, 'upkeep write failed'); END""")
    with pytest.raises(sqlite3.Error, match="upkeep write failed"):
        board.dispatcher.process(snapshot)
    assert board.outcome(ready) is None
    with board.queue.connect() as db:
        db.execute("DROP TRIGGER fail_upkeep")
    board.dispatcher.process(snapshot)

    assert board.outcome(ready) == "approval-covers:queued-review-fix"
    assert_ready_event(board, pr)


def test_covered_ready_that_queues_a_held_base_update_captures_its_head(tmp_path):
    board, pr = approved_on_red_ci(tmp_path, hold=True)
    board.actions.patch_ids.update({pr.head: BASE, sha(2): BASE})
    pr.labels = ("factory:hold",)
    pr.label_events = (relabel(board, "e1"),)
    pr.push(sha(2), state="dirty")
    ready = board.ready(pr, pr.head)
    board.dispatcher.wake_routes[pr.repo] = Project(pr.repo, factory_ref="main")
    board.dispatcher.process(replace(board.snapshot(pr), pr_base_sha=BASE))

    assert board.outcome(ready) == "approval-covers:held-base-update"
    assert_ready_event(board, pr)


def test_ready_that_marks_a_third_red_head_stuck_captures_its_head(tmp_path):
    board, pr = approved_on_red_ci(tmp_path)
    board.actions.patch_ids.update({sha(n): BASE for n in (1, 2, 3)})
    pr.push(sha(2), ci="failure")
    board.ready(pr, pr.head)
    board.poll()
    board.finish("claude")
    pr.push(sha(3), ci="failure")
    ready = board.ready(pr, pr.head)
    board.dispatcher.wake_routes[pr.repo] = Project(pr.repo, factory_ref="main")
    snapshot = replace(board.snapshot(pr), pr_base_sha=BASE)
    with board.queue.connect() as db:
        db.execute("""CREATE TRIGGER fail_stuck BEFORE UPDATE OF stuck ON ticket_state WHEN NEW.stuck = 1
                      BEGIN SELECT RAISE(ABORT, 'stuck write failed'); END""")
    with pytest.raises(sqlite3.Error, match="stuck write failed"):
        board.dispatcher.process(snapshot)
    assert not verify_upkeep.pending_events(board.queue)
    assert board.outcome(ready) is None
    with board.queue.connect() as db:
        db.execute("DROP TRIGGER fail_stuck")
    board.dispatcher.process(snapshot)

    assert board.outcome(ready) == "stuck-ci-red-3"
    assert_ready_event(board, pr)


def test_moved_held_pr_does_not_capture_the_unreported_new_head(tmp_path):
    board, pr, ready = held_at_the_gate(tmp_path)
    pr.push(sha(2), state="dirty")
    board.dispatcher.wake_routes[pr.repo] = Project(pr.repo, factory_ref="main")
    board.dispatcher.process(replace(board.snapshot(pr), pr_base_sha=BASE))

    assert board.outcome(ready) == "approval-covers:held-base-update"
    assert not verify_upkeep.pending_events(board.queue)
