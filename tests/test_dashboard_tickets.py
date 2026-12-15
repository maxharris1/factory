from __future__ import annotations

import ast
import copy
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tokenize
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_page import PAGES, render_page
from lib.dashboard_pages import backlog, mc_shell, tickets
from lib.dashboard_pages.common import px_job_strip, px_strip, ticket_page_href
from tests.test_dashboard import NOW, add_feeder_item, add_ticket, make_db
from tests.dashboard_test_support import POLL_HARNESS, _history, needs_node, run_harness, seeded as seed_db
from tests.test_dashboard_mc_shell import busy as mc_busy
from tests.test_dashboard_mc_shell import empty as mc_empty
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_static import _serve

seeded = mc_seeded
empty = mc_empty
busy = mc_busy

EXPECTED_COLUMNS = ("Ask", "Plan", "Build", "Review", "Ship", "Stopped")

FOCUS_HARNESS = POLL_HARNESS.replace(
    "    } else if (kind === 'focused') {",
    "    } else if (kind === 'focus-more') {\n"
    "      const more = find(body, n => n.attrs['data-more'] === arg);\n"
    "      if (!more || !more.children.length) throw new Error('no more drawer: ' + arg);\n"
    "      more.children[0].focus();\n"
    "    } else if (kind === 'focused-more') {\n"
    "      const node = document.activeElement;\n"
    "      steps.push({focusedMore: node && node.isConnected ? "
    "[node.tagName, node.parentNode && node.parentNode.attrs['data-more'], node.textContent] : 'BODY'});\n"
    "    } else if (kind === 'focused') {",
)


VIEW_HARNESS = POLL_HARNESS.replace(
    "eval(script);",
    "const seeded = JSON.parse(actionsText).find(([kind]) => kind === 'store');\n"
    "const stored = {};\n"
    "if (seeded && seeded[1] !== null) stored['mc-tickets-view'] = seeded[1];\n"
    "const saves = [];\n"
    "Node.prototype.blur = function () { if (document.activeElement === this) document.activeElement = null; };\n"
    "const search = ids['mc-tk-search'];\n"
    "if (search) search.value = '';\n"
    "let previousPanes = [];\n"
    "const broken = !!seeded && seeded[1] === '!throw';\n"
    "global.localStorage = {\n"
    "  getItem: k => { if (broken) throw new Error('denied'); return k in stored ? stored[k] : null; },\n"
    "  setItem: (k, v) => { if (broken) throw new Error('denied'); saves.push([k, String(v)]); stored[k] = String(v); }};\n"
    "eval(script);",
).replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'view') {\n"
    "      const views = ids['mc-tk-views'];\n"
    "      const panes = ids['mc-tk-body'].children;\n"
    "      steps.push({view: ids['mc-tk-body'].attrs['data-view'], fetches, saves: saves.slice(),\n"
    "        pressed: views.children.map(b => [b.attrs['data-tk-view'], b.attrs['aria-pressed']]),\n"
    "        searchValue: search && search.value,\n"
    "        samePanes: panes.length === previousPanes.length && panes.every((p, i) => p === previousPanes[i])});\n"
    "      previousPanes = panes.slice();\n"
    "    } else if (kind === 'poll') {",
)


def _overflow_snapshot(base: dict) -> dict:
    snap = copy.deepcopy(base)
    template = next(row for row in base["tickets"] if row["state"] == "building")
    snap["tickets"] = [
        dict(template, repo="maxharris1/cleffy", ticket_id=str(i), state="building",
             stuck=False, wait=None, state_age_seconds=100 * i, ci_wait=None)
        for i in range(1, 9)
    ]
    snap["tickets"].append(
        dict(template, repo="maxharris1/cleffy", ticket_id="99", state="review",
             stuck=False, wait=None, state_age_seconds=250,
             ci_wait={"reason": "ci-pending", "checks": ["pytest"], "waiting_seconds": 90})
    )
    snap["tickets"].append(
        dict(template, repo="maxharris1/cleffy", ticket_id="100", state="waiting-max",
             stuck=False, wait={"why": "question", "comment_id": None, "detail": None},
             waiting_on="maxharris1", state_age_seconds=45, ci_wait=None)
    )
    job = next(row for row in base["running"] if row["job_state"] == "running")
    snap["running"] = [
        dict(job, repo="maxharris1/cleffy", ticket_id="1", job_state="running",
             recipient="claude", elapsed_seconds=180),
        dict(job, repo="maxharris1/cleffy", ticket_id="2", job_state="stale",
             recipient="codex", elapsed_seconds=900),
    ]
    queued = base["queued"][0]
    snap["queued"] = [
        dict(queued, repo="maxharris1/cleffy", ticket_id="3", recipient="grok", age_seconds=120)
    ]
    return snap


def _strips_snapshot(base: dict) -> dict:
    snap = _overflow_snapshot(base)
    snap["tickets"].append(dict(snap["tickets"][0], ticket_id="101", stuck=True, state_age_seconds=9000))
    return snap


def _panel_body(html: str, *, include_tree: bool = False) -> str:
    match = re.search(
        r'<div class="mc-tk-body" id="mc-tk-body" data-view="board">(.*?)</div></section>',
        html,
        flags=re.S,
    )
    assert match, "tickets.html renders #mc-tk-body inside #mc-tk-open"
    body = match.group(1)
    return body if include_tree else body.removesuffix('<div id="mc-tt" data-pane="tree"></div>')


def _panel_views(html: str) -> str:
    match = re.search(
        r'<span class="mc-tk-views" id="mc-tk-views" role="group" aria-label="View">(.*?)</span>',
        html,
        flags=re.S,
    )
    assert match, "tickets.html renders #mc-tk-views inside #mc-tk-open heading"
    return match.group(1)


def _panel_count(html: str, ident: str = "mc-tk-count") -> str:
    match = re.search(rf'<span(?: class="[^"]*")? id="{re.escape(ident)}">([^<]*)</span>', html)
    assert match, f"tickets.html renders #{ident}"
    return match.group(1)


def _div_body(html: str, ident: str) -> str:
    match = re.search(
        rf'<div class="[^"]*" id="{re.escape(ident)}">(.*?)</div></section>',
        html,
        flags=re.S,
    )
    assert match, f"tickets.html renders #{ident}"
    return match.group(1)


_NESTED_RULE_AT = re.compile(r"^@(?:media|supports|container|layer|scope)\b", flags=re.I)
_KEYFRAMES_AT = re.compile(r"^@(?:-[a-z]+-)?keyframes\b", flags=re.I)


def _css_selectors(css: str) -> list[str]:
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    selectors: list[str] = []
    i, n = 0, len(stripped)
    while i < n:
        brace = stripped.find("{", i)
        if brace < 0:
            break
        prelude = stripped[i:brace].strip()
        depth, j = 1, brace + 1
        while j < n and depth:
            if stripped[j] == "{":
                depth += 1
            elif stripped[j] == "}":
                depth -= 1
            j += 1
        assert depth == 0, f"unbalanced CSS block for {prelude!r}"
        if ";" not in prelude and _NESTED_RULE_AT.match(prelude):
            selectors.extend(_css_selectors(stripped[brace + 1 : j - 1]))
        elif ";" not in prelude and _KEYFRAMES_AT.match(prelude):
            pass
        else:
            for part in prelude.split(","):
                part = part.strip()
                if part:
                    selectors.append(part)
        i = j
    return selectors


def test_view_model_maps_six_columns_and_card_statuses(seeded: dict) -> None:
    snap = _overflow_snapshot(seeded)
    view = tickets.view_model(snap)
    assert view.available is True
    assert view.open == 10
    assert tuple(col.name for col in view.columns) == EXPECTED_COLUMNS

    by_phase = {col.phase: col for col in view.columns}
    build = by_phase["Build"]
    assert build.count == 8
    assert len(build.shown) == 6
    assert len(build.more) == 2
    assert build.shown[0].tone == "warn" and build.shown[0].status == "codex · stale"
    assert build.shown[1].tone == "live" and build.shown[1].status == "claude · building"
    assert build.shown[2].tone == "muted" and build.shown[2].status == "queued · grok"

    ask = by_phase["Ask"]
    assert len(ask.shown) == 1
    assert ask.shown[0].status == "on you"
    assert ask.shown[0].tone == "warn"
    assert "maxharris1" not in ask.shown[0].label and "maxharris1" not in ask.shown[0].status

    review = by_phase["Review"]
    assert len(review.shown) == 1
    assert review.shown[0].status == "waiting on CI"
    assert review.shown[0].tone == "warn"


def test_server_renders_board_columns_overflow_and_unavailable(seeded: dict, empty: dict) -> None:
    snap = _overflow_snapshot(seeded)
    html = render_pages(snap)["tickets.html"]
    assert "mc-todo" not in html
    assert '<section class="panel mc-tk-panel" id="mc-tk-open" aria-label="Open tickets">' in html
    assert _panel_count(html) == "10 open"
    assert 'class="mc-tk-board" data-pane="board"' in html
    assert '<details class="mc-tk-more" data-more="Build"><summary>+2 more</summary>' in html
    first_ticket = snap["tickets"][0]
    assert f'href="{ticket_page_href(first_ticket)}"' in html
    assert f'data-ticket="{first_ticket["repo"]}#{first_ticket["ticket_id"]}"' in html

    empty_html = render_pages(empty)["tickets.html"]
    assert _panel_count(empty_html) == "0 open"
    empty_board, empty_table = _panel_body(empty_html).split("<table", 1)
    assert empty_board.count('class="mc-tk-empty"') == 6
    assert empty_table.count('class="mc-tk-empty"') == 1

    no_chart = copy.deepcopy(seeded)
    no_chart["statechart"] = None
    unavail_html = render_pages(no_chart)["tickets.html"]
    assert _panel_count(unavail_html) == ""
    assert '<p class="empty">statechart unavailable</p>' in _panel_body(unavail_html)


def test_every_board_card_leads_with_one_strip_by_kind_and_table_rows_have_none(seeded: dict) -> None:
    snap = _strips_snapshot(seeded)
    board_html, table_html = _panel_body(render_page(snap, "tickets.html")).split("<table", 1)
    strips = dict(re.findall(
        r'<div class="mc-tk-item" data-card="maxharris1/cleffy#(\w+)"><a [^>]*>'
        r'<span class="mc-tk-strip" aria-hidden="true">(<canvas [^>]*></canvas>)</span><span class="mc-tk-id">',
        board_html,
    ))
    assert len(strips) == board_html.count('class="mc-tk-item"') == board_html.count("<canvas") == 11
    assert board_html.count('<details class="mc-tk-more"') == 1
    assert "<canvas" not in table_html
    running = {row["ticket_id"]: row for row in snap["running"]}

    def key(ticket_id: str) -> str:
        return f"mc-tk-maxharris1/cleffy#{ticket_id}"

    assert strips == {
        "101": px_strip(key("101"), state="stuck", height=6),
        "100": px_strip(key("100"), effect="static", tint="#ff9e64", height=6),
        "99": px_strip(key("99"), effect="static", tint="#ff9e64", height=6),
        "3": px_strip(key("3"), effect="conveyor", tint="bot", bot="grok", still=True, height=6),
        "1": px_job_strip(running["1"], height=6),
        "2": px_job_strip(running["2"], height=6),
        **{str(i): px_strip(key(str(i)), state="unknown", height=6) for i in range(4, 9)},
    }
    assert 'data-px-key="job-' in strips["1"] and 'data-still="true"' in strips["3"]


