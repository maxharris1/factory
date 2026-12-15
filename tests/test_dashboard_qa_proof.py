from __future__ import annotations

import html
import re
from pathlib import Path

from tests.dashboard_test_support import needs_chrome, needs_node
from tests.test_dashboard_qa_lane import RUN
from tests.test_dashboard_qa_lane_phone import _lane_page, _ready
from tests.test_dashboard_qa_run import GRADED, QA_SESSION, RUN_ID, _qa_cell
from tests.test_qa_cloud_checkpoints import png

LANE = f"/qa/runs/{RUN_ID}/lane-1/"
BASE_LANE = f"/qa/runs/{RUN_ID}/lane-2/"


def _file(path: str, size: int = 2048, lane_no: int = 1, **over: object) -> dict:
    return {"path": path, "url": f"/qa/runs/{RUN_ID}/lane-{lane_no}/{path}", "lane_no": lane_no, "kind": "other",
            "size": size, "exists": True, "hash_ok": True, "mismatch_reason": None, **over}


FAILED = {
    **GRADED["scenarios"][1], "repeats": 2, "is_new": False, "asked_lane_no": 1,
    "steps": "Open the last page.", "observed": "Next stayed enabled.",
    "findings": [{"tag": "[blocking]", "steps": "Press Next.", "expected": "It is disabled.",
                  "observed": "It moves on."}],
    "files": [_file("qa-2/after-screenshot.png", kind="image"), _file("qa-2/video.webm", 2_202_009, kind="video"),
              _file("qa-2/trace.zip", kind="trace")],
}
NEEDS_YOU = {**GRADED["scenarios"][3], "asked_lane_no": 1, "observed": "The gap is a judgement call.",
             "files": [_file("qa-4/after-screenshot.png", kind="image"),
                       _file("qa-4/recycled.png", exists=False, kind="image"),
                       _file("qa-4/pass-test-output.txt", hash_ok=False, mismatch_reason="sha256")]}
PROOF = {**GRADED, "design_refs": ["https://claude.ai/artifact/x", "docs/design/board.png"],
         "lanes": [{**GRADED["lanes"][0], "agent_url": "https://cursor.com/agents?id=bc-1"},
                   {**GRADED["lanes"][1], "agent_url": None}],
         "scenarios": [GRADED["scenarios"][0], FAILED, GRADED["scenarios"][2], NEEDS_YOU]}
NEEDS_YOU_FIRST = {**PROOF, "scenarios": [GRADED["scenarios"][0], NEEDS_YOU]}


