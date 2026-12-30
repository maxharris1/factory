"""The Mission Control shell in headless Chrome: the phone tab bar, the artboard layout and motion (#2261)."""

from __future__ import annotations

import contextlib
import concurrent.futures
import functools
import http.server
import html
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

from lib import lane_limit
from lib.dashboard import _blocked_by, collect_snapshot, render_pages, tickets_json, write_snapshot_pages
from lib.dashboard_evals import evals_json
from lib.dashboard_pages import backlog, inbox, mc_shell
from lib.feeder.runner import validate_linear_branch
from lib.schema import EFFORTS
from scripts import verify_dashboard
from tests import test_dashboard_machine as machine_test
from tests import test_dashboard_mc_accounts as accounts_test
from tests import test_dashboard_tickets as tickets_test
from tests import test_verify_dashboard as verifier
from tests.test_dashboard_backlog import PACK
from tests.test_dashboard_floor import _crowded, _disabled, _fourteen, _held, _rooms
from tests.test_dashboard_inbox import ARTBOARD_SAMPLES, PACK as DRIVER_PACK
from tests.dashboard_test_support import _snapshot
from tests.test_dashboard_mc_accounts import PACK as ACCOUNTS_PACK
from tests.test_dashboard_report import _distinct, _shipping
from tests.test_dashboard_static import _load_server
from tests.test_dashboard_story import (
    QUEUED,
    RUNNING,
    _fixture,
    _query,
    _stop_fixture,
    _with_ci,
)
from tests.test_feeder_ownership import Board
from tests.test_qa_dashboard_lane import _load_lane, boot, ready_url
from tests.dashboard_test_support import CHROME, FLOOR_PAGE, QuietHandler, _Chrome, publish_assets

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

PAGES = [page.name for page in mc_shell.MC_PAGES]
LINE = {f"line-{stage}" for stage in ("backlog", "queue", "plan", "build", "ci", "review", "ship", "shipped")}
STRIPS = {
    FLOOR_PAGE: {"caret", "band"} | LINE,
    "inbox.html": {"caret", "band"},
    "machine.html": {"caret", "band"},
    "report.html": {"caret", "band"},
    "accounts.html": {"caret", "band"} | {
        f"head-{a['harness']}-{a['id']}"
        for a in json.loads(ACCOUNTS_PACK.read_text(encoding="utf-8"))["accounts"]
    },
}

CLOCK = r"""
window.__clock = 5000;
const realNow = performance.now.bind(performance);
performance.now = () => window.__clock === null ? realNow() : window.__clock;
const realRaf = window.requestAnimationFrame.bind(window);
window.requestAnimationFrame = fn => realRaf(t => fn(window.__clock === null ? t : window.__clock));
"""

FRAMES = r"""
Object.fromEntries([...document.querySelectorAll('canvas.px')].map(c => {
  const lit = c.width > 0 && c.height > 0 && c.getContext('2d').getImageData(0, 0, c.width, c.height).data
    .some((v, i) => i % 4 === 3 && v > 0);
  return [c.getAttribute('data-px-key'), {frame: c.toDataURL(), lit}];
}))
"""
SHOWN_FRAMES = FRAMES.replace("('canvas.px')]", "('canvas.px')].filter(c => c.checkVisibility())")


INBOX_ROWS = (("101", "waiting-max", "question", 600), ("102", "stuck", "stuck", 9000),
              ("103", "awaiting-ok", "awaiting-ok", 120))


def _with_inbox(snapshot: dict) -> dict:
    template = snapshot["tickets"][0]
    snapshot["tickets"] = snapshot["tickets"] + [
        dict(template, repo="acme/app", ticket_id=ticket_id, state=state, title=f"ticket {ticket_id}",
             state_age_seconds=age, wait={"why": why, "comment_id": None, "detail": None})
        for ticket_id, state, why, age in INBOX_ROWS
    ]
    return snapshot


class _Site:
    def __init__(self, root: Path, snapshot: dict, handler: type = QuietHandler) -> None:
        self.root = root
        self.snapshot = snapshot
        root.mkdir()
        for name, html in render_pages(snapshot).items():
            (root / name).write_text(html, encoding="utf-8")
        publish_assets(root, snapshot)
        self.publish()
        handler = functools.partial(handler, directory=str(root))
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def publish(self) -> None:
        (self.root / "status.tmp").write_text(json.dumps(self.snapshot), encoding="utf-8")
        os.replace(self.root / "status.tmp", self.root / "status.json")

    def next_snapshot(self) -> None:
        self.snapshot["generated_at_epoch"] += 1
        self.publish()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/{name}"


@contextlib.contextmanager
def _chrome(tmp_path: Path, *, width: int = 1440, height: int = 900, reduced: bool = False, clock: bool = False,
            pack: bool = False, snapshot: dict | None = None, overlay: dict | None = None,
            handler: type = QuietHandler):
    snapshot = snapshot or _snapshot(tmp_path)
    if pack:
        snapshot |= json.loads(PACK.read_text())
    if overlay:
        snapshot |= overlay
    site = _Site(tmp_path / "site", _with_inbox(snapshot), handler)
    chrome = _Chrome(tmp_path / "profile")
    try:
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=width, height=height,
                    deviceScaleFactor=1, mobile=width < 600)
        if reduced:
            chrome.send("Emulation.setEmulatedMedia", chrome.session,
                        features=[{"name": "prefers-reduced-motion", "value": "reduce"}])
        if clock:
            chrome.send("Page.enable", chrome.session)
            chrome.send("Page.addScriptToEvaluateOnNewDocument", chrome.session, source=CLOCK)
        yield chrome, site
    finally:
        chrome.close()
        site.server.shutdown()
        site.server.server_close()


def _open(chrome: _Chrome, site: _Site, name: str) -> None:
    chrome.send("Page.navigate", chrome.session, url=site.url(name))
    chrome.wait_for(f"location.pathname === '/{name}' && document.readyState === 'complete' && "
                    "document.getElementById('link-text').textContent === 'LIVE'", f"{name} live")
    chrome.run("document.fonts.ready.then(() => true)")


PANELS = {"backlog.html": ["#bl-gates-body canvas"], "tickets.html": [".mc-tk-board canvas"],
          "machine.html": ["#mc-plumb .mc-m-kv"],
          "accounts.html": ["#mc-accounts h2", "#routing .mc-a-rt-wrap", "#rules .mc-a-rules"],
          "report.html": ["#mc-rp-usage .mc-rp-shipped"],
          FLOOR_PAGE: ["#fl-line canvas", "#fl-work canvas", "#fl-headroom canvas"]}


def _rerendered(chrome: _Chrome, site: _Site, name: str = "") -> None:
    panels = ["#band canvas", *PANELS.get(name, [])]
    if name == "accounts.html" and site.snapshot.get("accounts"):
        panels.append("#mc-accounts canvas")
    chrome.run(f"window.__panels = {json.dumps(panels)}.map(s => document.querySelector(s)); true")
    site.next_snapshot()
    for i, panel in enumerate(panels):
        chrome.wait_for(f"!!window.__panels[{i}] && document.querySelector('{panel}') !== window.__panels[{i}]",
                        f"{panel} re-rendered by a poll")


def _press(chrome: _Chrome, kind: str, at: list[float]) -> None:
    chrome.send("Input.dispatchMouseEvent", chrome.session, type=kind, x=at[0], y=at[1], button="left", clickCount=1)


REDRAW = "window.dispatchEvent(new Event('hashchange')); window.__tile.isConnected"


def _pressed_tile(chrome: _Chrome, site: _Site) -> list[float]:
    _open(chrome, site, FLOOR_PAGE)
    at = chrome.run("""(() => {
      window.__tile = document.querySelector('#fl-work a.tile');
      window.__tile.scrollIntoView({block: 'center'});
      const r = window.__tile.getBoundingClientRect();
      const now = Date.now();
      window.__realNow = Date.now;
      Date.now = () => now;
      return [r.x + r.width / 2, r.y + r.height / 2];
    })()""")
    _press(chrome, "mousePressed", at)
    return at


def test_a_redraw_between_press_and_release_does_not_lose_the_click(tmp_path: Path) -> None:
    with _chrome(tmp_path) as (chrome, site):
        at = _pressed_tile(chrome, site)
        assert chrome.run(REDRAW) is True
        _press(chrome, "mouseReleased", at)
        chrome.wait_for("location.pathname === '/ticket.html'", "the ticket of the pressed tile")


def test_a_redraw_waits_for_the_release_and_then_happens(tmp_path: Path) -> None:
    with _chrome(tmp_path) as (chrome, site):
        _pressed_tile(chrome, site)
        assert chrome.run(REDRAW) is True
        _press(chrome, "mouseMoved", [1, 1])
        _press(chrome, "mouseReleased", [1, 1])
        chrome.wait_for("!window.__tile.isConnected", "the held redraw")
        assert chrome.run("location.pathname") == f"/{FLOOR_PAGE}"


def test_a_redraw_held_by_a_press_with_no_release_is_drawn_after_two_seconds(tmp_path: Path) -> None:
    with _chrome(tmp_path) as (chrome, site):
        _pressed_tile(chrome, site)
        assert chrome.run(REDRAW) is True
        chrome.run("Date.now = window.__realNow; true")
        chrome.wait_for("!window.__tile.isConnected", "the held redraw")


MOTION = [FLOOR_PAGE, "inbox.html", "backlog.html", "tickets.html", "machine.html", "accounts.html", "report.html"]


BOT_GATE = "gate-maxharris1/cleffy#52"
LIVE_CARD = "job-h-review"
MOVING = {"backlog.html": BOT_GATE, "tickets.html": LIVE_CARD}


def _moving(name: str) -> list[str]:
    return ["band", MOVING[name]] if name in MOVING else ["band"]


LONG_MODEL = "claude_sonnet_4_6_" * 8


def _rich_report(tmp_path: Path) -> dict:
    snapshot = _distinct(_snapshot(tmp_path))
    readiness = {
        "version": 1, "repo": "demo/alpha", "items": [{"check": "browser", "status": "inapplicable"}],
        "knowledge_gaps": ["proof-journey-" * 8],
    }
    snapshot["projects"] = [
        {"repo": "demo/alpha", "tracker": "github", "readiness": readiness},
        {"repo": "demo/beta", "tracker": "github"},
    ]
    snapshot["harness_report"]["since_mix"]["rows"][0]["model"] = LONG_MODEL
    now = snapshot["generated_at_epoch"]
    return _shipping(snapshot, [now - 60, now - 86400 - 60, now - 5 * 86400])


def _full_floor(tmp_path: Path) -> dict:
    snapshot, device, rooms = _crowded(tmp_path / "crowded"), _held(tmp_path / "held", 3), _rooms(tmp_path / "rooms")
    return snapshot | {"running": snapshot["running"] + device["running"], "slots": device["slots"],
                       "usage": rooms["usage"], "handoff_savings": rooms["handoff_savings"]}


def _motion(tmp_path: Path, name: str, **opts):
    if name == FLOOR_PAGE:
        return _chrome(tmp_path, height=3000, snapshot=_full_floor(tmp_path), **opts)
    if name == "accounts.html":
        return _chrome(tmp_path, overlay=json.loads(ACCOUNTS_PACK.read_text(encoding="utf-8")), **opts)
    if name == "report.html":
        return _chrome(tmp_path, height=2400, snapshot=_rich_report(tmp_path), **opts)
    if name != "backlog.html":
        return _chrome(tmp_path, **opts)
    return _chrome(tmp_path, height=2400, pack=True, **opts)


FLOOR_GROUPS = (("meter-", lambda key: key != "meter-ci"), ("meter-ci", bool), ("job-", bool), ("slot-", bool),
                ("ci-", lambda key: "#" in key), ("ci-", lambda key: "#" not in key), ("head-", bool))


def _strip_keys(site: _Site, name: str) -> set[str]:
    return set(map(html.unescape, re.findall(r'data-px-key="([^"]*)"', render_pages(site.snapshot)[name])))


def _strips(site: _Site, name: str) -> set[str]:
    keys = _strip_keys(site, name)
    if name == FLOOR_PAGE:
        groups = [{key for key in keys if key.startswith(prefix) and test(key)} for prefix, test in FLOOR_GROUPS]
        assert STRIPS[name] <= keys and all(groups), groups
        assert keys == STRIPS[name].union(*groups), keys
        return keys
    if name == "tickets.html":
        cards = keys - {"caret", "band"}
        assert LIVE_CARD in cards and all(key.startswith(("mc-tk-", "job-")) for key in cards), keys
        assert len(cards) == render_pages(site.snapshot)[name].count('class="mc-tk-item"'), keys
        return keys
    assert keys == STRIPS[name] if name in STRIPS else len(keys) == 2 + 3 + backlog.GATE_LIMIT, keys
    return keys


MACHINE = r"""
(() => {
  const box = n => {
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
  };
  const one = s => box(document.querySelector(s));
  return {
    head: [...document.querySelector('.mc-m-head').children].map(box),
    rows: ['.mc-m-head', '#mc-fix', '#mc-devices', '.mc-m-diag'].map(one),
    cards: [...document.querySelectorAll('.mc-m-card')].map(box),
    plumb: one('#mc-plumb'), log: one('#mc-log'),
  };
})()
"""


def test_machine_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    with _chrome(tmp_path, snapshot=machine_test._faulty_machine(_snapshot(tmp_path))) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "machine.html")
        chrome.run("const d = document.querySelector('.mc-m-diag'); if (d) d.open = true; true")
        page = chrome.run(MACHINE)
        scroll = chrome.run(SCROLL)
    head, rows, cards, plumb, log = page["head"], page["rows"], page["cards"], page["plumb"], page["log"]
    assert scroll == {"page": 0, "wider": []}
    assert max(b[1] for b in head) < min(b[3] for b in head), head
    assert all(left[2] < right[0] for left, right in zip(head, head[1:])), head
    assert all(row[0] == 24 and row[2] == 1440 - 24 for row in rows), rows
    assert all(above[3] < below[1] for above, below in zip(rows, rows[1:])), rows
    assert len(cards) == 3 and len({card[1] for card in cards}) == 1, cards
    assert plumb[1] == log[1] and plumb[2] + 16 == log[0], (plumb, log)
    free = (1440 - 48 - 16) - (480 + 560)
    assert abs((plumb[2] - plumb[0]) - (480 + free * 2 / 5)) <= 1, plumb
    assert abs((log[2] - log[0]) - (560 + free * 3 / 5)) <= 1, log


def test_machine_stacks_in_reading_order_at_390_without_horizontal_scroll(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390, snapshot=machine_test._faulty_machine(_snapshot(tmp_path))) as (chrome, site):
        _open(chrome, site, "machine.html")
        chrome.run("const d = document.querySelector('.mc-m-diag'); if (d) d.open = true; true")
        page = chrome.run(MACHINE)
        scroll = chrome.run(SCROLL)
    rows, cards, plumb, log = page["rows"], page["cards"], page["plumb"], page["log"]
    assert scroll == {"page": 0, "wider": []}
    assert all(above[3] < below[1] for above, below in zip(rows, rows[1:])), rows
    assert all(above[3] <= below[1] and above[0] == below[0] for above, below in zip(cards, cards[1:])), cards
    assert plumb[0] == log[0] and plumb[3] <= log[1], (plumb, log)


TITLES = r"""
(() => Object.fromEntries(['mc-fix', 'mc-devices', 'mc-plumb', 'mc-log'].map(id => {
  const span = document.querySelector('#' + id + ' h2 > span:first-child');
  const range = document.createRange();
  range.selectNodeContents(span.firstChild);
  const box = span.getBoundingClientRect();
  const text = range.getBoundingClientRect();
  return [id, Math.abs(box.top - text.top) <= 1 && Math.abs(box.bottom - text.bottom) <= 1];
})))()
"""


def test_machine_panel_titles_sit_on_one_line_with_their_square_at_390(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390, snapshot=machine_test._faulty_machine(_snapshot(tmp_path))) as (chrome, site):
        _open(chrome, site, "machine.html")
        titles = chrome.run(TITLES)
    assert titles == {"mc-fix": True, "mc-devices": True, "mc-plumb": True, "mc-log": True}


def test_machine_unbroken_snapshot_text_does_not_scroll_at_390(tmp_path: Path) -> None:
    snapshot = machine_test._unbroken_machine(_snapshot(tmp_path))
    with _chrome(tmp_path, width=390, snapshot=snapshot) as (chrome, site):
        _open(chrome, site, "machine.html")
        chrome.run("document.querySelector('#mc-log summary').click(); true")
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}


LOG = r"""
(() => {
  const all = document.querySelector('#mc-log details.mc-m-all');
  return {open: all.open, flagged: document.querySelector('#mc-log > .mc-m-log').checkVisibility(),
          lines: all.open ? all.querySelectorAll('.mc-m-log > div').length : 0};
})()
"""


def test_show_all_opens_the_whole_log_and_stays_open_across_a_poll(tmp_path: Path) -> None:
    with _chrome(tmp_path, snapshot=machine_test._faulty_machine(_snapshot(tmp_path))) as (chrome, site):
        _open(chrome, site, "machine.html")
        closed = chrome.run(LOG)
        chrome.run("document.querySelector('#mc-log summary').click(); true")
        opened = chrome.run(LOG)
        chrome.run("window.__summary = document.querySelector('#mc-log summary'); true")
        site.next_snapshot()
        chrome.wait_for("document.querySelector('#mc-log summary') !== window.__summary", "the log re-rendered")
        polled = chrome.run(LOG)
    assert closed == {"open": False, "flagged": True, "lines": 0}
    assert opened == polled == {"open": True, "flagged": False, "lines": 52}


def _press_slash(chrome: _Chrome) -> None:
    chrome.send("Input.dispatchKeyEvent", chrome.session, type="keyDown", key="/", code="Slash", text="/")
    chrome.send("Input.dispatchKeyEvent", chrome.session, type="keyUp", key="/", code="Slash")


@pytest.mark.parametrize("origin", [FLOOR_PAGE, "inbox.html"])
@pytest.mark.parametrize("trigger", ["slash", "click"])
@pytest.mark.parametrize("view", ["board", "table"])
def test_find_ticket_focus(tmp_path: Path, origin: str, trigger: str, view: str) -> None:
    with _chrome(tmp_path, height=300) as (chrome, site):
        def find() -> None:
            if trigger == "slash":
                _press_slash(chrome)
            else:
                chrome.run("document.getElementById('mc-find').click()")

        _open(chrome, site, "tickets.html")
        assert chrome.run("document.activeElement.id") != "mc-tk-search"
        _pick_view(chrome, view)
        _open(chrome, site, origin)
        find()
        chrome.wait_for("location.pathname === '/tickets.html' && document.readyState === 'complete' && "
                        "document.getElementById('link-text').textContent === 'LIVE'", "Tickets live")
        assert chrome.run(TICKET_VIEWS)[view]
        assert chrome.run("document.documentElement.scrollHeight > innerHeight")
        assert chrome.run("[document.activeElement.id, scrollY]") == ["mc-tk-search", 0]
        assert chrome.run("document.getElementById('topbar').getBoundingClientRect().bottom <= "
                          "document.activeElement.getBoundingClientRect().top")
        assert chrome.run("document.activeElement.getBoundingClientRect().bottom <= innerHeight")

        chrome.run("window.__sameTicketPage = true; document.querySelector('#mc-nav [aria-current=page]').focus();"
                   "scrollTo(0, document.documentElement.scrollHeight)")
        assert chrome.run("document.getElementById('mc-tk-search').getBoundingClientRect().bottom <= 0")
        find()
        assert chrome.run("document.activeElement.id") == "mc-tk-search"
        assert chrome.run("document.activeElement.getBoundingClientRect().top >= 0")
        assert chrome.run("document.activeElement.getBoundingClientRect().bottom <= innerHeight")
        assert chrome.run("window.__sameTicketPage") is True
        _press_slash(chrome)
        assert chrome.run("document.getElementById('mc-tk-search').value") == "/"
        assert chrome.run("window.__sameTicketPage") is True


TABS = r"""
(() => {
  const shown = node => !!node && node.checkVisibility();
  const tabs = document.querySelector('nav.mc-tabs');
  const box = tabs && tabs.getBoundingClientRect();
  return {
    tabs: shown(tabs) ? [...tabs.querySelectorAll('a')].filter(shown).map(a => a.firstChild.textContent.trim()) : null,
    current: shown(tabs) ? [...tabs.querySelectorAll('a[aria-current=page]')].map(a => a.firstChild.textContent.trim()) : null,
    atBottom: shown(tabs) ? Math.round(box.bottom) === innerHeight : null,
    nav: shown(document.querySelector('nav.mc-nav')),
  };
})()
"""


@pytest.mark.parametrize("width", [390, 1440])
def test_the_tab_bar_shows_four_tabs_at_390_and_none_at_1440(tmp_path: Path, width: int) -> None:
    with _chrome(tmp_path, width=width) as (chrome, site):
        _open(chrome, site, "inbox.html")
        layout = chrome.run(TABS)
    if width == 390:
        assert layout == {"tabs": ["Floor", "Inbox", "Tickets", "Machine"], "current": ["Inbox"],
                          "atBottom": True, "nav": False}
    else:
        assert layout == {"tabs": None, "current": None, "atBottom": None, "nav": True}


# A node that runs past the viewport inside a sideways scroller that fits it is reached by scrolling that scroller.
SCROLL = r"""
(() => ({
  page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  wider: [...document.querySelectorAll('header *, main *, nav.mc-tabs *')]
    .filter(n => n.checkVisibility() && n.getBoundingClientRect().right > innerWidth + 0.5)
    .filter(n => {
      for (let p = n.parentElement; p; p = p.parentElement)
        if (/auto|scroll/.test(getComputedStyle(p).overflowX)) return p.getBoundingClientRect().right > innerWidth + 0.5;
      return true;
    })
    .map(n => n.tagName + '.' + n.className),
}))()
"""


@pytest.mark.parametrize("width", [390, 1440])
def test_no_horizontal_scroll_on_any_new_page(tmp_path: Path, width: int) -> None:
    with _chrome(tmp_path, width=width, pack=True) as (chrome, site):
        seen = {}
        for name in PAGES:
            _open(chrome, site, name)
            seen[name] = chrome.run(SCROLL)
    assert seen == {name: {"page": 0, "wider": []} for name in PAGES}


