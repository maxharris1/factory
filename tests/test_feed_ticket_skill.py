from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

from lib.evidence.criteria import numbered
from lib.evidence.scenarios import from_plan
from lib.factory_md import parse_factory_context
from lib.feeder import parse_intake
from lib.feeder.template import _brief, parse_brief_design_refs
from lib.feeder_gates import parse_gate_lines
from lib.journeys import QaPlan, qa_plan
from lib.load import split_front_matter
from lib.pstack_pin import ROOT, SKILL_DIRS, install_skills, load_pin, verify_pin
from lib.split_coverage import claims_from_child
from tests.test_feeder import BASE_SHA, issue

SKILL_ROOT = ROOT / "skills" / "factory" / "feed-ticket"
SKILL_MD = SKILL_ROOT / "SKILL.md"
MAX_BYTES = 16500


def _markdown_blocks(text: str) -> list[str]:
    return [match.group(1) for match in re.finditer(r"```markdown\n(.*?)```", text, flags=re.DOTALL)]


def test_feed_ticket_skill_frontmatter_and_size() -> None:
    raw_bytes = SKILL_MD.read_bytes()
    assert len(raw_bytes) <= MAX_BYTES, f"SKILL.md is {len(raw_bytes)} bytes, limit is {MAX_BYTES}"
    text = raw_bytes.decode("utf-8")
    assert "\u2014" not in text
    raw_front, body = split_front_matter(text)
    front = yaml.safe_load(raw_front)
    assert front["name"] == "feed-ticket"
    assert isinstance(front["description"], str) and front["description"].strip()
    assert body.strip()


def test_feed_ticket_skill_is_pinned_and_installable(tmp_path: Path) -> None:
    assert verify_pin(ROOT) == []
    factory_hashes = load_pin(ROOT).factory_hashes()
    expected = hashlib.sha256(SKILL_MD.read_bytes()).hexdigest()
    assert factory_hashes.get("feed-ticket/SKILL.md") == expected

    home = tmp_path / "home"
    assert install_skills(ROOT, home, "local") == []
    for rel in SKILL_DIRS:
        link = home / rel / "feed-ticket"
        assert link.is_symlink()
        assert link.resolve() == SKILL_ROOT.resolve()


def test_feed_ticket_skill_documents_intake_contract() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    for token in (
        "Risk:",
        "risk:high",
        "Plan first:",
        "Depends on:",
        "Touches:",
        "Type:",
        "feature",
        "bug-fix",
        "refactoring",
        "perf-issue",
        "Target branch:",
        "Features:",
        "new:",
        "qa.verify",
        "Blocked by:",
        "Conflicts with:",
        "## Goal",
        "## Context & Anchors",
        "## Acceptance criteria",
        "## Out of scope",
        "qa:",
        "qa(",
        "ops:",
        "ac-1",
        "SF-5",
        "PR #",
        "400",
        "250",
        "1.6",
        "plan:light",
        "plan:full",
        "gh issue create",
        "GH_TOKEN",
        "factory:ready",
        "linear_state",
        "linear_assignees",
    ):
        assert token in text, f"missing contract token: {token}"


def test_examples_pass_intake_and_name_real_paths() -> None:
    ui, _, bug, _ = _markdown_blocks(SKILL_MD.read_text(encoding="utf-8"))
    for example in (ui, bug):
        intake = parse_intake(example, ())
        gates = parse_gate_lines(example, "owner/repo")
        assert not intake.defects and not intake.warnings
        assert intake.risk == "low" and intake.plan_first is False
        assert intake.depends_on == "none" and not gates.blocked_by and not gates.conflicts_with
        assert len(intake.criteria) == 2 and intake.out_of_scope
        assert gates.touches and all((ROOT / path).is_file() for path in gates.touches)
        for heading in ("Goal", "Context & Anchors", "Acceptance criteria", "Out of scope"):
            assert f"## {heading}" in example
    assert "## Design & UX Specification" in ui and "## Design" not in bug
    small = parse_intake(bug, ())
    assert small.ticket_type == "bug-fix" and not small.qa_criteria and not small.design_refs


def test_mixed_example_gives_every_criterion_one_claim_and_standalone_examples_none() -> None:
    ui, mixed, bug, unavailable = _markdown_blocks(SKILL_MD.read_text(encoding="utf-8"))
    intake = parse_intake(mixed, ())
    assert not intake.defects and not intake.warnings and intake.plan_first is True
    assert all((ROOT / path).is_file() for path in parse_gate_lines(mixed, "owner/repo").touches)
    assert len(intake.qa_criteria) == 2
    assert [claim.label for claim in claims_from_child("mixed", mixed)] == ["ac-1", "ac-2", "ac-3", "ac-4"]
    assert claims_from_child("ui", ui) == claims_from_child("bug", bug) == ()

    unavail_intake = parse_intake(unavailable, ())
    assert not unavail_intake.defects and not unavail_intake.warnings and unavail_intake.assumed_environment
    assert all((ROOT / path).is_file() for path in parse_gate_lines(unavailable, "owner/repo").touches)
    assert len(unavail_intake.qa_criteria) == 1
    assert [claim.label for claim in claims_from_child("unavailable", unavailable)] == ["ac-1", "ac-2", "ac-3"]


