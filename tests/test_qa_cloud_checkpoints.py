from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from lib import telemetry
from lib.qa_lane_progress import Milestone
from lib.qa_storage import CHECKPOINT_IMAGE_CAP, StorageError, lane_prefix
from tests.qa_support import REPO
from tests.test_qa_cloud import (
    STREAM_SECRET,
    Activity,
    Lab,
    _assert_contiguous,
    _assert_reports_pass,
    _edits,
    _first_live_key,
    _heartbeat_body,
    _heartbeat_key,
    _heartbeat_record,
    _observation,
    _poll_at,
    _put_batch,
    _receipts,
    _replay_env,
    _said,
    _saved_startup,
    _settle_followers,
    lane_id,
    replay_root,
    stream_records,
    streaming_lab,
)

__all__ = ["replay_root"]

RUN_ID = "run-784-claude-cloud"


def png(width: int = 2, height: int = 2) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    rows = b"".join(b"\0" + b"\x80" * width * 3 for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def live_key(name: str) -> str:
    return lane_prefix(REPO, RUN_ID, 1) + "live/" + name


def note(sid: str, text: str, result: str = "verified") -> bytes:
    return json.dumps({"scenario": sid, "result": result, "note": text}).encode()


def checkpoint_lab(tmp_path: Path, root: Path, *, activity: bool = True, ids: int = 1) -> Lab:
    lab = streaming_lab(tmp_path, root, Activity())
    if not activity:
        del lab.fakes["claude-cloud"].activity
    lab.enqueue(ids=ids)
    lab.silent.add((0, 1))
    return lab


def checkpoint_events(root: Path, lab: Lab) -> list[dict]:
    return [r for r in stream_records(root, lab) if r["kind"] in ("scenario", "browser", "assistant")]


@pytest.mark.parametrize("roots", ["private", "shared"])
@pytest.mark.parametrize(("runner", "tool", "events"), [("claude-cloud", "Write", 4), ("cursor-cloud", "edit", 6)])
def test_full_stream_keeps_startup_heartbeat_checkpoints_and_one_seq(
    tmp_path: Path, replay_root: Path, runner: str, tool: str, events: int, roots: str,
) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(runner,))
    lab.worker.environ = _replay_env(replay_root, roots)
    lab.fakes[runner].activity = activity = Activity()
    lab.enqueue(ids=3, runner=runner)
    lab.silent.add((0, 1))
    lab.tick()
    [row] = lab.worker._lanes(f"run-784-{runner}")

    started = int(row.started_at) + 5
    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{started} started")
    activity.say("Opening settings.")
    receipts = _receipts(lab.launched()[0].brief)
    for offset, phase, milestone in [
        (30, "checkout-start", Milestone.CHECKOUT_STARTED),
        (60, "checkout", Milestone.CHECKOUT_DONE),
        (90, "boot", Milestone.BOOT_STARTED),
    ]:
        lab.storage.objects[_first_live_key(runner, f"startup/{phase}.json")] = json.dumps(receipts[phase]).encode()
        _poll_at(lab, row.started_at + offset)
        lab.worker.stream_activity()
        assert _saved_startup(lab, row).reached == milestone

    assert _saved_startup(lab, row).heartbeat_at == (started if runner == "claude-cloud" else None)
    if roots == "private":
        assert _observation(lab, row).counts["receipt"] > 0

    def checkpoint(n: int) -> None:
        lab.storage.objects[_first_live_key(runner, f"qa-{n}.png")] = png(n + 1)
        lab.storage.objects[_first_live_key(runner, f"qa-{n}.json")] = note(f"qa-{n}", f"checkpoint {n}")

    def counters() -> tuple:
        [(harness, count, calls, files, has_browser)] = lab.run.rows(
            f"SELECT harness, events, tool_calls, files_touched, has_browser FROM {telemetry.TABLE} WHERE job_id = ?",
            row.lane_id,
        )
        return harness, count, json.loads(calls), files, has_browser

    checkpoint(1)
    lab.tick()
    lab.worker.stream_activity()
    assert _saved_startup(lab, row).reached == Milestone.CHECKPOINT
    if roots == "shared":
        assert [r["text"] for r in stream_records(replay_root, lab) if r["kind"] == "assistant"] == [
            "Opening settings.", "checkpoint 1",
        ]

    first = [_said("Opening settings."), *_edits(runner, "t1")]
    _put_batch(lab, row, 1, *first)
    _settle_followers(lab)
    harness = runner.removesuffix("-cloud")
    has_browser = 1 if roots == "shared" else None
    after_handover = counters()
    assert after_handover == (harness, len(first), {tool: 1}, 1, has_browser)

    checkpoint(2)
    uploaded = int(lab.run.now[0])
    lab.storage.objects[_heartbeat_key(row)] = _heartbeat_body(row, f"{started} started", f"{uploaded} checkpoint ok")
    polls = activity.calls
    activity.say("Activity after handover.")
    lab.tick()
    lab.worker.stream_activity()
    if roots == "shared":
        assert activity.calls > polls
    assert counters() == after_handover
    assert _saved_startup(lab, row).heartbeat_at == (uploaded if runner == "claude-cloud" else None)
    read = _heartbeat_record(lab, row).last_read
    if roots == "private" and runner == "claude-cloud":
        assert read is not None and read.outcome == "valid"
    else:
        assert read is None

    _put_batch(lab, row, 1 + len(first), _said("two"), *_edits(runner, "t2"), batch=2)
    _settle_followers(lab)
    lab.tick()
    lab.worker.stream_activity()
    before_close = counters()
    assert before_close == (harness, events, {tool: 2}, 2, has_browser)

    checkpoint(3)
    _assert_reports_pass(lab)
    lab.worker.stream_activity()
    assert _saved_startup(lab, row).reached == Milestone.BUNDLE
    assert counters() == before_close

    records = stream_records(replay_root, lab)
    _assert_contiguous(records)
    assert sum(r["kind"] == "tool_start" for r in records) == 2
    messages = [(r.get("scenario"), r["text"]) for r in records if r["kind"] == "assistant"]
    scenarios = [r["id"] for r in records if r["kind"] == "scenario"]
    frames = [r for r in records if r["kind"] == "browser"]
    browser = replay_root / "qa" / row.lane_id / "browser"
    if roots == "private":
        assert messages == [(None, "Opening settings."), (None, "two")]
        assert scenarios == frames == []
        assert not list((browser / "frames").glob("*"))
        return

    assert messages == [
        (None, "Opening settings."), ("s-1", "checkpoint 1"), ("s-2", "checkpoint 2"),
        (None, "two"), ("s-3", "checkpoint 3"),
    ]
    assert scenarios == ["s-1", "s-2", "s-3"]
    assert [r["scenario"] for r in frames] == scenarios
    frame_ids = [r["frame_id"] for r in frames]
    timeline = (browser / "timeline.jsonl").read_text().splitlines()
    assert [json.loads(line)["frame_id"] for line in timeline] == frame_ids
    assert len(list((browser / "frames").glob("*.jpg"))) == 3
    for n, frame_id in enumerate(frame_ids, 1):
        image = lab.storage.objects[_first_live_key(runner, f"qa-{n}.png")]
        assert (browser / "frames" / f"{frame_id}.jpg").read_bytes() == image


