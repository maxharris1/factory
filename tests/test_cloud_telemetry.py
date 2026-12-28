import base64
import contextlib
import importlib.util
import io
import fcntl
import itertools
import json
import os
import re
import resource
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlencode, urlsplit

import pytest

import test_cloud_dev as dev
from lib import cloud_telemetry as cloud
from lib import cloud_telemetry_collector as collect
from lib import pricing, suite_slot, telemetry
from lib.qa_storage import S3Storage, StorageError, UploadLink


def test_seq_buffer_dedupes_and_orders():
    buffer = cloud.SeqBuffer()
    one, two, three, four, five, seven, ten = (
        cloud.BatchEvent(n, {"original": n}) for n in (1, 2, 3, 4, 5, 7, 10)
    )
    replay = cloud.BatchEvent(3, {"original": False})
    assert buffer.push([three, four]) == []
    assert buffer.push([four, replay, five]) == []
    assert buffer.push([one, one]) == [one]
    assert buffer.push([ten, seven, one]) == []
    assert buffer.push([replay, two]) == [two, three, four, five]
    assert buffer.push([replay, seven]) == []
    assert buffer.next_seq == 6
    assert buffer.drain_final() == cloud.FinalDrain((seven, ten), ((6, 6), (8, 9)))
    assert buffer.next_seq == 11
    assert buffer.push([cloud.BatchEvent(8, {}), ten]) == []
    assert buffer.drain_final() == cloud.FinalDrain((), ())
    with pytest.raises(ValueError):
        buffer.push([cloud.BatchEvent(0, {})])


PREFIX = "dev/demo/job/telemetry/a2/"
KEY = PREFIX + "0000000001-0000000002.jsonl"


def test_batch_keys():
    assert cloud.telemetry_prefix("dev/demo/job/", 2) == PREFIX
    assert cloud.batch_key(PREFIX, 1, 2) == KEY
    assert cloud.parse_batch_key(KEY, expected_prefix=PREFIX) == (2, 1, 2)
    assert cloud.parse_batch_key(KEY, expected_prefix="dev/other/job/telemetry/a2/") is None
    for invalid in ("/" + KEY, "../" + KEY, KEY.replace("/a2/", "/a0/"), PREFIX + "more/" + KEY.split("/")[-1],
                    PREFIX + "1-2.jsonl", KEY + "\n", KEY.replace("0001-", "0003-")):
        assert cloud.parse_batch_key(invalid) is None
    for path, attempt in (("dev/job", 1), ("../", 1), ("/dev/", 1), ("dev/", True), ("dev/", 0)):
        with pytest.raises(ValueError):
            cloud.telemetry_prefix(path, attempt)


def batch(seqs=(1, 2), **changes):
    header = dict(v=1, job_id="job", attempt=2, harness="claude", source="transcript",
                  batch=1, first_seq=1, last_seq=2, final=False)
    rows = [{"seq": seq, "event": {"value": seq}} for seq in seqs]
    return "".join(json.dumps(row) + "\n" for row in [header | changes, *rows]).encode()


def parse(raw, key=KEY, **options):
    return cloud.parse_batch(key, raw, expected_job_id="job", expected_attempt=2, **options)


def test_parse_batch_refusals():
    raw = batch(model="demo", dropped=3)
    parsed = parse(raw, expected_prefix=PREFIX, expected_harness="claude", max_bytes=len(raw))
    assert parsed == cloud.ParsedBatch(
        KEY, cloud.BatchHeader(1, "job", 2, "claude", "transcript", 1, 1, 2, False, "demo", 3),
        (cloud.BatchEvent(1, {"value": 1}), cloud.BatchEvent(2, {"value": 2})),
    )
    assert parse(b"\xff" * (cloud.BATCH_MAX_BYTES + 1)).reason == "batch_too_large"
    assert parse(raw, max_bytes=len(raw) - 1).reason == "batch_too_large"
    assert parse(raw, KEY.replace("a2/", "a1/")).reason == "key_attempt_mismatch"
    assert parse(raw, expected_prefix="dev/else/job/telemetry/a2/").reason == "invalid_key"
    assert parse(raw, expected_harness="cursor").reason == "harness_mismatch"
    for payload, reason in (
        (b"", "empty_payload"), (b"\xff", "invalid_utf8"), (b"private", "invalid_header"),
        (raw + b"\n", "invalid_header"), (raw + b"{", "invalid_event"),
        (batch(job_id="other"), "job_id_mismatch"), (batch(attempt=3), "attempt_mismatch"),
        (batch(last_seq=3), "key_seq_mismatch"), (batch((1, 3)), "header_seq_mismatch"),
        (batch((1, 1)), "header_seq_mismatch"), (batch((2, 1)), "header_seq_mismatch"),
        (batch(()), "header_seq_mismatch"), (batch((True, 2)), "invalid_event"),
        (batch(range(1, cloud.BATCH_MAX_EVENTS + 2)), "too_many_events"),
    ):
        assert parse(payload) == cloud.BatchRefusal(KEY, reason)
    empty_key = cloud.batch_key(PREFIX, 0, 0)
    for control in ({"final": True}, {"source": "missing"}):
        assert parse(batch((), first_seq=0, last_seq=0, **control), empty_key).events == ()
    assert parse(batch((), first_seq=0, last_seq=0), empty_key).reason == "header_seq_mismatch"


@pytest.mark.parametrize("changes", [
    dict(v=True), dict(v=2), dict(attempt=2.0), dict(batch=False), dict(batch=0),
    dict(first_seq=True), dict(last_seq=-1), dict(final=0), dict(model=""), dict(model="x" * 129),
    dict(dropped=True), dict(dropped=-1), dict(harness=[]), dict(source={}), dict(source="unknown"),
    dict(turns=True), dict(turns=-1), dict(turns=1.5), dict(turns=1_000_001), dict(turns=None),
])
def test_invalid_header_types_and_bounds(changes):
    assert isinstance(parse(batch(**changes)), cloud.BatchRefusal)


def test_host_scrub_removes_form_fields():
    scrubber = cloud.CloudEventScrubber()
    for field in ("X-Amz-Signature", "x-amz-credential", "X-Amz-Security-Token", "AWSAccessKeyId", "policy"):
        text = f"""-F '{field}=unseen/one==' "{field}": "unseen two" ?{field}=unseen%2Fthree&ok=1"""
        clean = scrubber.scrub_text(text)
        assert "unseen" not in clean
        assert clean.count("[redacted]") == 3
        assert clean.endswith("&ok=1")

    url = "https://upload.invalid/bucket"
    access_id = "example-access"
    form = {"policy": "example+policy/==", "x-amz-signature": "example-signature",
            "x-amz-credential": access_id + "/date/region/s3/aws4_request", "session-token": "example-session"}
    metadata = {"key": KEY, "x-amz-date": "20261201T000000Z", "x-amz-algorithm": "AWS4-HMAC-SHA256"}
    scrubber.learn_upload_link(UploadLink(KEY, 512, 30, url, form | metadata))
    secrets = [url, access_id, *form.values()]
    assert set(secrets) <= set(scrubber.learned_env().values())
    assert not set(metadata.values()).intersection(scrubber.learned_env().values())
    values = [variant for s in secrets for variant in (s, quote(s, safe=""), s.replace("/", r"\/"))]
    stable = {"tool_use_id": "toolu_" + "ab12" * 10, "message": {"id": "msg_" + "cd34" * 10},
              "usage": {"input_tokens": 77}, "output": "approval policy: ask Max\n  10 passed in 0.2s\n"}
    event = stable | {"content": [{"text": " ".join(values)}]}
    assert scrubber.scrub_event(event) == stable | {"content": [{"text": " ".join([telemetry.HIDDEN] * len(values))}]}
    assert event["content"][0]["text"] == " ".join(values)


@pytest.mark.parametrize("value", [b"NaN", b"1e999", br'"\ud800"', b"[" * 1500 + b"]" * 1500])
def test_unusable_event_values_are_refused(value):
    raw = batch().replace(b'"value": 1', b'"value": ' + value)
    assert parse(raw) == cloud.BatchRefusal(KEY, "invalid_event")


def test_scrub_whole_learned_url_and_nested_form():
    scrubber = cloud.CloudEventScrubber()
    url = "https://upload.invalid/example?X-Amz-Signature=example"
    scrubber.learn_form(url, {})
    assert scrubber.scrub_text(url) == telemetry.HIDDEN
    assert scrubber.scrub_text(f"policy={url}&ok=1") == "policy=[redacted]&ok=1"
    assert scrubber.scrub_event({"form": {"Policy": "example"}}) == {"form": {"Policy": "[redacted]"}}
    assert "example" not in scrubber.scrub_text(r'{\"policy\":\"example\"}')
    assert scrubber.scrub_text("policy=[redacted]") == "policy=[redacted]"


class FakeS3(ThreadingHTTPServer):
    server_bind = TCPServer.server_bind  # HTTPServer's own looks the address up in DNS

    def __init__(self):
        self.posts, self.refuse, self.lose_reply, self.harness = [], 0, 0, "claude"
        self.job_id, self.attempt, self.prefix = "job", 2, PREFIX
        self.objects, self.gets = {}, []
        super().__init__(("127.0.0.1", 0), FakeS3Handler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/bucket"

    def batches(self):
        return [cloud.parse_batch(form["key"], raw, expected_job_id=self.job_id, expected_attempt=self.attempt,
                                  expected_harness=self.harness, expected_prefix=self.prefix)
                for form, raw in self.posts]

    def takes(self, form, raw):
        return True

    def seqs(self):
        return [event.seq for item in self.batches() for event in item.events]

    def wait_for(self, done):
        deadline = time.monotonic() + 10
        while not done(self.batches()):
            assert time.monotonic() < deadline, self.batches()
            time.sleep(0.02)


class FakeS3Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        message = message_from_bytes(b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        parts = [(part.get_param("name", header="content-disposition"), part.get_payload(decode=True))
                 for part in message.get_payload()]
        assert [name for name, _ in parts].index("file") == len(parts) - 1
        form, raw = {name: value.decode() for name, value in parts[:-1]}, parts[-1][1]
        if self.server.refuse:
            self.server.refuse -= 1
            self.send_response(503)
        elif not self.server.takes(form, raw):
            self.send_response(403)
        else:
            self.server.posts.append((form, raw))
            self.server.objects[form["key"]] = raw
            if self.server.lose_reply:
                self.server.lose_reply -= 1
                self.close_connection = True
                return
            self.send_response(204)
        self.end_headers()

    def do_GET(self):
        url = urlsplit(self.path)
        key = unquote(url.path).removeprefix("/bucket").lstrip("/")
        if key:
            self.server.gets.append(key)
            body = self.server.objects.get(key)
        else:
            (prefix,) = parse_qs(url.query)["prefix"]
            body = "<ListBucketResult>{}</ListBucketResult>".format("".join(
                f"<Contents><Key>{name}</Key><LastModified>2026-12-27T00:00:00Z</LastModified></Contents>"
                for name in sorted(self.server.objects.copy()) if name.startswith(prefix))).encode()
        self.send_response(404 if body is None else 200)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")

    def do_DELETE(self):
        self.server.objects.pop(unquote(urlsplit(self.path).path).removeprefix("/bucket/"), None)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def s3():
    server = FakeS3()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


FORM = {"key": "replaced", "policy": "example+policy/==", "x-amz-algorithm": "AWS4-HMAC-SHA256",
        "x-amz-credential": "example-access/20261227/region/s3/aws4_request", "x-amz-date": "20261227T000000Z",
        "x-amz-signature": "example-signature"}


class Sandbox:
    def __init__(self, tmp_path, s3):
        self.cwd = tmp_path / "check.out"
        self.cwd.mkdir()
        self.claude = tmp_path / ".claude"
        self.sessions = self.claude / "projects" / re.sub("[^A-Za-z0-9]", "-", str(self.cwd))
        self.sessions.mkdir(parents=True)
        self.state = tmp_path / "state"
        self.config = tmp_path / "config.json"
        self.settings = dict(url=s3.url, fields=FORM, prefix=PREFIX, job_id="job", attempt=2, harness="claude",
                             cwd=str(self.cwd), state_dir=str(self.state), claude_config_dir=str(self.claude))
        self.config.write_text(json.dumps(self.settings))
        self.clock = 1_700_000_000

    def write(self, *records, session="one"):
        path = self.sessions / f"{session}.jsonl"
        with path.open("a") as handle:
            handle.writelines(json.dumps(record) + "\n" for record in records)
        self.clock += 1
        os.utime(path, (self.clock, self.clock))
        return path

    def child(self, task, call, *records):
        folder = self.sessions / "one" / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"agent-{task}.meta.json").write_text(json.dumps({"toolUseId": call}))
        return self.write(*records, session=f"one/subagents/agent-{task}")

    def command(self, name, **env):
        clean = {key: value for key, value in os.environ.items() if key != "ORCH_TELEMETRY"}
        done = subprocess.run([sys.executable, "-I", collect.__file__, name, "--config", str(self.config)],
                              env=clean | env, capture_output=True, text=True, timeout=15)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")

    def collector(self, environ=(), **settings):
        self.state.mkdir(exist_ok=True)
        return collect.Collector(collect.Config(**self.settings | settings), dict(environ))


@pytest.fixture
def sandbox(tmp_path, s3):
    box = Sandbox(tmp_path, s3)
    yield box
    box.command("stop")


def said(text, ident="msg_1"):
    return {"type": "assistant", "message": {"id": ident, "content": [{"type": "text", "text": text}]}}


def texts(batches):
    return [event.event["message"]["content"][0]["text"] for item in batches for event in item.events]


def test_collector_claude_uploads_incrementally_and_final(sandbox, s3):
    sandbox.command("start", ORCH_TELEMETRY="off")
    assert not sandbox.state.exists()

    sandbox.write(said("one"))
    sandbox.command("start")
    s3.wait_for(lambda batches: texts(batches) == ["one"])
    sandbox.command("start")
    for text in ("two", "three"):
        sandbox.write(said(text))
        wrote = time.monotonic()
        s3.wait_for(lambda batches: texts(batches)[-1] == text)
        assert time.monotonic() - wrote < 5
    assert not any(item.header.final for item in s3.batches())

    sandbox.write(said("last"))
    began = time.monotonic()
    sandbox.command("stop")
    took = time.monotonic() - began
    batches = s3.batches()
    assert texts(batches) == ["one", "two", "three", "last"]
    assert [item.header.final for item in batches] == [False] * (len(batches) - 1) + [True]
    assert took < 10
    assert [item.header.batch for item in batches] == list(range(1, len(batches) + 1))
    assert {form["policy"] for form, _ in s3.posts} == {FORM["policy"]}
    assert {path.stat().st_mode & 0o077 for path in [sandbox.state, *sandbox.state.iterdir()]} == {0}
    sandbox.command("stop")
    assert len(s3.posts) == len(batches)


def test_collector_stop_flushes_without_a_running_collector(sandbox, s3):
    sandbox.write(said("only"))
    s3.refuse = 1
    sandbox.command("stop")
    assert [(texts([item]), item.header.final) for item in s3.batches()] == [(["only"], True)]


def test_collector_reports_a_missing_transcript_once(sandbox, s3):
    collector = sandbox.collector()
    assert collector.pump() and collector.report_missing() and collector.report_missing()
    assert [(item.header.source, item.events) for item in s3.batches()] == [("missing", ())]
    sandbox.write(said("late"))
    assert collector.pump()
    assert (s3.batches()[-1].header.source, s3.seqs()) == ("transcript", [1])


USAGE = {"input_tokens": 5, "cache_creation_input_tokens": 7, "cache_read_input_tokens": 11, "output_tokens": 13}


def tool_use(ident, name, **data):
    return {"type": "tool_use", "id": ident, "name": name, "input": data}


def tool_result(ident, content, **more):
    return {"type": "tool_result", "tool_use_id": ident, "content": content, **more}


def test_collector_claude_normalization(sandbox, s3):
    for duration in (True, -1, 1.5, "515"):
        assert "thinking_duration_ms" not in collect.normalize_claude_record(
            said("hello") | {"thinkingDurationMs": duration}, str)
    todos = [{"content": "Ship", "activeForm": "Shipping", "status": "in_progress", "id": "private"}]
    long_output = "h" * 9000 + "private" + "t" * 20000 + "\n2 passed in 1s"
    private = [
        {"type": "user", "message": {"role": "user", "content": "private prompt"}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "private prompt"}]}},
        *({"type": kind, "message": {"content": [{"type": "text", "text": "private"}]}, "prompt": "private"}
          for kind in ("api-request", "session-owner", "queue-operation", "last-prompt", "attachment", "system")),
    ]
    path = sandbox.write(
        *private,
        {"type": "assistant", "requestId": "private", "cwd": "private", "message": {
            "id": "msg_1", "model": "demo", "role": "assistant", "usage": USAGE | {"service_tier": "private"},
            "content": [{"type": "thinking", "thinking": "plan it", "signature": "private"},
                        {"type": "redacted_thinking", "data": "private"}, {"type": "text", "text": "hi \ud800\u2028"},
                        {"type": "server_tool_use", "input": "private"},
                        tool_use("t1", "Bash", command="pytest -q", description="Run tests", extra="private"),
                        tool_use("t2", "Edit", file_path="/w/a.py", old_string="private", new_string="private"),
                        tool_use("t3", "TodoWrite", todos=todos),
                        tool_use("t4", "Agent", description="Look", prompt="private", run_in_background=False)]}},
        {"type": "user", "toolUseResult": {"stdout": "private"}, "message": {"role": "user", "content": [
            {"type": "text", "text": "private"}, tool_result("t1", long_output),
            tool_result("t2", [{"type": "text", "text": "no"}, {"type": "image", "source": "private"}], is_error=True)]}},
    )
    with path.open("a") as handle:
        handle.write("{not json\n")
    sandbox.write(said("x" * cloud.BATCH_MAX_BYTES), said("after", "msg_2"))
    assert sandbox.collector().pump()

    (item,) = s3.batches()
    assert b"private" not in s3.posts[0][1]
    assert item.header.dropped == 2
    assistant, results, after = (event.event for event in item.events)
    assert assistant == {"type": "assistant", "message": {
        "id": "msg_1", "role": "assistant", "usage": USAGE, "content": [
            {"type": "thinking", "thinking": "plan it"}, {"type": "redacted_thinking"},
            {"type": "text", "text": "hi ?\u2028"},
            tool_use("t1", "Bash", command="pytest -q", description="Run tests"),
            tool_use("t2", "Edit", file_path="/w/a.py"),
            tool_use("t3", "TodoWrite", todos=[{k: v for k, v in todos[0].items() if k != "id"}]),
            tool_use("t4", "Agent", description="Look", run_in_background=False)]}}
    clipped = results["message"]["content"][0].pop("content")
    assert clipped.startswith("h" * 8192 + "\n...[truncated]...\n") and clipped.endswith("\n2 passed in 1s")
    assert results == {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "is_error": False}, tool_result("t2", "no", is_error=True)]}}
    assert after == {"type": "assistant", "message": {
        "id": "msg_2", "role": "assistant", "content": [{"type": "text", "text": "after"}]}}

    results["message"]["content"][0]["content"] = clipped
    summary = telemetry.Summary("claude", telemetry.Scrubber({}))
    for now, event in enumerate((assistant, results, after)):
        summary.feed(event, float(now))
    assert (summary.turns, summary.commands, summary.files_touched) == (2, 1, 1)
    assert (summary.tests_passed, summary.tests_failed) == (2, 0)

    counted = collect.normalize_claude_record(json.loads(path.read_text().splitlines()[len(private)]), str,
                                              counters_only=True)
    assert counted["message"]["usage"] == USAGE
    assert not re.search("plan it|hi |Ship|Look|Run tests", json.dumps(counted))


def queued(prompt):
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt}}


def notification(*tags):
    return queued("\n".join(("<task-notification>", *(f"<{tag}>{text}</{tag}>" for tag, text in tags),
                             "</task-notification>")))


def test_collector_claude_subagents_and_task_notifications(sandbox, s3):
    def asked(ident, model, *blocks):
        return {"type": "assistant", "message": {"id": ident, "model": model, "usage": USAGE, "content": list(blocks)}}

    def answered(*blocks):
        return {"type": "user", "message": {"role": "user", "content": list(blocks)}}

    def child(name, *records):
        path = sandbox.sessions / "one" / "subagents" / f"agent-{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        return path

    def uploaded():
        return [event.event for item in s3.batches() for event in item.events]

    def launched(ident, background):
        return tool_use(ident, "Agent", description="Look", run_in_background=background)

    sandbox.write(asked("msg_0", "<synthetic>", {"type": "text", "text": "stub"}))
    collector = sandbox.collector()
    assert collector.pump()
    main = [asked("msg_1", "claude-main", launched("t1", True), launched("t2", False)),
            answered(tool_result("t1", "launched"))]
    sandbox.write(
        *main,
        notification(("task-id", "a1"), ("tool-use-id", "t1"), ("output-file", "/private"), ("status", "completed"),
                     ("summary", "private"), ("result", "private <status>failed</status>"), ("usage", "private")),
        queued("private"),
        queued([{"type": "text", "text": "private"}]),
        notification(("task-id", "a1"), ("tool-use-id", "t1"), ("summary", "private <status>failed</status>")),
        notification(("status", "failed"), ("task-id", "private")),
    )
    first = [asked("msg_2", "claude-sub", tool_use("s1", "Read", file_path="/w/a.py")),
             answered(tool_result("s1", "contents"))]
    second = [asked("msg_3", "claude-sub", {"type": "text", "text": "done"})]
    prompt = {"type": "user", "message": {"role": "user", "content": "private"}}
    one, two = child("a1", prompt, *first), child("a2", prompt, *second)
    one.with_suffix(".meta.json").write_text(json.dumps({"toolUseId": "t1", "description": "private"}))
    outside = sandbox.cwd / "outside.jsonl"
    outside.write_text(json.dumps(said("private")) + "\n")
    (one.parent / "agent-x.jsonl").symlink_to(outside)
    (one.parent / "agent-x.meta.json").write_text(json.dumps({"toolUseId": "t1"}))
    assert collector.pump()

    def normalized(records, **tag):
        return [collect.normalize_claude_record(record, str) | tag for record in records]

    ended = {"type": "system", "subtype": "task_notification", "task_id": "a1", "tool_use_id": "t1",
             "status": "completed"}
    before = uploaded()
    assert before[1:] == [*normalized(main), ended, *normalized(first, parent_tool_use_id="t1")]

    for unusable in ("{", json.dumps({"toolUseId": "private id"}), json.dumps(["t2"])):
        two.with_suffix(".meta.json").write_text(unusable)
        assert collector.pump() and uploaded() == before
    two.with_suffix(".meta.json").write_text(json.dumps({"toolUseId": "t2"}))
    collector = sandbox.collector()
    assert collector.pump()
    echo = {"type": "user", "message": {"role": "user", "content": []}, "parent_tool_use_id": "t2"}
    assert uploaded() == [*before, echo, *normalized(second, parent_tool_use_id="t2")]
    assert collector.state.dropped == 0
    assert not any(b"private" in raw for _, raw in s3.posts)
    models = [item.header.model for item in s3.batches()]
    assert models == [None] + ["claude-main"] * (len(models) - 1)

    summary = telemetry.Summary("claude", telemetry.Scrubber({}))
    for now, event in enumerate(uploaded()):
        summary.feed(event, float(now))
    assert {ident: agent["status"] for ident, agent in summary.live.subagents.items()} == {
        "t1": "finished", "t2": "running"}
    assert (summary.tokens_in, summary.tokens_out) == (4 * (5 + 7 + 11), 4 * 13)


def timed(second, record):
    return record | {"timestamp": f"2026-12-27T12:00:{second:02d}.000Z"}


def test_collector_claude_merges_session_files_by_record_time(sandbox, s3):
    def line(n):
        return timed(n, said(str(n))) | {"padding": "x" * 500}

    sandbox.write(said("main"), line(1), line(5), timed(2, said("late")), said("bad") | {"timestamp": "?"})
    sandbox.child("a1", "t1", said("child"), line(2), line(3), line(4), line(5), line(6))
    sandbox.child("a2", "t2", timed(3, said("tie")))
    s3.lose_reply = 1
    assert not sandbox.collector(max_bytes=1630).pump()
    assert sandbox.collector(max_bytes=1630).pump()
    assert s3.posts[0] == s3.posts[1]
    batches = s3.batches()[1:]
    expected = ["main", "child", "1", "2", "3", "tie", "4", "5", "late", "bad", "5", "6"]
    assert texts(batches) == expected
    assert [event.seq for item in batches for event in item.events] == list(range(1, len(expected) + 1))
    assert not any(item.header.final for item in batches)
    assert len(batches) > 1 and all(len(raw) <= 1630 for _, raw in s3.posts)
    sandbox.write(timed(3, said("behind")))
    sandbox.child("a1", "t1", timed(2, said("later")))
    assert sandbox.collector().pump(final=True)
    assert texts(s3.batches()[-1:]) == ["behind", "later"]
    assert s3.batches()[-1].header.final


