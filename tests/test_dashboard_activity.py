from __future__ import annotations

import copy
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

import pytest

from lib.dashboard import RELAY_STEPS, _VERDICT_TIMES, collect_snapshot, render_pages, render_static_assets
from lib.dashboard_pages import tickets
from lib.dashboard_pages.common import duration, ticket_page_href
from tests import dashboard_test_support as layout
from tests.dashboard_test_support import POLL_HARNESS as HARNESS, _inner
from tests.test_dashboard import NOW, add_job, add_ticket, make_db, seeded
from tests.dashboard_test_support import Browser, BrowserFixtureError, _page_with_status_stub, needs_chrome
from tests.test_dispatcher import retry, seed_state, setup, ticket


def _handled(connection: sqlite3.Connection, *rows: tuple[str, str, str, str]) -> None:
    connection.executemany(
        "INSERT INTO handled_comments (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)", rows
    )


def _finish(connection: sqlite3.Connection, job_id: str, finished_at: float) -> None:
    connection.execute("UPDATE jobs SET finished_at = ? WHERE id = ?", (finished_at, job_id))


def activity_snapshot(tmp_path: Path) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        _finish(connection, "d-claude-build-1", NOW - 400)
        _finish(connection, "d-codex-review-1", NOW - 100)
        _finish(connection, "f-claude-build", NOW - 250)
        _finish(connection, "g-grok-blocked", NOW - 50)
        add_job(connection, "x-mixed-build", repo="MaxHarris1/Cleffy", ticket_id="20", state="done",
                created_at=NOW - 700, handoff_comment_id="h-20")
        _finish(connection, "x-mixed-build", NOW - 300)
        _handled(
            connection,
            ("maxharris1/cleffy", "20", "comment-x-mixed-build", "queued-build"),
            ("maxharris1/cleffy", "12", "9002", "handed-off"),
            ("maxharris1/cleffy", "21", "c-none", "authorized-unstick-build"),
        )
    return collect_snapshot(db, log, now=NOW)


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory) -> dict:
    return activity_snapshot(tmp_path_factory.mktemp("activity"))


def _verdicts(snapshot: dict) -> dict[str, dict]:
    return {row["outcome"]: row for row in snapshot["poller"]["verdicts"]}


def test_a_verdict_carries_the_time_of_the_job_it_queued_or_posted(snapshot: dict) -> None:
    verdicts = _verdicts(snapshot)
    assert verdicts["queued-build"]["age_seconds"] == 700
    assert verdicts["handed-off"]["age_seconds"] == 100
    assert verdicts["authorized-unstick-build"]["age_seconds"] is None
    assert [row["seq"] for row in snapshot["poller"]["verdicts"]] == [3, 2, 1]
    assert "comment-x-mixed-build" not in json.dumps(snapshot["poller"])


def test_verdicts_on_a_database_without_jobs_have_no_time(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        _handled(connection, ("maxharris1/cleffy", "12", "c1", "queued-review"),
                 ("maxharris1/cleffy", "12", "c2", "merged"))
        connection.execute("DROP TABLE jobs")
    snapshot = collect_snapshot(db, log, now=NOW)
    assert [(row["outcome"], row["age_seconds"]) for row in snapshot["poller"]["verdicts"]] == [
        ("merged", None), ("queued-review", None)]
    (thread,) = [t for t in tickets.relay_threads(snapshot) if t["key"] == "maxharris1/cleffy#12"]
    assert [step["row"]["outcome"] for step in thread["steps"]] == ["queued-review", "merged"]
    assert [t["handoffs"] for t in snapshot["relay"]["threads"]] == [[]] * 4
    log = _log(snapshot)
    assert log.index('title="queued-review"') < log.index('title="merged"')


def test_a_verdict_carries_the_approval_time_recorded_for_its_comment(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, approved_head, "
            "approved_at, approve_comment_id) VALUES ('maxharris1/cleffy', '42', 0, 0, 'h', ?, 'a-42')",
            (NOW - 30,))
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, "
            "held_at) VALUES ('MaxHarris1/Cleffy', '44', 'h', 'codex-bot', 'r', 'a-44', ?)", (NOW - 60,))
        _handled(connection, ("maxharris1/cleffy", "42", "a-42", "waiting-external"),
                 ("maxharris1/cleffy", "44", "a-44", "held"),
                 ("maxharris1/cleffy", "43", "a-43", "waiting-external"))
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": 30, "44": 60, "43": None}

    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE ship_holds")
        connection.execute("ALTER TABLE ticket_state DROP COLUMN approve_comment_id")
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": None, "44": None, "43": None}


def test_a_retry_with_no_job_carries_the_time_the_dispatcher_recorded(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path, now=[NOW - 5])
    seed_state(queue, state="waiting-max", stuck=1, stuck_reason="t7-stuck")
    with queue.connect() as connection:
        add_job(connection, "old-handoff", repo="owner/repo", ticket_id="42", state="done",
                handoff_comment_id="old-ready")
        _finish(connection, "old-handoff", NOW - 100)
    dispatcher.process(ticket(retry("retry-42")))
    with queue.connect() as connection:
        assert not connection.execute(
            "SELECT 1 FROM jobs WHERE source_comment_id = 'retry-42'").fetchall()

    snapshot = collect_snapshot(tmp_path / "d.db", tmp_path / "poller.log", now=NOW)
    (verdict,) = [v for v in snapshot["poller"]["verdicts"] if v["outcome"] == "retried-no-job"]
    assert verdict["age_seconds"] == 5
    (thread,) = [t for t in tickets.relay_threads(snapshot) if t["ref"]["ticket_id"] == "42"]
    assert [(step["type"], step["at"]) for step in thread["steps"]] == [
        ("handoff", 100), ("verdict", 5)]


