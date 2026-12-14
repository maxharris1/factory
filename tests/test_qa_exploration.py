from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_capabilities as caps, qa_exploration
from lib.brief.qa import Scenario as LaneScenario
from lib.qa_charter import CATALOG
from lib.qa_cloud import LaneRow, RunPlan
from lib.qa_env_manifest import EnvironmentManifest, ScratchResources, build_manifest, probe_job_for
from lib.qa_observations import Observations
from tests.test_qa_brief import sections
from tests.test_qa_cloud import Lab

LIST_SCENARIO = {"criterion": "ac-1", "steps": "User saves the title, then opens the saved items list."}
EXPLORE = {"minutes": 2, "actions": 4, "fixtures": ["long-list"], "consequences": ["hidden-content"]}
WRITES = {probe.id for probe in CATALOG if probe.writes}


def _manifest(status: str | None = caps.MEASURED):
    def build(plan: RunPlan, row: LaneRow, runner: str) -> EnvironmentManifest | None:
        if status is None:
            return None
        observed = (caps.Capability(caps.FIXTURES, status),)
        paths = (f"/tmp/{row.lane_id}/fixture.db",)
        return build_manifest(
            probe_job_for(runner, plan.qa, row.lane_id, row.run_id, browser=True),
            Observations(observed, (), (), True, ()), (), origin="dispatched",
            scratch=ScratchResources(row.lane_id, row.run_id, paths),
        )

    return build


def _brief(
    tmp_path: Path,
    exploration: object = None,
    *,
    status: str | None = caps.MEASURED,
    manifest: bool = True,
    fixtures_load: str | None = "make seed",
    timeout: int = 10,
) -> str:
    lab = Lab(tmp_path, lanes=1, gate="block")
    base = lab.run.thread.base.factory
    factory = replace(base, qa=replace(base.qa, fixtures_load=fixtures_load, timeout_minutes=timeout))
    lab.worker.factory = lambda repo: factory
    if manifest:
        lab.worker.environment_manifest = _manifest(status)
    job = lab.enqueue(ids=1)
    detail = json.loads(lab.run.rows("SELECT detail FROM jobs WHERE id = ?", job)[0][0])
    detail["live"] = [{**item, **LIST_SCENARIO} for item in detail["live"]]
    if exploration is not None:
        detail["exploration"] = exploration
    with lab.run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job))
        connection.commit()
    lab.tick(2)
    [lane] = lab.launched()
    return lane.brief.replace(lane.lane_id, "<lane id>")


def _without_exploration(brief: str) -> str:
    start = brief.index("## Exploration (optional)\n")
    return brief[:start] + brief[brief.index("## Hand-over\n"):]


def _probe_ids(brief: str) -> set[str]:
    section = sections(brief)["Exploration (optional)"]
    return {probe.id for probe in CATALOG if f"`{probe.id}`" in section}


def _offer(
    tmp_path: Path,
    raw: object,
    *,
    kind: str = "head",
    manifest: bool = True,
    complete: bool = True,
    scenario: LaneScenario | None = None,
):
    qa = replace(Lab(tmp_path / "lab").run.thread.base.factory.qa, fixtures_load="make seed", timeout_minutes=10)
    found = build_manifest(
        probe_job_for("claude-cloud", qa, "lane-1", "run", browser=True),
        Observations((caps.Capability(caps.FIXTURES, caps.MEASURED),), (), (), complete, ()), (), origin="dispatched",
    ) if manifest else None
    scenarios = [scenario or LaneScenario(
        "s-1", LIST_SCENARIO["criterion"], (LIST_SCENARIO["steps"],), "shown", "demo", ()
    )]
    return qa_exploration.offer(qa_exploration.config(raw), scenarios, found, qa, kind=kind)


def test_no_exploration_key_leaves_brief_byte_identical(tmp_path: Path) -> None:
    plain = _brief(tmp_path / "plain")
    offered = _brief(tmp_path / "offered", EXPLORE)

    assert "Exploration" not in plain
    assert "## Exploration (optional)" in offered
    assert _without_exploration(offered) == plain
    assert _brief(tmp_path / "no-manifest", EXPLORE, manifest=False) == _brief(tmp_path / "bare", manifest=False)


@pytest.mark.parametrize(("status", "fixtures_load"), [
    (caps.UNAVAILABLE, "make seed"), (caps.UNVERIFIED, "make seed"), (caps.MEASURED, None),
])
def test_unmeasured_fixture_capability_offers_nothing(
    tmp_path: Path, status: str, fixtures_load: str | None
) -> None:
    offered = _brief(tmp_path / "offered", EXPLORE, status=status, fixtures_load=fixtures_load)
    assert offered == _brief(tmp_path / "plain", status=status, fixtures_load=fixtures_load)


