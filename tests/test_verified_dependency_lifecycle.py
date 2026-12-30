from dataclasses import asdict, replace

import pytest

from lib import queue

REQUEST = queue.JobRequest("Org/Repo", "42", "build", "codex", "1", 600)
EDGE = ("org/repo", "42", "DEP-1")
PIN = queue.VerifiedPin(
    repo="ORG/Repo", ticket_id="42", blocker="DEP-1", consumer="DEP-2",
    pr_repo="org/repo", pr_number=37, source_sha="a" * 40, base_sha="b" * 40,
    artifact_digest="sha256:" + "c" * 64, decided_at=9, checked_at=10, fresh_until=20,
)


@pytest.fixture
def jobs(tmp_path):
    jobs = queue.SQLiteJobQueue(tmp_path / "queue.db", clock=lambda: 12)
    jobs.enqueue(REQUEST, dedupe_key="job")
    with jobs.connect() as db:
        queue.stamp_pin(db, PIN, at=10)
    return jobs


def stale(db):
    queue.mark_pin_stale(db, *EDGE, at=11, stage="recheck", reason_code="moved-head")


def events(db):
    rows = db.execute(
        "SELECT id, repo, ticket_id, blocker, at, stage, outcome, reason_code "
        "FROM verified_pin_events ORDER BY id"
    )
    return [tuple(row) for row in rows]


def test_mark_stale_appends_event_and_keeps_history(jobs):
    with jobs.connect() as db:
        intake = events(db)
        assert intake == [(1, *EDGE, 10, "intake", "fresh", None)]
        stale(db)
        assert events(db) == [*intake, (2, *EDGE, 11, "recheck", "stale", "moved-head")]
        row = db.execute("SELECT * FROM verified_pins").fetchone()
        assert dict(row) == {**asdict(PIN), "repo": "org/repo", "state": "stale"}


def test_stale_pin_refuses_claim(jobs):
    with jobs.connect() as db:
        stale(db)
        queue.stamp_pin(db, replace(PIN, blocker="DEP-3"), at=12)
    assert jobs.claim("codex") is None
    with jobs.connect() as db:
        assert db.execute("SELECT state FROM jobs").fetchone()[0] == "queued"


def test_expired_pin_refuses_claim(jobs):
    jobs.clock = lambda: 20
    assert jobs.claim("codex") is None


def test_stale_pin_allows_driver_wake(jobs):
    wake = jobs.enqueue(replace(REQUEST, action="blocked", recipient="grok"), dedupe_key="wake")
    with jobs.connect() as db:
        stale(db)
    assert jobs.claim("codex") is None
    assert jobs.claim("grok").id == wake.id
    released = jobs.release(wake.id, owner="grok")
    jobs.clock = lambda: 620
    assert jobs.mark_timed_out(released)


@pytest.mark.parametrize("reason", ["expired", "stale"])
def test_pin_hold_prevents_queued_timeout(tmp_path, reason):
    jobs = queue.SQLiteJobQueue(tmp_path / "queue.db", clock=lambda: 10)
    job = jobs.enqueue(REQUEST, dedupe_key="job")
    other = jobs.enqueue(replace(REQUEST, repo="other/repo", recipient="claude"), dedupe_key="other")
    with jobs.connect() as db:
        pin = PIN if reason == "expired" else replace(PIN, fresh_until=700)
        queue.stamp_pin(db, pin, at=10)
        if reason == "stale":
            stale(db)
    jobs.clock = lambda: 620
    assert jobs.claim("codex") is None
    assert not jobs.mark_timed_out(job)
    assert jobs.mark_timed_out(other)
    assert jobs.outstanding() == (job,)
    with jobs.connect() as db:
        rows = db.execute("SELECT job_id FROM job_events WHERE event = 'timed-out'")
        assert [row[0] for row in rows] == [other.id]


def test_pin_expiry_does_not_protect_running_job_from_timeout(jobs):
    running = jobs.claim("codex")
    jobs.clock = lambda: 620
    assert jobs.mark_timed_out(running)


def test_fresh_pin_claims(jobs):
    assert jobs.claim("codex").request == REQUEST


