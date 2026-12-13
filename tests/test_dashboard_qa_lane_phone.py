"""Both QA lane views in headless Chrome: a fixed replay column and a checkpoint list on a phone (#4461)."""

from __future__ import annotations

import contextlib
import functools
import http.server
import json
import threading
import urllib.parse
from pathlib import Path

import pytest

from lib.dashboard import render_pages, tickets_json
from tests.dashboard_test_support import CHROME, QuietHandler, _Chrome, publish_assets
from tests.test_dashboard_qa_lane import JOB, REPLAY, RUN, STREAM, _frame
from tests.test_dashboard_qa_lane_checkpoints import CLOUD, RUNNING, _checkpoint, _end
from tests.test_dashboard_qa_run import QA_SESSION, RUN_ID
from tests.test_dashboard_story import LIVE_ROW, RUNNING as TICKET, _live_snapshot
from tests.test_dashboard_ticket_view import QA_RUN, _with_ids
from tests.test_qa_cloud_checkpoints import png

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

LANE_HASH = RUN + "&lane=1"
LONG_URL = "https://example.org/" + "x" * 300


def _handler(detail: dict | list[dict], records: list[dict], held: list[dict], gate: threading.Event | None) -> type:
    polls = list(detail) if isinstance(detail, list) else [detail]

    class Handler(QuietHandler):
        def _send(self, kind: str, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/session":
                self._send("application/json", json.dumps({**QA_SESSION["body"], "replay": True}).encode())
            elif path == "/api/qa/runs/" + RUN_ID:
                self._send("application/json", json.dumps(polls.pop(0) if len(polls) > 1 else polls[0]).encode())
            elif path == STREAM and gate:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(_events(records))
                self.wfile.flush()
                gate.wait(30)
                self.wfile.write(_events(held) + b"event: end\ndata: {}\n\n")
            elif path == STREAM:
                self._send("text/event-stream", _events(records) + b"event: end\ndata: {}\n\n")
            elif path.startswith(JOB + "/browser/frames/"):
                self._send("image/png", png(64, 36))
            else:
                super().do_GET()

    return Handler


def _events(records: list[dict]) -> bytes:
    return "".join(f"data: {json.dumps(record)}\n\n" for record in records).encode()


@contextlib.contextmanager
def _lane_page(tmp_path: Path, width: int, height: int, detail: dict | list[dict], records: list[dict],
               held: list[dict] = [], gate: threading.Event | None = None, hash: str = LANE_HASH,
               ticket: dict | None = None):
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    next(t for t in snapshot["tickets"] if t["ticket_id"] == "40").update(ticket or {})
    tickets = json.loads(tickets_json(snapshot))
    tickets["tickets"][TICKET]["qa"] = [QA_RUN]
    root = tmp_path / "site"
    root.mkdir()
    for name, markup in render_pages(snapshot).items():
        (root / name).write_text(markup, encoding="utf-8")
    publish_assets(root, snapshot)
    (root / "status.json").write_text(json.dumps(snapshot), encoding="utf-8")
    (root / "tickets.json").write_text(json.dumps(tickets), encoding="utf-8")
    handler = functools.partial(_handler(detail, records, held, gate), directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    chrome = _Chrome(tmp_path / "profile")
    try:
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=width, height=height,
                    deviceScaleFactor=1, mobile=width < 600)
        chrome.send("Page.navigate", chrome.session,
                    url=f"http://127.0.0.1:{server.server_address[1]}/ticket.html{hash}")
        chrome.wait_for("document.readyState === 'complete' && "
                        "document.getElementById('link-text').textContent === 'LIVE'", "the ticket page live")
        chrome.run("document.fonts.ready.then(() => true)")
        yield chrome
    finally:
        chrome.close()
        server.shutdown()
        server.server_close()


def _said(first: int, count: int) -> list[dict]:
    return [{"kind": "assistant", "seq": 100 + n, "text": f"Step {n}: pressed Next and read the counter."}
            for n in range(first, first + count)]


def _replay_records(url: str = LONG_URL) -> list[dict]:
    records = [{"kind": "scenario", "seq": 1, "id": "qa-1", "phase": "start"}]
    for n in range(12):
        frame = _frame(10 + n, "navigate" if n % 2 else "click")[1]
        records.append({**frame, "url": url} if n == 11 else frame)
    return records + _said(0, 30)


def _checkpoint_records() -> list[dict]:
    records = []
    for seq, scenario, result, note in ((1, "s-1", "verified", "Page 2 rendered."),
                                        (4, "s-2", "failed", "Next stayed enabled on page 3.")):
        records += [_end(seq, scenario, result)[1], _checkpoint(seq + 1, scenario)[1],
                    {"kind": "assistant", "seq": seq + 2, "text": note, "scenario": scenario}]
    return records


BOX = "(() => { const box = n => n && (r => ({top: r.top, bottom: r.bottom, left: r.left, right: r.right, " \
      "width: r.width, height: r.height}))(n.getBoundingClientRect());"

REPLAY_PHONE = BOX + r"""
const page = document.scrollingElement, area = document.querySelector('.ql-replay');
const strip = document.querySelector('.ql-shots');
area.scrollTop = area.scrollHeight;
return {
  page: [page.scrollWidth, page.scrollHeight], scrolled: area.scrollTop,
  image: box(document.querySelector('.ql-stage img')), range: box(document.querySelector('.ql-track input')),
  plan: box(document.querySelector('.ql-plan')),
  keys: [...document.querySelectorAll('.ql-controls button')].map(b => [b.textContent, box(b).height]),
  strip: [strip.scrollWidth, strip.clientWidth],
  crumbs: document.querySelector('.ql-crumbs').textContent,
  lanes: document.querySelector('.ql-lanes').checkVisibility(),
  band: document.querySelector('.tb-band').checkVisibility(),
  bottom: box(area).bottom,
}; })()
"""

CHECKPOINT_PHONE = BOX + r"""
const head = document.querySelector('#tk-view .ql-head'), pad = getComputedStyle(head);
const sel = document.querySelector('tr.qa-sel'), shown = n => n && n.checkVisibility();
return {
  page: document.scrollingElement.scrollWidth,
  rows: [...document.querySelectorAll('#tk-view tr.qa-row')].map(tr =>
    [tr.querySelector('th').textContent, getComputedStyle(tr).display, box(tr).width, box(tr).height]),
  list: box(document.querySelector('.qc-table tbody')).width,
  head: shown(document.querySelector('.qc-table thead')),
  selected: sel.querySelector('th').textContent,
  note: box(sel.querySelector('.qc-note')), inline: box(sel.querySelector('.qc-inline img')),
  open: box([...head.querySelectorAll('a')].filter(a => a.textContent === 'Open cloud session ↗' && shown(a))[0]),
  inner: head.clientWidth - parseFloat(pad.paddingLeft) - parseFloat(pad.paddingRight),
  links: [...head.querySelectorAll('a')].filter(shown).length,
  afterItRan: document.querySelector('#tk-view').textContent.includes('after it ran'),
}; })()
"""


def _ready(chrome: _Chrome, what: str) -> None:
    chrome.wait_for(what, what)


def test_replay_lane_is_one_fixed_column_at_390(tmp_path: Path) -> None:
    with _lane_page(tmp_path, 390, 844, REPLAY, _replay_records()) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-shot').length === 12 && "
                       "document.querySelectorAll('.ql-words p').length === 30")
        seen = chrome.run(REPLAY_PHONE)
    assert seen["page"][0] <= 390 and seen["page"][1] <= 844, seen
    assert seen["scrolled"] > 0, seen
    for part in ("image", "range"):
        assert seen[part]["top"] >= 0 and seen[part]["bottom"] <= 844, (part, seen)
        assert seen[part]["left"] >= 0 and seen[part]["right"] <= 390, (part, seen)
    assert seen["range"]["bottom"] < seen["plan"]["bottom"] <= seen["bottom"], seen
    assert seen["strip"][0] > seen["strip"][1], seen
    assert seen["crumbs"] == "cleffy#40 · qa 1 · lane 1 of 2", seen
    assert not seen["lanes"] and not seen["band"], seen


