import contextlib
import json
import shutil
import signal
import socket
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cloud_telemetry as cloud
from lib import cloud_telemetry_collector as collect
from lib import qa_cloud, telemetry
from lib.browser_stream import FrameStore
from lib.commands import qa as qa_command
from lib.qa_lane_progress import Milestone
from lib.qa_storage import UploadLink, lane_prefix
from tests import test_cloud_telemetry as parity
from tests import test_qa_cloud as qa
from tests.test_cloud_telemetry import s3 as s3
from tests.test_qa_cloud import replay_root as replay_root
from tests.test_qa_cloud_checkpoints import note, png
from tests.test_qa_grok_cli_worker import (
    cloud_worker as cloud_worker, fake_cli as fake_cli, git_fixture as git_fixture, ready as ready,
    signed_cursor_lab as signed_cursor_lab, work_root as work_root,
)

LANE, QA_JOB = "lane-1", "qa-job"
ARTIFACTS = "qa/demo/run-1/lane-1/"
SIGNED = "https://uploads.invalid/qa/{}?token=0123456789abcdef"


def said(text):
    return {"type": "assistant", "message": {"id": f"msg-{text}", "content": [{"type": "text", "text": text}]}}


def claude_write(ident, path):
    block = {"type": "tool_use", "id": ident, "name": "Write", "input": {"file_path": path, "content": "x"}}
    return {"type": "assistant", "message": {"id": f"msg-{ident}", "content": [block]}}


def cursor_call(subtype, ident, key, args, **result):
    return {"type": "tool_call", "subtype": subtype, "call_id": ident, "tool_call": {key: {"args": args, **result}}}


class LaneStorage:
    def __init__(self):
        self.objects, self.calls = {}, []

    def put(self, first, *events, key_attempt=2, **header):
        last = first + len(events) - 1 if events else first
        rows = [dict(v=1, job_id=LANE, attempt=2, harness="claude", source="transcript", batch=1, first_seq=first,
                     last_seq=last, final=False) | header,
                *({"seq": seq, "event": event} for seq, event in enumerate(events, first))]
        key = cloud.batch_key(cloud.telemetry_prefix(ARTIFACTS, key_attempt), first, last)
        self.objects[key] = "".join(json.dumps(row) + "\n" for row in rows).encode()

    def list_keys(self, prefix):
        self.calls.append(prefix)
        return [key for key in self.objects if key.startswith(prefix)]

    def fetch(self, key, dest, max_bytes):
        self.calls.append(key)
        dest.write_bytes(self.objects[key])
        return True


