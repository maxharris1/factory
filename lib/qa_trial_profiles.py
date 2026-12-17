
from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from types import MappingProxyType

from lib.qa_runners import AgentInfo, Lane
from lib.qa_runners.cursor_cloud import _MODEL_PARAM_PATTERN
from lib.qa_trial_limits import TRIAL_PROVIDERS
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS, PairReadinessReport, ReadinessRefusal
from lib.redact import redact

__all__ = [
    "AdvertisedModel",
    "BINDING_REFUSAL_CODES",
    "BoundProfile",
    "Capabilities",
    "ExecutionReceipt",
    "ProfileBinding",
    "ProfileReport",
    "ProfileRequest",
    "ProfileVerdict",
    "ProviderCoverage",
    "RECEIPT_REFUSAL_CODES",
    "bind_profile",
    "claude_capabilities",
    "claude_receipt",
    "classify_profile",
    "cursor_capabilities",
    "cursor_receipt",
    "environment_fingerprint",
    "expressible_profiles",
    "lane_for",
    "profile_report",
    "qualify_attempt",
]

PIN = "pin"
ALIAS = "alias"
PROVIDER_DEFAULT = "provider_default"
OMITTED = "omitted"
PROFILE_COMPARISON = "profile"
MODEL_COMPARISON = "model"
PLATFORM_COMPARISON = "platform"
NO_COMPARISON = "none"

# The Claude Code CLI accepts these for --model without the Models API listing them; each tracks a moving target.
CLAUDE_CLI_ALIASES: frozenset[str] = frozenset({"default", "sonnet", "opus", "haiku", "opusplan"})
# Cursor names its router "auto" when it advertises it; the model it picks is chosen per request.
CURSOR_ALIASES: frozenset[str] = frozenset({"auto"})

_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")

_BINDING_TEMPLATES: Mapping[str, str] = MappingProxyType(
    {
        "invalid_field": "{provider}: {field} is not valid",
        "invalid_provider": "{provider}: {field} names a provider outside the trial",
        "readiness_not_capable": "{provider}: {field} has not passed trial readiness",
        "unsupported_model": "{provider}: {field} is not advertised",
        "unknown_effort": "{provider}: {field} cannot be confirmed for the requested model",
        "unsupported_effort": "{provider}: {field} is not advertised for the requested model",
    }
)
_RECEIPT_TEMPLATES = {
    "receipt_missing": "{provider}: {field} are missing",
    "receipt_swapped": "{provider}: {field} belongs to another attempt or provider",
    "receipt_stale": "{provider}: {field} falls outside the allowed interval",
    "receipt_contradictory": "{provider}: {field} conflicts with other evidence or a pin",
    "environment_mismatch": "{provider}: {field} differs from the bound environment",
}
_TEMPLATES = MappingProxyType({**_BINDING_TEMPLATES, **_RECEIPT_TEMPLATES})
BINDING_REFUSAL_CODES = frozenset(_BINDING_TEMPLATES)
RECEIPT_REFUSAL_CODES = frozenset(_RECEIPT_TEMPLATES) | {"invalid_field"}
_KNOWN_FIELDS: frozenset[str] = frozenset(
    {
        "provider", "model", "effort", "environment_fingerprint", "capabilities", "readiness",
        "receipts", "attempt_id", "source", "recorded_at", "launched_at", "now", "max_age_seconds",
        "verdicts",
    }
)


@dataclass(frozen=True)
class ProfileRequest:
    provider: str
    model: str | None
    effort: str | None
    environment_fingerprint: str


@dataclass(frozen=True)
class AdvertisedModel:
    id: str
    efforts: tuple[str, ...] = ()
    variants_listed: bool = False


@dataclass(frozen=True)
class Capabilities:
    provider: str
    models: tuple[AdvertisedModel, ...]
    aliases: frozenset[str]