def test_a_verdict_carries_the_time_its_follow_up_filing_recorded(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO followup_filings (repo, ticket_id, comment_id, round, title, body, labels, "
            "status, created_at) VALUES ('maxharris1/cleffy', '42', 'v-42', 1, 't', 'b', '[]', "
            "'pending', ?)", (NOW - 40,))
        _handled(connection, ("maxharris1/cleffy", "42", "v-42", "queued-ship"))
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": 40}

    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE followup_filings")
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": None}


def test_a_verdict_carries_the_time_its_auto_extra_round_recorded(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO auto_extra_comments (repo, ticket_id, comment_id, body, status, "
            "created_at) VALUES ('maxharris1/cleffy', '42', 'v-42', 'b', 'pending', ?)",
            (NOW - 30,))
        _handled(connection, ("maxharris1/cleffy", "42", "v-42", "queued-fix"))
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": 30}


def test_a_verdict_carries_the_time_its_qa_waiver_recorded(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason) "
            "VALUES ('MaxHarris1/Cleffy', '42', '0123456789abcdef0123456789abcdef01234567', "
            "'w-42', 'maxharris1', ?, 'manual check')",
            (NOW - 25,))
        _handled(connection, ("maxharris1/cleffy", "42", "w-42", "qa-waived"))
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": 25}

    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE qa_waivers")
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": None}


def test_a_verdict_carries_the_time_its_qa_overrule_recorded(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO qa_overrules (repo, ticket_id, head, qa_run_id, report_id, report_revision, "
            "scenario_id, verdict_id, comment_id, author, overruled_at) "
            "VALUES ('MaxHarris1/Cleffy', '42', '0123456789abcdef0123456789abcdef01234567', "
            "'run-42', 'q-42', 'rev-42', 'qa-1', 'v-42', 'go-42', 'maxharris1', ?)",
            (NOW - 18,))
        _handled(connection, ("maxharris1/cleffy", "42", "go-42", "overruled-finding"))
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": 18}

    with sqlite3.connect(db) as connection:
        connection.execute("DROP TABLE qa_overrules")
    verdicts = {row["ticket_id"]: row["age_seconds"]
                for row in collect_snapshot(db, log, now=NOW)["poller"]["verdicts"]}
    assert verdicts == {"42": None}


def test_every_table_that_times_a_comment_feeds_the_verdict_time(tmp_path: Path) -> None:
    db, _ = seeded(tmp_path)
    timed = set()
    with sqlite3.connect(db) as connection:
        for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
            columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
            if any(c.endswith("comment_id") for c in columns) and any(
                    c.endswith("_at") for c in columns):
                timed.add(table)
    linear_comments = {"qa_linear"}
    assert timed - linear_comments == {table for table, *_ in _VERDICT_TIMES}


def _moved(tmp_path: Path, count: int, stopped_seconds_ago: dict[int, int] | None = None) -> dict:
    stopped = stopped_seconds_ago or {}
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        for n in range(1, count + 1):
            add_ticket(connection, "owner/repo", str(n), state="stuck" if n in stopped else "building",
                       stuck=int(n in stopped))
            add_job(connection, f"j-{n}", repo="owner/repo", ticket_id=str(n), state="done",
                    created_at=NOW - 60 * n - 30)
            _finish(connection, f"j-{n}", NOW - 60 * n)
            if n in stopped:
                connection.execute(
                    "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                    "VALUES ('owner/repo', ?, 'building', 'stuck', ?, 'test')", (str(n), NOW - stopped[n]))
    log = tmp_path / "poller.log"
    log.write_text("")
    return collect_snapshot(db, log, now=NOW)


def _relay_ids(snapshot: dict) -> list[int]:
    return [int(thread["ticket_id"]) for thread in snapshot["relay"]["threads"]]


def test_the_relay_holds_the_twelve_tickets_that_moved_last_newest_first(tmp_path: Path) -> None:
    snapshot = _moved(tmp_path, 15)
    assert _relay_ids(snapshot) == list(range(1, 13))
    assert snapshot["relay"]["tracked"] == 15
    links = _log_links(_log(snapshot))
    assert len(links) == 12
    assert links["owner/repo#1"] == "ticket.html#t=owner%2Frepo%231"


def test_stopped_tickets_keep_their_places_and_the_oldest_movers_drop_out(tmp_path: Path) -> None:
    snapshot = _moved(tmp_path, 15, {13: 5, 14: 5, 15: 5})
    assert _relay_ids(snapshot) == [13, 14, 15, *range(1, 10)]


def test_past_twelve_stopped_tickets_the_most_recently_stopped_stay(tmp_path: Path) -> None:
    snapshot = _moved(tmp_path, 15, {n: 15 - n for n in range(1, 15)})
    assert _relay_ids(snapshot) == list(range(14, 2, -1))


def test_past_twelve_stuck_wakes_the_most_recently_stuck_stay(tmp_path: Path) -> None:
    clock = [NOW - 100]
    dispatcher, queue = setup(tmp_path, now=clock)
    with queue.connect() as connection:
        for n in range(1, 16):
            add_ticket(connection, "owner/repo", str(n))
    for n in range(1, 16):
        clock[0] = NOW - 100 + n
        dispatcher._mark_stuck_and_wake(repo="owner/repo", ticket_id=str(n), source_comment_id=f"s-{n}",
                                         timeout_seconds=600, reason="job-timeout", detail="job-timeout")
    snapshot = collect_snapshot(tmp_path / "d.db", tmp_path / "poller.log", now=NOW)
    assert _relay_ids(snapshot) == list(range(15, 3, -1))


def test_a_retried_stuck_wake_keeps_its_ticket_stop_time(tmp_path: Path) -> None:
    clock = [NOW - 100]
    dispatcher, queue = setup(tmp_path, now=clock)
    with queue.connect() as connection:
        for n in range(1, 16):
            add_ticket(connection, "owner/repo", str(n))
    for n in range(1, 16):
        clock[0] = NOW - 100 + n
        dispatcher._mark_stuck_and_wake(repo="owner/repo", ticket_id=str(n), source_comment_id=f"s-{n}",
                                         timeout_seconds=600, reason="job-timeout", detail="job-timeout")
    with queue.connect() as connection:
        wake = connection.execute(
            "SELECT stuck_wake_job_id FROM ticket_state WHERE ticket_id = '1'").fetchone()[0]
        connection.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (wake,))
    clock[0] = NOW - 1
    dispatcher._ensure_all_stuck_wakes()
    with queue.connect() as connection:
        assert connection.execute(
            "SELECT stuck_wake_job_id FROM ticket_state WHERE ticket_id = '1'").fetchone()[0] != wake
    snapshot = collect_snapshot(tmp_path / "d.db", tmp_path / "poller.log", now=NOW)
    assert _relay_ids(snapshot) == list(range(15, 3, -1))


def test_a_merge_with_no_job_moves_its_ticket_to_the_top(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path, now=[NOW - 1])
    with queue.connect() as connection:
        for n in range(1, 16):
            add_ticket(connection, "owner/repo", str(n))
            add_job(connection, f"j-{n}", repo="owner/repo", ticket_id=str(n), state="done",
                    created_at=NOW - 60 * n - 30)
            _finish(connection, f"j-{n}", NOW - 60 * n)
    dispatcher.record_terminal("owner/repo", "15", "merged")
    snapshot = collect_snapshot(tmp_path / "d.db", tmp_path / "poller.log", now=NOW)
    assert _relay_ids(snapshot) == [15, *range(1, 12)]


def test_each_thread_says_where_its_ticket_stopped_shipped_or_waits(tmp_path: Path) -> None:
    from tests.test_dashboard_ticket_records import walk  # module-level import is circular via telemetry

    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "90", state="stuck", stuck=1, stuck_reason="gaps-twice")
        walk(connection, "90", ["intake", "planning", "stuck"], NOW - 266600)
        add_ticket(connection, "maxharris1/cleffy", "70", state="merged")
        walk(connection, "70", ["intake", "building", "review", "ship", "merged"], NOW - 3000)
        add_ticket(connection, "maxharris1/cleffy", "71", state="handed-off")
        walk(connection, "71", ["intake", "building", "ship", "handed-off"], NOW - 1000)
        add_ticket(connection, "maxharris1/cleffy", "72", state="awaiting-ok")
        walk(connection, "72", ["intake", "building", "awaiting-ok"], NOW - 3800)
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
            "VALUES ('maxharris1/cleffy', '72', 'h', 'max', 'r', 'a-72', ?)", (NOW - 3600,))
    threads = {t["ticket_id"]: t for t in collect_snapshot(db, log, now=NOW)["relay"]["threads"]}
    assert threads["90"]["now"] == {"kind": "stopped", "state": "stuck", "stopped_in": "planning",
                                    "age_seconds": 266400}
    assert threads["70"]["now"] == {"kind": "shipped", "how": "merged", "age_seconds": 2600}
    assert threads["71"]["now"] == {"kind": "shipped", "how": "handed-off", "age_seconds": 700}
    assert threads["72"]["now"] == {"kind": "idle", "state": "awaiting-ok", "age_seconds": 3600,
                                    "waiting_on": "max"}
    assert threads["13"]["now"]["waiting_on"] is None
    assert threads["14"]["now"] is None


def _assert_relay_links_open(snapshot: dict, log: str) -> None:
    links = _log_links(log)
    assert len(links) == len(snapshot["relay"]["threads"])
    assert links["aut0-code/aut0#AUT-7"] == "ticket.html#t=aut0-code%2Faut0%23AUT-7"
    assert links["MaxHarris1/Cleffy#20"] == "ticket.html#t=MaxHarris1%2FCleffy%2320"
    assert links["maxharris1/cleffy#13"] == "ticket.html#t=maxharris1%2Fcleffy%2313"
    assert all(href.startswith("ticket.html#t=") for href in links.values()), links


def test_a_relay_ticket_opens_its_ticket_page_with_or_without_a_job(snapshot: dict) -> None:
    _assert_relay_links_open(snapshot, _log(snapshot))


@layout.needs_node
def test_the_script_links_relay_tickets_like_the_server(tmp_path: Path, snapshot: dict) -> None:
    _assert_relay_links_open(snapshot, _log_script(tmp_path, snapshot)["html"]["mc-tk-log-body"])


