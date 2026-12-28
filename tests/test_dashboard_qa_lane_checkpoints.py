from __future__ import annotations

from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_qa_lane import FRAMES, LANE, REPLAY, RUN, STREAM, _frame, _lane
from tests.test_dashboard_ticket_view import LOOK
from tests.test_qa_cloud import lane_id, replay_root, stream_records
from lib.qa_cloud import checkpoint_keys
from tests.test_qa_cloud_checkpoints import checkpoint_lab, live_key, note, png

SESSION = "https://cursor.com/agents?id=bc-1"
CLOUD = {**LANE, "runner": "claude-cloud", "state": "running", "feed": "checkpoints", "agent_url": SESSION,
         "scenarios": ["qa-1", "qa-2", "qa-3", "qa-4"]}
RUNNING = {**REPLAY, "state": "running"}

__all__ = ["replay_root"]


def _end(seq: int, scenario: str, result: str) -> list:
    return ["message", {"kind": "scenario", "seq": seq, "id": scenario, "phase": "end", "result": result}]


def _checkpoint(seq: int, scenario: str) -> list:
    return ["message", {"kind": "browser", "seq": seq, "ts": 1800000000 + seq, "frame_id": f"{seq:06d}",
                        "url": "", "action": "checkpoint", "key_moment": True, "scenario": scenario}]


@needs_node
def test_no_checkpoint_yet(tmp_path: Path) -> None:
    waiting = {**CLOUD, "has_stream": False, "has_browser": False, "elapsed_seconds": 75}
    (lane,) = _lane(tmp_path, [LOOK], detail={**RUNNING, "lanes": [waiting]})
    assert lane["heading"] == "No scenario result observed yet."
    assert "No lane stream yet." in lane["view"] and lane["back"] == RUN
    assert "Starting" not in lane["view"] and "checking" not in lane["view"]
    assert [row[0] for row in lane["rows"]] == ["qa-1", "qa-2", "qa-3", "qa-4"]
    assert [row[-1] for row in lane["rows"]] == ["waiting"] * 4
    assert "RUNNING" in lane["view"] and "claude-cloud · 1m 15s in" in lane["view"]
    assert "Open cloud session ↗" in lane["view"] and SESSION in lane["pages"]
    assert lane["sources"] == [] and lane["range"] is None


@needs_node
def test_feed_picks_the_view(tmp_path: Path) -> None:
    actions = [_end(1, "s-1", "verified"), _checkpoint(2, "s-1"), _end(3, "s-2", "failed"), _checkpoint(4, "s-2")]
    actions += [LOOK]
    (tmp_path / "replay").mkdir()
    (replay,) = _lane(tmp_path / "replay", [_frame(1, "navigate"), LOOK])
    (cloud,) = _lane(tmp_path, actions, detail={**RUNNING, "lanes": [CLOUD]})
    assert replay["range"] is not None and replay.get("stage") is not None
    assert cloud["sources"] == [[STREAM, 1]]
    assert cloud["range"] is None and cloud.get("ticks") is None and cloud.get("stage") is None
    assert "LIVE" not in cloud["view"] and "Scrubbing" not in cloud["view"]
    assert cloud["heading"] == "2 of 4 scenarios checked1 failed"
    assert [row[-1] for row in cloud["rows"]] == ["verified", "failed", "waiting", "waiting"]


@needs_node
def test_a_lane_whose_feed_changes_swaps_the_view(tmp_path: Path) -> None:
    replay, cloud = _lane(tmp_path, [LOOK, ["poll", {}], LOOK], detail=[RUNNING, {**RUNNING, "lanes": [CLOUD]}])
    assert replay["sources"] == [[STREAM, 0]] and "Plan" in replay["view"]
    assert cloud["sources"] == [[STREAM, 2], [STREAM, 0]] and "Plan" not in cloud["view"]
    assert cloud["heading"] == "No scenario result observed yet."


@needs_node
def test_a_lane_that_times_out_before_a_stream_keeps_its_reason(tmp_path: Path) -> None:
    silent = {**CLOUD, "has_stream": False, "has_browser": False}
    over = {**silent, "state": "timed-out", "reason": "no-result-in-time"}
    detail = [{**RUNNING, "lanes": [silent]}, {**RUNNING, "lanes": [over]}]
    running, ended = _lane(tmp_path, [LOOK, ["poll", {}], LOOK], detail=detail)
    assert running["heading"] == "No scenario result observed yet."
    assert "No lane stream yet." in running["view"]
    assert "TIMED-OUT" in ended["view"] and "no-result-in-time" in ended["view"]
    assert "Starting the app" not in ended["view"] and "Open cloud session ↗" in ended["view"]


