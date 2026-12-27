import json
from urllib.parse import quote

import pytest

from lib import cloud_telemetry as cloud
from lib.qa_storage import UploadLink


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
    assert scrubber.scrub_event(event) == stable | {"content": [{"text": " ".join(["[redacted]"] * len(values))}]}
    assert event["content"][0]["text"] == " ".join(values)


@pytest.mark.parametrize("value", [b"NaN", b"1e999", br'"\ud800"', b"[" * 1500 + b"]" * 1500])
def test_unusable_event_values_are_refused(value):
    raw = batch().replace(b'"value": 1', b'"value": ' + value)
    assert parse(raw) == cloud.BatchRefusal(KEY, "invalid_event")


def test_scrub_whole_learned_url_and_nested_form():
    scrubber = cloud.CloudEventScrubber()
    url = "https://upload.invalid/example?X-Amz-Signature=example"
    scrubber.learn_form(url, {})
    assert scrubber.scrub_text(url) == "[redacted]"
    assert scrubber.scrub_event({"form": {"Policy": "example"}}) == {"form": {"Policy": "[redacted]"}}
    assert "example" not in scrubber.scrub_text(r'{\"policy\":\"example\"}')
    assert scrubber.scrub_text("policy=[redacted]") == "policy=[redacted]"
