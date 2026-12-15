"""Bounded exploratory charters around one approved QA scenario (#4886).

A charter adds a few probes next to a scenario's deterministic pass test: the
boundary, recovery and state-transition risks an expert would try on the
same target. Everything here is pure. The declared target picks the relevant
traits, the available fixtures drop probes that cannot run, the declared
failure consequences rank what is left, and an explicit budget caps it. The
charter carries the scenario and environment through unchanged; probes have
no field that could alter them.

A probe that mutates state runs only under a write action. Wording that reads
as both a read and a write never resolves to one; only the caller's `action` can.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from lib.evidence.scenarios import Scenario

ProbeKind = Literal["boundary", "recovery", "state-transition"]
Consequence = Literal["data-loss", "duplicate-write", "unauthorized-access", "hidden-content", "stale-view"]
Action = Literal["read", "write"]

MAX_PROBES = 5


@dataclass(frozen=True)
class Probe:
    id: str
    trait: str
    kind: ProbeKind
    ask: str
    evidence: str
    guards: frozenset[Consequence] = frozenset()
    fixture: str | None = None
    writes: bool = False


@dataclass(frozen=True)
class Budget:
    probes: int

    def __post_init__(self) -> None:
        if not 1 <= self.probes <= MAX_PROBES:
            raise ValueError(f"a charter allows 1 to {MAX_PROBES} probes, not {self.probes}")


@dataclass(frozen=True)
class Intent:
    scenario: Scenario
    target: str
    consequences: frozenset[Consequence]
    fixtures: frozenset[str]
    environment: str
    action: Action | None = None


@dataclass(frozen=True)
class Charter:
    scenario: Scenario
    environment: str
    budget: Budget
    probes: tuple[Probe, ...]
    excluded: tuple[tuple[str, str], ...]
    action: Action | Literal["unresolved"]


@dataclass(frozen=True)
class Capture:
    previous: str
    requested: str
    selected: str
    shown: str


def contradictions(captures: tuple[Capture, ...]) -> tuple[Capture, ...]:
    return tuple(capture for capture in captures if {capture.selected, capture.shown} != {capture.requested})


SUBJECT = r"(?:user|editor|admin|viewer|owner|member|customer|someone|anyone|who|he|she|they)"
OBJECT = r"(?:the|a|an|this|that|these|those|its|their|his|her|my|your|our|each|every|all|some|it|them)"


def _action(plain: str, third: str) -> re.Pattern[str]:
    """The base and -ing forms count anywhere; the -s form counts only between a subject and an object.

    "User saves the title" is a write; "game saves" and "past edits" name things to read.
    """
    return re.compile(rf"\b(?:{plain})\b|\b{SUBJECT}\s+(?:{third})\s+{OBJECT}\b", re.IGNORECASE)


SAVE_ACTION = _action("save|saving|submit|submitting", "saves|submits")
WRITE_ACTION = _action(
    "save|saving|submit|submitting|edit|editing|rename|renaming|update|updating|change|changing"
    "|delete|deleting|write|writing",
    "saves|submits|edits|renames|updates|changes|deletes|writes",
)
ROLE_TERM = re.compile(r"\b(?:role|roles|permission|permissions|admin|viewer|editor)\b", re.IGNORECASE)
LIST_TERM = re.compile(r"\b(?:list|lists|listing|listings|table|feed|results|pagination|paged)\b", re.IGNORECASE)
SELECT_TERM = re.compile(r"\b(?:select|selects|selecting|selected|selection)\b", re.IGNORECASE)
DETAIL_TERM = re.compile(r"\b(?:detail|details|panel|pane|proof|evidence|inspector)\b", re.IGNORECASE)
READ_TERM = re.compile(
    r"\bread[\s-]?only\b|\b(?:view|views|viewing|browse|browsing|show|showing|display|displaying)\b", re.IGNORECASE
)


def _resolve_action(target: str, declared: Action | None) -> Action | Literal["unresolved"]:
    if declared:
        return declared
    if not WRITE_ACTION.search(target):
        return "read"
    if LIST_TERM.search(target) or READ_TERM.search(target):
        return "unresolved"
    return "write"


def _traits(target: str, action: Action | Literal["unresolved"]) -> set[str]:
    """Save and role probes need a write: "retry" or "viewer" alone names none."""
    traits = set()
    if LIST_TERM.search(target):
        traits.add("list")
    if SELECT_TERM.search(target) and DETAIL_TERM.search(target):
        traits.add("selection")
    if action != "write":
        return traits
    if SAVE_ACTION.search(target):
        traits.add("save")
    if ROLE_TERM.search(target):
        traits.add("role")
    return traits

CATALOG: tuple[Probe, ...] = (
    Probe(
        "save-retry-after-failure",
        "save",
        "recovery",
        "Make the first save fail, then retry it.",
        "Screenshots of the error and of the value after the retry, and the stored record count.",
        frozenset({"data-loss", "duplicate-write"}),
        "network-fault",
        writes=True,
    ),
    Probe(
        "save-double-submit",
        "save",
        "state-transition",
        "Press save twice before the first save returns.",
        "The stored record count and the network log showing one write.",
        frozenset({"duplicate-write"}),
        writes=True,
    ),
    Probe(
        "save-reload",
        "save",
        "state-transition",
        "Reload the page right after the save succeeds.",
        "A screenshot of the value after the reload.",
        frozenset({"data-loss", "stale-view"}),
        writes=True,
    ),
    Probe(
        "save-longest-value",
        "save",
        "boundary",
        "Save the longest value the field accepts, then one character more.",
        "The stored value and the error shown for the overlong one.",
        frozenset({"data-loss"}),
        writes=True,
    ),
    Probe(
        "list-last-item",
        "list",
        "boundary",
        "Scroll or page to the last item.",
        "A screenshot of the last item and the count shown against the fixture's count.",
        frozenset({"hidden-content"}),
        "long-list",
    ),
    Probe(
        "list-page-edge",
        "list",
        "boundary",
        "Compare the last item of one page with the first item of the next.",
        "The item ids on both sides of the page boundary, with no gap or repeat.",
        frozenset({"hidden-content"}),
        "long-list",
    ),
    Probe(
        "list-load-failure",
        "list",
        "recovery",
        "Make loading the next page fail, then retry it.",
        "Screenshots of the error and of the list after the retry.",
        frozenset({"hidden-content"}),
        "network-fault",
    ),
    Probe(
        "list-filter-clear",
        "list",
        "recovery",
        "Apply a filter that matches nothing, then clear it.",
        "Screenshots of the empty result and of the full list restored.",
        frozenset({"hidden-content"}),
    ),
    Probe(
        "list-change-while-scrolled",
        "list",
        "state-transition",
        "Add an item from another tab while scrolled down, then refresh.",
        "A screenshot showing the new item with the scroll position kept.",
        frozenset({"hidden-content", "stale-view"}),
        writes=True,
    ),
    Probe(
        "list-refresh-while-scrolled",
        "list",
        "state-transition",
        "Open an item while scrolled down, go back, then refresh.",
        "Screenshots before and after showing the same items with the scroll position kept.",
        frozenset({"hidden-content", "stale-view"}),
    ),
    Probe(
        "list-empty",
        "list",
        "boundary",
        "Open the list with no items.",
        "A screenshot of the empty state.",
        fixture="empty-list",
    ),
    Probe(
        "selection-rapid-switch",
        "selection",
        "state-transition",
        "Select one row, then another before its detail loads; wait out the delayed response, then refresh.",
        "The old and new scenario ids, the selected row and the proof identity shown after each settles, "
        "with a screenshot as contradictory evidence wherever they diverge.",
        frozenset({"stale-view"}),
    ),
    Probe(
        "role-below-minimum",
        "role",
        "boundary",
        "As a viewer, open the edit and try to save.",
        "The save response's status and a screenshot of the refusal.",
        frozenset({"unauthorized-access"}),
        "viewer-account",
        writes=True,
    ),
    Probe(
        "role-revoked-mid-edit",
        "role",
        "state-transition",
        "Revoke the role while the edit is open, then save.",
        "The save response's status and the stored value, unchanged.",
        frozenset({"unauthorized-access", "data-loss"}),
        writes=True,
    ),
    Probe(
        "role-at-minimum",
        "role",
        "boundary",
        "As the least role allowed to edit, save.",
        "A screenshot of the saved value.",
        writes=True,
    ),
    Probe(
        "role-refusal-keeps-input",
        "role",
        "recovery",
        "After a refused save, regain the role and save again.",
        "Screenshots of the refusal and of the kept input saved on the second try.",
        frozenset({"data-loss"}),
        writes=True,
    ),
)


def charter(intent: Intent, budget: Budget) -> Charter:
    """The probes for `intent`, best first, the top probe of each kind leading."""
    action = _resolve_action(intent.target, intent.action)
    traits = _traits(intent.target, action)
    relevant = [probe for probe in CATALOG if probe.trait in traits]
    excluded = [
        (probe.id, f"needs fixture {probe.fixture}")
        for probe in relevant
        if probe.fixture and probe.fixture not in intent.fixtures
    ]
    excluded += [(probe.id, "needs a write action") for probe in relevant if probe.writes and action != "write"]
    runnable = [
        probe
        for probe in relevant
        if (not probe.fixture or probe.fixture in intent.fixtures) and (action == "write" or not probe.writes)
    ]
    ranked = sorted(runnable, key=lambda probe: -len(probe.guards & intent.consequences))
    first: dict[str, Probe] = {}
    for probe in ranked:
        first.setdefault(probe.kind, probe)
    ordered = [probe for probe in ranked if first[probe.kind] is probe] + [
        probe for probe in ranked if first[probe.kind] is not probe
    ]
    excluded += [(probe.id, "over budget") for probe in ordered[budget.probes :]]
    return Charter(
        intent.scenario, intent.environment, budget, tuple(ordered[: budget.probes]), tuple(excluded), action
    )