@pytest.mark.parametrize("counters", [False, True])
def test_collector_claude_ends_subagents_from_their_final_reply(host, sandbox, s3, counters):
    def reply(n, ident, text):
        record = said(text, ident)
        record["message"].update(stop_reason="end_turn", usage=USAGE)
        return timed(n, record)

    launch = timed(1, {"type": "assistant", "thinkingDurationMs": 515, "message": {
        "id": "launch", "content": [{"type": "thinking", "thinking": "working"},
                                    tool_use("t1", "Agent", run_in_background=True),
                                    tool_use("t2", "Task", run_in_background=False)]}})
    sandbox.write(launch, timed(5, notification(("task-id", "a1"), ("status", "completed"))))
    sandbox.child("a1", "t1", reply(3, "bg", "visible"))
    sandbox.child("a2", "t2", reply(2, "fg", "private one"), reply(4, "fg", "private two"))
    assert sandbox.collector(counters_only=counters, max_bytes=1630).pump()
    sandbox.write(timed(6, notification(("task-id", "a2"), ("status", "completed"))),
                  timed(7, notification(("task-id", "other"), ("status", "stopped"))))
    sandbox.child("a2", "t2", reply(8, "fg", "private three"))
    assert sandbox.collector(counters_only=counters).pump()

    events = sent(s3.batches())
    thinking, first, background, ended, second, foreground_end, stopped, third = events
    assert thinking["thinking_duration_ms"] == 515
    assert background["message"]["content"] == [{"type": "text", "text": "" if counters else "visible"}]
    assert first == second == third == {"type": "assistant", "parent_tool_use_id": "t2",
                                       "message": {"id": "fg", "content": [], "usage": USAGE}}
    assert ended == {"type": "system", "subtype": "task_notification", "task_id": "a1",
                     "tool_use_id": "t1", "status": "completed"}
    assert foreground_end == ended | {"task_id": "a2", "tool_use_id": "t2"}
    assert (stopped["task_id"], stopped["status"]) == ("other", "stopped")
    for _, raw in s3.posts:
        assert b"private" not in raw
        if counters:
            assert b"working" not in raw and b"visible" not in raw

    storage = MemoryStorage()
    storage.objects = {form["key"]: raw for form, raw in s3.posts}
    assert host.started(storage).finish(0)
    assert [r["duration_ms"] for r in host.records() if r["kind"] == "thinking"] == [515]
    assert [agent["status"] for agent in json.loads(host.row()["subagents"])] == ["finished", "finished"]
    assert host.row()["tokens_out"] == 2 * USAGE["output_tokens"]


@pytest.mark.parametrize(("name", "options", "background"), [
    ("Agent", {}, True),
    ("Task", {}, False),
    ("Agent", {"run_in_background": False}, False),
    ("Task", {"run_in_background": True}, True),
    ("Agent", {"run_in_background": "false"}, True),
    ("Task", {"run_in_background": "true"}, False),
])
def test_collector_claude_subagent_reply_visibility(sandbox, s3, name, options, background):
    launch = tool_use("t1", name, **options)
    sandbox.write(timed(1, {"type": "assistant", "message": {"content": [launch]}}))
    content = [{"type": "thinking", "thinking": "checking"}, {"type": "text", "text": "done"}]
    reply = {"id": "reply", "stop_reason": "end_turn", "usage": USAGE, "content": content}
    sandbox.child("a1", "t1", timed(2, {"type": "assistant", "message": reply, "thinkingDurationMs": 420}))
    assert sandbox.collector().pump(final=True)

    _, uploaded, ended = sent(s3.batches())
    assert uploaded["message"]["content"] == (content if background else [])
    assert uploaded.get("thinking_duration_ms") == (420 if background else None)
    assert ended["subtype"] == "task_notification"


def test_collector_claude_final_flush_ends_with_a_subagent(sandbox, s3):
    sandbox.write(said("main"))
    folder = sandbox.sessions / "one" / "subagents"
    folder.mkdir(parents=True)
    for name in ("a1", "a2"):
        (folder / f"agent-{name}.jsonl").write_text(json.dumps(said(name)) + "\n")
    (folder / "agent-a1.meta.json").write_text(json.dumps({"toolUseId": "t1"}))
    sandbox.command("stop")
    assert [(texts([item]), item.header.final) for item in s3.batches()] == [(["main", "a1"], True)]


def test_collector_resume_rotation_no_feedback(sandbox, s3):
    path = sandbox.write(said("one"), said("two"))
    with path.open("a") as handle:
        handle.write(json.dumps(said("three"))[:-5])
    assert sandbox.collector().pump()
    assert texts(s3.batches()) == ["one", "two"]

    with path.open("a") as handle:
        handle.write(json.dumps(said("three"))[-5:] + "\n")
    resumed = sandbox.collector()
    s3.refuse = 1
    assert not resumed.pump()
    assert resumed.pump()
    assert texts(s3.batches()) == ["one", "two", "three"]

    sandbox.write(said("four"))
    sandbox.write(said("five"), session="two")
    assert resumed.pump()
    sandbox.write(said("six"), session="two")
    resumed = sandbox.collector()
    assert resumed.pump()
    assert texts(s3.batches()) == ["one", "two", "three", "four", "five", "six"]

    posts = len(s3.posts)
    for collector in (resumed, resumed, sandbox.collector()):
        assert collector.pump() and collector.report_missing()
    assert len(s3.posts) == posts

    sandbox.write(*(said(str(n) * 700) for n in range(9)), session="two")
    assert sandbox.collector(max_bytes=4096).pump()
    assert len(s3.posts) > posts + 1 and max(len(raw) for _, raw in s3.posts) <= 4096
    assert s3.seqs() == list(range(1, 16))
    assert [item.header.batch for item in s3.batches()] == list(range(1, len(s3.posts) + 1))


def test_collector_restart_after_a_lost_reply_keeps_each_seq(sandbox, s3):
    sandbox.write(said("A"))
    s3.lose_reply = 1
    assert not sandbox.collector().pump()
    sandbox.write(said("A2"))
    sandbox.write(said("B"), session="two")
    assert sandbox.collector().pump()

    (first, raw), (again, raw_again), *_ = s3.posts
    assert (first["key"], raw) == (again["key"], raw_again)
    stored = {form["key"]: raw for form, raw in s3.posts}
    assert len(stored) == len(s3.posts) - 1
    assert texts(s3.batches()[1:]) == ["A", "A2", "B"]
    assert s3.seqs()[1:] == [1, 2, 3]
    assert [item.header.batch for item in s3.batches()[1:]] == [1, 2, 3]


def test_collector_restart_after_a_lost_final_reply_still_ends_with_final(sandbox, s3):
    sandbox.write(said("one"))
    s3.lose_reply = 1
    collector = sandbox.collector()
    assert not collector.pump(final=True)
    sandbox.command("start")
    s3.wait_for(lambda batches: len(batches) == 2)
    sandbox.write(said("two"))
    sandbox.command("stop")
    batches = s3.batches()
    assert texts(batches[1:]) == ["one", "two"]
    assert s3.posts[0] == s3.posts[1]
    assert batches[-1].header.final


SECRET_ENV = {
    "DEMO_TOKEN": "example/token+one", "db_passwd": "it's \"quoted\"", "ORCH_JOB_PROOF": "example-proof",
    "SIGNING_PRIVATE": "example-line-one\nexample-line-two\n}", "EMPTY_KEY": "", "QUOTED_KEY": '""',
    "USE_AUTH": "true", "XDG_SESSION_TYPE": "wayland", "PLAIN": "visible",
}
LEAK_PARTS = ("example", "quoted", "unlearned", "127.0.0.1")


def leaked(url):
    secrets = [url, FORM["policy"], FORM["x-amz-signature"], FORM["x-amz-credential"], "example-access",
               "example/token+one", "it's \"quoted\"", "its quoted", "example-proof", "example-line-one",
               "example-line-two"]
    leaks = " ".join(variant for secret in secrets for variant in (
        secret, quote(secret, safe=""), quote(secret), quote_plus(secret), secret.replace("/", r"\/"),
        json.dumps(secret)))
    return leaks + " x-amz-signature=unlearned 'policy': 'unlearned'"


def test_collector_redacts_before_upload(sandbox, s3):
    assert collect._SECRET_NAME.pattern == telemetry._SECRET_NAME.pattern
    assert collect._RUN_SECRETS == telemetry._RUN_SECRETS
    assert collect._FLAG_VALUES == telemetry._FLAG_VALUES
    assert collect._OFF == telemetry._OFF
    assert collect._FORM_ASSIGNMENT.pattern == cloud._FORM_ASSIGNMENT.pattern

    environ = SECRET_ENV | {"PWD": str(sandbox.cwd)}
    leaks = leaked(s3.url)
    kept = f"true wayland visible {sandbox.cwd}/lib/a.py {{}} approval policy: ask"
    ident = "toolu_" + "ab12" * 10
    sandbox.write(
        {"type": "assistant", "message": {"id": "msg_" + "cd34" * 10, "usage": USAGE, "content": [
            {"type": "text", "text": leaks + kept}, {"type": "thinking", "thinking": leaks + kept},
            tool_use(ident, "Bash", command=leaks + kept, description=leaks),
            tool_use("t2", "TodoWrite", todos=[{"content": leaks, "status": "pending"}])]}},
        {"type": "user", "message": {"content": [tool_result(ident, "x" * 8180 + leaks + "y" * 30000 + kept)]}},
    )
    assert sandbox.collector(environ).pump()

    raw = s3.posts[0][1].decode()
    for part in LEAK_PARTS:
        assert part not in raw
    assistant, results = (event.event["message"] for event in s3.batches()[0].events)
    assert (assistant["id"], assistant["usage"]) == ("msg_" + "cd34" * 10, USAGE)
    text, thinking, bash, todo = assistant["content"]
    assert text["text"] == thinking["thinking"] == bash["input"]["command"]
    assert text["text"].endswith(kept) and results["content"][0]["content"].endswith(kept)
    assert bash["id"] == results["content"][0]["tool_use_id"] == ident
    assert todo["input"]["todos"][0]["status"] == "pending"


def ansi_c(text):
    """`text` as `printf %q` writes it in the C locale."""
    named = {"'": "\\'", "\n": "\\n", "\t": "\\t", "\\": "\\\\"}
    return "$'" + "".join(f"\\{byte:03o}" if byte > 126 else named.get(chr(byte), chr(byte))
                          for byte in text.encode()) + "'"


def hex_json(text):
    """`text` as JSON with every ASCII symbol escaped, as HTML-safe encoders write it."""
    return '"' + "".join(json.dumps(c)[1:-1] if c.isalnum() or not " " <= c <= "~" else f"\\u{ord(c):04x}"
                         for c in text) + '"'


@pytest.mark.parametrize("secret", [
    "sample'canary-here", 'sample"canary-here', "sample\\canary-here", "sample canary$here", "sample$'canary-here",
    "sample/canary+here", "samplé&canary\U0001f600here", "sample\ncanary\there", "'canary-here'",
])
@pytest.mark.parametrize("quoted", [
    str, shlex.quote, lambda v: shlex.quote(shlex.quote(v)), lambda v: json.dumps(shlex.quote(v)),
    lambda v: shlex.quote(json.dumps(v)), lambda v: json.dumps(json.dumps(v)), repr, ansi_c,
    lambda v: "'" + v.replace("'", "'\\''") + "'", lambda v: re.sub(r"([^\w\n])", r"\\\1", v),
    lambda v: quote(v, safe=""), lambda v: quote(v).lower(), hex_json,
    quote_plus, lambda v: quote_plus(v).lower(), lambda v: quote(quote(v, safe=""), safe=""),
    lambda v: quote_plus(quote_plus(v)), lambda v: quote_plus(json.dumps(v)), lambda v: quote_plus(shlex.quote(v)),
], ids=["raw", "shell", "shell-shell", "json-shell", "shell-json", "json-json", "repr", "ansi-c", "xtrace",
        "backslash", "percent", "percent-lower", "json-hex", "form", "form-lower", "percent-percent", "form-form",
        "form-json", "form-shell"])
def test_redactor_covers_quoted_secrets(secret, quoted):
    redact = collect.Redactor("http://127.0.0.1/bucket", {}, {"DB_PASSWORD": secret})
    text = redact(f"before {quoted(secret)} after")
    assert not re.search("sampl|canary|here", text)
    assert text.startswith("before ") and text.endswith(" after")


def test_redactor_keeps_text_that_only_resembles_a_secret():
    redact = collect.Redactor("http://127.0.0.1/bucket", {}, {"DB_PASSWORD": "sam'ple\nhere"})
    for text in ("sam ple here", "'sam' 'ple' 'here'", "samplenhere", "it's \\n \"fine\" $'x' %27"):
        assert redact(text) == text


def test_redactor_stays_fast_on_long_quoting_runs_and_long_secrets():
    environ = {f"KEY_{n}": f"{n}/+example" * 200 for n in range(5)}
    began = time.monotonic()
    redact = collect.Redactor("http://127.0.0.1/bucket", {}, environ)
    for text in ("\\" * 200_000, "%27" * 50_000, "$'" * 100_000, "0/+example" * 20_000, "0" + "'" * 200_000,
                 "0" + "%25" * 70_000, "0%252527" * 25_000):
        redact(text)
    assert time.monotonic() - began < 10


def test_collector_redacts_tool_names(sandbox, s3):
    environ = {"DEMO_SECRET": "canary_project"}
    names = ("mcp__demo__canary_project", "mcp__demo__other", "Bash")
    sandbox.write({"type": "assistant", "message": {"id": "msg_1", "content": [
        tool_use(f"t{n}", name) for n, name in enumerate(names)]}})
    assert sandbox.collector(environ).pump()
    assert b"canary" not in s3.posts[0][1]
    blocks = s3.batches()[0].events[0].event["message"]["content"]
    assert [block["name"] for block in blocks] == ["mcp__demo__[redacted]", "mcp__demo__other", "Bash"]


@pytest.mark.parametrize("mode", ["full", "counters"])
def test_collector_redacts_claude_ids_and_keeps_their_links(sandbox, s3, mode):
    def record(kind, *blocks, **more):
        return {"type": kind, "message": {"role": kind, "content": list(blocks), **more}}

    launch, run = "toolu_canary_project", "toolu_run_canary_project"
    folder = sandbox.sessions / "one" / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-a3.meta.json").write_text(json.dumps({"toolUseId": launch}))
    (folder / "agent-a3.jsonl").write_text("".join(json.dumps(item) + "\n" for item in (
        record("assistant", tool_use(run, "Bash", command="pytest -q"), id="msg_canary_project", usage=USAGE),
        record("user", tool_result(run, "2 passed in 1s")))))
    sandbox.write(
        record("assistant", tool_use(launch, "Agent", description="Look", run_in_background=True), id="msg_1"),
        *(notification(("task-id", "a3"), ("tool-use-id", ident), ("status", status))
          for ident, status in ((launch, "completed"), ("toolu_send", "stopped"))))
    assert sandbox.collector({"DEMO_SECRET": "canary_project", "ORCH_TELEMETRY": mode}).pump()

    assert not any(b"canary" in raw for _, raw in s3.posts)
    launched, *ended, ran, result = (event.event for item in s3.batches() for event in item.events)
    call = "toolu_[redacted]"
    assert launched["message"]["content"][0]["id"] == call
    assert [(event["tool_use_id"], event["status"]) for event in ended] == [(call, "completed"), (call, "stopped")]
    assert ran["parent_tool_use_id"] == result["parent_tool_use_id"] == call
    assert ran["message"]["id"] == "msg_[redacted]"
    (used,), (answer,) = ran["message"]["content"], result["message"]["content"]
    assert used["id"] == answer["tool_use_id"] == "toolu_run_[redacted]"
    assert answer["content"] == ("2 passed" if mode == "counters" else "2 passed in 1s")


def test_collector_counters_mode_uploads_counts_without_tool_output(sandbox, s3):
    assert collect._TEST_COMMAND.pattern == telemetry._TEST_COMMAND.pattern
    assert collect._SUITE_SLOT.pattern == suite_slot._HELPER_RE.pattern
    calls = [
        ("Read", {"file_path": "/w/doc.md"}, "Synthetic document content from Read\n7 failed", False),
        ("Bash", {"command": "cat doc.md"}, "Synthetic document content from cat\n8 failed", False),
        ("mcp__demo__get", {}, [{"type": "text", "text": "Synthetic document content from mcp"}], True),
        ("Bash", {"command": "pytest -q"}, "Synthetic traceback\n1 failed, 9 passed\n"
                                           "== 2 failed, 5 passed, 1 error in 3s", True),
        ("Bash", {"command": "cargo test"}, "Synthetic\ntest result: ok. 3 passed; 0 failed; 1 ignored\n"
                                            "test result: FAILED. 4 passed; 2 failed; 0 ignored", True),
        ("Bash", {"command": "bin/suite-slot make x"}, "ORCH-SUITE-SLOT: waited 12s, running\nSynthetic", False),
    ]
    environ = {"ORCH_TELEMETRY": "counters"}
    records = []
    for n, (name, data, output, error) in enumerate(calls):
        records += [{"type": "assistant", "message": {"id": f"msg_{n}", "usage": USAGE, "content": [
                        {"type": "text", "text": "Synthetic"}, tool_use(f"t{n}", name, **data)]}},
                    {"type": "user", "message": {"content": [tool_result(f"t{n}", output, is_error=error)]}}]
    for record in records:
        sandbox.write(record)
        assert sandbox.collector(environ).pump()

    assert not any(b"Synthetic" in raw for _, raw in s3.posts)
    events = [event.event for item in s3.batches() for event in item.events]
    results = [event["message"]["content"][0] for event in events if event["type"] == "user"]
    assert [(item["tool_use_id"], item["is_error"]) for item in results] == [
        (f"t{n}", call[3]) for n, call in enumerate(calls)]
    assert [item["content"] for item in results[:3]] == ["", "", ""]

    def summary(stream):
        found = telemetry.Summary("claude", telemetry.Scrubber({}))
        for now, event in enumerate(stream):
            found.feed(event, float(now))
        return (found.turns, found.commands, found.test_runs, found.tests_passed, found.tests_failed,
                found.suite_wait_seconds, found.tokens_out, dict(found.tool_calls))

    for upto in range(2, len(records) + 1, 2):
        assert summary(events[:upto]) == summary(records[:upto])
    assert summary(events)[2:6] == (2, 7, 2, 12)


class MemoryStorage:
    def __init__(self):
        self.objects, self.fetched, self.broken = {}, [], set()

    def put(self, first, *events, raw=None, **header):
        last = first + len(events) - 1 if events else first
        rows = [dict(v=1, job_id="job", attempt=2, harness="claude", source="transcript", batch=1,
                     first_seq=first, last_seq=last, final=False) | header,
                *({"seq": seq, "event": event} for seq, event in enumerate(events, first))]
        key = cloud.batch_key(PREFIX, first, last)
        self.objects[key] = raw or "".join(json.dumps(row) + "\n" for row in rows).encode()
        return key

    def list_keys(self, prefix):
        if "list" in self.broken:
            raise StorageError("list failed at https://upload.invalid/private")
        return [key for key in self.objects if key.startswith(prefix)]

    def fetch(self, key, dest, max_bytes):
        self.fetched.append(key)
        if key in self.broken:
            raise StorageError(f"fetch {key}: HTTP 503")
        if len(self.objects[key]) > max_bytes:
            raise StorageError(f"fetch {key}: more than {max_bytes} bytes")
        dest.write_bytes(self.objects[key])
        return True


