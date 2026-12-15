import builtins
import html
import json
import os
import re
from pathlib import Path

import pytest

from lib import dashboard, exposure
from lib.dashboard import render_page, render_static_assets
from lib.dashboard_pages import accounts
from lib.dispatch.qa import _arms
from lib.factory_md import parse_factory_md
from lib.role_router import (
    BUDGETS, BUILD_ROLES, KNOWN_HARNESSES, ROLE_SLOTS, ROUTING_PATH, WAITER_BOTS, RepoRouting, RoutingError,
    central_routing, parse_routing_yml, resolve_slot, role_matrix, routing_argv_for_detail,
)
from lib.pstack_pin import ROOT
from lib.wait import OWNING_BOTS
from tests.test_dashboard import snapshot_for
from tests.dashboard_test_support import POLL_HARNESS, _inner, _run_page, needs_node, run_harness

ROUTING = """\
budget: medium
roles:
  build:
    - harness: claude
      model: claude-opus-4-6
      effort: max
    - harness: codex
      model: gpt-5.4
      effort: low
    - harness: gemini
      model: gemini-2.5-pro
  review:
    - harness: codex
      model: gpt-5.4
      effort: high
  plan:
    - harness: claude
      model: claude-sonnet-4-6
  plan:light:
    - harness: claude
      model: claude-sonnet-4-6
      effort: medium
  qa: inherit
budget_overrides:
  small:
    build:
      - harness: claude
        model: claude-sonnet-4-6
        effort: high
    review: inherit
"""


CLAUDE_WAITER = ("claude", "-p", "--effort", "medium")
GEMINI_WAITER = ("agy", "--yolo")
WRAPPED_WAITER = ("env", "FOO=1", "claude", "-p", "--model", "claude-haiku-4-5")


def _matrix(tmp_path: Path, text: str = ROUTING, waiters: dict | None = None, repos: dict | None = None) -> dict:
    path = tmp_path / "routing.yml"
    path.write_text(text, encoding="utf-8")
    return role_matrix(path, waiters, repos)


UNSEEN = {"model": None, "model_source": "unknown", "effort": None, "effort_source": "unknown",
          "replaced": {}, "applied": None}


def _effective(matrix: dict, role: str, rank: int) -> dict:
    return _row(matrix, role)["candidates"][rank - 1]["effective"]


def _row(matrix: dict, role: str) -> dict:
    return next(row for row in matrix["roles"] if row["role"] == role)


def test_matrix_clamps_effort_to_the_budget_ceiling_and_keeps_the_configured_value(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path)
    assert (matrix["state"], matrix["budget"], matrix["ceiling"]) == ("ok", "medium", "high")
    assert _row(matrix, "build") == {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
        {"rank": 1, "harness": "claude", "model": "claude-opus-4-6", "family": "anthropic",
         "effort": "high", "configured": "max", "effective": UNSEEN},
        {"rank": 2, "harness": "codex", "model": "gpt-5.4", "family": "openai", "effort": "low", "configured": "low",
         "effective": UNSEEN},
        {"rank": 3, "harness": "gemini", "model": "gemini-2.5-pro", "family": "google",
         "effort": None, "configured": None, "effective": UNSEEN},
    ], "repos": []}


def test_matrix_falls_back_from_a_build_kind_to_build(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path)
    assert _row(matrix, "build:feature")["candidates"] == _row(matrix, "build")["candidates"]
    assert _row(matrix, "build:feature")["source"] == "roles"


def test_matrix_takes_the_tier_override_unclamped(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, ROUTING.replace("budget: medium", "budget: small"))
    assert (matrix["budget"], matrix["ceiling"]) == ("small", "medium")
    for role in ("build", "build:perf"):
        assert _row(matrix, role) == {"role": role, "source": "budget_overrides", "launch": "dispatcher",
                                      "candidates": [
            {"rank": 1, "harness": "claude", "model": "claude-sonnet-4-6", "family": "anthropic",
             "effort": "high", "configured": "high", "effective": UNSEEN},
        ], "repos": []}


def test_matrix_shows_inherit_and_unset_slots_with_no_candidates(tmp_path: Path) -> None:
    medium = _matrix(tmp_path)
    assert _row(medium, "qa") == {"role": "qa", "source": "inherit", "launch": "factory.md", "candidates": [],
                                  "runners": []}
    assert _row(medium, "helper:panel") == {"role": "helper:panel", "source": "unset", "launch": None, "candidates": []}
    small = _matrix(tmp_path, ROUTING.replace("budget: medium", "budget: small"))
    assert _row(small, "review") == {"role": "review", "source": "inherit", "launch": "dispatcher", "candidates": [],
                                     "repos": [], "unreviewed": []}


def test_matrix_has_one_row_per_role_in_order(tmp_path: Path) -> None:
    assert [row["role"] for row in _matrix(tmp_path)["roles"]] == list(ROLE_SLOTS)


def test_matrix_of_a_missing_file_is_missing(tmp_path: Path) -> None:
    assert role_matrix(tmp_path / "routing.yml") == {"state": "missing", "roles": [], "waiters": {}}
    assert role_matrix(tmp_path / "routing.yml", {"claude-bot": None})["waiters"] == {"claude-bot": "missing"}


def test_matrix_of_a_broken_file_is_invalid_with_the_parser_errors(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, ROUTING.replace("harness: gemini", "harness: grok"))
    assert matrix["state"] == "invalid" and matrix["roles"] == [] and matrix["waiters"] == {}
    assert [e for e in matrix["errors"] if "roles.build[2].harness" in e], matrix["errors"]
    assert _matrix(tmp_path, "budget: [")["state"] == "invalid"