@pytest.mark.parametrize("activity", [True, False], ids=["activity", "checkpoints-only"])
@pytest.mark.parametrize("stem", ["qa-1", "s-1"])
def test_one_poll_turns_a_checkpoint_pair_into_scenario_browser_and_assistant_events(
    tmp_path: Path, replay_root: Path, activity: bool, stem: str,
) -> None:
    lab = checkpoint_lab(tmp_path, replay_root, activity=activity)
    image = png()
    lab.storage.objects[live_key(f"{stem}.png")] = image
    lab.storage.objects[live_key(f"{stem}.json")] = note(stem, "the title shows")
    lab.tick()

    events = checkpoint_events(replay_root, lab)
    assert sorted(r["kind"] for r in events) == ["assistant", "browser", "scenario"]
    by_kind = {r["kind"]: r for r in events}
    assert (by_kind["scenario"]["id"], by_kind["scenario"]["phase"], by_kind["scenario"]["result"]) == (
        "s-1", "end", "verified",
    )
    assert (by_kind["browser"]["action"], by_kind["browser"]["key_moment"]) == ("checkpoint", True)
    assert (by_kind["browser"]["scenario"], by_kind["assistant"]["scenario"]) == ("s-1", "s-1")
    assert by_kind["assistant"]["text"] == "the title shows"
    browser = replay_root / "qa" / lane_id(lab) / "browser"
    frame_id = by_kind["browser"]["frame_id"]
    assert (browser / "frames" / f"{frame_id}.jpg").read_bytes() == image
    timeline = [json.loads(line) for line in (browser / "timeline.jsonl").read_text().splitlines()]
    assert [entry["frame_id"] for entry in timeline] == [frame_id]


