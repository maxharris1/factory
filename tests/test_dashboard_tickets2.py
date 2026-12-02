from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from lib.dashboard import render_pages, render_static_assets, write_snapshot_pages
from lib.dashboard_page import render_page
from lib.dashboard_pages import mc_shell, tickets, tickets2
from lib.dashboard_pages.common import ticket_page_href
from lib.dashboard_pages.shell import LIVE_PAGES, px_job_strip, px_strip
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
README = Path(__file__).resolve().parents[1] / "lib" / "dashboard_pages" / "README.md"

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
    "const broken = !!seeded && seeded[1] === '!throw';\n"
    "global.localStorage = {\n"
    "  getItem: k => { if (broken) throw new Error('denied'); return k in stored ? stored[k] : null; },\n"
    "  setItem: (k, v) => { if (broken) throw new Error('denied'); saves.push([k, String(v)]); stored[k] = String(v); }};\n"
    "eval(script);",
).replace(
    "    } else if (kind === 'poll') {",
    "    } else if (kind === 'view') {\n"
    "      const views = ids['mc-tk-views'];\n"
    "      steps.push({view: ids['mc-tk-body'].attrs['data-view'], fetches, saves: saves.slice(),\n"
    "        pressed: views.children.map(b => [b.attrs['data-tk-view'], b.attrs['aria-pressed']])});\n"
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


def _panel_body(html: str) -> str:
    match = re.search(
        r'<div class="mc-tk-body" id="mc-tk-body" data-view="board">(.*?)</div></section>',
        html,
        flags=re.S,
    )
    assert match, "tickets.html renders #mc-tk-body inside #mc-tk-open"
    return match.group(1)


def _panel_views(html: str) -> str:
    match = re.search(
        r'<div class="mc-tk-views" id="mc-tk-views" role="group" aria-label="View">(.*?)</div>'
        r'<div class="mc-tk-body"',
        html,
        flags=re.S,
    )
    assert match, "tickets.html renders #mc-tk-views before #mc-tk-body"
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
        "101": px_strip(key("101"), state="stuck", height=8),
        "100": px_strip(key("100"), effect="static", tint="#ff9e64", height=8),
        "99": px_strip(key("99"), effect="static", tint="#ff9e64", height=8),
        "3": px_strip(key("3"), effect="conveyor", tint="bot", bot="grok", still=True, height=8),
        "1": px_job_strip(running["1"], height=8),
        "2": px_job_strip(running["2"], height=8),
        **{str(i): px_strip(key(str(i)), state="unknown", height=8) for i in range(4, 9)},
    }
    assert 'data-px-key="job-' in strips["1"] and 'data-still="true"' in strips["3"]


@needs_node
@pytest.mark.parametrize("case", ["seeded", "empty", "busy", "overflow", "strips", "no_chart"])
def test_script_matches_server_markup_across_snapshots(tmp_path: Path, request, seeded: dict, case: str) -> None:
    if case == "overflow":
        snapshot = _overflow_snapshot(seeded)
    elif case == "strips":
        snapshot = _strips_snapshot(seeded)
    elif case == "no_chart":
        snapshot = copy.deepcopy(seeded)
        snapshot["statechart"] = None
    else:
        snapshot = request.getfixturevalue(case)

    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(
        tmp_path, POLL_HARNESS, script, snapshot, "tickets", ["mc-tk-count", "mc-tk-views", "mc-tk-body"], []
    )
    server_html = render_page(snapshot, "tickets.html")
    assert out["text"]["mc-tk-count"] == _panel_count(server_html)
    assert out["html"]["mc-tk-views"] == _panel_views(server_html)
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

    before_cols = {col.phase: col for col in tickets2.view_model(snap1).columns}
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
    promoted_cols = {col.phase: col for col in tickets2.view_model(snap_promote).columns}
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

    view = tickets2.view_model(snap)
    build = next(col for col in view.columns if col.phase == "Build")
    cards = {card.key: card for card in (*build.shown, *build.more)}
    for tid, _recipient, _js, _sc, _ov, expected_status, expected_tone in cases:
        card = cards[f"maxharris1/cleffy#{tid}"]
        assert (card.status, card.tone) == (expected_status, expected_tone), tid

    rendered = tickets2.render_main(snap)
    assert "data-tone=" not in rendered
    for tid, _recipient, _js, _sc, _ov, expected_status, expected_tone in cases:
        key = f"maxharris1/cleffy#{tid}"
        assert f'data-card="{key}"><a class="mc-tk-card mc-tk-{expected_tone}"' in rendered, tid
        assert f'<span class="mc-tk-status">{expected_status}</span>' in rendered, tid

    assert "[data-tone" not in tickets2.CSS
    for tone in ("live", "warn", "bad"):
        assert f".mc-tk-card.mc-tk-{tone}" in tickets2.CSS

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
    board_match = re.search(r'<div class="mc-tk-board" data-pane="board">(.*?)<table', body, flags=re.S)
    table_match = re.search(r'<table class="mc-tk-table" data-pane="table">(.*?)</table>', body, flags=re.S)
    assert board_match and table_match, body
    on_board = sorted(re.findall(r'data-ticket="([^"]*)"', board_match.group(1)))
    in_table = sorted(re.findall(r'data-ticket="([^"]*)"', table_match.group(1)))
    assert on_board == expected
    assert in_table == expected
    assert sorted(re.findall(r'data-row="([^"]*)"', table_match.group(1))) == expected
    if not expected:
        assert '<tr><td class="mc-tk-empty" colspan="4">no open tickets</td></tr>' in table_match.group(1)


def test_server_renders_the_view_toggle_with_board_pressed(seeded: dict) -> None:
    for snapshot in (seeded, dict(copy.deepcopy(seeded), statechart=None)):
        html = render_pages(snapshot)["tickets.html"]
        assert _panel_views(html) == (
            '<button class="mc-tk-view" type="button" data-tk-view="board" aria-pressed="true">Board</button>'
            '<button class="mc-tk-view" type="button" data-tk-view="table" aria-pressed="false">Table</button>'
        )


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
    board_pressed = [["board", "true"], ["table", "false"]]
    table_pressed = [["board", "false"], ["table", "true"]]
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
    ("stored", "view"), [("table", "table"), ("board", "board"), ("sideways", "board"), ("!throw", "board")]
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


def test_dashboard_pages_readme_maps_every_built_mc_screen_to_its_owner() -> None:
    text = README.read_text(encoding="utf-8")
    assert '(each page says only "This screen is not built yet.")' not in text
    table_rows = [line for line in text.splitlines() if line.startswith("|")]
    built_pages = [page for page in mc_shell.MC_PAGES if page.main is not None]
    assert built_pages
    for page in built_pages:
        owner = f"{page.main.__module__.rsplit('.', 1)[-1]}.py"
        assert any(f"`{page.name}`" in row and f"`{owner}`" in row for row in table_rows), (page.name, owner)
