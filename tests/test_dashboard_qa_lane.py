from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_qa_run import GRADED, HARNESS, QA_SESSION, RUN_ID
from tests.test_dashboard_run_view import NO_SESSION
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH, LOOK, QA_RUN, _with_ids

RUN = HASH + "&qa=" + RUN_ID
DETAIL = "/api/qa/runs/" + RUN_ID
LANE = {**GRADED["lanes"][0], "lane": ["a" * 16, "b" * 16], "runner": "local-docker", "commit_short": "123abcd",
        "feed": "replay", "elapsed_seconds": 41}
JOB = "/api/jobs/" + "".join(LANE["lane"])
STREAM = JOB + "/stream"
FRAMES = JOB + "/browser/frames/"
REPLAY = {**GRADED, "round": 1, "lanes": [LANE, GRADED["lanes"][1]]}
NO_REPLAY = {"status": 200, "body": {**QA_SESSION["body"], "replay": False}}
LIVE_LANE = {**REPLAY, "state": "running", "lanes": [{**LANE, "state": "running"}]}
LANE_HARNESS = _patched(HARNESS, [
    ("    return Promise.resolve({ok: answer.status >= 200",
     "    if (answer.status === 0) return Promise.reject(new Error('offline'));\n"
     "    if (answer.delay) return new Promise(resolve => { reply = () => resolve({ok: true, status: 200,"
     " json: () => Promise.resolve(answer.body)}); });\n"
     "    return Promise.resolve({ok: answer.status >= 200"),
    ("const steps = [];", "const steps = [], images = []; let reply;"),
    ("  setAttribute(k, v) {", "  set src(v) { this.setAttribute('src', v); }\n"
     "  setAttribute(k, v) { if (k === 'src') { asks.push(String(v)); images.push(this); }"),
    ("        view: host ? host.textContent : null, asks: asks.slice(),",
     "        view: host.textContent, asks: asks.slice(), sources: sources.map(s => [s.url, s.readyState]),\n"
     "        back: find(host, n => n.tagName === 'a' && n.textContent.startsWith('Back to qa '))?.attrs.href,\n"
     "        heading: (find(host, n => n.tagName === 'h2') || {}).textContent,\n"
     "        laneFacts: pick({cls: 'ql-top'})?.html(), laneStrip: pick({cls: 'ql-strip'})?.html(),\n"
     "        stage: pick({cls: 'ql-stage'})?.html(), shots: pick({cls: 'ql-shots'})?.html(),\n"
     "        ticks: pick({cls: 'ql-ticks'})?.children.map(t => t.title),\n"
     "        range: (s => s && [s.value, s.attrs.max, s.disabled])(pick({attr: {type: 'range'}})),"),
    ("    } else if (kind === 'strip') {",
     "    } else if (kind === 'message') {\n"
     "      const s = source(-1); s.readyState = 1; s.emit('message', {data: JSON.stringify(arg)});\n"
     "    } else if (kind === 'streamfail') {\n"
     "      const s = source(-1); s.readyState = 2; s.emit('error', {});\n"
     "    } else if (kind === 'reply') {\n"
     "      reply();\n"
     "    } else if (kind === 'late-frame') {\n"
     "      source(0).emit('message', {data: JSON.stringify(arg)});\n"
     "    } else if (kind === 'end') {\n"
     "      source(-1).emit('end', {});\n"
     "    } else if (kind === 'expire') {\n"
     "      images.filter(img => img.attrs.src === arg).forEach(img => fire(img, 'error'));\n"
     "    } else if (kind === 'scrub') {\n"
     "      const s = pick({attr: {type: 'range'}}); s.value = String(arg); fire(s, 'input');\n"
     "    } else if (kind === 'strip') {"),
])


def _lane(tmp_path: Path, actions: list, session: dict = QA_SESSION, detail: dict | list[dict] = REPLAY,
          other: dict | None = None, start: str = RUN + "&lane=1", prevented: list | None = None) -> list[dict]:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    records = json.loads(tickets_json(snapshot))
    records["tickets"][RUNNING]["qa"] = [QA_RUN]
    reads = detail if isinstance(detail, list) else [detail]
    api = {"/api/session": session, "/api/signout": {"status": 200, "body": {}},
           DETAIL: [d if "status" in d else {"status": 200, "body": d} for d in reads]}
    if other:
        run_id = other["run_id"]
        records["tickets"][RUNNING]["qa"].append({**QA_RUN, "run": [run_id[:16], run_id[16:]]})
        api["/api/qa/runs/" + run_id] = {"status": 200, "body": other}
    out = run_harness(tmp_path, LANE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, start, json.dumps(records), api)
    if prevented is not None:
        prevented += [step["prevented"] for step in out["steps"] if "click" in step]
    strips = [step["strip"] for step in out["steps"] if "strip" in step]
    assert all(not s["errors"] for s in strips), strips
    return strips


