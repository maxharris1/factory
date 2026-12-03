from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import yaml

from lib.brief.common import LIVE_SECTION_CUTOFF
from lib.dispatch.qa import CoveredNoRunReason, NoRun, Run, ScopeInput, decide_scope
from lib.factory_md import QaRunner, parse_factory_md
from lib.orch_yml import load_orch_yml
from tests.test_factory_md import qa_text

ROOT = Path(__file__).resolve().parents[1]
PLAN = (ROOT / "docs/plans/qa-phase3-product-rollout.md").read_text(encoding="utf-8")
ONBOARDING = (ROOT / "docs/qa-onboarding.md").read_text(encoding="utf-8")


def section(text: str, heading: str) -> str:
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def rule(title: str) -> str:
    rules = section(PLAN, "Governing rules")
    return next(block for block in re.split(r"\n(?=\d+\. )", rules) if f"**{title}" in block)


def checklist_step(number: int) -> str:
    steps = section(PLAN, "Per-repo go-live checklist")
    return next(block for block in re.split(r"\n(?=\d+\. )", steps) if block.startswith(f"{number}. "))


def test_the_paths_rule_says_a_path_with_no_journey_ships_as_covered() -> None:
    assert "qa-no-scenarios" in get_args(CoveredNoRunReason)
    paths = rule("Explicit `qa.paths`")
    assert "`qa-no-scenarios`" in paths
    assert "ships" in paths
    assert "fail closed" not in PLAN
    assert "`qa-no-scenarios`" in checklist_step(4)


def test_the_visual_hold_rule_names_when_a_pass_holds_the_ship() -> None:
    hold = rule("Visual hold policy")
    for fact in ("`ship: merge`", "`ship: handoff`", "`gate: report`", "before its evidence"):
        assert fact in hold, f"visual hold rule is missing {fact}"


def test_the_smoke_step_uses_the_onboarding_smoke_command() -> None:
    smoke = section(ONBOARDING, "5. Run the QA worker").split("### Smoke", 1)[1]
    command = re.search(r"`(python3 -I [^`]*?orch qa smoke) --repo", smoke)
    assert command is not None
    step = checklist_step(1)
    assert command.group(1) in step
    assert "--runner claude-cloud" in step and "--runner cursor-cloud" in step


def test_the_go_live_stanza_passes_check_config_with_both_cloud_runners() -> None:
    stanza = re.search(r"```yaml\n(.*?)```", section(PLAN, "Per-repo go-live checklist"), re.S)
    assert stanza is not None
    qa = yaml.safe_load(stanza.group(1))["qa"]
    config, findings = parse_factory_md(qa_text(qa), strict=True)

    assert findings == []
    assert config is not None and config.qa is not None
    assert "local_docker" not in qa
    assert config.qa.runners == (
        QaRunner("claude-cloud", "qa-tracy", None),
        QaRunner("cursor-cloud", "qa-tracy", None),
    )
    assert config.qa.visual_hold is True
    assert config.qa.verify == "verify-tracy"
    assert config.qa.paths


def test_the_cloud_environment_step_names_both_provider_mappings() -> None:
    step = checklist_step(2)
    for fact in ("ORCH_QA_CLAUDE_ENVIRONMENTS", "ccpool_", "`qa.cursor_cloud.environment`"):
        assert fact in step, f"environment step is missing {fact}"


def scope(live_ids: tuple[str, ...], touched: bool) -> Run | NoRun:
    return decide_scope(ScopeInput(live_ids, None, None, touched, None, 200, ()))


def test_the_paths_rule_says_live_scenarios_not_path_matches_decide_a_run() -> None:
    assert scope((), touched=True) == NoRun("qa-no-scenarios")
    assert scope(("qa-1",), touched=False) == Run("full", ("qa-1",))
    paths = rule("Explicit `qa.paths`")
    for fact in ("live scenario", "`Features:`", "`qa:`", "`## Verify, live`", "`match_pr_surface`", "separate prerequisite"):
        assert fact in paths, f"paths rule is missing {fact}"
    assert LIVE_SECTION_CUTOFF.date().isoformat() in paths


