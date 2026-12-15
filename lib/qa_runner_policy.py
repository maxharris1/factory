"""Pure deterministic cloud QA runner assignment from project weights.

Assigns a ticket unit (``<repo>#<ticket>``) to one of a project's configured
cloud QA runners using only pre-outcome inputs: normalized repository slug,
ticket id, policy revision and canonical-order weights. Returns ``None`` when
``qa.allocation`` is absent so projects without opt-in keep their existing
runner order.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from lib.factory_md import QA_RUNNERS, QaAllocation, QaConfig
from lib.load import is_strict_int

POLICY_SCHEME = "qa-alloc/v1"
MAX_UNIT_LENGTH = 200
_UNIT_SCALE = 1 << 64
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CLOUD_RUNNERS = frozenset(name for name in QA_RUNNERS if name != "local-docker")


@dataclass(frozen=True)
class QaRunnerDecision:
    selected: str
    unit: str
    revision: int
    policy_version: str
    assignment_id: str


def assignment_unit(repo: str, ticket: str) -> str:
    """Return the normalized assignment unit ``<repo>#<ticket>`` for one ticket."""
    if not isinstance(repo, str) or _CONTROL.search(repo) is not None:
        raise ValueError("repo must be a string without control characters")
    repo_norm = repo.strip().lower()
    if _REPO_SLUG.fullmatch(repo_norm) is None:
        raise ValueError(f"invalid repo slug {repo!r}")
    if not isinstance(ticket, str) or _CONTROL.search(ticket) is not None:
        raise ValueError("ticket must be a string without control characters")
    ticket_norm = ticket.strip()
    if not ticket_norm or any(ch.isspace() for ch in ticket_norm):
        raise ValueError("ticket must be a non-empty token without whitespace")
    unit = f"{repo_norm}#{ticket_norm}"
    if len(unit) > MAX_UNIT_LENGTH:
        raise ValueError(f"assignment unit exceeds {MAX_UNIT_LENGTH} characters")
    return unit


def _canonical_weights(
    allocation: QaAllocation, configured: set[str] | None = None
) -> tuple[tuple[str, int], ...]:
    if not is_strict_int(allocation.revision) or allocation.revision < 1:
        raise ValueError("qa.allocation.revision must be a positive integer")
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
    configured = {runner.name for runner in qa.runners}
    if "local-docker" in configured:
        raise ValueError("qa.allocation cannot be combined with local-docker")
    canonical = _canonical_weights(qa.allocation, configured=configured)
    unit = assignment_unit(repo, ticket)
    version = _policy_version_from_canonical(qa.allocation.revision, canonical)
    selected = _draw_runner(version, unit, canonical)
    assignment_id = hashlib.sha256(f"{version}\x1f{unit}".encode("utf-8")).hexdigest()[:16]
    return QaRunnerDecision(
        selected=selected,
        unit=unit,
        revision=qa.allocation.revision,
        policy_version=version,
        assignment_id=assignment_id,
    )
