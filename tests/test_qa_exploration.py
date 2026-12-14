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


_IDENTITY = {"run_id": "run-1", "lane": "lane-1", "commit": "abc1234"}


def _observation(probe: str = "list-last-item", **overrides: object) -> dict[str, object]:
    return {
        "probe": probe,
        "steps": ["Open the list", "Scroll to the bottom"],
        "observed": "Last item visible",
        "counterevidence": None,
        "artifacts": [],
        **overrides,
    }


def _write_record(folder: Path, **overrides: object) -> Path:
    record: dict[str, object] = {
        **_IDENTITY,
        "started_at": "2026-12-14T10:00:00Z",
        "ended_at": "2026-12-14T10:01:00Z",
        "stopped": "charter-done",
        "observations": [_observation()],
        "reset": {"command": "make seed", "exit_code": 0},
        **overrides,
    }
    path = folder / qa_exploration.RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _read_offer(tmp_path: Path, **explore_overrides: object) -> qa_exploration.Offer:
    offered = _offer(tmp_path / "offer", {**EXPLORE, **explore_overrides})
    assert isinstance(offered, qa_exploration.Offer)
    return offered


def test_observations_past_the_action_budget_are_dropped_and_stop_is_action_budget(tmp_path: Path) -> None:
    offered = _read_offer(tmp_path, actions=2)
    allowed = [probe.id for item in offered.charters for probe in item.probes]
    assert len(allowed) == 2
    probes = [allowed[0], allowed[1], allowed[0], allowed[1]]
    folder = tmp_path / "over"
    _write_record(folder, stopped="charter-done", observations=[_observation(p) for p in probes])

    result = qa_exploration.read(folder, offered, **_IDENTITY)
    assert isinstance(result, qa_exploration.Exploration)
    assert [obs.probe for obs in result.observations] == probes[:2]
    assert result.dropped_over_budget == 2
    assert result.dropped_out_of_charter == 0
    assert result.stopped == "action-budget"

    at_cap = tmp_path / "at-cap"
    _write_record(at_cap, stopped="charter-done", observations=[_observation(p) for p in probes[:2]])
    exact = qa_exploration.read(at_cap, offered, **_IDENTITY)
    assert isinstance(exact, qa_exploration.Exploration)
    assert exact.dropped_over_budget == 0
    assert exact.stopped == "charter-done"

    bad_stop = tmp_path / "bad-stop"
    _write_record(bad_stop, stopped="crashed", observations=[_observation(p) for p in probes])
    refused = qa_exploration.read(bad_stop, offered, **_IDENTITY)
    assert isinstance(refused, qa_exploration.Refused)


def test_time_overrun_is_flagged(tmp_path: Path) -> None:
    offered = _read_offer(tmp_path, minutes=2)

    over_dir = tmp_path / "over"
    _write_record(over_dir, started_at="2026-12-14T10:00:00Z", ended_at="2026-12-14T10:02:01Z")
    over = qa_exploration.read(over_dir, offered, **_IDENTITY)
    assert isinstance(over, qa_exploration.Exploration)
    assert over.overrun is True
    rendered_over = qa_exploration.render(over)
    assert "Exploratory observations (advisory, not PASS/FAIL evidence)" in rendered_over
    assert "time budget overrun" in rendered_over

    exact_dir = tmp_path / "exact"
    _write_record(exact_dir, started_at="2026-12-14T10:00:00Z", ended_at="2026-12-14T10:02:00Z")
    exact = qa_exploration.read(exact_dir, offered, **_IDENTITY)
    assert isinstance(exact, qa_exploration.Exploration)
    assert exact.overrun is False
    assert "time budget overrun" not in qa_exploration.render(exact)

    for label, started, ended in [
        ("bad-start", "not-a-time", "2026-12-14T10:01:00Z"),
        ("bad-end", "2026-12-14T10:00:00Z", "not-a-time"),
        ("mixed-tz", "2026-12-14T10:00:00Z", "2026-12-14T10:01:00"),
        ("backwards", "2026-12-14T10:02:00Z", "2026-12-14T10:01:00Z"),
    ]:
        bad_dir = tmp_path / label
        _write_record(bad_dir, started_at=started, ended_at=ended)
        assert isinstance(qa_exploration.read(bad_dir, offered, **_IDENTITY), qa_exploration.Refused), label


