from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from lib.qa_storage import UploadLink
from lib.redact import SECRET_NAME

BATCH_VERSION = 1
BATCH_MAX_BYTES = 512 * 1024
BATCH_MAX_EVENTS = 4096
SUPPORTED_HARNESSES = frozenset({"claude", "cursor"})
BATCH_SOURCES = frozenset({"transcript", "transcript+hooks", "missing"})

_SEGMENT = r"(?:[A-Za-z0-9._-]+/)"
_BATCH_KEY = re.compile(rf"({_SEGMENT}*telemetry/a([1-9][0-9]*)/)" r"([0-9]{10})-([0-9]{10})\.jsonl")


def _positive(value: object) -> bool:
    return type(value) is int and value >= 1


def telemetry_prefix(artifact_prefix: str, attempt: int) -> str:
    if not _positive(attempt) or ".." in artifact_prefix or not re.fullmatch(_SEGMENT + "+", artifact_prefix):
        raise ValueError("invalid artifact prefix or attempt")
    return f"{artifact_prefix}telemetry/a{attempt}/"


def batch_key(prefix: str, first_seq: int, last_seq: int) -> str:
    if type(first_seq) is not int or type(last_seq) is not int or not 0 <= first_seq <= last_seq < 10**10:
        raise ValueError("invalid batch sequence range")
    return f"{prefix}{first_seq:010d}-{last_seq:010d}.jsonl"


def parse_batch_key(key: str, *, expected_prefix: str | None = None) -> tuple[int, int, int] | None:
    match = _BATCH_KEY.fullmatch(key)
    if not match or ".." in key or (expected_prefix is not None and match[1] != expected_prefix):
        return None
    try:
        attempt, first, last = map(int, match.groups()[1:])
    except ValueError:
        return None
    return (attempt, first, last) if first <= last else None


@dataclass(frozen=True)
class BatchHeader:
    v: int
    job_id: str
    attempt: int
    harness: str
    source: str
    batch: int
    first_seq: int
    last_seq: int
    final: bool
    model: str | None = field(default=None, repr=False)
    dropped: int = 0


@dataclass(frozen=True)
class BatchEvent:
    seq: int
    event: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class ParsedBatch:
    key: str
    header: BatchHeader
    events: tuple[BatchEvent, ...]


@dataclass(frozen=True)
class BatchRefusal:
    key: str = field(repr=False)
    reason: str


def _validate_json(value: Any, depth: int = 0) -> None:
    if depth > 128:
        raise ValueError("excessive nesting")
    if isinstance(value, dict):
        for name, item in value.items():
            name.encode()
            _validate_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1)
    elif isinstance(value, str):
        value.encode()
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("nonfinite number")


def _valid_header(h: BatchHeader) -> bool:
    return (
        type(h.v) is int and h.v == BATCH_VERSION
        and isinstance(h.job_id, str) and _positive(h.attempt)
        and isinstance(h.harness, str) and h.harness in SUPPORTED_HARNESSES
        and isinstance(h.source, str) and h.source in BATCH_SOURCES
        and _positive(h.batch)
        and type(h.first_seq) is int and type(h.last_seq) is int and 0 <= h.first_seq <= h.last_seq
        and isinstance(h.final, bool)
        and (h.model is None or isinstance(h.model, str) and 0 < len(h.model) <= 128)
        and type(h.dropped) is int and h.dropped >= 0
    )


def parse_batch(
    key: str, raw: bytes, *, expected_job_id: str, expected_attempt: int,
    expected_harness: str | None = None, expected_prefix: str | None = None, max_bytes: int = BATCH_MAX_BYTES,
) -> ParsedBatch | BatchRefusal:
    if len(raw) > max_bytes:
        return BatchRefusal(key, "batch_too_large")
    if not raw:
        return BatchRefusal(key, "empty_payload")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return BatchRefusal(key, "invalid_utf8")

    parts = parse_batch_key(key, expected_prefix=expected_prefix)
    if parts is None:
        return BatchRefusal(key, "invalid_key")
    attempt, first, last = parts
    if not _positive(expected_attempt) or attempt != expected_attempt:
        return BatchRefusal(key, "key_attempt_mismatch")

    head, *lines = text.removesuffix("\n").split("\n", BATCH_MAX_EVENTS + 1)
    if not head.strip() or any(not line.strip() for line in lines):
        return BatchRefusal(key, "invalid_header")
    try:
        header = BatchHeader(**json.loads(head))
        _validate_json(header.model)
    except (ValueError, TypeError, RecursionError):
        return BatchRefusal(key, "invalid_header")
    if not _valid_header(header):
        return BatchRefusal(key, "invalid_header")
    if header.job_id != expected_job_id:
        return BatchRefusal(key, "job_id_mismatch")
    if header.attempt != expected_attempt:
        return BatchRefusal(key, "attempt_mismatch")
    if expected_harness is not None and header.harness != expected_harness:
        return BatchRefusal(key, "harness_mismatch")
    if (first, last) != (header.first_seq, header.last_seq):
        return BatchRefusal(key, "key_seq_mismatch")
    if len(lines) > BATCH_MAX_EVENTS:
        return BatchRefusal(key, "too_many_events")

    events = []
    for seq, line in enumerate(lines, first):
        try:
            item = BatchEvent(**json.loads(line))
            _validate_json(item.event)
        except (ValueError, TypeError, RecursionError):
            return BatchRefusal(key, "invalid_event")
        if not _positive(item.seq) or not isinstance(item.event, dict):
            return BatchRefusal(key, "invalid_event")
        if item.seq != seq:
            return BatchRefusal(key, "header_seq_mismatch")
        events.append(item)
    if events and events[-1].seq != last:
        return BatchRefusal(key, "header_seq_mismatch")
    if not events and (first or last or not (header.final or header.source == "missing")):
        return BatchRefusal(key, "header_seq_mismatch")
    return ParsedBatch(key, header, tuple(events))


