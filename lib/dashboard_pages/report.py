from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import NamedTuple

from lib.dashboard_pages.common import _e, _num
from lib.dashboard_pages.efficiency import ROUND_BUCKETS, SHIPPED, _tenths
from lib.dashboard_pages.evals import EVAL_ROWS, KINDS, _format, _half_up, _value
from lib.dashboard_static import read_asset
from lib.dashboard_telemetry import _usd

TEXT = {
    "unknown": "unknown",
    "no_week": "No weekly report yet.",
    "week_of": "week of ",
    "weeks": " weeks · ",
    "to": " to ",
    "stepped_in": "times Max stepped in",
    "first_review": "approved on the first review · lifetime",
    "median": "median intake to ship · ",
    "at_90th": " at the 90th",
    "no_add": "weekly medians do not add across weeks",
    "no_telemetry": "no telemetry",
    "no_reporter": "no harness reports cost",
    "no_spend": "spend not recorded",
    "rounds": "Rounds before a ticket ships",
    "shipped": " shipped tickets",
    "no_shipped": "no shipped tickets yet",
    "cap": "Reviews that hit their round cap · lifetime",
    "failed": "Failed jobs ",
    "stuck": "Stuck jobs ",
    "poll_errors": "Poll errors ",
    "lifetime": "Lifetime",
    "done": " jobs done · ",
    "failed_jobs": " failed · ",
    "of": "% of ",
    "finished": " finished",
    "no_finished": "no finished jobs yet",
    "hands": "Who hands work to whom",
    "share_def": "scripted / (scripted + grok wakes)",
    "no_share": "—",
    "by_script": "handed on by a script, no bot woken",
    "no_handoffs": "no handoffs yet",
    "scripted": "Scripted handoffs",
    "bot_to_bot": "Bot to bot, through a grok wake",
    "engine_handled": "Handled by the rule engine",
    "engine_escalated": "Escalated by the rule engine",
    "wakes": "Wakes that were wasted ",
}
_ROWS = {row.metric: row for row in EVAL_ROWS}


class Window(NamedTuple):
    key: str
    label: str
    weeks: int | None
    per: str


WINDOWS = (
    Window("week", "week", 1, "this week"),
    Window("four_weeks", "last 4 weeks", 4, "in the last 4 weeks"),
    Window("all", "all time", None, "in every week on record"),
)


class Tile(NamedTuple):
    question: str
    value: str | None
    caption: str


Reading = tuple[str | None, str]


def _weeks(snapshot: dict, window: Window) -> list[dict]:
    weeks = (snapshot.get("evals") or {}).get("weeks") or []
    return weeks[:window.weeks]


def _metric(snapshot: dict, metric: str) -> float | None:
    weeks = _weeks(snapshot, WINDOWS[0])
    return _value(_ROWS[metric], weeks, 0) if weeks else None


def _total(weeks: list[dict], metric: str, kind_name: str) -> float | None:
    kind, total = KINDS[kind_name], 0.0
    for i in range(len(weeks)):
        value = _value(_ROWS[metric], weeks, i)
        shown = None if value is None else _half_up(value * kind.scale, kind.digits)
        if shown is None:
            return None
        total += shown
    return total if weeks else None


def _span(weeks: list[dict]) -> str | None:
    if not weeks:
        return None
    if len(weeks) == 1:
        return TEXT["week_of"] + weeks[0]["week"]
    return f'{len(weeks)}{TEXT["weeks"]}{weeks[-1]["week"]}{TEXT["to"]}{weeks[0]["week"]}'


def _shown(kind_name: str, value: float | None) -> str | None:
    kind = KINDS[kind_name]
    shown = None if value is None else _half_up(value * kind.scale, kind.digits)
    return None if shown is None else _format(kind, shown, kind.suffix, False)


def _interventions(snapshot: dict, window: Window) -> Reading:
    weeks = _weeks(snapshot, window)
    span = _span(weeks)
    caption = f'{TEXT["stepped_in"]} · {span}' if span else TEXT["stepped_in"]
    return _shown("count", _total(weeks, "max-interventions", "count")), caption


def _first_pass(snapshot: dict, window: Window) -> Reading:
    return _shown("rate", _metric(snapshot, "first-pass-approve-rate")), TEXT["first_review"]


def _cycle(snapshot: dict, window: Window) -> Reading:
    if window.key != "week":
        return None, TEXT["no_add"]
    p90 = _shown("hours", _metric(snapshot, "cycle-time-p90-hours")) or TEXT["unknown"]
    return _shown("hours", _metric(snapshot, "cycle-time-p50-hours")), TEXT["median"] + p90 + TEXT["at_90th"]


