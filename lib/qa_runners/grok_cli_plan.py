from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from lib.qa_runners import Lane
from lib.qa_trial_profiles import ALIAS, PIN, PROVIDER_DEFAULT, environment_fingerprint
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS

__all__ = [
    "Gate",
    "LISTING_ROW_KEYS",
    "LaunchPlan",
    "LaunchTarget",
    "PROOF_KEYS",
    "PROVIDER",
    "PinRequest",
    "Refusal",
    "SUPPORTED_CLI_PARAMS",
    "parse_proof_json",
    "plan",
]

PROVIDER = "grok-cli"
PROOF_KEYS: frozenset[str] = frozenset(
    {
        "account",
        "observed_at",
        "personal",
        "cloud_eligible",
        "substitution_blocked",
        "paid_credits_blocked",
        "topups_blocked",
        "overages_blocked",
        "listing",
    }
)
LISTING_ROW_KEYS: frozenset[str] = frozenset({"model", "kind", "available", "included", "efforts", "speeds"})
SUPPORTED_CLI_PARAMS: frozenset[str] = frozenset({"effort", "speed"})

_VALID_KINDS: frozenset[str] = frozenset({PIN, ALIAS, PROVIDER_DEFAULT})
_AUTO_SEGMENTS: frozenset[str] = frozenset({"auto", "default", "latest"})
_GROK_PIN_RE = re.compile(r"\Agrok-[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_PARAM_VALUE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_PROTECTION_GATES: tuple[tuple[str, str], ...] = (
    ("personal", "not-personal"),
    ("cloud_eligible", "cloud-ineligible"),
    ("substitution_blocked", "substitution-risk"),
    ("paid_credits_blocked", "spend-unprotected"),
    ("topups_blocked", "spend-unprotected"),
    ("overages_blocked", "spend-unprotected"),
)


@dataclass(frozen=True)
class PinRequest:
    model: str | None
    effort: str | None = None
    speed: str | None = None


@dataclass(frozen=True)
class LaunchTarget:
    lane_id: str
    brief: str = field(repr=False)
    repo: str
    base_ref: str
    account: str
    environment_name: str
    approved: frozenset[str]
    cli_params: frozenset[str] = frozenset()


@dataclass(frozen=True)
class LaunchPlan:
    lane: Lane
    account: str
    observed_at: int
    environment_fingerprint: str


@dataclass(frozen=True)
class Refusal:
    code: str
    field: str | None = None


Gate = Callable[[LaunchPlan], Refusal | None]


class _DuplicateKeyError(ValueError):
    pass


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError("duplicate key")
        result[key] = value
    return result


def parse_proof_json(raw: str) -> dict[str, object] | Refusal:
    if not isinstance(raw, str):
        return Refusal("invalid-proof", "proof")
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique)
    except _DuplicateKeyError:
        return Refusal("contradictory", "proof")
    except (ValueError, RecursionError):
        return Refusal("invalid-proof", "proof")
    if not isinstance(parsed, dict):
        return Refusal("invalid-proof", "proof")
    return parsed


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_param_values(value: object) -> bool:
    return isinstance(value, (list, tuple)) and all(
        isinstance(item, str) and bool(_PARAM_VALUE_RE.fullmatch(item)) for item in value
    )


def _target_issue(target: object) -> Refusal | None:
    if not isinstance(target, LaunchTarget):
        return Refusal("invalid-target", "target")
    for name in ("lane_id", "brief", "repo", "base_ref", "account", "environment_name"):
        if not _non_empty_str(getattr(target, name)):
            return Refusal("invalid-target", name)
    if not isinstance(target.approved, (frozenset, set)) or not all(
        isinstance(item, str) for item in target.approved
    ):
        return Refusal("invalid-target", "approved")
    if not isinstance(target.cli_params, (frozenset, set)) or not (
        target.cli_params <= SUPPORTED_CLI_PARAMS
    ):
        return Refusal("invalid-target", "cli_params")
    return None


@dataclass(frozen=True)
class _ListingRow:
    model: str
    kind: str
    available: bool
    included: bool
    efforts: frozenset[str]
    speeds: frozenset[str]


@dataclass(frozen=True)
class _ValidatedProof:
    observed_at: int
    listing_by_name: dict[str, _ListingRow]


def _parse_listing_row(row: object) -> _ListingRow | None:
    if not isinstance(row, Mapping) or set(row) != LISTING_ROW_KEYS:
        return None
    model = row["model"]
    kind = row["kind"]
    available = row["available"]
    included = row["included"]
    efforts = row["efforts"]
    speeds = row["speeds"]
    if not (
        _non_empty_str(model)
        and isinstance(kind, str)
        and kind in _VALID_KINDS
        and type(available) is bool
        and type(included) is bool
        and _valid_param_values(efforts)
        and _valid_param_values(speeds)
    ):
        return None
    return _ListingRow(
        model=model,
        kind=kind,
        available=available,
        included=included,
        efforts=frozenset(efforts),
        speeds=frozenset(speeds),
    )


