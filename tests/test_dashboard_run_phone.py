"""The run view in headless Chrome: one fixed column on a phone, the desktop grid at 1280px (#4803, #4804)."""

from __future__ import annotations

import contextlib
import functools
import http.server
import json
import threading
import urllib.parse
from pathlib import Path

import pytest

from lib.dashboard import RECORDS, render_pages, tickets_json
from tests.dashboard_test_support import CHROME, QuietHandler, _Chrome, publish_assets
from tests.test_dashboard_knowledge_view import CLAIM, GUIDANCE, _job
from tests.test_dashboard_run_view import JOB, _finished_job, _job_snapshot, _running
from tests.test_dashboard_story import RUNNING, _query
from tests.test_dashboard_ticket_band import SECTIONS
from tests.test_dashboard_ticket_view import HASH

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

SESSION = {"signed_in": True, "login": "qa-approver", "csrf": "x", "steer": True, "replay": True}


def _records() -> list[dict]:
    records = []
    for n in range(20):
        seq, ts = 3 * n + 1, 100.0 + 20 * n
        records += [
            {"seq": seq, "ts": ts, "kind": "assistant", "text": f"Step {n}: reading the run view and its tests."},
            {"seq": seq + 1, "ts": ts + 1, "kind": "tool_start", "call_id": f"c{n}", "title": "command",
             "detail": "pytest", "status": "running"},
            {"seq": seq + 2, "ts": ts + 9, "kind": "tool_end", "call_id": f"c{n}", "title": "command",
             "status": "ok", "output_preview": "3 passed"},
        ]
    return records


def _events(records: list[dict]) -> bytes:
    return "".join(f"id: {r['seq']}\ndata: {json.dumps(r)}\n\n" for r in records).encode()


def _handler(closing: threading.Event, session: dict) -> type:
    live = f"/api/jobs/{JOB}/stream"

    class Handler(QuietHandler):
        def _head(self, kind: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/session":
                self._head("application/json")
                self.wfile.write(json.dumps(session).encode())
            elif path == live:
                self._head("text/event-stream")
                self.wfile.write(_events(_records()))
                self.wfile.flush()
                closing.wait(60)
            elif path.startswith("/api/jobs/") and path.endswith("/stream"):
                self._head("text/event-stream")
                self.wfile.write(_events(_records()) + b"event: end\ndata: {}\n\n")
            else:
                super().do_GET()

    return Handler


@contextlib.contextmanager
def _run_view_page(tmp_path: Path, width: int, height: int, ended: bool, session: dict = SESSION,
                   knowledge: dict | None = None, snapshot: dict | None = None):
    if snapshot is None:
        snapshot = _job_snapshot(tmp_path)
    if knowledge is not None:
        snapshot[RECORDS][RUNNING]["knowledge"] = knowledge
    _running(snapshot).update({"stoppable": True, "steerable": True})
    next(t for t in snapshot["tickets"] if t["ticket_id"] == "40")["title"] = "Fit the run view on a phone"
    where = HASH + "&job=" + _finished_job(snapshot, True) if ended else _query(RUNNING)
    root = tmp_path / "site"
    root.mkdir()
    for name, markup in render_pages(snapshot).items():
        (root / name).write_text(markup, encoding="utf-8")
    publish_assets(root, snapshot)
    (root / "status.json").write_text(json.dumps(snapshot), encoding="utf-8")
    (root / "tickets.json").write_text(tickets_json(snapshot), encoding="utf-8")
    closing = threading.Event()
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_handler(closing, session), directory=str(root)))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    chrome = _Chrome(tmp_path / "profile")
    try:
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=width, height=height,
                    deviceScaleFactor=1, mobile=width < 600)
        chrome.send("Page.navigate", chrome.session,
                    url=f"http://127.0.0.1:{server.server_address[1]}/ticket.html{where}")
        chrome.wait_for("document.readyState === 'complete' && "
                        "document.getElementById('link-text').textContent === 'LIVE' && "
                        "document.querySelectorAll('#run-thread .rv-say').length === 20 && "
                        "!!document.querySelector(" + ("'.re-next'" if ended else "'.rv-send'" if session["steer"]
                                                     else "'.tb-open'") + ")",
                        "the run view with its thread")
        chrome.run("document.fonts.ready.then(() => true)")
        yield chrome
    finally:
        closing.set()
        chrome.close()
        server.shutdown()
        server.server_close()


