"""index.html (Floor): the line bar, how many tickets sit at each stage of the line and who it waits on,
and Working now, every slot of every device as its Lanes tile, then the CI lane's runners and runs with the
PRs that wait for a runner folded into chips, then the QA lanes. Headroom shows what is left in each
account's fullest window, and the Tape shows the newest finished handoffs."""

from __future__ import annotations

import json
from typing import NamedTuple

from lib.ci_lane import ci_lane
from lib.dashboard_pages import accounts, ci, machine, mc_shell, slots, tickets
from lib.dashboard_pages.common import (
    PX_STATE, _bot, _chip, _e, _panel, _span, _ticket, _tile_label, _when, duration, px_strip,
    qa_lane_id, qa_lane_page_href, qa_lane_tone, ticket_page_href,
)
from lib.dashboard_pages.report import _utc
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


class Room(NamedTuple):
    harness: str
    name: str
    key: str
    left: str
    tone: str
    lit: int
    note: str


class Cell(NamedTuple):
    stage: Stage
    count: int | None
    note: str
    tone: str


def _column(key: str, label: str, phase: str) -> Stage:
    return Stage(key, label, phase, f"tickets.html#phase={key}", tickets.PHASE_GLYPH[phase]["effect"],
                 tickets.GLYPH_TINT)


STAGES = (
    Stage("backlog", "Backlog", None, "backlog.html", "conveyor", slots.QUEUE_TINT),
    _column("queue", "Queue", "Ask"),
    _column("plan", "Plan", "Plan"),
    _column("build", "Build", "Build"),
    Stage("ci", "CI", None, "tickets.html#phase=ci", str(PX_STATE["waiting"]["effect"]),
          str(PX_STATE["waiting"]["tint"])),
    _column("review", "Review", "Review"),
    _column("ship", "Ship", "Ship"),
    Stage("shipped", "Shipped", None, "tickets.html#phase=shipped", "off", "#9ece6a"),
)
CI_COUNTED = ("running", "queued")
RUNNER_PENDING = "Running · runner not known yet"
TAPE_ROWS = 6
TONE_TINT = {"ok": "#9ece6a", "warn": "#ff9e64", "bad": "#f7768e", "neutral": "#8b93b8", "muted": "#8b93b8",
             "qa": tickets.GLYPH_TINT}
FLOOR = next(page for page in mc_shell.MC_PAGES if page.name == "index.html")

CSS = read_asset("css/floor.css")
SCRIPT = read_asset("js/floor.js").replace("__FLOOR__", json.dumps(
    {"stages": [stage._asdict() for stage in STAGES], "ci_counted": CI_COUNTED, "runner_pending": RUNNER_PENDING,
     "tone_tint": TONE_TINT, "tape_rows": TAPE_ROWS},
    separators=(",", ":"),
))


