import sqlite3
import urllib.parse
from pathlib import Path

from lib.dashboard import RECORDS, collect_snapshot, render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard import NOW, add_job, add_ticket, make_db
from tests.test_dashboard_run_rail import _drawer_lane, _lane_snapshot
from tests.test_dashboard_run_view import HARNESS, NO_STREAM, RUN, SIGNED_IN, _finished_job, _running, _session
from tests.test_dashboard_story import LIVE_ROW, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH

pytestmark = needs_node
END = ["end-read", None]
ENDED = _patched(HARNESS, [
    ("if (path === '/api/settings')", "if (path === '/api/act' || path === '/api/head')"),
    ("    } else if (kind === 'record') {", """
    } else if (kind === 'type') {
      document.activeElement.value = arg;
      fire(document.activeElement, 'input');
    } else if (kind === 'end-read') {
      const thread = find(ids.storyview, n => n.attrs.id === 'run-thread');
      const foot = find(ids.storyview, n => n.attrs.id === 'run-composer');
      const last = thread.children[thread.children.length - 1];
      const inside = n => n ? n === thread || inside(n.parentNode) : false;
      const buttons = n => n.children.flatMap(c => c.tagName === 'button' ? [c.textContent] : buttons(c));
      steps.push({ended: {last: last.textContent, heading: find(last, n => n.tagName === 'b')?.textContent,
        foot: foot.textContent, buttons: buttons(foot), pinned: !inside(foot), hash: location.hash}});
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


def test_stuck_wait_offers_only_the_actions_on_the_newest_run(tmp_path: Path) -> None:
    snapshot = _ask_snapshot(tmp_path)
    (ticket,) = snapshot["tickets"]
    ticket.update(wait={"why": "stuck", "comment_id": None}, actions=["retry"])
    out = _ended(tmp_path, snapshot, ASK_URL, [END, ["poll", {"tickets": [dict(ticket, actions=[])]}], END])
    offered, stopped = [s["ended"] for s in out["steps"] if "ended" in s]
    assert offered["buttons"] == ["Requeue"]
    assert stopped["buttons"] == [] and "Answered" not in stopped["foot"]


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
    out = _ended(tmp_path, snapshot, ASK_URL, [["click", {"button": "Merge OK"}], ["settle", None], END], api)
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
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build, [END, ["poll", {"tickets": [own]}], END])
    other, mine = [s["ended"] for s in out["steps"] if "ended" in s]
    assert other["buttons"] == ["Open fix 1 · live"]
    assert mine["buttons"] == ["Answer"]


def test_build_ended_card_and_open_fix(tmp_path: Path) -> None:
    snapshot, build, fix = _fix_snapshot(tmp_path)
    picked = HASH + "&job=" + fix
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build,
                 [END, ["click", {"button": "Open fix 1 \u00b7 live"}], END, ["hashchange", picked], RUN])
    before, clicked = [s["ended"] for s in out["steps"] if "ended" in s]
    assert before["heading"] == "How this run ended" and before["last"].startswith("How this run ended")
    assert before["foot"].startswith("Next: fix round 1, which Claude is working on now.")
    assert before["pinned"], "the footer sits outside the scrolling thread"
    assert before["buttons"] == ["Open fix 1 \u00b7 live"]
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