class QaHost:
    def __init__(self, tmp_path, replay_root):
        self.db, self.state, self.root, self.log = tmp_path / "orch.db", tmp_path / "telemetry-qa", replay_root, []
        self.replay = replay_root / "qa" / LANE

    def follow(self, storage, *, environ=(), **options):
        options = dict(background=False, harness="claude", parent_job_id=QA_JOB) | options
        return cloud.CloudRunFollower(
            storage, connect=lambda: sqlite3.connect(self.db), database=self.db, job_id=LANE, attempt=2, bot="qa",
            repo="acme/demo", artifact_prefix=ARTIFACTS, log=self.log.append,
            environ={"ORCH_REPLAY_ROOT": str(self.root)} | dict(environ), **options)

    def started(self, storage, **options):
        follower = self.follow(storage, **options)
        assert follower.start()
        return follower

    def row(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return dict(connection.execute("SELECT * FROM job_telemetry WHERE job_id = ?", (LANE,)).fetchone())

    def records(self):
        return [json.loads(line) for line in (self.replay / "stream.jsonl").read_text().splitlines()]

    def frames(self):
        return sorted(path.name for path in (self.replay / "browser" / "frames").iterdir())

    def texts(self):
        return [record["text"] for record in self.records() if record["kind"] == "assistant"]

    def assert_untouched(self):
        assert not self.db.exists() and not self.state.exists() and not list((self.root / "qa").iterdir())


@pytest.fixture
def host(tmp_path):
    root = Path(tempfile.mkdtemp(prefix="replay-", dir="/tmp")).resolve()
    root.chmod(0o755)
    (root / "qa").mkdir()
    (root / "qa").chmod(0o750)
    yield QaHost(tmp_path, root)
    shutil.rmtree(root)


def wait_for(done):
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@contextlib.contextmanager
def hung_listing(storage):
    entered, release, listing = threading.Event(), threading.Event(), storage.list_keys

    def hang(prefix):
        entered.set()
        release.wait(30)
        return listing(prefix)

    storage.list_keys = hang
    try:
        yield SimpleNamespace(entered=entered, release=release)
    finally:
        release.set()


CLAUDE_EVENTS = (
    said("Opening the app"),
    claude_write("t1", "/work/s-1/after-screenshot.png"),
    claude_write("t2", "/work/s-9/after-screenshot.png"),
    said("Done"),
)
CURSOR_EVENTS = (
    said("Opening the app"),
    cursor_call("started", "c1", "editToolCall", {"path": "/work/notes.md"}),
    cursor_call("completed", "c1", "editToolCall", {"path": "/work/notes.md"}, result={"success": {}}),
    cursor_call("started", "c2", "readToolCall", {"path": "/work/notes.md"}),
    said("Done"),
)


@pytest.mark.parametrize(("harness", "events", "calls", "files", "scenarios"), [
    ("claude", CLAUDE_EVENTS, {"Write": 2}, 2, [("s-1", "end")]),
    ("cursor", CURSOR_EVENTS, {"edit": 1, "read": 1}, 1, []),
], ids=["claude", "cursor"])
def test_qa_follower_binds_lane_parent_bot_and_scenarios(host, harness, events, calls, files, scenarios):
    storage = LaneStorage()
    follower = host.started(storage, harness=harness, scenarios=iter(("s-1", "s-2")))
    storage.put(1, *events, harness=harness, model="model-x", turns=3)
    assert follower.poll_once() == len(events)
    assert follower._session.summary.receipt_scenarios == {"s-1", "s-2"}
    assert follower._session.summary.model == "model-x"

    live = host.row()
    assert (live["parent_job_id"], live["finished_at"]) == (QA_JOB, None)
    assert follower.finish(0, "finished")
    row = host.row()
    assert (row["job_id"], row["parent_job_id"], row["bot"], row["harness"], row["repo"]) == (
        LANE, QA_JOB, "qa", harness, "acme/demo")
    assert (row["events"], row["turns"], row["files_touched"], row["commands"]) == (len(events), 3, files, 0)
    assert json.loads(row["tool_calls"]) == calls
    assert row["replay_dir"] == str(host.replay)

    records = host.records()
    assert [record["seq"] for record in records] == list(range(1, len(records) + 1))
    assert host.texts() == ["Opening the app", "Done"]
    assert sum(record["kind"] == "tool_start" for record in records) == sum(calls.values())
    assert [(item["id"], item["phase"]) for item in records if item["kind"] == "scenario"] == scenarios


def test_qa_follower_learn_url_redacts_before_and_after_session_start(host):
    urls = {name: SIGNED.format(name) for name in ("link", "before", "at-start", "after")}
    storage = LaneStorage()
    follower = host.follow(
        storage, defer_session_until_batch=True, on_session_start=lambda: follower.learn_url(urls["at-start"]))
    assert follower.start()
    follower.learn_url(urls["before"])
    follower.learn_upload_link(UploadLink("lane", 1024, 3600, urls["link"], {}))
    storage.put(1, said(f"first {urls['link']} {urls['before']} {urls['at-start']}"))
    assert follower.poll_once() == 1
    follower.learn_url(urls["after"])
    storage.put(2, said(f"second {urls['after']}"))
    assert follower.finish(1, f"upload failed at {urls['before']} and {urls['after']}")

    hidden = telemetry.HIDDEN
    assert host.texts() == [f"first {hidden} {hidden} {hidden}", f"second {hidden}"]
    raw_log = host.state / LANE / telemetry.RAW_LOG_NAME
    stored = [(host.replay / "stream.jsonl").read_text(), raw_log.read_text(), json.dumps(host.row()), *host.log]
    assert "second" in stored[1] and "upload failed at" in host.row()["exit_reason"]
    assert not [text for text in stored if "uploads.invalid" in text or "0123456789abcdef" in text]


def test_qa_follower_deferred_silent_without_batches(host):
    storage, opened = LaneStorage(), []
    options = dict(defer_session_until_batch=True, on_session_start=lambda: opened.append(1))
    follower = host.started(storage, **options)
    assert follower.poll_once() == follower.poll_once() == 0
    assert follower.finish(0, "finished") is False
    storage.put(1, said("too late"))
    assert (follower.poll_once(), follower.finish(0), follower.has_session) == (0, False, False)

    threads = threading.active_count()
    idle = host.started(LaneStorage(), background=True, poll_interval=0.01, **options)
    wait_for(lambda: idle._storage.calls)
    idle.close()
    wait_for(lambda: threading.active_count() == threads)
    assert (idle.start(), idle.finish(0), idle.has_session) == (False, False, False)

    off_storage = LaneStorage()
    off_storage.put(1, said("words"))
    off = host.follow(off_storage, environ={"ORCH_TELEMETRY": "off"}, background=True, **options)
    assert (off.start(), off.poll_once(), off.finish(0)) == (False, 0, False)
    assert threading.active_count() == threads
    assert not off_storage.calls and not opened
    host.assert_untouched()


def test_qa_follower_deferred_isolates_attempts_and_refused_batches(host):
    storage, opened = LaneStorage(), []

    def on_start():
        opened.append(follower.has_session)
        raise RuntimeError("callback broke")

    options = dict(defer_session_until_batch=True, on_session_start=on_start)
    storage.put(1, said("first attempt"), key_attempt=1, attempt=1)
    storage.put(1, said("mislabelled attempt"), attempt=1)
    storage.put(2, said("other lane"), job_id="lane-2")
    refused = host.started(storage, **options)
    assert refused.poll_once() == 0
    assert (refused.finish(0), refused.has_session, opened) == (False, False, [])
    host.assert_untouched()

    follower = host.started(storage, **options)
    storage.put(1, said("one"), said("two"))
    assert follower.poll_once() == 2
    storage.put(3, said("three"))
    assert follower.poll_once() == 1
    assert opened == [True]
    assert follower.finish(0)
    assert host.texts() == ["one", "two", "three"]
    assert host.row()["events"] == 3
    assert not [key for key in storage.calls if "/a1/" in key]
    assert [line for line in host.log if "RuntimeError" in line] and "callback broke" not in "".join(host.log)


def test_qa_follower_deferred_final_ingest_and_timeout_bound(host):
    hung_storage, opened = LaneStorage(), []
    options = dict(defer_session_until_batch=True, on_session_start=lambda: opened.append(1))
    hung_storage.put(1, said("never read"))
    hung = host.started(hung_storage, **options)
    threads = threading.active_count()
    with hung_listing(hung_storage) as listing:
        began = time.monotonic()
        assert hung.finish(1, "timed out", timeout=0.1) is False
        assert time.monotonic() - began < 5
        listing.release.set()
        wait_for(lambda: threading.active_count() == threads)
    assert (hung.has_session, opened) == (False, [])
    assert [line for line in host.log if "no batch read after 0.1s" in line]
    host.assert_untouched()

    storage = LaneStorage()
    follower = host.started(storage, **options)
    assert (follower.poll_once(), follower.has_session) == (0, False)
    storage.put(1, said("one"))
    storage.put(3, said("three"), turns=4)
    assert follower.finish(124, "timed out")
    assert (follower.has_session, opened) == (True, [1])
    assert host.texts() == ["one", "three"]
    row = host.row()
    assert row["finished_at"] is not None
    assert (row["exit_code"], row["exit_reason"]) == (124, "timed out; exit 124")
    assert (row["parent_job_id"], row["events"], row["turns"]) == (QA_JOB, 2, 4)


@pytest.mark.parametrize("end", [
    lambda follower: follower.finish(1, "timed out", timeout=0.1), lambda follower: follower.close(),
], ids=["finish", "close"])
def test_qa_follower_stopped_while_the_session_opens_publishes_nothing(host, monkeypatch, end):
    storage, opened, sessions = LaneStorage(), [], []
    entered, release, start_session = threading.Event(), threading.Event(), telemetry.start_session

    def slow_start(**options):
        entered.set()
        release.wait(30)
        sessions.append(start_session(**options))
        return sessions[0]

    monkeypatch.setattr(telemetry, "start_session", slow_start)
    follower = host.started(storage, defer_session_until_batch=True, on_session_start=lambda: opened.append(1))
    storage.put(1, said("late"))
    threads = threading.active_count()
    poll = threading.Thread(target=follower.poll_once, daemon=True)
    try:
        poll.start()
        assert entered.wait(10)
        assert not end(follower)
    finally:
        release.set()
    poll.join(10)
    wait_for(lambda: threading.active_count() == threads)
    assert (follower.has_session, opened, host.db.exists()) == (False, [], False)
    assert (sessions[0].raw_log._fd, sessions[0].replay.log._fd) == (-1, -1)


def test_qa_follower_contains_a_failed_deferred_start(host, monkeypatch):
    def broken(**_options):
        raise OSError("no space at /private")

    monkeypatch.setattr(telemetry, "start_session", broken)
    storage = LaneStorage()
    follower = host.started(storage, defer_session_until_batch=True)
    storage.put(1, said("one"))
    storage.put(2, said("two"))
    assert (follower.poll_once(), follower.has_session, follower.finish(0)) == (0, False, False)
    assert len([line for line in host.log if "not started (OSError)" in line]) == 1
    assert "/private" not in "".join(host.log)


def check(follower, sid, *, result="pass", note="looks right"):
    return [
        follower.record_checkpoint(sid, "scenario", scenario=sid, result=result),
        follower.record_checkpoint(f"{sid}/frame", "browser", scenario=sid, image=f"png {sid}".encode()),
        follower.record_checkpoint(f"{sid}/note", "assistant", scenario=sid, text=note),
    ]


def outline(records):
    names = {"scenario": "id", "browser": "frame_id", "assistant": "text", "tool_start": "title"}
    return [(item["seq"], item["kind"], item[names[item["kind"]]]) for item in records]


def test_qa_follower_checkpoints_share_one_seq(host):
    storage, secret = LaneStorage(), SIGNED.format("note")
    follower = host.started(storage, defer_session_until_batch=True, scenarios=("s-1", "s-2"))
    follower.learn_url(secret)
    assert check(follower, "s-1") == [False] * 3
    storage.put(1, said("Opening the app"))
    assert follower.poll_once() == 1
    assert check(follower, "s-1", result=f"pass {secret}", note=f"saw {secret} " + "y" * 900) == [True] * 3
    follower.flush()
    live = host.row()
    assert (live["has_browser"], live["events"]) == (1, 1)
    assert live["live_activity"].startswith(f"saw {telemetry.HIDDEN} yyy")

    storage.put(2, claude_write("t1", "/work/s-1/after-screenshot.png"),
                claude_write("t2", "/work/s-2/after-screenshot.png"))
    assert follower.poll_once() == 2
    assert check(follower, "s-1") == [True] * 3
    assert check(follower, "s-2", note="second") == [True] * 3
    assert follower.record_checkpoint("other", "scenario", scenario="s-2", result="fail")
    storage.put(4, said("Done"), turns=3)
    assert follower.poll_once() == 1
    frames = follower._frames
    assert frames._fd >= 0
    assert follower.finish(0, "finished")
    assert frames._fd == -1
    assert check(follower, "s-3") == [False] * 3

    records = host.records()
    assert [record["seq"] for record in records] == list(range(1, len(records) + 1))
    assert [(item["kind"], item.get("id")) for item in records if item["kind"] not in ("tool_start", "tool_end")] == [
        ("assistant", None), ("scenario", "s-1"), ("browser", "s-1/frame"), ("assistant", "s-1/note"),
        ("scenario", "s-2"), ("browser", "s-2/frame"), ("assistant", "s-2/note"), ("assistant", None)]
    scenario, browser, note = records[1:4]
    assert (scenario["phase"], scenario["result"]) == ("end", f"pass {telemetry.HIDDEN}")
    assert {name: browser[name] for name in ("frame_id", "url", "action", "key_moment", "scenario")} == {
        "frame_id": "000001", "url": "", "action": "checkpoint", "key_moment": True, "scenario": "s-1"}
    assert note["scenario"] == "s-1" and note["text"].startswith(f"saw {telemetry.HIDDEN} yyy")
    assert len(note["text"]) <= cloud.CHECKPOINT_NOTE_TEXT
    assert host.frames() == ["000001.jpg", "000002.jpg"]
    assert (host.replay / "browser" / "frames" / "000001.jpg").read_bytes() == b"png s-1"

    row = host.row()
    assert (row["events"], row["turns"], row["files_touched"], row["has_browser"]) == (4, 3, 2, 1)
    assert json.loads(row["tool_calls"]) == {"Write": 2}
    assert row["live_activity"] == "Editing"
    assert "uploads.invalid" not in json.dumps([records, row, live, host.log])


def test_qa_follower_checkpoints_refuse_bad_fields(host):
    follower = host.started(LaneStorage())
    record = follower.record_checkpoint
    with pytest.raises(ValueError):
        record("x", "tool_start", scenario="s-1")
    assert not any([
        record("", "scenario", scenario="s-1"), record("x", "scenario", scenario="../s-1"),
        record("x", "browser", scenario="s-1"), record("x", "browser", scenario="s-1", image=b""),
        record("x", "assistant", scenario="s-1"),
    ])
    assert host.records() == [] and not (host.replay / "browser").exists()
    assert record("x", "assistant", scenario="s-1", text="now valid")
    frames_dir = host.replay / "browser"
    frames_dir.write_text("in the way")
    assert record("y", "browser", scenario="s-1", image=b"png") is False
    assert [line for line in host.log if "frame store off" in line]
    follower.close()
    assert record("z", "assistant", scenario="s-1", text="late") is False
    assert host.texts() == ["now valid"]


def test_qa_follower_checkpoints_counters_mode_stores_no_text(host):
    storage = LaneStorage()
    follower = host.started(storage, environ={"ORCH_TELEMETRY": "counters"})
    storage.put(1, said("one"))
    assert follower.poll_once() == 1
    assert check(follower, "s-1", note="private words") == [True] * 3
    assert follower.finish(0)
    row = host.row()
    assert (row["has_browser"], row["events"], row["live_activity"]) == (1, 1, None)
    assert not list((host.root / "qa").iterdir())
    assert "private words" not in json.dumps([row, host.log])


def test_qa_follower_checkpoints_race_batches(host):
    storage = LaneStorage()
    follower = host.started(storage, background=True, poll_interval=0.001)
    scenarios = [f"s-{n}" for n in range(1, 31)]
    stored, ready = [], threading.Barrier(3)

    def record(part):
        ready.wait(10)
        for sid in part:
            stored.extend(check(follower, sid))

    writers = [threading.Thread(target=record, args=(part,)) for part in (scenarios[::2], scenarios[1::2])]
    for writer in writers:
        writer.start()
    ready.wait(10)
    for n in range(1, 61):
        storage.put(n, said(f"batch {n}"))
    for writer in writers:
        writer.join(30)
    assert follower.finish(0, timeout=30)

    records = host.records()
    assert [record["seq"] for record in records] == list(range(1, 60 + 3 * 30 + 1))
    assert stored == [True] * 90
    assert [text for text in host.texts() if text.startswith("batch")] == [f"batch {n}" for n in range(1, 61)]
    assert sorted(item["id"] for item in records if item["kind"] == "scenario") == sorted(scenarios)
    assert sorted(item["frame_id"] for item in records if item["kind"] == "browser") == [
        f"{n:06d}" for n in range(1, 31)]
    assert (host.row()["events"], host.row()["has_browser"]) == (60, 1)


@pytest.mark.parametrize("max_log_bytes", [telemetry.MAX_LOG_BYTES, 1200], ids=["whole", "rotated"])
def test_qa_follower_restart_keeps_checkpoint_slots(host, max_log_bytes):
    def stored():
        rotated = host.replay / "stream.jsonl.1"
        return [json.loads(line) for line in rotated.read_text().splitlines()] + host.records()

    storage, options = LaneStorage(), dict(max_log_bytes=max_log_bytes, scenarios=("s-1",))
    first = host.started(storage, **options)
    assert first.record_checkpoint("s-9/note", "assistant", scenario="s-9", text="before any batch")
    storage.put(1, said("one"), claude_write("t1", "/work/s-1/after-screenshot.png"))
    storage.put(3, said("two"))
    first.poll_once()
    check(first, "s-1")
    storage.put(4, said("three"), claude_write("t2", "/work/notes.md"))
    first.poll_once()
    check(first, "s-2", note=f"has {telemetry.HIDDEN}")
    first.flush()
    before_row = host.row()
    first.close()
    assert first._frames._fd == -1
    (host.replay / "stream.jsonl.1").touch()
    before = stored()
    assert (max_log_bytes == 1200) == ((host.replay / "stream.jsonl.1").stat().st_size > 0)
    assert [record["seq"] for record in before] == list(range(1, len(before) + 1))

    second = host.started(storage, **options)
    assert check(second, "s-1") == check(second, "s-2") == [True] * 3
    assert second.record_checkpoint("s-9/note", "assistant", scenario="s-9", text="again")
    assert check(second, "s-3", note="during catch-up") == [True] * 3
    assert stored() == before
    assert len(second._held_checkpoints) == 3
    assert second.poll_once() == 5
    assert not second._held_checkpoints
    storage.put(6, said("four"))
    assert second.poll_once() == 1
    assert second.finish(0, "finished")

    after = stored()
    assert after[:len(before)] == before
    assert outline(after[len(before):]) == [
        (len(before) + 1, "scenario", "s-3"), (len(before) + 2, "browser", "000003"),
        (len(before) + 3, "assistant", "during catch-up"), (len(before) + 4, "assistant", "four")]
    assert host.frames() == ["000001.jpg", "000002.jpg", "000003.jpg"]
    row = host.row()
    assert (before_row["events"], before_row["files_touched"], before_row["has_browser"]) == (5, 2, 1)
    assert (row["events"], row["files_touched"], row["has_browser"]) == (6, 2, 1)
    assert json.loads(row["tool_calls"]) == json.loads(before_row["tool_calls"]) == {"Write": 2}

    third = host.started(storage, **options)
    third.poll_once()
    assert third._session.row(None, finished=False)["has_browser"] == 1
    third.close()


def test_qa_follower_restart_mid_batch_reads_checkpoint_before_its_batch(host):
    storage = LaneStorage()
    first = host.started(storage)
    storage.put(1, said("one"))
    first.poll_once()
    check(first, "s-1")
    storage.put(2, said("two"))
    first.poll_once()
    first.close()
    before = host.records()
    late = storage.objects.popitem()

    second = host.started(storage)
    assert second.poll_once() == 1
    assert second.record_checkpoint("s-2/note", "assistant", scenario="s-2", text="new")
    assert host.records() == before
    storage.objects.update([late])
    assert second.poll_once() == 1
    assert outline(host.records()[len(before):]) == [(6, "assistant", "new")]
    assert second.finish(0)
    assert host.records()[:len(before)] == before


def test_qa_follower_warns_when_catch_up_never_ends(host):
    storage = LaneStorage()
    first = host.started(storage)
    storage.put(1, said("one"), said("two"), said("three"))
    first.poll_once()
    first.close()
    before = host.records()
    storage.objects.clear()
    second = host.started(storage)
    assert second.record_checkpoint("s-1/note", "assistant", scenario="s-1", text="new")
    assert second.finish(0)
    assert host.records() == before
    assert [line for line in host.log if "never caught up" in line]


def test_qa_follower_adopts_lane_stream_records(host):
    target = telemetry.replay_target(LANE, "qa", host.state, {"ORCH_REPLAY_ROOT": str(host.root)})
    scrub = telemetry.Scrubber({})
    legacy = telemetry.Replay(
        telemetry.EventLog(target.directory / telemetry.REPLAY_LOG_NAME, log=host.log.append, records=True,
                           shared_root=target.shared_root), scrub)
    frames = FrameStore(target, scrub, host.log.append)
    legacy.emit(1.0, "assistant", text="activity", id="cursor-entry")
    legacy.emit(2.0, "scenario", id="s-1", phase="end", result="pass")
    frame_id = frames.add(b"old png", 3.0, url="", title="s-1", action="checkpoint", key_moment=True)
    legacy.emit(3.0, "browser", frame_id=frame_id, url="", action="checkpoint", key_moment=True, scenario="s-1",
                id="s-1/frame")
    legacy.emit(4.0, "assistant", text="old note", scenario="s-1", id="s-1/note")
    frames.close()
    legacy.close()
    before = host.records()
    assert outline(before) == [
        (1, "assistant", "activity"), (2, "scenario", "s-1"), (3, "browser", "000001"), (4, "assistant", "old note")]

    storage = LaneStorage()
    follower = host.started(storage, defer_session_until_batch=True, scenarios=("s-1", "s-2"))
    storage.put(1, said("one"), claude_write("t1", "/work/s-1/after-screenshot.png"))
    assert follower.poll_once() == 2
    assert check(follower, "s-1") == [True] * 3
    assert host.row()["has_browser"] == 1
    assert follower.record_checkpoint("s-2/frame", "browser", scenario="s-2", image=b"new png")
    storage.put(3, said("two"))
    assert follower.poll_once() == 1
    assert follower.finish(0)

    records = host.records()
    assert records[:4] == before
    assert [record["seq"] for record in records] == list(range(1, len(records) + 1))
    assert [record["kind"] for record in records[4:]] == ["assistant", "tool_start", "browser", "assistant"]
    assert records[6]["frame_id"] == "000002"
    assert host.frames() == ["000001.jpg", "000002.jpg"]
    assert (host.replay / "browser" / "frames" / "000001.jpg").read_bytes() == b"old png"
    row = host.row()
    assert (row["events"], row["files_touched"], json.loads(row["tool_calls"])) == (3, 1, {"Write": 1})


@pytest.fixture
def no_rest(monkeypatch):
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", address
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)


