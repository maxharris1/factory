from __future__ import annotations

from hashlib import sha256

import pytest

from lib import orchestrator_runner
from lib.brief import render_brief, render_qa_brief
from lib.brief.common import BOTS
from lib.brief.skills import pinned_paths
from lib.factory_md import QA_RUNNERS
from lib.followups import maintenance_brief
from lib.handoff_marker import handoff_marker
from lib.pstack_pin import ROOT, load_pin
from lib.skill_preflight import pinned_files
from lib.telemetry import SkillReads
from tests.regenerate_brief_snapshots import BOX_FACTORY_ROOT, CASES, HEAD, QA_CASES, _job

DOCUMENT = ROOT / "docs/architecture/agent-skills.md"
HEADING = "## Pinned inventory"
FILES = {
    "builder": ("skills/factory/factory-builder/SKILL.md", "Select the builder playbook and handoff steps."),
    "engineering": ("skills/factory/headless-engineering/SKILL.md", "Apply the ticket type and delegation rules."),
    "plan": ("skills/factory/headless-plan/SKILL.md", "Check the design against source and map criteria to proof."),
    "tdd": ("skills/pstack/skills/tdd/SKILL.md", "Start with a failing test when a cheap reproduction exists."),
    "proof": ("skills/pstack/skills/principle-prove-it-works/SKILL.md", "Verify the result on the real artifact."),
    "comments": ("skills/pstack/agents/comment-sicko.md", "Check new comments and docstrings before ready."),
    "reviewer": ("skills/factory/factory-reviewer/SKILL.md", "Apply the review mode and issue the verdict."),
    "audit": ("skills/factory/headless-review/SKILL.md", "Check affected callers and run the adversarial review."),
    "claude": ("skills/pstack/docs/harness/claude-code.md", "Map tools and helper fields to Claude Code."),
    "codex": ("skills/factory/harness/codex.md", "Map tools and helper fields to Codex."),
    "cursor": ("skills/factory/harness/cursor.md", "Apply the headless Cursor tool rules."),
    "gemini": ("skills/factory/harness/gemini.md", "Map tools and fix rounds to Antigravity."),
    "orchestrator": ("skills/factory/orchestrator/SKILL.md", "Route the wake and resume the maintenance pass."),
    "maintenance": (
        "skills/pstack/skills/maintain-verification-skill/SKILL.md",
        "Check the feature map against source and live behavior.",
    ),
    "QA reference": ("skills/factory/factory-qa/SKILL.md", "Points to the lane renderer. No lane read required."),
}
STAGES = {
    "plan full": ("plan", {}),
    "plan light": ("plan", {"plan_mode": "light"}),
    "build": ("build", {}),
    "fix": ("fix", {}),
    "CI fix": ("ci-fix", {}),
    "review full": ("review", {}),
    "review light": ("review", {"changed_lines": 12}),
    "review fix-check": ("review-round-2-evidence", {}),
    "review update-check": ("review-update", {}),
    "review evidence-check": ("review", {"source": "qa-evidence"}),
    "merge-only": ("merge-only", {}),
    "rebase": ("rebase", {}),
}


def worker_reads(stage: str, harness: str) -> list[str]:
    case, overrides = STAGES[stage]
    action, _, attempt, head, detail = CASES[case]
    if action == "review":
        detail = {**detail, "reviewer_harness": harness}
    job = _job(action, harness, attempt, head, detail | overrides)
    root = f"/home/{harness}-bot/factory"
    brief = render_brief(job, bot=f"{harness}-bot", context=None, remote_device="pc", factory_root=root)
    if action == "review":
        assert f"Mode: `{stage.removeprefix('review ')}`" in brief
        assert "- repo skills:" not in brief
    if stage == "build":
        assert "- repo skills: `.claude/skills/verify-cleffy/SKILL.md`" in brief
    paths = pinned_paths(brief)
    if stage in ("merge-only", "rebase"):
        assert paths is None and "this Method is the whole job" in brief
        assert f"`{root}/{FILES['builder'][0]}`" in brief
        return []
    assert paths, (stage, harness, brief[:500])
    assert "Read the router in full" in brief
    assert ("Helper models," in brief) == (stage in ("plan full", "build", "review full"))
    names = {f"{root}/{path}": name for name, (path, _) in FILES.items()}
    reads = [names[path] for path in paths]
    assert reads[-1] == harness
    return reads


