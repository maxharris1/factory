import dataclasses
import inspect
import json
import sqlite3
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from lib import cli, dashboard, job_detail
from lib.device_pool import DevicePool
from lib.dispatch.constants import _UNVERIFIED_HANDOFF
from lib.dispatch.schema import StateSchema
from lib.dispatcher import Dispatcher
from lib.handoff import STATES as WORKFLOW_STATES
from lib.machines_yml import Device, MachinesConfig
from lib import queue as queue_module
from lib.queue import JobRequest, QueueError, SQLiteJobQueue
from lib.wait import open_queue


def make_queue(path: Path, now: list[float]) -> SQLiteJobQueue:
    return SQLiteJobQueue(path, clock=lambda: now[0])


def request(
    *,
    action: str = "build",
    recipient: str = "claude",
    attempt: int = 1,
) -> JobRequest:
    return JobRequest(
        repo="owner/repo",
        ticket_id="42",
        action=action,
        recipient=recipient,
        source_comment_id="comment-1",
        timeout_seconds=5400,
        attempt=attempt,
    )


class _SingleRow:
    def __init__(self, row: sqlite3.Row | None):
        self.row = row

    def fetchone(self) -> sqlite3.Row | None:
        return self.row


class _InterleavingConnection(sqlite3.Connection):
    """Runs `interleave` at one point inside a queue operation.

    The hook points match SQL text: before `BEGIN IMMEDIATE`, and after a
    `SELECT * FROM jobs WHERE id = ?` read outside a transaction. Rewording
    either statement in lib/queue.py silently skips the interleave, so
    test_finish_races_t6_timeout_threaded backs these tests with a real race.
    """

    interleave: Callable[[], None] | None = None

    def execute(self, sql: str, parameters=()):
        if self.interleave is not None and sql == "BEGIN IMMEDIATE":
            interleave = self.interleave
            self.interleave = None
            interleave()
        cursor = super().execute(sql, parameters)
        if (
            self.interleave is not None
            and not self.in_transaction
            and sql.strip().startswith("SELECT * FROM jobs WHERE id = ?")
        ):
            row = cursor.fetchone()
            interleave = self.interleave
            self.interleave = None
            interleave()
            return _SingleRow(row)
        return cursor


class _InterleavingQueue(SQLiteJobQueue):
    interleave: Callable[[], None] | None = None

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            factory=_InterleavingConnection,
        )
        connection.row_factory = sqlite3.Row
        connection.interleave = self.interleave
        return connection


def test_queue_contract_is_durable_and_deduplicates_enqueue(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    first_queue = make_queue(path, now)
    first = first_queue.enqueue(request(), dedupe_key="t1:42")
    now[0] = 20
    duplicate = first_queue.enqueue(request(), dedupe_key="t1:42")
    restarted_queue = make_queue(path, now)
    now[0] = 30
    claimed = restarted_queue.claim("claude")

    assert duplicate.id == first.id
    assert claimed is not None
    assert claimed.id == first.id
    assert claimed.state == "running"
    assert claimed.last_activity_at == 30
    assert restarted_queue.claim("claude") is None


def test_claim_only_returns_jobs_for_the_requested_recipient(tmp_path: Path) -> None:
    now = [10.0]
    queue = make_queue(tmp_path / "queue.sqlite3", now)
    queue.enqueue(
        request(action="review", recipient="codex"),
        dedupe_key="review",
    )

    now[0] = 20
    assert queue.claim("claude") is None
    claimed = queue.claim("codex")
    assert claimed is not None
    assert claimed.request.action == "review"


def test_heartbeat_and_successful_finish_record_the_handoff(tmp_path: Path) -> None:
    now = [10.0]
    queue = make_queue(tmp_path / "queue.sqlite3", now)
    queued = queue.enqueue(request(), dedupe_key="build")
    now[0] = 20
    running = queue.claim("claude")
    assert running is not None

    now[0] = 30
    heartbeat = queue.heartbeat(running.id, owner="claude")
    now[0] = 40
    finished = queue.finish(
        running.id,
        owner="claude",
        handoff_comment_id="handoff-9",
    )
    now[0] = 50
    repeated = queue.finish(
        running.id,
        owner="claude",
        handoff_comment_id="handoff-9",
    )

    assert queued.id == heartbeat.id
    assert heartbeat.last_activity_at == 30
    assert finished.state == "done"
    assert finished.handoff_comment_id == "handoff-9"
    assert repeated == finished
    assert queue.unhandled_failures() == ()


def test_finish_without_handoff_exposes_one_t6_failure(tmp_path: Path) -> None:
    now = [10.0]
    queue = make_queue(tmp_path / "queue.sqlite3", now)
    queue.enqueue(request(), dedupe_key="build")
    now[0] = 20
    running = queue.claim("claude")
    assert running is not None

    now[0] = 30
    failed = queue.finish(running.id, owner="claude", handoff_comment_id=None)
    assert failed.state == "failed"
    assert queue.unhandled_failures() == (failed,)

    queue.mark_failure_handled(failed.id)
    assert queue.unhandled_failures() == ()
    with pytest.raises(QueueError, match="already handled"):
        queue.mark_failure_handled(failed.id)


def test_finish_refuses_the_wrong_owner(tmp_path: Path) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [10.0])
    queue.enqueue(request(), dedupe_key="build")
    running = queue.claim("claude")
    assert running is not None

    with pytest.raises(QueueError, match="belongs to claude, not codex"):
        queue.finish(
            running.id,
            owner="codex",
            handoff_comment_id="handoff-9",
        )

    assert queue.outstanding() == (running,)


def test_release_returns_only_the_owners_running_job_to_queued(
    tmp_path: Path,
) -> None:
    now = [10.0]
    queue = make_queue(tmp_path / "queue.sqlite3", now)
    queued = queue.enqueue(request(), dedupe_key="build")
    running = queue.claim("claude")
    assert running is not None

    with pytest.raises(QueueError, match="belongs to claude, not codex"):
        queue.release(running.id, owner="codex")
    now[0] = 20
    released = queue.release(running.id, owner="claude")

    assert released.id == queued.id
    assert released.state == "queued"
    assert released.created_at == 10
    with pytest.raises(QueueError, match="running"):
        queue.release(running.id, owner="claude")


def test_finish_does_not_overwrite_a_t6_timeout_or_duplicate_its_retry(
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    queue.enqueue(request(), dedupe_key="build")
    running = queue.claim("claude")
    assert running is not None
    dispatcher = Dispatcher(
        path,
        queue,
        trusted_logins={
            "github": {"grok-bot": {"grok"}},
            "linear": {},
        },
        review_actions=Mock(),
        grok_delivery=Mock(),
    )
    finishing_queue = _InterleavingQueue(path, clock=lambda: now[0])

    def time_out_and_retry() -> None:
        now[0] = 20
        assert queue.mark_timed_out(running) is True
        dispatcher.reconcile_jobs()

    finishing_queue.interleave = time_out_and_retry
    with pytest.raises(QueueError, match="running"):
        finishing_queue.finish(
            running.id,
            owner="claude",
            handoff_comment_id="handoff-9",
        )

    with queue.connect() as connection:
        original = connection.execute(
            "SELECT state FROM jobs WHERE id = ?",
            (running.id,),
        ).fetchone()
        retries = connection.execute(
            "SELECT id FROM jobs WHERE attempt = 2",
        ).fetchall()
    assert original is not None
    assert original["state"] == "failed"
    assert len(retries) == 1


def test_timed_out_update_fails_closed_after_a_concurrent_heartbeat(
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    queue.enqueue(request(), dedupe_key="build")
    now[0] = 20
    stale = queue.claim("claude")
    assert stale is not None
    now[0] = 30
    make_queue(path, now).heartbeat(stale.id, owner="claude")

    now[0] = 40
    assert queue.mark_timed_out(stale) is False
    current = queue.outstanding()
    assert len(current) == 1
    assert current[0].last_activity_at == 30


@pytest.mark.parametrize(
    "invalid",
    [
        request(action="merge"),
        request(recipient="unknown"),
        request(attempt=3),
    ],
)
def test_queue_refuses_invalid_jobs(tmp_path: Path, invalid: JobRequest) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [10.0])
    with pytest.raises(QueueError):
        queue.enqueue(invalid, dedupe_key="invalid")


@pytest.mark.parametrize(
    "action,attempt,recovery,accepted",
    [
        ("qa", 3, True, True),
        ("qa", 3, False, False),
        ("build", 3, True, False),
        ("qa", 4, True, False),
        ("qa", 0, True, False),
    ],
)
def test_queue_allows_attempt_3_only_for_a_qa_recovery(
    tmp_path: Path, action: str, attempt: int, recovery: bool, accepted: bool
) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [10.0])
    job_request = request(action=action, recipient="qa" if action == "qa" else "claude", attempt=attempt)
    with queue.connect() as connection:
        if accepted:
            job = queue.enqueue_in_transaction(connection, job_request, dedupe_key="recover", recovery=recovery)
            assert job.request.attempt == attempt
        else:
            with pytest.raises(QueueError):
                queue.enqueue_in_transaction(connection, job_request, dedupe_key="recover", recovery=recovery)