def _cost(snapshot: dict, window: Window) -> Reading:
    rollup = snapshot.get("telemetry")
    if not rollup or rollup.get("state") not in ("ok", "empty"):
        return None, TEXT["no_telemetry"]
    totals, jobs = rollup["totals"], rollup["totals"]["jobs"]
    names = [row["name"] for row in rollup["by_harness"] if row["priced_jobs"]]
    reporters = f'{", ".join(names)} report{"s" if len(names) == 1 else ""} cost' if names else TEXT["no_reporter"]
    return (_usd(totals["cost_usd"]) if totals["priced_jobs"] else None,
            f'last {rollup["window_days"]} days · {jobs:,} job{"" if jobs == 1 else "s"} · {reporters}')


def _wasted(snapshot: dict, window: Window) -> Reading:
    weeks = _weeks(snapshot, window)
    productive, wasted = _total(weeks, "productive-cost-usd", "usd"), _total(weeks, "wasted-cost-usd", "usd")
    if productive is None or wasted is None:
        return None, TEXT["no_spend"]
    spent = productive + wasted
    return (_shown("rate", wasted / spent) if spent else None,
            f'{_shown("usd", wasted)} wasted of {_shown("usd", spent)} spent')


TILES: tuple[tuple[str, Callable[[dict, Window], Reading]], ...] = (
    ("Does it ship without me?", _interventions),
    ("Right the first time?", _first_pass),
    ("How fast?", _cycle),
    ("What did it cost?", _cost),
    ("How much was wasted?", _wasted),
)


def tiles(snapshot: dict, window: Window = WINDOWS[0]) -> list[Tile]:
    return [Tile(question, *build(snapshot, window)) for question, build in TILES]


class Bar(NamedTuple):
    label: str
    n: int
    share: str
    width: str


class Fact(NamedTuple):
    label: str
    value: str | None


class Rounds(NamedTuple):
    total: int
    bars: list[Bar]
    weekly: list[Fact]
    done: int
    failed: int
    finished: str


class Handoffs(NamedTuple):
    lit: int | None
    counts: list[Fact]
    wakes: Fact


def _count(snapshot: dict, window: Window, metric: str) -> str | None:
    return _shown("count", _total(_weeks(snapshot, window), metric, "count"))


def rounds_view(snapshot: dict, window: Window = WINDOWS[0]) -> Rounds:
    shipped = [row for row in snapshot["tickets"] if row["state"] in SHIPPED]
    total, counts = len(shipped), [0] * len(ROUND_BUCKETS)
    for row in shipped:
        counts[min(row["round"], len(ROUND_BUCKETS) - 1)] += 1
    top = max(counts)
    bars = [Bar(label, n, f"{(200 * n + total) // (2 * total)}%", f"{_tenths((2000 * n + top) // (2 * top))}%")
            for label, n in zip(ROUND_BUCKETS, counts)] if total else []
    weekly = [
        Fact(TEXT["cap"], _shown("rate", _metric(snapshot, "cap-rate"))),
        Fact(TEXT["failed"] + window.per, _count(snapshot, window, "failed-jobs")),
        Fact(TEXT["stuck"] + window.per, _count(snapshot, window, "stuck-jobs")),
        Fact(TEXT["poll_errors"] + window.per, _count(snapshot, window, "poll-errors")),
    ]
    life = snapshot["queue"]["totals"]
    done, failed = life["done"], life["failed"]
    ended = done + failed
    finished = (f'{math.floor(100 * done / ended + 0.5)}{TEXT["of"]}{_num(ended)}{TEXT["finished"]}' if ended
                else TEXT["no_finished"])
    return Rounds(total, bars, weekly, done, failed, finished)


def handoffs_view(snapshot: dict, window: Window = WINDOWS[0]) -> Handoffs:
    savings = snapshot["handoff_savings"]
    share = savings["scripted_share"]
    counts = [Fact(TEXT[key], _num(savings[key]))
              for key in ("scripted", "bot_to_bot", "engine_handled", "engine_escalated")]
    return Handoffs(None if share is None else math.floor(share * 100 + 0.5), counts,
                    Fact(TEXT["wakes"] + window.per, _count(snapshot, window, "wasted-wakes")))


def _h2(title: str, sub: str) -> str:
    return (f'<h2 class="mc-rp-h2"><span><span class="mc-rp-sq" aria-hidden="true"></span>{_e(title)}</span>'
            f'<span class="mc-rp-sub">{_e(sub)}</span></h2>')


def _fact(fact: Fact, id_: str | None = None) -> str:
    ident = f' id="{id_}"' if id_ else ""
    return (f'<div class="mc-rp-kv"{ident}><span>{_e(fact.label)}</span>'
            f'<b>{_e(fact.value or TEXT["unknown"])}</b></div>')


