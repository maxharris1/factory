from __future__ import annotations

import contextlib
import functools
import http.server
import json
import threading
from pathlib import Path

import pytest

from lib.dashboard import render_pages, tickets_json
from scripts import verify_dashboard
from tests.dashboard_test_support import CHROME, _Chrome, publish_assets
from tests.test_dashboard_qa_lane import RUN
from tests.test_dashboard_qa_lane_checkpoints import CLOUD, RUNNING
from tests.test_dashboard_qa_lane_phone import BOX, _checkpoint_records, _handler, _lane_page, _ready, _resize
from tests.test_dashboard_qa_run import GRADED
from tests.test_dashboard_qa_run_actions import BUTTONS, HELD, SHOWN
from tests.test_dashboard_ticket_view import ACTIVE, HASH, OTHER, _qa_snapshot
from tests.test_qa_dashboard_lane import _load_lane, boot, ready_url

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

LONG = "When the reader pages forward " + "and back again " * 18
DETAIL = {**SHOWN, "scenarios": SHOWN["scenarios"] + [
    {"id": "qa-5", "criterion": "ac-6", "pass_test": LONG, "result": "verified"}]}
LOADED = "!!document.querySelector('#qa-proof .qp-lab') && !!document.querySelector('.qa-acts')"

PHONE = BOX + r"""
const view = document.getElementById('tk-view'), acts = document.querySelector('.qa-acts');
const row = id => [...view.querySelectorAll('tr.qa-row')].find(tr => tr.querySelector('th').textContent === id);
const proofs = view.querySelectorAll('#qa-proof'), proof = proofs[0], open = proof && proof.closest('tr.qa-open');
const long = row('qa-5');
return {
  page: document.scrollingElement.scrollWidth,
  acts: box(acts), buttons: [...acts.querySelectorAll('.qa-act')].map(b => [b.textContent, box(b)]),
  proofs: proofs.length, heading: proof.querySelector('.qa-h').textContent,
  after: open && open.previousElementSibling.querySelector('th').textContent,
  labels: [...proof.querySelectorAll('.qp-lab')].slice(0, 2).map(n => n.textContent),
  rowBottom: open && box(open.previousElementSibling).bottom, proofTop: box(proof).top,
  long: {row: box(long), id: box(long.querySelector('th')), word: box(long.querySelector('.qa-word'))},
}; })()
"""


def _phone(tmp_path: Path, width: int = 390, height: int = 844):
    return _lane_page(tmp_path, width, height, DETAIL, [], hash=RUN, ticket=HELD)


def test_at_390_the_sign_off_is_two_up_and_the_proof_opens_under_its_scenario(tmp_path: Path) -> None:
    with _phone(tmp_path) as chrome:
        _ready(chrome, LOADED)
        first = chrome.run(PHONE)
        tapped = chrome.run("(() => { const tr = [...document.querySelectorAll('tr.qa-row')]"
                            ".find(tr => tr.querySelector('th').textContent === 'qa-4'); tr.scrollIntoView(); "
                            "const top = tr.getBoundingClientRect().top; tr.click(); return top; })()")
        _ready(chrome, "document.querySelector('#qa-proof .qa-h').textContent.startsWith('qa-4')")
        picked = chrome.run(PHONE)
        moved = chrome.run("document.querySelector('tr.qa-sel').getBoundingClientRect().top") - tapped
    assert first["page"] <= 390, first
    assert [b[0] for b in first["buttons"]] == BUTTONS, first
    (_, merge), (_, ask), (_, rerun) = first["buttons"]
    assert merge["top"] == ask["top"] and merge["right"] < ask["left"] and rerun["top"] >= merge["bottom"], first
    assert abs(rerun["left"] - first["acts"]["left"]) < 1 and abs(rerun["width"] - first["acts"]["width"]) < 1, first
    assert first["proofs"] == 1 and first["after"] == "qa-2" and first["heading"].startswith("qa-2"), first
    assert first["labels"] == ["should", "saw, in its own words"], first
    assert 0 <= first["proofTop"] - first["rowBottom"] < 1, first
    assert first["long"]["row"]["right"] <= 390 and first["long"]["word"]["top"] == first["long"]["id"]["top"], first
    assert picked["proofs"] == 1 and picked["after"] == "qa-4" and picked["heading"].startswith("qa-4"), picked
    assert picked["page"] <= 390 and abs(moved) < 1, (moved, picked)