def launch_cloud_lane(request, tmp_path, runner, personal_cli, environ):
    if personal_cli:
        lab, _restart = request.getfixturevalue("signed_cursor_lab")
    else:
        lab = qa._signed_lab(tmp_path, runner)
    lab.silent.add((0, 1))
    lab.worker.environ = environ
    lab.enqueue(ids=1, runner=runner, head=lab.current_head)
    lab.tick()
    if personal_cli:
        (sent,) = request.getfixturevalue("cloud_worker").cli.invocations()
        return lab, sent["stdin"]
    (launched,) = lab.launched()
    return lab, launched.brief


def cloud_box(s3, tmp_path, config):
    tmp_path.mkdir()
    box = (parity.CursorSandbox if config["harness"] == "cursor" else parity.Sandbox)(tmp_path, s3)
    s3.job_id, s3.attempt, s3.prefix = config["job_id"], config["attempt"], config["prefix"]
    box.settings |= config | {"url": s3.url}
    box.config.write_text(json.dumps(box.settings))
    return box


def record(box, transcript, hooks):
    path = box.write(*transcript, session="parity/parity" if hooks else "one")
    hook = parity.CursorHook(box.state.parent, config=box.config)
    shared = {"conversation_id": "parity", "generation_id": "gen-1", "transcript_path": str(path)}
    for event, payload in hooks:
        hook.fire(event, shared | payload)


