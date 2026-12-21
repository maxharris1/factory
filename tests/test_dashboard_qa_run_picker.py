from __future__ import annotations

import contextlib
import functools
import http.server
import json
import threading
from pathlib import Path

import pytest

from lib.dashboard import render_pages, tickets_json
from tests.dashboard_test_support import CHROME, _Chrome, publish_assets
from tests.test_dashboard_qa_lane_checkpoints import CLOUD, RUNNING
from tests.test_dashboard_qa_lane_phone import _checkpoint_records, _handler, _resize
from tests.test_dashboard_qa_run import GRADED
from tests.test_dashboard_ticket_view import ACTIVE, HASH, OTHER, _qa_snapshot

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

FAILED = "qa 1 · failed"
LIVE = "qa 1 · live"
REPORT = {**OTHER, "state": "reported", "result": "FAIL"}
FAILED_JOB = "1" * 32
LIVE_JOB = "2" * 32
FAILED_HASH = HASH + "&job=" + FAILED_JOB
LIVE_HASH = HASH + "&job=" + LIVE_JOB


@contextlib.contextmanager
def _ticket(tmp_path: Path, width: int, *, history: bool = True, shared_job: bool = False):
    snapshot = _qa_snapshot(tmp_path, [REPORT, ACTIVE] if history else [ACTIVE])
    row = next(r for r in snapshot["running"] if r["ticket_id"] == "40")
    row["action"] = "qa"
    visits = row["flow"]["visits"]
    for visit in visits:
        visit["jobs"] = []
    row["job_parts"] = [LIVE_JOB[:16], LIVE_JOB[16:]]
    job = {"action": "qa", "recipient": "qa", "exposure": {"round": "1"}}
    if history:
        visits[-2]["jobs"] = [{**job, "job_parts": [FAILED_JOB[:16], FAILED_JOB[16:]],
                               "finished": True, "qa": REPORT}]
    if not shared_job:
        visits[-1]["jobs"] = [{**job, "job_parts": row["job_parts"], "finished": False, "qa": ACTIVE}]
    site = tmp_path / "site"
    runs = site / "api/qa/runs"
    runs.mkdir(parents=True)
    report_id = "".join(REPORT["run"])
    (runs / report_id).write_text(json.dumps({**GRADED, "run_id": report_id, "round": 1}))
    (site / "ticket.html").write_text(render_pages(snapshot)["ticket.html"])
    (site / "status.json").write_text(json.dumps(snapshot))
    (site / "tickets.json").write_text(tickets_json(snapshot))
    publish_assets(site, snapshot)
    handler = _handler({**RUNNING, "lanes": [CLOUD]}, _checkpoint_records(), [], None)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(handler, directory=str(site))) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with contextlib.closing(_Chrome(tmp_path / "profile")) as chrome:
                _resize(chrome, width, 844)
                chrome.send("Page.navigate", chrome.session, url=f"http://127.0.0.1:{server.server_port}/ticket.html{HASH}")
                chrome.wait_for("document.querySelector('#link-text')?.textContent === 'LIVE'", "ticket page")
                chrome.run("document.fonts.ready.then(() => true)")
                yield chrome
        finally:
            server.shutdown()


def _fit(chrome: _Chrome, width: int) -> None:
    assert chrome.run("innerWidth") == width
    assert chrome.run("document.documentElement.scrollWidth") <= width


def _target(chrome: _Chrome, selector: str, label: str, minimum: int = 1) -> tuple[float, float]:
    box = chrome.run(f"""(() => {{
      const el = [...document.querySelectorAll({selector!r})].find(n => n.innerText.trim() === {label!r});
      if (!el?.checkVisibility({{opacityProperty: true, visibilityProperty: true}})) return null;
      const r = el.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
      return [r.width, r.height, x, y, el.contains(document.elementFromPoint(x, y))];
    }})()""")
    assert box and box[4], f"{label} is missing, hidden or covered: {box}"
    assert min(box[:2]) >= minimum, (label, box)
    return box[2], box[3]


def _press(chrome: _Chrome, point: tuple[float, float]) -> None:
    x, y = point
    for kind in ("mousePressed", "mouseReleased"):
        chrome.send("Input.dispatchMouseEvent", chrome.session, type=kind, x=x, y=y, button="left", clickCount=1)