def test_checkpoint_lane_is_a_list_with_the_newest_shot_open_at_390(tmp_path: Path) -> None:
    with _lane_page(tmp_path, 390, 844, {**RUNNING, "lanes": [CLOUD]}, _checkpoint_records()) as chrome:
        _ready(chrome, "!!document.querySelector('tr.qa-sel .qc-inline img')")
        newest = chrome.run(CHECKPOINT_PHONE)
        chrome.run("document.querySelector('tr.qa-row').click()")
        _ready(chrome, "document.querySelector('tr.qa-sel th').textContent === 'qa-1'")
        picked = chrome.run(CHECKPOINT_PHONE)
    assert newest["page"] <= 390, newest
    assert [row[0] for row in newest["rows"]] == ["qa-1", "qa-2", "qa-3", "qa-4"], newest
    assert all(row[1] == "grid" and abs(row[2] - newest["list"]) < 1 for row in newest["rows"]), newest
    assert newest["head"] is False, newest
    assert newest["selected"] == "qa-2" and newest["inline"]["top"] >= newest["note"]["bottom"], newest
    assert abs(newest["open"]["width"] - newest["inner"]) < 1 and newest["open"]["height"] >= 44, newest
    assert newest["links"] == 1 and not newest["afterItRan"], newest
    assert picked["selected"] == "qa-1" and picked["inline"]["top"] >= picked["note"]["bottom"], picked