def test_a_routed_value_replaces_the_one_the_waiter_pins(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": CLAUDE_WAITER})
    assert _effective(matrix, "build", 1) == {
        "model": "claude-opus-4-6", "model_source": "routing.yml", "effort": "high", "effort_source": "routing.yml",
        "replaced": {"effort": "medium"}, "applied": True}
    assert matrix["waiters"] == {"claude-bot": "ok"}


def test_an_unrouted_value_comes_from_the_waiter_or_the_cli(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": CLAUDE_WAITER, "gemini-bot": GEMINI_WAITER})
    assert _effective(matrix, "build", 3) == {
        "model": "gemini-2.5-pro", "model_source": "routing.yml", "effort": None, "effort_source": "CLI default",
        "replaced": {}, "applied": True}
    assert _effective(matrix, "plan", 1) == {
        "model": "claude-sonnet-4-6", "model_source": "routing.yml",
        "effort": "medium", "effort_source": "waiter-claude-bot.yml", "replaced": {}, "applied": True}


def test_a_routed_gemini_effort_never_reaches_the_cli(tmp_path: Path) -> None:
    text = ROUTING.replace("      model: gemini-2.5-pro\n", "      model: gemini-2.5-pro\n      effort: high\n", 1)
    matrix = _matrix(tmp_path, text, {"gemini-bot": GEMINI_WAITER})
    assert (_effective(matrix, "build", 3)["effort"], _effective(matrix, "build", 3)["effort_source"]) == (
        None, "CLI default")
    assert _effective(matrix, "build", 3)["model_source"] == "routing.yml"


def test_a_missing_waiter_leaves_every_value_unknown(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": None})
    assert _effective(matrix, "build", 1) == UNSEEN
    assert _effective(matrix, "plan", 1) == UNSEEN
    assert matrix["waiters"] == {"claude-bot": "missing"}


def test_a_wrapped_waiter_gets_no_routing_flags(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": WRAPPED_WAITER})
    assert _effective(matrix, "build", 1) == {
        "model": "claude-haiku-4-5", "model_source": "waiter-claude-bot.yml",
        "effort": None, "effort_source": "CLI default", "replaced": {}, "applied": False}
    same = _matrix(tmp_path, waiters={"claude-bot": ("env", "FOO=1", "claude", "-p", "--model", "claude-opus-4-6")})
    assert _effective(same, "build", 1)["model_source"] == "waiter-claude-bot.yml"


def test_the_unrouted_values_list_each_readable_waiter(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"gemini-bot": GEMINI_WAITER, "codex-bot": None, "claude-bot": CLAUDE_WAITER})
    assert matrix["unrouted"] == [
        {"harness": "claude", "model": None, "model_source": "CLI default",
         "effort": "medium", "effort_source": "waiter-claude-bot.yml"},
        {"harness": "gemini", "model": None, "model_source": "CLI default", "effort": None, "effort_source": "CLI default"},
    ]
    assert all("fallback" not in row for row in matrix["roles"])
    assert matrix["waiters"] == {"claude-bot": "ok", "codex-bot": "missing", "gemini-bot": "ok"}


def test_no_waiters_looked_at_means_every_dispatched_value_is_unknown(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path)
    assert (matrix["waiters"], matrix["unrouted"]) == ({}, [])
    for row in matrix["roles"]:
        for cand in row["candidates"] if row["launch"] == "dispatcher" else ():
            assert cand["effective"] == UNSEEN, row["role"]


def test_waiter_bots_are_the_owning_bots_inverted() -> None:
    assert dict(WAITER_BOTS) == {harness: bot for bot, harness in OWNING_BOTS.items()}
    assert tuple(WAITER_BOTS) == KNOWN_HARNESSES


def test_matrix_of_the_shipped_file_is_ok_for_every_role() -> None:
    matrix = role_matrix()
    assert matrix["state"] == "ok"
    assert [row["role"] for row in matrix["roles"]] == list(ROLE_SLOTS)


@pytest.mark.parametrize("budget", BUDGETS)
def test_matrix_first_choice_is_what_the_router_resolves(tmp_path: Path, budget: str) -> None:
    text = (ROOT / ROUTING_PATH).read_text(encoding="utf-8").replace("budget: medium", f"budget: {budget}")
    matrix = _matrix(tmp_path, text)
    config, _ = parse_routing_yml(text)
    for row in matrix["roles"]:
        if not row["candidates"]:
            with pytest.raises(RoutingError):
                resolve_slot(row["role"], routing=config)
            continue
        first = row["candidates"][0]
        slot = resolve_slot(row["role"], routing=config)
        assert (slot.harness, slot.model, slot.effort, slot.family) == (
            first["harness"], first["model"], first["effort"], first["family"]), row["role"]


BOTH = ["server", pytest.param("script", marks=needs_node)]


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return snapshot_for(tmp_path_factory.mktemp("site"))


def _with(base: dict, matrix: dict) -> dict:
    return {**base, "routing": matrix}


def _accounts_routing(tmp_path: Path, snapshot: dict, render: str) -> str:
    if render == "server":
        return _inner(render_page(snapshot, "accounts.html"), "routing")
    return _run_page(tmp_path, snapshot, "accounts", ["routing"])["html"]["routing"]


def _accounts_head(subtitle: str) -> str:
    return f'<h2><span>Routing: which model does which job</span><span class="count">{subtitle}</span></h2>'


def test_the_snapshot_carries_the_shipped_matrix(base: dict) -> None:
    assert base["routing"] == role_matrix()


def test_the_snapshot_carries_the_waiter_values_but_no_argv(tmp_path: Path) -> None:
    waiters = {"claude-bot": CLAUDE_WAITER}
    snapshot = snapshot_for(tmp_path, waiters=waiters)
    assert snapshot["routing"] == role_matrix(waiters=waiters)
    assert snapshot["routing"]["waiters"] == {"claude-bot": "ok"}
    dumped = json.dumps(snapshot)
    assert '"-p"' not in dumped and '"--effort"' not in dumped


def test_waiter_argv_reads_only_the_waiter_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / ".config" / "factory"
    config.mkdir(parents=True)
    config.chmod(0o700)
    waiter = config / "waiter-claude-bot.yml"
    waiter.write_text("bot: claude-bot\ncommand: [claude, -p]\n", encoding="utf-8")
    waiter.chmod(0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    opened: list[str] = []
    real_open, real_os_open = builtins.open, os.open

    def spy_open(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    def spy_os_open(path, *args, **kwargs):
        opened.append(str(path))
        return real_os_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", spy_open)
        patch.setattr(os, "open", spy_os_open)
        found = dashboard.waiter_argv()
    assert found == {"claude-bot": ("claude", "-p"), "codex-bot": None, "cursor-bot": None, "gemini-bot": None,
                     "orchestrator": None}
    assert opened and all(re.search(r"/waiter-([a-z]+-bot|orchestrator)\.yml$", path) for path in opened), opened


@pytest.mark.parametrize("render", BOTH)
def test_panel_heads_with_the_budget_and_its_ceiling(tmp_path: Path, base: dict, render: str) -> None:
    panel = _accounts_routing(tmp_path, _with(base, _matrix(tmp_path)), render)
    assert panel.startswith(_accounts_head("medium budget · effort up to high"))


@pytest.mark.parametrize("render", BOTH)
def test_panel_says_the_file_is_missing(tmp_path: Path, base: dict, render: str) -> None:
    panel = _accounts_routing(tmp_path, _with(base, role_matrix(tmp_path / "absent.yml")), render)
    assert panel.startswith(_accounts_head("config/routing.yml not found"))
    assert "mc-a-rt-errors" not in panel


@pytest.mark.parametrize("render", BOTH)
def test_panel_lists_the_errors_of_a_broken_file_escaped(tmp_path: Path, base: dict, render: str) -> None:
    matrix = _matrix(tmp_path, "<script>x()</script>: 1\n" + ROUTING.replace("harness: gemini", "harness: grok"))
    panel = _accounts_routing(tmp_path, _with(base, matrix), render)
    assert panel.startswith(_accounts_head("config/routing.yml is invalid"))
    listed = re.search(r'<ul class="mc-a-rt-errors">(.*?)</ul>', panel)
    assert listed
    errors = re.findall(r"<li>(.*?)</li>", listed.group(1))
    assert "unknown field &#x27;&lt;script&gt;x()&lt;/script&gt;&#x27;" in errors
    assert [e for e in errors if e.startswith("roles.build[2].harness")]
    assert "<script>" not in panel


def test_panel_holds_no_control(tmp_path: Path, base: dict) -> None:
    for matrix in (_matrix(tmp_path), role_matrix(tmp_path / "absent.yml")):
        panel = _accounts_routing(tmp_path, _with(base, matrix), "server")
        assert not re.search(r"<(form|input|select|textarea)\b", panel)
        buttons = re.findall(r"<button\b[^>]*>", panel)
        assert buttons
        assert all(re.match(r'<button class="mc-a-rt-role[^"]*" type="button"', b) for b in buttons)



PINNED_WAITER = ("claude", "-p", "--model", "claude-haiku-4-5", "--effort", "low")
OPAQUE_WAITER = ("env", "-S", "/opt/bin/claude -p --model sonnet --effort low")
INHERITED_BUILD = ROUTING.replace("""\
  build:
    - harness: claude
      model: claude-opus-4-6
      effort: max
    - harness: codex
      model: gpt-5.4
      effort: low
    - harness: gemini
      model: gemini-2.5-pro
""", "  build: inherit\n")
CODEX_ONLY_PLAN = ROUTING.replace("""\
  plan:
    - harness: claude
      model: claude-sonnet-4-6
""", """\
  plan:
    - harness: codex
      model: gpt-5.4
      effort: low
""")
UNKNOWN = {"model": None, "model_source": "unknown", "effort": None, "effort_source": "unknown"}


def _factory(extra: str = "", builder: str = "  harness: claude\n"):
    text = ("---\nbase_branch: main\ntickets: github\nbuilder:\n" + builder + "reviewer:\n  harness: codex\n"
            "review:\n  rounds:\n    low: 1\n    high: 3\n  verify: none\nship: merge\nskills: []\n"
            f"{extra}---\n")
    config, findings = parse_factory_md(text)
    assert config is not None, findings
    return config


FACTORY_CONFIG = _factory("routing:\n  budget: medium\n")


def _pinned(harness: str, bot: str, model: str, effort: str) -> dict:
    return {"harness": harness, "model": model, "model_source": f"waiter-{bot}.yml",
            "effort": effort, "effort_source": f"waiter-{bot}.yml"}


def test_an_inherited_slot_credits_factory_md_and_the_waiter_not_routing(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, INHERITED_BUILD, {"claude-bot": PINNED_WAITER})
    build = _row(matrix, "build")
    assert (build["source"], build["launch"], build["candidates"]) == ("inherit", "dispatcher", [])
    assert "fallback" not in build
    assert matrix["unrouted"] == [_pinned("claude", "claude-bot", "claude-haiku-4-5", "low")]
    detail = json.dumps({"action": "build", "routing": {"builder": "claude", "reviewer": "codex"}})
    launched = routing_argv_for_detail(list(PINNED_WAITER), harness="claude", detail=detail)
    assert exposure.parsed(launched, "claude") == exposure.Chosen("claude-haiku-4-5", "low")


def test_the_unrouted_values_are_what_a_repository_without_routing_runs(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": PINNED_WAITER, "gemini-bot": GEMINI_WAITER, "codex-bot": None})
    assert matrix["unrouted"] == [
        _pinned("claude", "claude-bot", "claude-haiku-4-5", "low"),
        {"harness": "gemini", "model": None, "model_source": "CLI default", "effort": None,
         "effort_source": "CLI default"},
    ]
    assert _effective(matrix, "build", 1)["model"] == "claude-opus-4-6"


def test_an_unread_waiter_makes_every_value_unknown(tmp_path: Path) -> None:
    missing = _matrix(tmp_path, waiters={"claude-bot": None})
    assert _effective(missing, "build", 1) == {**UNKNOWN, "replaced": {}, "applied": None}
    assert missing["waiters"] == {"claude-bot": "missing"}
    unseen = _matrix(tmp_path)
    for row in unseen["roles"]:
        for cand in row.get("candidates", []):
            if row["launch"] == "dispatcher":
                assert cand["effective"] == {**UNKNOWN, "replaced": {}, "applied": None}, row["role"]
    assert unseen["unrouted"] == []


def _plans(row: dict) -> dict:
    return {entry["build"]: (entry["builder"], entry["rank"]) for entry in row["plans"]}


def test_the_plan_row_follows_each_build_kinds_harness(tmp_path: Path) -> None:
    waiters = {"claude-bot": CLAUDE_WAITER, "codex-bot": ("codex", "exec")}
    only_codex = _row(_matrix(tmp_path, CODEX_ONLY_PLAN, waiters), "plan")
    assert set(_plans(only_codex).values()) == {("claude", None)}
    assert only_codex["candidates"][0]["plans_for"] == []
    on_claude = _row(_matrix(tmp_path, waiters=waiters), "plan")
    assert set(_plans(on_claude).values()) == {("claude", 1)}
    assert on_claude["candidates"][0]["plans_for"] == list(BUILD_ROLES)
    assert "plans_for" not in _row(_matrix(tmp_path, waiters=waiters), "build")["candidates"][0]
    unknown_builder = _row(_matrix(tmp_path, INHERITED_BUILD, waiters), "plan")
    assert set(_plans(unknown_builder).values()) == {(None, None)}
    assert unknown_builder["candidates"][0]["plans_for"] == []


PERF_ON_CODEX = CODEX_ONLY_PLAN.replace("  review:\n", """\
  build:perf:
    - harness: codex
      model: gpt-5.4
      effort: high
  review:
""")


def test_a_perf_ticket_plans_on_the_build_perf_builder(tmp_path: Path) -> None:
    plan = _row(_matrix(tmp_path, PERF_ON_CODEX, {"codex-bot": ("codex", "exec")}), "plan")
    assert _plans(plan)["build:perf"] == ("codex", 1) and _plans(plan)["build"] == ("claude", None)
    assert plan["candidates"][0]["plans_for"] == ["build:perf"]


def test_the_shipped_plan_row_matches_the_dispatchers_planner_for_each_build_kind() -> None:
    from lib.dispatch.helpers import _plan_pick

    central = central_routing()
    plan = _row(role_matrix(), "plan")
    for role, (builder, rank) in _plans(plan).items():
        picked = _plan_pick(central, FACTORY_CONFIG, frozenset(),
                            on=resolve_slot(role, routing=central, factory=FACTORY_CONFIG).harness)
        cand = None if rank is None else plan["candidates"][rank - 1]
        assert (picked and (picked.harness, picked.model)) == (cand and (cand["harness"], cand["model"])), role
    assert _plans(plan)["build:perf"][0] == "codex"
    assert plan["candidates"][1]["harness"] == "codex" and "build:perf" in plan["candidates"][1]["plans_for"]


def test_the_orchestrate_row_reports_the_orchestrator_waiter(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"orchestrator": PINNED_WAITER, "claude-bot": CLAUDE_WAITER})
    row = _row(matrix, "orchestrate")
    assert row["launch"] == "waiter-orchestrator.yml"
    assert row["runs"] == {"model": "claude-haiku-4-5", "model_source": "waiter-orchestrator.yml",
                           "effort": "low", "effort_source": "waiter-orchestrator.yml"}
    assert matrix["waiters"] == {"claude-bot": "ok", "orchestrator": "ok"}
    assert _row(_matrix(tmp_path, waiters={"orchestrator": None}), "orchestrate")["runs"] == UNKNOWN
    assert _row(_matrix(tmp_path, waiters={"orchestrator": ("codex", "exec")}), "orchestrate")["runs"] == {
        "model": None, "model_source": "CLI default", "effort": None, "effort_source": "CLI default"}


def test_rows_without_a_dispatcher_launch_carry_no_waiter_claims(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": CLAUDE_WAITER})
    qa = _row(matrix, "qa")
    assert (qa["launch"], qa["runners"]) == ("factory.md", [])
    for role in ("orchestrate", "qa", "helper:deep", "helper:panel"):
        row = _row(matrix, role)
        assert all("effective" not in cand for cand in row["candidates"]), role
    assert _row(matrix, "helper:deep")["launch"] is None and "runs" not in _row(matrix, "helper:deep")
    assert {row["launch"] for row in matrix["roles"] if row["role"].startswith("build") or row["role"] in (
        "plan", "review")} == {"dispatcher"}


def test_a_waiter_command_the_parser_cannot_read_is_unknown_not_cli_default(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": OPAQUE_WAITER})
    assert _effective(matrix, "build", 1) == {**UNKNOWN, "replaced": {}, "applied": False}
    assert matrix["waiters"] == {"claude-bot": "opaque"}
    assert matrix["unrouted"] == []
    assert exposure.parsed(list(OPAQUE_WAITER), "claude") is None
    assert exposure.parsed(["claude", "-p", "--settings", "/etc/claude.json"], "claude") is None
    assert exposure.parsed(["claude", "-p", "--settings", '{"model": "x"}'], "claude") == exposure.Chosen(
        "x", exposure.UNKNOWN)


def test_waiter_argv_includes_the_orchestrator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / ".config" / "factory"
    config.mkdir(parents=True)
    config.chmod(0o700)
    waiter = config / "waiter-orchestrator.yml"
    waiter.write_text("bot: orchestrator\ncommand: [claude, -p]\n", encoding="utf-8")
    waiter.chmod(0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert dashboard.waiter_argv() == {
        "claude-bot": None, "codex-bot": None, "cursor-bot": None, "gemini-bot": None, "orchestrator": ("claude", "-p")}


SONNET_SLOT = "routing:\n  slots:\n    build:\n      - harness: claude\n        model: claude-sonnet-4-6\n        effort: medium\n"
SONNET_BUILDER = "  harness: claude\n  model: claude-sonnet-4-6\n"


def _launched(text_path: Path, role: str, factory, waiter: tuple[str, ...]) -> exposure.Chosen:
    routing, _ = parse_routing_yml(text_path.read_text(encoding="utf-8"))
    slot = resolve_slot(role, routing=routing, factory=factory)
    detail = json.dumps({"action": "build", "routing": {
        "builder": slot.harness, "reviewer": "codex", "builder_model": slot.model, "builder_effort": slot.effort}})
    return exposure.parsed(routing_argv_for_detail(list(waiter), harness=slot.harness, detail=detail), slot.harness)


@pytest.mark.parametrize(("text", "extra", "builder", "source", "runs"), [
    (ROUTING, SONNET_SLOT, "  harness: claude\n", "factory-override",
     {"model": "claude-sonnet-4-6", "model_source": "factory.md", "effort": "medium", "effort_source": "factory.md"}),
    (INHERITED_BUILD, "routing:\n  budget: medium\n", SONNET_BUILDER, "factory-fallback",
     {"model": "claude-sonnet-4-6", "model_source": "factory.md", "effort": "low",
      "effort_source": "waiter-claude-bot.yml"}),
], ids=["slot-override", "inherit-fallback"])
def test_a_repository_routing_override_shows_what_its_job_launches(
    tmp_path: Path, text: str, extra: str, builder: str, source: str, runs: dict
) -> None:
    factory = _factory(extra, builder)
    matrix = _matrix(tmp_path, text, {"claude-bot": PINNED_WAITER}, {"acme/widgets": RepoRouting.of(factory)})
    for role in BUILD_ROLES:
        [entry] = _row(matrix, role)["repos"]
        assert (entry["repo"], entry["source"], entry["harness"]) == ("acme/widgets", source, "claude"), role
        found = {key: entry["effective"][key] for key in runs}
        assert found == runs, role
        launched = _launched(tmp_path / "routing.yml", role, factory, PINNED_WAITER)
        assert (found["model"], found["effort"]) == (launched.model, launched.effort), role
    assert _row(matrix, "review")["repos"] == []


def test_a_repository_on_routing_yml_or_without_routing_adds_no_line(tmp_path: Path) -> None:
    repos = {"acme/routed": RepoRouting.of(FACTORY_CONFIG), "acme/plain": RepoRouting.of(_factory())}
    matrix = _matrix(tmp_path, waiters={"claude-bot": PINNED_WAITER}, repos=repos)
    assert all(row.get("repos", []) == [] for row in matrix["roles"])


TWO_PLANS = ROUTING.replace("""\
  plan:
    - harness: claude
      model: claude-sonnet-4-6
""", """\
  plan:
    - harness: claude
      model: claude-sonnet-4-6
      effort: medium
    - harness: codex
      model: gpt-5.4
      effort: low
""")
HAIKU_PLAN = "routing:\n  slots:\n    plan:\n      - harness: claude\n        model: claude-haiku-4-5\n        effort: low\n"
CODEX_BUILD = ("routing:\n  slots:\n    build:\n      - harness: codex\n        model: gpt-5.4\n        effort: high\n"
               "    review:\n      - harness: claude\n        model: claude-sonnet-4-6\n        effort: medium\n")
SONNET_PLAN = "    - harness: claude\n      model: claude-sonnet-4-6\n      effort: medium\n"
OPUS_BUILD = ROUTING.replace("""\
    - harness: claude
      model: claude-opus-4-6
      effort: max
""", """\
    - harness: claude
      model: claude-opus-4-6
      effort: high
""").replace("  plan:\n    - harness: claude\n      model: claude-sonnet-4-6\n", "  plan:\n" + SONNET_PLAN)
SAME_PLAN = "routing:\n  slots:\n    plan:\n      - harness: claude\n        model: claude-sonnet-4-6\n        effort: medium\n"
SMALL_REVIEW = ROUTING.replace("    review: inherit\n", """\
    review:
      - harness: claude
        model: claude-sonnet-4-6
        effort: low
      - harness: codex
        model: gpt-5.4
        effort: low
""")
ROUTED_REPOS = {
    "budget": (ROUTING, _factory("routing:\n  budget: small\n")),
    "plan-slot-equal-to-central": (OPUS_BUILD, _factory(SAME_PLAN)),
    "budget-review-outside-builder-family": (SMALL_REVIEW, _factory("routing:\n  budget: small\n")),
    "plan-slot": (TWO_PLANS, _factory(HAIKU_PLAN)),
    "plan-on-repo-builder": (TWO_PLANS, _factory(CODEX_BUILD)),
    "build-slot": (ROUTING, _factory(SONNET_SLOT)),
    "inherit-fallback": (INHERITED_BUILD, _factory("routing:\n  budget: medium\n", SONNET_BUILDER)),
}
BOTH_WAITERS = {"claude-bot": ("claude", "-p", "--model", "claude-sonnet-4-6", "--effort", "low"),
                "codex-bot": ("codex", "exec", "-c", "model_reasoning_effort=medium")}


ROUTED_BY = {"routing.yml": "routing.yml", "factory-override": "factory.md", "factory-fallback": "factory.md"}


def _job_runs(routing_path: Path, factory, role: str, build_role: str) -> tuple[str | None, ...]:
    routing, _ = parse_routing_yml(routing_path.read_text(encoding="utf-8"))
    builder = resolve_slot(build_role, routing=routing, factory=factory)
    payload = {"builder": builder.harness, "builder_model": builder.model, "builder_effort": builder.effort}
    reviewer = resolve_slot("review", routing=routing, factory=factory, built_by=(builder.harness, builder.model))
    payload |= {"reviewer": reviewer.harness, "reviewer_model": reviewer.model, "reviewer_effort": reviewer.effort}
    try:
        planner = resolve_slot("plan", routing=routing, factory=factory,
                               unavailable_harnesses=set(KNOWN_HARNESSES) - {builder.harness})
    except RoutingError:
        planner = None
    else:
        payload |= {"planner": planner.harness, "plan_model": planner.model, "plan_effort": planner.effort}
    slot = {"review": reviewer, "plan": planner or builder}.get(role, builder)
    detail = json.dumps({"action": "build" if role.startswith("build") else role,
                         "routing": {key: value for key, value in payload.items() if value is not None}})
    waiter = BOTH_WAITERS[WAITER_BOTS[slot.harness]]
    runs = exposure.parsed(routing_argv_for_detail(list(waiter), harness=slot.harness, detail=detail), slot.harness)
    found = []
    for field in ("model", "effort"):
        value = getattr(runs, field)
        if value == exposure.UNKNOWN:
            found += [None, "CLI default"]
        else:
            routed = value == getattr(slot, field)
            found += [value, ROUTED_BY[slot.source] if routed else f"waiter-{WAITER_BOTS[slot.harness]}.yml"]
    return tuple(found)


def _panel_runs(matrix: dict, role: str, repo: str, build_role: str) -> tuple[str | None, ...]:
    row = _row(matrix, role)
    mine = [entry for entry in row["repos"] if entry["repo"] == repo]
    if role in ("plan", "review"):
        key = "plans_for" if role == "plan" else "reviews_for"
        own = mine or any(entry.get("repo") == repo for entry in row.get("plans", []))
        pool = mine if own else row["candidates"]
        entry = next((c for c in pool if build_role in c.get(key, [build_role])), None)
        if entry is None:
            return _panel_runs(matrix, build_role, repo, build_role)
    else:
        entry = mine[0] if mine else row["candidates"][0]
    found = entry["effective"]
    return found["model"], found["model_source"], found["effort"], found["effort_source"]


@pytest.mark.parametrize(("text", "factory"), ROUTED_REPOS.values(), ids=list(ROUTED_REPOS))
def test_each_dispatched_role_shows_what_a_repositorys_job_launches(tmp_path: Path, text: str, factory) -> None:
    matrix = _matrix(tmp_path, text, BOTH_WAITERS, {"acme/widgets": RepoRouting.of(factory)})
    for build_role in BUILD_ROLES:
        for role in (build_role, "review", "plan"):
            assert _panel_runs(matrix, role, "acme/widgets", build_role) == _job_runs(
                tmp_path / "routing.yml", factory, role, build_role), (role, build_role)


def test_a_repository_budget_reports_routing_yml_at_that_budget(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, waiters=BOTH_WAITERS, repos={"acme/widgets": RepoRouting.of(_factory(
        "routing:\n  budget: small\n"))})
    [entry] = _row(matrix, "build")["repos"]
    assert (entry["source"], entry["budget"], entry["model"], entry["effort"]) == (
        "routing.yml", "small", "claude-sonnet-4-6", "high")
    assert (entry["effective"]["model_source"], entry["effective"]["effort_source"]) == ("routing.yml", "routing.yml")


def test_the_plan_row_plans_on_a_repositorys_own_builder(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, TWO_PLANS, BOTH_WAITERS, {"acme/widgets": RepoRouting.of(_factory(CODEX_BUILD))})
    plan = _row(matrix, "plan")
    assert plan["candidates"][1]["plans_for"] == []
    [entry] = plan["repos"]
    assert (entry["repo"], entry["source"], entry["harness"], entry["effort"], entry["plans_for"]) == (
        "acme/widgets", "routing.yml", "codex", "low", list(BUILD_ROLES))
    assert entry["effective"]["model"] == "gpt-5.4"


QA_BLOCK = """\
qa:
  enabled: true
  runners: [claude-cloud, local-docker]
  claude_cloud:
    environment: qa-cloud
    model: claude-sonnet-4-6
  local_docker:
    environment: qa-local
  profile: none
  lane:
    boot: npm run dev
    base_url: http://127.0.0.1:3000
"""


def test_the_qa_row_reports_each_repositorys_runner_model(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, repos={"acme/widgets": RepoRouting.of(_factory(QA_BLOCK))})
    assert _row(matrix, "qa")["runners"] == [
        {"repo": "acme/widgets", "runner": "claude-cloud", "model": "claude-sonnet-4-6", "model_source": "factory.md",
         "effort": None, "effort_source": "runner default"},
        {"repo": "acme/widgets", "runner": "local-docker", "model": None, "model_source": "runner default",
         "effort": None, "effort_source": "runner default"},
    ]


def test_repo_routing_survives_its_stored_form() -> None:
    for config in (_factory(SONNET_SLOT + QA_BLOCK, SONNET_BUILDER), _factory(), FACTORY_CONFIG):
        assert RepoRouting.from_json(RepoRouting.of(config).to_json()) == RepoRouting.of(config)


SCRIPT_WAITERS = [("/opt/bin/run-claude.sh", "--model", "sonnet", "--effort", "low"),
                  ("bash", "run.sh", "--model", "sonnet"), ("env", "A=1", "./run-claude", "--model", "sonnet")]


@pytest.mark.parametrize("waiter", SCRIPT_WAITERS)
def test_a_script_backed_waiter_is_opaque_not_cli_default(tmp_path: Path, waiter: tuple[str, ...]) -> None:
    matrix = _matrix(tmp_path, waiters={"claude-bot": waiter, "orchestrator": waiter})
    assert _effective(matrix, "build", 1) == {**UNKNOWN, "replaced": {}, "applied": False}
    assert _row(matrix, "orchestrate")["runs"] == UNKNOWN
    assert matrix["waiters"] == {"claude-bot": "opaque", "orchestrator": "opaque"}
    assert exposure.parsed(list(waiter), "claude") is None
    assert exposure.parsed(["claude-harness", "--model", "x"], "claude") == exposure.Chosen("x", exposure.UNKNOWN)


QA_ROUTING = ROUTING.replace("  qa: inherit\n", """\
  qa:
    - harness: claude
      model: claude-sonnet-4-6
    - harness: cursor
      model: grok-4.7-xhigh
""")
OUT_OF_100 = "Out of every 100 qa jobs"
ALPHA_ORDER = "first claude-cloud (claude-sonnet-4-6) · then cursor-cloud"
BETA_ORDER = "first cursor-cloud · then claude-cloud (claude-sonnet-4-6)"


def _qa_block(runners: str, extra: str = "") -> str:
    return (f"qa:\n  enabled: true\n  runners: [{runners}]\n{extra}  claude_cloud:\n    environment: qa-cloud\n"
            "    model: claude-sonnet-4-6\n  cursor_cloud:\n    environment: qa-cursor\n  profile: none\n"
            "  lane:\n    boot: npm run dev\n    base_url: http://127.0.0.1:3000\n")


QA_REPOS = {
    "org/alpha": _factory(_qa_block("claude-cloud, cursor-cloud")),
    "org/beta": _factory(_qa_block("cursor-cloud, claude-cloud")),
    "org/off": _factory(),
}


def _project(repo: str, status: str = "ok", reason: str | None = None) -> dict:
    return {"repo": repo, "status": status, "tracker": "github" if status == "ok" else "unknown",
            "ship": "merge" if status == "ok" else "unknown", "approver": None,
            "rounds": {"low": 1, "high": 3} if status == "ok" else None, "reason": reason,
            "read_age_seconds": None, "ready": None, "hold": None}


def _qa_seat(model: str, share: int) -> dict:
    return {"model": model, "listed": True, "on": True, "share": share, "flag": None}


def qa_mix_snapshot(base: dict, tmp_path: Path, cursor_share: int = 95, repos: dict | None = None) -> dict:
    repos = QA_REPOS if repos is None else repos
    matrix = _matrix(tmp_path, QA_ROUTING, repos={repo: RepoRouting.of(c) for repo, c in repos.items()})
    return {
        **base,
        "routing": matrix,
        "projects": [_project("Org/Alpha"), _project("org/beta"), _project("org/off"),
                     _project("org/new", "unknown", "not read by the poller yet")],
        "mix": {"version": 3, "saved_at": base["generated_at_epoch"] - 60, "name": "cursor qa"},
        "routing_editor": {
            "state": "ok", "version": 3, "name": "cursor qa", "pools": {}, "catalog": {}, "saved_by": "max",
            "saved_at": base["generated_at_epoch"] - 60, "audit": [],
            "live": {"state": "missing", "since": None, "computed_at": None, "roles": None},
            "rows": [
                {"harness": "claude", "difficulty": "any", "build": _qa_seat("claude-opus-4-6", 100),
                 "review": _qa_seat("claude-opus-4-6", 0), "qa": _qa_seat("claude-sonnet-4-6", 100 - cursor_share)},
                {"harness": "codex", "difficulty": "any", "build": _qa_seat("gpt-5.4", 0),
                 "review": _qa_seat("gpt-5.4", 100), "qa": {**_qa_seat(None, None), "listed": False, "on": False}},
                {"harness": "cursor", "difficulty": "any", "build": {**_qa_seat(None, None), "on": False},
                 "review": {**_qa_seat(None, None), "on": False}, "qa": _qa_seat("grok-4.7-xhigh", cursor_share)},
            ],
        },
    }


QA_ROW = re.compile(
    r'<li class="mc-a-rt-qa-row" data-state="([a-z]+)" data-repo="([^"]+)"><b class="mc-a-rt-qa-repo">[^<]*</b>'
    r'<span class="mc-a-rt-qa-src">([^<]*)</span><span class="mc-a-rt-qa-order">([^<]*)</span></li>'
)


def qa_policy(panel: str) -> list[tuple[str, ...]]:
    return QA_ROW.findall(panel)


def _qa_panel(tmp_path: Path, snapshot: dict, render: str) -> list[str]:
    if render == "server":
        view = accounts.routing_model(snapshot)
        return [accounts.routing_panel(view, role) for role in ("qa", "build", "qa")]
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "accounts",
                      ["routing"], [step for role in ("qa", "build", "qa")
                                    for step in (["press", ["data-role", role]], ["snap", ["routing"]])])
    return [step["snap"]["routing"] for step in out["steps"] if "snap" in step]


@pytest.mark.parametrize("render", BOTH)
def test_qa_shows_each_projects_factory_md_runner_order_not_the_saved_share(
    tmp_path: Path, base: dict, render: str,
) -> None:
    qa, build, qa_again = _qa_panel(tmp_path, qa_mix_snapshot(base, tmp_path), render)
    assert qa_policy(qa) == [
        ("configured", "Org/Alpha", "factory.md qa.runners", ALPHA_ORDER),
        ("configured", "org/beta", "factory.md qa.runners", BETA_ORDER),
        ("disabled", "org/off", "factory.md qa.runners", "cloud QA off"),
        ("unknown", "org/new", "unknown", "not read by the poller yet"),
    ]
    text = accounts.ROUTING_CONFIG["text"]
    for phrase in (text["qaLead"], text["qaShareNote"], text["qaFootApply"], accounts.ROUTING_CONFIG["rules"]["qa"]):
        assert html.escape(phrase, quote=False) in qa
    assert '<b class="mc-a-rt-val mc-a-rt-live">95%</b>' in qa
    for promise in (OUT_OF_100, "of every 100 jobs", text["footApply"], "govern QA routing"):
        assert promise not in qa
    assert "mc-a-rt-qa" not in build and "Out of every 100 build jobs" in build
    assert qa_policy(qa_again) == qa_policy(qa)


@pytest.mark.parametrize("render", BOTH)
@pytest.mark.parametrize("unread", ["no-runners-list", "routing-invalid"])
def test_qa_runner_facts_missing_reads_unknown_never_off(tmp_path: Path, base: dict, render: str, unread: str) -> None:
    snapshot = qa_mix_snapshot(base, tmp_path)
    if unread == "no-runners-list":
        for row in snapshot["routing"]["roles"]:
            row.pop("runners", None)
    else:
        snapshot["routing"] = {"state": "invalid", "roles": [], "waiters": {}, "errors": ["broken"]}
    qa = _qa_panel(tmp_path, snapshot, render)[0]
    assert qa_policy(qa) == [
        ("unknown", "Org/Alpha", "unknown", "runner order not read"),
        ("unknown", "org/beta", "unknown", "runner order not read"),
        ("unknown", "org/off", "unknown", "runner order not read"),
        ("unknown", "org/new", "unknown", "not read by the poller yet"),
    ]


def test_the_panel_primary_is_the_runner_qa_dispatch_launches(tmp_path: Path, base: dict) -> None:
    rows = qa_policy(accounts.routing_panel(accounts.routing_model(qa_mix_snapshot(base, tmp_path)), "qa"))
    for repo, config in QA_REPOS.items():
        shown = next(order for _, shown_repo, _, order in rows if shown_repo.lower() == repo)
        arms = _arms(config.qa) if config.qa else ()
        assert shown.startswith(f"first {arms[0][0]}") if arms else shown == "cloud QA off"


SHOOTOUT_REPOS = {**QA_REPOS, "org/alpha": _factory(_qa_block("claude-cloud, cursor-cloud", "  gate: report\n  shootout: true\n"))}


@pytest.mark.parametrize("render", BOTH)
def test_qa_runner_labels_hold_whether_later_runners_fall_back_or_run_in_parallel(
    tmp_path: Path, base: dict, render: str,
) -> None:
    qa = _qa_panel(tmp_path, qa_mix_snapshot(base, tmp_path, repos=SHOOTOUT_REPOS), render)[0]
    shown = {repo.lower(): order for _, repo, _, order in qa_policy(qa)}
    for repo, config in SHOOTOUT_REPOS.items():
        if not config.qa:
            continue
        names = [runner.name for runner in config.qa.runners]
        assert re.sub(r" \([^)]*\)", "", shown[repo]) == "first " + " · then ".join(names)
        assert "primary" not in shown[repo] and "fallback" not in shown[repo]
        arms = _arms(config.qa)
        assert [name for name, _ in arms] == (names if config.qa.shootout else names[:1])
    assert dict(_arms(SHOOTOUT_REPOS["org/alpha"].qa)) == {"claude-cloud": "primary", "cursor-cloud": "shootout"}
    rule = html.escape(accounts.ROUTING_CONFIG["rules"]["qa"], quote=False)
    assert rule in qa and "fallback" in rule and "qa.shootout" in rule and "parallel" in rule


@pytest.mark.parametrize("render", BOTH)
def test_qa_rule_never_promises_the_first_runner_launches(tmp_path: Path, base: dict, render: str) -> None:
    qa = _qa_panel(tmp_path, qa_mix_snapshot(base, tmp_path, repos=SHOOTOUT_REPOS), render)[0]
    rule = html.escape(accounts.ROUTING_CONFIG["rules"]["qa"], quote=False)
    assert rule in qa
    assert "always" not in rule.lower()
    assert "first runner is the primary" in rule and "cannot launch" in rule