def test_phone_example_retains_its_reference_and_both_pass_tests_in_the_brief() -> None:
    example = _markdown_blocks(SKILL_MD.read_text(encoding="utf-8"))[0]
    intake = parse_intake(example, ())
    context, findings = parse_factory_context((ROOT / "factory.md").read_text(encoding="utf-8"))
    assert context and context.config.qa and context.config.qa.verify, findings
    verify = context.config.qa.verify
    assert len(intake.journeys) == len(intake.design_refs) == 1
    assert (ROOT / intake.design_refs[0]).is_file()
    feature = intake.journeys[0].id
    assert (ROOT / "skills" / "factory" / verify / "features" / f"{feature}.md").is_file()
    plan = qa_plan(verify, BASE_SHA, intake.journeys, ((c.id, c.text) for c in numbered(example)))
    brief = _brief(
        issue(7, body=example, template=False), context, number=501, branch="factory/issue-7",
        base="main", risk="low", state="building", visible=False, template=intake, qa=plan,
    )
    assert parse_brief_design_refs(brief) == intake.design_refs
    rendered = QaPlan.parse(brief)
    assert rendered and rendered == plan
    scroll, targets = from_plan(rendered).scenarios
    assert [scroll.passes, targets.passes] == [c.text for c in intake.qa_criteria]
    assert "390x844" in scroll.passes and "stationary" in scroll.passes
    assert "390x844" in targets.passes and "44 CSS px" in targets.passes


def test_feed_ticket_skill_documents_first_principles_workflow() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    for token in (
        "Interactive mode",
        "Autonomous mode",
        "Repo-blind",
        "Greenfield",
        "Phase 0",
        "Phase 1",
        "Phase 2",
        "Phase 3",
        "Phase 4",
        "Executive alignment brief",
        "Design & UX Specification",
        "Design ref:",
        "Fidelity rule",
        "State matrix",
        "QA self-containment rule",
        "20,000",
        "Pre-slice",
        "Preserve the whole outcome",
        "Maximize independent work",
        "dependency graph",
        "Check cycles",
        "QA owner",
        "Assign proof before filing",
        "inaccessible",
        "trusted account",
        "No minimum length",
    ):
        assert token in text, f"missing workflow token: {token}"
    assert "2,500" not in text


def _ticket_with_criteria(criteria: list[str], extra_headers: str = "") -> str:
    bullets = "\n".join(f"- {item}" for item in criteria)
    return (
        "Risk: low\n"
        "Plan first: no\n"
        "Depends on: none\n"
        "Touches: lib/app.py\n"
        f"{extra_headers}\n"
        "## Goal\n"
        "Verify criterion routing.\n\n"
        "## Acceptance criteria\n"
        f"{bullets}\n\n"
        "## Out of scope\n"
        "- Unrelated harnesses.\n"
    )


def test_feed_ticket_skill_documents_auto_ops_routing() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    assert "- Untagged items go to the reviewer." not in text
    for token in (
        "no-criteria",
        "Manually",
        "By hand",
        "Install",
        "Restart",
        "Reboot",
        "Rotate",
        "on the box",
        "Max",
        "operator",
        "runs",
        "installs",
        "restarts",
        "sets",
        "rotates",
        "deploys",
    ):
        assert token in text, f"missing auto-ops contract token: {token}"
    assert re.search(
        r"\b(?:Install|Restart|Reboot|Rotate)(?:\s*[/|,]\s*(?:Install|Restart|Reboot|Rotate)){3}\s+the\b",
        text,
        flags=re.IGNORECASE,
    )
    assert re.search(r"qa:.*precedence.*ops", text, flags=re.IGNORECASE)
    assert re.search(r"observable outcomes?.*imperatives?", text, flags=re.IGNORECASE)


def test_feeder_auto_ops_routing_contract() -> None:
    auto_ops_items = (
        "Install the new skill into every harness directory without errors.",
        "Restart the worker daemon after upgrade.",
        "Reboot the host after patching.",
        "Rotate the signing key after cutover.",
        "Manually remove the stale lockfile.",
        "By hand verify the launchd plist.",
        "Confirm the socket exists on the box.",
        "Max runs the migration script.",
        "Verify the operator restarts the service.",
        "Confirm an operator deploys the bundle.",
    )
    for item in auto_ops_items:
        intake = parse_intake(_ticket_with_criteria([item]), ())
        assert intake.criteria == (), f"expected auto-ops for {item!r}"
        assert intake.ops_criteria == (item,), f"expected ops_criteria for {item!r}"
        assert [defect.code for defect in intake.defects] == ["no-criteria"]

    outcome = "The new skill installs into every harness directory without errors."
    outcome_intake = parse_intake(_ticket_with_criteria([outcome]), ())
    assert outcome_intake.criteria == (outcome,)
    assert outcome_intake.ops_criteria == ()
    assert outcome_intake.defects == ()

    qa_item = "qa: Install the new skill on the box and verify it loads."
    qa_intake = parse_intake(
        _ticket_with_criteria([qa_item], extra_headers="Features: skill-install\n"),
        (),
    )
    assert qa_intake.criteria == (qa_item,)
    assert qa_intake.ops_criteria == ()
    assert len(qa_intake.qa_criteria) == 1
    assert qa_intake.defects == ()
