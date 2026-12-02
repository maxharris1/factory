"""The Report screen's title row and five question tiles (#2507)."""

from __future__ import annotations

import copy
import html as html_lib
import json
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from lib.dashboard import EVALS, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_evals import UNRECORDED, evals_json
from lib.dashboard_page import render_page
from lib.dashboard_pages import mc_shell, report
from lib.dashboard_pages.shell import LIVE_PAGES
from tests.test_dashboard_activity import HARNESS as POLL_HARNESS
from tests.test_dashboard_evals_view import POLLING
from tests.test_dashboard_layout import needs_node, run_harness
from tests.test_dashboard_mc_shell import empty as mc_empty
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_static import _serve
from tests.test_dashboard_tickets2 import _css_selectors

seeded = mc_seeded
empty = mc_empty

NEWEST = {
    "max-interventions": 193,
    "first-pass-approve-rate": 0.384,
    "cycle-time-p50-hours": 0.94,
    "cycle-time-p90-hours": 3.27,
    "productive-cost-usd": 5690.76,
    "wasted-cost-usd": 140.82,
}
OLDER = {
    "max-interventions": 7,
    "first-pass-approve-rate": 0.5,
    "cycle-time-p50-hours": 2.0,
    "cycle-time-p90-hours": 9.0,
    "productive-cost-usd": 10.0,
    "wasted-cost-usd": 90.0,
}
TELEMETRY = {
    "state": "ok",
    "window_days": 7,
    "totals": {"jobs": 2210, "tokens_in": 0, "tokens_cached": 0, "tokens_out": 0, "cost_usd": 3111.354,
               "priced_jobs": 1400, "unmetered_jobs": 0},
    "spend": {"productive_usd": 0.0, "wasted_usd": 0.0, "estimated_total_usd": 0.0},
    "by_harness": [
        {"name": "claude", "jobs": 1400, "tokens_in": 0, "tokens_cached": 0, "tokens_out": 0, "cost_usd": 3111.354,
         "priced_jobs": 1400, "unmetered_jobs": 0},
        {"name": "codex", "jobs": 810, "tokens_in": 0, "tokens_cached": 0, "tokens_out": 0, "cost_usd": 0.0,
         "priced_jobs": 0, "unmetered_jobs": 0},
    ],
    "by_repo": [],
    "recent": [],
}
MORE = (
    {"max-interventions": 12, "first-pass-approve-rate": 0.41, "cycle-time-p50-hours": 1.5,
     "cycle-time-p90-hours": 6.0, "productive-cost-usd": 1234.565, "wasted-cost-usd": 33.335},
    {"max-interventions": 40, "first-pass-approve-rate": 0.4, "cycle-time-p50-hours": 1.2,
     "cycle-time-p90-hours": 4.4, "productive-cost-usd": 999.999, "wasted-cost-usd": 0.125},
    {"max-interventions": 3, "first-pass-approve-rate": 0.39, "cycle-time-p50-hours": 3.0,
     "cycle-time-p90-hours": 8.0, "productive-cost-usd": 77.775, "wasted-cost-usd": 12.345},
)
OLDER_DOLLARS = dict(OLDER, **{"productive-cost-usd": 10.004, "wasted-cost-usd": 90.005})
KEYS = ["week", "four_weeks", "all"]
IDS = ["mc-rp-week", "mc-rp-windows", "mc-rp-tiles"]
QUESTIONS = ["Does it ship without me?", "Right the first time?", "How fast?", "What did it cost?",
             "How much was wasted?"]


def _dates(n: int) -> list[str]:
    return [(date(2026, 11, 23) - timedelta(days=7 * i)).isoformat() for i in range(n)]


def _bundle(*metrics: dict) -> dict:
    weeks = [{"week": week, "since": None, "until": None, "metrics": dict(m)}
             for week, m in zip(_dates(len(metrics)), metrics)]
    return {"schema": 1, "state": "ok" if weeks else "no snapshots", "weeks": weeks, "skipped": 0}