def test_the_go_live_checklist_requires_live_scenarios_not_only_journey_coverage() -> None:
    step = checklist_step(4)
    for fact in ("`Features:`", "`qa:`", "`### QA journeys`"):
        assert fact in step, f"journey step is missing {fact}"
    assert "separate prerequisite" in section(PLAN, "Finishing `maxharris1/factory` (Phase 1 -> Phase 2)")
    assert "land `#2872`" not in PLAN.lower()
    assert "`Features:`" in checklist_step(6)


def test_the_worker_restarts_after_host_config_changes_and_before_enabling() -> None:
    restart = checklist_step(3)
    commands = section(ONBOARDING, "5. Run the QA worker")
    assert "`deploy/qa-worker-service.sh restart`" in commands
    assert "`deploy/qa-worker-service.sh status`" in commands
    for fact in ("`deploy/qa-worker-service.sh restart`", "`deploy/qa-worker-service.sh status`", "systemctl --user restart orch-qa-worker", "smoke"):
        assert fact in restart, f"restart step is missing {fact}"
    assert "orch.local.yml" in checklist_step(1) and "ORCH_QA_CLAUDE_ENVIRONMENTS" in checklist_step(2)
    assert "`enabled: true`" in checklist_step(5)
    assert "restart" in rule("Capacity & yielding")
    remaining = section(PLAN, "Finishing `maxharris1/factory` (Phase 1 -> Phase 2)").split(
        "Remaining on `maxharris1/factory`:", 1
    )[1]
    capacity_bullet = next(line for line in remaining.splitlines() if line.startswith("- ") and "`#782`" in line)
    assert "restart" in capacity_bullet.lower()


def test_the_plan_names_when_each_gate_first_schedules_qa() -> None:
    gate_test = "test_report_mode_waits_for_accepted_approve_while_block_starts_on_ready"
    assert f"def {gate_test}(" in (ROOT / "tests/test_qa_gate_table.py").read_text(encoding="utf-8")
    assert "first ready" not in PLAN
    paths = rule("Explicit `qa.paths`")
    for fact in ("when QA is first scheduled", "`gate: report`", "accepted APPROVE", "`gate: block`", "`ready`", gate_test):
        assert fact in paths, f"paths rule is missing {fact}"
    assert "accepted APPROVE" in checklist_step(6)


def test_the_capacity_rule_matches_the_approved_782_decision() -> None:
    raw_orch = yaml.safe_load((ROOT / "orch.yml").read_text(encoding="utf-8"))
    assert "max_cloud_lanes" not in raw_orch["qa"]

    config, _ = load_orch_yml(ROOT / "orch.yml", overlay=False, allow_placeholders=True)
    assert config is not None
    assert config.qa.max_cloud_lanes == 10
    assert dict(config.qa.shares_usage_with) == {
        "claude-cloud": "claude",
        "cursor-cloud": "cursor",
    }

    measurements = (ROOT / "docs/plans/qa-cloud-lane-measurements.md").read_text(encoding="utf-8")
    capacity_notes = section(measurements, "Capacity and usage (#782)")
    assert "`qa.max_cloud_lanes` left unset (loader default 10)" in capacity_notes
    assert "before-and-after usage on both accounts" in capacity_notes

    lower_plan = PLAN.lower()
    assert "set `qa.max_cloud_lanes`" not in lower_plan
    assert "run `#782`" not in lower_plan

    facts = (
        "#2901",
        "`qa.max_cloud_lanes`",
        "unset",
        "10",
        "`qa.shares_usage_with`",
        "claude-cloud",
        "cursor-cloud",
        "restart",
        "before-and-after usage",
        "claude-max-2",
        "cursor-ultra",
        "verify-factory",
    )
    for name, block in (
        ("capacity rule", rule("Capacity & yielding")),
        ("finishing section", section(PLAN, "Finishing `maxharris1/factory` (Phase 1 -> Phase 2)")),
    ):
        for fact in facts:
            assert fact in block, f"{name} is missing {fact}"