class OpenStream(qa._BlockingStream):
    def __init__(self, raw):
        self.release, self.drained = threading.Event(), threading.Event()
        super().__init__(self.release, initial=raw)

    def readline(self, limit=-1):
        if self._initial.tell() == len(self._initial.getbuffer()):
            self.drained.set()
        return super().readline(limit)


def live_lane(lab):
    with lab.run.queue.connect() as connection:
        (lane,) = map(dict, connection.execute("SELECT * FROM qa_lanes"))
        (row,) = map(dict, connection.execute("SELECT * FROM job_telemetry"))
    stream = Path(row["replay_dir"]) / "stream.jsonl"
    records = [json.loads(line) for line in stream.read_text().splitlines()]
    assert (lane["state"], row["finished_at"]) == ("running", None)
    assert (row["job_id"], row["parent_job_id"], row["bot"]) == (lane["lane_id"], lane["job_id"], "qa")
    assert [record["seq"] for record in records] == list(range(1, len(records) + 1))
    return row, records


def local_lane(tmp_path, monkeypatch, root, harness, printed):
    tmp_path.mkdir()
    monkeypatch.setattr(qa_cloud, "_LOCAL_DOCKER_TELEMETRY_COMMAND", cloud._HARNESS_COMMANDS[harness])
    stream = OpenStream(printed)
    local = qa._LocalDockerLab(
        tmp_path, qa._FakeLocalDockerRunner(lambda _agent: qa._FakeLogProc(stream)),
        environ={telemetry.REPLAY_ROOT_ENV: str(root)})
    local.silent.add((0, 1))
    local.enqueue(ids=1, runner="local-docker")
    try:
        local.tick()
        assert stream.drained.wait(10)
        local.tick()
        return live_lane(local)
    finally:
        stream.release.set()


