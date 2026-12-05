"""Tests for E3-1: pull-based universal orchestrator (`orch wait orchestrator`)."""

from __future__ import annotations

import io
import json
import re
import sqlite3
import threading
from pathlib import Path

import pytest

from lib import cli, eval_report, telemetry
from lib.dispatch.constants import GROK_WAKE_REASONS
from lib.dispatcher import Dispatcher, TrackedTicket
from lib.grok_delivery import PullDriverDelivery, wake_delivery
from lib.orch_yml import DriverInbox, Project, load_orch_yml
from lib.orchestrator_pull import (
    ORCHESTRATOR_BOT,
    OrchestratorUsage,
    ack_wake,
    claim_next,
    enqueue_pull_wake,
    finish_wake,
    heartbeat_wake,
    reclaim_expired,
    release_wake,
    wait_for_wake,
)
from lib.pricing import effective_cost_usd
from lib.pstack_pin import ROOT, verify_pin
from lib.queue import Job, JobRequest, SQLiteJobQueue
from tests.test_dispatcher import QUESTIONS, FakeReviewActions, factory
from tests.test_driver_inbox import FlakyGrok, make, wake
from tests.test_driver_wake import flags, poll
from tests.test_resume_plan import ResumeFlow
from tests.test_telemetry import _session as telemetry_session

REPO = "maxharris1/factory"
RUN_ID = re.compile(r"[0-9a-f]{32}")


def _make_job(
    queue: SQLiteJobQueue,
    *,
    action: str = "awaiting-ok",
    ticket_id: str = "42",
    source_comment_id: str = "c-1",
    head: str = "a" * 40,
    dedupe_key: str | None = None,
) -> Job:
    req = JobRequest(
        repo=REPO,
        ticket_id=ticket_id,
        action=action,
        recipient="grok",
        source_comment_id=source_comment_id,
        timeout_seconds=300,
        generation=1,
        attempt=1,
        head=head,
        detail=json.dumps({"link": f"https://github.com/{REPO}/pull/{ticket_id}", "outcome": action}),
    )
    job = queue.enqueue(req, dedupe_key=dedupe_key or f"wake:{ticket_id}:{action}:{source_comment_id}")
    assert job is not None
    return job


def _make_db(tmp_path: Path, now_val: float = 1000.0) -> tuple[Path, SQLiteJobQueue, list[float]]:
    clock = [now_val]
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: clock[0])
    Dispatcher(
        db,
        queue,
        trusted_logins={"github": {"maxharris1": {"grok-bot", "claude-bot", "codex-bot"}}},
        review_actions=FakeReviewActions(),
        grok_delivery=PullDriverDelivery(),
    )
    return db, queue, clock


def test_orch_yml_accepts_driver_pull_without_webhook_blocks(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\n"
        "driver: pull\n"
        "projects:\n"
        "  - repo: maxharris1/factory\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    assert findings == []
    assert config is not None
    assert config.driver == "pull"
    assert config.grok is None
    assert config.claude is None
    assert isinstance(wake_delivery(config), PullDriverDelivery)


def test_dispatcher_delivers_wakes_into_driver_inbox_under_pull_driver(tmp_path: Path) -> None:
    clock = [1000.0]
    db = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db, clock=lambda: clock[0])
    dispatcher = Dispatcher(
        db,
        queue,
        trusted_logins={"github": {"maxharris1": {"grok-bot", "claude-bot", "codex-bot"}}},
        review_actions=FakeReviewActions(),
        grok_delivery=PullDriverDelivery(),
        projects=(Project(repo=REPO),),
    )
    ticket = TrackedTicket(
        repo=REPO,
        ticket_id="77",
        factory=factory(ship="merge"),
        comments=(),
        current_head="a" * 40,
        ci={},
        risk="high",
        pr_number="77",
        ticket_url=f"https://github.com/{REPO}/pull/77",
    )
    dispatcher.wake_grok_once(
        ticket,
        reason="awaiting-ok",
        source_comment_id="v-1",
        detail=json.dumps({"link": ticket.ticket_url, "outcome": "awaiting-ok"}),
        head="a" * 40,
    )
    dispatcher._deliver_grok_jobs(set())

    claimed = claim_next(db, claimer="gemini-orch", lease_seconds=60, now=lambda: clock[0])
    assert claimed is not None
    assert claimed.wake["action"] == "awaiting-ok"
    assert claimed.wake["repo"] == REPO
    assert claimed.wake["ticket_id"] == "77"
    assert claimed.wake["logical_key"] == claimed.logical_key
    assert claimed.attempts == 1
    assert claim_next(db, claimer="other-orch", lease_seconds=60, now=lambda: clock[0]) is None


