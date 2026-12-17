from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from lib import qa_capabilities as caps, qa_cloud, qa_exploration
from lib.brief.qa import POST_BOOT_HEADING
from lib.brief.qa import Scenario as LaneScenario
from lib.dispatch import qa as dispatch_qa
from lib.factory_md import FactoryConfig, QaExploration, load_factory_md, parse_factory_md
from lib.handoff import parse_comment
from lib.journeys import Journey
from lib.qa_cloud import Detail, ExplorationBinding, decide, exploration_status
from lib.qa_env_manifest import ScratchResources, build_manifest, probe_job_for
from lib.qa_observations import Observations, needs_docker
from lib.qa_run_detail import read_qa_run_detail
from lib.qa_runners.claude_cloud import BotSshTarget, ClaudeCloudConfig, ClaudeCloudRunner
from lib.ticket_check import preview_ticket
from tests.cursor_api_fake import CursorApiFake
from tests.qa_support import Harness, ready
from tests.qa_support import REPO as QA_REPO
from tests.regenerate_brief_snapshots import HEAD
from tests.test_qa_claude_cloud import CANNED_OK, _CannedOpTransport, _requests
from tests.test_qa_exploration_dispatch import _brief_and_issue
from tests.test_qa_pilot_end_to_end import (
    _ADVISORY,
    _CAPTURES,
    _CONTROLS,
    _DECLINED,
    _RUNNERS,
    _DelayedRowPage,
    _recommendation,
)
from tests.test_qa_pilot_worker import _RuntimeHarness, _cloud_runner, _run_delivered_command, server as server

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

ROOT = Path(__file__).resolve().parents[1]
RESET = (
    "python3 scripts/qa_dashboard_reset.py reset --root /tmp/factory-qa-lane/run"
    " --lane lane-1 --run-id dashboard-qa-run"
)
PROPOSED = (
    "  fixtures:\n"
    f"    load: {RESET}\n"
    "  exploration:\n"
    "    enabled: true\n"
    "    journeys: [dashboard-qa-run]\n"
    "    minutes: 2\n"
    "    actions: 3\n"
)
PILOT = QaExploration(journeys=("dashboard-qa-run",), minutes=2, actions=3)
SELECTION = "User selects one run row and opens its detail panel."
UNRELATED = {
    "dashboard-qa-lane": ("dashboard-qa-lane",),
    "dashboard-ticket-run": ("dashboard-ticket-run",),
    "mixed": ("dashboard-qa-run", "dashboard-qa-lane"),
}
MONITORING = "## First ten eligible attempts"


def _factory_text() -> str:
    return (ROOT / "factory.md").read_text(encoding="utf-8")


def _parse(text: str) -> FactoryConfig:
    config, findings = parse_factory_md(text)
    assert config is not None and findings == [], findings
    return config


def _proposed() -> FactoryConfig:
    return _parse(_factory_text())


def _rolled_back() -> FactoryConfig:
    return _parse(_factory_text().replace(PROPOSED, "", 1))


def _criterion(journeys: tuple[str, ...]) -> str:
    return f"qa({', '.join(journeys)}): {SELECTION}"


def _ticket(journeys: tuple[str, ...]):
    return _brief_and_issue(tuple(Journey(item) for item in journeys), (("ac-1", _criterion(journeys)),))


def _queued(tmp_path: Path, factory: FactoryConfig, journeys: tuple[str, ...]) -> list[dict]:
    brief, issue_body = _ticket(journeys)
    run = Harness(tmp_path, factory.qa, brief=brief, issue_body=issue_body)
    run.post("r1", ready(HEAD), head=HEAD)
    run.poll()
    return [{key: value for key, value in job.items() if key != "run_id"} for job in run.qa_jobs()]


def test_parsed_factory_md_enables_only_the_dashboard_run_pilot() -> None:
    factory, findings = load_factory_md(ROOT / "factory.md")
    assert factory is not None and findings == []
    assert factory.qa.exploration == PILOT
    assert factory.qa.fixtures_load == RESET
    assert not needs_docker(factory.qa)
    assert factory.qa == replace(_rolled_back().qa, exploration=PILOT, fixtures_load=RESET)


def test_factory_md_rollback_is_one_hunk() -> None:
    text = _factory_text()
    assert text.count(PROPOSED) == 1
    front_matter = text.split("---\n")[1]
    assert front_matter.count("fixtures:") == front_matter.count("exploration:") == 1
    assert _rolled_back().qa.exploration is None


