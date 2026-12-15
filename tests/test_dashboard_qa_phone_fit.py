"""The QA run and replay lane views at phone width (#5382)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import test_dashboard_qa_lane_phone as lane_phone
from tests.dashboard_test_support import CHROME
from tests.test_dashboard_qa_lane import LANE, REPLAY, RUN
from tests.test_dashboard_qa_lane_phone import BOX, LAYOUT, _lane_page, _ready, _replay_records
from tests.test_dashboard_qa_run_actions import BUTTONS, HELD, SHOWN

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

DETAIL = {**SHOWN, "round": 1}
RUN_LOADED = "!!document.querySelector('#qa-proof .qp-lab') && !!document.querySelector('.qa-acts .qa-act')"
LANE_LOADED = "document.querySelectorAll('.ql-shot').length === 12 && " \
              "document.querySelectorAll('.ql-words p').length === 30 && !!document.querySelector('.ql-plan li')"

RUN_PHONE = BOX + r"""
const view = document.getElementById('tk-view'), crumbs = view.querySelector('.ql-crumbs');
const acts = view.querySelector('.qa-acts');
return {
  page: document.scrollingElement.scrollWidth,
  crumbs: [crumbs.textContent, box(crumbs).height, crumbs.querySelectorAll('a').length],
  current: crumbs.querySelector('[aria-current]').textContent,
  first: view.firstElementChild === crumbs,
  band: document.querySelector('.tb-band').checkVisibility(),
  acts: box(acts), buttons: [...acts.querySelectorAll('.qa-act')].map(b => [b.textContent, box(b)]),
  strip: box(view.querySelector('.qa-head>.px')).height,
}; })()
"""


def _run(tmp_path: Path, width: int = 390, height: int = 844, ticket: dict = HELD):
    return _lane_page(tmp_path, width, height, DETAIL, [], hash=RUN, ticket=ticket)


def test_qa_run_at_390_is_a_crumb_line_and_a_two_up_sign_off(tmp_path: Path) -> None:
    with _run(tmp_path) as chrome:
        _ready(chrome, RUN_LOADED)
        seen = chrome.run(RUN_PHONE)
    assert seen["crumbs"] == ["cleffy#40 · qa 1", 32, 2] and seen["current"] == "qa 1" and seen["first"], seen
    assert not seen["band"] and seen["page"] <= 390, seen
    (merge, a), (ask, b), (rerun, c) = seen["buttons"]
    assert [merge, ask, rerun] == BUTTONS, seen
    assert a["top"] == b["top"] and a["right"] < b["left"] and abs(a["width"] - b["width"]) < 1, seen
    assert c["top"] >= a["bottom"] and abs(c["left"] - seen["acts"]["left"]) < 1, seen
    assert abs(c["width"] - seen["acts"]["width"]) < 1, seen
    assert all(box["height"] >= 44 for _, box in seen["buttons"]), seen
    assert seen["strip"] == 12, seen


def test_a_lone_sign_off_button_spans_the_row_at_390(tmp_path: Path) -> None:
    with _run(tmp_path, ticket={**HELD, "actions": ["waive-qa"]}) as chrome:
        _ready(chrome, RUN_LOADED)
        seen = chrome.run(RUN_PHONE)
    assert [b[0] for b in seen["buttons"]] == ["Waive QA"], seen
    assert abs(seen["buttons"][0][1]["width"] - seen["acts"]["width"]) < 1, seen


LANE_PHONE = BOX + r"""
const view = document.getElementById('tk-view'), crumbs = view.querySelector('.ql-crumbs');
const area = view.querySelector('.ql-replay'), strip = view.querySelector('.ql-shots');
const words = [...view.querySelectorAll('h2')].find(h => h.textContent.startsWith('In its own words'));
const shots = [...strip.querySelectorAll('.ql-shot')], outer = box(strip);
const seen = {
  page: document.scrollingElement.scrollWidth, area: box(area), below: box(view.querySelector('.ql-screen')).bottom,
  crumbs: [crumbs.textContent, box(crumbs).height], here: crumbs.querySelector('[aria-current]').getAttribute('href'),
  strip: outer, words: box(words), head: box(view.querySelector('.ql-head .ql-strip')).height,
  inside: shots.every(s => (r => r.top >= outer.top - 0.5 && r.bottom <= outer.bottom + 0.5)(box(s))),
  hits: shots.map(box).filter(r => r.left >= outer.left && r.right <= outer.right)
    .map((r, i, all) => (n => !!n && !!n.closest('.ql-shot'))(document.elementFromPoint((r.left + r.right) / 2,
                                                                                       (r.top + r.bottom) / 2))),
};
area.scrollTop = area.scrollHeight;
seen.scrolled = area.scrollTop;
seen.screen = box(view.querySelector('.ql-screen'));
return seen; })()
"""


@pytest.mark.parametrize("opened_at", [390, 1440])
def test_replay_lane_at_390_counts_lanes_and_keeps_thumbnails_above_the_words(tmp_path: Path, opened_at: int) -> None:
    with _lane_page(tmp_path, opened_at, 844, REPLAY, _replay_records()) as chrome:
        _ready(chrome, LANE_LOADED)
        if opened_at != 390:
            lane_phone._resize(chrome, 390, 844)
            _ready(chrome, "window.innerWidth === 390")
            chrome.run(lane_phone.FRAMES)
        seen = chrome.run(LANE_PHONE)
    assert seen["crumbs"] == ["cleffy#40 · qa 1 · lane 1 of 2", 32] and seen["page"] <= 390, seen
    assert seen["head"] == 12, seen
    assert seen["inside"] and seen["strip"]["bottom"] <= seen["words"]["top"], seen
    assert seen["below"] <= seen["strip"]["top"] and seen["strip"]["bottom"] <= seen["area"]["bottom"], seen
    assert len(seen["hits"]) >= 2 and all(seen["hits"]), seen
    assert seen["scrolled"] > 0 and seen["screen"]["top"] >= 0 and seen["screen"]["bottom"] <= 844, seen


def test_crumb_never_counts_past_the_lane_total(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_phone, "QA_RUN", {**lane_phone.QA_RUN, "lanes": 1, "lane_nos": [3]})
    lone = {**REPLAY, "lanes": [{**LANE, "lane_no": 3}]}
    with _lane_page(tmp_path, 390, 844, lone, _replay_records(), hash=RUN + "&lane=3") as chrome:
        _ready(chrome, LANE_LOADED)
        seen = chrome.run(LANE_PHONE)
    assert seen["crumbs"][0] == "cleffy#40 · qa 1 · lane 1 of 1" and seen["here"].endswith("&lane=3"), seen


TARGETS = r"""(() => {
const view = document.getElementById('tk-view'), tall = n => [n.textContent, n.getBoundingClientRect().height];
return {
  offers: [...view.querySelectorAll('.qa-lanes a.qa-offer')].map(tall),
  live: [...view.querySelectorAll('.ql-legend .ql-btn')].map(tall),
  plan: [...view.querySelectorAll('.ql-plan li')].map(tall),
}; })()
"""


def test_tap_targets_are_44px_at_390(tmp_path: Path) -> None:
    with _run(tmp_path / "run") as chrome:
        _ready(chrome, RUN_LOADED)
        run = chrome.run(TARGETS)
    with _lane_page(tmp_path / "lane", 390, 844, REPLAY, _replay_records()) as chrome:
        _ready(chrome, LANE_LOADED)
        lane = chrome.run(TARGETS)
    assert [o[0] for o in run["offers"]] == ["replay", "cloud session ↗"], run
    assert [b[0] for b in lane["live"]] == ["LIVE"] and len(lane["plan"]) == 4, lane
    assert all(height >= 44 for _, height in run["offers"] + lane["live"] + lane["plan"]), (run, lane)


PLAN_JUMPS = r"""(() => {
return [...document.querySelectorAll('.ql-plan li')].map(row => {
  row.scrollIntoView({block: 'end'});
  const r = row.getBoundingClientRect(), jump = row.querySelector('.ql-jump');
  if (!jump) return [row.textContent, null];
  const x = (b => (b.left + b.right) / 2)(jump.getBoundingClientRect());
  const hit = y => document.elementFromPoint(x, y)?.closest('.ql-jump') === jump;
  return [jump.textContent, jump.getBoundingClientRect().height, hit(r.top + 1), hit(r.bottom - 1)];
}); })()
"""


def test_each_plan_jump_button_is_44px_tall_edge_to_edge_at_390(tmp_path: Path) -> None:
    with _lane_page(tmp_path, 390, 844, REPLAY, lane_phone._reported_records()) as chrome:
        _ready(chrome, "document.querySelectorAll('.ql-plan .ql-jump').length === 3")
        jumps = [j for j in chrome.run(PLAN_JUMPS) if j[1] is not None]
    assert [j[0] for j in jumps] == ["qa-1", "qa-2", "qa-3"], jumps
    assert all(height >= 44 and top and bottom for _, height, top, bottom in jumps), jumps


RUN_DESKTOP = r"""(() => {
const view = document.getElementById('tk-view'), crumbs = view.querySelectorAll('.ql-crumbs');
const capture = () => [...view.querySelectorAll('*')].filter(n => n.checkVisibility())
  .map(n => [n.tagName, n.className, ...Object.values(n.getBoundingClientRect().toJSON()).map(Math.round)]);
const tall = sel => [...view.querySelectorAll(sel)].map(n => n.getBoundingClientRect().height);
const before = capture(), facts = {
  crumbs: [...crumbs].map(n => n.checkVisibility()), band: document.querySelector('.tb-band').checkVisibility(),
  acts: getComputedStyle(view.querySelector('.qa-acts')).display,
  tops: [...new Set([...view.querySelectorAll('.qa-acts .qa-act')].map(b => b.getBoundingClientRect().top))].length,
  buttons: tall('.qa-acts .qa-act'), offers: tall('.qa-lanes a.qa-offer'),
  strip: view.querySelector('.qa-head>.px').getBoundingClientRect().height,
};
crumbs.forEach(n => n.remove());
return {facts, same: JSON.stringify(before) === JSON.stringify(capture()), count: before.length};
})()
"""


def test_qa_run_is_unchanged_at_1440(tmp_path: Path) -> None:
    with _run(tmp_path, 1440, 900) as chrome:
        _ready(chrome, RUN_LOADED)
        seen = chrome.run(RUN_DESKTOP)
    assert seen["same"] and seen["count"] > 20, seen
    assert seen["facts"] == {"crumbs": [False], "band": True, "acts": "flex", "tops": 1, "buttons": [32, 32, 32],
                             "offers": [18, 18], "strip": 14}, seen


def test_replay_lane_is_unchanged_at_1440(tmp_path: Path) -> None:
    with _lane_page(tmp_path, 1440, 900, REPLAY, _replay_records()) as chrome:
        _ready(chrome, LANE_LOADED)
        seen = chrome.run(LAYOUT)
        heights = chrome.run(TARGETS)
    facts = seen["facts"]
    assert seen["same"] and facts["crumbs"] == [False] and facts["lanes"] == [True] and facts["band"], seen
    assert [h for _, h in heights["live"]] == [24] and all(h < 44 for _, h in heights["plan"]), heights
