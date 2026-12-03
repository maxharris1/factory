from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import yaml

from lib.dispatch.qa import CoveredNoRunReason
from lib.factory_md import QaRunner, parse_factory_md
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
    assert "`qa-no-scenarios`" in checklist_step(3)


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