def test_rollback_restores_pre_pilot_config() -> None:
    proposed, rolled_back = _proposed(), _rolled_back()
    assert rolled_back.qa.exploration is None and rolled_back.qa.fixtures_load is None
    assert replace(proposed, qa=replace(proposed.qa, exploration=None, fixtures_load=None)) == rolled_back
    for config in (proposed, rolled_back):
        assert config.qa.gate == "block"
        assert [runner.name for runner in config.qa.runners] == ["cursor-cloud", "claude-cloud"]
        assert config.qa.allocation is None and not config.qa.shootout
        assert (config.qa.timeout_minutes, config.qa.lanes) == (30, 1)
        assert config.hold.approver == "maxharris1" and "factory.md" in config.hold.paths
    assert (proposed.routing, proposed.qa.allocation) == (rolled_back.routing, rolled_back.qa.allocation)


def _manifest(qa, *, fixtures: str = caps.MEASURED, complete: bool = True):
    lane, run = "lane-1", "run-1"
    return build_manifest(
        probe_job_for("claude-cloud", qa, lane, run, browser=True),
        Observations((caps.Capability(caps.FIXTURES, fixtures),), (), (), complete, ()),
        (),
        origin="dispatched",
        scratch=ScratchResources(lane, run, (f"/tmp/{lane}/fixture.db",)),
    )


def test_offer_needs_head_lane_first_attempt_and_measured_reset(tmp_path: Path) -> None:
    qa = _proposed().qa
    [job] = _queued(tmp_path, _proposed(), ("dashboard-qa-run",))
    found = qa_exploration.config(job["exploration"])
    [live] = job["live"]
    scenarios = (LaneScenario("s-1", "ac-1", (live["steps"],), live["passes"], "none", ()),)

    offered = qa_exploration.offer(found, scenarios, _manifest(qa), qa, kind="head")
    assert isinstance(offered, qa_exploration.Offer)
    assert (offered.minutes, offered.actions, offered.reset) == (2, 3, RESET)
    assert {charter.action for charter in offered.charters} == {"read"}
    assert [probe.id for charter in offered.charters for probe in charter.probes] == ["selection-rapid-switch"]

    declined = {
        "base": qa_exploration.offer(found, scenarios, _manifest(qa), qa, kind="base-check"),
        "regression": qa_exploration.offer(found, scenarios, _manifest(qa), qa, kind="regression"),
        "attempt 2": qa_exploration.offer(found, scenarios, _manifest(qa), qa, kind="head", attempt=2),
        "unmeasured": qa_exploration.offer(found, scenarios, _manifest(qa, fixtures=caps.UNVERIFIED), qa, kind="head"),
        "incomplete": qa_exploration.offer(found, scenarios, _manifest(qa, complete=False), qa, kind="head"),
        "rolled back": qa_exploration.offer(found, scenarios, _manifest(qa), _rolled_back().qa, kind="head"),
    }
    assert {case: item.reason for case, item in declined.items()} == {
        "base": "base-check lanes do not explore",
        "regression": "regression lanes do not explore",
        "attempt 2": "replacement lane does not repeat exploration",
        "unmeasured": "fixture reset is not measured",
        "incomplete": "no complete environment manifest",
        "rolled back": "fixture reset is not measured",
    }


def test_budget_fits_inside_the_lane_deadline() -> None:
    qa = _proposed().qa
    assert qa.exploration.minutes * 2 <= qa.timeout_minutes
    assert qa.exploration.minutes + qa_exploration.HANDOVER_MARGIN_MINUTES < qa.timeout_minutes
    assert not qa_exploration.has_handover_reserve(419, qa.exploration.minutes)
    assert qa_exploration.has_handover_reserve(420, qa.exploration.minutes)


def test_dispatch_offers_read_only_exploration_for_dashboard_qa_run(tmp_path: Path) -> None:
    [job] = _queued(tmp_path, _proposed(), ("dashboard-qa-run",))
    assert (job["arm"], job["scenarios"]) == ("primary", ["qa-1"])
    assert job["runner"] == "cursor-cloud"
    assert job["exploration"] == {
        "minutes": 2, "actions": 3, "action": "read", "consequences": [], "fixtures": [],
        "scenarios": ["qa-1"], "reset": RESET,
    }


