from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
from types import MappingProxyType
from typing import TypeVar

from lib import qa_capabilities, routing_settings
from lib.factory_md import QA_PROFILES, QA_RUNNERS, QaConfig, QaRunner
from lib.project_identity import InvalidRepoError, normalize_repo
from lib.qa_runner_policy import (
    MAX_RECORD_LENGTH,
    MAX_REVISION,
    MAX_TOKEN_LENGTH,
    MIXED_LANE_RUNNERS,
    MIXED_POLICY_SCHEME,
    MIXED_PROVIDERS,
    assignment_unit,
    decide_qa_runner,
    parse_assignment_record,
)
from lib.qa_runners.gemini_trial import NEON_LOW
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS
from lib.role_router import RoutingConfig, ShareTable, central_pool, family_for
from lib.schema import EFFORTS, MODEL_TOKEN

MIXED_QA_RUNNERS = MIXED_PROVIDERS
_GEMINI_TRIAL_PROFILE = ("gemini-4-neon", "low")
_HARNESSES = {name: name.removesuffix("-cloud") for name in MIXED_QA_RUNNERS}
_ALIASES = {alias: name for name, harness in _HARNESSES.items() for alias in (name, harness)}
_PROJECT_CLOUD_RUNNERS = frozenset(QA_RUNNERS) - {"local-docker"}


def canonical_provider(raw: str) -> str | None:
    return _ALIASES.get(raw.strip().lower()) if isinstance(raw, str) else None


@dataclass(frozen=True)
class QaProfile:
    provider: str
    harness: str
    model: str
    effort: str


@dataclass(frozen=True)
class SavedQaMix:
    version: int | None
    shares_defaults: bool
    shares: tuple[tuple[str, int], ...]
    profiles: tuple[QaProfile, ...]
    off: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "shares", tuple((name, weight) for name, weight in self.shares))
        object.__setattr__(self, "profiles", tuple(self.profiles))
        object.__setattr__(self, "off", frozenset(self.off))


@dataclass(frozen=True)
class ProjectMixOptIn:
    enabled: bool
    policy_revision: int
    allowed_environments: Mapping[str, str]
    saved_version: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_environments", MappingProxyType(dict(self.allowed_environments)))


@dataclass(frozen=True)
class ProviderReadiness:
    provider: str
    capable: bool
    environment: str
    model: str
    effort: str
    recorded_at: float
    capabilities: Mapping[str, str]
    source: str = "measured"
    qualification: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "capabilities", MappingProxyType(dict(self.capabilities)))


@dataclass(frozen=True)
class ReaderSupport:
    reader: str
    schemes: frozenset[str]


@dataclass(frozen=True)
class WorkerSupport:
    """Lane ``(model, effort)`` pairs a worker build can launch; a ``None`` effort sends the model only."""

    runner: str
    profiles: frozenset[tuple[str, str | None]]


@dataclass(frozen=True)
class PolicyRefusal:
    code: str
    field: str
    provider: str | None
    reason: str


@dataclass(frozen=True)
class StagedAllocationCandidate:
    repo: str
    saved_version: int
    opt_in: ProjectMixOptIn
    policy_version: str
    input_fingerprint: str
    weights: tuple[tuple[str, int], ...]
    profiles: tuple[QaProfile, ...]
    gate: str
    visual_hold: bool

    @property
    def policy_revision(self) -> int:
        return self.opt_in.policy_revision

    @property
    def allowed_environments(self) -> Mapping[str, str]:
        return self.opt_in.allowed_environments

    def to_record(self) -> dict:
        return json.loads(json.dumps(self, default=_json_value, allow_nan=False))

    @classmethod
    def from_record(cls, record: Mapping) -> StagedAllocationCandidate:
        values = dict(record)
        values["opt_in"] = ProjectMixOptIn(**record["opt_in"])
        weights = sorted(record["weights"], key=lambda pair: MIXED_QA_RUNNERS.index(pair[0]))
        profiles = sorted(record["profiles"], key=lambda p: MIXED_QA_RUNNERS.index(p["provider"]))
        values["weights"] = tuple((name, weight) for name, weight in weights)
        values["profiles"] = tuple(QaProfile(**p) for p in profiles)
        candidate = cls(**values)
        version, _ = _policy_identity(
            candidate.saved_version, candidate.opt_in, candidate.weights, candidate.profiles,
            candidate.gate, candidate.visual_hold,
        )
        if version != candidate.policy_version:
            raise ValueError("Mixed QA record differs from its policy version")
        return candidate