def _with(snapshot: dict, bundle: dict | None, telemetry: dict | None) -> dict:
    snap = copy.deepcopy(snapshot)
    snap.pop(EVALS, None)
    if bundle is not None:
        snap[EVALS] = bundle
    snap["telemetry"] = telemetry
    return snap


@pytest.fixture(scope="module")
def full(seeded: dict) -> dict:
    return _with(seeded, _bundle(NEWEST, OLDER), TELEMETRY)


@pytest.fixture(scope="module")
def five(seeded: dict) -> dict:
    return _with(seeded, _bundle(NEWEST, OLDER_DOLLARS, *MORE), TELEMETRY)


def _window(key: str) -> report.Window:
    (window,) = (w for w in report.WINDOWS if w.key == key)
    return window


def _windows_html(html: str) -> str:
    match = re.search(
        r'<div class="mc-rp-windows" id="mc-rp-windows" role="group" aria-label="Window">(.*?)</div>', html)
    assert match, "report renders #mc-rp-windows"
    return match.group(1)


def _tiles_html(html: str) -> str:
    match = re.search(r'<div class="mc-rp-tiles" id="mc-rp-tiles">(.*?</div>)</div></div>', html, flags=re.S)
    assert match, "report renders #mc-rp-tiles"
    return match.group(1)


def _week_line(html: str) -> str:
    match = re.search(r'<span class="mc-rp-week" id="mc-rp-week">([^<]*)</span>', html)
    assert match, "report renders #mc-rp-week"
    return match.group(1)


def _tiles(html: str) -> list[tuple[str, str, str]]:
    return re.findall(
        r'<div class="mc-rp-tile"><span class="mc-rp-lab">([^<]*)</span>'
        r'<span class="mc-rp-big">([^<]*)</span><span class="mc-rp-cap">([^<]*)</span></div>',
        _tiles_html(html),
    )


def _served(bundle: dict | None, epoch: float) -> dict | None:
    if bundle is None:
        return None
    return {"status": 200, "body": {**json.loads(evals_json(bundle)), "generated_at_epoch": epoch}}


def test_tiles_draw_the_newest_week_and_unknown_when_missing(full: dict, seeded: dict) -> None:
    html = report.render_main(full)
    assert _week_line(html) == "week of 2026-11-23"
    assert '<span class="mc-rp-name" aria-hidden="true">Report</span>' in html
    wasted = 140.82 / (5690.76 + 140.82)
    assert f"{round(wasted * 100)}%" == "2%"
    assert _tiles(html) == [
        ("Does it ship without me?", "193", "times Max stepped in · week of 2026-11-23"),
        ("Right the first time?", "38%", "approved on the first review · lifetime"),
        ("How fast?", "0.9 h", "median intake to ship · 3.3 h at the 90th"),
        ("What did it cost?", "$3,111.35", "last 7 days · 2,210 jobs · claude reports cost"),
        ("How much was wasted?", "2%", "$140.82 wasted of $5,831.58 spent"),
    ]

    bare = report.render_main(_with(seeded, None, None))
    assert _week_line(bare) == "No weekly report yet."
    tiles = _tiles(bare)
    assert [lab for lab, _, _ in tiles] == QUESTIONS
    assert [big for _, big, _ in tiles] == ["unknown"] * 5
    for _, _, cap in tiles:
        assert not re.search(r"\d", cap.replace("the 90th", "")), cap

    gaps = dict(NEWEST, **{"max-interventions": UNRECORDED, "cycle-time-p90-hours": None,
                           "productive-cost-usd": 0, "wasted-cost-usd": 0})
    unpriced = copy.deepcopy(TELEMETRY)
    unpriced["totals"]["priced_jobs"] = 0
    for row in unpriced["by_harness"]:
        row["priced_jobs"] = 0
    tiles = _tiles(report.render_main(_with(seeded, _bundle(gaps), unpriced)))
    assert tiles[0][1] == "unknown"
    assert tiles[2] == ("How fast?", "0.9 h", "median intake to ship · unknown at the 90th")
    assert tiles[3] == ("What did it cost?", "unknown", "last 7 days · 2,210 jobs · no harness reports cost")
    assert tiles[4][1] == "unknown"


