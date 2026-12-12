from __future__ import annotations

from pathlib import Path

import pytest

from tests.dashboard_test_support import CHROME
from tests.test_dashboard_qa_lane import RUN
from tests.test_dashboard_qa_lane_phone import BOX, _lane_page, _ready, _resize
from tests.test_dashboard_qa_run_actions import BUTTONS, HELD, SHOWN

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


def test_at_390_the_sign_off_stacks_and_the_proof_opens_under_its_scenario(tmp_path: Path) -> None:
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
    for (_, above), (_, below) in zip(first["buttons"], first["buttons"][1:]):
        assert below["top"] >= above["bottom"], first
    assert all(abs(b["left"] - first["acts"]["left"]) < 1 and abs(b["width"] - first["acts"]["width"]) < 1
               for _, b in first["buttons"]), first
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
