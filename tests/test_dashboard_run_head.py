import copy
import re
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import _Chrome, _open, needs_chrome, needs_node, run_harness
from tests.test_dashboard_run_rail import CARDS, HEAD, RAIL, STEPS, _heads, _plan, _rail
from tests.test_dashboard_run_view import SIGNED_IN, _finished_job, _frames, _job_snapshot, _running
from tests.test_dashboard_story import REVISE, STORY_IDS
from tests.test_dashboard_ticket_view import HASH
from tests.test_qa_dashboard_lane import _drawer_button, _load_lane, boot, ready_url


@needs_chrome
def test_dashboard_ticket_run_heading_at_1440(tmp_path: Path) -> None:
    lane = _load_lane()
    chrome = _Chrome(tmp_path / "profile")
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=1440, height=900,
                    deviceScaleFactor=1, mobile=False)
        _open(chrome, origin + "/session-drawer/", "document.querySelector('#drawer-jobs')")
        jobs = dict(re.findall(r"(\w+): (\w+)", chrome.run("document.querySelector('#drawer-jobs').innerText")))
        live = f"""document.querySelector('a.tile[href$="&job={jobs["live"]}"]')"""
        _open(chrome, origin + "/", live)
        chrome.run(f"{live}.click()")
        chrome.wait_for("!!document.querySelector('.rv-auth button')", "sign in")
        chrome.run("document.querySelector('.rv-auth button').click()")
        title = "document.querySelector('#run-head h1')"
        chrome.wait_for(f"{title}?.innerText === 'Render tool cards'", "current step")
        chrome.run("document.fonts.ready.then(() => true)")
        headings = """[...document.querySelectorAll('#run-head :is(h1,h2,h3,[role=heading])')]
            .map(h => [h.innerText, getComputedStyle(h).fontSize, getComputedStyle(h).fontWeight])"""
        assert chrome.run(headings) == [["Render tool cards", "22px", "500"]]
        assert chrome.run("parseFloat(getComputedStyle(document.querySelector('.rv-say')).fontSize)") < 22
        height = "document.querySelector('#run-head').offsetHeight"
        live_height = chrome.run(height)
        chrome.run("document.querySelector('.rv-toggle').click()")
        chrome.wait_for("document.querySelector('.rv-result')?.innerText === 'pause queued'", "pause queued")
        assert "delivered" in _drawer_button(origin, lane, "deliver")
        chrome.wait_for("document.querySelector('#run-head .sd-badge')?.innerText === 'PAUSED'", "paused badge")
        assert re.fullmatch(r"Paused \d+s ago · budget frozen", chrome.run(f"{title}.innerText"))
        assert chrome.run(height) == live_height

        build = f"""document.querySelector('a.tb-pick[href$="&job={jobs["replay"]}"]')"""
        _open(chrome, origin + "/ticket.html#t=maxharris1%2Ffactory%234", build)
        chrome.run(f"{build}.click()")
        chrome.wait_for("!!document.querySelector('.re-card')", "finished build")
        assert chrome.run(headings) == [["Built and handed to review", "22px", "500"]]
        assert re.search(r"ran 1m 00s\s+ended \d+:\d\d [AP]M", chrome.run("document.querySelector('#run-head').innerText"))
        assert "No plan published" not in chrome.run("document.querySelector('#run-rail').innerText")
        assert chrome.run("""(() => {
            const head = document.querySelector('#run-head'), height = head.offsetHeight;
            const h = head.querySelector('h1');
            h.textContent = 'long activity '.repeat(100);
            return head.offsetHeight === height && h.scrollHeight > h.clientHeight &&
                h.clientHeight <= Math.ceil(2 * parseFloat(getComputedStyle(h).lineHeight));
        })()""")
    finally:
        chrome.close()
        process.kill()
        process.wait(timeout=10)


@needs_node
def test_pause_overrides_the_current_step_until_resume(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    paused = copy.deepcopy(snapshot)
    _running(paused)["telemetry"]["attention"] = {"paused": True, "quiet_seconds": 3}
    pause = {"kind": "steer", "seq": 2, "ts": snapshot["generated_at_epoch"] - 129,
             "actor": "sam", "op": "pause", "status": "delivered"}
    live, frozen, resumed = _heads(tmp_path, snapshot, [
        *_frames(_plan(1, STEPS)), HEAD, *_frames(pause), ["poll", paused], HEAD, ["poll", snapshot], HEAD])
    assert "Render tool cards" in live["text"] and live == resumed
    assert frozen["badge"] == ["PAUSED"] and "Render tool cards" not in frozen["text"]
    assert "Paused 2m 10s ago · budget frozen" in frozen["text"]


@needs_node
def test_action_without_activity_and_pause_without_stream(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    row = _running(snapshot)
    row.update(action="build", telemetry={"has_stream": False})
    paused = copy.deepcopy(snapshot)
    _running(paused)["telemetry"].update(attention={"paused": True}, last_activity_age_seconds=7)
    live, frozen = _heads(tmp_path, snapshot, [HEAD, ["poll", paused], HEAD])
    assert "Building" in live["text"]
    assert frozen["badge"] == ["PAUSED"] and "Paused 7s ago · budget frozen" in frozen["text"]


@needs_node
@pytest.mark.parametrize(("state", "reason", "expected"), [
    ("failed", "timed-out", "Timed out after 1m 00s"),
    ("failed", "run-died", "Crashed"),
    ("cancelled", "stopped-by-approver", "Stopped by sam"),
])
def test_failed_run_uses_its_own_reason_without_a_plan(tmp_path: Path, state: str, reason: str, expected: str) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, True)
    row = next(j for v in _running(snapshot)["flow"]["visits"] for j in v["jobs"] if j["finished"])
    row.update(ended=state, end_reason=reason, elapsed_seconds=60)
    where = HASH + "&job=" + job
    stop = {"kind": "steer", "seq": 1, "ts": 101, "actor": "sam", "op": "stop", "status": "applied"}
    actions = [*_frames(stop), ["end", None]] if state == "cancelled" else []
    (head,) = _heads(tmp_path, snapshot, [*actions, HEAD], where)
    assert expected in head["text"] and "ran 1m 00s" in head["text"]
    assert re.search(r"ended \d+:\d\d [AP]M", head["text"])
    (cards,) = _rail(tmp_path, snapshot, [CARDS], where)
    assert "rr-plan" not in cards["shown"]
    assert ["exit", reason] in cards["run"]["rows"]


@needs_node
@pytest.mark.parametrize(("verdict", "title"), [
    ("APPROVE", "Approved"), ("REVISE", "Changes requested, 2 blocking findings"),
])
def test_selected_review_uses_its_verdict_once(tmp_path: Path, verdict: str, title: str) -> None:
    snapshot = _job_snapshot(tmp_path)
    _finished_job(snapshot, False)
    review = next(j for v in _running(snapshot)["flow"]["visits"] for j in v["jobs"] if j["action"] == "review")
    review["verdict"] = "9002"
    where = HASH + "&job=" + "".join(review["job_parts"])
    answer = dict(REVISE, parsed=dict(REVISE["parsed"], verdict=verdict))
    api = SIGNED_IN | {"/api/ask": {"status": 200, "body": answer}}
    out = run_harness(tmp_path, RAIL, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      [["settle", None], ["poll", {}], HEAD], where, tickets_json(snapshot), api)
    assert title in out["steps"][-1]["head"]["text"]
    assert out["asks"] == ["/api/ask?repo=maxharris1%2Fcleffy&id=9002"]