@dataclass(frozen=True)
class BoundProfile:
    provider: str
    model: str | None
    model_kind: str
    effort: str | None
    effort_kind: str
    environment_fingerprint: str
    params: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ProfileBinding:
    profile: BoundProfile | None
    refusals: tuple[ReadinessRefusal, ...] = ()


@dataclass(frozen=True)
class ExecutionReceipt:
    source: str
    attempt_id: str
    provider: str
    environment_fingerprint: str
    model: str | None
    effort: str | None
    recorded_at: float


@dataclass(frozen=True)
class ProfileVerdict:
    provider: str
    returned: bool
    platform_attributed: bool
    model_attributed: bool
    refusals: tuple[ReadinessRefusal, ...]
    profile_attributed: bool = False

    @property
    def platform(self) -> str:
        return self.provider

    @property
    def counts_in_reliability(self) -> bool:
        return self.returned


@dataclass(frozen=True)
class ProviderCoverage:
    provider: str
    refused_before_launch: int
    attempts: int
    returned: int
    platform_attributed: int
    model_attributed: int
    profile_attributed: int


_COVERAGE_COUNTS = tuple(field.name for field in fields(ProviderCoverage) if field.name != "provider")


@dataclass(frozen=True)
class ProfileReport:
    comparison: str
    coverage: tuple[ProviderCoverage, ...]
    refusals: tuple[ReadinessRefusal, ...]


def _refusal(code: str, field: str, provider: object) -> ReadinessRefusal:
    field = field if field in _KNOWN_FIELDS else "unknown_field"
    provider = provider if isinstance(provider, str) and provider in TRIAL_PROVIDERS else "unknown_provider"
    reason = redact(_TEMPLATES[code].format(provider=provider, field=field))
    return ReadinessRefusal(code=code, field=field, provider=provider, reason=reason)


def environment_fingerprint(provider: str, identity: str) -> str:
    return hashlib.sha256(f"{provider}\0{identity}".encode()).hexdigest()[:16]


def _model_ids(values: object) -> tuple[str, ...] | None:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)) or not values:
        return None
    if not all(isinstance(value, str) and _MODEL_ID.fullmatch(value) for value in values):
        return None
    return tuple(dict.fromkeys(values))


def _entry_ids(entries: object) -> tuple[str, ...] | None:
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return None
    return _model_ids([entry.get("id") if isinstance(entry, Mapping) else None for entry in entries])


def _variant_key(params: tuple[tuple[str, str], ...]) -> str | None:
    if not all(isinstance(part, str) and _MODEL_PARAM_PATTERN.fullmatch(part) for pair in params for part in pair):
        return None
    if not params or len(dict(params)) != len(params):
        return None
    return ",".join(f"{key}={value}" for key, value in sorted(params))


def _cursor_efforts(variants: list) -> tuple[str, ...]:
    efforts = []
    for variant in variants:
        params = variant.get("params") if isinstance(variant, Mapping) else None
        if not isinstance(params, list) or not all(isinstance(p, Mapping) for p in params):
            continue
        key = _variant_key(tuple((p.get("id"), p.get("value")) for p in params))
        if key is not None:
            efforts.append(key)
    return tuple(dict.fromkeys(efforts))


def cursor_capabilities(reply: object) -> Capabilities | None:
    items = reply.get("items") if isinstance(reply, Mapping) else None
    ids = _entry_ids(items)
    if ids is None or len(ids) != len(items):
        return None
    aliases = set(CURSOR_ALIASES.intersection(ids))
    models = []
    for item in items:
        if "aliases" in item:
            aliases.update(_model_ids(item["aliases"]) or ())
        variants = item.get("variants")
        listed = isinstance(variants, list)
        efforts = _cursor_efforts(variants) if listed else ()
        models.append(AdvertisedModel(item["id"], efforts, listed))
    return Capabilities(
        provider="cursor-cloud",
        models=tuple(model for model in models if model.id not in aliases),
        aliases=frozenset(aliases),
    )


