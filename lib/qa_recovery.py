"""Recommend a recovery for one attributed QA failure (#4942, P08-03).

The recommendation is advice only: it carries the required checks through
unchanged, never proposes more than one repeat or more than the attempts left,
and the caller keeps the authority to stop, retry or dispatch.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from lib.qa_attribution import Cause, Role

Action = Literal["product-repair", "repeat", "stop", "review"]

_HEALTH_CHECKS: dict[Cause, tuple[Role, str]] = {
    "setup-failure": ("lane-operator", "The lane doctor boots the app on a fresh lane."),
    "fixture-unavailable": ("fixture-owner", "The fixture health check reports the pack ready."),
}


@dataclass(frozen=True)
class QaFailure:
    id: str
    head: str
    cause: Cause
    setup: str | None = None


@dataclass(frozen=True)
class Recommendation:
    action: Action
    owner: Role
    reason: str
    required: frozenset[str]
    health_check: str | None = None
    repeats: int = 0


def _setup_key(setup: str | None) -> str:
    return re.sub(r"[\W_]+", " ", (setup or "").casefold()).strip()


def recommend(
    current: QaFailure,
    history: Iterable[QaFailure],
    *,
    head: str,
    proof: bool,
    attempts_left: int,
    required: frozenset[str],
) -> Recommendation:
    """Same-id replays count once; a differing replay keeps review."""

    def review(reason: str) -> Recommendation:
        return Recommendation("review", "qa", reason, required)

    runs = {current.id: current}
    for run in history:
        if runs.setdefault(run.id, run) != run:
            return review(f"run {run.id} was replayed with different evidence")
    if current.head != head:
        return review(f"QA ran at {current.head}, the head is now {head}")
    if not proof:
        return review("the handoff is missing proof")
    if attempts_left <= 0:
        return review("the attempt budget is exhausted")

    if current.cause == "product-defect":
        return Recommendation("product-repair", "builder", "the app failed where the base passed", required)
    if current.cause not in _HEALTH_CHECKS:
        return review(f"no recovery for cause {current.cause}")
    key = _setup_key(current.setup)
    if not key:
        return review(f"{current.cause} without a named setup step")
    owner, health_check = _HEALTH_CHECKS[current.cause]
    if any(
        run.id != current.id and run.cause == current.cause and _setup_key(run.setup) == key
        for run in runs.values()
    ):
        return Recommendation("stop", owner, f"{current.cause} repeated: {current.setup}", required)
    return Recommendation("repeat", owner, f"{current.cause}: {current.setup}", required, health_check, 1)
