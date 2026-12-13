"""inbox.json, one packet per ticket waiting on Max.

The file is written in the same all-or-nothing set as status.json and
tickets.json, built the same way in direct mode, and kept out of status.json
and the pages. Each packet's wait_key is the Inbox page's inWaitKey.
"""

from __future__ import annotations

import http.client
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
import urllib.request

from lib import feeder, telemetry
from lib.max_actions import WHYS
from lib.dispatch import ci_board
from lib.dispatch.questions import extract_open_questions
from lib.dispatch.types import CIResult, RunJob, TrackedTicket
from lib.feeder_gates import GateLines, Progress, Ref, RefStatus, blocker_waits
from lib.github_actions import _check_row
from lib.handoff import HandoffError, parse_comment
from lib.orchestrate import ClassifiedQuestion, TicketFlow
from lib.dashboard import (
    CAPS,
    INBOX,
    LIST_CAPS,
    SNAPSHOT_FILES,
    SUBSTANCE,
    _clean,
    collect_snapshot,
    snapshot_text,
    wait_key,
    write_snapshot_pages,
)
from tests.test_dashboard import NOW, _fail_replacing, add_job, add_ticket, seeded
from tests import test_ask_parse as ask_parse
from tests.test_ci_board import check
from tests.dashboard_test_support import _lane, _make_lane_evidence, _run, add_ci
from tests.test_dashboard_direct import direct, state
from tests.test_dispatcher import factory
from tests.test_wait_brief import BASE as BRIEF, action, brief_text, edited

ROOT = Path(__file__).resolve().parents[1]
INBOX_JS = ROOT / "lib" / "dashboard_static" / "js" / "inbox.js"
SENTINEL = "inbox-sentinel-" + "Qx7" * 6


def published(tmp_path: Path) -> tuple[dict, dict, dict]:
    db, log = seeded(tmp_path)
    out = tmp_path / "out"
    write_snapshot_pages(out, collect_snapshot(db, log, now=NOW))
    return tuple(json.loads((out / name).read_text(encoding="utf-8"))
                 for name in ("status.json", "tickets.json", "inbox.json"))


def test_inbox_json_is_written_with_the_snapshot_set(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    out = tmp_path / "out"
    paths = write_snapshot_pages(out, collect_snapshot(db, log, now=NOW))
    names = [path.name for path in paths]
    assert names[names.index("tickets.json") + 1] == "inbox.json"
    assert (out / "inbox.json").is_file()


def test_a_failed_inbox_json_rename_rolls_back_the_whole_set(tmp_path: Path, monkeypatch) -> None:
    db, log = seeded(tmp_path)
    snapshot = collect_snapshot(db, log, now=NOW)
    out = tmp_path / "out"
    out.mkdir()
    old = {"status.json": "old status", "index.html": "old index", "tickets.json": "old tickets",
           "inbox.json": "old inbox"}
    for name, text in old.items():
        (out / name).write_text(text, encoding="utf-8")
    _fail_replacing(monkeypatch, "inbox.json")
    with pytest.raises(OSError, match="disk full"):
        write_snapshot_pages(out, snapshot)
    assert {path.name: path.read_text(encoding="utf-8") for path in out.iterdir()} == old


def test_inbox_stays_out_of_status_json_and_the_pages(tmp_path: Path) -> None:
    db, log = seeded(tmp_path)
    snapshot = collect_snapshot(db, log, now=NOW)
    snapshot[INBOX] = {"x#1": {"why": SENTINEL}}
    assert INBOX not in json.loads(snapshot_text(snapshot, "status.json"))
    for name in SNAPSHOT_FILES:
        if name != "inbox.json":
            assert SENTINEL not in snapshot_text(snapshot, name), name
    assert SENTINEL in snapshot_text(snapshot, "inbox.json")


def test_direct_mode_serves_the_same_inbox_json(tmp_path: Path) -> None:
    where = state(tmp_path)
    expected = snapshot_text(collect_snapshot(where.db, where.log, now=NOW), "inbox.json")
    assert direct(where).read("inbox.json") == expected.encode("utf-8")


def test_only_waiting_tickets_get_a_packet(tmp_path: Path) -> None:
    status, tickets, inbox = published(tmp_path)
    assert set(inbox["tickets"]) == {row["record"] for row in status["tickets"] if row["wait"]}
    assert set(inbox["tickets"]) == {"aut0-code/aut0#AUT-7", "maxharris1/tracy-harris-coaching#5"}
    assert set(inbox["tickets"]) <= set(tickets["tickets"])


def test_a_packet_carries_the_ref_fields_tracker_why_and_wait_key(tmp_path: Path) -> None:
    _, _, inbox = published(tmp_path)
    assert set(inbox) == {"schema", "generated_at_epoch", "tickets"}
    assert inbox["schema"] == 1
    assert inbox["generated_at_epoch"] == NOW
    assert {key: {name: value for name, value in packet.items() if name not in ("history", "substance")}
            for key, packet in inbox["tickets"].items()} == {
        "aut0-code/aut0#AUT-7": {
            "wait_key": "stuck|stuck||job-timeout",
            "repo": "aut0-code/aut0",
            "ticket_id": "AUT-7",
            "tracker": "linear",
            "why": "stuck",
            "brief": None,
        },
        "maxharris1/tracy-harris-coaching#5": {
            "wait_key": "waiting-max|question||",
            "repo": "maxharris1/tracy-harris-coaching",
            "ticket_id": "5",
            "source": None,
            "pr": "5",
            "tracker": "github",
            "why": "question",
            "brief": None,
        },
    }


@pytest.mark.parametrize("state_, wait, expected", [
    ("awaiting-ok", {"why": "awaiting-ok", "comment_id": "4411", "detail": "visual-qa-review"},
     "awaiting-ok|awaiting-ok|4411|visual-qa-review"),
    ("waiting-max", {"why": "question", "comment_id": None, "detail": None}, "waiting-max|question||"),
    (None, {"why": "stuck", "comment_id": None, "detail": "job-timeout"}, "|stuck||job-timeout"),
])
def test_wait_key_matches_the_inbox_page_key(state_: str | None, wait: dict, expected: str) -> None:
    assert wait_key(state_, wait) == expected
    body = re.search(r"function inWaitKey\(t\) \{(.*?)\n  \}", INBOX_JS.read_text(encoding="utf-8"), re.S)
    assert body is not None
    assert "return [t.state, wait.why, wait.comment_id || '', wait.detail || ''].join('|');" in body.group(1)


def test_inbox_json_escapes_markup() -> None:
    snapshot = {"generated_at_epoch": NOW, INBOX: {"x#1": {"why": "stuck", "wait_key": "<b>&</b>"}}}
    raw = snapshot_text(snapshot, "inbox.json")
    assert not set("<>&") & set(raw)
    assert json.loads(raw)["tickets"]["x#1"]["wait_key"] == "<b>&</b>"


def test_two_builds_from_one_db_give_identical_inbox_json(tmp_path: Path) -> None:
    where = state(tmp_path)
    first, second = (
        snapshot_text(collect_snapshot(where.db, where.log, now=NOW), "inbox.json") for _ in range(2)
    )
    assert first == second
    assert json.loads(first)["tickets"]
    assert direct(where).read("inbox.json") == direct(where).read("inbox.json") == first.encode("utf-8")



REPO = "maxharris1/cleffy"
WAITING = "40"
SECRET = "ghp_" + "a1B2" * 9
EMAIL = "max@example.com"
QA_RUN = "0123456789abcdef" * 2


def _feeder_item(connection: sqlite3.Connection, issue: str, reason: str, *, state: str = "waiting-blocked") -> None:
    connection.execute(
        "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
        "issue_created_at, first_seen_at, seen_at, waiting_reason) "
        "VALUES (?, ?, 'github', 't', 'claude', ?, 'low', ?, ?, ?, ?)",
        (REPO, issue, state, NOW - 900, NOW - 900, NOW - 60, reason),
    )


def strip_db(tmp_path: Path, *, check: str = "tests", blocked: tuple[str, ...] = ("41", "42")) -> tuple[Path, Path]:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, REPO, WAITING, state="waiting-max", review_round=2, paused_action="clarify")
        add_job(connection, "a1b2c3d4-build", ticket_id=WAITING, state="done", created_at=NOW - 3000,
                detail='{"round":"2/3"}')
        add_job(connection, "e5f6a7b8-fix", action="fix", ticket_id=WAITING, state="done", created_at=NOW - 1200)
        connection.executemany(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, ?, ?, ?, ?, 'poll')",
            [(REPO, WAITING, "building", "review", NOW - 2000), (REPO, WAITING, "review", "waiting-max", NOW - 1000)],
        )
        connection.executemany(
            "INSERT INTO ticket_retries (repo, ticket_id, comment_id, outcome, recorded_at) VALUES (?, ?, ?, ?, ?)",
            [(REPO, WAITING, "501", "resumed", NOW - 1500), (REPO, WAITING, "502", "rejected-untrusted", NOW - 1400)],
        )
        add_ci(connection, WAITING, "a" * 40, "lint", "completed", "success", created_at=NOW - 800)
        add_ci(connection, WAITING, "a" * 40, check, "completed", "failure", created_at=NOW - 700)
        _run(connection, QA_RUN, WAITING, repo=REPO, result="FAIL", finished_at=NOW - 400,
             evidence_dir=f"/srv/qa-evidence/{QA_RUN}")
        _run(connection, "fedcba9876543210" * 2, WAITING, repo=REPO, arm="shootout", runner="cursor-cloud", result="PASS",
             finished_at=NOW - 300)
        _lane(connection, QA_RUN, 0, ["qa-1", "qa-2"], results={"qa-1": "verified", "qa-2": "verified"})
        _lane(connection, QA_RUN, 1, ["qa-3", "qa-4"], results={"qa-3": "verified", "qa-4": "failed"})
        telemetry.ensure_table(connection)
        connection.executemany(
            "INSERT INTO job_telemetry (job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds, events, "
            "turns, tool_calls, files_touched, commands, test_runs, tokens_in, tokens_cached, tokens_out, cost_usd, "
            "steps, replay_dir) VALUES (?, 'claude-bot', 'claude', ?, ?, ?, 600, 40, 3, '{}', 2, 5, 1, ?, 0, ?, ?, "
            "'[]', ?)",
            [("a1b2c3d4-build", REPO, NOW - 3000, NOW - 2400, 1000, 200, 1.5, None),
             ("e5f6a7b8-fix", REPO, NOW - 1200, NOW - 900, 500, 100, 0.25, "/srv/replays/e5f6a7b8")],
        )
        feeder.ensure_tables(connection)
        connection.execute("INSERT INTO feeder_poll (id, at) VALUES (1, ?)", (NOW - 60,))
        for index, issue in enumerate(blocked):
            reason = f"waiting on #{WAITING}" if index % 2 == 0 else f"waiting on {REPO}#{WAITING} (status unreadable)"
            _feeder_item(connection, issue, reason)
        _feeder_item(connection, "43", "waiting on #12")
    return db, log