@dataclass(frozen=True)
class MixedQaDecision:
    unit: str
    policy_version: str
    assignment_id: str
    draw: int
    requested: tuple[tuple[str, int], ...]
    selected: str
    environment: str
    model: str
    effort: str
    fallbacks: tuple[str, ...]

    def record(self) -> dict:
        record = {
            "unit": self.unit,
            "policy_version": self.policy_version,
            "assignment_id": self.assignment_id,
            "draw": f"{self.draw:016x}",
            "requested": [{"runner": name, "weight": weight} for name, weight in self.requested],
            "selected": {
                "runner": self.selected, "environment": self.environment, "model": self.model, "effort": self.effort,
            },
            "fallbacks": list(self.fallbacks),
        }
        if len(json.dumps(record, allow_nan=False)) > MAX_RECORD_LENGTH:
            raise ValueError(f"Mixed QA record exceeds {MAX_RECORD_LENGTH} characters")
        return record


@dataclass(frozen=True)
class PreviewDistribution:
    total: int
    requested: tuple[tuple[str, int], ...]
    counts: tuple[tuple[str, int], ...]
    observed: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class StagingResult:
    status: str
    candidate: StagedAllocationCandidate | None
    refusals: tuple[PolicyRefusal, ...]
    effective_gate: str | None
    gate_weakened: bool = False


@dataclass(frozen=True)
class CandidateVerification:
    valid: bool
    refusals: tuple[PolicyRefusal, ...]


@dataclass(frozen=True)
class EffectivePreview:
    status: str
    runner: str | None
    assignment_record: dict | None
    candidate: StagedAllocationCandidate | None
    refusals: tuple[PolicyRefusal, ...]
    effective_gate: str | None
    gate_weakened: bool = False


def _percentage(share: float) -> int:
    if type(share) not in (float, int) or not 0 <= share <= 1 or round(share * 100) / 100 != share:
        raise ValueError("QA share must represent a whole percentage from 0 to 100")
    return round(share * 100)


def saved_mix_from_live_routing(effective_config: RoutingConfig, share_table: ShareTable) -> SavedQaMix:
    shares = tuple((canonical_provider(s.harness) or s.harness, _percentage(s.share)) for s in share_table.qa)
    profiles = tuple(
        QaProfile(canonical_provider(c.harness) or c.harness, c.harness, c.model or "", c.effort or "")
        for c in central_pool(effective_config, "qa") if c.harness not in share_table.qa_off
    )
    return SavedQaMix(share_table.version, share_table.shares_defaults, shares, profiles, share_table.qa_off)


def read_saved_qa_mix(connection: sqlite3.Connection, base_config: RoutingConfig) -> SavedQaMix:
    return saved_mix_from_live_routing(*routing_settings.live_routing(connection, base_config))


T = TypeVar("T")


def _by_provider(
    entries: Iterable[tuple[str, T]], field: str, errors: list[PolicyRefusal]
) -> dict[str, T]:
    result: dict[str, T] = {}
    for raw, value in entries:
        name = canonical_provider(raw)
        if name is None:
            errors.append(PolicyRefusal("unsupported_provider", field, None, "Unknown cloud QA provider"))
        elif name in result:
            errors.append(PolicyRefusal("ambiguous_precedence", field, name, "Provider is specified twice"))
        else:
            result[name] = value
    return result


def _time(value: object) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def _token(value: str) -> bool:
    return isinstance(value, str) and len(value) <= MAX_TOKEN_LENGTH and MODEL_TOKEN.fullmatch(value) is not None


def _exact_profile(name: str, profile: QaProfile) -> bool:
    if profile.harness != _HARNESSES[name] or not _token(profile.model) or profile.effort not in EFFORTS:
        return False
    family, hint = family_for(profile.harness, profile.model)
    return family is not None and hint in (None, family)


