"""The replay lane's header, lane tabs and side column match the QaLane board in headless Chrome (#5371)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

import tests.test_dashboard_qa_lane_phone as phone
from tests.dashboard_test_support import CHROME
from tests.test_dashboard_qa_lane import JOB, LANE, REPLAY, _frame
from tests.test_dashboard_qa_lane_phone import _lane_page, _ready

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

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
  chips: view.querySelectorAll('.ql-head-replay .chip.bad').length,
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
    assert seen["bar"] == [GREEN, RED, GREEN, AMBER], seen
    assert "verdicts arrive" not in seen["right"] and "41s" in seen["right"], seen
    assert seen["plan"] == "Plan4 of 4 done", seen
    assert seen["transcript"] == ["full transcript", phone.LANE_HASH.split("&qa=")[0] + "&job=" + JOB_ID], seen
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
    monkeypatch.setattr(phone, "QA_SESSION", {"body": {"signed_in": False, "qa_detail": True}})
    with _lane_page(tmp_path, 1280, 900, REPLAY, _reported_records()) as chrome:
        _ready(chrome, "!!document.querySelector('#tk-view button')")
        seen = chrome.run(SIGNED_OUT)
    assert seen == ["Sign in to watch this lane.", "Sign in with GitHub", "qa-act", "rgb(19, 20, 28)", GREY], seen