@needs_node
def test_a_lane_that_times_out_with_a_stream_keeps_its_reason(tmp_path: Path) -> None:
    over = {**CLOUD, "state": "timed-out", "reason": "no-result-in-time"}
    (lane,) = _lane(tmp_path, [_checkpoint(1, "s-1"), LOOK], detail={**RUNNING, "lanes": [over]})
    assert "Starting the app" not in lane["view"] and "no-result-in-time" in lane["view"]
    assert lane["heading"] == "No scenario result observed. The lane timed-out."
    assert [row[-1] for row in lane["rows"]] == ["waiting"] * 4


@needs_node
def test_a_reported_lane_counts_its_reported_results(tmp_path: Path) -> None:
    done = {**CLOUD, "state": "reported", "scenarios": ["qa-1", "qa-2"]}
    rows = [{"id": "qa-1", "result": "verified"}, {"id": "qa-2", "result": "failed"}]
    (lane,) = _lane(tmp_path, [_checkpoint(1, "s-1"), LOOK], detail={**REPLAY, "lanes": [done], "scenarios": rows})
    assert lane["heading"] == "2 of 2 scenarios checked1 failed"
    assert [row[-1] for row in lane["rows"]] == ["verified", "failed"]


NOW = 1800000003
LIVE = {**RUNNING, "lanes": [CLOUD]}


def _ran(seq: int, scenario: str, result: str, note: str, age: int, image: bool = True) -> list:
    ts = NOW - age
    out = [["message", {"kind": "scenario", "seq": seq, "ts": ts, "id": scenario, "phase": "end", "result": result}]]
    if image:
        out.append(["message", {**_checkpoint(seq + 1, scenario)[1], "ts": ts}])
    return out + [["message", {"kind": "assistant", "seq": seq + 2, "ts": ts, "text": note, "scenario": scenario}]]


@needs_node
def test_a_stream_that_fails_before_any_record_shows_a_playback_problem(tmp_path: Path) -> None:
    actions = [LOOK, ["streamfail", None], ["settle", None], LOOK, ["poll", {}], LOOK]
    actions += _ran(1, "s-1", "verified", "Pressed Next.", 60) + _ran(4, "s-2", "failed", "Next stayed on.", 30) + [LOOK]
    connecting, failed, retry, restored = _lane(tmp_path, actions, detail=LIVE)
    for lane in (connecting, failed):
        assert "RUNNING" in lane["view"] and "claude-cloud" in lane["view"] and SESSION in lane["pages"]
        assert "Starting" not in lane["view"] and "checking" not in lane["view"]
        assert [row[-1] for row in lane["rows"]] == ["waiting"] * 4
        assert not any(url.startswith(FRAMES) for url in lane["asks"])
    assert "Playback problem" in failed["view"] and failed["back"] == RUN
    assert retry["sources"] == [[STREAM, 2], [STREAM, 0]]
    assert "Playback problem" not in restored["view"] and restored["heading"] == "2 of 4 scenarios checked1 failed"
    assert restored["selected"] == "qa-2" and FRAMES + "000005.jpg" in restored["asks"]


@needs_node
def test_checkpoints_fill_in_live_and_the_newest_is_selected(tmp_path: Path) -> None:
    actions = _ran(1, "s-1", "verified", "Pressed Next on page 1.", 240)
    actions += _ran(4, "s-2", "failed", "Next stayed enabled on page 3.", 40) + [LOOK]
    actions += _ran(7, "s-3", "verified", "The right arrow turned the page.", 0) + [LOOK]
    two, three = _lane(tmp_path, actions, detail=LIVE)
    assert two["heading"] == "2 of 4 scenarios checked1 failed"
    assert [(row[0], row[2], row[-1]) for row in two["rows"]] == [
        ("qa-1", "Pressed Next on page 1.screenshot · 4m 00s ago", "verified"),
        ("qa-2", "Next stayed enabled on page 3.screenshot · 40s ago", "failed"),
        ("qa-3", "", "waiting"),
        ("qa-4", "", "waiting"),
    ]
    assert "RUNNING" in two["view"]
    assert two["selected"] == "qa-2"
    assert "qa-2 · after it ran40s ago" in two["view"]
    assert two["asks"][-1] == FRAMES + "000005.jpg"
    assert "shouldOn the last page, Next is disabled" in two["view"]
    assert "video, trace, test outputwhen the lane reports" in two["view"]
    assert three["heading"] == "3 of 4 scenarios checked1 failed"
    assert [row[-1] for row in three["rows"]] == ["verified", "failed", "verified", "waiting"]
    assert three["rows"][3][2] == ""
    assert three["selected"] == "qa-3" and three["asks"][-1] == FRAMES + "000008.jpg"