def _provider_refusals(
    name: str, profile: QaProfile | None, env: str, runner: QaRunner | None, receipt: ProviderReadiness | None,
) -> Iterable[PolicyRefusal]:
    if profile is None or not _exact_profile(name, profile):
        yield PolicyRefusal("invalid_profile", "profiles", name, "Exact saved QA profile is required")
        return
    if not _token(env):
        yield PolicyRefusal("environment_denied", "allowed_environments", name, "No permitted environment")
    if runner and runner.environment != env:
        yield PolicyRefusal(
            "environment_conflict", "qa.runners.environment", name, "Runner environment conflicts with project opt-in"
        )
    if runner and runner.model is not None and runner.model != profile.model:
        yield PolicyRefusal(
            "ambiguous_precedence", "qa.runners.model", name, "Runner model conflicts with saved profile"
        )
    if receipt is None or receipt.capable is not True:
        yield PolicyRefusal("unavailable", "readiness", name, "Provider readiness is missing or negative")
    elif not _time(receipt.recorded_at):
        yield PolicyRefusal("invalid_time", "readiness.recorded_at", name, "Invalid readiness timestamp")
    elif (receipt.environment, receipt.model, receipt.effort) != (env, profile.model, profile.effort):
        yield PolicyRefusal(
            "profile_mismatch", "readiness", name, "Readiness does not cover the permitted environment and saved profile"
        )


def _json_value(value):
    if isinstance(value, Mapping):
        return dict(value)
    return {f.name: getattr(value, f.name) for f in fields(value)}


