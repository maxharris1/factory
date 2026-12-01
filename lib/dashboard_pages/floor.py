"""The Floor (#2451): the line bar, how many tickets sit at each stage of the line and who it waits on.

The eight cells sum to the board's open tickets (Stopped aside) plus the
backlog plus what shipped in 24 hours: a ticket whose CI run is running or
queued counts under CI instead of its board column.
"""

from __future__ import annotations

import json
from typing import NamedTuple

from lib.dashboard_pages import lanes, mc_shell, shell, tickets
from lib.dashboard_pages.common import _e, duration
from lib.dashboard_static import read_asset


class Stage(NamedTuple):
    key: str
    label: str
    phase: str | None
    href: str
    effect: str
    tint: str


class Cell(NamedTuple):
    stage: Stage
    count: int | None
    note: str
    tone: str


def _column(key: str, label: str, phase: str) -> Stage:
    return Stage(key, label, phase, f"tickets.html#phase={key}", tickets.PHASE_GLYPH[phase]["effect"],
                 tickets.GLYPH_TINT)


STAGES = (
    Stage("backlog", "Backlog", None, "backlog.html", "conveyor", lanes.QUEUE_TINT),
    _column("queue", "Queue", "Ask"),
    _column("plan", "Plan", "Plan"),
    _column("build", "Build", "Build"),
    Stage("ci", "CI", None, "tickets.html#phase=ci", str(shell.PX_STATE["waiting"]["effect"]),
          str(shell.PX_STATE["waiting"]["tint"])),
    _column("review", "Review", "Review"),
    _column("ship", "Ship", "Ship"),
    Stage("shipped", "Shipped", None, "tickets.html#phase=shipped", "off", "#9ece6a"),
)
CI_COUNTED = ("running", "queued")
FLOOR = next(page for page in mc_shell.MC_PAGES if page.name == "floor.html")

CSS = read_asset("css/floor.css")
SCRIPT = read_asset("js/floor.js").replace("__FLOOR__", json.dumps(
    {"stages": [stage._asdict() for stage in STAGES], "ci_counted": CI_COUNTED}, separators=(",", ":"),
))


def _backlog(feeder: dict | None) -> tuple[int | None, str]:
    if not feeder:
        return None, ""
    groups = lanes.intake_groups(feeder["items"])
    start = len(groups.next)
    return start + len(groups.blocked), f"{start} can start" if start else ""


def line_model(snapshot: dict) -> tuple[Cell, ...]:
    lane = {key.casefold(): card for key, card in snapshot["ci_lane"]["cards"].items()}
    left: dict[str, list[dict]] = {}
    ci: list[dict] = []
    for col in tickets.board(snapshot)["columns"]:
        if col["phase"] == "Stop":
            continue
        left[col["phase"]] = []
        for card in col["cards"]:
            found = lane.get(f"{card['ticket']['repo']}#{card['ticket']['ticket_id']}".casefold())
            if found and found["status"] in CI_COUNTED:
                ci.append(found)
            else:
                left[col["phase"]].append(card)
    queued = [card for card in ci if card["status"] == "queued"]
    waits = [card["wait"]["waiting_seconds"] for card in queued
             if card.get("wait") and card["wait"].get("waiting_seconds") is not None]
    slow = f"{len(queued)} no runner" + (f" · {duration(max(waits))}" if waits else "") if queued else ""
    fixing = sum(card["ticket"]["state"] == "fixing" for card in left.get("Build", ()))
    shipped = mc_shell.pulse_model(snapshot).shipped
    backlog, can_start = _backlog(snapshot.get("feeder"))
    counts = {stage.key: len(left.get(stage.phase, ())) for stage in STAGES if stage.phase}
    counts.update(backlog=backlog, ci=len(ci), shipped=shipped)
    notes = {"backlog": can_start, "build": f"{fixing} fixing" if fixing else "", "ci": slow, "shipped": "in 24h"}
    tones = {"ci": "slow" if queued else None, "shipped": "done" if shipped else None}
    return tuple(
        Cell(stage, counts[stage.key], notes.get(stage.key, ""),
             tones.get(stage.key) or ("plain" if counts[stage.key] else "quiet"))
        for stage in STAGES
    )


def _cell(cell: Cell) -> str:
    stage = cell.stage
    note = f'<span class="fl-note">{_e(cell.note)}</span>' if cell.note else ""
    strip = shell.px_strip(f"line-{stage.key}", effect=stage.effect if cell.count else "off", tint=stage.tint,
                           seed=len(stage.label), cell=2, height=6, done=cell.tone == "done")
    return (
        f'<a class="fl-cell {cell.tone}" href="{_e(stage.href)}" data-stage="{_e(stage.key)}">'
        f'<span class="fl-head"><span class="fl-lab">{_e(stage.label)}</span>'
        f'<b>{"unknown" if cell.count is None else cell.count}</b>{note}</span>'
        f'<span class="fl-strip" aria-hidden="true">{strip}</span></a>'
    )


def line_bar(snapshot: dict) -> str:
    cells = "".join(_cell(cell) for cell in line_model(snapshot))
    waits = mc_shell._waits(mc_shell.pulse_model(snapshot))
    return f'<nav class="fl-line" id="fl-line" aria-label="The line">{cells}{waits}</nav>'


def floor_page(snapshot: dict) -> str:
    return mc_shell.mc_page(snapshot, FLOOR, line=line_bar(snapshot))
