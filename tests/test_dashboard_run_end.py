import sqlite3
import urllib.parse
from pathlib import Path

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_run_rail import _drawer_lane, _lane_snapshot
from tests.test_dashboard_run_view import HARNESS, NO_STREAM, RUN, SIGNED_IN, _finished_job, _rerun, _running, _session
from tests.test_dashboard_story import LIVE_ROW, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH

pytestmark = needs_node
END = ["end-read", None]
COMMENT = "Comment on the PR\u2026"
ENDED = _patched(HARNESS, [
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
      steps.push({ended: {last: last.textContent, heading: find(last, n => n.tagName === 'b')?.textContent,
        foot: foot.textContent, buttons: buttons(foot), pinned: !inside(foot), hash: location.hash,
        draft: find(foot, n => n.tagName === 'textarea')?.value}});
    } else if (kind === 'type') {
      const foot = find(ids.storyview, n => n.attrs.id === 'run-composer');
      find(foot, n => n.tagName === 'textarea').value = arg;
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


def test_build_ended_card_and_open_fix(tmp_path: Path) -> None:
    snapshot, build, fix = _fix_snapshot(tmp_path)
    picked = HASH + "&job=" + fix
    out = _ended(tmp_path, snapshot, HASH + "&job=" + build,
                 [END, ["click", {"button": "Open fix 1 \u00b7 live"}], END, ["hashchange", picked], RUN])
    before, clicked = [s["ended"] for s in out["steps"] if "ended" in s]
    assert before["heading"] == "How this run ended" and before["last"].startswith("How this run ended")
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
                 [["click", {"button": COMMENT}], ["type", "please add a test"], ["click", {"button": "Post"}],
                  ["settle", None], END], SIGNED_IN | posted)
    assert _comment_out(out) == [({"repo": "maxharris1/cleffy", "kind": "pull", "number": 40,
                                   "body": "please add a test"}, "x")]
    (ended,) = [s["ended"] for s in out["steps"] if "ended" in s]
    assert ended["buttons"] == ["Open fix 1 \u00b7 live", COMMENT, "Post"]
    assert ended["foot"].endswith("posted https://github.com/maxharris1/cleffy/pull/40#issuecomment-1")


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
    assert [e["buttons"] for e in ended] == [[], []], "no Comment on the PR button before or after a poll"
    assert not [u for u in out["asks"] if u.startswith("/api/ask")]