def _proofs(tmp_path: Path, detail: dict) -> list[str]:
    strips = _qa_cell(tmp_path, {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": detail}})
    return [html.unescape(s["proof"]) for s in strips]


def _row(proof: str, name: str) -> str:
    return re.search(r'<(a|div) class="qp-file"[^>]*><span>' + re.escape(name) + r"</span>.*?</\1>", proof).group(0)


def _chips(proof: str) -> list[str]:
    return re.findall(r'<span class="chip [a-z]+">([^<]*)</span>', proof)


@needs_node
def test_a_failed_scenario_shows_its_heading_chips_should_saw_finding_screenshot_and_files(tmp_path: Path) -> None:
    (proof,) = _proofs(tmp_path, PROOF)
    assert '<span class="qa-h">qa-2 · ac-2</span>' in proof
    assert _chips(proof) == ["failed twice", "passes without this change", "[blocking]"]
    assert "On the last page, Next is disabled" in proof and "Steps: Open the last page." in proof
    assert 'data-tone="bad"' in proof and "Next stayed enabled." in proof
    assert "It is disabled." in proof and "It moves on." in proof
    assert f'<img src="{LANE}qa-2/after-screenshot.png"' in proof
    assert _row(proof, "Video of the scenario").startswith(f'<a class="qp-file" href="{LANE}qa-2/video.webm"')
    assert "2.1 MB" in _row(proof, "Video of the scenario") and "Browser trace" in proof
    assert 'href="https://cursor.com/agents?id=bc-1"' in _row(proof, "cloud session ↗")
    assert 'href="https://claude.ai/artifact/x"' in proof
    assert '<div class="qp-file"><span>design reference</span><span class="qp-side">docs/design/board.png</span>' in proof


@needs_node
def test_a_recycled_file_reads_recycled_and_is_not_a_link(tmp_path: Path) -> None:
    (proof,) = _proofs(tmp_path, NEEDS_YOU_FIRST)
    assert '<span class="qa-h">qa-4 · ac-4</span>' in proof and _chips(proof) == ["needs you"]
    row = _row(proof, "recycled.png")
    assert row.startswith('<div class="qp-file">') and "<span class=\"qp-side\">recycled</span>" in row
    assert "qa-4/recycled.png" not in proof
    assert 'data-tone="warn"' in proof


@needs_node
def test_a_file_that_fails_its_hash_check_says_so_with_its_reason(tmp_path: Path) -> None:
    (proof,) = _proofs(tmp_path, NEEDS_YOU_FIRST)
    row = _row(proof, "Pass-test output")
    assert "<span class=\"qp-bad\">does not match the lane's report: sha256</span>" in row


@needs_node
def test_a_recycled_screenshot_keeps_its_frame(tmp_path: Path) -> None:
    gone = {**NEEDS_YOU, "files": [_file("qa-4/after-screenshot.png", exists=False)]}
    (proof,) = _proofs(tmp_path, {**PROOF, "scenarios": [gone]})
    assert '<div class="qp-frame qp-gone">screenshot recycled</div>' in proof and "<img" not in proof


@needs_node
def test_a_verified_or_new_scenario_has_no_chips_and_one_without_files_says_so(tmp_path: Path) -> None:
    new = {**FAILED, "is_new": True, "repeats": 1, "files": []}
    (proof,) = _proofs(tmp_path, {**PROOF, "design_refs": [], "lanes": [], "scenarios": [new]})
    assert _chips(proof) == ["[blocking]"]
    assert "No files were saved for this scenario" in proof


@needs_node
def test_each_base_and_cause_chip_shows_only_on_a_failed_scenario(tmp_path: Path) -> None:
    drift = {**FAILED, "repeats": 1, "base_result": "failed", "cause": "drift", "findings": []}
    (proof,) = _proofs(tmp_path / "failed", {**PROOF, "scenarios": [drift]})
    assert _chips(proof) == ["already failing before this change", "the QA skill is out of date, not the product"]
    (proof,) = _proofs(tmp_path / "verified", {**PROOF, "scenarios": [{**drift, "result": "verified"}]})
    assert _chips(proof) == []


@needs_node
def test_a_recycled_file_that_also_fails_its_hash_check_shows_both_and_is_not_a_link(tmp_path: Path) -> None:
    both = {**NEEDS_YOU, "files": [_file("qa-4/trace.zip", kind="trace", exists=False, hash_ok=False,
                                          mismatch_reason="sha256")]}
    (proof,) = _proofs(tmp_path, {**PROOF, "scenarios": [both]})
    row = _row(proof, "Browser trace")
    assert row.startswith('<div class="qp-file">') and "qa-4/trace.zip" not in proof
    assert '<span class="qp-side">recycled</span>' in row
    assert "<span class=\"qp-bad\">does not match the lane's report: sha256</span>" in row


def _head_and_base(*files: dict) -> dict:
    failed = {**FAILED, "base_kind": "base-check", "findings": [], "files": list(files)}
    return {**PROOF, "design_refs": [], "scenarios": [failed]}


@needs_node
def test_the_featured_screenshot_is_the_asked_head_lanes_and_base_evidence_names_its_lane(tmp_path: Path) -> None:
    (proof,) = _proofs(tmp_path, _head_and_base(
        _file("qa-2/after-screenshot.png", kind="image"), _file("qa-2/pass-test-output.txt"),
        _file("qa-2/after-screenshot.png", kind="image", lane_no=2), _file("qa-2/pass-test-output.txt", lane_no=2),
    ))
    assert re.findall(r'<img src="([^"]+)"', proof) == [f"{LANE}qa-2/after-screenshot.png"]
    assert _row(proof, "Pass-test output").startswith(f'<a class="qp-file" href="{LANE}qa-2/pass-test-output.txt"')
    base_shot = _row(proof, "Screenshot · lane 2 · base-check")
    assert base_shot.startswith(f'<a class="qp-file" href="{BASE_LANE}qa-2/after-screenshot.png"')
    base_output = _row(proof, "Pass-test output · lane 2 · base-check")
    assert base_output.startswith(f'<a class="qp-file" href="{BASE_LANE}qa-2/pass-test-output.txt"')


@needs_node
def test_without_a_head_screenshot_the_base_lanes_is_not_featured(tmp_path: Path) -> None:
    (proof,) = _proofs(tmp_path, _head_and_base(
        _file("qa-2/pass-test-output.txt"), _file("qa-2/after-screenshot.png", kind="image", lane_no=2),
    ))
    assert "<img" not in proof and "qp-shot" not in proof
    assert _row(proof, "Screenshot · lane 2 · base-check").startswith(f'<a class="qp-file" href="{BASE_LANE}')


def _comparison_detail() -> dict:
    before = _file("qa-2/after-screenshot.png", lane_no=2)
    after = _file("qa-2/after-screenshot.png")
    comparison = {
        "id": "qa-2", "tested_head_parts": ["a" * 20, "b" * 20], "base_head_short": "c" * 12,
        "claim": "Next is disabled.", "observations": {"head": "Next was enabled.", "base": "Next was disabled."},
        "before": {**before, "available": True, "source": "base-lane"}, "after": {**after, "available": True},
        "visual": {"target": "Pager/end", "comparison": "compared", "fidelity": "directional",
                   "drift": "advisory", "advisory": True},
    }
    missing = {
        "id": "qa-3", "tested_head_short": "d" * 12, "visual": None,
        "before": {"available": False, "unavailable_reason": "new scenario has no base comparison"},
        "after": {"available": False, "unavailable_reason": "artifact expired"},
    }
    return {**PROOF, "scenarios": [{**FAILED, "files": [after, before]}, GRADED["scenarios"][2]],
            "evidence": {"scenarios": [missing, comparison], "exploratory": {"advisory": True}}}


@needs_node
def test_comparison_follows_the_selected_scenario_and_its_tested_revision(tmp_path: Path) -> None:
    detail = _comparison_detail()
    api = {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": detail}}
    first, picked = (html.unescape(s["proof"]) for s in _qa_cell(tmp_path, api, clicks=[{"attr": {
        "aria-selected": "false"}}]))
    assert "Mandatory scenario" in first and "Tested revision" in first and "a" * 20 + "b" * 20 in first
    assert "Next is disabled." in first and "Next was enabled." in first
    assert "Next was disabled." in first and "c" * 12 in first
    assert "Advisory visual comparison" in first and "Pager/end" in first
    assert re.findall(r'<img src="([^"]+)"', first) == [
        f"{BASE_LANE}qa-2/after-screenshot.png", f"{LANE}qa-2/after-screenshot.png"]
    assert "Mandatory scenario" in picked and "d" * 12 in picked
    assert "Comparison unavailable" in picked and "new scenario has no base comparison" in picked
    assert "artifact expired" in picked and "qp-frame" not in picked
    assert all(text not in picked for text in ("qa-2/", "Pager/end", "Advisory", "Next was", "a" * 20))


@needs_chrome
def test_at_390_only_the_selected_scenario_has_comparison_images_and_advice(tmp_path: Path) -> None:
    detail = _comparison_detail()
    failed, missing = detail["scenarios"]
    detail["scenarios"] = [{**missing, "result": "failed"}, failed]
    with _lane_page(tmp_path, 390, 844, detail, [], hash=RUN) as chrome:
        _ready(chrome, "!!document.querySelector('tr.qa-sel')")
        for lane in (LANE, BASE_LANE):
            folder = tmp_path / "site" / lane.lstrip("/") / "qa-2"
            folder.mkdir(parents=True)
            (folder / "after-screenshot.png").write_bytes(png(800, 450))
        pick_other = "document.querySelector('tr[aria-selected=false]').click()"
        chrome.run(pick_other)
        _ready(chrome, "document.querySelectorAll('#qa-proof img').length === 2 && "
               "[...document.querySelectorAll('#qa-proof img')].every(img => img.naturalWidth === 800)")
        panel = "document.querySelector('tr.qa-sel + tr.qa-open #qa-proof')"
        assert "Advisory visual comparison" in chrome.run(panel + ".textContent")
        assert chrome.run("document.scrollingElement.scrollWidth") <= 390
        chrome.run(pick_other)
        picked = chrome.run(panel + ".textContent")
        assert "qa-3" in picked and "Comparison unavailable" in picked and "Advisory" not in picked
        assert chrome.run("document.querySelectorAll('#qa-proof img, #qa-proof a.qp-frame').length") == 0
        assert chrome.run("document.scrollingElement.scrollWidth") <= 390


@needs_node
def test_unavailable_comparisons_do_not_link_refused_or_mismatched_screenshots(tmp_path: Path) -> None:
    shot = _file("qa-2/after-screenshot.png", hash_ok=False)
    evidence = {
        "id": "qa-2", "tested_head_short": "a" * 12, "current_proof": False,
        "proof_reason": "lane commit does not match run head",
        "before": {"available": True, "url": "https://example.org/target.png"},
        "after": {**shot, "available": False, "unavailable_reason": "artifact failed integrity check (sha256)"},
        "visual": {"comparison": "unavailable", "advisory": False, "unavailable_reason": "Missing target"},
    }
    (proof,) = _proofs(tmp_path, {**_head_and_base(shot), "evidence": {"scenarios": [evidence]}})
    assert "lane commit does not match run head" in proof
    assert "Mandatory visual comparison" in proof and "Missing target" in proof
    assert "artifact failed integrity check (sha256)" in proof
    assert "target.png" not in proof and shot["url"] not in proof and "<img" not in proof


def _output(sid: str) -> dict:
    return _file(f"{sid}/pass-test-output.txt", 64)


def _outputs(*sids: str) -> dict:
    return {f"{LANE}{sid}/pass-test-output.txt": f"{sid} pass test: 1 passed" for sid in sids}


def _shown(proof: str) -> str | None:
    found = re.search(r'<span class="qp-lab">pass-test output</span><pre class="qp-pre">([^<]*)</pre>', proof)
    return found and found.group(1)


@needs_node
def test_the_selected_scenario_shows_its_pass_test_output_and_a_verified_one_has_no_chips(tmp_path: Path) -> None:
    failed = {**FAILED, "files": [*FAILED["files"], _output("qa-2")]}
    verified = {**GRADED["scenarios"][2], "asked_lane_no": 1, "files": [_output("qa-3")]}
    api = {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": {**PROOF, "scenarios": [
        failed, verified]}}, **_outputs("qa-2", "qa-3")}
    first, picked = (html.unescape(s["proof"]) for s in _qa_cell(tmp_path, api, clicks=[{"attr": {
        "aria-selected": "false"}}]))
    assert '<span class="qa-h">qa-2 · ac-2</span>' in first
    assert _chips(first) == ["failed twice", "passes without this change", "[blocking]"]
    assert _shown(first) == "qa-2 pass test: 1 passed"
    assert f'<img src="{LANE}qa-2/after-screenshot.png"' in first
    assert "Video of the scenario" in first and "Browser trace" in first
    assert '<span class="qa-h">qa-3 · ac-3</span>' in picked and _chips(picked) == []
    assert _shown(picked) == "qa-3 pass test: 1 passed"