def packet(db: Path, log: Path) -> dict:
    return json.loads(snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json"))["tickets"][f"{REPO}#{WAITING}"]


def test_history_strip_reads_every_fact_from_orch_db(tmp_path: Path) -> None:
    db, log = strip_db(tmp_path)
    tickets = json.loads(snapshot_text(collect_snapshot(db, log, now=NOW), "tickets.json"))["tickets"]
    history = packet(db, log)["history"]
    assert history == {
        "state": "waiting-max",
        "round": 2,
        "round_cap": 3,
        "hops": tickets[f"{REPO}#{WAITING}"]["hops"],
        "retries": 1,
        "ci": {"check": "tests", "status": "completed", "conclusion": "failure"},
        "qa": {"result": "FAIL", "passed": 3, "total": 4,
               "evidence": ["/qa/runs/", "0123456789abcdef", "0123456789abcdef"]},
        "spend": {"jobs": 2, "tokens_in": 1500, "tokens_out": 300, "cost_usd": 1.75},
        "blocks": [f"{REPO}#41", f"{REPO}#42"],
        "latest_job": {"job_id": "e5f6a7b8", "has_stream": True},
    }
    assert history["hops"] == 3


def test_qa_evidence_is_null_unless_present(tmp_path: Path) -> None:
    db, log = strip_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE qa_runs SET bucket_deleted_at = ? WHERE run_id = ?", (NOW - 10, QA_RUN))
    assert packet(db, log)["history"]["qa"] == {"result": "FAIL", "passed": 3, "total": 4, "evidence": None}


def test_round_cap_and_stream_follow_the_newest_jobs(tmp_path: Path) -> None:
    db, log = strip_db(tmp_path)
    with sqlite3.connect(db) as connection:
        add_job(connection, "c9d8e7f6-review", action="review", ticket_id=WAITING, state="queued",
                created_at=NOW - 100, detail='{"round":"1/5"}')
    history = packet(db, log)["history"]
    assert history["round_cap"] == 5
    assert history["latest_job"] == {"job_id": "c9d8e7f6", "has_stream": False}


@pytest.mark.parametrize("old_times", [
    {"started_at": NOW - 800, "completed_at": NOW - 700},
    {"completed_at": NOW - 700},
])
def test_ci_is_the_check_that_ran_newest_not_the_one_polled_last(tmp_path: Path, old_times: dict) -> None:
    db, log = strip_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ci_jobs")
        add_ci(connection, WAITING, "a" * 40, "old-lint", "completed", "failure",
               created_at=None, seen_at=NOW - 60, first_seen_at=NOW - 60, **old_times)
        add_ci(connection, WAITING, "a" * 40, "new-tests", "in_progress",
               created_at=NOW - 120, started_at=NOW - 110, seen_at=NOW - 60)
    assert packet(db, log)["history"]["ci"] == {"check": "new-tests", "status": "in_progress", "conclusion": None}


def test_ci_is_the_newest_check_when_an_older_queued_check_is_still_polled(tmp_path: Path) -> None:
    db, log = strip_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ci_jobs")
    old = check("old-queued", "queued", run="11", job="100")
    new = check("new-tests", "in_progress", run="12", job="101", started=NOW - 180)
    runs = {"12": (RunJob("101", "new-tests", "in_progress", created_at=NOW - 200, started_at=NOW - 180),)}

    def poll(now: float, *checks) -> None:
        ticket = TrackedTicket(repo=REPO, ticket_id=WAITING, factory=factory(), comments=(), current_head="a" * 40,
                               ci={"a" * 40: CIResult("pending", checks=checks)}, risk="low", pr_number=WAITING)
        ci_board.record(lambda: sqlite3.connect(db), [ticket], now,
                        run_jobs=lambda _repo, run: runs.get(run, ()), job_log=None, log=None)

    poll(NOW - 600, old)
    poll(NOW - 120, old, new)
    assert packet(db, log)["history"]["ci"] == {"check": "new-tests", "status": "in_progress", "conclusion": None}


def _external(check_id: int, name: str, status: str, conclusion: str | None = None, *,
              suite: int = 1, started: float | None = None, completed: float | None = None):
    def iso(moment: float | None) -> str | None:
        return None if moment is None else datetime.fromtimestamp(moment, timezone.utc).isoformat()

    return _check_row({"id": check_id, "name": name, "status": status, "conclusion": conclusion,
                       "started_at": iso(started), "completed_at": iso(completed),
                       "details_url": f"https://ci.example.org/checks/{check_id}", "check_suite": {"id": suite}})


def _poll(db: Path, now: float, *checks) -> None:
    ticket = TrackedTicket(repo=REPO, ticket_id=WAITING, factory=factory(), comments=(), current_head="a" * 40,
                           ci={"a" * 40: CIResult("pending", checks=checks)}, risk="low", pr_number=WAITING)
    ci_board.record(lambda: sqlite3.connect(db), [ticket], now, run_jobs=None, job_log=None, log=None)


def test_ci_ranks_a_completed_check_by_its_completion_not_its_later_first_observation(tmp_path: Path) -> None:
    db, log = strip_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ci_jobs")
    _poll(db, NOW - 120, _external(1, "old-cancelled", "completed", "cancelled", completed=NOW - 700),
          _external(2, "new-running", "in_progress", suite=2, started=NOW - 180))
    assert packet(db, log)["history"]["ci"] == {"check": "new-running", "status": "in_progress", "conclusion": None}


def test_ci_first_observation_belongs_to_the_check_attempt_not_an_earlier_attempt_of_its_name(
    tmp_path: Path,
) -> None:
    db, log = strip_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ci_jobs")
    first = _external(3, "external-test", "completed", "failure", suite=7, completed=NOW - 600)
    running = _external(2, "new-running", "in_progress", suite=2, started=NOW - 180)
    _poll(db, NOW - 580, first)
    _poll(db, NOW - 170, first, running)
    _poll(db, NOW - 30, running, _external(4, "external-test", "queued", suite=7))
    with sqlite3.connect(db) as connection:
        assert connection.execute(
            "SELECT first_seen_at FROM ci_jobs WHERE check_name = 'external-test'"
        ).fetchone() == (NOW - 30,)
    assert packet(db, log)["history"]["ci"] == {"check": "external-test", "status": "queued", "conclusion": None}


@pytest.mark.parametrize("blocker", ["39", "40"])
def test_blocks_match_a_feeder_blocker_naming_the_source_issue_or_the_pr(tmp_path: Path, blocker: str) -> None:
    db, log = strip_db(tmp_path, blocked=())
    with sqlite3.connect(db) as connection:
        connection.execute("INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, '#39', 40)",
                           (REPO, WAITING))
        _feeder_item(connection, "41", f"waiting on {REPO}#{blocker}")
    found = packet(db, log)
    assert (found["source"], found["pr"]) == ("#39", "40")
    assert found["history"]["blocks"] == [f"{REPO}#41"]


def test_blocks_match_a_feeder_blocker_naming_a_linear_tickets_pr(tmp_path: Path) -> None:
    db, log = strip_db(tmp_path, blocked=())
    child, pr = Ref("github", REPO, "45"), Ref("github", REPO, "49")
    wait = blocker_waits({child: GateLines(blocked_by=frozenset({pr}))}, {pr: RefStatus(Progress.OPEN, is_pull=True)})
    with sqlite3.connect(db) as connection:
        add_ticket(connection, REPO, "OPS-55", tracker="linear", state="waiting-max", paused_action="clarify")
        connection.execute("INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, 'OPS-55', "
                           "'OPS-55', '49')", (REPO,))
        _feeder_item(connection, "45", wait[child].reason)
    found = json.loads(snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json"))["tickets"][f"{REPO}#OPS-55"]
    assert found["pr"] == "49"
    assert found["history"]["blocks"] == [f"{REPO}#45"]


def test_history_strip_degrades_on_a_db_missing_tables(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE tracked_tickets (repo TEXT, ticket_id TEXT, tracker TEXT, tracked_at REAL)")
        connection.execute(
            "CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT, review_round INTEGER, "
            "gate_count INTEGER, stuck INTEGER, stuck_reason TEXT, paused_action TEXT)"
        )
        connection.execute("INSERT INTO tracked_tickets VALUES (?, ?, 'github', ?)", (REPO, WAITING, NOW - 600))
        connection.execute(
            "INSERT INTO ticket_state VALUES (?, ?, 'waiting-max', 1, 0, 0, NULL, 'clarify')", (REPO, WAITING)
        )
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    assert packet(db, log)["history"] == {
        "state": "waiting-max",
        "round": 1,
        "round_cap": None,
        "hops": 1,
        "retries": 0,
        "ci": None,
        "qa": None,
        "spend": {"jobs": 0, "tokens_in": None, "tokens_out": None, "cost_usd": None},
        "blocks": [],
        "latest_job": None,
    }


def test_strip_strings_are_redacted_and_capped(tmp_path: Path) -> None:
    long_issue = f"{EMAIL} " + "x" * 5000
    blocked = tuple(str(number) for number in range(100, 125)) + (long_issue,)
    db, log = strip_db(tmp_path, check=f"{SECRET} " + "y" * 5000, blocked=blocked)
    raw = snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json")
    assert SECRET not in raw
    assert EMAIL not in raw
    history = json.loads(raw)["tickets"][f"{REPO}#{WAITING}"]["history"]
    assert history["ci"]["check"].startswith("[redacted-token] y")
    assert len(history["ci"]["check"]) == CAPS["check"]
    assert len(history["blocks"]) == LIST_CAPS["blocks"]
    assert all(len(ref) <= CAPS["block"] for ref in history["blocks"])
    assert len(history["latest_job"]["job_id"]) <= CAPS["job_id"]


def test_every_packet_string_is_within_its_cap(tmp_path: Path) -> None:
    db, log = strip_db(tmp_path, check="z" * 5000)
    inbox = json.loads(snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json"))["tickets"]
    for found in inbox.values():
        for field in ("wait_key", "repo", "ticket_id", "source", "pr"):
            assert found.get(field) is None or len(found[field]) <= CAPS[field], field
        history = found["history"]
        assert history["ci"] is None or len(history["ci"]["check"]) <= CAPS["check"]
        assert all(len(part) <= CAPS["evidence"] for part in (history["qa"] or {}).get("evidence") or []
                   if part != "/qa/runs/")


PLAN = """<!-- orch:v1 kind=plan from=claude-bot role=builder -->
Estimate: 900

## Proposed split

### Inbox packet file
- ac-1: inbox.json is written.
Estimate: 300

### Inbox substance
- ac-1: each packet carries its substance.
Estimate: 400
Depends on: part 1
"""
OVER_SIZE = json.dumps({
    "detail": "plan-over-size: estimate=900 x1.5=1350 (line 1000), criteria=7 (line 6), "
              "https://github.com/maxharris1/cleffy/pull/40#issuecomment-901\n### Inbox packet file",
    "link": "https://github.com/maxharris1/cleffy/pull/40#issuecomment-901",
    "project_bot": "grok-bot",
})
QUESTIONS = """<!-- orch:v1 kind=questions from=claude-bot role=builder -->

- [product] Which auth mode should the bridge use?
  - Google sign-in
  - API key
  - Default: API key
- [product] Ship behind a flag?
"""
LINEAR_COMMENT = "0f3c2a4e-9b1d-4c7a-8e2f-5a6b7c8d9e0f"


def _ticket_state(connection: sqlite3.Connection, ticket_id: str, **columns: object) -> None:
    connection.execute(
        f"UPDATE ticket_state SET {', '.join(f'{name} = ?' for name in columns)} WHERE repo = ? AND ticket_id = ?",
        (*columns.values(), REPO, ticket_id),
    )


def _plan_size(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="waiting-max", paused_action="build")
    _ticket_state(connection, WAITING, paused_question_id="901", paused_plan_text=PLAN)
    connection.execute("INSERT INTO plan_events VALUES (?, ?, '901', 'waiting-max-size')", (REPO, WAITING))
    add_job(connection, "c1a2r3i4-clarify", action="clarify", recipient="grok", ticket_id=WAITING, state="done",
            created_at=NOW - 500, detail=OVER_SIZE)
    connection.execute("UPDATE jobs SET source_comment_id = '901' WHERE id = 'c1a2r3i4-clarify'")


def _question(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="waiting-max", paused_action="build")
    _ticket_state(connection, WAITING, paused_question_id="902", paused_question_text=QUESTIONS)


def _stuck(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="review", stuck=1, stuck_reason="job-timeout", paused_action="review")
    add_job(connection, "w4k3j0b1-review", action="review", recipient="codex", ticket_id=WAITING, state="failed",
            created_at=NOW - 900)
    _ticket_state(connection, WAITING, stuck_since=NOW - 700, stuck_wake_job_id="w4k3j0b1-review")


def _waiting_external(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="waiting-external")
    _ticket_state(connection, WAITING, external_at=NOW - 3600)
    connection.execute(
        "INSERT INTO linear_states (repo, ticket_id, state_name, state_type, read_at) VALUES (?, ?, ?, ?, ?)",
        (REPO, WAITING, "In Review", "started", NOW - 60),
    )


FINDINGS = '["F-2", "F-5"]'
QA_FAILED = '["qa-3", "qa-7"]'
STOP_QUESTION = "F-2 came back after round 2: the retry loop still swallows the timeout. Which way?"
HOLD_REASONS = "high-risk, touches lib/dispatch,"


def _review_event(connection: sqlite3.Connection, comment_id: str, outcome: str, *, ticket_id: str = WAITING,
                  finding_ids: str | None = FINDINGS, qa_failed: str | None = QA_FAILED) -> None:
    connection.execute(
        "INSERT INTO review_events (repo, ticket_id, comment_id, outcome, qa_failed, finding_ids) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (REPO, ticket_id, comment_id, outcome, qa_failed, finding_ids),
    )


def _stop_clarify(connection: sqlite3.Connection, comment_id: str, question: str, *, ticket_id: str = WAITING) -> None:
    job_id = f"c{comment_id}-clarify"
    add_job(connection, job_id, action="clarify", recipient="grok", ticket_id=ticket_id, state="done",
            created_at=NOW - 400,
            detail=json.dumps({"project_bot": "grok-bot", "detail": "review-repeat", "question": question}))
    connection.execute("UPDATE jobs SET source_comment_id = ? WHERE id = ?", (comment_id, job_id))


def _parked_stop(connection: sqlite3.Connection, outcome: str, comment_id: str, *, ticket_id: str = WAITING,
                 question: str = STOP_QUESTION, finding_ids: str = FINDINGS) -> None:
    add_ticket(connection, REPO, ticket_id, state="waiting-max", paused_action="fix")
    _ticket_state(connection, ticket_id, paused_question_id=comment_id)
    _review_event(connection, comment_id, outcome, ticket_id=ticket_id, finding_ids=finding_ids)
    _stop_clarify(connection, comment_id, question, ticket_id=ticket_id)


def _repeat_stop(connection: sqlite3.Connection) -> None:
    _parked_stop(connection, "waiting-max-repeat", "904")


def _unsat(connection: sqlite3.Connection) -> None:
    _parked_stop(connection, "waiting-max-unsat", "905")


def _engine_decision(connection: sqlite3.Connection, subject: str, outcome: str, *, ticket_id: str = WAITING) -> None:
    connection.execute(
        "INSERT INTO engine_decisions (repo, ticket_id, site, subject, rule, outcome, checks, finding_ids, "
        "decided_at) VALUES (?, ?, 'cap', ?, 'cap-extension', ?, '[]', '[]', ?)",
        (REPO, ticket_id, subject, outcome, NOW - 300),
    )


def _capped_stop(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="capped", review_round=3)
    _review_event(connection, "906", "capped-review", finding_ids='["F-1"]', qa_failed=None)
    _review_event(connection, "907", "capped-review")
    _engine_decision(connection, "906", "escalated")
    _engine_decision(connection, "907", "granted")


def _blocked_stop(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="blocked")
    _review_event(connection, "908", "blocked-review", finding_ids='["F-9"]', qa_failed=None)


def _ship_hold(connection: sqlite3.Connection, reasons: str, *, ticket_id: str = WAITING, head: str = "h2",
               approver: str = "maxharris1") -> None:
    connection.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, ?, ?, ?, ?, '55', ?)",
        (REPO, ticket_id, head, approver, reasons, NOW - 50),
    )


def _awaiting_ok(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="awaiting-ok")
    _ship_hold(connection, HOLD_REASONS)
    _run(connection, QA_RUN, WAITING, repo=REPO, result="PASS", finished_at=NOW - 400)
    _lane(connection, QA_RUN, 0, ["qa-1", "qa-2"], results={"qa-1": "verified", "qa-2": "failed"})


def _db_dir(connection: sqlite3.Connection) -> Path:
    return Path(connection.execute("PRAGMA database_list").fetchone()[2]).parent


def _visual_qa_review(connection: sqlite3.Connection, *, ticket_id: str = WAITING, run_id: str = QA_RUN,
                      reasons: str = "visual-qa-review", approver: str = "maxharris1") -> None:
    add_ticket(connection, REPO, ticket_id, state="awaiting-ok")
    _ship_hold(connection, reasons, ticket_id=ticket_id, approver=approver)
    evidence = _make_lane_evidence(_db_dir(connection) / "qa-evidence", run_id)
    _run(connection, run_id, ticket_id, repo=REPO, result="PASS", finished_at=NOW - 400, evidence_dir=str(evidence))
    _lane(connection, run_id, 0, ["qa-1"], results={"qa-1": "verified"})


QA_PARKED_HEAD = "a" * 40


def _qa_parked(
    connection: sqlite3.Connection,
    *,
    ticket_id: str = WAITING,
    head: str = QA_PARKED_HEAD,
    run_prefix: str = "parked",
) -> None:
    add_ticket(connection, REPO, ticket_id, state="waiting-max", paused_action="qa")
    _ticket_state(connection, ticket_id, paused_head=head, paused_question_id="909")
    _run(connection, f"{run_prefix}-1", ticket_id, repo=REPO, head=head, state="cancelled",
         reason="job-failed", finished_at=NOW - 500)
    _run(connection, f"{run_prefix}-2", ticket_id, repo=REPO, head=head, state="reported",
         result="BLOCKED", finished_at=NOW - 400)


SUBSTANCES = {
    "repeat-stop": (_repeat_stop, {
        "stop": "repeat",
        "finding_ids": ["F-2", "F-5"],
        "qa_failed": ["qa-3", "qa-7"],
        "context": STOP_QUESTION,
        "options": ["Another round", "Overrule the finding", "Split"],
    }),
    "unsat": (_unsat, {
        "stop": "unsat",
        "finding_ids": ["F-2", "F-5"],
        "qa_failed": ["qa-3", "qa-7"],
        "context": STOP_QUESTION,
        "options": ["Change the criterion", "Fix round", "Split"],
    }),
    "capped": (_capped_stop, {"finding_ids": ["F-2", "F-5"], "qa_failed": ["qa-3", "qa-7"], "engine_outcome": "granted"}),
    "blocked": (_blocked_stop, {"finding_ids": ["F-9"], "qa_failed": [], "engine_outcome": None}),
    "awaiting-ok": (_awaiting_ok, {
        "hold_reasons": ["high-risk", "touches lib/dispatch"],
        "approver": "maxharris1",
        "qa": {"result": "PASS", "passed": 1, "total": 2},
    }),
    "visual-qa-review": (_visual_qa_review, {
        "hold_reasons": ["visual-qa-review"],
        "approver": "maxharris1",
        "qa": {"result": "PASS", "passed": 1, "total": 1},
        "media_count": 2,
    }),
    "plan-size": (_plan_size, {
        "estimate": 900,
        "padded": 1350,
        "cap_lines": 1000,
        "criteria": 7,
        "cap_criteria": 6,
        "parts": [{"title": "Inbox packet file", "estimate": 300}, {"title": "Inbox substance", "estimate": 400}],
    }),
    "question": (_question, {
        "questions": [
            {"text": "Which auth mode should the bridge use?",
             "options": ["Google sign-in", "API key"], "default": "API key"},
            {"text": "Ship behind a flag?", "options": [], "default": None},
        ],
        "asked_on": "github",
    }),
    "qa-parked": (_qa_parked, {"head": QA_PARKED_HEAD}),
    "stuck": (_stuck, {
        "stuck_reason": "job-timeout",
        "stuck_since": NOW - 700,
        "failing_step": {"action": "review", "recipient": "codex"},
    }),
    "waiting-external": (_waiting_external, {"linear_state": "In Review", "external_at": NOW - 3600}),
}


def substance_db(tmp_path: Path, seed) -> tuple[Path, Path]:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        seed(connection)
    return db, log


def test_substance_registry_covers_every_why() -> None:
    assert set(SUBSTANCE) == set(WHYS)
    assert set(SUBSTANCES) == set(WHYS)


@pytest.mark.parametrize("why", list(SUBSTANCES))
def test_substance_for_each_wait_reason(tmp_path: Path, why: str) -> None:
    seed, expected = SUBSTANCES[why]
    found = packet(*substance_db(tmp_path, seed))
    assert found["why"] == why
    assert found["substance"] == expected


def test_every_packet_carries_the_substance_of_its_why(tmp_path: Path) -> None:
    _, _, inbox = published(tmp_path)
    assert {key: (found["why"], sorted(found["substance"])) for key, found in inbox["tickets"].items()} == {
        "aut0-code/aut0#AUT-7": ("stuck", ["failing_step", "stuck_reason", "stuck_since"]),
        "maxharris1/tracy-harris-coaching#5": ("question", ["asked_on", "questions"]),
    }


def test_plan_size_caps_are_null_without_the_parking_clarify_job(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _plan_size(connection)
        connection.execute("DELETE FROM jobs WHERE id = 'c1a2r3i4-clarify'")

    substance = packet(*substance_db(tmp_path, seed))["substance"]
    assert {field: substance[field] for field in ("estimate", "padded", "cap_lines", "criteria", "cap_criteria")} == {
        "estimate": 900, "padded": None, "cap_lines": None, "criteria": None, "cap_criteria": None,
    }


@pytest.mark.parametrize(("detail", "expected"), [
    ("plan-over-size: estimate=321 x1e+16=3210000000000000000 (line 400), criteria=2 (line 5), link",
     {"padded": 3210000000000000000, "cap_lines": 400, "criteria": 2, "cap_criteria": 5}),
    ("plan-over-size: lines=401 (line 400), criteria=2 (line 5), link",
     {"padded": None, "cap_lines": 400, "criteria": 2, "cap_criteria": 5}),
])
def test_plan_size_keeps_every_number_the_clarify_detail_holds(tmp_path: Path, detail: str, expected: dict) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _plan_size(connection)
        connection.execute("UPDATE jobs SET detail = ? WHERE id = 'c1a2r3i4-clarify'",
                           (json.dumps({"detail": detail}),))

    substance = packet(*substance_db(tmp_path, seed))["substance"]
    assert {field: substance[field] for field in expected} == expected


def test_capped_engine_outcome_is_null_without_a_decision_on_the_stop(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _capped_stop(connection)
        connection.execute("DELETE FROM engine_decisions WHERE subject = '907'")

    assert packet(*substance_db(tmp_path, seed))["substance"] == {
        "finding_ids": ["F-2", "F-5"], "qa_failed": ["qa-3", "qa-7"], "engine_outcome": None,
    }


def test_stop_lists_are_empty_when_the_event_json_is_missing_or_invalid(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _repeat_stop(connection)
        connection.execute("UPDATE review_events SET finding_ids = 'not json', qa_failed = NULL")

    substance = packet(*substance_db(tmp_path, seed))["substance"]
    assert (substance["finding_ids"], substance["qa_failed"]) == ([], [])


def test_a_merge_queue_hold_without_a_ship_hold_row_has_empty_hold_substance(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ticket(connection, REPO, WAITING, state="merge-queue")
        _ticket_state(connection, WAITING, queue_hold_head="h2")
        _run(connection, QA_RUN, WAITING, repo=REPO, result="PASS", finished_at=NOW - 400)

    found = packet(*substance_db(tmp_path, seed))
    assert found["why"] == "awaiting-ok"
    assert found["substance"] == {"hold_reasons": [], "approver": None, "qa": None}


def test_hold_qa_is_the_held_heads_run_not_a_newer_heads(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _awaiting_ok(connection)
        _run(connection, "fedcba9876543210" * 2, WAITING, repo=REPO, head="h3", result="FAIL", finished_at=NOW - 100)

    found = packet(*substance_db(tmp_path, seed))
    assert found["history"]["qa"]["result"] == "FAIL"
    assert found["substance"]["qa"] == {"result": "PASS", "passed": 1, "total": 2}


def test_hold_qa_counts_no_scenarios_when_qa_lanes_has_no_scenarios_column(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _awaiting_ok(connection)
        connection.execute("ALTER TABLE qa_lanes DROP COLUMN scenarios")

    found = packet(*substance_db(tmp_path, seed))
    assert found["substance"]["qa"] == {"result": "PASS", "passed": 0, "total": 0}


def test_hold_qa_is_the_current_attempt_while_a_rerun_is_queued(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _visual_qa_review(connection)
        connection.execute("UPDATE qa_runs SET state = 'cancelled', reason = 'rerun-qa' WHERE run_id = ?", (QA_RUN,))
        _run(connection, "fedcba9876543210" * 2, WAITING, repo=REPO, state="queued")

    found = packet(*substance_db(tmp_path, seed))
    assert found["substance"]["qa"] == {"result": None, "passed": None, "total": None}
    assert found["substance"]["media_count"] == 2


def test_hold_qa_of_a_carried_run_counts_its_source_runs_scenarios(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ticket(connection, REPO, WAITING, state="awaiting-ok")
        _ship_hold(connection, HOLD_REASONS)
        _run(connection, QA_RUN, WAITING, repo=REPO, head="h1", result="PASS", finished_at=NOW - 400)
        _lane(connection, QA_RUN, 0, ["qa-1", "qa-2"], results={"qa-1": "verified", "qa-2": "failed"})
        _run(connection, "fedcba9876543210" * 2, WAITING, repo=REPO, scope="none", result="PASS",
             reason=f"carried:{QA_RUN}", finished_at=NOW - 100)

    assert packet(*substance_db(tmp_path, seed))["substance"]["qa"] == {"result": "PASS", "passed": 1, "total": 2}


def test_hold_qa_reads_a_qa_runs_table_without_evidence_columns(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _awaiting_ok(connection)
        connection.execute("ALTER TABLE qa_runs DROP COLUMN evidence_dir")
        connection.execute("ALTER TABLE qa_runs DROP COLUMN bucket_deleted_at")

    assert packet(*substance_db(tmp_path, seed))["substance"]["qa"] == {"result": "PASS", "passed": 1, "total": 2}


def test_stuck_failing_step_falls_back_to_the_paused_action(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ticket(connection, REPO, WAITING, state="building", stuck=1, stuck_reason="ci-never-started",
                   paused_action="fix")
        _ticket_state(connection, WAITING, paused_recipient="claude", stuck_since=NOW - 200)

    assert packet(*substance_db(tmp_path, seed))["substance"] == {
        "stuck_reason": "ci-never-started",
        "stuck_since": NOW - 200,
        "failing_step": {"action": "fix", "recipient": "claude"},
    }


def test_pre_pr_linear_question_carries_parsed_questions(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        add_ticket(connection, REPO, "OPS-60", tracker="linear", state="waiting-max", paused_action="clarify")
        _ticket_state(connection, "OPS-60", paused_question_id=LINEAR_COMMENT, paused_question_text=QUESTIONS)

    db, log = substance_db(tmp_path, seed)
    found = json.loads(snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json"))["tickets"][f"{REPO}#OPS-60"]
    assert (found["tracker"], found.get("pr"), found["why"]) == ("linear", None, "question")
    assert found["substance"] == {**SUBSTANCES["question"][1], "asked_on": "linear"}


def _parametrized_bodies(test: object) -> list[str]:
    bodies = []
    for mark in getattr(test, "pytestmark", []):
        if mark.name != "parametrize":
            continue
        names, rows = mark.args[0], mark.args[1]
        names = [name.strip() for name in names.split(",")] if isinstance(names, str) else list(names)
        if "body" not in names:
            continue
        at = names.index("body")
        for row in rows:
            values = row.values if hasattr(row, "values") else row if len(names) > 1 else (row,)
            bodies.append(values[at])
    return [body for body in bodies if isinstance(body, str)]


def accepted_asks() -> list[str]:
    found = [ask_parse.AGENT_BODY, ask_parse.WRITTEN, ask_parse.ORDINARY_QUESTION, ask_parse.STOP_BODY]
    for test in vars(ask_parse).values():
        if callable(test) and getattr(test, "__name__", "").startswith("test_"):
            found += _parametrized_bodies(test)
    asks = []
    for body in dict.fromkeys(found):
        posted = body if ask_parse.server.is_question_handoff(body.split("\n", 1)[0]) else ask_parse.HEADER + body
        if ask_parse.server.parse_ask(posted).get("kind") in ("questions", "stop"):
            asks.append(posted)
    return asks


def parsed_by_the_server(posted: str) -> list[dict]:
    parsed = ask_parse.server.parse_ask(posted)
    if parsed["kind"] == "stop":
        asked = [(parsed["opening"], [option["name"] for option in parsed["options"]], None)]
    else:
        product = [q for q in parsed["questions"] if q["tag"] == "product"]
        asked = [(q["text"], q["options"], q["default"]) for q in product or parsed["questions"]]
    return [
        {"text": _clean(text, CAPS["question"]),
         "options": [_clean(option, CAPS["option"]) for option in options[: LIST_CAPS["options"]]],
         "default": None if default is None else _clean(default, CAPS["option"])}
        for text, options, default in asked[: LIST_CAPS["questions"]]
    ]


def stored_ask(posted: str) -> str:
    try:
        return parse_comment(posted).body.strip()
    except HandoffError:
        return posted


def test_every_accepted_ask_fixture_is_collected() -> None:
    asks = accepted_asks()
    assert len(asks) > 60
    assert ask_parse.ORDINARY_QUESTION in asks and ask_parse.HEADER + ask_parse.STOP_BODY in asks


@pytest.mark.parametrize(("ticket_id", "tracker", "comment_id"), [(WAITING, "github", "904"),
                                                                 ("OPS-61", "linear", LINEAR_COMMENT)])
def test_packet_and_cockpit_read_every_accepted_ask_as_the_server_parses_it(
        tmp_path: Path, ticket_id: str, tracker: str, comment_id: str) -> None:
    asks = accepted_asks()
    ids = [f"{ticket_id}-{n}" for n in range(len(asks))]

    def seed(connection: sqlite3.Connection) -> None:
        for each, posted in zip(ids, asks):
            add_ticket(connection, REPO, each, tracker=tracker, state="waiting-max", paused_action="build")
            _ticket_state(connection, each, paused_question_id=comment_id, paused_question_text=stored_ask(posted))

    db, log = substance_db(tmp_path, seed)
    snapshot = collect_snapshot(db, log, now=NOW)
    inbox = json.loads(snapshot_text(snapshot, "inbox.json"))["tickets"]
    rows = {row["record"]: row for row in json.loads(snapshot_text(snapshot, "status.json"))["tickets"]}
    for each, posted in zip(ids, asks):
        key = f"{REPO}#{each}"
        expected = parsed_by_the_server(posted)
        assert inbox[key]["substance"] == {"questions": expected, "asked_on": tracker}, posted
        shown = [{"text": entry["text"], "options": entry["options"]} for entry in expected]
        assert rows[key].get("questions", []) == shown, posted


HEADER = "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"
ASK_FORMATS = {
    "prose-owns-its-bullets": (
        f"{HEADER}Which button label should we use?\n- Need help?\n- Contact support\nDefault: Contact support",
        [{"text": "Which button label should we use?", "options": ["Need help?", "Contact support"],
          "default": "Contact support"}],
    ),
    "two-prose-questions": (
        f"{HEADER}Which region should we use?\n\nWhich export format?\n- CSV\n- JSON",
        [{"text": "Which region should we use?", "options": [], "default": None},
         {"text": "Which export format?", "options": ["CSV", "JSON"], "default": None}],
    ),
    "classified-default-able": (
        f"{HEADER}- [default-able] Retry backoff seconds?\n  - Default: 5s\n",
        [{"text": "Retry backoff seconds?", "options": [], "default": "5s"}],
    ),
    "options-heading-under-a-prose-question": (
        ask_parse.ORDINARY_QUESTION,
        [{"text": "We still need an export format. Which option settles it?",
          "options": ["CSV: Preserves rows.", "JSON: Preserves nesting."], "default": None}],
    ),
    "intro-over-numbered-questions": (
        f"{HEADER}Could you confirm these two decisions?\n1. Which region?\n2. Which export format?",
        [{"text": "Which region?", "options": [], "default": None},
         {"text": "Which export format?", "options": [], "default": None}],
    ),
    "intro-over-numbered-questions-with-options": (
        f"{HEADER}Could you confirm these two decisions?\n1. Which region?\n   - East\n   - West\n"
        "   - Default: East\n2. Which export format?\n   - CSV\n   - JSON\n   - Default: CSV",
        [{"text": "Which region?", "options": ["East", "West"], "default": "East"},
         {"text": "Which export format?", "options": ["CSV", "JSON"], "default": "CSV"}],
    ),
    "stop-ask": (
        ask_parse.STOP_BODY,
        [{"text": "The reviewer blocked f-1 again in round 3. Which option settles it?",
          "options": ["Another round", "Overrule the finding", "Split"], "default": None}],
    ),
}


@pytest.mark.parametrize("ask", list(ASK_FORMATS))
@pytest.mark.parametrize(("ticket_id", "tracker", "comment_id"), [(WAITING, "github", "904"),
                                                                 ("OPS-61", "linear", LINEAR_COMMENT)])
def test_every_accepted_ask_format_keeps_each_question_with_its_own_options_and_default(
        tmp_path: Path, ask: str, ticket_id: str, tracker: str, comment_id: str) -> None:
    body, expected = ASK_FORMATS[ask]

    def seed(connection: sqlite3.Connection) -> None:
        add_ticket(connection, REPO, ticket_id, tracker=tracker, state="waiting-max", paused_action="build")
        _ticket_state(connection, ticket_id, paused_question_id=comment_id, paused_question_text=stored_ask(body))

    db, log = substance_db(tmp_path, seed)
    snapshot = collect_snapshot(db, log, now=NOW)
    key = f"{REPO}#{ticket_id}"
    found = json.loads(snapshot_text(snapshot, "inbox.json"))["tickets"][key]
    assert found["substance"] == {"questions": expected, "asked_on": tracker}
    status = json.loads(snapshot_text(snapshot, "status.json"))
    row = next(item for item in status["tickets"] if item["record"] == key)
    assert row["questions"] == [{"text": entry["text"], "options": entry["options"]} for entry in expected]


@pytest.mark.parametrize(("ticket_id", "tracker", "comment_id"), [(WAITING, "github", "905"),
                                                                 ("OPS-62", "linear", LINEAR_COMMENT)])
def test_the_product_question_survives_the_cap_behind_other_classifications(
        tmp_path: Path, ticket_id: str, tracker: str, comment_id: str) -> None:
    asked = [ClassifiedQuestion(f"Does log {n} exist?", "observable") for n in range(LIST_CAPS["questions"])]
    asked.append(ClassifiedQuestion("Retry backoff seconds?", "default-able", default="5s"))
    asked.append(ClassifiedQuestion("May exports include names?", "product"))
    posted = TicketFlow().post_questions("Prepare exports", asked)

    def seed(connection: sqlite3.Connection) -> None:
        add_ticket(connection, REPO, ticket_id, tracker=tracker, state="waiting-max", paused_action="build")
        _ticket_state(connection, ticket_id, paused_question_id=comment_id, paused_question_text=stored_ask(posted))

    db, log = substance_db(tmp_path, seed)
    snapshot = collect_snapshot(db, log, now=NOW)
    key = f"{REPO}#{ticket_id}"
    found = json.loads(snapshot_text(snapshot, "inbox.json"))["tickets"][key]
    product = {"text": "May exports include names?", "options": [], "default": None}
    assert found["substance"]["questions"] == [product]
    assert [entry["text"] for entry in extract_open_questions(stored_ask(posted))] == [product["text"]]
    status = json.loads(snapshot_text(snapshot, "status.json"))
    row = next(item for item in status["tickets"] if item["record"] == key)
    assert row["questions"] == [{"text": product["text"], "options": []}]


def test_substance_text_is_redacted_and_capped(tmp_path: Path) -> None:
    secret_line = f"{SECRET} {EMAIL} " + "q" * 5000
    plan = PLAN.replace("### Inbox packet file", f"### {secret_line}")
    questions = (
        "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n\n"
        f"- [product] {secret_line}?\n  - {secret_line}\n  - Default: {secret_line}\n"
    )

    def plan_seed(connection: sqlite3.Connection) -> None:
        _plan_size(connection)
        _ticket_state(connection, WAITING, paused_plan_text=plan)
        add_ticket(connection, REPO, "41", state="waiting-max", paused_action="build")
        _ticket_state(connection, "41", paused_question_id="903", paused_question_text=questions)
        add_ticket(connection, REPO, "42", state="review", stuck=1, stuck_reason=secret_line)
        _parked_stop(connection, "waiting-max-unsat", "910", ticket_id="43", question=secret_line,
                     finding_ids=json.dumps([secret_line]))
        add_ticket(connection, REPO, "44", state="awaiting-ok")
        _ship_hold(connection, f"{secret_line}, other", ticket_id="44", approver=secret_line)

    db, log = substance_db(tmp_path, plan_seed)
    raw = snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json")
    assert SECRET not in raw
    assert EMAIL not in raw
    inbox = json.loads(raw)["tickets"]
    title = inbox[f"{REPO}#{WAITING}"]["substance"]["parts"][0]["title"]
    asked = inbox[f"{REPO}#41"]["substance"]["questions"][0]
    reason = inbox[f"{REPO}#42"]["substance"]["stuck_reason"]
    assert title.startswith("[redacted-token]") and len(title) == CAPS["part_title"]
    assert asked["text"].startswith("[redacted-token]") and len(asked["text"]) == CAPS["question"]
    assert all("[redacted-token]" in option and len(option) == CAPS["option"] for option in asked["options"])
    assert asked["default"].startswith("[redacted-token]") and len(asked["default"]) == CAPS["option"]
    assert reason.startswith("[redacted-token]") and len(reason) == CAPS["stuck_reason"]
    stop = inbox[f"{REPO}#43"]["substance"]
    assert stop["context"].startswith("[redacted-token]") and len(stop["context"]) == CAPS["stop_context"]
    assert stop["finding_ids"][0].startswith("[redacted-token]")
    assert len(stop["finding_ids"][0]) == CAPS["finding_id"]
    hold = inbox[f"{REPO}#44"]["substance"]
    assert hold["hold_reasons"][0].startswith("[redacted-token]")
    assert len(hold["hold_reasons"][0]) == CAPS["hold_reason"]
    assert hold["hold_reasons"][1] == "other"
    assert hold["approver"].startswith("[redacted-token]") and len(hold["approver"]) == CAPS["approver"]


def test_substance_lists_are_capped(tmp_path: Path) -> None:
    parts = "".join(f"\n### Part {n}\n- ac-1: part {n} works.\nEstimate: 10\n" for n in range(15))
    questions = "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n\n" + "".join(
        f"- [product] Question {n}?\n" + "".join(f"  - option {m}\n" for m in range(12)) for n in range(12)
    )

    def seed(connection: sqlite3.Connection) -> None:
        _plan_size(connection)
        _ticket_state(connection, WAITING, paused_plan_text=f"Estimate: 900\n\n## Proposed split\n{parts}")
        add_ticket(connection, REPO, "41", state="waiting-max", paused_action="build")
        _ticket_state(connection, "41", paused_question_id="903", paused_question_text=questions)
        _parked_stop(connection, "waiting-max-repeat", "911", ticket_id="42",
                     finding_ids=json.dumps([f"F-{n}" for n in range(15)]))
        add_ticket(connection, REPO, "43", state="awaiting-ok")
        _ship_hold(connection, ",".join(f"reason-{n}" for n in range(12)), ticket_id="43")

    db, log = substance_db(tmp_path, seed)
    inbox = json.loads(snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json"))["tickets"]
    assert inbox[f"{REPO}#42"]["substance"]["finding_ids"] == [f"F-{n}" for n in range(LIST_CAPS["finding_ids"])]
    assert inbox[f"{REPO}#43"]["substance"]["hold_reasons"] == [f"reason-{n}" for n in range(LIST_CAPS["hold_reasons"])]
    assert len(inbox[f"{REPO}#{WAITING}"]["substance"]["parts"]) == LIST_CAPS["parts"]
    asked = inbox[f"{REPO}#41"]["substance"]["questions"]
    assert len(asked) == LIST_CAPS["questions"]
    assert all(len(entry["options"]) == LIST_CAPS["options"] for entry in asked)


INBOX_BYTE_BUDGET = 700_000
LONG = "w" * 5000
SHORT_FIELDS = {
    "why", "state", "tracker", "status", "conclusion", "result", "asked_on", "stop", "engine_outcome", "action",
    "recipient",
}
FIELD_CAPS = {
    **{field: field for field in ("wait_key", "repo", "ticket_id", "source", "pr", "check", "job_id", "evidence",
                                  "stuck_reason", "approver", "head")},
    "blocks": "block",
    "title": "part_title",
    "text": "question",
    "options": "option",
    "default": "option",
    "finding_ids": "finding_id",
    "qa_failed": "finding_id",
    "hold_reasons": "hold_reason",
    "context": "stop_context",
}
LINEAR_STATE_CAP = 64


def _longest(connection: sqlite3.Connection, ticket_id: str, why: str, index: int) -> None:
    comment_id = str(9000 + index)
    findings = json.dumps([f"F-{n}-{LONG}" for n in range(15)])
    reasons = ",".join(f"reason-{n}-{LONG}" for n in range(12))
    if why in ("repeat-stop", "unsat"):
        outcome = "waiting-max-repeat" if why == "repeat-stop" else "waiting-max-unsat"
        _parked_stop(connection, outcome, comment_id, ticket_id=ticket_id, question=LONG, finding_ids=findings)
        connection.execute("UPDATE review_events SET qa_failed = ? WHERE ticket_id = ?", (findings, ticket_id))
    elif why in ("capped", "blocked"):
        add_ticket(connection, REPO, ticket_id, state=why)
        _review_event(connection, comment_id, f"{why}-review", ticket_id=ticket_id, finding_ids=findings,
                      qa_failed=findings)
        _engine_decision(connection, comment_id, "escalated", ticket_id=ticket_id)
    elif why == "awaiting-ok":
        add_ticket(connection, REPO, ticket_id, state="awaiting-ok")
        _ship_hold(connection, reasons, ticket_id=ticket_id, approver=LONG)
        run_id = f"{index:032x}"
        _run(connection, run_id, ticket_id, repo=REPO, result="FAIL", finished_at=NOW - 400)
        _lane(connection, run_id, 0, ["qa-1", "qa-2"], results={"qa-1": "verified"})
    elif why == "visual-qa-review":
        _visual_qa_review(connection, ticket_id=ticket_id, run_id=f"{index:032x}",
                          reasons=f"visual-qa-review,{reasons}", approver=LONG)
    elif why == "plan-size":
        parts = "".join(f"\n### {LONG} {n}\n- ac-1: works.\nEstimate: 10\n" for n in range(15))
        add_ticket(connection, REPO, ticket_id, state="waiting-max", paused_action="build")
        _ticket_state(connection, ticket_id, paused_question_id=comment_id,
                      paused_plan_text=f"Estimate: 900\n\n## Proposed split\n{parts}")
        connection.execute("INSERT INTO plan_events VALUES (?, ?, ?, 'waiting-max-size')", (REPO, ticket_id, comment_id))
    elif why == "question":
        questions = "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n\n" + "".join(
            f"- [product] {LONG} {n}?\n" + "".join(f"  - {LONG} {m}\n" for m in range(12)) + f"  - Default: {LONG}\n"
            for n in range(12)
        )
        add_ticket(connection, REPO, ticket_id, state="waiting-max", paused_action="build")
        _ticket_state(connection, ticket_id, paused_question_id=comment_id, paused_question_text=questions)
    elif why == "qa-parked":
        _qa_parked(connection, ticket_id=ticket_id, head=LONG, run_prefix=f"parked-{index}")
    elif why == "stuck":
        add_ticket(connection, REPO, ticket_id, state="review", stuck=1, stuck_reason=LONG, paused_action="review")
        _ticket_state(connection, ticket_id, stuck_since=NOW - 700)
    else:
        add_ticket(connection, REPO, ticket_id, state="waiting-external")
        _ticket_state(connection, ticket_id, external_at=NOW - 3600)
        connection.execute(
            "INSERT INTO linear_states (repo, ticket_id, state_name, state_type, read_at) VALUES (?, ?, ?, ?, ?)",
            (REPO, ticket_id, LONG, "started", NOW - 60),
        )


def _strings(value: object, field: str | None) -> list[tuple[str | None, str]]:
    if isinstance(value, str):
        return [(field, value)]
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in _strings(item, key)]
    if isinstance(value, list):
        return [found for item in value for found in _strings(item, field)]
    return []


def test_inbox_json_stays_under_its_byte_budget_at_120_tickets(tmp_path: Path) -> None:
    whys = {f"{9100 + index}": WHYS[index % len(WHYS)] for index in range(120)}

    def seed(connection: sqlite3.Connection) -> None:
        for index, (ticket_id, why) in enumerate(whys.items()):
            _longest(connection, ticket_id, why, index)

    db, log = substance_db(tmp_path, seed)
    raw = snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json")
    tickets = json.loads(raw)["tickets"]
    packets = {key: tickets[f"{REPO}#{key}"] for key in whys if f"{REPO}#{key}" in tickets}
    assert {key: found["why"] for key, found in packets.items()} == whys
    assert set(whys.values()) == set(WHYS)
    print(f"inbox.json at 120 tickets: {len(raw.encode())} bytes")
    assert len(raw.encode()) < INBOX_BYTE_BUDGET
    for key, found in packets.items():
        for field, text in _strings(found, None):
            if field in SHORT_FIELDS:
                assert len(text) <= 32, (key, field, text)
            elif field == "linear_state":
                assert len(text) <= LINEAR_STATE_CAP, key
            else:
                assert field in FIELD_CAPS, (key, field)
                assert len(text) <= CAPS[FIELD_CAPS[field]], (key, field)


UUID_WAIT_KEY = wait_key("waiting-max", {"why": "question", "comment_id": LINEAR_COMMENT, "detail": None})
BRIEF_AT = NOW - 30


def _uuid_question(connection: sqlite3.Connection) -> None:
    add_ticket(connection, REPO, WAITING, state="waiting-max", paused_action="build")
    _ticket_state(connection, WAITING, paused_question_id=LINEAR_COMMENT, paused_question_text=QUESTIONS)


def _brief_row(connection: sqlite3.Connection, brief_json: str | None = None, *, key: str = UUID_WAIT_KEY,
               status: str = "ready", updated_at: object = BRIEF_AT) -> None:
    connection.execute(
        "INSERT INTO wait_briefs (repo, ticket_id, wait_key, status, input_json, brief_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, '{}', ?, ?, ?)",
        (REPO, WAITING, key, status, json.dumps(BRIEF) if brief_json is None else brief_json, NOW - 60,
         updated_at),
    )


def _briefed(tmp_path: Path, *rows: dict) -> dict:
    def seed(connection: sqlite3.Connection) -> None:
        _uuid_question(connection)
        for row in rows:
            _brief_row(connection, **row)

    return packet(*substance_db(tmp_path, seed))


def test_ready_brief_joins_packet_by_raw_wait_key(tmp_path: Path) -> None:
    found = _briefed(tmp_path / "raw", {})
    assert found["wait_key"] != UUID_WAIT_KEY
    assert found["brief"] == {**BRIEF, "status": "ready", "updated_at": BRIEF_AT}

    assert _briefed(tmp_path / "capped", {"key": found["wait_key"]})["brief"] is None


@pytest.mark.parametrize("status", ["pending", "rejected", "failed", "stale"])
def test_old_wait_key_and_non_ready_rows_are_not_merged(tmp_path: Path, status: str) -> None:
    old_key = wait_key("waiting-max", {"why": "question", "comment_id": "901", "detail": None})
    found = _briefed(tmp_path, {"key": old_key}, {"status": status})
    assert found["brief"] is None


@pytest.mark.parametrize("row", [
    pytest.param({"brief_json": "{not json"}, id="invalid-json"),
    pytest.param({"brief_json": edited(["tldr"], "x" * 201)}, id="oversize-tldr"),
    pytest.param({"brief_json": brief_text(action("retry"), BRIEF["choices"])}, id="wrong-why-action"),
    pytest.param({"brief_json": "null"}, id="json-null"),
    pytest.param({"updated_at": "soon"}, id="string-updated-at"),
])
def test_tampered_stored_brief_is_dropped_to_null(tmp_path: Path, row: dict) -> None:
    assert _briefed(tmp_path, row)["brief"] is None


def test_null_stored_brief_is_dropped_to_null(tmp_path: Path) -> None:
    def seed(connection: sqlite3.Connection) -> None:
        _uuid_question(connection)
        _brief_row(connection)
        connection.execute("UPDATE wait_briefs SET brief_json = NULL")

    assert packet(*substance_db(tmp_path, seed))["brief"] is None


def _refuse_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("the inbox build reached the network")


def test_inbox_builds_without_wait_briefs_table_and_stays_read_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", _refuse_network)
    monkeypatch.setattr(http.client.HTTPConnection, "request", _refuse_network)
    where = state(tmp_path)
    with sqlite3.connect(where.db) as connection:
        _uuid_question(connection)
        connection.execute("DROP TABLE wait_briefs")
    connection.close()

    built = json.loads(snapshot_text(collect_snapshot(where.db, where.log, now=NOW), "inbox.json"))
    served = json.loads(direct(where).read("inbox.json"))

    for inbox in (built, served):
        assert inbox["tickets"][f"{REPO}#{WAITING}"]["brief"] is None
    with sqlite3.connect(where.db) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'wait_briefs'").fetchall() == []
    connection.close()


def test_brief_strings_are_redacted_in_inbox_json(tmp_path: Path) -> None:
    url = "https://evil.example/leak?id=7"
    doc = json.loads(json.dumps(BRIEF))
    doc["tldr"] = f"Rotate {SECRET} first."
    doc["choices"][0]["reply_text"] = f"Mail {EMAIL} today."
    doc["action_context"]["question_id"] = f"see {url}"

    def seed(connection: sqlite3.Connection) -> None:
        _uuid_question(connection)
        _brief_row(connection, json.dumps(doc))

    db, log = substance_db(tmp_path, seed)
    raw = snapshot_text(collect_snapshot(db, log, now=NOW), "inbox.json")
    brief = json.loads(raw)["tickets"][f"{REPO}#{WAITING}"]["brief"]

    for secret in (SECRET, EMAIL, url):
        assert secret not in raw
    assert brief["tldr"] == "Rotate [redacted-token] first."
    assert brief["choices"][0]["reply_text"] == "Mail [redacted-email] today."
    assert brief["action_context"]["question_id"] == "see [redacted-url]"