def test_concurrent_claim_dispatches_one_job_once(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    queue.enqueue(request(), dedupe_key="build")
    source = inspect.getsource(SQLiteJobQueue.claim)
    assert 'execute("BEGIN IMMEDIATE")' in source

    def claim() -> str | None:
        job = make_queue(path, now).claim("claude")
        return job.id if job is not None else None

    with ThreadPoolExecutor(max_workers=16) as executor:
        claimed = list(executor.map(lambda _index: claim(), range(32)))

    assert len([job_id for job_id in claimed if job_id is not None]) == 1


@pytest.mark.parametrize("contents", [b"", b"not a sqlite database"])
def test_queue_refuses_empty_or_garbage_database(
    tmp_path: Path,
    contents: bytes,
) -> None:
    path = tmp_path / "d.db"
    path.write_bytes(contents)

    with pytest.raises(QueueError, match="database file"):
        make_queue(path, [10.0])

    assert path.read_bytes() == contents


# --- #108 Unit 1: cancel (#66) ------------------------------------------------


def _dispatcher_queue(tmp_path: Path, now: list[float]) -> SQLiteJobQueue:
    from tests.test_dispatcher import setup

    return setup(tmp_path, now)[1]


def test_cancel_moves_a_queued_job_to_cancelled_with_an_event(tmp_path: Path) -> None:
    now = [100.0]
    queue = _dispatcher_queue(tmp_path, now)
    job = queue.enqueue(request(), dedupe_key="k")
    now[0] = 150.0

    cancelled = queue.cancel(job.id, "operator")

    assert (cancelled.state, cancelled.finished_at) == ("cancelled", 150.0)
    with queue.connect() as connection:
        events = connection.execute(
            "SELECT event, detail FROM job_events WHERE job_id = ?", (job.id,)
        ).fetchall()
    assert [tuple(row) for row in events] == [("cancelled", "operator")]


@pytest.mark.parametrize("finish", ["running", "done", "failed"])
def test_cancel_refuses_a_job_that_is_not_queued(tmp_path: Path, finish: str) -> None:
    queue = _dispatcher_queue(tmp_path, [100.0])
    job = queue.enqueue(request(), dedupe_key="k")
    assert queue.claim("claude") is not None
    if finish != "running":
        queue.finish(
            job.id, owner="claude", handoff_comment_id="h" if finish == "done" else None
        )

    with pytest.raises(QueueError, match="only a queued job"):
        queue.cancel(job.id, "operator")
    with queue.connect() as connection:
        row = connection.execute("SELECT state FROM jobs WHERE id = ?", (job.id,)).fetchone()
        events = connection.execute(
            "SELECT COUNT(*) FROM job_events WHERE event = 'cancelled'"
        ).fetchone()[0]
    assert (row["state"], events) == (finish, 0)


def test_cancel_refuses_an_unknown_job(tmp_path: Path) -> None:
    queue = _dispatcher_queue(tmp_path, [100.0])
    with pytest.raises(QueueError, match="unknown job"):
        queue.cancel("missing", "operator")


def test_cancelled_job_is_never_retried(tmp_path: Path) -> None:
    queue = _dispatcher_queue(tmp_path, [100.0])
    job = queue.enqueue(request(), dedupe_key="k")
    queue.cancel(job.id, "operator")

    assert queue.outstanding() == ()
    assert queue.unhandled_failures() == ()
    assert queue.claim("claude") is None
    again = queue.enqueue(request(), dedupe_key="k")
    assert (again.id, again.state) == (job.id, "cancelled")


def _dispatcher(path: Path, queue: SQLiteJobQueue) -> Dispatcher:
    return Dispatcher(
        path,
        queue,
        trusted_logins={"github": {"grok-bot": {"grok"}}, "linear": {}},
        review_actions=Mock(),
        grok_delivery=Mock(),
    )


def test_finish_with_a_different_handoff_is_refused(tmp_path: Path) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [10.0])
    queue.enqueue(request(), dedupe_key="build")
    running = queue.claim("claude")
    assert running is not None
    first = queue.finish(running.id, owner="claude", handoff_comment_id="handoff-9")

    with pytest.raises(QueueError, match="running"):
        queue.finish(running.id, owner="claude", handoff_comment_id="handoff-10")
    with pytest.raises(QueueError, match="running"):
        queue.finish(running.id, owner="claude", handoff_comment_id=None)

    with queue.connect() as connection:
        row = connection.execute(
            "SELECT state, handoff_comment_id FROM jobs WHERE id = ?", (first.id,)
        ).fetchone()
    assert (row["state"], row["handoff_comment_id"]) == ("done", "handoff-9")


def test_heartbeat_refuses_the_wrong_owner(tmp_path: Path) -> None:
    now = [10.0]
    queue = make_queue(tmp_path / "queue.sqlite3", now)
    queue.enqueue(request(), dedupe_key="build")
    now[0] = 20
    running = queue.claim("claude")
    assert running is not None

    now[0] = 30
    with pytest.raises(QueueError, match="belongs to claude, not codex"):
        queue.heartbeat(running.id, owner="codex")

    assert queue.outstanding()[0].last_activity_at == 20


@pytest.mark.parametrize("operation", ["release", "heartbeat", "finish"])
def test_queue_ops_refuse_an_unknown_owner(tmp_path: Path, operation: str) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [10.0])
    queue.enqueue(request(recipient="grok"), dedupe_key="wake")
    running = queue.claim("grok")
    assert running is not None
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET recipient = 'grok-bot'")
    calls = {
        "release": lambda: queue.release(running.id, owner="grok-bot"),
        "heartbeat": lambda: queue.heartbeat(running.id, owner="grok-bot"),
        "finish": lambda: queue.finish(
            running.id, owner="grok-bot", handoff_comment_id="handoff-9"
        ),
    }

    with pytest.raises(QueueError, match="unknown owner 'grok-bot'"):
        calls[operation]()

    assert [(job.state, job.last_activity_at) for job in queue.outstanding()] == [
        ("running", 10.0)
    ]