class Host:
    def __init__(self, tmp_path, replay_base, bot="claude-bot"):
        self.db, self.log, self.root = tmp_path / "orch.db", [], replay_base / "replay"
        self.replay = self.root / bot / "job"
        for path, mode in ((self.root, 0o755), (self.replay.parent, 0o750)):
            path.mkdir()
            path.chmod(mode)

    def follow(self, storage, *, environ=(), bot="claude-bot", harness="claude", **options):
        options = dict(background=False) | options
        return cloud.CloudRunFollower(
            storage, connect=lambda: sqlite3.connect(self.db), database=self.db, job_id="job", attempt=2, bot=bot,
            repo="acme/demo", harness=harness, artifact_prefix="dev/demo/job/", log=self.log.append,
            environ={"ORCH_REPLAY_ROOT": str(self.root), "ORCH_JOB_STATE_DIR": "/nonexistent"} | dict(environ),
            **options)

    def started(self, storage, **options):
        follower = self.follow(storage, **options)
        assert follower.start()
        return follower

    def row(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return dict(connection.execute("SELECT * FROM job_telemetry WHERE job_id = 'job'").fetchone())

    def records(self):
        paths = [self.replay / name for name in ("stream.jsonl.1", "stream.jsonl")]
        return [json.loads(line) for path in paths if path.exists() for line in path.read_text().splitlines()]

    def texts(self):
        return [(item["seq"], item["text"]) for item in self.records()]


@pytest.fixture
def host(tmp_path):
    base = Path(tempfile.mkdtemp(prefix="replay-", dir="/tmp")).resolve()
    base.chmod(0o755)
    yield Host(tmp_path, base)
    shutil.rmtree(base)


def test_follower_delivery_duplicates_reordering_and_gaps(host):
    storage = MemoryStorage()
    follower = host.started(storage)
    storage.put(3, said("three"), said("four"))
    assert follower.poll_once() == 0
    storage.put(1, said("one"), said("two"))
    storage.put(1, said("one"), said("two"), said("three"), said("four"), said("five"))
    assert follower.poll_once() == 5
    five = list(enumerate(("one", "two", "three", "four", "five"), 1))
    assert host.texts() == five
    assert follower.poll_once() == 0
    assert len(storage.fetched) == 3

    storage.put(8, said("eight"))
    storage.put(7, said("seven"), dropped=2)
    assert follower.poll_once() == 0
    assert host.texts() == five
    assert follower.finish(0)
    assert host.texts() == [*five, (6, "seven"), (7, "eight")]
    assert host.row()["events"] == 7
    assert [line for line in host.log if "6-6" in line] and [line for line in host.log if "dropped 2" in line]


def test_follower_sets_model_from_header(host):
    storage = MemoryStorage()
    follower = host.started(storage)
    for seq, (model, expected) in enumerate(((None, None), ("<synthetic>", None), ("claude-main", "claude-main"),
                                            ("claude-other", "claude-main")), 1):
        storage.put(seq, said(str(seq)), **({"model": model} if model else {}))
        assert follower.poll_once() == 1
        assert follower._session.summary.model == expected
    assert follower.finish(0)
    assert host.row()["events"] == 4


def test_follower_takes_turns_from_the_batch_header(host, sandbox, s3):
    prompt = {"type": "user", "message": {"content": "private prompt"}}
    result = {"type": "user", "message": {"content": [tool_result("t1", "ok"), tool_result("t2", "ok")]}}
    sandbox.write(prompt | {"turnPosition": {"turnIndex": 1}}, said("first"), result, prompt, result, result)
    sandbox.child("a1", "t1", result)
    assert sandbox.collector(max_bytes=1460).pump()
    assert s3.batches()[-1].header.turns == 4
    assert len(s3.posts) > 1 and not any(b"private" in raw for _, raw in s3.posts)
    storage = MemoryStorage()
    storage.objects = {form["key"]: raw for form, raw in s3.posts}
    follower = host.started(storage)
    assert follower.poll_once() == 5
    assert host.row()["turns"] == 1
    storage.put(6, said("last", "msg_2"), turns=2)
    assert follower.finish(0)
    assert host.row()["turns"] == 4


def test_collector_claude_turns_start_from_the_recorded_index(sandbox, s3):
    def prompt(**position):
        return {"type": "user", "turnPosition": {"promptIndex": 0, **position}, "message": {"content": "private"}}

    result = {"type": "user", "message": {"content": [tool_result("t1", "ok")]}}
    collector = sandbox.collector()
    for records, turns in (([prompt(), result], 1), ([prompt(turnIndex=1), result], 3), ([prompt(turnIndex=1)], 3),
                           ([prompt(turnIndex=2), result], 5), ([prompt(turnIndex="9"), prompt(turnIndex=True)], 5)):
        sandbox.write(*records)
        assert collector.pump()
        assert collector.state.turns == turns


@pytest.mark.parametrize("background", [False, True])
def test_collector_claude_counts_only_a_foreground_subagents_prompt(sandbox, s3, background):
    launch = {"type": "assistant", "message": {"content": [tool_use("t1", "Agent", run_in_background=background)]}}
    sandbox.write(timed(1, launch))
    sandbox.child("a1", "t1", timed(2, {"type": "user", "message": {"role": "user", "content": "private prompt"}}))
    assert sandbox.collector().pump(final=True)
    echo = {"type": "user", "message": {"role": "user", "content": []}, "parent_tool_use_id": "t1"}
    assert sent(s3.batches())[1:] == ([] if background else [echo])
    assert not any(b"private" in raw for _, raw in s3.posts)


def test_follower_background_poll_streams_without_a_worker_tick(host):
    storage = MemoryStorage()
    follower = host.started(storage, background=True, poll_interval=0.01)
    storage.put(1, said("live"))
    deadline = time.monotonic() + 10
    while not (host.replay / "stream.jsonl").exists() or not host.texts():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    storage.put(2, said("last"))
    assert follower.finish(0)
    assert host.texts() == [(1, "live"), (2, "last")]


def dashboard():
    path = Path(cloud.__file__).parents[1] / "deploy" / "factory-dashboard-http.py"
    spec = importlib.util.spec_from_file_location("factory_dashboard_http_follower", path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server


def test_follower_worker_restart_rotation_and_last_event_id(host):
    storage = MemoryStorage()
    limit = 1500
    messages = [f"{n:02d} " + "x" * 60 for n in range(1, 31)]
    first = host.started(storage, max_log_bytes=limit)
    for n in range(1, 17):
        storage.put(n, said(messages[n - 1]))
    storage.put(17, {**said("half a mess"), "delta": True})
    assert first.poll_once() == 17
    before, seen = host.row(), host.texts()
    first.close()
    assert (host.replay / "stream.jsonl.1").exists()
    assert (seen[-1][0], before["finished_at"]) == (16, None)
    assert host.texts() == seen

    server = dashboard()
    direct = server.DirectSource(server.DirectConfig(host.db, Path(cloud.__file__).parents[1], 3))
    source = server._ReplaySource(direct, host.root)

    def follow(after, replay):
        with contextlib.ExitStack() as stack:
            ours, theirs = socket.socketpair()
            stack.enter_context(ours), stack.enter_context(theirs)
            out = io.BytesIO()
            server.follow_replay(source, "job", replay, after, out, ours, threading.Event(), lambda: True)
            return [int(ident) for ident in re.findall(rb"^id: (\d+)$", out.getvalue(), re.M)]

    try:
        with source.open("job") as replay, ThreadPoolExecutor(1) as pool:
            live = pool.submit(follow, 14, replay)
            second = host.started(storage, max_log_bytes=limit)
            storage.put(18, said("half a message"))
            assert second.poll_once() == 18
            assert host.texts() == [*seen, (17, "half a message")]
            rotated = (host.replay / "stream.jsonl.1").read_bytes()
            for n in range(19, 31):
                storage.put(n, said(messages[n - 1]))
            assert second.poll_once() == 12
            assert (host.replay / "stream.jsonl.1").read_bytes() != rotated
            assert second.finish(0)
            assert live.result(timeout=20) == list(range(15, 30))
        with source.open("job") as replay:
            assert follow(22, replay) == list(range(23, 30))
    finally:
        source.close()
        direct.close()
    seqs = [seq for seq, _ in host.texts()]
    assert seqs == list(range(seqs[0], 30))
    after = host.row()
    assert (after["events"], after["started_at"]) == (30, before["started_at"])


def test_follower_collector_uploads_no_feedback_loop(host, sandbox, s3):
    storage = MemoryStorage()
    collector = sandbox.collector()

    def cycle():
        assert collector.pump() and collector.report_missing()
        storage.objects = {form["key"]: raw for form, raw in s3.posts}
        return follower.poll_once()

    follower = host.started(storage)
    sandbox.write(said("one"), said("two", "msg_2"))
    assert cycle() == 2
    uploads, records, events = len(s3.posts), host.records(), host.row()["events"]
    assert [cycle() for _ in range(5)] == [0] * 5
    assert (len(s3.posts), host.records(), host.row()["events"]) == (uploads, records, events) == (1, records, 2)
    follower.close()


@pytest.mark.parametrize("first_end", ["queued", "typed"])
def test_follower_collector_resumed_subagent_ends_as_it_does_locally(host, sandbox, s3, first_end):
    fixture = Path(__file__).parent / "fixtures" / "telemetry" / "claude_subagents_stream.jsonl"
    stream = [json.loads(line) for line in fixture.read_text().splitlines()]
    local = telemetry.Summary("claude", telemetry.Scrubber({}))
    for now, event in enumerate(stream):
        local.feed(event, float(now))

    def recorded(event):
        if event["type"] != "system":
            return event
        queue = notification(("task-id", event["task_id"]), ("tool-use-id", event["tool_use_id"]),
                             ("output-file", event["output_file"]), ("status", event["status"]))
        if first_end == "typed" and event["tool_use_id"] == "toolu_a3":
            return {"type": "user", "message": {"role": "user", "content": queue["attachment"]["prompt"]}}
        return queue

    if first_end == "typed":
        folder = sandbox.sessions / "one" / "subagents"
        folder.mkdir(parents=True)
        (folder / "agent-a3.jsonl").write_text(json.dumps(said("Reviewing", "msg_sub")) + "\n")
        (folder / "agent-a3.meta.json").write_text(json.dumps({"toolUseId": "toolu_a3"}))
    for event in stream:
        if event["type"] in ("assistant", "user") or event.get("subtype") == "task_notification":
            sandbox.write(recorded(event))
            assert sandbox.collector().pump()
    storage = MemoryStorage()
    storage.objects = {form["key"]: raw for form, raw in s3.posts}
    assert host.started(storage).finish(0)

    def ends(row):
        return [(agent["description"], agent["status"]) for agent in json.loads(row["subagents"])]

    assert ends(host.row()) == ends(local.row()) == [
        ("Find the stream parser", "finished"), ("Check the CI config", "failed"), ("Review the diff", "failed"),
        ("Summarize the run", "running")]


@pytest.mark.parametrize(("code", "reason", "stored"), [
    (0, "finished", "finished; exit 0"), (1, "failed", "failed; exit 1"),
    (None, "cancelled", "cancelled; runner error"), (124, "timed out", "timed out; exit 124"),
])
def test_follower_final_row_stands(host, code, reason, stored):
    storage = MemoryStorage()
    follower, stale = host.started(storage), host.started(storage)
    storage.put(1, said("one"))
    assert follower.poll_once() == stale.poll_once() == 1
    assert follower.finish(code, reason)
    final = host.row()
    assert (final["exit_code"], final["exit_reason"]) == (code, stored)
    assert final["finished_at"] is not None

    storage.put(2, said("two"))
    late = host.started(storage)
    assert (follower.poll_once(), stale.poll_once(), late.poll_once()) == (0, 1, 2)
    for other in (follower, stale, late):
        other.flush()
        other.finish(9, "other")
        assert host.row() == final


def test_follower_usage_unknown_and_cost(host):
    storage = MemoryStorage()
    follower = host.started(storage)

    def cost():
        row = host.row()
        return row["tokens_unknown"], row["cost_usd"], row["cost_estimated"]

    storage.put(1, said("no usage"))
    follower.poll_once()
    assert cost() == (1, None, None)

    counted = said("usage", "msg_2")
    counted["message"]["usage"] = USAGE
    storage.put(2, counted)
    follower.poll_once()
    estimate = pricing.estimate_cost_usd("claude", tokens_in=23, tokens_cached=11, tokens_out=13)
    assert estimate > 0
    assert cost() == (0, estimate, 1)

    storage.put(3, {"type": "result", "subtype": "success", "total_cost_usd": 1.25, "usage": USAGE})
    follower.poll_once()
    assert cost() == (0, 1.25, 0)
    assert follower.finish(0)
    assert cost() == (0, 1.25, 0)


def test_follower_feeds_the_cursor_parser(host):
    (host.root / "cursor-bot").mkdir(mode=0o750)
    storage = MemoryStorage()
    follower = host.started(storage, bot="cursor-bot", harness="cursor")
    call = {"type": "tool_call", "subtype": "started", "call_id": "c1",
            "tool_call": {"readToolCall": {"args": {"path": "a.py"}}}}
    storage.put(1, call, harness="cursor")
    assert follower.poll_once() == 1
    row = host.row()
    assert (row["harness"], json.loads(row["tool_calls"])) == ("cursor", {"read": 1})
    follower.close()
    with pytest.raises(ValueError):
        host.follow(storage, harness="codex")


def test_follower_honors_the_telemetry_modes(host):
    storage = MemoryStorage()
    storage.put(1, said("words"))
    threads = threading.active_count()
    off = host.follow(storage, environ={"ORCH_TELEMETRY": "off"}, background=True)
    assert not off.start()
    assert (off.poll_once(), off.finish(0)) == (0, False)
    off.flush()
    off.close()
    assert threading.active_count() == threads
    assert not host.db.exists() and not storage.fetched and not list(host.replay.parent.iterdir())

    counters = host.started(storage, environ={"ORCH_TELEMETRY": "counters"})
    assert counters.poll_once() == 1
    assert counters.finish(0)
    assert (host.row()["events"], host.row()["replay_dir"]) == (1, None)
    assert not list(host.replay.parent.iterdir())


def test_follower_contains_storage_failures_and_refused_batches(host):
    storage = MemoryStorage()
    follower = host.started(storage, max_batch_bytes=2000)
    storage.broken.add("list")
    assert follower.poll_once() == follower.poll_once() == 0
    storage.broken.clear()

    flaky = storage.put(1, said("one"))
    storage.broken.add(flaky)
    assert follower.poll_once() == follower.poll_once() == 0
    storage.broken.clear()
    huge = storage.put(2, said("x" * 3000))
    foreign = storage.put(3, said("other job"), job_id="other")
    storage.objects[PREFIX + "notes.txt"] = b"ignored"
    assert follower.poll_once() == 1
    assert follower.poll_once() == 0
    assert [storage.fetched.count(key) for key in (flaky, huge, foreign)] == [3, 1, 1]
    storage.put(0, source="missing")
    assert follower.poll_once() == 0
    assert follower.finish(0)
    assert host.texts() == [(1, "one")]

    text = "\n".join(host.log)
    assert "upload.invalid" not in text
    for once in ("batch listing failed", f"{flaky} not fetched",
                 f"{huge} refused: batch_too_large", f"{foreign} refused: job_id_mismatch", "no transcript"):
        assert text.count(once) == 1, once


def test_follower_finish_is_bounded_when_storage_hangs(host):
    storage = MemoryStorage()
    follower = host.started(storage)
    storage.put(1, said("one"))
    assert follower.poll_once() == 1
    release = threading.Event()
    storage.list_keys = lambda prefix: release.wait(30) and []
    began = time.monotonic()
    try:
        assert follower.finish(1, "timed out", timeout=0.2)
    finally:
        release.set()
    assert time.monotonic() - began < 5
    assert (host.row()["exit_reason"], host.row()["events"]) == ("timed out; exit 1", 1)


def test_follower_finish_timeout_drops_a_half_streamed_message(host):
    storage = MemoryStorage()
    follower = host.started(storage)
    storage.put(1, said("whole"), {**said("half a mess", "msg_2"), "delta": True})
    assert follower.poll_once() == 2
    release = threading.Event()
    storage.list_keys = lambda prefix: release.wait(30) and []
    try:
        assert follower.finish(1, "timed out", timeout=0.05)
    finally:
        release.set()
    assert host.texts() == [(1, "whole")]


@pytest.mark.parametrize("end", [
    lambda follower: follower.finish(1, "timed out", timeout=0.1), lambda follower: follower.close(timeout=0.1),
], ids=["finish", "close"])
def test_follower_stop_during_raw_log_rotation_leaks_nothing(host, monkeypatch, end):
    storage = MemoryStorage()
    follower = host.started(storage, max_log_bytes=600)
    raw_log = follower._session.raw_log
    storage.put(1, {**said("half a mess"), "delta": True})
    assert follower.poll_once() == 1
    rotating, release, reopen = threading.Event(), threading.Event(), telemetry.EventLog._open

    def slow_reopen(log, *, truncate=None):
        if log is raw_log:
            rotating.set()
            release.wait(30)
        return reopen(log, truncate=truncate)

    monkeypatch.setattr(telemetry.EventLog, "_open", slow_reopen)
    storage.put(2, {**said("x" * 500), "delta": True})
    poll = threading.Thread(target=follower.poll_once)
    poll.start()
    try:
        assert rotating.wait(10)
        end(follower)
    finally:
        release.set()
    poll.join(10)
    follower._consumer.join(10)
    assert not follower._consumer.is_alive()
    assert raw_log._fd == -1
    assert host.texts() == []


def test_follower_restart_without_links_keeps_prior_redaction(host):
    storage = MemoryStorage()
    access_id, policy = "EXAMPLEACCESS9876543", "example-policy-blob"
    link = UploadLink("k", 512, 30, "https://r2.example.invalid/bucket",
                      {"x-amz-credential": f"{access_id}/20261227/auto/s3/aws4_request", "policy": policy})
    first = host.started(storage, upload_links=[link])
    todo = {"content": f"Upload with {access_id}", "activeForm": f"Uploading with {access_id}", "status": "in_progress"}
    storage.put(1, said(f"using {access_id}"), said(f"then {policy}", "msg_2"),
                {"type": "assistant", "message": {"id": "msg_3", "content": [tool_use("t1", "TodoWrite", todos=[todo])]}})
    assert first.poll_once() == 3
    first.close()
    before = host.row()
    assert before["current_task"] == f"Uploading with {telemetry.HIDDEN}"

    second = host.started(storage)
    storage.put(4, said(f"still {access_id} and {policy}", "msg_4"), said("plain words stay", "msg_5"))
    assert second.poll_once() == 5
    assert second.finish(0, "finished")
    after, records = host.row(), host.records()
    assert (after["events"], after["current_task"], after["plan"]) == (5, before["current_task"], before["plan"])
    assert [item["text"] for item in records if item["kind"] == "assistant"] == [
        f"using {telemetry.HIDDEN}", f"then {telemetry.HIDDEN}",
        f"still {telemetry.HIDDEN} and {telemetry.HIDDEN}", "plain words stay"]
    published = json.dumps([after, records])
    assert access_id not in published and policy not in published


def test_follower_redacts_upload_forms_from_the_stream_and_row(host):
    storage = MemoryStorage()
    links = [UploadLink("k", 512, 30, f"https://upload.invalid/{name}", {"policy": f"example+{name}/=="})
             for name in ("first", "second")]
    follower = host.started(storage, upload_links=links[:1])
    follower.learn_upload_link(links[1])
    leak = " ".join(value for link in links for value in (link.url, link.fields["policy"]))
    storage.put(1, said(leak), {"type": "assistant", "message": {"id": "msg_2", "content": [
        tool_use("t1", "Bash", command=f"curl {leak}", description=leak)]}})
    assert follower.poll_once() == 2
    assert follower.finish(1, f"failed at {links[1].url}")
    stored = [path.read_text() for path in (*host.db.parent.rglob("events.jsonl"), host.replay / "stream.jsonl")]
    text = "\n".join([*stored, json.dumps(host.row()), *host.log])
    assert len(stored) == 2 and "[redacted" in text
    assert "upload.invalid" not in text and "example+" not in text


class CursorHook:
    def __init__(self, tmp_path, *, config=None):
        self.config = config or tmp_path / "config.json"
        self.state = tmp_path / "state"
        self.spool = self.state / "cursor-hooks.jsonl"
        self.url = "http://127.0.0.1:9/bucket"
        if config is None:
            self.configure()

    def configure(self, **changes):
        self.config.write_text(json.dumps(dict(
            url=self.url, fields=FORM, prefix=PREFIX, job_id="job", attempt=2, harness="cursor", cwd="/w",
            state_dir=str(self.state)) | changes))

    def run(self, payload, *argv, **env):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        done = subprocess.run([sys.executable, "-I", collect.__file__, "hook", *argv], input=raw,
                              env=SECRET_ENV | env, capture_output=True, timeout=5)
        assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")

    def fire(self, event, payload, **env):
        self.run(payload, event, "--config", str(self.config), **env)

    def records(self):
        return [json.loads(line) for line in self.spool.read_text().splitlines()]


@pytest.fixture
def cursor(tmp_path):
    return CursorHook(tmp_path)


def test_cursor_hook_never_blocks_and_redacts(cursor, tmp_path):
    dropped = {"event": "postToolUse", "dropped": True}
    unusable = (b"", b"{", b"\xff", b"[]", b"[" * 100_000, json.dumps({"tool_output": "x" * 5 * 2**20}).encode())
    for payload in unusable:
        cursor.fire("postToolUse", payload)
    cursor.fire("postToolUse", {"tool_input": "x"})
    assert cursor.records() == [dropped] * len(unusable) + [{"event": "postToolUse", "tool_input": {}}]
    cursor.spool.unlink()

    cursor.fire("beforeReadFile", {})
    for argv in ((), ("postToolUse",), ("postToolUse", "--config"),
                 ("postToolUse", "--config", str(tmp_path / "absent.json"))):
        cursor.run({}, *argv)
    cursor.configure(state_dir=str(cursor.config / "state"))
    cursor.fire("postToolUse", {})
    cursor.configure()
    assert not cursor.spool.exists()

    if os.path.exists("/dev/full"):
        cursor.spool.symlink_to("/dev/full")
        cursor.fire("postToolUse", {})
        cursor.spool.unlink()

    with cursor.spool.open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        cursor.fire("postToolUse", {})
    assert cursor.spool.read_bytes() == b""

    idents = [f"call_{n}" for n in range(8)]
    with ThreadPoolExecutor(len(idents)) as pool:
        list(pool.map(lambda ident: cursor.fire("postToolUse", {"tool_use_id": ident}), idents))
    assert sorted(record["tool_use_id"] for record in cursor.records()) == idents
    cursor.spool.unlink()

    leaks, kept = leaked(cursor.url), "true wayland visible /w/lib/a.py"
    common = {"conversation_id": "conv", "generation_id": "gen", "model": "demo", "user_email": "private",
              "model_params": "private", "workspace_roots": ["private"], "unknown": "private"}
    ids = {"conversation_id": "conv", "generation_id": "gen", "model": "demo"}
    cursor.fire("postToolUse", common | {
        "tool_name": "Shell", "tool_use_id": "call_1", "duration": 12.5, "cwd": "private", "agent_message": "private",
        "tool_input": {"command": leaks + kept, "description": leaks + kept, "path": leaks + kept,
                       "secret_arg": "private", "merge": True, "todos": [{"content": "t" * 30_000, "id": "private"}]},
        "tool_output": "x" * 8180 + leaks + "y" * 30_000 + kept})
    cursor.fire("subagentStart", common | {"subagent_id": "sub", "subagent_type": "explore", "task": "private"})
    cursor.fire("subagentStop", common | {
        "subagent_id": "sub", "status": "completed", "summary": leaks + kept, "message_count": 3,
        "duration_ms": float("nan"), "modified_files": [leaks + kept, 7], "tool_call_count": "private",
        "agent_transcript_path": "/t/sub.jsonl"})
    cursor.fire("postToolUseFailure", {"tool_use_id": "i" * 257, "failure_type": "private", "is_interrupt": False,
                                       "error_message": leaks + kept})
    cursor.fire("afterAgentThought", common | {"text": leaks + kept})
    cursor.fire("afterAgentThought", common | {"text": "\U0001f600" * 30_000})

    raw = cursor.spool.read_text()
    for part in (*LEAK_PARTS, "private"):
        assert part not in raw
    assert cursor.spool.stat().st_mode & 0o777 == 0o600
    tool, started, stopped, failed, thought, wide = cursor.records()
    marker = "\n...[truncated]...\n"
    assert tool.pop("tool_output") == (
        "x" * 8180 + "[redacted] [" + marker + ("y" * 30_000 + kept)[-collect.OUTPUT_TAIL:])
    clean = thought["text"]
    assert clean.startswith("[redacted] [redacted]") and clean.endswith(kept)
    assert tool == ids | {
        "event": "postToolUse", "tool_name": "Shell", "tool_use_id": "call_1", "duration": 12.5,
        "tool_input": {"command": clean, "description": clean, "path": clean, "merge": True,
                       "todos": [{"content": "t" * collect.OUTPUT_HEAD + marker + "t" * collect.OUTPUT_TAIL}]}}
    assert started == ids | {"event": "subagentStart", "subagent_id": "sub", "subagent_type": "explore"}
    assert stopped == ids | {
        "event": "subagentStop", "subagent_id": "sub", "status": "completed", "summary": clean, "message_count": 3,
        "modified_files": [clean], "agent_transcript_path": "/t/sub.jsonl"}
    assert failed == {"event": "postToolUseFailure", "is_interrupt": False, "error_message": clean}
    assert wide == ids | {"event": "afterAgentThought", "clipped": True}

    cursor.spool.unlink()
    form = urlencode({"value": "review canary/one"}) + "&next=review+canary%2Ftwo"
    cursor.fire("postToolUse", {"tool_input": {"command": f"echo {form}"}, "tool_output": json.dumps({"stdout": form})},
                DEMO_TOKEN="review canary/one")
    clean = "value=[redacted]&next=review+canary%2Ftwo"
    assert cursor.records() == [{"event": "postToolUse", "tool_input": {"command": f"echo {clean}"},
                                 "tool_output": json.dumps({"stdout": clean})}]


def test_cursor_hook_short_write_leaves_whole_lines(cursor):
    cursor.fire("postToolUse", {"tool_use_id": "one"})
    whole = cursor.spool.read_bytes()
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (len(whole) + 10, hard))
    try:
        cursor.fire("postToolUse", {"tool_use_id": "two"})
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert cursor.spool.read_bytes() == whole
    cursor.fire("postToolUse", {"tool_use_id": "three"})
    assert [record["tool_use_id"] for record in cursor.records()] == ["one", "three"]


def test_cursor_hook_honors_telemetry_mode(cursor):
    cursor.fire("postToolUse", {}, ORCH_TELEMETRY="off")
    assert not cursor.state.exists()

    output = "Synthetic\n1 failed, 9 passed"
    calls = [
        ("afterShellExecution", {"command": "pytest -q", "output": output}),
        ("afterShellExecution", {"command": "cat doc.md", "output": output}),
        ("postToolUse", {"tool_input": {"command": "pytest -q", "description": "Synthetic"},
                         "tool_output": json.dumps({"exitCode": 1, "stdout": output})}),
        ("postToolUse", {"tool_input": {"path": "/w/doc.md"}, "tool_output": output}),
        ("afterAgentThought", {"text": "Synthetic"}),
        ("subagentStop", {"summary": "Synthetic"}),
    ]
    for event, payload in calls:
        cursor.fire(event, payload, ORCH_TELEMETRY="counters")
    cursor.configure(counters_only=True)
    cursor.fire("afterAgentResponse", {"text": "Synthetic"})
    counts, text_id = "1 failed 9 passed", collect._text_id("Synthetic")
    assert "Synthetic" not in cursor.spool.read_text()
    assert cursor.records() == [
        {"event": "afterShellExecution", "command": "pytest -q", "output": counts},
        {"event": "afterShellExecution", "command": "cat doc.md", "output": ""},
        {"event": "postToolUse", "tool_input": {"command": "pytest -q"}, "tool_output": counts, "exit_code": 1},
        {"event": "postToolUse", "tool_input": {"path": "/w/doc.md"}, "tool_output": ""},
        {"event": "afterAgentThought", "text": "", "text_id": text_id},
        {"event": "subagentStop", "summary": ""},
        {"event": "afterAgentResponse", "text": "", "text_id": text_id},
    ]


class CursorRun:
    def __init__(self, *, counters_only=False, redact=str):
        self.counters_only, self.redact, self.offset = counters_only, redact, 0
        self.state = collect.CollectorState()
        self.summary = telemetry.Summary("cursor", telemetry.Scrubber({}))

    def feed(self, source, *args, **kwargs):
        saved = json.dumps(collect.asdict(self.state))
        self.state = collect.CollectorState(**json.loads(saved))
        normalizer = collect.CursorNormalizer(self.state.cursor, self.redact, counters_only=self.counters_only)
        events = getattr(normalizer, f"normalize_{source}")(*args, **kwargs)
        for event in events:
            self.summary.feed(event, float(self.summary.events))
        return events

    def hook(self, event, **payload):
        payload = {"conversation_id": "conv", "generation_id": "gen", "user_email": "private"} | payload
        record = collect.clean_hook_payload(event, payload, self.redact, self.counters_only)
        return self.feed("hook", json.loads(collect._hook_line(record)))

    def record(self, record, **more):
        self.offset += 100
        return self.feed("transcript", record, **{"file_stem": "chat", "offset": self.offset} | more)

    def wrote(self, *blocks, **message):
        return self.record({"role": "assistant", "message": {"content": list(blocks), **message}})

    def pre(self, ident, name, **data):
        return self.hook("preToolUse", tool_use_id=ident, tool_name=name, tool_input=data)

    def post(self, ident, name, output="", **data):
        return self.hook("postToolUse", tool_use_id=ident, tool_name=name, tool_input=data, tool_output=output)

    def row(self):
        return self.summary.row()

    def tools(self):
        return json.loads(self.row()["tool_calls"])

    def subagents(self):
        return [(agent["kind"], agent["status"]) for agent in json.loads(self.row()["subagents"])]


def called(name, **data):
    return {"type": "tool_use", "name": name, "input": data}


def tool_call(subtype, ident, key, args, **result):
    body = {"args": args} | ({"result": result} if subtype == "completed" else {})
    return {"type": "tool_call", "subtype": subtype, "call_id": ident, "tool_call": {key: body}}


def replied(ident, *texts, **more):
    return {"type": "assistant", "message": {
        "role": "assistant", "id": ident, "content": [{"type": "text", "text": text} for text in texts], **more}}


def test_collector_cursor_normalization():
    run = CursorRun()
    read = {"path": "/w/a.py"}
    assert run.pre("c1", "Read", file_path="/w/a.py", secret_arg="private") == [
        tool_call("started", "c1", "readToolCall", read)]
    assert run.post("c1", "Read", "body", file_path="/w/a.py") == [
        tool_call("completed", "c1", "readToolCall", read, success={"content": "body"})]
    assert run.wrote(called("Read", path="/w/a.py", limit=5)) == []

    edit = {"path": "/w/b.py"}
    assert run.wrote({"type": "text", "text": "Editing"}, called("StrReplace", path="/w/b.py", old_string="private")) == [
        replied("transcript-chat-200", "Editing"),
        tool_call("started", "transcript-chat-200-1", "editToolCall", edit)]
    assert run.pre("c2", "Write", file_path="/w/b.py", content="private") == []
    assert run.post("c2", "Write", "ok", file_path="/w/b.py") == [
        tool_call("completed", "transcript-chat-200-1", "editToolCall", edit, success={"content": "ok"})]
    assert run.post("c2", "Write", "ok", file_path="/w/b.py") == []

    for ident in ("c3", "c4"):
        assert len(run.pre(ident, "Grep", path="/w")) == 1
    assert run.wrote(called("Grep", path="/w"), called("Grep", path="/w")) == []
    assert run.wrote(called("Grep", path="/w")) == [
        tool_call("started", "transcript-chat-400-0", "grepToolCall", {"path": "/w"})]

    assert run.post("late", "Delete", "gone", path="/w/c.py") == [
        tool_call("started", "late", "deleteToolCall", {"path": "/w/c.py"}),
        tool_call("completed", "late", "deleteToolCall", {"path": "/w/c.py"}, success={"content": "gone"})]
    assert run.wrote(called("Delete", path="/w/c.py")) == []

    assert run.pre("m1", "MCP:find_docs") == [tool_call("started", "m1", "mcpToolCall", {"toolName": "find_docs"})]
    assert len(run.pre("m2", "MCP:write_docs")) == 1
    assert run.wrote(called("CallMcpTool", toolName="write_docs", arguments={"q": "private"})) == []
    assert run.pre("s1", "SemanticSearch")[0]["tool_call"] == {"semanticSearchToolCall": {"args": {}}}

    assert run.tools() == {"read": 1, "edit": 1, "grep": 3, "delete": 1, "mcp": 2, "semanticSearch": 1}
    assert run.summary.files_touched == 2

    shell = {"command": "pytest -q"}
    ran = json.dumps({"exitCode": 1, "stdout": "1 failed, 9 passed"})
    assert run.pre("c5", "Shell", **shell) + run.post("c5", "Shell", ran, **shell) + run.hook(
        "postToolUseFailure", tool_use_id="c6", tool_name="Read", tool_input=read, error_message="missing") == [
        tool_call("started", "c5", "shellToolCall", shell),
        tool_call("completed", "c5", "shellToolCall", shell, success={"stdout": "1 failed, 9 passed", "exitCode": 1}),
        tool_call("started", "c6", "readToolCall", read),
        tool_call("completed", "c6", "readToolCall", read, error={"message": "missing"})]
    assert (run.summary.commands, run.summary.tests_passed, run.summary.tests_failed) == (1, 9, 1)

    task = {"subagent_type": "explore", "run_in_background": False}
    assert run.hook("subagentStart", subagent_id="sub", subagent_type="explore") == [
        {"type": "assistant", "message": {"role": "assistant", "id": "transcript-chat-200",
                                          "content": [tool_use("sub", "Task", **task)]}}]
    assert run.subagents() == [("explore", "running")]
    assert run.hook("subagentStop", subagent_type="explore", status="completed", summary="found") == [
        {"type": "user", "message": {"role": "user", "content": [tool_result("sub", "found", is_error=False)]}}]
    assert run.subagents() == [("explore", "finished")]

    assert run.hook("afterAgentThought", text="plan it") == [
        {"type": "thinking", "subtype": "completed", "text": "plan it"}]
    assert run.hook("afterAgentResponse", text="Done") == [replied("hook-1", "Done")]
    assert (run.summary.turns, run.row()["tokens_unknown"]) == (2, 1)
    assert run.wrote({"type": "thinking", "thinking": "plan it"}, {"type": "text", "text": "Done"}, usage=USAGE) == [
        replied("hook-1", usage=USAGE)]
    assert (run.summary.turns, run.row()["tokens_unknown"], run.row()["tokens_in"]) == (2, 0, 23)

    prompts = ({"role": "user", "message": {"content": [{"type": "text", "text": "private"}]}},
               {"type": "assistant", "message": {"role": "user", "content": "private"}},
               {"type": "system", "message": "private"}, {"role": "assistant", "message": 7}, "private", None)
    assert [event for prompt in prompts for event in run.record(prompt)] == []
    assert [event for record in ({"event": "subagentStop", "dropped": True}, {"event": []}, {}, None)
            for event in run.feed("hook", record)] == []
    assert "private" not in json.dumps(run.state.cursor)


def test_collector_cursor_normalization_ends_shell_calls_with_exit_code_and_counts():
    run = CursorRun()
    args = {"command": "pytest -q"}
    output = "x\n1 failed, 9 passed"
    assert run.pre("c1", "Shell", command="pytest -q", description="Run tests", working_directory="/w") == [
        tool_call("started", "c1", "shellToolCall", args)]
    # Cursor's afterShellExecution has no exit code, so it cannot end the call.
    assert run.hook("afterShellExecution", command="pytest -q", output=output) == []
    assert run.summary.test_runs == 0
    assert run.post("c1", "Shell", json.dumps({"exitCode": 1, "stdout": output}), command="pytest -q") == [
        tool_call("completed", "c1", "shellToolCall", args, success={"stdout": output, "exitCode": 1})]
    assert (run.summary.tests_passed, run.summary.tests_failed) == (9, 1)
    assert run.summary.steps[-1]["status"] == "error"
    assert run.hook("afterShellExecution", command="pytest -q", output=output) == []

    long = "\n".join(["line"] * 9000) + "\n2 failed, 8 passed"
    run.pre("c2", "Shell", command="pytest -q")
    run.hook("afterShellExecution", command="pytest -q", output=long)
    (ended,) = run.post("c2", "Shell", json.dumps({"exitCode": 2, "stdout": long}), command="pytest -q")
    success = ended["tool_call"]["shellToolCall"]["result"]["success"]
    assert success == {"stdout": collect._clip(long), "exitCode": 2}
    assert (run.summary.tests_passed, run.summary.tests_failed) == (8, 2)

    run.wrote(called("Shell", command="make lint", description="Lint"))
    run.pre("c3", "Shell", command="make lint")
    assert run.hook("afterShellExecution", command="make lint", output="bad", exit_code=3) == [
        tool_call("completed", "transcript-chat-100-0", "shellToolCall", {"command": "make lint"},
                  success={"stdout": "bad", "exitCode": 3})]
    assert run.post("c3", "Shell", "{}", command="make lint") == []

    run.pre("c4", "Shell", command="pytest -q")
    run.hook("afterShellExecution", command="pytest -q", output="3 failed, 7 passed")
    failed = run.hook("postToolUseFailure", tool_use_id="c4", tool_name="Shell", error_message="exit 1",
                      failure_type="error")
    assert failed == [tool_call("completed", "c4", "shellToolCall", args,
                                error={"message": "exit 1\n3 failed, 7 passed"})]
    assert (run.summary.tests_passed, run.summary.tests_failed) == (7, 3)

    run.pre("c5", "Shell", command="true")
    assert run.hook("postToolUseFailure", tool_use_id="c5", failure_type="timeout")[0]["tool_call"][
        "shellToolCall"]["result"] == {"error": {"message": "timeout"}}
    assert run.summary.commands == 5


def test_collector_cursor_normalization_emits_prose_once_and_usage_only_from_its_source():
    run = CursorRun()
    thought = {"type": "thinking", "subtype": "completed", "text": "plan it"}
    assert run.hook("afterAgentThought", text="plan it") == [thought]
    assert run.hook("afterAgentResponse", text="First") == [replied("hook-1", "First")]
    assert run.hook("afterAgentResponse", text="Second") == [replied("hook-2", "Second")]
    assert run.summary.turns == 2
    assert (run.summary.usage_seen, run.row()["tokens_unknown"]) == (False, 1)

    blocks = {"type": "thinking", "thinking": "plan it"}, {"type": "text", "text": "First\n"}
    unusable = {"input_tokens": True, "output_tokens": -1, "outputTokens": "9", "service_tier": "private"}
    assert run.wrote(*blocks, usage=unusable) == []
    assert (run.summary.usage_seen, run.row()["tokens_unknown"]) == (False, 1)

    camel = {"inputTokens": 5, "cacheWriteTokens": 7, "cacheReadTokens": 11, "outputTokens": 13}
    assert run.wrote({"type": "text", "text": "Second"}, usage=camel | {"other": 1}) == [replied("hook-2", usage=camel)]
    assert run.record({"type": "assistant", "content": [{"type": "text", "text": "Third"}], "usage": USAGE}) == [
        replied("transcript-chat-300", "Third", usage=USAGE)]
    assert run.hook("afterAgentResponse", text="Third") == []
    assert run.summary.turns == 3
    row = run.row()
    assert (row["tokens_unknown"], row["tokens_in"], row["tokens_cached"], row["tokens_out"]) == (0, 46, 22, 26)

    nested = run.record({"role": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "deeper"}, {"type": "text", "text": "Nested"}, called("Read", path="/w/n")]}},
        parent_tool_use_id="child")
    assert [event["type"] for event in nested] == ["thinking", "assistant", "tool_call"]
    assert {event["parent_tool_use_id"] for event in nested} == {"child"}