def _bar(bar: Bar, first: bool) -> str:
    fill, ink = ("mc-rp-fill mc-rp-zero", ' class="mc-rp-ok"') if first else ("mc-rp-fill", "")
    return (
        f'<div class="mc-rp-bar"><span class="mc-rp-bk">{_e(bar.label)}</span>'
        f'<span class="mc-rp-track" aria-hidden="true"><span class="{fill}" style="width:{bar.width}">'
        f'</span></span><span class="mc-rp-bn"><b{ink}>{_num(bar.n)}</b> · {bar.share}</span></div>'
    )


def _rounds_html(view: Rounds) -> str:
    bars = ('<div class="mc-rp-bars">' + "".join(_bar(bar, i == 0) for i, bar in enumerate(view.bars)) + "</div>"
            if view.bars else f'<p class="mc-rp-empty">{_e(TEXT["no_shipped"])}</p>')
    weekly = "".join(_fact(fact) for fact in view.weekly)
    return (
        f'<section class="mc-rp-pan mc-rp-rounds">{_h2(TEXT["rounds"], _num(view.total) + TEXT["shipped"])}{bars}'
        f'<div class="mc-rp-kvs"><div id="mc-rp-weekly">{weekly}</div>'
        f'<div class="mc-rp-kv"><span>{_e(TEXT["lifetime"])}</span><span class="mc-rp-life">'
        f'<b class="mc-rp-ok">{_num(view.done)}</b>{_e(TEXT["done"])}<b class="mc-rp-bad">{_num(view.failed)}</b>'
        f'{_e(TEXT["failed_jobs"])}{_e(view.finished)}</span></div></div></section>'
    )


def _handoffs_html(view: Handoffs) -> str:
    cells = "".join('<span class="mc-rp-s"></span>' if view.lit is not None and i < view.lit else "<span></span>"
                    for i in range(100))
    waffle = "mc-rp-waffle" if view.lit is not None else "mc-rp-waffle mc-rp-none"
    share = TEXT["no_share"] if view.lit is None else f"{view.lit}%"
    caption = TEXT["no_handoffs"] if view.lit is None else TEXT["by_script"]
    return (
        f'<section class="mc-rp-pan mc-rp-hands">{_h2(TEXT["hands"], TEXT["share_def"])}'
        f'<div class="mc-rp-share"><div class="{waffle}" aria-hidden="true">{cells}</div>'
        f'<div class="mc-rp-said"><span class="mc-rp-big">{_e(share)}</span>'
        f'<span class="mc-rp-cap">{_e(caption)}</span></div></div>'
        f'<div class="mc-rp-kvs">{"".join(_fact(fact) for fact in view.counts)}{_fact(view.wakes, "mc-rp-wakes")}</div>'
        "</section>"
    )


def _tile_html(tile: Tile) -> str:
    return (
        f'<div class="mc-rp-tile"><span class="mc-rp-lab">{_e(tile.question)}</span>'
        f'<span class="mc-rp-big">{_e(tile.value or TEXT["unknown"])}</span>'
        f'<span class="mc-rp-cap">{_e(tile.caption)}</span></div>'
    )


def _window_button(window: Window, pressed: bool) -> str:
    return (f'<button class="mc-rp-win" type="button" data-window="{_e(window.key)}" '
            f'aria-pressed="{"true" if pressed else "false"}">{_e(window.label)}</button>')


def render_main(snapshot: dict, window: Window = WINDOWS[0]) -> str:
    line = _span(_weeks(snapshot, window)) or TEXT["no_week"]
    buttons = "".join(_window_button(w, w == window) for w in WINDOWS)
    cells = "".join(_tile_html(t) for t in tiles(snapshot, window))
    return (
        '<div class="mc-rp"><div class="mc-rp-title"><span class="mc-rp-name" aria-hidden="true">Report</span>'
        f'<span class="mc-rp-week" id="mc-rp-week">{_e(line)}</span>'
        f'<div class="mc-rp-windows" id="mc-rp-windows" role="group" aria-label="Window">{buttons}</div></div>'
        f'<div class="mc-rp-tiles" id="mc-rp-tiles">{cells}</div>'
        f'<div class="mc-rp-row" id="mc-rp-ship">{_rounds_html(rounds_view(snapshot, window))}'
        f'{_handoffs_html(handoffs_view(snapshot, window))}</div></div>'
    )


CSS = read_asset("css/report.css")
SCRIPT = read_asset("js/report.js").replace("__REPORT__", json.dumps(
    {"questions": [question for question, _ in TILES], "text": TEXT, "windows": [w._asdict() for w in WINDOWS]},
    separators=(",", ":"),
))
