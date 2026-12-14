from __future__ import annotations

from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_chrome, needs_node
from tests.test_dashboard_qa_run import GRADED, HARNESS, QA_SESSION, RUN_ID, _qa_cell
from tests.test_dashboard_qa_run_phone import LOADED, _phone, _ready
from tests.test_dashboard_story import _patched


@needs_node
def test_rows_run_failed_needs_you_inconclusive_verified_then_not_live(tmp_path: Path) -> None:
    scenarios = GRADED["scenarios"] + [
        {"id": "qa-10", "result": "failed"},
        {"id": "qa-9", "result": "failed"},
        {"id": "qa-6", "result": "inconclusive"},
    ]
    detail = {**GRADED, "scenarios": scenarios, "not_live": [{"criterion": "ac-12"}, *GRADED["not_live"]]}
    (run,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                 f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": detail}})
    assert [row[0] for row in run["rows"]] == [
        "qa-2", "qa-9", "qa-10", "qa-4", "qa-6", "qa-1", "qa-3", "ac-5", "ac-12"]


@needs_node
def test_the_verdict_strip_is_first_in_the_header(tmp_path: Path) -> None:
    harness = _patched(HARNESS, [
        ("        proof: ids['qa-proof']",
         "        header: pick({cls: 'qa-head'}).children[0].html(),\n        proof: ids['qa-proof']"),
    ])
    (run,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                 f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": GRADED}}, harness=harness)
    strip = run["header"]
    assert strip.startswith('<canvas class="px"') and 'data-px="static"' in strip
    assert 'data-tint="#f7768e"' in strip and 'height:14px' in strip


@needs_chrome
@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_proof_label_keeps_its_size_inside_the_heading(tmp_path: Path, width: int, height: int) -> None:
    with _phone(tmp_path, width, height) as chrome:
        _ready(chrome, LOADED)
        assert chrome.run("getComputedStyle(document.querySelector('.qp-head .qa-facts')).fontSize") == "12px"


@needs_chrome
def test_the_selected_row_is_marked_cyan_whatever_its_verdict(tmp_path: Path) -> None:
    with _phone(tmp_path, 1440, 900) as chrome:
        _ready(chrome, LOADED)
        for scenario in ("qa-2", "qa-4", "qa-1"):
            chrome.run(f"[...document.querySelectorAll('.qa-id')].find(n => n.textContent === '{scenario}').click()")
            assert chrome.run("[...document.querySelectorAll('tr.qa-sel>th')].map(n => n.textContent)") == [scenario]
            line = chrome.run("getComputedStyle(document.querySelector('tr.qa-sel>th')).boxShadow")
            assert "rgb(125, 207, 255)" in line and "2px 0px 0px 0px inset" in line


@needs_chrome
def test_the_scenarios_column_is_about_380_at_1440(tmp_path: Path) -> None:
    with _phone(tmp_path, 1440, 900) as chrome:
        _ready(chrome, LOADED)
        width = chrome.run("document.querySelector('.qa-left').getBoundingClientRect().width")
        lines = chrome.run("""
        (() => {
          const range = document.createRange();
          range.selectNodeContents(document.querySelector('.qa-id'));
          return range.getClientRects().length;
        })()
        """)
    assert 340 <= width <= 420
    assert lines == 1


@needs_chrome
def test_sign_off_buttons_align_with_the_waiting_text_at_the_right(tmp_path: Path) -> None:
    with _phone(tmp_path, 1440, 900) as chrome:
        _ready(chrome, LOADED)
        seen = chrome.run("""
        (() => {
          const box = n => n.getBoundingClientRect();
          const wait = box(document.querySelector('.qa-wait'));
          const buttons = [...document.querySelectorAll('.qa-acts button')];
          return {
            aligned: buttons.every(b => box(b).top <= wait.top && wait.bottom <= box(b).bottom),
            right: box(buttons.at(-1)).right === box(document.querySelector('.qa-sign')).right,
            colors: buttons.slice(0, 2).map(b => getComputedStyle(b).color)
          };
        })()
        """)
    assert seen == {"aligned": True, "right": True, "colors": ["rgb(158, 206, 106)", "rgb(255, 158, 100)"]}