def test_a_thread_carries_every_step_up_to_the_cap(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        for ticket_id, count in (("12", RELAY_STEPS + 2), ("13", 15)):
            for n in range(count):
                add_job(connection, f"h-{ticket_id}-{n:02}", ticket_id=ticket_id, state="done", created_at=NOW - 5000 + n)
                _finish(connection, f"h-{ticket_id}-{n:02}", NOW - 5000 + n)
        _handled(connection, *[("maxharris1/cleffy", "13", f"v-{n}", "queued-review") for n in range(15)])
    threads = {t["ticket_id"]: t for t in collect_snapshot(db, log, now=NOW)["relay"]["threads"]}
    assert [row["job"] for row in threads["12"]["handoffs"]] == [f"h-12-{n:02}" for n in range(RELAY_STEPS + 1, 1, -1)]
    assert len(threads["13"]["handoffs"]) == 15 and len(threads["13"]["verdicts"]) == 15
    (thread,) = tickets.relay_threads({"relay": {"threads": [threads["13"]]}, "running": [], "queued": []})
    assert len(thread["steps"]) == 30


WORDS = {
    "queued-review": ("routed", "accent", "sent to review"),
    "queued-plan": ("routed", "accent", "sent to plan"),
    "queued-plan-build": ("routed", "accent", "plan accepted, sent to build"),
    "merge-queue": ("routed", "accent", "approved, queued to merge"),
    "resumed-fix": ("routed", "accent", "resumed the fix"),
    "handed-off": ("shipped", "ok", "handed off"),
    "merged": ("shipped", "ok", "merged"),
    "authorized-unstick-build": ("unstuck", "accent", "Max unstuck it"),
    "authorized-unstick-fix": ("unstuck", "accent", "Max unstuck it"),
    "waiting-max-repeat": ("waiting", "warn", "still waiting on Max"),
    "approve-ci-red": ("blocked", "bad", "approved, CI red"),
}
UNMAPPED = "ship-weird-thing"


@pytest.fixture(scope="module")
def worded(tmp_path_factory) -> dict:
    tmp_path = tmp_path_factory.mktemp("worded")
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "owner/repo", "7")
        _handled(connection, *[("owner/repo", "7", f"c-{outcome}", outcome) for outcome in [*WORDS, UNMAPPED]])
    log = tmp_path / "poller.log"
    log.write_text("")
    return collect_snapshot(db, log, now=NOW)


def _said(log: str, outcome: str) -> str:
    return re.search(rf'<span class="mc-tk-verdict" title="{outcome}">((?:<span[^>]*>[^<]*</span>)*)</span>', log).group(1)


@pytest.mark.parametrize("outcome", list(WORDS))
def test_a_verdict_reads_as_one_chip_and_plain_words(worded: dict, outcome: str) -> None:
    chip, tone, words = WORDS[outcome]
    assert _said(_log(worded), outcome) == f'<span class="chip {tone}">{chip}</span><span class="mc-tk-log-out">{words}</span>'


def test_an_unmapped_verdict_shows_its_raw_text_once_with_a_muted_chip(worded: dict) -> None:
    log = _log(worded)
    assert _said(log, UNMAPPED) == f'<span class="chip muted">blocked</span><span class="mc-tk-log-out">{UNMAPPED}</span>'
    assert re.sub(r' title="[^"]*"', "", log).count(UNMAPPED) == 1


@layout.needs_node
def test_the_script_draws_the_window_and_the_words_like_the_server(tmp_path: Path, worded: dict) -> None:
    window = _moved(tmp_path / "db", 15, {13: 5})
    for case, snap in (("window", window), ("worded", worded)):
        assert _log_script(tmp_path / case, snap)["html"]["mc-tk-log-body"] == _log(snap), case


def test_a_new_approval_leads_the_relay_ahead_of_an_older_handoff(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        add_job(connection, "o-claude-build-43", ticket_id="43", state="done", handoff_comment_id="r-43")
        _finish(connection, "o-claude-build-43", NOW - 20)
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, approved_head, "
            "approved_at, approve_comment_id) VALUES ('maxharris1/cleffy', '42', 0, 0, 'h', ?, 'a-42')",
            (NOW - 5,))
        _handled(connection, ("maxharris1/cleffy", "42", "a-42", "waiting-external"))
    order = [t["ref"]["ticket_id"] for t in tickets.relay_threads(collect_snapshot(db, log, now=NOW))]
    assert order.index("42") < order.index("43")


def _keys(threads: list[dict]) -> Counter:
    return Counter(
        (step["type"], step["row"]["job"] if step["type"] == "handoff" else step["row"]["seq"])
        for thread in threads for step in thread["steps"]
    )


def test_every_handoff_and_verdict_is_in_exactly_one_thread(snapshot: dict) -> None:
    threads = tickets.relay_threads(snapshot)
    rows = Counter([("handoff", row["job"]) for row in snapshot["handoff_savings"]["recent"]]
                   + [("verdict", row["seq"]) for row in snapshot["poller"]["verdicts"]])
    assert _keys(threads) == rows and len(rows) == 8
    assert len({thread["key"] for thread in threads}) == len(threads)
    for thread in threads:
        assert {f"{str(s['row']['repo']).lower()}#{s['row']['ticket_id']}" for s in thread["steps"]} <= {thread["key"]}


def test_mixed_case_repos_share_one_thread(snapshot: dict) -> None:
    threads = {thread["key"]: thread for thread in tickets.relay_threads(snapshot)}
    steps = threads["maxharris1/cleffy#20"]["steps"]
    assert [(s["type"], s["at"]) for s in steps] == [("verdict", 700), ("handoff", 300)]


def _handoff(job: str, ticket: str, age: int, kind: str = "scripted", recipient: str = "claude",
             action: str = "build") -> dict:
    return {"job": job, "repo": "maxharris1/factory", "ticket_id": ticket, "action": action, "recipient": recipient,
            "state": "failed" if kind == "failed" else "done", "kind": kind, "age_seconds": age}


def _verdict(seq: int, ticket: str, outcome: str, age: int | None, kind: str = "routed") -> dict:
    chip, _, words = WORDS.get(outcome, (None, None, None))
    return {"repo": "maxharris1/factory", "ticket_id": ticket, "outcome": outcome, "kind": kind, "seq": seq,
            "age_seconds": age, "chip": chip, "words": words}


def _threaded(handoffs: list[dict], verdicts: list[dict]) -> list[dict]:
    threads: dict[str, dict] = {}
    for name, rows in (("handoffs", handoffs), ("verdicts", verdicts)):
        for row in rows:
            threads.setdefault(row["ticket_id"], {"repo": row["repo"], "ticket_id": row["ticket_id"],
                                                  "handoffs": [], "verdicts": []})[name].append(row)
    return list(threads.values())


def _snap(handoffs: list[dict], verdicts: list[dict]) -> dict:
    threads = _threaded(handoffs, verdicts)
    return {"relay": {"tracked": len(threads), "threads": threads},
            "running": [], "queued": []}


def _order(thread: dict) -> list[str]:
    return [s["row"]["job"] if s["type"] == "handoff" else s["row"]["outcome"] for s in thread["steps"]]


def test_timed_steps_go_oldest_first_and_a_handoff_wins_a_tie() -> None:
    (thread,) = tickets.relay_threads(_snap(
        [_handoff("review", "1", 30, recipient="codex", action="review"), _handoff("build", "1", 90)],
        [_verdict(2, "1", "handed-off", 30, "shipped"), _verdict(1, "1", "queued-review", 90)],
    ))
    assert _order(thread) == ["build", "queued-review", "review", "handed-off"]


def test_two_verdicts_on_one_time_keep_handled_order() -> None:
    (thread,) = tickets.relay_threads(_snap([], [_verdict(7, "1", "second", 40), _verdict(3, "1", "first", 40)]))
    assert _order(thread) == ["first", "second"]


def test_an_untimed_verdict_follows_the_verdict_handled_before_it() -> None:
    (thread,) = tickets.relay_threads(_snap(
        [_handoff("build", "1", 200), _handoff("fix", "1", 20, action="fix")],
        [_verdict(1, "1", "authorized-unstick-build", None, "other"), _verdict(2, "1", "queued-review", 100),
         _verdict(3, "1", "approve-untimed", None, "other"), _verdict(4, "1", "also-untimed", None, "other")],
    ))
    assert _order(thread) == [
        "authorized-unstick-build", "build", "queued-review", "approve-untimed", "also-untimed", "fix"]