def _frame(seq: int, action: str, key: bool = True, detail: str = "") -> list:
    return ["message", {"kind": "browser", "seq": seq, "ts": 1800000000 + seq, "frame_id": f"{seq:06d}",
                        "url": f"https://example.org/{seq}", "action": action, "key_moment": key, "detail": detail}]


@needs_node
def test_replay_lane_shows_frame_scrubber_plan_and_words_and_walks_back(tmp_path: Path) -> None:
    actions = [["message", {"kind": "assistant", "seq": 1, "text": "Running the QA scenarios."}]]
    for n in range(1, 5):
        actions += [["message", {"kind": "scenario", "seq": 10 * n, "id": f"qa-{n}", "phase": "start"}],
                    _frame(10 * n + 1, "navigate"),
                    ["message", {"kind": "scenario", "seq": 10 * n + 2, "id": f"qa-{n}", "phase": "end"}]]
    actions += [LOOK, ["click", {"button": "◀ key"}], LOOK, ["click", {"button": "qa-2"}], LOOK,
                ["hashchange", RUN], ["settle", None], LOOK]
    shown, back, jumped, left = _lane(tmp_path, actions)
    assert shown["hash"] == RUN + "&lane=1"
    assert FRAMES + "000041.jpg" in shown["stage"] and shown["range"] == ["3", "3", False]
    assert shown["ticks"] == ["qa-1", "navigate", "qa-2", "navigate", "qa-3", "navigate", "qa-4", "navigate"]
    assert "Plan" in shown["view"] and all(f"qa-{n}" in shown["view"] for n in range(1, 5))
    assert "In its own words" in shown["view"] and "Running the QA scenarios." in shown["view"]
    assert "qa 1 verdicts" in shown["view"] and "lane 2 · before it · reported" in shown["view"]
    assert RUN in shown["pages"] and RUN + "&lane=2" in shown["pages"]
    assert FRAMES + "000031.jpg" in back["stage"] and back["range"][0] == "2" and "Scrubbing" in back["view"]
    assert FRAMES + "000021.jpg" in jumped["stage"] and jumped["range"][0] == "1" and "Scrubbing" in jumped["view"]
    assert left["hash"] == RUN and left["sources"] == [[STREAM, 2]]
    assert "2 of 4 verified" in left["view"] and "Plan" not in left["view"]


@needs_node
def test_a_404_frame_reads_frame_expired_without_a_script_error(tmp_path: Path) -> None:
    missing = FRAMES + "000002.jpg"
    shown, expired, back = _lane(tmp_path, [
        _frame(1, "navigate"), _frame(2, "click"), LOOK, ["expire", missing], LOOK, ["scrub", 0], LOOK,
    ])
    for area in ("stage", "shots"):
        assert missing in shown[area]
        assert missing not in expired[area] and expired[area].count("frame expired") == 1
    assert expired["range"] == ["1", "1", False]
    assert FRAMES + "000001.jpg" in back["stage"] and "frame expired" not in back["stage"]
    assert "frame expired" in back["shots"]


@needs_node
def test_late_frame_error_only_expires_the_old_thumbnail(tmp_path: Path) -> None:
    held, live = _lane(tmp_path, [
        _frame(1, "error"), ["click", {"button": "LIVE"}], _frame(2, "click"), LOOK,
        ["click", {"button": "Scrubbing"}], ["expire", FRAMES + "000001.jpg"], LOOK,
    ])
    assert "000001.jpg" in held["stage"] and "browser error" not in held["view"]
    assert "000002.jpg" in live["stage"] and "frame expired" not in live["stage"]
    assert live["shots"].count("frame expired") == 1


@needs_node
def test_scrubbing_holds_the_frame_while_live_extends_the_timeline(tmp_path: Path) -> None:
    latest, held, resumed, ended, thumb = _lane(tmp_path, [
        ["message", {"kind": "scenario", "seq": 1, "id": "qa-1", "phase": "start"}],
        _frame(2, "navigation"), _frame(3, "scroll", key=False), _frame(4, "click"), LOOK,
        ["click", {"button": "◀ key"}], _frame(5, "error", detail="Next failed"), LOOK,
        ["click", {"button": "Scrubbing"}], LOOK,
        ["end", None], ["scrub", 1], ["click", {"button": "key ▶"}], LOOK,
        ["click", {"cls": "ql-shot"}], LOOK,
    ])
    assert latest["range"] == ["2", "2", False] and "LIVE" in latest["view"]
    assert "000003.jpg" not in latest["shots"]
    assert held["range"] == ["0", "3", False] and "000002.jpg" in held["stage"]
    assert "Scrubbing" in held["view"] and "Next failed" not in held["view"]
    assert held["ticks"] == ["qa-1", "navigation", "click", "error"]
    assert held["view"].count("browser error") == 1
    assert resumed["range"] == ["3", "3", False] and "LIVE" in resumed["view"]
    assert "https://example.org/5" in resumed["view"] and "Next failed" in resumed["view"]
    assert ended["range"] == ["2", "3", False] and "000004.jpg" in ended["stage"]
    assert thumb["range"] == ["0", "3", False]