def test_phone_controls_are_44px_tall(tmp_path: Path) -> None:
    with _lane_page(tmp_path / "replay", 390, 844, REPLAY, _replay_records()) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-shot').length === 12")
        keys = chrome.run(REPLAY_PHONE)["keys"]
    with _lane_page(tmp_path / "cloud", 390, 844, {**RUNNING, "lanes": [CLOUD]}, _checkpoint_records()) as chrome:
        _ready(chrome, "!!document.querySelector('tr.qa-sel .qc-inline img')")
        rows = chrome.run(CHECKPOINT_PHONE)["rows"]
    assert [k[0] for k in keys] == ["◀ key", "key ▶"] and all(k[1] >= 44 for k in keys), keys
    assert len(rows) == 4 and all(row[3] >= 44 for row in rows), rows


LAYOUT = r"""
(() => {
  const view = document.getElementById('tk-view');
  const capture = () => [...view.querySelectorAll('*')].filter(n => n.checkVisibility() &&
      !n.matches('.ql-screen, .ql-crumbs, .ql-crumbs *, .qc-open'))
    .map(n => [n.tagName, n.className, ...Object.values(n.getBoundingClientRect().toJSON()).map(Math.round)]);
  const shown = sel => [...view.querySelectorAll(sel)].map(n => n.checkVisibility());
  const before = capture(), facts = {
    crumbs: shown('.ql-crumbs'), lanes: shown('.ql-lanes'), open: shown('.qc-open'), out: shown('.qc-out'),
    inline: view.querySelectorAll('.qc-inline').length, thead: shown('.qc-table thead'),
    columns: getComputedStyle(view.querySelector('.ql-layout')).gridTemplateColumns.split(' ').length,
    band: document.querySelector('.tb-band').checkVisibility(),
    locked: getComputedStyle(document.body).overflow === 'hidden',
  };
  view.querySelectorAll('.ql-crumbs, .qc-open').forEach(n => n.remove());
  view.querySelectorAll('.ql-screen').forEach(n => n.replaceWith(...n.childNodes));
  return {facts, same: JSON.stringify(before) === JSON.stringify(capture()), count: before.length};
})()
"""


@pytest.mark.parametrize("feed", ["replay", "checkpoints"])
def test_lane_views_keep_the_desktop_layout_at_1280(tmp_path: Path, feed: str) -> None:
    detail, records, ready = (REPLAY, _replay_records(), "document.querySelectorAll('.ql-shot').length === 12") \
        if feed == "replay" else ({**RUNNING, "lanes": [CLOUD]}, _checkpoint_records(),
                                  "!!document.querySelector('tr.qa-sel')")
    with _lane_page(tmp_path, 1280, 900, detail, records) as chrome:
        _ready(chrome, ready)
        seen = chrome.run(LAYOUT)
    facts = seen["facts"]
    assert seen["same"] and seen["count"] > 20, seen
    assert facts["crumbs"] == [False] and facts["lanes"] == [True] and facts["columns"] == 2, facts
    assert facts["band"] and not facts["locked"], facts
    if feed == "checkpoints":
        assert facts["open"] == [False] and facts["out"] == [True], facts
        assert facts["inline"] == 0 and facts["thead"] == [True], facts


def _resize(chrome: _Chrome, width: int, height: int) -> None:
    chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=width, height=height,
                deviceScaleFactor=1, mobile=width < 600)


