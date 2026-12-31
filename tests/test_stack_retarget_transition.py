
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.types import CIResult, ParentClosed, ParentMerged, ParentOpen, StackParent
from lib.intake_live import StackHeadsUnknown
from lib.update_check import StackUnbounded
from tests.merge_queue_support import sha
from tests.test_dispatcher import (
    READY,
    FakeGrokDelivery,
    FakeReviewActions,
    FakeSource,
    RaisingGrokDelivery,
    comment,
)
from tests.test_ticket_base_branch import (
    CHILD_PR,
    FEATURE,
    PARENT_PR,
    STACK_REPO,
    child_row,
    fed_child,
    polled_child,
    stack_attention,
)
from tests.test_feeder_gates import OPEN_PULL, ref
from tests.test_feeder_retire import NOT_PLANNED
from tests.test_feeder_stack_parent import PARENT
from tests.test_feeder_target import targeted

ONTO = sha(9)
LANDED = ParentMerged(into="main", head=sha(4), heads=(sha(4), sha(2)))


class Actions(FakeReviewActions):
    def __init__(self, github, *, crash_after_patch: bool = False) -> None:
        super().__init__()
        self.github = github
        self.crash_after_patch = crash_after_patch
        self.bases: list[str] = []

    def set_pull_base(self, ticket, base: str) -> None:
        self.bases.append(base)
        self.github.pulls[(ticket.repo, int(ticket.pr_number))]["base"] = base
        if self.crash_after_patch:
            self.crash_after_patch = False
            raise RuntimeError("poller died after the base edit")


class Bounds:
    def __init__(self, result: str | Exception = ONTO) -> None:
        self.result = result
        self.by_head: dict[str, str | Exception] = {}
        self.calls: list[tuple] = []

    def __call__(self, repo: str, old_head: str, parent_heads: tuple[str, ...]) -> str:
        self.calls.append((repo, old_head, tuple(parent_heads)))
        result = self.by_head.get(old_head, self.result)
        if isinstance(result, Exception):
            raise result
        return result


def wired(tmp_path: Path, *, text: str | None = None, state: str = "handed-off", **actions):
    feeder, queue, github, dispatcher = fed_child(tmp_path, text=text)
    github.landings[(STACK_REPO, PARENT_PR)] = ParentOpen()
    dispatcher.review_actions = Actions(github, **actions)
    dispatcher.stack_bounds = Bounds()
    dispatcher.process(polled_child(tmp_path, github))
    if state != "building":
        build = queue.claim("claude")
        queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
        with queue.connect() as connection:
            connection.execute(
                "UPDATE ticket_state SET workflow_state = ?, review_round = 1", (state,)
            )
    return queue, github, dispatcher


def land(github, facts: ParentMerged = LANDED) -> None:
    github.landings[(STACK_REPO, PARENT_PR)] = facts
    github.pulls[(STACK_REPO, PARENT_PR)].update(merged=True, state="closed", base=facts.into)


def rebases(queue) -> list[dict]:
    with queue.connect() as connection:
        details = [
            json.loads(row[0])
            for row in connection.execute("SELECT detail FROM jobs WHERE action = 'fix'")
        ]
    return [detail for detail in details if detail.get("kind") == "rebase"]


def landing_reads(github) -> int:
    return sum(call == f"landing:{STACK_REPO}:{PARENT_PR}" for call in github.calls)


def workflow_state(tmp_path: Path) -> str:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        return connection.execute("SELECT workflow_state FROM ticket_state").fetchone()[0]


def test_a_merged_parent_retargets_the_child_and_queues_one_onto_rebase(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)

    dispatcher.process(polled_child(tmp_path, github))

    assert dispatcher.review_actions.bases == ["main"]
    assert dispatcher.stack_bounds.calls == [(STACK_REPO, sha(3), (sha(2), sha(4)))]
    assert child_row(tmp_path)["base_branch"] == "main"
    (rebase,) = rebases(queue)
    assert rebase["rebase"]["onto_from"] == ONTO
    assert rebase["base_branch"] == "main"
    assert workflow_state(tmp_path) == "fixing"
    assert dispatcher.review_actions.states[-1] == "fixing"
    assert stack_attention(tmp_path) == {}

    reads = landing_reads(github)
    dispatcher.process(polled_child(tmp_path, github))

    assert len(rebases(queue)) == 1
    assert dispatcher.review_actions.bases == ["main"]
    assert landing_reads(github) == reads, "a retargeted child reads its parent no more"


