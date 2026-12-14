from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from tests.dashboard_test_support import needs_chrome, needs_node
from tests.test_dashboard_qa_lane import RUN
from tests.test_dashboard_qa_lane_phone import _lane_page, _ready
from tests.test_dashboard_qa_proof import FAILED, NEEDS_YOU, PROOF, _file, _output
from tests.test_dashboard_qa_run import GRADED, QA_SESSION, RUN_ID, _qa_cell
from tests.test_dashboard_qa_run_actions import HELD, SHOWN
from tests.test_qa_cloud_checkpoints import png

LANE = f"/qa/runs/{RUN_ID}/lane-1/"
READY = "!!document.querySelector('#qa-proof .qp-pre') && !!document.querySelector('#qa-proof img')"


def _rich_detail(*, with_shot: bool = True, with_evidence: bool = False) -> dict:
    failed_files = [
        *([_file("qa-2/after-screenshot.png", 2048, kind="image")] if with_shot else []),
        _output("qa-2"),
        _file("qa-2/video.webm", 2_202_009, kind="video"),
        _file("qa-2/trace.zip", 3_565_158, kind="trace"),
    ]
    failed = {**FAILED, "files": failed_files}
    needs_you = {**NEEDS_YOU, "files": [_file("qa-4/after-screenshot.png", 3072, kind="image"), _output("qa-4")]}
    detail = {
        **SHOWN,
        "design_refs": PROOF["design_refs"],
        "lanes": PROOF["lanes"],
        "scenarios": [GRADED["scenarios"][0], failed, GRADED["scenarios"][2], needs_you],
    }
    if with_evidence:
        detail["evidence"] = {
            "scenarios": [
                {
                    "id": "qa-2",
                    "tested_head_parts": SHOWN["head_parts"],
                    "tested_head_short": SHOWN["head_sha_short"],
                    "claim": failed["pass_test"],
                    "observations": {"head": failed["observed"], "base": None},
                    "before": {"available": False, "unavailable_reason": "base lane evidence manifest missing"},
                    "after": {**failed_files[0], "available": True} if with_shot else {"available": False},
                    "visual": None,
                },
            ],
        }
    return detail


def _plant_evidence(tmp_path: Path) -> None:
    for sid in ("qa-2", "qa-4"):
        folder = tmp_path / "site" / LANE.lstrip("/") / sid
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "after-screenshot.png").write_bytes(png(800, 450))
        (folder / "pass-test-output.txt").write_text(f"{sid} pass test: 1 passed\n", encoding="utf-8")


@contextlib.contextmanager
def _proof_page(tmp_path: Path, width: int, height: int, *, with_shot: bool = True, with_evidence: bool = False):
    detail = _rich_detail(with_shot=with_shot, with_evidence=with_evidence)
    with _lane_page(tmp_path, width, height, detail, [], hash=RUN, ticket=HELD) as chrome:
        _plant_evidence(tmp_path)
        chrome.send("Page.reload", chrome.session)
        _ready(chrome, "document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'")
        chrome.run("document.fonts.ready.then(() => true)")
        if with_shot:
            _ready(chrome, READY + " && document.querySelector('#qa-proof img').naturalWidth === 800")
        else:
            _ready(chrome, "!!document.querySelector('#qa-proof .qp-pre')")
        yield chrome