@needs_node
@pytest.mark.parametrize(("session", "notice"), [
    ({"status": 200, "body": {"signed_in": False, "qa_detail": True}}, "Sign in to watch this lane.Sign in with GitHub"),
    ({"status": 404, "body": {}}, NO_SESSION),
    ({"status": 200, "body": {**QA_SESSION["body"], "qa_detail": False}}, "Read-only view."),
], ids=["signed-out", "no-session", "no-detail"])
def test_signed_out_lane_shows_the_notice_and_asks_for_no_stream_or_frame(
    tmp_path: Path, session: dict, notice: str,
) -> None:
    (lane,) = _lane(tmp_path, [["poll", {}], LOOK], session)
    assert notice in lane["view"]
    assert lane["sources"] == []
    assert not [url for url in lane["asks"] if "/stream" in url or "/browser/frames/" in url or url == DETAIL]


@needs_node
def test_lane_waits_for_authorization_before_reading_detail(tmp_path: Path) -> None:
    actions = [LOOK, ["reply", None], ["settle", None], LOOK]
    pending, signed_in = _lane(tmp_path, actions, {**NO_REPLAY, "delay": True}, LIVE_LANE)
    assert DETAIL not in pending["asks"] and pending["sources"] == [] and pending["rereads"] == 0
    assert signed_in["asks"].count(DETAIL) == 1 and signed_in["sources"] == []


@needs_node
@pytest.mark.parametrize("feed", ["replay", "checkpoints"])
def test_replay_off_lane_shows_state_runner_plan_and_return_without_stream(tmp_path: Path, feed: str) -> None:
    cloud = {**LANE, "state": "running", "runner": "claude-cloud", "feed": feed}
    (lane,) = _lane(tmp_path, [LOOK], NO_REPLAY, {**LIVE_LANE, "lanes": [cloud]})
    assert lane["asks"].count(DETAIL) == 1
    assert lane["sources"] == [] and not any(url.startswith(JOB) for url in lane["asks"])
    assert "RUNNING" in lane["view"] and "claude-cloud · 41s in" in lane["view"]
    assert [row[0] for row in lane["rows"]] == [s["id"] for s in GRADED["scenarios"]]
    assert all(s["pass_test"] in lane["view"] for s in GRADED["scenarios"])
    assert [row[-1] for row in lane["rows"]] == ["waiting"] * 4
    assert "Playback is not available" in lane["view"] and "Starting" not in lane["view"]
    assert "Back to qa 1" in lane["view"] and lane["back"] == RUN


@needs_node
def test_replay_off_polls_and_leaving_the_lane_stops_reads(tmp_path: Path) -> None:
    actions = [["poll", {}], LOOK] * 3 + [["hashchange", RUN], ["settle", None], LOOK, ["poll", {}], LOOK]
    *polls, left, later = _lane(tmp_path, actions, NO_REPLAY, [LIVE_LANE] * 4 + [REPLAY])
    assert [p["asks"].count(DETAIL) for p in polls] == [2, 3, 4]
    assert all(p["rereads"] == 1 for p in polls)
    assert left["asks"].count(DETAIL) == later["asks"].count(DETAIL) == 5
    assert later["rereads"] == 0 and later["sources"] == [] and "2 of 4 verified" in later["view"]


@needs_node
@pytest.mark.parametrize("session", [NO_REPLAY, QA_SESSION], ids=["off", "on"])
def test_late_detail_and_frames_cannot_replace_another_run(tmp_path: Path, session: dict) -> None:
    other = {**REPLAY, "run_id": "9" * 32, "lanes": [{**LANE, "has_stream": False, "runner": "other runner"}]}
    address = HASH + "&qa=" + other["run_id"] + "&lane=1"
    actions = [["poll", {}], LOOK, ["hashchange", address], ["settle", None], ["reply", None]]
    if session == QA_SESSION:
        actions += [["late-frame", _frame(9, "click")[1]]]
    actions += [["settle", None], ["poll", {}], LOOK]
    delayed = {"status": 200, "delay": True, "body": LIVE_LANE}
    pending, moved = _lane(tmp_path, actions, session, [LIVE_LANE, delayed], other)
    assert pending["asks"].count(DETAIL) == 2 and pending["rereads"] == 0
    assert moved["hash"] == address and "other runner" in moved["view"] and "local-docker" not in moved["view"]
    assert [row[-1] for row in moved["rows"]] == ["verified", "failed", "verified", "needs you"]
    assert moved["rereads"] == 0 and moved["asks"].count(DETAIL) == 2
    assert moved["sources"] == ([] if session == NO_REPLAY else [[STREAM, 2]])
    assert not any(url.startswith(FRAMES) for url in moved["asks"])