def strict_fixtures(harness):
    if harness == "claude":
        return *parity._claude_strict_parity_fixtures(), []
    printed, hooks, transcript = parity._cursor_strict_parity_fixtures()
    return printed, transcript, hooks


@pytest.mark.parametrize(("runner", "personal_cli"), [
    ("claude-cloud", False), ("cursor-cloud", False), ("cursor-cloud", True),
], ids=["claude-cloud", "cursor-cloud", "cursor-cli"])
def test_cloud_qa_lane_matches_local_lane_live(request, tmp_path, monkeypatch, host, s3, runner, personal_cli):
    harness, environ = runner.removesuffix("-cloud"), {telemetry.REPLAY_ROOT_ENV: str(host.root)}
    printed, transcript, hooks = strict_fixtures(harness)
    parity._install_session_clock(monkeypatch)
    monkeypatch.setattr(qa_cloud, "TELEMETRY_POLL_TIMEOUT", 10)
    lab, brief = launch_cloud_lane(request, tmp_path / "cloud", runner, personal_cli, environ)
    config = qa._collector_config(brief)
    assert "x-amz-signature" in config["fields"]
    box = cloud_box(s3, tmp_path / "box", config)
    record(box, transcript, hooks)
    assert box.collector().pump()
    lab.storage.objects.update(s3.objects)
    lab.tick()

    cloud_row, cloud_records = live_lane(lab)
    local_row, local_records = local_lane(tmp_path / "local", monkeypatch, host.root, harness, printed)
    assert cloud_row["harness"] == local_row["harness"] == harness
    assert not any(batch.header.final for batch in s3.batches())
    assert cloud_row["events"] == len(s3.seqs())
    assert {"thinking", "assistant", "tool_start", "tool_end", "plan", "subagent"} <= {
        record["kind"] for record in cloud_records}
    assert parity.parity_view(cloud_row, cloud_records) == parity.parity_view(local_row, local_records)

    published = json.dumps([cloud_row, cloud_records, lab.logs])
    signed = [config["url"], *(config["fields"][name] for name in ("policy", "x-amz-credential", "x-amz-signature"))]
    assert not [value for value in signed if value in published]


def events_after_checkpoint(harness):
    path, text = "/work/demo/later.py", "Checked the page again."
    if harness == "claude":
        records = [
            claude_write("toolu_late", path),
            {"type": "user", "message": {"role": "user", "content": [
                parity.tool_result("toolu_late", "File created", is_error=False)]}},
            said(text),
        ]
        return records, records, []
    printed = [
        parity.tool_call("started", "lc-late", "writeToolCall", {"path": path}),
        parity.tool_call("completed", "lc-late", "writeToolCall", {"path": path}, success={"content": "updated"}),
        parity.replied("local-msg-3", text),
    ]
    call = {"tool_use_id": "hc-late", "tool_name": "Write", "tool_input": {"file_path": path}}
    hooks = [("preToolUse", call), ("postToolUse", call | {"tool_output": "updated"}),
             ("afterAgentResponse", {"text": text})]
    return printed, [parity.wrote(parity.called("StrReplace", path=path)), parity.wrote(text)], hooks


@pytest.mark.parametrize("mode", ["private", "shared", "unset"])
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_cloud_qa_live_capture_in_every_progress_mode(request, tmp_path, monkeypatch, replay_root, s3, runner, mode):
    harness, environ = runner.removesuffix("-cloud"), qa._replay_env(replay_root, mode)
    printed, transcript, hooks = strict_fixtures(harness)
    more_printed, more_transcript, more_hooks = events_after_checkpoint(harness)
    parity._install_session_clock(monkeypatch)
    monkeypatch.setattr(qa_cloud, "TELEMETRY_POLL_TIMEOUT", 10)
    lab, brief = launch_cloud_lane(request, tmp_path / "cloud", runner, False, environ)
    (lane,) = lab.worker._lanes(f"run-784-{runner}")
    box = cloud_box(s3, tmp_path / "box", qa._collector_config(brief))
    collector = box.collector()

    def capture(transcript, hooks):
        record(box, transcript, hooks)
        assert collector.pump()
        lab.storage.objects.update(s3.objects)
        lab.worker.poll_followers()
        return live_lane(lab)

    row, records = capture(transcript, hooks)
    replay_base = lab.run.queue.path.parent / "telemetry-qa" if mode == "unset" else replay_root / "qa"
    assert row["replay_dir"] == str(replay_base / lane.lane_id)
    before = local_lane(tmp_path / "local-1", monkeypatch, replay_root, harness, printed)
    assert parity.parity_view(row, records) == parity.parity_view(*before)

    def poll_progress():
        lab.storage.listed.clear()
        lab.worker._owe_activity(lane)
        lab.worker.stream_activity()
        return [prefix for prefix in lab.storage.listed if prefix.endswith("/live/")]

    prefix = lane_prefix(qa.REPO, lane.run_id, lane.lane_no) + "live/"
    lab.storage.objects |= {prefix + "qa-1.png": png(), prefix + "qa-1.json": note("qa-1", "the title shows")}
    assert bool(poll_progress()) == (mode != "unset")
    if mode != "unset":
        assert qa._saved_startup(lab, lane).reached == Milestone.CHECKPOINT
    if mode == "private":
        assert poll_progress() == []

    later_row, later_records = capture(more_transcript, more_hooks)
    assert later_records[:len(records)] == records
    assert later_row["events"] == len(s3.seqs()) > row["events"]
    checkpoint = [item for item in later_records if item["kind"] == "scenario" or item.get("scenario")]
    assert [item["kind"] for item in checkpoint] == (["scenario", "browser", "assistant"] if mode == "shared" else [])
    assert later_records[len(records):][:len(checkpoint)] == checkpoint
    assert later_row["has_browser"] == (1 if mode == "shared" else None)

    after = local_lane(tmp_path / "local-2", monkeypatch, replay_root, harness, printed + b"".join(
        json.dumps(event).encode() + b"\n" for event in more_printed))
    transcript_records = [item for item in later_records if item not in checkpoint]
    assert parity.parity_view(later_row | {"has_browser": None}, transcript_records) == parity.parity_view(*after)
    assert not [line for line in lab.logs if "follower" in line]