DESKTOP_CHECKPOINT = "!!document.querySelector('#tk-view .qa-left .qc-shot img') && " \
                     "!!document.querySelector('#tk-view .qa-left .qc-title') && " \
                     "!document.querySelector('#tk-view .qc-inline')"
PHONE_CHECKPOINT = "!!document.querySelector('tr.qa-sel .qc-inline img') && " \
                   "!document.querySelector('#tk-view .qa-left .qc-title')"


def test_reported_checkpoint_lane_follows_the_breakpoint(tmp_path: Path) -> None:
    detail = {**RUNNING, "state": "reported", "lanes": [{**CLOUD, "state": "reported"}]}
    with _lane_page(tmp_path, 390, 844, detail, _checkpoint_records()) as chrome:
        _ready(chrome, PHONE_CHECKPOINT)
        _resize(chrome, 1280, 900)
        _ready(chrome, DESKTOP_CHECKPOINT)
        _resize(chrome, 390, 844)
        _ready(chrome, PHONE_CHECKPOINT)


READABLE = BOX + r"""
const area = document.querySelector('.ql-replay'), screen = box(document.querySelector('.ql-screen'));
const seen = {words: false, plan: false}, under = box(area);
for (let top = 0; top <= area.scrollHeight; top += 20) {
  area.scrollTop = top;
  for (let y = screen.bottom + 2; y < under.bottom - 2; y += 10) {
    const hit = document.elementFromPoint(150, y);
    if (hit && hit.closest('.ql-words p')) seen.words = true;
    if (hit && hit.closest('.ql-plan')) seen.plan = true;
  }
}
return {seen, screen, area: under, image: box(document.querySelector('.ql-stage img')),
  range: box(document.querySelector('.ql-track input')), page: document.scrollingElement.scrollHeight}; })()
"""


@pytest.mark.parametrize("width,height,url", [(390, 844, LONG_URL), (375, 667, "https://example.org/21")])
def test_replay_words_and_plan_stay_readable_under_the_frame(tmp_path: Path, width: int, height: int,
                                                             url: str) -> None:
    with _lane_page(tmp_path, width, height, REPLAY, _replay_records(url)) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-shot').length === 12 && "
                       "document.querySelectorAll('.ql-words p').length === 30")
        seen = chrome.run(READABLE)
    assert seen["seen"] == {"words": True, "plan": True}, seen
    assert seen["area"]["bottom"] - seen["screen"]["bottom"] >= 0.4 * (seen["area"]["bottom"] - seen["area"]["top"]), seen
    assert seen["page"] <= height, seen
    for part in ("image", "range"):
        assert seen[part]["height"] > 0 and 0 <= seen[part]["top"] and seen[part]["bottom"] <= height, (part, seen)


@pytest.mark.parametrize("back", [0, 120])
def test_live_replay_follows_the_end_of_the_words_at_390(tmp_path: Path, back: int) -> None:
    gate = threading.Event()
    records = [{"kind": "scenario", "seq": 1, "id": "qa-1", "phase": "start"},
               {**_frame(10, "navigate")[1], "url": "https://example.org/1"}] + _said(0, 20)
    live = {**REPLAY, "state": "running", "lanes": [{**REPLAY["lanes"][0], "state": "running"}, REPLAY["lanes"][1]]}
    with _lane_page(tmp_path, 390, 844, live, records, _said(20, 10), gate) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-words p').length === 20 && !!document.querySelector('.ql-stage img')")
        state = "(() => { const area = document.querySelector('.ql-replay'), " \
                "last = document.querySelector('.ql-words p:last-child').getBoundingClientRect(); " \
                "return {top: area.scrollTop, gap: last.bottom - area.getBoundingClientRect().bottom, lastTop: last.top, " \
                "screen: document.querySelector('.ql-screen').getBoundingClientRect().bottom}; })()"
        before = chrome.run("(() => { const area = document.querySelector('.ql-replay'); "
                            "area.scrollTop += document.querySelector('.ql-words p:last-child').getBoundingClientRect()"
                            f".bottom - area.getBoundingClientRect().bottom - {back}; return {state}; }})()")
        gate.set()
        _ready(chrome, "document.querySelectorAll('.ql-words p').length === 30")
        after = chrome.run(state)
    assert before["top"] > 0 and abs(before["gap"] - back) < 2, before
    if back:
        assert after["top"] == before["top"], (before, after)
    else:
        assert abs(after["gap"]) < 2 and after["lastTop"] >= after["screen"], (before, after)


