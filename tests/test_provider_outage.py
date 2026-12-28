"""Vendor limit and outage messages: which end a run free of charge, and for how long.

Claude texts are from code.claude.com/docs/en/errors, Codex texts from
codex-rs/protocol/src/error.rs, both read 2026-12-24.
"""

from __future__ import annotations

import io
import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from lib import lane_limit
from lib.job_state import PROVIDER_OUTAGE, REQUEUED_PROVIDER_OUTAGE, REQUEUED_USAGE_LIMIT, USAGE_LIMIT
from lib.telemetry import Scrubber, Session, stream_flags
from lib.usage_readings import Reading, store
from tests.test_usage_limit import START, _build, _events, _feed, _job, _limit

NEW_YORK = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 23, 12, 0, tzinfo=NEW_YORK).timestamp()  # a Wednesday

OVERLOADED = (
    "API Error: Repeated 529 Overloaded errors. The API is at capacity — this is usually temporary. "
    "Try again in a moment. If it persists, check https://status.claude.com."
)
SERVER_ERROR = (
    "API Error: 500 Internal server error. This is a server-side issue, usually temporary — try again in a moment."
)
THROTTLED = "API Error: Server is temporarily limiting requests (not your usage limit)"
RATE_LIMITED_STREAM = (
    "stream disconnected before completion: Rate limit reached for gpt-x in organization o on tokens per min (TPM): "
    "Usage limit reached. Please try again in 11.054s."
)
REFUSED = "Connection refused — a firewall or proxy may be blocking it (ConnectionRefused)"


def claude(text: str, **fields: object) -> dict:
    return {"type": "result", "subtype": "success", "is_error": True, "result": text, **fields}


def codex(text: str) -> dict:
    return {"type": "turn.failed", "error": {"message": text}}


def _at(text: str, now: float = NOON) -> datetime | None:
    limit = lane_limit.detect("claude", claude(text), now)
    assert limit is not None and not limit.outage, text
    return None if limit.resets_at is None else datetime.fromtimestamp(limit.resets_at, NEW_YORK)


@pytest.mark.parametrize("text, reset", [
    ("You've hit your session limit · resets 3:45pm (America/New_York)", datetime(2026, 12, 23, 15, 45)),
    ("You've hit your weekly limit · resets Mon 12:00am (America/New_York)", datetime(2026, 12, 28)),
    ("You've hit your weekly limit · resets Wed 9am (America/New_York)", datetime(2026, 12, 30, 9)),
    ("You've hit your weekly limit · resets Dec 29, 3pm (America/New_York)", datetime(2026, 12, 29, 15)),
    ("You've hit your weekly limit · resets Jan 2, 2027, 3:30pm (America/New_York)", datetime(2027, 1, 2, 15, 30)),
    ("You've hit your Opus limit · resets 3pm (America/New_York)", datetime(2026, 12, 23, 15)),
    ("5-hour limit reached ∙ resets 3pm (America/New_York)", datetime(2026, 12, 23, 15)),
    ("You've hit your org's monthly spend limit · your session limit resets 3:45pm (America/New_York)",
     datetime(2026, 12, 23, 15, 45)),
    ("You've hit your session limit · resets 11:58am (America/New_York)", datetime(2026, 12, 23, 11, 58)),
    ("You've hit your session limit · resets 11am (America/New_York)", datetime(2026, 12, 24, 11)),
    ("You've hit your Sonnet limit", None),
    ("You've hit your team's shared budget · ask your admin to raise it", None),
])
def test_claude_limits_are_limits_with_their_reset(text: str, reset: datetime | None) -> None:
    assert _at(text) == (None if reset is None else reset.replace(tzinfo=NEW_YORK))


@pytest.mark.parametrize("text", [
    "You’ve hit your usage limit for gpt-x. Switch to another model now, or try again at {}.",
    "You’ve hit your usage limit. Try again at {}.",
])
def test_a_codex_limit_reads_the_time_of_a_reset_later_today(text: str) -> None:
    now = datetime(2026, 12, 23, 12, 0).astimezone()
    limit = lane_limit.detect("codex", codex(text.format("3:04 PM")), now.timestamp())
    assert limit == lane_limit.UsageLimit(int(now.replace(hour=15, minute=4).timestamp()))