def _folded_snapshot(base: dict) -> dict:
    snap = copy.deepcopy(base)
    now = snap["generated_at_epoch"]
    template = next(row for row in base["tickets"] if row["state"] == "building")
    job = next(row for row in base["running"] if row["job_state"] == "running")

    open_rows = [
        dict(
            template,
            repo="maxharris1/cleffy" if i % 2 else "maxharris1/factory",
            ticket_id=str(300 + i),
            source=f"#{300 + i}",
            pr=str(400 + i) if i % 3 == 0 else None,
            title=None if i == 1 else f"Open ticket feature {i}",
            state="building" if i <= 10 else ("review" if i <= 13 else "waiting-max"),
            stuck=False,
            wait={"why": "question", "comment_id": None, "detail": None} if i > 13 else None,
            waiting_on=None,
            state_age_seconds=120 * i,
            round=i % 4,
            ci_wait=None,
            shipped_at=None,
            shipped_how=None,
        )
        for i in range(1, 17)
    ]
    open_rows.append(
        dict(
            template,
            repo="maxharris1/cleffy",
            ticket_id="390",
            source="#390",
            pr="490",
            title="Stopped build needs review",
            state="building",
            stuck=True,
            wait={"why": "stuck", "comment_id": None, "detail": None},
            waiting_on=None,
            state_age_seconds=5000,
            round=2,
            ci_wait=None,
            shipped_at=None,
            shipped_how=None,
        )
    )
    shipped_rows = [
        dict(
            template,
            repo="maxharris1/cleffy" if i <= 8 else "maxharris1/factory",
            ticket_id=str(500 + i),
            source=f"#{500 + i}",
            pr=str(600 + i),
            title=f"Shipped deliverable {i}",
            state="handed-off" if i % 4 == 0 else "merged",
            stuck=False,
            wait=None,
            waiting_on=None,
            state_age_seconds=None,
            round=i % 3,
            ci_wait=None,
            shipped_at=now - (i * 600),
            shipped_how="handed-off" if i % 4 == 0 else "merged",
        )
        for i in range(1, 13)
    ]
    snap["tickets"] = open_rows + shipped_rows
    snap["running"] = [
        dict(
            job,
            job="j-fold-run",
            repo="maxharris1/cleffy",
            ticket_id="301",
            action="review",
            recipient="codex",
            device="mac",
            job_state="running",
            stale_cause=None,
            overdue=False,
            round="2/3",
            elapsed_seconds=250,
        )
    ]
    snap["queued"] = []
    snap["stuck"]["tickets"] = [
        {"repo": "maxharris1/cleffy", "ticket_id": "390", "reason": "job-failed-2"}
    ]

    def _same_path_thread(repo: str, tid: str, bot: str, plan_age: int, stop_age: int) -> dict:
        return {
            "repo": repo,
            "ticket_id": tid,
            "source": f"#{tid}",
            "pr": None,
            "handoffs": [
                {"action": "plan", "recipient": bot, "kind": "handoff", "age_seconds": plan_age},
            ],
            "verdicts": [
                {"seq": 1, "kind": "routed", "chip": "routed", "outcome": "queued-plan",
                 "words": "sent to plan", "age_seconds": plan_age + 300},
                {"seq": 2, "kind": "rejected", "chip": "rejected", "outcome": "auto-split",
                 "words": "auto-split", "age_seconds": stop_age},
            ],
            "now": {"kind": "stopped", "state": "abandoned", "stopped_in": "plan-check",
                    "age_seconds": stop_age, "how": None, "waiting_on": None},
        }

    snap["relay"] = {
        "tracked": len(snap["tickets"]),
        "threads": [
            _same_path_thread("maxharris1/cleffy", "302", "claude", 3900, 3600),
            {
                "repo": "maxharris1/cleffy",
                "ticket_id": "301",
                "source": "#301",
                "pr": "401",
                "handoffs": [
                    {"action": "plan", "recipient": "claude", "kind": "handoff", "age_seconds": 1200},
                ],
                "verdicts": [
                    {"seq": 1, "kind": "routed", "chip": "routed", "outcome": "queued-plan",
                     "words": "sent to plan", "age_seconds": 1500},
                    {"seq": 2, "kind": "rejected", "chip": "rejected", "outcome": "auto-split",
                     "words": "auto-split", "age_seconds": 900},
                ],
                "now": {"kind": "idle", "state": "review", "stopped_in": None,
                        "age_seconds": 250, "how": None, "waiting_on": None},
            },
            _same_path_thread("maxharris1/cleffy", "303", "codex", 7500, 7200),
            _same_path_thread("maxharris1/factory", "304", "cursor", 14700, 14400),
            {
                "repo": "maxharris1/factory",
                "ticket_id": "305",
                "source": "#305",
                "pr": None,
                "handoffs": [
                    {"action": "build", "recipient": "claude", "kind": "handoff", "age_seconds": 2000},
                ],
                "verdicts": [
                    {"seq": 1, "kind": "routed", "chip": "routed", "outcome": "queued-build",
                     "words": "sent to build", "age_seconds": 2100},
                ],
                "now": {"kind": "idle", "state": "awaiting-ok", "stopped_in": None,
                        "age_seconds": 1800, "how": None, "waiting_on": "alice"},
            },
            {
                "repo": "maxharris1/cleffy",
                "ticket_id": "501",
                "source": "#501",
                "pr": "601",
                "handoffs": [
                    {"action": "fix", "recipient": "claude", "kind": "handoff", "age_seconds": 800},
                    {"action": "done wake", "recipient": "grok", "kind": "bot_to_bot", "age_seconds": 620},
                ],
                "verdicts": [],
                "now": {"kind": "shipped", "state": "merged", "stopped_in": None,
                        "age_seconds": 600, "how": "merged", "waiting_on": None},
            },
        ],
    }
    return snap


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "busy", "overflow", "strips", "no_chart", "folded"])
def test_script_matches_server_markup_across_snapshots(tmp_path: Path, request, seeded: dict, case: str) -> None:
    if case == "overflow":
        snapshot = _overflow_snapshot(seeded)
    elif case == "strips":
        snapshot = _strips_snapshot(seeded)
    elif case == "folded":
        snapshot = _folded_snapshot(seeded)
    elif case == "no_chart":
        snapshot = copy.deepcopy(seeded)
        snapshot["statechart"] = None
    else:
        snapshot = request.getfixturevalue(case)

    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(
        tmp_path, POLL_HARNESS, script, snapshot, "tickets",
        [
            "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
            "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-log-filters", "mc-tk-log-body",
        ],
        [],
    )
    server_html = render_page(snapshot, "tickets.html")
    assert out["text"]["mc-tk-count"] == _panel_count(server_html)
    assert out["html"]["mc-tk-projects"] == _group(server_html, "mc-tk-projects")
    assert out["html"]["mc-tk-states"] == _group(server_html, "mc-tk-states")
    assert out["html"]["mc-tk-views"] == _panel_views(server_html)
    assert out["html"]["mc-tk-body"] == _panel_body(server_html)
    assert out["text"]["mc-tk-shipped-count"] == _panel_count(server_html, "mc-tk-shipped-count")
    assert out["html"]["mc-tk-shipped-body"] == _div_body(server_html, "mc-tk-shipped-body")
    assert out["html"]["mc-tk-log-body"] == _div_body(server_html, "mc-tk-log-body")


@needs_node
def test_ship_order_requires_review_on_the_same_path(tmp_path: Path, seeded: dict) -> None:
    edges = [
        ("intake", "review"), ("intake", "waiting-max"), ("intake", "fixing"),
        ("waiting-max", "updating"), ("fixing", "ship"),
        ("review", "fixing"), ("review", "waiting-max"), ("review", "merge-queue"),
        ("merge-queue", "waiting-external"),
    ]
    snapshot = copy.deepcopy(seeded)
    snapshot["statechart"]["edges"] = [{"from": a, "to": b, "label": ""} for a, b in edges]
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "tickets", ["mc-tk-body"], [])
    expected = "merge-queue · ship · updating · waiting-external"
    assert expected in out["html"]["mc-tk-body"]
    assert expected in _panel_body(render_page(snapshot, "tickets.html"))


@needs_node
def test_live_poll_updates_board_and_preserves_panel_heading(tmp_path: Path, seeded: dict, empty: dict) -> None:
    later = copy.deepcopy(empty)
    later["generated_at_epoch"] = seeded["generated_at_epoch"] + 5
    script = render_static_assets(seeded)["app.js"]
    out = run_harness(
        tmp_path,
        POLL_HARNESS,
        script,
        seeded,
        "tickets",
        ["mc-tk-open", "mc-tk-count", "mc-tk-body"],
        [["poll", later]],
    )
    empty_html = render_pages(later)["tickets.html"]
    assert out["text"]["mc-tk-count"] == "0 open"
    assert out["html"]["mc-tk-body"] == _panel_body(empty_html)
    assert out["html"]["mc-tk-open"] == ""


def test_ac9_tickets_page_and_assets_comply_with_strict_csp(tmp_path: Path, seeded: dict) -> None:
    site = tmp_path / "site"
    site.mkdir()
    write_snapshot_pages(site, seeded)
    mod, server, thread, request = _serve(site)
    try:
        status, headers, body = request("/tickets.html")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert status == 200
    assert headers["content-security-policy"] == mod.SECURITY_HEADERS["Content-Security-Policy"]
    html = body.decode("utf-8")
    assert '<link rel="stylesheet" href="/app.css">' in html
    assert '<script src="/app.js" defer></script>' in html
    assert "<script>" not in html and "<style>" not in html
    assert not re.search(r"\son[a-z]+\s*=", html, flags=re.I)
    assert set(re.findall(r"https://[^/'\"]*/", html)) <= {"https://github.com/"}
    for forbidden in ("http://", "url(", "data:", "@import", "//cdn"):
        assert forbidden not in html, forbidden
        assert forbidden not in tickets.CSS, forbidden
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "fetch(", "requestAnimationFrame("):
        assert sink not in tickets.SCRIPT, sink


