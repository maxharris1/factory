from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from lib.dashboard import render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_page import render_page
from lib.dashboard_pages import mc_shell, tickets2
from lib.dashboard_pages.common import ticket_page_href
from lib.dashboard_pages.shell import LIVE_PAGES
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_layout import needs_node, run_harness
from tests.test_dashboard_mc_shell import busy as mc_busy
from tests.test_dashboard_mc_shell import empty as mc_empty
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_static import _serve

seeded = mc_seeded
empty = mc_empty
busy = mc_busy

EXPECTED_COLUMNS = ("Ask", "Plan", "Build", "Review", "Ship", "Stopped")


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


def _panel_body(html: str) -> str:
    match = re.search(
        r'<div class="mc-tk-body" id="mc-tk-body" data-view="board">(.*?)</div></section>',
        html,
        flags=re.S,
    )
    assert match, "tickets.html renders #mc-tk-body inside #mc-tk-open"
    return match.group(1)


def _panel_count(html: str) -> str:
    match = re.search(r'<span class="count" id="mc-tk-count">([^<]*)</span>', html)
    assert match, "tickets.html renders #mc-tk-count"
    return match.group(1)


def _css_selectors(css: str) -> list[str]:
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    selectors: list[str] = []
    i, n = 0, len(stripped)
    while i < n:
        brace = stripped.find("{", i)
        if brace < 0:
            break
        prelude = stripped[i:brace].strip()
        if prelude.startswith("@media"):
            depth, j = 1, brace + 1
            while j < n and depth:
                if stripped[j] == "{":
                    depth += 1
                elif stripped[j] == "}":
                    depth -= 1
                j += 1
            selectors.extend(_css_selectors(stripped[brace + 1 : j - 1]))
            i = j
        else:
            close = stripped.find("}", brace)
            assert close > brace
            for part in prelude.split(","):
                part = part.strip()
                if part:
                    selectors.append(part)
            i = close + 1
    return selectors


def test_view_model_maps_six_columns_and_card_statuses(seeded: dict) -> None:
    snap = _overflow_snapshot(seeded)
    view = tickets2.view_model(snap)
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
    assert empty_html.count('class="mc-tk-empty"') == 6

    no_chart = copy.deepcopy(seeded)
    no_chart["statechart"] = None
    unavail_html = render_pages(no_chart)["tickets.html"]
    assert _panel_count(unavail_html) == ""
    assert '<p class="empty">statechart unavailable</p>' in _panel_body(unavail_html)


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "busy", "overflow", "no_chart"])
def test_script_matches_server_markup_across_snapshots(tmp_path: Path, request, seeded: dict, case: str) -> None:
    if case == "overflow":
        snapshot = _overflow_snapshot(seeded)
    elif case == "no_chart":
        snapshot = copy.deepcopy(seeded)
        snapshot["statechart"] = None
    else:
        snapshot = request.getfixturevalue(case)

    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "tickets", ["mc-tk-count", "mc-tk-body"], [])
    server_html = render_page(snapshot, "tickets.html")
    assert out["text"]["mc-tk-count"] == _panel_count(server_html)
    assert out["html"]["mc-tk-body"] == _panel_body(server_html)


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
        assert forbidden not in tickets2.CSS, forbidden
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "fetch(", "requestAnimationFrame("):
        assert sink not in tickets2.SCRIPT, sink


def test_ac10_tickets2_css_is_strictly_scoped_and_live_pages_have_no_tickets2_markup(seeded: dict) -> None:
    selectors = _css_selectors(tickets2.CSS)
    assert selectors, "tickets2.css defines rules"
    assert all(sel.startswith(".mc-tk") for sel in selectors), selectors

    pages = render_pages(seeded)
    for name in LIVE_PAGES:
        assert "mc-tk-" not in pages[name], name
    assert "tickets.html" in mc_shell.BUILT_SCREENS


@needs_node
def test_ac10_tickets2_renderer_does_not_run_on_live_pages(tmp_path: Path, seeded: dict) -> None:
    script = render_static_assets(seeded)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, seeded, "job", ["mc-tk-count", "mc-tk-body"], [])
    assert out["text"]["mc-tk-count"] == ""
    assert out["html"]["mc-tk-body"] == ""
