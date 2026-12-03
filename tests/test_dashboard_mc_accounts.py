from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from lib import heal
from lib.dashboard import render_pages, render_static_assets
from lib.dashboard_pages import accounts, system
from lib.dashboard_pages.shell import LIVE_PAGES
from lib.dashboard_static import read_asset
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_layout import _section, _snapshot, needs_node, run_harness
from tests.test_dashboard_machine import EXTERNAL, _text, _top_level_rules

ROOT = Path(__file__).resolve().parent.parent
PROJECTS = [
    {"repo": "maxharris1/factory", "tracker": "github", "status": "ok", "ship": "handoff", "approver": "max",
     "rounds": {"low": 2, "high": 3}},
    {"repo": "north/app", "tracker": "linear", "status": "error", "reason": "factory.md unreadable"},
    {"repo": "north/web", "tracker": "linear", "status": "ok", "ship": "merge", "rounds": None},
]


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return _snapshot(tmp_path_factory.mktemp("accounts"))


def _with(base: dict, **fields) -> dict:
    snapshot = copy.deepcopy(base)
    snapshot.update(copy.deepcopy(fields))
    return snapshot


def _page(snapshot: dict) -> str:
    return render_pages(snapshot)["accounts.html"]


def test_accounts_frame_has_the_machine_head_with_accounts_current(base: dict) -> None:
    html = _page(base)
    nav = re.search(r'<nav class="mc-m-sub" aria-label="Machine">(.*?)</nav>', html, flags=re.S).group(1)
    assert re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)</a>', nav) == [
        ("machine.html", "", "Health and devices"),
        ("accounts.html", ' aria-current="page"', "Accounts"),
        ("accounts.html#routing", "", "Routing"),
        ("accounts.html#rules", "", "Rules"),
    ]
    assert html.count("<h1") == 1 and '<h1 class="mc-m-title">Machine</h1>' in html
    assert "mc-m-tag" not in html and "mc-todo" not in html
    assert re.findall(r'<section class="panel" id="([^"]+)"', html) == ["mc-accounts", "routing", "rules"]
    assert _text(_section(html, "mc-accounts")) == (
        "Accounts0 accounts · each one belongs on every device that runs its harness")


def test_the_accounts_count_reads_the_snapshot(base: dict) -> None:
    assert accounts.main(base) in _page(base)
    one = _text(_section(accounts.main(_with(base, accounts=[{"name": "a"}])), "mc-accounts"))
    two = _text(_section(accounts.main(_with(base, accounts=[{"name": "a"}, {"name": "b"}])), "mc-accounts"))
    assert one.startswith("Accounts1 account · ") and two.startswith("Accounts2 accounts · ")


def test_routing_links_to_the_live_routing_editor(base: dict) -> None:
    pages = render_pages(base)
    routing = _section(pages["accounts.html"], "routing")
    assert re.findall(r'<a class="mc-a-link" href="([^"]+)">([^<]+)</a>', routing) == [
        ("health.html#routing-editor", "Open the routing editor →")]
    assert _text(routing).startswith("Routing: which model does which job")
    assert 'id="routing-editor"' in pages["health.html"]


def _rules(html: str) -> list[tuple[str, str]]:
    return re.findall(r'<li class="mc-a-rule"><span class="mc-a-k">([^<]*)</span><span class="mc-a-v">([^<]*)</span>',
                      _section(html, "rules"))


def test_rules_come_from_the_snapshot_then_self_heal(base: dict) -> None:
    html = _page(base)
    assert _rules(html) == [*((r["key"], r["text"].replace("'", "&#x27;")) for r in base["rules"]),
                            ("self-heal", "every 2 minutes; at most 3 restarts of a component in 30 minutes; "
                                          "never overrides an operator&#x27;s stop")]
    assert "read-only · set in code and in each project&#x27;s factory.md" in _section(html, "rules")


def test_self_heal_reads_the_heal_constants() -> None:
    assert accounts.SELF_HEAL.startswith(f"every {heal.PASS_SECONDS // 60} minutes; at most {heal.MAX_ATTEMPTS} ")
    assert f"ORCH_HEAL_SECONDS:-{heal.PASS_SECONDS}}}" in (ROOT / "deploy/self-heal.sh").read_text(encoding="utf-8")
    assert heal.WINDOW_SECONDS == 1800