def test_css_selectors_skips_keyframes_and_parses_following_at_rules() -> None:
    css = (
        ".mc-tk-a{color:red}"
        "@keyframes mc-tt-fh{to{background-position:8px 0}}"
        "@-webkit-keyframes mc-tt-fv{0%,50%{opacity:0}100%{opacity:1}}"
        "@media (prefers-reduced-motion: reduce){.mc-tk-b,.leaked{animation:none}}"
        "@supports (display:grid){@keyframes mc-tt-nested{from{opacity:0}to{opacity:1}}.mc-tk-c{display:grid}}"
        "@container (min-width:10px){.mc-tk-d{width:10px}}"
    )
    assert _css_selectors(css) == [".mc-tk-a", ".mc-tk-b", ".leaked", ".mc-tk-c", ".mc-tk-d"]


def test_ac10_tickets_css_is_strictly_scoped_and_live_pages_have_no_tickets_markup(seeded: dict) -> None:
    selectors = _css_selectors(tickets.CSS)
    assert selectors, "tickets.css defines rules"
    assert all(sel.startswith(".mc-tk") for sel in selectors), selectors
    keyframes = re.findall(
        r"@(?:-[a-z]+-)?keyframes\s+([^\s{]+)",
        re.sub(r"/\*.*?\*/", "", tickets.CSS, flags=re.S),
        flags=re.I,
    )
    assert all(name.startswith(("mc-tk-", "mc-tt-")) for name in keyframes), keyframes

    for name in set(PAGES) - {"tickets.html", "backlog.html"}:
        assert "mc-tk-" not in render_page(seeded, name), name
    assert "tickets.html" in mc_shell.BUILT_SCREENS


@needs_node
def test_ac10_tickets_renderer_does_not_run_on_live_pages(tmp_path: Path, seeded: dict) -> None:
    script = render_static_assets(seeded)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, seeded, "report", ["mc-tk-count", "mc-tk-body"], [])
    assert out["text"]["mc-tk-count"] == ""
    assert out["html"]["mc-tk-body"] == ""


@needs_node
def test_poll_preserves_focus_when_ticket_tone_changes(tmp_path: Path, seeded: dict) -> None:
    snap1 = _overflow_snapshot(seeded)
    job = next(row for row in seeded["running"] if row["job_state"] == "running")

    snap2 = copy.deepcopy(snap1)
    snap2["generated_at_epoch"] = snap1["generated_at_epoch"] + 5
    snap2["queued"] = []
    snap2["running"].append(
        dict(job, repo="maxharris1/cleffy", ticket_id="3", job_state="running",
             recipient="claude", elapsed_seconds=30, overdue=False, stale_cause=None)
    )

    snap3 = copy.deepcopy(snap2)
    snap3["generated_at_epoch"] = snap1["generated_at_epoch"] + 10
    for row in snap3["running"]:
        if row["ticket_id"] == "3":
            row["job_state"] = "dead"

    script = render_static_assets(snap1)["app.js"]
    out = run_harness(
        tmp_path,
        POLL_HARNESS,
        script,
        snap1,
        "tickets",
        ["mc-tk-count", "mc-tk-body"],
        [
            ["focus", ["data-ticket", "maxharris1/cleffy#3"]],
            ["poll", snap2],
            ["focused", "data-ticket"],
            ["poll", snap3],
            ["focused", "data-ticket"],
        ],
    )
    focused = [step["focused"] for step in out["steps"] if "focused" in step]
    assert focused == [["a", "maxharris1/cleffy#3"], ["a", "maxharris1/cleffy#3"]]


@needs_node
def test_poll_preserves_focus_when_ticket_moves_across_columns_and_overflow(tmp_path: Path, seeded: dict) -> None:
    snap1 = _overflow_snapshot(seeded)
    template = next(row for row in seeded["tickets"] if row["state"] == "building")
    for row in snap1["tickets"]:
        if row["ticket_id"] == "7":
            row["state_age_seconds"] = 50
    for i in range(201, 207):
        snap1["tickets"].append(
            dict(template, repo="maxharris1/cleffy", ticket_id=str(i), state="review",
                 stuck=False, wait=None, state_age_seconds=50 * (i - 200), ci_wait=None)
        )

    before_cols = {col.phase: col for col in tickets.view_model(snap1).columns}
    assert "maxharris1/cleffy#7" in {card.key for card in before_cols["Build"].more}
    assert len(before_cols["Build"].more) == 2
    assert len(before_cols["Review"].more) == 1

    snap_move = copy.deepcopy(snap1)
    snap_move["generated_at_epoch"] = snap1["generated_at_epoch"] + 5
    snap_move["queued"] = []
    for row in snap_move["tickets"]:
        if row["ticket_id"] == "3":
            row["state"] = "review"
            row["ci_wait"] = {"reason": "ci-pending", "checks": ["pytest"], "waiting_seconds": 60}

    snap_promote = copy.deepcopy(snap_move)
    snap_promote["generated_at_epoch"] = snap1["generated_at_epoch"] + 10
    for row in snap_promote["tickets"]:
        if row["ticket_id"] == "8":
            row["state"] = "merged"
    promoted_cols = {col.phase: col for col in tickets.view_model(snap_promote).columns}
    assert "maxharris1/cleffy#7" in {card.key for card in promoted_cols["Build"].shown}

    snap_removed = copy.deepcopy(snap_promote)
    snap_removed["generated_at_epoch"] = snap1["generated_at_epoch"] + 15
    for row in snap_removed["tickets"]:
        if row["ticket_id"] == "3":
            row["state"] = "merged"
            row["ci_wait"] = None

    snap_more_shrink = copy.deepcopy(snap1)
    snap_more_shrink["generated_at_epoch"] = snap1["generated_at_epoch"] + 20
    for row in snap_more_shrink["tickets"]:
        if row["ticket_id"] == "8":
            row["state"] = "merged"

    script = render_static_assets(snap1)["app.js"]
    out_cards = run_harness(
        tmp_path,
        FOCUS_HARNESS,
        script,
        snap1,
        "tickets",
        ["mc-tk-count", "mc-tk-body"],
        [
            ["focus", ["data-ticket", "maxharris1/cleffy#3"]],
            ["poll", snap_move],
            ["focused", "data-ticket"],
            ["focus", ["data-ticket", "maxharris1/cleffy#7"]],
            ["poll", snap_promote],
            ["focused", "data-ticket"],
            ["focus", ["data-ticket", "maxharris1/cleffy#3"]],
            ["poll", snap_removed],
            ["focused", "data-ticket"],
            ["focused", "id"],
        ],
    )
    focused = [step["focused"] for step in out_cards["steps"] if "focused" in step]
    assert focused == [
        ["a", "maxharris1/cleffy#3"],
        ["a", "maxharris1/cleffy#7"],
        ["div", None],
        ["div", "mc-tk-body"],
    ]

    out_more = run_harness(
        tmp_path,
        FOCUS_HARNESS,
        script,
        snap1,
        "tickets",
        ["mc-tk-count", "mc-tk-body"],
        [
            ["focus-more", "Build"],
            ["poll", snap_more_shrink],
            ["focused-more", None],
        ],
    )
    focused_more = [step["focusedMore"] for step in out_more["steps"] if "focusedMore" in step]
    assert focused_more == [["summary", "Build", "+1 more"]]


@needs_node
def test_status_distinguishes_running_from_dead_claimed_stale_overdue_and_unknown(
    tmp_path: Path, seeded: dict, empty: dict
) -> None:
    cases = (
        ("1", "claude", "running", None, False, "claude · building", "live"),
        ("2", "codex", "dead", None, False, "codex · dead", "bad"),
        ("3", "grok", "claimed", None, False, "grok · claimed", "warn"),
        ("4", "codex", "stale", None, False, "codex · stale", "warn"),
        ("5", "claude", "stale", "runner-gone", False, "claude · runner gone, worker alive", "warn"),
        ("6", "claude", "running", None, True, "claude · overdue", "bad"),
        ("7", "codex", "stale", None, True, "codex · stale · overdue", "bad"),
        ("8", "grok", "claimed", None, True, "grok · claimed · overdue", "bad"),
        ("9", "gemini", None, None, False, "gemini · building", "muted"),
    )
    snap = copy.deepcopy(seeded)
    snap["generated_at_epoch"] = empty["generated_at_epoch"] + 5
    template = next(row for row in seeded["tickets"] if row["state"] == "building")
    job = next(row for row in seeded["running"] if row["job_state"] == "running")
    snap["tickets"] = [
        dict(template, repo="maxharris1/cleffy", ticket_id=tid, state="building",
             stuck=False, wait=None, state_age_seconds=100 * idx, ci_wait=None)
        for idx, (tid, *_rest) in enumerate(cases, start=1)
    ]
    snap["running"] = [
        dict(job, repo="maxharris1/cleffy", ticket_id=tid, recipient=recipient,
             job_state=job_state, stale_cause=stale_cause, overdue=overdue, elapsed_seconds=60 * idx)
        for idx, (tid, recipient, job_state, stale_cause, overdue, _status, _tone) in enumerate(cases, start=1)
    ]
    snap["queued"] = []

    view = tickets.view_model(snap)
    build = next(col for col in view.columns if col.phase == "Build")
    cards = {card.key: card for card in (*build.shown, *build.more)}
    for tid, _recipient, _js, _sc, _ov, expected_status, expected_tone in cases:
        card = cards[f"maxharris1/cleffy#{tid}"]
        assert (card.status, card.tone) == (expected_status, expected_tone), tid

    rendered = tickets.render_main(snap)
    assert "data-tone=" not in rendered
    for tid, _recipient, _js, _sc, _ov, expected_status, expected_tone in cases:
        key = f"maxharris1/cleffy#{tid}"
        assert f'data-card="{key}"><a class="mc-tk-card mc-tk-{expected_tone}"' in rendered, tid
        assert f'<span class="mc-tk-status">{expected_status}</span>' in rendered, tid

    assert "[data-tone" not in tickets.CSS
    for tone in ("live", "warn", "bad"):
        assert f".mc-tk-card.mc-tk-{tone}" in tickets.CSS

    server_body = _panel_body(render_page(snap, "tickets.html"))
    script = render_static_assets(snap)["app.js"]
    initial = run_harness(tmp_path, POLL_HARNESS, script, snap, "tickets", ["mc-tk-count", "mc-tk-body"], [])
    assert initial["html"]["mc-tk-body"] == server_body

    polled = run_harness(
        tmp_path, POLL_HARNESS, script, empty, "tickets", ["mc-tk-count", "mc-tk-body"], [["poll", snap]]
    )
    assert polled["html"]["mc-tk-body"] == server_body