@needs_node
def test_note_input_has_board_placeholder_and_aria_label(tmp_path: Path) -> None:
    (strip,) = _qa_cell(
        tmp_path,
        {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": _rich_detail()}},
        ticket=HELD,
    )
    proof = strip["proof"]
    assert 'placeholder="Your note on this scenario"' in proof
    assert 'aria-label="Your note on this scenario"' in proof


@needs_chrome
@pytest.mark.parametrize("with_evidence", [False, True], ids=["plain", "with-evidence-no-before"])
def test_proof_panel_lays_out_heading_words_media_and_findings_at_1440(tmp_path: Path, with_evidence: bool) -> None:
    with _proof_page(tmp_path, 1440, 900, with_evidence=with_evidence) as chrome:
        seen = chrome.run("""
        (() => {
          const box = n => { const r = n.getBoundingClientRect();
            return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height}; };
          const proof = document.getElementById('qa-proof');
          const head = proof.querySelector('.qp-head');
          const id = head.querySelector('.qa-h');
          const title = head.querySelector('.qp-title');
          const chips = [...head.querySelectorAll('.chip')];
          const [should, saw] = [...proof.querySelector('.qp-pair').querySelectorAll(':scope > .qp-block')];
          const shot = proof.querySelector('.qp-shot');
          const frame = shot.querySelector('.qp-frame');
          const img = frame.querySelector('img');
          const cap = shot.querySelector('figcaption');
          const stack = proof.querySelector('.qp-stack');
          const output = stack.querySelector('.qp-block');
          const files = stack.querySelector('.qp-files');
          const finding = proof.querySelector('.qp-finding');
          const note = proof.querySelector('.qa-note-in');
          return {
            id: id.textContent,
            idSize: getComputedStyle(id).fontSize,
            title: title.textContent,
            titleSize: getComputedStyle(title).fontSize,
            chips: chips.map(c => c.textContent),
            chipTops: [...new Set(chips.map(c => Math.round(box(c).top)))],
            should: box(should),
            saw: box(saw),
            shot: box(shot),
            frameOutline: getComputedStyle(frame).boxShadow,
            imgRect: box(img),
            naturalRatio: img.naturalWidth / img.naturalHeight,
            cap: cap && cap.textContent,
            capBelowFrame: cap && box(cap).top >= box(frame).bottom - 1,
            stack: box(stack),
            output: box(output),
            files: box(files),
            finding: box(finding),
            placeholder: note.getAttribute('placeholder'),
            ariaLabel: note.getAttribute('aria-label'),
            scrollWidth: document.scrollingElement.scrollWidth,
          };
        })()
        """)
    assert seen["id"] == "qa-2 · ac-2" and seen["idSize"] == "12px"
    assert seen["title"] == "On the last page, Next is disabled" and seen["titleSize"] == "18px"
    assert seen["chips"] == ["failed twice", "passes without this change"]
    assert len(seen["chipTops"]) == 1
    assert abs(seen["should"]["top"] - seen["saw"]["top"]) <= 1
    assert abs(seen["should"]["width"] - seen["saw"]["width"]) <= 1
    assert seen["saw"]["left"] > seen["should"]["right"]
    assert abs(seen["shot"]["top"] - seen["stack"]["top"]) <= 1
    assert seen["stack"]["left"] > seen["shot"]["right"]
    assert abs(seen["shot"]["width"] - seen["stack"]["width"]) <= 1
    assert "rgb(247, 118, 142)" in seen["frameOutline"]
    assert seen["cap"] == "After the last step · 2.0 KB" and seen["capBelowFrame"] is True
    rendered_ratio = seen["imgRect"]["width"] / seen["imgRect"]["height"]
    assert abs(rendered_ratio - seen["naturalRatio"]) < 0.02
    assert seen["files"]["top"] >= seen["output"]["bottom"]
    assert seen["finding"]["top"] >= max(seen["shot"]["bottom"], seen["stack"]["bottom"])
    assert seen["placeholder"] == "Your note on this scenario"
    assert seen["ariaLabel"] == "Your note on this scenario"
    assert seen["scrollWidth"] <= 1440


@needs_chrome
def test_needs_you_scenario_shows_orange_chip_and_orange_screenshot_outline(tmp_path: Path) -> None:
    with _proof_page(tmp_path, 1440, 900) as chrome:
        chrome.run("[...document.querySelectorAll('.qa-id')].find(n => n.textContent === 'qa-4').click()")
        _ready(chrome, "document.querySelector('#qa-proof .qa-h').textContent === 'qa-4 · ac-4'")
        seen = chrome.run("""
        (() => {
          const chip = document.querySelector('#qa-proof .qp-head .chip');
          const frame = document.querySelector('#qa-proof .qp-frame');
          return {
            chipText: chip && chip.textContent,
            chipColor: chip && getComputedStyle(chip).color,
            frameOutline: frame && getComputedStyle(frame).boxShadow,
          };
        })()
        """)
    assert seen["chipText"] == "needs you"
    assert seen["chipColor"] == "rgb(255, 158, 100)"
    assert "rgb(255, 158, 100)" in seen["frameOutline"]


@needs_chrome
def test_without_a_screenshot_the_output_and_files_take_full_width(tmp_path: Path) -> None:
    with _proof_page(tmp_path, 1440, 900, with_shot=False) as chrome:
        seen = chrome.run("""
        (() => {
          const proof = document.getElementById('qa-proof');
          const words = proof.querySelector('.qp-pair').getBoundingClientRect();
          const stack = proof.querySelector('.qp-stack').getBoundingClientRect();
          return {
            shots: proof.querySelectorAll('.qp-shot').length,
            wordsWidth: words.width,
            stackWidth: stack.width,
          };
        })()
        """)
    assert seen["shots"] == 0
    assert abs(seen["stackWidth"] - seen["wordsWidth"]) <= 1


@needs_chrome
def test_at_1000px_the_rows_stack_with_no_sideways_scroll(tmp_path: Path) -> None:
    with _proof_page(tmp_path, 1000, 900) as chrome:
        seen = chrome.run("""
        (() => {
          const box = n => { const r = n.getBoundingClientRect();
            return {left: r.left, top: r.top, bottom: r.bottom, width: r.width}; };
          const proof = document.getElementById('qa-proof');
          const [should, saw] = [...proof.querySelector('.qp-pair').querySelectorAll(':scope > .qp-block')];
          const shot = proof.querySelector('.qp-shot');
          const output = proof.querySelector('.qp-stack .qp-block');
          return {
            should: box(should),
            saw: box(saw),
            shot: box(shot),
            output: box(output),
            scrollWidth: document.scrollingElement.scrollWidth,
          };
        })()
        """)
    assert seen["saw"]["top"] >= seen["should"]["bottom"]
    assert seen["output"]["top"] >= seen["shot"]["bottom"]
    assert abs(seen["shot"]["left"] - seen["output"]["left"]) <= 1
    assert seen["scrollWidth"] <= 1000