GATES = r"""
(() => {
  const rect = n => {
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
  };
  const left = n => Math.round(n.getBoundingClientRect().left);
  const panel = document.getElementById('bl-gates').getBoundingClientRect();
  const head = document.querySelector('#backlog .gate-head');
  return {
    counters: [...document.querySelectorAll('#bl-counters .bl-cell')].map(rect),
    head: head.checkVisibility() ? [...head.children].map(left) : null,
    rows: [...document.querySelectorAll('#backlog li.gate')].map(row => [...row.children].map(cell => {
      const r = cell.getBoundingClientRect();
      return [Math.round(r.left), Math.round(r.top), Math.round(r.bottom)];
    })),
    content: [Math.round(panel.left) + 16, Math.round(panel.right) - 16],
    bottom: [rect(document.getElementById('bl-start')), rect(document.getElementById('bl-fed'))],
  };
})()
"""


def _near(seen: list[int], want: tuple[int, ...]) -> bool:
    return len(seen) == len(want) and all(abs(a - b) <= 1 for a, b in zip(seen, want))


def test_the_backlog_gates_lay_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    with _chrome(tmp_path, pack=True) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "backlog.html")
        gates = chrome.run(GATES)
    columns = (40, 399, 702, 1174)
    assert len(gates["counters"]) == 6
    assert len({cell[1] for cell in gates["counters"]}) == 1, gates["counters"]
    assert gates["content"] == [40, 1400], gates
    assert _near(gates["head"], columns), gates
    assert len(gates["rows"]) == backlog.GATE_LIMIT == 10
    assert all(_near([cell[0] for cell in row], columns) for row in gates["rows"]), gates
    start_box, fed_box = gates["bottom"]
    assert start_box[1] == fed_box[1] and start_box[2] < fed_box[0], gates["bottom"]


def test_backlog_gates_stack_in_reading_order_at_390(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390, pack=True) as (chrome, site):
        _open(chrome, site, "backlog.html")
        gates = chrome.run(GATES)
    assert gates["head"] is None
    assert len(gates["rows"]) == backlog.GATE_LIMIT == 10
    for row in gates["rows"]:
        assert len({cell[0] for cell in row}) == 1, row
        assert all(above[2] <= below[1] for above, below in zip(row, row[1:])), row
    start_box, fed_box = gates["bottom"]
    assert start_box[0] == fed_box[0] and start_box[3] <= fed_box[1], gates["bottom"]


@pytest.mark.parametrize("width", [1440, 390])
def test_backlog_filter_and_show_all_work_in_chrome(tmp_path: Path, width: int) -> None:
    state_js = r"""
    (() => ({
      ready: document.querySelector('#bl-counters [data-counter="ready"] .bl-n').textContent,
      gated: document.querySelector('#bl-counters [data-counter="gated"] .bl-n').textContent,
      idle: document.querySelector('#bl-counters [data-counter="idle"] .bl-n').textContent,
      gates: document.querySelectorAll('#backlog li.gate').length,
      showAll: !!document.querySelector('#bl-gates-body [data-action="show-all"]'),
      active: document.querySelector('#bl-filters .bl-btn[aria-pressed="true"]').getAttribute('data-project'),
    }))()
    """
    with _chrome(tmp_path, width=width, pack=True) as (chrome, site):
        _open(chrome, site, "backlog.html")
        initial = chrome.run(state_js)
        assert initial["ready"] == "18" and initial["gated"] == "14" and initial["gates"] == 10
        assert initial["showAll"] is True and initial["active"] == ""

        chrome.run("document.querySelector('#bl-filters [data-project=\"aut0-code/aut0\"]').click(); true")
        filtered = chrome.run(state_js)
        assert filtered == {
            "ready": "4", "gated": "3", "idle": initial["idle"], "gates": 3, "showAll": False,
            "active": "aut0-code/aut0",
        }
        assert chrome.run(SCROLL) == {"page": 0, "wider": []}

        chrome.run("document.querySelector('#bl-filters [data-project=\"\"]').click(); true")
        restored = chrome.run(state_js)
        assert restored == initial

        chrome.run("document.querySelector('#bl-gates-body [data-action=\"show-all\"]').click(); true")
        expanded = chrome.run(state_js)
        assert expanded["gates"] == 14 and expanded["showAll"] is False
        assert chrome.run(SCROLL) == {"page": 0, "wider": []}


def test_backlog_wraps_long_unbroken_repo_names_at_390(tmp_path: Path) -> None:
    repo = "north/interdepartmentalnotificationdeliveryconfiguration"
    file_reason = "waiting on file lib/interdepartmentalnotificationdeliveryconfiguration/handler.py held by #840"
    overlay = {
        "feeder": {
            "eligible": 3,
            "fed": 1,
            "waiting_capacity": 1,
            "waiting_blocked": 1,
            "items": [
                {
                    "repo": repo, "issue": "841", "title": "Start now item", "state": "waiting-capacity",
                    "pr": None, "reason": "waiting on a free lane", "fed_age_seconds": None,
                    "tier": 1, "own_tier": 1,
                },
                {
                    "repo": repo, "issue": "842", "title": "Blocked on file", "state": "waiting-blocked",
                    "pr": None, "reason": file_reason, "blocked_by": _blocked_by(file_reason, repo),
                    "fed_age_seconds": None, "tier": None, "own_tier": None,
                },
                {
                    "repo": repo, "issue": "843", "title": "Fed today item", "state": "fed",
                    "pr": "943", "reason": None, "fed_age_seconds": 300,
                    "tier": None, "own_tier": None,
                },
            ],
        },
    }
    with _chrome(tmp_path, width=390, overlay=overlay) as (chrome, site):
        _open(chrome, site, "backlog.html")
        assert chrome.run(SCROLL) == {"page": 0, "wider": []}
        chrome.run(f"document.querySelector('#bl-filters [data-project=\"{repo}\"]').click(); true")
        lbl = chrome.run("document.querySelector('#bl-counters [data-counter=\"ready\"] .bl-lbl').textContent")
        assert lbl == "labelled ready in interdepartmentalnotificationdeliveryconfiguration"
        assert chrome.run(SCROLL) == {"page": 0, "wider": []}


@pytest.mark.parametrize("name", ["backlog.html", FLOOR_PAGE, "accounts.html"])
def test_backlog_loads_only_same_origin_resources(tmp_path: Path, name: str) -> None:
    with _chrome(tmp_path, pack=True) as (chrome, site):
        _open(chrome, site, name)
        seen = chrome.run(
            "({origin: location.origin, urls: [...performance.getEntriesByType('resource').map(e => e.name),"
            " ...[...document.querySelectorAll('link[href], script[src], img[src]')].map(n => n.href || n.src)]})"
        )
    assert seen["urls"], seen
    assert all(url.startswith(seen["origin"] + "/") for url in seen["urls"]), seen


SLOTS = r"""
(() => {
  const shown = n => n.checkVisibility() && n.getBoundingClientRect().right <= innerWidth;
  const row = document.querySelector('#fl-work .fl-dev[data-device="pc"]');
  const rail = row.querySelector('.fl-rail-sqs');
  return {
    tiles: [...row.querySelectorAll('.fl-tgrid > .tile')].filter(shown).length,
    idle: [...row.querySelectorAll('.fl-tgrid > .tile.empty.free')].filter(shown).length,
    head: row.querySelector('.fl-dhead').innerText.replace(/\s+/g, ' '),
    columns: new Set([...row.querySelectorAll('.fl-tgrid > .tile')].map(n => n.getBoundingClientRect().left)).size,
    squares: [...row.querySelectorAll('.fl-rail-sqs i')].filter(shown)
      .map(n => [n.getBoundingClientRect().width, n.getBoundingClientRect().height]),
    look: [...new Set([...row.querySelectorAll('.fl-rail-sqs i')]
      .map(n => getComputedStyle(n).borderStyle + ' ' + getComputedStyle(n).backgroundColor))],
    railInside: rail.checkVisibility() &&
      rail.getBoundingClientRect().right <= document.getElementById('fl-work').getBoundingClientRect().right,
  };
})()
"""


verify_lane = verifier.lane