@pytest.mark.parametrize("case", ["seeded", "empty", "busy", "overflow"])
def test_ac1_each_open_ticket_appears_once_on_the_board_and_once_in_the_table(
    request, seeded: dict, case: str
) -> None:
    snapshot = _overflow_snapshot(seeded) if case == "overflow" else request.getfixturevalue(case)
    expected = sorted(
        tickets._key(card["ticket"]) for col in tickets.board(snapshot)["columns"] for card in col["cards"]
    )
    assert len(expected) == len(set(expected))
    body = _panel_body(render_page(snapshot, "tickets.html"))
    board_match = re.search(r'<div class="mc-tk-board" data-pane="board">(.*?)<div class="mc-tk-table-pane"', body, flags=re.S)
    table_match = re.search(r'<table class="mc-tk-table">(.*?)</table>', body, flags=re.S)
    assert board_match and table_match, body
    on_board = sorted(re.findall(r'data-ticket="([^"]*)"', board_match.group(1)))
    in_table = sorted(re.findall(r'data-ticket="([^"]*)"', table_match.group(1)))
    assert on_board == expected
    assert in_table == expected
    assert sorted(re.findall(r'data-row="([^"]*)"', table_match.group(1))) == expected
    if not expected:
        assert '<tr class="mc-tk-empty-row"><td class="mc-tk-empty" colspan="6">no open tickets</td></tr>' in table_match.group(1)


def test_server_renders_the_view_toggle_with_board_pressed(seeded: dict) -> None:
    for snapshot in (seeded, dict(copy.deepcopy(seeded), statechart=None)):
        html = render_pages(snapshot)["tickets.html"]
        assert _panel_views(html) == (
            '<button class="mc-tk-view" type="button" data-tk-view="board" aria-pressed="true">board</button>'
            '<button class="mc-tk-view" type="button" data-tk-view="table" aria-pressed="false">table</button>'
            '<button class="mc-tk-view" type="button" data-tk-view="tree" aria-pressed="false">tree</button>'
        )
        assert html.index('id="mc-tk-views"') < html.index('</h2>', html.index('id="mc-tk-open"'))


def _views(out: dict) -> list[dict]:
    return [step for step in out["steps"] if "view" in step]


@needs_node
def test_ac2_toggle_switches_views_in_page_and_the_choice_survives_a_poll(tmp_path: Path, seeded: dict) -> None:
    later = copy.deepcopy(seeded)
    later["generated_at_epoch"] = seeded["generated_at_epoch"] + 5
    script = render_static_assets(seeded)["app.js"]
    out = run_harness(
        tmp_path,
        VIEW_HARNESS,
        script,
        seeded,
        "tickets",
        ["mc-tk-count", "mc-tk-views", "mc-tk-body"],
        [
            ["store", None],
            ["view", None],
            ["click", {"attr": {"data-tk-view": "table"}}],
            ["view", None],
            ["poll", later],
            ["view", None],
            ["click", {"attr": {"data-tk-view": "board"}}],
            ["view", None],
        ],
    )
    board_pressed = [["board", "true"], ["table", "false"], ["tree", "false"]]
    table_pressed = [["board", "false"], ["table", "true"], ["tree", "false"]]
    start, clicked, polled, back = _views(out)
    assert (start["view"], start["pressed"], start["saves"]) == ("board", board_pressed, [])
    assert (clicked["view"], clicked["pressed"]) == ("table", table_pressed)
    assert clicked["saves"] == [["mc-tickets-view", "table"]]
    assert clicked["fetches"] == start["fetches"]
    assert (polled["view"], polled["pressed"]) == ("table", table_pressed)
    assert polled["fetches"] > clicked["fetches"]
    assert (back["view"], back["pressed"]) == ("board", board_pressed)
    assert back["saves"][-1] == ["mc-tickets-view", "board"]
    assert out["html"]["mc-tk-body"] == _panel_body(render_page(later, "tickets.html"))


@needs_node
@pytest.mark.parametrize(
    ("stored", "view"),
    [("table", "table"), ("tree", "tree"), ("board", "board"), ("sideways", "board"), ("!throw", "board")],
)
def test_ac2_saved_view_is_restored_on_load(tmp_path: Path, seeded: dict, stored: str, view: str) -> None:
    script = render_static_assets(seeded)["app.js"]
    out = run_harness(
        tmp_path,
        VIEW_HARNESS,
        script,
        seeded,
        "tickets",
        ["mc-tk-count", "mc-tk-views", "mc-tk-body"],
        [["store", stored], ["view", None], ["click", {"attr": {"data-tk-view": "table"}}], ["view", None]],
    )
    start, clicked = _views(out)
    assert start["view"] == view
    assert dict(start["pressed"])[view] == "true"
    assert clicked["view"] == "table"


TITLED = "maxharris1/cleffy#12"


@pytest.fixture(scope="module")
def counted(tmp_path_factory: pytest.TempPathFactory) -> dict:
    db, log = seed_db(tmp_path_factory.mktemp("counted"))
    with sqlite3.connect(db) as connection:
        _history(connection)
        add_ticket(connection, "maxharris1/cleffy", "50", state="merged")
        add_ticket(connection, "maxharris1/cleffy", "51", state="abandoned")
        add_ticket(connection, "maxharris1/factory", "52", state="refused")
        add_ticket(connection, "maxharris1/factory", "53", state="handed-off")
        add_feeder_item(connection, "maxharris1/cleffy", "60", "Gate one", state="waiting-blocked",
                        reason="waiting on maxharris1/cleffy#12")
        add_feeder_item(connection, "maxharris1/factory", "61", "Gate two", state="waiting-capacity")
        add_feeder_item(connection, "maxharris1/factory", "62", "Not waiting", state="eligible")
        add_feeder_item(connection, "maxharris1/cleffy", "12", "Board search and project chips", state="fed")
    return collect_snapshot(db, log, now=NOW)


def _group(html: str, ident: str) -> str:
    match = re.search(rf'<div class="[^"]*" id="{ident}" role="group" aria-label="[^"]+">(.*?)</div>', html)
    assert match, ident
    return match.group(1)


def _shown_counts(states_html: str) -> dict[str, int]:
    return {
        name: int(value.replace(",", ""))
        for name, value in re.findall(r'data-tk-state="(\w+)">\w+ ([0-9,]+)<', states_html)
    }


def _file_counts(site: Path, project: str | None = None) -> dict[str, int]:
    records = json.loads((site / "tickets.json").read_text())["tickets"].values()
    status = json.loads((site / "status.json").read_text())
    mine = [r for r in records if project in (None, r["repo"])]
    gone = [
        r for r in mine
        if r["state"] == "abandoned" and (r["state_age_seconds"] or 0) >= tickets.STOPPED_WINDOW_SECONDS
    ]
    shipped = sum(r["shipped"] is not None for r in mine)
    waiting = [
        item for item in (status["feeder"] or {}).get("items") or ()
        if item["state"] in backlog.FEEDER_WAITING and project in (None, item["repo"])
    ]
    return {
        "backlog": len(waiting),
        "open": len(mine) - shipped - len(gone),
        "shipped": shipped,
        "stopped": sum(r["stopped"] is not None for r in mine) - len(gone),
    }


def _written(tmp_path: Path, snapshot: dict) -> Path:
    site = tmp_path / "site"
    site.mkdir(parents=True)
    write_snapshot_pages(site, snapshot)
    return site


def test_ac3_server_state_counts_equal_tickets_json_and_the_feeder_waiting_list(
    tmp_path: Path, counted: dict, empty: dict
) -> None:
    site = _written(tmp_path, counted)
    expected = _file_counts(site)
    assert expected == {"backlog": 2, "open": 7, "shipped": 2, "stopped": 3}
    html = (site / "tickets.html").read_text()
    states = _group(html, "mc-tk-states")
    assert _shown_counts(states) == expected
    assert '<a class="mc-tk-btn" href="backlog.html" data-tk-state="backlog">backlog 2</a>' in states
    assert _panel_count(html) == f"{expected['open']} open"

    empty_site = _written(tmp_path / "empty", empty)
    assert _shown_counts(_group((empty_site / "tickets.html").read_text(), "mc-tk-states")) == (
        _file_counts(empty_site)
    ) == {"backlog": 0, "open": 0, "shipped": 0, "stopped": 0}


def test_project_chips_count_every_tracked_ticket_with_all_pressed(counted: dict) -> None:
    projects = _group(render_page(counted, "tickets.html"), "mc-tk-projects")
    chips = re.findall(r'data-tk-project="([^"]*)" aria-pressed="(\w+)">([^<]*)<', projects)
    assert chips[0] == ("", "true", f"all {len(counted['tickets'])}")
    assert {repo: text for repo, _pressed, text in chips[1:]} == {
        "maxharris1/cleffy": "cleffy 5",
        "maxharris1/factory": "factory 2",
        "aut0-code/aut0": "aut0 1",
        "maxharris1/tracy-harris-coaching": "tracy-harris-coaching 1",
    }
    assert all(pressed == "false" for _repo, pressed, _text in chips[1:])


def test_search_box_sits_outside_the_redrawn_panel_without_a_sample_value(counted: dict) -> None:
    html = render_page(counted, "tickets.html")
    field = re.search(r'<input class="mc-tk-search" id="mc-tk-search" [^>]*>', html)
    assert field, "tickets.html renders #mc-tk-search"
    assert 'placeholder="a ticket id, a PR number, or words from the title"' in field.group(0)
    assert "factory#470" not in html
    assert html.index('id="mc-tk-search"') < html.index('id="mc-tk-body"')
    assert 'id="mc-tk-search"' not in _panel_body(html)


@needs_node
@pytest.mark.parametrize("project", ["maxharris1/cleffy", "maxharris1/factory", "aut0-code/aut0"])
def test_ac3_project_filter_scopes_the_counts_and_the_board(
    tmp_path: Path, counted: dict, project: str
) -> None:
    site = _written(tmp_path, counted)
    script = render_static_assets(counted)["app.js"]
    out = run_harness(
        tmp_path, POLL_HARNESS, script, counted, "tickets",
        ["mc-tk-count", "mc-tk-projects", "mc-tk-states", "mc-tk-body"],
        [["press", ["data-tk-project", project]]],
    )
    expected = _file_counts(site, project)
    assert _shown_counts(out["html"]["mc-tk-states"]) == expected
    assert out["text"]["mc-tk-count"] == f"{expected['open']} open"
    pressed = re.findall(r'data-tk-project="([^"]*)" aria-pressed="true"', out["html"]["mc-tk-projects"])
    assert pressed == [project]
    shown = set(re.findall(r'data-card="([^"]*)"', out["html"]["mc-tk-body"]))
    assert shown and all(key.startswith(project + "#") for key in shown)