def test_threads_keep_the_snapshot_order() -> None:
    snap = _snap(
        [_handoff("old", "1", 900), _handoff("new", "2", 5)],
        [_verdict(1, "4", "first-untimed", None, "other"), _verdict(3, "1", "queued-review", 30)],
    )
    assert [t["key"] for t in tickets.relay_threads(snap)] == [
        "maxharris1/factory#1", "maxharris1/factory#2", "maxharris1/factory#4"]


LOG_IDS = ["mc-tk-body", "mc-tk-log-filters", "mc-tk-log-body"]


def _log(snapshot: dict) -> str:
    return _inner(render_pages(snapshot)["tickets.html"], "mc-tk-log-body")


def _log_script(tmp_path: Path, snapshot: dict, actions: list | None = None) -> dict:
    return layout.run_harness(tmp_path, HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "tickets",
                              LOG_IDS, actions or [])


def _log_links(markup: str) -> dict[str, str]:
    return {ticket: href for href, ticket in re.findall(r'href="([^"]*)" data-ticket="([^"]*)"', markup)}


def _rich(snapshot: dict, handoffs: tuple | list = (), verdicts: tuple | list = ()) -> dict:
    rich = copy.deepcopy(snapshot)
    rich["relay"] = {"tracked": 9, "threads": _threaded([
        _handoff("j-rev114", "114", 4, recipient="codex", action="review"),
        _handoff("j-wake24", "124", 167, "bot_to_bot", "grok", "done"),
        _handoff("j-rev124", "124", 202, recipient="codex", action="review"),
        _handoff("j-bld124", "124", 382),
        _handoff("j-fix100", "100", 482, "failed", action="fix"),
        _handoff("j-bld114", "114", 904),
        *handoffs,
    ], [
        *verdicts,
        _verdict(10, "100", "ship-weird-thing", 300, "blocked"),
        _verdict(9, "124", "handed-off", 160, "shipped"),
        _verdict(8, "100", "queued-review", None),
        _verdict(7, "124", "queued-review", 382),
        _verdict(6, "107", "authorized-unstick-fix", None, "other"),
        _verdict(5, "124", "authorized-unstick-build", 600, "other"),
    ])}
    return rich


def test_relay_rows_follow_the_rule_and_dash_bot_to_bot_steps(snapshot: dict) -> None:
    rich = _rich(snapshot)
    log = _log(rich)
    rows = re.findall(r'<div class="mc-tk-log-row" data-thread="([^"]+)">(.*?)</div>', log)
    assert [key for key, _ in rows] == [
        "maxharris1/factory#114", "maxharris1/factory#124", "maxharris1/factory#100", "maxharris1/factory#107"]
    for key, row in rows:
        repo, _, ticket_id = key.rpartition("#")
        href = ticket_page_href({"repo": repo, "ticket_id": ticket_id})
        assert re.fullmatch(rf'<a class="mc-tk-log-id" href="{re.escape(href)}" data-ticket="{re.escape(key)}">.*?</a>'
                            r'<span class="mc-tk-log-steps">.*</span>', row), key
    row124 = dict(rows)["maxharris1/factory#124"]
    assert re.findall(r'class="(mc-tk-hop [^"]*|mc-tk-verdict)"', row124) == [
        "mc-tk-verdict", "mc-tk-hop mc-tk-bot-claude", "mc-tk-verdict", "mc-tk-hop mc-tk-bot-codex",
        "mc-tk-hop mc-tk-bot-grok mc-tk-b2b", "mc-tk-verdict"]
    assert row124.count('<span class="mc-tk-sep" aria-hidden="true">→</span>') == 5
    assert ('<span class="mc-tk-verdict" title="handed-off"><span class="chip ok">shipped</span>'
            '<span class="mc-tk-log-out">handed off</span>') in row124
    assert '<span class="chip bad">failed</span>' in dict(rows)["maxharris1/factory#100"]
    assert re.search(r"\.mc-tk-hop\.mc-tk-b2b\{[^}]*border:1px dashed", tickets.CSS)
    assert re.search(r"\.mc-tk-hop\{[^}]*box-shadow:0 0 0 1px", tickets.CSS)
    filters = _inner(render_pages(rich)["tickets.html"], "mc-tk-log-filters")
    buttons = re.findall(r'<button class="mc-tk-btn" type="button" aria-pressed="(true|false)" data-tk-log="(\w+)">'
                         r"([^<]+)</button>", filters)
    assert buttons == [("true", "all", "all"), ("false", "needs", "needs me"),
                       ("false", "shipped", "shipped"), ("false", "wakes", "grok wakes")]
    assert ('<div class="mc-tk-log-filters" id="mc-tk-log-filters" role="group" aria-label="Log filter">'
            '<button class="mc-tk-btn"') in render_pages(rich)["tickets.html"]
    for drawn in ('class="mc-tk-hop mc-tk-bot-claude"', 'class="mc-tk-hop mc-tk-bot-grok mc-tk-b2b"',
                  'class="mc-tk-verdict" title="queued-review"><span class="chip accent">routed</span>',
                  '<span class="chip bad">failed</span>'):
        assert drawn in log


def test_a_verdict_shows_its_age_like_a_handoff_and_no_time_when_it_has_none(snapshot: dict) -> None:
    log = _log(_only(snapshot, [_handoff("build", "1", 400)],
                     [_verdict(2, "1", "queued-review", 380), _verdict(1, "1", "authorized-unstick-build", None)]))
    assert ('<span class="mc-tk-verdict" title="queued-review"><span class="chip accent">routed</span>'
            '<span class="mc-tk-log-out">sent to review</span><span class="mc-tk-when">6m 20s ago</span></span>') in log
    assert '<span class="mc-tk-what">build</span><span class="mc-tk-when">6m 40s ago</span>' in log
    assert ('<span class="mc-tk-verdict" title="authorized-unstick-build"><span class="chip accent">unstuck</span>'
            '<span class="mc-tk-log-out">Max unstuck it</span></span>') in log
    assert log.count('class="mc-tk-when"') == 2


def _threads(markup: str) -> list[str]:
    return re.findall(r'data-thread="([^"]+)"', markup)


def _tickets(markup: str) -> list[str]:
    return [key.removeprefix("maxharris1/factory#") for key in _threads(markup)]


@layout.needs_node
def test_filter_buttons_show_only_the_matching_threads(tmp_path: Path, snapshot: dict) -> None:
    snap = _endings(snapshot)
    snap["relay"]["threads"][8]["handoffs"].append(_handoff("j-wake209", "209", 500, "bot_to_bot", "grok", "done"))
    actions: list = []
    for name in ("needs", "shipped", "wakes", "all"):
        actions += [["press", ["data-tk-log", name]], ["snap", ["mc-tk-log-filters", "mc-tk-log-body"]]]
    snaps = [step["snap"] for step in _log_script(tmp_path, snap, actions)["steps"] if "snap" in step]
    assert _tickets(snaps[0]["mc-tk-log-body"]) == ["203", "204", "206", "210"]
    assert _tickets(snaps[1]["mc-tk-log-body"]) == ["207", "208"]
    assert _tickets(snaps[2]["mc-tk-log-body"]) == ["209"]
    assert _tickets(snaps[3]["mc-tk-log-body"]) == [str(n) for n in range(201, 212)]
    assert 'aria-pressed="true" data-tk-log="needs"' in snaps[0]["mc-tk-log-filters"]
    assert snaps[3]["mc-tk-log-body"] == _log(snap)
    flags = {t["key"].split("#")[1]: (t["needs"], t["shipped"], t["wakes"]) for t in tickets.relay_threads(snap)}
    assert [ticket for ticket, flag in flags.items() if flag[0]] == ["203", "204", "206", "210"]
    assert [ticket for ticket, flag in flags.items() if flag[1]] == ["207", "208"]
    assert [ticket for ticket, flag in flags.items() if flag[2]] == ["209"]


@layout.needs_node
def test_a_relay_filter_keeps_focus_when_pressed(tmp_path: Path, snapshot: dict) -> None:
    actions = [["focus", ["data-tk-log", "shipped"]], ["press", ["data-tk-log", "shipped"]], ["focused", "data-tk-log"]]
    steps = _log_script(tmp_path, _rich(snapshot), actions)["steps"]
    assert [step["focused"] for step in steps if "focused" in step] == [["button", "shipped"]]