@needs_node
def test_out_of_order_and_duplicate_checkpoints_leave_other_targets_waiting(tmp_path: Path) -> None:
    lane = {**CLOUD, "scenarios": ["qa-1", "qa-3", "qa-4"]}
    actions = [LOOK] + _ran(1, "s-4", "verified", "Last target.", 60) + [LOOK]
    actions += _ran(4, "s-1", "failed", "First target.", 30) + [LOOK]
    actions += _ran(7, "s-4", "verified", "Last target.", 60) + [LOOK]
    empty, last, both, duplicate = _lane(tmp_path, actions, detail={**RUNNING, "lanes": [lane]})
    assert [row[2:] for row in empty["rows"]] == [["", "waiting"]] * 3
    assert last["heading"] == "1 of 3 scenarios checked"
    assert [row[2:] for row in last["rows"][:2]] == [["", "waiting"]] * 2
    assert last["selected"] == "qa-4"
    for view in (both, duplicate):
        assert view["heading"] == "2 of 3 scenarios checked1 failed"
        assert [(row[0], row[-1]) for row in view["rows"]] == [
            ("qa-1", "failed"), ("qa-3", "waiting"), ("qa-4", "verified"),
        ]
        assert view["rows"][1][2] == "" and view["selected"] == "qa-1"


@needs_node
def test_a_picked_checkpoint_holds_as_new_ones_arrive(tmp_path: Path) -> None:
    actions = _ran(1, "s-1", "verified", "Pressed Next.", 240) + _ran(4, "s-2", "failed", "Next stayed on.", 40)
    actions += [["click", {"attr": {"aria-selected": "false"}}], LOOK]
    actions += _ran(7, "s-3", "verified", "Arrow works.", 0) + [LOOK]
    picked, held = _lane(tmp_path, actions, detail=LIVE)
    assert picked["selected"] == "qa-1" and "qa-1 · after it ran4m 00s ago" in picked["view"]
    assert held["selected"] == "qa-1" and "3 of 4 scenarios checked" in held["heading"]


@needs_node
def test_checkpoint_without_image(tmp_path: Path) -> None:
    actions = _ran(1, "s-1", "inconclusive", "The page never loaded.", 30, image=False) + [LOOK]
    actions += [_checkpoint(10, "s-1"), LOOK]
    bare, late = _lane(tmp_path, actions, detail=LIVE)
    assert "No screenshot for this checkpoint" in bare["view"]
    assert "The page never loaded." in bare["view"] and "qa-1 · after it ran" in bare["view"]
    assert [row[-1] for row in bare["rows"]] == ["inconclusive", "waiting", "waiting", "waiting"]
    assert not [url for url in bare["asks"] if "/browser/frames/" in url]
    assert "No screenshot for this checkpoint" not in late["view"] and FRAMES + "000010.jpg" in late["asks"]


@needs_node
def test_words_beyond_the_notes_and_a_reported_lane(tmp_path: Path) -> None:
    done = {**CLOUD, "state": "reported"}
    actions = [["message", {"kind": "assistant", "seq": 1, "text": "Opening the app."}]]
    actions += _ran(2, "s-1", "verified", "Pressed Next.", 60) + [LOOK]
    (lane,) = _lane(tmp_path, actions, detail={**REPLAY, "lanes": [done]})
    assert "In its own words" in lane["view"] and "Opening the app." in lane["view"]
    assert lane["view"].count("Pressed Next.") == 1
    assert "This lane has reported." in lane["view"] and RUN in lane["pages"]
    assert "checking" not in [row[-1] for row in lane["rows"]]


SHOTS = {"qa-1": png(2, 2), "qa-2": png(3, 3)}