def test_collector_cursor_normalization_reports_a_subagent_as_one_call():
    task = {"description": "Look around", "subagent_type": "explore"}
    ended = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "c1", "is_error": False, "content": "found"}]}}

    run = CursorRun()
    (started,) = run.pre("c1", "Task", prompt="private", **task)
    assert started["message"]["content"] == [tool_use("c1", "Task", run_in_background=False, **task)]
    assert run.hook("subagentStart", subagent_id="sub", subagent_type="explore", tool_call_id="c1", task="private") == []
    assert run.wrote(called("Task", prompt="private", **task)) == []
    assert run.subagents() == [("explore", "running")]
    assert run.hook("subagentStop", subagent_type="explore", status="completed", summary="found") == [ended]
    assert run.post("c1", "Task", "found", **task) == []
    assert (run.subagents(), run.tools()) == ([("explore", "finished")], {"Task": 1})
    run.hook("afterAgentResponse", text="Done")
    assert run.summary.turns == 1

    run = CursorRun()
    run.wrote(called("Task", run_in_background=True, **task))
    assert run.pre("c1", "Task", run_in_background=True, **task) == []
    run.hook("subagentStart", subagent_id="sub", subagent_type="explore", tool_call_id="c1")
    assert run.post("c1", "Task", "launched", run_in_background=True, **task) == []
    assert run.subagents() == [("explore", "running")]
    run.hook("subagentStop", subagent_type="explore", status="error")
    assert (run.subagents(), run.tools()) == ([("explore", "failed")], {"Task": 1})

    run = CursorRun()
    assert len(run.hook("subagentStart", subagent_id="sub", subagent_type="shell")) == 1
    assert run.wrote(called("Task", subagent_type="shell", description="Look around")) == []
    assert run.hook("subagentStop", subagent_type="explore", status="completed") == []
    run.hook("subagentStop", subagent_type="shell", status="aborted")
    assert (run.subagents(), run.tools()) == ([("shell", "failed")], {"Task": 1})


def test_collector_cursor_normalization_merges_plans_without_todo_ids():
    run = CursorRun()

    def todo(content, status):
        return {"id": "private", "content": content, "status": status}

    first = {"merge": False, "todos": [todo("Read", "in_progress"), todo("Write", "pending")]}
    run.pre("c1", "TodoWrite", **first)
    run.post("c1", "TodoWrite", "ok", **first)
    assert run.wrote(called("TodoWrite", **first)) == []
    run.wrote(called("TodoWrite", merge=True, todos=[todo("Read", "completed")]))
    assert json.loads(run.row()["plan"]) == [
        {"text": "Read", "status": "done"}, {"text": "Write", "status": "pending"}]
    assert run.tools() == {"updateTodos": 2}


def test_collector_cursor_normalization_redacts_transcripts_as_the_hooks_were():
    redact = collect.Redactor("http://127.0.0.1:9/bucket", FORM, SECRET_ENV)
    run = CursorRun(redact=redact)
    leaks = leaked("http://127.0.0.1:9/bucket")
    command = f"echo {leaks}" + "y" * 40_000
    events = run.pre("c1", "Shell", command=command)
    assert run.wrote(called("Shell", command=command, description=leaks)) == []
    events += run.wrote({"type": "thinking", "thinking": leaks}, {"type": "text", "text": leaks + "z" * 40_000},
                        called(leaks), called("Read", path=leaks))
    assert run.hook("afterAgentResponse", text=leaks + "z" * 40_000) == []
    assert len(events) == 5
    raw = json.dumps([events, run.state.cursor])
    for part in LEAK_PARTS:
        assert part not in raw


def test_collector_cursor_normalization_counters_mode_counts_without_prose():
    run = CursorRun(counters_only=True)
    events = run.hook("afterAgentThought", text="Synthetic") + run.hook("afterAgentResponse", text="Synthetic")
    events += run.pre("c1", "Shell", command="pytest -q", description="Synthetic")
    output = json.dumps({"exitCode": 1, "stdout": "Synthetic\n1 failed, 9 passed"})
    events += run.post("c1", "Shell", output, command="pytest -q")
    events += run.wrote({"type": "thinking", "thinking": "Synthetic"}, {"type": "text", "text": "Synthetic"},
                        called("Shell", command="pytest -q", description="Synthetic"),
                        called("Task", subagent_type="explore", description="Synthetic"), usage=USAGE)
    assert "Synthetic" not in json.dumps(events)
    summary = run.summary
    assert (summary.turns, summary.commands, summary.tests_passed, summary.tests_failed) == (1, 1, 9, 1)
    assert run.row()["tokens_unknown"] == 0


def test_collector_cursor_normalization_ends_only_the_subagent_that_stopped():
    explore = {"subagent_type": "explore"}
    running, finished, failed = (("explore", status) for status in ("running", "finished", "failed"))

    def launch(run, *idents, **data):
        for ident in idents:
            run.pre(ident, "Task", **explore, **data)
            run.hook("subagentStart", subagent_id=f"sub-{ident}", tool_call_id=ident, **explore)

    def stop(run, status="completed", **more):
        return run.hook("subagentStop", status=status, **explore | more)

    def fail(run, ident):
        return run.hook("postToolUseFailure", tool_use_id=ident, tool_name="Task", tool_input=explore,
                        error_message="broke")

    # A stop names only a type, so with two running it waits for the post that names its call.
    run = CursorRun()
    launch(run, "a", "b")
    assert stop(run) == []
    assert run.subagents() == [running, running]
    run.post("b", "Task", "found", **explore)
    assert run.subagents() == [running, finished]
    stop(run, "error")
    assert run.subagents() == [failed, finished]
    assert fail(run, "a") == []
    assert run.subagents() == [failed, finished]

    # Both stops can come before either post, and a stop can come after its own post.
    run = CursorRun()
    launch(run, "a", "b")
    assert stop(run) + stop(run, "error") == []
    run.post("b", "Task", "found", **explore)
    assert run.subagents() == [failed, finished]
    launch(run, "c", "d")
    run.post("c", "Task", "found", **explore)
    assert stop(run) == []
    assert run.subagents()[2:] == [finished, running]
    stop(run, "aborted")
    assert run.subagents()[2:] == [finished, failed]

    # An id decides at once, by subagent or by tool call, and only for the subagent it names.
    run = CursorRun()
    launch(run, "a", "b", "c")
    assert run.hook("subagentStop", subagent_id="sub-b", status="completed", summary="found") == [
        {"type": "user", "message": {"role": "user", "content": [tool_result("b", "found", is_error=False)]}}]
    assert run.hook("subagentStop", tool_call_id="a", status="error") != []
    assert stop(run, subagent_id="sub-b") + stop(run, subagent_id="other") == []
    assert run.subagents() == [failed, finished, running]
    stop(run)
    assert run.subagents() == [failed, finished, finished]

    # Starts that name no tool call leave open which of two running calls has which id.
    run = CursorRun()
    for ident in ("a", "b"):
        run.pre(ident, "Task", **explore)
    for ident in ("sub-b", "sub-a"):
        run.hook("subagentStart", subagent_id=ident, **explore)
    assert stop(run, "error", subagent_id="sub-a") == []
    run.post("b", "Task", "found", **explore)
    assert run.subagents() == [running, finished]
    stop(run, subagent_id="sub-b")
    assert run.subagents() == [failed, finished]

    # Background subagents get no closing post, so their stops wait only for each other.
    run = CursorRun()
    launch(run, "a", "b", run_in_background=True)
    for ident in ("a", "b"):
        assert run.post(ident, "Task", "launched", run_in_background=True, **explore) == []
    assert stop(run) == []
    assert run.subagents() == [running, running]
    assert len(stop(run)) == 2
    assert run.subagents() == [finished, finished]

    # A launch report is not a completion, even when subagentStart was first to report the call.
    run = CursorRun()
    run.hook("subagentStart", subagent_id="sub", tool_call_id="a", **explore)
    assert run.post("a", "Task", "launched", run_in_background=True, **explore) == []
    assert run.subagents() == [running]
    stop(run)
    assert run.subagents() == [finished]

    # A Task that was refused never stops, so it leaves the next stop unambiguous.
    run = CursorRun()
    launch(run, "a", run_in_background=True)
    run.pre("b", "Task", **explore)
    assert stop(run) == []
    fail(run, "b")
    assert run.subagents() == [finished, failed]


@pytest.mark.parametrize("ids", [{"tool_call_id": "one"}, {}])
def test_collector_cursor_normalization_pairs_a_transcript_task_with_one_hook_call(ids):
    run = CursorRun()
    explore = {"subagent_type": "explore"}
    assert len(run.wrote(called("Task", **explore))) == 1
    assert run.hook("subagentStart", subagent_id="sub-1", **ids, **explore) == []
    if ids:
        assert run.pre("one", "Task", **explore) == []
    # The second subagent starts while the first still runs.
    assert len(run.pre("two", "Task", **explore)) == 1
    run.hook("subagentStart", subagent_id="sub-2", tool_call_id="two", **explore)
    run.hook("subagentStop", subagent_id="sub-1", status="completed")
    run.hook("postToolUseFailure", tool_use_id="two", tool_name="Task", error_message="broke")
    assert (run.subagents(), run.tools()) == ([("explore", "finished"), ("explore", "failed")], {"Task": 2})
    assert run.wrote(called("Task", **explore)) == []


@pytest.mark.parametrize("counters_only", [False, True])
def test_collector_cursor_normalization_keeps_each_shell_calls_own_output(counters_only):
    def ran(code, stdout, **more):
        return json.dumps({"exitCode": code, "stdout": stdout, **more})

    def ended(events):
        (event,) = events
        return event["call_id"], event["tool_call"]["shellToolCall"]["result"]

    def tests(run):
        return run.summary.tests_passed, run.summary.tests_failed, run.summary.steps[-1]["status"]

    shell = {"command": "pytest -q"}

    def start(*idents):
        run = CursorRun(counters_only=counters_only)
        for ident in idents:
            run.pre(ident, "Shell", **shell)
        return run

    def printed(run, output, **more):
        return run.hook("afterShellExecution", output=output, **shell, **more)

    run = start("a", "b")
    assert ended(run.post("a", "Shell", ran(1, "1 failed"), **shell)) == (
        "a", {"success": {"stdout": "1 failed", "exitCode": 1}})
    assert printed(run, "1 failed") + printed(run, "9 passed") == []
    assert ended(run.post("b", "Shell", ran(0, "9 passed"), **shell)) == (
        "b", {"success": {"stdout": "9 passed", "exitCode": 0}})
    assert tests(run) == (9, 0, "ok")

    # With no output of its own, a call takes the terminal's only when no other call can have printed it.
    run = start("a", "b")
    printed(run, "1 failed")
    assert ended(run.post("b", "Shell", ran(0, ""), **shell)) == ("b", {"success": {"stdout": "", "exitCode": 0}})
    run = start("a", "b")
    run.post("a", "Shell", ran(1, "1 failed"), **shell)
    printed(run, "9 passed")
    printed(run, "1 failed")
    assert ended(run.post("b", "Shell", ran(0, ""), **shell))[1]["success"]["stdout"] == "9 passed"

    # An exit code on an output that two calls can have printed ends neither.
    run = start("a", "b")
    assert printed(run, "1 failed", exit_code=1) == []
    assert ended(run.post("b", "Shell", ran(0, "9 passed"), **shell))[0] == "b"
    assert ended(printed(run, "9 passed", exit_code=0))[0] == "a"

    echo = {"command": "echo starting; pytest -q >&2"}
    run = CursorRun(counters_only=counters_only)
    run.pre("c", "Shell", **echo)
    run.post("c", "Shell", ran(1, "starting", stderr="1 failed, 3 passed"), **echo)
    assert tests(run) == (3, 1, "error")

    long = "\n".join(["line"] * 9000)
    run = start("a", "b")
    printed(run, "1 failed")
    run.post("b", "Shell", json.dumps({"stdout": f"{long}\n2 failed, 8 passed", "exitCode": 2}), **shell)
    assert tests(run) == (8, 2, "error")


def test_collector_cursor_normalization_keeps_failure_status_in_counters_mode():
    for counters_only in (False, True):
        run = CursorRun(counters_only=counters_only)
        for command, output in (("pytest -q", "1 failed"), ("make lint", "Synthetic")):
            for ident, code, status in ((command, 1, "error"), (f"{command} again", 0, "ok")):
                run.pre(ident, "Shell", command=command)
                events = run.post(ident, "Shell", json.dumps({"exitCode": code, "stdout": output}), command=command)
                assert run.summary.steps[-1]["status"] == status
                assert not (counters_only and "Synthetic" in json.dumps(events))
        assert run.summary.tests_failed == 1

    # Too long for one spool line, a payload still keeps how the call ended.
    run = CursorRun()
    wide = "\U0001f600" * 30_000
    run.pre("c", "Shell", command="make lint")
    run.post("c", "Shell", json.dumps({"exitCode": 1, "stdout": wide}, ensure_ascii=False), command="make lint")
    run.pre("t", "Task", subagent_type="explore")
    run.hook("subagentStart", subagent_id="sub", subagent_type="explore", tool_call_id="t")
    run.hook("subagentStop", subagent_type="explore", status="error", summary=wide)
    assert ([step["status"] for step in run.summary.steps], run.subagents()) == (
        ["error", "error"], [("explore", "failed")])


def test_collector_cursor_normalization_counts_one_turn_per_message():
    text, task = {"type": "text", "text": "Looking"}, called("Task", subagent_type="explore")

    run = CursorRun()
    assert [event["message"]["id"] for event in run.wrote(text, task, id="msg1")] == ["msg1", "msg1"]
    assert run.row()["turns"] == 1

    # The hook reports the Task before the transcript has its message.
    run = CursorRun()
    run.pre("c1", "Task", subagent_type="explore")
    run.wrote(text, task, id="msg1")
    assert run.hook("afterAgentResponse", text="Looking") == []
    assert run.row()["turns"] == 1
    run.hook("afterAgentResponse", text="Done")
    assert run.row()["turns"] == 2

    # One message can span records, whichever source reports its text first.
    for reported in (False, True):
        run = CursorRun()
        if reported:
            run.hook("afterAgentResponse", text="Looking")
        run.wrote(text, id="msg1", usage=USAGE)
        run.wrote(task, id="msg1", usage=USAGE)
        assert (run.row()["turns"], run.row()["tokens_in"]) == (1, 23)
        run.wrote({"type": "text", "text": "Done"}, id="msg2")
        assert run.row()["turns"] == 2


@pytest.mark.parametrize("counters_only", [False, True])
def test_collector_cursor_normalization_pairs_only_the_same_prose(counters_only):
    run = CursorRun(counters_only=counters_only)
    usage = {"input_tokens": 100}
    events = run.hook("afterAgentResponse", text="Done.") + run.hook("afterAgentThought", text="Synthetic one")
    first = run.wrote({"type": "thinking", "thinking": "Synthetic two"}, {"type": "text", "text": "Starting tests."},
                      id="first", usage=usage)
    assert [event["type"] for event in first] == ["thinking", "assistant"]
    assert (first[1]["message"]["id"], first[1]["message"]["usage"]) == ("first", usage)
    assert run.row()["turns"] == 2
    second = run.wrote({"type": "thinking", "thinking": "Synthetic one"}, {"type": "text", "text": "Done.\n"},
                       id="second", usage=usage)
    assert second == [replied("hook-1", usage=usage)]
    assert run.hook("afterAgentResponse", text=" \n") + run.wrote({"type": "text", "text": " \n"}) == []
    assert (run.row()["turns"], run.row()["tokens_in"]) == (2, 200)
    if counters_only:
        kept = json.dumps([events, first, second, run.state.cursor])
        assert not any(word in kept for word in ("Synthetic", "Done", "Starting"))


@pytest.mark.parametrize("counters_only", [False, True])
def test_collector_cursor_normalization_settles_a_stop_by_the_group_of_its_subagent(counters_only):
    explore = {"subagent_type": "explore"}
    finished, failed = ("explore", "finished"), ("explore", "failed")

    # Dropping the subagent an id names leaves the stop held for its type with only one owner.
    for key, value in (("subagent_id", "sub-b"), ("tool_call_id", "b")):
        run = CursorRun(counters_only=counters_only)
        for ident, data in (("a", {"run_in_background": True}), ("b", {})):
            run.pre(ident, "Task", **explore, **data)
            run.hook("subagentStart", subagent_id=f"sub-{ident}", tool_call_id=ident, **explore)
        run.post("a", "Task", "launched", run_in_background=True, **explore)
        run.post("b", "Task", "found", **explore)
        assert run.hook("subagentStop", status="error", **explore) == []
        assert len(run.hook("subagentStop", status="completed", **{key: value})) == 1
        assert run.subagents() == [failed, finished]

    # A stop with an id but no type still counts for the calls that can have that id.
    run = CursorRun(counters_only=counters_only)
    for ident in ("a", "b"):
        run.pre(ident, "Task", **explore)
    for ident in ("sub-b", "sub-a"):
        run.hook("subagentStart", subagent_id=ident, **explore)
    run.post("b", "Task", "found", **explore)
    assert run.hook("subagentStop", subagent_id="sub-a", status="error") == []
    run.hook("subagentStop", subagent_id="sub-b", status="completed")
    assert run.subagents() == [failed, finished]

    # A stop no call can have made is not taken for the stop of a subagent that starts later.
    run = CursorRun(counters_only=counters_only)
    assert run.hook("subagentStop", status="error", **explore) == []
    run.pre("a", "Task", **explore)
    run.hook("subagentStart", subagent_id="sub-a", tool_call_id="a", **explore)
    run.hook("subagentStop", status="completed", **explore)
    assert run.subagents() == [finished]


