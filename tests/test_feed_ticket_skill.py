from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

from lib.feeder import parse_intake
from lib.feeder_gates import parse_gate_lines
from lib.load import split_front_matter
from lib.pstack_pin import ROOT, SKILL_DIRS, install_skills, load_pin, verify_pin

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


def test_feed_ticket_skill_example_passes_feeder_intake_and_gates() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    blocks = _markdown_blocks(text)
    assert len(blocks) == 1, f"expected 1 markdown example block, found {len(blocks)}"
    example = blocks[0]

    intake = parse_intake(example, ())
    assert intake.defects == ()
    assert intake.warnings == ()
    assert intake.risk == "low"
    assert intake.plan_first is False
    assert intake.depends_on == "none"
    assert len(intake.criteria) >= 1
    assert len(intake.out_of_scope) >= 1

    gates = parse_gate_lines(example, "owner/repo")
    assert len(gates.touches) >= 1
    assert gates.blocked_by == frozenset()
    assert gates.conflicts_with == frozenset()

    assert "## Goal" in example
    assert "## Design & UX Specification" in example
    assert "## Context & Anchors" in example
    assert re.search(r"\S+\.\w+:\d+", example)
    assert "## Acceptance criteria" in example
    assert "## Out of scope" in example
    assert len(intake.journeys) == 1
    assert len(intake.qa_criteria) == 1
    assert len(intake.design_refs) == 1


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
    ):
        assert token in text, f"missing workflow token: {token}"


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
