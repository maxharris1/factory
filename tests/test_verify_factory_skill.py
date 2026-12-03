from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import yaml

from lib.brief import render_qa_brief
from lib.journeys import map_ids, skill_dir
from lib.load import split_front_matter
from lib.pstack_pin import ROOT, load_pin, verify_pin
from tests.regenerate_brief_snapshots import QA_FACTS

SKILL_ROOT = ROOT / "skills" / "factory" / "verify-factory"
SKILL_MD = SKILL_ROOT / "SKILL.md"
FEATURES_DIR = SKILL_ROOT / "features"
EXPECTED_JOURNEYS = frozenset({
    "dashboard-mission-control",
    "dashboard-backlog-gates",
    "cli-scratch-db",
})
EXPECTED_PINNED = frozenset({
    "verify-factory/SKILL.md",
    "verify-factory/features/README.md",
    "verify-factory/features/cli-scratch-db.md",
    "verify-factory/features/dashboard-backlog-gates.md",
    "verify-factory/features/dashboard-mission-control.md",
})


def _headings(text: str, level: int) -> list[str]:
    marker, inside, found = "#" * level + " ", False, []
    for line in text.splitlines():
        if line.startswith("```"):
            inside = not inside
        elif not inside and line.startswith(marker):
            found.append(line[len(marker):].strip())
    return found


def _intro_paragraph(text: str) -> str:
    lines = text.splitlines()
    h1_index = next(i for i, line in enumerate(lines) if line.startswith("# "))
    h2_index = next(i for i, line in enumerate(lines[h1_index + 1:], start=h1_index + 1) if line.startswith("## "))
    return "\n".join(line.strip() for line in lines[h1_index + 1:h2_index] if line.strip())


def test_verify_factory_skill_frontmatter_and_sections() -> None:
    raw, body = split_front_matter(SKILL_MD.read_text(encoding="utf-8"))
    front = yaml.safe_load(raw)
    assert front["name"] == "verify-factory"
    assert isinstance(front["description"], str) and front["description"].strip()
    assert _headings(body, 2) == ["Launch", "Doctor", "Drive", "Evidence", "Cleanup"]


def test_verify_factory_skill_enforces_scratch_db_and_lane_rules() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    for token in (
        "deploy/qa-dashboard-lane.py",
        "QA_LANE_DIR",
        "QA_LANE_PORT",
        "QA_LANE_PACK",
        "ORCH_DB",
        "ORCH_STATE_DIR",
        "bin/orch init-db",
        "/status.json",
        "/tickets.json",
        "/evals.json",
        "/api/session",
        "link-text",
        "LIVE",
    ):
        assert token in text, token
    lower = text.lower()
    assert "never open a live `orch.db`" in lower
    assert "never kill by process name" in lower


def test_verify_factory_feature_map_and_journeys() -> None:
    readme = (FEATURES_DIR / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(\./([^)]+)\)", readme)
    assert links
    assert len(links) == len(set(links))
    linked_files = {FEATURES_DIR / rel for rel in links}
    actual_journeys = {path for path in FEATURES_DIR.glob("*.md") if path.name != "README.md"}
    assert linked_files == actual_journeys
    for path in sorted(actual_journeys):
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert len(_headings(text, 1)) == 1
        assert _intro_paragraph(text)
        assert _headings(text, 2) == [
            "Sub-features",
            "How to get to it (user POV)",
            "Driving it with verify-factory",
            "Gotchas",
        ]


def test_verify_factory_journeys_and_brief_discovery() -> None:
    skill_paths = tuple(sorted(path.relative_to(ROOT).as_posix() for path in ROOT.rglob("verify-factory/SKILL.md")))
    assert skill_paths == ("skills/factory/verify-factory/SKILL.md",)
    assert skill_dir(skill_paths, "verify-factory") == "skills/factory/verify-factory"
    assert map_ids(path.name for path in FEATURES_DIR.iterdir()) == EXPECTED_JOURNEYS
    brief = render_qa_brief(replace(QA_FACTS, verify="verify-factory"), "claude-cloud")
    assert "git ls-files '*/verify-factory/SKILL.md'" in brief
    assert '"method": "verify-factory"' in brief


def test_verify_factory_is_pinned_in_skills_lock() -> None:
    assert verify_pin(ROOT) == []
    factory_hashes = load_pin(ROOT).factory_hashes()
    assert EXPECTED_PINNED <= set(factory_hashes)