@pytest.mark.parametrize("case", list(UNRELATED))
def test_unrelated_journeys_keep_identical_jobs(tmp_path: Path, case: str) -> None:
    proposed = _queued(tmp_path / "proposed", _proposed(), UNRELATED[case])
    rolled_back = _queued(tmp_path / "rolled-back", _rolled_back(), UNRELATED[case])
    assert len(proposed) == 1 and "exploration" not in proposed[0]
    assert proposed == rolled_back


def test_fixture_loader_only_changes_fixture_advisories() -> None:
    draft = """\
Risk: low
Plan first: no
Depends on: none
Touches: lib/dashboard_pages/qa_run.py
Features: dashboard-qa-run

## Goal
Show the run detail.

## Acceptance criteria
- qa(dashboard-qa-run): Using a seeded fixture, select one run row and open its detail panel.

## Out of scope
- Layout redesign.
"""

    def warnings(factory: FactoryConfig) -> set[tuple[str, str, str | None]]:
        found = preview_ticket(draft, repo=QA_REPO, factory=factory, feature_ids=("dashboard-qa-run",))
        return {(item.code, item.field, item.value) for item in found.warnings}

    proposed, rolled_back = warnings(_proposed()), warnings(_rolled_back())
    assert proposed < rolled_back
    assert {code for code, _, _ in rolled_back - proposed} == {"missing-fixture-info"}


def _claude_cloud_for(qa, root: Path, helper: _CannedOpTransport, api: CursorApiFake):
    fallback = _cloud_runner(root, helper, api)
    environment = next((runner.environment for runner in qa.runners if runner.name == "claude-cloud"), None)

    def make(name: str):
        if name != "claude-cloud":
            return fallback(name)
        return ClaudeCloudRunner(
            ClaudeCloudConfig(
                config_dir=root / "claude-qa",
                work_root=root / "claude-work",
                repo_cache_root=root / "claude-repos",
                environments={environment: "ccpool_qa_x_01"},
            ),
            home=root / "home",
            environ={},
            remote=lambda: BotSshTarget("pc", "pc-wsl-claude-bot", "claude-bot", str(root / "bot-work")),
            transport=helper,
        )

    return make


def _lane_factory(text: str, server: str, runner: str) -> str:
    boot = re.search(r"^    boot: .*$", text, re.M).group(0)
    runners = re.search(r"^  runners: .*$", text, re.M).group(0)
    [other] = [name for name in _RUNNERS if name != runner]
    other_block = re.search(rf"^  {other.replace('-', '_')}:\n(?:    .*\n)+", text, re.M).group(0)
    return (
        text.replace(boot, "    boot: python app.py", 1)
        .replace(other_block, "", 1)
        .replace("base_url: http://127.0.0.1:8787/", f"base_url: {server}", 1)
        .replace(runners, f"  runners: [{runner}]", 1)
    )


def _evidence(stored: Path, run_id: str) -> dict[str, object]:
    files = {
        rel: hashlib.sha256(path.read_bytes().replace(run_id.encode(), b"<run>")).hexdigest()
        for path in sorted(stored.rglob("*"))
        if path.is_file() and (rel := path.relative_to(stored).as_posix()).split("/")[0] != "exploration"
        and rel != "manifest.json"
    }
    manifest = json.loads((stored / "manifest.json").read_bytes())
    listed = [item["path"] for item in manifest["files"] if not item["path"].startswith("exploration/")]
    return {"files": files, "manifest": (listed, manifest["mismatches"])}


