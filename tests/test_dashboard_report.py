from __future__ import annotations

import copy
import html as html_lib
import json
import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from lib import dashboard_telemetry, harness_report, telemetry as job_telemetry
from lib.dashboard import EVALS, render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_evals import UNRECORDED, evals_json
from lib.dashboard_page import render_page
from lib.dashboard_pages import mc_shell, report
from lib.dashboard_pages.shell import LIVE_PAGES
from tests.dashboard_test_support import POLL_HARNESS, POLLING, needs_node, run_harness
from tests.test_dashboard_mc_shell import empty as mc_empty
from tests.test_dashboard_mc_shell import seeded as mc_seeded
from tests.test_dashboard_static import _serve
from tests.test_dashboard_tickets2 import _css_selectors

_LOCATION_NEEDLE = "global.location = {hash, reload:"


def _with_window_history(harness: str) -> str:
    assert _LOCATION_NEEDLE in harness
    replaced = "const replaced = [];\n"
    assert replaced + _LOCATION_NEEDLE in harness
    stub = (
        "global.history = {replaceState: (state, title, url) => {\n"
        "  replaced.push(String(url));\n"
        "  const text = String(url);\n"
        "  const mark = text.indexOf('#');\n"
        "  location.hash = mark < 0 ? '' : text.slice(mark);\n"
        "  location.pathname = '/report.html';\n"
        "  location.search = '';\n"
        "}};\n"
    )
    harness = harness.replace(replaced + _LOCATION_NEEDLE, replaced + stub + _LOCATION_NEEDLE, 1)
    statement = (
        "global.location = {hash, reload: () => { console.log('RELOAD'); }, "
        "replace: (url) => { replaced.push(url); }};\n"
    )
    assert statement in harness
    harness = harness.replace(
        statement,
        statement + "location.pathname = '/report.html';\nlocation.search = '';\n",
        1,
    )
    emitted = "evals: evalsFetches, replaced,"
    assert emitted in harness
    harness = harness.replace(emitted, "evals: evalsFetches, replaced, hash: location.hash,", 1)
    assert _LOCATION_NEEDLE in harness
    return harness


POLL_HARNESS = _with_window_history(POLL_HARNESS)
POLLING = _with_window_history(POLLING)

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
IDS = [
    "mc-rp-week", "mc-rp-windows", "mc-rp-tiles", "mc-rp-ship", "mc-rp-usage",
    "mc-rp-models", "mc-rp-digest", "mc-rp-scorecard", "mc-rp-measures",
]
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


def _shipped(snapshot: dict, *rows: tuple[str, int]) -> dict:
    snap = copy.deepcopy(snapshot)
    for ticket, (state, rounds) in zip(snap["tickets"], rows):
        ticket["state"], ticket["round"] = state, rounds
    return snap


SHIPPED_ROWS = (("merged", 0), ("done", 0), ("handed-off", 1), ("merged", 7), ("review", 2))


@pytest.fixture(scope="module")
def full(seeded: dict) -> dict:
    return _with(_shipped(seeded, *SHIPPED_ROWS), _bundle(NEWEST, OLDER), TELEMETRY)


@pytest.fixture(scope="module")
def five(seeded: dict) -> dict:
    return _with(_shipped(seeded, *SHIPPED_ROWS), _bundle(NEWEST, OLDER_DOLLARS, *MORE), TELEMETRY)


def _window(key: str) -> report.Window:
    (window,) = (w for w in report.WINDOWS if w.key == key)
    return window


def _windows_html(html: str) -> str:
    match = re.search(
        r'<div class="mc-rp-windows" id="mc-rp-windows" role="group" aria-label="Window">(.*?)</div>', html)
    assert match, "report renders #mc-rp-windows"
    return match.group(1)


def _tiles_html(html: str) -> str:
    match = re.search(r'<div class="mc-rp-tiles" id="mc-rp-tiles">((?:<div class="mc-rp-tile">.*?</div>)*)</div>',
                      html, flags=re.S)
    assert match, "report renders #mc-rp-tiles"
    return match.group(1)


def _ship_html(html: str) -> str:
    match = re.search(r'<div class="mc-rp-row" id="mc-rp-ship">(<section class="mc-rp-pan mc-rp-rounds">.*?</section>'
                      r'<section class="mc-rp-pan mc-rp-hands">.*?</section>)</div>', html, flags=re.S)
    assert match, "report renders #mc-rp-ship"
    return match.group(1)


def _usage_html(html: str) -> str:
    match = re.search(r'<div class="mc-rp-row" id="mc-rp-usage">(<section class="mc-rp-pan mc-rp-tokens">.*?</section>'
                      r'<section class="mc-rp-pan mc-rp-shipped">.*?</section>)</div>', html, flags=re.S)
    assert match, "report renders #mc-rp-usage"
    return match.group(1)


def _models_html(html: str) -> str:
    match = re.search(r'<section class="mc-rp-pan mc-rp-models" id="mc-rp-models">(.*?)</section>', html, flags=re.S)
    assert match, "report renders #mc-rp-models"
    return match.group(1)


def _digest_html(html: str) -> str:
    match = re.search(r'<section class="mc-rp-pan mc-rp-digest" id="mc-rp-digest">(.*?)</section>', html, flags=re.S)
    assert match, "report renders #mc-rp-digest"
    return match.group(1)


def _scorecard_html(html: str) -> str:
    match = re.search(
        r'<section class="mc-rp-pan mc-rp-scorecard" id="mc-rp-scorecard">(.*?)</section>', html, flags=re.S,
    )
    assert match, "report renders #mc-rp-scorecard"
    return match.group(1)


def _measures_html(html: str) -> str:
    match = re.search(r'<section class="mc-rp-pan mc-rp-measures" id="mc-rp-measures">(.*?)</section>', html, flags=re.S)
    assert match, "report renders #mc-rp-measures"
    return match.group(1)


def _grid_rows(html: str, grid_cls: str) -> list[list[str]]:
    rows = []
    for body in re.findall(rf'<div class="{re.escape(grid_cls)} mc-rp-tr">(.*?)</div>', html, flags=re.S):
        cells = []
        for empty_cell, val in re.findall(
            r'(<span class="mc-rp-td mc-rp-empty-cell"></span>)|<(?:span|b) class="mc-rp-v[^"]*">([^<]*)</(?:span|b)>',
            body,
        ):
            cells.append("" if empty_cell else html_lib.unescape(val))
        rows.append(cells)
    return rows


def _foot_line(html: str) -> str | None:
    match = re.search(r'<p class="mc-rp-foot">([^<]*)</p>', html)
    return html_lib.unescape(match.group(1)) if match else None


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
    assert out["html"]["mc-rp-ship"] == _ship_html(server_html)
    assert out["html"]["mc-rp-usage"] == _usage_html(server_html)
    assert out["html"]["mc-rp-models"] == _models_html(server_html)
    assert out["html"]["mc-rp-digest"] == _digest_html(server_html)
    assert out["html"]["mc-rp-scorecard"] == _scorecard_html(server_html)
    assert out["html"]["mc-rp-measures"] == _measures_html(server_html)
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
        "for (const id of ['mc-rp-weekly', 'mc-rp-wakes']) {\n"
        "  const kept = new Node('div'); kept.setAttribute('id', id); kept.textContent = 'server ' + id;\n"
        "}\n"
        "for (const id of ['mc-rp-digest', 'mc-rp-scorecard']) {\n"
        "  const kept = new Node('p'); kept.textContent = 'server ' + id; ids[id].appendChild(kept);\n"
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
    assert '<div id="mc-rp-weekly">server mc-rp-weekly</div>' in out["html"]["mc-rp-ship"]
    assert '<div id="mc-rp-wakes">server mc-rp-wakes</div>' in out["html"]["mc-rp-ship"]
    assert out["html"]["mc-rp-digest"] == "<p>server mc-rp-digest</p>"
    assert out["html"]["mc-rp-scorecard"] == "<p>server mc-rp-scorecard</p>"


