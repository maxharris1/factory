"""Readiness receipt schema and constants for QA provider trials (docs/architecture/qa-provider-trial.md)."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import tarfile
import threading
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple
from urllib.error import URLError

from lib import qa_browser_evidence, qa_evidence, qa_fixture_db
from lib.factory_md import QA_RUNNERS
from lib.qa_capabilities import APP_SERVICES, ARTIFACTS, BROWSER, DATASTORE, FIXTURES, MEASURED, UNAVAILABLE, Capability
from lib.qa_env_manifest import (
    COMPARABLE_RECEIPT_KEYS,
    ClaimRequirement,
    ScratchResources,
    build_manifest,
    overlaps_production_state,
    production_state_dirs,
    scope_for_lane,
)
from lib.qa_evidence import EvidenceRefused
from lib.qa_fixture_db import FixtureRefused
from lib.qa_observations import Observations, ProbeJob
from lib.qa_storage import BUNDLE_NAME, RESULT_NAME, StorageError, lane_prefix
from lib.qa_trial_limits import (
    CLEAN_PAIR,
    MAX_ARM_TIMEOUT_SECONDS,
    MAX_BUNDLE_BYTES,
    MAX_RESULT_BYTES,
    TRIAL_PAIRS,
    TRIAL_PROVIDERS,
    TrialPair,
)
from lib.redact import redact

MAX_TIMEOUT_SECONDS: int = MAX_ARM_TIMEOUT_SECONDS
DEFAULT_MAX_AGE_SECONDS: float = 3600.0
REQUIRED_CAPABILITIES: tuple[str, ...] = (APP_SERVICES, FIXTURES, DATASTORE, BROWSER, ARTIFACTS)
REQUIRED_BROWSER_SIGNALS: tuple[str, ...] = ("console", "requestfailed", "response", "weberror")
VALID_TARGETS: tuple[str, ...] = ("live", "fixture")
_REQUIRED_PROBES: frozenset[str] = frozenset(
    {*REQUIRED_CAPABILITIES, *(f"browser:{signal}" for signal in REQUIRED_BROWSER_SIGNALS)}
)
_MANIFEST_ORIGINS_BY_TARGET: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"live": ("dispatched",), "fixture": ("fixture", "rehearsal")}
)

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
    "assert_blinded_payload",
    "blinded_arm_payload",
    "check_pair_readiness",
    "demonstrate_arm_readiness",
    "render_readiness",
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
    pair: str = CLEAN_PAIR.pair_id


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
        "env_manifest.runner",
        *(f"env_manifest.{key}" for key in COMPARABLE_RECEIPT_KEYS),
        "receipts",
        "now",
        "max_age_seconds",
        "target",
        "expected_providers",
        "pair",
        "env",
        "queue_db",
        "payload",
    }
)
_CROSS_ARM_FIELDS: tuple[str, ...] = (
    "revision",
    "fixture_digest",
    "control",
    "browser",
    "reset",
    "grading_rules_hash",
    "limits",
    "boot",
    "doctor",
    *(f"env_manifest.{key}" for key in COMPARABLE_RECEIPT_KEYS),
)
_KNOWN_PROVIDERS: tuple[str, ...] = tuple(
    dict.fromkeys((*QA_RUNNERS, *(p for pair in TRIAL_PAIRS.values() for p in pair.providers), "pair"))
)
_HOME_PATH = re.compile(r"/(?:Users|home|root)/|~/")
_GROUPED_SHA1 = re.compile(r"[0-9a-f]{8}(?::[0-9a-f]{8}){4}")
_GROUPED_SHA256 = re.compile(r"[0-9a-f]{16}(?::[0-9a-f]{16}){3}")
_UNGROUPED_HEX = re.compile(r"[0-9A-Fa-f]{32,}")
_UNSAFE_NEWLINE = re.compile(r"[\r\n\u2028\u2029]")
_PRIVATE_PATH = re.compile(
    r"(?i:/(?:users|home|root|tmp|var|private|etc|srv|opt|mnt|volumes)(?:/|$|[\s\"'`,;)\]}]))"
    r"|(?:^|[\s\"'`,;=(\[{<>|&])/"
    r"|(?:^|[\s\"'`,;=(\[{<>|&])-[A-Za-z]+/"
    r"|~[A-Za-z0-9._-]*[/\\]"
    r"|(?<![A-Za-z0-9_-])[A-Za-z]:[/\\]"
    r"|\\\\[A-Za-z0-9._-]+\\"
    r"|(?:^|[\s\"'`,;=(\[{<>|&:])\\[A-Za-z0-9._~-]"
    r"|(?:^|[\s\"'`,;=(\[{<>|&:/\\])\.\.[/\\]"
)
_COLON_ABS_PATH = re.compile(r":/")
_SAFE_HTTP_ROUTE = re.compile(r"(?:^|[\s\"'`,;=(\[{])http-(?:get|head)$", re.IGNORECASE)
_CREDENTIAL_OPTION = re.compile(
    r"(?i)(?:^|[\s\"'`,;=(\[{<>|&])"
    r"(?:"
    r"-{1,2}(?:"
    r"[A-Za-z0-9_\-]*(?:token|secret|passw(?:or)?d|passphrase|api[_\-]?key|authorization|bearer|credential|cookie|signature)[A-Za-z0-9_\-]*"
    r"|(?:[A-Za-z0-9_\-]*[_\-])?(?:pass|pwd|key|auth|session|jwt)(?:[_\-][A-Za-z0-9_\-]*)?"
    r")(?:$|[=:\s\"'`,;)\]}%])"
    r"|(?:[A-Za-z0-9_\-]*[_\-])?(?:pass|jwt)(?:[_\-][A-Za-z0-9_\-]*)?\s*[:=]\s*\S+"
    r")"
)
_USER_LONG_FLAG = r"-{1,2}(?:proxy-)?user(?:name)?"
_USER_SHORT_FLAG = r"-[A-Za-z]*[uU]"
_USER_FLAG_ONLY = re.compile(rf"(?i)^(?:{_USER_LONG_FLAG}|{_USER_SHORT_FLAG})$")
_USER_FLAG_PREFIX = re.compile(rf"(?i)^(?:{_USER_LONG_FLAG}|{_USER_SHORT_FLAG})\s*=(.*)$")
_USER_FLAG_TRAILING = re.compile(
    rf"(?i)(?<![^\s\"'`,;=(\[{{<>|&])(?:{_USER_LONG_FLAG}|{_USER_SHORT_FLAG})(\s*=)?$"
)
_INLINE_USER_FLAG = re.compile(
    rf"(?i)(?<![^\s\"'`,;=(\[{{<>|&])"
    rf"(?:{_USER_LONG_FLAG}(?:\s*=\s*|\s+)|-[A-Za-z]+[uU](?:\s*=\s*|\s+)|-[uU](?:\s*=\s*|\s+)?)"
)
_SHELL_WORD_STOP = frozenset(" \t\r\n\v\f;|&<>()")
_PROVIDER_HINT = re.compile(
    "|".join(
        re.escape(term)
        for term in sorted({*QA_RUNNERS, "claude", "cursor", "anthropic"}, key=len, reverse=True)
    ),
    re.IGNORECASE,
)
_BLINDED_KEYS: frozenset[str] = frozenset(
    {
        "revision",
        "fixture_digest",
        "grading_rules_hash",
        "control",
        "browser",
        "limits",
        "boot",
        "doctor",
        "reset",
    }
)
_BLINDED_CONTROL_KEYS: frozenset[str] = frozenset({"control_id", "case_bundle_hash"})
_BLINDED_BROWSER_KEYS: frozenset[str] = frozenset({"profile", "signals"})
_BLINDED_LIMITS_KEYS: frozenset[str] = frozenset({"timeout_seconds", "result_bytes", "bundle_bytes"})
_BLINDED_LIMIT_CAPS: tuple[tuple[str, int], ...] = (
    ("timeout_seconds", MAX_TIMEOUT_SECONDS),
    ("result_bytes", MAX_RESULT_BYTES),
    ("bundle_bytes", MAX_BUNDLE_BYTES),
)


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


def _check_object(value: object, expected_type: type, field: str, provider: str) -> ReadinessRefusal | None:
    if value is None:
        return _refusal("missing_field", field, provider)
    if not isinstance(value, expected_type):
        return _refusal("invalid_field", field, provider)
    return None


def _check_text(value: object, field: str, provider: str) -> ReadinessRefusal | None:
    if value is None:
        return _refusal("missing_field", field, provider)
    if not _text(value):
        return _refusal("invalid_field", field, provider)
    return None


def _check_texts(value: object, field: str, provider: str) -> ReadinessRefusal | None:
    if value is None:
        return _refusal("missing_field", field, provider)
    if not _texts(value):
        return _refusal("invalid_field", field, provider)
    return None


def _check_measured(value: object, required: tuple[str, ...], field: str, provider: str) -> ReadinessRefusal | None:
    if value is None:
        return _refusal("missing_field", field, provider)
    if not isinstance(value, Mapping):
        return _refusal("invalid_field", field, provider)
    for name in required:
        status = value.get(name)
        if type(status) is not str or status != MEASURED:
            return _refusal("capability_unverified", field, provider)
    if not _status_map(value):
        return _refusal("invalid_field", field, provider)
    return None


def _status_map(value: Mapping[object, object]) -> bool:
    return all(type(key) is str and type(status) is str for key, status in value.items())


def _check_true(
    value: object, field: str, provider: str, *, false_code: str = "unhealthy_check"
) -> ReadinessRefusal | None:
    if value is True:
        return None
    if value is None:
        return _refusal("missing_field", field, provider)
    if value is False:
        return _refusal(false_code, field, provider)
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
    if not all(_same(first, value) for value in values):
        return _refusal("field_mismatch", field, "pair")
    return None


def _same(left: object, right: object) -> bool:
    if isinstance(left, Mapping) or isinstance(right, Mapping):
        return (
            isinstance(left, Mapping)
            and isinstance(right, Mapping)
            and left.keys() == right.keys()
            and all(_same(value, right[key]) for key, value in left.items())
        )
    if type(left) is not type(right):
        return False
    if dataclasses.is_dataclass(left):
        return all(_same(getattr(left, f.name), getattr(right, f.name)) for f in dataclasses.fields(left))
    if isinstance(left, (tuple, list)):
        return len(left) == len(right) and all(map(_same, left, right))
    return left == right


_PathPair = tuple[Path, Path]


class _ProductionScope(NamedTuple):
    env: Mapping[str, str]
    state_dirs: set[Path]


def _canonical_path(raw: object) -> _PathPair | None:
    if type(raw) is not str or "\x00" in raw:
        return None
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        return None
    try:
        with suppress(FileNotFoundError):
            path.stat()
        return Path(os.path.abspath(raw)), path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _production_scope(
    env: Mapping[str, str] | None, queue_db: Path | None
) -> _ProductionScope | ReadinessRefusal:
    if env is None:
        env = os.environ
    elif not isinstance(env, Mapping) or any(
        type(item) is not str or "\x00" in item for pair in env.items() for item in pair
    ):
        return _refusal("invalid_field", "env", "pair")
    if queue_db is not None:
        db = _canonical_path(os.fspath(queue_db)) if isinstance(queue_db, Path) else None
        if db is None or db[0] == db[0].parent:
            return _refusal("invalid_field", "queue_db", "pair")
    try:
        return _ProductionScope(env, production_state_dirs(env, queue_db))
    except (OSError, RuntimeError, ValueError):
        return _refusal("invalid_field", "env", "pair")


def _is_production_path(paths: _PathPair, production: _ProductionScope) -> bool:
    try:
        qa_fixture_db.check_not_production(paths, production.env)
        return any(overlaps_production_state(path, production.state_dirs) for path in paths)
    except (FixtureRefused, OSError, RuntimeError, ValueError):
        return True


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return info.st_dev, info.st_ino


_MAX_SYMLINK_HOPS = 40


def _traversed_dirs(path: Path) -> set[Path] | None:
    """Every directory the kernel passes through resolving ``path``, including inside link targets."""
    visited = {Path(path.anchor)}
    hops = 0

    def walk(base: Path, parts: tuple[str, ...]) -> Path | None:
        nonlocal hops
        for part in parts:
            if part == "..":
                base = base.parent
            elif part not in ("", "."):
                step = base / part
                if os.path.islink(step):
                    hops += 1
                    if hops > _MAX_SYMLINK_HOPS:
                        return None
                    target = Path(os.readlink(step))
                    if target.is_absolute():
                        visited.add(Path(target.anchor))
                    landed = walk(Path(target.anchor) if target.is_absolute() else base, target.parts[target.is_absolute():])
                    if landed is None:
                        return None
                    step = landed
                base = step
            visited.add(base)
        return base

    try:
        return visited if walk(Path(path.anchor), path.parts[1:]) is not None else None
    except (OSError, ValueError):
        return None


def _encloses_or_equals(outer: _PathPair, inner: _PathPair) -> bool:
    if any(child.is_relative_to(parent) for parent in outer for child in inner):
        return True
    outer_ids = {identity for identity in map(_identity, outer) if identity is not None}
    if not outer_ids:
        return False
    for child in inner:
        traversed = _traversed_dirs(child)
        if traversed is None or any(_identity(directory) in outer_ids for directory in traversed):
            return True
    return False


_ROOTS: tuple[str, ...] = ("workspace_root", "datastore_root", "evidence_root")


def _check_paths(paths: WorkspacePaths, provider: str, production: _ProductionScope) -> list[ReadinessRefusal]:
    refusals = []
    roots: dict[str, _PathPair] = {}
    for name in _ROOTS:
        raw = getattr(paths, name)
        field = f"paths.{name}"
        pair = _canonical_path(raw)
        if pair is None:
            refusals.append(_refusal("missing_field" if raw is None else "invalid_field", field, provider))
        elif _is_production_path(pair, production):
            refusals.append(_refusal("production_destination", field, provider))
        else:
            roots[name] = pair
            if name == "evidence_root" and os.path.islink(pair[0]):
                refusals.append(_refusal("reused_evidence_root", field, provider))
            elif pair[0].exists() and not pair[0].is_dir():
                refusals.append(_refusal("invalid_field", field, provider))

    for outer, inner in (
        ("datastore_root", "evidence_root"),
        ("evidence_root", "datastore_root"),
        ("datastore_root", "workspace_root"),
        ("evidence_root", "workspace_root"),
    ):
        if outer in roots and inner in roots and _encloses_or_equals(roots[outer], roots[inner]):
            refusals.append(_refusal("invalid_field", "paths", provider))
            break
    return refusals


def _top_level_refusal(
    target: object,
    now: object,
    max_age_seconds: object,
    pair: TrialPair | None,
    expected_providers: object,
) -> ReadinessRefusal | None:
    if not isinstance(target, str) or target not in VALID_TARGETS:
        return _refusal("invalid_field", "target", "pair")
    if not _finite(now) or now <= 0:
        return _refusal("invalid_field", "now", "pair")
    if not _finite(max_age_seconds) or max_age_seconds < 0:
        return _refusal("invalid_field", "max_age_seconds", "pair")
    if pair is None:
        return _refusal("invalid_field", "pair", "pair")
    if (
        not isinstance(expected_providers, tuple)
        or len(expected_providers) != len(pair.providers)
        or not all(isinstance(provider, str) for provider in expected_providers)
        or sorted(expected_providers) != sorted(pair.providers)
    ):
        return _refusal("invalid_field", "expected_providers", "pair")
    return None


def _bind_receipts(
    receipts: object, expected: tuple[str, ...]
) -> tuple[dict[str, ArmReadinessReceipt], list[ReadinessRefusal]]:
    bound: dict[str, ArmReadinessReceipt] = {}
    refused: list[str] = []
    refusals: list[ReadinessRefusal] = []

    def known(provider: object) -> bool:
        return isinstance(provider, str) and provider in expected

    if isinstance(receipts, Mapping):
        for key, receipt in receipts.items():
            if not known(key):
                refusals.append(_refusal("invalid_provider", "receipts", key))
                continue
            if key in refused:
                refusals.append(_refusal("invalid_field", "receipts", key))
                continue
            refused.append(key)
            if receipt is None:
                refusals.append(_refusal("missing_field", "receipts", key))
            elif not isinstance(receipt, ArmReadinessReceipt):
                refusals.append(_refusal("invalid_field", "receipts", key))
            elif receipt.provider != key:
                refusals.append(_refusal("invalid_provider", "provider", key))
            else:
                bound[key] = receipt
    elif isinstance(receipts, Sequence) and not isinstance(receipts, (str, bytes)):
        for receipt in receipts:
            if not isinstance(receipt, ArmReadinessReceipt):
                refusals.append(_refusal("invalid_field", "receipts", "pair"))
            elif not known(receipt.provider):
                refusals.append(_refusal("invalid_provider", "provider", receipt.provider))
            elif receipt.provider in bound:
                refused.append(receipt.provider)
                refusals.append(_refusal("invalid_field", "receipts", receipt.provider))
            else:
                bound[receipt.provider] = receipt
    else:
        return {}, [_refusal("invalid_field", "receipts", "pair")]

    for provider in expected:
        if provider not in bound and provider not in refused:
            refusals.append(_refusal("missing_field", "receipts", provider))
    return bound, refusals


def _check_origin(arm: ArmReadinessReceipt, provider: str, target: str) -> list[ReadinessRefusal]:
    refusals: list[ReadinessRefusal] = []
    origin = arm.origin
    if origin is None:
        refusals.append(_refusal("missing_field", "origin", provider))
    elif not isinstance(origin, str) or origin not in VALID_TARGETS or (target == "live" and origin == "fixture"):
        refusals.append(_refusal("simulated_or_unknown_receipt", "origin", provider))
    elif target == "fixture" and origin == "live":
        refusals.append(_refusal("invalid_field", "origin", provider))

    manifest = arm.env_manifest
    if manifest is None:
        refusals.append(_refusal("missing_field", "env_manifest", provider))
    elif not isinstance(manifest, Mapping):
        refusals.append(_refusal("invalid_field", "env_manifest", provider))
    else:
        manifest_origin = manifest.get("origin")
        if manifest_origin is None:
            refusals.append(_refusal("missing_field", "env_manifest.origin", provider))
        elif not isinstance(manifest_origin, str) or manifest_origin not in _MANIFEST_ORIGINS_BY_TARGET[target]:
            refusals.append(_refusal("simulated_or_unknown_receipt", "env_manifest.origin", provider))
        refusals += _check_env_manifest(manifest, provider)
    return refusals


def _check_env_manifest(manifest: Mapping[str, object], provider: str) -> list[ReadinessRefusal]:
    checks: list[ReadinessRefusal | None] = []
    runner = manifest.get("runner")
    if runner is None:
        checks.append(_refusal("missing_field", "env_manifest.runner", provider))
    elif type(runner) is not str or runner != provider:
        checks.append(_refusal("invalid_provider", "env_manifest.runner", provider))
    for flag in ("complete", "parity"):
        checks.append(_check_true(manifest.get(flag), f"env_manifest.{flag}", provider))
    checks.append(
        _check_measured(manifest.get("capabilities"), REQUIRED_CAPABILITIES, "env_manifest.capabilities", provider)
    )
    untestable = manifest.get("untestable")
    checks.append(_check_object(untestable, Mapping, "env_manifest.untestable", provider))
    if isinstance(untestable, Mapping) and untestable:
        checks.append(_refusal("capability_unverified", "env_manifest.untestable", provider))
    checks.append(_check_missing_optional(manifest.get("missing_optional"), provider))
    return [refusal for refusal in checks if refusal is not None]


def _check_missing_optional(value: object, provider: str) -> ReadinessRefusal | None:
    field = "env_manifest.missing_optional"
    refusal = _check_object(value, Mapping, field, provider)
    if refusal is not None:
        return refusal
    if any(name in _REQUIRED_PROBES for name in value):
        return _refusal("capability_unverified", field, provider)
    if not _status_map(value):
        return _refusal("invalid_field", field, provider)
    return None


def _check_nested_arm(
    arm: ArmReadinessReceipt, provider: str, production: _ProductionScope
) -> list[ReadinessRefusal]:
    checks: list[ReadinessRefusal | None] = []

    def check_section(value: object, expected_type: type, field: str) -> bool:
        refusal = _check_object(value, expected_type, field, provider)
        if refusal is not None:
            checks.append(refusal)
            return False
        return True

    if check_section(arm.control, ControlSpec, "control"):
        checks.extend(
            [
                _check_text(arm.control.control_id, "control.control_id", provider),
                _check_present_hex(arm.control.case_bundle_hash, "control.case_bundle_hash", provider, 64),
            ]
        )

    if check_section(arm.browser, BrowserCheck, "browser"):
        checks.extend(
            [
                _check_text(arm.browser.profile, "browser.profile", provider),
                _check_measured(
                    arm.browser.instrumentation, REQUIRED_BROWSER_SIGNALS, "browser.instrumentation", provider
                ),
                _check_true(arm.browser.healthy, "browser.healthy", provider),
                _check_true(arm.browser.console_collected, "browser.console_collected", provider),
                _check_true(arm.browser.network_collected, "browser.network_collected", provider),
            ]
        )

    if check_section(arm.reset, ResetCheck, "reset"):
        checks.append(_check_texts(arm.reset.commands, "reset.commands", provider))
        for flag in ("seed_ok", "query_ok", "snapshot_ok", "restore_ok", "digest_matched", "verified"):
            checks.append(
                _check_true(getattr(arm.reset, flag), f"reset.{flag}", provider, false_code="unverified_reset")
            )

    for name in ("boot", "doctor"):
        command = getattr(arm, name)
        if check_section(command, CommandCheck, name):
            checks.extend(
                [
                    _check_texts(command.commands, f"{name}.commands", provider),
                    _check_true(command.healthy, f"{name}.healthy", provider),
                ]
            )

    if check_section(arm.evidence, EvidenceCheck, "evidence"):
        checks.extend(
            [
                _check_true(arm.evidence.collected, "evidence.collected", provider),
                _check_true(arm.evidence.manifest_verified, "evidence.manifest_verified", provider),
                _check_texts(arm.evidence.artifacts, "evidence.artifacts", provider),
            ]
        )

    if check_section(arm.paths, WorkspacePaths, "paths"):
        checks.extend(_check_paths(arm.paths, provider, production))
        checks.append(
            _check_true(
                arm.paths.evidence_root_fresh, "paths.evidence_root_fresh", provider, false_code="reused_evidence_root"
            )
        )

    return [refusal for refusal in checks if refusal is not None]


def _validate_arm(
    arm: ArmReadinessReceipt,
    provider: str,
    *,
    now: float,
    max_age_seconds: float,
    target: str,
    production: _ProductionScope,
) -> list[ReadinessRefusal]:
    checks = [
        _check_present_hex(arm.revision, "revision", provider, 40),
        _check_present_hex(arm.fixture_digest, "fixture_digest", provider, 64),
        _check_present_hex(arm.grading_rules_hash, "grading_rules_hash", provider, 64),
        _check_fresh(arm.recorded_at, now, max_age_seconds, provider),
        _check_limits(arm.limits, provider),
        _check_true(arm.service_ready, "service_ready", provider),
    ]
    return (
        _check_origin(arm, provider, target)
        + [refusal for refusal in checks if refusal is not None]
        + _check_nested_arm(arm, provider, production)
    )


def _overlaps(field: str, refused: str) -> bool:
    return field == refused or field.startswith(f"{refused}.") or refused.startswith(f"{field}.")


def _check_cross_arm(arms: list[ArmReadinessReceipt], refusals: list[ReadinessRefusal]) -> list[ReadinessRefusal]:
    mismatches: list[ReadinessRefusal] = []
    for field in _CROSS_ARM_FIELDS:
        if any(_overlaps(field, refusal.field) for refusal in refusals):
            continue
        section, _, key = field.partition(".")
        values = {arm.provider: arm.env_manifest.get(key) if key else getattr(arm, section) for arm in arms}
        mismatch = _check_same(field, values)
        if mismatch is not None:
            mismatches.append(mismatch)
    return mismatches


def _check_pair_isolation(
    arms: list[ArmReadinessReceipt], refusals: list[ReadinessRefusal]
) -> list[ReadinessRefusal]:
    refused = {(refusal.provider, refusal.field) for refusal in refusals}
    roots: list[tuple[int, int, str, _PathPair]] = []
    for arm_index, arm in enumerate(arms):
        if not isinstance(arm.paths, WorkspacePaths):
            continue
        for root_index, name in enumerate(_ROOTS):
            pair = _canonical_path(getattr(arm.paths, name))
            if pair is not None and (arm.provider, f"paths.{name}") not in refused:
                roots.append((arm_index, root_index, name, pair))

    overlaps: set[tuple[int, int, str]] = set()
    for position, (arm_a, root_a, name_a, path_a) in enumerate(roots):
        for arm_b, root_b, name_b, path_b in roots[position + 1 :]:
            if arm_a != arm_b and (_encloses_or_equals(path_a, path_b) or _encloses_or_equals(path_b, path_a)):
                both_evidence = name_a == name_b == "evidence_root"
                code = "reused_evidence_root" if both_evidence else "shared_workspace"
                overlaps |= {(arm_a, root_a, code), (arm_b, root_b, code)}
    return [
        _refusal(code, f"paths.{_ROOTS[root_index]}", arms[arm_index].provider)
        for arm_index, root_index, code in sorted(overlaps)
    ]


def check_pair_readiness(
    receipts: object,
    *,
    now: float,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    target: str = "live",
    pair: TrialPair = CLEAN_PAIR,
    expected_providers: tuple[str, ...] | None = None,
    env: Mapping[str, str] | None = None,
    queue_db: Path | None = None,
) -> PairReadinessReport:
    registered = pair if type(pair) is TrialPair and pair in TRIAL_PAIRS.values() else None
    pair_id = registered.pair_id if registered else CLEAN_PAIR.pair_id
    if expected_providers is None and registered:
        expected_providers = registered.providers
    top_level = _top_level_refusal(target, now, max_age_seconds, registered, expected_providers)
    if top_level is not None:
        valid_target = top_level.field != "target"
        return PairReadinessReport(target=target if valid_target else "live", refusals=(top_level,), pair=pair_id)

    production = _production_scope(env, queue_db)
    if isinstance(production, ReadinessRefusal):
        return PairReadinessReport(target=target, refusals=(production,), pair=pair_id)

    bound, refusals = _bind_receipts(receipts, expected_providers)
    providers = tuple(provider for provider in expected_providers if provider in bound)
    for provider in providers:
        refusals += _validate_arm(
            bound[provider], provider, now=now, max_age_seconds=max_age_seconds, target=target, production=production
        )

    arms = [bound[provider] for provider in providers]
    if len(arms) == len(expected_providers):
        refusals += _check_cross_arm(arms, refusals)
    if len(arms) > 1:
        refusals += _check_pair_isolation(arms, refusals)

    capable = not refusals
    return PairReadinessReport(
        capable=capable,
        target=target,
        live_qualified=capable and target == "live",
        revision=arms[0].revision if capable else None,
        fixture_digest=arms[0].fixture_digest if capable else None,
        providers=providers,
        refusals=tuple(refusals),
        pair=pair_id,
    )


def _consistent_report(report: PairReadinessReport) -> bool:
    capable, providers, refusals = report.capable, report.providers, report.refusals
    if not (
        report.pair_enabled is False
        and report.launch_allowed is False
        and type(report.gate_effect) is str
        and report.gate_effect == "none"
        and type(report.default_launches) is int
        and report.default_launches == 0
        and type(capable) is bool
        and type(report.live_qualified) is bool
        and type(report.target) is str
        and report.target in VALID_TARGETS
        and report.live_qualified == (capable and report.target == "live")
        and type(report.pair) is str
        and report.pair in TRIAL_PAIRS
        and type(providers) is tuple
        and all(type(provider) is str and provider in TRIAL_PAIRS[report.pair].providers for provider in providers)
        and len(set(providers)) == len(providers)
        and type(refusals) is tuple
        and all(type(item) is ReadinessRefusal for item in refusals)
        and capable == (not refusals)
    ):
        return False
    if capable:
        return sorted(providers) == sorted(TRIAL_PAIRS[report.pair].providers)
    return report.revision is None and report.fixture_digest is None


def _exact_str(value: object) -> str | None:
    return value if type(value) is str else None


def render_readiness(report: object) -> str:
    if type(report) is not PairReadinessReport or not _consistent_report(report):
        raise ValueError("unsafe readiness report") from None
    try:
        rendered = dataclasses.replace(
            report,
            revision=_group_hex(report.revision, 40, 4) if report.capable else None,
            fixture_digest=_group_hex(report.fixture_digest, 64, 8) if report.capable else None,
            refusals=tuple(
                _refusal(
                    _exact_str(getattr(item, "code", None)),
                    _exact_str(getattr(item, "field", None)),
                    _exact_str(getattr(item, "provider", None)),
                )
                for item in report.refusals
            ),
        )
        fields = dataclasses.asdict(rendered)
        if report.pair == CLEAN_PAIR.pair_id:
            del fields["pair"]
        out = json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError):
        raise ValueError("unsafe readiness report") from None
    if redact(out) != out or _PRIVATE_PATH.search(out) or _UNGROUPED_HEX.search(out):
        raise ValueError("unsafe readiness report") from None
    return out


_BOOT_COMMANDS: tuple[str, ...] = ("local-readiness-server",)
_DOCTOR_COMMANDS: tuple[str, ...] = ("http-get:/healthz",)
_RESET_COMMANDS: tuple[str, ...] = ("claim", "seed", "query", "snapshot", "restore")
_BROWSER_PROFILE: str = "chromium-1440x900"
_EVIDENCE_REPO: str = "factory/readiness"
_EVIDENCE_TICKET: str = "readiness"
_READINESS_PAGE: bytes = (
    b'<!doctype html><html><head><title>readiness</title></head>'
    b'<body><script>console.log("readiness-ok");</script><p>ok</p></body></html>\n'
)


class _ReadinessServer(ThreadingHTTPServer):
    daemon_threads = True


class _ReadinessHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            status, content_type, body = 200, "text/plain; charset=utf-8", b"ok\n"
        elif self.path == "/":
            status, content_type, body = 200, "text/html; charset=utf-8", _READINESS_PAGE
        else:
            status, content_type, body = 404, "text/plain; charset=utf-8", b"not found\n"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


@contextmanager
def _readiness_service() -> Iterator[str | None]:
    try:
        server = _ReadinessServer(("127.0.0.1", 0), _ReadinessHandler)
    except OSError:
        yield None
        return
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _probe_healthz(url: str, *, timeout: float) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        return response.status == 200


class _ReadinessStorage:
    def __init__(self, objects: Mapping[str, bytes]) -> None:
        self._objects = dict(objects)

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        data = self._objects.get(key)
        if data is None:
            return False
        if len(data) > max_bytes:
            raise StorageError(f"fetch {key}: exceeds {max_bytes} bytes")
        dest.write_bytes(data)
        return True


def _pack_bundle(files: Mapping[str, bytes]) -> tuple[bytes, list[dict[str, object]]]:
    buf = io.BytesIO()
    artifacts: list[dict[str, object]] = []
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(content))
            artifacts.append({"path": name, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)})
    return buf.getvalue(), artifacts


def _demonstrate_datastore(
    lane_root: Path, datastore_root: Path, *, lane: str, run_id: str, control_id: str, env: Mapping[str, str] | None
) -> tuple[ResetCheck, dict[str, object] | None]:
    seed_ok = query_ok = snapshot_ok = restore_ok = digest_matched = False
    datastore_evidence: dict[str, object] | None = None
    db_path = datastore_root / "fixture.sqlite"
    effective_env = os.environ if env is None else env
    try:
        qa_fixture_db.check_not_production((lane_root, datastore_root, db_path), effective_env)
        datastore_root.mkdir(parents=True, exist_ok=True)
        handle = qa_fixture_db.claim(datastore_root, db_path.name, lane=lane, run_id=run_id, env=env)
        seeded = [
            {"id": 1, "control_id": control_id, "state": "seeded"},
            {"id": 2, "control_id": control_id, "state": "ready"},
        ]
        with qa_fixture_db.open_readwrite(handle, env=env) as conn:
            conn.execute(
                "CREATE TABLE readiness_items (id INTEGER PRIMARY KEY, control_id TEXT NOT NULL, state TEXT NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO readiness_items (id, control_id, state) VALUES (?, ?, ?)",
                [(row["id"], row["control_id"], row["state"]) for row in seeded],
            )
            conn.commit()
        seed_ok = True
        query_ok = qa_fixture_db.rows(handle, "readiness_items", where={"control_id": control_id}, env=env) == seeded
        qa_fixture_db.snapshot(handle, env=env)
        baseline = qa_fixture_db.snapshot_aggregate(handle, env=env)
        before = qa_fixture_db.aggregate(handle, env=env)
        snapshot_ok = baseline is not None and baseline == before
        with qa_fixture_db.open_readwrite(handle, env=env) as conn:
            conn.execute("UPDATE readiness_items SET state = ? WHERE id = 1", ("mutated",))
            conn.execute(
                "INSERT INTO readiness_items (id, control_id, state) VALUES (?, ?, ?)", (3, control_id, "extra")
            )
            conn.commit()
        mutated_ok = baseline is not None and qa_fixture_db.aggregate(handle, env=env) != baseline
        qa_fixture_db.restore(handle, env=env)
        after = qa_fixture_db.aggregate(handle, env=env)
        restore_ok = mutated_ok
        digest_matched = baseline is not None and after == baseline
        datastore_evidence = qa_fixture_db.evidence(handle, before, after)
    except (FixtureRefused, sqlite3.Error):
        pass
    verified = seed_ok and query_ok and snapshot_ok and restore_ok and digest_matched
    return (
        ResetCheck(_RESET_COMMANDS, seed_ok, query_ok, snapshot_ok, restore_ok, digest_matched, verified),
        datastore_evidence,
    )


def _demonstrate_browser(page: Any, base_url: str | None) -> tuple[BrowserCheck, dict[str, object]]:
    goto_ok = False
    with qa_browser_evidence.capture_action(page, "navigate") as raw_report:
        if base_url is not None:
            try:
                page.goto(base_url)
            except (OSError, URLError, HTTPException, RuntimeError):
                goto_ok = False
            else:
                goto_ok = True
    report = qa_browser_evidence.sanitize_report(raw_report)
    observed = report["observed"]
    console_collected = any(event.get("kind") == "console" for event in observed)
    network_collected = any(event.get("kind") in {"response", "navigation"} for event in observed)
    instrumentation = dict(report["instrumentation"])
    signals_ok = all(instrumentation.get(signal) == MEASURED for signal in REQUIRED_BROWSER_SIGNALS)
    healthy = goto_ok and console_collected and network_collected and signals_ok
    return BrowserCheck(_BROWSER_PROFILE, instrumentation, healthy, console_collected, network_collected), report


def _demonstrate_evidence(
    evidence_root: Path,
    *,
    provider: str,
    revision: str,
    fixture_digest: str,
    control_id: str,
    run_id: str,
    limits: TrialLimits,
    browser_report: Mapping[str, object],
    datastore_evidence: Mapping[str, object] | None,
    env: Mapping[str, str] | None,
) -> EvidenceCheck:
    failed = EvidenceCheck(collected=False, manifest_verified=False, artifacts=())
    files: dict[str, bytes] = {"browser.json": (json.dumps(browser_report, sort_keys=True) + "\n").encode("utf-8")}
    if datastore_evidence is not None:
        files["datastore.json"] = (json.dumps(datastore_evidence, sort_keys=True) + "\n").encode("utf-8")
    bundle_bytes, artifact_entries = _pack_bundle(files)
    result_payload = {
        "run_id": run_id,
        "lane": 1,
        "commit": revision,
        "provider": provider,
        "fixture_digest": fixture_digest,
        "control_id": control_id,
        "artifacts": artifact_entries,
    }
    result_bytes = (json.dumps(result_payload, sort_keys=True) + "\n").encode("utf-8")
    if len(result_bytes) > limits.result_bytes or len(bundle_bytes) > limits.bundle_bytes:
        return failed

    prefix = lane_prefix(_EVIDENCE_REPO, run_id, 1)
    storage = _ReadinessStorage({prefix + RESULT_NAME: result_bytes, prefix + BUNDLE_NAME: bundle_bytes})
    effective_env = os.environ if env is None else env
    try:
        qa_fixture_db.check_not_production((evidence_root,), effective_env)
        collected = qa_evidence.collect(
            run_id, 1, storage=storage, repo=_EVIDENCE_REPO, ticket=_EVIDENCE_TICKET, root=evidence_root
        )
    except (EvidenceRefused, StorageError, FixtureRefused):
        return failed
    if not isinstance(collected, dict):
        return failed

    dest = qa_evidence.lane_dir(evidence_root, _EVIDENCE_REPO, _EVIDENCE_TICKET, run_id, 1)
    try:
        stored_manifest = json.loads((dest / qa_evidence.MANIFEST_NAME).read_bytes())
    except (OSError, ValueError):
        stored_manifest = None

    manifest_verified = (
        collected.get("mismatches") == []
        and collected.get("provider") == provider
        and collected.get("fixture_digest") == fixture_digest
        and collected.get("commit") == revision
        and isinstance(stored_manifest, dict)
        and stored_manifest.get("commit") == revision
        and stored_manifest.get("mismatches") == []
    )
    return EvidenceCheck(collected=True, manifest_verified=manifest_verified, artifacts=tuple(sorted(files)))


def _build_readiness_manifest(
    *,
    provider: str,
    lane: str,
    run_id: str,
    scratch_paths: tuple[str, ...],
    cap_ok: Mapping[str, bool],
    browser_report: Mapping[str, object],
    datastore_evidence: Mapping[str, object] | None,
    env: Mapping[str, str] | None,
    queue_db: Path | None,
) -> dict[str, object]:
    job = ProbeJob(lane=lane, run_id=run_id, runner=provider, probes=REQUIRED_CAPABILITIES)
    observations = Observations(
        capabilities=tuple(
            Capability(name, MEASURED if cap_ok[name] else UNAVAILABLE) for name in REQUIRED_CAPABILITIES
        ),
        data=(dict(datastore_evidence),) if datastore_evidence is not None else (),
        browser=(dict(browser_report),),
        complete=all(cap_ok.values()),
        diagnostics=(),
    )
    scratch = ScratchResources(lane=lane, run_id=run_id, paths=scratch_paths)
    try:
        manifest = build_manifest(
            job,
            observations,
            (ClaimRequirement("arm-readiness", REQUIRED_CAPABILITIES),),
            origin="rehearsal",
            scratch=scratch,
        )
        scoped = scope_for_lane(
            manifest, lane=lane, run_id=run_id, runner=provider, origin="rehearsal", env=env, queue_db=queue_db
        )
        return scoped.receipt()
    except (OSError, RuntimeError, ValueError):
        return _unavailable_manifest(provider, lane, run_id)


def _unavailable_manifest(provider: str, lane: str, run_id: str) -> dict[str, object]:
    unavailable = {name: UNAVAILABLE for name in REQUIRED_CAPABILITIES}
    return {
        "origin": "rehearsal",
        "lane": lane,
        "run_id": run_id,
        "runner": provider,
        "complete": False,
        "parity": False,
        "capabilities": unavailable,
        "untestable": {"arm-readiness": dict(unavailable)},
        "missing_optional": {},
    }


def demonstrate_arm_readiness(
    provider: str,
    *,
    revision: str,
    fixture_digest: str,
    grading_rules_hash: str,
    control: ControlSpec,
    limits: TrialLimits,
    workspace: Path,
    page: Any,
    now: float,
    env: Mapping[str, str] | None = None,
    queue_db: Path | None = None,
) -> ArmReadinessReceipt:
    """Demonstrate local arm readiness against loopback fixtures and return a fixture-origin receipt."""
    lane = f"{provider}-readiness"
    run_id = f"readiness-{revision[:12]}"
    timeout = min(max(float(limits.timeout_seconds), 0.1), 5.0)

    boot_ok = doctor_ok = False
    with _readiness_service() as base_url:
        if base_url is not None:
            boot_ok = True
            try:
                doctor_ok = _probe_healthz(f"{base_url}healthz", timeout=timeout)
            except (OSError, URLError, HTTPException):
                doctor_ok = False
        browser_check, browser_report = _demonstrate_browser(page, base_url)

    service_ready = boot_ok and doctor_ok
    production = _production_scope(env, queue_db)
    base = _canonical_path(os.fspath(workspace))
    lane_root = Path(workspace) / lane
    datastore_root = lane_root / "db"
    evidence_root = lane_root / "evidence"
    evidence = _canonical_path(str(evidence_root))
    fresh = evidence is not None and not any(os.path.lexists(path) for path in evidence)
    paths = WorkspacePaths(str(lane_root), str(datastore_root), str(evidence_root), fresh)
    paths_safe = (
        isinstance(production, _ProductionScope)
        and base is not None
        and lane_root.parent == base[0]
        and not _is_production_path(base, production)
        and not _check_paths(paths, provider, production)
        and not datastore_root.is_symlink()
    )
    if paths_safe and fresh:
        try:
            evidence_root.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            paths = dataclasses.replace(paths, evidence_root_fresh=False)
        except OSError:
            paths_safe = False

    if paths_safe and paths.evidence_root_fresh:
        reset_check, datastore_evidence = _demonstrate_datastore(
            lane_root, datastore_root, lane=lane, run_id=run_id, control_id=control.control_id, env=env
        )
        evidence_check = _demonstrate_evidence(
            evidence_root,
            provider=provider,
            revision=revision,
            fixture_digest=fixture_digest,
            control_id=control.control_id,
            run_id=run_id,
            limits=limits,
            browser_report=browser_report,
            datastore_evidence=datastore_evidence,
            env=env,
        )
        cap_ok = {
            APP_SERVICES: service_ready,
            FIXTURES: reset_check.seed_ok and reset_check.query_ok,
            DATASTORE: reset_check.verified,
            BROWSER: browser_check.healthy,
            ARTIFACTS: evidence_check.collected and evidence_check.manifest_verified,
        }
        env_manifest = _build_readiness_manifest(
            provider=provider,
            lane=lane,
            run_id=run_id,
            scratch_paths=(str(lane_root), str(datastore_root), str(evidence_root)),
            cap_ok=cap_ok,
            browser_report=browser_report,
            datastore_evidence=datastore_evidence,
            env=env,
            queue_db=queue_db,
        )
    else:
        reset_check = ResetCheck(_RESET_COMMANDS, False, False, False, False, False, False)
        evidence_check = EvidenceCheck(False, False, ())
        env_manifest = _unavailable_manifest(provider, lane, run_id)

    return ArmReadinessReceipt(
        provider=provider,
        origin="fixture",
        revision=revision,
        fixture_digest=fixture_digest,
        recorded_at=now,
        control=control,
        browser=browser_check,
        reset=reset_check,
        grading_rules_hash=grading_rules_hash,
        limits=limits,
        boot=CommandCheck(commands=_BOOT_COMMANDS, healthy=boot_ok),
        doctor=CommandCheck(commands=_DOCTOR_COMMANDS, healthy=doctor_ok),
        service_ready=service_ready,
        evidence=evidence_check,
        env_manifest=env_manifest,
        paths=paths,
    )


def _blinding_error(provider: object) -> ValueError:
    safe_provider = provider if type(provider) is str else ""
    return ValueError(safe_reason("blinding_violation", "payload", safe_provider))


def _group_hex(value: object, length: int, chunk_bytes: int, *, provider: object = "pair") -> str:
    if type(value) is not str or not _hex(value, length):
        raise _blinding_error(provider) from None
    return bytes.fromhex(value).hex(":", chunk_bytes)


def _exact_mapping(value: object, keys: frozenset[str], provider: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise _blinding_error(provider) from None
    items = list(value.items())
    if len(items) != len(keys):
        raise _blinding_error(provider) from None
    out: dict[str, object] = {}
    for key, item in items:
        if type(key) is not str or key not in keys or key in out:
            raise _blinding_error(provider) from None
        out[key] = item
    return out


def _validated_text(value: object, provider: object) -> str:
    if type(value) is not str or not value.strip():
        raise _blinding_error(provider) from None
    return value


def _validated_grouped_hex(value: object, pattern: re.Pattern[str], provider: object) -> str:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise _blinding_error(provider) from None
    return value


def _validated_commands(value: object, provider: object) -> list[str]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise _blinding_error(provider) from None
    commands = list(value)
    if not commands or not all(type(item) is str and bool(item.strip()) for item in commands):
        raise _blinding_error(provider) from None
    return commands


def _validated_forbidden(forbidden_values: object, provider: object) -> tuple[str, ...]:
    if isinstance(forbidden_values, (str, bytes, bytearray)) or not isinstance(
        forbidden_values, (Sequence, set, frozenset)
    ):
        raise _blinding_error(provider) from None
    items: list[str] = []
    for item in forbidden_values:
        if type(item) is not str or not item.strip():
            raise _blinding_error(provider) from None
        items.append(item)
    return tuple(items)


def _has_host_path(text: str) -> bool:
    if _PRIVATE_PATH.search(text) is not None:
        return True
    return any(
        _SAFE_HTTP_ROUTE.search(text[: match.start()]) is None
        for match in _COLON_ABS_PATH.finditer(text)
    )


def _has_user_password(value: str) -> bool:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"', "`"):
        value = value[1:-1]
    _, sep, password = value.partition(":")
    return bool(sep and password)


def _scan_shell_word(text: str, start: int) -> str:
    chars: list[str] = []
    pos = start
    length = len(text)
    while pos < length:
        ch = text[pos]
        if ch in _SHELL_WORD_STOP:
            break
        if ch in ("'", "`"):
            quote = ch
            pos += 1
            while pos < length and text[pos] != quote:
                chars.append(text[pos])
                pos += 1
            if pos < length:
                pos += 1
        elif ch == '"':
            pos += 1
            while pos < length and text[pos] != '"':
                if text[pos] == "\\" and pos + 1 < length:
                    pos += 1
                chars.append(text[pos])
                pos += 1
            if pos < length:
                pos += 1
        elif ch == "\\" and pos + 1 < length:
            pos += 1
            chars.append(text[pos])
            pos += 1
        else:
            chars.append(ch)
            pos += 1
    return "".join(chars)


def _has_inline_user_credential(text: str) -> bool:
    for match in _INLINE_USER_FLAG.finditer(text):
        word = _scan_shell_word(text, match.end())
        _, sep, password = word.partition(":")
        if sep and password:
            return True
    return False


def _has_command_user_credential(commands: Sequence[str]) -> bool:
    for index, arg in enumerate(commands):
        lstripped = arg.lstrip()
        prefix_match = _USER_FLAG_PREFIX.match(lstripped)
        if prefix_match is not None:
            inline_value = prefix_match.group(1)
            if inline_value.strip():
                if inline_value.lstrip()[:1] not in ("'", '"', "`") and _has_user_password(inline_value):
                    return True
            elif index + 1 < len(commands) and _has_user_password(commands[index + 1]):
                return True
            continue

        if (
            len(lstripped) > 2
            and lstripped[:2] in ("-u", "-U")
            and _USER_FLAG_ONLY.match(lstripped.rstrip()) is None
            and lstripped[2] not in ("'", '"', "`")
            and _has_user_password(lstripped[2:])
        ):
            return True

        trailing_match = _USER_FLAG_TRAILING.search(arg.rstrip())
        if trailing_match is not None and index + 1 < len(commands):
            has_eq = trailing_match.group(1) is not None
            next_arg = commands[index + 1]
            if not has_eq and next_arg.strip() == "=":
                if index + 2 < len(commands) and _has_user_password(commands[index + 2]):
                    return True
            elif not has_eq and next_arg.lstrip().startswith("="):
                if _has_user_password(next_arg.lstrip()[1:]):
                    return True
            elif _has_user_password(next_arg):
                return True
    return False


def _has_unsafe_text(text: str, forbidden: tuple[str, ...]) -> bool:
    return (
        redact(text) != text
        or _UNSAFE_NEWLINE.search(text) is not None
        or _has_host_path(text)
        or _CREDENTIAL_OPTION.search(text) is not None
        or _PROVIDER_HINT.search(text) is not None
        or _UNGROUPED_HEX.search(text) is not None
        or any(item in text for item in forbidden)
    )


def assert_blinded_payload(
    payload: object, *, forbidden_values: Sequence[str] = (), provider: str = "pair"
) -> dict[str, object]:
    """Validate and normalize a blinded arm payload, raising a safe ValueError on any violation."""
    forbidden = _validated_forbidden(forbidden_values, provider)
    raw = _exact_mapping(payload, _BLINDED_KEYS, provider)
    raw_control = _exact_mapping(raw["control"], _BLINDED_CONTROL_KEYS, provider)
    raw_browser = _exact_mapping(raw["browser"], _BLINDED_BROWSER_KEYS, provider)
    raw_limits = _exact_mapping(raw["limits"], _BLINDED_LIMITS_KEYS, provider)

    revision = _validated_grouped_hex(raw["revision"], _GROUPED_SHA1, provider)
    fixture_digest = _validated_grouped_hex(raw["fixture_digest"], _GROUPED_SHA256, provider)
    grading_rules_hash = _validated_grouped_hex(raw["grading_rules_hash"], _GROUPED_SHA256, provider)
    control_id = _validated_text(raw_control["control_id"], provider)
    case_bundle_hash = _validated_grouped_hex(raw_control["case_bundle_hash"], _GROUPED_SHA256, provider)
    profile = _validated_text(raw_browser["profile"], provider)

    raw_signals = raw_browser["signals"]
    if (
        isinstance(raw_signals, (str, bytes, bytearray))
        or not isinstance(raw_signals, Sequence)
        or not all(type(item) is str for item in raw_signals)
        or tuple(raw_signals) != REQUIRED_BROWSER_SIGNALS
    ):
        raise _blinding_error(provider) from None

    limits: dict[str, int] = {}
    for name, cap in _BLINDED_LIMIT_CAPS:
        limit = raw_limits[name]
        if type(limit) is not int or not 0 < limit <= cap:
            raise _blinding_error(provider) from None
        limits[name] = limit

    boot = _validated_commands(raw["boot"], provider)
    doctor = _validated_commands(raw["doctor"], provider)
    reset = _validated_commands(raw["reset"], provider)

    normalized: dict[str, object] = {
        "revision": revision,
        "fixture_digest": fixture_digest,
        "grading_rules_hash": grading_rules_hash,
        "control": {"control_id": control_id, "case_bundle_hash": case_bundle_hash},
        "browser": {"profile": profile, "signals": list(REQUIRED_BROWSER_SIGNALS)},
        "limits": limits,
        "boot": boot,
        "doctor": doctor,
        "reset": reset,
    }
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)
    command_sequences = (boot, doctor, reset)
    command_texts = tuple(" ".join(commands) for commands in command_sequences if len(commands) > 1)
    leaf_texts = (
        revision,
        fixture_digest,
        grading_rules_hash,
        control_id,
        case_bundle_hash,
        profile,
        *REQUIRED_BROWSER_SIGNALS,
        *boot,
        *doctor,
        *reset,
    )
    if (
        _has_unsafe_text(canonical, forbidden)
        or any(_has_unsafe_text(text, forbidden) or _has_inline_user_credential(text) for text in leaf_texts)
        or any(_has_unsafe_text(text, forbidden) for text in command_texts)
        or any(_has_command_user_credential(commands) for commands in command_sequences)
    ):
        raise _blinding_error(provider) from None
    return normalized


def blinded_arm_payload(
    receipt: ArmReadinessReceipt, *, forbidden_values: Sequence[str] = ()
) -> dict[str, object]:
    """Build and validate a provider-free, path-free blinded task payload from an arm receipt."""
    if not isinstance(receipt, ArmReadinessReceipt):
        raise _blinding_error("pair") from None
    provider = receipt.provider
    if (
        not isinstance(receipt.control, ControlSpec)
        or not isinstance(receipt.browser, BrowserCheck)
        or not isinstance(receipt.limits, TrialLimits)
        or not isinstance(receipt.boot, CommandCheck)
        or not isinstance(receipt.doctor, CommandCheck)
        or not isinstance(receipt.reset, ResetCheck)
        or not isinstance(receipt.boot.commands, tuple)
        or not isinstance(receipt.doctor.commands, tuple)
        or not isinstance(receipt.reset.commands, tuple)
    ):
        raise _blinding_error(provider) from None
    payload: dict[str, object] = {
        "revision": _group_hex(receipt.revision, 40, 4, provider=provider),
        "fixture_digest": _group_hex(receipt.fixture_digest, 64, 8, provider=provider),
        "grading_rules_hash": _group_hex(receipt.grading_rules_hash, 64, 8, provider=provider),
        "control": {
            "control_id": receipt.control.control_id,
            "case_bundle_hash": _group_hex(receipt.control.case_bundle_hash, 64, 8, provider=provider),
        },
        "browser": {
            "profile": receipt.browser.profile,
            "signals": list(REQUIRED_BROWSER_SIGNALS),
        },
        "limits": {
            "timeout_seconds": receipt.limits.timeout_seconds,
            "result_bytes": receipt.limits.result_bytes,
            "bundle_bytes": receipt.limits.bundle_bytes,
        },
        "boot": list(receipt.boot.commands),
        "doctor": list(receipt.doctor.commands),
        "reset": list(receipt.reset.commands),
    }
    return assert_blinded_payload(payload, forbidden_values=forbidden_values, provider=provider)