def test_signed_in_journey_observes_ticket_7_failed_qa_proof(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    code, report = verifier.verify(
        "--out-dir", evidence, "--timeout", "120", timeout=480, TMPDIR=str(tmp_path), QA_LANE_PACK="missing.json"
    )
    print(json.dumps(report))
    assert code == 0 and report["ok"] is True and report["stage"] == "journey"
    assert report["qa_run"] == "7" * 32
    assert (report["selected_scenario_id"], report["proof_scenario_id"], report["proof_criterion_id"]) == (
        "qa-2", "qa-2", "ac-2")
    assert report["viewport"] == "1440x900" and report["tested_revision"] and report["revision"]
    assert 0 < report["time_to_first_proof_seconds"] < 120
    shot = Path(report["screenshot"])
    assert shot == evidence.resolve() / "after-screenshot.png"
    assert shot.read_bytes()[16:24] == (1440).to_bytes(4, "big") + (900).to_bytes(4, "big")
    assert json.loads(Path(report["browser_events"]).read_text()) == []
    assert not list(tmp_path.glob("verify-dashboard-*"))
    url = urllib.parse.urlsplit(report["url"])
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection((url.hostname, url.port), timeout=1)


def _refused(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    try:
        socket.create_connection((parts.hostname, parts.port), timeout=1).close()
    except ConnectionRefusedError:
        return True
    return False


def _healthy(url: str) -> bool:
    with urllib.request.urlopen(url.rstrip("/") + "/status.json", timeout=5) as response:
        return response.status == 200 and "generated_at" in json.load(response)


@pytest.fixture
def prebooted_lane(tmp_path: Path):
    process = boot(tmp_path)
    try:
        yield process, ready_url(process, timeout=60).rstrip("/"), tmp_path / "lane"
    finally:
        process.kill()
        process.wait()


def _journey(tmp_path: Path, *args) -> dict:
    code, report = verifier.verify(*args, "--timeout", "120", timeout=480, TMPDIR=str(tmp_path))
    print(json.dumps(report))
    assert code == 0 and report["ok"] is True and report["stage"] == "journey"
    assert (report["selected_scenario_id"], report["proof_scenario_id"]) == ("qa-2", "qa-2")
    return report


def test_fresh_roots_repeat_and_run_concurrently_cleaning_up_only_owned_processes(
    tmp_path: Path, prebooted_lane
) -> None:
    foreign, foreign_url, _ = prebooted_lane
    roots = [tmp_path / f"root-{n}" for n in range(3)]
    started = time.monotonic()
    first = _journey(tmp_path, "--scratch-dir", roots[0], "--out-dir", tmp_path / "out-0")
    assert 0.5 * (time.monotonic() - started) < first["time_to_first_proof_seconds"] < time.monotonic() - started
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        reports = [first, *pool.map(
            lambda n: _journey(tmp_path, "--scratch-dir", roots[n], "--out-dir", tmp_path / f"out-{n}"), (1, 2))]
    assert len({r["url"] for r in reports} | {foreign_url}) == 4
    assert len({r["live_job"] for r in reports}) == 3
    assert len({Path(r["screenshot"]).parent for r in reports}) == 3
    for root in roots:
        assert (root / "run/orch.db").is_file()
    assert all(_refused(r["url"]) for r in reports)
    assert not list(tmp_path.glob("verify-dashboard-chrome-*"))
    ps = subprocess.run(["ps", "-Ao", "command"], capture_output=True, text=True, check=True).stdout
    assert str(tmp_path) not in ps
    assert foreign.poll() is None and _healthy(foreign_url)


def test_adopted_prebooted_lane_outlives_the_journey(tmp_path: Path, prebooted_lane) -> None:
    lane, url, lane_dir = prebooted_lane
    before = {p.relative_to(lane_dir) for p in lane_dir.rglob("*")}
    report = _journey(tmp_path, "--adopt-url", url, "--lane-dir", lane_dir, "--out-dir", tmp_path / "out")
    assert report["url"] == url and report["time_to_first_proof_seconds"] > 0
    assert lane.poll() is None and _healthy(url)
    assert before <= {p.relative_to(lane_dir) for p in lane_dir.rglob("*")}


def test_browser_answers_favicon_and_blocks_non_loopback_requests(verify_lane) -> None:
    args, pages, requests = verify_lane
    origin = args[1]
    pages["/page"] = (200, "<script>fetch('http://192.0.2.1/x').catch(() => {})</script>")
    with verify_dashboard.chrome(CHROME, (800, 600), 30) as browser:
        browser.send("Page.navigate", url=f"{origin}/page")
        browser.wait("document.readyState === 'complete'", "page")
        assert browser.evaluate("fetch('/favicon.ico').then(r => r.status)") == 204
        browser.wait("new Promise(done => setTimeout(() => done(true), 200))", "settle")
    assert ("GET", "/page") in requests and ("GET", "/favicon.ico") not in requests
    assert {"kind": "blocked", "url": "http://192.0.2.1/x"} in browser.events
    assert browser.process.poll() is not None


def test_the_driver_clicks_an_element_that_moves_while_the_pointer_arrives(verify_lane) -> None:
    args, pages, _ = verify_lane
    pages["/page"] = (200, """<div id=gap></div><button>first</button><br><button>second</button><script>
      addEventListener('mousemove', () => { document.getElementById('gap').style.height = '21px'; }, {once: true});
      addEventListener('click', e => { window.clicked = e.target.textContent; });</script>""")
    with verify_dashboard.chrome(CHROME, (800, 600), 30) as browser:
        browser.send("Page.navigate", url=f"{args[1]}/page")
        browser.wait("document.readyState === 'complete'", "page")
        browser.click(verify_dashboard.by_text("button", "second"), "second")
        assert browser.evaluate("window.clicked") == "second"


@pytest.fixture
def floor_lane(tmp_path: Path):
    chrome = _Chrome(tmp_path / "profile")
    process = boot(tmp_path, 0)
    try:
        yield chrome, ready_url(process)
    finally:
        chrome.close()
        process.kill()
        process.wait(timeout=10)


def test_floor_tile_opens_the_running_job_on_the_ticket_page(floor_lane) -> None:
    chrome, url = floor_lane
    chrome.send("Page.navigate", chrome.session, url=url)
    chrome.wait_for("document.querySelector('#link-text')?.textContent === 'LIVE'", "Floor live")
    job = chrome.run("fetch('/status.json').then(r => r.json()).then(d => d.running[0].job_parts.join(''))")
    assert not chrome.run("[...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Live')")
    chrome.run("document.querySelector('.fl-dev[data-device=pc] a.tile').click()")
    chrome.wait_for("document.querySelector('#tk-view .rv')?.checkVisibility()", "visible run view")
    assert chrome.run("location.pathname + location.hash") == f"/ticket.html#t=maxharris1%2Ffactory%234&job={job}"
    assert chrome.run("document.querySelector('.tb-cell[aria-current=true] a').hash === location.hash")


def test_floor_qa_link_opens_the_lane_on_the_ticket_page(floor_lane) -> None:
    chrome, url = floor_lane
    chrome.send("Page.navigate", chrome.session, url=url + "session-drawer/")
    chrome.wait_for("!!document.querySelector('#drawer-jobs')", "sign-in lane")
    chrome.send("Page.navigate", chrome.session, url=url)
    chrome.wait_for("document.querySelector('#link-text')?.textContent === 'LIVE'", "Floor live")
    lane = _load_lane().HELD_QA_RUN
    link = f"""document.querySelector('#fl-qa a[href$="&qa={lane}&lane=1"]')"""
    assert "reported" in chrome.run(f"{link}.textContent")
    assert not chrome.run("!!document.querySelector('#fl-qa button')")
    chrome.run(f"{link}.click()")
    chrome.wait_for("document.querySelector('#tk-view .rv-auth button')?.checkVisibility()", "lane sign-in")
    assert chrome.run("location.pathname + location.hash") == f"/ticket.html#t=maxharris1%2Ffactory%237&qa={lane}&lane=1"


def test_ticket_page_drops_drawer_buttons_and_tickets_board_links_qa_lanes(floor_lane) -> None:
    chrome, url = floor_lane
    chrome.send("Page.navigate", chrome.session, url=url + "ticket.html#t=maxharris1%2Ffactory%234")
    chrome.wait_for("document.querySelector('#tk-view .rv')?.checkVisibility()", "visible run view")
    buttons = chrome.run("[...document.querySelectorAll('button')].map(b => b.textContent.trim())")
    assert "Open live transcript" not in buttons and "Replay" not in buttons, buttons
    assert not chrome.run("!!document.querySelector('[data-sec=\"liverun\"], .rv-bar, .st-replay')")
    assert "Live run" not in chrome.run("document.body.innerText")

    chrome.send("Page.navigate", chrome.session, url=url + "session-drawer/")
    chrome.wait_for("!!document.querySelector('#drawer-jobs')", "sign-in lane")
    chrome.send("Page.navigate", chrome.session, url=url + "ticket.html#t=maxharris1%2Ffactory%234")
    chrome.wait_for("document.querySelector('#tk-view .rv')?.checkVisibility()", "sign-in ticket run view")
    sign_in_buttons = chrome.run("[...document.querySelectorAll('button')].map(b => b.textContent.trim())")
    assert "Open live transcript" not in sign_in_buttons and "Replay" not in sign_in_buttons, sign_in_buttons

    chrome.send("Page.navigate", chrome.session, url=url + "tickets.html")
    chrome.wait_for("document.querySelector('#link-text')?.textContent === 'LIVE'", "Tickets live")
    lane = _load_lane().HELD_QA_RUN
    link = f"""document.querySelector('.mc-tk-qa a.qa-lane-link[href$="&qa={lane}&lane=1"]')"""
    assert chrome.run(f"!!{link}")
    assert not chrome.run("!!document.querySelector('.mc-tk-qa button')")
    chrome.run(f"{link}.click()")
    chrome.wait_for("document.querySelector('#tk-view .rv-auth button')?.checkVisibility()", "lane sign-in")
    assert chrome.run("location.pathname + location.hash") == f"/ticket.html#t=maxharris1%2Ffactory%237&qa={lane}&lane=1"


def test_inbox_open_the_run_opens_the_ticket_page_with_that_job_selected(floor_lane) -> None:
    chrome, url = floor_lane
    chrome.send("Page.navigate", chrome.session, url=url + "session-drawer/")
    chrome.wait_for("!!document.querySelector('#drawer-jobs')", "sign-in lane")
    live = chrome.run(r"document.querySelector('#drawer-jobs').textContent.match(/live: (\w+)/)[1]")
    chrome.run("[...document.querySelectorAll('a')].find(a => a.textContent.trim() === 'Open the Floor').click()")
    tile = f"""document.querySelector('a.tile[href$="&job={live}"]')"""
    chrome.wait_for(f"document.querySelector('#link-text')?.textContent === 'LIVE' && !!{tile}", "Floor live")
    chrome.run(f"{tile}.click()")
    chrome.wait_for("document.querySelector('#tk-view .rv-auth button')?.checkVisibility()", "run sign-in button")
    chrome.run("document.querySelector('#tk-view .rv-auth button').click()")
    chrome.wait_for(
        "!document.querySelector('#tk-view .rv-notice') && "
        "document.querySelector('#run-head .sd-badge')?.textContent === 'LIVE'",
        "signed in live",
    )
    assert chrome.run("fetch('/api/session', {credentials: 'same-origin'}).then(r => r.json()).then(d => d.login)") == "qa-approver"

    chrome.send("Page.navigate", chrome.session, url=url + "inbox.html")
    chrome.wait_for(
        "document.querySelector('#link-text')?.textContent === 'LIVE' && !!document.querySelector('#in-list .in-row')",
        "Inbox live",
    )
    job = chrome.run(
        "fetch('/tickets.json').then(r => r.json()).then(d => "
        "d.tickets['maxharris1/factory#6'].visits.flatMap(v => v.jobs)[0].job_parts.join(''))"
    )
    chrome.run(
        "[...document.querySelectorAll('#in-list .in-row')]"
        ".find(r => r.textContent.includes('#6')).click()"
    )
    chrome.wait_for("document.querySelector('#in-card a.in-inspect')?.checkVisibility()", "Open the run link")
    assert chrome.run("document.querySelector('#in-card a.in-inspect').textContent") == "Open the run"
    assert not chrome.run("!!document.querySelector('[data-drawer-job]')")
    chrome.run("document.querySelector('#in-card a.in-inspect').click()")
    chrome.wait_for("document.querySelector('#tk-view .rv')?.checkVisibility()", "Ticket run view")
    want = f"/ticket.html#t=maxharris1%2Ffactory%236&job={job}"
    assert chrome.run("location.pathname + location.hash") == want
    assert chrome.run("[...document.querySelectorAll('.tb-cell[aria-current=true] a')].map(a => a.hash)") == [
        f"#t=maxharris1%2Ffactory%236&job={job}"
    ]


def test_floor_desktop_shows_every_slot(tmp_path: Path) -> None:
    (tmp_path / "fourteen").mkdir()
    with _chrome(tmp_path, snapshot=_fourteen(tmp_path / "fourteen")) as (chrome, site):
        _open(chrome, site, FLOOR_PAGE)
        slots = chrome.run(SLOTS)
    assert (slots["tiles"], slots["idle"], slots["squares"]) == (14, 12, []), slots
    assert "2 / 14 slots" in slots["head"] and "idle" not in slots["head"], slots
    assert slots["columns"] >= 4, slots


def test_floor_phone_shows_running_tiles_and_an_idle_rail(tmp_path: Path) -> None:
    (tmp_path / "fourteen").mkdir()
    with _chrome(tmp_path, width=390, snapshot=_fourteen(tmp_path / "fourteen")) as (chrome, site):
        _open(chrome, site, FLOOR_PAGE)
        slots = chrome.run(SLOTS)
    assert (slots["tiles"], slots["idle"]) == (2, 0), slots
    assert slots["squares"] == [[8, 8]] * 12, slots
    assert "2 / 14 slots · 12 idle" in slots["head"], slots
    assert slots["railInside"], slots



def test_floor_phone_rail_shows_a_disabled_device_s_slots_off(tmp_path: Path) -> None:
    looks = {}
    for name, build in (("idle", _fourteen), ("off", _disabled)):
        (tmp_path / name).mkdir()
        with _chrome(tmp_path / name, width=390, snapshot=build(tmp_path / name)) as (chrome, site):
            _open(chrome, site, FLOOR_PAGE)
            looks[name] = chrome.run(SLOTS)
    off = looks["off"]
    assert (off["tiles"], off["idle"]) == (2, 0), off
    assert off["squares"] == [[8, 8]] * 12, off
    assert "2 / 14 slots · 12 off" in off["head"] and "idle" not in off["head"], off
    assert len(off["look"]) == 1 and off["look"] != looks["idle"]["look"], looks

FLOOR_LAYOUT = r"""
(() => {
  const box = n => { const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)]; };
  const one = sel => box(document.querySelector(sel));
  const left = (cell, sel) => Math.round(cell.querySelector(sel).getBoundingClientRect().left);
  const cells = [...document.querySelectorAll('#fl-line .fl-cell')];
  return {
    cells: cells.map(box), waits: one('#fl-line .mc-waits'),
    columns: cells.map(cell => [cell.querySelector('b').textContent, left(cell, '.fl-lab') - box(cell)[0],
                                left(cell, 'b') - box(cell)[0], left(cell, '.fl-strip') - box(cell)[0]]),
    work: one('#fl-work'), side: one('.fl-side'), headroom: one('#fl-headroom'), tape: one('#fl-tape'),
    tiles: new Set([...document.querySelectorAll('.fl-dev[data-device="pc"] .fl-tgrid > .tile')]
      .map(n => n.getBoundingClientRect().left)).size,
  };
})()
"""


@pytest.mark.parametrize("width", [390, 1440])
def test_floor_lays_out_as_the_artboard_at_1440_and_wraps_at_390(tmp_path: Path, width: int) -> None:
    (tmp_path / "fourteen").mkdir()
    (tmp_path / "rooms").mkdir()
    rooms = _rooms(tmp_path / "rooms")
    overlay = {"usage": rooms["usage"], "handoff_savings": rooms["handoff_savings"]}
    with _chrome(tmp_path, width=width, snapshot=_fourteen(tmp_path / "fourteen"), overlay=overlay) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, FLOOR_PAGE)
        found = chrome.run(FLOOR_LAYOUT)
        scroll = chrome.run(SCROLL)
    work, side, head, tape = found["work"], found["side"], found["headroom"], found["tape"]
    assert scroll == {"page": 0, "wider": []}, scroll
    assert head[3] <= tape[1], found
    if width == 1440:
        assert len({cell[1] for cell in found["cells"]} | {found["waits"][1]}) == 1, found
        assert work[0] == 24 and side[2] == 1416 and side[1] == work[1] and work[2] < side[0], found
        assert work[2] - work[0] > side[2] - side[0], found
        assert found["tiles"] >= 4, found
    else:
        assert len(found["cells"]) == 8, found
        assert all(above[3] <= below[1] for above, below in zip(found["cells"], found["cells"][1:])), found
        assert all(column[1:3] == [0, 84] for column in found["columns"]), found
        assert all(column[3] == 152 for column in found["columns"] if column[0] != "unknown"), found
        assert any(column[0] == "unknown" and column[3] > 152 for column in found["columns"]), found
        assert work[3] <= head[1], found


HEADROOM = r"""
(() => {
  const box = n => n.getBoundingClientRect();
  const head = box(document.getElementById('fl-headroom')), tape = box(document.getElementById('fl-tape'));
  return {
    stacked: head.bottom <= tape.top,
    rows: [...document.querySelectorAll('#fl-headroom .fl-room')].map(row => {
      const left = row.querySelector('.fl-left');
      return {text: left.textContent, lines: Math.round(box(left).height / parseFloat(getComputedStyle(left).lineHeight)),
              meter: Math.round(box(row.querySelector('.fl-hmeter')).left), limit: left.textContent.includes('limit')};
    }),
  };
})()
"""


@pytest.mark.parametrize("width", [390, 1440])
def test_headroom_labels_read_on_one_line_and_meters_line_up(tmp_path: Path, width: int) -> None:
    (tmp_path / "rooms").mkdir()
    rooms = _rooms(tmp_path / "rooms")
    with _chrome(tmp_path, width=width, overlay={"usage": rooms["usage"]}) as (chrome, site):
        _open(chrome, site, FLOOR_PAGE)
        found = chrome.run(HEADROOM)
    assert found["stacked"], found
    assert any(row["limit"] for row in found["rows"]) and {"unknown", "59%"} <= {row["text"] for row in found["rows"]}
    assert all(row["lines"] == 1 for row in found["rows"]), found
    assert len({row["meter"] for row in found["rows"] if not row["limit"]}) == 1, found


ERRORS = "window.__errors = []; console.error = (...args) => window.__errors.push(args.map(String).join(' '));"


def test_the_pack_opens_the_ticket_page_for_every_ticket(tmp_path: Path) -> None:
    addresses = sorted({f"{row['repo']}#{row['ticket_id']}" for row in json.loads(PACK.read_text())["tickets"]})
    with _chrome(tmp_path, pack=True) as (chrome, site):
        chrome.send("Page.enable", chrome.session)
        chrome.send("Page.addScriptToEvaluateOnNewDocument", chrome.session, source=ERRORS)
        seen = {}
        for address in addresses:
            chrome.send("Page.navigate", chrome.session, url="about:blank")
            chrome.wait_for("location.href === 'about:blank'", "a blank page")
            chrome.send("Page.navigate", chrome.session,
                        url=site.url("ticket.html#t=" + urllib.parse.quote(address, safe="")))
            chrome.wait_for("location.pathname === '/ticket.html' && document.readyState === 'complete' && "
                            "document.getElementById('link-text').textContent === 'LIVE'", f"{address} live")
            seen[address] = chrome.run(
                "({chosen: !document.getElementById('storyview').textContent.includes('No ticket chosen'),"
                " errors: window.__errors})"
            )
    assert seen == {address: {"chosen": True, "errors": []} for address in addresses}, seen


TOPBAR = r"""
(() => {
  const box = sel => { const n = document.querySelector(sel); if (!n || !n.checkVisibility()) return null;
    const r = n.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)]; };
  return {
    row: box('.top-row'), brand: box('.mc-brand'), nav: box('.mc-nav'), find: box('.mc-find'),
    live: box('#link'), meta: box('.top-row .meta'), band: box('#band'), pulse: box('#mc-pulse'),
    waits: box('.mc-waits'), tabs: box('nav.mc-tabs'), innerWidth,
  };
})()
"""


def test_the_top_bar_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    with _chrome(tmp_path) as (chrome, site):
        _open(chrome, site, "inbox.html")
        bar = chrome.run(TOPBAR)
    assert (bar["row"][1], bar["row"][3]) == (0, 48), bar
    one_row = [bar[k] for k in ("brand", "nav", "find", "live", "meta")]
    assert all(box[1] >= 0 and box[3] <= 48 for box in one_row), bar
    assert [box[0] for box in one_row] == sorted(box[0] for box in one_row), bar
    assert bar["brand"][0] == 24 and bar["meta"][2] == bar["innerWidth"] - 24, bar
    assert bar["find"][2] - bar["find"][0] >= 190, bar
    assert bar["band"][3] - bar["band"][1] == 24 and bar["band"][1] == 48, bar
    assert bar["pulse"][1] == 72 and bar["pulse"][3] - bar["pulse"][1] >= 36, bar
    assert bar["waits"][2] == bar["innerWidth"] - 24, bar
    assert bar["tabs"] is None


def test_the_phone_top_bar_is_compact_at_390(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390) as (chrome, site):
        _open(chrome, site, "inbox.html")
        bar = chrome.run(TOPBAR)
        pulse = chrome.run("[...document.querySelectorAll('#mc-pulse a')].filter(a => a.checkVisibility())"
                           ".map(a => a.getAttribute('data-metric'))")
    assert (bar["nav"], bar["find"], bar["meta"]) == (None, None, None), bar
    assert bar["brand"][0] == 12 and bar["live"][2] == 390 - 12, bar
    assert pulse == ["working", "waiting", "you", "machine"]


@pytest.mark.parametrize("name", MOTION)
def test_strips_hold_a_still_frame_under_reduced_motion(tmp_path: Path, name: str) -> None:
    with _motion(tmp_path, name, reduced=True) as (chrome, site):
        _open(chrome, site, name)
        first = chrome.run(FRAMES)
        time.sleep(1)
        later = chrome.run(FRAMES)
        _rerendered(chrome, site, name)
        time.sleep(0.3)
        after_poll = chrome.run(FRAMES)
        keys = _strips(site, name)
    assert set(first) == keys
    assert all(strip["lit"] for strip in first.values()), first
    assert later == first
    assert after_poll == first


@pytest.mark.parametrize("name", MOTION)
def test_strips_animate_with_motion_on(tmp_path: Path, name: str) -> None:
    with _motion(tmp_path, name) as (chrome, site):
        _open(chrome, site, name)
        first = chrome.run(FRAMES)
        time.sleep(1)
        later = chrome.run(FRAMES)
    for key in _moving(name):
        assert later[key]["frame"] != first[key]["frame"], key


@pytest.mark.parametrize("name", MOTION)
def test_a_strip_does_not_restart_when_its_panel_re_renders(tmp_path: Path, name: str) -> None:
    with _motion(tmp_path, name, clock=True) as (chrome, site):
        _open(chrome, site, name)
        chrome.run("window.__clock = 9000; true")
        time.sleep(0.3)
        before = chrome.run(FRAMES)
        _rerendered(chrome, site, name)
        time.sleep(0.3)
        after = chrome.run(FRAMES)
        chrome.run("window.__clock = 9500; true")
        time.sleep(0.3)
        moved = chrome.run(FRAMES)
        keys = _strips(site, name)
    assert set(before) == keys
    assert after == before
    for key in _moving(name):
        assert moved[key]["frame"] != before[key]["frame"], key


def test_floor_phone_strips_hold_still_under_reduced_motion(tmp_path: Path) -> None:
    with _motion(tmp_path, FLOOR_PAGE, width=390, reduced=True) as (chrome, site):
        _open(chrome, site, FLOOR_PAGE)
        first = chrome.run(SHOWN_FRAMES)
        time.sleep(1)
        later = chrome.run(SHOWN_FRAMES)
        _rerendered(chrome, site, FLOOR_PAGE)
        time.sleep(0.3)
        after_poll = chrome.run(SHOWN_FRAMES)
    assert first and all(strip["lit"] for strip in first.values()), first
    assert later == first
    assert after_poll == first
    assert "line-ci" in first, set(first)
    assert all(any(key.startswith(p) for key in first) for p in ("job-", "ci-", "head-")), set(first)


CSP_LOG = ("window.__csp = []; addEventListener('securitypolicyviolation',"
           " e => window.__csp.push(e.violatedDirective + ' ' + e.blockedURI));")


def test_floor_runs_under_the_dashboard_csp(tmp_path: Path) -> None:
    policy = _load_server().SECURITY_HEADERS["Content-Security-Policy"]

    class Strict(QuietHandler):
        def end_headers(self) -> None:
            self.send_header("Content-Security-Policy", policy)
            super().end_headers()

    with _motion(tmp_path, FLOOR_PAGE, handler=Strict) as (chrome, site):
        chrome.send("Page.enable", chrome.session)
        chrome.send("Page.addScriptToEvaluateOnNewDocument", chrome.session, source=CSP_LOG)
        _open(chrome, site, FLOOR_PAGE)
        _rerendered(chrome, site, FLOOR_PAGE)
        seen = chrome.run("fetch(location.href).then(r => ({policy: r.headers.get('content-security-policy'),"
                          " csp: window.__csp, origin: location.origin,"
                          " urls: performance.getEntriesByType('resource').map(e => e.name)}))")
    assert seen["policy"] == policy and seen["csp"] == [], seen
    assert seen["urls"] and all(url.startswith(seen["origin"] + "/") for url in seen["urls"]), seen


ROW_UNDER = "!!document.querySelector('section.in-group[aria-label=\"{heading}\"] li[data-key=\"acme/app#{ticket}\"]')"
ROW_SHOWN = "document.querySelector('li[data-key=\"acme/app#{ticket}\"]')"


def _regrouped(chrome: _Chrome, site: _Site) -> None:
    assert chrome.run(ROW_UNDER.format(heading="A question for you", ticket="101"))
    assert chrome.run("!!" + ROW_SHOWN.format(ticket="103"))
    rows = {row["ticket_id"]: row for row in site.snapshot["tickets"]}
    rows["101"]["wait"] = {"why": "plan-size", "comment_id": None, "detail": None}
    rows["103"]["wait"] = None
    site.next_snapshot()
    chrome.wait_for(ROW_UNDER.format(heading="A plan to approve", ticket="101") + " && !"
                    + ROW_SHOWN.format(ticket="103"), "the inbox list regrouped by a poll")


def _open_driver(chrome: _Chrome, expected: int = 5) -> None:
    chrome.run("document.querySelector('#in-owners button[data-owner=\"driver\"]').click(); true")
    chrome.wait_for(f"!document.getElementById('in-driver').hidden && "
                    f"document.querySelectorAll('#in-driver .in-cause').length === {expected}",
                    f"driver tab with {expected} cause cards")


def _driver_polled(chrome: _Chrome, site: _Site) -> None:
    chrome.run("window.__cause = document.querySelector('#in-driver .in-cause');"
               "window.__band = document.querySelector('#band canvas'); true")
    assert chrome.run("document.querySelectorAll('#in-driver .in-cause').length") == 5
    site.snapshot["driver_inbox"] = [flag for flag in site.snapshot["driver_inbox"] if flag["reason"] != "slow-cycle"]
    site.next_snapshot()
    chrome.wait_for(
        "!!window.__cause && !!window.__band && "
        "document.querySelector('#in-driver .in-cause') !== window.__cause && "
        "document.querySelector('#band canvas') !== window.__band && "
        "document.querySelectorAll('#in-driver .in-cause').length === 4 && "
        "!document.getElementById('in-driver').hidden",
        "the driver tab re-rendered by a poll",
    )


def test_the_driver_tab_shows_a_linear_branch_hold_until_the_branch_is_fixed(tmp_path: Path) -> None:
    board, log = Board(tmp_path, "linear"), tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    board.now[0] = time.time()
    board.intake(replace(board.ticket, branch="max/aut-7..x"))
    assert board.feed() == []
    site = _Site(tmp_path / "site", collect_snapshot(board.queue.path, log, now=time.time()))
    chrome = _Chrome(tmp_path / "profile")
    flag = "document.querySelector('#in-driver [data-cause=\"linear-branch-invalid\"] .in-what')"
    try:
        _open(chrome, site, "inbox.html")
        _open_driver(chrome, 1)
        shown = chrome.run(f"{flag}.textContent")
        assert board.key in shown and str(validate_linear_branch("max/aut-7..x", issue_key=board.key)) in shown

        board.intake(board.ticket)
        assert board.feed() == [board.key]
        site.snapshot = collect_snapshot(board.queue.path, log, now=time.time())
        site.publish()
        chrome.wait_for(f"!document.getElementById('in-driver').hidden && !{flag}", "the tab without the flag")
    finally:
        chrome.close()
        site.server.shutdown()
        site.server.server_close()


@pytest.mark.parametrize("tab", ["yours", "driver"])
def test_redrawing_the_inbox_list_does_not_restart_a_strip(tmp_path: Path, tab: str) -> None:
    overlay = json.loads(DRIVER_PACK.read_text()) if tab == "driver" else None
    with _chrome(tmp_path, clock=True, overlay=overlay) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "inbox.html")
        if tab == "driver":
            _open_driver(chrome)
        chrome.run("window.__clock = 9000; true")
        time.sleep(0.3)
        before = chrome.run(FRAMES)
        (_driver_polled if tab == "driver" else _regrouped)(chrome, site)
        time.sleep(0.3)
        after = chrome.run(FRAMES)
        chrome.run("window.__clock = 9500; true")
        time.sleep(0.3)
        moved = chrome.run(FRAMES)
    assert set(before) == {"caret", "band"}
    assert after == before
    assert moved["band"]["frame"] != before["band"]["frame"]


@pytest.mark.parametrize("tab", ["yours", "driver"])
def test_redrawing_the_inbox_list_keeps_still_frames_under_reduced_motion(tmp_path: Path, tab: str) -> None:
    overlay = json.loads(DRIVER_PACK.read_text()) if tab == "driver" else None
    with _chrome(tmp_path, reduced=True, overlay=overlay) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "inbox.html")
        if tab == "driver":
            _open_driver(chrome)
        first = chrome.run(FRAMES)
        (_driver_polled if tab == "driver" else _regrouped)(chrome, site)
        time.sleep(0.3)
        after = chrome.run(FRAMES)
    assert set(first) == {"caret", "band"}
    assert all(strip["lit"] for strip in first.values()), first
    assert after == first