@needs_node
def test_a_released_bundle_replaces_the_server_values(tmp_path: Path, full: dict, seeded: dict) -> None:
    bare_html = render_page(_with(seeded, None, TELEMETRY), "report.html")
    status = _with(full, None, TELEMETRY)
    out = run_harness(tmp_path, _server_drawn(bare_html), render_static_assets(full)["app.js"], status, "report",
                      IDS, [["release", None]],
                      evals={**_served(full[EVALS], full["generated_at_epoch"]), "hold": True})
    expected_html = render_page(full, "report.html")
    assert out["text"]["mc-rp-week"] == "week of 2026-11-23"
    assert out["html"]["mc-rp-tiles"] == _tiles_html(expected_html)
    assert out["html"]["mc-rp-ship"] == _ship_html(expected_html)
    assert out["html"]["mc-rp-digest"] == _digest_html(expected_html)
    assert out["html"]["mc-rp-scorecard"] == _scorecard_html(expected_html)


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
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                 "requestAnimationFrame("):
        assert sink not in report.SCRIPT, sink
    assert re.findall(r"fetch\(([^,)]+)", report.SCRIPT) == ["'evals.json'"]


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
    assert out["html"]["mc-rp-usage"] == ""
    assert out["html"]["mc-rp-models"] == ""
    assert out["html"]["mc-rp-digest"] == ""
    assert out["html"]["mc-rp-scorecard"] == ""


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
    assert out["html"]["mc-rp-ship"] == _ship_html(server)
    assert out["html"]["mc-rp-usage"] == _usage_html(server)
    assert out["html"]["mc-rp-models"] == _models_html(server)
    assert out["html"]["mc-rp-digest"] == _digest_html(server)
    assert out["html"]["mc-rp-scorecard"] == _scorecard_html(server)
    assert out["html"]["mc-rp-measures"] == _measures_html(server)


def _run_report(tmp_path: Path, snapshot: dict, actions: list, fragment: str = "") -> dict:
    return run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "report", IDS, actions,
        fragment, evals=_served(snapshot[EVALS], snapshot["generated_at_epoch"]),
    )


@needs_node
@pytest.mark.parametrize("fragment", ["#window=four_weeks", "#window=all", "#window=week"])
def test_the_window_hash_selects_a_known_window_on_load(tmp_path: Path, full: dict, fragment: str) -> None:
    key = fragment.removeprefix("#window=")
    out = _run_report(tmp_path, full, [], fragment)
    assert f'data-window="{key}" aria-pressed="true"' in out["html"]["mc-rp-windows"]
    assert out["replaced"] == []


@needs_node
@pytest.mark.parametrize(
    "fragment",
    ["", "#window=nope", "#window=", "#window=FOUR_WEEKS", "#window=four_weeks&x=1"],
)
def test_an_unknown_window_hash_stays_on_week(tmp_path: Path, full: dict, fragment: str) -> None:
    out = _run_report(tmp_path, full, [], fragment)
    assert 'data-window="week" aria-pressed="true"' in out["html"]["mc-rp-windows"]
    assert out["replaced"] == []


@needs_node
def test_a_window_click_writes_the_hash_and_week_clears_it(tmp_path: Path, full: dict) -> None:
    out = _run_report(tmp_path, full, [
        ["press", ["data-window", "four_weeks"]],
        ["snap", ["mc-rp-windows"]],
        ["press", ["data-window", "all"]],
        ["snap", ["mc-rp-windows"]],
        ["press", ["data-window", "week"]],
    ])
    assert out["replaced"] == [
        "/report.html#window=four_weeks",
        "/report.html#window=all",
        "/report.html",
    ]
    assert 'data-window="four_weeks" aria-pressed="true"' in out["steps"][0]["snap"]["mc-rp-windows"]
    assert 'data-window="all" aria-pressed="true"' in out["steps"][1]["snap"]["mc-rp-windows"]
    assert out["hash"] == ""
    assert 'data-window="week" aria-pressed="true"' in out["html"]["mc-rp-windows"]


WEEKLY = {"cap-rate": 0.2, "failed-jobs": 92, "stuck-jobs": 0, "poll-errors": 714, "wasted-wakes": 14}
WEEKLY_OLDER = {"cap-rate": 0.5, "failed-jobs": 8, "stuck-jobs": 3, "poll-errors": 86, "wasted-wakes": 1}


def _facts(html: str) -> list[tuple[str, str]]:
    return [(html_lib.unescape(k), html_lib.unescape(v)) for k, v in re.findall(
        r'<div class="mc-rp-kv"(?: id="[^"]*")?><span>([^<]*)</span><b>([^<]*)</b></div>', html)]


def test_rounds_and_handoffs_panels_draw_the_snapshot(full: dict, seeded: dict) -> None:
    snap = _with(full, _bundle(dict(NEWEST, **WEEKLY), dict(OLDER, **WEEKLY_OLDER)), TELEMETRY)
    html = _ship_html(report.render_main(snap))
    assert '<span class="mc-rp-sub">4 shipped tickets</span>' in html
    bars = re.findall(r'<span class="mc-rp-bk">([^<]*)</span><span class="mc-rp-track" aria-hidden="true">'
                      r'<span class="[^"]*" style="width:([^"]*)"></span></span>'
                      r'<span class="mc-rp-bn"><b[^>]*>([^<]*)</b> · ([^<]*)</span>', html)
    assert bars == [("0 rounds", "100.0%", "2", "50%"), ("1 round", "50.0%", "1", "25%"),
                    ("2 rounds", "0.0%", "0", "0%"), ("3 rounds", "0.0%", "0", "0%"),
                    ("4 or more", "50.0%", "1", "25%")]
    savings = full["handoff_savings"]
    assert _facts(html) == [
        ("Reviews that hit their round cap · lifetime", "20%"),
        ("Failed jobs this week", "92"),
        ("Stuck jobs this week", "0"),
        ("Poll errors this week", "714"),
        ("Scripted handoffs", str(savings["scripted"])),
        ("Bot to bot, through a grok wake", str(savings["bot_to_bot"])),
        ("Handled by the rule engine", str(savings["engine_handled"])),
        ("Escalated by the rule engine", str(savings["engine_escalated"])),
        ("Wakes that were wasted this week", "14"),
    ]
    totals = full["queue"]["totals"]
    ended = totals["done"] + totals["failed"]
    assert (f'<b class="mc-rp-ok">{totals["done"]}</b> jobs done · <b class="mc-rp-bad">{totals["failed"]}</b>'
            f' failed · {round(100 * totals["done"] / ended)}% of {ended} finished') in html
    lit = round(savings["scripted_share"] * 100)
    assert html.count('<span class="mc-rp-s"></span>') == lit
    assert html.count("<span></span>") == 100 - lit
    assert f'<span class="mc-rp-big">{lit}%</span><span class="mc-rp-cap">handed on by a script' in html

    four = dict(_facts(_ship_html(report.render_main(snap, _window("four_weeks")))))
    assert four["Failed jobs in the last 4 weeks"] == "100"
    assert four["Poll errors in the last 4 weeks"] == "800"
    assert four["Wakes that were wasted in the last 4 weeks"] == "15"
    assert four["Reviews that hit their round cap · lifetime"] == "20%"


def test_rounds_and_handoffs_say_so_when_there_is_nothing_yet(empty: dict) -> None:
    assert empty["handoff_savings"]["scripted_share"] is None
    html = _ship_html(report.render_main(_with(empty, None, None)))
    assert '<span class="mc-rp-sub">0 shipped tickets</span></h2><p class="mc-rp-empty">no shipped tickets yet</p>' in html
    assert "no finished jobs yet" in html
    assert '<div class="mc-rp-waffle mc-rp-none" aria-hidden="true">' in html
    assert '<span class="mc-rp-big">—</span><span class="mc-rp-cap">no handoffs yet</span>' in html
    facts = dict(_facts(html))
    for label in ("Reviews that hit their round cap · lifetime", "Failed jobs this week",
                  "Wakes that were wasted this week"):
        assert facts[label] == "unknown", label


ARTBOARD = Path(__file__).resolve().parents[1] / (
    "tests/fixtures/dashboard/artboards/Report.dc.html")
NUMBER = re.compile(r"\$?\d+(?:,\d{3})*(?:\.\d+)?(?:%| h|[BM])?")


def _artboard_samples() -> set[str]:
    source = re.sub(r"#[0-9a-f]{6}\b", "", ARTBOARD.read_text(encoding="utf-8"))
    markup = re.sub(r"<(script|helmet)\b.*?</\1>", "", source, flags=re.S)
    arrays = re.findall(r"var \w+ = \[(.*?)\]\.map", source, flags=re.S)
    assert len(arrays) == 3, "the artboard's rounds, models and ideas arrays"
    strings = [s for body in arrays for s in re.findall(r"'([^']*)'", body)]
    labels = {*report.ROUND_BUCKETS, *(metric for _, metric, _ in report.MEASURES)}
    phrases = {s for s in strings if re.search(r"\d", s) and s not in labels}
    text = " ".join([html_lib.unescape(re.sub(r"<[^>]+>", " ", markup)), *strings, *arrays])
    numbers = {n for n in NUMBER.findall(text) if not n.isdigit() or len(n) > 1}
    return numbers | phrases


def _samples_in(html: str) -> set[str]:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", html))
    return {s for s in _artboard_samples() if re.search(rf"(?<![\w,.$-]){re.escape(s)}(?![\w,.%-])", text)}