def _upload(lab, *stems: str) -> None:
    for stem in stems:
        if stem.endswith(".png"):
            lab.storage.objects[live_key(stem)] = SHOTS[stem[:-4]]
        else:
            sid = stem[:-5]
            lab.storage.objects[live_key(stem)] = note(sid, f"{sid} note", "failed" if sid == "qa-2" else "verified")


ORDERS = {
    "notes-then-one-image": [(["qa-1.json", "qa-2.json"], 2), (["qa-1.png"], 1)],
    "notes-then-both-images": [(["qa-1.json", "qa-2.json"], 2), (["qa-1.png", "qa-2.png"], 1)],
    "images-before-notes": [(["qa-1.png", "qa-2.png"], 2), (["qa-1.json", "qa-2.json"], 2)],
}


@needs_node
@pytest.mark.parametrize("order", ORDERS)
def test_each_checkpoint_shows_its_own_screenshot_whatever_the_upload_order(
    tmp_path: Path, replay_root: Path, order: str,
) -> None:
    lab = checkpoint_lab(tmp_path / "lab", replay_root, activity=False, ids=4)
    uploaded = set()
    for stems, ticks in ORDERS[order]:
        _upload(lab, *stems)
        uploaded |= {stem[:-4] for stem in stems if stem.endswith(".png")}
        lab.tick(ticks)
    frames = replay_root / "qa" / lane_id(lab) / "browser" / "frames"
    actions = [["message", record] for record in stream_records(replay_root, lab)]
    actions += [LOOK, ["click", {"attr": {"aria-selected": "false"}}], LOOK]
    (tmp_path / "view").mkdir()
    newest, first = _lane(tmp_path / "view", actions, detail=LIVE)

    assert [(row[0], "screenshot" in row[2]) for row in newest["rows"][:2]] == [
        (sid, sid in uploaded) for sid in ("qa-1", "qa-2")
    ]
    for strip, sid in ((newest, "qa-2"), (first, "qa-1")):
        assert strip["selected"] == sid and f"{sid} · after it ran" in strip["view"]
        shown = [url for url in strip["asks"] if url.startswith(FRAMES)]
        if sid in uploaded:
            assert (frames / shown[-1].removeprefix(FRAMES)).read_bytes() == SHOTS[sid]
        else:
            assert "No screenshot for this checkpoint" in strip["view"]


@needs_node
def test_checkpoints_streamed_before_records_named_their_scenario_keep_their_screenshots_and_notes(
    tmp_path: Path, replay_root: Path,
) -> None:
    lab = checkpoint_lab(tmp_path / "lab", replay_root, activity=False, ids=4)
    _upload(lab, "qa-1.json", "qa-1.png", "qa-2.json", "qa-2.png")
    lab.tick()
    old = [{key: value for key, value in record.items() if key != "scenario"}
           for record in stream_records(replay_root, lab)]
    lab.storage.objects[live_key("qa-3.png")] = png(4, 4)
    lab.storage.objects[live_key("qa-3.json")] = note("qa-3", "qa-3 note")
    lab.tick()
    new = stream_records(replay_root, lab)[len(old):]
    assert not [record for record in old if "scenario" in record]
    lane = {**CLOUD, "checkpoint_keys": checkpoint_keys(lane_id(lab), CLOUD["scenarios"])}
    actions = [["message", record] for record in old] + [LOOK, ["click", {"attr": {"aria-selected": "false"}}], LOOK]
    actions += [["message", record] for record in new] + [LOOK]
    (tmp_path / "view").mkdir()
    two, first, three = _lane(tmp_path / "view", actions, detail={**RUNNING, "lanes": [lane]})

    frames = replay_root / "qa" / lane_id(lab) / "browser" / "frames"
    shots = {**SHOTS, "qa-3": png(4, 4)}
    for strip, sid in ((two, "qa-2"), (first, "qa-1"), (three, "qa-1")):
        assert strip["selected"] == sid and f"{sid} · after it ran" in strip["view"]
        shown = [url for url in strip["asks"] if url.startswith(FRAMES)]
        assert (frames / shown[-1].removeprefix(FRAMES)).read_bytes() == shots[sid]
    assert [(row[0], row[2].startswith(f"{row[0]} note"), "screenshot · " in row[2]) for row in three["rows"][:3]] == [
        (sid, True, True) for sid in ("qa-1", "qa-2", "qa-3")
    ]
    assert [row[-1] for row in three["rows"]] == ["verified", "failed", "verified", "waiting"]
    assert "In its own words" not in three["view"]