def _only(snapshot: dict, handoffs: list[dict], verdicts: list[dict] | None = None) -> dict:
    snap = copy.deepcopy(snapshot)
    snap["relay"] = _snap(handoffs, verdicts or [])["relay"]
    return snap


def _steps(count: int, ticket: str = "1") -> list[dict]:
    return [_handoff(f"j-{ticket}-{n:02}", ticket, 1000 - 10 * n) for n in range(count)]


def _ages(count: int) -> list[str]:
    return [duration(1000 - 10 * n) + " ago" for n in range(count)]


def _row(relay: str, ticket: str = "1") -> str:
    return re.search(rf'data-thread="maxharris1/factory#{ticket}">(.*?)</div>', relay).group(1)


def _early(row: str) -> list[str]:
    return re.findall(r'<span class="mc-tk-log-early">(.*?<span class="mc-tk-sep" aria-hidden="true">→</span>)</span>',
                      row)


def _shown(row: str) -> list[str]:
    return re.findall(r'class="mc-tk-when">([^<]*)<',
                      re.sub(r'<span class="mc-tk-log-early">.*?→</span></span>', "", row))


@layout.needs_node
@pytest.mark.parametrize(("count", "hidden"), [(6, 0), (7, 1), (9, 3)])
def test_a_thread_shows_its_six_newest_steps_and_folds_the_rest_behind_a_button(
    tmp_path: Path, snapshot: dict, count: int, hidden: int,
) -> None:
    snap = _only(snapshot, _steps(count))
    log = _log(snap)
    assert _log_script(tmp_path, snap)["html"]["mc-tk-log-body"] == log
    row = _row(log)
    assert len(_early(row)) == hidden == row.count('class="mc-tk-log-early"')
    assert _shown(row) == _ages(count)[hidden:] and len(_shown(row)) == 6
    if not hidden:
        assert 'class="mc-tk-log-more"' not in row
        return
    assert row.split('<span class="mc-tk-log-steps">')[1].startswith(
        '<button class="mc-tk-log-more" type="button" aria-expanded="false" data-tk-log-more="maxharris1/factory#1">'
        f'+{hidden} earlier</button><span class="mc-tk-log-early">')


def _open(log: str, ticket: str) -> bool | None:
    row = _row(log, ticket)
    found = re.findall(r'class="mc-tk-log-more" type="button" aria-expanded="(true|false)"', row)
    assert len(found) == 1
    assert (found[0] == "true") == ("mc-tk-log-early" not in row)
    return found[0] == "true"


@layout.needs_node
def test_the_earlier_button_opens_one_thread_in_place_and_it_stays_open_across_polls(
    tmp_path: Path, snapshot: dict,
) -> None:
    snap = _only(snapshot, [*_steps(9, "1"), *_steps(8, "2")])
    later = copy.deepcopy(snap)
    later["generated_at_epoch"] += 2
    later["relay"]["threads"][0]["handoffs"].insert(0, _handoff("j-1-99", "1", 5))
    press = ["press", ["data-tk-log-more", "maxharris1/factory#1"]]
    snap_log = ["snap", ["mc-tk-log-body"]]
    actions = [press, snap_log, ["poll", later], snap_log, press, snap_log]
    snaps = [step["snap"]["mc-tk-log-body"] for step in _log_script(tmp_path, snap, actions)["steps"] if "snap" in step]
    assert [(_open(log, "1"), _open(log, "2")) for log in snaps] == [
        (True, False), (True, False), (False, False)]
    assert "+4 earlier" in snaps[1] and "+4 earlier" in snaps[2]
    assert snaps[2] == _log(later)


@layout.needs_node
def test_the_earlier_button_keeps_focus_when_pressed(tmp_path: Path, snapshot: dict) -> None:
    key = "maxharris1/factory#1"
    actions = [["focus", ["data-tk-log-more", key]], ["press", ["data-tk-log-more", key]], ["focused", "data-tk-log-more"],
               ["press", ["data-tk-log-more", key]], ["focused", "data-tk-log-more"]]
    steps = _log_script(tmp_path, _only(snapshot, _steps(9)), actions)["steps"]
    assert [step["focused"] for step in steps if "focused" in step] == [["button", key]] * 2


LOG_WINDOWED = """[].map.call(document.querySelectorAll('#mc-tk-log-body .mc-tk-log-row'), function (row) {
  function seen(n) { var b = n.getBoundingClientRect(); return b.width > 0 && b.height > 0; }
  var btn = row.querySelector('.mc-tk-log-more');
  return {
    shown: [].filter.call(row.querySelectorAll('.mc-tk-hop'), seen).map(function (n) {
      return n.querySelector('.mc-tk-when').textContent; }),
    early: [].map.call(row.querySelectorAll('.mc-tk-log-early, .mc-tk-log-early *'), seen),
    more: [].filter.call(row.querySelectorAll('.mc-tk-log-more'), seen).map(function (n) { return n.textContent; }),
    expanded: btn && btn.getAttribute('aria-expanded')
  };
})"""


@needs_chrome
def test_the_earlier_steps_fold_behind_the_button_in_a_browser(snapshot: dict) -> None:
    snap = _only(snapshot, _steps(9))
    ages = _ages(9)
    browser = Browser()
    try:
        for script in (True, False):
            _log_load(browser, snap, 1440, script)
            (row,) = browser.eval(LOG_WINDOWED)
            assert row["shown"] == ages[3:] and row["more"] == ["+3 earlier"], script
            assert row["early"] and not any(row["early"]), script
            assert row["expanded"] == "false", script
            if script:
                browser.eval("document.querySelector('#mc-tk-log-body [data-tk-log-more]').click()")
                (row,) = browser.eval(LOG_WINDOWED)
                assert row["shown"] == ages and row["expanded"] == "true"
                assert row["early"] == []
    finally:
        browser.close()


def _job(job: str, ticket: str, action: str = "build", recipient: str = "claude", **row: object) -> dict:
    return {"job": job, "repo": "maxharris1/factory", "ticket_id": ticket, "action": action, "recipient": recipient,
            "source": None, "pr": None, "round": None, "timeout_seconds": 5400, "overdue": False, "stuck": False,
            "tracker": "github", "device": "box", "elapsed_from": "queued", "heartbeat_at": None, "tier": None,
            "telemetry": None, **row}


def _endings(snapshot: dict) -> dict:
    stopped = {"kind": "stopped", "state": "stuck", "stopped_in": "planning", "age_seconds": 266400}
    shipped = {"kind": "shipped", "how": "merged", "age_seconds": 7200}
    rests = {"206": stopped, "207": shipped, "208": shipped,
             "209": {"kind": "idle", "state": "review", "age_seconds": 3600, "waiting_on": None},
             "210": {"kind": "idle", "state": "awaiting-ok", "age_seconds": 3600, "waiting_on": "max"},
             "201": stopped, "205": {"kind": "idle", "state": "review", "age_seconds": 50, "waiting_on": None}}
    snap = _only(snapshot, [_handoff(f"j-{n}", str(n), 400) for n in range(201, 212)],
                 [_verdict(1, "207", "merged", 300, "shipped")])
    for thread in snap["relay"]["threads"]:
        thread["now"] = rests.get(thread["ticket_id"])
    snap["running"] = [
        _job("old-201", "201", job_state="stale", elapsed_seconds=900, heartbeat_age_seconds=600),
        _job("run-201", "201", job_state="running", elapsed_seconds=372, heartbeat_age_seconds=5),
        _job("run-202", "202", "review", "codex", job_state="running", elapsed_seconds=220, heartbeat_age_seconds=5),
        _job("run-203", "203", "update-from-main", job_state="stale", elapsed_seconds=900, heartbeat_age_seconds=250),
        _job("run-204", "204", "update-from-main", "cursor", job_state="dead", elapsed_seconds=900, heartbeat_age_seconds=900),
    ]
    snap["queued"] = [_job("q-205", "205", "update-from-main", "codex", age_seconds=90),
                      _job("q-205b", "205", age_seconds=30)]
    return snap