def test_a_row_picked_before_the_first_poll_opens_its_card(tmp_path: Path) -> None:
    polled = threading.Event()

    class Held(QuietHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/status.json"):
                polled.wait(30)
            super().do_GET()

    with _chrome(tmp_path, handler=Held) as (chrome, site):
        try:
            chrome.send("Page.navigate", chrome.session, url=site.url("inbox.html"))
            chrome.wait_for("document.readyState === 'complete' && !!document.querySelector('#in-list [data-key]')",
                            "the server-drawn inbox rows")
            key = chrome.run("document.querySelector('#in-list [data-key]').dataset.key")
            chrome.run("document.querySelector('#in-list [data-key]').click()")
        finally:
            polled.set()
        chrome.wait_for("document.getElementById('link-text').textContent === 'LIVE'", "the first poll")
        assert chrome.run("document.querySelector('#in-list [aria-current=true]').dataset.key") == key
        assert chrome.run("!!document.querySelector('#in-card .in-ask')")


PAINT = r"""
(() => {
  const paint = sel => {
    for (let n = document.querySelector(sel); n; n = n.parentElement) {
      const bg = getComputedStyle(n).backgroundColor;
      if (bg !== 'rgba(0, 0, 0, 0)') return bg;
    }
    return null;
  };
  return {row: paint('.top-row'), pulse: paint('#mc-pulse')};
})()
"""


@pytest.mark.parametrize("width", [390, 1440])
def test_the_top_row_paints_the_artboard_dim_over_the_pulse_bg(tmp_path: Path, width: int) -> None:
    with _chrome(tmp_path, width=width) as (chrome, site):
        seen = {}
        for name in PAGES:
            _open(chrome, site, name)
            seen[name] = chrome.run(PAINT)
    pulse = {page.name: "rgb(26, 27, 38)" if page.pulse else None for page in mc_shell.MC_PAGES}
    assert seen == {name: {"row": "rgb(19, 20, 28)", "pulse": pulse[name]} for name in PAGES}


STORY_LAYOUT = r"""
(() => {
  const box = n => { const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)]; };
  const art = document.querySelector('#storyview article.st-page');
  return {
    band: box(art.querySelector('.tb-band')), view: box(art.querySelector('#tk-view')),
    run: box(art.querySelector('#tk-view .rv-main')),
    strip: box(art.querySelector('#tk-view .rv-strip')),
    rail: box(art.querySelector('#tk-view .rv-side')),
    kids: [...art.children].map(n => n.id || n.className),
    view_secs: [...art.querySelectorAll('#tk-view > section')].map(n => n.getAttribute('data-sec')),
    tabs: !!document.querySelector('nav.mc-tabs') && document.querySelector('nav.mc-tabs').checkVisibility(),
  };
})()
"""


def _open_story(chrome: _Chrome, site: _Site, address: str = RUNNING, band: str | None = None) -> None:
    chrome.send("Page.navigate", chrome.session, url=site.url("ticket.html" + _query(address)))
    chrome.wait_for("location.pathname === '/ticket.html' && document.readyState === 'complete' && "
                    "document.getElementById('link-text').textContent === 'LIVE' && "
                    "!!document.querySelector('#storyview article.st-page')", f"the story of {address}")
    chrome.run("document.fonts.ready.then(() => true)")
    if band:
        chrome.run("(o => (o.checkVisibility() && o.click(), true))(document.querySelector('#storyview .tb-open'))")
        home = "(document.querySelector('dialog.rr-sheet[open] .rr-sheet-body') || document.querySelector('#storyview .tb-band'))"
        toggle = f"{home}.querySelector('.tb-toggle[data-band={band}]')"
        chrome.run(f"(t => {{ if (t.getAttribute('aria-expanded') !== 'true') t.click(); }})({toggle})")
        chrome.wait_for(f"(s => !s.hidden && s.checkVisibility())({home}.querySelector(':scope > [data-sec={band}]'))",
                        f"the {band} section")


@contextlib.contextmanager
def _story_chrome(tmp_path: Path, edit=lambda snapshot: snapshot, **opts):
    (tmp_path / "fixture").mkdir()
    with _chrome(tmp_path, snapshot=edit(_fixture(tmp_path / "fixture")), **opts) as (chrome, site):
        (site.root / "tickets.json").write_text(tickets_json(site.snapshot), encoding="utf-8")
        yield chrome, site


def _shows(address: str) -> str:
    return f"!!document.querySelector('#storyview article.st-page[data-ticket=\"{address}\"]')"


def test_ticket_opens_by_query_hash_and_hashchange(tmp_path: Path) -> None:
    hashed = "ticket.html#t=" + urllib.parse.quote(QUEUED, safe="")
    with _story_chrome(tmp_path) as (chrome, site):
        _open_story(chrome, site, RUNNING)
        assert chrome.run(_shows(RUNNING)) is True
        chrome.send("Page.navigate", chrome.session, url=site.url(hashed))
        chrome.wait_for(f"location.search === '' && {_shows(QUEUED)}", "the ticket from its #t= hash")
        chrome.run("location.hash = '#t=' + encodeURIComponent(" + json.dumps(RUNNING) + "); true")
        chrome.wait_for(f"location.pathname === '/ticket.html' && {_shows(RUNNING)}", "the ticket after hashchange")


def test_old_urls_redirect_in_chrome_keeping_anchors_and_query(tmp_path: Path) -> None:
    root = tmp_path / "site"
    (tmp_path / "fixture").mkdir()
    write_snapshot_pages(root, _with_inbox(_fixture(tmp_path / "fixture")))
    server = _load_server().make_server("127.0.0.1", 0, root)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    story = "?ticket=" + urllib.parse.quote(RUNNING, safe="")
    cases = [
        ("/health.html#mc-devices", "/machine.html", "", "#mc-devices"),
        ("/job.html?x=1", "/tickets.html", "?x=1", ""),
        ("/settings.html#routing", "/accounts.html", "", "#routing"),
        ("/floor.html#fl-ci", "/index.html", "", "#fl-ci"),
        ("/story.html" + story, "/ticket.html", story, ""),
    ]
    chrome = _Chrome(tmp_path / "profile")
    try:
        seen = {}
        for old, path, *_ in cases:
            chrome.send("Page.navigate", chrome.session, url="about:blank")
            chrome.wait_for("location.href === 'about:blank'", "a blank page")
            chrome.send("Page.navigate", chrome.session, url=base + old)
            chrome.wait_for(f"location.pathname === '{path}' && document.readyState === 'complete' && "
                            "document.getElementById('link-text').textContent === 'LIVE'", f"{old} redirected")
            seen[old] = chrome.run("[location.pathname, location.search, location.hash]")
        chrome.wait_for(_shows(RUNNING), "the story the old URL named")
    finally:
        chrome.close()
        server.shutdown()
        server.server_close()
    assert seen == {old: [path, search, anchor] for old, path, search, anchor in cases}, seen


def test_the_story_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    with _story_chrome(tmp_path) as (chrome, site):
        _open_story(chrome, site)
        seen = chrome.run(STORY_LAYOUT)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    assert seen["kids"] == ["tb-band", "tk-view"], seen
    assert seen["view_secs"] == [], seen
    assert seen["rail"][2] - seen["rail"][0] == 320 and seen["rail"][2] == seen["view"][2], seen
    assert seen["run"][0] == seen["view"][0] and seen["run"][2] < seen["rail"][0], seen
    assert seen["band"][3] < seen["view"][1], seen
    assert seen["band"][0] == seen["view"][0] and seen["band"][2] == seen["view"][2], seen
    assert seen["tabs"] is False


@pytest.mark.parametrize("width", [320, 390, 480])
def test_the_phone_story_stacks_the_band_and_run_edge_to_edge(tmp_path: Path, width: int) -> None:
    with _story_chrome(tmp_path, width=width, height=844) as (chrome, site):
        _open_story(chrome, site)
        seen = chrome.run(STORY_LAYOUT)
        scroll = chrome.run(SCROLL)
    hidden = [0, 0, 0, 0]
    assert scroll == {"page": 0, "wider": []}
    assert seen["kids"] == ["tb-band", "tk-view"], seen
    assert seen["rail"] == hidden, seen
    left, _, right, bottom = seen["band"]
    assert (left, right) == (0, width), seen
    assert seen["run"] == seen["view"], seen
    assert seen["view"][:3] == [0, bottom, width], seen
    assert seen["strip"] == [0, bottom, width, bottom + 10], seen
    assert seen["view"][3] <= 844, seen
    assert seen["tabs"] is True


BAND_SECTIONS = r"""
(() => {
  const band = document.querySelector('#storyview .tb-band');
  return {height: Math.round(band.getBoundingClientRect().height),
          open: [...band.querySelectorAll(':scope > [data-sec]')].filter(n => n.checkVisibility()).map(n => n.dataset.sec),
          expanded: [...band.querySelectorAll('.tb-toggle[aria-expanded=true]')].map(b => b.dataset.band)};
})()
"""


def test_a_band_toggle_opens_one_section_under_the_band_and_it_stays_open_across_polls(tmp_path: Path) -> None:
    with _story_chrome(tmp_path) as (chrome, site):
        _open_story(chrome, site)
        closed = chrome.run(BAND_SECTIONS)
        chrome.run("document.querySelector('#storyview .tb-toggle[data-band=journey]').click()")
        journey = chrome.run(BAND_SECTIONS)
        chrome.run("document.querySelector('#storyview .tb-toggle[data-band=checks]').click()")
        checks = chrome.run(BAND_SECTIONS)
        _story_rerendered(chrome, site)
        polled = chrome.run(BAND_SECTIONS)
    assert (closed["open"], journey["open"], checks["open"], polled["open"]) == ([], ["journey"], ["checks"], ["checks"])
    assert polled["expanded"] == ["checks"]
    assert polled["height"] == checks["height"] > closed["height"]


def test_ticket_page_is_band_and_view_only(tmp_path: Path) -> None:
    from tests.test_dashboard_run_phone import _run_view_page

    with _run_view_page(tmp_path, 1440, 900, ended=False) as chrome:
        seen = chrome.run(r"""(() => {
          const thread = document.getElementById('run-thread');
          thread.scrollTop = thread.scrollHeight;
          for (let i = 0; i < 10; i++) {
            thread.dispatchEvent(new WheelEvent('wheel', {deltaY: 120, bubbles: true, cancelable: true}));
          }
          const strip = document.querySelector('.tb-strip');
          const head = document.getElementById('run-head');
          const badge = head.querySelector('.sd-badge');
          const art = document.querySelector('#storyview article.st-page');
          const stops = () => [...document.querySelectorAll('button')]
            .filter(b => b.textContent.trim() === 'Stop this job' && !head.contains(b));
          const stopClosed = stops().length;
          document.querySelector('.tb-toggle[data-band=next]').click();
          const stopOpen = stops().length;
          document.querySelector('.tb-toggle[data-band=next]').click();
          return {
            scrollY: window.scrollY,
            kids: [...art.children].map(n => n.id || n.className),
            removed: !!document.querySelector('.jd-crumb, .jd-hero, [data-sec="story"]'),
            stripTop: strip.getBoundingClientRect().top,
            headTop: head.getBoundingClientRect().top,
            badgeText: badge ? badge.textContent.trim() : null,
            stopClosed,
            stopOpen,
            hasStoryWord: /\bStory\b/.test(document.body.innerText),
            hasCrumbText: document.body.innerText.includes('Tickets /'),
          };
        })()""")
    assert seen["scrollY"] == 0, seen
    assert seen["kids"] == ["tb-band", "tk-view"], seen
    assert seen["removed"] is False, seen
    assert seen["stripTop"] >= 0 and seen["headTop"] >= 0, seen
    assert seen["badgeText"] == "LIVE", seen
    assert seen["stopClosed"] == 0 and seen["stopOpen"] == 0, seen
    assert seen["hasStoryWord"] is False and seen["hasCrumbText"] is False, seen


def test_expanded_band_panels_stay_within_viewport_and_scroll(tmp_path: Path) -> None:
    from tests.test_dashboard_knowledge_view import GUIDANCE, _job
    from tests.test_dashboard_run_phone import _run_view_page

    facts = [{**GUIDANCE, "snippet": f"Guidance fact #{i}: bounded panel scrolling check."} for i in range(10)]
    with _run_view_page(tmp_path, 1440, 900, ended=False,
                        knowledge={"jobs": [_job("77aa88bb", "fix", facts=facts)], "more": 0}) as chrome:
        seen = chrome.run(r"""(() => {
          const measure = () => [innerHeight, document.documentElement.scrollHeight,
                                 document.querySelector('#run-thread').clientHeight];
          const before = measure();
          document.querySelector('.tb-toggle[data-band=journey]').click();
          const journey = measure();
          document.querySelector('[data-sec=journey] .journey button[data-visit="0"]').click();
          const visit0 = measure();
          document.querySelector('.tb-toggle[data-band=context]').click();
          document.querySelector('[data-sec=context] .st-ctx > summary').click();
          const ctx = document.querySelector('[data-sec=context]');
          const context = measure();
          const scrollable = ctx.scrollHeight > ctx.clientHeight;
          ctx.scrollTop = ctx.scrollHeight;
          const last = ctx.querySelectorAll('.st-ctx-facts > li')[9].getBoundingClientRect();
          const box = ctx.getBoundingClientRect();
          return {before, journey, visit0, context, scrollable,
                  lastVisible: last.top >= box.top - 1 && last.bottom <= box.bottom + 1};
        })()""")
    assert seen["before"][0] == seen["before"][1] == 900 and seen["before"][2] > 0, seen
    assert seen["journey"][0] == seen["journey"][1] == 900 and seen["journey"][2] > 0, seen
    assert seen["visit0"][0] == seen["visit0"][1] == 900 and seen["visit0"][2] > 0, seen
    assert seen["context"][0] == seen["context"][1] == 900 and seen["context"][2] > 0, seen
    assert seen["scrollable"] is True and seen["lastVisible"] is True, seen


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (390, 844)])
def test_run_page_fills_viewport(tmp_path: Path, width: int, height: int) -> None:
    from tests.test_dashboard_run_phone import _run_view_page

    with _run_view_page(tmp_path, width, height, ended=False) as chrome:
        seen = chrome.run(r"""(() => {
          const thread = document.getElementById('run-thread');
          return {
            scrollHeight: document.documentElement.scrollHeight,
            innerHeight: window.innerHeight,
            threadScrolls: thread.scrollHeight > thread.clientHeight,
          };
        })()""")
    assert seen["scrollHeight"] == seen["innerHeight"] == height, seen
    assert seen["threadScrolls"] is True, seen


def test_band_journey_survives_without_hero(tmp_path: Path) -> None:
    with _story_chrome(tmp_path) as (chrome, site):
        _open_story(chrome, site)
        seen = chrome.run(r"""(() => {
          const hero = document.querySelector('.jd-hero');
          document.querySelector('#storyview .tb-toggle[data-band=journey]').click();
          const sec = document.querySelector('#storyview [data-sec=journey]');
          const canvas = sec.querySelector('canvas.jd-journey');
          const even = sec.querySelector('.jd-ctl button[data-scale=even]');
          const replay = sec.querySelector('.jd-ctl button[data-replay]');
          even.click();
          const evenPressed = even.getAttribute('aria-pressed');
          const hit = sec.querySelector('.journey button[data-visit="0"]');
          hit.click();
          return {
            hero: !!hero,
            canvas: canvas.checkVisibility(),
            evenVisible: even.checkVisibility(),
            replayVisible: replay.checkVisibility(),
            evenPressed,
            hitPressed: hit.getAttribute('aria-pressed'),
            capState: sec.querySelector('.jd-cap .st').textContent.trim(),
          };
        })()""")
    assert seen["hero"] is False, seen
    assert seen["canvas"] is True and seen["evenVisible"] is True and seen["replayVisible"] is True, seen
    assert seen["evenPressed"] == "true" and seen["hitPressed"] == "true", seen
    assert seen["capState"] == "intake", seen


def test_idle_ticket_with_no_jobs_shows_no_runs_yet_in_browser(tmp_path: Path) -> None:
    from lib.dashboard import RECORDS
    from tests.dashboard_test_support import RECORD

    idle = RECORD["idle"]

    def clear_jobs(snapshot: dict) -> dict:
        for visit in snapshot[RECORDS][idle]["visits"]:
            visit["jobs"] = []
        return snapshot

    with _story_chrome(tmp_path, edit=clear_jobs) as (chrome, site):
        _open_story(chrome, site, idle)
        view = chrome.run("document.getElementById('tk-view').innerText.trim()")
    assert view == "No runs yet", view


@pytest.mark.parametrize("width", [1440, 390])
def test_story_stop_confirmation_fits_viewport(tmp_path: Path, width: int) -> None:
    snapshot = _stop_fixture(tmp_path)
    with _chrome(tmp_path, width=width, snapshot=snapshot, handler=_accounts_handler()) as (chrome, site):
        _open_story(chrome, site, band="next")
        home = "(document.querySelector('dialog.rr-sheet[open] .rr-sheet-body') || document.querySelector('#storyview .tb-band'))"
        buttons = f"[...{home}.querySelectorAll('.tb-controls .st-stop button')]"
        stop = f"{buttons}.find(b => b.textContent === 'Stop this job')"
        chrome.wait_for(f"!!{stop}", "the signed-in stop control")
        chrome.run(f"{stop}.click()")
        assert chrome.run(SCROLL) == {"page": 0, "wider": []}
        confirm, cancel = chrome.run(f"""(() => {{
          const controls = {buttons}.filter(b => /^(Confirm|Cancel)\\b/.test(b.textContent));
          controls[0].scrollIntoView({{block: 'center'}});
          return controls.map(b => {{
            const r = b.getBoundingClientRect();
            return {{left: r.left, top: r.top, right: r.right, bottom: r.bottom,
                    clickable: b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))}};
          }});
        }})()""")
        assert confirm["clickable"] and cancel["clickable"]
        assert (min(confirm["right"], cancel["right"]) <= max(confirm["left"], cancel["left"]) or
                min(confirm["bottom"], cancel["bottom"]) <= max(confirm["top"], cancel["top"]))


def _story_rerendered(chrome: _Chrome, site: _Site) -> None:
    chrome.run("window.__band = document.querySelector('#storyview .tb-band'); true")
    site.next_snapshot()
    chrome.wait_for("document.querySelector('#storyview .tb-band') !== window.__band", "the story re-rendered by a poll")


TICKET_VIEWS = r"""
(() => ({
  board: document.querySelector('.mc-tk-board').checkVisibility(),
  table: document.querySelector('.mc-tk-table').checkVisibility(),
  tree: document.querySelector('#mc-tt').checkVisibility(),
  pressed: [...document.querySelectorAll('#mc-tk-views button')]
    .map(b => [b.getAttribute('data-tk-view'), b.getAttribute('aria-pressed')]),
  rows: document.querySelectorAll('.mc-tk-table tbody tr[data-row]').length,
  marker: window.__marker === 1,
  navigations: performance.getEntriesByType('navigation').length,
}))()
"""


VIEW_FIT = r"""
(() => {
  const side = document.querySelector('#storyview #tk-view');
  const lines = n => Math.round(n.getBoundingClientRect().height / parseFloat(getComputedStyle(n).lineHeight));
  return {
    width: Math.round(side.getBoundingClientRect().width),
    overflow: [...side.querySelectorAll('*')]
      .filter(n => n.checkVisibility() && n.clientWidth > 0 && n.scrollWidth > n.clientWidth)
      .map(n => [n.tagName + '.' + n.className, n.clientWidth, n.scrollWidth]),
    wrapped: [...side.querySelectorAll('.ci-name, .ci-runner')].filter(n => n.textContent && lines(n) > 1)
      .map(n => [n.className, n.textContent, Math.round(n.getBoundingClientRect().width), lines(n)]),
  };
})()
"""


def test_the_run_view_fits_its_widgets_at_1440(tmp_path: Path) -> None:
    (tmp_path / "fixture").mkdir()
    snapshot = _with_ci(_fixture(tmp_path / "fixture"), "601")
    with _chrome(tmp_path, snapshot=snapshot) as (chrome, site):
        _open_story(chrome, site)
        seen = chrome.run(VIEW_FIT)
    assert seen["overflow"] == [], seen
    assert seen["wrapped"] == [], seen


def _pick_view(chrome: _Chrome, view: str) -> dict:
    chrome.run(f"document.querySelector('#mc-tk-views [data-tk-view={view}]').click(); true")
    return chrome.run(TICKET_VIEWS)


def test_tickets_view_toggle_switches_in_page_and_survives_a_reload(tmp_path: Path) -> None:
    def check_view(seen: dict, active: str) -> None:
        views = ("board", "table", "tree")
        assert [v for v in views if seen[v]] == [active], seen
        assert seen["pressed"] == [[v, str(v == active).lower()] for v in views], seen

    with _chrome(tmp_path) as (chrome, site):
        _open(chrome, site, "tickets.html")
        chrome.run("window.__marker = 1; true")
        start = chrome.run(TICKET_VIEWS)
        picked = _pick_view(chrome, "table")
        _open(chrome, site, "tickets.html")
        reloaded = chrome.run(TICKET_VIEWS)
        tree = _pick_view(chrome, "tree")
        _open(chrome, site, "tickets.html")
        tree_reloaded = chrome.run(TICKET_VIEWS)
        _pick_view(chrome, "board")
        _open(chrome, site, "tickets.html")
        back = chrome.run(TICKET_VIEWS)
    check_view(start, "board")
    assert start["rows"] > 0, start
    check_view(picked, "table")
    assert (picked["marker"], picked["navigations"]) == (True, 1), picked
    check_view(reloaded, "table")
    assert not reloaded["marker"], reloaded
    check_view(tree, "tree")
    check_view(tree_reloaded, "tree")
    check_view(back, "board")


def test_tree_labels_stay_at_the_left_as_the_timeline_scrolls(tmp_path: Path) -> None:
    pack = Path(__file__).parent / "fixtures/dashboard_tree/status.json"
    with _chrome(tmp_path, width=900, overlay=json.loads(pack.read_text())) as (chrome, site):
        _open(chrome, site, "tickets.html")
        _pick_view(chrome, "tree")
        geometry = chrome.run("""
          (() => {
            const box = document.querySelector('.mc-tt-scroll');
            const labels = [...box.querySelectorAll('.mc-tt-label')];
            const left = box.getBoundingClientRect().left;
            const now = box.querySelector('.mc-tt-now');
            box.scrollLeft = 310;
            return [box.scrollLeft, now.offsetWidth, now.offsetHeight === box.scrollHeight,
                    labels.map(n => [n.getBoundingClientRect().left - left, n.offsetWidth])];
          })()
        """)
    assert geometry == [310, 276, True, [[0, 226]] * 4]


def _paint_under_a_pinned_clock(chrome: _Chrome, site: _Site) -> None:
    _rerendered(chrome, site, "tickets.html")


def test_card_strips_do_not_restart_across_a_table_round_trip_and_a_hidden_poll(tmp_path: Path) -> None:
    with _chrome(tmp_path, clock=True) as (chrome, site):
        _open(chrome, site, "tickets.html")
        chrome.run("window.__clock = 9000; true")
        time.sleep(0.3)
        before = chrome.run(FRAMES)
        _pick_view(chrome, "table")
        _rerendered(chrome, site, "tickets.html")
        _pick_view(chrome, "board")
        time.sleep(0.3)
        _paint_under_a_pinned_clock(chrome, site)
        time.sleep(0.3)
        after = chrome.run(FRAMES)
    assert LIVE_CARD in before and all(strip["lit"] for strip in before.values()), before
    assert after == before


def test_no_horizontal_scroll_on_the_tickets_table_at_390(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390) as (chrome, site):
        _open(chrome, site, "tickets.html")
        shown = _pick_view(chrome, "table")
        scroll = chrome.run(SCROLL)
    assert shown["table"] and shown["rows"] > 0, shown
    assert scroll == {"page": 0, "wider": []}


TICKETS_LAYOUT = r"""
(() => {
  const box = n => {
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
  };
  const one = s => box(document.querySelector(s));
  const widths = sel => [...document.querySelectorAll(sel)].map(n => Math.round(n.getBoundingClientRect().width));
  return {
    filters: [...document.querySelector('.mc-tk-filters').children].map(box),
    cols: [...document.querySelectorAll('.mc-tk-board .mc-tk-col')].map(box),
    panels: ['#mc-tk-open', '#mc-tk-shipped', '#mc-tk-log'].map(one),
    theadVisible: document.querySelector('.mc-tk-table thead').checkVisibility(),
    thWidths: widths('.mc-tk-table thead th'),
    tdWidths: widths('.mc-tk-table tbody tr.mc-tk-row:not([hidden]) td').slice(0, 6),
  };
})()
"""


def _tickets_long_folded(tmp_path: Path) -> dict:
    snap = tickets_test._folded_snapshot(_snapshot(tmp_path))
    repo = "north/interdepartmentalnotificationdeliveryconfiguration"
    template = dict(snap["tickets"][0])
    snap["tickets"].append(dict(
        template,
        repo=repo,
        ticket_id="999",
        source="#999",
        pr="1999",
        title="fix(layout): " + "unbrokenverylongsegmentwithoutanyspaces" * 4,
        state="building",
        stuck=False,
        wait=None,
        state_age_seconds=900,
    ))
    return snap


def test_tickets_log_fold_opens_lists_tickets_and_stays_open_across_a_poll(tmp_path: Path) -> None:
    snap = tickets_test._folded_snapshot(_snapshot(tmp_path))
    fold_js = r"""
    (() => {
      const det = document.querySelector('#mc-tk-log-body details.mc-tk-fold');
      const links = [...det.querySelectorAll('.mc-tk-fold-link')].map(a => ({
        key: a.getAttribute('data-ticket'),
        shown: a.checkVisibility(),
      }));
      return {
        open: det.open,
        title: det.querySelector('.mc-tk-fold-title').textContent,
        links,
      };
    })()
    """
    with _chrome(tmp_path, snapshot=snap) as (chrome, site):
        _open(chrome, site, "tickets.html")
        closed = chrome.run(fold_js)
        chrome.run("document.querySelector('#mc-tk-log-body details.mc-tk-fold summary').click(); true")
        opened = chrome.run(fold_js)
        _rerendered(chrome, site, "tickets.html")
        polled = chrome.run(fold_js)
    want_keys = ["maxharris1/cleffy#302", "maxharris1/cleffy#303", "maxharris1/factory#304"]
    assert closed["open"] is False and closed["title"] == "3 tickets, same path", closed
    assert [x["key"] for x in closed["links"]] == want_keys
    assert all(not x["shown"] for x in closed["links"]), closed
    assert opened == polled, (opened, polled)
    assert opened["open"] is True and all(x["shown"] for x in opened["links"]), opened


def test_tickets_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    snap = tickets_test._folded_snapshot(_snapshot(tmp_path))
    with _chrome(tmp_path, snapshot=snap) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "tickets.html")
        board_layout = chrome.run(TICKETS_LAYOUT)
        board_scroll = chrome.run(SCROLL)
        _pick_view(chrome, "table")
        table_layout = chrome.run(TICKETS_LAYOUT)
        table_scroll = chrome.run(SCROLL)
    assert board_scroll == {"page": 0, "wider": []}
    assert table_scroll == {"page": 0, "wider": []}
    filters = board_layout["filters"]
    assert len(filters) == 3
    assert max(b[1] for b in filters) < min(b[3] for b in filters), filters
    assert all(left[2] < right[0] for left, right in zip(filters, filters[1:])), filters
    cols = board_layout["cols"]
    assert len(cols) == 6 and len({c[1] for c in cols}) == 1, cols
    assert all(left[2] < right[0] for left, right in zip(cols, cols[1:])), cols
    panels = board_layout["panels"]
    assert all(above[3] < below[1] for above, below in zip(panels, panels[1:])), panels
    assert table_layout["theadVisible"] is True
    flex_width = (1440 - 48 - 32) - (190 + 60 + 90 + 5 * 14)
    expected = (190, round(flex_width * 2.4 / 4.9), round(flex_width * 1.3 / 4.9),
                round(flex_width * 1.2 / 4.9), 60, 90)
    for widths in (table_layout["thWidths"], table_layout["tdWidths"]):
        assert len(widths) == 6
        assert all(abs(got - want) <= 2 for got, want in zip(widths, expected)), (widths, expected)


