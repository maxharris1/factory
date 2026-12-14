from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Slice:
    id: str
    ticket: str


@dataclass(frozen=True)
class DesignAsset:
    id: str
    path: str
    version: str


@dataclass(frozen=True)
class ProofMethod:
    id: str
    method: str


@dataclass(frozen=True)
class Exclusion:
    id: str
    text: str
    source: str


@dataclass(frozen=True)
class Outcome:
    id: str
    text: str
    source: str
    owner_id: str
    proof_ids: tuple[str, ...]
    asset_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "proof_ids", tuple(sorted(self.proof_ids)))
        object.__setattr__(self, "asset_ids", tuple(sorted(self.asset_ids)))


@dataclass(frozen=True)
class ScopeDecision:
    outcome_id: str
    reason: str
    source: str


def _required(**fields: str) -> None:
    for name, value in fields.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be nonempty")


def _unique(ids: tuple[str, ...]) -> set[str]:
    seen: set[str] = set()
    for key in ids:
        _required(id=key)
        if key != key.strip():
            raise ValueError(f"invalid id {key!r}")
        if key in seen:
            raise ValueError(f"duplicate id {key}")
        seen.add(key)
    return seen


_RECORDS = ("slices", "outcomes", "proof_methods", "exclusions", "design_assets")


@dataclass(frozen=True)
class Initiative:
    id: str
    version: int
    slices: tuple[Slice, ...]
    outcomes: tuple[Outcome, ...]
    proof_methods: tuple[ProofMethod, ...]
    exclusions: tuple[Exclusion, ...] = ()
    design_assets: tuple[DesignAsset, ...] = ()
    suggestions: tuple[str, ...] = ()
    removals: tuple[ScopeDecision, ...] = ()

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version < 1:
            raise ValueError("version must be a positive integer")
        for name in (*_RECORDS, "suggestions", "removals"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        ids = (item.id for name in _RECORDS for item in getattr(self, name))
        _unique((self.id, *ids, *(item.outcome_id for item in self.removals)))
        for item in self.slices:
            _required(ticket=item.ticket)
        for asset in self.design_assets:
            _required(path=asset.path, version=asset.version)
        for proof in self.proof_methods:
            _required(method=proof.method)
        for exclusion in self.exclusions:
            _required(text=exclusion.text, source=exclusion.source)
        for decision in self.removals:
            _required(reason=decision.reason, source=decision.source)

        owners = {item.id for item in self.slices}
        proofs = {item.id for item in self.proof_methods}
        assets = {item.id for item in self.design_assets}
        for outcome in self.outcomes:
            _required(text=outcome.text, source=outcome.source)
            if outcome.owner_id not in owners:
                raise ValueError(f"{outcome.id} has unknown owner {outcome.owner_id}")
            if not outcome.proof_ids:
                raise ValueError(f"{outcome.id} needs a proof method")
            if unknown := _unique(outcome.proof_ids) - proofs:
                raise ValueError(f"{outcome.id} has unknown proofs {sorted(unknown)}")
            if unknown := _unique(outcome.asset_ids) - assets:
                raise ValueError(f"{outcome.id} has unknown assets {sorted(unknown)}")

    @property
    def intent_digest(self) -> str:
        intent = asdict(self)
        del intent["suggestions"], intent["version"]
        for field in _RECORDS:
            intent[field] = sorted(intent[field], key=lambda item: item["id"])
        intent["removals"] = sorted(intent["removals"], key=lambda item: item["outcome_id"])
        encoded = json.dumps(intent, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


def validate_revision(previous: Initiative, proposed: Initiative) -> None:
    """A changed proof method needs a new ID. To change an asset's path under
    the same ID, pin the new source revision in DesignAsset.version.

    To replace an outcome (including its required links) or an exclusion, give
    the replacement a fresh ID and cite its source. Record the retired ID in
    ScopeDecision.outcome_id and carry that decision forward.
    """
    if previous.id != proposed.id or proposed.version <= previous.version:
        raise ValueError("expected a newer version of the same initiative")

    proofs = {proof.id: proof for proof in proposed.proof_methods}
    for proof in previous.proof_methods:
        if proof.id in proofs and proofs[proof.id] != proof:
            raise ValueError(f"cannot replace proof method {proof.id} in place")

    assets = {(asset.id, asset.version): asset for asset in proposed.design_assets}
    for asset in previous.design_assets:
        pin = (asset.id, asset.version)
        if pin in assets and assets[pin] != asset:
            raise ValueError(f"cannot replace asset {asset.id} at version {asset.version}")

    decisions = {item.outcome_id: item for item in proposed.removals}
    for decision in previous.removals:
        if decisions.pop(decision.outcome_id, None) != decision:
            raise ValueError(f"cannot undo scope decision for {decision.outcome_id}")

    def require_scope_decision(record_id: str) -> None:
        if decisions.pop(record_id, None) is None:
            raise ValueError(f"removing {record_id} requires a sourced scope decision")

    exclusions = {item.id: item for item in proposed.exclusions}
    for exclusion in previous.exclusions:
        if exclusion.id not in exclusions:
            require_scope_decision(exclusion.id)
        elif exclusions[exclusion.id] != exclusion:
            raise ValueError(f"cannot replace exclusion {exclusion.id} in place")

    current = {item.id: item for item in proposed.outcomes}
    for old in previous.outcomes:
        if old.id not in current:
            require_scope_decision(old.id)
            continue
        new = current[old.id]
        if (
            old.text != new.text
            or set(old.proof_ids).difference(new.proof_ids)
            or set(old.asset_ids).difference(new.asset_ids)
        ):
            raise ValueError(f"cannot replace obligation {old.id} in place")
    if decisions:
        raise ValueError(f"scope decisions for unknown outcomes or exclusions {sorted(decisions)}")