MEASURE = r"""(() => {
const box = n => { const r = n.getBoundingClientRect(); return {top: r.top, bottom: r.bottom, height: r.height}; };
const one = s => { const n = document.querySelector(s); return n && n.getClientRects().length ? box(n) : null; };
const page = document.scrollingElement, thread = document.getElementById('run-thread');
thread.scrollTop = 0;
const scrollers = [...document.querySelectorAll('body *')].filter(n => {
  const s = getComputedStyle(n);
  return /auto|scroll/.test(s.overflowY) && n.scrollHeight > n.clientHeight + 1;
}).map(n => n.id || n.className);
return {
  page: {width: page.scrollWidth, height: page.scrollHeight, top: (page.scrollTop = 1, page.scrollTop)},
  view: {width: innerWidth, height: innerHeight}, scrollers,
  head: one('#run-head'), thread: box(thread), composer: one('#run-composer'), tabs: one('.mc-tabs'),
  badge: one('#run-head .sd-badge'), pause: one('.rv-toggle'), stop: one('.rv-stop'), send: one('.rv-send'),
  pin: one('.rv-pin'),
  opens: [...document.querySelectorAll('.re-open')].filter(n => n.getClientRects().length).map(box),
  next: (document.querySelector('.re-next') || {}).textContent || null, nextBox: one('.re-next'),
  hero: one('.jd-hero'), heroStop: one('.jd-hero .st-stop button'),
  side: one('.rv-side'), strip: one('.rv-strip'), crumb: one('.jd-crumb'),
  columns: getComputedStyle(document.querySelector('.rv')).gridTemplateColumns,
};
})()"""


def test_a_live_run_at_390_scrolls_only_its_thread_with_44px_controls_in_view(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=False) as chrome:
        at = chrome.run(MEASURE)
        typed = chrome.run("(() => { const i = document.querySelector('.rv-input'); i.value = 'Run it again.'; "
                           "i.dispatchEvent(new Event('input')); const p = document.querySelector('.rv-pin')"
                           ".getBoundingClientRect(); return {pin: p.height, above: p.bottom <= "
                           "i.getBoundingClientRect().top}; })()")
    assert at["page"] == {"width": 390, "height": 844, "top": 0}, at
    assert at["scrollers"] == ["run-thread"], at
    assert at["head"]["top"] >= 0 and at["head"]["bottom"] <= at["thread"]["top"], at
    assert at["thread"]["bottom"] <= at["composer"]["top"] and at["composer"]["bottom"] <= at["tabs"]["top"], at
    for name in ("pause", "stop", "send"):
        assert at[name]["height"] >= 44, (name, at)
    assert at["pause"]["top"] == at["stop"]["top"] <= at["badge"]["top"], at
    assert at["badge"]["bottom"] <= at["pause"]["bottom"], at
    assert at["pin"] is None and typed == {"pin": 44, "above": True}, (at, typed)
    assert at["hero"] is None and at["heroStop"] is None, at


def test_a_live_run_at_390_keeps_the_job_stop_in_the_ticket_sheet_when_its_viewer_cannot_steer(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=False, session=SESSION | {"steer": False}) as chrome:
        at = chrome.run(MEASURE)
        _tap(chrome, ".tb-open")
        chrome.wait_for("!" + CLOSED, "the ticket sheet")
        _tap(chrome, "dialog.rr-sheet [data-band=next]")
        chrome.wait_for("!document.querySelector('dialog.rr-sheet [data-sec=next]').hidden", "the next panel")
        sheet_stop = chrome.run("(() => { const b = document.querySelector('dialog.rr-sheet .tb-controls .st-stop button'); "
                                "return b ? b.getBoundingClientRect().height : null; })()")
    assert at["page"] == {"width": 390, "height": 844, "top": 0}, at
    assert at["stop"] is None and at["hero"] is None and at["heroStop"] is None, at
    assert at["head"]["top"] >= 0 and at["thread"]["bottom"] <= at["tabs"]["top"], at
    assert sheet_stop is not None and sheet_stop >= 32, sheet_stop


