import re
import sqlite3
import urllib.parse
from pathlib import Path

from lib.dashboard import RECORDS, collect_snapshot, render_static_assets, tickets_json
from lib.job_state import record_job_event
from tests.dashboard_test_support import SCOPED_PICK, needs_node, run_harness
from tests.test_dashboard import NOW, add_job, add_ticket, make_db
from tests.test_dashboard_run_rail import _drawer_lane, _lane_snapshot
from tests.test_dashboard_run_view import HARNESS, NO_STREAM, RUN, SIGNED_IN, _finished_job, _rerun, _running, _session
from tests.test_dashboard_story import LIVE_ROW, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH

pytestmark = needs_node
END = ["end-read", None]
COMMENT = "Comment on the PR\u2026"
ENDED = _patched(HARNESS, [
    SCOPED_PICK,
    ("if (path === '/api/settings')", "if (path === '/api/act' || path === '/api/head')"),
    ("    const answer = (evalsAnswer || {})[path] ||\n",
     "    const raw = (evalsAnswer || {})[path];\n"
     "    const answer = (Array.isArray(raw) ? (raw.length > 1 ? raw.shift() : raw[0]) : raw) ||\n"),
    ("    if (path !== '/api/session') asks.push(url);\n",
     "    if (path === '/api/comment') steps.push({comment: JSON.parse(opts.body), csrf: opts.headers['X-Factory-CSRF']});\n"
     "    if (path !== '/api/session') asks.push(url);\n"),
    ("    } else if (kind === 'record') {", """
    } else if (kind === 'end-read') {
      const thread = find(ids.storyview, n => n.attrs.id === 'run-thread');
      const foot = find(ids.storyview, n => n.attrs.id === 'run-composer');
      const last = thread.children[thread.children.length - 1];
      const inside = n => n ? n === thread || inside(n.parentNode) : false;
      const buttons = n => n.hidden ? [] : n.children.flatMap(c => c.tagName === 'button' ? [c.textContent] : buttons(c));
      const off = n => n.children.flatMap(c => c.tagName === 'button' && c.disabled ? [c.textContent] : off(c));
      steps.push({ended: {last: last.textContent, heading: find(last, n => n.tagName === 'b')?.textContent,
        failures: last.children.filter(n => n.classList.contains('rv-fail')).map(n => n.textContent),
        foot: foot.textContent, buttons: buttons(foot), off: off(foot), pinned: !inside(foot), hash: location.hash,
        draft: find(foot, n => n.tagName === 'textarea')?.value}});
    } else if (kind === 'type') {
      document.activeElement.value = arg;
      fire(document.activeElement, 'input');
    } else if (kind === 'record') {"""),
])


def _ended(tmp_path: Path, snapshot: dict, where: str, actions: list, api: dict = SIGNED_IN) -> dict:
    return run_harness(tmp_path, ENDED, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                       actions, where, tickets_json(snapshot), api)


def _fix_snapshot(tmp_path: Path) -> tuple[dict, str, str]:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    build = _finished_job(snapshot, True)
    fix = _running(snapshot)
    fix.update(action="fix", round="1/2", recipient="claude")
    fix["telemetry"]["has_stream"] = True
    return snapshot, build, "".join(fix["job_parts"])


ASK_JOB = "b" * 32
ASK_URL = HASH + "&job=" + ASK_JOB


def _ask_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "40", state="waiting-max", paused_action="build")
        connection.execute("UPDATE ticket_state SET paused_question_id = '123'")
        add_job(connection, ASK_JOB, ticket_id="40", state="done", handoff_comment_id="123")
    return collect_snapshot(db, tmp_path / "missing.log", now=NOW)