def _backlog(feeder: dict | None) -> tuple[int | None, str]:
    if not feeder:
        return None, ""
    groups = slots.intake_groups(feeder["items"])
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
    strip = px_strip(f"line-{stage.key}", effect=stage.effect if cell.count else "off", tint=stage.tint,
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
    return slots.probe_down(snapshot, name) or any(device["name"] == name for device in machine._out_of_reach(snapshot))


def _device_row(snapshot: dict, device: dict, index: int) -> str:
    name, cap = device["name"], device["slot_max"]
    down = _out_of_reach(snapshot, name)
    slot_count = max(1, device["used"]) if cap is None else max(1, cap)
    meter = px_strip(f"meter-{name}", effect="meter", tint="#f7768e" if down else "#9ece6a",
                     used=device["used"], slots=slot_count, seed=21 + index, cell=2, height=8,
                     still=down or not device["enabled"])
    harness = f'<span class="fl-harnesses">{_e(" · ".join(device["harnesses"]))}</span>' if device["harnesses"] else ""
    idle = 0 if down else _free(device)
    word = "idle" if device["enabled"] else "off"
    rail = (
        f'<span class="fl-rail{"" if device["enabled"] else " off"}"><span class="fl-rail-n">· {idle} {word}</span>'
        f'<span class="fl-rail-sqs" aria-label="{idle} {word} slots">{"<i></i>" * idle}</span></span>'
    ) if idle else ""
    tiles = [slots._slot(row, seed) for seed, row in enumerate(device["jobs"], 1)]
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
            tiles.append(slots._held_tile(f"slot-{name}-{seed}", seed))
        for _ in range(_free(device)):
            seed += 1
            tiles.append(slots._idle_tile(f"slot-{name}-{seed}", not device["enabled"], seed))
    return (
        f'<div class="fl-dev{"" if device["enabled"] else " disabled"}" data-device="{_e(name)}">'
        f'<div class="fl-dhead"><span class="fl-dname"><b>{_e(name)}</b>{slots._device_chip(device, down)}'
        f'<span class="fl-meter" aria-hidden="true" style="width:{6 * slot_count}px">{meter}</span></span>'
        f'<span>{device["used"]} / {"?" if cap is None else cap} slots</span>{harness}{rail}</div>'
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
    meter = px_strip("meter-ci", effect="meter", tint="#9ece6a", used=used, slots=max(1, len(slots)), seed=30,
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
        f'<div class="fl-dev fl-ci" id="fl-ci" data-device="ci"><div class="fl-dhead"><span class="fl-dname"><b>CI</b>'
        f'{failed}{held}{stale}<span class="fl-meter" aria-hidden="true" style="width:{6 * max(1, len(slots))}px">'
        f'{meter}</span></span><span>{lane["running"]} running · {lane["queued"]} queued</span>'
        f'<span>{_e(ci._pool_text(lane["pool"]))}</span></div>'
        f'<div class="fl-cibody"><div class="tiles">{"".join(ci._slot(s, lane, i + 1) for i, s in enumerate(slots))}'
        f'</div>{"".join(groups)}{_stalled_html(stalled(lane, snapshot))}</div></div>'
    )


def _qa_tile(lane: dict, href: str, title: str | None) -> str:
    label = _tile_label(lane) + (f" · {title}" if title else "")
    telemetry = lane.get("telemetry") or {}
    activity = telemetry.get("live_activity") or "Starting"
    elapsed = lane.get("elapsed_seconds", telemetry.get("elapsed_seconds"))
    count = len(lane.get("scenarios") or [])
    strip = px_strip(f"qa-{qa_lane_id(lane)}", effect="scan", tint=TONE_TINT["qa"], seed=lane["lane_no"], height=16)
    return (
        f'<a class="tile qa" href="{_e(href)}">{strip}<div class="tile-body">'
        f'<div class="tile-l3">{_chip("qa", "fl-qa-chip")}<span>lane {_e(lane["lane_no"])}</span>'
        f'<span class="t">T+ <b>{duration(elapsed)}</b></span></div>'
        f'<div class="tile-l1"><span class="ticket" title="{_e(label)}">{_e(label)}</span></div>'
        f'<div class="tile-l2"><span class="verb live activity" title="{_e(activity)}">{_e(activity)}</span></div>'
        f'<div class="tile-l4"><span class="fl-segments" aria-hidden="true">{"<i></i>" * count}</span>'
        f'<span>0 of {count} scenarios</span></div>'
        f'{_span("muted", lane["runner"])}</div></a>'
    )


def qa_row(snapshot: dict) -> str:
    lanes = [lane for lane in snapshot.get("qa", {}).get("lanes", []) if qa_lane_id(lane)]
    if not lanes:
        return ""
    by_ticket = tickets._first(snapshot.get("tickets"))
    tiles, other = [], []
    for lane in lanes:
        href = qa_lane_page_href(lane)
        if href and lane["state"] in ("launching", "running"):
            tiles.append(_qa_tile(lane, href, by_ticket.get(tickets._join(lane), {}).get("title")))
        elif href:
            label = f"{_tile_label(lane)} · lane {lane['lane_no']} · {lane['runner']} · {lane['state']}"
            other.append(f'<a class="chip {qa_lane_tone(lane)}" href="{_e(href)}">{_e(label)}</a>')
        else:
            label = _tile_label(lane) if lane.get("repo") and lane.get("ticket_id") else f"lane {lane['lane_no']}"
            other.append(
                _span("ticket", label) + _span("muted", lane["runner"]) + _chip(lane["state"], qa_lane_tone(lane))
            )
    if other:
        tiles.append(f'<div class="fl-chips">{"".join(other)}</div>')
    return (
        '<div class="fl-dev fl-qa" id="fl-qa" data-device="qa"><div class="fl-dhead"><span class="fl-dname"><b>QA</b>'
        f'</span><span>{len(lanes)} lane{"" if len(lanes) == 1 else "s"}</span></div>'
        f'<div class="fl-tgrid">{"".join(tiles)}</div></div>'
    )


def _cloud_row(cloud: dict) -> str:
    cap = cloud["slot_max"]
    used = cloud["used"]
    slot_count = max(1, cap, used)
    if not cloud.get("enabled"):
        chip_label = "PAUSED" if cloud.get("paused_local") else "STANDBY"
        note = (
            "Cloud dev is paused (local only)."
            if cloud.get("paused_local")
            else "All dev runs locally right now."
        )
        return (
            '<div class="fl-dev fl-cloud fl-cloud-standby-row" id="fl-cloud" data-device="cloud">'
            '<div class="fl-dhead"><span class="fl-dname">'
            '<span class="fl-cloud-icon" aria-hidden="true">☁</span><b>Cloud</b>'
            f'{_chip(chip_label, "muted")}</span>'
            f'<span>0 / {cap} slots</span>'
            '<span class="fl-harnesses">0% cloud</span></div>'
            '<div class="fl-cloud-standby">'
            f'<span>{_e(note)} Cloud jobs will appear here when enabled.</span>'
            '<a class="fl-cloud-link" href="accounts.html#mc-venue">Change in Where jobs run →</a>'
            '</div></div>'
        )
    meter = px_strip(
        "meter-cloud",
        effect="meter",
        tint="#7aa2f7",
        used=used,
        slots=slot_count,
        seed=29,
        cell=2,
        height=8,
        still=False,
    )
    runners = (
        f'<span class="fl-harnesses">{_e(" · ".join(cloud["runners"]))}</span>'
        if cloud["runners"]
        else ""
    )
    idle = max(0, cap - used)
    rail = (
        f'<span class="fl-rail"><span class="fl-rail-n">· {idle} idle</span>'
        f'<span class="fl-rail-sqs" aria-label="{idle} idle slots">{"<i></i>" * idle}</span></span>'
    ) if idle else ""
    queued = f" · {cloud['queued']} queued" if cloud.get("queued") else ""
    tiles = [slots._slot(row, seed) for seed, row in enumerate(cloud["jobs"], 1)]
    seed = len(tiles)
    for _ in range(idle):
        seed += 1
        tiles.append(slots._idle_tile(f"slot-cloud-{seed}", False, seed))
    return (
        '<div class="fl-dev fl-cloud" id="fl-cloud" data-device="cloud">'
        '<div class="fl-dhead"><span class="fl-dname">'
        '<span class="fl-cloud-icon" aria-hidden="true">☁</span><b>Cloud</b>'
        f'{_chip("CLOUD", "fl-cloud-chip")}'
        f'<span class="fl-meter" aria-hidden="true" style="width:{6 * slot_count}px">{meter}</span></span>'
        f'<span>{used} / {cap} slots{queued}</span>{runners}{rail}</div>'
        f'<div class="fl-tgrid">{"".join(tiles)}</div></div>'
    )


def working_now(snapshot: dict) -> str:
    devices, wakes = slots.lane_devices(snapshot)
    cloud = slots.cloud_dev_lane(snapshot)
    rows = [_device_row(snapshot, device, index) for index, device in enumerate(devices)]
    rows.append(_cloud_row(cloud))
    if wakes:
        rows.append(
            '<div class="fl-dev" data-device="grok-wakes"><div class="fl-dhead"><span class="fl-dname">'
            f'<b>grok wakes</b>{_chip("BOT-TO-BOT", "accent")}</span></div>'
            f'<div class="fl-tgrid">{"".join(slots._slot(row, i) for i, row in enumerate(wakes, 1))}</div></div>'
        )
    rows.append(ci_row(snapshot))
    rows.append(qa_row(snapshot))
    held = sum(device["used"] - len(device["jobs"]) for device in devices)
    idle = sum(_free(device) for device in devices
               if device["enabled"] and not _out_of_reach(snapshot, device["name"]))
    if cloud.get("enabled"):
        idle += max(0, cloud["slot_max"] - cloud["used"])
    warn = ' class="warn"' if held else ""
    count = (
        f'<a href="tickets.html#merge-queue">Merge queue ({len(tickets.merge_rows(snapshot))}) →</a> · '
        f'<b class="ok">{len(snapshot["running"])}</b> running · <b{warn}>{held}</b> held · '
        f"<b>{idle}</b> idle · <b>{len(snapshot['queued'])}</b> queued"
    )
    intake = snapshot.get("intake") or {}
    paused = (f'<p class="fl-paused">Intake paused since {_utc(intake["since"])} by {_e(intake["by"])}. '
              "Tickets in flight keep going.</p>") if intake.get("paused") else ""
    return _panel("fl-work", "Working now", paused + "".join(rows), count_html=count, extra="fl-work")


def _room(entry: dict, now: float) -> Room:
    harness, age = entry["harness"], entry["age_seconds"]
    known = (accounts._name(entry), f"head-{harness}-{entry['account']}")
    read = "never read" if age is None else f"read {duration(age)} ago"
    if entry["state"] == "not tracked":
        return Room(harness, *known, "unknown", "muted", 0, f"not tracked: {entry['not_tracked']} · {read}")
    view = accounts._view(entry, now)
    if not view["limit"] and view["pct"] is None:
        return Room(harness, *known, "unknown", "muted", 0,
                    f"{'no telemetry' if entry['state'] == 'no telemetry' else 'no reading'} · {read}")
    resets, muted = view["resets"]
    placed = entry["recent_placements"]
    facts = (view["tag"] and view["tag"].strip("()"), not muted and f"resets {resets}", f"{entry['running']} running",
             f"{placed} recent placement{'' if placed == 1 else 's'}")
    left, tone = (view["limit"], "bad") if view["limit"] else (f"{view['pct']}%", view["tone"])
    return Room(harness, *known, left, tone, view["lit"], " · ".join(fact for fact in facts if fact))


def headroom_model(snapshot: dict) -> list[Room]:
    return [_room(entry, snapshot["generated_at_epoch"]) for entry in snapshot["usage"]["accounts"]]


def _room_row(room: Room, index: int) -> str:
    meter = px_strip(room.key, effect="meter", tint=TONE_TINT[room.tone], used=room.lit,
                     slots=accounts.METER_CELLS, seed=index, still=True, cell=2, height=8)
    return (
        f'<div class="fl-room">{_span("bot " + room.harness, room.harness)}{_span("fl-hname", room.name)}'
        f'<span class="fl-hmeter" aria-hidden="true">{meter}</span>'
        f'{_span("fl-left " + room.tone, room.left)}{_span("fl-hnote", room.note)}</div>'
    )


def headroom(snapshot: dict) -> str:
    rows = "".join(_room_row(room, index) for index, room in enumerate(headroom_model(snapshot)))
    return _panel("fl-headroom", "Headroom", rows or '<p class="empty">no accounts</p>',
                  count="what is left in each account's fullest window")


def tape(snapshot: dict) -> str:
    items = []
    for row in (snapshot.get("handoff_savings") or {}).get("recent", [])[:TAPE_ROWS]:
        wake = row["kind"] == "bot_to_bot"
        items.append(
            f'<li>{_bot(row["recipient"])}<a class="ticket" href="{_e(ticket_page_href(row))}">{_e(_ticket(row))}</a>'
            + _span("what", "done" if wake else row["action"])
            + (_chip("grok wake", "wake") if wake else "")
            + (_chip("failed", "bad") if row["state"] == "failed" else "")
            + _when(row["age_seconds"], suffix=" ago") + "</li>"
        )
    inner = f'<ul class="fl-feed">{"".join(items)}</ul>' if items else '<p class="empty">no finished jobs yet</p>'
    return _panel("fl-tape", "Tape", inner, count_html='<a href="tickets.html">full log →</a>')


def floor_main(snapshot: dict) -> str:
    side = f'<div class="fl-side">{headroom(snapshot)}{tape(snapshot)}</div>'
    return f'<div class="fl-cols">{working_now(snapshot)}{side}</div>'


def floor_page(snapshot: dict) -> str:
    return mc_shell.mc_page(snapshot, FLOOR._replace(main=floor_main), line=line_bar(snapshot))