def test_server_page_draws_the_report_not_the_placeholder(full: dict) -> None:
    html = render_pages(full)["report.html"]
    assert "mc-todo" not in html
    assert '<h1 class="vh">Report</h1><div class="mc-rp">' in html
    assert len(_tiles(html)) == 5


@needs_node
@pytest.mark.parametrize("case", ["full", "empty"])
def test_script_tiles_match_the_server(tmp_path: Path, request, case: str) -> None:
    snapshot = request.getfixturevalue(case)
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, snapshot, "report", IDS, [],
                      evals=_served(snapshot.get(EVALS), snapshot["generated_at_epoch"]))
    server_html = render_page(snapshot, "report.html")
    assert out["text"]["mc-rp-week"] == _week_line(server_html)
    assert out["html"]["mc-rp-tiles"] == _tiles_html(server_html)
    assert out["html"]["mc-rp-windows"] == _windows_html(server_html)
    assert 'data-window="week" aria-pressed="true"' in out["html"]["mc-rp-windows"]


@needs_node
def test_a_poll_redraws_the_tiles(tmp_path: Path, full: dict) -> None:
    later = copy.deepcopy(full)
    later["generated_at_epoch"] = full["generated_at_epoch"] + 5
    later["telemetry"]["totals"]["cost_usd"] = 12.5
    script = render_static_assets(full)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, full, "report", IDS, [["poll", later]],
                      evals=_served(full[EVALS], later["generated_at_epoch"]))
    assert ("What did it cost?", "$12.50", "last 7 days · 2,210 jobs · claude reports cost") in _tiles(
        f'<div class="mc-rp-tiles" id="mc-rp-tiles">{out["html"]["mc-rp-tiles"]}</div></div>')
    assert "$3,111.35" not in out["html"]["mc-rp-tiles"]
    assert out["html"]["mc-rp-tiles"] == _tiles_html(render_page(later, "report.html"))


def _server_drawn(server_html: str) -> str:
    seed = (
        f"ids['mc-rp-week'].textContent = {json.dumps(html_lib.unescape(_week_line(server_html)))};\n"
        f"for (const values of {json.dumps([[html_lib.unescape(v) for v in t] for t in _tiles(server_html)])}) {{\n"
        "  const tile = new Node('div'); tile.className = 'mc-rp-tile';\n"
        "  ['mc-rp-lab', 'mc-rp-big', 'mc-rp-cap'].forEach((cls, i) => {\n"
        "    const span = new Node('span'); span.className = cls; span.textContent = values[i]; tile.appendChild(span); });\n"
        "  ids['mc-rp-tiles'].appendChild(tile);\n"
        "}\n"
    )
    anchor = "if (ids['flow-template'] && status.statechart) {"
    assert anchor in POLLING
    return POLLING.replace(anchor, seed + anchor, 1)


@needs_node
@pytest.mark.parametrize("answer, end", [
    ("hold", None), ("hold", "drop"), ({"status": 503, "body": None}, None),
], ids=["held", "dropped", "503"])
def test_weekly_tiles_keep_the_server_values_until_a_valid_bundle_arrives(
    tmp_path: Path, full: dict, answer, end: str | None,
) -> None:
    server_html = render_page(full, "report.html")
    status = _with(full, None, TELEMETRY)
    cheaper = copy.deepcopy(TELEMETRY)
    cheaper["totals"]["cost_usd"] = 12.5
    evals = {**_served(full[EVALS], full["generated_at_epoch"]), "hold": True} if answer == "hold" else answer
    actions = ([[end, None]] if end else []) + [
        ["poll", {"generated_at_epoch": full["generated_at_epoch"] + 5, "telemetry": cheaper}], ["poll", {}]]
    out = run_harness(tmp_path, _server_drawn(server_html), render_static_assets(full)["app.js"], status, "report",
                      IDS, actions, evals=evals)
    expected = _tiles(server_html)
    expected[3] = ("What did it cost?", "$12.50", "last 7 days · 2,210 jobs · claude reports cost")
    assert out["text"]["mc-rp-week"] == "week of 2026-11-23"
    assert _tiles(f'<div class="mc-rp-tiles" id="mc-rp-tiles">{out["html"]["mc-rp-tiles"]}</div></div>') == expected