def _proposed_run(
    root: Path, server: str, *, text: str, journeys: tuple[str, ...], runner: str,
    defective: bool = False, seeded: bool = True,
) -> dict:
    root.mkdir()
    lane_text = _lane_factory(text, server, runner)
    factory = _parse(lane_text)
    helper = _CannedOpTransport(CANNED_OK)
    with pytest.MonkeyPatch.context() as patch, CursorApiFake() as api:
        fx = _RuntimeHarness(
            root, patch, server, _DelayedRowPage(defective=defective), repo=QA_REPO,
            runners=(runner,), make_runner=_claude_cloud_for(factory.qa, root, helper, api),
        )
        (root / "factory.md").write_text(lane_text, encoding="utf-8")
        brief, issue_body = _ticket(journeys)
        dispatch = Harness(root, factory.qa, brief=brief, issue_body=issue_body)
        fx.factory = dispatch.thread.base.factory
        dispatch.post("r1", ready(HEAD), head=HEAD)
        dispatch.poll()
        [queued] = dispatch.qa_jobs()

        fx.worker.tick()
        [row] = fx.rows()
        assert queued["runner"] == row.runner == runner
        if runner == "claude-cloud":
            [launch] = _requests(helper, "launch")
            delivered = launch["brief"]
        else:
            [post] = [r.json_body for r in api.requests if (r.method, r.path) == ("POST", "/v1/agents")]
            delivered = post["prompt"]["text"]
        folder = root / "worker-1"
        fx.write_result(row, folder)
        if seeded:
            fx.seed_lane(row.lane_id)
        if POST_BOOT_HEADING in delivered:
            _run_delivered_command(delivered, folder)
        fx.upload(row, folder)
        fx.worker.tick()

    [(_, body)] = fx.posted
    response = parse_comment(body).as_dict()
    dispatch.post("q1", body)
    dispatch.poll()

    [(run_id, state, result, evidence_dir)] = dispatch.rows("SELECT run_id, state, result, evidence_dir FROM qa_runs")
    with closing(sqlite3.connect(root / "orch.db")) as conn:
        conn.row_factory = sqlite3.Row
        status = dispatch_qa._status(conn, QA_REPO, dispatch.thread.base.ticket_id, HEAD)
        run = read_qa_run_detail(conn, run_id, evidence_root=(root / "evidence").resolve())
    stored = Path(evidence_dir) / "lane-1"
    blocks = [part for part in body.split("\n\n") if part.startswith(_ADVISORY)]
    return {
        "queued": queued,
        "delivered": re.sub(
            r"(/handover-\d+-)[0-9a-f]{12}\b", r"\1<identity>",
            delivered.replace(run_id, "<run>").replace(row.lane_id, "<lane>"),
        ),
        "required": {
            "response": {key: value for key, value in response.items() if key != "head"},
            "durable": (state, result),
            "decision": decide(fx.rows(), Detail.of(queued)).result,
            "gate": type(dispatch_qa.decide_gate("APPROVE", status, checked=True)).__name__,
            "verdict": run["verdict"],
            "scenarios": [scenario["result"] for scenario in run["scenarios"]],
        },
        "effects": {
            "comments": len(fx.posted),
            "qa_runs": dispatch.rows("SELECT head, scope, runner, arm, state, result FROM qa_runs"),
            "qa_lanes": dispatch.rows("SELECT lane_no, kind, runner, attempt, state FROM qa_lanes ORDER BY lane_no"),
            "jobs": dispatch.rows("SELECT action, recipient, state FROM jobs ORDER BY rowid"),
            "evidence": _evidence(stored, run_id),
        },
        "head": response["head"],
        "advisory": blocks[0] if blocks else None,
        "exploration": run["evidence"]["exploratory"],
        "captures": json.loads((stored / _CAPTURES).read_bytes()) if (stored / _CAPTURES).is_file() else None,
    }


@pytest.mark.parametrize("runner", _RUNNERS)
def test_controls_match_disabled_mode_on_proposed_config(
    tmp_path_factory: pytest.TempPathFactory, server: str, runner: str,
) -> None:
    root = tmp_path_factory.mktemp(runner)
    proposed, rolled_back = _factory_text(), _factory_text().replace(PROPOSED, "", 1)
    runs, disabled = {}, {}
    for case in _CONTROLS:
        options = {"journeys": ("dashboard-qa-run",), "runner": runner,
                   "defective": case == "stale-proof", "seeded": case != "unavailable-reset"}
        runs[case] = _proposed_run(root / case, server, text=proposed, **options)
        disabled[case] = _proposed_run(root / f"{case}-disabled", server, text=rolled_back, **options)

    for case in _CONTROLS:
        pilot, off = runs[case], disabled[case]
        assert pilot["queued"]["exploration"]["reset"] == RESET
        assert "exploration" not in off["queued"]
        assert POST_BOOT_HEADING in pilot["delivered"] and POST_BOOT_HEADING not in off["delivered"]
        assert pilot["required"] == off["required"]
        assert pilot["effects"] == off["effects"]
        assert (off["advisory"], off["captures"]) == (None, None)
        print(f"{runner} {case} required={pilot['required']['verdict']} advisory={pilot['advisory']!r}")

    assert runs["unavailable-reset"]["exploration"]["lanes"][0]["stage_reason"] == _DECLINED["reason"]
    required = disabled["healthy"]["required"]
    assert _recommendation(runner, runs, required) == "inconclusive: live evidence missing"
    for case in _CONTROLS:
        wrong = runs["stale-proof" if case == "healthy" else "healthy"]
        assert _recommendation(runner, {**runs, case: wrong}, required) == f"blocked: {case}/{runner}"


