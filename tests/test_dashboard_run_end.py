import urllib.parse
from pathlib import Path

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_run_rail import _drawer_lane, _lane_snapshot
from tests.test_dashboard_run_view import HARNESS, NO_STREAM, RUN, SIGNED_IN, _finished_job, _running, _session
from tests.test_dashboard_story import LIVE_ROW, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH

pytestmark = needs_node
END = ["end-read", None]
ENDED = _patched(HARNESS, [("    } else if (kind === 'record') {", """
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
