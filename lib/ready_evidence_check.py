"""Which declared builder evidence is still missing at the current revision.

Completeness is a record count, never a verdict: review and QA still decide
whether the product is correct.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from lib.evidence.receipt import EvidenceReceipt, read_record
from lib.intent_snapshot import IntentSnapshot

CORRECTNESS = "Complete builder evidence does not establish product correctness; review and QA still decide."


@dataclass(frozen=True)
class RequiredReceipt:
    id: str
    requirement_id: str
    kind: Literal["screenshot", "test-result"]
    use: Literal["proof", "illustrative"]
    surface: Literal["visual", "backend"]


@dataclass(frozen=True)
class Exclusion:
    receipt_id: str
    reason: Literal["qa-owned", "illustrative", "backend-only"]


Reason = Literal["stale", "unreadable", "duplicate", "foreign"]


@dataclass(frozen=True)
class Rejection:
    entry: int
    receipt_id: str | None
    reason: Reason


@dataclass(frozen=True)
class ReadyEvidence:
    required: tuple[str, ...]
    present: tuple[str, ...]
    missing: tuple[str, ...]
    unknown: tuple[str, ...]
    rejected: tuple[Rejection, ...]
    excluded: tuple[Exclusion, ...]

    @property
    def complete(self) -> bool:
        return not self.missing and not self.unknown


def _exclusion(item: RequiredReceipt, owner: str) -> Exclusion | None:
    if owner == "qa":
        return Exclusion(item.id, "qa-owned")
    if item.use == "illustrative":
        return Exclusion(item.id, "illustrative")
    if item.surface == "backend":
        return Exclusion(item.id, "backend-only")
    return None


def _classify(
    entry: Mapping[str, object], item: RequiredReceipt | None, snapshot: IntentSnapshot, head: str, now: int
) -> Reason | EvidenceReceipt:
    record = entry.get("receipt")
    if not isinstance(record, Mapping):
        return "unreadable"
    try:
        receipt = read_record(record)
    except ValueError:
        return "unreadable"
    if item is None or (receipt.issue_key, receipt.requirement_id, receipt.kind) != (
        snapshot.issue_key,
        item.requirement_id,
        item.kind,
    ):
        return "foreign"
    if (
        receipt.tested_head != head
        or receipt.intent_revision != snapshot.revision
        or (receipt.expires_at is not None and now >= receipt.expires_at)
    ):
        return "stale"
    return receipt


def _identities(receipt_id: str, receipt: EvidenceReceipt) -> tuple[tuple[str, str], ...]:
    return ("id", receipt_id), ("object", receipt.object_key), ("digest", receipt.sha256)


def _rejection_text(rejection: Rejection) -> str:
    label = f"entry {rejection.entry}" + (f" {rejection.receipt_id}" if rejection.receipt_id else "")
    return f"{label} ({rejection.reason})"


def check(
    declared: Sequence[RequiredReceipt],
    manifest: Iterable[object],
    *,
    snapshot: IntentSnapshot,
    head: str,
    stored: Mapping[str, str] | None,
    now: int,
) -> ReadyEvidence:
    """`stored` maps each listed object key to its sha256; None means the listing is unavailable."""
    owners = {r.id: r.owner for r in snapshot.requirements}
    if len({item.id for item in declared}) != len(declared):
        raise ValueError("declared receipt ids must be unique")
    required: dict[str, RequiredReceipt] = {}
    excluded = []
    for item in declared:
        if item.requirement_id not in owners:
            raise ValueError(f"declared receipt {item.id} names a requirement outside the snapshot")
        exclusion = _exclusion(item, owners[item.requirement_id])
        if exclusion is None:
            required[item.id] = item
        else:
            excluded.append(exclusion)
    ignored = {e.receipt_id for e in excluded}
    rejected = []
    survivors: list[tuple[int, str, EvidenceReceipt]] = []
    for position, entry in enumerate(manifest, start=1):
        if not isinstance(entry, Mapping) or not isinstance(receipt_id := entry.get("receipt_id"), str):
            rejected.append(Rejection(position, None, "unreadable"))
            continue
        if receipt_id in ignored:
            continue
        outcome = _classify(entry, required.get(receipt_id), snapshot, head, now)
        if isinstance(outcome, EvidenceReceipt):
            survivors.append((position, receipt_id, outcome))
        else:
            rejected.append(Rejection(position, receipt_id if receipt_id in required else None, outcome))
    uses = Counter(key for _, receipt_id, receipt in survivors for key in _identities(receipt_id, receipt))
    present, unknown = set(), set()
    for position, receipt_id, receipt in survivors:
        if any(uses[key] > 1 for key in _identities(receipt_id, receipt)):
            rejected.append(Rejection(position, receipt_id, "duplicate"))
        elif stored is None or receipt.object_key not in stored:
            unknown.add(receipt_id)
        elif stored[receipt.object_key] != receipt.sha256:
            rejected.append(Rejection(position, receipt_id, "unreadable"))
        else:
            present.add(receipt_id)
    return ReadyEvidence(
        required=tuple(sorted(required)),
        present=tuple(sorted(present)),
        missing=tuple(sorted(required.keys() - present - unknown)),
        unknown=tuple(sorted(unknown)),
        rejected=tuple(sorted(rejected, key=lambda r: r.entry)),
        excluded=tuple(sorted(excluded, key=lambda e: e.receipt_id)),
    )


def report(result: ReadyEvidence) -> str:
    lines = [f"Required builder evidence: {len(result.present)} of {len(result.required)} present."]
    if result.missing:
        lines.append("Missing: " + ", ".join(result.missing))
    if result.unknown:
        lines.append("Unknown: " + ", ".join(result.unknown))
    if result.rejected:
        lines.append("Rejected: " + ", ".join(map(_rejection_text, result.rejected)))
    if result.excluded:
        lines.append("Excluded: " + ", ".join(f"{e.receipt_id} ({e.reason})" for e in result.excluded))
    lines.append(CORRECTNESS)
    return "\n".join(lines)