@needs_node
def test_a_released_bundle_replaces_the_server_values(tmp_path: Path, full: dict, seeded: dict) -> None:
    bare_html = render_page(_with(seeded, None, TELEMETRY), "report.html")
    status = _with(full, None, TELEMETRY)
    out = run_harness(tmp_path, _server_drawn(bare_html), render_static_assets(full)["app.js"], status, "report",
                      IDS, [["release", None]],
                      evals={**_served(full[EVALS], full["generated_at_epoch"]), "hold": True})
    assert out["text"]["mc-rp-week"] == "week of 2026-11-23"
    assert out["html"]["mc-rp-tiles"] == _tiles_html(render_page(full, "report.html"))


def test_ac9_report_page_and_assets_comply_with_strict_csp(tmp_path: Path, full: dict) -> None:
    site = tmp_path / "site"
    site.mkdir()
    write_snapshot_pages(site, full)
    mod, server, thread, request = _serve(site)
    try:
        status, headers, body = request("/report.html")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert status == 200
    assert headers["content-security-policy"] == mod.SECURITY_HEADERS["Content-Security-Policy"]
    html = body.decode("utf-8")
    assert 'id="mc-rp-tiles"' in html
    assert '<link rel="stylesheet" href="/app.css">' in html
    assert '<script src="/app.js" defer></script>' in html
    assert "<script>" not in html and "<style>" not in html
    assert not re.search(r"\son[a-z]+\s*=", html, flags=re.I)
    assert set(re.findall(r"https://[^/'\"]*/", html)) <= {"https://github.com/"}
    for forbidden in ("http://", "url(", "data:", "@import", "//cdn"):
        assert forbidden not in html, forbidden
        assert forbidden not in report.CSS, forbidden
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "fetch(",
                 "requestAnimationFrame("):
        assert sink not in report.SCRIPT, sink


def test_ac10_report_css_is_scoped_and_live_pages_have_no_report_markup(full: dict) -> None:
    selectors = _css_selectors(report.CSS)
    assert selectors, "report.css defines rules"
    assert all(sel.startswith(".mc-rp") for sel in selectors), selectors

    pages = render_pages(full)
    for name in LIVE_PAGES:
        assert "mc-rp-" not in pages[name], name
    assert "report.html" in mc_shell.BUILT_SCREENS


@needs_node
def test_ac10_report_renderer_does_not_run_on_live_pages(tmp_path: Path, full: dict) -> None:
    script = render_static_assets(full)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, full, "job", IDS, [],
                      evals=_served(full[EVALS], full["generated_at_epoch"]))
    assert out["text"]["mc-rp-week"] == ""
    assert out["html"]["mc-rp-tiles"] == ""


def _ev_cells(html: str) -> dict[str, list[str]]:
    table = re.search(r'<table class="ev-table">(.*?)</table>', html, flags=re.S)
    assert table, "evals table renders"
    return {
        html_lib.unescape(label): [html_lib.unescape(v)
                                   for v in re.findall(r'<span class="ev-v">([^<]*)</span>', cells)]
        for label, cells in re.findall(r'<tr><th scope="row">([^<]*)</th>(.*?)</tr>', table.group(1), flags=re.S)
    }


def _efficiency_cost(html: str) -> str:
    match = re.search(r'<section class="panel" id="tokens".*?<div class="stat"[^>]*><b[^>]*>([^<]*)</b>', html,
                      flags=re.S)
    assert match, "efficiency draws the cost stat"
    return html_lib.unescape(match.group(1))


def _dollars(cells: list[str]) -> Decimal:
    return sum((Decimal(c.replace("$", "").replace(",", "")) for c in cells), Decimal(0))


