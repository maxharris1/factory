from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatcher import CIResult, Dispatcher, ShipRequest, TrackedTicket
from lib.github_actions import GhResult
from lib.queue import SQLiteJobQueue
from tests.merge_queue_support import Board, PR, sha
from tests.test_dispatcher import (
    FakeGrokDelivery,
    READY,
    TRUSTED_LOGINS,
    VERDICT,
    comment,
    factory,
    seed_review_job,
    setup,
    ticket,
)
from tests.test_github_actions import MARK_READY, PULL, draft_pull, served
from tests.test_handoff_reconcile import ReviewFlow
from tests.test_plan_size import SizeFlow, estimated
from tests.test_ship_redrive import approve_snapshot, github_setup

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")
HEAD = "a" * 40
NEXT = "b" * 40


def samples(log: list[str]) -> list[str]:
    return [line for line in log if line.startswith("plan-calibration:")]


def sample(head: str, actual: int, finish: str = "merged") -> str:
    return (
        f"plan-calibration: repo=owner/repo ticket=42 head={head} finish={finish} "
        f"estimate=100 actual={actual} ratio={actual / 100:.4f}"
    )


def persist_estimate(queue: SQLiteJobQueue, estimate: int | None = 100) -> None:
    with queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET plan_estimate = ? WHERE repo = 'owner/repo' AND ticket_id = '42'",
            (estimate,),
        )


class CalibrationFlow(SizeFlow):
    def snapshot(self) -> TrackedTicket:
        return replace(super().snapshot(), changed_lines=150)


@pytest.mark.parametrize("policy,finish", [("merge", "merged"), ("handoff", "handed-off")])
def test_accepted_plan_samples_at_successful_ship_once(tmp_path: Path, policy: str, finish: str) -> None:
    flow = CalibrationFlow(tmp_path)
    log: list[str] = []
    flow.dispatcher.log = log.append
    flow.factory = factory(ship=policy)
    assert flow.plan("500", "ac=met", estimated(100)) == "queued-plan-build"
    assert flow.state()["plan_estimate"] == 100
    flow.finish_with("ready")
    flow.head = HEAD
    assert flow.say("ready", READY.format(head=HEAD), "claude-login") == "queued-review"
    assert samples(log) == []
    flow.finish("codex")
    assert flow.say(
        "approve",
        VERDICT.format(round=1, head=HEAD, verdict="APPROVE", risk="high"),
        "codex-login",
    ) == finish
    flow.dispatcher.process(flow.snapshot())
    assert samples(log) == [sample(HEAD, 150, finish)]
    flow.dispatcher.record_terminal("owner/repo", "42", "merged", flow.snapshot())
    flow.dispatcher.record_terminal("owner/repo", "42", "merged", flow.snapshot())
    expected = [sample(HEAD, 150, finish)]
    if policy == "handoff":
        expected.append(sample(HEAD, 150))
    assert samples(log) == expected


