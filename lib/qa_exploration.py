"""Optional exploration section for an opt-in QA lane brief (#5268).

A missing or malformed opt-in, or a lane that cannot reset its fixtures in time, offers nothing.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import get_args

from lib.brief.common import fenced
from lib.brief.qa import Scenario as LaneScenario
from lib.evidence.scenarios import Scenario
from lib.factory_md import QaConfig
from lib.qa_capabilities import FIXTURES, MEASURED
from lib.qa_charter import MAX_PROBES, Action, Budget, Charter, Consequence, Intent, charter
from lib.qa_env_manifest import EnvironmentManifest

MAX_ACTIONS = 20
HANDOVER_MARGIN_MINUTES = 5
HEADING = "## Exploration (optional)"
RECORD = "exploration/exploration.json"
_HANDOVER = "\n\n## Hand-over\n"


@dataclass(frozen=True)
class Config:
    minutes: int
    actions: int
    action: Action
    consequences: frozenset[Consequence]
    fixtures: frozenset[str]


@dataclass(frozen=True)
class Offer:
    charters: tuple[Charter, ...]
    minutes: int
    actions: int
    reset: str


@dataclass(frozen=True)
class Unavailable:
    reason: str


def _count(value: object, cap: int | None = None) -> int | None:
    if type(value) is not int or value < 1 or (cap is not None and value > cap):
        return None
    return value


def _names(value: object) -> frozenset[str] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        return None
    return frozenset(value)


def config(raw: object) -> Config | None:
    if not isinstance(raw, Mapping):
        return None
    minutes = _count(raw.get("minutes"))
    actions = _count(raw.get("actions"), MAX_ACTIONS)
    action = raw.get("action", "read")
    consequences = _names(raw.get("consequences", []))
    fixtures = _names(raw.get("fixtures", []))
    if (
        minutes is None or actions is None or consequences is None or fixtures is None
        or action not in get_args(Action) or not consequences <= set(get_args(Consequence))
    ):
        return None
    return Config(minutes, actions, action, consequences, fixtures)


def offer(
    found: Config | None,
    scenarios: Sequence[LaneScenario],
    manifest: EnvironmentManifest | None,
    qa: QaConfig,
    *,
    kind: str,
) -> Offer | Unavailable:
    if found is None:
        return Unavailable("not requested")
    if kind != "head":
        return Unavailable(f"{kind} lanes do not explore")
    if manifest is None or not manifest.complete:
        return Unavailable("no complete environment manifest")
    statuses = {cap.name: cap.status for cap in manifest.capabilities}
    if qa.fixtures_load is None or statuses.get(FIXTURES) != MEASURED:
        return Unavailable("fixture reset is not measured")
    if found.minutes * 2 > qa.timeout_minutes:
        return Unavailable("budget exceeds half the lane timeout")
    budget = Budget(min(found.actions, MAX_PROBES))
    charters = tuple(
        item
        for item in (_charter(found, scenario, manifest.lane, budget) for scenario in scenarios)
        if item.probes
    )
    if not charters:
        return Unavailable("no runnable probe")
    return Offer(charters, found.minutes, found.actions, qa.fixtures_load)


def _charter(found: Config, scenario: LaneScenario, lane: str, budget: Budget) -> Charter:
    steps = " ".join(scenario.steps)
    target = Scenario(scenario.id, scenario.criterion, steps, scenario.pass_test, scenario.pack, scenario.save)
    text = f"{scenario.criterion} {steps} {scenario.pass_test}"
    return charter(Intent(target, text, found.consequences, found.fixtures, lane, found.action), budget)


def brief_section(found: Offer, timeout_minutes: int) -> str:
    probes = "\n".join(
        f"- {item.scenario.id}, for {item.scenario.criterion}:\n"
        + "\n".join(f"  - `{probe.id}`: {probe.ask} Evidence: {probe.evidence}" for probe in item.probes)
        for item in found.charters
    )
    skeleton = {
        "run_id": "<the run_id in result.json>",
        "lane": "<the lane in result.json>",
        "commit": "<the commit in result.json>",
        "started_at": "<ISO 8601 time>",
        "ended_at": "<ISO 8601 time>",
        "stopped": "<time-budget|action-budget|charter-done>",
        "observations": [
            {
                "probe": "<a listed probe id>",
                "steps": ["<each step you took>"],
                "observed": "<what happened>",
                "counterevidence": "<what contradicts the scenario's verdict, or null>",
                "artifacts": ["exploration/<file>"],
            }
        ],
        "reset": {"command": found.reset, "exit_code": "<its exit code, a number>"},
    }
    return (
        f"{HEADING}\n"
        "Only after `result.json` is written and before Hand-over, you may explore around this lane's scenarios. "
        "It is the one optional step that comes before Hand-over. Start it only if at least "
        f"{found.minutes + HANDOVER_MARGIN_MINUTES} minutes remain of the {timeout_minutes}-minute lane limit; "
        "otherwise skip this section.\n\n"
        "Try only these probes, each on its scenario's target. Try no other probe and no other target:\n\n"
        f"{probes}\n\n"
        f"Make at most {found.actions} probe attempts and spend at most {found.minutes} minutes. Stop at whichever "
        "comes first, or when every listed probe is done, and record what stopped you in `stopped` as "
        "`time-budget`, `action-budget` or `charter-done`.\n\n"
        f"Write `{RECORD}` in the worker folder in this shape. Replace each `<...>` with its value, and record any "
        "observation that contradicts a scenario's verdict in `counterevidence`:\n\n"
        + fenced(json.dumps(skeleton, indent=2, ensure_ascii=False))
        + "\n\nSave probe files only under `exploration/`. Never edit `result.json`, a listed artifact or the "
        "verdict checkpoint. Exploration is advisory and never changes a scenario verdict.\n\n"
        "Before Hand-over, reset the fixtures with this command and record it and its exit code under `reset`:\n\n"
        + fenced(found.reset)
        + "\n\nUse only this lane's scratch fixtures from the Environment manifest, never production. Every other "
        "rule of this brief still applies."
    )


def with_exploration(brief: str, section: str) -> str:
    if brief.count(_HANDOVER) != 1:
        raise ValueError("the brief needs exactly one Hand-over section")
    return brief.replace(_HANDOVER, f"\n\n{section.rstrip()}{_HANDOVER}")