def test_tickets_wraps_cleanly_at_390_without_horizontal_scroll(tmp_path: Path) -> None:
    (tmp_path / "snap").mkdir()
    snap = _tickets_long_folded(tmp_path / "snap")
    with _chrome(tmp_path, width=390, snapshot=snap) as (chrome, site):
        _open(chrome, site, "tickets.html")
        board_layout = chrome.run(TICKETS_LAYOUT)
        board_scroll = chrome.run(SCROLL)
        chrome.run("document.querySelector('#mc-tk-shipped-body details summary').click(); true")
        chrome.run("document.querySelector('#mc-tk-log-body details.mc-tk-fold summary').click(); true")
        open_drawers_scroll = chrome.run(SCROLL)
        _pick_view(chrome, "table")
        chrome.run("const b = document.querySelector('[data-tk-tmore]'); if (b) b.click(); true")
        table_layout = chrome.run(TICKETS_LAYOUT)
        table_scroll = chrome.run(SCROLL)
    cols = board_layout["cols"]
    assert len(cols) == 6
    assert all(above[3] <= below[1] and above[0] == below[0] for above, below in zip(cols, cols[1:])), cols
    assert board_scroll == {"page": 0, "wider": []}
    assert open_drawers_scroll == {"page": 0, "wider": []}
    assert table_layout["theadVisible"] is False
    assert table_scroll == {"page": 0, "wider": []}


def test_tickets_panel_titles_sit_on_one_line_with_their_square_at_390(tmp_path: Path) -> None:
    snap = tickets_test._folded_snapshot(_snapshot(tmp_path))
    js = r"""
    (() => Object.fromEntries(['mc-tk-open', 'mc-tk-shipped', 'mc-tk-log'].map(id => {
      const span = document.querySelector('#' + id + ' h2 > span:first-child');
      const range = document.createRange();
      range.selectNodeContents(span.firstChild);
      const box = span.getBoundingClientRect();
      const text = range.getBoundingClientRect();
      return [id, Math.abs(box.top - text.top) <= 1 && Math.abs(box.bottom - text.bottom) <= 1];
    })))()
    """
    with _chrome(tmp_path, width=390, snapshot=snap) as (chrome, site):
        _open(chrome, site, "tickets.html")
        titles = chrome.run(js)
    assert titles == {"mc-tk-open": True, "mc-tk-shipped": True, "mc-tk-log": True}


def test_tickets_renders_real_snapshot_data_only_in_chrome(tmp_path: Path) -> None:
    snap = tickets_test._folded_snapshot(_snapshot(tmp_path))
    with _chrome(tmp_path, snapshot=snap) as (chrome, site):
        _open(chrome, site, "tickets.html")
        chrome.run("document.querySelector('#mc-tk-shipped-body details summary').click(); true")
        chrome.run("document.querySelector('#mc-tk-log-body details.mc-tk-fold summary').click(); true")
        board_text = chrome.run("document.body.innerText")
        _pick_view(chrome, "table")
        chrome.run("const b = document.querySelector('[data-tk-tmore]'); if (b) b.click(); true")
        table_text = chrome.run("document.body.innerText")
    for label, text in (("board", board_text), ("table", table_text)):
        assert not re.search(r"\[[^\]]*\]", text), (label, re.search(r"\[[^\]]*\]", text))
        assert not re.search(r"\bNEW\b", text), label
        for sample in tickets_test.ARTBOARD_SAMPLES:
            assert sample not in text, (label, sample)


INBOX = r"""
(() => {
  const rect = n => {
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
  };
  const shown = n => !!n && n.checkVisibility();
  return {
    cells: [...document.querySelectorAll('#in-owners .in-own')].filter(shown).map(n => n.getAttribute('data-owner')),
    cellBoxes: [...document.querySelectorAll('#in-owners .in-own')].filter(shown).map(rect),
    list: rect(document.getElementById('in-list')),
    card: shown(document.getElementById('in-card')) ? rect(document.getElementById('in-card')) : null,
    ask: shown(document.querySelector('#in-card .in-ask')),
    facts: shown(document.querySelector('#in-card .in-facts')),
    does: [...document.querySelectorAll('#in-card .in-opt-does')].some(shown),
    buttons: [...document.querySelectorAll('#in-card button.in-opt, #in-list .in-row')].filter(shown)
      .map(n => Math.round(n.getBoundingClientRect().height)),
  };
})()
"""

LONG_TITLE = "fix(viewer): " + "re-settle-the-phone-scroll-position-" * 8
LONG_DETAIL = "x" * 2000


def _long_row(snapshot: dict) -> dict:
    template = snapshot["tickets"][0]
    snapshot["tickets"] = snapshot["tickets"] + [dict(
        template, repo="acme/app", ticket_id="104", state="stuck", title=LONG_TITLE, state_age_seconds=50000,
        wait={"why": "stuck", "comment_id": None, "detail": LONG_DETAIL}, actions=["retry", "close", "hand-off"])]
    return snapshot


def _pick(chrome: _Chrome, ticket: str) -> None:
    chrome.run(f"document.querySelector('#in-list li[data-key=\"acme/app#{ticket}\"]').click(); true")
    chrome.wait_for("!!document.querySelector('#in-card .in-ask')", "the card drew the picked row")


def test_inbox_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    with _chrome(tmp_path, snapshot=_long_row(_snapshot(tmp_path))) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "inbox.html")
        _pick(chrome, "104")
        page = chrome.run(INBOX)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    assert page["cells"] == ["yours", "driver", "another", "machine"]
    boxes = page["cellBoxes"]
    assert len({box[1] for box in boxes}) == 1 and boxes[0][0] == 24 and boxes[-1][2] == 1440 - 24, boxes
    list_, card = page["list"], page["card"]
    free = (1440 - 48 - 16) - (380 + 600)
    assert list_[0] == 24 and abs((list_[2] - list_[0]) - (380 + free / 1000)) <= 1, list_
    assert card[0] == list_[2] + 16 and card[1] == list_[1] and card[2] == 1440 - 24, card
    assert page["ask"] and page["facts"] and page["does"]


def test_inbox_wraps_at_390_with_the_card_first_and_no_horizontal_scroll(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390, snapshot=_long_row(_snapshot(tmp_path))) as (chrome, site):
        _open(chrome, site, "inbox.html")
        unpicked = chrome.run(INBOX)
        _pick(chrome, "104")
        page = chrome.run(INBOX)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    assert unpicked["card"] is None
    assert page["cells"] == ["yours", "driver"]
    assert page["card"][3] <= page["list"][1], (page["card"], page["list"])
    assert page["card"][0] == page["list"][0] == 12 and page["card"][2] == page["list"][2] == 390 - 12
    assert page["ask"] and not page["facts"] and not page["does"]
    assert page["buttons"] and min(page["buttons"]) >= 44, page["buttons"]


DRIVER_LAYOUT = r"""
(() => {
  const rect = n => {
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
  };
  const lede = document.querySelector('#in-driver .in-dr-lede');
  const ledeStyle = getComputedStyle(lede);
  const cards = [...document.querySelectorAll('#in-driver .in-cause')].map(card => {
    const head = card.querySelector('.in-cause-head');
    const n = card.querySelector('.in-cause-n');
    const title = card.querySelector('.in-cause-title');
    const link = card.querySelector('.in-cause-link');
    const linkStyle = link && getComputedStyle(link);
    const facts = [...card.querySelectorAll('.in-fact')].map(fact => {
      const fk = fact.querySelector('.in-fk');
      const fv = fact.querySelector('.in-fv');
      return {
        label: fk.textContent,
        box: rect(fact),
        fk: rect(fk),
        fv: rect(fv),
        fvColor: getComputedStyle(fv).color,
      };
    });
    return {
      key: card.getAttribute('data-cause'),
      box: rect(card),
      headBox: rect(head),
      headKids: [...head.children].map(rect),
      nStyle: {fontSize: getComputedStyle(n).fontSize, color: getComputedStyle(n).color},
      titleStyle: {fontSize: getComputedStyle(title).fontSize, fontWeight: getComputedStyle(title).fontWeight},
      link: link && {
        box: rect(link),
        height: Math.round(link.getBoundingClientRect().height),
        backgroundColor: linkStyle.backgroundColor,
        borderTopColor: linkStyle.borderTopColor,
        borderTopWidth: linkStyle.borderTopWidth,
      },
      facts,
    };
  });
  const main = document.querySelector('main');
  return {
    yoursHidden: !document.getElementById('in-yours').checkVisibility(),
    driverShown: document.getElementById('in-driver').checkVisibility(),
    lede: {fontSize: ledeStyle.fontSize, color: ledeStyle.color},
    cards,
    text: main.innerText,
    html: main.innerHTML,
  };
})()
"""


def test_the_driver_tab_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    overlay = json.loads(DRIVER_PACK.read_text())
    with _chrome(tmp_path, overlay=overlay) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "inbox.html")
        _open_driver(chrome, 5)
        page = chrome.run(DRIVER_LAYOUT)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    assert page["yoursHidden"] and page["driverShown"]
    assert page["lede"] == {"fontSize": "14px", "color": "rgb(169, 177, 214)"}
    cards = page["cards"]
    assert len(cards) == 5
    assert all(card["box"][0] == 24 and card["box"][2] == 1416 for card in cards), [c["box"] for c in cards]
    assert all(below["box"][1] - above["box"][3] == 12 for above, below in zip(cards, cards[1:])), [
        c["box"] for c in cards
    ]
    assert [card["key"] for card in cards if card["link"]] == ["gate", "ci", "intake"]
    for card in cards:
        kids = card["headKids"]
        assert max(b[1] for b in kids) < min(b[3] for b in kids), (card["key"], kids)
        assert all(left[2] < right[0] for left, right in zip(kids, kids[1:])), (card["key"], kids)
        assert card["nStyle"] == {"fontSize": "20px", "color": "rgb(192, 202, 245)"}, card["key"]
        assert card["titleStyle"] == {"fontSize": "16px", "fontWeight": "500"}, card["key"]
        if card["link"]:
            link = card["link"]
            assert link["backgroundColor"] == "rgb(19, 20, 28)", card["key"]
            assert link["borderTopColor"] == "rgb(65, 72, 104)", card["key"]
            assert link["borderTopWidth"] == "1px", card["key"]
            assert link["box"][2] == 1400, (card["key"], link["box"])
        facts = card["facts"]
        expected_labels = ["what happened", "who has it"] if card["key"] == "slow-cycle" else [
            "what happened", "why it matters", "who has it",
        ]
        assert [fact["label"] for fact in facts] == expected_labels, (card["key"], facts)
        assert facts[0]["box"][1] - card["headBox"][3] == 8, (card["key"], card["headBox"], facts[0]["box"])
        for fact in facts:
            assert (fact["fk"][0], fact["fk"][2]) == (40, 210), (card["key"], fact)
            assert (fact["fv"][0], fact["fv"][2]) == (224, 1400), (card["key"], fact)
        assert facts[0]["fvColor"] == "rgb(192, 202, 245)", (card["key"], facts[0])
        for later in facts[1:]:
            assert later["fvColor"] == "rgb(169, 177, 214)", (card["key"], later)
    text = page["text"]
    assert not re.search(r"\[[^\]]*\]", text), text
    assert not re.search(r"\+\s*new\b", text, re.I), text
    for sample in ARTBOARD_SAMPLES:
        assert sample not in text, sample
    assert "NewTag" not in page["html"] and "dc-import" not in page["html"]


def test_the_driver_tab_wraps_at_390_without_horizontal_scroll(tmp_path: Path) -> None:
    overlay = json.loads(DRIVER_PACK.read_text())
    long_word = "unbroken-" + "segment" * 14
    overlay["driver_inbox"].append({
        "repo": "north/" + long_word,
        "ticket_id": "999",
        "source": "#999",
        "pr": "999",
        "reason": "reason-" + long_word,
        "detail": "detail-" + long_word,
        "raised_at": 1796131800.0,
        "wake": {
            "pull_state": "done",
            "claimed_by": "orchestrator@" + long_word,
            "claimed_at": 1796134000.0,
            "finished_at": 1796134200.0,
            "result": "result-" + long_word,
        },
    })
    with _chrome(tmp_path, width=390, overlay=overlay) as (chrome, site):
        _open(chrome, site, "inbox.html")
        _open_driver(chrome, 6)
        page = chrome.run(DRIVER_LAYOUT)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    cards = page["cards"]
    assert len(cards) == 6
    assert all(card["box"][0] == 12 and card["box"][2] == 378 for card in cards), [c["box"] for c in cards]
    for card in cards:
        for fact in card["facts"]:
            assert fact["fk"][3] <= fact["fv"][1] and fact["fk"][0] == fact["fv"][0], (card["key"], fact)
    links = [card["link"] for card in cards if card["link"]]
    assert len(links) == 3
    assert all(link["height"] >= 44 for link in links), links


BULK = r"""
(() => {
  const exact = n => {
    const r = n.getBoundingClientRect();
    return [r.left, r.top, r.right, r.bottom];
  };
  const shown = n => !!n && n.checkVisibility();
  const list = document.getElementById('in-list');
  const card = document.getElementById('in-card');
  const acts = list.querySelector('[data-run="round"]') && list.querySelector('[data-run="round"]').parentNode;
  const run = op => list.querySelector('[data-run="' + op + '"]');
  const panel = card.querySelector('.in-bulk-card');
  const pad = getComputedStyle(card);
  const [l, t, r, b] = exact(card);
  return {
    list: exact(list),
    acts: shown(acts) ? exact(acts) : null,
    pass: shown(run('pass')) ? exact(run('pass')) : null,
    round: shown(run('round')) ? exact(run('round')) : null,
    card: shown(card) ? exact(card) : null,
    inner: [l + parseFloat(pad.paddingLeft), t + parseFloat(pad.paddingTop),
            r - parseFloat(pad.paddingRight), b - parseFloat(pad.paddingBottom)],
    panel: shown(panel) ? exact(panel) : null,
    taps: [...document.querySelectorAll('#in-list .in-bulk-btn, #in-card :is(a, button)')]
      .filter(shown).map(n => [n.textContent, n.getBoundingClientRect().height]),
    results: [...card.querySelectorAll('.in-bulk-res')].map(n => n.textContent),
    note: shown(card.querySelector('.in-bulk-note')) ? card.querySelector('.in-bulk-note').textContent : null,
  };
})()
"""
BULK_COMMENT = "https://github.com/acme/app/pull/7#issuecomment-1"
DEVICE_URI = "https://github.com/login/device"


