"""Tests for E2-4: central pstack benchmark-driven role router (`config/routing.yml`)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest

from lib import cli, exposure, job_detail, role_router, self_deploy
from lib.brief import render_brief
from lib.checkout_sha import checkout_sha
from lib.heal import Webhook
from lib.brief.skills import pinned_paths
from lib.factory_md import FactoryConfig, parse_factory_md, trust_front_matter_changed
from lib.orchestrate import RouteError, RouteRequest, choose_route
from lib.pstack_pin import ROOT
from lib.role_router import (
    BUDGETS,
    KNOWN_HARNESSES,
    REFERENCE_MEAN_WEIGHT,
    ROUTING_PATH,
    BuildShare,
    Candidate,
    Draw,
    GuardFacts,
    HarnessShares,
    HeadroomReading,
    ReviewShare,
    RoutingConfig,
    RoutingConfigError,
    RoutingDeferred,
    RoutingError,
    Sample,
    ShareTable,
    SkipReason,
    TicketFacts,
    apply_argv_flags,
    build_chances,
    central_pool,
    central_routing,
    defaults_table,
    draw,
    family_for,
    load_routing_yml,
    parse_routing_yml,
    parse_sample,
    resolve_pair,
    resolve_slot,
    review_chances,
    role_matrix,
    routed_slot,
    routing_argv_for_detail,
    routing_paired,
    sample_json,
    slot_pool,
    slot_source,
)
from lib.routing_settings import SavedMix
from tests.test_brief import FACTORY_ROOT, job
from tests.test_brief_variants import JOURNEYS_BRIEF
from tests.test_dispatcher import factory


def _factory_md(extra: str = "") -> str:
    return (
        "---\n"
        "base_branch: main\n"
        "tickets: github\n"
        "builder:\n"
        "  harness: claude\n"
        "reviewer:\n"
        "  harness: codex\n"
        "review:\n"
        "  rounds:\n"
        "    low: 1\n"
        "    high: 3\n"
        "  verify: none\n"
        "ship: merge\n"
        "skills: []\n"
        f"{extra}"
        "---\n"
    )


def test_shipped_config_routing_yml_loads_cleanly() -> None:
    cfg, findings = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None
    assert findings == []
    assert cfg.budget == "medium"
    for slot in (
        "orchestrate",
        "plan",
        "build",
        "build:feature",
        "build:bug",
        "build:refactor",
        "build:perf",
        "review",
        "qa",
        "helper:deep",
        "helper:standard",
        "helper:fast",
    ):
        assert slot in cfg.roles
    assert cfg.shares == {
        "gemini": HarnessShares(build=0.25, review=0, min_headroom=0.15, max_builds_in_flight=0)
    }
    assert [c.harness for c in cfg.roles["review"]] == ["codex", "claude", "gemini", "cursor"]
    for slot in ("build", "review"):
        cursor = next(c for c in cfg.roles[slot] if c.harness == "cursor")
        assert (cursor.model, cursor.effort) == ("grok-4.7-xhigh", "high")
        assert family_for(cursor.harness, cursor.model) == ("xai", "xai")


@pytest.mark.parametrize(
    "text",
    ["roles: [unclosed\n", "roles:\n  plan:bogus:\n    - harness: claude\n"],
    ids=["yaml-syntax", "unknown-role"],
)
def test_an_unloadable_routing_yml_raises_a_config_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "routing.yml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(RoutingConfigError) as raised:
        central_routing(path)

    assert isinstance(raised.value, RoutingError)


@pytest.mark.parametrize(("slot", "effort"), [("plan", "high"), ("plan:light", "medium")])
def test_shipped_planning_slots_resolve_on_each_harness(slot: str, effort: str) -> None:
    routing, findings = load_routing_yml(ROOT / ROUTING_PATH)
    assert routing is not None and not findings
    candidates = [("claude", "claude-opus-5-6"), ("codex", "gpt-6.2-astra"), ("gemini", "gemini-4-neon")]
    pool, _ = slot_pool(slot, routing=routing)
    assert [(cand.harness, cand.model) for cand in pool] == candidates
    for harness, model in candidates:
        picked = resolve_slot(slot, routing=routing, unavailable_harnesses=set(KNOWN_HARNESSES) - {harness})
        assert (picked.harness, picked.model, picked.effort) == (harness, model, effort)


def test_light_plan_dashboard_matches_builders_to_its_own_candidates(tmp_path: Path) -> None:
    config = tmp_path / "routing.yml"
    config.write_text(
        "roles:\n"
        "  build: [{harness: codex}]\n"
        "  plan: [{harness: claude}, {harness: codex}]\n"
        "  plan:light: [{harness: codex}, {harness: claude}]\n",
        encoding="utf-8",
    )
    rows = {row["role"]: row for row in role_matrix(config)["roles"]}
    light = rows["plan:light"]
    assert light["launch"] == "dispatcher"
    assert "build" in light["candidates"][0]["plans_for"]
    assert "build" not in light["candidates"][1]["plans_for"]


def _planning_brief(risk: str, files: tuple[str, ...], **detail: object) -> str:
    ticket = "Touches: " + ", ".join(files) + "\n\n" + JOURNEYS_BRIEF
    return render_brief(
        job("plan", "codex", risk=risk, brief_text=ticket, **detail),
        bot="codex-bot", context=None, factory_root=FACTORY_ROOT,
    )


def test_two_file_light_plan_maps_criteria_and_checks_an_edge_case_in_one_pass() -> None:
    text = _planning_brief("low", ("lib/view.py", "tests/test_view.py"), plan_mode="light")
    method = text.split("## Method\n", 1)[1].split("\n## ", 1)[0]
    assert "one pass" in method
    assert "Map each acceptance criterion to the affected file, edit and proof" in method
    assert "check one concrete edge case" in method
    assert "QA runs the brief's `### QA journeys`" in method
    assert pinned_paths(text) == (
        f"{FACTORY_ROOT}/skills/factory/factory-builder/SKILL.md",
        f"{FACTORY_ROOT}/skills/factory/harness/codex.md",
    )
    for instruction in ("architect", "Helper models", "start helper agents"):
        assert instruction not in text
    assert "Estimate: <n>" in method and "## Proposed split" in method
    assert "<!-- orch:v1 kind=plan from=codex-bot role=builder ac=<met|unmet> round=1/2 unsat=<id> -->" in text


def test_second_light_plan_keeps_the_unmapped_criterion_and_estimate() -> None:
    text = _planning_brief(
        "low", ("lib/view.py", "tests/test_view.py"), plan_mode="light",
        plan_round=2, unmapped="ac-2", plan_text="The first plan covers ac-1.",
    )
    assert "one pass" in text
    assert "The first plan left `ac-2` unmapped" in text and "## First plan" in text
    assert "Estimate: <n>" in text and "round=2/2 unsat=<id> -->" in text


@pytest.mark.parametrize(
    ("requirement", "shown"),
    [
        ("progress/mobile", "`progress/mobile`"),
        ("Fortschritt (mobil)", "`Fortschritt (mobil)`"),
        ("a`b", "`` a`b ``"),
        ("progress  mobile", "`progress  mobile`"),
    ],
)
def test_second_plan_names_any_requirement_id_the_coverage_parser_accepts(requirement: str, shown: str) -> None:
    text = _planning_brief(
        "low", ("lib/view.py",), plan_mode="light",
        plan_round=2, unmapped=f"requirement {requirement}", plan_text="The first plan.",
    )
    assert f"does not carry requirement {shown} as the ticket maps it." in text


@pytest.mark.parametrize(
    ("requirement", "prefix"),
    [
        ("a\nb", "`a\\nb`"),
        ("a\u202eb", "`a\\u202eb`"),
        ("x" * 129, "`" + "x" * 64 + "`"),
        ("\ud800", "`\\ud800`"),
    ],
)
def test_second_plan_names_a_requirement_id_it_cannot_quote_by_prefix_length_and_digest(
    requirement: str, prefix: str
) -> None:
    text = _planning_brief(
        "low", ("lib/view.py",), plan_mode="light",
        plan_round=2, unmapped=f"requirement {requirement}", plan_text="The first plan.",
    )
    digest = hashlib.sha256(requirement.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    assert (
        f"does not carry the requirement whose ID begins {prefix} "
        f"({len(requirement)} characters, SHA-256 `{digest}`) as the ticket maps it."
    ) in text
    assert requirement not in text


@pytest.mark.parametrize(("risk", "files"), [
    ("low", ("a.py", "b.py", "c.py", "d.py")),
    ("high", ("a.py", "b.py")),
])
@pytest.mark.parametrize("mode", [{}, {"plan_mode": "full"}], ids=["implicit-full", "explicit-full"])
def test_complex_tickets_keep_the_full_plan_even_at_medium_effort(
    risk: str, files: tuple[str, ...], mode: dict,
) -> None:
    text = _planning_brief(risk, files, routing={"planner": "codex", "plan_effort": "medium"}, **mode)
    assert "Map every acceptance criterion to the work that meets it" in text
    paths = pinned_paths(text)
    assert paths is not None
    assert f"{FACTORY_ROOT}/skills/factory/headless-plan/SKILL.md" in paths
    assert f"{FACTORY_ROOT}/skills/factory/headless-engineering/SKILL.md" in paths
    assert "how explorer:" in text and "You may start helper agents" in text


def test_role_slot_selection_across_ticket_types() -> None:
    cfg, findings = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None and not findings

    feat = resolve_slot("build:feature", routing=cfg)
    perf = resolve_slot("build:perf", routing=cfg)
    orch = resolve_slot("orchestrate", routing=cfg)
    qa = resolve_slot("qa", routing=cfg)

    assert (feat.harness, feat.family, feat.effort) == ("claude", "anthropic", "medium")
    assert (perf.harness, perf.family, perf.effort) == ("codex", "openai", "high")
    assert (orch.harness, orch.family) == ("claude", "anthropic")
    assert (qa.harness, qa.effort) == ("claude", "medium")


@pytest.mark.parametrize(
    ("built_by", "excluded_family", "expected_harness", "expected_family"),
    [
        (("claude", "claude-opus-4-6"), "anthropic", "codex", "openai"),
        (("codex", "gpt-5.4"), "openai", "claude", "anthropic"),
        (("gemini", "gemini-2.5-pro"), "google", "codex", "openai"),
        (("cursor", "claude-sonnet-4-6"), "anthropic", "codex", "openai"),
        (("cursor", "gpt-5.4"), "openai", "claude", "anthropic"),
        (("cursor", "gemini-2.5-pro"), "google", "codex", "openai"),
    ],
)
def test_mechanical_cross_family_review_across_all_four_harnesses(
    built_by: tuple[str, str],
    excluded_family: str,
    expected_harness: str,
    expected_family: str,
) -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None
    rev = resolve_slot("review", routing=cfg, built_by=built_by)
    assert rev.family != excluded_family
    assert (rev.harness, rev.family) == (expected_harness, expected_family)
    if expected_harness == "codex":
        assert rev.model == "gpt-6.2-sol"


def test_cross_family_review_falls_through_to_google_and_fails_closed_when_exhausted() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None
    rev = resolve_slot(
        "review",
        routing=cfg,
        built_by=("claude", "claude-opus-4-6"),
        refused_harnesses=("codex", "cursor"),
    )
    assert (rev.harness, rev.family) == ("gemini", "google")

    with pytest.raises(RoutingError, match="no eligible candidate for role 'review'"):
        resolve_slot(
            "review",
            routing=cfg,
            built_by=("claude", "claude-opus-4-6"),
            refused_harnesses=("codex", "cursor", "gemini"),
        )


def test_budget_ladder_overrides_and_effort_clamping() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None

    unlim_rev = resolve_slot("review", routing=cfg, budget="unlimited", built_by=("claude", "claude-opus-4-6"))
    assert (unlim_rev.harness, unlim_rev.model, unlim_rev.effort) == ("codex", "gpt-6.2-sol", "xhigh")

    small_build = resolve_slot("build", routing=cfg, budget="small")
    assert small_build.model == "claude-sonnet-5-6"
    assert small_build.effort == "medium"

    small_review = resolve_slot("review", routing=cfg, budget="small", built_by=("codex", "gpt-6-luna"))
    assert (small_review.harness, small_review.model, small_review.effort) == ("claude", "claude-sonnet-5-6", "medium")

    helper = resolve_slot("helper:standard", routing=cfg)
    assert (helper.harness, helper.model, helper.effort) == ("claude", "claude-sonnet-5-6", "medium")

    # Clamping applies when a slot has no explicit budget_override at that tier.
    small_plan = resolve_slot("plan", routing=cfg, budget="small")
    assert small_plan.effort == "medium"

    # Explicit unlimited orchestrate uses max effort.
    unlim_orch = resolve_slot("orchestrate", routing=cfg, budget="unlimited")
    assert unlim_orch.effort == "max"


def test_refused_and_unavailable_harnesses_skip_in_pool_order() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None
    # Claude refused -> build:feature picks codex; review automatically picks gemini (cross-family from openai!).
    builder, reviewer = resolve_pair(
        routing=cfg,
        ticket_type="feature",
        refused_harnesses=("claude",),
    )
    assert (builder.harness, builder.family) == ("codex", "openai")
    assert (reviewer.harness, reviewer.family) == ("gemini", "google")

    # Cursor also filtered when unavailable.
    builder2, reviewer2 = resolve_pair(
        routing=cfg,
        ticket_type="feature",
        refused_harnesses=("cursor",),
        unavailable_harnesses=("claude",),
    )
    assert builder2.harness == "codex"
    assert reviewer2.harness == "gemini"


@pytest.mark.parametrize("role", ["build:feature", "build:bug", "build:refactor", "build:perf"])
@pytest.mark.parametrize("repo_budget", ["medium", "small"])
def test_saved_build_includes_a_new_harness_at_its_exact_effort(role, repo_budget):
    candidate = Candidate("cursor", "gpt-custom", "xhigh")
    config = SavedMix({}, {"build": (candidate,)}, None).apply_pools(_SHIPPED)
    repo, findings = parse_factory_md(_factory_md(f"routing:\n  budget: {repo_budget}\n"))
    assert repo is not None and not findings
    assert slot_pool(role, routing=config, factory=repo)[0] == (candidate,)
    assert _route(resolve_slot(role, routing=config, factory=repo)) == ("cursor", "gpt-custom", "xhigh")


def test_saved_plan_order_survives_refusals_and_only_saved_effort_bypasses_the_ceiling():
    candidates = (
        Candidate("gemini", "gemini-custom", "max"),
        Candidate("codex", "gpt-custom", "xhigh"),
        Candidate("claude", "claude-custom", "high"),
    )
    config = SavedMix({}, {"plan": candidates}, None).apply_pools(_SHIPPED)
    assert slot_pool("plan", routing=config, budget="small")[0] == candidates
    for rank, expected in enumerate(candidates):
        slot = resolve_slot("plan", routing=config, budget="small",
                            refused_harnesses=[c.harness for c in candidates[:rank]])
        assert _route(slot) == (expected.harness, expected.model, expected.effort)
    file_slot = resolve_slot("helper:deep", routing=config, budget="small", refused_harnesses=["claude"])
    assert (file_slot.harness, file_slot.effort) == ("codex", "medium")


def test_factory_md_override_precedence_and_legacy_fallback() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None

    # 1. Per-repo override takes precedence over config/routing.yml.
    f_override, findings = parse_factory_md(
        _factory_md(
            "routing:\n"
            "  budget: small\n"
            "  slots:\n"
            "    build:feature:\n"
            "      - harness: codex\n"
            "        model: gpt-5.4\n"
            "        effort: medium\n"
            "    review: inherit\n"
        )
    )
    assert f_override is not None and findings == []
    b, r = resolve_pair(routing=cfg, factory=f_override, ticket_type="feature")
    assert (b.harness, b.model, b.source) == ("codex", "gpt-5.4", "factory-override")
    # review: inherit defers to routing.yml (small budget override), picking cross-family anthropic.
    assert (r.harness, r.family, r.source) == ("claude", "anthropic", "routing.yml")

    # 2. When config/routing.yml is absent or specifies inherit, falls back to legacy builder/reviewer.
    f_legacy = replace(factory(ship="merge"), builder_harness="claude", builder_model="claude-opus-4-6", reviewer_harness="codex", reviewer_model="gpt-5.4")
    b_leg, r_leg = resolve_pair(routing=None, factory=f_legacy)
    assert (b_leg.harness, b_leg.model, b_leg.source) == ("claude", "claude-opus-4-6", "factory-fallback")
    assert (r_leg.harness, r_leg.model, r_leg.source) == ("codex", "gpt-5.4", "factory-fallback")

    # 3. Trust guard trips when a PR alters factory.md routing section.
    assert trust_front_matter_changed(_factory_md(), _factory_md("routing:\n  budget: small\n")) is True


def test_orchestrate_choose_route_integrates_role_router() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    assert cfg is not None
    req = RouteRequest(
        config=factory(ship="merge"),
        risk="high",
        urgent=False,
        summary="optimize hot path",
        likely_files=("lib/foo.py",),
    )
    decision = choose_route(req, routing=cfg, ticket_type="perf", refused_harnesses=())
    assert (decision.builder_harness, decision.builder_family) == (
        "codex",
        "openai",
    )
    assert (decision.reviewer_harness, decision.reviewer_family) == (
        "claude",
        "anthropic",
    )
    assert decision.builder_family != decision.reviewer_family

    # Fails closed via RouteError when no cross-family reviewer is available.
    with pytest.raises(RouteError):
        choose_route(
            req,
            routing=cfg,
            ticket_type="perf",
            refused_harnesses=("claude", "gemini", "cursor"),
        )


def test_argv_flag_injection_and_safety_checks() -> None:
    claude_cmd = apply_argv_flags(
        ["claude", "-p", "--dangerously-skip-permissions"],
        harness="claude",
        model="claude-opus-4-6",
        effort="high",
    )
    assert claude_cmd == [
        "claude",
        "-p",
        "--dangerously-skip-permissions",
        "--model",
        "claude-opus-4-6",
        "--effort",
        "high",
    ]

    # Codex trailing '-' stdin sentinel stays at the end!
    codex_cmd = apply_argv_flags(
        ["codex", "exec", "--full-auto", "-"],
        harness="codex",
        model="gpt-5.4",
        effort="xhigh",
    )
    assert codex_cmd == [
        "codex",
        "exec",
        "--full-auto",
        "--model",
        "gpt-5.4",
        "-c",
        "model_reasoning_effort=xhigh",
        "-",
    ]

    replaced = apply_argv_flags(
        ["claude", "-p", "--model", "claude-sonnet-4-6"],
        harness="claude",
        model="claude-opus-4-6",
        effort=None,
    )
    assert replaced == ["claude", "-p", "--model", "claude-opus-4-6"]

    # Rejects untrusted / shell-injection model tokens.
    with pytest.raises(RoutingError, match="invalid model token"):
        apply_argv_flags(["claude", "-p"], harness="claude", model="bad; rm -rf /", effort=None)

    # routing_argv_for_detail injects for recognized harness CLIs and ignores test wrappers.
    detail = json.dumps(
        {
            "action": "review",
            "routing": {
                "builder": "claude",
                "reviewer": "codex",
                "reviewer_model": "gpt-5.4",
                "reviewer_effort": "high",
            },
        }
    )
    assert routing_argv_for_detail(["codex", "exec", "-"], harness="codex", detail=detail) == [
        "codex",
        "exec",
        "--model",
        "gpt-5.4",
        "-c",
        "model_reasoning_effort=high",
        "-",
    ]
    assert routing_argv_for_detail(["python3", "-c", "pass"], harness="codex", detail=detail) == [
        "python3",
        "-c",
        "pass",
    ]


def test_parse_routing_yml_rejects_bad_configs_and_check_config_validates(tmp_path: Path) -> None:
    bad_cfg, findings = parse_routing_yml(
        "budget: huge\n"
        "roles:\n"
        "  review:\n"
        "    - harness: claude\n"
        "      model: gpt-5.4\n"
        "      effort: turbo\n"
    )
    assert bad_cfg is None
    msgs = [f.message for f in findings]
    assert any("budget must be one of" in m for m in msgs)
    assert any("effort must be one of" in m for m in msgs)

    bad_fam, fam_findings = parse_routing_yml(
        "budget: medium\n"
        "roles:\n"
        "  review:\n"
        "    - harness: claude\n"
        "      model: gpt-5.4\n"
        "      effort: high\n"
    )
    assert bad_fam is None
    assert any("contradicts harness 'claude'" in f.message for f in fam_findings)

    bad_file = tmp_path / "bad-routing.yml"
    bad_file.write_text("budget: bogus\nroles: {}\n", encoding="utf-8")
    assert cli.main(["check-config", "--allow-placeholders", "--routing", str(ROOT / ROUTING_PATH)]) == 0
    assert cli.main(["check-config", "--allow-placeholders", "--routing", str(bad_file)]) == 1


@pytest.mark.parametrize(
    "model",
    ["grok", "grok-4", "grok-4.7-xhigh", "grok-4.7-xhigh-fast", "GROK-4", "grok_4", "grok:latest"],
)
def test_family_for_recognizes_grok_as_xai(model: str) -> None:
    assert family_for("cursor", model) == ("xai", "xai")


@pytest.mark.parametrize("model", ["groks", "grokking", "my-grok"])
def test_family_for_rejects_non_boundary_grok_names(model: str) -> None:
    assert family_for("cursor", model) == (None, None)


def test_parse_routing_yml_grok_family_validation() -> None:
    ok_cfg, ok_findings = parse_routing_yml(
        "budget: medium\n"
        "roles:\n"
        "  build:\n"
        "    - harness: cursor\n"
        "      model: grok-4.7-xhigh\n"
        "      effort: high\n"
        "  review:\n"
        "    - harness: cursor\n"
        "      model: grok-4.7-xhigh\n"
        "      effort: high\n"
    )
    assert ok_cfg is not None and ok_findings == []

    bad_unknown, unknown_findings = parse_routing_yml(
        "budget: medium\n"
        "roles:\n"
        "  build:\n"
        "    - harness: cursor\n"
        "      model: llama-4\n"
        "      effort: high\n"
    )
    assert bad_unknown is None
    assert any(
        "cursor candidate requires a model naming a known family (claude*/gpt*/o<n>/gemini*/grok*)"
        in f.message
        for f in unknown_findings
    )

    for harness in ("claude", "codex", "gemini"):
        bad_contra, contra_findings = parse_routing_yml(
            "budget: medium\n"
            "roles:\n"
            "  build:\n"
            f"    - harness: {harness}\n"
            "      model: grok-4.7-xhigh\n"
            "      effort: high\n"
        )
        assert bad_contra is None
        assert any(f"contradicts harness {harness!r}" in f.message for f in contra_findings)


def _grok_routing() -> RoutingConfig:
    cfg, findings = parse_routing_yml(
        "budget: medium\n"
        "roles:\n"
        "  build:\n"
        "    - harness: claude\n"
        "      model: claude-opus-5-5\n"
        "      effort: medium\n"
        "    - harness: codex\n"
        "      model: gpt-6.2-astra\n"
        "      effort: high\n"
        "    - harness: gemini\n"
        "      model: gemini-4-neon\n"
        "      effort: high\n"
        "    - harness: cursor\n"
        "      model: grok-4.7-xhigh\n"
        "      effort: high\n"
        "  review:\n"
        "    - harness: codex\n"
        "      model: gpt-6.2-sol\n"
        "      effort: high\n"
        "    - harness: claude\n"
        "      model: claude-opus-5-5\n"
        "      effort: medium\n"
        "    - harness: gemini\n"
        "      model: gemini-4-neon\n"
        "      effort: high\n"
        "    - harness: cursor\n"
        "      model: grok-4.7-xhigh\n"
        "      effort: high\n"
    )
    assert cfg is not None and findings == []
    return cfg


@pytest.mark.parametrize(
    ("other", "other_model", "other_family"),
    [
        ("codex", "gpt-6.2-astra", "openai"),
        ("claude", "claude-opus-5-5", "anthropic"),
        ("gemini", "gemini-4-neon", "google"),
    ],
)
def test_cursor_grok_pairs_cross_family_in_both_directions(
    other: str, other_model: str, other_family: str
) -> None:
    cfg = _grok_routing()
    others_except = tuple(h for h in ("claude", "codex", "gemini") if h != other)

    rev_other = resolve_slot(
        "review",
        routing=cfg,
        built_by=("cursor", "grok-4.7-xhigh"),
        refused_harnesses=others_except,
    )
    assert (rev_other.harness, rev_other.family) == (other, other_family)

    rev_cursor = resolve_slot(
        "review",
        routing=cfg,
        built_by=(other, other_model),
        refused_harnesses=("claude", "codex", "gemini"),
    )
    assert (rev_cursor.harness, rev_cursor.model, rev_cursor.family) == ("cursor", "grok-4.7-xhigh", "xai")

    cursor_first = replace(
        cfg,
        roles={
            **cfg.roles,
            "build": (Candidate("cursor", "grok-4.7-xhigh", "high"), *cfg.roles["build"][:-1]),
        },
    )
    b1, r1 = resolve_pair(routing=cursor_first, refused_harnesses=others_except)
    assert (b1.harness, b1.model, b1.family) == ("cursor", "grok-4.7-xhigh", "xai")
    assert (r1.harness, r1.family) == (other, other_family)

    b2, r2 = resolve_pair(routing=cfg, refused_harnesses=others_except)
    assert (b2.harness, b2.family) == (other, other_family)
    assert (r2.harness, r2.model, r2.family) == ("cursor", "grok-4.7-xhigh", "xai")


def test_cursor_grok_review_refuses_same_family_and_marks_draw() -> None:
    cfg = _grok_routing()
    with pytest.raises(RoutingError, match="no eligible candidate for role 'review'"):
        resolve_slot(
            "review",
            routing=cfg,
            built_by=("cursor", "grok-4.7-xhigh"),
            refused_harnesses=("claude", "codex", "gemini"),
        )

    drawn = _as("cursor", "review", True, model="grok-4.7-xhigh")
    slot = resolve_slot("review", routing=cfg, built_by=("cursor", "grok-4.7-xhigh"), drawn=drawn)
    assert slot.harness == "codex"
    assert slot.draw == replace(drawn, picked=False, skipped_reason="same-family")


_ROLES_BLOCK = "roles:\n  build:\n    - harness: claude\n"


def test_shares_values_reach_the_routing_config() -> None:
    cfg, findings = parse_routing_yml(
        _ROLES_BLOCK
        + "shares:\n  gemini:\n    build: 0.25\n    review: 1\n"
        "    min_headroom: 0.3\n    max_builds_in_flight: 4\n"
    )
    assert findings == []
    assert cfg is not None
    assert cfg.share("gemini", "build") == 0.25
    assert cfg.share("gemini", "review") == 1
    assert cfg.shares["gemini"].min_headroom == 0.3
    assert cfg.shares["gemini"].max_builds_in_flight == 4


def test_a_gemini_block_with_only_build_takes_the_defaults() -> None:
    cfg, findings = parse_routing_yml(_ROLES_BLOCK + "shares:\n  gemini:\n    build: 0.5\n")
    assert findings == []
    assert cfg is not None
    assert cfg.share("gemini", "build") == 0.5
    assert cfg.share("gemini", "review") == 0.0
    assert cfg.shares["gemini"].min_headroom == 0.15
    assert cfg.shares["gemini"].max_builds_in_flight == 2


@pytest.mark.parametrize(
    ("shares", "message"),
    [
        ("shares:\n  gemini:\n    build: -0.1\n", "shares.gemini.build must be a number from 0 to 1"),
        ("shares:\n  gemini:\n    review: 1.5\n", "shares.gemini.review must be a number from 0 to 1"),
        ("shares:\n  gemini:\n    min_headroom: 2\n", "shares.gemini.min_headroom must be a number from 0 to 1"),
        ("shares:\n  gemini:\n    build: .nan\n", "shares.gemini.build must be a number from 0 to 1"),
        ("shares:\n  gemini:\n    build: true\n", "shares.gemini.build must be a number from 0 to 1"),
        ("shares:\n  gemini:\n    build: lots\n", "shares.gemini.build must be a number from 0 to 1"),
        ("shares:\n  gemini:\n    foo: 0.1\n", "unknown field shares.gemini.'foo'"),
        ("shares:\n  codex:\n    build: 0.1\n", "shares.'codex' must be one of gemini"),
        ("shares: 0.5\n", "shares must be a mapping"),
        ("shares:\n  gemini: 0.5\n", "shares.gemini must be a mapping"),
        (
            "shares:\n  gemini:\n    max_builds_in_flight: 2.0\n",
            "shares.gemini.max_builds_in_flight must be a whole number of at least 0",
        ),
        (
            "shares:\n  gemini:\n    max_builds_in_flight: -1\n",
            "shares.gemini.max_builds_in_flight must be a whole number of at least 0",
        ),
        (
            "shares:\n  gemini:\n    max_builds_in_flight: true\n",
            "shares.gemini.max_builds_in_flight must be a whole number of at least 0",
        ),
    ],
)
def test_an_invalid_shares_block_is_refused(shares: str, message: str) -> None:
    cfg, findings = parse_routing_yml(_ROLES_BLOCK + shares)
    assert cfg is None
    assert [f.message for f in findings if f.severity == "error"] == [message]


@pytest.mark.parametrize(
    "shares",
    ["", "shares:\n", "shares:\n  gemini:\n    build: 0\n    review: 0\n"],
)
def test_a_zero_or_absent_share_means_no_draw(shares: str) -> None:
    cfg, findings = parse_routing_yml(_ROLES_BLOCK + shares)
    assert findings == []
    assert cfg is not None
    assert cfg.share("gemini", "build") == 0.0
    assert cfg.share("gemini", "review") == 0.0


def _build_detail(harness: str, model: str, effort: str | None = None) -> str:
    routing = {"builder": harness, "builder_model": model}
    if effort is not None:
        routing["builder_effort"] = effort
    return json.dumps({"action": "build", "routing": routing})


def _plan_detail(
    harness: str, model: str, effort: str, plan_model: str | None, plan_effort: str | None
) -> str:
    routing = json.loads(_build_detail(harness, model, effort))["routing"]
    routing["planner"] = harness
    if plan_model is not None:
        routing["plan_model"] = plan_model
    if plan_effort is not None:
        routing["plan_effort"] = plan_effort
    return json.dumps({"action": "plan", "routing": routing})


@pytest.mark.parametrize(
    ("harness", "command", "model", "expected"),
    [
        (
            "cursor",
            ["cursor-agent", "-p", "-"],
            "gpt-5.4",
            ["cursor-agent", "-p", "--model", "gpt-5.4", "-"],
        ),
        (
            "cursor",
            ["/usr/local/bin/agent", "-p", "-"],
            "gpt-5.4",
            ["/usr/local/bin/agent", "-p", "--model", "gpt-5.4", "-"],
        ),
    ],
)
def test_routed_model_reaches_cursor_argv_without_an_effort_flag(
    harness: str, command: list[str], model: str, expected: list[str]
) -> None:
    detail = _build_detail(harness, model, effort="high")
    assert routing_argv_for_detail(command, harness=harness, detail=detail) == expected


def _shipped_waiter_command(tmp_path: Path, name: str, bot: str) -> list[str]:
    from lib import waiter

    folder = tmp_path / "config"
    folder.mkdir(mode=0o700)
    path = folder / f"waiter-{bot}.yml"
    path.write_text((ROOT / "config" / name).read_text(encoding="utf-8"), encoding="utf-8")
    path.chmod(0o600)
    return list(waiter.load_harness_command(path, bot).command)


@pytest.mark.parametrize(
    ("harness", "binary"),
    [
        ("claude", "claude"),
        ("claude", "claude-harness"),
        ("codex", "codex"),
        ("codex", "codex-review-harness"),
        ("cursor", "cursor-agent"),
        ("cursor", "agent"),
        ("gemini", "agy"),
    ],
)
def test_routing_recognizes_every_binary_its_harness_driver_runs(harness: str, binary: str) -> None:
    from lib.harnesses import get

    driver = get(harness)
    assert driver.matches_binary(binary) or binary in driver.wrapper_binaries
    detail = _build_detail(harness, "model-x")
    for path in (binary, f"/opt/bin/{binary}"):
        routed = routing_argv_for_detail([path, "--flag"], harness=harness, detail=detail)
        assert routed[0] == path and "model-x" in routed, routed


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor", "gemini"])
def test_routing_leaves_a_binary_its_harness_driver_does_not_run_alone(harness: str) -> None:
    from lib.harnesses import all_drivers, get

    detail = _build_detail(harness, "model-x", effort="high")
    others = {"claude", "codex", "cursor-agent", "agent", "agy", "gemini", "claude-harness", "codex-review-harness"}
    for binary in sorted(others):
        if get(harness).matches_binary(binary) or binary in get(harness).wrapper_binaries:
            continue
        assert routing_argv_for_detail([binary, "-p"], harness=harness, detail=detail) == [binary, "-p"]
    assert {driver.name for driver in all_drivers()} == {"claude", "codex", "cursor", "gemini"}


@pytest.mark.parametrize(
    ("harness", "binaries", "pins"),
    [
        ("claude", ["claude", "claude-harness"], ["--model"]),
        ("codex", ["codex", "codex-review-harness"], ["--model", "-m"]),
        ("gemini", ["agy"], ["--model"]),
        ("cursor", ["cursor-agent", "agent"], ["--model"]),
    ],
)
def test_every_binary_and_wrapper_a_harness_runs_gets_the_routed_model(
    harness: str, binaries: list[str], pins: list[str]
) -> None:
    from lib.harnesses import get

    driver = get(harness)
    assert set(binaries) == {b for b in binaries if driver.matches_binary(b)} | driver.wrapper_binaries
    detail = _build_detail(harness, "model-new")
    for binary in binaries:
        assert routing_argv_for_detail([binary, "-p"], harness=harness, detail=detail) == [
            binary, "-p", "--model", "model-new",
        ], binary
        for pin in pins:
            assert routing_argv_for_detail([binary, pin, "old", "-p"], harness=harness, detail=detail) == [
                binary, "-p", "--model", "model-new",
            ], (binary, pin)


@pytest.mark.parametrize("binary", ["claude-harness", "/home/box/.local/bin/claude-harness"])
def test_a_plan_job_through_claude_harness_gets_the_routed_plan_pick(binary: str) -> None:
    detail = _plan_detail("claude", "claude-opus-5-5", "medium", "claude-fable-5-2", "high")
    command = [binary, "-p", "--model", "claude-opus-5-5", "--effort", "medium"]
    assert routing_argv_for_detail(command, harness="claude", detail=detail) == [
        binary, "-p", "--model", "claude-fable-5-2", "--effort", "high",
    ]


@pytest.mark.parametrize("pinned", [["-m", "gpt-5.5"], ["--model", "gpt-5.5"]])
def test_a_review_job_through_codex_review_harness_gets_the_routed_reviewer_pick(pinned: list[str]) -> None:
    detail = json.dumps({
        "action": "review",
        "routing": {"builder": "claude", "reviewer": "codex", "reviewer_model": "gpt-6.2-sol", "reviewer_effort": "high"},
    })
    command = ["codex-review-harness", "exec", *pinned, "-"]
    assert routing_argv_for_detail(command, harness="codex", detail=detail) == [
        "codex-review-harness", "exec", "--model", "gpt-6.2-sol", "-c", "model_reasoning_effort=high", "-",
    ]


@pytest.mark.parametrize("action", ["build", "fix"])
@pytest.mark.parametrize("pinned", [[], ["--model", "claude-fable-5-2"]])
def test_build_and_fix_jobs_through_claude_harness_get_the_routed_build_pick(
    action: str, pinned: list[str]
) -> None:
    routing = json.loads(_build_detail("claude", "claude-opus-5-6", "medium"))["routing"]
    detail = json.dumps({"action": action, "routing": routing})
    assert routing_argv_for_detail(["claude-harness", "-p", *pinned], harness="claude", detail=detail) == [
        "claude-harness", "-p", "--model", "claude-opus-5-6", "--effort", "medium",
    ]


@pytest.mark.parametrize("action", ["build", "fix", "review"])
@pytest.mark.parametrize(
    "pinned", [[], ["--model", "claude-sonnet-5-5", "--effort", "high"], ["-m", "sonnet", "--effort=low"]]
)
def test_sonnet_5_6_jobs_through_claude_harness_get_explicit_model_and_effort(
    action: str, pinned: list[str]
) -> None:
    if action == "review":
        routing = {
            "builder": "codex",
            "reviewer": "claude",
            "reviewer_model": "claude-sonnet-5-6",
            "reviewer_effort": "medium",
        }
    else:
        routing = json.loads(_build_detail("claude", "claude-sonnet-5-6", "medium"))["routing"]
    detail = json.dumps({"action": action, "routing": routing})
    assert routing_argv_for_detail(["claude-harness", "-p", *pinned], harness="claude", detail=detail) == [
        "claude-harness", "-p", "--model", "claude-sonnet-5-6", "--effort", "medium",
    ]


def test_the_shipped_gemini_waiter_command_gets_the_routed_model_and_effort(tmp_path: Path) -> None:
    command = _shipped_waiter_command(tmp_path, "waiter-gemini-bot.example.yml", "gemini-bot")
    detail = json.dumps({
        "action": "build",
        "routing": {"builder": "gemini", "builder_model": "gemini-4-neon", "builder_effort": "high"},
    })
    assert routing_argv_for_detail(command, harness="gemini", detail=detail) == [
        *command, "--model", "gemini-4-neon", "--effort", "high",
    ]


@pytest.mark.parametrize("pinned", [[], ["--effort", "low"], ["--effort=low"]])
def test_a_gemini_flash_review_launches_agy_without_effort(tmp_path: Path, pinned: list[str]) -> None:
    command = [*_shipped_waiter_command(tmp_path, "waiter-gemini-bot.example.yml", "gemini-bot"), *pinned]
    detail = json.dumps({
        "action": "review",
        "routing": {"reviewer": "gemini", "reviewer_model": "gemini-3.8-flash", "reviewer_effort": "medium"},
    })
    launched = routing_argv_for_detail(command, harness="gemini", detail=detail)
    assert launched == [*command[: len(command) - len(pinned)], "--model", "gemini-3.8-flash"]
    assert exposure.parsed(launched, "gemini") == exposure.Chosen("gemini-3.8-flash", "unknown")


@pytest.mark.parametrize("prompt_option", ["-p", "--print", "--prompt"])
@pytest.mark.parametrize("binary", ["agy", "/usr/local/bin/agy"])
def test_routed_agy_flags_never_split_a_prompt_option_from_its_stdin_value(
    prompt_option: str, binary: str
) -> None:
    detail = _build_detail("gemini", "gemini-4-neon", effort="high")
    assert routing_argv_for_detail([binary, prompt_option, "-"], harness="gemini", detail=detail) == [
        binary, "--model", "gemini-4-neon", "--effort", "high", prompt_option, "-",
    ]
    assert apply_argv_flags(
        [binary, prompt_option, "-"], harness="gemini", model="gemini-4-neon", effort=None
    ) == [binary, "--model", "gemini-4-neon", prompt_option, "-"]


@pytest.mark.parametrize(
    "pinned",
    [["--model", "gemini-3.1-pro"], ["-m", "gemini-3.1-pro"], ["--model=gemini-3.1-pro"],
     ["--effort", "low"], ["--effort=low"]],
)
def test_a_waiter_pinned_agy_model_or_effort_yields_to_the_routed_one(pinned: list[str]) -> None:
    detail = _build_detail("gemini", "gemini-4-neon", effort="high")
    command = ["agy", *pinned, "-p", "go", "--dangerously-skip-permissions"]
    assert routing_argv_for_detail(command, harness="gemini", detail=detail) == [
        "agy", "-p", "go", "--dangerously-skip-permissions",
        "--model", "gemini-4-neon", "--effort", "high",
    ]


def test_codex_prompt_mentioning_reasoning_effort_still_gets_routed_effort() -> None:
    detail = _build_detail("codex", "gpt-5.4", effort="high")
    assert routing_argv_for_detail(
        ["codex", "exec", "explain model_reasoning_effort"], harness="codex", detail=detail
    ) == [
        "codex",
        "exec",
        "explain model_reasoning_effort",
        "--model",
        "gpt-5.4",
        "-c",
        "model_reasoning_effort=high",
    ]


def test_model_after_the_option_terminator_is_prompt_text_not_configuration() -> None:
    detail = _build_detail("codex", "gpt-5.4")
    assert routing_argv_for_detail(["codex", "exec", "--", "--model"], harness="codex", detail=detail) == [
        "codex",
        "exec",
        "--model",
        "gpt-5.4",
        "--",
        "--model",
    ]


@pytest.mark.parametrize(
    "config",
    [["-c", "model_reasoning_effort=low"], ["--config", "model_reasoning_effort=low"], ["--config=model_reasoning_effort=low"]],
)
def test_a_pinned_codex_reasoning_effort_yields_to_the_routed_one(config: list[str]) -> None:
    detail = _build_detail("codex", "gpt-5.4", effort="high")
    assert routing_argv_for_detail(
        ["codex", "exec", "-c", "sandbox_mode=workspace-write", *config, "--", "go"], harness="codex", detail=detail
    ) == [
        "codex", "exec", "-c", "sandbox_mode=workspace-write",
        "--model", "gpt-5.4", "-c", "model_reasoning_effort=high", "--", "go",
    ]


def test_a_pinned_codex_effort_stays_when_the_route_names_none() -> None:
    detail = _build_detail("codex", "gpt-5.4")
    assert routing_argv_for_detail(
        ["codex", "exec", "-c", "model_reasoning_effort=low", "-"], harness="codex", detail=detail
    ) == ["codex", "exec", "-c", "model_reasoning_effort=low", "--model", "gpt-5.4", "-"]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            ["claude", "-p", "--effort", "medium"],
            ["claude", "-p", "--model", "claude-fable-5-2", "--effort", "high"],
        ),
        (
            ["claude", "-p", "--effort=medium", "--model", "claude-opus-5-5"],
            ["claude", "-p", "--model", "claude-fable-5-2", "--effort", "high"],
        ),
        (
            ["claude", "-m", "claude-opus-5-5", "-p", "--dangerously-skip-permissions", "-"],
            ["claude", "-p", "--dangerously-skip-permissions", "--model", "claude-fable-5-2", "--effort", "high", "-"],
        ),
        (
            ["claude", "-p", "--", "--effort"],
            ["claude", "-p", "--model", "claude-fable-5-2", "--effort", "high", "--", "--effort"],
        ),
    ],
)
def test_a_waiter_pinned_claude_model_or_effort_yields_to_the_routed_plan(
    command: list[str], expected: list[str]
) -> None:
    detail = _plan_detail("claude", "claude-opus-5-5", "medium", "claude-fable-5-2", "high")
    assert routing_argv_for_detail(command, harness="claude", detail=detail) == expected


def test_a_plan_job_gets_the_plan_pick_and_a_build_job_the_build_pick() -> None:
    routing = json.loads(_plan_detail("claude", "claude-opus-5-5", "medium", "claude-fable-5-2", "high"))["routing"]
    for action, model, effort in (
        ("plan", "claude-fable-5-2", "high"),
        ("build", "claude-opus-5-5", "medium"),
        ("fix", "claude-opus-5-5", "medium"),
    ):
        detail = json.dumps({"action": action, "routing": routing})
        assert routing_argv_for_detail(["claude", "-p"], harness="claude", detail=detail) == [
            "claude", "-p", "--model", model, "--effort", effort,
        ], action


def test_a_plan_job_with_no_plan_pick_runs_on_the_build_pick() -> None:
    detail = json.dumps({"action": "plan", "routing": json.loads(_build_detail("claude", "claude-opus-5-5", "medium"))["routing"]})
    assert routing_argv_for_detail(["claude", "-p"], harness="claude", detail=detail) == [
        "claude", "-p", "--model", "claude-opus-5-5", "--effort", "medium",
    ]


@pytest.mark.parametrize(
    "routing",
    [
        {"builder": "claude", "builder_model": "claude-opus-5-5", "builder_effort": "high"},
        {
            "builder": "claude",
            "builder_model": "claude-opus-5-5",
            "builder_effort": "high",
            "planner": "codex",
            "plan_model": "gpt-6.2-astra",
            "plan_effort": "medium",
        },
    ],
    ids=["missing-planner", "mismatched-planner"],
)
def test_light_plan_never_falls_back_to_build_pick_or_mismatched_planner(routing: dict) -> None:
    detail = json.dumps({"action": "plan", "plan_mode": "light", "routing": routing})
    assert routed_slot(routing, action="plan", harness="claude", plan_mode="light") == (None, None)
    assert routing_argv_for_detail(
        ["claude", "-p", "--effort", "high"], harness="claude", detail=detail
    ) == ["claude", "-p", "--effort", "high"]


@pytest.mark.parametrize(
    ("plan_model", "plan_effort", "build_effort", "waiter", "expected"),
    [
        (
            None,
            "high",
            "medium",
            ["claude", "-p", "--model", "claude-fable-5-2", "--effort", "high"],
            ["claude", "-p", "--model", "claude-fable-5-2", "--effort", "high"],
        ),
        (
            "claude-fable-5-2",
            None,
            "low",
            ["claude", "-p", "--effort", "medium"],
            ["claude", "-p", "--effort", "medium", "--model", "claude-fable-5-2"],
        ),
    ],
)
def test_a_plan_pick_leaves_the_fields_it_omits_to_the_waiter_not_the_build_pick(
    plan_model: str | None,
    plan_effort: str | None,
    build_effort: str,
    waiter: list[str],
    expected: list[str],
) -> None:
    detail = _plan_detail("claude", "claude-opus-5-5", build_effort, plan_model, plan_effort)
    assert routing_argv_for_detail(waiter, harness="claude", detail=detail) == expected


def test_non_harness_command_is_left_unchanged() -> None:
    detail = _build_detail("claude", "claude-opus-4-6", effort="high")
    assert routing_argv_for_detail(["bash", "run.sh"], harness="claude", detail=detail) == ["bash", "run.sh"]


_REFERENCE_MIX = [
    (risk, plan_first, touches, ticket_type)
    for risk in ("high", "high", "low")
    for plan_first in (True, False, False, False, False, False)
    for touches in (("a", "b", "c", "d"), ("a", "a", "b"))
    for ticket_type in ("feature", "feature", "refactor", "perf-issue", None, "bug-fix")
]


def _ticket(number: int, risk: str = "high", plan_first: bool = False, touches=(), ticket_type=None) -> TicketFacts:
    return TicketFacts(
        repo="MaxHarris1/Factory",
        ticket=number,
        risk=risk,
        plan_first=plan_first,
        touches=tuple(touches),
        ticket_type=ticket_type,
    )


def _synthetic_tickets(count: int = 2000) -> list[TicketFacts]:
    return [_ticket(n, *_REFERENCE_MIX[n % len(_REFERENCE_MIX)]) for n in range(1, count + 1)]


_SHARES = HarnessShares(build=0.25, review=0.25)


def _gemini(
    role: str, ticket: TicketFacts, shares: HarnessShares, guards: GuardFacts = GuardFacts(), *, build: Draw | None = None
) -> Draw:
    table = defaults_table(RoutingConfig(budget="medium", roles={}, shares={"gemini": shares}))
    pool = (Candidate("gemini"),)
    drawn = draw(role, ticket, table, pool, {"gemini": guards}, shares={"gemini": shares}, build=build, build_pool=pool)
    assert drawn is not None
    return drawn


def _draws(
    tickets: list[TicketFacts], guards: GuardFacts = GuardFacts()
) -> list[tuple[Draw, Draw]]:
    pairs = []
    for ticket in tickets:
        build = _gemini("build", ticket, _SHARES, guards)
        pairs.append((build, _gemini("review", ticket, _SHARES, guards, build=build)))
    return pairs


def _review_load(pairs: list[tuple[Draw, Draw]]) -> float:
    return sum(review.picked and not build.picked for build, review in pairs) / len(pairs)


def test_the_draw_is_a_pure_function_of_repo_ticket_and_role() -> None:
    ticket = _ticket(1851)
    expected = int.from_bytes(hashlib.sha256(b"maxharris1/factory#1851:build").digest()[:8], "big") / 2**64
    first = _gemini("build", ticket, _SHARES)
    assert first.seed == "maxharris1/factory#1851:build"
    assert first.draw == expected
    assert first.harness == "gemini"
    assert _gemini("build", replace(ticket, repo="maxharris1/factory"), _SHARES) == first
    assert _gemini("review", ticket, _SHARES).seed == "maxharris1/factory#1851:review"
    assert _gemini("review", ticket, _SHARES).draw != first.draw


def test_gemini_takes_a_quarter_of_builds_and_of_the_whole_review_load() -> None:
    tickets = _synthetic_tickets()
    pairs = _draws(tickets)
    assert _draws(tickets) == pairs
    build_share = sum(build.picked for build, _ in pairs) / len(pairs)
    assert 0.20 <= build_share <= 0.30
    assert 0.20 <= _review_load(pairs) <= 0.30


def _draw_fields(drawn: Draw) -> tuple:
    return (drawn.harness, drawn.draw, drawn.share, drawn.chance, drawn.picked, drawn.skipped_reason)


def test_main_records_these_draws_for_the_synthetic_tickets() -> None:
    cfg, _ = load_routing_yml()
    pairs = []
    builders = []
    for ticket in _synthetic_tickets():
        build = _gemini("build", ticket, _SHARES, GuardFacts())
        builder = resolve_slot("build", routing=cfg, drawn=build)
        review = _gemini("review", ticket, _SHARES, GuardFacts(), build=build)
        reviewer = resolve_slot("review", routing=cfg, built_by=(builder.harness, builder.model), drawn=review)
        pairs.append((_draw_fields(builder.draw), _draw_fields(reviewer.draw)))
        builders.append(builder.harness)
    digest = hashlib.sha256(json.dumps(pairs).encode()).hexdigest()
    assert digest == "99fe102c9bad7cb2911720227be820aecca13e0762ceeb3d37c5a93d38dc88b4"
    assert pairs[0] == (
        ("gemini", 0.19843802863927995, 0.25, 0.4, True, None),
        ("gemini", 0.43270637118805133, 0.25, 0.4166666666666667, False, "same-family"),
    )
    assert pairs[1] == (
        ("gemini", 0.5365697164274735, 0.25, 0.4, False, None),
        ("gemini", 0.9017076267773627, 0.25, 0.4166666666666667, False, None),
    )
    assert pairs[2] == (
        ("gemini", 0.2998017786236139, 0.25, 0.4, True, None),
        ("gemini", 0.04044766134413603, 0.25, 0.4166666666666667, False, "same-family"),
    )
    assert pairs[8] == (
        ("gemini", 0.6083530406474339, 0.25, 0.35, False, None),
        ("gemini", 0.1102792201120518, 0.25, 0.3846153846153846, True, None),
    )
    assert builders.count("gemini") == 494


def test_reference_mean_weight_is_the_mean_weight_of_the_reference_mix() -> None:
    weights = [_ticket(1, *mix).weight for mix in _REFERENCE_MIX]
    assert sum(risk == "high" for risk, *_ in _REFERENCE_MIX) * 3 == len(_REFERENCE_MIX) * 2
    assert REFERENCE_MEAN_WEIGHT == pytest.approx(sum(weights) / len(weights))


@pytest.mark.parametrize(
    ("facts", "weight"),
    [
        ({"risk": "low", "ticket_type": "bug-fix"}, 0.5),
        ({"risk": "low", "ticket_type": "bug"}, 0.5),
        ({"risk": "low", "ticket_type": None}, 0.75),
        ({"risk": "high", "ticket_type": "bug-fix"}, 1.0),
        ({"risk": "low", "plan_first": True, "ticket_type": "bug-fix"}, 1.0),
        ({"risk": "low", "touches": ("a", "b", "c", "d"), "ticket_type": "bug-fix"}, 0.75),
        ({"risk": "low", "touches": ("a", "b", "c", "c"), "ticket_type": "bug-fix"}, 0.5),
        ({"risk": "high", "plan_first": True, "touches": ("a", "b", "c", "d"), "ticket_type": "feature"}, 2.0),
    ],
)
def test_ticket_weight_scores_risk_plan_first_touches_and_type(facts: dict, weight: float) -> None:
    ticket = _ticket(1, **facts)
    assert ticket.weight == weight
    assert _gemini("build", ticket, _SHARES).chance == pytest.approx(0.25 * weight / REFERENCE_MEAN_WEIGHT)


def test_hard_tickets_draw_gemini_builds_more_often_than_easy_ones() -> None:
    tickets = _synthetic_tickets()
    pairs = _draws(tickets)

    def rate(risk: str, plan_first: bool) -> float:
        group = [build for (build, _), t in zip(pairs, tickets) if t.risk == risk and t.plan_first is plan_first]
        return sum(build.picked for build in group) / len(group)

    assert rate("high", True) >= 1.5 * rate("low", False)
    assert 0.20 <= sum(build.picked for build, _ in pairs) / len(pairs) <= 0.30


def test_review_chance_corrects_for_this_tickets_build_chance() -> None:
    ticket = _ticket(7, plan_first=True, touches=("a", "b", "c", "d"), ticket_type="feature")
    build = _gemini("build", ticket, HarnessShares(build=0.5, review=0.25))
    assert build.chance == pytest.approx(0.8)
    review = _gemini("review", ticket, HarnessShares(build=0.5, review=0.25), build=build)
    assert review.chance == pytest.approx(1.0)
    lost = _gemini("build", ticket, _SHARES)
    assert not lost.picked
    assert _gemini("review", ticket, _SHARES, build=lost).chance == pytest.approx(0.25 / (1 - 0.4))
    assert _gemini("review", ticket, _SHARES).chance == 0.25
    held = _gemini("build", ticket, _SHARES, GuardFacts(builds_in_flight=2))
    assert _gemini("review", ticket, _SHARES, build=held).chance == 0.25


def test_gemini_keeps_a_quarter_of_reviews_when_build_draws_are_skipped() -> None:
    pairs = _draws(_synthetic_tickets(), GuardFacts(builds_in_flight=2))
    assert not any(build.picked for build, _ in pairs)
    assert all(review.chance == 0.25 for _, review in pairs)
    assert 0.20 <= _review_load(pairs) <= 0.30


_LOW = (HeadroomReading("five_hour", 0.1, 100.0),)


@pytest.mark.parametrize(
    ("guards", "reason"),
    [
        (GuardFacts(refused=True, signed_out=True, usage_held=True, readings=_LOW, builds_in_flight=2), "refused"),
        (GuardFacts(signed_out=True, usage_held=True, readings=_LOW, builds_in_flight=2), "signed-out"),
        (GuardFacts(usage_held=True, readings=_LOW, builds_in_flight=2), "usage-held"),
        (GuardFacts(readings=_LOW, builds_in_flight=2), "low-headroom"),
        (GuardFacts(readings=(HeadroomReading("seven_day", 0.05, 100.0),)), "low-headroom"),
        (
            GuardFacts(readings=(HeadroomReading("five_hour", 0.9, 50.0), HeadroomReading("seven_day", 0.1, 100.0))),
            "low-headroom",
        ),
        (
            GuardFacts(readings=(HeadroomReading("five_hour", 0.8, 100.0), HeadroomReading("seven_day", 0.04, 100.0))),
            "low-headroom",
        ),
        (
            GuardFacts(readings=(HeadroomReading("seven_day", 0.05, 40.0), HeadroomReading("five_hour", 0.85, 100.0))),
            "low-headroom",
        ),
        (
            GuardFacts(readings=(HeadroomReading("five_hour", 0.9, 100.0), HeadroomReading("five_hour", 0.1, 100.0))),
            "low-headroom",
        ),
        (GuardFacts(builds_in_flight=2), "builds-in-flight"),
        (GuardFacts(builds_in_flight=3), "builds-in-flight"),
    ],
)
def test_a_guard_skips_the_draw_in_order_and_still_records_it(guards: GuardFacts, reason: str) -> None:
    ticket = _ticket(3, plan_first=True, touches=("a", "b", "c", "d"), ticket_type="feature")
    shares = HarnessShares(build=0.625, review=0.25)
    open_draw = _gemini("build", ticket, shares)
    assert open_draw.picked and open_draw.skipped_reason is None
    skipped = _gemini("build", ticket, shares, guards)
    assert skipped == replace(open_draw, picked=False, skipped_reason=reason)


@pytest.mark.parametrize(
    "readings",
    [
        (),
        (HeadroomReading("five_hour", 0.15, 100.0),),
        (HeadroomReading("five_hour", 0.1, 50.0), HeadroomReading("five_hour", 0.9, 100.0)),
        (
            HeadroomReading("seven_day", 0.05, 50.0),
            HeadroomReading("seven_day", 0.6, 100.0),
            HeadroomReading("five_hour", 0.8, 70.0),
        ),
    ],
)
def test_no_reading_or_a_fresh_reading_at_the_floor_proceeds(readings: tuple[HeadroomReading, ...]) -> None:
    ticket = _ticket(3, plan_first=True, touches=("a", "b", "c", "d"), ticket_type="feature")
    result = _gemini("build", ticket, HarnessShares(build=0.625), GuardFacts(readings=readings))
    assert result.skipped_reason is None
    assert result.picked


def test_a_low_seven_day_reading_holds_a_review_draw_beside_a_healthy_five_hour_one() -> None:
    readings = (HeadroomReading("five_hour", 0.8, 100.0), HeadroomReading("seven_day", 0.04, 100.0))
    review = _gemini("review", _ticket(3), HarnessShares(review=1.0), GuardFacts(readings=readings))
    assert review.skipped_reason == "low-headroom"
    assert not review.picked


def test_builds_in_flight_do_not_hold_a_review_draw() -> None:
    ticket = _ticket(3)
    shares = HarnessShares(build=0.25, review=1.0, max_builds_in_flight=2)
    review = _gemini("review", ticket, shares, GuardFacts(builds_in_flight=5))
    assert review.skipped_reason is None
    assert review.picked
    assert _gemini("build", ticket, shares, GuardFacts(builds_in_flight=1)).skipped_reason is None


@pytest.mark.parametrize("builds_in_flight", [0, 2, 5, 50])
def test_a_zero_in_flight_cap_never_skips_a_build_draw(builds_in_flight: int) -> None:
    ticket = _ticket(3, plan_first=True, touches=("a", "b", "c", "d"), ticket_type="feature")
    shares = HarnessShares(build=0.625, review=1.0, max_builds_in_flight=0)
    open_draw = _gemini("build", ticket, shares)
    assert open_draw.picked and open_draw.skipped_reason is None
    assert _gemini("build", ticket, shares, GuardFacts(builds_in_flight=builds_in_flight)) == open_draw


def test_the_shipped_config_does_not_skip_a_gemini_build_for_builds_in_flight() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    ticket = _ticket(3, plan_first=True, touches=("a", "b", "c", "d"), ticket_type="feature")
    assert _gemini("build", ticket, cfg.shares["gemini"], GuardFacts(builds_in_flight=5)).skipped_reason is None


_TWO = ShareTable(
    build=(BuildShare("claude", 0.3), BuildShare("gemini", 0.4)),
    review=(ReviewShare("claude", 0.3), ReviewShare("gemini", 0.4)),
    build_off=frozenset({"codex"}),
    review_off=frozenset({"cursor"}),
)
_TWO_POOL = (Candidate("claude", "claude-opus-5-5"), Candidate("gemini", "gemini-4-neon"))


def _two(role: str, ticket: TicketFacts, guards=None, table: ShareTable = _TWO) -> Draw | None:
    return draw(role, ticket, table, _TWO_POOL, {} if guards is None else guards, shares={}, build_pool=_TWO_POOL)


@pytest.mark.parametrize(("role", "off"), [("build", {"codex"}), ("review", {"cursor"})])
def test_the_draw_walks_the_table_ranges_and_records_the_last_entry_past_them(role: str, off: set[str]) -> None:
    drawn = [_two(role, _ticket(n)) for n in range(1, 100)]
    first = next(d for d in drawn if d.draw < 0.3)
    second = next(d for d in drawn if 0.3 <= d.draw < 0.7)
    missed = next(d for d in drawn if d.draw >= 0.7)
    assert [(d.harness, d.picked, d.share, d.model) for d in (first, second, missed)] == [
        ("claude", True, 0.3, "claude-opus-5-5"),
        ("gemini", True, 0.4, "gemini-4-neon"),
        ("gemini", False, 0.4, "gemini-4-neon"),
    ]
    assert [d.chance for d in (first, second, missed)] == pytest.approx([0.3, 0.4, 0.4])
    assert all(d.shares_version == "defaults" and d.off == off and d.skipped_reason is None for d in drawn)
    assert _two(role, _ticket(1), table=replace(_TWO, version=5)).shares_version == 5


@pytest.mark.parametrize("role", ["build", "review"])
@pytest.mark.parametrize(
    ("guards", "reason"),
    [
        (GuardFacts(refused=True), "refused"),
        (GuardFacts(signed_out=True), "signed-out"),
        (GuardFacts(usage_held=True), "usage-held"),
        (GuardFacts(readings=_LOW, builds_in_flight=5), None),
    ],
)
def test_a_drawn_claude_is_skipped_by_its_own_guards_and_not_by_untracked_ones(
    role: str, guards: GuardFacts, reason: str | None
) -> None:
    table = ShareTable(build=(BuildShare("claude", 1.0),), review=(ReviewShare("claude", 1.0),))
    drawn = _two(role, _ticket(3), {"claude": guards}, table)
    assert (drawn.harness, drawn.picked, drawn.skipped_reason) == ("claude", reason is None, reason)


def test_a_missed_draw_asks_the_guard_lookup_for_the_recorded_harness_once() -> None:
    asked: list[str] = []

    def lookup(harness: str) -> GuardFacts:
        asked.append(harness)
        return GuardFacts(usage_held=True)

    ticket = next(t for t in map(_ticket, range(1, 100)) if _two("build", t).draw >= 0.7)
    missed = _two("build", ticket, lookup)
    assert (missed.harness, missed.picked, missed.skipped_reason) == ("gemini", False, "usage-held")
    assert asked == ["gemini"]


def test_a_role_with_no_table_entry_draws_nothing_and_reads_no_guard() -> None:
    def lookup(harness: str) -> GuardFacts:
        raise AssertionError(harness)

    assert _two("review", _ticket(3), lookup, ShareTable(build=(BuildShare("gemini", 0.25, "hard"),))) is None


@pytest.mark.parametrize(("guards", "reason"), [(GuardFacts(), "same-family"), (GuardFacts(usage_held=True), "usage-held")])
def test_a_gemini_built_review_keeps_its_unexcluded_chance_and_loses_to_same_family(
    guards: GuardFacts, reason: str
) -> None:
    shipped, _ = load_routing_yml(ROOT / ROUTING_PATH)
    cfg = replace(shipped, shares={"gemini": HarnessShares(build=0.25, review=0.25, min_headroom=0.15, max_builds_in_flight=0)})
    table = defaults_table(cfg)
    build_pool, review_pool = central_pool(cfg, "build"), central_pool(cfg, "review")

    def review(ticket: TicketFacts, guards: GuardFacts = GuardFacts(), builder_family: str | None = None) -> Draw:
        made = draw("build", ticket, table, build_pool, {}, shares=cfg.shares)
        return draw(
            "review",
            ticket,
            table,
            review_pool,
            {"gemini": guards},
            shares=cfg.shares,
            build=made,
            build_pool=build_pool,
            builder_family=builder_family,
        )

    ticket = next(t for t in _synthetic_tickets() if review(t).picked)
    landed = review(ticket)
    assert review(ticket, guards, "google") == replace(landed, picked=False, skipped_reason=reason)
    assert review(ticket, guards, "openai") == review(ticket, guards)


@pytest.mark.parametrize("ticket", range(1, 41))
def test_a_versioned_draw_never_records_a_harness_outside_the_pool(ticket: int) -> None:
    table = ShareTable(
        build=(BuildShare("claude", 0.4), BuildShare("cursor", 0.2), BuildShare("codex", 0.2), BuildShare("gemini", 0.2)),
        version=1,
    )
    drawn = draw("build", _ticket(ticket), table, _TWO_POOL, {}, shares={})
    assert drawn.harness in {"claude", "gemini"}
    assert drawn.model is not None


def test_a_versioned_table_with_no_entry_in_the_pool_draws_nothing_and_reads_no_guard() -> None:
    def lookup(harness: str) -> GuardFacts:
        raise AssertionError(harness)

    table = ShareTable(build=(BuildShare("cursor", 1.0),), version=1)
    assert draw("build", _ticket(3), table, (Candidate("claude", "claude-opus-5-5"),), lookup, shares={}) is None


def test_a_saved_table_with_no_entry_in_a_pool_holding_a_toggled_off_harness_fails_closed() -> None:
    table = ShareTable(build=(BuildShare("codex", 1.0),), build_off=frozenset({"claude"}), version=1)
    pool = (Candidate("claude", "claude-opus-5-5"), Candidate("grok", None))
    with pytest.raises(RoutingError, match="toggled off: claude"):
        draw("build", _ticket(3), table, pool, {}, shares={})


def test_the_defaults_table_carries_one_hard_gemini_build_entry_and_no_review_entry() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    assert defaults_table(cfg) == ShareTable(build=(BuildShare("gemini", 0.25, "hard"),))
    assert defaults_table(cfg).version is None
    assert defaults_table(cfg).build_off == frozenset() == defaults_table(cfg).review_off


def test_a_zero_share_gives_the_defaults_table_no_entry_for_that_role() -> None:
    review_only, _ = parse_routing_yml(_ROLES_BLOCK + "shares:\n  gemini:\n    build: 0\n    review: 0.25\n")
    assert defaults_table(review_only) == ShareTable(review=(ReviewShare("gemini", 0.25),))
    both_off, _ = parse_routing_yml(_ROLES_BLOCK + "shares:\n  gemini:\n    build: 0\n    review: 0\n")
    assert defaults_table(both_off) == ShareTable()
    absent, _ = parse_routing_yml(_ROLES_BLOCK)
    assert defaults_table(absent) == ShareTable()


_THREE = ("claude", "codex", "gemini")
_SHIPPED, _ = load_routing_yml(ROOT / ROUTING_PATH)
_POOLS = (_SHIPPED.roles["build"], _SHIPPED.roles["review"])


def test_an_all_any_table_totalling_one_gives_each_harness_its_share() -> None:
    table = ShareTable(
        build=(BuildShare("claude", 0.5), BuildShare("codex", 0.25), BuildShare("gemini", 0.25)), version=1
    )
    for ticket in _synthetic_tickets():
        assert build_chances(table, ticket, _THREE) == pytest.approx({"claude": 0.5, "codex": 0.25, "gemini": 0.25})


def test_a_mixed_difficulty_table_totalling_one_gives_chances_totalling_one() -> None:
    table = ShareTable(
        build=(BuildShare("claude", 0.3), BuildShare("codex", 0.3, "easy"), BuildShare("gemini", 0.4, "hard")),
        version=1,
    )
    for ticket in _synthetic_tickets():
        assert sum(build_chances(table, ticket, _THREE).values()) == pytest.approx(1.0)


def test_leaning_chances_over_one_are_scaled_to_one_and_leave_any_entries_nothing() -> None:
    ticket = _ticket(1, "high", True, ("a", "b", "c", "d"), "feature")
    assert ticket.weight == 2.0
    table = ShareTable(
        build=(BuildShare("gemini", 0.7, "hard"), BuildShare("codex", 0.2, "easy"), BuildShare("claude", 0.1)),
        version=1,
    )
    chances = build_chances(table, ticket, _THREE)
    assert list(chances) == ["gemini", "codex", "claude"]
    assert chances["claude"] == 0.0
    assert chances["gemini"] + chances["codex"] == pytest.approx(1.0)
    assert chances["gemini"] / chances["codex"] == pytest.approx(1.12 / 0.08)


def test_the_defaults_table_gives_gemini_exactly_todays_build_chance() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    table = defaults_table(cfg)
    for ticket in _synthetic_tickets():
        assert build_chances(table, ticket, _THREE)["gemini"] == _gemini("build", ticket, cfg.shares["gemini"]).chance


def test_a_versioned_table_drops_harnesses_outside_the_pool_and_rescales_the_rest() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    pool = [c.harness for c in cfg.roles["build:feature"]]
    assert pool == ["claude", "codex", "gemini"]
    table = ShareTable(
        build=(BuildShare("cursor", 0.25), BuildShare("claude", 0.5), BuildShare("codex", 0.25)), version=1
    )
    assert build_chances(table, _ticket(1), pool) == pytest.approx({"claude": 2 / 3, "codex": 1 / 3})


def test_the_defaults_table_is_never_filtered_or_rescaled_by_the_pool() -> None:
    cfg, _ = load_routing_yml(ROOT / ROUTING_PATH)
    table = defaults_table(cfg)
    pool = [c.harness for c in cfg.roles["build:feature"]]
    for ticket in _synthetic_tickets(200):
        today = _gemini("build", ticket, cfg.shares["gemini"]).chance
        assert build_chances(table, ticket, pool) == {"gemini": today}
        assert build_chances(table, ticket, {"claude", "codex"}) == {"gemini": today}


def _pick(chances: dict[str, float], value: float, fallback: str) -> str:
    edge = 0.0
    for harness, chance in chances.items():
        edge += chance
        if value < edge:
            return harness
    return fallback


def _build_picks(table: ShareTable) -> list[tuple[TicketFacts, str]]:
    return [
        (t, _pick(build_chances(table, t, _THREE), _gemini("build", t, _SHARES).draw, _THREE[0]))
        for t in _synthetic_tickets()
    ]


def _hard_rate(picks: list[tuple[TicketFacts, str]], harness: str) -> float:
    group = [h for t, h in picks if t.risk == "high" and t.plan_first]
    return sum(h == harness for h in group) / len(group)


def _easy_rate(picks: list[tuple[TicketFacts, str]], harness: str) -> float:
    group = [h for t, h in picks if t.risk == "low" and not t.plan_first]
    return sum(h == harness for h in group) / len(group)


@pytest.mark.parametrize("codex_difficulty", ["any", "easy"])
def test_picks_from_build_chances_meet_each_share_and_lean_by_difficulty(codex_difficulty: str) -> None:
    table = ShareTable(
        build=(
            BuildShare("claude", 0.5),
            BuildShare("codex", 0.25, codex_difficulty),
            BuildShare("gemini", 0.25, "hard"),
        ),
        version=1,
    )
    picks = _build_picks(table)
    for harness, target in {"claude": 0.5, "codex": 0.25, "gemini": 0.25}.items():
        assert abs(sum(h == harness for _, h in picks) / len(picks) - target) <= 0.05
    assert _hard_rate(picks, "gemini") >= 1.5 * _easy_rate(picks, "gemini")
    if codex_difficulty == "easy":
        assert _easy_rate(picks, "codex") >= 1.5 * _hard_rate(picks, "codex")


def test_the_defaults_table_gives_gemini_exactly_todays_review_chance() -> None:
    shipped, _ = load_routing_yml(ROOT / ROUTING_PATH)
    cfg = replace(shipped, shares={"gemini": HarnessShares(build=0.25, review=0.25, min_headroom=0.15, max_builds_in_flight=0)})
    table = defaults_table(cfg)
    shares = cfg.shares["gemini"]
    for ticket in _synthetic_tickets():
        build = _gemini("build", ticket, shares)
        today = _gemini("review", ticket, shares, build=build).chance
        assert review_chances(table, build_chances(table, ticket, _THREE), "anthropic", *_POOLS)["gemini"] == today
        assert review_chances(table, {}, "anthropic", *_POOLS)["gemini"] == _gemini("review", ticket, shares).chance == 0.25


def test_a_reviewer_in_the_builders_family_gets_no_review_chance() -> None:
    table = ShareTable(review=(ReviewShare("gemini", 0.25),))
    assert review_chances(table, {}, "google", *_POOLS) == {"gemini": 0.0}


_MIXED_CURSOR_POOLS = (
    (
        Candidate("claude", "claude-opus-5-5"),
        Candidate("codex", "gpt-6.2-astra"),
        Candidate("gemini", "gemini-4-neon"),
        Candidate("cursor", "claude-opus-4-6"),
    ),
    (
        Candidate("codex", "gpt-6.2-sol"),
        Candidate("claude", "claude-opus-5-5"),
        Candidate("gemini", "gemini-4-neon"),
        Candidate("cursor", "gpt-5.4"),
    ),
)


def test_a_cursor_reviewer_takes_its_family_from_the_review_pool_model() -> None:
    table = ShareTable(
        review=(
            ReviewShare("cursor", 0.25),
            ReviewShare("codex", 0.25),
            ReviewShare("claude", 0.25),
            ReviewShare("gemini", 0.25),
        ),
        version=1,
    )
    built = {"codex": 0.5, "claude": 0.25, "gemini": 0.25}
    mixed = review_chances(table, built, "openai", *_MIXED_CURSOR_POOLS)
    assert mixed["cursor"] == 0.0 == mixed["codex"]

    shipped_xai = review_chances(table, built, "xai", *_POOLS)
    assert shipped_xai["cursor"] == 0.0
    assert shipped_xai["codex"] > 0.0
    shipped_openai = review_chances(table, built, "openai", *_POOLS)
    assert shipped_openai["codex"] == 0.0
    assert shipped_openai["cursor"] > 0.0


def test_a_cursor_builder_counts_toward_its_build_pool_models_family() -> None:
    table = ShareTable(
        review=(ReviewShare("claude", 0.25), ReviewShare("codex", 0.25), ReviewShare("gemini", 0.5)), version=1
    )
    built = {"claude": 0.25, "cursor": 0.25, "gemini": 0.5}
    mixed = review_chances(table, built, "google", *_MIXED_CURSOR_POOLS)
    assert mixed["claude"] == 0.5
    assert mixed["codex"] == 0.25
    assert mixed["gemini"] == 0.0

    shipped_table = ShareTable(
        review=(ReviewShare("cursor", 0.25), ReviewShare("claude", 0.25), ReviewShare("codex", 0.25)), version=1
    )
    shipped = review_chances(shipped_table, {"cursor": 0.5, "gemini": 0.5}, "google", *_POOLS)
    assert shipped == {"cursor": 0.5, "claude": 0.25, "codex": 0.25}


def test_review_chances_over_one_are_scaled_to_total_one() -> None:
    table = ShareTable(
        review=(ReviewShare("codex", 0.5), ReviewShare("claude", 0.25), ReviewShare("gemini", 0.25)), version=1
    )
    chances = review_chances(table, {"claude": 0.5, "codex": 0.25, "gemini": 0.25}, "google", *_POOLS)
    assert chances["gemini"] == 0.0
    assert sum(chances.values()) == pytest.approx(1.0)
    assert chances["codex"] / chances["claude"] == pytest.approx((0.5 / 0.75) / (0.25 / 0.5))


def test_picks_from_review_chances_meet_each_reviewer_share_of_all_reviews() -> None:
    build_table = ShareTable(
        build=(BuildShare("claude", 0.5), BuildShare("codex", 0.25), BuildShare("gemini", 0.25)), version=1
    )
    review_table = ShareTable(
        review=(ReviewShare("codex", 0.5), ReviewShare("claude", 0.25), ReviewShare("gemini", 0.25)), version=1
    )
    review_pool = ("codex", "claude", "gemini")
    reviewers = []
    for ticket in _synthetic_tickets():
        built = build_chances(build_table, ticket, _THREE)
        builder = _pick(built, _gemini("build", ticket, _SHARES).draw, _THREE[0])
        family = family_for(builder, None)[0]
        fallback = next(h for h in review_pool if family_for(h, None)[0] != family)
        chances = review_chances(review_table, built, family, *_POOLS)
        reviewers.append(_pick(chances, _gemini("review", ticket, _SHARES).draw, fallback))
    for harness, target in {"codex": 0.5, "claude": 0.25, "gemini": 0.25}.items():
        assert abs(reviewers.count(harness) / len(reviewers) - target) <= 0.06


_DRAW_ROUTING, _ = parse_routing_yml(
    "budget: medium\n"
    "roles:\n"
    "  build:\n"
    "    - harness: claude\n"
    "    - harness: codex\n"
    "    - harness: gemini\n"
    "  review:\n"
    "    - harness: codex\n"
    "    - harness: claude\n"
    "    - harness: gemini\n"
    "    - harness: cursor\n"
    "      model: gpt-5.4\n"
    "budget_overrides:\n"
    "  small:\n"
    "    review:\n"
    "      - harness: codex\n"
    "      - harness: claude\n"
    "      - harness: gemini\n"
    "shares:\n"
    "  gemini:\n"
    "    build: 0.25\n"
    "    review: 0.25\n"
)


def _gemini_draw(role: str, picked: bool, skipped_reason: str | None = None) -> Draw:
    return Draw(
        role=role,
        harness="gemini",
        seed=f"o/r#1:{role}",
        draw=0.1 if picked or skipped_reason else 0.9,
        share=0.25,
        chance=0.3,
        picked=picked,
        skipped_reason=skipped_reason,
    )


_UNPICKED = [_gemini_draw("build", False), _gemini_draw("build", False, "low-headroom"), None]


def test_a_won_build_draw_puts_gemini_first_in_the_routing_yml_pool() -> None:
    won = _gemini_draw("build", True)
    slot = resolve_slot("build", routing=_DRAW_ROUTING, drawn=won)
    assert (slot.harness, slot.source, slot.draw) == ("gemini", "routing.yml", won)


@pytest.mark.parametrize("drawn", _UNPICKED)
def test_a_lost_skipped_or_absent_build_draw_keeps_the_pool_as_written(drawn: Draw | None) -> None:
    slot = resolve_slot("build", routing=_DRAW_ROUTING, drawn=drawn)
    assert (slot.harness, slot.draw) == ("claude", drawn)


def test_a_won_review_draw_reorders_the_budget_override_pool() -> None:
    won = _gemini_draw("review", True)
    slot = resolve_slot("review", routing=_DRAW_ROUTING, budget="small", built_by=("claude", None), drawn=won)
    assert (slot.harness, slot.source, slot.draw) == ("gemini", "routing.yml", won)


@pytest.mark.parametrize("drawn", [replace(d, role="review") if d else None for d in _UNPICKED])
def test_an_unpicked_review_draw_keeps_the_budget_override_pool(drawn: Draw | None) -> None:
    slot = resolve_slot("review", routing=_DRAW_ROUTING, budget="small", built_by=("claude", None), drawn=drawn)
    assert (slot.harness, slot.draw) == ("codex", drawn)


@pytest.mark.parametrize("drawn", [_gemini_draw("build", True), *_UNPICKED])
def test_a_factory_md_slots_pool_is_never_reordered(drawn: Draw | None) -> None:
    f_override, findings = parse_factory_md(
        _factory_md(
            "routing:\n"
            "  slots:\n"
            "    build:\n"
            "      - harness: claude\n"
            "      - harness: gemini\n"
        )
    )
    assert f_override is not None and findings == []
    slot = resolve_slot("build", routing=_DRAW_ROUTING, factory=f_override, drawn=drawn)
    assert (slot.harness, slot.source, slot.draw) == ("claude", "factory-override", drawn)


def test_the_legacy_fallback_ignores_a_won_draw() -> None:
    legacy = replace(factory(ship="merge"), builder_harness="claude", reviewer_harness="codex")
    won = _gemini_draw("build", True)
    slot = resolve_slot("build", routing=None, factory=legacy, drawn=won)
    assert (slot.harness, slot.source, slot.draw) == ("claude", "factory-fallback", won)
    review = resolve_slot("review", routing=None, factory=legacy, drawn=replace(won, role="review"))
    assert (review.harness, review.source) == ("codex", "factory-fallback")


def test_slot_pool_gives_the_candidates_and_source_resolve_slot_picks_from() -> None:
    f_override, findings = parse_factory_md(
        _factory_md("routing:\n  slots:\n    build:\n      - harness: codex\n        model: gpt-5.4\n")
    )
    assert f_override is not None and findings == []
    legacy = replace(factory(ship="merge"), builder_harness="claude", builder_model="claude-opus-4-6")
    cases = [
        ({"routing": _DRAW_ROUTING}, ("claude", "codex", "gemini"), "routing.yml"),
        ({"routing": _DRAW_ROUTING, "factory": f_override}, ("codex",), "factory-override"),
        ({"factory": legacy}, ("claude",), "factory-fallback"),
    ]
    for kwargs, harnesses, source in cases:
        pool, got = slot_pool("build", **kwargs)
        assert (tuple(c.harness for c in pool), got) == (harnesses, source)
        assert slot_source("build", **kwargs) == got
        assert resolve_slot("build", **kwargs).harness == harnesses[0]
    assert slot_pool("build", routing=_DRAW_ROUTING, factory=f_override)[0] == (Candidate("codex", "gpt-5.4"),)
    pool, source = slot_pool("review", routing=_DRAW_ROUTING, budget="small")
    assert ([c.harness for c in pool], source) == (["codex", "claude", "gemini"], "routing.yml")


@pytest.mark.parametrize("picked", [True, False])
def test_a_gemini_built_ticket_records_its_review_draw_as_same_family(picked: bool) -> None:
    drawn = _gemini_draw("review", picked)
    slot = resolve_slot("review", routing=_DRAW_ROUTING, built_by=("gemini", "gemini-4-neon"), drawn=drawn)
    assert slot.harness == "codex"
    assert slot.draw == replace(drawn, picked=False, skipped_reason="same-family")


def test_a_guard_reason_outranks_same_family() -> None:
    drawn = _gemini_draw("review", False, "low-headroom")
    slot = resolve_slot("review", routing=_DRAW_ROUTING, built_by=("gemini", "gemini-4-neon"), drawn=drawn)
    assert slot.harness == "codex"
    assert slot.draw == drawn


@pytest.mark.parametrize("built_by", [("claude", "claude-opus-4-6"), ("codex", "gpt-5.4")])
def test_a_won_review_draw_gives_a_claude_or_codex_build_a_gemini_reviewer(built_by: tuple[str, str]) -> None:
    won = _gemini_draw("review", True)
    slot = resolve_slot("review", routing=_DRAW_ROUTING, built_by=built_by, drawn=won)
    assert (slot.harness, slot.family, slot.draw) == ("gemini", "google", won)


def test_a_won_draw_never_lets_gemini_review_a_gemini_build() -> None:
    with pytest.raises(RoutingError):
        resolve_slot(
            "review",
            routing=_DRAW_ROUTING,
            built_by=("gemini", "gemini-4-neon"),
            refused_harnesses=("codex", "claude", "cursor"),
            drawn=_gemini_draw("review", True),
        )


def _off(drawn: Draw, *harnesses: str) -> Draw:
    return replace(drawn, off=frozenset(harnesses))


def _as(harness: str, role: str, picked: bool, skipped_reason: str | None = None, **added) -> Draw:
    return replace(_gemini_draw(role, picked, skipped_reason), harness=harness, **added)


_GUARD_REASONS = [r for r in get_args(SkipReason) if r != "same-family"]
_CLAUDE_BUILT = ("claude", "claude-opus-5-5")
_CODEX_BUILT = ("codex", "gpt-6.2-astra")
_SHIPPED_POOLS = [
    *[(role, None, None) for role in ("build", "build:feature", "build:bug", "build:refactor", "build:perf")],
    ("build", "small", None),
    *[
        ("review", budget, built_by)
        for budget in (None, "small", "unlimited")
        for built_by in (_CLAUDE_BUILT, _CODEX_BUILT)
    ],
]


def _route(slot) -> tuple[str, str | None, str | None]:
    return (slot.harness, slot.model, slot.effort)


def _legacy_slot(drawn: Draw):
    legacy = replace(factory(ship="merge"), builder_harness="claude", reviewer_harness="codex")
    return resolve_slot("build", routing=None, factory=legacy, drawn=drawn)


def _slots_slot(drawn: Draw):
    f_override, _ = parse_factory_md(
        _factory_md("routing:\n  slots:\n    build:\n      - harness: claude\n      - harness: gemini\n")
    )
    return resolve_slot("build", routing=_DRAW_ROUTING, factory=f_override, drawn=drawn)


@pytest.mark.parametrize("resolve", [_slots_slot, _legacy_slot])
@pytest.mark.parametrize("picked", [True, False])
def test_off_never_reshapes_a_factory_md_pool(resolve, picked: bool) -> None:
    assert resolve(_off(_gemini_draw("build", picked), "claude")).harness == "claude"


@pytest.mark.parametrize(
    ("role", "routing", "built_by", "off", "harness"),
    [
        ("build", _DRAW_ROUTING, None, ("claude",), "codex"),
        ("review", _DRAW_ROUTING, _CLAUDE_BUILT, ("codex",), "gemini"),
        ("build:perf", _SHIPPED, None, ("codex",), "claude"),
    ],
)
def test_a_toggled_off_harness_leaves_the_routing_yml_pool(role, routing, built_by, off, harness) -> None:
    drawn = _off(_gemini_draw("review" if role == "review" else "build", False), *off)
    assert resolve_slot(role, routing=routing, built_by=built_by, drawn=drawn).harness == harness


@pytest.mark.parametrize(
    ("off", "refused"), [(("claude", "codex", "gemini"), ()), (("claude", "codex"), ("gemini",))]
)
def test_a_pool_emptied_by_off_fails_closed_naming_the_toggle(off, refused) -> None:
    with pytest.raises(RoutingError, match="toggled off: claude, codex"):
        resolve_slot(
            "build", routing=_DRAW_ROUTING, refused_harnesses=refused, drawn=_off(_gemini_draw("build", True), *off)
        )


@pytest.mark.parametrize(("role", "budget", "built_by"), _SHIPPED_POOLS)
@pytest.mark.parametrize("skipped_reason", [None, *_GUARD_REASONS])
def test_an_unpicked_defaults_draw_routes_like_no_draw_on_every_shipped_pool(
    role, budget, built_by, skipped_reason
) -> None:
    draw_role = "review" if role == "review" else "build"
    drawn = _gemini_draw(draw_role, False, skipped_reason)
    kwargs = {"routing": _SHIPPED, "budget": budget, "built_by": built_by}
    assert _route(resolve_slot(role, drawn=drawn, **kwargs)) == _route(resolve_slot(role, **kwargs))


@pytest.mark.parametrize("skipped_reason", _GUARD_REASONS)
def test_a_guard_skipped_versioned_draw_goes_to_the_back_of_the_pool(skipped_reason: str) -> None:
    drawn = _as("claude", "build", False, skipped_reason, shares_version=1)
    slot = resolve_slot("build", routing=_DRAW_ROUTING, drawn=drawn)
    assert (slot.harness, slot.draw) == ("codex", drawn)
    alone, _ = parse_routing_yml("budget: medium\nroles:\n  build:\n    - harness: claude\n")
    assert resolve_slot("build", routing=alone, drawn=drawn).harness == "claude"


@pytest.mark.parametrize(
    ("built_by", "drawn", "harness", "lost"),
    [
        (("gemini", "gemini-4-neon"), _gemini_draw("review", True), "codex", True),
        (_CLAUDE_BUILT, _gemini_draw("review", True), "gemini", False),
        (_CODEX_BUILT, _as("cursor", "review", True, model="gpt-5.4"), "claude", True),
        (("cursor", "claude-opus-4-6"), _as("claude", "review", True), "codex", True),
    ],
)
def test_a_review_draw_sharing_the_builder_family_by_its_model_is_lost(built_by, drawn, harness, lost) -> None:
    slot = resolve_slot("review", routing=_DRAW_ROUTING, built_by=built_by, drawn=drawn)
    assert slot.harness == harness
    assert slot.draw == (replace(drawn, picked=False, skipped_reason="same-family") if lost else drawn)


def test_a_picked_review_draw_fails_closed_when_every_other_family_is_refused() -> None:
    with pytest.raises(RoutingError):
        resolve_slot(
            "review",
            routing=_DRAW_ROUTING,
            built_by=_CLAUDE_BUILT,
            refused_harnesses=("codex", "gemini", "cursor"),
            drawn=_gemini_draw("review", True),
        )


def test_a_stored_draw_replays_the_same_route_after_the_live_table_changes() -> None:
    ticket = _sample_ticket()
    pool = _DRAW_ROUTING.roles["build"]
    guards = {"gemini": GuardFacts(usage_held=True)}
    stored = ShareTable(build=(BuildShare("gemini", 1.0),), build_off=frozenset({"codex"}), version=3)
    live = ShareTable(build=(BuildShare("claude", 0.6), BuildShare("gemini", 0.4)), version=4)
    drawn = draw("build", ticket, stored, pool, guards, shares=_DRAW_ROUTING.shares)
    assert drawn is not None
    replayed = parse_sample(json.loads(json.dumps(sample_json(Sample(build=drawn))))).build
    assert draw("build", ticket, live, pool, guards, shares=_DRAW_ROUTING.shares) != replayed
    swapped = replace(_DRAW_ROUTING, shares={"gemini": HarnessShares(build=0.9, review=0.9)})
    slots = [
        resolve_slot("build", routing=routing, refused_harnesses=("claude",), drawn=replayed)
        for routing in (_DRAW_ROUTING, swapped)
    ]
    assert [(_route(s), s.draw) for s in slots] == [(("gemini", None, None), replayed)] * 2


def _sample_ticket(**facts) -> TicketFacts:
    return replace(_ticket(1852, plan_first=True, touches=("a", "b", "a"), ticket_type="feature"), **facts)


def _sample(*roles: str) -> Sample:
    ticket = _sample_ticket()
    build = _gemini("build", ticket, _SHARES)
    review = _gemini("review", ticket, _SHARES, build=build)
    return Sample(**{role: {"build": build, "review": review}[role] for role in roles})


@pytest.mark.parametrize("roles", [("build", "review"), ("build",), ("review",)])
def test_a_sample_survives_serialize_and_parse(roles: tuple[str, ...]) -> None:
    sample = _sample(*roles)
    assert parse_sample(sample_json(sample)) == sample
    assert parse_sample(json.loads(json.dumps(sample_json(sample)))) == sample


def test_a_saved_default_share_draw_replays_default_guard_fallback():
    sample = _sample("build")
    inherited = replace(sample.build, harness="claude", picked=False, skipped_reason="low-headroom",
                        shares_version=3, shares_defaults=True)
    sample = Sample(build=inherited)
    stored = sample_json(sample)
    assert stored["build"]["shares_version"] == 3
    replay = parse_sample(json.loads(json.dumps(stored)))
    assert replay == sample
    assert resolve_slot("build", routing=_DRAW_ROUTING, drawn=replay.build).harness == "claude"


def test_a_same_family_review_draw_survives_the_round_trip() -> None:
    sample = _sample("build", "review")
    sample = replace(sample, review=replace(sample.review, picked=False, skipped_reason="same-family"))
    assert parse_sample(json.loads(json.dumps(sample_json(sample)))) == sample


@pytest.mark.parametrize(
    "added",
    [
        {},
        {"model": "gemini-4-neon"},
        {"model": "gpt-6.2-sol", "shares_version": 7, "off": frozenset({"cursor", "claude"})},
    ],
)
def test_model_shares_version_and_off_survive_the_round_trip(added: dict) -> None:
    sample = _sample("build", "review")
    sample = Sample(build=replace(sample.build, **added), review=replace(sample.review, **added))
    assert parse_sample(json.loads(json.dumps(sample_json(sample)))) == sample


def test_a_draw_serializes_its_defaults_and_a_sorted_off_list() -> None:
    sample = _sample("build", "review")
    raw = sample_json(replace(sample, review=replace(sample.review, off=frozenset({"cursor", "claude"}))))
    assert (raw["build"]["model"], raw["build"]["shares_version"], raw["build"]["off"]) == (None, "defaults", [])
    assert raw["review"]["off"] == ["claude", "cursor"]


def test_a_stored_entry_without_the_new_keys_parses_as_the_defaults_with_nobody_off() -> None:
    stored = {
        "build": {
            "chance": 0.25, "draw": 0.8345010838285246,
            "hardness": {"plan_first": False, "risk": "high", "touches": 0, "type": None, "weight": 1.25},
            "harness": "gemini", "picked": False, "role": "build", "seed": "maxharris1/factory#1955:build",
            "share": 0.25, "skipped_reason": None,
        },
        "review": {
            "chance": 0.3333333333333333, "draw": 0.6380682478124085, "harness": "gemini", "picked": False,
            "role": "review", "seed": "maxharris1/factory#1955:review", "share": 0.25, "skipped_reason": None,
        },
    }
    sample = parse_sample(stored)
    assert sample is not None
    for d in (sample.build, sample.review):
        assert (d.model, d.shares_version, d.off) == (None, "defaults", frozenset())
    assert parse_sample(json.loads(json.dumps(sample_json(sample)))) == sample


def test_sample_entries_carry_exactly_the_draw_fields_and_build_hardness() -> None:
    raw = sample_json(_sample("build", "review"))
    fields = {
        "role", "harness", "seed", "draw", "share", "chance", "picked", "skipped_reason",
        "model", "shares_version", "off", "landed",
    }
    assert set(raw) == {"build", "review"}
    assert set(raw["review"]) == fields
    assert set(raw["build"]) == fields | {"hardness"}
    assert raw["build"]["hardness"] == {
        "risk": "high",
        "plan_first": True,
        "touches": 2,
        "type": "feature",
        "weight": _sample_ticket().weight,
    }


def test_only_a_build_draw_carries_hardness() -> None:
    ticket = _sample_ticket()
    assert _gemini("review", ticket, _SHARES).hardness is None
    assert _gemini("build", ticket, _SHARES).hardness.touches == 2


def _valid_raw() -> dict:
    return json.loads(json.dumps(sample_json(_sample("build", "review"))))


def _mutated(path: tuple[str, ...], value: object = ..., drop: bool = False) -> dict:
    raw = _valid_raw()
    node = raw
    for key in path[:-1]:
        node = node[key]
    if drop:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return raw


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        "build",
        {},
        _mutated(("extra",), {}),
        _mutated(("build",), []),
        _mutated(("review", "seed"), drop=True),
        _mutated(("build", "role"), "review"),
        _mutated(("review", "harness"), 7),
        _mutated(("review", "seed"), None),
        _mutated(("review", "draw"), True),
        _mutated(("review", "draw"), "0.5"),
        _mutated(("review", "share"), 10**400),
        _mutated(("review", "chance"), float("nan")),
        _mutated(("review", "chance"), float("inf")),
        _mutated(("review", "picked"), 1),
        _mutated(("review", "skipped_reason"), "tired"),
        _mutated(("review", "skipped_reason"), ["refused"]),
        _mutated(("build", "hardness"), drop=True),
        _mutated(("build", "hardness"), None),
        _mutated(("build", "hardness", "touches"), -1),
        _mutated(("build", "hardness", "touches"), True),
        _mutated(("build", "hardness", "touches"), 2.0),
        _mutated(("build", "hardness", "risk"), 3),
        _mutated(("build", "hardness", "plan_first"), "yes"),
        _mutated(("build", "hardness", "type"), drop=True),
        _mutated(("build", "hardness", "weight"), False),
        _mutated(("build", "hardness", "weight"), float("nan")),
        _mutated(("review", "model"), 7),
        _mutated(("review", "model"), ["gpt-6.2-sol"]),
        _mutated(("review", "shares_version"), None),
        _mutated(("review", "shares_version"), "v2"),
        _mutated(("review", "shares_version"), 0),
        _mutated(("review", "shares_version"), -1),
        _mutated(("review", "shares_version"), True),
        _mutated(("review", "shares_version"), 2.0),
        _mutated(("build", "off"), None),
        _mutated(("build", "off"), "claude"),
        _mutated(("build", "off"), {"claude": True}),
        _mutated(("build", "off"), [""]),
        _mutated(("build", "off"), ["claude", ""]),
        _mutated(("build", "off"), ["claude", 7]),
    ],
)
def test_a_malformed_sample_parses_to_none(raw: object) -> None:
    assert parse_sample(raw) is None


def test_extra_keys_inside_an_entry_are_ignored() -> None:
    raw = _mutated(("review", "note"), "x")
    assert parse_sample(raw) == _sample("build", "review")


def test_the_worst_case_sample_fits_inline_in_job_detail() -> None:
    longest: SkipReason = max(get_args(SkipReason), key=len)
    ticket = TicketFacts(
        repo="o" * 39 + "/" + "r" * 100,
        ticket=9_999_999,
        risk="medium",
        plan_first=True,
        touches=tuple(f"lib/file_{n}.py" for n in range(40)),
        ticket_type="refactoring",
    )
    shares = HarnessShares(build=0.3333333333333333, review=0.2777777777777778)
    routing = central_routing()
    pools = [*routing.roles.values(), *(p for o in routing.budget_overrides.values() for p in o.values())]
    model = max((c.model or "" for pool in pools if pool != "inherit" for c in pool), key=len)
    added = {"model": model, "shares_version": 9_999_999, "off": frozenset(KNOWN_HARNESSES)}
    build = replace(_gemini("build", ticket, shares), picked=False, skipped_reason=longest, **added)
    review = replace(_gemini("review", ticket, shares, build=build), picked=False, skipped_reason=longest, **added)
    raw = sample_json(Sample(build=build, review=review))
    assert dict(job_detail._key_sizes({"sample": raw}))["sample"] < job_detail.INLINE_LIMIT


@pytest.mark.parametrize(("reason", "harness"), [("signed-out", "codex"), ("low-headroom", "claude")])
def test_a_hard_skipped_drawn_harness_is_passed_over_and_a_soft_skip_is_not(reason: str, harness: str) -> None:
    drawn = replace(_gemini_draw("build", False, reason), harness="claude")
    slot = resolve_slot("build", routing=_DRAW_ROUTING, drawn=drawn)
    assert (slot.harness, slot.draw) == (harness, drawn)


@pytest.mark.parametrize("reason", ["signed-out", "usage-held"])
def test_a_transiently_skipped_drawn_harness_stays_the_last_fallback(reason: str) -> None:
    skipped = _gemini_draw("review", False, reason)

    def review(*refused: str) -> tuple[str, Draw | None]:
        slot = resolve_slot(
            "review", routing=central_routing(), built_by=("claude", None), refused_harnesses=refused, drawn=skipped
        )
        return slot.harness, slot.draw

    assert review("codex") == ("cursor", skipped)
    assert review("codex", "cursor") == ("gemini", skipped)
    claude = replace(skipped, role="build", harness="claude")
    build = resolve_slot("build", routing=_DRAW_ROUTING, refused_harnesses={"codex", "gemini"}, drawn=claude)
    assert build.harness == "claude"


@pytest.mark.parametrize("reason", ["refused", "signed-out", "usage-held"])
def test_a_skipped_draw_never_reorders_a_factory_md_pool(reason: str) -> None:
    pinned, findings = parse_factory_md(_factory_md("routing:\n  slots:\n    build:\n      - harness: claude\n"))
    assert pinned is not None and findings == []
    legacy = replace(factory(ship="merge"), builder_harness="claude", reviewer_harness="codex")
    skipped = replace(_gemini_draw("build", False, reason), harness="claude")
    override = resolve_slot("build", routing=central_routing(), factory=pinned, drawn=skipped)
    fallback = resolve_slot("build", routing=None, factory=legacy, drawn=skipped)
    assert (override.harness, override.source) == ("claude", "factory-override")
    assert (fallback.harness, fallback.source) == ("claude", "factory-fallback")


def test_fallback_ranks_healthy_positive_share_ahead_of_zero_share_and_deprioritized() -> None:
    # claude builds; review pool order is codex (openai), claude (excluded), gemini (google), cursor (openai).
    # codex is 0%-share + deprioritized (usage-held), cursor is 0%-share, gemini is positive-share.
    slot = resolve_slot(
        "review",
        routing=_DRAW_ROUTING,
        built_by=("claude", None),
        zero_share_harnesses={"codex", "cursor"},
        deprioritized_harnesses={"codex"},
    )
    assert slot.harness == "gemini"
    # If gemini is ALSO deprioritized, healthy 0%-share cursor beats deprioritized codex/gemini.
    fallback = resolve_slot(
        "review",
        routing=_DRAW_ROUTING,
        built_by=("claude", None),
        zero_share_harnesses={"codex", "cursor"},
        deprioritized_harnesses={"codex", "gemini"},
    )
    assert fallback.harness == "cursor"
    # If every candidate is deprioritized, it still falls back instead of failing closed.
    last_resort = resolve_slot(
        "review",
        routing=_DRAW_ROUTING,
        built_by=("claude", None),
        zero_share_harnesses={"codex", "cursor"},
        deprioritized_harnesses={"codex", "gemini", "cursor"},
    )
    assert last_resort.harness == "codex"


SHIPPED_ROUTING = "roles:\n  build: [{harness: codex}]\n"
NEWER_ROUTING = SHIPPED_ROUTING + "  plan:bogus: [{harness: claude}]\n"
PAUSE_AT_BRANCH_UPDATE = """#!/bin/sh
if [ "$1" = prepared ] && grep -q refs/heads/; then
  touch paused
  while [ ! -f go ]; do sleep 0.02; done