def _proof_issue(
    proof: object,
    target: LaunchTarget,
    now: int | float,
) -> _ValidatedProof | Refusal:
    if type(now) not in (int, float) or not math.isfinite(now):
        return Refusal("invalid-proof", "now")
    if not isinstance(proof, Mapping) or not proof:
        return Refusal("invalid-proof", "proof")
    if set(proof) - PROOF_KEYS:
        return Refusal("invalid-proof", "proof")
    if "account" not in proof or not _non_empty_str(proof["account"]):
        return Refusal("invalid-proof", "account")
    if "observed_at" not in proof:
        return Refusal("invalid-proof", "observed_at")
    listing = proof.get("listing")
    if "listing" not in proof or not isinstance(listing, (list, tuple)):
        return Refusal("invalid-proof", "listing")
    parsed_rows: list[_ListingRow] = []
    for raw_row in listing:
        parsed = _parse_listing_row(raw_row)
        if parsed is None:
            return Refusal("invalid-proof", "listing")
        parsed_rows.append(parsed)

    if proof["account"] != target.account:
        return Refusal("wrong-account", "account")

    observed_at = proof["observed_at"]
    if type(observed_at) is not int or not (0 <= now - observed_at <= DEFAULT_MAX_AGE_SECONDS):
        return Refusal("stale", "observed_at")

    for field_name, code in _PROTECTION_GATES:
        if proof.get(field_name) is not True:
            return Refusal(code, field_name)

    by_name: dict[str, _ListingRow] = {}
    for row in parsed_rows:
        if row.model in by_name:
            return Refusal("contradictory", "listing")
        if row.included and row.kind != PIN:
            return Refusal("contradictory", "listing")
        by_name[row.model] = row
    return _ValidatedProof(observed_at=observed_at, listing_by_name=by_name)


def _pin_issue(
    request: object,
    listing_by_name: Mapping[str, _ListingRow],
    target: LaunchTarget,
) -> tuple[str, tuple[tuple[str, str], ...]] | Refusal:
    if not isinstance(request, PinRequest):
        return Refusal("missing-pin", "model")
    model = request.model
    if not isinstance(model, str) or not model.strip():
        return Refusal("missing-pin", "model")
    segments = set(re.split(r"[^a-z0-9]+", model.lower()))
    if segments & _AUTO_SEGMENTS:
        return Refusal("auto", "model")
    if not model.startswith("grok-"):
        return Refusal("non-grok", "model")
    if not _GROK_PIN_RE.fullmatch(model) or "unknown" in segments:
        return Refusal("unknown", "model")
    if model not in target.approved or model not in listing_by_name:
        return Refusal("unknown", "model")

    row = listing_by_name[model]
    if row.kind != PIN:
        return Refusal("substituted", "model")
    if not (row.available and row.included):
        return Refusal("not-included", "model")

    params: list[tuple[str, str]] = []
    for param_name, requested, supported in (
        ("effort", request.effort, row.efforts),
        ("speed", request.speed, row.speeds),
    ):
        if requested is None:
            continue
        if (
            param_name not in target.cli_params
            or not isinstance(requested, str)
            or requested not in supported
        ):
            return Refusal("unrepresentable", param_name)
        params.append((param_name, requested))
    return model, tuple(sorted(params))


def plan(
    request: PinRequest,
    proof: Mapping[str, object] | None,
    target: LaunchTarget,
    now: int,
    *,
    post_gates: Sequence[Gate] = (),
) -> LaunchPlan | Refusal:
    target_refusal = _target_issue(target)
    if target_refusal is not None:
        return target_refusal

    validated_proof = _proof_issue(proof, target, now)
    if isinstance(validated_proof, Refusal):
        return validated_proof

    pin_or_refusal = _pin_issue(request, validated_proof.listing_by_name, target)
    if isinstance(pin_or_refusal, Refusal):
        return pin_or_refusal

    model, model_params = pin_or_refusal
    launch_plan = LaunchPlan(
        lane=Lane(
            lane_id=target.lane_id,
            brief=target.brief,
            repo=target.repo,
            base_ref=target.base_ref,
            environment_name=target.environment_name,
            model=model,
            model_params=model_params,
        ),
        account=target.account,
        observed_at=validated_proof.observed_at,
        environment_fingerprint=environment_fingerprint(PROVIDER, target.environment_name),
    )
    for gate in post_gates:
        refusal = gate(launch_plan)
        if refusal is not None:
            if not isinstance(refusal, Refusal):
                raise TypeError("post_gates must return Refusal or None")
            return refusal
    return launch_plan