@pytest.mark.parametrize("counters_only", [False, True])
def test_collector_cursor_normalization_keeps_output_reported_before_the_calls_hook(counters_only):
    shell = {"command": "pytest -q"}
    lost = {"success": {"stdout": "1 failed", "exitCode": 1}}

    def result(events):
        return events[-1]["tool_call"]["shellToolCall"]["result"]

    # No preToolUse came, whatever the transcript has shown of the call by then.
    for transcripts in (0, 1, 2):
        for ids in ({}, {"tool_use_id": "s"}):
            run = CursorRun(counters_only=counters_only)
            for _ in range(transcripts):
                run.wrote(called("Shell", **shell))
            run.hook("afterShellExecution", output="1 failed", **shell, **ids)
            assert result(run.post("s", "Shell", '{"exitCode":1}', **shell)) == lost
            assert (run.summary.tests_failed, run.summary.steps[0]["status"]) == (1, "error")
            assert run.summary.commands == max(1, transcripts)

    # A transcript call that no hook has named yet has not run, so it does not compete for the output.
    run = CursorRun(counters_only=counters_only)
    run.pre("a", "Shell", **shell)
    run.wrote(called("Shell", **shell), called("Shell", **shell))
    run.hook("afterShellExecution", output="1 failed", **shell)
    assert result(run.post("a", "Shell", '{"exitCode":1}', **shell)) == lost

    # Output from before a call started is not that call's.
    run = CursorRun(counters_only=counters_only)
    run.hook("afterShellExecution", output="1 failed", **shell)
    run.pre("b", "Shell", **shell)
    run.hook("afterShellExecution", output="9 passed", **shell)
    assert result(run.post("b", "Shell", '{"exitCode":0}', **shell)) == {
        "success": {"stdout": "9 passed", "exitCode": 0}}


@pytest.mark.parametrize("counters_only", [False, True])
def test_collector_cursor_normalization_matches_shell_output_by_exit_code(counters_only):
    def finish(command, reports, posts):
        run = CursorRun(counters_only=counters_only)
        for ident in ("a", "b"):
            run.pre(ident, "Shell", command=command)
        for output, exit_code in reports:
            codes = {} if exit_code is None else {"exit_code": exit_code}
            assert run.hook("afterShellExecution", command=command, output=output, **codes) == []
        ended = [event for ident, output in posts for event in run.post(ident, "Shell", output, command=command)]
        return {event["call_id"]: event["tool_call"]["shellToolCall"]["result"]["success"] for event in ended}

    zero, one = '{"exitCode":0}', '{"exitCode":1}'
    for reports in ([("", 1), ("", 0)], [("", 0), ("", 1)]):
        for posts in ([("b", zero), ("a", one)], [("a", one), ("b", zero)]):
            assert finish("make lint", reports, posts) == {
                "a": {"stdout": "", "exitCode": 1}, "b": {"stdout": "", "exitCode": 0}}

    ran = [("1 failed", 1), ("9 passed", 0)]
    for reports in (ran, ran[::-1]):
        for posts in ([("b", zero), ("a", one)], [("a", one), ("b", zero)]):
            assert finish("pytest -q", reports, posts) == {
                "a": {"stdout": "1 failed", "exitCode": 1}, "b": {"stdout": "9 passed", "exitCode": 0}}

    # With nothing to tell two outputs apart, each call keeps only what its own post says.
    assert finish("pytest -q", [("1 failed", None), ("9 passed", None)], [("b", zero), ("a", one)]) == {
        "a": {"stdout": "", "exitCode": 1}, "b": {"stdout": "", "exitCode": 0}}
    assert finish("pytest -q", [("", 1), ("", 0)], [("b", "{}"), ("a", one)]) == {
        "a": {"stdout": "", "exitCode": 1}, "b": {"stdout": ""}}


@pytest.mark.parametrize("counters_only", [False, True])
def test_collector_cursor_normalization_counts_a_message_that_only_launches_a_task(counters_only):
    task, done = called("Task", subagent_type="explore"), {"type": "text", "text": "Done."}
    usage = {"input_tokens": 100}

    def ids(events):
        return [event["message"]["id"] for event in events]

    run = CursorRun(counters_only=counters_only)
    assert ids(run.wrote(task, id="first")) == ["first"]
    assert ids(run.wrote(done, id="last", usage=usage)) == ["last"]
    assert (run.row()["turns"], run.row()["tokens_in"]) == (2, 100)

    # An earlier message does not take the Task over, and records without ids are separate messages.
    run = CursorRun(counters_only=counters_only)
    run.wrote({"type": "text", "text": "Looking"})
    assert ids(run.wrote(task)) == ["transcript-chat-200"]
    run.wrote(done, usage=usage)
    assert run.row()["turns"] == 3

    # The hooks report the Task first, as the first event of the run or after another message.
    for before in (0, 1):
        run = CursorRun(counters_only=counters_only)
        if before:
            run.hook("afterAgentResponse", text="Looking")
        run.pre("c1", "Task", subagent_type="explore")
        if before:
            run.wrote({"type": "text", "text": "Looking"}, id="zero")
        run.wrote(task, id="first")
        assert run.row()["turns"] == before + 1
        run.wrote(done, id="last", usage=usage)
        run.hook("afterAgentResponse", text="Done.")
        assert (run.row()["turns"], run.row()["tokens_in"]) == (before + 2, 100)
        assert len(run.subagents()) == 1

    # Without ids, the next record shows that the Task's record was a message of its own.
    for hook_first in (False, True):
        run = CursorRun(counters_only=counters_only)
        run.pre("c1", "Task", subagent_type="explore")
        assert run.wrote(task) == []
        if hook_first:
            run.hook("afterAgentResponse", text="Done.")
        run.wrote(done, usage=usage)
        assert (run.row()["turns"], run.row()["tokens_in"], len(run.subagents())) == (2, 100, 1)

    # Later records of the same message stay in its turn.
    run = CursorRun(counters_only=counters_only)
    run.wrote(task, id="first")
    run.wrote(done, id="first", usage=usage)
    run.wrote(called("Task", subagent_type="shell"), id="first")
    assert (run.row()["turns"], run.row()["tokens_in"], len(run.subagents())) == (1, 100, 2)


@pytest.mark.parametrize("counters_only", [False, True])
def test_collector_cursor_normalization_keeps_what_every_possible_shell_report_agrees_on(counters_only):
    def finish(reports, *posts):
        run = CursorRun(counters_only=counters_only)
        for ident, _ in posts:
            run.pre(ident, "Shell", command="pytest -q")
        ended = [event for output, exit_code in reports for event in run.hook(
            "afterShellExecution", command="pytest -q", output=output, exit_code=exit_code)]
        ended += [event for ident, output in posts
                  for event in run.post(ident, "Shell", json.dumps(output), command="pytest -q")]
        results = {event["call_id"]: event["tool_call"]["shellToolCall"]["result"]["success"] for event in ended}
        assert len(ended) == len(results) == len(posts)
        return [(results[ident]["stdout"], results[ident].get("exitCode")) for ident, _ in posts], [
            step["status"] for step in run.summary.steps]

    lost, passed = ("1 failed", 1), ("9 passed", 0)
    assert finish([lost, lost], ("a", {}), ("b", {})) == ([lost, lost], ["error", "error"])
    # A post with its own output can still lack the exit code.
    assert finish([lost, lost], ("a", {"stdout": "1 failed"}), ("b", {"stdout": "1 failed"})) == (
        [lost, lost], ["error", "error"])
    assert finish([passed, lost], ("a", {"stdout": "1 failed"}), ("b", {})) == ([lost, passed], ["error", "ok"])

    # The reports can agree on the exit code but not the output, or on the output but not the exit code.
    assert finish([lost, ("2 failed", 1)], ("a", {}), ("b", {})) == ([("", 1), ("", 1)], ["error", "error"])
    assert finish([lost, ("2 failed", 1)], ("a", {}), ("b", {"stdout": "2 failed"})) == (
        [("", 1), ("2 failed", 1)], ["error", "error"])
    assert finish([lost, ("1 failed", 2)], ("a", {}), ("b", {}))[0] == [("1 failed", None), ("1 failed", None)]
    assert finish([passed, lost], ("a", {}), ("b", {}))[0] == [("", None), ("", None)]

    # What the last post says of its call still tells the reports apart after another call ended without any.
    for reports in ([lost, passed], [passed, lost]):
        assert finish(reports, ("a", {}), ("b", {"exitCode": 1}))[0] == [("", None), lost]
        assert finish(reports, ("a", {}), ("b", {"stdout": "1 failed"}))[0] == [("", None), lost]

    # A report that fits an ended call better is not another call's.
    zero = {"exitCode": 0, "stdout": "9 passed"}
    assert finish([passed, lost, lost], ("a", zero), ("b", {}), ("c", {}))[0] == [passed, lost, lost]
    assert finish([passed, lost, lost], ("a", {}), ("b", zero), ("c", {}))[0] == [("", None), passed, lost]


@pytest.mark.parametrize("counters_only", [False, True])
@pytest.mark.parametrize("usage", [{}, {"usage": {"input_tokens": 100}}])
def test_collector_cursor_normalization_counts_a_split_message_once_in_any_order(counters_only, usage):
    def texts(text):
        return {"type": "text", "text": text}

    task, tokens = called("Task", subagent_type="explore"), {"usage": {"input_tokens": 100}}
    pre = ("pre", "t", "Task"), {"subagent_type": "explore"}

    def turns(hooks, records):
        """The turns and tokens of every order that keeps each source's own."""
        seen = set()
        for at in itertools.combinations(range(len(hooks) + len(records)), len(hooks)):
            run, hook, record = CursorRun(counters_only=counters_only), iter(hooks), iter(records)
            for step in range(len(hooks) + len(records)):
                if step in at:
                    (method, *args), data = next(hook)
                    getattr(run, method)(*args, **data)
                else:
                    ident, block, more = next(record)
                    run.wrote(block, id=ident, **more)
            seen.add((run.row()["turns"], run.row()["tokens_in"], len(run.subagents())))
        return seen

    def response(text):
        return ("hook", "afterAgentResponse"), {"text": text}

    for hooks in ([pre, response("Looking")], [response("Looking"), pre]):
        assert turns(hooks, [("first", task, usage), ("first", texts("Looking"), tokens)]) == {(1, 100, 1)}
        assert turns(hooks, [("first", texts("Looking"), tokens), ("first", task, usage)]) == {(1, 100, 1)}
        # The same hooks also come from two messages.
        assert turns(hooks, [("first", task, usage), ("last", texts("Looking"), tokens)]) == {
            (2, 200 if usage else 100, 1)}
        assert turns([*hooks, response("Done")], [
            ("first", task, usage), ("first", texts("Looking"), tokens), ("last", texts("Done"), tokens)]) == {(2, 200, 1)}

    # Usage alone gives a message a turn, so a later text must join it.
    read = called("Read", path="/w/a.py")
    assert turns([response("Looking")], [("first", read, tokens), ("first", texts("Looking"), tokens)]) == {(1, 100, 0)}
    # Without ids, the two records are two messages.
    assert turns([response("Looking")], [(None, read, tokens), (None, texts("Looking"), {})]) == {(2, 100, 0)}

    # A subagent's transcript can come between, and its message can take the turn of the other's text.
    run = CursorRun(counters_only=counters_only)
    run.hook("afterAgentResponse", text="Looking")
    run.record({"role": "assistant", "message": {"id": "nested", "content": [task]}}, file_stem="child")
    run.hook("afterAgentResponse", text="Nested")
    run.record({"role": "assistant", "message": {"id": "nested", "content": [texts("Nested")]}}, file_stem="child")
    run.wrote(texts("Looking"), id="first", **usage)
    assert run.row()["turns"] == 2


def test_collector_cursor_normalization_state_is_bounded_and_mirrors_the_host():
    assert collect._call_identity("Shell", {"b": 1, "a": "é"}) == telemetry._call_identity("Shell", {"a": "é", "b": 1})
    assert collect._CURSOR_USAGE_KEYS == telemetry.Summary._CURSOR_USAGE_KEYS
    state = {}
    normalizer = collect.CursorNormalizer(state, str)
    for n in range(collect.CURSOR_STATE_CAP + 20):
        record = {"tool_use_id": f"c{n}", "tool_name": "Read", "tool_input": {"path": f"/w/{n}"}}
        normalizer.normalize_transcript({"role": "assistant", "content": [called("Read", path=f"/w/{n}")]},
                                        file_stem="chat", offset=n)
        normalizer.normalize_hook({"event": "postToolUse"} | record)
        normalizer.normalize_hook({"event": "preToolUse"} | record | {"tool_use_id": f"open{n}"})
        task = {"tool_use_id": f"t{n}", "tool_name": "Task", "tool_input": {"subagent_type": "explore"}}
        normalizer.normalize_hook({"event": "postToolUse"} | task)
        normalizer.normalize_hook({"event": "preToolUse"} | task | {"tool_use_id": f"wait{n}"})
    for _ in range(collect.CURSOR_STATE_CAP + 20):
        assert normalizer.normalize_hook({"event": "subagentStop", "subagent_type": "explore"}) == []
    assert {len(kept) for kept in state.values() if isinstance(kept, (dict, list))} == {collect.CURSOR_STATE_CAP}


class CursorSandbox(Sandbox):
    hook_env = {}

    def __init__(self, tmp_path, s3):
        super().__init__(tmp_path, s3)
        s3.harness = "cursor"
        self.projects = tmp_path / ".cursor" / "projects"
        self.sessions = self.projects / str(self.cwd)[1:].replace("/", "-") / "agent-transcripts"
        self.sessions.mkdir(parents=True)
        self.settings |= {"harness": "cursor", "cursor_dir": str(self.projects.parent)}
        self.config.write_text(json.dumps(self.settings))
        self.hooks = self.cwd / ".cursor" / "hooks.json"
        self.exclude = self.cwd / ".git" / "info" / "exclude"
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.cwd, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              capture_output=True, text=True, check=True).stdout

    def write(self, *records, session="one/one"):
        (self.sessions / session).parent.mkdir(parents=True, exist_ok=True)
        return super().write(*records, session=session)

    def fire(self, event, **payload):
        (entry,) = json.loads(self.hooks.read_text())["hooks"][event]
        done = subprocess.run(shlex.split(entry["command"]), input=json.dumps(payload).encode(), cwd=self.cwd,
                              env=self.hook_env, capture_output=True, timeout=5)
        assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")


@pytest.fixture
def cursor_sandbox(tmp_path, s3):
    box = CursorSandbox(tmp_path, s3)
    yield box
    box.command("stop")


def wrote(*blocks):
    return {"role": "assistant", "message": {
        "content": [{"type": "text", "text": block} if isinstance(block, str) else block for block in blocks]}}


def sent(batches):
    return [event.event for item in batches for event in item.events]


def test_collector_cursor_uploads_incrementally(cursor_sandbox, s3):
    box, expected = cursor_sandbox, []

    def arrives(*events):
        expected.extend(events)
        began = time.monotonic()
        s3.wait_for(lambda batches: len(sent(batches)) >= len(expected))
        assert sent(s3.batches()) == expected
        assert time.monotonic() - began < 5
        return s3.batches()[-1].header.source

    box.command("start", ORCH_TELEMETRY="off")
    assert not box.state.exists() and not box.hooks.parent.exists()

    path = box.write(wrote("one"))
    box.command("start")
    assert arrives(replied("transcript-one-0", "one")) == "transcript"

    installed = box.hooks.read_bytes()
    assert set(json.loads(installed)["hooks"]) == collect._HOOK_EVENTS
    assert not any(value in installed.decode() for value in (s3.url, *FORM.values()))
    assert box.git("status", "--porcelain") == ""
    box.git("check-ignore", "-q", ".cursor/hooks.json")

    shell = {"command": "pytest -q"}
    call = {"tool_use_id": "c1", "tool_name": "Shell", "tool_input": shell, "transcript_path": str(path)}
    box.fire("preToolUse", **call)
    arrives(tool_call("started", "c1", "shellToolCall", shell))
    box.fire("postToolUse", **call, tool_output=json.dumps({"exitCode": 0, "stdout": "3 passed"}))
    arrives(tool_call("completed", "c1", "shellToolCall", shell, success={"stdout": "3 passed", "exitCode": 0}))
    box.fire("afterAgentResponse", text="Done")
    assert arrives(replied("hook-1", "Done")) == "transcript+hooks"

    box.write(wrote("Looking"), session="one/subagents/child")
    arrives(replied("transcript-child-0", "Looking") | {"parent_tool_use_id": "child"})
    box.write(wrote(called("Shell", **shell)), wrote("Done"))
    offset = path.stat().st_size
    box.write(wrote("two"))
    arrives(replied(f"transcript-one-{offset}", "two"))

    offset = path.stat().st_size
    box.write(wrote("last"))
    box.command("stop")
    batches = s3.batches()
    assert sent(batches) == [*expected, replied(f"transcript-one-{offset}", "last")]
    assert [item.header.final for item in batches] == [False] * (len(batches) - 1) + [True]
    assert [item.header.batch for item in batches] == list(range(1, len(batches) + 1))
    assert s3.seqs() == list(range(1, len(expected) + 2))

    box.command("start")
    assert box.hooks.read_bytes() == installed
    assert box.exclude.read_text().splitlines().count("/.cursor/hooks.json") == 1


@pytest.mark.parametrize(("tracked", "content"), [
    (".cursor/hooks.json", '{"version": 1, "hooks": {}}\n'), (".gitignore", "!.cursor/hooks.json\n")])
def test_collector_cursor_leaves_tracked_hooks_alone(cursor_sandbox, s3, tracked, content):
    box = cursor_sandbox
    (box.cwd / tracked).parent.mkdir(exist_ok=True)
    (box.cwd / tracked).write_text(content)
    box.git("add", "-A")
    box.git("commit", "-qm", "own")
    exclude = box.exclude.read_bytes()

    box.write(wrote("one"))
    box.command("start")
    s3.wait_for(lambda batches: len(sent(batches)) == 1)
    box.write(wrote("two"))
    box.command("stop")

    assert (box.cwd / tracked).read_text() == content
    assert box.hooks.exists() == (tracked == ".cursor/hooks.json")
    assert box.exclude.read_bytes() == exclude and box.git("status", "--porcelain") == ""
    assert [event["message"]["content"][0]["text"] for event in sent(s3.batches())] == ["one", "two"]
    assert {item.header.source for item in s3.batches()} == {"transcript"}


def test_collector_cursor_hooks_install_only_where_git_hides_them(cursor_sandbox, tmp_path):
    box = cursor_sandbox

    def install():
        return collect.install_cursor_hooks(collect.Config(**box.settings), box.config)

    box.hooks.parent.mkdir()
    box.hooks.write_text("own")
    assert not install() and box.hooks.read_text() == "own"
    box.hooks.unlink()
    box.hooks.symlink_to(tmp_path / "elsewhere")
    assert not install() and not (tmp_path / "elsewhere").exists()
    box.hooks.unlink()

    box.exclude.write_text("*.log")
    assert install()
    assert box.exclude.read_text() == "*.log\n/.cursor/hooks.json\n"
    shutil.rmtree(box.hooks.parent)
    shutil.rmtree(box.cwd / ".git")
    assert not install() and not box.hooks.parent.exists()


def test_collector_cursor_finds_only_this_workspaces_transcript(cursor_sandbox, tmp_path):
    box = cursor_sandbox
    outside = tmp_path / "outside.jsonl"
    outside.touch()

    def find(hint=None):
        return collect.find_cursor_transcript(box.projects.parent, str(box.cwd), hint and str(hint))

    other = box.projects / "other" / "agent-transcripts" / "new.jsonl"
    other.parent.mkdir(parents=True)
    other.touch()
    child = box.write(session="one/subagents/child")
    (box.sessions / "link.jsonl").symlink_to(outside)
    assert find() is None
    nested, flat = box.write(session="one/one"), box.write(session="two")
    flat_child = box.write(session="two/subagents/child")
    assert find() == flat
    assert (collect._cursor_subagents(nested), collect._cursor_subagents(flat)) == ([child], [flat_child])

    assert find(nested) == nested and find(other) == other
    for refused in (outside, child, box.sessions / "link.jsonl", box.sessions / "gone.jsonl", "relative.jsonl",
                    box.projects / "loose.jsonl", "/" + "x" * 5000, "nul\0.jsonl"):
        assert find(refused) == flat

    box.sessions.parent.rename(box.projects / box.sessions.parent.name.replace(".", "-"))
    assert find().name == "two.jsonl"


def test_collector_cursor_splits_full_batches_without_double_counting(cursor_sandbox, s3):
    collector = cursor_sandbox.collector(max_bytes=4096)
    hooks = [{"event": "preToolUse", "tool_use_id": f"c{n}", "tool_name": "Read", "tool_input": {"path": f"/w/{n}-1"}}
             for n in range(20)]
    Path(collector.spool).write_text("".join(json.dumps(hook) + "\n" for hook in hooks))
    records = [wrote(str(n) * 300, *(called("Read", path=f"/w/{n}-{at}") for at in range(4))) for n in range(20)]
    too_big = wrote(*(called("Read", path=f"/w/{at}-1") for at in range(20, 80)))
    path = cursor_sandbox.write(*records, too_big)
    assert collector.pump()
    dropped_call = hooks[0] | {"tool_use_id": "c20", "tool_input": {"path": "/w/20-1"}}
    with open(collector.spool, "a") as spool:
        spool.write(json.dumps(dropped_call) + "\n")
    assert collector.pump()

    once, expected, offset = collect.CursorNormalizer({}, str), [], 0
    for hook in hooks:
        expected += once.normalize_hook(hook)
    for line in path.read_bytes().splitlines(keepends=True):
        if json.loads(line) != too_big:
            expected += once.normalize_transcript(json.loads(line), file_stem="one", offset=offset)
        offset += len(line)
    expected += once.normalize_hook(dropped_call)
    assert sent(s3.batches()) == expected
    assert s3.seqs() == list(range(1, len(expected) + 1))
    assert len(s3.posts) > 5 and max(len(raw) for _, raw in s3.posts) <= 4096
    assert s3.batches()[-1].header.dropped == 1
    assert json.loads(collector.state_path.read_text())["cursor"] == json.loads(json.dumps(collector.state.cursor))


def spooled(collector, event, **payload):
    record = collect.clean_hook_payload(event, payload, collector.redact, collector.config.counters_only)
    with open(collector.spool, "ab") as spool:
        spool.write(collect._hook_line(record))


def test_collector_cursor_keeps_a_subagents_calls_apart_from_its_parents(cursor_sandbox, s3):
    box = cursor_sandbox
    collector, read, args = box.collector(), called("Read", path="/w/README.md"), {"path": "/w/README.md"}
    path = box.write(wrote("working"), session="run/run")
    box.write(wrote(read), session="run/subagents/worker")
    call = {"tool_name": "Read", "tool_input": args, "transcript_path": str(path)}
    spooled(collector, "preToolUse", tool_use_id="root-call", **call)
    assert collector.pump()
    box.write(wrote(read), session="run/run")
    spooled(collector, "postToolUse", tool_use_id="root-call", tool_output="body", **call)
    collector.finish(time.monotonic() + 5)
    assert sent(s3.batches()) == [
        tool_call("started", "root-call", "readToolCall", args), replied("transcript-run-0", "working"),
        tool_call("started", "transcript-worker-0-0", "readToolCall", args) | {"parent_tool_use_id": "worker"},
        tool_call("completed", "root-call", "readToolCall", args, success={"content": "body"})]


@pytest.mark.parametrize("names", ["path", "conversation", "conversation of a known file"])
@pytest.mark.parametrize("main", ["run", ""])
def test_collector_cursor_names_the_subagent_of_a_hook_that_comes_first(cursor_sandbox, s3, names, main):
    box = cursor_sandbox
    collector, own = box.collector(), {"parent_tool_use_id": "worker"}
    path = box.write(session="run/run")
    root = {"conversation_id": main, "transcript_path": str(path)}
    child = {"conversation_id": "worker", "transcript_path": str(path), "parent_conversation_id": main}
    if names == "path":
        child = {"conversation_id": main, "transcript_path": str(path.parent / "subagents" / "worker.jsonl")}
    if names == "conversation of a known file":
        box.write(session="run/subagents/worker")
    else:
        spooled(collector, "preToolUse", tool_use_id="task", tool_name="Task",
                tool_input={"subagent_type": "explore"}, **root)
        spooled(collector, "subagentStart", subagent_id="worker", subagent_type="explore", tool_call_id="task",
                **child | {"parent_conversation_id": main})
    shell, output = {"command": "pytest -q"}, {"command": "pytest -q", "output": "1 passed"}
    spooled(collector, "preToolUse", tool_use_id="w1", tool_name="Shell", tool_input=shell, **child)
    spooled(collector, "preToolUse", tool_use_id="r1", tool_name="Shell", tool_input=shell, **root)
    # Neither names its call, so only the session tells whose output it is.
    spooled(collector, "afterShellExecution", exit_code=0, **output, **child)
    spooled(collector, "afterAgentThought", text="Hm", **child)
    spooled(collector, "afterAgentResponse", text="Done", **child)
    spooled(collector, "afterAgentThought", text="Hm", **root)
    spooled(collector, "afterAgentResponse", text="Done", **root)
    assert collector.pump()
    started = [event for event in sent(s3.batches()) if event.get("subtype") == "started"]
    assert started == [tool_call("started", "w1", "shellToolCall", shell) | own,
                       tool_call("started", "r1", "shellToolCall", shell)]
    ended = [event for event in sent(s3.batches()) if event["type"] == "tool_call" and event not in started]
    assert ended == [tool_call("completed", "w1", "shellToolCall", shell,
                               success={"stdout": "1 passed", "exitCode": 0}) | own]
    thought = {"type": "thinking", "subtype": "completed", "text": "Hm"}
    assert sent(s3.batches())[-4:] == [thought | own, replied("hook-worker-1", "Done") | own, thought,
                                       replied("hook-1", "Done")]

    # Each transcript reports only what its own hooks have.
    count = len(sent(s3.batches()))
    same = wrote({"type": "thinking", "thinking": "Hm"}, called("Shell", **shell), "Done")
    box.write(same, session="run/run")
    box.write(same, wrote("More"), session="run/subagents/worker")
    offset = len(json.dumps(same)) + 1
    if names != "conversation of a known file":
        spooled(collector, "subagentStop", subagent_type="explore", status="completed", summary="found",
                agent_transcript_path=str(path.parent / "subagents" / "worker.jsonl"), **child)
    assert collector.pump()
    stopped = [] if names == "conversation of a known file" else [
        {"type": "user", "message": {"role": "user", "content": [tool_result("task", "found", is_error=False)]}}]
    assert sent(s3.batches())[count:] == [*stopped, replied(f"transcript-worker-{offset}", "More") | own]


