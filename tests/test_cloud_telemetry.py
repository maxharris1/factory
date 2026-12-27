import contextlib
import importlib.util
import io
import fcntl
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
from urllib.parse import quote, quote_plus, urlencode

import pytest

from lib import cloud_telemetry as cloud
from lib import cloud_telemetry_collector as collect
from lib import pricing, suite_slot, telemetry
from lib.qa_storage import StorageError, UploadLink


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
        self.posts, self.refuse, self.lose_reply = [], 0, 0
        super().__init__(("127.0.0.1", 0), FakeS3Handler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/bucket"

    def batches(self):
        return [cloud.parse_batch(form["key"], raw, expected_job_id="job", expected_attempt=2,
                                  expected_harness="claude", expected_prefix=PREFIX) for form, raw in self.posts]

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
        if self.server.refuse:
            self.server.refuse -= 1
            self.send_response(503)
        else:
            self.server.posts.append(({name: value.decode() for name, value in parts[:-1]}, parts[-1][1]))
            if self.server.lose_reply:
                self.server.lose_reply -= 1
                self.close_connection = True
                return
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
        self.claude = tmp_path / "claude"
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
    def __init__(self, tmp_path, replay_base):
        self.db, self.log, self.root = tmp_path / "orch.db", [], replay_base / "replay"
        self.replay = self.root / "claude-bot" / "job"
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
    def __init__(self, tmp_path):
        self.config, self.state = tmp_path / "config.json", tmp_path / "state"
        self.spool = self.state / "cursor-hooks.jsonl"
        self.url = "http://127.0.0.1:9/bucket"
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
    counts = "1 failed 9 passed"
    assert cursor.records() == [
        {"event": "afterShellExecution", "command": "pytest -q", "output": counts},
        {"event": "afterShellExecution", "command": "cat doc.md", "output": ""},
        {"event": "postToolUse", "tool_input": {"command": "pytest -q"}, "tool_output": counts},
        {"event": "postToolUse", "tool_input": {"path": "/w/doc.md"}, "tool_output": ""},
        {"event": "afterAgentThought", "text": ""},
        {"event": "subagentStop", "summary": ""},
        {"event": "afterAgentResponse", "text": ""},
    ]
