"""Optional exploration section for an opt-in QA lane brief (#5268).

A missing or malformed opt-in, or a lane that cannot reset its fixtures in time, offers nothing.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal, get_args

from lib.brief.common import fenced
from lib.brief.qa import Scenario as LaneScenario
from lib.evidence.scenarios import Scenario
from lib.factory_md import QaConfig
from lib.qa_audit import canonical_path
from lib.qa_capabilities import FIXTURES, MEASURED
from lib.qa_charter import MAX_PROBES, Action, Budget, Charter, Consequence, Intent, charter
from lib.qa_env_manifest import EnvironmentManifest
from lib.redact import redact

MAX_ACTIONS = 20
MAX_TEXT = 2000
RECORD_CAP = 1024 * 1024
HANDOVER_MARGIN_MINUTES = 5
HEADING = "## Exploration (optional)"
RECORD = "exploration/exploration.json"
_HANDOVER = "## Hand-over"
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
Stopped = Literal["time-budget", "action-budget", "charter-done", "probe-error"]
_STOPPED = frozenset(get_args(Stopped))
_HOME_PATH = re.compile(r"(?:/home/|/Users/)\S+|/root(?![^\s/])\S*")


@dataclass(frozen=True)
class Config:
    minutes: int
    actions: int
    action: Action
    consequences: frozenset[Consequence]
    fixtures: frozenset[str]
    scenarios: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Offer:
    charters: tuple[Charter, ...]
    minutes: int
    actions: int
    reset: str


@dataclass(frozen=True)
class Unavailable:
    reason: str


@dataclass(frozen=True)
class Observation:
    probe: str
    steps: tuple[str, ...]
    observed: str
    counterevidence: str | None
    artifacts: tuple[str, ...]


@dataclass(frozen=True)
class Exploration:
    stopped: Stopped
    overrun: bool
    observations: tuple[Observation, ...]
    dropped_out_of_charter: int
    dropped_over_budget: int
    reset_confirmed: bool


@dataclass(frozen=True)
class Refused:
    reason: str


def _count(value: object, cap: int | None = None) -> int | None:
    if type(value) is not int or value < 1 or (cap is not None and value > cap):
        return None
    return value


def _names(value: object) -> frozenset[str] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        return None
    return frozenset(value)


def _scenario_key(raw: str) -> str:
    key = raw.strip()
    while key.startswith("qa-"):
        key = key.removeprefix("qa-")
    if key.startswith("s-"):
        key = key.removeprefix("s-")
    return f"qa-{key}" if key else raw.strip()


def _scenarios(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not value:
        return None
    if not all(isinstance(item, str) and bool(item.strip()) for item in value):
        return None
    return tuple(dict.fromkeys(_scenario_key(item) for item in value))


def config(raw: object) -> Config | None:
    if not isinstance(raw, Mapping):
        return None
    minutes = _count(raw.get("minutes"))
    actions = _count(raw.get("actions"), MAX_ACTIONS)
    action = raw.get("action", "read")
    consequences = _names(raw.get("consequences", []))
    fixtures = _names(raw.get("fixtures", []))
    scenarios: tuple[str, ...] | None = None
    if "scenarios" in raw:
        scenarios = _scenarios(raw["scenarios"])
        if scenarios is None:
            return None
    if (
        minutes is None or actions is None or consequences is None or fixtures is None
        or action not in get_args(Action) or not consequences <= set(get_args(Consequence))
    ):
        return None
    return Config(minutes, actions, action, consequences, fixtures, scenarios)


def _eligible_scenarios(
    found: Config, scenarios: Sequence[LaneScenario]
) -> tuple[LaneScenario, ...] | None:
    if found.scenarios is None:
        return tuple(scenarios)
    if not found.scenarios:
        return None
    allowed = frozenset(found.scenarios)
    if not any(_scenario_key(item.id) == found.scenarios[0] for item in scenarios):
        return None
    return tuple(item for item in scenarios if _scenario_key(item.id) in allowed)


def has_handover_reserve(remaining_seconds: float, minutes: int) -> bool:
    if (
        isinstance(remaining_seconds, bool)
        or not isinstance(remaining_seconds, (int, float))
        or type(minutes) is not int
        or minutes < 1
    ):
        return False
    return (
        isinstance(remaining_seconds, int) or math.isfinite(remaining_seconds)
    ) and remaining_seconds >= (minutes + HANDOVER_MARGIN_MINUTES) * 60


def offer(
    found: Config | None,
    scenarios: Sequence[LaneScenario],
    manifest: EnvironmentManifest | None,
    qa: QaConfig,
    *,
    kind: str,
    attempt: int = 1,
) -> Offer | Unavailable:
    if found is None:
        return Unavailable("not requested")
    if kind != "head":
        return Unavailable(f"{kind} lanes do not explore")
    if type(attempt) is not int or attempt != 1:
        return Unavailable("replacement lane does not repeat exploration")
    if manifest is None or not manifest.complete:
        return Unavailable("no complete environment manifest")
    statuses = {cap.name: cap.status for cap in manifest.capabilities}
    if qa.fixtures_load is None or statuses.get(FIXTURES) != MEASURED:
        return Unavailable("fixture reset is not measured")
    if found.minutes * 2 > qa.timeout_minutes:
        return Unavailable("budget exceeds half the lane timeout")
    if found.minutes + HANDOVER_MARGIN_MINUTES >= qa.timeout_minutes:
        return Unavailable("budget leaves no time for the required checks and Hand-over")
    eligible = _eligible_scenarios(found, scenarios)
    if eligible is None:
        return Unavailable("another head lane holds the exploration")
    budget = Budget(min(found.actions, MAX_PROBES))
    charters = tuple(
        item
        for item in (_charter(found, scenario, manifest.lane, budget) for scenario in eligible)
        if item.probes
    )
    if not charters:
        return Unavailable("no runnable probe")
    return Offer(charters, found.minutes, found.actions, qa.fixtures_load)


def offered_probes(
    found: Config,
    scenarios: Sequence[LaneScenario],
    *,
    lane: str = "",
    attempt: int = 1,
) -> frozenset[str]:
    if type(attempt) is not int or attempt != 1:
        return frozenset()
    eligible = _eligible_scenarios(found, scenarios)
    if not eligible:
        return frozenset()
    budget = Budget(min(found.actions, MAX_PROBES))
    return frozenset(
        probe.id
        for scenario in eligible
        for probe in _charter(found, scenario, lane, budget).probes
    )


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


def _handovers(lines: Sequence[str]) -> list[int] | None:
    found: list[int] = []
    fence: str | None = None
    for index, line in enumerate(lines):
        marker = _FENCE.fullmatch(line)
        if fence is not None:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip(" \t"):
                fence = None
        elif marker and not (marker[1][0] == "`" and "`" in marker[2]):
            fence = marker[1]
        elif line == _HANDOVER and index > 0 and lines[index - 1] == "":
            found.append(index)
    return None if fence is not None else found


def with_exploration(brief: str, section: str) -> str:
    """brief with section before its one top-level Hand-over; unchanged when that heading is missing or ambiguous."""
    lines = brief.split("\n")
    found = _handovers(lines)
    if found is None or len(found) != 1:
        return brief
    [index] = found
    return "\n".join([*lines[:index], section.rstrip(), "", *lines[index:]])


def _clean(text: str) -> str:
    return _HOME_PATH.sub("<home>", redact(text))[:MAX_TEXT]


def _load_record(folder: Path) -> Mapping[str, object] | Refused:
    exploration_dir = folder / "exploration"
    path = folder / RECORD
    if exploration_dir.is_symlink() or path.is_symlink():
        return Refused("malformed exploration record")
    if not path.exists():
        return Refused("no exploration record")
    if not path.is_file():
        return Refused("malformed exploration record")
    try:
        if path.stat().st_size > RECORD_CAP:
            return Refused("malformed exploration record")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return Refused("malformed exploration record")
    if not isinstance(data, Mapping):
        return Refused("malformed exploration record")
    return data


def _elapsed(raw: Mapping[str, object]) -> timedelta | None:
    started_raw, ended_raw = raw.get("started_at"), raw.get("ended_at")
    if not isinstance(started_raw, str) or not isinstance(ended_raw, str):
        return None
    try:
        elapsed = datetime.fromisoformat(ended_raw) - datetime.fromisoformat(started_raw)
    except (ValueError, TypeError):
        return None
    return None if elapsed < timedelta(0) else elapsed


def _artifact(folder: Path, root: Path, raw: object) -> str | None:
    if not isinstance(raw, str) or "\x00" in raw or "\\" in raw:
        return None
    canonical = canonical_path(raw)
    pure = PurePosixPath(canonical)
    if pure.is_absolute() or ".." in pure.parts or not canonical.startswith("exploration/"):
        return None
    current = folder
    for part in pure.parts:
        current = current / part
        if current.is_symlink():
            return None
    try:
        resolved = current.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(root / "exploration") or not resolved.is_file():
        return None
    return canonical


def _parse_observation(
    raw: object,
    allowed: frozenset[str],
    resolve_artifact: Callable[[object], str | None],
) -> Observation | None:
    if not isinstance(raw, Mapping):
        return None
    probe = raw.get("probe")
    steps = raw.get("steps")
    observed = raw.get("observed")
    counterevidence = raw.get("counterevidence")
    artifacts_raw = raw.get("artifacts", [])
    if (
        not isinstance(probe, str)
        or probe not in allowed
        or not isinstance(steps, list)
        or not all(isinstance(step, str) for step in steps)
        or not isinstance(observed, str)
        or (counterevidence is not None and not isinstance(counterevidence, str))
        or not isinstance(artifacts_raw, list)
    ):
        return None
    artifacts = tuple(
        kept for item in artifacts_raw if (kept := resolve_artifact(item)) is not None
    )
    return Observation(
        probe=probe,
        steps=tuple(_clean(step) for step in steps),
        observed=_clean(observed),
        counterevidence=None if counterevidence is None else _clean(counterevidence),
        artifacts=artifacts,
    )


def _reset_confirmed(raw: object, expected: str | None) -> bool:
    return (
        isinstance(expected, str)
        and bool(expected.strip())
        and isinstance(raw, Mapping)
        and raw.get("command") == expected
        and type(raw.get("exit_code")) is int
        and raw.get("exit_code") == 0
        and raw.get("verified", True) is True
    )


def parse_record(
    data: Mapping[str, object],
    *,
    run_id: str,
    lane: int,
    commit: str,
    allowed: frozenset[str],
    actions: int,
    minutes: int,
    expected_reset: str | None,
    resolve_artifact: Callable[[object], str | None],
    deduplicate_probes: bool = False,
) -> Exploration | Refused:
    if (data.get("run_id"), _count(data.get("lane")), data.get("commit")) != (run_id, lane, commit):
        return Refused("record is for another run, lane or commit")
    raw_observations = data.get("observations")
    stopped_raw = data.get("stopped")
    elapsed = _elapsed(data)
    if (
        not isinstance(raw_observations, list)
        or not isinstance(stopped_raw, str)
        or stopped_raw not in _STOPPED
        or elapsed is None
    ):
        return Refused("malformed exploration record")
    valid: list[Observation] = []
    seen_probes: set[str] = set()
    dropped_out_of_charter = 0
    for entry in raw_observations:
        parsed = _parse_observation(entry, allowed, resolve_artifact)
        if parsed is None:
            dropped_out_of_charter += 1
        elif deduplicate_probes and parsed.probe in seen_probes:
            dropped_out_of_charter += 1
        else:
            if deduplicate_probes:
                seen_probes.add(parsed.probe)
                parsed = replace(parsed, artifacts=tuple(dict.fromkeys(parsed.artifacts)))
            valid.append(parsed)
    kept = tuple(valid[:actions])
    dropped_over_budget = len(valid) - len(kept)
    stopped: Stopped = "action-budget" if dropped_over_budget > 0 else stopped_raw
    overrun = elapsed > timedelta(minutes=minutes)
    return Exploration(
        stopped=stopped,
        overrun=overrun,
        observations=kept,
        dropped_out_of_charter=dropped_out_of_charter,
        dropped_over_budget=dropped_over_budget,
        reset_confirmed=_reset_confirmed(data.get("reset"), expected_reset),
    )


def read(
    folder: Path,
    offer: Offer,
    *,
    run_id: str,
    lane: int,
    commit: str,
) -> Exploration | Refused:
    data = _load_record(folder)
    if isinstance(data, Refused):
        return data
    allowed = frozenset(probe.id for item in offer.charters for probe in item.probes)
    root = folder.resolve()
    return parse_record(
        data,
        run_id=run_id,
        lane=lane,
        commit=commit,
        allowed=allowed,
        actions=offer.actions,
        minutes=offer.minutes,
        expected_reset=offer.reset,
        resolve_artifact=lambda item: _artifact(folder, root, item),
    )


def render(exploration: Exploration | Refused, *, lane: int) -> str:
    heading = f"Exploratory observations, lane {lane} (advisory, not PASS/FAIL evidence)"
    if isinstance(exploration, Refused):
        reason = " ".join(exploration.reason.splitlines()).strip()
        return f"{heading}: {reason}"
    summary = [
        f"stopped: {exploration.stopped}",
        *(("time budget overrun",) if exploration.overrun else ()),
        f"dropped: {exploration.dropped_out_of_charter} out-of-charter, {exploration.dropped_over_budget} over-budget",
        "reset confirmed" if exploration.reset_confirmed else "reset unconfirmed",
    ]
    lines = [f"{heading}:", f"- {'; '.join(summary)}"]
    for obs in exploration.observations:
        lines.append(f"- `{obs.probe}`")
        for index, step in enumerate(obs.steps, start=1):
            lines.append(f"  {index}. {step}")
        lines.append(f"  Observed: {obs.observed}")
        if obs.counterevidence:
            lines.append(f"  Counterevidence: {obs.counterevidence}")
        if obs.artifacts:
            lines.append(f"  Artifacts: {', '.join(f'`{path}`' for path in obs.artifacts)}")
    return "\n".join(" ".join(line.splitlines()) for line in lines)