def test_redelivering_the_same_job_queues_one_wake(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path)
    job = _make_job(queue)
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk", now=clock[0])
        conn.commit()
    first = claim_next(db, claimer="orch-a", now=lambda: clock[0])
    assert first is not None
    assert finish_wake(db, job.id, lease_token=first.lease_token, now=lambda: clock[0])
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk", now=clock[0])
        conn.commit()
    assert claim_next(db, claimer="orch-b", now=lambda: clock[0]) is None


def test_a_legacy_inbox_row_becomes_claimable_after_switching_to_pull(tmp_path: Path) -> None:
    d, issue, _ = make(tmp_path, grok=FlakyGrok(failures=1))
    wake(d)
    d._deliver_grok_jobs(set())
    with sqlite3.connect(d.state_path) as conn:
        [(legacy_job,)] = conn.execute(
            "SELECT job_id FROM driver_inbox WHERE status = 'pending'"
        ).fetchall()
    restarted = Dispatcher(
        d.state_path,
        d.queue,
        trusted_logins=d.trusted_logins,
        review_actions=issue,
        grok_delivery=PullDriverDelivery(),
        projects=tuple(d.wake_routes.values()),
    )
    restarted.reconcile_jobs()
    claimed = claim_next(d.state_path, claimer="new-driver")
    assert claimed is not None
    assert claimed.job_id == legacy_job
    assert RUN_ID.fullmatch(claimed.run_id)


def test_pull_backstop_rewake_is_claimable_then_flags(tmp_path: Path) -> None:
    flow = ResumeFlow(tmp_path, enabled=True)
    flow.dispatcher.grok_delivery = PullDriverDelivery()
    flow.start_build(planned=False)
    flow.finish_with("10")
    assert flow.say("10", QUESTIONS, "claude-login") == "waiting-max"
    flow.dispatcher.reconcile_jobs()
    start = flow.now[0]
    first = claim_next(flow.queue.path, claimer="orch", now=lambda: start)
    assert first is not None
    assert finish_wake(flow.queue.path, first.job_id, lease_token=first.lease_token, now=lambda: start)
    poll(flow, start + 1200)
    second = claim_next(flow.queue.path, claimer="orch", now=lambda: flow.now[0])
    assert second is not None
    assert second.job_id != first.job_id
    assert second.logical_key == first.logical_key
    assert second.wake["attempt"] == 2
    for minutes in (40, 60, 120):
        poll(flow, start + minutes * 60)
    assert len(flags(flow)) == 1


def test_lease_expiry_requeues_and_rejects_stale_token(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=2000.0)
    job = _make_job(queue, action="capped")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-expire", now=clock[0])
        conn.commit()

    first = claim_next(db, claimer="crashed-orch", lease_seconds=30, now=lambda: clock[0])
    assert first is not None
    assert first.attempts == 1
    assert ack_wake(db, first.job_id, lease_token=first.lease_token, lease_seconds=30, now=lambda: clock[0]) is True

    # Heartbeat extends the lease while alive.
    clock[0] += 20.0
    assert heartbeat_wake(db, first.job_id, lease_token=first.lease_token, lease_seconds=30, now=lambda: clock[0]) is True
    # Still active at +25s -> second worker gets nothing.
    clock[0] += 25.0
    assert claim_next(db, claimer="backup-orch", lease_seconds=30, now=lambda: clock[0]) is None

    # Past lease expiry -> stale token fails, backup worker reclaims cleanly.
    clock[0] += 10.0
    assert ack_wake(db, first.job_id, lease_token=first.lease_token, lease_seconds=30, now=lambda: clock[0]) is False
    assert finish_wake(db, first.job_id, lease_token=first.lease_token, now=lambda: clock[0]) is False

    second = claim_next(db, claimer="backup-orch", lease_seconds=30, now=lambda: clock[0])
    assert second is not None
    assert second.job_id == first.job_id
    assert second.attempts == 2
    assert second.lease_token != first.lease_token

    # Old claimer still cannot hijack or finish the new lease.
    assert finish_wake(db, first.job_id, lease_token=first.lease_token, now=lambda: clock[0]) is False
    assert finish_wake(db, second.job_id, lease_token=second.lease_token, result="split", now=lambda: clock[0]) is True
    # Done wake is not reclaimed after time passes.
    clock[0] += 1000.0
    assert claim_next(db, claimer="third-orch", lease_seconds=30, now=lambda: clock[0]) is None


def test_release_and_broken_stdout_requeue_wake(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-release", now=clock[0])
        conn.commit()

    class BrokenOut:
        def write(self, _s: str) -> int:
            raise BrokenPipeError("stdout closed")

        def flush(self) -> None:
            pass

    with pytest.raises(Exception, match="released"):
        wait_for_wake(db, BrokenOut(), claimer="orch-1", once=True, now=lambda: clock[0])

    # Because stdout broke, wake was immediately released back to queued.
    buf = io.StringIO()
    claimed = wait_for_wake(db, buf, claimer="orch-2", once=True, now=lambda: clock[0])
    assert claimed is not None
    parsed = json.loads(buf.getvalue())
    assert parsed["job_id"] == job.id
    assert parsed["wake"]["action"] == "clarify"
    assert release_wake(db, claimed.job_id, lease_token=claimed.lease_token, now=lambda: clock[0]) is True

    reclaimed = claim_next(db, claimer="orch-3", now=lambda: clock[0])
    assert reclaimed is not None and reclaimed.job_id == job.id


def test_concurrent_claimers_only_one_wins(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path)
    job = _make_job(queue, action="blocked")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-race", now=clock[0])
        conn.commit()

    barrier = threading.Barrier(4)
    results: list[object] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        got = claim_next(db, claimer=f"orch-{idx}", now=lambda: clock[0])
        with lock:
            results.append(got)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0].job_id == job.id