@needs_node
def test_unreadable_replay_does_not_guess_the_current_scenario(tmp_path: Path) -> None:
    waiting, failed = _lane(tmp_path, [LOOK, ["streamfail", None], ["settle", None], LOOK], detail=LIVE_LANE)
    for lane in (waiting, failed):
        assert "No scenario observed yet" in lane["view"]
        assert "starting" not in lane["view"].lower() and "scenario 1 of" not in lane["view"]
        assert " of 4 done" not in lane["view"]
    assert "Playback problem" in failed["view"] and failed["back"] == RUN


@needs_node
def test_five_polls_keep_one_event_source_and_leaving_the_lane_closes_it(tmp_path: Path) -> None:
    actions = [LOOK, ["message", {"kind": "assistant", "seq": 1, "text": "Checking Next."}]]
    actions += [["poll", {}], LOOK] * 5
    actions += [["hashchange", RUN], ["settle", None], LOOK]
    first, *polls, left = _lane(tmp_path, actions, detail=LIVE_LANE)
    assert first["sources"] == [[STREAM, 0]]
    assert len(polls) == 5 and all(s["sources"] == [[STREAM, 1]] for s in polls)
    assert polls[-1]["asks"].count(DETAIL) == 6
    assert polls[-1]["view"].count("Checking Next.") == 1
    assert left["sources"] == [[STREAM, 2], [STREAM, 0]], "the run view mounts the live lane again"
    assert "Plan" in left["view"] and "Back to qa" not in left["view"]


@needs_node
@pytest.mark.parametrize("status", [502, 0], ids=["bad-gateway", "offline"])
def test_failed_detail_poll_keeps_the_stream_and_retries(tmp_path: Path, status: int) -> None:
    actions = [
        ["message", {"kind": "assistant", "seq": 1, "text": "Checking Next."}],
        ["poll", {}], LOOK,
        ["message", {"kind": "assistant", "seq": 2, "text": "Next works."}],
        ["poll", {}], LOOK, ["poll", {}], LOOK,
    ]
    failed, recovered, reported = _lane(tmp_path, actions, detail=[LIVE_LANE, {"status": status}, LIVE_LANE, REPLAY])
    assert failed["sources"] == [[STREAM, 1]]
    assert failed["asks"].count(DETAIL) == 2 and failed["rereads"] == 1
    assert "Checking Next." in failed["view"] and "Try again" not in failed["view"]
    assert recovered["asks"].count(DETAIL) == 3 and "Next works." in recovered["view"]
    assert reported["asks"].count(DETAIL) == 4 and "REPORTED" in reported["view"]
    assert reported["sources"] == [[STREAM, 1]] and reported["rereads"] == 0


@needs_node
def test_failed_initial_detail_read_offers_manual_retry(tmp_path: Path) -> None:
    failed, retried = _lane(tmp_path, [LOOK, ["click", {"button": "Try again"}], ["settle", None], LOOK],
                            detail=[{"status": 502}, REPLAY])
    assert "Could not load this run's detail." in failed["view"] and failed["sources"] == []
    assert retried["sources"] == [[STREAM, 0]] and "Plan" in retried["view"]


@needs_node
def test_scenario_and_words_follow_the_stream_and_end_keeps_the_replay(tmp_path: Path) -> None:
    actions = [["message", {"kind": "scenario", "seq": 1, "id": "qa-2", "phase": "start"}],
               ["message", {"kind": "assistant", "seq": 2, "text": "Checking Next."}],
               ["message", {"kind": "thinking", "seq": 3, "text": "Hidden thought"}], LOOK,
               ["end", None], ["poll", {}], LOOK]
    lane, ended = _lane(tmp_path, actions)
    assert "head 123abcd" in lane["view"] and "local-docker" in lane["view"] and "REPORTED" in lane["view"]
    assert lane["heading"] == "qa-2" + GRADED["scenarios"][1]["pass_test"] and "Passes when" not in lane["view"]
    assert "Plan" in lane["view"] and all(s["id"] in lane["view"] for s in GRADED["scenarios"])
    assert "In its own words" in lane["view"] and "Checking Next." in lane["view"]
    assert "Hidden thought" not in lane["view"]
    assert ended["view"] == lane["view"] and ended["sources"] == [[STREAM, 2]]
    assert ended["asks"].count(DETAIL) == 1


@needs_node
def test_cloud_lane_shows_its_reason_and_session_link_without_a_stream(tmp_path: Path) -> None:
    cloud = {**GRADED["lanes"][1], "lane_no": 1, "reason": "Check the cloud log"}
    (lane,) = _lane(tmp_path, [LOOK], detail={**REPLAY, "lanes": [cloud]})
    assert "Check the cloud log" in lane["view"] and "Open cloud session" in lane["view"]
    assert cloud["agent_url"] in lane["pages"] and lane["sources"] == []


@needs_node
@pytest.mark.parametrize("session", [NO_REPLAY, QA_SESSION], ids=["off", "on"])
def test_signing_out_closes_the_lane_and_stops_detail_reads(tmp_path: Path, session: dict) -> None:
    actions = [] if session == NO_REPLAY else [["message", {"kind": "assistant", "seq": 1, "text": "Checking Next."}]]
    actions += [["click", {"button": "Sign out"}], ["settle", None], ["poll", {}], LOOK]
    (out,) = _lane(tmp_path, actions, session, LIVE_LANE)
    assert "Sign in to watch this lane." in out["view"] and "Checking Next." not in out["view"]
    assert "local-docker" not in out["view"] and out["rereads"] == 0
    assert out["sources"] == ([] if session == NO_REPLAY else [[STREAM, 2]])
    assert out["asks"].count(DETAIL) == 1


