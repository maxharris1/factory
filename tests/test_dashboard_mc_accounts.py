from __future__ import annotations

import contextlib
import copy
from dataclasses import replace
import hashlib
from html import unescape
import json
import re
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml

from lib import account_doctor, heal, health, lane_limit, machines_yml, role_router, routing_settings, settings_apply, usage_readings
from lib.dashboard import collect_snapshot, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_page import render_page
from lib.dashboard_pages import accounts
from lib.dashboard_static import read_asset
from lib.dispatch.helpers import _router_picks
from tests import dashboard_test_support as live_editor
from tests import dashboard_test_support as legacy
from tests.test_dashboard import add_job, make_db
from tests.dashboard_test_support import (
    POLL_HARNESS,
    POLLING as EVALS_POLLING,
    _dom,
    _full_width_selectors,
    _inner,
    _section,
    _snapshot,
    needs_node,
    run_harness,
)
from tests.test_dashboard_machine import EXTERNAL, _text, _top_level_rules
from tests.test_dashboard_pixelstrip import _node as _px_node
from tests.test_dashboard_report import SCORECARD_SAMPLE, _bundle, _served
from tests.test_dashboard_static import _serve
from tests.test_dashboard_tickets import _css_selectors
from tests.test_dispatcher import ticket
from tests.test_remote_start import config_of
from tests.test_routing_review_off import ROUTED

ROOT = Path(__file__).resolve().parent.parent
PACK = Path(__file__).parent / "fixtures" / "dashboard_accounts" / "status.json"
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
    return render_page(snapshot, "accounts.html")


def test_accounts_frame_has_the_machine_head_with_accounts_current(base: dict) -> None:
    html = _page(base)
    nav = re.search(r'<nav class="mc-m-sub" aria-label="Machine">(.*?)</nav>', html, flags=re.S).group(1)
    assert re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+).*?</a>', nav) == [
        ("machine.html", "", "Health and devices"),
        ("accounts.html", ' aria-current="page"', "Accounts"),
        ("accounts.html#routing", "", "Routing"),
        ("accounts.html#rules", "", "Rules"),
    ]
    assert html.count("<h1") == 1 and '<h1 class="mc-m-title">Machine</h1>' in html
    assert "mc-m-tag" not in html and "mc-todo" not in html
    assert re.findall(r'<section class="panel" id="([^"]+)"', html) == [
        "mc-accounts", "routing", "mc-a-scorecard", "rules"]
    assert _text(_section(html, "mc-accounts")).startswith(
        "Accounts0 accounts · click any device to inspect or sign in+ Add account")


def test_the_accounts_count_reads_the_snapshot(base: dict) -> None:
    assert accounts.main(base) in _page(base)
    one = _text(_section(accounts.main(_with(base, accounts=[{"name": "a"}])), "mc-accounts"))
    two = _text(_section(accounts.main(_with(base, accounts=[{"name": "a"}, {"name": "b"}])), "mc-accounts"))
    assert one.startswith("Accounts1 account · ") and two.startswith("Accounts2 accounts · ")


@pytest.fixture
def accounts_needing_attention(base: dict) -> dict:
    return _with(base, accounts=[
        {"id": "claude-b", "harness": "claude", "signed_in_on": [
            {"device": "mac", "status": "signed-out", "signin_supported": False,
             "signin_href": "accounts.html#signin=claude-b@mac", "token": "SYNTHETIC_TOKEN"},
            {"device": "mac", "held": True, "signin_href": "SYNTHETIC_DUPLICATE"},
            {"device": "pc", "held": True, "status": "ok", "signin_href": "accounts.html#signin=claude-b@pc",
             "hold_reason": "SYNTHETIC_DIAGNOSTIC", "fingerprint": "SYNTHETIC_FINGERPRINT"},
            {"device": "healthy", "status": "ok"},
        ]},
        {"id": "codex-b", "harness": "codex", "signed_in_on": [
            {"device": "pc", "status": "signed-out", "signin_href": "accounts.html#signin=claude-b@pc"},
            {"device": "<box>", "held": True, "signin_href": "accounts.html#signin=codex-b@<box>"},
            {"device": "runner", "held": True, "signin_href": "SYNTHETIC_ACTION"},
            {"device": "laptop", "held": True},
        ]},
    ])


def test_accounts_alert_rows_show_only_the_pair_status_and_valid_action(accounts_needing_attention: dict) -> None:
    html = _page(accounts_needing_attention)
    assert "SYNTHETIC_" not in html
    panel = _section(html, "mc-accounts")
    rows = re.findall(r"<li\b[^>]*>(.*?)</li>", panel)
    assert [[unescape(text) for text in re.findall(r">([^<>]+)<", row)] for row in rows] == [
        ["claude-b@mac", "signed out", "Sign in"],
        ["claude-b@pc", "needs attention", "Sign in"],
        ["codex-b@pc", "signed out"],
        ["codex-b@<box>", "needs attention"],
        ["codex-b@runner", "needs attention"],
        ["codex-b@laptop", "needs attention"],
    ]
    assert re.findall(r'href="([^"]*)"', rows[0]) == ["accounts.html#signin=claude-b@mac"]
    assert re.findall(r'href="([^"]*)"', rows[1]) == ["accounts.html#signin=claude-b@pc"]
    assert all("<a " not in row for row in rows[2:])


@needs_node
def test_accounts_alert_poll_matches_server_through_recovery(tmp_path: Path, accounts_needing_attention: dict) -> None:
    mixed = accounts_needing_attention
    partial = _with(mixed, generated_at_epoch=mixed["generated_at_epoch"] + 2)
    for account in partial["accounts"]:
        for entry in account["signed_in_on"]:
            if (account["id"], entry["device"]) != ("claude-b", "pc"):
                entry.update(status="ok", held=False)
    healthy = _with(partial, generated_at_epoch=partial["generated_at_epoch"] + 2)
    for account in healthy["accounts"]:
        for entry in account["signed_in_on"]:
            entry.update(status="ok", held=False)

    ids = ["mc-accounts", "mc-accounts-n"]
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(mixed)["app.js"], mixed, "accounts", ids,
                      [["snap", ids], ["poll", partial], ["snap", ids], ["poll", healthy], ["snap", ids]])
    panels = [step["snap"]["mc-accounts"].replace("</input>", "") for step in out["steps"] if "snap" in step]
    assert panels == [_inner(_page(snapshot), "mc-accounts") for snapshot in (mixed, partial, healthy)]
    assert all("SYNTHETIC_" not in panel for panel in panels)
    partial_alerts = re.findall(r'<li class="mc-a-alert">(.*?)</li>', panels[1])
    assert len(partial_alerts) == 1
    assert re.findall(r'href="([^"]+)"', partial_alerts[0]) == ["accounts.html#signin=claude-b@pc"]

    recovered = panels[2]
    assert 'class="mc-a-alert"' not in recovered
    assert 'href="accounts.html#signin=' not in recovered
    assert re.findall(r'<b class="mc-a-id">([^<]+)</b>', recovered) == ["claude-b", "codex-b"]
    assert _parse_account_squares(recovered, "claude-b") == [("mac", "ok"), ("pc", "ok"), ("healthy", "ok")]
    assert _parse_account_squares(recovered, "codex-b") == [
        ("pc", "ok"), ("<box>", "ok"), ("runner", "ok"), ("laptop", "ok"),
    ]
    assert out["text"]["mc-accounts-n"] == "0" and out["hidden"]["mc-accounts-n"]
    assert 'id="mc-accounts-n" hidden aria-hidden="true">0</span>' in _page(healthy)


def _cand(harness: str, model: str | None, effort: str | None, configured: str | None = None, rank: int = 1) -> dict:
    return {
        "rank": rank,
        "harness": harness,
        "model": model,
        "family": harness,
        "effort": effort,
        "configured": effort if configured is None else configured,
    }


def _seat(model: str | None, *, listed: bool = True, on: bool = True, share: int | None = None,
          flag: str | None = None) -> dict:
    return {"model": model, "listed": listed, "on": on, "share": share, "flag": flag}


def _routing_snapshot(
    base: dict,
    *,
    budget: str = "low",
    ceiling: str = "medium",
    roles: list[dict] | None = None,
    editor_rows: list[dict] | None = None,
    mix: dict | None = None,
    routing_state: str = "ok",
    editor_state: str = "ok",
    errors: list[str] | None = None,
) -> dict:
    default_roles = [
        {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
            _cand("gemini", "gem-alpha", "medium", "xhigh", 1),
            _cand("claude", "cla-alpha", "low", "high", 2),
        ]},
        {"role": "build:bug", "source": "roles", "launch": "dispatcher", "candidates": [
            _cand("codex", "cdx-bug", "low", "xhigh", 1),
        ]},
        {"role": "build:perf", "source": "roles", "launch": "dispatcher", "candidates": [
            _cand("cursor", "cur-perf", "low", "high", 1),
        ]},
        {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
            _cand("claude", "cla-rev", "high", "xhigh", 1),
            _cand("codex", "cdx-rev", "medium", "high", 2),
        ]},
        {"role": "plan", "source": "roles", "launch": "dispatcher", "candidates": [
            _cand("gemini", "gem-plan", "medium", "xhigh", 1),
            _cand("claude", "cla-plan", "low", "high", 2),
            _cand("codex", "cdx-plan", "medium", "medium", 3),
        ]},
        {"role": "plan:light", "source": "roles", "launch": "dispatcher", "candidates": [
            _cand("codex", "light-only-model", "low", "low", 1),
        ]},
        {"role": "orchestrate", "source": "roles", "launch": "waiter-orchestrator.yml", "candidates": [
            _cand("codex", "cdx-orch", "medium", "high", 1),
            _cand("gemini", "gem-orch", "low", "medium", 2),
        ]},
        {"role": "qa", "source": "roles", "launch": "factory.md", "candidates": [
            _cand("cursor", "cur-qa", "low", "high", 1),
            _cand("claude", "cla-qa", "medium", "medium", 2),
        ]},
    ]
    default_editor = [
        {"harness": "claude", "difficulty": "hard",
         "build": _seat("cla-alpha", share=60), "review": _seat("cla-rev", share=70)},
        {"harness": "gemini", "difficulty": "easy",
         "build": _seat("gem-alpha", share=40), "review": _seat("gem-rev", listed=False, on=False)},
        {"harness": "codex", "difficulty": "any",
         "build": _seat("cdx-bug", share=0), "review": _seat("cdx-rev", share=30)},
        {"harness": "cursor", "difficulty": "any",
         "build": _seat("cur-perf", on=False), "review": _seat(None, listed=False, on=False)},
    ]
    routing = (
        {"state": "ok", "budget": budget, "ceiling": ceiling, "waiters": {}, "unrouted": [],
         "roles": default_roles if roles is None else roles}
        if routing_state == "ok"
        else {"state": routing_state, "roles": [], "waiters": {}, **({"errors": errors or []} if routing_state == "invalid" else {})}
    )
    resolved_mix = {"version": 7, "saved_at": 1765000200} if mix is None else mix
    editor = {
        "state": editor_state,
        "version": resolved_mix.get("version") if isinstance(resolved_mix, dict) else None,
        "saved_by": None,
        "saved_at": resolved_mix.get("saved_at") if isinstance(resolved_mix, dict) else None,
        "rows": (default_editor if editor_rows is None else editor_rows) if editor_state == "ok" else [],
        "audit": [],
        "live": {"state": "missing", "since": None, "computed_at": None, "roles": None},
    }
    return _with(
        base,
        routing=routing,
        routing_editor=editor,
        mix=resolved_mix,
    )


SCORECARD = "mc-a-scorecard"
SCORE_LABELS = ["role", "harness", "model", "effort", "jobs", "tickets", "r1 approve",
                "avg rounds", "fail rate", "exit-0 fail", "avg tokens", "median time", "shadow $/ticket"]
SCORE_ROWS = [
    dict(SCORECARD_SAMPLE[0], model="retired<&>"),
    dict(SCORECARD_SAMPLE[1], role="build", harness="claude", model="retired<&>", fail_pct=None),
]


def _scorecard(snapshot: dict) -> str:
    return _inner(_page(snapshot), SCORECARD)


def _score_values(markup: str) -> list[list[str]]:
    assert not re.search(r"<(?:input|button|select|form|textarea)\b", markup)
    rows = []
    for body in re.findall(r"<dl\b[^>]*>(.*?)</dl>", markup, re.S):
        cells = re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", body)
        assert [label for label, _ in cells] == SCORE_LABELS
        rows.append([unescape(value) for _, value in cells])
    return rows


def test_routing_scorecard_renders_weekly_results(base: dict) -> None:
    bundle = dict(_bundle({}), model_scorecard=SCORE_ROWS)
    markup = _scorecard(_with(base, evals=bundle))
    assert "RSI Outcome Scorecard" in markup and "week of 2026-11-23" in markup
    assert _score_values(markup) == [
        ["build", "claude", "retired<&>", "high", "24", "12", "62.5%", "1.5", "12.5%", "12.5%", "1,001", "1m 35s", "$0.13"],
        ["build", "claude", "retired<&>", "medium", "10", "5", "0.0%", "0.0", "unknown", "unknown", "unknown", "0s", "$0.00"],
    ]
    assert "No model scorecard yet." in _scorecard(_with(base, evals=None))
    empty = _scorecard(_with(base, evals=dict(bundle, model_scorecard=[])))
    assert "No scored jobs in the latest weekly report." in empty


def _scorecard_harness(markup: str) -> str:
    seed = """
function seed(child) {
  if (typeof child === 'string') return new Text(child);
  const node = new Node(child.tag);
  Object.entries(child.attrs).forEach(([key, value]) => node.setAttribute(key, value));
  child.kids.forEach(kid => node.appendChild(seed(kid)));
  return node;
}
const score = ids['mc-a-scorecard'];
const requests = [];
const fetchPage = global.fetch;
global.fetch = (url, opts) => { requests.push(url); return fetchPage(url, opts); };
"""
    seed += f"score.replaceChildren(...{json.dumps(_dom(markup)['kids'])}.map(seed));"
    return (EVALS_POLLING.replace("eval(script);", seed + "\neval(script);")
            .replace("steps.push({record: arg,", "steps.push({record: arg, routing: ids.routing.textContent,"
                     "score: score.children.map(c => c.html()).join(''),")
            .replace("{fetches, steps,", "{fetches, requests, steps,"))


@needs_node
def test_routing_scorecard_preserves_ssr_until_each_accepted_sidecar(tmp_path: Path, base: dict) -> None:
    status = _routing_snapshot(base)
    status.pop("evals", None)
    epoch = status["generated_at_epoch"]
    first = dict(_bundle({}), model_scorecard=SCORE_ROWS)
    changed = dict(first, model_scorecard=[dict(row, jobs=1200) for row in reversed(SCORE_ROWS)])
    old = _scorecard(_with(status, evals=first))
    new = _scorecard(_with(status, evals=changed))
    assert [row[3:5] for row in _score_values(new)] == [["medium", "1,200"], ["high", "1,200"]]

    empty = dict(first, model_scorecard=[])
    actions = [
        ["poll", {"generated_at_epoch": epoch + 1}], ["click", {"attr": {"data-role": "review"}}], ["record", "held"],
        ["release", None], ["record", "updated"],
        ["serve", {"status": 404}], ["poll", {"generated_at_epoch": epoch + 2}], ["record", "missing"],
        ["serve", _served(first, epoch)], ["poll", {"generated_at_epoch": epoch + 3}], ["record", "stale"],
        ["serve", _served(empty, epoch + 4)], ["poll", {"generated_at_epoch": epoch + 4}], ["record", "empty"],
        ["serve", _served(_bundle({}), epoch + 5)], ["poll", {"generated_at_epoch": epoch + 5}], ["record", "absent"],
    ]
    result = run_harness(
        tmp_path, _scorecard_harness(old), render_static_assets(status)["app.js"], status, "accounts",
        ["routing", SCORECARD], actions, evals=dict(_served(changed, epoch + 1), hold=True),
    )
    seen = {step["record"]: step for step in result["steps"] if "record" in step}
    assert "cla-rev" in seen["held"]["routing"]
    assert seen["held"]["score"] == old
    assert seen["updated"]["score"] == seen["missing"]["score"] == seen["stale"]["score"] == new
    assert seen["empty"]["score"] == _scorecard(_with(status, evals=empty))
    assert seen["absent"]["score"] == _scorecard(_with(status, evals=_bundle({})))
    assert "/api/settings" not in result["requests"]
    assert result["evals"] >= 5


def _routing_rows(html: str) -> list[dict[str, object]]:
    rows = []
    pattern = re.compile(
        r'<div class="mc-a-rt-row mc-a-rt-seat-([a-z_]+)" data-harness="([^"]+)">(.*?)</div>',
        flags=re.S,
    )
    for seat_kind, harness, body in pattern.findall(html):
        model = re.search(r'<span class="mc-a-rt-field mc-a-rt-model">([^<]*)</span>', body)
        effort = re.search(r'<span class="mc-a-rt-field mc-a-rt-effort">([^<]*)</span>', body)
        lean = re.search(r'<span class="mc-a-rt-field mc-a-rt-lean">([^<]*)</span>', body)
        val = re.search(r'<b class="(mc-a-rt-val[^"]*)">([^<]*)</b>', body)
        inp = re.search(r'<input[^>]*data-field="share"[^>]*value="([^"]*)"', body)
        note = re.search(r'<span class="mc-a-rt-note">([^<]*)</span>', body)
        value_text = (
            unescape(val.group(2)) if val
            else (f"{unescape(inp.group(1))}%" if inp and inp.group(1) != "" else "")
        )
        rows.append({
            "harness": unescape(harness),
            "seat": unescape(seat_kind),
            "model": unescape(model.group(1)) if model else "",
            "effort": unescape(effort.group(1)) if effort else "",
            "lean": unescape(lean.group(1)) if lean else "",
            "value": value_text,
            "note": unescape(note.group(1)) if note else "",
            "live": (val is not None and "mc-a-rt-live" in val.group(1).split()) or (seat_kind == "share"),
        })
    return rows


def test_routing_panel_renders_roles_bars_rule_and_no_edit_controls(base: dict) -> None:
    snap = _routing_snapshot(base)
    routing = _section(_page(snap), "routing")
    text = _text(routing)
    assert text.startswith("Routing: which model does which joblow budget · effort up to medium")
    assert "mix version 7 · saved 2025-12-06 05:50 UTC" in text
    assert re.findall(r'data-role="([^"]+)"', routing) == ["build", "review", "plan", "orchestrate", "qa"]
    assert re.findall(r'data-role="([^"]+)" aria-pressed="true"', routing) == ["build"]
    assert "Out of every 100 build jobs, this is who gets them." in text
    assert "Lean sends a harness the hard tickets, the easy ones, or any." in text
    assert 'href="report.html">Report</a>' in routing
    assert "Report.dc.html" not in routing
    assert "Open the routing editor" not in routing
    assert "<input" not in routing and "<select" not in routing and "<textarea" not in routing
    assert len(re.findall(r"<button\b", routing)) == 5
    assert not re.search(r"\[[^\]]*\]", text)
    assert not re.search(r"\bNEW\b", text)
    for sample in ("claude-opus-5-5", "gemini-4-neon", "gpt-6.2-astra", "gpt-6.2-sol", "▾"):
        assert sample not in text, sample


@needs_node
def test_routing_distinguishes_all_drawn_seat_states(tmp_path: Path, base: dict) -> None:
    snap = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-m", "medium", "high", 1),
                _cand("gemini", "gem-m", "high", "high", 2),
                _cand("codex", "cdx-m", "low", "medium", 3),
                _cand("cursor", "cur-m", "medium", "medium", 4),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-r", "low", "low", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "hard",
             "build": _seat("cla-m", listed=True, on=True, share=60),
             "review": _seat("cla-r", listed=True, on=False, share=None, flag="unmentioned")},
            {"harness": "gemini", "difficulty": "easy",
             "build": _seat("gem-m", listed=True, on=True, share=None),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "codex", "difficulty": "any",
             "build": _seat("cdx-m", listed=True, on=True, share=0),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "cursor", "difficulty": "any",
             "build": _seat("cur-m", listed=True, on=False, share=None, flag=None),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "grok", "difficulty": "any",
             "build": _seat(None, listed=False, on=False, share=15, flag="unlisted"),
             "review": _seat(None, listed=False, on=False)},
        ],
        mix={"version": 11, "saved_at": 1765000200},
    )
    routing = _section(_page(snap), "routing")
    rows = _routing_rows(routing)
    assert [(r["harness"], r["seat"], r["value"], r["note"], r["lean"]) for r in rows] == [
        ("claude", "share", "60%", "60 of every 100 jobs", "hard tickets"),
        ("gemini", "list_order", "list order", "by list order", "easy tickets"),
        ("codex", "fallback", "0%", "fallback only", "any ticket"),
        ("grok", "unlisted", "15%", "no longer in routing.yml", "any ticket"),
    ]
    assert rows[3]["model"] == "unavailable" and rows[3]["effort"] == "unavailable"
    detail_bar = re.search(r'<div class="mc-a-rt-bar mc-a-rt-bar-lg"[^>]*>(.*?)</div>', routing, flags=re.S).group(1)
    assert re.findall(r'class="mc-a-rt-seg ([^"]+)" data-t="(\d+)" data-o="(\d+)">([^<]*)</span>', detail_bar) == [
        ("mc-a-rt-h-claude", "6", "0", "cla-m · 60"),
        ("mc-a-rt-seg-rest", "4", "0", "by list order · 40"),
    ]
    out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "accounts", ["routing"],
        [["press", ["data-role", "review"]]],
    )
    review_rows = _routing_rows(out["html"]["routing"])
    assert review_rows == []
    assert "A reviewer never comes from the builder\u2019s model family" in _text(out["html"]["routing"])


@needs_node
def test_routing_joins_models_and_budget_adjusted_effort_across_roles_and_build_subtypes(
    tmp_path: Path, base: dict,
) -> None:
    snap = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-build-m", "medium", "xhigh", 1),
                _cand("codex", "cdx-default-m", "high", "xhigh", 2),
            ]},
            {"role": "build:bug", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "cdx-bug-m", "low", "xhigh", 1),
            ]},
            {"role": "build:perf", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("cursor", "cur-perf-m", "low", "high", 1),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-review-m", "low", "high", 1),
                _cand("codex", "cdx-review-m", "medium", "xhigh", 2),
            ]},
            {"role": "plan", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-plan-m", "high", "xhigh", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "hard",
             "build": _seat("cla-build-m", share=50),
             "review": _seat("cla-review-m", share=65)},
            {"harness": "codex", "difficulty": "any",
             "build": _seat("cdx-bug-m", share=30),
             "review": _seat("cdx-review-m", share=35)},
            {"harness": "cursor", "difficulty": "easy",
             "build": _seat("cur-perf-m", share=20),
             "review": _seat(None, listed=False, on=False)},
        ],
    )
    server_rows = _routing_rows(_section(_page(snap), "routing"))
    assert [(r["harness"], r["model"], r["effort"]) for r in server_rows] == [
        ("claude", "cla-build-m", "medium"),
        ("codex", "cdx-bug-m", "low"),
        ("cursor", "cur-perf-m", "low"),
    ]
    assert "xhigh" not in _text(_section(_page(snap), "routing"))

    out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "accounts", ["routing"],
        [
            ["press", ["data-role", "review"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "plan"]],
            ["snap", ["routing"]],
        ],
    )
    snaps = [step["snap"]["routing"] for step in out["steps"] if "snap" in step]
    review_rows = _routing_rows(snaps[0])
    assert [(r["harness"], r["model"], r["effort"], r["lean"]) for r in review_rows] == [
        ("claude", "cla-review-m", "low", ""),
        ("codex", "cdx-review-m", "medium", ""),
    ]
    plan_rows = _routing_rows(snaps[1])
    assert [(r["harness"], r["model"], r["effort"], r["value"]) for r in plan_rows] == [
        ("claude", "cla-plan-m", "high", "100%"),
    ]


@needs_node
def test_ordered_roles_use_base_row_file_order_not_subtypes_and_update_on_poll(
    tmp_path: Path, base: dict,
) -> None:
    before = _routing_snapshot(base, mix={"version": 4, "saved_at": 1765000200})
    after = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-v2", "medium", "high", 1),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "cdx-v2", "high", "high", 1),
            ]},
            {"role": "plan", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "cdx-plan-v2", "high", "xhigh", 1),
                _cand("cursor", "cur-plan-v2", "low", "medium", 2),
            ]},
            {"role": "plan:light", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("gemini", "light-v2-ignored", "low", "low", 1),
            ]},
            {"role": "orchestrate", "source": "roles", "launch": "waiter-orchestrator.yml", "candidates": [
                _cand("cursor", "cur-orch-v2", "medium", "medium", 1),
                _cand("claude", "cla-orch-v2", "low", "high", 2),
            ]},
            {"role": "qa", "source": "roles", "launch": "factory.md", "candidates": [
                _cand("gemini", "gem-qa-v2", "medium", "high", 1),
                _cand("codex", "cdx-qa-v2", "low", "low", 2),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "any",
             "build": _seat("cla-v2", share=100), "review": _seat(None, listed=False, on=False)},
            {"harness": "codex", "difficulty": "any",
             "build": _seat(None, listed=False, on=False), "review": _seat("cdx-v2", share=100)},
        ],
        mix={"version": 5, "saved_at": 1765086600},
    )
    after["generated_at_epoch"] += 5
    out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(before)["app.js"], before, "accounts", ["routing"],
        [
            ["press", ["data-role", "plan"]],
            ["snap", ["routing"]],
            ["poll", after],
            ["snap", ["routing"]],
            ["press", ["data-role", "orchestrate"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "qa"]],
            ["snap", ["routing"]],
        ],
    )
    snaps = [step["snap"]["routing"] for step in out["steps"] if "snap" in step]

    plan_before = snaps[0]
    assert [(r["harness"], r["model"], r["effort"], r["value"], r["note"]) for r in _routing_rows(plan_before)] == [
        ("gemini", "gem-plan", "medium", "100%", "100 of every 100 jobs"),
        ("claude", "cla-plan", "low", "0%", "fallback only"),
        ("codex", "cdx-plan", "medium", "0%", "fallback only"),
    ]
    assert "gem-plan · 100" in plan_before
    assert "light-only-model" not in plan_before
    assert "A share of 0 is a fallback" in _text(plan_before)
    assert "<input" not in plan_before and "<select" not in plan_before
    assert len(re.findall(r"<button\b", plan_before)) == 5

    plan_after = snaps[1]
    assert re.findall(r'data-role="([^"]+)" aria-pressed="true"', plan_after) == ["plan"]
    assert [(r["harness"], r["model"], r["effort"], r["value"]) for r in _routing_rows(plan_after)] == [
        ("codex", "cdx-plan-v2", "high", "100%"),
        ("cursor", "cur-plan-v2", "low", "0%"),
    ]
    assert "cdx-plan-v2 · 100" in plan_after
    assert "light-v2-ignored" not in plan_after
    assert "mix version 5 · saved 2025-12-07 05:50 UTC" in _text(plan_after)

    orch_after = snaps[2]
    assert [(r["harness"], r["model"], r["value"]) for r in _routing_rows(orch_after)] == [
        ("cursor", "cur-orch-v2", "100%"),
        ("claude", "cla-orch-v2", "0%"),
    ]
    assert "cur-orch-v2 · 100" in orch_after

    qa_after = snaps[3]
    assert [(r["harness"], r["model"], r["value"]) for r in _routing_rows(qa_after)] == [
        ("gemini", "gem-qa-v2", "100%"),
        ("codex", "cdx-qa-v2", "0%"),
    ]
    assert "gem-qa-v2 · 100" in qa_after


@needs_node
def test_routing_tracked_defaults_missing_invalid_and_escaped_states(tmp_path: Path, base: dict) -> None:
    defaults_snap = _routing_snapshot(base, mix={"version": None, "saved_at": None})
    assert "tracked defaults · not saved yet" in _text(_section(_page(defaults_snap), "routing"))

    saved_default = _routing_snapshot(base, mix={"version": None, "saved_at": 1765000200})
    assert "tracked defaults · saved 2025-12-06 05:50 UTC" in _text(_section(_page(saved_default), "routing"))

    no_time = _routing_snapshot(base, mix={"version": 3, "saved_at": None})
    assert "mix version 3 · save time unavailable" in _text(_section(_page(no_time), "routing"))

    missing_file = _routing_snapshot(base, routing_state="missing", editor_state="missing", mix=None)
    del missing_file["mix"]
    missing_html = _section(_page(missing_file), "routing")
    assert "config/routing.yml not found" in _text(missing_html)
    assert "mix unavailable" in _text(missing_html)

    invalid_file = _routing_snapshot(
        base,
        routing_state="invalid",
        editor_state="invalid",
        errors=['bad <script>alert(1)</script> & "quote"'],
        mix={"version": None, "saved_at": None},
    )
    invalid_html = _section(_page(invalid_file), "routing")
    assert "config/routing.yml is invalid" in _text(invalid_html)
    assert "<script>alert(1)</script>" not in invalid_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in invalid_html

    absent = copy.deepcopy(base)
    absent.pop("routing", None)
    absent.pop("routing_editor", None)
    absent.pop("mix", None)
    absent_html = _section(_page(absent), "routing")
    assert "routing unavailable" in _text(absent_html)
    assert "mix unavailable" in _text(absent_html)
    assert "routing shares unavailable" in _text(absent_html)

    partial = _routing_snapshot(
        base,
        routing_state="missing",
        editor_state="ok",
        editor_rows=[
            {"harness": "claude", "difficulty": None,
             "build": _seat("cla-only", share=100), "review": _seat(None, listed=False, on=False)},
        ],
    )
    partial_rows = _routing_rows(_section(_page(partial), "routing"))
    assert [(r["harness"], r["model"], r["effort"], r["lean"]) for r in partial_rows] == [
        ("claude", "cla-only", "unavailable", "unavailable"),
    ]

    invalid_file["generated_at_epoch"] += 2
    out = _script(tmp_path, absent, "accounts", ["routing"], [["poll", invalid_file]])
    assert out["routing"] == _inner(accounts.main(invalid_file), "routing")
    assert "<script>alert(1)</script>" not in out["routing"]


def test_routing_joins_real_role_matrix_and_editor_with_clamped_effort_and_subtype_seat(
    tmp_path: Path, base: dict,
) -> None:
    routing_yml = tmp_path / "routing.yml"
    routing_yml.write_text(
        "\n".join([
            "budget: small",
            "roles:",
            "  build:",
            "    - harness: claude",
            "      model: claude-b-real",
            "      effort: xhigh",
            "  build:perf:",
            "    - harness: cursor",
            "      model: claude-perf-real",
            "      effort: high",
            "  review:",
            "    - harness: codex",
            "      model: gpt-r-real",
            "      effort: high",
            "    - harness: claude",
            "      model: claude-r-real",
            "      effort: low",
            "  plan:",
            "    - harness: gemini",
            "      model: gemini-p-real",
            "      effort: xhigh",
            "    - harness: claude",
            "      model: claude-p-real",
            "      effort: high",
            "  orchestrate:",
            "    - harness: codex",
            "      model: gpt-o-real",
            "      effort: high",
            "  qa:",
            "    - harness: cursor",
            "      model: gpt-q-real",
            "      effort: high",
            "",
        ]),
        encoding="utf-8",
    )
    conn = sqlite3.connect(":memory:")
    try:
        snap = _with(
            base,
            routing=role_router.role_matrix(routing_yml),
            routing_editor=routing_settings.editor(conn, routing_yml, now=1765000200.0),
            mix=routing_settings.mix(conn),
        )
    finally:
        conn.close()
    routing = _section(_page(snap), "routing")
    assert "small budget · effort up to medium" in _text(routing)
    assert "tracked defaults · not saved yet" in _text(routing)
    assert [(r["harness"], r["model"], r["effort"], r["seat"]) for r in _routing_rows(routing)] == [
        ("claude", "claude-b-real", "medium", "list_order"),
        ("cursor", "claude-perf-real", "medium", "list_order"),
    ]
    assert "xhigh" not in _text(routing)


def test_saved_ordered_pool_ssr(tmp_path: Path) -> None:
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    pools = {
        "plan": [
            {"harness": "codex", "model": "gpt-6.2-sol", "effort": "max"},
            {"harness": "claude", "model": "claude-sonnet-5-5", "effort": "low"},
        ],
        "orchestrate": [
            {"harness": "gemini", "model": "gemini-3.8-flash", "effort": "high"},
            {"harness": "codex", "model": "gpt-6.2-astra", "effort": "xhigh"},
        ],
        "qa": [{"harness": "claude", "model": "claude-haiku-5-5", "effort": "medium"}],
    }
    baseline = accounts.routing_model(live_editor.routing_snapshot(db, log, yml))
    saved = live_editor._save(
        db, yml, "saved-ordered", {"shares": live_editor.OVERRIDE, "pools": pools}, expect=None,
    )
    assert saved.result == "applied"
    view = accounts.routing_model(live_editor.routing_snapshot(db, log, yml))
    for role, pool in pools.items():
        panel = accounts.routing_panel(view, selected=role)
        rows = _routing_rows(panel)
        assert [{key: row[key] for key in ("harness", "model", "effort")} for row in rows] == pool
        assert [row["value"] for row in rows] == ["100%", "0%"][:len(pool)]
        first = pool[0]
        assert _parse_routing_detail(panel)["segments"] == [
            ("mc-a-rt-h-" + first["harness"], 100, first["model"] + " · 100"),
        ]
        assert _parse_role_buttons(panel)[role]["summary"] == f"{first['harness']} 100"
        assert "<select" not in panel and "data-op=" not in panel and "data-move=" not in panel
    assert live_editor._reset(db, yml, "reset-ordered", expect=saved.row).result == "applied"
    reset = accounts.routing_model(live_editor.routing_snapshot(db, log, yml))
    for role in pools:
        panel = accounts.routing_panel(reset, selected=role)
        default_panel = accounts.routing_panel(baseline, selected=role)
        assert "tracked defaults" in panel
        assert _routing_rows(panel) == _routing_rows(default_panel)
        assert _parse_routing_detail(panel) == _parse_routing_detail(default_panel)


@needs_node
def test_ordered_roles_describe_configured_preference_without_headroom_assignment_promise(
    tmp_path: Path, base: dict,
) -> None:
    snap = _with(
        base,
        routing=role_router.role_matrix(ROOT / "config/routing.yml"),
        routing_editor={"state": "ok", "version": None, "rows": [], "pools": {}, "catalog": {}},
        mix={"version": None, "saved_at": None},
    )
    model = accounts.routing_model(snap)
    forbidden = (
        "takes every",
        "takes the job",
        "with headroom takes",
        "only when those above have no headroom",
        "no headroom",
    )
    extra_views = [rv for rv in model.roles if rv.role in ("plan", "orchestrate", "qa")]
    assert [rv.role for rv in extra_views] == ["plan", "orchestrate", "qa"]
    for rv in extra_views:
        assert rv.drawn is True
        assert ("factory.md qa.runners order" if rv.role == "qa" else "A share of 0 is a fallback") in rv.rule
        assert rv.segments[0].label.endswith(" · 100")
        assert rv.rows[0].value == "100%"
        surfaces = [rv.lead, rv.rule, *(row.note for row in rv.rows)]
        for text in surfaces:
            low = text.lower()
            for phrase in forbidden:
                assert phrase not in low, (rv.role, phrase, text)

    out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "accounts", ["routing"],
        [
            ["press", ["data-role", "plan"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "orchestrate"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "qa"]],
            ["snap", ["routing"]],
        ],
    )
    snaps = [step["snap"]["routing"] for step in out["steps"] if "snap" in step]
    for role, html in zip(("plan", "orchestrate", "qa"), snaps):
        low = _text(html).lower()
        assert ("factory.md qa.runners order" if role == "qa" else "a share of 0 is a fallback") in low, role
        for phrase in forbidden:
            assert phrase not in low, (role, phrase)
        rows = _routing_rows(html)
        assert rows and rows[0]["value"] == "100%"
        assert " · 100" in html


@needs_node
def test_tracked_defaults_show_unassigned_remainder_by_list_order_without_saved_override_drift(
    tmp_path: Path, base: dict,
) -> None:
    routing_yml = tmp_path / "routing.yml"
    routing_yml.write_text(
        "\n".join([
            "budget: medium",
            "shares:",
            "  gemini:",
            "    build: 0.25",
            "roles:",
            "  build:",
            "    - harness: gemini",
            "      model: gemini-review-probe",
            "  review:",
            "    - harness: codex",
            "      model: gpt-6.2-sol",
            "",
        ]),
        encoding="utf-8",
    )
    conn = sqlite3.connect(":memory:")
    try:
        snap = _with(
            base,
            routing=role_router.role_matrix(routing_yml),
            routing_editor=routing_settings.editor(conn, routing_yml, now=1765000200.0),
            mix=routing_settings.mix(conn),
        )
    finally:
        conn.close()

    model = accounts.routing_model(snap)
    build_view = model.roles[0]
    assert build_view.summary == "gemini 25 · 75 by list order"
    assert [(s.harness, s.pct, s.label, s.kind) for s in build_view.segments] == [
        ("gemini", 25, "gemini-review-probe · 25", "harness"),
        ("rest", 75, "by list order · 75", "rest"),
    ]

    out = _script(tmp_path, snap, "accounts", ["routing"])
    assert out["routing"] == _inner(accounts.main(snap), "routing")
    build_bar = re.search(r'<div class="mc-a-rt-bar mc-a-rt-bar-lg"[^>]*>(.*?)</div>', out["routing"], flags=re.S).group(1)
    assert re.findall(r'class="mc-a-rt-seg ([^"]+)" data-t="(\d+)" data-o="(\d+)">([^<]*)</span>', build_bar) == [
        ("mc-a-rt-h-gemini", "2", "5", "gemini-review-probe · 25"),
        ("mc-a-rt-seg-rest", "7", "5", "by list order · 75"),
    ]
    assert "gemini 25 · 75 by list order" in _text(out["routing"])

    review_yml = tmp_path / "routing_review.yml"
    review_yml.write_text(
        "\n".join([
            "budget: medium",
            "shares:",
            "  gemini:",
            "    build: 0.25",
            "    review: 0.40",
            "roles:",
            "  build:",
            "    - harness: gemini",
            "      model: gemini-review-probe",
            "  review:",
            "    - harness: gemini",
            "      model: gemini-review-probe",
            "",
        ]),
        encoding="utf-8",
    )
    conn = sqlite3.connect(":memory:")
    try:
        review_snap = _with(
            base,
            routing=role_router.role_matrix(review_yml),
            routing_editor=routing_settings.editor(conn, review_yml, now=1765000200.0),
            mix=routing_settings.mix(conn),
        )
    finally:
        conn.close()
    review_view = accounts.routing_model(review_snap).roles[1]
    assert review_view.summary == "gemini 40 · 60 by list order"
    assert [(s.harness, s.pct, s.label, s.kind) for s in review_view.segments] == [
        ("gemini", 40, "gemini-review-probe · 40", "harness"),
        ("rest", 60, "by list order · 60", "rest"),
    ]
    review_out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(review_snap)["app.js"], review_snap, "accounts", ["routing"],
        [["press", ["data-role", "review"]]],
    )
    review_bar = re.search(
        r'<div class="mc-a-rt-bar mc-a-rt-bar-lg"[^>]*>(.*?)</div>', review_out["html"]["routing"], flags=re.S,
    ).group(1)
    assert re.findall(r'class="mc-a-rt-seg ([^"]+)" data-t="(\d+)" data-o="(\d+)">([^<]*)</span>', review_bar) == [
        ("mc-a-rt-h-gemini", "4", "0", "gemini-review-probe · 40"),
        ("mc-a-rt-seg-rest", "6", "0", "by list order · 60"),
    ]
    assert "gemini 40 · 60 by list order" in _text(review_out["html"]["routing"])

    drifted = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-m", "medium", "high", 1),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "cdx-r", "medium", "high", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "hard",
             "build": _seat("cla-m", listed=True, on=True, share=60),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "grok", "difficulty": "any",
             "build": _seat(None, listed=False, on=False, share=40, flag="unlisted"),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "codex", "difficulty": "any",
             "build": _seat(None, listed=False, on=False),
             "review": _seat("cdx-r", listed=True, on=True, share=100)},
        ],
        mix={"version": 9, "saved_at": 1765000200},
    )
    drifted_build = accounts.routing_model(drifted).roles[0]
    assert drifted_build.summary == "claude 60"
    assert [(s.harness, s.pct, s.kind) for s in drifted_build.segments] == [("claude", 60, "harness")]
    drifted_js = _script(tmp_path, drifted, "accounts", ["routing"])
    assert drifted_js["routing"] == _inner(accounts.main(drifted), "routing")
    assert "by list order" not in _text(drifted_js["routing"])


@needs_node
def test_tracked_defaults_sub_half_percent_share_shows_by_list_order_not_fallback(
    tmp_path: Path, base: dict,
) -> None:
    def _from_yml(name: str, lines: list[str]) -> dict:
        yml = tmp_path / name
        yml.write_text("\n".join(lines) + "\n", encoding="utf-8")
        conn = sqlite3.connect(":memory:")
        try:
            return _with(
                base,
                routing=role_router.role_matrix(yml),
                routing_editor=routing_settings.editor(conn, yml, now=1765000200.0),
                mix=routing_settings.mix(conn),
            )
        finally:
            conn.close()

    build_snap = _from_yml("build_small.yml", [
        "budget: medium",
        "shares:",
        "  gemini:",
        "    build: 0.004",
        "roles:",
        "  build:",
        "    - harness: gemini",
        "      model: gemini-small-share",
        "  review:",
        "    - harness: codex",
        "      model: gpt-6.2-sol",
    ])
    build_view = accounts.routing_model(build_snap).roles[0]
    assert any(s.kind == "rest" and s.pct == 100 for s in build_view.segments)
    assert [(s.harness, s.pct, s.label, s.kind) for s in build_view.segments] == [
        ("rest", 100, "by list order", "rest"),
    ]
    assert build_view.summary == "by list order"
    assert [(r.harness, r.seat_kind, r.value, r.note, r.live) for r in build_view.rows] == [
        ("gemini", "share", "<1%", "fewer than 1 of every 100 jobs", True),
    ]
    assert "fallback only" not in build_view.summary
    build_ssr = _section(_page(build_snap), "routing")
    assert "fallback only" not in build_ssr

    build_out = _script(tmp_path, build_snap, "accounts", ["routing"])
    assert build_out["routing"] == _inner(accounts.main(build_snap), "routing")
    build_bar = re.search(
        r'<div class="mc-a-rt-bar mc-a-rt-bar-lg"[^>]*>(.*?)</div>', build_out["routing"], flags=re.S,
    ).group(1)
    assert re.findall(r'class="mc-a-rt-seg ([^"]+)" data-t="(\d+)" data-o="(\d+)">([^<]*)</span>', build_bar) == [
        ("mc-a-rt-seg-rest", "10", "0", "by list order"),
    ]
    assert "fallback only" not in _text(build_out["routing"])

    review_snap = _from_yml("review_small.yml", [
        "budget: medium",
        "shares:",
        "  gemini:",
        "    review: 0.004",
        "roles:",
        "  build:",
        "    - harness: codex",
        "      model: gpt-6.2-sol",
        "  review:",
        "    - harness: gemini",
        "      model: gemini-small-share",
    ])
    review_view = accounts.routing_model(review_snap).roles[1]
    assert any(s.kind == "rest" and s.pct == 100 for s in review_view.segments)
    assert [(s.harness, s.pct, s.label, s.kind) for s in review_view.segments] == [
        ("rest", 100, "by list order", "rest"),
    ]
    assert review_view.summary == "by list order"
    assert [(r.harness, r.seat_kind, r.value, r.note, r.live) for r in review_view.rows] == [
        ("gemini", "share", "<1%", "fewer than 1 of every 100 jobs", True),
    ]
    assert "fallback only" not in _section(_page(review_snap), "routing")
    review_out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(review_snap)["app.js"], review_snap, "accounts", ["routing"],
        [["press", ["data-role", "review"]]],
    )
    review_bar = re.search(
        r'<div class="mc-a-rt-bar mc-a-rt-bar-lg"[^>]*>(.*?)</div>', review_out["html"]["routing"], flags=re.S,
    ).group(1)
    assert re.findall(r'class="mc-a-rt-seg ([^"]+)" data-t="(\d+)" data-o="(\d+)">([^<]*)</span>', review_bar) == [
        ("mc-a-rt-seg-rest", "10", "0", "by list order"),
    ]
    assert "fallback only" not in _text(review_out["html"]["routing"])
    assert [(r["harness"], r["seat"], r["value"], r["note"]) for r in _routing_rows(review_out["html"]["routing"])] == [
        ("gemini", "share", "<1%", "fewer than 1 of every 100 jobs"),
    ]

    mixed_snap = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "claude-quarter-share", "medium", "high", 1),
                _cand("gemini", "gemini-small-share", "medium", "high", 2),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "gpt-6.2-sol", "medium", "high", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "hard",
             "build": _seat("claude-quarter-share", listed=True, on=True, share=25),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "gemini", "difficulty": "hard",
             "build": _seat("gemini-small-share", listed=True, on=True, share=0),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "codex", "difficulty": "any",
             "build": _seat(None, listed=False, on=False),
             "review": _seat("gpt-6.2-sol", listed=True, on=True, share=None)},
        ],
        mix={"version": None, "saved_at": None},
    )
    mixed_build = accounts.routing_model(mixed_snap).roles[0]
    assert mixed_build.summary == "claude 25 · 75 by list order"
    assert [(s.harness, s.pct, s.label, s.kind) for s in mixed_build.segments] == [
        ("claude", 25, "claude-quarter-share · 25", "harness"),
        ("rest", 75, "by list order · 75", "rest"),
    ]
    assert [(r.harness, r.seat_kind, r.value, r.note, r.live) for r in mixed_build.rows] == [
        ("claude", "share", "25%", "25 of every 100 jobs", True),
        ("gemini", "share", "<1%", "fewer than 1 of every 100 jobs", True),
    ]
    mixed_out = _script(tmp_path, mixed_snap, "accounts", ["routing"])
    assert mixed_out["routing"] == _inner(accounts.main(mixed_snap), "routing")
    assert "fallback only" not in _text(mixed_out["routing"])

    saved_zero = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-m", "medium", "high", 1),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "cdx-r", "medium", "high", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "any",
             "build": _seat("cla-m", listed=True, on=True, share=0),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "grok", "difficulty": "any",
             "build": _seat(None, listed=False, on=False, share=100, flag="unlisted"),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "codex", "difficulty": "any",
             "build": _seat(None, listed=False, on=False),
             "review": _seat("cdx-r", listed=True, on=True, share=100)},
        ],
        mix={"version": 9, "saved_at": 1765000200},
    )
    saved_zero_build = accounts.routing_model(saved_zero).roles[0]
    assert saved_zero_build.summary == "fallback only"
    assert saved_zero_build.segments == ()
    assert [(r.harness, r.seat_kind, r.value, r.note, r.live) for r in saved_zero_build.rows] == [
        ("claude", "fallback", "0%", "fallback only", False),
        ("grok", "unlisted", "100%", "no longer in routing.yml", False),
    ]
    saved_zero_out = _script(tmp_path, saved_zero, "accounts", ["routing"])
    assert saved_zero_out["routing"] == _inner(accounts.main(saved_zero), "routing")
    assert "fallback only" in _text(saved_zero_out["routing"])
    assert "by list order" not in _text(saved_zero_out["routing"])


@needs_node
def test_positive_sub_percent_tracked_default_share_never_reads_as_zero_fallback(
    tmp_path: Path, base: dict,
) -> None:
    routing_yml = tmp_path / "routing.yml"
    yml_text = "\n".join([
        "shares:",
        "  gemini:",
        "    build: 0.004",
        "roles:",
        "  build:",
        "    - harness: codex",
        "    - harness: gemini",
        "  review:",
        "    - harness: claude",
        "",
    ])
    routing_yml.write_text(yml_text, encoding="utf-8")

    config, findings = role_router.parse_routing_yml(yml_text)
    assert config is not None and not findings
    drawn = role_router.draw(
        "build",
        role_router.TicketFacts("org/project", 350, "high", True),
        role_router.defaults_table(config),
        config.roles["build"],
        {},
        shares=config.shares,
    )
    assert drawn is not None
    assert drawn.harness == "gemini"
    assert drawn.picked is True
    assert drawn.share == 0.004

    conn = sqlite3.connect(":memory:")
    try:
        snap = _with(
            base,
            routing=role_router.role_matrix(routing_yml),
            routing_editor=routing_settings.editor(conn, routing_yml, now=1),
            mix=routing_settings.mix(conn),
        )
    finally:
        conn.close()

    expected_rows = [
        ("codex", "list_order", "list order", "by list order", True),
        ("gemini", "share", "<1%", "fewer than 1 of every 100 jobs", True),
    ]
    ssr_main = accounts.main(snap)
    ssr_routing = _section(_page(snap), "routing")
    assert [(r["harness"], r["seat"], r["value"], r["note"], r["live"]) for r in _routing_rows(ssr_routing)] == expected_rows
    assert "&lt;1%" in ssr_routing

    poll = copy.deepcopy(snap)
    poll["generated_at_epoch"] += 2
    out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "accounts", ["routing"],
        [["poll", poll]],
    )
    assert out["html"]["routing"] == _inner(ssr_main, "routing")
    assert [(r["harness"], r["seat"], r["value"], r["note"], r["live"]) for r in _routing_rows(out["html"]["routing"])] == expected_rows
    assert "&lt;1%" in out["html"]["routing"]

    ssr_text = unescape(_text(ssr_routing))
    js_text = out["text"]["routing"]
    for surface in (ssr_text, js_text):
        assert "<1%" in surface
        assert "fewer than 1 of every 100 jobs" in surface
        assert "0%" not in surface
        assert "0 of every 100 jobs" not in surface
        assert "fallback only" not in surface


@needs_node
def test_a_poll_redraws_routing_between_distinct_snapshots(tmp_path: Path, base: dict) -> None:
    before = _routing_snapshot(base, budget="low", ceiling="medium", mix={"version": 1, "saved_at": 1765000200})
    after = _routing_snapshot(
        base,
        budget="high",
        ceiling="xhigh",
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "cdx-two", "xhigh", "xhigh", 1),
                _cand("claude", "cla-two", "high", "high", 2),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("gemini", "gem-two", "high", "high", 1),
            ]},
            {"role": "plan", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("codex", "cdx-plan-two", "high", "high", 1),
            ]},
            {"role": "orchestrate", "source": "roles", "launch": "waiter-orchestrator.yml", "candidates": [
                _cand("claude", "cla-orch-two", "medium", "medium", 1),
            ]},
            {"role": "qa", "source": "roles", "launch": "factory.md", "candidates": [
                _cand("cursor", "cur-qa-two", "low", "low", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "codex", "difficulty": "hard",
             "build": _seat("cdx-two", share=80), "review": _seat(None, listed=False, on=False)},
            {"harness": "claude", "difficulty": "easy",
             "build": _seat("cla-two", share=20), "review": _seat(None, listed=False, on=False)},
            {"harness": "gemini", "difficulty": "any",
             "build": _seat(None, listed=False, on=False), "review": _seat("gem-two", share=100)},
        ],
        mix={"version": 2, "saved_at": 1765086600},
    )
    after["generated_at_epoch"] += 2
    first_paint = _section(_page(before), "routing")
    out = _script(tmp_path, before, "accounts", ["routing"], [["poll", after]])
    assert out["routing"] == _inner(accounts.main(after), "routing")
    polled_text = _text(out["routing"])
    assert "high budget · effort up to xhigh" in polled_text
    assert "mix version 2 · saved 2025-12-07 05:50 UTC" in polled_text
    assert [(r["harness"], r["model"], r["effort"], r["lean"], r["value"]) for r in _routing_rows(out["routing"])] == [
        ("codex", "cdx-two", "xhigh", "hard tickets", "80%"),
        ("claude", "cla-two", "high", "easy tickets", "20%"),
    ]
    detail_bar = re.search(r'<div class="mc-a-rt-bar mc-a-rt-bar-lg"[^>]*>(.*?)</div>', out["routing"], flags=re.S).group(1)
    assert re.findall(r'class="mc-a-rt-seg ([^"]+)" data-t="(\d+)" data-o="(\d+)">([^<]*)</span>', detail_bar) == [
        ("mc-a-rt-h-codex", "8", "0", "cdx-two · 80"),
        ("mc-a-rt-h-claude", "2", "0", "cla-two · 20"),
    ]
    for surface in (_text(first_paint), polled_text):
        assert not re.search(r"\[[^\]]*\]", surface)
        assert not re.search(r"\bNEW\b", surface)
        for sample in (
            "claude-opus-5-5", "gemini-4-neon", "gpt-6.2-astra",
            "claude-opus-4-6", "gpt-6.2-sol", "gpt-5.4", "▾",
        ):
            assert sample not in surface, sample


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
    assert lines == [(p["repo"], p["tracker"], accounts._project_line(p)) for p in PROJECTS]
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
    return {
        "full": _with(base, projects=PROJECTS, accounts=[{"name": "a"}]),
        "saved": _routing_snapshot(base),
        "empty": _with(base, rules=[], projects=[], accounts=[]),
        "error": _with(base, projects=PROJECTS[1:2]),
    }


def _script(tmp_path: Path, snapshot: dict, page: str, ids: list[str], actions: list | None = None) -> dict:
    html = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, page, ids,
                       actions or [])["html"]
    if "mc-accounts" in html:
        html["mc-accounts"] = html["mc-accounts"].replace("</input>", "")
    return html


@needs_node
@pytest.mark.parametrize("case", ["full", "saved", "empty", "error"])
def test_the_script_accounts_page_is_the_server_page(tmp_path: Path, base: dict, case: str) -> None:
    snapshot = _cases(base)[case]
    html = accounts.main(snapshot)
    poll = copy.deepcopy(snapshot)
    poll["generated_at_epoch"] += 2
    out = _script(tmp_path, snapshot, "accounts", ["mc-accounts", "routing", "rules"], [["poll", poll]])
    assert out["mc-accounts"] == _inner(html, "mc-accounts")
    assert out["routing"] == _inner(html, "routing")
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


def test_accounts_loads_no_external_asset(base: dict) -> None:
    pack = json.loads(PACK.read_text(encoding="utf-8"))
    for snapshot in (_with(base, projects=PROJECTS), _with(base, projects=PROJECTS, **pack)):
        for name, text in (("accounts.html", _page(snapshot)), ("main", accounts.main(snapshot)), ("CSS", accounts.CSS),
                           ("SCRIPT", accounts.SCRIPT)):
            if name == "SCRIPT":
                urls = json.dumps(accounts.SIGNIN_URLS, separators=(",", ":")).replace("/", r"\/")
                assert text.count(urls) == 1
                text = text.replace(urls, "{}")
            for pattern in EXTERNAL:
                assert not re.search(pattern, text), (name, pattern)
            if name != "accounts.html":
                outside = re.sub(r'<canvas class="px"[^>]*></canvas>', "", text) if name == "main" else text
                assert not re.search(r"\sstyle=", outside), (name, "style=")


@pytest.mark.parametrize(("asset", "kind"), [("app.css", "css"), ("app.js", "script")])
def test_served_accounts_assets_match_shell_golden(tmp_path: Path, base: dict, asset: str, kind: str) -> None:
    golden = json.loads((ROOT / "tests" / "golden" / "shell" / "accounts.json").read_text(encoding="utf-8"))
    write_snapshot_pages(tmp_path, base)
    _, server, thread, request = _serve(tmp_path)
    try:
        status, _, body = request(f"/{asset}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert status == 200
    fragment = getattr(accounts, kind.upper()).encode("utf-8")
    assert body.count(fragment) == 1
    start = body.index(fragment)
    assert hashlib.sha256(body[start:start + len(fragment)]).hexdigest() == golden[f"mc_page:accounts.html:{kind}"]


def test_every_new_css_rule_is_scoped_to_the_accounts_page() -> None:
    selectors = _css_selectors(read_asset("css/accounts.css"))
    assert selectors
    for selector in selectors:
        assert re.match(r"\.mc-a-|#mc-accounts\b", selector), selector


def test_accounts_stylesheet_gives_the_accounts_and_scorecard_panels_full_width() -> None:
    full_width = _full_width_selectors(read_asset("css/accounts.css"))
    assert {"#mc-accounts", "#routing", f"#{SCORECARD}", "#rules"} <= full_width


def test_accounts_stylesheet_owns_rules_and_routing_editor_styles() -> None:
    css = read_asset("css/accounts.css")
    assert "#mc-accounts ~ #rules .sys-sub{" in css
    assert "#mc-accounts ~ #rules .feed .sys-proj{" in css
    assert ".mc-a-rt-actions{display:flex;flex-wrap:wrap;align-items:center;" in css
    assert ".mc-a-rt-actions .re-confirm{display:inline-flex;flex-wrap:wrap;align-items:center;gap:8px;" in css
    assert ".mc-a-rt-actions .re-out,.mc-a-rt-slug .re-out{" in css
    assert ".mc-a-rt-actions .re-out.ok,.mc-a-rt-slug .re-out.ok{color:var(--ok)}" in css
    assert ".mc-a-rt-actions .re-out.bad,.mc-a-rt-slug .re-out.bad{color:var(--bad)}" in css


SIGNED_IN = {"signed_in": True, "login": "maxharris1", "csrf": "csrf-value"}


def _routing_harness(session: dict | None = None) -> str:
    stubs = ""
    if session is not None:
        stubs += (
            "  if (url === '/api/session') return Promise.resolve({ok: true, status: 200, json: () =>\n"
            f"    Promise.resolve({json.dumps(session)})}});\n"
        )
    stubs += (
        "  if (url === '/api/settings') { steps.push({post: url, method: opts.method, body: JSON.parse(opts.body)});\n"
        "    return Promise.resolve({ok: true, status: 202, json: () => Promise.resolve({id: 'unexpected'})}); }\n"
    )
    marker = "  if (url !== 'status.json' || opts.cache !== 'no-store') throw new Error('bad fetch ' + url);"
    extra_actions = (
        "    } else if (kind === 'bump') {\n"
        "      const btn = find(ids.routing, n => n.tagName === 'button' && n.attrs['data-role'] === arg.role &&\n"
        "        n.attrs['data-harness'] === arg.harness && n.attrs['data-step'] === String(arg.step));\n"
        "      if (!btn) throw new Error('missing bump button: ' + JSON.stringify(arg));\n"
        "      steps.push({bump: arg, disabled: !!btn.disabled, disabled_attr: btn.hasAttribute('disabled')});\n"
        "      fire(btn, 'click');\n"
        "    } else if (kind === 'lean') {\n"
        "      const sel = find(ids.routing, n => n.tagName === 'select' && n.attrs['data-field'] === 'lean' &&\n"
        "        n.attrs['data-harness'] === arg.harness);\n"
        "      if (!sel) throw new Error('missing lean select: ' + JSON.stringify(arg));\n"
        "      steps.push({lean: arg, disabled: !!sel.disabled, disabled_attr: sel.hasAttribute('disabled')});\n"
        "      sel.value = String(arg.value);\n"
        "      fire(sel, 'change');\n"
        "    } else if (kind === 'press') {"
    )
    harness = (
        POLL_HARNESS.replace(marker, stubs + marker)
        .replace("    } else if (kind === 'press') {", extra_actions)
    )
    assert marker in harness and "kind === 'bump'" in harness
    return harness


def _run_routing(
    tmp_path: Path, snapshot: dict, *, session: dict | None = SIGNED_IN, actions: list | None = None,
) -> dict:
    return run_harness(
        tmp_path,
        _routing_harness(session),
        render_static_assets(snapshot)["app.js"],
        snapshot,
        "accounts",
        ["routing"],
        actions or [],
    )


def _parse_segments(bar_html: str) -> list[tuple[str, int, str]]:
    return [
        (cls, int(tens) * 10 + int(ones), unescape(label))
        for cls, tens, ones, label in re.findall(
            r'class="mc-a-rt-seg ([^"]+)" data-t="(\d+)" data-o="(\d+)">([^<]*)</span>',
            bar_html,
        )
    ]


def _parse_role_buttons(html: str) -> dict[str, dict[str, object]]:
    found = {}
    pattern = re.compile(
        r'<button class="mc-a-rt-role([^"]*)" type="button" data-role="([^"]+)" aria-pressed="([^"]+)">'
        r'(.*?)</button>',
        flags=re.S,
    )
    for extra_cls, role, pressed, body in pattern.findall(html):
        summary = re.search(r'<span class="mc-a-rt-rs">([^<]*)</span>', body)
        bar = re.search(r'<span class="mc-a-rt-bar mc-a-rt-bar-sm"[^>]*>(.*)</span>', body, flags=re.S)
        found[role] = {
            "selected": "is-selected" in extra_cls.split() and pressed == "true",
            "summary": unescape(summary.group(1)) if summary else "",
            "segments": _parse_segments(bar.group(1)) if bar else [],
        }
    return found


def _parse_select(body: str, field: str) -> dict[str, object] | None:
    match = re.search(rf'<select([^>]*data-field="{field}"[^>]*)>(.*?)</select>', body, flags=re.S)
    if not match:
        return None
    sel_attrs, sel_body = match.group(1), match.group(2)
    options = []
    for opt_attrs, opt_text in re.findall(r'<option([^>]*)>([^<]*)</option>', sel_body):
        val_m = re.search(r'value="([^"]*)"', opt_attrs)
        options.append({
            "value": unescape(val_m.group(1)) if val_m else "",
            "label": unescape(opt_text),
            "selected": 'selected="' in opt_attrs or " selected" in opt_attrs,
            "disabled": 'disabled="' in opt_attrs or " disabled" in opt_attrs,
        })
    selected_opts = [o["value"] for o in options if o["selected"]]
    return {
        "disabled": 'disabled="' in sel_attrs or " disabled" in sel_attrs,
        "options": options,
        "value": selected_opts[0] if selected_opts else None,
    }


def _parse_routing_detail(html: str) -> dict[str, object]:
    role_match = re.search(r'<div class="mc-a-rt-detail" data-detail-role="([^"]+)">', html)
    detail_role = role_match.group(1) if role_match else None
    bar_match = re.search(r'<div class="mc-a-rt-bar mc-a-rt-bar-lg"[^>]*>(.*?)</div>', html, flags=re.S)
    rows = []
    row_pattern = re.compile(
        r'<div class="mc-a-rt-row mc-a-rt-seat-([a-z_]+)" data-harness="([^"]+)">(.*?)</div>',
        flags=re.S,
    )
    for seat_kind, harness, body in row_pattern.findall(html):
        val = re.search(r'<b class="(mc-a-rt-val[^"]*)">([^<]*)</b>', body)
        inp = re.search(r'<input[^>]*data-field="share"[^>]*value="([^"]*)"', body)
        note = re.search(r'<span class="mc-a-rt-note">([^<]*)</span>', body)
        lean_span = re.search(r'<span class="mc-a-rt-field mc-a-rt-lean">([^<]*)</span>', body)
        btns = {}
        for btn_attrs, btn_text in re.findall(r'<button([^>]*)>([^<]*)</button>', body):
            step_m = re.search(r'data-step="([^"]+)"', btn_attrs)
            if step_m:
                aria_m = re.search(r'aria-label="([^"]+)"', btn_attrs)
                btns[int(step_m.group(1))] = {
                    "label": unescape(btn_text),
                    "disabled": 'disabled="' in btn_attrs or " disabled" in btn_attrs,
                    "aria": unescape(aria_m.group(1)) if aria_m else "",
                }
        value_text = (
            unescape(val.group(2)) if val
            else (f"{unescape(inp.group(1))}%" if inp and inp.group(1) != "" else "")
        )
        rows.append({
            "harness": unescape(harness),
            "seat": unescape(seat_kind),
            "value": value_text,
            "note": unescape(note.group(1)) if note else "",
            "live": (val is not None and "mc-a-rt-live" in val.group(1).split()) or (seat_kind == "share"),
            "lean_span": unescape(lean_span.group(1)) if lean_span else None,
            "lean_select": _parse_select(body, "lean"),
            "model_select": _parse_select(body, "model"),
            "effort_select": _parse_select(body, "effort"),
            "less": btns.get(-5),
            "more": btns.get(5),
        })
    return {
        "role": detail_role,
        "buttons": _parse_role_buttons(html),
        "segments": _parse_segments(bar_match.group(1)) if bar_match else [],
        "rows": rows,
    }


def _assert_balanced_draft(
    html: str,
    role: str,
    expected_shares: list[tuple[str, int]],
    *,
    other_role: str | None = None,
    other_summary: str | None = None,
) -> dict[str, object]:
    detail = _parse_routing_detail(html)
    assert detail["role"] == role
    eligible_rows = [r for r in detail["rows"] if r["seat"] in ("share", "fallback")]
    observed = []
    for row in eligible_rows:
        assert row["value"].endswith("%"), row
        pct = int(row["value"][:-1])
        assert 0 <= pct <= 100
        if pct == 0:
            assert row["seat"] == "fallback" and row["note"] == "fallback only" and row["live"] is False
        else:
            assert row["seat"] == "share" and row["note"] == f"{pct} of every 100 jobs" and row["live"] is True
        observed.append((row["harness"], pct))
    assert observed == expected_shares
    assert sum(pct for _, pct in observed) == 100

    nonzero = [(h, pct) for h, pct in expected_shares if pct > 0]
    assert [(cls, pct) for cls, pct, _ in detail["segments"]] == [(f"mc-a-rt-h-{h}", pct) for h, pct in nonzero]
    assert sum(pct for _, pct, _ in detail["segments"]) == 100
    expected_summary = " · ".join(f"{h} {pct}" for h, pct in nonzero)
    role_btn = detail["buttons"][role]
    assert role_btn["summary"] == expected_summary
    assert [(cls, pct) for cls, pct, _ in role_btn["segments"]] == [(f"mc-a-rt-h-{h}", pct) for h, pct in nonzero]
    if other_role is not None and other_summary is not None:
        assert detail["buttons"][other_role]["summary"] == other_summary
    return detail


def _three_way_snapshot(
    base: dict,
    build_shares: tuple[int | None, int | None, int | None],
    review_shares: tuple[int | None, int | None, int | None] = (60, 40, 0),
    *,
    version: int | None = 7,
    build_difficulties: tuple[str | None, str | None, str | None] = ("hard", "easy", "any"),
) -> dict:
    return _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-b", "medium", "high", 1),
                _cand("gemini", "gem-b", "high", "high", 2),
                _cand("codex", "cdx-b", "low", "medium", 3),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-r", "high", "high", 1),
                _cand("codex", "cdx-r", "medium", "high", 2),
                _cand("gemini", "gem-r", "low", "medium", 3),
            ]},
            {"role": "plan", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("gemini", "gem-p", "medium", "high", 1),
                _cand("claude", "cla-p", "low", "high", 2),
            ]},
            {"role": "orchestrate", "source": "roles", "launch": "waiter-orchestrator.yml", "candidates": [
                _cand("codex", "cdx-o", "medium", "high", 1),
            ]},
            {"role": "qa", "source": "roles", "launch": "factory.md", "candidates": [
                _cand("cursor", "cur-q", "low", "high", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": build_difficulties[0],
             "build": _seat("cla-b", share=build_shares[0]),
             "review": _seat("cla-r", share=review_shares[0])},
            {"harness": "gemini", "difficulty": build_difficulties[1],
             "build": _seat("gem-b", share=build_shares[1]),
             "review": _seat("gem-r", share=review_shares[2])},
            {"harness": "codex", "difficulty": build_difficulties[2],
             "build": _seat("cdx-b", share=build_shares[2]),
             "review": _seat("cdx-r", share=review_shares[1])},
        ],
        mix={"version": version, "saved_at": 1765000200 if version is not None else None},
    )


@needs_node
def test_signed_in_build_lean_select_edits_only_build(
    tmp_path: Path, base: dict,
) -> None:
    snap = _ordered_catalog_snapshot(base, version=7)

    signed_out = _run_routing(tmp_path / "out", snap, session={"signed_in": False})
    assert signed_out["html"]["routing"] == _inner(accounts.main(snap), "routing")
    assert "<select" not in signed_out["html"]["routing"]
    assert "mc-a-rt-btn" not in signed_out["html"]["routing"]

    out = _run_routing(
        tmp_path / "in",
        snap,
        actions=[
            ["snap", ["routing"]],
            ["lean", {"harness": "claude", "value": "easy"}],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "plan"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "orchestrate"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "qa"]],
            ["snap", ["routing"]],
        ],
    )
    assert not [s for s in out["steps"] if "post" in s]
    snaps = [step["snap"]["routing"] for step in out["steps"] if "snap" in step]

    build_before = _parse_routing_detail(snaps[0])
    assert build_before["role"] == "build"
    by_h = {r["harness"]: r for r in build_before["rows"]}
    assert by_h["claude"]["lean_select"]["value"] == "hard"
    assert by_h["claude"]["less"]["aria"] == "5 fewer in 100 for claude build"
    assert by_h["claude"]["more"]["aria"] == "5 more in 100 for claude build"
    assert 'aria-label="claude build lean"' in snaps[0]
    assert [(o["value"], o["label"]) for o in by_h["claude"]["lean_select"]["options"]] == [
        ("hard", "hard tickets"),
        ("any", "any ticket"),
        ("easy", "easy tickets"),
    ]
    assert by_h["gemini"]["lean_select"]["value"] == "easy"
    assert by_h["codex"]["lean_select"]["value"] == "any"
    assert "cursor" not in by_h

    build_after = _assert_balanced_draft(
        snaps[1], "build", [("gemini", 40), ("claude", 60), ("codex", 0)],
        other_role="review", other_summary="claude 70 · codex 30",
    )
    assert {r["harness"]: r["lean_select"]["value"] for r in build_after["rows"]}["claude"] == "easy"

    review_detail = _assert_balanced_draft(snaps[2], "review", [("claude", 70), ("codex", 30)])
    assert 'data-move="up"' in snaps[2] and 'data-move="down"' in snaps[2]
    assert all(r["lean_span"] is None and r["lean_select"] is None for r in review_detail["rows"])
    assert [(r["harness"], r["model_select"]["value"], r["effort_select"]["value"])
            for r in review_detail["rows"] if r["model_select"]] == [("claude", "cla-rev", "high"), ("codex", "cdx-rev", "medium")]
    assert all(r["less"] is not None and r["more"] is not None for r in review_detail["rows"])

    for role, html in zip(("plan", "orchestrate", "qa"), snaps[3:]):
        assert 'data-field="model"' in html and 'data-field="effort"' in html, role
        assert 'data-move="up"' in html and 'data-move="down"' in html, role
        assert 'data-step=' in html and 'data-field="lean"' not in html, role

    missing_diff = _three_way_snapshot(base, (60, 40, 0), build_difficulties=(None, "easy", "any"))
    miss_out = _run_routing(
        tmp_path / "missing-diff",
        missing_diff,
        actions=[["snap", ["routing"]], ["lean", {"harness": "claude", "value": "hard"}], ["snap", ["routing"]]],
    )
    miss_snaps = [step["snap"]["routing"] for step in miss_out["steps"] if "snap" in step]
    first_sel = _parse_routing_detail(miss_snaps[0])["rows"][0]["lean_select"]
    assert first_sel["value"] == ""
    assert first_sel["options"][0] == {"value": "", "label": "unavailable", "selected": True, "disabled": True}
    after_sel = _parse_routing_detail(miss_snaps[1])["rows"][0]["lean_select"]
    assert after_sel["value"] == "hard"
    assert [o["value"] for o in after_sel["options"]] == ["hard", "any", "easy"]


@needs_node
def test_five_point_transfers_keep_total_100_resolve_ties_and_isolate_other_role(
    tmp_path: Path, base: dict,
) -> None:
    ties_snap = _three_way_snapshot(base, (40, 40, 20), (40, 40, 20))
    out = _run_routing(
        tmp_path / "ties-plus",
        ties_snap,
        actions=[
            ["bump", {"role": "build", "harness": "codex", "step": 5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "codex", "step": 5}],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["snap", ["routing"]],
            ["bump", {"role": "review", "harness": "gemini", "step": 5}],
            ["snap", ["routing"]],
            ["bump", {"role": "review", "harness": "gemini", "step": -5}],
            ["snap", ["routing"]],
            ["press", ["data-role", "build"]],
            ["snap", ["routing"]],
        ],
    )
    assert not [s for s in out["steps"] if "post" in s]
    snaps = [step["snap"]["routing"] for step in out["steps"] if "snap" in step]
    _assert_balanced_draft(
        snaps[0], "build", [("claude", 35), ("gemini", 40), ("codex", 25)],
        other_role="review", other_summary="claude 40 · codex 40 · gemini 20",
    )
    _assert_balanced_draft(
        snaps[1], "build", [("claude", 35), ("gemini", 35), ("codex", 30)],
        other_role="review", other_summary="claude 40 · codex 40 · gemini 20",
    )
    _assert_balanced_draft(
        snaps[2], "review", [("claude", 40), ("codex", 40), ("gemini", 20)],
        other_role="build", other_summary="claude 35 · gemini 35 · codex 30",
    )
    _assert_balanced_draft(
        snaps[3], "review", [("claude", 35), ("codex", 40), ("gemini", 25)],
        other_role="build", other_summary="claude 35 · gemini 35 · codex 30",
    )
    _assert_balanced_draft(
        snaps[4], "review", [("claude", 35), ("codex", 45), ("gemini", 20)],
        other_role="build", other_summary="claude 35 · gemini 35 · codex 30",
    )
    _assert_balanced_draft(
        snaps[5], "build", [("claude", 35), ("gemini", 35), ("codex", 30)],
        other_role="review", other_summary="claude 35 · codex 45 · gemini 20",
    )

    tie_minus = _run_routing(
        tmp_path / "ties-minus",
        ties_snap,
        actions=[["bump", {"role": "build", "harness": "codex", "step": -5}], ["snap", ["routing"]]],
    )
    _assert_balanced_draft(
        tie_minus["steps"][-1]["snap"]["routing"], "build", [("claude", 45), ("gemini", 40), ("codex", 15)],
        other_role="review", other_summary="claude 40 · codex 40 · gemini 20",
    )

    non_mult = _three_way_snapshot(base, (33, 34, 33))
    nm_plus = _run_routing(
        tmp_path / "nm-plus",
        non_mult,
        actions=[
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "gemini", "step": -5}],
            ["snap", ["routing"]],
        ],
    )
    nm_snaps = [step["snap"]["routing"] for step in nm_plus["steps"] if "snap" in step]
    _assert_balanced_draft(nm_snaps[0], "build", [("claude", 28), ("gemini", 39), ("codex", 33)])
    _assert_balanced_draft(nm_snaps[1], "build", [("claude", 28), ("gemini", 34), ("codex", 38)])

    edge_96 = _three_way_snapshot(base, (96, 4, 0))
    e96_out = _run_routing(
        tmp_path / "edge-96",
        edge_96,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": 5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "gemini", "step": -5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["snap", ["routing"]],
        ],
    )
    e96_snaps = [step["snap"]["routing"] for step in e96_out["steps"] if "snap" in step]
    rows_96 = {r["harness"]: r for r in _parse_routing_detail(e96_snaps[0])["rows"]}
    # Clamping steppers allow bumping 96 -> 100 and 4 -> 0 smoothly without getting stuck
    assert rows_96["claude"]["more"]["disabled"] is False and rows_96["claude"]["less"]["disabled"] is False
    assert rows_96["gemini"]["less"]["disabled"] is False and rows_96["gemini"]["more"]["disabled"] is False
    assert rows_96["codex"]["less"]["disabled"] is True and rows_96["codex"]["more"]["disabled"] is False
    _assert_balanced_draft(e96_snaps[1], "build", [("claude", 100), ("gemini", 0), ("codex", 0)])
    _assert_balanced_draft(e96_snaps[2], "build", [("claude", 100), ("gemini", 0), ("codex", 0)])
    _assert_balanced_draft(e96_snaps[3], "build", [("claude", 95), ("gemini", 5), ("codex", 0)])

    edge_94 = _three_way_snapshot(base, (94, 3, 3))
    e94_out = _run_routing(
        tmp_path / "edge-94",
        edge_94,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": 5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": -5}],
            ["snap", ["routing"]],
        ],
    )
    e94_snaps = [step["snap"]["routing"] for step in e94_out["steps"] if "snap" in step]
    rows_94 = {r["harness"]: r for r in _parse_routing_detail(e94_snaps[0])["rows"]}
    assert rows_94["claude"]["more"]["disabled"] is False and rows_94["claude"]["less"]["disabled"] is False
    _assert_balanced_draft(e94_snaps[1], "build", [("claude", 99), ("gemini", 0), ("codex", 1)])
    _assert_balanced_draft(e94_snaps[2], "build", [("claude", 94), ("gemini", 0), ("codex", 6)])


@needs_node
def test_zero_100_boundaries_and_immovable_rows(tmp_path: Path, base: dict) -> None:
    boundary_snap = _three_way_snapshot(base, (95, 5, 0))
    out = _run_routing(
        tmp_path / "boundary",
        boundary_snap,
        actions=[
            ["bump", {"role": "build", "harness": "gemini", "step": -5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": 5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": -5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "codex", "step": 5}],
            ["snap", ["routing"]],
        ],
    )
    snaps = [step["snap"]["routing"] for step in out["steps"] if "snap" in step]
    at_100 = _assert_balanced_draft(snaps[0], "build", [("claude", 100), ("gemini", 0), ("codex", 0)])
    rows_100 = {r["harness"]: r for r in at_100["rows"]}
    assert rows_100["claude"]["more"]["disabled"] is True and rows_100["claude"]["less"]["disabled"] is False
    assert rows_100["gemini"]["less"]["disabled"] is True and rows_100["gemini"]["more"]["disabled"] is False
    assert rows_100["gemini"]["seat"] == "fallback" and rows_100["gemini"]["note"] == "fallback only"
    assert rows_100["gemini"]["live"] is False
    _assert_balanced_draft(snaps[1], "build", [("claude", 100), ("gemini", 0), ("codex", 0)])
    _assert_balanced_draft(snaps[2], "build", [("claude", 95), ("gemini", 5), ("codex", 0)])
    _assert_balanced_draft(snaps[3], "build", [("claude", 90), ("gemini", 5), ("codex", 5)])

    single_and_immovable = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-b", "medium", "high", 1),
                _cand("cursor", "cur-b", "low", "high", 2),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-r", "high", "high", 1),
                _cand("codex", "cdx-r", "medium", "high", 2),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "hard",
             "build": _seat("cla-b", listed=True, on=True, share=100),
             "review": _seat("cla-r", listed=True, on=True, share=60)},
            {"harness": "cursor", "difficulty": "any",
             "build": _seat("cur-b", listed=True, on=False, share=None),
             "review": _seat(None, listed=False, on=False)},
            {"harness": "grok", "difficulty": "any",
             "build": _seat(None, listed=False, on=False, share=90, flag="unlisted"),
             "review": _seat(None, listed=False, on=False, share=90, flag="unlisted")},
            {"harness": "codex", "difficulty": "any",
             "build": _seat(None, listed=False, on=False),
             "review": _seat("cdx-r", listed=True, on=True, share=40)},
        ],
        mix={"version": 12, "saved_at": 1765000200},
    )
    imm_out = _run_routing(
        tmp_path / "immovable",
        single_and_immovable,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": -5}],
            ["bump", {"role": "build", "harness": "claude", "step": 5}],
            ["bump", {"role": "build", "harness": "grok", "step": -5}],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["bump", {"role": "review", "harness": "codex", "step": 5}],
            ["snap", ["routing"]],
        ],
    )
    imm_snaps = [step["snap"]["routing"] for step in imm_out["steps"] if "snap" in step]
    b_rows = {r["harness"]: r for r in _parse_routing_detail(imm_snaps[0])["rows"]}
    assert b_rows["claude"]["less"]["disabled"] is True and b_rows["claude"]["more"]["disabled"] is True
    assert b_rows["claude"]["lean_select"]["disabled"] is False
    assert "cursor" not in b_rows
    assert b_rows["grok"]["less"]["disabled"] is True
    assert b_rows["grok"]["more"]["disabled"] is True
    assert b_rows["grok"]["lean_select"]["disabled"] is True
    _assert_balanced_draft(imm_snaps[1], "build", [("claude", 100)])

    r_detail = _assert_balanced_draft(imm_snaps[2], "review", [("claude", 55), ("codex", 45)])
    r_rows = {r["harness"]: r for r in r_detail["rows"]}
    assert r_rows["grok"]["value"] == "90%" and r_rows["grok"]["seat"] == "unlisted"
    assert r_rows["grok"]["less"]["disabled"] is True and r_rows["grok"]["more"]["disabled"] is True


@needs_node
def test_tracked_defaults_materialize_complete_draft_and_first_edit_after_reset(
    tmp_path: Path, base: dict,
) -> None:
    all_null = _three_way_snapshot(base, (None, None, None), (None, None, None), version=None)
    poll_same = copy.deepcopy(all_null)
    poll_same["generated_at_epoch"] += 5
    null_out = _run_routing(
        tmp_path / "all-null",
        all_null,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "build"]],
            ["bump", {"role": "build", "harness": "gemini", "step": -5}],
            ["poll", poll_same],
            ["snap", ["routing"]],
        ],
    )
    assert not [s for s in null_out["steps"] if "post" in s]
    null_snaps = [step["snap"]["routing"] for step in null_out["steps"] if "snap" in step]
    assert "by list order" in _text(null_snaps[0])
    assert _parse_routing_detail(null_snaps[0])["rows"][0]["more"]["disabled"] is True
    _assert_balanced_draft(null_snaps[1], "build", [("claude", 95), ("gemini", 5), ("codex", 0)])
    assert "by list order" not in _text(null_snaps[1])
    _assert_balanced_draft(null_snaps[2], "review", [("claude", 100), ("codex", 0), ("gemini", 0)])
    _assert_balanced_draft(null_snaps[3], "build", [("claude", 100), ("gemini", 0), ("codex", 0)])
    assert "by list order" not in _text(null_snaps[3])

    partial = _three_way_snapshot(base, (None, 25, None), (None, 30, None), version=None)
    partial_out = _run_routing(
        tmp_path / "partial-lean",
        partial,
        actions=[
            ["snap", ["routing"]],
            ["lean", {"harness": "gemini", "value": "hard"}],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["snap", ["routing"]],
        ],
    )
    p_snaps = [step["snap"]["routing"] for step in partial_out["steps"] if "snap" in step]
    assert "by list order" in _text(p_snaps[0])
    p_build = _assert_balanced_draft(p_snaps[1], "build", [("claude", 75), ("gemini", 25), ("codex", 0)])
    assert {r["harness"]: r["lean_select"]["value"] for r in p_build["rows"]}["gemini"] == "hard"
    assert "by list order" not in _text(p_snaps[1])
    _assert_balanced_draft(p_snaps[2], "review", [("claude", 70), ("codex", 30), ("gemini", 0)])
    assert "by list order" not in _text(p_snaps[2])

    first_partial = _three_way_snapshot(base, (25, None, None), (100, 0, 0), version=None)
    fp_out = _run_routing(
        tmp_path / "first-partial",
        first_partial,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": -5}],
            ["snap", ["routing"]],
        ],
    )
    fp_snaps = [step["snap"]["routing"] for step in fp_out["steps"] if "snap" in step]
    fp_rows = {r["harness"]: r for r in _parse_routing_detail(fp_snaps[0])["rows"]}
    assert fp_rows["claude"]["more"]["disabled"] is True and fp_rows["claude"]["less"]["disabled"] is False
    _assert_balanced_draft(fp_snaps[1], "build", [("claude", 95), ("gemini", 5), ("codex", 0)])

    saved_before_reset = _three_way_snapshot(base, (60, 40, 0), (70, 30, 0), version=7)
    after_reset = _three_way_snapshot(base, (None, 25, None), (None, None, None), version=None)
    after_reset["generated_at_epoch"] += 5
    reset_out = _run_routing(
        tmp_path / "after-reset",
        saved_before_reset,
        actions=[
            ["poll", after_reset],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "codex", "step": 5}],
            ["snap", ["routing"]],
        ],
    )
    assert not [s for s in reset_out["steps"] if "post" in s]
    r_snaps = [step["snap"]["routing"] for step in reset_out["steps"] if "snap" in step]
    assert "by list order" in _text(r_snaps[0])
    _assert_balanced_draft(r_snaps[1], "build", [("claude", 70), ("gemini", 25), ("codex", 5)])
    assert "by list order" not in _text(r_snaps[1])

    sub_percent = _three_way_snapshot(base, (None, 0, None), (100, 0, 0), version=None)
    sp_out = _run_routing(
        tmp_path / "sub-percent",
        sub_percent,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "gemini", "step": -5}],
            ["snap", ["routing"]],
        ],
    )
    sp_snaps = [step["snap"]["routing"] for step in sp_out["steps"] if "snap" in step]
    sp_clean_rows = {r["harness"]: r for r in _parse_routing_detail(sp_snaps[0])["rows"]}
    assert sp_clean_rows["gemini"]["note"] == "fewer than 1 of every 100 jobs" and sp_clean_rows["gemini"]["seat"] == "share"
    _assert_balanced_draft(sp_snaps[1], "build", [("claude", 95), ("gemini", 5), ("codex", 0)])
    _assert_balanced_draft(sp_snaps[2], "build", [("claude", 100), ("gemini", 0), ("codex", 0)])
    assert "<1%" not in _text(sp_snaps[2])


@needs_node
def test_draft_preserved_across_role_switching_and_polls_and_clean_updates(
    tmp_path: Path, base: dict,
) -> None:
    before = _three_way_snapshot(base, (60, 40, 0), (70, 30, 0), version=7)
    polled = _three_way_snapshot(base, (20, 80, 0), (50, 50, 0), version=8, build_difficulties=("any", "any", "any"))
    polled["routing"]["budget"] = "high"
    polled["routing"]["ceiling"] = "xhigh"
    next(r for r in polled["routing"]["roles"] if r["role"] == "plan")["candidates"] = [
        _cand("codex", "cdx-plan-polled", "high", "high", 1),
    ]
    polled["generated_at_epoch"] += 10

    dirty_out = _run_routing(
        tmp_path / "dirty-poll",
        before,
        actions=[
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["lean", {"harness": "claude", "value": "easy"}],
            ["press", ["data-role", "review"]],
            ["bump", {"role": "review", "harness": "codex", "step": 5}],
            ["press", ["data-role", "plan"]],
            ["poll", polled],
            ["snap", ["routing"]],
            ["press", ["data-role", "build"]],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["snap", ["routing"]],
        ],
    )
    assert not [s for s in dirty_out["steps"] if "post" in s]
    d_snaps = [step["snap"]["routing"] for step in dirty_out["steps"] if "snap" in step]
    assert "high budget · effort up to xhigh" in _text(d_snaps[0])
    assert "cdx-plan-polled" in d_snaps[0]
    build_kept = _assert_balanced_draft(
        d_snaps[1], "build", [("claude", 55), ("gemini", 45), ("codex", 0)],
        other_role="review", other_summary="claude 65 · codex 35",
    )
    assert {r["harness"]: r["lean_select"]["value"] for r in build_kept["rows"]}["claude"] == "easy"
    _assert_balanced_draft(
        d_snaps[2], "review", [("claude", 65), ("codex", 35), ("gemini", 0)],
        other_role="build", other_summary="claude 55 · gemini 45",
    )

    clean_out = _run_routing(
        tmp_path / "clean-poll",
        before,
        actions=[["poll", polled], ["snap", ["routing"]]],
    )
    clean_detail = _assert_balanced_draft(
        clean_out["steps"][-1]["snap"]["routing"], "build", [("claude", 20), ("gemini", 80), ("codex", 0)],
        other_role="review", other_summary="claude 50 · codex 50",
    )
    assert {r["harness"]: r["lean_select"]["value"] for r in clean_detail["rows"]}["claude"] == "any"

    reverted_out = _run_routing(
        tmp_path / "reverted-poll",
        before,
        actions=[
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["bump", {"role": "build", "harness": "gemini", "step": -5}],
            ["poll", polled],
            ["snap", ["routing"]],
        ],
    )
    _assert_balanced_draft(
        reverted_out["steps"][-1]["snap"]["routing"], "build", [("claude", 20), ("gemini", 80), ("codex", 0)],
    )

    invalid_poll = _routing_snapshot(base, routing_state="invalid", editor_state="invalid", errors=["bad yml"])
    invalid_poll["generated_at_epoch"] += 5
    recovered_poll = copy.deepcopy(polled)
    recovered_poll["generated_at_epoch"] += 15
    inv_out = _run_routing(
        tmp_path / "invalid-poll",
        before,
        actions=[
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["poll", invalid_poll],
            ["snap", ["routing"]],
            ["poll", recovered_poll],
            ["snap", ["routing"]],
        ],
    )
    inv_snaps = [step["snap"]["routing"] for step in inv_out["steps"] if "snap" in step]
    assert "config/routing.yml is invalid" in _text(inv_snaps[0])
    assert "<select" not in inv_snaps[0] and "mc-a-rt-btn" not in inv_snaps[0]
    _assert_balanced_draft(inv_snaps[1], "build", [("claude", 55), ("gemini", 45), ("codex", 0)])

    dropped_poll = _routing_snapshot(
        base,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("gemini", "gem-b", "high", "high", 1),
                _cand("codex", "cdx-b", "low", "medium", 2),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                _cand("claude", "cla-r", "high", "high", 1),
                _cand("codex", "cdx-r", "medium", "high", 2),
            ]},
        ],
        editor_rows=[
            {"harness": "gemini", "difficulty": "easy",
             "build": _seat("gem-b", share=50), "review": _seat(None, listed=False, on=False)},
            {"harness": "codex", "difficulty": "any",
             "build": _seat("cdx-b", share=50), "review": _seat("cdx-r", share=30)},
            {"harness": "claude", "difficulty": "hard",
             "build": _seat(None, listed=False, on=False), "review": _seat("cla-r", share=70)},
        ],
        mix={"version": 9, "saved_at": 1765000200},
    )
    dropped_poll["generated_at_epoch"] += 20
    drop_out = _run_routing(
        tmp_path / "dropped-harness-poll",
        before,
        actions=[
            ["bump", {"role": "build", "harness": "gemini", "step": 5}],
            ["poll", dropped_poll],
            ["snap", ["routing"]],
        ],
    )
    _assert_balanced_draft(
        drop_out["steps"][-1]["snap"]["routing"], "build", [("gemini", 100), ("codex", 0)],
    )


@needs_node
def test_drifted_saved_mix_rebalances_visible_draft_before_transfer_and_keeps_unlisted_rows(
    tmp_path: Path, base: dict,
) -> None:
    tracked_text = (ROOT / "config/routing.yml").read_text(encoding="utf-8")
    medium_yml = tmp_path / "medium.yml"
    medium_yml.write_text(tracked_text, encoding="utf-8")
    small_yml = tmp_path / "small.yml"
    small_yml.write_text(re.sub(r"^budget:\s*\S+", "budget: small", tracked_text, count=1, flags=re.M), encoding="utf-8")

    medium_cfg, _ = role_router.parse_routing_yml(tracked_text)
    assert medium_cfg is not None
    db_path = tmp_path / "drift.db"
    res = routing_settings.change(
        db_path,
        medium_cfg,
        request_id="req-drift-medium",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={
            "claude": {"difficulty": "hard", "build": 40, "review": 40},
            "codex": {"difficulty": "any", "build": 20, "review": 40},
            "cursor": {"difficulty": "any", "build": 20, "review": 20},
            "gemini": {"difficulty": "easy", "build": 20, "review": 0},
        },
        now=1765000200.0,
    )
    assert res.result == "applied"
    conn = sqlite3.connect(db_path)
    try:
        drifted = _with(
            base,
            routing=role_router.role_matrix(small_yml),
            routing_editor=routing_settings.editor(conn, small_yml, now=1765000200.0),
            mix=routing_settings.mix(conn),
        )
    finally:
        conn.close()

    signed_out = _run_routing(tmp_path / "drift-out", drifted, session={"signed_in": False})
    assert signed_out["html"]["routing"] == _inner(accounts.main(drifted), "routing")
    out_rows = {r["harness"]: r for r in _routing_rows(signed_out["html"]["routing"])}
    assert out_rows["claude"]["value"] == "40%" and out_rows["cursor"]["seat"] == "unlisted"

    drift_out = _run_routing(
        tmp_path / "drift-in",
        drifted,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": -5}],
            ["snap", ["routing"]],
            ["lean", {"harness": "claude", "value": "easy"}],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["snap", ["routing"]],
            ["bump", {"role": "review", "harness": "codex", "step": -5}],
            ["snap", ["routing"]],
        ],
    )
    assert not [s for s in drift_out["steps"] if "post" in s]
    snaps = [step["snap"]["routing"] for step in drift_out["steps"] if "snap" in step]

    b0 = _assert_balanced_draft(
        snaps[0], "build", [("claude", 60), ("gemini", 20), ("codex", 20)],
        other_role="review", other_summary="codex 60 · claude 40",
    )
    b0_cursor = next(r for r in b0["rows"] if r["harness"] == "cursor")
    assert b0_cursor["seat"] == "unlisted" and b0_cursor["value"] == "20%"
    assert b0_cursor["note"] == "no longer in routing.yml"
    assert b0_cursor["less"]["disabled"] is True and b0_cursor["more"]["disabled"] is True
    assert b0_cursor["lean_select"]["disabled"] is True

    b1 = _assert_balanced_draft(
        snaps[1], "build", [("claude", 55), ("gemini", 25), ("codex", 20)],
        other_role="review", other_summary="codex 60 · claude 40",
    )
    assert next(r for r in b1["rows"] if r["harness"] == "cursor")["seat"] == "unlisted"

    b2 = _assert_balanced_draft(
        snaps[2], "build", [("claude", 55), ("gemini", 25), ("codex", 20)],
        other_role="review", other_summary="codex 60 · claude 40",
    )
    assert {r["harness"]: r["lean_select"]["value"] for r in b2["rows"]}["claude"] == "easy"

    r0 = _assert_balanced_draft(
        snaps[3], "review", [("codex", 60), ("claude", 40), ("gemini", 0)],
        other_role="build", other_summary="claude 55 · gemini 25 · codex 20",
    )
    r0_cursor = next(r for r in r0["rows"] if r["harness"] == "cursor")
    assert r0_cursor["seat"] == "unlisted" and r0_cursor["value"] == "20%"
    assert r0_cursor["less"]["disabled"] is True and r0_cursor["more"]["disabled"] is True

    _assert_balanced_draft(
        snaps[4], "review", [("codex", 55), ("claude", 45), ("gemini", 0)],
        other_role="build", other_summary="claude 55 · gemini 25 · codex 20",
    )

    zero_before_yml = tmp_path / "zero-before.yml"
    zero_before_yml.write_text(
        "\n".join([
            "budget: medium",
            "roles:",
            "  build:",
            "    - harness: claude",
            "      model: claude-opus-5-5",
            "      effort: medium",
            "    - harness: codex",
            "      model: gpt-6.2-astra",
            "      effort: high",
            "    - harness: gemini",
            "      model: gemini-4-neon",
            "      effort: high",
            "  review:",
            "    - harness: codex",
            "      model: gpt-6.2-sol",
            "      effort: high",
            "    - harness: claude",
            "      model: claude-opus-5-5",
            "      effort: medium",
            "  plan:",
            "    - harness: claude",
            "      model: claude-opus-5-5",
            "      effort: high",
            "  orchestrate:",
            "    - harness: claude",
            "      model: claude-opus-5-5",
            "      effort: medium",
            "  qa:",
            "    - harness: claude",
            "      model: claude-opus-5-5",
            "      effort: medium",
            "",
        ]),
        encoding="utf-8",
    )
    zero_after_yml = tmp_path / "zero-after.yml"
    zero_after_yml.write_text(
        zero_before_yml.read_text(encoding="utf-8").replace(
            "    - harness: gemini\n      model: gemini-4-neon\n      effort: high\n", "",
        ),
        encoding="utf-8",
    )
    zero_cfg, _ = role_router.parse_routing_yml(zero_before_yml.read_text(encoding="utf-8"))
    assert zero_cfg is not None
    db_path2 = tmp_path / "drift-zero.db"
    res2 = routing_settings.change(
        db_path2,
        zero_cfg,
        request_id="req-drift-zero",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={
            "claude": {"difficulty": "any", "build": 0, "review": 50},
            "codex": {"difficulty": "any", "build": 30, "review": 50},
            "gemini": {"difficulty": "any", "build": 70},
        },
        now=1765000200.0,
    )
    assert res2.result == "applied"
    conn2 = sqlite3.connect(db_path2)
    try:
        zero_drifted = _with(
            base,
            routing=role_router.role_matrix(zero_after_yml),
            routing_editor=routing_settings.editor(conn2, zero_after_yml, now=1765000200.0),
            mix=routing_settings.mix(conn2),
        )
    finally:
        conn2.close()

    zero_out = _run_routing(
        tmp_path / "drift-zero",
        zero_drifted,
        actions=[
            ["snap", ["routing"]],
            ["bump", {"role": "build", "harness": "claude", "step": -5}],
            ["snap", ["routing"]],
        ],
    )
    z_snaps = [step["snap"]["routing"] for step in zero_out["steps"] if "snap" in step]
    z0 = _assert_balanced_draft(
        z_snaps[0], "build", [("claude", 70), ("codex", 30)],
        other_role="review", other_summary="codex 50 · claude 50",
    )
    z0_rows = {r["harness"]: r for r in z0["rows"]}
    assert z0_rows["claude"]["less"]["disabled"] is False
    assert z0_rows["gemini"]["seat"] == "unlisted" and z0_rows["gemini"]["value"] == "70%"
    _assert_balanced_draft(
        z_snaps[1], "build", [("claude", 65), ("codex", 35)],
        other_role="review", other_summary="codex 50 · claude 50",
    )

    recovered = _three_way_snapshot(base, (50, 30, 20), (50, 50, 0), version=9)
    recovered["generated_at_epoch"] += 15
    clean_poll = _run_routing(
        tmp_path / "drift-clean-poll",
        drifted,
        actions=[["poll", recovered], ["snap", ["routing"]]],
    )
    _assert_balanced_draft(
        clean_poll["steps"][-1]["snap"]["routing"], "build", [("claude", 50), ("gemini", 30), ("codex", 20)],
        other_role="review", other_summary="claude 50 · codex 50",
    )


@needs_node
def test_enabled_routing_controls_keep_keyboard_focus_across_seat_kind_redraws(
    tmp_path: Path, base: dict,
) -> None:
    snap = _three_way_snapshot(base, (60, 40, 0), (70, 30, 0), version=7)
    build_aria = "5 more in 100 for codex build"
    review_aria = "5 more in 100 for gemini review"
    out = _run_routing(
        tmp_path / "focus-fallback",
        snap,
        actions=[
            ["focus", ["aria-label", build_aria]],
            ["focused", "aria-label"],
            ["bump", {"role": "build", "harness": "codex", "step": 5}],
            ["focused", "aria-label"],
            ["bump", {"role": "build", "harness": "codex", "step": 5}],
            ["focused", "aria-label"],
            ["snap", ["routing"]],
            ["press", ["data-role", "review"]],
            ["focus", ["aria-label", review_aria]],
            ["focused", "aria-label"],
            ["bump", {"role": "review", "harness": "gemini", "step": 5}],
            ["focused", "aria-label"],
            ["snap", ["routing"]],
        ],
    )
    focused = [step["focused"] for step in out["steps"] if "focused" in step]
    assert focused == [
        ["button", build_aria],
        ["button", build_aria],
        ["button", build_aria],
        ["button", review_aria],
        ["button", review_aria],
    ]
    snaps = [step["snap"]["routing"] for step in out["steps"] if "snap" in step]
    _assert_balanced_draft(snaps[0], "build", [("claude", 50), ("gemini", 40), ("codex", 10)])
    _assert_balanced_draft(snaps[1], "review", [("claude", 65), ("codex", 30), ("gemini", 5)])

    all_null = _three_way_snapshot(base, (None, None, None), (None, None, None), version=None)
    null_out = _run_routing(
        tmp_path / "focus-list-order-btn",
        all_null,
        actions=[
            ["focus", ["aria-label", build_aria]],
            ["focused", "aria-label"],
            ["bump", {"role": "build", "harness": "codex", "step": 5}],
            ["focused", "aria-label"],
        ],
    )
    assert [step["focused"] for step in null_out["steps"] if "focused" in step] == [
        ["button", build_aria],
        ["button", build_aria],
    ]

    partial = _three_way_snapshot(base, (None, 25, None), (None, 30, None), version=None)
    lean_aria = "claude build lean"
    lean_out = _run_routing(
        tmp_path / "focus-list-order-lean",
        partial,
        actions=[
            ["focus", ["aria-label", lean_aria]],
            ["focused", "aria-label"],
            ["lean", {"harness": "claude", "value": "easy"}],
            ["focused", "aria-label"],
        ],
    )
    assert [step["focused"] for step in lean_out["steps"] if "focused" in step] == [
        ["select", lean_aria],
        ["select", lean_aria],
    ]

    polled = _three_way_snapshot(base, (50, 40, 10), (70, 30, 0), version=8)
    polled["generated_at_epoch"] += 10
    poll_out = _run_routing(
        tmp_path / "focus-poll",
        snap,
        actions=[
            ["focus", ["aria-label", build_aria]],
            ["focused", "aria-label"],
            ["poll", polled],
            ["focused", "aria-label"],
        ],
    )
    assert [step["focused"] for step in poll_out["steps"] if "focused" in step] == [
        ["button", build_aria],
        ["button", build_aria],
    ]

    catalog_snap = copy.deepcopy(snap)
    catalog_snap["routing_editor"].update(pools={}, name=None, catalog={
        h: [{"model": m, "efforts": ["max", "xhigh", "high", "medium", "low"]} for m in (f"{h[:3]}-r", f"{h[:3]}-x")]
        for h in ("claude", "gemini", "codex", "cursor")
    })
    newer = copy.deepcopy(catalog_snap)
    newer["generated_at_epoch"] += 10
    bump_gemini = ["click", {"attr": {"aria-label": review_aria}}]
    select_steps = []
    for field, value in (("effort", "max"), ("model", "gem-x")):
        aria = f"gemini review {field}"
        select_steps += [
            bump_gemini, ["focus", ["aria-label", aria]], ["focused", "aria-label"],
            live_editor._set(_ordered_ctl("review", "gemini", **{"data-field": field}), value=value),
            ["focused", "aria-label"], ["poll", newer], ["focused", "aria-label"], ["grab", "routing"],
        ]
    select_out = _drive_mix(tmp_path / "focus-review-selects", catalog_snap, [_ordered_role("review"), *select_steps])
    assert [step["focused"] for step in select_out["steps"] if "focused" in step] == (
        [["select", "gemini review effort"]] * 3 + [["select", "gemini review model"]] * 3)
    after_effort, after_model = [step["grab"] for step in select_out["steps"] if "grab" in step]
    gemini_effort = next(r for r in _parse_routing_detail(after_effort)["rows"] if r["harness"] == "gemini")
    assert (gemini_effort["seat"], gemini_effort["value"], gemini_effort["effort_select"]["value"]) == ("share", "5%", "max")
    gemini_model = next(r for r in _parse_routing_detail(after_model)["rows"] if r["harness"] == "gemini")
    assert (gemini_model["value"], gemini_model["model_select"]["value"]) == ("10%", "gem-x")

    reseated = copy.deepcopy(catalog_snap)
    reseated["generated_at_epoch"] += 10
    reseated["routing_editor"]["version"] = 8
    reseated["mix"]["version"] = 8
    for row in reseated["routing_editor"]["rows"]:
        row["review"]["share"] = {"claude": 65, "codex": 30, "gemini": 5}[row["harness"]]
    for field in ("model", "effort"):
        aria = f"gemini review {field}"
        out = _drive_mix(tmp_path / f"focus-reseat-{field}", catalog_snap, [
            _ordered_role("review"), ["focus", ["aria-label", aria]], ["focused", "aria-label"],
            ["poll", reseated], ["focused", "aria-label"], ["grab", "routing"],
        ])
        assert [step["focused"] for step in out["steps"] if "focused" in step] == [["select", aria]] * 2
        gemini = next(r for r in _parse_routing_detail(next(s["grab"] for s in out["steps"] if "grab" in s))["rows"]
                      if r["harness"] == "gemini")
        assert (gemini["seat"], gemini["value"]) == ("share", "5%")

    for field, value in (("effort", "max"), ("model", "cod-x")):
        aria = f"codex build {field}"
        out = _drive_mix(tmp_path / f"focus-build-{field}", catalog_snap, [
            ["focus", ["aria-label", aria]], ["focused", "aria-label"], ["grab", "routing"],
            ["click", MORE_CODEX], ["focused", "aria-label"],
            live_editor._set(_ordered_ctl("build", "codex", **{"data-field": field}), value=value),
            ["focused", "aria-label"], ["poll", newer], ["focused", "aria-label"], ["grab", "routing"],
        ])
        assert [step["focused"] for step in out["steps"] if "focused" in step] == [["select", aria]] * 4
        before, after = [_parse_routing_detail(step["grab"]) for step in out["steps"] if "grab" in step]
        codex_before = next(r for r in before["rows"] if r["harness"] == "codex")
        codex_after = next(r for r in after["rows"] if r["harness"] == "codex")
        assert (codex_before["seat"], codex_before[f"{field}_select"]["disabled"]) == ("fallback", False)
        assert (codex_after["seat"], codex_after["value"], codex_after[f"{field}_select"]["value"]) == (
            "share", "5%", value)


MIX_STATUS = {"attr": {"role": "status"}, "within": {"id": "routing"}}
MORE_CODEX = {"attr": {"aria-label": "5 more in 100 for codex build"}}
CLAUDE_LEAN = {"attr": {"aria-label": "claude build lean"}}
SAVE_MIX = ["click", live_editor.SAVE]
SETTLE = ["settle", None]
READ_STATUS = ["read", MIX_STATUS]
QUEUED_REPLY = {"status": 202, "body": {"id": "mix-request"}}


DOUBLE_CLICK = (
    "    } else if (kind === 'double') {\n"
    "      const node = pick(arg);\n"
    "      if (!node) throw new Error('nothing to double click: ' + JSON.stringify(arg));\n"
    "      fire(node, 'click');\n"
    "      fire(node, 'click');\n"
)
TYPE_ACTION = (
    "    } else if (kind === 'type') {\n"
    "      const node = pick(arg.pick);\n"
    "      if (!node) throw new Error('nothing to type into: ' + JSON.stringify(arg));\n"
    "      node.value = arg.value;\n"
    "      fire(node, 'input');\n"
)
APPEND_ACTION = (
    "    } else if (kind === 'append') {\n"
    "      const node = pick(arg.pick);\n"
    "      node.value += arg.value;\n"
    "      fire(node, 'input');\n"
)


def _drive_mix(tmp_path, snapshot, actions, *, replies=(QUEUED_REPLY,), session=SIGNED_IN):
    harness = legacy._editor_harness(session, replies)
    return run_harness(
        tmp_path, harness.replace(legacy.ACT_KEY, DOUBLE_CLICK + TYPE_ACTION + APPEND_ACTION + legacy.ACT_KEY),
        render_static_assets(snapshot)["app.js"], snapshot, "accounts", ["routing"], actions,
    )


def _ordered_ctl(role, harness, **field):
    return {"attr": {"data-role": role, "data-harness": harness, **field}}


def _ordered_role(role):
    return ["click", {"attr": {"data-role": role}}]


def _ordered_catalog_snapshot(base, *, version=None):
    snapshot = _routing_snapshot(base, mix={"version": version, "saved_at": None})
    snapshot["routing_editor"].update(pools={}, name=None, catalog={
        h: [{"model": c["model"], "efforts": ["max", "xhigh", "high", "medium", "low"]}
            for role in snapshot["routing"]["roles"] for c in role["candidates"] if c["harness"] == h]
        for h in ("claude", "gemini", "codex", "cursor")
    })
    return snapshot


def _pool_of(snapshot, role):
    entry = next(r for r in snapshot["routing"]["roles"] if r["role"] == role)
    return [{k: c[k] for k in ("harness", "model", "effort")} for c in entry["candidates"]]


@needs_node
def test_ordered_pool_controls_and_reorder(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base)
    gem_model = _ordered_ctl("plan", "gemini", **{"data-field": "model"})
    cla_model = _ordered_ctl("plan", "claude", **{"data-field": "model"})
    cla_effort = _ordered_ctl("plan", "claude", **{"data-field": "effort"})
    cla_up = _ordered_ctl("plan", "claude", **{"data-move": "up"})
    gem_up = _ordered_ctl("plan", "gemini", **{"data-move": "up"})
    cod_down = _ordered_ctl("plan", "codex", **{"data-move": "down"})
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role("plan"), ["read", gem_up], ["read", cod_down], ["read", gem_model], ["read", cla_effort],
        ["click", gem_up], ["click", cod_down],
        live_editor._set(cla_model, value="cla-rev"),
        live_editor._set(cla_effort, value="max"), ["click", cla_up], ["grab", "routing"],
        _ordered_role("orchestrate"), ["read", _ordered_ctl("orchestrate", "gemini", **{"data-field": "effort"})],
        ["read", _ordered_ctl("orchestrate", "gemini", **{"data-field": "model"})],
        _ordered_role("qa"), ["read", _ordered_ctl("qa", "cursor", **{"data-field": "model"})],
        ["read", _ordered_ctl("qa", "cursor", **{"data-field": "effort"})],
        SAVE_MIX, SETTLE,
    ])
    first, last, model, effort, orchestrate, orch_model, qa, qa_effort = live_editor._reads(out)
    assert first["disabled"] and last["disabled"]
    assert (model["value"], model["text"]) == ("gem-plan", "gem-alphagem-plangem-orch")
    assert (orch_model["value"], orch_model["text"]) == ("gem-orch", model["text"])
    assert (qa["value"], qa["text"]) == ("cur-qa", "cur-perfcur-qa")
    for control, value in ((effort, "low"), (orchestrate, "low"), (qa_effort, "low")):
        assert (control["value"], control["text"]) == (value, "maxxhighhighmediumlow")
    html = next(step["grab"] for step in out["steps"] if "grab" in step)
    detail = _parse_routing_detail(html)
    assert [r["harness"] for r in detail["rows"]] == ["claude", "gemini", "codex"]
    assert [r["value"] for r in detail["rows"]] == ["0%", "100%", "0%"]
    assert detail["buttons"]["plan"]["summary"] == "gemini 100"
    assert detail["buttons"]["orchestrate"]["summary"] == "codex 100"
    assert detail["buttons"]["qa"]["summary"] == "cursor 100"
    assert detail["segments"] == [("mc-a-rt-h-gemini", 100, "gem-plan · 100")]
    (post,) = live_editor._posts(out)
    body = post["body"]
    assert body["expect"] is None
    assert body["pools"] == {"plan": [
        {"harness": "claude", "model": "cla-rev", "effort": "max"},
        {"harness": "gemini", "model": "gem-plan", "effort": "medium"},
        {"harness": "codex", "model": "cdx-plan", "effort": "medium"},
    ]}
    assert "name" not in body


@needs_node
@pytest.mark.parametrize("role", ["plan", "review", "build"])
@pytest.mark.parametrize("version", [None, 7], ids=["tracked-defaults", "saved-defaults"])
def test_pool_only_edit_keeps_tracked_shares(tmp_path, version, role):
    snapshot = live_editor._defaults(tmp_path / "db")
    if version is not None:
        snapshot["routing_editor"].update(version=version, shares_defaults=True)
        snapshot["mix"]["version"] = version
    model = _ordered_ctl(role, "gemini", **{"data-field": "model"})
    applied = copy.deepcopy(snapshot)
    applied["routing_editor"].update(version=8, shares_defaults=True, pools={role: [
        {**c, "model": "gemini-4-hydrogen"} if c["harness"] == "gemini" else c for c in _pool_of(snapshot, role)
    ]})
    applied["mix"]["version"] = 8
    applied["generated_at_epoch"] += 5
    applied = live_editor._with_results(applied, live_editor._result_row(
        "mix-request", previous="defaults" if version is None else "v7", new="v8"))
    out = _drive_mix(tmp_path / "node", snapshot, [
        ["grab", "routing"], _ordered_role(role), ["read", model],
        live_editor._set(model, value="gemini-4-hydrogen"), ["grab", "routing"],
        _ordered_role("build"), ["grab", "routing"], SAVE_MIX, SETTLE,
        ["poll", applied], READ_STATUS, ["grab", "routing"],
        ["read", live_editor.SAVE], ["read", live_editor.RESET],
    ])
    initial, *later = [step["grab"] for step in out["steps"] if "grab" in step]
    for html in [initial, *later]:
        buttons = _parse_role_buttons(html)
        assert buttons["build"]["summary"] == "gemini 25 · 75 by list order"
        assert buttons["review"]["summary"] == "by list order"
    build_draft = _parse_routing_detail(later[1])
    assert [row["seat"] for row in build_draft["rows"]] == ["list_order", "list_order", "share", "list_order"]
    original_model, status, save, reset = live_editor._reads(out)
    assert original_model["value"] == "gemini-4-neon"
    assert status["text"] == "applied: saved version 8"
    assert save["disabled"] and not reset["disabled"]
    assert live_editor._posts(out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
        "body": {"target": "routing", "op": "save", "expect": version, "value": None,
                 "pools": applied["routing_editor"]["pools"]},
    }]


@needs_node
@pytest.mark.parametrize("role", ["plan", "review", "build"])
@pytest.mark.parametrize("saved", [False, True], ids=["tracked-shares", "explicit-shares"])
def test_pool_only_request_preserves_shares_after_apply(tmp_path, saved, role):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    if saved:
        assert live_editor._save(db, yml, "req-1", live_editor.OVERRIDE, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    model = _ordered_ctl(role, "gemini", **{"data-field": "model"})
    out = _drive_mix(tmp_path / "edit", snapshot, [
        _ordered_role(role), live_editor._set(model, value="gemini-4-hydrogen"), SAVE_MIX, SETTLE,
    ])
    (post,) = live_editor._posts(out)
    active_pool = [
        c for c in _pool_of(snapshot, role)
        if not (saved and role in ("build", "review") and c["harness"] == "cursor")
    ]
    if saved and role == "build":
        sent = {
            "claude": {"difficulty": "hard", "build": 50, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
            "codex": {"difficulty": "any", "build": 25, "review": 50, "plan": 0, "orchestrate": 0, "qa": 0},
            "gemini": {"difficulty": "easy", "build": 25, "review": 0, "plan": 0, "orchestrate": 0, "qa": 0},
        }
    else:
        sent = None
    assert post["body"]["value"] == sent
    assert post["body"]["pools"] == {role: [
        {**c, "model": "gemini-4-hydrogen"} if c["harness"] == "gemini" else c for c in active_pool
    ]}
    request = settings_apply.parse_request(json.dumps({
        **post["body"], "id": "req-2", "actor": "max",
        "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), "req-2")
    assert isinstance(request, settings_apply.RoutingRequest)
    outcome = live_editor._save(db, yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)
    assert outcome.result == "applied"
    updated = live_editor.routing_snapshot(db, log, yml)
    editor = updated["routing_editor"]
    rows = copy.deepcopy(snapshot["routing_editor"]["rows"])
    if role in ("review", "build", "plan"):
        next(row for row in rows if row["harness"] == "gemini")[role]["model"] = "gemini-4-hydrogen"
    if saved and role == "build":
        assert [r["harness"] for r in editor["rows"] if r["build"]["listed"]] == ["claude", "codex", "gemini"]
        assert next(r for r in editor["rows"] if r["harness"] == "gemini")["build"]["model"] == "gemini-4-hydrogen"
    else:
        if saved and role == "review":
            cursor = next(row for row in rows if row["harness"] == "cursor")
            cursor["review"] = {"model": None, "listed": False, "on": False, "share": None, "flag": None}
        assert editor["rows"] == rows
    assert editor.get("shares_defaults", False) is (not saved)
    assert editor["version"] == outcome.row
    reloaded = _drive_mix(tmp_path / "reload", updated, [
        ["grab", "routing"], _ordered_role(role), ["read", model], ["read", live_editor.SAVE],
    ])
    html = next(step["grab"] for step in reloaded["steps"] if "grab" in step)
    server = _inner(accounts.main(updated), "routing")
    expected = ("claude 50 · codex 25 · gemini 25", "codex 50 · claude 50") if saved else (
        "gemini 25 · 75 by list order", "by list order")
    for markup in (html, server):
        buttons = _parse_role_buttons(markup)
        assert (buttons["build"]["summary"], buttons["review"]["summary"]) == expected
    selected, save = live_editor._reads(reloaded)
    assert selected["value"] == "gemini-4-hydrogen" and save["disabled"]


@needs_node
def test_versioned_default_shares_survive_pool_refusal_discard_and_reset(tmp_path):
    snapshot = live_editor._defaults(tmp_path / "db")
    snapshot["routing_editor"].update(version=7, shares_defaults=True)
    snapshot["mix"]["version"] = 7
    model = _ordered_ctl("plan", "gemini", **{"data-field": "model"})
    refused = live_editor._with_results(snapshot, live_editor._result_row(
        "mix-request", result="refused", new=None, error="changed"))
    default = copy.deepcopy(snapshot)
    default["routing_editor"].update(version=None)
    del default["routing_editor"]["shares_defaults"]
    default["mix"]["version"] = None
    default["generated_at_epoch"] = refused["generated_at_epoch"] + 5
    default = live_editor._with_results(default, live_editor._result_row(
        "reset-request", op="reset", previous="v7", new="defaults"))
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("plan"), live_editor._set(model, value="gemini-4-hydrogen"),
        SAVE_MIX, SETTLE, ["poll", refused], READ_STATUS, ["grab", "routing"],
        ["click", live_editor.DISCARD], ["read", model], ["grab", "routing"],
        _ordered_role("build"), live_editor._set(CLAUDE_LEAN, value="easy"), ["grab", "routing"],
        ["click", live_editor.DISCARD], ["grab", "routing"],
        ["click", live_editor.RESET], ["click", live_editor.CONFIRM_RESET], SETTLE,
        ["poll", default], READ_STATUS, ["grab", "routing"],
    ], replies=[QUEUED_REPLY, {"status": 202, "body": {"id": "reset-request"}}])
    refused_html, discarded, materialized, clean, reset = [step["grab"] for step in out["steps"] if "grab" in step]
    for html in (refused_html, discarded, clean, reset):
        buttons = _parse_role_buttons(html)
        assert buttons["build"]["summary"] == "gemini 25 · 75 by list order"
        assert buttons["review"]["summary"] == "by list order"
    edited = _assert_balanced_draft(materialized, "build", [
        ("claude", 75), ("codex", 0), ("gemini", 25), ("cursor", 0),
    ], other_role="review", other_summary="codex 100")
    assert next(row for row in edited["rows"] if row["harness"] == "claude")["lean_select"]["value"] == "easy"
    status, restored_model, reset_status = live_editor._reads(out)
    assert status["text"] == "refused: another change was saved first"
    assert restored_model["value"] == "gemini-4-neon"
    assert reset_status["text"] == "applied: tracked defaults"
    first, second = [p["body"] for p in live_editor._posts(out)]
    assert (first["expect"], first["value"]) == (7, None)
    assert second == {"target": "routing", "op": "reset", "expect": 7}


@needs_node
def test_default_share_overlay_signed_out_matches_server(tmp_path):
    snapshot = live_editor._defaults(tmp_path / "db")
    snapshot["routing_editor"].update(version=7, shares_defaults=True)
    snapshot["mix"]["version"] = 7
    codex = next(row for row in snapshot["routing_editor"]["rows"] if row["harness"] == "codex")
    codex["build"]["share"] = 0
    out = _drive_mix(tmp_path / "node", snapshot, [
        ["grab", "routing"], _ordered_role("review"),
    ], session={"signed_in": False})
    build = next(step["grab"] for step in out["steps"] if "grab" in step)
    review = out["html"]["routing"]
    assert build == _inner(accounts.main(snapshot), "routing")
    assert _parse_role_buttons(build)["build"]["summary"] == "gemini 25 · 75 by list order"
    codex_row = next(row for row in _parse_routing_detail(build)["rows"] if row["harness"] == "codex")
    assert (codex_row["seat"], codex_row["value"]) == ("share", "<1%")
    assert _parse_role_buttons(review)["review"]["summary"] == "by list order"
    gemini = next(row for row in _parse_routing_detail(review)["rows"] if row["harness"] == "gemini")
    assert gemini["seat"] == "list_order"


@needs_node
def test_ordered_pool_save_preserves_overlay_and_name(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    saved = {"pools": {
        "qa": [{"harness": "claude", "model": "claude-opus-5-5", "effort": "max"}],
        "plan": [{"harness": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
                 {"harness": "codex", "model": "gpt-6.2-astra", "effort": "low"}],
    }, "name": "Monday mix", "shares": live_editor.OVERRIDE}
    live_editor._save(db, yml, "req-1", saved, expect=None)
    snapshot = live_editor.routing_snapshot(db, log, yml)
    assert snapshot["routing_editor"]["pools"] == saved["pools"]
    model = _ordered_ctl("plan", "claude", **{"data-field": "model"})
    effort = _ordered_ctl("plan", "claude", **{"data-field": "effort"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        ["click", MORE_CODEX], _ordered_role("plan"), ["read", effort],
        live_editor._set(model, value="claude-sonnet-5-6"), live_editor._set(effort, value="max"),
        ["click", _ordered_ctl("plan", "codex", **{"data-move": "up"})],
        SAVE_MIX, SETTLE,
    ])
    assert live_editor._reads(out)[0]["value"] == "xhigh"
    shares = {
        "claude": {"difficulty": "hard", "build": 45, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 30, "review": 50, "plan": 0, "orchestrate": 0},
        "gemini": {"difficulty": "easy", "build": 25, "review": 0, "orchestrate": 0},
    }
    pools = {**saved["pools"], "plan": [
        saved["pools"]["plan"][1], {"harness": "claude", "model": "claude-sonnet-5-6", "effort": "max"},
    ]}
    expected = {"target": "routing", "op": "save", "expect": 1,
                "value": shares, "pools": pools, "name": saved["name"]}
    assert live_editor._posts(out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"], "body": expected,
    }]
    request = settings_apply.parse_request(json.dumps({
        **live_editor._posts(out)[0]["body"], "id": "req-2", "actor": "max",
        "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), "req-2")
    assert isinstance(request, settings_apply.RoutingRequest)
    applied = live_editor._save(db, yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)
    assert applied.result == "applied"
    editor = live_editor.routing_snapshot(db, log, yml)["routing_editor"]
    assert (editor["version"], editor["pools"], editor["name"]) == (2, pools, saved["name"])


@needs_node
@pytest.mark.parametrize(("role", "dropped", "moves"), [("review", "cursor", False), ("plan", "gemini", False),
                                                       ("plan", "gemini", True)])
def test_pool_edit_rebases_onto_changed_membership_before_save(tmp_path, role, dropped, moves):
    db, log = live_editor.seeded(tmp_path / "db")
    snapshot = live_editor.routing_snapshot(db, log, live_editor._yml(tmp_path))
    after_yml = live_editor._yml(tmp_path, drop=((dropped, role),), name="after.yml")
    after = live_editor.routing_snapshot(db, log, after_yml)
    after["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    assert dropped in [c["harness"] for c in _pool_of(snapshot, role)]
    assert snapshot["routing_editor"]["version"] is after["routing_editor"]["version"] is None
    model = _ordered_ctl(role, "claude", **{"data-field": "model"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role(role), live_editor._set(model, value="claude-sonnet-5-6"),
        *([["click", {"attr": {"data-role": role, "data-harness": "claude", "data-move": "down"}}]] if moves else []),
        ["poll", after], ["grab", "routing"], SAVE_MIX, SETTLE,
    ])
    shown = [r["harness"] for r in _parse_routing_detail(next(s["grab"] for s in out["steps"] if "grab" in s))["rows"]
             if r["model_select"]]
    rebased = [{**c, "model": "claude-sonnet-5-6"} if c["harness"] == "claude" else c for c in _pool_of(after, role)]
    if moves:
        rebased.reverse()
    (post,) = live_editor._posts(out)
    assert post["body"]["pools"] == {role: rebased}
    assert [c["harness"] for c in rebased] == shown
    request = settings_apply.parse_request(json.dumps({
        **post["body"], "id": "req-2", "actor": "max", "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), "req-2")
    applied = live_editor._save(db, after_yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)
    assert applied.result == "applied"
    assert _pool_of(live_editor.routing_snapshot(db, log, after_yml), role) == rebased


@needs_node
def test_review_model_and_effort_save_with_shares_and_read_back(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    saved = {"pools": {
        "qa": [{"harness": "claude", "model": "claude-opus-5-5", "effort": "max"}],
        "plan": [{"harness": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
                 {"harness": "codex", "model": "gpt-6.2-astra", "effort": "low"}],
    }, "name": "Monday mix", "shares": live_editor.OVERRIDE}
    assert live_editor._save(db, yml, "req-1", saved, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    model = _ordered_ctl("review", "claude", **{"data-field": "model"})
    effort = _ordered_ctl("review", "claude", **{"data-field": "effort"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), ["read", model], ["read", effort],
        live_editor._set(model, value="claude-sonnet-5-6"), live_editor._set(effort, value="low"),
        ["click", {"attr": {"aria-label": "5 more in 100 for codex review"}}],
        SAVE_MIX, SETTLE,
    ])
    model_read, effort_read = live_editor._reads(out)
    assert (model_read["value"], model_read["text"]) == (
        "claude-opus-5-6", "claude-haiku-5-5claude-opus-5-6claude-sonnet-5-6")
    assert (effort_read["value"], effort_read["text"]) == ("medium", "maxxhighhighmediumlow")
    shares = {
        "claude": {"difficulty": "hard", "build": 50, "review": 45, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 25, "review": 55, "plan": 0, "orchestrate": 0},
        "gemini": {"difficulty": "easy", "build": 25, "review": 0, "orchestrate": 0},
    }
    review = [{"harness": "claude", "model": "claude-sonnet-5-6", "effort": "low"} if c["harness"] == "claude"
              else c for c in _pool_of(snapshot, "review") if c["harness"] != "cursor"]
    pools = {**saved["pools"], "review": review}
    assert live_editor._posts(out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
        "body": {"target": "routing", "op": "save", "expect": 1,
                 "value": shares, "pools": pools, "name": saved["name"]},
    }]
    request = settings_apply.parse_request(json.dumps({
        **live_editor._posts(out)[0]["body"], "id": "req-2", "actor": "max",
        "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), "req-2")
    assert isinstance(request, settings_apply.RoutingRequest)
    applied = live_editor._save(db, yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)
    assert applied.result == "applied"
    updated = live_editor.routing_snapshot(db, log, yml)
    editor = updated["routing_editor"]
    assert (editor["version"], editor["pools"], editor["name"]) == (2, pools, saved["name"])
    assert _pool_of(updated, "review") == review
    seats = {row["harness"]: row["review"] for row in editor["rows"]}
    assert seats["claude"]["model"] == "claude-sonnet-5-6"
    assert sum(seat["share"] or 0 for seat in seats.values()) == 100
    assert {h for h, s in seats.items() if s["listed"] and s["on"]} == {
        row["harness"] for row in snapshot["routing_editor"]["rows"] if row["review"]["listed"] and row["review"]["on"]}
    reloaded = _drive_mix(tmp_path / "reload", updated, [
        _ordered_role("review"), ["read", model], ["read", effort], ["grab", "routing"],
    ])
    assert [(r["value"], r["disabled"]) for r in live_editor._reads(reloaded)] == [
        ("claude-sonnet-5-6", False), ("low", False)]
    signed_in = _parse_routing_detail(next(step["grab"] for step in reloaded["steps"] if "grab" in step))
    assert [(r["harness"], r["value"]) for r in signed_in["rows"] if r["seat"] in ("share", "fallback")] == [
        ("codex", "55%"), ("claude", "45%"), ("gemini", "0%")]
    ssr = accounts.routing_panel(accounts.routing_model(updated), "review")
    claude_ssr = re.search(r'mc-a-rt-seat-share" data-harness="claude">(.*?)</div>', ssr, re.S)
    assert claude_ssr and ">claude-sonnet-5-6<" in claude_ssr.group(1) and ">low<" in claude_ssr.group(1)
    ssr = _inner(accounts.main(updated), "routing")
    assert _parse_role_buttons(ssr)["review"]["summary"] == "codex 55 · claude 45"


def _after_yml(tmp_path, mutate, *, drop=()):
    path = live_editor._yml(tmp_path, drop=drop, name="after.yml")
    table = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(table["roles"])
    path.write_text(yaml.safe_dump(table), encoding="utf-8")
    return path


BUILD_SAVED = {
    "pools": {"qa": [{"harness": "claude", "model": "claude-opus-5-5", "effort": "max"}]},
    "name": "Monday mix",
    "shares": {
        "claude": {"difficulty": "hard", "build": 65, "review": 50},
        "codex": {"difficulty": "any", "review": 50},
        "cursor": {"difficulty": "any", "build": 25},
        "gemini": {"difficulty": "easy", "build": 10, "review": 0},
    },
}


def _subtype_cursor_no_gemini_build(roles):
    for slot in [slot for slot in roles if slot.split(":")[0] == "build"]:
        roles[slot] = [c for c in roles[slot] if c["harness"] not in ("gemini", "cursor")]
    roles["build:feature"].append({"harness": "cursor", "model": "grok-4.7-xhigh", "effort": "high"})


def _build_fixture(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    assert live_editor._save(db, live_editor._yml(tmp_path), "req-1", BUILD_SAVED, expect=None).result == "applied"
    yml = _after_yml(tmp_path, _subtype_cursor_no_gemini_build)
    snapshot = live_editor.routing_snapshot(db, log, yml)
    seats = {row["harness"]: row["build"] for row in snapshot["routing_editor"]["rows"]}
    assert (seats["codex"]["listed"], seats["codex"]["on"]) == (True, False)
    assert (seats["gemini"]["listed"], seats["gemini"]["flag"]) == (False, "unlisted")
    assert [c["harness"] for c in _pool_of(snapshot, "build")] == ["claude", "codex"]
    assert [c["harness"] for c in _pool_of(snapshot, "build:feature")] == ["claude", "codex", "cursor"]
    return db, log, yml, snapshot


def _apply(db, yml, body, request_id="req-2"):
    request = settings_apply.parse_request(json.dumps({
        **body, "id": request_id, "actor": "max", "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), request_id)
    assert isinstance(request, settings_apply.RoutingRequest)
    return live_editor._save(db, yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)


BUILD_POOL = [
    {"harness": "claude", "model": "claude-opus-5-6", "effort": "medium"},
    {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"},
    {"harness": "cursor", "model": "grok-4.7-xhigh", "effort": "high"},
]


@needs_node
def test_build_model_and_effort_save_with_shares_and_read_back(tmp_path):
    db, log, yml, snapshot = _build_fixture(tmp_path / "full")
    model = _ordered_ctl("build", "claude", **{"data-field": "model"})
    effort = _ordered_ctl("build", "claude", **{"data-field": "effort"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["read", model], ["read", effort],
        ["read", _ordered_ctl("build", "cursor", **{"data-field": "model"})],
        live_editor._set(model, value="claude-sonnet-5-6"), live_editor._set(effort, value="low"),
        live_editor._set(CLAUDE_LEAN, value="easy"),
        ["click", {"attr": {"aria-label": "5 more in 100 for cursor build"}}], ["grab", "routing"],
        SAVE_MIX, SETTLE,
    ])
    model_read, effort_read, cursor_model = live_editor._reads(out)
    assert (model_read["value"], model_read["text"]) == (
        "claude-opus-5-6", "claude-haiku-5-5claude-opus-5-6claude-sonnet-5-6")
    assert (effort_read["value"], effort_read["text"]) == ("medium", "maxxhighhighmediumlow")
    assert (cursor_model["value"], cursor_model["text"]) == ("grok-4.7-xhigh", "grok-4.7-xhigh")
    drafted = _parse_routing_detail(next(step["grab"] for step in out["steps"] if "grab" in step))
    assert [(r["harness"], r["seat"], r["value"]) for r in drafted["rows"]] == [
        ("claude", "share", "70%"), ("cursor", "share", "30%"),
        ("gemini", "unlisted", "10%")]
    assert [bool(r["model_select"]) for r in drafted["rows"]] == [True, True, False]
    assert drafted["rows"][0]["lean_select"]["value"] == "easy"
    shares = {
        "claude": {"difficulty": "easy", "build": 70, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "review": 50, "plan": 0, "orchestrate": 0},
        "cursor": {"difficulty": "any", "build": 30},
        "gemini": {"difficulty": "easy", "review": 0, "plan": 0, "orchestrate": 0},
    }
    build = [{"harness": "claude", "model": "claude-sonnet-5-6", "effort": "low"}, BUILD_POOL[2]]
    pools = {**BUILD_SAVED["pools"], "build": build}
    assert live_editor._posts(out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
        "body": {"target": "routing", "op": "save", "expect": 1,
                 "value": shares, "pools": pools, "name": BUILD_SAVED["name"]},
    }]
    assert _apply(db, yml, live_editor._posts(out)[0]["body"]).result == "applied"
    updated = live_editor.routing_snapshot(db, log, yml)
    editor = updated["routing_editor"]
    assert (editor["version"], editor["pools"], editor["name"]) == (2, pools, BUILD_SAVED["name"])
    for slot in ("build", "build:feature", "build:bug", "build:refactor", "build:perf"):
        assert _pool_of(updated, slot) == build, slot
    seats = {row["harness"]: row["build"] for row in editor["rows"]}
    assert not seats["codex"]["listed"]
    assert not seats["gemini"]["listed"] and seats["gemini"]["flag"] is None
    reloaded = _drive_mix(tmp_path / "reload", updated, [
        _ordered_role("build"), ["read", model], ["read", effort], ["grab", "routing"],
    ])
    assert [(r["value"], r["disabled"]) for r in live_editor._reads(reloaded)] == [
        ("claude-sonnet-5-6", False), ("low", False)]
    signed_in = _parse_routing_detail(next(step["grab"] for step in reloaded["steps"] if "grab" in step))
    assert [(r["harness"], r["seat"], r["value"]) for r in signed_in["rows"]] == [
        ("claude", "share", "70%"), ("cursor", "share", "30%")]
    ssr = accounts.routing_panel(accounts.routing_model(updated), "build")
    claude_ssr = re.search(r'mc-a-rt-seat-share" data-harness="claude">(.*?)</div>', ssr, re.S)
    assert claude_ssr and ">claude-sonnet-5-6<" in claude_ssr.group(1) and ">low<" in claude_ssr.group(1)


@needs_node
def test_build_pool_only_save_sends_saved_shares_without_the_unlisted_row(tmp_path):
    db, log, yml, snapshot = _build_fixture(tmp_path / "pool-only")
    effort = _ordered_ctl("build", "cursor", **{"data-field": "effort"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), live_editor._set(effort, value="max"), SAVE_MIX, SETTLE,
    ])
    shares = {
        "claude": {"difficulty": "hard", "build": 75, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "review": 50, "plan": 0, "orchestrate": 0},
        "cursor": {"difficulty": "any", "build": 25},
        "gemini": {"difficulty": "easy", "review": 0, "plan": 0, "orchestrate": 0},
    }
    build = [BUILD_POOL[0], {**BUILD_POOL[2], "effort": "max"}]
    (post,) = live_editor._posts(out)
    assert post["body"] == {"target": "routing", "op": "save", "expect": 1, "value": shares,
                            "pools": {**BUILD_SAVED["pools"], "build": build}, "name": BUILD_SAVED["name"]}
    refused = _apply(db, yml, {**post["body"], "value": None}, "req-null")
    assert (refused.result, refused.error) == ("refused", "unknown-harness")
    assert _apply(db, yml, post["body"]).result == "applied"
    assert _pool_of(live_editor.routing_snapshot(db, log, yml), "build:perf") == build


def _review_inherits(roles):
    roles["review"] = "inherit"


@needs_node
@pytest.mark.parametrize("edit", ["pool", "shares"])
def test_build_save_skips_the_total_of_a_role_with_no_seats(tmp_path, edit):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = _after_yml(tmp_path, _review_inherits)
    shares = {h: {k: v for k, v in s.items() if k != "review"} for h, s in live_editor.OVERRIDE.items()}
    assert live_editor._save(db, yml, "req-1", shares, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    assert not any(row["review"]["listed"] for row in snapshot["routing_editor"]["rows"])
    change = (live_editor._set(_ordered_ctl("build", "codex", **{"data-field": "effort"}), value="max")
              if edit == "pool" else ["click", MORE_CODEX])
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), change, ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
    ])
    (save,) = live_editor._reads(out)
    assert save["disabled"] is False
    (post,) = live_editor._posts(out)
    assert all("review" not in seat for seat in post["body"]["value"].values())
    assert _apply(db, yml, post["body"]).result == "applied"


def _swap_first_two(role):
    def mutate(roles):
        roles[role][0], roles[role][1] = roles[role][1], roles[role][0]
    return mutate


def _drop_gemini_review_effort(roles):
    next(c for c in roles["review"] if c["harness"] == "gemini").pop("effort")


@needs_node
def test_review_pool_edit_rebases_onto_reordered_tracked_pool(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    snapshot = live_editor.routing_snapshot(db, log, live_editor._yml(tmp_path))
    after_yml = _after_yml(tmp_path, _swap_first_two("review"))
    after = live_editor.routing_snapshot(db, log, after_yml)
    after["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    assert [c["harness"] for c in _pool_of(after, "review")][:2] == [
        c["harness"] for c in _pool_of(snapshot, "review")][1::-1]
    model = _ordered_ctl("review", "claude", **{"data-field": "model"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), live_editor._set(model, value="claude-sonnet-5-6"),
        ["poll", after], ["grab", "routing"], SAVE_MIX, SETTLE,
    ])
    rebased = [{**c, "model": "claude-sonnet-5-6"} if c["harness"] == "claude" else c
               for c in _pool_of(after, "review")]
    (post,) = live_editor._posts(out)
    assert post["body"]["pools"] == {"review": rebased}
    request = settings_apply.parse_request(json.dumps({
        **post["body"], "id": "req-2", "actor": "max", "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), "req-2")
    applied = live_editor._save(db, after_yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)
    assert applied.result == "applied"
    assert _pool_of(live_editor.routing_snapshot(db, log, after_yml), "review") == rebased


def _feed(db, yml, body, request_id):
    request = settings_apply.parse_request(json.dumps({
        **body, "id": request_id, "actor": "max", "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), request_id)
    return live_editor._save(db, yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)


@needs_node
def test_review_pool_edit_survives_newer_version_and_conflict_then_discard_loads_latest(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    assert live_editor._save(db, yml, "req-1", live_editor.OVERRIDE, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    newer = [{**c, "effort": "max"} if c["harness"] == "codex" else c for c in _pool_of(snapshot, "review")]
    assert live_editor._save(db, yml, "req-2", {"shares": live_editor.OVERRIDE, "pools": {"review": newer}},
                             expect=1).result == "applied"
    later = live_editor.routing_snapshot(db, log, yml)
    later["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    assert (snapshot["routing_editor"]["version"], later["routing_editor"]["version"]) == (1, 2)
    assert _pool_of(later, "review") == newer
    claude = _ordered_ctl("review", "claude", **{"data-field": "effort"})
    codex = _ordered_ctl("review", "codex", **{"data-field": "effort"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), live_editor._set(claude, value="low"), ["poll", later],
        ["read", claude], ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
        READ_STATUS, ["read", claude], ["read", live_editor.SAVE], ["read", live_editor.DISCARD],
        ["click", live_editor.DISCARD], ["read", claude], ["read", codex], ["read", live_editor.SAVE],
        live_editor._set(claude, value="high"), SAVE_MIX, SETTLE,
    ], replies=[{"status": 409, "body": {"error": "changed"}}, QUEUED_REPLY])
    polled, polled_save, status, kept, kept_save, kept_discard, discarded, codex_read, clean_save = (
        live_editor._reads(out))
    assert polled["value"] == "low" and not polled_save["disabled"], "dirty edit survives the newer version"
    assert status["text"] == "error: another change was saved first"
    assert kept["value"] == "low" and not kept_save["disabled"] and not kept_discard["disabled"]
    claude_later = next(c["effort"] for c in newer if c["harness"] == "claude")
    assert (discarded["value"], codex_read["value"], clean_save["disabled"]) == (claude_later, "max", True)
    first, second = [p["body"] for p in live_editor._posts(out)]
    active_newer = [c for c in newer if c["harness"] != "cursor"]
    rebased = [{**c, "effort": "low"} if c["harness"] == "claude" else c for c in active_newer]
    assert (first["expect"], first["value"], first["pools"]) == (1, None, {"review": rebased})
    refusal = _feed(db, yml, first, "req-3")
    assert (refusal.result, refusal.error) == ("refused", "changed")
    latest = [{**c, "effort": "high"} if c["harness"] == "claude" else c for c in active_newer]
    assert (second["expect"], second["value"], second["pools"]) == (2, None, {"review": latest})


@needs_node
def test_review_model_cross_family_refusal_keeps_edit_then_discard_and_reset(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    shares = {
        "claude": {"difficulty": "hard", "build": 50},
        "codex": {"difficulty": "any", "build": 25},
        "gemini": {"difficulty": "easy", "build": 25},
        "cursor": {"difficulty": "any", "review": 100},
    }
    assert live_editor._save(db, yml, "req-1", shares, expect=None).result == "applied"
    routing_settings.add_model(db, "cursor", "claude-opus-5-5")
    snapshot = live_editor.routing_snapshot(db, log, yml)
    saved_model = next(c["model"] for c in _pool_of(snapshot, "review") if c["harness"] == "cursor")
    edited = [{**c, "model": "claude-opus-5-5"} for c in _pool_of(snapshot, "review") if c["harness"] == "cursor"]
    expected = {"target": "routing", "op": "save", "expect": 1, "value": None, "pools": {"review": edited}}
    refusal = _feed(db, yml, expected, "mix-request")
    assert (refusal.result, refusal.error) == ("refused", "no-cross-family-reviewer")
    refused = live_editor._with_results(snapshot, live_editor._result_row(
        "mix-request", result="refused", new=None, error=refusal.error))
    assert live_editor._reset(db, yml, "reset-request", expect=1).result == "applied"
    defaults = live_editor.routing_snapshot(db, log, yml)
    defaults["generated_at_epoch"] = refused["generated_at_epoch"] + 5
    defaults = live_editor._with_results(defaults, live_editor._result_row(
        "reset-request", op="reset", previous="v1", new="defaults"))
    model = _ordered_ctl("review", "cursor", **{"data-field": "model"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), live_editor._set(model, value="claude-opus-5-5"), SAVE_MIX, SETTLE,
        ["poll", refused], READ_STATUS, ["read", model], ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
        ["click", live_editor.DISCARD], ["read", model], live_editor._set(model, value="claude-opus-5-5"),
        ["click", live_editor.RESET], ["click", live_editor.CONFIRM_RESET], SETTLE, ["read", model],
        ["poll", defaults], READ_STATUS, ["read", model], ["read", live_editor.SAVE],
    ], replies=[QUEUED_REPLY, {"status": 409, "body": {"error": "changed"}},
                {"status": 202, "body": {"id": "reset-request"}}])
    status, kept, kept_save, discarded, resetting, reset_status, reset_model, reset_save = live_editor._reads(out)
    assert status["text"] == "refused: a builder would have no reviewer from another model family"
    assert kept["value"] == "claude-opus-5-5" and not kept_save["disabled"], "refusal keeps the edit"
    assert discarded["value"] == saved_model == "grok-4.7-xhigh"
    assert resetting["value"] == "claude-opus-5-5" and resetting["disabled"], "edit stays locked while reset is pending"
    assert reset_status["text"] == "applied: tracked defaults"
    assert reset_model["value"] == "grok-4.7-xhigh" and not reset_model["disabled"] and reset_save["disabled"]
    first, again, reset = [p["body"] for p in live_editor._posts(out)]
    assert first == again == expected, "refusal keeps the edit and the expect"
    assert reset == {"target": "routing", "op": "reset", "expect": 1}


@needs_node
def test_build_model_cross_family_refusal_keeps_edit_then_discard_and_reset(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    shares = {
        "claude": {"difficulty": "hard", "build": 50},
        "codex": {"difficulty": "any", "review": 100},
        "cursor": {"difficulty": "any", "build": 25},
        "gemini": {"difficulty": "easy", "build": 25},
    }
    assert live_editor._save(db, yml, "req-1", shares, expect=None).result == "applied"
    routing_settings.add_model(db, "cursor", "gpt-6.2-astra")
    snapshot = live_editor.routing_snapshot(db, log, yml)
    saved_model = next(c["model"] for c in _pool_of(snapshot, "build") if c["harness"] == "cursor")
    edited = [{**c, "model": "gpt-6.2-astra"} if c["harness"] == "cursor" else c
              for c in _pool_of(snapshot, "build") if c["harness"] != "codex"]
    expected_shares = {
        "claude": {"difficulty": "hard", "build": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "review": 100, "plan": 0, "orchestrate": 0, "qa": 0},
        "cursor": {"difficulty": "any", "build": 25},
        "gemini": {"difficulty": "easy", "build": 25, "plan": 0, "orchestrate": 0, "qa": 0},
    }
    expected = {"target": "routing", "op": "save", "expect": 1, "value": expected_shares, "pools": {"build": edited}}
    refusal = _feed(db, yml, expected, "mix-request")
    assert (refusal.result, refusal.error) == ("refused", "no-cross-family-reviewer")
    refused = live_editor._with_results(snapshot, live_editor._result_row(
        "mix-request", result="refused", new=None, error=refusal.error))
    assert live_editor._reset(db, yml, "reset-request", expect=1).result == "applied"
    defaults = live_editor.routing_snapshot(db, log, yml)
    defaults["generated_at_epoch"] = refused["generated_at_epoch"] + 5
    defaults = live_editor._with_results(defaults, live_editor._result_row(
        "reset-request", op="reset", previous="v1", new="defaults"))
    model = _ordered_ctl("build", "cursor", **{"data-field": "model"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), live_editor._set(model, value="gpt-6.2-astra"), SAVE_MIX, SETTLE,
        ["poll", refused], READ_STATUS, ["read", model], ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
        ["click", live_editor.DISCARD], ["read", model], live_editor._set(model, value="gpt-6.2-astra"),
        ["click", live_editor.RESET], ["click", live_editor.CONFIRM_RESET], SETTLE, ["read", model],
        ["poll", defaults], READ_STATUS, ["read", model], ["read", live_editor.SAVE],
    ], replies=[QUEUED_REPLY, {"status": 409, "body": {"error": "changed"}},
                {"status": 202, "body": {"id": "reset-request"}}])
    status, kept, kept_save, discarded, resetting, reset_status, reset_model, reset_save = live_editor._reads(out)
    assert status["text"] == "refused: a builder would have no reviewer from another model family"
    assert kept["value"] == "gpt-6.2-astra" and not kept_save["disabled"], "refusal keeps the edit"
    assert discarded["value"] == saved_model == "grok-4.7-xhigh"
    assert resetting["value"] == "gpt-6.2-astra" and resetting["disabled"], "edit stays locked while reset is pending"
    assert reset_status["text"] == "applied: tracked defaults"
    assert reset_model["value"] == "grok-4.7-xhigh" and not reset_model["disabled"] and reset_save["disabled"]
    first, again, reset = [p["body"] for p in live_editor._posts(out)]
    assert first == again == expected, "refusal keeps the edit and the expect"
    assert reset == {"target": "routing", "op": "reset", "expect": 1}


@needs_node
@pytest.mark.parametrize(("role", "mutate", "drop", "move"), [
    ("review", _drop_gemini_review_effort, (("cursor", "review"),), None),
    ("plan", _swap_first_two("plan"), (), "gemini"),
], ids=["review-default-effort", "plan-both-reordered"])
def test_pool_edit_that_cannot_rebase_is_discarded_not_saved(tmp_path, role, mutate, drop, move):
    db, log = live_editor.seeded(tmp_path / "db")
    snapshot = live_editor.routing_snapshot(db, log, live_editor._yml(tmp_path))
    after = live_editor.routing_snapshot(db, log, _after_yml(tmp_path, mutate, drop=drop))
    after["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    assert after["routing_editor"]["state"] == "ok"
    assert snapshot["routing_editor"]["version"] is after["routing_editor"]["version"] is None
    model = _ordered_ctl(role, "claude", **{"data-field": "model"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role(role), live_editor._set(model, value="claude-sonnet-5-6"),
        *([["click", {"attr": {"data-role": role, "data-harness": move, "data-move": "up"}}]] if move else []),
        ["poll", after], ["grab", "routing"], READ_STATUS, ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
    ])
    assert not live_editor._posts(out)
    status, save = live_editor._reads(out)
    assert status["text"] == accounts.ROUTING_CONFIG["text"]["poolConflict"]
    assert save["disabled"]
    html = next(step["grab"] for step in out["steps"] if "grab" in step)
    claude = next(r for r in _parse_routing_detail(html)["rows"] if r["harness"] == "claude")
    span = next(r for r in _routing_rows(html) if r["harness"] == "claude")["model"]
    assert (claude["model_select"] or {"value": span})["value"] == next(
        c["model"] for c in _pool_of(after, role) if c["harness"] == "claude")


@needs_node
def test_ordered_roles_reverted_edit_and_refusal_discard_reset(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    effort = _ordered_ctl("plan", "claude", **{"data-field": "effort"})
    refused = live_editor._with_results(snapshot, live_editor._result_row(
        "mix-request", result="refused", new=None, error="changed"))
    defaults = _ordered_catalog_snapshot(base)
    defaults["generated_at_epoch"] = refused["generated_at_epoch"] + 5
    defaults = live_editor._with_results(defaults, live_editor._result_row(
        "reset-request", op="reset", previous="v7", new="defaults"))
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role("plan"), live_editor._set(effort, value="max"),
        live_editor._set(effort, value="low"), ["read", live_editor.SAVE],
        _ordered_role("build"), ["click", MORE_CODEX], SAVE_MIX, SETTLE,
        _ordered_role("plan"), ["read", effort], ["poll", refused],
        live_editor._set(effort, value="high"), ["click", live_editor.DISCARD], ["read", effort],
        live_editor._set(effort, value="max"), ["click", live_editor.RESET],
        ["read", effort], ["click", live_editor.CONFIRM_RESET], SETTLE, ["read", effort],
        ["poll", defaults], READ_STATUS, ["read", effort], ["read", live_editor.SAVE],
    ], replies=[QUEUED_REPLY, {"status": 202, "body": {"id": "reset-request"}}])
    clean, pending, restored, confirming, resetting, status, reset_effort, reset_save = live_editor._reads(out)
    assert clean["disabled"] and pending["disabled"] and restored["value"] == "low"
    assert confirming["disabled"] and resetting["disabled"] and resetting["value"] == "max"
    assert status["text"] == "applied: tracked defaults"
    assert reset_effort["value"] == "low" and not reset_effort["disabled"] and reset_save["disabled"]
    first, second = [p["body"] for p in live_editor._posts(out)]
    assert first["value"]["codex"]["build"] == 5 and "pools" not in first
    assert second == {"target": "routing", "op": "reset", "expect": 7}


@needs_node
@pytest.mark.parametrize("receipt", [True, False], ids=["receipt", "http-conflict"])
def test_ordered_roles_keep_dirty_pool_and_pinned_overlay_on_poll_and_refusal(tmp_path, base, receipt):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    pool = [{"harness": "cursor", "model": "cur-qa", "effort": "max"}]
    snapshot["routing_editor"].update(pools={"qa": pool}, name="")
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    later["routing_editor"].update(version=8, name="different mix", pools={"qa": [
        {"harness": "claude", "model": "cla-qa", "effort": "high"},
    ]})
    next_plan = next(r for r in later["routing"]["roles"] if r["role"] == "plan")
    next_plan["candidates"].reverse()
    refused = live_editor._with_results(later, live_editor._result_row(
        "mix-request", result="refused", new=None, error="changed"))
    effort = _ordered_ctl("plan", "claude", **{"data-field": "effort"})
    result_actions = [["read", effort], ["poll", refused]] if receipt else []
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role("plan"), live_editor._set(effort, value="high"), ["poll", later],
        ["read", effort], ["grab", "routing"], SAVE_MIX, SETTLE, *result_actions,
        READ_STATUS, ["read", effort], ["click", live_editor.DISCARD],
        ["read", effort], ["grab", "routing"],
    ], replies=[QUEUED_REPLY if receipt else {"status": 409, "body": {"error": "changed"}}])
    earlier, discarded = [step["grab"] for step in out["steps"] if "grab" in step]
    assert _parse_role_buttons(earlier)["plan"]["summary"] == "codex 100"
    assert _parse_role_buttons(earlier)["qa"]["summary"] == "claude 100"
    assert _parse_role_buttons(discarded)["plan"]["summary"] == "codex 100"
    body = live_editor._posts(out)[0]["body"]
    assert (body["expect"], body["name"], body["pools"]["qa"]) == (7, "", pool)
    assert body["value"] is None
    before, *locked, status, after, restored = live_editor._reads(out)
    assert before["value"] == after["value"] == "high"
    assert all(read["value"] == "high" and read["disabled"] for read in locked)
    assert not after["disabled"] and restored["value"] == "low"
    prefix = "refused: " if receipt else "error: "
    assert status["text"] == prefix + "another change was saved first"


@needs_node
def test_reverting_last_pool_edit_after_poll_does_not_enable_empty_save(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    later["routing_editor"]["version"] = 8
    effort = _ordered_ctl("plan", "claude", **{"data-field": "effort"})
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role("plan"), live_editor._set(effort, value="max"),
        ["poll", later], live_editor._set(effort, value="low"),
        ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
        live_editor._set(effort, value="high"), SAVE_MIX, SETTLE,
    ])
    assert live_editor._reads(out)[0]["disabled"]
    (post,) = live_editor._posts(out)
    assert (post["body"]["expect"], post["body"]["value"]) == (8, None)


@needs_node
@pytest.mark.parametrize("problem", ["no-catalog", "no-candidate", "redacted", "duplicate", "bad-overlay"])
def test_ordered_roles_incomplete_snapshot_stays_read_only(tmp_path, base, problem):
    snapshot = _ordered_catalog_snapshot(base)
    editor = snapshot["routing_editor"]
    plan = next(r for r in snapshot["routing"]["roles"] if r["role"] == "plan")
    if problem == "no-catalog":
        del editor["catalog"]
    elif problem == "no-candidate":
        plan["candidates"].append(None)
    elif problem == "redacted":
        plan["candidates"][0]["model"] = "[redacted]"
    elif problem == "duplicate":
        plan["candidates"].append(plan["candidates"][0])
    else:
        editor["pools"] = {"qa": [{"harness": "claude", "model": "[redacted]", "effort": "high"}]}
    out = _drive_mix(tmp_path, snapshot, [_ordered_role("plan")])
    html = out["html"]["routing"]
    assert 'data-field="model"' not in html and 'data-move=' not in html and 'data-op="save"' not in html
    assert 'data-ctl="add"' not in html
    assert not live_editor._posts(out)


@needs_node
@pytest.mark.parametrize(("role", "balanced"), [
    ("review", [("claude", 65), ("codex", 35)]),
    ("build", [("gemini", 40), ("claude", 55), ("codex", 5)]),
])
@pytest.mark.parametrize("problem", ["no-catalog", "legacy", "partial", "redacted", "null-effort"])
def test_review_without_a_complete_catalog_keeps_spans_and_share_only_save(tmp_path, base, problem, role, balanced):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    editor = snapshot["routing_editor"]
    entry = next(r for r in snapshot["routing"]["roles"] if r["role"] == role)
    if problem == "no-catalog":
        del editor["catalog"]
    elif problem == "legacy":
        editor["catalog"]["claude"] = [{**item, "efforts": ["xhigh", "high", "medium", "low"]}
                                       for item in editor["catalog"]["claude"]]
    elif problem == "partial":
        del editor["catalog"]["codex"]
    elif problem == "redacted":
        entry["candidates"][0]["model"] = "[redacted]"
    else:
        entry["candidates"][1]["effort"] = None
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role(role), ["grab", "routing"],
        ["click", {"attr": {"aria-label": f"5 more in 100 for codex {role}"}}], ["grab", "routing"],
        SAVE_MIX, SETTLE,
    ])
    before, after = [step["grab"] for step in out["steps"] if "grab" in step]
    for html in (before, after):
        assert 'data-field="model"' not in html and 'data-field="effort"' not in html
    _assert_balanced_draft(after, role, balanced)
    (post,) = live_editor._posts(out)
    assert "pools" not in post["body"]
    assert (post["body"]["expect"], post["body"]["value"]["codex"][role]) == (7, dict(balanced)["codex"])


@needs_node
def test_ordered_roles_keep_current_model_outside_catalog_and_keyboard_focus(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base)
    snapshot["routing_editor"]["catalog"]["gemini"] = [{"model": "gem-orch",
        "efforts": ["max", "xhigh", "high", "medium", "low"]}]
    model = _ordered_ctl("plan", "gemini", **{"data-field": "model"})
    move = _ordered_ctl("plan", "codex", **{"data-move": "up"})
    effort = _ordered_ctl("plan", "gemini", **{"data-field": "effort"})
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    changed = copy.deepcopy(later)
    changed["generated_at_epoch"] += 5
    next(r for r in changed["routing"]["roles"] if r["role"] == "qa")["candidates"][1]["effort"] = "high"
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role("plan"), ["read", model], ["focus", ["aria-label", "gemini plan model"]],
        live_editor._set(model, value="gem-orch"), ["focused", "aria-label"],
        ["focus", ["aria-label", "Move codex plan up"]], ["click", move], ["focused", "aria-label"],
        ["focus", ["aria-label", "gemini plan effort"]], live_editor._set(effort, value="max"),
        ["focused", "aria-label"], ["poll", later], ["focused", "aria-label"], ["read", effort],
        ["focus", ["aria-label", "Add cursor to plan"]], ["poll", changed], ["focused", "aria-label"],
        ["click", _add_btn("plan", "cursor")], ["focused", "aria-label"], ["grab", "routing"],
    ])
    selected = live_editor._reads(out)[0]
    assert selected["value"] == "gem-plan" and selected["text"] == "gem-plangem-orch"
    assert live_editor._reads(out)[1]["value"] == "max"
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [
        ["select", "gemini plan model"], ["button", "Move codex plan up"],
        ["select", "gemini plan effort"], ["select", "gemini plan effort"],
        ["button", "Add cursor to plan"], ["select", "cursor plan model"],
    ]
    html = next(step["grab"] for step in out["steps"] if "grab" in step)
    assert [r["harness"] for r in _parse_routing_detail(html)["rows"]] == ["gemini", "codex", "claude", "cursor"]
    assert "style=" not in html and "<form" not in html and not re.search(r"\son[a-z]+=", html)


def _add_btn(role, harness):
    return {"attr": {"data-role": role, "data-add": harness}}


def _attrs(markup):
    return {k: unescape(v) for k, v in re.findall(r'([a-z-]+)="([^"]*)"', markup)}


def _add_group(html):
    match = re.search(r'<div class="mc-a-rt-add"([^>]*)>(.*?)</div>', html, flags=re.S)
    if not match:
        return None
    body = match.group(2)
    label = re.search(r'<span class="mc-a-rt-add-label">([^<]*)</span>', body)
    note = re.search(r'<p class="mc-a-rt-add-none">([^<]*)</p>', body)
    buttons = [_attrs(attrs) | {"text": unescape(text)}
               for attrs, text in re.findall(r'<button([^>]*)>([^<]*)</button>', body)]
    return {"attrs": _attrs(match.group(1)), "label": label and unescape(label.group(1)),
            "note": note and unescape(note.group(1)), "buttons": {b["data-add"]: b for b in buttons}}


EVERY_EFFORT = ["max", "xhigh", "high", "medium", "low"]


@needs_node
def test_ordered_add_offers_only_usable_absent_harnesses_and_exhausts(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base)
    roles = {r["role"]: r for r in snapshot["routing"]["roles"]}
    roles["plan"]["candidates"] = [c for c in roles["plan"]["candidates"] if c["harness"] != "codex"]
    roles["qa"]["candidates"] = [c for c in roles["qa"]["candidates"] if c["harness"] != "cursor"]
    catalog = snapshot["routing_editor"]["catalog"]
    catalog["codex"] = [{"model": "bad token", "efforts": EVERY_EFFORT}, {"model": "cdx-new", "efforts": EVERY_EFFORT},
                        {"model": "cdx-plan", "efforts": EVERY_EFFORT}]
    catalog["cursor"] = [{"model": "cur-qa", "efforts": EVERY_EFFORT[1:]}]
    model = _ordered_ctl("plan", "codex", **{"data-field": "model"})
    effort = _ordered_ctl("plan", "codex", **{"data-field": "effort"})
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role("plan"), ["grab", "routing"], ["read", live_editor.SAVE],
        ["double", _add_btn("plan", "codex")], ["grab", "routing"], ["read", model], ["read", effort],
        ["click", _ordered_ctl("plan", "codex", **{"data-move": "up"})],
        live_editor._set(model, value="cdx-plan"), live_editor._set(effort, value="max"), ["grab", "routing"],
        _ordered_role("orchestrate"), ["grab", "routing"], _ordered_role("qa"), ["grab", "routing"],
        _ordered_role("build"), ["grab", "routing"], _ordered_role("review"), ["grab", "routing"],
        SAVE_MIX, SETTLE,
    ])
    grabs = [step["grab"] for step in out["steps"] if "grab" in step]
    initial, added, edited, orchestrate, qa, build, review = grabs
    group = _add_group(initial)
    assert group["attrs"] == {"role": "group", "data-ctl": "add", "data-role": "plan",
                              "aria-label": "Add a harness to plan"}
    assert group["label"] == "+ Add a harness" and group["note"] is None
    assert group["buttons"] == {"codex": {"class": "mc-a-rt-btn", "type": "button", "data-role": "plan",
                                          "data-ctl": "add", "data-add": "codex", "aria-label": "Add codex to plan",
                                          "text": "codex"}}
    clean_save, new_model, new_effort = live_editor._reads(out)
    assert clean_save["disabled"]
    rows = _parse_routing_detail(added)["rows"]
    assert [(r["harness"], r["value"], r["note"]) for r in rows] == [
        ("gemini", "100%", "100 of every 100 jobs"), ("claude", "0%", "fallback only"),
        ("codex", "0%", "fallback only")]
    assert (new_model["value"], new_model["text"], new_effort["value"]) == ("cdx-new", "cdx-newcdx-plan", "low")
    assert _add_group(added) == {**group, "buttons": {}, "note": "No more harnesses to add."}
    assert [(r["harness"], r["value"]) for r in _parse_routing_detail(edited)["rows"]] == [
        ("gemini", "100%"), ("codex", "0%"), ("claude", "0%")]
    assert _add_group(orchestrate)["attrs"]["aria-label"] == "Add a harness to orchestrate"
    assert {h: b["aria-label"] for h, b in _add_group(orchestrate)["buttons"].items()} == {
        "claude": "Add claude to orchestrate"}
    assert list(_add_group(qa)["buttons"]) == ["codex", "gemini"]
    assert list(_add_group(review)["buttons"]) == ["gemini"]
    for html in grabs:
        shown = _add_group(html)
        if shown:
            assert not set(shown["buttons"]) & {r["harness"] for r in _parse_routing_detail(html)["rows"]}
    (post,) = live_editor._posts(out)
    assert post["body"]["value"]["codex"]["plan"] == 0
    assert post["body"]["value"]["gemini"]["plan"] == 100
    assert post["body"]["pools"] == {"plan": [
        {"harness": "gemini", "model": "gem-plan", "effort": "medium"},
        {"harness": "codex", "model": "cdx-plan", "effort": "max"},
        {"harness": "claude", "model": "cla-plan", "effort": "low"},
    ]}
    signed_out = _drive_mix(tmp_path / "out", snapshot, [_ordered_role("plan")], session={"signed_in": False})
    assert 'data-ctl="add"' not in signed_out["html"]["routing"]


@needs_node
@pytest.mark.parametrize("poll", ["same", "changed", "upstream"])
def test_ordered_add_survives_dirty_poll_and_rebases(tmp_path, base, poll):
    snapshot = _ordered_catalog_snapshot(base)
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    plan = next(r for r in later["routing"]["roles"] if r["role"] == "plan")
    if poll == "changed":
        plan["candidates"][0]["model"] = "gem-orch"
    elif poll == "upstream":
        plan["candidates"].append(_cand("cursor", "cur-qa", "high", rank=4))
    up = _ordered_ctl("plan", "cursor", **{"data-move": "up"})
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role("plan"), ["click", _add_btn("plan", "cursor")], ["click", up], ["click", up],
        live_editor._set(_ordered_ctl("plan", "cursor", **{"data-field": "effort"}), value="max"),
        ["poll", later], ["grab", "routing"], ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
    ])
    html = next(step["grab"] for step in out["steps"] if "grab" in step)
    shown = [{"harness": r["harness"], "model": r["model_select"]["value"], "effort": r["effort_select"]["value"]}
             for r in _parse_routing_detail(html)["rows"]]
    (save,) = live_editor._reads(out)
    gemini = {"harness": "gemini", "model": "gem-orch" if poll == "changed" else "gem-plan", "effort": "medium"}
    claude = {"harness": "claude", "model": "cla-plan", "effort": "low"}
    codex = {"harness": "codex", "model": "cdx-plan", "effort": "medium"}
    if poll == "upstream":
        assert shown == [gemini, claude, codex, {"harness": "cursor", "model": "cur-qa", "effort": "high"}]
        assert save["disabled"] and not live_editor._posts(out)
        assert _add_group(html)["note"] == "No more harnesses to add."
    else:
        pool = [gemini, {"harness": "cursor", "model": "cur-perf", "effort": "max"}, claude, codex]
        assert shown == pool and not save["disabled"]
        (post,) = live_editor._posts(out)
        assert post["body"]["pools"] == {"plan": pool}
        assert post["body"]["value"]["cursor"]["plan"] == 0
        assert post["body"]["value"]["gemini"]["plan"] == 100


@needs_node
@pytest.mark.parametrize(("role", "harness"), [("plan", "cursor"), ("orchestrate", "claude"), ("qa", "codex")])
def test_ordered_add_buttons_carry_stable_attributes_and_keep_focus_across_polls(tmp_path, base, role, harness):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    out = _drive_mix(tmp_path, snapshot, [
        _ordered_role(role), ["focus", ["data-add", harness]], ["poll", later],
        ["focused", "data-ctl"], ["focused", "data-role"], ["focused", "data-add"], ["grab", "routing"],
    ])
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [
        ["button", "add"], ["button", role], ["button", harness]]
    html = next(step["grab"] for step in out["steps"] if "grab" in step)
    assert _add_group(html)["buttons"][harness]["data-ctl"] == "add"


@needs_node
@pytest.mark.parametrize("path", ["added-only", "with-edit", "after-reset-cancel"])
def test_ordered_add_the_catalog_drops_before_save_is_removed_not_saved(tmp_path, path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    qa = [{"harness": "claude", "model": "claude-opus-5-5", "effort": "max"}]
    saved = {"pools": {"qa": qa}, "name": "Monday mix", "shares": live_editor.OVERRIDE}
    assert live_editor._save(db, yml, "req-1", saved, expect=None).result == "applied"
    first = live_editor.routing_snapshot(db, log, yml)
    after_yml = live_editor._yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="after.yml")
    later = live_editor.routing_snapshot(db, log, after_yml)
    later["generated_at_epoch"] = first["generated_at_epoch"] + 5
    assert later["routing_editor"]["state"] == "ok" and not later["routing_editor"]["catalog"].get("cursor")
    assert _pool_of(later, "plan") == _pool_of(first, "plan")
    effort = _ordered_ctl("plan", "claude", **{"data-field": "effort"})
    edit = [] if path == "added-only" else [live_editor._set(effort, value="low")]
    reset = [["click", live_editor.RESET]] if path == "after-reset-cancel" else []
    cancel = [["click", live_editor.CANCEL_RESET]] if reset else []
    out = _drive_mix(tmp_path / "node", first, [
        _ordered_role("plan"), ["click", _add_btn("plan", "cursor")], *edit, *reset, ["poll", later], *cancel,
        ["grab", "routing"], READ_STATUS, ["read", live_editor.SAVE], ["read", live_editor.DISCARD],
        _ordered_role("review"), SAVE_MIX, SETTLE,
    ])
    html = next(step["grab"] for step in out["steps"] if "grab" in step)
    rows = _parse_routing_detail(html)["rows"]
    pool = [{**c, "effort": "low"} if c["harness"] == "claude" and edit else c for c in _pool_of(later, "plan")]
    assert [(r["harness"], r["model_select"]["value"], r["effort_select"]["value"]) for r in rows] == [
        (c["harness"], c["model"], c["effort"]) for c in pool]
    assert "cursor" not in _add_group(html)["buttons"]
    status, save, discard = live_editor._reads(out)
    assert status["text"] == accounts.ROUTING_CONFIG["text"]["addLost"]
    if path == "added-only":
        assert save["disabled"] and discard["disabled"]
        assert not live_editor._posts(out)
    else:
        assert not save["disabled"] and not discard["disabled"]
        (post,) = live_editor._posts(out)
        assert post["body"]["pools"] == {"qa": qa, "plan": pool}


@needs_node
def test_ordered_add_save_matches_request_and_reads_back(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    qa = [{"harness": "claude", "model": "claude-opus-5-5", "effort": "max"}]
    saved = {"pools": {"qa": qa}, "name": "Monday mix", "shares": live_editor.OVERRIDE}
    assert live_editor._save(db, yml, "req-1", saved, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("plan"), ["click", _add_btn("plan", "cursor")],
        ["click", _ordered_ctl("plan", "cursor", **{"data-move": "up"})],
        live_editor._set(_ordered_ctl("plan", "cursor", **{"data-field": "effort"}), value="low"),
        SAVE_MIX, SETTLE,
    ])
    plan = [
        {"harness": "claude", "model": "claude-opus-5-6", "effort": "high"},
        {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"},
        {"harness": "cursor", "model": "grok-4.7-xhigh", "effort": "low"},
        {"harness": "gemini", "model": "gemini-4-neon", "effort": "high"},
    ]
    expected_shares = {
        "claude": {"difficulty": "hard", "build": 50, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 25, "review": 50, "plan": 0, "orchestrate": 0},
        "gemini": {"difficulty": "easy", "build": 25, "review": 0, "plan": 0, "orchestrate": 0},
        "cursor": {"difficulty": "any", "plan": 0},
    }
    assert live_editor._posts(out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
        "body": {"target": "routing", "op": "save", "expect": 1, "value": expected_shares,
                 "pools": {"qa": qa, "plan": plan}, "name": "Monday mix"},
    }]
    request = settings_apply.parse_request(json.dumps({
        **live_editor._posts(out)[0]["body"], "id": "req-2", "actor": "max",
        "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), "req-2")
    assert isinstance(request, settings_apply.RoutingRequest)
    applied = live_editor._save(db, yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)
    assert applied.result == "applied"
    updated = live_editor.routing_snapshot(db, log, yml)
    assert updated["routing_editor"]["pools"]["plan"] == plan
    assert _pool_of(updated, "plan") == plan
    reloaded = _drive_mix(tmp_path / "reload", updated, [
        _ordered_role("plan"), ["grab", "routing"], ["read", live_editor.SAVE],
    ])
    html = next(step["grab"] for step in reloaded["steps"] if "grab" in step)
    assert [r["harness"] for r in _parse_routing_detail(html)["rows"]] == [c["harness"] for c in plan]
    assert live_editor._reads(reloaded)[0]["disabled"]
    assert _add_group(html)["note"] == "No more harnesses to add."
    ssr = accounts.routing_panel(accounts.routing_model(updated), "plan")
    assert [(r["harness"], r["value"]) for r in _parse_routing_detail(ssr)["rows"]] == [
        ("claude", "100%"), ("codex", "0%"), ("cursor", "0%"), ("gemini", "0%")]
    assert 'data-ctl="add"' not in ssr


REVIEW_ADD_QA = [{"harness": "claude", "model": "claude-opus-5-5", "effort": "max"}]
CURSOR_REVIEW_MORE = {"attr": {"aria-label": "5 more in 100 for cursor review"}}
CURSOR_REVIEW = {"harness": "cursor", "model": "grok-4.7-xhigh", "effort": "high"}


def _review_add_fixture(tmp_path, saved):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path, drop=(("cursor", "review"),))
    if saved:
        mix = {"pools": {"qa": REVIEW_ADD_QA}, "name": "Monday mix", "shares": live_editor.OVERRIDE}
        assert live_editor._save(db, yml, "req-1", mix, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    assert "cursor" not in [c["harness"] for c in _pool_of(snapshot, "review")]
    assert snapshot["routing_editor"]["catalog"]["cursor"]
    return db, log, yml, snapshot


def _grabs(out):
    return [step["grab"] for step in out["steps"] if "grab" in step]


def _review_shares(html):
    return {r["harness"]: r["value"] for r in _parse_routing_detail(html)["rows"]}


@needs_node
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_review_add_projects_a_zero_share_seat(tmp_path, saved):
    _, _, _, snapshot = _review_add_fixture(tmp_path, saved)
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), ["grab", "routing"], ["click", _add_btn("review", "cursor")],
        ["focused", "data-harness"], ["focused", "data-field"], ["grab", "routing"],
        ["click", CURSOR_REVIEW_MORE], ["grab", "routing"], _ordered_role("build"), ["grab", "routing"],
    ])
    initial, added, bumped, build = _grabs(out)
    group = _add_group(initial)
    assert group["attrs"] == {"role": "group", "data-ctl": "add", "data-role": "review",
                              "aria-label": "Add a harness to review"}
    assert list(group["buttons"]) == ["cursor"]
    assert group["buttons"]["cursor"]["aria-label"] == "Add cursor to review"
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [
        ["select", "cursor"], ["select", "model"]]
    rows = _parse_routing_detail(added)["rows"]
    cursor = rows[-1]
    assert (cursor["harness"], cursor["seat"], cursor["value"], cursor["note"]) == (
        "cursor", "fallback", "0%", "fallback only")
    assert (cursor["model_select"]["value"], cursor["effort_select"]["value"]) == ("grok-4.7-xhigh", "high")
    assert not cursor["more"]["disabled"] and cursor["less"]["disabled"]
    assert _add_group(added) == {**group, "buttons": {}, "note": "No more harnesses to add."}
    before = _review_shares(added)
    after = _review_shares(bumped)
    assert after == {**before, "cursor": "5%", "codex": f"{int(before['codex'][:-1]) - 5}%"}
    summary = _parse_routing_detail(bumped)["buttons"]["review"]["summary"]
    assert "cursor 5" in summary.split(" · ")
    if saved:
        assert list(_add_group(build)["buttons"]) == ["cursor"]
    else:
        assert (_add_group(build)["buttons"], _add_group(build)["note"]) == ({}, "No more harnesses to add.")
    signed_out = _drive_mix(tmp_path / "out", snapshot, [
        _ordered_role("review"), ["grab", "routing"], _ordered_role("build"), ["grab", "routing"],
    ], session={"signed_in": False})
    assert all('data-ctl="add"' not in html for html in _grabs(signed_out))


@needs_node
@pytest.mark.parametrize("bump", [False, True], ids=["zero", "five"])
@pytest.mark.parametrize("poll", ["same", "changed"])
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_review_add_survives_a_dirty_poll(tmp_path, saved, poll, bump):
    _, _, _, snapshot = _review_add_fixture(tmp_path, saved)
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    review = next(r for r in later["routing"]["roles"] if r["role"] == "review")
    if poll == "changed":
        review["candidates"][1]["model"] = "claude-sonnet-5-6"
        if not saved:
            seats = {row["harness"]: row["review"] for row in later["routing_editor"]["rows"]}
            seats["codex"]["share"], seats["claude"]["share"] = 40, 60
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), ["click", _add_btn("review", "cursor")],
        *([["click", CURSOR_REVIEW_MORE]] if bump else []), ["grab", "routing"], ["poll", later], ["grab", "routing"], ["read", live_editor.SAVE],
    ])
    before, after = _grabs(out)
    rows_before = _parse_routing_detail(before)["rows"]
    rows_after = _parse_routing_detail(after)["rows"]
    assert [(r["harness"], r["value"]) for r in rows_after] == [(r["harness"], r["value"]) for r in rows_before]
    assert (rows_after[-1]["harness"], rows_after[-1]["value"]) == ("cursor", "5%" if bump else "0%")
    assert (_parse_routing_detail(after)["buttons"]["review"]["summary"]
            == _parse_routing_detail(before)["buttons"]["review"]["summary"])
    claude = next(r for r in rows_after if r["harness"] == "claude")
    assert claude["model_select"]["value"] == ("claude-sonnet-5-6" if poll == "changed" else "claude-opus-5-6")
    (save,) = live_editor._reads(out)
    assert not save["disabled"]


REVIEW_ADD_VALUES = {
    "saved": {
        "claude": {"difficulty": "hard", "build": 50, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 25, "review": 50, "plan": 0, "orchestrate": 0},
        "gemini": {"difficulty": "easy", "build": 25, "review": 0, "plan": 0, "orchestrate": 0},
        "cursor": {"difficulty": "any", "review": 0},
    },
    "defaults": {
        "claude": {"difficulty": "any", "build": 75, "review": 0, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 0, "review": 100, "plan": 0, "orchestrate": 0, "qa": 0},
        "cursor": {"difficulty": "any", "build": 0, "review": 0},
        "gemini": {"difficulty": "hard", "build": 25, "review": 0, "plan": 0, "orchestrate": 0, "qa": 0},
    },
}


@needs_node
@pytest.mark.parametrize("bump", [False, True], ids=["zero", "five"])
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_review_add_save_matches_request_and_reads_back(tmp_path, saved, bump):
    db, log, yml, snapshot = _review_add_fixture(tmp_path, saved)
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), ["click", _add_btn("review", "cursor")],
        *([["click", CURSOR_REVIEW_MORE]] if bump else []), SAVE_MIX, SETTLE,
    ])
    values = copy.deepcopy(REVIEW_ADD_VALUES["saved" if saved else "defaults"])
    if bump:
        values["cursor"]["review"] = 5
        values["codex"]["review"] -= 5
    review = [*_pool_of(snapshot, "review"), CURSOR_REVIEW]
    body = {"target": "routing", "op": "save", "expect": 1 if saved else None, "value": values,
            "pools": {"qa": REVIEW_ADD_QA, "review": review} if saved else {"review": review}}
    if saved:
        body["name"] = "Monday mix"
    (post,) = live_editor._posts(out)
    assert post == {"url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"], "body": body}
    assert _apply(db, yml, post["body"]).result == "applied"
    updated = live_editor.routing_snapshot(db, log, yml)
    editor = updated["routing_editor"]
    assert editor["pools"]["review"] == review and _pool_of(updated, "review") == review
    seats = {row["harness"]: row["review"] for row in editor["rows"]}
    share = 5 if bump else 0
    assert (seats["cursor"]["listed"], seats["cursor"]["on"], seats["cursor"]["share"]) == (True, True, share)
    assert sum(seat["share"] or 0 for seat in seats.values()) == 100
    reloaded = _drive_mix(tmp_path / "reload", updated, [
        _ordered_role("review"), ["grab", "routing"], ["read", live_editor.SAVE],
    ])
    (html,) = _grabs(reloaded)
    assert _parse_routing_detail(html)["rows"][-1]["harness"] == "cursor"
    assert live_editor._reads(reloaded)[0]["disabled"]
    ssr = accounts.routing_panel(accounts.routing_model(updated), "review")
    cursor = next(r for r in _parse_routing_detail(ssr)["rows"] if r["harness"] == "cursor")
    assert (cursor["value"], cursor["note"]) == (("5%", "5 of every 100 jobs") if bump else ("0%", "fallback only"))
    assert 'data-ctl="add"' not in ssr


LONE_REVIEW_SHARES = {"codex": {"difficulty": "any", "build": 100}, "gemini": {"difficulty": "any", "review": 100}}


def _lone_review_fixture(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    held = live_editor._yml(tmp_path, drop=(("claude", "review"), ("cursor", "review")), name="held.yml")
    assert live_editor._save(db, held, "req-1", LONE_REVIEW_SHARES, expect=None).result == "applied"
    orphaned = live_editor._yml(tmp_path, drop=(("claude", "review"), ("codex", "review"), ("gemini", "review")),
                                name="orphaned.yml")
    return db, log, held, orphaned


@needs_node
def test_review_add_never_takes_traffic_without_an_eligible_incumbent(tmp_path):
    db, log, _, orphaned = _lone_review_fixture(tmp_path)
    snapshot = live_editor.routing_snapshot(db, log, orphaned)
    seats = {row["harness"]: row["review"] for row in snapshot["routing_editor"]["rows"]}
    assert (seats["cursor"]["listed"], seats["cursor"]["on"]) == (True, False)
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), ["grab", "routing"], ["click", _add_btn("review", "claude")],
        ["grab", "routing"], ["read", live_editor.SAVE], SAVE_MIX,
    ])
    before, after = _grabs(out)
    group = _add_group(before)
    assert group["note"] == "Turn on a review seat before adding a fallback."
    assert group["buttons"] and all("disabled" in b for b in group["buttons"].values())
    assert "claude" not in _review_shares(after)
    assert _review_shares(after) == _review_shares(before)
    (save,) = live_editor._reads(out)
    assert save["disabled"]
    assert live_editor._posts(out) == []


@needs_node
def test_review_add_stays_at_zero_when_a_poll_removes_every_incumbent(tmp_path):
    db, log, held, orphaned = _lone_review_fixture(tmp_path)
    snapshot = live_editor.routing_snapshot(db, log, held)
    later = live_editor.routing_snapshot(db, log, orphaned, at=live_editor.POLLED_AT + 5)
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), ["click", _add_btn("review", "claude")], ["grab", "routing"],
        ["poll", later], ["grab", "routing"], ["read", live_editor.SAVE], SAVE_MIX,
    ])
    before, after = _grabs(out)
    assert _review_shares(before)["claude"] == "0%"
    claude = next(r for r in _parse_routing_detail(after)["rows"] if r["harness"] == "claude")
    assert (claude["seat"], claude["value"], claude["note"]) == ("fallback", "0%", "fallback only")
    (save,) = live_editor._reads(out)
    assert save["disabled"]
    assert live_editor._posts(out) == []


@needs_node
def test_review_add_preview_keeps_the_rebased_pool_order(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    narrow = live_editor._yml(tmp_path, drop=(("cursor", "review"), ("gemini", "review")), name="narrow.yml")
    wider = live_editor._yml(tmp_path, drop=(("cursor", "review"),), name="wider.yml")
    snapshot = live_editor.routing_snapshot(db, log, narrow)
    later = live_editor.routing_snapshot(db, log, wider, at=live_editor.POLLED_AT + 5)
    assert [c["harness"] for c in _pool_of(later, "review")] == ["codex", "claude", "gemini"]
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("review"), ["click", _add_btn("review", "cursor")], ["poll", later],
        ["grab", "routing"], SAVE_MIX, SETTLE,
    ])
    (dirty,) = _grabs(out)
    shown = [r["harness"] for r in _parse_routing_detail(dirty)["rows"]]
    (post,) = live_editor._posts(out)
    sent = [c["harness"] for c in post["body"]["pools"]["review"]]
    assert shown == sent == ["codex", "claude", "cursor", "gemini"]
    assert _apply(db, wider, post["body"]).result == "applied"
    updated = live_editor.routing_snapshot(db, log, wider)
    reloaded = _drive_mix(tmp_path / "reload", updated, [_ordered_role("review"), ["grab", "routing"]])
    (html,) = _grabs(reloaded)
    assert [r["harness"] for r in _parse_routing_detail(html)["rows"]] == sent


BUILD_ADD_SHARES = {
    "claude": {"difficulty": "hard", "build": 50, "review": 50},
    "codex": {"difficulty": "any", "build": 25, "review": 50},
    "cursor": {"difficulty": "any", "build": 25},
    "gemini": {"difficulty": "easy", "review": 0},
}
GEMINI_BUILD_MORE = {"attr": {"aria-label": "5 more in 100 for gemini build"}}
GEMINI_BUILD_LEAN = {"attr": {"aria-label": "gemini build lean"}}
CURSOR_BUILD_LEAN = {"attr": {"aria-label": "cursor build lean"}}
OTHER_LEAN = {"easy": "hard", "hard": "easy"}


def _build_add_fixture(tmp_path, saved):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path, drop=(("gemini", "build"),))
    if saved:
        mix = {"pools": {"qa": REVIEW_ADD_QA}, "name": "Monday mix", "shares": BUILD_ADD_SHARES}
        assert live_editor._save(db, yml, "req-1", mix, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    assert "gemini" not in [c["harness"] for c in _pool_of(snapshot, "build")]
    gemini = next(row for row in snapshot["routing_editor"]["rows"] if row["harness"] == "gemini")
    assert (gemini["difficulty"], gemini["build"]["listed"]) == ("easy" if saved else "hard", False)
    return db, log, yml, snapshot


def _row_of(html, harness):
    return next(r for r in _parse_routing_detail(html)["rows"] if r["harness"] == harness)


@needs_node
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_build_add_projects_a_zero_share_seat(tmp_path, saved):
    _, _, _, snapshot = _build_add_fixture(tmp_path, saved)
    lean = "easy" if saved else "hard"
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["grab", "routing"], ["click", _add_btn("build", "gemini")],
        ["focused", "data-harness"], ["focused", "data-field"], ["grab", "routing"],
        ["click", GEMINI_BUILD_MORE], ["grab", "routing"],
        live_editor._set(GEMINI_BUILD_LEAN, value=OTHER_LEAN[lean]), ["grab", "routing"],
    ])
    initial, added, bumped, leaned = _grabs(out)
    group = _add_group(initial)
    assert group["attrs"] == {"role": "group", "data-ctl": "add", "data-role": "build",
                              "aria-label": "Add a harness to build"}
    assert list(group["buttons"]) == ["gemini"]
    assert group["buttons"]["gemini"]["aria-label"] == "Add gemini to build"
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [
        ["select", "gemini"], ["select", "model"]]
    gemini = _row_of(added, "gemini")
    assert (gemini["seat"], gemini["value"], gemini["note"]) == ("fallback", "0%", "fallback only")
    assert gemini["lean_select"]["value"] == lean
    assert not gemini["more"]["disabled"] and gemini["less"]["disabled"]
    assert _add_group(added) == {**group, "buttons": {}, "note": "No more harnesses to add."}
    before = _review_shares(added)
    peer = "claude"
    assert before[peer] == ("50%" if saved else "100%")
    assert _review_shares(bumped) == {**before, "gemini": "5%", peer: f"{int(before[peer][:-1]) - 5}%"}
    assert "gemini 5" in _parse_routing_detail(bumped)["buttons"]["build"]["summary"].split(" · ")
    assert _row_of(leaned, "gemini")["lean_select"]["value"] == OTHER_LEAN[lean]
    assert _review_shares(leaned) == _review_shares(bumped)
    signed_out = _drive_mix(tmp_path / "out", snapshot, [_ordered_role("build"), ["grab", "routing"]],
                            session={"signed_in": False})
    assert all('data-ctl="add"' not in html for html in _grabs(signed_out))


@needs_node
def test_build_add_lean_any_without_a_row_and_kept(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")))
    routing_settings.add_model(db, "cursor", "grok-4.7-xhigh")
    snapshot = live_editor.routing_snapshot(db, log, yml)
    assert "cursor" not in [row["harness"] for row in snapshot["routing_editor"]["rows"]]
    assert snapshot["routing_editor"]["catalog"]["cursor"]
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["click", _add_btn("build", "cursor")], ["grab", "routing"],
        live_editor._set(CURSOR_BUILD_LEAN, value="hard"), ["grab", "routing"], SAVE_MIX, SETTLE,
    ])
    added, leaned = _grabs(out)
    assert _row_of(added, "cursor")["lean_select"]["value"] == "any"
    cursor = _row_of(leaned, "cursor")
    assert (cursor["value"], cursor["lean_select"]["value"]) == ("0%", "hard")
    (post,) = live_editor._posts(out)
    assert post["body"]["value"]["cursor"] == {"difficulty": "hard", "build": 0}
    assert post["body"]["pools"]["build"][-1]["harness"] == "cursor"
    assert _apply(db, yml, post["body"]).result == "applied"
    rows = live_editor.routing_snapshot(db, log, yml)["routing_editor"]["rows"]
    row = next(r for r in rows if r["harness"] == "cursor")
    assert (row["difficulty"], row["build"]["listed"], row["build"]["on"], row["build"]["share"]) == (
        "hard", True, True, 0)


@needs_node
@pytest.mark.parametrize("bump", [False, True], ids=["zero", "five"])
@pytest.mark.parametrize("poll", ["same", "changed"])
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_build_add_survives_a_dirty_poll(tmp_path, saved, poll, bump):
    _, _, _, snapshot = _build_add_fixture(tmp_path, saved)
    lean = OTHER_LEAN["easy" if saved else "hard"]
    later = copy.deepcopy(snapshot)
    later["generated_at_epoch"] += 5
    if poll == "changed":
        for role in later["routing"]["roles"]:
            if role["role"].split(":")[0] == "build":
                for cand in role["candidates"]:
                    if cand["harness"] == "claude":
                        cand["model"] = "claude-sonnet-5-6"
        seats = {row["harness"]: row["build"] for row in later["routing_editor"]["rows"]}
        seats["claude"]["model"] = "claude-sonnet-5-6"
        if not saved:
            seats["claude"]["share"], seats["codex"]["share"] = 40, 35
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["click", _add_btn("build", "gemini")],
        *([["click", GEMINI_BUILD_MORE]] if bump else []), live_editor._set(GEMINI_BUILD_LEAN, value=lean),
        ["grab", "routing"], ["poll", later], ["grab", "routing"], ["read", live_editor.SAVE],
    ])
    before, after = _grabs(out)
    rows_before = _parse_routing_detail(before)["rows"]
    rows_after = _parse_routing_detail(after)["rows"]
    assert [(r["harness"], r["value"]) for r in rows_after] == [(r["harness"], r["value"]) for r in rows_before]
    gemini = _row_of(after, "gemini")
    assert (gemini["value"], gemini["lean_select"]["value"]) == ("5%" if bump else "0%", lean)
    assert (_parse_routing_detail(after)["buttons"]["build"]["summary"]
            == _parse_routing_detail(before)["buttons"]["build"]["summary"])
    claude = _row_of(after, "claude")
    assert claude["model_select"]["value"] == ("claude-sonnet-5-6" if poll == "changed" else "claude-opus-5-6")
    (save,) = live_editor._reads(out)
    assert not save["disabled"]


GEMINI_BUILD = {"harness": "gemini", "model": "gemini-4-hydrogen", "effort": "high"}
BUILD_ADD_VALUES = {
    "saved": {
        "claude": {"difficulty": "hard", "build": 50, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 25, "review": 50, "plan": 0, "orchestrate": 0},
        "cursor": {"difficulty": "any", "build": 25},
        "gemini": {"difficulty": "easy", "build": 0, "review": 0, "plan": 0, "orchestrate": 0},
    },
    "defaults": {
        "claude": {"difficulty": "any", "build": 100, "review": 0, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 0, "review": 100, "plan": 0, "orchestrate": 0, "qa": 0},
        "cursor": {"difficulty": "any", "build": 0, "review": 0},
        "gemini": {"difficulty": "hard", "build": 0, "review": 0, "plan": 0, "orchestrate": 0, "qa": 0},
    },
}


@needs_node
@pytest.mark.parametrize("bump", [False, True], ids=["zero", "five"])
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_build_add_save_matches_request_and_reads_back(tmp_path, saved, bump):
    db, log, yml, snapshot = _build_add_fixture(tmp_path, saved)
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["click", _add_btn("build", "gemini")],
        *([["click", GEMINI_BUILD_MORE]] if bump else []), SAVE_MIX, SETTLE,
    ])
    (post,) = live_editor._posts(out)
    values = copy.deepcopy(BUILD_ADD_VALUES["saved" if saved else "defaults"])
    if bump:
        values["gemini"]["build"] = 5
        values["claude"]["build"] -= 5
    build = [*_pool_of(snapshot, "build"), GEMINI_BUILD]
    body = {"target": "routing", "op": "save", "expect": 1 if saved else None, "value": values,
            "pools": {"qa": REVIEW_ADD_QA, "build": build} if saved else {"build": build}}
    if saved:
        body["name"] = "Monday mix"
    assert post == {"url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"], "body": body}
    assert _apply(db, yml, post["body"]).result == "applied"
    updated = live_editor.routing_snapshot(db, log, yml)
    editor = updated["routing_editor"]
    assert editor["pools"]["build"] == build and _pool_of(updated, "build") == build
    seats = {row["harness"]: row["build"] for row in editor["rows"]}
    share = 5 if bump else 0
    assert (seats["gemini"]["listed"], seats["gemini"]["on"], seats["gemini"]["share"]) == (True, True, share)
    assert sum(seat["share"] or 0 for seat in seats.values()) == 100
    gemini_row = next(row for row in editor["rows"] if row["harness"] == "gemini")
    assert gemini_row["difficulty"] == values["gemini"]["difficulty"]
    reloaded = _drive_mix(tmp_path / "reload", updated, [
        _ordered_role("build"), ["grab", "routing"], ["read", live_editor.SAVE],
    ])
    (html,) = _grabs(reloaded)
    assert _row_of(html, "gemini")["value"] == f"{share}%"
    assert live_editor._reads(reloaded)[0]["disabled"]
    ssr = accounts.routing_panel(accounts.routing_model(updated), "build")
    gemini = _row_of(ssr, "gemini")
    assert (gemini["value"], gemini["note"]) == (("5%", "5 of every 100 jobs") if bump else ("0%", "fallback only"))
    assert 'data-ctl="add"' not in ssr


CURSOR_REVIEW_SHARES = {
    "claude": {"difficulty": "hard", "build": 75, "review": 50},
    "codex": {"difficulty": "any", "build": 0, "review": 25},
    "cursor": {"difficulty": "easy", "review": 25},
    "gemini": {"difficulty": "any", "build": 25, "review": 0},
}


@needs_node
@pytest.mark.parametrize("other", [False, True], ids=["alone", "claude-lean"])
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_build_add_lost_to_a_poll_keeps_no_share_edit(tmp_path, saved, other):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path, drop=(("cursor", "build"),))
    later_yml = live_editor._yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="later.yml")
    if saved:
        assert live_editor._save(db, yml, "req-1", {"shares": CURSOR_REVIEW_SHARES}, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    later = live_editor.routing_snapshot(db, log, later_yml)
    later["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    assert snapshot["routing_editor"]["catalog"]["cursor"] and not later["routing_editor"]["catalog"]["cursor"]
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["click", _add_btn("build", "cursor")],
        live_editor._set(CURSOR_BUILD_LEAN, value="hard"),
        *([live_editor._set(CLAUDE_LEAN, value="easy")] if other else []),
        ["poll", later], ["grab", "routing"], READ_STATUS, ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
    ])
    (html,) = _grabs(out)
    assert "cursor" not in [r["harness"] for r in _parse_routing_detail(html)["rows"]]
    status, save = live_editor._reads(out)
    assert status["text"] == "catalog changed before save; added harness removed"
    assert save["disabled"] is not other
    posts = live_editor._posts(out)
    if not other:
        assert posts == []
        return
    (post,) = posts
    assert "pools" not in post["body"] and "cursor" not in post["body"]["value"]
    assert post["body"]["value"]["claude"]["difficulty"] == "easy"


CURSOR_BUILD_MORE = {"attr": {"aria-label": "5 more in 100 for cursor build"}}
CURSOR_BUILD_LESS = {"attr": {"aria-label": "5 fewer in 100 for cursor build"}}
GEMINI_BUILD_LESS = {"attr": {"aria-label": "5 fewer in 100 for gemini build"}}
CLAUDE_BUILD_MORE = {"attr": {"aria-label": "5 more in 100 for claude build"}}
CLAUDE_BUILD_LESS = {"attr": {"aria-label": "5 fewer in 100 for claude build"}}
DONOR_SHARES = {
    "claude": {"difficulty": "hard", "build": 25, "review": 50},
    "codex": {"difficulty": "any", "build": 75, "review": 50},
    "cursor": {"difficulty": "easy", "review": 0},
    "gemini": {"difficulty": "any", "build": 0, "review": 0},
}


@needs_node
@pytest.mark.parametrize("edits", ["transfer", "net-zero", "lean-back", "other-net-zero", "detour", "other-transfer"])
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_build_add_lost_to_a_poll_returns_its_shares(tmp_path, saved, edits):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path, drop=(("cursor", "build"),))
    later_yml = live_editor._yml(tmp_path, drop=(("cursor", "build"), ("cursor", "review")), name="later.yml")
    if saved:
        assert live_editor._save(db, yml, "req-1", {"shares": DONOR_SHARES}, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    unchanged = copy.deepcopy(snapshot)
    unchanged["generated_at_epoch"] += 2
    later = live_editor.routing_snapshot(db, log, later_yml)
    later["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    lean = "easy" if saved else "any"
    steps = {
        "transfer": [["click", CURSOR_BUILD_MORE]],
        "net-zero": [["click", CURSOR_BUILD_MORE], ["click", CURSOR_BUILD_LESS]],
        "lean-back": [live_editor._set(CURSOR_BUILD_LEAN, value="hard"), ["poll", unchanged],
                      live_editor._set(CURSOR_BUILD_LEAN, value=lean)],
        "other-net-zero": [["click", GEMINI_BUILD_MORE], ["click", GEMINI_BUILD_LESS]],
        "detour": [*[["click", CURSOR_BUILD_MORE]] * 8, ["click", CLAUDE_BUILD_MORE], ["click", CLAUDE_BUILD_LESS]],
        "other-transfer": [["click", CURSOR_BUILD_MORE], ["click", GEMINI_BUILD_MORE]],
    }[edits]
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["grab", "routing"], ["click", _add_btn("build", "cursor")],
        *steps, ["poll", later], ["grab", "routing"], ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
    ])
    before, after = _grabs(out)
    shares = {r["harness"]: r["value"] for r in _parse_routing_detail(before)["rows"]}
    (save,) = live_editor._reads(out)
    if edits != "other-transfer":
        assert {r["harness"]: r["value"] for r in _parse_routing_detail(after)["rows"]} == shares
        assert save["disabled"]
        assert live_editor._posts(out) == []
        return
    clean = {"claude": 25, "codex": 75, "gemini": 0} if saved else {"claude": 75, "codex": 0, "gemini": 25}
    donor = max(clean, key=clean.get)
    shares = {h: f"{v + 5 if h == 'gemini' else v - 5 if h == donor else v}%" for h, v in clean.items()}
    assert {r["harness"]: r["value"] for r in _parse_routing_detail(after)["rows"]} == shares
    assert not save["disabled"]
    (post,) = live_editor._posts(out)
    assert "pools" not in post["body"] and "cursor" not in post["body"]["value"]
    assert {h: f"{v['build']}%" for h, v in post["body"]["value"].items() if "build" in v} == shares
    assert _apply(db, later_yml, post["body"]).result == "applied"


GEMINI_ADD_SHARES = {**DONOR_SHARES, "gemini": {"difficulty": "any", "review": 0}}
SPLIT_SHARES = {
    "claude": {"difficulty": "hard", "build": 45, "review": 50},
    "codex": {"difficulty": "any", "build": 50, "review": 50},
    "cursor": {"difficulty": "easy", "review": 0},
    "gemini": {"difficulty": "any", "build": 5, "review": 0},
}


@needs_node
@pytest.mark.parametrize("case", ["saved-chain", "defaults-chain", "saved-split"])
def test_build_add_lost_to_a_poll_refunds_its_own_donor(tmp_path, case):
    db, log = live_editor.seeded(tmp_path / "db")
    chain = case.endswith("chain")
    drop = (("cursor", "build"), ("gemini", "build")) if chain else (("cursor", "build"),)
    yml = live_editor._yml(tmp_path, drop=drop)
    later_yml = live_editor._yml(tmp_path, drop=(*drop, ("cursor", "review")), name="later.yml")
    if case.startswith("saved"):
        shares = GEMINI_ADD_SHARES if chain else SPLIT_SHARES
        assert live_editor._save(db, yml, "req-1", {"shares": shares}, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    later = live_editor.routing_snapshot(db, log, later_yml)
    later["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    gemini_edits = [["click", _add_btn("build", "gemini")], *[["click", GEMINI_BUILD_MORE]] * 11]
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), *(gemini_edits if chain else []), ["grab", "routing"],
        ["click", _add_btn("build", "cursor")], ["click", CURSOR_BUILD_MORE],
        *([] if chain else [["click", GEMINI_BUILD_MORE]]),
        ["poll", later], ["grab", "routing"], SAVE_MIX, SETTLE,
    ])
    before, after = _grabs(out)
    expected = {r["harness"]: r["value"] for r in _parse_routing_detail(before)["rows"]}
    if not chain:
        expected = {"claude": "40%", "codex": "50%", "gemini": "10%"}
    assert {r["harness"]: r["value"] for r in _parse_routing_detail(after)["rows"]} == expected
    (post,) = live_editor._posts(out)
    assert {h: f"{v['build']}%" for h, v in post["body"]["value"].items() if "build" in v} == expected
    assert _apply(db, later_yml, post["body"]).result == "applied"
    seats = {row["harness"]: row["build"] for row in live_editor.routing_snapshot(db, log, later_yml)["routing_editor"]["rows"]}
    assert {h: f"{seats[h]['share'] or 0}%" for h in expected} == expected


@needs_node
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_build_add_keeps_its_share_when_its_donor_leaves(tmp_path, saved):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path, drop=(("cursor", "build"),))
    donor = "codex" if saved else "claude"
    later_yml = live_editor._yml(tmp_path, drop=(("cursor", "build"), (donor, "build")), name="later.yml")
    if saved:
        assert live_editor._save(db, yml, "req-1", {"shares": DONOR_SHARES}, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    later = live_editor.routing_snapshot(db, log, later_yml)
    later["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["click", _add_btn("build", "cursor")], ["click", CURSOR_BUILD_MORE],
        live_editor._set(CURSOR_BUILD_LEAN, value="hard"), ["poll", later], ["grab", "routing"],
        ["read", live_editor.SAVE], SAVE_MIX, SETTLE,
    ])
    (html,) = _grabs(out)
    rows = _parse_routing_detail(html)["rows"]
    shares = {r["harness"]: r["value"] for r in rows if r["harness"] != donor}
    expected = {"claude": "95%", "gemini": "0%", "cursor": "5%"} if saved else {
        "codex": "70%", "gemini": "25%", "cursor": "5%"}
    assert shares == expected
    assert _row_of(html, "cursor")["lean_select"]["value"] == "hard"
    (save,) = live_editor._reads(out)
    assert not save["disabled"]
    (post,) = live_editor._posts(out)
    assert post["body"]["pools"]["build"][-1]["harness"] == "cursor"
    assert post["body"]["value"]["cursor"]["difficulty"] == "hard"
    assert {h: f"{v['build']}%" for h, v in post["body"]["value"].items() if "build" in v} == expected
    assert _apply(db, later_yml, post["body"]).result == "applied"


ADD_REFUSAL_SHARES = {
    "claude": {"difficulty": "hard", "build": 50},
    "codex": {"difficulty": "any", "review": 100},
    "cursor": {"difficulty": "any", "build": 25},
    "gemini": {"difficulty": "easy", "build": 25},
}
REFUSED_AGAIN = {"status": 409, "body": {"error": "changed"}}
RESET_QUEUED = {"status": 202, "body": {"id": "reset-request"}}


def _refused_then_defaults(db, log, yml, snapshot, refusal, *, expect):
    refused = live_editor._with_results(snapshot, live_editor._result_row(
        "mix-request", result="refused", new=None, error=refusal.error))
    assert live_editor._reset(db, yml, "reset-request", expect=expect).result == "applied"
    defaults = live_editor.routing_snapshot(db, log, yml)
    defaults["generated_at_epoch"] = refused["generated_at_epoch"] + 5
    return refused, live_editor._with_results(defaults, live_editor._result_row(
        "reset-request", op="reset", previous=f"v{expect}", new="defaults"))


@needs_node
def test_build_add_cross_family_refusal_keeps_addition_then_discard_and_reset(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path, drop=(("codex", "build"),))
    assert live_editor._save(db, yml, "req-1", ADD_REFUSAL_SHARES, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    build = _pool_of(snapshot, "build")
    assert "codex" not in [c["harness"] for c in build]
    value = {
        "claude": {"difficulty": "hard", "build": 45, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 5, "review": 100, "plan": 0, "orchestrate": 0, "qa": 0},
        "cursor": {"difficulty": "any", "build": 25},
        "gemini": {"difficulty": "easy", "build": 25, "plan": 0, "orchestrate": 0, "qa": 0},
    }
    added = {"harness": "codex", "model": "gpt-6-luna", "effort": build[-1]["effort"]}
    expected = {"target": "routing", "op": "save", "expect": 1, "value": value,
                "pools": {"build": [*build, added]}}
    refusal = _feed(db, yml, expected, "mix-request")
    assert (refusal.result, refusal.error) == ("refused", "no-cross-family-reviewer")
    refused, defaults = _refused_then_defaults(db, log, yml, snapshot, refusal, expect=1)
    add = _add_btn("build", "codex")
    model = _ordered_ctl("build", "codex", **{"data-field": "model"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("build"), ["click", add], ["click", MORE_CODEX], SAVE_MIX, SETTLE,
        ["poll", refused], READ_STATUS, ["grab", "routing"], ["read", model], ["read", live_editor.SAVE],
        SAVE_MIX, SETTLE, ["click", live_editor.DISCARD], ["grab", "routing"], ["read", live_editor.SAVE],
        ["click", add], ["click", live_editor.RESET], ["read", model],
        ["click", live_editor.CONFIRM_RESET], SETTLE, ["read", model],
        ["poll", defaults], READ_STATUS, ["grab", "routing"], ["read", add], ["read", live_editor.SAVE],
    ], replies=[QUEUED_REPLY, REFUSED_AGAIN, RESET_QUEUED])
    status, kept, kept_save, clean_save, resetting, confirmed, reset_status, reset_add, reset_save = (
        live_editor._reads(out))
    kept_html, discarded_html, reset_html = _grabs(out)
    assert status["text"] == "refused: a builder would have no reviewer from another model family"
    assert _row_of(kept_html, "codex")["value"] == "5%" and _row_of(kept_html, "claude")["value"] == "45%"
    assert kept["value"] == "gpt-6-luna" and not kept["disabled"] and not kept_save["disabled"]
    first, again, reset = [p["body"] for p in live_editor._posts(out)]
    assert first == again == expected, "refusal keeps the addition and the expect"
    assert "codex" not in [r["harness"] for r in _parse_routing_detail(discarded_html)["rows"]]
    assert list(_add_group(discarded_html)["buttons"]) == ["codex"]
    assert _row_of(discarded_html, "claude")["value"] == "50%" and clean_save["disabled"]
    assert resetting["disabled"] and confirmed["disabled"], "addition stays locked while reset is pending"
    assert reset == {"target": "routing", "op": "reset", "expect": 1}
    assert reset_status["text"] == "applied: tracked defaults"
    assert "codex" not in [r["harness"] for r in _parse_routing_detail(reset_html)["rows"]]
    assert list(_add_group(reset_html)["buttons"]) == ["codex"]
    assert not reset_add["disabled"] and reset_save["disabled"]


@needs_node
def test_plan_add_changed_refusal_keeps_addition_then_discard_and_reset(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    mix = {"pools": {"qa": REVIEW_ADD_QA}, "name": "Monday mix", "shares": live_editor.OVERRIDE}
    assert live_editor._save(db, yml, "req-1", mix, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    plan = _pool_of(snapshot, "plan")
    assert [c["harness"] for c in plan] == ["claude", "codex", "gemini"]
    added = {"harness": "cursor", "model": "grok-4.7-xhigh", "effort": plan[-1]["effort"]}
    expected_shares = {
        "claude": {"difficulty": "hard", "build": 50, "review": 50, "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 25, "review": 50, "plan": 0, "orchestrate": 0},
        "gemini": {"difficulty": "easy", "build": 25, "review": 0, "plan": 0, "orchestrate": 0},
        "cursor": {"difficulty": "any", "plan": 0},
    }
    expected = {"target": "routing", "op": "save", "expect": 1, "value": expected_shares,
                "pools": {"qa": REVIEW_ADD_QA, "plan": [*plan, added]}, "name": "Monday mix"}
    assert live_editor._save(db, yml, "req-2", {**mix, "name": "Tuesday mix"}, expect=1).result == "applied"
    refusal = _feed(db, yml, expected, "mix-request")
    assert (refusal.result, refusal.error) == ("refused", "changed")
    later = live_editor.routing_snapshot(db, log, yml)
    assert later["routing_editor"]["version"] == 2 and _pool_of(later, "plan") == plan
    refused, defaults = _refused_then_defaults(db, log, yml, later, refusal, expect=2)
    add = _add_btn("plan", "cursor")
    model = _ordered_ctl("plan", "cursor", **{"data-field": "model"})
    effort = _ordered_ctl("plan", "cursor", **{"data-field": "effort"})
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("plan"), ["click", add], SAVE_MIX, SETTLE,
        ["poll", refused], READ_STATUS, ["grab", "routing"], ["read", model], ["read", live_editor.SAVE],
        SAVE_MIX, SETTLE, ["click", live_editor.DISCARD], ["grab", "routing"], ["read", live_editor.SAVE],
        ["click", add], ["click", live_editor.RESET], ["read", model], ["read", effort],
        ["click", live_editor.CONFIRM_RESET], SETTLE, ["read", model], ["read", effort],
        ["poll", defaults], READ_STATUS, ["grab", "routing"], ["read", add], ["read", live_editor.SAVE],
    ], replies=[QUEUED_REPLY, REFUSED_AGAIN, RESET_QUEUED])
    (status, kept, kept_save, clean_save, resetting, resetting_effort, confirmed, confirmed_effort,
     reset_status, reset_add, reset_save) = live_editor._reads(out)
    kept_html, discarded_html, reset_html = _grabs(out)
    assert status["text"] == "refused: another change was saved first"
    assert _row_of(kept_html, "cursor")["value"] == "0%"
    assert kept["value"] == "grok-4.7-xhigh" and not kept["disabled"] and not kept_save["disabled"]
    first, again, reset = [p["body"] for p in live_editor._posts(out)]
    assert first == again == expected, "refusal keeps the addition, the expect and the name"
    assert [r["harness"] for r in _parse_routing_detail(discarded_html)["rows"]] == ["claude", "codex", "gemini"]
    assert list(_add_group(discarded_html)["buttons"]) == ["cursor"] and clean_save["disabled"]
    locked = (resetting, resetting_effort, confirmed, confirmed_effort)
    assert all(read["disabled"] for read in locked), "addition stays locked while reset is pending"
    assert reset == {"target": "routing", "op": "reset", "expect": 2}
    assert reset_status["text"] == "applied: tracked defaults"
    assert [r["harness"] for r in _parse_routing_detail(reset_html)["rows"]] == [
        c["harness"] for c in _pool_of(defaults, "plan")] == ["claude", "codex", "gemini"]
    assert list(_add_group(reset_html)["buttons"]) == ["cursor"]
    assert not reset_add["disabled"] and reset_save["disabled"]


@needs_node
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "defaults"])
def test_mix_save_matches_the_live_editor_request(tmp_path, saved):
    snapshot = (live_editor._saved if saved else live_editor._defaults)(tmp_path / "db")
    accounts_out = _drive_mix(tmp_path / "accounts", snapshot, [
        ["read", live_editor.SAVE], ["click", MORE_CODEX], live_editor._set(CLAUDE_LEAN, value="easy"),
        ["click", {"attr": {"data-role": "review"}}],
        ["click", {"attr": {"aria-label": "5 more in 100 for claude review"}}], SAVE_MIX,
        READ_STATUS, SAVE_MIX, SETTLE, READ_STATUS, ["read", live_editor.DISCARD],
    ])
    accounts_expected = {
        "claude": {"difficulty": "easy", "build": 45 if saved else 70, "review": 55 if saved else 5,
                   "plan": 100, "orchestrate": 100, "qa": 100},
        "codex": {"difficulty": "any", "build": 30 if saved else 5, "review": 45 if saved else 95,
                  "plan": 0, "orchestrate": 0, "qa": 0},
        **({} if saved else {"cursor": {"difficulty": "any", "build": 0, "review": 0}}),
        "gemini": {"difficulty": "easy" if saved else "hard", "build": 25, "review": 0,
                   "plan": 0, "orchestrate": 0, "qa": 0},
    }
    assert live_editor._posts(accounts_out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
        "body": {"target": "routing", "op": "save", "expect": 1 if saved else None, "value": accounts_expected},
    }]
    clean, sending, queued, discard = live_editor._reads(accounts_out)
    assert clean["disabled"] and discard["disabled"]
    assert sending["text"] == "sending…" and queued["text"] == "queued (applies within ~2 min)"


@needs_node
def test_mix_signed_out_views_saved_shares_and_lean_without_actions(tmp_path):
    snapshot = live_editor._saved(tmp_path / "db")
    out = _drive_mix(tmp_path / "accounts", snapshot, [
        ["grab", "routing"], ["click", {"attr": {"data-role": "review"}}],
    ], session={"signed_in": False})
    build = _parse_routing_detail(next(step["grab"] for step in out["steps"] if "grab" in step))
    claude = next(row for row in build["rows"] if row["harness"] == "claude")
    assert (claude["value"], claude["lean_span"], claude["lean_select"]) == ("50%", "hard tickets", None)
    assert _parse_role_buttons(out["html"]["routing"])["review"]["summary"] == "codex 50 · claude 50"
    assert "data-op=" not in out["html"]["routing"] and not live_editor._posts(out)


@needs_node
def test_mix_stale_version_preserves_draft_and_discard_loads_latest(tmp_path, base):
    first = _three_way_snapshot(base, (60, 40, 0))
    second = _three_way_snapshot(base, (20, 50, 30), version=8, build_difficulties=("any", "easy", "any"))
    second["generated_at_epoch"] += 5
    out = _drive_mix(tmp_path, first, [
        ["click", MORE_CODEX], live_editor._set(CLAUDE_LEAN, value="easy"), ["poll", second],
        SAVE_MIX, SETTLE, READ_STATUS, ["grab", "routing"],
        ["click", live_editor.DISCARD], ["grab", "routing"], ["read", live_editor.SAVE],
        ["click", MORE_CODEX], SAVE_MIX, SETTLE,
    ], replies=[{"status": 409, "body": {"error": "changed"}}, QUEUED_REPLY])
    posts = live_editor._posts(out)
    assert [post["body"]["expect"] for post in posts] == [7, 8]
    assert [post["body"]["value"]["claude"] for post in posts] == [
        {"build": 55, "review": 60, "difficulty": "easy"}, {"build": 20, "review": 60, "difficulty": "any"},
    ]
    status, save = live_editor._reads(out)
    assert status["text"] == "error: another change was saved first" and save["disabled"]
    kept, discarded = (step["grab"] for step in out["steps"] if "grab" in step)
    _assert_balanced_draft(kept, "build", [("claude", 55), ("gemini", 40), ("codex", 5)])
    _assert_balanced_draft(discarded, "build", [("claude", 20), ("gemini", 50), ("codex", 30)])


@needs_node
@pytest.mark.parametrize(("code", "words"), [
    ("build-total", "the build shares do not total 100"),
    ("review-total", "the review shares do not total 100"),
    ("no-cross-family-reviewer", "a builder would have no reviewer from another model family"),
    ("empty-pool", "a routing pool would have no harness on"),
])
def test_mix_matching_refusal_shows_reason_and_keeps_draft(tmp_path, base, code, words):
    first = _three_way_snapshot(base, (60, 40, 0))
    unrelated = live_editor._result_row("another-request", result="refused", new=None, error=code)
    middle = live_editor._with_results(first, unrelated, live_editor._result_row("mix-request", result="pending"))
    matched = live_editor._with_results(middle, {**unrelated, "id": "mix-request"})
    out = _drive_mix(tmp_path, first, [
        ["click", MORE_CODEX], live_editor._set(CLAUDE_LEAN, value="easy"), SAVE_MIX, SETTLE,
        ["poll", middle], READ_STATUS, ["read", MORE_CODEX], ["click", MORE_CODEX],
        ["poll", matched], READ_STATUS, ["read", CLAUDE_LEAN], ["read", live_editor.SAVE],
        ["read", live_editor.DISCARD], ["grab", "routing"],
    ])
    assert len(live_editor._posts(out)) == 1
    queued, step, refused, lean, save, discard = live_editor._reads(out)
    assert queued["text"] == "queued (applies within ~2 min)" and step["disabled"]
    assert refused["text"] == "refused: " + words and lean["value"] == "easy"
    assert not save["disabled"] and not discard["disabled"]
    _assert_balanced_draft(out["html"]["routing"], "build", [("claude", 55), ("gemini", 40), ("codex", 5)])


@needs_node
@pytest.mark.parametrize("reset", [False, True], ids=["save", "reset"])
def test_mix_queued_until_matching_applied_snapshot(tmp_path, base, reset):
    first = _three_way_snapshot(base, (60, 40, 0))
    target = "defaults" if reset else "v8"
    result = live_editor._result_row("mix-request", op="reset" if reset else "save", previous="v7", new=target)
    lagging = live_editor._with_results(first, result)
    updated = _three_way_snapshot(base, (None, 25, None) if reset else (55, 40, 5),
                                  version=None if reset else 8)
    updated["generated_at_epoch"] = lagging["generated_at_epoch"] + 5
    actions = [["click", MORE_CODEX]]
    if reset:
        actions += [
            ["click", live_editor.RESET], ["click", live_editor.CANCEL_RESET], ["read", live_editor.SAVE],
            ["click", live_editor.RESET], ["click", live_editor.CONFIRM_RESET],
        ]
    else:
        actions += [SAVE_MIX]
    out = _drive_mix(tmp_path, first, actions + [
        SETTLE, ["poll", lagging], READ_STATUS, ["read", CLAUDE_LEAN],
        ["poll", updated], READ_STATUS, ["read", live_editor.SAVE], ["read", live_editor.RESET],
    ])
    (post,) = live_editor._posts(out)
    if reset:
        assert post["body"] == {"target": "routing", "op": "reset", "expect": 7}
        assert not live_editor._reads(out)[0]["disabled"]
    else:
        assert post["body"]["op"] == "save"
    queued, lean, settled, save, reset_button = live_editor._reads(out)[-5:]
    assert queued["text"] == "queued (applies within ~2 min)" and lean["disabled"]
    assert settled["text"] == ("applied: tracked defaults" if reset else "applied: saved version 8")
    assert save["disabled"] and bool(reset_button["disabled"]) is reset
    if reset:
        assert "tracked defaults" in _text(out["html"]["routing"])
        assert "by list order" in _parse_role_buttons(out["html"]["routing"])["build"]["summary"]


@needs_node
def test_mix_reset_pins_confirmation_and_checks_the_latest_result_on_receipt(tmp_path, base):
    first = _three_way_snapshot(base, (60, 40, 0))
    second = _three_way_snapshot(base, (20, 50, 30), version=8)
    conflict = live_editor._result_row("mix-request", op="reset", result="refused", new=None, error="changed")
    second = live_editor._with_results(second, conflict)
    out = _drive_mix(tmp_path, first, [
        ["click", live_editor.RESET], ["poll", second], READ_STATUS,
        ["click", live_editor.CONFIRM_RESET], SETTLE, READ_STATUS,
    ])
    (post,) = live_editor._posts(out)
    assert post["body"] == {"target": "routing", "op": "reset", "expect": 7}
    before, after = live_editor._reads(out)
    assert before["text"] == "" and after["text"] == "refused: another change was saved first"
    _assert_balanced_draft(out["html"]["routing"], "build", [("claude", 20), ("gemini", 50), ("codex", 30)])


@needs_node
def test_mix_cannot_submit_without_a_snapshot_version(tmp_path, base):
    snapshot = _three_way_snapshot(base, (60, 40, 0))
    del snapshot["routing_editor"]["version"]
    out = _drive_mix(tmp_path, snapshot, [
        ["click", MORE_CODEX], SAVE_MIX, SETTLE, ["read", live_editor.SAVE], ["read", live_editor.RESET],
    ])
    assert all(control["disabled"] for control in live_editor._reads(out))
    assert not live_editor._posts(out)


@needs_node
@pytest.mark.parametrize(("reply", "message"), [
    ({"status": 202, "body": {}}, "missing request id"),
    ({"status": 200, "body": {"id": "not-queued"}}, "http-200"),
])
def test_mix_untrackable_response_keeps_save_available(tmp_path, base, reply, message):
    snapshot = _three_way_snapshot(base, (60, 40, 0))
    out = _drive_mix(tmp_path, snapshot, [
        ["click", MORE_CODEX], SAVE_MIX, SETTLE, READ_STATUS, ["read", live_editor.SAVE],
    ], replies=[reply])
    status, save = live_editor._reads(out)
    assert status["text"] == "error: " + message and not save["disabled"]


@needs_node
def test_mix_actions_render_inside_detail_between_apply_and_report(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    between = re.compile(
        r'<p class="mc-a-rt-foot">One model for each harness on a role\.[^<]*</p>'
        r'(<div class="re-form mc-a-rt-actions">.*?</div>)'
        r'<p class="mc-a-rt-foot mc-a-rt-report">',
        flags=re.S,
    )

    signed_in = _drive_mix(tmp_path / "in", snapshot, [
        ["grab", "routing"],
        ["click", MORE_CODEX],
        SAVE_MIX,
        SETTLE,
        ["click", {"attr": {"data-role": "plan"}}],
        ["grab", "routing"],
    ])
    build_html, plan_html = (step["grab"] for step in signed_in["steps"] if "grab" in step)

    build_actions = between.search(build_html)
    assert build_actions is not None, build_html
    assert build_html.count("re-form") == 1
    assert 'data-op="save"' in build_actions.group(1)
    assert 'data-op="discard"' in build_actions.group(1)
    assert 'data-op="reset"' in build_actions.group(1)

    plan_actions = between.search(plan_html)
    assert plan_actions is not None, plan_html
    assert plan_html.count("re-form") == 1
    assert "queued (applies within ~2 min)" in _text(plan_actions.group(1))
    assert 'data-op="save" disabled=""' in plan_actions.group(1)

    signed_out = _drive_mix(
        tmp_path / "out", snapshot, [["grab", "routing"]], session={"signed_in": False},
    )
    out_html = next(step["grab"] for step in signed_out["steps"] if "grab" in step)
    assert "mc-a-rt-actions" not in out_html and "re-form" not in out_html
    assert out_html == _inner(accounts.main(snapshot), "routing")


SLUG_ROW = {"cls": "mc-a-rt-slug"}
SLUG_HARNESS = {"attr": {"aria-label": "Harness for the model slug"}}
SLUG_INPUT = {"attr": {"data-field": "add-model"}}
ADD_MODEL = {"attr": {"data-op": "add-model"}}
SLUG_STATUS = {"within": SLUG_ROW, "cls": "re-out"}
READ_SLUG = ["read", SLUG_STATUS]
SLUG_REPLY = {"status": 202, "body": {"id": "slug-request"}}


def _add_slug(harness, model):
    return [live_editor._set(SLUG_HARNESS, value=harness),
            ["type", {"pick": SLUG_INPUT, "value": model}], ["click", ADD_MODEL], SETTLE]


def _slug_result(snapshot, **fields):
    return live_editor._with_results(snapshot, live_editor._result_row(
        "slug-request", **{"op": "add-model", "previous": "v7", "new": "v7", **fields}))


def _harness_row(html, harness):
    return next(row for row in _parse_routing_detail(html)["rows"] if row["harness"] == harness)


@needs_node
def test_add_model_posts_slug_shows_queued_then_applied_and_lists_it(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    listed = copy.deepcopy(snapshot)
    listed["routing_editor"]["catalog"]["gemini"].append({"model": "gem-new", "efforts": EVERY_EFFORT})
    applied = _slug_result(listed)
    out = _drive_mix(tmp_path, snapshot, [
        ["read", ADD_MODEL], ["click", MORE_CODEX], *_add_slug("gemini", "gem-new"), READ_SLUG,
        ["read", live_editor.SAVE], ["read", live_editor.DISCARD], ["read", live_editor.RESET],
        ["poll", applied], READ_SLUG, ["read", SLUG_INPUT], ["grab", "routing"],
        _ordered_role("plan"), ["grab", "routing"],
    ], replies=[SLUG_REPLY])
    assert live_editor._posts(out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
        "body": {"target": "routing", "op": "add-model", "harness": "gemini", "model": "gem-new"},
    }]
    empty, queued, save, discard, reset, status, typed = live_editor._reads(out)
    assert empty["disabled"]
    assert queued["text"] == "queued (applies within ~2 min)"
    assert not save["disabled"] and not discard["disabled"] and not reset["disabled"]
    assert status["text"] == "applied: gem-new added for gemini"
    assert typed["value"] == "gem-new"
    for html in (step["grab"] for step in out["steps"] if "grab" in step):
        row = _harness_row(html, "gemini")
        assert "gem-new" in [o["value"] for o in row["model_select"]["options"]]
        assert [o["value"] for o in row["effort_select"]["options"]] == EVERY_EFFORT


@needs_node
def test_add_model_failed_result_shows_reason(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    failed = _slug_result(snapshot, result="failed", new=None, error="routing-db")
    out = _drive_mix(tmp_path, snapshot, [*_add_slug("claude", "cla-new"), ["poll", failed], READ_SLUG],
                     replies=[SLUG_REPLY])
    (status,) = live_editor._reads(out)
    assert status["text"] == "failed: the routing database could not be updated"


@needs_node
def test_add_model_control_only_when_editable(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    missing = copy.deepcopy(snapshot)
    missing["routing_editor"].update(state="missing", rows=[])
    cases = [(snapshot, SIGNED_IN, True), (snapshot, {"signed_in": False}, False), (missing, SIGNED_IN, False)]
    for index, (snap, session, shown) in enumerate(cases):
        out = _drive_mix(tmp_path / str(index), snap, [["exists", SLUG_ROW], ["exists", ADD_MODEL]], session=session)
        assert live_editor._exists(out) == [shown, shown]


@needs_node
def test_add_model_ignores_other_results(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    other_field = _slug_result(snapshot, op="save", new="v8")
    pending = _slug_result(other_field, result="pending")
    out = _drive_mix(tmp_path, snapshot, [
        *_add_slug("gemini", "gem-new"), ["poll", other_field], READ_SLUG, ["poll", pending], READ_SLUG,
    ], replies=[SLUG_REPLY])
    assert [read["text"] for read in live_editor._reads(out)] == ["queued (applies within ~2 min)"] * 2


@needs_node
@pytest.mark.parametrize("path", ["http", "apply"])
@pytest.mark.parametrize(("code", "sentence"), [
    ("bad-model", "a model name is invalid"),
    ("model-family-mismatch", "a model family cannot be resolved for its harness or conflicts with it"),
])
def test_add_model_reason_sentences(tmp_path, base, path, code, sentence):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    if path == "http":
        actions, replies, prefix = [], [{"status": 400, "body": {"error": code}}], "error: "
    else:
        refused = _slug_result(snapshot, result="refused", new=None, error=code)
        actions, replies, prefix = [["poll", refused]], [SLUG_REPLY], "refused: "
    out = _drive_mix(tmp_path, snapshot, [*_add_slug("codex", "gpt bad"), *actions, READ_SLUG], replies=replies)
    (status,) = live_editor._reads(out)
    assert status["text"] == prefix + sentence
    assert code not in status["text"]


CARET_ACTIONS = (
    "    } else if (kind === 'select') {\n"
    "      slugNode = pick(arg.pick);\n"
    "      slugNode.focus();\n"
    "      slugNode.setSelectionRange(arg.start, arg.end);\n"
    "    } else if (kind === 'caret') {\n"
    "      steps.push({caret: {active: document.activeElement === slugNode, connected: slugNode.isConnected,\n"
    "        value: slugNode.value, selection: [slugNode.selectionStart, slugNode.selectionEnd]}});\n"
)


@needs_node
def test_add_model_keeps_focus_value_and_caret_across_polls(tmp_path, base):
    snapshot = _ordered_catalog_snapshot(base, version=7)
    newer = copy.deepcopy(snapshot)
    newer["generated_at_epoch"] += 5
    harness = legacy._editor_harness(SIGNED_IN, [])
    for needle in (legacy.DETACH_BLURS[0], legacy.FOCUS_MOVES_CARET[0]):
        assert needle in harness
    harness = ("let slugNode = null;\n" + harness.replace(*legacy.DETACH_BLURS).replace(*legacy.FOCUS_MOVES_CARET)
               .replace(legacy.ACT_KEY, TYPE_ACTION + CARET_ACTIONS + legacy.ACT_KEY))
    out = run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"], snapshot, "accounts", ["routing"], [
        ["type", {"pick": SLUG_INPUT, "value": "gem-new"}],
        ["select", {"pick": SLUG_INPUT, "start": 2, "end": 5}], ["caret", None],
        ["poll", newer], ["caret", None],
    ])
    kept = {"active": True, "connected": True, "value": "gem-new", "selection": [2, 5]}
    assert [step["caret"] for step in out["steps"] if "caret" in step] == [kept, kept]


QA_STUB = Path(__file__).parent / "fixtures" / "routing_add_model" / "stub.js"
QA_MIX_STUB = Path(__file__).parent / "fixtures" / "routing_mix_name" / "stub.js"
LANE_POLL = ["poll", None]


BUMP_ACTION = (
    "    } else if (kind === 'bump') {\n"
    "      window.qaFixtureBump();\n"
    "    } else if (kind === 'posts') {\n"
    "      steps.push({posts: JSON.parse(JSON.stringify(window.qaFixturePosts))});\n"
)
RELEASE_ACTION = (
    "    } else if (kind === 'release') {\n"
    "      window.qaFixtureRelease();\n"
)


def _drive_qa_fixture(tmp_path, base, actions, *, stubbed=True, browser_focus=False, stub=QA_STUB):
    snapshot = _ordered_catalog_snapshot(base)
    assert snapshot["routing_editor"]["version"] is None
    harness = legacy._editor_harness(None, [])
    assert harness.count("\neval(script);\n") == 1
    if stubbed:
        harness = harness.replace(
            "\neval(script);\n", f"\neval({json.dumps(stub.read_text(encoding='utf-8'))});\neval(script);\n")
    actions_js = TYPE_ACTION + APPEND_ACTION + BUMP_ACTION
    if browser_focus:
        harness = "let slugNode = null;\n" + harness.replace(*legacy.DETACH_BLURS).replace(*legacy.FOCUS_MOVES_CARET)
        actions_js += CARET_ACTIONS + RELEASE_ACTION
    lane = [["poll", snapshot] if action == LANE_POLL else action for action in actions]
    return run_harness(
        tmp_path, harness.replace(legacy.ACT_KEY, actions_js + legacy.ACT_KEY),
        render_static_assets(snapshot)["app.js"], snapshot, "accounts", ["routing"], lane,
    )


@needs_node
def test_qa_fixture_shows_the_slug_row_only_with_its_session_stub(tmp_path, base):
    shown = [
        live_editor._exists(_drive_qa_fixture(tmp_path / str(stubbed), base, [["exists", SLUG_ROW]], stubbed=stubbed))
        for stubbed in (True, False)
    ]
    assert shown == [[True], [False]]


@needs_node
def test_qa_fixture_queues_then_applies_a_slug_into_the_catalog(tmp_path, base):
    out = _drive_qa_fixture(tmp_path, base, [
        ["click", MORE_CODEX], *_add_slug("gemini", "qa-new-slug"), READ_SLUG,
        ["read", live_editor.SAVE], ["read", live_editor.DISCARD], ["read", live_editor.RESET],
        LANE_POLL, READ_SLUG, LANE_POLL, READ_SLUG, ["read", SLUG_INPUT], ["grab", "routing"],
        _ordered_role("plan"), ["grab", "routing"],
    ])
    queued, save, discard, reset, still, applied, typed = live_editor._reads(out)
    assert queued["text"] == still["text"] == "queued (applies within ~2 min)"
    assert not save["disabled"] and not discard["disabled"] and not reset["disabled"]
    assert applied["text"] == "applied: qa-new-slug added for gemini"
    assert typed["value"] == "qa-new-slug"
    for html in (step["grab"] for step in out["steps"] if "grab" in step):
        row = _harness_row(html, "gemini")
        assert "qa-new-slug" in [o["value"] for o in row["model_select"]["options"]]
        assert [o["value"] for o in row["effort_select"]["options"]] == EVERY_EFFORT


@needs_node
def test_qa_fixture_holds_a_slug_until_released_so_a_lane_can_select_first(tmp_path, base):
    out = _drive_qa_fixture(tmp_path, base, [
        *_add_slug("gemini", "qa-held-slug"), LANE_POLL, LANE_POLL, LANE_POLL, LANE_POLL, READ_SLUG,
        ["select", {"pick": SLUG_INPUT, "start": 2, "end": 5}], ["exists", SLUG_ROW], ["caret", None],
        ["release", None], LANE_POLL, READ_SLUG, ["caret", None],
    ], browser_focus=True)
    held, applied = live_editor._reads(out)
    assert held["text"] == "queued (applies within ~2 min)"
    assert applied["text"] == "applied: qa-held-slug added for gemini"
    kept = {"active": True, "connected": True, "value": "qa-held-slug", "selection": [2, 5]}
    assert [step["caret"] for step in out["steps"] if "caret" in step] == [kept, kept]


@needs_node
@pytest.mark.parametrize(("slug", "code", "status"), [
    ("qa-bad-model-http", "bad-model", "error: a model name is invalid"),
    ("qa-mismatch-http", "model-family-mismatch",
     "error: a model family cannot be resolved for its harness or conflicts with it"),
    ("qa-bad-model-apply", "bad-model", "refused: a model name is invalid"),
    ("qa-mismatch-apply", "model-family-mismatch",
     "refused: a model family cannot be resolved for its harness or conflicts with it"),
    ("qa-failed", "routing-db", "failed: the routing database could not be updated"),
])
def test_qa_fixture_slugs_reach_each_refusal(tmp_path, base, slug, code, status):
    out = _drive_qa_fixture(tmp_path, base, [*_add_slug("codex", slug), LANE_POLL, LANE_POLL, READ_SLUG])
    (read,) = live_editor._reads(out)
    assert read["text"] == status
    assert code not in read["text"]


def _pack_snapshot(base: dict) -> dict:
    return _with(base, **json.loads(PACK.read_text(encoding="utf-8")))


def _usage_entry(
    account_id: str,
    harness: str,
    *,
    state: str = "ok",
    headroom: float | None = 0.78,
    five_hour: dict | None = None,
    seven_day: dict | None = None,
    age_seconds: int | None = 60,
    running: int = 0,
    recent_placements: int = 0,
    limit_label: str | None = None,
    not_tracked: str | None = None,
    plan: str | None = None,
) -> dict:
    return {
        "account": account_id,
        "plan": plan,
        "label": None,
        "source": "headers",
        "not_tracked": not_tracked,
        "bot": f"{harness}-bot",
        "bots": [f"{harness}-bot"],
        "harness": harness,
        "devices": ["pc"],
        "five_hour": five_hour or {"used": 0.22, "resets_at": None, "observed_at": 1796134740.0, "state": "ok"},
        "seven_day": seven_day or {"used": 0.14, "resets_at": None, "observed_at": 1796134740.0, "state": "ok"},
        "headroom": headroom,
        "observed_at": None if age_seconds is None else 1796134740.0,
        "age_seconds": age_seconds,
        "running": running,
        "max_jobs": 2,
        "signed_in": ["pc"],
        "running_on": [],
        "doctor": [{"device": "pc", "status": "ok"}],
        "state": state,
        "limited_until": None,
        "limit_label": limit_label,
        "recent_placements": recent_placements,
        "effective_score": headroom,
        "placement_share": None,
        "skew": "none",
    }


def _device(name: str, harnesses: list[str], *, probe: dict | None = None) -> dict:
    return {
        "name": name,
        "slot_max": 2,
        "held": 0,
        "enabled": True,
        "drain": False,
        "local": probe is None,
        "placeholder": False,
        "harnesses": harnesses,
        "probe": probe,
        "local_overrides": [],
    }


def test_one_square_per_device_that_runs_the_harness(base: dict) -> None:
    up_probe = {"tried_at": 1796134740.0, "tried_age_seconds": 30, "answered": True,
                "answered_at": 1796134740.0, "error": None}
    down_probe = {"tried_at": 1796134740.0, "tried_age_seconds": 30, "answered": False,
                  "answered_at": 1796134560.0, "error": "unreachable"}
    snap = _with(
        base,
        slots={
            "machines_yml": "ok",
            "box": {"name": "box", "running": 0, "slot_max": 2},
            "held": {},
            "devices": [
                _device("alpha", ["claude", "codex"], probe=up_probe),
                _device("beta", ["claude"], probe=up_probe),
                _device("gamma", ["codex"], probe=up_probe),
                _device("delta", ["claude"], probe=up_probe),
                _device("epsilon", ["claude"], probe=down_probe),
                _device("zeta", ["claude"], probe=up_probe),
                _device("eta", ["claude"], probe=up_probe),
            ],
        },
        accounts=[
            {
                "id": "claude-all-states",
                "harness": "claude",
                "plan": "max",
                "not_tracked": None,
                "max_jobs": 2,
                "paused": False,
                "read_only": None,
                "signed_in_on": [
                    {"device": "alpha", "status": "ok"},
                    {"device": "beta", "status": "mismatch"},
                    {"device": "delta", "status": "signed-out"},
                    {"device": "epsilon", "status": "ok"},
                    {"device": "zeta", "status": None},
                    {"device": "orphan", "status": "unreachable"},
                ],
                "five_hour_used": 0.2,
                "seven_day_used": 0.1,
                "headroom": 0.8,
                "floor": 0.15,
                "running": [],
            },
        ],
    )

    (row,) = accounts.accounts_model(snap)
    assert row.squares == (
        accounts.Square("alpha", "ok"),
        accounts.Square("beta", "mismatch"),
        accounts.Square("delta", "signed-out"),
        accounts.Square("epsilon", "unreachable"),
        accounts.Square("zeta", "unchecked"),
        accounts.Square("eta", "absent"),
        accounts.Square("orphan", "unreachable"),
    )
    assert all(sq.device != "gamma" for sq in row.squares)
    assert {sq.state for sq in row.squares} == set(accounts.SIGN_STATES)

    panel_html = _section(accounts.main(snap), "mc-accounts")
    parsed = re.findall(
        r'<span class="mc-a-dv ([^"]+)" data-device="([^"]+)" data-state="([^"]+)">'
        r'<span class="mc-a-sq" aria-hidden="true"></span>([^<]*)<span class="vh">([^<]*)</span></span>',
        panel_html,
    )
    assert parsed == [
        ("ok", "alpha", "ok", "alpha", ", signed in"),
        ("warn", "beta", "mismatch", "beta · wrong login", ", signed in to another login"),
        ("bad", "delta", "signed-out", "delta · sign in", ", signed out"),
        ("bad", "epsilon", "unreachable", "epsilon", ", out of reach"),
        ("muted", "zeta", "unchecked", "zeta", ", not checked yet"),
        ("muted", "eta", "absent", "eta", ", not on this device"),
        ("bad", "orphan", "unreachable", "orphan", ", out of reach"),
    ]


def test_account_rows_show_headroom_windows_and_read_only_chips(base: dict) -> None:
    now = base["generated_at_epoch"]
    snap = _with(
        base,
        accounts=[
            {"id": "acc-ok", "harness": "claude", "plan": "max", "read_only": None, "signed_in_on": []},
            {"id": "acc-warn", "harness": "codex", "plan": "pro", "read_only": "default", "signed_in_on": []},
            {"id": "acc-bad", "harness": "claude", "plan": "max", "read_only": None, "signed_in_on": []},
            {"id": "acc-five", "harness": "codex", "plan": "pro", "read_only": None, "signed_in_on": []},
            {"id": "acc-lim", "harness": "claude", "plan": "max", "read_only": None, "signed_in_on": []},
            {"id": "acc-untracked", "harness": "cursor", "plan": "pro", "not_tracked": "no local header",
             "read_only": "external", "signed_in_on": []},
            {"id": "acc-noread", "harness": "gemini", "plan": None, "read_only": None, "signed_in_on": []},
            {"id": "acc-missing", "harness": "claude", "plan": "team", "not_tracked": "manual",
             "read_only": None, "signed_in_on": []},
        ],
        usage={
            "state": "ok",
            "accounts": [
                _usage_entry("acc-ok", "claude", headroom=0.78, running=1, recent_placements=2,
                             five_hour={"used": 0.22, "resets_at": now + 3600, "observed_at": now - 60, "state": "ok"}),
                _usage_entry("acc-warn", "codex", headroom=0.42),
                _usage_entry("acc-bad", "claude", headroom=0.11),
                _usage_entry(
                    "acc-five", "codex", headroom=0.65,
                    five_hour={"used": 0.35, "resets_at": now + 1800, "observed_at": now - 60, "state": "ok"},
                    seven_day={"used": None, "resets_at": None, "observed_at": None, "state": "no reading"},
                ),
                _usage_entry("acc-lim", "claude", headroom=0.5, limit_label="limit until 12:30 UTC"),
                _usage_entry(
                    "acc-untracked", "cursor", state="not tracked", headroom=None, not_tracked="no local header",
                    age_seconds=None,
                    five_hour={"used": None, "resets_at": None, "observed_at": None, "state": "no reading"},
                    seven_day={"used": None, "resets_at": None, "observed_at": None, "state": "no reading"},
                ),
                _usage_entry(
                    "acc-noread", "gemini", state="no reading", headroom=None, age_seconds=None,
                    five_hour={"used": None, "resets_at": None, "observed_at": None, "state": "no reading"},
                    seven_day={"used": None, "resets_at": None, "observed_at": None, "state": "no reading"},
                ),
            ],
        },
    )

    rows = {row.id: row for row in accounts.accounts_model(snap)}
    assert rows["acc-ok"].room == accounts.Room("78%", "ok", 16, "resets in 1h 00m · 1 running · 2 recent placements")
    assert rows["acc-ok"].windows == "max · resets in 1h 00m · 1 running · 2 recent placements"
    assert rows["acc-warn"].room.left == "42%" and rows["acc-warn"].room.tone == "warn"
    assert rows["acc-warn"].read_only == "default"
    assert rows["acc-bad"].room.left == "11%" and rows["acc-bad"].room.tone == "bad"
    assert rows["acc-five"].room.tone == "neutral" and "5-hour only" in rows["acc-five"].windows
    assert rows["acc-lim"].room.left == "limit until 12:30 UTC" and rows["acc-lim"].room.tone == "bad"
    assert rows["acc-untracked"].room.left == "unknown" and rows["acc-untracked"].room.lit == 0
    assert rows["acc-untracked"].read_only == "external"
    assert "not tracked: no local header" in rows["acc-untracked"].windows
    assert rows["acc-noread"].room.left == "unknown" and "no reading · never read" in rows["acc-noread"].windows
    assert rows["acc-missing"].room == accounts.Room("—", "muted", 0, "")
    assert rows["acc-missing"].windows == "team · not tracked: manual"

    panel_html = _section(accounts.main(snap), "mc-accounts")
    assert ">device default<" in panel_html
    assert ">external<" in panel_html
    assert panel_html.count('<span class="mc-a-ro">') == 2


@needs_node
def test_the_script_accounts_panel_is_the_server_accounts_panel(tmp_path: Path, base: dict) -> None:
    pack_snap = _pack_snapshot(base)
    out = _script(tmp_path, pack_snap, "accounts", ["mc-accounts"])
    assert out["mc-accounts"] == _inner(accounts.main(pack_snap), "mc-accounts")

    now = base["generated_at_epoch"]
    edge_before = _with(
        base,
        slots=pack_snap["slots"],
        accounts=[
            {"id": "claude-resets", "harness": "claude", "plan": "max", "read_only": None,
             "signed_in_on": [{"device": "pc", "status": "ok"}]},
            {"id": "cursor-ext", "harness": "cursor", "plan": None, "not_tracked": "manual",
             "read_only": "external", "signed_in_on": [{"device": "pc", "status": "mismatch"}]},
            {"id": "missing-usage", "harness": "grok", "plan": "team", "read_only": "default",
             "signed_in_on": [{"device": "extra", "status": None}]},
        ],
        usage={
            "state": "ok",
            "accounts": [
                _usage_entry("claude-resets", "claude", headroom=0.72, running=1, recent_placements=3,
                             five_hour={"used": 0.28, "resets_at": now + 5400, "observed_at": now - 45, "state": "ok"}),
                _usage_entry(
                    "cursor-ext", "cursor", state="not tracked", headroom=None, not_tracked="manual", age_seconds=None,
                    five_hour={"used": None, "resets_at": None, "observed_at": None, "state": "no reading"},
                    seven_day={"used": None, "resets_at": None, "observed_at": None, "state": "no reading"},
                ),
            ],
        },
    )
    edge_after = copy.deepcopy(edge_before)
    edge_after["generated_at_epoch"] += 5
    edge_after["accounts"][0]["signed_in_on"][0]["status"] = "signed-out"
    edge_after["usage"]["accounts"][0]["headroom"] = 0.14
    edge_after["usage"]["accounts"][0]["five_hour"]["used"] = 0.86

    polled = _script(tmp_path / "edge", edge_before, "accounts", ["mc-accounts"], [["poll", edge_after]])
    assert polled["mc-accounts"] == _inner(accounts.main(edge_after), "mc-accounts")
    assert 'data-state="signed-out"' in polled["mc-accounts"]
    assert "14%" in _text(polled["mc-accounts"])


@needs_node
def test_no_artboard_sample_or_placeholder_on_the_accounts_page(tmp_path: Path, base: dict) -> None:
    snap = _pack_snapshot(base)
    server_html = accounts.main(snap)
    script_panels = _script(tmp_path, snap, "accounts", ["mc-accounts", "routing", "rules"])
    script_html = "".join(script_panels[k] for k in ("mc-accounts", "routing", "rules"))
    samples = (
        "claude-max-2", "gemini-ultra", "cursor-ultra", "5 subscriptions",
        "7m 34s", "43s ago", "1h 43m", "2d 6h", "13% used", "3 running",
    )
    expected_ids = [acc["id"] for acc in snap["accounts"]]
    for surface in (server_html, script_html):
        text = unescape(_text(surface))
        assert not re.search(r"\[[^\]]*\]", text), text
        assert not re.search(r"\bNEW\b", text), text
        for sample in samples:
            assert sample not in text, (sample, text)
    for accounts_surface in (_section(server_html, "mc-accounts"), script_panels["mc-accounts"]):
        assert re.findall(r'data-account="([^"]+)"', accounts_surface) == expected_ids


def test_dashboard_accounts_pack_renders_every_page(base: dict) -> None:
    snap = _pack_snapshot(base)
    pages = render_pages(snap)
    assert "accounts.html" in pages
    panel_html = _section(pages["accounts.html"], "mc-accounts")
    assert re.findall(r'data-account="([^"]+)"', panel_html) == [
        "claude-team", "codex-team", "gemini-team", "codex-host", "claude-low",
    ]


def _parse_account_squares(panel_html: str, account_id: str) -> list[tuple[str, str]]:
    match = re.search(
        rf'<div class="mc-a-row" data-account="{re.escape(account_id)}"[^>]*>(.*?)</div>',
        panel_html,
        flags=re.S,
    )
    assert match is not None, (account_id, panel_html)
    return [
        (unescape(dev), unescape(state))
        for dev, state in re.findall(r'data-device="([^"]+)" data-state="([^"]+)"', match.group(1))
    ]


@needs_node
def test_long_valid_device_names_preserve_lossless_account_squares_and_down_probes(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    local_48 = "review-device-with-a-valid-name-over-forty-chars"
    prefix_60 = "remote-device-name-for-lossless-accounts-identity-check-len-"
    remote_63_down = prefix_60 + "aaa"
    remote_63_absent = prefix_60 + "bbb"
    assert len(local_48) == 48 and len(remote_63_down) == 63 and len(remote_63_absent) == 63
    assert all(machines_yml._NAME.fullmatch(n) for n in (local_48, remote_63_down, remote_63_absent))

    repro_dir = tmp_path / "repro"
    repro_dir.mkdir()
    repro_db = repro_dir / "orch.db"
    make_db(repro_db)
    repro_machines = repro_dir / "machines.yml"
    repro_machines.write_text(
        f"orch_host: {local_48}\n"
        "devices:\n"
        f"  - name: {local_48}\n"
        "    local: true\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n",
        encoding="utf-8",
    )
    config_of(repro_machines)
    repro_snap = collect_snapshot(repro_db, repro_dir / "poll.log", now=now, machines_path=repro_machines)
    (repro_row,) = accounts.accounts_model(repro_snap)
    assert repro_row.squares == (accounts.Square(local_48, "unchecked"),)
    repro_js = _script(repro_dir / "node", repro_snap, "accounts", ["mc-accounts"])
    assert repro_js["mc-accounts"] == _inner(accounts.main(repro_snap), "mc-accounts")
    assert _parse_account_squares(repro_js["mc-accounts"], repro_row.id) == [(local_48, "unchecked")]

    multi_dir = tmp_path / "multi"
    multi_dir.mkdir()
    multi_db = multi_dir / "orch.db"
    make_db(multi_db)
    multi_machines = multi_dir / "machines.yml"
    multi_machines.write_text(
        f"orch_host: {local_48}\n"
        "accounts:\n"
        f"  - {{id: codex-shared, harness: codex, signed_in_on: [{local_48}, {remote_63_down}]}}\n"
        "devices:\n"
        f"  - name: {local_48}\n"
        "    local: true\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n"
        "    home: /home/{bot}\n"
        f"  - name: {remote_63_down}\n"
        "    tailscale_name: down.example.ts.net\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n"
        "    workdir_root: /home/{bot}/work\n"
        "    ssh_alias: down-{bot}\n"
        "    factory_root: /srv/factory\n"
        "    home: /home/{bot}\n"
        f"  - name: {remote_63_absent}\n"
        "    tailscale_name: absent.example.ts.net\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n"
        "    workdir_root: /home/{bot}/work\n"
        "    ssh_alias: absent-{bot}\n"
        "    factory_root: /srv/factory\n"
        "    home: /home/{bot}\n",
        encoding="utf-8",
    )
    cfg = config_of(multi_machines)
    with contextlib.closing(sqlite3.connect(multi_db)) as conn, conn:
        account_doctor.write(
            conn,
            (
                account_doctor.SignIn(
                    "codex-shared", remote_63_down, "ok", "chatgpt", None, "aaaaaaaaaaaa", now - 300, "",
                ),
            ),
            cfg,
            None,
            now - 300,
        )
        conn.execute(
            "CREATE TABLE device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, harness TEXT NOT NULL, "
            "os_user TEXT NOT NULL, placed_at REAL NOT NULL, account TEXT)"
        )
        add_job(conn, "job-long-dev", action="build", recipient="codex", state="running", ticket_id="91")
        conn.execute(
            "INSERT INTO device_slots VALUES (?, ?, ?, ?, ?, ?)",
            ("job-long-dev", remote_63_down, "codex", "codex-bot", now - 120, "codex-shared"),
        )
    health.HealthStore(
        multi_db,
        devices=frozenset({local_48, remote_63_down, remote_63_absent}),
        clock=lambda: now - 30,
    ).checked(health.DEVICE_PROBE, remote_63_down, pid=101)

    multi_snap = collect_snapshot(multi_db, multi_dir / "poll.log", now=now, machines_path=multi_machines)
    assert multi_snap["slots"]["box"]["name"] == local_48
    assert [d["name"] for d in multi_snap["slots"]["devices"]] == [local_48, remote_63_down, remote_63_absent]
    assert multi_snap["slots"]["held"] == {remote_63_down: 1}
    assert [r["device"] for r in multi_snap["running"]] == [remote_63_down]
    for name in (
        multi_snap["slots"]["box"]["name"],
        *(d["name"] for d in multi_snap["slots"]["devices"]),
        *multi_snap["slots"]["held"],
        *(r["device"] for r in multi_snap["running"]),
    ):
        assert "…" not in name

    expected_squares = (
        accounts.Square(local_48, "unchecked"),
        accounts.Square(remote_63_down, "unreachable"),
        accounts.Square(remote_63_absent, "absent"),
    )
    by_id = {row.id: row for row in accounts.accounts_model(multi_snap)}
    assert by_id["codex-shared"].squares == expected_squares
    multi_ssr = _inner(accounts.main(multi_snap), "mc-accounts")
    multi_js = _script(multi_dir / "node", multi_snap, "accounts", ["mc-accounts"])["mc-accounts"]
    assert multi_js == multi_ssr
    expected_pairs = [(sq.device, sq.state) for sq in expected_squares]
    assert _parse_account_squares(multi_ssr, "codex-shared") == expected_pairs
    assert _parse_account_squares(multi_js, "codex-shared") == expected_pairs


@needs_node
def test_rate_limited_account_row_renders_limit_label_and_css_allows_wrapping(tmp_path: Path, base: dict) -> None:
    snap = _pack_snapshot(base)
    snap["generated_at_epoch"] = 1796134800
    limit_text = lane_limit.label(
        lane_limit.LaneLimit("claude-bot", "claude", "bot", 1796134800, 1796166600, "event")
    )
    snap["usage"]["accounts"][0]["limit_label"] = limit_text

    rows = accounts.accounts_model(snap)
    first = rows[0]
    assert first.room.left == limit_text and first.room.tone == "bad"
    assert first.windows == "max · 1 running · 4 recent placements"

    ssr = _inner(accounts.main(snap), "mc-accounts")
    js = _script(tmp_path, snap, "accounts", ["mc-accounts"])["mc-accounts"]
    assert js == ssr
    assert limit_text in unescape(_text(ssr))
    assert "max · 1 running · 4 recent placements" in unescape(_text(ssr))

    css_rules: dict[str, dict[str, str]] = {}
    for selector, body in _top_level_rules(read_asset("css/accounts.css")):
        decls: dict[str, str] = {}
        for part in body.split(";"):
            if ":" in part:
                k, v = part.split(":", 1)
                decls[k.strip()] = v.strip()
        for sel in selector.split(","):
            css_rules.setdefault(sel.strip(), {}).update(decls)

    room_css = css_rules[".mc-a-room"]
    assert room_css.get("flex") != "0 0 140px"
    assert room_css.get("min-width") == "140px"
    assert room_css.get("max-width") == "100%"

    left_css = css_rules[".mc-a-left"]
    assert left_css.get("white-space") != "nowrap"
    assert left_css.get("overflow-wrap") == "anywhere"
    assert left_css.get("min-width") == "0"

    devs_css = css_rules[".mc-a-devs"]
    assert devs_css.get("max-width") == "100%"
    assert devs_css.get("min-width") == "0"

    dv_css = css_rules[".mc-a-dv"]
    assert dv_css.get("white-space") != "nowrap"
    assert dv_css.get("max-width") == "100%"
    assert dv_css.get("min-width") == "0"
    assert dv_css.get("overflow-wrap") == "anywhere"


def _parse_canvases(html: str) -> list[dict[str, str]]:
    return [
        {k: unescape(v) for k, v in re.findall(r'([a-z0-9-]+)="([^"]*)"', tag)}
        for tag in re.findall(r"<canvas\s+([^>]+)>", html)
    ]


@needs_node
def test_redacted_device_names_keep_distinct_account_squares_and_states(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    dev1 = "factory-workstation-us-east-2026-01"
    dev2 = "factory-workstation-us-east-2026-02"
    machines_text = (
        f"orch_host: {dev1}\n"
        "devices:\n"
        f"  - name: {dev1}\n"
        "    local: true\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n"
        "    home: /home/{bot}\n"
        f"  - name: {dev2}\n"
        "    tailscale_name: dev2.example.ts.net\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n"
        "    workdir_root: /home/{bot}/work\n"
        "    ssh_alias: dev2-{bot}\n"
        "    factory_root: /srv/factory\n"
        "    home: /home/{bot}\n"
    )

    repro_dir = tmp_path / "signed-out"
    repro_dir.mkdir()
    repro_db = repro_dir / "orch.db"
    make_db(repro_db)
    repro_machines = repro_dir / "machines.yml"
    repro_machines.write_text(machines_text, encoding="utf-8")
    cfg = config_of(repro_machines)
    with contextlib.closing(sqlite3.connect(repro_db)) as conn, conn:
        account_doctor.write(
            conn,
            (
                account_doctor.SignIn("codex-default", dev1, "ok", "chatgpt", None, "aaaaaaaaaaaa", now - 300, ""),
                account_doctor.SignIn(
                    "codex-default", dev2, "signed-out", "none", None, None, now - 300, account_doctor.NOT_LOGGED_IN,
                ),
            ),
            cfg,
            None,
            now - 300,
        )

    snap = collect_snapshot(repro_db, repro_dir / "poll.log", now=now, machines_path=repro_machines)
    assert [d["name"] for d in snap["slots"]["devices"]] == ["[redacted]", "[redacted]"]
    assert [e["device"] for e in snap["accounts"][0]["signed_in_on"]] == ["[redacted]", "[redacted]"]
    serialized = json.dumps(snap)
    assert dev1 not in serialized and dev2 not in serialized

    (row,) = accounts.accounts_model(snap)
    assert row.squares == (
        accounts.Square("[redacted]", "ok"),
        accounts.Square("[redacted]", "signed-out"),
    )
    ssr = _inner(accounts.main(snap), "mc-accounts")
    js = _script(repro_dir / "node", snap, "accounts", ["mc-accounts"])["mc-accounts"]
    assert js == ssr
    assert _parse_account_squares(ssr, "codex-default") == [("[redacted]", "ok"), ("[redacted]", "signed-out")]
    assert _parse_account_squares(js, "codex-default") == [("[redacted]", "ok"), ("[redacted]", "signed-out")]

    down_dir = tmp_path / "probe-down"
    down_dir.mkdir()
    down_db = down_dir / "orch.db"
    make_db(down_db)
    down_machines = down_dir / "machines.yml"
    down_machines.write_text(machines_text, encoding="utf-8")
    down_cfg = config_of(down_machines)
    with contextlib.closing(sqlite3.connect(down_db)) as conn, conn:
        account_doctor.write(
            conn,
            (
                account_doctor.SignIn("codex-default", dev1, "ok", "chatgpt", None, "aaaaaaaaaaaa", now - 300, ""),
                account_doctor.SignIn("codex-default", dev2, "ok", "chatgpt", None, "aaaaaaaaaaaa", now - 300, ""),
            ),
            down_cfg,
            None,
            now - 300,
        )
    health.HealthStore(
        down_db,
        devices=frozenset({dev1, dev2}),
        clock=lambda: now - 30,
    ).checked(health.DEVICE_PROBE, dev2, pid=101)
    down_snap = collect_snapshot(down_db, down_dir / "poll.log", now=now, machines_path=down_machines)
    (down_row,) = accounts.accounts_model(down_snap)
    assert down_row.squares == (
        accounts.Square("[redacted]", "ok"),
        accounts.Square("[redacted]", "unreachable"),
    )
    down_ssr = _inner(accounts.main(down_snap), "mc-accounts")
    down_js = _script(down_dir / "node", down_snap, "accounts", ["mc-accounts"])["mc-accounts"]
    assert down_js == down_ssr
    assert _parse_account_squares(down_js, "codex-default") == [("[redacted]", "ok"), ("[redacted]", "unreachable")]

    absent_dir = tmp_path / "absent"
    absent_dir.mkdir()
    absent_db = absent_dir / "orch.db"
    make_db(absent_db)
    absent_machines = absent_dir / "machines.yml"
    absent_machines.write_text(
        f"orch_host: {dev1}\n"
        "accounts:\n"
        f"  - {{id: codex-local, harness: codex, signed_in_on: [{dev1}]}}\n"
        + machines_text.split("\n", 1)[1],
        encoding="utf-8",
    )
    absent_cfg = config_of(absent_machines)
    with contextlib.closing(sqlite3.connect(absent_db)) as conn, conn:
        account_doctor.write(
            conn,
            (
                account_doctor.SignIn("codex-local", dev1, "ok", "chatgpt", None, "bbbbbbbbbbbb", now - 300, ""),
            ),
            absent_cfg,
            None,
            now - 300,
        )
    absent_snap = collect_snapshot(absent_db, absent_dir / "poll.log", now=now, machines_path=absent_machines)
    by_id = {r.id: r for r in accounts.accounts_model(absent_snap)}
    assert by_id["codex-local"].squares == (
        accounts.Square("[redacted]", "ok"),
        accounts.Square("[redacted]", "absent"),
    )
    absent_ssr = _inner(accounts.main(absent_snap), "mc-accounts")
    absent_js = _script(absent_dir / "node", absent_snap, "accounts", ["mc-accounts"])["mc-accounts"]
    assert absent_js == absent_ssr
    assert _parse_account_squares(absent_js, "codex-local") == [("[redacted]", "ok"), ("[redacted]", "absent")]


@needs_node
def test_redacted_account_names_keep_distinct_headroom_and_pixelstrip_meters(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    acc1 = "factory-subscription-us-east-2026-01"
    acc2 = "factory-subscription-us-east-2026-02"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db = state_dir / "orch.db"
    make_db(db)
    assert usage_readings.migrate(db, lambda: sqlite3.connect(db), directory=tmp_path / "backups") is True

    machines = tmp_path / "machines.yml"
    machines.write_text(
        "orch_host: box\n"
        "accounts:\n"
        f"  - {{id: {acc1}, harness: codex, signed_in_on: [box]}}\n"
        f"  - {{id: {acc2}, harness: codex, signed_in_on: [box]}}\n"
        "devices:\n"
        "  - name: box\n"
        "    local: true\n"
        "    slot_max: 2\n"
        "    harnesses: {codex: codex-bot}\n"
        "    home: /home/{bot}\n",
        encoding="utf-8",
    )
    config_of(machines)

    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        usage_readings.store(
            conn,
            harness="codex",
            bot="codex-bot",
            device="box",
            job_id="job-acc1",
            account=acc1,
            own_login=False,
            readings=[
                usage_readings.Reading("five_hour", 0.20, int(now) + 3600, now - 60),
                usage_readings.Reading("seven_day", 0.10, int(now) + 86400, now - 60),
            ],
        )
        usage_readings.store(
            conn,
            harness="codex",
            bot="codex-bot",
            device="box",
            job_id="job-acc2",
            account=acc2,
            own_login=False,
            readings=[
                usage_readings.Reading("five_hour", 0.75, int(now) + 3600, now - 60),
                usage_readings.Reading("seven_day", 0.50, int(now) + 86400, now - 60),
            ],
        )

    snap = collect_snapshot(db, tmp_path / "poll.log", now=now, machines_path=machines)
    assert [a["id"] for a in snap["accounts"]] == ["codex-default", "[redacted]", "[redacted]"]
    serialized = json.dumps(snap)
    assert acc1 not in serialized and acc2 not in serialized

    model = accounts.accounts_model(snap)
    assert [r.room.left for r in model] == ["unknown", "80%", "25%"]

    ssr = _inner(accounts.main(snap), "mc-accounts")
    js = _script(tmp_path / "node", snap, "accounts", ["mc-accounts"])["mc-accounts"]
    assert js == ssr
    assert acc1 not in ssr and acc2 not in ssr
    assert re.findall(r'<b class="mc-a-left [^"]+">([^<]+)</b>', ssr) == ["unknown", "80%", "25%"]
    assert re.findall(r'<b class="mc-a-left [^"]+">([^<]+)</b>', js) == ["unknown", "80%", "25%"]

    attrs = _parse_canvases(ssr)
    assert len(attrs) == 3
    keys = [a["data-px-key"] for a in attrs]
    assert len(set(keys)) == 3

    px_dir = tmp_path / "px"
    px_dir.mkdir()
    px_out = _px_node(
        px_dir,
        f"""
        const attrs = {json.dumps(attrs)};
        found = attrs.map(a => canvas(a, 80, 8));
        PX.bind();
        out.painted = found.map(el => rects(el) > 0);
        out.keys = [...PX.strips().keys()];
        const before = out.keys.map(k => PX.strips().get(k));
        const t0s = before.map(s => s._t0);
        clock = 5000;
        found = attrs.map(a => canvas(a, 80, 8));
        PX.bind();
        out.reboundSame = out.keys.map((k, i) => PX.strips().get(k) === before[i]);
        out.reboundT0 = out.keys.map((k, i) => PX.strips().get(k)._t0 === t0s[i]);
        out.reboundPainted = found.map(el => rects(el) > 0);
        """,
        reduced=True,
    )
    assert px_out["painted"] == [True, True, True]
    assert len(px_out["keys"]) == 3
    assert px_out["reboundSame"] == [True, True, True]
    assert px_out["reboundT0"] == [True, True, True]
    assert px_out["reboundPainted"] == [True, True, True]


@needs_node
def test_check_sign_in_checks_declared_devices_and_tracks_each_receipt(tmp_path, base):
    snap = _with(base, accounts=[{
        "id": "team", "harness": "codex", "read_only": None,
        "signed_in_on": [{"device": name} for name in ("box", "mini", "pc", "mini")],
    }], slots={"devices": [_device(name, ["codex"]) for name in ("box", "mini", "pc", "undeclared")]})
    row = {"attr": {"data-account": "team"}}
    button = {"attr": {"data-op": "doctor"}, "within": row}
    status = {"attr": {"role": "status"}, "within": row}

    def result(request_id, device, outcome, **fields):
        return {"id": request_id, "field": "doctor", "account": "team", "device": device,
                "target": "account", "result": outcome, **fields}

    replies = [{"status": 202, "body": {"id": "request-" + dev}} for dev in ("box", "mini", "pc")]
    first = live_editor._with_results(
        snap, result("older", "box", "applied", new="ok"),
        result("request-mini", "mini", "applied", new="mismatch"),
    )
    second = live_editor._with_results(
        first, result("request-box", "box", "refused", error="not-approver"),
        result("request-pc", "pc", "failed", error="doctor-db"),
    )
    out = run_harness(tmp_path, legacy._editor_harness(SIGNED_IN, replies), render_static_assets(snap)["app.js"],
                      snap, "accounts", ["mc-accounts", "routing"], [
                          ["read", button], ["click", button], ["click", button], SETTLE, ["read", status],
                          ["poll", first], ["read", status], ["poll", second], ["read", status], ["read", button],
                      ])
    posts = live_editor._posts(out)
    assert [p["body"] for p in posts] == [
        {"target": "account", "op": "doctor", "account": "team", "device": dev} for dev in ("box", "mini", "pc")
    ]
    assert all(p["method"] == "POST" and p["csrf"] == SIGNED_IN["csrf"] for p in posts)
    before, queued, partial, done, after = live_editor._reads(out)
    assert before["text"] == "Check sign-in" and not before["disabled"]
    assert queued["text"].count("Queued — usually applies within a minute.") == 3
    assert "mini: signed in to another login" in partial["text"]
    assert partial["text"].count("Queued — usually applies within a minute.") == 2
    assert "mini: signed in to another login" in done["text"]
    assert "box: Could not apply: Only the factory approver can change device settings." in done["text"]
    assert "pc: Could not apply: doctor-db" in done["text"]
    assert not after["disabled"]


@needs_node
def test_check_sign_in_respects_read_only_rows_and_signed_out_server_markup(tmp_path, base):
    declarations = [{"device": "box"}]
    snap = _with(base, accounts=[
        {"id": "team", "harness": "codex", "signed_in_on": declarations},
        {"id": "host", "harness": "codex", "read_only": "default", "signed_in_on": declarations},
        {"id": "partner", "harness": "external", "read_only": "external", "signed_in_on": declarations},
        {"id": "codex-default", "harness": "codex", "signed_in_on": declarations},
        {"id": "[redacted]", "harness": "claude", "signed_in_on": declarations},
        {"name": "display-only", "harness": "codex", "signed_in_on": declarations},
    ])
    button = {"attr": {"data-op": "doctor"}, "within": {"attr": {"data-account": "team"}}}
    out = run_harness(tmp_path, legacy._editor_harness({"signed_in": False}), render_static_assets(snap)["app.js"],
                      snap, "accounts", ["mc-accounts"], [["click", button], SETTLE, ["read", button]])
    html = out["html"]["mc-accounts"]
    assert "Sign in with GitHub" in html
    without_auth = re.sub(r'<div class="mc-m-auth">.*?</div>', "", html).replace("</input>", "")
    assert without_auth == _inner(accounts.main(snap), "mc-accounts")
    # team, host (default), and codex-default can all check sign-in; external, redacted, and display-only cannot.
    assert html.count(">Check sign-in</button>") == 3
    assert live_editor._reads(out)[0]["disabled"] and not live_editor._posts(out)


@needs_node
def test_check_sign_in_keeps_successful_receipts_alongside_submission_failures(tmp_path, base):
    devices = ("box", "[redacted]", "mini", "pc", "mac")
    snap = _with(base, accounts=[{
        "id": "team", "harness": "codex", "signed_in_on": [{"device": device} for device in devices],
    }])
    button = {"attr": {"data-op": "doctor"}}
    status = {"attr": {"role": "status"}, "within": {"attr": {"data-account": "team"}}}
    replies = [
        {"network": True}, {"status": 202, "body": {}}, {"status": 403, "body": {"error": "not-approver"}},
        {"status": 202, "body": {"id": "mac-request"}},
    ]
    settled = live_editor._with_results(snap, {"id": "mac-request", "target": "account", "field": "doctor",
                                               "account": "team", "device": "mac", "result": "applied", "new": "ok"})
    out = run_harness(tmp_path, legacy._editor_harness(SIGNED_IN, replies), render_static_assets(snap)["app.js"],
                      snap, "accounts", ["mc-accounts"], [
                          ["click", button], SETTLE, ["read", button], ["poll", settled],
                          ["read", status], ["read", button],
                      ])
    assert [post["body"]["device"] for post in live_editor._posts(out)] == ["box", "mini", "pc", "mac"]
    queued, done, after = live_editor._reads(out)
    assert queued["disabled"] and not after["disabled"]
    assert "box: error: network" in done["text"] and "mini: error: missing request id" in done["text"]
    assert "[redacted]: Device name unavailable." in done["text"] and "pc: error: not-approver" in done["text"]
    assert "mac: signed in" in done["text"]


def _signin_snapshot(base, harness="claude", *, single=False):
    snap = _with(base, accounts=[{
        "id": "team", "harness": harness,
        "signed_in_on": [
            {"device": "pc", "status": "signed-out", "signin_supported": True},
            {"device": "mac", "status": "mismatch", "signin_supported": True},
            {"device": "box", "status": "ok", "signin_supported": True},
            {"device": "runner", "status": "signed-out", "signin_supported": False},
        ],
    }], slots={"devices": [_device(name, [harness]) for name in ("pc", "mac", "box", "runner", "undeclared")]})
    if single:
        snap["accounts"][0]["signed_in_on"][1]["status"] = "ok"
    return snap


def _drive_signin(tmp_path, snapshot, steps=(), replies=(), *, relay=True, signed_in=True):
    session = dict(SIGNED_IN if signed_in else {"signed_in": False}, account_signin=relay)
    harness = legacy._relay_harness(session, list(replies)).replace("ids.accounts", "ids['mc-accounts']")
    harness = harness.replace("r[1] === url.split('?')[0]", "(r[1] === url || r[1] === url.split('?')[0])")
    return run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"],
                       snapshot, "accounts", ["mc-accounts"], list(steps))


def _signin_button(account="team"):
    return {"attr": {"data-op": "signin-everywhere"}, "within": {"attr": {"data-account": account}}}


def _signin_start(id_):
    return ("POST", "/api/accounts/signin", 202, {"id": id_})


def _signin_view(id_, **fields):
    method, path, status, body = legacy._view(**fields)
    return (method, f"{path}?id={id_}", status, body)


def _signin_posts(out):
    return [body for method, path, body in legacy._requests(out)
            if method == "POST" and path == "/api/accounts/signin"]


def _signin_row(html, device):
    return html.split(f'data-signin="{device}"', 1)[1].split('data-signin="', 1)[0]


@needs_node
@pytest.mark.parametrize("harness,relay", [("claude", False), ("cursor", False), ("gemini", False)])
def test_one_device_sign_in_without_broker_has_only_at_device_text(tmp_path, base, harness, relay):
    snap = _signin_snapshot(base, harness)
    server = _inner(accounts.main(snap), "mc-accounts")
    out = _drive_signin(tmp_path, snap, relay=relay)
    client = out["html"]["mc-accounts"]
    for html in (server, client):
        assert 'data-op="signin"' not in html and 'data-op="signin-everywhere"' not in html
        assert "pc: sign in at the device" in html
        assert "mac: sign in at the device" in html
        assert "runner: sign in at the device" in html
        assert "box: sign in at the device" not in html
        assert "undeclared: sign in at the device" not in html


@needs_node
@pytest.mark.parametrize("case,count", [
    ("one", 1), ("two", 2), ("cursor", 1), ("gemini", 1), ("no-relay", 0),
    ("healthy", 0), ("unsupported", 0), ("invalid", 0), ("read-only", 1), ("external", 0), ("unchecked", 0),
])
def test_sign_in_everywhere_button_only_when_a_broker_device_is_missing(tmp_path, base, case, count):
    snap = _signin_snapshot(base, case if case in ("cursor", "gemini") else "claude", single=case != "two")
    account = snap["accounts"][0]
    pc = account["signed_in_on"][0]
    if case == "healthy":
        pc["status"] = "ok"
    elif case == "unsupported":
        pc["signin_supported"] = False
    elif case == "invalid":
        pc["device"] = "[redacted]"
    elif case == "read-only":
        account["read_only"] = "default"
    elif case == "external":
        account["read_only"] = "external"
    elif case == "unchecked":
        pc["status"] = None
    out = _drive_signin(tmp_path, snap, relay=case != "no-relay")
    html = out["html"]["mc-accounts"]
    assert html.count('data-op="signin-everywhere"') == bool(count)
    assert 'data-op="signin"' not in html
    assert "runner: sign in at the device" in html
    assert ("pc: sign in at the device" in html) == (case in ("no-relay", "unsupported", "external"))
    assert ("mac: sign in at the device" in html) is False
    if count:
        assert f'Sign in on {count} device{"s" if count != 1 else ""}' in html
    if case == "invalid":
        assert "[redacted]: sign in at the device" in html
    assert not _signin_posts(out)


@needs_node
def test_sign_in_everywhere_walk_shows_each_device(tmp_path, base):
    snap = _signin_snapshot(base)
    snap["accounts"][0]["signed_in_on"].append({"device": "mini", "status": "signed-out", "signin_supported": True})
    snap["slots"]["devices"].append(_device("mini", ["claude"], probe={"answered": False, "tried_at": 1800000000}))
    snap["accounts"][0]["signed_in_on"].extend([
        {"device": "[redacted]", "device_hash": "hash-a", "status": "ok", "signin_supported": True},
        {"device": "[redacted]", "device_hash": "hash-b", "status": "mismatch", "signin_supported": True},
    ])
    later = copy.deepcopy(snap)
    later["slots"]["devices"][-1]["probe"]["answered"] = True
    later["accounts"][0]["signed_in_on"][0]["status"] = "ok"
    later["generated_at_epoch"] += 1
    pc_input = {"attr": {"data-field": "signin-code"}, "within": {"attr": {"data-signin": "pc"}}}
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], ["snap", "opened"], legacy.TICK, ["snap", "waiting"],
        ["focus", {"pick": pc_input, "props": {"value": "pc-code"}}], legacy.TICK, ["snap", "done"],
        ["poll", later], ["snap", "recovered"],
    ], [
        _signin_start("pc-id"), _signin_start("mac-id"),
        _signin_view("pc-id", url=legacy.CLAUDE_URL + "-pc"),
        _signin_view("mac-id", url=legacy.CLAUDE_URL + "-mac"),
        _signin_view("pc-id", result="ok"), _signin_view("mac-id", state="verifying"),
        _signin_start("mini-id"),
    ])
    opened = legacy._snap(out, "opened")
    assert "Sign in everywhere: team" in opened
    assert re.findall(r'data-signin="([^"]+)"', opened) == [
        "pc", "mac", "box", "runner", "undeclared", "mini", "[redacted]", "[redacted]",
    ]
    assert "[redacted]: signed in</div>" in opened and "[redacted]: signed in to another login" in opened
    assert "mini: out of reach · it joins the list when mini answers again" in opened
    assert "box: signed in" in opened and "undeclared: not on this device" in opened
    waiting = legacy._snap(out, "waiting")
    assert f'href="{legacy.CLAUDE_URL}-pc"' in _signin_row(waiting, "pc")
    assert f'href="{legacy.CLAUDE_URL}-mac"' in _signin_row(waiting, "mac")
    assert all('data-field="signin-code"' in _signin_row(waiting, dev) for dev in ("pc", "mac"))
    assert "sign-in ok" in _signin_row(legacy._snap(out, "done"), "pc")
    recovered = legacy._snap(out, "recovered")
    assert "sign-in ok" in _signin_row(recovered, "pc") and "verifying" in _signin_row(recovered, "mac")
    assert "accepted" in _signin_row(recovered, "mini")
    assert recovered.count('data-signin="[redacted]"') == 2
    assert _signin_posts(out) == [{"account": "team", "device": name} for name in ("pc", "mac", "mini")]
    assert legacy._gets(out) == [f"/api/accounts/signin?id={dev}-id" for dev in ("pc", "mac", "pc", "mac")]


@needs_node
def test_sign_in_everywhere_runs_two_at_a_time(tmp_path, base):
    snap = _signin_snapshot(base)
    snap["accounts"].append({"id": "other", "harness": "claude", "signed_in_on": [
        {"device": "box", "status": "signed-out", "signin_supported": True},
    ]})
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], ["click", _signin_button()], ["click", _signin_button("other")],
        ["snap", "queued"], legacy.TICK, ["snap", "released"], legacy.TICK, ["snap", "advanced"],
    ], [
        _signin_start("pc-id"), _signin_start("mac-id"), _signin_view("pc-id", result="ok"),
        _signin_view("mac-id"), _signin_start("box-id"), _signin_view("mac-id"),
    ])
    assert "box: queued" in legacy._snap(out, "queued")
    queued_steps = out["steps"][:next(i for i, step in enumerate(out["steps"]) if step.get("snap") == "queued")]
    assert [step["body"]["device"] for step in queued_steps if step.get("req") == "POST"] == ["pc", "mac"]
    advanced = legacy._snap(out, "advanced")
    assert "pc: sign-in ok" in advanced and "mac: awaiting-code" in advanced and "box: accepted" in advanced
    assert _signin_posts(out) == [{"account": "team", "device": "pc"}, {"account": "team", "device": "mac"},
                                  {"account": "other", "device": "box"}]


@needs_node
def test_sign_in_everywhere_rechecks_queued_devices_and_does_not_reopen_completed_walk(tmp_path, base):
    snap = _signin_snapshot(base)
    entries = snap["accounts"][0]["signed_in_on"]
    entries[2]["status"] = "signed-out"
    entries[3]["signin_supported"] = True
    later = copy.deepcopy(snap)
    later["accounts"][0]["signed_in_on"][2]["status"] = "ok"
    later["slots"]["devices"][3]["probe"] = {"answered": False, "tried_at": 1800000000}
    later["generated_at_epoch"] += 1
    recovered = copy.deepcopy(later)
    recovered["slots"]["devices"][3]["probe"]["answered"] = True
    for entry in recovered["accounts"][0]["signed_in_on"][:2]:
        entry["status"] = "ok"
    recovered["generated_at_epoch"] += 1
    new_missing = copy.deepcopy(recovered)
    new_missing["accounts"][0]["signed_in_on"][2]["status"] = "signed-out"
    new_missing["accounts"][0]["signed_in_on"][3]["status"] = "ok"
    new_missing["generated_at_epoch"] += 1
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], ["snap", "queued"], ["poll", later], legacy.TICK,
        legacy.TICK, ["snap", "waiting"], ["poll", recovered], legacy.TICK, ["snap", "complete"],
        ["poll", new_missing], legacy.TICK, ["snap", "still-complete"], ["click", _signin_button()],
    ], [
        _signin_start("pc-id"), _signin_start("mac-id"),
        _signin_view("pc-id", result="ok"), _signin_view("mac-id", result="ok"),
        _signin_start("runner-id"), _signin_view("runner-id", result="ok"),
        _signin_start("box-id"),
    ])
    queued = legacy._snap(out, "queued")
    assert "box: queued" in queued and "runner: queued" in queued
    waiting = legacy._snap(out, "waiting")
    assert "box: signed in" in waiting and "runner: out of reach" in waiting
    assert "runner: sign-in ok" in legacy._snap(out, "complete")
    complete = legacy._snap(out, "still-complete")
    assert "box: signed out" in complete and "runner: sign-in ok" in complete
    posted_before_click = out["steps"][:next(i for i, step in enumerate(out["steps"]) if step.get("snap") == "still-complete")]
    assert [step["body"]["device"] for step in posted_before_click if step.get("req") == "POST"] == ["pc", "mac", "runner"]
    assert _signin_posts(out) == [{"account": "team", "device": name}
                                  for name in ("pc", "mac", "runner", "box")]


@needs_node
@pytest.mark.parametrize("accepted", [True, False])
def test_sign_in_everywhere_requeues_too_many_once(tmp_path, base, accepted):
    snap = _signin_snapshot(base)
    snap["accounts"][0]["signed_in_on"][2]["status"] = "signed-out"
    refusal = ("POST", "/api/accounts/signin", 409, {"error": "too-many"})
    replies = [_signin_start("pc-id") if accepted else refusal, _signin_start("mac-id")]
    if accepted:
        replies.append(_signin_view("pc-id", result="refused", error="too-many"))
    replies.extend([_signin_view("mac-id"), _signin_start("retry-id") if accepted else refusal])
    if accepted:
        replies.append(_signin_view("retry-id", result="refused", error="too-many"))
    replies.extend([_signin_view("mac-id"), _signin_start("box-id"), _signin_view("mac-id")])
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], ["snap", "opened"], legacy.TICK, ["snap", "first"],
        legacy.TICK, ["snap", "second"], legacy.TICK, ["snap", "third"], legacy.TICK,
    ], replies)
    queued = legacy._snap(out, "first" if accepted else "opened")
    assert "pc: queued" in queued
    assert "too-many" in _signin_row(out["html"]["mc-accounts"], "pc")
    assert _signin_posts(out) == [{"account": "team", "device": name} for name in ("pc", "mac", "pc", "box")]


@needs_node
def test_sign_in_everywhere_keeps_retry_allowance_when_device_disappears(tmp_path, base):
    snap = _signin_snapshot(base)
    absent = copy.deepcopy(snap)
    absent["slots"]["devices"].pop(0)
    absent["accounts"][0]["signed_in_on"].pop(0)
    absent["generated_at_epoch"] += 1
    restored = copy.deepcopy(snap)
    restored["generated_at_epoch"] += 2
    refusal = ("POST", "/api/accounts/signin", 409, {"error": "too-many"})
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], ["poll", absent], ["snap", "absent"],
        ["poll", restored], ["snap", "retry-refused"], legacy.TICK, legacy.TICK,
    ], [refusal, _signin_start("mac-id"), refusal, _signin_view("mac-id", result="ok")])
    assert "pc: not on this device" in legacy._snap(out, "absent")
    assert "too-many" in _signin_row(legacy._snap(out, "retry-refused"), "pc")
    assert _signin_posts(out) == [{"account": "team", "device": name}
                                  for name in ("pc", "mac", "pc")]


@needs_node
def test_signin_focus_never_moves_to_another_accounts_button(tmp_path, base):
    snap = _signin_snapshot(base, single=True)
    snap["accounts"].append({**copy.deepcopy(snap["accounts"][0]), "id": "other"})
    later = copy.deepcopy(snap)
    later["generated_at_epoch"] += 1
    for entry in later["accounts"][0]["signed_in_on"][:2]:
        entry["status"] = "ok"
    out = _drive_signin(tmp_path, snap, [
        ["focus", {"pick": _signin_button("team"), "props": {}}], ["snap", "before"],
        ["poll", later], ["snap", "after"],
    ])
    assert legacy._focused(out, "before")["op"] == "signin-everywhere"
    polled = legacy._snap(out, "after")
    assert polled.count('data-op="signin-everywhere"') == 1
    assert (legacy._focused(out, "after") or {}).get("op") != "signin-everywhere"
    assert not legacy._requests(out)


@needs_node
def test_one_device_sign_in_claude_posts_pair_and_keeps_code_across_poll(tmp_path, base):
    snap = _signin_snapshot(base, single=True)
    later = copy.deepcopy(snap)
    later["generated_at_epoch"] += 1
    for entry in later["accounts"][0]["signed_in_on"][:2]:
        entry["status"] = "ok"
    input_ = {"attr": {"data-field": "signin-code"}}
    out = _drive_signin(tmp_path, snap, [
        ["snap", "buttons"], ["click", _signin_button()], ["snap", "accepted"],
        ["click", _signin_button()], legacy.TICK, ["snap", "awaiting"],
        ["focus", {"pick": input_, "props": {"value": " abc#123 ", "selectionStart": 1, "selectionEnd": 4}}],
        ["poll", later], ["snap", "poll"],
        ["click", {"attr": {"data-op": "signin-code"}}], ["snap", "sent"],
        legacy.TICK, ["snap", "done"], legacy.TICK,
    ], [
        legacy.START, legacy._view(url=legacy.CLAUDE_URL, expires_at=legacy.LOADED_AT + 601),
        ("POST", "/api/accounts/signin/code", 202, {}), legacy._view(state="verifying", result="ok"),
    ])
    before = legacy._snap(out, "buttons")
    assert before.count('data-op="signin-everywhere"') == 1
    assert "Sign in on 1 device" in before
    assert "runner: sign in at the device" in before
    assert "accepted" in legacy._snap(out, "accepted")
    waiting = legacy._snap(out, "awaiting")
    assert "awaiting-code" in waiting and "10:00 left" in waiting
    assert f'href="{legacy.CLAUDE_URL}" rel="noopener noreferrer" target="_blank"' in waiting
    assert 'data-field="signin-code"' in waiting and 'autocomplete="off"' in waiting
    assert legacy.REMIND in waiting
    focus = next(step["focus"] for step in out["steps"] if step.get("snap") == "poll")
    assert (focus["value"], focus["selection"]) == (" abc#123 ", [1, 4])
    polled = legacy._snap(out, "poll")
    assert "signed in as " + SIGNED_IN["login"] in polled
    assert 'data-op="signin-everywhere"' not in polled and 'data-op="signin-cancel"' in polled
    assert "code sent" in legacy._snap(out, "sent")
    done = legacy._snap(out, "done")
    assert "sign-in ok" in done and 'data-op="signin-cancel"' not in done and 'data-field="signin-code"' not in done
    assert legacy._requests(out) == [
        ("POST", "/api/accounts/signin", {"account": "team", "device": "pc"}),
        ("GET", f"/api/accounts/signin?id={legacy.SIGNIN_ID}", None),
        ("POST", "/api/accounts/signin/code", {"id": legacy.SIGNIN_ID, "code": "abc#123"}),
        ("GET", f"/api/accounts/signin?id={legacy.SIGNIN_ID}", None),
    ]
    assert all(step["csrf"] == SIGNED_IN["csrf"] for step in out["steps"] if "req" in step)


@needs_node
def test_one_device_sign_in_codex_shows_code_and_can_cancel(tmp_path, base):
    out = _drive_signin(tmp_path, _signin_snapshot(base, "codex", single=True), [
        ["click", _signin_button()], legacy.TICK, ["snap", "waiting"],
        ["click", {"attr": {"data-op": "signin-cancel"}}], legacy.TICK, legacy.TICK,
    ], [
        legacy.START, legacy._view(state="awaiting-approval", url=legacy.CODEX_URL, code="ABCD-1234",
                                  expires_at=legacy.LOADED_AT + 901),
        ("POST", "/api/accounts/signin/cancel", 202, {}), legacy._view(result="cancelled"),
    ])
    waiting = legacy._snap(out, "waiting")
    assert "awaiting-approval" in waiting and "ABCD-1234" in waiting and "15:00 left" in waiting
    assert f'href="{legacy.CODEX_URL}"' in waiting
    assert 'data-field="signin-code"' not in waiting
    assert ("POST", "/api/accounts/signin/cancel", {"id": legacy.SIGNIN_ID}) in legacy._requests(out)
    done = out["html"]["mc-accounts"]
    assert "sign-in cancelled" in done and 'data-op="signin-cancel"' not in done
    assert len(legacy._gets(out)) == 2


@needs_node
def test_one_device_sign_in_refusal_shows_reason_and_allows_retry(tmp_path, base):
    out = _drive_signin(tmp_path, _signin_snapshot(base, single=True), [
        ["click", _signin_button()], ["snap", "refused"],
        ["click", _signin_button()], ["snap", "accepted"],
    ], [("POST", "/api/accounts/signin", 409, {"error": "running-job"}), legacy.START])
    assert "running-job" in legacy._snap(out, "refused")
    assert "accepted" in legacy._snap(out, "accepted")
    assert len(legacy._requests(out)) == 2


@needs_node
def test_one_device_sign_in_rejects_foreign_provider_links(tmp_path, base):
    out = _drive_signin(tmp_path, _signin_snapshot(base, single=True), [
        ["click", _signin_button()], legacy.TICK,
    ], [legacy.START, legacy._view(url="https://claude.com.evil.example/")])
    html = out["html"]["mc-accounts"]
    assert "evil.example" not in html and 'data-op="signin-cancel"' in html
    assert "Click the link above" not in html
    assert "No valid Claude sign-in link was received" in html


@needs_node
def test_one_device_sign_in_renders_claude_ai_and_www_cursor_links(tmp_path, base):
    claude_ai_url = "https://claude.ai/oauth/authorize?z-3jkM8JPaINxKLgegNEYNlWDI9HkbOC8PIfEd_W5Iksc"
    out = _drive_signin(tmp_path, _signin_snapshot(base, single=True), [
        ["click", _signin_button()], legacy.TICK,
    ], [legacy.START, legacy._view(url=claude_ai_url)])
    html = out["html"]["mc-accounts"]
    assert f'href="{claude_ai_url}"' in html
    assert "Open Claude sign-in" in html
    assert "Click the link above" in html


CLAUDE_SHORT = "https://claude.ai/oauth/authorize?z-"
CURSOR_LOGIN = "cursor.com/loginDeepControl?challenge=abc&uuid=b&mode=login&redirectTarget=cli"
SIGNIN_LINKS = {
    "claude": (
        "https://claude.com/cai/oauth/authorize?code=true&state=abc",
        "https://claude.ai/oauth/authorize?code=true&state=abc",
        CLAUDE_SHORT + "3jkM8JPaINxKLgegNEYNlWDI9HkbOC8PIfEd_W5Iksc",
        CLAUDE_SHORT + "a" * 32,
        CLAUDE_SHORT + "_-" * 64,
    ),
    "codex": ("https://auth.openai.com/codex/device",),
    "cursor": (
        f"https://{CURSOR_LOGIN}",
        f"https://www.{CURSOR_LOGIN}",
        "https://authenticator.cursor.sh/authorize?client_id=abc",
        "https://www.authenticator.cursor.sh/authorize?client_id=abc",
    ),
    "gemini": (
        "https://accounts.google.com/o/oauth2/v2/auth?client_id=abc&redirect_uri=http%3A%2F%2Flocalhost%3A8080",
    ),
}
_SHORT = CLAUDE_SHORT + "Ab0_-" * 8 + "xyz"
NOT_SIGNIN_LINKS = {
    "claude": (
        CLAUDE_SHORT + "a" * 31, CLAUDE_SHORT + "a" * 129, f"{_SHORT}&next=x", f"{_SHORT}=x", f"{_SHORT}#x", f"{_SHORT}\n",
        _SHORT.replace("https:", "http:"), _SHORT.replace("claude.ai", "claude.ai:8443"),
        _SHORT.replace("claude.ai", "user@claude.ai"), _SHORT.replace("claude.ai", "claude.ai.evil.example"),
        _SHORT.replace("claude.ai", "www.claude.ai"), _SHORT.replace("/oauth/authorize", "/settings"),
        SIGNIN_LINKS["cursor"][1],
    ),
    "codex": ("https://auth.openai.com/codex/device?next=x", "https://auth.openai.com/log-out", _SHORT),
    "cursor": (
        f"http://www.{CURSOR_LOGIN}", f"https://www.{CURSOR_LOGIN}#x", f"https://user@www.{CURSOR_LOGIN}",
        "https://www.cursor.com:8443/loginDeepControl", "https://www.cursor.com.evil.example/loginDeepControl",
        "https://api.cursor.com/loginDeepControl", "https://www.cursor.com/", _SHORT,
    ),
    "gemini": ("https://accounts.google.com/Logout", SIGNIN_LINKS["codex"][0]),
}


@needs_node
def test_broker_server_and_page_take_the_same_sign_in_links(tmp_path: Path):
    from lib import account_signin
    from tests.test_dashboard_http import server_module

    assert set(accounts.SIGNIN_URLS) == set(server_module.SIGNIN_URLS) == set(accounts.SIGNIN_HARNESSES)
    cases = [(harness, url, kept) for kept, links in ((True, SIGNIN_LINKS), (False, NOT_SIGNIN_LINKS))
             for harness, urls in links.items() for url in urls]
    source = read_asset("js/accounts.js")
    start = source.index("  function mcSigninLink(")
    link = source[start:source.index("\n  }\n", start) + 5]
    script = tmp_path / "links.js"
    script.write_text(f"const MCA = {json.dumps(accounts.ACCOUNTS_CONFIG)};\n{link}\nconst cases = {json.dumps(cases)};\n"
                      "console.log(JSON.stringify(cases.map(([harness, url]) => mcSigninLink(harness, url))));\n",
                      encoding="utf-8")
    page = json.loads(subprocess.run(["node", str(script)], check=True, capture_output=True, text=True).stdout)
    for (harness, url, kept), shown in zip(cases, page, strict=True):
        parsed = account_signin.parse_output(harness, f"{url} ABCD-1234\n".encode()) if "\n" not in url else None
        assert (parsed is not None and parsed.url == url) is kept, f"broker, {harness}: {url!r}"
        assert (server_module.SIGNIN_URLS[harness].fullmatch(url) is not None) is kept, f"server, {harness}: {url!r}"
        assert shown is kept, f"page, {harness}: {url!r}"


@needs_node
@pytest.mark.parametrize("url", [SIGNIN_LINKS["cursor"][1], SIGNIN_LINKS["cursor"][3]])
def test_one_device_sign_in_links_both_cursor_www_hosts(tmp_path, base, url):
    out = _drive_signin(tmp_path, _signin_snapshot(base, "cursor", single=True), [
        ["click", _signin_button()], legacy.TICK,
    ], [legacy.START, legacy._view(url=url)])
    assert f'href="{url}"' in unescape(out["html"]["mc-accounts"])


@needs_node
def test_one_device_sign_in_does_not_link_another_vendors_page(tmp_path, base):
    out = _drive_signin(tmp_path, _signin_snapshot(base, single=True), [
        ["click", _signin_button()], legacy.TICK,
    ], [legacy.START, legacy._view(url=SIGNIN_LINKS["cursor"][1])])
    html = out["html"]["mc-accounts"]
    assert "mc-a-signin-open" not in html and "No valid Claude sign-in link was received" in html


@needs_node
def test_one_device_sign_in_requires_github_session(tmp_path, base):
    snap = _signin_snapshot(base)
    out = _drive_signin(tmp_path, snap, [["snap", "before-session"], ["session"]], signed_in=False)
    html = out["html"]["mc-accounts"]
    server = _inner(accounts.main(snap), "mc-accounts")
    assert legacy._snap(out, "before-session").replace("</input>", "") == server
    assert 'data-op="signin-everywhere"' not in html and 'data-op="signin"' not in html
    without_auth = re.sub(r'<div class="mc-m-auth">.*?</div>', "", html).replace("</input>", "")
    assert without_auth == server
    assert "Sign in with GitHub" in html
    assert not legacy._requests(out)


def _add_snapshot(base):
    return _with(base, accounts=[], slots={"devices": [
        _device("box", ["claude", "codex"]),
        _device("mac", ["claude"]),
        _device("pc", ["codex"]),
        _device("runner", ["grok"]),
    ]})


def _add_ctl(**attrs):
    return {"attr": attrs, "within": {"cls": "mc-a-add"}}


def _drive_add(tmp_path, snapshot, steps, replies=(), *, session=SIGNED_IN):
    return run_harness(tmp_path, legacy._editor_harness(session, replies),
                       render_static_assets(snapshot)["app.js"], snapshot, "accounts",
                       ["mc-accounts"], steps)


@needs_node
def test_add_account_defaults_to_all_devices_and_tracks_receipt(tmp_path, base):
    snap = _add_snapshot(base)
    button = _add_ctl(**{"data-op": "add"})
    status = _add_ctl(role="status")
    account_id = _add_ctl(**{"data-field": "id"})
    max_jobs = _add_ctl(**{"data-field": "max_jobs"})
    box = _add_ctl(**{"data-device": "box"})
    mac = _add_ctl(**{"data-device": "mac"})
    first = live_editor._with_results(snap, {"id": "older", "target": "account", "field": "add",
                                             "account": "team", "result": "applied"})
    second = live_editor._with_results(first, {"id": "add-request", "target": "account", "field": "add",
                                               "account": "team", "result": "applied"})
    out = _drive_add(tmp_path, snap, [
        ["read", box], ["read", mac], ["exists", _add_ctl(**{"data-device": "pc"})],
        live_editor._set(account_id, value="team"), live_editor._set(max_jobs, value="3"),
        ["click", button], SETTLE, ["read", button], ["read", status],
        ["click", button], ["poll", first], ["read", status], ["poll", second], ["read", status],
    ], [{"status": 202, "body": {"id": "add-request"}}])
    posted = live_editor._posts(out)
    assert posted == [{"url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
                       "body": {"target": "account", "op": "add", "account": "team",
                                "harness": "claude", "max_jobs": 3, "signed_in_on": ["box", "mac"]}}]
    assert live_editor._exists(out) == [False]
    first_box, first_mac, queued_button, queued, unrelated, done = live_editor._reads(out)
    assert first_box["checked"] and first_mac["checked"]
    assert queued_button["disabled"] and "Queued" in queued["text"]
    assert unrelated["text"] == queued["text"]
    assert done["text"] == "Saved"


@needs_node
def test_add_account_keeps_unchecked_devices_across_poll_and_resets_on_harness_change(tmp_path, base):
    snap = _add_snapshot(base)
    later = _with(snap, generated_at_epoch=snap["generated_at_epoch"] + 2, slots={"devices": [
        *snap["slots"]["devices"], _device("laptop", ["claude"]),
    ]})
    harness = _add_ctl(**{"data-field": "harness"})
    account_id = _add_ctl(**{"data-field": "id"})
    max_jobs = _add_ctl(**{"data-field": "max_jobs"})
    box = _add_ctl(**{"data-device": "box"})
    mac = _add_ctl(**{"data-device": "mac"})
    pc = _add_ctl(**{"data-device": "pc"})
    laptop = _add_ctl(**{"data-device": "laptop"})
    out = _drive_add(tmp_path, snap, [
        live_editor._set(account_id, value="team"), live_editor._set(max_jobs, value="8"),
        live_editor._set(mac, checked=False), live_editor._set(box, checked=False),
        ["poll", later], ["read", account_id], ["read", max_jobs], ["read", box],
        ["read", mac], ["read", laptop], live_editor._set(harness, value="codex"),
        ["exists", mac], ["read", box], ["read", pc], live_editor._set(pc, checked=False),
        ["click", _add_ctl(**{"data-op": "add"})], SETTLE,
    ], [{"status": 403, "body": {"error": "not-approver"}}])
    account, jobs, unchecked_box, unchecked_mac, appeared, common, codex = live_editor._reads(out)
    assert (account["value"], jobs["value"]) == ("team", "8")
    assert not unchecked_box["checked"] and not unchecked_mac["checked"] and appeared["checked"]
    assert live_editor._exists(out) == [False] and common["checked"] and codex["checked"]
    assert live_editor._posts(out)[0]["body"] == {
        "target": "account", "op": "add", "account": "team",
        "harness": "codex", "max_jobs": 8, "signed_in_on": ["box"],
    }
    assert "error: not-approver" in out["html"]["mc-accounts"]


@needs_node
def test_add_account_requires_sign_in_and_valid_id_and_job_count(tmp_path, base):
    snap = _add_snapshot(base)
    button = _add_ctl(**{"data-op": "add"})
    account_id = _add_ctl(**{"data-field": "id"})
    max_jobs = _add_ctl(**{"data-field": "max_jobs"})
    signed_out = _drive_add(tmp_path / "out", snap, [["read", button], ["click", button]],
                            session={"signed_in": False})
    assert live_editor._reads(signed_out)[0]["disabled"]
    assert "Sign in with GitHub" in signed_out["html"]["mc-accounts"]
    assert not live_editor._posts(signed_out)
    invalid = _drive_add(tmp_path / "invalid", snap, [
        live_editor._set(account_id, value="bad id"), live_editor._set(max_jobs, value="1"),
        ["click", button], live_editor._set(account_id, value="valid"),
        live_editor._set(max_jobs, value="65"), ["click", button],
    ])
    assert not live_editor._posts(invalid)


@needs_node
def test_add_account_reports_the_refusal_of_its_request_and_can_retry(tmp_path, base):
    snap = _add_snapshot(base)
    button = _add_ctl(**{"data-op": "add"})
    account_id = _add_ctl(**{"data-field": "id"})
    max_jobs = _add_ctl(**{"data-field": "max_jobs"})
    status = _add_ctl(role="status")
    refused = live_editor._with_results(snap, {"id": "request-1", "target": "account", "field": "add",
                                               "account": "team", "result": "refused", "error": "exists"})
    out = _drive_add(tmp_path, snap, [
        live_editor._set(account_id, value="team"), live_editor._set(max_jobs, value="1"),
        ["click", button], SETTLE, ["poll", refused], ["read", status], ["read", button],
        live_editor._set(account_id, value="another-team"), ["click", button], SETTLE, ["read", status],
    ], [{"status": 202, "body": {"id": "request-1"}}, {"status": 202, "body": {"id": "request-2"}}])
    refused_status, retry, queued = live_editor._reads(out)
    assert refused_status["text"] == "Could not apply: exists"
    assert not retry["disabled"] and "Queued" in queued["text"]
    assert [post["body"]["account"] for post in live_editor._posts(out)] == ["team", "another-team"]


@needs_node
def test_add_account_server_and_client_show_only_postable_device_names_with_notice(tmp_path, base):
    snap = _add_snapshot(base)
    snap["slots"]["devices"].append(_device("[redacted]", ["claude"]))
    server = _inner(accounts.main(snap), "mc-accounts")
    client = _script(tmp_path / "markup", snap, "accounts", ["mc-accounts"])["mc-accounts"]
    assert client == server
    for html in (server, client):
        assert re.findall(r'type="checkbox" data-device="([^"]+)" checked=""', html) == ["box", "mac"]
        assert "Some device names are unavailable here." in html
    out = _drive_add(tmp_path / "request", snap, [
        live_editor._set(_add_ctl(**{"data-field": "id"}), value="team"),
        live_editor._set(_add_ctl(**{"data-field": "max_jobs"}), value="2"),
        ["click", _add_ctl(**{"data-op": "add"})], SETTLE,
    ], [{"status": 202, "body": {"id": "request"}}])
    assert live_editor._posts(out)[0]["body"]["signed_in_on"] == ["box", "mac"]


@needs_node
@pytest.mark.parametrize("result", ["failed", "expired"])
def test_sign_in_everywhere_continues_after_terminal_failure(tmp_path, base, result):
    snap = _signin_snapshot(base)
    snap["accounts"][0]["signed_in_on"][2]["status"] = "signed-out"
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], legacy.TICK, ["snap", "terminal"],
        legacy.TICK, ["snap", "advanced"],
    ], [
        _signin_start("pc-id"), _signin_start("mac-id"),
        _signin_view("pc-id", result=result), _signin_view("mac-id"),
        _signin_start("box-id"), _signin_view("mac-id"),
    ])
    assert f"pc: sign-in {result}" in legacy._snap(out, "terminal")
    assert "box: accepted" in legacy._snap(out, "advanced")
    assert _signin_posts(out) == [{"account": "team", "device": dev} for dev in ("pc", "mac", "box")]


@needs_node
@pytest.mark.parametrize("refusal_before_cancel", [True, False])
def test_sign_in_everywhere_cancel_stops_queued_but_keeps_attempt_cancel(tmp_path, base, refusal_before_cancel):
    snap = _signin_snapshot(base)
    snap["accounts"][0]["signed_in_on"][2]["status"] = "signed-out"
    snap["accounts"][0]["signed_in_on"].append({"device": "mini", "status": "signed-out", "signin_supported": True})
    snap["slots"]["devices"].append(_device("mini", ["claude"], probe={"answered": False, "tried_at": 1800000000}))
    later = copy.deepcopy(snap)
    later["slots"]["devices"][-1]["probe"]["answered"] = True
    later["generated_at_epoch"] += 1
    stop = {"attr": {"data-op": "signin-walk-cancel"}}
    cancel_mac = {"attr": {"data-op": "signin-cancel"}, "within": {"attr": {"data-signin": "mac"}}}
    refusal = ("POST", "/api/accounts/signin", 409, {"error": "too-many"})
    replies = [refusal if refusal_before_cancel else _signin_start("pc-id"), _signin_start("mac-id"),
               _signin_view("mac-id"), ("POST", "/api/accounts/signin/cancel", 202, {}),
               _signin_view("mac-id", result="cancelled")]
    if not refusal_before_cancel:
        replies.append(_signin_view("pc-id", result="refused", error="too-many"))
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], ["click", stop], ["snap", "stopped"], ["poll", later],
        legacy.TICK, ["click", cancel_mac], legacy.TICK, legacy.TICK, ["snap", "done"],
    ], replies)
    stopped = legacy._snap(out, "stopped")
    assert "box: not started" in stopped and "mini: not started" in stopped
    assert 'data-op="signin-cancel"' in _signin_row(stopped, "mac")
    done = legacy._snap(out, "done")
    assert "box: not started" in done and "mini: not started" in done
    assert ("pc: not started" if refusal_before_cancel else "pc: sign-in refused: too-many") in done
    assert _signin_posts(out) == [{"account": "team", "device": dev} for dev in ("pc", "mac")]
    assert [body for method, path, body in legacy._requests(out)
            if method == "POST" and path == "/api/accounts/signin/cancel"] == [{"id": "mac-id"}]


@needs_node
def test_sign_in_everywhere_cancel_keeps_later_device_statuses_live(tmp_path, base):
    snap = _signin_snapshot(base)
    snap["accounts"][0]["signed_in_on"].append({"device": "queued", "status": "signed-out", "signin_supported": True})
    snap["slots"]["devices"].append(_device("queued", ["claude"]))
    later = copy.deepcopy(snap)
    entries = later["accounts"][0]["signed_in_on"]
    entries[2]["status"] = "signed-out"
    entries[3]["signin_supported"] = True
    entries.append({"device": "new", "status": "signed-out", "signin_supported": True})
    later["slots"]["devices"].append(_device("new", ["claude"], probe={"answered": False, "tried_at": 1800000000}))
    later["generated_at_epoch"] += 1
    complete = copy.deepcopy(later)
    complete["slots"]["devices"][2]["probe"] = {"answered": False, "tried_at": 1800000000}
    complete["generated_at_epoch"] += 1
    recovered = copy.deepcopy(complete)
    recovered["slots"]["devices"][2]["probe"]["answered"] = True
    recovered["slots"]["devices"][-1]["probe"]["answered"] = True
    recovered["accounts"][0]["signed_in_on"][2]["status"] = "ok"
    recovered["accounts"][0]["signed_in_on"].append({"device": "post-done", "status": "signed-out", "signin_supported": True})
    recovered["slots"]["devices"].append(_device("post-done", ["claude"]))
    recovered["generated_at_epoch"] += 1
    out = _drive_signin(tmp_path, snap, [
        ["click", _signin_button()], ["click", {"attr": {"data-op": "signin-walk-cancel"}}],
        ["snap", "stopped"], ["poll", later], ["snap", "later"],
        legacy.TICK, ["poll", complete], ["snap", "complete"],
        ["poll", recovered], legacy.TICK, ["snap", "recovered"],
    ], [_signin_start("pc-id"), _signin_start("mac-id"),
        _signin_view("pc-id", result="ok"), _signin_view("mac-id", result="ok")])
    for stage in ("stopped", "later", "complete", "recovered"):
        assert "queued: not started" in _signin_row(legacy._snap(out, stage), "queued")
    for stage, box, new in (("later", "signed out", "out of reach"),
                            ("complete", "out of reach", "out of reach"),
                            ("recovered", "signed in", "signed out")):
        panel = legacy._snap(out, stage)
        assert f"box: {box}" in _signin_row(panel, "box")
        assert "runner: signed out" in _signin_row(panel, "runner")
        assert f"new: {new}" in _signin_row(panel, "new")
    assert "sign-in ok" in _signin_row(legacy._snap(out, "complete"), "pc")
    assert "sign-in ok" in _signin_row(legacy._snap(out, "complete"), "mac")
    assert "post-done: signed out" in _signin_row(legacy._snap(out, "recovered"), "post-done")
    assert _signin_posts(out) == [{"account": "team", "device": dev} for dev in ("pc", "mac")]


def _add_signin_snapshot(base):
    snap = _add_snapshot(base)
    snap["slots"]["devices"].extend(_device(name, ["claude"]) for name in ("ok", "unsupported", "down", "omit"))
    snap["slots"]["devices"][-2]["probe"] = {"answered": False, "tried_at": 1800000000}
    return snap


def _add_signin_steps():
    return [
        live_editor._set(_add_ctl(**{"data-field": "id"}), value="team"),
        live_editor._set(_add_ctl(**{"data-field": "max_jobs"}), value="3"),
        live_editor._set(_add_ctl(**{"data-device": "omit"}), checked=False),
        ["click", _add_ctl(**{"data-op": "add"})],
    ]


def _added_signin_snapshot(snap):
    return _with(snap, accounts=[{"id": "team", "harness": "claude", "signed_in_on": [
        {"device": "box", "signin_supported": True},
        {"device": "mac", "status": "signed-out", "signin_supported": True},
        {"device": "ok", "status": "ok", "signin_supported": True},
        {"device": "unsupported", "status": "signed-out", "signin_supported": False},
        {"device": "down", "status": "signed-out", "signin_supported": True},
        {"device": "omit", "status": "signed-out", "signin_supported": True},
    ]}])


@needs_node
@pytest.mark.parametrize("receipt_first", [True, False])
def test_add_and_sign_in_everywhere_waits_for_own_receipt_and_declared_devices(tmp_path, base, receipt_first):
    snap = _add_signin_snapshot(base)
    added = _added_signin_snapshot(snap)
    receipt = {"id": "add-request", "target": "account", "field": "add", "account": "team", "result": "applied"}
    wrong_receipt = dict(receipt, id="different-request")
    partial = copy.deepcopy(added)
    partial["accounts"][0]["signed_in_on"].pop(4)
    partial = live_editor._with_results(partial, receipt, at=snap["generated_at_epoch"] + 10)
    first = live_editor._with_results(snap, receipt) if receipt_first else live_editor._with_results(added, wrong_receipt)
    final = live_editor._with_results(added, at=snap["generated_at_epoch"] + 15)
    repeated = live_editor._with_results(final, receipt)
    recovered = copy.deepcopy(repeated)
    recovered["slots"]["devices"][-2]["probe"]["answered"] = True
    for entry in recovered["accounts"][0]["signed_in_on"][:2]:
        entry["status"] = "ok"
    recovered["generated_at_epoch"] += 1
    out = _drive_signin(tmp_path, snap, [
        *_add_signin_steps(), ["snap", "submitted"], ["poll", first], ["snap", "first"],
        ["poll", partial], ["snap", "partial"], ["poll", final], ["snap", "started"],
        legacy.TICK, ["poll", repeated], legacy.TICK, ["snap", "once"],
        ["poll", recovered], legacy.TICK, ["snap", "recovered"], ["click", _signin_button()],
    ], [("POST", "/api/settings", 202, {"id": "add-request"}), _signin_start("box-id"), _signin_start("mac-id"),
        _signin_view("box-id", result="ok"), _signin_view("mac-id", result="ok"),
        _signin_start("down-id"), _signin_start("omit-id")])
    assert "Add and sign in everywhere" in legacy._snap(out, "submitted")
    assert 'data-op="add" disabled=""' in legacy._snap(out, "partial")
    requests = legacy._requests(out)
    assert requests[0] == ("POST", "/api/settings", {"target": "account", "op": "add", "account": "team",
                            "harness": "claude", "max_jobs": 3, "signed_in_on": ["box", "mac", "ok", "unsupported", "down"]})
    for stage in ("submitted", "first", "partial"):
        assert "Sign in everywhere: team" not in legacy._snap(out, stage)
    started = legacy._snap(out, "started")
    assert "Sign in everywhere: team" in started
    assert all(word in started for word in ("box: accepted", "mac: accepted", "ok: signed in", "down: out of reach"))
    assert 'data-signin="omit"' not in started
    assert "box: sign-in ok" in legacy._snap(out, "once")
    before_manual = out["steps"][:next(i for i, step in enumerate(out["steps"]) if step.get("snap") == "recovered")]
    assert [step["body"]["device"] for step in before_manual if step.get("url") == "/api/accounts/signin"] == ["box", "mac"]
    assert _signin_posts(out) == [{"account": "team", "device": dev} for dev in ("box", "mac", "down", "omit")]


@needs_node
@pytest.mark.parametrize("result,relay", [("applied", False), ("refused", True), ("failed", True)])
def test_add_signin_does_not_walk_when_no_relay_or_add_not_applied(tmp_path, base, result, relay):
    snap = _add_signin_snapshot(base)
    added = live_editor._with_results(_added_signin_snapshot(snap), {
        "id": "add-request", "target": "account", "field": "add", "account": "team", "result": result,
    })
    out = _drive_signin(tmp_path, snap, [
        *_add_signin_steps(), ["snap", "submitted"], ["poll", added], legacy.TICK,
    ], [("POST", "/api/settings", 202, {"id": "add-request"})], relay=relay)
    expected = "Add and sign in everywhere" if relay else "Add account"
    assert expected in legacy._snap(out, "submitted")
    assert "Sign in everywhere: team" not in out["html"]["mc-accounts"]
    assert not _signin_posts(out)


@needs_node
def test_add_signin_starts_unchecked_device_without_manual_signin_button(tmp_path, base):
    snap = _add_snapshot(base)
    added = _with(snap, accounts=[{"id": "team", "harness": "claude", "signed_in_on": [
        {"device": "box", "signin_supported": True},
        {"device": "mac", "status": "ok", "signin_supported": True},
    ]}])
    applied = live_editor._with_results(added, {
        "id": "add-request", "target": "account", "field": "add", "account": "team", "result": "applied",
    })
    out = _drive_signin(tmp_path, snap, [
        live_editor._set(_add_ctl(**{"data-field": "id"}), value="team"),
        live_editor._set(_add_ctl(**{"data-field": "max_jobs"}), value="3"),
        ["click", _add_ctl(**{"data-op": "add"})], ["poll", applied],
    ], [("POST", "/api/settings", 202, {"id": "add-request"}), _signin_start("box-id")])
    html = out["html"]["mc-accounts"]
    assert 'data-op="signin-everywhere"' not in html
    assert "box: accepted" in html and "mac: signed in" in html
    assert _signin_posts(out) == [{"account": "team", "device": "box"}]


@needs_node
@pytest.mark.parametrize("has_devices", [True, False], ids=["all-unchecked", "no-devices"])
def test_add_signin_without_selected_devices_creates_no_walk(tmp_path, base, has_devices):
    snap = _add_snapshot(base)
    if not has_devices:
        snap["slots"]["devices"] = [dev for dev in snap["slots"]["devices"] if "claude" not in dev["harnesses"]]
    receipt = {"id": "add-request", "target": "account", "field": "add", "account": "team", "result": "applied"}
    applied = live_editor._with_results(snap, receipt)
    added = _with(applied, generated_at_epoch=applied["generated_at_epoch"] + 1, accounts=[
        {"id": "team", "harness": "claude", "signed_in_on": []},
    ])
    followup = _with(added, generated_at_epoch=added["generated_at_epoch"] + 1)
    button = _add_ctl(**{"data-op": "add"})
    out = _drive_signin(tmp_path, snap, [
        live_editor._set(_add_ctl(**{"data-field": "id"}), value="team"),
        live_editor._set(_add_ctl(**{"data-field": "max_jobs"}), value="3"),
        *([live_editor._set(_add_ctl(**{"data-device": dev}), checked=False) for dev in ("box", "mac")]
          if has_devices else []),
        ["click", button], ["snap", "queued"], ["poll", applied], ["snap", "applied"],
        ["poll", added], legacy.TICK, ["snap", "added"],
        ["poll", followup], legacy.TICK, ["snap", "followup"],
    ], [("POST", "/api/settings", 202, {"id": "add-request"})])
    assert legacy._requests(out) == [("POST", "/api/settings", {
        "target": "account", "op": "add", "account": "team", "harness": "claude", "max_jobs": 3,
        "signed_in_on": [],
    })]
    assert 'data-op="add" disabled=""' in legacy._snap(out, "queued")
    for stage in ("added", "followup"):
        panel = legacy._snap(out, stage)
        assert 'data-account="team"' in panel
        assert "Sign in everywhere: team" not in panel
    for stage in ("applied", "added", "followup"):
        panel = legacy._snap(out, stage)
        assert 'data-op="add" disabled=""' not in panel
        assert ">Saved</" in panel


@needs_node
def test_legacy_omitted_gemini_appears_in_add_and_clamping_steppers_work(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    live_v22 = {
        "claude": {"difficulty": "any", "build": 95, "review": 10},
        "codex": {"difficulty": "any", "build": 3, "review": 90},
        "cursor": {"difficulty": "any", "build": 2},
        "gemini": {"difficulty": "hard"},
    }
    assert live_editor._save(db, yml, "req-v22", live_v22, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    out = _drive_mix(tmp_path / "node", snapshot, [
        ["grab", "routing"],
        ["click", {"attr": {"aria-label": "5 fewer in 100 for cursor build"}}],
        ["grab", "routing"],
        ["click", _add_btn("build", "gemini")],
        ["click", {"attr": {"aria-label": "5 more in 100 for gemini build"}}],
        ["grab", "routing"],
        SAVE_MIX, SETTLE,
    ])
    initial, clamped, with_gemini = _grabs(out)
    init_rows = _parse_routing_detail(initial)["rows"]
    assert [r["harness"] for r in init_rows] == ["claude", "codex", "cursor"]
    assert list(_add_group(initial)["buttons"]) == ["gemini"]
    _assert_balanced_draft(clamped, "build", [("claude", 97), ("codex", 3), ("cursor", 0)])
    _assert_balanced_draft(with_gemini, "build", [("claude", 92), ("codex", 3), ("cursor", 0), ("gemini", 5)])
    (post,) = live_editor._posts(out)
    assert post["body"]["value"]["gemini"]["build"] == 5
    assert [c["harness"] for c in post["body"]["pools"]["build"]] == ["claude", "codex", "cursor", "gemini"]
    assert _apply(db, yml, post["body"]).result == "applied"


@needs_node
def test_remove_harness_auto_rebalances_and_disables_last_row(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    assert live_editor._save(db, yml, "req-1", live_editor.OVERRIDE, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    remove_gemini = {"attr": {"data-ctl": "remove", "data-role": "build", "data-harness": "gemini"}}
    remove_codex = {"attr": {"data-ctl": "remove", "data-role": "build", "data-harness": "codex"}}
    remove_claude = {"attr": {"data-ctl": "remove", "data-role": "build", "data-harness": "claude"}}
    out = _drive_mix(tmp_path / "node", snapshot, [
        ["click", remove_gemini], ["grab", "routing"],
        ["click", remove_codex], ["read", remove_claude], ["grab", "routing"],
        SAVE_MIX, SETTLE,
    ])
    after_one, after_two = _grabs(out)
    _assert_balanced_draft(after_one, "build", [("claude", 75), ("codex", 25)])
    assert "gemini" in _add_group(after_one)["buttons"]
    _assert_balanced_draft(after_two, "build", [("claude", 100)])
    (claude_remove_btn,) = live_editor._reads(out)
    assert claude_remove_btn["disabled"] is True
    (post,) = live_editor._posts(out)
    assert [c["harness"] for c in post["body"]["pools"]["build"]] == ["claude"]
    assert post["body"]["value"]["claude"]["build"] == 100
    assert "gemini" not in post["body"]["value"] or "build" not in post["body"]["value"]["gemini"]
    assert _apply(db, yml, post["body"]).result == "applied"


@needs_node
def test_direct_share_input_validates_total_100_and_saves_plan_split(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    assert live_editor._save(db, yml, "req-1", live_editor.OVERRIDE, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    claude_plan = {"attr": {"data-field": "share", "data-role": "plan", "data-harness": "claude"}}
    codex_plan = {"attr": {"data-field": "share", "data-role": "plan", "data-harness": "codex"}}
    out = _drive_mix(tmp_path / "node", snapshot, [
        _ordered_role("plan"),
        ["type", {"pick": claude_plan, "value": "80"}],
        ["read", live_editor.SAVE], ["grab", "routing"],
        ["type", {"pick": codex_plan, "value": "20"}],
        ["read", live_editor.SAVE], ["grab", "routing"],
        SAVE_MIX, SETTLE,
    ])
    bad_save, ok_save = live_editor._reads(out)
    bad_html, ok_html = _grabs(out)
    assert bad_save["disabled"] is True
    assert 'data-rt-total="invalid"' in bad_html and "Total: 80% — must equal 100% to save" in _text(bad_html)
    assert ok_save["disabled"] is False
    assert 'data-rt-total="invalid"' not in ok_html
    _assert_balanced_draft(ok_html, "plan", [("claude", 80), ("codex", 20), ("gemini", 0)])
    (post,) = live_editor._posts(out)
    assert post["body"]["value"]["claude"]["plan"] == 80
    assert post["body"]["value"]["codex"]["plan"] == 20
    assert _apply(db, yml, post["body"]).result == "applied"


@needs_node
def test_catalog_model_removal_blocks_in_use_and_removes_unused(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    routing_settings.add_model(db, "claude", "claude-unused-test")
    snapshot = live_editor.routing_snapshot(db, log, yml)
    in_use_btn = {"attr": {"data-op": "remove-model", "data-harness": "claude", "data-model": "claude-opus-5-6"}}
    unused_btn = {"attr": {"data-op": "remove-model", "data-harness": "claude", "data-model": "claude-unused-test"}}
    applied = live_editor._with_results(snapshot, live_editor._result_row(
        "remove-req", op="remove-model", previous="defaults", new="defaults"))
    out = _drive_mix(tmp_path / "node", snapshot, [
        ["read", in_use_btn], ["read", unused_btn],
        ["click", unused_btn], SETTLE,
        ["poll", applied], READ_SLUG,
    ], replies=[{"status": 202, "body": {"id": "remove-req"}}])
    in_use_read, unused_read, slug_status = live_editor._reads(out)
    assert in_use_read["disabled"] is True
    assert unused_read["disabled"] is False
    assert live_editor._posts(out) == [{
        "url": "/api/settings", "method": "POST", "csrf": SIGNED_IN["csrf"],
        "body": {"target": "routing", "op": "remove-model", "harness": "claude", "model": "claude-unused-test"},
    }]
    assert slug_status["text"] == "applied: claude-unused-test removed from claude"


MIX_NAME = {"attr": {"data-field": "mix-name"}}
MIX_NAME_HINT = {"cls": "mc-a-rt-hint"}
MIX_LINE = re.compile(r'<p class="mc-a-rt-mix">(.*?)</p>', flags=re.S)
SAVED_AT = 1796479320
NAME_SHARES = {"codex": {"difficulty": "any", "build": 100}, "claude": {"difficulty": "any", "review": 100}}
NAME_POOLS = {"plan": [{"harness": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
                       {"harness": "codex", "model": "gpt-6.2-astra", "effort": "low"}]}


def _type_name(value):
    return ["type", {"pick": MIX_NAME, "value": value}]


def _named_snapshot(base, name="Monday mix", *, version=7):
    snapshot = _ordered_catalog_snapshot(base, version=version)
    snapshot["routing_editor"].update(name=name, shares=NAME_SHARES)
    snapshot["mix"].update(name=name, saved_at=SAVED_AT)
    return snapshot


def _mix_line(html):
    return unescape(MIX_LINE.search(html).group(1))


def _apply_post(db, log, yml, body):
    request = settings_apply.parse_request(json.dumps({
        **body, "id": "req-2", "actor": "max", "requested_at": "2027-01-15T08:00:00Z",
    }).encode(), "req-2")
    assert isinstance(request, settings_apply.RoutingRequest)
    outcome = live_editor._save(db, yml, request.id, {"shares": request.value, **request.mix}, expect=request.expect)
    assert outcome.result == "applied"
    return live_editor.routing_snapshot(db, log, yml)["routing_editor"]


@needs_node
@pytest.mark.parametrize("case", ["explicit-shares", "default-shares", "cleared"])
def test_mix_name_save_bodies(tmp_path, case):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    saved = {
        "explicit-shares": {"shares": live_editor.OVERRIDE},
        "default-shares": {"shares": None, "pools": NAME_POOLS},
        "cleared": {"shares": live_editor.OVERRIDE, "pools": NAME_POOLS, "name": "Monday mix"},
    }[case]
    assert live_editor._save(db, yml, "req-1", saved, expect=None).result == "applied"
    snapshot = live_editor.routing_snapshot(db, log, yml)
    out = _drive_mix(tmp_path / "node", snapshot, [
        _type_name("" if case == "cleared" else "  canary  "), SAVE_MIX, SETTLE,
    ])
    (post,) = live_editor._posts(out)
    body = post["body"]
    expected = {"target": "routing", "op": "save", "expect": 1}
    if case == "explicit-shares":
        expected.update(value=live_editor.OVERRIDE, pools={}, name="canary")
    elif case == "default-shares":
        expected.update(value=None, pools=NAME_POOLS, name="canary")
    else:
        expected.update(value=None, pools=NAME_POOLS)
    assert body == expected
    before = snapshot["routing_editor"]
    after = _apply_post(db, log, yml, body)
    assert (after["version"], after["pools"], after["name"]) == (
        2, saved.get("pools", {}), None if case == "cleared" else "canary")
    assert after["rows"] == before["rows"]
    assert after.get("shares_defaults", False) is before.get("shares_defaults", False)


def _stored_mix_and_picks(db, config):
    with contextlib.closing(sqlite3.connect(db)) as conn:
        saved = routing_settings.live_override(conn)
        routing = routing_settings.live_routing(conn, config)
    picks = _router_picks(replace(ticket(factory_config=ROUTED), routing_snapshot=routing), frozenset())
    return saved.settings, saved.pools, (picks.builder.harness, picks.planner.harness)


@needs_node
def test_mix_rename_keeps_the_saved_shares_and_dispatch_picks(tmp_path):
    db, log = live_editor.seeded(tmp_path / "db")
    yml = live_editor._yml(tmp_path)
    config = live_editor._config(yml)
    assert live_editor._save(db, yml, "req-1", {"shares": NAME_SHARES, "name": "Canary"}, expect=None).result == "applied"
    before = _stored_mix_and_picks(db, config)
    out = _drive_mix(tmp_path / "node", live_editor.routing_snapshot(db, log, yml), [
        ["append", {"pick": MIX_NAME, "value": " 2"}], SAVE_MIX, SETTLE,
    ])
    (post,) = live_editor._posts(out)
    assert post["body"] == {"target": "routing", "op": "save", "expect": 1, "value": NAME_SHARES, "pools": {},
                            "name": "Canary 2"}
    assert _apply_post(db, log, yml, post["body"])["name"] == "Canary 2"
    assert _stored_mix_and_picks(db, config) == before


@needs_node
def test_mix_name_keeps_each_typed_character_across_input_events_and_polls(tmp_path, base):
    snapshot = _named_snapshot(base, "Canary")
    newer = copy.deepcopy(snapshot)
    newer["generated_at_epoch"] += 5
    out = _drive_mix(tmp_path, snapshot, [
        ["append", {"pick": MIX_NAME, "value": " "}], ["read", MIX_NAME], ["poll", newer], ["read", MIX_NAME],
        ["append", {"pick": MIX_NAME, "value": "2"}], SAVE_MIX, SETTLE,
    ])
    spaced, polled = live_editor._reads(out)
    assert spaced["value"] == polled["value"] == "Canary "
    (post,) = live_editor._posts(out)
    assert post["body"]["name"] == "Canary 2"


@needs_node
def test_mix_untouched_saved_name_keeps_its_whitespace_on_a_pool_save(tmp_path, base):
    out = _drive_mix(tmp_path, _named_snapshot(base, " Monday "), [
        ["read", MIX_NAME], ["read", live_editor.SAVE],
        _ordered_role("plan"), ["click", _ordered_ctl("plan", "claude", **{"data-move": "up"})], SAVE_MIX, SETTLE,
    ])
    seeded, clean = live_editor._reads(out)
    assert (seeded["value"], clean["disabled"]) == (" Monday ", True)
    (post,) = live_editor._posts(out)
    assert post["body"]["name"] == " Monday "


@needs_node
def test_mix_name_seeded_from_saved_name_and_discard_restores_it(tmp_path, base):
    out = _drive_mix(tmp_path, _named_snapshot(base), [
        ["read", MIX_NAME], ["read", live_editor.SAVE],
        _type_name("Tuesday mix"), ["read", MIX_NAME], ["read", live_editor.SAVE],
        ["click", live_editor.DISCARD], ["read", MIX_NAME], ["read", live_editor.SAVE],
    ])
    seeded, clean, typed, typed_save, restored, discarded = live_editor._reads(out)
    assert (seeded["value"], clean["disabled"]) == ("Monday mix", True)
    assert (typed["value"], typed_save["disabled"]) == ("Tuesday mix", False)
    assert (restored["value"], discarded["disabled"]) == ("Monday mix", True)
    assert not live_editor._posts(out)


@needs_node
@pytest.mark.parametrize("version", [None, 7], ids=["tracked-defaults", "saved-default-shares"])
def test_mix_name_only_change_on_defaults_keeps_save_disabled_with_hint(tmp_path, base, version):
    snapshot = _ordered_catalog_snapshot(base, version=version)
    if version is not None:
        snapshot["routing_editor"]["shares_defaults"] = True
    out = _drive_mix(tmp_path, snapshot, [
        ["exists", MIX_NAME_HINT], _type_name("canary"), ["read", live_editor.SAVE], ["read", MIX_NAME_HINT],
        SAVE_MIX, SETTLE, READ_STATUS,
    ])
    assert live_editor._exists(out) == [False]
    save, hint, status = live_editor._reads(out)
    assert save["disabled"]
    assert hint["text"] == "Change a share or pool to save a named mix"
    assert status["text"] == ""
    assert not live_editor._posts(out)


@needs_node
@pytest.mark.parametrize(("name", "version", "shown"), [
    ("canary", 7, "mix version 7 · “canary” · saved 2026-12-05 14:02 UTC"),
    ('<b>&"x"</b>', 7, 'mix version 7 · “<b>&"x"</b>” · saved 2026-12-05 14:02 UTC'),
    ("canary", None, "tracked defaults · saved 2026-12-05 14:02 UTC"),
], ids=["plain", "markup", "tracked-defaults"])
@pytest.mark.parametrize("saved_at", [SAVED_AT, None], ids=["saved-at", "no-save-time"])
def test_mix_name_shows_beside_version_in_ssr_and_js(tmp_path, base, name, version, shown, saved_at):
    snapshot = _named_snapshot(base, name, version=version)
    snapshot["mix"]["saved_at"] = saved_at
    if saved_at is None:
        shown = shown.replace(" · saved 2026-12-05 14:02 UTC",
                              " · save time unavailable" if version is not None else " · not saved yet")
    server = MIX_LINE.search(_inner(accounts.main(snapshot), "routing")).group(1)
    out = _drive_mix(tmp_path, snapshot, [["grab", "routing"]])
    client = MIX_LINE.search(next(step["grab"] for step in out["steps"] if "grab" in step)).group(1)
    assert unescape(server) == unescape(client) == shown
    assert "<b>" not in server and "<b>" not in client
    if "<" in name:
        assert "&lt;b&gt;" in server


@needs_node
def test_mix_reset_clears_name_input_and_mix_line(tmp_path, base):
    snapshot = _named_snapshot(base, "canary")
    defaults = copy.deepcopy(snapshot)
    defaults["routing_editor"].update(version=None, name=None)
    defaults["mix"].update(version=None, name=None)
    defaults = live_editor._with_results(defaults, live_editor._result_row(
        "mix-request", op="reset", previous="v7", new="defaults"))
    out = _drive_mix(tmp_path, snapshot, [
        ["read", MIX_NAME], ["grab", "routing"],
        ["click", live_editor.RESET], ["click", live_editor.CONFIRM_RESET], SETTLE,
        ["poll", defaults], READ_STATUS, ["read", MIX_NAME], ["read", live_editor.SAVE], ["grab", "routing"],
    ])
    (post,) = live_editor._posts(out)
    assert post["body"] == {"target": "routing", "op": "reset", "expect": 7}
    before, status, after, save = live_editor._reads(out)
    assert before["value"] == "canary"
    assert status["text"] == "applied: tracked defaults"
    assert after["value"] == "" and save["disabled"]
    named, reset = [_mix_line(step["grab"]) for step in out["steps"] if "grab" in step]
    assert "“canary”" in named
    assert reset == "tracked defaults · saved 2026-12-05 14:02 UTC"


@needs_node
@pytest.mark.parametrize("path", ["http", "apply"])
@pytest.mark.parametrize(("code", "sentence"), [
    ("bad-name", "a mix name must be text of at most 120 characters without control characters"),
    ("bad-effort", "an effort must be low, medium, high, xhigh or max"),
    ("duplicate-harness", "a role pool lists a harness more than once"),
])
def test_mix_name_reason_sentences(tmp_path, base, path, code, sentence):
    snapshot = _named_snapshot(base)
    if path == "http":
        actions, replies, prefix = [], [{"status": 400, "body": {"error": code}}], "error: "
    else:
        refused = live_editor._with_results(snapshot, live_editor._result_row(
            "mix-request", result="refused", previous="v7", new=None, error=code))
        actions, replies, prefix = [["poll", refused]], [QUEUED_REPLY], "refused: "
    out = _drive_mix(tmp_path, snapshot, [_type_name("canary"), SAVE_MIX, SETTLE, *actions, READ_STATUS],
                     replies=replies)
    assert len(live_editor._posts(out)) == 1
    (status,) = live_editor._reads(out)
    assert status["text"] == prefix + sentence
    assert code not in status["text"]


@needs_node
def test_mix_name_keeps_focus_value_and_caret_across_polls(tmp_path, base):
    snapshot = _named_snapshot(base, "")
    newer = copy.deepcopy(snapshot)
    newer["generated_at_epoch"] += 5
    harness = legacy._editor_harness(SIGNED_IN, [])
    harness = ("let slugNode = null;\n" + harness.replace(*legacy.DETACH_BLURS).replace(*legacy.FOCUS_MOVES_CARET)
               .replace(legacy.ACT_KEY, TYPE_ACTION + CARET_ACTIONS + legacy.ACT_KEY))
    out = run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"], snapshot, "accounts", ["routing"], [
        _type_name("canary"), ["select", {"pick": MIX_NAME, "start": 2, "end": 5}], ["caret", None],
        ["poll", newer], ["caret", None],
    ])
    kept = {"active": True, "connected": True, "value": "canary", "selection": [2, 5]}
    assert [step["caret"] for step in out["steps"] if "caret" in step] == [kept, kept]


def _drive_qa_mix(tmp_path, base, actions, **kwargs):
    return _drive_qa_fixture(tmp_path, base, actions, stub=QA_MIX_STUB, **kwargs)


def _mix_lines(out):
    return [_mix_line(step["grab"]) for step in out["steps"] if "grab" in step]


GRAB_ROUTING = ["grab", "routing"]
LANE_APPLY = [LANE_POLL, LANE_POLL]


@needs_node
def test_qa_mix_fixture_names_renames_clears_and_resets_a_mix(tmp_path, base):
    out = _drive_qa_mix(tmp_path, base, [
        _type_name("QA mix"), ["read", live_editor.SAVE], ["read", MIX_NAME_HINT],
        ["click", MORE_CODEX], ["exists", MIX_NAME_HINT], SAVE_MIX, *LANE_APPLY, READ_STATUS, ["read", MIX_NAME],
        GRAB_ROUTING,
        ["append", {"pick": MIX_NAME, "value": " "}], LANE_POLL, ["append", {"pick": MIX_NAME, "value": "2"}],
        SAVE_MIX, *LANE_APPLY, READ_STATUS, GRAB_ROUTING,
        _type_name(""), SAVE_MIX, *LANE_APPLY, READ_STATUS, ["read", MIX_NAME], GRAB_ROUTING,
        ["click", live_editor.RESET], ["click", live_editor.CONFIRM_RESET], *LANE_APPLY, READ_STATUS,
        ["read", MIX_NAME], ["read", live_editor.SAVE], GRAB_ROUTING, ["posts", None],
    ])
    gated, hint, first, named, renamed, cleared, cleared_input, reset, reset_input, reset_save = live_editor._reads(out)
    assert gated["disabled"] and hint["text"] == "Change a share or pool to save a named mix"
    assert live_editor._exists(out) == [False]
    assert (first["text"], named["value"]) == ("applied: saved version 7", "QA mix")
    assert renamed["text"] == "applied: saved version 8"
    assert (cleared["text"], cleared_input["value"]) == ("applied: saved version 9", "")
    assert (reset["text"], reset_input["value"], reset_save["disabled"]) == ("applied: tracked defaults", "", True)
    lines = _mix_lines(out)
    assert [line.split(" · saved ")[0] for line in lines] == [
        "mix version 7 · “QA mix”", "mix version 8 · “QA mix 2”", "mix version 9", "tracked defaults"]
    save, rename, clear, reset_post = next(step["posts"] for step in out["steps"] if "posts" in step)
    assert (save["name"], save["expect"]) == ("QA mix", None)
    assert rename == {"target": "routing", "op": "save", "expect": 7, "value": save["value"], "pools": {},
                      "name": "QA mix 2"}
    assert clear == {"target": "routing", "op": "save", "expect": 8, "value": save["value"], "pools": {}}
    assert reset_post == {"target": "routing", "op": "reset", "expect": 9}


@needs_node
@pytest.mark.parametrize("path", ["http", "apply"])
@pytest.mark.parametrize(("code", "sentence"), [
    ("bad-name", "a mix name must be text of at most 120 characters without control characters"),
    ("bad-effort", "an effort must be low, medium, high, xhigh or max"),
    ("duplicate-harness", "a role pool lists a harness more than once"),
])
def test_qa_mix_fixture_names_reach_each_refusal(tmp_path, base, path, code, sentence):
    out = _drive_qa_mix(tmp_path, base, [
        ["click", MORE_CODEX], _type_name(f"qa-{code}-{path}"), SAVE_MIX, *LANE_APPLY, READ_STATUS,
    ])
    (status,) = live_editor._reads(out)
    assert status["text"] == ("error: " if path == "http" else "refused: ") + sentence


@needs_node
def test_qa_mix_fixture_bump_rebuilds_the_panel_and_keeps_the_name_caret(tmp_path, base):
    out = _drive_qa_mix(tmp_path, base, [
        _type_name("canary"), ["select", {"pick": MIX_NAME, "start": 2, "end": 5}], ["exists", MIX_NAME_HINT],
        ["caret", None], ["bump", None], LANE_POLL, ["caret", None],
    ], browser_focus=True)
    kept = {"active": True, "connected": True, "value": "canary", "selection": [2, 5]}
    assert [step["caret"] for step in out["steps"] if "caret" in step] == [kept, kept]


def _hidden_boxes(base, **box2):
    """An account signed in on pc, box and box2, where box (its primary login) and box2 are disabled."""
    def entry(device, **fields):
        return {"device": device, "status": "ok", "device_enabled": device == "pc", **fields}

    snap = _with(base, accounts=[{
        "id": "claude-b", "harness": "claude", "max_jobs": 2, "paused": True, "read_only": None,
        "signed_in_on": [entry("pc"), entry("box", primary=True), entry("box2")],
    }], slots={"devices": [
        _device("pc", ["claude"]), {**_device("box", ["claude"]), "enabled": False},
        {**_device("box2", ["claude"]), "enabled": False, **box2}, _device("mac", ["claude"]),
    ]})
    snap["running"] = []
    return snap


@needs_node
@pytest.mark.parametrize(("case", "names"), [
    ("idle", ["pc", "mac"]),
    ("held", ["pc", "box2", "mac"]),
    ("running", ["pc", "box2", "mac"]),
    ("re-enabled", ["pc", "box2", "mac"]),
])
def test_accounts_hide_a_disabled_device_unless_it_holds_work(tmp_path, base, case, names):
    snap = _hidden_boxes(base, **{"held": {"held": 1}, "re-enabled": {"enabled": True}}.get(case, {}))
    if case == "running":
        snap["running"] = [{**base["running"][0], "recipient": "claude", "device": "box2"}]
    if case == "re-enabled":
        snap["accounts"][0]["signed_in_on"][2]["device_enabled"] = True
    server = _inner(accounts.main(snap), "mc-accounts")
    assert _script(tmp_path, snap, "accounts", ["mc-accounts"])["mc-accounts"] == server
    assert [name for name, _ in _parse_account_squares(server, "claude-b")] == names
    assert re.findall(r'<input type="checkbox" data-device="([^"]+)"', server) == names
    assert ("box2 · off" in server) == (case in ("held", "running"))


@needs_node
def test_saving_devices_keeps_the_hidden_disabled_ones(tmp_path, base):
    row = {"attr": {"data-account": "claude-b"}}
    out = _drive_add(tmp_path, _hidden_boxes(base), [
        ["click", {"attr": {"data-op": "manage-account"}, "within": row}],
        ["grab", "mc-accounts"],
        ["click", {"attr": {"data-op": "set-devices"}, "within": row}],
        SETTLE,
    ], [{"status": 202, "body": {"id": "dev-1"}}])
    (drawer,) = [step["grab"] for step in out["steps"] if "grab" in step]
    assert re.findall(r'data-manage-device="([^"]+)"', drawer) == ["pc", "mac"]
    assert "Primary login on a turned-off device — cannot be removed here." in drawer
    assert not re.search(r"\bbox2?\b", drawer)
    (post,) = live_editor._posts(out)
    assert post["body"] == {"target": "account", "op": "set", "account": "claude-b", "field": "signed_in_on",
                            "expect": ["pc", "box", "box2"], "value": ["pc", "box", "box2"]}


@needs_node
def test_a_hidden_primary_login_still_blocks_removal_without_being_named(tmp_path, base):
    row = {"attr": {"data-account": "claude-b"}}
    remove = {"attr": {"data-op": "remove-account"}, "within": row}
    snap = _hidden_boxes(base)
    snap["accounts"][0]["signed_in_on"][0]["primary"] = True
    out = _drive_add(tmp_path, snap, [
        ["click", {"attr": {"data-op": "manage-account"}, "within": row}],
        ["grab", "mc-accounts"],
        ["read", remove],
        ["click", remove],
        SETTLE,
    ], [])
    (drawer,) = [step["grab"] for step in out["steps"] if "grab" in step]
    assert "Primary login on pc, a turned-off device — cannot be removed here." in drawer
    assert next(step["read"] for step in out["steps"] if "read" in step)["disabled"] is True
    assert live_editor._posts(out) == []