@dataclass(frozen=True)
class FinalDrain:
    events: tuple[BatchEvent, ...]
    skipped: tuple[tuple[int, int], ...]


class SeqBuffer:
    def __init__(self) -> None:
        self.next_seq = 1
        self._pending: dict[int, BatchEvent] = {}

    def push(self, events: Iterable[BatchEvent]) -> list[BatchEvent]:
        for item in events:
            if not _positive(item.seq):
                raise ValueError("invalid event sequence")
            if item.seq >= self.next_seq:
                self._pending.setdefault(item.seq, item)
        ready = []
        while self.next_seq in self._pending:
            ready.append(self._pending.pop(self.next_seq))
            self.next_seq += 1
        return ready

    def drain_final(self) -> FinalDrain:
        skipped = []
        events = []
        for seq in sorted(self._pending):
            if self.next_seq < seq:
                skipped.append((self.next_seq, seq - 1))
            events.append(self._pending.pop(seq))
            self.next_seq = seq + 1
        return FinalDrain(tuple(events), tuple(skipped))


MIN_LEARNED_VALUE_LEN = 8
SENSITIVE_FORM_FIELDS = frozenset({
    "policy", "x-amz-signature", "x-amz-credential", "x-amz-security-token", "signature", "awsaccesskeyid",
})
_SECRET_NAME = re.compile(SECRET_NAME, re.IGNORECASE)
_FORM_ASSIGNMENT = re.compile(
    r"""(?i)\b((?:x-amz-(?:signature|credential|security-token)|awsaccesskeyid|signature)(?:\\?["'])?\s*[:=]\s*"""
    r"""|policy(?:\s*=\s*|\\?["']\s*:\s*))"""
    r"""(?:\\"[^"\n]*"?|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?|(?:\[redacted\]|[^\s'"&,;}\])])+)"""
)


class CloudEventScrubber:
    def __init__(self) -> None:
        self._values: list[str] = []

    def learn_upload_link(self, link: UploadLink) -> None:
        self.learn_form(link.url, link.fields)

    def learn_form(self, url: str, fields: Mapping[str, str]) -> None:
        secrets = {url}
        for name, value in fields.items():
            name = name.lower()
            if name in {"key", "x-amz-algorithm", "x-amz-date"}:
                continue
            if name in SENSITIVE_FORM_FIELDS or _SECRET_NAME.fullmatch(name):
                secrets.add(value)
            if name == "x-amz-credential":
                secrets.add(value.partition("/")[0])
        values = set(self._values)
        for secret in secrets:
            if len(secret) >= MIN_LEARNED_VALUE_LEN:
                values.update((secret, quote(secret, safe=""), quote(secret), secret.replace("/", r"\/")))
        self._values = sorted(values, key=lambda s: (-len(s), s))

    def learned_env(self) -> dict[str, str]:
        return {f"CLOUD_FORM_SECRET_{i}": value for i, value in enumerate(self._values)}

    def scrub_text(self, text: str) -> str:
        for value in self._values:
            text = text.replace(value, "[redacted]")
        return _FORM_ASSIGNMENT.sub(r"\1[redacted]", text)

    def scrub_event(self, event: dict[str, Any]) -> dict[str, Any]:
        def scrub(value: Any) -> Any:
            if isinstance(value, str):
                return self.scrub_text(value)
            if isinstance(value, dict):
                return {
                    k: "[redacted]" if isinstance(v, str) and k.lower() in SENSITIVE_FORM_FIELDS else scrub(v)
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [scrub(item) for item in value]
            return value

        return scrub(event)
