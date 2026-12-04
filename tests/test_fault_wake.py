import json
import sqlite3
import threading
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lib import fault_wake
from lib.dashboard import LOG_TAIL_BYTES, open_readonly
from lib.dispatcher import Dispatcher
from lib.fault_wake import hand_fault
from lib.grok_delivery import PullDriverDelivery
from lib.orchestrator_pull import ack_wake, claim_next, finish_wake
from lib.queue import JobRequest, SQLiteJobQueue
from tests.test_dispatcher import FakeReviewActions

REPO = "maxharris1/factory"
TOKEN = "ghp_" + "dummy1234" * 4
BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
END = "-----END " + "PRIVATE KEY-----"


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.delenv("ORCH_POLL_LOG", raising=False)
    return SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 1000)


def submit(queue, request_id, device="mac", text="probe timed out"):
    return hand_fault(queue, REPO, request_id=request_id, fault="unreachable",
                      device=device, text=text, actor="operator")


def deliver(queue):
    dispatcher = Dispatcher(
        queue.path, queue, trusted_logins={"github": {"maxharris1": {"grok-bot"}}},
        review_actions=FakeReviewActions(), grok_delivery=PullDriverDelivery(),
    )
    dispatcher.reconcile_jobs()


@pytest.mark.parametrize("device", ["mac", None])
def test_claim_returns_fault_evidence(queue, monkeypatch, tmp_path, device):
    lines = []
    for n in range(50):
        lines.extend([f"health: device-probe mac failed: try {n}", f"health: device-probe mac-mini failed: try {n}"])
    lines.extend([f"mac-mini: {BEGIN}", "mac hidden-key-body", END, f"mac: retry {TOKEN}"])
    log = tmp_path / ("custom.log" if device else "poller.log")
    if device:
        monkeypatch.setenv("ORCH_POLL_LOG", str(log))
    log.write_text("\n".join(lines) + "\n")
    result = hand_fault(queue, REPO, request_id="req", fault="unreachable", device=device,
                        text=f"diagnostic {TOKEN}\n{BEGIN}\nshort-text-body\n{END}", actor="operator")
    [job] = queue.outstanding()
    assert result.result == "applied" and result.wake_job_id == job.id
    assert job.request.recipient == "grok"
    deliver(queue)
    claim = claim_next(queue.path, claimer="driver")
    assert claim.job_id == claim.wake["job_id"] == job.id
    assert claim.wake["repo"] == REPO and claim.wake["action"] == "fault-to-driver"
    assert claim.wake["ticket_id"] == f"fault@unreachable:{device or 'all'}"
    assert claim.wake["detail"] == job.request.detail
    detail = json.loads(claim.wake["detail"])
    assert detail["fault"] == "unreachable" and detail["device"] == device and detail["by"] == "operator"
    assert "diagnostic" in detail["text"] and "diagnostic" in detail["detail"]
    for sentinel in (TOKEN, BEGIN, END, "hidden-key-body", "short-text-body"):
        assert sentinel not in job.request.detail
    recent = detail["log"]
    assert len(recent) == 40 and recent[-1].startswith("mac: retry ")
    if device:
        assert recent[:-1] == [f"health: device-probe mac failed: try {n}" for n in range(11, 50)]
    else:
        assert recent[:36] == lines[64:100]


def test_redacts_key_whose_begin_scrolled_out(queue, tmp_path):
    log = tmp_path / "poller.log"
    log.write_text(BEGIN + "\n" + "x" * LOG_TAIL_BYTES + "\nshort-body\n" + END + "\nmac recovered\n")
    submit(queue, "req", device=None)
    [job] = queue.outstanding()
    assert "short-body" not in job.request.detail
    assert json.loads(job.request.detail)["log"][-1] == "mac recovered"