def _bulk_site(answer: int):
    class Bulk(QuietHandler):

        def _json(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path.startswith("/api/session"):
                self._json(200, {"signed_in": True, "login": "max", "csrf": "c"})
            else:
                super().do_GET()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/api/signin":
                self._json(200, {"user_code": "ABCD-1234", "verification_uri": DEVICE_URI, "interval": 600})
            elif self.path != "/api/act":
                self._json(404, {"error": "not-found"})
            elif answer == 201:
                self._json(201, {"url": BULK_COMMENT})
            else:
                self._json(answer, {"error": "no-session"})

    return Bulk


def _repeat_rows(snapshot: dict) -> dict:
    template = snapshot["tickets"][0]
    snapshot["tickets"] = snapshot["tickets"] + [dict(
        template, repo="acme/app", ticket_id=ticket_id, state="waiting-max", title=title,
        state_age_seconds=age, wait={"why": "repeat-stop", "comment_id": None, "detail": None},
        actions=["another-round", "close", "hand-off"])
        for ticket_id, title, age in (("201", LONG_TITLE, 7000), ("202", "ticket 202", 6000),
                                      ("203", "ticket 203", 5000))]
    return snapshot


def _bulk_run(chrome: _Chrome, site: _Site) -> tuple[dict, dict]:
    _open(chrome, site, "inbox.html")
    chrome.wait_for("!!document.querySelector('#in-list [data-run=\"round\"]')", "the round button drew once signed in")
    chrome.run("document.querySelector('#in-list [data-run=\"round\"]').click(); true")
    chrome.wait_for("!!document.querySelector('#in-card .in-bulk-card')", "the bulk card opened")
    opened = chrome.run(BULK)
    chrome.run("[...document.querySelectorAll('#in-card button')].find(b => b.textContent === 'Send to all 3')"
               ".click(); true")
    chrome.wait_for("[...document.querySelectorAll('#in-card button')]"
                    ".some(b => b.textContent === 'Done' && b.checkVisibility())", "the bulk run finished")
    return opened, chrome.run(BULK)


def _fills(panel: list[float], inner: list[float]) -> bool:
    return all(abs(a - b) <= 1 for a, b in zip(panel, inner))


def _side_by_side(page: dict) -> bool:
    acts, list_, pass_, round_ = page["acts"], page["list"], page["pass"], page["round"]
    return (list_[0] <= acts[0] and acts[2] <= list_[2] and abs(pass_[1] - round_[1]) <= 1
            and pass_[2] <= round_[0])


def test_inbox_bulk_lays_out_at_1440(tmp_path: Path) -> None:
    with _chrome(tmp_path, snapshot=_repeat_rows(_snapshot(tmp_path)), handler=_bulk_site(201)) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        opened, sent = _bulk_run(chrome, site)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    for page in (opened, sent):
        list_, card = page["list"], page["card"]
        assert _side_by_side(page), page
        assert card[0] >= list_[2] and abs(card[1] - list_[1]) <= 1, (card, list_)
        assert _fills(page["panel"], page["inner"]), (page["panel"], page["inner"])
    assert sent["results"] == ["posted the comment ↗"] * 3


def test_inbox_bulk_keeps_the_head_buttons_side_by_side_and_the_card_first_at_390(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390, snapshot=_repeat_rows(_snapshot(tmp_path)),
                 handler=_bulk_site(201)) as (chrome, site):
        opened, sent = _bulk_run(chrome, site)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    for page in (opened, sent):
        list_, card = page["list"], page["card"]
        assert _side_by_side(page), page
        assert card[3] <= list_[1], (card, list_)
        assert _fills(page["panel"], page["inner"]), (page["panel"], page["inner"])
        assert page["taps"] and min(height for _, height in page["taps"]) >= 44, page["taps"]
    assert {text for text, _ in opened["taps"]} >= {"Pass group to driver", "Another round for repeats",
                                                    "Send to all 3", "Cancel"}
    assert {text for text, _ in sent["taps"]} >= {"Done", "the comment ↗"}
    assert sent["results"] == ["posted the comment ↗"] * 3


def test_inbox_bulk_ended_offers_sign_in_at_390(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390, snapshot=_repeat_rows(_snapshot(tmp_path)),
                 handler=_bulk_site(401)) as (chrome, site):
        _, ended = _bulk_run(chrome, site)
        scroll = chrome.run(SCROLL)
        chrome.run("[...document.querySelectorAll('#in-card button')]"
                   ".find(b => b.textContent === 'Sign in with GitHub').click(); true")
        chrome.wait_for("!!document.querySelector('#in-card .in-auth a')", "the device code drew in the card")
        code = chrome.run(BULK)
        code_scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    assert ended["note"] == "Your GitHub sign-in has ended. 3 of 3 tickets were not sent."
    assert ended["results"] == ["refused: Your GitHub sign-in has ended.", "not sent", "not sent"]
    assert ended["acts"] is None and ended["card"][3] <= ended["list"][1]
    assert {text for text, _ in ended["taps"]} == {"Sign in with GitHub", "Done"}
    assert min(height for _, height in ended["taps"]) >= 44, ended["taps"]
    assert code_scroll == {"page": 0, "wider": []}
    assert {text for text, _ in code["taps"]} == {DEVICE_URI, "Done"}
    assert min(height for _, height in code["taps"]) >= 44, code["taps"]


PASSED_CARD = r"""
(() => {
  const rect = n => { const r = n.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; };
  const card = document.getElementById('in-card');
  const text = card.querySelector('input[data-note="bar"]');
  return {
    home: !!card.closest('#in-driver .in-dr-split'),
    card: card.checkVisibility() ? rect(card) : null,
    passed: rect(document.querySelector('#in-driver .in-passed')),
    tiles: [...card.querySelectorAll('button.in-opt')].filter(n => n.checkVisibility()).map(n => n.dataset.act),
    focused: !!text && document.activeElement === text,
    words: text ? text.value : null,
  };
})()
"""
PASSED_ROW = "document.querySelector('#in-driver li[data-key=\"acme/app#105\"]')"
ANSWER_TILE = "document.querySelector('#in-card button.in-opt[data-act=\"answer\"]')"


def _passed_row(snapshot: dict) -> dict:
    template = snapshot["tickets"][0]
    snapshot["tickets"] = snapshot["tickets"] + [dict(
        template, repo="acme/app", ticket_id="105", state="waiting-max", title="ticket 105", state_age_seconds=3000,
        wait={"why": "question", "comment_id": None, "detail": None}, actions=["answer", "close"],
        owner={"who": "driver", "note": "hold the merge"})]
    return snapshot


@pytest.mark.parametrize("width", [1440, 390])
def test_a_passed_row_keeps_its_card_and_draft_on_the_driver_tab_across_a_poll(tmp_path: Path, width: int) -> None:
    with _chrome(tmp_path, width=width, snapshot=_passed_row(_snapshot(tmp_path)),
                 overlay=json.loads(DRIVER_PACK.read_text()), handler=_bulk_site(201)) as (chrome, site):
        _open(chrome, site, "inbox.html")
        _open_driver(chrome)
        chrome.run(f"{PASSED_ROW}.click(); true")
        chrome.wait_for(f"!!{ANSWER_TILE}", "the passed row's options drew once signed in")
        chrome.run(f"{ANSWER_TILE}.click(); true")
        chrome.wait_for("document.activeElement === document.querySelector('#in-card input[data-note=\"bar\"]')",
                        "the blank answer focused the note bar")
        chrome.run("const t = document.activeElement; t.value = 'Not needed.';"
                   "t.dispatchEvent(new Event('input')); window.__row = " + PASSED_ROW + "; true")
        before = chrome.run(PASSED_CARD)
        site.next_snapshot()
        chrome.wait_for(f"!!window.__row && !!{PASSED_ROW} && {PASSED_ROW} !== window.__row",
                        "the driver tab re-rendered by a poll")
        after = chrome.run(PASSED_CARD)
        scroll = chrome.run(SCROLL)
    assert scroll == {"page": 0, "wider": []}
    for page in (before, after):
        assert page["home"] and page["card"], page
        assert page["tiles"] == ["answer", "close"]
        assert page["focused"] and page["words"] == "Not needed."
    if width == 390:
        assert after["card"][3] <= after["passed"][1], (after["card"], after["passed"])
    else:
        assert after["card"][0] >= after["passed"][2], (after["card"], after["passed"])


WORDS_ROWS = {"301": ("unsat", "change-criterion"), "302": ("question", "answer")}


def _words_rows(snapshot: dict) -> dict:
    template = snapshot["tickets"][0]
    snapshot["tickets"] = snapshot["tickets"] + [dict(
        template, repo="acme/app", ticket_id=ticket_id, state="waiting-max", title=f"ticket {ticket_id}",
        state_age_seconds=9000, wait={"why": why, "comment_id": "C1", "detail": None}, actions=[action, "close"])
        for ticket_id, (why, action) in WORDS_ROWS.items()]
    return snapshot


@pytest.mark.parametrize("width", [390, 640, 1080])
def test_each_words_ask_in_the_note_bar_fits_the_card(tmp_path: Path, width: int) -> None:
    with _chrome(tmp_path, width=width, snapshot=_words_rows(_snapshot(tmp_path)),
                 handler=_bulk_site(201)) as (chrome, site):
        _open(chrome, site, "inbox.html")
        seen = {}
        for ticket_id, (_, action) in WORDS_ROWS.items():
            row = f"document.querySelector('#in-list li[data-key=\"acme/app#{ticket_id}\"]')"
            tile = f"document.querySelector('#in-card button.in-opt[data-act=\"{action}\"]')"
            chrome.wait_for(f"!!{row}", f"row {ticket_id} listed")
            chrome.run(f"{row}.click(); true")
            chrome.wait_for(f"!!{tile}", f"the {action} tile drew once signed in")
            chrome.run(f"{tile}.click(); true")
            chrome.wait_for("document.activeElement === document.querySelector('#in-card input[data-note=\"bar\"]')",
                            f"the blank {action} focused the note bar")
            seen[action] = (chrome.run("document.querySelector('#in-card .in-note-lab').textContent"),
                            chrome.run(SCROLL))
    for action, (ask, scroll) in seen.items():
        assert ask == inbox.OPTIONS[action].ask, action
        assert scroll == {"page": 0, "wider": []}, (action, scroll)


def _accounts_handler(*, signed_in: bool = True, policy: str | None = None,
                      post_status: int = 202, post_body: dict | None = None,
                      posted: list[dict] | None = None):
    counter = [0]

    class AccountsHandler(QuietHandler):
        def end_headers(self) -> None:
            if policy is not None:
                self.send_header("Content-Security-Policy", policy)
            super().end_headers()

        def _json(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path.startswith("/api/session"):
                if signed_in:
                    self._json(200, {"signed_in": True, "login": "maxharris1", "csrf": "csrf-tok"})
                else:
                    self._json(200, {"signed_in": False})
            else:
                super().do_GET()

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/api/settings":
                if posted is not None:
                    posted.append(json.loads(raw.decode("utf-8")))
                if post_body is not None:
                    self._json(post_status, post_body)
                else:
                    counter[0] += 1
                    self._json(post_status, {"id": f"req-{counter[0]}"})
            else:
                self._json(404, {"error": "not-found"})

    return AccountsHandler


ACCOUNTS_LAYOUT = r"""
(() => {
  const rect = n => {
    const r = n.getBoundingClientRect();
    return {left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height};
  };
  const routing = document.getElementById('routing');
  const roles = routing.querySelector('.mc-a-rt-roles');
  const detail = routing.querySelector('.mc-a-rt-detail');
  const kids = [...detail.children];
  const applyIdx = kids.findIndex(n => n.classList.contains('mc-a-rt-foot') && !n.classList.contains('mc-a-rt-report'));
  const actionsIdx = kids.findIndex(n => n.classList.contains('mc-a-rt-actions'));
  const reportIdx = kids.findIndex(n => n.classList.contains('mc-a-rt-report'));
  const barSm = routing.querySelector('.mc-a-rt-bar-sm');
  const barLg = routing.querySelector('.mc-a-rt-bar-lg');
  const h2 = routing.querySelector('h2');
  const h2Title = h2.querySelector(':scope > span:first-child');
  const h2Count = h2.querySelector(':scope > .count');
  const saveBtn = routing.querySelector('.mc-a-rt-actions button[data-op="save"]');
  const saveStyle = saveBtn ? getComputedStyle(saveBtn) : null;
  const leanSelects = [...routing.querySelectorAll('select[data-field=lean]')].map(sel => ({
    harness: sel.getAttribute('data-harness'),
    text: sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : '',
    scrollWidth: sel.scrollWidth,
    clientWidth: sel.clientWidth,
  }));
  const controls = [...routing.querySelectorAll('button, select')].filter(n => n.checkVisibility()).map(n => {
    const r = n.getBoundingClientRect();
    return {
      tag: n.tagName,
      op: n.getAttribute('data-op') || n.getAttribute('data-role') || n.getAttribute('data-step') || n.getAttribute('data-field') || '',
      left: r.left,
      right: r.right,
      height: r.height,
    };
  });
  return {
    role: detail.getAttribute('data-detail-role'),
    routing: rect(routing),
    roles: rect(roles),
    detail: rect(detail),
    h2Title: h2Title ? rect(h2Title) : null,
    h2Count: h2Count ? rect(h2Count) : null,
    barSmHeight: barSm ? Math.round(barSm.getBoundingClientRect().height) : null,
    barLgHeight: barLg ? Math.round(barLg.getBoundingClientRect().height) : null,
    applyIdx,
    actionsIdx,
    reportIdx,
    actionsCount: routing.querySelectorAll('.mc-a-rt-actions').length,
    selectCount: routing.querySelectorAll('select').length,
    stepBtnCount: routing.querySelectorAll('.mc-a-rt-btn').length,
    leanSelects,
    save: saveBtn ? {
      disabled: saveBtn.disabled,
      borderTopColor: saveStyle.borderTopColor,
      color: saveStyle.color,
    } : null,
    outText: (routing.querySelector('.mc-a-rt-actions .re-out') || {textContent: ''}).textContent,
    overflows: {
      doc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      routing: routing.scrollWidth - routing.clientWidth,
      detail: detail.scrollWidth - detail.clientWidth,
    },
    controls,
    orderedControls: [...routing.querySelectorAll('select[data-field=model], select[data-field=effort], button[data-move]')]
      .map(n => ({
        role: n.dataset.role,
        harness: n.dataset.harness,
        field: n.dataset.field || n.dataset.move,
        label: n.getAttribute('aria-label'),
        value: n.value,
        disabled: n.disabled,
        left: n.getBoundingClientRect().left,
        right: n.getBoundingClientRect().right,
      })),
  };
})()
"""


def _select_role(chrome: _Chrome, role: str) -> None:
    chrome.run(f"document.querySelector('#routing button[data-role=\"{role}\"]').click(); true")
    chrome.wait_for(
        f"document.querySelector('#routing .mc-a-rt-detail')?.getAttribute('data-detail-role') === '{role}'",
        f"routing switched to {role}",
    )


def _accounts_snapshot(tmp_path: Path, **kwargs) -> dict:
    snap = accounts_test._routing_snapshot(_snapshot(tmp_path), **kwargs)
    if snap["routing_editor"].get("version") is not None and not snap["routing_editor"].get("saved_by"):
        snap["routing_editor"]["saved_by"] = "maxharris1"
    for role in snap["routing"]["roles"]:
        for cand in role["candidates"]:
            cand.setdefault("effective", {
                "model": cand["model"], "model_source": "routing.yml",
                "effort": cand["effort"], "effort_source": "routing.yml",
                "applied": True, "replaced": {},
            })
        if role["launch"] != "dispatcher" and "runners" not in role and "runs" not in role:
            first = role["candidates"][0] if role["candidates"] else {"model": None, "effort": None}
            role["runs"] = {
                "model": first["model"], "model_source": "waiter",
                "effort": first["effort"], "effort_source": "waiter",
            }
    editor = snap["routing_editor"]
    editor.update(pools={}, catalog={}, name=None)
    for role in snap["routing"]["roles"]:
        for cand in role["candidates"]:
            catalog = editor["catalog"].setdefault(cand["harness"], [])
            if not any(entry["model"] == cand["model"] for entry in catalog):
                catalog.append({"model": cand["model"], "efforts": list(EFFORTS)})
    return snap


def _assert_ordered_controls(state: dict, role: str, harnesses: list[str]) -> None:
    controls = state["orderedControls"]
    assert len(controls) == 4 * len(harnesses), controls
    found = {(ctl["harness"], ctl["field"]): ctl for ctl in controls}
    for i, harness in enumerate(harnesses):
        for field in ("model", "effort", "up", "down"):
            ctl = found[harness, field]
            assert ctl["role"] == role, ctl
            assert all(word in ctl["label"].lower() for word in (role, harness, field)), ctl
            assert ctl["disabled"] == ((field == "up" and i == 0) or
                                       (field == "down" and i == len(harnesses) - 1)), ctl
            assert state["detail"]["left"] <= ctl["left"] < ctl["right"] <= state["detail"]["right"], ctl


def test_accounts_strips_hold_still_across_role_switches_under_reduced_motion(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    with _chrome(tmp_path, reduced=True, snapshot=snapshot) as (chrome, site):
        _open(chrome, site, "accounts.html")
        frames_build = chrome.run(FRAMES)
        _select_role(chrome, "review")
        frames_review = chrome.run(FRAMES)
        _select_role(chrome, "plan")
        frames_plan = chrome.run(FRAMES)
        time.sleep(0.3)
        _rerendered(chrome, site, "accounts.html")
        time.sleep(0.3)
        frames_after = chrome.run(FRAMES)
    assert set(frames_build) == {"caret", "band"}
    assert all(strip["lit"] for strip in frames_build.values()), frames_build
    assert frames_review == frames_build
    assert frames_plan == frames_build
    assert frames_after == frames_build


def test_accounts_routing_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    snapshot = _accounts_snapshot(tmp_path)
    (tmp_path / "out").mkdir()
    (tmp_path / "in").mkdir()

    with _chrome(tmp_path / "out", snapshot=dict(snapshot), handler=_accounts_handler(signed_in=False)) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "accounts.html")
        chrome.run("fetch('/api/session').then(() => new Promise(r => setTimeout(r, 50)))")
        out_layout = chrome.run(ACCOUNTS_LAYOUT)
        out_scroll = chrome.run(SCROLL)
        _select_role(chrome, "plan")
        out_plan = chrome.run(ACCOUNTS_LAYOUT)
    assert out_plan["actionsCount"] == 0 and out_plan["orderedControls"] == []
    assert out_scroll == {"page": 0, "wider": []}
    assert out_layout["actionsCount"] == 0 and out_layout["selectCount"] == 0 and out_layout["stepBtnCount"] == 0
    assert out_layout["roles"]["width"] <= 460
    assert abs((out_layout["detail"]["left"] - out_layout["roles"]["right"]) - 16) <= 1, out_layout
    assert out_layout["barSmHeight"] == 6 and out_layout["barLgHeight"] == 30

    with _chrome(tmp_path / "in", snapshot=dict(snapshot), handler=_accounts_handler(signed_in=True)) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "accounts.html")
        chrome.wait_for("!!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"save\"]')",
                        "signed-in routing controls")
        build = chrome.run(ACCOUNTS_LAYOUT)
        build_scroll = chrome.run(SCROLL)

        chrome.run("document.querySelector('#routing button[data-harness=\"codex\"][data-step=\"5\"]').click(); true")
        chrome.wait_for("!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"save\"]').disabled",
                        "save button enabled")
        build_dirty = chrome.run(ACCOUNTS_LAYOUT)
        build_dirty_scroll = chrome.run(SCROLL)

        _select_role(chrome, "review")
        review = chrome.run(ACCOUNTS_LAYOUT)
        review_scroll = chrome.run(SCROLL)

        _select_role(chrome, "plan")
        plan = chrome.run(ACCOUNTS_LAYOUT)
        plan_scroll = chrome.run(SCROLL)

    for state_name, state, scroll in (
        ("build", build, build_scroll),
        ("build_dirty", build_dirty, build_dirty_scroll),
        ("review", review, review_scroll),
        ("plan", plan, plan_scroll),
    ):
        assert scroll == {"page": 0, "wider": []}, (state_name, scroll)
        assert state["roles"]["width"] <= 460, (state_name, state["roles"])
        assert abs((state["detail"]["left"] - state["roles"]["right"]) - 16) <= 1, (state_name, state)
        assert state["barSmHeight"] == 6 and state["barLgHeight"] == 30, (state_name, state)

    for state in (build, build_dirty, review, plan):
        assert state["actionsCount"] == 1
        assert state["applyIdx"] >= 0
        assert state["actionsIdx"] == state["applyIdx"] + 1
        assert state["reportIdx"] == state["actionsIdx"] + 1

    _assert_ordered_controls(plan, "plan", ["gemini", "claude", "codex"])
    hard_select = next(s for s in build["leanSelects"] if s["text"] == "hard tickets")
    assert hard_select["scrollWidth"] <= hard_select["clientWidth"], hard_select
    assert build_dirty["save"] == {
        "disabled": False,
        "borderTopColor": "rgb(158, 206, 106)",
        "color": "rgb(158, 206, 106)",
    }, build_dirty["save"]


def test_accounts_routing_stacks_and_wraps_long_rows_at_390(tmp_path: Path) -> None:
    long_model = "claude-opus-5-5-" + "unbrokenmodelidentifier" * 3
    long_error = "refused-long-unbroken-reason-" + "x" * 70
    snapshot = _accounts_snapshot(
        tmp_path,
        roles=[
            {"role": "build", "source": "roles", "launch": "dispatcher", "candidates": [
                accounts_test._cand("claude", long_model, "medium", "high", 1),
                accounts_test._cand("gemini", "gem-" + long_model, "high", "high", 2),
                accounts_test._cand("codex", "cdx-" + long_model, "low", "medium", 3),
            ]},
            {"role": "review", "source": "roles", "launch": "dispatcher", "candidates": [
                accounts_test._cand("claude", long_model, "high", "high", 1),
                accounts_test._cand("codex", "cdx-" + long_model, "medium", "high", 2),
            ]},
            {"role": "plan", "source": "roles", "launch": "dispatcher", "candidates": [
                accounts_test._cand("gemini", "gem-" + long_model, "medium", "high", 1),
                accounts_test._cand("claude", long_model, "low", "high", 2),
            ]},
            {"role": "orchestrate", "source": "roles", "launch": "waiter-orchestrator.yml", "candidates": [
                accounts_test._cand("codex", "cdx-" + long_model, "medium", "high", 1),
            ]},
            {"role": "qa", "source": "roles", "launch": "factory.md", "candidates": [
                accounts_test._cand("cursor", "cur-" + long_model, "low", "high", 1),
            ]},
        ],
        editor_rows=[
            {"harness": "claude", "difficulty": "hard",
             "build": accounts_test._seat(long_model, share=60),
             "review": accounts_test._seat(long_model, share=70)},
            {"harness": "gemini", "difficulty": "easy",
             "build": accounts_test._seat("gem-" + long_model, share=40),
             "review": accounts_test._seat(None, listed=False, on=False)},
            {"harness": "codex", "difficulty": "any",
             "build": accounts_test._seat("cdx-" + long_model, share=0),
             "review": accounts_test._seat("cdx-" + long_model, share=30)},
        ],
    )
    handler = _accounts_handler(signed_in=True, post_status=400, post_body={"error": long_error})
    checked = []
    with _chrome(tmp_path, width=390, snapshot=snapshot, handler=handler) as (chrome, site):
        _open(chrome, site, "accounts.html")
        chrome.wait_for("!!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"save\"]')",
                        "signed-in routing controls at 390")
        for role in ("build", "review", "plan", "orchestrate", "qa"):
            if role != "build":
                _select_role(chrome, role)
            checked.append((role, chrome.run(ACCOUNTS_LAYOUT), chrome.run(SCROLL)))

        _select_role(chrome, "build")
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=\"reset\"]').click(); true")
        chrome.wait_for("!!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"confirm-reset\"]')",
                        "reset confirmation opened")
        checked.append(("confirm", chrome.run(ACCOUNTS_LAYOUT), chrome.run(SCROLL)))

        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=\"cancel-reset\"]').click(); true")
        chrome.run("document.querySelector('#routing button[data-harness=\"codex\"][data-step=\"5\"]').click(); true")
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=\"save\"]').click(); true")
        chrome.wait_for(
            f"(document.querySelector('#routing .mc-a-rt-actions .re-out')?.textContent || '').includes('{long_error}')",
            "long refusal status rendered",
        )
        checked.append(("error", chrome.run(ACCOUNTS_LAYOUT), chrome.run(SCROLL)))

    for label, state, scroll in checked:
        assert scroll == {"page": 0, "wider": []}, (label, scroll)
        assert state["overflows"] == {"doc": 0, "routing": 0, "detail": 0}, (label, state["overflows"])
        assert state["roles"]["bottom"] <= state["detail"]["top"] + 0.5, (label, state["roles"], state["detail"])
        title, count, panel = state["h2Title"], state["h2Count"], state["routing"]
        assert title and count, (label, title, count)
        assert panel["left"] - 0.5 <= title["left"] and title["right"] <= panel["right"] + 0.5, (label, title, panel)
        assert panel["left"] - 0.5 <= count["left"] and count["right"] <= panel["right"] + 0.5, (label, count, panel)
        no_overlap = (title["right"] <= count["left"] + 0.5) or (title["bottom"] <= count["top"] + 0.5)
        assert no_overlap, (label, title, count)
        assert state["controls"], label
        for ctl in state["controls"]:
            assert 0 <= ctl["left"] < ctl["right"] <= 390 + 0.5 and ctl["height"] > 0, (label, ctl)

    by_label = {label: state for label, state, _ in checked}
    for role, harnesses in (("plan", ["gemini", "claude"]), ("orchestrate", ["codex"]), ("qa", ["cursor"])):
        _assert_ordered_controls(by_label[role], role, harnesses)
        models = [ctl["value"] for ctl in by_label[role]["orderedControls"] if ctl["field"] == "model"]
        assert len(models) == len(harnesses) and all(long_model in model for model in models)
    confirm_ops = {ctl["op"] for ctl in by_label["confirm"]["controls"]}
    assert {"save", "discard", "reset", "confirm-reset", "cancel-reset"} <= confirm_ops
    assert long_error in by_label["error"]["outText"]


def test_accounts_scorecard_wraps_before_and_after_refresh_at_390(tmp_path: Path) -> None:
    model = "retired" * 35
    row = dict(accounts_test.SCORE_ROWS[0], model=model)
    snapshot = _snapshot(tmp_path)
    bundle = dict(accounts_test._bundle({}), model_scorecard=[row])
    snapshot["evals"] = bundle
    layout = """(() => {
      const panel = document.getElementById('mc-a-scorecard');
      const cells = Array.from(panel.querySelector('dl').children);
      const model = cells[2].querySelector('dd');
      const range = document.createRange();
      range.selectNodeContents(model);
      return {
        width: innerWidth, overflow: panel.scrollWidth - panel.clientWidth,
        lines: range.getClientRects().length, model: model.textContent, cost: cells.at(-1).textContent,
        paired: cells.every(cell => {
          const [label, value] = Array.from(cell.children, node => node.getBoundingClientRect());
          return label.width > 0 && value.width > 0 && label.left >= 0 && label.right <= value.left &&
            label.top === value.top && value.right <= innerWidth;
        })
      };
    })()"""
    with _chrome(tmp_path, width=390, snapshot=snapshot) as (chrome, site):
        site.snapshot.pop("evals")
        site.publish()
        _open(chrome, site, "accounts.html")
        initial = chrome.run(layout)
        row["shadow_usd_per_ticket"] = 1.25
        epoch = site.snapshot["generated_at_epoch"] + 1
        (site.root / "evals.json").write_text(evals_json(bundle, epoch), encoding="utf-8")
        site.next_snapshot()
        chrome.wait_for("document.querySelector('#mc-a-scorecard dl').textContent.includes('$1.25')",
                        "the new weekly cost arrived")
        updated = chrome.run(layout)
    for observed, cost in [(initial, "$0.13"), (updated, "$1.25")]:
        assert observed["width"] == 390 and observed["overflow"] == 0
        assert observed["paired"] and observed["lines"] > 1 and observed["model"] == model
        assert observed["cost"] == "shadow $/ticket" + cost


