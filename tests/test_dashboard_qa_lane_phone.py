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
from tests.test_dashboard_qa_lane import JOB, LANE, REPLAY, RUN, STREAM, _frame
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
               held: list[dict] | None = None, gate: threading.Event | None = None, hash: str = LANE_HASH,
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
    handler = functools.partial(_handler(detail, records, [] if held is None else held, gate), directory=str(root))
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
const head = document.querySelector('#tk-view .ql-head'), body = head.querySelector('.ql-head-body'), pad = getComputedStyle(body);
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
  inner: body.clientWidth - parseFloat(pad.paddingLeft) - parseFloat(pad.paddingRight),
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


TIMED_OUT = "Array.from(document.querySelectorAll('#tk-view .ql-head .ql-top'))" \
            ".some(n => n.checkVisibility() && n.innerText.includes('TIMED_OUT') && " \
            "n.innerText.includes('no-result-in-time'))"


def test_timed_out_lane_keeps_its_reason_in_the_header_across_the_breakpoint(tmp_path: Path) -> None:
    waiting = {**CLOUD, "has_stream": False, "has_browser": False}
    out = {**RUNNING, "state": "reported",
           "lanes": [{**waiting, "state": "timed_out", "reason": "no-result-in-time"}]}
    with _lane_page(tmp_path, 390, 844, [{**RUNNING, "lanes": [waiting]}, out], []) as chrome:
        _ready(chrome, "!!document.querySelector('#tk-view .ql-head')")
        _ready(chrome, TIMED_OUT)
        for width, height in ((1280, 900), (390, 844)):
            _resize(chrome, width, height)
            _ready(chrome, f"window.innerWidth === {width}")
            chrome.run(FRAMES)
            assert chrome.run(TIMED_OUT), width


RESULTS = (("qa-1", "verified"), ("qa-2", "failed"), ("qa-3", "verified"))


def _reported_records() -> list[dict]:
    records = []
    for n, (scenario, result) in enumerate(RESULTS):
        seq = 10 * (n + 1)
        records += [{"kind": "scenario", "seq": seq, "ts": 1800000000 + seq, "id": scenario, "phase": "start"},
                    _frame(seq + 1, "navigate")[1],
                    {"kind": "scenario", "seq": seq + 2, "ts": 1800000002 + seq, "id": scenario, "phase": "end",
                     "result": result}]
    return records + [{"kind": "assistant", "seq": 50, "text": "qa-3 holds."}]


HEADER = r"""(() => {
const view = document.querySelector('#tk-view'), head = view.querySelector('.ql-head-replay');
const style = n => getComputedStyle(n), state = head.querySelector('.ql-state');
const heading = [...view.querySelectorAll('.ql-heading')], id = heading[0].querySelector('.ql-scen-id');
const strip = head.firstElementChild, canvas = strip.querySelector('canvas.px');
const tabs = [...view.querySelectorAll('.ql-tab')], now = view.querySelector('.ql-now');
const words = [...view.querySelectorAll('.qa-panel')].find(p => p.textContent.startsWith('In its own words'));
const plan = [...view.querySelectorAll('.qa-panel')].find(p => p.querySelector('.ql-plan'));
return {
  strip: [strip.className, canvas.getBoundingClientRect().height, canvas.getBoundingClientRect().top -
          head.getBoundingClientRect().top],
  state: [state.textContent, style(state).borderTopWidth, style(state).backgroundColor, style(state).color,
          style(state).fontWeight],
  headings: heading.length, size: style(heading[0]).fontSize, text: heading[0].textContent,
  id: [id.textContent, style(id).fontSize, style(id).fontFamily.includes('Mono'), id === heading[0].firstChild],
  chips: view.querySelectorAll('.ql-heading .chip.bad').length,
  verdict: head.querySelector('.ql-top .chip').textContent,
  bar: [...head.querySelectorAll('.ql-bar span')].map(s => style(s).backgroundColor),
  right: head.querySelector('.ql-head-right').textContent,
  plan: plan.querySelector('.ql-panel-h').textContent,
  transcript: (a => a && [a.textContent, a.getAttribute('href')])(words.querySelector('a.ql-transcript')),
  now: now ? [!now.checkVisibility(), now.textContent] : null,
  gap: view.querySelector('.ql-layout.ql-replay').getBoundingClientRect().top - head.getBoundingClientRect().bottom,
  tabs: tabs.map(t => [t.textContent, t.getAttribute('aria-current'), style(t).boxShadow,
                       !!t.querySelector('.ql-dot')]),
  passes: view.textContent.includes('Passes when'),
}; })()
"""