@needs_node
def test_pass_test_output_is_fetched_once_per_selected_scenario(tmp_path: Path) -> None:
    results = {"qa-1": "verified", "qa-2": "failed", "qa-3": "inconclusive", "qa-4": "needs-human"}
    scenarios = [{"id": sid, "criterion": "ac-" + sid[-1], "pass_test": sid, "result": result, "asked_lane_no": 1,
                  "files": [_output(sid)]} for sid, result in results.items()]
    api = {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": {**GRADED, "scenarios": scenarios}},
           **_outputs(*results)}
    tones = [{"attr": {"data-tone": tone, "aria-selected": "false"}} for tone in ("ok", "muted", "warn", "bad")]
    strips = _qa_cell(tmp_path, api, polls=2, clicks=tones)
    outputs = [[url for url in s["asks"] if url.endswith("pass-test-output.txt")] for s in strips]
    assert outputs[0] == [f"{LANE}qa-2/pass-test-output.txt"]
    assert outputs[-1] == [f"{LANE}{sid}/pass-test-output.txt" for sid in ("qa-2", "qa-1", "qa-3", "qa-4")]
    assert [s["selected"] for s in strips] == ["qa-2", "qa-2", "qa-2", "qa-1", "qa-3", "qa-4", "qa-2"]
    assert _shown(html.unescape(strips[-1]["proof"])) == "qa-2 pass test: 1 passed"


@needs_node
def test_an_output_that_will_not_load_says_so_once(tmp_path: Path) -> None:
    failed = {**FAILED, "files": [_output("qa-2")]}
    api = {"/api/session": QA_SESSION, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": {**PROOF, "scenarios": [failed]}}}
    strips = _qa_cell(tmp_path, api, polls=2)
    assert _shown(html.unescape(strips[-1]["proof"])) == "Could not load the pass-test output."
    assert [url for url in strips[-1]["asks"] if url.startswith("/qa/")] == [f"{LANE}qa-2/pass-test-output.txt"]
