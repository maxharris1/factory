
from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from lib.qa_runners import Lane
from lib.qa_trial_limits import TRIAL_PROVIDERS
from lib.qa_trial_readiness import PairReadinessReport, ReadinessRefusal
from lib.redact import redact

__all__ = [
    "AdvertisedModel",
    "BINDING_REFUSAL_CODES",
    "BoundProfile",
    "Capabilities",
    "ProfileBinding",
    "ProfileRequest",
    "bind_profile",
    "claude_capabilities",
    "cursor_capabilities",
    "environment_fingerprint",
    "lane_for",
]

PIN = "pin"
ALIAS = "alias"
PROVIDER_DEFAULT = "provider_default"
OMITTED = "omitted"

# The Claude Code CLI accepts these for --model without the Models API listing them; each tracks a moving target.
CLAUDE_CLI_ALIASES: frozenset[str] = frozenset({"default", "sonnet", "opus", "haiku", "opusplan"})
# Cursor names its router "auto" when it advertises it; the model it picks is chosen per request.
CURSOR_ALIASES: frozenset[str] = frozenset({"auto"})

_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")

_TEMPLATES: Mapping[str, str] = MappingProxyType(
    {
        "invalid_field": "{provider}: {field} is not valid",
        "invalid_provider": "{provider}: {field} names a provider outside the trial",
        "readiness_not_capable": "{provider}: {field} has not passed trial readiness",
        "unsupported_model": "{provider}: {field} is not advertised",
        "unsupported_effort": "{provider}: {field} is not advertised for the requested model",
    }
)
BINDING_REFUSAL_CODES: frozenset[str] = frozenset(_TEMPLATES)
_KNOWN_FIELDS: frozenset[str] = frozenset(
    {"provider", "model", "effort", "environment_fingerprint", "capabilities", "readiness"}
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


@dataclass(frozen=True)
class ProfileBinding:
    profile: BoundProfile | None
    refusals: tuple[ReadinessRefusal, ...] = ()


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


def cursor_capabilities(reply: object) -> Capabilities | None:
    """Read a Cursor `GET /v1/models` reply, `{"items": [{"id": "<id>", "variants": [...]}, ...]}`.

    The runner sends only the model id, so no variant params are advertised as an effort.
    """
    ids = _entry_ids(reply.get("items")) if isinstance(reply, Mapping) else None
    if ids is None:
        return None
    return Capabilities(
        provider="cursor-cloud",
        models=tuple(AdvertisedModel(model_id) for model_id in ids if model_id not in CURSOR_ALIASES),
        aliases=CURSOR_ALIASES.intersection(ids),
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


def bind_profile(request: object, capabilities: object, readiness: object) -> ProfileBinding:
    if not isinstance(request, ProfileRequest):
        return ProfileBinding(None, (_refusal("invalid_field", "provider", None),))
    provider = request.provider
    refusals = _request_refusals(request)
    if not (
        isinstance(readiness, PairReadinessReport) and readiness.capable and provider in readiness.providers
    ):
        refusals.append(_refusal("readiness_not_capable", "readiness", provider))
    if not isinstance(capabilities, Capabilities) or capabilities.provider != provider:
        refusals.append(_refusal("invalid_field", "capabilities", provider))
    if refusals:
        return ProfileBinding(None, tuple(refusals))

    advertised = {model.id: model for model in capabilities.models}
    model, effort = request.model, request.effort
    if model is None:
        model_kind = PROVIDER_DEFAULT
    elif model in capabilities.aliases:
        model_kind = ALIAS
    elif model in advertised:
        model_kind = PIN
    else:
        return ProfileBinding(None, (_refusal("unsupported_model", "model", provider),))
    if effort is not None and (model_kind != PIN or effort not in advertised[model].efforts):
        return ProfileBinding(None, (_refusal("unsupported_effort", "effort", provider),))
    return ProfileBinding(
        BoundProfile(
            provider=provider,
            model=model,
            model_kind=model_kind,
            effort=effort,
            effort_kind=OMITTED if effort is None else PIN,
            environment_fingerprint=request.environment_fingerprint,
        )
    )


def lane_for(
    bound: BoundProfile, *, lane_id: str, brief: str, repo: str, base_ref: str, environment_name: str
) -> Lane:
    if not isinstance(bound, BoundProfile):
        raise TypeError("lane_for needs a BoundProfile")
    if bound.effort is not None:
        raise ValueError("no trial runner can carry a pinned effort")
    if environment_fingerprint(bound.provider, environment_name) != bound.environment_fingerprint:
        raise ValueError("environment does not match the bound profile")
    return Lane(
        lane_id=lane_id,
        brief=brief,
        repo=repo,
        base_ref=base_ref,
        environment_name=environment_name,
        model=bound.model,
    )
