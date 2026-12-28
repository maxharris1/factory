from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import io
import json
import logging
import socket
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, unquote_to_bytes, urlsplit

import pytest

from lib.qa_storage import (
    BUNDLE_CAP,
    CHECKPOINT_IMAGE_CAP,
    CHECKPOINT_NOTE_CAP,
    HEARTBEAT_CAP,
    HEARTBEAT_ENTRIES,
    RESULT_CAP,
    STARTUP_RECEIPT_CAP,
    UPLOAD_LAUNCH_ALLOWANCE,
    UPLOAD_OUTCOMES,
    VERDICT_CAP,
    _FETCH_EXPIRES,
    _MAX_EXPIRES,
    LaneLinks,
    S3Storage,
    StorageError,
    _header_signature,
    _presign_query,
    Heartbeat,
    UploadAttempt,
    links_for_lane,
    parse_heartbeat,
    run_prefix,
    sweep,
)
from tests.qa_support import FakeStorage

AWS_ACCESS = "AKIAIOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
NOW = datetime(2026, 11, 17, 12, 30, 5, tzinfo=timezone.utc)
KEY = "qa/factory/run-1/lane-2/result.json"

# AWS S3 docs, "Authenticating Requests: Using Query Parameters (AWS Signature Version 4)".
AWS_GET_EXAMPLE = (
    "https://examplebucket.s3.amazonaws.com/test.txt"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
    "&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
    "&X-Amz-Date=20130524T000000Z&X-Amz-Expires=86400&X-Amz-SignedHeaders=host"
    "&X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"
)


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _signing_key(secret: str, date: str, region: str) -> bytes:
    return _hmac(_hmac(_hmac(_hmac(f"AWS4{secret}".encode(), date), region), "s3"), "aws4_request")


def _expected_get_signature(url: str, secret: str) -> str:
    parts = urlsplit(url)
    default_port = {"http": 80, "https": 443}[parts.scheme]
    host = parts.hostname if parts.port in (None, default_port) else f"{parts.hostname}:{parts.port}"
    params = dict(parse_qsl(parts.query))
    params.pop("X-Amz-Signature")
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(params.items()))
    path = quote(unquote_to_bytes(parts.path), safe="/-._~")
    canonical = f"GET\n{path}\n{query}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD"
    _, date, region, _, _ = params["X-Amz-Credential"].split("/")
    to_sign = (f"AWS4-HMAC-SHA256\n{params['X-Amz-Date']}\n{date}/{region}/s3/aws4_request\n"
               f"{hashlib.sha256(canonical.encode()).hexdigest()}")
    return hmac.new(_signing_key(secret, date, region), to_sign.encode(), hashlib.sha256).hexdigest()


def _signature(url: str) -> str:
    return dict(parse_qsl(urlsplit(url).query))["X-Amz-Signature"]


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = io.BytesIO(body)
        self.served = 0

    def read(self, n: int) -> bytes:
        chunk = self.body.read(n)
        self.served += len(chunk)
        return chunk

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class Opener:
    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.urls: list[str] = []
        self.response: FakeResponse | None = None

    def __call__(self, url: str, timeout: float) -> FakeResponse:
        assert timeout > 0
        self.urls.append(url)
        if isinstance(self.outcome, bytes):
            self.response = FakeResponse(self.outcome)
            return self.response
        raise self.outcome(url)


def _storage(opener=None, endpoint: str | None = None) -> S3Storage:
    return S3Storage(bucket="qa-bucket", region="us-east-1", endpoint=endpoint,
                     access_key_id=AWS_ACCESS, secret_key=AWS_SECRET,
                     opener=opener or Opener(b""), now=lambda: NOW)


def test_ac1_links_for_lane_signs_three_capped_uploads_and_one_download_per_pack():
    storage = FakeStorage()

    links = links_for_lane("run-42", 3, ["pack-a", "pack-b"], 1800, storage=storage, repo="acme/widgets")

    uploads = [links.result, links.bundle, links.verdict]
    assert [link.key for link in uploads] == [
        "qa/widgets/run-42/lane-3/result.json",
        "qa/widgets/run-42/lane-3/bundle.tar.gz",
        "qa/widgets/run-42/lane-3/verdict.json",
    ]
    assert [link.max_bytes for link in uploads] == [1024 * 1024, 500 * 1024 * 1024, 4096]
    assert (RESULT_CAP, BUNDLE_CAP, VERDICT_CAP) == (1024 * 1024, 500 * 1024 * 1024, 4096)
    assert [link.expires_s for link in uploads] == [1800 + UPLOAD_LAUNCH_ALLOWANCE] * 3
    assert [(link.key, link.expires_s) for link in links.packs] == [("packs/pack-a", 1800),
                                                                    ("packs/pack-b", 1800)]