def test_ask_shows_row_actions_only_until_the_wait_clears(tmp_path: Path) -> None:
    snapshot = _ask_snapshot(tmp_path)
    (ticket,) = snapshot["tickets"]
    limited = dict(ticket, actions=["hand-off", "answer"])
    cleared = dict(ticket, state="building", wait=None, actions=[])
    out = _ended(tmp_path, snapshot, ASK_URL, [
        END, ["poll", {"tickets": [limited]}], END, ["poll", {"tickets": [cleared]}], END,
    ])
    before, changed, after = [s["ended"] for s in out["steps"] if "ended" in s]
    assert before["buttons"] == ["Answer", "Close", "Hand off"]
    assert changed["buttons"] == ["Hand off", "Answer"]
    assert after["buttons"] == [] and after["foot"] == "Answered"


def test_signed_out_ask_has_no_buttons(tmp_path: Path) -> None:
    out = _ended(tmp_path, _ask_snapshot(tmp_path), ASK_URL, [END], _session(signed_in=False))
    ended = out["steps"][-1]["ended"]
    assert ended["buttons"] == [] and "Waiting on you" in ended["foot"]


def test_crashed_run_reason_line_and_retry_only_from_actions(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "40", stuck=1, stuck_reason="job-failed-2")
        add_job(connection, ASK_JOB, ticket_id="40", state="failed")
        record_job_event(connection, ASK_JOB, "run-died", "", NOW - 2)
        record_job_event(connection, ASK_JOB, "timed-out", "private detail", NOW - 1)
        record_job_event(connection, ASK_JOB, "handled", "", NOW)
    snapshot = collect_snapshot(db, tmp_path / "missing.log", now=NOW)
    (job,) = [j for v in snapshot[RECORDS]["maxharris1/cleffy#40"]["visits"] for j in v["jobs"]]
    assert (job["ended"], job["end_reason"]) == ("failed", "timed-out")
    assert "private detail" not in tickets_json(snapshot)
    (ticket,) = snapshot["tickets"]
    ticket.update(actions=["retry"])
    out = _ended(tmp_path, snapshot, ASK_URL, [END, ["poll", {"tickets": [dict(ticket, actions=[])]}], END])
    offered, stopped = [s["ended"] for s in out["steps"] if "ended" in s]
    assert offered["failures"] == stopped["failures"] == ["Timed out"]
    assert "Handed off" not in offered["last"]
    css = render_static_assets(snapshot)["app.css"]
    assert re.search(r"\.rv-fail\{[^}]*box-shadow:inset 0 0 0 1px var\(--bad\)", css)
    assert offered["buttons"] == ["Requeue"]
    assert stopped["buttons"] == [] and "Answered" not in stopped["foot"]


def test_crashed_run_uses_only_the_last_attempt_on_each_job(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    make_db(db)
    earlier = "a" * 32
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "40", stuck=1, stuck_reason="job-failed-2")
        add_job(connection, earlier, ticket_id="40", state="failed", created_at=NOW - 900)
        record_job_event(connection, earlier, "wall-clock", "", NOW - 800)
        record_job_event(connection, earlier, "run-died", "", NOW - 799)
        add_job(connection, ASK_JOB, ticket_id="40", state="failed")
        record_job_event(connection, ASK_JOB, "usage-limit", "", NOW - 60)
        record_job_event(connection, ASK_JOB, "requeued-usage-limit", "", NOW - 50)
        record_job_event(connection, ASK_JOB, "run-died", "", NOW - 1)
    snapshot = collect_snapshot(db, tmp_path / "missing.log", now=NOW)
    out = _ended(tmp_path, snapshot, HASH + "&job=" + earlier, [END, ["hashchange", ASK_URL], END])
    first, last = [s["ended"] for s in out["steps"] if "ended" in s]
    assert first["failures"] == ["Hit its wall-clock budget"]
    assert "Requeue" not in first["buttons"]
    assert last["failures"] == ["The worker process crashed"]
    assert "Requeue" in last["buttons"]