def _hr_row(
    role: str = "build",
    harness: str = "codex",
    model: str | None = "gpt-5-codex",
    risk: str | None = "medium",
    *,
    jobs: int = 1,
    share: tuple[float | None, int] = (None, 0),
    rounds_to_approve: tuple[float | None, int] = (None, 0),
    fix_rounds: tuple[float | None, int] = (None, 0),
    cost_usd: tuple[float | None, int] = (None, 0),
    cost_estimated: bool = False,
    cost_unknown_jobs: int = 0,
) -> dict:
    return {
        "role": role,
        "harness": harness,
        "model": model,
        "risk": risk,
        "plan_first": False,
        "mark": "sampled",
        "tickets": jobs,
        "jobs": jobs,
        "share": {"value": share[0], "of": share[1]},
        "rounds_to_approve": {"value": rounds_to_approve[0], "of": rounds_to_approve[1]},
        "verdicts": None,
        "fix_rounds": {"value": fix_rounds[0], "of": fix_rounds[1]},
        "first_push_ci": {"value": None, "of": 0},
        "changed_lines": {"value": None, "of": 0},
        "elapsed_minutes": {"value": None, "of": 0},
        "tokens_in": {"value": None, "of": 0},
        "tokens_cached": {"value": None, "of": 0},
        "tokens_out": {"value": None, "of": 0},
        "cost_usd": {"value": cost_usd[0], "of": cost_usd[1]},
        "cost_estimated": cost_estimated,
        "cost_unknown_jobs": cost_unknown_jobs,
    }


MEASURES = {
    "wait_on_approver": {
        "last_7_days": {"tickets": 6, "p50_seconds": 12000, "p90_seconds": 30000},
        "last_28_days": {"tickets": 9, "p50_seconds": 4500, "p90_seconds": 100000},
        "waiting_now": {"count": 3, "oldest_seconds": 200000},
    },
    "flow": {
        "last_7_days": {"tickets": 8, "working_share_p50": 0.42},
        "last_28_days": {"tickets": 31, "working_share_p50": 0.2749},
    },
    "ci": {
        "last_7_days": {"runner_waits": 17, "runner_wait_p50_seconds": 95, "runner_wait_p90_seconds": 610,
                        "red_runs": 2},
        "last_28_days": {"runner_waits": 57, "runner_wait_p50_seconds": 130, "runner_wait_p90_seconds": 905,
                         "red_runs": 5},
    },
}


def _distinct(seeded: dict) -> dict:
    snap = _shipped(seeded, ("merged", 0), ("done", 0), ("handed-off", 1), ("review", 2), ("building", 0))
    telemetry = copy.deepcopy(TELEMETRY)
    telemetry["totals"].update(
        jobs=1234, tokens_in=5_123_400_000, tokens_cached=4_123_400_000, tokens_out=41_230_000,
        cost_usd=812.47, priced_jobs=711, unmetered_jobs=19,
    )
    telemetry["by_harness"] = [
        {"name": "claude", "jobs": 711, "tokens_in": 2_345_678_901, "tokens_cached": 2_012_345_678,
         "tokens_out": 23_456_789, "cost_usd": 812.47, "priced_jobs": 711, "unmetered_jobs": 0,
         "effective_cost_usd": 812.47, "estimated_jobs": 0, "cost_unknown_jobs": 0},
        {"name": "codex", "jobs": 523, "tokens_in": 2_777_721_099, "tokens_cached": 2_111_054_322,
         "tokens_out": 17_773_211, "cost_usd": 0.0, "priced_jobs": 0, "unmetered_jobs": 19,
         "effective_cost_usd": 126.0, "estimated_jobs": 300, "cost_unknown_jobs": 223},
    ]
    snap["harness_report"] = {
        "last_7_days": {
            "since": 1793209380.0,
            "rows": [
                _hr_row("build", "codex", "gpt-5-codex", "low", jobs=523,
                        cost_usd=(0.42, 300), cost_estimated=True, cost_unknown_jobs=223),
            ],
        },
        "since_mix": {
            "version": 4,
            "since": 1793295780.0,
            "rows": [
                _hr_row("build", "claude", "claude-sonnet-4-6", "medium", jobs=31,
                        share=(0.62, 50), rounds_to_approve=(1.4, 21), fix_rounds=(0.6, 21),
                        cost_usd=(2.31, 31), cost_estimated=False),
                _hr_row("review", "codex", "gpt-5-codex", "low", jobs=19,
                        share=(0.37, 50), rounds_to_approve=(1.7, 19), fix_rounds=(0.4, 19),
                        cost_usd=(0.65, 19), cost_estimated=True),
            ],
        },
    }
    snap["handoff_savings"].update(scripted=4412, bot_to_bot=2001, engine_handled=5, engine_escalated=8,
                                   scripted_share=4412 / 6413)
    snap["queue"]["totals"].update(done=3050, failed=400)
    newest = {"max-interventions": 61, "first-pass-approve-rate": 0.57, "cycle-time-p50-hours": 2.66,
              "cycle-time-p90-hours": 12.18, "productive-cost-usd": 4321.09, "wasted-cost-usd": 56.78,
              "cap-rate": 0.31, "failed-jobs": 41, "stuck-jobs": 6, "poll-errors": 258, "wasted-wakes": 17}
    older = dict(newest, **{"max-interventions": 5, "failed-jobs": 3, "stuck-jobs": 1, "poll-errors": 12,
                            "wasted-wakes": 2, "productive-cost-usd": 100.5, "wasted-cost-usd": 10.25})
    snap["measures"] = copy.deepcopy(MEASURES)
    bundle = _bundle(newest, older)
    bundle["weekly_digest"] = {
        "failure_causes": [{"cause": "lint failed on diff", "count": 27}],
        "conflict_files": [{"path": "lib/scheduler.py", "count": 6}],
        "overruled_reasons": [{"cause": "false positive", "count": 4}],
        "decisions": {"another_round": 23, "overrule": 4, "split": 2},
        "qa_by_runner": [{"runner": "gemini-qa", "passed": 18, "failed": 3, "blocked": 1, "cancelled": 0}],
        "account_totals": [{
            "account": "acct-alpha", "jobs": 44, "tokens_in": 912_345, "tokens_cached": 654_321,
            "tokens_out": 87_654, "shadow_usd": 42.19,
        }],
    }
    bundle["model_scorecard"] = [{
        "role": "build", "harness": "codex", "model": "gpt-5-codex", "effort": "high", "jobs": 29, "tickets": 16,
        "r1_approve_pct": 62.5, "avg_review_rounds": 1.45, "fail_pct": 12.5,
        "median_elapsed_seconds": 95.4, "shadow_usd_per_ticket": 0.125,
    }]
    return _with(snap, bundle, telemetry)


def test_ac7_the_scan_finds_artboard_samples(full: dict) -> None:
    samples = _artboard_samples()
    for literal in ("193", "$3,111.35", "1,363", "7,323", "535", "39%", "0.9 h", "claude-opus-5-5 · medium"):
        assert literal in samples, literal
    assert {"193", "$3,111.35", "38%", "0.9 h"} <= _samples_in(report.render_main(full))


def _page_problems(html: str) -> list[str]:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", html))
    problems = sorted(_samples_in(html))
    problems += re.findall(r"\[[^\]]*\]", text)
    problems += [tag for tag in ("+ NEW", "NEW DATA", "NewTag") if tag in html]
    return problems


@pytest.mark.parametrize("key", KEYS)
def test_ac7_server_report_shows_no_artboard_sample_or_placeholder(seeded: dict, key: str) -> None:
    html = report.render_main(_distinct(seeded), _window(key))
    assert len(_facts(html)) == 9
    assert "Where the tokens went" in html and "Model against model, on the same job" in html
    assert "Shipped per day" in html and "Worth measuring next" in html
    assert "Weekly failure &amp; overrule digest" in html and "RSI model scorecard" in html
    assert "n/a" not in html.lower()
    assert _page_problems(html) == []


@needs_node
@pytest.mark.parametrize("key", KEYS)
def test_ac7_script_report_shows_no_artboard_sample_or_placeholder(tmp_path: Path, seeded: dict, key: str) -> None:
    snap = _distinct(seeded)
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS,
                      [["press", ["data-window", key]]], evals=_served(snap[EVALS], snap["generated_at_epoch"]))
    drawn = "".join(out["html"][i] for i in IDS)
    assert "Wakes that were wasted" in drawn and "jobs done" in drawn
    assert "Where the tokens went" in drawn and "Model against model, on the same job" in drawn
    assert "Shipped per day" in drawn and "Worth measuring next" in drawn
    assert "Weekly failure &amp; overrule digest" in drawn and "RSI model scorecard" in drawn
    assert _page_problems(drawn) == []