LOG_SEP = '<span class="mc-tk-sep" aria-hidden="true">→</span>'


def _log_end(row: str) -> str:
    return row.rsplit(LOG_SEP, 1)[1].removesuffix("</span>")


def _hop(bot: str, what: str, tail: str = "", live: str = "") -> str:
    return (f'<span class="mc-tk-hop {live}mc-tk-bot-{bot}"><span class="mc-tk-bot">{bot}</span>'
            f'<span class="mc-tk-what">{what}</span>{tail}</span>')


LOG_ENDINGS = {
    "201": _hop("claude", "build", '<span class="mc-tk-live-run">· running 6m 12s</span>', "mc-tk-hop-live "),
    "202": _hop("codex", "review", '<span class="mc-tk-live-run">· running 3m 40s</span>', "mc-tk-hop-live "),
    "203": ('<span class="mc-tk-log-end">' + _hop("claude", "update-from-main") + '<span class="chip warn">stale</span>'
            '<span class="mc-tk-when">no heartbeat for 4m 10s</span></span>'),
    "204": ('<span class="mc-tk-log-end">' + _hop("cursor", "update-from-main") + '<span class="chip bad">dead</span>'
            '<span class="mc-tk-when">no heartbeat for 15m 00s</span></span>'),
    "205": _hop("codex", "update-from-main", '<span class="mc-tk-when">queued 1m 30s</span>'),
    "206": ('<span class="mc-tk-log-end"><span class="chip bad">stuck</span>'
            '<span class="mc-tk-log-out">in planning for 3d 2h</span></span>'),
    "208": ('<span class="mc-tk-log-end"><span class="chip ok">shipped</span><span class="mc-tk-log-out">merged</span>'
            '<span class="mc-tk-when">2h 00m ago</span></span>'),
    "209": '<span class="mc-tk-log-end"><span class="mc-tk-when">in review for 1h 00m</span></span>',
    "210": ('<span class="mc-tk-log-end"><span class="chip warn">waiting</span>'
            '<span class="mc-tk-log-out">on max for 1h 00m</span></span>'),
}


@layout.needs_node
def test_each_thread_ends_on_where_its_ticket_is_now_in_both_renders(tmp_path: Path, snapshot: dict) -> None:
    snap = _endings(snapshot)
    log = _log(snap)
    assert _log_script(tmp_path, snap)["html"]["mc-tk-log-body"] == log
    for ticket, ending in LOG_ENDINGS.items():
        assert _log_end(_row(log, ticket)) == ending, ticket
    assert _log_end(_row(log, "207")) == (
        '<span class="mc-tk-verdict" title="merged"><span class="chip ok">shipped</span>'
        '<span class="mc-tk-log-out">merged</span><span class="mc-tk-when">5m 00s ago</span></span>')
    assert LOG_SEP not in _row(log, "211")


def test_a_stale_ending_whose_runner_is_gone_says_so(tmp_path: Path, snapshot: dict) -> None:
    snap = _endings(snapshot)
    next(row for row in snap["running"] if row["job"] == "run-203")["stale_cause"] = "runner-gone"
    logs = [_log(snap)]
    if layout.NODE:
        logs.append(_log_script(tmp_path, snap)["html"]["mc-tk-log-body"])
        assert logs[1] == logs[0]
    for log in logs:
        ending = _log_end(_row(log, "203"))
        assert re.findall(r'<span class="chip (\w+)">([^<]*)</span>', ending) == [("warn", "runner gone, worker alive")]
        assert ending.endswith('<span class="mc-tk-when">no heartbeat for 4m 10s</span></span>')


@layout.needs_node
def test_the_ending_counts_toward_the_six(tmp_path: Path, snapshot: dict) -> None:
    for steps, button in ((5, None), (6, "+1 earlier")):
        snap = _only(snapshot, _steps(steps))
        snap["queued"] = [_job("q-1", "1", age_seconds=90)]
        log = _log(snap)
        assert _log_script(tmp_path / str(steps), snap)["html"]["mc-tk-log-body"] == log
        row = _row(log)
        assert _log_end(row) == _hop("claude", "build", '<span class="mc-tk-when">queued 1m 30s</span>')
        assert re.findall(r'class="mc-tk-log-more" [^>]*>(\+\d+ earlier)</button>', row) == ([button] if button else [])


def _long(snapshot: dict) -> dict:
    return _rich(snapshot, [
        _handoff("j-l1", "131", 3000), _handoff("j-l2", "131", 2800, recipient="codex", action="review"),
        _handoff("j-l3", "131", 2600, "failed", action="fix"), _handoff("j-l4", "131", 2400, "bot_to_bot", "grok", "done"),
        _handoff("j-l5", "131", 2200, action="fix"), _handoff("j-l6", "131", 2000, recipient="codex", action="review"),
    ], [
        _verdict(19, "131", "handed-off", 1900, "shipped"), _verdict(18, "131", "authorized-unstick-build", None, "other"),
        _verdict(17, "131", "queued-review", 2500), _verdict(16, "131", "queued-fix", 2700)])


def _log_load(browser: Browser, snapshot: dict, width: int, script: bool) -> None:
    browser.call("Emulation.setScriptExecutionDisabled", value=not script)
    if script:
        browser.open(_page_with_status_stub(snapshot, "tickets.html"), width)
        return
    from lib.dashboard_page import app_css
    browser.open_static(
        render_pages(snapshot)["tickets.html"].replace(
            '<link rel="stylesheet" href="/app.css">', f"<style>{app_css()}</style>", 1
        ),
        width,
    )


LOG_ROWS = """[].map.call(document.querySelectorAll('#mc-tk-log-body .mc-tk-log-row'), function (row) {
  var box = row.getBoundingClientRect(), tk = row.querySelector('.mc-tk-log-id').getBoundingClientRect();
  var block = innerWidth < 700;
  var parts = [].filter.call(row.querySelectorAll('*'), function (n) {
    return !n.closest('.mc-tk-log-id') && n.getClientRects().length > 0;
  });
  return {
    thread: row.getAttribute('data-thread'),
    outside: parts.filter(function (n) {
      var b = n.getBoundingClientRect();
      var start = block ? b.top < tk.bottom || b.left < box.left - 0.5 : b.left < tk.right;
      return start || b.right > box.right + 0.5;
    }).map(function (n) { return n.className + ': ' + n.textContent; }),
    lines: new Set(parts.filter(function (n) { return n.matches('.mc-tk-hop, .mc-tk-verdict'); }).map(function (n) {
      return Math.round(n.getBoundingClientRect().top);
    })).size
  };
})"""


@needs_chrome
def test_wrapped_relay_steps_start_in_the_second_column_or_below_the_id_on_a_phone(snapshot: dict) -> None:
    long = _long(snapshot)
    browser = Browser()
    try:
        for script in (True, False):
            for width in (1440, 375):
                _log_load(browser, long, width, script)
                rows = {row["thread"]: row for row in browser.eval(LOG_ROWS)}
                assert len(rows) == 5, (script, width)
                assert rows["maxharris1/factory#131"]["lines"] > 1, (script, width)
                for row in rows.values():
                    assert not row["outside"], (script, width, row)
    finally:
        browser.close()


@needs_chrome
def test_every_ending_stays_inside_its_row_in_a_browser(snapshot: dict) -> None:
    snap = _endings(snapshot)
    browser = Browser()
    try:
        for script in (True, False):
            for width in (1440, 375):
                _log_load(browser, snap, width, script)
                rows = browser.eval(LOG_ROWS)
                assert len(rows) == 11, (script, width)
                for row in rows:
                    assert not row["outside"], (script, width, row)
    finally:
        browser.close()


LOG_FILTER_BOX = """[].map.call(document.querySelectorAll('#mc-tk-log-filters [data-tk-log]'), function (n) {
  var b = n.getBoundingClientRect();
  return [n.textContent, Math.round(b.top), b.height];
})"""