def test_a_crash_after_the_base_edit_queues_one_rebase_on_the_next_poll(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path, crash_after_patch=True)
    land(github)

    dispatcher.process(polled_child(tmp_path, github))

    assert github.pulls[(STACK_REPO, CHILD_PR)]["base"] == "main"
    assert child_row(tmp_path)["base_branch"] == PARENT
    assert rebases(queue) == []

    dispatcher.process(polled_child(tmp_path, github))
    dispatcher.process(polled_child(tmp_path, github))

    assert dispatcher.review_actions.bases == ["main"]
    assert child_row(tmp_path)["base_branch"] == "main"
    assert [rebase["rebase"]["onto_from"] for rebase in rebases(queue)] == [ONTO]


def test_a_base_github_moved_itself_gets_the_same_onto_rebase_and_no_edit(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)
    github.pulls[(STACK_REPO, CHILD_PR)]["base"] = "main"

    dispatcher.process(polled_child(tmp_path, github))

    assert dispatcher.review_actions.bases == []
    assert child_row(tmp_path)["base_branch"] == "main"
    assert [rebase["rebase"]["onto_from"] for rebase in rebases(queue)] == [ONTO]
    assert stack_attention(tmp_path) == {}


def test_a_feature_branch_target_with_no_stack_parent_is_never_retargeted(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path, text=targeted(f"Target branch: {FEATURE}"))
    row = child_row(tmp_path)
    assert (row["base_branch"], row["stack_parent_pr"]) == (FEATURE, None)
    github.pulls[(STACK_REPO, PARENT_PR)]["head"] = FEATURE
    land(github)

    dispatcher.process(polled_child(tmp_path, github))
    dispatcher.process(polled_child(tmp_path, github))

    assert landing_reads(github) == 0
    assert dispatcher.stack_bounds.calls == []
    assert dispatcher.review_actions.bases == []
    assert child_row(tmp_path)["base_branch"] == FEATURE
    assert rebases(queue) == []


def test_an_open_parent_leaves_the_child_where_it_is(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)

    dispatcher.process(polled_child(tmp_path, github))

    assert dispatcher.review_actions.bases == []
    assert child_row(tmp_path)["base_branch"] == PARENT
    assert rebases(queue) == []


def unproven(tmp_path: Path, queue, github, dispatcher) -> None:
    for _ in range(2):
        dispatcher.process(polled_child(tmp_path, github))

    assert set(stack_attention(tmp_path)) == {"stack-retarget-failed"}
    assert dispatcher.review_actions.bases == []
    assert child_row(tmp_path)["base_branch"] == PARENT
    assert rebases(queue) == []
    assert workflow_state(tmp_path) == "handed-off"


def test_a_child_whose_bounds_cannot_be_proven_raises_attention_and_queues_nothing(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)
    dispatcher.stack_bounds.result = StackUnbounded("merge abc is not git's own clean merge")

    unproven(tmp_path, queue, github, dispatcher)

    assert "clean merge" in stack_attention(tmp_path)["stack-retarget-failed"]


def test_a_parent_whose_heads_cannot_be_read_in_full_raises_attention_and_queues_nothing(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)

    def truncated(repo: str, number: int):
        github.calls.append(f"landing:{repo}:{number}")
        raise StackHeadsUnknown(f"PR #{number} has 3 force pushes; read 2")

    github.pull_landing = truncated

    unproven(tmp_path, queue, github, dispatcher)


def test_a_proven_retarget_clears_an_earlier_failure(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)
    dispatcher.stack_bounds.result = StackUnbounded("no merge base bounds the range")
    dispatcher.process(polled_child(tmp_path, github))
    assert set(stack_attention(tmp_path)) == {"stack-retarget-failed"}

    dispatcher.stack_bounds.result = ONTO
    dispatcher.process(polled_child(tmp_path, github))

    assert stack_attention(tmp_path) == {}
    assert len(rebases(queue)) == 1


def test_a_busy_child_takes_the_new_base_now_and_its_rebase_once_it_is_free(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="building")
    land(github)

    dispatcher.process(polled_child(tmp_path, github))

    assert child_row(tmp_path)["base_branch"] == "main"
    assert rebases(queue) == []
    (build,) = queue.outstanding()
    assert json.loads(build.request.detail)["base_branch"] == "main"

    running = queue.claim("claude")
    queue.finish(running.id, owner="claude", handoff_comment_id="ready-1")
    with queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'handed-off', review_round = 1"
        )
    dispatcher.process(polled_child(tmp_path, github))
    dispatcher.process(polled_child(tmp_path, github))

    assert [rebase["rebase"]["onto_from"] for rebase in rebases(queue)] == [ONTO]
    assert dispatcher.review_actions.bases == ["main"]