def claude_capabilities(reply: object) -> Capabilities | None:
    """Read an Anthropic Models API list reply, `{"data": [{"id": "<id>", ...}, ...]}`; it carries no effort."""
    ids = _entry_ids(reply.get("data")) if isinstance(reply, Mapping) else None
    if ids is None:
        return None
    return Capabilities(
        provider="claude-cloud",
        models=tuple(AdvertisedModel(model_id) for model_id in ids if model_id not in CLAUDE_CLI_ALIASES),
        aliases=CLAUDE_CLI_ALIASES,
    )


def _request_refusals(request: ProfileRequest) -> list[ReadinessRefusal]:
    provider = request.provider
    refusals: list[ReadinessRefusal] = []
    if not isinstance(provider, str) or provider not in TRIAL_PROVIDERS:
        refusals.append(_refusal("invalid_provider", "provider", provider))
    if request.model is not None and not (isinstance(request.model, str) and _MODEL_ID.fullmatch(request.model)):
        refusals.append(_refusal("invalid_field", "model", provider))
    if request.effort is not None and not (isinstance(request.effort, str) and request.effort):
        refusals.append(_refusal("invalid_field", "effort", provider))
    fingerprint = request.environment_fingerprint
    if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
        refusals.append(_refusal("invalid_field", "environment_fingerprint", provider))
    return refusals


def expressible_profiles(capabilities: Capabilities | None) -> tuple[tuple[str, str | None], ...]:
    if capabilities is None:
        return ()
    pairs: list[tuple[str, str | None]] = []
    for model in capabilities.models:
        pairs.append((model.id, None))
        if capabilities.provider == "cursor-cloud" and model.variants_listed:
            pairs.extend((model.id, effort) for effort in model.efforts)
    return tuple(pairs)


def classify_profile(request: ProfileRequest, capabilities: object) -> tuple[str, ReadinessRefusal | None]:
    provider, model, effort = request.provider, request.model, request.effort
    if not isinstance(capabilities, Capabilities) or capabilities.provider != provider:
        return "unknown", _refusal("invalid_field", "capabilities", provider)
    if model is None or model in capabilities.aliases:
        return "unknown", None if effort is None else _refusal("unknown_effort", "effort", provider)
    advertised = next((entry for entry in capabilities.models if entry.id == model), None)
    if advertised is None:
        return "unsupported", _refusal("unsupported_model", "model", provider)
    if effort is not None:
        if provider != "cursor-cloud" or not advertised.variants_listed:
            return "unknown", _refusal("unknown_effort", "effort", provider)
        if effort not in advertised.efforts:
            return "unsupported", _refusal("unsupported_effort", "effort", provider)
    return "exact", None


def bind_profile(request: object, capabilities: object, readiness: object) -> ProfileBinding:
    if not isinstance(request, ProfileRequest):
        return ProfileBinding(None, (_refusal("invalid_field", "provider", None),))
    provider = request.provider
    refusals = _request_refusals(request)
    if not (
        isinstance(readiness, PairReadinessReport) and readiness.capable and provider in readiness.providers
    ):
        refusals.append(_refusal("readiness_not_capable", "readiness", provider))
    if refusals:
        return ProfileBinding(None, tuple(refusals))

    status, refusal = classify_profile(request, capabilities)
    if refusal is not None:
        return ProfileBinding(None, (refusal,))
    model, effort = request.model, request.effort
    model_kind = PIN if status == "exact" else (PROVIDER_DEFAULT if model is None else ALIAS)
    params = tuple(tuple(pair.split("=")) for pair in effort.split(",")) if effort else ()
    return ProfileBinding(
        BoundProfile(
            provider=provider,
            model=model,
            model_kind=model_kind,
            effort=effort,
            effort_kind=OMITTED if effort is None else PIN,
            environment_fingerprint=request.environment_fingerprint,
            params=params,
        )
    )


