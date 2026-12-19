import gc
import json
import sqlite3
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from lib import account_doctor, cli, trace, usage_readings
from lib.device_pool import DevicePool
from lib.job_state import RUN_EXITED, requeue_usage_limited
from lib.machines_yml import Device, MachinesConfig
from lib.placed_run import PlacedRun
from lib.queue import PRE_READY_FAILED, JobRequest, SQLiteJobQueue, _ensure_job_events
from tests import test_dispatcher
from tests import test_routing_review_off as routing
from tests.test_dispatch_failover import (  # noqa: F401 - rig and review_actions are fixtures
    REROUTED,
    REVIEW_POOL,
    _basis_arm,
    cancellations,
    codex_review,
    decisions,
    headroom,
    jobs,
    lane_limited,
    review_actions,
    rig,
)
from tests.test_job_bound_accept import OLD_HEAD, _claim, _enqueue, _ready

REPO = "maxharris1/factory"
TICKET = "1056"
URL = f"https://github.com/{REPO}/pull/{TICKET}"


def _dispatcher_tables(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS job_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            action TEXT NOT NULL,
            recipient TEXT NOT NULL,
            event TEXT NOT NULL,
            detail TEXT NOT NULL,
            recorded_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS handled_comments (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            comment_id TEXT NOT NULL,
            outcome TEXT NOT NULL,
            PRIMARY KEY (repo, ticket_id, comment_id)
        );
        CREATE TABLE IF NOT EXISTS handled_times (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            comment_id TEXT NOT NULL,
            handled_at REAL NOT NULL,
            PRIMARY KEY (repo, ticket_id, comment_id)
        );
        CREATE TABLE IF NOT EXISTS comment_links (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            comment_id TEXT NOT NULL,
            link TEXT,
            PRIMARY KEY (repo, ticket_id, comment_id)
        );
        """
    )


class Db:
    def __init__(self, path: Path):
        self.path = path
        SQLiteJobQueue(path, clock=lambda: 0.0)
        with sqlite3.connect(path) as connection:
            _dispatcher_tables(connection)

    def job(
        self,
        job_id: str,
        *,
        created_at: float,
        state: str = "done",
        attempt: int = 1,
        action: str = "build",
        recipient: str = "claude",
        handoff: str | None = None,
        ticket: str = TICKET,
    ) -> None:
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """
                INSERT INTO jobs (
                    id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
                    timeout_seconds, generation, attempt, head, detail, state, created_at,
                    last_activity_at, finished_at, handoff_comment_id
                ) VALUES (?, ?, ?, ?, ?, ?, 'c0', 7200, 1, ?, NULL, '{}', ?, ?, ?, ?, ?)
                """,
                (
                    job_id, job_id, REPO, ticket, action, recipient, attempt, state,
                    created_at, created_at + 60, created_at + 60, handoff,
                ),
            )

    def event(self, job_id: str, event: str, detail: str, at: float) -> None:
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """
                INSERT INTO job_events (
                    job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                ) SELECT id, lower(repo), ticket_id, action, recipient, ?, ?, ?
                FROM jobs WHERE id = ?
                """,
                (event, detail, at, job_id),
            )

    def handled(self, comment_id: str, outcome: str, at: float) -> None:
        with sqlite3.connect(self.path) as connection:
            for sql, value in (
                ("INSERT INTO handled_comments VALUES (?, ?, ?, ?)", outcome),
                ("INSERT INTO handled_times VALUES (?, ?, ?, ?)", at),
                ("INSERT INTO comment_links VALUES (?, ?, ?, ?)", f"{URL}#issuecomment-{comment_id}"),
            ):
                connection.execute(sql, (REPO, TICKET, comment_id, value))


@pytest.fixture
def db(tmp_path: Path) -> Db:
    return Db(tmp_path / "orch.db")


def _by_job(db: Db) -> dict[str, trace.Attempt]:
    return {item.job_id: item for item in trace.attempts(db.path, REPO, TICKET)}


def test_clean_exit_with_an_accepted_ready(db: Db) -> None:
    db.job("j-clean", created_at=100.0, handoff="501")
    db.event("j-clean", "run-exited", "orch job run's command on pc: exit 0", 150.0)
    db.handled("501", "queued-review", 170.0)

    item = _by_job(db)["j-clean"]

    assert (item.host, item.exit_code, item.exit) == ("pc", 0, "exit 0")
    assert item.comment_id == "501"
    assert item.comment_url == f"{URL}#issuecomment-501"
    assert (item.result, item.reason) == ("accepted", "queued-review")


def test_clean_exit_whose_ready_was_rejected_as_unregistered(db: Db) -> None:
    db.job("j-unreg", created_at=100.0, state="failed")
    db.event("j-unreg", "run-exited", "orch job run's command on box: exit 0", 150.0)
    db.handled("600", "queued-build", 50.0)
    db.handled("601", "rejected-unregistered-ready", 180.0)

    item = _by_job(db)["j-unreg"]

    assert (item.host, item.exit_code) == ("box", 0)
    assert item.comment_id == "601"
    assert item.comment_url == f"{URL}#issuecomment-601"
    assert (item.result, item.reason) == ("rejected", "rejected-unregistered-ready")


def test_each_unregistered_ready_goes_to_its_own_attempt(db: Db) -> None:
    db.job("j-1", created_at=100.0, state="failed", attempt=1)
    db.job("j-2", created_at=300.0, state="failed", attempt=2)
    db.handled("701", "rejected-unregistered-ready", 200.0)
    db.handled("702", "rejected-unregistered-ready", 400.0)

    found = _by_job(db)

    assert [item.job_id for item in trace.attempts(db.path, REPO, TICKET)] == ["j-1", "j-2"]
    assert (found["j-1"].comment_id, found["j-2"].comment_id) == ("701", "702")


def test_an_unregistered_verdict_is_not_tied_to_a_build(db: Db) -> None:
    db.job("j-build", created_at=100.0, state="failed")
    db.job("j-review", created_at=150.0, state="failed", action="review", recipient="codex")
    db.handled("901", "rejected-unregistered-verdict", 200.0)

    found = _by_job(db)

    assert found["j-build"].comment_id is None
    assert found["j-review"].comment_id == "901"
    assert found["j-review"].reason == "rejected-unregistered-verdict"


def test_handoff_refused_by_the_check(db: Db) -> None:
    db.job("j-invalid", created_at=100.0, state="failed")
    db.event("j-invalid", "run-exited", "orch job run's command on pc: exit 0", 150.0)
    db.event("j-invalid", "submitted-invalid", "handoff 801: head names abc, the PR is at def", 151.0)

    item = _by_job(db)["j-invalid"]

    assert item.comment_id == "801"
    assert item.result == "rejected"
    assert item.reason == "submitted-invalid: head names abc, the PR is at def"


def test_killed_run_without_a_handoff(db: Db) -> None:
    db.job("j-killed", created_at=100.0, state="failed")
    db.event("j-killed", "run-died", "orch job run's command on pc: killed by SIGTERM (exit 143)", 150.0)

    item = _by_job(db)["j-killed"]

    assert (item.host, item.exit_code, item.exit) == ("pc", 143, "killed by SIGTERM (exit 143)")
    assert item.comment_id is None
    assert (item.result, item.reason) == ("none", "no-handoff")


def test_other_tickets_are_left_out(db: Db) -> None:
    db.job("j-mine", created_at=100.0)
    db.job("j-other", created_at=100.0, ticket="999")

    assert [item.job_id for item in trace.attempts(db.path, REPO, TICKET)] == ["j-mine"]


def test_the_database_is_opened_read_only(db: Db, monkeypatch: pytest.MonkeyPatch) -> None:
    db.job("j-clean", created_at=100.0, handoff="501")
    db.handled("501", "queued-review", 170.0)
    opened: list[str] = []
    real = sqlite3.connect

    def spy(database: str, *args: object, **kwargs: object) -> sqlite3.Connection:
        opened.append(str(database))
        gc.collect()
        return real(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("trace ran a subprocess"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("trace ran a subprocess"))
    gc.collect()
    before = db.path.read_bytes()

    assert cli.main(["trace", f"{REPO}#{TICKET}", "--db", str(db.path)]) == 0

    assert opened and all(name.endswith("?mode=ro") for name in opened)
    assert db.path.read_bytes() == before


def test_a_missing_database_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "absent.db"

    assert cli.main(["trace", f"{REPO}#{TICKET}", "--db", str(path)]) == 1
    assert not path.exists()


def test_cli_prints_each_attempt(db: Db, capsys: pytest.CaptureFixture[str]) -> None:
    db.job("j-clean", created_at=100.0, handoff="501")
    db.event("j-clean", "run-exited", "orch job run's command on pc: exit 0", 150.0)
    db.handled("501", "queued-review", 170.0)

    assert cli.main(["trace", URL, "--db", str(db.path)]) == 0

    out = capsys.readouterr().out
    for part in ("j-clean", "pc", "exit 0", f"{URL}#issuecomment-501", "accepted", "queued-review"):
        assert part in out


def test_cli_json(db: Db, capsys: pytest.CaptureFixture[str]) -> None:
    db.job("j-unreg", created_at=100.0, state="failed")
    db.event("j-unreg", "run-exited", "orch job run's command on box: exit 0", 150.0)
    db.handled("601", "rejected-unregistered-ready", 180.0)

    assert cli.main(["trace", f"{REPO}#{TICKET}", "--db", str(db.path), "--json"]) == 0

    [row] = json.loads(capsys.readouterr().out)
    assert row["job_id"] == "j-unreg"
    assert row["host"] == "box"
    assert row["exit_code"] == 0
    assert row["comment_url"] == f"{URL}#issuecomment-601"
    assert (row["result"], row["reason"]) == ("rejected", "rejected-unregistered-ready")
    assert row["queue"]["wait_record"] == "none-observed"
    assert row["queue"]["wait_seconds"] is None


def test_cli_rejects_a_bad_ticket(db: Db) -> None:
    assert cli.main(["trace", "not-a-ticket", "--db", str(db.path)]) == 2


@pytest.mark.job_bound
def test_a_stale_ready_head_is_rejected(tmp_path: Path) -> None:
    dispatcher, queue = test_dispatcher.setup(tmp_path)
    _enqueue(queue, "build", "claude")
    build = _claim(queue, "claude")
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-old")
    dispatcher.process(_ready("ready-old", head=OLD_HEAD))
    assert test_dispatcher.handled_outcome(queue, "ready-old") == "stale-ready-head"

    [item] = trace.attempts(queue.path, "owner/repo", "42")

    assert item.comment_id == "ready-old"
    assert (item.result, item.reason) == ("rejected", "stale-ready-head")


def test_a_failed_pre_ready_check_rejects_the_ready(tmp_path: Path) -> None:
    _, queue = test_dispatcher.setup(tmp_path)
    _enqueue(queue, "build", "claude")
    build = _claim(queue, "claude")
    queue.record_invalid_handoff(
        build.id,
        owner="claude",
        comment_id="ready-failed",
        detail="pre_ready failed: exit 1",
        event=PRE_READY_FAILED,
    )
    queue.finish(build.id, owner="claude", handoff_comment_id=None)

    [item] = trace.attempts(queue.path, "owner/repo", "42")

    assert item.comment_id == "ready-failed"
    assert (item.result, item.reason) == ("rejected", "pre-ready-failed: pre_ready failed: exit 1")


@pytest.mark.job_bound
def test_an_unregistered_ready_goes_to_the_fix_that_followed_the_build(tmp_path: Path) -> None:
    now = [100.0]
    dispatcher, queue = test_dispatcher.setup(tmp_path, now)
    _enqueue(queue, "build", "claude")
    build = _claim(queue, "claude")
    now[0] = 150.0
    queue.finish(build.id, owner="claude", handoff_comment_id=None)
    queue.mark_failure_handled(build.id)
    now[0] = 300.0
    _enqueue(queue, "fix", "claude")
    fix = _claim(queue, "claude")
    now[0] = 350.0
    queue.finish(fix.id, owner="claude", handoff_comment_id=None)
    queue.mark_failure_handled(fix.id)
    now[0] = 400.0
    dispatcher.process(_ready("ready-from-fix", created_at=340.0))
    assert test_dispatcher.handled_outcome(queue, "ready-from-fix") == "rejected-unregistered-ready"

    found = {item.job_id: item for item in trace.attempts(queue.path, "owner/repo", "42")}

    assert (found[build.id].comment_id, found[build.id].reason) == (None, "no-handoff")
    assert found[fix.id].comment_id == "ready-from-fix"
    assert (found[fix.id].result, found[fix.id].reason) == ("rejected", "rejected-unregistered-ready")


def _device(name: str) -> Device:
    return Device(
        name=name,
        slot_max=1,
        harnesses={"codex": "codex-bot"},
        tailscale_name=f"{name}.example.ts.net",
        workdir_root="/home/work",
    )


def test_a_requeued_job_shows_its_current_host_and_the_earlier_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "orch.db"
    now = [100.0]
    queue = SQLiteJobQueue(db, clock=lambda: now[0])
    old = _device("old-host")
    pool = DevicePool(queue, MachinesConfig(devices=(old,)))
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="7",
            action="build",
            recipient="codex",
            source_comment_id="go",
            timeout_seconds=5400,
        ),
        dedupe_key="retry",
    )
    _, placement = pool.claim("codex")
    with queue.connect() as connection:
        _ensure_job_events(connection)
    now[0] = 150.0
    PlacedRun(pool, placement, old, "codex", print, None, "codex-default", None).ended(1)
    queue.finish(job.id, owner="codex", handoff_comment_id=None)
    now[0] = 200.0
    with queue.connect() as connection:
        assert requeue_usage_limited(connection, job.id, now=now[0], reason="usage limit lifted")
    current, _ = DevicePool(queue, MachinesConfig(devices=(_device("current-host"),))).claim("codex")
    assert current.state == "running"
    capsys.readouterr()

    [item] = trace.attempts(db, "owner/repo", "7")

    assert (item.state, item.host, item.exit, item.exit_code) == ("running", "current-host", None, None)
    assert len(item.earlier_exits) == 1
    assert "old-host" in item.earlier_exits[0] and "exit 1" in item.earlier_exits[0]
    assert cli.main(["trace", "owner/repo#7", "--db", str(db)]) == 0
    assert capsys.readouterr().out.rstrip("\n").endswith("\t" + item.earlier_exits[0])


def _place(path: Path, job_id: str, device: str, at: float) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS device_slots (job_id TEXT PRIMARY KEY, device TEXT,"
            " harness TEXT, os_user TEXT, placed_at REAL)"
        )
        connection.execute(
            "INSERT INTO device_slots VALUES (?, ?, ?, ?, ?)",
            (job_id, device, device, f"{device}-bot", at),
        )


def _replay_four_reviews(rig, control: str) -> dict[str, object]:
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    reviews = [codex_review(queue, dedupe=f"review-{n}") for n in range(4)]
    lane_limited(queue, "codex", now[0])
    start = now[0]
    if control == "waited":
        headroom(queue, "gemini", 0.99, now[0])
        for _ in range(2):
            dispatcher.reconcile_jobs()
            now[0] += 10
    headroom(queue, "gemini", 0.10, now[0])
    dispatcher.reconcile_jobs()
    rerouted_at = now[0]
    successors = {
        job.dedupe_key.removeprefix("failover:"): job for job in jobs(queue)[4:]
    }
    for review in reviews:
        _place(queue.path, successors[review.id].id, "gemini", rerouted_at + 5)
    rows = trace.attempts(queue.path, "owner/repo", "42")
    return {
        "queue": queue,
        "reviews": reviews,
        "successors": successors,
        "start": start,
        "rerouted_at": rerouted_at,
        "rows": [item.job_id for item in rows],
        "found": {item.job_id: item for item in rows},
    }


WAIT = "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit"


@pytest.mark.parametrize("control", ["waited", "immediate"])
def test_queue_wait_tells_a_recorded_wait_from_no_earlier_observation(rig, control: str) -> None:
    run = _replay_four_reviews(rig, control)
    found, rows, start, rerouted_at = run["found"], run["rows"], run["start"], run["rerouted_at"]

    assert sorted(cancellations(run["queue"])) == sorted(
        (review.id, "rerouted-exhausted-harness") for review in run["reviews"]
    )
    for review in run["reviews"]:
        original, successor = found[review.id], found[run["successors"][review.id].id]
        assert (original.recipient, successor.recipient) == ("codex", "gemini")
        assert original.queue.disposition == "rerouted"
        assert original.queue.origin_row == rows.index(review.id)
        assert original.queue.successor_row == rows.index(successor.job_id)
        assert original.queue.picked_up_at is original.queue.wait_seconds is None
        assert successor.queue.origin_row == rows.index(review.id)
        assert successor.queue.successor_row is None
        assert successor.queue.enqueued_at == review.created_at == 100.0
        assert successor.created_at == rerouted_at
        assert successor.queue.disposition == "queued"
        assert successor.queue.picked_up_at == rerouted_at + 5
        assert successor.queue.wait_seconds == rerouted_at + 5 - 100.0
        for item in (original, successor):
            if control == "waited":
                assert item.queue.wait_record == "recorded"
                assert (item.queue.first_wait_at, item.queue.last_wait_at) == (start, start + 10)
                assert item.queue.first_wait == item.queue.last_wait == WAIT
            else:
                assert item.queue.wait_record == "none-observed"
                assert item.queue.first_wait_at is item.queue.last_wait_at is None
                assert item.queue.first_wait is item.queue.last_wait is None


def test_an_earlier_eligible_check_differs_from_no_earlier_check(rig) -> None:
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    checked = codex_review(queue, dedupe="checked")
    dispatcher.reconcile_jobs()
    now[0] = 105.0
    unchecked = codex_review(queue, dedupe="unchecked")
    lane_limited(queue, "codex", now[0])
    headroom(queue, "gemini", 0.10, now[0])
    now[0] = 110.0
    dispatcher.reconcile_jobs()

    successors = {job.dedupe_key.removeprefix("failover:"): job for job in jobs(queue)[2:]}
    found = {item.job_id: item for item in trace.attempts(queue.path, "owner/repo", "42")}
    pairs = {
        review.id: (found[review.id].queue, found[successors[review.id].id].queue)
        for review in (checked, unchecked)
    }
    for queue_wait in pairs[checked.id]:
        assert (queue_wait.source_check, queue_wait.eligible_at) == ("eligible-observed", 100.0)
    for queue_wait in pairs[unchecked.id]:
        assert (queue_wait.source_check, queue_wait.eligible_at) == ("none-observed", None)

    def shared(queue_wait):
        shown = asdict(queue_wait)
        for field in ("source_check", "eligible_at", "enqueued_at", "origin_row", "successor_row"):
            shown.pop(field)
        return shown

    for original, successor in zip(pairs[checked.id], pairs[unchecked.id]):
        assert shared(original) == shared(successor)
    for original, _ in pairs.values():
        assert original.picked_up_at is original.wait_seconds is None
        assert original.wait_record == "none-observed"
        assert original.disposition == "rerouted"
    assert decisions(queue, checked.id)[-1] == decisions(queue, unchecked.id)[-1]
    assert decisions(queue, checked.id)[-1][2].startswith("reroute ")


def test_missing_history_is_never_a_zero_wait(tmp_path: Path) -> None:
    db = Db(tmp_path / "orch.db")
    db.job("j-orphan", created_at=300.0, state="running")
    with sqlite3.connect(db.path) as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = 'j-orphan'",
            (json.dumps({"failover_of": "j-gone"}),),
        )
    _place(db.path, "j-orphan", "gemini", 300.0)
    db.job("j-waiting", created_at=100.0, state="queued")
    for job_id, detail in (
        ("j-loop-a", json.dumps({"failover_of": "j-loop-b"})),
        ("j-loop-b", json.dumps({"failover_of": "j-loop-a"})),
        ("j-garbled", "{not json"),
    ):
        db.job(job_id, created_at=200.0, state="running")
        with sqlite3.connect(db.path) as connection:
            connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (detail, job_id))
        _place(db.path, job_id, "gemini", 250.0)

    found = _by_job(db)

    for job_id in ("j-loop-a", "j-loop-b", "j-garbled"):
        broken = found[job_id].queue
        assert (broken.origin_row, broken.enqueued_at, broken.wait_seconds) == (None, None, None)

    orphan = found["j-orphan"].queue
    assert (orphan.origin_row, orphan.enqueued_at, orphan.wait_seconds) == (None, None, None)
    assert orphan.picked_up_at == 300.0
    waiting = found["j-waiting"].queue
    rows = [item.job_id for item in trace.attempts(db.path, REPO, TICKET)]
    assert (waiting.origin_row, waiting.enqueued_at) == (rows.index("j-waiting"), 100.0)
    assert waiting.picked_up_at is waiting.wait_seconds is None

    bare = tmp_path / "bare.db"
    SQLiteJobQueue(bare, clock=lambda: 0.0)
    with sqlite3.connect(bare) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'job_events'"
        ).fetchone() is None
    with sqlite3.connect(bare) as connection:
        connection.execute(
            "INSERT INTO jobs (id, dedupe_key, repo, ticket_id, action, recipient,"
            " source_comment_id, timeout_seconds, generation, attempt, detail, state,"
            " created_at, last_activity_at) VALUES ('j-bare', 'j-bare', ?, ?, 'build',"
            " 'claude', 'c0', 7200, 1, 1, '{}', 'queued', 100.0, 100.0)",
            (REPO, TICKET),
        )
    [item] = trace.attempts(bare, REPO, TICKET)
    assert item.queue.wait_record == "none-observed"
    assert item.queue.wait_seconds is None


def test_a_reset_queue_timeout_keeps_the_original_enqueue(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    now = [100.0]
    queue = SQLiteJobQueue(path, clock=lambda: now[0])
    with queue.connect() as connection:
        _ensure_job_events(connection)
    pool = DevicePool(queue, MachinesConfig(devices=(_device("box"),)))
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="8",
            action="review",
            recipient="codex",
            source_comment_id="go",
            timeout_seconds=5400,
        ),
        dedupe_key="reset",
    )
    now[0] = 150.0
    pool.claim("codex")
    with queue.connect() as connection:
        connection.execute("UPDATE device_slots SET runner_pid = 4242 WHERE job_id = ?", (job.id,))
    now[0] = 200.0
    assert pool.requeue_unstarted(job.id, owner="codex", runner=4242, reason="preflight")
    with queue.connect() as connection:
        reset = connection.execute(
            "SELECT created_at, last_activity_at FROM jobs WHERE id = ?", (job.id,)
        ).fetchone()
    assert tuple(reset) == (100.0, 200.0)
    now[0] = 260.0
    pool.claim("codex")

    [item] = trace.attempts(path, "owner/repo", "8")

    assert item.queue.enqueued_at == 100.0
    assert item.queue.picked_up_at == 260.0
    assert item.queue.wait_seconds is None


def test_a_queue_release_keeps_the_clock_and_loses_the_first_pickup(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    now = [100.0]
    queue = SQLiteJobQueue(path, clock=lambda: now[0])
    with queue.connect() as connection:
        _ensure_job_events(connection)
    pool = DevicePool(queue, MachinesConfig(devices=(_device("box"),)))
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="9",
            action="review",
            recipient="codex",
            source_comment_id="go",
            timeout_seconds=5400,
        ),
        dedupe_key="release",
    )
    now[0] = 150.0
    pool.claim("codex")
    now[0] = 180.0
    queue.release(job.id, owner="codex")
    now[0] = 220.0
    pool.claim("codex")

    [item] = trace.attempts(path, "owner/repo", "9")

    with queue.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM job_events").fetchone()[0] == 0
    assert (item.queue.enqueued_at, item.queue.picked_up_at) == (100.0, 220.0)
    assert item.queue.wait_seconds == 120.0


QUEUE_WAIT_DOC =Path(__file__).resolve().parent.parent / "docs/architecture/queue-wait.md"


def _queue_wait_scenario(rig, scenario: str) -> SQLiteJobQueue:
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    codex_review(queue)
    if scenario == "eligible":
        dispatcher.reconcile_jobs()
        now[0] += 10
        lane_limited(queue, "codex", now[0])
        headroom(queue, "gemini", 0.99, now[0])
        dispatcher.reconcile_jobs()
        return queue
    lane_limited(queue, "codex", now[0])
    if scenario == "legacy":
        now[0] += 10
    else:
        headroom(queue, "gemini", 0.99, now[0])
        for _ in range(2):
            dispatcher.reconcile_jobs()
            now[0] += 10
    if scenario == "queued":
        return queue
    headroom(queue, "gemini", 0.10, now[0])
    dispatcher.reconcile_jobs()
    now[0] += 5
    placed, _ = DevicePool(queue, dispatcher.devices.config).claim("gemini")
    assert placed.id == jobs(queue)[1].id
    if scenario == "legacy":
        with queue.connect() as connection:
            connection.execute("DELETE FROM job_events WHERE event LIKE 'queue-decision%'")
    return queue


def _trace_json(queue: SQLiteJobQueue, capsys: pytest.CaptureFixture[str]) -> list[dict]:
    capsys.readouterr()
    assert cli.main(["trace", "owner/repo#42", "--db", str(queue.path), "--json"]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("scenario", ["legacy", "queued", "rerouted", "eligible"])
def test_queue_wait_examples_match_the_doc(
    rig, scenario: str, capsys: pytest.CaptureFixture[str]
) -> None:
    queue = _queue_wait_scenario(rig, scenario)
    shown = [row["queue"] for row in _trace_json(queue, capsys)]

    example = QUEUE_WAIT_DOC.read_text().split("```json\n", 1)[1].split("```", 1)[0]
    assert shown == json.loads(example)[scenario]


def test_reroute_basis_survives_overwritten_usage_and_reopen(tmp_path: Path, monkeypatch) -> None:
    runs = {}
    for arm in ("refresh", "expired"):
        with monkeypatch.context() as patch:
            _, queue, _, original = _basis_arm(tmp_path / arm, patch, arm)
        later = 100.0 + 7200
        for harness in ("codex", "gemini"):
            headroom(queue, harness, 0.5, later)
        runs[arm] = queue, original
    stored = {}
    for arm, (queue, _) in runs.items():
        with queue.connect() as connection:
            stored[arm] = usage_readings.stored(connection)
    assert stored["refresh"] == stored["expired"]

    for arm, basis in (("refresh", "fresh-headroom"), ("expired", "no-fresh-reading")):
        queue, original = runs[arm]
        rows = trace.attempts(queue.path, "owner/repo", "42")
        assert [(item.job_id == original.id, item.queue.reroute_basis) for item in rows] == [
            (True, basis), (False, basis),
        ]


@pytest.mark.parametrize("history", ["legacy", "untokened", "never-rerouted"])
def test_a_legacy_reroute_reads_basis_unknown(rig, history: str) -> None:
    queue = _queue_wait_scenario(rig, "queued" if history == "never-rerouted" else "legacy")
    if history == "untokened":
        original = jobs(queue)[0]
        with sqlite3.connect(queue.path) as connection:
            connection.execute(
                "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event,"
                " detail, recorded_at) VALUES (?, 'owner/repo', '42', 'review', 'codex',"
                " 'queue-decision', ?, 110.0)",
                (original.id, REROUTED),
            )

    bases = [item.queue.reroute_basis for item in trace.attempts(queue.path, "owner/repo", "42")]

    assert bases == ([None] if history == "never-rerouted" else ["unknown", "unknown"])


FORGED_ELIGIBLE = "eligible source=available account=sentinel@example.com on sentinel-host Rate limit org-SENTINEL"
FORGED_REROUTE = f"{REROUTED} basis=fresh-headroom account=sentinel@example.com 0.943217"
FORGED_MOVE = "retargeted queued review from codex to cursor reason=Rate limit hit for org-SENTINEL token=sk-SENTINEL"


def test_queue_wait_output_holds_no_identifiers_or_raw_text(
    rig, capsys: pytest.CaptureFixture[str]
) -> None:
    queue = _queue_wait_scenario(rig, "rerouted")
    assert all(
        (item.queue.source_check, item.queue.eligible_at) == ("none-observed", None)
        for item in trace.attempts(queue.path, "owner/repo", "42")
    )
    original, successor = jobs(queue)
    forged = "wait source=quota-or-account-limit codex=Rate limit hit for org-SENTINEL token=sk-SENTINEL"
    with sqlite3.connect(queue.path) as connection:
        connection.execute(
            "UPDATE jobs SET detail = json_set(detail, '$.account', 'sentinel@example.com',"
            " '$.request_body', 'SENTINEL-REQUEST-BODY') WHERE id = ?",
            (original.id,),
        )
        connection.execute(
            "UPDATE device_slots SET device = 'sentinel-device', os_user = 'sentinel-user'"
            " WHERE job_id = ?",
            (successor.id,),
        )
        for job_id, event, detail, at in (
            (original.id, RUN_EXITED, "exit 1 on sentinel-host: SENTINEL-PROVIDER-MESSAGE", 112.0),
            (original.id, "queue-decision-last", forged, 115.0),
            (original.id, "queue-decision", FORGED_ELIGIBLE, 114.0),
            (original.id, "rerouted", FORGED_MOVE, 116.0),
            (original.id, "queue-decision", FORGED_REROUTE, 121.0),
        ):
            connection.execute(
                "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event,"
                " detail, recorded_at) VALUES (?, 'owner/repo', '42', 'review', 'codex', ?, ?, ?)",
                (job_id, event, detail, at),
            )

    with queue.connect() as connection:
        usage_readings.store(
            connection, harness="codex", bot="sentinel-bot", device="sentinel-device", job_id=original.id,
            readings=[usage_readings.Reading("five_hour", 0.123456, 4242, 116.0)],
        )
        usage_readings.store(
            connection, harness="gemini", bot="gemini-bot", device="gemini", job_id=successor.id,
            readings=[usage_readings.Reading("five_hour", 0.943217, 4242, 116.0)],
        )
        account_doctor.hold(
            connection, "sentinel-account", "codex", "runtime", account_doctor.NOT_LOGGED_IN, 116.0
        )

    rows = _trace_json(queue, capsys)
    shown = json.dumps([row["queue"] for row in rows])

    assert json.loads(successor.request.detail)["failover_of"] == original.id
    for secret in (
        original.id, successor.id, "sentinel", "SENTINEL", "sk-", "org-", "Rate limit", "123456", "4242",
        "943217", "056783", "5.7", "0.02", "0.1",
    ):
        assert secret not in shown
    for row in rows:
        assert (row["queue"]["first_wait"], row["queue"]["first_wait_at"]) == (WAIT, 100.0)
        assert (row["queue"]["last_wait"], row["queue"]["last_wait_at"]) == ("unknown", 115.0)
        assert (row["queue"]["source_check"], row["queue"]["eligible_at"]) == ("unknown", 114.0)
        assert row["queue"]["reroute_basis"] == "unknown"
        assert row["queue"]["moves"] == [
            {"at": 116.0, "moved_from": None, "moved_to": None, "reason": "unknown"}
        ]


@pytest.mark.parametrize("path", ["in-place", "legacy", "failover"])
def test_in_place_move_keeps_queue_age_and_reviewer_chronology(
    tmp_path: Path, monkeypatch, path: str
) -> None:
    dispatcher, queue, now, config = routing._rig(tmp_path, monkeypatch)
    before_cursor = {
        "shares": {
            harness: block for harness, block in routing.CODEX_THEN_CURSOR["shares"].items() if harness != "cursor"
        },
        "pools": {"review": routing._pool("codex", "claude", "gemini")},
    }
    v1 = routing._save_settings(queue, config, before_cursor, now=now[0])
    headroom(queue, "gemini", 0.99, now[0])
    go = test_dispatcher.comment("go-1", routing._go(), author="grok-login", created_at=1)
    dispatcher.process(test_dispatcher.ticket(go, factory_config=routing.ROUTED))
    build = queue.claim("claude")
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
    t = routing._ready_ticket()
    dispatcher.process(t)
    [review] = [job for job in jobs(queue) if job.request.action == "review"]
    lane_limited(queue, "codex", now[0])
    for _ in range(2):
        dispatcher.reconcile_jobs()
        now[0] += 10
    now[0] = 120.0
    routing._save_settings(queue, config, routing.CODEX_THEN_CURSOR, now=now[0], expect=v1)
    if path == "failover":
        dispatcher.reconcile_jobs()
    else:
        dispatcher.process(t)
    if path == "legacy":
        with queue.connect() as connection:
            connection.execute(
                "UPDATE job_events SET detail = 'retargeted queued review from codex to cursor'"
                " WHERE event = 'rerouted'"
            )
    now[0] = 125.0
    placed, _ = DevicePool(queue, dispatcher.devices.config).claim("cursor")

    rows = trace.attempts(queue.path, "owner/repo", "42")
    reviews = [item for item in rows if item.action == "review"]
    found = reviews[-1].queue
    origin = next(item for item in reviews if item.job_id == review.id)
    assert origin.created_at == found.enqueued_at == 100.0
    assert (found.first_wait_at, found.last_wait_at) == (100.0, 110.0)
    assert found.first_wait == found.last_wait == (
        "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit"
    )
    assert (found.picked_up_at, found.wait_seconds) == (125.0, 25.0)
    assert (found.disposition, found.successor_row) == ("running", None)
    if path == "failover":
        assert [item.recipient for item in reviews] == ["codex", "cursor"]
        assert cancellations(queue) == [(review.id, "rerouted-exhausted-harness")]
        assert origin.queue.disposition == "rerouted"
        assert origin.queue.successor_row == rows.index(reviews[-1])
        assert origin.queue.moves == found.moves == ()
        return
    assert [(item.job_id, item.recipient, item.attempt, item.state) for item in reviews] == [
        (review.id, "cursor", 1, "running")
    ]
    assert placed.id == review.id
    assert cancellations(queue) == []
    assert "retry_of" not in json.loads(placed.request.detail)
    reason = "unknown" if path == "legacy" else "quota-or-account-limit"
    assert found.moves == (trace.Move(120.0, "codex", "cursor", reason),)
