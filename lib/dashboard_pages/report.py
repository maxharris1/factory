from __future__ import annotations

import json
from collections.abc import Callable
from typing import NamedTuple

from lib.dashboard_pages.common import _e
from lib.dashboard_pages.evals import EVAL_ROWS, KINDS, _format, _half_up, _value
from lib.dashboard_static import read_asset
from lib.dashboard_telemetry import _usd

TEXT = {
    "unknown": "unknown",
    "no_week": "No weekly report yet.",
    "week_of": "week of ",
    "stepped_in": "times Max stepped in",
    "first_review": "approved on the first review · lifetime",
    "median": "median intake to ship · ",
    "at_90th": " at the 90th",
    "no_telemetry": "no telemetry",
    "no_reporter": "no harness reports cost",
    "no_spend": "spend not recorded",
}
_ROWS = {row.metric: row for row in EVAL_ROWS}


class Tile(NamedTuple):
    question: str
    value: str | None
    caption: str


Reading = tuple[str | None, str]


def _week(snapshot: dict) -> dict | None:
    weeks = (snapshot.get("evals") or {}).get("weeks") or []
    return weeks[0] if weeks else None


def _metric(snapshot: dict, metric: str) -> float | None:
    week = _week(snapshot)
    return None if week is None else _value(_ROWS[metric], [week], 0)


def _shown(kind_name: str, value: float | None) -> str | None:
    kind = KINDS[kind_name]
    shown = None if value is None else _half_up(value * kind.scale, kind.digits)
    return None if shown is None else _format(kind, shown, kind.suffix, False)


def _interventions(snapshot: dict) -> Reading:
    week = _week(snapshot)
    caption = f'{TEXT["stepped_in"]} · {TEXT["week_of"]}{week["week"]}' if week else TEXT["stepped_in"]
    return _shown("count", _metric(snapshot, "max-interventions")), caption


def _first_pass(snapshot: dict) -> Reading:
    return _shown("rate", _metric(snapshot, "first-pass-approve-rate")), TEXT["first_review"]


def _cycle(snapshot: dict) -> Reading:
    p90 = _shown("hours", _metric(snapshot, "cycle-time-p90-hours")) or TEXT["unknown"]
    return _shown("hours", _metric(snapshot, "cycle-time-p50-hours")), TEXT["median"] + p90 + TEXT["at_90th"]


def _cost(snapshot: dict) -> Reading:
    rollup = snapshot.get("telemetry")
    if not rollup or rollup.get("state") not in ("ok", "empty"):
        return None, TEXT["no_telemetry"]
    totals, jobs = rollup["totals"], rollup["totals"]["jobs"]
    names = [row["name"] for row in rollup["by_harness"] if row["priced_jobs"]]
    reporters = f'{", ".join(names)} report{"s" if len(names) == 1 else ""} cost' if names else TEXT["no_reporter"]
    return (_usd(totals["cost_usd"]) if totals["priced_jobs"] else None,
            f'last {rollup["window_days"]} days · {jobs:,} job{"" if jobs == 1 else "s"} · {reporters}')


def _wasted(snapshot: dict) -> Reading:
    productive, wasted = _metric(snapshot, "productive-cost-usd"), _metric(snapshot, "wasted-cost-usd")
    if productive is None or wasted is None:
        return None, TEXT["no_spend"]
    spent = productive + wasted
    return (_shown("rate", wasted / spent) if spent else None,
            f'{_shown("usd", wasted)} wasted of {_shown("usd", spent)} spent')


TILES: tuple[tuple[str, Callable[[dict], Reading]], ...] = (
    ("Does it ship without me?", _interventions),
    ("Right the first time?", _first_pass),
    ("How fast?", _cycle),
    ("What did it cost?", _cost),
    ("How much was wasted?", _wasted),
)


def tiles(snapshot: dict) -> list[Tile]:
    return [Tile(question, *build(snapshot)) for question, build in TILES]


def _tile_html(tile: Tile) -> str:
    return (
        f'<div class="mc-rp-tile"><span class="mc-rp-lab">{_e(tile.question)}</span>'
        f'<span class="mc-rp-big">{_e(tile.value or TEXT["unknown"])}</span>'
        f'<span class="mc-rp-cap">{_e(tile.caption)}</span></div>'
    )


def render_main(snapshot: dict) -> str:
    week = _week(snapshot)
    line = TEXT["week_of"] + week["week"] if week else TEXT["no_week"]
    return (
        '<div class="mc-rp"><div class="mc-rp-title"><span class="mc-rp-name" aria-hidden="true">Report</span>'
        f'<span class="mc-rp-week" id="mc-rp-week">{_e(line)}</span></div>'
        f'<div class="mc-rp-tiles" id="mc-rp-tiles">{"".join(_tile_html(t) for t in tiles(snapshot))}</div></div>'
    )


CSS = read_asset("css/report.css")
SCRIPT = read_asset("js/report.js").replace("__REPORT__", json.dumps(
    {"questions": [question for question, _ in TILES], "text": TEXT}, separators=(",", ":"),
))
