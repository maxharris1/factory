import contextlib
import json
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cloud_telemetry as cloud
from lib import telemetry
from lib.qa_storage import UploadLink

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