def test_missing_manifest_offers_nothing(tmp_path: Path) -> None:
    assert isinstance(_offer(tmp_path, EXPLORE, manifest=False), qa_exploration.Unavailable)
    assert _brief(tmp_path / "offered", EXPLORE, status=None) == _brief(tmp_path / "plain", status=None)


def test_incomplete_probe_stream_offers_nothing(tmp_path: Path) -> None:
    assert isinstance(_offer(tmp_path / "done", EXPLORE), qa_exploration.Offer)
    assert isinstance(_offer(tmp_path / "cut", EXPLORE, complete=False), qa_exploration.Unavailable)


def test_journey_scenario_charters_from_its_pass_test(tmp_path: Path) -> None:
    journey = LaneScenario(
        "s-1", "ac-1", ("Follow journey `upload-file` in the features/ folder beside the verify skill.",),
        LIST_SCENARIO["steps"], "demo", (),
    )
    offered = _offer(tmp_path, EXPLORE, scenario=journey)
    assert isinstance(offered, qa_exploration.Offer)
    assert {probe.id for charter in offered.charters for probe in charter.probes} == {
        "list-last-item", "list-page-edge", "list-filter-clear", "list-refresh-while-scrolled",
    }


def test_budget_over_half_the_lane_timeout_offers_nothing(tmp_path: Path) -> None:
    over = _brief(tmp_path / "over", {**EXPLORE, "minutes": 6}, timeout=10)
    assert over == _brief(tmp_path / "plain", timeout=10)
    assert "## Exploration (optional)" in _brief(tmp_path / "edge", {**EXPLORE, "minutes": 5}, timeout=10)


def test_offered_brief_names_budgets_stop_rule_and_reset_command(tmp_path: Path) -> None:
    brief = _brief(tmp_path, {**EXPLORE, "minutes": 3, "actions": 7})
    order = list(sections(brief))
    assert order.index("Result file") < order.index("Exploration (optional)") == order.index("Hand-over") - 1

    section = sections(brief)["Exploration (optional)"]
    for phrase in (
        "3 minutes", "7 probe attempts", "8 minutes", "10-minute",
        "time-budget", "action-budget", "charter-done",
        "exploration/exploration.json", '"counterevidence"', "make seed",
    ):
        assert phrase in section, phrase
    assert _probe_ids(brief) == {
        "list-last-item", "list-page-edge", "list-filter-clear", "list-refresh-while-scrolled",
    }


@pytest.mark.parametrize("action", [None, "read"])
def test_read_action_offers_no_mutating_probe(tmp_path: Path, action: str | None) -> None:
    exploration = EXPLORE if action is None else {**EXPLORE, "action": action}
    offered = _offer(tmp_path, exploration)
    probes = {probe for charter in offered.charters for probe in charter.probes}
    assert probes and not any(probe.writes for probe in probes)
    brief = _brief(tmp_path / "read", exploration)
    assert _probe_ids(brief) == {probe.id for probe in probes}
    assert not _probe_ids(brief) & WRITES

    written = _brief(tmp_path / "write", {**EXPLORE, "action": "write", "consequences": ["duplicate-write"]})
    assert {"save-double-submit", "save-reload"} <= _probe_ids(written)


@pytest.mark.parametrize("kind", ["regression", "base-check"])
def test_only_head_lanes_explore(tmp_path: Path, kind: str) -> None:
    assert isinstance(_offer(tmp_path, EXPLORE), qa_exploration.Offer)
    assert isinstance(_offer(tmp_path, EXPLORE, kind=kind), qa_exploration.Unavailable)


@pytest.mark.parametrize("raw", [
    None, "yes", [], {}, {"minutes": 2}, {"actions": 2}, {**EXPLORE, "minutes": 0}, {**EXPLORE, "actions": 21},
    {**EXPLORE, "minutes": True}, {**EXPLORE, "minutes": "2"}, {**EXPLORE, "action": "delete"},
    {**EXPLORE, "consequences": ["fire"]}, {**EXPLORE, "fixtures": "long-list"},
])
def test_malformed_exploration_fails_closed(raw: object) -> None:
    assert qa_exploration.config(raw) is None


def test_section_lands_before_the_real_hand_over_only() -> None:
    with pytest.raises(ValueError):
        qa_exploration.with_exploration("## Result file\nx\n", "## Exploration (optional)\ny")