def test_lane_uploads_use_bounded_launch_allowance_and_downloads_stay_unchanged():
    assert (UPLOAD_LAUNCH_ALLOWANCE, _FETCH_EXPIRES) == (300, 300)
    links = links_for_lane("run-42", 3, ["pack-a"], 1800, storage=_storage(), repo="acme/widgets",
                           scenario_ids=["qa-1"], include_startup=True)
    prefix = "qa/widgets/run-42/lane-3/"
    uploads = [links.result, links.bundle, links.verdict, links.checkpoints[0].image, links.checkpoints[0].note,
               *(s.link for s in links.startup)]
    assert [(link.key.removeprefix(prefix), link.max_bytes) for link in uploads[:5]] == [
        ("result.json", RESULT_CAP), ("bundle.tar.gz", BUNDLE_CAP), ("verdict.json", VERDICT_CAP),
        ("live/qa-1.png", CHECKPOINT_IMAGE_CAP), ("live/qa-1.json", CHECKPOINT_NOTE_CAP),
    ]
    assert {link.max_bytes for link in uploads[5:]} == {STARTUP_RECEIPT_CAP}
    for link in uploads:
        assert link.expires_s == 1800 + UPLOAD_LAUNCH_ALLOWANCE
        policy = json.loads(base64.b64decode(link.fields["policy"]))
        assert policy["expiration"] == "2026-11-17T13:05:05Z"
        assert {"key": link.key} in policy["conditions"]
        assert ["content-length-range", 0, link.max_bytes] in policy["conditions"]
    [pack] = links.packs
    assert (pack.key, pack.expires_s) == ("packs/pack-a", 1800)
    assert dict(parse_qsl(urlsplit(pack.url).query))["X-Amz-Expires"] == "1800"

    for bad in (0, -100, True, _MAX_EXPIRES - UPLOAD_LAUNCH_ALLOWANCE + 1):
        storage = FakeStorage()
        with pytest.raises(ValueError, match="expires_s"):
            links_for_lane("run-42", 3, ["pack-a"], bad, storage=storage, repo="acme/widgets",
                           scenario_ids=["qa-1"], include_startup=True)
        assert storage.signed == []


@pytest.mark.parametrize("bad", ["../x", "a/b", "..", "."])
@pytest.mark.parametrize("which", ["run_id", "pack_id"])
def test_ac1_bad_ids_raise_before_anything_is_signed(bad, which):
    storage = FakeStorage()
    run_id, packs = (bad, ["ok"]) if which == "run_id" else ("run-1", ["ok", bad])

    with pytest.raises(ValueError):
        links_for_lane(run_id, 1, packs, 600, storage=storage, repo="acme/widgets")
    assert storage.signed == []


def test_ac1_checkpoint_links_sign_one_capped_image_and_note_per_scenario():
    links = links_for_lane("run-42", 3, [], 1800, storage=FakeStorage(), repo="acme/widgets",
                           scenario_ids=["qa-1", "qa-2"])

    assert [c.scenario_id for c in links.checkpoints] == ["qa-1", "qa-2"]
    pairs = [(c.image, c.note) for c in links.checkpoints]
    assert [(i.key, n.key) for i, n in pairs] == [
        ("qa/widgets/run-42/lane-3/live/qa-1.png", "qa/widgets/run-42/lane-3/live/qa-1.json"),
        ("qa/widgets/run-42/lane-3/live/qa-2.png", "qa/widgets/run-42/lane-3/live/qa-2.json"),
    ]
    assert [(i.max_bytes, n.max_bytes) for i, n in pairs] == [(2 * 1024 * 1024, 4096)] * 2
    assert (CHECKPOINT_IMAGE_CAP, CHECKPOINT_NOTE_CAP) == (2 * 1024 * 1024, 4096)
    assert {link.expires_s for pair in pairs for link in pair} == {1800 + UPLOAD_LAUNCH_ALLOWANCE}


def test_ac1_checkpoint_post_policy_pins_key_and_size():
    links = links_for_lane("run-42", 3, [], 300, storage=_storage(), repo="acme/widgets",
                           scenario_ids=["qa-1"])
    image, note = links.checkpoints[0].image, links.checkpoints[0].note

    for link, key, cap in ((image, "live/qa-1.png", 2097152), (note, "live/qa-1.json", 4096)):
        policy = json.loads(base64.b64decode(link.fields["policy"]))
        assert policy["expiration"] == "2026-11-17T12:40:05Z"
        assert {"key": f"qa/widgets/run-42/lane-3/{key}"} in policy["conditions"]
        assert ["content-length-range", 0, cap] in policy["conditions"]