@needs_node
def test_ac2_estimated_cost_is_labelled_estimated(tmp_path: Path, seeded: dict) -> None:
    telemetry = {
        "state": "ok",
        "window_days": 7,
        "totals": {"jobs": 19, "tokens_in": 100_000, "tokens_cached": 15_000, "tokens_out": 10_000,
                   "cost_usd": 25.5, "priced_jobs": 10, "unmetered_jobs": 0},
        "spend": {"productive_usd": 0.0, "wasted_usd": 0.0, "estimated_total_usd": 34.5},
        "by_harness": [
            {"name": "claude", "jobs": 10, "tokens_in": 50_000, "tokens_cached": 10_000, "tokens_out": 5_000,
             "cost_usd": 25.5, "priced_jobs": 10, "unmetered_jobs": 0,
             "effective_cost_usd": 25.5, "estimated_jobs": 0, "cost_unknown_jobs": 0},
            {"name": "codex", "jobs": 6, "tokens_in": 40_000, "tokens_cached": 5_000, "tokens_out": 4_000,
             "cost_usd": 0.0, "priced_jobs": 0, "unmetered_jobs": 0,
             "effective_cost_usd": 9.0, "estimated_jobs": 6, "cost_unknown_jobs": 0},
            {"name": "gemini", "jobs": 3, "tokens_in": 10_000, "tokens_cached": 0, "tokens_out": 1_000,
             "cost_usd": 0.0, "priced_jobs": 0, "unmetered_jobs": 0,
             "effective_cost_usd": None, "estimated_jobs": 0, "cost_unknown_jobs": 3},
        ],
        "by_repo": [],
        "recent": [],
    }
    snap = _with(seeded, _bundle(NEWEST), telemetry)
    server_html = render_page(snap, "report.html")
    rows = _grid_rows(_usage_html(server_html), "mc-rp-g6")
    assert rows == [
        ["claude", "10", "50,000", "10,000", "5,000", "$25.50"],
        ["codex", "6", "40,000", "5,000", "4,000", "$9.00 estimated"],
        ["gemini", "3", "10,000", "0", "1,000", "unknown"],
        ["all", "19", "100K", "", "10K", "$34.50 estimated"],
    ]
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS, [],
                      evals=_served(snap[EVALS], snap["generated_at_epoch"]))
    assert out["html"]["mc-rp-usage"] == _usage_html(server_html)

    legacy = copy.deepcopy(snap)
    for row in legacy["telemetry"]["by_harness"]:
        for key in ("effective_cost_usd", "estimated_jobs", "cost_unknown_jobs"):
            row.pop(key)
    legacy_html = render_page(legacy, "report.html")
    legacy_rows = _grid_rows(_usage_html(legacy_html), "mc-rp-g6")
    assert legacy_rows[0][5] == "$25.50"
    assert legacy_rows[1][5] == "unknown"
    assert legacy_rows[2][5] == "unknown"
    assert legacy_rows[3][5] == "$25.50"
    assert "estimated" not in _usage_html(legacy_html)
    assert _foot_line(_usage_html(legacy_html)) == "9 jobs with unknown cost (codex 6, gemini 3)"
    legacy_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(legacy)["app.js"], legacy, "report",
                             IDS, [], evals=_served(legacy[EVALS], legacy["generated_at_epoch"]))
    assert legacy_out["html"]["mc-rp-usage"] == _usage_html(legacy_html)

    zero_snap = copy.deepcopy(snap)
    zero_snap["telemetry"]["totals"]["cost_usd"] = 0.0
    zero_snap["telemetry"]["by_harness"][0].update(cost_usd=0.0, effective_cost_usd=0.0, estimated_jobs=0)
    zero_snap["telemetry"]["by_harness"][1].update(
        cost_usd=0.0, priced_jobs=6, effective_cost_usd=0.0, estimated_jobs=0, cost_unknown_jobs=0,
    )
    zero_html = render_page(zero_snap, "report.html")
    zero_rows = _grid_rows(_usage_html(zero_html), "mc-rp-g6")
    assert zero_rows[0][5] == "$0.00"
    assert zero_rows[1][5] == "$0.00"
    assert zero_rows[3][5] == "$0.00"
    zero_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(zero_snap)["app.js"], zero_snap, "report",
                           IDS, [], evals=_served(zero_snap[EVALS], zero_snap["generated_at_epoch"]))
    assert zero_out["html"]["mc-rp-usage"] == _usage_html(zero_html)


@needs_node
def test_ac2_unknown_cost_jobs_are_counted(tmp_path: Path, seeded: dict) -> None:
    telemetry = copy.deepcopy(TELEMETRY)
    telemetry["totals"]["unmetered_jobs"] = 3
    telemetry["by_harness"] = [
        {"name": "claude", "jobs": 10, "tokens_in": 50_000, "tokens_cached": 0, "tokens_out": 5_000,
         "cost_usd": 12.0, "priced_jobs": 8, "unmetered_jobs": 1,
         "effective_cost_usd": 12.0, "estimated_jobs": 0, "cost_unknown_jobs": 2},
        {"name": "codex", "jobs": 7, "tokens_in": 40_000, "tokens_cached": 0, "tokens_out": 4_000,
         "cost_usd": 0.0, "priced_jobs": 0, "unmetered_jobs": 2,
         "effective_cost_usd": None, "estimated_jobs": 0, "cost_unknown_jobs": 7},
        {"name": "gemini", "jobs": 5, "tokens_in": 10_000, "tokens_cached": 0, "tokens_out": 1_000,
         "cost_usd": 0.0, "priced_jobs": 0, "unmetered_jobs": 0,
         "effective_cost_usd": None, "estimated_jobs": 0, "cost_unknown_jobs": 5},
    ]
    snap = _with(seeded, _bundle(NEWEST), telemetry)
    server_html = render_page(snap, "report.html")
    assert _foot_line(_usage_html(server_html)) == (
        "14 jobs with unknown cost (codex 7, gemini 5, claude 2) · 3 report no token usage"
    )
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS, [],
                      evals=_served(snap[EVALS], snap["generated_at_epoch"]))
    assert out["html"]["mc-rp-usage"] == _usage_html(server_html)

    one = copy.deepcopy(snap)
    one["telemetry"]["totals"]["unmetered_jobs"] = 0
    one["telemetry"]["by_harness"][0]["cost_unknown_jobs"] = 0
    one["telemetry"]["by_harness"][1]["cost_unknown_jobs"] = 1
    one["telemetry"]["by_harness"][2]["cost_unknown_jobs"] = 0
    one_html = render_page(one, "report.html")
    assert _foot_line(_usage_html(one_html)) == "1 job with unknown cost (codex 1)"
    one_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(one)["app.js"], one, "report", IDS, [],
                          evals=_served(one[EVALS], one["generated_at_epoch"]))
    assert one_out["html"]["mc-rp-usage"] == _usage_html(one_html)

    none_unknown = copy.deepcopy(one)
    none_unknown["telemetry"]["by_harness"][1]["cost_unknown_jobs"] = 0
    none_html = render_page(none_unknown, "report.html")
    assert _foot_line(_usage_html(none_html)) == "0 jobs with unknown cost"
    none_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(none_unknown)["app.js"], none_unknown,
                           "report", IDS, [], evals=_served(none_unknown[EVALS], none_unknown["generated_at_epoch"]))
    assert none_out["html"]["mc-rp-usage"] == _usage_html(none_html)

    no_tele = copy.deepcopy(one)
    no_tele["telemetry"] = None
    no_tele["harness_report"] = {
        "last_7_days": {"since": 1763856000.0, "rows": [_hr_row("build", "codex", jobs=1, cost_unknown_jobs=1)]},
        "since_mix": {"version": None, "since": None, "rows": []},
    }
    no_tele_html = render_page(no_tele, "report.html")
    assert '<p class="mc-rp-empty">no telemetry</p>' in _usage_html(no_tele_html)
    assert _foot_line(_usage_html(no_tele_html)) is None
    assert "0 jobs with unknown cost" not in _usage_html(no_tele_html)
    no_tele_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(no_tele)["app.js"], no_tele,
                              "report", IDS, [], evals=_served(no_tele[EVALS], no_tele["generated_at_epoch"]))
    assert no_tele_out["html"]["mc-rp-usage"] == _usage_html(no_tele_html)