MUTED, GREEN, RED, CYAN, GREY = "rgb(139, 147, 184)", "rgb(158, 206, 106)", "rgb(247, 118, 142)", \
    "rgb(125, 207, 255)", "rgb(65, 72, 104)"
AMBER = "rgb(255, 158, 100)"
JOB_ID = JOB.rsplit("/", 1)[1]


def test_reported_replay_header_and_side_column_match_the_board(tmp_path: Path) -> None:
    with _lane_page(tmp_path, 1280, 900, REPLAY, _reported_records()) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-shot').length === 3 && "
                       "document.querySelector('.ql-words').textContent.includes('qa-3 holds.')")
        seen = chrome.run(HEADER)
    assert seen["strip"] == ["ql-strip", 14, 0], seen
    assert seen["state"] == ["REPORTED", "0px", "rgba(0, 0, 0, 0)", MUTED, "600"], seen
    assert seen["headings"] == 1 and seen["size"] == "22px", seen
    assert seen["text"] == "qa-3The arrow key turns the page" and not seen["passes"], seen
    assert seen["id"] == ["qa-3", "13px", True, True] and seen["chips"] == 0, seen
    assert seen["verdict"] == "QA FAIL", seen
    assert seen["bar"] == [GREEN, RED, GREEN, AMBER], seen
    assert "verdicts arrive" not in seen["right"] and "41s" in seen["right"], seen
    assert seen["plan"] == "Plan4 of 4 done", seen
    assert seen["transcript"] == ["full transcript", LANE_HASH + "&job=" + JOB_ID], seen
    assert seen["now"][0], seen
    assert seen["gap"] == 14, seen
    (current, other) = seen["tabs"]
    assert current == ["lane 1 · this change · reported", "page", f"{CYAN} 0px -2px 0px 0px inset", True], seen
    assert other == ["lane 2 · before it · reported", None, "none", False], seen


def test_running_replay_header_counts_the_scenario_and_says_what_it_is_doing(tmp_path: Path) -> None:
    live = {**REPLAY, "state": "running", "lanes": [{**LANE, "state": "running"}, REPLAY["lanes"][1]],
            "scenarios": [{k: v for k, v in s.items() if not k.endswith("result")} for s in REPLAY["scenarios"]]}
    gate = threading.Event()
    records = [*_reported_records()[:3],
               {"kind": "scenario", "seq": 20, "ts": 1800000020, "id": "qa-2", "phase": "start"},
               {**_frame(21, "error")[1], "detail": "Next failed"}]
    try:
        with _lane_page(tmp_path, 1280, 900, live, records, gate=gate) as chrome:
            _ready(chrome, "document.querySelectorAll('.ql-shot').length === 2")
            seen = chrome.run(HEADER)
    finally:
        gate.set()
    assert seen["state"][0] == "RUNNING" and seen["state"][1:4] == ["0px", "rgba(0, 0, 0, 0)", GREEN], seen
    assert seen["text"] == "qa-2On the last page, Next is disabledbrowser error" and seen["chips"] == 1, seen
    assert seen["bar"] == [GREEN, CYAN, GREY, GREY], seen
    assert "41s in" in seen["right"] and "last event" in seen["right"], seen
    assert "scenario 2 of 4 · verdicts arrive when it reports" in seen["right"], seen
    assert seen["now"] == [False, "qa-2 · running"], seen
    assert seen["plan"] == "Plan1 of 4 done", seen


SIGNED_OUT = r"""(() => {
const view = document.querySelector('#tk-view'), button = view.querySelector('button');
const style = getComputedStyle(button);
return [view.querySelector('.rv-notice').textContent, button.textContent, button.className,
        style.backgroundColor, style.borderTopColor];
})()
"""