fi
exit 0
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit_routing(root: Path, text: str) -> str:
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "routing.yml").write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "routing")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def loaded_at_shipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """A checkout at the shipped commit, a newer commit with a table the running
    validator rejects, and a process that loaded the shipped commit."""
    _git(tmp_path, "init", "-q", "-b", "main")
    shipped = _commit_routing(tmp_path, SHIPPED_ROUTING)
    newer = _commit_routing(tmp_path, NEWER_ROUTING)
    _git(tmp_path, "reset", "-q", "--hard", shipped)
    monkeypatch.setattr(role_router, "ROOT", tmp_path)
    monkeypatch.setattr(role_router, "STARTED_SHA", shipped)
    monkeypatch.setattr(role_router, "_PAIRED", True, raising=False)
    monkeypatch.setattr(role_router, "_snapshot", SHIPPED_ROUTING, raising=False)
    return shipped, newer


def _self_deploy(root: Path, old: str, new: str) -> None:
    git = self_deploy.Git(root, {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"})
    outcome, _ = self_deploy._apply(
        git, root / "state", [], [], {}, old, new, environ={}, webhook=Webhook(), now=0.0,
        install=lambda *a: 0, clock=lambda: 0.0, started=0.0, homes=[],
    )
    assert outcome.kind == self_deploy.DEPLOYED, outcome


def test_central_routing_stays_paired_with_the_loaded_validator_during_self_deploy(
    loaded_at_shipped: tuple[str, str], tmp_path: Path,
) -> None:
    shipped, newer = loaded_at_shipped
    hook = tmp_path / ".git" / "hooks" / "reference-transaction"
    hook.write_text(PAUSE_AT_BRANCH_UPDATE, encoding="utf-8")
    hook.chmod(0o755)
    deploy = threading.Thread(target=_self_deploy, args=(tmp_path, shipped, newer))
    deploy.start()
    try:
        for _ in range(500):
            if (tmp_path / "paused").exists():
                break
            time.sleep(0.01)
        assert (tmp_path / "config" / "routing.yml").read_text(encoding="utf-8") == NEWER_ROUTING
        assert checkout_sha(tmp_path) == shipped
        seen: list[object] = []
        reader = threading.Thread(target=lambda: seen.append(_routing_or_error()))
        reader.start()
        reader.join(0.3)
        assert seen == [], "routing read the checkout while self-deploy was moving it"
    finally:
        (tmp_path / "go").touch()
        deploy.join(10)
    reader.join(10)
    assert checkout_sha(tmp_path) == newer
    assert seen == [{"build"}]
    assert set(central_routing().roles) == {"build"}


def _routing_or_error() -> object:
    try:
        return set(central_routing().roles)
    except RoutingError as exc:
        return exc


def test_central_routing_keeps_the_loaded_table_when_git_cannot_read_it(
    loaded_at_shipped: tuple[str, str], tmp_path: Path,
) -> None:
    shipped, newer = loaded_at_shipped
    _git(tmp_path, "merge", "-q", "--ff-only", newer)
    objects = tmp_path / ".git" / "objects"
    objects.chmod(0)
    try:
        assert set(central_routing().roles) == {"build"}
    finally:
        objects.chmod(0o755)


def test_central_routing_after_restart_validates_the_new_table(
    loaded_at_shipped: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, newer = loaded_at_shipped
    _git(tmp_path, "merge", "-q", "--ff-only", newer)
    monkeypatch.setattr(role_router, "STARTED_SHA", newer)
    with pytest.raises(RoutingError, match="plan:bogus"):
        central_routing()


def test_central_routing_without_a_deploy_reads_the_working_tree(
    loaded_at_shipped: tuple[str, str], tmp_path: Path,
) -> None:
    (tmp_path / "config" / "routing.yml").write_text(
        SHIPPED_ROUTING + "  review: [{harness: claude}]\n", encoding="utf-8"
    )
    assert set(central_routing().roles) == {"build", "review"}


IMPORT_ACROSS_A_DEPLOY = """
import subprocess, sys

def trace(frame, event, arg):
    if event == "call" and frame.f_code.co_filename.endswith("role_router.py") \\
            and frame.f_code.co_name == "<module>":
        sys.settrace(None)
        subprocess.run(["git", "merge", "-q", "--ff-only", sys.argv[1]], check=True)
    return None

sys.settrace(trace)
import lib.cli
from lib import health, role_router
sys.settrace(None)
try:
    role_router.central_routing()
    print("routed")
except role_router.RoutingError as exc:
    print("deferred" if "restart" in str(exc) else "rejected")
print(health.LOADED_VERSION, health._stale(health.POLLER, health.LOADED_VERSION,
                                           health.factory_version()))
"""


def test_a_process_that_imports_across_a_deploy_defers_routing_and_reports_stale(
    tmp_path: Path,
) -> None:
    shutil.copytree(ROOT / "lib", tmp_path / "lib",
                    ignore=shutil.ignore_patterns("__pycache__"))
    _git(tmp_path, "init", "-q", "-b", "main")
    shipped = _commit_routing(tmp_path, SHIPPED_ROUTING)
    router = tmp_path / "lib" / "role_router.py"
    router.write_text(router.read_text(encoding="utf-8").replace(
        'PLAN_ROLES = ("plan", "plan:light")', 'PLAN_ROLES = ("plan", "plan:light", "plan:bogus")'
    ), encoding="utf-8")
    newer = _commit_routing(tmp_path, NEWER_ROUTING)
    _git(tmp_path, "reset", "-q", "--hard", shipped)
    run = subprocess.run(
        [sys.executable, "-B", "-c", IMPORT_ACROSS_A_DEPLOY, newer], cwd=tmp_path,
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    assert run.returncode == 0, run.stderr
    assert checkout_sha(tmp_path) == newer
    assert run.stdout.split() == ["deferred", shipped[:12], "True"]


def _lock(root: Path) -> Path:
    lock = root / ".git" / "orch-checkout.lock"
    lock.touch()
    return lock


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_self_deploy_refuses_to_move_the_checkout_without_its_lock(
    loaded_at_shipped: tuple[str, str], tmp_path: Path,
) -> None:
    shipped, newer = loaded_at_shipped
    lock = _lock(tmp_path)
    lock.chmod(0)
    try:
        git = self_deploy.Git(tmp_path, {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"})
        outcome, _ = self_deploy._apply(
            git, tmp_path / "state", [], [], {}, shipped, newer, environ={}, webhook=Webhook(),
            now=0.0, install=lambda *a: 0, clock=lambda: 0.0, started=0.0, homes=[],
        )
    finally:
        lock.chmod(0o644)
    assert outcome.kind == self_deploy.REFUSED, outcome
    assert checkout_sha(tmp_path) == shipped
    assert (tmp_path / "config" / "routing.yml").read_text(encoding="utf-8") == SHIPPED_ROUTING


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_central_routing_keeps_the_loaded_table_when_it_cannot_synchronize(
    loaded_at_shipped: tuple[str, str], tmp_path: Path,
) -> None:
    shipped, _ = loaded_at_shipped
    lock = _lock(tmp_path)
    lock.chmod(0)
    try:
        (tmp_path / "config" / "routing.yml").write_text(NEWER_ROUTING, encoding="utf-8")
        assert checkout_sha(tmp_path) == shipped
        assert set(central_routing().roles) == {"build"}
    finally:
        lock.chmod(0o644)


def test_central_routing_synchronizes_through_a_read_only_lock(
    loaded_at_shipped: tuple[str, str], tmp_path: Path,
) -> None:
    lock = _lock(tmp_path)
    lock.chmod(0o444)
    (tmp_path / "config" / "routing.yml").write_text(
        SHIPPED_ROUTING + "  review: [{harness: claude}]\n", encoding="utf-8"
    )
    assert set(central_routing().roles) == {"build", "review"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_an_unreadable_routing_file_fails_only_the_routing_call(tmp_path: Path) -> None:
    for tree in ("lib", "bin"):
        shutil.copytree(ROOT / tree, tmp_path / tree, ignore=shutil.ignore_patterns("__pycache__"))
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit_routing(tmp_path, SHIPPED_ROUTING)
    routing = tmp_path / "config" / "routing.yml"
    routing.chmod(0)
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        status = subprocess.run(
            [sys.executable, "-B", str(tmp_path / "bin" / "orch"), "status", "--help"],
            cwd=tmp_path, capture_output=True, text=True, timeout=120, env=env,
        )
        route = subprocess.run(
            [sys.executable, "-B", "-c", "from lib import role_router; role_router.central_routing()"],
            cwd=tmp_path, capture_output=True, text=True, timeout=120, env=env,
        )
    finally:
        routing.chmod(0o644)
    assert status.returncode == 0, status.stderr
    assert "usage" in status.stdout
    assert route.returncode != 0
    assert "PermissionError" in route.stderr


def test_routing_pairs_once_the_checkout_lock_returns_on_the_loaded_commit(
    loaded_at_shipped: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(role_router, "_PAIRED", False)
    monkeypatch.setattr(role_router, "_snapshot", None)
    _lock(tmp_path)
    assert routing_paired()
    assert set(central_routing().roles) == {"build"}


def test_routing_stays_deferred_when_the_lock_returns_after_a_deploy(
    loaded_at_shipped: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _, newer = loaded_at_shipped
    monkeypatch.setattr(role_router, "_PAIRED", False)
    monkeypatch.setattr(role_router, "_snapshot", None)
    _lock(tmp_path)
    _git(tmp_path, "merge", "-q", "--ff-only", newer)
    with pytest.raises(RoutingDeferred):
        central_routing()
    assert not routing_paired()


LOCK_RETURNS_AFTER_IMPORT = """
import os, sys
import lib.cli
from lib import role_router
print(role_router.routing_paired())
os.chmod(sys.argv[1], 0o644)
print(role_router.routing_paired(), sorted(role_router.central_routing().roles))
"""


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_a_process_denied_the_lock_during_import_pairs_when_it_returns(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "lib", tmp_path / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit_routing(tmp_path, SHIPPED_ROUTING)
    lock = _lock(tmp_path)
    lock.chmod(0)
    try:
        run = subprocess.run(
            [sys.executable, "-B", "-c", LOCK_RETURNS_AFTER_IMPORT, str(lock)], cwd=tmp_path,
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONPATH": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"},
        )
    finally:
        lock.chmod(0o644)
    assert run.returncode == 0, run.stderr
    assert run.stdout.split() == ["False", "True", "['build']"]


UNKNOWN_SHA_ACROSS_A_DEPLOY = """
import os, subprocess, sys
import lib.cli
from lib import role_router
from lib.checkout_sha import deploy_lock
lock, ref, newer = sys.argv[1:]
print(role_router.STARTED_SHA, role_router.routing_paired())
os.chmod(lock, 0o644)
os.chmod(ref, 0o644)
with deploy_lock(role_router.ROOT):
    subprocess.run(["git", "merge", "-q", "--ff-only", newer], check=True)
    os.chmod(ref, 0)
try:
    print(role_router.routing_paired())
finally:
    os.chmod(ref, 0o644)
"""


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_a_retry_never_pairs_routing_when_the_loaded_commit_is_unknown(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "lib", tmp_path / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    _git(tmp_path, "init", "-q", "-b", "main")
    shipped = _commit_routing(tmp_path, SHIPPED_ROUTING)
    newer = _commit_routing(tmp_path, SHIPPED_ROUTING + "  review: [{harness: claude}]\n")
    _git(tmp_path, "reset", "-q", "--hard", shipped)
    lock, ref = _lock(tmp_path), tmp_path / ".git" / "refs" / "heads" / "main"
    lock.chmod(0)
    ref.chmod(0)
    try:
        run = subprocess.run(
            [sys.executable, "-B", "-c", UNKNOWN_SHA_ACROSS_A_DEPLOY, str(lock), str(ref), newer],
            cwd=tmp_path, capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONPATH": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"},
        )
    finally:
        lock.chmod(0o644)
        ref.chmod(0o644)
    assert run.returncode == 0, run.stderr
    assert run.stdout.split() == ["None", "False", "False"]


def test_routing_never_pairs_on_an_unknown_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(role_router, "STARTED_SHA", None)
    monkeypatch.setattr(role_router, "_PAIRED", False)
    monkeypatch.setattr(role_router, "_snapshot", None)
    monkeypatch.setattr(role_router, "synchronized", lambda read, _root: (None, read()))
    assert not routing_paired()
    with pytest.raises(RoutingDeferred):
        central_routing()


def test_paired_routing_keeps_its_snapshot_when_the_commit_is_unknown(
    loaded_at_shipped: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(role_router, "STARTED_SHA", None)
    (tmp_path / "config" / "routing.yml").write_text(
        SHIPPED_ROUTING + "  review: [{harness: claude}]\n", encoding="utf-8"
    )
    monkeypatch.setattr(role_router, "synchronized", lambda read, _root: (None, read()))
    assert set(central_routing().roles) == {"build"}


_HELD_CONTROL, _ = parse_routing_yml(
    "budget: medium\n"
    "roles:\n"
    "  build:\n"
    "    - harness: claude\n"
    "    - harness: codex\n"
    "  review:\n"
    "    - harness: codex\n"
    "    - harness: claude\n"
    "    - harness: cursor\n"
    "      model: grok-4.7\n"
    "    - harness: gemini\n"
)
_CONTROL_POOL = _HELD_CONTROL.roles["review"]
_CONTROL_FAMILY = {c.harness: family_for(c.harness, c.model)[0] for c in _CONTROL_POOL}
_CONTROL_HELD = {"codex": GuardFacts(usage_held=True), "gemini": GuardFacts(usage_held=True)}


def _control_table(codex: float, claude: float, gemini: float, cursor: float, **off) -> ShareTable:
    review = (ReviewShare("codex", codex), ReviewShare("claude", claude), ReviewShare("cursor", cursor),
              ReviewShare("gemini", gemini))
    return ShareTable(review=review, version=1, **off)


def _control_draw(table: ShareTable, ticket: int, guards, builder_family: str = "anthropic") -> Draw:
    drawn = draw("review", _ticket(ticket), table, _CONTROL_POOL, guards, shares={},
                 build_pool=_HELD_CONTROL.roles["build"], builder_family=builder_family)
    assert drawn is not None
    return drawn


def _pool_order(drawn: Draw, built_by, refused=(), zero_share=(), deprioritized=()) -> list[str]:
    order: list[str] = []
    while True:
        try:
            slot = resolve_slot("review", routing=_HELD_CONTROL, built_by=built_by,
                                refused_harnesses=(*refused, *order), drawn=drawn,
                                zero_share_harnesses=zero_share, deprioritized_harnesses=deprioritized)
        except RoutingError:
            return order
        order.append(slot.harness)


_PARITY_CASES = {
    "healthy": ({}, {}, ()),
    "held": (_CONTROL_HELD, {}, ()),
    "disabled": ({}, {"review_off": frozenset({"gemini"})}, ()),
    "fallback": ({h: GuardFacts(usage_held=True) for h in ("codex", "gemini", "cursor")}, {}, ("cursor",)),
}
_PARITY_EXPECTED = {
    ('claude', 1, 'disabled'): (('cursor',), 'cursor', True, None, ('cursor', 'codex'), '20e62fd2b6249ac9'),
    ('claude', 1, 'fallback'): (('cursor',), 'cursor', False, 'usage-held', ('codex', 'gemini'), '8dcd6f0bba7cb7c0'),
    ('claude', 1, 'healthy'): (('cursor',), 'cursor', True, None, ('cursor', 'codex', 'gemini'), '2a6c53432744d398'),
    ('claude', 1, 'held'): (('cursor',), 'cursor', True, None, ('cursor', 'codex', 'gemini'), '2a6c53432744d398'),
    ('claude', 2, 'disabled'): (('gemini',), 'gemini', False, None, ('codex', 'cursor'), 'b623b4d53b58830e'),
    ('claude', 2, 'fallback'): (('gemini',), 'gemini', False, 'usage-held', ('codex', 'gemini'), 'f15778d1fd08a25f'),
    ('claude', 2, 'healthy'): (('gemini',), 'gemini', False, None, ('codex', 'cursor', 'gemini'), '6f55d7fdf6598f6d'),
    ('claude', 2, 'held'):
        (('gemini',), 'gemini', False, 'usage-held', ('cursor', 'codex', 'gemini'), 'f15778d1fd08a25f'),
    ('claude', 3, 'disabled'): (('codex',), 'codex', True, None, ('codex', 'cursor'), '2921dff678f0ff32'),
    ('claude', 3, 'fallback'): (('codex',), 'codex', False, 'usage-held', ('codex', 'gemini'), '366c2be4b8fbb6d3'),
    ('claude', 3, 'healthy'): (('codex',), 'codex', True, None, ('codex', 'cursor', 'gemini'), 'e192501d713a21ff'),
    ('claude', 3, 'held'):
        (('codex',), 'codex', False, 'usage-held', ('cursor', 'codex', 'gemini'), '366c2be4b8fbb6d3'),
    ('codex', 1, 'disabled'): (('gemini',), 'gemini', True, None, ('claude', 'cursor'), '58210a04732960ef'),
    ('codex', 1, 'fallback'): (('gemini',), 'gemini', False, 'usage-held', ('claude', 'gemini'), '82541a0576bb25ab'),
    ('codex', 1, 'healthy'): (('gemini',), 'gemini', True, None, ('gemini', 'claude', 'cursor'), 'be62a971e0313494'),
    ('codex', 1, 'held'):
        (('gemini',), 'gemini', False, 'usage-held', ('claude', 'cursor', 'gemini'), '82541a0576bb25ab'),
    ('codex', 2, 'disabled'): (('gemini',), 'gemini', False, None, ('claude', 'cursor'), 'b623b4d53b58830e'),
    ('codex', 2, 'fallback'): (('gemini',), 'gemini', False, 'usage-held', ('claude', 'gemini'), 'f15778d1fd08a25f'),
    ('codex', 2, 'healthy'): (('gemini',), 'gemini', False, None, ('claude', 'cursor', 'gemini'), '6f55d7fdf6598f6d'),
    ('codex', 2, 'held'):
        (('gemini',), 'gemini', False, 'usage-held', ('claude', 'cursor', 'gemini'), 'f15778d1fd08a25f'),
    ('codex', 3, 'disabled'): (('claude',), 'claude', True, None, ('claude', 'cursor'), 'e36638781f440a3f'),
    ('codex', 3, 'fallback'): (('claude',), 'claude', True, None, ('claude', 'gemini'), '3116eabc5d7f2691'),
    ('codex', 3, 'healthy'): (('claude',), 'claude', True, None, ('claude', 'cursor', 'gemini'), '3116eabc5d7f2691'),
    ('codex', 3, 'held'): (('claude',), 'claude', True, None, ('claude', 'cursor', 'gemini'), '3116eabc5d7f2691'),
}


def test_landed_leaves_reviewers_guard_calls_and_pool_order_unchanged() -> None:
    rows = {}
    for built_by in (_CLAUDE_BUILT, _CODEX_BUILT):
        builder_family = family_for(*built_by)[0]
        for ticket in (1, 2, 3):
            for case, (guards, off, refused) in _PARITY_CASES.items():
                asked: list[str] = []

                def lookup(harness: str) -> GuardFacts:
                    asked.append(harness)
                    return guards.get(harness, GuardFacts())

                drawn = _control_draw(_control_table(0.4, 0.3, 0.2, 0.1, **off), ticket, lookup, builder_family)
                stored = sample_json(Sample(review=drawn))["review"]
                stored.pop("landed", None)
                held = frozenset(guards) - {drawn.harness}
                order = _pool_order(drawn, built_by, refused, deprioritized=held)
                assert builder_family not in {_CONTROL_FAMILY[h] for h in order}
                digest = hashlib.sha256(json.dumps(stored, sort_keys=True).encode()).hexdigest()[:16]
                rows[(built_by[0], ticket, case)] = (tuple(asked), drawn.harness, drawn.picked,
                                                     drawn.skipped_reason, tuple(order), digest)
    assert rows == _PARITY_EXPECTED


_CONTROL_RUNS = ((0.65, 0.35, 0.0, 0.0), (0.55, 0.35, 0.10, 0.0), (0.65, 0.25, 0.10, 0.0))
_CONTROL_TICKET = 73


def test_a_review_draw_past_every_interval_is_missed_not_skipped_for_usage() -> None:
    runs = [_control_draw(_control_table(*shares), _CONTROL_TICKET, _CONTROL_HELD) for shares in _CONTROL_RUNS]
    assert all(0.65 <= d.draw < 0.75 for d in runs)
    assert [(d.landed, d.harness, d.picked, d.skipped_reason) for d in runs] == [
        (False, "gemini", False, "usage-held"),
        (False, "gemini", False, "usage-held"),
        (True, "gemini", False, "usage-held"),
    ]
    for drawn in runs:
        stored = parse_sample(json.loads(json.dumps(sample_json(Sample(review=drawn)))))
        assert stored == Sample(review=drawn)
        slot = resolve_slot("review", routing=_HELD_CONTROL, built_by=_CLAUDE_BUILT, drawn=stored.review,
                            zero_share_harnesses={"cursor"}, deprioritized_harnesses={"codex"})
        assert (slot.harness, slot.draw) == ("cursor", drawn)


@pytest.mark.parametrize(
    ("value", "harness", "landed"),
    [
        (0.0, "codex", True),
        (0.39, "codex", True),
        (0.4, "cursor", True),
        (0.69, "cursor", True),
        (0.7, "gemini", True),
        (0.89, "gemini", True),
        (0.9, "gemini", False),
        (0.99, "gemini", False),
        (1.0, "gemini", False),
    ],
)
def test_the_landing_walk_lands_inside_and_misses_at_or_past_the_edge(value, harness, landed) -> None:
    entries = (ReviewShare("claude", 0.0), ReviewShare("codex", 0.4), ReviewShare("cursor", 0.3),
               ReviewShare("gemini", 0.2))
    chances = {e.harness: e.share for e in entries}
    entry, hit = role_router._land(entries, chances, value)
    assert (entry.harness, hit) == (harness, landed)


@pytest.mark.parametrize("ticket", [_CONTROL_TICKET, 1, 2, 3])
def test_a_same_family_review_draw_keeps_whether_it_landed(ticket: int) -> None:
    table = ShareTable(review=(ReviewShare("claude", 0.5),), version=1)
    landed = _control_draw(table, ticket, {}).draw < 0.5
    same = _control_draw(table, ticket, {}, builder_family="anthropic")
    assert (same.landed, same.picked, same.skipped_reason) == (landed, False, "same-family")
    unaware = _control_draw(table, ticket, {}, builder_family=None)
    replay = resolve_slot("review", routing=_HELD_CONTROL, built_by=_CLAUDE_BUILT, drawn=unaware).draw
    assert (replay.landed, replay.picked, replay.skipped_reason) == (landed, False, "same-family")


def test_landed_survives_the_stored_retry_round_trip_and_old_samples_reserialize_unchanged() -> None:
    for drawn in (_control_draw(_control_table(*shares), _CONTROL_TICKET, _CONTROL_HELD) for shares in _CONTROL_RUNS):
        raw = sample_json(Sample(review=drawn))
        assert raw["review"]["landed"] is drawn.landed
        assert sample_json(parse_sample(json.loads(json.dumps(raw)))) == raw
    old = _valid_raw()
    for entry in old.values():
        del entry["landed"]
    assert json.dumps(sample_json(parse_sample(old)), sort_keys=True) == json.dumps(old, sort_keys=True)
    for bad in ("true", 1, None):
        assert parse_sample(_mutated(("review", "landed"), bad)) is None