def test_accounts_runs_under_the_dashboard_csp(tmp_path: Path) -> None:
    policy = _load_server().SECURITY_HEADERS["Content-Security-Policy"]
    snapshot = _accounts_snapshot(tmp_path)
    editor = snapshot["routing_editor"]
    editor["name"] = "browser-mix"
    snapshot["mix"]["name"] = "browser-mix"
    editor["catalog"]["codex"].append({"model": "cdx-new-plan", "efforts": list(EFFORTS)})
    roles = snapshot["routing"]["roles"]
    for role in roles:
        if role["role"].split(":")[0] == "build":
            role["candidates"] = [cand for cand in role["candidates"] if cand["harness"] != "cursor"]
    roles[:] = [role for role in roles if role["candidates"]]
    next(row for row in editor["rows"] if row["harness"] == "cursor")["build"] = accounts_test._seat(
        None, listed=False, on=False)
    qa_pool = [
        {"harness": "cursor", "model": "cur-qa", "effort": "high"},
        {"harness": "claude", "model": "cla-qa", "effort": "medium"},
    ]
    editor["pools"]["qa"] = qa_pool
    plan_pool = [
        {"harness": "codex", "model": "cdx-new-plan", "effort": "max"},
        {"harness": "gemini", "model": "gem-plan", "effort": "medium"},
        {"harness": "claude", "model": "cla-plan", "effort": "low"},
        {"harness": "cursor", "model": "cur-perf", "effort": "low"},
    ]
    posted: list[dict] = []
    handler = _accounts_handler(signed_in=True, policy=policy, posted=posted)

    with _chrome(tmp_path, snapshot=snapshot, handler=handler) as (chrome, site):
        chrome.send("Page.enable", chrome.session)
        chrome.send("Page.addScriptToEvaluateOnNewDocument", chrome.session, source=CSP_LOG + "\n" + ERRORS)
        _open(chrome, site, "accounts.html")
        chrome.wait_for("!!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"save\"]')",
                        "signed-in routing controls under CSP")

        review_model = '#routing select[data-role=review][data-harness=claude][data-field=model]'
        review_effort = '#routing select[data-role=review][data-harness=claude][data-field=effort]'
        review_pool = [
            {"harness": "claude", "model": "cla-plan", "effort": "max"},
            {"harness": "codex", "model": "cdx-rev", "effort": "medium"},
        ]

        def edit_review() -> None:
            _select_role(chrome, "review")
            for selector, value in ((review_model, "cla-plan"), (review_effort, "max")):
                chrome.run(
                    f"(() => {{ const sel = document.querySelector('{selector}');"
                    f" sel.value = '{value}'; sel.dispatchEvent(new Event('change', {{bubbles: true}}));"
                    " return true; })()"
                )
            assert chrome.run(f"document.querySelector('{review_model}').value") == "cla-plan"
            assert chrome.run(f"document.querySelector('{review_effort}').value") == "max"
            assert chrome.run("!!document.querySelector('#routing button[data-role=review][data-harness=claude][data-step=\"5\"]')")

        edit_review()
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=discard]').click(); true")
        assert chrome.run(f"document.querySelector('{review_model}').value") == "cla-rev"
        assert chrome.run(f"document.querySelector('{review_effort}').value") == "high"
        _select_role(chrome, "plan")
        plan_summary = '#routing button[data-role=plan] .mc-a-rt-rs'
        model = '#routing select[data-role=plan][data-harness=codex][data-field=model]'
        effort = '#routing select[data-role=plan][data-harness=codex][data-field=effort]'
        move = '#routing button[data-role=plan][data-harness=codex][data-move=up]'
        save = '#routing .mc-a-rt-actions button[data-op=save]'
        add_cursor = '#routing button[data-role=plan][data-add=cursor]'

        def edit_plan() -> None:
            for selector, value in ((model, "cdx-new-plan"), (effort, "max")):
                chrome.run(
                    f"(() => {{ const sel = document.querySelector('{selector}');"
                    f" sel.value = '{value}'; sel.dispatchEvent(new Event('change', {{bubbles: true}}));"
                    " return true; })()"
                )
            chrome.run(f"document.querySelector('{move}').click(); true")
            chrome.run(f"document.querySelector('{move}').click(); true")
            assert chrome.run(f"document.querySelector('{plan_summary}').textContent") == "gemini 100"
            assert chrome.run("document.querySelector('#routing .mc-a-rt-bar-lg').textContent") == "gem-plan · 100"
            _assert_ordered_controls(chrome.run(ACCOUNTS_LAYOUT), "plan", ["codex", "gemini", "claude"])
            assert chrome.run(f"document.querySelector('{model}').value") == "cdx-new-plan"
            assert chrome.run(f"document.querySelector('{effort}').value") == "max"
            assert chrome.run(f"!document.querySelector('{save}').disabled")

        _assert_ordered_controls(chrome.run(ACCOUNTS_LAYOUT), "plan", ["gemini", "claude", "codex"])
        edit_plan()
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=discard]').click(); true")
        assert chrome.run(f"document.querySelector('{plan_summary}').textContent") == "gemini 100"
        assert chrome.run(f"document.querySelector('{model}').value") == "cdx-plan"
        assert chrome.run(f"document.querySelector('{effort}').value") == "medium"
        assert chrome.run(f"document.querySelector('{save}').disabled")
        chrome.run(f"document.querySelector('{add_cursor}').click(); true")
        assert chrome.run(f"document.querySelector('{plan_summary}').textContent") == "gemini 100"
        assert chrome.run("document.activeElement.getAttribute('aria-label')") == "cursor plan model"
        _assert_ordered_controls(chrome.run(ACCOUNTS_LAYOUT), "plan", ["gemini", "claude", "codex", "cursor"])
        assert chrome.run("document.querySelector('#routing .mc-a-rt-add-none').textContent") == "No more harnesses to add."
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=discard]').click(); true")
        assert chrome.run(f"document.querySelector('{plan_summary}').textContent") == "gemini 100"
        assert chrome.run(f"!document.querySelector('{add_cursor}').disabled")
        _select_role(chrome, "build")

        chrome.run(
            "(() => {"
            " const sel = document.querySelector('#routing select[data-field=\"lean\"][data-harness=\"claude\"]');"
            " sel.value = 'easy';"
            " sel.dispatchEvent(new Event('change', {bubbles: true}));"
            " return true;"
            "})()"
        )
        chrome.wait_for("!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"save\"]').disabled",
                        "save enabled after lean edit")
        chrome.run("document.querySelector('#routing button[data-harness=\"codex\"][data-step=\"5\"]').click(); true")
        chrome.run("document.querySelector('#routing button[data-harness=\"codex\"][data-step=\"-5\"]').click(); true")
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=\"discard\"]').click(); true")
        chrome.wait_for(
            "document.querySelector('#routing .mc-a-rt-actions button[data-op=\"save\"]').disabled && "
            "document.querySelector('#routing select[data-field=\"lean\"][data-harness=\"claude\"]').value === 'hard'",
            "discard restored saved mix",
        )
        build_model = '#routing select[data-role=build][data-harness=claude][data-field=model]'
        build_effort = '#routing select[data-role=build][data-harness=claude][data-field=effort]'
        build_pool = [
            {"harness": "gemini", "model": "gem-alpha", "effort": "medium"},
            {"harness": "claude", "model": "cla-rev", "effort": "max"},
            {"harness": "codex", "model": "cdx-bug", "effort": "low"},
        ]
        build_cursor = {"harness": "cursor", "model": "cur-perf", "effort": "low"}

        def edit_build() -> None:
            for selector, value in ((build_model, "cla-rev"), (build_effort, "max")):
                chrome.run(
                    f"(() => {{ const sel = document.querySelector('{selector}');"
                    f" sel.value = '{value}'; sel.dispatchEvent(new Event('change', {{bubbles: true}}));"
                    " return true; })()"
                )
            assert chrome.run(f"document.querySelector('{build_model}').value") == "cla-rev"
            assert chrome.run(f"document.querySelector('{build_effort}').value") == "max"
            assert chrome.run("!!document.querySelector('#routing select[data-field=lean][data-harness=claude]')")
            assert chrome.run(f"!document.querySelector('{save}').disabled")

        edit_build()
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=discard]').click(); true")
        assert chrome.run(f"document.querySelector('{build_model}').value") == "cla-alpha"
        assert chrome.run(f"document.querySelector('{build_effort}').value") == "low"
        assert chrome.run(f"document.querySelector('{save}').disabled")

        chrome.run("document.querySelector('#routing button[data-harness=\"codex\"][data-step=\"5\"]').click(); true")
        edit_build()
        edit_review()
        chrome.run("document.querySelector('#routing button[data-role=review][data-add=cursor]').click(); true")
        assert chrome.run("document.querySelector('#routing .mc-a-rt-row[data-harness=cursor] input[data-field=share]').value") == "0"
        assert chrome.run("document.activeElement.getAttribute('aria-label')") == "cursor review model"
        _select_role(chrome, "build")
        chrome.run("document.querySelector('#routing button[data-role=build][data-add=cursor]').click(); true")
        assert chrome.run("document.querySelector('#routing .mc-a-rt-row[data-harness=cursor] input[data-field=share]').value") == "0"
        chrome.run("document.querySelector('#routing button[aria-label=\"5 more in 100 for cursor build\"]').click(); true")
        chrome.run(
            "(() => { const sel = document.querySelector('#routing select[aria-label=\"cursor build lean\"]');"
            " sel.value = 'hard'; sel.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
        )
        assert chrome.run("document.querySelector('#routing .mc-a-rt-row[data-harness=cursor] input[data-field=share]').value") == "5"
        _select_role(chrome, "plan")
        edit_plan()
        chrome.run(f"document.querySelector('{add_cursor}').click(); true")
        chrome.run(f"document.querySelector('{save}').click(); true")
        chrome.wait_for(
            "(document.querySelector('#routing .mc-a-rt-actions .re-out')?.textContent || '').includes('queued')",
            "save queued under CSP",
        )

        site.snapshot["mix"] = {"version": 8, "name": "browser-mix", "saved_at": 1765000300}
        site.snapshot["routing_editor"]["version"] = 8
        site.snapshot["routing_editor"]["pools"]["plan"] = plan_pool
        plan = next(role for role in site.snapshot["routing"]["roles"] if role["role"] == "plan")
        default_plan = plan["candidates"]
        plan["candidates"] = [
            accounts_test._cand(cand["harness"], cand["model"], cand["effort"], rank=i)
            for i, cand in enumerate(plan_pool, 1)
        ]
        for row in site.snapshot["routing_editor"]["rows"]:
            if row["harness"] == "claude":
                row["build"]["share"] = 50
            elif row["harness"] == "codex":
                row["build"]["share"] = 5
        site.snapshot["settings"] = {
            **site.snapshot.get("settings", {}),
            "results": [{
                "id": "req-1", "target": "routing", "op": "save", "result": "applied",
                "previous": "v7", "new": "v8", "error": None, "at": 1765000300,
            }],
        }
        site.next_snapshot()
        chrome.wait_for(
            "document.querySelector('#routing .mc-a-rt-actions .re-out')?.textContent === 'applied: saved version 8' && "
            "!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"reset\"]').disabled",
            "applied snapshot reconciled",
        )

        assert chrome.run(f"document.querySelector('{plan_summary}').textContent") == "codex 100"
        assert chrome.run(f"document.querySelector('{model}').value") == "cdx-new-plan"
        assert chrome.run(f"document.querySelector('{effort}').value") == "max"
        assert chrome.run(f"document.querySelector('{save}').disabled")
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=\"reset\"]').click(); true")
        chrome.wait_for("!!document.querySelector('#routing .mc-a-rt-actions button[data-op=\"confirm-reset\"]')",
                        "confirm reset shown")
        chrome.run("document.querySelector('#routing .mc-a-rt-actions button[data-op=\"confirm-reset\"]').click(); true")
        chrome.wait_for(
            "(document.querySelector('#routing .mc-a-rt-actions .re-out')?.textContent || '').includes('queued')",
            "reset queued under CSP",
        )
        site.snapshot["mix"] = {"version": None, "name": None, "saved_at": 1765000400}
        editor.update(version=None, name=None, pools={})
        plan["candidates"] = default_plan
        for row in editor["rows"]:
            if row["harness"] == "claude":
                row["build"]["share"] = 60
            elif row["harness"] == "codex":
                row["build"]["share"] = 0
        site.snapshot["settings"]["results"].append({
            "id": "req-2", "target": "routing", "op": "reset", "result": "applied",
            "previous": "v8", "new": "defaults", "error": None, "at": 1765000400,
        })
        site.next_snapshot()
        chrome.wait_for(
            "document.querySelector('#routing .mc-a-rt-actions .re-out')?.textContent === 'applied: tracked defaults' && "
            "document.querySelector('#routing .mc-a-rt-actions button[data-op=reset]').disabled",
            "reset snapshot reconciled",
        )
        assert chrome.run(f"document.querySelector('{plan_summary}').textContent") == "gemini 100"
        assert chrome.run(f"document.querySelector('{model}').value") == "cdx-plan"
        assert chrome.run(f"document.querySelector('{effort}').value") == "medium"

        _rerendered(chrome, site, "accounts.html")
        seen = chrome.run("fetch(location.href).then(r => ({policy: r.headers.get('content-security-policy'),"
                          " csp: window.__csp, errors: window.__errors, origin: location.origin,"
                          " urls: performance.getEntriesByType('resource').map(e => e.name)}))")

    assert seen["policy"] == policy and seen["csp"] == [] and seen["errors"] == [], seen
    assert seen["urls"] and all(url.startswith(seen["origin"] + "/") for url in seen["urls"]), seen
    assert posted == [
        {"target": "routing", "op": "save", "expect": 7, "name": "browser-mix",
         "pools": {"build": [*build_pool, build_cursor], "plan": plan_pool, "qa": qa_pool,
                   "review": [*review_pool, {"harness": "cursor", "model": "cur-perf", "effort": "medium"}]},
         "value": {
             "claude": {"difficulty": "hard", "build": 50, "review": 70, "plan": 0},
             "gemini": {"difficulty": "easy", "build": 40, "plan": 100},
             "codex": {"difficulty": "any", "build": 5, "review": 30, "plan": 0},
             "cursor": {"difficulty": "hard", "build": 5, "review": 0, "plan": 0},
         }},
        {"target": "routing", "op": "reset", "expect": 8},
    ], posted


ACCOUNTS_SQUARES = r"""
(() => Object.fromEntries(
  [...document.querySelectorAll('#mc-accounts .mc-a-dv')].map(dv => {
    const sq = dv.querySelector('.mc-a-sq');
    const st = getComputedStyle(sq);
    return [dv.getAttribute('data-state'), {
      bg: st.backgroundColor,
      borderWidth: st.borderTopWidth,
      borderStyle: st.borderTopStyle,
      borderColor: st.borderTopColor,
      width: Math.round(sq.getBoundingClientRect().width),
      height: Math.round(sq.getBoundingClientRect().height),
    }];
  })
))()
"""


@pytest.mark.parametrize("width", [1440, 390])
def test_accounts_rows_have_no_horizontal_scroll_and_distinguish_square_states(tmp_path: Path, width: int) -> None:
    overlay = json.loads(ACCOUNTS_PACK.read_text(encoding="utf-8"))
    overlay["accounts"].append({
        **overlay["accounts"][0],
        "id": "claude-interdepartmentalnotificationdeliveryconfiguration",
        "read_only": "default",
    })
    with _chrome(tmp_path, width=width, overlay=overlay) as (chrome, site):
        _open(chrome, site, "accounts.html")
        scroll = chrome.run(SCROLL)
        squares = chrome.run(ACCOUNTS_SQUARES)
    assert scroll == {"page": 0, "wider": []}
    assert set(squares) == {"ok", "mismatch", "signed-out", "unreachable", "unchecked", "absent"}, squares
    assert all(s["width"] == 8 and s["height"] == 8 for s in squares.values()), squares
    assert squares["signed-out"]["bg"] == squares["unreachable"]["bg"]
    assert len({squares[k]["bg"] for k in ("ok", "mismatch", "signed-out", "unchecked", "absent")}) == 5, squares
    assert squares["absent"]["bg"] == "rgba(0, 0, 0, 0)"
    assert squares["absent"]["borderStyle"] == "solid" and squares["absent"]["borderWidth"] == "1px"


ACCOUNTS_ADD_LAYOUT = r"""
(() => {
  const box = n => {
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
  };
  const visible = n => !n.closest('[hidden]') && n.checkVisibility();
  const card = document.querySelector('#mc-accounts .mc-a-add');
  return {
    panels: ['.mc-m-head', '#mc-accounts', '#routing', '#rules'].map(s => box(document.querySelector(s))),
    head: ['.mc-m-title', '.mc-m-sub'].map(s => box(document.querySelector(s))),
    card: box(card),
    rows: [...document.querySelectorAll('#mc-accounts .mc-a-row')].map(box),
    form: [...card.querySelectorAll('[data-field], button[data-op="add"]')].filter(visible).map(box),
    labels: [...card.querySelectorAll('label')].filter(visible).map(box),
    deviceNames: [...card.querySelectorAll('input[data-device]')].map(n => n.dataset.device),
  };
})()
"""


@pytest.mark.parametrize("width", [1440, 390])
def test_accounts_add_card_matches_artboard_and_wraps(tmp_path: Path, width: int) -> None:
    overlay = json.loads(ACCOUNTS_PACK.read_text(encoding="utf-8"))
    if width == 390:
        overlay["accounts"][0]["id"] = "claude-interdepartmentalnotificationdeliveryconfiguration"
        long_device = "remote-device-name-for-lossless-accounts-identity-check-len-aaa"
        overlay["slots"]["devices"].append({**overlay["slots"]["devices"][0], "name": long_device})
    with _chrome(tmp_path, width=width, overlay=overlay, handler=_accounts_handler()) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "accounts.html")
        chrome.wait_for("document.querySelector('#mc-accounts .mc-a-add [data-field=id]')?.disabled === false",
                        "signed-in Add an account card")
        chrome.run("document.querySelector('#mc-accounts .mc-a-add-toggle').click(); true")
        layout = chrome.run(ACCOUNTS_ADD_LAYOUT)
        scroll = chrome.run(SCROLL)

    panels, card, form = layout["panels"], layout["card"], layout["form"]
    edge = 24 if width == 1440 else 12
    assert scroll == {"page": 0, "wider": []}
    assert all(p[0] == edge and p[2] == width - edge for p in panels), panels
    assert all(above[3] < below[1] for above, below in zip(panels, panels[1:])), panels
    assert card[0] == panels[1][0] + 16 and card[2] == panels[1][2] - 16, layout
    assert layout["rows"][-1][3] < card[1] < card[3] < panels[1][3], layout
    assert len(form) == 4, layout
    assert all(card[0] <= b[0] < b[2] <= card[2] and card[1] <= b[1] < b[3] <= card[3]
               for b in form + layout["labels"]), layout
    if width == 1440:
        assert max(b[1] for b in layout["head"]) < min(b[3] for b in layout["head"]), layout
        assert max(b[1] for b in form) < min(b[3] for b in form), layout
    else:
        assert long_device in layout["deviceNames"], layout


def test_accounts_add_posts_the_checked_devices_after_poll(tmp_path: Path) -> None:
    overlay = json.loads(ACCOUNTS_PACK.read_text(encoding="utf-8"))
    posted: list[dict] = []
    with _chrome(tmp_path, width=390, overlay=overlay, handler=_accounts_handler(posted=posted)) as (chrome, site):
        _open(chrome, site, "accounts.html")
        chrome.wait_for("document.querySelector('.mc-a-add [data-field=id]')?.disabled === false",
                        "signed-in Add an account card")
        chrome.run("document.querySelector('.mc-a-add-toggle').click(); true")
        selected = chrome.run("""[...document.querySelectorAll('.mc-a-add input[data-device]')]
            .filter(n => n.checked).map(n => n.dataset.device)""")
        assert selected == ["pc", "mac", "box", "mini"]
        chrome.run("""(() => {
            const c = document.querySelector('.mc-a-add');
            c.querySelector('[data-field=id]').value = 'claude-team';
            c.querySelector('[data-field=max_jobs]').value = '3';
            c.querySelector('[data-device=mac]').click();
            c.querySelector('[data-field=id]').focus();
            return true;
        })()""")
        _rerendered(chrome, site, "accounts.html")
        assert chrome.run("document.activeElement === document.querySelector('.mc-a-add [data-field=id]')")
        chrome.run("document.querySelector('.mc-a-add button[data-op=add]').click(); true")
        chrome.wait_for("document.querySelector('.mc-a-add [role=status]').textContent.includes('Queued')",
                        "account add queued")
        assert posted == [{"target": "account", "op": "add", "account": "claude-team", "harness": "claude",
                           "max_jobs": 3, "signed_in_on": ["pc", "box", "mini"]}]
        site.snapshot["settings"] = {"results": [{"id": "req-1", "target": "account", "field": "add",
                                                   "account": "claude-team", "result": "applied"}]}
        _rerendered(chrome, site, "accounts.html")
        assert chrome.run("document.querySelector('.mc-a-add [role=status]').textContent") == "Saved"
        assert chrome.run(SCROLL) == {"page": 0, "wider": []}


ACCOUNTS_ROW_LAYOUT = r"""
(() => {
  const overlaps = (a, b) =>
    a.left < b.right - 0.5 && b.left < a.right - 0.5 &&
    a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
  const textRects = node => [...node.childNodes]
    .filter(n => n.nodeType === 3 && n.textContent.trim())
    .flatMap(n => {
      const range = document.createRange();
      range.selectNodeContents(n);
      return [...range.getClientRects()].filter(r => r.width > 0 && r.height > 0);
    });
  const pairsOverlap = (xs, ys) => xs.some(a => ys.some(b => overlaps(a, b)));
  return [...document.querySelectorAll('#mc-accounts .mc-a-row')].map(row => {
    const rowRect = row.getBoundingClientRect();
    const cells = [...row.children].filter(el => el.checkVisibility());
    const cellOverlaps = [];
    for (let i = 0; i < cells.length; i++) {
      for (let j = i + 1; j < cells.length; j++) {
        if (overlaps(cells[i].getBoundingClientRect(), cells[j].getBoundingClientRect())) {
          cellOverlaps.push([cells[i].className, cells[j].className]);
        }
      }
    }
    const left = row.querySelector('.mc-a-left');
    const win = row.querySelector('.mc-a-win');
    const dvs = [...row.querySelectorAll('.mc-a-dv')];
    const maxRight = el => Math.max(el.getBoundingClientRect().right, ...textRects(el).map(r => r.right));
    const overRow = [left, win, ...dvs]
      .filter(el => el && maxRight(el) > rowRect.right + 0.5)
      .map(el => el.className + ':' + Math.round(maxRight(el)) + '>' + Math.round(rowRect.right));
    const overViewport = [left, win, ...dvs]
      .filter(el => el && maxRight(el) > innerWidth + 0.5)
      .map(el => el.className + ':' + Math.round(maxRight(el)) + '>' + innerWidth);
    return {
      account: row.getAttribute('data-account'),
      leftText: left ? left.textContent : '',
      devices: dvs.map(d => d.getAttribute('data-device')),
      leftWinOverlap: left && win ? pairsOverlap(textRects(left), textRects(win)) : false,
      cellOverlaps,
      overRow,
      overViewport,
    };
  });
})()
"""


