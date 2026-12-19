"""Pure deterministic cloud QA runner assignment from project weights.

Assigns a ticket unit (``<repo>#<ticket>``) to one of a project's configured
cloud QA runners using only pre-outcome inputs: normalized repository slug,
ticket id, policy revision and canonical-order weights. Returns ``None`` when
``qa.allocation`` is absent so projects without opt-in keep their existing
runner order.

A zero-weight runner is never drawn as the selected runner, but it stays a
configured runner, so it is still listed among the eligible fallbacks.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from lib.factory_md import QA_ALLOCATION_MAX_REVISION as MAX_REVISION
from lib.factory_md import QA_RUNNERS, QaAllocation, QaConfig, QaRunner
from lib.load import is_strict_int
from lib.schema import EFFORTS
from lib.types import ticket_id

POLICY_SCHEME = "qa-alloc/v1"
MIXED_POLICY_SCHEME = "qa-mixed-alloc/v1"
ASSIGNMENT_SCHEMES = (POLICY_SCHEME, MIXED_POLICY_SCHEME)
MIXED_PROVIDERS = ("claude-cloud", "cursor-cloud", "gemini-cloud")
MIXED_LANE_RUNNERS = {"claude-cloud": "claude-cloud", "cursor-cloud": "cursor-cloud", "gemini-cloud": "gemini-trial"}
EFFORT_KINDS = ("sent", "omitted", "pinned")
_EXPRESSIBLE_KINDS = {"claude-cloud": ("omitted",), "cursor-cloud": ("sent", "omitted"), "gemini-trial": ("pinned",)}
MAX_UNIT_LENGTH = 200
MAX_TOKEN_LENGTH = 64
MAX_RECORD_LENGTH = 1024
_UNIT_SCALE = 1 << 64
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TOKEN = re.compile(rf"^[A-Za-z0-9][A-Za-z0-9._:-]{{0,{MAX_TOKEN_LENGTH - 1}}}$")
_CLOUD_RUNNERS = frozenset(name for name in QA_RUNNERS if name != "local-docker")
_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_VERSIONS = {
    POLICY_SCHEME: re.compile(r"^qa-alloc/v1:r([1-9][0-9]{0,9}):[0-9a-f]{12}$"),
    MIXED_POLICY_SCHEME: re.compile(r"^qa-mixed-alloc/v1:s[1-9][0-9]{0,18}:r[1-9][0-9]{0,9}:[0-9a-f]{16}$"),
}
_KEYS = {
    POLICY_SCHEME: ("policy_version", "revision", "assignment_id", "unit", "requested", "selected", "fallbacks"),
    MIXED_POLICY_SCHEME: (
        "scheme", "policy_version", "assignment_id", "unit", "draw", "requested", "profile", "selected",
        "qualification", "fallbacks",
    ),
}


@dataclass(frozen=True)
class QaRunnerDecision:
    selected: str
    unit: str
    revision: int
    policy_version: str
    assignment_id: str
    requested: tuple[tuple[str, int], ...]
    environment: str
    model: str | None
    fallbacks: tuple[QaRunner, ...]

    def record(self) -> dict[str, Any]:
        """Return the JSON-safe fields downstream reconciliation stores for this decision."""
        return {
            "policy_version": self.policy_version,
            "revision": self.revision,
            "assignment_id": self.assignment_id,
            "unit": self.unit,
            "requested": [{"runner": runner, "weight": weight} for runner, weight in self.requested],
            "selected": {"runner": self.selected, "environment": self.environment, "model": self.model},
            "fallbacks": [
                {"runner": runner.name, "environment": runner.environment, "model": runner.model}
                for runner in self.fallbacks
            ],
        }


def assignment_unit(repo: str, ticket: str) -> str:
    """Return the normalized assignment unit ``<repo>#<ticket>`` for one ticket."""
    if not isinstance(repo, str) or _CONTROL.search(repo) is not None:
        raise ValueError("repo must be a string without control characters")
    repo_norm = repo.strip().lower()
    if _REPO_SLUG.fullmatch(repo_norm) is None:
        raise ValueError(f"invalid repo slug {repo!r}")
    if not isinstance(ticket, str) or _CONTROL.search(ticket) is not None:
        raise ValueError("ticket must be a string without control characters")
    ticket_norm = ticket_id(ticket.strip())
    unit = f"{repo_norm}#{ticket_norm}"
    if len(unit) > MAX_UNIT_LENGTH:
        raise ValueError(f"assignment unit exceeds {MAX_UNIT_LENGTH} characters")
    return unit