@needs_node
def test_a_lane_can_gain_and_lose_its_stream_between_detail_reads(tmp_path: Path) -> None:
    waiting = {**REPLAY, "state": "running", "lanes": [{**LANE, "has_stream": False}]}
    live = {**REPLAY, "state": "running"}
    before, opened, gone, back = _lane(tmp_path, [LOOK] + [["poll", {}], LOOK] * 3,
                                       detail=[waiting, live, waiting, REPLAY])
    assert before["sources"] == [] and opened["sources"] == [[STREAM, 0]]
    assert gone["sources"] == [[STREAM, 2]]
    assert back["sources"] == [[STREAM, 2], [STREAM, 0]] and "Plan" in back["view"]


@needs_node
def test_full_transcript_opens_the_lane_stream_in_the_run_view(tmp_path: Path) -> None:
    href = RUN + "&lane=1&job=" + JOB.rsplit("/", 1)[1]
    lane, run, back = _lane(tmp_path, [LOOK, ["hashchange", href], ["settle", None], LOOK,
                                       ["hashchange", RUN + "&lane=1"], ["settle", None], LOOK])
    assert href in lane["pages"], lane["pages"]
    assert run["sources"] == [[STREAM, 2], [STREAM, 0]], run["sources"]
    assert run["view"].startswith("qa") and "round 2 of 3" not in run["view"], run["view"]
    assert "How this run ended" not in run["view"], run["view"]
    assert back["sources"][-1] == [STREAM, 0] and back["sources"][1] == [STREAM, 2], back["sources"]


SCENARIO_IDS = [s["id"] for s in GRADED["scenarios"]]
HEAD_LIVE = {**LANE, "state": "running", "feed": "checkpoints", "slice": 0, "attempt": 1, "scenarios": SCENARIO_IDS}
BASE_LIVE = {**GRADED["lanes"][1], "state": "running", "has_stream": True, "feed": "checkpoints",
             "lane": ["c" * 16, "d" * 16], "slice": 1, "attempt": 1, "scenarios": ["qa-2"]}
BASE_STREAM = "/api/jobs/" + "c" * 16 + "d" * 16 + "/stream"
LIVE_RUN = {**REPLAY, "state": "running", "verdict": None, "lanes": [BASE_LIVE, HEAD_LIVE],
            "scenarios": [{**s, "result": None, "base_result": None} for s in GRADED["scenarios"]]}
PASSED = {**REPLAY, "verdict": "PASS", "scenarios": [{**s, "result": "verified"} for s in GRADED["scenarios"]]}
UNSELECTED = {"attr": {"data-tone": "ok", "aria-selected": "false"}}


def _end(seq: int, scenario: str, result: str = "verified") -> list:
    return ["message", {"kind": "scenario", "seq": seq, "id": scenario, "phase": "end", "result": result}]


def _checked(*ids: str) -> list:
    return [_end(n, scenario) for n, scenario in enumerate(ids, 1)]


@needs_node
def test_active_run_embeds_checkpoint_lane_and_keeps_selection_across_polls(tmp_path: Path) -> None:
    actions = [LOOK, *_checked("qa-1", "qa-3"), LOOK, ["click", UNSELECTED], LOOK, ["poll", {}], LOOK,
               _end(3, "qa-4"), ["poll", {}], LOOK]
    opened, two, picked, polled, three = _lane(tmp_path, actions, detail=LIVE_RUN, start=RUN)
    assert all(s["hash"] == RUN for s in (opened, two, picked, polled, three))
    assert opened["sources"] == [[STREAM, 0]], "the live head lane is the default, not the base check"
    assert "lane 1 · this change · running" in opened["view"] and "Back to qa" not in opened["view"]
    assert [row[-1] for row in opened["rows"]] == ["waiting"] * 4
    assert two["heading"] == "2 of 4 scenarios checked" and two["selected"] == "qa-3"
    assert picked["selected"] == "qa-1"
    assert polled["selected"] == "qa-1" and polled["asks"].count(DETAIL) == 2 and polled["rereads"] == 1
    assert three["heading"] == "3 of 4 scenarios checked" and three["selected"] == "qa-1"
    assert [row[-1] for row in three["rows"]] == ["verified", "waiting", "verified", "verified"]
    assert three["sources"] == [[STREAM, 1]], "one stream across polls"