def test_pending_merge_replay_samples_once_when_confirmed(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    log: list[str] = []
    dispatcher.log = log.append
    seed_review_job(dispatcher, queue, HEAD)
    persist_estimate(queue)
    snapshot = replace(
        ticket(
            comment(
                "approve",
                VERDICT.format(round=1, head=HEAD, verdict="APPROVE", risk="high"),
                author="codex-login",
            ),
            head=HEAD,
            ci={HEAD: CIResult("success")},
        ),
        changed_lines=150,
    )
    dispatcher.review_actions.crash_after_merge = True
    with pytest.raises(SystemExit, match="simulated process crash"):
        dispatcher.process(snapshot)
    assert samples(log) == []
    dispatcher.review_actions.crash_after_merge = False
    restarted = Dispatcher(
        queue.path, queue, trusted_logins=TRUSTED_LOGINS,
        review_actions=dispatcher.review_actions,
        grok_delivery=FakeGrokDelivery(), log=log.append,
    )
    restarted.process(snapshot)
    restarted.process(snapshot)
    assert samples(log) == [sample(HEAD, 150)]


@pytest.mark.parametrize(
    "estimate,head,actual,verdict_head,verdict_lines,expected",
    [
        (100, HEAD, 150, HEAD, 25, 150),
        (100, HEAD, None, HEAD, 150, 150),
        (100, HEAD, None, HEAD, 0, 0),
        (100, HEAD, 0, None, None, 0),
        (100, HEAD, None, NEXT, 150, None),
        (100, HEAD, None, HEAD, None, None),
        (100, None, 150, HEAD, 150, None),
        (100, HEAD[:7], 150, HEAD, 150, None),
        (None, HEAD, 150, None, None, None),
        (0, HEAD, 150, None, None, None),
    ],
)
def test_observed_merge_uses_only_known_size_for_shipped_head(
    tmp_path: Path, estimate: int | None, head: str | None, actual: int | None,
    verdict_head: str | None, verdict_lines: int | None, expected: int | None,
) -> None:
    dispatcher, queue = setup(tmp_path)
    log: list[str] = []
    dispatcher.log = log.append
    seed_review_job(dispatcher, queue, HEAD)
    persist_estimate(queue, estimate)
    if verdict_head is not None:
        with queue.connect() as connection:
            connection.execute(
                "INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, changed_lines) "
                "VALUES ('owner/repo', '42', 'verdict', ?, ?)", (verdict_head, verdict_lines),
            )
    merged = replace(ticket(head=head), merged=True, changed_lines=actual)
    dispatcher.record_terminal("owner/repo", "42", "merged", merged)
    dispatcher.record_terminal("owner/repo", "42", "merged", merged)
    assert samples(log) == ([] if expected is None else [sample(head, expected)])


class SizedBoard(Board):
    sizes = {sha(1): 90, sha(2): 150}

    def snapshot(self, pr: PR, *, fresh: bool = False) -> TrackedTicket:
        return replace(super().snapshot(pr, fresh=fresh), changed_lines=self.sizes.get(pr.head))


@pytest.mark.parametrize("closed", [False, True])
def test_queued_approval_samples_only_the_carried_head_when_merged(tmp_path: Path, closed: bool) -> None:
    board = SizedBoard(tmp_path)
    pr = board.open("42", sha(1))
    pr.conflict()
    board.go(pr, "go")
    board.poll()
    persist_estimate(board.queue)
    board.finish("claude")
    board.ready(pr, pr.head)
    board.poll()
    board.finish("codex")
    board.approve(pr)
    board.poll()
    assert samples(board.log) == []
    if closed:
        pr.closed = True
        board.poll()
        assert board.state("42")["workflow_state"] == "abandoned"
        assert samples(board.log) == []
        return
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()
    board.poll()
    assert board.actions.merges == [(True, sha(2))]
    assert samples(board.log) == [sample(sha(2), 150)]


def test_reconciled_handoff_samples_once(tmp_path: Path) -> None:
    flow = ReviewFlow(tmp_path)
    log: list[str] = []
    flow.dispatcher.log = log.append
    flow.reviewed_then_drifted()
    flow.stale_approve()
    persist_estimate(flow.queue)
    snapshot = replace(flow.snapshot(), changed_lines=150)
    flow.dispatcher.process(snapshot)
    flow.dispatcher.process(snapshot)
    assert flow.workflow_state() == "handed-off"
    assert samples(log) == [sample(flow.head, 150, "handed-off")]

    flow.drift_to_building()
    flow.dispatcher.process(snapshot)
    assert flow.workflow_state() == "handed-off"
    assert samples(log) == [sample(flow.head, 150, "handed-off")]
    with flow.queue.connect() as connection:
        sources = connection.execute(
            "SELECT source FROM ticket_transitions "
            "WHERE repo = 'owner/repo' AND ticket_id = '42' AND to_state = 'handed-off'"
        ).fetchall()
    assert [row["source"] for row in sources] == ["handoff-reconcile", "handoff-reconcile"]


@pytest.mark.parametrize("external", [False, True], ids=["intent", "external"])
@pytest.mark.parametrize("verdict_lines", [None, 150])
def test_confirmed_ship_does_not_sample_a_snapshot_of_another_head(
    tmp_path: Path, external: bool, verdict_lines: int | None,
) -> None:
    dispatcher, queue = setup(tmp_path)
    log: list[str] = []
    dispatcher.log = log.append
    seed_review_job(dispatcher, queue, HEAD)
    persist_estimate(queue)
    if verdict_lines is not None:
        with queue.connect() as connection:
            connection.execute(
                "INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, changed_lines) "
                "VALUES ('owner/repo', '42', 'verdict', ?, ?)", (HEAD, verdict_lines),
            )
    shipping = ticket(head=HEAD)
    stale = replace(ticket(head=NEXT), changed_lines=999)
    if external:
        request = ShipRequest(
            repo=shipping.repo, ticket_id=shipping.ticket_id, head=HEAD,
            approver="tracy-site", source_comment_id="ok", approve_comment_id="approve",
        )
        dispatcher.ship.prepare_external(request)
        dispatcher.ship.finish_external(request, "completed", None)
        dispatcher.ship.settle_external_ships(stale)
        dispatcher.ship.settle_external_ships(stale)
    else:
        dispatcher.ship.prepare_intent(shipping, "approve", HEAD, "merge")
        dispatcher.ship.complete_intent(stale, "approve", "merged")
        dispatcher.ship.complete_intent(stale, "approve", "merged")
    assert samples(log) == ([] if verdict_lines is None else [sample(HEAD, verdict_lines)])
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT workflow_state, merged_head FROM ticket_state WHERE ticket_id = '42'"
        ).fetchone()
    assert tuple(row) == ("merged", HEAD)