def _searched(tmp_path: Path, snapshot: dict, query: str) -> tuple[list[str], list[str], str]:
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(
        tmp_path, POLL_HARNESS, script, snapshot, "tickets",
        ["mc-tk-count", "mc-tk-states", "mc-tk-search", "mc-tk-body"],
        [["focus", ["id", "mc-tk-search"]], ["type", query]],
    )
    board_html, table_html = out["html"]["mc-tk-body"].split("<table", 1)
    return (
        sorted(re.findall(r'data-card="([^"]*)"', board_html)),
        sorted(re.findall(r'data-row="([^"]*)"', table_html)),
        out["html"]["mc-tk-states"],
    )


@needs_node
@pytest.mark.parametrize(
    "query",
    [
        "maxharris1/cleffy#2575", "cleffy#2575", "2575", "CLEFFY#2575",
        "2437", "#2437", "cleffy#2437", "maxharris1/cleffy#2437", "MaxHarris1/Cleffy#2437",
        "4120", "#4120", "PR 4120", "pr#4120",
        "board search", "Project CHIPS", "chips",
    ],
)
def test_ac4_search_finds_a_ticket_by_id_pr_number_or_title_words(
    tmp_path: Path, counted: dict, query: str
) -> None:
    snap = copy.deepcopy(counted)
    for row in snap["tickets"]:
        if f"{row['repo']}#{row['ticket_id']}" == TITLED:
            row.update(ticket_id="2575", source="#2437", pr="4120")
    on_board, in_table, states = _searched(tmp_path, snap, query)
    assert on_board == in_table == ["maxharris1/cleffy#2575"], query
    assert _shown_counts(states) == _shown_counts(_group(render_page(snap, "tickets.html"), "mc-tk-states"))


def _pr_collision(counted: dict) -> dict:
    snap = copy.deepcopy(counted)
    for row in snap["tickets"]:
        if f"{row['repo']}#{row['ticket_id']}" == TITLED:
            row.update(ticket_id="2575", source="#2437", pr="4120")
            other = copy.deepcopy(row)
    other.update(repo="other/widget", ticket_id="4120", source=None, pr=None, title=None)
    snap["tickets"].append(other)
    return snap


@needs_node
@pytest.mark.parametrize(
    ("query", "found"),
    [
        ("PR 4120", ["maxharris1/cleffy#2575"]),
        ("pr#4120", ["maxharris1/cleffy#2575"]),
        ("PR 2437", []),
        ("PR 2575", []),
        ("4120", ["maxharris1/cleffy#2575", "other/widget#4120"]),
        ("widget#4120", ["other/widget#4120"]),
    ],
)
def test_ac4_a_pr_qualified_query_matches_only_that_pr(
    tmp_path: Path, counted: dict, query: str, found: list[str]
) -> None:
    assert _searched(tmp_path, _pr_collision(counted), query)[:2] == (found, found)


@needs_node
def test_ac4_search_matches_ids_exactly_and_clearing_restores_every_ticket(tmp_path: Path, counted: dict) -> None:
    everyone = sorted(
        tickets._key(card["ticket"]) for col in tickets.board(counted)["columns"] for card in col["cards"]
    )
    assert _searched(tmp_path / "id", counted, "AUT-7")[:2] == (["aut0-code/aut0#AUT-7"],) * 2
    renamed = copy.deepcopy(counted)
    for row in renamed["tickets"]:
        if row["ticket_id"] == "AUT-7":
            row["ticket_id"] = "PRJ-9"
    assert _searched(tmp_path / "pr-like", renamed, "prj-9")[:2] == (["aut0-code/aut0#PRJ-9"],) * 2
    assert _searched(tmp_path / "prefix", counted, "1")[:2] == ([], [])
    assert _searched(tmp_path / "partial", counted, "search chips")[:2] == ([TITLED], [TITLED])
    assert _searched(tmp_path / "miss", counted, "search lasers")[:2] == ([], [])
    assert _searched(tmp_path / "clear", counted, "  ")[:2] == (everyone, everyone)

    script = render_static_assets(counted)["app.js"]
    out = run_harness(
        tmp_path / "poll", POLL_HARNESS, script, counted, "tickets", ["mc-tk-count", "mc-tk-search", "mc-tk-body"],
        [["focus", ["id", "mc-tk-search"]], ["type", "nothing matches this"], ["poll", counted],
         ["focused", "id"], ["type", ""]],
    )
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [["div", "mc-tk-search"]]
    assert out["html"]["mc-tk-body"] == _panel_body(render_page(counted, "tickets.html"))


@needs_node
@pytest.mark.parametrize("view", ["board", "table", "tree"])
def test_escape_clears_ticket_search_without_changing_view_or_focus(tmp_path: Path, counted: dict, view: str) -> None:
    everyone = sorted(
        tickets._key(card["ticket"]) for col in tickets.board(counted)["columns"] for card in col["cards"]
    )
    out = run_harness(
        tmp_path, VIEW_HARNESS, render_static_assets(counted)["app.js"], counted, "tickets",
        ["mc-tk-views", "mc-tk-search", "mc-tk-body"],
        [["store", view], ["view", None], ["snap", ["mc-tk-body"]],
         ["focus", ["id", "mc-tk-search"]], ["type", "cleffy#12"],
         ["keyon", "Enter"], ["key", "Escape"], ["view", None], ["snap", ["mc-tk-body"]],
         ["keyon", "Escape"], ["view", None], ["focused", "id"]],
    )
    start, filtered, cleared = _views(out)
    assert filtered["searchValue"] == "cleffy#12"
    assert cleared["searchValue"] == ""
    initial_body, filtered_body = [step["snap"]["mc-tk-body"] for step in out["steps"] if "snap" in step]
    restored_body = out["html"]["mc-tk-body"]
    for attr in ("data-card", "data-row"):
        assert sorted(re.findall(rf'{attr}="([^"]*)"', initial_body)) == everyone
        assert re.findall(rf'{attr}="([^"]*)"', filtered_body) == [TITLED]
        assert sorted(re.findall(rf'{attr}="([^"]*)"', restored_body)) == everyone
    for state in (start, filtered, cleared):
        assert state["view"] == view
        assert dict(state["pressed"]) == {v: str(view == v).lower() for v in ("board", "table", "tree")}
        assert state["fetches"] == start["fetches"]
        assert state["saves"] == []
    assert [step["focused"] for step in out["steps"] if "focused" in step] == [["div", "mc-tk-search"]]
    assert [step["prevented"] for step in out["steps"] if "keyon" in step or "key" in step] == [False, False, True]


@needs_node
@pytest.mark.parametrize("query", ["", "  "])
def test_escape_blurs_empty_ticket_search_without_redrawing(tmp_path: Path, counted: dict, query: str) -> None:
    actions = [["focus", ["id", "mc-tk-search"]], ["snap", ["mc-tk-body"]]]
    if query:
        actions += [["type", query], ["view", None], ["snap", ["mc-tk-body"]],
                    ["keyon", "Escape"], ["focused", "id"], ["snap", ["mc-tk-body"]]]
    actions += [["view", None], ["keyon", "Escape"], ["view", None], ["focused", "id"]]
    out = run_harness(
        tmp_path, VIEW_HARNESS, render_static_assets(counted)["app.js"], counted, "tickets",
        ["mc-tk-views", "mc-tk-search", "mc-tk-body"], actions,
    )
    views = _views(out)
    assert [state["searchValue"] for state in views] == ([query] if query else []) + ["", ""]
    assert views[-1]["samePanes"]
    assert views[-1]["fetches"] == views[0]["fetches"]
    assert all(state["view"] == "board" and state["pressed"] == [["board", "true"], ["table", "false"], ["tree", "false"]]
               for state in views)
    assert [step["focused"] for step in out["steps"] if "focused" in step] == (
        [["div", "mc-tk-search"]] if query else []
    ) + ["BODY"]
    assert all(step["prevented"] for step in out["steps"] if "keyon" in step)
    expected_body = _panel_body(render_page(counted, "tickets.html"))
    assert all(step["snap"]["mc-tk-body"] == expected_body for step in out["steps"] if "snap" in step)
    assert out["html"]["mc-tk-body"] == expected_body


HELD_HARNESS = POLL_HARNESS.replace(
    "  return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(status)}); };",
    "  const res = {ok: true, status: 200, json: () => Promise.resolve(status)};\n"
    "  return new Promise(resolve => held.push(() => resolve(res))); };\n"
    "const held = [];",
).replace(
    "eval(script);",
    "for (const [repo, pressed, text] of JSON.parse(actionsText)[0][1]) {\n"
    "  const b = new Node('button'); b.className = 'mc-tk-btn'; b.attrs.type = 'button';\n"
    "  b.attrs['data-tk-project'] = repo; b.attrs['aria-pressed'] = pressed; b._text = text;\n"
    "  ids['mc-tk-projects'].appendChild(b);\n"
    "}\n"
    "eval(script);",
).replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'release') {\n"
    "      steps.push({pressed: ids['mc-tk-projects'].children\n"
    "        .filter(b => b.attrs['aria-pressed'] === 'true').map(b => b.attrs['data-tk-project'])});\n"
    "      held.splice(0).forEach(fn => fn());\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "    } else if (kind === 'poll') {",
)


@needs_node
def test_a_project_chip_clicked_before_the_first_poll_answers_still_filters(tmp_path: Path, counted: dict) -> None:
    project = "maxharris1/cleffy"
    served = _group(render_page(counted, "tickets.html"), "mc-tk-projects")
    chips = re.findall(r'data-tk-project="([^"]*)" aria-pressed="(\w+)">([^<]*)<', served)
    assert len(chips) == 5
    out = run_harness(
        tmp_path, HELD_HARNESS, render_static_assets(counted)["app.js"], counted, "tickets",
        ["mc-tk-count", "mc-tk-projects", "mc-tk-states", "mc-tk-body"],
        [["seed", chips], ["press", ["data-tk-project", project]], ["release", None]],
    )
    assert out["fetches"] == 1
    assert out["steps"] == [{"pressed": [project]}]
    pressed = re.findall(r'data-tk-project="([^"]*)" aria-pressed="true"', out["html"]["mc-tk-projects"])
    assert pressed == [project]
    shown = set(re.findall(r'data-card="([^"]*)"', out["html"]["mc-tk-body"]))
    assert shown and all(key.startswith(project + "#") for key in shown)
    assert _shown_counts(out["html"]["mc-tk-states"]) == _file_counts(_written(tmp_path, counted), project)


ARTBOARD_SAMPLES = (
    "1,604", "1,364", "1,348", "1,354",
    "AUT-2285", "AUT-2283", "AUT-2478", "AUT-2287", "AUT-2129", "AUT-2281", "AUT-2550", "AUT-1971",
    "factory#2112", "factory#2092", "factory#1587", "factory#2045", "factory#2125", "factory#786",
    "PR #2131", "PR #1507", "Ten planned", "factory#470", "[title]", "maxharris1", "12 tickets, same path",
)