def _canonical_weights(
    allocation: QaAllocation, configured: set[str] | None = None
) -> tuple[tuple[str, int], ...]:
    if not is_strict_int(allocation.revision) or not 1 <= allocation.revision <= MAX_REVISION:
        raise ValueError(f"qa.allocation.revision must be an integer from 1 to {MAX_REVISION}")
    if not allocation.weights:
        raise ValueError("qa.allocation.weights must be non-empty")
    by_runner: dict[str, int] = {}
    for runner, weight in allocation.weights:
        if not isinstance(runner, str) or runner not in _CLOUD_RUNNERS:
            raise ValueError(f"unsupported cloud QA runner {runner!r}")
        if runner in by_runner:
            raise ValueError(f"qa.allocation.weights names {runner} twice")
        if configured is not None and runner not in configured:
            raise ValueError(f"qa.allocation.weights runner {runner} is not in qa.runners")
        if not is_strict_int(weight) or not 0 <= weight <= 100:
            raise ValueError(f"qa.allocation weight for {runner} must be an integer from 0 to 100")
        by_runner[runner] = int(weight)
    if configured is not None:
        for name in configured:
            if name not in by_runner:
                raise ValueError(f"qa.allocation.weights has no entry for {name}")
    if sum(by_runner.values()) <= 0:
        raise ValueError("qa.allocation.weights must sum to more than 0")
    return tuple((name, by_runner[name]) for name in QA_RUNNERS if name in by_runner)


def _safe_runner(runner: QaRunner) -> QaRunner:
    if _TOKEN.fullmatch(runner.environment) is None:
        raise ValueError(f"qa.{runner.name} environment must be a token of at most {MAX_TOKEN_LENGTH} characters")
    if runner.model is not None and _TOKEN.fullmatch(runner.model) is None:
        raise ValueError(f"qa.{runner.name} model must be a token of at most {MAX_TOKEN_LENGTH} characters")
    return runner


def _policy_version_from_canonical(
    revision: int, canonical: tuple[tuple[str, int], ...]
) -> str:
    payload = ",".join(f"{runner}={weight}" for runner, weight in canonical)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return f"{POLICY_SCHEME}:r{revision}:{digest}"


def policy_version(allocation: QaAllocation) -> str:
    """Return the version identifier for an allocation policy in canonical weight order."""
    canonical = _canonical_weights(allocation)
    return _policy_version_from_canonical(allocation.revision, canonical)


def _draw_runner(
    version: str, unit: str, weights: tuple[tuple[str, int], ...]
) -> str:
    digest = hashlib.sha256("\x1f".join((POLICY_SCHEME, version, unit)).encode("utf-8")).digest()
    draw = int.from_bytes(digest[:8], "big")
    total = sum(weight for _, weight in weights)
    lhs = draw * total
    cumulative = 0
    for runner, weight in weights:
        cumulative += weight
        if lhs < cumulative * _UNIT_SCALE:
            return runner
    raise AssertionError("positive weights did not cover 64-bit draw")


def decide_qa_runner(
    qa: QaConfig | None, repo: str, ticket: str
) -> QaRunnerDecision | None:
    """Deterministically assign one cloud QA runner for ``(repo, ticket)`` when opted in."""
    if qa is None or qa.allocation is None:
        return None
    if qa.shootout:
        raise ValueError("qa.allocation cannot be combined with qa.shootout")
    by_name = {runner.name: runner for runner in qa.runners}
    if "local-docker" in by_name:
        raise ValueError("qa.allocation cannot be combined with local-docker")
    canonical = _canonical_weights(qa.allocation, configured=set(by_name))
    eligible = tuple(_safe_runner(by_name[name]) for name, _ in canonical)
    unit = assignment_unit(repo, ticket)
    version = _policy_version_from_canonical(qa.allocation.revision, canonical)
    selected = _draw_runner(version, unit, canonical)
    assignment_id = hashlib.sha256(f"{version}\x1f{unit}".encode("utf-8")).hexdigest()[:16]
    target = by_name[selected]
    decision = QaRunnerDecision(
        selected=selected,
        unit=unit,
        revision=qa.allocation.revision,
        policy_version=version,
        assignment_id=assignment_id,
        requested=canonical,
        environment=target.environment,
        model=target.model,
        fallbacks=tuple(runner for runner in eligible if runner.name != selected),
    )
    if len(json.dumps(decision.record())) > MAX_RECORD_LENGTH:
        raise ValueError(f"assignment record exceeds {MAX_RECORD_LENGTH} characters")
    return decision