def test_handoff_redrive_samples_only_when_successful(tmp_path: Path) -> None:
    dispatcher, queue, gh = github_setup(tmp_path)
    log: list[str] = []
    dispatcher.log = log.append
    persist_estimate(queue)
    gh.route(PULL, GhResult(1, "", "gh: Server Error (HTTP 502)"), draft_pull())
    gh.route(MARK_READY, served("graphql-mark-ready.json"))
    snapshot = replace(approve_snapshot(), changed_lines=150)

    dispatcher.process(snapshot)
    assert samples(log) == []

    dispatcher.process(snapshot)
    dispatcher.process(snapshot)
    assert samples(log) == [sample(snapshot.current_head, 150, "handed-off")]
    assert gh.count(MARK_READY) == 1


@pytest.mark.parametrize("observed_head", [HEAD, NEXT], ids=["same-head", "edited-head"])
def test_verdict_size_backfill_cannot_attach_a_new_head_size_to_an_old_head(
    tmp_path: Path, observed_head: str,
) -> None:
    dispatcher, queue = setup(tmp_path)
    log: list[str] = []
    dispatcher.log = log.append
    seed_review_job(dispatcher, queue, HEAD)
    persist_estimate(queue)
    verdict = comment(
        "approve", VERDICT.format(round=1, head=HEAD, verdict="APPROVE", risk="high"),
        author="codex-login",
    )
    dispatcher.process(replace(ticket(verdict, head=NEXT), changed_lines=50))
    if observed_head != HEAD:
        verdict = replace(verdict, body=verdict.body.replace(HEAD, NEXT), edited_at=2)
    dispatcher.process(replace(ticket(verdict, head=observed_head), changed_lines=150))

    dispatcher.record_terminal("owner/repo", "42", "merged", ticket(head=HEAD))
    assert samples(log) == ([sample(HEAD, 150)] if observed_head == HEAD else [])