@needs_node
def test_ac4_one_row_per_role_harness_model_and_risk(tmp_path: Path, seeded: dict) -> None:
    snap = _with(seeded, _bundle(NEWEST), TELEMETRY)
    snap["harness_report"] = {
        "last_7_days": {"since": 1763856000.0, "rows": []},
        "since_mix": {
            "version": 7,
            "since": 1763856000.0,
            "rows": [
                _hr_row("build", "claude", "claude-sonnet-4-6", "medium", jobs=6,
                        share=(0.6, 10), rounds_to_approve=(1.25, 4), fix_rounds=(0.0, 4),
                        cost_usd=(2.5, 6), cost_estimated=False),
                _hr_row("build", "codex", "gpt-5-codex", "high", jobs=4,
                        share=(0.4, 10), rounds_to_approve=(0.0, 3), fix_rounds=(0.75, 3),
                        cost_usd=(1.1, 4), cost_estimated=True),
                _hr_row("review", "gemini", None, None, jobs=2,
                        share=(None, 0), rounds_to_approve=(None, 0), fix_rounds=(None, 0),
                        cost_usd=(None, 0), cost_estimated=False),
                _hr_row("plan", "cursor", "composer-1", "low", jobs=1,
                        share=(0.0, 5), rounds_to_approve=(1.0, 1), fix_rounds=(0.0, 1),
                        cost_usd=(0.0, 1), cost_estimated=False),
            ],
        },
    }
    server_html = render_page(snap, "report.html")
    models_html = _models_html(server_html)
    assert '<span class="mc-rp-sub">mix version 7 · saved 2025-11-23 00:00 UTC</span>' in models_html
    rows = _grid_rows(models_html, "mc-rp-g9")
    assert rows == [
        ["build", "claude", "claude-sonnet-4-6", "medium", "60%", "6", "1.3", "0.0", "$2.50"],
        ["build", "codex", "gpt-5-codex", "high", "40%", "4", "0.0", "0.8", "$1.10 estimated"],
        ["review", "gemini", "unknown", "unknown", "unknown", "2", "unknown", "unknown", "unknown"],
        ["plan", "cursor", "composer-1", "low", "0%", "1", "1.0", "0.0", "$0.00"],
    ]
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS, [],
                      evals=_served(snap[EVALS], snap["generated_at_epoch"]))
    assert out["html"]["mc-rp-models"] == models_html


@needs_node
def test_ac4_empty_mix_says_no_jobs_yet(tmp_path: Path, seeded: dict) -> None:
    saved = _with(seeded, _bundle(NEWEST), TELEMETRY)
    saved["harness_report"] = {
        "last_7_days": {"since": 1763856000.0, "rows": []},
        "since_mix": {"version": 3, "since": 1763856000.0, "rows": []},
    }
    saved_html = render_page(saved, "report.html")
    saved_models = _models_html(saved_html)
    assert "No jobs under the current mix yet." in saved_models
    assert "Mix version 3, saved 2025-11-23 00:00 UTC." in saved_models
    assert '<span class="mc-rp-sub">mix version 3 · saved 2025-11-23 00:00 UTC</span>' in saved_models
    saved_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(saved)["app.js"], saved, "report", IDS, [],
                            evals=_served(saved[EVALS], saved["generated_at_epoch"]))
    assert saved_out["html"]["mc-rp-models"] == saved_models

    defaults = copy.deepcopy(saved)
    defaults["harness_report"]["since_mix"] = {"version": None, "since": None, "rows": []}
    defaults_html = render_page(defaults, "report.html")
    defaults_models = _models_html(defaults_html)
    assert "No jobs under the current mix yet." in defaults_models
    assert "tracked defaults" in defaults_models.lower()
    assert '<span class="mc-rp-sub">tracked defaults</span>' in defaults_models
    defaults_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(defaults)["app.js"], defaults, "report",
                               IDS, [], evals=_served(defaults[EVALS], defaults["generated_at_epoch"]))
    assert defaults_out["html"]["mc-rp-models"] == defaults_models

    for mix, expected_sub, expected_empty in (
        ({"version": 3, "since": None, "rows": []}, "mix version 3",
         "No jobs under the current mix yet. Mix version 3."),
        ({"version": None, "since": 1763856000.0, "rows": []}, "tracked defaults · saved 2025-11-23 00:00 UTC",
         "No jobs under the current mix yet. Tracked defaults, saved 2025-11-23 00:00 UTC."),
    ):
        case_snap = copy.deepcopy(saved)
        case_snap["harness_report"]["since_mix"] = mix
        case_html = render_page(case_snap, "report.html")
        case_models = _models_html(case_html)
        assert f'<span class="mc-rp-sub">{expected_sub}</span>' in case_models
        assert expected_empty in case_models
        case_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(case_snap)["app.js"], case_snap, "report",
                               IDS, [], evals=_served(case_snap[EVALS], case_snap["generated_at_epoch"]))
        assert case_out["html"]["mc-rp-models"] == case_models


def _producer_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute(
        "CREATE TABLE jobs ("
        "id TEXT PRIMARY KEY, repo TEXT, ticket_id TEXT, action TEXT, recipient TEXT, "
        "state TEXT, created_at REAL, handoff_comment_id TEXT, detail TEXT)"
    )
    job_telemetry.ensure_table(con)
    return con


def _insert_producer_job(
    con: sqlite3.Connection,
    job_id: str,
    *,
    harness: str,
    state: str,
    created_at: float,
    updated_at: float,
    finished_at: float | None,
    tokens_in: int = 0,
    tokens_cached: int = 0,
    tokens_out: int = 0,
    cost_usd: float | None = None,
    tokens_unknown: int = 0,
) -> None:
    con.execute(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (job_id, "maxharris1/factory", job_id, "build", harness, state, created_at, None, "{}"),
    )
    cols = (
        "job_id, bot, harness, repo, started_at, updated_at, finished_at, elapsed_seconds, "
        "events, turns, tool_calls, files_touched, commands, test_runs, "
        "tokens_in, tokens_cached, tokens_out, cost_usd, steps, tokens_unknown"
    )
    con.execute(
        f"INSERT INTO job_telemetry ({cols}) VALUES ({', '.join('?' * 20)})",
        (
            job_id, f"{harness}-bot", harness, "maxharris1/factory",
            created_at, updated_at, finished_at, 60, 1, 1, "{}", 0, 0, 0,
            tokens_in, tokens_cached, tokens_out, cost_usd, "[]", tokens_unknown,
        ),
    )


def _producer_snapshot(seeded: dict, con: sqlite3.Connection, now: float) -> dict:
    tele = dashboard_telemetry.read_telemetry(con, now)
    (week,) = harness_report.windowed(con, [harness_report.Window(now - 7 * 86400)])
    snap = _with(seeded, _bundle(NEWEST), tele["rollup"])
    snap["harness_report"] = {
        "last_7_days": {"since": now - 7 * 86400, "rows": [harness_report.as_json(r) for r in week]},
        "since_mix": {"version": None, "since": None, "rows": []},
    }
    return snap


@needs_node
def test_tokens_cost_preserves_reported_spend_and_matches_displayed_population(tmp_path: Path, seeded: dict) -> None:
    now = 1790000000.0
    con = _producer_db()
    _insert_producer_job(
        con, "j1", harness="claude", state="done",
        created_at=now - 7 * 86400 - 60, updated_at=now - 7 * 86400 + 60, finished_at=now - 7 * 86400 + 60,
        cost_usd=12.0,
    )
    _insert_producer_job(
        con, "j2", harness="claude", state="done",
        created_at=now - 120, updated_at=now - 10, finished_at=now - 10,
        tokens_in=1_000_000, cost_usd=None,
    )
    snap = _producer_snapshot(seeded, con, now)
    server_html = render_page(snap, "report.html")
    usage_html = _usage_html(server_html)
    assert _grid_rows(usage_html, "mc-rp-g6") == [
        ["claude", "2", "1,000,000", "0", "0", "$15.00 estimated"],
        ["all", "2", "1M", "", "0", "$15.00 estimated"],
    ]
    assert _foot_line(usage_html) == "0 jobs with unknown cost"
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS, [],
                      evals=_served(snap[EVALS], snap["generated_at_epoch"]))
    assert out["html"]["mc-rp-usage"] == usage_html

    con2 = _producer_db()
    _insert_producer_job(
        con2, "c1", harness="claude", state="done",
        created_at=now - 300, updated_at=now - 200, finished_at=now - 200,
        tokens_in=200_000, cost_usd=10.0,
    )
    _insert_producer_job(
        con2, "c2", harness="claude", state="running",
        created_at=now - 60, updated_at=now - 5, finished_at=None,
        tokens_unknown=1,
    )
    _insert_producer_job(
        con2, "x1", harness="codex", state="running",
        created_at=now - 50, updated_at=now - 5, finished_at=None,
        tokens_unknown=1,
    )
    _insert_producer_job(
        con2, "g1", harness="grok", state="done",
        created_at=now - 100, updated_at=now - 20, finished_at=now - 20,
        tokens_in=50_000, cost_usd=None,
    )
    snap2 = _producer_snapshot(seeded, con2, now)
    server_html2 = render_page(snap2, "report.html")
    usage_html2 = _usage_html(server_html2)
    assert _grid_rows(usage_html2, "mc-rp-g6") == [
        ["claude", "2", "200,000", "0", "0", "$10.00"],
        ["other", "1", "50,000", "0", "0", "unknown"],
        ["codex", "1", "0", "0", "0", "unknown"],
        ["all", "4", "250K", "", "0", "$10.00"],
    ]
    assert _foot_line(usage_html2) == (
        "3 jobs with unknown cost (claude 1, codex 1, other 1) · 2 report no token usage"
    )
    out2 = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap2)["app.js"], snap2, "report", IDS, [],
                       evals=_served(snap2[EVALS], snap2["generated_at_epoch"]))
    assert out2["html"]["mc-rp-usage"] == usage_html2