@pytest.mark.parametrize("key", KEYS)
def test_tiles_match_the_live_evals_and_efficiency_pages(five: dict, key: str) -> None:
    pages = render_pages(five)
    cells, cost = _ev_cells(pages["evals.html"]), _efficiency_cost(pages["efficiency.html"])
    n = {"week": 1, "four_weeks": 4, "all": 5}[key]
    assert len(cells["Max interventions"]) == 5
    html = report.render_main(five, _window(key))
    tiles = {lab: (html_lib.unescape(big), html_lib.unescape(cap)) for lab, big, cap in _tiles(html)}
    dates = _dates(5)
    span = "week of 2026-11-23" if n == 1 else f"{n} weeks · {dates[n - 1]} to {dates[0]}"
    assert html_lib.unescape(_week_line(html)) == span

    interventions = sum(int(c.replace(",", "")) for c in cells["Max interventions"][:n])
    assert tiles["Does it ship without me?"] == (f"{interventions:,}", f"times Max stepped in · {span}")
    assert tiles["Right the first time?"][0] == cells["First-pass approve rate (lifetime)"][0]
    assert tiles["How fast?"][0] == (cells["Cycle time p50"][0] if key == "week" else "unknown")
    if key != "week":
        assert "do not add" in tiles["How fast?"][1]
    assert tiles["What did it cost?"][0] == cost == "$3,111.35"
    wasted = _dollars(cells["Wasted spend"][:n])
    spent = wasted + _dollars(cells["Productive spend"][:n])
    assert tiles["How much was wasted?"][1] == f"${wasted:,.2f} wasted of ${spent:,.2f} spent"
    assert tiles["How much was wasted?"][0] == f"{(wasted / spent * 100).quantize(Decimal(1), 'ROUND_HALF_UP')}%"

    pressed = re.findall(r'data-window="(\w+)" aria-pressed="(true|false)">([^<]*)</button>', _windows_html(html))
    assert pressed == [(w.key, "true" if w.key == key else "false", w.label) for w in report.WINDOWS]
    assert [w.label for w in report.WINDOWS] == ["week", "last 4 weeks", "all time"]


def test_a_window_with_a_missing_week_reads_unknown(seeded: dict) -> None:
    gap = dict(MORE[0], **{"max-interventions": UNRECORDED, "wasted-cost-usd": None})
    snap = _with(seeded, _bundle(NEWEST, OLDER, gap), TELEMETRY)
    week = dict((lab, big) for lab, big, _ in _tiles(report.render_main(snap, _window("week"))))
    assert (week["Does it ship without me?"], week["How much was wasted?"]) == ("193", "2%")
    for key in ("four_weeks", "all"):
        tiles = {lab: (big, cap) for lab, big, cap in _tiles(report.render_main(snap, _window(key)))}
        assert tiles["Does it ship without me?"] == (
            "unknown", "times Max stepped in · 3 weeks · 2026-11-09 to 2026-11-23")
        assert tiles["How much was wasted?"] == ("unknown", "spend not recorded")
    assert _week_line(report.render_main(_with(seeded, None, None), _window("all"))) == "No weekly report yet."


@needs_node
@pytest.mark.parametrize("key", KEYS)
def test_a_pressed_window_redraws_and_survives_a_poll(tmp_path: Path, five: dict, key: str) -> None:
    later = copy.deepcopy(five)
    later["generated_at_epoch"] = five["generated_at_epoch"] + 5
    later["telemetry"]["totals"]["cost_usd"] = 12.5
    script = render_static_assets(five)["app.js"]
    out = run_harness(tmp_path, POLL_HARNESS, script, five, "report", IDS,
                      [["press", ["data-window", key]], ["poll", later]],
                      evals=_served(five[EVALS], later["generated_at_epoch"]))
    server = report.render_main(later, _window(key))
    assert out["text"]["mc-rp-week"] == html_lib.unescape(_week_line(server))
    assert out["html"]["mc-rp-tiles"] == _tiles_html(server)
    assert out["html"]["mc-rp-windows"] == _windows_html(server)