@dataclass(frozen=True)
class AssignmentTarget:
    runner: str
    environment: str
    model: str | None

    def record(self) -> dict[str, Any]:
        return {"runner": self.runner, "environment": self.environment, "model": self.model}


@dataclass(frozen=True)
class AssignmentProfile:
    provider: str
    harness: str
    model: str
    effort: str


@dataclass(frozen=True)
class ParsedAssignment:
    scheme: str
    policy_version: str
    assignment_id: str
    unit: str
    requested: tuple[tuple[str, int], ...]
    selected: AssignmentTarget
    fallbacks: tuple[AssignmentTarget, ...]
    revision: int | None = None
    draw: str | None = None
    profile: AssignmentProfile | None = None
    effort: str | None = None
    effort_kind: str | None = None
    qualification: str | None = None

    def record(self) -> dict[str, Any]:
        requested = [{"runner": runner, "weight": weight} for runner, weight in self.requested]
        fallbacks = [target.record() for target in self.fallbacks]
        if self.scheme == POLICY_SCHEME:
            return {
                "policy_version": self.policy_version,
                "revision": self.revision,
                "assignment_id": self.assignment_id,
                "unit": self.unit,
                "requested": requested,
                "selected": self.selected.record(),
                "fallbacks": fallbacks,
            }
        assert self.profile is not None
        return {
            "scheme": self.scheme,
            "policy_version": self.policy_version,
            "assignment_id": self.assignment_id,
            "unit": self.unit,
            "draw": self.draw,
            "requested": requested,
            "profile": {
                "provider": self.profile.provider, "harness": self.profile.harness,
                "model": self.profile.model, "effort": self.profile.effort,
            },
            "selected": {**self.selected.record(), "effort": self.effort, "effort_kind": self.effort_kind},
            "qualification": self.qualification,
            "fallbacks": fallbacks,
        }


def _fields(raw: object, keys: tuple[str, ...], where: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping) or set(raw) != set(keys):
        raise ValueError(f"{where} must have exactly the keys {', '.join(keys)}")
    return raw


