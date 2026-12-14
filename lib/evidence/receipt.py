from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Literal

from lib.intent_snapshot import IntentSnapshot, Requirement
from lib.redact import redact

VERSION = 1
_RUN_ID = re.compile(r"[0-9a-f]{32}")
Status = Literal["verified", "wrong-revision", "wrong-criterion", "expired", "absent", "digest-mismatch"]


def _check_summary(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("receipt metadata must be a nonempty line")
    if "//" in value or re.search(r"[?&]\S*=", value) or redact(value) != value:
        raise ValueError("receipt metadata must omit links and credentials")


def _check_object_key(key: str) -> None:
    if not isinstance(key, str) or ".." in key or not re.fullmatch(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", key):
        raise ValueError("expected a relative storage object key")
    for part in key.split("/"):
        if part == "." or (not _RUN_ID.fullmatch(part) and redact(part) != part):
            raise ValueError("invalid storage object key component")


@dataclass(frozen=True)
class EvidenceReceipt:
    issue_key: str
    intent_revision: str
    requirement_id: str
    tested_head: str
    claim: str
    observation: str
    environment: str
    kind: Literal["test-result", "screenshot"]
    object_key: str
    sha256: str
    expires_at: int | None

    def __post_init__(self) -> None:
        for value in (self.issue_key, self.claim, self.observation, self.environment):
            _check_summary(value)
        _check_object_key(self.object_key)
        for value, pattern in (
            (self.intent_revision, r"[0-9a-f]{16}"),
            (self.requirement_id, r"req-[0-9a-f]{12}(?:-[0-9]+)?"),
            (self.tested_head, r"[0-9a-f]{40}"),
            (self.sha256, r"[0-9a-f]{64}"),
        ):
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError("invalid receipt identity or digest")
        if self.kind not in ("test-result", "screenshot"):
            raise ValueError("unknown evidence kind")
        if self.expires_at is not None and type(self.expires_at) is not int:
            raise ValueError("object expiry must be in Unix seconds")


def to_record(receipt: EvidenceReceipt) -> dict[str, object]:
    if type(receipt) is not EvidenceReceipt:
        raise TypeError("expected an evidence receipt")
    return {"version": VERSION, **asdict(receipt)}


def read_record(record: Mapping[str, object]) -> EvidenceReceipt:
    fields = dict(record)
    version = fields.pop("version", None)
    if type(version) is not int or version != VERSION:
        raise ValueError("unsupported evidence receipt version")
    try:
        return EvidenceReceipt(**fields)
    except TypeError:
        raise ValueError("invalid evidence receipt fields") from None


@dataclass(frozen=True)
class Verification:
    status: Status
    requirement: Requirement | None = None
    receipt: EvidenceReceipt | None = None


def verify(
    receipt: EvidenceReceipt | None,
    *,
    snapshot: IntentSnapshot,
    head: str,
    fetch: Callable[[str], bytes | None],
    now: int,
) -> Verification:
    if receipt is None:
        return Verification("absent")
    if receipt.tested_head != head or receipt.intent_revision != snapshot.revision:
        return Verification("wrong-revision")
    requirement = next((r for r in snapshot.requirements if r.id == receipt.requirement_id), None)
    if receipt.issue_key != snapshot.issue_key or requirement is None:
        return Verification("wrong-criterion")
    if receipt.expires_at is not None and now >= receipt.expires_at:
        return Verification("expired")
    content = fetch(receipt.object_key)
    if content is None:
        return Verification("absent")
    if hashlib.sha256(content).hexdigest() != receipt.sha256:
        return Verification("digest-mismatch")
    return Verification("verified", requirement, receipt)