def run_qa_worker_until(monkeypatch, worker, database, after_first_tick):
    def interrupt(_seconds):
        after_first_tick()
        raise KeyboardInterrupt

    monkeypatch.setattr(qa_command, "_runtime_config", lambda path: None)
    monkeypatch.setattr(qa_command, "_qa_runtime", lambda *_args, **_options: worker)
    monkeypatch.setattr(qa_command, "time", SimpleNamespace(sleep=interrupt))
    sigterm = signal.getsignal(signal.SIGTERM)
    try:
        assert qa_command._qa_worker(["--db", str(database), "--tick-seconds", "60"]) == 130
    finally:
        signal.signal(signal.SIGTERM, sigterm)
    assert not {"qa-sweep", "qa-stream", "qa-telemetry"} & {thread.name for thread in threading.enumerate()}


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_cloud_qa_event_visible_within_5s(request, tmp_path, monkeypatch, host, s3, runner):
    harness, environ = runner.removesuffix("-cloud"), {telemetry.REPLAY_ROOT_ENV: str(host.root)}
    lab, brief = launch_cloud_lane(request, tmp_path / "cloud", runner, False, environ)
    posted, stored = parity.PostedStorage(s3), qa.LabStorage
    monkeypatch.setattr(stored, "list_keys", lambda self, prefix, real=stored.list_keys: (
        posted.list_keys(prefix) if "/telemetry/" in prefix else real(self, prefix)))
    monkeypatch.setattr(stored, "fetch", lambda self, key, *args, real=stored.fetch: (
        posted.fetch(key, *args) if "/telemetry/" in key else real(self, key, *args)))
    box = cloud_box(s3, tmp_path / "box", qa._collector_config(brief))
    seen = []

    def shown():
        with contextlib.suppress(ValueError, FileNotFoundError, sqlite3.OperationalError):
            row, records = live_lane(lab)
            return row["last_event_at"] is not None and row["events"] >= len(want) and want <= {
                (item["kind"], item.get("text") or item.get("title")) for item in records}

    def show_live_event():
        written_at = time.monotonic()
        if harness == "claude":
            box.write(said("live event"))
        else:
            path = box.write(parity.wrote("live event"), session="live/live")
            box.fire("preToolUse", tool_use_id="c-live", tool_name="Read", conversation_id="live",
                     tool_input={"file_path": "/work/demo/app.py"}, transcript_path=str(path))
        while not shown() and time.monotonic() < written_at + 5:
            time.sleep(0.05)
        seen.append(time.monotonic() - written_at)

    want = {("assistant", "live event")} | ({("tool_start", "read")} if harness == "cursor" else set())
    box.command("start")
    try:
        run_qa_worker_until(monkeypatch, lab.worker, lab.run.queue.path, show_live_event)
    finally:
        box.command("stop")
    assert seen[0] < 5, lab.logs


def test_qa_worker_polls_followers_every_second_whatever_the_tick(tmp_path, monkeypatch):
    polled, enough = [], threading.Event()

    def poll_followers():
        polled.append(time.monotonic())
        if len(polled) == 3:
            enough.set()

    def three_polls():
        assert enough.wait(10)

    idle = dict.fromkeys(("tick", "stream_activity", "sweep_bucket"), lambda: None)
    worker = SimpleNamespace(**idle, has_active_work=lambda: False, poll_followers=poll_followers)
    run_qa_worker_until(monkeypatch, worker, tmp_path / "orch.db", three_polls)
    assert polled[2] - polled[0] >= 2 * qa_cloud.TELEMETRY_POLL_INTERVAL == 2


@pytest.mark.parametrize("rival", ["tick", "finish"])
def test_poll_followers_shares_a_lane_with_the_tick(tmp_path, monkeypatch, rival):
    for name in ("TELEMETRY_POLL_TIMEOUT", "TELEMETRY_FINISH_TIMEOUT", "FOLLOWER_FINISH_LIMIT"):
        monkeypatch.setattr(qa_cloud, name, 20)
    lab, row = qa._followed_lab(tmp_path, {})
    worker = lab.worker
    qa._put_batch(lab, row, 1, *qa._edits(row.runner, "t1"))
    worker.poll_followers()
    qa._put_batch(lab, row, 2, *qa._edits(row.runner, "t2"), batch=2)

    act = lab.tick if rival == "tick" else lambda: worker._finish_follower(row, "reported")
    with hung_listing(lab.storage) as listing:
        polling = threading.Thread(target=worker.poll_followers, daemon=True)
        polling.start()
        assert listing.entered.wait(10)
        racing = threading.Thread(target=act, daemon=True)
        racing.start()
        racing.join(0.3)
        assert racing.is_alive()
        listing.release.set()
        for thread in (polling, racing):
            thread.join(20)
            assert not thread.is_alive()

    assert qa._lane_calls(lab) == [{"Write": 2}]
    assert not [line for line in lab.logs if "follower" in line]
    if rival == "finish":
        final = qa._final_row(lab, row.lane_id)
        assert final == (True, 0, "exit 0", {"Write": 2})
        worker.poll_followers()
        assert (qa._final_row(lab, row.lane_id), worker._followers) == (final, {})


