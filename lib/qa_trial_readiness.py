"""Readiness receipt schema and constants for QA provider trials (docs/architecture/qa-provider-trial.md)."""

from __future__ import annotations

import dataclasses
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from lib.factory_md import QA_RUNNERS
from lib.qa_capabilities import APP_SERVICES, ARTIFACTS, BROWSER, DATASTORE, FIXTURES
from lib.qa_env_manifest import COMPARABLE_RECEIPT_KEYS
from lib.qa_trial_limits import MAX_ARM_TIMEOUT_SECONDS, MAX_BUNDLE_BYTES, MAX_RESULT_BYTES, TRIAL_PROVIDERS
from lib.redact import redact

MAX_TIMEOUT_SECONDS: int = MAX_ARM_TIMEOUT_SECONDS
DEFAULT_MAX_AGE_SECONDS: float = 3600.0
REQUIRED_CAPABILITIES: tuple[str, ...] = (APP_SERVICES, FIXTURES, DATASTORE, BROWSER, ARTIFACTS)
REQUIRED_BROWSER_SIGNALS: tuple[str, ...] = ("console", "requestfailed", "response", "weberror")
VALID_TARGETS: tuple[str, ...] = ("live", "fixture")

__all__ = [
    "ArmReadinessReceipt",
    "BrowserCheck",
    "CommandCheck",
    "ControlSpec",
    "DEFAULT_MAX_AGE_SECONDS",
    "EvidenceCheck",
    "MAX_TIMEOUT_SECONDS",
    "PairReadinessReport",
    "REQUIRED_BROWSER_SIGNALS",
    "REFUSAL_CODES",
    "REQUIRED_CAPABILITIES",
    "ReadinessRefusal",
    "ResetCheck",
    "TRIAL_PROVIDERS",
    "TrialLimits",
    "VALID_TARGETS",
    "WorkspacePaths",
    "safe_reason",
]


@dataclass(frozen=True)
class TrialLimits:
    timeout_seconds: int = MAX_TIMEOUT_SECONDS
    result_bytes: int = MAX_RESULT_BYTES
    bundle_bytes: int = MAX_BUNDLE_BYTES


@dataclass(frozen=True)
class ControlSpec:
    control_id: str
    case_bundle_hash: str


@dataclass(frozen=True)
class BrowserCheck:
    profile: str
    instrumentation: Mapping[str, str]
    healthy: bool
    console_collected: bool
    network_collected: bool


@dataclass(frozen=True)
class ResetCheck:
    commands: tuple[str, ...]
    seed_ok: bool
    query_ok: bool
    snapshot_ok: bool
    restore_ok: bool
    digest_matched: bool
    verified: bool


@dataclass(frozen=True)
class CommandCheck:
    commands: tuple[str, ...]
    healthy: bool


@dataclass(frozen=True)
class EvidenceCheck:
    collected: bool
    manifest_verified: bool
    artifacts: tuple[str, ...]


@dataclass(frozen=True)
class WorkspacePaths:
    workspace_root: str
    datastore_root: str
    evidence_root: str
    evidence_root_fresh: bool


@dataclass(frozen=True)
class ArmReadinessReceipt:
    provider: str
    origin: str
    revision: str
    fixture_digest: str
    recorded_at: float
    control: ControlSpec
    browser: BrowserCheck
    reset: ResetCheck
    grading_rules_hash: str
    limits: TrialLimits
    boot: CommandCheck
    doctor: CommandCheck
    service_ready: bool
    evidence: EvidenceCheck
    env_manifest: Mapping[str, object]
    paths: WorkspacePaths


@dataclass(frozen=True)
class ReadinessRefusal:
    code: str
    field: str
    provider: str
    reason: str


@dataclass(frozen=True)
class PairReadinessReport:
    capable: bool = False
    target: str = "live"
    live_qualified: bool = False
    pair_enabled: bool = False
    launch_allowed: bool = False
    gate_effect: str = "none"
    default_launches: int = 0
    revision: str | None = None
    fixture_digest: str | None = None
    providers: tuple[str, ...] = ()
    refusals: tuple[ReadinessRefusal, ...] = ()


_TEMPLATES: Mapping[str, str] = MappingProxyType(
    {
        "missing_field": "{provider}: {field} is missing",
        "invalid_field": "{provider}: {field} is not valid",
        "stale_receipt": "{provider}: {field} is older than the allowed age",
        "field_mismatch": "{provider}: {field} does not match the other arm",
        "unhealthy_check": "{provider}: {field} did not pass",
        "capability_unverified": "{provider}: {field} has no verified capability",
        "invalid_provider": "{provider}: {field} names a provider outside the trial",
        "simulated_or_unknown_receipt": "{provider}: {field} comes from a simulated or unknown receipt",
        "shared_workspace": "{provider}: {field} is shared with the other arm",
        "production_destination": "{provider}: {field} points at a production destination",
        "reused_evidence_root": "{provider}: {field} reuses an existing evidence root",
        "unverified_reset": "{provider}: {field} has no verified reset",
        "blinding_violation": "{provider}: {field} breaks grader blinding",
    }
)
REFUSAL_CODES: frozenset[str] = frozenset(_TEMPLATES)

