import copy
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path

import pytest

from lib import dashboard_telemetry
from lib.dashboard import collect_snapshot, render_static_assets, tickets_json
from tests.dashboard_test_support import _Chrome, _open, needs_chrome, needs_node, run_harness
from tests.test_dashboard_run_view import HARNESS, SIGNED_IN, _finished_job, _frames, _job_snapshot, _running
from tests.test_dashboard_story import RUNNING, STORY_IDS, _patched, _query
from tests.test_dashboard_ticket_view import HASH
from tests.test_qa_dashboard_lane import _drawer_button, _load_lane, boot, ready_url

pytestmark = needs_node
PLAN = ["plan", None]
HEAD = ["head", None]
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
    } else if (kind === 'head') {
      const head = pick({id: 'run-head'});
      const all = (node, test) => node.children.flatMap(c => (test(c) ? [c] : []).concat(all(c, test)));
      const cls = c => all(head, n => n.classList.contains(c));
      steps.push({head: {text: head.textContent, badge: cls('sd-badge').map(n => n.textContent),
        harness: cls('bot').map(n => n.className), chips: cls('rr-chip').map(n => n.textContent),
        warn: cls('rr-warn').map(n => n.className.replace(' rr-warn', ''))}});
    } else if (kind === 'record') {"""),
])


def _plan(seq: int, steps: list[dict]) -> dict:
    return {"kind": "plan", "seq": seq, "ts": 100 + seq, "plan": steps}


def _probe(tmp_path: Path, snapshot: dict, actions: list, where: str) -> list:
    return run_harness(tmp_path, RAIL, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                       actions, where, tickets_json(snapshot), SIGNED_IN)["steps"]


def _rail(tmp_path: Path, snapshot: dict, actions: list, where: str = _query(RUNNING)) -> list:
    steps = _probe(tmp_path, snapshot, actions, where)
    return [s.get("plan") or s["scroll"] for s in steps if "plan" in s or "scroll" in s]


def _heads(tmp_path: Path, snapshot: dict, actions: list, where: str = _query(RUNNING)) -> list:
    return [s["head"] for s in _probe(tmp_path, snapshot, actions, where) if "head" in s]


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


def test_a_live_header_shows_the_harness_chip_live_badge_and_elapsed_of_budget(tmp_path: Path) -> None:
    (head,) = _heads(tmp_path, _job_snapshot(tmp_path), [HEAD])
    assert head["harness"] == ["bot codex"] and head["badge"] == ["LIVE"]
    for text in ("review · round 2 of 3", "box", "Port the tile grid to classes", "33m 20s of 1h 30m",
                 "last event 5s ago"):
        assert text in head["text"]
    assert head["chips"] == [] and head["warn"] == []


def test_the_header_names_the_plans_current_step_as_the_stream_moves_it(tmp_path: Path) -> None:
    write = [READ, dict(RENDER, status="done"), dict(WRITE, status="in_progress")]
    render, tests = _heads(tmp_path, _job_snapshot(tmp_path),
                           [*_frames(_plan(1, STEPS)), HEAD, *_frames(_plan(2, write)), HEAD])
    assert RENDER["text"] in render["text"] and WRITE["text"] not in render["text"]
    assert WRITE["text"] in tests["text"] and RENDER["text"] not in tests["text"]


def test_an_ended_stream_reads_ran_and_drops_last_event(tmp_path: Path) -> None:
    live, ended = _heads(tmp_path, _job_snapshot(tmp_path), [HEAD, ["end", None], HEAD])
    assert "last event" in live["text"] and "ran" not in live["text"]
    assert ended["badge"] == ["REPLAY"] and "ran 33m 20s of 1h 30m" in ended["text"]
    assert "last event" not in ended["text"]


@pytest.mark.parametrize("stream", [False, True])
def test_a_finished_job_reads_ran_and_its_duration_with_no_last_event(tmp_path: Path, stream: bool) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, stream)
    snapshot["telemetry"]["recent"] = [{"job": job[:8], "harness": "claude", "elapsed_seconds": 290, "finished": True,
                                        "last_activity_age_seconds": 900}]
    (head,) = _heads(tmp_path, snapshot, [HEAD], HASH + "&job=" + job)
    assert "ran 4m 50s" in head["text"] and "last event" not in head["text"]
    assert head["harness"] == ["bot claude"] and head["chips"] == []


def test_a_finished_job_without_a_telemetry_summary_reads_its_recorded_duration(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, True)
    visit_job = next(j for v in _running(snapshot)["flow"]["visits"] for j in v["jobs"] if j.get("finished"))
    visit_job["elapsed_seconds"] = 60
    snapshot["telemetry"]["recent"] = []
    (head,) = _heads(tmp_path, snapshot, [HEAD], HASH + "&job=" + job)
    assert "ran 1m 00s" in head["text"] and "last event" not in head["text"]


def _drawer_lane(tmp_path: Path) -> tuple:
    lane, run, now = _load_lane(), tmp_path / "run", time.time()
    jobs = lane.seed_drawer_jobs(lane.seed(run, now), run, now)
    return lane, run, now, jobs


def _lane_snapshot(run: Path, now: float) -> dict:
    return collect_snapshot(run / "orch.db", run / "missing.log", now=now)


def test_the_seeded_replay_keeps_its_duration_after_twelve_newer_completions(tmp_path: Path) -> None:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    where = "#t=" + urllib.parse.quote(f"{lane.REPO}#4", safe="") + "&job=" + jobs[lane.DRAWER_REPLAY]
    with sqlite3.connect(run / "orch.db") as connection:
        for i in range(dashboard_telemetry.RECENT_JOBS):
            lane.insert_telemetry(connection, f"{i:032x}", "claude", now + i + 1, None, finished_at=now + i + 1)
    snapshot = _lane_snapshot(run, now + 20)
    assert jobs[lane.DRAWER_REPLAY][:8] not in {t["job"] for t in snapshot["telemetry"]["recent"]}
    (head,) = _heads(tmp_path, snapshot, [["end", None], HEAD], where)
    assert "ran 1m 00s" in head["text"] and "last event" not in head["text"]


def test_the_seeded_live_job_reads_last_event_ago_and_emitting_a_frame_resets_it(tmp_path: Path) -> None:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    live = jobs["live"]
    row = next(r for r in _lane_snapshot(run, now)["running"] if "".join(r["job_parts"]) == live)
    where = "#t=" + urllib.parse.quote(f"{row['repo']}#{row['ticket_id']}", safe="") + "&job=" + live
    (seeded,) = _heads(tmp_path / "seeded", _lane_snapshot(run, now + 90), [HEAD], where)
    assert re.search(r"last event (\d+m )?\d+s ago", seeded["text"]), seeded["text"]
    assert seeded["chips"] == [] and seeded["warn"] == []
    lane.emit(run)
    (fresh,) = _heads(tmp_path / "fresh", _lane_snapshot(run, time.time() + 1), [HEAD], where)
    assert re.search(r"last event [0-2]s ago", fresh["text"]), fresh["text"]


JOURNEY = Path(__file__).resolve().parents[1] / "skills/factory/verify-factory/features/dashboard-session-drawer.md"


def _journey_step(name: str) -> str:
    return next(line for line in JOURNEY.read_text(encoding="utf-8").splitlines() if line.startswith(f"- **{name}.**"))


def test_the_journeys_finished_header_matches_the_seeded_replay(tmp_path: Path) -> None:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    where = "#t=" + urllib.parse.quote(f"{lane.REPO}#4", safe="") + "&job=" + jobs[lane.DRAWER_REPLAY]
    (head,) = _heads(tmp_path, _lane_snapshot(run, now), [["end", None], HEAD], where)
    assert head["badge"] == ["REPLAY"] and head["chips"] == [] and "last event" not in head["text"]
    assert "ran 1m 00s" in head["text"] and "`ran 1m 00s`" in _journey_step("Run view finished header")


ROUTED = [
    ({"stuck": True, "looping": True}, 5, 60, ["stuck"], [], None),
    ({"stuck": True, "looping": True, "tests_failing": True}, 5, 60, ["tests failing"], [], None),
    ({}, 121, 60, [], ["rr-last"], "last event 2m 01s ago"),
    ({}, 5, 601, [], ["rr-elapsed", "rr-meter"], "10m 01s of 10m 00s"),
]


def test_the_journeys_routed_header_states_show_one_chip_and_orange_warnings(tmp_path: Path) -> None:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    live = jobs["live"]
    snapshot = _lane_snapshot(run, now)
    row = next(r for r in snapshot["running"] if "".join(r["job_parts"]) == live)
    where = "#t=" + urllib.parse.quote(f"{row['repo']}#{row['ticket_id']}", safe="") + "&job=" + live
    step = _journey_step("Run view header states")
    assert row["timeout_seconds"] == 600 and '"quiet_seconds": 121' in step and "`elapsed_seconds` to `60`" in step
    actions = [HEAD]
    for flags, quiet, elapsed, _, _, _ in ROUTED:
        routed = copy.deepcopy(snapshot)
        routed_row = next(r for r in routed["running"] if "".join(r["job_parts"]) == live)
        routed_row["elapsed_seconds"] = elapsed
        routed_row["telemetry"]["attention"] = dict(ATTENTION, quiet_seconds=quiet, **flags)
        actions += [["poll", routed], HEAD]
    actions += [["poll", snapshot], HEAD]
    heads = _heads(tmp_path, snapshot, actions, where)
    assert len(heads) == len(ROUTED) + 2 and heads[0]["chips"] == heads[-1]["chips"] == []
    for head, (_, _, _, chips, warn, text) in zip(heads[1:], ROUTED):
        assert head["chips"] == chips and head["warn"] == warn, head
        assert all(f"reading `{chip}`" in step for chip in chips)
        if text:
            assert text in head["text"] and f"`{text}`" in step


ATTENTION = {"quiet_seconds": 5, "stuck": False, "looping": False, "tests_failing": False, "paused": False}


@pytest.mark.parametrize(("flags", "chips"), [
    ({}, []),
    ({"looping": True}, ["looping"]),
    ({"stuck": True, "looping": True}, ["stuck"]),
    ({"stuck": True, "looping": True, "tests_failing": True}, ["tests failing"]),
])
def test_the_header_shows_at_most_one_exception_chip(tmp_path: Path, flags: dict, chips: list) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["telemetry"]["attention"] = dict(ATTENTION, **flags)
    (head,) = _heads(tmp_path, snapshot, [HEAD])
    assert head["chips"] == chips


@pytest.mark.parametrize(("elapsed", "quiet", "warn"), [
    (5400, 120, []),
    (5401, 120, ["rr-elapsed", "rr-meter"]),
    (2000, 121, ["rr-last"]),
])
def test_past_the_budget_or_quiet_over_two_minutes_turns_orange(
    tmp_path: Path, elapsed: int, quiet: int, warn: list,
) -> None:
    snapshot = _job_snapshot(tmp_path)
    row = _running(snapshot)
    row["elapsed_seconds"] = elapsed
    row["telemetry"]["attention"] = dict(ATTENTION, quiet_seconds=quiet)
    (head,) = _heads(tmp_path, snapshot, [HEAD])
    assert head["warn"] == warn and head["chips"] == []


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


def _check_header_stays_put(chrome: _Chrome) -> None:
    assert chrome.run("""[...document.querySelectorAll('#run-head .bot, #run-head .sd-badge, #run-head .rr-elapsed')]
        .map(n => n.textContent).join('|')""").split("|")[1] == "LIVE"
    where = """[document.querySelector('#run-head').getBoundingClientRect().top,
        document.querySelector('#run-thread').scrollTop]"""
    head, top = chrome.run(where)
    chrome.run("document.querySelector('#run-thread').scrollTop = 1e6")
    moved, scrolled = chrome.run(where)
    assert moved == head and scrolled > top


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
        _check_header_stays_put(chrome)

        _drawer_button(origin, lane, "end")
        chrome.wait_for("document.querySelector('#run-head .sd-badge').textContent === 'REPLAY'", "replay")
        chrome.run("const thread = document.querySelector('#run-thread'); thread.scrollTop = thread.scrollHeight")
        _check_chapter_jump(chrome)
    finally:
        chrome.close()
        process.kill()
        process.wait(timeout=10)