def _valid_effort_binding(bound: BoundProfile) -> bool:
    if bound.effort is None:
        return bound.effort_kind == OMITTED and not bound.params
    return (
        bound.provider == "cursor-cloud"
        and bound.model_kind == PIN
        and bool(bound.model)
        and bound.effort_kind == PIN
        and _variant_key(bound.params) == bound.effort
    )


def lane_for(
    bound: BoundProfile, *, lane_id: str, brief: str, repo: str, base_ref: str, environment_name: str
) -> Lane:
    if not isinstance(bound, BoundProfile):
        raise TypeError("lane_for needs a BoundProfile")
    if not _valid_effort_binding(bound):
        raise ValueError("effort does not match the transport binding")
    if environment_fingerprint(bound.provider, environment_name) != bound.environment_fingerprint:
        raise ValueError("environment does not match the bound profile")
    return Lane(
        lane_id=lane_id,
        brief=brief,
        repo=repo,
        base_ref=base_ref,
        environment_name=environment_name,
        model=bound.model,
        model_params=bound.params,
    )


def _provider_receipt(
    provider: str, identity: object, attempt_id: str, recorded_at: float
) -> ExecutionReceipt | None:
    if not isinstance(identity, str) or not identity.strip() or identity.strip() == "unknown":
        return None
    fingerprint = environment_fingerprint(provider, identity)
    return ExecutionReceipt("provider", attempt_id, provider, fingerprint, None, None, recorded_at)


def cursor_receipt(agent_body: object, attempt_id: str, recorded_at: float) -> ExecutionReceipt | None:
    if not isinstance(agent_body, Mapping) or agent_body.get("id") != attempt_id:
        return None
    env = agent_body.get("env")
    identity = env.get("id") if isinstance(env, Mapping) else None
    return _provider_receipt("cursor-cloud", identity, attempt_id, recorded_at)


def claude_receipt(info: AgentInfo, attempt_id: str, recorded_at: float) -> ExecutionReceipt | None:
    if not isinstance(info, AgentInfo):
        return None
    return _provider_receipt("claude-cloud", info.machine, attempt_id, recorded_at)


