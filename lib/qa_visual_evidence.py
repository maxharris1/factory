from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Literal

from lib.design_contract import MODES, Asset, Constraints, Rect, blob_version, png_size
from lib.evidence.receipt import EvidenceReceipt, verify
from lib.intent_snapshot import IntentSnapshot
from lib.qa_browser_evidence import sanitize_report
from lib.qa_cloud import _png_ok


@dataclass(frozen=True)
class VisualClaim:
    board: str
    state: str
    source_revision: str
    requirement_id: str
    still_box: Rect
    min_touch_px: int | None = None


@dataclass(frozen=True)
class VisualReceipt:
    claim: VisualClaim
    still: Asset
    screenshot: EvidenceReceipt
    viewport: tuple[int, int]
    tolerance_px: int | None
    expected_css: dict[str, float]
    observed_css: dict[str, float]
    delta_px: dict[str, float]
    overflow_px: dict[str, float]
    touch_shortfall_px: dict[str, float]


@dataclass(frozen=True)
class Comparison:
    status: Literal["within-tolerance", "beyond-tolerance", "advisory", "inconclusive"]
    reason: str = ""
    receipt: VisualReceipt | None = None


@dataclass(frozen=True)
class _Reference:
    still: Asset
    constraints: Constraints
    expected_css: dict[str, float]


def _contains(outer: Rect, box: Rect) -> bool:
    return (
        all(type(v) is int for v in asdict(box).values())
        and box.width > 0 and box.height > 0
        and outer.x <= box.x and outer.y <= box.y
        and box.x + box.width <= outer.x + outer.width
        and box.y + box.height <= outer.y + outer.height
    )


def _reference(
    target: Mapping, claim: VisualClaim, artifacts: Mapping[str, bytes], viewport: tuple[int, int]
) -> _Reference | None:
    if "unavailable" in target or target.get("viewport") != list(viewport):
        return None
    if not all(
        isinstance(value, str) and value.strip() and target.get(field) == value
        for field, value in (("board", claim.board), ("state", claim.state), ("revision", claim.source_revision))
    ):
        return None
    try:
        constraints = MODES[target["fidelity"]]
        surface = Rect(**target["surface"])
        [asset] = [Asset(**a) for a in target["assets"] if a["role"] == "still"]
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(asset.path, str) or not asset.path or asset.url is not None:
        return None
    still = artifacts.get(asset.path)
    if not isinstance(still, bytes) or asset.version != blob_version(still) or not _png_ok(still):
        return None
    width, height = viewport
    image = png_size(still)
    box = claim.still_box
    if (
        not image or target.get("image") != list(image)
        or target.get("constraints") != asdict(constraints)
        or not _contains(Rect(0, 0, *image), surface)
        or target.get("scale") != round(surface.width / width, 4)
        or not isinstance(box, Rect) or not _contains(surface, box)
    ):
        return None
    return _Reference(asset, constraints, {
        "x": (box.x - surface.x) * width / surface.width,
        "y": (box.y - surface.y) * height / surface.height,
        "width": box.width * width / surface.width,
        "height": box.height * height / surface.height,
    })


def compare_visual(
    target: Mapping | None,
    *,
    claim: VisualClaim | None,
    report: Mapping | None,
    screenshot: EvidenceReceipt | None,
    artifacts: Mapping[str, bytes] | None,
    snapshot: IntentSnapshot | None,
    head: str,
    now: int | None,
) -> Comparison:
    if not isinstance(claim, VisualClaim) or not isinstance(target, Mapping) or not isinstance(artifacts, Mapping):
        return Comparison("inconclusive", "missing claim, target or artifacts")
    minimum = claim.min_touch_px
    if minimum is not None and (type(minimum) is not int or minimum <= 0):
        return Comparison("inconclusive", "invalid touch minimum")
    if not isinstance(screenshot, EvidenceReceipt) or screenshot.kind != "screenshot":
        return Comparison("inconclusive", "missing screenshot receipt")
    if not isinstance(snapshot, IntentSnapshot) or type(now) is not int:
        return Comparison("inconclusive", "missing intent snapshot or verification time")
    if screenshot.requirement_id != claim.requirement_id:
        return Comparison("inconclusive", "wrong requirement")
    after = artifacts.get(screenshot.object_key)
    if not isinstance(after, bytes):
        return Comparison("inconclusive", "missing screenshot")
    check = verify(screenshot, snapshot=snapshot, head=head, fetch=artifacts.get, now=now)
    if check.status != "verified":
        return Comparison("inconclusive", f"screenshot {check.status}")
    viewport = png_size(after)
    if not viewport or not _png_ok(after):
        return Comparison("inconclusive", "invalid screenshot")
    reference = _reference(target, claim, artifacts, viewport)
    if reference is None:
        return Comparison("inconclusive", "incompatible target, viewport, still or reference box")
    if screenshot.object_key == reference.still.path:
        return Comparison("inconclusive", "expected two distinct artifacts")
    try:
        browser = sanitize_report(report)
    except ValueError:
        return Comparison("inconclusive", "missing or invalid browser report")
    width, height = viewport
    if browser["viewport"] != {"width": width, "height": height}:
        return Comparison("inconclusive", "wrong browser viewport")
    box = browser["geometry"]
    if not isinstance(box, dict) or box["width"] <= 0 or box["height"] <= 0:
        return Comparison("inconclusive", "missing or invalid browser geometry")

    delta = {key: box[key] - value for key, value in reference.expected_css.items()}
    edges = {
        "left": -box["x"], "top": -box["y"],
        "right": box["x"] + box["width"] - width,
        "bottom": box["y"] + box["height"] - height,
    }
    overflow = {edge: px for edge, px in edges.items() if px > 0}
    shortfall = {
        axis: minimum - box[axis] for axis in ("width", "height") if minimum is not None and box[axis] < minimum
    }
    tolerance = reference.constraints.tolerance_px
    receipt = VisualReceipt(
        claim, reference.still, screenshot, viewport, tolerance, reference.expected_css, box, delta, overflow, shortfall,
    )
    if tolerance is None:
        return Comparison("advisory", receipt=receipt)
    if overflow or shortfall or any(abs(px) > tolerance for px in delta.values()):
        return Comparison("beyond-tolerance", receipt=receipt)
    return Comparison("within-tolerance", receipt=receipt)