def _panel(chrome: _Chrome, width: int, address: str, current: str) -> None:
    if current == LIVE:
        chrome.wait_for("""document.querySelector('.qc-shot img[alt="qa-2 after it ran"]')?.naturalWidth > 0""",
                        "live qa-2 checkpoint")
        assert chrome.run("document.querySelector('.ql-head .ql-state').innerText") == "RUNNING"
        assert chrome.run("document.querySelector('.qa-sel .qc-note').innerText") == "Next stayed enabled on page 3."
        assert chrome.run("document.querySelector('.tk-run .tk-out').innerText.startsWith('running')")
        assert chrome.run("!document.querySelector('#qa-proof, .qa-verdict')")
    else:
        chrome.wait_for("document.querySelector('#qa-proof .qa-h')?.innerText === 'qa-2 · ac-2'", "failed proof")
        assert chrome.run("document.querySelector('.qa-head .qa-verdict').innerText") == "FAIL"
        assert chrome.run("!document.querySelector('.ql-head')")
    assert chrome.run("""document.querySelector('tr[aria-selected="true"] th').innerText""") == "qa-2"
    assert chrome.run("location.hash") == address
    _fit(chrome, width)
    if width > 480:
        assert chrome.run("!document.querySelector('.ql-runs')?.checkVisibility()")
        assert chrome.run("document.querySelector('.tb-cell[aria-current] .tb-pick').innerText") == current


def _choose(chrome: _Chrome, width: int, current: str, target: str) -> None:
    assert chrome.run("!document.querySelector('.tb-band').checkVisibility()")
    _press(chrome, _target(chrome, ".ql-runs summary", "runs · 2", 44))
    _fit(chrome, width)
    assert chrome.run("""document.querySelector('.ql-runs [aria-current="page"]').innerText""") == current
    _target(chrome, ".ql-runs a", current, 44)
    _press(chrome, _target(chrome, ".ql-runs a", target, 44))


@pytest.mark.parametrize("width", [390, 480])
def test_phone_chooser_switches_to_failed_run_and_back(tmp_path: Path, width: int) -> None:
    with _ticket(tmp_path, width, shared_job=width == 390) as chrome:
        _panel(chrome, width, HASH, LIVE)
        _choose(chrome, width, LIVE, FAILED)
        _panel(chrome, width, FAILED_HASH, FAILED)
        _choose(chrome, width, FAILED, LIVE)
        _panel(chrome, width, HASH, LIVE)
        assert chrome.run("document.querySelector('.ql-runs [aria-current]').textContent") == LIVE


@pytest.mark.parametrize("width", [481, 1440])
def test_band_run_links_switch_runs(tmp_path: Path, width: int) -> None:
    with _ticket(tmp_path, width) as chrome:
        _panel(chrome, width, HASH, LIVE)
        _press(chrome, _target(chrome, "a.tb-pick", FAILED))
        _panel(chrome, width, FAILED_HASH, FAILED)
        _press(chrome, _target(chrome, "a.tb-pick", LIVE))
        _panel(chrome, width, LIVE_HASH, LIVE)


def test_reloaded_report_returns_to_live_via_ticket_crumb(tmp_path: Path) -> None:
    with _ticket(tmp_path, 390, shared_job=True) as chrome:
        _panel(chrome, 390, HASH, LIVE)
        _choose(chrome, 390, LIVE, FAILED)
        _panel(chrome, 390, FAILED_HASH, FAILED)
        chrome.send("Page.reload", chrome.session)
        chrome.wait_for("performance.getEntriesByType('navigation')[0].type === 'reload'", "reloaded ticket")
        _panel(chrome, 390, FAILED_HASH, FAILED)
        assert chrome.run("document.querySelector('.ql-runs [aria-current]').textContent") == FAILED
        _press(chrome, _target(chrome, ".ql-crumbs a", "cleffy#40"))
        _panel(chrome, 390, HASH, LIVE)


def test_single_run_has_no_chooser(tmp_path: Path) -> None:
    with _ticket(tmp_path, 390, history=False) as chrome:
        _panel(chrome, 390, HASH, LIVE)
        assert chrome.run("!document.querySelector('.ql-runs')")