def test_replay_and_finish(queue):
    opened = submit(queue, "first")
    [job] = queue.outstanding()
    assert json.loads(job.request.detail)["log"] == []
    assert submit(queue, "first", text="changed") == opened

    def refuse(stage):
        result = submit(queue, stage, text="changed")
        assert (result.result, result.error, result.wake_job_id) == ("refused", "already-handed", None)
        with queue.connect() as conn:
            assert [tuple(row) for row in conn.execute("SELECT id, detail FROM jobs")] == [(job.id, job.request.detail)]
        return result

    refused = refuse("before-delivery")
    deliver(queue)
    refuse("after-delivery")
    claim = claim_next(queue.path, claimer="driver")
    assert claim.job_id == opened.wake_job_id
    refuse("claimed")
    assert ack_wake(queue.path, claim.job_id, lease_token=claim.lease_token)
    refuse("acked")
    assert finish_wake(queue.path, claim.job_id, lease_token=claim.lease_token)

    queue = SQLiteJobQueue(queue.path, clock=queue.clock)
    assert submit(queue, "first", text="different") == opened
    assert submit(queue, "before-delivery") == refused
    second = submit(queue, "next", text="second fault")
    assert second.result == "applied" and second.wake_job_id != opened.wake_job_id
    deliver(queue)
    next_claim = claim_next(queue.path, claimer="driver")
    assert next_claim.job_id == second.wake_job_id
    assert json.loads(next_claim.wake["detail"])["text"] == "second fault"


def test_concurrent_requests_and_independent_devices(queue):
    barrier = threading.Barrier(2)

    def race(request_id):
        worker = SQLiteJobQueue(queue.path, clock=queue.clock)
        barrier.wait(timeout=5)
        return submit(worker, request_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, ("race-a", "race-b")))
    [job] = queue.outstanding()
    assert sorted((r.result, r.error, r.wake_job_id) for r in results) == [
        ("applied", None, job.id), ("refused", "already-handed", None)]
    for device in ("mac-mini", None, "all"):
        assert submit(queue, f"independent-{device}", device=device).result == "applied"