def test_projects_read_as_the_live_rules_panel(base: dict) -> None:
    rules = _section(_page(_with(base, projects=PROJECTS)), "rules")
    lines = re.findall(r'<li><span class="ticket">([^<]*)</span><span class="what">([^<]*)</span>'
                       r'<span class="sys-proj">([^<]*)</span></li>', rules)
    assert lines == [(p["repo"], p["tracker"], system._project_line(p)) for p in PROJECTS]
    assert [line[2] for line in lines] == [
        "ship mode handoff (approver max) · round cap 2 low, 3 high",
        "ship mode and round cap: unknown (factory.md unreadable)",
        "ship mode and round cap: unknown (not read)",
    ]


def test_empty_rules_and_projects_say_so(base: dict) -> None:
    rules = _section(_page(_with(base, rules=[], projects=[])), "rules")
    text = _text(rules)
    assert "rules unavailable" in text and "no projects loaded" in text
    assert _rules(rules) == [("self-heal", accounts.SELF_HEAL.replace("'", "&#x27;"))]


def _inner(html: str, ident: str) -> str:
    outer = _section(html, ident)
    return outer[outer.index(">") + 1:outer.rindex("<")]


def _cases(base: dict) -> dict:
    return {"full": _with(base, projects=PROJECTS, accounts=[{"name": "a"}]),
            "empty": _with(base, rules=[], projects=[], accounts=[]),
            "error": _with(base, projects=PROJECTS[1:2])}


def _script(tmp_path: Path, snapshot: dict, page: str, ids: list[str], actions: list | None = None) -> dict:
    return run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, page, ids,
                       actions or [])["html"]


@needs_node
@pytest.mark.parametrize("case", ["full", "empty", "error"])
def test_the_script_accounts_page_is_the_server_page(tmp_path: Path, base: dict, case: str) -> None:
    snapshot = _cases(base)[case]
    html = accounts.main(snapshot)
    poll = copy.deepcopy(snapshot)
    poll["generated_at_epoch"] += 2
    out = _script(tmp_path, snapshot, "accounts", ["mc-accounts", "rules"], [["poll", poll]])
    assert out["mc-accounts"] == _inner(html, "mc-accounts")
    assert out["rules"] == _inner(html, "rules")


@needs_node
def test_a_poll_redraws_projects(tmp_path: Path, base: dict) -> None:
    before = _with(base, projects=PROJECTS[:1])
    after = _with(base, projects=PROJECTS[:2], accounts=[{"name": "a"}, {"name": "b"}])
    after["generated_at_epoch"] += 2
    out = _script(tmp_path, before, "accounts", ["mc-accounts", "rules"], [["poll", after]])
    assert out["rules"] == _inner(accounts.main(after), "rules")
    assert "north/app" in out["rules"]
    assert _text(out["mc-accounts"]).startswith("Accounts2 accounts")


@needs_node
@pytest.mark.parametrize("page", ["health", "settings"])
def test_the_accounts_renderer_leaves_live_panels_alone(tmp_path: Path, base: dict, page: str) -> None:
    snapshot = _with(base, projects=PROJECTS)
    out = _script(tmp_path, snapshot, page, ["accounts", "rules"] if page == "health" else ["accounts"])
    assert out["accounts"] == _inner(render_pages(snapshot)[f"{page}.html"], "accounts")
    if page == "health":
        assert re.search(r'<span class="count">read-only</span>', out["rules"])
        assert "self-heal" not in out["rules"] and "mc-a-" not in out["rules"]


def test_live_pages_carry_no_accounts_markup(base: dict) -> None:
    pages = render_pages(_with(base, projects=PROJECTS))
    for name in LIVE_PAGES:
        assert "mc-a-" not in pages[name] and "mc-accounts" not in pages[name], name


def test_accounts_loads_no_external_asset(base: dict) -> None:
    snapshot = _with(base, projects=PROJECTS)
    for name, text in (("accounts.html", _page(snapshot)), ("main", accounts.main(snapshot)), ("CSS", accounts.CSS),
                       ("SCRIPT", accounts.SCRIPT)):
        for pattern in EXTERNAL if name == "accounts.html" else [*EXTERNAL, r"\sstyle="]:
            assert not re.search(pattern, text), (name, pattern)


def test_every_new_css_rule_is_scoped_to_the_accounts_page() -> None:
    rules = _top_level_rules(read_asset("css/accounts.css"))
    assert rules
    for selector, _ in rules:
        for part in selector.split(","):
            assert re.search(r"\.mc-a-|#mc-accounts\b", part), part