@pytest.mark.parametrize("holder", ["first-poll", "lane-stream"])
def test_finish_waits_out_whoever_holds_an_unopened_lane(tmp_path, monkeypatch, replay_root, holder):
    monkeypatch.setattr(qa_cloud, "TELEMETRY_FINISH_TIMEOUT", 20)
    monkeypatch.setattr(qa_cloud, "FOLLOWER_FINISH_LIMIT", 60)
    lab, row = qa._followed_lab(tmp_path, qa._replay_env(replay_root, "shared"))
    worker, reading, release = lab.worker, threading.Event(), threading.Event()
    lane = worker._followers[row.lane_id]
    qa._put_batch(lab, row, 1, *qa._edits(row.runner, "t1"))

    def slow_activity(_agent_id):
        reading.set()
        assert release.wait(30)
        return []

    with hung_listing(lab.storage) if holder == "first-poll" else contextlib.nullcontext() as listing:
        if holder == "first-poll":
            reading, release, hold = listing.entered, listing.release, worker.poll_followers
        else:
            lab.fakes[row.runner].activity, hold = slow_activity, worker.stream_activity
            worker._owe_activity(row)
        holding = threading.Thread(target=hold, daemon=True)
        finishing = threading.Thread(target=worker._finish_follower, args=(row, "reported"), daemon=True)
        try:
            holding.start()
            assert reading.wait(10)
            assert not lane.follower.has_session
            finishing.start()
            finishing.join(2 * qa_cloud.TELEMETRY_POLL_TIMEOUT)
            assert finishing.is_alive(), lab.logs
        finally:
            release.set()
        for thread in (holding, finishing):
            thread.join(20)
            assert not thread.is_alive()

    assert qa._final_row(lab, row.lane_id) == (True, 0, "exit 0", {"Write": 1})
    assert not [line for line in lab.logs if "follower" in line]


def test_finish_gives_up_on_a_first_poll_that_never_returns(tmp_path):
    lab, row = qa._followed_lab(tmp_path, {})
    qa._put_batch(lab, row, 1, *qa._edits(row.runner, "t1"))
    with hung_listing(lab.storage) as listing:
        lab.worker.poll_followers()
        assert listing.entered.wait(10)
        began = time.monotonic()
        lab.worker._finish_follower(row, "reported")
        assert time.monotonic() - began < qa_cloud.FOLLOWER_FINISH_LIMIT + 2
        assert not listing.release.is_set()
    assert [line for line in lab.logs if "follower" in line] == [
        f"qa lane 1 of {row.run_id}: telemetry follower finish failed (TimeoutError)"
    ]


def test_late_hand_over_keeps_the_events_of_a_finished_row(tmp_path, monkeypatch, replay_root):
    handover = qa._HandoverLab(tmp_path, replay_root, monkeypatch)
    lab, row, worker = handover.lab, handover.row, handover.lab.worker
    lane = worker._followers[row.lane_id]

    def stored():
        return lab.run.rows("SELECT harness, events, finished_at, exit_code FROM job_telemetry")

    [(_, events, *unfinished)] = stored()
    assert events > 1 and unfinished == [None, None]
    qa._put_batch(lab, row, 1, said("batch one"))
    with worker._stream_lock:
        worker.poll_followers()
        wait_for(lambda: lane.follower.has_session)
        worker._finish_follower(row, "reported")
        [(_, *final)] = stored()
        assert (final[0], final[2]) == (events, 0) and final[1] is not None
    lane.poll_thread.join(10)
    assert not lane.poll_thread.is_alive()
    assert stored() == [("claude", *final)]

    records = handover.records()
    handover.activity.say("legacy two")
    lab.worker = lab.new_worker()
    lab.worker._owe_activity(row)
    lab.worker.stream_activity()
    assert (handover.records(), stored()) == (records, [("claude", *final)])


def lane_snapshot(lab, lane):
    with lab.run.queue.connect() as connection:
        (row,) = map(dict, connection.execute(
            "SELECT * FROM job_telemetry WHERE job_id = ?", (lane.lane_id,)
        ))
    return row, (Path(row["replay_dir"]) / "stream.jsonl").read_bytes()


def replay_call_ids(stream):
    return [record["call_id"] for record in map(json.loads, stream.splitlines()) if record["kind"] == "tool_start"]


@pytest.mark.parametrize("restart", [False, True], ids=["same-worker", "restarted"])
@pytest.mark.parametrize(("runner", "tool"), [("claude-cloud", "Write"), ("cursor-cloud", "edit")])
def test_retried_cloud_lane_isolates_each_attempt(tmp_path, replay_root, runner, tool, restart):
    lab, first = qa._followed_lab(tmp_path, qa._progress_env(replay_root), runner)
    edits = qa._edits(runner, "original")
    qa._put_batch(lab, first, 1, *edits)
    qa._settle_followers(lab)
    lab.broken[(0, 1)] = lambda result: result.pop("commit")
    lab.silent = {(0, 2)}
    lab.tick(2)

    dropped, retry = lab.worker._lanes(first.run_id)
    assert (dropped.state, retry.state, retry.attempt, retry.lane_no) == ("dropped", "running", 2, 2)
    assert retry.lane_id != first.lane_id
    assert qa._final_row(lab, first.lane_id) == (True, *qa._LANE_EXITS["dropped"], {tool: 1})
    before, original = lane_snapshot(lab, first)
    assert replay_call_ids(original) == ["original"]
    lab.storage.listed.clear()
    qa._put_batch(lab, retry, 1, *qa._edits(runner, "retry"))
    qa._settle_followers(lab)
    assert qa._final_row(lab, retry.lane_id) == (False, None, None, {tool: 1})
    if restart:
        qa._restart(lab)

    next_seq = len(edits) + 1
    qa._put_batch(lab, first, next_seq, *qa._edits(runner, "late"), batch=2)
    qa._put_batch(lab, retry, next_seq, *qa._edits(runner, "resumed"), batch=2)
    qa._put_batch(lab, retry, 2 * len(edits) + 1, *qa._edits(runner, "misbound"), job_id=first.lane_id, batch=3)
    qa._settle_followers(lab)
    assert any("refused: job_id_mismatch" in line for line in lab.logs)
    lab.silent.clear()
    lab.tick(2)

    assert lab.header()["result"] == "PASS"
    assert lab.lanes()[1][3] == "reported"
    assert set(qa._telemetry_listings(lab)) == {cloud.telemetry_prefix(lane_prefix(qa.REPO, retry.run_id, 2), 2)}
    assert lane_snapshot(lab, first) == (before, original)
    assert qa._final_row(lab, retry.lane_id) == (True, *qa._LANE_EXITS["reported"], {tool: 2})
    after, stream = lane_snapshot(lab, retry)
    assert before["parent_job_id"] == after["parent_job_id"] == first.job_id
    assert before["replay_dir"] != after["replay_dir"]
    assert after["events"] == 2 * len(edits)
    assert replay_call_ids(stream) == ["retry", "resumed"]