def test_an_ended_run_at_390_pins_its_next_footer_in_view(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=True) as chrome:
        at = chrome.run(MEASURE)
    assert at["page"] == {"width": 390, "height": 844, "top": 0}, at
    assert at["scrollers"] == ["run-thread"], at
    assert at["next"].startswith("Next:"), at
    assert at["thread"]["bottom"] <= at["nextBox"]["top"] and at["nextBox"]["bottom"] <= at["tabs"]["top"], at
    assert len(at["opens"]) == 2 and len({b["top"] for b in at["opens"]}) == 1, at
    assert min(b["height"] for b in at["opens"]) >= 44 and at["opens"][0]["top"] >= at["nextBox"]["bottom"], at
    assert at["head"]["top"] >= 0, at


def _tap(chrome, selector: str | None = None, x: float = 0, y: float = 0) -> None:
    if selector:
        box = chrome.run(f"(() => {{ const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect(); "
                         "return {x: r.left + r.width / 2, y: r.top + r.height / 2}; })()")
        x, y = box["x"], box["y"]
    for kind in ("mousePressed", "mouseReleased"):
        chrome.send("Input.dispatchMouseEvent", chrome.session, type=kind, button="left", clickCount=1, x=x, y=y)


SHEET = r"""(() => {
const d = document.querySelector('dialog.rr-sheet');
if (!d || !d.open) return null;
const r = d.getBoundingClientRect();
return {top: r.top, bottom: r.bottom, title: d.querySelector('h2').textContent,
        band: {title: !!d.querySelector('.tb-title'), state: !!d.querySelector('.tb-state'),
               panels: [...d.querySelectorAll('.jd-panel')].map(n => n.dataset.sec)},
        cards: [...d.querySelectorAll('.sd-section:not([hidden]) > summary')].map(n => n.innerText.replace(/\s+/g, ' '))};
})()"""

CLOSED = "!(document.querySelector('dialog.rr-sheet') || {}).open"


def _closes_three_ways(chrome, opener: str) -> list[dict]:
    seen = []
    for close in ("button", "outside", "back"):
        _tap(chrome, opener)
        chrome.wait_for("!" + CLOSED, "the sheet")
        seen.append(chrome.run(SHEET))
        if close == "button":
            _tap(chrome, ".rr-sheet-close")
        elif close == "outside":
            _tap(chrome, x=195, y=20)
        else:
            chrome.run("history.back(), true")
        chrome.wait_for(CLOSED, f"the sheet closed by its {close}")
    return seen


BAND = r"""(() => {
const band = document.querySelector('.tb-band'), r = band.getBoundingClientRect(), s = getComputedStyle(band);
const shown = s => [...band.querySelectorAll(s)].filter(n => n.getClientRects().length);
return {height: r.height, overflowX: s.overflowX, scrollWidth: band.scrollWidth, clientWidth: band.clientWidth,
        cells: shown('.tb-cell').map(n => n.getBoundingClientRect().height), opener: shown('.tb-open').length,
        hidden: ['.tb-title', '.tb-state', '.jd-panel'].every(c => !shown(c).length),
        tops: new Set(shown('.tb-open, .tb-cell').map(n => n.getBoundingClientRect().top)).size,
        page: {width: document.scrollingElement.scrollWidth, height: document.scrollingElement.scrollHeight}};
})()"""


