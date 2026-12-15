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
from dataclasses import dataclass
from typing import Any

from lib.factory_md import QA_ALLOCATION_MAX_REVISION as MAX_REVISION
from lib.factory_md import QA_RUNNERS, QaAllocation, QaConfig, QaRunner
from lib.load import is_strict_int
from lib.types import ticket_id

POLICY_SCHEME = "qa-alloc/v1"
MAX_UNIT_LENGTH = 200
MAX_TOKEN_LENGTH = 64
MAX_RECORD_LENGTH = 1024
_UNIT_SCALE = 1 << 64
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TOKEN = re.compile(rf"^[A-Za-z0-9][A-Za-z0-9._:-]{{0,{MAX_TOKEN_LENGTH - 1}}}$")
_CLOUD_RUNNERS = frozenset(name for name in QA_RUNNERS if name != "local-docker")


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
