"""inbox.json, one packet per ticket waiting on Max.

The file is written in the same all-or-nothing set as status.json and
tickets.json, built the same way in direct mode, and kept out of status.json
and the pages. Each packet's wait_key is the Inbox page's inWaitKey.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib import feeder, telemetry
from lib.dispatch import ci_board
from lib.dispatch.types import CIResult, RunJob, TrackedTicket
from lib.feeder_gates import GateLines, Progress, Ref, RefStatus, blocker_waits
from lib.github_actions import _check_row
from lib.dashboard import (
    CAPS,
    INBOX,
    LIST_CAPS,
    SNAPSHOT_FILES,
    collect_snapshot,
    snapshot_text,
    wait_key,
    write_snapshot_pages,
)
from tests.test_dashboard import NOW, _fail_replacing, add_job, add_ticket, seeded
from tests.test_ci_board import check
from tests.test_dashboard_ci import add_ci
from tests.test_dashboard_direct import direct, state
from tests.test_dashboard_qa import _lane, _run
from tests.test_dispatcher import factory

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
    assert {key: {name: value for name, value in packet.items() if name != "history"}
            for key, packet in inbox["tickets"].items()} == {
        "aut0-code/aut0#AUT-7": {
            "wait_key": "stuck|stuck||job-timeout",
            "repo": "aut0-code/aut0",
            "ticket_id": "AUT-7",
            "tracker": "linear",
            "why": "stuck",
        },
        "maxharris1/tracy-harris-coaching#5": {
            "wait_key": "waiting-max|question||",
            "repo": "maxharris1/tracy-harris-coaching",
            "ticket_id": "5",
            "source": None,
            "pr": "5",
            "tracker": "github",
            "why": "question",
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