_NESTED: Mapping[str, type] = MappingProxyType(
    {
        "control": ControlSpec,
        "browser": BrowserCheck,
        "reset": ResetCheck,
        "limits": TrialLimits,
        "boot": CommandCheck,
        "doctor": CommandCheck,
        "evidence": EvidenceCheck,
        "paths": WorkspacePaths,
    }
)
_KNOWN_FIELDS: frozenset[str] = frozenset(
    {
        *(field.name for field in dataclasses.fields(ArmReadinessReceipt)),
        *(f"{name}.{field.name}" for name, cls in _NESTED.items() for field in dataclasses.fields(cls)),
        "env_manifest.origin",
        *(f"env_manifest.{key}" for key in COMPARABLE_RECEIPT_KEYS),
        "receipts",
        "now",
        "max_age_seconds",
        "target",
        "expected_providers",
    }
)
_KNOWN_PROVIDERS: tuple[str, ...] = (*QA_RUNNERS, "pair")
_HOME_PATH = re.compile(r"/(?:Users|home|root)/|~/")


def _refusal(code: str, field: str, provider: str) -> ReadinessRefusal:
    template = _TEMPLATES.get(code) if isinstance(code, str) else None
    if template is None:
        raise ValueError("unknown refusal code")
    field = field if isinstance(field, str) and field in _KNOWN_FIELDS else "unknown_field"
    provider = provider if isinstance(provider, str) and provider in _KNOWN_PROVIDERS else "unknown_provider"
    reason = _HOME_PATH.sub("<path>/", redact(template.format(provider=provider, field=field)))
    return ReadinessRefusal(code=code, field=field, provider=provider, reason=reason)


def safe_reason(code: str, field: str, provider: str) -> str:
    return _refusal(code, field, provider).reason


def _strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and re.fullmatch(r"[0-9a-f]+", value) is not None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _texts(value: object) -> bool:
    return isinstance(value, tuple) and bool(value) and all(_text(item) for item in value)


def _check_present_hex(value: object, field: str, provider: str, length: int) -> ReadinessRefusal | None:
    if value is None:
        return _refusal("missing_field", field, provider)
    if not _hex(value, length):
        return _refusal("invalid_field", field, provider)
    return None


def _check_true(value: object, field: str, provider: str) -> ReadinessRefusal | None:
    if value is True:
        return None
    if value is None:
        return _refusal("missing_field", field, provider)
    if value is False:
        return _refusal("unhealthy_check", field, provider)
    return _refusal("invalid_field", field, provider)


def _check_limits(limits: object, provider: str) -> ReadinessRefusal | None:
    if limits is None:
        return _refusal("missing_field", "limits", provider)
    if not isinstance(limits, TrialLimits):
        return _refusal("invalid_field", "limits", provider)
    for name, value, cap in (
        ("timeout_seconds", limits.timeout_seconds, MAX_TIMEOUT_SECONDS),
        ("result_bytes", limits.result_bytes, MAX_RESULT_BYTES),
        ("bundle_bytes", limits.bundle_bytes, MAX_BUNDLE_BYTES),
    ):
        if not _strict_int(value) or not 0 < value <= cap:
            return _refusal("invalid_field", f"limits.{name}", provider)
    return None


def _check_fresh(
    recorded_at: float | None, now: float, max_age_seconds: float, provider: str
) -> ReadinessRefusal | None:
    if not _finite(now):
        return _refusal("invalid_field", "now", "pair")
    if not _finite(max_age_seconds) or max_age_seconds < 0:
        return _refusal("invalid_field", "max_age_seconds", "pair")
    if recorded_at is None:
        return _refusal("missing_field", "recorded_at", provider)
    if not _finite(recorded_at) or recorded_at > now:
        return _refusal("invalid_field", "recorded_at", provider)
    if now - recorded_at > max_age_seconds:
        return _refusal("stale_receipt", "recorded_at", provider)
    return None


def _check_same(field: str, values_by_provider: Mapping[str, object]) -> ReadinessRefusal | None:
    if not isinstance(values_by_provider, Mapping):
        return _refusal("field_mismatch", field, "pair")
    values = iter(values_by_provider.values())
    first = next(values, None)
    if any(type(value) is not type(first) or value != first for value in values):
        return _refusal("field_mismatch", field, "pair")
    return None
