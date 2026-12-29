import copy
import json
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path

import pytest

from lib import dashboard_telemetry
from lib.dashboard import collect_snapshot, render_static_assets, tickets_json
from tests.dashboard_test_support import _Chrome, _open, needs_chrome, needs_node, run_harness
from tests.test_dashboard_run_view import HARNESS, RUN, SIGNED_IN, _finished_job, _frames, _job_snapshot, _running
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
    ("    } else if (kind === 'record') {", """
    } else if (kind === 'cards') {
      const rail = pick({id: 'run-rail'});
      const all = (node, test) => node.children.flatMap(c => (test(c) ? [c] : []).concat(all(c, test)));
      const texts = (node, tag) => all(node, n => n.tagName === tag).map(n => n.textContent);
      const [tests] = all(rail, n => n.classList.contains('rr-tests') && n.tagName === 'details');
      const [run] = all(rail, n => n.classList.contains('rr-run'));
      const [facts] = all(run, n => n.tagName === 'details');
      steps.push({cards: {shown: rail.children.filter(n => !n.hidden).map(n => n.className.split(' ').pop()),
        tests: tests.hidden ? null : {text: tests.textContent,
          bar: all(tests, n => n.classList.contains('rr-tests-bar')).flatMap(b => b.children.map(c => c.className)),
          red: all(tests, n => n.tagName === 'span' && n.classList.contains('rr-fail') && n.textContent).map(n => n.textContent)},
        run: {title: run.children[0].textContent, tiles: all(run, n => n.className === 'rr-tile').map(n => texts(n, 'b').concat(texts(n, 'span'))),
          rows: texts(run, 'dt').map((dt, i) => [dt, texts(run, 'dd')[i]]),
          facts: {open: !!facts.open, text: facts.textContent}}}});
    } else if (kind === 'open-facts') {
      const rail = pick({id: 'run-rail'});
      const all = (node, test) => node.children.flatMap(c => (test(c) ? [c] : []).concat(all(c, test)));
      all(rail, n => n.className === 'rr-facts')[0].open = true;
    } else if (kind === 'plan') {
      const rail = find(pick({id: 'run-rail'}), n => n.classList.contains('rr-plan'));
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


CARDS = ["cards", None]


def _plan(seq: int, steps: list[dict]) -> dict:
    return {"kind": "plan", "seq": seq, "ts": 100 + seq, "plan": steps}


def _probe(tmp_path: Path, snapshot: dict, actions: list, where: str) -> list:
    return run_harness(tmp_path, RAIL, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                       actions, where, tickets_json(snapshot), SIGNED_IN)["steps"]


def _rail(tmp_path: Path, snapshot: dict, actions: list, where: str = _query(RUNNING)) -> list:
    steps = _probe(tmp_path, snapshot, actions, where)
    return [s.get("plan") or s.get("cards") for s in steps if {"plan", "cards"} & set(s)]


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
    assert live["buttons"] == []
    assert "3 of 3 done" in done["text"]
    assert done["segments"] == done["squares"] == ["rv-mark rv-mark-done"] * 3
    assert "No plan published" in cleared["text"] and not cleared["segments"]


@pytest.mark.parametrize("end", [["end", None], ["error", 2]])
def test_only_unfinished_steps_are_struck_when_the_run_ends(tmp_path: Path, end: list) -> None:
    live, ended = _rail(tmp_path, _job_snapshot(tmp_path), [*_frames(_plan(1, STEPS)), PLAN, end, ["settle", None], PLAN])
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


TWIN_STATES = ("queued", "starting", "live", "reconnecting", "finished", "failed", "expired")
TWIN_LOCATION = re.compile(r"( · )?☁ cloud( \(claude-cloud\))?|(?<=LIVE)pc")


def _set_twins(lane, run: Path, now: float, jobs: list[str], state: str) -> None:
    with sqlite3.connect(run / "orch.db") as connection:
        def each(sql: str, *values) -> None:
            connection.executemany(sql, [(*values, job) for job in jobs])

        if state in ("queued", "starting"):
            each("DELETE FROM job_telemetry WHERE job_id = ?")
        if state == "queued":
            each("UPDATE jobs SET state = 'queued' WHERE id = ?")
        if state in ("queued", "finished", "failed", "expired"):
            each("DELETE FROM device_slots WHERE job_id = ?")
            each("DELETE FROM cloud_dev_runs WHERE job_id = ?")
        if state in ("finished", "failed", "expired"):
            each("UPDATE jobs SET state = ? WHERE id = ?", "failed" if state == "failed" else "done")
            each("UPDATE job_telemetry SET finished_at = ? WHERE job_id = ?", now)
            for ticket in lane.DRAWER_TWINS.values():
                connection.execute("INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) "
                                   "VALUES (?, ?, 'github', ?)", (lane.REPO, ticket, now - 120))
                connection.execute("INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, "
                                   "review_round) VALUES (?, ?, 0, 0, 'building', 0)", (lane.REPO, ticket))
                connection.execute("INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                                   "VALUES (?, ?, NULL, 'building', ?, 'poller')", (lane.REPO, ticket, now - 60))


def _twin_records(run: Path, job: str) -> list[dict]:
    return [json.loads(line) for line in (run / "replay" / job / "stream.jsonl").read_text().splitlines()]


def twin_views(tmp_path: Path, harness: str, state: str, probes: list) -> list[list[dict]]:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    lane.emit_twins(run)
    twins = [jobs[name] for name in lane.DRAWER_TWINS]
    streaming = _lane_snapshot(run, now + 1)
    _set_twins(lane, run, now, twins, "starting" if state == "connecting" else state)
    snapshot = _lane_snapshot(run, now + 1)
    script, views = render_static_assets(snapshot)["app.js"], []
    for job, ticket in zip(twins, lane.DRAWER_TWINS.values()):
        frames = _frames(*_twin_records(run, job))
        actions = {"live": frames, "reconnecting": [*frames, ["error", 0]], "finished": [*frames, ["end", None]],
                   "failed": [*frames, ["end", None]], "expired": [["error", 2], ["settle", None]],
                   "connecting": [["poll", streaming], ["poll", {}]]}.get(state, [])
        where = "#t=" + urllib.parse.quote(f"{lane.REPO}#{ticket}", safe="") + "&job=" + job
        steps = run_harness(tmp_path / ticket, harness, script, snapshot, "story", STORY_IDS, actions + probes, where,
                            tickets_json(snapshot), SIGNED_IN)["steps"]
        shown = json.dumps([s for s in steps if "stream" not in s], ensure_ascii=False)
        views.append(json.loads(TWIN_LOCATION.sub("", shown.replace(job, "<job>").replace(job[:8], "<job>"))))
    return views


def test_status_json_publishes_the_same_telemetry_for_the_local_and_cloud_twins(tmp_path: Path) -> None:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    twins = [jobs[name] for name in lane.DRAWER_TWINS]
    lane.emit_twins(run)
    rows = {"".join(row["job_parts"]): row for row in _lane_snapshot(run, now + 1)["running"]}
    local, cloud = (dict(rows[job]["telemetry"], job=None) for job in twins)
    assert local == cloud and local["cost_usd"] == 0.42 and local["has_stream"] is True
    assert (rows[twins[0]].get("venue"), rows[twins[1]]["venue"]) == (None, "cloud")
    assert rows[twins[0]]["elapsed_seconds"] == rows[twins[1]]["elapsed_seconds"] == 1
    assert _twin_records(run, twins[0]) == _twin_records(run, twins[1])


@pytest.mark.parametrize(("state", "badge", "title", "plan", "activity", "cost"), [
    ("queued", [], "Building", "No plan published", None, "no reading"),
    ("starting", ["LIVE"], "Building", "No plan published", None, "no reading"),
    ("live", ["LIVE"], "Render tool cards", "1 of 3 done", "2 actions", "$0.42"),
    ("reconnecting", ["LIVE"], "Render tool cards", "1 of 3 done", "2 actions", "$0.42"),
    ("finished", ["REPLAY"], "Completed", "1 of 3 done", "2 actions", "$0.42"),
    ("failed", ["REPLAY"], "Crashed", "1 of 3 done", "2 actions", "$0.42"),
    ("expired", ["REPLAY"], "Completed", "", None, "$0.42"),
])
def test_local_and_cloud_twins_show_the_same_rail_in_every_state(
    tmp_path: Path, state: str, badge: list, title: str, plan: str, activity: str | None, cost: str,
) -> None:
    local, cloud = twin_views(tmp_path, RAIL, state, [HEAD, PLAN, CARDS, RUN])
    assert local == cloud
    head, rail, cards, run = (next(iter(step.values())) for step in local)
    assert head["badge"] == badge and title in head["text"]
    assert plan in rail["text"]
    assert cards["run"]["tiles"][0] == [cost, "cost"]
    assert (cards["tests"] is None) == (cost == "no reading")
    shown = next(iter(run["rail"]), "")
    assert shown == f"Activity {activity}" if activity else not shown.startswith("Activity")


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


JOURNEY = Path(__file__).resolve().parents[1] / "skills/factory/verify-factory/features/dashboard-ticket-run.md"


def _journey_step(name: str) -> str:
    return next(line for line in JOURNEY.read_text(encoding="utf-8").splitlines() if line.startswith(f"- **{name}.**"))


def test_the_journeys_finished_header_matches_the_seeded_replay(tmp_path: Path) -> None:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    where = "#t=" + urllib.parse.quote(f"{lane.REPO}#4", safe="") + "&job=" + jobs[lane.DRAWER_REPLAY]
    (head,) = _heads(tmp_path, _lane_snapshot(run, now), [["end", None], HEAD], where)
    assert head["badge"] == ["REPLAY"] and head["chips"] == [] and "last event" not in head["text"]
    assert "ran 1m 00s" in head["text"] and "`ran 1m 00s`" in _journey_step("Finished build")


ROUTED = [
    ({"stuck": True, "looping": True}, 5, 60, ["stuck"], [], None),
    ({"stuck": True, "looping": True, "tests_failing": True}, 5, 60, ["tests failing"], [], None),
    ({}, 121, 60, [], ["rr-last"], "last event 2m 01s ago"),
    ({}, 5, 601, [], ["rr-elapsed", "rr-meter"], "10m 01s of 10m 00s"),
]


def test_routed_header_states_show_one_chip_and_orange_warnings(tmp_path: Path) -> None:
    lane, run, now, jobs = _drawer_lane(tmp_path)
    live = jobs["live"]
    snapshot = _lane_snapshot(run, now)
    row = next(r for r in snapshot["running"] if "".join(r["job_parts"]) == live)
    where = "#t=" + urllib.parse.quote(f"{row['repo']}#{row['ticket_id']}", safe="") + "&job=" + live
    assert row["timeout_seconds"] == 600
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
        if text:
            assert text in head["text"]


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
def test_the_rail_keeps_activity_visible_as_the_thread_scrolls_and_ends(tmp_path: Path) -> None:
    lane = _load_lane()
    chrome = _Chrome(tmp_path / "profile")
    process = boot(tmp_path, 0)
    try:
        origin = ready_url(process).rstrip("/")
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=1440, height=900,
                    deviceScaleFactor=1, mobile=False)
        _open(chrome, origin + "/session-drawer/", "document.querySelector('#drawer-jobs')")
        job = chrome.run(r"document.querySelector('#drawer-jobs').textContent.match(/live: (\w+)/)[1]")
        tile = f"""document.querySelector('a.tile[href$="&job={job}"]')"""
        _open(chrome, origin + "/", tile)
        chrome.run(f"{tile}.click()")
        chrome.wait_for("!!document.querySelector('.rv-auth button')", "run view sign-in")
        chrome.run("document.querySelector('.rv-auth button').click()")
        chrome.wait_for("!!document.querySelector('.rv-steer')", "the live conversation")
        assert chrome.run("[...document.querySelectorAll('#run-thread li')].map(n => n.className)") == [
            "rv-say", "rv-steer"]
        assert chrome.run("[...document.querySelectorAll('.rr-activity .ra-row')].map(n => n.innerText)") == [
            "pytest\n1", "deploy\n1", "sub-agents\n1 running · 1 finished"]
        assert chrome.run("document.querySelector('.ra-err-head').textContent") == "1 error"
        assert chrome.run("document.querySelector('.ra-err-preview').textContent") == "exit 1: deploy refused"
        assert chrome.run("""(() => {
            const preview = document.querySelector('.ra-err-preview');
            preview.textContent = 'long message '.repeat(40);
            return preview.offsetHeight / parseFloat(getComputedStyle(preview).lineHeight);
        })()""") == 3
        last = _drawer_button(origin, lane, "burst").split("-")[-1]
        chrome.wait_for(f"document.querySelector('.rv-rows li:last-child').textContent === 'frame {last}'",
                        "last burst frame")
        chrome.run("document.querySelector('#run-thread').scrollTop = 0")
        _check_header_stays_put(chrome)

        _drawer_button(origin, lane, "end")
        chrome.wait_for("document.querySelector('#run-head .sd-badge').textContent === 'REPLAY'", "replay")
        assert chrome.run("document.querySelector('.ra-total').textContent") == "2 actions"
    finally:
        chrome.close()
        process.kill()
        process.wait(timeout=10)


def _telemetry(snapshot: dict, **values) -> dict:
    _running(snapshot)["telemetry"].update(values)
    return snapshot


def test_a_job_with_no_test_runs_has_no_tests_card(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), test_runs=0, tests_passed=None, tests_failed=None)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    assert cards["tests"] is None and cards["shown"] == ["rr-activity", "rr-plan", "rr-run"]


def test_tests_card_reads_runs_a_bar_and_failed_in_red(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), test_runs=2, tests_passed=48, tests_failed=1)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    assert cards["shown"] == ["rr-activity", "rr-plan", "rr-tests", "rr-run"]
    assert cards["tests"] == {"text": "Tests \u00b7 2 runs48 passed \u00b7 1 failed", "bar": ["rr-pass", "rr-fail"],
                              "red": ["1 failed"]}


def test_this_run_shows_tiles_then_rows_then_closed_run_facts(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), cost_usd=0.42, tokens_in=184000, tokens_cached=152720,
                          tokens_known=True, tokens_out=9400, commands=7, tool_calls_total=29, files_touched=4,
                          subagents=[{"kind": "Explore", "description": "d", "status": "finished"}])
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    run = cards["run"]
    assert run["title"] == "This run"
    assert run["tiles"] == [["$0.42", "cost"], ["184k", "tokens in \u00b7 83% cached"]]
    assert run["rows"] == [["tool calls", "29"], ["files touched", "4"], ["sub-agents", "1 finished"]]
    assert run["facts"]["open"] is False
    assert run["facts"]["text"].startswith("run facts9.4k tokens out \u00b7 7 commands")


def test_a_number_with_no_reading_says_so_instead_of_zero(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), cost_usd=None, tokens_known=False, subagents=None)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    run = cards["run"]
    assert run["tiles"] == [["no reading", "cost"], ["no reading", "tokens in"]]
    assert run["rows"][2] == ["sub-agents", "no reading"]
    assert "no reading tokens out" in run["facts"]["text"]


@pytest.mark.parametrize("stream", [False, True])
def test_a_finished_job_reads_this_run_final_from_telemetry_recent(tmp_path: Path, stream: bool) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, stream)
    snapshot["telemetry"]["recent"] = [
        {"job": "deadbeef", "cost_usd": 9.99},
        {"job": job[:8], "finished": True, "cost_usd": 0.31, "tokens_in": 96000, "tokens_cached": 68160,
         "tokens_known": True, "tool_calls_total": 30, "files_touched": 0, "subagents": [], "test_runs": 0}]
    (cards,) = _rail(tmp_path, snapshot, [CARDS], HASH + "&job=" + job)
    run = cards["run"]
    assert run["title"] == "This run \u00b7 final" and cards["tests"] is None
    assert run["tiles"] == [["$0.31", "cost"], ["96k", "tokens in \u00b7 71% cached"]]
    assert run["rows"] == [["tool calls", "30"], ["files touched", "0"], ["sub-agents", "none"], ["exit", "ok"]]


def test_a_finished_job_outside_telemetry_recent_reads_no_reading(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, False)
    snapshot["telemetry"]["recent"] = []
    (cards,) = _rail(tmp_path, snapshot, [CARDS], HASH + "&job=" + job)
    run = cards["run"]
    assert run["title"] == "This run \u00b7 final"
    assert [t[0] for t in run["tiles"]] == ["no reading"] * 2
    assert [v for _, v in run["rows"]] == ["no reading"] * 3 + ["ok"]


def test_stream_sub_agents_update_the_row_and_run_facts_stay_open_across_polls(tmp_path: Path) -> None:
    agents = {"kind": "subagent", "seq": 1, "ts": 101, "subagents": [
        {"id": 1, "kind": "Explore", "description": "a", "status": "finished", "started_at": 100, "finished_at": 101},
        {"id": 2, "kind": "Explore", "description": "b", "status": "failed", "started_at": 100, "finished_at": 101}]}
    snapshot = _job_snapshot(tmp_path)
    before, after = _rail(tmp_path, snapshot, [
        CARDS, *_frames(agents), ["open-facts", None], ["poll", {}], CARDS])
    assert before["run"]["rows"][2] == ["sub-agents", "1 running"]
    assert after["run"]["rows"][2] == ["sub-agents", "1 finished \u00b7 1 failed"]
    assert after["run"]["facts"]["open"] is True


@pytest.mark.parametrize(("passed", "failed"), [(None, None), (0, 0), (None, 3), (5, None)])
def test_tests_card_keeps_a_neutral_bar_when_there_is_no_ratio(tmp_path: Path, passed, failed) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), test_runs=2, tests_passed=passed, tests_failed=failed)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    assert cards["tests"]["bar"] == ["rr-none"]


def _finished_replay(tmp_path: Path, recent: list) -> tuple[list, str]:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, True)
    snapshot["telemetry"]["recent"] = [dict(r, job=job[:8]) for r in recent]
    running = {"kind": "subagent", "seq": 1, "ts": 101, "subagents": [
        {"id": 1, "kind": "Explore", "description": "a", "status": "running", "started_at": 100}]}
    return _rail(tmp_path, snapshot, [*_frames(running), ["end", None], ["poll", {}], CARDS],
                 HASH + "&job=" + job), job


@pytest.mark.parametrize(("recent", "row"), [
    ([{"finished": True, "subagents": [{"kind": "Explore", "description": "a", "status": "finished"}]}], "1 finished"),
    ([], "no reading")])
def test_a_finished_replay_keeps_its_sub_agents_from_telemetry_recent(tmp_path: Path, recent: list, row: str) -> None:
    (cards,), _ = _finished_replay(tmp_path, recent)
    assert cards["run"]["title"] == "This run · final"
    assert cards["run"]["rows"][2] == ["sub-agents", row]