def test_unrelated_journey_lane_brief_matches_pre_pilot(tmp_path: Path, server: str) -> None:
    options = {"journeys": UNRELATED["dashboard-qa-lane"], "runner": "claude-cloud"}
    pilot = _proposed_run(tmp_path / "proposed", server, text=_factory_text(), **options)
    off = _proposed_run(tmp_path / "off", server, text=_factory_text().replace(PROPOSED, "", 1), **options)
    assert POST_BOOT_HEADING not in pilot["delivered"]
    assert pilot["delivered"] == off["delivered"]
    assert pilot["required"] == off["required"] and pilot["effects"] == off["effects"]


def test_rolled_back_jobs_match_pre_pilot(tmp_path: Path, server: str) -> None:
    rolled_back = _factory_text().replace(PROPOSED, "", 1)
    run = _proposed_run(
        tmp_path / "run", server, text=rolled_back, journeys=("dashboard-qa-run",), runner="claude-cloud",
    )
    unrelated = _proposed_run(
        tmp_path / "unrelated", server, text=rolled_back, journeys=UNRELATED["dashboard-qa-lane"],
        runner="claude-cloud",
    )
    assert "exploration" not in run["queued"]
    assert POST_BOOT_HEADING not in run["delivered"] and "Exploration (optional)" not in run["delivered"]
    assert run["required"] == unrelated["required"] and run["effects"] == unrelated["effects"]
    assert (run["advisory"], run["exploration"]["lanes"]) == (None, [])


def _section(text: str, heading: str) -> str:
    start = text.index(heading + "\n")
    end = text.find("\n## ", start + len(heading))
    return text[start:] if end < 0 else text[start:end]


def test_monitoring_doc_names_sample_and_stop_rules() -> None:
    section = _section((ROOT / "docs/architecture/dashboard-pilot.md").read_text(encoding="utf-8"), MONITORING)
    for phrase in (
        "first ten eligible attempts",
        "pending",
        "feasibility",
        "claude-cloud",
        "cursor-cloud",
        "lost handover",
        "counterexample",
        "stop immediately",
        "cross-lane",
        "required-proof drift",
        "handover reserve",
    ):
        assert phrase in section.lower(), phrase
    assert RESET in section
    for reason in (
        "declined: fixture reset is not measured",
        "replacement lane does not repeat exploration",
        "stale measurement (lane, owner)",
        "required proof changed during exploration",
        "reset unconfirmed",
    ):
        assert f"`{reason}`" in section, reason
    assert "GET /api/qa/runs/<run_id>" in section
    assert "on its Ticket page" not in section


def test_monitoring_doc_quotes_declined_reasons_as_the_run_detail_shows_them(tmp_path: Path) -> None:
    section = _section((ROOT / "docs/architecture/dashboard-pilot.md").read_text(encoding="utf-8"), MONITORING)
    qa = _proposed().qa
    [job] = _queued(tmp_path, _proposed(), ("dashboard-qa-run",))
    detail = Detail.of({**job, "run_id": "0" * 32})
    scenarios = tuple(qa_cloud._scenario(detail.live[item]) for item in job["scenarios"])
    binding = ExplorationBinding(HEAD, "0" * 32, "lane-1", 1, 1, "claude-cloud", "head")
    for offer in ("exploration not enabled", "too little lane time for the budget and Hand-over"):
        status = exploration_status(
            qa_exploration.config(job["exploration"]),
            scenarios,
            binding=binding,
            timeout_minutes=qa.timeout_minutes,
            reset=qa.fixtures_load,
            measurement={"offer": offer},
            record=qa_exploration.Refused("no exploration record"),
            resolve_artifact=lambda item: None,
        )
        assert status is not None and status.reason == f"declined: {offer}"
        assert f"`{status.reason}`" in section, status.reason
        assert f"`{offer}`" not in section, offer
    for internal in ("fixture reset skipped (handover reserve)", "reset readback skipped (handover reserve)"):
        assert internal not in section, internal