@needs_chrome
def test_the_log_filter_is_one_row_of_equal_height_buttons_at_every_width_in_a_browser(snapshot: dict) -> None:
    rich = _rich(snapshot)
    browser = Browser()
    try:
        for script in (True, False):
            for width in (1440, 375):
                _log_load(browser, rich, width, script)
                buttons = browser.eval(LOG_FILTER_BOX)
                assert [text for text, _, _ in buttons] == ["all", "needs me", "shipped", "grok wakes"], (script, width)
                assert len({top for _, top, _ in buttons}) == 1, (script, width, buttons)
                heights = {height for _, _, height in buttons}
                assert len(heights) == 1 and next(iter(heights)) > 0, (script, width, buttons)
                assert browser.eval("document.documentElement.scrollWidth") <= width, (script, width)
    finally:
        browser.close()


class _FakeBrowser(Browser):
    def __init__(
        self,
        *,
        nav_result: dict[str, object] | None = None,
        states: list[object] | None = None,
        fetch_on_navigate: bool = False,
    ) -> None:
        self.evals: list[str] = []
        self.navigated_urls: list[str] = []
        self.fetched_bodies: list[str] = []
        self._nav_result = {} if nav_result is None else nav_result
        self._states = list(states or [])
        self._fetch_on_navigate = fetch_on_navigate

    def call(self, method: str, **params: object) -> dict:
        if method == "Page.navigate":
            url = str(params["url"])
            self.navigated_urls.append(url)
            if self._fetch_on_navigate:
                with urllib.request.urlopen(url, timeout=2) as response:
                    self.fetched_bodies.append(response.read().decode("utf-8"))
            return dict(self._nav_result)
        return {}

    def eval(self, expression: str) -> object:
        self.evals.append(expression)
        if not self._states:
            return None
        if len(self._states) == 1:
            return self._states[0]
        return self._states.pop(0)