def test_stopped_run_names_the_approver_stop(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    queue = make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, "maxharris1/cleffy", "40")
        add_job(connection, ASK_JOB, ticket_id="40", state="running")
    queue.stop(ASK_JOB, actor="max")
    snapshot = collect_snapshot(db, tmp_path / "missing.log", now=NOW)
    out = _ended(tmp_path, snapshot, ASK_URL, [END])
    assert out["steps"][-1]["ended"]["failures"] == ["Stopped by the approver"]


def test_answer_posts_for_this_handoff_and_stays_answered_across_polls(tmp_path: Path) -> None:
    snapshot = _ask_snapshot(tmp_path)
    api = {**SIGNED_IN, "/api/act": {"status": 200, "body": {}}}
    out = _ended(tmp_path, snapshot, ASK_URL, [
        ["click", {"button": "Answer"}], ["type", "Use the first option."], ["poll", {}],
        ["click", {"button": "Send"}], ["settle", None], END, ["poll", {}], END,
    ], api)
    assert out["asks"].count("/api/act") == 1
    assert [s for s in out["steps"] if "post" in s] == [{
        "post": {"repo": "maxharris1/cleffy", "ticket_id": "40", "action": "answer", "expect_state": "waiting-max",
                 "expect_why": "question", "expect_comment_id": "123", "words": "Use the first option."},
        "method": "POST", "csrf": "x",
    }]
    sent, polled = [s["ended"] for s in out["steps"] if "ended" in s]
    for ended in (sent, polled):
        assert ended["buttons"] == [] and ended["foot"] == "Answered by max"


def test_ask_already_answered_elsewhere_loses_its_buttons(tmp_path: Path) -> None:
    snapshot = _ask_snapshot(tmp_path)
    api = {**SIGNED_IN, "/api/act": {"status": 409, "body": {"error": "already-answered"}}}
    out = _ended(tmp_path, snapshot, ASK_URL, [
        ["click", {"button": "Answer"}], ["type", "Yes"], ["click", {"button": "Send"}], ["settle", None], END,
    ], api)
    ended = out["steps"][-1]["ended"]
    assert ended["foot"] == "Answered" and ended["buttons"] == []


def test_ask_head_action_reads_the_head_and_keeps_the_button_on_refusal(tmp_path: Path) -> None:
    snapshot = _ask_snapshot(tmp_path)
    snapshot["tickets"][0].update(state="awaiting-ok", wait={"why": "awaiting-ok", "comment_id": "123"}, actions=["ok"])
    api = {**SIGNED_IN, "/api/head": {"status": 200, "body": {"head": "c" * 40}},
           "/api/act": {"status": 403, "body": {"error": "not-approver"}}}
    out = _ended(tmp_path, snapshot, ASK_URL, [["click", {"button": "Merge OK", "cls": "re-open"}], ["settle", None], END], api)
    assert [s["post"] for s in out["steps"] if "post" in s] == [
        {"repo": "maxharris1/cleffy", "pr": 40},
        {"repo": "maxharris1/cleffy", "ticket_id": "40", "action": "ok", "head": "c" * 40,
         "expect_state": "awaiting-ok", "expect_why": "awaiting-ok"},
    ]
    ended = out["steps"][-1]["ended"]
    assert ended["buttons"] == ["Merge OK"] and "Only the factory's approver" in ended["foot"]


def test_reopening_a_run_after_the_ticket_left_its_ask_shows_answered(tmp_path: Path) -> None:
    snapshot = _ask_snapshot(tmp_path)
    record = snapshot[RECORDS]["maxharris1/cleffy#40"]
    record["visits"][-1]["current"] = False
    record["visits"].append(dict(record["visits"][-1], state="building", current=True))
    record["state"] = "building"
    snapshot["tickets"][0].update(state="building", wait=None, actions=[])
    out = _ended(tmp_path, snapshot, ASK_URL, [END])
    ended = out["steps"][-1]["ended"]
    assert ended["foot"] == "Answered" and ended["buttons"] == []