@needs_node
def test_lane_tabs_switch_lanes_in_view_without_changing_the_hash(tmp_path: Path) -> None:
    prevented: list = []
    actions = [*_checked("qa-1", "qa-2"), LOOK, ["click", {"href": RUN + "&lane=2"}], LOOK, ["poll", {}], LOOK,
               ["click", {"href": RUN + "&lane=1"}], LOOK]
    head, base, polled, back = _lane(tmp_path, actions, detail=LIVE_RUN, start=RUN, prevented=prevented)
    assert prevented == [True, True]
    assert all(s["hash"] == RUN for s in (head, base, polled, back))
    assert head["heading"] == "2 of 4 scenarios checked"
    assert base["sources"] == [[STREAM, 2], [BASE_STREAM, 0]]
    assert [row[0] for row in base["rows"]] == ["qa-2"] and base["rows"][0][-1] == "waiting"
    assert base["heading"] == "No scenario result observed yet."
    assert polled["sources"] == [[STREAM, 2], [BASE_STREAM, 0]] and "lane 2 · before it" in polled["view"]
    assert back["sources"] == [[STREAM, 2], [BASE_STREAM, 2], [STREAM, 0]]
    assert [row[-1] for row in back["rows"]] == ["waiting"] * 4


@needs_node
@pytest.mark.parametrize("reported", ["head", "base-check"])
def test_base_check_and_head_results_never_mix(tmp_path: Path, reported: str) -> None:
    head = {**HEAD_LIVE, "state": "reported" if reported == "head" else "running"}
    base = {**BASE_LIVE, "state": "reported" if reported == "base-check" else "running"}
    scenarios = [{**s, "result": "failed" if reported == "head" else None,
                  "base_result": "verified" if reported == "base-check" else None} for s in LIVE_RUN["scenarios"]]
    detail = {**LIVE_RUN, "lanes": [head, base], "scenarios": scenarios}
    actions = [["click", {"href": RUN + "&lane=1"}], LOOK, ["click", {"href": RUN + "&lane=2"}], LOOK]
    on_head, on_base = _lane(tmp_path, actions, detail=detail, start=RUN)
    head_words = [row[-1] for row in on_head["rows"]]
    base_words = [row[-1] for row in on_base["rows"]]
    if reported == "head":
        assert head_words == ["failed"] * 4 and base_words == ["waiting"]
    else:
        assert head_words == ["waiting"] * 4 and base_words == ["verified"]


RETRY = {**HEAD_LIVE, "lane_no": 3, "attempt": 2, "lane": ["e" * 16, "f" * 16]}
RETRY_STREAM = "/api/jobs/" + "e" * 16 + "f" * 16 + "/stream"
RETRIED = {**LIVE_RUN, "lanes": [{**HEAD_LIVE, "state": "dropped"}, BASE_LIVE, RETRY]}


@needs_node
def test_a_retried_slice_shows_only_its_latest_attempt(tmp_path: Path) -> None:
    (run,) = _lane(tmp_path, [LOOK], detail=RETRIED, start=RUN)
    assert run["sources"] == [[RETRY_STREAM, 0]]
    assert RUN + "&lane=3" in run["pages"] and RUN + "&lane=2" in run["pages"]
    assert RUN + "&lane=1" not in run["pages"] and "dropped" not in run["view"]
    (lane,) = _lane(tmp_path / "lane", [LOOK], detail=RETRIED, start=RUN + "&lane=2")
    assert "qa 1 verdicts" in lane["view"] and lane["back"] == RUN and "lane 2 of 2" in lane["view"]
    assert RUN + "&lane=3" in lane["pages"] and RUN + "&lane=1" not in lane["pages"]


@needs_node
@pytest.mark.parametrize("status", [502, 0], ids=["bad-gateway", "offline"])
def test_a_failed_run_poll_keeps_the_embedded_lane_its_selection_and_stream(tmp_path: Path, status: int) -> None:
    actions = [*_checked("qa-1", "qa-2"), ["click", UNSELECTED], LOOK, ["poll", {}], LOOK, ["poll", {}], LOOK]
    picked, failed, recovered = _lane(tmp_path, actions, detail=[LIVE_RUN, {"status": status}, LIVE_RUN], start=RUN)
    assert picked["selected"] == "qa-1"
    for strip in (failed, recovered):
        assert strip["selected"] == "qa-1" and strip["sources"] == [[STREAM, 1]]
        assert "Could not load" not in strip["view"] and strip["heading"] == "2 of 4 scenarios checked"
        assert strip["rereads"] == 1
    assert recovered["asks"].count(DETAIL) == 3


@needs_node
def test_a_missing_run_detail_closes_the_embedded_lane(tmp_path: Path) -> None:
    opened, gone = _lane(tmp_path, [LOOK, ["poll", {}], LOOK], detail=[LIVE_RUN, {"status": 404}], start=RUN)
    assert opened["sources"] == [[STREAM, 0]]
    assert gone["sources"] == [[STREAM, 2]] and "This run's detail was not found." in gone["view"]
    assert gone["rereads"] == 0 and "scenarios checked" not in gone["view"]