def _visible_text(markup: str) -> str:
    clean = re.sub(r"<script\b[^>]*>.*?</script>", "", markup, flags=re.S)
    clean = re.sub(r"<style\b[^>]*>.*?</style>", "", clean, flags=re.S)
    return re.sub(r"<[^>]+>", " ", clean)


def test_ac5_folded_log_groups_identical_non_running_paths_and_lists_tickets(seeded: dict) -> None:
    snap = _folded_snapshot(seeded)
    html = render_page(snap, "tickets.html")
    log_body = _div_body(html, "mc-tk-log-body")
    shipped_body = _div_body(html, "mc-tk-shipped-body")
    assert "<canvas" not in log_body and "<canvas" not in shipped_body

    folds = re.findall(r'<details class="mc-tk-fold" data-fold="[^"]*">(.*?)</details>', log_body, flags=re.S)
    assert len(folds) == 1
    fold = folds[0]
    assert "3 tickets, same path" in fold
    assert "1h 00m to 4h 00m ago" in fold
    summary_text = _visible_text(re.search(r"<summary[^>]*>(.*?)</summary>", fold, flags=re.S).group(1))
    for bot in ("claude", "codex", "cursor"):
        assert bot not in summary_text
    for repo, tid in (("maxharris1/cleffy", "302"), ("maxharris1/cleffy", "303"), ("maxharris1/factory", "304")):
        href = ticket_page_href({"repo": repo, "ticket_id": tid})
        assert f'href="{href}"' in fold
        assert f'data-ticket="{repo}#{tid}"' in fold

    unfolded = re.findall(r'<div class="mc-tk-log-row" data-thread="([^"]+)">', log_body)
    assert unfolded == [
        "maxharris1/cleffy#301",
        "maxharris1/factory#305",
        "maxharris1/cleffy#501",
    ]
    assert "maxharris1" not in _visible_text(log_body)
    assert "on alice" in _visible_text(log_body)


@needs_node
def test_ac5_log_filters_project_and_search_narrow_and_refold_the_log(tmp_path: Path, seeded: dict) -> None:
    snap = _folded_snapshot(seeded)
    script = render_static_assets(snap)["app.js"]
    ids = [
        "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
        "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-log-filters", "mc-tk-log-body", "mc-tk-search",
    ]
    out_needs = run_harness(
        tmp_path / "needs", POLL_HARNESS, script, snap, "tickets", ids,
        [["press", ["data-tk-log", "needs"]]],
    )
    assert "3 tickets, same path" in out_needs["html"]["mc-tk-log-body"]
    assert re.findall(r'data-thread="([^"]+)"', out_needs["html"]["mc-tk-log-body"]) == ["maxharris1/factory#305"]

    out_shipped = run_harness(
        tmp_path / "shipped", POLL_HARNESS, script, snap, "tickets", ids,
        [["press", ["data-tk-log", "shipped"]]],
    )
    assert "tickets, same path" not in out_shipped["html"]["mc-tk-log-body"]
    assert re.findall(r'data-thread="([^"]+)"', out_shipped["html"]["mc-tk-log-body"]) == ["maxharris1/cleffy#501"]

    out_wakes = run_harness(
        tmp_path / "wakes", POLL_HARNESS, script, snap, "tickets", ids,
        [["press", ["data-tk-log", "wakes"]]],
    )
    assert re.findall(r'data-thread="([^"]+)"', out_wakes["html"]["mc-tk-log-body"]) == ["maxharris1/cleffy#501"]

    out_proj = run_harness(
        tmp_path / "proj", POLL_HARNESS, script, snap, "tickets", ids,
        [["press", ["data-tk-project", "maxharris1/cleffy"]]],
    )
    assert "2 tickets, same path" in out_proj["html"]["mc-tk-log-body"]
    assert "maxharris1/factory#304" not in out_proj["html"]["mc-tk-log-body"]

    out_search = run_harness(
        tmp_path / "search", POLL_HARNESS, script, snap, "tickets", ids,
        [["focus", ["id", "mc-tk-search"]], ["type", "deliverable 1"]],
    )
    assert re.findall(r'data-thread="([^"]+)"', out_search["html"]["mc-tk-log-body"]) == ["maxharris1/cleffy#501"]


@needs_node
def test_shipped_shelf_and_interactive_state_filters(tmp_path: Path, seeded: dict) -> None:
    snap = _folded_snapshot(seeded)
    html = render_page(snap, "tickets.html")
    assert _panel_count(html, "mc-tk-shipped-count") == "12 · 9 merged · 3 handed off"
    shipped_body = _div_body(html, "mc-tk-shipped-body")
    assert shipped_body.count('class="mc-tk-tile"') == 12
    assert '<summary class="mc-tk-btn">2 earlier</summary>' in shipped_body

    script = render_static_assets(snap)["app.js"]
    ids = [
        "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
        "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-shipped", "mc-tk-log-filters", "mc-tk-log-body",
    ]
    out_stopped = run_harness(
        tmp_path / "stopped", POLL_HARNESS, script, snap, "tickets", ids,
        [["press", ["data-tk-state", "stopped"]]],
    )
    phases = re.findall(r'data-phase="([^"]+)"', out_stopped["html"]["mc-tk-body"])
    assert phases == ["Stop"]
    assert re.findall(r'data-row="([^"]+)"', out_stopped["html"]["mc-tk-body"]) == ["maxharris1/cleffy#390"]

    harness_open = POLL_HARNESS.replace(
        "    } else if (kind === 'poll') {",
        "    } else if (kind === 'earlier-open') {\n"
        "      const det = find(ids['mc-tk-shipped-body'], n => n.attrs['data-earlier'] === '1');\n"
        "      steps.push({earlierOpen: !!(det && det.open)});\n"
        "    } else if (kind === 'poll') {",
    )
    out_shipped = run_harness(
        tmp_path / "shipped-btn", harness_open, script, snap, "tickets", ids,
        [["earlier-open", None], ["press", ["data-tk-state", "shipped"]], ["earlier-open", None]],
    )
    assert out_shipped["steps"] == [{"earlierOpen": False}, {"earlierOpen": True}]


@needs_node
def test_table_renders_six_columns_no_title_recorded_and_more_button(tmp_path: Path, seeded: dict) -> None:
    snap = _folded_snapshot(seeded)
    html = render_page(snap, "tickets.html")
    body = _panel_body(html)
    table_match = re.search(r'<table class="mc-tk-table">(.*?)</table>', body, flags=re.S)
    assert table_match
    headers = re.findall(r"<th[^>]*>([^<]*)</th>", table_match.group(1))
    assert headers == ["ticket", "what it is", "where it is", "waiting on", "round", "in this state"]
    assert "no title recorded" in table_match.group(1)
    assert "[title]" not in body
    all_rows = re.findall(r'<tr class="mc-tk-row[^"]*" data-row="([^"]+)"( hidden)?>', table_match.group(1))
    assert len(all_rows) == 17
    assert sum(1 for _k, h in all_rows if not h) == 14
    assert sum(1 for _k, h in all_rows if h) == 3
    assert 'data-tk-tmore="1">3 more</button>' in body

    later = copy.deepcopy(snap)
    later["generated_at_epoch"] += 5
    script = render_static_assets(snap)["app.js"]
    out = run_harness(
        tmp_path, POLL_HARNESS, script, snap, "tickets",
        ["mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states"],
        [["press", ["data-tk-tmore", "1"]], ["poll", later]],
    )
    expanded = re.findall(r'<tr class="mc-tk-row[^"]*" data-row="([^"]+)"( hidden)?>', out["html"]["mc-tk-body"])
    assert len(expanded) == 17 and all(not h for _k, h in expanded)
    assert 'data-tk-tmore="1"' not in out["html"]["mc-tk-body"]


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "busy", "folded"])
def test_ac7_no_artboard_sample_placeholder_or_new_tag_is_rendered(
    tmp_path: Path, request, seeded: dict, case: str
) -> None:
    snap = _folded_snapshot(seeded) if case == "folded" else request.getfixturevalue(case)
    server_html = render_page(snap, "tickets.html")
    server_text = _visible_text(server_html)
    assert not re.search(r"\[[^\]]*\]", server_text), (case, re.search(r"\[[^\]]*\]", server_text))
    assert not re.search(r"\bNEW\b", server_text), case
    for sample in ARTBOARD_SAMPLES:
        assert sample not in server_text, (case, sample)

    script = render_static_assets(snap)["app.js"]
    ids = [
        "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
        "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-log-filters", "mc-tk-log-body",
    ]
    out = run_harness(tmp_path, POLL_HARNESS, script, snap, "tickets", ids, [])
    script_text = " ".join(
        [out["text"][k] for k in ("mc-tk-count", "mc-tk-shipped-count")]
        + [_visible_text(out["html"][k]) for k in ids if k not in ("mc-tk-count", "mc-tk-shipped-count")]
    )
    assert not re.search(r"\[[^\]]*\]", script_text), (case, re.search(r"\[[^\]]*\]", script_text))
    assert not re.search(r"\bNEW\b", script_text), case
    for sample in ARTBOARD_SAMPLES:
        assert sample not in script_text, (case, sample)


def _python311_syntax_errors(source: str, label: str) -> list[str]:
    errors: list[str] = []
    try:
        ast.parse(source, filename=label, feature_version=(3, 11))
    except SyntaxError as exc:
        return [f"{label}:{exc.lineno}: {exc.msg}"]
    fstart = getattr(tokenize, "FSTRING_START", None)
    fmiddle = getattr(tokenize, "FSTRING_MIDDLE", None)
    fend = getattr(tokenize, "FSTRING_END", None)
    if fstart is None:
        return errors
    fstack: list[tuple[str, int, int]] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        ttype, tstr, (sline, _), _, _ = tok
        if ttype == fstart:
            quote = tstr.lstrip("fFrRuUbB")
            for pq, pline, pdepth in fstack:
                if pdepth > 0 and pq in tstr:
                    errors.append(f"{label}:{sline}: nested f-string {tstr!r} reuses {pq!r} from line {pline}")
            fstack.append((quote, sline, 0))
        elif ttype == fend:
            if fstack:
                fstack.pop()
        elif fstack:
            quote, fline, depth = fstack[-1]
            if ttype == tokenize.OP and tstr == "{":
                fstack[-1] = (quote, fline, depth + 1)
            elif ttype == tokenize.OP and tstr == "}":
                fstack[-1] = (quote, fline, max(0, depth - 1))
            elif depth > 0:
                if ttype == tokenize.COMMENT:
                    errors.append(f"{label}:{sline}: comment inside f-string expression")
                elif ttype == tokenize.NL and len(quote) == 1:
                    errors.append(f"{label}:{sline}: newline inside single-quoted f-string expression")
                elif ttype == tokenize.STRING:
                    for pq, pline, pdepth in fstack:
                        if pdepth > 0 and pq in tstr:
                            errors.append(f"{label}:{sline}: string {tstr!r} reuses f-string quote {pq!r} from line {pline}")
                if "\\" in tstr and ttype != fmiddle:
                    errors.append(f"{label}:{sline}: backslash inside f-string expression: {tstr!r}")
    return errors


