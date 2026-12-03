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
MAX_BYTES = 3072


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
        "296",
        "1.35",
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
    assert "## Context & Anchors" in example
    assert re.search(r"\S+\.\w+:\d+", example)
    assert "## Acceptance criteria" in example
    assert "## Out of scope" in example
