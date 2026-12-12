from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import _Chrome, _open, needs_chrome, needs_node, run_harness
from tests.test_dashboard_run_view import HARNESS, SIGNED_IN, _finished_job, _frames, _job_snapshot, _running
from tests.test_dashboard_story import RUNNING, STORY_IDS, _patched, _query
from tests.test_dashboard_ticket_view import HASH
from tests.test_qa_dashboard_lane import _drawer_button, _load_lane, boot, ready_url

pytestmark = needs_node
PLAN = ["plan", None]
READ = {"text": "Read the drawer", "status": "done"}
RENDER = {"text": "Render tool cards", "status": "in_progress"}
WRITE = {"text": "Write the tests", "status": "pending"}
STEPS = [READ, RENDER, WRITE]

RAIL = _patched(HARNESS, [
    ("  scrollIntoView() {}", "  scrollIntoView() { steps.push({scroll: [this.className, this.attrs['data-seq']]}); }"),
    ("    } else if (kind === 'record') {", """
    } else if (kind === 'plan') {
      const rail = pick({id: 'run-rail'});
      const all = (node, test) => node.children.flatMap(c => (test(c) ? [c] : []).concat(all(c, test)));
      const tags = tag => all(rail, n => n.tagName === tag).map(n => n.textContent);
      const bar = find(rail, n => n.classList.contains('rr-bar'));
      steps.push({plan: {text: rail.textContent, buttons: tags('button'), dropped: tags('del'),
        segments: bar ? bar.children.map(n => n.className) : [],
        squares: all(rail, n => n.closest('li') && n.classList.contains('rv-mark')).map(n => n.className)}});
    } else if (kind === 'record') {"""),
])


def _plan(seq: int, steps: list[dict]) -> dict:
    return {"kind": "plan", "seq": seq, "ts": 100 + seq, "plan": steps}


def _rail(tmp_path: Path, snapshot: dict, actions: list, where: str = _query(RUNNING)) -> list:
    out = run_harness(tmp_path, RAIL, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, where, tickets_json(snapshot), SIGNED_IN)
    return [s.get("plan") or s["scroll"] for s in out["steps"] if "plan" in s or "scroll" in s]


@pytest.mark.parametrize("stream", [False, True])
def test_no_plan_published_with_or_without_a_stream(tmp_path: Path, stream: bool) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["telemetry"].update(plan=None, has_stream=stream)
    (empty,) = _rail(tmp_path, snapshot, [PLAN])
    assert "No plan published" in empty["text"] and not empty["segments"]


def test_a_completed_plan_stays_complete_on_replay(tmp_path: Path) -> None:
    (ended,) = _rail(tmp_path, _job_snapshot(tmp_path), [*_frames(_plan(1, [READ])), ["end", None], PLAN])
    assert "1 of 1 done" in ended["text"] and "plan dropped" not in ended["text"]
    assert not ended["dropped"]


def test_plan_stream_replaces_the_seed_and_advances_segments_and_squares(tmp_path: Path) -> None:
    complete = [dict(p, status="done") for p in STEPS]
    seed, live, done, cleared = _rail(tmp_path, _job_snapshot(tmp_path), [
        PLAN, *_frames(_plan(1, STEPS)), PLAN, *_frames(_plan(2, complete), _plan(1, STEPS)), ["poll", {}], PLAN,
        *_frames(_plan(3, [])), PLAN])
    assert "2 of 6 done" in seed["text"]
    assert "1 of 3 done" in live["text"] and all(p["text"] in live["text"] for p in STEPS)
    assert live["segments"] == live["squares"] == ["rv-mark rv-mark-" + p["status"] for p in STEPS]
    assert live["buttons"] == [RENDER["text"]]
    assert "3 of 3 done" in done["text"]
    assert done["segments"] == done["squares"] == ["rv-mark rv-mark-done"] * 3
    assert "No plan published" in cleared["text"] and not cleared["segments"]