@pytest.mark.parametrize("text", [
    "You’ve hit your usage limit. Try again at 3:04 PM.",
    "You've hit your weekly limit · resets Mon 12:00am",
])
def test_a_clock_time_without_a_zone_is_not_read_from_another_device(text: str) -> None:
    assert lane_limit.detect("codex", codex(text), NOON, remote=True) == lane_limit.UsageLimit(None)
    dated = lane_limit.detect("codex", codex("You’ve hit your usage limit. Try again at Dec 29th, 2026 3:04 PM."),
                              NOON, remote=True)
    assert dated is not None and dated.resets_at is not None
    zoned = lane_limit.detect("claude", claude("You've hit your session limit · resets 3pm (America/New_York)"),
                              NOON, remote=True)
    assert zoned == lane_limit.UsageLimit(int(NOON) + 3 * 3600)


@pytest.mark.parametrize("time", ["3:75pm", "Mon 3:75pm", "Dec 29, 3:75pm"])
def test_an_impossible_reset_time_is_no_reset(time: str) -> None:
    assert _at(f"You've hit your session limit · resets {time} (America/New_York)") is None


@pytest.mark.parametrize("text", [
    "Quota exceeded. Check your plan and billing details.",
    "Your workspace is out of credits. Add credits to continue.",
])
def test_a_spent_codex_plan_is_a_limit_without_a_reset(text: str) -> None:
    assert lane_limit.detect("codex", codex(text), NOON) == lane_limit.UsageLimit(None)


@pytest.mark.parametrize("harness, event", [
    ("claude", claude(OVERLOADED)),
    ("claude", claude(SERVER_ERROR)),
    ("claude", claude(THROTTLED)),
    ("claude", claude("API Error: Request rejected (429) · this may be a temporary capacity issue.")),
    ("claude", claude(REFUSED)),
    ("claude", claude("Unable to connect to API (ECONNREFUSED)")),
    ("claude", claude("Couldn't connect through your proxy (ERR_PROXY_TUNNEL) — the proxy refused the tunnel")),
    ("claude", claude("API Error: The response stopped arriving. The response above may be incomplete.")),
    ("claude", claude("API Error: Part of the response never arrived. The response above may be incomplete.")),
    ("claude", claude("Opus is experiencing high load, please use /model to switch to Sonnet")),
    ("claude", claude("words of a later release", api_error_status=529)),
    ("claude", claude("words of a later release", api_error_status=429)),
    ("codex", codex("exceeded retry limit, last status: 429 Too Many Requests, request id: r1")),
    ("codex", codex("exceeded retry limit, last status: 503 Service Unavailable")),
    ("codex", codex("unexpected status 500 Internal Server Error: oops")),
    ("codex", codex("Selected model is at capacity. Please try a different model.")),
    ("codex", codex("We’re currently experiencing high demand, which may cause temporary errors.")),
    ("codex", codex("Policy-restricted capacity is unavailable. Please try again later.")),
    ("codex", codex("stream disconnected before completion: error sending request")),
    ("codex", codex(RATE_LIMITED_STREAM)),
    ("cursor", {"type": "error", "message": "RetriableError: [unavailable] HTTP 503"}),
])
def test_provider_outages_are_no_usage_limit(harness: str, event: dict) -> None:
    assert lane_limit.detect(harness, event, NOON) == lane_limit.UsageLimit(None, outage=True)


def test_the_status_code_never_hides_a_limit() -> None:
    limit = lane_limit.detect("claude", claude("You've hit your weekly limit", api_error_status=429), NOON)
    assert limit == lane_limit.UsageLimit(None)