def test_a_ready_posted_before_the_retarget_rebase_is_superseded_by_it(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)
    dispatcher.process(polled_child(tmp_path, github))
    (job,) = queue.outstanding()
    child = polled_child(tmp_path, github)
    before = comment("ready-2", READY.format(head=sha(3)), author="claude-bot",
                     created_at=job.created_at - 1)
    after = comment("ready-3", READY.format(head=sha(8)), author="claude-bot",
                    created_at=job.created_at + 1)

    assert dispatcher._superseded_by_rebase(child, before)
    assert not dispatcher._superseded_by_rebase(child, after)


def test_the_rebase_job_no_longer_names_the_parent_as_its_stack(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)
    child = polled_child(tmp_path, github)

    dispatcher.process(replace(child, stack=StackParent(PARENT_PR, PARENT, sha(2))))

    (rebase,) = rebases(queue)
    assert rebase.get("stack") is None


def test_a_closed_child_is_not_retargeted(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)

    dispatcher.process(replace(polled_child(tmp_path, github), closed=True))

    assert dispatcher.review_actions.bases == []
    assert child_row(tmp_path)["base_branch"] == PARENT
    assert rebases(queue) == []


def ready_on(tmp_path: Path, github, head: str = sha(3)):
    child = polled_child(tmp_path, github)
    ready = comment("ready-9", READY.format(head=head), author="maxharris1", created_at=10**12)
    return replace(
        child,
        current_head=head,
        comments=(*child.comments, ready),
        ci={head: CIResult("success")},
    )


def truncated_landing(github):
    def truncated(repo: str, number: int):
        raise StackHeadsUnknown(f"PR #{number} has 3 force pushes; read 2")

    return truncated


@pytest.mark.parametrize("failure", ["unbounded", "heads-unknown"])
def test_a_failed_proof_stops_the_poll_from_dispatching_a_ready(
    tmp_path: Path, failure: str
) -> None:
    queue, github, dispatcher = wired(tmp_path)
    land(github)
    if failure == "unbounded":
        dispatcher.stack_bounds.result = StackUnbounded("cannot prove bound")
    else:
        github.pull_landing = truncated_landing(github)

    dispatcher.process(ready_on(tmp_path, github))

    assert set(stack_attention(tmp_path)) == {"stack-retarget-failed"}
    assert queue.outstanding() == ()


def busy_retarget(tmp_path: Path):
    queue, github, dispatcher = wired(tmp_path, state="building")
    land(github)
    dispatcher.process(polled_child(tmp_path, github))
    assert child_row(tmp_path)["base_branch"] == "main"
    running = queue.claim("claude")
    queue.finish(running.id, owner="claude", handoff_comment_id="ready-1")
    with queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'handed-off', review_round = 1"
        )
    return queue, github, dispatcher