TALL = r"""
(() => {
  const view = document.getElementById('tk-view'), shown = n => n.checkVisibility();
  const boxes = ['qa-ask-box', 'qa-rule-box'].map(cls => {
    const n = view.querySelector('.' + cls);
    return [n.getBoundingClientRect().width, n.parentNode.getBoundingClientRect().width, getComputedStyle(n).fontSize];
  });
  return {
    page: document.scrollingElement.scrollWidth,
    buttons: [...view.querySelectorAll('button')].filter(shown).map(b => [b.textContent, b.getBoundingClientRect().height]),
    rows: [...view.querySelectorAll('tr.qa-row')].map(tr => [tr.querySelector('th').textContent, tr.getBoundingClientRect().height]),
    boxes,
  };
})()
"""


def _click(chrome, text: str) -> None:
    chrome.run(f"[...document.querySelectorAll('#tk-view button')].find(b => b.textContent === {text!r}).click()")


def test_at_390_every_button_and_scenario_item_is_44px_tall(tmp_path: Path) -> None:
    with _phone(tmp_path) as chrome:
        _ready(chrome, LOADED)
        _click(chrome, "Request changes…")
        _ready(chrome, "!!document.querySelector('.qa-ask-box')")
        chrome.run("(() => { const n = document.querySelector('.qa-note-in'); n.value = 'Counter is wrong'; "
                   "n.dispatchEvent(new Event('input')); return true; })()")
        _click(chrome, "Add to request changes")
        _ready(chrome, "!!document.querySelector('.qa-drop')")
        _click(chrome, "Wrong…")
        _ready(chrome, "!!document.querySelector('.qa-rule-box')")
        seen = chrome.run(TALL)
    names = [b[0] for b in seen["buttons"]]
    for name in BUTTONS + ["Send", "Add to request changes", "Remove", "Right", "Wrong…"]:
        assert name in names, seen
    assert all(height >= 44 for _, height in seen["buttons"]), seen
    assert len(seen["rows"]) == 6 and all(height >= 44 for _, height in seen["rows"]), seen
    assert all(abs(width - panel) < 1 and size == "16px" for width, panel, size in seen["boxes"]), seen
    assert seen["page"] <= 390, seen


DESKTOP = r"""
(() => {
  const view = document.getElementById('tk-view'), proof = document.getElementById('qa-proof');
  return {
    open: view.querySelectorAll('tr.qa-open').length,
    side: proof.parentNode.classList.contains('qa-cols'),
    columns: getComputedStyle(view.querySelector('.qa-cols')).gridTemplateColumns.split(' ').length,
    thead: view.querySelector('.qa-table thead').checkVisibility(),
    direction: getComputedStyle(view.querySelector('.qa-acts')).flexDirection,
    heights: [...view.querySelectorAll('.qa-acts .qa-act')].map(b => b.getBoundingClientRect().height),
  };
})()
"""


def test_at_1280_the_proof_stays_in_the_side_column(tmp_path: Path) -> None:
    with _phone(tmp_path, 1280, 900) as chrome:
        _ready(chrome, LOADED)
        seen = chrome.run(DESKTOP)
    assert seen == {"open": 0, "side": True, "columns": 2, "thead": True, "direction": "row",
                    "heights": [32, 32, 32]}, seen


INLINE = "!!document.querySelector('tr.qa-open #qa-proof')"
SIDE = "!!document.querySelector('.qa-cols > #qa-proof') && !document.querySelector('tr.qa-open')"


def test_the_proof_follows_the_breakpoint(tmp_path: Path) -> None:
    with _phone(tmp_path) as chrome:
        _ready(chrome, LOADED + " && " + INLINE)
        _resize(chrome, 1280, 900)
        _ready(chrome, SIDE)
        _resize(chrome, 390, 844)
        _ready(chrome, INLINE)


BLOCKED_PROBE = r"""(() => {
  const rect = el => {
    const r = el.getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
  };
  const head = document.querySelector('#tk-view .qa-head');
  const facts = head && head.querySelector('.qa-facts');
  const says = head && head.querySelector('.qa-says');
  const note = head && head.querySelector('.qa-route-note');
  const lanes = document.querySelector('#tk-view .qa-lanes');
  const laneRows = [...document.querySelectorAll('#tk-view .qa-lanes .qa-lane')];
  if (!head || !facts || !says || !note || !lanes || !laneRows.length) return null;
  const textRects = el => {
    const out = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!node.textContent.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const r = range.getBoundingClientRect();
      out.push({text: node.textContent.trim(), left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                width: r.width, height: r.height});
    }
    return out;
  };
  return {
    pathname: location.pathname,
    innerWidth: window.innerWidth,
    scrollWidth: document.scrollingElement.scrollWidth,
    headText: head.innerText,
    lanesText: lanes.innerText,
    tableRows: document.querySelectorAll('#tk-view tr.qa-row').length,
    head: rect(head),
    facts: rect(facts),
    says: rect(says),
    note: rect(note),
    laneBoxes: laneRows.map(rect),
    textBounds: [...textRects(facts), ...textRects(note), ...laneRows.flatMap(textRects)],
  };
})()"""