def test_competing_request_opens_fault_during_log_read(queue, tmp_path, monkeypatch):
    log = tmp_path / "poller.log"
    log.write_text("mac probe failed\n")
    open_file = Path.open
    reads = 0

    def compete(path, *args, **kwargs):
        nonlocal reads
        if path == log:
            reads += 1
            if reads == 1:
                assert submit(queue, "winner").result == "applied"
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr("lib.queue.BUSY_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(Path, "open", compete)
    result = submit(queue, "contender")
    assert result.error == "already-handed"
    [job] = queue.outstanding()
    assert job.request.source_comment_id == "owner-fault:winner"
    assert submit(queue, "contender") == result
    assert submit(queue, "winner").wake_job_id == job.id
    assert submit(queue, "duplicate").error == "already-handed"
    assert reads == 2


def test_log_rotated_before_open(queue, tmp_path, monkeypatch):
    log = tmp_path / "poller.log"
    log.touch()
    open_file = Path.open

    def rotate(path, *args, **kwargs):
        if path == log:
            path.unlink()
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", rotate)
    assert submit(queue, "rotated").result == "applied"
    [job] = queue.outstanding()
    assert json.loads(job.request.detail)["log"] == []


def test_redacts_key_with_overlong_opening_line(queue, tmp_path):
    (tmp_path / "poller.log").write_text("x" * 5000 + BEGIN + "\nmac key-fragment\n")
    submit(queue, "req")
    [job] = queue.outstanding()
    assert "key-fragment" not in job.request.detail


def test_running_legacy_delivery_and_terminal_failure(queue):
    opened = submit(queue, "first")
    job = queue.claim("grok")
    assert job.id == opened.wake_job_id
    with queue.connect() as conn:
        conn.execute(
            "INSERT INTO driver_inbox (job_id, inbox_repo, inbox_number, body, status, created_at) "
            "VALUES (?, ?, 1, '', 'posted', 1000)", (job.id, REPO),
        )
    assert submit(queue, "while-running").error == "already-handed"
    assert queue.mark_timed_out(job)
    deliver(queue)
    assert queue.unhandled_failures() == () and queue.outstanding() == ()
    assert claim_next(queue.path, claimer="driver") is None
    assert submit(queue, "after-failure").result == "applied"


def open_faults(queue, repo=REPO):
    with closing(open_readonly(queue.path)) as conn:
        return fault_wake.read_open_faults(conn, repo)


def test_open_fault_projection_follows_pull_lifecycle(queue):
    assert open_faults(queue) == {}
    opened = submit(queue, "first")
    expected = {("unreachable", "mac"): "1970-01-01T00:16:40Z"}
    assert open_faults(queue) == expected
    queue.clock = lambda: 2000
    assert submit(queue, "first", text="changed") == opened
    assert open_faults(queue) == expected

    deliver(queue)
    assert open_faults(queue) == expected
    claim = claim_next(queue.path, claimer="driver")
    assert claim.job_id == opened.wake_job_id
    assert open_faults(queue) == expected
    assert ack_wake(queue.path, claim.job_id, lease_token=claim.lease_token)
    assert open_faults(queue) == expected
    assert finish_wake(queue.path, claim.job_id, lease_token=claim.lease_token)
    assert open_faults(queue) == {}

    assert submit(queue, "second").result == "applied"
    assert open_faults(queue) == {("unreachable", "mac"): "1970-01-01T00:33:20Z"}


def test_open_fault_projection_uses_repo_action_and_canonical_selector(queue):
    for device in (None, "all", "mac"):
        assert submit(queue, f"req-{device}", device=device).result == "applied"
    assert hand_fault(queue, REPO.upper(), request_id="aggregate", fault="down",
                      text="private diagnostic", actor="operator").result == "applied"
    assert hand_fault(queue, "other/repo", request_id="other", fault="unreachable",
                      device="pc", text="private diagnostic", actor="operator").result == "applied"
    for action, ticket, device in (
        ("build", "fault@unreachable:pc", "pc"),
        ("fault-to-driver", "fault@unreachable:wrong", "wrong-device"),
    ):
        queue.enqueue(JobRequest(repo=REPO, ticket_id=ticket, action=action,
                                 recipient="grok", source_comment_id=f"c-{action}", timeout_seconds=100,
                                 detail=json.dumps({"fault": "unreachable", "device": device})),
                      dedupe_key=action)
    queue.enqueue(JobRequest(repo=REPO, ticket_id="fault@down:all", action="fault-to-driver",
                             recipient="grok", source_comment_id="malformed", timeout_seconds=100,
                             detail="not json"), dedupe_key="malformed")
    assert open_faults(queue, REPO.upper()) == {
        ("unreachable", None): "1970-01-01T00:16:40Z",
        ("unreachable", "all"): "1970-01-01T00:16:40Z",
        ("unreachable", "mac"): "1970-01-01T00:16:40Z",
        ("down", None): "1970-01-01T00:16:40Z",
    }


@pytest.mark.parametrize("legacy_inbox", [False, True])
def test_open_fault_projection_legacy_inbox_is_read_only(queue, legacy_inbox):
    opened = submit(queue, "before-inbox")
    with queue.connect() as conn:
        conn.execute("DROP TABLE driver_inbox")
        if legacy_inbox:
            conn.execute("CREATE TABLE driver_inbox (job_id TEXT PRIMARY KEY, status TEXT)")
            conn.execute("INSERT INTO driver_inbox VALUES (?, 'posted')", (opened.wake_job_id,))
    expected = {("unreachable", "mac"): "1970-01-01T00:16:40Z"}
    assert open_faults(queue) == expected
    job = queue.claim("grok")
    assert open_faults(queue) == expected
    assert queue.mark_timed_out(job)
    assert open_faults(queue) == {}


def test_open_fault_projection_absent_jobs_is_read_only(tmp_path):
    db = tmp_path / "empty.db"
    with closing(sqlite3.connect(db)):
        pass
    with closing(open_readonly(db)) as conn:
        assert fault_wake.read_open_faults(conn, REPO) == {}


def test_open_fault_projection_resolves_repo_only_for_open_candidates(queue):
    def no_repo():
        pytest.fail("no open fault wakes should need the local repo")

    assert open_faults(queue, no_repo) == {}
    assert submit(queue, "queued").result == "applied"
    assert open_faults(queue, lambda: None) == {}
    assert open_faults(queue, lambda: REPO) == {
        ("unreachable", "mac"): "1970-01-01T00:16:40Z",
    }
    assert queue.mark_timed_out(queue.claim("grok"))
    assert open_faults(queue, no_repo) == {}