@pytest.mark.parametrize("names_transcript", [True, False])
def test_collector_cursor_names_an_unseen_subagent_before_its_file_exists(cursor_sandbox, s3, names_transcript):
    box, read, args = cursor_sandbox, called("Read", path="/work/README.md"), {"path": "/work/README.md"}
    path = box.write(wrote("working"), session="run/run")
    box.command("start")

    def fire(conversation, ident):
        call = {"tool_use_id": ident, "tool_name": "Read", "tool_input": args, "conversation_id": conversation,
                "transcript_path": str(path) if names_transcript else None}
        box.fire("preToolUse", **call)
        box.fire("postToolUse", **call, tool_output="body")
        return [tool_call("started", ident, "readToolCall", args),
                tool_call("completed", ident, "readToolCall", args, success={"content": "body"})]

    def calls(batches):
        return [event for event in sent(batches) if event["type"] == "tool_call"]

    expected = [event | {"parent_tool_use_id": "worker"} for event in fire("worker", "w1")]
    s3.wait_for(lambda batches: len(calls(batches)) == 2)
    expected += fire("run", "r1")
    s3.wait_for(lambda batches: len(calls(batches)) == 4)
    box.write(wrote(read), session="run/subagents/worker")
    box.write(wrote(read), session="run/run")
    box.command("stop")
    assert calls(s3.batches()) == expected


def test_collector_cursor_tells_the_main_conversation_by_its_transcripts_name(cursor_sandbox, s3):
    box = cursor_sandbox
    collector, seen = box.collector(), 0

    def owner(conversation, **payload):
        nonlocal seen
        seen += 1
        spooled(collector, "afterAgentThought", text=f"thought {seen}", conversation_id=conversation, **payload)
        assert collector.pump()
        return sent(s3.batches())[-1].get("parent_tool_use_id")

    # Until there is a transcript, only the order of the hooks tells.
    assert [owner("run"), owner("worker"), owner("run"), owner("")] == [None, "worker", None, None]
    path = box.write(session="run/run")
    box.write(session="run/subagents/known")
    assert [owner("other"), owner("known"), owner("worker"), owner("run")] == ["other", "known", "worker", None]

    # A subagent that launches another is still a subagent, and so is the first one seen of a new session.
    spooled(collector, "preToolUse", tool_use_id="t1", tool_name="Task", tool_input={"subagent_type": "explore"},
            conversation_id="worker")
    spooled(collector, "subagentStart", subagent_id="t1", tool_call_id="t1", subagent_type="explore",
            conversation_id="worker", parent_conversation_id="worker")
    assert [owner("worker"), owner("run", transcript_path=str(path))] == ["worker", None]
    later = str(path.parent.parent / "two" / "two.jsonl")
    assert [owner("worker", transcript_path=later), owner("two"), owner("worker")] == ["worker", None, "worker"]


def test_collector_cursor_normalization_ends_a_call_in_the_session_that_started_it():
    run = CursorRun()
    own = {"parent_tool_use_id": "a"}

    def hook(event, child, **payload):
        record = collect.clean_hook_payload(event, payload, str, False)
        return run.feed("hook", record, parent_tool_use_id=child)

    explore = {"subagent_type": "explore"}
    hook("preToolUse", None, tool_use_id="t1", tool_name="Task", tool_input=explore)
    hook("subagentStart", None, subagent_id="a", tool_call_id="t1", **explore)
    (nested,) = hook("preToolUse", "a", tool_use_id="t2", tool_name="Task", tool_input=explore)
    assert nested["parent_tool_use_id"] == "a" and nested["message"]["id"] == "hook-a-1"
    assert hook("subagentStart", None, subagent_id="b", tool_call_id="t2", **explore) == []
    # The ids win over a hook that does not say which session it is from.
    (stopped,) = hook("subagentStop", None, subagent_id="b", status="completed", summary="found", **explore)
    assert stopped == {"type": "user", "message": {"role": "user", "content": [
        tool_result("t2", "found", is_error=False)]}} | own
    (started,) = hook("preToolUse", "a", tool_use_id="c1", tool_name="Read", tool_input={"path": "/w/a"})
    assert run.feed("hook", {"event": "postToolUse", "tool_use_id": "c1", "clipped": True}) == [
        started | {"subtype": "completed", "tool_call": {"readToolCall": {
            "args": {"path": "/w/a"}, "result": {"success": {"content": ""}}}}}]
    assert run.subagents() == [("explore", "running"), ("explore", "finished")]

    for n in range(collect.CURSOR_CHILD_CAP + 5):
        hook("preToolUse", f"child{n}", tool_use_id=f"x{n}", tool_name="Read", tool_input={"path": "/w/a"})
        hook("afterAgentThought", "a", text=f"thought {n}")
    assert len(run.state.cursor["children"]) == collect.CURSOR_CHILD_CAP and "a" in run.state.cursor["children"]


ACCESS_KEY, STORE_SECRET, PROVIDER_KEY = "example-access-id", "example-store-value", "example-provider-value"
PROMPT, ARGUMENT, TASK = "example prompt marker", "example argument marker", "Example task text."


class PolicyS3(FakeS3):
    def takes(self, form, raw):
        for condition in json.loads(base64.b64decode(form["policy"]))["conditions"]:
            match condition:
                case ["starts-with", field, prefix]:
                    allowed = form[field.removeprefix("$")].startswith(prefix)
                case ["content-length-range", low, high]:
                    allowed = low <= len(raw) <= high
                case _:
                    allowed = all(form[name] == value for name, value in condition.items() if name != "bucket")
            if not allowed:
                return False
        return True


class SigningStorage(S3Storage):
    links = ()

    def _post_form(self, *args):
        link = super()._post_form(*args)
        self.links += (link,)
        return link


class LiveRun(dev._FollowedRun):
    def __init__(self, tmp_path, s3, harness, action):
        super().__init__(
            tmp_path, action=action, recipient=harness, runner_name=f"{harness}-cloud",
            storage=SigningStorage(bucket="bucket", region="us-east-1", access_key_id=ACCESS_KEY,
                                   secret_key=STORE_SECRET, endpoint=s3.url.removesuffix("/bucket")),
            detail={"brief_text": TASK, "plan_text": "Example plan.", "instruction": "Example fix."})
        self.brief = self.runner.launched[0].brief
        s3.job_id, s3.attempt, s3.prefix, s3.harness = self.job.id, 1, self.prefix, harness

    def new_worker(self, *, follow_in_background=True):
        return super().new_worker(follow_in_background=follow_in_background)

    def shell_block_after(self, heading):
        return re.search(r"^ *```bash\n(.*?)^ *```$", self.brief[self.brief.index(heading):], re.M | re.S)[1]

    def link(self, name):
        return next(link for link in self.storage.links if link.key.endswith(name))

    def hand_off(self):
        header = dev._PLAN_HANDOFF.replace(b"claude-bot", f"{self.request.recipient}-bot".encode())
        for name, body in (("handoff.md", header), ("manifest.json", b"{}")):
            link = self.link(name)
            assert collect.post_multipart(link.url, link.fields, link.key, body, 5)

    def shown(self):
        return [(item["kind"], item.get("text") or item["title"])
                for item in map(json.loads, self.replay().splitlines())]

    def assert_live(self, events):
        assert dev._wait_until(lambda: self.events() == events, 5), (self.events(), events, self.logs)
        assert (self.row()["finished_at"], self.states()) == (None, ("running", "launched"))


class BriefShell:
    def __init__(self, tmp_path, s3):
        super().__init__(tmp_path, s3)
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin" / "python3").symlink_to(sys.executable)
        self.env = {"HOME": str(tmp_path), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                    "ANTHROPIC_API_KEY": PROVIDER_KEY}
        self.hook_env = self.env

    def shell(self, script):
        done = subprocess.run(["bash", "-c", script], cwd=self.cwd, env=self.env, capture_output=True, text=True,
                              timeout=30)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


class ClaudeCloud(BriefShell, Sandbox):
    shown = [("assistant", "I'll read the app first."), ("tool_start", "Read"), ("tool_end", "Read"),
             ("tool_start", "Edit"), ("tool_end", "Edit"), *[("tool_start", "command"), ("tool_end", "command")] * 2,
             ("assistant", "Done; one test still fails.")]

    def write_in_steps(self):
        fixture = Path(__file__).parent / "fixtures" / "telemetry" / "claude_stream.jsonl"
        lines = [{"type": "user", "message": {"role": "user", "content": PROMPT}},
                 *(line for line in map(json.loads, fixture.read_text().splitlines())
                   if line["type"] in ("assistant", "user"))]
        for start, end in itertools.pairwise((0, 2, 6, 10, 11)):
            self.write(*lines[start:end])
            yield end - 1

    def write_everywhere(self, text):
        self.write(
            {"type": "user", "message": {"role": "user", "content": PROMPT}}, said(f"Posting {text}"),
            {"type": "assistant", "message": {"id": "msg_2", "content": [
                tool_use("t1", "Bash", command=f"curl {text}", description=text),
                tool_use("t2", "Edit", file_path="/w/a.py", old_string=ARGUMENT, new_string=ARGUMENT),
                tool_use("t3", "Write", file_path="/w/b.py", content=ARGUMENT),
                tool_use("t4", "TodoWrite", todos=[
                    {"content": text, "activeForm": f"Posting {text}", "status": "in_progress"}])]}},
            {"type": "user", "message": {"role": "user", "content": [tool_result("t1", f"Posted {text}")]}})
        return 3


# A real `cursor-agent -p` session, recorded and sanitized by https://github.com/sloprail/harness-mocks at commit
# ca2f29fb817d89d3c0d6d34dc303c1b57da7fa65, cursor-mock/snapshots/runs/shell-exit-status/samples/20261001-185716
# (MIT License, Copyright (c) 2026 harness-mocks contributors).
# It has every transcript record, and every payload of a hook the collector installs, each in recorded order.
# The recording does not time the transcript records. Its payloads first name the file at the first
# afterShellExecution, so each call's record is put before its afterShellExecution. Blank lines divide the replay.
CURSOR_SESSION_ID = "76b9be4d-4628-44a4-8b98-cf3e32ee7a75"
CURSOR_ENVELOPE = {  # what the payloads below share
    "conversation_id": CURSOR_SESSION_ID, "generation_id": CURSOR_SESSION_ID, "model": "default",
    "session_id": CURSOR_SESSION_ID, "cursor_version": "2026.09.28-64d2043", "user_email": None}
CURSOR_THOUGHT = {"model": "cursor-grok-4.5-high", "model_id": "grok-4.5", "model_params": [
    {"id": "effort", "value": "high"}, {"id": "speed", "value": "default"}]}
CURSOR_SESSION = r"""
afterAgentThought {"generation_id":"5c74d5df-8c96-4889-9b16-ac27f803828e-0-93oj","text":"I will run four separate shell tool calls in order.\n\nI will run the commands sequentially rather than in parallel to respect the \"in order\" instruction.","duration_ms":5829,"transcript_path":null}
preToolUse {"tool_name":"Shell","tool_input":{"command":"grep zzz /dev/null","cwd":"","timeout":30000},"tool_use_id":"a8246192-3e01-42d5-97cc-e5fd33b43772","cwd":"","transcript_path":null}
transcript {"role":"user","message":{"content":[{"type":"text","text":"<timestamp/>\n<user_query>\nDo these as separate shell tool calls, one command per call, in order, whatever happens: 1) grep zzz /dev/null 2) sh -c 'echo SOME-OUTPUT; exit 1' 3) sh -c 'echo MORE-OUTPUT; echo ERR-OUTPUT >&2; exit 2' 4) echo FINE. Then reply only DONE.\n</user_query>"}]}}
transcript {"role":"assistant","message":{"content":[{"type":"text","text":"Running the four commands as separate shell calls, in order."},{"type":"tool_use","name":"Shell","input":{"command":"grep zzz /dev/null","description":"grep zzz in /dev/null"}}]}}

afterShellExecution {"command":"grep zzz /dev/null","output":"","duration":677.609,"sandbox":false}
postToolUseFailure {"tool_name":"Shell","tool_input":{"command":"grep zzz /dev/null","cwd":"","timeout":30000},"error_message":"Command failed with exit code 1","failure_type":"error","duration":677.609,"tool_use_id":"a8246192-3e01-42d5-97cc-e5fd33b43772","is_interrupt":false,"cwd":""}
afterAgentThought {"generation_id":"5c74d5df-8c96-4889-9b16-ac27f803828e-1-bynb","text":"The first command finished. Now executing the second.","duration_ms":1}
preToolUse {"tool_name":"Shell","tool_input":{"command":"sh -c 'echo SOME-OUTPUT; exit 1'","cwd":"","timeout":30000},"tool_use_id":"eca9edb2-0c7b-4994-95de-b92adf815e86","cwd":""}
transcript {"role":"assistant","message":{"content":[{"type":"tool_use","name":"Shell","input":{"command":"sh -c 'echo SOME-OUTPUT; exit 1'","description":"echo SOME-OUTPUT then exit 1"}}]}}

afterShellExecution {"command":"sh -c 'echo SOME-OUTPUT; exit 1'","output":"SOME-OUTPUT\n","duration":88.307,"sandbox":false}
postToolUseFailure {"tool_name":"Shell","tool_input":{"command":"sh -c 'echo SOME-OUTPUT; exit 1'","cwd":"","timeout":30000},"error_message":"SOME-OUTPUT","failure_type":"error","duration":88.307,"tool_use_id":"eca9edb2-0c7b-4994-95de-b92adf815e86","is_interrupt":false,"cwd":""}
afterAgentThought {"generation_id":"5c74d5df-8c96-4889-9b16-ac27f803828e-2-6zss","text":"The second command finished. Now starting the third.","duration_ms":1}
preToolUse {"tool_name":"Shell","tool_input":{"command":"sh -c 'echo MORE-OUTPUT; echo ERR-OUTPUT >&2; exit 2'","cwd":"","timeout":30000},"tool_use_id":"ccd84bcf-213c-4042-873f-c0be2228864d","cwd":""}
transcript {"role":"assistant","message":{"content":[{"type":"tool_use","name":"Shell","input":{"command":"sh -c 'echo MORE-OUTPUT; echo ERR-OUTPUT >&2; exit 2'","description":"echo stdout/stderr then exit 2"}}]}}
afterShellExecution {"command":"sh -c 'echo MORE-OUTPUT; echo ERR-OUTPUT >&2; exit 2'","output":"MORE-OUTPUT\nERR-OUTPUT\n","duration":86.278,"sandbox":false}
postToolUseFailure {"tool_name":"Shell","tool_input":{"command":"sh -c 'echo MORE-OUTPUT; echo ERR-OUTPUT >&2; exit 2'","cwd":"","timeout":30000},"error_message":"MORE-OUTPUT\nERR-OUTPUT","failure_type":"error","duration":86.278,"tool_use_id":"ccd84bcf-213c-4042-873f-c0be2228864d","is_interrupt":false,"cwd":""}
preToolUse {"tool_name":"Shell","tool_input":{"command":"echo FINE","cwd":"","timeout":30000},"tool_use_id":"1fd4556c-c919-4b18-bf62-e4e319b72e05","cwd":""}
afterAgentThought {"generation_id":"5c74d5df-8c96-4889-9b16-ac27f803828e-3-7zd8","text":"Third command finished. Now executing the fourth.","duration_ms":1}
transcript {"role":"assistant","message":{"content":[{"type":"tool_use","name":"Shell","input":{"command":"echo FINE","description":"echo FINE"}}]}}
afterShellExecution {"command":"echo FINE","output":"FINE\n","duration":82.428,"sandbox":false}
postToolUse {"tool_name":"Shell","tool_input":{"command":"echo FINE","cwd":"","timeout":30000},"tool_output":"{\"output\":\"FINE\\n\",\"exitCode\":0}","duration":82.428,"tool_use_id":"1fd4556c-c919-4b18-bf62-e4e319b72e05","cwd":""}
afterAgentThought {"generation_id":"5c74d5df-8c96-4889-9b16-ac27f803828e-4-ajoe","text":"All four commands completed. Reply is DONE.","duration_ms":1}

transcript {"role":"assistant","message":{"content":[{"type":"text","text":"DONE"}]}}
transcript {"type":"turn_ended","status":"success"}
"""


class CursorCloud(BriefShell, CursorSandbox):
    shown = [("assistant", "Running the four commands as separate shell calls, in order."),
             ("tool_start", "command"), ("tool_end", "command"),
             ("thinking", "The first command finished. Now executing the second."),
             ("tool_start", "command"), ("tool_end", "command"),
             ("thinking", "The second command finished. Now starting the third."),
             ("tool_start", "command"), ("tool_end", "command"), ("tool_start", "command"),
             ("thinking", "Third command finished. Now executing the fourth."), ("tool_end", "command"),
             ("thinking", "All four commands completed. Reply is DONE."), ("assistant", "DONE")]
    prompt = {"role": "user", "message": {"content": [{"type": "text", "text": PROMPT}]}}

    def write_in_steps(self):
        session = f"{CURSOR_SESSION_ID}/{CURSOR_SESSION_ID}"
        shared = CURSOR_ENVELOPE | {
            "workspace_roots": [str(self.cwd)], "transcript_path": str(self.sessions / f"{session}.jsonl")}
        for events, step in zip((2, 5, 13, 14), CURSOR_SESSION.split("\n\n"), strict=True):
            for source, record in (line.split(" ", 1) for line in step.strip().splitlines()):
                if source == "transcript":
                    self.write(json.loads(record), session=session)
                elif self.hooks.exists():  # Cursor runs no hook before Step 1 installs it.
                    own = CURSOR_THOUGHT if source == "afterAgentThought" else {}
                    self.fire(source, **shared | {"hook_event_name": source} | own | json.loads(record))
            yield events

    def write_everywhere(self, text):
        self.write(self.prompt, wrote(f"Posting {text}"))
        for ident, name, args in (
            ("c1", "Shell", {"command": f"curl {text}"}),
            ("c2", "Edit", {"file_path": "/w/a.py", "old_string": ARGUMENT, "new_string": ARGUMENT}),
            ("c3", "Write", {"file_path": "/w/b.py", "content": ARGUMENT}),
            ("c4", "TodoWrite", {"todos": [{"id": "1", "content": f"Posting {text}", "status": "in_progress"}]}),
        ):
            call = {"tool_use_id": ident, "tool_name": name, "tool_input": args}
            self.fire("preToolUse", **call)
            self.fire("postToolUse", **call, tool_output=json.dumps({"exitCode": 0, "stdout": f"Posted {text}"}))
        self.fire("afterAgentResponse", text=f"Then {text}")
        return 10


@pytest.fixture
def cloud_job(tmp_path):
    with contextlib.ExitStack() as stack:
        s3 = stack.enter_context(PolicyS3())
        threading.Thread(target=s3.serve_forever, daemon=True).start()
        stack.callback(s3.shutdown)

        def launch(harness, action="plan"):
            run = LiveRun(tmp_path, s3, harness, action)
            stack.callback(run.worker.close)
            (tmp_path / "sandbox").mkdir()
            box = {"claude": ClaudeCloud, "cursor": CursorCloud}[harness](tmp_path / "sandbox", s3)
            stack.callback(box.shell, run.shell_block_after("Stop the telemetry collector"))
            return run, box, s3

        yield launch