def test_signed_out_lane_asks_to_sign_in_with_the_page_button(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(globals(), "QA_SESSION", {"body": {"signed_in": False, "qa_detail": True}})
    with _lane_page(tmp_path, 1280, 900, REPLAY, _reported_records()) as chrome:
        _ready(chrome, "!!document.querySelector('#tk-view button')")
        seen = chrome.run(SIGNED_OUT)
    assert seen == ["Sign in to watch this lane.", "Sign in with GitHub", "qa-act", "rgb(19, 20, 28)", GREY], seen

PANEL_HI = "rgb(36, 40, 59)"
LIVE_CLOUD = {**RUNNING, "lanes": [CLOUD]}

CHECKPOINT_HEAD = BOX + r"""
const view = document.getElementById('tk-view'), head = view.querySelector('.ql-head');
const css = n => getComputedStyle(n), top = head.querySelector('.ql-top'), title = head.querySelector('h2');
const words = [...top.children].map(n => [n.textContent, box(n).left, css(n).fontWeight, css(n).borderTopWidth]);
const bar = head.querySelector('.qc-bar'), cells = [...bar.children].map(box);
const open = [...head.querySelectorAll('a')].find(a => a.textContent === 'Open cloud session ↗' && a.checkVisibility());
const sel = view.querySelector('tr.qa-sel'), shot = view.querySelector('.qa-left .qc-shot');
const table = view.querySelector('.qc-table').closest('.qa-panel'), side = view.querySelector('.qa-left');
return {
  head: box(head), strip: box(head.querySelector('.ql-strip')), words,
  canvas: (c => [c.width, c.height, c.getContext('2d').getImageData(0, 0, c.width, c.height).data
    .filter((v, i) => i % 4 === 3 && v > 0).length])(head.querySelector('.ql-strip canvas.px')), title: box(title),
  said: box(title.firstChild), chip: title.querySelector('.chip') && [title.querySelector('.chip').textContent,
                                                                     box(title.querySelector('.chip'))],
  heading: title.firstChild.textContent, bar: box(bar), cells,
  open: [box(open), css(open).borderTopWidth, css(open).borderTopColor, css(open).color],
  main: box(head.querySelector('.ql-head-main')),
  selected: [sel.querySelector('th').textContent, css(sel).backgroundColor, css(sel.querySelector('th')).boxShadow],
  others: [...view.querySelectorAll('tr.qa-row:not(.qa-sel)')].map(tr => css(tr).backgroundColor),
  shot: css(shot).boxShadow, table: box(table), side: box(side),
}; })()
"""


def _checkpoint_head(chrome: _Chrome) -> dict:
    return chrome.run(CHECKPOINT_HEAD)


def test_header_and_selection_match_the_board_at_1440(tmp_path: Path) -> None:
    with _lane_page(tmp_path, 1440, 900, LIVE_CLOUD, _checkpoint_records()) as chrome:
        _ready(chrome, "!!document.querySelector('tr.qa-sel') && !!document.querySelector('.qa-left .qc-shot img')")
        failed = _checkpoint_head(chrome)
        chrome.run("document.querySelector('tr.qa-row').click()")
        _ready(chrome, "document.querySelector('tr.qa-sel th').textContent === 'qa-1'")
        verified = _checkpoint_head(chrome)
    seen = failed
    assert abs(seen["strip"]["top"] - seen["head"]["top"]) < 1 and seen["strip"]["height"] == 14, seen
    for painted in (failed, verified):
        width, height, lit = painted["canvas"]
        assert height == 14 and width > 300 and lit > 0, painted["canvas"]
    words = seen["words"]
    assert [w[0] for w in words] == ["qa", "head 123abcd", "RUNNING", "claude-cloud · 41s in"], words
    assert int(words[2][2]) >= 600 and words[2][3] == "0px", words
    assert [w[1] for w in words] == sorted(w[1] for w in words), words
    assert words[-1][1] < seen["head"]["left"] + seen["head"]["width"] / 2, words
    assert seen["heading"] == "2 of 4 scenarios checked" and seen["chip"][0] == "1 failed", seen
    assert abs(seen["chip"][1]["left"] - seen["said"]["right"] - 12) < 1, seen
    assert seen["bar"]["top"] >= seen["title"]["bottom"], seen
    assert seen["bar"]["width"] <= 420 and seen["bar"]["width"] < seen["head"]["width"] / 2, seen
    assert seen["bar"]["height"] == 6 and len(seen["cells"]) == 4, seen
    assert all(abs(b["left"] - a["right"] - 3) < 0.5 for a, b in zip(seen["cells"], seen["cells"][1:])), seen
    out, width, color, text = seen["open"]
    assert width == "1px" and color == CYAN and text == CYAN, seen["open"]
    assert out["right"] > seen["head"]["right"] - 40, (out, seen["head"])
    assert abs((out["top"] + out["bottom"]) / 2 - (seen["main"]["top"] + seen["main"]["bottom"]) / 2) < 1, seen
    assert seen["selected"][:2] == ["qa-2", PANEL_HI] and CYAN + " 2px 0px 0px 0px inset" in seen["selected"][2], seen
    assert PANEL_HI not in seen["others"], seen
    assert seen["shot"] == RED + " 0px 0px 0px 1px", seen
    assert seen["table"]["top"] - seen["head"]["bottom"] == 14, seen
    assert seen["side"]["left"] - seen["table"]["right"] == 14, seen
    assert verified["selected"][:2] == ["qa-1", PANEL_HI] and CYAN in verified["selected"][2], verified
    assert verified["shot"] == "none", verified


def test_needs_you_checkpoint_has_an_orange_outline(tmp_path: Path) -> None:
    records = [_end(1, "s-1", "needs-human")[1], _checkpoint(2, "s-1")[1]]
    with _lane_page(tmp_path, 1440, 900, LIVE_CLOUD, records) as chrome:
        _ready(chrome, "!!document.querySelector('.qa-left .qc-shot img')")
        seen = _checkpoint_head(chrome)
    assert seen["selected"][0] == "qa-1" and seen["shot"] == AMBER + " 0px 0px 0px 1px", seen


RUN_LINE = r"""
(() => {
  const view = document.getElementById('tk-view'), line = view.querySelector('.tk-run'), css = getComputedStyle(line);
  const next = [...view.querySelectorAll('*')].find(n => n.checkVisibility() && !line.contains(n) &&
      (line.compareDocumentPosition(n) & Node.DOCUMENT_POSITION_FOLLOWING));
  const kids = [...line.children].map(n => n.getBoundingClientRect());
  return {parent: line.parentNode === view, display: css.display, gap: css.columnGap, font: css.fontSize,
          family: css.fontFamily, below: Math.round(next.getBoundingClientRect().top - line.getBoundingClientRect().bottom),
          viewGap: getComputedStyle(view).rowGap, kidGaps: kids.slice(1).filter((r, i) => r.top === kids[i].top)
            .map(r => Math.round(r.left - kids[kids.indexOf(r) - 1].right))};
})()
"""


@pytest.mark.parametrize("width,height", [(1280, 900), (390, 844)])
def test_embedded_lane_keeps_the_run_line_layout(tmp_path: Path, width: int, height: int) -> None:
    seen = {}
    for name, lanes, ready in (("summary", [], "!!document.querySelector('#tk-view .tk-run')"),
                               ("embedded", [CLOUD], "!!document.querySelector('#tk-view .tk-run') && "
                                                     "!!document.querySelector('#tk-view .ql-lanes')")):
        with _lane_page(tmp_path / name, width, height, {**RUNNING, "lanes": lanes}, _checkpoint_records(),
                        hash=RUN) as chrome:
            _ready(chrome, ready)
            seen[name] = chrome.run(RUN_LINE)
    summary, embedded = seen["summary"], seen["embedded"]
    assert summary["parent"] and summary["display"] == "flex" and summary["gap"] == "8px", summary
    assert summary["font"] == "12px" and summary["below"] > 0, summary
    assert embedded["parent"], embedded
    for key in ("display", "gap", "font", "family", "viewGap"):
        assert embedded[key] == summary[key], (key, summary, embedded)
    assert embedded["below"] == int(embedded["viewGap"].removesuffix("px")) > 0, embedded
    assert embedded["kidGaps"] and all(g >= 8 for g in embedded["kidGaps"]), embedded


@pytest.mark.parametrize("width", [390, 1280])
def test_blocked_lane_is_not_green_after_reporting(tmp_path: Path, width: int) -> None:
    rows = [{**REPLAY["scenarios"][0], "result": "inconclusive"}]
    detail = {**REPLAY, "verdict": "BLOCKED", "lanes": [LANE], "scenarios": rows}
    with _lane_page(tmp_path, width, 844, detail, []) as chrome:
        _ready(chrome, "!!document.querySelector('.ql-head .ql-top .chip')")
        seen = chrome.run("""(() => {
          const h = document.querySelector('.ql-head'), tag = h.querySelector('.ql-top .chip');
          const strip = h.querySelector('canvas.px');
          return [tag.textContent, tag.classList.contains('warn'), tag.checkVisibility(),
                  strip.getAttribute('data-tint'), strip.hasAttribute('data-done'),
                  document.documentElement.scrollWidth <= window.innerWidth];
        })()""")
    assert seen == ["QA BLOCKED", True, True, "#8b93b8", False, True], seen