def _finite(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def qualify_attempt(
    bound: BoundProfile,
    attempt_id: str,
    launched_at: float,
    returned: bool,
    receipts: Sequence[ExecutionReceipt | None],
    *,
    now: float,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> ProfileVerdict:
    provider = bound.provider

    def refused(code: str, field: str) -> ProfileVerdict:
        refusal = _refusal(code, field, provider)
        return ProfileVerdict(refusal.provider, returned, False, False, (refusal,))

    if provider not in TRIAL_PROVIDERS:
        return refused("invalid_field", "provider")
    if not _valid_effort_binding(bound):
        return refused("invalid_field", "effort")
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        return refused("invalid_field", "attempt_id")
    if not _finite(launched_at):
        return refused("invalid_field", "launched_at")
    if not _finite(now):
        return refused("invalid_field", "now")
    if not _finite(max_age_seconds) or max_age_seconds < 0:
        return refused("invalid_field", "max_age_seconds")
    if not receipts:
        return refused("receipt_missing", "receipts")
    if not isinstance(receipts, Sequence) or isinstance(receipts, (str, bytes)):
        return refused("invalid_field", "receipts")

    settings_match = False
    fingerprints: set[str] = set()
    models: set[str] = set()
    efforts: set[str] = set()
    for receipt in receipts:
        if receipt is None:
            return refused("receipt_missing", "receipts")
        if not isinstance(receipt, ExecutionReceipt):
            return refused("invalid_field", "receipts")
        if receipt.source not in ("provider", "independent"):
            return refused("invalid_field", "source")
        if receipt.attempt_id != attempt_id:
            return refused("receipt_swapped", "attempt_id")
        if receipt.provider != provider:
            return refused("receipt_swapped", "provider")
        if not _finite(receipt.recorded_at):
            return refused("invalid_field", "recorded_at")
        if not launched_at <= receipt.recorded_at <= now or now - receipt.recorded_at > max_age_seconds:
            return refused("receipt_stale", "recorded_at")
        fingerprint = receipt.environment_fingerprint
        if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
            return refused("invalid_field", "environment_fingerprint")
        fingerprints.add(fingerprint)
        for field, setting, observed in (("model", receipt.model, models), ("effort", receipt.effort, efforts)):
            if setting is None:
                continue
            if not isinstance(setting, str) or not setting.strip():
                return refused("invalid_field", field)
            observed.add(setting)
        trusted = bound.effort_kind == OMITTED or receipt.source == "independent"
        if trusted and receipt.model == bound.model and receipt.effort == bound.effort:
            settings_match = True

    refusals = []
    if fingerprints != {bound.environment_fingerprint}:
        refusals.append(_refusal("environment_mismatch", "environment_fingerprint", provider))
    if len(fingerprints) > 1:
        refusals.append(_refusal("receipt_contradictory", "environment_fingerprint", provider))
    if len(models) > 1 or (bound.model_kind == PIN and models - {bound.model}):
        refusals.append(_refusal("receipt_contradictory", "model", provider))
    if efforts - {bound.effort}:
        refusals.append(_refusal("receipt_contradictory", "effort", provider))
    if refusals:
        return ProfileVerdict(provider, returned, False, False, tuple(refusals))

    model_attributed = bound.model_kind == PIN and settings_match
    return ProfileVerdict(
        provider, returned, True, model_attributed, (), profile_attributed=model_attributed and bound.effort_kind == PIN
    )


def _rerendered(refusal: object) -> ReadinessRefusal:
    if not isinstance(refusal, ReadinessRefusal):
        return _refusal("invalid_field", "verdicts", None)
    code = refusal.code if isinstance(refusal.code, str) and refusal.code in _TEMPLATES else "invalid_field"
    return _refusal(code, refusal.field if isinstance(refusal.field, str) else "", refusal.provider)


def profile_report(outcomes: object) -> ProfileReport:
    counts = {provider: dict.fromkeys(_COVERAGE_COUNTS, 0) for provider in TRIAL_PROVIDERS}
    refusals: list[ReadinessRefusal] = []
    if not isinstance(outcomes, Sequence) or isinstance(outcomes, (str, bytes)):
        outcomes = (None,)
    for outcome in outcomes:
        if isinstance(outcome, ProfileBinding) and outcome.profile is None and outcome.refusals:
            rendered = [_rerendered(refusal) for refusal in outcome.refusals]
            refusals.extend(rendered)
            if rendered[0].provider in counts:
                counts[rendered[0].provider]["refused_before_launch"] += 1
        elif isinstance(outcome, ProfileVerdict) and outcome.provider in counts:
            refusals.extend(_rerendered(refusal) for refusal in outcome.refusals)
            row = counts[outcome.provider]
            row["attempts"] += 1
            row["returned"] += outcome.returned is True
            row["platform_attributed"] += outcome.platform_attributed is True
            if outcome.platform_attributed is True and outcome.model_attributed is True:
                row["model_attributed"] += 1
                row["profile_attributed"] += outcome.profile_attributed is True
        else:
            refusals.append(_refusal("invalid_field", "verdicts", None))

    coverage = tuple(ProviderCoverage(provider, **row) for provider, row in counts.items())
    comparable = not refusals and all(c.attempts for c in coverage)
    if comparable and all(c.profile_attributed == c.attempts for c in coverage):
        comparison = PROFILE_COMPARISON
    elif comparable and all(c.model_attributed == c.attempts for c in coverage):
        comparison = MODEL_COMPARISON
    elif comparable and all(c.platform_attributed == c.attempts for c in coverage):
        comparison = PLATFORM_COMPARISON
    else:
        comparison = NO_COMPARISON
    return ProfileReport(comparison, coverage, tuple(dict.fromkeys(refusals)))