def test_another_runs_ask_does_not_replace_open_fix(tmp_path: Path) -> None:
    snapshot, build, _ = _fix_snapshot(tmp_path)
    row = _running(snapshot)
    job = next(j for v in row["flow"]["visits"] for j in v["jobs"] if "".join(j["job_parts"]) == build)
    job["handoff"] = "123"
    ticket = next(t for t in snapshot["tickets"] if t["ticket_id"] == "40")
    ticket.update(wait={"why": "question", "comment_id": "456"}, actions=["answer"])
    own = dict(ticket, wait={"why": "question", "comment_id": "123"})
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build, [
        END, ["click", {"button": COMMENT}], ["poll", {"tickets": [own]}], END,
    ])
    other, mine = [s["ended"] for s in out["steps"] if "ended" in s]
    assert other["buttons"] == ["Open fix 1 · live", COMMENT]
    assert mine["buttons"] == ["Answer"]


def test_build_ended_card_and_open_fix(tmp_path: Path) -> None:
    snapshot, build, fix = _fix_snapshot(tmp_path)
    picked = HASH + "&job=" + fix
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build,
                 [END, ["click", {"button": "Open fix 1 \u00b7 live"}], END, ["hashchange", picked], RUN])
    before, clicked = [s["ended"] for s in out["steps"] if "ended" in s]
    assert before["heading"] == "How this run ended" and before["last"].startswith("How this run ended")
    assert before["failures"] == []
    assert before["foot"].startswith("Next: fix round 1, which Claude is working on now.")
    assert before["pinned"], "the footer sits outside the scrolling thread"
    assert before["buttons"] == ["Open fix 1 \u00b7 live", COMMENT]
    assert clicked["hash"] == picked
    run = out["steps"][-1]["run"]
    assert run["badge"] == "LIVE" and run["sources"][-1][0] == f"/api/jobs/{fix}/stream"


def test_signed_out_footer_shows_next_only(tmp_path: Path) -> None:
    snapshot, build, _ = _fix_snapshot(tmp_path)
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build, [END], _session(signed_in=False))
    (ended,) = [s["ended"] for s in out["steps"] if "ended" in s]
    assert ended["heading"] == "How this run ended"
    assert ended["foot"] == "Next: fix round 1, which Claude is working on now."
    assert ended["buttons"] == []


def _seeded_fix(tmp_path: Path) -> tuple:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    snapshot = _lane_snapshot(run, now)
    where = "#t=" + urllib.parse.quote(f"{lane.REPO}#4", safe="")
    fix = next(r for r in snapshot["running"] if r["action"] == "fix" and r["ticket_id"] == "4")
    assert (fix.get("telemetry") or {}).get("has_stream") is not True, "the seeded fix records no transcript"
    return snapshot, where + "&job=" + jobs[lane.DRAWER_REPLAY], where + "&job=" + "".join(fix["job_parts"])


def test_open_fix_shows_live_on_the_seeded_running_fix_without_a_transcript(tmp_path: Path) -> None:
    snapshot, build, picked = _seeded_fix(tmp_path)
    out = _ended(tmp_path, snapshot, build,
                 [["end", None], END, ["click", {"button": "Open fix 1 · live"}], END, ["hashchange", picked],
                  RUN, ["poll", {}], RUN])
    clicked = [s["ended"] for s in out["steps"] if "ended" in s][-1]
    assert clicked["hash"] == picked
    seeded, polled = [s["run"] for s in out["steps"] if "run" in s]
    assert seeded["notice"] == NO_STREAM and seeded["badge"] == "LIVE"
    assert polled["badge"] == "LIVE"


def test_a_signed_out_viewer_still_sees_the_seeded_running_fix_as_live(tmp_path: Path) -> None:
    snapshot, _, picked = _seeded_fix(tmp_path)
    out = _ended(tmp_path, snapshot, picked, [RUN], _session(signed_in=False))
    (run,) = [s["run"] for s in out["steps"] if "run" in s]
    assert run["badge"] == "LIVE" and run["sources"] == []


