"""Readiness receipt schema and constants for QA provider trials (docs/architecture/qa-provider-trial.md)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from lib.qa_capabilities import APP_SERVICES, ARTIFACTS, BROWSER, DATASTORE, FIXTURES
from lib.qa_trial_limits import MAX_ARM_TIMEOUT_SECONDS, MAX_BUNDLE_BYTES, MAX_RESULT_BYTES, TRIAL_PROVIDERS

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
    "REQUIRED_CAPABILITIES",
    "ReadinessRefusal",
    "ResetCheck",
    "TRIAL_PROVIDERS",
    "TrialLimits",
    "VALID_TARGETS",
    "WorkspacePaths",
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
