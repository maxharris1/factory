"""Which declared builder evidence is still missing at the current revision.

Completeness is a record count, never a verdict: review and QA still decide
whether the product is correct.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from lib.evidence.receipt import read_record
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


@dataclass(frozen=True)
class ReadyEvidence:
    required: tuple[str, ...]
    present: tuple[str, ...]
    missing: tuple[str, ...]
    excluded: tuple[Exclusion, ...]

    @property
    def complete(self) -> bool:
        return not self.missing


def _exclusion(item: RequiredReceipt, owner: str) -> Exclusion | None:
    if owner == "qa":
        return Exclusion(item.id, "qa-owned")
    if item.use == "illustrative":
        return Exclusion(item.id, "illustrative")
    if item.surface == "backend":
        return Exclusion(item.id, "backend-only")
    return None


def _counted_id(
    entry: object, required: Mapping[str, RequiredReceipt], snapshot: IntentSnapshot, head: str, now: int
) -> str | None:
    if not isinstance(entry, Mapping):
        return None
    receipt_id, record = entry.get("receipt_id"), entry.get("receipt")
    if not isinstance(receipt_id, str) or receipt_id not in required or not isinstance(record, Mapping):
        return None
    try:
        receipt = read_record(record)
    except ValueError:
        return None
    item = required[receipt_id]
    bound = (
        receipt.issue_key == snapshot.issue_key
        and receipt.requirement_id == item.requirement_id
        and receipt.kind == item.kind
        and receipt.tested_head == head
        and receipt.intent_revision == snapshot.revision
        and (receipt.expires_at is None or now < receipt.expires_at)
    )
    return receipt_id if bound else None


def check(
    declared: Sequence[RequiredReceipt],
    manifest: Iterable[object],
    *,
    snapshot: IntentSnapshot,
    head: str,
    now: int,
) -> ReadyEvidence:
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
    present = {i for entry in manifest if (i := _counted_id(entry, required, snapshot, head, now))}
    return ReadyEvidence(
        required=tuple(sorted(required)),
        present=tuple(sorted(present)),
        missing=tuple(sorted(required.keys() - present)),
        excluded=tuple(sorted(excluded, key=lambda e: e.receipt_id)),
    )


def report(result: ReadyEvidence) -> str:
    lines = [f"Required builder evidence: {len(result.present)} of {len(result.required)} present."]
    if result.missing:
        lines.append("Missing: " + ", ".join(result.missing))
    if result.excluded:
        lines.append("Excluded: " + ", ".join(f"{e.receipt_id} ({e.reason})" for e in result.excluded))
    lines.append(CORRECTNESS)
    return "\n".join(lines)