def test_a_bad_image_is_skipped_with_a_warning_and_stray_keys_are_ignored(tmp_path: Path, replay_root: Path) -> None:
    lab = checkpoint_lab(tmp_path, replay_root, ids=2)
    lab.storage.objects[live_key("qa-2.png")] = b"not a png"
    lab.storage.objects[live_key("qa-2.json")] = note("qa-2", "the list is empty", "failed")
    lab.storage.objects[live_key("../x.png")] = png()
    lab.storage.objects[live_key("other.json")] = note("qa-2", "stray")
    lab.tick()

    events = checkpoint_events(replay_root, lab)
    assert [(r["kind"], r.get("id") if r["kind"] == "scenario" else r.get("text")) for r in events] == [
        ("scenario", "s-2"), ("assistant", "the list is empty"),
    ]
    assert [line for line in lab.logs if "checkpoint image for s-2 skipped" in line] == [
        f"qa lane 1 of {RUN_ID}: checkpoint image for s-2 skipped (not a PNG)"
    ]
    assert live_key("../x.png") not in lab.storage.fetched
    assert live_key("other.json") not in lab.storage.fetched


def test_an_oversize_image_is_retried_once_then_skipped_while_the_note_is_emitted(
    tmp_path: Path, replay_root: Path,
) -> None:
    lab = checkpoint_lab(tmp_path, replay_root)
    lab.storage.objects[live_key("qa-1.png")] = b"\0" * (CHECKPOINT_IMAGE_CAP + 1)
    lab.storage.objects[live_key("qa-1.json")] = note("qa-1", "the title shows")
    lab.tick()
    assert checkpoint_events(replay_root, lab) == []

    lab.tick()
    assert [r["kind"] for r in checkpoint_events(replay_root, lab)] == ["scenario", "assistant"]
    assert lab.storage.fetched.count(live_key("qa-1.png")) == 2
    assert any("checkpoint image for s-1 skipped" in line for line in lab.logs)


def test_half_a_pair_waits_one_poll_then_is_emitted(tmp_path: Path, replay_root: Path) -> None:
    lab = checkpoint_lab(tmp_path, replay_root)
    lab.storage.objects[live_key("qa-1.json")] = note("qa-1", "the title shows")
    lab.tick()
    assert checkpoint_events(replay_root, lab) == []
    assert live_key("qa-1.json") not in lab.storage.fetched

    lab.tick()
    assert [r["kind"] for r in checkpoint_events(replay_root, lab)] == ["scenario", "assistant"]

    lab.storage.objects[live_key("qa-1.png")] = png()
    lab.tick(2)
    assert [r["kind"] for r in checkpoint_events(replay_root, lab)] == ["scenario", "assistant", "browser"]


def test_a_listing_error_is_logged_and_the_next_poll_retries(tmp_path: Path, replay_root: Path) -> None:
    lab = checkpoint_lab(tmp_path, replay_root)
    lab.storage.objects[live_key("qa-1.png")] = png()
    lab.storage.objects[live_key("qa-1.json")] = note("qa-1", "the title shows")
    list_keys = lab.storage.list_keys

    def unavailable(prefix: str) -> list[str]:
        raise StorageError("list qa/: 503")

    lab.storage.list_keys = unavailable
    lab.tick()
    assert checkpoint_events(replay_root, lab) == []
    assert f"qa lane 1 of {RUN_ID}: checkpoints: StorageError: list qa/: 503" in lab.logs
    assert [lane[3] for lane in lab.lanes()] == ["running"]

    lab.storage.list_keys = list_keys
    lab.tick()
    assert sorted(r["kind"] for r in checkpoint_events(replay_root, lab)) == ["assistant", "browser", "scenario"]


def test_a_checkpoint_note_is_scrubbed_and_clipped(tmp_path: Path, replay_root: Path) -> None:
    lab = checkpoint_lab(tmp_path, replay_root)
    token = "sk-" + "a" * 24
    text = f"saw {token} and {STREAM_SECRET} then " + "x" * 600
    lab.storage.objects[live_key("qa-1.png")] = png()
    lab.storage.objects[live_key("qa-1.json")] = note("qa-1", text)
    lab.tick()

    raw = (replay_root / "qa" / lane_id(lab) / telemetry.REPLAY_LOG_NAME).read_text(encoding="utf-8")
    assert token not in raw
    assert STREAM_SECRET not in raw
    [assistant] = [r for r in checkpoint_events(replay_root, lab) if r["kind"] == "assistant"]
    assert "[redacted" in assistant["text"]
    assert len(assistant["text"]) <= 400


