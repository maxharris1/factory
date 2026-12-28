"""Signed links for QA lanes (docs/SPEC.md section 7).

A signed link is a credential: no repr, error text or log line here ever
holds one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.parse import quote, unquote_to_bytes, urlsplit
from urllib.request import urlopen

RESULT_NAME = "result.json"
BUNDLE_NAME = "bundle.tar.gz"
PASS_OUTPUT = "pass-test-output.txt"
VERDICT_NAME = "verdict.json"
RESULT_CAP = 1024 * 1024
BUNDLE_CAP = 500 * 1024 * 1024
VERDICT_CAP = 4096
LIVE_DIR = "live/"
CHECKPOINT_IMAGE_CAP = 2 * 1024 * 1024
CHECKPOINT_NOTE_CAP = 4096
STARTUP_DIR = LIVE_DIR + "startup/"
STARTUP_RECEIPT_CAP = 512
STARTUP_PHASES = ("checkout-start", "checkout", "boot", "ready", "doctor-failed", "doctor-passed")
CHECKS_PHASE = "checks"
HEARTBEAT_DIR = LIVE_DIR + "heartbeat/"
HEARTBEAT_CAP = 1024
HEARTBEAT_ENTRIES = 16
TELEMETRY_MAX_BYTES = 512 * 1024
UPLOAD_TARGETS = STARTUP_PHASES + ("checkpoint", "verdict", "result", "bundle")
UPLOAD_OUTCOMES = ("ok", "expired", "denied", "too-large", "rejected", "server", "network", "other")
# Lane upload links live timeout + this many seconds from signing, a finite bound
# that covers launch latency because the grading deadline starts at acceptance.
# Pack downloads keep timeout.
UPLOAD_LAUNCH_ALLOWANCE = 300

_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_KEY = re.compile(r"[A-Za-z0-9._/-]+")
_ALGORITHM = "AWS4-HMAC-SHA256"
_MAX_EXPIRES = 7 * 24 * 3600
_FETCH_EXPIRES = 300
_FETCH_TIMEOUT = 60
_CHUNK = 1024 * 1024
_LIST_CAP = 16 * 1024 * 1024
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_HEADER_SIGNED = "host;x-amz-content-sha256;x-amz-date"
_EPOCH = re.compile(r"[0-9]{1,12}")


class StorageError(Exception):
    """Text is the operation, the key and an HTTP status at most."""


def check_id(value: object, what: str) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None or value in {".", ".."}:
        raise ValueError(f"{what} must match [A-Za-z0-9._-]{{1,64}} and not be . or ..")
    return value


def run_prefix(repo: str, run_id: str) -> str:
    return f"qa/{check_id(repo.split('/')[-1], 'repo name')}/{check_id(run_id, 'run_id')}/"


def lane_prefix(repo: str, run_id: str, lane: int) -> str:
    prefix = run_prefix(repo, run_id)
    if not isinstance(lane, int) or isinstance(lane, bool) or lane < 1:
        raise ValueError("lane must be a positive integer")
    return f"{prefix}lane-{lane}/"


def pack_key(pack_id: str) -> str:
    return f"packs/{check_id(pack_id, 'pack_id')}"


@dataclass(frozen=True)
class UploadLink:
    """A POST form: the lane posts `fields` then the file to `url`."""

    key: str
    max_bytes: int
    expires_s: int
    url: str = field(repr=False)
    fields: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class DownloadLink:
    key: str
    expires_s: int
    url: str = field(repr=False)


@dataclass(frozen=True)
class CheckpointLinks:
    scenario_id: str
    image: UploadLink
    note: UploadLink


@dataclass(frozen=True)
class StartupLink:
    phase: str
    link: UploadLink


@dataclass(frozen=True)
class LaneLinks:
    result: UploadLink
    bundle: UploadLink
    verdict: UploadLink
    packs: tuple[DownloadLink, ...]
    checkpoints: tuple[CheckpointLinks, ...] = ()
    startup: tuple[StartupLink, ...] = ()
    heartbeat: UploadLink | None = None
    telemetry: UploadLink | None = None


@dataclass(frozen=True)
class UploadAttempt:
    at: int
    target: str
    outcome: str


@dataclass(frozen=True)
class Heartbeat:
    started: tuple[int, ...]
    attempts: tuple[UploadAttempt, ...]


@dataclass(frozen=True)
class StoredObject:
    key: str
    modified: datetime
    etag: str = ""


class Storage(Protocol):
    def sign_upload(self, key: str, max_bytes: int, expires_s: int) -> UploadLink: ...

    def sign_upload_prefix(self, prefix: str, max_bytes: int, expires_s: int) -> UploadLink: ...

    def sign_download(self, key: str, expires_s: int) -> DownloadLink: ...

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool: ...

    def list_keys(self, prefix: str) -> list[str]: ...

    def list_objects(self, prefix: str) -> list[StoredObject]: ...

    def delete(self, key: str) -> bool: ...

    def delete_prefix(self, prefix: str) -> int: ...


def sweep(storage: Storage, repo: str, cutoff: datetime, *, dry_run: bool = False) -> list[str]:
    prefix = f"qa/{check_id(repo.split('/')[-1], 'repo name')}/"
    old = sorted(o.key for o in storage.list_objects(prefix) if o.modified < cutoff)
    if not dry_run:
        for key in old:
            storage.delete(key)
    return old


def links_for_lane(run_id: str, lane: int, pack_ids: Iterable[str], timeout: int, *,
                   storage: Storage, repo: str, scenario_ids: Iterable[str] = (),
                   include_startup: bool = False, include_checks: bool = False,
                   attempt: int | None = None, include_heartbeat: bool | None = None,
                   include_telemetry: bool = False) -> LaneLinks:
    prefix = lane_prefix(repo, run_id, lane)
    _check_expires(timeout)
    if attempt is not None and (type(attempt) is not int or attempt < 1):
        raise ValueError("attempt must be a positive integer")
    if include_heartbeat is None:
        include_heartbeat = attempt is not None
    if type(include_heartbeat) is not bool or type(include_telemetry) is not bool:
        raise ValueError("include_heartbeat and include_telemetry must be booleans")
    if attempt is None and (include_heartbeat or include_telemetry):
        raise ValueError("heartbeat and telemetry links need an attempt")
    upload = _check_expires(timeout + UPLOAD_LAUNCH_ALLOWANCE)
    packs = [pack_key(pack_id) for pack_id in pack_ids]
    try:
        scenarios = [check_id(sid, "scenario_id") for sid in scenario_ids]
    except ValueError as exc:
        raise StorageError(str(exc)) from None
    live = prefix + LIVE_DIR
    phases = (*STARTUP_PHASES, CHECKS_PHASE) if include_checks else STARTUP_PHASES
    return LaneLinks(
        result=storage.sign_upload(prefix + RESULT_NAME, RESULT_CAP, upload),
        bundle=storage.sign_upload(prefix + BUNDLE_NAME, BUNDLE_CAP, upload),
        verdict=storage.sign_upload(prefix + VERDICT_NAME, VERDICT_CAP, upload),
        packs=tuple(storage.sign_download(key, timeout) for key in packs),
        checkpoints=tuple(CheckpointLinks(
            scenario_id=sid,
            image=storage.sign_upload(f"{live}{sid}.png", CHECKPOINT_IMAGE_CAP, upload),
            note=storage.sign_upload(f"{live}{sid}.json", CHECKPOINT_NOTE_CAP, upload),
        ) for sid in scenarios),
        startup=tuple(
            StartupLink(phase, storage.sign_upload(f"{prefix}{STARTUP_DIR}{phase}.json", STARTUP_RECEIPT_CAP, upload))
            for phase in (phases if include_startup else ())
        ),
        heartbeat=storage.sign_upload(
            f"{prefix}{HEARTBEAT_DIR}attempt-{attempt}.txt", HEARTBEAT_CAP, upload) if include_heartbeat else None,
        telemetry=storage.sign_upload_prefix(
            f"{prefix}telemetry/a{attempt}/", TELEMETRY_MAX_BYTES, upload) if include_telemetry else None,
    )


def parse_heartbeat(data: bytes | None, *, run_id: str, lane: int, attempt: int) -> Heartbeat | None:
    if data is None or len(data) > HEARTBEAT_CAP:
        return None
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    lines = text.removesuffix("\n").split("\n")
    if lines[0] != f"qa-heartbeat 1 {run_id} {lane} {attempt}" or len(lines) - 1 > HEARTBEAT_ENTRIES:
        return None
    started: list[int] = []
    attempts: list[UploadAttempt] = []
    for line in lines[1:]:
        match line.split(" "):
            case [at, "started"] if _EPOCH.fullmatch(at):
                started.append(int(at))
            case [at, target, outcome] if (_EPOCH.fullmatch(at) and target in UPLOAD_TARGETS
                                           and outcome in UPLOAD_OUTCOMES):
                attempts.append(UploadAttempt(int(at), target, outcome))
            case _:
                return None
    return Heartbeat(tuple(started), tuple(attempts))


def _check_key(key: object) -> str:
    if (not isinstance(key, str) or _KEY.fullmatch(key) is None
            or ".." in key or key.startswith("/")):
        raise ValueError("storage key must match [A-Za-z0-9._/-]+, hold no .. and not start with /")
    return key


def _check_prefix(prefix: object) -> str:
    checked = _check_key(prefix)
    if not checked.endswith("/"):
        raise ValueError("prefix must end with /")
    return checked


def _check_expires(expires_s: object) -> int:
    if not isinstance(expires_s, int) or isinstance(expires_s, bool) or not 1 <= expires_s <= _MAX_EXPIRES:
        raise ValueError(f"expires_s must be an integer in 1..{_MAX_EXPIRES}")
    return expires_s


def _uri_encode(text: str | bytes, *, keep_slash: bool) -> str:
    return quote(text, safe="-_.~/" if keep_slash else "-_.~")


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _signing_key(secret: str, date: str, region: str) -> bytes:
    key = _hmac(f"AWS4{secret}".encode(), date)
    for part in (region, "s3", "aws4_request"):
        key = _hmac(key, part)
    return key


def _canonical_query(params: Mapping[str, str]) -> str:
    return "&".join(f"{_uri_encode(k, keep_slash=False)}={_uri_encode(v, keep_slash=False)}"
                    for k, v in sorted(params.items()))


def _sign(canonical: str, *, region: str, secret_key: str, amz_date: str) -> str:
    date = amz_date[:8]
    to_sign = "\n".join([_ALGORITHM, amz_date, f"{date}/{region}/s3/aws4_request",
                         hashlib.sha256(canonical.encode()).hexdigest()])
    return hmac.new(_signing_key(secret_key, date, region), to_sign.encode(),
                    hashlib.sha256).hexdigest()


def _presign_query(*, host: str, encoded_path: str, region: str, access_key: str, secret_key: str,
                   when: datetime, expires_s: int) -> str:
    amz_date = when.strftime("%Y%m%dT%H%M%SZ")
    query = _canonical_query({
        "X-Amz-Algorithm": _ALGORITHM,
        "X-Amz-Credential": f"{access_key}/{amz_date[:8]}/{region}/s3/aws4_request",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires_s),
        "X-Amz-SignedHeaders": "host",
    })
    canonical = "\n".join(["GET", encoded_path, query, f"host:{host}", "", "host", "UNSIGNED-PAYLOAD"])
    signature = _sign(canonical, region=region, secret_key=secret_key, amz_date=amz_date)
    return f"{query}&X-Amz-Signature={signature}"


def _header_signature(*, method: str, host: str, encoded_path: str, query: Mapping[str, str],
                      region: str, secret_key: str, amz_date: str, payload_sha256: str) -> str:
    canonical = "\n".join([method, encoded_path, _canonical_query(query), f"host:{host}",
                           f"x-amz-content-sha256:{payload_sha256}", f"x-amz-date:{amz_date}", "",
                           _HEADER_SIGNED, payload_sha256])
    return _sign(canonical, region=region, secret_key=secret_key, amz_date=amz_date)


def _host(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    default = {"http": 80, "https": 443}[parts.scheme]
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    # http.client leaves a default port out of the Host header, so the signed host must too.
    return host if parts.port in (None, default) else f"{host}:{parts.port}"


class S3Storage:
    """S3 or an S3-compatible store, addressed path-style, signed with SigV4."""

    def __init__(self, *, bucket: str, region: str, access_key_id: str, secret_key: str,
                 endpoint: str | None = None,
                 opener: Callable[..., Any] = urlopen,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        endpoint = (endpoint or f"https://s3.{region}.amazonaws.com").rstrip("/")
        parts = urlsplit(endpoint)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.query or parts.fragment:
            raise ValueError("endpoint must be an http or https URL")
        self.bucket = bucket
        self.region = region
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._host = _host(endpoint)
        self._encoded_bucket_path = f"{parts.path}/{_uri_encode(bucket, keep_slash=False)}"
        self._access_key_id = access_key_id
        self._secret_key = secret_key
        self._opener = opener
        self._now = now

    @classmethod
    def from_entry(cls, entry: Any, environ: Mapping[str, str] = os.environ, **kwargs: Any) -> S3Storage:
        def secret(name: str) -> str:
            value = environ.get(name)
            if not value:
                raise StorageError(f"environment variable {name} is not set")
            return value

        return cls(bucket=entry.bucket, region=entry.region, endpoint=entry.endpoint,
                   access_key_id=secret(entry.access_key_env),
                   secret_key=secret(entry.secret_key_env), **kwargs)

    def sign_upload(self, key: str, max_bytes: int, expires_s: int) -> UploadLink:
        _check_key(key)
        return self._post_form(key, {"key": key}, {"key": key}, max_bytes, expires_s)

    def sign_upload_prefix(self, prefix: str, max_bytes: int, expires_s: int) -> UploadLink:
        """The returned form has no `key` field: the uploader adds one that starts with `prefix`."""
        _check_prefix(prefix)
        return self._post_form(prefix, ["starts-with", "$key", prefix], {}, max_bytes, expires_s)

    def _post_form(self, key: str, key_condition: dict[str, str] | list[str], key_fields: dict[str, str],
                   max_bytes: int, expires_s: int) -> UploadLink:
        _check_expires(expires_s)
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 0:
            raise ValueError("max_bytes must be a non-negative integer")
        when = self._now().astimezone(timezone.utc)
        amz_date = when.strftime("%Y%m%dT%H%M%SZ")
        date = amz_date[:8]
        credential = f"{self._access_key_id}/{date}/{self.region}/s3/aws4_request"
        policy = {
            "expiration": (when + timedelta(seconds=expires_s)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "conditions": [
                {"bucket": self.bucket},
                key_condition,
                ["content-length-range", 0, max_bytes],
                {"x-amz-algorithm": _ALGORITHM},
                {"x-amz-credential": credential},
                {"x-amz-date": amz_date},
            ],
        }
        encoded = base64.b64encode(json.dumps(policy, separators=(",", ":")).encode()).decode()
        signature = hmac.new(_signing_key(self._secret_key, date, self.region), encoded.encode(),
                             hashlib.sha256).hexdigest()
        fields = {
            **key_fields,
            "policy": encoded,
            "x-amz-algorithm": _ALGORITHM,
            "x-amz-credential": credential,
            "x-amz-date": amz_date,
            "x-amz-signature": signature,
        }
        url = f"{self._origin}{self._encoded_bucket_path}"
        return UploadLink(key=key, max_bytes=max_bytes, expires_s=expires_s, url=url, fields=fields)

    def sign_download(self, key: str, expires_s: int) -> DownloadLink:
        _check_key(key)
        _check_expires(expires_s)
        path = f"{self._encoded_bucket_path}/{_uri_encode(key, keep_slash=True)}"
        query = _presign_query(host=self._host,
                               encoded_path=_uri_encode(unquote_to_bytes(path), keep_slash=True),
                               region=self.region,
                               access_key=self._access_key_id, secret_key=self._secret_key,
                               when=self._now().astimezone(timezone.utc), expires_s=expires_s)
        url = f"{self._origin}{path}?{query}"
        return DownloadLink(key=key, expires_s=expires_s, url=url)

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        url = self.sign_download(key, _FETCH_EXPIRES).url
        dest = Path(dest)
        partial = dest.with_name(f".{dest.name}.partial")
        total = 0
        failure: int | str | None = None
        try:
            with self._opener(url, timeout=_FETCH_TIMEOUT) as response, open(partial, "wb") as out:
                while chunk := response.read(min(_CHUNK, max_bytes + 1 - total)):
                    total += len(chunk)
                    if total > max_bytes:
                        failure = f"more than {max_bytes} bytes"
                        break
                    out.write(chunk)
                # A bounded read() ends quietly when the connection drops early.
                if failure is None and getattr(response, "length", None):
                    failure = "body shorter than its Content-Length"
        except HTTPError as err:
            failure = err.code
            err.close()
        except (OSError, HTTPException):
            failure = "failed"
        # The handlers only record what happened: an exception raised inside
        # them would chain the original, whose text holds the signed URL.
        if failure is None:
            os.replace(partial, dest)
            return True
        partial.unlink(missing_ok=True)
        if failure == 404:
            return False
        raise StorageError(f"fetch {key}: HTTP {failure}" if isinstance(failure, int)
                           else f"fetch {key}: {failure}")

    def list_keys(self, prefix: str) -> list[str]:
        return [o.key for o in self.list_objects(prefix)]

    def list_objects(self, prefix: str) -> list[StoredObject]:
        objects: list[StoredObject] = []
        query = {"list-type": "2", "prefix": prefix}
        while True:
            body = self._send("GET", self._encoded_bucket_path, query, f"list {prefix}")
            if body is None:
                raise StorageError(f"list {prefix}: HTTP 404")
            try:
                root = ET.fromstring(body)
            except ET.ParseError:
                root = None
            if root is None or root.tag.rpartition("}")[2] != "ListBucketResult":
                raise StorageError(f"list {prefix}: bad response")
            # GCS answers in its own XML namespaces, so tags match by local name.
            for node in root.iterfind("{*}Contents"):
                try:
                    modified = datetime.fromisoformat(
                        (node.findtext("{*}LastModified") or "").replace("Z", "+00:00"))
                except ValueError:
                    modified = None
                if modified is None or modified.tzinfo is None:
                    raise StorageError(f"list {prefix}: bad response")
                etag = (node.findtext("{*}ETag") or "").strip()
                objects.append(StoredObject(node.findtext("{*}Key") or "", modified, etag))
            token = root.findtext("{*}NextContinuationToken")
            if root.findtext("{*}IsTruncated") != "true" or not token:
                return objects
            query = {**query, "continuation-token": token}

    def delete_prefix(self, prefix: str) -> int:
        _check_prefix(prefix)
        return sum(self.delete(key) for key in self.list_keys(prefix))

    def delete(self, key: str) -> bool:
        path = f"{self._encoded_bucket_path}/{_uri_encode(key, keep_slash=True)}"
        return self._send("DELETE", path, {}, f"delete {key}") is not None

    def _send(self, method: str, path: str, query: Mapping[str, str], what: str) -> bytes | None:
        amz_date = self._now().astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        signature = _header_signature(
            method=method, host=self._host,
            encoded_path=_uri_encode(unquote_to_bytes(path), keep_slash=True), query=query,
            region=self.region, secret_key=self._secret_key, amz_date=amz_date,
            payload_sha256=_EMPTY_SHA256)
        credential = f"{self._access_key_id}/{amz_date[:8]}/{self.region}/s3/aws4_request"
        headers = {
            "Host": self._host,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": _EMPTY_SHA256,
            "Authorization": (f"{_ALGORITHM} Credential={credential}, SignedHeaders={_HEADER_SIGNED}, "
                              f"Signature={signature}"),
        }
        url = f"{self._origin}{path}" + (f"?{_canonical_query(query)}" if query else "")
        body = b""
        failure: int | str | None = None
        try:
            with self._opener(urllib.request.Request(url, method=method, headers=headers),
                              timeout=_FETCH_TIMEOUT) as response:
                body = response.read(_LIST_CAP)
        except HTTPError as err:
            failure = err.code
            err.close()
        except (OSError, HTTPException):
            failure = "failed"
        # Raised outside the handlers: a chained HTTPError would carry the URL.
        if failure == 404:
            return None
        if failure is not None:
            raise StorageError(f"{what}: HTTP {failure}" if isinstance(failure, int) else f"{what}: {failure}")
        return body