def _attempt_rows(db: Path, job_id: str) -> list[sqlite3.Row]:
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM job_telemetry WHERE parent_job_id = ? ORDER BY started_at, rowid", (job_id,)
        ).fetchall()


def _telemetry_row(db: Path, job_id: str) -> dict[str, object] | None:
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM job_telemetry WHERE job_id = ?", (job_id,)).fetchone()
    return None if row is None else dict(row)


def _inbox_run_id(db: Path, job_id: str) -> str | None:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT telemetry_run_id FROM driver_inbox WHERE job_id = ?", (job_id,)).fetchone()[0]


def _spend(db: Path) -> tuple[float, float, float]:
    with sqlite3.connect(db) as conn:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return eval_report._spend_split(conn, tables, eval_report.MetricWindow())


def test_each_claim_records_its_own_attempt_row(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-runs", now=clock[0])
        conn.commit()
    usage = OrchestratorUsage(harness="claude", tokens_in=100, tokens_out=10, cost_usd=0.1)
    recorded: list[str] = []

    released = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert released is not None
    assert _inbox_run_id(db, job.id) == released.run_id
    clock[0] += 1
    assert finish_wake(
        db, job.id, lease_token=released.lease_token, release=True, usage=usage, now=lambda: clock[0]
    )
    recorded.append(released.run_id)
    assert _inbox_run_id(db, job.id) is None

    expired = claim_next(db, claimer="orch", lease_seconds=30, now=lambda: clock[0])
    assert expired is not None
    clock[0] += 31
    with queue.connect() as conn:
        assert reclaim_expired(conn, now=clock[0]) == 1
        conn.commit()
    assert _inbox_run_id(db, job.id) is None
    assert not finish_wake(db, job.id, lease_token=expired.lease_token, usage=usage, now=lambda: clock[0])

    finished = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert finished is not None
    clock[0] += 1
    assert finish_wake(db, job.id, lease_token=finished.lease_token, usage=usage, now=lambda: clock[0])
    recorded.append(finished.run_id)
    assert _inbox_run_id(db, job.id) == finished.run_id

    with queue.connect() as conn:
        conn.execute("DELETE FROM driver_inbox")
        enqueue_pull_wake(conn, job, "lk-runs", now=clock[0])
        conn.commit()
    fresh = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert fresh is not None
    assert fresh.attempts == 1
    clock[0] += 1
    assert finish_wake(db, job.id, lease_token=fresh.lease_token, usage=usage, now=lambda: clock[0])
    recorded.append(fresh.run_id)

    claims = [released.run_id, expired.run_id, finished.run_id, fresh.run_id]
    assert len(set(claims)) == len(claims)
    assert all(RUN_ID.fullmatch(run_id) for run_id in claims)
    rows = _attempt_rows(db, job.id)
    assert [r["job_id"] for r in rows] == recorded
    assert {r["bot"] for r in rows} == {ORCHESTRATOR_BOT}
    assert _telemetry_row(db, job.id) is None


def test_wake_accounting_never_writes_the_worker_row(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-worker", now=clock[0])
        conn.commit()
    _seed_legacy_telemetry_row(
        db, job.id, cost_usd=0.75, cost_estimated=0, tokens_unknown=0, tokens_in=900, tokens_out=90, bot="claude-bot"
    )
    worker = _telemetry_row(db, job.id)
    usage = OrchestratorUsage(harness="codex", tokens_in=100, tokens_out=10, cost_usd=1.0)

    for release in (True, False):
        wake = claim_next(db, claimer="orch", now=lambda: clock[0])
        assert wake is not None
        clock[0] += 1
        assert finish_wake(db, job.id, lease_token=wake.lease_token, release=release, usage=usage, now=lambda: clock[0])

    assert _telemetry_row(db, job.id) == worker
    assert len(_attempt_rows(db, job.id)) == 2


_EXPLICIT_USAGE = OrchestratorUsage(harness="claude", tokens_in=900, tokens_cached=100, tokens_out=90, cost_usd=1.5)
_PAID = {"type": "result", "subtype": "success", "total_cost_usd": 0.3, "usage": {"input_tokens": 500, "output_tokens": 50}}
_BLIND = {"type": "result", "subtype": "success"}


def _claimed_wake(tmp_path: Path):
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-both", now=clock[0])
        conn.commit()
    wake = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert wake is not None
    clock[0] += 1
    return db, job, wake, lambda: finish_wake(
        db, job.id, lease_token=wake.lease_token, usage=_EXPLICIT_USAGE, now=lambda: clock[0]
    )


def _session_write(tmp_path: Path, run_id: str, parent: str | None, event: dict, harness: str = "claude") -> None:
    session, _, _, messages = telemetry_session(tmp_path, harness=harness, job_id=run_id, parent_job_id=parent)
    session.consume(io.BytesIO((json.dumps(event) + "\n").encode()))
    session.finish(0)
    assert messages == []


@pytest.mark.parametrize("session_first", [True, False], ids=["session-first", "finish-first"])
@pytest.mark.parametrize(
    ("event", "expected"),
    [pytest.param(_PAID, (500, 0, 50, 0, 0.3, 0), id="parsed-known"),
     pytest.param(_BLIND, (900, 100, 90, 0, 1.5, 0), id="parsed-unknown")],
)
def test_finish_and_session_charge_one_attempt_once_in_either_order(
    tmp_path: Path, session_first: bool, event: dict, expected: tuple
) -> None:
    db, job, wake, finish = _claimed_wake(tmp_path)
    if session_first:
        _session_write(tmp_path, wake.run_id, job.id, event, harness="other")
    assert finish() is True
    if not session_first:
        _session_write(tmp_path, wake.run_id, job.id, event, harness="other")

    [row] = _attempt_rows(db, job.id)
    assert tuple(row[name] for name in telemetry.USAGE_COLUMNS) == expected
    assert row["harness"] == _EXPLICIT_USAGE.harness
    assert _spend(db)[0] == pytest.approx(expected[4])


@pytest.mark.parametrize("owner", ["other-wake", None], ids=["other-parent", "worker"])
def test_finish_leaves_a_row_another_parent_owns_untouched(tmp_path: Path, owner: str | None) -> None:
    db, _, wake, finish = _claimed_wake(tmp_path)
    _session_write(tmp_path, wake.run_id, owner, _PAID)
    before = _telemetry_row(db, wake.run_id)
    assert finish() is True
    assert _telemetry_row(db, wake.run_id) == before


def _account_totals(db: Path) -> list[dict[str, object]]:
    return json.loads(eval_report.render_metrics_json(eval_report.build_metrics(db)))["weekly_digest"]["account_totals"]


def _release_then_finish(db: Path, queue: SQLiteJobQueue, clock: list[float], job: Job) -> None:
    usage = OrchestratorUsage("codex", tokens_in=100, tokens_out=10, cost_usd=1.25)
    for release in (True, False):
        wake = claim_next(db, claimer="orch", now=lambda: clock[0])
        assert wake is not None
        clock[0] += 1
        assert finish_wake(db, job.id, lease_token=wake.lease_token, release=release, usage=usage, now=lambda: clock[0])


def test_account_totals_keep_every_attempt_of_a_wake(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-account", now=clock[0])
        conn.commit()

    _release_then_finish(db, queue, clock, job)

    assert _account_totals(db) == [
        dict(account="unknown", jobs=1, tokens_in=200, tokens_cached=0, tokens_out=20, shadow_usd=2.5)
    ]


def test_account_totals_count_a_worker_job_once_beside_its_attempts(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-worker-account", now=clock[0])
        conn.commit()
    _seed_legacy_telemetry_row(
        db, job.id, cost_usd=0.75, cost_estimated=0, tokens_unknown=0, tokens_in=900, tokens_out=90, bot="claude-bot"
    )
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE job_telemetry SET account = 'team-plan' WHERE job_id = ?", (job.id,))

    _release_then_finish(db, queue, clock, job)

    assert _account_totals(db) == [
        dict(account="team-plan", jobs=1, tokens_in=900, tokens_cached=0, tokens_out=90, shadow_usd=0.75),
        dict(account="unknown", jobs=0, tokens_in=200, tokens_cached=0, tokens_out=20, shadow_usd=2.5),
    ]


def test_pre_upgrade_claim_gets_a_run_id_at_finish(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-pre-upgrade", now=clock[0])
        conn.commit()
    wake = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert wake is not None
    with queue.connect() as conn:
        conn.execute("UPDATE driver_inbox SET telemetry_run_id = NULL")
        conn.commit()
    clock[0] += 1
    usage = OrchestratorUsage(harness="claude", tokens_in=100, tokens_out=10, cost_usd=0.1)
    assert finish_wake(db, job.id, lease_token=wake.lease_token, usage=usage, now=lambda: clock[0])

    [row] = _attempt_rows(db, job.id)
    assert RUN_ID.fullmatch(row["job_id"])
    assert row["parent_job_id"] == job.id


def test_finish_records_orchestrator_telemetry_and_weekly_eval_spend(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    claimed_job = queue.claim("grok")
    assert claimed_job is not None
    queue.finish(claimed_job.id, owner="grok", handoff_comment_id="pull:lk-tel")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-tel", now=clock[0])
        conn.commit()

    wake = claim_next(db, claimer="claude-orch", now=lambda: clock[0])
    assert wake is not None
    clock[0] += 12.5
    ok = finish_wake(
        db,
        wake.job_id,
        lease_token=wake.lease_token,
        result="answered",
        usage=OrchestratorUsage(
            harness="claude",
            repo=REPO,
            tokens_in=10_000,
            tokens_cached=4_000,
            tokens_out=1_500,
            cost_usd=0.42,
            turns=3,
        ),
        now=lambda: clock[0],
    )
    assert ok is True

    [row] = _attempt_rows(db, job.id)
    assert row["job_id"] == wake.run_id
    assert row["bot"] == ORCHESTRATOR_BOT
    assert row["harness"] == "claude"
    assert row["tokens_in"] == 10_000
    assert row["tokens_cached"] == 4_000
    assert row["tokens_out"] == 1_500
    assert row["cost_usd"] == pytest.approx(0.42)
    assert row["cost_estimated"] == 0
    assert row["tokens_unknown"] == 0

    productive, wasted, estimated = _spend(db)
    assert productive == pytest.approx(0.42)
    assert wasted == pytest.approx(0.0)
    assert estimated == 0.0


def test_spend_counts_every_released_and_finished_attempt(tmp_path: Path) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    assert queue.claim("grok") is not None
    queue.finish(job.id, owner="grok", handoff_comment_id="pull:lk-retry")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-retry", now=clock[0])
        conn.commit()
    attempts = [
        (OrchestratorUsage(harness="codex", tokens_in=100, tokens_out=10, cost_usd=1.0), True),
        (OrchestratorUsage(harness="codex", tokens_in=50_000, tokens_out=5_000), True),
        (OrchestratorUsage(harness="codex", tokens_in=200, tokens_out=20, cost_usd=2.0), False),
    ]
    for usage, release in attempts:
        wake = claim_next(db, claimer="orch", now=lambda: clock[0])
        assert wake is not None
        clock[0] += 1
        assert finish_wake(
            db, job.id, lease_token=wake.lease_token, release=release, usage=usage, now=lambda: clock[0]
        )
    unreported = effective_cost_usd("codex", None, tokens_in=50_000, tokens_cached=0, tokens_out=5_000)
    assert unreported is not None and unreported > 0

    rows = _attempt_rows(db, job.id)
    productive, wasted, estimated = _spend(db)
    assert len(rows) == 3
    assert sum(r["tokens_in"] for r in rows) == 50_300
    assert sum(r["tokens_out"] for r in rows) == 5_030
    assert sum(r["turns"] for r in rows) == 3
    assert [r["cost_estimated"] for r in rows].count(1) == 1
    assert productive == pytest.approx(round(3.0 + unreported, 4))
    assert wasted == 0.0
    assert estimated == pytest.approx(round(unreported, 4))


@pytest.mark.parametrize(
    ("usage", "expected_cost", "expected_estimated", "expected_unknown"),
    [
        pytest.param(
            OrchestratorUsage(harness="claude", tokens_in=10_000, tokens_out=1_000, cost_usd=0.42),
            0.42,
            0,
            0,
            id="reported-positive",
        ),
        pytest.param(
            OrchestratorUsage(harness="claude", tokens_in=10_000, tokens_out=1_000, cost_usd=0.0),
            0.0,
            0,
            0,
            id="reported-zero",
        ),
        pytest.param(
            OrchestratorUsage(harness="codex", tokens_in=1_000_000, tokens_cached=400_000, tokens_out=200_000),
            3.6,
            1,
            0,
            id="omitted-cost-estimated",
        ),
        pytest.param(
            OrchestratorUsage(
                harness="codex", tokens_in=1_000_000, tokens_cached=400_000, tokens_out=200_000, cost_usd=-1.0
            ),
            3.6,
            1,
            0,
            id="negative-cost-fallback",
        ),
        pytest.param(
            OrchestratorUsage(
                harness="codex", tokens_in=1_000_000, tokens_cached=400_000, tokens_out=200_000, cost_usd=float("nan")
            ),
            3.6,
            1,
            0,
            id="nan-cost-fallback",
        ),
        pytest.param(
            OrchestratorUsage(
                harness="codex", tokens_in=1_000_000, tokens_cached=400_000, tokens_out=200_000, cost_usd=float("inf")
            ),
            3.6,
            1,
            0,
            id="inf-cost-fallback",
        ),
        pytest.param(
            OrchestratorUsage(harness="claude"),
            None,
            None,
            1,
            id="unknown-tokens-no-cost",
        ),
        pytest.param(
            OrchestratorUsage(harness="claude", cost_usd=0.0),
            0.0,
            0,
            1,
            id="unknown-tokens-zero-cost",
        ),
        pytest.param(
            OrchestratorUsage(harness="claude", cost_usd=0.25),
            0.25,
            0,
            1,
            id="unknown-tokens-positive-cost",
        ),
        pytest.param(
            OrchestratorUsage(harness="claude", tokens_in=0, tokens_out=0),
            None,
            None,
            0,
            id="zero-tokens-no-cost",
        ),
        pytest.param(
            OrchestratorUsage(harness="grok", tokens_in=1_000_000, tokens_out=100_000),
            None,
            None,
            0,
            id="unpriced-harness",
        ),
    ],
)
def test_orchestrator_telemetry_single_attempt_cost_resolution(
    tmp_path: Path,
    usage: OrchestratorUsage,
    expected_cost: float | None,
    expected_estimated: int | None,
    expected_unknown: int,
) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-single", now=clock[0])
        conn.commit()
    wake = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert wake is not None
    clock[0] += 1.0
    assert finish_wake(db, job.id, lease_token=wake.lease_token, usage=usage, now=lambda: clock[0]) is True

    [row] = _attempt_rows(db, job.id)
    assert row["cost_usd"] == (None if expected_cost is None else pytest.approx(expected_cost))
    assert row["cost_estimated"] == expected_estimated
    assert row["tokens_unknown"] == expected_unknown


def _seed_legacy_telemetry_row(
    db: Path,
    job_id: str,
    *,
    cost_usd: float | None,
    cost_estimated: int | None,
    tokens_unknown: int | None,
    tokens_in: int = 0,
    tokens_cached: int = 0,
    tokens_out: int = 0,
    bot: str = ORCHESTRATOR_BOT,
) -> None:
    with sqlite3.connect(db) as conn:
        telemetry.ensure_table(conn)
        conn.execute(
            f"""
            INSERT INTO {telemetry.TABLE} (
                job_id, bot, harness, repo, started_at, updated_at, last_event_at,
                finished_at, elapsed_seconds, events, turns, tool_calls,
                files_touched, commands, test_runs, tests_passed, tests_failed,
                tokens_in, tokens_cached, tokens_out, cost_usd, exit_code,
                exit_reason, steps, tokens_unknown, cost_estimated
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                bot,
                "claude",
                REPO,
                1_800_000_000.0,
                1_800_000_000.0,
                1_800_000_000.0,
                1_800_000_000.0,
                1.0,
                1,
                1,
                "{}",
                0,
                0,
                0,
                None,
                None,
                tokens_in,
                tokens_cached,
                tokens_out,
                cost_usd,
                0,
                "done",
                "[]",
                tokens_unknown,
                cost_estimated,
            ),
        )
        conn.commit()


_U_NULL = OrchestratorUsage(harness="claude")
_U_REP_1 = OrchestratorUsage(harness="claude", tokens_in=10_000, tokens_out=1_000, cost_usd=1.0)
_U_REP_2 = OrchestratorUsage(harness="claude", tokens_in=10_000, tokens_out=1_000, cost_usd=2.0)
_U_EST_1 = OrchestratorUsage(harness="claude", tokens_in=1_000_000, tokens_out=0)
_U_EST_2 = OrchestratorUsage(harness="codex", tokens_in=1_000_000, tokens_out=0)


@pytest.mark.parametrize(
    ("first", "second", "expected_productive", "expected_estimated"),
    [
        pytest.param(_U_NULL, _U_NULL, 0.0, 0.0, id="null-plus-null"),
        pytest.param(_U_NULL, _U_REP_2, 2.0, 0.0, id="null-plus-reported"),
        pytest.param(_U_NULL, _U_EST_2, 2.5, 2.5, id="null-plus-estimated"),
        pytest.param(_U_REP_1, _U_NULL, 1.0, 0.0, id="reported-plus-null"),
        pytest.param(_U_REP_1, _U_REP_2, 3.0, 0.0, id="reported-plus-reported"),
        pytest.param(_U_REP_1, _U_EST_2, 3.5, 2.5, id="reported-plus-estimated"),
        pytest.param(_U_EST_1, _U_NULL, 3.0, 3.0, id="estimated-plus-null"),
        pytest.param(_U_EST_1, _U_REP_2, 5.0, 3.0, id="estimated-plus-reported"),
        pytest.param(_U_EST_1, _U_EST_2, 5.5, 5.5, id="estimated-plus-estimated"),
        pytest.param("legacy", _U_NULL, 1.25, 0.0, id="legacy-plus-null"),
        pytest.param("legacy", _U_REP_2, 3.25, 0.0, id="legacy-plus-reported"),
        pytest.param("legacy", _U_EST_2, 3.75, 2.5, id="legacy-plus-estimated"),
    ],
)
def test_orchestrator_telemetry_cost_estimated_aggregate_matrix(
    tmp_path: Path,
    first: OrchestratorUsage | str,
    second: OrchestratorUsage,
    expected_productive: float,
    expected_estimated: float,
) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-merge", now=clock[0])
        conn.commit()

    if first == "legacy":
        _seed_legacy_telemetry_row(db, job.id, cost_usd=1.25, cost_estimated=None, tokens_unknown=0)
        legacy = _telemetry_row(db, job.id)
    else:
        assert isinstance(first, OrchestratorUsage)
        wake = claim_next(db, claimer="orch", now=lambda: clock[0])
        assert wake is not None
        clock[0] += 1.0
        assert finish_wake(db, job.id, lease_token=wake.lease_token, release=True, usage=first, now=lambda: clock[0])

    wake = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert wake is not None
    clock[0] += 1.0
    assert finish_wake(db, job.id, lease_token=wake.lease_token, release=False, usage=second, now=lambda: clock[0])

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM job_telemetry").fetchone()[0] == 2
    productive, wasted, estimated = _spend(db)
    assert productive == pytest.approx(expected_productive)
    assert wasted == 0.0
    assert estimated == pytest.approx(expected_estimated)
    if first == "legacy":
        assert _telemetry_row(db, job.id) == legacy


@pytest.mark.parametrize(
    ("legacy_tokens", "incoming", "expected_unknown"),
    [
        pytest.param(
            (0, 0, 0),
            OrchestratorUsage(harness="claude", tokens_in=0, tokens_out=0),
            0,
            id="legacy-zero-plus-known",
        ),
        pytest.param(
            (0, 0, 0),
            OrchestratorUsage(harness="claude"),
            1,
            id="legacy-zero-plus-unknown",
        ),
        pytest.param(
            (500, 0, 0),
            OrchestratorUsage(harness="claude", tokens_in=0, tokens_out=0),
            0,
            id="legacy-positive-plus-known",
        ),
        pytest.param(
            (500, 0, 0),
            OrchestratorUsage(harness="claude"),
            1,
            id="legacy-positive-plus-unknown",
        ),
    ],
)
def test_orchestrator_telemetry_legacy_tokens_unknown_untouched(
    tmp_path: Path,
    legacy_tokens: tuple[int, int, int],
    incoming: OrchestratorUsage,
    expected_unknown: int,
) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=1_800_000_000.0)
    job = _make_job(queue, action="clarify")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, job, "lk-legacy-unknown", now=clock[0])
        conn.commit()
    t_in, t_cached, t_out = legacy_tokens
    _seed_legacy_telemetry_row(
        db,
        job.id,
        cost_usd=None,
        cost_estimated=None,
        tokens_unknown=None,
        tokens_in=t_in,
        tokens_cached=t_cached,
        tokens_out=t_out,
    )

    wake = claim_next(db, claimer="orch", now=lambda: clock[0])
    assert wake is not None
    clock[0] += 1.0
    assert finish_wake(db, job.id, lease_token=wake.lease_token, usage=incoming, now=lambda: clock[0])

    assert _telemetry_row(db, job.id)["tokens_unknown"] is None
    [attempt] = _attempt_rows(db, job.id)
    assert attempt["tokens_unknown"] == expected_unknown


def test_cli_wait_orchestrator_and_lifecycle_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db, queue, clock = _make_db(tmp_path)
    # Empty inbox with --once prints nothing and exits 0.
    assert cli.main(["wait", "orchestrator", "--db", str(db), "--once"]) == 0
    assert capsys.readouterr().out == ""

    job = _make_job(queue, action="awaiting-ok")
    with queue.connect() as conn:
        enqueue_pull_wake(
            conn,
            job,
            "lk-cli",
            now=clock[0],
            inbox=DriverInbox(REPO, 99),
            body="mirror body",
        )
        conn.commit()

    assert cli.main(["wait", "orchestrator", "--db", str(db), "--claimer", "codex-orch", "--once"]) == 0
    out = capsys.readouterr().out
    claimed = json.loads(out)
    job_id = claimed["job_id"]
    token = claimed["lease_token"]

    assert cli.main(["orchestrator", "ack", job_id, "--token", token, "--db", str(db)]) == 0
    assert cli.main(["orchestrator", "heartbeat", job_id, "--token", token, "--db", str(db)]) == 0
    assert (
        cli.main(
            [
                "orchestrator",
                "finish",
                job_id,
                "--token",
                token,
                "--harness",
                "codex",
                "--tokens-in",
                "5000",
                "--tokens-out",
                "800",
                "--cost-usd",
                "0.11",
                "--result",
                "notified-max",
                "--db",
                str(db),
            ]
        )
        == 0
    )
    # Second finish on completed wake fails cleanly with exit 1.
    assert cli.main(["orchestrator", "finish", job_id, "--token", token, "--db", str(db)]) == 1


def test_orchestrator_skill_pinned_and_matches_full_wake_table() -> None:
    assert verify_pin(ROOT) == []
    skill_path = ROOT / "skills" / "factory" / "orchestrator" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    table_actions = set(re.findall(r"^\|\s*`([^`]+)`\s*\|", text, re.MULTILINE))
    assert set(GROK_WAKE_REASONS) <= table_actions
    assert "clarify" in table_actions
    assert "repeat-block" in table_actions
    assert "criterion-unsatisfiable" in table_actions
    signin = next(line for line in text.splitlines() if line.startswith("| `account-signin` |"))
    for phrase in ("`<account>@<device>`", "Tell Max once", "arrive together", "Settings",
                   "Never run a login or copy one from another device"):
        assert phrase in signin
    unreachable = next(line for line in text.splitlines() if line.startswith("| `device-unreachable` |"))
    for phrase in ("`ssh@<device>`", "Tell Max once", "fix SSH", "Never run ssh"):
        assert phrase in unreachable
    disk = next(line for line in text.splitlines() if line.startswith("| `disk-usage-high` |"))
    for phrase in ("`disk@<host>`", "`ORCH_DISK_ALERT_GIB`", "one wake a day", "Tell Max once", "Never delete files"):
        assert phrase in disk
    maint = next(line for line in text.splitlines() if line.startswith("| `maint-weekly-failed` |"))
    for phrase in ("`maint-weekly`", "db-backup", "One wake per run", "Tell Max once", "`wsl --shutdown`"):
        assert phrase in maint
    passed = next(line for line in text.splitlines() if line.startswith("| `passed-to-driver` |"))
    for phrase in ("`subject`", "`state`", "`why`", "`comment_id`", "`note`", "`by`", "`detail.note`", "normal handoffs"):
        assert phrase in passed

    fault = next(line for line in text.splitlines() if line.startswith("| `fault-to-driver` |"))
    for phrase in ("`fault`", "`device`", "`text`", "`log`", "`by`", "`detail`",
                   "redacted", "40", "Diagnose the fault"):
        assert phrase in fault

    unit = ROOT / "deploy" / "orch-orchestrator.service"
    assert unit.is_file()
    unit_text = unit.read_text(encoding="utf-8")
    assert "orch wait orchestrator" in unit_text
    assert "Restart=always" in unit_text


def test_stopped_ticket_claimed_stuck_wake_not_reclaimed_after_expiry_or_release(
    tmp_path: Path,
) -> None:
    db, queue, clock = _make_db(tmp_path, now_val=2000.0)

    build_expiry = queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id="42",
            action="build",
            recipient="claude",
            source_comment_id="go-42",
            timeout_seconds=300,
        ),
        dedupe_key="build:42",
    )
    running_expiry = queue.claim("claude")
    assert running_expiry is not None and running_expiry.id == build_expiry.id
    stuck_expiry = _make_job(queue, action="stuck", ticket_id="42", source_comment_id="stuck-42")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, stuck_expiry, "lk-stuck-42", now=clock[0])
        conn.commit()
    claimed_expiry = claim_next(db, claimer="orch-a", lease_seconds=30, now=lambda: clock[0])
    assert claimed_expiry is not None and claimed_expiry.job_id == stuck_expiry.id

    assert queue.stop(running_expiry.id, actor="max").outcome == "stopped"
    clock[0] += 60.0
    assert claim_next(db, claimer="orch-b", lease_seconds=30, now=lambda: clock[0]) is None
    with sqlite3.connect(db) as conn:
        remaining = conn.execute(
            "SELECT job_id FROM driver_inbox WHERE job_id = ?",
            (stuck_expiry.id,),
        ).fetchall()
    assert remaining == []

    build_release = queue.enqueue(
        JobRequest(
            repo=REPO,
            ticket_id="43",
            action="build",
            recipient="claude",
            source_comment_id="go-43",
            timeout_seconds=300,
        ),
        dedupe_key="build:43",
    )
    running_release = queue.claim("claude")
    assert running_release is not None and running_release.id == build_release.id
    stuck_release = _make_job(queue, action="stuck", ticket_id="43", source_comment_id="stuck-43")
    with queue.connect() as conn:
        enqueue_pull_wake(conn, stuck_release, "lk-stuck-43", now=clock[0])
        conn.commit()
    claimed_release = claim_next(db, claimer="orch-a", lease_seconds=30, now=lambda: clock[0])
    assert claimed_release is not None and claimed_release.job_id == stuck_release.id

    assert queue.stop(running_release.id, actor="max").outcome == "stopped"
    assert (
        release_wake(
            db,
            claimed_release.job_id,
            lease_token=claimed_release.lease_token,
            now=lambda: clock[0],
        )
        is True
    )
    assert claim_next(db, claimer="orch-b", lease_seconds=30, now=lambda: clock[0]) is None
    with sqlite3.connect(db) as conn:
        remaining = conn.execute(
            "SELECT job_id FROM driver_inbox WHERE job_id = ?",
            (stuck_release.id,),
        ).fetchall()
    assert remaining == []