def test_a_head_that_moved_after_the_proof_is_proven_again_before_its_rebase(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = busy_retarget(tmp_path)
    dispatcher.stack_bounds.by_head[sha(8)] = StackUnbounded("merge is not git's own clean merge")

    for _ in range(2):
        dispatcher.process(ready_on(tmp_path, github, sha(8)))

    assert (STACK_REPO, sha(8), (sha(2), sha(4))) in dispatcher.stack_bounds.calls
    assert "clean merge" in stack_attention(tmp_path)["stack-retarget-failed"]
    assert rebases(queue) == []
    assert queue.outstanding() == ()

    dispatcher.stack_bounds.by_head[sha(8)] = sha(7)
    dispatcher.process(replace(polled_child(tmp_path, github), current_head=sha(8)))

    (rebase,) = rebases(queue)
    assert (rebase["rebase"]["onto_from"], rebase["rebase"]["from_head"]) == (sha(7), sha(8))
    assert "stack-retarget-failed" not in stack_attention(tmp_path)


def test_a_pending_rebase_waits_while_the_live_base_is_another_branch(tmp_path: Path) -> None:
    queue, github, dispatcher = busy_retarget(tmp_path)
    github.pulls[(STACK_REPO, CHILD_PR)]["base"] = "release"

    dispatcher.process(polled_child(tmp_path, github))

    assert rebases(queue) == []
    assert queue.outstanding() == ()
    assert "base-mismatch" in stack_attention(tmp_path)

    github.pulls[(STACK_REPO, CHILD_PR)]["base"] = "main"
    dispatcher.process(polled_child(tmp_path, github))

    assert [rebase["rebase"]["onto_from"] for rebase in rebases(queue)] == [ONTO]


def jobs_for(queue) -> list[tuple[str, str]]:
    with queue.connect() as connection:
        return [tuple(row) for row in connection.execute("SELECT recipient, action FROM jobs")]


def test_a_parent_closed_unmerged_raises_attention_wakes_once_and_queues_no_job(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path)
    before = jobs_for(queue)
    github.landings[(STACK_REPO, PARENT_PR)] = ParentClosed(PARENT_PR)
    github.pulls[(STACK_REPO, PARENT_PR)].update(merged=False, state="closed")

    for _ in range(3):
        dispatcher.process(ready_on(tmp_path, github))

    assert set(stack_attention(tmp_path)) == {"stack-parent-closed"}
    assert f"#{PARENT_PR}" in stack_attention(tmp_path)["stack-parent-closed"]
    assert jobs_for(queue) == [*before, ("grok", "stack-parent-closed")]
    assert dispatcher.review_actions.bases == []
    assert child_row(tmp_path)["base_branch"] == PARENT
    assert workflow_state(tmp_path) == "handed-off"


def close_parent(github) -> None:
    github.landings[(STACK_REPO, PARENT_PR)] = ParentClosed(PARENT_PR)
    github.pulls[(STACK_REPO, PARENT_PR)].update(merged=False, state="closed")


def poll_child(tmp_path: Path, github, dispatcher, **fields) -> None:
    child = replace(polled_child(tmp_path, github), **fields)
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute(
            "INSERT OR IGNORE INTO tracked_tickets VALUES (?, ?, 'github', 0)",
            (child.repo, child.ticket_id),
        )
    source = FakeSource(child)
    source.fresh_ticket = lambda ref: child
    dispatcher.poll_once(source)


def harness_jobs(queue) -> list[tuple[str, str, int]]:
    with queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT recipient, action, attempt FROM jobs WHERE recipient != 'grok'"
            )
        ]


def test_a_closed_parent_holds_the_failed_build_retry_through_a_full_poll(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="building")
    build = queue.claim("claude")
    queue.finish(build.id, owner="claude", handoff_comment_id=None)
    before = harness_jobs(queue)
    close_parent(github)

    for _ in range(2):
        poll_child(tmp_path, github, dispatcher)

    assert harness_jobs(queue) == before
    assert not queue.outstanding()
    assert set(stack_attention(tmp_path)) == {"stack-parent-closed"}
    assert [action for _, action in jobs_for(queue) if _ == "grok"] == ["stack-parent-closed"]


def test_a_closed_parent_holds_an_approved_child_out_of_the_merge_queue(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="merge-queue")
    with queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET approved_head = ?, approved_at = ?",
            (sha(3), queue.now()),
        )
    before = harness_jobs(queue)
    close_parent(github)

    merge_line = replace(polled_child(tmp_path, github).factory, finish_line="merge")
    poll_child(
        tmp_path, github, dispatcher, factory=merge_line, mergeable=False, mergeable_state="dirty"
    )

    assert harness_jobs(queue) == before
    assert workflow_state(tmp_path) == "merge-queue"
    assert set(stack_attention(tmp_path)) == {"stack-parent-closed"}


@pytest.mark.parametrize("held_first", [False, True], ids=["same-poll", "already-held"])
def test_a_child_held_for_its_closed_parent_is_abandoned_when_its_own_issue_closes(
    tmp_path: Path, held_first: bool
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="building")
    close_parent(github)
    github.statuses = {ref(CHILD_PR): OPEN_PULL}
    if held_first:
        poll_child(tmp_path, github, dispatcher)
        assert set(stack_attention(tmp_path)) == {"stack-parent-closed"}
        assert workflow_state(tmp_path) == "building"
    github.issues[STACK_REPO] = []
    github.filed[(STACK_REPO, 7)] = {"body": "", "state": "closed", "reason": "not_planned", "labels": ()}
    github.statuses[ref(7)] = NOT_PLANNED

    for _ in range(4):
        poll_child(tmp_path, github, dispatcher)

    assert workflow_state(tmp_path) == "abandoned"
    assert child_row(tmp_path)["released"] == 1
    with queue.connect() as connection:
        assert [row["state"] for row in connection.execute(
            "SELECT state FROM jobs WHERE recipient != 'grok'"
        )] == ["cancelled"]
    assert [job.request.action for job in dispatcher.grok_delivery.jobs] == (
        ["stack-parent-closed"] * held_first + ["blocked"]
    )
    assert "stack-parent-closed" not in stack_attention(tmp_path)
    assert dispatcher.review_actions.merges == []


