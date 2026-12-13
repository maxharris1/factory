from pathlib import Path

import pytest

from lib.policy_tree import load_policy_context

ROOT = Path(__file__).resolve().parents[1]
POLICIES = {
    "lib/dispatch/holds.py": "lib/dispatch/POLICY.md",
    "lib/dashboard_pages/mc_shell.py": "lib/dashboard_pages/POLICY.md",
    "deploy/self-heal.sh": "deploy/POLICY.md",
}


def test_factory_risk_section():
    factory = (ROOT / "factory.md").read_text(encoding="utf-8")
    heading = "## Risk & Invariants\n"
    section = factory.partition(heading)[2].partition("\n## ")[0]
    assert section.strip()
    assert len((heading + section).encode("utf-8")) < 1800
    assert load_policy_context(ROOT).text == section.strip()


@pytest.mark.parametrize("path, policy", POLICIES.items())
def test_subsystem_policy_context(path, policy):
    ctx = load_policy_context(ROOT, [path])
    assert ctx.sources == ("factory.md", policy)
    assert ctx.truncated is False
    assert 0 < len(ctx.text.encode("utf-8")) < 8192

    nested = (ROOT / policy).read_text(encoding="utf-8")
    assert 0 < len(nested.encode("utf-8")) < 1500
    assert not nested.lstrip().startswith("---")
    risk = load_policy_context(ROOT).text
    assert ctx.text == f"{risk}\n\n{nested.strip()}"


def test_all_factory_policies_fit_together():
    ctx = load_policy_context(ROOT, POLICIES.keys())
    assert set(ctx.sources) == {"factory.md", *POLICIES.values()}
    assert ctx.truncated is False
    assert len(ctx.text.encode("utf-8")) < 8192