@needs_node
def test_empty_telemetry_rollup_shows_known_zero_unknown_cost_jobs(tmp_path: Path, seeded: dict) -> None:
    now = 1790000000.0
    con = _producer_db()
    snap = _producer_snapshot(seeded, con, now)
    assert snap["telemetry"]["state"] == "empty"
    view = report.tokens_view(snap)
    assert view.unknown_cost_total == 0
    assert view.foot == "0 jobs with unknown cost"
    server_html = render_page(snap, "report.html")
    usage_html = _usage_html(server_html)
    assert '<p class="mc-rp-empty">no telemetry</p>' in usage_html
    assert _foot_line(usage_html) == "0 jobs with unknown cost"
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS, [],
                      evals=_served(snap[EVALS], snap["generated_at_epoch"]))
    assert out["html"]["mc-rp-usage"] == usage_html

    for bad_telemetry in (
        None,
        dashboard_telemetry._empty_rollup("none"),
        dashboard_telemetry._empty_rollup("unreadable"),
    ):
        missing = _with(seeded, _bundle(NEWEST), bad_telemetry)
        missing_view = report.tokens_view(missing)
        assert missing_view.unknown_cost_total is None
        assert missing_view.foot is None
        missing_html = _usage_html(render_page(missing, "report.html"))
        assert '<p class="mc-rp-empty">no telemetry</p>' in missing_html
        assert "0 jobs with unknown cost" not in missing_html
        missing_out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(missing)["app.js"], missing, "report",
                                  IDS, [], evals=_served(missing[EVALS], missing["generated_at_epoch"]))
        assert missing_out["html"]["mc-rp-usage"] == missing_html


DAY = 86400


def _shipping(snapshot: dict, times: list[float | None]) -> dict:
    snap = copy.deepcopy(snapshot)
    template = snap["tickets"][0]
    for i, at in enumerate(times):
        row = copy.deepcopy(template)
        row["id"], row["state"], row["shipped_at"] = f"ship-{i}", "merged", at
        snap["tickets"].append(row)
    return snap


def _days(html: str) -> list[tuple[str, int, str]]:
    return [(html_lib.unescape(label), int(n), height) for label, n, height in re.findall(
        r'<li class="mc-rp-day" aria-label="([^"]*)"><span class="mc-rp-dn">([^<]*)</span>'
        r'<span class="mc-rp-col" aria-hidden="true"><span class="mc-rp-dfill" style="height:([^"]*)"></span>'
        r'</span></li>', html)]


def test_ac3_fourteen_bars_sum_to_the_shipped_tickets(seeded: dict) -> None:
    now = seeded["generated_at_epoch"]
    times = [now, now - 1, now - DAY, now - DAY + 0.5, now - 14 * DAY + 1, now - 14 * DAY, now + 5, None,
             now - 3.5 * DAY, now - 3.2 * DAY, now - 10 * DAY - 7, now - 13 * DAY - 1]
    snap = _shipping(seeded, times)
    html = report.render_main(snap)
    assert html.count('<li class="mc-rp-day"') == 14
    days = _days(_usage_html(html))
    assert len(days) == 14
    counts = [n for _, n, _ in days]
    in_window = sum(1 for t in times if t is not None and now - 14 * DAY < t <= now)
    assert sum(counts) == in_window == 9
    assert counts == [2, 0, 0, 1, 0, 0, 0, 0, 0, 0, 2, 0, 1, 3]
    assert [h for _, _, h in days] == ["66.7%", "0.0%", "0.0%", "33.3%", "0.0%", "0.0%", "0.0%", "0.0%", "0.0%",
                                       "0.0%", "66.7%", "0.0%", "33.3%", "100.0%"]
    assert days[13][0] == "3 shipped in the last 24 hours"
    assert days[12][0] == "1 shipped between 2 and 1 days ago"
    assert days[0][0] == "2 shipped between 14 and 13 days ago"
    assert '<span class="mc-rp-sub">9 shipped · last two weeks</span>' in html

    none = _days(_usage_html(report.render_main(seeded)))
    assert [(n, h) for _, n, h in none] == [(0, "0.0%")] * 14


@needs_node
def test_ac3_script_draws_the_same_shipped_bars(tmp_path: Path, full: dict) -> None:
    now = full["generated_at_epoch"]
    snap = _shipping(full, [now, now - DAY, now - 14 * DAY + 1, now - 14 * DAY, now + 5, None, now - 6.5 * DAY])
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS, [],
                      evals=_served(snap[EVALS], now))
    server = _usage_html(report.render_main(snap))
    assert sum(n for _, n, _ in _days(server)) == 4
    assert out["html"]["mc-rp-usage"] == server


def _mfacts(html: str) -> dict[str, str]:
    return {html_lib.unescape(k): html_lib.unescape(v) for k, v in re.findall(
        r'<div class="mc-rp-mf"><span>([^<]*)</span><b>([^<]*)</b></div>', _measures_html(html))}


SPANS = {"week": "last_7_days", "four_weeks": "last_28_days"}
LEAVES = [
    ("wait_on_approver", span, field, label)
    for span in SPANS.values()
    for field, label in (("p50_seconds", "median wait"), ("p90_seconds", "90th percentile"),
                         ("tickets", "tickets timed"))
] + [
    ("wait_on_approver", "waiting_now", "count", "waiting on you now"),
    ("wait_on_approver", "waiting_now", "oldest_seconds", "oldest waiting"),
] + [
    ("flow", span, field, label)
    for span in SPANS.values()
    for field, label in (("working_share_p50", "median working share"), ("tickets", "shipped tickets timed"))
] + [
    ("ci", span, field, label)
    for span in SPANS.values()
    for field, label in (("runner_wait_p50_seconds", "runner wait median"),
                         ("runner_wait_p90_seconds", "runner wait 90th"),
                         ("runner_waits", "runner waits"), ("red_runs", "red runs"))
]
KNOWN = {
    "week": {"median wait": "3h 20m", "90th percentile": "8h 20m", "tickets timed": "6",
             "waiting on you now": "3", "oldest waiting": "2d 7h",
             "median working share": "42%", "shipped tickets timed": "8",
             "runner wait median": "1m 35s", "runner wait 90th": "10m 10s", "runner waits": "17", "red runs": "2"},
    "four_weeks": {"median wait": "1h 15m", "90th percentile": "1d 3h", "tickets timed": "9",
                   "waiting on you now": "3", "oldest waiting": "2d 7h",
                   "median working share": "27%", "shipped tickets timed": "31",
                   "runner wait median": "2m 10s", "runner wait 90th": "15m 05s", "runner waits": "57",
                   "red runs": "5"},
}
NOT_MEASURED = ["Is the capacity used?", "Did shipped work hold?"]


def _measured(seeded: dict, measures: dict | None) -> dict:
    snap = copy.deepcopy(seeded)
    snap.pop("measures", None)
    if measures is not None:
        snap["measures"] = measures
    return snap


def test_measures_draw_the_snapshot_values(seeded: dict) -> None:
    snap = _measured(seeded, MEASURES)
    for key, expected in KNOWN.items():
        html = report.render_main(snap, _window(key))
        assert _mfacts(html) == expected, key
        sub = {"week": "last 7 days", "four_weeks": "last 28 days"}[key]
        assert f'Worth measuring next</span><span class="mc-rp-sub">{sub}</span>' in html
    cards = re.findall(r'<div class="mc-rp-mcard"><span class="mc-rp-lab">([^<]*)</span>'
                       r'<b class="mc-rp-metric">([^<]*)</b>(<span class="mc-rp-cap">not measured yet</span>)?',
                       _measures_html(report.render_main(snap)))
    assert [(q, bool(cap)) for q, _, cap in cards] == [
        ("How long do I hold things up?", False), ("How much of a ticket is waiting?", False),
        ("Is the capacity used?", True), ("Does CI slow the line?", False), ("Did shipped work hold?", True)]


@pytest.mark.parametrize("block, span, field, label", LEAVES)
def test_ac5_unknown_measure_is_not_zero(seeded: dict, block: str, span: str, field: str, label: str) -> None:
    measures = copy.deepcopy(MEASURES)
    measures[block][span][field] = "unknown"
    keys = [k for k, s in SPANS.items() if s == span] or list(SPANS)
    for key in keys:
        facts = _mfacts(report.render_main(_measured(seeded, measures), _window(key)))
        assert facts[label] == "unknown", (key, facts)
        assert facts == dict(KNOWN[key], **{label: "unknown"}), key


