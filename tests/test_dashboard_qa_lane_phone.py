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


def _handler(detail: dict, records: list[dict]) -> type:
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
                self._send("application/json", json.dumps(detail).encode())
            elif path == STREAM:
                lines = [f"data: {json.dumps(record)}\n\n" for record in records] + ["event: end\ndata: {}\n\n"]
                self._send("text/event-stream", "".join(lines).encode())
            elif path.startswith(JOB + "/browser/frames/"):
                self._send("image/png", png(64, 36))
            else:
                super().do_GET()

    return Handler


@contextlib.contextmanager
def _lane_page(tmp_path: Path, width: int, height: int, detail: dict, records: list[dict]):
    snapshot = _with_ids(_live_snapshot(tmp_path, LIVE_ROW))
    tickets = json.loads(tickets_json(snapshot))
    tickets["tickets"][TICKET]["qa"] = [QA_RUN]
    root = tmp_path / "site"
    root.mkdir()
    for name, markup in render_pages(snapshot).items():
        (root / name).write_text(markup, encoding="utf-8")
    publish_assets(root, snapshot)
    (root / "status.json").write_text(json.dumps(snapshot), encoding="utf-8")
    (root / "tickets.json").write_text(json.dumps(tickets), encoding="utf-8")
    handler = functools.partial(_handler(detail, records), directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    chrome = _Chrome(tmp_path / "profile")
    try:
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=width, height=height,
                    deviceScaleFactor=1, mobile=width < 600)
        chrome.send("Page.navigate", chrome.session,
                    url=f"http://127.0.0.1:{server.server_address[1]}/ticket.html{LANE_HASH}")
        chrome.wait_for("document.readyState === 'complete' && "
                        "document.getElementById('link-text').textContent === 'LIVE'", "the ticket page live")
        chrome.run("document.fonts.ready.then(() => true)")
        yield chrome
    finally:
        chrome.close()
        server.shutdown()
        server.server_close()


def _replay_records() -> list[dict]:
    records = [{"kind": "scenario", "seq": 1, "id": "qa-1", "phase": "start"}]
    for n in range(12):
        frame = _frame(10 + n, "navigate" if n % 2 else "click")[1]
        records.append({**frame, "url": LONG_URL} if n == 11 else frame)
    records += [{"kind": "assistant", "seq": 100 + n, "text": f"Step {n}: pressed Next and read the counter."}
                for n in range(30)]
    return records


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