@pytest.mark.parametrize(("width", "height"), [(390, 844), (1440, 900)], ids=["390x844", "1440x900"])
def test_blocked_fallback_run_reads_in_order_and_switches_to_failed_proof(
        tmp_path: Path, width: int, height: int) -> None:
    lane = _load_lane()
    process = boot(tmp_path)
    try:
        origin = ready_url(process).rstrip("/")
        with verify_dashboard.chrome(Path(CHROME), (width, height), 30) as browser:
            browser.send("Page.navigate", url=f"{origin}/session-drawer/")
            live_job = browser.wait(
                r"document.querySelector('#drawer-jobs')?.textContent.match(/live:\s*(\w+)/)?.[1]", "live job"
            )
            blocked_run = browser.wait("document.querySelector('#drawer-qa-blocked')?.textContent.trim()", "blocked run")
            assert blocked_run == lane.HELD_BLOCKED_RUN
            browser.click(verify_dashboard.by_text("a", "Open the Floor"), "Open the Floor")
            browser.wait(verify_dashboard.DASHBOARD_READY, "Floor live")
            browser.click(f"document.querySelector('a.tile[href$=\"&job={live_job}\"]')", "live job tile")
            browser.click(verify_dashboard.by_text("#run-thread button", "Sign in with GitHub"), "Sign in with GitHub")
            browser.wait(
                "document.querySelector('#run-thread')?.innerText.includes('qa-approver')"
                " && document.querySelector('#run-head .sd-badge')?.textContent.trim() === 'LIVE'",
                "signed in",
            )

            browser.send("Page.navigate", url=f"{origin}/ticket.html#t=maxharris1%2Ffactory%237&qa={blocked_run}")
            browser.wait(verify_dashboard.DASHBOARD_READY, "blocked run page ready")
            seen = browser.wait(BLOCKED_PROBE, "blocked run route and refusal")

            assert seen["pathname"] == "/ticket.html"
            assert seen["scrollWidth"] <= width, seen
            assert seen["tableRows"] == 0, seen
            sequence = [
                "Cursor first",
                "usage limit",
                "Claude fallback",
                "Claude refused the workspace before accepting the run.",
                "No tests ran (0 scenarios executed).",
            ]
            offsets = [seen["headText"].index(part) for part in sequence]
            assert offsets == sorted(offsets), (offsets, seen["headText"])
            assert "1 · this change · gap · Cursor → Claude · usage limit" in seen["lanesText"]
            assert "launch-failed:LaunchFailed" in seen["lanesText"]
            for name in ("head", "facts", "says", "note"):
                box = seen[name]
                assert box["width"] > 0 and box["height"] > 0, (name, box)
                assert 0 <= box["left"] and box["right"] <= width + 0.5, (name, box)
            assert seen["facts"]["right"] <= seen["head"]["right"] + 0.5
            assert seen["note"]["right"] <= seen["head"]["right"] + 0.5
            for item in seen["textBounds"]:
                assert item["width"] > 0 and item["height"] > 0, item
                assert 0 <= item["left"] and item["right"] <= width + 0.5, item

            if width >= 900:
                browser.click(verify_dashboard.by_text("a.tb-pick", verify_dashboard.FAILED_QA_CELL), "failed run cell")
            else:
                browser.send("Page.navigate", url=f"{origin}/ticket.html#t=maxharris1%2Ffactory%237&qa={lane.HELD_QA_RUN}")
            proof = browser.wait(verify_dashboard.SETTLED_PROOF, "failed run proof")
            assert (proof["selected"], proof["proof"], proof["criterion"]) == ("qa-2", "qa-2", "ac-2")
            failed_view = browser.evaluate(
                "({text: document.getElementById('tk-view').innerText, "
                "scrollWidth: document.scrollingElement.scrollWidth})"
            )
            assert failed_view["scrollWidth"] <= width, failed_view
            assert "local-docker · full · 2 lanes" in failed_view["text"]
            assert "Criterion 2 reads as the brief says." in failed_view["text"]
            for leaked in ("Cursor first", "usage limit", "Claude fallback", "refused the workspace",
                           "No tests ran", "0 scenarios executed", "Cursor → Claude"):
                assert leaked not in failed_view["text"], leaked
            assert browser.events == [], browser.events
    finally:
        process.kill()
        process.wait(timeout=10)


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