def inventory() -> str:
    pin = pinned_files()
    installed = sorted(
        path.split("/")[0] for path in pin.installed if path.count("/") == 1 and path.endswith("/SKILL.md")
    )
    lines = [
        HEADING, "",
        f"pstack commit `{pin.commit}`.", "",
        "The installer makes these skills available in each worker harness directory.", "",
        ", ".join(f"`{name}`" for name in installed) + ".", "",
        "| Key | File under the deployed checkout | Bytes | SHA-256 prefix | Purpose |",
        "| --- | --- | ---: | --- | --- |",
    ]
    sizes = {}
    for name, (path, reason) in FILES.items():
        data = (ROOT / path).read_bytes()
        digest = sha256(data).hexdigest()
        assert digest == pin.checkout[path], f"{path} differs from skills/skills.lock"
        sizes[name] = len(data)
        lines.append(f"| {name} | `{path}` | {len(data)} | `{digest[:12]}` | {reason} |")

    harnesses = [bot.removesuffix("-bot") for bot in BOTS]
    lines += [
        "", "### Required bytes by worker harness", "",
        "Each nonempty row ends with the adapter named by its column. The totals include that adapter.", "",
        "| Stage | Before the adapter, in order | " + " | ".join(harnesses) + " |",
        "| --- | --- |" + " ---: |" * len(harnesses),
    ]
    for stage in STAGES:
        reads = [worker_reads(stage, harness) for harness in harnesses]
        common = reads[0][:-1]
        assert all(files[:-1] == common for files in reads), (stage, reads)
        totals = [str(sum(sizes[key] for key in files)) for files in reads]
        lines.append(f"| {stage} | {', '.join(common) or 'none'} | " + " | ".join(totals) + " |")
    lines += [
        "", "### Required bytes outside the worker list", "",
        "| Stage | Required pins | Bytes |",
        "| --- | --- | ---: |",
        "| QA lane | none | 0 |",
        f"| Upkeep wake | orchestrator | {sizes['orchestrator']} |",
        f"| Upkeep including a fresh pass | orchestrator, maintenance | {sizes['orchestrator'] + sizes['maintenance']} |",
        "| Remote completion alone | none | 0 |",
    ]
    return "\n".join(lines)


def test_documented_inventory_matches_rendered_briefs_and_pin() -> None:
    actual = inventory()
    doc = DOCUMENT.read_text(encoding="utf-8")
    assert doc[doc.index(HEADING):] == actual + "\n", "Compare with python -m tests.test_skill_inventory"


@pytest.mark.parametrize("case", QA_CASES)
def test_qa_embeds_the_procedure_and_only_looks_up_the_project_driver(case: str) -> None:
    facts = QA_CASES[case]
    for runner in QA_RUNNERS:
        brief = render_qa_brief(facts, runner)
        assert pinned_paths(brief) is None
        assert f"`{FILES['QA reference'][0]}` documents this procedure" in brief
        assert "this brief carries it in full" in brief
        assert "## Health check" in brief and "## Driving" in brief and "## Hand-over" in brief
        if facts.verify:
            assert f"git ls-files '*/{facts.verify}/SKILL.md'" in brief
            assert "read its doctor steps" in brief
        else:
            assert "no verify skill" in brief and "fallback-playwright" in brief


def test_upkeep_follows_the_wake_then_the_maintenance_brief() -> None:
    router = ROOT / FILES["orchestrator"][0]
    assert f"Run the skill at {router}" in orchestrator_runner.PROMPT
    wake = next(line for line in router.read_text(encoding="utf-8").splitlines() if line.startswith("| `verify-upkeep`"))
    assert "orch qa upkeep-show" in wake
    brief = maintenance_brief("pass1", "owner/repo", "main", HEAD, "qa/verify-app")
    assert "orch qa upkeep-show pass1" in brief
    skill = (ROOT / FILES["maintenance"][0]).parent.name
    assert f"Run `{skill}` in `qa/verify-app`" in brief
    assert "orch qa upkeep-complete pass1" in brief


@pytest.mark.parametrize("bot", BOTS)
def test_remote_completion_adds_marker_instructions_without_extra_reads(bot: str) -> None:
    harness = bot.removesuffix("-bot")
    job = _job("build", harness, 1, None, CASES["build"][-1])
    box = render_brief(job, bot=bot, context=None, factory_root=BOX_FACTORY_ROOT)
    remote = render_brief(job, bot=bot, context=None, factory_root=BOX_FACTORY_ROOT, remote_device="pc")
    assert pinned_paths(box) and pinned_paths(box) == pinned_paths(remote)
    assert "do not run `orch job done`" in remote
    for marker, result in (("ORCH-HANDOFF: <comment-id>", "42"), ("ORCH-HANDOFF: failed", "failed")):
        assert marker in remote.splitlines() and marker not in box
        assert handoff_marker(marker.replace("<comment-id>", "42")) == result


def test_required_files_and_existence_checks_do_not_count_as_observed_reads() -> None:
    reads = SkillReads.pinned(f"{BOX_FACTORY_ROOT}/skills", load_pin(ROOT))
    router = f"{BOX_FACTORY_ROOT}/{FILES['builder'][0]}"
    reads.command("check", f"test -f {router}")
    reads.finished("check", error=False, output="")
    assert reads.row() == "[]"
    reads.file_read("read", router)
    reads.finished("read", error=False, output="...")
    assert reads.row() == '["factory/factory-builder/SKILL.md"]'


if __name__ == "__main__":
    print(inventory())