def test_ac5_known_zero_reads_zero_and_missing_reads_unknown(seeded: dict) -> None:
    zeros = copy.deepcopy(MEASURES)
    for block, span, field, _ in LEAVES:
        zeros[block][span][field] = 0
    zero = {label: "0" for label in KNOWN["week"]}
    zero.update({label: "0s" for label in ("median wait", "90th percentile", "oldest waiting",
                                             "runner wait median", "runner wait 90th")})
    zero["median working share"] = "0%"
    for key in SPANS:
        assert _mfacts(report.render_main(_measured(seeded, zeros), _window(key))) == zero, key

    for key in KEYS:
        html = report.render_main(_measured(seeded, None), _window(key))
        assert _mfacts(html) == {label: "unknown" for label in KNOWN["week"]}, key
        assert _measures_html(html).count('<span class="mc-rp-cap">not measured yet</span>') == 2

    partial = copy.deepcopy(MEASURES)
    del partial["ci"]
    partial["flow"]["last_7_days"] = None
    partial["wait_on_approver"]["last_7_days"]["tickets"] = True
    facts = _mfacts(report.render_main(_measured(seeded, partial)))
    for label in ("runner wait median", "runner wait 90th", "runner waits", "red runs", "median working share",
                  "shipped tickets timed", "tickets timed"):
        assert facts[label] == "unknown", label

    every = _mfacts(report.render_main(_measured(seeded, MEASURES), _window("all")))
    windowed = {label: "unknown" for label in KNOWN["week"]}
    windowed.update({"waiting on you now": "3", "oldest waiting": "2d 7h"})
    assert every == windowed
    assert '<span class="mc-rp-sub">no all-time window</span>' in report.render_main(seeded, _window("all"))


@needs_node
@pytest.mark.parametrize("key", KEYS)
def test_script_measures_match_the_server(tmp_path: Path, five: dict, key: str) -> None:
    partial = copy.deepcopy(MEASURES)
    partial["ci"]["last_7_days"]["red_runs"] = "unknown"
    partial["flow"]["last_28_days"]["working_share_p50"] = 0
    snap = _measured(five, partial)
    out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS,
                      [["press", ["data-window", key]]], evals=_served(snap[EVALS], snap["generated_at_epoch"]))
    assert out["html"]["mc-rp-measures"] == _measures_html(report.render_main(snap, _window(key)))


DIGEST_SAMPLE = {
    "failure_causes": [
        {"cause": "rebase conflict <sha> & retry", "count": 1234},
        {"cause": "test timeout", "count": 5},
    ],
    "conflict_files": [
        {"path": "lib/dashboard_pages/report.py", "count": 7},
    ],
    "overruled_reasons": [
        {"cause": "stale review <old>", "count": 3},
    ],
    "decisions": {"another_round": 11, "overrule": 3, "split": 2},
    "qa_by_runner": [
        {
            "runner": "qa-gemini", "passed": 1005, "failed": 12, "blocked": 2, "cancelled": 1,
            "lanes": 14, "lane_hours": 6.24, "queue_wait_hours": 1.5,
        },
        {"runner": "qa-local", "passed": 3, "failed": 0, "blocked": 0, "cancelled": 0},
    ],
    "account_totals": [
        {
            "account": "acct-<main>", "jobs": 1200, "tokens_in": 4_567_890, "tokens_cached": 3_210_000,
            "tokens_out": 123_456, "shadow_usd": 12.345,
        },
        {
            "account": "acct-zero", "jobs": 0, "tokens_in": 0, "tokens_cached": 0,
            "tokens_out": 0, "shadow_usd": 0.0,
        },
    ],
}

SCORECARD_SAMPLE = [
    {
        "role": "build", "harness": "claude", "model": "claude-sonnet-4-6", "effort": "high",
        "jobs": 24, "tickets": 12, "r1_approve_pct": 62.5, "avg_review_rounds": 1.45,
        "fail_pct": 12.5, "exit0_fail_pct": 12.5, "avg_total_tokens": 1000.5,
        "median_elapsed_seconds": 95.4, "shadow_usd_per_ticket": 0.125,
    },
    {
        "role": "review", "harness": "codex", "model": "gpt-5-codex", "effort": "medium",
        "jobs": 10, "tickets": 5, "r1_approve_pct": 0.0, "avg_review_rounds": 0.0,
        "fail_pct": 0.0, "median_elapsed_seconds": 0.0, "shadow_usd_per_ticket": 0.0,
    },
    {
        "role": "qa", "harness": "gemini", "model": "", "effort": "",
        "jobs": 3, "tickets": 2, "r1_approve_pct": None, "avg_review_rounds": None,
        "fail_pct": None, "median_elapsed_seconds": None, "shadow_usd_per_ticket": None,
    },
]


def _digest_cards(html: str) -> list[tuple[str, list[tuple[str, str]]]]:
    grid = re.search(r'<div class="mc-rp-mgrid">(.*?)</div><h3 class="mc-rp-dsub">', html, flags=re.S)
    assert grid, "digest renders .mc-rp-mgrid"
    cards = []
    for body in re.findall(
        r'<div class="mc-rp-mcard">(.*?)</div>(?=<div class="mc-rp-mcard">|$)', grid.group(1), flags=re.S,
    ):
        lab = re.search(r'<span class="mc-rp-lab">([^<]*)</span>', body)
        rows = [(html_lib.unescape(k), html_lib.unescape(v)) for k, v in re.findall(
            r'<div class="mc-rp-mf"><span>([^<]*)</span><b>([^<]*)</b></div>', body)]
        cards.append((html_lib.unescape(lab.group(1)) if lab else "", rows))
    return cards


@needs_node
def test_digest_and_scorecard_populated_render_and_match_script(tmp_path: Path, seeded: dict) -> None:
    bundle = _bundle(NEWEST, OLDER)
    bundle["weekly_digest"] = copy.deepcopy(DIGEST_SAMPLE)
    bundle["model_scorecard"] = copy.deepcopy(SCORECARD_SAMPLE)
    snap = _with(seeded, bundle, TELEMETRY)

    for key in KEYS:
        server = report.render_main(snap, _window(key))
        digest_html = _digest_html(server)
        scorecard_html = _scorecard_html(server)
        assert '<span class="mc-rp-sub">week of 2026-11-23</span>' in digest_html, key
        assert '<span class="mc-rp-sub">week of 2026-11-23</span>' in scorecard_html, key

    server_html = render_page(snap, "report.html")
    digest_html = _digest_html(server_html)
    scorecard_html = _scorecard_html(server_html)
    assert "rebase conflict &lt;sha&gt; &amp; retry" in digest_html
    assert "stale review &lt;old&gt;" in digest_html
    assert "acct-&lt;main&gt;" in digest_html
    assert "mc-rp-kv" not in digest_html
    assert _digest_cards(digest_html) == [
        ("Failure causes", [("rebase conflict <sha> & retry", "1,234"), ("test timeout", "5")]),
        ("Conflict files", [("lib/dashboard_pages/report.py", "7")]),
        ("Decisions & overrules", [
            ("Another round", "11"), ("Overrule", "3"), ("Split", "2"), ("stale review <old>", "3"),
        ]),
        ("QA by runner", [
            ("qa-gemini", "1,005 / 12 / 2 / 1 · 14 lanes, 6.2 h, 1.5 h wait"), ("qa-local", "3 / 0 / 0 / 0"),
        ]),
    ]
    assert (
        '<span class="mc-rp-cap">passed / failed / blocked / cancelled · lanes, run hours, queue wait</span>'
        in digest_html
    )
    assert '<h3 class="mc-rp-dsub">Account tokens &amp; shadow spend</h3>' in digest_html
    assert _grid_rows(digest_html, "mc-rp-g6") == [
        ["acct-<main>", "1,200", "4,567,890", "3,210,000", "123,456", "$12.35"],
        ["acct-zero", "0", "0", "0", "0", "$0.00"],
    ]

    assert _grid_rows(scorecard_html, "mc-rp-g11") == [
        ["build", "claude", "claude-sonnet-4-6", "high", "24", "12", "62.5%", "1.5", "12.5%", "12.5%", "1,001", "1m 35s", "$0.13"],
        ["review", "codex", "gpt-5-codex", "medium", "10", "5", "0.0%", "0.0", "0.0%", "unknown", "unknown", "0s", "$0.00"],
        ["qa", "gemini", "unknown", "unknown", "3", "2", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown"],
    ]
    assert 'class="mc-rp-v mc-rp-h-claude"' in scorecard_html
    assert 'class="mc-rp-v mc-rp-h-codex"' in scorecard_html
    assert 'class="mc-rp-v mc-rp-h-gemini"' in scorecard_html
    assert scorecard_html.count('<span class="mc-rp-v mc-rp-muted">unknown</span>') == 11

    for key in KEYS:
        out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report", IDS,
                          [["press", ["data-window", key]]],
                          evals=_served(snap[EVALS], snap["generated_at_epoch"]))
        expected = report.render_main(snap, _window(key))
        assert out["html"]["mc-rp-digest"] == _digest_html(expected), key
        assert out["html"]["mc-rp-scorecard"] == _scorecard_html(expected), key

    none_model = copy.deepcopy(snap)
    none_model[EVALS]["model_scorecard"][2]["model"] = None
    none_model[EVALS]["model_scorecard"][2]["effort"] = None
    assert _scorecard_html(render_page(none_model, "report.html")) == scorecard_html