def _token(value: object, where: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or _TOKEN.fullmatch(value) is None:
        raise ValueError(f"{where} must be a token of at most {MAX_TOKEN_LENGTH} characters")
    return value


def _target(
    raw: object, runners: frozenset[str] | tuple[str, ...], where: str, keys=("runner", "environment", "model"),
) -> tuple[Mapping[str, Any], AssignmentTarget]:
    entry = _fields(raw, keys, where)
    if entry["runner"] not in runners:
        raise ValueError(f"{where} runner {entry['runner']!r} is not valid under this scheme")
    model = _token(entry["model"], f"{where}.model", optional=True)
    return entry, AssignmentTarget(entry["runner"], _token(entry["environment"], f"{where}.environment"), model)


def _requested(raw: object, runners: frozenset[str] | tuple[str, ...]) -> tuple[tuple[str, int], ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("requested must be a non-empty list")
    pairs = []
    for item in raw:
        entry = _fields(item, ("runner", "weight"), "requested")
        if entry["runner"] not in runners or not is_strict_int(entry["weight"]) or not 0 <= entry["weight"] <= 100:
            raise ValueError("requested names an invalid runner or weight")
        pairs.append((entry["runner"], entry["weight"]))
    if len({runner for runner, _ in pairs}) != len(pairs) or sum(w for _, w in pairs) <= 0:
        raise ValueError("requested repeats a runner or has no positive weight")
    return tuple(pairs)


def parse_assignment_record(raw: object) -> ParsedAssignment:
    if not isinstance(raw, Mapping) or not isinstance(raw.get("policy_version"), str):
        raise ValueError("assignment record needs a policy_version")
    if len(json.dumps(raw)) > MAX_RECORD_LENGTH:
        raise ValueError(f"assignment record exceeds {MAX_RECORD_LENGTH} characters")
    scheme = raw["policy_version"].partition(":")[0]
    version = _VERSIONS.get(scheme)
    match = version.fullmatch(raw["policy_version"]) if version else None
    if match is None:
        raise ValueError(f"unknown assignment scheme in {raw['policy_version']!r}")
    record = _fields(raw, _KEYS[scheme], "assignment record")
    if not isinstance(record["assignment_id"], str) or _HEX16.fullmatch(record["assignment_id"]) is None:
        raise ValueError("assignment_id must be 16 hex digits")
    unit = record["unit"]
    if not isinstance(unit, str) or assignment_unit(*unit.partition("#")[::2]) != unit:
        raise ValueError("unit must be a normalized assignment unit")
    if not isinstance(record["fallbacks"], list):
        raise ValueError("fallbacks must be a list")
    fallbacks = tuple(_target(item, _CLOUD_RUNNERS, "fallbacks")[1] for item in record["fallbacks"])
    if len({target.runner for target in fallbacks}) != len(fallbacks):
        raise ValueError("fallbacks repeat a runner")
    common = dict(policy_version=record["policy_version"], assignment_id=record["assignment_id"], unit=unit)

    if scheme == POLICY_SCHEME:
        requested = _requested(record["requested"], _CLOUD_RUNNERS)
        _, selected = _target(record["selected"], _CLOUD_RUNNERS, "selected")
        if not is_strict_int(record["revision"]) or str(record["revision"]) != match.group(1):
            raise ValueError("revision differs from its policy version")
        if dict(requested).get(selected.runner, 0) <= 0:
            raise ValueError("selected runner has no positive requested weight")
        return ParsedAssignment(scheme, **common, requested=requested, selected=selected,
                                fallbacks=fallbacks, revision=record["revision"])

    if record["scheme"] != scheme:
        raise ValueError("scheme differs from its policy version prefix")
    if not isinstance(record["draw"], str) or _HEX16.fullmatch(record["draw"]) is None:
        raise ValueError("draw must be 16 hex digits")
    requested = _requested(record["requested"], MIXED_PROVIDERS)
    entry = _fields(record["profile"], ("provider", "harness", "model", "effort"), "profile")
    if entry["provider"] not in MIXED_PROVIDERS or entry["harness"] != entry["provider"].removesuffix("-cloud"):
        raise ValueError("profile names an unsupported provider")
    if entry["effort"] not in EFFORTS:
        raise ValueError("profile effort is not a known effort")
    model = _token(entry["model"], "profile.model")
    profile = AssignmentProfile(entry["provider"], entry["harness"], model, entry["effort"])
    if dict(requested).get(profile.provider, 0) <= 0:
        raise ValueError("selected provider has no positive requested weight")
    selected_raw, selected = _target(
        record["selected"], tuple(MIXED_LANE_RUNNERS.values()), "selected",
        keys=("runner", "environment", "model", "effort", "effort_kind"),
    )
    if selected.runner != MIXED_LANE_RUNNERS[profile.provider] or selected.model is None:
        raise ValueError("selected lane does not belong to the saved profile")
    effort, kind = selected_raw["effort"], selected_raw["effort_kind"]
    if kind not in EFFORT_KINDS or (effort is not None) != (kind == "sent") or effort not in (None, *EFFORTS):
        raise ValueError("selected effort does not match its effort kind")
    return ParsedAssignment(
        scheme, **common, requested=requested, selected=selected, fallbacks=fallbacks, draw=record["draw"],
        profile=profile, effort=effort, effort_kind=kind,
        qualification=_token(record["qualification"], "qualification"),
    )


def mixed_lane(parsed: ParsedAssignment) -> tuple[str, str, tuple[tuple[str, str], ...]] | None:
    """Return the ``(environment, model, model_params)`` that launch a mixed record's selected profile.

    ``None`` means the selected runner cannot express the record's effort kind.
    """
    selected = parsed.selected
    if selected.model is None or parsed.effort_kind not in _EXPRESSIBLE_KINDS.get(selected.runner, ()):
        return None
    params = (("effort", parsed.effort),) if parsed.effort is not None else ()
    return selected.environment, selected.model, params