def test_lib_and_bin_are_python_311_syntax_compatible() -> None:
    root = Path(__file__).resolve().parents[1]
    targets = sorted((root / "lib").rglob("*.py")) + [root / "bin" / "orch", root / "bin" / "skill-probe"]
    assert targets
    errors: list[str] = []
    for path in targets:
        errors.extend(_python311_syntax_errors(path.read_text(encoding="utf-8"), str(path.relative_to(root))))
    assert not errors, "\n".join(errors)


def test_dashboard_pages_compile_on_python_311() -> None:
    python = shutil.which("python3.11")
    if python is None:
        assert not os.environ.get("GITHUB_ACTIONS"), "the CI test job installs Python 3.11"
        pytest.skip("no Python 3.11 here")
    pages_dir = Path(__file__).resolve().parents[1] / "lib" / "dashboard_pages"
    assert any(pages_dir.glob("*.py"))
    script = (
        "import pathlib, sys\n"
        "errors = []\n"
        "for path in sorted(pathlib.Path(sys.argv[1]).glob('*.py')):\n"
        "    try:\n"
        "        compile(path.read_text(encoding='utf-8'), str(path), 'exec')\n"
        "    except SyntaxError as exc:\n"
        "        errors.append(f'{path.name}:{exc.lineno}: {exc.msg}')\n"
        "if errors:\n"
        "    print('\\n'.join(errors))\n"
        "    raise SystemExit(1)\n"
    )
    result = subprocess.run([python, "-c", script, str(pages_dir)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


HELD_DETAILS_HARNESS = POLL_HARNESS.replace(
    "  return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(status)}); };",
    "  const res = {ok: true, status: 200, json: () => Promise.resolve(status)};\n"
    "  return new Promise(resolve => held.push(() => resolve(res))); };\n"
    "const held = [];",
).replace(
    "eval(script);",
    "const seedArg = JSON.parse(actionsText).find(([k]) => k === 'seed-details')[1];\n"
    "if (seedArg.foldKey) {\n"
    "  const rows = new Node('div'); rows.className = 'mc-tk-log-rows';\n"
    "  const det = new Node('details'); det.className = 'mc-tk-fold'; det.attrs['data-fold'] = seedArg.foldKey;\n"
    "  det.open = !!seedArg.foldPreOpen;\n"
    "  det.appendChild(new Node('summary')); rows.appendChild(det); ids['mc-tk-log-body'].appendChild(rows);\n"
    "}\n"
    "if (seedArg.morePhase) {\n"
    "  const det = new Node('details'); det.className = 'mc-tk-more'; det.attrs['data-more'] = seedArg.morePhase;\n"
    "  det.open = false; det.appendChild(new Node('summary')); ids['mc-tk-body'].appendChild(det);\n"
    "}\n"
    "if (seedArg.earlier) {\n"
    "  const det = new Node('details'); det.className = 'mc-tk-earlier'; det.attrs['data-earlier'] = '1';\n"
    "  det.open = false; det.appendChild(new Node('summary')); ids['mc-tk-shipped-body'].appendChild(det);\n"
    "}\n"
    "if (seedArg.tmore) {\n"
    "  const btn = new Node('button'); btn.className = 'mc-tk-btn mc-tk-tmore'; btn.attrs.type = 'button';\n"
    "  btn.attrs['data-tk-tmore'] = '1'; ids['mc-tk-body'].appendChild(btn);\n"
    "}\n"
    "if (seedArg.logMoreKey) {\n"
    "  const btn = new Node('button'); btn.className = 'mc-tk-log-more'; btn.attrs.type = 'button';\n"
    "  btn.attrs['data-tk-log-more'] = seedArg.logMoreKey; ids['mc-tk-log-body'].appendChild(btn);\n"
    "}\n"
    "if (seedArg.searchValue && ids['mc-tk-search']) {\n"
    "  ids['mc-tk-search'].value = seedArg.searchValue;\n"
    "}\n"
    "eval(script);",
).replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'seed-details') {\n"
    "    } else if (kind === 'toggle-attr') {\n"
    "      const node = find(body, n => n.attrs[arg[0]] === arg[1]);\n"
    "      if (!node) throw new Error('no details: ' + JSON.stringify(arg));\n"
    "      node.open = !!arg[2];\n"
    "      fire(node, 'toggle');\n"
    "      steps.push({toggled: [arg[0], node.open]});\n"
    "    } else if (kind === 'release-details') {\n"
    "      const beforeFold = find(ids['mc-tk-log-body'], n => 'data-fold' in n.attrs);\n"
    "      const beforeKey = beforeFold ? beforeFold.attrs['data-fold'] : null;\n"
    "      const openedInitial = !!(beforeFold && beforeFold.open);\n"
    "      held.splice(0).forEach(fn => fn());\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
    "      const afterFold = find(ids['mc-tk-log-body'], n => 'data-fold' in n.attrs);\n"
    "      const afterMore = find(ids['mc-tk-body'], n => n.attrs['data-more'] === 'Build');\n"
    "      const afterEarlier = find(ids['mc-tk-shipped-body'], n => n.attrs['data-earlier'] === '1');\n"
    "      steps.push({\n"
    "        openedInitial,\n"
    "        sameKey: !!(afterFold && afterFold.attrs['data-fold'] === beforeKey),\n"
    "        openAfterPoll: !!(afterFold && afterFold.open),\n"
    "        moreOpenAfterPoll: !!(afterMore && afterMore.open),\n"
    "        earlierOpenAfterPoll: !!(afterEarlier && afterEarlier.open),\n"
    "      });\n"
    "    } else if (kind === 'poll') {",
)


@needs_node
def test_f1_server_rendered_details_opened_before_first_poll_survive_poll(
    tmp_path: Path, seeded: dict
) -> None:
    snap = _folded_snapshot(seeded)
    server_html = render_page(snap, "tickets.html")
    fold_match = re.search(r'<details class="mc-tk-fold" data-fold="([^"]*)"', server_html)
    assert fold_match, server_html
    fold_key = fold_match.group(1).replace("&quot;", '"').replace("&amp;", "&")
    script = render_static_assets(snap)["app.js"]
    ids = [
        "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
        "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-log-filters", "mc-tk-log-body",
    ]

    out = run_harness(
        tmp_path / "open", HELD_DETAILS_HARNESS, script, snap, "tickets", ids,
        [
            ["seed-details", {"foldKey": fold_key, "morePhase": "Build", "earlier": True, "tmore": True}],
            ["toggle-attr", ["data-fold", fold_key, True]],
            ["toggle-attr", ["data-more", "Build", True]],
            ["toggle-attr", ["data-earlier", "1", True]],
            ["press", ["data-tk-tmore", "1"]],
            ["release-details", None],
        ],
    )
    assert out["steps"][-1] == {
        "openedInitial": True,
        "sameKey": True,
        "openAfterPoll": True,
        "moreOpenAfterPoll": True,
        "earlierOpenAfterPoll": True,
    }
    assert 'data-tk-tmore="1"' not in out["html"]["mc-tk-body"]

    out_reclosed = run_harness(
        tmp_path / "reclosed", HELD_DETAILS_HARNESS, script, snap, "tickets", ids,
        [
            ["seed-details", {"foldKey": fold_key}],
            ["toggle-attr", ["data-fold", fold_key, True]],
            ["toggle-attr", ["data-fold", fold_key, False]],
            ["release-details", None],
        ],
    )
    assert out_reclosed["steps"][-1]["openedInitial"] is False
    assert out_reclosed["steps"][-1]["sameKey"] is True
    assert out_reclosed["steps"][-1]["openAfterPoll"] is False

    out_preopen = run_harness(
        tmp_path / "preopen", HELD_DETAILS_HARNESS, script, snap, "tickets", ids,
        [
            ["seed-details", {"foldKey": fold_key, "foldPreOpen": True}],
            ["release-details", None],
        ],
    )
    assert out_preopen["steps"][-1]["openedInitial"] is True
    assert out_preopen["steps"][-1]["sameKey"] is True
    assert out_preopen["steps"][-1]["openAfterPoll"] is True


@needs_node
def test_f2_waiting_threads_keep_state_and_approver_distinct_and_render_actual_owner(
    tmp_path: Path,
) -> None:
    db = tmp_path / "orch.db"
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    make_db(db)
    with sqlite3.connect(db) as c:
        add_ticket(c, "owner/widget", "1", state="awaiting-ok")
        add_ticket(c, "owner/widget", "2", state="merge-queue")
        add_ticket(c, "owner/widget", "3", state="awaiting-ok")
        add_ticket(c, "owner/widget", "4", state="merge-queue")
        c.executemany(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("owner/widget", "1", "h1", "alice", "label", "c1", NOW - 300),
                ("owner/widget", "2", "h2", "bob", "label", "c2", NOW - 240),
                ("owner/widget", "3", "h3", "alice", "label", "c3", NOW - 180),
                ("owner/widget", "4", "h4", "alice", "label", "c4", NOW - 120),
            ],
        )
        c.execute("UPDATE ticket_state SET queue_hold_head = 'h2' WHERE repo = 'owner/widget' AND ticket_id = '2'")
        c.execute("UPDATE ticket_state SET queue_hold_head = 'h4' WHERE repo = 'owner/widget' AND ticket_id = '4'")
    snap = collect_snapshot(db, log, now=NOW)
    got_threads = [(t["ticket_id"], t["now"]["state"], t["now"]["waiting_on"]) for t in snap["relay"]["threads"]]
    assert sorted(got_threads) == [
        ("1", "awaiting-ok", "alice"),
        ("2", "merge-queue", "bob"),
        ("3", "awaiting-ok", "alice"),
        ("4", "merge-queue", "alice"),
    ]

    server_html = render_page(snap, "tickets.html")
    server_log = _div_body(server_html, "mc-tk-log-body")
    server_body = _panel_body(server_html)

    script = render_static_assets(snap)["app.js"]
    ids = [
        "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
        "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-log-filters", "mc-tk-log-body",
    ]
    out = run_harness(tmp_path / "node", POLL_HARNESS, script, snap, "tickets", ids, [])
    assert out["html"]["mc-tk-log-body"] == server_log
    assert out["html"]["mc-tk-body"] == server_body

    folds = re.findall(r'<details class="mc-tk-fold" data-fold="[^"]*">(.*?)</details>', server_log, flags=re.S)
    assert len(folds) == 1
    assert "2 tickets, same path" in folds[0]
    assert "on alice" in _visible_text(folds[0])
    assert sorted(re.findall(r'data-ticket="([^"]+)"', folds[0])) == ["owner/widget#1", "owner/widget#3"]

    rows = dict(re.findall(
        r'<div class="mc-tk-log-row" data-thread="([^"]+)">(.*?)</div>',
        server_log,
        flags=re.S,
    ))
    assert sorted(rows) == ["owner/widget#2", "owner/widget#4"]
    assert "on bob" in _visible_text(rows["owner/widget#2"])
    assert "on alice" in _visible_text(rows["owner/widget#4"])
    assert "on you" not in _visible_text(server_log)

    view = tickets.view_model(snap)
    by_row = {r.key: r for r in view.rows}
    assert by_row["owner/widget#1"].wait_text == "alice · merge OK"
    assert by_row["owner/widget#2"].wait_text == "bob · merge OK"
    by_card = {c.key: c for col in view.columns for c in (*col.shown, *col.more)}
    assert by_card["owner/widget#1"].status == "on alice"
    assert by_card["owner/widget#2"].status == "on bob"