def test_counterevidence_and_steps_are_kept(tmp_path: Path) -> None:
    offered = _read_offer(tmp_path)
    folder = tmp_path / "run"
    shot = folder / "exploration" / "shot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"png")
    (folder / "result.json").write_text("{}", encoding="utf-8")
    escape_link = folder / "exploration" / "escape.png"
    escape_link.symlink_to(folder / "result.json")

    quoted_step = 'Click `Save` with "double" and \'single\' quotes'
    path_step = "Inspect /Users/alice/repo/app.py and /home/bob/data.db"
    counter = 'Count shows `99` instead of "100" after reload'
    fake_token = "ghp_" + "a" * 36
    long_observed = f"Saw {fake_token} " + ("x" * (qa_exploration.MAX_TEXT + 50))
    _write_record(
        folder,
        observations=[
            _observation(
                steps=[quoted_step, path_step],
                observed=long_observed,
                counterevidence=counter,
                artifacts=[
                    "./exploration/shot.png",
                    "result.json",
                    "exploration/../result.json",
                    "exploration/missing.png",
                    "exploration/escape.png",
                ],
            )
        ],
    )

    result = qa_exploration.read(folder, offered, **_IDENTITY)
    assert isinstance(result, qa_exploration.Exploration)
    assert len(result.observations) == 1
    obs = result.observations[0]
    assert obs.steps == (quoted_step, "Inspect <home> and <home>")
    assert obs.counterevidence == counter
    assert fake_token not in obs.observed
    assert len(obs.observed) == qa_exploration.MAX_TEXT
    assert obs.artifacts == ("exploration/shot.png",)

    rendered = qa_exploration.render(result)
    assert "Exploratory observations (advisory, not PASS/FAIL evidence)" in rendered
    assert f"1. {quoted_step}" in rendered
    assert "2. Inspect <home> and <home>" in rendered
    assert counter in rendered
    assert "reset confirmed" in rendered


@pytest.mark.parametrize(
    ("reset", "expected"),
    [
        ({"command": "make seed", "exit_code": 0}, True),
        ({"command": "make seed", "exit_code": 1}, False),
        ({"command": "rm -rf db", "exit_code": 0}, False),
        ({"command": "make seed", "exit_code": "0"}, False),
        ({"command": "make seed", "exit_code": False}, False),
        (None, False),
    ],
)
def test_reset_counts_only_with_the_configured_command_and_exit_zero(
    tmp_path: Path, reset: object, expected: bool
) -> None:
    offered = _read_offer(tmp_path)
    folder = tmp_path / "run"
    path = _write_record(folder)
    if reset is None:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("reset")
        path.write_text(json.dumps(data), encoding="utf-8")
    else:
        _write_record(folder, reset=reset)

    result = qa_exploration.read(folder, offered, **_IDENTITY)
    assert isinstance(result, qa_exploration.Exploration)
    assert result.reset_confirmed is expected
    phrase = "reset confirmed" if expected else "reset unconfirmed"
    assert phrase in qa_exploration.render(result)


def test_out_of_charter_probe_is_dropped(tmp_path: Path) -> None:
    offered = _read_offer(tmp_path, actions=2)
    allowed = [probe.id for item in offered.charters for probe in item.probes]
    assert len(allowed) == 2
    folder = tmp_path / "run"
    write_probe = sorted(WRITES)[0]
    _write_record(
        folder,
        observations=[
            _observation(write_probe),
            _observation("invented-probe"),
            {"probe": allowed[0], "steps": "not-a-list", "observed": "bad"},
            "not-a-dict",
            _observation(allowed[0]),
            _observation(allowed[1]),
        ],
        scenarios=[{"id": "s-1", "result": "verified"}],
        result="pass",
        status="ok",
    )

    result = qa_exploration.read(folder, offered, **_IDENTITY)
    assert isinstance(result, qa_exploration.Exploration)
    assert [obs.probe for obs in result.observations] == allowed
    assert result.dropped_out_of_charter == 4
    assert result.dropped_over_budget == 0
    assert result.stopped == "charter-done"
    assert not hasattr(result, "scenarios")
    assert not hasattr(result, "result")
    assert not hasattr(result, "status")


@pytest.mark.parametrize(
    ("field", "wrong"),
    [("commit", "other999"), ("run_id", "run-other"), ("lane", "lane-9")],
)
def test_record_for_another_commit_is_refused(tmp_path: Path, field: str, wrong: str) -> None:
    offered = _read_offer(tmp_path)
    folder = tmp_path / field
    _write_record(folder, **{field: wrong})

    refused = qa_exploration.read(folder, offered, **_IDENTITY)
    assert isinstance(refused, qa_exploration.Refused)
    assert refused.reason == "record is for another run, lane or commit"
    line = qa_exploration.render(refused)
    assert "\n" not in line
    assert refused.reason in line

    missing = qa_exploration.read(tmp_path / "missing", offered, **_IDENTITY)
    assert isinstance(missing, qa_exploration.Refused)
    assert missing.reason == "no exploration record"
    assert "\n" not in qa_exploration.render(missing)
    assert missing.reason in qa_exploration.render(missing)

    bad_json = tmp_path / "bad-json"
    bad_path = bad_json / qa_exploration.RECORD
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("{not json", encoding="utf-8")
    malformed = qa_exploration.read(bad_json, offered, **_IDENTITY)
    assert isinstance(malformed, qa_exploration.Refused)
    assert malformed.reason == "malformed exploration record"
    assert "\n" not in qa_exploration.render(malformed)
    assert malformed.reason in qa_exploration.render(malformed)

    non_obj = tmp_path / "non-obj"
    non_obj_path = non_obj / qa_exploration.RECORD
    non_obj_path.parent.mkdir(parents=True, exist_ok=True)
    non_obj_path.write_text("[]", encoding="utf-8")
    assert isinstance(qa_exploration.read(non_obj, offered, **_IDENTITY), qa_exploration.Refused)
