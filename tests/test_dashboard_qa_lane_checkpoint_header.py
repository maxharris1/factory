"""The checkpoint lane's header and selection against the QaCloud board at 1440 (#5379)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.dashboard_test_support import CHROME
from tests.test_dashboard_qa_lane_checkpoints import CLOUD, RUNNING, _checkpoint, _end
from tests.test_dashboard_qa_lane_phone import BOX, _checkpoint_records, _lane_page, _ready

pytestmark = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")

ACCENT, BAD, WARN, PANEL_HI = "rgb(125, 207, 255)", "rgb(247, 118, 142)", "rgb(255, 158, 100)", "rgb(36, 40, 59)"
LIVE = {**RUNNING, "lanes": [CLOUD]}

SEEN = BOX + r"""
const view = document.getElementById('tk-view'), head = view.querySelector('.ql-head');
const css = n => getComputedStyle(n), top = head.querySelector('.ql-top'), title = head.querySelector('h2');
const words = [...top.children].map(n => [n.textContent, box(n).left, css(n).fontWeight, css(n).borderTopWidth]);
const bar = head.querySelector('.qc-bar'), cells = [...bar.children].map(box);
const open = [...head.querySelectorAll('a')].find(a => a.textContent === 'Open cloud session ↗' && a.checkVisibility());
const sel = view.querySelector('tr.qa-sel'), shot = view.querySelector('.qa-left .qc-shot');
const table = view.querySelector('.qc-table').closest('.qa-panel'), side = view.querySelector('.qa-left');
return {
  head: box(head), strip: box(head.querySelector('.ql-strip')), words, title: box(title),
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


def _seen(chrome) -> dict:
    return chrome.run(SEEN)


def test_header_and_selection_match_the_board_at_1440(tmp_path: Path) -> None:
    with _lane_page(tmp_path, 1440, 900, LIVE, _checkpoint_records()) as chrome:
        _ready(chrome, "!!document.querySelector('tr.qa-sel') && !!document.querySelector('.qa-left .qc-shot img')")
        failed = _seen(chrome)
        chrome.run("document.querySelector('tr.qa-row').click()")
        _ready(chrome, "document.querySelector('tr.qa-sel th').textContent === 'qa-1'")
        verified = _seen(chrome)
    seen = failed
    assert abs(seen["strip"]["top"] - seen["head"]["top"]) < 1 and seen["strip"]["height"] == 14, seen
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
    assert width == "1px" and color == ACCENT and text == ACCENT, seen["open"]
    assert out["right"] > seen["head"]["right"] - 40, (out, seen["head"])
    assert abs((out["top"] + out["bottom"]) / 2 - (seen["main"]["top"] + seen["main"]["bottom"]) / 2) < 1, seen
    assert seen["selected"][:2] == ["qa-2", PANEL_HI] and ACCENT + " 2px 0px 0px 0px inset" in seen["selected"][2], seen
    assert PANEL_HI not in seen["others"], seen
    assert seen["shot"] == BAD + " 0px 0px 0px 1px", seen
    assert seen["table"]["top"] - seen["head"]["bottom"] == 14, seen
    assert seen["side"]["left"] - seen["table"]["right"] == 14, seen
    assert verified["selected"][:2] == ["qa-1", PANEL_HI] and ACCENT in verified["selected"][2], verified
    assert verified["shot"] == "none", verified


def test_needs_you_checkpoint_has_an_orange_outline(tmp_path: Path) -> None:
    records = [_end(1, "s-1", "needs-human")[1], _checkpoint(2, "s-1")[1]]
    with _lane_page(tmp_path, 1440, 900, LIVE, records) as chrome:
        _ready(chrome, "!!document.querySelector('.qa-left .qc-shot img')")
        seen = _seen(chrome)
    assert seen["selected"][0] == "qa-1" and seen["shot"] == WARN + " 0px 0px 0px 1px", seen
