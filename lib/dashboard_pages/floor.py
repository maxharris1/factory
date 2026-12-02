"""floor.html (Floor): the line bar, how many tickets sit at each stage of the line and who it waits on,
and Working now, every slot of every device as its Lanes tile, then the CI lane's runners and runs with the
PRs that wait for a runner folded into chips."""

from __future__ import annotations

import json
from typing import NamedTuple

from lib.ci_lane import ci_lane
from lib.dashboard_pages import ci, lanes, machine, mc_shell, shell, tickets
from lib.dashboard_pages.common import _chip, _e, _panel, _span, _tile_label, duration, ticket_page_href
from lib.dashboard_static import read_asset


class Stage(NamedTuple):
    key: str
    label: str
    phase: str | None
    href: str
    effect: str
    tint: str


class Stalled(NamedTuple):
    cards: list[tuple[str, dict]]
    span: str
    notes: list[tuple[str, int]]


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
RUNNER_PENDING = "Running · runner not known yet"
FLOOR = next(page for page in mc_shell.MC_PAGES if page.name == "floor.html")

CSS = read_asset("css/floor.css")
SCRIPT = read_asset("js/floor.js").replace("__FLOOR__", json.dumps(
    {"stages": [stage._asdict() for stage in STAGES], "ci_counted": CI_COUNTED, "runner_pending": RUNNER_PENDING},
    separators=(",", ":"),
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
             if card["wait"] and card["wait"]["waiting_seconds"] is not None]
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


def _free(device: dict) -> int:
    free = max(0, (device["slot_max"] or 0) - device["used"])
    return free or (0 if device["used"] else 1)


def _out_of_reach(snapshot: dict, name: str) -> bool:
    return lanes.probe_down(snapshot, name) or any(device["name"] == name for device in machine._out_of_reach(snapshot))


def _device_row(snapshot: dict, device: dict, index: int) -> str:
    name, cap = device["name"], device["slot_max"]
    down = _out_of_reach(snapshot, name)
    slots = max(1, device["used"]) if cap is None else max(1, cap)
    meter = shell.px_strip(f"meter-{name}", effect="meter", tint="#f7768e" if down else "#9ece6a",
                           used=device["used"], slots=slots, seed=21 + index, cell=2, height=8,
                           still=down or not device["enabled"])
    harness = f'<span>{_e(" · ".join(device["harnesses"]))}</span>' if device["harnesses"] else ""
    tiles = [lanes._slot(row, seed) for seed, row in enumerate(device["jobs"], 1)]
    seed = len(tiles)
    if down:
        rest = device["used"] - seed + _free(device)
        squares = "<i></i>" * rest
        tiles.append(
            f'<span class="fl-reach"><span class="fl-sqs" aria-hidden="true">{squares}</span>'
            f'<span>{rest} slot{"" if rest == 1 else "s"} out of reach · '
            f'<a href="machine.html">probe down →</a></span></span>'
        )
    else:
        for _ in range(device["used"] - seed):
            seed += 1
            tiles.append(lanes._held_tile(f"slot-{name}-{seed}", seed))
        for _ in range(_free(device)):
            seed += 1
            tiles.append(lanes._idle_tile(f"slot-{name}-{seed}", not device["enabled"], seed))
    return (
        f'<div class="fl-dev{"" if device["enabled"] else " disabled"}" data-device="{_e(name)}">'
        f'<div class="fl-dhead"><span class="fl-dname"><b>{_e(name)}</b>{lanes._device_chip(device, down)}'
        f'<span class="fl-meter" aria-hidden="true" style="width:{6 * slots}px">{meter}</span></span>'
        f'<span>{device["used"]} / {"?" if cap is None else cap} slots</span>{harness}</div>'
        f'<div class="fl-tgrid">{"".join(tiles)}</div></div>'
    )


def _waited(card: dict) -> int | None:
    return card["wait"]["waiting_seconds"] if card["wait"] else None


def stalled(lane: dict, snapshot: dict) -> Stalled:
    keys = next((group["cards"] for group in lane["groups"] if group["name"] == "queued"), [])
    cards = sorted(((key, lane["cards"][key]) for key in keys if lane["cards"][key]["status"] == "queued"),
                   key=lambda item: (_waited(item[1]) is None, -(_waited(item[1]) or 0)))
    waits = [wait for _, card in cards if (wait := _waited(card)) is not None]
    span = ""
    if waits:
        lo, hi = duration(min(waits)), duration(max(waits))
        span = lo if lo == hi else f"{lo} to {hi}"
    mine = {(str(card["repo"]).casefold(), str(card["ticket_id"])) for _, card in cards}
    named: dict[str, set[tuple[str, str]]] = {}
    for row in snapshot.get("driver_inbox") or []:
        ticket = (str(row.get("repo")).casefold(), str(row.get("ticket_id")))
        if row.get("detail") and ticket in mine:
            named.setdefault(row["detail"], set()).add(ticket)
    return Stalled(cards, span, [(detail, len(found)) for detail, found in named.items()])


def _stalled_html(found: Stalled) -> str:
    if not found.cards:
        return ""
    label = f"{len(found.cards)} waiting · no runner yet" + (f" · {found.span}" if found.span else "")
    chips = "".join(
        f'<a class="chip warn" href="{_e(ticket_page_href(card))}" data-ci="{_e(key)}">{_e(_tile_label(card))}</a>'
        for key, card in found.cards
    )
    notes = "".join('<p class="fl-cinote">' + _e(f"The driver's note on {n} of them: {detail}") + "</p>"
                    for detail, n in found.notes)
    return f'<div class="fl-stalled">{_span("igroup", label)}<span class="fl-chips">{chips}</span>{notes}</div>'


def ci_row(snapshot: dict) -> str:
    lane = ci_lane(snapshot)
    slots = lane["slots"]
    used = sum(slot["state"] in ("lead", "cont", "busy") for slot in slots)
    meter = shell.px_strip("meter-ci", effect="meter", tint="#9ece6a", used=used, slots=max(1, len(slots)), seed=30,
                           cell=2, height=8, still=not slots)
    failed = _chip(f"{lane['failed_24h']} failed in 24 h", "bad") if lane["failed_24h"] else ""
    held = _chip(f"base red {lane['base_red']}", "warn") if lane["base_red"] else ""
    stale = _chip(f"stale {lane['stale']}", "bad") if lane["stale"] else ""
    seed = len(slots)
    groups = []
    for group in lane["groups"]:
        pending = group["name"] == "queued"
        cards = "".join(ci._card(key, lane["cards"][key], seed + n) for n, key in enumerate(group["cards"], 1)
                        if not pending or lane["cards"][key]["status"] == "running")
        if cards:
            name, label = ("pending", RUNNER_PENDING) if pending else (group["name"], ci.GROUP_LABEL[group["name"]])
            groups.append(
                f'<div class="ci-group" data-group="{name}">{_span("igroup", label)}'
                f'<div class="tiles">{cards}</div></div>'
            )
        seed += len(group["cards"])
    return (
        f'<div class="fl-dev fl-ci" data-device="ci"><div class="fl-dhead"><span class="fl-dname"><b>CI</b>'
        f'{failed}{held}{stale}<span class="fl-meter" aria-hidden="true" style="width:{6 * max(1, len(slots))}px">'
        f'{meter}</span></span><span>{lane["running"]} running · {lane["queued"]} queued</span>'
        f'<span>{_e(ci._pool_text(lane["pool"]))}</span></div>'
        f'<div class="fl-cibody"><div class="tiles">{"".join(ci._slot(s, lane, i + 1) for i, s in enumerate(slots))}'
        f'</div>{"".join(groups)}{_stalled_html(stalled(lane, snapshot))}</div></div>'
    )


def working_now(snapshot: dict) -> str:
    devices, wakes = lanes.lane_devices(snapshot)
    rows = [_device_row(snapshot, device, index) for index, device in enumerate(devices)]
    if wakes:
        rows.append(
            '<div class="fl-dev" data-device="grok-wakes"><div class="fl-dhead"><span class="fl-dname">'
            f'<b>grok wakes</b>{_chip("BOT-TO-BOT", "accent")}</span></div>'
            f'<div class="fl-tgrid">{"".join(lanes._slot(row, i) for i, row in enumerate(wakes, 1))}</div></div>'
        )
    rows.append(ci_row(snapshot))
    held = sum(device["used"] - len(device["jobs"]) for device in devices)
    idle = sum(_free(device) for device in devices
               if device["enabled"] and not _out_of_reach(snapshot, device["name"]))
    warn = ' class="warn"' if held else ""
    count = (
        f'<b class="ok">{len(snapshot["running"])}</b> running · <b{warn}>{held}</b> held · '
        f"<b>{idle}</b> idle · <b>{len(snapshot['queued'])}</b> queued"
    )
    return _panel("fl-work", "Working now", "".join(rows), count_html=count, extra="fl-work")


def floor_page(snapshot: dict) -> str:
    return mc_shell.mc_page(snapshot, FLOOR._replace(main=working_now), line=line_bar(snapshot))