def _digest(*values: object) -> str:
    payload = json.dumps(values, default=_json_value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _policy_identity(
    version: int, project: ProjectMixOptIn, weights: tuple[tuple[str, int], ...],
    profiles: tuple[QaProfile, ...], gate: str, visual_hold: bool,
) -> tuple[str, str]:
    revision = project.policy_revision
    policy = _digest(version, revision, weights, profiles, project.allowed_environments, gate, visual_hold)
    return f"{MIXED_POLICY_SCHEME}:s{version}:r{revision}:{policy[:16]}", policy


def _supported_project(qa: QaConfig | None) -> bool:
    if qa is None or qa.shootout or qa.profile not in QA_PROFILES:
        return False
    names = [r.name for r in qa.runners]
    return 1 <= len(names) <= 2 and len(set(names)) == len(names) and set(names) <= _PROJECT_CLOUD_RUNNERS


def stage_mixed_allocation(
    *,
    repo: str,
    qa: QaConfig | None,
    saved_mix: SavedQaMix,
    opt_in: ProjectMixOptIn | None,
    readiness: tuple[ProviderReadiness, ...],
) -> StagingResult:
    gate = qa.gate if qa else None
    if opt_in is None or opt_in.enabled is not True:
        return StagingResult("not_opted_in", None, (), gate)
    errors: list[PolicyRefusal] = []
    if not _supported_project(qa):
        error = PolicyRefusal("unsupported_config", "qa", None, "A cloud QA project is required")
        return StagingResult("refused", None, (error,), gate)
    try:
        repo = normalize_repo(repo.strip())
    except InvalidRepoError:
        errors.append(PolicyRefusal("invalid_repo", "repo", None, "Expected an owner and repository name"))
    if qa.allocation is not None:
        errors.append(PolicyRefusal("ambiguous_precedence", "qa.allocation", None, "Project allocation is already set"))
    revision = opt_in.policy_revision
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
        errors.append(PolicyRefusal("invalid_revision", "policy_revision", None, "Invalid allocation revision"))
    version = saved_mix.version
    if type(version) is not int or version < 1 or saved_mix.shares_defaults:
        errors.append(PolicyRefusal("missing_mix", "version", None, "Explicit saved QA shares are required"))
    pin = opt_in.saved_version
    if pin is not None and (type(pin) is not int or pin != version):
        if type(pin) is int and type(version) is int and pin < version:
            errors.append(PolicyRefusal("stale_mix", "saved_version", None, "QA mix was saved again after the pin"))
        else:
            errors.append(
                PolicyRefusal("version_mismatch", "saved_version", None, "Saved routing version differs from pin")
            )

    shares = _by_provider(saved_mix.shares, "shares", errors)
    pool = _by_provider(((p.provider, p) for p in saved_mix.profiles), "profiles", errors)
    environments = _by_provider(opt_in.allowed_environments.items(), "allowed_environments", errors)
    ready = _by_provider(((r.provider, r) for r in readiness), "readiness", errors)
    runners = _by_provider(((r.name, r) for r in qa.runners), "qa.runners", errors)
    if any(type(w) is not int or not 0 <= w <= 100 for w in shares.values()) or sum(shares.values()) != 100:
        errors.append(PolicyRefusal("invalid_weights", "shares", None, "Saved percentages must total 100"))

    off = sorted(canonical_provider(raw) or raw for raw in saved_mix.off)
    for name in MIXED_QA_RUNNERS:
        if name not in shares:
            errors.append(PolicyRefusal("missing_share", "shares", name, "Provider has no saved percentage"))
            continue
        profile = None if name in off else pool.get(name)
        errors.extend(_provider_refusals(name, profile, environments.get(name, ""), runners.get(name), ready.get(name)))
    if errors:
        return StagingResult("refused", None, tuple(errors), gate)

    assert version is not None
    weights = tuple((name, shares[name]) for name in MIXED_QA_RUNNERS)
    profiles = tuple(replace(pool[name], provider=name) for name in MIXED_QA_RUNNERS)
    project = replace(opt_in, allowed_environments=environments)
    policy_version, policy = _policy_identity(version, project, weights, profiles, qa.gate, qa.visual_hold)
    receipts = {name: replace(r, provider=name) for name, r in ready.items()}
    fingerprint = _digest(repo, policy_version, policy, project, qa, off, receipts)
    candidate = StagedAllocationCandidate(
        repo, version, project, policy_version, fingerprint, weights, profiles, qa.gate, qa.visual_hold,
    )
    return StagingResult("staged", candidate, (), gate)


def verify_candidate(
    candidate: StagedAllocationCandidate,
    *,
    repo: str,
    qa: QaConfig | None,
    saved_mix: SavedQaMix,
    opt_in: ProjectMixOptIn | None,
    readiness: tuple[ProviderReadiness, ...],
) -> CandidateVerification:
    current = stage_mixed_allocation(repo=repo, qa=qa, saved_mix=saved_mix, opt_in=opt_in, readiness=readiness)
    if current.candidate is not None and current.candidate == candidate:
        return CandidateVerification(True, ())
    changed = PolicyRefusal("inputs_changed", "candidate", None, "Stage a fresh proposal")
    return CandidateVerification(False, (changed, *current.refusals))


def _select_from_draw(draw: int, weights: tuple[tuple[str, int], ...]) -> str:
    scaled = draw * sum(weight for _, weight in weights)
    cumulative = 0
    for runner, weight in weights:
        cumulative += weight
        if scaled < cumulative * (1 << 64):
            return runner
    raise ValueError("Weights did not cover the 64-bit draw")


def _candidate_unit(candidate: StagedAllocationCandidate, repo: str, ticket: str) -> str:
    unit = assignment_unit(repo, ticket)
    if unit.partition("#")[0] != candidate.repo:
        raise ValueError("Repository differs from staged project")
    return unit


def _decide(candidate: StagedAllocationCandidate, unit: str) -> MixedQaDecision:
    key = f"{candidate.policy_version}\x1f{unit}"
    digest = hashlib.sha256(f"{MIXED_POLICY_SCHEME}\x1f{key}".encode()).digest()
    draw = int.from_bytes(digest[:8], "big")
    selected = _select_from_draw(draw, candidate.weights)
    profile = next(p for p in candidate.profiles if p.provider == selected)
    return MixedQaDecision(
        unit=unit,
        policy_version=candidate.policy_version,
        assignment_id=hashlib.sha256(key.encode()).hexdigest()[:16],
        draw=draw,
        requested=candidate.weights,
        selected=selected,
        environment=candidate.allowed_environments[selected],
        model=profile.model,
        effort=profile.effort,
        fallbacks=tuple(name for name in MIXED_QA_RUNNERS if name != selected),
    )


def decide_mixed_qa_runner(candidate: StagedAllocationCandidate, repo: str, ticket: str) -> MixedQaDecision:
    return _decide(candidate, _candidate_unit(candidate, repo, ticket))


def preview_distribution(
    candidate: StagedAllocationCandidate, tickets: Iterable[tuple[str, str]],
) -> PreviewDistribution:
    units = {_candidate_unit(candidate, repo, ticket) for repo, ticket in tickets}
    counts = dict.fromkeys(MIXED_QA_RUNNERS, 0)
    for unit in units:
        counts[_decide(candidate, unit).selected] += 1
    total = len(units)
    observed = tuple((name, count * 100 / total if total else 0.0) for name, count in counts.items())
    return PreviewDistribution(total, candidate.weights, tuple(counts.items()), observed)


def _readiness_refusals(
    qa: QaConfig, readiness: tuple[ProviderReadiness, ...], now: float, max_age_seconds: float, browser: bool,
) -> Iterable[PolicyRefusal]:
    if not _time(now) or not _time(max_age_seconds) or max_age_seconds < 0:
        yield PolicyRefusal("invalid_time", "now", None, "Invalid preview clock or maximum age")
        return
    required = [name for name, needed in qa_capabilities.describe(qa, browser=browser).items() if needed]
    for receipt in readiness:
        name = canonical_provider(receipt.provider)
        if name is None or not _time(receipt.recorded_at):
            continue
        if receipt.recorded_at > now:
            yield PolicyRefusal("future_readiness", "readiness.recorded_at", name, "Readiness is dated in the future")
        elif now - receipt.recorded_at > max_age_seconds:
            yield PolicyRefusal("stale_readiness", "readiness.recorded_at", name, "Readiness is older than allowed")
        if receipt.source != qa_capabilities.MEASURED:
            yield PolicyRefusal("unmeasured_readiness", "readiness.source", name, "Readiness was not measured")
        if any(receipt.capabilities.get(c) != qa_capabilities.MEASURED for c in required):
            yield PolicyRefusal(
                "incomplete_capabilities", "readiness.capabilities", name, "A required QA capability is not measured"
            )


def _current_policy(qa: QaConfig | None, repo: str, ticket: str) -> EffectivePreview:
    if qa is None:
        return EffectivePreview("no_qa", None, None, None, (), None)
    ordered = qa.runners[0].name if qa.runners else None
    try:
        decision = decide_qa_runner(qa, repo, ticket)
    except ValueError:
        error = PolicyRefusal("invalid_allocation", "qa.allocation", None, "Project allocation cannot assign a runner")
        return EffectivePreview("ordered", ordered, None, None, (error,), qa.gate)
    if decision is None:
        return EffectivePreview("ordered", ordered, None, None, (), qa.gate)
    return EffectivePreview("weighted", decision.selected, decision.record(), None, (), qa.gate)


def _staged_refusals(
    repo: str, qa: QaConfig | None, saved_mix: SavedQaMix, opt_in: ProjectMixOptIn,
    readiness: tuple[ProviderReadiness, ...], now: float, max_age_seconds: float, browser: bool,
) -> tuple[StagedAllocationCandidate | None, tuple[PolicyRefusal, ...]]:
    staged = stage_mixed_allocation(repo=repo, qa=qa, saved_mix=saved_mix, opt_in=opt_in, readiness=readiness)
    refusals = staged.refusals
    if qa is not None:
        refusals += tuple(_readiness_refusals(qa, readiness, now, max_age_seconds, browser))
    return staged.candidate, refusals


def preview_effective_policy(
    *,
    repo: str,
    ticket: str,
    qa: QaConfig | None,
    saved_mix: SavedQaMix,
    opt_in: ProjectMixOptIn | None,
    readiness: tuple[ProviderReadiness, ...],
    now: float,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    browser: bool = False,
) -> EffectivePreview:
    current = _current_policy(qa, repo, ticket)
    if opt_in is None or opt_in.enabled is not True:
        return current
    candidate, refusals = _staged_refusals(repo, qa, saved_mix, opt_in, readiness, now, max_age_seconds, browser)
    if candidate is None or refusals:
        return replace(current, status="refused", refusals=refusals)
    decision = decide_mixed_qa_runner(candidate, repo, ticket)
    return EffectivePreview("mixed", decision.selected, decision.record(), candidate, (), qa.gate)


def _lane_profile(profile: QaProfile, worker: WorkerSupport | None) -> tuple[str, str | None, str] | None:
    if worker is None:
        return None
    if profile.provider == "gemini-cloud":
        pinned = (profile.model, profile.effort) == _GEMINI_TRIAL_PROFILE and (NEON_LOW, None) in worker.profiles
        return (NEON_LOW, None, "pinned") if pinned else None
    if (profile.model, profile.effort) in worker.profiles:
        return profile.model, profile.effort, "sent"
    if (profile.model, None) in worker.profiles:
        return profile.model, None, "omitted"
    return None


def _activation_refusals(
    saved_mix: SavedQaMix,
    readiness: tuple[ProviderReadiness, ...],
    readers: tuple[ReaderSupport, ...],
    workers: tuple[WorkerSupport, ...],
) -> tuple[list[PolicyRefusal], dict[str, tuple[str, str | None, str]]]:
    errors: list[PolicyRefusal] = []
    for receipt in readiness:
        name = canonical_provider(receipt.provider)
        if name is not None and not _token(receipt.qualification):
            errors.append(
                PolicyRefusal("unqualified", "readiness.qualification", name, "Hosted qualification is missing")
            )
    if not readers:
        errors.append(PolicyRefusal("incompatible_reader", "readers", None, "No assignment reader was declared"))
    for reader in readers:
        if MIXED_POLICY_SCHEME not in reader.schemes:
            errors.append(PolicyRefusal("incompatible_reader", "readers", None, "A reader cannot parse mixed records"))
    by_runner: dict[str, WorkerSupport] = {}
    for worker in workers:
        if worker.runner in by_runner:
            errors.append(PolicyRefusal("ambiguous_precedence", "workers", None, "Worker runner is declared twice"))
        else:
            by_runner[worker.runner] = worker
    lanes = {}
    for profile in saved_mix.profiles:
        name = canonical_provider(profile.provider)
        if name is None:
            continue
        lane = _lane_profile(replace(profile, provider=name), by_runner.get(MIXED_LANE_RUNNERS[name]))
        if lane is None:
            errors.append(
                PolicyRefusal("incompatible_worker", "workers", name, "No worker can launch the saved profile")
            )
        else:
            lanes[name] = lane
    return errors, lanes


def resolve_activation(
    *,
    repo: str,
    ticket: str,
    qa: QaConfig | None,
    saved_mix: SavedQaMix,
    opt_in: ProjectMixOptIn | None,
    readiness: tuple[ProviderReadiness, ...],
    readers: tuple[ReaderSupport, ...],
    workers: tuple[WorkerSupport, ...],
    now: float,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    browser: bool = False,
) -> EffectivePreview:
    """Return the policy that governs ``ticket``: the activated mix, or the project's current policy on any refusal."""
    current = _current_policy(qa, repo, ticket)
    if opt_in is None or opt_in.enabled is not True:
        return current
    candidate, refusals = _staged_refusals(repo, qa, saved_mix, opt_in, readiness, now, max_age_seconds, browser)
    errors, lanes = _activation_refusals(saved_mix, readiness, readers, workers)
    refusals += tuple(errors)
    if candidate is None or refusals:
        return replace(current, status="refused", refusals=refusals)
    decision = decide_mixed_qa_runner(candidate, repo, ticket)
    profile = next(p for p in candidate.profiles if p.provider == decision.selected)
    receipt = next(r for r in readiness if canonical_provider(r.provider) == decision.selected)
    model, effort, effort_kind = lanes[decision.selected]
    runner = MIXED_LANE_RUNNERS[decision.selected]
    record = {
        "scheme": MIXED_POLICY_SCHEME,
        "policy_version": decision.policy_version,
        "assignment_id": decision.assignment_id,
        "unit": decision.unit,
        "draw": f"{decision.draw:016x}",
        "requested": [{"runner": name, "weight": weight} for name, weight in decision.requested],
        "profile": {"provider": profile.provider, "harness": profile.harness, "model": profile.model,
                    "effort": profile.effort},
        "selected": {"runner": runner, "environment": decision.environment, "model": model, "effort": effort,
                     "effort_kind": effort_kind},
        "qualification": receipt.qualification,
        "fallbacks": [
            {"runner": r.name, "environment": r.environment, "model": r.model} for r in qa.runners if r.name != runner
        ],
    }
    parse_assignment_record(record)
    return EffectivePreview("mixed", runner, record, candidate, (), qa.gate)