def test_a_reopened_parent_releases_the_hold(tmp_path: Path) -> None:
    queue, github, dispatcher = wired(tmp_path)
    close_parent(github)
    dispatcher.process(ready_on(tmp_path, github))
    assert set(stack_attention(tmp_path)) == {"stack-parent-closed"}

    github.landings[(STACK_REPO, PARENT_PR)] = ParentOpen()
    github.pulls[(STACK_REPO, PARENT_PR)].update(state="open")
    dispatcher.process(polled_child(tmp_path, github))

    assert stack_attention(tmp_path) == {}


def test_a_held_child_still_wakes_the_project_bot_after_a_delivery_outage(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path)
    now = [queue.now()]
    queue.clock = lambda: now[0]
    before = harness_jobs(queue)
    close_parent(github)
    dispatcher.grok_delivery = RaisingGrokDelivery(RuntimeError("delivery outage"))
    dispatcher.process(polled_child(tmp_path, github))
    wake = queue.outstanding()[0]
    dispatcher.reconcile_jobs()
    now[0] += wake.request.timeout_seconds
    dispatcher.reconcile_jobs()

    dispatcher.grok_delivery = FakeGrokDelivery()
    for _ in range(3):
        now[0] += 1
        dispatcher.process(polled_child(tmp_path, github))
        dispatcher.reconcile_jobs()

    assert [job.request.action for job in dispatcher.grok_delivery.jobs] == [
        "stack-parent-closed"
    ]
    assert harness_jobs(queue) == before
    assert set(stack_attention(tmp_path)) == {"stack-parent-closed"}


def stored_proof(tmp_path: Path) -> dict | None:
    stored = child_row(tmp_path)["pending_retarget"]
    return None if stored is None else json.loads(stored)


def test_the_retarget_records_the_parents_head_at_merge_on_its_proof_and_rebase(
    tmp_path: Path,
) -> None:
    queue, github, dispatcher = wired(tmp_path, state="building")
    land(github)

    dispatcher.process(polled_child(tmp_path, github))

    assert stored_proof(tmp_path)["parent_head"] == sha(4)
    with queue.connect() as connection:
        proof = dispatcher.feeder.pending_retarget(connection, polled_child(tmp_path, github))
    assert proof.parent_head == sha(4)

    running = queue.claim("claude")
    queue.finish(running.id, owner="claude", handoff_comment_id="ready-1")
    with queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET workflow_state = 'handed-off', review_round = 1")
    dispatcher.process(polled_child(tmp_path, github))

    (rebase,) = rebases(queue)
    assert (rebase["rebase"]["onto_from"], rebase["rebase"]["parent_head"]) == (ONTO, sha(4))
    assert stored_proof(tmp_path) is None


def test_a_head_proven_again_keeps_the_parents_head_at_merge(tmp_path: Path) -> None:
    queue, github, dispatcher = busy_retarget(tmp_path)
    dispatcher.stack_bounds.by_head[sha(8)] = sha(7)

    dispatcher.process(replace(polled_child(tmp_path, github), current_head=sha(8)))

    (rebase,) = rebases(queue)
    assert (rebase["rebase"]["from_head"], rebase["rebase"]["parent_head"]) == (sha(8), sha(4))


def test_a_proof_stored_without_the_parents_head_reads_none(tmp_path: Path) -> None:
    queue, github, dispatcher = busy_retarget(tmp_path)
    legacy = {key: value for key, value in stored_proof(tmp_path).items() if key != "parent_head"}
    with queue.connect() as connection:
        connection.execute("UPDATE feeder_items SET pending_retarget = ?", (json.dumps(legacy),))
        proof = dispatcher.feeder.pending_retarget(connection, polled_child(tmp_path, github))

    assert proof.parent_head is None

    dispatcher.process(polled_child(tmp_path, github))

    (rebase,) = rebases(queue)
    assert rebase["rebase"]["onto_from"] == ONTO
    assert "parent_head" not in rebase["rebase"]
