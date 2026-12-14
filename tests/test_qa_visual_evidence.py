from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace

import pytest

from lib.design_contract import Rect, bind, blob_version, resolve
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt
from lib.intent_snapshot import freeze
from lib.qa_visual_evidence import VisualClaim, compare_visual
from tests.test_design_contract import LIVE_QA, REVISION, ROOT, phone_board, scratch_board
from tests.test_qa_cloud_checkpoints import png

HEAD = "ab" * 20
INTENT = freeze(CriteriaEvidence(
    issue_key="4931", issue_url=None, source="issue", source_url=None, text="", cut=None,
    criteria=(Criterion("ac-1", "Next stays visible and at least 44 px square"),), qa_criteria=("ac-1",),
))
NEXT = INTENT.requirements[0]
AFTER_KEY = "lane/s-1/after-screenshot.png"
AFTER = png(390, 844)


@pytest.fixture
def pair(tmp_path):
    board = scratch_board(
        tmp_path, surface={"x": 55, "y": 28, "width": 195, "height": 422},
        states=[{"state": mode, "fidelity": mode} for mode in ("exact", "adaptive", "directional")],
    )
    still = png(500, 900)
    (tmp_path / "Tiny.png").write_bytes(still)
    resolution = resolve({"boards": [board]}, tmp_path)
    screenshot = EvidenceReceipt(
        issue_key=INTENT.issue_key, intent_revision=INTENT.revision, requirement_id=NEXT.id, tested_head=HEAD,
        claim=NEXT.outcome, observation="Next visible", environment="Chromium on Linux",
        kind="screenshot", object_key=AFTER_KEY,
        sha256=hashlib.sha256(AFTER).hexdigest(), expires_at=100,
    )

    def inputs(mode="exact", **geometry):
        return dict(
            target=bind([resolution], "Tiny", mode),
            claim=VisualClaim(board="Tiny", state=mode, source_revision=REVISION, requirement_id=NEXT.id,
                              still_box=Rect(225, 38, 22, 22), min_touch_px=44),
            report={"expected": [], "observed": [], "viewport": {"width": 390, "height": 844},
                    "geometry": {"x": 340, "y": 20, "width": 44, "height": 44, **geometry}},
            screenshot=screenshot, artifacts={"Tiny.png": still, AFTER_KEY: AFTER},
            snapshot=INTENT, head=HEAD, now=50,
        )

    return inputs


def test_overflow_and_undersized_touch_target_at_phone_viewport(pair):
    comparison = compare_visual(**pair(x=356, height=32))

    assert comparison.status == "beyond-tolerance"
    receipt = comparison.receipt
    assert receipt.viewport == (390, 844)
    assert receipt.overflow_px == {"right": 10}
    assert receipt.touch_shortfall_px == {"height": 12}
    assert receipt.delta_px == {"x": 16, "y": 0, "width": 0, "height": -12}


@pytest.mark.parametrize(("mode", "tolerance"), [("exact", 2), ("adaptive", 8)])
def test_font_width_drift_at_and_beyond_declared_tolerance(pair, mode, tolerance):
    inputs = pair(mode, x=300, width=44 + tolerance)
    inputs["claim"] = replace(inputs["claim"], still_box=Rect(205, 38, 22, 22))
    result = compare_visual(**inputs)

    assert result.status == "within-tolerance"
    assert result.receipt.tolerance_px == tolerance
    assert result.receipt.delta_px["width"] == tolerance
    inputs["report"]["geometry"]["width"] += 0.5
    assert compare_visual(**inputs).status == "beyond-tolerance"


def test_font_tolerance_does_not_relax_an_explicit_touch_minimum(pair):
    result = compare_visual(**pair(width=43))
    assert result.status == "beyond-tolerance"
    assert result.receipt.touch_shortfall_px == {"width": 1}


def test_directional_drift_is_only_advisory(pair):
    comparison = compare_visual(**pair("directional", x=-5))
    assert comparison.status == "advisory"
    assert comparison.receipt.overflow_px == {"left": 5}