@pytest.mark.parametrize("bad", ["../x", "a/b", "..", ".", "", "x" * 65, 7])
def test_ac2_bad_scenario_id_raises_storage_error_and_signs_nothing(bad):
    storage = FakeStorage()

    with pytest.raises(StorageError):
        links_for_lane("run-1", 1, ["ok"], 600, storage=storage, repo="acme/widgets",
                       scenario_ids=["qa-1", bad])
    assert storage.signed == []


def test_ac2_bad_scenario_id_last_in_a_generator_signs_nothing():
    storage = FakeStorage()

    with pytest.raises(StorageError):
        links_for_lane("run-1", 1, [], 600, storage=storage, repo="acme/widgets",
                       scenario_ids=(s for s in ["qa-1", "../x"]))
    assert storage.signed == []


def test_ac3_without_scenario_ids_links_match_today_and_hold_no_checkpoints():
    today = links_for_lane("run-42", 3, ["pack-a"], 1800, storage=_storage(), repo="acme/widgets")
    empty = links_for_lane("run-42", 3, ["pack-a"], 1800, storage=_storage(), repo="acme/widgets",
                           scenario_ids=[])
    with_ids = links_for_lane("run-42", 3, ["pack-a"], 1800, storage=_storage(), repo="acme/widgets",
                              scenario_ids=["qa-1"])

    for links in (empty, with_ids):
        assert (links.result, links.bundle, links.verdict, links.packs) == (
            today.result, today.bundle, today.verdict, today.packs)
    assert today.checkpoints == () == empty.checkpoints


def test_presign_matches_aws_published_example():
    query = _presign_query(host="examplebucket.s3.amazonaws.com", encoded_path="/test.txt", region="us-east-1",
                           access_key=AWS_ACCESS, secret_key=AWS_SECRET,
                           when=datetime(2013, 5, 24, tzinfo=timezone.utc), expires_s=86400)

    assert "https://examplebucket.s3.amazonaws.com/test.txt?" + query == AWS_GET_EXAMPLE


def test_reference_verifier_agrees_with_aws_example():
    assert _expected_get_signature(AWS_GET_EXAMPLE, AWS_SECRET) == _signature(AWS_GET_EXAMPLE)


@pytest.mark.parametrize("endpoint, prefix", [
    (None, "https://s3.us-east-1.amazonaws.com/qa-bucket/"),
    ("http://127.0.0.1:9000/", "http://127.0.0.1:9000/qa-bucket/"),
    ("https://minio.internal:443", "https://minio.internal:443/qa-bucket/"),
])
def test_sign_download_is_path_style_and_verifies(endpoint, prefix):
    link = _storage(endpoint=endpoint).sign_download(KEY, 900)

    assert link.url.startswith(prefix + KEY + "?")
    params = dict(parse_qsl(urlsplit(link.url).query))
    assert params["X-Amz-Expires"] == "900"
    assert params["X-Amz-Date"] == "20261117T123005Z"
    assert params["X-Amz-Credential"] == f"{AWS_ACCESS}/20261117/us-east-1/s3/aws4_request"
    assert _signature(link.url) == _expected_get_signature(link.url, AWS_SECRET)


@pytest.mark.parametrize("endpoint, bucket_path", [
    ("https://store.invalid/proxy", "/proxy/qa-bucket"),
    ("https://store.invalid/s3%20proxy", "/s3%20proxy/qa-bucket"),
    ("http://127.0.0.1:9000/a%2Fb/", "/a%2Fb/qa-bucket"),
    ("https://store.invalid/proxy+prefix", "/proxy+prefix/qa-bucket"),
    ("https://store.invalid/a%7Eb", "/a%7Eb/qa-bucket"),
])
def test_upload_and_download_address_the_same_bucket_path(endpoint, bucket_path):
    storage = _storage(endpoint=endpoint)
    upload = storage.sign_upload(KEY, RESULT_CAP, 60)
    download = storage.sign_download(KEY, 60)

    assert urlsplit(upload.url).path == bucket_path
    assert urlsplit(download.url).path == f"{bucket_path}/{KEY}"
    assert _signature(download.url) == _expected_get_signature(download.url, AWS_SECRET)


def test_sign_upload_policy_pins_bucket_key_size_and_expiry():
    link = _storage().sign_upload(KEY, RESULT_CAP, 3600)

    assert link.url == "https://s3.us-east-1.amazonaws.com/qa-bucket"
    fields = link.fields
    policy = json.loads(base64.b64decode(fields["policy"]))
    assert policy["expiration"] == "2026-11-17T13:30:05Z"
    conditions = policy["conditions"]
    assert {"bucket": "qa-bucket"} in conditions
    assert {"key": KEY} in conditions
    assert ["content-length-range", 0, RESULT_CAP] in conditions
    for name in ("x-amz-algorithm", "x-amz-credential", "x-amz-date"):
        assert {name: fields[name]} in conditions
    assert fields["key"] == KEY
    assert fields["x-amz-algorithm"] == "AWS4-HMAC-SHA256"
    assert fields["x-amz-date"] == "20261117T123005Z"
    assert fields["x-amz-credential"] == f"{AWS_ACCESS}/20261117/us-east-1/s3/aws4_request"
    expected = hmac.new(_signing_key(AWS_SECRET, "20261117", "us-east-1"), fields["policy"].encode(),
                        hashlib.sha256).hexdigest()
    assert fields["x-amz-signature"] == expected