def test_refresh_never_revives_stale_pin(jobs):
    with jobs.connect() as db:
        assert queue.refresh_pin(db, *EDGE, checked_at=11, fresh_until=30)
        assert not queue.pinned_blocked(db, 25)
        assert events(db)[-1] == (2, *EDGE, 11, "recheck", "refreshed", None)
        stale(db)
        history = events(db)
        assert not queue.refresh_pin(db, *EDGE, checked_at=12, fresh_until=40)
        assert events(db) == history
        assert queue.pinned_blocked(db, 12) == {EDGE[:2]}
        queue.stamp_pin(db, replace(PIN, source_sha="d" * 40, decided_at=12), at=12)
        assert events(db) == [*history, (4, *EDGE, 12, "intake", "fresh", None)]
        assert db.execute("SELECT source_sha FROM verified_pins").fetchone()[0] == "d" * 40
    assert jobs.claim("codex").request == REQUEST


@pytest.mark.parametrize("venue", [None, "local", "cloud"])
def test_stale_pin_hidden_from_every_claim_path(jobs, venue):
    jobs.enqueue(replace(REQUEST, detail='{"venue":"cloud"}'), dedupe_key="cloud")
    with jobs.connect() as db:
        assert queue.claim_order(db, "codex", now=10, venue=venue)
        stale(db)
        assert not queue.claim_order(db, "codex", now=12, venue=venue)


def test_restart_without_recheck_refuses_claim_after_expiry(jobs):
    restarted = queue.SQLiteJobQueue(jobs.path, clock=lambda: 19)
    claimed = restarted.claim("codex")
    assert claimed.request == REQUEST
    restarted.release(claimed.id, owner="codex")
    restarted.clock = lambda: 21
    assert restarted.claim("codex") is None
    with restarted.connect() as db:
        assert events(db) == [(1, *EDGE, 10, "intake", "fresh", None)]


def test_unpinned_jobs_claim_exactly_as_before(tmp_path):
    def claims(name, with_pin):
        jobs = queue.SQLiteJobQueue(tmp_path / name, clock=lambda: 12)
        jobs.enqueue(replace(REQUEST, ticket_id="43", action="plan"), dedupe_key="start")
        jobs.enqueue(replace(REQUEST, repo="other/repo", action="fix"), dedupe_key="finish")
        if with_pin:
            with jobs.connect() as db:
                queue.stamp_pin(db, PIN, at=10)
                stale(db)
        return [job.dedupe_key for job in iter(lambda: jobs.claim("codex"), None)]

    assert claims("baseline", False) == claims("pinned", True) == ["finish", "start"]


def test_initialize_on_existing_db_adds_pin_tables(jobs):
    with jobs.connect() as db:
        db.execute("DROP TABLE verified_pins")
        db.execute("DROP TABLE verified_pin_events")
        assert queue.claim_order(db, "codex", now=21)
    reopened = queue.SQLiteJobQueue(jobs.path, clock=lambda: 12)
    with reopened.connect() as db:
        queue.stamp_pin(db, replace(PIN, ticket_id="43"), at=12)
        assert len(events(db)) == 1
    assert reopened.claim("codex").request == REQUEST


def test_invalid_pin_inputs_leave_no_writes(jobs):
    with jobs.connect() as db:
        with pytest.raises(queue.QueueError):
            queue.stamp_pin(db, replace(PIN, decided_at=float("nan")), at=12)
        with pytest.raises(queue.QueueError):
            queue.refresh_pin(db, *EDGE, checked_at=12, fresh_until=12)
        with pytest.raises(queue.QueueError):
            queue.refresh_pin(db, *EDGE, checked_at=12, fresh_until=float("inf"))
        for stage, reason in [("other", "expired"), ("claim", "private details"), ("claim", None)]:
            with pytest.raises(queue.QueueError):
                queue.mark_pin_stale(db, *EDGE, at=12, stage=stage, reason_code=reason)
        with pytest.raises(queue.QueueError):
            queue.pinned_blocked(db, float("nan"))
        assert db.total_changes == 0