FRAMES = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))"
LIVE = {**REPLAY, "state": "running", "lanes": [{**REPLAY["lanes"][0], "state": "running"}, REPLAY["lanes"][1]]}
WORDS_END = "(() => { const log = document.querySelector('.ql-words'), " \
            "last = log.querySelector('p:last-child').getBoundingClientRect(), box = log.getBoundingClientRect(); " \
            "return {top: log.scrollTop, gap: last.bottom - box.bottom, " \
            "inside: last.bottom > box.top && last.bottom <= box.bottom + 1}; })()"


@pytest.mark.parametrize("back", [0, 120])
def test_live_replay_keeps_following_across_the_breakpoint(tmp_path: Path, back: int) -> None:
    gate = threading.Event()
    with _lane_page(tmp_path, 390, 844, LIVE, _replay_records("https://example.org/21")[:-10],
                    _said(20, 10), gate) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-words p').length === 20 && "
                       "document.querySelectorAll('.ql-shot').length === 12")
        chrome.run("(() => { const area = document.querySelector('.ql-replay'); "
                   "area.scrollTop += document.querySelector('.ql-words p:last-child').getBoundingClientRect()"
                   f".bottom - area.getBoundingClientRect().bottom - {back}; return true; }})()")
        chrome.run(FRAMES)
        _resize(chrome, 1280, 900)
        _ready(chrome, "getComputedStyle(document.querySelector('.ql-words')).overflowY === 'auto'")
        chrome.run(FRAMES)
        moved = chrome.run(WORDS_END)
        gate.set()
        _ready(chrome, "document.querySelectorAll('.ql-words p').length === 30")
        after = chrome.run(WORDS_END)
    if back:
        assert after["top"] == moved["top"] and not after["inside"], (moved, after)
    else:
        assert moved["inside"] and after["inside"] and abs(after["gap"]) < 2, (moved, after)


STRIP = "(() => { const strip = document.querySelector('.ql-shots').getBoundingClientRect(), " \
        "shot = document.querySelector('.ql-shot[aria-current]').getBoundingClientRect(); " \
        "return {strip: [strip.left, strip.right], shot: [shot.left, shot.right]}; })()"


@pytest.mark.parametrize("pick", [None, 5])
def test_selected_replay_thumbnail_stays_in_the_strip_across_the_breakpoint(tmp_path: Path, pick: int | None) -> None:
    gate = threading.Event()
    with _lane_page(tmp_path, 390, 844, LIVE, _replay_records("https://example.org/21")[:-10],
                    _said(20, 10), gate) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-shot').length === 12")
        if pick is not None:
            chrome.run(f"document.querySelectorAll('.ql-shot')[{pick}].click()")
        for width, height in ((1280, 900), (390, 844), (1280, 900)):
            _resize(chrome, width, height)
            _ready(chrome, f"window.innerWidth === {width}")
            chrome.run(FRAMES)
            seen = chrome.run(STRIP)
            assert seen["strip"][0] - 1 <= seen["shot"][0] and seen["shot"][1] <= seen["strip"][1] + 1, (width, seen)
        gate.set()


TIMED_OUT = "Array.from(document.querySelectorAll('#tk-view .rv-notice'))" \
            ".some(n => n.textContent.includes('no-result-in-time'))"


def test_timed_out_lane_keeps_its_notice_across_the_breakpoint(tmp_path: Path) -> None:
    waiting = {**CLOUD, "has_stream": False, "has_browser": False}
    out = {**RUNNING, "state": "reported",
           "lanes": [{**waiting, "state": "timed_out", "reason": "no-result-in-time"}]}
    with _lane_page(tmp_path, 390, 844, [{**RUNNING, "lanes": [waiting]}, out], []) as chrome:
        _ready(chrome, "!!document.querySelector('#tk-view .ql-head')")
        _ready(chrome, TIMED_OUT)
        for width, height in ((1280, 900), (390, 844)):
            _resize(chrome, width, height)
            _ready(chrome, f"window.innerWidth === {width}")
            chrome.run("new Promise(r => setTimeout(() => r(true), 300))")
            seen = chrome.run("({notice: " + TIMED_OUT + ", head: !!document.querySelector('#tk-view .ql-head')})")
            assert seen == {"notice": True, "head": False}, (width, seen)