@pytest.mark.parametrize("expires", [0, -1, 604801, True])
def test_expiry_outside_sigv4_range_is_refused(expires):
    storage = _storage()
    with pytest.raises(ValueError):
        storage.sign_upload(KEY, 10, expires)
    with pytest.raises(ValueError):
        storage.sign_download(KEY, expires)


def test_seven_day_expiry_is_allowed():
    assert _storage().sign_download(KEY, 604800).expires_s == 604800


@pytest.mark.parametrize("key", ["../a", "a/../b", "a..b", "/a", "a b", "a%2Fb", "a?b", "", "ä"])
def test_unsafe_keys_are_refused_before_signing_or_fetching(key, tmp_path):
    opener = Opener(b"x")
    storage = _storage(opener)
    with pytest.raises(ValueError):
        storage.sign_upload(key, 10, 60)
    with pytest.raises(ValueError):
        storage.sign_download(key, 60)
    with pytest.raises(ValueError):
        storage.fetch(key, tmp_path / "out", 10)
    assert opener.urls == []


@pytest.mark.parametrize("size", [0, 5, 10])
def test_fetch_writes_body_within_cap(size, tmp_path):
    opener = Opener(b"y" * size)
    dest = tmp_path / "result.json"

    assert _storage(opener).fetch(KEY, dest, 10) is True
    assert dest.read_bytes() == b"y" * size
    assert _signature(opener.urls[0]) == _expected_get_signature(opener.urls[0], AWS_SECRET)
    assert list(tmp_path.iterdir()) == [dest]


def test_fetch_over_cap_raises_and_leaves_no_file(tmp_path):
    opener = Opener(b"z" * 5000)

    with pytest.raises(StorageError):
        _storage(opener).fetch(KEY, tmp_path / "bundle", 1000)
    assert opener.response.served <= 1001
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("sent", [b"", b"y", b"yy"])
def test_fetch_refuses_a_body_shorter_than_its_content_length(sent, tmp_path):
    raw = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n" + sent

    def opener(_url, timeout):
        response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda _mode: io.BytesIO(raw)))
        response.begin()
        return response

    dest = tmp_path / "out"
    if len(sent) == 2:
        assert _storage(opener).fetch(KEY, dest, 100) is True
        assert dest.read_bytes() == sent
        return
    with pytest.raises(StorageError, match="shorter than its Content-Length"):
        _storage(opener).fetch(KEY, dest, 100)
    assert list(tmp_path.iterdir()) == []


def _http_error(code: int):
    return lambda url: HTTPError(url, code, f"denied {url}", {}, None)


FAILURES = {
    "http-403": _http_error(403),
    "http-500": _http_error(500),
    "url-error": lambda url: URLError(f"cannot reach {url}"),
    "timeout": lambda url: socket.timeout(f"timed out on {url}"),
    "reset": lambda url: ConnectionResetError(f"reset by {url}"),
}


def _assert_no_link(text: str, url: str) -> None:
    assert _signature(url) not in text
    assert url not in text
    assert "X-Amz-Signature" not in text