@needs_node
def test_f1_pre_poll_log_more_and_search_value_survive_poll(tmp_path: Path, seeded: dict) -> None:
    snap = _folded_snapshot(seeded)
    target = next(t for t in snap["relay"]["threads"] if t["ticket_id"] == "305")
    target["handoffs"] = [
        {"action": f"step-{i}", "recipient": "claude", "kind": "handoff", "age_seconds": 3000 - i * 100}
        for i in range(6)
    ]
    script = render_static_assets(snap)["app.js"]
    ids = [
        "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
        "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-log-filters", "mc-tk-log-body", "mc-tk-search",
    ]
    out_log = run_harness(
        tmp_path / "log-more", HELD_DETAILS_HARNESS, script, snap, "tickets", ids,
        [
            ["seed-details", {"logMoreKey": "maxharris1/factory#305"}],
            ["press", ["data-tk-log-more", "maxharris1/factory#305"]],
            ["release-details", None],
        ],
    )
    assert 'data-tk-log-more="maxharris1/factory#305"' in out_log["html"]["mc-tk-log-body"]
    assert 'aria-expanded="true"' in out_log["html"]["mc-tk-log-body"]
    assert "mc-tk-log-early" not in out_log["html"]["mc-tk-log-body"]

    out_search = run_harness(
        tmp_path / "search", HELD_DETAILS_HARNESS, script, snap, "tickets", ids,
        [
            ["seed-details", {"searchValue": "deliverable 1"}],
            ["release-details", None],
        ],
    )
    assert re.findall(r'data-thread="([^"]+)"', out_search["html"]["mc-tk-log-body"]) == ["maxharris1/cleffy#501"]


@needs_node
def test_f2_handoff_kind_and_stale_job_state_do_not_fold_together(tmp_path: Path, seeded: dict) -> None:
    snap = _folded_snapshot(seeded)
    job = snap["running"][0]
    snap["running"] = [
        dict(job, job="j-stale", repo="maxharris1/cleffy", ticket_id="601", action="review",
             recipient="codex", job_state="stale", stale_cause="runner-gone", heartbeat_age_seconds=300),
        dict(job, job="j-dead", repo="maxharris1/cleffy", ticket_id="602", action="review",
             recipient="codex", job_state="dead", stale_cause="runner-gone", heartbeat_age_seconds=400),
    ]
    snap["relay"]["threads"] = [
        {
            "repo": "maxharris1/cleffy", "ticket_id": "601", "source": "#601", "pr": None,
            "handoffs": [{"action": "build", "recipient": "claude", "kind": "handoff", "age_seconds": 600}],
            "verdicts": [],
            "now": {"kind": "idle", "state": "review", "stopped_in": None,
                    "age_seconds": 300, "how": None, "waiting_on": None},
        },
        {
            "repo": "maxharris1/cleffy", "ticket_id": "602", "source": "#602", "pr": None,
            "handoffs": [{"action": "build", "recipient": "claude", "kind": "handoff", "age_seconds": 650}],
            "verdicts": [],
            "now": {"kind": "idle", "state": "review", "stopped_in": None,
                    "age_seconds": 400, "how": None, "waiting_on": None},
        },
        {
            "repo": "maxharris1/cleffy", "ticket_id": "603", "source": "#603", "pr": None,
            "handoffs": [{"action": "review", "recipient": "codex", "kind": "handoff", "age_seconds": 700}],
            "verdicts": [],
            "now": {"kind": "idle", "state": "review", "stopped_in": None,
                    "age_seconds": 500, "how": None, "waiting_on": None},
        },
        {
            "repo": "maxharris1/cleffy", "ticket_id": "604", "source": "#604", "pr": None,
            "handoffs": [{"action": "review", "recipient": "codex", "kind": "bot_to_bot", "age_seconds": 750}],
            "verdicts": [],
            "now": {"kind": "idle", "state": "review", "stopped_in": None,
                    "age_seconds": 550, "how": None, "waiting_on": None},
        },
    ]
    server_log = _div_body(render_page(snap, "tickets.html"), "mc-tk-log-body")
    assert "tickets, same path" not in server_log
    assert sorted(re.findall(r'data-thread="([^"]+)"', server_log)) == [
        "maxharris1/cleffy#601",
        "maxharris1/cleffy#602",
        "maxharris1/cleffy#603",
        "maxharris1/cleffy#604",
    ]
    script = render_static_assets(snap)["app.js"]
    ids = [
        "mc-tk-count", "mc-tk-views", "mc-tk-body", "mc-tk-projects", "mc-tk-states",
        "mc-tk-shipped-count", "mc-tk-shipped-body", "mc-tk-log-filters", "mc-tk-log-body",
    ]
    out = run_harness(tmp_path, POLL_HARNESS, script, snap, "tickets", ids, [])
    assert out["html"]["mc-tk-log-body"] == server_log


@needs_node
def test_qa_lanes_render_after_card_link_on_shown_and_overflow_cards_and_match_script(
    tmp_path: Path, seeded: dict,
) -> None:
    snap = _overflow_snapshot(seeded)
    run_id = "aaaa1111bbbb2222cccc3333dddd4444"
    run_parts = [run_id[:16], run_id[16:]]
    lane_1 = "11223344556677889900aabbccddeeff"
    lane_2 = "ffeeddccbbaa00998877665544332211"
    lane_more = "00112233445566778899aabbccddeeff"
    lane_orphan = "abcdef0123456789abcdef0123456789"
    snap["qa"] = {
        "runs": [],
        "lanes": [
            {"repo": "MAXHARRIS1/CLEFFY", "ticket_id": "1", "run": run_parts, "lane": [lane_1[:16], lane_1[16:]],
             "lane_no": 1, "runner": "local-docker", "state": "running", "agent_url": None, "has_stream": True},
            {"repo": "maxharris1/cleffy", "ticket_id": "1", "run": run_parts, "lane": [lane_2[:16], lane_2[16:]],
             "lane_no": 2, "runner": "cursor-cloud", "state": "reported", "agent_url": None, "has_stream": True},
            {"repo": "maxharris1/cleffy", "ticket_id": "4", "run": run_parts, "lane": [lane_more[:16], lane_more[16:]],
             "lane_no": 3, "runner": "claude-cloud", "state": "reported", "agent_url": None, "has_stream": False},
            {"repo": None, "ticket_id": None, "run": run_parts, "lane": [lane_orphan[:16], lane_orphan[16:]],
             "lane_no": 6, "runner": "local-docker", "state": "gap", "agent_url": None, "has_stream": False},
            {"repo": "maxharris1/cleffy", "ticket_id": "1", "run": run_parts, "lane": None,
             "lane_no": 4, "runner": "local-docker", "state": "running", "agent_url": None, "has_stream": True},
            {"repo": "maxharris1/cleffy", "ticket_id": "1", "run": run_parts, "lane": ["BADHEX0000000000", "0123456789abcdef"],
             "lane_no": 5, "runner": "local-docker", "state": "running", "agent_url": None, "has_stream": True},
            {"repo": "maxharris1/cleffy", "ticket_id": "1", "run": None, "lane": [lane_1[:16], lane_1[16:]],
             "lane_no": 7, "runner": "local-docker", "state": "running", "agent_url": None, "has_stream": True},
        ],
    }

    build = {col.phase: col for col in tickets.view_model(snap).columns}["Build"]
    shown_by_key = {card.key: card for card in build.shown}
    more_by_key = {card.key: card for card in build.more}
    assert [lane["lane_no"] for lane in shown_by_key["maxharris1/cleffy#1"].qa_lanes] == [1, 2]
    assert shown_by_key["maxharris1/cleffy#2"].qa_lanes == ()
    assert [lane["lane_no"] for lane in more_by_key["maxharris1/cleffy#4"].qa_lanes] == [3]

    server_body = _panel_body(render_page(snap, "tickets.html"))
    script = render_static_assets(snap)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, snap, "tickets", ["mc-tk-body"], [])
    assert out["html"]["mc-tk-body"] == server_body

    assert server_body.count('class="mc-tk-qa"') == 2
    assert "data-drawer-job" not in server_body
    assert lane_orphan not in server_body
    assert "BADHEX0000000000" not in server_body
    assert "Lane 4" not in server_body and "Lane 7" not in server_body
    assert re.search(
        r'<div class="mc-tk-item" data-card="maxharris1/cleffy#1">'
        r'<a [^>]*>(?:(?!<button).)*?</a>'
        rf'<div class="mc-tk-qa">'
        rf'<a class="qa-lane-link" href="ticket\.html#t=MAXHARRIS1%2FCLEFFY%231&amp;qa={run_id}&amp;lane=1">Lane 1 · running</a>'
        rf'<a class="qa-lane-link" href="ticket\.html#t=maxharris1%2Fcleffy%231&amp;qa={run_id}&amp;lane=2">Lane 2 · reported</a>'
        r'</div></div>',
        server_body,
        flags=re.S,
    )
    assert re.search(
        r'<div class="mc-tk-more-list">.*?'
        r'<div class="mc-tk-item" data-card="maxharris1/cleffy#4">'
        r'<a [^>]*>(?:(?!<button).)*?</a>'
        rf'<div class="mc-tk-qa">'
        rf'<a class="qa-lane-link" href="ticket\.html#t=maxharris1%2Fcleffy%234&amp;qa={run_id}&amp;lane=3">Lane 3 · reported</a>'
        r'</div></div>',
        server_body,
        flags=re.S,
    )
    assert re.search(
        r'<div class="mc-tk-item" data-card="maxharris1/cleffy#2"><a [^>]*>(?:(?!mc-tk-qa).)*?</a></div>',
        server_body,
        flags=re.S,
    )