@pytest.mark.parametrize("state", ["reported", "cancelled", "timed-out"])
@pytest.mark.parametrize(("runner", "tool"), [("claude-cloud", "Write"), ("cursor-cloud", "edit")])
def test_final_cloud_row_survives_late_batches_restart_and_sweep(tmp_path, replay_root, monkeypatch, runner, tool, state):
    lab = qa.Lab(tmp_path, lanes=1, runners=(runner,), gate="block")
    lab.worker.environ = qa._progress_env(replay_root)
    qa._ready_thread(lab)
    lab.silent.add((0, 1))
    lab.tick()
    lane = qa._only_lane(lab)
    assert lane.runner == runner
    if state == "reported":
        lab.silent.clear()
    elif state == "cancelled":
        qa._cancel_by_new_head(lab)
    else:
        lab.run.now[0] = lane.started_at + 300
    edits = qa._edits(runner, "final")
    qa._put_batch(lab, lane, 1, *edits, final=True)
    lab.tick()

    assert qa._only_lane(lab).state == state
    assert qa._final_row(lab, lane.lane_id) == (True, *qa._LANE_EXITS[state], {tool: 1})
    row, stream = lane_snapshot(lab, lane)
    assert row["events"] == len(edits)
    assert replay_call_ids(stream) == ["final"]
    qa._put_batch(lab, lane, len(edits) + 1, *qa._edits(runner, "late"), batch=2, turns=99)
    lab.tick()
    lab.worker.poll_followers()
    lab.worker.stream_activity()
    assert lane_snapshot(lab, lane) == (row, stream)
    qa._restart(lab)
    lab.tick()

    at_delete = []
    delete = lab.storage.delete_prefix

    def record_delete(prefix):
        at_delete.append(lane_snapshot(lab, lane))
        return delete(prefix)

    monkeypatch.setattr(lab.storage, "delete_prefix", record_delete)
    lab.run.dispatcher.record_terminal(qa.REPO, lab.run.thread.base.ticket_id, "merged")
    lab.worker.sweep_bucket()
    assert at_delete == [(row, stream)]
    assert not qa.run_objects(lab, lane.run_id)
    assert lane_snapshot(lab, lane) == (row, stream)


def test_cloud_qa_telemetry_link_is_scoped_by_the_store_and_never_published(request, tmp_path, replay_root, no_rest):
    lab, brief = launch_cloud_lane(request, tmp_path, "claude-cloud", False, qa._progress_env(replay_root))
    config = qa._collector_config(brief)
    fields = config["fields"]
    signed = [fields[name] for name in ("policy", "x-amz-credential", "x-amz-signature")]
    (lane,) = lab.worker._lanes("run-784-claude-cloud")
    root = lane_prefix(qa.REPO, lane.run_id, lane.lane_no)
    statuses = []

    class Handler(parity.FakeS3Handler):
        def send_response(self, code, message=None):
            statuses.append(code)
            super().send_response(code, message)

    with parity.PolicyS3() as store, contextlib.ExitStack() as stack:
        store.RequestHandlerClass = Handler
        threading.Thread(target=store.serve_forever, daemon=True).start()
        stack.callback(store.shutdown)
        box = cloud_box(store, tmp_path / "box", config)
        box.write(parity.said("collector " + " ".join([store.url, *signed])))
        assert box.collector().pump()
        (key,) = store.objects
        raw = store.objects[key]
        assert key == cloud.batch_key(config["prefix"], 1, 1)
        assert b"collector" in raw and not any(value.encode() in raw for value in [store.url, *signed])
        for other in (
            cloud.telemetry_prefix(lane_prefix(qa.REPO, lane.run_id, 2), 1),
            cloud.telemetry_prefix(lane_prefix(qa.REPO, "other-run", 1), 1),
            cloud.telemetry_prefix(root, 2), root,
        ):
            assert not collect.post_multipart(store.url, fields, cloud.batch_key(other, 1, 1), raw, 5)
        assert statuses == [204, 403, 403, 403, 403]
        assert store.objects == {key: raw}
        lab.storage.objects[key] = raw

    qa._put_batch(lab, lane, 2, parity.said("host " + " ".join([config["url"], *signed]), "msg_2"), batch=2)
    qa._settle_followers(lab)
    live, records = live_lane(lab)
    assert live["events"] == 2
    assert [record["text"].split()[0] for record in records] == ["collector", "host"]
    qa._assert_reports_pass(lab)
    row, stream = lane_snapshot(lab, lane)
    state = telemetry.state_dir(lane.lane_id, "qa", lab.run.queue.path, lab.worker.environ)
    log = (state / telemetry.RAW_LOG_NAME).read_text()
    assert "collector" in log and "host" in log
    published = json.dumps([lab.logs, lab.posted, live, records, row]) + stream.decode() + log
    assert not any(value in published for value in [config["url"], store.url, *signed])


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
@pytest.mark.parametrize("failure", ["upload-refused", "refused-batches", "poll", "finish"])
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_telemetry_failure_leaves_the_lane_verdict_unchanged(request, tmp_path, monkeypatch, runner, failure, verdict):
    def report(lab):
        if verdict == "FAIL":
            lab.head_outcome["qa-1"] = "failed"
        lab.silent.clear()
        lab.tick(4)
        qa.assert_no_signed_link(lab)
        return lab.header()["result"], lab.run.rows("SELECT state, reason, result FROM qa_lanes ORDER BY lane_no")

    off, _ = qa._followed_lab(tmp_path / "off", {telemetry.TELEMETRY_ENV: "off"}, runner)
    baseline = report(off)
    assert baseline[0] == verdict
    assert not qa._telemetry_listings(off)

    lab, lane = qa._followed_lab(tmp_path / "on", {}, runner)
    config = qa._collector_config(lab.launched()[0].brief)
    if failure == "upload-refused":
        store = request.getfixturevalue("s3")
        box = cloud_box(store, tmp_path / "box", config)
        box.write(parity.said("upload") if runner == "claude-cloud" else parity.wrote("upload"))
        store.refuse = 1
        assert not box.collector().pump()
        assert store.refuse == 0 and not store.objects
    elif failure == "refused-batches":
        prefix = config["prefix"]
        lab.storage.objects[cloud.batch_key(prefix, 1, 1)] = b"x" * (cloud.BATCH_MAX_BYTES + 1)
        qa._put_batch(lab, lane, 2, said("wrong lane"), job_id="other")
        qa._put_batch(lab, lane, 3, said("wrong attempt"), attempt=2)
        lab.storage.objects[cloud.batch_key(prefix, 4, 4)] = b"{"
    else:
        def fail(*args, **kwargs):
            raise RuntimeError(config["url"])

        qa._put_batch(lab, lane, 1, *qa._edits(runner, "edit"))
        monkeypatch.setattr(cloud.CloudRunFollower, "poll_once" if failure == "poll" else "finish", fail)

    qa._settle_followers(lab)
    assert qa._telemetry_listings(lab) or failure == "poll"
    if failure == "refused-batches":
        for reason in ("not fetched (StorageError)", "job_id_mismatch", "attempt_mismatch", "invalid_header"):
            assert any(line.endswith(reason) for line in lab.logs)
        assert not qa.lane_telemetry(lab)
    assert report(lab) == baseline
    if failure in ("poll", "finish"):
        assert f"qa lane 1 of {lane.run_id}: telemetry follower {failure} failed (RuntimeError)" in lab.logs
