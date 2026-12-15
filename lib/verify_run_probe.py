"""Judge the rendered QA run control's scenario order, column width and proof label."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

EXPECTED_ORDER = ["qa-2", "qa-4", "qa-1", "qa-3"]
COLUMN_RANGE = (340, 420)
LABEL_PX = 12
# .qa-cols keeps two columns above 900px; the phone layout starts at 480px.
DESKTOP_MIN_WIDTH = 901
PHONE_MAX_WIDTH = 480
ERROR_LIMIT = 10
TEXT_LIMIT = 200

# Label and heading come from one #qa-proof, so a late proof for another row carries that row's id.
PROBE = """(() => {
  const shown = n => !!n && n.getClientRects().length > 0
    && n.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const ids = [...document.querySelectorAll('tr.qa-row:not(.qa-off) th.qa-id')].filter(shown)
    .map(n => n.textContent.trim());
  const column = document.querySelector('.qa-left');
  const selected = document.querySelector('tr.qa-row.qa-sel th.qa-id');
  const box = document.getElementById('qa-proof');
  const head = box && box.querySelector('.qp-head .qa-h');
  const label = box && [...box.querySelectorAll('.qp-head .qa-facts')]
    .find(n => n.textContent.trim() === 'Mandatory scenario' && shown(n));
  const size = label && parseFloat(getComputedStyle(label).fontSize);
  return {
    viewport: innerWidth + 'x' + innerHeight,
    order: ids,
    column_width: shown(column) ? Math.round(column.getBoundingClientRect().width * 100) / 100 : null,
    selected_scenario_id: selected ? selected.textContent.trim() : null,
    proof_scenario_id: shown(head) ? head.textContent.trim().split(' · ')[0] : null,
    label_px: Number.isFinite(size) ? size : null,
  };
})()"""


def _verdict(statuses: list[str]) -> str:
    return "fail" if "fail" in statuses else "unknown" if "unknown" in statuses else "pass"


def _label(observation: dict) -> tuple[str, str | None]:
    selected, proof, size = (observation.get(k) for k in ("selected_scenario_id", "proof_scenario_id", "label_px"))
    if not selected or proof != selected:
        return "unknown", f"proof shows {proof or 'nothing'} while {selected or 'nothing'} is selected"
    if size is None:
        return "unknown", "label not rendered"
    return ("pass" if size == LABEL_PX else "fail"), None


def _inner_width(observation: dict) -> int:
    match = re.fullmatch(r"(\d+)x\d+", str(observation.get("viewport")))
    return int(match[1]) if match else 0


def judge(desktop: dict, phone: dict) -> dict:
    wrong = {"desktop": _inner_width(desktop) < DESKTOP_MIN_WIDTH,
             "phone": not 0 < _inner_width(phone) <= PHONE_MAX_WIDTH}
    no_desktop = {"reason": f"no desktop sample: viewport {desktop.get('viewport')}"} if wrong["desktop"] else {}
    order = [] if no_desktop else desktop.get("order") or []
    width = None if no_desktop else desktop.get("column_width")
    low, high = COLUMN_RANGE
    labels = {}
    for role, observation in (("desktop", desktop), ("phone", phone)):
        status, reason = _label(observation)
        if wrong[role]:
            status, reason = "unknown", f"no {role} sample: viewport {observation.get('viewport')}"
        labels[role] = {"viewport": observation.get("viewport"), "status": status,
                        "actual": observation.get("label_px"), **({"reason": reason} if reason else {})}
    return {
        "order": {"status": "unknown" if not order else "pass" if order == EXPECTED_ORDER else "fail",
                  "expected": EXPECTED_ORDER, "actual": order, **no_desktop},
        "width": {"status": "unknown" if width is None else "pass" if low <= width <= high else "fail",
                  "expected": list(COLUMN_RANGE), "actual": width, **no_desktop},
        "label": {"status": _verdict([v["status"] for v in labels.values()]), "expected": LABEL_PX,
                  "viewports": labels},
    }


def _clean_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    clean = f"{parts.scheme}://{host}{parts.path}" if parts.scheme else re.split(r"[?#]", url)[0]
    return clean[:TEXT_LIMIT]


def bounded_errors(events: list[dict]) -> dict:
    shown = []
    for event in events[:ERROR_LIMIT]:
        item = {key: event[key] for key in ("kind", "type", "method", "status") if key in event}
        if event.get("url"):
            item["url"] = _clean_url(str(event["url"]))
        if event.get("text"):
            text = re.sub(r"\s?[?#]\S*", "", str(event["text"]))
            text = re.sub(r"//[^/\s@]*@", "//", text)
            item["text"] = text[:TEXT_LIMIT]
        shown.append(item)
    return {"count": len(events), "shown": shown}
