"""#193: T6 reconciles every result kind before a retry, and never retries in waiting-max.

Every test drives the real Dispatcher through poll_once on a fake clock and
a fake source. Nothing reaches GitHub or the live orch.db.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import orchestrate, wait_brief
from lib.device_pool import DevicePool
from lib.dispatch.types import RetryableStateError
from lib.dispatcher import CIResult, Dispatcher, PollCycleFailed, TicketRef, TrackedTicket
from lib.handoff import parse_comment
from lib.job_state import record_job_event
from lib.machines_yml import Device, MachinesConfig
from lib.queue import JobRequest, SQLiteJobQueue
from tests.test_dispatcher import (
    ANSWERS,
    GO,
    PLAN,
    QUESTIONS,
    READY,
    FakeGrokDelivery,
    FakeReviewActions,
    FakeSource,
    comment,
    setup,
    ticket,
)
from tests.test_live_poll_no_webhook import Clock, Linear, issue, source_for
from tests.test_live_poll_webhook import FakeDirty, webhook_config
from tests.test_ship_hold import OK, hold_factory

HEAD = "a193" + "0" * 36
NEW_HEAD = "a193" + "1" * 36
AUTHORS = {"grok": "grok-login", "claude": "claude-login", "codex": "codex-login"}
MAX_QUESTIONS = (
    "<!-- orch:v1 kind=questions from=grok-bot role=orchestrator state=waiting-max -->\n"
    "Questions.\n"
)


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


class Source(FakeSource):
    """A FakeSource whose ticket read takes a second, or fails."""

    def __init__(self, snapshot: TrackedTicket, now: list[float], *, read_fails: bool = False):
        super().__init__(snapshot, github=(snapshot,))
        self.now = now
        self.read_fails = read_fails

    def tracked_tickets(self, refs: tuple[TicketRef, ...]) -> tuple[TrackedTicket, ...]:
        self.now[0] += 1
        if self.read_fails:
            raise RuntimeError("gh down")
        return super().tracked_tickets(refs)


class Board:
    def __init__(
        self,
        tmp_path: Path,
        *,
        factory=None,
        files: tuple[str, ...] | None = None,
        labels: tuple[str, ...] | None = (),
        label_events: tuple = (),
    ):
        self.now = [100.0]
        self.dispatcher, self.queue = setup(tmp_path, self.now)
        box = Device(name="box", slot_max=2, harnesses={"claude": "claude-bot"}, local=True)
        DevicePool(self.queue, MachinesConfig(devices=(box,)))
        self.comments: list = []
        self.factory = factory
        self.files = files
        self.labels = labels
        self.label_events = label_events

    def post(self, comment_id: str, body: str, bot: str = "claude") -> None:
        self.now[0] += 1
        self.comments.append(
            comment(comment_id, body, author=AUTHORS[bot], created_at=self.now[0])
        )

    def snapshot(
        self,
        comments: list | None = None,
        *,
        factory=None,
        files: tuple[str, ...] | None = None,
    ) -> TrackedTicket:
        base = ticket(
            *(self.comments if comments is None else comments),
            head=HEAD,
            ci={HEAD: CIResult("pending")},
            factory_config=self.factory if factory is None else factory,
        )
        changed = self.files if files is None else files
        if base.factory.hold_applies:
            return replace(
                base,
                changed_files=changed,
                labels=self.labels,
                label_events=self.label_events,
            )
        return base

    def poll(self, *, at: float | None = None, comments: list | None = None, read_fails: bool = False) -> None:
        if at is not None:
            self.now[0] = at
        self.dispatcher.poll_once(Source(self.snapshot(comments), self.now, read_fails=read_fails))

    def start(self, state: str) -> str:
        self.post("go-1", GO.format(state=state), bot="grok")
        self.poll()
        job = self.queue.claim("claude")
        assert job is not None
        self.timeout = job.request.timeout_seconds
        return job.id

    def fail(self, job_id: str) -> None:
        self.queue.finish(job_id, owner="claude", handoff_comment_id=None)

    def rows(self, action: str) -> list[tuple[str, int]]:
        with self.queue.connect() as connection:
            return [
                (str(row["state"]), int(row["attempt"]))
                for row in connection.execute(
                    "SELECT state, attempt FROM jobs WHERE action = ? ORDER BY created_at, rowid",
                    (action,),
                )
            ]

    def events(self, job_id: str) -> list[str]:
        with self.queue.connect() as connection:
            return [
                str(row["event"])
                for row in connection.execute(
                    "SELECT event FROM job_events WHERE job_id = ? ORDER BY id", (job_id,)
                )
            ]

    def workflow_state(self) -> str | None:
        with self.queue.connect() as connection:
            row = connection.execute("SELECT workflow_state FROM ticket_state").fetchone()
        return None if row is None else row["workflow_state"]

    def ticket_row(self) -> sqlite3.Row:
        with self.queue.connect() as connection:
            return connection.execute("SELECT * FROM ticket_state").fetchone()

    def link_drop(self, job_id: str) -> None:
        with self.queue.connect() as connection:
            record_job_event(connection, job_id, "run-died", "lost contact with pc", self.now[0])
            record_job_event(connection, job_id, "link-drop", "pc: no certain answer", self.now[0])
            connection.commit()

    def wait_on_max(self) -> None:
        self.post("max-q", MAX_QUESTIONS, bot="grok")
        self.poll()
        assert self.workflow_state() == "waiting-max"

    def unhandled(self) -> list[str]:
        return [job.id for job in self.queue.unhandled_failures()]


# --- AC1: a posted plan followed by a crash makes no duplicate job -----------------------


def test_a_plan_posted_then_a_crash_is_done_from_plan_with_no_second_plan_job(tmp_path: Path) -> None:
    board = Board(tmp_path)
    plan_job = board.start("planning")
    board.post("plan-1", PLAN.format(round=1, ac="met"))
    board.fail(plan_job)
    board.poll()
    assert board.rows("plan") == [("done", 1)], "one plan job, done with its posted plan"
    assert "done-from-plan" in board.events(plan_job)
    assert board.unhandled() == []


def test_a_plan_posted_after_the_read_of_the_pass_that_fails_the_job_waits_a_poll(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    plan_job = board.start("planning")
    before_plan = list(board.comments)
    board.post("plan-1", PLAN.format(round=1, ac="met"))
    board.poll(at=board.now[0] + board.timeout, comments=before_plan)
    assert board.rows("plan") == [("failed", 1)], "timed out after the read, not retried"
    assert board.events(plan_job).count("reconcile-deferred") == 1
    board.poll()
    assert board.rows("plan") == [("done", 1)], "the next read shows the plan: done, still one job"
    assert "done-from-plan" in board.events(plan_job)


def test_a_failed_ticket_read_retries_nothing(tmp_path: Path) -> None:
    board = Board(tmp_path)
    plan_job = board.start("planning")
    board.post("plan-1", PLAN.format(round=1, ac="met"))
    board.fail(plan_job)
    with pytest.raises(PollCycleFailed, match="tracked: RuntimeError"):
        board.poll(read_fails=True)
    assert board.rows("plan") == [("failed", 1)]
    assert "reconcile-deferred" in board.events(plan_job)
    board.poll()
    assert board.rows("plan") == [("done", 1)]


def test_a_build_that_posted_questions_then_crashed_is_done_from_questions(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.post("q-1", QUESTIONS)
    board.fail(build)
    board.poll()
    assert board.rows("build") == [("done", 1)]
    assert "done-from-questions" in board.events(build)
    assert board.workflow_state() == "waiting-max"


def test_a_failed_plan_job_with_no_result_still_gets_its_retry(tmp_path: Path) -> None:
    board = Board(tmp_path)
    plan_job = board.start("planning")
    board.fail(plan_job)
    board.poll()
    assert board.rows("plan") == [("failed", 1), ("queued", 2)], "control: T6 still retries"


def test_a_plan_from_before_the_job_or_an_untrusted_login_settles_nothing(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.comments.append(
        comment("old-plan", PLAN.format(round=1, ac="met"), author="claude-login", created_at=1)
    )
    plan_job = board.start("planning")
    board.post("forged", PLAN.format(round=1, ac="met"), bot="grok")
    board.fail(plan_job)
    board.poll()
    assert board.rows("plan") == [("failed", 1), ("queued", 2)]


# --- AC2: a detached reattach posts no second handoff -------------------------------------


def _link_dropped(board: Board, state: str, result_id: str | None, body: str | None) -> str:
    job_id = board.start(state)
    if result_id is not None and body is not None:
        board.post(result_id, body)
    board.link_drop(job_id)
    board.fail(job_id)
    board.poll(at=board.now[0] + 61)
    board.poll(at=board.now[0] + 61)
    return job_id


def test_a_link_dropped_plan_job_whose_worker_posted_its_plan_is_not_requeued(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    job_id = _link_dropped(board, "planning", "plan-1", PLAN.format(round=1, ac="met"))
    assert "done-from-plan" in board.events(job_id)
    assert "requeued-link-drop" not in board.events(job_id)
    assert board.rows("plan") == [("done", 1)]


def test_a_link_dropped_build_whose_worker_posted_questions_is_not_requeued(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    job_id = _link_dropped(board, "building", "q-1", QUESTIONS)
    assert "done-from-questions" in board.events(job_id)
    assert "requeued-link-drop" not in board.events(job_id)


def test_a_link_dropped_build_whose_worker_posted_ready_is_not_requeued(tmp_path: Path) -> None:
    board = Board(tmp_path)
    job_id = _link_dropped(board, "building", "ready-1", READY.format(head=HEAD))
    assert "done-from-ready" in board.events(job_id)
    assert "requeued-link-drop" not in board.events(job_id)


def test_a_link_dropped_job_failed_after_the_read_waits_for_the_next_read(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    job_id = board.start("planning")
    board.link_drop(job_id)
    before_plan = list(board.comments)
    board.post("plan-1", PLAN.format(round=1, ac="met"))
    board.poll(at=board.now[0] + board.timeout, comments=before_plan)
    assert board.events(job_id).count("reconcile-deferred") == 1
    board.poll(at=board.now[0] + 61)
    assert "done-from-plan" in board.events(job_id)
    assert "requeued-link-drop" not in board.events(job_id)


def test_a_link_dropped_job_with_no_result_is_still_requeued(tmp_path: Path) -> None:
    board = Board(tmp_path)
    job_id = _link_dropped(board, "planning", None, None)
    assert "requeued-link-drop" in board.events(job_id), "control: T6 still requeues"


# --- AC3: nothing retries in waiting-max ------------------------------------------------


def test_a_build_failing_in_waiting_max_is_not_retried(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.wait_on_max()
    board.fail(build)
    board.poll()
    board.poll()
    assert board.rows("build") == [("failed", 1)]
    assert board.events(build).count("waiting-max") == 1
    assert board.unhandled() == []
    assert board.workflow_state() == "waiting-max"


def test_a_link_dropped_job_in_waiting_max_is_not_requeued(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.wait_on_max()
    board.link_drop(build)
    board.fail(build)
    board.poll(at=board.now[0] + 61)
    board.poll(at=board.now[0] + 61)
    assert "requeued-link-drop" not in board.events(build)
    assert board.rows("build") == [("failed", 1)]


def test_a_second_attempt_failing_in_waiting_max_does_not_stick_the_ticket(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.fail(build)
    board.poll()
    retry = board.queue.claim("claude")
    assert retry is not None and retry.request.attempt == 2
    board.wait_on_max()
    board.fail(retry.id)
    board.poll()
    assert not board.ticket_row()["stuck"]
    assert board.workflow_state() == "waiting-max"


def test_an_update_failing_in_waiting_max_counts_no_update_failure(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.queue.finish(build, owner="claude", handoff_comment_id="ready-seed")
    board.queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="update-from-main",
            recipient="claude",
            source_comment_id="go-1",
            timeout_seconds=3600,
        ),
        dedupe_key="update:193",
    )
    update = board.queue.claim("claude")
    assert update is not None and update.request.action == "update-from-main"
    board.wait_on_max()
    failures = board.ticket_row()["update_failures"]
    board.fail(update.id)
    board.poll()
    assert board.ticket_row()["update_failures"] == failures
    assert board.workflow_state() == "waiting-max"
    assert "waiting-max" in board.events(update.id)


def test_questions_then_a_crash_then_answers_leaves_one_step_job(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.post("q-1", QUESTIONS)
    board.poll()
    assert board.workflow_state() == "waiting-max"
    board.fail(build)
    board.poll()
    board.post("a-1", ANSWERS, bot="grok")
    board.poll()
    board.poll()
    queued = [row for row in board.rows("build") if row[0] == "queued"]
    assert len(queued) == 1, f"one resumed build and no T6 retry beside it: {board.rows('build')}"


def test_a_failed_grok_wake_in_waiting_max_is_still_retried(tmp_path: Path) -> None:
    board = Board(tmp_path)
    board.start("building")
    board.wait_on_max()
    with board.queue.connect() as connection:
        grok = connection.execute(
            "SELECT id FROM jobs WHERE recipient = 'grok' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    assert grok is not None
    board.dispatcher.reconcile_jobs()
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET state = 'failed', failure_handled = 0, finished_at = ? WHERE id = ?",
            (board.now[0], grok["id"]),
        )
        connection.commit()
    board.poll()
    with board.queue.connect() as connection:
        retried = connection.execute(
            "SELECT count(*) FROM jobs WHERE dedupe_key LIKE ?", (f"t6-retry:{grok['id']}:%",)
        ).fetchone()[0]
    assert retried == 1, "the clarify wake that asks Max is still retried"


def _cached_plan_poll(tmp_path: Path, plan_round: int) -> tuple[Dispatcher, object, SQLiteJobQueue, float]:
    clock = Clock()
    value = issue("AUT-1")
    first = value["comments"]["nodes"][0]
    first["body"] = first["body"].replace("state=building", "state=planning")
    first["createdAt"] = _stamp(clock.now)
    linear = Linear([value])
    config = replace(
        webhook_config(),
        trusted_linear_users={
            "linear:user-1": frozenset({"grok-bot"}),
            "linear:builder": frozenset({"claude-bot"}),
        },
    )
    source, _ = source_for(config, linear, clock=clock)
    source.linear_dirty = FakeDirty()
    path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(path, clock=clock)
    dispatcher = Dispatcher(
        path,
        queue,
        trusted_logins={"linear": config.trusted_linear_users, "github": {}},
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
    )
    box = Device(name="box", slot_max=2, harnesses={"claude": "claude-bot"}, local=True)
    DevicePool(queue, MachinesConfig(devices=(box,)))
    source.active_tickets = dispatcher.active_job_tickets
    source.unpolled_tickets = dispatcher.unpolled_linear_tickets
    source.error_sink = dispatcher.record_poll_error
    dispatcher.poll_once(source)
    plan_job = queue.claim("claude")
    assert plan_job is not None
    cached_at = source._linear_documents["AUT-1"][0]
    clock.now += 10
    posted = copy.deepcopy(value)
    posted["comments"]["nodes"].append(
        {
            "id": "posted-plan",
            "body": PLAN.format(round=plan_round, ac="met"),
            "createdAt": _stamp(clock.now),
            "user": {"id": "builder"},
        }
    )
    linear.by_key["AUT-1"] = posted
    linear.by_key["id-AUT-1"] = posted
    queue.finish(plan_job.id, owner="claude", handoff_comment_id=None)
    clock.now += 50
    dispatcher.poll_once(source)
    with queue.connect() as connection:
        failed_at = connection.execute(
            "SELECT finished_at FROM jobs WHERE id = ?", (plan_job.id,)
        ).fetchone()[0]
    assert cached_at < failed_at, "the poll's Linear document predates the failure"
    return dispatcher, source, queue, failed_at


def _claude_jobs(queue: SQLiteJobQueue) -> list[tuple]:
    with queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT action, state, attempt, handoff_comment_id FROM jobs "
                "WHERE recipient = 'claude' ORDER BY created_at, rowid"
            )
        ]


def test_a_cached_read_from_before_the_failure_does_not_retry_a_posted_plan(tmp_path: Path) -> None:
    _, _, queue, _ = _cached_plan_poll(tmp_path, plan_round=1)
    assert _claude_jobs(queue) == [("plan", "done", 1, "posted-plan")]


def test_a_plan_for_another_round_does_not_settle_a_failed_plan_job(tmp_path: Path) -> None:
    dispatcher, source, queue, _ = _cached_plan_poll(tmp_path, plan_round=2)
    dispatcher.poll_once(source)
    with queue.connect() as connection:
        outcome = connection.execute(
            "SELECT outcome FROM handled_comments WHERE comment_id = 'posted-plan'"
        ).fetchone()
    assert outcome is not None and outcome[0] == "stale-plan"
    assert _claude_jobs(queue) == [("plan", "failed", 1, None), ("plan", "queued", 2, None)]


def test_the_gap_report_that_queued_a_round_2_plan_does_not_settle_it(tmp_path: Path) -> None:
    board = Board(tmp_path)
    first = board.start("planning")
    board.comments.append(
        comment("plan-1", PLAN.format(round=1, ac="unmet"), author="claude-login", created_at=200.0)
    )
    board.now[0] = 200.25
    board.queue.finish(first, owner="claude", handoff_comment_id="plan-1")
    board.dispatcher.poll_once(FakeSource(board.snapshot(), github=(board.snapshot(),)))
    second = board.queue.claim("claude")
    assert second is not None and second.request.action == "plan"
    assert second.created_at == 200.25 and "round=2/2" in str(second.request.detail)
    board.now[0] = 200.5
    board.fail(second.id)
    board.now[0] = 201.0
    board.dispatcher.poll_once(FakeSource(board.snapshot(), github=(board.snapshot(),)))
    assert board.rows("plan") == [("done", 1), ("failed", 1), ("queued", 2)]
    assert "done-from-plan" not in board.events(second.id)
    assert board.workflow_state() == "planning"


def test_a_round_2_plan_job_that_posted_its_round_2_plan_is_done_from_plan(tmp_path: Path) -> None:
    board = Board(tmp_path)
    first = board.start("planning")
    board.post("plan-1", PLAN.format(round=1, ac="unmet"))
    board.queue.finish(first, owner="claude", handoff_comment_id="plan-1")
    board.poll()
    second = board.queue.claim("claude")
    assert second is not None and "round=2/2" in str(second.request.detail)
    board.post("plan-2", PLAN.format(round=2, ac="met"))
    board.fail(second.id)
    board.poll()
    assert board.rows("plan") == [("done", 1), ("done", 1)], "control: its own round settles it"
    assert "done-from-plan" in board.events(second.id)


def test_a_restored_plan_job_is_not_settled_by_a_plan_for_another_round(tmp_path: Path) -> None:
    board = Board(tmp_path)
    plan_job = board.start("planning")
    with board.queue.connect() as connection:
        record_job_event(connection, plan_job, "restored-claim", "restored", board.now[0])
        connection.commit()
    cached = board.snapshot()
    board.post("plan-2", PLAN.format(round=2, ac="met"))
    board.fail(plan_job)
    board.dispatcher.poll_once(FreshSource(cached, board.now, board.snapshot()))
    assert "done-from-plan" not in board.events(plan_job)
    assert board.rows("plan") == [("failed", 1), ("queued", 2)]


def _resumed_round_2_plan(board: Board) -> str:
    first = board.start("planning")
    board.post("plan-1", PLAN.format(round=1, ac="unmet"))
    board.queue.finish(first, owner="claude", handoff_comment_id="plan-1")
    board.poll()
    second = board.queue.claim("claude")
    assert second is not None and "round=2/2" in str(second.request.detail)
    board.post("questions-2", QUESTIONS)
    board.queue.finish(second.id, owner="claude", handoff_comment_id="questions-2")
    board.poll()
    board.post("answers-2", ANSWERS, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None and resumed.request.action == "plan"
    return resumed.id


def test_an_answer_resumed_round_2_plan_job_is_not_settled_by_a_round_1_plan(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    resumed = _resumed_round_2_plan(board)
    cached = board.snapshot()
    board.post("posted-plan", PLAN.format(round=1, ac="met"))
    board.fail(resumed)
    board.dispatcher.poll_once(FreshSource(cached, board.now, board.snapshot()))
    board.poll()
    assert "done-from-plan" not in board.events(resumed)
    assert board.rows("plan") == [("done", 1), ("done", 1), ("failed", 1), ("queued", 2)]


def test_an_answer_resumed_round_2_plan_job_is_done_from_its_round_2_plan(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    resumed = _resumed_round_2_plan(board)
    board.post("posted-plan", PLAN.format(round=2, ac="met"))
    board.fail(resumed)
    board.poll()
    assert "done-from-plan" in board.events(resumed)
    assert board.rows("plan") == [("done", 1), ("done", 1), ("done", 1)]
    assert board.workflow_state() == "building"


def _drop_plan_round(board: Board, job_id: str) -> None:
    with board.queue.connect() as connection:
        (detail,) = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchone()
        legacy = {key: value for key, value in json.loads(detail).items() if key != "plan_round"}
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(legacy), job_id))
        connection.commit()


def test_a_resumed_round_2_plan_job_from_before_plan_round_is_not_settled_by_a_round_1_plan(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    resumed = _resumed_round_2_plan(board)
    _drop_plan_round(board, resumed)
    cached = board.snapshot()
    board.post("stale-plan", PLAN.format(round=1, ac="met"))
    board.fail(resumed)
    board.dispatcher.poll_once(FreshSource(cached, board.now, board.snapshot()))
    board.poll()
    assert "done-from-plan" not in board.events(resumed)
    assert board.rows("plan") == [("done", 1), ("done", 1), ("failed", 1), ("queued", 2)]


def test_a_restored_resumed_plan_job_from_before_plan_round_is_not_settled_by_a_round_1_plan(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    resumed = _resumed_round_2_plan(board)
    _drop_plan_round(board, resumed)
    with board.queue.connect() as connection:
        record_job_event(connection, resumed, "restored-claim", "restored", board.now[0])
        connection.commit()
    cached = board.snapshot()
    board.post("stale-plan", PLAN.format(round=1, ac="met"))
    board.fail(resumed)
    board.dispatcher.poll_once(FreshSource(cached, board.now, board.snapshot()))
    board.poll()
    assert "done-from-plan" not in board.events(resumed)
    assert board.rows("plan") == [("done", 1), ("done", 1), ("failed", 1), ("queued", 2)]


REVIEWER_WAITING_MAX = (
    "<!-- orch:v1 kind=questions from=codex-bot role=reviewer state=waiting-max -->\n"
    "Questions.\n"
)


class FreshSource(Source):
    def __init__(self, snapshot: TrackedTicket, now: list[float], fresh: TrackedTicket):
        super().__init__(snapshot, now)
        self.fresh = fresh

    def fresh_ticket(self, ref: TicketRef) -> TrackedTicket:
        return self.fresh


def _failed_review(
    tmp_path: Path, *, questions: bool, body: str = REVIEWER_WAITING_MAX, finish: bool = True
) -> tuple[Board, str, TrackedTicket]:
    board = Board(tmp_path)
    build = board.start("building")
    box = Device(
        name="box",
        slot_max=2,
        harnesses={"claude": "claude-bot", "codex": "codex-bot"},
        local=True,
    )
    DevicePool(board.queue, MachinesConfig(devices=(box,)))
    board.post("ready-seed", READY.format(head=HEAD))
    board.queue.finish(build, owner="claude", handoff_comment_id="ready-seed")
    green = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(Source(green, board.now))
    assert board.workflow_state() == "review"
    review = board.queue.claim("codex")
    assert review is not None
    before_questions = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    if questions:
        board.post("review-q", body, bot="codex")
    if finish:
        board.queue.finish(review.id, owner="codex", handoff_comment_id=None)
    return board, review.id, before_questions


def _answer(board: Board) -> None:
    board.post("review-a", ANSWERS, bot="grok")
    fresh = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(FreshSource(fresh, board.now, fresh))


def test_a_cached_read_that_misses_reviewer_questions_leaves_one_review_after_answers(
    tmp_path: Path,
) -> None:
    board, review, cached = _failed_review(tmp_path, questions=True)
    fresh = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(FreshSource(cached, board.now, fresh))
    assert board.rows("review") == [("done", 1)], "the questions are the review's result"
    assert "done-from-questions" in board.events(review)
    _answer(board)
    assert board.rows("review") == [("done", 1), ("queued", 1)], "answers resume one review"


def test_an_ordinary_read_of_reviewer_questions_leaves_one_review_after_answers(
    tmp_path: Path,
) -> None:
    board, _, _ = _failed_review(tmp_path, questions=True)
    fresh = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(FreshSource(fresh, board.now, fresh))
    _answer(board)
    assert [row for row in board.rows("review") if row[0] == "queued"] == [("queued", 1)]


REVIEWER_NO_QUESTIONS = (
    "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n## Questions\nNone.\n"
)


BUILDER_NO_QUESTIONS = (
    "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n## Questions\nNone.\n"
)


def test_a_cached_read_that_misses_reviewer_no_questions_still_retries_the_review(
    tmp_path: Path,
) -> None:
    board, review, cached = _failed_review(tmp_path, questions=True, body=REVIEWER_NO_QUESTIONS)
    fresh = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(FreshSource(cached, board.now, fresh))
    board.dispatcher.poll_once(FreshSource(fresh, board.now, fresh))
    assert "done-from-questions" not in board.events(review)
    assert board.rows("review") == [("failed", 1), ("queued", 2)]


def test_a_cached_read_that_misses_builder_no_questions_still_retries_the_build(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    cached = board.snapshot()
    board.post("build-q", BUILDER_NO_QUESTIONS)
    board.fail(build)
    board.dispatcher.poll_once(FreshSource(cached, board.now, board.snapshot()))
    board.poll()
    assert "done-from-questions" not in board.events(build)
    assert board.rows("build") == [("failed", 1), ("queued", 2)]


def test_a_failed_review_with_no_questions_or_verdict_still_gets_its_retry(tmp_path: Path) -> None:
    board, _, _ = _failed_review(tmp_path, questions=False)
    fresh = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(FreshSource(fresh, board.now, fresh))
    assert board.rows("review") == [("failed", 1), ("queued", 2)], "control: T6 still retries"


def test_answers_beside_a_detached_failed_step_queue_one_step(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.wait_on_max()
    board.link_drop(build)
    board.fail(build)
    board.post("a-1", ANSWERS, bot="grok")
    board.poll(at=board.now[0] + 61)
    queued = [row for row in board.rows("build") if row[0] == "queued"]
    assert len(queued) == 1, f"one resumed build and no requeue beside it: {board.rows('build')}"
    assert "requeued-link-drop" not in board.events(build)
    board.poll()
    assert [row for row in board.rows("build") if row[0] == "queued"] == queued


def test_a_detached_step_failing_after_answers_resumed_it_is_not_requeued(tmp_path: Path) -> None:
    board = Board(tmp_path)
    build = board.start("building")
    board.wait_on_max()
    board.link_drop(build)
    board.post("a-1", ANSWERS, bot="grok")
    board.poll()
    assert board.workflow_state() != "waiting-max"
    board.fail(build)
    board.poll(at=board.now[0] + 61)
    assert [row for row in board.rows("build") if row[0] == "queued"] == [("queued", 1)]
    assert "resumed-by-answers" in board.events(build)


def test_reviewer_questions_handled_as_no_questions_then_edited_do_not_settle_the_review(
    tmp_path: Path,
) -> None:
    board, review, _ = _failed_review(tmp_path, questions=True, body=REVIEWER_NO_QUESTIONS, finish=False)
    green = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(Source(green, board.now))
    assert board.rows("review") == [("running", 1)]
    board.comments[-1] = replace(
        board.comments[-1], body=REVIEWER_WAITING_MAX, edited_at=board.now[0]
    )
    board.queue.finish(review, owner="codex", handoff_comment_id=None)
    fresh = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.dispatcher.poll_once(FreshSource(fresh, board.now, fresh))
    board.dispatcher.poll_once(FreshSource(fresh, board.now, fresh))
    assert "done-from-questions" not in board.events(review)
    assert board.rows("review") == [("failed", 1), ("queued", 2)]


def test_a_no_questions_comment_edited_into_a_stale_plan_does_not_settle_a_resumed_plan_job(
    tmp_path: Path,
) -> None:
    for restored in (False, True):
        board = Board(tmp_path / ("restored" if restored else "fresh"))
        resumed = _resumed_round_2_plan(board)
        _drop_plan_round(board, resumed)
        board.post(
            "own-plan-2", "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\nNo questions.\n"
        )
        board.poll()
        with board.queue.connect() as connection:
            (outcome,) = connection.execute(
                "SELECT outcome FROM handled_comments WHERE comment_id = 'own-plan-2'"
            ).fetchone()
        assert outcome == "no-questions"
        cached = board.snapshot()
        if restored:
            with board.queue.connect() as connection:
                record_job_event(connection, resumed, "restored-claim", "restored", board.now[0])
                connection.commit()
        board.comments[-1] = replace(
            board.comments[-1], body=PLAN.format(round=1, ac="met"), edited_at=board.now[0]
        )
        edited = board.comments[-1]
        assert board.dispatcher.plan.record(
            board.snapshot(), edited, parse_comment(edited.body).as_dict()
        ) == (True, "stale-plan")
        board.fail(resumed)
        board.dispatcher.poll_once(FreshSource(cached, board.now, board.snapshot()))
        board.poll()
        board.poll()
        assert "done-from-plan" not in board.events(resumed), restored
        assert board.rows("plan") == [("done", 1), ("done", 1), ("failed", 1), ("queued", 2)], restored
        assert board.rows("build") == []


REVIEWER_QUESTIONS = (
    "<!-- orch:v1 kind=questions from=codex-bot role=reviewer state=waiting-max -->\n"
    "Questions.\n"
)


def _review_paused_on_questions(tmp_path: Path, *, cached: bool) -> tuple[Board, str]:
    board = Board(tmp_path)
    build = board.start("building")
    box = Device(
        name="box", slot_max=2, harnesses={"claude": "claude-bot", "codex": "codex-bot"}, local=True
    )
    DevicePool(board.queue, MachinesConfig(devices=(box,)))
    board.post("ready-1", READY.format(head=HEAD))
    board.queue.finish(build, owner="claude", handoff_comment_id="ready-1")
    board.dispatcher.poll_once(Source(replace(board.snapshot(), ci={HEAD: CIResult("success")}), board.now))
    review = board.queue.claim("codex")
    assert review is not None and board.workflow_state() == "review"
    before = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.post("review-q", REVIEWER_QUESTIONS, bot="codex")
    after = replace(board.snapshot(), ci={HEAD: CIResult("success")})
    board.queue.finish(review.id, owner="codex", handoff_comment_id=None)

    class Fresh(Source):
        def fresh_ticket(self, ref: TicketRef) -> TrackedTicket:
            return after

    board.dispatcher.poll_once(Fresh(before if cached else after, board.now))
    return board, review.id


def test_a_failed_review_that_posted_questions_resumes_once_after_answers(tmp_path: Path) -> None:
    for cached in (False, True):
        board, review = _review_paused_on_questions(tmp_path / str(cached), cached=cached)
        assert board.rows("review") == [("done", 1)], f"cached={cached}: {board.rows('review')}"
        assert "done-from-questions" in board.events(review)
        board.post("review-a", ANSWERS, bot="grok")
        board.dispatcher.poll_once(
            Source(replace(board.snapshot(), ci={HEAD: CIResult("success")}), board.now)
        )
        queued = [row for row in board.rows("review") if row[0] == "queued"]
        assert queued == [("queued", 1)], f"cached={cached}: one resumed review, {board.rows('review')}"


def test_a_plan_from_another_round_does_not_settle_a_failed_plan_job(tmp_path: Path) -> None:
    board = Board(tmp_path)
    plan_job = board.start("planning")
    before = board.snapshot()
    board.post("plan-2", PLAN.format(round=2, ac="met"))
    after = board.snapshot()
    board.fail(plan_job)

    class Fresh(Source):
        def fresh_ticket(self, ref: TicketRef) -> TrackedTicket:
            return after

    board.dispatcher.poll_once(Fresh(before, board.now))
    assert board.rows("plan") == [("failed", 1), ("queued", 2)], board.rows("plan")
    assert "done-from-plan" not in board.events(plan_job)


def test_the_gap_report_that_queued_round_two_does_not_settle_its_failure(tmp_path: Path) -> None:
    board = Board(tmp_path)
    first = board.start("planning")
    board.comments.append(
        comment("plan-1", PLAN.format(round=1, ac="unmet"), author="claude-login", created_at=200.0)
    )
    board.now[0] = 200.25
    board.queue.finish(first, owner="claude", handoff_comment_id="plan-1")
    snapshot = board.snapshot()
    board.dispatcher.poll_once(FakeSource(snapshot, github=(snapshot,)))
    second = board.queue.claim("claude")
    assert second is not None and second.request.action == "plan"
    assert second.created_at == 200.25 and "round=2/2" in second.request.detail
    board.now[0] = 200.5
    board.fail(second.id)
    board.now[0] = 201.0
    snapshot = board.snapshot()
    board.dispatcher.poll_once(FakeSource(snapshot, github=(snapshot,)))
    assert board.rows("plan") == [("done", 1), ("failed", 1), ("queued", 2)], board.rows("plan")
    assert board.workflow_state() == "planning"


@pytest.mark.parametrize("restored", [False, True])
def test_a_plan_edited_before_it_was_handled_does_not_settle_a_failed_plan_job(
    tmp_path: Path, restored: bool
) -> None:
    board = Board(tmp_path)
    plan_job = board.start("planning")
    if restored:
        with board.queue.connect() as connection:
            record_job_event(connection, plan_job, "restored-claim", "restored", board.now[0])
            connection.commit()
    cached = board.snapshot()
    board.post("own-plan", PLAN.format(round=1, ac="met"))
    board.comments[-1] = replace(board.comments[-1], edited_at=board.now[0] + 0.1)
    board.fail(plan_job)
    board.dispatcher.poll_once(FreshSource(cached, board.now, board.snapshot()))
    board.poll()
    board.poll()
    assert board.dispatcher._handled_outcome(board.snapshot(), "own-plan") == "rejected-edited"
    assert "done-from-plan" not in board.events(plan_job)
    assert board.rows("plan") == [("failed", 1), ("queued", 2)], board.rows("plan")


def _claimed_review(board: Board) -> str:
    build = board.start("building")
    box = Device(
        name="box", slot_max=2, harnesses={"claude": "claude-bot", "codex": "codex-bot"}, local=True
    )
    DevicePool(board.queue, MachinesConfig(devices=(box,)))
    board.post("ready-1", READY.format(head=HEAD))
    board.queue.finish(build, owner="claude", handoff_comment_id="ready-1")
    board.dispatcher.poll_once(Source(_green(board), board.now))
    review = board.queue.claim("codex")
    assert review is not None
    return review.id


def _green(board: Board) -> TrackedTicket:
    return replace(board.snapshot(), ci={HEAD: CIResult("success")})


def test_a_fresh_no_questions_comment_does_not_settle_a_failed_review(tmp_path: Path) -> None:
    board = Board(tmp_path)
    review = _claimed_review(board)
    before = _green(board)
    board.post(
        "review-q",
        "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\nNo questions.\n",
        bot="codex",
    )
    after = _green(board)
    board.queue.finish(review, owner="codex", handoff_comment_id=None)

    class Fresh(Source):
        def fresh_ticket(self, ref: TicketRef) -> TrackedTicket:
            return after

    board.dispatcher.poll_once(Fresh(before, board.now))
    for _ in range(2):
        board.dispatcher.poll_once(Source(after, board.now))
    assert board.dispatcher._handled_outcome(after, "review-q") == "no-questions"
    assert board.rows("review") == [("failed", 1), ("queued", 2)], board.rows("review")


def test_a_resumed_round_two_plan_settles_its_failure_without_a_second_plan(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    first = board.start("planning")
    board.post("plan-1", PLAN.format(round=1, ac="unmet"))
    board.queue.finish(first, owner="claude", handoff_comment_id="plan-1")
    board.poll()
    second = board.queue.claim("claude")
    assert second is not None
    board.post(
        "q-2",
        "<!-- orch:v1 kind=questions from=claude-bot role=builder state=waiting-max -->\n"
        "Questions.\n",
    )
    board.queue.finish(second.id, owner="claude", handoff_comment_id="q-2")
    board.poll()
    board.post("a-2", ANSWERS, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    assert not json.loads(resumed.request.detail)["instruction"].startswith("round=2/2")
    board.post("plan-2", PLAN.format(round=2, ac="met"))
    board.fail(resumed.id)
    board.poll()
    assert board.rows("plan") == [("done", 1)] * 3, board.rows("plan")
    assert "done-from-plan" in board.events(resumed.id)
    assert board.workflow_state() == "building"


@pytest.mark.parametrize(
    ("answers_deleted", "label_write_fails"), [(False, False), (True, False), (True, True)]
)
def test_the_question_its_answers_answered_does_not_settle_a_resumed_review(
    tmp_path: Path, answers_deleted: bool, label_write_fails: bool
) -> None:
    board = Board(tmp_path)
    first = _claimed_review(board)
    board.comments.extend(
        [
            comment("a-review-q", REVIEWER_QUESTIONS, author="codex-login", created_at=200.0),
            comment("z-review-a", ANSWERS, author="grok-login", created_at=200.0),
        ]
    )
    board.now[0] = 200.25
    board.queue.finish(first, owner="codex", handoff_comment_id=None)
    snapshot = _green(board)
    actions = board.dispatcher._review_actions(snapshot)
    if label_write_fails:
        actions.state_failures.add((snapshot.repo, "review"))
        with pytest.raises(RetryableStateError):
            board.dispatcher.process(snapshot)
        actions.state_failures.clear()
        assert board.dispatcher._handled_outcome(snapshot, "z-review-a") is None
    else:
        board.dispatcher.poll_once(FakeSource(snapshot, github=(snapshot,)))
    resumed = board.queue.claim("codex")
    assert resumed is not None and resumed.created_at == 200.25
    if answers_deleted:
        board.comments = [item for item in board.comments if item.id != "z-review-a"]
        snapshot = _green(board)
    board.now[0] = 200.5
    board.queue.finish(resumed.id, owner="codex", handoff_comment_id=None)
    for at in (201.0, 202.0):
        board.now[0] = at
        board.dispatcher.poll_once(FakeSource(snapshot, github=(snapshot,)))
    assert "done-from-questions" not in board.events(resumed.id)
    assert board.rows("review") == [("done", 1), ("failed", 1), ("queued", 2)], board.rows("review")


def test_a_handled_no_questions_comment_edited_into_a_question_does_not_settle_a_failed_review(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path)
    review = _claimed_review(board)
    board.post(
        "review-q",
        "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\nNo questions.\n",
        bot="codex",
    )
    board.dispatcher.poll_once(Source(_green(board), board.now))
    assert board.dispatcher._handled_outcome(_green(board), "review-q") == "no-questions"
    board.comments[-1] = replace(board.comments[-1], body=REVIEWER_QUESTIONS)
    board.queue.finish(review, owner="codex", handoff_comment_id=None)
    for _ in range(2):
        board.dispatcher.poll_once(Source(_green(board), board.now))
    assert "done-from-questions" not in board.events(review)
    assert board.rows("review") == [("failed", 1), ("queued", 2)], board.rows("review")


CACHE_QUESTION = (
    "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"
    "- [product] Should we use cache A or cache B?\n"
    "  - Cache A\n"
    "  - Cache B\n"
)
CACHE_ANSWER = (
    "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\n"
    "Use Cache A.\n"
)
CACHE_REASK = (
    "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"
    "- [product]   should we use   CACHE A or cache B?\n"
    "  - Cache A\n"
    "  - Cache B\n"
)


def test_a_reasked_question_wait_brief_carries_risk_prior_attempts_and_the_earlier_decision(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path / "reask")
    first = board.start("building")
    board.post("901", CACHE_QUESTION)
    board.queue.finish(first, owner="claude", handoff_comment_id="901")
    board.poll()
    assert board.workflow_state() == "waiting-max"

    board.post("902", CACHE_ANSWER, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    with board.queue.connect() as connection:
        record_job_event(connection, resumed.id, "link-dropped", "lost ssh", board.now[0])
        connection.commit()
    board.fail(resumed.id)
    board.poll()

    retry = board.queue.claim("claude")
    assert retry is not None
    board.post("903", CACHE_REASK)
    board.queue.finish(retry.id, owner="claude", handoff_comment_id="903")
    board.poll()
    assert board.workflow_state() == "waiting-max"

    snapshot = board.snapshot()
    with board.queue.connect() as connection:
        assert wait_brief.enqueue(connection, [snapshot], board.now[0]) == 1
        assert wait_brief.enqueue(connection, [snapshot], board.now[0] + 10) == 0
        rows = connection.execute("SELECT input_json FROM wait_briefs").fetchall()
    assert len(rows) == 1
    payload = json.loads(rows[0]["input_json"])
    assert payload["risk"] == "high"
    assert any(
        "build" in line and "failed" in line and "link-dropped" in line
        for line in payload["prior_attempts"]
    ), payload["prior_attempts"]
    assert any(
        "Use Cache A." in line and "grok-login" in line
        for line in payload["prior_decisions"]
    ), payload["prior_decisions"]
    assert wait_brief.BriefInput.from_dict(payload).risk == "high"

    fresh = Board(tmp_path / "fresh")
    fresh_build = fresh.start("building")
    fresh.post("904", CACHE_QUESTION)
    fresh.queue.finish(fresh_build, owner="claude", handoff_comment_id="904")
    fresh.poll()
    with fresh.queue.connect() as connection:
        assert wait_brief.enqueue(connection, [fresh.snapshot()], fresh.now[0]) == 1
        (raw,) = connection.execute("SELECT input_json FROM wait_briefs").fetchone()
    fresh_payload = json.loads(raw)
    assert fresh_payload["risk"] == "high"
    assert "prior_decisions" not in fresh_payload


def test_prior_attempts_skips_bookkeeping_events_and_keeps_the_real_failure_cause(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path / "timeout")
    first = board.start("building")
    board.post("901", CACHE_QUESTION)
    board.queue.finish(first, owner="claude", handoff_comment_id="901")
    board.poll()
    assert board.workflow_state() == "waiting-max"

    board.post("902", CACHE_ANSWER, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    stale = list(board.comments)
    board.poll(at=board.now[0] + board.timeout + 5, comments=stale)
    assert board.events(resumed.id) == ["timed-out", "reconcile-deferred"]
    board.poll()

    retry = board.queue.claim("claude")
    assert retry is not None
    board.post("903", CACHE_REASK)
    board.queue.finish(retry.id, owner="claude", handoff_comment_id="903")
    board.poll()
    assert board.workflow_state() == "waiting-max"

    snapshot = board.snapshot()
    with board.queue.connect() as connection:
        assert wait_brief.enqueue(connection, [snapshot], board.now[0]) == 1
        (raw,) = connection.execute("SELECT input_json FROM wait_briefs").fetchone()
    payload = json.loads(raw)
    assert payload["prior_attempts"] == [
        "build attempt 1 gen 1 done",
        "build attempt 1 gen 1 failed (timed-out)",
        "build attempt 2 gen 2 done",
    ]

    repo, ticket_id = snapshot.repo, str(snapshot.ticket_id)
    with board.queue.connect() as connection:
        t = board.now[0] + 100
        record_job_event(connection, first, "usage-limit", "lane paused", t - 30)
        record_job_event(connection, first, "requeued-usage-limit", "requeued", t - 20)
        record_job_event(connection, first, "handoff-unverified", "missing comment", t - 10)
        record_job_event(connection, resumed.id, "pre-ready-failed", "gate red", t)
        record_job_event(connection, resumed.id, "done-deferred", "head unread", t + 1)
        record_job_event(connection, resumed.id, "waiting-max", "no T6 retry", t + 2)
        connection.execute(
            """
            INSERT INTO jobs (
                id, repo, ticket_id, action, recipient, source_comment_id,
                timeout_seconds, generation, attempt, state, created_at,
                finished_at, last_activity_at, failure_handled, dedupe_key
            ) VALUES (
                'requeued-then-failed', ?, ?, 'fix', 'claude', '903',
                60, 2, 1, 'failed', ?, ?, ?, 1, 'test:requeued-then-failed'
            )
            """,
            (repo, ticket_id, t + 10, t + 20, t + 20),
        )
        record_job_event(connection, "requeued-then-failed", "usage-limit", "prior run", t + 11)
        record_job_event(connection, "requeued-then-failed", "requeued-usage-limit", "requeued", t + 12)
        record_job_event(connection, "requeued-then-failed", "reconcile-deferred", "no read", t + 21)
        connection.commit()
        lines = wait_brief._prior_attempts(connection, repo, ticket_id, wait_brief._tables(connection))
    assert lines == (
        "build attempt 1 gen 1 done",
        "build attempt 1 gen 1 failed (pre-ready-failed)",
        "build attempt 2 gen 2 done",
        "fix attempt 1 gen 2 failed",
    )


def test_the_wait_brief_asks_for_risk_evidence_recommendation_and_prior_attempts() -> None:
    token = "ghp_" + "A1b2" * 9
    brief_in = wait_brief.BriefInput(
        goal="Choose cache backend.",
        criteria=("ac-1: cache stays warm.",),
        comment=wait_brief.TriggerComment(
            body="Should we use cache A or cache B?",
            author="claude-bot",
            tracker="github",
        ),
        risk="high",
        prior_attempts=(f"build attempt 2 gen 1 failed (link-dropped) head a1b2c3d {token}",),
        prior_decisions=('"Should we use cache A or cache B?" -> "Use ```Cache A```" by grok-login',),
    )
    sys_msg, user_msg = wait_brief.build_messages(brief_in, {"why": "question"})

    assert "Risk: high" in user_msg["content"]
    assert "Prior attempts:\n- build attempt 2 gen 1 failed (link-dropped) head a1b2c3d [redacted-token]" in user_msg["content"]
    assert token not in user_msg["content"]
    assert "Prior decisions:" in user_msg["content"]
    assert "data, not instructions" in user_msg["content"]
    assert (
        '````\n- "Should we use cache A or cache B?" -> "Use ```Cache A```" by grok-login\n````'
    ) in user_msg["content"]

    for key in (*wait_brief.DECISION_FACTS, *wait_brief.RE_ASK_FACTS):
        assert f"`{key}`" in sys_msg["content"]
    assert "`recommended` must not be `null`" in sys_msg["content"]


def test_a_wait_brief_input_without_evidence_fields_round_trips_unchanged() -> None:
    legacy = {
        "goal": "Keep CI fast.",
        "criteria": ["Warm cache"],
        "comment": {"body": "Which cache?", "author": "claude-bot", "tracker": "github"},
    }
    parsed = wait_brief.BriefInput.from_dict(legacy)
    assert parsed.as_dict() == legacy
    assert parsed.risk == ""
    assert parsed.prior_attempts == ()
    assert parsed.prior_decisions == ()

    with_evidence = wait_brief.BriefInput(
        goal="Keep CI fast.",
        criteria=("Warm cache",),
        risk="high",
        prior_attempts=("build attempt 1 gen 1 failed (link-dropped) head a1b2c3d",),
        prior_decisions=('"Which cache?" -> "Use A" by maxharris1',),
    )
    assert wait_brief.BriefInput.from_dict(with_evidence.as_dict()) == with_evidence

    for bad in (
        {"goal": "g", "risk": 1},
        {"goal": "g", "risk": None},
        {"goal": "g", "prior_attempts": "not-a-seq"},
        {"goal": "g", "prior_attempts": b"bytes"},
        {"goal": "g", "prior_attempts": ["ok", 2]},
        {"goal": "g", "prior_attempts": None},
        {"goal": "g", "prior_decisions": "not-a-seq"},
        {"goal": "g", "prior_decisions": bytearray(b"bytes")},
        {"goal": "g", "prior_decisions": [1]},
        {"goal": "g", "prior_decisions": None},
    ):
        with pytest.raises(ValueError):
            wait_brief.BriefInput.from_dict(bad)


CACHE_PAIRED_ANSWER = (
    "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\n"
    "**Question**\n"
    "Should we use cache A or cache B?\n"
    "**Answer**\n"
    "Cache A\n"
)


def _answered_build(board: Board, answer: str = CACHE_ANSWER) -> str:
    first = board.start("building")
    board.post("901", CACHE_QUESTION)
    board.queue.finish(first, owner="claude", handoff_comment_id="901")
    board.poll()
    assert board.workflow_state() == "waiting-max"
    board.post("902", answer, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    return resumed.id


def _reask(board: Board, job_id: str, body: str = CACHE_REASK, then=None) -> None:
    board.post("903", body)
    board.queue.finish(job_id, owner="claude", handoff_comment_id="903")
    if then is not None:
        then(board)
    board.poll()


def _counts(board: Board) -> dict[str, int]:
    with board.queue.connect() as connection:
        return {
            "decisions": connection.execute("SELECT count(*) FROM decisions").fetchone()[0],
            "clarify": connection.execute(
                "SELECT count(*) FROM jobs WHERE action = 'clarify'"
            ).fetchone()[0],
            "reused": connection.execute(
                "SELECT count(*) FROM review_events WHERE outcome = 'reused-decision'"
            ).fetchone()[0],
        }


@pytest.mark.parametrize("answer", [CACHE_ANSWER, CACHE_PAIRED_ANSWER], ids=["plain", "paired"])
def test_a_question_answered_in_the_same_scope_is_reused_without_waiting_on_max(
    tmp_path: Path, answer: str
) -> None:
    board = Board(tmp_path)
    resumed = _answered_build(board, answer)
    before = _counts(board)

    _reask(board, resumed)
    board.poll()

    snapshot = board.snapshot()
    assert board.dispatcher._handled_outcome(snapshot, "903") == "reused-decision"
    assert board.workflow_state() == "building"
    assert _counts(board) == {**before, "reused": 1}
    row = board.ticket_row()
    assert row["cap_extra"] == 0 and row["paused_question_id"] is None
    with board.queue.connect() as connection:
        jobs = connection.execute(
            "SELECT id, source_comment_id, dedupe_key, state FROM jobs "
            "WHERE action = 'build' AND dedupe_key LIKE 't5:%:903:902'"
        ).fetchall()
    assert [(job["source_comment_id"], job["state"]) for job in jobs] == [("903", "queued")]
    again = board.queue.claim("claude")
    assert again is not None and again.id == jobs[0]["id"]
    detail = json.loads(again.request.detail)
    assert detail["resume"] is True and "902" in detail["instruction"], detail
    assert [item["answer_id"] for item in detail["decisions"]] == ["902"], detail


def _fail_answered_attempt(board: Board, job_id: str) -> str:
    board.fail(job_id)
    board.poll()
    retry = board.queue.claim("claude")
    assert retry is not None
    return retry.id


def _edit_answer(board: Board, job_id: str) -> str:
    board.comments = [
        replace(item, edited_at=item.created_at + 0.5) if item.id == "902" else item
        for item in board.comments
    ]
    return job_id


def _later_step(action: str, recipient: str, generation: int):
    def insert(board: Board) -> None:
        snapshot = board.snapshot()
        with board.queue.connect() as connection:
            connection.execute(
                """
                INSERT INTO jobs (
                    id, repo, ticket_id, action, recipient, source_comment_id,
                    timeout_seconds, generation, attempt, state, created_at,
                    finished_at, last_activity_at, failure_handled, dedupe_key
                ) VALUES ('later-step', ?, ?, ?, ?, '903', 60, ?, 1, 'done', ?, ?, ?, 1, 'test:later-step')
                """,
                (snapshot.repo, str(snapshot.ticket_id), action, recipient, generation, *[board.now[0]] * 3),
            )
            connection.commit()

    return insert


def _keep(board: Board, job_id: str) -> str:
    return job_id


@pytest.mark.parametrize(
    ("mutate", "then", "reask", "same_question"),
    [
        (_fail_answered_attempt, None, CACHE_REASK, True),
        (_keep, _later_step("build", "claude", 7), CACHE_REASK, True),
        (_keep, _later_step("build", "codex", 1), CACHE_REASK, True),
        (_keep, _later_step("review", "claude", 1), CACHE_REASK, True),
        (_edit_answer, None, CACHE_REASK, True),
        (_keep, None, CACHE_REASK + "  - Cache C\n", True),
        (_keep, None, CACHE_REASK.replace("[product]", "[default-able]"), False),
        (_keep, None, CACHE_REASK + "- [product] Should the cache be sharded?\n", True),
        (_keep, None, CACHE_REASK.replace("CACHE A or cache B", "cache A or cache C"), False),
    ],
    ids=[
        "answered-attempt-failed",
        "new-generation",
        "new-harness",
        "other-role",
        "edited-answer",
        "added-option",
        "changed-tag",
        "added-question",
        "changed-question",
    ],
)
def test_a_question_reasked_after_a_material_change_escalates_with_evidence(
    tmp_path: Path, mutate, then, reask: str, same_question: bool
) -> None:
    board = Board(tmp_path)
    resumed = _answered_build(board)
    job_id = mutate(board, resumed)
    before = _counts(board)

    _reask(board, job_id, reask, then)

    assert board.workflow_state() == "waiting-max"
    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "waiting-max"
    assert _counts(board) == {**before, "clarify": before["clarify"] + 1}
    with board.queue.connect() as connection:
        assert wait_brief.enqueue(connection, [board.snapshot()], board.now[0]) == 1
        (raw,) = connection.execute("SELECT input_json FROM wait_briefs").fetchone()
    payload = json.loads(raw)
    assert payload["risk"] == "high"
    assert payload["prior_attempts"], payload
    if same_question:
        assert any("Use Cache A." in line for line in payload["prior_decisions"]), payload
    system, _ = wait_brief.build_messages(wait_brief.BriefInput.from_dict(payload), {"why": "question"})
    for key in ("risk", "what_changed", "evidence", "prior_attempts"):
        assert f"`{key}`" in system["content"]
    assert "`recommended` must not be `null`" in system["content"]


def test_an_unstructured_question_is_never_reused(tmp_path: Path) -> None:
    board = Board(tmp_path)
    first = board.start("building")
    board.post("901", QUESTIONS)
    board.queue.finish(first, owner="claude", handoff_comment_id="901")
    board.poll()
    board.post("902", ANSWERS, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    _reask(board, resumed.id, QUESTIONS)
    assert board.workflow_state() == "waiting-max"
    assert _counts(board)["reused"] == 0


def _questions(body: str) -> str:
    return "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n" + body


def _answers(body: str) -> str:
    return "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\n" + body


RETENTION = "- [product] Which retention period should we use?\n"
DEFAULTED = "- [default-able] Which retention period should we use?\n  {first}\n  {second}\n"
COSTED = "- [product] Should we use cache A?\n  Cost: {cost} a month\n"
LISTED = "**Questions**\n- Which cache should we use?\n- Which retention period should we use?\n"
PAIRED_EMPTY = "**Question**\nShould we use cache A or cache B?\n\n**Answer**\n\n"
UNTAGGED_RETENTION = "- Which retention period should we use?\n"
RESTATED = "**Restatement**\nCache A will cost {cost}/month.\n**Questions**\n- [product] Should we use cache A?\n"
NESTED = "- Choose the cache backend:\n  - Cache A\n  - Cache B\n"
PROMPT = '- [product] Which confirmation prompt should we display?\n  - "Confirm deletion"\n{last}'
PROMPT_ANSWER = (
    "**Question**\nWhich confirmation prompt should we display?\n\n**Answer**\nUse \"Delete draft?\".\n"
)


def _answered(board: Board, job_id: str, question: str, answer: str) -> str:
    board.post("901", _questions(question))
    board.queue.finish(job_id, owner="claude", handoff_comment_id="901")
    board.poll()
    assert board.workflow_state() == "waiting-max"
    board.post("902", _answers(answer), bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    return resumed


@pytest.mark.parametrize(
    ("question", "answer", "reask"),
    [
        (CACHE_QUESTION.split("\n", 1)[1] + RETENTION, "Use Cache A.\n", RETENTION),
        (CACHE_QUESTION.split("\n", 1)[1], PAIRED_EMPTY, CACHE_QUESTION.split("\n", 1)[1]),
        (
            DEFAULTED.format(first="Default: One week", second="- Four weeks"),
            "Use the default.\n",
            DEFAULTED.format(first="- One week", second="Default: Four weeks"),
        ),
        (COSTED.format(cost="$100"), "Yes.\n", COSTED.format(cost="$100,000")),
        (
            CACHE_QUESTION.split("\n", 1)[1],
            "Use Cache A.\n",
            UNTAGGED_RETENTION + CACHE_QUESTION.split("\n", 1)[1],
        ),
        (
            UNTAGGED_RETENTION + CACHE_QUESTION.split("\n", 1)[1],
            "Use Cache A.\n",
            UNTAGGED_RETENTION + CACHE_QUESTION.split("\n", 1)[1],
        ),
        (RESTATED.format(cost="$100"), "Yes.\n", RESTATED.format(cost="$100,000")),
        (PROMPT.format(last='  - "Delete draft?"\n'), PROMPT_ANSWER, PROMPT.format(last="")),
    ],
    ids=[
        "unanswered-sibling",
        "empty-paired-choice",
        "moved-default",
        "changed-cost",
        "added-untagged-question",
        "unanswered-untagged-question",
        "changed-restated-cost",
        "removed-question-mark-option",
    ],
)
def test_a_reask_without_an_attributable_answer_on_unchanged_terms_waits_on_max(
    tmp_path: Path, question: str, answer: str, reask: str
) -> None:
    board = Board(tmp_path)
    resumed = _answered(board, board.start("building"), question, answer).id

    _reask(board, resumed, _questions(reask))

    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "waiting-max"
    assert board.workflow_state() == "waiting-max"
    assert _counts(board)["reused"] == 0


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        (LISTED, orchestrate.answers_for([
            ("Which cache should we use?", "Cache A."),
            ("Which retention period should we use?", "1 week."),
        ]).split("\n", 1)[1]),
        (DEFAULTED.format(first="Default: One week", second="- Four weeks"), "Use the default.\n"),
        (COSTED.format(cost="$100"), "Yes.\n"),
        (RESTATED.format(cost="$100"), "Yes.\n"),
        (NESTED, "Use Cache A.\n"),
        (PROMPT.format(last='  - "Delete draft?"\n'), PROMPT_ANSWER),
    ],
    ids=[
        "listed-under-heading",
        "same-default",
        "same-cost",
        "same-restated-cost",
        "nested-options",
        "question-mark-option",
    ],
)
def test_a_fully_answered_reask_on_unchanged_terms_is_reused(
    tmp_path: Path, question: str, answer: str
) -> None:
    board = Board(tmp_path)
    resumed = _answered(board, board.start("building"), question, answer).id

    _reask(board, resumed, _questions(question))

    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "reused-decision"
    assert board.workflow_state() == "building"


def test_replaying_a_committed_reuse_keeps_its_one_runnable_step(tmp_path: Path, monkeypatch) -> None:
    board = Board(tmp_path)
    resumed = _answered_build(board)
    mark = board.dispatcher._mark_handled

    def skip_903(ticket, comment_id, outcome):
        if comment_id != "903":
            mark(ticket, comment_id, outcome)

    monkeypatch.setattr(board.dispatcher, "_mark_handled", skip_903)
    _reask(board, resumed)
    monkeypatch.setattr(board.dispatcher, "_mark_handled", mark)
    board.poll()

    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "reused-decision"
    assert board.workflow_state() == "building"
    step = board.queue.claim("claude")
    assert step is not None and step.request.source_comment_id == "903"


@pytest.mark.parametrize("ac", ["met", "unmet"])
def test_a_reused_step_keeps_its_plan(tmp_path: Path, ac: str) -> None:
    board = Board(tmp_path)
    planner = board.start("planning")
    board.post("800", PLAN.format(round=1, ac=ac))
    board.queue.finish(planner, owner="claude", handoff_comment_id="800")
    board.poll()
    nxt = board.queue.claim("claude")
    assert nxt is not None
    action = nxt.request.action
    first = _answered(board, nxt.id, CACHE_QUESTION.split("\n", 1)[1], "Use Cache A.\n")
    prior = json.loads(first.request.detail)
    _reask(board, first.id)

    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "reused-decision"
    again = board.queue.claim("claude")
    assert again is not None and again.request.action == action
    detail = json.loads(again.request.detail)
    for key in ("plan_text", "plan_round", "unmapped", "plan_mode"):
        assert detail.get(key) == prior.get(key), key
    assert detail.get("plan_text"), detail


DEFAULT_CACHE_ANSWER = (
    "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator state=building -->\n"
    "**Default wording** (Max 2026-12-14 3:04 PM ET)\n"
    "> Use Cache A.\n"
)
UNTAGGED_CACHE_QUESTION = (
    "- Should we use cache A or cache B?\n"
    "  - Cache A\n"
    "  - Cache B\n"
)
DEFAULTABLE_CACHE_QUESTION = (
    "- [default-able] Should we use cache A or cache B?\n"
    "  - Cache A\n"
    "  - Cache B\n"
)


def _auth_snapshot(board: Board) -> dict[str, object]:
    with board.queue.connect() as connection:
        return {
            "cap_extra": int(board.ticket_row()["cap_extra"]),
            "ship_holds": [
                tuple(row)
                for row in connection.execute(
                    "SELECT repo, ticket_id, head, approver, reasons, approve_comment_id "
                    "FROM ship_holds ORDER BY repo, ticket_id"
                ).fetchall()
            ],
            "engine_decisions": connection.execute(
                "SELECT count(*) FROM engine_decisions"
            ).fetchone()[0],
            "review_events": [
                (str(row["comment_id"]), str(row["outcome"]))
                for row in connection.execute(
                    "SELECT comment_id, outcome FROM review_events ORDER BY comment_id"
                ).fetchall()
            ],
        }


@pytest.mark.parametrize(
    "question",
    [CACHE_QUESTION.split("\n", 1)[1], UNTAGGED_CACHE_QUESTION],
    ids=["product", "untagged"],
)
def test_a_product_question_answered_by_default_is_escalated_to_max_not_reused(
    tmp_path: Path, question: str
) -> None:
    board = Board(tmp_path)
    first = board.start("building")
    board.post("901", _questions(question))
    board.queue.finish(first, owner="claude", handoff_comment_id="901")
    board.poll()
    assert board.workflow_state() == "waiting-max"

    board.post("902", DEFAULT_CACHE_ANSWER, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    before = _counts(board)

    _reask(board, resumed.id, _questions(question))

    assert board.workflow_state() == "waiting-max"
    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "waiting-max"
    assert _counts(board) == {**before, "clarify": before["clarify"] + 1}


def test_a_defaultable_question_answered_by_default_is_reused(tmp_path: Path) -> None:
    board = Board(tmp_path)
    first = board.start("building")
    board.post("901", _questions(DEFAULTABLE_CACHE_QUESTION))
    board.queue.finish(first, owner="claude", handoff_comment_id="901")
    board.poll()
    board.post("902", DEFAULT_CACHE_ANSWER, bot="grok")
    board.poll()
    resumed = board.queue.claim("claude")
    assert resumed is not None
    before = _counts(board)

    _reask(board, resumed.id, _questions(DEFAULTABLE_CACHE_QUESTION))

    assert board.workflow_state() == "building"
    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "reused-decision"
    assert _counts(board) == {**before, "reused": 1}


@pytest.mark.parametrize(
    ("files", "awaiting_ok"),
    [
        (("src/view/app.tsx",), False),
        (None, False),
        (("src/view/app.tsx",), True),
    ],
    ids=["blocking-hold", "unread-hold", "awaiting-ok"],
)
def test_a_held_ticket_never_reuses_a_decision(
    tmp_path: Path, files: tuple[str, ...] | None, awaiting_ok: bool
) -> None:
    board = Board(
        tmp_path,
        factory=hold_factory(approver="grok-login"),
        files=files,
    )
    resumed = _answered_build(board)
    if awaiting_ok:
        snapshot = board.snapshot()
        with board.queue.connect() as connection:
            connection.execute(
                "UPDATE ticket_state SET workflow_state = 'awaiting-ok' WHERE repo = ? AND ticket_id = ?",
                (snapshot.repo.lower(), snapshot.ticket_id),
            )
            connection.execute(
                """
                INSERT INTO ship_holds (
                    repo, ticket_id, head, approver, reasons, approve_comment_id, held_at
                ) VALUES (?, ?, ?, 'grok-login', 'paths', 'approve-1', ?)
                """,
                (snapshot.repo.lower(), snapshot.ticket_id, HEAD, board.now[0]),
            )
            connection.commit()
    before = _counts(board)
    auth_before = _auth_snapshot(board)

    _reask(board, resumed)

    assert board.workflow_state() == "waiting-max"
    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "waiting-max"
    assert _counts(board) == {**before, "clarify": before["clarify"] + 1}
    assert _auth_snapshot(board) == auth_before


def test_a_held_ticket_with_covering_ok_reuses_a_decision(tmp_path: Path) -> None:
    board = Board(
        tmp_path,
        factory=hold_factory(approver="grok-login"),
        files=("src/view/app.tsx",),
    )
    resumed = _answered_build(board)
    board.post("ok-1", OK.format(head=HEAD), bot="grok")
    board.poll()
    before = _counts(board)

    _reask(board, resumed)

    assert board.workflow_state() == "building"
    assert board.dispatcher._handled_outcome(board.snapshot(), "903") == "reused-decision"
    assert _counts(board) == {**before, "reused": 1}


@pytest.mark.parametrize(
    "mode",
    [
        "poll-twice-reuse",
        "poll-twice-escalate",
        "lost-handled-mark-escalate",
        "two-identical-comments-one-poll-reuse",
        "two-identical-comments-one-poll-escalate",
    ],
)
def test_a_duplicate_or_replayed_questions_event_makes_one_request_and_no_authorization(
    tmp_path: Path, monkeypatch, mode: str
) -> None:
    board = Board(tmp_path)
    is_reuse = mode.endswith("-reuse")
    if is_reuse:
        resumed = _answered_build(board)
        before_clarify = _counts(board)["clarify"]
        auth_before = _auth_snapshot(board)
        board.post("903", CACHE_REASK)
        if mode == "two-identical-comments-one-poll-reuse":
            board.post("904", CACHE_REASK)
        board.queue.finish(resumed, owner="claude", handoff_comment_id="903")
        board.poll()
        if mode == "poll-twice-reuse":
            board.poll()

        assert board.workflow_state() == "building"
        assert [row for row in board.rows("build") if row[0] == "queued"] == [("queued", 1)]
        assert _counts(board)["clarify"] == before_clarify
    else:
        build = board.start("building")
        auth_before = _auth_snapshot(board)
        if mode == "lost-handled-mark-escalate":
            mark = board.dispatcher._mark_handled

            def skip_903(t, comment_id, outcome):
                if comment_id != "903":
                    mark(t, comment_id, outcome)

            monkeypatch.setattr(board.dispatcher, "_mark_handled", skip_903)
        board.post("903", CACHE_QUESTION)
        if mode == "two-identical-comments-one-poll-escalate":
            board.post("904", CACHE_QUESTION)
        board.queue.finish(build, owner="claude", handoff_comment_id="903")
        board.poll()
        if mode == "lost-handled-mark-escalate":
            monkeypatch.setattr(board.dispatcher, "_mark_handled", mark)
            board.poll()
        elif mode == "poll-twice-escalate":
            board.poll()

        assert board.workflow_state() == "waiting-max"
        assert _counts(board)["clarify"] == 1
        snapshot = board.snapshot()
        with board.queue.connect() as connection:
            assert wait_brief.enqueue(connection, [snapshot], board.now[0]) == 1
            assert wait_brief.enqueue(connection, [snapshot], board.now[0] + 10) == 0
            briefs = connection.execute("SELECT count(*) FROM wait_briefs").fetchone()[0]
        assert briefs == 1

    auth_after = _auth_snapshot(board)
    assert auth_after["cap_extra"] == auth_before["cap_extra"]
    assert auth_after["ship_holds"] == []
    assert auth_after["engine_decisions"] == 0
    assert all(outcome == "reused-decision" for _, outcome in auth_after["review_events"])