def test_finish_races_t6_timeout_threaded(tmp_path: Path) -> None:
    for round_index in range(50):
        path = tmp_path / f"round-{round_index}.sqlite3"
        queue = SQLiteJobQueue(path, clock=lambda: 10.0)
        queue.enqueue(request(), dedupe_key="build")
        running = queue.claim("claude")
        assert running is not None
        dispatcher = _dispatcher(path, queue)
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def finish() -> None:
            finisher = SQLiteJobQueue(path, clock=lambda: 10.0)
            barrier.wait()
            try:
                finisher.finish(running.id, owner="claude", handoff_comment_id="handoff-9")
            except QueueError:
                pass
            except BaseException as exc:
                errors.append(exc)

        def time_out() -> None:
            barrier.wait()
            try:
                queue.mark_timed_out(running)
                dispatcher.reconcile_jobs()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=finish), threading.Thread(target=time_out)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert errors == []
        with queue.connect() as connection:
            state = connection.execute(
                "SELECT state FROM jobs WHERE id = ?", (running.id,)
            ).fetchone()["state"]
            retries = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE attempt = 2"
            ).fetchone()[0]
        assert (state, retries) in {("done", 0), ("failed", 1)}


def test_claim_refuses_a_row_that_is_no_longer_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [10.0])
    queue.enqueue(request(), dedupe_key="build")
    running = queue.claim("claude")
    assert running is not None

    def stale_order(
        connection: sqlite3.Connection, recipient: str, *, now: float, checked_pins: object
    ) -> list[queue_module.Candidate]:
        return [
            queue_module.Candidate(
                running.id, running.request.repo, running.request.ticket_id,
                running.request.action, running.created_at, resume=False,
            )
        ]

    monkeypatch.setattr(queue_module, "claim_order", stale_order)
    with pytest.raises(QueueError, match="no longer queued"):
        queue.claim("claude")