@pytest.mark.parametrize("name", sorted(FAILURES))
def test_ac5_fetch_failures_never_carry_the_signed_link(name, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    opener = Opener(FAILURES[name])

    with pytest.raises(StorageError) as caught:
        _storage(opener).fetch(KEY, tmp_path / "out", 100)

    err = caught.value
    assert KEY in str(err)
    assert err.__cause__ is None and err.__context__ is None
    for text in (str(err), repr(err), "".join(traceback.format_exception(err)), caplog.text):
        _assert_no_link(text, opener.urls[0])
    assert list(tmp_path.iterdir()) == []


def test_ac5_fetch_404_returns_false_and_writes_nothing(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    opener = Opener(_http_error(404))

    assert _storage(opener).fetch(KEY, tmp_path / "out", 100) is False
    assert list(tmp_path.iterdir()) == []
    _assert_no_link(caplog.text, opener.urls[0])


def test_verdict_post_policy_pins_key_size_and_expiry():
    link = links_for_lane("run-42", 3, [], 300, storage=_storage(), repo="acme/widgets").verdict
    policy = json.loads(base64.b64decode(link.fields["policy"]))

    assert policy["expiration"] == "2026-11-17T12:40:05Z"
    assert {"key": "qa/widgets/run-42/lane-3/verdict.json"} in policy["conditions"]
    assert ["content-length-range", 0, 4096] in policy["conditions"]


def test_ac5_reprs_hold_no_url_or_signature():
    storage = _storage()
    upload = storage.sign_upload(KEY, 10, 60)
    download = storage.sign_download("packs/p1", 60)
    verdict = storage.sign_upload("qa/widgets/run-42/lane-3/verdict.json", 4096, 60)
    links = LaneLinks(result=upload, bundle=upload, verdict=verdict, packs=(download,))

    for text in (repr(upload), repr(download), repr(links.verdict), repr(links), repr(storage)):
        assert "https://" not in text
        assert upload.fields["x-amz-signature"] not in text
        assert upload.fields["policy"] not in text
        assert verdict.fields["x-amz-signature"] not in text
        assert verdict.fields["policy"] not in text
        assert _signature(download.url) not in text
        assert AWS_SECRET not in text


@dataclass
class Entry:
    bucket: str = "qa-bucket"
    region: str = "eu-west-1"
    endpoint: str | None = None
    access_key_env: str = "QA_ACCESS"
    secret_key_env: str = "QA_SECRET"


@pytest.mark.parametrize("missing", ["QA_ACCESS", "QA_SECRET"])
@pytest.mark.parametrize("value", [None, ""])
def test_from_entry_missing_env_names_the_variable_only(missing, value):
    environ = {"QA_ACCESS": "AKIDVALUE123", "QA_SECRET": "SECRETVALUE456"}
    if value is None:
        del environ[missing]
    else:
        environ[missing] = value

    with pytest.raises(StorageError) as caught:
        S3Storage.from_entry(Entry(), environ)

    text = "".join(traceback.format_exception(caught.value))
    assert missing in str(caught.value)
    assert "AKIDVALUE123" not in text and "SECRETVALUE456" not in text


def test_from_entry_signs_with_env_keys_and_default_endpoint():
    environ = {"QA_ACCESS": "AKIDVALUE123", "QA_SECRET": "SECRETVALUE456"}

    link = S3Storage.from_entry(Entry(), environ, now=lambda: NOW).sign_download("packs/p1", 60)

    assert link.url.startswith("https://s3.eu-west-1.amazonaws.com/qa-bucket/packs/p1?")
    assert "AKIDVALUE123%2F20261117%2Feu-west-1" in link.url
    assert _signature(link.url) == _expected_get_signature(link.url, "SECRETVALUE456")


EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _expected_header_signature(request, secret: str) -> str:
    parts = urlsplit(request.full_url)
    headers = {k.lower(): v for k, v in request.header_items()}
    credential = dict(item.split("=", 1) for item in
                      headers["authorization"].split(" ", 1)[1].split(", "))
    signed = credential["SignedHeaders"].split(";")
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}"
                     for k, v in sorted(parse_qsl(parts.query, keep_blank_values=True)))
    path = quote(unquote_to_bytes(parts.path), safe="/-._~")
    canonical = "\n".join([request.get_method(), path, query,
                           *(f"{name}:{headers[name]}" for name in signed), "",
                           ";".join(signed), headers["x-amz-content-sha256"]])
    _, date, region, _, _ = credential["Credential"].split("/")
    to_sign = (f"AWS4-HMAC-SHA256\n{headers['x-amz-date']}\n{date}/{region}/s3/aws4_request\n"
               f"{hashlib.sha256(canonical.encode()).hexdigest()}")
    return hmac.new(_signing_key(secret, date, region), to_sign.encode(), hashlib.sha256).hexdigest()


S3_XMLNS = "http://s3.amazonaws.com/doc/2006-03-01/"
LIST_XMLNS = {"aws": S3_XMLNS, "gcs-interop": "http://doc.s3.amazonaws.com/2006-03-01",
              "gcs-native": "http://doc.storage.googleapis.com/2010-03-01", "none": None}