@pytest.mark.parametrize("harness, event", [
    ("claude", claude("The tests failed: expected HTTP 529 overloaded, got 200")),
    ("claude", claude("API Error: 400 prompt is too long", api_error_status=400)),
    ("claude", {**claude(OVERLOADED), "is_error": False}),
    ("claude", {**claude("You've hit your session limit"), "is_error": False}),
    ("claude", {"type": "assistant", "message": {"content": [{"type": "text", "text": "You've hit your session limit"}]}}),
    ("claude", {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t", "is_error": True, "content": OVERLOADED}]}}),
    ("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "You've hit your usage limit"}}),
    ("codex", codex("Codex ran out of room in the model's context window.")),
    ("codex", codex("stream disconnected before completion: Incomplete response returned, reason: content_filter")),
    ("codex", {"type": "error", "message": "stream disconnected before completion: reset"}),
    ("codex", {"type": "error", "message": RATE_LIMITED_STREAM}),
    ("codex", codex("Disk quota exceeded (os error 122)")),
    ("claude", claude("EDQUOT: disk quota exceeded, write")),
    ("claude", claude("Context limit reached · /compact or /clear to continue")),
    ("claude", claude("The test expected: The response stopped arriving")),
    ("cursor", {"type": "assistant", "message": {"content": [{"type": "text", "text": "RetriableError: [unavailable]"}]}}),
])
def test_ordinary_failures_and_quoted_messages_are_neither(harness: str, event: dict) -> None:
    assert lane_limit.detect(harness, event, NOON) is None


def test_a_cursor_outage_line_counts_only_at_its_start() -> None:
    outage = lane_limit.UsageLimit(None, outage=True)
    assert lane_limit.detect_line("cursor", "Error: RetriableError: [unavailable] HTTP 503\n", NOON) == outage
    assert lane_limit.detect_line("cursor", "It printed RetriableError: [unavailable]\n", NOON) is None
    assert lane_limit.detect_line("claude", "RetriableError: [unavailable] HTTP 503\n", NOON) is None


def _fail(tmp_path: Path, now, queue, dispatcher, db: Path, *events: dict) -> str | None:
    """Claim, run and settle one failed claude job; None when nothing is claimable."""
    job = queue.claim("claude")
    if job is None:
        return None
    session = _feed(db, tmp_path, job.id, "claude", events[0], now)
    for event in events[1:]:
        session.consume(_stream(event))
    session.finish(1)
    queue.finish(job.id, owner="claude", handoff_comment_id=None)
    now[0] += 5
    dispatcher.reconcile_jobs()
    return job.id


def _stream(event: dict) -> io.BytesIO:
    return io.BytesIO((json.dumps(event) + "\n").encode())


def _attempts(db: Path) -> list[int]:
    with sqlite3.connect(db) as connection:
        return [a for a, in connection.execute("SELECT attempt FROM jobs WHERE recipient = 'claude' ORDER BY rowid")]


def test_a_session_limit_ends_a_build_free_until_its_reset(tmp_path: Path) -> None:
    now, delivery, dispatcher, queue, db = _build(tmp_path)
    reset = datetime.fromtimestamp(START + 7200).astimezone().replace(minute=0, second=0, microsecond=0)
    text = f"You've hit your session limit · resets {reset.strftime('%I%p').lstrip('0').lower()}"
    first = _fail(tmp_path, now, queue, dispatcher, db, claude(text))
    assert first is not None and _job(db, first) == ("queued", 1)
    assert [e for e, _ in _events(db, first) if e in (USAGE_LIMIT, REQUEUED_USAGE_LIMIT)] == [
        USAGE_LIMIT, REQUEUED_USAGE_LIMIT]
    limit = _limit(db, now[0])
    assert limit is not None and limit.until == int(reset.timestamp())
    assert queue.claim("claude") is None


@pytest.mark.parametrize("text", [OVERLOADED, SERVER_ERROR, THROTTLED, REFUSED])
def test_a_provider_outage_of_an_hour_costs_no_attempt(tmp_path: Path, text: str) -> None:
    now, delivery, dispatcher, queue, db = _build(tmp_path)
    runs = 0
    while now[0] < START + 3600:
        runs += _fail(tmp_path, now, queue, dispatcher, db, claude(text)) is not None
        now[0] += 60
    assert runs == 4, "one run at the start and one after each hold of 5, 10 and 20 minutes"
    now[0] += 1800
    job = queue.claim("claude")
    assert job is not None and job.request.attempt == 1
    assert _attempts(db) == [1] and delivery.jobs == []


def test_an_outage_that_never_ends_follows_the_retry_rule(tmp_path: Path) -> None:
    db, ran, seconds = _fail_until_stuck(tmp_path, OVERLOADED)
    free = lane_limit.MAX_OUTAGE_REQUEUES
    assert [ran.count(job) for job in dict.fromkeys(ran)] == [free + 1, free + 1], "each attempt has its own"
    assert [e for e, _ in _events(db, ran[0])].count(REQUEUED_PROVIDER_OUTAGE) == free
    assert 5.5 * 3600 < seconds < 6 * 3600


@pytest.mark.parametrize("text", [
    "You've hit your monthly spend limit · raise it at https://claude.ai/settings/usage",
    "Claude usage limit reached.",
])
def test_a_limit_without_a_reset_follows_the_retry_rule(tmp_path: Path, text: str) -> None:
    db, ran, seconds = _fail_until_stuck(tmp_path, text)
    free = lane_limit.MAX_SAME_LIMIT_REQUEUES
    assert [ran.count(job) for job in dict.fromkeys(ran)] == [free + 1, free + 1]
    assert [e for e, _ in _events(db, ran[0])].count(REQUEUED_USAGE_LIMIT) == free
    assert 13 * 3600 < seconds < 14 * 3600


def test_limits_with_a_reset_stay_free_and_do_not_use_up_the_others(tmp_path: Path) -> None:
    now, delivery, dispatcher, queue, db = _build(tmp_path)
    for _ in range(3 * lane_limit.MAX_SAME_LIMIT_REQUEUES):
        job = _fail(tmp_path, now, queue, dispatcher, db, claude(f"Claude AI usage limit reached|{int(now[0]) + 600}"))
        assert job is not None
        now[0] += 601
    _fail(tmp_path, now, queue, dispatcher, db, claude("You've hit your monthly spend limit"))
    assert _attempts(db) == [1] and delivery.jobs == []


def test_a_limit_the_readings_do_not_measure_follows_the_retry_rule(tmp_path: Path) -> None:
    now, delivery, dispatcher, queue, db = _build(tmp_path)
    reset = datetime.fromtimestamp(START + 5 * 86400).astimezone()
    text = f"You've hit your Opus limit · resets {reset.strftime('%b')} {reset.day}, 3pm"
    ran: list[str] = []
    while not delivery.jobs and now[0] < START + 86400:
        job = _fail(tmp_path, now, queue, dispatcher, db, claude(text))
        if job is not None:
            ran.append(job)
            with sqlite3.connect(db) as connection:
                store(connection, harness="claude", bot="claude-bot", device="box", job_id=job, account="claude-default",
                      readings=[Reading(window, 0.1, int(now[0]) + 9000, now[0] + 1)
                                for window in ("five_hour", "seven_day")])
        now[0] += 60
    free = lane_limit.MAX_SAME_LIMIT_REQUEUES
    assert [ran.count(job) for job in dict.fromkeys(ran)] == [free + 1, free + 1]
    assert delivery.jobs != [], "the ticket is handed to a person"


def _fail_until_stuck(tmp_path: Path, text: str) -> tuple[Path, list[str], float]:
    """Fail every claude job with text until the ticket goes to a person:
    the jobs that ran, in order, and the seconds it took."""
    now, delivery, dispatcher, queue, db = _build(tmp_path)
    ran = []
    while not delivery.jobs and now[0] < START + 86400:
        job = _fail(tmp_path, now, queue, dispatcher, db, claude(text))
        if job is not None:
            ran.append(job)
        now[0] += 60
    assert delivery.jobs != [], "the ticket is handed to a person"
    assert _attempts(db)[:2] == [1, 2]
    return db, ran, now[0] - START


def test_an_ordinary_failure_after_an_outage_is_charged(tmp_path: Path) -> None:
    now, _, dispatcher, queue, db = _build(tmp_path)
    _fail(tmp_path, now, queue, dispatcher, db, claude(OVERLOADED))
    now[0] += 301
    _fail(tmp_path, now, queue, dispatcher, db, claude("The tests still fail"))
    assert _attempts(db) == [1, 2]


def test_an_outage_a_later_turn_recovered_from_leaves_no_mark(tmp_path: Path) -> None:
    now, _, dispatcher, queue, db = _build(tmp_path)
    recovered = {**claude("Done; one test still fails."), "is_error": False}
    job = _fail(tmp_path, now, queue, dispatcher, db, claude(OVERLOADED), recovered)
    assert job is not None and _limit(db, now[0]) is None
    assert PROVIDER_OUTAGE not in [e for e, _ in _events(db, job)]
    assert _attempts(db) == [1, 2], "the run's own failure is charged"


def test_an_outage_is_recorded_when_a_newer_summary_was_already_written(tmp_path: Path) -> None:
    now, _, _, queue, db = _build(tmp_path)
    job = queue.claim("claude")
    session = _feed(db, tmp_path, job.id, "claude", claude(OVERLOADED), now)

    class Busy:
        """The session lock as finish meets it while another thread writes."""

        def __init__(self) -> None:
            self.lock = threading.Lock()

        def acquire(self, blocking: bool = True) -> bool:
            return blocking and self.lock.acquire()

        def release(self) -> None:
            self.lock.release()

        def __enter__(self) -> None:
            self.lock.acquire()

        def __exit__(self, *exc: object) -> None:
            self.lock.release()

    session.flush()
    session._lock = Busy()  # type: ignore[assignment]
    session._published_snap_seq += 100
    session.finish(1)
    assert PROVIDER_OUTAGE in [e for e, _ in _events(db, job.id)]
    assert _limit(db, now[0]) is not None


def test_a_remote_session_uses_the_default_hold_for_a_zoneless_clock_time(tmp_path: Path) -> None:
    now, _, _, queue, db = _build(tmp_path)
    job = queue.claim("claude")
    session = Session(
        connect=lambda: sqlite3.connect(db), job_id=job.id, bot="claude-bot", repo="owner/repo", harness="claude",
        flags=stream_flags(["claude"]), raw_log=None, scrub=Scrubber({}), log=lambda _: None, stdout=io.BytesIO(),
        clock=lambda: now[0], worker_env=True,
    )
    past = datetime.fromtimestamp(START - 3 * 3600).astimezone().strftime("%I:%M%p").lower()
    session.consume(_stream(claude(f"You've hit your session limit · resets {past}")))
    session.finish(1)
    held = _limit(db, now[0])
    assert held is not None and (held.until, held.source) == (int(START) + 3600, "default")


def test_a_healthy_usage_reading_keeps_an_outage_hold(tmp_path: Path) -> None:
    now, _, dispatcher, queue, db = _build(tmp_path)
    job = _fail(tmp_path, now, queue, dispatcher, db, claude(OVERLOADED))
    assert job is not None
    with sqlite3.connect(db) as connection:
        store(connection, harness="claude", bot="claude-bot", device="box", job_id=job,
              readings=[Reading("five_hour", 0.1, int(START) + 9000, now[0])], account="claude-default")
    held = _limit(db, now[0])
    assert held is not None and held.until == int(START) + 300
    assert lane_limit.label(held).startswith("provider outage until ")


def _record(db: Path, job: str, limit: lane_limit.UsageLimit, now: float) -> lane_limit.LaneLimit:
    with sqlite3.connect(db) as connection:
        held = lane_limit.record(
            connection, job_id=job, harness="claude", bot="b", account="claude-default", limit=limit, now=now)
    assert held is not None
    return held


def test_runs_that_fail_together_share_one_outage_hold(tmp_path: Path) -> None:
    now, _, _, queue, db = _build(tmp_path)
    job = queue.claim("claude")
    outage = lane_limit.UsageLimit(None, outage=True)
    holds = [_record(db, job.id, outage, START + at) for at in (0, 1, 2)]
    assert [h.until for h in holds] == [int(START) + 300] * 3
    assert _record(db, job.id, outage, START + 301).until == int(START) + 901
    assert _record(db, job.id, outage, START + 901 + 3600).until == int(START) + 901 + 3600 + 300, "a new outage"


def test_a_usage_limit_outranks_an_outage_hold(tmp_path: Path) -> None:
    now, _, _, queue, db = _build(tmp_path)
    job = queue.claim("claude")
    _record(db, job.id, lane_limit.UsageLimit(None, outage=True), START)
    held = _record(db, job.id, lane_limit.UsageLimit(int(START) + 7200), START + 1)
    assert (held.until, held.source) == (int(START) + 7200, "message")
    again = _record(db, job.id, lane_limit.UsageLimit(None, outage=True), START + 2)
    assert (again.until, again.source) == (held.until, "message")
