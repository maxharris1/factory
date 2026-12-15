"""Measure the rendered QA run control and judge its scenario order, column width and proof label."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

EXPECTED_ORDER = ["qa-2", "qa-4", "qa-1", "qa-3"]
COLUMN_RANGE = (340, 420)
LABEL_PX = 12
ERROR_LIMIT = 10
TEXT_LIMIT = 200

# The label is read from the same #qa-proof whose heading names the scenario, so a proof painted for
# another row is reported with that row's id and never credited to the selected one.
PROBE = """(() => {
  const ids = [...document.querySelectorAll('tr.qa-row:not(.qa-off) th.qa-id')].map(n => n.textContent.trim());
  const column = document.querySelector('.qa-left');
  const selected = document.querySelector('tr.qa-row.qa-sel th.qa-id');
  const box = document.getElementById('qa-proof');
  const head = box && box.querySelector('.qp-head .qa-h');
  const label = box && [...box.querySelectorAll('.qp-head .qa-facts')]
    .find(n => n.textContent.trim() === 'Mandatory scenario');
  const size = label && parseFloat(getComputedStyle(label).fontSize);
  return {
    viewport: innerWidth + 'x' + innerHeight,
    order: ids,
    column_width: column ? Math.round(column.getBoundingClientRect().width * 100) / 100 : null,
    selected_scenario_id: selected ? selected.textContent.trim() : null,
    proof_scenario_id: head ? head.textContent.trim().split(' · ')[0] : null,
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


def judge(desktop: dict, phone: dict) -> dict:
    order = desktop.get("order") or []
    width = desktop.get("column_width")
    low, high = COLUMN_RANGE
    labels = {}
    for observation in (desktop, phone):
        status, reason = _label(observation)
        labels[observation.get("viewport")] = {"status": status, "actual": observation.get("label_px"),
                                               **({"reason": reason} if reason else {})}
    return {
        "order": {"status": "unknown" if not order else "pass" if order == EXPECTED_ORDER else "fail",
                  "expected": EXPECTED_ORDER, "actual": order},
        "width": {"status": "unknown" if width is None else "pass" if low <= width <= high else "fail",
                  "expected": list(COLUMN_RANGE), "actual": width},
        "label": {"status": _verdict([v["status"] for v in labels.values()]), "expected": LABEL_PX,
                  "viewports": labels},
    }


def _clean_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.scheme else url.split("?")[0].split("#")[0]


def bounded_errors(events: list[dict]) -> dict:
    shown = []
    for event in events[:ERROR_LIMIT]:
        item = {key: event[key] for key in ("kind", "type", "method", "status") if key in event}
        if event.get("url"):
            item["url"] = _clean_url(str(event["url"]))
        if event.get("text"):
            text = re.sub(r"(\w+://[^\s?#]*)[?#]\S*", r"\1", str(event["text"]))
            item["text"] = text[:TEXT_LIMIT]
        shown.append(item)
    return {"count": len(events), "shown": shown}