def _comment_out(out: dict) -> list:
    return [(s["comment"], s["csrf"]) for s in out["steps"] if "comment" in s]


def test_comment_on_the_pr_posts_through_api_comment(tmp_path: Path) -> None:
    snapshot, build, _ = _fix_snapshot(tmp_path)
    posted = {"/api/comment": {"status": 200, "body": {"url": "https://github.com/maxharris1/cleffy/pull/40#issuecomment-1"}}}
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build,
                 [["click", {"button": COMMENT}], ["type", "please add a test"], ["click", {"button": "Post", "within": {"id": "run-composer"}}],
                  ["settle", None], END], SIGNED_IN | posted)
    assert _comment_out(out) == [({"repo": "maxharris1/cleffy", "kind": "pull", "number": 40,
                                   "body": "please add a test"}, "x")]
    (ended,) = [s["ended"] for s in out["steps"] if "ended" in s]
    assert ended["buttons"] == ["Open fix 1 \u00b7 live", COMMENT, "Post"]
    assert ended["foot"].endswith("posted https://github.com/maxharris1/cleffy/pull/40#issuecomment-1")


GITHUB_401 = {"status": 502, "body": {"error": "github", "github_status": 401}}


def test_a_pr_comment_github_refuses_twice_offers_a_sign_in_and_keeps_the_words(tmp_path: Path) -> None:
    snapshot, build, _ = _fix_snapshot(tmp_path)
    granted = {"/api/signin": {"status": 200, "body": {"user_code": "AB-12", "interval": 1}},
               "/api/signin/poll": {"status": 200, "body": {"state": "signed-in", "login": "max", "csrf": "y"}}}
    write = [["click", {"button": COMMENT}], ["type", "please add a test"],
             ["click", {"button": "Post", "within": {"id": "run-composer"}}], ["settle", None]]
    where = HASH + "&job=" + build
    out = _ended(tmp_path, snapshot, where, write, SIGNED_IN | {"/api/comment": GITHUB_401})
    page = out["html"]["storyview"]
    assert "Sign in with GitHub" in page and "Your GitHub sign-in has ended." in page
    out = _ended(tmp_path, snapshot, where, [
        *write, ["click", {"button": "Sign in with GitHub"}], ["settle", None], ["poll", {}], ["settle", None], END,
    ], SIGNED_IN | granted | {"/api/comment": GITHUB_401})
    (ended,) = [s["ended"] for s in out["steps"] if "ended" in s]
    assert ended["draft"] == "please add a test" and "Post" in ended["buttons"]


GRANTED = {"/api/signin": {"status": 200, "body": {"user_code": "AB-12", "interval": 1}},
           "/api/signin/poll": {"status": 200, "body": {"state": "signed-in", "login": "max", "csrf": "y"}}}
SIGN_IN = ["click", {"button": "Sign in with GitHub"}]
AGAIN = "GitHub needs a new sign-in before you can answer from here."


def _head_reads(out: dict) -> int:
    return out["asks"].count("/api/head")


def _merge_ask(tmp_path: Path) -> dict:
    tmp_path.mkdir(exist_ok=True)
    snapshot = _ask_snapshot(tmp_path)
    snapshot["tickets"][0].update(state="awaiting-ok", wait={"why": "awaiting-ok", "comment_id": "123"}, actions=["ok", "close"])
    return snapshot