@pytest.mark.parametrize(
    "bad_note",
    [
        json.dumps({"scenario": ["qa-1"], "result": "verified", "note": "x"}).encode(),
        json.dumps({"scenario": {"id": "qa-1"}, "result": "verified", "note": "x"}).encode(),
        json.dumps({"scenario": "qa-1", "result": ["verified"], "note": "x"}).encode(),
        b"[" * 4000,
        b"\xff\xfe not utf-8",
    ],
    ids=["scenario-list", "scenario-object", "result-list", "deeply-nested", "not-utf8"],
)
def test_a_malformed_note_is_skipped_without_losing_its_image_or_sibling_checkpoints(
    tmp_path: Path, replay_root: Path, bad_note: bytes,
) -> None:
    lab = checkpoint_lab(tmp_path, replay_root, ids=2)
    lab.storage.objects[live_key("qa-1.png")] = png()
    lab.storage.objects[live_key("qa-1.json")] = bad_note
    lab.storage.objects[live_key("qa-2.png")] = png()
    lab.storage.objects[live_key("qa-2.json")] = note("qa-2", "the list is empty")
    lab.tick()

    events = checkpoint_events(replay_root, lab)
    assert sorted(r["kind"] for r in events) == [
        "assistant", "browser", "browser", "scenario",
    ]
    assert [r["id"] for r in events if r["kind"] == "scenario"] == ["s-2"]
    assert [r["text"] for r in events if r["kind"] == "assistant"] == ["the list is empty"]
    assert f"qa lane 1 of {RUN_ID}: checkpoint note for s-1 skipped" in lab.logs
    assert not [line for line in lab.logs if "activity stream" in line]


@pytest.mark.parametrize("activity", [True, False], ids=["activity", "checkpoints-only"])
def test_a_listing_error_on_the_closing_drain_leaves_the_last_checkpoint_retryable(
    tmp_path: Path, replay_root: Path, activity: bool,
) -> None:
    lab = checkpoint_lab(tmp_path, replay_root, activity=activity)
    lab.tick()
    assert checkpoint_events(replay_root, lab) == []
    lab.storage.objects[live_key("qa-1.png")] = png()
    lab.storage.objects[live_key("qa-1.json")] = note("qa-1", "the title shows")
    list_keys = lab.storage.list_keys

    def unavailable(prefix: str) -> list[str]:
        raise StorageError("list qa/: 503")

    lab.storage.list_keys = unavailable
    lab.silent.clear()
    lab.tick()
    assert [lane[3] for lane in lab.lanes()] == ["reported"]
    assert checkpoint_events(replay_root, lab) == []
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") != [(-1,)]

    lab.storage.list_keys = list_keys
    lab.tick(2)
    assert sorted(r["kind"] for r in checkpoint_events(replay_root, lab)) == ["assistant", "browser", "scenario"]
    assert lab.run.rows("SELECT activity_polls FROM qa_lanes") == [(-1,)]


def test_a_checkpoint_is_emitted_once_across_polls_and_a_worker_restart(tmp_path: Path, replay_root: Path) -> None:
    lab = checkpoint_lab(tmp_path, replay_root, ids=2)
    first = png()
    lab.storage.objects[live_key("qa-1.png")] = first
    lab.storage.objects[live_key("qa-1.json")] = note("qa-1", "the title shows")
    lab.tick()
    emitted = checkpoint_events(replay_root, lab)
    [first_id] = [r["frame_id"] for r in emitted if r["kind"] == "browser"]

    lab.tick()
    assert checkpoint_events(replay_root, lab) == emitted

    lab.worker = lab.new_worker()
    lab.tick()
    assert checkpoint_events(replay_root, lab) == emitted

    lab.storage.objects[live_key("qa-2.png")] = png(3, 3)
    lab.storage.objects[live_key("qa-2.json")] = note("qa-2", "the list is empty", "failed")
    lab.tick()
    events = checkpoint_events(replay_root, lab)
    assert events[:len(emitted)] == emitted
    [second_id] = [r["frame_id"] for r in events[len(emitted):] if r["kind"] == "browser"]
    assert second_id != first_id
    frames = replay_root / "qa" / lane_id(lab) / "browser" / "frames"
    assert (frames / f"{first_id}.jpg").read_bytes() == first
    assert (frames / f"{second_id}.jpg").read_bytes() == png(3, 3)
    timeline = (frames.parent / "timeline.jsonl").read_text().splitlines()
    assert [json.loads(line)["frame_id"] for line in timeline] == [first_id, second_id]


@pytest.mark.parametrize("activity", [True, False], ids=["activity", "checkpoints-only"])
def test_first_checkpoint_sets_has_browser_and_live_activity(
    tmp_path: Path, replay_root: Path, activity: bool,
) -> None:
    lab = checkpoint_lab(tmp_path, replay_root, activity=activity)
    text = "".join(chr(ord("a") + i % 26) for i in range(200))
    lab.storage.objects[live_key("qa-1.png")] = png()
    lab.storage.objects[live_key("qa-1.json")] = note("qa-1", text)
    lab.tick()
    query = f"SELECT has_browser, live_activity FROM {telemetry.TABLE} WHERE job_id = ?"
    assert lab.run.rows(query, lane_id(lab)) == [(1, text[:120])]

    lab.tick()
    assert lab.run.rows(query, lane_id(lab)) == [(1, text[:120])]