def _assert_fixture_server_closed(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port
    assert not any(t.name.startswith("browser-fixture-") and t.is_alive() for t in threading.enumerate())
    with pytest.raises(OSError):
        with socket.create_connection((parsed.hostname, parsed.port), timeout=1):
            pass


def _assert_safe_fixture_error(message: str, *, url: str, forbidden: tuple[str, ...]) -> None:
    parsed = urllib.parse.urlsplit(url)
    for token in (url, str(parsed.port), "127.0.0.1", "http://", "file://", "chrome-error://", *forbidden):
        assert token not in message, (token, message)


@pytest.mark.parametrize(
    ("nav_result", "states", "expected_category"),
    [
        (
            {
                "frameId": "f1",
                "errorText": "net::ERR_ACCESS_DENIED /private/local/dir/page.html http://127.0.0.1:9999/secret",
            },
            [],
            "net::ERR_ACCESS_DENIED",
        ),
        (
            {"frameId": "f1", "errorText": "blocked /home/secret/fixture.html SECRET_NAV_TEXT"},
            [],
            "navigation-error",
        ),
        (
            {"frameId": "f1"},
            [{"matched": False, "errorPage": True, "readyState": "complete", "hasLink": False, "linkClass": None, "fonts": "idle"}],
            "browser-error-document",
        ),
        (
            {"frameId": "f1"},
            [{"matched": False, "errorPage": False, "readyState": "complete", "hasLink": False, "linkClass": None, "fonts": "idle"}],
            "navigation-timeout",
        ),
    ],
)
def test_browser_open_fails_promptly_on_navigation_error_without_leaking_details(
    nav_result: dict[str, object],
    states: list[object],
    expected_category: str,
) -> None:
    secret_html = "<!doctype html><html><body>SECRET_PAGE_MARKER_99123</body></html>"
    fake = _FakeBrowser(nav_result=nav_result, states=states)
    started = time.monotonic()
    with pytest.raises(BrowserFixtureError) as exc_info:
        fake.open(secret_html, 1440, timeout=0.08, poll_interval=0.01)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert exc_info.value.stage == "navigation"
    assert exc_info.value.category == expected_category
    message = str(exc_info.value)
    assert "navigation" in message and expected_category in message
    assert len(fake.navigated_urls) == 1
    _assert_safe_fixture_error(
        message,
        url=fake.navigated_urls[0],
        forbidden=("/private/local/dir", "/home/secret", "page.html", "fixture.html", "SECRET_NAV_TEXT", "SECRET_PAGE_MARKER_99123"),
    )
    _assert_fixture_server_closed(fake.navigated_urls[0])


def test_browser_open_fails_promptly_when_completed_document_misses_status_element() -> None:
    secret_html = "<!doctype html><html><body>SECRET_BODY_CONTENT_441</body></html>"
    fake = _FakeBrowser(
        nav_result={"frameId": "f1"},
        states=[
            {"matched": True, "errorPage": False, "readyState": "loading", "hasLink": False, "linkClass": None, "fonts": "idle"},
            {"matched": True, "errorPage": False, "readyState": "complete", "hasLink": False, "linkClass": None, "fonts": "idle"},
        ],
    )
    started = time.monotonic()
    with pytest.raises(BrowserFixtureError) as exc_info:
        fake.open(secret_html, 1440, timeout=5.0, poll_interval=0.01)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert len(fake.evals) == 2
    assert exc_info.value.stage == "shell"
    assert exc_info.value.category == "missing-status-element"
    message = str(exc_info.value)
    assert "shell" in message and "missing-status-element" in message
    _assert_safe_fixture_error(message, url=fake.navigated_urls[0], forbidden=("SECRET_BODY_CONTENT_441",))
    _assert_fixture_server_closed(fake.navigated_urls[0])


def test_browser_open_bounds_boot_wait_and_redacts_unexpected_status_classes() -> None:
    boot_fake = _FakeBrowser(
        nav_result={"frameId": "f1"},
        states=[
            {"matched": True, "errorPage": False, "readyState": "complete", "hasLink": True, "linkClass": "link boot", "fonts": "idle"},
        ],
    )
    started = time.monotonic()
    with pytest.raises(BrowserFixtureError) as boot_exc:
        boot_fake.open("<html><body>SECRET_BOOT_77</body></html>", 1440, timeout=0.06, poll_interval=0.01)
    assert time.monotonic() - started < 1.0
    assert (boot_exc.value.stage, boot_exc.value.category) == ("shell", "status-boot-timeout")
    _assert_safe_fixture_error(str(boot_exc.value), url=boot_fake.navigated_urls[0], forbidden=("SECRET_BOOT_77",))
    _assert_fixture_server_closed(boot_fake.navigated_urls[0])

    bad_fake = _FakeBrowser(
        nav_result={"frameId": "f1"},
        states=[
            {
                "matched": True,
                "errorPage": False,
                "readyState": "complete",
                "hasLink": True,
                "linkClass": "link SECRET_CLASS_LEAK",
                "fonts": "ready",
            },
        ],
    )
    with pytest.raises(BrowserFixtureError) as bad_exc:
        bad_fake.open("<html><body>SECRET_BAD_88</body></html>", 1440, timeout=5.0, poll_interval=0.01)
    assert (bad_exc.value.stage, bad_exc.value.category) == ("shell", "unexpected-status-state")
    _assert_safe_fixture_error(
        str(bad_exc.value),
        url=bad_fake.navigated_urls[0],
        forbidden=("SECRET_CLASS_LEAK", "SECRET_BAD_88"),
    )
    _assert_fixture_server_closed(bad_fake.navigated_urls[0])


def test_browser_open_waits_for_link_live_and_fonts_ready_and_cleans_up_fixture() -> None:
    html = '<!doctype html><html><body><div id="link" class="link boot"></div></body></html>'
    fake = _FakeBrowser(
        nav_result={"frameId": "f1"},
        states=[
            {"matched": False, "errorPage": False, "readyState": "complete", "hasLink": False, "linkClass": None, "fonts": "idle"},
            {"matched": True, "errorPage": False, "readyState": "interactive", "hasLink": True, "linkClass": "link boot", "fonts": "idle"},
            {"matched": True, "errorPage": False, "readyState": "complete", "hasLink": True, "linkClass": "link boot", "fonts": "idle"},
            {"matched": True, "errorPage": False, "readyState": "complete", "hasLink": True, "linkClass": "link live", "fonts": "pending"},
            {"matched": True, "errorPage": False, "readyState": "complete", "hasLink": True, "linkClass": "link live", "fonts": "ready"},
        ],
        fetch_on_navigate=True,
    )
    fake.open(html, 1280, timeout=2.0, poll_interval=0.01)
    assert len(fake.evals) == 5
    assert fake.fetched_bodies == [html]
    _assert_fixture_server_closed(fake.navigated_urls[0])

    pending_fonts = _FakeBrowser(
        nav_result={"frameId": "f1"},
        states=[
            {"matched": True, "errorPage": False, "readyState": "complete", "hasLink": True, "linkClass": "link live", "fonts": "pending"},
        ],
    )
    started = time.monotonic()
    with pytest.raises(BrowserFixtureError) as fonts_exc:
        pending_fonts.open(html, 1280, timeout=0.06, poll_interval=0.01)
    assert time.monotonic() - started < 1.0
    assert (fonts_exc.value.stage, fonts_exc.value.category) == ("fonts", "fonts-timeout")
    _assert_safe_fixture_error(str(fonts_exc.value), url=pending_fonts.navigated_urls[0], forbidden=())
    _assert_fixture_server_closed(pending_fonts.navigated_urls[0])


@needs_chrome
def test_browser_open_waits_for_delayed_status_and_fonts_stub_in_chromium(monkeypatch: pytest.MonkeyPatch) -> None:
    delayed_html = """<!doctype html>
<html><head><meta charset="utf-8"></head>
<body>
  <div id="link" class="link boot"></div>
  <script>
    window.__statusReady = false;
    window.__fontsReady = false;
    window.__order = [];
    var releaseFonts;
    Object.defineProperty(document, 'fonts', {
      configurable: true,
      value: {
        ready: new Promise(function (resolve) { releaseFonts = resolve; })
      }
    });
    setTimeout(function () {
      window.__statusReady = true;
      window.__order.push('status');
      document.getElementById('link').className = 'link live';
      setTimeout(function () {
        window.__fontsReady = true;
        window.__order.push('fonts');
        releaseFonts();
      }, 120);
    }, 120);
  </script>
</body></html>"""
    seen_urls: list[str] = []
    browser = Browser()
    original_call = browser.call

    def tracked_call(method: str, **params: object) -> dict:
        if method == "Page.navigate":
            seen_urls.append(str(params["url"]))
        return original_call(method, **params)

    monkeypatch.setattr(browser, "call", tracked_call)
    try:
        started = time.monotonic()
        browser.open(delayed_html, 800, timeout=5.0, poll_interval=0.02)
        elapsed = time.monotonic() - started
        assert elapsed >= 0.15
        assert browser.eval(
            "({status: window.__statusReady, fonts: window.__fontsReady, order: window.__order,"
            " cls: document.getElementById('link').className})"
        ) == {
            "status": True,
            "fonts": True,
            "order": ["status", "fonts"],
            "cls": "link live",
        }
        _assert_fixture_server_closed(seen_urls[-1])

        fail_started = time.monotonic()
        with pytest.raises(BrowserFixtureError) as exc_info:
            browser.open("<!doctype html><html><body>SECRET_MISSING_SHELL</body></html>", 800, timeout=5.0, poll_interval=0.02)
        assert time.monotonic() - fail_started < 2.0
        assert (exc_info.value.stage, exc_info.value.category) == ("shell", "missing-status-element")
        _assert_safe_fixture_error(str(exc_info.value), url=seen_urls[-1], forbidden=("SECRET_MISSING_SHELL",))
        _assert_fixture_server_closed(seen_urls[-1])
    finally:
        browser.close()


@pytest.mark.parametrize(
    ("link_class", "expected_category", "secret"),
    [
        ("link stale SECRET_STALE_TOKEN", "link stale", "SECRET_STALE_TOKEN"),
        ("link lost SECRET_LOST_TOKEN", "link lost", "SECRET_LOST_TOKEN"),
    ],
)
def test_browser_open_stale_and_lost_status_preserve_assertion_error_contract(
    link_class: str,
    expected_category: str,
    secret: str,
) -> None:
    fake = _FakeBrowser(
        nav_result={"frameId": "f1"},
        states=[
            {
                "matched": True,
                "errorPage": False,
                "readyState": "complete",
                "hasLink": True,
                "linkClass": link_class,
                "fonts": "ready",
            },
        ],
    )
    started = time.monotonic()
    with pytest.raises(AssertionError, match=expected_category) as exc_info:
        fake.open("<!doctype html><html><body>SECRET_STATUS_BODY</body></html>", 1440, timeout=5.0, poll_interval=0.01)
    assert time.monotonic() - started < 1.0
    assert len(fake.evals) == 1
    assert isinstance(exc_info.value, BrowserFixtureError)
    assert (exc_info.value.stage, exc_info.value.category) == ("shell", expected_category)
    _assert_safe_fixture_error(
        str(exc_info.value),
        url=fake.navigated_urls[0],
        forbidden=(secret, "SECRET_STATUS_BODY"),
    )
    _assert_fixture_server_closed(fake.navigated_urls[0])


def _run_pytest_failure_report(tmp_path: Path, body: str) -> str:
    test_file = tmp_path / "test_fixture_failure_report.py"
    test_file.write_text(body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-c", "pytest.ini", "-p", "no:cacheprovider", "-l", str(test_file)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    return proc.stdout + proc.stderr


def test_browser_open_pytest_failure_report_hides_page_content_paths_and_address(tmp_path: Path) -> None:
    report = _run_pytest_failure_report(
        tmp_path,
        """
from tests.test_dashboard_activity import _FakeBrowser


def _markup():
    return "<body>" + "REVIEW_" + "CANARY</body>"


def _nav_error():
    return {"errorText": "net::ERR_FAILED " + "/private/" + "secret/page.html " + "http://127.0.0.1" + ":9999/tok"}


def _unexpected_state():
    return [{"matched": True, "errorPage": False, "readyState": "complete", "hasLink": True, "linkClass": "link " + "SECRET_" + "CLASS", "fonts": "idle"}]


def _stale_state():
    return [{"matched": True, "errorPage": False, "readyState": "complete", "hasLink": True, "linkClass": "link stale " + "SECRET_" + "STALE", "fonts": "idle"}]


def test_nav_failure():
    _FakeBrowser(nav_result=_nav_error()).open(_markup(), 800)


def test_missing_link_open():
    _FakeBrowser(states=[{"matched": True, "errorPage": False, "readyState": "complete", "hasLink": False, "linkClass": None, "fonts": "idle"}]).open(_markup(), 800)


def test_missing_link_open_static():
    _FakeBrowser(states=[{"matched": True, "errorPage": False, "readyState": "complete", "hasLink": False, "linkClass": None, "fonts": "idle"}]).open_static(_markup(), 800)


def test_unexpected_status():
    _FakeBrowser(states=_unexpected_state()).open(_markup(), 800)


def test_stale_status():
    _FakeBrowser(states=_stale_state()).open(_markup(), 800)
""",
    )
    assert "browser fixture setup failed at navigation: net::ERR_FAILED" in report
    assert "browser fixture setup failed at shell: missing-status-element" in report
    assert "browser fixture setup failed at shell: unexpected-status-state" in report
    assert "browser fixture setup failed at shell: link stale" in report
    for forbidden in (
        "REVIEW_CANARY",
        "SECRET_CLASS",
        "SECRET_STALE",
        "/private/secret/page.html",
        "http://127.0.0.1:",
        "/fixture-",
        "file://",
        "chrome-error://",
    ):
        assert forbidden not in report, (forbidden, report)


@needs_chrome
def test_browser_open_chromium_pytest_failure_report_hides_page_content(tmp_path: Path) -> None:
    report = _run_pytest_failure_report(
        tmp_path,
        """
from tests.dashboard_test_support import Browser


def _markup():
    return "<!doctype html><html><body>" + "CHROME_" + "CANARY</body></html>"


def test_missing_link_chromium():
    browser = Browser()
    try:
        browser.open(_markup(), 800, timeout=5.0, poll_interval=0.02)
    finally:
        browser.close()
""",
    )
    assert "browser fixture setup failed at shell: missing-status-element" in report
    for forbidden in ("CHROME_CANARY", "http://127.0.0.1:", "/fixture-", "file://", "chrome-error://"):
        assert forbidden not in report, (forbidden, report)