def test_queued_timeout_fails_closed_after_a_same_tick_claim(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    queue.enqueue(request(), dedupe_key="build")
    (stale,) = queue.outstanding()
    assert stale.state == "queued"
    running = make_queue(path, now).claim("claude")
    assert running is not None
    assert running.last_activity_at == stale.last_activity_at

    assert queue.mark_timed_out(stale) is False
    assert [job.state for job in queue.outstanding()] == ["running"]


def _bulky_detail(size: int = 100_000) -> str:
    return json.dumps(
        {
            "evidence": {"criteria": {"text": "c" * size}},
            "instruction": "failed: pytest",
            "plan_text": "Plan.",
            "resume": True,
            "round": "2/3",
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _raw_detail(path: Path, job_id: str) -> str:
    with sqlite3.connect(path) as connection:
        return connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]


def test_bulky_detail_keys_live_in_a_file_and_claim_returns_the_full_detail(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    queue = make_queue(path, [10.0])
    detail = _bulky_detail()
    job = queue.enqueue(replace(request(), detail=detail), dedupe_key="build")

    raw = _raw_detail(path, job.id)
    assert len(raw) < 4096
    assert json.loads(raw) == {
        "resume": True,
        "round": "2/3",
        "spilled": ["evidence", "instruction", "plan_text"],
    }
    assert (tmp_path / "job-detail" / f"{job.id}.json").is_file()
    assert job.request.detail == detail
    claimed = queue.claim("claude")
    assert claimed is not None and claimed.request.detail == detail


def test_a_retry_copy_of_a_merged_detail_spills_again_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    queue = make_queue(path, [10.0])
    first = queue.enqueue(replace(request(), detail=_bulky_detail()), dedupe_key="build")
    copy = queue.enqueue(replace(request(), detail=first.request.detail), dedupe_key="retry")

    assert json.loads(_raw_detail(path, copy.id)) == json.loads(_raw_detail(path, first.id))
    assert copy.request.detail == first.request.detail


def test_a_deduped_enqueue_writes_no_second_file(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    queue = make_queue(path, [10.0])
    first = queue.enqueue(replace(request(), detail=_bulky_detail()), dedupe_key="build")
    again = queue.enqueue(replace(request(), detail=_bulky_detail(10)), dedupe_key="build")

    assert again.id == first.id
    assert again.request.detail == _bulky_detail()
    assert [item.name for item in (tmp_path / "job-detail").iterdir()] == [f"{first.id}.json"]


def test_small_and_plain_text_detail_stays_in_the_row(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    queue = make_queue(path, [10.0])
    small = queue.enqueue(replace(request(), detail='{"round": "1/3"}'), dedupe_key="small")
    plain = queue.enqueue(replace(request(), detail="stuck: no handoff"), dedupe_key="plain")

    assert _raw_detail(path, small.id) == '{"round": "1/3"}'
    assert _raw_detail(path, plain.id) == "stuck: no handoff"
    assert (small.request.detail, plain.request.detail) == ('{"round": "1/3"}', "stuck: no handoff")
    assert not (tmp_path / "job-detail").exists()


def test_a_missing_detail_file_degrades_to_the_slim_row(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    queue = make_queue(path, [10.0])
    job = queue.enqueue(replace(request(), detail=_bulky_detail()), dedupe_key="build")
    (tmp_path / "job-detail" / f"{job.id}.json").unlink()

    claimed = queue.claim("claude")
    assert claimed is not None
    assert json.loads(claimed.request.detail or "") == {"resume": True, "round": "2/3"}


def test_a_spilled_detail_without_a_database_directory_fails_closed() -> None:
    slim, spill = job_detail.split(_bulky_detail())
    assert spill is not None
    with pytest.raises(job_detail.JobDetailError, match="no database directory"):
        job_detail.load(None, "job-1", slim)
    assert job_detail.load(None, "job-1", '{"round": "1/3"}') == '{"round": "1/3"}'


def _inline_jobs(path: Path, count: int, size: int) -> dict[str, str]:
    queue = make_queue(path, [10.0])
    details: dict[str, str] = {}
    for index in range(count):
        job = queue.enqueue(request(), dedupe_key=f"job-{index}")
        details[job.id] = _bulky_detail(size)
    with sqlite3.connect(path) as connection:
        connection.executemany(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            [(detail, job_id) for job_id, detail in details.items()],
        )
    return details


def _every_reader(path: Path) -> dict[str, dict[str, object]]:
    queue = make_queue(path, [10.0])
    with queue.connect() as connection:
        rows = connection.execute("SELECT id, detail FROM jobs").fetchall()
        rounds = connection.execute(f"SELECT id, {dashboard._DETAIL_ROUND} AS round FROM jobs").fetchall()
        return {
            "job": {job.id: job.request.detail for job in queue.outstanding()},
            "verdict": {
                str(row["id"]): job_detail.load_row(connection, row["id"], row["detail"]) for row in rows
            },
            "dashboard round": {str(row["id"]): dashboard._round(row["round"]) for row in rounds},
        }


def test_db_spill_detail_moves_inline_detail_out_and_vacuums(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "state" / "orch.db"
    path.parent.mkdir()
    backups = ["--dir", str(tmp_path / "backups")]
    details = _inline_jobs(path, 300, 80_000)
    before_size = path.stat().st_size
    assert before_size > 20_000_000
    before = _every_reader(path)
    assert before["job"] == details

    assert cli.main(["db-spill-detail", "--db", str(path), *backups, "--vacuum"]) == 0
    out = capsys.readouterr().out
    assert "moved 300 jobs by key, 0 cold jobs" in out
    assert "vacuumed" in out
    assert path.stat().st_size < before_size * 0.10
    assert _every_reader(path) == before

    assert cli.main(["db-spill-detail", "--db", str(path), *backups]) == 0
    assert "moved 0 jobs by key, 0 cold jobs" in capsys.readouterr().out


def test_db_spill_detail_refuses_while_a_poller_holds_the_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "orch.db"
    details = _inline_jobs(path, 1, 10)
    with cli._poll_lock(path):
        assert cli.main(["db-spill-detail", "--db", str(path), "--vacuum"]) == 1
    assert "another orch poll owns" in capsys.readouterr().err
    assert _raw_detail(path, next(iter(details))) == next(iter(details.values()))


_MAIN_JOBS_TABLE = """
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT NOT NULL UNIQUE,
        repo TEXT NOT NULL,
        ticket_id TEXT NOT NULL,
        action TEXT NOT NULL,
        recipient TEXT NOT NULL,
        source_comment_id TEXT NOT NULL,
        timeout_seconds INTEGER NOT NULL,
        generation INTEGER NOT NULL,
        attempt INTEGER NOT NULL,
        head TEXT,
        detail TEXT,
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        last_activity_at REAL NOT NULL,
        finished_at REAL,
        handoff_comment_id TEXT,
        failure_handled INTEGER NOT NULL DEFAULT 0,
        claim_token_hash TEXT
    )
"""


def _claim_index(path: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT type, name, tbl_name FROM sqlite_master WHERE name = 'idx_jobs_state_recipient'"
        ).fetchall()


def _old_database(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(_MAIN_JOBS_TABLE)
        connection.execute(
            """
            INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
                              timeout_seconds, generation, attempt, state, created_at, last_activity_at)
            VALUES ('old-job', 'old', 'owner/repo', '42', 'build', 'claude', 'comment-1',
                    5400, 1, 1, 'queued', 10.0, 10.0)
            """
        )


def test_a_fresh_database_has_the_claim_index(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    make_queue(path, [10.0])
    assert _claim_index(path) == [("index", "idx_jobs_state_recipient", "jobs")]


def test_opening_a_database_from_before_the_claim_index_adds_it_and_keeps_its_jobs(
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue.sqlite3"
    _old_database(path)
    assert _claim_index(path) == []

    queue = make_queue(path, [20.0])

    assert _claim_index(path) == [("index", "idx_jobs_state_recipient", "jobs")]
    claimed = queue.claim("claude")
    assert claimed is not None and claimed.id == "old-job"


_LOOKUP_INDEXES = [
    ("idx_jobs_created_at", "jobs", ["created_at"]),
    ("idx_jobs_repo_ticket", "jobs", ["repo", "ticket_id"]),
]


def _lookup_indexes(path: Path) -> list[tuple[str, str, list[str]]]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"
            " AND name IN ('idx_jobs_created_at', 'idx_jobs_repo_ticket') ORDER BY name"
        ).fetchall()
        return [
            (name, table, [row[2] for row in connection.execute(f"PRAGMA index_info({name})")])
            for name, table in rows
        ]


def test_a_fresh_database_has_the_created_at_and_ticket_indexes(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    make_queue(path, [10.0])
    assert _lookup_indexes(path) == _LOOKUP_INDEXES


def test_opening_an_old_database_adds_the_created_at_and_ticket_indexes_and_keeps_its_jobs(
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue.sqlite3"
    _old_database(path)
    assert _lookup_indexes(path) == []

    queue = make_queue(path, [20.0])

    assert _lookup_indexes(path) == _LOOKUP_INDEXES
    claimed = queue.claim("claude")
    assert claimed is not None and claimed.id == "old-job"


def test_opening_a_database_twice_keeps_one_of_each_index(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    make_queue(path, [10.0])
    make_queue(path, [20.0])
    assert _lookup_indexes(path) == _LOOKUP_INDEXES


_HANDOFF_INDEXES = {
    "idx_job_events_job_event": "CREATE INDEX idx_job_events_job_event ON job_events(job_id, event)",
    "idx_jobs_ticket_lower_repo": "CREATE INDEX idx_jobs_ticket_lower_repo ON jobs(ticket_id, lower(repo))",
}


def _index_sql(path: Path, names: Iterable[str]) -> dict[str, str]:
    """From sqlite_master: PRAGMA index_info gives an expression column no name."""
    with sqlite3.connect(path) as connection:
        rows = dict(connection.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index'"))
    return {name: rows[name] for name in names if name in rows}


def _dispatch_queue(path: Path, fresh: bool) -> SQLiteJobQueue:
    if not fresh:
        _old_database(path)
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE job_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " job_id TEXT NOT NULL, repo TEXT NOT NULL, ticket_id TEXT NOT NULL,"
                " action TEXT NOT NULL, recipient TEXT NOT NULL, event TEXT NOT NULL,"
                " detail TEXT NOT NULL, recorded_at REAL NOT NULL)"
            )
    queue = make_queue(path, [20.0])
    with queue.connect() as connection:
        connection.execute("DROP INDEX idx_jobs_ticket_lower_repo")
    for _ in range(2):
        StateSchema(state_path=path, connect=queue.connect).initialize()
    return queue


def _plan(connection: sqlite3.Connection, where: str, values: tuple[object, ...]) -> str:
    rows = connection.execute(f"EXPLAIN QUERY PLAN SELECT * FROM jobs WHERE {where}", values)
    return "\n".join(str(row[3]) for row in rows)


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "old"])
def test_the_dispatcher_schema_indexes_the_unverified_handoff_reads(tmp_path: Path, fresh: bool) -> None:
    """The poller runs both every cycle: once over all done jobs, once per ticket."""
    path = tmp_path / "queue.sqlite3"
    queue = _dispatch_queue(path, fresh)
    assert _index_sql(path, _HANDOFF_INDEXES) == _HANDOFF_INDEXES
    with queue.connect() as connection:
        every = _plan(connection, _UNVERIFIED_HANDOFF, (20.0,))
        ticket = _plan(
            connection, f"lower(repo) = ? AND ticket_id = ? AND {_UNVERIFIED_HANDOFF}", ("acme/app", "1", 20.0)
        )
    event_search = "SEARCH event USING COVERING INDEX idx_job_events_job_event (job_id=? AND event=?)"
    assert event_search in every
    assert event_search in ticket
    assert "SEARCH jobs USING INDEX idx_jobs_ticket_lower_repo (ticket_id=? AND <expr>=?)" in ticket


def test_job_done_before_any_poll_indexes_job_events(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    queue = make_queue(path, [20.0])
    with queue.connect() as connection:
        queue_module._ensure_job_events(connection)
        queue_module._ensure_job_events(connection)
    assert _index_sql(path, _HANDOFF_INDEXES) == _HANDOFF_INDEXES


def test_a_repos_active_jobs_are_still_read_by_state(tmp_path: Path) -> None:
    """The feeder and the merge queue ask this with no ticket_id. An index led
    by lower(repo) would win here and walk every job the repo ever had."""
    path = tmp_path / "queue.sqlite3"
    queue = _dispatch_queue(path, fresh=True)
    with queue.connect() as connection:
        connection.executemany(
            """
            INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
                              timeout_seconds, generation, attempt, state, created_at, last_activity_at)
            VALUES (?, ?, 'owner/repo', ?, 'build', 'claude', 'c', 5400, 1, 1, ?, 10.0, 10.0)
            """,
            [(f"job-{n}", f"key-{n}", str(n % 50), "done" if n > 2 else "running") for n in range(500)],
        )
        plan = _plan(connection, "lower(repo) = ? AND state IN ('queued', 'running')", ("owner/repo",))
    assert "SEARCH jobs USING INDEX idx_jobs_state_recipient (state=?" in plan


def test_the_handoff_indexes_change_no_rows(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    queue = _dispatch_queue(path, fresh=True)
    where = f"lower(repo) = ? AND ticket_id = ? AND {_UNVERIFIED_HANDOFF}"
    with queue.connect() as connection:
        for job, repo in (("open", "Owner/Repo"), ("verified", "Owner/Repo"), ("other", "owner/other")):
            connection.execute(
                """
                INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
                                  timeout_seconds, generation, attempt, state, created_at,
                                  last_activity_at, finished_at, handoff_comment_id)
                VALUES (?, ?, ?, '42', 'build', 'claude', 'c', 5400, 1, 1, 'done', 1.0, 1.0, 10.0, 'h')
                """,
                (job, job, repo),
            )
        connection.execute(
            "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at)"
            " VALUES ('verified', 'Owner/Repo', '42', 'build', 'claude', 'handoff-verified', '', 11.0)"
        )

        def found() -> tuple[list[str], list[str]]:
            return (
                [row["id"] for row in connection.execute(
                    f"SELECT id FROM jobs WHERE {where} ORDER BY id", ("owner/repo", "42", 20.0))],
                [row["id"] for row in connection.execute(
                    f"SELECT id FROM jobs WHERE {_UNVERIFIED_HANDOFF} ORDER BY id", (20.0,))],
            )

        indexed = found()
        for name in _HANDOFF_INDEXES:
            connection.execute(f"DROP INDEX {name}")
        assert indexed == found() == (["open"], ["open", "other"])


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "old"])
@pytest.mark.parametrize("ticket_state", [False, True], ids=["no-ticket-state", "ticket-state"])
def test_the_claim_order_plan_searches_the_claim_index(
    tmp_path: Path, fresh: bool, ticket_state: bool
) -> None:
    path = tmp_path / "queue.sqlite3"
    if not fresh:
        _old_database(path)
    queue = make_queue(path, [20.0])
    statements: list[str] = []
    with queue.connect() as connection:
        if ticket_state:
            connection.execute(
                "CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT)"
            )
        connection.set_trace_callback(statements.append)
        queue_module.claim_order(connection, "claude", now=20.0)
        connection.set_trace_callback(None)
        (statement,) = [sql for sql in statements if "FROM jobs" in sql]
        assert ("ticket_state" in statement) is ticket_state
        plan = [str(row[3]) for row in connection.execute(f"EXPLAIN QUERY PLAN {statement}")]
    assert "SEARCH jobs USING INDEX idx_jobs_state_recipient (state=? AND recipient=?)" in plan


def test_claim_order_reads_six_columns_into_frozen_candidates(tmp_path: Path) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [10.0])
    queue.enqueue(request(), dedupe_key="build")
    statements: list[str] = []
    with queue.connect() as connection:
        connection.set_trace_callback(statements.append)
        candidates = queue_module.claim_order(connection, "claude", now=10.0)
        connection.set_trace_callback(None)
    (statement,) = [sql for sql in statements if "FROM jobs" in sql]
    selected = statement.split("SELECT", 1)[1].split("FROM jobs", 1)[0]
    assert "*" not in statement
    assert [column.strip() for column in selected.split(",")] == [
        "id", "repo", "ticket_id", "action", "created_at", "detail",
    ]
    assert len(candidates) == 1
    assert all(isinstance(candidate, queue_module.Candidate) for candidate in candidates)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(candidates[0], "id", "other")


def test_claim_never_reads_another_rows_bulky_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "queue.sqlite3"
    queue = make_queue(path, [10.0])
    queue.enqueue(request(), dedupe_key="queued-claude")
    bulky = [
        queue.enqueue(request(), dedupe_key=f"finished-claude-{n}").id for n in range(2)
    ] + [
        queue.enqueue(request(recipient="codex"), dedupe_key=f"queued-codex-{n}").id for n in range(2)
    ]
    with sqlite3.connect(path) as connection:
        for job_id in bulky:
            connection.execute(
                "UPDATE jobs SET detail = ? WHERE id = ?",
                (json.dumps({"blob": "x" * 200_000}), job_id),
            )
        connection.execute(
            "UPDATE jobs SET state = 'done', finished_at = 11.0 WHERE id IN (?, ?)", bulky[:2]
        )
        lengths = [
            row[0]
            for row in connection.execute(
                f"SELECT length(detail) FROM jobs WHERE id IN ({', '.join('?' * len(bulky))})", bulky
            )
        ]
    assert len(lengths) == 4 and min(lengths) > 65536

    read: list[int] = []
    connect = queue._connect

    def recording_connect() -> sqlite3.Connection:
        connection = connect()

        def text(value: bytes) -> str:
            read.append(len(value))
            return value.decode()

        connection.text_factory = text
        return connection

    monkeypatch.setattr(queue, "_connect", recording_connect)
    claimed = queue.claim("claude")
    assert claimed is not None and claimed.id not in bulky
    assert read and max(read) <= 65536


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ('{"resume": true}', True),
        ('{"resume": 1}', False),
        ('{"resume": "true"}', False),
        ("true", False),
        ("1", False),
        ('"true"', False),
        ('[{"resume": true}]', False),
        ("resume please", False),
        ("", False),
        (None, False),
    ],
)
def test_a_candidate_resumes_only_when_its_detail_says_resume_true(
    tmp_path: Path, detail: str | None, expected: bool
) -> None:
    path = tmp_path / "queue.sqlite3"
    queue = make_queue(path, [10.0])
    job = queue.enqueue(request(), dedupe_key="build")
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (detail, job.id))
    with queue.connect() as connection:
        (candidate,) = queue_module.claim_order(connection, "claude", now=10.0)
    assert candidate.resume == queue_module.is_resume(detail) == expected


def _box_pool(queue: SQLiteJobQueue) -> DevicePool:
    config = MachinesConfig(
        devices=(
            Device(
                name="box",
                slot_max=2,
                harnesses={"claude": "claude-bot", "codex": "codex-bot"},
                local=True,
            ),
        )
    )
    return DevicePool(queue, config)


def _dump_tables(queue: SQLiteJobQueue, *tables: str) -> dict[str, list[dict[str, object]]]:
    with queue.connect() as connection:
        return {
            table: [
                dict(row)
                for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            ]
            for table in tables
        }


def test_stop_cancels_a_queued_harness_job_and_parks_its_ticket(tmp_path: Path) -> None:
    assert queue_module.HARNESS_ACTIONS == (
        "plan",
        "build",
        "review",
        "fix",
        "update-from-main",
    )
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)

    with queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO ticket_state (
                repo, ticket_id, gate_count, stuck, workflow_state,
                stuck_wake_job_id, generation
            ) VALUES ('owner/repo', '42', 0, 0, 'building', 'old-wake', 2)
            """
        )
        connection.execute(
            """
            INSERT INTO ticket_state (
                repo, ticket_id, gate_count, stuck, workflow_state, generation
            ) VALUES ('owner/repo', '44', 0, 0, 'merged', 1),
                     ('owner/repo', '45', 0, 0, 'done', 1)
            """
        )

    job = queue.enqueue(
        replace(request(action="build", recipient="claude"), repo="Owner/Repo", ticket_id="42"),
        dedupe_key="stop-queued-42",
    )
    fresh_job = queue.enqueue(
        replace(request(action="plan", recipient="claude"), repo="Owner/Repo", ticket_id="43"),
        dedupe_key="stop-queued-43",
    )
    merged_job = queue.enqueue(
        replace(request(action="review", recipient="codex"), repo="Owner/Repo", ticket_id="44"),
        dedupe_key="stop-queued-44",
    )
    done_job = queue.enqueue(
        replace(request(action="fix", recipient="codex"), repo="Owner/Repo", ticket_id="45"),
        dedupe_key="stop-queued-45",
    )

    now[0] = 50.0
    result = queue.stop(job.id, actor=" max ")
    fresh_result = queue.stop(fresh_job.id, actor="max")
    merged_result = queue.stop(merged_job.id, actor="max")
    done_result = queue.stop(done_job.id, actor="max")

    assert result == queue_module.StopResult(outcome="stopped", previous="queued")
    assert fresh_result == queue_module.StopResult(outcome="stopped", previous="queued")
    assert merged_result == queue_module.StopResult(outcome="stopped", previous="queued")
    assert done_result == queue_module.StopResult(outcome="stopped", previous="queued")
    assert queue.claim("claude") is None
    assert queue.claim("codex") is None

    with queue.connect() as connection:
        row = connection.execute(
            "SELECT state, finished_at, last_activity_at FROM jobs WHERE id = ?",
            (job.id,),
        ).fetchone()
        event = connection.execute(
            "SELECT repo, ticket_id, action, recipient, event, detail, recorded_at "
            "FROM job_events WHERE job_id = ?",
            (job.id,),
        ).fetchone()
        state_42 = connection.execute(
            "SELECT stuck, stuck_reason, stuck_source_comment_id, stuck_wake_job_id, "
            "stuck_since, timeout_seconds, workflow_state FROM ticket_state "
            "WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()
        state_43 = connection.execute(
            "SELECT stuck, stuck_reason, stuck_source_comment_id, stuck_wake_job_id, "
            "stuck_since, timeout_seconds, workflow_state, generation FROM ticket_state "
            "WHERE repo = 'owner/repo' AND ticket_id = '43'"
        ).fetchone()
        finished_states = connection.execute(
            "SELECT ticket_id, stuck, stuck_reason, workflow_state FROM ticket_state "
            "WHERE repo = 'owner/repo' AND ticket_id IN ('44', '45') ORDER BY ticket_id"
        ).fetchall()
        transitions = connection.execute("SELECT COUNT(*) FROM ticket_transitions").fetchone()[0]

    assert tuple(row) == ("cancelled", 50.0, 50.0)
    assert tuple(event) == (
        "owner/repo",
        "42",
        "build",
        "claude",
        "cancelled",
        "stopped-by-approver: max",
        50.0,
    )
    assert tuple(state_42) == (
        1,
        queue_module.STOPPED_BY_APPROVER,
        f"stop:{job.id[:8]}",
        None,
        50.0,
        5400,
        "building",
    )
    assert not str(state_42["stuck_source_comment_id"]).isdigit()
    assert tuple(state_43) == (
        1,
        queue_module.STOPPED_BY_APPROVER,
        f"stop:{fresh_job.id[:8]}",
        None,
        50.0,
        5400,
        None,
        1,
    )
    assert [tuple(item) for item in finished_states] == [
        ("44", 0, None, "merged"),
        ("45", 0, None, "done"),
    ]
    assert transitions == 0


def test_stop_cancels_a_running_job_and_keeps_its_device_slot(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)
    pool = _box_pool(queue)

    queue.enqueue(request(action="update-from-main", recipient="claude"), dedupe_key="running-job")
    now[0] = 20.0
    claimed = pool.claim("claude")
    assert claimed is not None
    job, _ = claimed
    pool.attach_runner(job.id, owner="claude", pid=101, start="r1", alive=lambda *_: False)
    before_slot = pool.placement(job.id)
    assert before_slot is not None

    now[0] = 60.0
    result = queue.stop(job.id, actor="max")

    assert result == queue_module.StopResult(outcome="stopped", previous="running")
    assert pool.placement(job.id) == before_slot
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT state, finished_at, last_activity_at FROM jobs WHERE id = ?",
            (job.id,),
        ).fetchone()
        state = connection.execute(
            "SELECT stuck, stuck_reason, stuck_source_comment_id, stuck_wake_job_id, stuck_since "
            "FROM ticket_state WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()
        event = connection.execute(
            "SELECT event, detail FROM job_events WHERE job_id = ?",
            (job.id,),
        ).fetchone()

    assert tuple(row) == ("cancelled", 60.0, 60.0)
    assert tuple(state) == (
        1,
        queue_module.STOPPED_BY_APPROVER,
        f"stop:{job.id[:8]}",
        None,
        60.0,
    )
    assert tuple(event) == ("cancelled", "stopped-by-approver: max")


@pytest.mark.parametrize("final_state", ["done", "failed", "cancelled"])
def test_stop_of_a_finished_job_is_too_late_and_changes_nothing(
    tmp_path: Path, final_state: str
) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)
    pool = _box_pool(queue)

    job = queue.enqueue(request(action="build", recipient="claude"), dedupe_key=f"fin-{final_state}")
    if final_state == "cancelled":
        now[0] = 20.0
        queue.cancel(job.id, "earlier")
    else:
        now[0] = 20.0
        assert pool.claim("claude") is not None
        now[0] = 30.0
        queue.finish(
            job.id,
            owner="claude",
            handoff_comment_id="c-done" if final_state == "done" else None,
        )

    tables = ("jobs", "job_events", "device_slots", "ticket_state")
    before = _dump_tables(queue, *tables)

    now[0] = 40.0
    result = queue.stop(job.id, actor="max")
    unknown = queue.stop("missing-job-id", actor="max")
    with pytest.raises(QueueError, match="actor"):
        queue.stop(job.id, actor="   ")

    assert result == queue_module.StopResult(outcome="too-late", previous=final_state)
    assert unknown == queue_module.StopResult(outcome="unknown-job", previous=None)
    assert _dump_tables(queue, *tables) == before


@pytest.mark.parametrize(
    ("action", "recipient", "running"),
    [
        ("stuck", "grok", False),
        ("stuck", "grok", True),
        ("qa", "qa", False),
        ("qa", "qa", True),
    ],
)
def test_stop_refuses_a_non_harness_job(
    tmp_path: Path, action: str, recipient: str, running: bool
) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)
    _box_pool(queue)

    job = queue.enqueue(
        request(action=action, recipient=recipient),
        dedupe_key=f"non-harness-{action}-{running}",
    )
    if running:
        now[0] = 20.0
        assert queue.claim(recipient) is not None

    tables = ("jobs", "job_events", "device_slots", "ticket_state")
    before = _dump_tables(queue, *tables)

    now[0] = 30.0
    result = queue.stop(job.id, actor="max")

    assert result == queue_module.StopResult(
        outcome="not-stoppable",
        previous="running" if running else "queued",
    )
    assert _dump_tables(queue, *tables) == before


def test_heartbeat_on_a_stopped_job_raises_job_cancelled(tmp_path: Path) -> None:
    now = [10.0]
    queue = make_queue(tmp_path / "queue.sqlite3", now)

    stopped_job = queue.enqueue(request(action="build", recipient="claude"), dedupe_key="hb-stop")
    assert queue.claim("claude") is not None
    now[0] = 20.0
    assert queue.stop(stopped_job.id, actor="max").outcome == "stopped"

    with pytest.raises(queue_module.JobCancelledError):
        queue.heartbeat(stopped_job.id, owner="claude")

    with pytest.raises(QueueError, match="belongs to claude, not codex") as wrong_owner:
        queue.heartbeat(stopped_job.id, owner="codex")
    assert not isinstance(wrong_owner.value, queue_module.JobCancelledError)

    with pytest.raises(QueueError, match="unknown job") as unknown:
        queue.heartbeat("unknown-id", owner="claude")
    assert not isinstance(unknown.value, queue_module.JobCancelledError)

    for state, handoff in (("done", "c-1"), ("failed", None)):
        job = queue.enqueue(request(action="build", recipient="claude"), dedupe_key=f"hb-{state}")
        assert queue.claim("claude") is not None
        queue.finish(job.id, owner="claude", handoff_comment_id=handoff)
        with pytest.raises(QueueError, match="running") as exc_info:
            queue.heartbeat(job.id, owner="claude")
        assert not isinstance(exc_info.value, queue_module.JobCancelledError)


def test_a_stopped_job_is_never_a_t6_failure(tmp_path: Path) -> None:
    now = [10.0]
    queue = make_queue(tmp_path / "queue.sqlite3", now)

    queued_snap = queue.enqueue(request(action="plan", recipient="claude"), dedupe_key="t6-q")
    now[0] = 20.0
    assert queue.stop(queued_snap.id, actor="max").outcome == "stopped"

    queue.enqueue(request(action="build", recipient="claude"), dedupe_key="t6-r")
    now[0] = 30.0
    running_snap = queue.claim("claude")
    assert running_snap is not None
    now[0] = 40.0
    assert queue.stop(running_snap.id, actor="max").outcome == "stopped"

    now[0] = 99_999.0
    assert queue.outstanding() == ()
    assert queue.unhandled_failures() == ()
    assert queue.mark_timed_out(queued_snap) is False
    assert queue.mark_timed_out(running_snap) is False

    with queue.connect() as connection:
        states = {
            row["id"]: row["state"]
            for row in connection.execute("SELECT id, state FROM jobs").fetchall()
        }
    assert states == {queued_snap.id: "cancelled", running_snap.id: "cancelled"}


def test_reconcile_jobs_queues_no_retry_or_stuck_wake_for_a_stopped_job(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    dispatcher = _dispatcher(path, queue)

    queue.enqueue(request(action="build", recipient="claude"), dedupe_key="rec-stop")
    now[0] = 20.0
    running = queue.claim("claude")
    assert running is not None
    now[0] = 30.0
    assert queue.stop(running.id, actor="max").outcome == "stopped"

    now[0] = 99_999.0
    dispatcher.reconcile_jobs()
    dispatcher._ensure_all_stuck_wakes()

    with queue.connect() as connection:
        jobs = connection.execute("SELECT id, action, state FROM jobs").fetchall()
        state = connection.execute(
            "SELECT stuck, stuck_reason, stuck_wake_job_id FROM ticket_state "
            "WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchone()

    assert [tuple(row) for row in jobs] == [(running.id, "build", "cancelled")]
    assert tuple(state) == (1, queue_module.STOPPED_BY_APPROVER, None)
    dispatcher.grok_delivery.deliver.assert_not_called()


def test_stop_creates_ticket_state_and_job_events_on_queue_only_db(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    job = queue.enqueue(request(action="build", recipient="claude"), dedupe_key="queue-only-stop")

    now[0] = 50.0
    result = queue.stop(job.id, actor="max")
    _dispatcher(path, queue)

    assert result == queue_module.StopResult(outcome="stopped", previous="queued")
    with queue.connect() as connection:
        job_row = connection.execute(
            "SELECT state, finished_at, last_activity_at FROM jobs WHERE id = ?",
            (job.id,),
        ).fetchone()
        states = connection.execute(
            "SELECT stuck, stuck_reason, stuck_source_comment_id, stuck_wake_job_id, stuck_since "
            "FROM ticket_state WHERE repo = 'owner/repo' AND ticket_id = '42'"
        ).fetchall()
        events = connection.execute(
            "SELECT event, detail, recorded_at FROM job_events WHERE job_id = ?",
            (job.id,),
        ).fetchall()

    assert tuple(job_row) == ("cancelled", 50.0, 50.0)
    assert [tuple(row) for row in states] == [
        (1, queue_module.STOPPED_BY_APPROVER, f"stop:{job.id[:8]}", None, 50.0)
    ]
    assert [tuple(row) for row in events] == [("cancelled", "stopped-by-approver: max", 50.0)]


def test_stop_rolls_back_atomically_when_ticket_state_write_fails(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)
    job = queue.enqueue(request(action="build", recipient="claude"), dedupe_key="atomic-stop")

    with queue.connect() as connection:
        connection.execute(
            """
            CREATE TRIGGER abort_ticket_state_insert
            BEFORE INSERT ON ticket_state
            BEGIN
                SELECT RAISE(ABORT, 'simulated park failure');
            END
            """
        )

    now[0] = 50.0
    with pytest.raises(sqlite3.DatabaseError, match="simulated park failure"):
        queue.stop(job.id, actor="max")

    with queue.connect() as connection:
        job_row = connection.execute(
            "SELECT state, finished_at, last_activity_at FROM jobs WHERE id = ?",
            (job.id,),
        ).fetchone()
        event_count = connection.execute("SELECT COUNT(*) FROM job_events").fetchone()[0]
        state_count = connection.execute("SELECT COUNT(*) FROM ticket_state").fetchone()[0]

    assert tuple(job_row) == ("queued", None, 10.0)
    assert event_count == 0
    assert state_count == 0


def test_stop_noop_outcomes_leave_queue_only_db_untouched(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    done_job = queue.enqueue(request(action="build", recipient="claude"), dedupe_key="noop-done")
    assert queue.claim("claude") is not None
    now[0] = 20.0
    queue.finish(done_job.id, owner="claude", handoff_comment_id="c-done")
    wake_job = queue.enqueue(request(action="stuck", recipient="grok"), dedupe_key="noop-wake")

    now[0] = 30.0
    assert queue.stop(done_job.id, actor="max") == queue_module.StopResult(
        outcome="too-late", previous="done"
    )
    assert queue.stop(wake_job.id, actor="max") == queue_module.StopResult(
        outcome="not-stoppable", previous="queued"
    )

    with queue.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "ticket_state" not in tables
    assert "job_events" not in tables


def test_release_retires_in_flight_stuck_wake_after_stop(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)

    build = queue.enqueue(request(action="build", recipient="claude"), dedupe_key="inflight-build")
    claimed_build = queue.claim("claude")
    assert claimed_build is not None and claimed_build.id == build.id

    now[0] = 50.0
    assert queue.stop(build.id, actor="max").outcome == "stopped"
    wake = queue.enqueue(request(action="stuck", recipient="grok"), dedupe_key="inflight-stuck")
    claimed_wake = queue.claim("grok")
    assert claimed_wake is not None and claimed_wake.id == wake.id

    now[0] = 60.0
    released = queue.release(wake.id, owner="grok")

    assert released.state == "cancelled"
    assert queue.claim("grok") is None
    with queue.connect() as connection:
        events = connection.execute(
            "SELECT event, detail FROM job_events WHERE job_id = ?",
            (wake.id,),
        ).fetchall()
    assert [tuple(row) for row in events] == [("cancelled", queue_module.STOPPED_BY_APPROVER)]


def test_stop_cancels_running_stuck_wake_immediately(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)

    wake = queue.enqueue(request(action="stuck", recipient="grok"), dedupe_key="running-stuck")
    claimed_wake = queue.claim("grok")
    assert claimed_wake is not None and claimed_wake.id == wake.id
    build = queue.enqueue(request(action="build", recipient="claude"), dedupe_key="running-build")
    claimed_build = queue.claim("claude")
    assert claimed_build is not None and claimed_build.id == build.id

    now[0] = 50.0
    assert queue.stop(build.id, actor="max").outcome == "stopped"

    with queue.connect() as connection:
        wake_state = connection.execute(
            "SELECT state FROM jobs WHERE id = ?",
            (wake.id,),
        ).fetchone()[0]
        events = connection.execute(
            "SELECT event, detail FROM job_events WHERE job_id = ?",
            (wake.id,),
        ).fetchall()
    assert wake_state == "cancelled"
    assert [tuple(row) for row in events] == [("cancelled", "stopped-by-approver: max")]


def _insert_job(connection: sqlite3.Connection, job_id: str, *, action: str, state: str) -> None:
    connection.execute(
        """
        INSERT INTO jobs (
            id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
            timeout_seconds, generation, attempt, state, created_at, last_activity_at
        ) VALUES (?, ?, 'owner/repo', '42', ?, 'claude', 'comment-1', 60, 1, 1, ?, 1.0, 1.0)
        """,
        (job_id, job_id, action, state),
    )


def test_jobs_check_constraints_accept_valid_and_reject_invalid_enums(tmp_path: Path) -> None:
    queue = make_queue(tmp_path / "queue.sqlite3", [1.0])
    with queue.connect() as connection:
        for state in queue_module.STATES:
            _insert_job(connection, f"state-{state}", action="build", state=state)
        for action in queue_module.ACTIONS:
            _insert_job(connection, f"action-{action}", action=action, state="queued")

        for action, state in (("update", "queued"), ("build", "paused")):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                _insert_job(connection, "invalid", action=action, state=state)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            connection.execute("UPDATE jobs SET action = 'update' WHERE id = 'state-queued'")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            connection.execute("UPDATE jobs SET state = 'paused' WHERE id = 'state-queued'")

        count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    assert count == len(queue_module.STATES) + len(queue_module.ACTIONS)


def _assert_workflow_state_check(connection: sqlite3.Connection) -> None:
    for workflow_state in (*WORKFLOW_STATES, None):
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES ('owner/repo', ?, ?)",
            (f"ticket-{workflow_state}", workflow_state),
        )
        connection.execute(
            "UPDATE ticket_state SET workflow_state = ? WHERE ticket_id = '1'",
            (workflow_state,),
        )
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) "
            "VALUES ('owner/repo', 'bad', 'mystery-state')"
        )
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'mystery-state' WHERE ticket_id = '1'"
        )


def test_ticket_state_workflow_state_check_constraint() -> None:
    connection = sqlite3.connect(":memory:")
    queue_module.ensure_ticket_state_table(connection)
    connection.execute("INSERT INTO ticket_state (repo, ticket_id) VALUES ('owner/repo', '1')")
    _assert_workflow_state_check(connection)


def test_migrated_ticket_state_table_enforces_workflow_state_check() -> None:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        """
        CREATE TABLE ticket_state (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            gate_count INTEGER NOT NULL DEFAULT 0,
            stuck INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (repo, ticket_id)
        )
        """
    )
    connection.execute("INSERT INTO ticket_state (repo, ticket_id) VALUES ('owner/repo', '1')")

    queue_module.ensure_ticket_state_table(connection)

    assert connection.execute(
        "SELECT workflow_state FROM ticket_state WHERE ticket_id = '1'"
    ).fetchone() == (None,)
    _assert_workflow_state_check(connection)


def _db_snapshot(path: Path) -> tuple[bytes, bytes]:
    wal = path.with_name(path.name + "-wal")
    return path.read_bytes(), wal.read_bytes() if wal.exists() else b""


def _invariant_db(tmp_path: Path) -> tuple[Path, SQLiteJobQueue]:
    path = tmp_path / "orch.db"
    now = [10.0]
    queue = make_queue(path, now)
    _dispatcher(path, queue)
    pool = _box_pool(queue)
    done = queue.enqueue(request(), dedupe_key="done")
    assert pool.claim("claude") is not None
    queue.finish(done.id, owner="claude", handoff_comment_id="c-done")
    assert pool.release(done.id, owner="claude")
    queue.enqueue(request(action="review", recipient="codex"), dedupe_key="running")
    assert pool.claim("codex") is not None
    queue.enqueue(request(action="fix"), dedupe_key="queued")
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES ('owner/repo', '42', 'review')"
        )
    return path, queue


def test_db_check_invariants_clean_db_is_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, queue = _invariant_db(tmp_path)
    with queue.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM device_slots").fetchone()[0] == 1
    before = _db_snapshot(path)

    assert cli.main(["db", "check-invariants", "--db", str(path)]) == 0

    assert capsys.readouterr().out == "ok\n"
    assert _db_snapshot(path) == before


def test_db_check_invariants_missing_db_is_not_created(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "missing.db"

    assert cli.main(["db", "check-invariants", "--db", str(path)]) == 2

    assert "orch db check-invariants:" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_db_check_invariants_reports_each_violation_class(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, queue = _invariant_db(tmp_path)
    with queue.connect() as connection:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        (done_id,) = connection.execute("SELECT id FROM jobs WHERE state = 'done'").fetchone()
        (queued_id,) = connection.execute("SELECT id FROM jobs WHERE state = 'queued'").fetchone()
        connection.execute("UPDATE jobs SET state = 'paused' WHERE id = ?", (queued_id,))
        connection.execute("UPDATE jobs SET action = 'update' WHERE id = ?", (done_id,))
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'mystery-state' WHERE ticket_id = '42'"
        )
        connection.execute(
            "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at) "
            "VALUES (?, 'box', 'claude', 'claude-bot', 1.0), ('gone', 'box', 'claude', 'claude-bot', 1.0)",
            (done_id,),
        )
    before = _db_snapshot(path)

    assert cli.main(["db", "check-invariants", "--db", str(path)]) == 1

    lines = capsys.readouterr().out.splitlines()
    expected = [
        f"jobs {queued_id} (owner/repo#42): unknown state 'paused'; "
        "expected one of queued, running, done, failed, cancelled",
        f"jobs {done_id} (owner/repo#42): unknown action 'update'; "
        f"expected one of {', '.join(queue_module.ACTIONS)}",
        "ticket_state owner/repo#42: unknown workflow_state 'mystery-state'; "
        f"expected NULL or one of {', '.join(WORKFLOW_STATES)}",
        f"device_slots {done_id} on box: orphan slot; no running job {done_id} (job state: done)",
        "device_slots gone on box: orphan slot; no running job gone (job state: missing)",
    ]
    for line in expected:
        assert lines.count(line) == 1, line
    assert lines[-1] == "5 violation(s)"
    assert _db_snapshot(path) == before


def test_connections_are_reused_only_inside_the_block_and_only_when_free(tmp_path: Path) -> None:
    created = SQLiteJobQueue(tmp_path / "q.db", clock=lambda: 1.0)
    for queue in (created, open_queue(created.path)):
        with queue.reuse_connections():
            with queue.connect() as first:
                with queue.connect() as nested:
                    assert nested is not first
            with queue.reuse_connections(), queue.connect() as again:
                assert again in (first, nested)
            elsewhere: list[sqlite3.Connection] = []

            def other_thread() -> None:
                connection = queue.connect()
                elsewhere.append(connection)
                connection.close()

            thread = threading.Thread(target=other_thread)
            thread.start()
            thread.join()
            assert elsewhere[0] not in (first, nested)
            borrowed = queue.connect()
        for connection in (first, nested):
            if connection is not borrowed:
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    connection.execute("SELECT 1")
        borrowed.close()
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            borrowed.execute("SELECT 1")
        assert queue.connect() not in (first, nested)
    assert not (tmp_path / "q.db-wal").exists()


def test_a_reused_connection_carries_nothing_over_from_its_last_use(tmp_path: Path) -> None:
    path = tmp_path / "q.db"
    queue = SQLiteJobQueue(path, clock=lambda: 1.0)
    queue.enqueue(request(), dedupe_key="one")
    with queue.reuse_connections():
        connection = queue.connect()
        (timeout,) = connection.execute("PRAGMA busy_timeout").fetchone()
        connection.execute("PRAGMA busy_timeout = 0")
        connection.row_factory = None
        connection.isolation_level = None
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM jobs")
        connection.close()

        with queue.connect() as again:
            assert again is connection and not again.in_transaction
            assert again.isolation_level == ""
            assert again.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
            assert again.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 1
            unread = again.execute("SELECT id FROM jobs UNION ALL SELECT 'x'")
            unread.fetchone()

        SQLiteJobQueue(path, clock=lambda: 1.0).enqueue(request(), dedupe_key="two")
        with queue.connect() as later:
            assert later is connection
            assert later.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2
            later.execute("BEGIN IMMEDIATE")
            later.execute("UPDATE jobs SET last_activity_at = 5")
        with pytest.raises(sqlite3.ProgrammingError):
            unread.fetchone()
        with pytest.raises(RuntimeError), queue.connect() as failed:
            failed.execute("DELETE FROM jobs")
            raise RuntimeError
        assert [row[0] for row in queue.connect().execute("SELECT last_activity_at FROM jobs")] == [5, 5]