def test_a_live_run_at_390_shows_its_band_as_one_row_whose_id_opens_a_sheet(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=False) as chrome:
        chrome.run("(() => { const s = document.querySelector('.tb-strip'); for (let i = 0; i < 8; i++) "
                   "s.append(s.lastElementChild.cloneNode(true)); return true; })()")
        band = chrome.run(BAND)
        sheets = _closes_three_ways(chrome, ".tb-open")
        at = chrome.run(MEASURE)
    assert band["height"] == 44 and band["overflowX"] == "auto" and band["scrollWidth"] > band["clientWidth"], band
    assert band["cells"] and min(band["cells"]) >= 44 and band["tops"] == 1, band
    assert band["opener"] == 1 and band["hidden"] and band["page"] == {"width": 390, "height": 844}, band
    for sheet in sheets:
        assert sheet["title"].startswith("Ticket ") and sheet["bottom"] <= 844, sheet
        assert sheet["band"] == {"title": True, "state": True, "panels": list(SECTIONS)}, sheet
    assert at["page"] == {"width": 390, "height": 844, "top": 0} and at["scrollers"] == ["run-thread"], at


LONG = "Run test_report_mode_waits_for_accepted_approve_while_block_starts_on_ready before shipping."
WIDE = r"""(() => {
const d = document.querySelector('dialog.rr-sheet'), ctx = d.querySelector('.st-context');
const right = Math.max(...[...ctx.querySelectorAll('*')].map(n => n.getBoundingClientRect().right));
return {sheet: [d.scrollWidth, d.clientWidth], right: right, view: innerWidth,
        text: ctx.querySelector('.st-ctx-facts').innerText};
})()"""


def test_a_ticket_sheet_at_390_wraps_long_project_context_without_scrolling_sideways(tmp_path: Path) -> None:
    long_path = {**GUIDANCE["provenance"], "path": "docs/plans/qa-phase3-product-rollout-with-a-long-name.md"}
    facts = [{**GUIDANCE, "snippet": LONG, "provenance": long_path}, CLAIM]
    with _run_view_page(tmp_path, 390, 844, ended=False,
                        knowledge={"jobs": [_job("77aa88bb", "fix", facts=facts)], "more": 0}) as chrome:
        _tap(chrome, ".tb-open")
        chrome.wait_for("!" + CLOSED, "the sheet")
        _tap(chrome, "dialog.rr-sheet [data-band=context]")
        chrome.wait_for("!document.querySelector('dialog.rr-sheet .st-context').hidden", "the context panel")
        _tap(chrome, "dialog.rr-sheet .st-ctx > summary")
        chrome.wait_for("document.querySelector('dialog.rr-sheet .st-ctx').open", "the fix job's facts")
        wide = chrome.run(WIDE)
    assert LONG in wide["text"], wide
    assert wide["sheet"][0] == wide["sheet"][1] and wide["right"] <= wide["view"], wide


def test_journey_fits_the_ticket_sheet_at_390(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=False) as chrome:
        _tap(chrome, ".tb-open")
        chrome.wait_for("!" + CLOSED, "the sheet")
        _tap(chrome, "dialog.rr-sheet [data-band=journey]")
        seen = chrome.run(r"""(() => {
          const sheet = document.querySelector('dialog.rr-sheet');
          const box = sheet.getBoundingClientRect();
          const chart = sheet.querySelector('canvas.jd-journey').getBoundingClientRect();
          return {sheet: [box.left, box.right], canvas: [chart.left, chart.right],
                  overflow: sheet.scrollWidth - sheet.clientWidth};
        })()""")
    assert seen["overflow"] == 0, seen
    assert seen["sheet"][0] <= seen["canvas"][0] < seen["canvas"][1] <= seen["sheet"][1], seen