class FakeS3:
    def __init__(self, keys: list[str], page: int = 1, xmlns: str | None = S3_XMLNS,
                 modified: dict[str, str] | None = None) -> None:
        self.keys = set(keys)
        self.modified = modified or {}
        self.page = page
        self.xmlns = xmlns
        self.requests: list[tuple[str, str]] = []
        self.prefixes: list[str] = []

    def __call__(self, request, timeout: float) -> FakeResponse:
        assert timeout > 0
        headers = {k.lower(): v for k, v in request.header_items()}
        assert headers["authorization"].endswith(
            "Signature=" + _expected_header_signature(request, AWS_SECRET))
        assert headers["x-amz-content-sha256"] == EMPTY_SHA256
        parts = urlsplit(request.full_url)
        method = request.get_method()
        self.requests.append((method, parts.path))
        assert parts.path.startswith("/qa-bucket")
        if method == "DELETE":
            self.keys.discard(unquote_to_bytes(parts.path.removeprefix("/qa-bucket/")).decode())
            return FakeResponse(b"")
        assert method == "GET" and parts.path == "/qa-bucket"
        query = dict(parse_qsl(parts.query))
        assert query["list-type"] == "2"
        self.prefixes.append(query["prefix"])
        matching = sorted(k for k in self.keys if k.startswith(query["prefix"]))
        start = int(query.get("continuation-token", "0"))
        chunk = matching[start:start + self.page]
        more = start + self.page < len(matching)
        body = ['<?xml version="1.0" encoding="UTF-8"?>',
                f'<ListBucketResult xmlns="{self.xmlns}">' if self.xmlns else "<ListBucketResult>",
                f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>"]
        body += [f"<Contents><Key>{key}</Key>"
                 f"<LastModified>{self.modified.get(key, '2026-10-01T12:00:00.000Z')}</LastModified>"
                 "<Size>1</Size></Contents>" for key in chunk]
        if more:
            body.append(f"<NextContinuationToken>{start + self.page}</NextContinuationToken>")
        body.append("</ListBucketResult>")
        return FakeResponse("".join(body).encode())


RUN_KEYS = ["qa/widgets/run-7/lane-1/result.json", "qa/widgets/run-7/lane-1/bundle.tar.gz",
            "qa/widgets/run-7/lane-1/verdict.json", "qa/widgets/run-7/lane-2/result.json"]
KEPT_KEYS = ["qa/widgets/run-70/lane-1/result.json", "qa/widgets/run-8/lane-1/result.json",
             "packs/pack-a"]


@pytest.mark.parametrize("dialect", sorted(LIST_XMLNS))
def test_ac1_delete_prefix_removes_only_that_runs_objects_and_repeats_cleanly(dialect):
    bucket = FakeS3(RUN_KEYS + KEPT_KEYS, xmlns=LIST_XMLNS[dialect])
    storage = _storage(bucket)
    prefix = run_prefix("acme/widgets", "run-7")

    assert prefix == "qa/widgets/run-7/"
    assert sorted(storage.list_keys(prefix)) == sorted(RUN_KEYS)
    assert storage.delete_prefix(prefix) == len(RUN_KEYS)
    assert bucket.keys == set(KEPT_KEYS)

    assert storage.delete_prefix(prefix) == 0
    assert bucket.keys == set(KEPT_KEYS)
    assert storage.list_keys(prefix) == []


@pytest.mark.parametrize("body", [
    b"<Error><Code>InternalError</Code><Message>boom</Message></Error>",
    b'<Error xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Code>SlowDown</Code></Error>',
    b"<ListAllMyBucketsResult><Buckets/></ListAllMyBucketsResult>",
    b"not xml",
])
def test_list_and_delete_refuse_a_response_that_is_not_a_bucket_listing(body):
    requests = []

    def opener(request, timeout):
        requests.append(request.get_method())
        return FakeResponse(body)

    for call in (S3Storage.list_keys, S3Storage.delete_prefix):
        with pytest.raises(StorageError, match="qa/widgets/run-7/: bad response"):
            call(_storage(opener), "qa/widgets/run-7/")
    assert requests == ["GET", "GET"]


@pytest.mark.parametrize("prefix", ["", "qa/widgets/run-7", "../qa/", "/qa/"])
def test_delete_prefix_refuses_a_prefix_that_is_not_a_folder(prefix):
    bucket = FakeS3(RUN_KEYS)

    with pytest.raises(ValueError):
        _storage(bucket).delete_prefix(prefix)
    assert bucket.requests == [] and bucket.keys == set(RUN_KEYS)


def test_list_keys_signature_matches_aws_published_list_example():
    signature = _header_signature(
        method="GET", host="examplebucket.s3.amazonaws.com", encoded_path="/",
        query={"max-keys": "2", "prefix": "J"}, region="us-east-1", secret_key=AWS_SECRET,
        amz_date="20130524T000000Z", payload_sha256=EMPTY_SHA256)

    assert signature == "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"


@pytest.mark.parametrize("name", sorted(FAILURES))
def test_delete_prefix_failures_raise_storage_error_without_the_request(name):
    def opener(request, timeout):
        raise FAILURES[name](request.full_url)

    with pytest.raises(StorageError) as caught:
        _storage(opener).delete_prefix("qa/widgets/run-7/")

    err = caught.value
    assert "qa/widgets/run-7/" in str(err)
    assert err.__cause__ is None and err.__context__ is None
    assert AWS_SECRET not in "".join(traceback.format_exception(err))


def _iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.000Z")


SWEEP_AGES = {"qa/widgets/run-old/lane-1/result.json": 31, "qa/widgets/run-new/lane-1/result.json": 29,
              "packs/pack-a": 400, "qa/other/run-1/lane-1/result.json": 400}


def _sweep_bucket(xmlns: str | None = S3_XMLNS) -> FakeS3:
    return FakeS3(list(SWEEP_AGES), xmlns=xmlns,
                  modified={key: _iso(NOW - timedelta(days=age)) for key, age in SWEEP_AGES.items()})


@pytest.mark.parametrize("dialect", sorted(LIST_XMLNS))
def test_ac4_sweep_removes_only_old_qa_objects(dialect):
    bucket = _sweep_bucket(LIST_XMLNS[dialect])

    old = sweep(_storage(bucket), "acme/widgets", NOW - timedelta(days=30))

    assert old == ["qa/widgets/run-old/lane-1/result.json"]
    assert bucket.keys == set(SWEEP_AGES) - set(old)
    assert bucket.prefixes and all(prefix == "qa/widgets/" for prefix in bucket.prefixes)
    assert ("DELETE", "/qa-bucket/packs/pack-a") not in bucket.requests


def test_sweep_dry_run_names_old_objects_and_deletes_nothing():
    bucket = _sweep_bucket()

    old = sweep(_storage(bucket), "acme/widgets", NOW - timedelta(days=30), dry_run=True)

    assert old == ["qa/widgets/run-old/lane-1/result.json"]
    assert bucket.keys == set(SWEEP_AGES)
    assert all(method == "GET" for method, _ in bucket.requests)


@pytest.mark.parametrize("stamp", ["yesterday", ""])
def test_a_listing_with_a_bad_last_modified_is_refused(stamp):
    bucket = FakeS3(["qa/widgets/run-1/lane-1/result.json"],
                    modified={"qa/widgets/run-1/lane-1/result.json": stamp})

    with pytest.raises(StorageError, match="list qa/widgets/: bad response"):
        sweep(_storage(bucket), "acme/widgets", NOW)
    assert bucket.keys == {"qa/widgets/run-1/lane-1/result.json"}


HEARTBEAT_HEADER = "qa-heartbeat 1 run-42 3 2\n"


def _heartbeat(*entries: str, header: str = HEARTBEAT_HEADER) -> bytes:
    return (header + "".join(f"{entry}\n" for entry in entries)).encode()


def _parse(data: bytes | None) -> Heartbeat | None:
    return parse_heartbeat(data, run_id="run-42", lane=3, attempt=2)


def test_ac3_attempt_signs_exactly_one_capped_heartbeat_naming_the_attempt():
    storage = FakeStorage()

    links = links_for_lane("run-42", 3, ["pack-a"], 1800, storage=storage, repo="acme/widgets",
                           include_startup=True, attempt=2)

    heartbeats = [key for _, key, _ in storage.signed if "heartbeat" in key]
    assert heartbeats == ["qa/widgets/run-42/lane-3/live/heartbeat/attempt-2.txt"]
    assert links.heartbeat is not None
    assert (links.heartbeat.key, links.heartbeat.max_bytes) == (heartbeats[0], HEARTBEAT_CAP)
    assert links.heartbeat.expires_s == 1800 + UPLOAD_LAUNCH_ALLOWANCE


def test_ac3_no_heartbeat_is_signed_without_attempt():
    storage = FakeStorage()

    links = links_for_lane("run-42", 3, ["pack-a"], 1800, storage=storage, repo="acme/widgets",
                           include_startup=True)

    assert links.heartbeat is None
    assert not [key for _, key, _ in storage.signed if "heartbeat" in key]


@pytest.mark.parametrize("bad", [0, -1, True, "2", 2.0])
def test_ac3_bad_attempt_raises_before_anything_is_signed(bad):
    storage = FakeStorage()

    with pytest.raises(ValueError):
        links_for_lane("run-42", 3, ["pack-a"], 1800, storage=storage, repo="acme/widgets", attempt=bad)

    assert storage.signed == []


def test_ac1_failed_and_successful_uploads_become_classed_attempts():
    record = _heartbeat(
        "1765831441 started",
        "1765831442 checkout ok",
        "1765831450 boot denied",
        "1765831460 checkpoint network",
        "1765831470 bundle too-large",
        "1765831471 result server",
        "1765831472 verdict expired",
        "1765831473 doctor-passed rejected",
        "1765831474 ready other",
    )

    heartbeat = _parse(record)

    assert heartbeat == Heartbeat(started=(1765831441,), attempts=(
        UploadAttempt(1765831442, "checkout", "ok"),
        UploadAttempt(1765831450, "boot", "denied"),
        UploadAttempt(1765831460, "checkpoint", "network"),
        UploadAttempt(1765831470, "bundle", "too-large"),
        UploadAttempt(1765831471, "result", "server"),
        UploadAttempt(1765831472, "verdict", "expired"),
        UploadAttempt(1765831473, "doctor-passed", "rejected"),
        UploadAttempt(1765831474, "ready", "other"),
    ))
    assert UPLOAD_OUTCOMES == ("ok", "expired", "denied", "too-large", "rejected", "server", "network", "other")


def test_ac1_header_only_record_is_a_heartbeat_with_no_attempts():
    assert _parse(_heartbeat()) == Heartbeat(started=(), attempts=())
    assert _parse(HEARTBEAT_HEADER.rstrip("\n").encode()) == Heartbeat(started=(), attempts=())


@pytest.mark.parametrize("record", [
    None,
    b"",
    b"\n",
    b"\xff\xfe",
    _heartbeat(header="qa-heartbeat 2 run-42 3 2\n"),
    _heartbeat(header="heartbeat run-42 3 2\n"),
    _heartbeat("1765831450 boot"),
    _heartbeat("1765831450 boot denied extra"),
    _heartbeat("1765831450 boot timeout"),
    _heartbeat("1765831450 scenario-1 ok"),
    _heartbeat("-1765831450 boot ok"),
    _heartbeat("17658314.5 boot ok"),
    _heartbeat("later boot ok"),
    _heartbeat("1765831450  boot ok"),
    _heartbeat("1765831450 boot ok "),
    _heartbeat("1765831450 BOOT ok"),
    _heartbeat("", "1765831450 boot ok"),
    _heartbeat("1765831450 boot ok") + b"\n",
    _heartbeat("1765831450 boot ok").replace(b"\n", b"\r\n"),
    _heartbeat("1765831441 started", "1765831450 boot denied", "garbage"),
])
def test_ac1_missing_or_unparseable_record_yields_nothing(record):
    assert _parse(record) is None


def test_ac3_records_over_the_byte_or_entry_cap_are_rejected_whole():
    full = _heartbeat(*[f"{1765831400 + n} checkpoint network" for n in range(HEARTBEAT_ENTRIES)])
    assert len(_parse(full).attempts) == HEARTBEAT_ENTRIES
    assert len(full) <= HEARTBEAT_CAP

    over_entries = _heartbeat(*[f"{1765831400 + n} checkpoint network" for n in range(HEARTBEAT_ENTRIES + 1)])
    assert len(over_entries) <= HEARTBEAT_CAP
    assert _parse(over_entries) is None

    oversize = HEARTBEAT_HEADER.encode() + b"1765831450 checkpoint ok\n" * 2 + b"0" * HEARTBEAT_CAP
    assert _parse(oversize) is None
    assert _parse(_heartbeat("1765831450 boot ok") + b" " * HEARTBEAT_CAP) is None


@pytest.mark.parametrize("header", [
    "qa-heartbeat 1 run-43 3 2\n",
    "qa-heartbeat 1 run-42 4 2\n",
    "qa-heartbeat 1 run-42 3 1\n",
    "qa-heartbeat 1 run-42 03 2\n",
    "qa-heartbeat 1 run-42 3 2 extra\n",
])
def test_ac3_records_naming_another_run_lane_or_attempt_are_rejected(header):
    assert _parse(_heartbeat("1765831450 boot denied", header=header)) is None


@pytest.mark.parametrize("line", [
    "1765831450 https://store.example/qa/run-42?X-Amz-Signature=abc denied",
    "1765831450 boot https://store.example/upload",
    "1765831450 /tmp/swarm-6643/boot.json denied",
    "1765831450 boot ./result.json",
    "1765831450 AKIAIOSFODNN7EXAMPLE denied",
    "1765831450 boot wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "1765831450 boot denied x-amz-signature=aeeed9bb",
    "1765831450 Bearer ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "1765831450 boot curl: (7) Failed to connect",
    "1765831450 upload failed because the bucket said no",
    "AccessDenied: Request has expired",
])
def test_ac7_lines_carrying_urls_paths_credentials_or_free_text_are_rejected(line):
    assert _parse(_heartbeat("1765831441 started", line)) is None


def test_ac7_heartbeat_link_repr_omits_url_and_form_fields():
    storage = _storage()

    link = links_for_lane("run-42", 3, [], 300, storage=storage, repo="acme/widgets", attempt=2).heartbeat

    text = repr(link)
    assert link.url and link.fields
    assert link.url not in text
    assert "https://" not in text
    for value in link.fields.values():
        if value != link.key:
            assert value not in text
