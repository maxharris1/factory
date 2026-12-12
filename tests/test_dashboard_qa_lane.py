from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_qa_run import GRADED, HARNESS, QA_SESSION, RUN_ID
from tests.test_dashboard_run_view import NO_SESSION, SIGN_IN
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_IDS, _live_snapshot, _patched
from tests.test_dashboard_ticket_view import HASH, LOOK, QA_RUN, _with_ids

RUN = HASH + "&qa=" + RUN_ID
DETAIL = "/api/qa/runs/" + RUN_ID
LANE = {**GRADED["lanes"][0], "lane": ["a" * 16, "b" * 16], "runner": "local-docker", "commit_short": "123abcd",
        "feed": "replay", "elapsed_seconds": 41}
STREAM = "/api/jobs/" + "".join(LANE["lane"]) + "/stream"
REPLAY = {**GRADED, "lanes": [LANE]}
LANE_HARNESS = _patched(HARNESS, [
    ("  setAttribute(k, v) {", "  set src(v) { this.setAttribute('src', v); }\n"
     "  setAttribute(k, v) { if (k === 'src') asks.push(String(v));"),
    ("        view: host ? host.textContent : null, asks: asks.slice(),",
     "        view: host.textContent, asks: asks.slice(), sources: sources.map(s => [s.url, s.readyState]),\n"
     "        heading: (find(host, n => n.tagName === 'h2') || {}).textContent,"),
    ("    } else if (kind === 'strip') {",
     "    } else if (kind === 'message') {\n"
     "      const s = source(-1); s.readyState = 1; s.emit('message', {data: JSON.stringify(arg)});\n"
     "    } else if (kind === 'end') {\n"
     "      source(-1).emit('end', {});\n"
     "    } else if (kind === 'strip') {"),
])


def _lane(tmp_path: Path, actions: list, session: dict = QA_SESSION, detail: dict | list[dict] = REPLAY) -> list[dict]:
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    records = json.loads(tickets_json(snapshot))
    records["tickets"][RUNNING]["qa"] = [QA_RUN]
    reads = detail if isinstance(detail, list) else [detail]
    api = {"/api/session": session, DETAIL: [{"status": 200, "body": d} for d in reads]}
    out = run_harness(tmp_path, LANE_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, RUN + "&lane=1", json.dumps(records), api)
    strips = [step["strip"] for step in out["steps"] if "strip" in step]
    assert all(not s["errors"] for s in strips), strips
    return strips


@needs_node
@pytest.mark.parametrize(("session", "notice"), [
    ({"status": 200, "body": {"signed_in": False, "qa_detail": True}}, SIGN_IN + "Sign in with GitHub"),
    ({"status": 404, "body": {}}, NO_SESSION),
    ({"status": 200, "body": {**QA_SESSION["body"], "replay": False}}, "Read-only view."),
    ({"status": 200, "body": {**QA_SESSION["body"], "qa_detail": False}}, "Read-only view."),
], ids=["signed-out", "no-session", "no-replay", "no-detail"])
def test_signed_out_lane_shows_the_notice_and_asks_for_no_stream_or_frame(
    tmp_path: Path, session: dict, notice: str,
) -> None:
    (lane,) = _lane(tmp_path, [["poll", {}], LOOK], session)
    assert notice in lane["view"]
    assert lane["sources"] == []
    assert not [url for url in lane["asks"] if "/stream" in url or "/browser/frames/" in url or url == DETAIL]


@needs_node
def test_five_polls_keep_one_event_source_and_leaving_the_lane_closes_it(tmp_path: Path) -> None:
    live = {**REPLAY, "state": "running", "lanes": [{**LANE, "state": "running"}]}
    actions = [LOOK, ["message", {"kind": "assistant", "seq": 1, "text": "Checking Next."}]]
    actions += [["poll", {}], LOOK] * 5
    actions += [["hashchange", RUN], ["settle", None], LOOK]
    first, *polls, left = _lane(tmp_path, actions, detail=live)
    assert first["sources"] == [[STREAM, 0]]
    assert len(polls) == 5 and all(s["sources"] == [[STREAM, 1]] for s in polls)
    assert polls[-1]["asks"].count(DETAIL) == 6
    assert polls[-1]["view"].count("Checking Next.") == 1
    assert left["sources"] == [[STREAM, 2]] and "No verdicts yet." in left["view"]


@needs_node
def test_scenario_and_words_follow_the_stream_and_end_keeps_the_replay(tmp_path: Path) -> None:
    actions = [["message", {"kind": "scenario", "seq": 1, "id": "qa-2", "phase": "start"}],
               ["message", {"kind": "assistant", "seq": 2, "text": "Checking Next."}],
               ["message", {"kind": "thinking", "seq": 3, "text": "Hidden thought"}], LOOK,
               ["end", None], ["poll", {}], LOOK]
    lane, ended = _lane(tmp_path, actions)
    assert "head 123abcd" in lane["view"] and "local-docker" in lane["view"] and "REPORTED" in lane["view"]
    assert "qa-2" in lane["heading"] and "Passes when " + GRADED["scenarios"][1]["pass_test"] in lane["heading"]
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
def test_signing_out_closes_the_lane_and_stops_detail_reads(tmp_path: Path) -> None:
    actions = [["message", {"kind": "assistant", "seq": 1, "text": "Checking Next."}],
               ["click", {"button": "Sign out"}], ["settle", None], ["poll", {}], LOOK]
    (out,) = _lane(tmp_path, actions, detail={**REPLAY, "state": "running"})
    assert SIGN_IN in out["view"] and "Checking Next." not in out["view"]
    assert out["sources"] == [[STREAM, 2]] and out["asks"].count(DETAIL) == 1


@needs_node
def test_a_lane_can_gain_and_lose_its_stream_between_detail_reads(tmp_path: Path) -> None:
    waiting = {**REPLAY, "state": "running", "lanes": [{**LANE, "has_stream": False}]}
    live = {**REPLAY, "state": "running"}
    before, opened, gone, back = _lane(tmp_path, [LOOK] + [["poll", {}], LOOK] * 3,
                                       detail=[waiting, live, waiting, REPLAY])
    assert before["sources"] == [] and opened["sources"] == [[STREAM, 0]]
    assert gone["sources"] == [[STREAM, 2]]
    assert back["sources"] == [[STREAM, 2], [STREAM, 0]] and "Plan" in back["view"]