def test_a_head_read_github_refuses_twice_offers_a_sign_in_and_keeps_the_run_readable(tmp_path: Path) -> None:
    out = _ended(tmp_path, _merge_ask(tmp_path), ASK_URL, [["settle", None], END, ["poll", {}], ["settle", None], END],
                 SIGNED_IN | {"/api/head": GITHUB_401})
    for ended in [s["ended"] for s in out["steps"] if "ended" in s]:
        assert AGAIN in ended["foot"]
        assert ended["buttons"] == ["Merge OK", "Close", "Sign in with GitHub"] and ended["off"] == ["Merge OK", "Close"]
    page = out["html"]["storyview"]
    assert "Sign in to read this run." not in page and "How this run ended" in page
    assert "then send" not in page and "Nothing was posted" not in page
    assert _head_reads(out) == 1, "a refused read is not repeated"


def test_the_head_is_read_again_after_the_new_sign_in(tmp_path: Path) -> None:
    out = _ended(tmp_path, _merge_ask(tmp_path), ASK_URL, [
        ["settle", None], SIGN_IN, ["settle", None], END, ["poll", {}], ["settle", None], END,
    ], SIGNED_IN | GRANTED | {"/api/head": [GITHUB_401, {"status": 200, "body": {"head": "a" * 40}}]})
    waiting, back = [s["ended"] for s in out["steps"] if "ended" in s]
    assert "AB-12" in waiting["foot"] and waiting["heading"] == "How this run ended", "the run stays readable meanwhile"
    assert "Your answer is for commit aaaaaaa." in back["foot"] and AGAIN not in back["foot"]
    assert back["buttons"] == ["Merge OK", "Close"] and back["off"] == []
    assert _head_reads(out) == 2


def test_a_head_read_that_finds_no_session_shows_the_page_as_signed_out(tmp_path: Path) -> None:
    for status, body in ((401, {"error": "no-session"}), (403, {"error": "csrf"})):
        out = _ended(tmp_path, _merge_ask(tmp_path / str(status)), ASK_URL, [["settle", None]],
                     SIGNED_IN | {"/api/head": {"status": status, "body": body}})
        page = out["html"]["storyview"]
        assert "Sign in to read this run." in page and "Your GitHub sign-in has ended." in page
        assert "then send" not in page and "Nothing was posted" not in page
        assert _head_reads(out) == 1


def test_no_pr_no_comment_no_ask(tmp_path: Path) -> None:
    snapshot, build, _ = _fix_snapshot(tmp_path)
    for row in snapshot["running"] + snapshot["tickets"] + snapshot["relay"]["threads"]:
        if row.get("ticket_id") == "40":
            row["pr"] = None
    ticket = next(t for t in snapshot["tickets"] if t["ticket_id"] == "40")
    ticket.update(wait={"why": "question", "comment_id": "7c1e4a52-2f0b-4c8e-9d3a-0b6f1e2d3c4a",
                        "detail": "Which approver signs off?"}, actions=["answer"])
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build, [END, ["poll", {}], END])
    for ended in [s["ended"] for s in out["steps"] if "ended" in s]:
        assert ended["heading"] == "How this run ended"
        assert not [b for b in ended["buttons"] if "Comment on the PR" in b]
    assert not [u for u in out["asks"] if u.startswith("/api/ask")]


def test_a_poll_keeps_an_unsent_comment_when_the_later_job_changes(tmp_path: Path) -> None:
    snapshot, build, _ = _fix_snapshot(tmp_path)
    later = "c" * 16 + "d" * 16
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build,
                 [["click", {"button": COMMENT}], ["type", "please add a test"], ["poll", {}], END,
                  ["poll", _rerun(snapshot, ["c" * 16, "d" * 16])], END], SIGNED_IN)
    kept, moved = [s["ended"] for s in out["steps"] if "ended" in s]
    assert kept["buttons"] == ["Open fix 1 \u00b7 live", COMMENT, "Post"] and kept["draft"] == "please add a test"
    assert moved["buttons"] == ["Open fix 1 \u00b7 live", COMMENT, "Post"], "the form stays open"
    assert moved["draft"] == "please add a test"
    assert moved["foot"].startswith("Next: fix round 1"), "the Next line still comes first"
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build,
                 [["poll", _rerun(snapshot, ["c" * 16, "d" * 16])], ["click", {"button": "Open fix 1 \u00b7 live"}], END])
    (clicked,) = [s["ended"] for s in out["steps"] if "ended" in s]
    assert clicked["hash"] == HASH + "&job=" + later, "the rebuilt Open button follows the later job"