def test_receipt_pairs_the_pinned_still_and_verified_screenshot(pair):
    inputs = pair()
    result = compare_visual(**inputs)

    assert result.status == "within-tolerance"
    record = json.loads(json.dumps(asdict(result.receipt)))
    assert record["claim"]["source_revision"] == REVISION
    assert record["still"]["path"] == "Tiny.png"
    assert record["still"]["version"] == blob_version(inputs["artifacts"]["Tiny.png"])
    assert record["screenshot"]["tested_head"] == HEAD
    assert record["screenshot"]["environment"] == "Chromium on Linux"
    assert record["screenshot"]["object_key"] == "lane/s-1/after-screenshot.png"
    assert record["screenshot"]["sha256"] == hashlib.sha256(AFTER).hexdigest()
    assert record["observed_css"] == record["expected_css"] == inputs["report"]["geometry"]


@pytest.mark.parametrize("missing", ["target", "artifacts", "screenshot", "report", "claim", "snapshot", "now"])
def test_missing_data_is_inconclusive(pair, missing):
    inputs = pair(x=400)
    inputs[missing] = None
    result = compare_visual(**inputs)
    assert result.status == "inconclusive"
    assert result.reason and result.receipt is None


@pytest.mark.parametrize("change", [
    {"viewport": {"width": 1280, "height": 800}}, {"geometry": None},
    {"geometry": {"x": float("nan"), "y": 0, "width": 44, "height": 44}},
    {"geometry": {"x": 0, "y": 0, "width": -1, "height": 44}},
])
def test_incompatible_browser_report_is_inconclusive(pair, change):
    inputs = pair()
    inputs["report"].update(change)
    assert compare_visual(**inputs).status == "inconclusive"


@pytest.mark.parametrize("change", [
    {"unavailable": [{"kind": "missing"}]}, {"revision": "wrong"}, {"state": "other"}, {"assets": []},
    {"constraints": {}}, {"scale": 1.0}, {"surface": {"x": 0, "y": 0, "width": 0, "height": 100}},
])
def test_incompatible_target_is_inconclusive(pair, change):
    inputs = pair()
    inputs["target"].update(change)
    assert compare_visual(**inputs).status == "inconclusive"


@pytest.mark.parametrize("key", ["Tiny.png", AFTER_KEY])
def test_missing_artifact_is_inconclusive(pair, key):
    inputs = pair()
    del inputs["artifacts"][key]
    assert compare_visual(**inputs).status == "inconclusive"


def test_wrong_revision_expiry_or_requirement_is_inconclusive(pair):
    inputs = pair()
    for change in (
        {"head": "cd" * 20}, {"now": 100},
        {"screenshot": replace(inputs["screenshot"], kind="test-result")},
        {"claim": replace(inputs["claim"], requirement_id="req-000000000000")},
    ):
        assert compare_visual(**{**inputs, **change}).status == "inconclusive"


def test_digest_mismatch_on_either_side_is_inconclusive(pair):
    inputs = pair()
    inputs["screenshot"] = replace(inputs["screenshot"], sha256="0" * 64)
    assert compare_visual(**inputs).status == "inconclusive"

    inputs = pair()
    still = next(asset for asset in inputs["target"]["assets"] if asset["role"] == "still")
    still["version"] = "0" * 40
    assert compare_visual(**inputs).status == "inconclusive"


def _set_screenshot(inputs, image):
    inputs["artifacts"][AFTER_KEY] = image
    inputs["screenshot"] = replace(inputs["screenshot"], sha256=hashlib.sha256(image).hexdigest())


@pytest.mark.parametrize("image", [AFTER[:32], png(1280, 800)], ids=["truncated", "desktop"])
def test_incompatible_screenshot_even_with_matching_digest(pair, image):
    inputs = pair()
    _set_screenshot(inputs, image)
    assert compare_visual(**inputs).status == "inconclusive"


def test_next_button_on_the_exported_phone_canvas(pair):
    target = bind([resolve({"boards": [phone_board()]}, ROOT)], "QaLanePhone", "lane-error")
    inputs = pair(x=312, y=563, width=53, height=29)
    inputs["target"] = target
    inputs["claim"] = replace(inputs["claim"], board="QaLanePhone", state="lane-error", still_box=Rect(411, 525, 48, 26))
    inputs["report"]["viewport"]["height"] = 900
    path = f"{LIVE_QA}/stills/QaLanePhone.png"
    inputs["artifacts"] = {path: (ROOT / path).read_bytes()}
    _set_screenshot(inputs, png(390, 900))

    receipt = compare_visual(**inputs).receipt

    assert receipt.touch_shortfall_px == {"height": 15}
    assert receipt.overflow_px == {}
    assert max(map(abs, receipt.delta_px.values())) < 1