@pytest.mark.parametrize("end", [["end", None], ["error", 2]])
def test_only_unfinished_steps_are_struck_when_the_run_ends(tmp_path: Path, end: list) -> None:
    live, ended = _rail(tmp_path, _job_snapshot(tmp_path), [*_frames(_plan(1, STEPS)), PLAN, end, PLAN])
    assert not live["dropped"] and "plan dropped" not in live["text"]
    assert ended["dropped"] == [RENDER["text"], WRITE["text"]]
    assert "plan dropped" in ended["text"] and "1 of 3 done" in ended["text"]


@pytest.mark.parametrize("stream", [False, True])
def test_finished_job_uses_its_own_final_plan(tmp_path: Path, stream: bool) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, stream)
    snapshot["telemetry"]["recent"] = [{"job": "deadbeef", "plan": [READ]}, {"job": job[:8], "plan": STEPS}]
    (ended,) = _rail(tmp_path, snapshot, [PLAN], HASH + "&job=" + job)
    assert "plan dropped" in ended["text"] and ended["dropped"] == [RENDER["text"], WRITE["text"]]


def test_clicking_a_plan_step_scrolls_to_its_latest_chapter(tmp_path: Path) -> None:
    write = [READ, dict(RENDER, status="done"), dict(WRITE, status="in_progress")]
    scrolls = _rail(tmp_path, _job_snapshot(tmp_path), [
        *_frames(_plan(1, STEPS), _plan(2, write), _plan(3, STEPS)),
        ["click", {"button": WRITE["text"]}], ["click", {"button": RENDER["text"]}]])
    assert scrolls == [["rv-chapter", "2"], ["rv-chapter", "3"]]


def _check_chapter_jump(chrome: _Chrome) -> None:
    bounds = """['#run-thread', 'li.rv-chapter'].map(selector => {
        const {top, bottom} = document.querySelector(selector).getBoundingClientRect();
        return [top, bottom];
    })"""
    (top, _), (_, end) = chrome.run(bounds)
    assert end <= top
    chrome.run("document.querySelector('#run-rail button.rr-step').click()")
    (top, bottom), (start, end) = chrome.run(bounds)
    assert top <= start < end <= bottom


@needs_chrome
def test_plan_click_brings_the_whole_chapter_inside_the_thread(tmp_path: Path) -> None:
    lane = _load_lane()
    chrome = _Chrome(tmp_path / "profile")
    process = boot(tmp_path, 0)
    try:
        origin = ready_url(process).rstrip("/")
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=1440, height=900,
                    deviceScaleFactor=1, mobile=False)
        _open(chrome, origin + "/session-drawer/", "document.querySelector('#drawer-jobs')")
        job = chrome.run(r"document.querySelector('#drawer-jobs').textContent.match(/live: (\w+)/)[1]")
        live = f"""document.querySelector('button[data-drawer-job="{job}"]')"""
        _open(chrome, origin + "/", live)
        ticket = chrome.run(f"{live}.closest('.tile-wrap').querySelector('a.tile').href")
        _open(chrome, f"{ticket}&job={job}", "document.querySelector('.rv-auth button')")
        chrome.run("document.querySelector('.rv-auth button').click()")
        chrome.wait_for("document.querySelector('#run-rail button.rr-step')?.textContent === 'Render tool cards'",
                        "linked plan step")
        last = _drawer_button(origin, lane, "burst").split("-")[-1]
        chrome.wait_for(f"document.querySelector('.rv-rows li:last-child').textContent === 'frame {last}'",
                        "last burst frame")
        _check_chapter_jump(chrome)

        _drawer_button(origin, lane, "end")
        chrome.wait_for("document.querySelector('#run-head').textContent === 'REPLAY'", "replay")
        chrome.run("const thread = document.querySelector('#run-thread'); thread.scrollTop = thread.scrollHeight")
        _check_chapter_jump(chrome)
    finally:
        chrome.close()
        process.kill()
        process.wait(timeout=10)