@pytest.mark.parametrize("action", ["plan", "build", "fix"])
@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_cloud_dev_job_streams_live_end_to_end(cloud_job, harness, action):
    run, box, s3 = cloud_job(harness, action)
    order = [run.brief.index(text) for text in (
        "## Step 1: start the telemetry collector", TASK, "Stop the telemetry collector", "Upload each file")]
    assert order == sorted(order)
    assert re.search(r"^(## |\d+\. )", run.brief, re.M).start() == order[0]
    assert STORE_SECRET not in run.brief

    session = box.write_in_steps()
    before_start = next(session)
    box.shell(run.shell_block_after("## Step 1: "))
    for events in itertools.chain([before_start], itertools.islice(session, 2)):
        run.assert_live(events)
        assert run.shown() == box.shown[:events]
    live = s3.batches()
    assert (live[0].header.first_seq, len(live) >= 2) == (1, True)
    assert not any(item.header.final for item in live)

    events = next(session)
    box.shell(run.shell_block_after("Stop the telemetry collector"))
    batches = s3.batches()
    assert [item.header.final for item in batches] == [False] * (len(batches) - 1) + [True]
    assert s3.seqs() == list(range(1, events + 1))
    run.assert_live(events)
    assert run.shown() == box.shown

    if action == "plan":
        run.hand_off()
        assert [form["key"].rpartition("/")[2] for form, _ in s3.posts[-3:]] == [
            batches[-1].key.rpartition("/")[2], "handoff.md", "manifest.json"]
        run.assert_collected()
        row = run.row()
        assert (row["events"], row["exit_code"], row["finished_at"] is None) == (events, 0, False)


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_cloud_dev_job_end_to_end_safety(cloud_job, harness):
    run, box, s3 = cloud_job(harness)
    form = run.link("telemetry/a1/")
    other_job = run.prefix_for("0" * 32)
    signed = [ACCESS_KEY, *(value for link in run.storage.links for value in (
        link.url, *(link.fields[name] for name in ("policy", "x-amz-signature", "x-amz-credential"))))]
    box.shell(run.shell_block_after("## Step 1: "))
    events = box.write_everywhere(" ".join([PROVIDER_KEY, *signed]))
    run.assert_live(events)
    row = run.row()
    assert (row["tokens_unknown"], row["cost_usd"]) == (1, None)
    assert row["current_task"].startswith("Posting [redacted")

    if harness == "claude":
        counted = said("Counted", "msg_3")
        counted["message"]["usage"] = USAGE
        box.write(counted)
        events += 1
        run.assert_live(events)
        row = run.row()
        tokens = {name: row[name] for name in ("tokens_in", "tokens_cached", "tokens_out")}
        assert tokens == {"tokens_in": 23, "tokens_cached": 11, "tokens_out": 13}
        assert (row["tokens_unknown"], row["cost_usd"], row["cost_estimated"]) == (
            0, pricing.estimate_cost_usd("claude", **tokens), 1)

    def forge(prefix, seq, **header):
        key = cloud.batch_key(prefix, seq, seq)
        rows = [dict(v=1, job_id=run.job.id, attempt=1, harness=harness, source="transcript", batch=1, first_seq=seq,
                     last_seq=seq, final=False) | header, {"seq": seq, "event": said("forged")}]
        s3.objects[key] = "".join(json.dumps(line) + "\n" for line in rows).encode()
        return key

    assert not collect.post_multipart(form.url, form.fields, cloud.batch_key(other_job, 1, 1), b"{}", 5)
    assert not collect.post_multipart(
        form.url, form.fields, cloud.batch_key(run.prefix, 101, 101), b"x" * (cloud.BATCH_MAX_BYTES + 1), 5)
    huge = cloud.batch_key(run.prefix, 101, 101)
    s3.objects[huge] = b"x" * (cloud.BATCH_MAX_BYTES + 1)
    refused = {huge: "batch_too_large", forge(run.prefix, 102, job_id="0" * 32): "job_id_mismatch",
               forge(run.prefix, 103, attempt=2): "attempt_mismatch"}
    unread = [forge(run.prefix.replace("/a1/", "/a2/"), events + 1, attempt=2),
              forge(other_job, events + 1, job_id="0" * 32)]
    lines = [f"cloud telemetry for {run.job.id}: {key} refused: {reason}" for key, reason in refused.items()]
    assert dev._wait_until(lambda: set(lines) <= set(run.logs), 5), run.logs
    run.assert_still_running()
    run.assert_live(events)

    box.shell(run.shell_block_after("Stop the telemetry collector"))
    run.hand_off()
    run.assert_collected()
    row = run.row()
    assert (row["events"], row["exit_code"]) == (events, 0)
    assert [run.logs.count(line) for line in lines] == [1] * 3
    assert [s3.gets.count(key) for key in (*refused, *unread)] == [1, 1, 1, 0, 0]
    assert list(s3.objects) == [unread[1]]

    (raw,) = run.queue.path.parent.glob("telemetry-*/*/events.jsonl*")
    (stream,) = run.queue.path.parent.glob("telemetry-*/*/stream.jsonl*")
    assert (raw.stat().st_mode & 0o777, raw.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    assert "Posted [redacted" in stream.read_text()
    uploaded = b"".join(body for sent_form, body in s3.posts if sent_form["key"].startswith(run.prefix)).decode()
    unpublished = [PROVIDER_KEY, STORE_SECRET, PROMPT, ARGUMENT]
    for place, text in {"row": json.dumps(row), "stream": stream.read_text(), "raw": raw.read_text(),
                        "logs": "\n".join(run.logs)}.items():
        assert [value for value in (*unpublished, *signed, "forged") if value in text] == [], place
    assert [value for value in (*unpublished, form.url, *form.fields.values()) if value in uploaded] == []


CLAUDE_SESSION_STDOUT = r"""
{"type":"system","subtype":"init","cwd":"/work/demo","session_id":"session","model":"claude-opus-5-6","tools":[],"mcp_servers":[],"slash_commands":[],"agents":[],"skills":[],"plugins":[]}
{"type":"system","subtype":"thinking_tokens","estimated_tokens":50,"estimated_tokens_delta":50}
{"type":"system","subtype":"thinking_tokens","estimated_tokens":206,"estimated_tokens_delta":156}
{"type":"assistant","parent_tool_use_id":null,"thinking_duration_ms":717,"timestamp":"2026-12-28T07:39:49.818Z","message":{"id":"msg_01","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":13311,"cache_read_input_tokens":11900,"output_tokens":3},"content":[{"type":"thinking","thinking":"","signature":"sig"}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:50.362Z","message":{"id":"msg_01","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":13311,"cache_read_input_tokens":11900,"output_tokens":3},"content":[{"type":"text","text":"`add` probably uses the wrong operator (e.g. `-`), which would still pass a zero case. I'll load TodoWrite first."}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:50.694Z","message":{"id":"msg_01","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":13311,"cache_read_input_tokens":11900,"output_tokens":3},"content":[{"type":"tool_use","id":"toolu_01","name":"ToolSearch","input":{"query":"select:TodoWrite"}}]}}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:50.698Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_01","content":[{"type":"tool_reference","tool_name":"TodoWrite"}]}]}}
{"type":"rate_limit_event","written_at":"2026-12-28T07:39:50.702Z"}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:52.069Z","message":{"id":"msg_02","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":8285,"cache_read_input_tokens":25211,"output_tokens":24},"content":[{"type":"tool_use","id":"toolu_02","name":"TodoWrite","input":{"todos":[{"content":"Run the tests","status":"in_progress","activeForm":"Running the tests"},{"content":"Fix add","status":"pending","activeForm":"Fixing add"},{"content":"Check the fix","status":"pending","activeForm":"Checking the fix"}]}}]}}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:52.072Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_02","content":"Todos have been modified successfully. Ensure that you continue to use the todo list to track your progress. Please proceed with the current tasks if applicable"}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:53.034Z","message":{"id":"msg_03","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":203,"cache_read_input_tokens":33496,"output_tokens":16},"content":[{"type":"tool_use","id":"toolu_03","name":"Bash","input":{"command":"python3 -m pytest -q -p no:cacheprovider","description":"Run the test suite"}}]}}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:53.214Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_03","content":"Exit code 1\nF.                                                                       [100%]\n=================================== FAILURES ===================================\n___________________________________ test_add ___________________________________\n\n    def test_add():\n>       assert add(2, 3) == 5\nE       assert -1 == 5\nE        +  where -1 = add(2, 3)\n\ntest_calc.py:5: AssertionError\n=========================== short test summary info ============================\nFAILED test_calc.py::test_add - assert -1 == 5\n1 failed, 1 passed in 0.01s","is_error":true}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:54.053Z","message":{"id":"msg_04","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":270,"cache_read_input_tokens":33699,"output_tokens":41},"content":[{"type":"text","text":"`add(2, 3)` returns -1, so it is subtracting."}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:55.300Z","message":{"id":"msg_04","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":270,"cache_read_input_tokens":33699,"output_tokens":41},"content":[{"type":"tool_use","id":"toolu_04","name":"Agent","input":{"description":"Count lines","prompt":"<prompt>","run_in_background":true}}]}}
{"type":"system","subtype":"background_tasks_changed","tasks":[{"task_id":"a0000000000000001","run_id":"0my6yvrc8-084c94df","task_type":"local_agent","subagent_type":"general-purpose","description":"Count lines","start_time":1798443595304,"accepts_messages":true,"wakes_on_message":true}],"written_at":"2026-12-28T07:39:55.305Z"}
{"type":"system","subtype":"task_started","task_id":"a0000000000000001","tool_use_id":"toolu_04","description":"Count lines","subagent_type":"general-purpose","is_backgrounded":true,"spawn_depth":1,"task_type":"local_agent","accepts_messages":true,"wakes_on_message":true,"written_at":"2026-12-28T07:39:55.305Z","prompt":"<prompt>"}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:55.307Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_04","content":[{"type":"text","text":"Async agent launched successfully.\nagentId: a0000000000000001"}]}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:56.517Z","message":{"id":"msg_05","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":746,"cache_read_input_tokens":33969,"output_tokens":16},"content":[{"type":"tool_use","id":"toolu_05","name":"Read","input":{"file_path":"/work/demo/calc.py"}}]}}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:56.529Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_05","content":"1\tdef add(a, b):\n2\t    return a - b\n3\t"}]}}
{"type":"assistant","parent_tool_use_id":"toolu_04","timestamp":"2026-12-28T07:39:57.283Z","message":{"id":"msg_06","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":14013,"cache_read_input_tokens":6930,"output_tokens":16},"content":[{"type":"tool_use","id":"toolu_06","name":"Bash","input":{"command":"wc -l calc.py test_calc.py","description":"Count lines in the two files"}}]}}
{"type":"system","subtype":"task_progress","task_id":"a0000000000000001","tool_use_id":"toolu_04","description":"Running Count lines in the two files","subagent_type":"general-purpose","usage":{"total_tokens":20950,"tool_uses":1,"duration_ms":1981},"last_tool_name":"Bash","written_at":"2026-12-28T07:39:57.284Z"}
{"type":"user","parent_tool_use_id":"toolu_04","timestamp":"2026-12-28T07:39:57.296Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_06","content":"  2 calc.py\n  9 test_calc.py\n 11 total","is_error":false}]}}
{"type":"assistant","parent_tool_use_id":"toolu_04","timestamp":"2026-12-28T07:39:58.203Z","message":{"id":"msg_07","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":4297,"cache_read_input_tokens":20943,"output_tokens":43},"content":[{"type":"text","text":"`calc.py` has 2 lines and `test_calc.py` has 9, for a total of 11 lines; no files were modified."}]}}
{"type":"system","subtype":"task_updated","task_id":"a0000000000000001","patch":{"status":"completed","end_time":1798443598223},"written_at":"2026-12-28T07:39:58.223Z"}
{"type":"system","subtype":"task_notification","task_id":"a0000000000000001","tool_use_id":"toolu_04","status":"completed","output_file":"/work/tasks/a0000000000000001.output","summary":"`calc.py` has 2 lines and `test_calc.py` has 9, for a total of 11 lines; no files were modified.","summary_is_report":true,"usage":{"total_tokens":25285,"tool_uses":1,"duration_ms":2921},"written_at":"2026-12-28T07:39:58.223Z"}
{"type":"system","subtype":"background_tasks_changed","tasks":[],"written_at":"2026-12-28T07:39:58.224Z"}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:58.285Z","message":{"id":"msg_08","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":158,"cache_read_input_tokens":34715,"output_tokens":16},"content":[{"type":"tool_use","id":"toolu_07","name":"Edit","input":{"replace_all":false,"file_path":"/work/demo/calc.py","old_string":"    return a - b","new_string":"    return a + b"}}]}}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:58.303Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_07","content":"The file /work/demo/calc.py has been updated successfully."}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:39:59.164Z","message":{"id":"msg_09","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":937,"cache_read_input_tokens":34873,"output_tokens":63},"content":[{"type":"text","text":"Line count: 11 total (2 in `calc.py`, 9 in `test_calc.py`). Next, the agent test check."}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:40:00.410Z","message":{"id":"msg_09","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":937,"cache_read_input_tokens":34873,"output_tokens":63},"content":[{"type":"tool_use","id":"toolu_08","name":"Agent","input":{"description":"Check tests","prompt":"<prompt>","run_in_background":false}}]}}
{"type":"system","subtype":"task_started","task_id":"a0000000000000002","tool_use_id":"toolu_08","description":"Check tests","subagent_type":"general-purpose","is_backgrounded":false,"spawn_depth":1,"task_type":"local_agent","accepts_messages":true,"wakes_on_message":true,"written_at":"2026-12-28T07:40:00.415Z","prompt":"<prompt>"}
{"type":"user","parent_tool_use_id":"toolu_08","timestamp":"2026-12-28T07:40:00.413Z","message":{"role":"user","content":[{"type":"text","text":"<prompt>"}]}}
{"type":"system","subtype":"task_progress","task_id":"a0000000000000002","tool_use_id":"toolu_08","description":"Running Run the test suite without writing cache files","subagent_type":"general-purpose","usage":{"total_tokens":22647,"tool_uses":1,"duration_ms":2023},"last_tool_name":"Bash","written_at":"2026-12-28T07:40:02.435Z"}
{"type":"assistant","parent_tool_use_id":"toolu_08","timestamp":"2026-12-28T07:40:02.434Z","message":{"id":"msg_10","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":14089,"cache_read_input_tokens":8517,"output_tokens":16},"content":[{"type":"tool_use","id":"toolu_09","name":"Bash","input":{"command":"PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q -p no:cacheprovider","description":"Run the test suite without writing cache files"}}]}}
{"type":"user","parent_tool_use_id":"toolu_08","timestamp":"2026-12-28T07:40:02.603Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_09","content":"..                                                                       [100%]\n2 passed in 0.00s","is_error":false}]}}
{"type":"system","subtype":"task_updated","task_id":"a0000000000000002","patch":{"status":"completed","end_time":1798443604231},"written_at":"2026-12-28T07:40:04.231Z"}
{"type":"system","subtype":"task_notification","task_id":"a0000000000000002","tool_use_id":"toolu_08","status":"completed","output_file":"/work/tasks/a0000000000000002.output","summary":"`python3 -m pytest -q -p no:cacheprovider` passed: 2 passed in 0.00s, with no failures (I also set `PYTHONDONTWRITEBYTECODE=1` so the run wrote no `.pyc` files).","usage":{"total_tokens":27019,"tool_uses":1,"duration_ms":3819},"written_at":"2026-12-28T07:40:04.232Z"}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:40:04.233Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_08","content":[{"type":"text","text":"  `python3 -m pytest -q -p no:cacheprovider` passed: 2 passed in 0.00s, with no failures (I also set `PYTHONDONTWRITEBYTECODE=1` so the run wrote no `.pyc` files).\nagentId: a0000000000000002\n<usage>subagent_tokens: 27019\ntool_uses: 1\nduration_ms: 3820</usage>"}]}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:40:05.476Z","message":{"id":"msg_11","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":589,"cache_read_input_tokens":35810,"output_tokens":16},"content":[{"type":"tool_use","id":"toolu_10","name":"Bash","input":{"command":"python3 -m pytest -q -p no:cacheprovider","description":"Run the test suite again"}}]}}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:40:05.633Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_10","content":"..                                                                       [100%]\n2 passed in 0.00s","is_error":false}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:40:07.283Z","message":{"id":"msg_12","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":119,"cache_read_input_tokens":36399,"output_tokens":24},"content":[{"type":"tool_use","id":"toolu_11","name":"TodoWrite","input":{"todos":[{"content":"Run the tests","status":"completed","activeForm":"Running the tests"},{"content":"Fix add","status":"completed","activeForm":"Fixing add"},{"content":"Check the fix","status":"completed","activeForm":"Checking the fix"}]}}]}}
{"type":"user","parent_tool_use_id":null,"timestamp":"2026-12-28T07:40:07.285Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_11","content":"Todos have been modified successfully. Ensure that you continue to use the todo list to track your progress. Please proceed with the current tasks if applicable"}]}}
{"type":"assistant","parent_tool_use_id":null,"timestamp":"2026-12-28T07:40:08.251Z","message":{"id":"msg_13","model":"claude-opus-5-6","role":"assistant","usage":{"input_tokens":2,"cache_creation_input_tokens":201,"cache_read_input_tokens":36518,"output_tokens":37},"content":[{"type":"text","text":"`add` in `calc.py` was subtracting instead of adding; I fixed it, and both tests now pass."}]}}
{"type":"result","subtype":"success","is_error":false,"num_turns":10,"result":"`add` in `calc.py` was subtracting instead of adding; I fixed it, and both tests now pass.","stop_reason":"end_turn","total_cost_usd":0.4975712,"usage":{"input_tokens":20,"cache_creation_input_tokens":24819,"cache_read_input_tokens":316590,"output_tokens":1506},"modelUsage":{"claude-opus-5-6":{"inputTokens":28,"outputTokens":2008,"cacheReadInputTokens":375586,"cacheCreationInputTokens":61545,"costUSD":0.4975712}}}
"""
CLAUDE_SESSION_TRANSCRIPT = r"""
{"type":"user","isSidechain":false,"turnPosition":{"promptIndex":0,"turnIndex":1},"timestamp":"2026-12-28T07:39:48.495Z","message":{"role":"user","content":"<prompt>"}}
{"type":"assistant","isSidechain":false,"thinkingDurationMs":717,"timestamp":"2026-12-28T07:39:49.818Z","message":{"id":"msg_01","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":13311,"cache_read_input_tokens":11900,"output_tokens":163},"content":[{"type":"thinking","thinking":"","signature":"sig"}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:50.362Z","message":{"id":"msg_01","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":13311,"cache_read_input_tokens":11900,"output_tokens":163},"content":[{"type":"text","text":"`add` probably uses the wrong operator (e.g. `-`), which would still pass a zero case. I'll load TodoWrite first."}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:50.694Z","message":{"id":"msg_01","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":13311,"cache_read_input_tokens":11900,"output_tokens":163},"content":[{"type":"tool_use","id":"toolu_01","name":"ToolSearch","input":{"query":"select:TodoWrite"}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:39:50.698Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_01","content":[{"type":"tool_reference","tool_name":"TodoWrite"}]}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:52.069Z","message":{"id":"msg_02","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":8285,"cache_read_input_tokens":25211,"output_tokens":144},"content":[{"type":"tool_use","id":"toolu_02","name":"TodoWrite","input":{"todos":[{"content":"Run the tests","status":"in_progress","activeForm":"Running the tests"},{"content":"Fix add","status":"pending","activeForm":"Fixing add"},{"content":"Check the fix","status":"pending","activeForm":"Checking the fix"}]}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:39:52.072Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_02","content":"Todos have been modified successfully. Ensure that you continue to use the todo list to track your progress. Please proceed with the current tasks if applicable"}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:53.034Z","message":{"id":"msg_03","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":203,"cache_read_input_tokens":33496,"output_tokens":92},"content":[{"type":"tool_use","id":"toolu_03","name":"Bash","input":{"command":"python3 -m pytest -q -p no:cacheprovider","description":"Run the test suite"}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:39:53.214Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_03","content":"Exit code 1\nF.                                                                       [100%]\n=================================== FAILURES ===================================\n___________________________________ test_add ___________________________________\n\n    def test_add():\n>       assert add(2, 3) == 5\nE       assert -1 == 5\nE        +  where -1 = add(2, 3)\n\ntest_calc.py:5: AssertionError\n=========================== short test summary info ============================\nFAILED test_calc.py::test_add - assert -1 == 5\n1 failed, 1 passed in 0.01s","is_error":true}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:54.053Z","message":{"id":"msg_04","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":270,"cache_read_input_tokens":33699,"output_tokens":241},"content":[{"type":"text","text":"`add(2, 3)` returns -1, so it is subtracting."}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:55.300Z","message":{"id":"msg_04","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":270,"cache_read_input_tokens":33699,"output_tokens":241},"content":[{"type":"tool_use","id":"toolu_04","name":"Agent","input":{"description":"Count lines","prompt":"<prompt>","run_in_background":true}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:39:55.307Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_04","content":[{"type":"text","text":"Async agent launched successfully.\nagentId: a0000000000000001"}]}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:56.517Z","message":{"id":"msg_05","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":746,"cache_read_input_tokens":33969,"output_tokens":133},"content":[{"type":"tool_use","id":"toolu_05","name":"Read","input":{"file_path":"/work/demo/calc.py"}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:39:56.529Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_05","content":"1\tdef add(a, b):\n2\t    return a - b\n3\t"}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:58.285Z","message":{"id":"msg_08","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":158,"cache_read_input_tokens":34715,"output_tokens":188},"content":[{"type":"tool_use","id":"toolu_07","name":"Edit","input":{"replace_all":false,"file_path":"/work/demo/calc.py","old_string":"    return a - b","new_string":"    return a + b"}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:39:58.303Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_07","content":"The file /work/demo/calc.py has been updated successfully."}]}}
{"type":"attachment","timestamp":"2026-12-28T07:39:58.224Z","attachment":{"type":"queued_command","prompt":"<task-notification>\n<task-id>a0000000000000001</task-id>\n<tool-use-id>toolu_04</tool-use-id>\n<output-file>/work/tasks/a0000000000000001.output</output-file>\n<status>completed</status>\n<summary>Agent \"Count lines\" finished</summary>\n<result>`calc.py` has 2 lines and `test_calc.py` has 9, for a total of 11 lines; no files were modified.</result>\n<usage><subagent_tokens>25285</subagent_tokens><tool_uses>1</tool_uses><duration_ms>2921</duration_ms></usage>\n</task-notification>"}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:39:59.164Z","message":{"id":"msg_09","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":937,"cache_read_input_tokens":34873,"output_tokens":265},"content":[{"type":"text","text":"Line count: 11 total (2 in `calc.py`, 9 in `test_calc.py`). Next, the agent test check."}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:40:00.410Z","message":{"id":"msg_09","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":937,"cache_read_input_tokens":34873,"output_tokens":265},"content":[{"type":"tool_use","id":"toolu_08","name":"Agent","input":{"description":"Check tests","prompt":"<prompt>","run_in_background":false}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:40:04.233Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_08","content":[{"type":"text","text":"  `python3 -m pytest -q -p no:cacheprovider` passed: 2 passed in 0.00s, with no failures (I also set `PYTHONDONTWRITEBYTECODE=1` so the run wrote no `.pyc` files).\nagentId: a0000000000000002\n<usage>subagent_tokens: 27019\ntool_uses: 1\nduration_ms: 3820</usage>"}]}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:40:05.476Z","message":{"id":"msg_11","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":589,"cache_read_input_tokens":35810,"output_tokens":93},"content":[{"type":"tool_use","id":"toolu_10","name":"Bash","input":{"command":"python3 -m pytest -q -p no:cacheprovider","description":"Run the test suite again"}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:40:05.633Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_10","content":"..                                                                       [100%]\n2 passed in 0.00s","is_error":false}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:40:07.283Z","message":{"id":"msg_12","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":119,"cache_read_input_tokens":36399,"output_tokens":150},"content":[{"type":"tool_use","id":"toolu_11","name":"TodoWrite","input":{"todos":[{"content":"Run the tests","status":"completed","activeForm":"Running the tests"},{"content":"Fix add","status":"completed","activeForm":"Fixing add"},{"content":"Check the fix","status":"completed","activeForm":"Checking the fix"}]}}]}}
{"type":"user","isSidechain":false,"timestamp":"2026-12-28T07:40:07.285Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_11","content":"Todos have been modified successfully. Ensure that you continue to use the todo list to track your progress. Please proceed with the current tasks if applicable"}]}}
{"type":"assistant","isSidechain":false,"timestamp":"2026-12-28T07:40:08.251Z","message":{"id":"msg_13","model":"claude-opus-5-6","role":"assistant","stop_reason":"end_turn","usage":{"input_tokens":2,"cache_creation_input_tokens":201,"cache_read_input_tokens":36518,"output_tokens":37},"content":[{"type":"text","text":"`add` in `calc.py` was subtracting instead of adding; I fixed it, and both tests now pass."}]}}
"""
CLAUDE_SESSION_SUBAGENTS = {
    "a0000000000000001": ("toolu_04", r"""
{"type":"user","isSidechain":true,"timestamp":"2026-12-28T07:39:55.303Z","message":{"role":"user","content":"<prompt>"}}
{"type":"assistant","isSidechain":true,"timestamp":"2026-12-28T07:39:57.283Z","message":{"id":"msg_06","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":14013,"cache_read_input_tokens":6930,"output_tokens":172},"content":[{"type":"tool_use","id":"toolu_06","name":"Bash","input":{"command":"wc -l calc.py test_calc.py","description":"Count lines in the two files"}}]}}
{"type":"user","isSidechain":true,"timestamp":"2026-12-28T07:39:57.296Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_06","content":"  2 calc.py\n  9 test_calc.py\n 11 total","is_error":false}]}}
{"type":"assistant","isSidechain":true,"timestamp":"2026-12-28T07:39:58.203Z","message":{"id":"msg_07","model":"claude-opus-5-6","role":"assistant","stop_reason":"end_turn","usage":{"input_tokens":2,"cache_creation_input_tokens":4297,"cache_read_input_tokens":20943,"output_tokens":43},"content":[{"type":"text","text":"`calc.py` has 2 lines and `test_calc.py` has 9, for a total of 11 lines; no files were modified."}]}}
"""),
    "a0000000000000002": ("toolu_08", r"""
{"type":"user","isSidechain":true,"timestamp":"2026-12-28T07:40:00.413Z","message":{"role":"user","content":"<prompt>"}}
{"type":"assistant","isSidechain":true,"timestamp":"2026-12-28T07:40:02.434Z","message":{"id":"msg_10","model":"claude-opus-5-6","role":"assistant","stop_reason":"tool_use","usage":{"input_tokens":2,"cache_creation_input_tokens":14089,"cache_read_input_tokens":8517,"output_tokens":203},"content":[{"type":"tool_use","id":"toolu_09","name":"Bash","input":{"command":"PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q -p no:cacheprovider","description":"Run the test suite without writing cache files"}}]}}
{"type":"user","isSidechain":true,"timestamp":"2026-12-28T07:40:02.603Z","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_09","content":"..                                                                       [100%]\n2 passed in 0.00s","is_error":false}]}}
{"type":"assistant","isSidechain":true,"timestamp":"2026-12-28T07:40:04.222Z","message":{"id":"msg_14","model":"claude-opus-5-6","role":"assistant","stop_reason":"end_turn","usage":{"input_tokens":2,"cache_creation_input_tokens":4327,"cache_read_input_tokens":22606,"output_tokens":84},"content":[{"type":"text","text":"`python3 -m pytest -q -p no:cacheprovider` passed: 2 passed in 0.00s, with no failures (I also set `PYTHONDONTWRITEBYTECODE=1` so the run wrote no `.pyc` files)."}]}}
"""),
}

# What the CLI prints and never records, by type and subtype.
CLAUDE_STDOUT_ONLY = {("result", "success"), ("rate_limit_event", None), *(("system", subtype) for subtype in (
    "init", "thinking_tokens", "background_tasks_changed", "task_started", "task_progress", "task_updated"))}
CLAUDE_RUN_COLUMNS = {"account", "replay_dir", "started_at", "updated_at", "last_event_at", "finished_at",
                      "elapsed_seconds"}
CLAUDE_STDOUT_COLUMNS = {"cost_usd", "cost_estimated", "events", "exit_reason"}


def json_lines(text):
    return [json.loads(line) for line in text.strip().splitlines()]


def undated(value):
    if isinstance(value, dict):
        return {name: undated(item) for name, item in value.items()
                if name not in ("seq", "ts", "at", "started_at", "finished_at", "quiet_seconds")}
    return [undated(item) for item in value] if isinstance(value, list) else value


def as_recorded(files):
    """Every file's records merged in the order written: each file keeps its own, whatever a late record's timestamp."""
    lines = [(latest, agent, record) for agent, records in files.items() for latest, record in zip(
        itertools.accumulate((record["timestamp"] for record in records), max), records)]
    return sorted(lines, key=lambda line: line[0])


def _feed_claude_recording(box, recorded):
    collector = box.collector()
    for _, second in itertools.groupby(as_recorded(recorded), key=lambda line: line[0].partition(".")[0]):
        for _, agent, record in second:
            box.child(agent, CLAUDE_SESSION_SUBAGENTS[agent][0], record) if agent else box.write(record)
        assert collector.pump()
    return collector


def test_claude_same_session_parity(tmp_path, host, sandbox, s3):
    """One scrubbed session of Claude Code 2.1.354, as it printed it and as it recorded it.

    CLAUDE_CODE_ENABLE_TASKS=false claude -p PROMPT --output-format stream-json --verbose \
        --allowedTools "Bash Edit Read TodoWrite ToolSearch Agent"

    With tasks on, this version has no TodoWrite. The fixture keeps the records and fields that a reader uses."""
    printed = json_lines(CLAUDE_SESSION_STDOUT)
    recorded = {"": json_lines(CLAUDE_SESSION_TRANSCRIPT)} | {
        agent: json_lines(transcript) for agent, (_launch, transcript) in CLAUDE_SESSION_SUBAGENTS.items()}

    here = tmp_path / "local"
    here.mkdir()
    session = telemetry.start_session(
        connect=lambda: sqlite3.connect(here / "orch.db"), database=here / "orch.db", job_id="job", bot="claude-bot",
        repo="acme/demo", command=["claude", "-p", "--output-format", "stream-json", "--verbose"],
        log=lambda line: None, environ={"ORCH_JOB_STATE_DIR": str(here)})
    session.consume(io.BytesIO(CLAUDE_SESSION_STDOUT.lstrip().encode()))
    session.finish(0)
    with contextlib.closing(sqlite3.connect(here / "orch.db")) as connection:
        connection.row_factory = sqlite3.Row
        local = dict(connection.execute("SELECT * FROM job_telemetry").fetchone())

    _feed_claude_recording(sandbox, recorded).finish(time.monotonic() + 10)
    assert s3.batches()[-1].header.final
    storage = MemoryStorage()
    storage.objects = {form["key"]: raw for form, raw in s3.posts}
    assert host.started(storage).finish(0)
    remote = host.row()

    def compared(row):
        return {name: undated(json.loads(value) if str(value)[:1] in ("[", "{") else value)
                for name, value in row.items() if name not in CLAUDE_RUN_COLUMNS | CLAUDE_STDOUT_COLUMNS}

    assert compared(remote) == compared(local)
    stream = json_lines((here / "stream.jsonl").read_text())
    assert undated(host.records()) == undated(stream)
    assert min(local["elapsed_seconds"], remote["elapsed_seconds"]) >= 0

    result = printed[-1]
    assert local["turns"] == remote["turns"] == result["num_turns"] == 10
    assert (local["cost_usd"], local["cost_estimated"]) == (result["total_cost_usd"], 0)
    assert (remote["cost_usd"], remote["cost_estimated"]) == (pricing.estimate_cost_usd(
        "claude", **{name: remote[name] for name in ("tokens_in", "tokens_cached", "tokens_out")}), 1)

    messages = {record["message"]["id"] for records in recorded.values() for record in records
                if record["type"] == "assistant"}
    unprinted = messages - {event["message"]["id"] for event in printed if event["type"] == "assistant"}
    assert unprinted == {recorded["a0000000000000002"][-1]["message"]["id"]}  # the foreground subagent's last reply
    unrecorded = [event for event in printed if (event["type"], event.get("subtype")) in CLAUDE_STDOUT_ONLY]
    assert local["events"] - remote["events"] == len(unrecorded) - len(unprinted) == 12

    assert [item["duration_ms"] for item in stream if item["kind"] == "thinking"] == [717]
    assert [item["detail"] for item in stream if item["kind"] == "tool_end" and item["title"] == "command"] == [
        "1 passed, 1 failed", "wc", "2 passed", "2 passed"]
    assert (local["files_touched"], len(json.loads(local["plan"]))) == (1, 3)
    assert [agent["status"] for agent in json.loads(local["subagents"])] == ["finished", "finished"]


PARITY_COLUMNS = (
    "events", "turns", "tool_calls", "files_touched", "commands", "test_runs", "tests_passed", "tests_failed",
    "tokens_in", "tokens_cached", "tokens_out", "tokens_unknown", "cost_usd", "cost_estimated",
    "steps", "plan", "current_task", "last_finished", "subagents", "live_activity", "attention",
    "has_browser", "elapsed_seconds",
)
PARITY_JSON_COLUMNS = frozenset({"tool_calls", "steps", "plan", "subagents", "attention"})
PARITY_STRIP_KEYS = frozenset({
    "id", "call_id", "tool_use_id", "task_id", "session_id", "agent_id", "ts", "at", "started",
})
PARITY_ELAPSED_SECONDS = 15.0


def _strip_parity_keys(value):
    if isinstance(value, dict):
        return {k: _strip_parity_keys(v) for k, v in value.items()
                if k not in PARITY_STRIP_KEYS and not k.endswith("_at")}
    return [_strip_parity_keys(item) for item in value] if isinstance(value, list) else value


def parity_view(row, records):
    columns = {
        name: _strip_parity_keys(json.loads(row[name]) if name in PARITY_JSON_COLUMNS and isinstance(row[name], str)
                                 else row[name])
        for name in PARITY_COLUMNS
    }
    stream = [_strip_parity_keys({k: v for k, v in rec.items() if k != "seq"}) | {"seq": seq}
              for seq, rec in enumerate(records, 1)]
    return columns, stream


class _FakeClock:
    def __init__(self):
        self.reset()

    def reset(self):
        self.wall, self.mono = 1_700_000_000.0, 100.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


def _install_session_clock(monkeypatch):
    clock, base = _FakeClock(), telemetry.Session

    class _ClockedSession(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs | {"clock": clock.time, "monotonic": clock.monotonic})

    monkeypatch.setattr(telemetry, "Session", _ClockedSession)
    return clock


def _new_host(stack, db_dir, bot):
    db_dir.mkdir(parents=True, exist_ok=True)
    replay_base = Path(tempfile.mkdtemp(prefix="replay-", dir="/tmp")).resolve()
    replay_base.chmod(0o755)
    stack.callback(shutil.rmtree, replay_base)
    return Host(db_dir, replay_base, bot=bot)


def _run_local_parity(stack, tmp_path, clock, harness, payload_bytes):
    bot = f"{harness}-bot"
    local_host = _new_host(stack, tmp_path / "local", bot)
    clock.reset()
    session = telemetry.start_session(
        connect=lambda: sqlite3.connect(local_host.db), database=local_host.db, job_id="job", bot=bot,
        repo="acme/demo", command=cloud._HARNESS_COMMANDS[harness], log=local_host.log.append,
        environ={"ORCH_REPLAY_ROOT": str(local_host.root), "ORCH_JOB_STATE_DIR": "/nonexistent"}, stdout=io.BytesIO(),
    )
    assert session is not None
    session.consume(io.BytesIO(payload_bytes))
    clock.advance(PARITY_ELAPSED_SECONDS)
    session.finish(0, "finished")
    return local_host.row(), local_host.records()


def _run_cloud_parity(stack, tmp_path, clock, s3, harness, populate):
    bot = f"{harness}-bot"
    cloud_host = _new_host(stack, tmp_path / "cloud", bot)
    box_dir = tmp_path / "sandbox"
    box_dir.mkdir()
    box = CursorSandbox(box_dir, s3) if harness == "cursor" else Sandbox(box_dir, s3)
    populate(box)
    storage = MemoryStorage()
    storage.objects = {form["key"]: raw for form, raw in s3.posts}
    clock.reset()
    follower = cloud_host.started(storage, bot=bot, harness=harness)
    follower.poll_once()
    clock.advance(PARITY_ELAPSED_SECONDS)
    assert follower.finish(0, "finished")
    return cloud_host.row(), cloud_host.records()


def _cursor_parity_fixtures():
    read_path, missing_path, unhooked_readonly_path = (
        "/work/demo/calc.py", "/work/demo/missing.py", "/work/demo/readonly.py")
    todo_start = [{"id": "t1", "content": "Read calc.py", "status": "in_progress"},
                  {"id": "t2", "content": "Fix and test calc.py", "status": "pending"}]
    todo_merge = [{"id": "t1", "content": "Read calc.py", "status": "completed"},
                  {"id": "t2", "content": "Fix and test calc.py", "status": "in_progress"}]
    pytest_out, task_args = "1 failed, 3 passed in 0.1s", {"subagent_type": "explore", "description": "Inspect helper"}
    local_events = [
        {"type": "system", "subtype": "init", "session_id": "cursor-local", "model": "composer-1"},
        {"type": "thinking", "subtype": "completed", "text": "Inspecting calc.py and running tests."},
        replied("local-msg-1", "I will check calc.py and run tests."),
        tool_call("started", "lc-todo-1", "updateTodosToolCall", {"merge": False, "todos": todo_start}),
        tool_call("completed", "lc-todo-1", "updateTodosToolCall", {"merge": False, "todos": todo_start},
                  success={"content": "todos updated"}),
        tool_call("started", "lc-read", "readToolCall", {"path": read_path}),
        tool_call("completed", "lc-read", "readToolCall", {"path": read_path},
                  success={"content": "def add(a, b):\n    return a - b\n"}),
        tool_call("started", "lc-todo-2", "updateTodosToolCall", {"merge": True, "todos": todo_merge}),
        tool_call("completed", "lc-todo-2", "updateTodosToolCall", {"merge": True, "todos": todo_merge},
                  success={"content": "todos updated"}),
        tool_call("started", "lc-edit", "writeToolCall", {"path": read_path}),
        tool_call("completed", "lc-edit", "writeToolCall", {"path": read_path}, success={"content": "updated"}),
        tool_call("started", "lc-shell", "shellToolCall", {"command": "pytest -q"}),
        tool_call("completed", "lc-shell", "shellToolCall", {"command": "pytest -q"},
                  success={"stdout": pytest_out, "exitCode": 1}),
        tool_call("started", "lc-fail", "readToolCall", {"path": missing_path}),
        tool_call("completed", "lc-fail", "readToolCall", {"path": missing_path},
                  error={"message": "ENOENT: missing.py"}),
        {"type": "assistant", "message": {"role": "assistant", "id": "local-msg-1", "content": [
            tool_use("lc-task", "Task", run_in_background=False, **task_args)]}},
        {"type": "user", "message": {"role": "user", "content": [
            tool_result("lc-task", "Helper checked", is_error=False)]}},
        replied("local-msg-2", "Updated calc.py; one test still fails."),
        tool_call("started", "lc-ro", "readToolCall", {"path": unhooked_readonly_path}),
        tool_call("completed", "lc-ro", "readToolCall", {"path": unhooked_readonly_path},
                  success={"content": "readonly snapshot"}),
        {"type": "result", "subtype": "success", "is_error": False, "usage": {
            "inputTokens": 1200, "cacheReadTokens": 400, "cacheWriteTokens": 100, "outputTokens": 250}},
    ]
    hooks = [
        ("afterAgentThought", {"text": "Inspecting calc.py and running tests."}),
        ("afterAgentResponse", {"text": "I will check calc.py and run tests."}),
        ("preToolUse", {"tool_use_id": "hc-todo-1", "tool_name": "TodoWrite",
                        "tool_input": {"merge": False, "todos": todo_start}}),
        ("postToolUse", {"tool_use_id": "hc-todo-1", "tool_name": "TodoWrite",
                         "tool_input": {"merge": False, "todos": todo_start}, "tool_output": "todos updated"}),
        ("preToolUse", {"tool_use_id": "hc-read", "tool_name": "Read", "tool_input": {"file_path": read_path}}),
        ("postToolUse", {"tool_use_id": "hc-read", "tool_name": "Read", "tool_input": {"file_path": read_path},
                         "tool_output": "def add(a, b):\n    return a - b\n"}),
        ("preToolUse", {"tool_use_id": "hc-todo-2", "tool_name": "TodoWrite",
                        "tool_input": {"merge": True, "todos": todo_merge}}),
        ("postToolUse", {"tool_use_id": "hc-todo-2", "tool_name": "TodoWrite",
                         "tool_input": {"merge": True, "todos": todo_merge}, "tool_output": "todos updated"}),
        ("preToolUse", {"tool_use_id": "hc-edit", "tool_name": "Write", "tool_input": {"file_path": read_path}}),
        ("postToolUse", {"tool_use_id": "hc-edit", "tool_name": "Write", "tool_input": {"file_path": read_path},
                         "tool_output": "updated"}),
        ("preToolUse", {"tool_use_id": "hc-shell", "tool_name": "Shell", "tool_input": {"command": "pytest -q"}}),
        ("afterShellExecution", {"command": "pytest -q", "output": pytest_out}),
        ("postToolUse", {"tool_use_id": "hc-shell", "tool_name": "Shell", "tool_input": {"command": "pytest -q"},
                         "tool_output": json.dumps({"exitCode": 1})}),
        ("preToolUse", {"tool_use_id": "hc-fail", "tool_name": "Read", "tool_input": {"file_path": missing_path}}),
        ("postToolUseFailure", {"tool_use_id": "hc-fail", "tool_name": "Read",
                                "tool_input": {"file_path": missing_path},
                                "error_message": "ENOENT: missing.py", "failure_type": "error"}),
        ("preToolUse", {"tool_use_id": "hc-task", "tool_name": "Task", "tool_input": task_args}),
        ("subagentStart", {"subagent_id": "sub-1", "tool_call_id": "hc-task", "subagent_type": "explore"}),
        ("subagentStop", {"subagent_id": "sub-1", "tool_call_id": "hc-task", "subagent_type": "explore",
                          "status": "completed", "summary": "Helper checked"}),
        ("postToolUse", {"tool_use_id": "hc-task", "tool_name": "Task", "tool_input": task_args,
                         "tool_output": "Helper checked"}),
        ("afterAgentResponse", {"text": "Updated calc.py; one test still fails."}),
    ]
    transcript = [
        {"role": "user", "message": {"content": [{"type": "text", "text": "Fix add and run tests."}]}},
        wrote({"type": "thinking", "thinking": "Inspecting calc.py and running tests."},
              "I will check calc.py and run tests.", called("TodoWrite", merge=False, todos=todo_start),
              called("Read", path=read_path), called("TodoWrite", merge=True, todos=todo_merge),
              called("StrReplace", path=read_path), called("Shell", command="pytest -q"),
              called("Read", path=missing_path), called("Task", **task_args)),
        wrote("Updated calc.py; one test still fails."),
        wrote(called("Read", path=unhooked_readonly_path)),
    ]
    return "".join(json.dumps(event) + "\n" for event in local_events).encode(), hooks, transcript


def _claude_strict_parity_fixtures():
    transcript = sorted(json_lines(CLAUDE_SESSION_TRANSCRIPT), key=lambda rec: rec["timestamp"])
    recorded_usage = {
        rec["message"]["id"]: rec["message"]["usage"]
        for rec in transcript if rec.get("type") == "assistant" and isinstance(rec.get("message", {}).get("usage"), dict)
    }
    local_events = []
    for event in json_lines(CLAUDE_SESSION_STDOUT):
        if (event["type"], event.get("subtype")) in CLAUDE_STDOUT_ONLY or event.get("parent_tool_use_id") is not None:
            continue
        if event.get("subtype") == "task_notification" and event.get("task_id") == "a0000000000000002":
            continue
        if event["type"] == "assistant" and event["message"]["id"] in recorded_usage:
            event = event | {"message": event["message"] | {"usage": recorded_usage[event["message"]["id"]]}}
        local_events.append(event)
    return "".join(json.dumps(event) + "\n" for event in local_events).encode(), transcript


def _cursor_strict_parity_fixtures():
    local_bytes, hooks, transcript = _cursor_parity_fixtures()
    local_all = json_lines(local_bytes.decode())
    usage = next(event["usage"] for event in local_all if event["type"] == "result")
    local_events = []
    for event in local_all:
        if event["type"] in ("system", "result") or event.get("call_id") == "lc-ro":
            continue
        if event["type"] == "assistant" and event.get("message", {}).get("id") == "local-msg-2":
            event = event | {"message": event["message"] | {"usage": usage}}
        local_events.append(event)
    strict_transcript = [*transcript[:-2], transcript[-2] | {"message": transcript[-2]["message"] | {"usage": usage}}]
    return "".join(json.dumps(event) + "\n" for event in local_events).encode(), hooks[:-1], strict_transcript


def _populate_cursor_parity(tmp_path, box, hooks, transcript):
    path = box.write(*transcript, session="parity/parity")
    hook = CursorHook(tmp_path / "hook", config=box.config)
    shared = {"conversation_id": "parity", "generation_id": "gen-1", "transcript_path": str(path)}
    for event, payload in hooks:
        hook.fire(event, shared | payload)
    assert box.collector().pump(final=True)


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_local_and_cloud_parity(tmp_path, monkeypatch, s3, harness):
    clock = _install_session_clock(monkeypatch)
    with contextlib.ExitStack() as stack:
        if harness == "claude":
            local_bytes, transcript = _claude_strict_parity_fixtures()

            def populate(box):
                for record in transcript:
                    box.write(record)
                assert box.collector().pump(final=True)
        else:
            local_bytes, hooks, transcript = _cursor_strict_parity_fixtures()

            def populate(box):
                _populate_cursor_parity(tmp_path, box, hooks, transcript)

        local_row, local_records = _run_local_parity(stack, tmp_path, clock, harness, local_bytes)
        cloud_row, cloud_records = _run_cloud_parity(stack, tmp_path, clock, s3, harness, populate)

    local_cols, local_stream = parity_view(local_row, local_records)
    cloud_cols, cloud_stream = parity_view(cloud_row, cloud_records)

    assert (cloud_cols, cloud_stream) == (local_cols, local_stream)
    assert cloud_cols["elapsed_seconds"] == PARITY_ELAPSED_SECONDS
    assert cloud_cols["has_browser"] is None
    assert (cloud_cols["tokens_unknown"], cloud_cols["cost_estimated"]) == (0, 1)
    assert cloud_cols["tokens_in"] > 0 and cloud_cols["tokens_cached"] > 0 and cloud_cols["tokens_out"] > 0
    assert cloud_cols["cost_usd"] is not None and cloud_cols["cost_usd"] > 0
    assert cloud_cols["events"] > 0 and cloud_cols["turns"] > 0 and cloud_cols["tool_calls"]
    assert cloud_cols["files_touched"] == 1 and cloud_cols["commands"] >= 1 and cloud_cols["test_runs"] >= 1
    assert cloud_cols["steps"] and cloud_cols["plan"] and cloud_cols["subagents"]
    assert cloud_cols["last_finished"] and cloud_cols["live_activity"]
    assert {"thinking", "assistant", "tool_start", "tool_end", "plan", "subagent"} <= {
        item["kind"] for item in cloud_stream
    }


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_local_and_cloud_parity_provider_gaps(tmp_path, monkeypatch, s3, harness):
    clock = _install_session_clock(monkeypatch)
    with contextlib.ExitStack() as stack:
        if harness == "claude":
            local_bytes = CLAUDE_SESSION_STDOUT.lstrip().encode()
            recorded = {"": json_lines(CLAUDE_SESSION_TRANSCRIPT)} | {
                agent: json_lines(transcript) for agent, (_launch, transcript) in CLAUDE_SESSION_SUBAGENTS.items()
            }

            def populate(box):
                assert _feed_claude_recording(box, recorded).pump(final=True)
        else:
            local_bytes, hooks, transcript = _cursor_parity_fixtures()

            def populate(box):
                _populate_cursor_parity(tmp_path, box, hooks, transcript)

        local_row, local_records = _run_local_parity(stack, tmp_path, clock, harness, local_bytes)
        cloud_row, cloud_records = _run_cloud_parity(stack, tmp_path, clock, s3, harness, populate)

    local_cols, local_stream = parity_view(local_row, local_records)
    cloud_cols, cloud_stream = parity_view(cloud_row, cloud_records)

    assert local_cols["elapsed_seconds"] == cloud_cols["elapsed_seconds"] == PARITY_ELAPSED_SECONDS
    assert local_cols["has_browser"] == cloud_cols["has_browser"] is None
    assert {"thinking", "assistant", "tool_start", "tool_end"} <= {item["kind"] for item in cloud_stream}

    if harness == "claude":
        printed = json_lines(CLAUDE_SESSION_STDOUT)
        cli_only = [event for event in printed if (event["type"], event.get("subtype")) in CLAUDE_STDOUT_ONLY]
        recorded_ids = {rec["message"]["id"] for recs in recorded.values() for rec in recs if rec["type"] == "assistant"}
        unprinted_ids = recorded_ids - {event["message"]["id"] for event in printed if event["type"] == "assistant"}
        assert (local_cols["cost_usd"], local_cols["cost_estimated"]) == (printed[-1]["total_cost_usd"], 0)
        expected_cost = pricing.estimate_cost_usd(
            "claude", tokens_in=cloud_cols["tokens_in"], tokens_cached=cloud_cols["tokens_cached"],
            tokens_out=cloud_cols["tokens_out"],
        )
        assert (cloud_cols["cost_usd"], cloud_cols["cost_estimated"]) == (expected_cost, 1)
        assert local_cols["events"] - cloud_cols["events"] == len(cli_only) - len(unprinted_ids) == 12
        pinned = {"events", "cost_usd", "cost_estimated"}
        assert {k: v for k, v in cloud_cols.items() if k not in pinned} == {
            k: v for k, v in local_cols.items() if k not in pinned}
        assert cloud_stream == local_stream
    else:
        assert (local_cols["tokens_unknown"], local_cols["tokens_in"], local_cols["tokens_cached"],
                local_cols["tokens_out"], local_cols["cost_estimated"]) == (0, 1700, 400, 250, 1)
        assert local_cols["cost_usd"] is not None and local_cols["cost_usd"] > 0
        assert (cloud_cols["tokens_unknown"], cloud_cols["tokens_in"], cloud_cols["tokens_cached"],
                cloud_cols["tokens_out"], cloud_cols["cost_usd"], cloud_cols["cost_estimated"]) == (
            1, 0, 0, 0, None, None)
        cli_only_events = sum(1 for event in json_lines(local_bytes.decode()) if event["type"] in ("system", "result"))
        unhooked_readonly_completions = 1
        assert local_cols["events"] - cloud_cols["events"] == cli_only_events + unhooked_readonly_completions
        assert local_cols["steps"][-1] == {"kind": "tool", "label": "read", "status": "ok"}
        assert cloud_cols["steps"][-1] == {"kind": "tool", "label": "read", "status": "running"}
        assert cloud_cols["steps"][:-1] == local_cols["steps"][:-1]
        assert local_stream[-1] == {
            "seq": len(local_stream), "kind": "tool_end", "title": "read", "status": "ok",
            "output_preview": "readonly snapshot", "detail": None,
        }
        assert cloud_stream == local_stream[:-1]
        pinned = {"events", "tokens_in", "tokens_cached", "tokens_out", "tokens_unknown",
                  "cost_usd", "cost_estimated", "steps"}
        assert {k: v for k, v in cloud_cols.items() if k not in pinned} == {
            k: v for k, v in local_cols.items() if k not in pinned}
        assert (cloud_cols["files_touched"], cloud_cols["commands"], cloud_cols["test_runs"],
                cloud_cols["tests_passed"], cloud_cols["tests_failed"]) == (1, 1, 1, 3, 1)
        assert cloud_cols["plan"] == [{"text": "Read calc.py", "status": "done"},
                                      {"text": "Fix and test calc.py", "status": "in_progress"}]
        assert (cloud_cols["current_task"], cloud_cols["last_finished"], cloud_cols["live_activity"]) == (
            "Fix and test calc.py", "Read calc.py", "Fix and test calc.py")
        assert cloud_cols["subagents"] == [{"kind": "explore", "description": "Inspect helper", "status": "finished"}]
        assert cloud_cols["attention"]["tests_failing"] is True


class PostedStorage:
    def __init__(self, s3):
        self._s3 = s3

    def _objects(self):
        return {form["key"]: raw for form, raw in list(self._s3.posts)}

    def list_keys(self, prefix):
        return [key for key in self._objects() if key.startswith(prefix)]

    def fetch(self, key, dest, max_bytes):
        raw = self._objects().get(key)
        if raw is None:
            return False
        if len(raw) > max_bytes:
            raise StorageError(f"fetch {key}: more than {max_bytes} bytes")
        dest.write_bytes(raw)
        return True


def _try_row(host):
    if not host.db.exists():
        return None
    try:
        with contextlib.closing(sqlite3.connect(host.db)) as connection:
            connection.row_factory = sqlite3.Row
            found = connection.execute("SELECT * FROM job_telemetry WHERE job_id = 'job'").fetchone()
            return dict(found) if found is not None else None
    except sqlite3.OperationalError:
        return None


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_cloud_event_visible_within_5s(tmp_path, s3, harness):
    bot = f"{harness}-bot"
    with contextlib.ExitStack() as stack:
        live_host = _new_host(stack, tmp_path / "host", bot)
        box_dir = tmp_path / "sandbox"
        box_dir.mkdir()
        box = CursorSandbox(box_dir, s3) if harness == "cursor" else Sandbox(box_dir, s3)
        box.command("start")
        stack.callback(box.command, "stop")
        follower = live_host.started(PostedStorage(s3), bot=bot, harness=harness, background=True)
        stack.callback(follower.close)

        written_at = time.monotonic()
        if harness == "claude":
            box.write(said("live claude event"))
            want_events, want_kinds = 1, [("assistant", "live claude event")]
        else:
            assert box.hooks.exists()
            path = box.write(wrote("live cursor event"), session="live/live")
            box.fire("preToolUse", tool_use_id="c-live", tool_name="Read",
                     tool_input={"file_path": "/work/demo/app.py"}, conversation_id="live", transcript_path=str(path))
            want_events, want_kinds = 2, [("tool_start", "read"), ("assistant", "live cursor event")]

        row_seen_at = stream_seen_at = None
        while time.monotonic() < written_at + 5.0 and (row_seen_at is None or stream_seen_at is None):
            if row_seen_at is None:
                row = _try_row(live_host)
                if row is not None and row["events"] >= want_events and row["last_event_at"] is not None:
                    row_seen_at = time.monotonic() - written_at
            if stream_seen_at is None:
                seen = [(item["kind"], item.get("text") or item.get("title")) for item in live_host.records()]
                if all(item in seen for item in want_kinds):
                    stream_seen_at = time.monotonic() - written_at
            if row_seen_at is None or stream_seen_at is None:
                time.sleep(0.05)

        assert row_seen_at is not None and row_seen_at < 5.0, (row_seen_at, _try_row(live_host), live_host.log)
        assert stream_seen_at is not None and stream_seen_at < 5.0, (stream_seen_at, live_host.records(), live_host.log)
        assert follower.finish(0, "finished")