@needs_node
def test_digest_and_scorecard_absent_partial_and_empty_states(tmp_path: Path, seeded: dict) -> None:
    absent = _with(seeded, _bundle(NEWEST), TELEMETRY)
    absent_html = render_page(absent, "report.html")
    assert '<p class="mc-rp-empty">No weekly digest yet.</p>' in _digest_html(absent_html)
    assert '<p class="mc-rp-empty">No model scorecard yet.</p>' in _scorecard_html(absent_html)

    only_digest = copy.deepcopy(absent)
    only_digest[EVALS]["weekly_digest"] = copy.deepcopy(DIGEST_SAMPLE)
    only_digest_html = render_page(only_digest, "report.html")
    assert "Failure causes" in _digest_html(only_digest_html)
    assert '<p class="mc-rp-empty">No model scorecard yet.</p>' in _scorecard_html(only_digest_html)

    only_scorecard = copy.deepcopy(absent)
    only_scorecard[EVALS]["model_scorecard"] = copy.deepcopy(SCORECARD_SAMPLE)
    only_scorecard_html = render_page(only_scorecard, "report.html")
    assert '<p class="mc-rp-empty">No weekly digest yet.</p>' in _digest_html(only_scorecard_html)
    assert len(_grid_rows(_scorecard_html(only_scorecard_html), "mc-rp-g11")) == 3

    empty_rollups = copy.deepcopy(absent)
    empty_rollups[EVALS]["weekly_digest"] = {
        "failure_causes": [],
        "conflict_files": [],
        "overruled_reasons": [],
        "decisions": {"another_round": 0, "overrule": 0, "split": 0},
        "qa_by_runner": [],
        "account_totals": [],
    }
    empty_rollups[EVALS]["model_scorecard"] = []
    empty_html = render_page(empty_rollups, "report.html")
    empty_digest = _digest_html(empty_html)
    empty_scorecard = _scorecard_html(empty_html)
    assert _digest_cards(empty_digest) == [
        ("Failure causes", []),
        ("Conflict files", []),
        ("Decisions & overrules", [("Another round", "0"), ("Overrule", "0"), ("Split", "0")]),
        ("QA by runner", []),
    ]
    assert empty_digest.count("none recorded") == 5
    assert '<p class="mc-rp-empty">none recorded</p>' in empty_digest
    assert '<p class="mc-rp-empty">No scored jobs in the latest weekly report.</p>' in empty_scorecard

    no_weeks = _with(seeded, _bundle(), TELEMETRY)
    no_weeks_html = render_page(no_weeks, "report.html")
    assert '<span class="mc-rp-sub">latest weekly report</span>' in _digest_html(no_weeks_html)
    assert '<span class="mc-rp-sub">latest weekly report</span>' in _scorecard_html(no_weeks_html)

    for case in (absent, only_digest, only_scorecard, empty_rollups, no_weeks):
        out = run_harness(tmp_path, POLL_HARNESS, render_static_assets(case)["app.js"], case, "report", IDS, [],
                          evals=_served(case[EVALS], case["generated_at_epoch"]))
        expected = render_page(case, "report.html")
        assert out["html"]["mc-rp-digest"] == _digest_html(expected)
        assert out["html"]["mc-rp-scorecard"] == _scorecard_html(expected)


@needs_node
def test_released_populated_rollups_replace_server_markers(tmp_path: Path, seeded: dict) -> None:
    bundle = _bundle(NEWEST, OLDER)
    bundle["weekly_digest"] = copy.deepcopy(DIGEST_SAMPLE)
    bundle["model_scorecard"] = copy.deepcopy(SCORECARD_SAMPLE)
    full_rollups = _with(seeded, bundle, TELEMETRY)
    bare_html = render_page(_with(seeded, None, TELEMETRY), "report.html")
    status = _with(full_rollups, None, TELEMETRY)

    held = run_harness(tmp_path, _server_drawn(bare_html), render_static_assets(full_rollups)["app.js"],
                       status, "report", IDS, [["poll", {}]],
                       evals={**_served(bundle, full_rollups["generated_at_epoch"]), "hold": True})
    assert held["html"]["mc-rp-digest"] == "<p>server mc-rp-digest</p>"
    assert held["html"]["mc-rp-scorecard"] == "<p>server mc-rp-scorecard</p>"

    released = run_harness(tmp_path, _server_drawn(bare_html), render_static_assets(full_rollups)["app.js"],
                           status, "report", IDS, [["release", None]],
                           evals={**_served(bundle, full_rollups["generated_at_epoch"]), "hold": True})
    expected = render_page(full_rollups, "report.html")
    assert released["html"]["mc-rp-digest"] == _digest_html(expected)
    assert released["html"]["mc-rp-scorecard"] == _scorecard_html(expected)


def _polling_with_errors() -> str:
    setup = "const steps = [];"
    output = "JSON.stringify({fetches, steps,"
    assert setup in POLLING and output in POLLING
    return (
        POLLING.replace(
            setup,
            f"{setup}\nconst errors = [];\nconsole.error = (...args) => errors.push(args.map(String).join(' '));",
            1,
        )
        .replace(output, "JSON.stringify({fetches, steps, errors,", 1)
    )


def _mixed_version_snapshot(full: dict) -> tuple[dict, dict]:
    bundle = _bundle(NEWEST, OLDER)
    bundle["weekly_digest"] = copy.deepcopy(DIGEST_SAMPLE)
    bundle["model_scorecard"] = copy.deepcopy(SCORECARD_SAMPLE)
    snap = _measured(_with(full, bundle, TELEMETRY), copy.deepcopy(MEASURES))
    return snap, bundle


@needs_node
def test_report_refresh_preserves_existing_sections_on_pre_publish_markup(tmp_path: Path, full: dict) -> None:
    snap, bundle = _mixed_version_snapshot(full)
    pre_publish_ids = [
        "mc-rp-week", "mc-rp-windows", "mc-rp-tiles", "mc-rp-ship", "mc-rp-usage",
        "mc-rp-models", "mc-rp-measures",
    ]
    out = run_harness(
        tmp_path, _polling_with_errors(), render_static_assets(snap)["app.js"],
        _with(snap, None, TELEMETRY), "report", pre_publish_ids,
        [["release", None], ["click", {"attr": {"data-window": "all"}}]],
        evals={**_served(bundle, snap["generated_at_epoch"]), "hold": True},
    )
    expected = report.render_main(snap, _window("all"))
    assert out["errors"] == []
    assert 'data-window="all" aria-pressed="true"' in out["html"]["mc-rp-windows"]
    assert "no all-time window" in out["html"]["mc-rp-measures"]
    assert out["text"]["mc-rp-week"] == html_lib.unescape(_week_line(expected))
    assert out["html"]["mc-rp-windows"] == _windows_html(expected)
    assert out["html"]["mc-rp-tiles"] == _tiles_html(expected)
    assert out["html"]["mc-rp-ship"] == _ship_html(expected)
    assert out["html"]["mc-rp-usage"] == _usage_html(expected)
    assert out["html"]["mc-rp-models"] == _models_html(expected)
    assert out["html"]["mc-rp-measures"] == _measures_html(expected)


@needs_node
@pytest.mark.parametrize(
    ("present_ids", "checked_sections"),
    [
        (
            [i for i in IDS if i != "mc-rp-scorecard"],
            (("mc-rp-digest", _digest_html), ("mc-rp-measures", _measures_html)),
        ),
        (
            [i for i in IDS if i != "mc-rp-digest"],
            (("mc-rp-scorecard", _scorecard_html), ("mc-rp-measures", _measures_html)),
        ),
        (
            ["mc-rp-tiles", "mc-rp-measures"],
            (("mc-rp-tiles", _tiles_html), ("mc-rp-measures", _measures_html)),
        ),
        (
            [i for i in IDS if i != "mc-rp-measures"],
            (("mc-rp-digest", _digest_html), ("mc-rp-scorecard", _scorecard_html)),
        ),
    ],
    ids=["only-digest", "only-scorecard", "minimal-tiles-and-measures", "no-measures"],
)
def test_report_guards_each_section_independently(
    tmp_path: Path, full: dict, present_ids: list[str], checked_sections: tuple,
) -> None:
    snap, bundle = _mixed_version_snapshot(full)
    out = run_harness(
        tmp_path, _polling_with_errors(), render_static_assets(snap)["app.js"],
        _with(snap, None, TELEMETRY), "report", present_ids, [],
        evals=_served(bundle, snap["generated_at_epoch"]),
    )
    expected = report.render_main(snap, _window("week"))
    assert out["errors"] == []
    for section_id, extract in checked_sections:
        assert out["html"][section_id] == extract(expected), section_id