def test_sign_in_lane_crash_keeps_its_reason_when_retry_is_removed(tmp_path: Path) -> None:
    lane, run, now, _ = _drawer_lane(tmp_path)
    snapshot = _lane_snapshot(run, now)
    key = f"{lane.REPO}#{lane.NO_PR_TICKET}"
    (job,) = [j for visit in snapshot[RECORDS][key]["visits"] for j in visit["jobs"]]
    assert (job["ended"], job["end_reason"]) == ("failed", "run-died")
    ticket = next(t for t in snapshot["tickets"] if t["record"] == key)
    assert "retry" in ticket["actions"]
    limited = dict(ticket, actions=[action for action in ticket["actions"] if action != "retry"])
    where = "#t=" + urllib.parse.quote(key, safe="") + "&job=" + "".join(job["job_parts"])
    out = _ended(tmp_path, snapshot, where, [END, ["poll", {"tickets": [limited]}], END])
    before, after = [s["ended"] for s in out["steps"] if "ended" in s]
    assert before["failures"] == after["failures"] == ["The worker process crashed"]
    assert before["buttons"] == ["Requeue", "Close", "Hand off"]
    assert after["buttons"] == ["Close", "Hand off"]


def test_the_sign_in_lane_seeds_an_ended_run_on_a_ticket_without_a_pr(tmp_path: Path) -> None:
    lane, run, now, _ = _drawer_lane(tmp_path)
    snapshot = _lane_snapshot(run, now)
    (ticket,) = [t for t in snapshot["tickets"] if t["ticket_id"] == lane.NO_PR_TICKET]
    assert (ticket["pr"], ticket["source"]) == (None, f"#{lane.NO_PR_TICKET}")
    with sqlite3.connect(run / "orch.db") as connection:
        (build,) = connection.execute(
            "SELECT id FROM jobs WHERE ticket_id = ? AND action = 'build' AND state = 'failed'", (lane.NO_PR_TICKET,),
        ).fetchone()
    where = "#t=" + urllib.parse.quote(f"{lane.REPO}#{lane.NO_PR_TICKET}", safe="") + "&job=" + build
    out = _ended(tmp_path, snapshot, where, [END, ["poll", {}], END])
    ended = [s["ended"] for s in out["steps"] if "ended" in s]
    assert len(ended) == 2 and all(e["heading"] == "How this run ended" for e in ended)
    assert [e["buttons"] for e in ended] == [["Requeue", "Close", "Hand off"]] * 2
    assert not [u for u in out["asks"] if u.startswith("/api/ask")]


def test_band_and_run_end_share_pending_and_posted_state_for_same_wait(tmp_path: Path) -> None:
    snapshot = _ask_snapshot(tmp_path)
    api = {**SIGNED_IN, "/api/act": {"status": 200, "body": {}}}
    band_first = _ended(tmp_path / "band", snapshot, ASK_URL, [
        ["click", {"cls": "tb-wait"}],
        ["click", {"attr": {"data-band-act": "close"}}],
        ["settle", None],
        ["click", {"button": "Close", "cls": "re-open"}],
        ["settle", None],
        END,
    ], api)
    assert band_first["asks"].count("/api/act") == 1

    end_first = _ended(tmp_path / "end", snapshot, ASK_URL, [
        ["click", {"button": "Close", "cls": "re-open"}],
        ["settle", None],
        ["click", {"cls": "tb-wait"}],
        ["click", {"attr": {"data-band-act": "close"}}],
        ["settle", None],
        END,
    ], api)
    assert end_first["asks"].count("/api/act") == 1