def test_a_live_run_at_390_opens_its_rail_from_more_in_the_header(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=False) as chrome:
        at = chrome.run(MEASURE)
        row = chrome.run("(() => { const r = document.querySelector('#run-head .rr-sum'), b = r.getBoundingClientRect(); "
                         "return {height: b.height, bottom: b.bottom, text: r.textContent}; })()")
        sheets = _closes_three_ways(chrome, ".rr-sum")
        back = chrome.run("document.getElementById('run-rail').parentNode.className")
        after = chrome.run(MEASURE)
    assert row["height"] >= 44 and row["bottom"] <= at["thread"]["top"] and row["text"].endswith("more"), row
    for sheet in sheets:
        assert sheet["title"] == "This run" and sheet["cards"][0] == "Activity 20 actions", sheet
    assert back == "rv-side", back
    assert after["page"] == {"width": 390, "height": 844, "top": 0}, after
    assert after["badge"]["bottom"] <= 844 and after["stop"]["bottom"] <= 844, after
    assert after["composer"]["bottom"] <= after["tabs"]["top"], after


@pytest.mark.parametrize(("width", "height"), [(1365, 900), (1280, 720)])
def test_journey_shows_the_chart_and_keeps_the_thread_reachable(tmp_path: Path, width: int, height: int) -> None:
    snapshot = _job_snapshot(tmp_path)
    flow = _running(snapshot)["flow"]
    flow["visits"][0]["duration_seconds"] = 60
    flow["all_durations_known"] = True
    with _run_view_page(tmp_path, width, height, ended=False, snapshot=snapshot) as chrome:
        chrome.run("document.getElementById('run-thread').scrollTop = 80")
        _tap(chrome, "[data-band=journey]")
        seen = chrome.run(r"""(() => {
          const panel = document.querySelector('[data-sec=journey]');
          const thread = document.getElementById('run-thread');
          const bounds = n => {
            const r = n.getBoundingClientRect();
            return [r.top, r.bottom];
          };
          const parts = ['.tb-say-journey', 'canvas', '[data-scale=even]', '[data-scale=scale]', '[data-replay]'];
          const chart = parts.map(s => bounds(panel.querySelector(s)));
          const box = bounds(panel), viewport = bounds(document.getElementById('hud'));
          thread.scrollIntoView({block: 'center'});
          const r = thread.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + 10, r.top + r.height / 2);
          return {box, chart, viewport, thread: bounds(thread), reachable: thread.contains(hit), scroll: thread.scrollTop};
        })()""")
    assert seen["scroll"] == 80, seen
    assert seen["thread"][1] > seen["thread"][0] and seen["reachable"], seen
    top, bottom = seen["box"]
    assert all(top <= start < end <= bottom for start, end in seen["chart"]), seen
    if height == 900:
        assert seen["viewport"][0] <= top < bottom <= seen["viewport"][1], seen


def test_at_1280_the_run_view_keeps_its_desktop_layout(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 1280, 900, ended=False) as chrome:
        at = chrome.run(MEASURE)
        band = chrome.run(BAND)
        extra = chrome.run("document.querySelectorAll('.rr-sum, .tb-open').length === 2 && "
                           "[...document.querySelectorAll('.rr-sum, .tb-open')].every(n => !n.getClientRects().length)")
    assert extra is True and band["opener"] == 0 and band["overflowX"] == "visible", band
    assert at["page"] == {"width": 1280, "height": 900, "top": 0}, at
    assert len(at["columns"].split()) == 2 and at["side"] and at["strip"] and at["crumb"] is None and at["hero"] is None, at
    assert at["pause"]["height"] == at["stop"]["height"] == 32 and at["send"]["height"] == 38, at
    assert at["pin"] is not None, at


@pytest.mark.parametrize(("width", "height"), [(600, 840), (550, 900), (640, 800), (699, 900)])
def test_mid_widths_keep_the_thread_readable_above_the_rail(tmp_path: Path, width: int, height: int) -> None:
    with _run_view_page(tmp_path, width, height, ended=False) as chrome:
        at = chrome.run(MEASURE)
    assert at["page"]["width"] <= width, at
    assert at["thread"]["height"] >= 240, at
    assert at["head"]["bottom"] <= at["thread"]["top"], at
    assert at["thread"]["bottom"] <= at["composer"]["top"], at
    assert at["side"] is not None and at["side"]["height"] > 0, at
    assert at["composer"]["bottom"] <= at["side"]["top"], at