@needs_node
def test_signing_out_of_the_run_view_closes_the_embedded_lane_and_stops_reads(tmp_path: Path) -> None:
    actions = [_end(1, "qa-1"), ["click", {"button": "Sign out"}], ["settle", None], ["poll", {}], LOOK]
    (out,) = _lane(tmp_path, actions, detail=LIVE_RUN, start=RUN)
    assert out["sources"] == [[STREAM, 2]] and out["rereads"] == 0 and out["asks"].count(DETAIL) == 1
    assert "Sign in to read this run's detail." in out["view"] and "scenarios checked" not in out["view"]


@needs_node
def test_without_replay_the_embedded_lane_opens_no_stream(tmp_path: Path) -> None:
    (run,) = _lane(tmp_path, [["poll", {}], LOOK], NO_REPLAY, LIVE_RUN, start=RUN)
    assert run["sources"] == [] and not any(url.startswith("/api/jobs/") for url in run["asks"])
    assert "Playback is not available" in run["view"] and "Back to qa" not in run["view"]
    assert [row[-1] for row in run["rows"]] == ["waiting"] * 4


@needs_node
def test_without_qa_detail_the_run_view_stays_a_summary(tmp_path: Path) -> None:
    session = {"status": 200, "body": {**QA_SESSION["body"], "qa_detail": False}}
    (run,) = _lane(tmp_path, [["poll", {}], LOOK], session, LIVE_RUN, start=RUN)
    assert run["sources"] == [] and DETAIL not in run["asks"] and "Summary only." in run["view"]


@needs_node
def test_active_run_settles_in_place_to_the_report_and_closes_the_stream(tmp_path: Path) -> None:
    actions = [*_checked("qa-1", "qa-2", "qa-3"), LOOK, ["poll", {}], LOOK, ["poll", {}], LOOK]
    live, polled, settled = _lane(tmp_path, actions, detail=[LIVE_RUN, LIVE_RUN, PASSED], start=RUN)
    assert live["heading"] == "3 of 4 scenarios checked" and polled["sources"] == [[STREAM, 1]]
    assert settled["hash"] == RUN and settled["sources"] == [[STREAM, 2]] and settled["rereads"] == 0
    assert "PASS" in settled["view"] and "All 4 scenarios verified." in settled["view"]
    assert [row[-1] for row in settled["rows"]] == ["verified"] * 4 + ["not run live"]
    assert settled["proof"] is not None and settled["selected"] == "qa-1"
    assert RUN + "&lane=1" in settled["pages"], "the replay link stays on the report"


@needs_node
def test_a_run_cancelled_before_it_reported_settles_to_the_terminal_fallback(tmp_path: Path) -> None:
    cancelled = {**LIVE_RUN, "state": "cancelled", "reason": "job-cancelled",
                 "lanes": [{**lane, "state": "cancelled"} for lane in LIVE_RUN["lanes"]]}
    live, ended = _lane(tmp_path, [LOOK, ["poll", {}], LOOK], detail=[LIVE_RUN, cancelled], start=RUN)
    assert live["sources"] == [[STREAM, 0]]
    assert ended["sources"] == [[STREAM, 2]] and ended["rereads"] == 0
    assert "The QA job was cancelled before it reported." in ended["view"] and ended["rows"] == []


@needs_node
@pytest.mark.parametrize("feed", ["replay", "checkpoints"])
@pytest.mark.parametrize(("verdict", "tone"), [
    ("BLOCKED", "warn"), ("FAIL", "bad"), ("PASS", "ok"), ("PARTIAL", "muted"), (None, None),
])
def test_report_delivery_is_neutral_and_only_the_run_verdict_can_signal_success(
    tmp_path: Path, feed: str, verdict: str | None, tone: str | None,
) -> None:
    lane = {**LANE, "state": "reported", "feed": feed}
    detail = {**REPLAY, "state": "reported" if verdict else "running", "verdict": verdict, "lanes": [lane]}
    (shown,) = _lane(tmp_path, [LOOK], detail=detail)
    facts = shown["laneFacts"]
    assert "REPORTED" in facts
    assert "#9ece6a" not in shown["laneStrip"] and "data-done" not in shown["laneStrip"]
    if verdict:
        assert f"QA {verdict}" in facts and f"chip {tone}" in facts
    if verdict != "PASS":
        assert "chip ok" not in facts


@needs_node
def test_a_stream_closed_by_a_sign_out_elsewhere_asks_for_a_sign_in(tmp_path: Path) -> None:
    session = [QA_SESSION, {"status": 200, "body": {"signed_in": False, "qa_detail": True}}]
    (closed,) = _lane(tmp_path, [["message", {"kind": "assistant", "seq": 1, "text": "Checking Next."}],
                                 ["streamfail", None], ["settle", None], LOOK], session=session, detail=LIVE_LANE)
    assert "Sign in to watch this lane." in closed["view"] and "Playback problem" not in closed["view"]


CLOUD = {**LANE, "runner": "claude-cloud", "state": "running", "agent_url": "https://claude.ai/code/session_1"}
CLOUD_RUN = {**LIVE_RUN, "lanes": [CLOUD]}
JUMP = {"button": "qa-1"}