@pytest.mark.parametrize("width", [1440, 390])
def test_accounts_rate_limit_label_and_max_length_device_do_not_overlap_or_overflow(
    tmp_path: Path, width: int,
) -> None:
    overlay = json.loads(ACCOUNTS_PACK.read_text(encoding="utf-8"))
    limit_text = lane_limit.label(
        lane_limit.LaneLimit("claude-bot", "claude", "bot", 1796134800, 1796166600, "event")
    )
    long_device = "remote-device-name-for-lossless-accounts-identity-check-len-aaa"
    assert len(long_device) == 63
    overlay["usage"]["accounts"][0]["limit_label"] = limit_text
    overlay["slots"]["devices"].append({
        "name": long_device,
        "slot_max": 2,
        "held": 0,
        "enabled": True,
        "drain": False,
        "local": False,
        "placeholder": False,
        "harnesses": ["claude"],
        "probe": {
            "tried_at": 1796134740.0,
            "tried_age_seconds": 60,
            "answered": True,
            "answered_at": 1796134740.0,
            "error": None,
        },
        "local_overrides": [],
    })
    overlay["accounts"][0]["signed_in_on"].append({
        "device": long_device,
        "status": "ok",
        "auth_method": "oauth",
        "subscription_type": "max",
        "checked_at": 1796134740.0,
        "same_login_as": [],
        "command": None,
        "login": "claude-bot",
        "reading": "ok",
        "reading_age": 60,
        "reading_reason": None,
    })

    with _chrome(tmp_path, width=width, overlay=overlay) as (chrome, site):
        _open(chrome, site, "accounts.html")
        scroll = chrome.run(SCROLL)
        rows = chrome.run(ACCOUNTS_ROW_LAYOUT)

    assert scroll == {"page": 0, "wider": []}
    assert rows[0]["leftText"] == limit_text
    assert long_device in rows[0]["devices"]
    for row in rows:
        assert not row["leftWinOverlap"], row
        assert row["cellOverlaps"] == [], row
        assert row["overRow"] == [], row
        assert row["overViewport"] == [], row


REPORT = r"""
(() => {
  const box = n => {
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)];
  };
  const one = s => box(document.querySelector(s));
  return {
    tiles: [...document.querySelectorAll('#mc-rp-tiles .mc-rp-tile')].map(box),
    rows: [...document.querySelectorAll('.mc-rp > :not(.mc-rp-title)')].map(box),
    panels: ['#mc-rp-tiles', '#mc-rp-readiness', '#mc-rp-outcomes', '.mc-rp-rounds', '.mc-rp-hands',
             '.mc-rp-tokens', '.mc-rp-shipped',
             '#mc-rp-models', '#mc-rp-digest', '#mc-rp-scorecard', '#mc-rp-measures'].map(one),
    table: [...document.querySelectorAll('.mc-rp-tr')].map(row => {
      const cells = [...row.children].filter(c => c.checkVisibility()).map(c => c.getBoundingClientRect());
      return {box: box(row), stacked: cells.every((c, i) => !i || c.top >= cells[i - 1].bottom - 0.5)};
    }),
    model: [...document.querySelectorAll('#mc-rp-models .mc-rp-v')].some(n => n.textContent === LONG_MODEL),
  };
})()
"""


def _report(chrome: _Chrome) -> dict:
    return chrome.run(REPORT.replace("LONG_MODEL", json.dumps(LONG_MODEL)))


ARTBOARD_PAN_PAD = 16 + 16
ARTBOARD_TILE_PAD = 14 + 14


def _artboard_row(width: int, *boxes: tuple[int, int, int]) -> list[float]:
    outer = [basis + pad for _, basis, pad in boxes]
    free = width - 16 * (len(boxes) - 1) - sum(outer)
    grows = sum(grow for grow, _, _ in boxes)
    return [size + free * grow / grows for size, (grow, _, _) in zip(outer, boxes)]


def _report_at(tmp_path: Path, width: int) -> dict:
    with _chrome(tmp_path, width=width, snapshot=_rich_report(tmp_path)) as (chrome, site):
        chrome.send("Emulation.setScrollbarsHidden", chrome.session, hidden=True)
        _open(chrome, site, "report.html")
        return _report(chrome) | {"scroll": chrome.run(SCROLL)}


def test_report_lays_out_as_the_artboard_at_1440(tmp_path: Path) -> None:
    page = _report_at(tmp_path, 1440)
    scroll = page["scroll"]
    tiles, rows, panels = page["tiles"], page["rows"], page["panels"]
    tile_strip, readiness, outcomes, rounds, hands, tokens, shipped, models, digest, scorecard, measures = panels
    assert scroll == {"page": 0, "wider": []}
    assert page["model"] and len(page["table"]) == 3 + 2 + 1 + 1, page["table"]
    assert len(tiles) == 5 and len({tile[1] for tile in tiles}) == 1, tiles
    assert tiles[0][0] == 24 and tiles[-1][2] == 1440 - 24, tiles
    assert all(abs(left[2] + 12 - right[0]) <= 1 for left, right in zip(tiles, tiles[1:])), tiles
    assert len(rows) == 9 and all(row[0] == 24 and row[2] == 1440 - 24 for row in rows), rows
    assert all(abs(above[3] + 16 - below[1]) <= 1 for above, below in zip(rows, rows[1:])), rows
    usage = _artboard_row(1440 - 48, (3, 520, ARTBOARD_PAN_PAD), (2, 440, ARTBOARD_PAN_PAD))
    spend = _artboard_row(1440 - 48, (3, 560, ARTBOARD_PAN_PAD), (2, 400, ARTBOARD_PAN_PAD))
    assert usage + spend == pytest.approx([763.2, 612.8, 803.2, 572.8])
    for left, right, want in ((rounds, hands, usage), (tokens, shipped, spend)):
        assert left[0] == 24 and left[1] == right[1] and abs(left[2] + 16 - right[0]) <= 1, (left, right)
        assert right[2] == 1440 - 24, right
        assert abs(left[0] + want[0] - left[2]) <= 1 and abs(right[2] - want[1] - right[0]) <= 1, (left, right, want)
    for full in (tile_strip, readiness, outcomes, models, digest, scorecard, measures):
        assert full[0] == 24 and full[2] == 1440 - 24, full


def test_report_wraps_its_tiles_where_the_artboard_does_at_1280(tmp_path: Path) -> None:
    tiles = _report_at(tmp_path, 1280)["tiles"]
    assert 4 * (220 + ARTBOARD_TILE_PAD) + 3 * 12 <= 1280 - 48 < 5 * (220 + ARTBOARD_TILE_PAD) + 4 * 12
    assert [tile[1] for tile in tiles].count(tiles[0][1]) == 4, tiles
    assert tiles[-1][0] == 24 and tiles[-1][2] == 1280 - 24, tiles


def test_report_stacks_in_reading_order_at_390_without_horizontal_scroll(tmp_path: Path) -> None:
    with _chrome(tmp_path, width=390, snapshot=_rich_report(tmp_path)) as (chrome, site):
        _open(chrome, site, "report.html")
        page = _report(chrome)
        scroll = chrome.run(SCROLL)
    panels, table = page["panels"], page["table"]
    assert scroll == {"page": 0, "wider": []}
    assert all(panel[0] == 12 and panel[2] == 390 - 12 for panel in panels), panels
    assert all(above[3] <= below[1] for above, below in zip(panels, panels[1:])), panels
    assert page["model"] and len(table) == 3 + 2 + 1 + 1, table
    assert all(row["stacked"] and row["box"][2] <= 390 - 12 for row in table), table


SHIPPED_SUB = "document.querySelector('#mc-rp-usage .mc-rp-shipped .mc-rp-sub').textContent"


def _reshipped(chrome: _Chrome, site: _Site) -> None:
    before = chrome.run(SHIPPED_SUB)
    now = site.snapshot["generated_at_epoch"]
    site.snapshot = _shipping(site.snapshot, [now - 120, now - 2 * 86400])
    site.next_snapshot()
    want = f"{int(before.split()[0]) + 2} shipped"
    chrome.wait_for(f"{SHIPPED_SUB}.startsWith({json.dumps(want)})", "the shipped panel redrew the new count")


def test_redrawing_the_report_does_not_restart_a_strip(tmp_path: Path) -> None:
    with _motion(tmp_path, "report.html", clock=True) as (chrome, site):
        _open(chrome, site, "report.html")
        chrome.run("window.__clock = 9000; true")
        time.sleep(0.3)
        before = chrome.run(FRAMES)
        _reshipped(chrome, site)
        time.sleep(0.3)
        after = chrome.run(FRAMES)
    assert set(before) == {"caret", "band"}
    assert after == before


def test_redrawing_the_report_keeps_still_frames_under_reduced_motion(tmp_path: Path) -> None:
    with _motion(tmp_path, "report.html", reduced=True) as (chrome, site):
        _open(chrome, site, "report.html")
        first = chrome.run(FRAMES)
        _reshipped(chrome, site)
        time.sleep(0.3)
        after = chrome.run(FRAMES)
    assert set(first) == {"caret", "band"}
    assert all(strip["lit"] for strip in first.values()), first
    assert after == first


TREE_PACK = Path(__file__).parent / "fixtures/dashboard_tree/status.json"
TREE_STRIPS = r"""
Object.fromEntries([...document.querySelectorAll('#mc-tt canvas.px')]
  .map(c => [c.getAttribute('data-px-key'), c.toDataURL()]))
"""
TILE_204 = "document.querySelector('a.mc-tt-tile[data-ticket=\"maxharris1/factory#204\"]')"


def _open_tree(chrome, site) -> None:
    _open(chrome, site, "tickets.html")
    _pick_view(chrome, "tree")


@pytest.mark.parametrize("reduced", [False, True], ids=["motion", "reduced"])
def test_only_the_in_progress_strips_move(tmp_path: Path, reduced: bool) -> None:
    with _chrome(tmp_path, overlay=json.loads(TREE_PACK.read_text()), reduced=reduced) as (chrome, site):
        _open_tree(chrome, site)
        first = chrome.run(TREE_STRIPS)
        time.sleep(1)
        later = chrome.run(TREE_STRIPS)
    assert len(first) == 9 and "maxharris1/factory#207" not in first and len(set(first.values())) > 1
    moved = {key for key in first if later[key] != first[key]}
    assert moved == (set() if reduced else {"maxharris1/factory#204", "maxharris1/factory#231"})


def test_a_poll_that_moves_another_ticket_keeps_the_tile_and_its_strip_running(tmp_path: Path) -> None:
    with _chrome(tmp_path, overlay=json.loads(TREE_PACK.read_text()), clock=True) as (chrome, site):
        _open_tree(chrome, site)
        chrome.run(f"window.__clock = 9000; window.__tile = {TILE_204}; "
                   "window.__scroll = document.querySelector('.mc-tt-scroll'); true")
        time.sleep(0.3)
        before = chrome.run(TREE_STRIPS)
        site.snapshot["tree"]["chains"][1]["tickets"][1]["state"] = "progress"
        site.next_snapshot()
        chrome.wait_for("document.querySelector('.mc-tt-scroll') !== window.__scroll", "tree redrawn by a poll")
        time.sleep(0.3)
        after = chrome.run(TREE_STRIPS)
        kept = chrome.run(f"{TILE_204} === window.__tile && window.__tile.isConnected")
        chrome.run("window.__clock = 9500; true")
        time.sleep(0.3)
        moved = chrome.run(TREE_STRIPS)
    key = "maxharris1/factory#204"
    assert kept
    assert after[key] == before[key]
    assert moved[key] != before[key]


TILE_BOXES = r"""
(() => {
  const box = n => { const r = n.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.top),
    Math.round(r.width), Math.round(r.height)]; };
  const tile = document.querySelector('a.mc-tt-tile[data-ticket="maxharris1/factory#205"]');
  const title = tile.querySelector('.mc-tt-title'), id = tile.querySelector('.mc-tt-id');
  return {
    tile: box(tile), strip: box(tile.querySelector('canvas.px')), now: box(document.querySelector('.mc-tt-now')),
    t204: box(document.querySelector('a.mc-tt-tile[data-ticket="maxharris1/factory#204"]')),
    titleLines: Math.round(title.getBoundingClientRect().height / parseFloat(getComputedStyle(title).lineHeight)),
    titleInside: title.getBoundingClientRect().bottom <= tile.getBoundingClientRect().bottom,
    idClipped: id.scrollWidth > id.clientWidth && getComputedStyle(id).textOverflow === 'ellipsis',
    idInside: id.getBoundingClientRect().right <= tile.getBoundingClientRect().right,
    dashed: getComputedStyle(document.querySelector('a.mc-tt-tile[data-state="not-started"]')).outlineStyle,
  };
})()
"""


def test_long_titles_clip_at_two_lines_and_long_labels_end_with_an_ellipsis(tmp_path: Path) -> None:
    pack = json.loads(TREE_PACK.read_text())
    ticket = pack["tree"]["chains"][0]["tickets"][4]
    ticket["title"] = "Draw the lines between every pair of tiles that depend on each other " * 2
    ticket["label"] = "a-very-long-repository-name-for-this-test#205"
    with _chrome(tmp_path, overlay=pack) as (chrome, site):
        _open_tree(chrome, site)
        seen = chrome.run(TILE_BOXES)
    assert seen["tile"][2:] == [236, 88] and seen["t204"][2:] == [236, 88], seen
    assert seen["strip"] == [*seen["tile"][:2], 236, 12], seen
    assert seen["now"][0] < seen["t204"][0] and seen["t204"][0] + 236 < seen["now"][0] + seen["now"][2], seen
    assert seen["titleLines"] == 2 and seen["titleInside"], seen
    assert seen["idClipped"] and seen["idInside"], seen
    assert seen["dashed"] == "dashed", seen


TREE_LINES_CHECK = r"""
(() => {
  const box = n => { const r = n.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.top),
    Math.round(r.width), Math.round(r.height)]; };
  const tile = id => box(document.querySelector(`a.mc-tt-tile[data-ticket="maxharris1/factory#${id}"]`));
  const pile = box(document.querySelector('button.mc-tt-pile[data-chain="maxharris1/factory#201"]'));
  const lines = [...document.querySelectorAll('#mc-tt i.mc-tt-line')].map(n => {
    const cs = getComputedStyle(n);
    return {
      kind: n.getAttribute('data-kind'),
      box: box(n),
      bg: cs.backgroundColor,
      img: cs.backgroundImage,
      anim: cs.animationName,
      dur: cs.animationDuration,
      timing: cs.animationTimingFunction,
      dir: cs.animationDirection,
      running: n.getAnimations().filter(a => a.playState === 'running').length,
      hidden: n.getAttribute('aria-hidden'),
    };
  });
  const arrows = [...document.querySelectorAll('#mc-tt i.mc-tt-arrow')].map(n => {
    const cs = getComputedStyle(n);
    return {
      kind: n.getAttribute('data-kind'),
      box: box(n),
      color: cs.borderLeftColor,
      hidden: n.getAttribute('aria-hidden'),
    };
  });
  const legend = document.querySelector('#mc-tt .mc-tt-legend');
  const samples = [...legend.querySelectorAll('i.mc-tt-sample')].map(n => {
    const cs = getComputedStyle(n);
    return {
      kind: n.getAttribute('data-kind'),
      box: box(n),
      anim: cs.animationName,
      running: n.getAnimations().filter(a => a.playState === 'running').length,
      text: n.parentNode.textContent,
    };
  });
  const tiles = [...document.querySelectorAll('#mc-tt a.mc-tt-tile, #mc-tt button.mc-tt-pile')].map(box);
  const overlapsTile = lines.some(l => tiles.some(t =>
    l.box[0] < t[0] + t[2] && l.box[0] + l.box[2] > t[0] &&
    l.box[1] < t[1] + t[3] && l.box[1] + l.box[3] > t[1]
  ));
  const scrollRect = document.querySelector('#mc-tt .mc-tt-scroll').getBoundingClientRect();
  const labelRect = document.querySelector('#mc-tt .mc-tt-label')?.getBoundingClientRect();
  const viewLeft = labelRect ? Math.max(scrollRect.left, labelRect.right) : scrollRect.left;
  const stickyBottom = [...document.querySelectorAll('.statusline, .mc-tabs')]
    .filter(n => n.checkVisibility())
    .map(n => n.getBoundingClientRect().top);
  const viewBottom = Math.min(innerHeight, ...stickyBottom);
  const allTiles = [...document.querySelectorAll('#mc-tt a.mc-tt-tile')];
  const visibleTiles = allTiles.filter(n => {
    const r = n.getBoundingClientRect();
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    return cx > viewLeft && cx < Math.min(scrollRect.right, innerWidth) && cy > 0 && cy < viewBottom;
  });
  const tileOnTop = visibleTiles.length > 0 && visibleTiles.every(n => {
    const r = n.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return hit && n.contains(hit);
  }) && allTiles.every(n =>
    Number(getComputedStyle(n).zIndex) >= 1
  ) && [...document.querySelectorAll('#mc-tt i.mc-tt-line, #mc-tt i.mc-tt-arrow')].every(n =>
    (Number(getComputedStyle(n).zIndex) || 0) < 1
  );
  return {
    pile,
    tiles: Object.fromEntries([203, 204, 205, 206, 207, 211, 212].map(id => [String(id), tile(id)])),
    lines, arrows, samples, overlapsTile, tileOnTop,
    legendText: legend.textContent,
    legendWidth: Math.round(legend.getBoundingClientRect().width),
    paneWidth: Math.round(document.getElementById('mc-tt').getBoundingClientRect().width),
  };
})()
"""


@pytest.mark.parametrize("reduced", [False, True], ids=["motion", "reduced"])
def test_tree_lines_arrows_and_legend_motion(tmp_path: Path, reduced: bool) -> None:
    with _chrome(tmp_path, overlay=json.loads(TREE_PACK.read_text()), reduced=reduced) as (chrome, site):
        _open_tree(chrome, site)
        seen = chrome.run(TREE_LINES_CHECK)
    assert not seen["overlapsTile"] and seen["tileOnTop"], seen
    assert len(seen["lines"]) == 8 and len(seen["arrows"]) == 3, seen
    assert all(l["hidden"] == "true" for l in seen["lines"])
    assert all(a["hidden"] == "true" and a["box"][2:] == [8, 10] for a in seen["arrows"]), seen["arrows"]

    flow_lines = [l for l in seen["lines"] if l["kind"] == "flow"]
    still_lines = [l for l in seen["lines"] if l["kind"] != "flow"]
    assert len(flow_lines) == 2 and len(still_lines) == 6
    assert all(l["anim"] == "none" and l["running"] == 0 for l in still_lines)
    if reduced:
        assert all(l["anim"] == "none" and l["running"] == 0 for l in flow_lines), flow_lines
        assert all(s["anim"] == "none" and s["running"] == 0 for s in seen["samples"]), seen["samples"]
    else:
        assert all(l["anim"] == "mc-tt-fh" and l["dur"] == "0.8s" and l["running"] == 1 for l in flow_lines), flow_lines
        flow_sample = next(s for s in seen["samples"] if s["kind"] == "flow")
        assert flow_sample["anim"] == "mc-tt-fh" and flow_sample["running"] == 1, flow_sample

    t = seen["tiles"]
    arrow_targets = {(a["kind"], a["box"][0] + a["box"][2], a["box"][1] + 5) for a in seen["arrows"]}
    assert arrow_targets == {
        ("flow", t["205"][0], t["205"][1] + 44),
        ("flow", t["212"][0], t["212"][1] + 44),
        ("wait", t["206"][0], t["206"][1] + 44),
    }
    assert [(s["kind"], s["text"], s["box"][2:]) for s in seen["samples"]] == [
        ("done", "the path already done", [28, 2]),
        ("flow", "waiting for work in progress", [28, 2]),
        ("wait", "waiting for something that is also waiting", [28, 2]),
        ("leftover", "fixes a review left behind", [28, 2]),
    ]
    assert seen["legendWidth"] <= seen["paneWidth"]


def test_tree_controls_scroll_and_lines_stay_under_tiles(tmp_path: Path) -> None:
    with _chrome(tmp_path, overlay=json.loads(TREE_PACK.read_text())) as (chrome, site):
        _open_tree(chrome, site)
        chrome.run("document.querySelector('#mc-tt button[data-tt-back=\"more\"]').click(); true")
        back1 = chrome.run(TREE_LINES_CHECK)
        scrolled = chrome.run(r"""(() => {
          const scroll = document.querySelector('#mc-tt .mc-tt-scroll');
          const sr = scroll.getBoundingClientRect();
          const label = document.querySelector('#mc-tt .mc-tt-label').getBoundingClientRect();
          const t204 = document.querySelector('#mc-tt a.mc-tt-tile[data-ticket="maxharris1/factory#204"]').getBoundingClientRect();
          return {
            scrollLeft: scroll.scrollLeft,
            docOverflow: document.documentElement.scrollWidth - innerWidth,
            t204Inside: t204.left >= label.right && t204.right <= sr.right,
            btns: [...document.querySelectorAll('#mc-tt .mc-tt-btn')].map(b => b.getAttribute('data-tt-back')),
          };
        })()""")
        chrome.run("document.querySelector('#mc-tt button[data-tt-back=\"all\"]').click(); true")
        back_all = chrome.run(r"""(() => ({
          dayCols: document.querySelectorAll('#mc-tt .mc-tt-head[data-col^="day-"]').length,
          piles: document.querySelectorAll('#mc-tt button.mc-tt-pile').length,
          btns: [...document.querySelectorAll('#mc-tt .mc-tt-btn')].map(b => b.getAttribute('data-tt-back')),
          cap: (() => {
            const c = document.querySelector('#mc-tt i.mc-tt-cap');
            if (!c) return null;
            const r = c.getBoundingClientRect();
            return [Math.round(r.width), Math.round(r.height), getComputedStyle(c).backgroundColor];
          })(),
          docOverflow: document.documentElement.scrollWidth - innerWidth,
        }))()""")
        chrome.run("document.querySelector('#mc-tt button[data-tt-back=\"fold\"]').click(); true")
        chrome.run("document.querySelector('#mc-tt button.mc-tt-pile').click(); true")
        via_pile = chrome.run(r"""(() => ({
          hasToday: [...document.querySelectorAll('#mc-tt .mc-tt-head b')].some(b => b.textContent.endsWith('· today')),
          docOverflow: document.documentElement.scrollWidth - innerWidth,
        }))()""")
    assert not back1["overlapsTile"] and back1["tileOnTop"], back1
    assert scrolled["scrollLeft"] > 0 and scrolled["t204Inside"] and scrolled["docOverflow"] <= 0, scrolled
    assert scrolled["btns"] == ["more", "all", "fold"], scrolled
    assert back_all["dayCols"] == 3 and back_all["piles"] == 0 and back_all["btns"] == ["fold"], back_all
    assert back_all["cap"] == [10, 10, "rgb(158, 206, 106)"] and back_all["docOverflow"] <= 0, back_all
    assert via_pile["hasToday"] and via_pile["docOverflow"] <= 0, via_pile
