"""Choose one bounded independent challenge before seeing the implementation (#6985).

The highest consequence transition wins. When its challenge cannot run, the plan is skipped
with a reason, never replaced by an easier one. A write challenge needs an explicit write action
and the number of records one write adds, which pins its persisted count.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from lib.qa_charter import Budget, Consequence, Intent
from lib.qa_exploration import HANDOVER_MARGIN_MINUTES, has_handover_reserve

PURPOSE = "independent-verification"
SEVERITY: tuple[Consequence, ...] = (
    "data-loss",
    "duplicate-write",
    "unauthorized-access",
    "stale-view",
    "hidden-content",
)


@dataclass(frozen=True)
class Transition:
    id: str
    capability: str
    consequence: Consequence
    adds: int | None = None
    metadata: Mapping[str, object] = field(default_factory=dict, compare=False, hash=False)


@dataclass(frozen=True)
class Arm:
    id: str
    role: Literal["control", "adverse", "contrast"]
    steps: tuple[str, ...]
    oracle: tuple[str, ...]


@dataclass(frozen=True)
class Pins:
    input: str
    dimensions: str
    order: str
    comparison: str


@dataclass(frozen=True)
class Challenge:
    id: str
    guards: frozenset[Consequence]
    writes: bool
    fixtures: frozenset[str]
    minutes: int
    pins: Pins
    arms: tuple[Arm, ...]


@dataclass(frozen=True)
class Request:
    intent: Intent
    transitions: Sequence[Transition]
    reset: str | None
    remaining_seconds: float


@dataclass(frozen=True)
class Plan:
    intent: Intent
    transition: Transition
    challenge: Challenge
    budget: Budget
    reset: str


@dataclass(frozen=True)
class Skipped:
    reason: str
    transition: str | None = None


CATALOG: tuple[Challenge, ...] = (
    Challenge(
        "lost-reply-write",
        frozenset({"data-loss", "duplicate-write"}),
        writes=True,
        fixtures=frozenset({"network-fault"}),
        minutes=10,
        pins=Pins(
            input="one fresh record from the reset fixture",
            dimensions="the persisted record count, the written value and the write state the user sees",
            order="control, then committed-lost-reply, then pre-commit-failure, resetting between arms",
            comparison="the persisted count read from storage before and after each retry, against the count before "
            "the first submit plus the records the write declares it adds",
        ),
        arms=(
            Arm(
                "control",
                "control",
                ("Submit the write with the network healthy.",),
                ("Success is shown.", "The persisted count is exactly the count before the submit plus {adds}."),
            ),
            Arm(
                "committed-lost-reply",
                "adverse",
                (
                    "Submit the write and let it commit.",
                    "Drop the write's reply.",
                    "Make the follow-up status check time out so it is inconclusive.",
                    "Retry from what the user sees.",
                ),
                (
                    "Before the retry the user sees the write as unconfirmed with a way to recover, not as success.",
                    "Before the retry the written value is already persisted.",
                    "Before the retry the persisted count is already the count before the first submit plus {adds}.",
                    "After the retry the persisted count is still exactly the count before the first submit "
                    "plus {adds}.",
                ),
            ),
            Arm(
                "pre-commit-failure",
                "contrast",
                ("Fail the write before it commits and drop its reply.", "Retry from what the user sees."),
                (
                    "Before the retry the persisted count is unchanged.",
                    "After the retry the persisted count is exactly the count before the first submit plus {adds}.",
                ),
            ),
        ),
    ),
    Challenge(
        "stale-view-pending-dependencies",
        frozenset({"stale-view"}),
        writes=False,
        fixtures=frozenset({"network-fault"}),
        minutes=8,
        pins=Pins(
            input="two rows whose detail and proof ids all differ",
            dimensions="a 1280x800 viewport",
            order="the first row's pending responses resolve after the second row's",
            comparison="after every pending request settles",
        ),
        arms=(
            Arm(
                "control",
                "control",
                ("Select the first row and let its dependencies settle.",),
                ("Every dependency shown carries the first row's id.",),
            ),
            Arm(
                "late-first-selection",
                "adverse",
                (
                    "Hold every dependency of the first row pending, each with its own id, and select it.",
                    "Select the second row.",
                    "Release the second row's dependencies, then the first row's.",
                ),
                (
                    "Every dependency shown carries the second row's id.",
                    "No id of the first row is shown after the settle.",
                ),
            ),
        ),
    ),
    Challenge(
        "hidden-content-bounds",
        frozenset({"hidden-content"}),
        writes=False,
        fixtures=frozenset({"long-text"}),
        minutes=6,
        pins=Pins(
            input="the fixture's shortest and longest explanation",
            dimensions="320x640 and 1280x800 viewports",
            order="measure at each viewport before any click, scroll, focus or key press",
            comparison="first paint, before the first interaction",
        ),
        arms=(
            Arm(
                "control",
                "control",
                ("Load the shortest explanation.", "Record the explanation's and its action's bounding boxes."),
                ("Both boxes lie inside the viewport and their scroll container.",),
            ),
            Arm(
                "longest-explanation",
                "adverse",
                ("Load the longest explanation.", "Record the explanation's and its action's bounding boxes."),
                (
                    "Both boxes lie inside the viewport and their scroll container.",
                    "The explanation and the action do not overlap.",
                ),
            ),
        ),
    ),
)


def _rank(transition: Transition) -> tuple[int, str, str]:
    return SEVERITY.index(transition.consequence), transition.id, transition.capability


def _blocker(request: Request, budget: Budget, transition: Transition, challenge: Challenge, reset: str) -> str | None:
    if challenge.writes and request.intent.action == "read":
        return "a read-only case cannot select a write"
    if challenge.writes and request.intent.action != "write":
        return "write authority is ambiguous"
    if challenge.writes and transition.adds is None:
        return "write effect is undeclared"
    if not request.intent.fixtures:
        return "fixture inventory is empty"
    missing = sorted(challenge.fixtures - request.intent.fixtures)
    if missing:
        return f"needs fixture {', '.join(missing)}"
    if not reset:
        return "no reset boundary"
    if len(challenge.arms) > budget.probes:
        return f"needs {len(challenge.arms)} arms, budget allows {budget.probes}"
    if not has_handover_reserve(request.remaining_seconds, challenge.minutes):
        return f"needs {challenge.minutes} minutes plus {HANDOVER_MARGIN_MINUTES} for the hand-over"
    return None


def _bind(challenge: Challenge, adds: int | None) -> Challenge:
    if not challenge.writes:
        return challenge
    arms = tuple(replace(arm, oracle=tuple(line.format(adds=adds) for line in arm.oracle)) for arm in challenge.arms)
    return replace(challenge, arms=arms)


def plan(request: Request, budget: Budget) -> Plan | Skipped:
    if not request.transitions:
        return Skipped("no transition named")
    transition = min(request.transitions, key=_rank)
    if any(_rank(item) == _rank(transition) and item != transition for item in request.transitions):
        return Skipped(f"transition {transition.id} declares conflicting effects", transition.id)
    challenge = next((item for item in CATALOG if transition.consequence in item.guards), None)
    if challenge is None:
        return Skipped(f"no challenge guards {transition.consequence}", transition.id)
    reset = (request.reset or "").strip()
    reason = _blocker(request, budget, transition, challenge, reset)
    if reason:
        return Skipped(reason, transition.id)
    return Plan(request.intent, transition, _bind(challenge, transition.adds), budget, reset)


def serialize(plan: Plan) -> str:
    scenario = plan.intent.scenario
    body = {
        "purpose": PURPOSE,
        "promise": {"scenario": scenario.id, "criterion": scenario.criterion, "passes": scenario.passes},
        "environment": plan.intent.environment,
        "transition": {
            "id": plan.transition.id,
            "capability": plan.transition.capability,
            "consequence": plan.transition.consequence,
            "adds": plan.transition.adds,
        },
        "challenge": plan.challenge.id,
        "writes": plan.challenge.writes,
        "fixtures": sorted(plan.challenge.fixtures),
        "pins": vars(plan.challenge.pins),
        "arms": [
            {"id": arm.id, "role": arm.role, "steps": list(arm.steps), "oracle": list(arm.oracle)}
            for arm in plan.challenge.arms
        ],
        "budget": {"arms": plan.budget.probes, "minutes": plan.challenge.minutes},
        "reset": {"command": plan.reset, "between": "every arm"},
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    body["digest"] = hashlib.sha256(canonical.encode()).hexdigest()
    return json.dumps(body, sort_keys=True, indent=2)