def _checkpoint(seq: int, scenario: str) -> list:
    return ["message", {"kind": "browser", "seq": seq, "ts": 1800000000 + seq, "frame_id": f"{seq:06d}", "url": "",
                        "action": "checkpoint", "key_moment": True, "scenario": scenario}]


@needs_node
def test_a_full_stream_cloud_lane_renders_the_same_replay_as_a_local_lane(tmp_path: Path) -> None:
    actions = [["message", {"kind": "assistant", "seq": 1, "text": "Checking Next."}], _frame(2, "navigate"),
               _end(3, "s-1"), _checkpoint(4, "s-1"), LOOK, ["end", None], LOOK]
    seen = {}
    for name, lane in (("local", {**CLOUD, "runner": "local-docker", "agent_url": None}), ("cloud", CLOUD)):
        (tmp_path / name).mkdir()
        seen[name] = _lane(tmp_path / name, actions, detail={**CLOUD_RUN, "lanes": [lane]})
    for local, cloud in zip(seen["local"], seen["cloud"], strict=True):
        for part in ("stage", "shots", "ticks", "range", "heading", "sources"):
            assert cloud[part] == local[part]
        assert cloud["view"].replace("claude-cloud", "local-docker").replace("Open cloud session ↗", "") == local["view"]
        assert cloud["pages"].count(CLOUD["agent_url"]) == 2
        assert "Open cloud session" not in local["view"]
        assert RUN + "&lane=1&job=" + JOB.rsplit("/", 1)[1] in cloud["pages"]


@needs_node
def test_a_cloud_lane_before_its_first_frame_then_plans_and_shows_its_checkpoint(tmp_path: Path) -> None:
    waiting = {**CLOUD_RUN, "lanes": [{**CLOUD, "has_browser": False}]}
    before, checked, jumped = _lane(tmp_path, [
        LOOK, _end(1, "s-1"), _checkpoint(2, "s-1"), _frame(3, "navigate"), LOOK, ["click", JUMP], LOOK,
    ], detail=waiting)
    assert before["range"] is None and "0 of 4" not in before["view"] and "Plan" in before["view"]
    assert "scenarios checked" not in before["view"] and "Open cloud session ↗" in before["view"]
    assert checked["heading"] == "qa-1" + GRADED["scenarios"][0]["pass_test"] and "1 of 4 done" in checked["view"]
    assert FRAMES + "000002.jpg" in checked["shots"] and checked["ticks"] == ["qa-1", "checkpoint", "navigate"]
    assert FRAMES + "000003.jpg" in checked["stage"]
    assert FRAMES + "000002.jpg" in jumped["stage"]


@needs_node
def test_a_late_checkpoint_belongs_to_its_own_scenario_not_the_running_one(tmp_path: Path) -> None:
    (lane,) = _lane(tmp_path, [
        ["message", {"kind": "scenario", "seq": 1, "id": "s-2", "phase": "start"}], _end(2, "s-1"),
        _checkpoint(3, "s-1"), _frame(4, "navigate"), LOOK,
    ], detail=CLOUD_RUN)
    assert lane["ticks"] == ["qa-1", "checkpoint", "qa-2", "navigate"]
    assert lane["heading"] == "qa-2" + GRADED["scenarios"][1]["pass_test"]


@needs_node
def test_a_cloud_replay_refuses_a_session_link_that_is_not_https(tmp_path: Path) -> None:
    (lane,) = _lane(tmp_path, [LOOK], detail={**CLOUD_RUN, "lanes": [{**CLOUD, "agent_url": "http://claude.ai/x"}]})
    assert "Open cloud session" not in lane["view"] and "http://claude.ai/x" not in lane["pages"]


@needs_node
def test_a_reported_cloud_lane_replays_and_opens_its_transcript(tmp_path: Path) -> None:
    href = RUN + "&lane=1&job=" + JOB.rsplit("/", 1)[1]
    replay, run = _lane(tmp_path, [
        _end(1, "s-1"), _checkpoint(2, "s-1"), ["end", None], LOOK, ["hashchange", href], ["settle", None], LOOK,
    ], detail={**REPLAY, "lanes": [{**CLOUD, "state": "reported"}]})
    assert "REPORTED" in replay["view"] and FRAMES + "000002.jpg" in replay["stage"]
    assert href in replay["pages"] and run["sources"] == [[STREAM, 2], [STREAM, 0]]


@needs_node
def test_a_legacy_cloud_lane_keeps_its_checkpoint_table(tmp_path: Path) -> None:
    (lane,) = _lane(tmp_path, [_end(1, "s-1"), _checkpoint(2, "s-1"), LOOK],
                    detail={**CLOUD_RUN, "lanes": [{**CLOUD, "feed": "checkpoints"}]})
    assert lane["heading"] == "1 of 4 scenarios checked" and lane["range"] is None
    assert [row[-1] for row in lane["rows"]] == ["verified", "waiting", "waiting", "waiting"]
